"""A game is never taken from a channel whose latest health check found sound and no picture,
while any channel of the game has one (dev/docs/BUGS.md 2026-12-27, dev/changelog/2399).

On prod a play of an NFL game left a dying channel for a radio station listed beside it: four
audio tracks, no video, a passed check and a health score of 100. It sat on a black screen.

Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_no_picture_channels
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.game_rig import TITLE, GameCase  # noqa: E402
from tests.support.seed import make_channel_test, make_group, make_guide_match  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import auto_rules, channel_tester, db, game_check, recorder, seat_moves  # noqa: E402
from app.auto_rules_sports import Named, named_order  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import GROUP_FAILOVER, Recording, RecordingEvent  # noqa: E402
from app.game_quality import Choice, judge  # noqa: E402
from app.health_score import score_test_quality  # noqa: E402
from app.test_lookup import NO_PICTURE_DETAIL, no_picture, no_picture_ids  # noqa: E402


class _Case(GameCase):
    def ch(self, name, score, radio=False, listed=True):
        """A channel listing the game whose latest check worked, with a picture or without one."""
        c = self.channel(name, score)
        found = {} if radio else {'resolution': '1920x1080', 'fps': 59.94, 'video_codec': 'h264'}
        make_channel_test(c, all_null=False, status='COMPLETED', audio_codec='aac', bitrate_kbps=4000, **found)
        if listed:
            make_guide_match(self.event, c, self.lead_start, hours=3.5, title=TITLE)
        db.session.commit()
        return c

    def found(self):
        db.session.expire_all()
        return auto_rules.game_sources(self.event.id, self.now)

    def play(self, exclude=()):
        member, _why, _s = feed._sports_member(self.found().play_sources, set(), None, frozenset(exclude),
                                               quality=Choice('output', 'highest_resolution'), report={},
                                               event_id=self.event.id)
        return member.id if member is not None else None


class GameTests(_Case):
    def test_the_best_scored_channel_is_not_used_when_it_sends_no_picture(self):
        radio, good, worse = self.ch('Radio', 100, radio=True), self.ch('A', 60), self.ch('B', 40)
        found = self.found()
        self.assertEqual([s.channel_id for s in found.sources], [good.id, worse.id, radio.id])
        self.assertEqual(found.pick.showing.channel_id, good.id)
        self.assertIn('or sent no picture', found.why.channel_text)
        self.assertEqual(self.play(), good.id)
        self.assertEqual(self.play([good.id]), worse.id)
        self.assertIsNone(self.play([good.id, worse.id]), 'a play was moved to a radio station')
        why = recorder.event_failover_channels(self.event, now=self.now).why
        self.assertIn('no picture, only sound, so it is not used while another', why[radio.id])
        self.assertNotIn('picture', why[good.id])

    def test_a_game_only_radio_carries_is_still_played(self):
        radio = self.ch('Radio', 100, radio=True)
        self.assertEqual(self.play(), radio.id)
        self.assertEqual(self.found().pick.showing.channel_id, radio.id)

    def test_a_recording_never_fails_over_to_one(self):
        on, good = self.ch('On', 90), self.ch('A', 50)
        self.ch('Radio', 100, radio=True)
        rid = self.recording(on)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, good.id))
        said = RecordingEvent.query.filter_by(recording_id=rid, event_type=GROUP_FAILOVER).one().detail
        self.assertIn('passed over 1 channel whose latest health check found no picture', said)
        recorder._active[rid].failed_member_ids.add(good.id)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (False, good.id))

    def test_a_recording_leaving_a_full_account_never_takes_one(self):
        on, good = self.ch('On', 90), self.ch('A', 50)
        self.ch('Radio', 100, radio=True)
        rec = db.session.get(Recording, self.recording(on))
        self.assertEqual([c.id for c, _t in seat_moves.start_candidates(rec, on.account_id, load_config())],
                         [good.id])

    def test_a_merged_channel_leaves_its_radio_channel_out_of_a_game(self):
        radio, good = self.ch('Radio', 100, radio=True), self.ch('A', 60)
        group = make_group('Racing HD', members=(radio, good))
        db.session.commit()
        rec = db.session.get(Recording, self.recording(good, group))
        got = recorder.game_members(rec, [radio, good])
        self.assertEqual([c.id for c in got.members], [good.id])
        self.assertIn('1 channel whose latest health check found no picture: "Radio"', got.picture_note())
        self.assertEqual(recorder.game_members(rec, [radio]).members, [], 'its other channel had only failed')
        self.assertEqual(self.play(), good.id)
        self.assertIsNone(self.play([good.id]))


class MergedChannelTests(_Case):
    def group_of(self, *members):
        group = make_group('Racing HD', members=members)
        db.session.commit()
        return group

    def test_a_recording_whose_channel_died_leaves_the_group_before_its_radio_channel(self):
        radio, good, single = self.ch('Radio', 100, radio=True), self.ch('A', 60), self.ch('C', 50)
        rid = self.recording(good, self.group_of(radio, good))
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, single.id))
        recorder._active[rid].failed_member_ids.add(single.id)
        moved, rec = self.fail_over(rid)
        self.assertNotEqual(rec.channel_id, radio.id)

    def test_record_and_rules_pass_over_one_with_no_picture_at_all(self):
        radio, good = self.ch('Radio', 100, radio=True), self.ch('A', 40)
        self.group_of(radio)
        self.assertEqual(self.found().pick.showing.channel_id, good.id)
        self.assertIsNone(self.found().pick.showing.group_id)
        rid = auto_rules.create_rule(auto_rules.read_rule_values(
            {'name': 'Racing', 'search': 'grain=airings&q=PFL', 'sports_league_id': self.league.id}))
        auto_rules.evaluate_now(rid)
        db.session.expire_all()
        self.assertEqual([r.channel_id for r in Recording.query.filter_by(rule_id=rid)], [good.id])


class NameOnlyTests(unittest.TestCase):
    def test_a_name_whose_channel_sends_no_picture_goes_after_the_rest(self):
        start = datetime(2099, 1, 1, 20)

        def named(cid, clock, **kw):
            return Named(cid, 1, f'PFL {cid}', '', start if clock else None, 50, '', **kw)
        rule = SimpleNamespace(go_by='both', wait=timedelta(0), wait_hours=0)
        games = SimpleNamespace(named_by={1: [named(1, True, no_picture=True), named(2, False), named(3, False, last=True)]},
                                rules={1: rule}, listed=set(), now=start, longest={})
        order = named_order(games, SimpleNamespace(id=1, league_id=1, start=start, matchup=True))
        self.assertEqual([n.channel_id for n in order], [2, 3, 1])
        self.assertIn('1 channel sent no picture', auto_rules.name_reason(order).text)


class CheckTests(_Case):
    def test_only_a_check_that_worked_and_found_sound_says_no_picture(self):
        def check(**kw):
            return SimpleNamespace(**{'status': 'COMPLETED', 'audio_codec': 'aac', 'video_codec': None,
                                      'resolution': None, **kw})
        self.assertTrue(no_picture(check()))
        for other in (None, check(status='FAILED'), check(audio_codec=None), check(video_codec='h264'),
                      check(resolution='1920x1080')):
            self.assertFalse(no_picture(other), other)
        self.assertEqual(no_picture_ids([1, 2], {1: check()}), {1})
        self.assertEqual(no_picture_ids([1], {1: check()}), frozenset(), 'nothing else to use')

    def test_the_check_before_a_game_counts_it_as_not_working(self):
        radio, good = self.ch('Radio', 100, radio=True), self.ch('A', 60)
        rec_id = self.recording(good)
        from app.test_lookup import latest_tests_by_channel
        latest = latest_tests_by_channel([radio.id, good.id])
        turns = {}
        for c in (radio, good):
            cand = game_check.Candidate(c.id, c.name, c.account_id, '')
            turns[c.id] = channel_tester._game_check_turn(self.t.app, cand, latest[c.id].id, rec_id, load_config())
        self.assertEqual((turns[radio.id].outcome, turns[radio.id].reason),
                         (game_check.OUTCOME_FAILED, NO_PICTURE_DETAIL))
        self.assertEqual(turns[good.id].outcome, game_check.OUTCOME_PASSED)

    def test_a_games_summary_does_not_count_it_as_working(self):
        self.ch('Radio', 100, radio=True)
        self.ch('A', 60)
        found = game_check.summaries([self.event], load_config(), self.now)[self.event.id]
        self.assertEqual((found.carrying, found.works, found.failed), (2, 1, 1))

    def test_the_note_alone_costs_a_radio_channel_nothing(self):
        def score(detail):
            t = make_channel_test(self.radio, all_null=False, status='COMPLETED', audio_codec='aac',
                                  duration_seconds=60, drop_count=0, error_detail=detail)
            return score_test_quality(t, load_config())[0]
        self.radio = self.ch('Radio', 100, radio=True)
        self.assertEqual(score(NO_PICTURE_DETAIL), score(None))
        self.assertLess(score(f'Short; {NO_PICTURE_DETAIL}'), score(None))

    def test_it_is_not_what_every_other_channel_is_passed_over_for(self):
        rows = [SimpleNamespace(id=i, manual_health_adjustment=0) for i in (1, 2)]
        tests = {1: SimpleNamespace(resolution='1280x720', fps=60, status='COMPLETED'),
                 2: SimpleNamespace(resolution=None, fps=None, video_codec=None, audio_codec='aac', status='COMPLETED')}
        verdict = judge(Choice('record', 'format', ('1920x1080', 60)), rows, tests)
        self.assertTrue(verdict.override)
        self.assertEqual(verdict.passed, [])


if __name__ == '__main__':
    unittest.main()
