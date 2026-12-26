"""A check of an event or team channel outside its game's time does not count toward its health
score, passed or failed (app/event_channels.py, dev/changelog/2372; the first form of the rule is
dev/changelog/2203, dev/docs/BUGS.md 2026-12-22 @ 04:04:26 PM).

What this file pins:

  - CategoryTests: which category names read as event or team channels.
  - OutsideGameTests: the pure choice of game, at each edge.
  - LiveTests: a check outside every game listed on the stream within 7 days is stored as not
    counted, naming the game, and moves neither the score, the streak, nor any other copy of the
    stream, whatever it found; one during a game, one about the account, one with no such game and
    one of another category count as before.
  - ReplayTests: a replay and the streak recount leave a not-counted test out, whatever
    quality it carries.
  - BackfillTests: migration 211's obligation marks the tests already on record and replays
    every channel, copy and carrying successor that read one, once.
  - PageTests: the channel page names why a test does not count, and why there is no score.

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
    Channel, ChannelTest, SportsEvent, SportsLeague, SportsMatch, TEST_NOT_COUNTED_OUTSIDE_GAME,
    TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from app.health_recompute import (  # noqa: E402
    observation_ledger, recompute_failure_streak)
from app.health_score import apply_test_health_observation  # noqa: E402
from app.migrations import (  # noqa: E402
    _BF_OUTSIDE_GAME_TESTS, obligation_pending, register_obligation)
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


class OutsideGameTests(unittest.TestCase):

    def setUp(self):
        self.at = datetime(2026, 12, 20, 18, 0)

    def ask(self, *games):
        return event_channels.outside_game(self.at, [
            (i, self.at + timedelta(minutes=m), None if gone is None else self.at + timedelta(minutes=gone))
            for i, m, gone in games])

    def test_the_edges_of_a_game(self):
        self.assertEqual(self.ask((1, 1, None)), 1)            # a minute before it starts
        self.assertIsNone(self.ask((1, 0, None)))              # as it starts
        self.assertIsNone(self.ask((1, -239, None)))           # a minute before it is over
        self.assertEqual(self.ask((1, -240, None)), 1)         # four hours on

    def test_seven_days_either_way(self):
        week = 7 * 24 * 60
        self.assertEqual(self.ask((1, week, None)), 1)
        self.assertIsNone(self.ask((1, week + 1, None)))
        self.assertEqual(self.ask((1, -week, None)), 1)
        self.assertIsNone(self.ask((1, -week - 1, None)))

    def test_during_any_game_counts_whatever_else_is_listed(self):
        self.assertIsNone(self.ask((1, -60, None), (2, 60, None), (3, -600, None)))

    def test_the_next_game_is_named_before_the_last(self):
        self.assertEqual(self.ask((1, -300, None), (2, 600, None), (3, 1200, None)), 2)
        self.assertEqual(self.ask((1, -600, None), (2, -300, None)), 2)

    def test_a_match_already_gone(self):
        self.assertIsNone(self.ask((1, 60, -1)))               # gone before the test: not listed
        self.assertEqual(self.ask((1, 60, 1)), 1)
        # A guide drops a listing once it is over: the game was still this channel's.
        self.assertEqual(self.ask((1, -300, -30)), 1)
        self.assertIsNone(self.ask((1, -60, -30)))             # and it is on, so the test counts
        self.assertIsNone(self.ask((1, -300, -400)))           # gone before it ever started


class LiveTests(_Case):

    def assert_left_out(self, t, game=None):
        self.assertEqual(t.not_counted, TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.assertEqual(t.not_counted_event_id, game or self.game)
        self.assertIsNone(t.quality_score)
        self.assertIsNotNone(t.scope)

    def test_a_failure_before_the_game_does_not_count(self):
        self.assert_left_out(self.observe(self.a, placeholder=True))
        self.assertIsNone(self.row(self.a).health_score)
        self.assertEqual(self.row(self.a).consecutive_test_failures or 0, 0)
        # A fact about the stream would have reached the other copy: it did not.
        self.assertIsNone(self.row(self.b).health_score)
        self.assertEqual(self.row(self.b).consecutive_test_failures or 0, 0)

    def test_a_pass_before_the_game_does_not_count(self):
        self.observe(self.a, placeholder=True, at=self.now + timedelta(hours=3, minutes=5))
        before = self.row(self.a).health_score
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        self.assert_left_out(self.observe(self.a, status=TEST_STATUS_COMPLETED))
        self.assertEqual(self.row(self.a).health_score, before)
        # Nor does it end a failing streak.
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        self.assertEqual(self.row(self.b).health_score, before)

    def test_every_kind_of_failure_of_the_stream_before_the_game(self):
        for stderr in ('', 'Connection timed out', NOT_FOUND, 'Server returned 5XX Server Error reply'):
            self.assert_left_out(self.observe(self.a, stderr=stderr))
        self.assertIsNone(self.row(self.a).health_score)

    def test_a_refused_login_counts_at_any_hour(self):
        t = self.observe(self.a, stderr='Server returned 403 Forbidden (access denied)')
        self.assertIsNone(t.not_counted)
        self.assertIsNotNone(self.row(self.a).health_score)

    def test_the_other_copy_of_the_stream_finds_the_game_too(self):
        """The match is the provider channel's, so account B's row of the stream has it."""
        self.assert_left_out(self.observe(self.b, placeholder=True))

    def test_during_the_game_both_count(self):
        at = self.now + timedelta(hours=3, minutes=5)
        self.assertIsNone(self.observe(self.a, placeholder=True, at=at).not_counted)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        low = self.row(self.a).health_score
        t = self.observe(self.a, status=TEST_STATUS_COMPLETED, at=at + timedelta(minutes=5))
        self.assertIsNone(t.not_counted)
        self.assertGreater(self.row(self.a).health_score, low)

    def test_after_the_game_does_not_count(self):
        self.assert_left_out(self.observe(self.a, status=TEST_STATUS_COMPLETED,
                                          at=self.now + timedelta(hours=8)))

    def test_no_game_within_a_week_counts(self):
        t = self.observe(self.a, placeholder=True, at=self.now - timedelta(days=7))
        self.assertIsNone(t.not_counted)
        self.assert_left_out(self.observe(self.a, placeholder=True, at=self.now - timedelta(days=6)))

    def test_a_channel_in_another_category_counts(self):
        t = self.observe(self.net, placeholder=True)
        self.assertIsNone(t.not_counted)
        self.assertIsNotNone(self.row(self.net).health_score)

    def test_a_rejected_match_is_no_game(self):
        SportsMatch.query.update({'rejected_at': self.now})
        db.session.commit()
        self.assertIsNone(self.observe(self.a, placeholder=True).not_counted)

    def test_the_game_check_names_its_game_when_the_stream_lists_none(self):
        SportsMatch.query.delete()
        db.session.commit()
        self.assertIsNone(self.observe(self.a, placeholder=True).not_counted)
        self.assert_left_out(self.observe(self.a, placeholder=True, game_check_event_id=self.game))


class ReplayTests(_Case):

    def test_ledger_and_streak_leave_out_a_marked_test(self):
        t = self.observe(self.a, placeholder=True, at=self.now + timedelta(hours=4))
        self.assertIsNone(t.not_counted)
        self.assertEqual(len(observation_ledger(self.a.id, self.cfg)), 1)
        self.assertEqual(recompute_failure_streak(self.a.id), 1)
        # One from before the rule keeps the quality it was blended with.
        t.not_counted, t.not_counted_event_id = TEST_NOT_COUNTED_OUTSIDE_GAME, self.game
        db.session.commit()
        self.assertEqual(observation_ledger(self.a.id, self.cfg), [])
        self.assertEqual(observation_ledger(self.b.id, self.cfg), [])
        self.assertEqual(recompute_failure_streak(self.a.id), 0)


class BackfillTests(_Case):
    EARLY = TEST_STATUS_FAILED

    def _old_failures(self):
        """Failures blended before the rule existed: blended as a network channel's, then
        moved into a PPV category, as the upgrade finds them."""
        for ch in (self.a,):
            db.session.get(Channel, ch.id).category_name = 'Elsewhere'
        db.session.commit()
        early = self.observe(self.a, status=self.EARLY, placeholder=self.EARLY == TEST_STATUS_FAILED)
        late = self.observe(self.a, placeholder=True, at=self.now + timedelta(hours=4))
        db.session.get(Channel, self.a.id).category_name = PPV
        db.session.commit()
        self.assertIsNotNone(self.row(self.a).health_score)
        self.assertIsNotNone(self.row(self.b).health_score)
        return early, late

    def test_marks_what_it_can_and_replays_every_copy_once(self):
        early, late = self._old_failures()
        self.assertEqual(self.row(self.b).health_score_sample_count, 2)
        register_obligation(_BF_OUTSIDE_GAME_TESTS)
        db.session.commit()
        self.assertEqual(event_channels.backfill_outside_game(self.cfg), 1)
        db.session.expire_all()
        self.assertEqual(db.session.get(ChannelTest, early.id).not_counted,
                         TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.assertIsNone(db.session.get(ChannelTest, late.id).not_counted)
        # The early one kept its quality: history, not an observation.
        self.assertIsNotNone(db.session.get(ChannelTest, early.id).quality_score)
        # Both rows of the stream now read one observation, the late failure.
        self.assertEqual(self.row(self.a).health_score_sample_count, 1)
        self.assertEqual(self.row(self.b).health_score_sample_count, 1)
        self.assertEqual(self.row(self.a).consecutive_test_failures, 1)
        self.assertFalse(obligation_pending(_BF_OUTSIDE_GAME_TESTS))
        # Discharged: a second start does nothing.
        self.assertEqual(event_channels.backfill_outside_game(self.cfg), 0)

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
        register_obligation(_BF_OUTSIDE_GAME_TESTS)
        db.session.commit()
        event_channels.backfill_outside_game(self.cfg)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, sid).health_score_sample_count, 1)

    def test_nothing_owed_nothing_done(self):
        early, _late = self._old_failures()
        self.assertEqual(event_channels.backfill_outside_game(self.cfg), 0)
        db.session.expire_all()
        self.assertIsNone(db.session.get(ChannelTest, early.id).not_counted)


class BackfillEarlyPassTests(BackfillTests):
    """The same upgrade over an early pass, which the first form of the rule counted."""
    EARLY = TEST_STATUS_COMPLETED


class MigrationTests(_Case):

    def test_old_marks_take_the_new_name_and_the_question_is_owed(self):
        from app.migrations import _m211_tests_outside_game
        t = self.observe(self.a, placeholder=True)
        ChannelTest.query.filter_by(id=t.id).update({'not_counted': 'before_game'})
        db.session.commit()
        conn = db.engine.raw_connection()
        try:
            _m211_tests_outside_game(conn, conn.cursor())
            _m211_tests_outside_game(conn, conn.cursor())   # re-runs from the top
        finally:
            conn.close()
        db.session.expire_all()
        self.assertEqual(db.session.get(ChannelTest, t.id).not_counted, TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.assertTrue(obligation_pending(_BF_OUTSIDE_GAME_TESTS))


class PageTests(_Case):

    def page(self):
        cid = self.a.id
        db.session.remove()
        return self.t.client.get(f'/channels/{cid}').get_data(as_text=True)

    def test_the_channel_page_says_why(self):
        self.observe(self.a, status=TEST_STATUS_COMPLETED)
        html = self.page()
        self.assertIn("Not counted: outside its game's time", html)
        self.assertIn('before Gulls at Bears, ', html)
        self.assertNotIn('Rolled back by hand', html)
        self.assertIn('No health score yet - 1 health check of this channel ran', html)
        # A pass that does not count is not what makes a channel Healthy.
        self.assertRegex(html, r"Passed outside its game(&#39;|')s time")
        self.assertNotIn('>Healthy<', html)

    def test_a_scored_channel_does_not_say_it_has_none(self):
        self.observe(self.a, status=TEST_STATUS_COMPLETED, at=self.now + timedelta(hours=4))
        self.observe(self.a, placeholder=True)
        html = self.page()
        self.assertIn("Not counted: outside its game's time", html)
        self.assertNotIn('No health score yet', html)


class StartingScoreTests(_Case):

    def test_a_channel_with_no_score_ranks_between_shaky_and_known_good(self):
        from app.channel_groups import effective_score, rank_members
        shaky, good, new = (seed.make_channel(self.a.account, name=n, health_score=v)
                            for n, v in (('Shaky', 60.0), ('Good', 95.0), ('New', None)))
        self.assertEqual([c.name for c in rank_members([shaky, new, good])], ['Good', 'New', 'Shaky'])
        self.assertEqual(effective_score(new), 80)

    def test_the_browser_holds_the_same_number(self):
        from app.channel_groups import UNSCORED_NEUTRAL
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'static/js/create-group-modal.js'), encoding='utf-8') as f:
            self.assertIn(f'const UNSCORED_NEUTRAL = {UNSCORED_NEUTRAL};', f.read())


if __name__ == '__main__':
    unittest.main()
