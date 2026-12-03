"""The page of one IPTV output category (static/js/iptv-output-category.js with filter-bar.js and
column-picker.js), driven in jsdom over the page as the app rendered it
(tests/support/iptv_output_category_page.mjs), per mockup 76, dev/docs/DESIGN-output-feed.md
16.10, dev/changelog/1867. Throwaway temp SQLite DB - never the live dvr.db. No
dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_iptv_output_category_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, output_arrangement  # noqa: E402
from app.database import OUTPUT_ITEM_FEED, OutputCategory, OutputItem  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_category_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
_OBSERVED = {}
API = '/api/iptv-output/arrange'


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class CategoryScriptTests(unittest.TestCase):
    """Sports, In provider's order: Bravo (watched by two players), Charlie (off) and Echo. News
    (Alpha) is the other category."""

    def setUp(self):
        if _OBSERVED:
            self.obs = _OBSERVED
            return
        t = make_test_app(csrf=False)
        try:
            t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
            add_login('tv', 'tv-secret')
            account = make_account('Acct')
            make_channel(account, name='Alpha', in_guide=True, category_name='News').guide_sort_order = 1
            chans = {}
            for n, name in enumerate(('Bravo', 'Charlie', 'Echo'), start=2):
                ch = make_channel(account, name=name, in_guide=True, category_name='Sports')
                ch.guide_sort_order = n
                ch.on_output = name != 'Charlie'
                chans[name] = ch
            db.session.commit()
            output_arrangement.reconcile()
            sports = OutputCategory.query.filter_by(source_name='Sports').one().id
            news = OutputCategory.query.filter_by(source_name='News').one().id
            ids = {'sports': sports, 'news': news}
            for name, ch in chans.items():
                fid = feed.feed_id_for_channel(ch.id)
                ids[name] = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=fid).one().id
                ids[f'{name}_feed'] = fid
                ids[f'{name}_channel'] = ch.id
            url = f'/iptv-output/arrange/{sports}'
            html = t.client.get(url).get_data(as_text=True)
        finally:
            t.cleanup()
        # Two players on Bravo, the first channel in the boot block: what a live session adds.
        html = html.replace('"watching": 0', '"watching": 2', 1)
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                fh.write(html)
            with open(os.path.join(tmp, 'url.txt'), 'w', encoding='utf-8') as fh:
                fh.write(url)
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        _OBSERVED.update(json.loads(proc.stdout), ids=ids)
        self.obs = _OBSERVED

    def post(self, path, body):
        return {'method': 'POST', 'path': path, 'body': body}

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])
        self.assertEqual(self.obs['phone_errors'], [])

    def test_the_table(self):
        """# and Channel, then Status, Score, Plays from, What it is and On the output, in the
        order a player gets them, a channel not sent keeping its place with no number, so an
        arrow's one place is one row (16.10)."""
        self.assertEqual(self.obs['heads'], ['#', 'Channel', 'Status', 'Score', 'Plays from', 'What it is', 'On the output', ''])
        self.assertEqual(self.obs['names'], ['Bravo', 'Charlie', 'Echo'])
        self.assertEqual(self.obs['count'], '3')
        self.assertEqual(self.obs['statuses'], ['Included', 'Off the output', 'Included'])
        self.assertEqual(self.obs['cards_on_desktop'], 0, 'one of the two drawings, never both')
        self.assertTrue(self.obs['arrows_live'])

    def test_a_header_sorts_and_the_arrows_wait(self):
        self.assertEqual(self.obs['by_status'], ['Bravo', 'Echo', 'Charlie'], 'Included before Off the output')
        self.assertEqual(self.obs['by_status_desc'], ['Charlie', 'Bravo', 'Echo'])
        self.assertEqual(self.obs['by_name_desc'], ['Echo', 'Charlie', 'Bravo'])
        self.assertTrue(self.obs['arrow_waits'])
        self.assertEqual(self.obs['arrow_wait_tip'], 'Sort by # and clear the search and filters to move channels.')

    def test_search_and_filter(self):
        self.assertEqual(self.obs['searched'], ['Echo'])
        self.assertEqual(self.obs['searched_count'], '1 of 3')
        self.assertEqual(self.obs['filtered'], ['Charlie'])
        self.assertTrue(any('Off the output' in c for c in self.obs['filter_chips']), self.obs['filter_chips'])
        self.assertEqual(self.obs['unfiltered'], ['Bravo', 'Charlie', 'Echo'])

    def test_columns_turn_off_and_are_kept_per_user(self):
        self.assertEqual(self.obs['heads_without_score'], ['#', 'Channel', 'Status', 'Plays from', 'What it is', 'On the output', ''])
        self.assertEqual(self.obs['column_save'], [self.post('/api/user-prefs/iptv_output_category_columns', {
            'value': {'order': ['status', 'score', 'plays', 'kind', 'output'], 'hidden': ['score']}})])
        self.assertEqual(self.obs['column_items'], ['Status', 'Score', 'Plays from', 'What it is', 'On the output'])

    def test_an_arrow_moves_a_channel_one_place(self):
        i = self.obs['ids']
        self.assertEqual(self.obs['up_echo'], [self.post(f"{API}/items/{i['Echo']}/move",
                                                         {'category': i['sports'], 'place': 'after', 'after': i['Bravo']})])
        self.assertIn('Players get them by is Manual now', self.obs['manual_toast'])
        self.assertEqual(self.obs['down_bravo'], [self.post(f"{API}/items/{i['Bravo']}/move",
                                                            {'category': i['sports'], 'place': 'after', 'after': i['Charlie']})])

    def test_a_channels_switch(self):
        """Turning off a watched channel asks first and names how many it cuts (16.10)."""
        i = self.obs['ids']
        self.assertIn('2 IPTV players watching it right now are cut.', self.obs['off_confirm'])
        self.assertEqual(self.obs['off_posts'], [self.post(f"/api/iptv-output/rows/{i['Bravo_feed']}", {'on': False})])
        self.assertEqual(self.obs['on_posts'], [self.post(f"/api/iptv-output/rows/{i['Charlie_feed']}", {'on': True})])

    def test_preview(self):
        self.assertEqual(self.obs['preview'], [f"channel:{self.obs['ids']['Bravo_channel']}"])

    def test_rename_and_move(self):
        i = self.obs['ids']
        self.assertEqual(self.obs['rename_title'], 'Rename Bravo')
        self.assertEqual(self.obs['rename_posts'][0], self.post(f"{API}/items/{i['Bravo']}/name", {'name': 'Bravo East'}))
        self.assertEqual(self.obs['move_cats'], ['News', 'Sports'])
        self.assertEqual(self.obs['move_at_here'], ['At the bottom', 'At the top', 'After Charlie', 'After Echo'])
        self.assertEqual(self.obs['move_at_other'], ['At the bottom', 'At the top'])
        self.assertEqual(self.obs['move_posts'][0], self.post(f"{API}/items/{i['Bravo']}/move", {'category': i['news'], 'place': 'bottom'}))

    def test_the_sort_and_hiding(self):
        i = self.obs['ids']
        self.assertEqual(self.obs['sort_posts'][0], self.post(f"{API}/categories/{i['sports']}/sort", {'sort': 'score', 'dir': -1}))
        self.assertIn('2 IPTV players watching a channel in it right now are cut.', self.obs['hide_confirm'])
        self.assertEqual(self.obs['hide_posts'][0], self.post(f"{API}/categories/{i['sports']}/hidden", {'hidden': True}))

    def test_a_phone_gets_cards_and_the_sheets(self):
        self.assertEqual(self.obs['phone_cards'], ['Bravo', 'Charlie', 'Echo'])
        self.assertEqual(self.obs['phone_table_rows'], 0)
        self.assertEqual(self.obs['phone_menu'][:2], ['Turn off for players', 'Preview'])
        self.assertEqual(self.obs['phone_charlie_badge'], 'Off the output')
        self.assertEqual(self.obs['phone_sort_sheet'][:2], ['Channel numberLow to high', 'Channel'])


if __name__ == '__main__':
    unittest.main()
