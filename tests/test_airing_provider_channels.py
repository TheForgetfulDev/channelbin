"""A showing on the Programs search is its provider channel's (dev/changelog/2039).

A listing names a provider channel, so one stream carried by two accounts has one showing,
shown on the copy the fold keeps and found through either account's row.

  - OneShowingPerStreamTests: one row for two carriers; a filter on the other account, its
    category or its name finds it; filters about the channel are asked of one carrier
    together; a hidden row is not a carrier that passes; "One row per channel" is one per
    stream.
  - FacetTests: an account or a category counts a showing under every carrier's value, and
    each count is what picking the value lists.
  - RetiredOptionTests: `showdup` parses on both grains, does nothing and is never written.
  - MigrationTests: migration 180's two search steps - a stored rule's spelling loses the
    key, and the program index is made again keyed on the provider channel.
  - ProgramIndexTests: chan_prog holds a stream's program once, under its provider channel.

No network, no ffmpeg.
  python3 -m unittest tests.test_airing_provider_channels
"""
import os
import sys
import unittest
from datetime import datetime
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402
from werkzeug.datastructures import MultiDict  # noqa: E402

from app import account_links as links  # noqa: E402
from app import db, duplicate_streams  # noqa: E402
from app import migrations as M  # noqa: E402
from app import search_index as SI  # noqa: E402
from app.channel_search import (GRAIN_AIRINGS, GRAIN_CHANNELS, DimensionFilter,  # noqa: E402
                                SearchContext, SearchState, default_standing_for, search,
                                search_facets, standing_options_for)
from app.channel_search_rows import build_rows  # noqa: E402
from app.database import AutoRule, Channel, SearchIndexState  # noqa: E402
from tests.support.seed import stream_of as _pc_of
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.search import only_hiding, shown_on_id  # noqa: E402


class _Case(unittest.TestCase):
    """Two accounts on one provider carry stream 7 under different names and categories;
    `alpha` also carries stream 9 alone. The fold keeps alpha's row of stream 7."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        now = datetime.utcnow()
        self.alpha = seed.make_account(name='alpha', last_sync_at=now)
        self.bravo = seed.make_account(name='bravo', last_sync_at=now)
        db.session.commit()
        links.create_provider('Northwind', [self.alpha.id, self.bravo.id])
        db.session.expire_all()
        self.lead = self._channel(self.alpha, 7, 'Sports One', 'Sports', health_score=90.0)
        self.copy = self._channel(self.bravo, 7, 'Arena Uno', 'Deportes', health_score=10.0)
        self.solo = self._channel(self.alpha, 9, 'News 24', 'News', health_score=50.0)
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.lead.provider_channel_id, self.copy.provider_channel_id)
        self.assertFalse(self.lead.is_duplicate_loser)
        self.game = seed.make_epg_entry(self.lead, title='Cup Final', offset_minutes=60)
        self.later = seed.make_epg_entry(self.lead, title='Cup Replay', offset_minutes=300)
        self.news = seed.make_epg_entry(self.solo, title='Evening News', offset_minutes=60)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _channel(self, account, sid, name, category, **kw):
        ch = seed.make_channel(account, name=name, category_name=category,
                               last_seen_at=datetime.utcnow(), **kw)
        ch.stream_url = ch.raw_stream_url = f'http://{account.name}.example/live/u/p/{sid}.ts'
        ch.provider_stream_id = str(sid)
        return ch

    def titles(self, **kw):
        kw.setdefault('standing', only_hiding())
        kw.setdefault('facets', ())
        return sorted(r.title for r in search(SearchState(grain=GRAIN_AIRINGS, **kw),
                                              SearchContext.build()).rows)


class OneShowingPerStreamTests(_Case):

    def test_two_carriers_are_one_showing_on_the_copy_the_fold_keeps(self):
        state = SearchState(grain=GRAIN_AIRINGS, standing=only_hiding(), facets=())
        ctx = SearchContext.build()
        result = search(state, ctx)
        self.assertEqual(sorted(r.title for r in result.rows),
                         ['Cup Final', 'Cup Replay', 'Evening News'])
        final = next(r for r in result.rows if r.title == 'Cup Final')
        self.assertEqual(shown_on_id(final), self.lead.id)
        self.assertEqual(result.total, 3)
        self.assertEqual(result.channels_matched, 2)
        row = next(r for r in build_rows(result, state, ctx) if r['title'] == 'Cup Final')
        self.assertEqual(row['channel']['name'], 'Sports One')
        self.assertEqual(sorted(c['name'] for c in row['channel']['stream']['carriers']),
                         ['Arena Uno', 'Sports One'])

    def test_a_filter_on_the_other_account_finds_it(self):
        bravo = (DimensionFilter('acct', (str(self.bravo.id),)),)
        self.assertEqual(self.titles(filters=bravo), ['Cup Final', 'Cup Replay'])

    def test_excluding_one_account_keeps_a_showing_the_other_carries(self):
        not_alpha = (DimensionFilter('acct', (), (str(self.alpha.id),)),)
        self.assertEqual(self.titles(filters=not_alpha), ['Cup Final', 'Cup Replay'])

    def test_the_other_accounts_category_finds_it(self):
        self.assertEqual(self.titles(filters=(DimensionFilter('cat', ('Deportes',)),)),
                         ['Cup Final', 'Cup Replay'])

    def test_the_other_accounts_name_finds_it(self):
        self.assertEqual(self.titles(q='Arena', fields=('name',)), ['Cup Final', 'Cup Replay'])
        self.assertEqual(self.titles(q='-Arena', fields=('name',)), ['Evening News'])

    def test_filters_about_the_channel_are_asked_of_one_carrier_together(self):
        """bravo's row is filed under Deportes and alpha's under Sports: no one row is on
        bravo AND under Sports, so the pair finds nothing, as it finds no channel on the
        Channels search."""
        both = (DimensionFilter('acct', (str(self.bravo.id),)),
                DimensionFilter('cat', ('Sports',)))
        self.assertEqual(self.titles(filters=both), [])
        names = [r.name for r in search(SearchState(grain=GRAIN_CHANNELS, filters=both,
                                                    standing=only_hiding(), facets=()),
                                        SearchContext.build()).rows]
        self.assertEqual(names, [])

    def test_a_hidden_row_is_not_a_carrier_that_passes(self):
        self.copy.hidden = True
        db.session.commit()
        bravo = (DimensionFilter('acct', (str(self.bravo.id),)),)
        self.assertEqual(self.titles(filters=bravo, standing=only_hiding('showhidden')), [])
        self.assertEqual(self.titles(filters=bravo), ['Cup Final', 'Cup Replay'])
        # The channel itself is still listed: its other row is visible.
        self.assertIn('Cup Final', self.titles(standing=only_hiding('showhidden')))

    def test_a_hidden_rows_name_finds_nothing_while_hidden_channels_are_out(self):
        """The typed words are asked of a carrier the search could list: bravo's hidden row
        is the only one named Arena, so the name finds no showing while Show hidden channels
        is off, and finds them again when it is on."""
        self.copy.hidden = True
        db.session.commit()
        hiding = only_hiding('showhidden')
        self.assertEqual(self.titles(q='Arena', fields=('name',), standing=hiding), [])
        self.assertEqual(self.titles(q='Arena', fields=('name',)), ['Cup Final', 'Cup Replay'])
        self.assertEqual(self.titles(q='-Arena', fields=('name',), standing=hiding),
                         ['Cup Final', 'Cup Replay', 'Evening News'])

    def test_text_and_a_filter_are_asked_of_one_carrier_as_on_the_channels_search(self):
        """Arena is bravo's name for the stream; a search filtered to alpha does not find
        the channel by it on the Channels search, so it finds no showing here either. The
        program's own title is the showing's, whichever row is filtered to."""
        for account, found in ((self.alpha, []), (self.bravo, ['Cup Final', 'Cup Replay'])):
            only = (DimensionFilter('acct', (str(account.id),)),)
            with self.subTest(account=account.name):
                self.assertEqual(self.titles(q='Arena', fields=('name',), filters=only),
                                 found)
                names = [r.name for r in search(
                    SearchState(grain=GRAIN_CHANNELS, q='Arena', fields=('name',),
                                filters=only, standing=only_hiding(), facets=()),
                    SearchContext.build()).rows]
                self.assertEqual(bool(names), bool(found))
        alpha = (DimensionFilter('acct', (str(self.alpha.id),)),)
        self.assertEqual(self.titles(q='Final', fields=('epg-title',), filters=alpha),
                         ['Cup Final'])

    def test_one_row_per_channel_is_one_per_stream(self):
        self.assertEqual(self.titles(standing=only_hiding('firstonly')),
                         ['Cup Final', 'Evening News'])

    def test_a_showing_matched_to_a_game_on_another_accounts_row_is_found(self):
        """A sports match names the channel ROW it was matched on; the listing is that
        row's provider channel's."""
        from app.database import SportsEvent, SportsLeague, SportsMatch
        league = SportsLeague(tsdb_id=4400, name='Cup', sport='Soccer')
        db.session.add(league)
        db.session.flush()
        event = SportsEvent(tsdb_id=991, league_id=league.id, name='Final',
                            start_at=self.game.start_time)
        db.session.add(event)
        db.session.flush()
        db.session.add(SportsMatch(
            event_id=event.id, provider_channel_id=_pc_of(self.copy), kind='guide', strength='strong',
            airing='first', title_key='cup final', program_title='Cup Final',
            program_start_time=self.game.start_time, program_stop_time=self.game.stop_time,
            reason='Matched.'))
        db.session.commit()
        self.assertEqual(self.titles(filters=(DimensionFilter('event', ('991',)),)),
                         ['Cup Final'])


class FacetTests(_Case):

    def facets(self, **kw):
        kw.setdefault('standing', only_hiding())
        return search_facets(SearchState(grain=GRAIN_AIRINGS, **kw), SearchContext.build())

    def test_a_showing_counts_under_every_carriers_account_and_category(self):
        facets = self.facets()
        self.assertEqual(facets['acct'], {str(self.alpha.id): 3, str(self.bravo.id): 2})
        self.assertEqual(facets['cat'], {'Sports': 2, 'Deportes': 2, 'News': 1})

    def test_each_count_is_what_picking_the_value_lists(self):
        for filters in ((), (DimensionFilter('cat', ('Deportes',)),),
                        (DimensionFilter('acct', (str(self.bravo.id),)),)):
            facets = self.facets(filters=filters)
            for key in ('acct', 'cat'):
                for value, count in facets[key].items():
                    kept = tuple(f for f in filters if f.key != key)
                    picked = kept + (DimensionFilter(key, (value,)),)
                    with self.subTest(filters=filters, key=key, value=value):
                        self.assertEqual(count, len(self.titles(filters=picked)))

    def test_the_counts_agree_with_typed_text_too(self):
        facets = self.facets(q='Cup', fields=('epg-title',))
        self.assertEqual(facets['acct'], {str(self.alpha.id): 2, str(self.bravo.id): 2})


    def test_a_facet_keeps_its_other_values_when_text_and_its_own_filter_are_on(self):
        """Counted with its own filter off, an account facet drops that filter from the
        typed words too: Arena is on bravo's row, so with alpha picked the list is empty
        and bravo still reads the two showings picking it would list."""
        alpha = (DimensionFilter('acct', (str(self.alpha.id),)),)
        facets = self.facets(q='Arena', fields=('name',), filters=alpha)
        self.assertEqual(facets['acct'], {str(self.bravo.id): 2})

    def test_the_counts_ask_the_standing_options_of_the_row_a_showing_is_shown_on(self):
        """The lead was never tested and bravo's row was. With Show untested off the rows
        (judged on the lead) list neither of the stream's showings, so no account or
        category counts them either, bravo's included."""
        # Written as a bulk statement so the fold's re-rank does not see it: which row
        # leads is the fixture's, and the case is a lead with no score beside a copy with
        # one.
        db.session.execute(Channel.__table__.update().where(Channel.id == self.lead.id)
                           .values(health_score=None))
        db.session.commit()
        db.session.expire_all()
        self.assertFalse(self.lead.is_duplicate_loser)
        self.assertIsNotNone(self.copy.health_score)
        hiding = only_hiding('showuntested')
        self.assertEqual(self.titles(standing=hiding), ['Evening News'])
        facets = self.facets(standing=hiding)
        self.assertEqual(facets['acct'], {str(self.alpha.id): 1})
        self.assertEqual(facets['cat'], {'News': 1})
        for key in ('acct', 'cat'):
            for value, count in facets[key].items():
                picked = (DimensionFilter(key, (value,)),)
                self.assertEqual(count, len(self.titles(filters=picked, standing=hiding)))


class RetiredOptionTests(_Case):

    def test_it_is_an_option_on_neither_grain(self):
        for grain in (GRAIN_CHANNELS, GRAIN_AIRINGS):
            self.assertNotIn('showdup', {s.key for s in standing_options_for(grain)})

    def test_a_search_naming_it_parses_and_lists_the_same_rows(self):
        base = [('grain', GRAIN_AIRINGS)] + [('standing', k) for k in sorted(only_hiding())]
        named = SearchState.from_params(MultiDict(base + [('standing', 'showdup')]))
        plain = SearchState.from_params(MultiDict(base))
        self.assertEqual(named.standing, plain.standing)
        ctx = SearchContext.build()
        self.assertEqual([r.id for r in search(named, ctx).rows],
                         [r.id for r in search(plain, ctx).rows])
        self.assertNotIn('showdup', urlencode(named.to_params(explicit=True)))

    def test_a_default_search_is_never_written_with_it(self):
        state = SearchState(grain=GRAIN_AIRINGS, standing=default_standing_for(GRAIN_AIRINGS))
        self.assertNotIn('showdup', urlencode(state.to_params(explicit=True)))

    def test_the_endpoint_still_refuses_a_key_it_never_knew(self):
        resp = self.t.client.get('/api/channels/search?grain=airings&standing=nosuchkey')
        self.assertEqual(resp.status_code, 400)
        resp = self.t.client.get('/api/channels/search?grain=airings&standing=showdup')
        self.assertEqual(resp.status_code, 200)


class MigrationTests(_Case):

    def _raw(self):
        conn = db.engine.raw_connection()
        self.addCleanup(conn.close)
        return conn, conn.cursor()

    def _rule(self, params):
        rule = AutoRule(name='r', search_params=params)
        db.session.add(rule)
        db.session.commit()
        return rule.id

    def test_a_stored_rule_loses_the_key_and_nothing_else(self):
        with_key = self._rule('q=Cup&in=epg-title&standing=grpdedup&standing=showdup'
                              '&standing=shownoepg&grain=airings')
        only_key = self._rule('q=Cup&standing=showdup&grain=airings')
        without = self._rule('q=Cup&in=epg-title&standing=grpdedup&grain=airings')
        revision = db.session.get(AutoRule, with_key).revision
        conn, cur = self._raw()
        M._m180_rule_spellings(conn, cur)
        M._m180_rule_spellings(conn, cur)
        db.session.expire_all()
        self.assertEqual(db.session.get(AutoRule, with_key).search_params,
                         'q=Cup&in=epg-title&standing=grpdedup&standing=shownoepg&grain=airings')
        # Absent would mean "the defaults", which is a different search.
        self.assertEqual(db.session.get(AutoRule, only_key).search_params,
                         'q=Cup&grain=airings&standing=')
        self.assertEqual(db.session.get(AutoRule, without).search_params,
                         'q=Cup&in=epg-title&standing=grpdedup&grain=airings')
        self.assertEqual(db.session.get(AutoRule, with_key).revision, revision)
        before = SearchState.from_params(MultiDict(
            [('q', 'Cup'), ('standing', 'showdup'), ('grain', 'airings')]))
        after = SearchState.from_params(MultiDict(
            [('q', 'Cup'), ('grain', 'airings'), ('standing', '')]))
        self.assertEqual(before.standing, after.standing)

    def test_the_program_index_is_made_again_keyed_on_the_provider_channel(self):
        SI.rebuild_search_indexes('test')
        self.assertTrue(SI.search_index_readiness(SI.SEARCH_INDEX_PROGRAMS)[0])
        conn, cur = self._raw()
        cur.execute('DROP TABLE chan_prog_fts')
        cur.execute('DROP TABLE chan_prog')
        cur.execute('CREATE TABLE chan_prog (id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, '
                    'title TEXT, sub_title TEXT, description TEXT)')
        cur.execute("INSERT INTO chan_prog (channel_id, title) VALUES (1, 'Old row')")
        cur.execute("CREATE VIRTUAL TABLE chan_prog_fts USING fts5(title, sub_title, description, "
                    "content='chan_prog', content_rowid='id', tokenize='trigram')")
        conn.commit()
        M._m180_program_index(conn, cur)
        cols = [r[1] for r in cur.execute('PRAGMA table_info(chan_prog)').fetchall()]
        self.assertIn('provider_channel_id', cols)
        self.assertNotIn('channel_id', cols)
        self.assertEqual(cur.execute('SELECT COUNT(*) FROM chan_prog').fetchone()[0], 0)
        db.session.expire_all()
        ready, _why = SI.search_index_readiness(SI.SEARCH_INDEX_PROGRAMS)
        self.assertFalse(ready, 'an emptied index must read as stale until it is rebuilt')
        # The search still answers, from the unindexed path.
        self.assertEqual(self.titles(q='Cup', fields=('epg-title',)), ['Cup Final', 'Cup Replay'])
        # The janitor's own rebuild repairs it; a second run of the step changes nothing.
        self.assertTrue(SI.rebuild_search_indexes('test', names=(SI.SEARCH_INDEX_PROGRAMS,),
                                                  only_changes=True)[SI.SEARCH_INDEX_PROGRAMS])
        M._m180_program_index(conn, cur)
        db.session.expire_all()
        self.assertTrue(SI.search_index_readiness(SI.SEARCH_INDEX_PROGRAMS)[0])
        state = SearchIndexState.query.filter_by(name=SI.SEARCH_INDEX_PROGRAMS).one()
        self.assertEqual(state.row_count, 3)


class ProgramIndexTests(_Case):

    def test_a_streams_program_is_indexed_once_under_its_provider_channel(self):
        SI.rebuild_search_indexes('test')
        rows = sorted(db.session.execute(text(
            'SELECT provider_channel_id, title FROM chan_prog')).fetchall())
        self.assertEqual(rows, sorted([
            (self.lead.provider_channel_id, 'Cup Final'),
            (self.lead.provider_channel_id, 'Cup Replay'),
            (self.solo.provider_channel_id, 'Evening News')]))

    def test_the_indexed_search_finds_the_showing_through_either_row(self):
        SI.rebuild_search_indexes('test')
        self.assertEqual(self.titles(q='Final', fields=('epg-title',),
                                     standing=only_hiding('showpast')), ['Cup Final'])
        # The Channels search asks about what is on now; the program index answers "airs
        # something matching" for every row of the stream (search_index._fts_predicate).
        found = Channel.query.filter(SI._fts_predicate('Final', ('title',))).all()
        self.assertEqual(sorted(c.name for c in found), ['Arena Uno', 'Sports One'])


if __name__ == '__main__':
    unittest.main()
