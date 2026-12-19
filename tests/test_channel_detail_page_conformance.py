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
  * **Overview is two columns** (3.4, 4.4; dev/changelog/2101): Health and latest test, What's
    on and Kept off games, beside In the guide and your groups, Settings and Recent activity,
    arranged per device and drawn arranged on the first paint. The old one-page layout carries
    its hidden cards to both devices.
  * **The Settings tab is a Settings list** (4.14), Basic and Advanced, each setting saved as it
    changes; the Settings dialog and its chips are gone.
  * **A passed last test is Healthy only when the score agrees**: over a score in a band Settings
    counts as failing the banner is amber, "Passed its last test", and names the score.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_channel_detail_page_conformance
"""
import json
import os
import re
import sys
import unittest
from unittest import mock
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


def _layout(html):
    return json.loads(html.split('id="cd-layout-data">', 1)[1].split('</script>', 1)[0])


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
        html = self.page()
        self.assertRegex(html, r'notice-banner notice-banner-ok" id="cd-status"')
        self.assertIn('notice-banner-title">Healthy<', html)

    def test_a_pass_over_a_failing_score_is_not_called_healthy(self):
        """A channel whose last test passed while its score sat in the failing band read Healthy
        in green beside a score of 15 (dev/docs/BUGS.md 2026-12-18, dev/changelog/2101)."""
        self._tested()
        self.ch.health_score = 15
        self.ch.health_score_sample_count = 23
        db.session.commit()
        html = self.page()
        self.assertRegex(html, r'notice-banner notice-banner-warn" id="cd-status"')
        self.assertIn('notice-banner-title">Passed its last test<', html)
        self.assertNotIn('notice-banner-title">Healthy<', html)
        status = _between(html, 'id="cd-status"', '</div>\n</div>')
        self.assertIn('Its health score is 15, Poor', status)
        self.assertIn('from 23 observations', status)

    def test_a_pass_is_healthy_when_no_band_counts_as_failing(self):
        self._tested()
        self.ch.health_score = 15
        db.session.commit()
        with mock.patch('app.routes.channels._score_failing', return_value=False):
            html = self.page()
        self.assertIn('notice-banner-title">Healthy<', html)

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
        self.assertEqual(where['overview'], ['health', 'whatson', 'inguide', 'setsum', 'recent'])
        self.assertEqual(where['guide'], ['guide'])
        self.assertEqual(where['history'], ['timeline', 'recordings', 'tests'])
        self.assertEqual(where['accounts'], ['carriers', 'url'])
        self.assertEqual(where['settings'], [])
        self.assertIn('class="card setlist" id="cd-settings"', html)

    def test_customize_arranges_overview_alone(self):
        """A card on another tab always shows there: Customize lists Overview's cards only, so
        a layout saved when the page was one column cannot leave a tab empty."""
        lay = _layout(self.page())
        self.assertEqual(lay['sections'], ['health', 'whatson', 'games', 'inguide', 'setsum', 'recent'])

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


class OverviewTests(_Page):
    def test_two_columns_drawn_arranged(self):
        html = self.page()
        panel = _between(html, 'data-tab-panel="overview"', 'data-tab-panel="guide"')
        self.assertIn('<style id="cd-layout-first">', panel)
        main = _between(panel, 'data-layout-col="main"', 'data-layout-col="side"')
        side = panel[panel.index('data-layout-col="side"'):]
        self.assertEqual(re.findall(r'data-section="(\w+)"', main), ['health', 'whatson'])
        self.assertEqual(re.findall(r'class="card[^"]*" data-section="(\w+)"', side),
                         ['inguide', 'setsum', 'recent'])
        lay = _layout(html)
        self.assertEqual(lay['key'], 'channel_overview_layout')
        self.assertEqual(lay['cols'], {'health': 'main', 'whatson': 'main', 'games': 'main',
                                       'inguide': 'side', 'setsum': 'side', 'recent': 'side'})
        js = _read('static/js/channel-detail.js')
        self.assertIn('perDevice: true', js)
        self.assertIn('sectionCols: LAY.cols', js)

    def test_the_one_page_layout_carries_its_hidden_cards(self):
        """The old layout was one for every device: a card hidden there starts hidden on both,
        its Settings and Activity Timeline as the new Settings and Recent activity."""
        from app.database import UserPref
        db.session.add(UserPref(key='channel_detail_sections', value=json.dumps(
            {'order': ['whatson', 'health', 'settings', 'timeline'], 'hidden': ['settings', 'timeline', 'guide']})))
        db.session.commit()
        lay = _layout(self.page())
        for device in ('desk', 'phone'):
            self.assertEqual(lay[device]['hidden'], ['setsum', 'recent'], device)
            self.assertEqual(lay[device]['order'], lay['sections'], device)

    def test_a_layout_of_its_own_wins_over_the_carried_one(self):
        from app.database import UserPref
        db.session.add(UserPref(key='channel_detail_sections', value=json.dumps(
            {'order': ['health'], 'hidden': ['health']})))
        db.session.add(UserPref(key='channel_overview_layout', value=json.dumps(
            {'order': ['recent', 'health'], 'hidden': []})))
        db.session.commit()
        lay = _layout(self.page())
        self.assertEqual(lay['desk']['hidden'], [])
        self.assertEqual(lay['phone']['hidden'], ['health'])

    def test_health_and_latest_test_is_one_card_with_its_picture_and_measurements(self):
        self._tested()
        html = self.page()
        card = _between(html, 'id="cd-health"', '</section>')
        self.assertIn('Health and latest test', card)
        self.assertIn('class="health-score-num', card)
        self.assertIn('class="cd-test"', card)
        self.assertIn('class="bigthumb', card)
        self.assertIn('class="statlist single"', card)
        self.assertIn('data-tab-go="history" data-tab-scroll="#cd-tests"', card)
        self.assertIn('id="cd-health-state"', card)

    def test_in_the_guide_card_names_the_state_and_offers_both_doors(self):
        card = _between(self.page(), 'id="cd-inguide"', '</section>')
        self.assertIn('Not in the TV Guide: no row of its own and no group that shows it.', card)
        self.assertIn('form="cd-guide-form"', card)
        self.assertIn('>Add to Guide<', card)
        self.assertIn('data-act="add-group"', card)

    def test_settings_summary_reads_what_was_chosen_and_opens_the_tab(self):
        self.ch.manual_health_adjustment = -20
        self.ch.notes = 'Blacks out on Sundays'
        db.session.commit()
        card = _between(self.page(), 'id="cd-setsum"', '</section>')
        self.assertIn('-20', card)
        self.assertIn('Note added', card)
        self.assertIn('data-tab-go="settings"', card)

    def test_recent_activity_is_the_newest_entries_in_icon_rows(self):
        for i in range(7):
            db.session.add(ChannelTest(channel_id=self.ch.id, status=TEST_STATUS_COMPLETED,
                                       test_started_at=datetime.utcnow() - timedelta(hours=i + 1),
                                       test_ended_at=datetime.utcnow() - timedelta(hours=i + 1)))
        db.session.commit()
        card = _between(self.page('?hist=changes'), 'id="cd-recent"', '</section>')
        # Five, whatever the History chip in the address keeps.
        self.assertEqual(card.count('class="act-row"'), 5)
        self.assertEqual(card.count('class="act-lead"><span class="icon-tile it-green"'), 5)
        self.assertIn('7 entries in all', card)
        self.assertIn('data-tab-go="history"', card)
        self.assertNotIn('ch-breakdown', card)

    def test_kept_off_games_sends_its_score_adjustment_to_the_settings_row(self):
        card = {'rows': [], 'hidden': None,
                'last': {'reason_label': 'Drops every minute', 'note': ''}}
        with mock.patch('app.channel_avoids.channel_card', return_value=card):
            html = self.page()
        games = _between(html, 'id="cd-games"', '</section>')
        self.assertIn('data-tab-go="settings" data-set-focus="adjust"', games)
        self.assertNotIn('data-act="settings"', games)
        self.assertIn('id="cd-games"', _between(html, 'data-layout-col="main"', 'data-layout-col="side"'))

    def test_recent_activity_rows_give_their_text_a_track(self):
        """dev/docs/BUGS.md 2026-12-18 07:34 PM: the icon rows kept the chip rows' 120px and
        200px tracks, so in the 360px side column the text's track was 0px wide."""
        db.session.add(ChannelTest(channel_id=self.ch.id, status=TEST_STATUS_COMPLETED,
                                   test_started_at=datetime.utcnow() - timedelta(hours=1),
                                   test_ended_at=datetime.utcnow() - timedelta(hours=1)))
        db.session.commit()
        card = _between(self.page(), 'id="cd-recent"', '</section>')
        self.assertIn('<ul class="act-list act-icons">', card)
        css = _read('static/css/style.css')
        self.assertIn('.act-icons > .act-row { grid-template-columns: 36px minmax(0, 1fr) auto;', css)
        side = re.search(r'\.lg-col\[data-layout-col="side"\] \.act-icons > \.act-row \{([^}]*)\}', css)
        self.assertIsNotNone(side)
        self.assertIn('grid-template-columns: 36px minmax(0, 1fr);', side.group(1))
        self.assertIn('"lead main" "lead when"', side.group(1))

    def test_a_narrow_desktop_window_puts_the_columns_one_under_the_other(self):
        """dev/docs/BUGS.md 2026-12-18 07:34 PM: at 1024px with the sidebar open the main column
        was 348px and the test's measurements ran under the side column."""
        html = self.page()
        rule = re.search(r'@media \(max-width: 1279px\) and \(min-width: 961px\) \{(.*?)\n\}', html, re.S)
        self.assertIsNotNone(rule)
        self.assertIn('#cd-layout { grid-template-columns: minmax(0, 1fr); }', rule.group(1))
        self.assertIn('#cd-layout > .lg-col { grid-row: auto; }', rule.group(1))

    def test_recent_activity_is_swapped_by_the_live_refresh(self):
        self.assertIn("'#cd-recent'", _read('static/js/channel-detail.js'))

    def test_the_group_page_keeps_its_chip_rows(self):
        tpl = _read('templates/channels/group_detail.html')
        self.assertNotIn("lead='icon'", tpl)

    def test_whats_on_is_drawn_again_when_overview_first_shows(self):
        self.assertIn("dispatchEvent(new CustomEvent('guide:shown'))", _read('static/js/channel-detail.js'))
        guide = _read('static/js/guide.js')
        self.assertIn("addEventListener('guide:shown'", guide)
        self.assertIn('if (area && !area.clientWidth) _drawnHidden = true;', guide)


class SettingsTabTests(_Page):
    def test_a_settings_list_saved_as_it_changes(self):
        html = self.page('?tab=settings')
        card = _between(html, 'id="cd-settings"', '</section>')
        self.assertIn('data-view="basic"', card)
        self.assertIn('A change is saved as you make it.', card)
        self.assertIn('id="cd-settings-body"', card)
        js = _read('static/js/channel-detail.js')
        self.assertIn('settingsTierBar(setView, 0)', js)
        self.assertIn("settingsCard.addEventListener('change', onSettingsChange)", js)

    def test_the_view_a_person_chose_is_kept(self):
        from app.database import UserPref
        db.session.add(UserPref(key='channel_detail_settings_view', value='"advanced"'))
        db.session.commit()
        self.assertIn('class="card setlist" id="cd-settings" data-view="advanced"', self.page())

    def test_the_dialog_and_its_chips_are_gone(self):
        html = self.page()
        js = _read('static/js/channel-detail.js')
        for gone in ('cd-setbar', 'openSettingsModal', 'renderSettingsBar', "title: 'Settings'"):
            self.assertNotIn(gone, js)
            self.assertNotIn(gone, html)
        self.assertNotIn('data-act="settings"', html)
        self.assertNotIn('#cd-setbar', _read('templates/channels/detail.html'))


if __name__ == '__main__':
    unittest.main()
