"""A recording of a game whose channel dies moves to another channel carrying the game, the way a
channel group moves between its members (dev/docs/BUGS.md 2026-11-28, dev/changelog/1793).

Prod recording 88 (Supercars, 2026-11-27) was made from the one channel of its listing, an event
channel that never sent a byte, and was in no group, so it had nowhere to go while 95 channels
carried the race on a wider listing. These drive recorder.failover_group_member() - the call every
watchdog give-up point makes - against a game laid out the same way.

Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_game_failover
"""
import json
import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.game_rig import GameCase as _Game  # noqa: E402
from tests.support.seed import make_group  # noqa: E402

from app import db, recorder  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app.database import (CHANNEL_FAILOVER_HEALTH_OBSERVATION, GROUP_FAILOVER,  # noqa: E402
                          AccountBlock, ChannelEvent, Recording, RecordingEvent)
from app.health_score import _final_member_success_quality  # noqa: E402


class LoneChannelTests(_Game):

    def test_a_dead_event_channel_moves_to_a_channel_on_the_game_s_wider_listing(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        moved, rec = self.fail_over(rid)
        self.assertTrue(moved)
        self.assertIn(rec.channel_id, {ch.id for ch in wide})
        self.assertEqual(rec.consecutive_failures, 0)
        [move] = self.moves(rid)
        self.assertIsNone(move['group_id'])
        self.assertEqual((move['game_event_id'], move['from_channel_id']), (self.event.id, lone.id))
        self.assertIn('counters_at_failover', move)
        detail = RecordingEvent.query.filter_by(recording_id=rid, event_type=GROUP_FAILOVER).one().detail
        self.assertIn('Feed "Event 12" died (dead-stream fast-fail)', detail)
        self.assertIn('another channel carrying', detail)
        # The seat went with it: the old account is free, the new one held.
        self.assertFalse(connlim.at_limit(lone.account_id))
        self.assertTrue(connlim.at_limit(rec.channel.account_id))

    def test_the_channel_moved_off_takes_a_health_hit(self):
        """The channel a recording has to move off is scored, the same as a group member that
        dies (dev/changelog/1793)."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.assertTrue(self.fail_over(rid)[0])
        ev = ChannelEvent.query.filter_by(channel_id=lone.id,
                                          event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION).one()
        self.assertIn('the recording moved to another channel', ev.detail)
        self.assertIsNotNone(db.session.get(type(lone), lone.id).health_score)

    def test_it_walks_every_channel_carrying_the_game_and_then_stops(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        seen = []
        for _ in wide:
            moved, rec = self.fail_over(rid)
            self.assertTrue(moved)
            seen.append(rec.channel_id)
        self.assertEqual(sorted(seen), sorted(ch.id for ch in wide))
        self.assertFalse(self.fail_over(rid)[0], 'it came back to a channel that already died')

    def test_a_channel_showing_another_game_is_never_taken(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.lead_start)
        elsewhere = self.channel('Other race', 99)
        self.lists(elsewhere, self.wide_start, hours=3.5, event=self.other)
        rid = self.recording(lone)
        self.assertFalse(self.fail_over(rid)[0])

    def test_a_listing_starting_well_after_the_recording_s_program_is_not_taken(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.lead_start)
        later = self.channel('Delayed')
        self.lists(later, self.lead_start + timedelta(minutes=45))
        rid = self.recording(lone)
        self.assertFalse(self.fail_over(rid)[0])

    def test_a_replay_recording_has_no_copy_to_move_to(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.lead_start, airing='replay')
        wide = self.channel('Sport 2', 80)
        self.lists(wide, self.wide_start, hours=3.5)
        rid = self.recording(lone)
        self.assertFalse(self.fail_over(rid)[0])

    def test_a_recording_of_no_game_has_nowhere_to_go(self):
        plain = self.channel('News')
        rid = self.recording(plain)
        self.assertFalse(self.fail_over(rid)[0])

    def test_only_a_dead_feed_moves_it(self):
        """A stall demotion, a block move and a person's pick stay a group's."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.assertFalse(self.fail_over(rid, demote=True)[0])
        self.assertFalse(self.fail_over(rid, block_move=True)[0])
        self.assertFalse(self.fail_over(rid, target_channel_id=_wide[0].id)[0])
        self.assertEqual(self.moves(rid), [])

    def test_a_blocked_account_and_a_full_one_are_passed_over(self):
        lone, (blocked, full, free) = self.supercars()
        db.session.add(AccountBlock(account_id=blocked.account_id, start_time=self.now - timedelta(hours=1),
                                    stop_time=self.now + timedelta(hours=4)))
        db.session.commit()
        self.assertTrue(connlim.try_acquire(full.account_id, 'recording', 99999))
        rid = self.recording(lone)
        moved, rec = self.fail_over(rid)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, free.id)
        [move] = self.moves(rid)
        self.assertEqual(move['skipped_no_seat_channel_ids'], [full.id])
        self.assertEqual(move['skipped_blocked_channel_ids'], [blocked.id])

    def test_a_free_connection_goes_ahead_of_cutting_off_an_iptv_player(self):
        """The game's first channel is on an account an IPTV player is watching through; the
        next one's account is free, so the recording takes that one and nobody is cut off."""
        lone, (watched, free, _last) = self.supercars()
        self.assertTrue(connlim.try_acquire(watched.account_id, 'viewer', 'player-1'))
        self.assertEqual(connlim.seat_standing({watched.account_id}, 'recording')[watched.account_id],
                         connlim.SEAT_BY_CUTTING_VIEWER)
        rid = self.recording(lone)
        moved, rec = self.fail_over(rid)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, free.id)

    def test_the_recording_page_names_the_move(self):
        """The move shows on the recording's page with links to both channels, though no group
        is behind it."""
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.assertTrue(self.fail_over(rid)[0])
        resp = self.t.client.get(f'/recordings/{rid}')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('another channel carrying', html)
        self.assertIn(f'/channels/{lone.id}', html)

    def test_the_last_channel_is_scored_on_its_own_share(self):
        """A recording outside a group that moved is scored like a group's: the channel it ends
        on answers only for its own time (health_score._final_member_success_quality)."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        rec = db.session.get(Recording, rid)
        rec.total_downtime_seconds = 600
        db.session.commit()
        self.assertTrue(self.fail_over(rid)[0])
        rec = db.session.get(Recording, rid)
        _quality, breakdown = _final_member_success_quality(rec, {})
        self.assertEqual(breakdown['member_share']['downtime_seconds'], 0)


class GroupOfTheGameTests(_Game):

    def test_a_group_recording_whose_members_are_used_up_goes_on_to_the_game_s_channels(self):
        lone, wide = self.supercars()
        member = self.channel('Event 12 copy')
        self.lists(member, self.lead_start)
        group = make_group('Event 12', members=[lone, member])
        db.session.commit()
        rid = self.recording(lone, group=group)
        moved, rec = self.fail_over(rid)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, member.id, 'its own members come first')
        moved, rec = self.fail_over(rid)
        self.assertTrue(moved)
        self.assertIn(rec.channel_id, {ch.id for ch in wide})
        last = RecordingEvent.query.filter_by(recording_id=rid, event_type=GROUP_FAILOVER).order_by(
            RecordingEvent.id.desc()).first()
        self.assertIn('Merged channel "Event 12" has no channel left to move to.', last.detail)
        self.assertEqual(json.loads(last.extra_data)['group_id'], group.id)


class PlayTests(_Game):
    """The IPTV output side already walks the game's channels when one dies
    (output_feed._failover over auto_rules.game_sources()); this pins it for recording 88's
    shape, a lone channel on one listing and the rest on a wider one. A characterization test:
    it passed before dev/changelog/1793."""

    def test_a_play_walks_from_the_lone_listing_to_the_wider_one(self):
        import app.output_feed as feed
        from app.config import load_config
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True, 'username': 'u',
                                                                'password': 'p', 'mode': 'redirect'}}})
        lone, wide = self.supercars()
        cfg, tried = load_config(), set()
        for _ in range(4):
            play = feed.resolve_game_play(self.event, self.league, 1, 'race', cfg,
                                          exclude_ids=frozenset(tried), now=self.now)
            self.assertIsNotNone(play.member, play.why_none)
            tried.add(play.member.id)
        self.assertEqual(tried, {lone.id} | {ch.id for ch in wide})
        play = feed.resolve_game_play(self.event, self.league, 1, 'race', cfg,
                                      exclude_ids=frozenset(tried), now=self.now)
        self.assertIsNone(play.member)


class _Quality(_Game):
    """A league's recording and IPTV output quality over the game's channels (app/game_quality.py,
    dev/changelog/1807): the lone channel and the first wide one measured at 720p, the other two
    at 1080p."""

    def measured(self, ch, res, fps):
        from tests.support.seed import make_channel_test
        make_channel_test(ch, all_null=False, status='COMPLETED', resolution=res, fps=fps,
                          bitrate_kbps=4000)
        db.session.commit()

    def setUp(self):
        super().setUp()
        self.lone, self.wide = self.supercars()
        for ch in (self.lone, self.wide[0]):
            self.measured(ch, '1280x720', 59.94)
        for ch in self.wide[1:]:
            self.measured(ch, '1920x1080', 59.94)

    def quality(self, **answers):
        self.t.sandbox_config({'sports_data': {'game_times': answers}})


class QualityFailoverTests(_Quality):

    def test_highest_resolution_passes_over_a_channel_measured_smaller(self):
        self.quality(record_quality='highest_resolution')
        rid = self.recording(self.lone)
        moved, rec = self.fail_over(rid)
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, self.wide[1].id, 'the 720p channel ahead of it is passed over')
        [move] = self.moves(rid)
        self.assertEqual(move['quality']['format'], '1920x1080@60')
        self.assertEqual(move['quality']['passed_channel_ids'], [self.wide[0].id])
        detail = RecordingEvent.query.filter_by(recording_id=rid, event_type=GROUP_FAILOVER).one().detail
        self.assertIn("passed over 1 channel measured in another format than 1920x1080 @ 60", detail)

    def test_no_format_preference_takes_the_order_as_it_is(self):
        rid = self.recording(self.lone)
        moved, rec = self.fail_over(rid)
        self.assertEqual(rec.channel_id, self.wide[0].id)
        self.assertEqual(self.moves(rid)[0]['quality']['passed_channel_ids'], [])

    def test_a_chosen_format_nobody_carries_takes_the_best_anyway_and_says_so(self):
        self.quality(record_quality='format', record_format='3840x2160@50')
        rid = self.recording(self.lone)
        moved, rec = self.fail_over(rid)
        self.assertTrue(moved, 'zero survivors is an override, never a stop')
        self.assertEqual(rec.channel_id, self.wide[0].id)
        detail = RecordingEvent.query.filter_by(recording_id=rid, event_type=GROUP_FAILOVER).one().detail
        self.assertIn('no channel left is in 3840x2160 @ 50', detail)
        self.assertTrue(self.moves(rid)[0]['quality']['override'])

    def test_a_recording_that_has_captured_keeps_its_format(self):
        """Once a segment is probed the recording's pin holds its format, whatever the league's
        quality now lands on (CLAUDE.md channel-group rules: a recording does not change format mid-run)."""
        from tests.support.seed import make_segment
        self.quality(record_quality='highest_resolution')
        rid = self.recording(self.lone)
        make_segment(db.session.get(Recording, rid), self.lone, self.now - timedelta(minutes=5), self.now,
                     segment_number=1, probe_resolution='1280x720', probe_fps=59.94)
        db.session.commit()
        moved, rec = self.fail_over(rid)
        self.assertEqual(rec.channel_id, self.wide[0].id, 'the 720p channel, in the format it started in')
        self.assertFalse(self.moves(rid)[0]['pin_override'])
        self.assertEqual(self.moves(rid)[0]['quality']['passed_channel_ids'], [])

    def test_a_channel_its_group_passes_over_is_passed_over_here_too(self):
        """The walk takes a group's channels directly, so the group's own format setting is read:
        a channel it would never pick is passed over (dev/changelog/1807)."""
        from tests.support.seed import make_channel_test
        small = self.channel('CBS 29', 100)
        big = self.channel('CBS 31', 10)
        make_channel_test(small, all_null=False, status='COMPLETED', resolution='1280x720', fps=59.94)
        make_channel_test(big, all_null=False, status='COMPLETED', resolution='1920x1080', fps=59.94)
        make_group('Eagles CBS', members=[small, big], format_strategy='highest_resolution',
                   format_resolution='1920x1080', format_fps=60)
        db.session.commit()
        for c in (small, big):
            self.lists(c, self.wide_start, hours=3.5)
        rid = self.recording(self.lone)
        moved, rec = self.fail_over(rid)
        self.assertIn(small.id, self.moves(rid)[0]['quality']['passed_channel_ids'])

    def test_a_channel_never_checked_is_never_passed_over(self):
        self.quality(record_quality='highest_resolution')
        fresh = self.channel('Sport 7', 90)
        self.lists(fresh, self.wide_start, hours=3.5)
        rid = self.recording(self.lone)
        moved, rec = self.fail_over(rid)
        self.assertNotEqual(rec.channel_id, self.wide[0].id)
        self.assertNotIn(fresh.id, self.moves(rid)[0]['quality']['passed_channel_ids'])


class QualityPlayTests(_Quality):

    def quality(self, **answers):
        # One sandbox write: a second one replaces the first.
        self.t.sandbox_config({'sports_data': {'game_times': answers},
                               'integrations': {'output_feed': {'enabled': True, 'username': 'u',
                                                                'password': 'p', 'mode': 'redirect'}}})

    def play(self, **kw):
        import app.output_feed as feed
        from app.config import load_config
        return feed.resolve_game_play(self.event, self.league, 1, 'race', load_config(), now=self.now, **kw)

    def test_the_output_quality_passes_over_a_channel_in_another_format(self):
        self.quality(output_quality='highest_resolution')
        play = self.play()
        self.assertEqual(play.member.id, self.wide[1].id)
        self.assertIn('Not the first choice: 2 earlier channels measured in another format', play.picked)

    def test_the_recording_quality_leaves_the_play_alone(self):
        self.quality(record_quality='highest_resolution')
        self.assertEqual(self.play().member.id, self.lone.id)

    def test_with_nothing_in_the_format_usable_the_game_is_still_on(self):
        self.quality(output_quality='highest_resolution')
        play = self.play(exclude_ids=frozenset(ch.id for ch in self.wide[1:]))
        self.assertEqual(play.member.id, self.lone.id)
        self.assertIn('so this plays the best of them anyway', play.picked)


class QualityListTests(_Quality):
    """The game's channel list and Channel it would use say what the league's quality does
    (dev/changelog/1807, mockup 69)."""

    def test_the_list_names_each_side_and_marks_what_it_passes_over(self):
        self.quality(record_quality='highest_resolution')
        body = self.t.client.get(f'/api/sports/events/{self.event.id}/channels').get_json()
        q = body['quality']
        self.assertEqual((q['record']['choice'], q['record']['format']), ('highest_resolution', '1920x1080 @ 60'))
        self.assertIn('the largest picture of 2 formats', q['record']['words'])
        self.assertEqual(q['output']['choice'], 'healthiest')
        self.assertIn('time settings card; a merged channel follows its own format setting', q['settings'])
        passed = {c['id']: c['passed'] for c in body['channels']}
        self.assertIn('measured 1280x720 @ 60', passed[self.wide[0].id]['record'])
        self.assertNotIn('output', passed[self.wide[0].id])
        self.assertEqual(passed[self.wide[1].id], {})
        self.assertNotIn('How far it goes', body['plan'], 'how far a check goes is its own field')
        self.assertEqual(body['how'], 'until 2 work on different accounts, at most 6 checks')

    def test_channel_it_would_use_says_a_passed_over_start_moves_after_the_check(self):
        self.quality(record_quality='highest_resolution')
        body = self.t.client.get(f'/api/sports/events/{self.event.id}/channel-now').get_json()
        rec = body['record']
        self.assertIsNotNone(rec['channel'], rec.get('why'))
        self.assertEqual(rec['channel']['id'], self.lone.id, 'Record starts on the lone listing')
        self.assertIn("It measured 1280x720 @ 60, not the league's 1920x1080 @ 60", rec['note'])
        self.assertIn('the check before the game moves a recording', rec['note'])


class GroupFormatOrderTests(_Game):
    """A game's channels list a channel group's in the group's own order: the channels its format
    setting keeps first, the ones it passes over after (dev/docs/BUGS.md 2026-11-29 @ 12:05:58 AM).
    Prod's Saints at Bengals listed the 720p channels of a group locked to 1080p first."""

    def test_a_group_s_channels_its_format_setting_passes_over_come_after_the_ones_it_keeps(self):
        from tests.support.seed import make_channel_test
        small = self.channel('CBS 29', 100)
        big = self.channel('CBS 31', 90)
        make_channel_test(small, all_null=False, status='COMPLETED', resolution='1280x720', fps=59.94)
        make_channel_test(big, all_null=False, status='COMPLETED', resolution='1920x1080', fps=59.94)
        make_group('Eagles CBS', members=[small, big], format_strategy='highest_resolution',
                   format_resolution='1920x1080', format_fps=60)
        db.session.commit()
        for ch in (small, big):
            self.lists(ch, self.lead_start)
        found = recorder.event_failover_channels(self.event, now=self.now)
        ids = [ch.id for ch in found.channels]
        self.assertLess(ids.index(big.id), ids.index(small.id), 'the healthier 720p channel is not first')
        self.assertEqual(found.group_passed[small.id], ('Eagles CBS', ('1920x1080', 60)))
        self.assertNotIn(big.id, found.group_passed)
        self.assertTrue({small.id, big.id} <= found.group_ids)



class RigClockTests(unittest.TestCase):
    """The rig's race is a field event 20 minutes off, and a field event at exactly 00:00 UTC has
    no time at all (TheSportsDB's placeholder), so a suite run at 23:40 UTC lost the game's start
    and four plays picked other channels (dev/docs/BUGS.md 2026-12-23)."""

    def test_a_run_at_2340_utc_does_not_seed_the_race_at_the_placeholder_time(self):
        import datetime as dt
        from unittest import mock
        import tests.support.game_rig as rig

        class At2340(dt.datetime):
            @classmethod
            def utcnow(cls):
                return dt.datetime(2026, 12, 20, 23, 40, 12)

        case = _Game('setUp')
        with mock.patch.object(rig, 'datetime', At2340):
            case.setUp()
        try:
            self.assertNotEqual(case.race.time(), dt.time.min)
            self.assertEqual(case.race - case.now, timedelta(minutes=20))
        finally:
            case.doCleanups()


if __name__ == '__main__':
    unittest.main()
