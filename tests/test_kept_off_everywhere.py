"""A channel a person kept off a game is a last resort for an auto-record rule, for a recording
leaving a full account and for the channel named on a scheduled merged channel, as it is for
Record and the IPTV output (dev/docs/BUGS.md 2026-12-28, "A rule recorded a game from a channel
kept off it").

Made-up league and teams; throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_kept_off_everywhere
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.seed import make_account, make_channel, make_group, one_stream  # noqa: E402
from tests.test_channel_likeness import _LikeCase  # noqa: E402

from app import auto_rules, channel_avoids, db, record_plan, recorder, seat_moves  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import EPGEntry, Recording, RuleMatch, SportsMatch  # noqa: E402


class _KeptCase(_LikeCase):
    """`marked` scores best and is kept off the game on every copy; nothing is like it here."""

    def setUp(self):
        super().setUp()
        self.setting(False)

    def keep(self, channel=None, reach=channel_avoids.REACH_STREAM):
        with mock.patch('app.scheduler.queue_sports_match'):
            channel_avoids.keep([(channel or self.marked).id], channel_avoids.AVOID_GAME, reach, 'wrong_game', '',
                                channel_avoids.SOURCE_MOVE, event_id=self.event.id)
        db.session.expire_all()

    def only(self, *channels):
        """Take every other channel's listing out of the guide."""
        keep = {c.provider_channel_id for c in channels}
        for model in (EPGEntry, SportsMatch):
            model.query.filter(model.provider_channel_id.notin_(keep)).delete(synchronize_session=False)
        db.session.commit()

    def run_rule(self, **more):
        rid = auto_rules.create_rule(auto_rules.read_rule_values(
            {'name': 'Racing', 'search': 'grain=airings&q=PFL', **more}))
        auto_rules.evaluate_now(rid)
        db.session.expire_all()
        return Recording.query.filter_by(rule_id=rid).all(), RuleMatch.query.filter_by(rule_id=rid).all()


class RuleTests(_KeptCase):
    def test_a_rule_takes_another_channel(self):
        self.keep()
        for more in ({}, {'sports_league_id': self.league.id}):
            with self.subTest(more):
                Recording.query.delete()
                db.session.commit()
                recs, _rows = self.run_rule(**more)
                self.assertEqual([r.channel_id for r in recs], [self.like.id])

    def test_the_only_channel_it_finds_is_used_and_said(self):
        self.only(self.marked)
        self.keep()
        recs, rows = self.run_rule()
        self.assertEqual([r.channel_id for r in recs], [self.marked.id])
        self.assertIn(f'You kept "{self.marked.name}" off this game', rows[0].detail)

    def test_another_title_of_the_same_game_is_recorded_and_the_kept_off_one_is_not(self):
        self.only(self.marked)
        other = self.ch('CA: Extra', 40, title='PFL Tonight')
        self.keep()
        recs, rows = self.run_rule()
        self.assertEqual([r.channel_id for r in recs], [other.id])
        self.assertIn(f'"{other.name}" lists it at the same time',
                      next(m.detail for m in rows if m.recording_id is None))

    def test_a_channel_the_rule_may_not_record_does_not_stand_in_for_it(self):
        """With PPV, event and team channels off, a rule about a league drops them: one that lists
        the game must not be why the kept-off channel is passed over, or nothing records it."""
        self.only(self.marked)
        other = self.ch('CA: Extra', 40, title='PFL Tonight')
        self.keep()
        with mock.patch('app.sports_match.left_off_channel_ids', lambda ids: {other.id} & set(ids)):
            recs, _rows = self.run_rule(sports_league_id=self.league.id)
        self.assertEqual([r.channel_id for r in recs], [self.marked.id])

    def test_a_game_being_recorded_from_an_earlier_listing_is_not_recorded_again(self):
        self.only(self.marked)
        other = self.ch('CA: Extra', 40, title='PFL Tonight')
        self.keep()
        listing = EPGEntry.query.filter_by(provider_channel_id=other.provider_channel_id).one()
        started = datetime.utcnow().replace(second=0, microsecond=0) - timedelta(minutes=20)
        SportsMatch.query.filter_by(provider_channel_id=other.provider_channel_id).update(
            {'program_start_time': started})
        listing.start_time = started
        mine = EPGEntry.query.filter_by(provider_channel_id=self.marked.provider_channel_id).one()
        listing.stop_time = mine.start_time + timedelta(hours=2)
        db.session.commit()
        self.assertEqual([r.channel_id for r in self.run_rule()[0]], [self.marked.id],
                         'on air and not recorded, it stands in for nothing')
        Recording.query.delete()
        db.session.add(Recording(name='Pregame', url='x', channel_id=other.id, status='IN_PROGRESS', start_time=started,
                                 stop_time=listing.stop_time, program_title=listing.title,
                                 program_start_time=started, program_stop_time=listing.stop_time))
        db.session.commit()
        recs, rows = self.run_rule()
        self.assertEqual(recs, [])
        self.assertIn(f'"{other.name}" lists it at the same time', rows[0].detail)

    def test_a_merged_channel_moved_off_the_kept_listing_still_carries_the_game(self):
        group = make_group('Sport HD', members=[self.marked, self.good])
        self.only(self.marked, self.good)
        extra = self.ch('CA: Extra', 40, title='PFL Tonight')
        db.session.commit()
        self.keep()
        self.keep(channel=extra)
        recs, _rows = self.run_rule()
        self.assertEqual([r.group_id for r in recs], [group.id])

    def test_one_accounts_copy_kept_off_gives_way_to_another_accounts(self):
        copy = make_channel(make_account('Second'), stream_id=901, name=self.marked.name)
        one_stream(self.marked, copy)
        db.session.commit()
        self.only(self.marked)
        lead = self.found().pick.showing.channel_id
        self.keep(channel=db.session.get(type(copy), lead), reach=channel_avoids.REACH_ONE)
        recs, _rows = self.run_rule()
        self.assertEqual([r.channel_id for r in recs], [({self.marked.id, copy.id} - {lead}).pop()])

    def test_a_merged_channel_is_judged_by_a_listing_that_was_not_kept_off(self):
        make_group('Sport HD', members=[self.marked, self.good])
        db.session.commit()
        self.keep()
        recs, rows = self.run_rule()
        self.assertEqual(len(recs), 1)
        self.assertIsNotNone(recs[0].group_id)
        self.assertEqual(recs[0].source_provider_channel_id, self.good.provider_channel_id)
        self.assertNotIn('You kept', rows[0].detail)

    def test_a_merged_channel_of_nothing_else_goes_after_the_others(self):
        make_group('Sport HD', members=[self.marked])
        db.session.commit()
        self.keep()
        recs, _rows = self.run_rule()
        self.assertEqual([(r.group_id, r.channel_id) for r in recs], [(None, self.like.id)])

    def test_with_nothing_kept_off_the_best_channel_is_taken(self):
        recs, _rows = self.run_rule()
        self.assertEqual([r.channel_id for r in recs], [self.marked.id])


class FullAccountTests(_KeptCase):
    def setUp(self):
        super().setUp()
        self.rid = self.recording(self.other)

    def tiers(self):
        rec = db.session.get(Recording, self.rid)
        return seat_moves.start_candidates(rec, self.other.account_id, load_config())

    def test_a_recording_leaving_a_full_account_takes_it_last_and_says_so(self):
        self.keep()
        got = self.tiers()
        self.assertEqual([c.id for c, _t in got], [self.like.id, self.like2.id, self.good.id, self.marked.id])
        self.assertIn('you kept it off this game', seat_moves.TIER_WORDS[got[-1][1]])

    def test_a_copy_kept_off_alone_gives_way_to_its_other_account(self):
        copy = make_channel(make_account('Second'), stream_id=901, name=self.marked.name)
        one_stream(self.marked, copy)
        db.session.commit()
        lead = next(c.id for c, _t in self.tiers() if c.id in (self.marked.id, copy.id))
        self.keep(channel=db.session.get(type(copy), lead), reach=channel_avoids.REACH_ONE)
        got = [c.id for c, _t in self.tiers()]
        self.assertIn(({self.marked.id, copy.id} - {lead}).pop(), got)
        self.assertNotIn(lead, got)


class StampTests(_KeptCase):
    """record_plan names the channel the start would take."""

    def stamp(self, group, supplied, listing_of=None):
        rec = db.session.get(Recording, self.recording(listing_of or self.good, group))
        rec.status = 'SCHEDULED'
        db.session.commit()
        got = record_plan._resolve_group_member(
            group, supplied.id, rec.start_time, rec.stop_time, 3, exclude_recording_id=rec.id,
            listing=record_plan._listing_of(rec))
        return got, recorder._pick_group_start(rec, rec.id, load_config()).best.id

    def twin(self, channel):
        """A row of `channel`'s stream on another account, so a one-copy answer leaves it carried."""
        copy = make_channel(make_account('Second'), stream_id=901, name=channel.name, hidden=False)
        one_stream(channel, copy)
        db.session.commit()

    def test_a_channel_like_a_marked_one_is_not_named(self):
        self.setting(True)
        self.mark()
        group = make_group('Sport HD', members=[self.like, self.good])
        db.session.commit()
        (cid, why), start = self.stamp(group, self.like)
        self.assertEqual((cid, start), (self.good.id, self.good.id))
        self.assertIn('like a channel you marked', why)

    def test_a_copy_kept_off_is_not_named(self):
        self.twin(self.like)
        self.keep(channel=self.like, reach=channel_avoids.REACH_ONE)
        group = make_group('Sport HD', members=[self.like, self.good])
        db.session.commit()
        (cid, why), _start = self.stamp(group, self.like)
        self.assertEqual(cid, self.good.id)
        self.assertIn('you kept it off this game', why)

    def test_a_channel_with_no_guide_is_named_before_one_kept_off(self):
        for model in (EPGEntry, SportsMatch):
            model.query.filter_by(provider_channel_id=self.good.provider_channel_id).delete()
        self.twin(self.like)
        self.keep(channel=self.like, reach=channel_avoids.REACH_ONE)
        group = make_group('Sport HD', members=[self.like, self.good])
        db.session.commit()
        (cid, _why), _start = self.stamp(group, self.like, listing_of=self.like2)
        self.assertEqual(cid, self.good.id)

    def test_the_only_channel_is_still_named(self):
        self.setting(True)
        self.mark()
        group = make_group('Sport HD', members=[self.like])
        db.session.commit()
        (cid, why), start = self.stamp(group, self.like, listing_of=self.like)
        self.assertEqual((cid, why, start), (self.like.id, None, self.like.id))

    def test_a_showing_being_planned_is_asked_too(self):
        """At create there is no recording yet: the guide listing stands for it."""
        self.setting(True)
        self.mark()
        group = make_group('Sport HD', members=[self.like, self.good])
        db.session.commit()
        entry = EPGEntry.query.filter_by(provider_channel_id=self.good.provider_channel_id).first()
        cid, _why = record_plan._resolve_group_member(
            group, self.like.id, entry.start_time, entry.start_time + timedelta(hours=1), 3,
            listing=record_plan._listing_of(entry))
        self.assertEqual(cid, self.good.id)


del _LikeCase, _KeptCase
if __name__ == '__main__':
    unittest.main()
