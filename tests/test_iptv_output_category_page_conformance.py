"""A category's page on the IPTV output against the design that produced it (design/standard.md,
dev/docs/DESIGN-collections.md D13, D19, D20, dev/changelog/2262; first built from mockup 88,
dev/docs/DESIGN-output-feed.md 16.10, dev/changelog/1867, 1982). Each case is a decision a
careless edit would quietly undo:

  * The page is a page of its own: one header (design/standard.md 4.1) with back to the list of
    categories, the category's name and badges over one line, Arranging for, Rename, the menu,
    and an About of its own. It no longer sits under the IPTV Output page's header and tabs.
  * Two tabs for every category, each with its own address: Channels is the table alone,
    Settings holds the small cards (Name and place, Where its channels come from, The bar).
  * Players get them by is the shared Sort (4.15), on the Settings tab's Name and place card,
    disabled while arranging for a login.
  * The channels are one card holding a list bar (search, + Filter, Sort) and one table that is
    the phone's cards too (.pcard, 4.10, 4.11), with Columns in the card's head.
  * A category built on a channel collection names the collection and links to it; the search,
    the health check's controls and the history are not on this page.
  * A banner says so while the IPTV output is off or not set up, above the tabs.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_iptv_output_category_page_conformance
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
from tests.support.seed import set_on_output as seed_set_on_output  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, dynamic_categories, output_arrangement  # noqa: E402
from app.database import (OutputCategory, OutputFeedLogin, SportsFeedChannel, SportsFollow,  # noqa: E402
                          SportsLeague)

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


class ChannelBinTvTests(_Case):
    """The On ChannelBin TV card (DESIGN-own-player.md 15.1): two settings, everyone's alone."""
    def card(self, **kw):
        return self.section(self.page(**kw), 'id="ct-tvcard"')

    def test_it_starts_off_where_the_name_says_nothing_of_events(self):
        c = self.card()
        self.assertNotIn(' checked', c)
        self.assertIn('Default: <code>Off</code>', c)
        self.assertNotIn('data-changed', c)
        self.assertNotIn('ct-tv-now', c)
        self.assertRegex(c, r'id="ct-tv-hours"[^>]* disabled')
        self.assertNotIn('earch', c, 'ChannelBin TV has no search')

    def test_turned_on_it_counts_what_is_hidden(self):
        cat = OutputCategory.query.filter_by(source_name='Sports').one().id
        output_arrangement.set_tv(cat, hide=True, hours=5)
        c = self.card()
        self.assertEqual(c.count('data-changed="true"'), 2)
        self.assertIn('value="5"', c)
        self.assertIn('Right now 1 of the 1 channels it sends is hidden', c)

    def test_for_a_login_it_is_shown_and_not_changed_and_a_collection_has_it_too(self):
        login = OutputFeedLogin.query.first().id
        self.assertEqual(self.card(login=login).count(' disabled'), 2)
        why = 'The same for every login. Pick Everyone in Arranging for to change it.</p>'
        self.assertIn(why, self.card(login=login), 'said on the card, not only in a tooltip')
        self.assertNotIn(why, self.card())
        self.assertIn('Hours before an event', self.card(cat_id=self.films))

    def test_only_a_leagues_own_category_sorts_by_event_start_and_goes_by_its_games(self):
        for cat_id in (None, self.made, self.films):
            c = self.card(cat_id=cat_id)
            for own in ('ct-tv-sort', 'ct-tv-names', 'ct-tv-one-row', 'go by its game'):
                self.assertNotIn(own, c)
        league = SportsLeague(tsdb_id=4380, name='NHL', sport='Ice Hockey', feed_league_channels=True)
        db.session.add(league)
        db.session.flush()
        db.session.add_all([SportsFollow(league_id=league.id, team_tsdb_id=0),
                            SportsFeedChannel(league_id=league.id, team_tsdb_id=0, number=1)])
        db.session.commit()
        output_arrangement.reconcile()
        feed.forget_answers()
        nhl = OutputCategory.query.filter_by(source_name='NHL').one().id
        c = self.card(cat_id=nhl)
        for one in ('ct-tv-sort', 'ct-tv-names', 'ct-tv-one-row'):
            self.assertRegex(c, rf'id="{one}"[^>]* checked')
        self.assertNotRegex(c, r'id="ct-tv-hours"[^>]* disabled', 'the hours count for the games, with hiding off')
        self.assertIn('Default: <code>On</code>', c)
        self.assertNotIn('data-changed', c)
        output_arrangement.set_tv(nhl, sort=False)
        c = self.card(cat_id=nhl)
        self.assertNotRegex(c, r'id="ct-tv-sort"[^>]* checked')
        self.assertEqual(c.count('data-changed="true"'), 1)
        output_arrangement.set_tv(nhl, name_games=False)
        self.assertNotRegex(self.card(cat_id=nhl), r'id="ct-tv-hours"[^>]* disabled')
        output_arrangement.set_tv(nhl, one_row=False)
        c = self.card(cat_id=nhl)
        self.assertNotIn(' checked', c)
        self.assertEqual(c.count('data-changed="true"'), 3)
        self.assertRegex(c, r'id="ct-tv-hours"[^>]* disabled')
        c = self.card(cat_id=nhl, login=OutputFeedLogin.query.first().id)
        for one in ('ct-tv-sort', 'ct-tv-names', 'ct-tv-one-row'):
            self.assertRegex(c, rf'id="{one}"[^>]* disabled')


class HeaderTests(_Case):
    def test_the_page_has_one_header_of_its_own(self):
        h = self.page()
        self.assertIn('<title>Sports - Channels on the IPTV output - ChannelBin</title>', h)
        self.assertEqual(h.count('<div class="page-head'), 1)
        self.assertNotIn('id="of-tabs"', h, "not under the IPTV Output page's tabs")
        head = h.split('<div class="page-head ph-detail" id="ct-head">')[1].split('<template data-about-text')[0]
        self.assertRegex(head, r'<a class="ph-back" href="/iptv-output/arrange"><svg class="icon" data-icon="back"[^>]*>.*?</svg>Channels on the IPTV output</a>')
        self.assertRegex(head, r'<h1>Sports\s')
        self.assertIn('<p class="page-lede">1 channel included, channel number 2.', head)
        acts = head.split('<div class="ph-acts">')[1]
        self.assertIn('id="ct-who"', acts)
        self.assertIn('data-act="cat-rename">Rename</button>', acts)
        self.assertIn('aria-label="More actions for Sports"', acts)
        about = h.split('<template data-about-text')[1].split('</template>')[0]
        self.assertIn('data-title="About A category on the IPTV output"', about)
        self.assertIn('its menu renames it or puts it in another category', about)
        for gone in ('oc-head', 'oc-title', 'oc-lede', 'gd-head', 'gd-title', 'gd-actionbar', 'gd-ab-msg', 'gd-statezone'):
            self.assertNotIn(f'class="{gone}', h, gone)

    def test_two_tabs_each_with_its_own_address(self):
        h = self.page()
        tabs = h.split('<nav class="tabs" id="ct-tabs" role="tablist">')[1].split('</nav>')[0]
        self.assertEqual(re.findall(r'data-tab="(\w+)"', tabs), ['channels', 'settings'])
        self.assertRegex(tabs, r'class="tab active" data-tab="channels"')
        self.assertIn('<div data-tab-panel="channels">', h)
        self.assertIn('<div data-tab-panel="settings" id="ct-settings" hidden>', h)
        db.session.remove()
        cat_id = OutputCategory.query.filter_by(source_name='Sports').one().id
        there = self.t.client.get(f'/iptv-output/arrange/{cat_id}?tab=settings').get_data(as_text=True)
        self.assertRegex(there, r'class="tab active" data-tab="settings"')
        self.assertIn('<div data-tab-panel="channels" hidden>', there)
        self.assertIn('<div data-tab-panel="settings" id="ct-settings">', there)

    def test_a_banner_says_when_the_output_is_off_or_not_set_up(self):
        """DESIGN-collections.md D19: only when players are getting nothing, above the tabs."""
        on = self.page()
        self.assertNotIn('id="ct-outoff"', on)
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': False}}})
        off = self.page()
        banner = off.split('id="ct-outoff">')[1].split('<nav class="tabs" id="ct-tabs"')[0]
        self.assertIn('The IPTV output is turned off', banner)
        self.assertIn('href="/iptv-output?tab=settings"', banner)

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
        self.assertIn('<strong>Nothing is in it yet</strong>', h)
        self.assertIn('Add merged channels, single channels and channel collections, in any mix.', h)
        self.assertIn('data-act="cat-add"', h, 'the way to fill it is on the page')

    def test_a_phone_cards_cells_have_no_border_width_for_a_dash_to_draw(self):
        """`border: none` leaves the default medium width, which an unsent row's dashed style then
        drew as a thick line under every part of its card (dev/docs/BUGS.md 2026-12-29 11:37 PM)."""
        css = _read('static/css/style.css')
        for table in ('table.pcard', 'table.pcard.cards-under-900', 'table.pcard.cards-under-1100'):
            self.assertIn(f'{table} td {{ display: none; padding: 0; border: 0; }}', css, table)
        self.assertIn('.tbl tr:last-child td { border-bottom: 0; }', css, 'and the last row of a table')

    def test_the_old_phone_arrangement_left_the_stylesheet(self):
        """Its rules went with it (design/standard.md 4.13's note, CssDeadClassTests); the group
        page's status zone, which other pages still use, stay (the action bar went with
        the AI MCP page's last use of it)."""
        css = _read('static/css/style.css')
        for gone in ('.gm-card', '.gm-list', '.gd-phonebar', '.gd-bulkbar', '.gd-cards-for-room', '.ct-cnum', '.oa-dir', '.gd-actionbar'):
            self.assertNotIn(gone, css, gone)
        for kept in ('.gd-statezone', '.gd-sections', '.gd-chip'):
            self.assertIn(kept, css, kept)


class OnACollectionTests(_Case):
    def test_the_settings_tab_holds_the_small_cards_in_one_line(self):
        h = self.page(self.films)
        grid = h.split('<div class="gd-sections gd-grid oc-grid">')[1]
        order = re.findall(r'<section class="card[^"]*" data-section="(\w+)"', grid)
        self.assertEqual(order, ['name', 'source', 'bar'])
        for key, tile in (('name', 'category'), ('source', 'collection'), ('bar', 'health-score')):
            card = self.section(grid, f'<section class="card oc-small" data-section="{key}"')
            self.assertIn(f'data-icon="{tile}"', card, key)
            self.assertIn('<div class="card-foot">', card, key)
            self.assertNotIn('card-head-actions', card, key)
        self.assertNotIn('lg-cols', h, 'never a second column beside the table')
        # The Channels tab is the table alone.
        channels = h.split('<div data-tab-panel="channels">')[1].split('<div data-tab-panel="settings"')[0]
        self.assertEqual(re.findall(r'<section class="card[^"]*" data-section="(\w+)"', channels), ['channels'])
        # Eight fact columns need about 1,050px: the cards take over under 1,100 (the browser
        # suite measured the table 71px past its box at 1280 on the 900 threshold).
        self.assertIn('<table class="tbl pcard cards-under-1100 gd-table" id="ct-table">', channels)

    def test_it_names_its_collection_and_keeps_none_of_the_collections_controls(self):
        """DESIGN-collections.md D5, D16: the search, the check and the history are the
        collection's, on the collection's page."""
        h = self.page(self.films)
        collection_id = dynamic_categories.settings(self.films)[1].collection_id
        source = self.section(h, '<section class="card oc-small" data-section="source" id="ct-source">')
        self.assertIn(f'<a href="/channel-collections/{collection_id}">Films</a>, 1 channel, filled by a search', source)
        self.assertIn(f'href="/channel-collections/{collection_id}?tab=history"', source)
        self.assertRegex(source, r'<a class="card-foot-link" href="/channel-collections/\d+">Open the channel collection')
        for gone in ('id="ct-history"', 'id="ct-check"', 'data-act="dyn-refresh"', 'data-act="check-start"',
                     'data-act="member-out"', 'outcat='):
            self.assertNotIn(gone, h, gone)
        name = self.section(h, '<section class="card oc-small" data-section="name" id="ct-namecard">')
        self.assertIn('The same as its channel collection', name)
        self.assertIn('id="ct-order"', name)
        self.assertRegex(h, r'<h1>Films <span class="badge b-auto tip-plain"[^>]*>From a channel collection</span>')

    def test_a_category_made_by_hand_says_where_its_channels_come_from_in_words(self):
        h = self.page(self.made)
        source = self.section(h, '<section class="card oc-small" data-section="source" id="ct-source">')
        self.assertNotIn('channel-collections', source)
        bar = self.section(h, '<section class="card oc-small" data-section="bar" id="ct-barcard">')
        self.assertIn('It judges the channels a collection brings. One you added by hand is always sent.', bar)

    def test_the_long_explanations_are_in_about(self):
        """design/standard.md 6.1: one line under a heading; what is always true is in About."""
        h = self.page(self.films)
        about = h.split('<template data-about-text')[1].split('</template>')[0]
        body = h.replace(about, '')
        for line in ('it stays in the channel collection, and its health check still tests it',
                     'A cell in amber is the part of the bar a channel misses.'):
            self.assertIn(line, about)
            self.assertNotIn(line, body)
        # What a collection's rows cannot do is not said on its page.
        self.assertNotIn('its menu renames it or puts it in another category', about)
        plain = self.page()
        self.assertIn('its menu renames it or puts it in another category', plain)


if __name__ == '__main__':
    unittest.main()
