"""A league's page in the redesign (design/standard.md, the Sports rebuild, dev/changelog/1971).

The page header (back to Sports, the league's mark by its name, its status chip, one line), the
league picker beside the page, five tabs each its own address, the Games tab's big numbers and
band list of days with the event row, Customize with two columns, and the Settings tab's Basic and
Advanced list. The old page's pieces (its action bar, its stacked sections, its games table and
its pages of games) are gone. Made-up league; a throwaway temp SQLite database.

  python3 -m unittest tests.test_sports_page_conformance
"""
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402

from app import db, sports_view  # noqa: E402
from app.database import SportsEvent, SportsFollow, SportsLeague, UserPref  # noqa: E402

TABS = ['games', 'teams', 'settings', 'matching', 'log']


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        self.league = SportsLeague(tsdb_id=9001, name='Pretend League', sport='American Football',
                                   current_season='2099', match_terms=json.dumps(['PFL']))
        db.session.add(self.league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        now = datetime.utcnow()
        for i in range(3):
            start = now + timedelta(days=1, hours=i)
            db.session.add(SportsEvent(tsdb_id=7000 + i, league_id=self.league.id, name=f'Gulls vs Bears {i}',
                                       home_team_id=101, away_team_id=102, home_name='Bears', away_name='Gulls',
                                       start_at=start, local_date=start.date(), venue='Pretend Field'))
        db.session.commit()

    def page(self, query=''):
        r = self.t.client.get(f'/sports/{self.league.id}{query}')
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def region(self, html, start, end):
        at = html.index(start)
        return html[at:html.index(end, at)]


class HeaderTests(_Case):
    def test_the_header_is_the_shared_one_with_the_mark_status_and_one_line(self):
        html = self.page()
        head = self.region(html, '<div class="page-head">', '</h1>')
        self.assertIn('<a class="ph-back" href="/sports">', head)
        self.assertIn('>Sports</a>', head)
        self.assertIn('class="logo-tile league ic xl"', head)
        self.assertIn('<span>Pretend League</span>', head)
        self.assertIn('class="badge b-done tip-plain"', head)
        self.assertRegex(html, r'<p class="page-lede">American Football · 2099 season · Following all games</p>')

    def test_the_old_action_bar_and_stacked_sections_are_gone(self):
        html = self.page()
        for old in ('class="gd-head"', 'class="gd-statezone"', 'id="sp-actionbar"', 'class="gd-sections"',
                    'id="sp-sections"', 'Customize sections&hellip;', 'All Leagues'):
            self.assertNotIn(old, html, old)

    def test_the_header_menu_holds_the_leagues_actions(self):
        menu = self.region(self.page(), 'aria-label="More for Pretend League"', '</span>\n  <button')
        for item in ('Run a health check on the next game', 'Health check results for the next game',
                     'Make a channel group from the next game', 'On TheSportsDB', 'Stop following', 'Delete league'):
            self.assertIn(item, menu, item)

    def test_a_league_not_followed_offers_follow_again_as_its_main_action(self):
        SportsFollow.query.delete()
        db.session.commit()
        head = self.region(self.page(), '<div class="page-head">', 'class="menu-wrap"')
        self.assertIn('class="btn btn-primary" data-act="refollow">Follow again</button>', head)


class LayoutTests(_Case):
    def test_the_picker_sits_beside_the_tabs(self):
        html = self.page()
        wrap = html[html.index('<div class="lp-wrap">'):]
        self.assertLess(wrap.index('class="league-picker"'), wrap.index('class="lp-main"'))
        self.assertLess(wrap.index('class="lp-main"'), wrap.index('id="sp-tabs"'))

    def test_five_tabs_each_with_its_panel_and_address(self):
        html = self.page()
        self.assertEqual(re.findall(r'class="tab[^"]*" data-tab="(\w+)"', html), TABS)
        self.assertEqual(re.findall(r'data-tab-panel="(\w+)"', html), ['games', 'settings', 'teams', 'matching', 'log'])
        self.assertIn('<button type="button" class="tab active" data-tab="games" role="tab">Games <span class="count">3</span>', html)
        log = self.page('?tab=log')
        self.assertIn('class="tab active" data-tab="log"', log)
        self.assertIn('<div data-tab-panel="log">', log)
        self.assertIn('<div data-tab-panel="games" hidden>', log)
        self.assertIn('id="sp-customize" data-act="sections"', log)
        self.assertRegex(log, r'id="sp-customize"[^>]* hidden>')

    def test_the_games_tab_is_big_numbers_then_a_main_and_a_side_column(self):
        html = self.page()
        games = self.region(html, '<div data-tab-panel="games"', '<div data-tab-panel="settings"')
        self.assertEqual(games.count('<div class="mtile">'), 4)
        main = self.region(games, 'data-layout-col="main"', 'data-layout-col="side"')
        self.assertIn('data-section="games"', main)
        side = games[games.index('data-layout-col="side"'):]
        self.assertEqual(re.findall(r'data-section="(\w+)"', side), ['setsum', 'autocheck', 'guidecheck', 'about'])
        self.assertIn('sectionCols: {"about": "side", "autocheck": "side", "games": "main", "guidecheck": "side", '
                      '"setsum": "side", "stats": "top"}', html)

    def test_the_games_are_a_band_list_of_days_with_no_table_or_pages(self):
        html = self.page()
        self.assertIn('<section class="card band-list ev-card" id="sp-games"', html)
        games = self.region(html, 'id="sp-games"', '</section>')
        self.assertEqual(games.count('class="band-row ev-row'), 3)
        self.assertEqual(re.findall(r'<span class="band-name">([^<]+)</span>', games), ['Tomorrow'])
        for old in ('<table', 'tbl-cards', 'sp-pager', 'sp-next'):
            self.assertNotIn(old, games, old)
        self.assertRegex(games, r'class="chip active" href="[^"]+" data-games-link>All<span class="chip-n">3</span>')
        self.assertNotIn('class="btn btn-sm" data-act="game-check"', games, 'Run a health check is in the row menu')

    def test_a_day_with_games_in_the_guide_folds_the_rest(self):
        rows = [{'day': 'Today', 'game': 'A at B', 'in_guide': True}, {'day': 'Today', 'game': 'C at D', 'in_guide': False}]
        self.assertEqual(sports_view._day_bands(rows, True)[0]['folded'], ['C at D'])
        self.assertEqual([r['folds'] for r in rows], [False, True])
        self.assertEqual(sports_view._day_bands(rows, False)[0]['folded'], [], 'a filtered list folds nothing')
        self.assertEqual(sports_view._day_bands(rows[1:], True)[0]['folded'], [], 'a day with none in the guide shows them')

    def test_a_game_with_something_to_say_is_never_folded(self):
        listed = {'day': 'Today', 'game': 'A at B', 'in_guide': True}
        for key, value in (('held', {'id': 1}), ('replay_held', {'id': 2}), ('failed', {'id': 3}),
                           ('checking', {'done': 0, 'total': 3}), ('live', {'on': True})):
            row = {'day': 'Today', 'game': 'C at D', 'in_guide': False, key: value}
            self.assertEqual(sports_view._day_bands([dict(listed), row], True)[0]['folded'], [], key)
            self.assertFalse(row['folds'], key)

    def test_a_card_the_person_moved_is_drawn_in_its_column(self):
        db.session.add(UserPref(key=sports_view.LAYOUT_PREF_KEY, value=json.dumps(
            {'order': list(sports_view.LAYOUT), 'hidden': [], 'cols': {'about': 'main', 'stats': 'side', 'games': 'x'}})))
        db.session.commit()
        games = self.region(self.page(), '<div data-tab-panel="games"', '<div data-tab-panel="settings"')
        main = self.region(games, 'data-layout-col="main"', 'data-layout-col="side"')
        self.assertEqual(re.findall(r'data-section="(\w+)"', main), ['games', 'about'])
        side = games[games.index('data-layout-col="side"'):]
        self.assertEqual(re.findall(r'data-section="(\w+)"', side), ['setsum', 'autocheck', 'guidecheck'])


class SettingsTabTests(_Case):
    def test_one_settings_list_basic_first_with_advanced_rows_tagged(self):
        html = self.page()
        self.assertIn('<section class="card setlist" id="sp-settings"', html)
        card = self.region(html, 'id="sp-settings"', '<div data-tab-panel="teams"')
        self.assertIn('data-view="basic"', card)
        for basic in ('Go by', 'Check channels before', 'Recording quality'):
            row = card[:card.index(f'<span class="fl-name">{basic}</span>')]
            self.assertNotIn('data-tier="advanced"', row[row.rindex('<div class="frow'):], basic)
        for advanced in ('Health check profile', 'How far the check goes', 'IPTV output quality'):
            row = card[card.rindex('<div class="frow', 0, card.index(f'<span class="fl-name">{advanced}</span>')):]
            self.assertTrue(row.startswith('<div class="frow" data-tier="advanced">'), advanced)
            self.assertIn('<span class="tier-badge">Advanced</span>', row[:row.index('</div>', row.index('fl-name'))])
        self.assertIn('<div class="set-block" data-tier="advanced" id="sp-autocheck"', card)

    def test_advanced_once_opened_is_kept_for_this_page(self):
        db.session.add(UserPref(key=sports_view.SETTINGS_VIEW_PREF, value=json.dumps('advanced')))
        db.session.commit()
        self.assertIn('id="sp-settings" data-view="advanced"', self.page())


class GamesCardContainerTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-10 @ 01:14:34 PM and its phone follow-up (dev/changelog/1973).

    The games card is a size container so its rows take their shape from its own width, and only
    above 960px: on a phone it is a flex item of a column that sizes items to their content, and a
    size container has none, so the card drew 2px wide. jsdom computes no layout, so this reads
    the stylesheet: the declaration's enclosing blocks are the desktop media query alone.
    """

    def _enclosing(self, css, at):
        preludes, depth = [], 0
        for i in range(at - 1, -1, -1):
            if css[i] == '}':
                depth += 1
            elif css[i] == '{':
                if depth:
                    depth -= 1
                    continue
                start = max(css.rfind('}', 0, i), css.rfind('{', 0, i), css.rfind('*/', 0, i) + 1) + 1
                preludes.append(' '.join(css[start:i].split()))
        return preludes

    def test_the_games_card_is_a_container_on_desktop_only(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'static', 'css', 'style.css')) as f:
            css = f.read()
        found = [m.start() for m in re.finditer(r'container:\s*ev-card\b', css)]
        self.assertEqual(len(found), 1)
        self.assertEqual(self._enclosing(css, found[0]), ['.ev-card', '@media (min-width: 961px)'])

    def _phone_rule(self, css, selector):
        """The declarations of `selector`'s rule in the phone media query."""
        for m in re.finditer(r'(?m)^\s*' + re.escape(selector) + r'\s*\{([^}]*)\}', css):
            if self._enclosing(css, m.end(1)) == [selector, '@media (max-width: 960px)']:
                return ' '.join(m.group(1).split())
        self.fail(f'no {selector} rule in the phone media query')

    def test_phone_cards_take_the_columns_width(self):
        """dev/changelog/1974: the desktop grid's align-items: start reached the phone's flex
        column, so each card was sized to its content and the folded-games line, all no-wrap text,
        set the games card 548px wide on a 375px phone."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'static', 'css', 'style.css')) as f:
            css = f.read()
        self.assertIn('align-items: stretch', self._phone_rule(css, '.lg-cols'))
        self.assertIn('white-space: normal', self._phone_rule(css, '.fold-row b'))
        self.assertIn('display: none', self._phone_rule(css, '.fold-names'))


if __name__ == '__main__':
    unittest.main()
