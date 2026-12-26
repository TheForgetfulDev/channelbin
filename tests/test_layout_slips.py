"""Layout and wording slips browser checks found on pages that had already shipped, each
held here by the stylesheet's own text, a page's render or its script in jsdom
(dev/changelog/2354 to 2357). Throwaway temp SQLite DB - never the live dvr.db.

dev/docs/BUGS.md 2026-12-26: Search's box left a phone's screen with the list; a banner's dot
ended a line; a renamed page kept its old name on the tab.

  python3 -m unittest tests.test_layout_slips
"""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

from app import channel_collections as cc, db  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


def _read(*parts):
    with open(os.path.join(REPO, *parts), encoding='utf-8') as fh:
        return fh.read()


def _rule(css, selector):
    """The body of the first rule whose selector is exactly `selector`."""
    found = re.search(r'(?m)^\s*' + re.escape(selector) + r'\s*\{([^}]*)\}', css)
    assert found, f'no rule for {selector}'
    return found.group(1)


class SearchBoxSticksOnAPhoneTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-26 (issue 387): the box and chip row were sticky inside a
    parent one filter row taller than themselves, so they left the screen with the list."""

    def setUp(self):
        self.css = _read('static', 'css', 'channel-search.css')
        start = self.css.index('@media (max-width: 960px) {')
        self.phone = self.css[start:self.css.index('@media', start + 1)]
        start = self.css.index('@media (max-width: 960px) and (max-height: 500px) {')
        self.sideways = self.css[start:self.css.index('/* ── Schedule selected', start)]

    def test_the_parent_of_what_sticks_is_no_box_on_a_phone(self):
        self.assertIn('display: contents', _rule(self.phone, '.cs-bar'))
        stick = _rule(self.phone, '.cs-stick')
        self.assertIn('position: sticky', stick)
        # The grain pills slide under the top bar by their measured height; the box stays.
        self.assertIn('top: calc(var(--topnav-h) - var(--cs-stick-lead, 0px))', stick)
        js = _read('static', 'js', 'channel-search.js')
        self.assertIn("setProperty('--cs-stick-lead'", js)
        self.assertIn('new ResizeObserver(syncStickLead).observe(stickEl)', js)

    def test_the_two_halves_draw_the_card_between_them(self):
        top = _rule(self.phone, '.cs-bar.nav-panel .cs-stick')
        bottom = _rule(self.phone, '.cs-bar.nav-panel .well')
        self.assertIn('border: 1px solid var(--border); border-bottom: none', top)
        self.assertIn('border: 1px solid var(--border); border-top: none', bottom)
        for half in (top, bottom):
            self.assertIn('background-color: var(--bg1)', half)
        self.assertNotIn('margin-top', bottom, 'a gap between the halves shows the page through the card')

    def test_held_sideways_the_card_is_one_box_again_and_nothing_sticks(self):
        self.assertIn('display: flex', _rule(self.sideways, '.cs-bar'))
        self.assertIn('display: contents', _rule(self.sideways, '.cs-stick'))
        card = _rule(self.sideways, '.cs-bar.nav-panel')
        self.assertIn('position: static', card, 'the desktop rule makes the whole card sticky')
        well = _rule(self.sideways, '.cs-bar.nav-panel .well')
        self.assertIn('border: none', well)
        self.assertIn('background-color: transparent', well)


class SearchBannersAboveTheControlsTests(unittest.TestCase):
    def test_every_action_banner_is_above_the_search_card(self):
        page = _read('templates', 'channels', 'search.html')
        card = page.index('id="cs-bar"')
        for bar in ('replace-bar', 'rule-bar', 'coll-bar'):
            self.assertLess(page.index(f'id="{bar}"'), card, bar)
        self.assertLess(card, page.index('class="cb-all"'))


class SharedStyleTests(unittest.TestCase):
    def setUp(self):
        self.css = _read('static', 'css', 'style.css')

    def test_a_banners_dot_belongs_to_the_part_after_it_and_is_cut_at_a_line_start(self):
        row = _rule(self.css, '.banner-parts')
        self.assertIn('margin-left: calc(-1 * var(--dot-w))', row)
        self.assertIn('clip-path: inset(-4px -4px -4px var(--dot-w))', row)
        self.assertIn('padding-left: var(--dot-w)', _rule(self.css, '.banner-parts > *'))
        self.assertIn('width: var(--dot-w)', _rule(self.css, '.banner-parts > *::before'))
        self.assertNotIn('.banner-parts > span:not(:last-child)::after', self.css)

    def test_a_dimmed_row_is_darker_and_dashed(self):
        self.assertIn('background: var(--bg0)', _rule(self.css, '.gd-table tr.row-off'))
        # Collapsed borders: a dashed top loses to the solid bottom of the row above, so the
        # dash is the bottom edge of the row and of the one before it.
        self.assertIn('.gd-table tr.row-off > td, .gd-table tr:has(+ tr.row-off) > td { border-bottom-style: dashed; }', self.css)
        self.assertIn('table.pcard.gd-table tbody > tr.row-off { background: var(--bg0); border-top-style: dashed; }', self.css)
        for width in ('900', '1100'):   # the same card in a narrow desktop column
            self.assertIn(f'table.pcard.gd-table.cards-under-{width} tbody > tr.row-off {{ background: var(--bg0); '
                          'border-top-style: dashed; }', self.css)

    def test_a_detail_headers_one_line_shows_it_was_cut(self):
        lede = [body for body in re.findall(r'\.page-head\.ph-detail \.page-lede\s*\{([^}]*)\}', self.css) if 'nowrap' in body]
        self.assertEqual(len(lede), 1)
        self.assertIn('text-overflow: ellipsis', lede[0])

    def test_the_page_ends_with_room_for_the_back_to_top_button(self):
        # Never over a page's own end: Search under its selection bar.
        self.assertIn('body:not(.has-selbar):has(.to-top:not([hidden])) .main '
                      '{ padding-bottom: calc(var(--shell-bottom) + 72px); }', self.css)
        self.assertIn('body:not(.has-selbar):has(.to-top:not([hidden])):has(.page-actbar) .main { padding-bottom: '
                      'calc(var(--actbar-room) + var(--shell-bottom) + 56px); }', self.css)

    def test_a_collections_line_wraps_on_a_phone(self):
        self.assertIn('#coll-list .band-row .row-sub { white-space: normal; }', self.css)


class CollectionsListWordsTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        account = make_account('Acct')
        cc.make_collection('Picks', None, [make_channel(account, name='Cinema').id])
        db.session.commit()

    def test_no_failed_channel_is_not_in_zero_collections(self):
        html = self.t.client.get('/channel-collections').get_data(as_text=True)
        self.assertIn('Failed their last check', html)
        self.assertIn('In no channel collection<', html)
        self.assertNotIn('In 0 channel collection', html)


@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
@unittest.skipIf(shutil.which('node') is None, 'node not on PATH')
class RenamedPageTitleTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-26: a rename swapped the heading from the server and left the
    old name on the browser tab until a reload."""

    def test_the_tab_takes_the_fresh_pages_title_and_no_other_pages(self):
        proc = subprocess.run([shutil.which('node'), os.path.join(REPO, 'tests', 'support', 'swap_title.mjs'), REPO],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got = json.loads(proc.stdout)
        self.assertEqual(got['errors'], [])
        self.assertEqual(got['own'], {'title': 'Films - Channels on the IPTV output - ChannelBin', 'heading': 'Films'})
        self.assertEqual(got['other']['heading'], 'Another page')
        self.assertEqual(got['other']['title'], 'Films - Channels on the IPTV output - ChannelBin',
                         'a region read from another page does not rename this one')
        self.assertEqual(got['redirected']['title'], 'Films - Channels on the IPTV output - ChannelBin',
                         'a request sent on to the sign-in page does not rename this one')


if __name__ == '__main__':
    unittest.main()
