"""Tier 0 - the EPG Manager page (dev/changelog/1822), driven in a real DOM.

The page is a shell: everything below its About text is drawn by
static/js/epg-manager-page.js from the /api/epg-manager/ routes, so none of it is visible in a
response body. tests/support/epg_manager_page.mjs loads the page the Flask app rendered,
answers every GET with what the app really answered for a seeded account, runs the shipped
scripts and reports; every assertion lives here.

What it cannot cover: jsdom computes no layout, so whether six columns fit, the sticky tab
strip and the selection bar's stickiness are browser work.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_epg_manager_page_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.guide import pc  # noqa: E402
from app import db  # noqa: E402
from app import epg_similarity as es  # noqa: E402
from app.database import (EPGEntry, Provider, EpgAlternateEntry, EpgFinding, EpgScan,  # noqa: E402
                          EpgSource, EpgSourceChannel, EpgSourceSubscription,
                          EPG_FINDING_BETTER_SOURCE, EPG_FINDING_NAME_MATCHES,
                          EPG_FINDING_SHARED_ID, EPG_SCAN_RUNNING)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'epg_manager_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='epg_manager_js_')
    try:
        client = t.app.test_client()
        acc = seed.make_account(name='Alpha')
        first = seed.make_epg_source(acc, name='First file')
        second = EpgSource(kind='url', owner_account_id=acc.id, name='Second file',
                           url='http://second.test/epg.xml')
        db.session.add(second)
        db.session.flush()
        db.session.add(EpgSourceSubscription(source_id=second.id, account_id=acc.id, priority=2))
        # A second account on the same IPTV provider reads the first file too, and a third reads
        # none: the list of accounts has a provider band with two rows, a row with nothing to
        # compare and, in its other band, an account on no provider.
        beta = seed.make_account(name='Beta')
        gamma = seed.make_account(name='Gamma')
        strong = Provider(name='Strong')
        db.session.add(strong)
        db.session.flush()
        acc.provider_id = strong.id
        beta.provider_id = strong.id
        db.session.add(EpgSourceSubscription(source_id=first.id, account_id=beta.id, priority=1))
        news = seed.make_channel(acc, name='News', epg_channel_id='news', epg_source_id=first.id)
        film = seed.make_channel(acc, name='Film', epg_channel_id='film', epg_source_id=first.id)
        now = datetime.utcnow().replace(second=0, microsecond=0)
        for src, days in ((first, 2), (second, 5)):
            for xml_id in ('news', 'film'):
                db.session.add(EpgSourceChannel(
                    source_id=src.id, xml_id=xml_id, entry_count=40, distinct_titles=12,
                    horizon_until=now + timedelta(days=days), described=30, subtitled=10,
                    categorized=5, rated=0, flagged=2, doubled=0))
        for h in range(6):
            start = now + timedelta(hours=h + 1)
            db.session.add(EPGEntry(provider_channel_id=pc(news), source_id=first.id, title=f'Show {h}',
                                    description='About it.', start_time=start,
                                    stop_time=start + timedelta(hours=1)))
            db.session.add(EpgAlternateEntry(provider_channel_id=pc(news), source_id=second.id,
                                             title=f'Show {h}', start_time=start,
                                             stop_time=start + timedelta(hours=1)))
            db.session.add(EPGEntry(provider_channel_id=pc(film), source_id=first.id, title=f'Show {h}',
                                    description='About it.', start_time=start,
                                    stop_time=start + timedelta(hours=1)))
        db.session.add(EpgFinding(account_id=acc.id, source_id=second.id,
                                  kind=EPG_FINDING_BETTER_SOURCE, count=1, found_at=now,
                                  detail=json.dumps({'why': {'reach': 1},
                                                     'from': {str(first.id): 1}})))
        db.session.add(EpgFinding(account_id=acc.id, source_id=first.id,
                                  kind=EPG_FINDING_SHARED_ID, subject='TS', count=2, found_at=now,
                                  detail=json.dumps({'name': 'Radio TS', 'channels': 2})))
        db.session.add(EpgFinding(account_id=acc.id, source_id=second.id,
                                  kind=EPG_FINDING_NAME_MATCHES, count=1, found_at=now,
                                  detail=json.dumps({'guided': 0, 'disagree': 0})))
        db.session.commit()
        scan = EpgScan(started_at=now, status=EPG_SCAN_RUNNING)
        db.session.add(scan)
        db.session.commit()
        es._persist(scan.id, es.scan_listings(cfg={}))

        def get(path):
            r = client.get(path)
            assert r.status_code == 200, (path, r.status_code, r.get_data(as_text=True)[:300])
            return r.get_json()

        page_path = f'/epg-manager?account={acc.id}'
        page = client.get(page_path).get_data(as_text=True)
        body = get(f'/api/epg-manager/accounts/{acc.id}')
        # One channel the better-source finding counts, so Use <source> has something to pin:
        # the scorecard's own rule would need agreements a check stores.
        for c in body['scorecard']['channels']:
            if c['channel_id'] == news.id:
                c['better'], c['best'] = 'reach', second.id
        routes = {
            f'/api/epg-manager/accounts/{acc.id}': body,
            f'/api/epg-manager/providers/{strong.id}': get(f'/api/epg-manager/providers/{strong.id}'),
            '/api/epg-manager/scan': get('/api/epg-manager/scan'),
            '/api/epg-manager/similar': get('/api/epg-manager/similar'),
            f'/api/epg-manager/similar?source={first.id}': get(f'/api/epg-manager/similar?source={first.id}'),
            f'/api/epg-manager/channels/{news.id}/listings': get(f'/api/epg-manager/channels/{news.id}/listings'),
            f'/api/epg-manager/channels/{film.id}/listings': get(f'/api/epg-manager/channels/{film.id}/listings'),
        }
        # Accept all asks the review page for exactly the finding's set: its unguided view of
        # this account's channels. Answered only under that query, so any other is a 404.
        picks = f'/api/epg-sources/{second.id}/name-matches?unguided=1&account={acc.id}'
        routes[picks] = {'success': True, 'picks': [{'channel_id': news.id, 'xml_id': 'news'}]}
        from app.epg_sources import OrderPreview, SharedId
        fake = OrderPreview(1, {(first.id, second.id): 2}, 3, 0, 0, 0, 0, 10, 40, 0, 0, 0, 0, 0,
                            0, 0, 0, 0)
        with mock.patch('app.epg_sources.preview_orders', return_value=fake):
            preview = f'/api/accounts/{acc.id}/epg-sources/{second.id}/move-preview?direction=up'
            routes[preview] = get(preview)
        entry = mock.Mock(xml_id='TS', display_names=['Radio TS'])
        from app.epg_sources import ChannelForMatch
        misled = tuple(ChannelForMatch(c.id, c.name, c.account_id, c.epg_channel_id, first.id,
                                       c.provider_channel_id) for c in (news, film))
        with mock.patch('app.routes.epg_manager.shared_ids',
                        return_value=[SharedId(first.id, acc.id, entry, misled, misled, ())]):
            shared = f'/api/epg-manager/accounts/{acc.id}/shared?xml_id=TS'
            routes[shared] = get(shared)
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
            fh.write(page)
        with open(os.path.join(tmp, 'routes.json'), 'w', encoding='utf-8') as fh:
            json.dump(routes, fh)
        with open(os.path.join(tmp, 'meta.json'), 'w', encoding='utf-8') as fh:
            json.dump({'path': page_path}, fh)
        ids = {'beta': beta.id, 'gamma': gamma.id, 'provider': strong.id,
               'account': acc.id, 'first': first.id, 'second': second.id, 'news': news.id,
               'film': film.id}
        proc = subprocess.run(['node', HARNESS, tmp, REPO], capture_output=True, text=True,
                              timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f'harness failed: {proc.stderr[-2000:]}')
        _RESULT = (json.loads(proc.stdout), ids)
        return _RESULT
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        t.cleanup()


@unittest.skipUnless(shutil.which('node') and os.path.isdir(JSDOM), 'node and jsdom are needed')
class EpgManagerPageTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.out, cls.ids = _observe()

    def _clean(self, name):
        got = self.out[name]
        self.assertNotIn('error', got, got.get('error'))
        self.assertEqual(got['errors'], [], f'{name}: {got["errors"]}')
        return got

    def test_with_no_scope_in_the_address_the_page_opens_on_a_list_of_accounts_by_provider(self):
        """Mockup 100 (dev/changelog/2125): two accounts read a source, so the page opens on a
        band-row list of accounts banded by provider, each row with its sources and what is to
        do, and no tabs until an account is opened."""
        got = self._clean('accounts_list')
        first = got['first']
        self.assertEqual([b['name'] for b in first['bands']], ['Strong', 'On no provider'])
        self.assertEqual(first['bands'][0]['act'], "All of Strong's accounts")
        self.assertIsNone(first['bands'][1]['act'])
        rows = {r['name']: r for r in first['rows']}
        self.assertEqual(set(rows), {'Alpha', 'Beta', 'Gamma'})
        self.assertIn('2 EPG sources', rows['Alpha']['sub'])
        self.assertIn('First file, Second file', rows['Alpha']['sub'])
        self.assertEqual(rows['Alpha']['todo'], '3 things to do')
        self.assertEqual(rows['Beta']['todo'], 'Nothing to do')
        self.assertIn('Reads no EPG source', rows['Gamma']['sub'])
        self.assertTrue(rows['Gamma']['dim'])
        self.assertEqual(first['tabs'], 0)
        self.assertFalse(first['scope_bar'])
        # Nothing of the page's own is fetched until an account is opened.
        self.assertEqual([g for g in first['gets'] if '/api/epg-manager' in g], [])

    def test_a_row_opens_its_account_and_every_account_goes_back(self):
        got = self._clean('accounts_list')
        self.assertEqual(got['opened']['tabs'], 4)
        self.assertEqual(got['opened']['every'], 'Every account')
        self.assertIn('account=', got['opened']['url'])
        self.assertFalse(got['opened']['accounts'])
        self.assertTrue(got['back']['accounts'])
        self.assertEqual(got['back']['tabs'], 0)
        self.assertNotIn('account=', got['back']['url'])

    def test_an_account_reading_no_source_says_so_and_stays_on_the_list(self):
        got = self._clean('accounts_list')
        self.assertIn('reads no EPG source', got['toast'])
        self.assertTrue(got['stayed'])

    def test_a_provider_bands_button_opens_its_accounts_together(self):
        got = self._clean('accounts_list')
        self.assertIn('provider=', got['provider']['url'])
        self.assertIn('Strong', got['provider']['card'])

    def test_a_link_to_similar_schedules_lands_on_the_tab_not_the_list(self):
        """A group's What's on, the dashboard and Maintenance link here with tab=similar and no
        account; the list of accounts would hide the tab they mean."""
        got = self._clean('similar_landing')
        self.assertFalse(got['list'])
        self.assertEqual(got['active'], 'similar')
        self.assertTrue(got['every'])

    def test_the_sources_open_side_by_side_with_their_stars(self):
        s = self._clean('sources')
        self.assertEqual(s['tabs'], ['sources', 'todo', 'channels', 'similar'])
        self.assertEqual(s['active'], 'sources')
        self.assertEqual(s['heads'], ['1. First file', '2. Second file'])
        self.assertIn('reach', s['metrics'])
        self.assertIn('refresh', s['metrics'])
        # The second file reaches further: at least one row has a best.
        self.assertGreater(s['stars'], 0)
        # The account's guide and one row per source.
        self.assertEqual(s['reachRows'], 3)
        self.assertEqual(s['todoCount'], '3')
        self.assertIn('Alpha', s['scope'])
        self.assertIn(f'account={self.ids["account"]}', s['url'])

    def test_a_phone_draws_a_card_per_source_with_every_cell_labeled(self):
        p = self._clean('phone')
        self.assertFalse(p['hasColumns'])
        self.assertEqual(p['cardRows'], 2)
        self.assertEqual(p['unlabeled'], [])

    def test_to_do_groups_by_what_is_wrong_worst_first(self):
        t = self._clean('todo')
        self.assertEqual(t['groups'], ['shared_id', 'name_matches', 'better_source'])
        shared, names, better = t['items']
        self.assertIn('Accept 1', names['buttons'])
        self.assertIn('2 channels all read one EPG id', shared['head'])
        self.assertIn('TS', shared['sub'])
        self.assertIn('Stop using id TS', shared['buttons'])
        self.assertIn('would do better with Second file', better['head'])
        self.assertIn('Use Second file', better['buttons'])
        self.assertIn('tab=todo', t['url'])

    def test_use_better_confirms_then_asks_the_server_for_exactly_its_set(self):
        u = self._clean('useBetter')
        # The channels the scorecard marks, as the page loaded them; the server works the set
        # out again when it pins.
        self.assertIn('Use Second file for', u['modal']['title'])
        self.assertIn('News - now First file', u['modal']['items'])
        self.assertEqual(len(u['posts']), 1)
        post = u['posts'][0]
        self.assertEqual(post['path'], f'/api/epg-manager/accounts/{self.ids["account"]}/use-better')
        self.assertEqual(post['body']['source_id'], self.ids['second'])
        # The channels the confirm listed go with the request (DESIGN-epg-sources.md §16).
        self.assertIn(self.ids['news'], post['body']['channel_ids'])
        self.assertEqual(len(post['body']['channel_ids']), len(u['modal']['items']))

    def test_stop_shared_lists_the_channels_and_posts_them(self):
        s = self._clean('stopShared')
        self.assertEqual(s['modal']['items'], ['Film - now from First file', 'News - now from First file'])
        self.assertEqual(len(s['posts']), 1)
        post = s['posts'][0]
        self.assertEqual(post['path'], f'/api/epg-sources/{self.ids["first"]}/shared-ids/ignore')
        self.assertEqual(sorted(post['body']['channel_ids']), sorted([self.ids['news'], self.ids['film']]))
        self.assertEqual(post['body']['xml_id'], 'TS')

    def test_accept_all_asks_for_the_findings_own_set(self):
        """The count on the button and in the confirm are one set: the review page's
        unguided view of this account (dev/docs/BUGS.md 2026-11-30 @ 09:58:49 AM)."""
        a = self._clean('acceptAll')
        self.assertEqual(a['gets'], [f'/api/epg-sources/{self.ids["second"]}/name-matches'
                                     f'?unguided=1&account={self.ids["account"]}'])
        self.assertIn('Accept 1 name match', a['modal']['title'])

    def test_a_move_leads_with_the_previews_verdict(self):
        m = self._clean('move')
        self.assertEqual(m['modal']['items'][0], 'On the whole: better.')
        self.assertEqual(m['posts'][0]['path'],
                         f'/api/accounts/{self.ids["account"]}/epg-sources/{self.ids["second"]}/move')
        self.assertEqual(m['posts'][0]['body']['direction'], 'up')

    def test_channels_filter_unfold_and_pin(self):
        c = self._clean('channels')
        self.assertEqual([x['k'] for x in c['chips']], ['look', 'disagree', 'better', 'filled', 'pinned', 'all'])
        self.assertTrue(next(x for x in c['chips'] if x['k'] == 'look')['active'])
        self.assertEqual(c['rows'], 2)
        self.assertEqual(c['unlabeled'], [])
        # A phone draws each channel as a card (design/standard.md 4.10): the checkbox, the
        # channel with its guide and best source said again under it, and the match badges.
        self.assertEqual(c['phoneCards'], 1)
        self.assertEqual(c['cardCells'], ['em-ck pc-lead pick-cell', 'pc-main', '', '', 'pc-chips'])
        self.assertEqual(c['cardFacts'], [['Guide from', 'Best here']] * 2)
        # style.css hides [data-section="channels"] .table-scroll on a phone for the group
        # page; the manager's cards carried that attribute, so its table never showed there
        # (dev/docs/BUGS.md 2026-11-30 @ 09:58:49 AM).
        self.assertEqual(c['dataSections'], [])
        self.assertTrue(any('Show 0' in line for line in c['peek']))
        self.assertTrue(c['barShown'])
        self.assertEqual(len(c['posts']), 1)
        self.assertEqual(c['posts'][0]['path'], f'/api/epg-manager/accounts/{self.ids["account"]}/pins')
        self.assertEqual(c['posts'][0]['body']['source_id'], self.ids['first'])

    def test_similar_schedules_says_nothing_needs_doing_and_unfolds(self):
        s = self._clean('similar')
        self.assertGreaterEqual(s['heads'], 1)
        self.assertGreaterEqual(s['copies'], 2)
        self.assertEqual(s['unlabeled'], [])
        self.assertTrue(s['scan'])
        self.assertEqual(s['selectColor'], 'SELECT')
        self.assertIn('Nothing here needs doing', s['note'])


if __name__ == '__main__':
    unittest.main()
