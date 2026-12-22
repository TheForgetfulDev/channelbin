"""A failed test of an event or team channel before its game does not count toward its health
score (app/event_channels.py, dev/changelog/2203, dev/docs/BUGS.md 2026-12-22 @ 04:04:26 PM).

What this file pins:

  - CategoryTests: which category names read as event or team channels.
  - LiveTests: a placeholder, no-data or no-answer failure of such a channel within 48 hours
    before a game listed on its stream is stored as not counted, naming the game, and moves
    neither the score, the streak, nor any other copy of the stream; a pass, a failure after
    the start, a failure during one game with the next already listed, a game too far off, a non-event category, a "not found", a rejected match and a
    match already gone each count as before.
  - ReplayTests: a replay and the streak recount leave a not-counted test out, whatever
    quality it carries.
  - BackfillTests: migration 194's obligation marks the failures already on record and replays
    every channel, copy and carrying successor that read one, once.
  - PageTests: the channel page names why the test does not count.

No network, no ffmpeg.
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, duplicate_streams, event_channels  # noqa: E402
from app.channel_tester import PLACEHOLDER_DETAIL, TestSignals  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ChannelTest, SportsEvent, SportsLeague, SportsMatch, TEST_NOT_COUNTED_BEFORE_GAME,
    TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from app.health_recompute import (  # noqa: E402
    observation_ledger, recompute_failure_streak)
from app.health_score import apply_test_health_observation  # noqa: E402
from app.migrations import (  # noqa: E402
    _BF_BEFORE_GAME_TESTS, obligation_pending, register_obligation)
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402

PPV = 'US| NHL PPV'
NOT_FOUND = 'Server returned 404 Not Found'
URL = 'http://streams.example/live/u/p/901.ts'


class _Case(unittest.TestCase):
    """One event channel's stream on two accounts (`a`, `b`), a network channel (`net`), and a
    game three hours from now listed on the event channel's stream."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.ctx = self.t.app.app_context()
        self.ctx.push()
        acct_a = seed.make_account(name='harbor-one')
        acct_b = seed.make_account(name='harbor-two')
        self.a = seed.make_channel(acct_a, name='NHL | 03 - 7pm Gulls @ Bears', category_name=PPV)
        self.b = seed.make_channel(acct_b, name='NHL 03', category_name=PPV)
        self.net = seed.make_channel(acct_a, name='Harbor 4', category_name='US| FOX NETWORK')
        for ch in (self.a, self.b):
            ch.stream_url = ch.raw_stream_url = URL
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        self.cfg = load_config()
        self.now = datetime.utcnow().replace(microsecond=0)
        league = SportsLeague(tsdb_id=9001, name='Pretend League', sport='Ice Hockey',
                              current_season='2099', match_terms=json.dumps(['NHL']))
        db.session.add(league)
        db.session.flush()
        self.league_id = league.id
        self.game = self.make_game(self.now + timedelta(hours=3), 7001)
        self.match(self.a, self.game)
        self.match(self.net, self.game)
        db.session.commit()

    def tearDown(self):
        self.ctx.pop()
        self.t.cleanup()

    def make_game(self, start, tsdb_id):
        ev = SportsEvent(tsdb_id=tsdb_id, league_id=self.league_id, name='Gulls @ Bears',
                         home_team_id=101, away_team_id=102, home_name='Bears',
                         away_name='Gulls', start_at=start, guide_start=start,
                         local_date=start.date())
        db.session.add(ev)
        db.session.flush()
        return ev.id

    def match(self, channel, event_id, **kw):
        pc = db.session.get(Channel, channel.id).provider_channel_id
        start = db.session.get(SportsEvent, event_id).start_at
        db.session.add(SportsMatch(
            event_id=event_id, provider_channel_id=pc, kind='guide', program_start_time=start,
            title_key=f'gulls @ bears {event_id}', episode_key='', program_title='Gulls @ Bears',
            strength='strong', airing='first', reason='test', **kw))
        db.session.flush()

    def observe(self, channel, status=TEST_STATUS_FAILED, stderr='', placeholder=False,
                at=None, game_check_event_id=None):
        played = status == TEST_STATUS_COMPLETED
        ct = seed.make_channel_test(
            channel, status=status, connected=played, duration_seconds=10,
            frame_pct=100.0 if played else None, drop_count=0,
            error_detail=(f'{PLACEHOLDER_DETAIL}: finite clip' if placeholder
                          else (stderr or None)))
        ct.test_started_at = at or self.now
        ct.game_check_event_id = game_check_event_id
        db.session.commit()
        apply_test_health_observation(
            self.t.app, ct.id, signals=TestSignals(stderr=stderr, placeholder=placeholder))
        db.session.expire_all()
        return db.session.get(ChannelTest, ct.id)

    def row(self, channel):
        db.session.expire_all()
        return db.session.get(Channel, channel.id)


class CategoryTests(unittest.TestCase):

    def test_event_and_team_categories(self):
        for name in ('US| NHL PPV', 'US | NHL Teams', 'US| ESPN+ PPV', 'US | NFL (Game Pass)',
                     'UK | Sky Sports Events', 'NHL Center Ice', 'Pay-Per-View', 'NBA League Pass'):
            self.assertTrue(event_channels.is_event_category(name), name)

    def test_other_categories(self):
        for name in (None, '', 'US| FOX NETWORK', 'US| CBS ᴴᴰ', 'UK| SPORTS', 'Teamsters TV News',
                     'US| REPLAY', 'Radio'):
            self.assertFalse(event_channels.is_event_category(name), name)


class LiveTests(_Case):

    def test_a_placeholder_before_the_game_does_not_count(self):
        t = self.observe(self.a, placeholder=True)
        self.assertEqual(t.not_counted, TEST_NOT_COUNTED_BEFORE_GAME)
        self.assertEqual(t.not_counted_event_id, self.game)
        self.assertIsNone(t.quality_score)
        self.assertIsNotNone(t.scope)
        self.assertIsNone(self.row(self.a).health_score)
        self.assertEqual(self.row(self.a).consecutive_test_failures or 0, 0)
        # A fact about the stream would have reached the other copy: it did not.
        self.assertIsNone(self.row(self.b).health_score)
        self.assertEqual(self.row(self.b).consecutive_test_failures or 0, 0)

    def test_no_data_and_no_answer_before_the_game_do_not_count(self):
        self.assertEqual(self.observe(self.a).not_counted, TEST_NOT_COUNTED_BEFORE_GAME)
        t = self.observe(self.a, stderr='Connection timed out')
        self.assertEqual(t.not_counted, TEST_NOT_COUNTED_BEFORE_GAME)
        self.assertIsNone(self.row(self.a).health_score)

    def test_the_other_copy_of_the_stream_finds_the_game_too(self):
        """The match is the provider channel's, so account B's row of the stream has it."""
        t = self.observe(self.b, placeholder=True)
        self.assertEqual(t.not_counted, TEST_NOT_COUNTED_BEFORE_GAME)

    def test_a_pass_before_the_game_counts(self):
        t = self.observe(self.a, status=TEST_STATUS_COMPLETED)
        self.assertIsNone(t.not_counted)
        self.assertIsNotNone(self.row(self.a).health_score)

    def test_a_failure_after_the_start_counts(self):
        t = self.observe(self.a, placeholder=True, at=self.now + timedelta(hours=3, minutes=5))
        self.assertIsNone(t.not_counted)
        self.assertIsNotNone(self.row(self.a).health_score)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)

    def test_a_failure_during_a_game_counts_whatever_is_listed_next(self):
        """A team or event channel carries a game most nights: the next one being listed does
        not make a failure in the middle of tonight's a pre-game one."""
        tonight = self.make_game(self.now - timedelta(hours=1), 7003)
        self.match(self.a, tonight)
        db.session.commit()
        t = self.observe(self.a, stderr='')
        self.assertIsNone(t.not_counted)
        self.assertIsNotNone(self.row(self.a).health_score)
        # Four hours on, tonight's game is over and the next one is what the channel waits for.
        t = self.observe(self.a, placeholder=True, at=self.now + timedelta(minutes=10))
        self.assertIsNone(t.not_counted)
        SportsEvent.query.filter_by(id=tonight).update(
            {'start_at': self.now - timedelta(hours=5)})
        db.session.commit()
        t = self.observe(self.a, placeholder=True, at=self.now + timedelta(minutes=20))
        self.assertEqual(t.not_counted_event_id, self.game)

    def test_a_game_more_than_48_hours_off_counts(self):
        t = self.observe(self.a, placeholder=True, at=self.now - timedelta(hours=46))
        self.assertIsNone(t.not_counted)
        t = self.observe(self.a, placeholder=True, at=self.now - timedelta(hours=44))
        self.assertEqual(t.not_counted, TEST_NOT_COUNTED_BEFORE_GAME)

    def test_a_channel_in_another_category_counts(self):
        t = self.observe(self.net, placeholder=True)
        self.assertIsNone(t.not_counted)
        self.assertIsNotNone(self.row(self.net).health_score)

    def test_a_not_found_counts(self):
        t = self.observe(self.a, stderr=NOT_FOUND)
        self.assertIsNone(t.not_counted)
        self.assertIsNotNone(self.row(self.a).health_score)

    def test_a_rejected_or_gone_match_is_no_game(self):
        SportsMatch.query.update({'rejected_at': self.now})
        db.session.commit()
        self.assertIsNone(self.observe(self.a, placeholder=True).not_counted)
        SportsMatch.query.update({'rejected_at': None, 'gone_since': self.now - timedelta(minutes=1)})
        db.session.commit()
        self.assertIsNone(self.observe(self.a, placeholder=True).not_counted)
        # Gone only after the test began: it was listed when the test ran.
        SportsMatch.query.update({'gone_since': self.now + timedelta(minutes=30)})
        db.session.commit()
        self.assertEqual(self.observe(self.a, placeholder=True).not_counted,
                         TEST_NOT_COUNTED_BEFORE_GAME)

    def test_the_game_check_names_its_game_when_the_stream_lists_none(self):
        SportsMatch.query.delete()
        db.session.commit()
        self.assertIsNone(self.observe(self.a, placeholder=True).not_counted)
        t = self.observe(self.a, placeholder=True, game_check_event_id=self.game)
        self.assertEqual(t.not_counted_event_id, self.game)

    def test_the_earliest_game_ahead_is_named(self):
        sooner = self.make_game(self.now + timedelta(hours=1), 7002)
        self.match(self.a, sooner)
        db.session.commit()
        self.assertEqual(self.observe(self.a, placeholder=True).not_counted_event_id, sooner)


class ReplayTests(_Case):

    def test_ledger_and_streak_leave_out_a_marked_test(self):
        t = self.observe(self.a, placeholder=True, at=self.now + timedelta(hours=4))
        self.assertIsNone(t.not_counted)
        self.assertEqual(len(observation_ledger(self.a.id, self.cfg)), 1)
        self.assertEqual(recompute_failure_streak(self.a.id), 1)
        # One from before the rule keeps the quality it was blended with.
        t.not_counted, t.not_counted_event_id = TEST_NOT_COUNTED_BEFORE_GAME, self.game
        db.session.commit()
        self.assertEqual(observation_ledger(self.a.id, self.cfg), [])
        self.assertEqual(observation_ledger(self.b.id, self.cfg), [])
        self.assertEqual(recompute_failure_streak(self.a.id), 0)


class BackfillTests(_Case):

    def _old_failures(self):
        """Failures blended before the rule existed: blended as a network channel's, then
        moved into a PPV category, as the upgrade finds them."""
        for ch in (self.a,):
            db.session.get(Channel, ch.id).category_name = 'Elsewhere'
        db.session.commit()
        early = self.observe(self.a, placeholder=True)
        late = self.observe(self.a, placeholder=True, at=self.now + timedelta(hours=4))
        db.session.get(Channel, self.a.id).category_name = PPV
        db.session.commit()
        self.assertIsNotNone(self.row(self.a).health_score)
        self.assertIsNotNone(self.row(self.b).health_score)
        return early, late

    def test_marks_what_it_can_and_replays_every_copy_once(self):
        early, late = self._old_failures()
        self.assertEqual(self.row(self.b).health_score_sample_count, 2)
        register_obligation(_BF_BEFORE_GAME_TESTS)
        db.session.commit()
        self.assertEqual(event_channels.backfill_before_game(self.cfg), 1)
        db.session.expire_all()
        self.assertEqual(db.session.get(ChannelTest, early.id).not_counted,
                         TEST_NOT_COUNTED_BEFORE_GAME)
        self.assertIsNone(db.session.get(ChannelTest, late.id).not_counted)
        # The early one kept its quality: history, not an observation.
        self.assertIsNotNone(db.session.get(ChannelTest, early.id).quality_score)
        # Both rows of the stream now read one observation, the late failure.
        self.assertEqual(self.row(self.a).health_score_sample_count, 1)
        self.assertEqual(self.row(self.b).health_score_sample_count, 1)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        self.assertFalse(obligation_pending(_BF_BEFORE_GAME_TESTS))
        # Discharged: a second start does nothing.
        self.assertEqual(event_channels.backfill_before_game(self.cfg), 0)

    def test_a_successor_that_carries_the_history_is_replayed(self):
        from app.database import ChannelReplacement
        early, _late = self._old_failures()
        successor = seed.make_channel(db.session.get(Channel, self.a.id).account,
                                      name='NHL 03 new', category_name=PPV)
        db.session.add(ChannelReplacement(
            old_channel_id=self.a.id, new_channel_id=successor.id,
            accepted_at=self.now + timedelta(days=1), match_kind='picked', health_carried=True,
            old_name='NHL | 03 - 7pm Gulls @ Bears'))
        db.session.commit()
        sid = successor.id
        from app.health_recompute import recompute_in_place
        recompute_in_place(db.session.get(Channel, sid), self.cfg, 'test seed')
        db.session.commit()
        self.assertEqual(db.session.get(Channel, sid).health_score_sample_count, 2)
        register_obligation(_BF_BEFORE_GAME_TESTS)
        db.session.commit()
        event_channels.backfill_before_game(self.cfg)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, sid).health_score_sample_count, 1)

    def test_nothing_owed_nothing_done(self):
        early, _late = self._old_failures()
        self.assertEqual(event_channels.backfill_before_game(self.cfg), 0)
        db.session.expire_all()
        self.assertIsNone(db.session.get(ChannelTest, early.id).not_counted)


class PageTests(_Case):

    def test_the_channel_page_says_why(self):
        self.observe(self.a, placeholder=True)
        cid = self.a.id
        db.session.remove()
        html = self.t.client.get(f'/channels/{cid}').get_data(as_text=True)
        self.assertIn('Not counted: before its game', html)
        self.assertIn('Gulls @ Bears at', html)
        self.assertNotIn('Rolled back by hand', html)


if __name__ == '__main__':
    unittest.main()
