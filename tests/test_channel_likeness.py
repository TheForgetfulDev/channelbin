"""Marking a channel for a game puts the channels like it after that game's others
(app/channel_likeness.py, dev/changelog/2425), with the setting on and unless the dialog's switch
says no.

On prod a person moved a play off a channel and it landed on the same broadcaster under another
name, again and again: TSN 1 to TSN 1 RAW, Altitude Alternate to Altitude. Made-up league and
teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_channel_likeness
"""
import unittest

import app.output_feed as feed
from app import auto_rules, channel_avoids, channel_likeness, db, play_moves, recorder, seat_moves
from app.channel_likeness import keys
from app.config import load_config
from app.database import ChannelAvoid, GameChannelMark, Recording, SportsMatch
from app.game_check import _screen
from tests.support.seed import make_group
from tests.test_guest_logins import _GuestCase
from tests.test_tried_last_order import _Case


def alike(a, b) -> bool:
    return bool(keys(*a) & keys(*b))


class KeyTests(unittest.TestCase):
    def test_a_channel_in_another_quality_or_feed_is_alike(self):
        for a, b in ((('CA EN: TSN 1',), ('CA: TSN 1 RAW',)),
                     (('US: Altitude Sports Alternate',), ('US: Altitude Sports HD',)),
                     (('US: NBC Sports California',), ('US: NBC Sports California (A) RAW',)),
                     (('UK: Sky Sport Plus',), ('UK: Sky Sports+ SD',)),
                     (('US: Something', 'TSN1.ca'), ('CA: TSN 1 HD', '')),
                     (('One name', 'FanDuelSun.us'), ('Another name', 'fanduelsun.us'))):
            self.assertTrue(alike(a, b), (a, b))

    def test_another_channel_of_the_broadcaster_is_not(self):
        for a, b in ((('CA: TSN 1',), ('CA: TSN 2',)), (('UK: Sky Sports Action',), ('UK: Sky Sports+',)),
                     (('CA: SPORTSNET EAST',), ('CA: SPORTSNET WEST',)), (('US: ESPN',), ('US: ESPN 2',)), (('US: MLB Network',), ('US: NHL Network',))):
            self.assertFalse(alike(a, b), (a, b))

    def test_a_local_station_is_alike_only_by_its_call_sign(self):
        self.assertTrue(alike(('US: ABC 7 (WABC) New York HD',), ('US| ABC WABC NEW YORK',)))
        self.assertFalse(alike(('US: ABC 7 (WABC) New York',), ('US: ABC 7 (KGO) San Francisco',)))
        self.assertFalse(alike(('US: ABC East',), ('US: ABC West',)))

    def test_what_says_nothing_is_like_nothing(self):
        self.assertEqual(keys('Bruins at Leafs', '', 'NHL PPV EVENTS'), frozenset())
        self.assertEqual(keys('US: HD', 'CheckFixtures.dummy'), frozenset())
        self.assertEqual(keys('ESPN+ 7', 'teamarr-event-401', 'ESPN+ EVENTS'), frozenset())
        self.assertEqual(keys('', '0'), frozenset())
        self.assertEqual(keys('', 'TS'), frozenset())


class _LikeCase(_Case):
    """The marked channel, two like it that score best, and two others."""

    def setUp(self):
        super().setUp()
        self.marked = self.ch('CA: TSN 1', 100)
        self.like = self.ch('CA: TSN 1 RAW', 95)
        self.like2 = self.ch('CA EN: TSN 1 HD', 90)
        self.good = self.ch('CA: Sportsnet 360', 60)
        self.other = self.ch('CA: RDS', 50)
        self.order = [self.good.id, self.other.id, self.like.id, self.like2.id]

    def mark(self, like=True, choice=channel_avoids.AVOID_GAME, event=None):
        from unittest import mock
        with mock.patch('app.scheduler.queue_sports_match'):
            kept = channel_avoids.keep_off_channel(choice, self.marked.id, 'stream', 'wrong_game', '',
                                                   channel_avoids.SOURCE_MOVE, event_id=(event or self.event).id,
                                                   where='Watching now', like=like)
        db.session.expire_all()
        return kept

    def setting(self, on):
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'},
                               'channel_choice': {'skip_like_marked': on}})


class GameTests(_LikeCase):
    def test_a_play_goes_to_the_others_first_and_says_so_when_only_a_like_one_is_left(self):
        self.assertEqual(self.play([self.marked.id])[0], self.like.id)
        self.assertTrue(self.mark().liked)
        for n, cid in enumerate(self.order):
            got, report = self.play([self.marked.id] + self.order[:n])
            self.assertEqual((got, bool(report.get('like'))), (cid, n >= 2))

    def test_record_and_a_rule_take_another_channel(self):
        self.mark(choice=channel_avoids.KEEP_LAST)
        self.assertEqual(self.ids(self.found().sources), self.order + [self.marked.id])
        self.assertEqual(self.found().pick.showing.channel_id, self.good.id)
        rid = auto_rules.create_rule(auto_rules.read_rule_values(
            {'name': 'Racing', 'search': 'grain=airings&q=PFL', 'sports_league_id': self.league.id}))
        auto_rules.evaluate_now(rid)
        db.session.expire_all()
        self.assertEqual([r.channel_id for r in Recording.query.filter_by(rule_id=rid)], [self.good.id])

    def test_a_recording_that_fails_over_and_one_leaving_a_full_account_take_them_last(self):
        self.mark(choice=channel_avoids.KEEP_LAST)
        rid = self.recording(self.good)
        rec = db.session.get(Recording, rid)
        self.assertEqual([c.id for c, _t in seat_moves.start_candidates(rec, self.good.account_id, load_config())],
                         self.order[1:] + [self.marked.id])
        got = []
        for _ in range(3):
            moved, rec = self.fail_over(rid)
            self.assertTrue(moved)
            got.append(rec.channel_id)
            recorder._active[rid].failed_member_ids.add(rec.channel_id)
        self.assertEqual(got, self.order[1:])

    def test_the_channel_list_says_why_and_the_check_leaves_them_last(self):
        self.mark()
        found = recorder.event_failover_channels(self.event, now=self.now)
        self.assertEqual([c.id for c in found.channels], self.order)
        self.assertIn('like a channel you marked for this game', found.why[self.like.id])
        self.assertNotIn('like a channel you marked', found.why[self.good.id])
        rows = _screen(found.channels, self.now, self.now, found.like)
        self.assertEqual({r.channel.id for r in rows if r.candidate.tried_last}, {self.like.id, self.like2.id})

    def test_another_game_on_the_same_channels_is_not_touched(self):
        self.mark(event=self.other_event())
        self.assertEqual(self.play([self.marked.id])[0], self.like.id)

    def other_event(self):
        from app.database import SportsEvent
        return SportsEvent.query.filter_by(tsdb_id=8102).one()

    def test_the_switch_and_the_setting_each_turn_it_off(self):
        self.assertFalse(self.mark(like=False).liked)
        self.assertEqual(self.play([self.marked.id])[0], self.like.id)
        self.mark()
        self.assertEqual(self.play([self.marked.id])[0], self.good.id)
        self.setting(False)
        self.assertEqual(self.play([self.marked.id])[0], self.like.id)
        self.setting(True)
        self.assertEqual(self.play([self.marked.id])[0], self.good.id)

    def test_undo_and_pruning_take_the_mark_back(self):
        self.mark()
        channel_avoids.undo(ChannelAvoid.query.one().id)
        db.session.commit()
        self.assertEqual(GameChannelMark.query.count(), 0)
        self.assertEqual(self.play()[0], self.marked.id)
        self.mark()
        channel_avoids.forget_events([self.event.id])
        db.session.commit()
        self.assertEqual(GameChannelMark.query.count(), 0)

    def test_each_answer_holds_its_own_mark_and_the_last_word_counts(self):
        def undo_first():
            channel_avoids.undo(ChannelAvoid.query.order_by(ChannelAvoid.id).first().id)
            db.session.commit()
            return GameChannelMark.query.count()
        self.mark()
        self.mark(choice='league')
        self.assertEqual(undo_first(), 1, 'the league answer still stands')
        self.assertEqual(undo_first(), 0)
        self.mark()
        self.mark(choice='league', like=False)
        self.assertEqual(GameChannelMark.query.count(), 0, 'the switch was turned off the second time')

    def test_setting_try_it_last_back_takes_its_mark(self):
        self.mark(choice=channel_avoids.KEEP_LAST)
        self.mark()
        self.assertEqual(GameChannelMark.query.count(), 2)
        channel_avoids.take_back(channel_avoids.KEEP_LAST, [self.marked.id])
        db.session.commit()
        self.assertEqual([m.avoid_id for m in GameChannelMark.query], [ChannelAvoid.query.one().id])

    def test_record_says_why_when_only_a_like_one_is_left(self):
        for c in (self.good, self.other):
            SportsMatch.query.filter_by(channel_id=c.id).delete()
        db.session.commit()
        self.mark()
        text = self.t.client.get(f'/api/sports/events/{self.event.id}/record').get_json()['notice']['text']
        self.assertIn('like one you marked for this race', text)
        self.assertNotIn('you set to be tried last', text)

    def test_any_answer_marks_it_for_the_game(self):
        self.mark(choice=channel_avoids.KEEP_LAST)
        self.assertEqual(self.play()[0], self.good.id)
        self.assertEqual(self.play(self.order)[0], self.marked.id)

    def test_a_play_marked_for_itself_alone_leaves_the_game_as_it_was(self):
        play = feed.RelaySession.__new__(feed.RelaySession)
        play.event_id, play.like_marks = self.event.id, {}
        answer = feed.MoveAnswer('play', 'one', 'wrong_game', like=True)
        marked = feed._mark_plays([play], self.marked.id, answer)
        self.assertEqual(play.like_marks, {self.event.id: {self.marked.id}})
        ids = {self.like.id, self.good.id}
        self.assertEqual(channel_likeness.like_for(self.event.id, ids, play_marks=(self.marked.id,)), {self.like.id})
        self.assertEqual(channel_likeness.like_for(self.event.id, ids), frozenset())
        feed._unmark_plays(marked, self.marked.id)
        self.assertEqual(play.like_marks, {self.event.id: set()})
        self.assertEqual(feed._mark_plays([play], self.marked.id, feed.MoveAnswer('play', 'one', 'wrong_game')), [])


class MergedChannelTests(_LikeCase):
    def test_a_recording_of_one_leaves_it_before_the_channel_like_the_marked_one(self):
        self.mark()
        group = make_group('Sport HD', members=[self.good, self.like])
        db.session.commit()
        rid = self.recording(self.good, group)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, self.other.id))
        for cid in (self.other.id, self.like2.id):
            recorder._active[rid].failed_member_ids.add(cid)
        moved, rec = self.fail_over(rid)
        self.assertEqual((moved, rec.channel_id), (True, self.like.id))

    def test_a_stall_and_a_block_move_take_it_before_a_stream_found_dead(self):
        from app import connection_limits
        from app.duplicate_streams import row_key
        self.mark()
        group = make_group('Sport HD', members=[self.good, self.like, self.other])
        db.session.commit()
        for how in ('demote', 'block_move'):
            connection_limits._holders.clear()
            rid = self.recording(self.good, group)
            recorder._active[rid].dead_stream_keys.add(row_key(self.other))
            moved, rec = self.fail_over(rid, **{how: True})
            self.assertEqual((moved, rec.channel_id), (True, self.like.id), how)

    def test_one_starts_on_its_other_channel_and_on_the_like_one_when_that_is_all_there_is(self):
        self.mark()
        group = make_group('Sport HD', members=[self.like, self.good])
        db.session.commit()
        rec = db.session.get(Recording, self.recording(self.good, group))
        pick = recorder._pick_group_start(rec, rec.id, load_config())
        self.assertEqual((pick.best.id, [c.id for c in pick.like_rows]), (self.good.id, [self.like.id]))
        alone = make_group('Sport two', members=[self.like])
        db.session.commit()
        rec.group_id = alone.id
        db.session.commit()
        pick = recorder._pick_group_start(rec, rec.id, load_config())
        self.assertEqual((pick.best.id, pick.like_last_resort), (self.like.id, True))

    def test_one_with_nothing_but_the_like_channel_goes_last(self):
        self.mark()
        make_group('Sport HD', members=[self.like])
        db.session.commit()
        self.assertEqual(self.found().pick.showing.channel_id, self.good.id)
        self.assertEqual(self.play([self.marked.id])[0], self.good.id)


class DialogTests(_LikeCase):
    def remove(self, **body):
        resp = self.t.client.post(f'/api/sports/events/{self.event.id}/remove', json={
            'channel_ids': [self.marked.id], 'keep': 'game', 'reach': 'stream', 'reason': 'wrong_game', **body})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        db.session.expire_all()
        return resp.get_json()

    def offered(self):
        return self.t.client.get(f'/api/sports/events/{self.event.id}/remove-options?channel_ids={self.marked.id}'
                                 ).get_json()['like_offered']

    def test_remove_offers_it_and_does_as_the_switch_says(self):
        self.assertTrue(self.offered())
        self.assertEqual(self.remove(like=False)['liked'], 0)
        self.assertEqual(GameChannelMark.query.count(), 0)
        channel_avoids.undo(ChannelAvoid.query.one().id)
        db.session.commit()
        self.assertEqual(self.remove(like=True)['liked'], 1)
        self.assertEqual(GameChannelMark.query.one().avoid_id, ChannelAvoid.query.one().id)

    def test_with_the_setting_off_it_is_not_offered_and_marks_nothing(self):
        self.setting(False)
        self.assertFalse(self.offered())
        self.assertEqual(self.remove(like=True)['liked'], 0)
        self.assertEqual(GameChannelMark.query.count(), 0)

    def test_the_words_said_after_an_answer(self):
        self.assertIn(play_moves.LIKE_SAID, play_moves.kept_said(self.mark()))
        self.assertNotIn(play_moves.LIKE_SAID, play_moves.kept_said(self.mark(like=False)))


class TvTests(_GuestCase):
    """A TV sends nothing about it, so it follows the setting."""

    def test_a_tv_follows_the_setting(self):
        self.alpha.name = 'CA: TSN 1'
        self.play(game=True)
        self.assertTrue(self.api('/plays/play-1/move-options').get_json()['keeps'])
        resp, moved = self.ask_to_move(keep='game', reason='wrong_game')
        self.assertEqual(GameChannelMark.query.count(), 1, resp.get_data(as_text=True))
        self.assertIn(play_moves.LIKE_SAID, resp.get_json()['message'])
        resp, moved = self.ask_to_move(keep='play', reason='wrong_game')
        self.assertTrue(moved.call_args.args[1].like)

    def test_a_play_of_no_game_marks_nothing(self):
        self.alpha.name = 'CA: TSN 1'
        self.play()
        self.ask_to_move(keep='hide')
        self.assertEqual(GameChannelMark.query.count(), 0)


if __name__ == '__main__':
    unittest.main()
