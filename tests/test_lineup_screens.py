"""The lineup screens (mockup 101, dev/changelog/2051, DESIGN-provider-lineups.md 7.3, 7.4).

  - ViewTests: provider_lineups_view's rows, counts, categories, search and a category's
    channels, read from the rows held.
  - SettingTests: "Show channels not on your accounts" is stored the way it reads
    (migration 186 turns each stored answer around once, so it reads the same).
  - PageTests: the provider card, the account page, a lineup's page and a category's page
    render what the rows hold, and the delete dialogs and the Jobs page name a lineup.

Runs against a throwaway app - never the live dvr.db. No network.
  python3 -m unittest tests.test_lineup_screens
"""
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app import migrations  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app import provider_lineups_view as view  # noqa: E402
from app.database import (EPG_SOURCE_URL, LINEUP_REFRESH_FAILED, LINEUP_REFRESH_OK,  # noqa: E402
                          LINEUP_REFRESH_REFUSED, EpgSource, Provider,
                          ProviderLineupEntry)
from tests.support.lineups import LineupCase, line  # noqa: E402
from tests.support.seed import make_epg_source  # noqa: E402


class ViewTests(LineupCase):

    def test_an_owner_card_counts_from_the_rows_held(self):
        """A lineup's row counts channels (streams), never lines: the divider is apart and a
        stream listed twice is one channel."""
        lu = self.seeded()
        card = view.owner_card(self.owner)
        rows = card['rows']
        self.assertEqual([r['own'] for r in rows], [False, True])
        r = rows[0]
        self.assertEqual((r['id'], r['state'], r['channels'], r['carried'], r['uncarried'],
                          r['dividers'], r['categories'], r['hidden'], r['set_by_hand']),
                         (lu.id, view.STATE_OK, 4, 3, 1, 1, 3, 1, 1))
        self.assertEqual((r['place'], r['first'], r['last']), (1, True, False))
        self.assertTrue(card['in_force'])
        # Stream 14 is on alpha and in no lineup.
        self.assertEqual(card['outside'], 1)
        self.assertEqual(card['switches'], {pl.SWITCH_SHOW_OUTSIDE: False,
                                            pl.SWITCH_SHOW_UNCARRIED: False})

    def test_a_lineup_with_nothing_on_the_accounts_says_so(self):
        self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(99, 'Elsewhere')])
        r = view.owner_card(self.owner)['lineups'][0]
        self.assertTrue(r['no_match'])
        self.assertEqual(r['id'], lu.id)

    def test_states_are_named(self):
        lu = self.lineup()
        # Never refreshed: fetching only while a refresh runs, else waiting for one.
        self.assertEqual(view.lineup_state(lu, frozenset()), view.STATE_WAITING)
        self.assertEqual(view.lineup_state(lu, frozenset({lu.id})), view.STATE_NEW)
        lu.last_status, lu.last_success_at = LINEUP_REFRESH_OK, self.now
        self.assertEqual(view.lineup_state(lu, frozenset({lu.id})), view.STATE_REFRESHING)
        self.assertEqual(view.lineup_state(lu, frozenset()), view.STATE_OK)
        lu.last_status = LINEUP_REFRESH_FAILED
        self.assertEqual(view.lineup_state(lu, frozenset()), view.STATE_FAILED)
        lu.last_status = LINEUP_REFRESH_REFUSED
        self.assertEqual(view.lineup_state(lu, frozenset()), view.STATE_REFUSED)
        lu.enabled = False
        self.assertEqual(view.lineup_state(lu, frozenset()), view.STATE_OFF)

    def test_categories_in_the_lineups_order(self):
        lu = self.seeded()
        cats = view.categories(lu.id)
        self.assertEqual([c['name'] for c in cats], ['News', 'Sports', 'Kids'])
        sports = cats[1]
        self.assertEqual((sports['channels'], sports['carried'], sports['uncarried'],
                          sports['dividers'], sports['hidden']), (3, 2, 1, 1, 0))
        self.assertEqual(cats[2]['hidden'], 1)
        self.assertEqual(view.multi_category_count(lu.id), 1)

    def test_find_lists_by_category_and_leaves_hidden_out(self):
        lu = self.seeded()
        found = view.find(lu.id, 'one', 'all')
        self.assertEqual([c['category'] for c in found], ['News', 'Sports'])
        self.assertEqual([h['name'] for h in found[1]['hits']], ['News One (Sports)'])
        self.assertEqual(view.find(lu.id, 'kids', 'all'), [])
        hidden = view.find(lu.id, '', 'hidden')
        self.assertEqual([(c['category'], [h['name'] for h in c['hits']]) for c in hidden],
                         [('Kids', ['Kids'])])
        unc = view.find(lu.id, '', 'uncarried')
        self.assertEqual([h['name'] for c in unc for h in c['hits']], ['Sports Three'])
        with self.assertRaises(ValueError):
            view.find(lu.id, '', 'nope')

    def test_a_categorys_channels(self):
        lu = self.seeded()
        cat = view.category_page(lu, 'Sports')
        self.assertEqual((cat['channels'], cat['uncarried'], cat['dividers'], cat['hidden']),
                         (3, 1, 1, 0))
        by_name = {e['name']: e for e in cat['entries']}
        self.assertEqual(by_name['### SPORTS ###']['state'], pl.ENTRY_NO_ID)
        self.assertEqual(by_name['News One (Sports)']['also'], ['News'])
        self.assertEqual(sorted(by_name['Sports Two']['accounts']),
                         sorted([self.alpha.id, self.bravo.id]))
        self.assertEqual(by_name['Sports Three']['accounts'], [])
        self.assertTrue(by_name['Sports Three']['url'].startswith('/channels/provider/'))
        self.assertTrue(by_name['Sports Two']['url'].startswith('/channels/'))
        self.assertIsNone(view.category_page(lu, 'Movies'))

    def test_a_line_carries_its_tags_as_written(self):
        self.assertEqual(view.line_tags(None), [])
        self.assertEqual(view.line_tags('not json'), [])
        self.assertEqual(view.line_tags('["a"]'), [])
        self.assertEqual(view.line_tags('{"b": "2", "a": "", "c": null}'),
                         [['a', ''], ['b', '2'], ['c', '']])
        lu = self.seeded()
        entry = ProviderLineupEntry.query.filter_by(lineup_id=lu.id, name='Sports Two').one()
        entry.tags = '{"dsx-slot": "epl-7"}'
        db.session.commit()
        by_name = {e['name']: e for e in view.category_page(lu, 'Sports')['entries']}
        self.assertEqual(by_name['Sports Two']['tags'], [['dsx-slot', 'epl-7']])
        self.assertEqual(by_name['Sports Three']['tags'], [])

    def test_every_state_draws_its_own_chip(self):
        """A state the chip macro has no branch for would draw nothing, in silence."""
        macro = self.t.app.jinja_env.get_template('_provider_lineups.html').module.state_chip
        drawn = {}
        for name, value in view.STATES.items():
            html = str(macro({'state': value, 'refreshed_at': None, 'last_error': None}))
            self.assertIn('class="badge', html, name)
            drawn[value] = html
        self.assertEqual(len(set(drawn.values())), len(view.STATES))

    def test_a_typed_wildcard_is_text(self):
        lu = self.lineup()
        self.store(lu, [line(1, 'A_B One'), line(2, 'AxB Two'), line(3, '100% Sport')])
        self.assertEqual([h['name'] for c in view.find(lu.id, 'a_b', 'all') for h in c['hits']],
                         ['A_B One'])
        self.assertEqual([h['name'] for c in view.find(lu.id, '0%', 'all') for h in c['hits']],
                         ['100% Sport'])

    def test_find_lists_at_most_ten_a_category_and_counts_them_all(self):
        lu = self.lineup()
        self.store(lu, [line(i, f'Ch {i}', 'Big') for i in range(25)]
                   + [line(100, 'Lone', 'Small')])
        found = view.find(lu.id, '', 'all')
        self.assertEqual([(c['category'], c['total'], len(c['hits'])) for c in found],
                         [('Big', 25, 10), ('Small', 1, 1)])
        self.assertEqual(found[0]['hits'][0]['name'], 'Ch 0')

    def test_every_event_kind_has_an_activity_chip(self):
        self.assertEqual(set(view.ACTIVITY_OF_KIND), set(pl.EVENT_KINDS))
        self.assertTrue(set(view.ACTIVITY_OF_KIND.values())
                        <= {k for k, _l, _t in view.ACTIVITY_CHIPS})


class SettingTests(LineupCase):

    def test_the_switch_is_stored_as_it_reads(self):
        self.assertFalse(db.session.get(Provider, self.northwind.id).show_uncarried)
        res = self.client.post(f'/api/providers/{self.northwind.id}/listing-switches',
                               json={'switch': 'show_uncarried', 'value': True})
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertIn('Show channels not on your accounts', res.get_json()['message'])
        db.session.expire_all()
        self.assertTrue(db.session.get(Provider, self.northwind.id).show_uncarried)
        res = self.client.post(f'/api/providers/{self.northwind.id}/listing-switches',
                               json={'switch': 'hide_uncarried', 'value': True})
        self.assertEqual(res.status_code, 400)

    def test_shown_uncarried_reaches_the_list_rules(self):
        """Off (the default), a provider's accounts leave out what no account carries; on,
        they do not."""
        self.seeded()
        rules = pl.list_rules()
        self.assertIn(self.alpha.id, rules.uncarried_account_ids)
        p = db.session.get(Provider, self.northwind.id)
        pl.set_switch(self.owner, pl.SWITCH_SHOW_UNCARRIED, True)
        db.session.commit()
        self.assertTrue(p.show_uncarried)
        self.assertNotIn(self.alpha.id, pl.list_rules().uncarried_account_ids)

    def test_migration_186_turns_each_answer_around_once(self):
        path = os.path.join(self.t._tmpdir, 'm186.db')
        conn = sqlite3.connect(path)
        cur = conn.cursor()
        cur.execute('CREATE TABLE providers (id INTEGER PRIMARY KEY, name TEXT, '
                    'hide_uncarried BOOLEAN NOT NULL DEFAULT 1)')
        cur.executemany('INSERT INTO providers VALUES (?, ?, ?)',
                        [(1, 'hides', 1), (2, 'shows', 0)])
        conn.commit()
        migrations._m186_show_uncarried(conn, cur)
        migrations._m186_show_uncarried(conn, cur)
        cols = {r[1] for r in cur.execute('PRAGMA table_info(providers)')}
        self.assertNotIn('hide_uncarried', cols)
        self.assertEqual(dict(cur.execute('SELECT name, show_uncarried FROM providers')),
                         {'hides': 0, 'shows': 1})
        conn.close()

    def test_migration_186_resumed_after_the_column_was_added(self):
        """A run stopped after the new column went in recomputes it from the old one."""
        path = os.path.join(self.t._tmpdir, 'm186b.db')
        conn = sqlite3.connect(path)
        cur = conn.cursor()
        cur.execute('CREATE TABLE providers (id INTEGER PRIMARY KEY, name TEXT, '
                    'hide_uncarried BOOLEAN NOT NULL DEFAULT 1, '
                    'show_uncarried BOOLEAN NOT NULL DEFAULT 0)')
        cur.execute("INSERT INTO providers VALUES (1, 'shows', 0, 0)")
        conn.commit()
        with self.assertLogs('app.migrations', 'WARNING') as logs:
            migrations._m186_show_uncarried(conn, cur)
        self.assertIn('Migration 186 resumed', logs.output[0])
        self.assertEqual(cur.execute('SELECT show_uncarried FROM providers').fetchone()[0], 1)
        conn.close()


class PageTests(LineupCase):

    def test_the_provider_card_draws_its_lineups(self):
        lu = self.seeded()
        html = self.client.get('/accounts').get_data(as_text=True)
        self.assertIn(f'id="provider-{self.northwind.id}-lineups"', html)
        self.assertIn(f'data-lineup-id="{lu.id}"', html)
        self.assertIn(f'href="/accounts/lineups/{lu.id}"', html)
        self.assertIn("Your accounts&#39; own channel lists", html)
        self.assertIn('1 channel is in no lineup.', html)
        self.assertIn('data-act="lu-settings"', html)
        self.assertIn('data-act="lu-use"', html)
        self.assertNotIn('secret-token', html)

    def test_a_lineups_count_of_channels_not_carried_opens_it_on_them(self):
        """The row's "N not" links to the lineup's page with its Not-on chip on
        (dev/changelog/2230); a lineup every channel of which is carried has no link."""
        lu = self.seeded()
        html = self.client.get('/accounts').get_data(as_text=True)
        self.assertIn(f'href="/accounts/lineups/{lu.id}?show=uncarried"', html)
        page = self.client.get(f'/accounts/lineups/{lu.id}?show=uncarried')
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-lu-chip="uncarried"', page.get_data(as_text=True))
        pl.store_lines(lu, [line(10, 'News One', 'News')], force=True)
        db.session.commit()
        db.session.expire_all()
        self.assertNotIn('?show=uncarried', self.client.get('/accounts').get_data(as_text=True))

    def test_a_category_offers_to_hide_it_in_one_step(self):
        """"Hide this category..." opens the hide rules page with the rule filled in, for
        every account on a provider's lineup and for the account on its own
        (dev/changelog/2233)."""
        lu = self.seeded()
        html = self.client.get(f'/accounts/lineups/{lu.id}/category?name=Sports').get_data(
            as_text=True)
        self.assertIn('Hide this category...', html)
        self.assertIn('href="/channels/hide-rules?new=category_exact&amp;pattern=Sports"', html)
        own = self.lineup('Own list', owner=pl.account_owner(self.solo.id))
        self.store(own, [line(20, 'Solo Twenty', 'A & B')])
        html = self.client.get(f'/accounts/lineups/{own.id}/category?name=A+%26+B').get_data(
            as_text=True)
        self.assertIn('href="/channels/hide-rules?new=category_exact&amp;pattern=A+%26+B'
                      f'&amp;account={self.solo.id}"', html)

    def test_the_hide_rules_page_takes_a_rule_in_its_address(self):
        self.seeded()

        def prefill(query):
            html = self.client.get('/channels/hide-rules' + query).get_data(as_text=True)
            return html.split('prefill: ', 1)[1].split(',\n', 1)[0]
        self.assertEqual(json.loads(prefill('?new=category_exact&pattern=A+%26+B')),
                         {'target': 'category_exact', 'pattern': 'A & B', 'account_id': None})
        self.assertEqual(
            json.loads(prefill(f'?new=name_glob&pattern=*x*&account={self.solo.id}')),
            {'target': 'name_glob', 'pattern': '*x*', 'account_id': self.solo.id})
        for query in ('', '?new=nonsense&pattern=x', '?new=category_exact',
                      '?new=category_exact&pattern=x&account=999999',
                      '?new=category_exact&pattern=x&account=abc',
                      '?new=category_exact&pattern=x&account='):
            self.assertEqual(prefill(query), 'null', query)

    def test_a_rules_preview_counts_the_lineup_lines_it_would_hide(self):
        """A category only a lineup has matches no channel row and still hides its lines."""
        from app import channel_hiding
        self.seeded()
        whole = channel_hiding.preview('category_exact', 'Sports', None)
        self.assertEqual(whole['matched'], 0)
        self.assertEqual(whole['lineups'], {'lines': 3, 'channels': 3, 'lineups': ['Curated']})
        self.assertEqual(channel_hiding.preview('category_glob', 'Sp*', None)['lineups']['lines'], 3)
        self.assertEqual(channel_hiding.preview('name_glob', 'News One*', None)['lineups'],
                         {'lines': 2, 'channels': 1, 'lineups': ['Curated']})
        # A rule for one account reads no provider's lineup, and a line hidden already (Kids,
        # by hand) is not counted again.
        self.assertEqual(channel_hiding.preview('category_exact', 'Sports', self.alpha.id)['lineups'],
                         {'lines': 0, 'channels': 0, 'lineups': []})
        self.assertEqual(channel_hiding.preview('category_exact', 'Kids', None)['lineups']['lines'], 0)

    def test_a_provider_left_with_one_account_keeps_its_card(self):
        """The card is the only place a provider's lineups and settings are."""
        from app.routes.providers import providers_section
        from app.database import Account
        section = providers_section([db.session.get(Account, self.alpha.id)])
        self.assertIsNotNone(section)
        self.assertEqual([p['name'] for p in section['providers']], ['Northwind'])

    def test_refresh_now_says_refreshing_before_its_thread_runs(self):
        """The page the request redraws must not still say OK or Failed."""
        from unittest import mock
        lu = self.seeded()
        with mock.patch('app.provider_lineups.threading.Thread') as thread:
            started, _msg = pl.start_refresh(self.t.app, lu.id)
        self.assertTrue(started)
        thread.return_value.start.assert_called_once()
        self.addCleanup(lambda: pl._refreshing.discard(lu.id))
        from app import admission
        self.addCleanup(admission.reset_for_tests)
        self.assertIn(lu.id, pl.refreshing_ids())
        html = self.client.get(f'/accounts/lineups/{lu.id}').get_data(as_text=True)
        self.assertIn('Refreshing now', html)
        self.assertRegex(html, r'id="lu-page"[^>]* data-lu-busy')

    def test_a_lineup_never_fetched_and_not_running_says_so(self):
        lu = self.lineup()
        html = self.client.get(f'/accounts/lineups/{lu.id}').get_data(as_text=True)
        self.assertIn('Not fetched yet', html)
        self.assertNotIn('Fetching it for the first time', html)
        self.assertNotIn('data-lu-busy', html)

    def test_a_provider_with_no_lineup_offers_one(self):
        html = self.client.get('/accounts').get_data(as_text=True)
        self.assertIn('No lineups', html)
        self.assertIn('data-act="lu-add"', html)

    def test_an_account_on_no_provider_keeps_its_lineups(self):
        self.channel(self.solo, 50)
        self.fold()
        lu = self.lineup('Solo list', owner=pl.account_owner(self.solo.id))
        self.store(lu, [line(50, 'Fifty', 'News')])
        html = self.client.get(f'/accounts/{self.solo.id}').get_data(as_text=True)
        self.assertIn('id="acct-lineups"', html)
        self.assertIn(f'data-lineup-id="{lu.id}"', html)
        self.assertIn("solo&#39;s own channel list", html)
        self.assertIn('js/provider-lineups.js', html)

    def test_an_account_on_a_provider_names_its_providers_lineups(self):
        self.seeded()
        html = self.client.get(f'/accounts/{self.alpha.id}').get_data(as_text=True)
        self.assertIn("Northwind's lineup Curated names this account's channels.", html)
        self.assertNotIn('data-lineup-id=', html)

    def test_a_lineups_page(self):
        lu = self.seeded()
        res = self.client.get(f'/accounts/lineups/{lu.id}')
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        for want in ('id="lu-tabs"', 'data-tab-panel="channels"', 'data-tab-panel="activity"',
                     'data-tab-panel="settings"', 'id="lu-catlist"', 'Lineup on Northwind',
                     'href="/accounts/lineups/%d/category?name=Sports"' % lu.id,
                     '1 not on your accounts'):
            self.assertIn(want, html)
        self.assertNotIn('secret-token', html)
        res = self.client.get(f'/accounts/lineups/{lu.id}?tab=activity')
        self.assertIn('Lineup &#34;Curated&#34; refreshed.', res.get_data(as_text=True))
        self.assertEqual(self.client.get('/accounts/lineups/999').status_code, 404)

    def test_a_categorys_page(self):
        lu = self.seeded()
        res = self.client.get(f'/accounts/lineups/{lu.id}/category?name=Sports')
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="lu-cat-boot"', html)
        self.assertIn('Sports Three', html)
        self.assertIn('1 is not on your accounts, so nothing plays it.', html)
        res = self.client.get(f'/accounts/lineups/{lu.id}/category?name=Movies')
        self.assertEqual(res.status_code, 302)

    def test_the_find_api(self):
        lu = self.seeded()
        res = self.client.get(f'/api/provider-lineups/{lu.id}/find?q=two&chip=all').get_json()
        self.assertEqual([c['category'] for c in res['categories']], ['Sports'])
        self.assertEqual(self.client.get(
            f'/api/provider-lineups/{lu.id}/find?chip=bad').status_code, 400)

    def test_the_delete_dialogs_name_the_lineups(self):
        self.lineup('Solo list', owner=pl.account_owner(self.solo.id))
        res = self.client.get(f'/api/accounts/{self.solo.id}/epg-readers').get_json()
        self.assertEqual(res['lineups'], ['Solo list'])
        self.lineup()
        res = self.client.get(f'/api/providers/{self.northwind.id}/delete-preview').get_json()
        self.assertEqual(res['lineups'], ['Curated'])

    def test_a_guide_choice_is_one_the_owner_owns(self):
        src = EpgSource(kind=EPG_SOURCE_URL, name='Curated guide', url='https://g.example/x.xml',
                        owner_provider_id=self.northwind.id)
        db.session.add(src)
        other = make_epg_source(account=self.alpha, name='Alpha guide')
        db.session.commit()
        card = view.owner_card(self.owner)
        self.assertEqual([s['id'] for s in card['sources']], [src.id])
        self.assertNotIn(other.id, [s['id'] for s in card['sources']])

    def test_a_categorys_sentence_counts_hidden_channels_no_account_carries(self):
        """The chip lists shown channels only; the sentence over the table says how many of
        the category no account carries, hidden or not."""
        lu = self.seeded()
        three = ProviderLineupEntry.query.filter_by(lineup_id=lu.id, name='Sports Three').one()
        pl.set_entry_hidden_override(three, True)
        db.session.commit()
        cat = view.category_page(db.session.get(type(lu), lu.id), 'Sports')
        self.assertEqual((cat['uncarried'], cat['not_carried']), (0, 1))
        html = self.client.get(f'/accounts/lineups/{lu.id}/category?name=Sports') \
            .get_data(as_text=True)
        self.assertIn('1 is not on your accounts, so nothing plays it.', html)
        self.assertNotIn('All of them are on your accounts', html)

    def test_the_jobs_page_opens_a_lineups_refresh(self):
        from unittest import mock
        from app import scheduler as scheduler_mod
        from app.routes.jobs import _build_job_list
        from tests.support.scheduler_fakes import FakeJob, fake_scheduler
        lu = self.lineup()
        jobs = [FakeJob(f'provider_lineup_refresh_{lu.id}', self.now),
                FakeJob('provider_lineup_refresh_99999', self.now)]
        with mock.patch.object(scheduler_mod, 'get_scheduler', return_value=fake_scheduler(jobs)):
            items = {i['id']: i for i in _build_job_list()}
        item = items[f'provider_lineup_refresh_{lu.id}']
        self.assertEqual((item['edit_url'], item['edit_label']),
                         (f'/accounts/lineups/{lu.id}', 'Open the lineup'))
        self.assertIsNone(items['provider_lineup_refresh_99999']['edit_url'])
