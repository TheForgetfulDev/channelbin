"""A channel no account has a row for, on screen (dev/changelog/2048,
DESIGN-provider-lineups.md 4.2, 8).

A provider's lineup can name a stream none of the accounts' syncs lists. Its provider channel
exists and is named, and has no `channels` row.

  - SearchRowTests: it is a row of the Channels search when its provider, or the search,
    shows channels no subscription lists; counted, paged and found like any other.
  - GuideTests: it has a guide, keyed by its lineup's guide id in the lineup's own source.
  - PageTests: its own page, addressed by provider channel.
  - PointerNameTests: what a group, a recording or a rule pick pointing at one calls it.
  - RowFixTests: the "also listed as" note and the hidden mark of an ordinary row.

Runs against a throwaway app - never the live dvr.db. No network.
  python3 -m unittest tests.test_rowless_channels
"""
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app import epg_sources as es  # noqa: E402
from app.accounts import import_source  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app.channel_search import (  # noqa: E402
    DimensionFilter, SearchContext, SearchState, compute_facets, search, search_counts)
from app.channel_search_rows import UNCARRIED_ROW, build_rows  # noqa: E402
from app.database import (  # noqa: E402
    ChannelGroup, ChannelGroupMember, EPGEntry, ProviderChannel, ProviderLineup, Recording,
    REC_STATUS_SCHEDULED)
from tests.support import seed  # noqa: E402
from tests.test_lineup_readers import (  # noqa: E402 - the lineup tests' own rig
    SHOW_ALL, _Case, lu_entries)
from tests.support.iocount import IOCounter  # noqa: E402
from tests.support.seed import make_epg_source  # noqa: E402
from tests.test_epg_sources import BANNER, CFG, REAL, _schedule, _xmltv  # noqa: E402
from tests.support.lineups import line  # noqa: E402

SHOWN = SHOW_ALL | {'showuncarried'}


class _Rowless(_Case):
    """Curated lists stream 10 (alpha has it) and streams 90 and 91, which nobody lists."""

    def setUp(self):
        super().setUp()
        self.live = self.channel(self.alpha, 10, 'Alpha Ten')
        self.fold()
        self.curated = self.lineup([
            line(10, 'Sports One', 'Sports'),
            line(90, 'Kids Central', 'Kids'),
            line(91, 'Movie Vault', 'Movies'),
            line(91, 'Film Vault', 'Classics'),
        ])

    def rowless(self, name):
        return ProviderChannel.query.filter_by(name=name, lead_channel_id=None).one()

    def rows(self, **kw):
        kw.setdefault('standing', SHOWN)
        state = SearchState(**kw)
        ctx = SearchContext.build()
        return build_rows(search(state, ctx), state, ctx)


class SearchRowTests(_Rowless):

    def test_left_out_by_default_and_counted_with_the_other_not_carried_channels(self):
        state = SearchState(standing=SHOW_ALL)
        result = search(state, SearchContext.build())
        self.assertEqual([r.name for r in result.rows], ['Alpha Ten'])
        self.assertEqual(result.standing_hidden.get('showuncarried'), 2)
        self.assertEqual(result.total, 1)

    def test_listed_under_the_lineup_s_name_when_the_search_shows_them(self):
        rows = self.rows()
        self.assertEqual(sorted(r['name'] for r in rows),
                         ['Kids Central', 'Movie Vault', 'Sports One'])
        kids = next(r for r in rows if r['name'] == 'Kids Central')
        self.assertEqual(kids['kind'], UNCARRIED_ROW)
        self.assertEqual(kids['id'], self.rowless('Kids Central').id)
        self.assertEqual(kids['stream']['categories'], ['Kids'])
        self.assertIs(kids['stream']['carried'], False)
        self.assertEqual(kids['stream']['carriers'], [])
        self.assertIn('account', kids['no_value'])

    def test_the_provider_s_switch_lists_them_for_every_search(self):
        pl.set_switch(self.owner, pl.SWITCH_SHOW_UNCARRIED, True)
        db.session.commit()
        rows = self.rows(standing=SHOW_ALL)
        self.assertEqual(len([r for r in rows if r['kind'] == UNCARRIED_ROW]), 2)

    def test_the_count_line_and_the_counts_endpoint_agree_with_the_rows(self):
        state = SearchState(standing=SHOWN)
        ctx = SearchContext.build()
        result = search(state, ctx)
        self.assertEqual(result.total, 3)
        self.assertEqual(result.channel_total, 3)
        hidden, total, pages, groups, _matched = search_counts(state, ctx)
        self.assertEqual((total, pages, groups), (3, 1, 0))
        self.assertFalse(hidden.get('showuncarried'))

    def test_typed_text_finds_one_by_any_listing_s_name_or_category(self):
        self.assertEqual([r['name'] for r in self.rows(q='kids')], ['Kids Central'])
        film = self.rows(q='film')
        self.assertEqual([r['name'] for r in film], ['Movie Vault'])
        self.assertEqual(film[0]['stream']['matched_as']['name'], 'Film Vault')
        self.assertIsNone(self.rows(q='vault')[0]['stream']['matched_as'])
        self.assertEqual([r['name'] for r in self.rows(q='vault -film')], [])
        self.assertEqual([r['name'] for r in self.rows(q='classics', fields=('cat',))],
                         ['Movie Vault'])

    def test_text_searched_in_a_field_only_a_row_has_finds_none(self):
        self.assertEqual(self.rows(q='kids', fields=('sid',)), [])

    def test_the_category_filter_and_its_facet_count_them(self):
        only = self.rows(filters=(DimensionFilter('cat', ('Movies',)),))
        self.assertEqual([r['name'] for r in only], ['Movie Vault'])
        without = self.rows(filters=(DimensionFilter('cat', (), ('Movies',)),))
        self.assertEqual(sorted(r['name'] for r in without), ['Kids Central', 'Sports One'])
        state = SearchState(standing=SHOWN, filters=(DimensionFilter('cat', ('Movies',)),))
        cats = compute_facets(state, SearchContext.build())['cat']
        self.assertEqual((cats.get('Kids'), cats.get('Movies'), cats.get('Classics'),
                          cats.get('Sports')), (1, 1, 1, 1))

    def test_a_filter_that_reads_an_account_s_row_lists_none(self):
        rows = self.rows(filters=(DimensionFilter('acct', (str(self.alpha.id),)),))
        self.assertEqual([r['name'] for r in rows], ['Sports One'])

    def test_a_search_that_hides_never_tested_channels_lists_none_and_counts_them(self):
        state = SearchState(standing=SHOWN - {'showuntested'})
        ctx = SearchContext.build()
        result = search(state, ctx)
        self.assertFalse([r for r in build_rows(result, state, ctx) if r['kind'] == UNCARRIED_ROW])
        self.assertEqual(result.standing_hidden.get('showuntested'), 3,
                         'the two with no row and the one never-tested row')
        self.assertFalse(result.standing_hidden.get('showuncarried'))

    def test_each_one_left_out_is_counted_under_the_first_option_that_takes_it_out(self):
        kids = self.rowless('Kids Central')
        start = self.now + timedelta(hours=1)
        db.session.add(EPGEntry(provider_channel_id=kids.id, title='Morning Cartoons',
                                start_time=start, stop_time=start + timedelta(hours=1)))
        db.session.commit()
        # Hidden by the provider's switch and by "no EPG data": counted once, under the first.
        result = search(SearchState(standing=frozenset({'showuntested', 'showmembers'})),
                        SearchContext.build())
        self.assertEqual(result.standing_hidden.get('showuncarried'), 2)
        # The switch looked past: the one with nothing to air is left out for that.
        state = SearchState(standing=frozenset({'showuncarried', 'showuntested', 'showmembers'}))
        ctx = SearchContext.build()
        result = search(state, ctx)
        listed = [r['name'] for r in build_rows(result, state, ctx) if r['kind'] == UNCARRIED_ROW]
        self.assertEqual(listed, ['Kids Central'])
        self.assertEqual(result.standing_hidden.get('shownoepg'), 2,
                         'Movie Vault, and the carried row that has no listing either')
        hidden, total, _pages, _groups, _matched = search_counts(state, ctx)
        self.assertEqual((hidden, total), (result.standing_hidden, result.total))

    def test_under_a_sort_only_a_row_answers_they_follow_the_groups_and_lead_the_rows(self):
        seed.make_group(name='Zebra group', members=[self.row(self.live)])
        db.session.commit()
        for desc in (False, True):
            rows = self.rows(sort='account', sort_desc=desc)
            self.assertEqual([(r['kind'], r['name']) for r in rows],
                             [('group', 'Zebra group'), (UNCARRIED_ROW, 'Kids Central'),
                              (UNCARRIED_ROW, 'Movie Vault'), ('channel', 'Sports One')])

    def test_under_the_category_sort_they_go_by_their_lineup_s_category(self):
        """Its listings give it a category, so it sorts among the rows by it, the groups
        still first (dev/changelog/2230)."""
        seed.make_group(name='Zebra group', members=[self.row(self.live)])
        self.channel(self.solo, 300, 'Solo Lane', category='Lanes')
        self.fold()
        # Kids, Lanes, Movies, Sports.
        ordered = [(UNCARRIED_ROW, 'Kids Central'), ('channel', 'Solo Lane'),
                   (UNCARRIED_ROW, 'Movie Vault'), ('channel', 'Sports One')]
        for desc in (False, True):
            rows = self.rows(sort='category', sort_desc=desc)
            self.assertEqual([(r['kind'], r['name']) for r in rows],
                             [('group', 'Zebra group')] + (ordered[::-1] if desc else ordered),
                             desc)
            paged = []
            for page in (1, 2, 3):
                paged += [(r['kind'], r['name']) for r in self.rows(
                    sort='category', sort_desc=desc, page=page, page_size=2)]
            self.assertEqual(paged, [(r['kind'], r['name']) for r in rows], desc)

    def test_one_listed_only_on_hidden_lines_is_a_row_when_the_search_shows_hidden(self):
        """Hidden lines name nothing, so it is counted as hidden until the search shows
        hidden channels, and then drawn under its first hidden line (dev/changelog/2230)."""
        for entry in lu_entries(self.curated)[2:]:
            pl.set_entry_hidden_override(entry, True)
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        state = SearchState(standing=SHOWN)
        ctx = SearchContext.build()
        result = search(state, ctx)
        self.assertEqual(sorted(r['name'] for r in build_rows(result, state, ctx)),
                         ['Kids Central', 'Sports One'])
        self.assertEqual(result.standing_hidden.get('showhidden'), 1)
        hidden, total, _pages, _groups, _matched = search_counts(state, ctx)
        self.assertEqual((hidden, total), (result.standing_hidden, result.total))

        rows = {r['name']: r for r in self.rows(standing=SHOWN | {'showhidden'})}
        self.assertEqual(sorted(rows), ['Kids Central', 'Movie Vault', 'Sports One'])
        vault = rows['Movie Vault']
        self.assertEqual(vault['kind'], UNCARRIED_ROW)
        self.assertIs(vault['hidden_in_lineups'], True)
        self.assertIs(rows['Kids Central']['hidden_in_lineups'], False)
        self.assertEqual([a['name'] for a in vault['stream']['also']], ['Film Vault'])
        self.assertEqual(vault['logo_url'], '')

        found = self.rows(standing=SHOWN | {'showhidden'}, q='film vault')
        self.assertEqual([r['name'] for r in found], ['Movie Vault'])
        self.assertEqual(self.rows(q='film vault'), [])
        in_cat = self.rows(standing=SHOWN | {'showhidden'},
                           filters=(DimensionFilter('cat', ('Classics',), ()),))
        self.assertEqual([r['name'] for r in in_cat], ['Movie Vault'])

        # It sorts under the category it is drawn with, in both directions.
        for desc in (False, True):
            got = self.rows(standing=SHOWN | {'showhidden'}, sort='category', sort_desc=desc)
            drawn = [(r['category'], r['name']) for r in got]
            self.assertEqual(drawn, sorted(drawn, reverse=desc), desc)

    def test_one_request_reads_them_once(self):
        from app.channel_search import uncarried_channels
        ctx = SearchContext.build()
        state = SearchState(standing=SHOWN)
        first = uncarried_channels(state, ctx)
        with IOCounter() as counted:
            self.assertIs(uncarried_channels(state, ctx), first)
        self.assertEqual(counted.queries, 0)

    def test_a_typed_search_reads_the_lineups_once_for_each_word(self):
        """dev/docs/BUGS.md 2026-12-16 @ 08:22:45 PM: every statement of a typed Channels
        search carried its own LIKE over every lineup listing, once per word, about 12 times
        for a two-word search, which made `breaking bad` three times slower once an account
        became a lineup. The match is read once per word per request now."""
        from sqlalchemy import event
        from tests.support.iocount import all_engines
        likes = []

        def grab(conn, cursor, statement, params, context, executemany):
            likes.extend([statement] * statement.count('lower(provider_lineup_entries.name) LIKE'))
        for engine in all_engines():
            event.listen(engine, 'before_cursor_execute', grab)
            self.addCleanup(event.remove, engine, 'before_cursor_execute', grab)
        client = self.t.app.test_client()
        for path in ('/api/channels/search?q=sports+kids&facets=&standing=showuncarried',
                     '/api/channels/search/counts?q=sports+kids&standing=showuncarried',
                     '/api/channels/search?q=vault+-film&standing=showuncarried'):
            likes.clear()
            self.assertEqual(client.get(path).status_code, 200)
            self.assertEqual(len(likes), 2, f'{path}: read {len(likes)} times')

    def test_a_match_too_wide_for_a_list_finds_the_same_channels(self):
        """dev/docs/BUGS.md 2026-12-16 @ 08:22:45 PM: past LINEUP_MATCH_IDS_MAX the match
        stays a subquery, and either way the search finds the same rows and counts them
        the same."""
        from app import channel_search

        def answers():
            out = []
            for kw in ({'q': 'sports'}, {'q': 'vault'}, {'q': 'vault -film'},
                       {'q': 'kids sports'}, {'q': 'kids sports', 'match_all': False},
                       {'q': 'classics', 'fields': ('cat',)}, {'q': 'alpha'}, {'q': 'zzz'}):
                state = SearchState(standing=SHOWN, **kw)
                ctx = SearchContext.build()
                rows = sorted(r['name'] for r in build_rows(search(state, ctx), state, ctx))
                out.append((kw, rows, search_counts(state, SearchContext.build())[1]))
            return out
        as_lists = answers()
        self.assertIn(({'q': 'kids sports', 'match_all': False},
                       ['Kids Central', 'Sports One'], 2), as_lists)
        with mock.patch.object(channel_search, 'LINEUP_MATCH_IDS_MAX', 0):
            self.assertEqual(answers(), as_lists)

    def test_pages_hold_every_row_once_in_either_direction(self):
        for n in range(12):
            self.channel(self.solo, 200 + n, f'Lane {n:02d}')
        self.fold()
        # 'Sports One' is sorted by the name it is shown under, never its account's own
        # name for it, 'Alpha Ten' (dev/changelog/2228).
        names = (['Kids Central'] + [f'Lane {n:02d}' for n in range(12)]
                 + ['Movie Vault', 'Sports One'])
        for sort in ('name', 'health', 'category'):
            for desc in (False, True):
                seen = []
                for page in (1, 2, 3, 4):
                    seen += [r['name'] for r in self.rows(page=page, page_size=4, sort=sort,
                                                          sort_desc=desc)]
                self.assertEqual(sorted(seen), sorted(names), (sort, desc))
        by_name = []
        for page in (1, 2, 3, 4):
            by_name += [r['name'] for r in self.rows(page=page, page_size=4)]
        self.assertEqual(by_name, names)

    def test_a_channel_a_sync_lists_again_is_an_ordinary_row(self):
        self.channel(self.bravo, 90, 'Bravo Ninety')
        self.fold()
        rows = {r['name']: r for r in self.rows()}
        self.assertEqual(rows['Kids Central']['kind'], 'channel')

    def test_no_query_is_added_while_no_lineup_exists(self):
        pl.delete_lineup(self.curated)
        db.session.commit()
        from app.channel_search import uncarried_channels
        ctx = SearchContext.build()
        with IOCounter() as counted:
            self.assertEqual(uncarried_channels(SearchState(standing=SHOWN), ctx), ([], {}))
        self.assertEqual(counted.queries, 0)


class GuideTests(_Rowless):
    """Its guide: the lineup's guide id, in the lineup's own source."""

    def setUp(self):
        super().setUp()
        self.source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        self.source.owner_account_id, self.source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        pl.edit(db.session.get(ProviderLineup, self.curated.id), epg_source_id=self.source.id)
        db.session.commit()
        pl.store_lines(db.session.get(ProviderLineup, self.curated.id), [
            line(10, 'Sports One', 'Sports', guide_id='sports.one'),
            line(90, 'Kids Central', 'Kids', guide_id='kids.central'),
            line(91, 'Movie Vault', 'Movies'),
        ])
        db.session.commit()
        db.session.expire_all()

    def titles(self, pc_id):
        return sorted(t for (t,) in db.session.query(EPGEntry.title).filter_by(
            provider_channel_id=pc_id))

    def test_its_unit_reads_its_provider_s_order_and_the_lineup_s_id(self):
        kids = self.rowless('Kids Central')
        unit = es.load_unit(kids.id)
        self.assertFalse(unit.hidden)
        self.assertEqual(unit.name, 'Kids Central')
        self.assertEqual(unit.carriers, ())
        self.assertEqual(unit.account_ids, [self.alpha.id, self.bravo.id])
        subs = es.subscriptions_for(unit.account_ids)
        self.assertEqual(es.unit_order(unit, subs), [self.source.id])
        self.assertEqual(es.unit_candidates(unit, self.source.id, subs), [('kids.central', None)])

    def test_an_import_gives_it_the_listings_its_lineup_s_id_names(self):
        kids = self.rowless('Kids Central')
        import_source(self.source, _xmltv(_schedule('kids.central', REAL)
                                          + _schedule('sports.one', BANNER)),
                      epg_days=3, cfg=CFG)
        db.session.expire_all()
        self.assertEqual(len(self.titles(kids.id)), len(REAL))
        self.assertEqual(db.session.get(ProviderChannel, kids.id).epg_source_id, self.source.id)

    def test_one_no_lineup_names_any_more_gives_up_its_guide_at_once(self):
        kids = self.rowless('Kids Central')
        group = seed.make_group(name='Weekend kids')
        db.session.add(ChannelGroupMember(group_id=group.id, provider_channel_id=kids.id,
                                          position=0))
        db.session.commit()
        xml = _xmltv(_schedule('kids.central', REAL) + _schedule('sports.one', BANNER))
        import_source(self.source, xml, epg_days=3, cfg=CFG)
        db.session.expire_all()
        self.assertTrue(self.titles(kids.id))
        carried = self.row(self.live).provider_channel_id
        self.assertTrue(self.titles(carried))
        pl.set_enabled(db.session.get(ProviderLineup, self.curated.id), False)
        db.session.commit()
        db.session.expire_all()
        kept = db.session.get(ProviderChannel, kids.id)
        self.assertIsNotNone(kept, 'kept: a group points at it')
        self.assertEqual(self.titles(kids.id), [])
        self.assertIsNone(kept.epg_source_id)
        self.assertTrue(self.titles(carried), 'a channel an account carries keeps its guide')
        # And a later import brings nothing back for it.
        import_source(db.session.get(type(self.source), self.source.id), xml, epg_days=3, cfg=CFG)
        db.session.expire_all()
        self.assertEqual(self.titles(kids.id), [])

    def test_one_no_lineup_names_any_more_is_given_nothing(self):
        vault = self.rowless('Movie Vault')
        pl.set_enabled(db.session.get(ProviderLineup, self.curated.id), False)
        db.session.commit()
        self.assertEqual(es.lineup_only_pc_ids([self.alpha.id]), [])
        unit = es.load_unit(vault.id)
        self.assertTrue(unit is None or unit.hidden)

    def test_another_provider_s_accounts_do_not_bring_it_into_their_import(self):
        self.assertEqual(es.lineup_only_pc_ids([self.solo.id]), [])
        self.assertEqual(es.lineup_only_pc_ids([self.bravo.id]),
                         sorted([self.rowless('Kids Central').id, self.rowless('Movie Vault').id]))


class PageTests(_Rowless):
    """/channels/provider/<id>: the page of a channel with no row."""

    def page(self, pc_id, **kw):
        return self.client.get(f'/channels/provider/{pc_id}', **kw)

    def test_it_names_the_channel_says_why_nothing_opens_it_and_offers_no_opener(self):
        vault = self.rowless('Movie Vault')
        resp = self.page(vault.id)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertRegex(html, r'<h1>Movie Vault</h1>')
        self.assertIn('None of your accounts lists this channel right now', html)
        self.assertIn('Film Vault', html)
        self.assertIn('Classics', html)
        self.assertIn('Lineup: Curated', html)
        for opener in ('data-act="test"', 'data-act="preview"', 'data-act="record"',
                       'Capture screenshot'):
            self.assertNotIn(opener, html)

    def test_one_listed_only_on_hidden_lines_is_named_by_them_and_says_so(self):
        vault = self.rowless('Movie Vault')
        for entry in lu_entries(self.curated)[2:]:
            pl.set_entry_hidden_override(entry, True)
        pl.place(self.owner)
        db.session.commit()
        html = self.page(vault.id).get_data(as_text=True)
        self.assertRegex(html, r'<h1>Movie Vault</h1>')
        self.assertIn('Hidden in its lineups', html)
        self.assertIn('lists it only on hidden lines', html)
        self.assertIn('Film Vault', html)
        self.assertNotIn('No enabled lineup names it any more', html)

    def test_it_shows_the_guide_it_holds(self):
        kids = self.rowless('Kids Central')
        start = self.now + timedelta(hours=1)
        db.session.add(EPGEntry(provider_channel_id=kids.id, title='Morning Cartoons',
                                start_time=start, stop_time=start + timedelta(hours=1)))
        db.session.commit()
        self.assertIn('Morning Cartoons', self.page(kids.id).get_data(as_text=True))

    def test_it_lists_what_points_at_it(self):
        kids = self.rowless('Kids Central')
        group = seed.make_group(name='Weekend kids')
        db.session.add(ChannelGroupMember(group_id=group.id, provider_channel_id=kids.id,
                                          position=0))
        start = self.now + timedelta(hours=2)
        db.session.add(Recording(name='Cartoon block', provider_channel_id=kids.id,
                                 start_time=start, stop_time=start + timedelta(hours=1),
                                 status=REC_STATUS_SCHEDULED, url=''))
        db.session.commit()
        html = self.page(kids.id).get_data(as_text=True)
        self.assertIn('Weekend kids', html)
        self.assertIn('Cartoon block', html)

    def test_the_note_is_kept_on_the_channel_and_reaches_the_row_that_comes_to_carry_it(self):
        kids = self.rowless('Kids Central')
        resp = self.client.post(f'/channels/provider/{kids.id}/notes',
                                data={'notes': '  Back in September  '})
        self.assertEqual(resp.status_code, 302)
        db.session.expire_all()
        self.assertEqual(db.session.get(ProviderChannel, kids.id).notes, 'Back in September')
        self.assertIn('Back in September', self.page(kids.id).get_data(as_text=True))
        row = self.channel(self.bravo, 90, 'Bravo Ninety')
        self.fold()
        self.assertEqual(self.row(row).notes, 'Back in September')

    def test_once_an_account_lists_the_stream_the_address_goes_to_the_channel_page(self):
        kids = self.rowless('Kids Central')
        row = self.channel(self.bravo, 90, 'Bravo Ninety')
        self.fold()
        resp = self.page(kids.id)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith(f'/channels/{row.id}'))

    def test_a_channel_no_lineup_names_any_more_still_has_a_page(self):
        kids = self.rowless('Kids Central')
        group = seed.make_group(name='Weekend kids')
        db.session.add(ChannelGroupMember(group_id=group.id, provider_channel_id=kids.id,
                                          position=0))
        db.session.commit()
        pl.delete_lineup(db.session.get(ProviderLineup, self.curated.id))
        db.session.commit()
        self.fold()
        html = self.page(kids.id).get_data(as_text=True)
        self.assertIn(pl.UNNAMED_CHANNEL, html)
        self.assertIn('No enabled lineup names it any more', html)
        self.assertIn('Weekend kids', html)

    def test_an_id_that_names_no_channel_is_a_404(self):
        self.assertEqual(self.page(999999).status_code, 404)

    def test_its_logo_is_served_from_its_own_address(self):
        vault = self.rowless('Movie Vault')
        db.session.get(ProviderChannel, vault.id).logo_url = 'http://logos.example/vault.png'
        db.session.commit()
        self.assertIn(f'/api/channels/provider/{vault.id}/logo?v=',
                      self.page(vault.id).get_data(as_text=True))
        with mock.patch('app.logo_cache.download_logo',
                        return_value=(b'PNG', 'image/png')) as fetch:
            resp = self.client.get(f'/api/channels/provider/{vault.id}/logo')
        self.assertEqual((resp.status_code, resp.data), (200, b'PNG'))
        self.assertEqual(fetch.call_args.args[0], 'http://logos.example/vault.png')
        self.assertEqual(self.client.get('/api/channels/provider/999999/logo').status_code, 404)


class PointerNameTests(_Rowless):
    """A group, a recording and a rule pick that point at one name it as its lineup does."""

    def test_a_group_s_page_names_the_channels_no_account_carries(self):
        kids = self.rowless('Kids Central')
        group = seed.make_group(name='Weekend kids')
        db.session.add(ChannelGroupMember(group_id=group.id, provider_channel_id=kids.id,
                                          position=0))
        db.session.commit()
        from app.routes.channel_groups import _uncarried_payload
        from app.channel_groups import uncarried_members
        members = uncarried_members(db.session.get(ChannelGroup, group.id).memberships)
        self.assertEqual(_uncarried_payload(members), [{'id': kids.id, 'name': 'Kids Central'}])
        html = self.client.get(f'/channel-groups/{group.id}').get_data(as_text=True)
        self.assertIn('"name": "Kids Central"', html)

    def test_a_recording_s_channel_is_named_and_linked_on_its_page_and_in_the_list(self):
        kids = self.rowless('Kids Central')
        start = self.now + timedelta(hours=2)
        rec = Recording(name='Cartoon block', provider_channel_id=kids.id,
                        start_time=start, stop_time=start + timedelta(hours=1),
                        status=REC_STATUS_SCHEDULED, url='')
        db.session.add(rec)
        db.session.commit()
        for address in (f'/recordings/{rec.id}', '/recordings'):
            html = self.client.get(address).get_data(as_text=True)
            self.assertIn(f'href="/channels/provider/{kids.id}"', html, address)
            self.assertIn('Kids Central', html, address)
            # And says nothing can open it yet (dev/changelog/2146).
            self.assertIn('>Not listed</span>', html, address)
            self.assertIn('No IPTV subscription lists this channel right now', html, address)

    def test_a_finished_recording_of_one_is_not_called_not_listed(self):
        from app.database import REC_STATUS_COMPLETED
        kids = self.rowless('Kids Central')
        start = self.now - timedelta(hours=3)
        rec = Recording(name='Cartoon block', provider_channel_id=kids.id,
                        start_time=start, stop_time=start + timedelta(hours=1),
                        status=REC_STATUS_COMPLETED, url='')
        db.session.add(rec)
        db.session.commit()
        for address in (f'/recordings/{rec.id}', '/recordings'):
            html = self.client.get(address).get_data(as_text=True)
            self.assertNotIn('>Not listed</span>', html, address)

    def test_a_rule_s_pick_is_named_when_its_row_is_gone(self):
        from types import SimpleNamespace as Pick
        from app.auto_rules_view import _names_without_row, _ledger_rows
        from app.database import AutoRule, RuleMatch, RULE_MATCH_SCHEDULED
        kids, live = self.rowless('Kids Central'), self.row(self.live)
        picks = [Pick(group_id=None, channel_id=4242, provider_channel_id=kids.id),
                 Pick(group_id=None, channel_id=live.id,
                      provider_channel_id=live.provider_channel_id),
                 Pick(group_id=7, channel_id=None, provider_channel_id=kids.id)]
        self.assertEqual(_names_without_row(picks[1:], {live.id: 'Alpha Ten'}), {})
        self.assertEqual(_names_without_row(picks, {live.id: 'Alpha Ten'}),
                         {kids.id: 'Kids Central'})
        rule = AutoRule(name='Cartoons', search_params='q=cartoon')
        db.session.add(rule)
        db.session.flush()
        start = self.now + timedelta(hours=3)
        db.session.add(RuleMatch(
            rule_id=rule.id, channel_id=None, provider_channel_id=kids.id,
            title_key='cartoons', episode_key='', program_title='Cartoons',
            program_start_time=start, program_stop_time=start + timedelta(hours=1),
            action_taken=RULE_MATCH_SCHEDULED))
        db.session.commit()
        _rows, _recs, names = _ledger_rows([rule.id])
        self.assertEqual(names['without_row'], {kids.id: 'Kids Central'})

    def test_without_row_names_only_the_channels_with_no_row(self):
        kids, live = self.rowless('Kids Central'), self.row(self.live)
        found = pl.without_row([kids.id, live.provider_channel_id, None, 999999])
        self.assertEqual(found, {kids.id: ('Kids Central', None)})


class RowFixTests(_Case):
    """An ordinary row a lineup names: what it says about the name the search matched, a
    row the lineups list only through hidden lines, and "is not <category>"."""

    def setUp(self):
        super().setUp()
        self.one = self.channel(self.alpha, 10, 'Vault Alpha', category='Own')
        self.two = self.channel(self.alpha, 11, 'Alpha Eleven', category='Own')
        self.fold()

    def test_no_note_when_the_name_it_is_shown_under_matched(self):
        self.lineup([line(10, 'Movie Vault', 'Movies'), line(11, 'Sports One', 'Sports')])
        stream = self.payload(self.one, q='vault')['stream']
        self.assertIsNone(stream['matched_as'])

    def test_another_listing_s_name_is_named_before_an_account_s_own(self):
        self.lineup([line(10, 'Movie Vault', 'Movies'), line(10, 'Film Alpha', 'Classics'),
                     line(11, 'Sports One', 'Sports')])
        stream = self.payload(self.one, q='alpha')['stream']
        self.assertEqual(stream['matched_as'],
                         {'name': 'Film Alpha', 'account': None, 'lineup': 'Curated'})

    def test_an_account_s_own_name_is_named_when_no_listing_matched(self):
        self.lineup([line(10, 'Movie House', 'Movies'), line(11, 'Sports One', 'Sports')])
        stream = self.payload(self.one, q='vault')['stream']
        self.assertEqual(stream['matched_as']['name'], 'Vault Alpha')
        self.assertEqual(stream['matched_as']['account']['id'], self.alpha.id)

    def test_a_row_listed_only_through_hidden_lines_says_so(self):
        lu = self.lineup([line(10, 'Movie Vault', 'Movies'), line(11, 'Sports One', 'Sports')])
        entry = next(e for e in lu_entries(lu) if e.name == 'Movie Vault')
        pl.set_entry_hidden_override(entry, True)
        db.session.commit()
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        shown = self.payload(self.one, standing=SHOW_ALL | {'showhidden'})
        self.assertIs(shown['hidden_in_lineups'], True)
        self.assertIs(self.payload(self.two)['hidden_in_lineups'], False)

    def test_excluding_a_category_keeps_the_channels_a_lineup_lists_elsewhere(self):
        """dev/docs/BUGS.md 2026-12-16: "is not Movies" dropped every channel a lineup
        lists, whatever its category."""
        self.lineup([line(10, 'Movie Vault', 'Movies'), line(11, 'Sports One', 'Sports')])
        names = self.names(filters=(DimensionFilter('cat', (), ('Movies',)),))
        self.assertEqual(names, ['Sports One'])


if __name__ == '__main__':
    unittest.main()
