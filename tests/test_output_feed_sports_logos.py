"""A sports channel's icon on the IPTV output: its team's or league's badge from TheSportsDB in
place of ChannelBin's own (output_feed.logo_url, routes/output_feed.py::sports_logo,
dev/changelog/1857).

Covers what each kind of row lists with the switch on and off (a team channel its team's badge, a
league's numbered channel the league's, Up next and picture-in-picture ChannelBin's, a badge not
downloaded yet ChannelBin's), the route that serves a badge (by its stored name, ChannelBin's icon
when the file has gone, never a recording's poster), the route on the public port, the league's
badge stored from its lookupleague answer, the badges the image worker wants and keeps, and the
schema step that adds the column. Made-up leagues and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_output_feed_sports_logos
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.test import Client  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import ensure_login  # noqa: E402
from tests.support.seed import make_account, make_channel, make_guide_match  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, sports_data, sports_feed, sports_images, sports_up_next  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (SPORTS_KIND_LEAGUE, RecordingSports, SportsEvent, SportsFetch,  # noqa: E402
                          SportsFollow, SportsImage, SportsLeague, SportsTeam)
from app.migrations import _m164_sports_league_badge  # noqa: E402
from app.public_listener import PublicOnly  # noqa: E402
from app.storage_dirs import SPORTS_IMAGES, image_dir  # noqa: E402

USER, PASS = 'tv', 'tv-secret'
BEARS, GULLS = 101, 102
HORIZON = timedelta(days=3)
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
BEARS_BADGE = 'https://r2.thesportsdb.com/images/media/team/badge/bears.png'
LEAGUE_BADGE = 'https://r2.thesportsdb.com/images/media/league/badge/pretend.png'


def _cfg(**feed_over):
    block = {'enabled': True, 'reserve_seconds': 0, 'mode': 'redirect'}
    block.update(feed_over)
    return {'integrations': {'output_feed': block},
            'display': {'timezone': 'America/New_York', 'time_format': '12h'}}


class _Case(unittest.TestCase):
    """A league followed whole with two teams, the Bears' own channel on and the league's numbered
    channels on with one game coming, and an Up next channel for everything."""

    FEED = {}

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(_cfg(**self.FEED))
        ensure_login(USER, PASS)
        now = datetime.utcnow().replace(second=0, microsecond=0)
        self.league = SportsLeague(tsdb_id=9001, name='Pretend League', sport='Pretend Ball',
                                   current_season='2099', match_terms=json.dumps(['PFL']),
                                   badge_url=LEAGUE_BADGE)
        db.session.add(self.league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        db.session.add(SportsTeam(tsdb_id=BEARS, full_name='Ironvale Bears', names='["Ironvale Bears"]',
                                  badge_url=BEARS_BADGE))
        db.session.add(SportsTeam(tsdb_id=GULLS, full_name='Harborview Gulls', names='["Harborview Gulls"]',
                                  badge_url='https://r2.thesportsdb.com/images/media/team/badge/gulls.png'))
        game = SportsEvent(tsdb_id=7001, league_id=self.league.id, name='Harborview Gulls vs Ironvale Bears',
                           home_team_id=BEARS, away_team_id=GULLS, home_name='Ironvale Bears',
                           away_name='Harborview Gulls', start_at=now + timedelta(hours=6),
                           local_date=(now + timedelta(hours=6)).date())
        db.session.add(game)
        db.session.flush()
        make_guide_match(game, make_channel(make_account('Acct'), name='Local 1'), None, 3.0)
        db.session.commit()
        self.assertTrue(sports_feed.set_team_channel(self.league.id, BEARS, True))
        self.assertTrue(sports_feed.set_league_channels(self.league.id, True, HORIZON))
        sports_up_next.set_up_next(sports_up_next.EVERYTHING, True)
        db.session.commit()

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

    def icons(self):
        """{name: stream_icon} from get_live_streams, as an IPTV player reads it."""
        feed.forget_answers()
        resp = self.client.get(f'/player_api.php?username={USER}&password={PASS}&action=get_live_streams')
        return {s['name']: s['stream_icon'] for s in resp.get_json()}

    def m3u(self):
        feed.forget_answers()
        return self.client.get(f'/get.php?username={USER}&password={PASS}').get_data(as_text=True)


class IconTests(_Case):
    def test_a_team_channel_shows_its_teams_badge_and_a_numbered_channel_the_leagues(self):
        bears, league = self.download(BEARS_BADGE), self.download(LEAGUE_BADGE)
        icons = self.icons()
        self.assertTrue(icons['Ironvale Bears'].endswith(f'/logo/{USER}/{PASS}/sports/{bears}'),
                        icons['Ironvale Bears'])
        self.assertTrue(icons['Pretend League 1'].endswith(f'/logo/{USER}/{PASS}/sports/{league}'),
                        icons['Pretend League 1'])
        self.assertIn(f'/logo/{USER}/{PASS}/sports/{bears}"', self.m3u())

    def test_up_next_keeps_channelbins_icon(self):
        self.download(BEARS_BADGE)
        self.download(LEAGUE_BADGE)
        up_next = [icon for name, icon in self.icons().items() if name.startswith('Up next')]
        self.assertTrue(up_next)
        for icon in up_next:
            self.assertTrue(icon.endswith(feed.OWN_LOGO_PATH), icon)

    def test_a_badge_not_downloaded_yet_is_channelbins_icon(self):
        icons = self.icons()
        self.assertTrue(icons['Ironvale Bears'].endswith(feed.OWN_LOGO_PATH))
        self.assertTrue(icons['Pretend League 1'].endswith(feed.OWN_LOGO_PATH))

    def test_a_badge_tried_and_not_downloaded_is_channelbins_icon(self):
        db.session.add(SportsImage(url=BEARS_BADGE, file_name=None, tries=1, reason='HTTP 404'))
        db.session.commit()
        self.assertTrue(self.icons()['Ironvale Bears'].endswith(feed.OWN_LOGO_PATH))

    def test_a_league_with_no_badge_is_channelbins_icon(self):
        self.download(LEAGUE_BADGE)
        self.league.badge_url = None
        db.session.commit()
        self.assertTrue(self.icons()['Pretend League 1'].endswith(feed.OWN_LOGO_PATH))


class SwitchedOffTests(_Case):
    FEED = {'sports_logos': False}

    def test_every_sports_channel_shows_channelbins_icon(self):
        self.download(BEARS_BADGE)
        self.download(LEAGUE_BADGE)
        icons = self.icons()
        for name in ('Ironvale Bears', 'Pretend League 1'):
            self.assertTrue(icons[name].endswith(feed.OWN_LOGO_PATH), name)
        self.assertNotIn('/sports/', self.m3u())

    def test_the_league_badge_is_still_wanted_as_its_mark_on_the_sports_pages(self):
        # Not for an icon: every stored league's badge is its mark on the Sports pages, so it is
        # downloaded whatever the switch says (dev/changelog/1971). The Bears' badge is wanted
        # for the waiting screen, whose coming game has them in it.
        urls = sports_images._badge_urls(load_config(), datetime.utcnow())
        self.assertIn(LEAGUE_BADGE, urls)
        self.assertEqual(urls[-1], LEAGUE_BADGE, 'a mark comes after every badge a player can see')


class RouteTests(_Case):
    def get_logo(self, name, password=PASS):
        resp = self.client.get(f'/logo/{USER}/{password}/sports/{name}')
        resp.get_data()
        resp.close()
        return resp

    def test_it_serves_the_downloaded_badge(self):
        resp = self.get_logo(self.download(BEARS_BADGE))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), PNG)
        self.assertEqual(resp.headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn('max-age=86400', resp.headers['Cache-Control'])

    def test_a_league_badge_is_served_too(self):
        self.assertEqual(self.get_logo(self.download(LEAGUE_BADGE)).get_data(), PNG)

    def test_a_badge_whose_file_has_gone_is_channelbins_icon_kept_by_nobody(self):
        resp = self.get_logo(self.download(BEARS_BADGE, write=False))
        self.assertEqual(resp.status_code, 200)
        own = os.path.join(self.t.app.static_folder, feed.OWN_LOGO_FILE)
        with open(own, 'rb') as fh:
            self.assertEqual(resp.get_data(), fh.read())
        self.assertEqual(resp.headers['Cache-Control'], 'no-store')

    def test_a_recordings_poster_is_not_served(self):
        poster = 'https://r2.thesportsdb.com/images/media/event/poster/game.png'
        db.session.add(RecordingSports(recording_id=1, tsdb_event_id=7001, league_name='Pretend League',
                                       event_name='A game', strength='strong', airing='first',
                                       reason='Matched.', poster_url=poster))
        db.session.commit()
        self.assertEqual(self.get_logo(self.download(poster)).status_code, 404)

    def test_a_name_no_download_has_is_not_found(self):
        self.assertEqual(self.get_logo('0123456789abcdef0123.png').status_code, 404)
        # Names the route matches but no stored image could have, so the name check is what refuses.
        for name in ('x.png', '..png', 'dvr.db', '0123456789ABCDEF0123.png'):
            self.assertEqual(self.get_logo(name).status_code, 404, name)

    def test_a_wrong_login_is_refused(self):
        self.assertEqual(self.get_logo(self.download(BEARS_BADGE), password='nope').status_code, 401)

    def test_it_answers_on_the_public_port(self):
        name = self.download(BEARS_BADGE)
        cfg = _cfg(public=True)
        cfg['public'] = {'port': 38517}
        self.t.sandbox_config(cfg)
        resp = Client(PublicOnly(self.t.app)).get(f'/logo/{USER}/{PASS}/sports/{name}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(), PNG)
        resp.close()


class WorkerTests(_Case):
    def test_the_worker_wants_the_team_channels_badge_and_the_leagues(self):
        urls = sports_images._badge_urls(load_config(), datetime.utcnow())
        self.assertIn(BEARS_BADGE, urls)
        self.assertIn(LEAGUE_BADGE, urls)

    def test_the_prune_keeps_a_league_badge_while_the_league_names_it(self):
        self.download(LEAGUE_BADGE)
        sports_images.forget_unreferenced()
        db.session.commit()
        self.assertIsNotNone(SportsImage.query.filter_by(url=LEAGUE_BADGE).first())
        self.league.badge_url = None
        db.session.commit()
        sports_images.forget_unreferenced()
        db.session.commit()
        self.assertIsNone(SportsImage.query.filter_by(url=LEAGUE_BADGE).first())


class LeagueAnswerTests(_Case):
    def apply(self, raw):
        row = SportsFetch(target=f'league:{self.league.tsdb_id}', kind=SPORTS_KIND_LEAGUE,
                          league_id=self.league.id, last_at=datetime.utcnow())
        db.session.add(row)
        db.session.flush()
        sports_data._apply_league(row, self.league, sports_data.Answer(outcome='ok', rows=[raw]), 0,
                                  datetime.utcnow())
        db.session.commit()

    def test_the_leagues_badge_is_stored_from_its_answer(self):
        other = 'https://r2.thesportsdb.com/images/media/league/badge/new.png'
        self.apply({'idLeague': '9001', 'strLeague': 'Pretend League', 'strBadge': other, 'strLogo': None})
        self.assertEqual(db.session.get(SportsLeague, self.league.id).badge_url, other)

    def test_a_badge_theSportsDB_dropped_goes(self):
        self.apply({'idLeague': '9001', 'strLeague': 'Pretend League', 'strBadge': ''})
        self.assertIsNone(db.session.get(SportsLeague, self.league.id).badge_url)

    def test_a_league_added_by_number_keeps_its_badge(self):
        payload = sports_data._league_payload({'idLeague': '9002', 'strLeague': 'Other League',
                                               'strBadge': LEAGUE_BADGE})
        league_id = sports_data.follow_league(payload)
        self.assertEqual(db.session.get(SportsLeague, league_id).badge_url, LEAGUE_BADGE)


class MigrationTests(unittest.TestCase):
    def test_the_step_adds_the_column_and_makes_each_league_call_due_now(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, 'm.db'))
            cur = conn.cursor()
            cur.execute('CREATE TABLE sports_leagues (id INTEGER PRIMARY KEY, name TEXT)')
            cur.execute('CREATE TABLE sports_fetches (id INTEGER PRIMARY KEY, kind TEXT, next_due_at DATETIME)')
            later = (datetime.utcnow() + timedelta(days=5)).strftime('%Y-%m-%d %H:%M:%S.%f')
            cur.executemany('INSERT INTO sports_fetches (kind, next_due_at) VALUES (?, ?)',
                            [('league', later), ('round', later), ('league', None)])
            conn.commit()
            for _ in range(2):  # re-runnable from the top
                _m164_sports_league_badge(conn, cur)
            cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_leagues)')}
            self.assertIn('badge_url', cols)
            due = dict(cur.execute('SELECT id, next_due_at FROM sports_fetches'))
            self.assertLess(due[1], later, 'the league call is due now')
            self.assertEqual(due[2], later, 'a round is left where it was')
            self.assertIsNone(due[3], 'nothing left to ask stays so')
            conn.close()


if __name__ == '__main__':
    unittest.main()
