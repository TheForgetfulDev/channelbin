"""Channels on the IPTV output against the design that produced it (design/standard.md, mockup 88,
dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1867, 1980). Each case is a decision a careless
edit would quietly undo:

  * The list page is the IPTV Output page's Channels tab: the page's own header (its title, the On
    chip, its one line and About) and tab strip, Channels chosen and every other tab a link back to
    its panel, then one card holding the categories as a band list (design/standard.md 3.3).
  * The card's list bar has the search, the All / Hidden / Cannot play / Low score chips, Arranging
    for and the shared Sort with Manual; New category is in the card's head.
  * A category is a band row: its kind's icon tile, its name over its kind and counts, its one
    badge, its switch, its arrows and its menu, with no arrow at its end and no expander (a search
    or a chip lists what it finds under the row), and a category no player is sent is the quieter
    row.
  * The server renders the resting state: nothing found, nothing filtered.
  * Low score counts what players get from a channel scoring in the failing band, and the IPTV
    Output page's Needs attention number opens the tab on the chip that finds what it counts.
  * A category's page is the channel group page's Channels card: a `.gd-table`, the + Filter bar,
    the Columns popover, the phone's Sort and Filters chips, and a boot block its script draws
    from.
  * The IPTV Output page's card is a summary with the two buttons, and stays usable while there
    is no login.
  * The scripts ask nothing with the native dialogs and save only through jsonFetch.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_iptv_output_arrange_conformance
"""
import html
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
from app.database import Channel, OutputCategory, OutputFeedLogin  # noqa: E402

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
    def card(self, h=None):
        h = h or self.html
        return h.split('<section class="card band-list" id="oa-card">')[1].split('</section>')[0]

    def rows(self, h=None):
        return re.findall(r'<div class="oa-catrow" (data-cat="\d+".*?)\n    </div>\n', self.card(h), re.S)

    def test_the_output_pages_header_and_tabs(self):
        h = self.html
        self.assertIn('<title>Channels on the IPTV output - ChannelBin</title>', h)
        head = h.split('<div class="page-head">')[1].split('<template data-about-text')[0]
        self.assertRegex(head, r'<h1>IPTV Output <span class="badge b-sched[^>]*>Beta</span> <a class="badge b-done tip-plain of-power" href="/iptv-output\?tab=settings"')
        self.assertIn('<p class="page-lede">Serve your channels to IPTV players like TiviMate', head)
        self.assertNotIn('ph-back', head, 'a tab of the page, not a page under it')
        about = h.split('<template data-about-text')[1].split('</template>')[0]
        self.assertIn('data-title="About IPTV Output"', h)
        self.assertIn('href="/guide">TV Guide</a>', about)
        self.assertIn('An IPTV player (like TiviMate) can connect to ChannelBin', about, "the page's own About")
        tabs = h.split('<nav class="tabs" id="of-tabs" role="tablist">')[1].split('</nav>')[0]
        self.assertEqual(re.findall(r'<a class="tab( active)?" href="([^"]+)"', tabs),
                         [('', '/iptv-output'), ('', '/iptv-output?tab=logins'), (' active', '/iptv-output/arrange'),
                          ('', '/iptv-output?tab=pip'), ('', '/iptv-output?tab=activity'), ('', '/iptv-output?tab=settings')])
        self.assertIn('<a class="tab active" href="/iptv-output/arrange" aria-current="page">Channels <span class="count">2</span></a>', tabs)
        self.assertIn('Logins <span class="count">1</span>', tabs)
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        page_tabs = page.split('<nav class="tabs" id="of-tabs" role="tablist">')[1].split('</nav>')[0]
        self.assertEqual(re.findall(r'>([A-Z][\w-]+(?: <span class="count">\d+</span>)?)</', page_tabs),
                         re.findall(r'>([A-Z][\w-]+(?: <span class="count">\d+</span>)?)</', tabs),
                         'both pages draw one strip, with the same counts')

    def test_one_card_with_its_list_bar(self):
        card = self.card()
        head = card.split('<div class="card-head">')[1].split('<div class="of-notes" id="oa-bar">')[0]
        self.assertRegex(head, r'<h2><span class="icon-tile it-blue"[^>]*><svg class="icon" data-icon="category"')
        self.assertIn('Categories <span class="cnt" id="oa-count">3</span>', head)
        self.assertRegex(head, r'<div class="card-head-actions"><button class="btn btn-sm btn-primary" data-act="cat-new">')
        tools = card.split('<div class="toolbar list-bar" id="oa-tools">')[1].split('<div id="oa-list"')[0]
        self.assertIn('class="search" id="oa-q" type="search" placeholder="Find a category or channel"', tools)
        self.assertIn('<div class="chips" id="oa-chips">', tools)
        self.assertIn('id="oa-who"', tools.split('<div class="list-bar-r">')[1])
        self.assertIn('<button type="button" class="btn btn-sm sort-btn" id="oa-sort-btn" data-menu>', tools)
        self.assertIn('<div class="band"><b class="band-name">In the order a player gets them</b><span class="band-n">2 categories · 2 channels</span></div>', card)
        for retired in ('grp-list-compact', 'grp-item', 'grp-expand', 'sec-head', 'oa-sort"', 'oa-dir'):
            self.assertNotIn(retired, self.html)

    def test_the_chips(self):
        chips = re.findall(r'data-show="(\w+)"[^>]*>([^<]+) <span class="chip-n">(\d+)</span>', self.html)
        self.assertEqual(chips, [('all', 'All', '3'), ('hidden', 'Hidden', '1'), ('problem', 'Cannot play', '0'),
                                 ('low', 'Low score', '0')])
        self.assertRegex(self.html, r'data-show="problem"[^>]* disabled>')
        self.assertRegex(self.html, r'data-show="low"[^>]* disabled>')

    def test_a_category_is_a_band_row(self):
        rows = self.rows()
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertRegex(row, r'<div class="band-row( of-off)?" data-href="/iptv-output/arrange/\d+">')
            self.assertRegex(row, r'<div class="row-lead tip-plain" data-tip="[^"]+"><span class="icon-tile it-\w+"')
            self.assertIn('<div class="row-name">', row)
            self.assertIn('<div class="row-sub">', row)
            self.assertRegex(row, r'<label class="switch tip-plain"[^>]*><input type="checkbox" data-act="cat-shown"')
            self.assertRegex(row, r'<button class="btn btn-sm btn-icon pc-desk" data-act="cat-up"[^>]*>\s*<svg class="icon" data-icon="move-up"')
            self.assertRegex(row, r'<button class="btn btn-sm btn-icon pc-desk" data-act="cat-down"[^>]*>\s*<svg class="icon" data-icon="move-down"')
            self.assertRegex(row, r'<a class="menu-item" href="/iptv-output/arrange/\d+">Open</a>')
            # No arrow at a row's end and nothing to expand (design/standard.md 4.9).
            self.assertNotIn('data-icon="forward"', row)
            self.assertNotIn('data-act="toggle"', row)
        news = self.card().split(f'data-cat="{self.cat_id("News")}"')[1]
        self.assertIn('<div class="row-sub"><span>From your IPTV provider</span> · <span class="oa-meta">1 channel · #1</span></div>', news)
        self.assertIn('data-health="st-ok"', self.rows()[0][:60])
        # A category with nothing sent says why, and is the quieter row.
        locals_row = self.card().split(f'data-cat="{self.made}" data-health="st-none" data-sent="0"')[1]
        self.assertIn('<div class="band-row of-off"', locals_row)
        self.assertIn('<span>Made by you</span> · <span class="oa-meta">Not sent: nothing in it</span>', locals_row)

    def test_what_is_found_is_the_phone_card(self):
        tables = re.findall(r'<div class="table-scroll"><table class="([^"]+)">(.*?)</table></div>', self.html, re.S)
        self.assertEqual(len(tables), 2)
        for cls, body in tables:
            self.assertEqual(cls, 'tbl pcard oa-prev')
            for tr in re.findall(r'<tr data-item.*?</tr>', body, re.S):
                cells = re.findall(r'<td class="([^"]+)"', tr)
                self.assertEqual(cells, ['pc-lead oa-num', 'pc-main row-main', 'oa-kind', 'pc-chips'])

    def test_the_resting_state_is_rendered(self):
        self.assertEqual(len(re.findall(r'<div class="oa-hits">', self.html)), 0)
        self.assertEqual(len(re.findall(r'<div class="oa-hits" hidden>', self.html)), 2)
        self.assertEqual(re.findall(r'class="chip tip-plain active"[^>]*data-show="(\w+)"', self.html), ['all'])
        self.assertIn('<div class="empty-state" id="oa-none" hidden>', self.html)

    def test_the_sort_setting(self):
        """Sort is the shared part with Manual, drawn by sort-menu.js from the order stored."""
        order = self.html.split('<span class="menu-wrap" id="oa-order"')[1].split('>')[0]
        self.assertIn('data-key="manual" data-dir="1"', order)
        keys = json.loads(html.unescape(re.search(r'data-keys="([^"]+)"', order).group(1)))
        self.assertEqual([(k['k'], k.get('fixed', False)) for k in keys],
                         [('manual', True), ('name', False), ('added', False), ('changed', False)])
        output_arrangement.set_category_sort('changed', -1)
        db.session.remove()
        h = self.t.client.get('/iptv-output/arrange').get_data(as_text=True)
        self.assertIn('data-key="changed" data-dir="-1"', h)
        self.assertIn('/static/js/sort-menu.js', h)

    def test_arranging_for_a_login(self):
        """"Arranging for" is a select in the list bar, with Everyone first; a login's own marks
        are the paused badge, and its way back is a button on its notice; Sort is Everyone's and
        waits; each login on the IPTV Output page links to its version from its menu (16.10,
        dev/changelog/1804)."""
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
        self.assertIn('In the order Main login&#39;s player gets them', h)
        self.assertRegex(h, r'id="oa-sort-btn" data-menu disabled data-tip="Sort is set for Everyone.')
        self.assertIn(f'href="/iptv-output/arrange/{cat}?login={login}"', h)
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertRegex(page, rf'<a class="menu-item" href="/iptv-output/arrange\?login={login}">Arrange for this login')

    def test_low_score_and_needs_attention(self):
        """Low score finds what players get from a channel in the failing band, and the IPTV
        Output page's Needs attention number opens this tab on it (dev/changelog/1980)."""
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('data-href="/iptv-output/arrange" data-tip="Channels players get that cannot play', page)
        Channel.query.filter_by(name='Bravo').one().health_score = 20
        db.session.commit()
        db.session.remove()
        h = self.t.client.get('/iptv-output/arrange').get_data(as_text=True)
        self.assertRegex(h, r'data-show="low"[^>]*>Low score <span class="chip-n">1</span>')
        bravo = h.split('data-name="Bravo"')[0].rsplit('<tr ', 1)[1]
        self.assertIn('data-status="in" data-low="1"', bravo)
        self.assertIn('>Low score</span>', h.split('data-name="Bravo"')[1].split('</tr>')[0])
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('data-href="/iptv-output/arrange?show=low"', page)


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
