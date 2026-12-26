"""A recording on one channel uses another account's copy of its stream
(dev/docs/DESIGN-provider-streams.md section 7, dev/changelog/1885).

What this file pins:

  - PickTests: which copies a start and a failure may use, and in what order.
  - StartTests: a start whose account cannot carry it takes a copy before another channel
    with the same program, holds the seat there, says so, and waits as before with the
    setting off; a resume does the same; a lost race gives the seat back.
  - FailureTests: after a dead feed the reason's scope decides - the account's moves and
    keeps moving, an unconfirmed one moves once, the stream's moves nowhere; a second
    unconfirmed failure on another account makes the first a fact about the stream, a copy
    that plays makes it the account's; a block moves it without scoring anything.
  - RetryTests: what a run learned about its stream outlives the retry ladder's new state,
    and ends when the stream is seen playing.
  - WiringTests: the watchdog calls the three hooks this depends on.
  - GameTests: a game's next channel is never a copy of a stream this run found dead.
  - AlertTests: the "channel failing" warning on a scheduled recording is judged on the
    stream.
  - PreCheckTests: the pre-record check tests the copy the start would use.
  - FormatTests: a copy that probes at another format says so on the recording and on both
    channels.
  - KeptOffAnswerTests, KeptOffStartTests, KeptOffMoveTests: a row a "this copy only"
    answer keeps off the recording's game is left out where the carrier is picked, and
    used only when nothing else is left (dev/changelog/2045).

No network and no ffmpeg; tests/capture/scenario_stream_copy_move.py drives the move with a
real capture against the simulator. Throwaway temp SQLite DB.

    python3 -m unittest tests.test_recording_stream_copies
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.exc import OperationalError  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.game_rig import GameCase as _Game  # noqa: E402
from tests.support.kept_off import keep_off, league_and_game, of_game  # noqa: E402
from app import account_links as links  # noqa: E402
from app import channel_avoids, channel_tester, db, duplicate_streams, recorder  # noqa: E402
from app import recording_copies  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    AccountBlock, Alert, Channel, ChannelEvent, Recording, RecordingEvent, RecordingSegment,
    RecordingSports,
    CHANNEL_COPY_FORMAT_DIFFERS, CHANNEL_FAILOVER_HEALTH_OBSERVATION, DIAGNOSTICS,
    GROUP_FAILOVER, RECORDING_FORMAT_CHANGED, RECORDING_MOVED_FOR_CONNECTION,
    RECORDING_MOVED_TO_COPY, RECORDING_START_DEFERRED, REC_STATUS_IN_PROGRESS,
    REC_STATUS_RETRYING, REC_STATUS_SCHEDULED, SCOPE_ACCOUNT, SCOPE_STREAM,
    SCOPE_UNCONFIRMED, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from app.health_score import (  # noqa: E402
    assess_scheduled_recording_impact, evaluate_and_alert_recording)

REFUSED = 'Server returned 401 Unauthorized (authorization failed)'
TIMED_OUT = 'Connection timed out'
TITLE = 'Harbor Tonight'


class _Case(unittest.TestCase):
    """One provider stream on three accounts, each with one connection and its own stream
    host (`a`, `b`, `c`; `b` scores best of the copies), and `solo`, a channel of account A
    that shares its stream with nobody."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.dvr = os.path.join(self.t._tmpdir, 'dvr')
        os.makedirs(self.dvr, exist_ok=True)
        self.configure()
        connlim._holders.clear()
        connlim._seat_of.clear()
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)
        self.acct_a = seed.make_account(name='harbor-one', max_connections=1)
        self.acct_b = seed.make_account(name='harbor-two', max_connections=1)
        self.acct_c = seed.make_account(name='harbor-three', max_connections=1)
        self.a = self._copy(self.acct_a, 'Harbor News', 'one.example', 70)
        self.b = self._copy(self.acct_b, 'Harbor News HD', 'two.example', 90)
        self.c = self._copy(self.acct_c, 'Harbor News (C)', 'three.example', 60)
        self.solo = seed.make_channel(self.acct_a, name='Harbor Weather')
        db.session.commit()
        links.create_provider('Harbor', [self.acct_a.id, self.acct_b.id, self.acct_c.id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.assertEqual(len({ch.duplicate_cluster_id for ch in (self.a, self.b, self.c)}), 1)
        self.assertIsNotNone(self.a.duplicate_cluster_id)
        self.now = datetime.utcnow().replace(microsecond=0)

    def configure(self, **recording):
        self.t.sandbox_config({'recording': {
            'dvr_output_dir': self.dvr,
            'capture_log_dir': os.path.join(self.t._tmpdir, 'caplogs'),
            'live_thumbnail': {'enabled': False}, **recording}})

    @staticmethod
    def _copy(account, name, host, score=None):
        ch = seed.make_channel(account, name=name)
        ch.stream_url = ch.raw_stream_url = f'http://{host}/live/u{account.id}/p/501.ts'
        ch.provider_stream_id = '501'
        ch.health_score = score
        return ch

    def fill(self, account, holder=999999):
        self.assertTrue(connlim.try_acquire(account.id, 'recording', holder))

    def block(self, account):
        db.session.add(AccountBlock(account_id=account.id,
                                    start_time=self.now - timedelta(hours=1),
                                    stop_time=self.now + timedelta(hours=4)))
        db.session.commit()

    def seated_on(self, rid):
        return {acct for acct, holders in connlim._holders.items()
                if ('recording', rid) in holders}

    def events(self, rid, event_type):
        return RecordingEvent.query.filter_by(
            recording_id=rid, event_type=event_type).order_by(RecordingEvent.id).all()

    def notes(self, rid):
        return [e for e in self.events(rid, DIAGNOSTICS)
                if json.loads(e.extra_data or '{}').get('kind')
                == recorder.DIAGNOSTIC_KIND_STREAM_COPY]


class PickTests(_Case):

    def test_a_start_takes_the_best_copy_on_another_account_with_a_seat(self):
        cfg = load_config()
        self.assertEqual([c.id for c in recording_copies.for_start(self.a, 1, cfg)],
                         [self.b.id, self.c.id], 'best score first, never its own account')
        self.fill(self.acct_b)
        self.assertEqual([c.id for c in recording_copies.for_start(self.a, 1, cfg)],
                         [self.c.id], 'an account full of recordings is not a candidate')

    def test_a_blocked_account_is_no_candidate(self):
        self.block(self.acct_b)
        self.assertEqual([c.id for c in recording_copies.for_start(self.a, 1, load_config())],
                         [self.c.id])

    def test_a_channel_with_no_copies_has_none(self):
        self.assertEqual(recording_copies.for_start(self.solo, 1, load_config()), [])
        self.assertEqual(recording_copies.after_failure(self.solo, 1, load_config()), [])

    def test_after_a_failure_the_copy_that_shares_least_goes_first(self):
        # B now sits on A's stream host: its answer rules out less than C's, whatever it scores.
        self.b.stream_url = self.b.raw_stream_url = (
            f'http://one.example/live/u{self.acct_b.id}/p/501.ts')
        db.session.commit()
        picks = recording_copies.after_failure(self.a, 1, load_config())
        self.assertEqual([c.id for c in picks], [self.c.id, self.b.id])

    def test_after_a_failure_an_account_already_left_and_a_row_already_tried_are_out(self):
        cfg = load_config()
        self.assertEqual(
            [c.id for c in recording_copies.after_failure(
                self.a, 1, cfg, left_accounts={self.acct_b.id})], [self.c.id])
        self.assertEqual(
            [c.id for c in recording_copies.after_failure(
                self.a, 1, cfg, tried_ids={self.c.id})], [self.b.id])

    def level(self):
        """No other account's row scores higher than the recording's own."""
        self.b.health_score = self.a.health_score
        db.session.commit()

    def test_the_start_target_is_the_own_row_while_its_account_can_carry_it(self):
        self.level()
        target = recording_copies.start_target(self.a, 1, load_config())
        self.assertTrue(target.own)
        self.assertEqual(target.channel.id, self.a.id)

    def test_the_start_target_is_a_copy_when_the_account_is_full_and_says_why(self):
        self.fill(self.acct_a)
        target = recording_copies.start_target(self.a, 1, load_config())
        self.assertFalse(target.own)
        self.assertEqual(target.channel.id, self.b.id)
        self.assertIn('no connection free', target.why)


class _StartCase(_Case):

    def scheduled(self, channel=None, status=REC_STATUS_SCHEDULED, **kw):
        rec = seed.make_recording(
            status=status, name='news', channel_id=(channel or self.a).id,
            start_time=self.now - timedelta(seconds=30), stop_time=self.now + timedelta(hours=1),
            **kw)
        db.session.commit()
        return rec.id

    def start(self, rid):
        with mock.patch('app.scheduler.reschedule_recording_start') as rearm, \
                mock.patch.object(recorder, '_launch_segment'):
            recorder.start_recording(self.t.app, rid)
        db.session.expire_all()
        return db.session.get(Recording, rid), rearm


class StartTests(_StartCase):

    def test_a_full_account_starts_the_recording_on_another_accounts_copy(self):
        self.fill(self.acct_a)
        rid = self.scheduled()
        rec, rearm = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS, 'it starts now instead of waiting')
        self.assertFalse(rearm.called)
        self.assertEqual(self.seated_on(rid), {self.acct_b.id})
        self.assertIn('two.example', rec.url)
        [ev] = self.events(rid, RECORDING_MOVED_TO_COPY)
        self.assertIn('through account "harbor-two"', ev.detail)
        self.assertIn('instead of "Harbor News" on "harbor-one"', ev.detail)
        self.assertIn('every connection slot on account "harbor-one" is in use', ev.detail)
        extra = json.loads(ev.extra_data)
        self.assertEqual((extra['from_channel_id'], extra['to_channel_id'],
                          extra['from_account_id'], extra['to_account_id']),
                         (self.a.id, self.b.id, self.acct_a.id, self.acct_b.id))

    def test_a_blocked_account_starts_it_on_a_copy_and_names_the_block(self):
        self.block(self.acct_a)
        rid = self.scheduled()
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertIn('is blocked', self.events(rid, RECORDING_MOVED_TO_COPY)[0].detail)

    def test_an_account_that_can_carry_it_keeps_the_row_that_was_picked(self):
        self.b.health_score = self.a.health_score
        db.session.commit()
        rid = self.scheduled()
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a.id)
        self.assertEqual(self.events(rid, RECORDING_MOVED_TO_COPY), [])

    def test_a_copy_goes_before_another_channel_with_the_same_program(self):
        start = self.now - timedelta(minutes=1)
        elsewhere = seed.make_channel(seed.make_account(name='elsewhere', max_connections=1),
                                      name='Other News', health_score=100)
        for ch in (self.a, elsewhere):
            seed.make_epg_entry(ch, title=TITLE, start_time=start, duration_minutes=60)
        db.session.commit()
        self.fill(self.acct_a)
        rid = self.scheduled(program_title=TITLE, program_start_time=start)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(self.events(rid, RECORDING_MOVED_FOR_CONNECTION), [])

    def test_with_no_copy_free_it_goes_on_to_the_same_program_move(self):
        start = self.now - timedelta(minutes=1)
        elsewhere = seed.make_channel(seed.make_account(name='elsewhere', max_connections=1),
                                      name='Other News', health_score=100)
        for ch in (self.a, elsewhere):
            seed.make_epg_entry(ch, title=TITLE, start_time=start, duration_minutes=60)
        db.session.commit()
        for n, account in enumerate((self.acct_a, self.acct_b, self.acct_c)):
            self.fill(account, 999990 + n)
        rid = self.scheduled(program_title=TITLE, program_start_time=start)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, elsewhere.id)

    def test_with_nowhere_to_go_it_waits_and_says_the_copies_were_full_too(self):
        for n, account in enumerate((self.acct_a, self.acct_b, self.acct_c)):
            self.fill(account, 999990 + n)
        rid = self.scheduled()
        rec, rearm = self.start(rid)
        self.assertEqual((rec.channel_id, rec.status), (self.a.id, REC_STATUS_SCHEDULED))
        self.assertTrue(rearm.called)
        [ev] = self.events(rid, RECORDING_START_DEFERRED)
        self.assertIn(recorder.NOTE_NO_COPY_FREE, ev.detail)

    def test_the_per_recording_same_program_switch_does_not_hold_a_copy_back(self):
        self.fill(self.acct_a)
        rid = self.scheduled(move_when_account_full=False)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)

    def test_a_start_that_lost_the_row_gives_the_copys_seat_back(self):
        self.fill(self.acct_a)
        rid = self.scheduled(status=REC_STATUS_IN_PROGRESS)
        self.assertTrue(connlim.try_acquire(self.acct_b.id, 'recording', rid))
        move = recorder._write_start_move(
            rid, self.a.id, self.b, 'http://two.example/x', RECORDING_MOVED_TO_COPY, 'moved', {})
        self.assertTrue(move.lost)
        db.session.expire_all()
        self.assertEqual(db.session.get(Recording, rid).channel_id, self.a.id)
        self.assertEqual(self.seated_on(rid), set(),
                         'a seat was left on the copy\'s account for a row still on the old one')
        self.assertEqual(self.events(rid, RECORDING_MOVED_TO_COPY), [])

    def test_a_retry_resumes_on_a_copy_when_its_account_has_no_seat(self):
        self.fill(self.acct_a)
        rid = self.scheduled(status=REC_STATUS_RETRYING)
        with mock.patch('app.scheduler.reschedule_recording_resume') as rearm, \
                mock.patch.object(recorder, '_launch_segment'):
            recorder.resume_recording(self.t.app, rid)
        self.addCleanup(recorder._active.pop, rid, None)
        db.session.expire_all()
        rec = db.session.get(Recording, rid)
        self.assertFalse(rearm.called)
        self.assertEqual((rec.channel_id, rec.status), (self.b.id, REC_STATUS_IN_PROGRESS))
        self.assertEqual(self.seated_on(rid), {self.acct_b.id})
        self.assertEqual(len(self.events(rid, RECORDING_MOVED_TO_COPY)), 1)


class _LiveCase(_Case):

    def recording(self, channel=None):
        channel = channel or self.a
        rec = seed.make_recording(status=REC_STATUS_IN_PROGRESS, name='news',
                                  channel_id=channel.id,
                                  start_time=self.now - timedelta(minutes=5),
                                  stop_time=self.now + timedelta(hours=2))
        db.session.commit()
        self.state = recorder.RecordingState(current_segment_num=1)
        recorder._active[rec.id] = self.state
        self.addCleanup(recorder._active.pop, rec.id, None)
        self.assertTrue(connlim.try_acquire(channel.account_id, 'recording', rec.id))
        return rec.id

    def feed_dies(self, rid, stderr, reason='dead-stream fast-fail', **kw):
        self.state.last_stderr_tail = stderr
        moved = recorder.failover_group_member(self.t.app, rid, reason, **kw)
        db.session.expire_all()
        return moved, db.session.get(Recording, rid)

    def moves(self, rid):
        return [json.loads(e.extra_data) for e in self.events(rid, GROUP_FAILOVER)]

    def scored(self, channel):
        return [json.loads(e.extra_data) for e in ChannelEvent.query.filter_by(
            channel_id=channel.id, event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION)
            .order_by(ChannelEvent.id)]


class FailureTests(_LiveCase):

    def test_a_refused_login_moves_it_to_another_accounts_copy(self):
        rid = self.recording()
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertIn('two.example', rec.url)
        self.assertEqual(rec.consecutive_failures, 0)
        self.assertEqual(self.seated_on(rid), {self.acct_b.id}, 'the seat went with it')
        [move] = self.moves(rid)
        self.assertTrue(move['stream_copy'])
        self.assertEqual((move['scope'], move['from_channel_id'], move['to_channel_id'],
                          move['from_account_id'], move['to_account_id']),
                         (SCOPE_ACCOUNT, self.a.id, self.b.id, self.acct_a.id, self.acct_b.id))
        self.assertIn('counters_at_failover', move)
        detail = self.events(rid, GROUP_FAILOVER)[0].detail
        self.assertIn('the provider refused the login', detail)
        self.assertIn('the account\'s trouble, not the stream\'s', detail)
        self.assertIn('through account "harbor-two"', detail)
        [obs] = self.scored(self.a)
        self.assertEqual(obs['scope'], SCOPE_ACCOUNT)
        self.assertEqual(self.state.unconfirmed_left, {}, 'nothing waits on an answer')

    def test_account_reasons_keep_moving_while_copies_remain_and_never_go_back(self):
        rid = self.recording()
        self.assertEqual(self.feed_dies(rid, REFUSED)[1].channel_id, self.b.id)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertFalse(moved, 'every account was already left')
        self.assertEqual(rec.channel_id, self.c.id)
        self.assertEqual(len(self.moves(rid)), 2)

    def test_an_unplaced_failure_moves_once_and_says_it_is_one_more_try(self):
        rid = self.recording()
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.b.id)
        [move] = self.moves(rid)
        self.assertEqual(move['scope'], SCOPE_UNCONFIRMED)
        detail = self.events(rid, GROUP_FAILOVER)[0].detail
        self.assertIn('could be the stream or the account', detail)
        self.assertIn('tried once more on another account', detail)
        [obs] = self.scored(self.a)
        self.assertEqual(obs['scope'], SCOPE_UNCONFIRMED)
        self.assertEqual(len(self.state.unconfirmed_left[duplicate_streams.row_key(self.a)]), 1)

    def test_the_copy_failing_the_same_way_means_the_stream_is_dead_and_no_third_is_tried(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        score_c = db.session.get(Channel, self.c.id).health_score
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertFalse(moved, 'a third account was asked about a dead stream')
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(len(self.moves(rid)), 1)
        self.assertEqual(self.seated_on(rid), {self.acct_b.id})
        [obs] = self.scored(self.a)
        self.assertEqual(obs['scope'], SCOPE_STREAM,
                         'the first failure stayed unconfirmed after a second account agreed')
        self.assertIn(duplicate_streams.row_key(self.a), self.state.dead_stream_keys)
        [note] = self.notes(rid)
        self.assertIn('the stream itself is down', note.detail)
        self.assertEqual(json.loads(note.extra_data)['answer'], SCOPE_STREAM)
        # A fact about the stream reaches the copy nobody opened.
        self.assertLess(db.session.get(Channel, self.c.id).health_score, score_c)

    def test_a_dead_stream_asks_no_copy_but_a_refused_login_there_is_still_the_accounts(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        self.feed_dies(rid, TIMED_OUT)
        self.assertFalse(self.feed_dies(rid, REFUSED)[0], 'a copy of a dead stream was asked')
        self.assertEqual(len(self.moves(rid)), 1)

    def test_a_dead_verdict_ends_when_the_stream_is_seen_playing(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        self.feed_dies(rid, TIMED_OUT)
        recorder.note_stream_played(self.t.app, rid)
        self.assertEqual(self.state.dead_stream_keys, set())
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved, 'hours later an account failure still found the stream "dead"')
        self.assertEqual(rec.channel_id, self.c.id)

    def test_a_copy_that_plays_makes_the_first_failure_the_accounts(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        recorder.note_stream_played(self.t.app, rid)
        db.session.expire_all()
        [obs] = self.scored(self.a)
        self.assertEqual(obs['scope'], SCOPE_ACCOUNT)
        self.assertEqual(self.state.unconfirmed_left, {})
        [note] = self.notes(rid)
        self.assertIn('playing through account "harbor-two"', note.detail)
        self.assertIn('"harbor-one"', note.detail)
        # Asked again it has nothing left to settle and writes nothing.
        recorder.note_stream_played(self.t.app, rid)
        self.assertEqual(len(self.notes(rid)), 1)
        # A later failure nobody can place is a new question, and gets its one copy.
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)

    def test_an_account_failure_on_the_copy_teaches_nothing_about_the_first(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)
        self.assertEqual(self.scored(self.a)[0]['scope'], SCOPE_UNCONFIRMED)
        self.assertEqual(self.state.dead_stream_keys, set())

    def test_a_stream_found_down_for_its_own_reason_tries_no_copy(self):
        rid = self.recording()
        recorder.mark_stream_dead(rid, self.a.id)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertFalse(moved)
        self.assertEqual(rec.channel_id, self.a.id)
        self.assertEqual(self.moves(rid), [])

    def test_the_offline_clip_and_fast_delivery_moves_stay_a_groups(self):
        rid = self.recording()
        moved, rec = self.feed_dies(rid, '', demote=True, score_departure=False)
        self.assertFalse(moved)
        self.assertEqual(rec.channel_id, self.a.id)

    def test_a_channel_with_no_copy_has_nowhere_to_go(self):
        rid = self.recording(self.solo)
        self.assertFalse(self.feed_dies(rid, REFUSED)[0])

    def test_a_copy_whose_account_is_full_is_passed_over(self):
        self.fill(self.acct_b)
        rid = self.recording()
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)

    def test_the_watchdogs_block_check_moves_a_single_channel_to_a_copy(self):
        from app.watchdog import WatchdogThread
        rid = self.recording()
        wd = WatchdogThread(rid, self.state, self.t.app)
        self.block(self.acct_a)
        wd._block_check_at = 0
        with mock.patch('app.watchdog.terminate_or_kill') as kill, \
                mock.patch.object(recorder, '_close_active_segment') as close, \
                mock.patch.object(recorder, '_launch_segment') as launch:
            self.assertTrue(wd._check_account_block(1))
        kill.assert_called_once()
        close.assert_called_once_with(self.t.app, rid, exit_reason='ACCOUNT_BLOCKED')
        launch.assert_called_once_with(self.t.app, rid, 2)
        db.session.expire_all()
        self.assertEqual(db.session.get(Recording, rid).channel_id, self.b.id)

    def test_the_channel_left_says_the_recording_went_to_a_copy(self):
        rid = self.recording()
        self.feed_dies(rid, REFUSED)
        [ev] = ChannelEvent.query.filter_by(
            channel_id=self.a.id, event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION).all()
        self.assertIn('moved to another account\'s copy of the same stream', ev.detail)

    def test_a_block_moves_it_to_a_copy_and_scores_nothing(self):
        rid = self.recording()
        self.block(self.acct_a)
        moved, rec = self.feed_dies(rid, '', reason='Account "harbor-one" is blocked',
                               block_move=True)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.b.id)
        [move] = self.moves(rid)
        self.assertTrue(move['block_move'] and move['stream_copy'])
        self.assertEqual(self.scored(self.a), [], 'a block counted against the channel')
        self.assertNotIn(self.a.id, self.state.failed_member_ids)
        self.assertEqual(self.seated_on(rid), {self.acct_b.id})

    def test_it_can_come_back_to_an_account_once_its_block_has_ended(self):
        """dev/docs/BUGS.md 2026-12-25 (account left for a block): the account was barred
        for the rest of the recording, though nothing had failed on it."""
        rid = self.recording()
        self.block(self.acct_a)
        self.assertTrue(self.feed_dies(rid, '', reason='blocked', block_move=True)[0])
        self.fill(self.acct_c)
        self.assertFalse(self.feed_dies(rid, REFUSED)[0], 'it went back while the block stood')
        AccountBlock.query.delete()
        db.session.commit()
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved, 'an account left only for a block was never tried again')
        self.assertEqual(rec.channel_id, self.a.id)

    def _a_write_that_fails(self):
        return mock.patch.object(recorder, 'add_recording_event',
                                 side_effect=OperationalError('UPDATE', {}, Exception('disk I/O error')))

    def test_a_move_that_cannot_be_written_leaves_the_seat_where_the_recording_is(self):
        """dev/docs/BUGS.md 2026-12-25 (raise mid-move): it raised into the watchdog with the
        seat on the new account and the row on the old one."""
        rid = self.recording()
        with self._a_write_that_fails(), self.assertLogs('app.recorder', level='ERROR') as logs:
            moved, rec = self.feed_dies(rid, REFUSED)
        self.assertFalse(moved)
        self.assertEqual(rec.channel_id, self.a.id)
        self.assertEqual(self.seated_on(rid), {self.acct_a.id})
        self.assertIn('stays where it was', '\n'.join(logs.output))

    def test_a_block_move_that_cannot_be_written_goes_back_to_the_blocked_account(self):
        """That account refuses a new seat, and the capture is still running on it."""
        rid = self.recording()
        self.block(self.acct_a)
        with self._a_write_that_fails(), self.assertLogs('app.recorder', level='ERROR'):
            moved, rec = self.feed_dies(rid, '', reason='blocked', block_move=True)
        self.assertFalse(moved)
        self.assertEqual(self.seated_on(rid), {self.acct_a.id})
        self.assertTrue(connlim.must_yield_to_block(self.acct_a.id, rid),
                        'the next block check finds nothing to move')

    def test_a_failure_after_the_move_was_written_is_still_a_move(self):
        rid = self.recording()
        with mock.patch('app.health_score.apply_failover_health_observation',
                        side_effect=RuntimeError('scoring failed')), \
                self.assertLogs('app.recorder', level='ERROR'):
            moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved, 'the caller was not told to relaunch on the new channel')
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(self.seated_on(rid), {self.acct_b.id})


class RetryTests(_LiveCase):
    """A dead-stream retry drops the recording's live state and resumes on a new one."""

    def retry(self, rid):
        """What the retry ladder does to the state between two bursts of failures."""
        recorder._active.pop(rid, None)
        self.state = recorder.RecordingState(current_segment_num=2)
        recorder._active[rid] = self.state
        recorder._adopt_copy_memory(rid, self.state)

    def recording(self, channel=None):
        rid = super().recording(channel)
        recorder._adopt_copy_memory(rid, self.state)
        return rid

    def test_a_stream_found_dead_is_still_dead_after_a_retry(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        self.feed_dies(rid, TIMED_OUT)
        self.retry(rid)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertFalse(moved, 'the retry forgot the stream was dead and asked a third account')
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(len(self.moves(rid)), 1)
        self.assertEqual(len(self.notes(rid)), 1, 'the verdict was reached and written twice')

    def test_an_unplaced_departure_is_still_waiting_on_its_answer_after_a_retry(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        self.retry(rid)
        self.assertFalse(self.feed_dies(rid, TIMED_OUT)[0])
        self.assertEqual(self.scored(self.a)[0]['scope'], SCOPE_STREAM)

    def test_an_account_already_left_is_not_gone_back_to_after_a_retry(self):
        rid = self.recording()
        self.feed_dies(rid, REFUSED)
        self.retry(rid)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)

    def test_a_finished_recordings_memory_is_dropped_at_the_next_adoption(self):
        rid = self.recording()
        self.feed_dies(rid, TIMED_OUT)
        recorder._active.pop(rid, None)
        db.session.get(Recording, rid).status = 'COMPLETED'  # vocab-literal-ok: a seed write
        db.session.commit()
        other = super().recording(self.solo)
        recorder._adopt_copy_memory(other, self.state)
        self.assertNotIn(rid, recorder._copy_memory)
        self.assertIn(other, recorder._copy_memory)


class WiringTests(unittest.TestCase):
    """The watchdog's poll loop is driven by the capture tier, not here. These hold the three
    calls the moves above depend on to the loop's source, so removing one is a red test."""

    def test_the_watchdog_marks_the_stream_and_settles_the_answer(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'app', 'watchdog.py')) as fh:
            source = fh.read()
        self.assertEqual(source.count('mark_stream_dead(self.recording_id, seg_channel_id)'), 2,
                         'the offline clip and the last fast-delivery strike each mark it')
        self.assertIn('note_stream_played(self.app, self.recording_id)', source)


class GameTests(_Game):
    """A game listed on three accounts' rows of one stream and on one other channel."""

    def setUp(self):
        super().setUp()
        self.copies = [self.channel(f'Event {n}', score) for n, score in ((1, 50), (2, 95), (3, 90))]
        for n, ch in enumerate(self.copies):
            ch.stream_url = ch.raw_stream_url = f'http://h{n}.example/live/u/p/901.ts'
            ch.provider_stream_id = '901'
        self.wide = self.channel('Sport 2', 40)
        db.session.commit()
        links.create_provider('Pretend', [ch.account_id for ch in self.copies])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        for ch in self.copies:
            self.lists(ch, self.lead_start)
        self.lists(self.wide, self.wide_start, hours=3.5)

    def feed_dies(self, rid, stderr):
        recorder.get_state(rid).last_stderr_tail = stderr
        return self.fail_over(rid)

    def test_a_dead_streams_other_copy_is_never_the_games_next_channel(self):
        """The game's channels come from the Programs search, which lists a stream once
        whichever accounts carry it (dev/changelog/2039). So once the stream is found dead
        its third account's copy is not a channel the game could move to at all: it is never
        taken, and there is no dead copy left in the list to be passed over."""
        first, second, third = self.copies
        rid = self.recording(first)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, second.id, 'the one more try goes to a copy')
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.wide.id,
                         'the game moved to a third account\'s copy of the dead stream')
        last = self.moves(rid)[-1]
        self.assertEqual(last['skipped_dead_stream_channel_ids'], [])
        self.assertNotIn(third.id, [m.get('to_channel_id') for m in self.moves(rid)])
        self.assertNotIn('stream_copy', last)
        scopes = [json.loads(e.extra_data)['scope'] for e in ChannelEvent.query.filter(
            ChannelEvent.event_type == CHANNEL_FAILOVER_HEALTH_OBSERVATION,
            ChannelEvent.channel_id.in_([first.id, second.id])).order_by(ChannelEvent.id)]
        self.assertEqual(scopes, [SCOPE_STREAM, SCOPE_STREAM])


class AlertTests(_StartCase):

    def open_alerts(self, rid):
        return Alert.query.filter(Alert.alert_type == 'RECORDING_CHANNEL_FAILING',
                                  Alert.recording_id == rid,
                                  Alert.dismissed_at.is_(None)).all()

    def later(self, channel=None):
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, name='news',
                                  channel_id=(channel or self.a).id,
                                  start_time=self.now + timedelta(hours=3),
                                  stop_time=self.now + timedelta(hours=4))
        db.session.commit()
        return rec

    def streak(self, *channels):
        for ch in channels:
            db.session.get(Channel, ch.id).consecutive_test_failures = 9
        db.session.commit()

    def test_no_warning_while_another_accounts_copy_is_healthy(self):
        self.streak(self.a)
        rec = self.later()
        evaluate_and_alert_recording(rec, load_config())
        self.assertEqual(self.open_alerts(rec.id), [])

    def test_a_warning_when_no_copy_is_healthy_says_so(self):
        self.streak(self.a, self.b, self.c)
        rec = self.later()
        evaluate_and_alert_recording(rec, load_config())
        [alert] = self.open_alerts(rec.id)
        self.assertIn('no other account carries a healthy copy of the stream', alert.body)

    def test_a_copy_nobody_has_observed_does_not_hold_the_warning_back(self):
        self.streak(self.a)
        for ch in (self.b, self.c):
            db.session.get(Channel, ch.id).health_score = None
        db.session.commit()
        rec = self.later()
        evaluate_and_alert_recording(rec, load_config())
        self.assertEqual(len(self.open_alerts(rec.id)), 1)

    def test_a_test_that_found_the_stream_down_warns_whatever_the_copies_stored(self):
        rec = self.later()
        on_b = self.later(self.b)
        failed = seed.make_channel_test(self.a, all_null=False, status=TEST_STATUS_FAILED,
                                        scope=SCOPE_STREAM,
                                        error_detail='the provider answered with its clip')
        db.session.commit()
        assess_scheduled_recording_impact(self.t.app, failed.id)
        [alert] = self.open_alerts(rec.id)
        self.assertIn('the stream itself is the trouble', alert.body)
        self.assertEqual(len(self.open_alerts(on_b.id)), 1,
                         'a recording on another account\'s copy of a dead stream was not warned')

    def test_a_test_that_failed_for_the_account_holds_off_while_a_copy_is_healthy(self):
        rec = self.later()
        failed = seed.make_channel_test(self.a, all_null=False, status=TEST_STATUS_FAILED,
                                        scope=SCOPE_ACCOUNT, error_detail='401')
        db.session.commit()
        assess_scheduled_recording_impact(self.t.app, failed.id)
        self.assertEqual(self.open_alerts(rec.id), [])

    def test_a_pass_on_one_copy_clears_the_warning_on_a_recording_of_another(self):
        self.streak(self.a, self.b, self.c)
        rec = self.later()
        evaluate_and_alert_recording(rec, load_config())
        self.assertEqual(len(self.open_alerts(rec.id)), 1)
        db.session.get(Channel, self.b.id).consecutive_test_failures = 0
        passed = seed.make_channel_test(self.b, all_null=False, status=TEST_STATUS_COMPLETED)
        db.session.commit()
        assess_scheduled_recording_impact(self.t.app, passed.id)
        self.assertEqual(self.open_alerts(rec.id), [])


class PreCheckTests(_StartCase):

    def check(self, rid):
        self.t.sandbox_config({'channel_testing': {'pre_check': {'enabled': True}}})
        with mock.patch.object(channel_tester, '_pre_check_skip'), \
                mock.patch.object(channel_tester, 'run_channel_test', return_value=None) as run:
            channel_tester.run_pre_check(self.t.app, rid)
        return run

    def later(self):
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, name='news',
                                  channel_id=self.a.id,
                                  start_time=self.now + timedelta(hours=1),
                                  stop_time=self.now + timedelta(hours=2))
        db.session.commit()
        return rec.id

    def test_it_tests_the_recordings_own_row_while_its_account_can_carry_it(self):
        self.b.health_score = self.a.health_score
        db.session.commit()
        run = self.check(self.later())
        self.assertEqual(run.call_args[0][1], self.a.id)

    def test_it_tests_the_copy_the_start_would_use(self):
        self.fill(self.acct_a)
        run = self.check(self.later())
        self.assertEqual(run.call_args[0][1], self.b.id,
                         'the check tested an account the recording would not start on')


class FormatTests(_LiveCase):

    def segment(self, rid, number, channel, resolution, fps):
        seg = RecordingSegment(recording_id=rid, channel_id=channel.id, segment_number=number,
                               file_path=f'/nowhere/seg{number}.ts', started_at=self.now,
                               probe_resolution=resolution, probe_fps=fps, bytes_recorded=10)
        db.session.add(seg)
        db.session.commit()
        return seg

    def check(self, rid, seg, number):
        from app.watchdog import WatchdogThread
        WatchdogThread(rid, self.state, self.t.app)._check_format_pin(seg.id, number)

    def test_a_copy_at_another_format_says_so_on_the_recording_and_both_channels(self):
        rid = self.recording()
        self.segment(rid, 1, self.a, '1280x720', 30.0)
        seg2 = self.segment(rid, 2, self.b, '1920x1080', 60.0)
        self.check(rid, seg2, 2)
        [ev] = self.events(rid, RECORDING_FORMAT_CHANGED)
        self.assertIn('stored as the same provider stream', ev.detail)
        self.assertIn('"harbor-one" and "harbor-two"', ev.detail)
        for ch, other in ((self.a, self.b), (self.b, self.a)):
            [note] = ChannelEvent.query.filter_by(
                channel_id=ch.id, event_type=CHANNEL_COPY_FORMAT_DIFFERS).all()
            self.assertEqual(json.loads(note.extra_data)['other_channel_id'], other.id)
            self.assertIn('may not be the same stream', note.detail)

    def test_two_different_streams_at_two_formats_is_only_a_format_change(self):
        rid = self.recording()
        self.segment(rid, 1, self.a, '1280x720', 30.0)
        seg2 = self.segment(rid, 2, self.solo, '1920x1080', 60.0)
        self.check(rid, seg2, 2)
        [ev] = self.events(rid, RECORDING_FORMAT_CHANGED)
        self.assertNotIn('same provider stream', ev.detail)
        self.assertEqual(ChannelEvent.query.filter_by(
            event_type=CHANNEL_COPY_FORMAT_DIFFERS).count(), 0)


# ---------------------------------------------------------------------------
# A "this copy only" keep-off answer about the recording's game (dev/changelog/2045,
# dev/docs/BUGS.md 2026-12-16): the row it names is left out like one that failed, and used
# only when nothing else can carry the recording.
# ---------------------------------------------------------------------------

class KeptOffAnswerTests(_Case):

    def setUp(self):
        super().setUp()
        self.league, self.event = league_and_game()
        _other_league, self.elsewhere = league_and_game(8802, sport='Darts')

    def test_a_game_answer_covers_its_game_and_no_other(self):
        keep_off(self.event, self.a)
        self.assertEqual(set(channel_avoids.kept_off_rows(self.event.id)), {self.a.id})
        self.assertEqual(channel_avoids.kept_off_rows(self.elsewhere.id), {})
        self.assertEqual(channel_avoids.kept_off_rows(None), {})

    def test_a_league_a_sport_and_an_every_game_answer_each_cover_the_game(self):
        keep_off(self.event, self.a, scope=channel_avoids.AVOID_LEAGUE, league_id=self.league.id)
        keep_off(self.event, self.b, scope=channel_avoids.AVOID_SPORT, sport='Motorsport')
        keep_off(self.event, self.c, scope=channel_avoids.AVOID_ALL)
        self.assertEqual(set(channel_avoids.kept_off_rows(self.event.id)),
                         {self.a.id, self.b.id, self.c.id})
        self.assertEqual(set(channel_avoids.kept_off_rows(self.elsewhere.id)), {self.c.id})

    def test_an_every_copy_answer_is_not_a_row_to_leave_out(self):
        channel_avoids.keep([self.a.id], channel_avoids.AVOID_GAME, channel_avoids.REACH_STREAM,
                            channel_avoids.REASON_PICTURE, '', channel_avoids.SOURCE_REMOVE,
                            event_id=self.event.id)
        db.session.commit()
        self.assertEqual(channel_avoids.kept_off_rows(self.event.id), {})

    def test_the_stand_in_is_the_best_row_that_is_not_kept_off(self):
        keep_off(self.event, self.a)
        got = channel_avoids.stand_ins([(self.event.id, self.a.id), (self.event.id, self.b.id),
                                        (self.elsewhere.id, self.a.id)])
        self.assertEqual({k: row.id for k, row in got.items()},
                         {(self.event.id, self.a.id): self.b.id})
        keep_off(self.event, self.b)
        got = channel_avoids.stand_ins([(self.event.id, self.a.id)])
        self.assertEqual(got[(self.event.id, self.a.id)].id, self.c.id)

    def test_a_stream_whose_every_row_is_kept_off_has_no_stand_in(self):
        keep_off(self.event, self.a, self.b, self.c)
        self.assertEqual(channel_avoids.stand_ins([(self.event.id, self.a.id)]), {})

    def test_a_recording_of_no_game_reads_no_answers(self):
        keep_off(self.event, self.a)
        rec = seed.make_recording(channel_id=self.a.id)
        db.session.commit()
        self.assertEqual(recording_copies.kept_off_for(rec), frozenset())
        of_game(rec.id, self.event)
        self.assertEqual(recording_copies.kept_off_for(rec), frozenset({self.a.id}))

    def test_a_snapshot_a_person_removed_names_no_game(self):
        keep_off(self.event, self.a)
        rec = seed.make_recording(channel_id=self.a.id)
        db.session.commit()
        of_game(rec.id, self.event)
        db.session.get(RecordingSports, rec.id).removed_at = self.now
        db.session.commit()
        self.assertEqual(recording_copies.kept_off_for(rec), frozenset())


class KeptOffStartTests(_StartCase):
    """`a` scores 70, `b` 90 and `c` 60, one stream on three accounts."""

    def setUp(self):
        super().setUp()
        self.league, self.event = league_and_game()

    def game_recording(self, channel=None):
        rid = self.scheduled(channel)
        of_game(rid, self.event)
        return rid

    def last_resort(self, rid):
        return [e for e in self.events(rid, DIAGNOSTICS)
                if json.loads(e.extra_data or '{}').get('kind') == 'kept_off_last_resort']

    def test_it_starts_on_another_accounts_row_and_says_why(self):
        keep_off(self.event, self.a)
        # Level scores: nothing but the answer moves it.
        for ch in (self.a, self.b, self.c):
            ch.health_score = 70
        db.session.commit()
        rid = self.game_recording()
        rec, rearm = self.start(rid)
        self.assertNotEqual(rec.channel_id, self.a.id)
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)
        self.assertFalse(rearm.called)
        self.assertNotIn(self.acct_a.id, self.seated_on(rid))
        [ev] = self.events(rid, RECORDING_MOVED_TO_COPY)
        self.assertIn('you kept this copy on account "harbor-one" off this game', ev.detail)
        self.assertEqual(self.last_resort(rid), [])

    def test_a_better_score_never_moves_it_onto_the_kept_off_row(self):
        keep_off(self.event, self.b)
        rid = self.game_recording()
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a.id, 'b scores higher and is the row removed')
        self.assertEqual(self.events(rid, RECORDING_MOVED_TO_COPY), [])

    def test_without_the_answer_the_better_row_still_takes_it(self):
        rid = self.game_recording()
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)

    def test_a_full_account_never_sends_it_to_the_kept_off_row(self):
        keep_off(self.event, self.b)
        self.fill(self.acct_a)
        rid = self.game_recording()
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.c.id)

    def test_with_nothing_else_it_records_on_the_kept_off_row_and_says_so_once(self):
        keep_off(self.event, self.a)
        self.fill(self.acct_b)
        self.fill(self.acct_c, holder=999998)
        rid = self.game_recording()
        rec, rearm = self.start(rid)
        self.assertEqual(rec.channel_id, self.a.id)
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS, 'a last resort, never a refusal')
        [note] = self.last_resort(rid)
        self.assertIn('you kept this copy off this game', note.detail)
        self.assertIn('rather than not recording', note.detail)
        recorder._note_kept_off_start(rid, self.a.id)
        self.assertEqual(len(self.last_resort(rid)), 1)

    def test_a_full_account_with_only_kept_off_rows_elsewhere_takes_one_and_says_so(self):
        keep_off(self.event, self.b, self.c)
        self.fill(self.acct_a)
        rid = self.game_recording()
        rec, rearm = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id, 'a last resort, never a wait')
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)
        self.assertFalse(rearm.called)
        [ev] = self.events(rid, RECORDING_MOVED_TO_COPY)
        self.assertIn('you kept this copy off this game', ev.detail)
        self.assertTrue(json.loads(ev.extra_data)['kept_off_last_resort'])
        self.assertEqual(self.last_resort(rid), [], 'the move\'s own event says it')

    def test_a_kept_off_row_that_moved_elsewhere_writes_no_last_resort_note(self):
        keep_off(self.event, self.a)
        rid = self.game_recording()
        self.start(rid)
        self.assertEqual(self.last_resort(rid), [])

    def test_the_check_before_it_tests_the_row_the_start_would_use(self):
        keep_off(self.event, self.a)
        rid = self.game_recording()
        rec = db.session.get(Recording, rid)
        kept = recording_copies.kept_off_for(rec)
        target = recording_copies.start_target(self.a, rid, load_config(), kept_off=kept)
        self.assertFalse(target.own)
        self.assertTrue(target.kept_off)
        self.assertEqual(target.channel.id, self.b.id)
        self.assertIn('off this game', target.why)

    def test_an_answer_about_another_game_changes_nothing(self):
        _league, other = league_and_game(8802)
        keep_off(other, self.b)
        rid = self.game_recording()
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)


class KeptOffMoveTests(_LiveCase):

    def setUp(self):
        super().setUp()
        self.league, self.event = league_and_game()

    def game_recording(self, channel=None):
        rid = self.recording(channel)
        of_game(rid, self.event)
        return rid

    def test_a_dead_feed_passes_the_kept_off_row_over(self):
        keep_off(self.event, self.b)
        rid = self.game_recording()
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id, 'b scores higher and is the row removed')
        [move] = self.moves(rid)
        self.assertFalse(move['kept_off_last_resort'])

    def test_without_the_answer_it_moves_to_the_better_row(self):
        rid = self.game_recording()
        _moved, rec = self.feed_dies(rid, REFUSED)
        self.assertEqual(rec.channel_id, self.b.id)

    def test_with_nothing_else_left_it_takes_the_kept_off_row_and_says_so(self):
        keep_off(self.event, self.b, self.c)
        rid = self.game_recording()
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved, 'a last resort, never a refusal')
        self.assertIn(rec.channel_id, (self.b.id, self.c.id))
        [move] = self.moves(rid)
        self.assertTrue(move['kept_off_last_resort'])
        self.assertIn('you kept this copy off this game',
                      self.events(rid, recorder.GROUP_FAILOVER)[0].detail)


if __name__ == '__main__':
    unittest.main()
