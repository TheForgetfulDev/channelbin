"""The TV Guide in the redesign's look (approved mockup 105, dev/changelog/2116).

The page's markup against the approved design: the grid in one card with its status bar as
the card's foot, the list bar with Filter in place of the old Tags and Length panels and the
Search all button, the line that offers the whole guide while searching or filtering, the
readout with no caret line, a row's left edge left to its health band (no account color and
no account legend), and the empty guide on the shared empty state. A channel's What's on is
held to the same Filter and line. The old markup is asserted gone, so a revert of the
template fails here.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(REPO, *parts)) as fh:
        return fh.read()


class GuidePageTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        cls.ctx = cls.t.app.app_context()
        cls.ctx.push()
        acct = seed.make_account()
        cls.ch = seed.make_channel(acct, stream_id=1, name='Fox Sports 1', in_guide=True)
        seed.make_group(name='FS1', members=[cls.ch], in_guide=True)
        # A listing, so the channel page draws its What's on toolbar at all.
        seed.make_epg_entry(cls.ch)
        db.session.commit()
        cls.html = cls.t.client.get('/guide').get_data(as_text=True)
        cls.detail = cls.t.client.get(f'/channels/{cls.ch.id}').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()
        cls.t.cleanup()

    def test_the_grid_and_its_status_bar_are_one_card(self):
        card = re.search(r'<section class="guide-card" id="guide-card">(.*?)</section>',
                         self.html, re.S)
        self.assertIsNotNone(card)
        self.assertIn('class="guide-outer"', card.group(1))
        self.assertIn('class="guide-statusbar"', card.group(1))

    def test_filter_replaces_tags_length_and_search_all(self):
        for gone in ('tag-filter-wrap', 'dur-filter-wrap', 'btn-airing-search',
                     'tag-filter-panel', 'dur-filter-panel'):
            self.assertNotIn(gone, self.html, gone)
        self.assertIn('id="guide-fchips"', self.html)
        self.assertRegex(self.html, r'id="guide-filter-add"[^>]*data-menu')
        self.assertIn('id="guide-fmenu"', self.html)

    def test_the_filter_bar_loads_before_the_guide(self):
        fb = self.html.index('js/filter-bar.js')
        self.assertLess(fb, self.html.index('js/guide.js'))

    def test_the_search_whole_guide_line_starts_hidden_with_its_address(self):
        line = re.search(r'<div class="guide-searchall"[^>]*>', self.html)
        self.assertIsNotNone(line)
        self.assertIn('hidden', line.group(0))
        self.assertIn('data-scope="guide"', line.group(0))
        self.assertRegex(line.group(0), r'data-url="/channels\?[^"]*grain=airings')

    def test_the_tags_reach_the_filter_as_boot_json(self):
        self.assertIn('<script type="application/json" id="guide-tags">', self.html)

    def test_the_readout_has_no_caret_line(self):
        self.assertNotIn('timenav-readout-caret', self.html)

    def test_the_toolbar_carries_no_cluster_labels(self):
        toolbar = self.html[self.html.index('id="guide-toolbar"'):self.html.index('id="guide-card"')]
        self.assertNotIn('guide-cluster-label', toolbar)

    def test_no_row_takes_its_accounts_color_and_no_account_legend(self):
        rows = re.findall(r'<div class="guide-channel-row[^>]*>', self.html)
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn('border-left-color', row)
        foot = self.html[self.html.index('class="guide-statusbar"'):]
        self.assertNotIn('guide-legend-dot', foot[:foot.index('</section>')])

    def test_a_channels_whats_on_takes_the_same_filter_and_line(self):
        self.assertNotIn('cd-epg-btn', self.detail)
        self.assertNotIn('tag-filter-wrap', self.detail)
        self.assertIn('id="guide-fchips"', self.detail)
        line = re.search(r'<div class="guide-searchall"[^>]*>', self.detail)
        self.assertIsNotNone(line)
        self.assertIn('data-scope="channel"', line.group(0))
        self.assertLess(self.detail.index('js/filter-bar.js'), self.detail.index('js/guide.js'))


class GuideEpgPayloadTests(unittest.TestCase):
    """Filter's Account and Provider read the accounts by id: two accounts may share a name."""

    def test_the_payload_names_each_account_and_its_provider(self):
        t = make_test_app()
        try:
            with t.app.app_context():
                a1 = seed.make_account(name='Same')
                a2 = seed.make_account(name='Same')
                ch = seed.make_channel(a1, stream_id=1, name='One', in_guide=True)
                db.session.commit()
                data = t.client.get('/api/guide/epg?start=2026-01-01T00:00:00'
                                    '&end=2026-01-02T00:00:00').get_json()
                accts = data['accounts']
                self.assertEqual({accts[str(a1.id)]['name'], accts[str(a2.id)]['name']}, {'Same'})
                self.assertIsNone(accts[str(a1.id)]['provider'])
                row = next(c for c in data['channels'] if c['id'] == ch.id)
                self.assertEqual(row['account_id'], a1.id)
        finally:
            t.cleanup()


class GuideEmptyPageTests(unittest.TestCase):

    def test_no_accounts_is_the_shared_empty_state_with_one_secondary_header_action(self):
        t = make_test_app()
        try:
            html = t.client.get('/guide').get_data(as_text=True)
        finally:
            t.cleanup()
        self.assertRegex(html, r'<div class="empty-state guide-empty-state">\s*<span class="icon-tile')
        self.assertIn('Add an account to fill your guide', html)
        self.assertIn('Add manual recording', html)
        self.assertNotIn('+ Add Manual Recording', html)
        self.assertNotRegex(html, r'id="btn-manual-record" class="btn btn-primary"')


class GuideCssTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.css = _read('static', 'css', 'guide.css')

    def test_the_old_panels_and_the_group_square_have_no_rules(self):
        for gone in ('.tag-filter', '.dur-filter', 'is-grouplogo', 'timenav-readout-caret',
                     '#btn-airing-search'):
            self.assertNotIn(gone, self.css, gone)

    def test_the_logo_sits_on_the_light_tile(self):
        tile = re.search(r'\n\.guide-logo-tile \{([^}]*)\}', self.css)
        self.assertIn('background: var(--logo-tile)', tile.group(1))

    def test_the_card_clips_without_becoming_a_scroll_container(self):
        """overflow: hidden would stop the grid's header sticking."""
        card = re.search(r'\n\.guide-card \{([^}]*)\}', self.css)
        self.assertIn('overflow: clip', card.group(1))


if __name__ == '__main__':
    unittest.main()
