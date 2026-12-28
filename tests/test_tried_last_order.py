"""A channel a person set to be tried last goes after every other channel of a game, and one whose
latest check failed after the ones that did not fail theirs, over every guide listing near the
game's start (dev/docs/BUGS.md 2026-12-26 @ 11:59:38 PM, dev/changelog/2388).

On prod a person marked NBC Sports California (A) "Everything, unless nothing else works" during a
game, tuned in again 10 seconds later, and it opened on that channel: a game's order went by guide
listing first, then by whether the last check passed, and by the score only after both.

Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_tried_last_order
"""
import os
import sys
import unittest
from datetime import timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.game_rig import TITLE, GameCase  # noqa: E402
from tests.support.seed import make_channel_test, make_group, make_guide_match  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import auto_rules, channel_groups as groups, connection_limits as connlim  # noqa: E402
from app import db, game_check, recorder, sports_feed  # noqa: E402
from app.auto_rules_sports import Named, event_pick, named_order  # noqa: E402
from app.game_quality import Choice, judge  # noqa: E402

BIG, SMALL = '1920x1080', '1280x720'


class _Case(GameCase):
    def ch(self, name, score, res=BIG, passed=True, last=False, start=None, title=TITLE):
        """A channel listing the game, with its latest check's answer. `title` names the listing."""
        c = self.channel(name, score)
        make_channel_test(c, all_null=False, status='COMPLETED' if passed else 'FAILED', resolution=res,
                          fps=59.94, bitrate_kbps=4000)
        if last:
            c.manual_health_adjustment = -100
        if start is not False:
            make_guide_match(self.event, c, start or self.lead_start, hours=3.5, title=title)
        db.session.commit()
        return c

    def quality(self, **answers):
        self.t.sandbox_config({'sports_data': {'game_times': answers},
                               'integrations': {'output_feed': {'enabled': True, 'username': 'u',
                                                                'password': 'p', 'mode': 'redirect'}}})
        self.assertTrue(sports_feed.set_league_channels(self.league.id, True, timedelta(days=1)))
        db.session.commit()

    def found(self):
        db.session.expire_all()
        return auto_rules.game_sources(self.event.id, self.now)

    def ids(self, showings):
        return [s.channel_id for s in showings]

    def play(self, exclude=(), quality='highest_resolution'):
        report = {}
        choice = Choice('output', quality)
        member, _why, _s = feed._sports_member(self.found().play_sources, set(), None, frozenset(exclude),
                                               quality=choice, report=report, event_id=self.event.id)
        return member.id if member is not None else None, report


class SanJoseTests(_Case):
    """The prod game's shape: the listing on the most channels holds two marked channels, one that
    fails its checks and a healthy 720p one; two healthy 1080p channels are on another listing."""

    def setUp(self):
        super().setUp()
        self.marked = self.ch('NBC A', 100, last=True)
        self.marked2 = self.ch('NBC', 90, last=True)
        self.failing = self.ch('CSN', 23, passed=False)
        self.small = self.ch('NBC D', 100, res=SMALL)
        self.other = self.ch('CW 8', 90, title='Pretend Racing Live')
        self.other2 = self.ch('CW 11', 80, title='Pretend Racing Live')

    def test_marked_go_last_and_failed_after_the_other_listing(self):
        want = [self.small.id, self.other.id, self.other2.id, self.failing.id, self.marked.id, self.marked2.id]
        found = self.found()
        self.assertEqual(self.ids(found.sources), want)
        self.assertEqual(self.ids(found.play_sources), want)
        self.assertEqual(found.pick.showing.channel_id, self.small.id, 'the pick is the first of them')
        self.assertEqual([c.id for c in recorder.event_failover_channels(self.event, now=self.now).channels], want)

    def test_a_play_reaches_a_marked_channel_only_when_all_else_failed_whatever_the_format(self):
        tried, order = [], []
        while True:
            got, report = self.play(tried)
            if got is None:
                break
            order.append((got, report['last']))
            tried.append(got)
        self.assertEqual(order, [(self.other.id, False), (self.other2.id, False), (self.small.id, False),
                                 (self.failing.id, False), (self.marked.id, True), (self.marked2.id, True)])

    def test_the_format_is_not_set_by_a_marked_channel(self):
        """The marked channels are the only 1080p ones left, so nothing is passed over for 1080p."""
        self.quality(record_quality='highest_resolution')
        for c in (self.other, self.other2, self.failing):
            make_channel_test(c, all_null=False, status='COMPLETED', resolution=SMALL, fps=59.94, bitrate_kbps=4000)
        db.session.commit()
        got, report = self.play()
        self.assertEqual(got, self.small.id)
        self.assertFalse(report['override'])
        self.assertEqual(self.found().pick.showing.channel_id, self.small.id)

    def test_the_page_names_one_channel_for_both_sides(self):
        self.quality()
        body = self.t.client.get(f'/api/sports/events/{self.event.id}/channel-now').get_json()
        self.assertEqual((body['record']['channel']['id'], body['play']['channel']['id']),
                         (self.small.id, self.small.id))

    def test_the_reason_counts_what_goes_after_it(self):
        self.assertIn('3 other channels failed the latest health check or are set to be tried last, and go after it',
                      self.found().why.channel_text)
        why = recorder.event_failover_channels(self.event, now=self.now).why
        self.assertIn('You set it to be tried last', why[self.marked.id])
        self.assertIn('Its latest health check failed', why[self.failing.id])

    def test_a_recording_that_fails_over_takes_a_marked_channel_last(self):
        rid = self.recording(self.small)
        got = []
        for _ in range(5):
            moved, rec = self.fail_over(rid)
            self.assertTrue(moved)
            got.append(rec.channel_id)
            recorder._active[rid].failed_member_ids.add(rec.channel_id)
        self.assertEqual(got[:3], [self.other.id, self.other2.id, self.failing.id])
        self.assertEqual(set(got[3:]), {self.marked.id, self.marked2.id})


class WhichListingTests(_Case):
    def test_a_listing_whose_every_channel_is_set_back_gives_way_and_says_why(self):
        self.ch('A', 100, last=True)
        self.ch('B', 20, passed=False)
        good = self.ch('C', 70, title='Pretend Racing Live')
        found = self.found()
        self.assertEqual(found.pick.showing.channel_id, good.id)
        self.assertEqual(found.why.listing, auto_rules.LISTING_WORKS)
        body = self.t.client.get(f'/api/sports/events/{self.event.id}/record').get_json()
        self.assertIn('every one of them failed its latest health check', body['notice']['text'])
        self.assertNotIn('too far from', body['notice']['text'])

    def test_a_listing_away_from_the_start_does_not_trade_places(self):
        marked = self.ch('A', 100, last=True)
        far = self.ch('B', 100, start=self.race + timedelta(minutes=95))
        self.assertEqual(self.ids(self.found().sources), [marked.id, far.id])

    def test_a_low_score_or_no_check_moves_nothing(self):
        low = self.ch('A', 10)
        never = self.channel('N', 60)
        make_guide_match(self.event, never, self.lead_start, hours=3.5, title=TITLE)
        good = self.ch('C', 100, title='Pretend Racing Live')
        self.assertEqual(self.ids(self.found().sources), [never.id, low.id, good.id])

    def test_a_marked_channel_alone_is_still_used_and_the_play_says_so(self):
        only = self.ch('A', 100, last=True)
        got, report = self.play()
        self.assertEqual((got, report['last']), (only.id, True))
        self.assertEqual(self.found().pick.showing.channel_id, only.id)


class MergedChannelTests(_Case):
    def group_of(self, *members):
        return make_group('Racing HD', members=members)

    def test_one_with_every_channel_marked_goes_last(self):
        a, b = self.ch('A', 100, last=True), self.ch('B', 90, last=True)
        single = self.ch('C', 50)
        self.group_of(a, b)
        db.session.commit()
        self.assertEqual([s.group_id is None for s in self.found().sources], [True, False])
        self.assertEqual(self.play()[0], single.id)

    def test_a_marked_channel_in_one_waits_for_the_games_other_channels(self):
        good, marked = self.ch('A', 90), self.ch('B', 100, last=True)
        single = self.ch('C', 50)
        self.group_of(good, marked)
        db.session.commit()
        self.assertEqual(self.play()[0], good.id)
        self.assertEqual(self.play([good.id])[0], single.id)
        self.assertEqual(self.play([good.id, single.id])[0], marked.id)
        self.assertEqual([c.id for c in recorder.event_failover_channels(self.event, now=self.now).channels],
                         [good.id, single.id, marked.id])


    def test_a_marked_one_whose_guide_lists_the_game_does_not_hide_the_rest_of_its_merged_channel(self):
        marked, plain = self.ch('A', 100, last=True), self.ch('B', 60, start=False)
        self.group_of(marked, plain)
        single = self.ch('C', 50, title='Pretend Racing Live')
        self.assertEqual(self.play()[0], plain.id)
        self.assertEqual(self.play([plain.id])[0], single.id)
        self.assertEqual(self.play([plain.id, single.id])[0], marked.id)

    def test_a_recording_of_one_leaves_it_before_its_marked_channel(self):
        good, marked = self.ch('A', 90), self.ch('B', 100, last=True)
        single = self.ch('C', 50)
        group = self.group_of(good, marked)
        db.session.commit()
        rid = self.recording(good, group)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, single.id))
        recorder._active[rid].failed_member_ids.add(single.id)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, marked.id))

    def test_a_rule_puts_one_last_when_only_its_marked_channel_carries_the_game(self):
        from app.database import Recording
        marked, elsewhere = self.ch('A', 100, last=True), self.ch('B', 60, start=False)
        make_guide_match(self.other, elsewhere, self.lead_start, hours=3.5, title='Pretend Sprint')
        single = self.ch('C', 50)
        self.group_of(marked, elsewhere)
        db.session.commit()
        self.assertEqual(self.found().pick.showing.channel_id, single.id)
        rid = auto_rules.create_rule(auto_rules.read_rule_values(
            {'name': 'Racing', 'search': 'grain=airings&q=PFL', 'sports_league_id': self.league.id}))
        auto_rules.evaluate_now(rid)
        db.session.expire_all()
        self.assertEqual([r.channel_id for r in Recording.query.filter_by(rule_id=rid)], [single.id])


class RuleAndSeatTests(_Case):
    def test_a_rule_records_from_where_record_would(self):
        from app.database import Recording
        self.ch('A', 100, last=True)
        self.ch('B', 90, passed=False)
        good = self.ch('C', 40)
        rid = auto_rules.create_rule(auto_rules.read_rule_values(
            {'name': 'Racing', 'search': 'grain=airings&q=PFL', 'sports_league_id': self.league.id}))
        auto_rules.evaluate_now(rid)
        db.session.expire_all()
        self.assertEqual([r.channel_id for r in Recording.query.filter_by(rule_id=rid)], [good.id])
        self.assertEqual(self.found().pick.showing.channel_id, good.id)

    def test_a_recording_leaving_a_full_account_takes_a_marked_channel_last(self):
        from app import seat_moves
        from app.config import load_config
        from app.database import Recording
        on, marked = self.ch('A', 100), self.ch('B', 100, last=True)
        failing = self.ch('C', 20, passed=False)
        rec = db.session.get(Recording, self.recording(on))
        self.assertEqual([c.id for c, _t in seat_moves.start_candidates(rec, on.account_id, load_config())],
                         [failing.id, marked.id])


class MergedChannelRankTests(unittest.TestCase):
    """Inside a merged channel, one set to be tried last goes after one that keeps failing its
    checks (dev/docs/BUGS.md, "A merged channel tried a channel marked"). In memory."""

    def ch(self, cid, score=100, last=False, failing=0, account=None):
        return SimpleNamespace(id=cid, name=f'C{cid}', health_score=score, account_id=account or cid,
                               manual_health_adjustment=-100 if last else 0, consecutive_test_failures=failing,
                               provider_channel_id=None)

    def check(self, res):
        return SimpleNamespace(resolution=res, fps=60, status='COMPLETED', bitrate_kbps=4000)

    def test_a_failing_one_goes_before_a_marked_one(self):
        marked, failing, good = self.ch(1, last=True), self.ch(2, 10, failing=5), self.ch(3, 40)
        self.assertEqual([c.id for c in groups.rank_members([marked, failing, good])], [3, 2, 1])

    def test_a_marked_and_failing_one_is_still_last(self):
        both, failing = self.ch(1, last=True, failing=9), self.ch(2, 10, failing=5)
        self.assertEqual([c.id for c in groups.rank_members([both, failing])], [2, 1])

    def test_a_lock_only_a_marked_one_matches_is_an_override_and_says_so(self):
        marked, other = self.ch(1, last=True), self.ch(2, 60)
        tests = {1: self.check(BIG), 2: self.check(SMALL)}
        got = groups.filter_by_format([marked, other], (BIG, 60), tests)
        self.assertTrue(got.override)
        self.assertEqual(groups.pick_best_member(got.members, tests).id, 2)
        self.assertEqual(groups.format_override_words(got, tests), ' except one set to be tried last')

    def test_a_lock_an_ordinary_one_matches_still_filters(self):
        marked, good, other = self.ch(1, last=True), self.ch(2, 60), self.ch(3, 90)
        tests = {1: self.check(BIG), 2: self.check(BIG), 3: self.check(SMALL)}
        got = groups.filter_by_format([marked, good, other], (BIG, 60), tests)
        self.assertEqual(([c.id for c in got.members], got.override), ([1, 2], False))

    def test_the_format_is_not_decided_by_a_marked_one(self):
        def member(ch):
            return SimpleNamespace(channel=ch, channel_id=ch.id, recording_enabled=True)
        self.assertEqual(groups.lock_ranking_ids([member(self.ch(1, last=True)), member(self.ch(2))], {}), {2})
        self.assertEqual(groups.lock_ranking_ids([member(self.ch(1, last=True))], {}), {1})

    def test_a_free_connection_does_not_bring_a_marked_one_forward(self):
        marked, good = self.ch(1, last=True), self.ch(2, 60)
        standing = {1: connlim.SEAT_FREE, 2: connlim.SEAT_BY_CUTTING_VIEWER}
        self.assertEqual(groups.pick_by_seat_standing([marked, good], seat_standing=standing).id, 2)
        standing[2] = connlim.SEAT_NONE
        self.assertEqual(groups.pick_by_seat_standing([marked, good], seat_standing=standing).id, 1)

    def test_a_move_that_spares_a_viewer_does_not_take_a_marked_one(self):
        marked, good = self.ch(1, last=True), self.ch(2, 60)
        got = recorder._pick_by_tiers([marked, good], {}, frozenset(), frozenset(), frozenset(), frozenset(), 3,
                                      viewer_account=frozenset({2}))
        self.assertEqual(got.id, 2)

    def test_with_every_one_marked_a_move_still_spares_the_viewer(self):
        watched, free = self.ch(1, 90, last=True), self.ch(2, 80, last=True)
        got = recorder._pick_by_tiers([watched, free], {}, frozenset(), frozenset(), frozenset(), frozenset(), 3,
                                      viewer_account=frozenset({1}))
        self.assertEqual(got.id, 2)


class NameOnlyTests(unittest.TestCase):
    """A game only channels' names give. No database: the order is worked out in memory."""

    def games(self, *named, tsdb=True):
        from datetime import datetime
        start = datetime(2099, 1, 1, 20)
        rule = SimpleNamespace(go_by='both' if tsdb else 'guide', wait=timedelta(0), wait_hours=0)
        game = SimpleNamespace(id=1, league_id=1, start=start, matchup=True)
        return SimpleNamespace(named_by={1: list(named)}, rules={1: rule}, listed=set(), now=start, longest={}), game

    def named(self, cid, clock, last=False, score=50):
        from datetime import datetime
        return Named(cid, 1, f'PFL {cid}', '', datetime(2099, 1, 1, 20) if clock else None, score, '', last=last)

    def test_a_marked_one_goes_after_the_rest_even_with_a_time_zone(self):
        games, game = self.games(self.named(1, True, last=True), self.named(2, False))
        self.assertEqual([n.channel_id for n in named_order(games, game)], [2, 1])
        self.assertEqual(event_pick(games, game)[0].named.channel_id, 2)

    def test_a_marked_one_is_first_when_only_its_name_gives_a_start(self):
        games, game = self.games(self.named(1, True, last=True), self.named(2, False), tsdb=False)
        self.assertEqual([n.channel_id for n in named_order(games, game)], [1, 2])
        self.assertEqual(event_pick(games, game)[0].named.channel_id, 1)
        self.assertIn('only its name gives a start', auto_rules.name_reason(named_order(games, game)).text)


    def test_a_rules_account_filter_is_asked_before_the_order(self):
        games, game = self.games(self.named(1, True, last=True), self.named(2, False))
        games.named_by[1][1].account_id = 2
        self.assertEqual(event_pick(games, game, lambda n: n.account_id == 1)[0].named.channel_id, 1)


class CheckBeforeTheGameTests(unittest.TestCase):
    def turn(self, cid, outcome, last=False):
        return game_check.Turn(game_check.Candidate(cid, f'C{cid}', cid, '', tried_last=last), outcome, rank=cid)

    def test_a_failed_channel_moves_to_a_marked_one_only_when_no_other_worked(self):
        failed, marked = self.turn(1, game_check.OUTCOME_FAILED), self.turn(2, game_check.OUTCOME_PASSED, last=True)
        good = self.turn(3, game_check.OUTCOME_PASSED)
        self.assertEqual(game_check.move_target(game_check.Pass([failed, marked, good]), 1), good)
        self.assertEqual(game_check.move_target(game_check.Pass([failed, marked]), 1), marked)

    def test_a_chosen_format_only_a_marked_channel_has_passes_nothing_over(self):
        tests = {1: SimpleNamespace(resolution=SMALL, fps=60, status='COMPLETED'),
                 2: SimpleNamespace(resolution=BIG, fps=60, status='COMPLETED')}
        rows = [SimpleNamespace(id=1, manual_health_adjustment=0), SimpleNamespace(id=2, manual_health_adjustment=-100)]
        verdict = judge(Choice('record', 'format', (BIG, 60)), rows, tests)
        self.assertTrue(verdict.override)
        self.assertEqual(verdict.passed, [])


if __name__ == '__main__':
    unittest.main()
