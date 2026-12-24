"""Tier 0 - util.js::initTabs(), the one helper behind every strip of tabs (design/standard.md
4.5, dev/changelog/1963), driven in a real DOM.

A strip that jumped back to its first tab after a choice was a finding of the first mockup
round (dev/changelog/1952). So a strip keeps its place, shows its chosen tab on open, fades the side that has
more, and - for a page whose tabs are views - gives each tab its own address and a working
back button. jsdom computes no layout, so the harness gives the strip its widths by hand; how
the fade looks is browser work.

  python3 -m unittest tests.test_init_tabs_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'init_tabs.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is None:
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
        _RESULT = json.loads(proc.stdout)
    return _RESULT


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class InitTabsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_chosen_tab_is_scrolled_into_view_on_open(self):
        """The fourth of five 100px tabs in a 300px strip: 124px of scroll shows all of it."""
        self.assertEqual(self.obs['plainOpen']['scrollLeft'], 124)
        self.assertTrue(self.obs['plainOpen']['fadeL'])
        self.assertTrue(self.obs['plainOpen']['fadeR'])

    def test_choosing_a_tab_does_not_jump_the_strip_back(self):
        after = self.obs['plainAfterClick']
        self.assertEqual(after['active'], ['c'])
        self.assertEqual(after['scrollLeft'], 124)

    def test_a_strip_with_no_onselect_chooses_nothing_itself(self):
        """Pages that switch their own tabs keep doing so; initTabs only keeps the place."""
        self.assertTrue(self.obs['plainChoseNothing'])

    def test_each_tab_has_its_own_address(self):
        self.assertEqual(self.obs['addrAfterE']['active'], ['e'])
        self.assertEqual(self.obs['addrAfterE']['search'], '?x=1&tab=e')
        self.assertEqual(self.obs['addrAfterB']['search'], '?x=1&tab=b')
        self.assertEqual(self.obs['addrAfterB']['length'], self.obs['addrAfterE']['length'] + 1)
        # Read after the back button below, which chose tab e again.
        self.assertEqual(self.obs['ariaSelected'], ['false', 'false', 'false', 'false', 'true'])

    def test_back_goes_to_the_previous_tab(self):
        self.assertEqual(self.obs['addrAfterBack']['search'], '?x=1&tab=e')
        self.assertEqual(self.obs['addrAfterBack']['active'], ['e'])
        self.assertEqual(self.obs['picked'], [['e', False], ['b', False], ['e', True]])

    def test_back_to_the_opening_address_goes_to_the_tab_it_opened_on(self):
        """The page opened on an address with no tab, and the server chose the third tab for it
        (a channel page's history link opens History): back to that address chooses the third
        again, not the first (dev/changelog/2100)."""
        self.assertEqual(self.obs['addrBackToLanding']['search'], '?x=1')
        self.assertEqual(self.obs['addrBackToLanding']['active'], ['c'])

    def test_a_second_call_wires_nothing_twice(self):
        """Two initTabs() calls on one strip still give one onSelect per click."""
        self.assertEqual(len(self.obs['picked']), 3)

    def test_a_go_link_chooses_its_tab_and_brings_its_card_into_view(self):
        """A big number (a div) opens its tab where it stands, and the card it is about."""
        tile = self.obs['goTile']
        self.assertTrue(tile['prevented'])
        self.assertEqual(tile['picked'], ['c'])
        self.assertIn('view=c', tile['search'])
        self.assertEqual(tile['scrolled'], ['card-c'])

    def test_a_go_link_with_no_card_goes_back_to_the_top(self):
        chip = self.obs['goChip']
        self.assertTrue(chip['prevented'])
        self.assertEqual(chip['picked'], ['c', 'd'])
        self.assertEqual(chip['scrolled'], ['card-c', 'top'])

    def test_enter_on_a_go_button_chooses_it(self):
        self.assertEqual(self.obs['goKey'], ['c', 'd', 'c'])

    def test_ctrl_click_opens_the_tab_in_a_new_tab(self):
        """A div has no address of its own, so it is given its tab's; a link keeps its own and
        the browser opens it."""
        tile = self.obs['goCtrlTile']
        self.assertTrue(tile['prevented'])
        self.assertEqual(len(tile['opened']), 1)
        self.assertIn('view=c', tile['opened'][0])
        self.assertEqual(tile['picked'], ['c', 'd', 'c'])
        chip = self.obs['goCtrlChip']
        self.assertFalse(chip['prevented'])
        self.assertEqual(chip['opened'], tile['opened'])
        self.assertEqual(chip['picked'], ['c', 'd', 'c'])



class OneTabJumpTests(unittest.TestCase):
    """`data-tab-go` is chosen by initTabs' goLinks and by nothing else. Four pages each wrote
    the click themselves (the account page, IPTV Output, Sports, a group's page), one without
    the new-tab check and three without the keys (dev/changelog/2272)."""

    JS_DIR = os.path.join(REPO, 'static', 'js')

    def _scripts(self):
        for dirpath, _dirs, files in os.walk(self.JS_DIR):
            for name in sorted(files):
                if name.endswith('.js'):
                    path = os.path.join(dirpath, name)
                    with open(path, encoding='utf-8') as fh:
                        yield os.path.relpath(path, REPO), fh.read()

    def test_only_util_js_reads_which_tab_a_link_goes_to(self):
        own = [rel for rel, text in self._scripts()
               if 'dataset.tabGo' in text and rel != 'static/js/util.js']
        self.assertEqual(own, [], 'pass goLinks: true to initTabs() instead of reading '
                                  'data-tab-go in a click handler')

    def test_every_page_with_such_a_link_asks_for_golinks(self):
        """A template that writes data-tab-go belongs to a script that passes goLinks; without
        it the link would only ever follow its href and reload the page."""
        import re
        pages = {'templates/account_detail.html': 'account-detail.js',
                 'templates/iptv_output.html': 'iptv-output.js',
                 'templates/_iptv_output_parts.html': 'iptv-output.js',
                 'templates/sports_league.html': 'sports.js',
                 'templates/channels/group_detail.html': 'group-detail.js',
                 'templates/channels/detail.html': 'channel-detail.js',
                 'templates/ai_mcp.html': 'ai-mcp.js'}
        scripts = dict(self._scripts())
        found = set()
        for dirpath, _dirs, files in os.walk(os.path.join(REPO, 'templates')):
            for name in files:
                path = os.path.join(dirpath, name)
                with open(path, encoding='utf-8') as fh:
                    if 'data-tab-go' in fh.read():
                        found.add(os.path.relpath(path, REPO))
        self.assertEqual(found, set(pages), 'a template gained or lost a data-tab-go link: '
                                            'name its script here')
        for script in sorted(set(pages.values())):
            text = scripts['static/js/' + script]
            self.assertTrue(re.search(r'goLinks:\s*true', text), f'{script} writes data-tab-go '
                            'links and never passes goLinks: true to initTabs()')


if __name__ == '__main__':
    unittest.main()
