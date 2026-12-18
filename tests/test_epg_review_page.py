"""Name matches as plain tables (design/standard.md 4.11 to 4.13, mockup 100,
dev/changelog/2077).

Invariants:
  (a) A proposal is for a channel: rows of one provider channel proposing one id are one row,
      its On accounts naming every account that reads the source and carries it.
  (b) Every proposal is computed with the one-program channels in and each is marked; their
      rows reach the page only under `?single=1` (a lineup's source holds thousands), counted
      in `one_held` otherwise, and the chip's first click loads them. `?single=1`,
      `?unguided=1` and `?account=` are where the page starts.
  (c) No Accept all: Select all, then Accept selected. The bulk bar appears once a row is
      ticked, and Accept sends one pick a row.
  (d) A heading sorts the table and a second click reverses it.
  (e) After a decision the rows come from a fresh render and the table keeps its state.

  python3 -m unittest tests.test_epg_review_page
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.accounts import import_source  # noqa: E402
from app.database import EpgSource, EpgSourceSubscription  # noqa: E402
from app.epg_sources import accept_name_matches  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
HARNESS = os.path.join(REPO, 'tests', 'support', 'epg_review_page.mjs')
CFG = {'sync': {'epg_collapse_threshold_percent': 20}}


def _xmltv(channels):
    """channels: (xml_id, display name, titles), one 30-minute program a title from an hour
    ahead."""
    now = datetime.utcnow()
    parts = ['<?xml version="1.0" encoding="UTF-8"?><tv>']
    for xml_id, name, _titles in channels:
        parts.append(f'<channel id="{xml_id}"><display-name>{name}</display-name></channel>')
    for xml_id, _name, titles in channels:
        for i, title in enumerate(titles):
            start = now + timedelta(minutes=60 + 30 * i)
            stop = start + timedelta(minutes=30)
            parts.append(f'<programme start="{start:%Y%m%d%H%M%S} +0000" '
                         f'stop="{stop:%Y%m%d%H%M%S} +0000" channel="{xml_id}">'
                         f'<title>{title}</title></programme>')
    parts.append('</tv>')
    return ''.join(parts).encode()


class _Fixture(unittest.TestCase):
    """Alpha and Beta read Guide, an XMLTV file. "UK: Two" is one stream both carry; "Solo"
    is Alpha's alone; "Event 1" matches a file channel listing one program all day."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()
        self.alpha = seed.make_account(name='Alpha')
        self.beta = seed.make_account(name='Beta')
        db.session.flush()
        self.src = EpgSource(kind='url', owner_account_id=self.alpha.id, name='Guide',
                             url='http://guide.test/epg.xml')
        db.session.add(self.src)
        db.session.flush()
        for acct in (self.alpha, self.beta):
            db.session.add(EpgSourceSubscription(source_id=self.src.id, account_id=acct.id,
                                                 priority=1))
        self.two_a = seed.make_channel(self.alpha, name='UK: Two', epg_channel_id=None)
        self.two_b = seed.make_channel(self.beta, name='UK: Two', epg_channel_id=None)
        self.solo = seed.make_channel(self.alpha, name='Solo', epg_channel_id=None)
        self.event = seed.make_channel(self.alpha, name='Event 1', epg_channel_id=None)
        db.session.flush()
        seed.one_stream(self.two_a, self.two_b)
        db.session.commit()
        import_source(db.session.get(EpgSource, self.src.id), _xmltv([
            ('two.g', 'UK: Two', ['Morning', 'Noon', 'Evening']),
            ('solo.g', 'Solo', ['Morning', 'Noon', 'Evening']),
            ('ev.g', 'Event 1', ['The game', 'The game', 'The game']),
        ]), epg_days=3, cfg=CFG)
        db.session.expire_all()

    def tearDown(self):
        self.t.cleanup()

    def _page(self, query=''):
        return self.client.get(f'/epg-sources/{self.src.id}/review{query}').get_data(as_text=True)

    def _boot(self, query=''):
        m = re.search(r'<script type="application/json" id="nm-data">(.*?)</script>',
                      self._page(query), re.S)
        self.assertIsNotNone(m)
        return json.loads(m.group(1))


class RouteTests(_Fixture):

    def test_a_channel_on_two_accounts_is_one_row_naming_both(self):
        rows = {r['channel']: r for r in self._boot('?single=1')['rows']}
        self.assertEqual(sorted(rows), ['Event 1', 'Solo', 'UK: Two'])
        self.assertEqual(sorted(rows['UK: Two']['accounts']), sorted([self.alpha.id, self.beta.id]))
        self.assertEqual(rows['Solo']['accounts'], [self.alpha.id])
        self.assertIn('>Proposals <span class="count">3</span>', self._page())

    def test_every_proposal_is_listed_and_a_one_program_one_is_marked(self):
        rows = {r['channel']: r for r in self._boot('?single=1')['rows']}
        self.assertTrue(rows['Event 1']['one_program'])
        self.assertFalse(rows['Solo']['one_program'])
        self.assertEqual(rows['Solo']['xml_id'], 'solo.g')
        self.assertEqual(rows['Solo']['listings'], 3)

    def test_one_program_rows_wait_for_the_chip(self):
        boot = self._boot()
        self.assertEqual(sorted(r['channel'] for r in boot['rows']), ['Solo', 'UK: Two'])
        self.assertEqual(boot['one_held'], 1)
        self.assertEqual(self._boot('?single=1')['one_held'], 0)

    def test_the_address_says_where_the_page_starts(self):
        self.assertEqual(self._boot()['start'], {'single': False, 'unguided': False, 'account': None})
        self.assertEqual(self._boot(f'?single=1&unguided=1&account={self.beta.id}')['start'],
                         {'single': True, 'unguided': True, 'account': self.beta.id})
        self.assertEqual({a['name'] for a in self._boot()['accounts']}, {'Alpha', 'Beta'})

    def test_one_pick_for_the_row_answers_for_every_carrier(self):
        row = next(r for r in self._boot()['rows'] if r['channel'] == 'UK: Two')
        res = self.client.post(f'/api/epg-sources/{self.src.id}/name-matches/accept',
                               json={'picks': [{'channel_id': row['channel_id'], 'xml_id': row['xml_id']}]})
        self.assertEqual(res.get_json()['accepted'], 1)
        self.assertNotIn('UK: Two', [r['channel'] for r in self._boot()['rows']],
                         "Beta's copy is answered too: the key is the provider channel's")

    def test_the_page_is_a_plain_table_with_no_accept_all(self):
        html = self._page()
        self.assertIn('id="nm-table"', html)
        self.assertIn('js/plain-table.js', html)
        self.assertNotIn('Accept all', html)
        self.assertNotIn('tbl-cards', html)
        self.assertNotIn('page=2', html)

    def test_the_tabs_keep_where_the_page_started(self):
        html = self._page(f'?unguided=1&account={self.beta.id}')
        self.assertIn(f'view=disagreements&amp;unguided=1&amp;account={self.beta.id}', html)

    def test_rejected_and_shared_draw_their_rows(self):
        self.client.post(f'/api/epg-sources/{self.src.id}/name-matches/reject',
                         json={'picks': [{'channel_id': self.solo.id, 'xml_id': 'solo.g'}]})
        rows = self._boot('?view=rejected')['rows']
        self.assertEqual([(r['channel_name'], r['accounts']) for r in rows], [('Solo', [self.alpha.id])])
        self.assertEqual(self._boot('?view=shared')['rows'], [])


@unittest.skipUnless(shutil.which('node') and os.path.isdir(JSDOM), 'needs node and jsdom')
class PageJsTests(_Fixture):

    def _drive(self, query=''):
        single = (query + '&' if query else '?') + 'single=1'
        before, before1 = self._page(query), self._page(single)
        accept_name_matches(db.session.get(EpgSource, self.src.id),
                            [(self.two_a.id, 'two.g'), (self.solo.id, 'solo.g')], False)
        db.session.expire_all()
        after, after1 = self._page(query), self._page(single)
        tmp = tempfile.mkdtemp(prefix='epg_review_page_')
        try:
            paths = []
            for name, html in (('before.html', before), ('before1.html', before1),
                               ('after.html', after), ('after1.html', after1)):
                paths.append(os.path.join(tmp, name))
                with open(paths[-1], 'w') as fh:
                    fh.write(html)
            out = subprocess.run(['node', HARNESS, *paths, REPO,
                                  f'/epg-sources/{self.src.id}/review{query}'],
                                 capture_output=True, text=True, timeout=60)
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        result = json.loads(out.stdout)
        self.assertEqual(result['errors'], [])
        return result

    def test_the_table_its_chips_sort_and_bulk_bar(self):
        r = self._drive()
        self.assertEqual([x['channel'] for x in r['start']['rows']], ['Solo', 'UK: Two'],
                         'the one-program channel waits for its chip')
        self.assertIn({'k': 'one', 'on': False, 'n': '1'}, r['start']['chips'])
        self.assertEqual(r['start']['foot'], '2 of 3 channels shown')
        self.assertTrue(r['start']['bulk']['hidden'], 'no bulk bar until a row is ticked')
        self.assertFalse(r['hasAcceptAll'])
        self.assertEqual(r['withOne'], ['Event 1', 'Solo', 'UK: Two'])
        self.assertEqual(r['withOneAddress'], '?single=1', 'a reload keeps them')
        self.assertEqual(r['getsAfterOne'], [True], 'loaded once, with ?single=1')
        self.assertEqual(r['sortStart'], 'ascending')
        self.assertEqual(r['sortAfter'], {'aria': 'descending', 'rows': ['UK: Two', 'Solo']})
        self.assertEqual(r['oneTicked'], {'hidden': False, 'n': '1 selected', 'all': 'Select all 2'})
        self.assertEqual(r['allTicked']['n'], '2 selected')
        self.assertEqual(len(r['posts']), 1)
        self.assertEqual(r['posts'][0]['path'], f'/api/epg-sources/{self.src.id}/name-matches/accept')
        self.assertEqual(sorted(p['xml_id'] for p in r['posts'][0]['body']['picks']),
                         ['solo.g', 'two.g'], 'one pick a row, the two-account row once')
        self.assertEqual(r['after']['rows'], [], 'the rows come from the fresh render')
        self.assertTrue(r['after']['bulk']['hidden'])
        self.assertIn('Proposals 1', r['after']['tabs'])
        self.assertEqual(r['afterOne'], ['Event 1'], 'the table works on the fresh rows')
        self.assertEqual(r['hiddenTick'], '1 selected, 1 of them hidden by the search or a filter')

    def test_the_address_starts_the_account_filter_and_the_chips(self):
        r = self._drive(f'?account={self.beta.id}&single=1')
        self.assertEqual([x['channel'] for x in r['start']['rows']], ['UK: Two'])
        self.assertEqual(r['start']['filters'], ['Account is Beta'])
        self.assertIn({'k': 'one', 'on': True, 'n': '1'}, r['start']['chips'])

    def test_a_rows_own_accept_sends_its_one_pick(self):
        r = self._drive('?single=1')
        self.assertEqual(len(r['rowPosts']), 1)
        self.assertEqual([p['xml_id'] for p in r['rowPosts'][0]['body']['picks']], ['ev.g'])


if __name__ == '__main__':
    unittest.main()
