"""The IPTV Output page against the design that produced it (design/standard.md, mockup 88;
first built from mockup 53, dev/changelog/1526). Each case is a decision a careless edit would
quietly undo:

  * The page is the shared shell and parts: `.page-head` with its one line and About, the state
    the output is in above the tabs, then the tabs in the approved order, Channels a link to its
    own page, each tab its own address.
  * The Overview is four big numbers over Recent plays, with Watching now, Logins and Accounts
    in the side column, arranged with Customize this page.
  * Every table is the shared table with its phone card (`table.tbl.pcard` in `.table-scroll`).
  * Turn off is the Settings tab's first row; the Settings tab is the shared settings list,
    every row with its tier.
  * The script asks with `confirmModal`, never the native dialog, and leaves the page only
    through links.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_iptv_output_page_conformance
"""
import os
import re
import sys
import unittest
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.output_feed import FeedCase, feed_cfg  # noqa: E402

import app.output_feed as feed  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Tables(HTMLParser):
    """Every <table>'s classes, whether a .table-scroll wraps it, and its header cells' text."""

    def __init__(self):
        super().__init__()
        self.tables = []
        self._stack = []
        self._in_th = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'div':
            self._stack.append(attrs.get('class') or '')
        elif tag == 'table':
            self.tables.append({'class': attrs.get('class') or '',
                                'scroll': bool(self._stack) and 'table-scroll' in self._stack[-1],
                                'heads': []})
        elif tag == 'th':
            self._in_th = True
            self.tables[-1]['heads'].append('')

    def handle_endtag(self, tag):
        if tag == 'div' and self._stack:
            self._stack.pop()
        elif tag == 'th':
            self._in_th = False

    def handle_data(self, data):
        if self._in_th:
            self.tables[-1]['heads'][-1] += data.strip()


def _panel(html, tab):
    start = html.index(f'<div data-tab-panel="{tab}"')
    nxt = html.find('<div data-tab-panel=', start + 1)
    return html[start:nxt if nxt > 0 else len(html)]


class IptvOutputPageConformanceTests(FeedCase):
    def play(self):
        from datetime import datetime
        from app import db
        from app.database import FEED_PLAY_ENDED, OutputFeedPlay
        now = datetime.utcnow()
        db.session.add(OutputFeedPlay(
            kind=FEED_PLAY_ENDED, at=now, first_at=now, feed_id=feed.feed_id_of(self.alpha),
            label=f'channel {self.alpha.id} (Alpha)', client='192.168.1.23', feed_login='tv',
            channel_name='Alpha', message='Ended.', seconds=600))
        db.session.commit()

    def render(self, query='', **block):
        if block:
            self.t.sandbox_config(feed_cfg(**block))
        return self.client.get('/iptv-output' + query).get_data(as_text=True)

    def test_the_shell_is_the_shared_one(self):
        html = self.render()
        for needle in ('<div class="page-head">', 'data-about-open', '<p class="page-lede">',
                       'id="of-state"', '<nav class="tabs" id="of-tabs" role="tablist">'):
            self.assertIn(needle, html)
        # The Beta mark after the name, still being built (dev/changelog/1635), then the On chip.
        self.assertRegex(html, r'<h1>IPTV Output <span class="badge b-sched tip-plain beta-mark"[^>]*>Beta</span> <a class="badge b-done')
        for gone in ('page-sub', 'gd-actionbar', 'gd-statezone', 'gd-sections', 'id="of-channels"'):
            self.assertNotIn(gone, html)

    def test_the_tabs_come_in_the_approved_order_and_channels_is_its_own_page(self):
        html = self.render()
        strip = html[html.index('id="of-tabs"'):html.index('</nav>', html.index('id="of-tabs"'))]
        self.assertEqual(re.findall(r'data-tab="(\w+)" role="tab">([A-Z][a-z-]+(?: [a-z-]+)*)', strip),
                         [('overview', 'Overview'), ('logins', 'Logins'), ('pip', 'Picture-in-picture'),
                          ('activity', 'Activity'), ('settings', 'Settings')])
        self.assertRegex(strip, r'data-tab="logins"[^\n]*\n\s*<a class="tab" href="/iptv-output/arrange">Channels <span class="count">3</span></a>\n\s*<button[^>]*data-tab="pip"')
        # Each tab its own address: the server opens the one asked for, the rest hidden.
        for tab in ('overview', 'logins', 'pip', 'activity', 'settings'):
            html = self.render(f'?tab={tab}')
            self.assertRegex(html, rf'class="tab active" data-tab="{tab}"')
            self.assertIn(f'<div data-tab-panel="{tab}">', html)
            self.assertEqual(html.count('data-tab-panel='), 5)
            self.assertEqual(len(re.findall(r'data-tab-panel="\w+" hidden', html)), 4)
        self.assertIn('<div data-tab-panel="overview">', self.render('?tab=nothing'))

    def test_the_overview_is_four_numbers_over_its_cards(self):
        html = _panel(self.render(), 'overview')
        self.assertEqual(html.count('<div class="mtile'), 4)
        self.assertEqual(re.findall(r'<div class="m-k">([^<]+)</div>', html),
                         ['Channels on the output', 'Watching now', 'Plays in 30 days', 'Needs attention'])
        self.assertEqual(re.findall(r'data-section="(\w+)"', html), ['stats', 'plays', 'watching', 'logins', 'tvs', 'accounts'])
        self.assertRegex(html, r'data-layout-col="main">\s*<section class="card band-list" id="of-recent-short"')
        # A phone's order with nothing saved: Watching now before Recent plays (design/standard.md 3.4).
        import json
        html = self.render()
        boot = json.loads(html.split('id="of-layout-boot">')[1].split('</script>')[0])
        self.assertEqual(boot['sections'], ['stats', 'watching', 'plays', 'logins', 'tvs', 'accounts'])

    def test_a_card_moved_to_the_other_column_is_drawn_there(self):
        import json
        from app import db
        from app.database import UserPref
        db.session.add(UserPref(key='iptv_output_layout', value=json.dumps(
            {'order': ['stats', 'watching', 'plays', 'logins', 'accounts'], 'hidden': [], 'cols': {'logins': 'main'}})))
        db.session.commit()
        html = _panel(self.render(), 'overview')
        main = html[html.index('data-layout-col="main"'):html.index('data-layout-col="side"')]
        self.assertIn('id="of-logins-short"', main)
        self.assertIn('id="of-recent-short"', main)

    def test_the_settings_view_is_kept_for_this_page(self):
        from app import db
        from app.database import UserPref
        html = _panel(self.render(), 'settings')
        self.assertIn('data-view="basic" data-tier-pref="iptv_output_settings_view"', html)
        db.session.add(UserPref(key='iptv_output_settings_view', value='"advanced"'))
        db.session.commit()
        self.assertIn('data-view="advanced"', _panel(self.render(), 'settings'))

    def test_every_table_is_the_shared_table_with_its_phone_card(self):
        import app.pip_channels as pip
        from app.database import PIP_SOURCE_CHANNEL, PIP_SOURCE_GROUP
        pip.create(pip.clean({'name': 'PiP 1', 'swapped_copy': True,
                              'main': {'kind': PIP_SOURCE_CHANNEL, 'ref': self.alpha.provider_channel_id},
                              'inset': {'kind': PIP_SOURCE_GROUP, 'ref': self.group.id}}))
        self.session(feed.feed_id_of(self.alpha))
        self.play()
        for block in ({}, {'mode': 'redirect'}):
            parser = _Tables()
            parser.feed(self.render(**block))
            self.assertGreaterEqual(len(parser.tables), 3)
            for table in parser.tables:
                self.assertEqual(table['class'].split()[:2], ['tbl', 'pcard'])
                self.assertTrue(table['scroll'], 'a table outside .table-scroll')
        self.assertNotIn('tbl-cards', self.render())

    def test_the_picture_in_picture_tab_is_a_shared_table_with_a_stand_in_picture(self):
        """Mockup 63, dev/docs/DESIGN-pip-channels.md 12: its one primary action in the card's
        head, and a stand-in picture, never a live frame."""
        import app.pip_channels as pip
        from app.database import PIP_SOURCE_CHANNEL, PIP_SOURCE_GROUP
        pip.create(pip.clean({'name': 'PiP 1', 'swapped_copy': True,
                              'main': {'kind': PIP_SOURCE_CHANNEL, 'ref': self.alpha.provider_channel_id},
                              'inset': {'kind': PIP_SOURCE_GROUP, 'ref': self.group.id}}))
        card = _panel(self.render(), 'pip')
        parser = _Tables()
        parser.feed(card)
        self.assertEqual(len(parser.tables), 1)
        self.assertEqual(parser.tables[0]['heads'], ['#', 'Channel', 'Big picture', 'Small picture', 'Swapped copy', ''])
        self.assertRegex(card, r'<div class="card-head-actions"><button class="btn btn-sm btn-primary" data-act="pip-add">')
        self.assertIn('class="pip-tv"', card)
        self.assertNotIn('<img', card, 'a thumbnail is a stand-in: a live frame would open a connection')
        self.assertNotIn('<video', card)
        self.assertEqual(card.count('menu-item danger'), 1, 'Remove is the one destructive item')
        for label in ('Change', 'Swap the two pictures', 'Clear', 'Remove from the output'):
            self.assertIn(f'>{label}</button>', card)

    def test_activity_has_a_column_each_for_the_login_and_the_players_address(self):
        self.play()
        parser = _Tables()
        parser.feed(_panel(self.render(), 'activity'))
        heads = [t['heads'] for t in parser.tables]
        # The last, headless column is each finished play's row menu (dev/changelog/2018).
        self.assertIn(['Channel', 'Status', 'When', 'Login', 'Player address', ''], heads)

    def test_the_setup_dialog_is_the_shared_modal_and_steps_back_through_its_hooks(self):
        with open(os.path.join(REPO, 'static', 'js', 'pip-setup.js'), encoding='utf-8') as fh:
            js = fh.read()
        self.assertIn('buildModal(', js)
        self.assertIn('el.escapeHandler = picking ? closePicker : null', js)
        self.assertIn('el.backdropHandler = picking ? closePicker : null', js)
        self.assertNotIn('addEventListener(\'keydown\'', js, 'one Escape listener per overlay: wireModal\'s')
        self.assertNotRegex(js, r'(?<![A-Za-z])confirm\(')
        self.assertNotIn('location.href =', js)

    def test_the_connection_details_are_two_tabs_xtream_first(self):
        html = self.render()
        tabs = re.findall(r'data-act="tab" data-tab="(\w+)"', html)
        self.assertEqual(tabs, ['xtream', 'playlist'])
        self.assertRegex(html, r'class="tab active"[^>]*data-tab="xtream"')
        self.assertRegex(html, r'data-pane="playlist" hidden')

    def test_the_settings_tab_is_the_shared_list_with_turn_off_first(self):
        html = _panel(self.render(), 'settings')
        self.assertIn('<section class="card setlist" id="of-settings" data-view="basic"', html)
        rows = re.findall(r'<div class="frow" data-path="([^"]+)" data-tier="(\w*)"', html)
        self.assertEqual(len(rows), 17)
        self.assertEqual(rows[0], ('integrations.output_feed.enabled', 'basic'))
        self.assertIn('data-act="power-switch"', html[:html.index('integrations.output_feed.mode')])
        self.assertEqual([t for _p, t in rows if t not in ('basic', 'advanced')], [])
        self.assertEqual([p.rsplit('.', 1)[1] for p, t in rows if t == 'basic'], ['enabled', 'mode', 'max_viewers',
                                                                                    'up_next_results', 'rewind',
                                                                                    'rewind_minutes', 'find_commercials',
                                                                                    'mute_commercials'])
        self.assertEqual(html.count('class="fl-desc"'), 17)

    def test_off_is_a_banner_with_the_one_primary_action(self):
        html = self.render(enabled=False)
        self.assertIn('notice-banner notice-banner-warn of-banner', html)
        page = html[html.index('id="of-state"'):]
        self.assertEqual(page[:page.index('id="of-tabs"')].count('btn btn-primary'), 1)
        self.assertRegex(html, r'<a class="badge b-fail tip-plain of-power"[^>]*>Off</a>')

    def test_the_script_uses_the_shared_dialog_and_never_navigates_by_hand(self):
        with open(os.path.join(REPO, 'static', 'js', 'iptv-output.js'), encoding='utf-8') as fh:
            js = fh.read()
        self.assertIn('confirmModal(', js)
        self.assertIn('initTabs(tabStrip', js)
        self.assertIn('initSectionLayout(', js)
        self.assertNotRegex(js, r'(?<![A-Za-z])confirm\(')
        self.assertNotRegex(js, r'\balert\(')
        self.assertNotIn('location.href =', js)
        self.assertNotIn('innerHTML = \'\'', js)

    def test_no_emoji_or_raw_glyph_stands_in_for_an_icon(self):
        html = self.render()
        body = html[html.index('id="of-state"'):html.rindex('<script src')]
        self.assertNotRegex(body, '[\u2190-\u21ff\u2700-\u27bf\U0001f300-\U0001faff]')


class WarningSubLineTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-11-26 04:01 PM: a `.rl-prog` cell's second line marked
    `.text-warning` drew muted, because `.rl-prog .s` outranks the bare `.text-warning`. Every
    such line (this page's Logins, Watching now and Accounts cards, a rule's postponed game, a
    league's categories) needs a rule at least as specific that keeps the warning color."""

    def test_a_warning_sub_line_keeps_the_warning_color(self):
        with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as f:
            css = f.read()
        self.assertRegex(css, r'(^|[,}\s])\.rl-prog \.s\.text-warning\s*(,[^{]*)?\{[^}]*color:\s*var\(--warn\)')


class PhoneLineTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-10 @ 05:36:12 PM: a phone card's `.pc-only` line inside an
    `.rl-prog` cell showed on a desktop too, since `.rl-prog .s` outranks `.pc-only`, so the
    Logins and Activity tables repeated their columns under each name."""

    def test_a_phone_line_in_a_program_cell_hides_on_a_desktop_and_shows_on_a_phone(self):
        with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as f:
            css = f.read()
        self.assertRegex(css, r'(^|\n)\.rl-prog \.s\.pc-only \{ display: none; \}')
        phone = css[css.index('table.pcard .pc-only { display: block; }'):]
        self.assertIn('table.pcard .rl-prog .s.pc-only { display: block; }', phone[:200])


if __name__ == '__main__':
    unittest.main()
