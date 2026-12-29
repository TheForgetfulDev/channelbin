"""A PPV, event or team channel with no health score of its own ranks by its category's record on
its provider (app/event_channels.py record_of(), dev/docs/DESIGN-sports-data.md 20.4,
dev/changelog/2447).

What this file pins:

  - RecordTests: which checks make the record, its floor, its cap, its 30 days, and that accounts
    of one provider share it while an account with no provider keeps its own.
  - RankTests: effective_score() and the ranking read it, a score of the channel's own wins, the
    manual adjustment still applies, and the search's SQL gives the same rank as Python.
  - WordTests: the channel page, the failing warning, a category's bar and a rule's reason never
    call the number the channel's own score.
  - SurfaceTests: a game's pick by listing and by name and the reason it gives, Make a channel
    collection's order, a recording rule's query and the clone screen's payload carry the rank.

No network, no ffmpeg.
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select  # noqa: E402

from app import db, event_channels  # noqa: E402
from app.channel_groups import (  # noqa: E402
    RANKED_BY_NEUTRAL, RANKED_BY_RECORD, RANKED_BY_SCORE, UNSCORED_NEUTRAL, effective_score,
    rank_members, ranked_by, score_words)
from app.database import (  # noqa: E402
    Channel, ChannelHealthExclusion, Provider, SportsEvent, SportsLeague, SportsMatch, SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED,
    TEST_NOT_COUNTED_OUTSIDE_GAME, TEST_STATUS_CANCELLED, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from tests.support import make_test_app, seed  # noqa: E402

GOOD = 'US| NFL PPV'
DEAD = 'US| NBA PASS PPV'


class _Case(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.ctx = self.t.app.app_context()
        self.ctx.push()
        event_channels.forget_records()
        self.account = seed.make_account(name='harbor-one')
        self.now = datetime.utcnow()

    def tearDown(self):
        self.ctx.pop()
        self.t.cleanup()

    def checks(self, category, passed=0, failed=0, account=None, days_ago=1, **columns):
        """`passed` and `failed` checks of one scored channel of `category`."""
        ch = seed.make_channel(account or self.account, category_name=category, health_score=50.0)
        out = []
        for status, n in ((TEST_STATUS_COMPLETED, passed), (TEST_STATUS_FAILED, failed)):
            for _ in range(n):
                ct = seed.make_channel_test(ch, status=status)
                ct.test_started_at = self.now - timedelta(days=days_ago)
                ct.scope = SCOPE_STREAM
                for k, v in columns.items():
                    setattr(ct, k, v)
                out.append(ct)
        db.session.commit()
        event_channels.forget_records()
        return ch, out

    def new(self, category, account=None, **kw):
        ch = seed.make_channel(account or self.account, category_name=category, **kw)
        db.session.commit()
        return ch

    def record(self, category, account=None):
        event_channels.forget_records()
        return event_channels.record_of((account or self.account).id, category)


class RecordTests(_Case):

    def test_the_share_that_passed(self):
        self.checks(GOOD, passed=6, failed=3)
        rec = self.record(GOOD)
        self.assertEqual((rec.passed, rec.checks, rec.rank), (6, 9, 67))

    def test_seven_checks_are_too_few_and_eight_are_enough(self):
        self.checks(DEAD, failed=7)
        self.assertIsNone(self.record(DEAD))
        self.checks(DEAD, failed=1)
        self.assertEqual(self.record(DEAD).rank, 0)

    def test_never_above_the_cap(self):
        self.checks(GOOD, passed=20)
        self.assertEqual(self.record(GOOD).rank, event_channels.RECORD_CAP)

    def test_only_the_last_thirty_days(self):
        self.checks(DEAD, failed=8, days_ago=31)
        self.assertIsNone(self.record(DEAD))
        self.checks(DEAD, failed=8, days_ago=29)
        self.assertEqual(self.record(DEAD).checks, 8)

    def test_checks_that_do_not_count_are_not_read(self):
        self.checks(GOOD, passed=8)
        self.checks(GOOD, failed=8, not_counted=TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.checks(GOOD, failed=8, scope=SCOPE_ACCOUNT)
        self.checks(GOOD, failed=8, status=TEST_STATUS_CANCELLED)
        ch, rolled_back = self.checks(GOOD, failed=8)
        for ct in rolled_back:
            db.session.add(ChannelHealthExclusion(
                channel_id=ch.id, source_kind='test', source_id=ct.id, action='step_back'))
        db.session.commit()
        rec = self.record(GOOD)
        self.assertEqual((rec.passed, rec.checks), (8, 8))

    def test_a_failure_nobody_could_settle_is_read(self):
        self.checks(DEAD, failed=8, scope=SCOPE_UNCONFIRMED)
        self.assertEqual(self.record(DEAD).rank, 0)

    def test_a_check_rolled_back_under_a_successors_id_is_not_read(self):
        self.checks(GOOD, passed=8)
        _old, checks = self.checks(GOOD, failed=8)
        new = self.new(GOOD)
        for ct in checks:
            db.session.add(ChannelHealthExclusion(
                channel_id=new.id, source_kind='test', source_id=ct.id, action='reset'))
        db.session.commit()
        self.assertEqual(self.record(GOOD).checks, 8)

    def test_an_ordinary_category_has_none(self):
        self.checks('US| FOX NETWORK', failed=20)
        self.assertIsNone(self.record('US| FOX NETWORK'))

    def test_accounts_of_one_provider_share_it_and_others_do_not(self):
        provider = Provider(name='Harbor')
        db.session.add(provider)
        db.session.flush()
        second, other = seed.make_account(name='harbor-two'), seed.make_account(name='pier')
        self.account.provider_id = second.provider_id = provider.id
        db.session.commit()
        self.checks(DEAD, failed=4)
        self.checks(DEAD, failed=4, account=second)
        self.checks(DEAD, passed=8, account=other)
        self.assertEqual(self.record(DEAD).checks, 8)
        self.assertEqual(self.record(DEAD, second), self.record(DEAD))
        self.assertEqual(self.record(DEAD, other).rank, event_channels.RECORD_CAP)

    def test_a_read_is_kept_and_then_read_again(self):
        self.checks(DEAD, failed=8)
        self.assertEqual(self.record(DEAD).checks, 8)
        ch = seed.make_channel(self.account, category_name=DEAD, health_score=50.0)
        seed.make_channel_test(ch, status=TEST_STATUS_FAILED).test_started_at = self.now
        db.session.commit()
        self.assertEqual(event_channels.record_of(self.account.id, DEAD).checks, 8)
        read_at, records = event_channels._records_kept[db.engine]
        event_channels._records_kept[db.engine] = (read_at - event_channels.RECORD_KEEP_SECONDS, records)
        self.assertEqual(event_channels.record_of(self.account.id, DEAD).checks, 9)


class RankTests(_Case):

    def setUp(self):
        super().setUp()
        self.checks(GOOD, passed=9)
        self.checks(DEAD, failed=9)

    def test_the_order_across_categories(self):
        dead, plain, good = self.new(DEAD), self.new('US| FOX NETWORK'), self.new(GOOD)
        known, shaky = self.new(GOOD, health_score=95.0), self.new(DEAD, health_score=40.0)
        self.assertEqual([c.id for c in rank_members([dead, shaky, plain, good, known])],
                         [known.id, good.id, plain.id, shaky.id, dead.id])
        self.assertEqual([ranked_by(c) for c in (known, good, plain)],
                         [RANKED_BY_SCORE, RANKED_BY_RECORD, RANKED_BY_NEUTRAL])
        self.assertEqual(effective_score(plain), UNSCORED_NEUTRAL)

    def test_the_manual_adjustment_applies(self):
        self.assertEqual(effective_score(self.new(GOOD, manual_health_adjustment=-15)), 75)
        self.assertEqual(effective_score(self.new(DEAD, manual_health_adjustment=-15)), 0)

    def test_the_search_ranks_as_python_does(self):
        from app.channel_search import _unscored_rank
        self.checks('US| ESPN+ "PPV" ⱽᴵᴾ', passed=3, failed=6)
        rows = [self.new(c) for c in (GOOD, DEAD, 'US| ESPN+ "PPV" ⱽᴵᴾ', 'US| NHL PPV', 'US| FOX NETWORK', None)]
        in_sql = dict(db.session.execute(select(Channel.id, _unscored_rank()).where(
            Channel.id.in_([c.id for c in rows]))).all())
        self.assertEqual(in_sql, {c.id: effective_score(c) for c in rows})
        self.assertEqual(sorted(in_sql.values()), [0, 33, 80, 80, 80, 90])

    def test_the_search_keeps_the_member_the_recorder_would_pick(self):
        from app.channel_search import _group_collapse_losers
        plain, good = self.new('US| FOX NETWORK'), self.new(GOOD)
        seed.make_group(name='Gulls', members=[plain, good])
        lost, kept = (seed.make_epg_entry(c, title='Gulls @ Bears', offset_minutes=120) for c in (plain, good))
        kept.start_time, kept.stop_time = lost.start_time, lost.stop_time
        db.session.commit()
        self.assertEqual([i for (i,) in db.session.execute(_group_collapse_losers())], [lost.id])


class WordTests(_Case):

    def setUp(self):
        super().setUp()
        self.checks(GOOD, passed=8, failed=1)
        self.checks(DEAD, failed=9)

    def page(self, channel):
        r = self.t.app.test_client().get(f'/channels/{channel.id}')
        self.assertEqual(r.status_code, 200)
        return ' '.join(r.get_data(as_text=True).split())

    def test_the_channel_page_says_what_it_ranks_by(self):
        html = self.page(self.new(GOOD))
        self.assertIn('8 of the last 9 health checks that counted for this category on this provider passed, '
                      'so it ranks as 89 until it has a score of its own.', html)
        self.assertNotIn('counted for this category', self.page(self.new(GOOD, health_score=95.0)))
        self.assertNotIn('counted for this category', self.page(self.new('US| NHL PPV')))

    def test_the_failing_warning_names_the_category_and_no_score(self):
        from app.config import load_config
        from app.health_score import channel_failing_reason
        cfg = load_config()
        why = channel_failing_reason(None, self.new(DEAD), cfg)
        self.assertIn('it has no health score of its own yet, and 0 of the last 9 health checks', why)
        self.assertIn(DEAD, why)
        self.assertNotIn('effective health score', why)
        self.assertIsNone(channel_failing_reason(None, self.new(GOOD), cfg))
        self.assertIn('effective health score 40', channel_failing_reason(
            None, self.new(DEAD, health_score=40.0), cfg))

    def test_a_categorys_bar_says_it_is_not_a_score(self):
        from app import dynamic_categories as dc
        ch = self.new(DEAD)
        last = {ch.id: SimpleNamespace(status=TEST_STATUS_COMPLETED)}
        bar = dc.Bar(min_score=60)
        original, dc.judging_inputs = dc.judging_inputs, lambda ids, b: (last, {})
        try:
            verdict = dc.verdicts(bar, {ch.id: None})[ch.id]
        finally:
            dc.judging_inputs = original
        self.assertEqual(verdict.reason, 'No health score yet, so it counts as 0, the bar is 60')

    def test_a_message_never_calls_the_rank_a_score(self):
        self.assertEqual(score_words(self.new(DEAD)), 'no health score yet, ranks as 0')
        self.assertEqual(score_words(self.new(DEAD, health_score=40.0)), 'score 40')


class SurfaceTests(_Case):

    def setUp(self):
        super().setUp()
        self.checks(GOOD, passed=9)
        self.checks(DEAD, failed=9)

    def game(self, *channels, kind='guide'):
        league = SportsLeague(tsdb_id=9001, name='Pretend League', sport='Ice Hockey',
                              match_terms=json.dumps(['Pretend']))
        db.session.add(league)
        db.session.flush()
        start = self.now.replace(microsecond=0) + timedelta(hours=3)
        event = SportsEvent(tsdb_id=7001, league_id=league.id, name='Gulls @ Bears', home_team_id=1,
                            away_team_id=2, home_name='Bears', away_name='Gulls', start_at=start,
                            guide_start=start, local_date=start.date())
        db.session.add(event)
        db.session.flush()
        for ch in channels:
            if kind == 'guide':
                seed.make_guide_match(event, ch, start=start)
            else:
                db.session.add(SportsMatch(
                    event_id=event.id, provider_channel_id=ch.provider_channel_id, kind='channel_name',
                    title_key='', episode_key='', program_title=ch.name, strength='strong', airing='first',
                    reason='test'))
        db.session.commit()
        return event

    def test_a_game_is_taken_from_the_category_that_works_and_says_why(self):
        from app.auto_rules import game_sources
        self.t.sandbox_config({'sports_data': {'use_event_channels': True}})
        dead, good = self.new(DEAD), self.new(GOOD)
        for kind in ('guide', 'channel_name'):
            with self.subTest(kind):
                SportsMatch.query.delete()
                SportsEvent.query.delete()
                SportsLeague.query.delete()
                why = game_sources(self.game(dead, good, kind=kind).id).why
                self.assertEqual(why.score, 90)
                self.assertIn('It has no health score of its own yet, so that number comes from how health '
                              'checks of its category went on this provider.', why.text)

    def test_a_collection_of_a_games_channels_is_in_rank_order(self):
        self.t.sandbox_config({'sports_data': {'use_event_channels': True}})
        dead, low, good = self.new(DEAD), self.new('US| CBS', health_score=40.0), self.new(GOOD)
        event = self.game(dead, low, good)
        got = self.t.app.test_client().get(f'/api/sports/events/{event.id}/collection').get_json()['channels']
        self.assertEqual([(c['channel_id'], c['health']) for c in got],
                         [(good.id, None), (low.id, 40), (dead.id, None)])

    def test_a_rules_showings_carry_the_rank(self):
        from app.auto_rules import _showings
        good, dead = self.new(GOOD), self.new(DEAD)
        entries = [SimpleNamespace(id=n, channel_id=c.id, title='Gulls @ Bears', sub_title='', start=self.now,
                                   stop=self.now) for n, c in enumerate((good, dead), 1)]
        self.assertEqual([(s.score, s.ranked_by) for s in _showings(entries, {})],
                         [(90, RANKED_BY_RECORD), (0, RANKED_BY_RECORD)])

    def test_the_clone_screen_gets_the_rank_beside_the_score(self):
        group = seed.make_group(name='Gulls', members=[self.new(GOOD), self.new(DEAD, health_score=40.0)])
        db.session.commit()
        r = self.t.app.test_client().get(f'/api/channel-groups/{group.id}/clone-info')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:300])
        self.assertEqual(sorted((c['rank_score'], c['score']) for c in r.get_json()['channels']),
                         [(40, 40), (90, None)])


if __name__ == '__main__':
    unittest.main()
