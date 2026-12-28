"""A channel group's member brings its copies, and copies in one group are one member
(dev/docs/DESIGN-provider-streams.md section 8, dev/changelog/1891).

What this file pins:

  - RankTests: rows that are one provider stream take one place in a group's order, the
    best-placed row's, and a row on a failing streak never rides it.
  - CandidateTests: which copies a group brings in for its members, and which it never does.
  - StartTests: a group recording starts on another account's copy of a member, or on a
    sibling member row of the same stream, before a different stream; never on a member
    whose Recording switch is off; says so; and the check before it tests that same row.
  - FailoverTests: after a dead feed the reason's scope decides, as for a single channel -
    the account's moves to another row of the stream, an unconfirmed one moves once, and a
    stream found dead takes every row of it in the group out together.
  - ResumeTests: a retry may come back on another row of the stream.
  - PreviewTests: what a block would do names the copy the move would land on.
  - OutputTests: a group's play on the IPTV output starts on a member's copy.

No network and no ffmpeg; tests/capture/scenario_group_copy_move.py drives the move with a
real capture against the simulator. Throwaway temp SQLite DB.

    python3 -m unittest tests.test_group_stream_copies
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.kept_off import keep_off, league_and_game, of_game  # noqa: E402
from app import account_links as links  # noqa: E402
from app import channel_groups as cg  # noqa: E402
from app import channel_tester, db, duplicate_streams, output_feed, recorder  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    AccountBlock, ChannelEvent, ChannelGroupEvent, Recording, RecordingEvent,
    GROUP_MEMBER_PARTICIPATION,
    CHANNEL_FAILOVER_HEALTH_OBSERVATION, GROUP_FAILOVER,
    GROUP_MEMBER_SELECTED, RECORDING_FORMAT_OVERRIDE, RECORDING_MOVED_TO_COPY,
    REC_STATUS_IN_PROGRESS,
    REC_STATUS_RETRYING, REC_STATUS_SCHEDULED, SCOPE_ACCOUNT, SCOPE_STREAM,
    SCOPE_UNCONFIRMED)

REFUSED = 'Server returned 401 Unauthorized (authorization failed)'
TIMED_OUT = 'Connection timed out'


class _Case(unittest.TestCase):
    """Three accounts on one provider, one connection and one stream host each.

    Stream 501 is on all three (`a1` scores 90, `a2` 70, `a3` 60), stream 777 on accounts
    one and two (`b1` 80, `b2` 75), and `c` (50) is account three's alone."""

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
        self.one = seed.make_account(name='harbor-one', max_connections=1)
        self.two = seed.make_account(name='harbor-two', max_connections=1)
        self.three = seed.make_account(name='harbor-three', max_connections=1)
        self.a1 = self._row(self.one, 'Harbor News', 'one.example', '501', 90)
        self.a2 = self._row(self.two, 'Harbor News HD', 'two.example', '501', 70)
        self.a3 = self._row(self.three, 'Harbor News (3)', 'three.example', '501', 60)
        self.b1 = self._row(self.one, 'Harbor Two', 'one.example', '777', 80)
        self.b2 = self._row(self.two, 'Harbor Two HD', 'two.example', '777', 75)
        self.c = self._row(self.three, 'Harbor Weather', 'three.example', '900', 50)
        db.session.commit()
        links.create_provider('Harbor', [self.one.id, self.two.id, self.three.id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.assertEqual(len({ch.duplicate_cluster_id for ch in (self.a1, self.a2, self.a3)}), 1)
        self.assertIsNotNone(self.a1.duplicate_cluster_id)
        self.assertIsNone(self.c.duplicate_cluster_id)
        self.now = datetime.utcnow().replace(microsecond=0)

    def configure(self, **recording):
        self.t.sandbox_config({'recording': {
            'dvr_output_dir': self.dvr,
            'capture_log_dir': os.path.join(self.t._tmpdir, 'caplogs'),
            'live_thumbnail': {'enabled': False}, **recording}})

    @staticmethod
    def _row(account, name, host, stream, score):
        ch = seed.make_channel(account, name=name)
        ch.stream_url = ch.raw_stream_url = f'http://{host}/live/u{account.id}/p/{stream}.ts'
        ch.provider_stream_id = stream
        ch.health_score = score
        return ch

    def group(self, *members, off=()):
        grp = seed.make_group(name='Harbor', members=members,
                              disabled={ch.id for ch in off})
        db.session.commit()
        return grp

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

    def candidates(self, grp, members, **kw):
        return cg.stream_candidates(grp, members, {}, load_config(), **kw)


class RankTests(_Case):

    def test_rows_of_one_stream_take_one_place_the_best_rows(self):
        # a2 scores under b1, but it is a1's stream, and a1 is the best row here.
        ranked = cg.rank_members([self.b1, self.a2, self.a1])
        self.assertEqual([ch.id for ch in ranked], [self.a1.id, self.a2.id, self.b1.id])

    def test_the_next_pick_past_the_best_row_is_the_same_stream_on_another_account(self):
        best = cg.pick_best_member([self.a1, self.a2, self.b1], exclude_ids={self.a1.id})
        self.assertEqual(best.id, self.a2.id)

    def test_a_row_on_a_failing_streak_never_rides_its_streams_place(self):
        self.a2.consecutive_test_failures = 5
        ranked = cg.rank_members([self.a1, self.a2, self.b1], streak_threshold=3)
        self.assertEqual([ch.id for ch in ranked], [self.a1.id, self.b1.id, self.a2.id])

    def test_rows_that_share_no_stream_rank_as_they_always_have(self):
        ranked = cg.rank_members([self.c, self.b1, self.a1])
        self.assertEqual([ch.id for ch in ranked], [self.a1.id, self.b1.id, self.c.id])

    def test_a_copy_brought_in_follows_its_streams_member_rows(self):
        grp = self.group(self.a2, self.b1)
        found = self.candidates(grp, [self.a2, self.b1])
        ranked = cg.rank_members(found.channels, streams=found)
        # b1 (80) leads with the copy it brought; then a2 (70), a member, ahead of the
        # copies it brought, whatever they score themselves.
        self.assertEqual([ch.id for ch in ranked],
                         [self.b1.id, self.b2.id, self.a2.id, self.a1.id, self.a3.id])


class CandidateTests(_Case):

    def test_a_member_brings_its_copy_on_every_other_account(self):
        grp = self.group(self.a1, self.c)
        found = self.candidates(grp, [self.a1, self.c])
        self.assertEqual([ch.id for ch in found.channels],
                         [self.a1.id, self.c.id, self.a2.id, self.a3.id])
        self.assertEqual({cid: member.id for cid, (_o, member) in found.brought.items()},
                         {self.a2.id: self.a1.id, self.a3.id: self.a1.id})
        self.assertEqual(cg.stands_in_for(found, self.a2).id, self.a1.id)
        self.assertIsNone(cg.stands_in_for(found, self.a1))

    def test_a_member_with_recording_off_is_never_brought_in(self):
        grp = self.group(self.a1, self.a2, off=[self.a2])
        found = self.candidates(grp, [self.a1])
        self.assertEqual(set(found.brought), {self.a3.id},
                         'a row the person switched off for recording came back as a fallback')

    def test_no_copy_from_an_account_that_already_holds_a_row_of_the_stream(self):
        grp = self.group(self.a1, self.a2)
        found = self.candidates(grp, [self.a1, self.a2])
        self.assertEqual(set(found.brought), {self.a3.id})

    def test_a_blocked_accounts_copy_is_not_brought(self):
        self.block(self.two)
        grp = self.group(self.a1)
        self.assertEqual(set(self.candidates(grp, [self.a1]).brought), {self.a3.id})

    def test_a_member_on_a_blocked_account_still_brings_its_copies_and_lends_its_place(self):
        self.block(self.one)
        grp = self.group(self.a1, self.b2)
        found = self.candidates(grp, [self.b2], lend=[self.a1])
        self.assertEqual([ch.id for ch in found.channels], [self.b2.id, self.a2.id, self.a3.id])
        ranked = cg.rank_members(found.channels, streams=found)
        self.assertEqual(ranked[0].id, self.a2.id,
                         'the copy did not keep the place its blocked member earned')

    def test_a_stream_found_dead_and_a_row_already_tried_bring_nothing(self):
        grp = self.group(self.a1)
        dead = self.candidates(grp, [self.a1], dead_keys={duplicate_streams.row_key(self.a1)})
        self.assertEqual(dead.brought, {})
        tried = self.candidates(grp, [self.a1], exclude_ids={self.a2.id},
                                skip_accounts={self.three.id})
        self.assertEqual(tried.brought, {})

    def test_a_group_with_no_shared_stream_costs_no_query_for_copies(self):
        grp = self.group(self.c)
        with mock.patch.object(duplicate_streams, 'narrow_copies') as narrow:
            found = self.candidates(grp, [self.c])
        self.assertEqual(found.channels, [self.c])
        self.assertFalse(narrow.called)


class _StartCase(_Case):

    def scheduled(self, grp, status=REC_STATUS_SCHEDULED, channel=None, **kw):
        rec = seed.make_recording(
            status=status, name='news', group_id=grp.id,
            channel_id=channel.id if channel is not None else None,
            start_time=self.now - timedelta(seconds=30), stop_time=self.now + timedelta(hours=1),
            **kw)
        db.session.commit()
        return rec.id

    def start(self, rid):
        with mock.patch('app.scheduler.reschedule_recording_start') as rearm, \
                mock.patch.object(recorder, '_launch_segment'):
            recorder.start_recording(self.t.app, rid)
        self.addCleanup(recorder._active.pop, rid, None)
        db.session.expire_all()
        return db.session.get(Recording, rid), rearm

    def selected(self, rid):
        [event] = self.events(rid, GROUP_MEMBER_SELECTED)
        return event, json.loads(event.extra_data)


class StartTests(_StartCase):

    def test_a_full_account_starts_the_group_on_another_accounts_copy_of_its_best_member(self):
        rid = self.scheduled(self.group(self.a1, self.b2))
        self.fill(self.one)
        rec, rearm = self.start(rid)
        self.assertFalse(rearm.called)
        self.assertEqual(rec.channel_id, self.a2.id,
                         'the group went to a different stream past a copy of its best one')
        self.assertIn('two.example', rec.url)
        self.assertEqual(self.seated_on(rid), {self.two.id})
        event, extra = self.selected(rid)
        self.assertEqual(extra['stream_copy_of_channel_id'], self.a1.id)
        self.assertIn('is not in the merged channel', event.detail)
        self.assertIn('the same provider stream as its channel "Harbor News"', event.detail)
        self.assertIn('harbor-one', event.detail)

    def test_an_account_that_can_carry_it_starts_on_the_member_itself(self):
        rid = self.scheduled(self.group(self.a1, self.b2))
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a1.id)
        _event, extra = self.selected(rid)
        self.assertIsNone(extra['stream_copy_of_channel_id'])

    def test_member_rows_of_one_stream_are_one_member(self):
        # a2 (70) scores under b2 (75); it is still a1's stream on another account.
        rid = self.scheduled(self.group(self.a1, self.a2, self.b2))
        self.fill(self.one)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a2.id)
        _event, extra = self.selected(rid)
        # One member since dev/changelog/2032: a2 is the channel on another account.
        self.assertEqual(extra['stream_copy_of_channel_id'], self.a1.id)

    def test_a_member_with_recording_off_is_not_used_as_the_fallback(self):
        rid = self.scheduled(self.group(self.a1, self.a2, self.c, off=[self.a2]))
        self.fill(self.one)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a3.id,
                         'the stream was not reached through the account still allowed')

    def test_every_member_blocked_starts_on_a_copy_one_of_them_brings(self):
        rid = self.scheduled(self.group(self.a1))
        self.block(self.one)
        rec, rearm = self.start(rid)
        self.assertFalse(rearm.called)
        self.assertEqual(rec.channel_id, self.a2.id)
        event, _extra = self.selected(rid)
        self.assertIn('blocked', event.detail)

    def test_the_check_before_the_start_tests_the_row_the_start_would_use(self):
        grp = self.group(self.a1, self.b2)
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, name='news', group_id=grp.id,
                                  start_time=self.now + timedelta(hours=1),
                                  stop_time=self.now + timedelta(hours=2))
        db.session.commit()
        self.fill(self.one)
        self.t.sandbox_config({'channel_testing': {'pre_check': {'enabled': True}}})
        with mock.patch.object(channel_tester, '_pre_check_skip'), \
                mock.patch.object(channel_tester, 'run_channel_test', return_value=None) as run:
            channel_tester.run_pre_check(self.t.app, rec.id)
        self.assertEqual(run.call_args[0][1], self.a2.id,
                         'the check tested a row the recording would not start on')


class _LiveCase(_Case):

    def recording(self, grp, channel):
        rec = seed.make_recording(status=REC_STATUS_IN_PROGRESS, name='news', group_id=grp.id,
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


class FailoverTests(_LiveCase):

    def test_a_refused_login_moves_the_group_to_a_copy_before_its_next_member(self):
        grp = self.group(self.a1, self.c)
        rid = self.recording(grp, self.a1)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.a2.id)
        self.assertEqual(self.seated_on(rid), {self.two.id}, 'the seat went with it')
        [move] = self.moves(rid)
        # The channel is the member, on whichever account (dev/changelog/2032).
        self.assertEqual((move['group_id'], move['stream_copy'], move['to_member'],
                          move['scope']), (grp.id, True, True, SCOPE_ACCOUNT))
        detail = self.events(rid, GROUP_FAILOVER)[0].detail
        self.assertIn('Merged channel "Harbor"', detail)
        self.assertNotIn('is not in the merged channel', detail)
        [obs] = self.scored(self.a1)
        self.assertEqual(obs['scope'], SCOPE_ACCOUNT)

    def test_a_sibling_member_row_is_the_same_stream_and_is_said_to_be_a_member(self):
        grp = self.group(self.a1, self.a2, self.c)
        rid = self.recording(grp, self.a1)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.a2.id)
        [move] = self.moves(rid)
        self.assertTrue(move['to_member'])
        self.assertNotIn('is not in the merged channel', self.events(rid, GROUP_FAILOVER)[0].detail)

    def test_a_member_with_recording_off_is_never_the_copy_moved_to(self):
        grp = self.group(self.a1, self.a2, self.c, off=[self.a2])
        rid = self.recording(grp, self.a1)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.a3.id)

    def test_an_unplaced_failure_tries_one_copy_and_a_second_takes_the_whole_stream_out(self):
        grp = self.group(self.a1, self.a3, self.c)
        rid = self.recording(grp, self.a1)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        first = rec.channel_id
        self.assertIn(first, (self.a2.id, self.a3.id))
        self.assertEqual(self.moves(rid)[0]['scope'], SCOPE_UNCONFIRMED)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id,
                         'a third account was asked about a stream two accounts found dead')
        self.assertIn(duplicate_streams.row_key(self.a1), self.state.dead_stream_keys)
        self.assertLessEqual({self.a1.id, first}, self.state.failed_member_ids,
                             'the rows of a dead stream were not skipped together')
        [obs] = self.scored(self.a1)
        self.assertEqual(obs['scope'], SCOPE_STREAM,
                         'the first failure stayed unconfirmed after a second account agreed')
        last = self.moves(rid)[-1]
        self.assertFalse(last.get('stream_copy'))
        self.assertEqual(last['to_channel_id'], self.c.id)

    def test_a_stream_found_down_for_its_own_reason_asks_no_copy(self):
        grp = self.group(self.a1, self.a2, self.c)
        rid = self.recording(grp, self.a1)
        recorder.mark_stream_dead(rid, self.a1.id)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)
        [obs] = self.scored(self.a1)
        self.assertEqual(obs['scope'], SCOPE_STREAM)

    def test_with_no_other_member_a_dead_stream_leaves_the_group_nowhere_to_go(self):
        grp = self.group(self.a1, self.a2)
        rid = self.recording(grp, self.a1)
        recorder.mark_stream_dead(rid, self.a1.id)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertFalse(moved)
        self.assertEqual(rec.channel_id, self.a1.id)
        self.assertEqual(self.moves(rid), [])

    def test_a_different_stream_left_unplaced_waits_on_what_its_other_row_does(self):
        # b1 dies with nothing to say whose fault; no copy can take it (account two is
        # full), so the group moves on, and b1's departure still waits on an answer.
        grp = self.group(self.b1, self.c)
        rid = self.recording(grp, self.b1)
        self.fill(self.two)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)
        self.assertEqual([a for a, _e in self.state.unconfirmed_left[
            duplicate_streams.row_key(self.b1)]], [self.one.id])

    def test_a_stall_moves_to_the_same_stream_on_another_account_first(self):
        grp = self.group(self.a1, self.b2)
        rid = self.recording(grp, self.a1)
        moved, rec = self.feed_dies(rid, '', reason='3 stalls in 10 minutes', demote=True)
        self.assertTrue(moved)
        self.assertIn(rec.channel_id, (self.a2.id, self.a3.id))
        [move] = self.moves(rid)
        self.assertEqual(move['stream_copy_of_channel_id'], self.a1.id)
        self.assertIn('is not in the merged channel', self.events(rid, GROUP_FAILOVER)[0].detail)

    def test_a_stream_dead_from_an_earlier_pass_is_a_last_resort_and_only_one_row_of_it(self):
        grp = self.group(self.a1, self.a2, self.c)
        rid = self.recording(grp, self.c)
        self.state.dead_stream_keys.add(duplicate_streams.row_key(self.a1))
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved, 'a group with rows left gave up')
        self.assertEqual(rec.channel_id, self.a1.id)
        [move] = self.moves(rid)
        self.assertTrue(move['took_dead_stream'])
        self.assertIn('found its stream down earlier', self.events(rid, GROUP_FAILOVER)[0].detail)
        moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertFalse(moved, 'the dead stream was walked across its accounts')
        self.assertEqual(rec.channel_id, self.a1.id)

    def test_rows_of_a_dead_stream_are_passed_over_while_another_member_is_left(self):
        grp = self.group(self.a1, self.b1, self.c)
        rid = self.recording(grp, self.c)
        self.state.dead_stream_keys.add(duplicate_streams.row_key(self.a1))
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.b1.id)
        [move] = self.moves(rid)
        self.assertEqual(move['skipped_dead_stream_channel_ids'], [self.a1.id])

    def test_switch_channel_says_a_row_was_skipped_because_its_stream_failed(self):
        grp = self.group(self.a1, self.a2, self.c)
        rid = self.recording(grp, self.a1)
        recorder.mark_stream_dead(rid, self.a1.id)
        self.feed_dies(rid, TIMED_OUT)
        why = {choice.channel.id: choice.why for choice in recorder.switch_choices(rid)}
        self.assertIn('same stream failed on another account', why[self.a2.id])
        self.assertIn(self.a3.id, why, 'every account the group may use is offered')


    def held(self, by):
        """Every row of stream 501 goes after a merged channel's other channels, `by` a mark or its
        language."""
        for ch in (self.a1, self.a2, self.a3):
            if by == 'last':
                ch.manual_health_adjustment = -100
            else:
                seed.make_channel_test(ch, all_null=False, status='COMPLETED', resolution='1280x720', fps=60,
                                       bitrate_kbps=4000, audio_language='spa')
        db.session.commit()
        if by == 'language':
            self.t.sandbox_config({'channel_choice': {'language': 'eng'}, 'recording': {
                'dvr_output_dir': self.dvr, 'live_thumbnail': {'enabled': False}}})

    def goes_to(self, *members):
        moved, rec = self.feed_dies(self.recording(self.group(*members), self.a1), REFUSED)
        return moved, rec.channel_id

    def test_a_stream_set_to_be_tried_last_moves_to_its_copy_when_nothing_else_is_left(self):
        """The copy goes after the merged channel's other channels, never away (dev/changelog/2420,
        2424): the review of that batch found the recording left with nowhere to go."""
        self.held('last')
        self.assertEqual(self.goes_to(self.a1), (True, self.a2.id))

    def test_a_stream_in_another_language_moves_to_its_copy_when_nothing_else_is_left(self):
        self.held('language')
        self.assertEqual(self.goes_to(self.a1), (True, self.a2.id))

    def test_the_other_channels_go_before_such_a_copy(self):
        self.held('language')
        self.assertEqual(self.goes_to(self.a1, self.c), (True, self.c.id))


class ResumeTests(_StartCase):

    def resume(self, rid):
        with mock.patch('app.scheduler.reschedule_recording_resume') as rearm, \
                mock.patch.object(recorder, '_launch_segment'):
            recorder.resume_recording(self.t.app, rid)
        self.addCleanup(recorder._active.pop, rid, None)
        db.session.expire_all()
        return db.session.get(Recording, rid), rearm

    def test_a_retry_comes_back_on_another_row_of_the_stream(self):
        grp = self.group(self.a1, self.c)
        self.fill(self.one)
        rid = self.scheduled(grp, status=REC_STATUS_RETRYING, channel=self.a1)
        rec, rearm = self.resume(rid)
        self.assertFalse(rearm.called)
        self.assertEqual((rec.channel_id, rec.status), (self.a2.id, REC_STATUS_IN_PROGRESS))
        self.assertEqual(len(self.events(rid, RECORDING_MOVED_TO_COPY)), 1)

    def test_a_retry_never_comes_back_on_a_member_with_recording_off(self):
        grp = self.group(self.a1, self.a2, self.c, off=[self.a2])
        self.fill(self.one)
        rid = self.scheduled(grp, status=REC_STATUS_RETRYING, channel=self.a1)
        rec, _ = self.resume(rid)
        self.assertEqual(rec.channel_id, self.a3.id)


class PreviewTests(_LiveCase):

    def test_what_a_block_would_do_names_the_copy_the_move_lands_on(self):
        grp = self.group(self.a1)
        rid = self.recording(grp, self.a1)
        preview = recorder.block_move_preview(rid, {self.one.id: None})
        self.assertIsNotNone(preview)
        self.assertEqual(preview['to'].id, self.a2.id)
        self.assertFalse(preview['held'])


class OutputTests(_Case):

    def play(self, grp, allowed=None):
        play = output_feed.Play(1, f'group {grp.id}', group=grp)
        return output_feed._group_play(play, grp, allowed, frozenset(), None)

    def test_a_group_plays_a_members_copy_when_its_account_has_no_connection(self):
        grp = self.group(self.a1, self.c)
        self.fill(self.one)
        play = self.play(grp)
        self.assertEqual(play.member.id, self.a2.id)
        self.assertIn('Started on the copy of "Harbor News"', play.copy_why)

    def test_a_group_plays_its_member_while_its_account_can_take_it(self):
        play = self.play(self.group(self.a1, self.c))
        self.assertEqual(play.member.id, self.a1.id)
        self.assertEqual(play.copy_why, '')

    def test_every_member_blocked_plays_a_copy_and_says_the_block(self):
        grp = self.group(self.a1)
        self.block(self.one)
        play = self.play(grp)
        self.assertEqual(play.member.id, self.a2.id)
        self.assertIn('is blocked right now', play.copy_why)

    def test_every_member_blocked_with_no_copy_is_still_refused_for_the_block(self):
        grp = self.group(self.c)
        self.block(self.three)
        play = self.play(grp)
        self.assertIsNone(play.member)
        self.assertIn('blocked', play.why_none)

    def test_a_copy_outside_the_accounts_the_output_may_use_is_never_played(self):
        grp = self.group(self.a1, self.c)
        self.fill(self.one)
        play = self.play(grp, allowed={self.one.id, self.three.id})
        self.assertEqual(play.member.id, self.a3.id)


class FormatLockTests(_StartCase):
    """Copies are brought in before the format lock, which judges them like any candidate."""

    def measured(self, channel, resolution, fps):
        seed.make_channel_test(channel, all_null=False, status='COMPLETED',
                               resolution=resolution, fps=fps)

    def locked_group(self):
        grp = self.group(self.a1, self.c)
        grp.set_locked_format('1920x1080', 60)
        self.measured(self.a1, '1920x1080', 60)
        self.measured(self.c, '1280x720', 30)
        db.session.commit()
        return grp

    def test_a_blocked_members_copy_in_the_locked_format_is_used_before_the_lock_is_overridden(self):
        rid = self.scheduled(self.locked_group())
        self.block(self.one)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a2.id,
                         'the lock was overridden while a copy in the right format was free')
        self.assertEqual(self.events(rid, RECORDING_FORMAT_OVERRIDE), [])

    def test_a_copy_of_a_member_the_lock_drops_is_dropped_with_it(self):
        grp = self.group(self.a1, self.c)
        grp.set_locked_format('1280x720', 30)
        self.measured(self.a1, '1920x1080', 60)
        self.measured(self.c, '1280x720', 30)
        db.session.commit()
        rid = self.scheduled(grp)
        self.fill(self.three)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.c.id,
                         'a copy carried a format the lock had dropped its member for')


class ReviewedEdgeTests(_LiveCase):
    """Cases a fresh reading of the change found (dev/changelog/1891)."""

    def scheduled(self, grp):
        rec = seed.make_recording(
            status=REC_STATUS_SCHEDULED, name='news', group_id=grp.id,
            start_time=self.now - timedelta(seconds=30), stop_time=self.now + timedelta(hours=1))
        db.session.commit()
        return rec.id

    def start(self, rid):
        with mock.patch('app.scheduler.reschedule_recording_start'), \
                mock.patch.object(recorder, '_launch_segment'):
            recorder.start_recording(self.t.app, rid)
        self.addCleanup(recorder._active.pop, rid, None)
        db.session.expire_all()
        return db.session.get(Recording, rid)

    def test_a_block_move_may_go_back_to_a_stream_found_down_when_nothing_else_is_left(self):
        """A verdict from earlier in the run must not strand a recording on an account the
        person has just blocked."""
        grp = self.group(self.c, self.b1)
        rid = self.recording(grp, self.b1)
        self.state.dead_stream_keys.add(duplicate_streams.row_key(self.c))
        self.block(self.two)
        self.block(self.one)
        self.assertEqual(recorder.block_move_preview(rid, {})['to'].id, self.c.id)
        moved, rec = self.feed_dies(rid, '', reason='account blocked', block_move=True)
        self.assertTrue(moved, 'the recording stayed on a blocked account')
        self.assertEqual(rec.channel_id, self.c.id)
        self.assertTrue(self.moves(rid)[0]['took_dead_stream'])

    def test_a_group_can_come_back_to_an_account_once_its_block_has_ended(self):
        """A merged channel's block move never barred the account; this holds that."""
        grp = self.group(self.a1)
        rid = self.recording(grp, self.a1)
        self.block(self.one)
        self.assertTrue(self.feed_dies(rid, '', reason='blocked', block_move=True)[0])
        AccountBlock.query.delete()
        db.session.commit()
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.a1.id)

    def test_a_group_move_that_cannot_be_written_leaves_the_seat_where_it_was(self):
        """dev/docs/BUGS.md 2026-12-25 (raise mid-move)."""
        grp = self.group(self.a1, self.b1, self.c)
        rid = self.recording(grp, self.a1)
        self.state.dead_stream_keys.add(duplicate_streams.row_key(self.a1))
        before = self.seated_on(rid)
        with mock.patch.object(recorder, 'add_recording_event', side_effect=RuntimeError('locked')), \
                self.assertLogs('app.recorder', level='ERROR'):
            moved, rec = self.feed_dies(rid, TIMED_OUT)
        self.assertFalse(moved)
        self.assertEqual(rec.channel_id, self.a1.id)
        self.assertEqual(self.seated_on(rid), before)

    def test_the_offline_clip_never_moves_a_group_to_another_row_of_the_same_stream(self):
        grp = self.group(self.a1, self.a2)
        rid = self.recording(grp, self.a1)
        recorder.mark_stream_dead(rid, self.a1.id)
        moved, rec = self.feed_dies(rid, '', reason='provider placeholder on first connect',
                                    demote=True, score_departure=False)
        self.assertFalse(moved, 'a dead stream was walked to its other account')
        self.assertEqual(rec.channel_id, self.a1.id)

    def test_the_offline_clip_moves_a_group_to_a_different_stream(self):
        grp = self.group(self.a1, self.a2, self.c)
        rid = self.recording(grp, self.a1)
        recorder.mark_stream_dead(rid, self.a1.id)
        moved, rec = self.feed_dies(rid, '', reason='provider placeholder on first connect',
                                    demote=True, score_departure=False)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)

    def test_a_blocked_station_with_no_guide_lends_no_copy_past_one_that_carries_the_game(self):
        """dev/changelog/1690: a station with no guide may be showing the other game."""
        grp = self.group(self.b2, self.a1, self.c)
        rid = self.recording(grp, self.b2)
        self.block(self.one)
        carrier = self.c.id

        def by_game(rec, members):
            members = list(members)
            return recorder.GameMemberFilter(
                members, [], frozenset(ch.id for ch in members if ch.id == carrier), 'the game')

        with mock.patch.object(recorder, 'game_members', side_effect=by_game):
            moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id,
                         'a copy of a station that may show another game outranked the carrier')

    def test_the_block_preview_names_the_row_the_move_takes(self):
        grp = self.group(self.a1, self.b2)
        rid = self.recording(grp, self.a1)
        self.block(self.one)
        preview = recorder.block_move_preview(rid, {})
        moved, rec = self.feed_dies(rid, '', reason='account blocked', block_move=True)
        self.assertTrue(moved)
        self.assertEqual(preview['to'].id, rec.channel_id)

    def test_after_a_dead_feed_a_copy_failing_its_checks_is_not_tried_before_a_healthy_member(self):
        grp = self.group(self.a1, self.c)
        for copy in (self.a2, self.a3):
            copy.consecutive_test_failures = 5
        db.session.commit()
        rid = self.recording(grp, self.a1)
        moved, rec = self.feed_dies(rid, REFUSED)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.c.id)

    def test_a_healthy_member_goes_before_a_copy_of_one_failing_its_checks(self):
        """A stream whose member row is on a failing streak has a last-resort place, and
        its copies stand behind every healthy member with it."""
        grp = self.group(self.a1, self.c)
        self.a1.consecutive_test_failures = 5
        db.session.commit()
        rec = self.start(self.scheduled(grp))
        self.assertEqual(rec.channel_id, self.c.id)

    def test_a_copy_used_because_its_member_is_failing_its_checks_says_so(self):
        grp = self.group(self.a1)
        self.a1.consecutive_test_failures = 5
        db.session.commit()
        rid = self.scheduled(grp)
        rec = self.start(rid)
        self.assertEqual(rec.channel_id, self.a2.id)
        [event] = self.events(rid, GROUP_MEMBER_SELECTED)
        self.assertIn('failing its health checks', event.detail)
        self.assertNotIn('in use by another recording', event.detail)

    def test_a_copy_used_for_a_full_account_names_the_full_account(self):
        grp = self.group(self.a1, self.c)
        rid = self.scheduled(grp)
        self.fill(self.one)
        self.start(rid)
        [event] = self.events(rid, GROUP_MEMBER_SELECTED)
        self.assertIn('every connection slot on account "harbor-one"', event.detail)

    def test_nothing_comes_from_an_account_whose_own_row_has_recording_off(self):
        """An account that lists the stream twice: its second row is the same connection
        the person switched off."""
        twin = self._row(self.two, 'Harbor News HD (2)', 'two.example', '501', 65)
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        grp = self.group(self.a1, self.a2, off=[self.a2])
        found = self.candidates(grp, [self.a1])
        self.assertEqual(set(found.brought), {self.a3.id})
        from app import recording_copies
        allows = recording_copies.group_allows(grp)
        self.assertFalse(allows(db.session.get(type(self.a2), twin.id)))
        self.assertTrue(allows(self.a3))

    def test_a_group_with_no_shared_stream_reads_no_rows_for_copies(self):
        grp = self.group(self.c)
        with mock.patch.object(duplicate_streams.db.session, 'execute') as execute:
            rows = duplicate_streams.playable_rows_by_stream([self.c], load_config())
        self.assertEqual(rows, {})
        self.assertFalse(execute.called)
        self.assertEqual(self.candidates(grp, [self.c]).brought, {})


class ResumeNoteTests(_StartCase):

    def resume(self, rid):
        with mock.patch('app.scheduler.reschedule_recording_resume') as rearm, \
                mock.patch.object(recorder, '_launch_segment'):
            recorder.resume_recording(self.t.app, rid)
        self.addCleanup(recorder._active.pop, rid, None)
        db.session.expire_all()
        return db.session.get(Recording, rid), rearm

    def test_a_resume_onto_another_accounts_row_is_still_the_groups_channel(self):
        grp = self.group(self.a1, self.c)
        self.fill(self.one)
        rid = self.scheduled(grp, status=REC_STATUS_RETRYING, channel=self.a1)
        self.resume(rid)
        [event] = self.events(rid, RECORDING_MOVED_TO_COPY)
        # The channel is the member, on whichever account (dev/changelog/2032).
        self.assertIs(json.loads(event.extra_data)['to_member'], True)
        self.assertNotIn('is not in the merged channel', event.detail)


class OutputEdgeTests(_Case):

    def play(self, grp, exclude=frozenset()):
        play = output_feed.Play(1, f'group {grp.id}', group=grp)
        return output_feed._group_play(play, grp, None, exclude, None)

    def test_one_blocked_member_still_brings_its_copy_past_a_different_stream(self):
        grp = self.group(self.a1, self.b2)
        self.block(self.one)
        play = self.play(grp)
        self.assertEqual(play.member.id, self.a2.id,
                         'a recording would start on the copy and the play went elsewhere')
        self.assertIn('harbor-one is blocked right now', play.copy_why)

    def test_a_copy_played_after_its_member_failed_says_that(self):
        grp = self.group(self.a1, self.c)
        play = self.play(grp, exclude=frozenset({self.a1.id}))
        self.assertEqual(play.member.id, self.a2.id)
        self.assertIn('it already failed this play', play.copy_why)
        self.assertNotIn('no connection free', play.copy_why)


class GroupPageRowsTests(_Case):
    """dev/changelog/1893: what the group page is sent to draw one row per provider stream:
    which stream each member row is, when it joined, and the accounts that carry a stream
    without a row of it here (the "auto backup" lines)."""

    def payload(self, grp):
        resp = self.t.client.get(f'/api/channel-groups/{grp.id}/detail-rows')
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def backups(self, grp, ch):
        return [c['channel_id'] for c in
                self.payload(grp)['others'].get(str(duplicate_streams.row_key(ch)), [])]

    def test_every_row_names_its_stream_and_when_it_joined(self):
        data = self.payload(self.group(self.a2, self.a1, self.c))
        rows = {r['channel_id']: r for r in data['rows']}
        # One row per channel, shown as its lead carrier (dev/changelog/2032).
        self.assertEqual(sorted(rows), sorted([self.a1.id, self.c.id]))
        self.assertNotEqual(rows[self.a1.id]['stream'], rows[self.c.id]['stream'])
        self.assertEqual([rows[ch.id]['position'] for ch in (self.a1, self.c)], [0, 2])
        self.assertEqual((data['total'], data['channel_total']), (2, 2))
        self.assertIs(data['brings_copies'], True)

    def test_an_account_with_no_row_of_the_stream_is_an_auto_backup(self):
        grp = self.group(self.a1, self.b1)
        self.assertEqual(sorted(self.backups(grp, self.a1)), sorted([self.a2.id, self.a3.id]))
        self.assertEqual(self.backups(grp, self.b1), [self.b2.id])
        line = self.payload(grp)['others'][str(duplicate_streams.row_key(self.b1))][0]
        self.assertEqual((line['channel_name'], line['account_name'], line['account_id'], line['health_score']),
                         ('Harbor Two HD', 'harbor-two', self.two.id, 75))

    def test_it_is_listed_while_no_row_of_the_stream_has_recording_on(self):
        """The line and its switch are the person's to see and turn off whatever the rows
        say; whether it is in effect is the page's to count."""
        grp = self.group(self.a1, off=[self.a1])
        self.assertEqual(sorted(self.backups(grp, self.a1)), sorted([self.a2.id, self.a3.id]))

    def test_an_account_turned_off_for_the_channel_is_listed_as_off(self):
        grp = self.group(self.a1, self.a2, off=[self.a2])
        lines = {c['channel_id']: c['off']
                 for c in self.payload(grp)['others'][str(duplicate_streams.row_key(self.a1))]}
        self.assertEqual(lines, {self.a3.id: False, self.a2.id: True})

    def test_a_blocked_accounts_copy_is_not_listed(self):
        grp = self.group(self.a1)
        self.block(self.two)
        self.assertEqual(self.backups(grp, self.a1), [self.a3.id])

    def test_the_page_is_served_already_counting_channels(self):
        """Server-rendered state equals what the script would draw: the header sentence and
        the card's count are channels before any script runs."""
        grp = self.group(self.a1, self.a2, self.c)
        page = self.t.client.get(f'/channel-groups/{grp.id}').get_data(as_text=True)
        self.assertIn('<span id="gd-lead-count">2 channels</span>', page)
        self.assertIn('id="gd-chan-count">2</span>', page)

    def test_only_a_second_row_on_one_account_counts_as_a_repeat(self):
        """Copies on two accounts are one channel and no duplicate, so the page's Remove
        duplicates is served switched off; a second row of the stream on one account is."""
        grp = self.group(self.a1, self.a2)
        self.assertEqual(self.payload(grp)['repeat_rows'], 0)
        page = self.t.client.get(f'/channel-groups/{grp.id}').get_data(as_text=True)
        self.assertRegex(page, r'id="gd-kebab-dedup"\s+disabled')
        # A second row on one account cannot be a second member any more: the channel is
        # the member, so there is nothing to call a repeat (dev/changelog/2032).
        twin = self._row(self.one, 'Harbor News again', 'one.example', '501', 10)
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        resp = self.t.client.post(f'/api/channel-groups/{grp.id}/members',
                                  json={'channel_ids': [twin.id], 'force': True})
        self.assertEqual((resp.get_json()['added'], resp.get_json()['already']), ([], [twin.id]))
        self.assertEqual(self.payload(grp)['repeat_rows'], 0)


class AddWithSwitchesTests(_Case):
    """dev/changelog/1893: the add route takes the two switch values for the channels it
    adds. (An account turned off for a channel is stored on the member since
    dev/changelog/2032: tests/test_group_provider_members.py.)"""

    def add(self, grp, *channels, **body):
        return self.t.client.post(f'/api/channel-groups/{grp.id}/members',
                                  json={'channel_ids': [ch.id for ch in channels], 'force': True, **body})

    def member(self, grp, ch):
        db.session.expire_all()
        return cg.member_of(db.session.get(type(grp), grp.id), ch)

    def moves(self, grp, ch):
        return [json.loads(e.extra_data) for e in ChannelGroupEvent.query.filter_by(
            group_id=grp.id, channel_id=ch.id, event_type=GROUP_MEMBER_PARTICIPATION)]

    def test_a_channel_can_join_with_both_switches_off(self):
        grp = self.group(self.a1)
        resp = self.add(grp, self.b1, recording_enabled=False, test_enabled=False)
        self.assertEqual(resp.get_json()['added'], [self.b1.id])
        m = self.member(grp, self.b1)
        self.assertEqual((m.recording_enabled, m.test_enabled), (False, False))
        # Recording was already off for a new row, so only the Health check move is logged.
        self.assertEqual([(e['field'], e['enabled']) for e in self.moves(grp, self.b1)],
                         [('test_enabled', False)])

    def test_without_them_a_new_row_starts_as_it_always_has(self):
        grp = self.group(self.a1)
        self.add(grp, self.b1)
        m = self.member(grp, self.b1)
        self.assertEqual((m.recording_enabled, m.test_enabled), (False, True))
        self.assertEqual(self.moves(grp, self.b1), [])

    def test_recording_on_is_written_through_the_one_writer(self):
        grp = self.group(self.a1)
        self.add(grp, self.b1, recording_enabled=True)
        m = self.member(grp, self.b1)
        self.assertEqual((m.recording_enabled, m.test_enabled), (True, True))
        self.assertEqual([(e['field'], e['enabled'], e['source']) for e in self.moves(grp, self.b1)],
                         [('recording_enabled', True, 'user')])

    def test_a_value_that_is_not_true_or_false_is_refused(self):
        grp = self.group(self.a1)
        resp = self.add(grp, self.b1, recording_enabled='no')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('recording_enabled must be true or false', resp.get_json()['error'])
        self.assertIsNone(self.member(grp, self.b1))


class ChannelCountTests(_Case):
    """dev/changelog/1893: a group's size is counted in channels wherever it is printed, a
    provider stream once however many accounts' rows of it are members."""

    def test_a_stream_is_counted_once_and_recorded_from_when_any_row_is_on(self):
        grp = self.group(self.a1, self.a2, self.c, off=[self.a2, self.c])
        self.assertEqual(cg.channel_counts([grp.id, 999999]),
                         {grp.id: cg.ChannelCount(2, 1), 999999: cg.ChannelCount(0, 0)})
        self.assertEqual(cg.stream_count([self.a1, self.a2, self.a3, self.c, None]), 2)

    def test_every_page_prints_the_channel_count(self):
        grp = self.group(self.a1, self.a2, self.a3, self.c)
        get = self.t.client.get
        listed = {g['id']: g for g in get('/api/channel-groups').get_json()['groups']}
        self.assertEqual(listed[grp.id]['member_count'], 2)
        ctx = get(f'/api/channel-groups/{grp.id}/record-context').get_json()
        self.assertEqual((ctx['member_count'], ctx['recording_member_count']), (2, 2))
        self.assertIn('data-members-count="2"', get('/channel-groups').get_data(as_text=True))
        self.assertIn('records from the best of 2 channels"', get('/guide').get_data(as_text=True))
        groups = [r for r in get('/api/channels/search').get_json()['rows'] if r['kind'] == 'group']
        self.assertEqual([(r['member_count'], r['recording_member_count']) for r in groups], [(2, 2)])
        fmt = '%Y-%m-%dT%H:%M:%S'
        window = f'start={self.now.strftime(fmt)}&end={(self.now + timedelta(hours=3)).strftime(fmt)}'
        guide = [ch for ch in get(f'/api/guide/epg?{window}').get_json()['channels']
                 if ch.get('group_id') == grp.id]
        self.assertEqual([ch['member_count'] for ch in guide], [2])
        self.assertEqual(len(guide[0]['members']), 2, 'the tooltip lists each channel once')


class GroupsListRowTests(_Case):
    """dev/changelog/1939, 1967: a Groups list row counts its channels by provider stream,
    never one per account's copy, and draws each account once."""

    def _list_row(self, grp):
        html = self.t.client.get('/channel-groups').get_data(as_text=True)
        start = html.index(f'class="band-row" data-group="{grp.id}"')
        end = html.find('class="band-row"', start + 1)
        return html[start:end if end != -1 else len(html)]

    def test_the_row_counts_channels_not_copies(self):
        grp = self.group(self.a1, self.a2, self.a3, self.c)
        row = self._list_row(grp)
        self.assertIn('data-members-count="2"', row)
        self.assertIn('<span>2 channels</span>', row)
        self.assertIn('0 worked, 0 failed, 2 not checked, of 2 channels', row,
                      'the check bar counts one per stream')

    def test_each_account_is_one_dot(self):
        grp = self.group(self.a2, self.a1, self.a3, self.c)
        row = self._list_row(grp)
        dots = row.split('class="grp-dots', 1)[1].split('</span></span>', 1)[0]
        self.assertEqual(dots.count('class="acct-dot"'), 3)
        self.assertIn('Channels from harbor-one, harbor-three, harbor-two.', row)

    def test_the_lead_is_the_channel_a_recording_starts_on(self):
        grp = self.group(self.a1, self.a2, self.c, off=[self.a1])
        row = self._list_row(grp)
        lead = row.split('class="row-lead"', 1)[1].split('>', 1)[0]
        self.assertIn('The channel a recording of this merged channel starts on.', lead)
        self.assertNotIn('Harbor Weather', lead)

    def test_the_search_box_still_finds_a_copy_by_its_own_name(self):
        self.group(self.a1, self.a2, self.c)
        html = self.t.client.get('/channel-groups').get_data(as_text=True)
        self.assertRegex(html, r'data-search="[^"]*harbor news hd[^"]*"')


# ---------------------------------------------------------------------------
# A "this copy only" keep-off answer about the recording's game (dev/changelog/2045,
# dev/docs/BUGS.md 2026-12-16): the row it names is left out like one that failed, and used
# only when nothing else can carry the recording.
# ---------------------------------------------------------------------------

class KeptOffGroupTests(_StartCase):
    """Stream 501 on all three accounts (`a1` 90, `a2` 70, `a3` 60) and `c` (50) alone."""

    def setUp(self):
        super().setUp()
        self.league, self.event = league_and_game()

    def test_the_start_takes_the_same_stream_on_another_account(self):
        keep_off(self.event, self.a1)
        rid = self.scheduled(self.group(self.a1, self.c))
        of_game(rid, self.event)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a2.id)
        event, _extra = self.selected(rid)
        self.assertIn('passed over copy(ies) you kept off this game: "Harbor News"', event.detail)

    def test_without_the_answer_the_start_takes_the_member(self):
        rid = self.scheduled(self.group(self.a1, self.c))
        of_game(rid, self.event)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.a1.id)

    def test_a_group_with_nothing_else_starts_on_the_kept_off_row_and_says_so(self):
        keep_off(self.event, self.c)
        rid = self.scheduled(self.group(self.c))
        of_game(rid, self.event)
        rec, _ = self.start(rid)
        self.assertEqual(rec.channel_id, self.c.id)
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)
        [event] = self.events(rid, GROUP_MEMBER_SELECTED)
        self.assertIn('you kept this copy off this game', event.detail)
        self.assertIn('rather than not recording', event.detail)

    def test_a_kept_off_row_that_can_start_goes_before_a_member_the_start_would_wait_on(self):
        keep_off(self.event, self.a1, self.a2, self.a3)
        self.fill(self.three)
        rid = self.scheduled(self.group(self.c, self.a1))
        of_game(rid, self.event)
        rec, rearm = self.start(rid)
        self.assertEqual(rec.channel_id, self.a1.id, '"Harbor Weather" is on a full account')
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)
        self.assertFalse(rearm.called)
        [event] = self.events(rid, GROUP_MEMBER_SELECTED)
        self.assertIn('you kept this copy off this game', event.detail)

    def live(self, grp, channel):
        rec = seed.make_recording(status=REC_STATUS_IN_PROGRESS, name='news', group_id=grp.id,
                                  channel_id=channel.id,
                                  start_time=self.now - timedelta(minutes=5),
                                  stop_time=self.now + timedelta(hours=2))
        db.session.commit()
        self.state = recorder.RecordingState(current_segment_num=1)
        recorder._active[rec.id] = self.state
        self.addCleanup(recorder._active.pop, rec.id, None)
        self.assertTrue(connlim.try_acquire(channel.account_id, 'recording', rec.id))
        of_game(rec.id, self.event)
        return rec.id

    def feed_dies(self, rid):
        self.state.last_stderr_tail = REFUSED
        moved = recorder.failover_group_member(self.t.app, rid, 'dead-stream fast-fail')
        db.session.expire_all()
        return moved, db.session.get(Recording, rid)

    def test_a_move_passes_the_kept_off_member_row_over_for_its_stream_elsewhere(self):
        keep_off(self.event, self.a1)
        rid = self.live(self.group(self.c, self.a1), self.c)
        moved, rec = self.feed_dies(rid)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.a2.id)

    def test_without_the_answer_the_move_takes_the_member(self):
        rid = self.live(self.group(self.c, self.a1), self.c)
        _moved, rec = self.feed_dies(rid)
        self.assertEqual(rec.channel_id, self.a1.id)

    def test_a_move_with_nothing_else_left_takes_the_kept_off_row_and_says_so(self):
        keep_off(self.event, self.a1, self.a2, self.a3)
        rid = self.live(self.group(self.c, self.a1), self.c)
        moved, rec = self.feed_dies(rid)
        self.assertTrue(moved, 'a last resort, never a refusal')
        self.assertEqual(rec.channel_id, self.a1.id)
        [event] = self.events(rid, recorder.GROUP_FAILOVER)
        self.assertIn('you kept this copy off this game', event.detail)


if __name__ == '__main__':
    unittest.main()
