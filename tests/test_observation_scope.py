"""The scope of a health observation: a fact about the stream reaches every copy's score, a
fact about one account stays on its own row (dev/docs/DESIGN-provider-streams.md sections 4
and 5, dev/changelog/1883).

What this file pins:

  - ScopeOfOutcomeTests: every outcome the one classifier can give has a named scope, and a
    new outcome cannot land in one by default.
  - OneClassifierTests: the tester, the account's stream check, the watchdog's departures and
    the relay's read the same function, and every feed verdict a play leaves by has a scope.
  - StreamFactReachesCopiesTests: a test that played, or met the offline clip, moves every
    copy's score and failing streak; a refused login, a dead host and a failure that could be
    either move the row they happened on and nothing else.
  - ReplayFidelityTests: on every copy, a replay of its ledger with nothing excluded gives the
    number the live blends left there. Without that every rollback invents a number.
  - UndoReachesCopiesTests: stepping back, resetting and deleting a stream's fact replays
    every copy, and the confirm dialog's preview counts them.
  - RaiseScopeTests: an unconfirmed failure settled as the stream's enters the other copies'
    scores; a scope is raised at most once.
  - ClusterChangeTests: a row that leaves or joins an observed stream is replayed, the
    obligation is a row written with the fold's own change, and a run that stopped between
    the two says so when it is picked up.
  - EventScopeTests: the event-borne observations carry their scope and follow it.

URL duplicates stand in for provider copies throughout: the fold stores both the same way.
No network, no ffmpeg.
Run standalone:
  python3 -m unittest tests.test_observation_scope
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, duplicate_streams  # noqa: E402
from app import output_feed, stream_check, stream_outcome  # noqa: E402
from app.channel_tester import PLACEHOLDER_DETAIL, TestSignals  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    CHANNEL_FAILOVER_HEALTH_OBSERVATION, CHANNEL_HEALTH_RECOMPUTED,
    CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION, Channel, ChannelEvent, ChannelTest,
    HealthRescorePending, SCOPE_ACCOUNT, SCOPE_STATUSES, SCOPE_STREAM, SCOPE_UNCONFIRMED,
    TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from app.health_recompute import (  # noqa: E402
    SOURCE_PLACEHOLDER, SOURCE_TEST, apply_rollback, apply_test_deletion, observation_ledger,
    preview_test_deletion, raise_scope, replay, rollback_preview, settle_stream_changes)
from app.health_score import (  # noqa: E402
    apply_failover_health_observation, apply_placeholder_health_observation,
    apply_play_health_observation, apply_test_health_observation)
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402

REFUSED = 'Server returned 401 Unauthorized (authorization failed)'
NO_HOST = 'Failed to resolve hostname streams.example: Name or service not known'
TIMED_OUT = 'Connection timed out'


class _Case(unittest.TestCase):
    """One stream on two accounts (`a` and `b`, the same stream URL), and a channel of account
    A's own that shares its stream with nobody (`solo`)."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.ctx = self.t.app.app_context()
        self.ctx.push()
        self.acct_a = seed.make_account(name='harbor-one')
        self.acct_b = seed.make_account(name='harbor-two')
        self.a = seed.make_channel(self.acct_a, name='Harbor News')
        self.b = seed.make_channel(self.acct_b, name='Harbor News HD')
        self.solo = seed.make_channel(self.acct_a, name='Harbor Weather')
        self._same_stream(self.a, self.b)
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        self.cfg = load_config()
        self._age = 600

    def tearDown(self):
        self.ctx.pop()
        self.t.cleanup()

    @staticmethod
    def _same_stream(*channels):
        for ch in channels:
            ch.stream_url = ch.raw_stream_url = 'http://streams.example/live/u/p/501.ts'

    def observe(self, channel, status=TEST_STATUS_COMPLETED, stderr='', placeholder=False,
                 frame_pct=100.0):
        """One finished test put through the real blending path. Each call is later than the
        last, so the order written is the order observed."""
        self._age -= 10
        played = status == TEST_STATUS_COMPLETED
        ct = seed.make_channel_test(
            channel, status=status, connected=played, duration_seconds=120,
            frame_pct=frame_pct if played else None, drop_count=0,
            error_detail=(f'{PLACEHOLDER_DETAIL}: finite clip' if placeholder else (stderr or None)))
        ct.test_started_at = datetime.utcnow() - timedelta(minutes=self._age)
        db.session.commit()
        apply_test_health_observation(
            self.t.app, ct.id, signals=TestSignals(stderr=stderr, placeholder=placeholder))
        db.session.expire_all()
        return db.session.get(ChannelTest, ct.id)

    def row(self, channel):
        db.session.expire_all()
        return db.session.get(Channel, channel.id)

    def score(self, channel):
        return self.row(channel).health_score

    def assert_replay_matches(self, channel):
        row = self.row(channel)
        got, count, _ = replay(observation_ledger(row.id, self.cfg), self.cfg)
        if row.health_score is None:
            self.assertIsNone(got)
        else:
            self.assertAlmostEqual(got, row.health_score, places=6)
        self.assertEqual(count, row.health_score_sample_count or 0)


class ScopeOfOutcomeTests(unittest.TestCase):

    def test_every_outcome_has_a_named_scope(self):
        want = {
            stream_outcome.OUT_PLAYED: SCOPE_STREAM,
            stream_outcome.OUT_OFFLINE: SCOPE_STREAM,
            stream_outcome.OUT_REFUSED: SCOPE_ACCOUNT,
            stream_outcome.OUT_NO_HOST: SCOPE_ACCOUNT,
            stream_outcome.OUT_UNREACHABLE: SCOPE_ACCOUNT,
            stream_outcome.OUT_NOT_FOUND: SCOPE_UNCONFIRMED,
            stream_outcome.OUT_HTTP_ERROR: SCOPE_UNCONFIRMED,
            stream_outcome.OUT_NO_ANSWER: SCOPE_UNCONFIRMED,
            stream_outcome.OUT_NO_DATA: SCOPE_UNCONFIRMED,
            stream_outcome.OUT_NOT_RUN: None,
            stream_outcome.OUT_INTERRUPTED: None,
        }
        self.assertEqual(set(want), set(stream_outcome.OUTCOMES))
        for outcome, scope in want.items():
            self.assertEqual(stream_outcome.scope_of(outcome), scope, outcome)

    def test_an_outcome_nobody_named_is_an_error_not_a_default(self):
        with self.assertRaises(ValueError):
            stream_outcome.scope_of('buffering_forever')

    def test_only_the_streams_reaches_the_copies_and_an_unknown_scope_is_an_error(self):
        self.assertTrue(stream_outcome.reaches_copies(SCOPE_STREAM))
        for scope in (SCOPE_ACCOUNT, SCOPE_UNCONFIRMED, None):
            self.assertFalse(stream_outcome.reaches_copies(scope))
        with self.assertRaises(ValueError):
            stream_outcome.reaches_copies('provider')

    def test_every_scope_has_words(self):
        self.assertEqual(set(stream_outcome.SCOPE_WORDS), set(SCOPE_STATUSES))
        self.assertEqual(set(stream_outcome.SCOPE_SHORT), set(SCOPE_STATUSES))

    def test_a_departure_is_read_from_ffmpegs_own_words(self):
        self.assertEqual(stream_outcome.departure_scope(REFUSED), SCOPE_ACCOUNT)
        self.assertEqual(stream_outcome.departure_scope(NO_HOST), SCOPE_ACCOUNT)
        self.assertEqual(stream_outcome.departure_scope('Connection refused'), SCOPE_ACCOUNT)
        self.assertEqual(stream_outcome.departure_scope('Server returned 404 Not Found'),
                         SCOPE_UNCONFIRMED)
        self.assertEqual(stream_outcome.departure_scope(TIMED_OUT), SCOPE_UNCONFIRMED)
        self.assertEqual(stream_outcome.departure_scope(''), SCOPE_UNCONFIRMED)
        self.assertEqual(stream_outcome.departure_scope(None), SCOPE_UNCONFIRMED)


class OneClassifierTests(unittest.TestCase):

    def test_the_accounts_stream_check_reads_the_shared_classifier(self):
        self.assertIs(stream_check.classify, stream_outcome.classify)
        self.assertIs(stream_check.stored_outcome, stream_outcome.stored_outcome)
        self.assertIs(stream_check.OUT_ACCOUNT_LEVEL, stream_outcome.OUT_ACCOUNT_LEVEL)

    def test_every_feed_verdict_a_play_leaves_by_has_a_scope(self):
        for reason in output_feed.FEED_VERDICTS:
            self.assertIn(output_feed._departure_scope(reason, ''), SCOPE_STATUSES, reason)

    def test_a_plays_departure_follows_the_recorders_table(self):
        scope = output_feed._departure_scope
        self.assertEqual(scope(output_feed.REASON_PLACEHOLDER, ''), SCOPE_STREAM)
        self.assertEqual(scope(output_feed.REASON_TOO_FAST, ''), SCOPE_STREAM)
        self.assertEqual(scope(output_feed.REASON_FFMPEG_EXITED,
                               f'ffmpeg exited with code 1: {REFUSED}'), SCOPE_ACCOUNT)
        self.assertEqual(scope(output_feed.REASON_CONNECT_TIMEOUT, NO_HOST), SCOPE_ACCOUNT)
        self.assertEqual(scope(output_feed.REASON_FFMPEG_EXITED, 'ffmpeg exited with code 1'),
                         SCOPE_UNCONFIRMED)
        self.assertEqual(scope(output_feed.REASON_NO_DATA, 'no data for 30s'), SCOPE_UNCONFIRMED)

    def test_nothing_blends_a_channels_score_past_the_shared_blend(self):
        """A writer that calls blend_health_score() on one channel row skips the copies. The
        callers allowed to: the shared blend itself, the group's own score (a group is no
        stream), a replay, and the one-time backfill of scores that predate scopes."""
        import re
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app')
        # health_score.py: the definition, the shared blend's three calls (the row, the
        # stream's own score, each copy), the group's score.
        allowed = {'health_score.py': 5, 'health_recompute.py': 1, 'migrations.py': 1}
        found = {}
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if not name.endswith('.py'):
                    continue
                with open(os.path.join(dirpath, name), encoding='utf-8') as fh:
                    calls = len(re.findall(r'(?<![\w`])blend_health_score\(\s*\w', fh.read()))
                if calls:
                    found[name] = calls
        self.assertEqual(found, allowed)

    def test_an_end_that_is_no_verdict_has_no_scope(self):
        with self.assertRaises(ValueError):
            output_feed._departure_scope(output_feed.REASON_CLIENT_GONE, '')


class StreamFactReachesCopiesTests(_Case):

    def test_a_test_that_played_scores_every_copy(self):
        ct = self.observe(self.a)
        self.assertEqual(ct.scope, SCOPE_STREAM)
        self.assertIsNotNone(self.score(self.a))
        self.assertAlmostEqual(self.score(self.b), self.score(self.a), places=6)
        self.assertIsNone(self.score(self.solo))
        self.assertTrue(self.row(self.a).stream_observed)
        self.assertTrue(self.row(self.b).stream_observed)
        self.assertEqual(json.loads(ct.blend_breakdown)['shared_with'], [self.b.id])

    def test_the_copys_history_names_where_the_fact_came_from(self):
        ct = self.observe(self.a)
        ledger = observation_ledger(self.b.id, self.cfg)
        self.assertEqual([o.key for o in ledger], [(SOURCE_TEST, ct.id)])
        self.assertEqual(ledger[0].scope, SCOPE_STREAM)
        self.assertIn('"Harbor News" on harbor-one, a copy of the same stream', ledger[0].label)

    def test_a_refused_login_stays_on_its_own_copy(self):
        ct = self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        self.assertEqual(ct.scope, SCOPE_ACCOUNT)
        self.assertIsNotNone(self.score(self.a))
        self.assertIsNone(self.score(self.b))
        self.assertFalse(self.row(self.b).stream_observed)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        self.assertEqual(self.row(self.b).consecutive_test_failures, 0)
        self.assertEqual(observation_ledger(self.b.id, self.cfg), [])

    def test_a_host_that_does_not_resolve_stays_on_its_own_copy(self):
        ct = self.observe(self.a, TEST_STATUS_FAILED, stderr=NO_HOST)
        self.assertEqual(ct.scope, SCOPE_ACCOUNT)
        self.assertIsNone(self.score(self.b))

    def test_a_failure_that_could_be_either_stays_on_its_own_copy(self):
        ct = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        self.assertEqual(ct.scope, SCOPE_UNCONFIRMED)
        self.assertIsNone(self.score(self.b))
        self.assertEqual(self.row(self.b).consecutive_test_failures, 0)

    def test_the_offline_clip_fails_every_copy(self):
        ct = self.observe(self.a, TEST_STATUS_FAILED, placeholder=True)
        self.assertEqual(ct.scope, SCOPE_STREAM)
        self.assertAlmostEqual(self.score(self.b), self.score(self.a), places=6)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        self.assertEqual(self.row(self.b).consecutive_test_failures, 1)

    def test_a_pass_on_one_copy_ends_the_streak_on_all_of_them(self):
        self.observe(self.a, TEST_STATUS_FAILED, placeholder=True)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        self.assertEqual(self.row(self.b).consecutive_test_failures, 2)
        self.observe(self.a)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 0)
        self.assertEqual(self.row(self.b).consecutive_test_failures, 0)

    def test_the_copy_on_the_account_that_keeps_refusing_sits_below_its_sibling(self):
        self.observe(self.a)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        self.observe(self.a)
        self.assertGreater(self.score(self.a), self.score(self.b))

    def test_a_channel_with_no_copies_is_scored_as_before(self):
        ct = self.observe(self.solo)
        self.assertEqual(ct.scope, SCOPE_STREAM)
        self.assertNotIn('shared_with', json.loads(ct.blend_breakdown))
        self.assertIsNone(self.score(self.a))

    def test_an_observation_stored_before_scopes_is_its_own_rows(self):
        ct = self.observe(self.a)
        ct.scope = None
        db.session.commit()
        self.assertEqual(observation_ledger(self.b.id, self.cfg), [])
        self.assertEqual(len(observation_ledger(self.a.id, self.cfg)), 1)


class ReplayFidelityTests(_Case):

    def test_a_replay_gives_the_stored_number_on_every_copy(self):
        self.observe(self.a, frame_pct=70.0)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        self.observe(self.b, frame_pct=95.0)
        self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        self.observe(self.a, TEST_STATUS_FAILED, placeholder=True)
        self.observe(self.b)
        for ch in (self.a, self.b, self.solo):
            self.assert_replay_matches(ch)
        self.assertNotAlmostEqual(self.score(self.a), self.score(self.b), places=3)

    def test_the_streak_replays_to_what_the_blends_left(self):
        from app.health_recompute import recompute_failure_streak
        self.observe(self.a)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        self.observe(self.a, TEST_STATUS_FAILED, placeholder=True)
        for ch in (self.a, self.b):
            self.assertEqual(recompute_failure_streak(ch.id),
                             self.row(ch).consecutive_test_failures, ch.name)
        self.assertEqual(self.row(self.b).consecutive_test_failures, 2)


class UndoReachesCopiesTests(_Case):

    def test_stepping_back_a_streams_fact_on_one_copy_replays_the_other(self):
        self.observe(self.a)
        preview = rollback_preview(self.row(self.b), self.cfg)
        self.assertEqual(preview['next']['copies'], 1)
        self.assertEqual(preview['copies'], 1)
        result = apply_rollback(self.row(self.b), 'step_back', self.cfg)
        db.session.commit()
        self.assertEqual(result['copies_recomputed'], 1)
        self.assertIsNone(self.score(self.b))
        self.assertIsNone(self.score(self.a))
        self.assertFalse(self.row(self.a).stream_observed)
        event = ChannelEvent.query.filter_by(channel_id=self.a.id,
                                             event_type=CHANNEL_HEALTH_RECOMPUTED).one()
        self.assertIn('taken out of the score on another copy', event.detail)

    def test_a_fact_taken_out_on_one_copy_stays_out_when_that_copy_leaves(self):
        """The exclusion lives on the row the observation does. Stored on the copy the person
        clicked, it would stop applying the day that copy left the stream."""
        from app.database import ChannelHealthExclusion
        ct = self.observe(self.a)
        apply_rollback(self.row(self.b), 'step_back', self.cfg)
        db.session.commit()
        row = ChannelHealthExclusion.query.one()
        self.assertEqual((row.channel_id, row.source_id), (self.a.id, ct.id))
        b = self.row(self.b)
        b.stream_url = b.raw_stream_url = 'http://streams.example/live/u/p/777.ts'
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        self.assertIsNone(self.score(self.a))
        self.assertTrue(observation_ledger(self.a.id, self.cfg)[0].excluded)

    def test_stepping_back_an_accounts_fact_moves_nothing_else(self):
        self.observe(self.a)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        before = self.score(self.a)
        preview = rollback_preview(self.row(self.b), self.cfg)
        self.assertEqual(preview['next']['copies'], 0)
        result = apply_rollback(self.row(self.b), 'step_back', self.cfg)
        db.session.commit()
        self.assertEqual(result['copies_recomputed'], 0)
        self.assertAlmostEqual(self.score(self.a), before, places=6)
        self.assertAlmostEqual(self.score(self.b), before, places=6)

    def test_a_reset_takes_the_streams_facts_out_of_every_copy_and_leaves_their_own(self):
        self.observe(self.a)
        self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        apply_rollback(self.row(self.b), 'reset', self.cfg)
        db.session.commit()
        self.assertIsNone(self.score(self.b))
        ledger = observation_ledger(self.a.id, self.cfg)
        self.assertEqual([(o.scope, o.excluded) for o in ledger],
                         [(SCOPE_STREAM, True), (SCOPE_ACCOUNT, False)])
        self.assert_replay_matches(self.a)

    def test_deleting_a_streams_test_replays_the_other_copy(self):
        self.observe(self.b, frame_pct=60.0)
        ct = self.observe(self.a)
        self.assertEqual(preview_test_deletion(self.row(self.a), ct, self.cfg)['copies'], 1)
        apply_test_deletion(self.row(self.a), ct, self.cfg)
        db.session.commit()
        for ch in (self.a, self.b):
            self.assertEqual(len(observation_ledger(ch.id, self.cfg)), 1)
            self.assert_replay_matches(ch)
        self.assertAlmostEqual(self.score(self.a), self.score(self.b), places=6)


class RaiseScopeTests(_Case):

    def test_a_failure_confirmed_as_the_streams_reaches_the_other_copy(self):
        self.observe(self.b)
        ct = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        before_a, before_b = self.score(self.a), self.score(self.b)
        self.assertGreater(before_b, before_a)
        raise_scope(SOURCE_TEST, ct.id, SCOPE_STREAM, self.cfg)
        db.session.commit()
        self.assertEqual(db.session.get(ChannelTest, ct.id).scope, SCOPE_STREAM)
        self.assertAlmostEqual(self.score(self.a), before_a, places=6)
        self.assertAlmostEqual(self.score(self.b), before_a, places=6)
        self.assertEqual(self.row(self.b).consecutive_test_failures, 1)
        self.assert_replay_matches(self.b)

    def test_a_failure_settled_as_the_accounts_moves_no_number(self):
        self.observe(self.b)
        ct = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        before_a, before_b = self.score(self.a), self.score(self.b)
        raise_scope(SOURCE_TEST, ct.id, SCOPE_ACCOUNT, self.cfg)
        db.session.commit()
        self.assertEqual(db.session.get(ChannelTest, ct.id).scope, SCOPE_ACCOUNT)
        self.assertAlmostEqual(self.score(self.a), before_a, places=6)
        self.assertAlmostEqual(self.score(self.b), before_b, places=6)

    def test_a_scope_is_raised_at_most_once_and_only_from_unconfirmed(self):
        ct = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        raise_scope(SOURCE_TEST, ct.id, SCOPE_ACCOUNT, self.cfg)
        db.session.commit()
        with self.assertRaises(ValueError):
            raise_scope(SOURCE_TEST, ct.id, SCOPE_STREAM, self.cfg)
        with self.assertRaises(ValueError):
            raise_scope(SOURCE_TEST, self.observe(self.a).id, SCOPE_ACCOUNT, self.cfg)
        with self.assertRaises(ValueError):
            raise_scope(SOURCE_TEST, ct.id, SCOPE_UNCONFIRMED, self.cfg)
        with self.assertRaises(ValueError):
            raise_scope(SOURCE_PLACEHOLDER, 1, SCOPE_STREAM, self.cfg)

    def test_an_event_borne_failure_is_raised_where_it_is_stored(self):
        rec = seed.make_recording(status='IN_PROGRESS', channel_id=self.a.id)
        db.session.commit()
        apply_failover_health_observation(self.t.app, self.a.id, rec.id, reason='dead stream',
                                          stderr_tail=TIMED_OUT)
        event = ChannelEvent.query.filter_by(
            event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION).one()
        self.assertIsNone(self.score(self.b))
        from app.health_recompute import SOURCE_FAILOVER
        raise_scope(SOURCE_FAILOVER, event.id, SCOPE_STREAM, self.cfg)
        db.session.commit()
        self.assertEqual(json.loads(db.session.get(ChannelEvent, event.id).extra_data)['scope'],
                         SCOPE_STREAM)
        self.assertAlmostEqual(self.score(self.b), self.score(self.a), places=6)


class ClusterChangeTests(_Case):

    def _leave(self, channel):
        channel = self.row(channel)
        channel.stream_url = channel.raw_stream_url = f'http://streams.example/live/u/p/9{channel.id}.ts'
        db.session.commit()

    def test_a_copy_that_leaves_an_observed_stream_stops_reading_its_facts(self):
        self.observe(self.a)
        self.assertIsNotNone(self.score(self.b))
        self._leave(self.b)
        duplicate_streams.recompute_and_commit()
        self.assertIsNone(self.score(self.b))
        self.assertFalse(self.row(self.b).stream_observed)
        self.assertIsNotNone(self.score(self.a))
        self.assertEqual(HealthRescorePending.query.count(), 0)
        event = ChannelEvent.query.filter_by(channel_id=self.b.id,
                                             event_type=CHANNEL_HEALTH_RECOMPUTED).one()
        self.assertIn('gained or lost a copy', event.detail)

    def test_a_copy_that_joins_an_observed_stream_reads_its_facts(self):
        self.observe(self.a)
        late = self.row(self.solo)
        self._same_stream(late)
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        self.assertAlmostEqual(self.score(self.solo), self.score(self.a), places=6)
        self.assertTrue(self.row(self.solo).stream_observed)
        self.assert_replay_matches(self.solo)

    def test_a_fold_that_moves_no_observed_stream_queues_nothing(self):
        self.observe(self.solo)
        self._leave(self.b)
        duplicate_streams.recompute()
        db.session.commit()
        self.assertEqual(HealthRescorePending.query.count(), 0)

    def test_the_obligation_is_written_with_the_fold_and_a_stopped_run_says_so(self):
        self.observe(self.a)
        self._leave(self.b)
        # The fold's own unit, and then the process stops before the replays run.
        duplicate_streams.recompute()
        db.session.commit()
        self.assertEqual({p.channel_id for p in HealthRescorePending.query},
                         {self.a.id, self.b.id})
        self.assertIsNotNone(self.score(self.b))
        with self.assertLogs('app.health_recompute', level='WARNING') as logs:
            self.assertEqual(settle_stream_changes(self.cfg, resumed=True), 2)
        self.assertIn('still owed a recompute', '\n'.join(logs.output))
        self.assertIsNone(self.score(self.b))
        self.assertEqual(HealthRescorePending.query.count(), 0)
        self.assertEqual(settle_stream_changes(self.cfg, resumed=True), 0)

    def test_settling_twice_gives_the_same_number(self):
        self.observe(self.a, frame_pct=80.0)
        self.observe(self.b)
        before = self.score(self.a)
        for _ in range(2):
            db.session.add(HealthRescorePending(channel_id=self.a.id))
            db.session.commit()
            settle_stream_changes(self.cfg)
            self.assertAlmostEqual(self.score(self.a), before, places=6)

    def test_a_queued_channel_that_was_deleted_is_skipped(self):
        db.session.add(HealthRescorePending(channel_id=987654))
        db.session.commit()
        self.assertEqual(settle_stream_changes(self.cfg), 0)
        self.assertEqual(HealthRescorePending.query.count(), 0)

    def test_a_replay_says_how_many_observations_stopped_counting(self):
        """A copy that leaves keeps what it observed itself, and the line on its timeline
        names what a replay could not carry."""
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        pruned = self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        self.observe(self.a)
        db.session.delete(pruned)       # retention's delete: the row goes, the score keeps it
        db.session.commit()
        self._leave(self.b)
        duplicate_streams.recompute_and_commit()
        self.assertIsNotNone(self.score(self.b))
        event = ChannelEvent.query.filter_by(channel_id=self.b.id,
                                             event_type=CHANNEL_HEALTH_RECOMPUTED).one()
        # The pass it read from the copy it left, and its own pruned test.
        self.assertIn('2 observations it counted before no longer count', event.detail)
        self.assertEqual(json.loads(event.extra_data)['no_longer_counted'], 2)

    def test_a_copy_left_with_nothing_on_record_says_its_score_was_cleared(self):
        self.observe(self.a)
        self._leave(self.b)
        duplicate_streams.recompute_and_commit()
        event = ChannelEvent.query.filter_by(channel_id=self.b.id,
                                             event_type=CHANNEL_HEALTH_RECOMPUTED).one()
        self.assertIn('Health score cleared', event.detail)
        self.assertIn('no observation on record is left to count', event.detail)


class DeleteReachesCopiesTests(_Case):
    """A deleted channel's facts about its stream stay with the stream while another account
    carries it (dev/changelog/2042): they move to a row that stays, in the request that
    deleted it, and that row's score still counts them."""

    def test_deleting_an_account_keeps_what_it_saw_of_the_stream(self):
        passed = self.observe(self.a)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        a_id, b_id, acct_id, passed_id = self.a.id, self.b.id, self.acct_a.id, passed.id
        with_pass = self.score(self.b)
        db.session.remove()
        resp = self.t.client.delete(f'/api/accounts/{acct_id}')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        db.session.remove()
        self.assertIsNone(db.session.get(Channel, a_id))
        b = db.session.get(Channel, b_id)
        self.assertAlmostEqual(b.health_score, with_pass, places=6)
        self.assertEqual(db.session.get(ChannelTest, passed_id).channel_id, b_id)
        self.assertEqual([o.scope for o in observation_ledger(b_id, self.cfg)],
                         [SCOPE_STREAM, SCOPE_ACCOUNT])
        self.assertTrue(b.stream_observed)
        self.assertEqual(HealthRescorePending.query.count(), 0,
                         'the request queued the replay and never ran it')

    def test_channels_about_to_go_queue_their_surviving_copies_only(self):
        self.observe(self.a)
        self.observe(self.solo)
        queued = duplicate_streams.queue_rescores_for_deleted([self.a.id, self.solo.id])
        self.assertEqual(queued, 1)
        self.assertEqual([p.channel_id for p in HealthRescorePending.query], [self.b.id])

    def test_a_channel_nobody_observed_queues_nothing(self):
        self.assertEqual(duplicate_streams.queue_rescores_for_deleted([self.a.id]), 0)


class DepartureStderrTests(unittest.TestCase):
    """What a recording's move off a feed is judged on is the read it is leaving, never an
    earlier segment's."""

    def test_the_open_segments_spool_is_read_and_left_in_place(self):
        import tempfile
        from app.recorder import RecordingState, departure_stderr
        with tempfile.NamedTemporaryFile('w', suffix='.log', delete=False) as fh:
            fh.write(f'[http @ 0x1] HTTP error 401 Unauthorized\n{REFUSED}\n')
        self.addCleanup(os.unlink, fh.name)
        state = RecordingState(stderr_path=fh.name, last_stderr_tail=TIMED_OUT)
        self.assertEqual(stream_outcome.departure_scope(departure_stderr(state)), SCOPE_ACCOUNT)
        self.assertTrue(os.path.exists(fh.name))

    def test_a_closed_segment_is_judged_on_what_its_collect_returned(self):
        from app.recorder import RecordingState, departure_stderr
        state = RecordingState(last_stderr_tail=NO_HOST)
        self.assertEqual(stream_outcome.departure_scope(departure_stderr(state)), SCOPE_ACCOUNT)

    def test_with_nothing_to_read_the_failure_is_nobodys_yet(self):
        from app.recorder import RecordingState, departure_stderr
        self.assertEqual(departure_stderr(None), '')
        self.assertEqual(stream_outcome.departure_scope(departure_stderr(RecordingState())),
                         SCOPE_UNCONFIRMED)

    def test_a_second_collect_keeps_what_the_first_one_read(self):
        """A give-up collects again after the stall handling closed the segment; the second
        collect has no spool and blanked the tail, so a refused login was scored as a failure
        nobody could place (dev/docs/BUGS.md 2026-12-06)."""
        import tempfile
        from unittest import mock
        from app import recorder
        with tempfile.NamedTemporaryFile('w', suffix='.log', delete=False) as fh:
            fh.write(f'{REFUSED}\n')
        state = recorder.RecordingState(stderr_path=fh.name)
        with mock.patch.object(recorder, 'get_state', return_value=state):
            first = recorder.collect_segment_diagnostics(1)
            second = recorder.collect_segment_diagnostics(1)
        self.assertIn('401', first[1])
        self.assertEqual(second[1], '')
        self.assertEqual(stream_outcome.departure_scope(recorder.departure_stderr(state)), SCOPE_ACCOUNT)

    def test_a_new_segment_forgets_the_last_ones_stderr(self):
        """Read from the source: the tail is cleared where the next spool is taken, and set
        by the one function that consumes a spool."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'app', 'recorder.py'), encoding='utf-8') as fh:
            src = fh.read()
        self.assertIn("state.stderr_path = stderr_path\n        state.last_stderr_tail = ''", src)
        self.assertEqual(src.count('state.last_stderr_tail = tail'), 1)
        with open(os.path.join(root, 'app', 'watchdog.py'), encoding='utf-8') as fh:
            self.assertNotIn('last_stderr_tail =', fh.read())


class EventScopeTests(_Case):

    def setUp(self):
        super().setUp()
        self.rec = seed.make_recording(status='IN_PROGRESS', channel_id=self.a.id)
        db.session.commit()

    def test_the_offline_clip_during_a_recording_is_the_streams(self):
        apply_placeholder_health_observation(self.t.app, self.a.id, self.rec.id, 2)
        event = ChannelEvent.query.filter_by(
            event_type=CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION).one()
        self.assertEqual(json.loads(event.extra_data)['scope'], SCOPE_STREAM)
        self.assertIn('counted on its 1 other copy too', event.detail)
        self.assertAlmostEqual(self.score(self.b), self.score(self.a), places=6)
        self.assert_replay_matches(self.b)

    def test_a_recording_leaving_a_refused_login_scores_that_copy_only(self):
        apply_failover_health_observation(self.t.app, self.a.id, self.rec.id,
                                          reason='max consecutive failures', stderr_tail=REFUSED)
        event = ChannelEvent.query.filter_by(
            event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION).one()
        self.assertEqual(json.loads(event.extra_data)['scope'], SCOPE_ACCOUNT)
        self.assertIsNotNone(self.score(self.a))
        self.assertIsNone(self.score(self.b))

    def test_a_play_leaving_follows_its_scope(self):
        apply_play_health_observation(self.a.id, output_feed.REASON_NO_DATA, 'stopped sending',
                                      'no data for 30s', 400.0, False, cfg=self.cfg,
                                      scope=SCOPE_UNCONFIRMED)
        self.assertIsNone(self.score(self.b))
        apply_play_health_observation(self.a.id, output_feed.REASON_PLACEHOLDER, 'sent its clip',
                                      '', 5.0, True, cfg=self.cfg, scope=SCOPE_STREAM)
        self.assertIsNotNone(self.score(self.b))
        self.assert_replay_matches(self.a)
        self.assert_replay_matches(self.b)


class ChannelPageTests(_Case):
    """A score nobody can explain is the defect: the copy's own page says where each number
    came from, and each of a channel's own observations says whose fact it was."""

    def setUp(self):
        super().setUp()
        self.ids = {self.a: self.a.id, self.b: self.b.id}

    def page(self, channel):
        channel_id = self.ids[channel]
        db.session.remove()
        resp = self.t.client.get(f'/channels/{channel_id}?timeline_per_page=all')
        self.assertEqual(resp.status_code, 200)
        # The fresh session detached the rows the helpers hold; take them again.
        old_a, old_b = self.a, self.b
        self.a, self.b = (db.session.get(Channel, self.ids[old_a]),
                          db.session.get(Channel, self.ids[old_b]))
        self.ids = {self.a: self.a.id, self.b: self.b.id}
        return resp.get_data(as_text=True)

    def test_the_copys_timeline_shows_the_fact_it_counted_from_the_other_account(self):
        self.observe(self.a)
        html = self.page(self.b)
        self.assertIn('Counted from another copy of this stream', html)
        self.assertIn('&#34;Harbor News&#34; on harbor-one, a copy of the same stream', html)
        self.assertIn(f'/channels/{self.ids[self.a]}', html)

    def test_an_accounts_fact_is_not_on_the_other_copys_timeline(self):
        self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        self.assertNotIn('Counted from another copy of this stream', self.page(self.b))

    def test_each_observation_says_whose_fact_it_was(self):
        self.observe(self.a)
        self.assertIn('about the stream', self.page(self.a))
        self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        self.assertIn('about this account', self.page(self.a))
        self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        self.assertIn('about the stream or this account, not yet known which', self.page(self.a))

    def test_the_rollback_dialogs_are_told_how_many_copies_move(self):
        self.observe(self.a)
        html = self.page(self.b)
        state = json.loads(html.split('id="cd-health-state">', 1)[1].split('</script>', 1)[0])
        self.assertEqual(state['healthRollback']['copies'], 1)
        self.assertEqual(state['healthRollback']['next']['copies'], 1)
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               'static', 'js', 'channel-detail.js'), encoding='utf-8') as fh:
            js = fh.read()
        for field in ('rb.copies', 'next.copies', 'p.copies'):
            self.assertIn(f'copiesNote({field}', js)


if __name__ == '__main__':
    unittest.main()
