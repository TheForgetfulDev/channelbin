"""Choosing your own phone tabs, the server's half (app/nav.py, base.html, Settings; design/
standard.md §4.35 to §4.38, §5.3). The editor and More in a DOM are tests/test_phone_tabs_js.py.

  * A saved choice is held to the rules where it is read, since the prefs route stores
    whatever it is sent: at most five tabs, no page that comes and goes, nothing unknown, and
    nothing usable means the default.
  * The chosen bar is in the first paint; a corrupt one never 500s a page.
  * Settings, Display has a Theme row and a Phone tabs row, counted as settings.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_phone_tabs
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import make_test_app  # noqa: E402
from app import db, nav  # noqa: E402
from app.database import UserPref  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT = ['home', 'guide', 'search', 'sports', 'accounts', 'more']


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


class SavedChoiceTests(unittest.TestCase):
    def test_nothing_saved_or_unreadable_is_todays_five_with_more_last(self):
        for stored in (None, 'home', 7, [], {}, {'tabs': 'home'}, {'tabs': []},
                       {'tabs': ['nope', 7, None], 'more': 0}):
            self.assertEqual(nav.tab_choice(stored), DEFAULT, stored)

    def test_the_choice_is_drawn_in_its_order_with_more_where_it_was_put(self):
        self.assertEqual(nav.tab_choice({'tabs': ['logs', 'guide'], 'more': 1}), ['logs', 'more', 'guide'])
        self.assertEqual(nav.tab_choice({'tabs': ['logs', 'guide'], 'more': 0}), ['more', 'logs', 'guide'])

    def test_more_is_last_unless_its_place_is_a_number_and_stays_on_the_bar(self):
        for more, want in ((None, 2), ('0', 2), (True, 2), (99, 2), (-3, 0)):
            self.assertEqual(nav.tab_choice({'tabs': ['logs', 'guide'], 'more': more}).index('more'),
                             want, more)

    def test_at_most_five(self):
        stored = {'tabs': ['home', 'guide', 'search', 'recordings', 'sports', 'logs', 'jobs']}
        self.assertEqual(nav.tab_choice(stored), ['home', 'guide', 'search', 'recordings', 'sports', 'more'])

    def test_an_unknown_or_repeated_or_passing_page_is_skipped(self):
        stored = {'tabs': ['getstarted', 'gone', 'logs', 'replacements', 'logs', 'jobs']}
        self.assertEqual(nav.tab_choice(stored), ['logs', 'jobs', 'more'])

    def test_every_page_that_can_be_a_tab_has_a_short_name(self):
        keys = [link.key for _, link in nav.pickable()]
        self.assertEqual(sorted(keys), sorted(nav.SHORT_LABELS))
        self.assertNotIn('getstarted', keys)
        self.assertNotIn('replacements', keys)
        self.assertTrue(set(nav.TABBAR) <= set(keys))

    def test_a_word_ends_at_a_space_or_a_hyphen(self):
        self.assertEqual(nav.longest_word('Auto-record'), 6)
        self.assertEqual(nav.longest_word('AI MCP'), 3)
        self.assertEqual(nav.longest_word('Recordings'), 10)


class _Page(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)

    def tearDown(self):
        self.t.cleanup()

    def get(self, path='/'):
        return self.t.client.get(path).get_data(as_text=True)

    def bar(self, path='/'):
        """[(key, lit, name, size)] of the server-drawn bar."""
        html = self.get(path)
        bar = html[html.index('<nav class="tabbar"'):]
        bar = bar[:bar.index('</nav>')]
        out = []
        for m in re.finditer(r'<(?:a|button)[^>]*class="tab-btn([^"]*)"[^>]*?(?:data-bar-tab="(\w+)"[^>]*)?>.*?'
                             r'<span class="tb-t" style="--n:(\d+)">([^<]+)</span>', bar, re.S):
            out.append((m.group(2) or 'more', 'active' in m.group(1).split(), m.group(4), int(m.group(3))))
        return out

    def save(self, value):
        resp = self.t.client.post(f'/api/user-prefs/{nav.TAB_PREF}', json={'value': value})
        self.assertEqual(resp.status_code, 200)
        db.session.expire_all()


class FirstPaintTests(_Page):
    def test_a_tab_on_the_bar_is_never_taken_for_a_pages_own_tab(self):
        """The EPG manager answers a click on any [data-tab] itself, so a bar tab carrying
        that attribute opened nothing there."""
        html = self.get('/tags')
        bar = html[html.index('<nav class="tabbar"'):]
        self.assertNotIn(' data-tab=', bar[:bar.index('</nav>')])
        self.assertNotIn('data-tab=', _read('static/js/phone-tabs.js'))

    def test_the_saved_bar_is_drawn_by_the_server(self):
        self.save({'tabs': ['logs', 'recordings'], 'more': 1})
        self.assertEqual(self.bar('/tags'), [('logs', False, 'Logs', 4), ('more', True, 'More', 4),
                                             ('recordings', False, 'Recordings', 10)])

    def test_a_tab_is_lit_on_its_page_and_more_is_not(self):
        self.save({'tabs': ['logs', 'rules'], 'more': 2})
        self.assertEqual([(k, lit) for k, lit, _, _ in self.bar('/rules')],
                         [('logs', False), ('rules', True), ('more', False)])

    def test_the_default_comes_back_when_nothing_is_saved_again(self):
        self.save({'tabs': ['logs'], 'more': 1})
        self.save(None)
        self.assertEqual([k for k, _, _, _ in self.bar()], DEFAULT)

    def test_a_corrupt_choice_draws_the_default_and_never_500s(self):
        db.session.add(UserPref(key=nav.TAB_PREF, value='{not json'))
        db.session.commit()
        self.assertEqual(self.t.client.get('/').status_code, 200)
        self.assertEqual([k for k, _, _, _ in self.bar()], DEFAULT)

    def test_the_editor_is_handed_the_bar_and_every_page_it_can_hold(self):
        self.save({'tabs': ['logs'], 'more': 0})
        html = self.get('/rules')
        boot = json.loads(re.search(r'<script type="application/json" id="tabs-boot">(.*?)</script>',
                                    html, re.S).group(1))
        self.assertEqual(boot['slots'], ['more', 'logs'])
        self.assertEqual((boot['limit'], boot['lit'], boot['pref']), (5, 'rules', nav.TAB_PREF))
        self.assertEqual([p['key'] for p in boot['pages']], [link.key for _, link in nav.pickable()])

    def test_mores_foot_holds_edit_tabs_theme_and_the_version(self):
        html = self.get('/')
        foot = html[html.index('<div class="more-foot">'):html.index('</template>')]
        self.assertLess(foot.index('data-edit-tabs'), foot.index('data-theme-open'))
        self.assertLess(foot.index('data-theme-open'), foot.index('ChannelBin v'))


class SettingsDisplayTests(_Page):
    def _row(self, pref):
        html = self.get('/settings')
        start = html.index(f'data-pref="{pref}"')
        return html[start:html.index('</button>', start)]

    def test_theme_opens_its_dialog(self):
        row = self._row('theme')
        self.assertIn('data-tier="basic"', row)
        self.assertIn('Default: <code>System</code>', row)
        self.assertIn('data-theme-open', row)

    def test_phone_tabs_says_what_is_on_the_bar(self):
        self.save({'tabs': ['guide', 'logs'], 'more': 0})
        row = self._row(nav.TAB_PREF)
        self.assertIn('<span data-tabs-now>More, Guide, Logs</span>', row)
        self.assertIn('Default: <code>Home, Guide, Search, Sports, Accounts, More</code>', row)
        self.assertIn('data-edit-tabs', row)



class StylesheetTests(unittest.TestCase):
    def setUp(self):
        self.css = _read('static/css/style.css')

    def rule(self, selector):
        start = self.css.index('\n' + selector)
        return self.css[start:self.css.index('}', start)]

    def test_the_bar_holds_as_many_buttons_as_were_chosen(self):
        block = self.css[self.css.index('  .tabbar {\n'):]
        block = block[:block.index('}')]
        self.assertIn('grid-auto-flow: column; grid-auto-columns: minmax(0, 1fr)', block)
        self.assertNotIn('repeat(6', block)

    def test_no_name_on_the_bar_or_in_more_is_cut_off(self):
        for selector in ('.tab-btn .tb-t {', '.more-grid .nav-link .nav-t {'):
            rule = self.rule(selector)
            self.assertIn('160cqi / var(--n, 8)', rule, selector)
            self.assertIn('overflow-wrap: anywhere', rule, selector)

    def test_mores_tiles_are_four_across_and_fit_their_column(self):
        self.assertIn('grid-template-columns: repeat(4, minmax(0, 1fr))', self.rule('.more-grid {'))

    def test_the_sidebars_foot_stays_on_a_short_window(self):
        self.assertIn('position: sticky', self.rule('.side-foot { position'))
        self.assertIn('background: var(--bg-side)', self.rule('.side-foot { position'))


if __name__ == '__main__':
    unittest.main()
