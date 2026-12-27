"""The page of one IPTV output category (static/js/iptv-output-category.js with filter-bar.js,
column-picker.js and sort-menu.js), driven in jsdom over the page as the app rendered it
(tests/support/iptv_output_category_page.mjs), per mockup 88, dev/docs/DESIGN-output-feed.md
16.10, dev/changelog/1867, 1982. Throwaway temp SQLite DB - never the live dvr.db. No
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
from tests.support.seed import make_account, make_channel, make_group  # noqa: E402
from tests.support.seed import set_on_output as seed_set_on_output  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, dynamic_categories, output_arrangement  # noqa: E402
from app.database import OUTPUT_ITEM_FEED, OutputCategory, OutputItem  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_category_page.mjs')
DYNAMIC_HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_category_dynamic.mjs')
_DYNAMIC = {}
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
                seed_set_on_output(ch, name != 'Charlie')
                chans[name] = ch
            db.session.commit()
            output_arrangement.reconcile()
            sports = OutputCategory.query.filter_by(source_name='Sports').one().id
            news = OutputCategory.query.filter_by(source_name='News').one().id
            ids = {'sports': sports, 'news': news}
            for name, ch in chans.items():
                fid = feed.feed_id_of(ch)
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
        """# and the logo, Channel, then Status, Score, Plays from, What it is and On the output, in
        the order a player gets them, a channel not sent keeping its place with no number, so an
        arrow's one place is one row (16.10). Each row leads with its logo tile (design/standard.md
        4.22): these channels have none, so their initials."""
        self.assertEqual(self.obs['heads'], ['#', '', 'Channel', 'Status', 'Score', 'Plays from', 'What it is', 'On the output', ''])
        self.assertEqual(self.obs['names'], ['Bravo', 'Charlie', 'Echo'])
        self.assertEqual(self.obs['leads'], ['BRA', 'CHA', 'ECH'])
        self.assertEqual(self.obs['count'], '3')
        self.assertEqual(self.obs['statuses'], ['Included', 'Off the output', 'Included'])
        self.assertTrue(self.obs['arrows_live'])

    def test_a_header_sorts_and_the_arrows_wait(self):
        self.assertEqual(self.obs['by_status'], ['Bravo', 'Echo', 'Charlie'], 'Included before Off the output')
        self.assertEqual(self.obs['by_status_desc'], ['Charlie', 'Bravo', 'Echo'])
        self.assertEqual(self.obs['by_name_desc'], ['Echo', 'Charlie', 'Bravo'])

    def test_sort_and_the_headers_are_one_order(self):
        """design/standard.md 4.15: Sort names the order in words, and a header is a second way
        in to the same order."""
        self.assertEqual(self.obs['sort_menu_names'], ['Bravo', 'Charlie', 'Echo'])
        self.assertEqual(self.obs['sort_menu_words'], 'Channel, A to Z')
        self.assertEqual(self.obs['sort_menu_head'], 'name')
        self.assertTrue(self.obs['arrow_waits'])
        self.assertEqual(self.obs['arrow_wait_tip'], 'Sort by # and clear the search and filters to move channels.')

    def test_search_and_filter(self):
        self.assertEqual(self.obs['searched'], ['Echo'])
        self.assertEqual(self.obs['searched_count'], '1 of 3')
        self.assertEqual(self.obs['filtered'], ['Charlie'])
        self.assertTrue(any('Off the output' in c for c in self.obs['filter_chips']), self.obs['filter_chips'])
        self.assertEqual(self.obs['unfiltered'], ['Bravo', 'Charlie', 'Echo'])

    def test_columns_turn_off_and_are_kept_per_user(self):
        self.assertEqual(self.obs['heads_without_score'], ['#', '', 'Channel', 'Status', 'Plays from', 'What it is', 'On the output', ''])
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
        """Players get them by is the shared Sort (design/standard.md 4.15), the provider's order
        and Manual having no direction."""
        i = self.obs['ids']
        self.assertEqual(self.obs['order_words'], "In provider's order")
        self.assertEqual(self.obs['order_keys'], ["In provider's order", 'Manual', 'Name', 'Date added', 'Health score'])
        self.assertEqual(self.obs['sort_posts'][0], self.post(f"{API}/categories/{i['sports']}/sort", {'sort': 'score', 'dir': -1}))
        self.assertIn('2 IPTV players watching a channel in it right now are cut.', self.obs['hide_confirm'])
        self.assertEqual(self.obs['hide_posts'][0], self.post(f"{API}/categories/{i['sports']}/hidden", {'hidden': True}))

    def test_the_channelbin_tv_card(self):
        i = self.obs['ids']
        url = f"{API}/categories/{i['sports']}/channelbin-tv"
        self.assertEqual(self.obs['tv_posts'], [self.post(url, {'hide': True}), self.post(url, {'hours': 3})])
        self.assertIn('from 0 to 48', self.obs['tv_bad_hours'])
        self.assertEqual(self.obs['tv_focus'], 'ct-tv-hide', 'a keyboard stays on the switch it used')
        self.assertEqual(self.obs['tv_sort_posts'], [self.post(url, {'sort': True})])
        self.assertEqual(self.obs['tv_sort_toast'], 'ChannelBin TV sorts the sports channels in NHL by event start.')
        self.assertEqual(self.obs['tv_hours_said'], [
            'A row shows its game 3 hours before its event on ChannelBin TV.',
            'A hidden channel appears, and a row shows its game, 1 hour before its event on ChannelBin TV.',
            'A hidden channel appears when its event starts on ChannelBin TV.'])
        self.assertEqual(self.obs['tv_games'], [[[self.post(url, {key: on})], said] for key, on, said in (
            ('name_games', True, 'ChannelBin TV names the sports channels in NHL after their games.'),
            ('name_games', False, 'ChannelBin TV shows the sports channels in NHL under their own names.'),
            ('one_row', True, 'ChannelBin TV shows one row for each game in NHL.'),
            ('one_row', False, 'ChannelBin TV shows every sports channel in NHL on a row of its own.'))])

    def test_a_phone_gets_the_rows_as_cards(self):
        """design/standard.md 4.10: the table's own rows are the cards: the name with one line
        under it, the status chip only when it is not Included, and the menu alone, which holds
        the switch and Preview."""
        self.assertEqual(self.obs['phone_cards'], ['Bravo', 'Charlie', 'Echo'])
        self.assertEqual(self.obs['phone_lines'][0], '#2 · Channel · Acct')
        self.assertEqual(self.obs['phone_lines'][1], 'Not sent · Channel · Acct')
        self.assertEqual(self.obs['phone_menu'][:2], ['Turn off for players', 'Preview'])
        self.assertEqual(self.obs['phone_menu_buttons'], ['More actions for Bravo'])
        self.assertEqual(self.obs['phone_charlie_badge'], 'Off the output')
        self.assertEqual(self.obs['phone_bravo_chips'], '')
        self.assertEqual(self.obs['phone_sort_menu'][:2], ['As players get themfirst to last', 'Channel'])

    def test_a_phone_opens_a_menu_as_the_bottom_sheet(self):
        """dev/docs/BUGS.md 2026-12-10 @ 08:03:29 PM: a row's menu and the category's own opened as
        a small popover on a phone, where every menu is the bottom sheet (design/standard.md 4.26),
        and a pick from the sheet runs on the row."""
        self.assertEqual(self.obs['phone_sheet_title'], 'Bravo')
        self.assertEqual(self.obs['phone_sheet'][:2], ['Turn off for players', 'Preview'])
        self.assertFalse(self.obs['phone_dropdown_open'])
        self.assertEqual(self.obs['phone_sheet_preview'], [f"channel:{self.obs['ids']['Bravo_channel']}"])
        self.assertEqual(self.obs['phone_head_sheet_title'], 'Sports')
        self.assertIn('Hide from players', self.obs['phone_head_sheet'])


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class SearchedCategoryScriptTests(unittest.TestCase):
    """Films, a category built on a channel collection a search fills (DESIGN-output-feed.md
    17, dev/changelog/2262): Drama, a channel, and HBO, a channel group the search brought in
    (its channels Cinema and Action), sorted by name."""

    def setUp(self):
        if _DYNAMIC:
            self.obs = _DYNAMIC
            return
        t = make_test_app(csrf=False)
        try:
            t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
            add_login('tv', 'tv-secret')
            account = make_account('Acct')
            chans = {name: make_channel(account, name=name, category_name='Movies', health_score=score)
                     for name, score in (('Cinema', 90), ('Action', 50), ('Drama', 70))}
            make_group('HBO', [chans['Cinema'], chans['Action']], in_guide=False)
            db.session.commit()
            output_arrangement.reconcile()
            feed.forget_answers()
            # "Show group members as their own rows" off, so the search answers with the group.
            made = dynamic_categories.make('Films', 'f.cat=Movies&standing=shownoepg&standing=showuntested')
            db.session.remove()
            url = f"/iptv-output/arrange/{made['id']}"
            html = t.client.get(url).get_data(as_text=True)
        finally:
            t.cleanup()
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                fh.write(html)
            with open(os.path.join(tmp, 'url.txt'), 'w', encoding='utf-8') as fh:
                fh.write(url)
            proc = subprocess.run([shutil.which('node'), DYNAMIC_HARNESS, tmp, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        _DYNAMIC.update(json.loads(proc.stdout))
        self.obs = _DYNAMIC

    def test_no_script_errors(self):
        for key in ('errors', 'phone_errors', 'race_errors'):
            self.assertEqual(self.obs[key], [], key)

    def test_the_table_lists_the_channel_and_the_group(self):
        self.assertEqual(self.obs['names'], ['Drama', 'HBO'])
        self.assertEqual(self.obs['heads'], ['#', '', 'Channel', 'Status', 'On the output', 'Score', 'Format',
                                             'Last checked', 'Account', 'Since', ''])
        # The health check is the collection's, on its page; the bar is the category's.
        self.assertFalse(self.obs['has_check_card'])
        self.assertTrue(self.obs['has_source_card'] and self.obs['has_bar_card'])
        self.assertEqual(self.obs['switches'], [True, True])
        self.assertNotIn('Merged channel', self.obs['name_cells'][0])
        self.assertIn('Merged channel', self.obs['name_cells'][1], 'a merged channel says so under its name')

    def test_each_row_can_be_turned_off_and_previewed(self):
        for menu in self.obs['menus']:
            self.assertEqual(menu, ['Turn off for players', 'Preview'])

    def test_a_groups_phone_card_names_its_kind_once(self):
        """dev/docs/BUGS.md 2026-12-04: a channel group's card said what it is twice."""
        self.assertEqual(self.obs['phone_cards'], ['Drama', 'HBO'])
        self.assertEqual(self.obs['phone_group_says'], [0, 1])
        self.assertIn('Merged channel', self.obs['phone_lines'][1])
        self.assertIn('Turn off for players', self.obs['phone_menus'][1])

    def test_a_refresh_that_left_before_a_change_never_draws_over_it(self):
        """dev/docs/BUGS.md 2026-12-07: an older page could arrive after a saved change's own
        refresh and put the older rows back. The page no longer polls a check
        (dev/changelog/2262), so the race is between two changes' refreshes."""
        self.assertTrue(self.obs['race_fresh_differs'], 'the stand-in for the changed page differs')
        self.assertEqual(len(self.obs['race_posts']), 2, self.obs['race_posts'])
        self.assertTrue(all(p.endswith('/on-output') for p in self.obs['race_posts']))
        self.assertEqual(self.obs['race_gets_before_release'], 1,
                         'the second refresh waits for the one that is already out')
        self.assertEqual(self.obs['race_gets'], 2)
        self.assertEqual(self.obs['race_names'], ['Drama (after the change)', 'HBO'])


if __name__ == '__main__':
    unittest.main()
