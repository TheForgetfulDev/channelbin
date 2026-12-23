"""What reads a provider's lineups (dev/changelog/2047, DESIGN-provider-lineups.md 4.2, 5.2,
5.3, 7.1, 7.2, 8).

  - RowCopyTests: every account's row holds a copy of where the lineups put its channel and
    of whether any subscription lists it, kept by the placement and the fold.
  - OutsideTests: a stream no lineup lists is left out of a search unless the provider's
    switch or the search's own option shows it, and only where an owner has a lineup.
  - NamedRowTests: a row is found and drawn under what the lineups call its channel.
  - CategoryTests: a channel a lineup lists is in the lineup's categories and no other.
  - ShownCopyTests, ShownSortTests: every row holds the name and first category its lineup
    shows it under, and the name and category sorts order rows by them (dev/changelog/2228).
  - ShownEverywhereTests: recordings, the Dashboard, the top bar, a group's rows and health
    check results draw a channel under its lineup's name and logo (dev/changelog/2231).
  - LineupPlanTests: the Programs facets and the category filter keep the query shapes that
    stay fast once a lineup exists, with the same answers (dev/changelog/2229).
  - NotCarriedListTests: a channel no subscription lists, in a search.
  - NotCarriedOpenerTests: nothing opens one, and each surface says so.
  - SportsNameTests: a lineup's name for a channel is a name sports matching reads.
  - GuideIdTests: a refresh that changes a guide id moves the listings at once.
  - AdmissionWordsTests: a job a lineup refresh blocks is told what blocks it.

Runs against a throwaway app - never the live dvr.db. No network.
  python3 -m unittest tests.test_lineup_readers
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import admission, db, duplicate_streams, recorder  # noqa: E402
from app import account_links as links  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app import epg_sources as es  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app.channel_search import (  # noqa: E402
    DimensionFilter, SearchContext, SearchState, active_standing, compute_facets, search)
from app.channel_search_rows import build_rows  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ProviderLineup, ProviderLineupEvent, Recording, RecordingEvent,
    FAILURE_NOT_CARRIED, LINEUP_PLACE_HIDDEN, LINEUP_PLACE_NAMED, LINEUP_PLACE_NONE,
    RECORDING_FAILED, RECORDING_START_DEFERRED, REC_STATUS_FAILED, REC_STATUS_IN_PROGRESS,
    REC_STATUS_SCHEDULED)
from app.provider_channels import NOT_CARRIED_WORDS  # noqa: E402
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.seed import make_epg_source  # noqa: E402
from tests.support.lineups import line  # noqa: E402

SHOW_ALL = frozenset({'shownoepg', 'showuntested', 'showmembers'})


class _Case(unittest.TestCase):
    """alpha and bravo are two subscriptions on the provider Northwind, which has the lineup
    Curated; solo is on no provider."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)
        self.client = self.t.app.test_client()
        self.now = datetime.utcnow().replace(microsecond=0)
        self.alpha = seed.make_account(name='northwind-alpha', last_sync_at=self.now)
        self.bravo = seed.make_account(name='northwind-bravo', last_sync_at=self.now)
        self.solo = seed.make_account(name='solo', last_sync_at=self.now)
        db.session.commit()
        self.northwind = links.create_provider('Northwind', [self.alpha.id, self.bravo.id])[0]
        db.session.expire_all()
        self.owner = pl.provider_owner(self.northwind.id)

    def channel(self, account, sid, name=None, category='Own', seen=None):
        ch = seed.make_channel(account, name=name or f'{account.name} {sid}',
                               last_seen_at=seen or self.now, provider_channel=False)
        ch.stream_url = ch.raw_stream_url = f'http://{account.name}.example/live/u/p/{sid}.ts'
        ch.provider_stream_id = str(sid)
        ch.category_name = category
        return ch

    def gone(self, account, sid, name=None):
        """A row its account stopped listing a month ago: missing from the feed."""
        return self.channel(account, sid, name, seen=self.now - timedelta(days=30))

    def fold(self):
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()

    def lineup(self, lines, name='Curated', owner=None, **kw):
        lu = pl.add(owner or self.owner, name, f'https://lists.example/{name}/secret-token', **kw)
        db.session.commit()
        pl.store_lines(lu, lines)
        db.session.commit()
        db.session.expire_all()
        return db.session.get(ProviderLineup, lu.id)

    def row(self, ch):
        return db.session.get(Channel, ch.id)

    def names(self, **kw):
        kw.setdefault('standing', SHOW_ALL)
        state = SearchState(**kw)
        ctx = SearchContext.build()
        return sorted(r['name'] for r in build_rows(search(state, ctx), state, ctx))

    def payload(self, ch, **kw):
        kw.setdefault('standing', SHOW_ALL)
        state = SearchState(**kw)
        ctx = SearchContext.build()
        rows = {r['id']: r for r in build_rows(search(state, ctx), state, ctx)}
        return rows[ch.id]


class RowCopyTests(_Case):

    def test_every_row_of_a_channel_holds_where_the_lineups_put_it(self):
        a, b = self.channel(self.alpha, 10), self.channel(self.bravo, 10)
        other, divider = self.channel(self.alpha, 11), self.channel(self.alpha, 12)
        self.fold()
        lu = self.lineup([line(10, 'Sports One'), line(12, '##### DIVIDER #####')])
        pl.set_entry_hidden_override(lu_entries(lu)[1], True)
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual([self.row(c).lineup_place for c in (a, b, other, divider)],
                         [LINEUP_PLACE_NAMED, LINEUP_PLACE_NAMED, LINEUP_PLACE_NONE,
                          LINEUP_PLACE_HIDDEN])

    def test_a_row_that_joins_a_listed_channel_takes_its_place_and_a_delete_clears_it(self):
        a = self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup([line(10, 'Sports One')])
        late = self.channel(self.bravo, 10)
        self.assertEqual(late.lineup_place, LINEUP_PLACE_NONE)
        self.fold()
        self.assertEqual(self.row(late).lineup_place, LINEUP_PLACE_NAMED)
        pl.delete_lineup(db.session.get(ProviderLineup, lu.id))
        db.session.commit()
        db.session.expire_all()
        self.assertEqual([self.row(c).lineup_place for c in (a, late)],
                         [LINEUP_PLACE_NONE, LINEUP_PLACE_NONE])

    def test_every_row_holds_whether_any_subscription_lists_the_stream(self):
        dead = self.gone(self.alpha, 10)
        half_a, half_b = self.gone(self.alpha, 11), self.channel(self.bravo, 11)
        self.fold()
        self.assertIs(self.row(dead).stream_carried, False)
        self.assertEqual([self.row(c).stream_carried for c in (half_a, half_b)], [True, True])
        self.row(dead).last_seen_at = self.now
        db.session.commit()
        self.fold()
        self.assertIs(self.row(dead).stream_carried, True)


def lu_entries(lineup):
    from app.database import ProviderLineupEntry
    return (ProviderLineupEntry.query.filter_by(lineup_id=lineup.id)
            .order_by(ProviderLineupEntry.position).all())


class OutsideTests(_Case):

    def setUp(self):
        super().setUp()
        self.inside = self.channel(self.alpha, 10, 'Alpha Ten')
        self.outside = self.channel(self.alpha, 11, 'Alpha Eleven')
        self.elsewhere = self.channel(self.solo, 11, 'Solo Eleven')
        self.fold()

    def test_with_no_lineup_nothing_is_left_out_and_the_options_are_not_active(self):
        ctx = SearchContext.build()
        self.assertFalse(ctx.list_rules.any_lineup)
        self.assertEqual([s.key for s in active_standing(SearchState(standing=SHOW_ALL), ctx)
                          if s.key in ('showoutside', 'showuncarried')], [])
        self.assertEqual(self.names(), ['Alpha Eleven', 'Alpha Ten', 'Solo Eleven'])

    def test_a_stream_no_lineup_lists_is_left_out_and_counted(self):
        self.lineup([line(10, 'Sports One')])
        self.assertEqual(self.names(), ['Solo Eleven', 'Sports One'])
        state = SearchState(standing=SHOW_ALL)
        result = search(state, SearchContext.build())
        self.assertEqual(result.standing_hidden.get('showoutside'), 1)
        self.assertEqual(result.total, 2)

    def test_the_search_s_own_option_looks_outside_without_changing_the_provider(self):
        self.lineup([line(10, 'Sports One')])
        self.assertEqual(self.names(standing=SHOW_ALL | {'showoutside'}),
                         ['Alpha Eleven', 'Solo Eleven', 'Sports One'])
        self.assertFalse(pl.switches(self.owner)[pl.SWITCH_SHOW_OUTSIDE])
        mark = self.payload(self.outside, standing=SHOW_ALL | {'showoutside'})['stream']
        self.assertIs(mark['in_lineup'], False)
        self.assertIsNone(self.payload(self.elsewhere)['stream']['in_lineup'],
                          'an account with no lineup has nothing to be outside of')

    def test_the_provider_s_switch_shows_them_everywhere(self):
        self.lineup([line(10, 'Sports One')])
        pl.set_switch(self.owner, pl.SWITCH_SHOW_OUTSIDE, True)
        db.session.commit()
        self.assertEqual(self.names(), ['Alpha Eleven', 'Solo Eleven', 'Sports One'])

    def test_a_lineup_that_holds_no_line_yet_leaves_nothing_out(self):
        self.lineup([])
        self.assertFalse(SearchContext.build().list_rules.any_lineup)
        self.assertEqual(self.names(), ['Alpha Eleven', 'Alpha Ten', 'Solo Eleven'])

    def test_a_lineup_that_is_switched_off_leaves_nothing_out(self):
        lu = self.lineup([line(10, 'Sports One')])
        pl.set_enabled(db.session.get(ProviderLineup, lu.id), False)
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.names(), ['Alpha Eleven', 'Alpha Ten', 'Solo Eleven'])

    def test_a_channel_listed_only_through_a_hidden_entry_is_hidden_not_outside(self):
        lu = self.lineup([line(10, 'Sports One'), line(11, '##### DIVIDER #####')])
        pl.set_entry_hidden_override(lu_entries(lu)[1], True)
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.names(standing=SHOW_ALL | {'showoutside'}),
                         ['Solo Eleven', 'Sports One'])
        self.assertEqual(self.names(standing=SHOW_ALL | {'showhidden'}),
                         ['Alpha Eleven', 'Solo Eleven', 'Sports One'])

    def test_the_catalog_offers_the_options_only_once_a_lineup_exists(self):
        def offered():
            body = self.client.get('/api/channels/search/catalog').get_json()
            return {s['key'] for s in body['standing_options']}
        self.assertFalse({'showoutside', 'showuncarried'} & offered())
        self.lineup([line(10, 'Sports One')])
        self.assertTrue({'showoutside', 'showuncarried'} <= offered())


class NamedRowTests(_Case):

    def setUp(self):
        super().setUp()
        self.a = self.channel(self.alpha, 10, 'US| ALPHA 10 HD', category='Alpha Sports')
        self.b = self.channel(self.bravo, 10, 'Bravo Ten', category='Bravo Sports')
        self.fold()
        self.lu = self.lineup([
            line(10, 'Sports One', 'Sports', logo='http://l.example/1.png'),
            line(10, 'Sports One (Backup)', 'Backups')])

    def lead(self):
        return next(c for c in (self.row(self.a), self.row(self.b)) if not c.is_duplicate_loser)

    def test_the_row_is_drawn_under_the_lineup_s_name_logo_and_categories(self):
        row = self.payload(self.lead())
        self.assertEqual((row['name'], row['category']), ('Sports One', 'Sports'))
        self.assertIn('/logo?v=', row['logo_url'])
        stream = row['stream']
        self.assertEqual(stream['lineup'], {'name': 'Sports One',
                                            'logo_url': 'http://l.example/1.png',
                                            'lineup': 'Curated'})
        self.assertEqual(stream['categories'], ['Sports', 'Backups'])
        self.assertEqual(stream['lineup_categories'], {'Sports': 'Curated', 'Backups': 'Curated'})
        self.assertIs(stream['in_lineup'], True)
        also = {(o['name'], o.get('lineup') or (o['account'] or {}).get('name'))
                for o in stream['also']}
        self.assertEqual(also, {('Sports One (Backup)', 'Curated'),
                                ('US| ALPHA 10 HD', 'northwind-alpha'),
                                ('Bravo Ten', 'northwind-bravo')})

    def test_a_search_finds_the_channel_by_a_lineup_s_name_and_by_its_own(self):
        self.assertEqual(self.names(q='sports one'), ['Sports One'])
        self.assertEqual(self.names(q='backup'), ['Sports One'])
        self.assertEqual(self.names(q='bravo ten'), ['Sports One'])
        self.assertEqual(self.names(q='nothing like it'), [])
        self.assertEqual(self.names(q='-backup'), [])

    def test_a_hidden_entry_names_nothing_and_is_not_searched(self):
        pl.set_entry_hidden_override(lu_entries(self.lu)[1], True)
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.names(q='backup'), [])
        self.assertEqual(self.payload(self.lead())['stream']['categories'], ['Sports'])

    def test_the_guide_row_the_output_and_the_channel_page_use_the_name(self):
        from app import channel_answers, output_feed
        lead = self.lead()
        channel_answers.give_guide_row(lead, 1)
        db.session.commit()
        body = self.client.get('/guide').get_data(as_text=True)
        self.assertIn('Sports One', body)
        rows = [r for r in output_feed.guide_rows(output_feed.feed_config({}))
                if r.kind == output_feed.KIND_CHANNEL]
        self.assertEqual([(r.name, r.category) for r in rows], [('Sports One', 'Sports')])
        page = self.client.get(f'/channels/{lead.id}').get_data(as_text=True)
        self.assertIn('<h1>Sports One</h1>', page)
        self.assertIn('Lineup: Curated', page)


    def test_a_group_s_row_wears_the_lineup_s_logo_for_the_channel_serving_it(self):
        """dev/docs/BUGS.md 2026-12-21 (a group's logo): a group's row in the TV Guide and
        in the Channels search drew the serving channel's own logo, so a channel its
        account gives no logo had none on the group's row, and a replaced lineup logo kept
        the old address."""
        import zlib
        from app.channel_search_rows import GROUP_ROW
        lead = self.lead()
        self.assertFalse(lead.logo_url, 'the fixture: its account gives it no logo')
        group = seed.make_group(name='Sports group', members=[lead], in_guide=True)
        db.session.commit()
        want = f'/api/channels/{lead.id}/logo?v={zlib.crc32(b"http://l.example/1.png"):08x}'
        self.assertIn(want, self.client.get('/guide').get_data(as_text=True))
        state = SearchState(standing=SHOW_ALL)
        ctx = SearchContext.build()
        rows = [r for r in build_rows(search(state, ctx), state, ctx)
                if r.get('kind') == GROUP_ROW and r['id'] == group.id]
        self.assertEqual([r['logo_url'] for r in rows], [want])


class CategoryTests(_Case):

    def setUp(self):
        super().setUp()
        self.listed = self.channel(self.alpha, 10, 'Alpha Ten', category='Alpha Sports')
        self.plain = self.channel(self.solo, 11, 'Solo Eleven', category='Alpha Sports')
        self.fold()
        self.lineup([line(10, 'Sports One', 'Sports'), line(10, 'Sports One', 'Sports'),
                     line(10, 'Sports One (Backup)', 'Backups')])

    def cat(self, value):
        return self.names(filters=(DimensionFilter('cat', (value,), ()),))

    def test_a_listed_channel_is_in_the_lineup_s_categories_and_not_its_account_s(self):
        self.assertEqual(self.cat('Sports'), ['Sports One'])
        self.assertEqual(self.cat('Backups'), ['Sports One'])
        self.assertEqual(self.cat('Alpha Sports'), ['Solo Eleven'])

    def test_the_facet_counts_what_picking_a_category_lists(self):
        state = SearchState(standing=SHOW_ALL, facets=('cat',))
        counts = compute_facets(state, SearchContext.build())['cat']
        self.assertEqual(counts, {'Sports': 1, 'Backups': 1, 'Alpha Sports': 1})

    def test_the_facet_s_vocabulary_holds_the_lineup_s_categories(self):
        body = self.client.get('/api/channels/search/catalog').get_json()
        self.assertTrue({'Sports', 'Backups', 'Alpha Sports'} <= set(body['categories']))


class ShownCopyTests(_Case):
    """Channel.lineup_name / .lineup_category: the placement's copy of what a row is drawn
    under (dev/changelog/2228)."""

    def shown(self, *channels):
        return [(self.row(c).lineup_name, self.row(c).lineup_category) for c in channels]

    def test_every_row_of_a_named_channel_holds_its_shown_name_and_first_category(self):
        a, b = self.channel(self.alpha, 10), self.channel(self.bravo, 10)
        bare, other, divider = (self.channel(self.alpha, 11), self.channel(self.alpha, 12),
                                self.channel(self.alpha, 13))
        self.fold()
        lu = self.lineup([line(10, 'Sports One', ''), line(10, 'Sports One (Backup)', 'Backups'),
                          line(10, 'Sports One (Third)', 'Third'), line(11, 'No Category', ''),
                          line(13, '##### DIVIDER #####', 'Dividers')])
        pl.set_entry_hidden_override(lu_entries(lu)[4], True)
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.shown(a, b, bare, other, divider),
                         [('Sports One', 'Backups'), ('Sports One', 'Backups'),
                          ('No Category', ''), (None, None), (None, None)])

    def test_the_copy_follows_a_refresh_a_hidden_entry_and_a_deleted_lineup(self):
        a = self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup([line(10, 'Sports One', 'Sports', logo='http://l.example/1.png'),
                          line(10, 'Second Name', 'Second')])
        self.assertEqual(self.shown(a), [('Sports One', 'Sports')])
        self.assertEqual(self.row(a).lineup_logo_url, 'http://l.example/1.png')
        pl.set_entry_hidden_override(lu_entries(lu)[0], True)
        pl.place(self.owner)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.shown(a), [('Second Name', 'Second')])
        self.assertIsNone(self.row(a).lineup_logo_url)
        pl.store_lines(db.session.get(ProviderLineup, lu.id), [line(10, 'Renamed', 'Moved')],
                       force=True)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.shown(a), [('Renamed', 'Moved')])
        pl.delete_lineup(db.session.get(ProviderLineup, lu.id))
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.shown(a), [(None, None)])

    def test_a_row_that_joins_a_named_channel_takes_the_copy(self):
        self.channel(self.alpha, 10)
        self.fold()
        self.lineup([line(10, 'Sports One', 'Sports')])
        late = self.channel(self.bravo, 10)
        self.fold()
        self.assertEqual(self.shown(late), [('Sports One', 'Sports')])

    def test_a_second_placement_writes_nothing(self):
        self.channel(self.alpha, 10)
        self.fold()
        self.lineup([line(10, 'Sports One', 'Sports')])
        self.assertEqual(pl._copy_place_to_rows(), 0)


class ShownSortTests(_Case):
    """The name and category sorts order rows by what is on screen (dev/changelog/2228)."""

    def setUp(self):
        super().setUp()
        # Own names and categories in one order, the lineup's in the other.
        self.channel(self.alpha, 10, 'aaa own', category='Aaa own')
        self.channel(self.alpha, 11, 'mmm own', category='Mmm own')
        self.channel(self.alpha, 12, 'zzz own', category='Zzz own')
        self.fold()
        self.lineup([line(10, 'Zulu Shown', 'Zulu'), line(12, 'alpha shown', 'Alpha')])
        pl.set_switch(self.owner, pl.SWITCH_SHOW_OUTSIDE, True)
        db.session.commit()
        db.session.expire_all()

    def ordered(self, **kw):
        kw.setdefault('standing', SHOW_ALL)
        state = SearchState(**kw)
        ctx = SearchContext.build()
        return [(r['name'], r['category']) for r in build_rows(search(state, ctx), state, ctx)]

    def test_the_name_sort_follows_the_shown_names(self):
        self.assertEqual([n for n, _c in self.ordered(sort='name')],
                         ['alpha shown', 'mmm own', 'Zulu Shown'])
        self.assertEqual([n for n, _c in self.ordered(sort='name', sort_desc=True)],
                         ['Zulu Shown', 'mmm own', 'alpha shown'])

    def test_the_category_sort_follows_the_shown_categories(self):
        self.assertEqual(self.ordered(sort='category'),
                         [('alpha shown', 'Alpha'), ('mmm own', 'Mmm own'),
                          ('Zulu Shown', 'Zulu')])

    def test_the_python_twin_of_the_name_sort_agrees(self):
        from app.channel_search import channel_sort_key
        rows = Channel.query.all()
        self.assertEqual([r.lineup_name or r.name
                          for r in sorted(rows, key=lambda r: channel_sort_key(r, 'name'))],
                         ['alpha shown', 'mmm own', 'Zulu Shown'])

    def test_a_channel_with_no_row_lands_among_the_shown_names(self):
        """The merge places it by channel_sort_key(), the sort's Python twin."""
        lu = ProviderLineup.query.one()
        pl.store_lines(lu, [line(10, 'Zulu Shown', 'Zulu'), line(12, 'alpha shown', 'Alpha'),
                            line(13, 'nnn nobody', 'Nobody')], force=True)
        pl.set_switch(self.owner, pl.SWITCH_SHOW_UNCARRIED, True)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual([n for n, _c in self.ordered(sort='name')],
                         ['alpha shown', 'mmm own', 'nnn nobody', 'Zulu Shown'])

    def test_the_airing_grain_s_channel_sort_follows_the_shown_names(self):
        from app.channel_search import GRAIN_AIRINGS, SORTS_AIRINGS, shown_name_expr
        self.assertEqual(str(SORTS_AIRINGS['channel']()[0]), str(shown_name_expr()))
        self.assertEqual(SearchState(grain=GRAIN_AIRINGS, sort='channel').sort, 'channel')


class ShownEverywhereTests(_Case):
    """A page that draws a channel row draws it under its lineup's name and logo, read from
    the row (dev/changelog/2231)."""

    OWN = 'US| ALPHA 10 HD'
    LOGO = 'http://l.example/sports-one.png'

    def setUp(self):
        super().setUp()
        self.a = self.channel(self.alpha, 10, self.OWN)
        self.fold()
        self.lineup([line(10, 'Sports One', 'Sports', logo=self.LOGO)])
        self.a = self.row(self.a)

    def logo_address(self):
        import zlib
        return f'/api/channels/{self.a.id}/logo?v={zlib.crc32(self.LOGO.encode()):08x}'

    def test_the_row_gives_its_shown_name_and_the_lineups_logo_address(self):
        from app.logo_cache import resolve_logo_url
        self.assertEqual(self.a.shown_name, 'Sports One')
        self.assertIsNone(self.a.logo_url)
        self.assertEqual(resolve_logo_url(self.a), self.logo_address())
        plain = self.row(self.channel(self.solo, 11, 'Solo Eleven'))
        self.assertEqual(plain.shown_name, 'Solo Eleven')
        self.assertEqual(resolve_logo_url(plain), '')

    def test_a_replaced_lineup_logo_changes_the_address(self):
        from app.logo_cache import resolve_logo_url
        before = resolve_logo_url(self.a)
        pl.store_lines(ProviderLineup.query.one(),
                       [line(10, 'Sports One', 'Sports', logo='http://l.example/new.png')],
                       force=True)
        db.session.commit()
        db.session.expire_all()
        self.assertNotEqual(resolve_logo_url(self.row(self.a)), before)

    def test_the_recordings_list_and_page(self):
        rec = seed.make_recording(name='The Game', channel_id=self.a.id,
                                  start_time=self.now + timedelta(hours=1),
                                  stop_time=self.now + timedelta(hours=2))
        db.session.commit()
        for path in ('/recordings', f'/recordings/{rec.id}'):
            html = self.client.get(path).get_data(as_text=True)
            self.assertIn('Sports One', html, path)
            self.assertNotIn(self.OWN, html, path)
            self.assertIn(self.logo_address().replace('&', '&amp;'), html, path)

    def test_the_dashboard_and_the_top_bar(self):
        seed.make_recording(name='The Game', channel_id=self.a.id,
                            start_time=self.now + timedelta(hours=1),
                            stop_time=self.now + timedelta(hours=2))
        seed.make_recording(status=REC_STATUS_IN_PROGRESS, name='On Now', channel_id=self.a.id,
                            start_time=self.now - timedelta(minutes=5),
                            stop_time=self.now + timedelta(hours=1))
        db.session.commit()
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('Sports One', html)
        self.assertNotIn(self.OWN, html)
        nav = self.client.get('/api/nav-status').get_data(as_text=True)
        self.assertIn('Sports One', nav)
        self.assertNotIn(self.OWN, nav)
        self.assertIn(self.logo_address(), nav)

    def test_a_groups_rows_and_health_check_results(self):
        from app.routes.channel_groups import _member_ctx
        from app.routes.channel_tests import _channel_result_row
        with self.t.app.test_request_context('/'):
            member = _member_ctx(self.a, {}, None, False)
            result = _channel_result_row(self.a, None, 10)
        self.assertEqual((member['name'], member['logo_url'], member['initials']),
                         ('Sports One', self.logo_address(), 'SPO'))
        self.assertEqual((result['channel_name'], result['logo_url']),
                         ('Sports One', self.logo_address()))
        # The category beside the lineup's name is the lineup's too, as search shows it.
        self.assertEqual(result['category_name'], self.a.lineup_category)
        self.assertNotEqual(self.a.lineup_category, self.a.category_name)


class LineupPlanTests(_Case):
    """The query shapes a lineup must not cost (dev/changelog/2229). A seeded database is
    too small to time, so these hold the shape and the answers."""

    def setUp(self):
        super().setUp()
        self.inside = self.channel(self.alpha, 10, 'Alpha Ten', category='Alpha Sports')
        self.outside = self.channel(self.alpha, 11, 'Alpha Eleven', category='Alpha Sports')
        self.elsewhere = self.channel(self.solo, 12, 'Solo Twelve', category='Alpha Sports')
        self.fold()
        self.lineup([line(10, 'Sports One', 'Sports')])
        for ch, shows in ((self.inside, 2), (self.outside, 3), (self.elsewhere, 4)):
            for i in range(shows):
                seed.make_epg_entry(self.row(ch), title=f'Show {i}', offset_minutes=60 * i + 5)
        db.session.commit()

    def statements(self, fn):
        from sqlalchemy import event
        from sqlalchemy.engine import Engine
        seen = []

        def note(_conn, _cur, statement, *_rest):
            seen.append(' '.join(statement.split()))
        event.listen(Engine, 'before_cursor_execute', note)
        try:
            result = fn()
        finally:
            event.remove(Engine, 'before_cursor_execute', note)
        return result, seen

    def test_the_programs_facets_tally_showings_before_joining_the_carriers(self):
        """With the lineup's options taking rows out, the carrier scan still tallies per
        channel first: joined to every carrier it read every showing once per carrier."""
        from app.channel_search import GRAIN_AIRINGS, _carrier_facet_scan, text_predicates
        state = SearchState(grain=GRAIN_AIRINGS, standing=SHOW_ALL)
        ctx = SearchContext.build()
        self.assertIn('showoutside', [s.key for s in active_standing(state, ctx)])
        counts, seen = self.statements(lambda: _carrier_facet_scan(
            ('acct', 'cat'), state, ctx, text_predicates(state, ctx)))
        scans = [s for s in seen if 'FROM epg_entries' in s]
        self.assertEqual(len(scans), 1, scans)
        self.assertRegex(scans[0], r'FROM \(SELECT epg_entries\.provider_channel_id AS pcid, '
                                   r'count\(epg_entries\.id\) AS n FROM epg_entries')
        # The stream outside the lineup is left out, on the tally as in the list.
        self.assertEqual(counts['acct'], {str(self.alpha.id): 2, str(self.solo.id): 4})
        self.assertEqual(counts['cat'], {'Sports': 2, 'Alpha Sports': 4})

    def test_a_category_filter_is_a_set_of_rows_never_an_or_over_the_row(self):
        from app.channel_search import _value_predicate
        ctx = SearchContext.build()
        text = ' '.join(str(_value_predicate('cat', 'Sports', ctx)).split())
        self.assertTrue(text.startswith('channels.id IN (SELECT cat_own.id'), text)
        self.assertIn('UNION', text)
        self.assertNotIn(' OR ', text)

    def test_the_category_filter_s_answers(self):
        cat = lambda value, **kw: self.names(  # noqa: E731
            filters=(DimensionFilter('cat', (value,), ()),), **kw)
        self.assertEqual(cat('Sports'), ['Sports One'])
        self.assertEqual(cat('Alpha Sports'), ['Solo Twelve'])
        self.assertEqual(cat('Alpha Sports', standing=SHOW_ALL | {'showoutside'}),
                         ['Alpha Eleven', 'Solo Twelve'])
        self.assertEqual(self.names(filters=(DimensionFilter('cat', (), ('Alpha Sports',)),)),
                         ['Sports One'])


class NotCarriedListTests(_Case):

    def setUp(self):
        super().setUp()
        self.live = self.channel(self.alpha, 10, 'Alpha Ten')
        self.dead = self.gone(self.alpha, 11, 'Alpha Eleven')
        self.fold()
        self.lineup([line(10, 'Sports One'), line(11, 'Kids Central', 'Kids')])

    def test_hidden_by_default_and_counted(self):
        self.assertEqual(self.names(), ['Sports One'])
        result = search(SearchState(standing=SHOW_ALL), SearchContext.build())
        self.assertEqual(result.standing_hidden.get('showuncarried'), 1)

    def test_listed_and_marked_when_the_search_or_the_provider_shows_them(self):
        shown = SHOW_ALL | {'showuncarried'}
        self.assertEqual(self.names(standing=shown), ['Kids Central', 'Sports One'])
        self.assertIs(self.payload(self.dead, standing=shown)['stream']['carried'], False)
        pl.set_switch(self.owner, pl.SWITCH_SHOW_UNCARRIED, True)
        db.session.commit()
        self.assertEqual(self.names(), ['Kids Central', 'Sports One'])


class NotCarriedOpenerTests(_Case):

    def setUp(self):
        super().setUp()
        self.live = self.channel(self.alpha, 10, 'Alpha Ten')
        self.dead = self.gone(self.alpha, 11, 'Alpha Eleven')
        self.fold()
        self.live, self.dead = self.row(self.live), self.row(self.dead)

    def scheduled(self, channel, stop=None):
        rec = seed.make_recording(
            status=REC_STATUS_SCHEDULED, name='show', channel_id=channel.id,
            start_time=self.now - timedelta(seconds=30),
            stop_time=stop or self.now + timedelta(hours=1))
        db.session.commit()
        return rec.id

    def start(self, rid):
        with mock.patch('app.scheduler.reschedule_recording_start') as again, \
                mock.patch.object(recorder, '_launch_segment') as launch:
            recorder.start_recording(self.t.app, rid)
        self.addCleanup(recorder._active.pop, rid, None)
        db.session.expire_all()
        return db.session.get(Recording, rid), again, launch

    def events(self, rid, event_type):
        return [e.detail for e in RecordingEvent.query.filter_by(
            recording_id=rid, event_type=event_type).order_by(RecordingEvent.id)]

    def test_a_recording_waits_says_why_once_and_opens_nothing(self):
        rid = self.scheduled(self.dead)
        rec, again, launch = self.start(rid)
        self.assertEqual(rec.status, REC_STATUS_SCHEDULED)
        launch.assert_not_called()
        again.assert_called_once()
        rec, _again, launch = self.start(rid)
        launch.assert_not_called()
        waits = self.events(rid, RECORDING_START_DEFERRED)
        self.assertEqual(len(waits), 1)
        self.assertIn(NOT_CARRIED_WORDS, waits[0])
        self.assertIsNotNone(rec.start_deferred_since)

    def test_it_records_what_is_left_once_a_sync_lists_the_channel(self):
        rid = self.scheduled(self.dead)
        self.start(rid)
        self.row(self.dead).last_seen_at = self.now
        db.session.commit()
        self.fold()
        rec, _again, launch = self.start(rid)
        launch.assert_called_once()
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)

    def test_it_fails_with_its_own_reason_when_its_window_ends(self):
        rid = self.scheduled(self.dead, stop=self.now - timedelta(seconds=1))
        rec, _again, launch = self.start(rid)
        launch.assert_not_called()
        self.assertEqual((rec.status, rec.failure_reason),
                         (REC_STATUS_FAILED, FAILURE_NOT_CARRIED))
        self.assertIn(NOT_CARRIED_WORDS, self.events(rid, RECORDING_FAILED)[0])

    def test_a_carried_channel_starts_as_it_always_has(self):
        rec, _again, launch = self.start(self.scheduled(self.live))
        launch.assert_called_once()
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)

    def test_a_group_does_not_start_on_a_member_nobody_lists(self):
        from app.channel_groups import recording_rows
        group = seed.make_group(name='Feeds', members=[self.dead, self.live])
        db.session.commit()
        rows = recording_rows(group.memberships)
        self.assertEqual([ch.id for ch in rows.values()], [self.live.id])

    def test_a_group_with_no_other_row_waits_like_a_single_channel(self):
        group = seed.make_group(name='Feeds', members=[self.dead])
        rec = seed.make_recording(
            status=REC_STATUS_SCHEDULED, name='show', channel_id=self.dead.id,
            group_id=group.id, start_time=self.now - timedelta(seconds=30),
            stop_time=self.now + timedelta(hours=1))
        db.session.commit()
        rec, again, launch = self.start(rec.id)
        launch.assert_not_called()
        again.assert_called_once()
        self.assertEqual(rec.status, REC_STATUS_SCHEDULED)
        self.assertIn(NOT_CARRIED_WORDS, self.events(rec.id, RECORDING_START_DEFERRED)[0])

    def test_the_pre_record_check_is_skipped_in_those_words(self):
        from app import channel_tester
        from app.config import load_config
        cfg = load_config()
        cfg['channel_testing']['pre_check']['enabled'] = True
        rec = seed.make_recording(
            status=REC_STATUS_SCHEDULED, name='show', channel_id=self.dead.id,
            start_time=datetime.utcnow() + timedelta(hours=1),
            stop_time=datetime.utcnow() + timedelta(hours=2))
        db.session.commit()
        rid = rec.id
        with mock.patch('app.config.load_config', return_value=cfg), \
                mock.patch.object(channel_tester, '_pre_check_skip') as skip, \
                mock.patch.object(channel_tester, 'run_channel_test') as run:
            channel_tester.run_pre_check(self.t.app, rid)
        run.assert_not_called()
        self.assertIn(NOT_CARRIED_WORDS[1:], skip.call_args[0][3])

    def test_a_health_check_skips_it_without_taking_a_seat(self):
        from app import channel_tester
        with mock.patch.object(channel_tester, '_run_channel_test_inner') as inner, \
                mock.patch.object(connlim, 'try_acquire') as acquire:
            self.assertIsNone(channel_tester.run_channel_test(self.t.app, self.dead.id))
        inner.assert_not_called()
        acquire.assert_not_called()

    def test_a_preview_is_refused_in_those_words(self):
        from app import preview
        with self.assertRaises(preview.PreviewRefused) as caught:
            preview.start_preview(self.dead.id)
        self.assertIn(NOT_CARRIED_WORDS, str(caught.exception.message))

    def test_an_iptv_output_play_has_nothing_to_play_and_says_so(self):
        from app import output_feed
        play = output_feed._channel_play(output_feed.Play(1, 'x'), self.dead, None, frozenset(), None, {})
        self.assertIsNone(play.member)
        self.assertEqual(play.why_none, NOT_CARRIED_WORDS)
        play = output_feed._channel_play(output_feed.Play(1, 'x'), self.live, None, frozenset(), None, {})
        self.assertEqual(play.member.id, self.live.id)


class SportsNameTests(_Case):

    def test_a_lineup_s_name_for_a_channel_is_read_and_says_whose_it_is(self):
        from app import sports_match
        lead = self.channel(self.alpha, 10, 'EVENT 04')
        self.fold()
        self.lineup([line(10, 'NHL | Toronto - Montreal', 'Hockey'),
                     line(10, 'NHL extra feed', 'Backups')])
        lt = mock.Mock(needles={'nhl'}, categories=set())
        lt.sport_words.return_value = set()
        found = sports_match._candidate_names(lt, self.now)
        self.assertEqual({(n.channel_id, n.name, n.shown, n.source) for n in found},
                         {(lead.id, 'NHL | Toronto - Montreal', True, 'the lineup Curated'),
                          (lead.id, 'NHL extra feed', False, 'the lineup Curated')})
        self.assertEqual({n.stream for n in found}, {self.row(lead).provider_channel_id})


class GuideIdTests(_Case):

    def test_a_changed_guide_id_moves_what_is_held_at_once_and_says_so(self):
        self.channel(self.alpha, 10, 'Alpha Ten')
        self.fold()
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        source.owner_account_id, source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        lu = self.lineup([line(10, 'Sports One', guide_id='one.us')], epg_source_id=source.id)
        moved = {'moved': 1, 'waiting': 0, 'left': 0}
        with mock.patch.object(es, 'lineup_keys_changed', return_value=moved) as mover:
            pl.store_lines(db.session.get(ProviderLineup, lu.id),
                           [line(10, 'Sports One', guide_id='sports.one.us')])
            db.session.commit()
        pc_id = lu_entries(lu)[0].provider_channel_id
        self.assertEqual(mover.call_args.args[:2], (source.id, {pc_id: ('one.us', 'sports.one.us')}))
        said = [e.detail for e in ProviderLineupEvent.query.filter_by(kind=pl.EVENT_GUIDE_IDS)]
        self.assertEqual(len(said), 1)
        self.assertIn('The listings of 1 channel moved to the new id at once.', said[0])
        self.assertNotIn('follow when', said[0])

    def _rekeyed_lineup(self):
        self.channel(self.alpha, 10, 'Alpha Ten')
        self.fold()
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        source.owner_account_id, source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        lu = self.lineup([line(10, 'Sports One', guide_id='one.us')], epg_source_id=source.id)
        return lu.id, source.id

    def test_ids_the_guide_holds_nothing_for_start_its_refresh_once_the_ticket_is_back(self):
        """dev/changelog/2154: the new id's listings are not here, so the lineup's guide is
        refreshed now instead of up to 6 hours later, after the lineup's refresh has given
        its sync ticket back, and the lineup's activity says so."""
        from app import accounts, admission
        lu_id, source_id = self._rekeyed_lineup()
        held = []

        def start(app, sid, force=False):
            held.append((sid, admission.KIND_SYNC in admission.active_kinds()))
            return True, 'Refreshing now.'

        with mock.patch.object(pl, 'fetch_lines',
                               return_value=[line(10, 'Sports One', guide_id='sports.one.us')]), \
                mock.patch.object(accounts, 'start_source_refresh', side_effect=start):
            pl.refresh_standalone(self.t.app, lu_id)
        self.assertEqual(held, [(source_id, False)])
        said = [e.detail for e in ProviderLineupEvent.query.filter_by(kind=pl.EVENT_GUIDE_IDS)]
        self.assertIn('The listings of 1 channel follow when', said[0])
        self.assertIn('ChannelBin asks for that refresh as soon as this one has finished', said[0])

    def test_a_refresh_that_leaves_no_id_waiting_refreshes_no_guide(self):
        from app import accounts
        lu_id, _source_id = self._rekeyed_lineup()
        moved = {'moved': 1, 'waiting': 0, 'left': 0}
        with mock.patch.object(pl, 'fetch_lines',
                               return_value=[line(10, 'Sports One', guide_id='sports.one.us')]), \
                mock.patch.object(es, 'lineup_keys_changed', return_value=moved), \
                mock.patch.object(accounts, 'start_source_refresh') as start:
            pl.refresh_standalone(self.t.app, lu_id)
            pl.refresh_standalone(self.t.app, lu_id)   # and one that changes no id at all
        start.assert_not_called()

    def test_a_guide_that_is_switched_off_is_not_refreshed(self):
        from app import accounts
        from app.database import EpgSource
        lu_id, source_id = self._rekeyed_lineup()
        db.session.get(EpgSource, source_id).enabled = False
        db.session.commit()
        with mock.patch.object(pl, 'fetch_lines',
                               return_value=[line(10, 'Sports One', guide_id='sports.one.us')]), \
                mock.patch.object(accounts, 'start_source_refresh') as start:
            pl.refresh_standalone(self.t.app, lu_id)
        start.assert_not_called()

    def test_a_line_whose_id_the_channel_does_not_read_moves_nothing(self):
        self.channel(self.alpha, 10, 'Alpha Ten')
        self.fold()
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        source.owner_account_id, source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        lu = self.lineup([line(10, 'Sports One', guide_id='one.us'),
                          line(10, 'Sports One HD', guide_id='hd.us')], epg_source_id=source.id)
        with mock.patch.object(es, 'lineup_keys_changed') as mover:
            pl.store_lines(db.session.get(ProviderLineup, lu.id),
                           [line(10, 'Sports One', guide_id='one.us'),
                            line(10, 'Sports One HD', guide_id='hd2.us')])
            db.session.commit()
        mover.assert_not_called()
        said = [e.detail for e in ProviderLineupEvent.query.filter_by(kind=pl.EVENT_GUIDE_IDS)]
        self.assertEqual(len(said), 1)
        self.assertNotIn('moved', said[0])

    def test_past_the_cap_the_rest_are_counted_as_left(self):
        for sid in (10, 11, 12):
            self.channel(self.alpha, sid, f'Alpha {sid}')
        self.fold()
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        db.session.commit()
        pcs = sorted(r.provider_channel_id for r in Channel.query.all())
        outcomes = iter([(es.KEY_COPIED, None), (sorted(es.KEY_PENDING_OUTCOMES)[0], None)])
        with mock.patch.object(es, 'LINEUP_KEY_MOVES_AT_ONCE', 2), \
                mock.patch.object(es, '_apply_key_now', side_effect=lambda *a, **k: next(outcomes)):
            done = es.lineup_keys_changed(source.id, {pc: ('a', 'b') for pc in pcs}, False)
        self.assertEqual(done, {'moved': 1, 'waiting': 1, 'left': 1})

    def test_a_person_s_own_key_is_left_alone(self):
        ch = self.channel(self.alpha, 10, 'Alpha Ten')
        self.fold()
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        source.owner_account_id, source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        pc_id = self.row(ch).provider_channel_id
        with mock.patch.object(es, 'key_answers', return_value={(pc_id, source.id): 'mine'}), \
                mock.patch.object(es, '_apply_key_now') as mover:
            done = es.lineup_keys_changed(source.id, {pc_id: ('one.us', 'two.us')}, False)
        mover.assert_not_called()
        self.assertEqual(done, {'moved': 0, 'waiting': 0, 'left': 0})


class AdmissionWordsTests(unittest.TestCase):

    def test_a_job_a_lineup_refresh_blocks_is_told_a_lineup_refresh_is_running(self):
        ticket = admission.try_start(admission.KIND_SYNC, '"Curated"', what='a lineup refresh')
        self.addCleanup(admission.release, ticket)
        refused = admission.try_start(admission.KIND_SYNC, 'account 3')
        self.assertFalse(refused.granted)
        self.assertTrue(refused.reason.startswith('a lineup refresh is already running ("Curated")'),
                        refused.reason)
        admission.release(ticket)
        plain = admission.try_start(admission.KIND_SYNC, 'account 3')
        self.addCleanup(admission.release, plain)
        again = admission.try_start(admission.KIND_SYNC, 'account 4')
        self.assertTrue(again.reason.startswith('an account sync is already running'), again.reason)


if __name__ == '__main__':
    unittest.main()
