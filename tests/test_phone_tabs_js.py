"""Choosing your own phone tabs, in a real DOM (static/js/phone-tabs.js and More in
static/js/nav-alerts.js; design/standard.md §4.35 to §4.38, §5.3).

tests/support/phone_tabs.mjs loads pages the real app rendered, evaluates the shipped scripts
into them and clicks through More and the editor. Every assertion lives here. The server's
half (the rules on a saved choice, the first paint, the rows in Settings) is
tests/test_phone_tabs.py.

What it cannot cover: jsdom computes no layout, so the tiles' size, "More below" and the
pinned foot's place on a screen are browser work.

  python3 -m unittest tests.test_phone_tabs_js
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

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'phone_tabs.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
DEFAULT = ['home', 'guide', 'search', 'sports', 'accounts']

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    try:
        client = t.app.test_client()
        pages = [client.get(path).get_data(as_text=True) for path in ('/recordings', '/settings')]
    finally:
        t.cleanup()
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for i, html in enumerate(pages):
            paths.append(os.path.join(tmp, f'page{i}.html'))
            with open(paths[-1], 'w', encoding='utf-8') as fh:
                fh.write(html)
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO, *paths],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
    _RESULT = json.loads(proc.stdout)
    return _RESULT


def _keys(bar):
    return [b['key'] or 'more' for b in bar]


def _lit(bar):
    return [b['key'] or 'more' for b in bar if 'active' in b['cls'].split()]


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class _Base(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()


class MoreTests(_Base):
    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_foot_is_under_the_list_not_inside_it(self):
        more = self.obs['more']
        self.assertTrue(more['footOutsideTheList'])
        self.assertEqual(more['foot'][:3], ['More below', 'Edit tabs', 'Theme'])
        self.assertTrue(more['foot'][-1].startswith('ChannelBin v'))

    def test_a_tile_is_sized_by_its_longest_word(self):
        sizes = self.obs['more']['sizes']
        self.assertEqual(sizes['Health check profiles'], '8')
        self.assertEqual(sizes['Auto-record'], '6', 'a hyphen ends a word: the name may break there')
        self.assertEqual(sizes['Maintenance'], '11')

    def test_a_four_figure_count_makes_room_in_its_own_tile_only(self):
        self.assertEqual(self.obs['more']['longCounts'], ['/recordings'])

    def test_edit_tabs_closes_more_and_opens_the_editor(self):
        o = self.obs['open']
        self.assertTrue(o['moreGone'])
        self.assertEqual(o['title'], 'Choose your tabs')


class EditorTests(_Base):
    def test_it_lists_the_bar_and_the_pages_not_on_it(self):
        o = self.obs['open']
        self.assertEqual(o['rows'], DEFAULT + ['more'])
        self.assertEqual(o['preview'], ['SPAN'] * 6, 'the preview holds no link or button')
        self.assertEqual(o['heads'], ['On your bar', 'Watch', 'Library', 'Output', 'Admin'])
        for key in DEFAULT + ['getstarted', 'replacements']:
            self.assertNotIn(key, o['offered'])
        self.assertIn('recordings', o['offered'])

    def test_the_focus_follows_a_page_off_the_bar_and_back(self):
        self.assertEqual(self.obs['focusAfterOff'], [None, 'accounts'])
        self.assertEqual(self.obs['focusAfterAdd'], ['recordings', None])

    def test_a_full_bar_offers_nothing_to_add(self):
        o = self.obs['open']
        self.assertTrue(o['allAddsDisabled'])
        self.assertEqual(o['room'], 'The bar is full. Take one off to add another.')

    def test_taking_one_off_redraws_the_bar_and_saves(self):
        off = self.obs['off']
        self.assertEqual(_keys(off['bar']), ['home', 'guide', 'search', 'sports', 'more'])
        self.assertEqual(off['url'], '/api/user-prefs/phone_tabs')
        self.assertEqual(off['body'], {'value': {'tabs': ['home', 'guide', 'search', 'sports'], 'more': 4}})
        self.assertEqual(off['room'], 'Room for 1 more.')

    def test_an_added_page_goes_before_more_and_lights_on_its_own_page(self):
        self.assertEqual(_lit(self.obs['server']), ['more'], 'Recordings is not a default tab')
        added = self.obs['added']
        self.assertEqual(_keys(added['bar']), ['home', 'guide', 'search', 'sports', 'recordings', 'more'])
        self.assertEqual(_lit(added['bar']), ['recordings'])

    def test_more_can_move_and_the_arrow_keeps_the_focus(self):
        moved = self.obs['moved']
        self.assertEqual(moved['rows'], ['home', 'guide', 'search', 'sports', 'more', 'recordings'])
        self.assertEqual(moved['body']['value']['more'], 4)
        self.assertEqual(moved['focus'], 'more')

    def test_an_arrow_at_its_end_hands_the_focus_to_the_other(self):
        self.assertEqual(self.obs['movedBack']['focus'], ['more', '-1'])

    def test_one_tab_always_stays_beside_more(self):
        one = self.obs['one']
        self.assertEqual(one['rows'], ['recordings', 'more'])
        self.assertTrue(one['offDisabled'])
        self.assertTrue(one['room'].startswith('At least one tab stays beside More.'), one['room'])

    def test_reset_saves_nothing_chosen_and_draws_the_default(self):
        reset = self.obs['reset']
        self.assertEqual(reset['body'], {'value': None})
        self.assertEqual(_keys(reset['bar']), DEFAULT + ['more'])
        self.assertTrue(reset['open'], 'Reset leaves the editor open')

    def test_the_redrawn_bar_is_the_servers_own_markup(self):
        """phone-tabs.js draws the bar a second time; it must match base.html's."""
        self.assertEqual(self.obs['reset']['bar'], self.obs['server'])

    def test_a_failed_save_puts_the_bar_back_and_says_so(self):
        failed = self.obs['failed']
        self.assertEqual(_keys(failed['bar']), DEFAULT + ['more'])
        self.assertEqual(failed['rows'], DEFAULT + ['more'])
        self.assertIn('Could not keep your tabs: boom', failed['toast'])

    def test_saves_go_one_at_a_time_in_the_order_asked(self):
        self.assertEqual(self.obs['held']['sent'], 1, 'the second waits for the first')
        self.assertEqual(self.obs['held']['rows'], ['home', 'guide', 'search', 'more'])
        self.assertEqual(self.obs['released']['sent'], 2)
        self.assertEqual(self.obs['released']['body']['value']['tabs'], ['home', 'guide', 'search'])

    def test_done_closes_it(self):
        self.assertFalse(self.obs['done']['open'])


class SettingsRowTests(_Base):
    def test_the_row_opens_the_editor_and_says_what_is_on_the_bar(self):
        s = self.obs['settings']
        self.assertEqual(s['before'], 'Home, Guide, Search, Sports, Accounts, More')
        self.assertTrue(s['opened'])
        self.assertEqual(s['after'], 'Home, Search, Sports, Accounts, More')

    def test_the_two_rows_are_counted_and_found_as_settings(self):
        """A row the count leaves out makes "N of M" wrong, and a search that finds only one
        would hide the section and say nothing matches."""
        s = self.obs['settings']
        self.assertEqual(s['display'], {'count': '5 of 8', 'hidden': False})
        self.assertEqual(s['searched'], {'count': '1 match', 'hidden': False})


if __name__ == '__main__':
    unittest.main()
