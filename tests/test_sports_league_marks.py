"""A league's mark and the league picker on the Sports pages (design/standard.md 4.23, 4.24,
dev/changelog/1971).

Covers the badges the image worker wants (every stored league's, whatever the IPTV output is
doing, after any badge a player can see), the route that serves one to the person's own browser
(a downloaded league badge only, never a recording's poster, a 404 for a file that has gone), the
mark on a league page (the badge once downloaded, the sport's icon until then), and the picker:
a tile a league, the one on screen marked, one not followed dimmed, one that could not update
with a dot, in the order the person last chose. Made-up leagues; a throwaway temp SQLite database.

  python3 -m unittest tests.test_sports_league_marks
"""
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402

from app import db, sports_images, sports_view  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (SPORTS_FETCH_OK, SPORTS_FETCH_REFUSED, SPORTS_KIND_ROUND,  # noqa: E402
                          RecordingSports, SportsEvent, SportsFetch, SportsFollow, SportsImage,
                          SportsLeague, UserPref)
from app.storage_dirs import SPORTS_IMAGES, image_dir  # noqa: E402

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
BADGE = 'https://r2.thesportsdb.com/images/media/league/badge/pretend.png'


def picker(html):
    part = html[html.index('id="sp-picker"'):]
    return part[:part.index('</nav>')]


def tiles(html):
    """(name, classes) of each league tile, in the order drawn."""
    return [(m.group(2), m.group(1)) for m in re.finditer(
        r'<a class="lp-tile tip-plain([^"]*)" href="/sports/\d+".*?<span class="lp-n">([^<]+)</span>', picker(html), re.S)]


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'},
                               'integrations': {'output_feed': {'enabled': False}}})
        self.client = self.t.client
        now = datetime.utcnow()
        self.leagues = {}
        for tsdb, name, sport, badge, followed, games in (
                (9001, 'Pretend League', 'American Football', BADGE, True, 3),
                (9002, 'Aardvark Series', 'Motorsport', None, True, 1),
                (9003, 'Zebra Cup', 'Curling', None, False, 0)):
            lg = SportsLeague(tsdb_id=tsdb, name=name, sport=sport, current_season='2099',
                              match_terms=json.dumps([name]), badge_url=badge)
            db.session.add(lg)
            db.session.flush()
            if followed:
                db.session.add(SportsFollow(league_id=lg.id, team_tsdb_id=0, rule_id=0))
                db.session.add(SportsFetch(league_id=lg.id, kind=SPORTS_KIND_ROUND, target=f'round:{tsdb}:2099:1',
                                           outcome=SPORTS_FETCH_OK, last_at=now - timedelta(hours=1)))
            for i in range(games):
                start = now + timedelta(days=1 + i * 2 if name == 'Pretend League' else 9)
                db.session.add(SportsEvent(tsdb_id=tsdb * 10 + i, league_id=lg.id, name=f'{name} {i}',
                                           start_at=start, local_date=start.date()))
            self.leagues[name] = lg
        db.session.commit()

    def page(self, name='Pretend League'):
        r = self.client.get(f'/sports/{self.leagues[name].id}')
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def download(self, url, write=True):
        """Record `url` as downloaded, as the image worker does, with its file in the folder."""
        name = sports_images.stored_name(url, 'png')
        db.session.add(SportsImage(url=url, file_name=name, fetched_at=datetime.utcnow(), tries=1))
        db.session.commit()
        if write:
            folder = image_dir(load_config(), SPORTS_IMAGES)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, name), 'wb') as fh:
                fh.write(PNG)
        return name


class DownloadTests(_Case):
    def test_every_league_badge_is_wanted_with_the_output_off(self):
        self.assertEqual(sports_images.league_marks(), [BADGE])
        self.assertEqual(sports_images._badge_urls(load_config(), datetime.utcnow()), [BADGE])
        self.assertEqual(sports_images.next_due(load_config(), datetime.utcnow()), BADGE)

    def test_a_downloaded_badge_is_not_wanted_again(self):
        self.download(BADGE)
        self.assertIsNone(sports_images.next_due(load_config(), datetime.utcnow()))


class RouteTests(_Case):
    def test_it_serves_the_downloaded_badge_to_the_browser(self):
        resp = self.client.get(f'/sports/badges/{self.download(BADGE)}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), PNG)
        self.assertEqual(resp.headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn('max-age=604800', resp.headers['Cache-Control'])

    def test_a_badge_whose_file_has_gone_is_a_404(self):
        self.assertEqual(self.client.get(f'/sports/badges/{self.download(BADGE, write=False)}').status_code, 404)

    def test_a_recordings_poster_or_a_name_it_could_not_have_chosen_is_never_served(self):
        poster = 'https://r2.thesportsdb.com/images/media/event/poster/game.jpg'
        db.session.add(RecordingSports(recording_id=1, tsdb_event_id=1, league_name='x', event_name='x',
                                       strength='strong', airing='first', reason='x', poster_url=poster,
                                       linked_at=datetime.utcnow(), updated_at=datetime.utcnow()))
        db.session.commit()
        self.assertEqual(self.client.get(f'/sports/badges/{self.download(poster)}').status_code, 404)
        # A name the worker could have chosen, but no badge's: never served.
        self.assertEqual(self.client.get(f'/sports/badges/{"a" * 20}.png').status_code, 404)


class MarkTests(_Case):
    def test_until_its_badge_is_downloaded_a_league_shows_its_sports_icon(self):
        head = self.page()[:self.page().index('</h1>')]
        self.assertRegex(head, r'<span class="logo-tile league ic xl" aria-hidden="true"><svg[^>]*data-icon="sport-american-football"')

    def test_once_downloaded_the_badge_is_drawn_from_this_install_over_the_icon(self):
        name = self.download(BADGE)
        html = self.page()
        head = html[:html.index('</h1>')]
        self.assertIn(f'<span class="logo-tile league xl" aria-hidden="true"><img src="/sports/badges/{name}"', head)
        self.assertIn('data-icon="sport-american-football"', head, 'the icon stays under it for a badge that fails to load')
        self.assertNotIn('thesportsdb.com/images', html, "the person's browser never fetches TheSportsDB")

    def test_a_sport_with_no_icon_of_its_own_gets_the_other_sports_one(self):
        self.assertIn('data-icon="sport-other"', picker(self.page()))


class PickerTests(_Case):
    def test_every_league_has_a_tile_soonest_first_and_the_one_on_screen_is_marked(self):
        got = tiles(self.page('Aardvark Series'))
        self.assertEqual([n for n, _ in got], ['Pretend League', 'Aardvark Series', 'Zebra Cup'])
        self.assertIn(' on', dict(got)['Aardvark Series'])
        self.assertNotIn(' on', dict(got)['Pretend League'])

    def test_an_event_with_no_time_counts_by_its_day(self):
        far = (datetime.utcnow() + timedelta(days=20)).date()
        db.session.add(SportsEvent(tsdb_id=99, league_id=self.leagues['Aardvark Series'].id, name='A race',
                                   start_at=None, local_date=far))
        db.session.commit()
        self.assertRegex(picker(self.page()), r'<span class="lp-n">Aardvark Series</span><small>Next \w')

    def test_a_league_not_followed_is_dimmed_and_says_so(self):
        html = self.page()
        self.assertIn(' off', dict(tiles(html))['Zebra Cup'])
        self.assertIn('<span class="lp-n">Zebra Cup</span><small>Not followed</small>', html)

    def test_what_each_league_has_this_week(self):
        html = picker(self.page())
        self.assertIn('<span class="lp-n">Pretend League</span><small>3 this week</small>', html)
        self.assertRegex(html, r'<span class="lp-n">Aardvark Series</span><small>Next \w')
        self.assertIn('<span class="lp-n">Every league</span><small>3 this week</small>', html)

    def test_a_league_that_could_not_update_has_a_red_dot_and_says_why(self):
        lg = self.leagues['Aardvark Series']
        SportsFetch.query.filter_by(league_id=lg.id).update({'outcome': SPORTS_FETCH_REFUSED})
        db.session.commit()
        html = picker(self.page())
        tile = html[html.index('Aardvark Series'):]
        tile = tile[:tile.index('</a>')]
        self.assertIn('<span class="lp-dot bad" aria-label="Couldn&#39;t update"></span>', tile)
        self.assertRegex(html, r'data-tip="Aardvark Series\nThe last update failed')

    def test_the_order_the_person_chose_is_the_order_drawn(self):
        db.session.add(UserPref(key=sports_view.PICKER_SORT_PREF, value=json.dumps({'k': 'name', 'dir': -1})))
        db.session.commit()
        html = self.page()
        self.assertEqual([n for n, _ in tiles(html)], ['Zebra Cup', 'Pretend League', 'Aardvark Series'])
        self.assertIn('data-sort-k="name" data-sort-dir="-1"', html)
        self.assertIn('League, Z to A', picker(html))

    def test_a_stored_order_it_does_not_know_is_soonest_first(self):
        db.session.add(UserPref(key=sports_view.PICKER_SORT_PREF, value='{"k": "nope", "dir": 3}'))
        db.session.commit()
        self.assertIn('data-sort-k="next" data-sort-dir="1"', self.page())


if __name__ == '__main__':
    unittest.main()
