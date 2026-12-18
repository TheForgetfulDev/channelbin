"""A channel's page against design/standard.md and approved mockup 102 (dev/changelog/2084 to
2086), rebuilt in parts from dev/changelog/2100 on.

What the frame holds, and what a careless edit would quietly undo:

  * **The header is the shared detail header** (4.1): `page_head(mark=, chips=)` with the
    channel's logo on the large tile, its chips under the name, the category and dates on the
    line under them, Test now and Preview as buttons and everything else in one menu. An
    upright phone's `.page-actbar` holds Test now and the guide row (Replace and Test for a
    missing channel a replacement is offered for), its menu starting with Preview; the two
    menus are one list.
  * **Every state is a banner** (4.17) under the header, in `#cd-banners`, which carries the
    health-check signature the live refresh compares: the status bar's states, history carried
    over, hidden or always shown, no guide data. The old `.gd-actionbar` bars, the
    `.cd-stickybar` and its actions sheet are gone.
  * **Four big numbers** (4.6), each opening the tab it is about, then **five tabs** (4.5), each
    its own address; a link into the history (a chip, a page) opens History.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_channel_detail_page_conformance
"""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.database import ChannelTest, TEST_STATUS_COMPLETED  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as f:
        return f.read()


def _between(html, start, end):
    i = html.index(start)
    return html[i:html.index(end, i)]


class _Page(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.acc = seed.make_account(name='Sports Pack')
        self.ch = seed.make_channel(self.acc, name='FS1', category_name='US| SPORT')
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def page(self, qs=''):
        r = self.t.client.get(f'/channels/{self.ch.id}{qs}')
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def _tested(self):
        db.session.add(ChannelTest(channel_id=self.ch.id, status=TEST_STATUS_COMPLETED,
                                   test_started_at=datetime.utcnow() - timedelta(hours=1),
                                   test_ended_at=datetime.utcnow() - timedelta(hours=1)))
        self.ch.health_score = 92
        self.ch.health_score_sample_count = 4
        db.session.commit()


class HeaderTests(_Page):
    def test_the_header_is_the_shared_detail_header(self):
        html = self.page()
        head = _between(html, 'id="cd-head"', 'class="page-actbar"')
        self.assertIn('class="page-head ph-detail"', html)
        self.assertIn('class="logo-tile none lg"', head)
        self.assertIn('<h1>FS1</h1>', head)
        self.assertIn('class="ph-back" href="/channels"', head)
        self.assertIn('class="ph-chips"', head)
        self.assertIn('acct-pill', _between(head, 'class="ph-chips"', '</div>'))
        # The category and the dates are the one line under the chips.
        lede = _between(head, 'class="page-lede"', '</p>')
        self.assertIn('US| SPORT', lede)
        self.assertIn('Added', lede)

    def test_test_now_and_preview_are_buttons_and_the_rest_is_one_menu(self):
        head = _between(self.page(), 'id="cd-head"', 'class="page-actbar"')
        acts = re.findall(r'<span class="ph-act"><button[^>]*data-act="([\w-]+)"', head)
        self.assertEqual(acts, ['test-now', 'preview'])
        menu = _between(head, 'id="cd-kebab"', '</div>\n</div>')
        for want in ('form="cd-guide-form"', 'data-act="screenshot"', 'data-act="add-group"',
                     'data-act="create-check"', 'data-act="hide-channel"'):
            self.assertIn(want, menu)
        self.assertNotIn('data-act="preview"', menu)
        self.assertNotIn('data-act="sections"', menu)

    def test_the_phone_bar_is_test_now_and_the_guide_row_then_the_same_menu(self):
        html = self.page()
        bar = _between(html, 'class="page-actbar"', '<div class="detail-banners"')
        self.assertRegex(bar, r'class="btn btn-primary" data-act="test-now"')
        self.assertIn('form="cd-guide-form" class="btn">+ Guide</button>', bar)
        self.assertIn('class="menu pop-up"', bar)
        phone_menu = _between(bar, 'class="menu pop-up"', '</div>\n</div>')
        head_menu = _between(html, 'id="cd-kebab"', '</div>\n</div>')
        # The phone's menu is the header's with Preview first.
        acts = lambda m: re.findall(r'data-act="([\w-]+)"|form="(cd-guide-form)"', m)  # noqa: E731
        self.assertEqual(acts(phone_menu)[0], ('preview', ''))
        self.assertEqual(acts(phone_menu)[1:], acts(head_menu))

    def test_one_guide_form_every_surface_submits(self):
        html = self.page()
        self.assertEqual(html.count('id="cd-guide-form"'), 1)
        self.assertRegex(html, r'<form method="POST" action="/channels/\d+/toggle" id="cd-guide-form" hidden data-guide-add>')

    def test_customize_shows_on_overview_alone(self):
        self.assertNotRegex(self.page(), r'id="cd-customize"[^>]*hidden')
        self.assertRegex(self.page('?tab=history'), r'id="cd-customize"[^>]*hidden')


class BannerTests(_Page):
    def test_the_status_is_a_banner_carrying_the_signature(self):
        html = self.page()
        self.assertRegex(html, r'class="detail-banners" id="cd-banners" data-hc-sig="[^"]+"')
        status = _between(html, 'id="cd-status"', '</div>\n</div>')
        self.assertIn('notice-banner-title">Never tested<', html)
        self.assertIn('banner-parts', status)

    def test_a_healthy_channel_is_an_ok_banner(self):
        self._tested()
        self.assertRegex(self.page(), r'notice-banner notice-banner-ok" id="cd-status"')

    def test_the_old_bars_are_gone(self):
        html = self.page()
        for gone in ('gd-actionbar', 'cd-stickybar', 'cd-statusbar', 'cd-sheet-row', 'gd-head',
                     'class="back"'):
            self.assertNotIn(gone, html)
        js = _read('static/js/channel-detail.js')
        self.assertNotIn('openActionsSheet', js)
        self.assertNotIn('cd-statusbar', js)


class NumbersAndTabsTests(_Page):
    def test_four_numbers_each_opening_its_tab(self):
        tiles = _between(self.page(), 'id="cd-tiles"', '<nav class="tabs"')
        self.assertEqual(re.findall(r'data-tab-go="(\w+)"', tiles),
                         ['overview', 'history', 'accounts', 'guide'])
        self.assertEqual(tiles.count('role="button"'), 4)
        self.assertIn('data-tab-scroll="#cd-tests"', tiles)

    def test_the_health_number_is_the_score_in_its_band(self):
        self._tested()
        tiles = _between(self.page(), 'id="cd-tiles"', '<nav class="tabs"')
        self.assertRegex(tiles, r'<span class="hb-\w+ hb-text">92</span>')
        self.assertIn('4 observations', tiles)
        self.assertIn('>Pass<', tiles)
        self.assertIn(' ago<', tiles)

    def test_five_tabs_each_its_own_panel(self):
        html = self.page()
        self.assertEqual(re.findall(r'class="tab[^"]*" data-tab="(\w+)"', html),
                         ['overview', 'guide', 'history', 'accounts', 'settings'])
        panels = re.findall(r'data-tab-panel="(\w+)"[^>]*?( hidden)?>', html)
        self.assertEqual(panels, [('overview', ''), ('guide', ' hidden'), ('history', ' hidden'),
                                  ('accounts', ' hidden'), ('settings', ' hidden')])
        self.assertIn("initTabs(tabStrip, { param: 'tab', onSelect: (id) => showTab(id), goLinks: true })",
                      _read('static/js/channel-detail.js'))

    def test_each_card_is_on_its_tab(self):
        html = self.page()
        where = {}
        for k in ('overview', 'guide', 'history', 'accounts', 'settings'):
            start = html.index(f'data-tab-panel="{k}"')
            nxt = html.find('data-tab-panel="', start + 10)
            where[k] = re.findall(r'class="card[^"]*" data-section="(\w+)"', html[start:nxt if nxt > 0 else None])
        self.assertEqual(where['overview'], ['health', 'whatson'])
        self.assertEqual(where['guide'], ['guide'])
        self.assertEqual(where['history'], ['timeline', 'recordings', 'tests'])
        self.assertEqual(where['accounts'], ['carriers', 'url'])
        self.assertEqual(where['settings'], ['settings'])

    def test_customize_arranges_overview_alone(self):
        """A card on another tab always shows there: Customize lists Overview's cards only, so
        a layout saved when the page was one column cannot leave a tab empty."""
        self.assertIn('sections: ["health", "games", "whatson"],', self.page())

    def test_no_card_points_below_at_a_card_on_another_tab(self):
        tpl = _read('templates/channels/detail.html')
        for gone in ('Activity Timeline below', 'Guide source below'):
            self.assertNotIn(gone, tpl)

    def test_a_number_that_opens_a_tab_looks_clickable(self):
        self.assertRegex(_read('static/css/style.css'), r'\.mtile\[data-tab-go\] \{ cursor: pointer;')

    def test_the_address_picks_the_tab(self):
        self.assertRegex(self.page('?tab=accounts'), r'class="tab active" data-tab="accounts"')
        self.assertRegex(self.page('?tab=nonsense'), r'class="tab active" data-tab="overview"')
        # A link into the history (a chip, a page of the timeline or the tests) opens History.
        for qs in ('?hist=tests', '?timeline_page=2', '?per_page=25'):
            self.assertRegex(self.page(qs), r'class="tab active" data-tab="history"', qs)


if __name__ == '__main__':
    unittest.main()
