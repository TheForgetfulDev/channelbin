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
  * **History's three lists show more in place** (dev/changelog/2103): Activity in
    _activity_list.html's icon rows with its chips, Test history and Recordings that scored it
    sorted on the server by their headings, each 25 at first and Show 25 more; a link changes
    only its own list's parameters. Test history is the stream's tests, another account's copy's
    named and not deletable here.
  * **Accounts and Guide are flush tables with a phone card**: the carriers sorted in place, by
    account name to start; a guide source's actions in its row menu.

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
        self.assertEqual(where['history'], ['timeline', 'tests', 'recordings'])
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
        for qs in ('?hist=tests', '?shown=50', '?tsort=bitrate', '?recs_shown=50',
                   '?timeline_page=2', '?per_page=25'):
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
        self.assertIn('Not in the TV Guide: no row of its own and no merged channel that shows it.', card)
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


def _card(html, card_id):
    return _between(html, f'id="{card_id}"', '</section>')


def _rows(card):
    return re.findall(r'<tr(?: class="[^"]*")?>\s*<td class="pc-main">\s*<div class="row-name">([^<]+)</div>', card)


class HistoryTabTests(_Page):
    """History's lists show more in place and sort on the server (dev/changelog/2103)."""

    def _tests(self, n, **each):
        base = datetime.utcnow() - timedelta(days=1)
        for i in range(n):
            kw = {k: (v(i) if callable(v) else v) for k, v in each.items()}
            seed.make_channel_test(self.ch, status=kw.pop('status', TEST_STATUS_COMPLETED),
                                   test_started_at=base + timedelta(minutes=i),
                                   test_ended_at=base + timedelta(minutes=i, seconds=30), **kw)
        db.session.commit()

    def test_activity_is_icon_rows_with_show_more(self):
        from app.database import ChannelEvent, CHANNEL_ADDED_TO_GUIDE
        for i in range(30):
            db.session.add(ChannelEvent(channel_id=self.ch.id, event_type=CHANNEL_ADDED_TO_GUIDE,
                                        detail=f'event {i}'))
        db.session.commit()
        card = _card(self.page('?tab=history'), 'cd-timeline')
        self.assertIn('class="card band-list" data-section="timeline" id="cd-timeline"', self.page())
        self.assertIn('data-owns="hist,shown"', self.page())
        self.assertIn('<ul class="act-list act-icons">', card)
        self.assertEqual(card.count('class="act-row"'), 25)
        self.assertRegex(card, r'<a class="btn btn-sm" data-hist-more href="/channels/\d+\?tab=history&amp;shown=50">Show 5 more</a>')
        self.assertNotIn('timeline_per_page', card)
        more = _card(self.page('?tab=history&shown=50'), 'cd-timeline')
        self.assertEqual(more.count('class="act-row"'), 30)
        self.assertNotIn('data-hist-more', more)

    def test_the_old_timeline_and_its_pages_are_gone(self):
        tpl = _read('templates/channels/detail.html')
        for gone in ('_timeline.html', 'timeline_pagination', 'test_pagination', 'per_page',
                     'test-history-controls', 'Activity Timeline', 'Recording Observations'):
            self.assertNotIn(gone, tpl, gone)
        self.assertIn("bindHistoryChips(sel, { after: () => bindServerSort(sel) })",
                      _read('static/js/channel-detail.js'))

    def test_tests_show_25_then_more_from_the_server(self):
        self._tests(30)
        card = _card(self.page('?tab=history'), 'cd-tests')
        self.assertEqual(len(_rows(card)), 25)
        self.assertIn('<span class="cnt">30</span>', card)
        self.assertRegex(card, r'data-hist-more href="/channels/\d+\?tab=history&amp;tests_shown=50">Show 5 more</a>')
        self.assertEqual(len(_rows(_card(self.page('?tests_shown=50'), 'cd-tests'))), 30)

    def test_a_heading_sorts_every_test_and_not_only_those_shown(self):
        # The oldest test has the highest bitrate: newest first, it is not among the 25 shown.
        self._tests(30, bitrate_kbps=lambda i: 9000 - i * 100)
        card = _card(self.page('?tsort=bitrate&tdir=desc'), 'cd-tests')
        self.assertIn('9000 kbps', card)
        self.assertLess(card.index('9000 kbps'), card.index('8900 kbps'))
        self.assertNotIn('6100 kbps', card)
        # The heading in use says which way, and links to the other way; the rest start their own.
        self.assertRegex(card, r'<th class="num sortable sorted" aria-sort="descending"><a href="[^"]*tsort=bitrate&amp;tdir=asc" data-hist-sort>Bitrate')
        self.assertRegex(card, r'<a href="/channels/\d+\?tab=history" data-hist-sort>Tested')
        self.assertIn('"k": "bitrate"', card)

    def test_a_missing_value_sorts_last_either_way(self):
        self._tests(3, bitrate_kbps=lambda i: None if i == 2 else 1000 + i)
        for way, want in (('asc', ['1000 kbps', '1001 kbps', '--']), ('desc', ['1001 kbps', '1000 kbps', '--'])):
            card = _card(self.page(f'?tsort=bitrate&tdir={way}'), 'cd-tests')
            self.assertEqual(re.findall(r'(?:of frames|frames --) · (\d+ kbps|--) ·', card), want, way)

    def test_status_sorts_failures_first(self):
        self._tests(3, status=lambda i: [TEST_STATUS_COMPLETED, 'FAILED', TEST_STATUS_COMPLETED][i],
                    error_detail=lambda i: 'slow' if i == 2 else None)
        card = _card(self.page('?tsort=status'), 'cd-tests')
        labels = re.findall(r'class="badge (b-done|b-warn|b-fail)', card)
        self.assertEqual(labels, ['b-fail', 'b-warn', 'b-done'])

    def test_a_list_link_keeps_the_other_lists(self):
        self._tests(30)
        card = _card(self.page('?hist=tests&shown=50&tsort=bitrate&recs_shown=50'), 'cd-tests')
        self.assertIn('?tab=history&amp;hist=tests&amp;shown=50&amp;tsort=bitrate&amp;recs_shown=50'
                      '&amp;tests_shown=50" >', card.replace('">Show', '" >Show'))
        util = _read('static/js/util.js')
        self.assertIn('function historyHref(card, href)', util)
        self.assertIn("closest('[data-hist], [data-hist-more], [data-hist-sort]')", util)

    def test_another_copys_stream_test_is_listed_named_and_not_deleted_here(self):
        from app import duplicate_streams
        from app.database import SCOPE_ACCOUNT, SCOPE_STREAM
        other = seed.make_account(name='Backup Pack')
        copy = seed.make_channel(other, name='FS1 HD')
        for c in (self.ch, copy):
            c.stream_url = c.raw_stream_url = 'http://streams.example/live/u/p/501.ts'
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        seed.make_channel_test(copy, status=TEST_STATUS_COMPLETED, scope=SCOPE_STREAM, bitrate_kbps=4321,
                               carrier_account_id=other.id, lifetime_score_after=77)
        seed.make_channel_test(copy, status='FAILED', scope=SCOPE_ACCOUNT, bitrate_kbps=1234)
        own = seed.make_channel_test(self.ch, status=TEST_STATUS_COMPLETED, bitrate_kbps=5555)
        db.session.commit()
        card = _card(self.page('?tab=history'), 'cd-tests')
        self.assertIn('4321 kbps', card)
        self.assertNotIn('1234 kbps', card, "a copy's own account's failure is never this row's")
        self.assertRegex(card, rf'<a class="tip-plain" href="/channels/{copy.id}" data-tip="Another account\'s copy\.')
        self.assertIn('>On Backup Pack</a>', card)
        # Named once: the line above names its account, so no "Through" names it again.
        self.assertNotIn('Through Backup Pack', card)
        self.assertIn("That copy's lifetime score.", card)
        self.assertEqual(re.findall(r'data-act="delete-test" data-test-id="(\d+)"', card), [str(own.id)])


class AccountsAndGuideTabTests(_Page):
    def test_the_carriers_are_a_flush_table_sorted_in_place(self):
        self.ch.health_score = 64
        db.session.commit()
        card = _card(self.page('?tab=accounts'), 'cd-carriers')
        self.assertIn('class="tbl pcard cards-under-900" id="cd-carriers-tbl"', card)
        for k in ('acct', 'listed', 'cat', 'score'):
            self.assertIn(f'data-sort="{k}"', card)
        self.assertRegex(card, r'<tr data-order="0" data-acct="sports pack" data-listed="fs1" data-cat="us\| sport" data-score="64"')
        self.assertRegex(card, r'<span class="h-mini hb-[\w-]+">64</span>')
        self.assertIn('id="cd-carriers-sort-btn"', card)
        js = _read('static/js/channel-detail.js')
        self.assertIn("state: { k: 'acct', dir: 1 }", js)

    def test_the_stream_url_card_keeps_its_copy(self):
        html = self.page('?tab=accounts')
        card = _card(html, 'cd-url')
        self.assertIn('id="stream-url-text"', card)
        self.assertIn('data-act="copy-url" id="copy-btn"', card)

    def test_a_guide_source_row_offers_its_actions_in_a_menu(self):
        tpl = _read('templates/channels/detail.html')
        guide = _between(tpl, '<div data-tab-panel="guide"', '<div data-tab-panel="history"')
        self.assertNotIn('gs-key-actions', tpl)
        self.assertIn('<table class="tbl pcard">', guide)
        for item in ('data-act="epg-override"', 'data-act="epg-key-set"', 'data-act="epg-key-clear"'):
            self.assertRegex(guide, rf'class="menu-item" {item}')
        self.assertNotRegex(guide, r'class="btn btn-sm" data-act="epg-')


if __name__ == '__main__':
    unittest.main()
