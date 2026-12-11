"""A league page's long lists: its games and On your IPTV output (dev/changelog/1971, 1977).

The games list shows whole days until it holds sports_view.PAGE_SIZE, so no day is split and
today's games are all there, then a row that shows the rest (design/standard.md 4.8: never
numbered pages). The IPTV output card is searched by team first and then shows its first
PAGE_SIZE team channels the same way, with the league's own rows leading it. Every link keeps the
other card's place and search.
Throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sports_league_paging
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_recording  # noqa: E402

from app import db, sports_data, sports_view  # noqa: E402
from app.database import (  # noqa: E402
    RecordingSports, SportsEvent, SportsFollow, SportsLeague, SportsTeam,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'sports_league_paging.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
ZONE = ZoneInfo('America/New_York')
#: Games on the next four days, by day: 30 + (3 + 24) + 10, so whole-day pages hold 30, 27 and 10.
PER_DAY = (30, 3, 24, 10)
#: 60 teams: 25 shown, 35 more. Two have "oh" in them in different cases.
TEAM_NAMES = {1000: 'Ohio State Buckeyes', 1001: 'Miami (OH) RedHawks',
              **{1000 + k: f'Team {k:02d}' for k in range(2, 60)}}


#: Where each card a test reads starts and what follows it on the page.
CARDS = {'games': ('id="sp-games"', '</section>'), 'feed': ('id="sp-feed"', '</section>')}


def section(html, name):
    start_at, end_at = CARDS[name]
    start = html.index(start_at)
    return html[start:html.index(end_at, start)]


def rows(part):
    return re.findall(r'<tr>(.*?)</tr>', part, re.S)[1:]


def game_rows(part):
    return re.findall(r'class="band-row ev-row', part)


def days(part):
    return re.findall(r'<span class="band-name">([^<]+)</span>', part)


def rest_link(part, what='games'):
    m = re.search(rf'<a class="fold-row more" href="([^"]+)"[^>]*>Show the remaining (\d+) {what}</a>', part)
    return (m.group(1).replace('&amp;', '&'), int(m.group(2))) if m else None


def games(part):
    """The TheSportsDB event id of each game row, from its View on TheSportsDB link."""
    return [int(x) for x in re.findall(r'thesportsdb\.com/event/(\d+)"', part)]


def names(part):
    return re.findall(r'<td class="pc-main"><div class="row-name">([^<]+)<', part)


class DayPagesTests(unittest.TestCase):
    def test_a_page_runs_on_to_the_end_of_its_day(self):
        items = ['a'] * 30 + ['b'] * 3 + ['c'] * 24 + ['d'] * 10
        pages = sports_view.day_pages(items, lambda x: x, size=25)
        self.assertEqual([len(p) for p in pages], [30, 27, 10])

    def test_no_day_is_on_two_pages_and_every_item_is_on_one(self):
        items = [d for d, n in zip('abcdefg', (5, 40, 1, 1, 26, 7, 30)) for _ in range(n)]
        pages = sports_view.day_pages(items, lambda x: x, size=25)
        self.assertEqual(sum(pages, []), items)
        for before, after in zip(pages, pages[1:]):
            self.assertNotEqual(before[-1], after[0])
        self.assertTrue(all(len(p) >= 25 for p in pages[:-1]))

    def test_nothing_is_one_empty_page(self):
        self.assertEqual(sports_view.day_pages([], lambda x: x), [[]])


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        self.client = self.t.client
        self.league = SportsLeague(tsdb_id=9001, name='Pretend League', sport='Pretend Ball',
                                   current_season='2099', match_terms=json.dumps(['Pretend League']))
        db.session.add(self.league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        for tsdb_id, name in TEAM_NAMES.items():
            db.session.add(SportsTeam(tsdb_id=tsdb_id, full_name=name, names=json.dumps([name])))
        tomorrow = datetime.now(ZONE).date() + timedelta(days=1)
        self.events = []
        n = 0
        for d, count in enumerate(PER_DAY):
            for i in range(count):
                local = datetime.combine(tomorrow + timedelta(days=d), time(12, 0), tzinfo=ZONE) + timedelta(minutes=i)
                start = local.astimezone(ZoneInfo('UTC')).replace(tzinfo=None)
                home, away = 1000 + (2 * n) % 60, 1001 + (2 * n) % 60
                e = SportsEvent(tsdb_id=7000 + n, league_id=self.league.id, name=f'Game {n:03d}', season='2099',
                                home_team_id=home, away_team_id=away, home_name=TEAM_NAMES[home],
                                away_name=TEAM_NAMES[away], start_at=start, local_date=local.date())
                db.session.add(e)
                self.events.append(e)
                n += 1
        db.session.commit()

    def page(self, query=''):
        r = self.client.get(f'/sports/{self.league.id}{query}')
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)


class UpcomingGamesTests(_Case):
    def test_the_list_opens_on_the_first_day_whole_and_offers_the_rest(self):
        html = self.page()
        up = section(html, 'games')
        self.assertEqual(len(game_rows(up)), 30)
        self.assertEqual(days(up), ['Tomorrow'])
        self.assertIn(f'<span class="cnt">{sum(PER_DAY)}</span>', up)
        self.assertEqual(rest_link(up), (f'/sports/{self.league.id}?every=1', sum(PER_DAY) - 30))
        self.assertNotIn('sp-pager', up)

    def test_the_rest_shows_every_game_once_a_band_a_day(self):
        up = section(self.page('?every=1'), 'games')
        self.assertEqual(sorted(games(up)), sorted(e.tsdb_id for e in self.events))
        self.assertEqual(len(days(up)), len(PER_DAY))
        self.assertEqual(len(set(days(up))), len(PER_DAY), 'a day is one band')
        self.assertIsNone(rest_link(up))

    def test_the_old_page_number_is_ignored(self):
        self.assertEqual(len(game_rows(section(self.page('?page=99'), 'games'))), 30)

    def test_a_filter_with_nothing_in_it_says_so_and_keeps_its_chips(self):
        up = section(self.page('?games=in'), 'games')
        self.assertEqual(game_rows(up), [])
        self.assertIn('Nothing matches this filter', up)
        self.assertRegex(up, r'class="chip active" href="[^"]*games=in"[^>]*>In your guide<span class="chip-n">0</span>')
        self.assertRegex(up, rf'>Not in your guide<span class="chip-n">{sum(PER_DAY)}</span>')

    def test_a_game_past_the_first_days_keeps_its_recording_and_the_rest_keep_record(self):
        later = self.events[40]
        rec = make_recording(status='SCHEDULED', name='Game 040', start_time=later.start_at,
                             stop_time=later.start_at + timedelta(hours=3))
        db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=later.tsdb_id, league_name=self.league.name,
                                       event_name=later.name, strength='strong', airing='first', reason='x',
                                       linked_at=datetime.utcnow(), updated_at=datetime.utcnow()))
        db.session.commit()
        up = section(self.page('?every=1'), 'games')
        self.assertIn(later.tsdb_id, games(up))
        self.assertIn(f'data-act="edit-rec" data-rec="{rec.id}"', up)
        self.assertEqual(up.count('Manage recording'), 1)
        self.assertEqual(up.count('data-act="record"'), sum(PER_DAY) - 1)


class FeedRestTests(_Case):
    def test_the_league_rows_lead_25_teams_and_a_row_shows_the_rest(self):
        # The league's Up next row and its league row lead the list (dev/changelog/1614).
        feed = section(self.page(), 'feed')
        self.assertEqual(len(rows(feed)), 27)
        self.assertIn('data-act="up-next"', rows(feed)[0])
        self.assertIn('data-team="0"', rows(feed)[1])
        self.assertEqual(rest_link(feed, 'channels'), (f'/sports/{self.league.id}?feed_every=1&tab=teams', 35))
        self.assertNotIn('sp-pager', feed)
        feed = section(self.page('?feed_every=1'), 'feed')
        self.assertEqual(len(rows(feed)), 62)
        self.assertIsNone(rest_link(feed, 'channels'))

    def test_the_old_page_number_is_ignored(self):
        self.assertEqual(len(rows(section(self.page('?feed_page=3'), 'feed'))), 27)

    def test_the_search_comes_first_and_ignores_case(self):
        feed = section(self.page('?feed_q=oH'), 'feed')
        self.assertEqual(names(feed), ['Miami (OH) RedHawks', 'Ohio State Buckeyes'])
        self.assertNotIn('data-team="0"', feed)
        self.assertIsNone(rest_link(feed, 'channels'))
        self.assertIn('id="sp-feed-q" value="oH"', feed)

    def test_the_league_row_stays_when_the_search_names_the_league(self):
        feed = section(self.page('?feed_q=pretend'), 'feed')
        self.assertEqual(len(rows(feed)), 2, 'the league row and its Up next row both carry its name')
        self.assertIn('data-team="0"', feed)
        self.assertIn('data-act="up-next"', feed)

    def test_a_search_nothing_matches_says_so(self):
        feed = section(self.page('?feed_q=zzz'), 'feed')
        self.assertIn('No team by that name', feed)
        self.assertIn('id="sp-feed-q"', feed)

    def test_each_card_keeps_the_others_place_and_search(self):
        html = self.page('?feed_every=1&feed_q=team')
        self.assertEqual(rest_link(section(html, 'games'))[0],
                         f'/sports/{self.league.id}?every=1&feed_every=1&feed_q=team')
        # A feed link opens on its own tab, wherever the page was (dev/changelog/1971).
        self.assertEqual(rest_link(section(self.page('?every=1&feed_q=team'), 'feed'), 'channels')[0],
                         f'/sports/{self.league.id}?every=1&feed_every=1&feed_q=team&tab=teams')

    def test_a_games_link_never_carries_the_tab_the_page_opened_on(self):
        html = self.page('?tab=settings&feed_every=1')
        self.assertEqual(rest_link(section(html, 'games'))[0], f'/sports/{self.league.id}?every=1&feed_every=1')
        self.assertNotIn('tab=settings', section(html, 'games'))


class ShortListTests(_Case):
    def test_a_league_that_fits_shows_no_rest_and_no_search(self):
        SportsEvent.query.filter(SportsEvent.id.notin_([e.id for e in self.events[:4]])).delete(synchronize_session=False)
        db.session.commit()
        html = self.page()
        self.assertIsNone(rest_link(section(html, 'feed'), 'channels'))
        self.assertNotIn('id="sp-feed-q"', html)

    def test_the_scope_chips_go_to_the_first_days_and_keep_the_feed_card(self):
        sports_data.set_following(self.league.id, [1000 + k for k in range(2, 40)])
        html = self.page('?scope=all&every=1&feed_every=1&feed_q=team')
        self.assertIn(f'href="/sports/{self.league.id}?feed_every=1&amp;feed_q=team" data-games-link>Your teams', html)
        self.assertIn(f'href="/sports/{self.league.id}?scope=all&amp;feed_every=1&amp;feed_q=team" data-games-link>All', html)


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class PagerScriptTests(unittest.TestCase):
    """static/js/sports.js over the rendered page: either Show the remaining row or the search puts
    the address in the bar and swaps only that card, so the timed refresh, which reads the address,
    keeps it."""

    @classmethod
    def setUpClass(cls):
        case = _Case('run')
        case.setUp()
        try:
            # Two more leagues, not followed, so the picker has an order to change.
            for tsdb, name in ((9002, 'Aardvark Cup'), (9003, 'Zebra Cup')):
                db.session.add(SportsLeague(tsdb_id=tsdb, name=name, sport='Pretend Ball', match_terms='[]'))
            db.session.commit()
            league_id = case.league.id
            start = f'/sports/{league_id}'
            html = case.page()
        finally:
            case.doCleanups()
        cls.base = f'/sports/{league_id}'
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (('league.html', html), ('url.txt', start)):
                with open(os.path.join(tmp, name), 'w', encoding='utf-8') as fh:
                    fh.write(body)
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True, text=True,
                                  cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        cls.obs = json.loads(proc.stdout)

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_each_link_swaps_only_its_card_from_the_new_address(self):
        self.assertTrue(self.obs['games_next_prevented'])
        self.assertEqual(self.obs['games_next']['url'], f'{self.base}?every=1')
        # The big numbers, the automatic checks' card and Matches by provider read the list shown too.
        self.assertEqual(self.obs['games_next']['swaps'],
                         [{'selectors': ['#sp-stats', '#sp-games', '#sp-autosum', '#sp-providers'],
                           'url': f'{self.base}?every=1'}])
        self.assertTrue(self.obs['feed_rest_prevented'])
        # The tab the link asks for stays out of the bar: the page is on whichever tab it is on.
        self.assertEqual(self.obs['feed_rest']['url'], f'{self.base}?every=1&feed_every=1')
        self.assertEqual(self.obs['feed_rest']['swaps'],
                         [{'selectors': ['#sp-feed-list'], 'url': f'{self.base}?every=1&feed_every=1'}])

    def test_a_new_tab_click_is_left_to_the_browser(self):
        self.assertFalse(self.obs['ctrl_click_prevented'])
        self.assertEqual(self.obs['ctrl_click_swaps'], 0)

    def test_typing_searches_once_after_a_pause_from_the_first_rows(self):
        self.assertEqual(self.obs['typing_before_pause'], 0)
        f = self.obs['filtered']
        self.assertEqual(f['url'], f'{self.base}?every=1&feed_q=ohi')
        self.assertEqual(f['swaps'], [{'selectors': ['#sp-feed-list'], 'url': f'{self.base}?every=1&feed_q=ohi'}])
        self.assertTrue(f['has_text'])
        self.assertTrue(f['default_matches'], 'the field must stop holding the timed refresh off once it is applied')

    def test_the_picker_sort_reorders_and_keeps_the_order(self):
        # dev/changelog/1971: the order is the person's, kept for every Sports view.
        got = self.obs['sorted']
        self.assertEqual(got['before'], ['Pretend League', 'Aardvark Cup', 'Zebra Cup'], 'soonest first, then by name')
        self.assertEqual(got['after'], ['Aardvark Cup', 'Pretend League', 'Zebra Cup'])
        self.assertEqual(got['posts'], [{'url': '/api/user-prefs/sports_league_sort', 'body': {'value': {'k': 'name', 'dir': 1}}}])
        self.assertEqual(got['button'], 'League, A to Z')

    def test_a_card_linking_to_an_advanced_block_opens_advanced_for_this_visit(self):
        got = self.obs['focus']
        self.assertEqual(got['panel'], 'settings')
        self.assertEqual(got['view'], 'advanced')
        self.assertTrue(got['lit'])
        self.assertFalse(got['saved'], 'opening it from a link is not kept for next time')

    def test_clear_empties_the_field_and_drops_the_search(self):
        c = self.obs['cleared']
        self.assertEqual(c['url'], f'{self.base}?every=1')
        self.assertEqual([s['selectors'] for s in c['swaps']], [['#sp-feed-list']])
        self.assertEqual(c['value'], '')
        self.assertFalse(c['has_text'])


if __name__ == '__main__':
    unittest.main()
