"""A category's page on the IPTV output against the design that produced it (design/standard.md,
mockup 88, dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1867, 1982). Each case is a decision
a careless edit would quietly undo:

  * The page is the IPTV Output page's Channels tab: the page's own header (its title, the On chip,
    its one line and About) and tab strip with Channels chosen, then the category's own head: back
    to the list, its name and badges over one line, and Arranging for, Players get them by,
    Rename and the menu (design/standard.md 4.5).
  * Players get them by is the shared Sort (4.15), the provider's order and Manual with no
    direction, disabled while arranging for a login.
  * The channels are one card holding a list bar (search, + Filter, Sort) and one table that is
    the phone's cards too (.pcard, 4.10, 4.11), with Columns in the card's head: the old phone
    arrangement (.gm-list cards, the Sort and Filters chips and sheets, the .gd-bulkbar line) is
    gone, and so are its rules.
  * A category a search fills puts its small cards (What fills it, The bar, Health check) in one
    line under the channels, never in a second column beside the table (3.4), each with its
    buttons in its foot; History is a list of rows.
  * The state the category is in is a note under its head (3.1, 4.18).

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_iptv_output_category_page_conformance
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_collections as cc  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402
from tests.support.seed import set_on_output as seed_set_on_output  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, dynamic_categories, output_arrangement  # noqa: E402
from app.database import DYNAMIC_TRIGGER_SYNC, Account, OutputCategory, OutputFeedLogin  # noqa: E402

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
        seed_set_on_output(make_channel(account, name='Charlie', in_guide=True, category_name='Sports'), False)
        make_channel(account, name='Drama', category_name='Movies', health_score=70)
        db.session.commit()
        output_arrangement.reconcile()
        feed.forget_answers()
        self.made = output_arrangement.make_category('Locals')['id']
        self.films = dynamic_categories.make('Films', 'f.cat=Movies&standing=shownoepg&standing=showuntested')['id']
        db.session.remove()

    def page(self, cat_id=None, login=None):
        db.session.remove()
        cat_id = cat_id or OutputCategory.query.filter_by(source_name='Sports').one().id
        url = f'/iptv-output/arrange/{cat_id}' + (f'?login={login}' if login else '')
        return self.t.client.get(url).get_data(as_text=True)

    @staticmethod
    def section(h, start):
        """The element that opens with `start`, to the end of its own <section>."""
        return h.split(start)[1].split('</section>')[0]


class HeaderTests(_Case):
    def test_the_output_pages_header_and_tabs(self):
        h = self.page()
        self.assertIn('<title>Sports - Channels on the IPTV output - ChannelBin</title>', h)
        head = h.split('<div class="page-head">')[1].split('<template data-about-text')[0]
        self.assertRegex(head, r'<h1>IPTV Output <span class="badge b-sched[^>]*>Beta</span> <a class="badge b-done tip-plain of-power"')
        self.assertIn('<p class="page-lede">Serve your channels to IPTV players like TiviMate', head)
        about = h.split('<template data-about-text')[1].split('</template>')[0]
        self.assertIn("A category's page lists its channels in the order a player gets them.", about)
        tabs = h.split('<nav class="tabs" id="of-tabs" role="tablist">')[1].split('</nav>')[0]
        self.assertIn('<a class="tab active" href="/iptv-output/arrange" aria-current="page">Channels', tabs)

    def test_the_categorys_own_head(self):
        h = self.page()
        head = h.split('<div class="oc-head" id="ct-head">')[1].split('<div class="oc-notes" id="ct-bar">')[0]
        self.assertRegex(head, r'<a class="ph-back" href="/iptv-output/arrange"><svg class="icon" data-icon="back"[^>]*>.*?</svg>All categories</a>')
        self.assertRegex(head, r'<h2 class="oc-title">Sports')
        self.assertIn('<p class="oc-lede">1 channel included, channel number 2.', head)
        acts = head.split('<div class="oc-acts">')[1]
        self.assertIn('id="ct-who"', acts)
        self.assertIn('<span class="oa-order-k">Players get them by</span>', acts)
        self.assertIn('data-act="cat-rename">Rename</button>', acts)
        self.assertIn('aria-label="More actions for Sports"', acts)
        for gone in ('gd-head', 'gd-title', 'gd-actionbar', 'gd-ab-msg', 'gd-statezone'):
            self.assertNotIn(gone, h, gone)

    def test_players_get_them_by_is_the_shared_sort(self):
        h = self.page()
        order = re.search(r'<span class="oa-order" id="ct-order" data-key="(\w+)" data-dir="(-?\d)" data-keys="([^"]+)"', h)
        self.assertEqual(order.group(1, 2), ('provider', '1'))
        keys = json.loads(order.group(3).replace('&#34;', '"').replace('&#39;', "'"))
        self.assertEqual([(k['k'], bool(k.get('fixed'))) for k in keys],
                         [('provider', True), ('manual', True), ('name', False), ('added', False), ('score', False)])
        self.assertEqual(keys[4], {'k': 'score', 'label': 'Health score', 'start': -1, 'up': 'worst first', 'down': 'best first'})
        self.assertIn('<button type="button" class="btn btn-sm sort-btn" id="ct-order-btn" data-menu>In provider&#39;s order</button>', h)
        self.assertIn('/static/js/sort-menu.js', h)

    def test_a_login_cannot_change_everyones_settings_here(self):
        h = self.page(login=OutputFeedLogin.query.one().id)
        self.assertIn('id="ct-order-btn" data-menu disabled>', h)
        self.assertRegex(h, r'data-act="cat-hide" aria-disabled="true"')
        self.assertIn('<div class="notice notice-info"><div><strong>Arranging for Main login.</strong>', h)
        boot = json.loads(h.split('id="ct-boot">')[1].split('</script>')[0])
        self.assertFalse(boot['items'][0]['switch']['can'])
        self.assertIn('Choose channels', boot['items'][0]['switch']['tip'])

    def test_a_gone_category_is_not_found(self):
        self.assertEqual(self.t.client.get('/iptv-output/arrange/9999').status_code, 404)


class ChannelsCardTests(_Case):
    def test_one_card_with_its_list_bar_and_one_table(self):
        h = self.page()
        card = self.section(h, '<section class="card band-list" data-section="channels" id="ct-card">')
        self.assertRegex(card, r'<h2><span class="icon-tile it-blue"[^>]*><svg class="icon" data-icon="channel"')
        self.assertIn('<div class="card-head-actions list-bar-cols">', card)
        self.assertIn('<div class="menu" id="ct-colmenu">', card.split('<div class="toolbar list-bar">')[0])
        bar = card.split('<div class="toolbar list-bar">')[1].split('<div class="table-scroll">')[0]
        self.assertIn('id="ct-q" type="search" placeholder="Find a channel"', bar)
        self.assertIn('id="ct-filter-add"', bar)
        self.assertIn('<button type="button" class="btn btn-sm sort-btn" id="ct-sort-btn" data-menu>Sort</button>', bar)
        self.assertIn('<table class="tbl pcard cards-under-900 gd-table" id="ct-table">', card)
        self.assertIn('<div class="card-foot" id="ct-foot" hidden>', card)
        for gone in ('gm-list', 'gd-phonebar', 'gd-bulkbar', 'gd-phone-hide', 'ct-chip-sort', 'ct-chip-filter'):
            self.assertNotIn(gone, h, gone)

    def test_the_boot_block_carries_each_channels_facts_and_logo(self):
        h = self.page()
        boot = json.loads(h.split('<script type="application/json" id="ct-boot">')[1].split('</script>')[0])
        self.assertEqual([(r['name'], r['status'], r['num']) for r in boot['items']],
                         [('Bravo', 'in', '2'), ('Charlie', 'off', '')])
        bravo = boot['items'][0]
        self.assertEqual(bravo['switch']['can'], True)
        self.assertEqual(bravo['plays']['account']['name'], 'Acct')
        self.assertEqual(bravo['lead'], {'logo_url': '', 'initials': 'BRA'})
        self.assertEqual(boot['columns_pref'], 'iptv_output_category_columns')
        self.assertEqual(sorted(boot['status_words']), ['cathid', 'in', 'off', 'problem', 'unlisted'])

    def test_an_empty_category_says_how_to_fill_it(self):
        h = self.page(self.made)
        self.assertNotIn('id="ct-card"', h)
        self.assertIn('<div class="empty-state">', h)
        self.assertIn('<strong>Nothing is in it</strong>', h)
        self.assertIn('Put a channel here from its menu', h)

    def test_the_old_phone_arrangement_left_the_stylesheet(self):
        """Its rules went with it (design/standard.md 4.13's note, CssDeadClassTests); the group
        page's status zone, which other pages still use, stay (the action bar went with
        the AI MCP page's last use of it)."""
        css = _read('static/css/style.css')
        for gone in ('.gm-card', '.gm-list', '.gd-phonebar', '.gd-bulkbar', '.gd-cards-for-room', '.ct-cnum', '.oa-dir', '.gd-actionbar'):
            self.assertNotIn(gone, css, gone)
        for kept in ('.gd-statezone', '.gd-sections', '.gd-chip'):
            self.assertIn(kept, css, kept)


class SearchFilledTests(_Case):
    def test_the_small_cards_sit_in_one_line_under_the_channels(self):
        h = self.page(self.films)
        grid = h.split('<div class="gd-sections gd-grid oc-grid">')[1]
        order = re.findall(r'<section class="card[^"]*" data-section="(\w+)"', grid)
        self.assertEqual(order, ['channels', 'fills', 'bar', 'check', 'history'])
        for key, tile in (('fills', 'search'), ('bar', 'health-score'), ('check', 'health-check')):
            card = self.section(grid, f'<section class="card oc-small" data-section="{key}"')
            self.assertIn(f'data-icon="{tile}"', card, key)
            self.assertIn('<div class="card-foot">', card, key)
            self.assertNotIn('card-head-actions', card, key)
        fills = self.section(grid, '<section class="card oc-small" data-section="fills"')
        self.assertIn('data-act="dyn-refresh"', fills.split('<div class="card-foot">')[1])
        self.assertIn('class="card-foot-link"', fills)
        self.assertNotIn('lg-cols', h, 'never a second column beside the table')

    def test_history_is_a_list_of_rows(self):
        """A run that changed something is a row: what changed, each count a link, over why, when,
        and the button that lists its channels."""
        make_channel(Account.query.one(), name='Epic', category_name='Movies', health_score=60)
        db.session.commit()
        cc.refresh([cc.of_category(self.films)], DYNAMIC_TRIGGER_SYNC, 'the sync of Acct')
        hist = self.section(self.page(self.films), '<section class="card band-list" data-section="history" id="ct-history">')
        self.assertIn('data-icon="time"', hist)
        row = re.search(r'<li class="act-row hist-row" data-change="\d+">(.*?)</li>', hist, re.S).group(1)
        self.assertRegex(row, r'<div class="row-name"><a href="/channels\?[^"]*">1 joined</a>')
        self.assertIn('<div class="row-sub">after the sync of Acct</div>', row)
        self.assertIn('<span class="act-when">', row)
        self.assertIn('data-act="hist-open"', row)
        self.assertNotIn('statlist', hist)

    def test_the_long_explanations_are_in_about(self):
        """design/standard.md 6.1: one line under a heading; what is always true is in About."""
        h = self.page(self.films)
        about = h.split('<template data-about-text')[1].split('</template>')[0]
        body = h.replace(about, '')
        for line in ('ChannelBin runs the search again after every account sync and guide import',
                     'A recording that needs the account takes it from a check.'):
            self.assertIn(line, about)
            self.assertNotIn(line, body)
        # What a search's rows cannot do is not said on its page.
        self.assertNotIn('its menu renames it or puts it in another category', about)
        plain = self.page()
        self.assertIn('its menu renames it or puts it in another category', plain)


if __name__ == '__main__':
    unittest.main()
