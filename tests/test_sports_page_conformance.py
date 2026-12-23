"""The Sports pages in the redesign (design/standard.md, the Sports rebuild).

A league's page (dev/changelog/1971): the page header (back to Sports, the league's mark by its
name, its status chip, one line), the league picker beside the page, five tabs each its own
address, the Games tab's big numbers and band list of days with the event row, Customize with two
columns, and the Settings tab's Basic and Advanced list. The old page's pieces (its action bar, its
stacked sections, its games table and its pages of games) are gone.

The Sports page (dev/changelog/1975): the header with Follow a league, the picker with Every league
chosen, Events and Settings tabs, every followed league's events this week as one band list with
each row's league, the big numbers, Recording soon and Between seasons beside them, and Defaults for
every league with the TheSportsDB credit on Settings. The old list of leagues, its sort chip and its
column headers are gone. Made-up leagues; a throwaway temp SQLite database.

  python3 -m unittest tests.test_sports_page_conformance
"""
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402

from app import db, sports_view  # noqa: E402
from app.database import (  # noqa: E402
    AutoRule, Recording, RecordingSports, SportsEvent, SportsFetch, SportsFollow, SportsLeague, SportsLeagueCategory,
    UserPref,
)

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
        # Noon tomorrow in the display timezone: three games an hour apart from "now plus
        # a day" fell on two local days whenever the suite ran after 10 PM there.
        zone = ZoneInfo('America/New_York')
        noon = (datetime.now(zone) + timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0)
        first = noon.astimezone(timezone.utc).replace(tzinfo=None)
        for i in range(3):
            start = first + timedelta(hours=i)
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
                     'Make a channel collection from the next game', 'On TheSportsDB', 'Stop following', 'Delete league'):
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
        self.assertEqual(re.findall(r'data-section="(\w+)"', side), ['setsum', 'autocheck', 'guidecheck', 'providers', 'about'])
        self.assertIn('sectionCols: {"about": "side", "autocheck": "side", "games": "main", "guidecheck": "side", '
                      '"providers": "side", "setsum": "side", "stats": "top"}', html)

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
        self.assertEqual(re.findall(r'data-section="(\w+)"', side), ['setsum', 'autocheck', 'guidecheck', 'providers'])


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


class OtherTabsTests(_Case):
    """A league's Teams on the output, Guide matching and Update log (dev/changelog/1977): each a
    card with its icon tile, a list in a card is a table that is the phone card, a word is a word
    chip (design/standard.md 4.19), and the old chips, headings and pages are gone."""

    def panel(self, html, name):
        at = html.index(f'<div data-tab-panel="{name}"')
        end = html.find('<div data-tab-panel', at + 1)
        return html[at:end if end > 0 else html.index('class="sp-credit"')]

    def test_teams_on_the_output_is_one_card_whose_table_is_the_phone_card(self):
        teams = self.panel(self.page(), 'teams')
        self.assertIn('<section class="card band-list" id="sp-feed">', teams)
        self.assertIn('icon-tile it-blue', teams)
        self.assertIn('<table class="tbl pcard feed-tbl">', teams)
        self.assertEqual(re.findall(r'<th>([^<]*)</th>', teams), ['Channel', 'What it carries', 'On the output', 'Preview'])
        rows = re.findall(r'<tr>(.*?)</tr>', teams, re.S)[1:]
        self.assertEqual(len(rows), 4, 'Up next, the league channels and the two teams')
        for row in rows:
            self.assertEqual(re.findall(r'<td class="(pc-\w+)', row), ['pc-main', 'pc-menu', 'pc-chips'])
            self.assertIn('class="row-sub pc-only"', row, 'the phone card keeps what the channel carries')
        self.assertRegex(teams, r'<a class="card-foot-link" href="/iptv-output">IPTV Output')
        for old in ('tbl-cards', 'rl-tbl', 'sp-pager', 'sp-kebab'):
            self.assertNotIn(old, teams, old)
        self.assertNotIn('data-act="teams"', teams, 'a league followed whole lists every team already')

    def test_a_team_follow_offers_add_a_team_on_its_card(self):
        SportsFollow.query.delete()
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=101, rule_id=0))
        db.session.commit()
        head = self.region(self.panel(self.page(), 'teams'), 'class="card-head"', '</div>\n')
        self.assertIn('data-act="teams">', head)
        self.assertIn('Add a team</button>', head)

    def test_guide_matching_is_two_columns_of_cards_with_word_chips(self):
        db.session.add(SportsLeagueCategory(league_id=self.league.id, category_name='PFL Pass'))
        db.session.commit()
        html = self.page()
        matching = self.panel(html, 'matching')
        self.assertIn('<div class="lg-cols lg-stack" id="sp-matching"', matching)
        main, side = re.split(r'<div class="lg-col">', matching)[1:]
        self.assertEqual(re.findall(r'<section class="card[^"]*" id="(sp-\w+)"', main), ['sp-terms', 'sp-cats'])
        self.assertEqual(re.findall(r'<section class="card[^"]*" id="(sp-\w+)"', side), ['sp-skips', 'sp-lengths'])
        self.assertIn('<span class="word-chip">PFL<button type="button" data-act="remove-term" data-term="PFL"', main)
        self.assertEqual(matching.count('<form class="word-add"'), 2)
        self.assertIn('<table class="tbl pcard">', main)
        self.assertIn('<tr data-cat="PFL Pass">', main)
        self.assertIn('data-act="tie"', main[main.index('class="card-foot"'):])
        self.assertIn("These are ChannelBin's defaults for Pretend League.", side[side.index('class="card-foot"'):])
        self.assertIn('Not on any of your accounts right now', main, "a category's note is its row's")
        for old in ('sp-term"', 'chip-x', 'sp-addterm', 'sp-h3', 'tbl-cards', 'sp-skipbar', 'sp-catbar'):
            self.assertNotIn(old, matching, old)

    def test_update_log_is_a_table_that_is_the_phone_card(self):
        db.session.add(SportsFetch(target=f'round:{self.league.tsdb_id}:2099:1', kind='round', league_id=self.league.id,
                                   last_at=datetime.utcnow(), outcome='refused', reason='HTTP 503.'))
        db.session.commit()
        log = self.panel(self.page(), 'log')
        self.assertIn('<section class="card band-list" id="sp-updates">', log)
        self.assertIn('Schedule updates <span class="cnt">1</span>', log)
        self.assertIn('<table class="tbl pcard">', log)
        row = re.findall(r'<tr>(.*?)</tr>', log, re.S)[1]
        self.assertIn('<td class="pc-chips"><span class="badge b-fail">', row)
        self.assertRegex(row, r'class="row-sub pc-only">[^<]+ · HTTP 503\.</div>')
        self.assertIn('class="card-foot"', log)
        self.assertNotIn('rl-tbl', log)

    def test_update_log_with_nothing_asked_says_so(self):
        SportsFollow.query.delete()
        db.session.commit()
        log = self.panel(self.page(), 'log')
        self.assertIn('class="empty-state"', log)
        self.assertIn('Not checking TheSportsDB', log)


class _AllCase(unittest.TestCase):
    """Two followed leagues with events this week (one of them by team), one with its next event
    in three weeks, one not followed, and a rule's recording of a game."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        # Anchored at 15:00 UTC, so tomorrow's five hours of events fall on one Eastern day whatever
        # the hour of the run (dev/docs/BUGS.md 2026-12-10 @ 08:12:52 PM).
        now = datetime.utcnow().replace(hour=15, minute=0, second=0, microsecond=0)
        self.leagues = {}
        for n, (name, sport, follow) in enumerate((('Gull League', 'American Football', 0), ('Pretend Racing', 'Motorsport', 0),
                                                   ('Quiet League', 'Ice Hockey', 0), ('Unfollowed League', 'Basketball', None),
                                                   ('Team League', 'American Football', 101))):
            lg = SportsLeague(tsdb_id=9100 + n, name=name, sport=sport, current_season='2099')
            db.session.add(lg)
            db.session.flush()
            self.leagues[name] = lg
            if follow is not None:
                db.session.add(SportsFollow(league_id=lg.id, team_tsdb_id=follow, rule_id=0))
        def game(league, tsdb_id, start, home=(101, 'Bears'), away=(102, 'Gulls')):
            db.session.add(SportsEvent(tsdb_id=tsdb_id, league_id=self.leagues[league].id, name=f'Event {tsdb_id}',
                                       home_team_id=home[0], away_team_id=away[0], home_name=home[1], away_name=away[1],
                                       start_at=start, local_date=start.date(), venue='Pretend Field'))
        game('Gull League', 8001, now + timedelta(days=1, hours=1))
        game('Gull League', 8002, now + timedelta(days=2, hours=1))
        db.session.add(SportsEvent(tsdb_id=8003, league_id=self.leagues['Pretend Racing'].id, name='Pretend 500',
                                   start_at=now + timedelta(days=1, hours=2), local_date=(now + timedelta(days=1)).date()))
        # Its next game at the edge of what the schedule covers, which counts from the real clock.
        game('Quiet League', 8004, datetime.utcnow() + timedelta(days=21))
        game('Unfollowed League', 8005, now + timedelta(days=1, hours=3))
        game('Team League', 8006, now + timedelta(days=1, hours=4))
        game('Team League', 8007, now + timedelta(days=1, hours=5), home=(301, 'Owls'), away=(302, 'Hawks'))
        rule = AutoRule(name='Gull games', search_params='grain=airings', enabled=True)
        db.session.add(rule)
        db.session.flush()
        start = now + timedelta(days=1, hours=1)
        rec = seed.make_recording(status='SCHEDULED', name='Gulls at Bears', start_time=start,
                                  stop_time=start + timedelta(hours=3), rule_id=rule.id)
        db.session.flush()
        db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=8001, league_name='Gull League',
                                       event_name='Event 8001', strength='strong', airing='first', reason='x'))
        db.session.commit()

    def page(self, query=''):
        r = self.t.client.get(f'/sports{query}')
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def region(self, html, start, end):
        at = html.index(start)
        return html[at:html.index(end, at)]


class AllPageHeaderTests(_AllCase):
    def test_the_header_names_the_page_and_its_one_action(self):
        html = self.page()
        head = self.region(html, '<div class="page-head">', '<template data-about-text')
        self.assertIn('<h1>Sports <span class="badge b-sched tip-plain beta-mark"', head)
        self.assertIn('<p class="page-lede">What is on this week in every league you follow, soonest first.</p>', head)
        self.assertIn('id="sp-add">', head)
        self.assertIn('Follow a league</button>', head)
        self.assertIn('id="sp-customize" data-act="sections"', head)
        self.assertIn('data-about-open aria-label="About Sports"', head)

    def test_the_old_list_of_leagues_is_gone(self):
        html = self.page()
        for old in ('class="rl-list sp-list"', 'id="sports-body"', 'id="sp-sort-chip"', 'data-sort="name"',
                    'sp-times-default', 'Sports Schedules', 'Add league or team</button>'):
            self.assertNotIn(old, html, old)


class AllPageLayoutTests(_AllCase):
    def test_the_picker_sits_beside_the_tabs_with_every_league_chosen(self):
        html = self.page()
        wrap = html[html.index('<div class="lp-wrap">'):]
        self.assertLess(wrap.index('class="league-picker"'), wrap.index('class="lp-main"'))
        self.assertLess(wrap.index('class="lp-main"'), wrap.index('id="sp-tabs"'))
        self.assertIn('class="lp-tile on" id="lp-all" href="/sports" aria-current="page"', html)
        self.assertRegex(html, r'<span class="lp-n">Every league</span><small>4 this week</small>')

    def test_three_tabs_each_with_its_panel_and_address(self):
        html = self.page()
        self.assertEqual(re.findall(r'class="tab[^"]*" data-tab="(\w+)"', html), ['events', 'kept', 'settings'])
        self.assertEqual(re.findall(r'data-tab-panel="(\w+)"', html), ['events', 'kept', 'settings'])
        kept = self.page('?tab=kept')
        self.assertIn('class="tab active" data-tab="kept"', kept)
        self.assertIn('<div data-tab-panel="kept">', kept)
        self.assertIn('class="tab active" data-tab="events" role="tab">Events <span class="count">4</span>', html)
        settings = self.page('?tab=settings')
        self.assertIn('class="tab active" data-tab="settings"', settings)
        self.assertIn('<div data-tab-panel="events" hidden>', settings)
        self.assertRegex(settings, r'id="sp-customize"[^>]* hidden>')

    def test_the_kept_off_tab_is_one_card_with_a_table_that_is_the_phone_cards(self):
        """design/standard.md 3.3, 4.10, 4.11, 4.12: one card, its list bar with + Filter, a table in
        .table-scroll that turns into the phone cards (dev/changelog/2021)."""
        from app import channel_avoids
        empty = self.region(self.page('?tab=kept'), '<div data-tab-panel="kept"', '<div data-tab-panel="settings"')
        self.assertIn('No channel is kept off', empty)
        self.assertNotIn('id="kept-table"', empty)
        ch = seed.make_channel(seed.make_account(name='Kept account'), name='Kept channel')
        db.session.commit()
        channel_avoids.act(channel_avoids.KEEP_LAST, [ch.id], channel_avoids.REACH_ONE, channel_avoids.REASON_LANGUAGE,
                           '', channel_avoids.SOURCE_MOVE, where='a test')
        db.session.commit()
        kept = self.region(self.page('?tab=kept'), '<div data-tab-panel="kept"', '<div data-tab-panel="settings"')
        self.assertEqual(kept.count('class="card '), 1)
        self.assertLess(kept.index('class="toolbar list-bar"'), kept.index('class="table-scroll"'))
        self.assertIn('class="chip chip-add" id="kept-filter-add"', kept)
        self.assertIn('<table class="tbl pcard" id="kept-table">', kept)
        row = self.region(kept, '<tbody>', '</tbody>')
        self.assertEqual(re.findall(r'<td class="(pc-[a-z]+)', row), ['pc-main', 'pc-menu'])
        self.assertEqual(row.count('<td'), 6)
        self.assertIn('class="ch-pill acct-pill"', row)
        self.assertNotIn('No channel is kept off', kept)

    def test_the_events_tab_is_big_numbers_then_a_main_and_a_side_column(self):
        html = self.page()
        events = self.region(html, '<div data-tab-panel="events"', '<div data-tab-panel="kept"')
        self.assertEqual(re.findall(r'<div class="m-k">([^<]+)</div>', events),
                         ['Events today', 'This week', 'In your guide', 'Next up'])
        main = self.region(events, 'data-layout-col="main"', 'data-layout-col="side"')
        self.assertEqual(re.findall(r'data-section="(\w+)"', main), ['events'])
        side = events[events.index('data-layout-col="side"'):]
        self.assertEqual(re.findall(r'data-section="(\w+)"', side), ['soon', 'quiet', 'providers'])
        self.assertIn('sectionCols: {"events": "main", "providers": "side", "quiet": "side", "soon": "side", '
                      '"stats": "top"}', html)
        self.assertIn('sectionsPrefKey: "sports_page_layout"', html)

    def test_a_card_the_person_moved_is_drawn_in_its_column(self):
        db.session.add(UserPref(key=sports_view.ALL_LAYOUT_PREF_KEY, value=json.dumps(
            {'order': list(sports_view.ALL_LAYOUT), 'hidden': [], 'cols': {'quiet': 'main', 'stats': 'side'}})))
        db.session.commit()
        events = self.region(self.page(), '<div data-tab-panel="events"', '<div data-tab-panel="kept"')
        main = self.region(events, 'data-layout-col="main"', 'data-layout-col="side"')
        self.assertEqual(re.findall(r'data-section="(\w+)"', main), ['events', 'quiet'])


class AllPageEventsTests(_AllCase):
    def games(self, query=''):
        return self.region(self.page(query), 'id="sp-games"', '</section>')

    def test_every_followed_leagues_events_this_week_in_one_band_list(self):
        games = self.games()
        self.assertEqual(re.findall(r'<b class="ev-league">([^<]+)</b>', games),
                         ['Gull League', 'Pretend Racing', 'Team League', 'Gull League'])
        self.assertIn('class="logo-tile league ic sm"', games)
        self.assertRegex(games, r'<span class="band-n">3 events &middot; 0 in your guide &middot; 3 leagues</span>')
        for old in ('<table', 'sp-pager', 'Unfollowed', 'Owls'):
            self.assertNotIn(old, games, old)

    def test_each_row_says_its_own_leagues_word(self):
        games = self.games()
        race = games[games.index('Pretend 500'):]
        race = race[:race.index('class="band-row ev-row') if 'class="band-row ev-row' in race else len(race)]
        self.assertIn('this race', race)
        self.assertNotIn('this game', race)

    def test_the_filter_chips_are_links_with_counts(self):
        games = self.games()
        self.assertRegex(games, r'class="chip active" href="/sports" data-games-link>All<span class="chip-n">4</span>')
        self.assertIn('href="/sports?games=in" data-games-link>In your guide<span class="chip-n">0</span>', games)
        self.assertIn('Nothing matches this filter', self.games('?games=in'))

    def test_recording_soon_and_between_seasons(self):
        html = self.page()
        soon = self.region(html, 'id="sp-soon"', '</section>')
        self.assertIn('>Gulls at Bears</a>', soon)
        self.assertIn('by the Gull games rule', soon)
        self.assertIn('href="/recordings"', soon)
        quiet = self.region(html, 'id="sp-quiet"', '</section>')
        self.assertIn('>Quiet League</a>', quiet)
        # Three weeks out crosses into the next year from Dec 11 on, and a date in another year
        # names its year (BUGS.md 2026-12-11).
        self.assertRegex(quiet, r'<div class="row-sub">Next game (\w{3} \w{3} \d+|\w{3} \d+, \d{4})</div>')
        self.assertNotIn('Unfollowed League', quiet)

    def test_a_quiet_league_with_nothing_listed_says_so_in_full(self):
        SportsEvent.query.filter_by(tsdb_id=8004).delete()
        db.session.commit()
        quiet = self.region(self.page(), 'id="sp-quiet"', '</section>')
        self.assertRegex(quiet, r'<div class="row-sub">Nothing listed in the \d+ days this schedule covers</div>')

    def test_a_schedule_not_read_whole_is_never_counted_as_nothing_on(self):
        """CLAUDE.md, principle 1: with a league's update refused and no events listed, the big
        numbers are a dash with the reason, not a nought, and the list says it is not known."""
        SportsEvent.query.delete()
        db.session.add(SportsFetch(target='round:9100:2099:1', kind='round', league_id=self.leagues['Gull League'].id,
                                   last_at=datetime.utcnow(), outcome='refused', reason='HTTP 503.'))
        db.session.commit()
        html = self.page()
        stats = self.region(html, 'id="sp-stats"', '<section')
        self.assertEqual(re.findall(r'<div class="m-v">([^<]+)</div>', stats), ['-', '-', '-'])
        self.assertIn('An update did not finish, so not known', stats)
        self.assertIn('No events to show yet', self.region(html, 'id="sp-games"', '</section>'))

    def test_recording_soon_leaves_out_a_recording_whose_time_has_passed(self):
        r = db.session.get(Recording, RecordingSports.query.one().recording_id)
        r.start_time, r.stop_time = datetime.utcnow() - timedelta(hours=5), datetime.utcnow() - timedelta(hours=2)
        db.session.commit()
        self.assertIn('Nothing is set to record yet', self.region(self.page(), 'id="sp-soon"', '</section>'))

    def test_a_leagues_settings_link_to_the_defaults_opens_the_settings_tab(self):
        r = self.t.client.get(f"/sports/{self.leagues['Gull League'].id}?tab=settings")
        self.assertIn('href="/sports?tab=settings">Sports</a>', r.get_data(as_text=True))

    def test_up_to_date_is_said_in_the_events_card_not_as_a_banner(self):
        html = self.page()
        self.assertNotIn('notice-banner', self.region(html, 'id="sp-notices"', '<div class="lp-wrap">'))

    def test_nothing_followed_says_so_and_offers_to_follow(self):
        SportsFollow.query.delete()
        db.session.commit()
        games = self.games()
        self.assertIn('No leagues followed', games)
        self.assertIn('data-act="add-league"', games)


class AllPageSettingsTests(_AllCase):
    def test_defaults_for_every_league_basic_first_with_the_credit(self):
        html = self.page('?tab=settings')
        card = self.region(html, 'id="sp-settings"', '</section>')
        self.assertIn('data-view="basic"', card)
        self.assertIn('Defaults for every league</h2>', card)
        self.assertIn('id="sp-tierbar"', card)
        row = card[card.rindex('<div class="frow', 0, card.index('<span class="fl-name">IPTV output quality</span>')):]
        self.assertTrue(row.startswith('<div class="frow" data-tier="advanced">'))
        self.assertIn('<a class="card-foot-link" href="https://www.thesportsdb.com/" target="_blank"', card)

    def test_advanced_once_opened_is_kept_for_this_page(self):
        db.session.add(UserPref(key=sports_view.ALL_SETTINGS_VIEW_PREF, value=json.dumps('advanced')))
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


class SportsRowTextTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-10 @ 03:04:40 PM (dev/changelog/1976): beside the where-it's-on
    column an event's name was cut off mid-word with no ellipsis at every desktop width, a
    Settings list's rows sat flush against both edges of their card, and on a phone the league's
    mark touched the event's name. jsdom computes no layout, so these read the stylesheet."""

    _enclosing = GamesCardContainerTests._enclosing

    def _css(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'static', 'css', 'style.css')) as f:
            return f.read()

    def _rule(self, css, selector, *media):
        for m in re.finditer(r'(?m)^\s*' + re.escape(selector) + r'\s*\{([^}]*)\}', css):
            if self._enclosing(css, m.end(1)) == [selector, *media]:
                return ' '.join(m.group(1).split())
        self.fail(f'no {selector} rule in {media or "the top level"}')

    def test_an_events_name_wraps_rather_than_being_cut(self):
        self.assertIn('white-space: normal', self._rule(self._css(), '.ev-row .row-name'))

    def test_on_a_phone_an_events_name_keeps_its_mark_beside_it(self):
        self.assertIn('display: flex', self._rule(self._css(), '.band-row.ev-row .row-name', '@media (max-width: 960px)'))

    def test_a_settings_lists_rows_keep_their_side_padding(self):
        css = self._css()
        self.assertIn('padding-left: 18px', self._rule(css, '.setlist .card-settings .frow'))
        self.assertIn('padding-left: 14px', self._rule(css, '.setlist .card-settings .frow', '@media (max-width: 960px)'))

    def test_a_small_cards_line_wraps(self):
        self.assertIn('white-space: normal', self._rule(self._css(), '.side-row .row-sub'))

    def test_guide_matchings_settings_row_fits_the_side_column(self):
        """dev/docs/BUGS.md 2026-12-10 @ 04:02:53 PM (dev/changelog/1977): a settings row is its words
        beside a 340px control, 9px wider than the 360px side column, so Shortest listing scrolled the
        page sideways at 1440. Its control goes under its words there."""
        css = self._css()
        self.assertIn('display: block', self._rule(css, '#sp-lengths .frow'))
        self.assertIn('justify-content: flex-start', self._rule(css, '#sp-lengths .fr-ctl'))


if __name__ == '__main__':
    unittest.main()
