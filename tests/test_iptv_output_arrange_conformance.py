"""Channels on the IPTV output against the design that produced it (mockup 76, dev/docs/DESIGN.md
3 and 11, dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1867). Each case is a decision a
careless edit would quietly undo:

  * The list page is the Channel Groups list: `.grp-list-compact` of `.grp-item` rows, each with
    an expand arrow, its kind icon, its name, one line of counts, its switch, its arrows and its
    menu, and a view-only table that turns into cards on a phone.
  * Its head has the back link and New category as the primary button; the About links the TV
    Guide; the toolbar has the search, Sort categories by and Arranging for, and the All /
    Hidden / Cannot play chips sit under it.
  * The server renders the resting state: every row closed, nothing filtered.
  * A category's page is the channel group page's Channels card: a `.gd-table`, the + Filter bar,
    the Columns popover, the phone's Sort and Filters chips, and a boot block its script draws
    from.
  * The IPTV Output page's card is a summary with the two buttons, and stays usable while there
    is no login.
  * The scripts ask nothing with the native dialogs and save only through jsonFetch.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_iptv_output_arrange_conformance
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

from app import db, output_arrangement  # noqa: E402
from app.database import OutputCategory, OutputFeedLogin  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(path):
    with open(os.path.join(REPO, path), encoding='utf-8') as fh:
        return fh.read()


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        add_login('tv', 'tv-secret')
        account = make_account('Acct')
        make_channel(account, name='Alpha', in_guide=True, category_name='News')
        make_channel(account, name='Bravo', in_guide=True, category_name='Sports')
        make_channel(account, name='Charlie', in_guide=True, category_name='Sports').on_output = False
        db.session.commit()
        output_arrangement.reconcile()
        self.made = output_arrangement.make_category('Locals')['id']
        db.session.remove()
        self.html = self.t.client.get('/iptv-output/arrange').get_data(as_text=True)

    def cat_id(self, source):
        return OutputCategory.query.filter_by(source_name=source).one().id


class ListPageConformanceTests(_Case):
    def test_shared_shell(self):
        h = self.html
        self.assertIn('<title>Channels on the IPTV output - ChannelBin</title>', h)
        self.assertRegex(h, r'<h1>Channels on the IPTV output <span class="badge')
        head = h.split('<div class="page-head">')[1].split('<template data-about-text')[0]
        self.assertRegex(head, r'<a class="ph-back" href="/iptv-output">\s*<svg class="icon" data-icon="back"[^>]*>.*?</svg>\s*IPTV Output</a>')
        self.assertRegex(head, r'<button class="btn btn-primary" data-act="cat-new">\s*<svg class="icon" data-icon="add"')
        about = h.split('<template data-about-text')[1].split('</template>')[0]
        self.assertIn('href="/guide">TV Guide</a>', about)
        self.assertIn('class="gd-statezone" id="oa-bar"', h)
        tools = h.split('id="oa-tools"')[1].split('id="oa-chips"')[0]
        self.assertIn('class="search" id="oa-q"', tools)
        self.assertIn('id="oa-sort"', tools)
        self.assertIn('id="oa-who"', tools)
        self.assertIn('class="sec-head" id="oa-sec"', h)
        self.assertIn('class="grp-list-compact" id="oa-list"', h)

    def test_the_chips_are_the_channels_cards(self):
        chips = re.findall(r'data-show="(\w+)"[^>]*>([^<]+)<span class="n">(\d+)</span>', self.html)
        self.assertEqual(chips, [('all', 'All', '3'), ('hidden', 'Hidden', '1'), ('problem', 'Cannot play', '0')])
        self.assertRegex(self.html, r'data-show="problem"[^>]* disabled>')

    def test_a_category_is_a_group_list_row(self):
        rows = re.findall(r'<div class="grp-item oa-catrow"(.*?)\n  </div>\n', self.html, re.S)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertIn('<button type="button" class="grp-expand" data-act="toggle"', row)
            self.assertIn('<span class="grp-kind tip-plain"', row)
            self.assertIn('<span class="grp-name">', row)
            self.assertIn('<span class="grp-meta">', row)
            self.assertRegex(row, r'<label class="switch oa-catsw tip-plain"[^>]*><input type="checkbox" data-act="cat-shown"')
            self.assertRegex(row, r'<button class="btn btn-sm btn-icon oa-arrow" data-act="cat-up"[^>]*>\s*<svg class="icon" data-icon="move-up"')
            self.assertRegex(row, r'<button class="btn btn-sm btn-icon oa-arrow" data-act="cat-down"[^>]*>\s*<svg class="icon" data-icon="move-down"')
            self.assertRegex(row, r'<a class="menu-item" href="/iptv-output/arrange/\d+">Open')
        news = self.html.split(f'data-cat="{self.cat_id("News")}"')[1]
        self.assertIn('<span class="grp-meta">1 channel · #1</span>', news)
        self.assertIn('data-health="st-ok"', self.html.split('class="grp-item oa-catrow" data-cat="')[1][:60])
        # A category with nothing sent says why, and is drawn back from the rest.
        locals_row = self.html.split(f'data-cat="{self.made}" data-health="st-none" data-sent="0"')[1]
        self.assertIn('<span class="grp-meta">Not sent: nothing in it</span>', locals_row)

    def test_every_table_turns_into_cards_on_a_phone(self):
        tables = re.findall(r'<div class="table-scroll"><table class="([^"]+)">(.*?)</table>', self.html, re.S)
        self.assertEqual(len(tables), 2)
        for cls, body in tables:
            self.assertEqual(cls, 'grp-mtable tbl-cards oa-prev')
            for td in re.findall(r'<td\b[^>]*>', body.split('<tbody>')[1]):
                self.assertIn('data-label=', td)

    def test_the_resting_state_is_rendered(self):
        self.assertEqual(len(re.findall(r'<div class="grp-detail">', self.html)), 0)
        self.assertEqual(len(re.findall(r'<div class="grp-detail" hidden>', self.html)), 2)
        self.assertEqual(re.findall(r'class="chip tip-plain active"[^>]*data-show="(\w+)"', self.html), ['all'])
        self.assertIn('<div class="empty-state" id="oa-none" hidden>', self.html)
        self.assertNotIn('aria-expanded="true"', self.html)

    def test_the_sort_setting(self):
        """Manual has no direction; a keyed sort names its direction on a button beside it."""
        order = self.html.split('<span id="oa-order">')[1].split('</span></span>')[0]
        self.assertIn('<option value="manual" selected>Manual</option>', order)
        self.assertNotIn('oa-dir', order)
        output_arrangement.set_category_sort('changed', -1)
        db.session.remove()
        h = self.t.client.get('/iptv-output/arrange').get_data(as_text=True)
        order = h.split('<span id="oa-order">')[1].split('</span></span>')[0]
        self.assertIn('<option value="changed" selected>Date changed</option>', order)
        self.assertRegex(order, r'<button type="button" class="btn oa-dir" data-act="oa-sort-dir" data-dir="-1"[^>]*>Newest first')

    def test_arranging_for_a_login(self):
        """"Arranging for" is a select in the toolbar, with Everyone first; a login's own marks
        are the paused badge, and its way back is a button on its notice; each login on the IPTV
        Output page links to its version from its menu (16.10, dev/changelog/1804)."""
        self.assertRegex(self.html, r'<label class="oa-for" id="oa-pick">Arranging for <select class="form-control" id="oa-who"')
        self.assertRegex(self.html, r'<option value="" selected>Everyone</option>')
        login = OutputFeedLogin.query.one().id
        cat = self.cat_id('Sports')
        output_arrangement.move_category(cat, 'top', None, login)
        output_arrangement.rename_category(cat, 'Games', login)
        db.session.remove()
        h = self.t.client.get(f'/iptv-output/arrange?login={login}').get_data(as_text=True)
        self.assertRegex(h, r'<span class="badge b-paused tip-plain" data-tip="[^"]*">Own for Main login</span>')
        self.assertRegex(h, r'<div class="notice-btns"><button class="btn btn-sm" data-act="back-cats">')
        self.assertIn('id="oa-sort" data-was="manual" aria-label="Sort categories by" disabled', h)
        self.assertIn(f'href="/iptv-output/arrange/{cat}?login={login}"', h)
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertRegex(page, rf'<a class="menu-item" href="/iptv-output/arrange\?login={login}">Arrange for this login')


class CategoryPageConformanceTests(_Case):
    def page(self, source, login=None):
        db.session.remove()
        url = f'/iptv-output/arrange/{self.cat_id(source)}' + (f'?login={login}' if login else '')
        return self.t.client.get(url)

    def test_the_group_pages_channels_card(self):
        h = self.page('Sports').get_data(as_text=True)
        self.assertIn('<title>Sports - Channels on the IPTV output - ChannelBin</title>', h)
        self.assertRegex(h, r'<a class="ph-back" href="/iptv-output/arrange">\s*<svg class="icon" data-icon="back"[^>]*>.*?</svg>\s*Channels on the IPTV output</a>')
        self.assertIn('<div class="gd-title"><h2>Sports</h2>', h)
        self.assertIn('<div class="card" data-section="channels" id="ct-card">', h)
        self.assertIn('<table class="gd-table" id="ct-table">', h)
        self.assertIn('<div class="chips gd-phone-hide" id="ct-chips">', h)
        self.assertIn('<div class="menu" id="ct-colmenu">', h)
        self.assertIn('<div class="toolbar gd-phonebar">', h)
        self.assertIn('<div class="gm-list ct-list" id="ct-list">', h)
        for script in ('filter-bar.js', 'column-picker.js', 'live-preview.js', 'iptv-output-category.js'):
            self.assertIn(f'/static/js/{script}', h)
        self.assertRegex(h, r'<select class="form-control" id="ct-order" data-was="provider" aria-label="Players get them by">')

    def test_the_boot_block_carries_each_channels_facts(self):
        h = self.page('Sports').get_data(as_text=True)
        boot = json.loads(h.split('<script type="application/json" id="ct-boot">')[1].split('</script>')[0])
        self.assertEqual([(r['name'], r['status'], r['num']) for r in boot['items']],
                         [('Bravo', 'in', '2'), ('Charlie', 'off', '')])
        bravo = boot['items'][0]
        self.assertEqual(bravo['switch']['can'], True)
        self.assertEqual(bravo['plays']['account']['name'], 'Acct')
        self.assertEqual(len(bravo['previews']), 1)
        self.assertEqual(boot['columns_pref'], 'iptv_output_category_columns')
        self.assertEqual(sorted(boot['status_words']), ['cathid', 'in', 'off', 'problem', 'unlisted'])

    def test_a_gone_category_is_not_found(self):
        self.assertEqual(self.t.client.get('/iptv-output/arrange/9999').status_code, 404)

    def test_an_empty_category_says_how_to_fill_it(self):
        h = self.t.client.get(f'/iptv-output/arrange/{self.made}').get_data(as_text=True)
        self.assertNotIn('id="ct-card"', h)
        self.assertIn('Nothing is in it. Put a channel here from its menu', h)

    def test_a_login_cannot_change_everyones_settings_here(self):
        login = OutputFeedLogin.query.one().id
        h = self.page('Sports', login).get_data(as_text=True)
        self.assertIn('id="ct-order" data-was="provider" aria-label="Players get them by" disabled', h)
        self.assertRegex(h, r'data-act="cat-hide" aria-disabled="true"')
        boot = json.loads(h.split('id="ct-boot">')[1].split('</script>')[0])
        self.assertFalse(boot['items'][0]['switch']['can'])
        self.assertIn('Choose channels', boot['items'][0]['switch']['tip'])


class OutputCardTests(_Case):
    """The IPTV Output page's first big number is the summary of this list (design/standard.md
    4.6): what players get, what is hidden and what cannot play, counted as this page counts
    them, and it opens this page."""

    def tile(self, page):
        start = page.index('<div class="stat-row row-4" id="of-stats"')
        return page[start:page.index('</div>\n', page.index('class="m-s"', start))]

    def test_the_number_is_a_summary_that_opens_the_list(self):
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        tile = self.tile(page)
        self.assertIn('data-href="/iptv-output/arrange"', tile)
        self.assertIn('Players get 2 channels in 2 categories:', tile)
        self.assertIn('Hidden: 1 channel, off the output', tile)
        self.assertIn('<div class="m-v">2</div>', tile)
        self.assertIn('<a class="tab" href="/iptv-output/arrange">Channels <span class="count">2</span></a>', page)
        self.assertNotIn('<table', tile)
        self.assertNotIn('id="of-rows"', page)

    def test_with_no_login_it_says_what_it_will_offer_and_stays_usable(self):
        OutputFeedLogin.query.delete()
        db.session.commit()
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        tile = self.tile(page)
        self.assertIn('Channels it will offer', tile)
        self.assertIn('Players would get', tile)
        self.assertNotIn('inert', page[page.index('id="of-stats"'):].split('>')[0])


class ScriptTests(unittest.TestCase):
    def test_the_scripts_use_the_shared_helpers(self):
        for name in ('iptv-output-arrange.js', 'iptv-output-category.js', 'column-picker.js'):
            js = _read(f'static/js/{name}')
            self.assertNotRegex(js, r'\b(confirm|alert|prompt)\(', name)
            self.assertNotIn('fetch(', js.replace('jsonFetch(', ''), name)
        arrange = _read('static/js/iptv-output-arrange.js')
        self.assertIn('swapFromServer(', arrange)
        self.assertIn('confirmModal(', arrange)
        self.assertIn('bindNavClicks(', arrange, 'a row opens its page as a link would, new tab included')
        category = _read('static/js/iptv-output-category.js')
        self.assertIn('createFilterBar(', category)
        self.assertIn('createColumnPicker(', category)
        self.assertIn("readBootJson('ct-boot'", category)


if __name__ == '__main__':
    unittest.main()
