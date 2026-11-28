"""The Arrange page against the design that produced it (mockup 67, dev/docs/DESIGN.md 3 and 11,
dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1800). Each case is a decision a careless
edit would quietly undo:

  * The page uses the shared components: `.page-head` with a `<- IPTV Output` back link, the
    closed About, `.gd-statezone`, the toolbar's search and chips, `.gd-sections` of `.card`s,
    and every table a `table.tbl.tbl-cards` inside `.table-scroll` whose cells carry
    `data-label`, so a phone gets cards.
  * A category's name is not a `.card-head h2`, which upper-cases: a player shows it exactly as
    written.
  * The server renders the resting state: every category closed, nothing filtered.
  * The page is reached from the IPTV Output page's Channels card.
  * The script asks nothing with the native dialogs and saves only through jsonFetch.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_iptv_output_arrange_conformance
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

from app import db, output_arrangement  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ArrangePageConformanceTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        add_login('tv', 'tv-secret')
        account = make_account('Acct')
        make_channel(account, name='Alpha', in_guide=True, category_name='News')
        make_channel(account, name='Bravo', in_guide=True, category_name='Sports')
        db.session.commit()
        output_arrangement.reconcile()
        self.html = self.t.client.get('/iptv-output/arrange').get_data(as_text=True)

    def test_shared_shell(self):
        h = self.html
        self.assertIn('<div class="page-head">', h)
        self.assertRegex(h, r'<a class="btn" href="/iptv-output">\s*<svg class="icon" data-icon="back"[^>]*>.*?</svg>\s*IPTV Output</a>')
        self.assertIn('<details class="page-about">', h)
        self.assertNotIn('<details class="page-about" open', h)
        self.assertIn('class="gd-statezone" id="oa-bar"', h)
        self.assertIn('class="toolbar of-tools"', h)
        self.assertIn('class="search" id="oa-q"', h)
        self.assertIn('class="gd-sections" id="oa-list"', h)

    def test_every_table_turns_into_cards_on_a_phone(self):
        tables = re.findall(r'<div class="table-scroll"><table class="([^"]+)">(.*?)</table>', self.html, re.S)
        self.assertEqual(len(tables), 2)
        for cls, body in tables:
            self.assertEqual(cls, 'tbl tbl-cards rl-tbl')
            tbody = body.split('<tbody>')[1]
            for td in re.findall(r'<td\b[^>]*>', tbody):
                self.assertIn('data-label=', td)

    def test_a_category_name_is_not_an_uppercased_heading(self):
        heads = re.findall(r'<div class="card-head oa-head">(.*?)<div class="card-body">', self.html, re.S)
        self.assertEqual(len(heads), 2)
        for head in heads:
            self.assertNotIn('<h2', head)
            self.assertIn('<span class="oa-name">', head)

    def test_the_resting_state_is_rendered(self):
        self.assertEqual(len(re.findall(r'class="card oa-cat[^"]*\bopen\b', self.html)), 0)
        self.assertEqual(re.findall(r'class="chip active"[^>]*data-show="(\w+)"', self.html), ['all'])
        self.assertRegex(self.html, r'<div class="card" id="oa-none" hidden>')

    def test_reached_from_the_channels_card(self):
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        card = page.split('id="of-channels"')[1].split('class="card-body')[0]
        self.assertIn('href="/iptv-output/arrange"', card)

    def test_the_script_uses_the_shared_helpers(self):
        with open(os.path.join(REPO, 'static', 'js', 'iptv-output-arrange.js'), encoding='utf-8') as fh:
            js = fh.read()
        self.assertNotRegex(js, r'\b(confirm|alert|prompt)\(')
        self.assertNotIn('fetch(', js.replace('jsonFetch(', ''))
        self.assertIn('buildModal(', js)
        self.assertIn('swapFromServer(', js)
        self.assertIn('confirmModal(', js, 'forgetting a category asks first, in the shared dialog')

    def test_moving_controls(self):
        """A category's arrows are icon buttons from the registry, beside its menu; making a
        category is a toolbar button (dev/changelog/1802, mockup 67)."""
        heads = re.findall(r'<div class="card-head-actions oa-acts">(.*?)</div>\s*</div>\s*<div class="card-body">',
                           self.html, re.S)
        self.assertEqual(len(heads), 2)
        for head in heads:
            self.assertRegex(head, r'<button class="btn btn-sm btn-icon" data-act="cat-up"[^>]*>\s*<svg class="icon" data-icon="move-up"')
            self.assertRegex(head, r'<button class="btn btn-sm btn-icon" data-act="cat-down"[^>]*>\s*<svg class="icon" data-icon="move-down"')
        tools = self.html.split('id="oa-tools"')[1].split('id="oa-list"')[0]
        self.assertRegex(tools, r'<button class="btn" data-act="cat-new">\s*<svg class="icon" data-icon="add"')

    def test_a_rows_moving_controls(self):
        """A channel's arrows are the same icon buttons, on one line with its menu in the row's
        last cell (dev/changelog/1803, mockup 67)."""
        cells = re.findall(r'<td data-label="" class="of-prev">(.*?)</td>', self.html, re.S)
        self.assertEqual(len(cells), 2)
        for cell in cells:
            self.assertRegex(cell, r'^<span class="oa-acts oa-rowacts">\s*<button class="btn btn-sm btn-icon" '
                                   r'data-act="item-up"[^>]*>\s*<svg class="icon" data-icon="move-up"')
            self.assertRegex(cell, r'data-act="item-down"[^>]*>\s*<svg class="icon" data-icon="move-down"')
            self.assertIn('<span class="menu-wrap">', cell)

    def test_arranging_for_a_login(self):
        """"Arranging for" is a select on the bar, before its sentence, with Everyone first; a
        login's own marks are the paused badge, its way back on the bar is a small button, and
        each login on the IPTV Output page links to its version from its menu
        (DESIGN-output-feed.md 16.10, mockup 67, dev/changelog/1804)."""
        bar = self.html.split('<div class="gd-actionbar">')[1].split('</div>')[0]
        self.assertRegex(bar, r'^\s*<label class="oa-for">Arranging for <select class="form-control" id="oa-who"')
        self.assertRegex(bar, r'<option value="" selected>Everyone</option>')
        self.assertLess(bar.index('oa-for'), bar.index('gd-ab-msg'))
        from app.database import OutputCategory, OutputFeedLogin
        login = OutputFeedLogin.query.one().id
        cat = OutputCategory.query.filter_by(source_name='Sports').one().id
        output_arrangement.move_category(cat, 'top', None, login)
        output_arrangement.rename_category(cat, 'Games', login)
        db.session.remove()
        h = self.t.client.get(f'/iptv-output/arrange?login={login}').get_data(as_text=True)
        self.assertRegex(h, r'<span class="badge b-paused tip-plain" data-tip="[^"]*">Own name for Main login</span>')
        self.assertRegex(h, r'<div class="gd-ab-actions">\s*<button class="btn btn-sm" data-act="back-cats">')
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertRegex(page, rf'<a class="menu-item" href="/iptv-output/arrange\?login={login}">Arrange for this login')


if __name__ == '__main__':
    unittest.main()
