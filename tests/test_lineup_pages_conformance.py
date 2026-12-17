"""A lineup's page and a category's page against design/standard.md (mockup 101,
dev/changelog/2051): the header is the page_head() macro with its About, the tabs are a
`.tabs` strip each with its own address, the big numbers are `.mtile`s, a list is a
`.band-list` card, a category's channels are a table that turns into cards on a phone with
the numbered pager of 4.8, and a lineup's address never reaches the page whole.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_lineup_pages_conformance
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from tests.support.lineups import LineupCase  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Pages(LineupCase):

    def setUp(self):
        super().setUp()
        self.lu = self.seeded()
        self.page = self.client.get(f'/accounts/lineups/{self.lu.id}').get_data(as_text=True)
        self.cat = self.client.get(
            f'/accounts/lineups/{self.lu.id}/category?name=Sports').get_data(as_text=True)


class LineupPageTests(_Pages):

    def test_the_header_is_the_shared_one_with_its_about(self):
        for html in (self.page, self.cat):
            self.assertIn('<div class="page-head" id="lu-head">', html)
            # Back to the provider's card, on the Providers tab where it is (dev/changelog/2075).
            self.assertIn('class="ph-back" href="/accounts?tab=providers#provider-', html)
            self.assertIn('data-about-open aria-label="About lineups"', html)
            self.assertIn('data-act="lu-refresh"', html)

    def test_each_tab_has_an_address(self):
        tabs = re.search(r'<nav class="tabs" id="lu-tabs".*?</nav>', self.page, re.S).group(0)
        self.assertEqual(re.findall(r'data-tab="(\w+)"', tabs), ['channels', 'activity', 'settings'])
        # On a category's page the same strip is links back to the lineup's tabs.
        tabs = re.search(r'<nav class="tabs" id="lu-tabs".*?</nav>', self.cat, re.S).group(0)
        self.assertEqual(re.findall(r'href="([^"]+)"', tabs),
                         [f'/accounts/lineups/{self.lu.id}',
                          f'/accounts/lineups/{self.lu.id}?tab=activity',
                          f'/accounts/lineups/{self.lu.id}?tab=settings'])

    def test_the_big_numbers_and_the_lists(self):
        self.assertEqual(self.page.count('class="mtile'), 3)
        self.assertIn('<section class="card band-list" id="lu-cats">', self.page)
        self.assertIn('<section class="card band-list" id="lu-activity">', self.page)
        self.assertIn('id="lu-settings"', self.page)

    def test_a_failed_refresh_says_so_above_the_tabs(self):
        lu = db.session.get(type(self.lu), self.lu.id)
        lu.last_status, lu.last_error = 'FAILED', 'The lineup could not be fetched (HTTP 500).'
        db.session.commit()
        html = self.client.get(f'/accounts/lineups/{lu.id}').get_data(as_text=True)
        banner = html.index('notice-banner-bad')
        self.assertLess(banner, html.index('id="lu-tabs"'))
        self.assertIn('The last refresh failed', html)
        self.assertIn('still in use', html)

    def test_the_address_is_never_on_the_page_whole(self):
        for html in (self.page, self.cat):
            self.assertNotIn('secret-token', html)


class WellFormedAttributeTests(_Pages):
    """A literal quote inside a tooltip ended its attribute early: the bar's tip on a lineup
    row stopped at "like " and the rest became attributes named ### and the like
    (dev/changelog/2052)."""

    def test_every_attribute_name_is_a_name(self):
        from html.parser import HTMLParser
        bad = []

        class Scan(HTMLParser):
            def handle_starttag(self, tag, attrs):
                bad.extend((tag, k) for k, _v in attrs
                           if not re.fullmatch(r'[a-z][a-z0-9_.:-]*', k))
        accounts = self.client.get('/accounts').get_data(as_text=True)
        for html in (self.page, self.cat, accounts):
            Scan().feed(html)
        self.assertEqual(bad, [])


class CategoryPageTests(_Pages):

    def test_the_channels_are_a_table_that_turns_into_cards(self):
        self.assertIn('<div class="table-scroll"><table class="tbl pcard cards-under-900" '
                      'id="lu-chtable">', self.cat)
        self.assertIn('<span class="gd-pager" id="lu-pager">', self.cat)
        self.assertIn('id="lu-col-menu"', self.cat)

    def test_the_hide_rules_link_and_open_in_search(self):
        self.assertIn('href="/channels/hide-rules"', self.cat)
        self.assertIn('Open in search', self.cat)

    def test_a_divider_named_on_its_own_card_head(self):
        self.assertIn('The lineup also has 1 divider here.', self.cat)


class NoPageLocalStyleTests(unittest.TestCase):
    """Every part the two pages use is a shared one: neither template carries a <style>."""

    def test_no_style_block(self):
        for name in ('provider_lineup.html', 'provider_lineup_category.html',
                     '_provider_lineups.html'):
            with open(os.path.join(REPO, 'templates', name), encoding='utf-8') as f:
                self.assertNotIn('<style', f.read(), name)


class SwitchNamesTests(unittest.TestCase):

    def test_the_settings_read_as_they_are_stored(self):
        self.assertEqual(pl.SWITCH_LABELS, {
            pl.SWITCH_SHOW_OUTSIDE: 'Show channels outside your lineups',
            pl.SWITCH_SHOW_UNCARRIED: 'Show channels not on your accounts'})
