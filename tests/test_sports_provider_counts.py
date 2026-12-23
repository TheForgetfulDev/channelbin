"""Matches by provider: where a page's games were found, by provider and by guide source
(app/sports_match.py::provider_counts(), sports_view.providers_card(), dev/changelog/1991).

Made-up providers, accounts and leagues; a throwaway temp SQLite database.
  python3 -m unittest tests.test_sports_provider_counts
"""
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.seed import stream_of as _pc_of
from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_epg_entry  # noqa: E402
from tests.support.seed import one_stream  # noqa: E402

from app import db, sports_match, sports_view  # noqa: E402
from app.database import (  # noqa: E402
    SPORTS_AIRING_FIRST, SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_KIND_GUIDE, SPORTS_MATCH_STRONG, EpgSource,
    Provider, SportsEvent, SportsFollow, SportsLeague, SportsMatch,
)


class _Case(unittest.TestCase):
    """Strong is a provider of two accounts whose two rows of one stream are one channel; Dream and
    Empty are accounts on no provider, and Empty found nothing."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        strong = Provider(name='Strong')
        db.session.add(strong)
        db.session.flush()
        a1 = make_account(name='strong-one', provider_id=strong.id)
        a2 = make_account(name='strong-two', provider_id=strong.id)
        dream = make_account(name='Dream')
        make_account(name='Empty')
        self.shared = EpgSource(kind='url', name='Shared guide', url='http://example.test/shared.xml',
                                owner_provider_id=strong.id)
        self.own = EpgSource(kind='provider', name='A1 provider guide', owner_account_id=a1.id)
        db.session.add_all([self.shared, self.own])
        db.session.flush()
        self.league = SportsLeague(tsdb_id=9001, name='Pretend League', sport='American Football',
                                   current_season='2099', match_terms=json.dumps(['PFL']))
        db.session.add(self.league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        now = datetime.utcnow().replace(second=0, microsecond=0)
        self.events = []
        for i in range(3):
            start = now + timedelta(days=1, hours=i)
            e = SportsEvent(tsdb_id=7000 + i, league_id=self.league.id, name=f'Gulls vs Bears {i}',
                            home_team_id=101, away_team_id=102, home_name='Bears', away_name='Gulls',
                            start_at=start, local_date=start.date())
            db.session.add(e)
            self.events.append(e)
        db.session.flush()
        e1, e2, e3 = self.events
        a1c1 = make_channel(a1, name='PFL 1')
        a2c1 = make_channel(a2, name='PFL 1')
        one_stream(a1c1, a2c1)
        a1c2 = make_channel(a1, name='PFL: Gulls vs Bears 0')
        b1 = make_channel(dream, name='Dream PFL')
        hidden = make_channel(dream, name='Dream PFL hidden', hidden=True)
        b2 = make_channel(dream, name='Dream PFL two')
        db.session.flush()
        # One match for the stream both of Strong's accounts carry.
        self.match(e1, a1c1, self.shared)
        self.match(e2, a1c2, self.own)
        self.match(e1, a1c2, None, kind=SPORTS_MATCH_KIND_CHANNEL_NAME)
        self.match(e3, b1, self.shared)
        # Left out: a hidden channel's, one marked wrong and one gone from the guide.
        self.match(e2, hidden, self.shared)
        self.match(e3, b2, self.shared, rejected_at=now)
        self.match(e2, b1, self.shared, offset=timedelta(hours=8), gone_since=now)
        # A guide match whose listing has left the guide since the last run.
        self.match(e1, b1, None, offset=timedelta(hours=12))
        # One on a listing stored with no source, as before guide sources existed.
        self.match(e2, b2, None, offset=timedelta(hours=2), no_source=True)
        db.session.commit()

    def match(self, event, channel, source, kind=SPORTS_MATCH_KIND_GUIDE, offset=timedelta(0), no_source=False, **kw):
        start = event.start_at + offset
        if kind == SPORTS_MATCH_KIND_GUIDE:
            if source is not None or no_source:
                entry = make_epg_entry(channel, title='PFL Football', start_time=start, duration_minutes=180,
                                       source_id=source.id if source is not None else 0)
                if no_source:
                    entry.source_id = None
            kw.update(program_start_time=start, program_stop_time=start + timedelta(minutes=180),
                      program_title='PFL Football', title_key='pfl football')
        db.session.add(SportsMatch(event_id=event.id, provider_channel_id=_pc_of(channel), kind=kind, strength=SPORTS_MATCH_STRONG,
                                   airing=SPORTS_AIRING_FIRST, reason='Matched.', **kw))


class ProviderCountsTests(_Case):
    def test_each_provider_by_source_counting_streams(self):
        got = sports_match.provider_counts([e.id for e in self.events])
        self.assertEqual([(p['name'], p['accounts'], p['events'], p['channels']) for p in got],
                         [('Dream', ['Dream'], 3, 2), ('Empty', ['Empty'], 0, 0),
                          ('Strong', ['strong-one', 'strong-two'], 2, 2)])
        lines = {p['name']: [(ln['key'], ln['name'], ln['events'], ln['channels']) for ln in p['lines']] for p in got}
        self.assertEqual(lines['Strong'], [(self.own.id, 'A1 provider guide', 1, 1),
                                           (self.shared.id, 'Shared guide', 1, 1),
                                           (sports_match.LINE_NAMES, '', 1, 1)])
        self.assertEqual(lines['Dream'], [(self.shared.id, 'Shared guide', 1, 1),
                                          (sports_match.LINE_NO_SOURCE, '', 1, 1),
                                          (sports_match.LINE_UNLISTED, '', 1, 1)])
        self.assertEqual(lines['Empty'], [])

    def test_a_match_on_a_listing_split_in_two_is_counted_under_its_source(self):
        """A joined match ends with the second piece, later than the listing at its start
        (dev/changelog/2225): it is still a listing in the guide, not an unlisted one."""
        m = SportsMatch.query.filter_by(event_id=self.events[2].id, rejected_at=None).one()
        m.program_stop_time += timedelta(minutes=60)
        db.session.commit()
        got = {p['name']: [(ln['key'], ln['events']) for ln in p['lines']]
               for p in sports_match.provider_counts([self.events[2].id])}
        self.assertEqual(got['Dream'], [(self.shared.id, 1)])

    def test_only_the_games_asked_about(self):
        got = {p['name']: p['events'] for p in sports_match.provider_counts([self.events[2].id])}
        self.assertEqual(got, {'Dream': 1, 'Empty': 0, 'Strong': 0})
        self.assertEqual({p['name']: p['events'] for p in sports_match.provider_counts([])},
                         {'Dream': 0, 'Empty': 0, 'Strong': 0})

    def test_the_query_count_does_not_grow_with_the_matches(self):
        from tests.support.iocount import IOCounter, all_engines
        ids = [e.id for e in self.events]
        with IOCounter(all_engines()) as before:
            sports_match.provider_counts(ids)
        dream = make_account(name='Dream two')
        for i in range(20):
            ch = make_channel(dream, name=f'Extra {i}')
            self.match(self.events[i % 3], ch, self.shared)
        db.session.commit()
        with IOCounter(all_engines()) as after:
            sports_match.provider_counts(ids)
        self.assertGreater(before.queries, 0)
        self.assertEqual(after.queries, before.queries)


class SourcePlanTests(_Case):
    def test_a_listing_is_found_by_channel_and_stop_never_by_its_slot(self):
        """ix_epg_entries_start_stop holds every channel's listing of a slot, and the planner took it
        with no statistics: 12.7 s against 4 ms on 480,000 listings (dev/changelog/1991)."""
        from sqlalchemy import event as sa_event
        from tests.support.iocount import all_engines
        seen = []

        def grab(conn, cursor, statement, params, context, executemany):
            if 'epg_entries' in statement:
                seen.append((statement, params))
        engines = all_engines()
        for engine in engines:
            sa_event.listen(engine, 'before_cursor_execute', grab)
        try:
            sports_match.provider_counts([e.id for e in self.events])
        finally:
            for engine in engines:
                sa_event.remove(engine, 'before_cursor_execute', grab)
        self.assertEqual(len(seen), 1)
        raw = db.engine.raw_connection()
        try:
            plan = ' | '.join(str(r[-1]) for r in raw.cursor().execute('EXPLAIN QUERY PLAN ' + seen[0][0], seen[0][1]))
        finally:
            raw.close()
        # A range inside the match's own times: a match on a listing a guide split in two ends with
        # the second piece (dev/changelog/2225).
        self.assertIn('ix_epg_entries_provider_channel_stop (provider_channel_id=? AND stop_time>? AND stop_time<?)', plan)
        self.assertNotIn('start_stop', plan)


class CardTests(_Case):
    def card(self, url):
        r = self.t.client.get(url)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        at = html.index('id="sp-providers"')
        return html[at:html.index('</section>', at)]

    def bands(self, card):
        return re.findall(r'<span class="band-name">([^<]+)</span>(?:<span class="band-note[^"]*"[^>]*>([^<]*)</span>)?'
                          r'<span class="band-n">([^<]+)</span>', card)

    def test_the_league_page_card(self):
        card = self.card(f'/sports/{self.league.id}')
        self.assertIn('Matches by provider', card)
        self.assertEqual(self.bands(card), [('Dream', '', '3 of 3'), ('Empty', '', '0 of 3'),
                                            ('Strong', 'strong-one and strong-two', '2 of 3')])
        self.assertEqual(re.findall(r'<div class="row-name">([^<]+)</div><div class="row-sub">([^<]+)</div>', card),
                         [('Shared guide', '1 game on 1 channel'), ('Listings with no guide source', '1 game on 1 channel'),
                          ('Listings no longer in the guide', '1 game on 1 channel'),
                          ('A1 provider guide', '1 game on 1 channel'), ('Shared guide', '1 game on 1 channel'),
                          ('Channel names', '1 game on 1 channel')])
        self.assertIn('Nothing found: no listing or channel name on this account names one of these games.', card)

    def test_the_sports_page_card(self):
        card = self.card('/sports')
        self.assertEqual(self.bands(card), [('Dream', '', '3 of 3'), ('Empty', '', '0 of 3'),
                                            ('Strong', 'strong-one and strong-two', '2 of 3')])
        self.assertIn('1 event on 1 channel', card)

    def test_a_provider_of_many_accounts_names_them_in_a_tip(self):
        strong = Provider.query.filter_by(name='Strong').one()
        make_account(name='strong-three', provider_id=strong.id)
        db.session.commit()
        card = self.card(f'/sports/{self.league.id}')
        self.assertIn('<span class="band-note tip-plain" data-tip="strong-one, strong-three and strong-two">3 accounts</span>',
                      card)

    def test_customize_names_the_card(self):
        self.assertEqual(sports_view.ALL_LAYOUT_NAMES['providers'], 'Matches by provider')
        self.assertEqual(sports_view.LAYOUT_COLS['providers'], 'side')


if __name__ == '__main__':
    unittest.main()
