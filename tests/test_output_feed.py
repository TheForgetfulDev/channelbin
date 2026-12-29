"""The output feed: ChannelBin as an Xtream/M3U/XMLTV source for an IPTV player
(app/output_feed.py, app/routes/output_feed.py, dev/docs/DESIGN-output-feed.md,
dev/changelog/1364).

Covers the gate (off, no credential and wrong credential all answer one 401; the right pair
answers every endpoint; the stream path carries the pair), the catalog (feed ids, the guide's
order, a group as one channel with its members unlisted, the allowlist, categories, the
listings join), the guide half (xmltv.php from one query, UTC with an explicit offset,
get.php as the feed's own URLs), the self-sync proof (ChannelBin's own XtreamClient and
sync against the running feed over loopback), the relay (a real ffmpeg over a synthesized
clip: bytes reach the IPTV player, every end has a name and releases everything, a recording preempts
a viewer and both the alert and the recording's timeline say so, a dead group member is
replaced inside the same response, the cap and the connection limit refuse by name), the
ring's bounds, redirect mode (a 302 per tune-in, held seats subtracted from the recorder's
limit), the readiness check, the dashboard section and the support bundle.

  python3 -m unittest tests.test_output_feed
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import re
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.seed import stream_of as _pc_of
from tests.support.output_pages import output_items  # noqa: E402
from tests.support import clips  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login, receiver, seat_holder  # noqa: E402
from tests.support.seed import (make_account, make_channel,  # noqa: E402
                                make_epg_entry, make_group, make_guide_match, make_recording)
from tests.support.seed import one_stream  # noqa: E402

import app.connection_limits as connlim  # noqa: E402
import app.output_feed as feed  # noqa: E402
from app import channel_avoids, play_moves, player_api  # noqa: E402
from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (Alert, ChannelGroupEvent, RecordingEvent, XtreamAccount,  # noqa: E402
                          DIAGNOSTICS, GROUP_VIEWER_FAILOVER)

_HAVE_FFMPEG = shutil.which('ffmpeg') is not None
USER, PASS = 'tv', 'tv-secret'
FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}


def _wait(predicate, timeout=15.0, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _fresh_count(query) -> int:
    """`query`'s count read in a new transaction: a row a play's own thread commits is not in the
    snapshot a read transaction the test already holds open was given."""
    db.session.commit()
    return query().count()


def _feed_cfg(**overrides):
    block = dict(FEED_ON['integrations']['output_feed'], **overrides)
    return {'integrations': {'output_feed': block}}


class _FeedCase(unittest.TestCase):
    """A fresh app with the feed on and one account; every test ends its own sessions."""

    FEED = None

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(self.FEED or FEED_ON)
        self.login = add_login(USER, PASS)
        self.account = make_account('Acct', max_connections=1)
        db.session.commit()

    def get(self, path, **params):
        params.setdefault('username', USER)
        params.setdefault('password', PASS)
        query = '&'.join(f'{k}={v}' for k, v in params.items())
        return self.client.get(f'{path}?{query}')

    def catalog(self):
        return self.get('/player_api.php', action='get_live_streams').get_json()


class OneNameTests(_FeedCase):
    """The feature has one name wherever a person reads it, "IPTV output" (dev/changelog/1588):
    the page and its menu entry were named that, and Settings, the alerts and a dozen sentences
    still said "output feed". Log lines and the settings search words keep the old name."""

    def test_the_settings_page_says_iptv_output(self):
        import re
        html = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('data-path="integrations.output_feed.enabled"', html)
        row = re.search(r'<div class="frow[^>]*data-path="integrations\.output_feed\.enabled".*?</div>\s*</div>',
                        html, re.S).group(0)
        self.assertIn('output feed', re.search(r'data-hay="([^"]*)"', row).group(1),
                      'the old words still find the row')
        shown = re.sub(r'<script.*?</script>|<!--.*?-->|data-hay="[^"]*"', '', html, flags=re.S)
        self.assertNotIn('output feed', re.sub(r'<[^>]+>', ' ', shown).lower())
        self.assertIn('<span class="fl-name">IPTV output</span>', html)
        self.assertIn('Accounts the IPTV output may play from', html)

    def test_a_refusals_alert_and_the_login_answer_say_iptv_output(self):
        ch = make_channel(self.account, name='Paced')
        ch.in_guide = True
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        with self.t.app.test_request_context():
            with self.assertRaises(feed.FeedRefused):
                feed.start_session(feed.feed_id_of(ch), 'tv')
        self.assertTrue(Alert.query.filter_by(alert_type='VIEWER_REFUSED').one().title.startswith('IPTV output: '))
        self.assertEqual(self.get('/player_api.php').get_json()['user_info']['message'], 'ChannelBin IPTV output')

    def test_the_readiness_check_and_the_alert_type_say_iptv_output(self):
        from app import alerts, readiness
        check = next(c for c in readiness.CHECKS if c[0] == 'output_feed')
        self.assertNotIn('output feed', ' '.join(v for v in check if isinstance(v, str)).lower())
        self.assertEqual(alerts.ALERT_TYPES['FEED_NO_MEMBER']['label'], 'IPTV output has nothing to play')


# ── Config and the gate ────────────────────────────────────────────────────────────────────

class ConfigTests(unittest.TestCase):
    def test_defaults_are_off_with_no_credential(self):
        t = make_test_app()
        self.addCleanup(t.cleanup)
        block = load_config()['integrations']['output_feed']
        self.assertFalse(block['enabled'])
        self.assertEqual(block['mode'], 'proxy')
        self.assertEqual(block['held_seats'], {})
        # The logins are rows, never settings (dev/changelog/1781).
        self.assertNotIn('username', block)
        self.assertNotIn('password', block)
        self.assertFalse(feed.has_login())

    def test_the_password_is_a_sensitive_leaf_and_the_username_is_not(self):
        from app.config import _is_sensitive_path
        self.assertTrue(_is_sensitive_path('integrations.output_feed.password'))
        self.assertFalse(_is_sensitive_path('integrations.output_feed.username'))

    def test_a_password_left_in_config_yaml_is_still_masked_on_the_settings_read_surfaces(self):
        """A config.yaml from before dev/changelog/1781, or a restored backup, carries the old
        main login's password until the next start moves it."""
        from app.config import MASK_SENTINEL
        t = make_test_app()
        self.addCleanup(t.cleanup)
        t.sandbox_config({'integrations': {'output_feed': {'enabled': True, 'username': USER,
                                                           'password': PASS}}})
        data = t.client.get('/api/settings').get_json()
        self.assertEqual(data['integrations']['output_feed']['password'], MASK_SENTINEL)
        page = t.client.get('/settings').get_data(as_text=True)
        self.assertNotIn(f'value="{PASS}"', page)

    def test_credentials_are_compared_as_a_pair(self):
        t = make_test_app()
        self.addCleanup(t.cleanup)
        add_login('a', 'b')
        fcfg = {'enabled': True}
        self.assertIsNotNone(feed.feed_login_for(fcfg, 'a', 'b'))
        self.assertIsNone(feed.feed_login_for(fcfg, 'a', 'a'))
        self.assertIsNone(feed.feed_login_for(fcfg, 'b', 'a'))
        self.assertIsNone(feed.feed_login_for(fcfg, None, 'b'))
        self.assertIsNone(feed.feed_login_for(dict(fcfg, enabled=False), 'a', 'b'))
        self.assertIsNone(feed.feed_login_for(fcfg, 'a', ''))

    def test_the_reserve_must_fit_the_ring(self):
        self.assertTrue(feed.reserve_fits({'buffer_mb': 16, 'reserve_seconds': 3}))
        self.assertFalse(feed.reserve_fits({'buffer_mb': 2, 'reserve_seconds': 3}))
        self.assertTrue(feed.reserve_fits({'buffer_mb': 2, 'reserve_seconds': 0}))
        self.assertEqual(feed.max_reserve_seconds(16), 12)


class AccessLogMaskingTests(unittest.TestCase):
    def test_the_feeds_credentials_are_masked_in_an_access_log_line(self):
        """The IPTV player sends the pair in the stream path and in the .php query, and werkzeug's
        access line reaches the log handlers through CredentialMaskingFilter
        (DESIGN-output-feed.md section 8)."""
        from app.url_utils import mask_creds_in_text
        line = '10.0.0.9 - - [31/Oct/2026 12:00:00] "GET /live/tv/tv-secret/14.ts HTTP/1.1" 200 -'
        self.assertEqual(mask_creds_in_text(line),
                         '10.0.0.9 - - [31/Oct/2026 12:00:00] "GET /live/***/***/14.ts HTTP/1.1" 200 -')
        line = '"GET /player_api.php?username=tv&password=tv-secret&action=get_live_streams HTTP/1.1"'
        self.assertEqual(mask_creds_in_text(line),
                         '"GET /player_api.php?username=***&password=***&action=get_live_streams HTTP/1.1"')
        # A three-segment page path is not a credential triplet and is left alone.
        line = '"GET /api/channels/14 HTTP/1.1" 200 -'
        self.assertEqual(mask_creds_in_text(line), line)

    def test_the_pair_is_masked_whatever_the_method_and_wherever_the_path_is_logged(self):
        """dev/docs/BUGS.md 2026-11-26: only a GET, HEAD or POST request line was masked, so a
        browser-based player's OPTIONS preflight, Flask's line for an unhandled error in a
        feed view and the server's line for a request it could not parse each put a working
        username and password in the log."""
        from app.url_utils import mask_creds_in_text
        for line in ('"OPTIONS /live/tv/tv-secret/14.ts HTTP/1.1" 200 -',
                     '"PUT /logo/tv/tv-secret/14 HTTP/1.1" 405 -',
                     '"GET /LIVE/tv/tv-secret/14.ts HTTP/1.1" 404 -',
                     '"GET /live/tv/tv-secret HTTP/1.1" 404 -',
                     'Exception on /live/tv/tv-secret/14.ts [GET]',
                     'Exception on /logo/tv/tv-secret/14 [GET]',
                     "code 400, message Bad request syntax ('GET /live/tv/tv-secret/14.ts')",
                     '"OPTIONS /player_api.php?username=tv&password=tv-secret HTTP/1.1" 200 -'):
            masked = mask_creds_in_text(line)
            self.assertNotIn('tv-secret', masked, line)
            self.assertIn('***', masked, line)
        # ChannelBin's own logo sits under a folder named logo and is not a login.
        for line in ('"GET /static/img/logo/channelbin-favicon/android-chrome-512x512.png HTTP/1.1" 200 -',
                     'Exception on /api/recordings/5 [POST]'):
            self.assertEqual(mask_creds_in_text(line), line)

    def test_the_pair_is_masked_on_a_line_werkzeug_colors(self):
        """dev/docs/BUGS.md 2026-11-27 @ 08:49:39 AM: werkzeug wraps the request line of every
        answer but a 200 in an ANSI color code, so a redirect-mode play's 302, a wrong login's
        401 and a 404 logged the username and password the player sent. The record is built as
        werkzeug's own log_request() builds it, through the filter on the log handlers."""
        import logging

        from werkzeug.serving import _ansi_style

        from app.url_utils import CredentialMaskingFilter
        styles = {'302': ('green',), '304': ('cyan',), '404': ('yellow',),
                  '401': ('bold', 'red'), '500': ('bold', 'magenta')}
        for code, style in styles.items():
            for path in ('/live/tv/tv-secret/14.ts', '/logo/tv/tv-secret/14',
                         '/player_api.php?username=tv&password=tv-secret'):
                with self.subTest(code=code, path=path):
                    msg = _ansi_style(f'GET {path} HTTP/1.1', *style)
                    self.assertIn('\x1b[', msg)
                    record = logging.LogRecord('werkzeug', logging.INFO, __file__, 1,
                                               '"%s" %s %s', (msg, code, '-'), None)
                    CredentialMaskingFilter().filter(record)
                    line = record.getMessage()
                    self.assertNotIn('tv-secret', line)
                    self.assertIn('***', line)


class GateTests(unittest.TestCase):
    ENDPOINTS = ('/player_api.php', '/get.php', '/xmltv.php')

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)

    def _bodies(self, query):
        return {ep: self.client.get(f'{ep}?{query}') for ep in self.ENDPOINTS}

    def test_off_no_credential_and_wrong_credential_are_one_401(self):
        off = self._bodies(f'username={USER}&password={PASS}')
        self.t.sandbox_config(FEED_ON)
        unset = self._bodies(f'username={USER}&password={PASS}')
        add_login(USER, PASS)
        wrong = self._bodies(f'username={USER}&password=nope')
        missing = self._bodies('')
        for answers in (off, unset, wrong, missing):
            for ep, resp in answers.items():
                self.assertEqual(resp.status_code, 401, ep)
                self.assertEqual(resp.get_json(), {'error': feed.AUTH_FAILED_MESSAGE}, ep)
        # The stream path carries the pair, and answers the same 401.
        resp = self.client.get(f'/live/{USER}/nope/2.ts')
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json(), {'error': feed.AUTH_FAILED_MESSAGE})

    def test_the_right_pair_answers_every_endpoint(self):
        self.t.sandbox_config(FEED_ON)
        add_login(USER, PASS)
        for ep, resp in self._bodies(f'username={USER}&password={PASS}').items():
            self.assertEqual(resp.status_code, 200, ep)
        self.assertEqual(self.client.get(f'/live/{USER}/{PASS}/2.ts').status_code, 404)

    def test_a_tv_is_not_asked_to_log_in_at_the_browser_gate(self):
        from werkzeug.security import generate_password_hash
        self.t.sandbox_config({**FEED_ON, 'auth': {'enabled': True,
                                                   'password_hash': generate_password_hash('pw')}})
        from app.auth import refresh_auth
        refresh_auth(self.t.app)
        add_login(USER, PASS)
        self.assertEqual(self.client.get('/settings').status_code, 302)
        self.assertEqual(
            self.client.get(f'/player_api.php?username={USER}&password={PASS}').status_code, 200)

    def test_enabling_needs_a_login_and_the_reserve_must_fit(self):
        post = lambda path, value: self.client.post(  # noqa: E731
            '/api/settings/field', json={'path': f'integrations.output_feed.{path}', 'value': value})
        self.assertEqual(post('enabled', True).status_code, 400)
        # A login is a row on the IPTV Output page, never a setting (dev/changelog/1781).
        self.assertEqual(post('username', USER).status_code, 400)
        self.assertEqual(post('password', PASS).status_code, 400)
        self.assertNotIn('username', load_config()['integrations']['output_feed'])
        add_login(USER, PASS)
        self.assertEqual(post('enabled', True).status_code, 200)
        self.assertTrue(load_config()['integrations']['output_feed']['enabled'])
        r = post('reserve_seconds', 60)
        self.assertEqual(r.status_code, 400)
        self.assertIn('50 seconds fits', r.get_json()['error'])
        self.assertEqual(post('mode', 'teleport').status_code, 400)
        self.assertEqual(post('mode', 'mixed').status_code, 200)
        self.assertEqual(load_config()['integrations']['output_feed']['mode'], 'mixed')
        settings = self.client.get('/settings').get_data(as_text=True)
        for value in ('proxy', 'mixed', 'redirect'):
            self.assertIn(f'<option value="{value}"', settings)
        # Ids 1 to 3; the third allows two connections at once, the others one.
        for n, limit in ((1, 1), (2, 1), (3, 2)):
            make_account(f'Acct {n}', max_connections=limit)
        db.session.commit()
        self.assertEqual(post('held_seats', ['2: 1', '3:2']).status_code, 200)
        self.assertEqual(load_config()['integrations']['output_feed']['held_seats'],
                         {'2': 1, '3': 2})
        self.assertEqual(post('held_seats', ['two']).status_code, 400)
        over = post('held_seats', ['2: 2'])
        self.assertEqual(over.status_code, 400)
        self.assertIn('allows 1 connection at once', over.get_json()['error'])
        self.assertIn('no account with id 9', post('held_seats', ['9: 1']).get_json()['error'])
        self.assertEqual(load_config()['integrations']['output_feed']['held_seats'],
                         {'2': 1, '3': 2})
        self.assertEqual(post('accounts', ['2', ' 3 ']).status_code, 200)
        self.assertEqual(load_config()['integrations']['output_feed']['accounts'], [2, 3])


# ── The catalog ────────────────────────────────────────────────────────────────────────────

class FeedIdTests(unittest.TestCase):
    def test_ids_are_decodable_and_never_collide(self):
        seen = set()
        for n in range(1, 50):
            c, g = feed.feed_id_for_channel(n), feed.feed_id_for_group(n)
            self.assertEqual(feed.decode_feed_id(c), (feed.KIND_CHANNEL, n))
            self.assertEqual(feed.decode_feed_id(g), (feed.KIND_GROUP, n))
            seen.update((c, g))
        self.assertEqual(len(seen), 98)


class CatalogTests(_FeedCase):
    def _seed(self):
        acc, other = self.account, make_account('Other')
        self.guide_a = make_channel(acc, name='Alpha', in_guide=True, category_name='News')
        self.guide_a.guide_sort_order = 3
        self.guide_b = make_channel(acc, name='Beta', in_guide=True)
        self.guide_b.guide_sort_order = 1
        self.hidden = make_channel(acc, name='Not in guide')
        self.m1 = make_channel(acc, name='Member one', category_name='Sports')
        self.m2 = make_channel(other, name='Member two', category_name='Sports')
        self.group = make_group('Game feeds', members=[self.m1, self.m2])
        self.group.guide_sort_order = 2
        self.other_guide = make_channel(other, name='Gamma', in_guide=True, category_name='News')
        self.other_guide.guide_sort_order = 4
        db.session.commit()

    def test_the_catalog_is_the_guide_in_the_guides_order(self):
        self._seed()
        rows = self.catalog()
        self.assertEqual([r['name'] for r in rows], ['Beta', 'Game feeds', 'Alpha', 'Gamma'])
        self.assertEqual([r['num'] for r in rows], [1, 2, 3, 4])
        ids = {r['name']: r['stream_id'] for r in rows}
        self.assertEqual(ids['Beta'], feed.feed_id_of(self.guide_b))
        self.assertEqual(ids['Game feeds'], feed.feed_id_for_group(self.group.id))
        # The members are the group's failover set, never channels of their own.
        self.assertNotIn('Member one', ids)
        self.assertNotIn('Not in guide', ids)
        for r in rows:
            self.assertEqual(r['epg_channel_id'], str(r['stream_id']))
            self.assertEqual(r['direct_source'], '')
            self.assertEqual(r['stream_type'], 'live')

    def test_categories_are_the_providers_deduplicated_with_a_bucket_for_none(self):
        self._seed()
        cats = self.get('/player_api.php', action='get_live_categories').get_json()
        self.assertEqual([c['category_name'] for c in cats],
                         [feed.UNCATEGORIZED, 'Sports', 'News'])
        by_name = {c['category_name']: c['category_id'] for c in cats}
        rows = {r['name']: r for r in self.catalog()}
        self.assertEqual(rows['Alpha']['category_id'], by_name['News'])
        self.assertEqual(rows['Gamma']['category_id'], by_name['News'])
        self.assertEqual(rows['Game feeds']['category_id'], by_name['Sports'])
        self.assertEqual(rows['Beta']['category_id'], by_name[feed.UNCATEGORIZED])

    def test_the_allowlist_drops_a_channel_and_narrows_a_group(self):
        self._seed()
        self.t.sandbox_config(_feed_cfg(accounts=[self.account.id]))
        rows = {r['name']: r for r in self.catalog()}
        self.assertNotIn('Gamma', rows)
        self.assertIn('Game feeds', rows)
        play = feed.resolve_play(feed.feed_id_for_group(self.group.id))
        self.assertEqual(play.member.id, self.m1.id)
        self.t.sandbox_config(_feed_cfg(accounts=[self.m2.account_id]))
        play = feed.resolve_play(feed.feed_id_for_group(self.group.id))
        self.assertEqual(play.member.id, self.m2.id)
        self.t.sandbox_config(_feed_cfg(accounts=[9999]))
        self.assertIn('Game feeds', {r['name'] for r in self.catalog()},
                      'a group stays listed; the play is what refuses, by name')
        play = feed.resolve_play(feed.feed_id_for_group(self.group.id))
        self.assertIsNone(play.member)
        self.assertIn('not allowed to serve from', play.why_none)

    def test_a_group_plays_from_the_member_the_recorder_would_pick(self):
        self._seed()
        self.m1.health_score, self.m2.health_score = 40.0, 90.0
        db.session.commit()
        self.assertEqual(feed.resolve_play(feed.feed_id_for_group(self.group.id)).member.id,
                         self.m2.id)
        self.assertEqual(feed.resolve_play(feed.feed_id_for_group(self.group.id),
                                           exclude_ids={self.m2.id}).member.id, self.m1.id)

    def test_the_vod_and_series_actions_are_answered_empty(self):
        self._seed()
        for action in ('get_vod_categories', 'get_vod_streams', 'get_series_categories',
                       'get_series', 'something_new'):
            self.assertEqual(self.get('/player_api.php', action=action).get_json(), [], action)

    def test_the_auth_answer_names_the_request_host_and_what_our_own_client_reads(self):
        from app.accounts import check_xtream_auth, stream_origin_from_server_info
        data = self.get('/player_api.php').get_json()
        self.assertIs(check_xtream_auth(data), data)
        self.assertEqual(data['user_info']['allowed_output_formats'], ['ts'])
        self.assertEqual(stream_origin_from_server_info(data), 'http://localhost:80')
        self.assertNotIn('example.test', str(data))

    def test_the_playlist_lists_the_feeds_own_urls(self):
        self._seed()
        resp = self.get('/get.php')
        self.assertEqual(resp.mimetype, 'audio/x-mpegurl')
        body = resp.get_data(as_text=True)
        self.assertTrue(body.startswith('#EXTM3U'))
        urls = [ln for ln in body.splitlines() if ln.startswith('http')]
        self.assertEqual(len(urls), 4)
        gid = feed.feed_id_for_group(self.group.id)
        self.assertIn(f'http://localhost/live/{USER}/{PASS}/{gid}.ts', urls)
        self.assertIn(f'tvg-id="{gid}"', body)
        self.assertIn('group-title="Sports"', body)
        self.assertNotIn('example.test', body)

    def test_xmltv_carries_the_guide_under_the_feed_ids_in_utc(self):
        self._seed()
        now = datetime.utcnow()
        make_epg_entry(self.guide_a, title='A show', start_time=now - timedelta(minutes=10),
                       duration_minutes=60, sub_title='Ep 1', description='About it',
                       category='Drama', rating='TV-14')
        make_epg_entry(self.m2, title='The game', start_time=now, duration_minutes=120)
        make_epg_entry(self.m1, title='Other feed', start_time=now, duration_minutes=120)
        make_epg_entry(self.guide_a, title='Too far out',
                       start_time=now + timedelta(days=10), duration_minutes=60)
        make_epg_entry(self.hidden, title='Unlisted', start_time=now, duration_minutes=60)
        self.group.guide_listings_provider_channel_id = self.m2.provider_channel_id
        db.session.commit()
        resp = self.get('/xmltv.php')
        self.assertEqual(resp.mimetype, 'application/xml')
        body = resp.get_data(as_text=True)
        a_id, g_id = feed.feed_id_of(self.guide_a), feed.feed_id_for_group(self.group.id)
        self.assertIn(f'<channel id="{a_id}"><display-name>Alpha</display-name>', body)
        self.assertIn(f'<channel id="{g_id}"><display-name>Game feeds</display-name>', body)
        self.assertIn(f'channel="{a_id}"><title>A show</title><sub-title>Ep 1</sub-title>'
                      '<desc>About it</desc><category>Drama</category>'
                      '<rating><value>TV-14</value></rating>', body)
        self.assertIn(f'channel="{g_id}"><title>The game</title>', body)
        self.assertNotIn('Other feed', body)
        self.assertNotIn('Too far out', body)
        self.assertNotIn('Unlisted', body)
        self.assertRegex(body, r'start="\d{14} \+0000" stop="\d{14} \+0000"')

    def test_a_channel_fills_both_its_own_row_and_its_groups(self):
        self._seed()
        self.m1.in_guide = True
        make_epg_entry(self.m1, title='Shared', start_time=datetime.utcnow(), duration_minutes=60)
        db.session.commit()
        body = self.get('/xmltv.php').get_data(as_text=True)
        self.assertEqual(body.count('<title>Shared</title>'), 2)

    def test_every_channel_with_a_logo_lists_the_feeds_logo_route(self):
        """dev/docs/BUGS.md 2026-11-17 02:38 PM, IPTV output listed no logos: a channel's logo was
        listed only when the logo cache (off by default) held a copy, and then as a route the
        password gate keeps from an IPTV player. Cached or not, a channel with a logo lists
        the feed's own logo route; the provider's URL is never listed."""
        self._seed()
        self.guide_a.logo_url = 'http://provider.test/u/p/logo.png'
        self.guide_b.logo_url = 'http://provider.test/u/p/logo2.png'
        self.guide_b.logo_cache_path = 'abc.png'
        self.m1.logo_url = 'http://provider.test/u/p/m1.png'
        self.m2.logo_url = 'http://provider.test/u/p/m2.png'
        db.session.commit()
        rows = {r['name']: r for r in self.catalog()}
        base = f'http://localhost/logo/{USER}/{PASS}'
        self.assertEqual(rows['Alpha']['stream_icon'], f'{base}/{self.guide_a.id}')
        self.assertEqual(rows['Beta']['stream_icon'], f'{base}/{self.guide_b.id}')
        self.assertIn(rows['Game feeds']['stream_icon'],
                      (f'{base}/{self.m1.id}', f'{base}/{self.m2.id}'))
        self.assertEqual(rows['Gamma']['stream_icon'], '', 'no logo lists none, not a 404')
        m3u = self.get('/get.php').get_data(as_text=True)
        self.assertIn(f'tvg-logo="{base}/{self.guide_a.id}"', m3u)
        self.assertNotIn('provider.test', m3u + str(rows))


class LogoRouteTests(_FeedCase):
    """The feed's logo route (routes/output_feed.py::logo, dev/docs/BUGS.md 2026-11-17 02:38 PM, IPTV
    output listed no logos): the cached copy when there is one, else the provider's logo
    fetched through logo_cache.download_logo, behind the feed's own credentials and not the
    password gate."""

    def setUp(self):
        super().setUp()
        self.ch = make_channel(self.account, name='Alpha', in_guide=True,
                               logo_url='http://provider.test/u/p/logo.png')
        db.session.commit()

    def _get(self, channel_id, password=PASS, body=b'\x89PNG-real', content_type='image/png'):
        from unittest import mock
        from tests.support.fakes import fake_http_response
        import app.logo_cache as logo_cache
        with mock.patch.object(logo_cache.requests, 'get',
                               return_value=fake_http_response(content_type, body)) as get:
            resp = self.client.get(f'/logo/{USER}/{password}/{channel_id}')
        return resp, get

    def test_an_uncached_logo_is_fetched_from_the_provider_for_the_player(self):
        resp, get = self._get(self.ch.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b'\x89PNG-real')
        self.assertEqual(resp.mimetype, 'image/png')
        self.assertEqual(resp.headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn('max-age=', resp.headers['Cache-Control'])
        self.assertEqual(get.call_args.args[0], 'http://provider.test/u/p/logo.png')

    def test_a_cached_logo_is_served_from_the_cache_with_no_fetch(self):
        from app.logo_cache import get_logo_cache_dir
        cache_dir = get_logo_cache_dir(load_config())
        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, f'{self.ch.id}.png'), 'wb') as f:
            f.write(b'cached-bytes')
        self.ch.logo_cache_path = f'{self.ch.id}.png'
        self.ch.logo_cache_source_url = self.ch.logo_url  # as the cache job records it
        db.session.commit()
        resp, get = self._get(self.ch.id)
        self.assertEqual((resp.status_code, resp.data), (200, b'cached-bytes'))
        get.assert_not_called()

    def test_it_answers_with_the_password_gate_on(self):
        from werkzeug.security import generate_password_hash
        self.t.app.config['AUTH'] = {'enabled': True, 'password_hash': generate_password_hash('x'),
                                     'session_timeout_minutes': 0}
        resp, _get = self._get(self.ch.id)
        self.assertEqual(resp.status_code, 200)

    def test_the_wrong_password_is_the_feeds_401_and_fetches_nothing(self):
        resp, get = self._get(self.ch.id, password='nope')
        self.assertEqual(resp.status_code, 401)
        get.assert_not_called()

    def test_a_channel_no_feed_row_could_carry_is_never_fetched(self):
        hidden = make_channel(self.account, name='Hidden', logo_url='http://provider.test/h.png')
        member = make_channel(self.account, name='Member', logo_url='http://provider.test/m.png')
        make_group('Grouped', members=[member])
        db.session.commit()
        resp, get = self._get(hidden.id)
        self.assertEqual(resp.status_code, 404)
        get.assert_not_called()
        resp, get = self._get(member.id)
        self.assertEqual(resp.status_code, 200, 'a member of an in-guide group is a feed row\'s logo')

    def test_a_logo_that_is_not_a_raster_image_is_refused(self):
        resp, _get = self._get(self.ch.id)
        self.assertEqual(resp.status_code, 200)
        resp, _get = self._get(self.ch.id, body=b'<svg/>', content_type='image/svg+xml')
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn(b'<svg', resp.data)


class SelfSyncTests(_FeedCase):
    """ChannelBin's own Xtream client is the one consumer of the protocol written down in
    this tree, so syncing an account from the running feed is the cheapest proof the feed
    speaks it. Over loopback, which the network guard allows."""

    def setUp(self):
        super().setUp()
        from werkzeug.serving import make_server
        self.server = make_server('127.0.0.1', 0, self.t.app, threaded=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.guide = make_channel(self.account, name='Alpha', in_guide=True, category_name='News')
        m1 = make_channel(self.account, name='Member one')
        self.group = make_group('Game feeds', members=[m1])
        make_epg_entry(self.guide, title='A show', start_time=datetime.utcnow(),
                       duration_minutes=60)
        make_epg_entry(m1, title='The game', start_time=datetime.utcnow(), duration_minutes=60)
        db.session.commit()

    def test_our_own_client_reads_the_feed(self):
        from app.xtream_client import XtreamClient
        client = XtreamClient(self.base, USER, PASS, timeout=10)
        self.assertEqual(client.check_auth()['user_info']['auth'], 1)
        rows = client.get_live_streams()
        self.assertEqual({r['name'] for r in rows}, {'Alpha', 'Game feeds'})
        self.assertEqual(client.get_live_categories(), {'1': 'News', '2': feed.UNCATEGORIZED})

    def test_a_sync_from_the_feed_lands_the_guide_as_an_account(self):
        from app.accounts import _do_sync
        from app.database import Channel, EPGEntry
        mirror = XtreamAccount(name='Mirror', base_url=self.base, username=USER,
                               password=PASS, status='OK')
        db.session.add(mirror)
        db.session.commit()
        _do_sync(mirror.id, threading.Event())
        db.session.expire_all()
        synced = Channel.query.filter_by(account_id=mirror.id).order_by(Channel.name).all()
        self.assertEqual([c.name for c in synced], ['Alpha', 'Game feeds'])
        by_name = {c.name: c for c in synced}
        self.assertEqual(by_name['Alpha'].stream_id, feed.feed_id_of(self.guide))
        self.assertEqual(by_name['Game feeds'].stream_id, feed.feed_id_for_group(self.group.id))
        self.assertTrue(by_name['Alpha'].stream_url.startswith(self.base))
        self.assertEqual(by_name['Alpha'].category_name, 'News')
        titles = {e.title for e in EPGEntry.query.filter(
            EPGEntry.provider_channel_id.in_([c.provider_channel_id for c in synced])).all()}
        self.assertEqual(titles, {'A show', 'The game'})
        self.assertEqual(connlim._holders.get(self.account.id, []), [],
                         'a sync opens no stream and holds no seat')


# ── The relay ──────────────────────────────────────────────────────────────────────────────

class RingTests(unittest.TestCase):
    def test_capacity_drops_the_oldest_and_counts_what_was_lost(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 2, reserve=0)
        for _ in range(3):
            ring.append(b'x' * feed.READ_CHUNK)
        self.assertEqual(ring.size, feed.READ_CHUNK * 2)
        self.assertEqual(ring.dropped, feed.READ_CHUNK)
        self.assertEqual(ring.total_in, feed.READ_CHUNK * 3)

    def test_a_chunk_is_released_only_once_it_has_aged_the_reserve(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 4, reserve=0.5)
        ring.append(b'a')
        self.assertIsNone(ring.take(timeout=0.1))
        self.assertEqual(ring.take(timeout=1.0), b'a')
        self.assertIsNone(ring.take(timeout=0.05))

    def test_zero_reserve_is_pass_through(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK, reserve=0)
        ring.append(b'a')
        self.assertEqual(ring.take(timeout=0.1), b'a')

    def test_a_ring_past_its_pressure_mark_releases_ahead_of_the_reserve_and_counts_it(self):
        """dev/docs/BUGS.md 2026-11-12: a provider's opening burst held for the whole reserve
        in a ring it did not fit was evicted before any of it could be taken, so the play
        ended at nothing sent. Past the pressure mark the head goes out whatever its age."""
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=100.0)
        self.assertEqual(ring.pressure, feed.READ_CHUNK * 6)
        for i in range(6):
            ring.append(bytes([i]) * feed.READ_CHUNK)
        self.assertIsNone(ring.take(timeout=0.05), 'at the mark, not past it: the reserve holds')
        ring.append(b'\x06' * feed.READ_CHUNK)
        self.assertEqual(ring.take(timeout=0.05)[0], 0, 'the oldest chunk goes first')
        self.assertEqual(ring.released_early, feed.READ_CHUNK)
        self.assertIsNone(ring.take(timeout=0.05), 'back at the mark, the reserve holds again')
        self.assertEqual((ring.dropped, ring.dropped_unripe), (0, 0))

    def test_the_default_ring_holds_a_providers_longest_burst_and_the_reserve(self):
        """29 s is the longest connect burst measured on a real account (dev/changelog/942),
        and 16 Mbps is twice the HD bitrate the reserve check assumes."""
        from app.config import config_default
        ring_bytes = config_default('integrations.output_feed.buffer_mb') * 1024 * 1024
        reserve = config_default('integrations.output_feed.reserve_seconds')
        self.assertGreaterEqual(ring_bytes, (29 + reserve) * 2 * feed.RESERVE_BYTES_PER_SECOND)

    def test_a_player_working_through_a_backlog_is_not_an_idle_one(self):
        """dev/docs/BUGS.md 2026-12-28 (a player reading its backlog): what a play had queued after a
        few moves was a half minute old at the front, and the play was cut as having read nothing."""
        now = time.monotonic()
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=1.0)
        for i in range(4):
            ring.append(bytes([i]) * 100, now=now - 90 + i)
        self.assertGreater(ring.untaken_age(now), 85, 'nothing taken at all yet')
        self.assertIsNotNone(ring.take(timeout=0))
        self.assertLess(ring.untaken_age(), 1.0, 'it took one a moment ago')
        self.assertAlmostEqual(ring.untaken_age(time.monotonic() + 31), 31, delta=1)
        for _ in range(3):
            ring.take(timeout=0)
        self.assertEqual(ring.untaken_age(time.monotonic() + 100), 0.0, 'nothing to take')
        ring.append(b'later', now=time.monotonic() + 100)
        self.assertAlmostEqual(ring.untaken_age(time.monotonic() + 105), 4, delta=1,
                               msg='counted from when there was something to take')

    def test_a_chunk_evicted_before_its_reserve_is_counted_apart_from_one_the_viewer_left(self):
        """A reserve the ring cannot hold at the stream's bitrate evicts chunks the viewer
        could never have taken; those must not read as the viewer being slow
        (dev/docs/BUGS.md 2026-11-01)."""
        unripe = feed.Ring(capacity=feed.READ_CHUNK * 2, reserve=100.0)
        for t in (0.0, 0.1, 0.2):
            unripe.append(b'x' * feed.READ_CHUNK, now=t)
        self.assertEqual(unripe.dropped, feed.READ_CHUNK)
        self.assertEqual(unripe.dropped_unripe, feed.READ_CHUNK)
        ripe = feed.Ring(capacity=feed.READ_CHUNK * 2, reserve=1.0)
        for t in (0.0, 0.1, 5.0):
            ripe.append(b'x' * feed.READ_CHUNK, now=t)
        self.assertEqual(ripe.dropped, feed.READ_CHUNK)
        self.assertEqual(ripe.dropped_unripe, 0)


class SaidNameTests(unittest.TestCase):
    def test_a_person_is_told_the_name_and_not_the_row_number(self):
        for label, said in (
                ('merged channel 12 (Game feeds)', 'Game feeds'),
                ('channel 7 (HBO (East))', 'HBO (East)'),
                ('sports channel 3 (NHL 1): Bruins at Sabres (OT)', 'NHL 1: Bruins at Sabres (OT)'),
                ('picture-in-picture channel 2 (Two)', 'Two'),
                ('Everything (Up next channel 4)', 'Everything'),
                ('something else', 'something else')):
            self.assertEqual(feed.said_name(label), said)


class ReaperJudgementTests(_FeedCase):
    """_check() over sessions built by hand, with no ffmpeg: what the reaper may and may not
    conclude about a session from its state alone."""

    def _session(self, proc=None, ring=None):
        session = feed.RelaySession(
            id=f's{id(self)}{feed.live_sessions().__len__()}', feed_id=2, label='channel 1 (One)',
            client='10.0.0.2', group_id=None, channel_id=1, channel_name='One',
            account_id=self.account.id, ring=ring or feed.Ring(feed.READ_CHUNK * 2, 0),
            started_mono=time.monotonic(), proc=proc)
        with feed._lock:
            feed._sessions[session.id] = session
        return session

    def test_a_session_inside_its_launch_window_is_not_judged(self):
        """start_session() registers the session before _launch() adopts the ffmpeg, and
        launched_mono is still 0.0 then; a reaper another viewer keeps running must not read
        that as a connect timeout and kill the tune-in (dev/docs/BUGS.md 2026-11-01)."""
        session = self._session()
        self.assertIsNone(receiver(session).proc)
        feed._check(session)
        self.assertTrue(session.live)
        self.assertIsNone(session.reason)

    def test_drops_the_viewer_could_not_have_taken_name_the_buffer_not_the_viewer(self):
        """dev/docs/BUGS.md 2026-11-01: a chunk evicted before it aged the reserve was never
        releasable, so cutting the session as "the IPTV player fell behind" blamed the wrong
        party."""
        from unittest import mock
        proc = mock.Mock()
        proc.poll.return_value = None
        ring = feed.Ring(capacity=feed.READ_CHUNK * 2, reserve=100.0)
        for t in (0.0, 0.1, 0.2):
            ring.append(b'x' * feed.READ_CHUNK, now=t)
        session = self._session(proc=proc, ring=ring)
        session.launched_mono = time.monotonic()
        with mock.patch('app.output_feed.terminate_or_kill'):
            feed._check(session)
        self.assertFalse(session.live)
        self.assertEqual(session.reason, feed.REASON_BUFFER_TOO_SMALL)
        # The number is named for what it is: what was lost, beside what the buffer holds.
        self.assertIn(f'{feed.fmt_bytes(feed.READ_CHUNK)} of the stream was lost', session.detail)
        self.assertIn(f'{feed.fmt_bytes(feed.READ_CHUNK * 2)} buffer', session.detail)

    def test_a_play_that_ran_short_of_its_reserve_says_so_once_and_on_its_line(self):
        from unittest import mock
        proc = mock.Mock()
        proc.poll.return_value = None
        ring = feed.Ring(capacity=feed.READ_CHUNK * 4, reserve=100.0)
        for _ in range(4):
            ring.append(b'x' * feed.READ_CHUNK)
        self.assertIsNotNone(ring.take(timeout=0.05))
        session = self._session(proc=proc, ring=ring)
        session.launched_mono = time.monotonic()
        session.state = feed.STATE_STREAMING
        session.last_data_mono = time.monotonic()
        with self.assertLogs('app.output_feed', 'WARNING') as logs:
            feed._check(session)
            feed._check(session)
        self.assertTrue(session.live, 'less reserve than asked for is not a reason to cut')
        self.assertEqual(sum('less than its 100s reserve' in line for line in logs.output), 1)
        self.assertIn('went out sooner than 100s behind live', feed.reserve_short_note(ring))
        self.assertEqual(feed.reserve_short_note(feed.Ring(feed.READ_CHUNK, 0)), '')

    def test_drops_the_viewer_left_behind_still_name_the_viewer(self):
        from unittest import mock
        proc = mock.Mock()
        proc.poll.return_value = None
        ring = feed.Ring(capacity=feed.READ_CHUNK * 2, reserve=0)
        for _ in range(3):
            ring.append(b'x' * feed.READ_CHUNK)
        session = self._session(proc=proc, ring=ring)
        session.launched_mono = time.monotonic()
        with mock.patch('app.output_feed.terminate_or_kill'):
            feed._check(session)
        self.assertEqual(session.reason, feed.REASON_CLIENT_TOO_SLOW)


class SlowDeliveryReaperTests(_FeedCase):
    """dev/docs/BUGS.md 2026-11-28 @ 12:21:46 PM: a play whose provider kept sending a few KB a
    second was never called stalled - its stall was only "no data for stall_timeout" - so the TV
    sat on a frozen picture and the play never failed over. The reaper now judges how much of
    the program arrives per second with proc_utils.SlowDeliveryCheck, the check a recording's
    watchdog holds too (dev/changelog/1799)."""

    _session = ReaperJudgementTests._session

    def _playing(self, content_seconds, measured_from=61.0):
        """A play whose window opened `measured_from` seconds ago at position 0 and whose
        stderr spool now reads `content_seconds`."""
        from app.proc_utils import SlowDeliveryCheck
        proc = mock.Mock()
        proc.poll.return_value = None
        session = self._session(proc=proc)
        now = time.monotonic()
        session.launched_mono = now - measured_from
        session.state = feed.STATE_STREAMING
        session.last_data_mono = now
        receiver(session).stderr_path = os.path.join(self.t._tmpdir, f'relay-{session.id}.stderr')
        h, rem = divmod(content_seconds, 3600)
        m, s = divmod(rem, 60)
        with open(receiver(session).stderr_path, 'w') as fh:
            fh.write('frame=  10 fps=25 q=-1.0 size=  10kB time=%02d:%02d:%05.2f bitrate=1.0kbits/s '
                     'speed=1.0x    \r' % (h, m, s))
        receiver(session).slow_delivery = SlowDeliveryCheck(0.4, 60.0)
        receiver(session).slow_delivery.update(0.0, now=now - measured_from)
        return session

    def _died(self, session):
        calls = []
        with mock.patch.object(feed, '_member_died',
                               side_effect=lambda s, reason, detail: calls.append((reason, detail))):
            feed._check(session)
        return calls

    def test_a_play_that_slowed_to_a_trickle_leaves_its_channel(self):
        calls = self._died(self._playing(1.0))
        self.assertEqual(len(calls), 1, calls)
        reason, detail = calls[0]
        self.assertEqual(reason, feed.REASON_TOO_SLOW)
        self.assertIn('0.02 seconds of video per second for 60s', detail)

    def test_a_play_at_real_time_is_left_alone(self):
        self.assertEqual(self._died(self._playing(61.0)), [])

    def _replaying(self, replay_seconds):
        """A play whose position reached 61 s in 61 s through two reconnects, each answered
        with `replay_seconds` of what it had already sent."""
        session = self._playing(61.0)
        progress = 'frame=  10 fps=25 q=-1.0 size=  10kB time=00:%02d:%05.2f speed=1.0x    \r'
        reconnect = ('[http @ 0x1] Will reconnect at 1 in 0 second(s), error=Input/output error.\n'
                     '[vist#0:0/h264 @ 0x2] timestamp discontinuity (stream id=256): %d, '
                     'new offset= 1\n')
        jump = -int(replay_seconds * 1_000_000)
        with open(receiver(session).stderr_path, 'w') as fh:
            fh.write(progress % (0, 1.0) + reconnect % jump + progress % (0, 31.0)
                     + reconnect % jump + progress % (1, 1.0))
        return session

    def test_a_play_sent_the_same_video_again_leaves_its_channel(self):
        """dev/docs/BUGS.md 2026-11-30 @ 01:35:43 PM: a provider whose source froze sent the
        same ~20 s on every reconnect, and the play showed it about ten times. Bytes and the
        content position kept moving, so neither the stall nor the trickle reading saw it."""
        calls = self._died(self._replaying(30.0))
        self.assertEqual([c[0] for c in calls], [feed.REASON_REPLAYING], calls)
        self.assertIn('seconds of new video per second for 60s', calls[0][1])
        self.assertIn('60s of its timeline came from reconnects', calls[0][1])

    def test_a_play_whose_reconnects_bring_new_video_is_left_alone(self):
        """A healthy feed that drops answers each reconnect with a little of its buffer and then
        goes on live: what is left after the replays is still about real time."""
        self.assertEqual(self._died(self._replaying(3.0)), [])

    def test_one_reconnects_dip_is_left_alone(self):
        """ffmpeg's in-process reconnect: 20 s with nothing, a few to connect - 35 of 60 s."""
        self.assertEqual(self._died(self._playing(35.0, measured_from=60.0)), [])

    def test_the_spool_is_read_every_few_seconds_not_every_tick(self):
        session = self._playing(1.0)
        session.slow_read_mono = time.monotonic()
        self.assertEqual(self._died(session), [])

    def test_a_silent_stall_names_its_own_reason(self):
        """One flag, one meaning: "the stream stopped sending" was filed as ffmpeg exiting."""
        session = self._playing(61.0)
        session.last_data_mono = time.monotonic() - session.stall_timeout - 1
        calls = self._died(session)
        self.assertEqual([c[0] for c in calls], [feed.REASON_NO_DATA])
        self.assertIn('no data for', calls[0][1])

    def test_every_reason_reads_as_words_on_a_move(self):
        self.assertIn('slowed to a trickle', feed.move_text('A', 'B', feed.REASON_TOO_SLOW))
        self.assertIn('stopped sending', feed.move_text('A', 'B', feed.REASON_NO_DATA))
        self.assertIn('kept sending the same video again',
                      feed.move_text('A', 'B', feed.REASON_REPLAYING))
        for reason in (feed.REASON_TOO_SLOW, feed.REASON_NO_DATA, feed.REASON_REPLAYING):
            self.assertIn(reason, feed.REASON_TEXT)

    def test_a_channels_own_reconnects_are_said_when_it_is_left(self):
        """dev/docs/BUGS.md 2026-11-30 @ 01:35:43 PM: the relay deleted its ffmpeg's spool with
        every reconnect in it, so nothing could say a play had been sent the same video again.
        The spool is read off the teardown path, which a recording's preemption waits on."""
        session = self._replaying(20.0)
        session.stderr_channel = 'Fox Somewhere'
        path = receiver(session).stderr_path
        with self.assertLogs('app.output_feed', level='INFO') as logs:
            worker = feed._remove_stderr(session)
            self.assertIsNotNone(worker, 'the spool was not handed to its own thread')
            worker.join(5)
        sentence = ('The provider sent "Fox Somewhere" again 2 times after ffmpeg reconnected to '
                    'it on its own: 40s of video it had already sent.')
        self.assertIn(sentence, feed.play_notes(session))
        self.assertTrue(any(sentence in line for line in logs.output), logs.output)
        self.assertFalse(os.path.exists(path))
        self.assertEqual((receiver(session).stderr_path, session.stderr_channel), ('', ''))

    def test_a_channel_that_was_never_sent_anything_again_says_nothing(self):
        """A reconnect that failed is not one the provider answered: on a dead feed the note
        would claim reconnects that never happened."""
        session = self._playing(61.0)
        with open(receiver(session).stderr_path, 'a') as fh:
            fh.write('[http @ 0x1] Will reconnect at 1 in 0 second(s), error=Connection refused.\n' * 3)
        session.stderr_channel = 'Fox Somewhere'
        path = receiver(session).stderr_path
        feed._remove_stderr(session).join(5)
        self.assertEqual(feed.play_notes(session), '')
        self.assertFalse(os.path.exists(path))

    def test_a_shutdown_reads_nothing_and_leaves_no_spool(self):
        session = self._replaying(20.0)
        session.stderr_channel = 'Fox Somewhere'
        path = receiver(session).stderr_path
        self.assertIsNone(feed._remove_stderr(session, note=False))
        self.assertFalse(os.path.exists(path))
        self.assertEqual(feed.play_notes(session), '')

    def test_each_adopted_ffmpeg_gets_a_fresh_window_from_the_settings(self):
        limits = feed._session_limits(load_config(), {})
        self.assertEqual((limits['slow_ratio'], limits['slow_window']), (0.4, 60.0))
        session = self._session()
        session.slow_ratio, session.slow_window = limits['slow_ratio'], limits['slow_window']
        first = None
        for _ in range(2):
            proc = subprocess.Popen([sys.executable, '-c', 'pass'], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE)
            reader = feed._adopt(session, proc)
            reader.join(5)
            proc.wait(5)
            self.assertEqual((receiver(session).slow_delivery.ratio, receiver(session).slow_delivery.window_seconds),
                             (0.4, 60.0))
            self.assertIsNot(receiver(session).slow_delivery, first)
            first = receiver(session).slow_delivery


class RecorderLiveChecksOnPlaysTests(_FeedCase):
    """dev/docs/BUGS.md 2026-11-30 @ 04:04:46 PM: three of the recorder's live checks had no
    counterpart on the relay, so a play sat on a feed a recording would have left - a provider
    racing through its own buffer, a picture that stopped under the sound, and the provider's
    "channel offline" clip. The reaper now asks the same proc_utils checks with the same
    watchdog settings (CLAUDE.md, recordings and plays judge a stream the same way)."""

    _session = ReaperJudgementTests._session
    _died = SlowDeliveryReaperTests._died

    def _playing(self, lines, measured_from=121.0, fast=(1.5, 120.0)):
        """A playing channel whose fast window opened `measured_from` seconds ago at position 0
        and whose stderr spool now holds `lines`."""
        from app.proc_utils import FastDeliveryCheck, VideoArrivalMonitor
        proc = mock.Mock()
        proc.poll.return_value = None
        session = self._session(proc=proc)
        now = time.monotonic()
        session.launched_mono = now - measured_from
        session.state = feed.STATE_STREAMING
        session.last_data_mono = now
        receiver(session).stderr_path = os.path.join(self.t._tmpdir, f'relay-{session.id}.stderr')
        with open(receiver(session).stderr_path, 'w') as fh:
            fh.write(lines)
        receiver(session).fast_delivery = FastDeliveryCheck(*fast)
        receiver(session).fast_delivery.update(0.0, now=now - measured_from)
        receiver(session).video = VideoArrivalMonitor(session.stall_timeout)
        return session

    @staticmethod
    def _progress(frames, seconds):
        m, s = divmod(seconds, 60)
        return 'frame=%6d fps=25 q=-1.0 size=  10kB time=00:%02d:%05.2f speed=1.0x    \r' % (
            frames, m, s)

    def test_a_play_racing_ahead_of_real_time_leaves_its_channel(self):
        calls = self._died(self._playing(self._progress(5000, 300.0) * 2))
        self.assertEqual([c[0] for c in calls], [feed.REASON_TOO_FAST], calls)
        self.assertIn('at 2.48x real time for 120s straight', calls[0][1])

    def test_a_fast_plays_verdict_keeps_its_frame_rate_and_ffmpegs_own_line(self):
        """dev/changelog/1916: the relay's spool goes when the play leaves the channel, so
        what the verdict measured is said while it exists, in the recorder's words."""
        from app.proc_utils import FastDeliveryCheck
        session = self._playing(self._progress(7260, 300.0) * 2)
        receiver(session).fast_delivery = FastDeliveryCheck(1.5, 120.0)
        receiver(session).fast_delivery.update(0.0, now=time.monotonic() - 121.0, frames=0)
        with self.assertLogs('app.output_feed', 'WARNING') as logs:
            calls = self._died(session)
        self.assertEqual([c[0] for c in calls], [feed.REASON_TOO_FAST], calls)
        self.assertRegex(calls[0][1], r'straight, (59\.\d|60\.0) video frames a second$')
        self.assertTrue(any('ffmpeg last said: frame= 7260 fps=25' in line for line in logs.output),
                        logs.output)
        self.assertNotIn('old video', feed.REASON_TEXT[feed.REASON_TOO_FAST])

    def test_a_play_at_real_time_is_not_called_fast(self):
        self.assertEqual(self._died(self._playing(self._progress(3000, 121.0) * 2)), [])

    def test_a_fast_window_that_reconnect_replays_explain_is_left_alone(self):
        """Recording 32 read 1.61x and 1.0x without its replays (dev/changelog/1423)."""
        reconnect = ('[http @ 0x1] Will reconnect at 1 in 0 second(s), error=Input/output error.\n'
                     '[vist#0:0/h264 @ 0x2] timestamp discontinuity (stream id=256): -75000000, '
                     'new offset= 1\n')
        lines = self._progress(100, 10.0) + reconnect + self._progress(4000, 195.0)
        self.assertEqual(self._died(self._playing(lines)), [])

    def test_fast_delivery_reads_the_recorders_own_settings(self):
        self.assertEqual(
            feed._session_limits({'watchdog': {'fast_delivery_ratio': 2.0,
                                               'fast_delivery_window_seconds': 90,
                                               'placeholder_content_ratio': 7}}, {}),
            {**feed._session_limits({}, {}), 'fast_ratio': 2.0, 'fast_window': 90.0,
             'placeholder_ratio': 7.0})

    def _video(self, session, frames, grown):
        """One look at a play whose frame count reads `frames`, `grown` bytes later."""
        with open(receiver(session).stderr_path, 'w') as fh:
            fh.write(self._progress(frames, 60.0))
        session.bytes_in += grown
        session.slow_read_mono = 0.0
        return self._died(session)

    def test_a_picture_that_stops_while_the_sound_flows_leaves_its_channel(self):
        session = self._playing(self._progress(1500, 60.0), fast=(0, 120.0))
        clock = [1000.0]
        receiver(session).video._clock = lambda: clock[0]
        self.assertEqual(self._video(session, 1500, 100_000), [])
        self.assertEqual(self._video(session, 1500, 100_000), [])
        clock[0] += session.stall_timeout + 1
        calls = self._video(session, 1500, 100_000)
        self.assertEqual([c[0] for c in calls], [feed.REASON_VIDEO_STOPPED], calls)
        self.assertIn('frame count stood still for 31s', calls[0][1])

    def test_a_stream_that_never_carried_video_is_never_called_stopped(self):
        """A radio mount declares no picture or never sends one: a frame count at 0 is no
        verdict until the play has had a frame (the recorder's own gate, dev/changelog/1209)."""
        session = self._playing(self._progress(0, 60.0), fast=(0, 120.0))
        clock = [1000.0]
        receiver(session).video._clock = lambda: clock[0]
        for _ in range(3):
            self.assertEqual(self._video(session, 0, 100_000), [])
            clock[0] += session.stall_timeout + 1

    def test_a_channel_sending_only_sound_is_noted_and_left_to_each_play(self):
        """dev/docs/BUGS.md 2026-12-28 (sound and no picture): what it means is each play's own, so
        the channel is not dead, and a picture that turns up ends it."""
        from tests.test_video_arrival_detection import LINE_61, SOUND_ONLY
        session = self._playing('', fast=(0, 120.0))
        clock = [1000.0]
        receiver(session).video._clock = lambda: clock[0]
        for _ in range(3):
            with open(receiver(session).stderr_path, 'w') as fh:
                fh.write(SOUND_ONLY + LINE_61)
            session.bytes_in += 100_000
            session.slow_read_mono = 0.0
            self.assertEqual(self._died(session), [])
            clock[0] += session.stall_timeout + 1
        self.assertIn('sound and no video frame at all for ', session.no_picture)
        self.assertEqual(self._video(session, 30, 100_000), [])
        self.assertEqual((session.no_picture, session.seen_video), ('', True))

    def test_a_small_picture_on_a_channel_with_only_sound_asks_before_it_leaves(self):
        """A picture-in-picture picture has an ffmpeg to itself, and the same rule."""
        session = self._playing(self._progress(0, 60.0), fast=(0, 120.0))
        session.seen_video = True       # on the channel before this one
        clock = [1000.0]
        session.video._clock = lambda: clock[0]
        with mock.patch.object(feed, '_leave_for_a_picture') as leave:
            for _ in range(3):
                self.assertEqual(self._video(session, 0, 100_000), [], 'it lost no picture here')
                clock[0] += session.stall_timeout + 1
        leave.assert_called_with(session, None, mock.ANY)

    def test_a_still_picture_with_nothing_else_arriving_is_not_a_video_stop(self):
        """Without growth it is a silent stall, which the stall check owns."""
        session = self._playing(self._progress(1500, 60.0), fast=(0, 120.0))
        clock = [1000.0]
        receiver(session).video._clock = lambda: clock[0]
        self._video(session, 1500, 0)
        self._video(session, 1500, 0)
        clock[0] += session.stall_timeout + 1
        self.assertEqual(self._video(session, 1500, 0), [])

    def _exited(self, rc, content_seconds, ran_for, ratio=10.0):
        proc = mock.Mock()
        proc.poll.return_value = rc
        session = self._session(proc=proc)
        session.launched_mono = time.monotonic() - ran_for
        session.state = feed.STATE_STREAMING
        session.last_data_mono = time.monotonic()
        session.placeholder_ratio = ratio
        receiver(session).stderr_path = os.path.join(self.t._tmpdir, f'relay-{session.id}.stderr')
        with open(receiver(session).stderr_path, 'w') as fh:
            fh.write(self._progress(int(content_seconds * 30), content_seconds))
        session.ring.append(b'x' * 100)
        return session

    def test_the_offline_clip_drained_and_closed_cleanly_leaves_its_channel(self):
        session = self._exited(0, 600.0, 4.0)
        calls = self._died(session)
        self.assertEqual([c[0] for c in calls], [feed.REASON_PLACEHOLDER], calls)
        self.assertIn('600.0s of video arrived in 4.0s', calls[0][1])
        self.assertEqual(session.ring.size, 0, 'the rest of the clip is never sent on')

    def test_a_feed_that_errors_out_fast_is_an_ordinary_exit(self):
        """A live feed is killed or errors; only a clean EOF is the clip (dev/changelog/957)."""
        calls = self._died(self._exited(1, 600.0, 4.0))
        self.assertEqual([c[0] for c in calls], [feed.REASON_FFMPEG_EXITED], calls)

    def test_a_clean_exit_at_real_time_is_an_ordinary_exit(self):
        calls = self._died(self._exited(0, 60.0, 61.0))
        self.assertEqual([c[0] for c in calls], [feed.REASON_FFMPEG_EXITED], calls)

    def test_every_new_reason_reads_as_words_on_a_move(self):
        for reason, words in ((feed.REASON_TOO_FAST, 'ran faster than real time'),
                              (feed.REASON_VIDEO_STOPPED, 'lost its picture'),
                              (feed.REASON_NO_PICTURE, 'sent sound and no picture'),
                              (feed.REASON_PLACEHOLDER, '"channel offline" clip')):
            self.assertIn(words, feed.move_text('A', 'B', reason))
            self.assertIn(reason, feed.REASON_TEXT)

    def test_each_new_ffmpeg_gets_fresh_checks(self):
        session = self._session()
        session.fast_ratio, session.fast_window = 1.5, 120.0
        proc = subprocess.Popen(['true'], stdout=subprocess.PIPE)
        reader = feed._adopt(session, proc)
        reader.join(5)
        proc.wait(5)
        self.assertEqual((receiver(session).fast_delivery.ratio, receiver(session).fast_delivery.window_seconds),
                         (1.5, 120.0))
        self.assertEqual(receiver(session).video.threshold, session.stall_timeout)
        self.assertEqual(session.bytes_in, 0)


class PlayTimeByAccountTests(_FeedCase):
    """dev/changelog/1676: a play times each provider ffmpeg against the account it plays
    from, so Streamed to IPTV players credits each account its own part of a play."""

    def _session(self):
        session = feed.RelaySession(
            id=f'pt{id(self)}', feed_id=2, label='channel 1 (One)', client='10.0.0.2',
            group_id=None, channel_id=1, channel_name='One', account_id=self.account.id,
            ring=feed.Ring(feed.READ_CHUNK * 2, 0), started_mono=time.monotonic())
        with feed._lock:
            feed._sessions[session.id] = session
        return session

    def test_a_swapped_out_readers_end_leaves_the_next_ffmpegs_time_running(self):
        """The old ffmpeg's reader can drain after the next one was adopted: closing "whatever
        is running" there would cut the new account's time short."""
        session = self._session()
        old, new = object(), object()
        session._phase = (new, self.account.id, time.monotonic() - 2.0)
        with feed._lock:
            feed._close_phase_locked(session, old)
        self.assertIsNotNone(session._phase)
        self.assertEqual(session.account_seconds, {})
        with feed._lock:
            feed._close_phase_locked(session, new)
        self.assertIsNone(session._phase)
        self.assertAlmostEqual(session.account_seconds[self.account.id], 2.0, delta=0.5)

    def test_channelbins_own_clip_is_timed_against_no_account(self):
        """A waiting screen or Up next picture uses no provider connection: adopting its ffmpeg
        closes the provider ffmpeg's time and opens none."""
        session = self._session()
        session._phase = (object(), self.account.id, time.monotonic() - 3.0)
        proc = subprocess.Popen([sys.executable, '-c', 'pass'], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE)
        reader = feed._adopt(session, proc)
        self.assertIsNotNone(reader)
        reader.join(5)
        proc.wait(5)
        self.assertIsNone(session._phase)
        self.assertEqual(set(session.account_seconds), {self.account.id})
        self.assertAlmostEqual(session.account_seconds[self.account.id], 3.0, delta=0.5)

    def test_a_provider_ffmpeg_is_timed_until_its_pipe_ends(self):
        session = self._session()
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1.0)'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        reader = feed._adopt(session, proc, account_id=self.account.id)
        self.assertEqual(session._phase[1], self.account.id)
        reader.join(5)
        proc.wait(5)
        self.assertIsNone(session._phase)
        # From launch to the pipe's end: the sleep, plus an interpreter start a busy box slows.
        self.assertGreaterEqual(session.account_seconds[self.account.id], 0.9)
        self.assertLess(session.account_seconds[self.account.id], 5.0)

    def test_the_ended_plays_line_carries_the_split_with_the_running_part_closed(self):
        """_finish closes the ffmpeg still being timed before the play's line is written: its
        reader may outlive the join, or be the thread finishing it."""
        import json
        from app.database import OutputFeedPlay
        session = self._session()
        session._phase = (object(), self.account.id, time.monotonic() - 4.0)
        session.account_seconds = {999: 10.0}
        self.assertTrue(feed._finish(session, feed.REASON_CLIENT_GONE))

        def written():
            # The writer thread may already hold the line; flush whatever is still queued.
            feed.flush_play_log()
            return _fresh_count(lambda: OutputFeedPlay.query.filter_by(kind=feed.FEED_PLAY_ENDED)) == 1

        self.assertTrue(_wait(written, 5))
        db.session.expire_all()
        row = OutputFeedPlay.query.filter_by(kind=feed.FEED_PLAY_ENDED).one()
        split = json.loads(row.account_seconds)
        self.assertEqual(split['999'], 10.0)
        self.assertAlmostEqual(split[str(self.account.id)], 4.0, delta=0.5)


class LivePickPrefersAFreeAccountTests(_FeedCase):
    """dev/changelog/1642 (A1): a play's own pick of a group's member prefers one on an account
    with a connection free, as a recording's start does; a page asking what would play is told
    the member a recording would start on with every account free."""

    def setUp(self):
        super().setUp()
        self.other = make_account('Other', max_connections=1)
        self.a = make_channel(self.account, name='Feed a')
        self.b = make_channel(self.other, name='Feed b')
        self.a.health_score, self.b.health_score = 90.0, 50.0
        self.a.in_guide = self.b.in_guide = False
        self.group = make_group('Game feeds', members=[self.a, self.b])
        self.group.in_guide = True
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)

    def test_a_group_play_picks_the_member_on_the_free_account(self):
        play = feed.resolve_play(feed.feed_id_for_group(self.group.id))
        self.assertEqual(play.member.id, self.b.id)

    def test_a_play_does_not_count_its_own_seat_against_the_member_it_is_on(self):
        connlim.release(self.account.id, 'recording', 4242)
        self.assertTrue(connlim.try_acquire(self.account.id, 'viewer', 'v1'))
        self.addCleanup(connlim.release, self.account.id, 'viewer', 'v1')
        play = feed.resolve_play(feed.feed_id_for_group(self.group.id), viewer_id='v1')
        self.assertEqual(play.member.id, self.a.id)
        self.assertEqual(feed.resolve_play(feed.feed_id_for_group(self.group.id)).member.id, self.b.id)

    def test_a_sports_plays_group_source_prefers_the_free_account_and_a_page_does_not(self):
        from types import SimpleNamespace
        source = SimpleNamespace(channel_id=self.a.id, group_id=self.group.id)
        self.assertEqual(feed._sports_member([source], set(), None, frozenset(), live=True)[0].id,
                         self.b.id)
        self.assertEqual(feed.sports_member_now([source], set(), None)[0].id, self.a.id)

    def test_the_guide_rows_member_is_not_moved_by_who_is_connected(self):
        from app.channel_groups import serving_member
        self.assertEqual(serving_member(self.group).member.id, self.a.id)


class PlainChannelCopyPickTests(_FeedCase):
    """A plain channel's play takes another row of the same provider stream when its own account
    cannot take it (output_feed._channel_play, dev/changelog/1876): the channel itself first, a
    copy only for want of a seat, and the copies narrowed before a seat is asked about."""

    def setUp(self):
        super().setUp()
        self.second = make_account('Second', max_connections=1)
        self.third = make_account('Third', max_connections=1)
        self.ch = make_channel(self.account, name='HBO', in_guide=True)
        self.copy = make_channel(self.second, name='HBO')
        self.copy3 = make_channel(self.third, name='HBO')
        # The channel shows as its lead carrier, the best-scored row: Acct's here.
        self.ch.health_score = 90.0
        self.copy.health_score, self.copy3.health_score = 80.0, 60.0
        one_stream(self.ch, self.copy, self.copy3)
        db.session.commit()
        self.feed_id = feed.feed_id_of(self.ch)

    def _fill(self, account, holder=4242):
        self.assertTrue(connlim.try_acquire(account.id, 'recording', holder))
        self.addCleanup(connlim.release, account.id, 'recording', holder)

    def test_the_channel_itself_plays_while_its_account_has_a_seat(self):
        play = feed.resolve_play(self.feed_id)
        self.assertEqual(play.member.id, self.ch.id)
        self.assertTrue(play.copies)
        self.assertEqual(play.copy_why, '')

    def test_a_full_account_sends_the_play_to_the_best_copy_and_says_why(self):
        self._fill(self.account)
        play = feed.resolve_play(self.feed_id)
        self.assertEqual(play.member.id, self.copy.id, 'the better-scored copy with a seat free')
        self.assertEqual(play.copy_why,
                         'Started on the copy of "HBO" on Second: Acct had no connection free.')
        self.assertEqual(play.feed_id, self.feed_id)
        self.assertEqual(play.label, f'channel {self.ch.id} (HBO)', 'the play is still that channel')

    def test_a_copy_on_a_full_account_is_passed_over_for_one_with_a_seat(self):
        self._fill(self.account)
        self._fill(self.second, 4243)
        self.assertEqual(feed.resolve_play(self.feed_id).member.id, self.copy3.id)

    def test_with_no_seat_anywhere_the_channel_itself_is_named(self):
        for n, account in enumerate((self.account, self.second, self.third)):
            self._fill(account, 4242 + n)
        play = feed.resolve_play(self.feed_id)
        self.assertEqual(play.member.id, self.ch.id, 'the refusal then names its own account')
        self.assertEqual(play.copy_why, '')

    def test_a_blocked_account_is_never_a_copy_and_sends_the_channel_to_one(self):
        from app.account_blocks import add_account_block
        add_account_block(self.second.id, None)
        self._fill(self.account)
        self.assertEqual(feed.resolve_play(self.feed_id).member.id, self.copy3.id)
        connlim.release(self.account.id, 'recording', 4242)
        add_account_block(self.account.id, None)
        play = feed.resolve_play(self.feed_id)
        self.assertEqual(play.member.id, self.copy3.id)
        self.assertIn('Acct is blocked right now.', play.copy_why)

    def test_the_outputs_account_list_narrows_the_copies(self):
        self.t.sandbox_config(_feed_cfg(accounts=[self.account.id, self.third.id]))
        self._fill(self.account)
        self.assertEqual(feed.resolve_play(self.feed_id).member.id, self.copy3.id)

    def test_a_logins_own_accounts_narrow_the_copies(self):
        self._fill(self.account)
        own = feed.LoginAccounts({self.account.id, self.third.id})
        self.assertEqual(feed.resolve_play(self.feed_id, accounts=own).member.id, self.copy3.id)

    def test_a_channel_whose_own_account_is_left_out_plays_from_an_account_that_is_not(self):
        """A plain channel is its provider channel, so a login that has another account
        carrying it gets it from there, and the play says why (dev/changelog/2036)."""
        own = feed.LoginAccounts({self.second.id})
        play = feed.resolve_play(self.feed_id, accounts=own)
        self.assertEqual(play.member.id, self.copy.id)
        self.assertEqual(play.copy_why, 'Started on the copy of "HBO" on Second: Acct is not one of '
                                        "this IPTV output login's own accounts.")

    def _left_out(self, **kw):
        """What a walk's re-ask keeps of the rows the pick left out (dev/changelog/2362)."""
        rows = {}
        token = feed._left_out_rows.set(rows)
        try:
            feed.resolve_play(self.feed_id, **kw)
        finally:
            feed._left_out_rows.reset(token)
        return {row.id: why for row, why in rows.values()}

    def test_a_walk_keeps_the_copies_left_out_for_a_block(self):
        from app.account_blocks import add_account_block
        add_account_block(self.second.id, None)
        self.assertEqual(self._left_out(), {self.copy.id: feed._DROP_BLOCKED})

    def test_a_blocked_channel_passed_over_for_a_copy_is_kept_and_one_that_is_the_pick_is_not(self):
        from app.account_blocks import add_account_block
        add_account_block(self.account.id, None)
        self.assertEqual(self._left_out(), {self.ch.id: feed._DROP_BLOCKED},
                         'it plays the copy on Second, and says the block passed HBO over')
        add_account_block(self.second.id, None)
        add_account_block(self.third.id, None)
        left = self._left_out()
        self.assertNotIn(self.ch.id, left, 'with no copy to use the channel itself is the pick, '
                                           'and a pick is not also named as passed over')
        self.assertEqual(set(left), {self.copy.id, self.copy3.id})

    def test_a_walk_keeps_the_rows_left_out_for_the_logins_own_accounts(self):
        own = feed.LoginAccounts({self.second.id})
        self.assertEqual(self._left_out(accounts=own),
                         {self.ch.id: feed._DROP_LOGIN, self.copy3.id: feed._DROP_LOGIN})

    def test_a_walk_keeps_nothing_for_the_outputs_own_list(self):
        self.t.sandbox_config(_feed_cfg(accounts=[self.account.id, self.third.id]))
        self.assertEqual(self._left_out(), {})

    def test_a_channel_no_allowed_account_carries_is_refused(self):
        outside = make_account('Outside')
        play = feed.resolve_play(self.feed_id, accounts=feed.LoginAccounts({outside.id}))
        self.assertIsNone(play.member)
        self.assertTrue(play.own_accounts)

    def test_a_copy_the_provider_stopped_listing_is_not_used(self):
        self.copy.last_seen_at = datetime.utcnow() - timedelta(days=30)
        self.second.last_sync_at = datetime.utcnow()
        db.session.commit()
        self._fill(self.account)
        self.assertEqual(feed.resolve_play(self.feed_id).member.id, self.copy3.id)

    def test_a_hidden_copy_still_plays(self):
        self.copy.hidden = True
        db.session.commit()
        self._fill(self.account)
        self.assertEqual(feed.resolve_play(self.feed_id).member.id, self.copy.id)

    def test_what_failed_is_left_out_and_the_end_says_every_copy_failed(self):
        play = feed.resolve_play(self.feed_id, exclude_ids=frozenset({self.ch.id}))
        self.assertEqual(play.member.id, self.copy.id)
        self.assertEqual(play.copy_why, '', 'a failover says its own reason')
        play = feed.resolve_play(self.feed_id, exclude_ids=frozenset(
            {self.ch.id, self.copy.id, self.copy3.id}))
        self.assertIsNone(play.member)
        self.assertEqual(play.why_none, 'it and every other copy of its stream already failed this play')

    def test_a_channel_in_no_cluster_is_asked_nothing_more(self):
        alone = make_channel(self.account, name='Alone', in_guide=True)
        db.session.commit()
        self._fill(self.account)
        play = feed.resolve_play(feed.feed_id_of(alone))
        self.assertEqual(play.member.id, alone.id)
        self.assertFalse(play.copies)
        play = feed.resolve_play(feed.feed_id_of(alone), exclude_ids=frozenset({alone.id}))
        self.assertEqual(play.why_none, 'it already failed this play')

    def test_a_dynamic_categorys_channel_takes_a_copy_the_same_way(self):
        """A dynamic member is a provider channel shown as its lead carrier, the copy the fold
        keeps: the better-scored row on Second here (dev/changelog/2036)."""
        from app.database import (DYNAMIC_IN, OUTPUT_CATEGORY_MADE, ChannelCollection, OutputCategory,
                                  OutputDynamicCategory, OutputDynamicMember, ProviderChannel)
        from app import channel_answers
        channel_answers.take_guide_row(self.ch)
        self.ch.health_score = 10.0
        cat = OutputCategory(origin=OUTPUT_CATEGORY_MADE, name='Movies')
        db.session.add(cat)
        db.session.flush()
        held = ChannelCollection(name='Movies', created_at=datetime.utcnow())
        db.session.add(held)
        db.session.flush()
        db.session.add(OutputDynamicCategory(category_id=cat.id, collection_id=held.id))
        member = OutputDynamicMember(collection_id=held.id, provider_channel_id=self.ch.provider_channel_id,
                                     state=DYNAMIC_IN)
        db.session.add(member)
        db.session.commit()
        lead = db.session.get(ProviderChannel, self.ch.provider_channel_id).lead_channel_id
        self.assertEqual(lead, self.copy.id, 'the premise: the fold keeps the better-scored copy')
        feed_id = feed.feed_id_for_dynamic(member.id)
        self.assertEqual(feed.resolve_play(feed_id).member.id, self.copy.id)
        self._fill(self.second)
        play = feed.resolve_play(feed_id)
        self.assertEqual(play.member.id, self.copy3.id, 'the next best copy with a seat free')
        self.assertIn('on Third: Second had no connection free', play.copy_why)


class PlainChannelCopyRedirectTests(_FeedCase):
    FEED = _feed_cfg(mode='redirect')

    def test_a_redirect_goes_to_the_copy_and_its_line_says_why(self):
        from app.database import OutputFeedPlay
        second = make_account('Second', max_connections=1)
        ch = make_channel(self.account, name='HBO', in_guide=True)
        copy = make_channel(second, name='HBO')
        one_stream(ch, copy)
        db.session.commit()
        url = f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts'
        self.assertEqual(self.client.get(url).headers['Location'], ch.stream_url)
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers['Location'], copy.stream_url)
        last = feed.recent_redirects()[0]
        self.assertEqual((last['channel_id'], last['account_id']), (copy.id, second.id))
        feed.flush_play_log()
        db.session.remove()
        line = OutputFeedPlay.query.filter_by(channel_id=last["channel_id"]).one()
        self.assertEqual(line.message,
                         'Started on the copy of "HBO" on Second: Acct had no connection free.')


class ReasonVocabularyTests(unittest.TestCase):
    def test_every_reason_has_user_facing_text(self):
        reasons = {v for k, v in vars(feed).items() if k.startswith('REASON_') and k != 'REASON_TEXT'}
        self.assertEqual(reasons, set(feed.REASON_TEXT))
        for text in feed.REASON_TEXT.values():
            self.assertTrue(text.strip())


def _build_clips(d):
    for name, size in (('a.ts', '192x108'), ('b.ts', '256x144')):
        subprocess.run(
            ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc=size={size}:rate=30',
             '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '40',
             '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '30', '-pix_fmt', 'yuv420p',
             '-c:a', 'aac', '-f', 'mpegts', os.path.join(d, name)],
            check=True, timeout=180)


@unittest.skipUnless(_HAVE_FFMPEG, 'ffmpeg not available')
class _Relay(_FeedCase):
    @classmethod
    def setUpClass(cls):
        cls.clips = clips.shared('output-feed-relay', _build_clips)

    def setUp(self):
        super().setUp()
        self.open = []
        self.addCleanup(self._close_all)
        # Every live check reads the monotonic clock, never the tick count, so a faster reaper
        # only notices sooner: a test waiting on a verdict stops waiting out half a second per
        # step (dev/changelog/1906).
        patcher = mock.patch.object(feed, '_REAP_INTERVAL', 0.1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _close_all(self):
        for resp in self.open:
            try:
                resp.close()
            except Exception:  # noqa: BLE001 - a response already closed by the test
                pass

    def _clip_channel(self, name, clip='a.ts', account=None):
        ch = make_channel(account or self.account, name=name, pace_realtime=True)
        ch.stream_url = os.path.join(self.clips, clip)
        db.session.flush()
        return ch

    def _play(self, feed_id, expect=200):
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed_id}.ts')
        self.assertEqual(resp.status_code, expect, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        if expect == 200:
            self.open.append(resp)
        return resp

    def _session(self):
        live = feed.live_sessions()
        self.assertEqual(len(live), 1, live)
        return live[0]

    @staticmethod
    def _read(resp, n=1):
        it = iter(resp.response)
        return [next(it) for _ in range(n)]

    def _clean_events(self, channel_id, wait=10):
        """The channel's clean-play observations, once the spool thread has queued its credit."""
        from app.database import CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION, ChannelEvent

        def written():
            feed.flush_play_log()
            db.session.remove()
            return ChannelEvent.query.filter_by(
                channel_id=channel_id, event_type=CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION).all()
        _wait(lambda: bool(written()), wait)
        return written()


class RelayLifecycleTests(_Relay):
    def test_bytes_reach_the_tv_and_closing_releases_everything(self):
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self.assertEqual(resp.mimetype, 'video/mp2t')
        session = self._session()
        self.assertEqual(connlim._holders.get(self.account.id), [seat_holder(session)])
        chunks = self._read(resp, 3)
        self.assertTrue(all(len(c) for c in chunks))
        self.assertEqual(chunks[0][0], 0x47, 'a TS sync byte leads the first chunk')
        self.assertEqual(session.state, feed.STATE_STREAMING)
        self.assertTrue(os.path.exists(receiver(session).stderr_path))
        proc = receiver(session).proc
        resp.close()
        self.assertTrue(_wait(lambda: not session.live, 5))
        self.assertEqual(session.reason, feed.REASON_CLIENT_GONE)
        self.assertIsNotNone(proc.poll(), 'ffmpeg must be dead once the IPTV player is gone')
        self.assertEqual(connlim._holders.get(self.account.id, []), [])
        self.assertFalse(os.path.exists(receiver(session).stderr_path))
        self.assertEqual(session.ring.size, 0)
        self.assertGreater(session.bytes_sent, 0)

    def test_a_first_play_whose_connection_ended_as_it_came_is_not_left_live(self):
        """dev/docs/BUGS.md 2026-12-27: the connection a tune-in had opened ended before the play
        was on it (its ffmpeg died, or a recording took the seat), and the play was left live
        with no ffmpeg and no connection, which the reaper skips: counted in "IPTV players at
        once" and shown in Watching now until someone stopped it."""
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        db.session.commit()
        real = feed._attach

        def attach(session, conn, member, opened):
            feed._finish(conn, feed.REASON_NO_DATA)
            return real(session, conn, member, opened)

        with mock.patch.object(feed, '_attach', side_effect=attach):
            resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts')
        self.assertNotEqual(resp.status_code, 200)
        with feed._lock:
            stranded = [s.label for s in feed._sessions.values() if s.live]
        self.assertEqual(stranded, [])
        self.assertEqual(connlim._holders.get(self.account.id, []), [])

    def test_the_stream_route_answers_404_for_an_id_the_feed_does_not_serve(self):
        ch = self._clip_channel('Off guide')
        db.session.commit()
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(feed.live_sessions(), [])

    def test_refused_at_the_connection_limit_naming_the_holder(self):
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        resp = self._play(feed.feed_id_of(ch), expect=409)
        self.assertIn('a recording', resp.get_json()['error'])
        self.assertEqual(feed.live_sessions(), [])
        alert = Alert.query.filter_by(alert_type='VIEWER_REFUSED').one()
        self.assertIn('a recording', alert.body)

    def test_the_viewer_cap_refuses_the_next_tv_once_per_condition(self):
        self.t.sandbox_config(_feed_cfg(max_viewers=1))
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        other = make_account('Other', max_connections=1)
        ch2 = self._clip_channel('Second', account=other)
        ch2.in_guide = True
        db.session.commit()
        self._play(feed.feed_id_of(ch))
        from unittest import mock
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0.3):
            for _ in range(2):
                asked = time.monotonic()
                resp = self._play(feed.feed_id_of(ch2), expect=503)
                self.assertIn('as many IPTV players as it allows at once (1)',
                              resp.get_json()['error'])
                self.assertIn('"IPTV players at once"', resp.get_json()['error'])
                self.assertGreaterEqual(time.monotonic() - asked, 0.3,
                                        'refused only after the wait for a channel change')
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_REFUSED').count(), 1)
        self.assertEqual(len(feed.live_sessions()), 1)

    def _change_channel(self, first, second):
        """Play `first`, ask for `second` while it is still live, and close `first` half a
        second later: the order an IPTV player changes channel in. Returns the old session."""
        old_resp = self._play(feed.feed_id_of(first))
        old = self._session()
        self._read(old_resp)
        closer = threading.Timer(0.5, old_resp.close)
        closer.start()
        self.addCleanup(closer.cancel)
        asked = time.monotonic()
        self._play(feed.feed_id_of(second))
        waited = time.monotonic() - asked
        self.assertGreaterEqual(waited, 0.4, 'the new play can only have started after the old one ended')
        self.assertLess(waited, feed.SWITCH_GRACE_SECONDS)
        return old

    def _assert_changed_without_a_refusal(self, old, second):
        # _finish releases the seat before it marks the session STOPPED, so the new play can
        # start while the old body's thread is still between the two; its teardown lock is
        # held across both (dev/docs/BUGS.md 2026-11-18 @ 09:25:19 AM).
        with old._teardown_lock:
            pass
        self.assertEqual((old.live, old.reason), (False, feed.REASON_CLIENT_GONE))
        new = self._session()
        self.assertEqual(new.channel_id, second.id)
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_REFUSED').count(), 0)
        self.assertEqual(feed.recent_refused(), [])

    def test_a_channel_change_at_the_viewer_cap_waits_for_the_old_play_and_is_not_refused(self):
        """dev/docs/BUGS.md 2026-11-12: the player asks for the new channel before the old
        connection is seen to close, and at a cap of 1 every change of channel was refused
        three or four times first."""
        self.t.sandbox_config(_feed_cfg(max_viewers=1))
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        other = make_account('Other', max_connections=1)
        ch2 = self._clip_channel('Second', account=other)
        ch2.in_guide = True
        db.session.commit()
        old = self._change_channel(ch, ch2)
        self._assert_changed_without_a_refusal(old, ch2)

    def test_a_channel_change_on_a_one_connection_account_waits_for_the_seat(self):
        """The same race one step later: under the viewer cap, with both channels on an
        account that allows one connection, the old play still holds the seat."""
        self.t.sandbox_config(_feed_cfg(max_viewers=3))
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        ch2 = self._clip_channel('Second')
        ch2.in_guide = True
        db.session.commit()
        old = self._change_channel(ch, ch2)
        self._assert_changed_without_a_refusal(old, ch2)
        self.assertEqual(connlim._holders.get(self.account.id), [seat_holder(self._session())])

    def test_a_recording_preempts_the_viewer_and_both_surfaces_say_so(self):
        from app.recorder import _try_acquire_slot_with_preemption
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=ch.id)
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        proc = receiver(session).proc
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)
        self.assertFalse(session.live)
        self.assertEqual(session.reason, feed.REASON_PREEMPTED)
        self.assertIn('recording', session.reason_text())
        self.assertIsNotNone(proc.poll())
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec.id)])
        alert = Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').one()
        self.assertIn('The big game', alert.title)
        self.assertEqual(alert.recording_id, rec.id)
        event = RecordingEvent.query.filter_by(recording_id=rec.id, event_type=DIAGNOSTICS).one()
        self.assertIn('viewer_preempted', event.extra_data)
        self.assertIn('Paced', event.detail)
        # The body ends on its next turn rather than hanging on a dead ring.
        with self.assertRaises(StopIteration):
            it = iter(resp.response)
            while True:
                next(it)

    def test_preempted_inside_the_launch_window_never_runs_seatless(self):
        from unittest import mock
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        rec = make_recording(status='SCHEDULED', name='Window', channel_id=ch.id)
        db.session.commit()
        real_popen = subprocess.Popen
        launched = []

        def popen_then_preempt(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            launched.append(proc)
            connlim.preempt_viewers_for_slot(self.account.id)
            feed.preempt_for_account(self.t.app, self.account.id, rec.id)
            return proc

        with mock.patch('app.output_feed.subprocess.Popen', side_effect=popen_then_preempt):
            resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts')
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(feed.live_sessions(), [])
        ended = feed.recent_ended()
        self.assertEqual(ended[0].reason, feed.REASON_PREEMPTED)
        # The ffmpeg that launched on the stripped seat was never adopted and is dead.
        self.assertIsNone(ended[0].proc)
        self.assertEqual(len(launched), 1)
        self.assertIsNotNone(launched[0].poll())
        self.assertFalse(os.path.exists(ended[0].stderr_path))
        feed.flush_play_log()
        db.session.expire_all()
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').count(), 1)

    def test_a_tv_that_stops_reading_is_cut_as_idle(self):
        self.t.sandbox_config(_feed_cfg(idle_seconds=1))
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertTrue(_wait(lambda: not session.live, 10))
        self.assertEqual(session.reason, feed.REASON_IDLE)
        self.assertEqual(connlim._holders.get(self.account.id, []), [])

    def test_ffmpeg_ending_on_its_own_is_named_with_its_exit_code(self):
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: not session.live, 10))
        self.assertEqual(session.reason, feed.REASON_FFMPEG_EXITED)
        self.assertIn('exited with code', session.detail)

    def test_a_source_ffmpeg_cannot_open_is_named_from_its_stderr(self):
        ch = self._clip_channel('Broken')
        ch.in_guide = True
        ch.stream_url = os.path.join(self.clips, 'missing.ts')
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        # ffmpeg dies at open, so the reaper may have ended the session before this reads it.
        self.assertTrue(_wait(lambda: feed.recent_ended(), 10))
        session = feed.recent_ended()[0]
        self.assertEqual(session.reason, feed.REASON_FFMPEG_EXITED)
        self.assertIn('missing.ts', session.detail)
        resp.close()

    def test_shutdown_and_disabling_kill_the_live_viewer_by_name(self):
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.client.post('/api/settings/field',
                         json={'path': 'integrations.output_feed.enabled', 'value': False})
        self.assertFalse(session.live)
        self.assertEqual(session.reason, feed.REASON_DISABLED)
        self.t.sandbox_config(FEED_ON)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        proc = receiver(session).proc
        feed.kill_all_viewers()
        self.assertFalse(session.live)
        self.assertEqual(session.reason, feed.REASON_SHUTDOWN)
        self.assertIsNotNone(proc.poll())


class PlainChannelCopyRelayTests(_Relay):
    """A plain channel's play on the relay, where another row of its provider stream can stand
    in (dev/changelog/1876): a tune-in with its account full starts on the copy, a dead channel
    moves to it, and a recording taking its connection moves it there."""

    def _pair(self):
        second = make_account('Second', max_connections=1)
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        ch.in_guide = True
        one_stream(ch, copy)
        db.session.commit()
        return second, ch, copy

    def test_a_tune_in_with_the_account_full_plays_the_copy_and_notes_it(self):
        second, ch, copy = self._pair()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual((session.channel_id, session.account_id), (copy.id, second.id))
        self.assertEqual(session.feed_id, feed.feed_id_of(ch))
        self.assertEqual(connlim._holders.get(second.id), [seat_holder(session)])
        self.assertEqual(feed.play_notes(session),
                         'Started on the copy of "HBO" on Second: Acct had no connection free.')

    def test_a_dead_channel_moves_to_its_copy_in_the_same_response(self):
        second, ch, copy = self._pair()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, ch.id)
        self.assertTrue(session.fails_over)
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        self.assertTrue(session.live)
        self.assertEqual((session.channel_id, session.account_id), (copy.id, second.id))
        self.assertEqual(connlim._holders.get(self.account.id, []), [])
        self.assertIn('so it moved to that copy, on Second.', feed.play_notes(session))
        before = session.bytes_sent
        self._read(resp, 2)
        self.assertGreater(session.bytes_sent, before)

    def test_when_its_copy_dies_the_same_way_the_play_ends_with_the_stream_down(self):
        """dev/changelog/1894: a second death nobody can place, on another account, says the
        stream itself is down, and the play ends there - never walking a third account."""
        second, ch, copy = self._pair()
        third = make_account('Third', max_connections=1)
        copy3 = self._clip_channel('HBO', clip='b.ts', account=third)
        one_stream(ch, copy3)
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        self.assertTrue(_wait(lambda: receiver(session).proc is not None and session.state == feed.STATE_STREAMING, 15))
        moved_to = session.channel_id
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: not session.live, 15), session.to_dict())
        self.assertEqual(len(session.failovers), 1, 'one copy, never a third account')
        self.assertIn(moved_to, {copy.id, copy3.id})
        self.assertEqual(session.reason, feed.REASON_NO_MEMBER)
        self.assertIn('the stream itself is down', session.detail)
        self.assertIn('so the stream itself is down and not either account', feed.play_notes(session))
        self.assertEqual(connlim._holders.get(second.id, []), [])
        self.assertEqual(connlim._holders.get(third.id, []), [])

    def test_a_death_with_the_copy_out_of_seats_ends_as_the_channel_alone_would(self):
        second, ch, copy = self._pair()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertTrue(connlim.try_acquire(second.id, 'recording', 4242))
        self.addCleanup(connlim.release, second.id, 'recording', 4242)
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: not session.live, 15), session.to_dict())
        self.assertEqual(session.reason, feed.REASON_FFMPEG_EXITED,
                         'a copy that never played did not fail')
        self.assertIn('no other copy of its stream was on an account with a connection free',
                      session.detail)
        self.assertNotIn('already failed', session.detail)
        self.assertEqual(Alert.query.filter_by(alert_type='FEED_NO_MEMBER').count(), 0)
        self.assertEqual(connlim._holders.get(self.account.id, []), [])

    def test_a_copy_plays_words_its_moves_for_copies_never_for_a_group(self):
        second, ch, copy = self._pair()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertTrue(session.copies)
        session.reason = feed.REASON_NO_MEMBER
        self.assertNotIn('group', session.reason_text())
        self.assertIn("no other account's copy of it could be used", session.reason_text())
        session.reason = ''

    def test_a_channel_with_no_copy_still_ends_on_its_own_reason(self):
        ch = self._clip_channel('Alone')
        ch.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertFalse(session.fails_over)
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: not session.live, 15), session.to_dict())
        self.assertEqual(session.reason, feed.REASON_FFMPEG_EXITED)

    def test_a_recording_taking_the_connection_moves_the_play_to_the_copy(self):
        second, ch, copy = self._pair()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        rec = make_recording(status='SCHEDULED', name='Taker', channel_id=ch.id)
        db.session.commit()
        from app.recorder import _try_acquire_slot_with_preemption
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        self.assertTrue(session.live)
        self.assertEqual((session.channel_id, session.account_id), (copy.id, second.id))
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec.id)])
        self.assertEqual(session.failovers[-1][2], feed.REASON_MOVED_FOR_RECORDING)


class RelayFailoverTests(_Relay):
    def _group(self, *clip_names):
        members = [self._clip_channel(f'Feed {n}', clip=n) for n in clip_names]
        group = make_group('Game feeds', members=members)
        db.session.commit()
        return group, members

    def test_a_dead_member_is_replaced_inside_the_same_response(self):
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        first_proc = receiver(session).proc
        first_proc.kill()
        # The failover record is written after the new member's launch, so it is what says
        # the switch is complete - channel_id alone moves a moment earlier.
        self.assertTrue(_wait(lambda: bool(session.failovers) and session.channel_id == b.id, 15),
                        session)
        self.assertTrue(session.live)
        self.assertEqual(session.account_id, other.id)
        self.assertEqual(connlim._holders.get(other.id), [seat_holder(session)])
        self.assertEqual(connlim._holders.get(self.account.id, []), [])
        self.assertEqual([f[:2] for f in session.failovers], [('Feed a', 'Feed b')])
        # Bytes keep flowing from the new member on the same response.
        before = session.bytes_sent
        self._read(resp, 2)
        self.assertGreater(session.bytes_sent, before)
        # Written after the move is recorded on the session, by the play's own thread.
        self.assertTrue(_wait(lambda: _fresh_count(lambda: ChannelGroupEvent.query.filter_by(
            group_id=group.id, event_type=GROUP_VIEWER_FAILOVER)) == 1, 5))
        event = ChannelGroupEvent.query.filter_by(group_id=group.id,
                                                  event_type=GROUP_VIEWER_FAILOVER).one()
        self.assertEqual(event.channel_id, b.id)
        self.assertIn('"Feed a"', event.detail)
        self.assertIn('"Feed b"', event.detail)
        self.assertEqual(session.failed_ids, {a.id})

    def test_a_group_tune_in_tries_the_next_member_when_the_best_ones_account_is_full(self):
        """dev/docs/BUGS.md 2026-11-16 (the tune-in walk): a group's play was refused 409 on the
        best member's account with a member on another account free. The pick prefers the free
        account itself since dev/changelog/1642, so the walk is what catches the account that
        filled between the pick and the seat: the pick here is told nothing about seats."""
        from unittest import mock
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        with mock.patch.object(feed, '_viewer_standing', return_value={}):
            resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, b.id)
        self.assertEqual(session.account_id, other.id)
        self.assertEqual(connlim._holders.get(other.id), [seat_holder(session)])
        self.assertEqual(session.failovers, [], 'starting lower down is not a move')
        self.assertIn('Started on "Feed b"', feed.play_notes(session))
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_REFUSED').count(), 0)

    def test_a_walked_play_is_not_ended_for_a_recording_on_the_account_it_left(self):
        """A recording starting on the best member's account while the play waits there flags
        every seatless play on that account as preempted (preempt_for_account). The play then
        starts on another account, where nothing asked for its seat."""
        from unittest import mock
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)

        take_seat = feed._take_seat

        def refused_and_flagged(session, member, first, deadline=0.0):
            if session.internal:
                # The connection the play opens on the other account keeps the seat it was given.
                return take_seat(session, member, first, deadline)
            session.preempted, session.preempted_by = True, 4242
            return False

        with mock.patch.object(feed, '_take_seat', refused_and_flagged), \
                mock.patch.object(feed, '_viewer_standing', return_value={}):
            resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual((session.channel_id, session.preempted), (b.id, False))

    def _two_account_group(self):
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=a.id)
        db.session.commit()
        return other, a, b, group, rec

    def _cut_between_channels(self, group, rec):
        """A play of `group` whose channel dies, and a recording taking the account's seat as the
        failover asks for the next channel's."""
        from app.recorder import _try_acquire_slot_with_preemption
        self._read(self._play(feed.feed_id_for_group(group.id)), 1)
        session = self._session()
        take_seat, taken = feed._take_seat, []

        def a_recording_first(s, member, first, deadline=0.0):
            if s is session and not taken:
                taken.append(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
                self.assertTrue(s.preempted)
                self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').count(), 0,
                                 'nothing is said before it is known what became of the play')
            return take_seat(s, member, first, deadline)
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)
        with mock.patch.object(feed, '_take_seat', a_recording_first):
            receiver(session).proc.kill()
            self.assertTrue(_wait(lambda: not session.live or session.failovers, 15))
        self.assertEqual(taken, [True])
        feed.flush_play_log()
        db.session.expire_all()
        note, = RecordingEvent.query.filter_by(recording_id=rec.id, event_type=DIAGNOSTICS).all()
        return session, note, Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').all()

    def test_a_seat_lost_between_channels_does_not_end_a_play_going_to_another_account(self):
        """dev/docs/BUGS.md 2026-12-28 (a play between channels): the flag a recording left on the
        play for its old account's seat ended it on the new account's, with a wrong alert."""
        other, a, b, group, rec = self._two_account_group()
        session, note, alerts = self._cut_between_channels(group, rec)
        self.assertTrue(session.live, session.detail)
        self.assertEqual((session.channel_id, session.preempted), (b.id, False))
        self.assertEqual(connlim._holders.get(other.id), [seat_holder(session)])
        self.assertEqual(alerts, [])
        self.assertIn('(channel "Feed a")', note.detail)
        self.assertIn('The play moved to "Feed b" on Other.', note.detail)

    def test_a_seat_lost_between_channels_of_one_account_ends_the_play_and_says_so(self):
        """The same account's: the flag stays, so the play never takes the connection back, and the
        alert is raised where the play ends."""
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts')
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=a.id)
        db.session.commit()
        session, note, alerts = self._cut_between_channels(group, rec)
        self.assertEqual(session.reason, feed.REASON_NO_MEMBER)
        self.assertEqual([x.recording_id for x in alerts], [rec.id])
        self.assertNotIn('moved to', note.detail)
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec.id)])

    def test_a_group_tune_in_starts_on_the_member_whose_account_is_free(self):
        """dev/changelog/1642 (A1): the pick itself prefers a member on an account with a
        connection free, as a recording's start does, so the play starts there without being
        refused a seat first."""
        from unittest import mock
        other, a, b, group, _rec = self._two_account_group()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        with mock.patch.object(feed, '_seat_for', wraps=feed._seat_for) as walk:
            resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual((session.channel_id, session.account_id), (b.id, other.id))
        walk.assert_not_called()
        self.assertEqual(feed.play_notes(session), '', 'no seat was refused on the way')

    def _preempt(self, rec):
        from app.recorder import _try_acquire_slot_with_preemption
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)

    def test_a_recording_moves_a_group_play_to_a_member_on_a_free_account(self):
        """dev/changelog/1642 (A3): the recording takes the connection, and the play moves to
        the group's member on the idle account in the same response instead of ending, saying
        why on the play, the group's timeline and the recording's."""
        other, a, b, group, rec = self._two_account_group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        old_proc = receiver(session).proc
        self._preempt(rec)
        self.assertIsNotNone(old_proc.poll(), 'the old connection is closed before the recording connects')
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session)
        self.assertTrue(session.live)
        self.assertEqual((session.channel_id, session.account_id), (b.id, other.id))
        self.assertEqual(connlim._holders.get(other.id), [seat_holder(session)])
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec.id)])
        self.assertEqual(session.failovers, [('Feed a', 'Feed b', feed.REASON_MOVED_FOR_RECORDING,
                                              self.account.name, other.name)])
        self.assertIn('a recording needed the connection', feed.move_text(*session.failovers[0]))
        before = session.bytes_sent
        self._read(resp, 2)
        self.assertGreater(session.bytes_sent, before)
        self.assertTrue(_wait(lambda: _fresh_count(lambda: RecordingEvent.query.filter_by(
            recording_id=rec.id, event_type=DIAGNOSTICS)) == 1, 5))
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').count(), 0,
                         'the play kept playing')
        event = RecordingEvent.query.filter_by(recording_id=rec.id, event_type=DIAGNOSTICS).one()
        self.assertIn('moved to "Feed b"', event.detail)
        group_event = ChannelGroupEvent.query.filter_by(group_id=group.id,
                                                        event_type=GROUP_VIEWER_FAILOVER).one()
        self.assertIn('needed the connection', group_event.detail)
        self.assertEqual(group_event.channel_id, b.id)

    def test_a_recordings_move_credits_the_channel_it_left_once(self):
        """dev/changelog/1841: a recording needing the connection says nothing against the
        feed, so the channel the play moved off earns its time, once."""
        other, a, b, group, rec = self._two_account_group()
        a_id = a.id
        with mock.patch.object(feed, 'PLAY_CREDIT_MIN_SECONDS', 0):
            resp = self._play(feed.feed_id_for_group(group.id))
            self._read(resp, 1)
            session = self._session()
            self._preempt(rec)
            self.assertTrue(_wait(lambda: bool(session.failovers), 15), session)
            events = self._clean_events(a_id)
        self.assertEqual(len(events), 1)
        self.assertIn('watched this channel through the IPTV output', events[0].detail)

    def test_a_moved_play_credits_each_account_its_own_part(self):
        """dev/changelog/1676: a play's log row kept only the account it ended on, so the time
        it spent on the first account would have gone to the second. Each ffmpeg's run is
        credited to its own account, and the parts add up to no more than the play."""
        import json
        from app.database import OutputFeedPlay
        other, a, b, group, rec = self._two_account_group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 3)
        session = self._session()
        # A second on each account: ffmpeg's opening burst can deliver the first chunks in
        # milliseconds, and a part that short rounds to 0.0 on the play's line.
        time.sleep(1.0)
        self._preempt(rec)
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session)
        self._read(resp, 3)
        time.sleep(1.0)
        resp.close()
        self.assertTrue(_wait(lambda: not session.live, 5))

        def written():
            # The writer thread may already hold the line; flush whatever is still queued.
            feed.flush_play_log()
            return _fresh_count(lambda: OutputFeedPlay.query.filter_by(kind=feed.FEED_PLAY_ENDED)) == 1

        self.assertTrue(_wait(written, 5))
        db.session.expire_all()
        row = OutputFeedPlay.query.filter_by(kind=feed.FEED_PLAY_ENDED).one()
        split = {int(k): v for k, v in json.loads(row.account_seconds).items()}
        self.assertEqual(set(split), {self.account.id, other.id}, row.account_seconds)
        self.assertTrue(all(v >= 0.8 for v in split.values()), split)
        self.assertLessEqual(sum(split.values()), row.seconds + 1.0)

    def test_the_recording_holds_its_seat_before_the_move_asks_for_one(self):
        """dev/changelog/1642: the move starts only once the recording's acquire is done, so it
        can never take back the seat being freed for the recording."""
        from unittest import mock
        other, a, b, group, rec = self._two_account_group()
        self._read(self._play(feed.feed_id_for_group(group.id)), 1)
        session = self._session()
        seen = []
        real = feed._seat_for

        def asked(*args, **kwargs):
            seen.append(list(connlim._holders.get(self.account.id, [])))
            return real(*args, **kwargs)

        with mock.patch.object(feed, '_seat_for', asked):
            self._preempt(rec)
            self.assertTrue(_wait(lambda: bool(session.failovers), 15), session)
            self.assertTrue(_wait(lambda: _fresh_count(lambda: RecordingEvent.query.filter_by(
                recording_id=rec.id, event_type=DIAGNOSTICS)) == 1, 5))
        self.assertEqual(seen[0], [('recording', rec.id)])

    def test_a_move_whose_target_fills_first_ends_by_name_and_releases_everything(self):
        """The free account fills between the move's pick and its seat (the check is advisory,
        dev/changelog/855): the play ends preempted, with the alert, no ffmpeg and no seat."""
        from unittest import mock
        other, a, b, group, rec = self._two_account_group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        old_proc = receiver(session).proc
        real = feed.resolve_play

        def then_fill(*args, **kwargs):
            play = real(*args, **kwargs)
            if not connlim.seated_holder_ids('recording') - {rec.id}:
                connlim.try_acquire(other.id, 'recording', 4343)
            return play

        self.addCleanup(connlim.release, other.id, 'recording', 4343)
        with mock.patch.object(feed, 'resolve_play', then_fill):
            self._preempt(rec)
            self.assertTrue(_wait(lambda: not session.live, 15), session)
        self.assertEqual(session.reason, feed.REASON_PREEMPTED)
        self.assertIsNotNone(old_proc.poll())
        self.assertIsNone(receiver(session).proc)
        self.assertFalse(os.path.exists(receiver(session).stderr_path))
        self.assertNotIn(session.id, connlim.seated_holder_ids('viewer'))
        self.assertTrue(_wait(lambda: _fresh_count(
            lambda: Alert.query.filter_by(alert_type='VIEWER_PREEMPTED')) == 1, 5))

    def test_a_second_recording_does_not_blame_a_play_that_is_moving(self):
        """A play between channels holds no seat on the account it left, so a second recording
        on that account takes nothing from it and says nothing about it."""
        other, a, b, group, rec = self._two_account_group()
        self._read(self._play(feed.feed_id_for_group(group.id)), 1)
        session = self._session()
        with feed._lock:
            session._moving = True
        try:
            self.assertFalse(feed.preempt_for_account(self.t.app, self.account.id, 4545, movers=[]))
        finally:
            with feed._lock:
                session._moving = False
        self.assertFalse(session.preempted)

    def test_a_timeline_write_that_fails_never_ends_a_play_that_moved(self):
        from unittest import mock
        from sqlalchemy.exc import OperationalError
        other, a, b, group, rec = self._two_account_group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        boom = OperationalError('INSERT', {}, Exception('disk I/O error'))
        with mock.patch('app.db_utils.retry_on_locked', side_effect=lambda *a, **k: (lambda fn: fn)), \
                mock.patch.object(db.session, 'commit', side_effect=boom):
            self._preempt_quiet(rec)
            self.assertTrue(_wait(lambda: bool(session.failovers), 15), session)
            time.sleep(0.5)
        self.assertTrue(session.live, session)
        self.assertEqual(session.channel_id, b.id)

    def _preempt_quiet(self, rec):
        from app.recorder import _try_acquire_slot_with_preemption
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)

    def test_a_player_that_leaves_mid_move_is_still_on_the_recordings_timeline(self):
        """The recording cut it as surely as if it had ended there: the recording's own page
        says what it took, with no alert for a play the recording did not end."""
        from unittest import mock
        other, a, b, group, rec = self._two_account_group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        real = feed.resolve_play

        def player_left(*args, **kwargs):
            if kwargs.get('viewer_id') == session.id:
                resp.close()
                _wait(lambda: not session.live, 5)
            return real(*args, **kwargs)

        with mock.patch.object(feed, 'resolve_play', player_left):
            self._preempt(rec)
            self.assertTrue(_wait(lambda: _fresh_count(lambda: RecordingEvent.query.filter_by(
                recording_id=rec.id, event_type=DIAGNOSTICS)) == 1, 10))
        self.assertEqual(session.reason, feed.REASON_CLIENT_GONE)
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').count(), 0)

    def test_a_group_with_every_account_full_is_still_refused_naming_the_best_member(self):
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        for n, acct in enumerate((self.account, other)):
            self.assertTrue(connlim.try_acquire(acct.id, 'recording', 4242 + n))
            self.addCleanup(connlim.release, acct.id, 'recording', 4242 + n)
        resp = self._play(feed.feed_id_for_group(group.id), expect=409)
        self.assertIn('connection limit', resp.get_json()['error'])
        self.assertEqual(feed.live_sessions(), [])
        self.assertEqual(connlim._holders.get(other.id), [('recording', 4243)])

    def test_a_group_with_nothing_left_ends_by_name(self):
        group, (a,) = self._group('a.ts')
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: not session.live, 15))
        self.assertEqual(session.reason, feed.REASON_NO_MEMBER)
        self.assertIn('"Feed a.ts"', session.detail)
        self.assertEqual(connlim._holders.get(self.account.id, []), [])

    def test_a_group_with_no_playable_member_is_refused_with_the_alert(self):
        a = self._clip_channel('Feed a')
        group = make_group('Game feeds', members=[a], recording=False)
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id), expect=409)
        self.assertIn('Recording on', resp.get_json()['error'])
        alert = Alert.query.filter_by(alert_type='FEED_NO_MEMBER').one()
        self.assertIn('Game feeds', alert.title)


class FailoverChoiceTests(_Relay):
    """Where a failover goes after a channel dies: never a copy of the same dead provider stream
    while anything else plays (dev/docs/BUGS.md 2026-11-30 @ 04:21:29 PM - on prod a play moved
    from a channel to its own duplicate and failed at once), and a channel it leaves on a feed
    verdict takes the hit to its health score a recording's departure does (dev/docs/BUGS.md
    2026-11-30 @ 04:22:14 PM)."""

    def _dupes(self, *members):
        one_stream(*members)
        db.session.commit()

    def test_a_dead_streams_other_copy_is_tried_last(self):
        second = make_account('Second', max_connections=1)
        third = make_account('Third', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        a_copy = self._clip_channel('Feed a copy', clip='a.ts', account=second)
        b = self._clip_channel('Feed b', clip='b.ts', account=third)
        a.health_score, a_copy.health_score, b.health_score = 90.0, 80.0, 40.0
        group = make_group('Game feeds', members=[a, a_copy, b])
        db.session.commit()
        self._dupes(a, a_copy)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        self.assertEqual(session.channel_id, b.id, 'the copy of the dead stream ranks higher')
        self.assertEqual(session.same_stream_ids, {a_copy.id})

    def test_a_dead_streams_other_copy_is_still_better_than_nothing(self):
        second = make_account('Second', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        a_copy = self._clip_channel('Feed a copy', clip='a.ts', account=second)
        a.health_score, a_copy.health_score = 90.0, 80.0
        group = make_group('Game feeds', members=[a, a_copy])
        db.session.commit()
        self._dupes(a, a_copy)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        self.assertTrue(session.live)
        self.assertEqual(session.channel_id, a_copy.id)
        self.assertIn('another copy of the provider stream "Feed a"', feed.play_notes(session))

    def test_a_channel_left_for_a_feed_verdict_takes_a_score_hit(self):
        from app.database import CHANNEL_PLAY_HEALTH_OBSERVATION, Channel, ChannelEvent
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        a_id, b_id = a.id, b.id
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        feed.flush_play_log()
        db.session.remove()
        event = ChannelEvent.query.filter_by(channel_id=a_id,
                                             event_type=CHANNEL_PLAY_HEALTH_OBSERVATION).one()
        self.assertIn('left this channel after', event.detail)
        self.assertIn('stopped delivering', event.detail)
        self.assertIn('"reason": "ffmpeg_exited"', event.extra_data)
        self.assertLess(db.session.get(Channel, a_id).health_score, 90.0)
        # The ledger every reset, step back and exclusion replays reads it like the recorder's.
        from app.health_recompute import SOURCE_PLAY, observation_ledger
        self.assertIn((SOURCE_PLAY, event.id),
                      [(o.kind, o.source_id) for o in observation_ledger(a_id, load_config())])
        self.assertEqual(ChannelEvent.query.filter_by(
            channel_id=b_id, event_type=CHANNEL_PLAY_HEALTH_OBSERVATION).count(), 0)

    def test_a_player_leaving_scores_nothing(self):
        from app.database import CHANNEL_PLAY_HEALTH_OBSERVATION, ChannelEvent
        a = self._clip_channel('Feed a', clip='a.ts')
        a.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(a))
        self._read(resp, 1)
        resp.close()
        self.assertTrue(_wait(lambda: not feed.live_sessions(), 10))
        feed.flush_play_log()
        db.session.remove()
        self.assertEqual(ChannelEvent.query.filter_by(
            event_type=CHANNEL_PLAY_HEALTH_OBSERVATION).count(), 0)

    def test_a_play_that_ran_clean_raises_its_channels_score(self):
        """dev/changelog/1841: a player leaving a channel it watched past the minimum credits
        it as a finished recording's own observation does."""
        from app.database import Channel
        from app.health_recompute import SOURCE_PLAY_CLEAN, observation_ledger
        a = self._clip_channel('Feed a', clip='a.ts')
        a.in_guide, a.health_score, a.health_score_sample_count = True, 40.0, 3
        db.session.commit()
        a_id, a_feed = a.id, feed.feed_id_of(a)
        with mock.patch.object(feed, 'PLAY_CREDIT_MIN_SECONDS', 0):
            resp = self._play(a_feed)
            self._read(resp, 1)
            resp.close()
            self.assertTrue(_wait(lambda: not feed.live_sessions(), 10))
            events = self._clean_events(a_id)
        self.assertEqual(len(events), 1, 'one stretch, one observation')
        self.assertIn('An IPTV player watched this channel through the IPTV output for',
                      events[0].detail)
        self.assertIn('with no trouble (scored 100/100) - health score 40 ->', events[0].detail)
        self.assertGreater(db.session.get(Channel, a_id).health_score, 40.0)
        self.assertIn((SOURCE_PLAY_CLEAN, events[0].id),
                      [(o.kind, o.source_id) for o in observation_ledger(a_id, load_config())])

    def test_a_play_under_the_minimum_earns_nothing(self):
        a = self._clip_channel('Feed a', clip='a.ts')
        a.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(a))
        self._read(resp, 1)
        resp.close()
        self.assertTrue(_wait(lambda: not feed.live_sessions(), 10))
        self.assertEqual(self._clean_events(a.id, wait=1), [])

    def test_a_play_moved_off_by_a_person_does_not_raise_the_channel_it_left(self):
        """dev/docs/BUGS.md 2026-12-27: the credit is the shared connection's, and the
        connection of the last play to leave closed as "the player left" whatever the play
        left for, so "Problem with this channel?" raised the score of the channel."""
        a = self._clip_channel('Feed a', clip='a.ts')
        a.in_guide = True
        db.session.commit()
        a_id = a.id
        with mock.patch.object(feed, 'PLAY_CREDIT_MIN_SECONDS', 0):
            resp = self._play(feed.feed_id_of(a))
            self._read(resp, 1)
            session = self._session()
            feed._finish(session, feed.REASON_MOVED_BY_HAND)
            self.assertTrue(_wait(lambda: not feed.live_sessions(), 10))
            self.assertEqual(self._clean_events(a_id, wait=2), [])

    def test_a_channel_a_verdict_left_earns_nothing(self):
        from app.database import CHANNEL_PLAY_HEALTH_OBSERVATION, ChannelEvent
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        a_id = a.id
        with mock.patch.object(feed, 'PLAY_CREDIT_MIN_SECONDS', 0):
            resp = self._play(feed.feed_id_for_group(group.id))
            self._read(resp, 1)
            session = self._session()
            receiver(session).proc.kill()
            self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
            self.assertEqual(self._clean_events(a_id, wait=1), [])
        self.assertEqual(ChannelEvent.query.filter_by(
            channel_id=a_id, event_type=CHANNEL_PLAY_HEALTH_OBSERVATION).count(), 1,
            'the hit, and only the hit')


class RelayCopyCapTests(_Relay):
    """An IPTV output play leaving a dead feed reads why it died the way a recording does
    (stream_outcome.judge_departure(), DESIGN-provider-streams.md 4.3, 9, dev/changelog/1894):
    the account's trouble goes to the same stream on another account first and keeps going
    while the reasons stay the account's, a failure nobody can place tries other channels
    first and then one copy, the stream's own trouble tries none, and a copy that plays says
    the failure it left was its account's."""

    REFUSED = 'HTTP error 403 Forbidden'

    def _dupes(self, *members):
        one_stream(*members)
        db.session.commit()

    def _accounts(self, *names):
        return [make_account(n, max_connections=1) for n in names]

    def _refused_tail(self):
        """ffmpeg's stderr reads as a refused login from here on."""
        patcher = mock.patch('app.output_feed.read_stderr_tail', return_value=self.REFUSED)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _play_events(self, channel_id):
        from app.database import CHANNEL_PLAY_HEALTH_OBSERVATION, ChannelEvent
        # Until the log is quiet: the writer thread may hold a batch of its own, and a scope
        # raised before its observation was written is queued again for the next batch, so
        # one flush can read the row a moment before it is raised (seen once under a loaded
        # suite, 2026-12-07).
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            wrote = feed.flush_play_log()
            with feed._lock:
                busy = bool(feed._play_queue) or feed._log_writer is not None
            if not wrote and not busy:
                break
            feed._log_kick.set()
            time.sleep(0.05)
        db.session.remove()
        return ChannelEvent.query.filter_by(channel_id=channel_id,
                                            event_type=CHANNEL_PLAY_HEALTH_OBSERVATION).all()

    def test_the_accounts_trouble_moves_to_the_copy_before_another_channel(self):
        second, third = self._accounts('Second', 'Third')
        a = self._clip_channel('Feed a', clip='a.ts')
        a_copy = self._clip_channel('Feed a copy', clip='a.ts', account=second)
        b = self._clip_channel('Feed b', clip='b.ts', account=third)
        a.health_score, a_copy.health_score, b.health_score = 90.0, 40.0, 80.0
        group = make_group('Game feeds', members=[a, a_copy, b])
        db.session.commit()
        self._dupes(a, a_copy)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        self._refused_tail()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        self.assertEqual(session.channel_id, a_copy.id, 'the same stream on another account first')
        self.assertIn("which is that account's trouble and not the stream's", feed.play_notes(session))
        events = self._play_events(a.id)
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0].extra_data)['scope'], 'account')

    def test_a_merged_channels_last_channel_set_to_be_tried_last_still_moves_to_its_copy(self):
        """The copy waits for the merged channel's other channels and is used when there is none
        (dev/changelog/2420), as a recording's is."""
        second, = self._accounts('Second')
        a = self._clip_channel('Feed a', clip='a.ts')
        a_copy = self._clip_channel('Feed a copy', clip='a.ts', account=second)
        a.manual_health_adjustment = a_copy.manual_health_adjustment = -100
        group = make_group('Game feeds', members=[a])
        db.session.commit()
        self._dupes(a, a_copy)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        first = session.channel_id
        self._refused_tail()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers) or not session.live, 15), session.to_dict())
        self.assertEqual({first, session.channel_id}, {a.id, a_copy.id})
        self.assertIn('nothing else could play', feed.play_notes(session))

    def test_the_accounts_trouble_keeps_moving_while_copies_remain(self):
        second, third = self._accounts('Second', 'Third')
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        copy3 = self._clip_channel('HBO', clip='a.ts', account=third)
        ch.in_guide = True
        copy.health_score, copy3.health_score = 80.0, 60.0
        db.session.commit()
        self._dupes(ch, copy, copy3)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self._refused_tail()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: len(session.failovers) == 1, 15), session.to_dict())
        self.assertIn("which is that account's trouble", feed.play_notes(session))
        self.assertTrue(_wait(lambda: receiver(session).proc is not None and session.state == feed.STATE_STREAMING, 15))
        first = session.channel_id
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: len(session.failovers) == 2, 15), session.to_dict())
        self.assertTrue(session.live)
        self.assertEqual({first, session.channel_id}, {copy.id, copy3.id})

    def test_a_failure_nobody_can_place_tries_one_copy_only_after_everything_else(self):
        second, third, fourth = self._accounts('Second', 'Third', 'Fourth')
        a = self._clip_channel('Feed a', clip='a.ts')
        a_copy = self._clip_channel('Feed a copy', clip='a.ts', account=second)
        a_copy3 = self._clip_channel('Feed a copy 3', clip='a.ts', account=third)
        b = self._clip_channel('Feed b', clip='b.ts', account=fourth)
        a.health_score, a_copy.health_score, a_copy3.health_score, b.health_score = 90.0, 80.0, 70.0, 40.0
        group = make_group('Game feeds', members=[a, a_copy, a_copy3, b])
        db.session.commit()
        self._dupes(a, a_copy, a_copy3)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: len(session.failovers) == 1, 15), session.to_dict())
        self.assertEqual(session.channel_id, b.id, 'another channel before a copy of the dead stream')
        self.assertTrue(_wait(lambda: receiver(session).proc is not None and session.state == feed.STATE_STREAMING, 15))
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: len(session.failovers) == 2, 15), session.to_dict())
        self.assertIn(session.channel_id, {a_copy.id, a_copy3.id})
        self.assertTrue(_wait(lambda: receiver(session).proc is not None and session.state == feed.STATE_STREAMING, 15))
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: not session.live, 15), session.to_dict())
        self.assertEqual(len(session.failovers), 2, 'never the third copy of a stream found down')
        self.assertEqual(session.reason, feed.REASON_NO_MEMBER)
        # Both departures of the stream are now facts about the stream, the first one raised.
        scopes = [json.loads(e.extra_data)['scope'] for e in self._play_events(a.id)]
        self.assertEqual(scopes, ['stream'])

    def test_the_streams_own_trouble_tries_no_copy(self):
        second, = self._accounts('Second')
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        ch.in_guide = True
        db.session.commit()
        self._dupes(ch, copy)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        with mock.patch('app.output_feed._placeholder_verdict', return_value='the offline clip'):
            receiver(session).proc.kill()
            self.assertTrue(_wait(lambda: not session.live, 15), session.to_dict())
        self.assertEqual(session.failovers, [])
        self.assertEqual(session.reason, feed.REASON_NO_MEMBER)
        self.assertIn("that is the stream's own trouble", session.detail)
        self.assertEqual(connlim._holders.get(second.id, []), [])

    def test_a_copy_that_plays_says_the_failure_it_left_was_the_accounts(self):
        second, = self._accounts('Second')
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        ch.in_guide = True
        db.session.commit()
        self._dupes(ch, copy)
        ch_id = ch.id
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        session.early_fail_window = 0.5
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session.to_dict())
        self.assertEqual(session.channel_id, copy.id)
        self.assertTrue(_wait(lambda: 'was that account\'s trouble' in feed.play_notes(session), 15),
                        feed.play_notes(session))

        def scope():
            events = self._play_events(ch_id)
            return json.loads(events[0].extra_data)['scope'] if events else None
        self.assertTrue(_wait(lambda: scope() == 'account', 10), scope())

    def test_a_move_by_hand_still_tries_the_copy_last(self):
        second, = self._accounts('Second')
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        ch.in_guide = True
        db.session.commit()
        self._dupes(ch, copy)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertTrue(_wait(lambda: session.state == feed.STATE_STREAMING, 15))
        result = feed.move_by_hand(session.id)
        self.assertEqual(result.outcome, feed.MOVE_MOVED)
        self.assertEqual(session.channel_id, copy.id)

    def test_a_stream_found_down_earlier_is_a_last_resort_never_a_refusal(self):
        """One row of a stream found down earlier in the play, when nothing else is left - never
        each of its accounts in turn (.claude/rules/channel-groups.md)."""
        second, third, fourth = self._accounts('Second', 'Third', 'Fourth')
        a = self._clip_channel('Feed a', clip='a.ts')
        a2 = self._clip_channel('Feed a', clip='a.ts', account=second)
        a3 = self._clip_channel('Feed a', clip='a.ts', account=third)
        c = self._clip_channel('Feed c', clip='b.ts', account=fourth)
        a.health_score, a2.health_score, a3.health_score, c.health_score = 90.0, 85.0, 80.0, 40.0
        group = make_group('Game feeds', members=[a, a2, a3, c])
        db.session.commit()
        self._dupes(a, a2, a3)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        with mock.patch('app.output_feed._placeholder_verdict', return_value='the offline clip'):
            receiver(session).proc.kill()
            self.assertTrue(_wait(lambda: len(session.failovers) == 1, 15), session.to_dict())
        self.assertEqual(session.channel_id, c.id, "the offline clip is the stream's: no copy")
        self.assertTrue(_wait(lambda: receiver(session).proc is not None and session.state == feed.STATE_STREAMING, 15))
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: len(session.failovers) == 2, 15), session.to_dict())
        self.assertIn(session.channel_id, {a2.id, a3.id})
        self.assertIn('that is a last resort, never a refusal', feed.play_notes(session))
        self.assertTrue(_wait(lambda: receiver(session).proc is not None and session.state == feed.STATE_STREAMING, 15))
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: not session.live, 15), session.to_dict())
        self.assertEqual(len(session.failovers), 2, 'one row of the stream found down, never each account')

    def test_a_move_by_hand_is_not_held_up_by_a_copy_owed_elsewhere(self):
        second, = self._accounts('Second')
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        ch.in_guide = True
        db.session.commit()
        self._dupes(ch, copy)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertTrue(_wait(lambda: session.state == feed.STATE_STREAMING, 15))
        # A copy owed to a stream left earlier, which will not start.
        session.copy_owed[987654] = feed._Owed(987654, 'Gone', self.account.id, 'Acct', [], None)
        result = feed.move_by_hand(session.id)
        self.assertEqual(result.outcome, feed.MOVE_MOVED)
        self.assertEqual(session.channel_id, copy.id)

    def test_a_copy_owed_in_one_game_is_no_answer_for_the_next(self):
        session = feed.RelaySession(id='v-owed', feed_id=1, label='sports channel', client='',
                                    group_id=None, channel_id=1, channel_name='C', account_id=1,
                                    ring=feed.Ring(1024, 0.0), event_id=2)
        session.copy_owed[5] = feed._Owed(5, 'A', 1, 'Acct', [], 1)
        self.assertEqual(feed._owed_copy(session, load_config(), set(), set()), (None, None))
        self.assertEqual(session.copy_owed, {})
        session.same_stream_ids.add(9)
        session.dead_stream_keys.add(5)
        session.copy_left_accounts.add(1)
        with feed._lock:
            feed._forget_streams_locked(session)
        self.assertEqual((session.same_stream_ids, session.dead_stream_keys, session.copy_left_accounts),
                         (set(), set(), set()))

    def test_a_sports_walk_brings_a_blocked_channels_copy(self):
        from types import SimpleNamespace
        second, = self._accounts('Second')
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        self._dupes(ch, copy)
        source = SimpleNamespace(channel_id=ch.id, group_id=None)
        member, why, _showing = feed._sports_member([source], {self.account.id}, None, frozenset())
        self.assertEqual((member.id, why), (copy.id, ''))
        # Inside a walk's re-ask, the blocked row is kept for the next stretch to name
        # (dev/changelog/2362).
        rows = {}
        token = feed._left_out_rows.set(rows)
        try:
            feed._sports_member([source], {self.account.id}, None, frozenset())
        finally:
            feed._left_out_rows.reset(token)
        self.assertEqual({i: why for i, (_row, why) in rows.items()}, {ch.id: feed._DROP_BLOCKED})
        # Never a copy of a channel that already failed this play: that is its failover's.
        member, why, _showing = feed._sports_member([source], set(), None, frozenset({ch.id}))
        self.assertEqual((member, why), (None, feed._DROP_FAILED))

    def test_a_channel_skipped_for_no_picture_has_not_failed_the_play(self):
        """dev/docs/BUGS.md 2026-12-28 (a game refused for no picture): one channel on a blocked
        account and one that sends sound only read "already failed this play" at the first tune-in."""
        from types import SimpleNamespace
        from app import sports_view
        second, = self._accounts('Second')
        shut = self._clip_channel('One', clip='a.ts')
        silent = self._clip_channel('Two', clip='b.ts', account=second)
        group = make_group('Sound only', members=[silent])
        db.session.commit()
        both = [SimpleNamespace(channel_id=shut.id, group_id=None),
                SimpleNamespace(channel_id=silent.id, group_id=None)]
        grouped = [both[0], SimpleNamespace(channel_id=None, group_id=group.id)]
        with mock.patch('app.test_lookup.no_picture_rows', return_value=frozenset({silent.id})):
            for sources, blocked, failed, why in (
                    (both, {self.account.id}, (), feed._DROP_BLOCKED),
                    (both[1:], set(), (), feed._DROP_NO_PICTURE),
                    (grouped, {self.account.id}, (), feed._DROP_BLOCKED),
                    (grouped[1:], set(), (), feed._DROP_NO_PICTURE),
                    (grouped[1:], set(), (silent.id,), feed._DROP_FAILED),
                    (both, set(), (shut.id,), feed._DROP_FAILED)):
                with self.subTest(why=why, failed=failed):
                    found = feed._sports_member(sources, blocked, None, frozenset(failed))
                    self.assertEqual(found[:2], (None, why))
            self.assertEqual(feed._sports_member(both, set(), None, frozenset())[0].id, shut.id)
        self.assertIn('sound and no picture', feed.sports_drop_words(feed._DROP_NO_PICTURE, 'A at B'))
        self.assertIn('sound and no picture', sports_view._record_drop_words(feed._DROP_NO_PICTURE))

    def test_a_sports_walk_takes_the_copy_with_a_connection_free(self):
        from types import SimpleNamespace
        second, = self._accounts('Second')
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        self._dupes(ch, copy)
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        source = SimpleNamespace(channel_id=ch.id, group_id=None)
        self.assertEqual(feed._sports_member([source], set(), None, frozenset(), live=True)[0].id,
                         copy.id)
        self.assertEqual(feed.sports_member_now([source], set(), None)[0].id, ch.id,
                         'a page names the channel a recording names')


class SettleAndScoreRuleTests(_FeedCase):
    """The two rules a failover applies around a full one-connection account
    (dev/docs/BUGS.md 2026-11-30 @ 04:21:42 PM): wait for the provider to let go of the
    connection just closed before opening another on it, and never score a channel for a refusal
    the account gave while it still held one - and which ends score at all (dev/docs/BUGS.md
    2026-11-30 @ 04:22:14 PM)."""

    def _session(self, **kw):
        s = feed.RelaySession(
            id='s1', feed_id=2, label='group 1 (G)', client='10.0.0.2', group_id=1,
            channel_id=7, channel_name='Seven', account_id=self.account.id,
            ring=feed.Ring(feed.READ_CHUNK * 2, 0), started_mono=time.monotonic(), app=self.t.app)
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    def _pool(self, *ids):
        return frozenset(ids or (self.account.id,))

    def test_an_open_on_the_full_account_just_closed_waits_out_the_settle(self):
        now = time.monotonic()
        session = self._session(_left=(self._pool(), now))
        member = mock.Mock(account_id=self.account.id)
        member.name = 'Eight'
        with mock.patch.object(feed.connlim, 'at_limit', return_value=True), \
                mock.patch.object(feed.time, 'sleep') as sleep:
            feed._settle(session, member)
        self.assertEqual(sleep.call_count, 1)
        self.assertAlmostEqual(sleep.call_args[0][0], feed.SETTLE_SECONDS, delta=0.5)

    def test_an_account_sharing_the_login_waits_too(self):
        """One provider login is one connection pool, whichever account names it."""
        sibling = make_account('Sibling', max_connections=1)
        db.session.commit()
        session = self._session(_left=(self._pool(self.account.id, sibling.id), time.monotonic()))
        member = mock.Mock(account_id=sibling.id)
        member.name = 'Eight'
        with mock.patch.object(feed.connlim, 'at_limit', return_value=True), \
                mock.patch.object(feed.time, 'sleep') as sleep:
            feed._settle(session, member)
        self.assertEqual(sleep.call_count, 1)

    def test_the_pool_is_read_from_the_accounts_logins(self):
        with mock.patch('app.account_links.login_siblings',
                        return_value={self.account.id: {99: [1]}}):
            self.assertEqual(feed._login_pool(self.account.id), frozenset({self.account.id, 99}))
        self.assertEqual(feed._login_pool(None), frozenset())

    def test_no_wait_on_another_account_on_one_with_room_or_once_settled(self):
        now = time.monotonic()
        member = mock.Mock(account_id=self.account.id)
        for left, full in (((self._pool(self.account.id + 1), now), True),
                           ((self._pool(), now), False),
                           ((self._pool(), now - feed.SETTLE_SECONDS - 1), True), (None, True)):
            with mock.patch.object(feed.connlim, 'at_limit', return_value=full), \
                    mock.patch.object(feed.time, 'sleep') as sleep:
                feed._settle(self._session(_left=left), member)
            self.assertEqual(sleep.call_count, 0, (left, full))
        # Nor for a channel a shared connection already receives: the play joins it.
        with mock.patch.object(feed.connlim, 'at_limit', return_value=True), \
                mock.patch.object(feed, 'receiving', return_value=frozenset({7})), \
                mock.patch.object(feed.time, 'sleep') as sleep:
            feed._settle(self._session(_left=(self._pool(), now)), member)
        sleep.assert_not_called()

    def test_a_failover_settles_before_it_launches(self):
        """The wait has to come before the open it protects."""
        order = []
        member = mock.Mock(id=8, account_id=self.account.id)
        member.name = 'Eight'
        play = feed.Play(2, 'group 1 (G)', member=member)
        session = self._session()
        with mock.patch.object(feed, '_stop_detached'), \
                mock.patch.object(feed, '_resolve_again', return_value=play), \
                mock.patch.object(feed, '_settle', side_effect=lambda *a: order.append('settle')), \
                mock.patch.object(feed, '_launch', side_effect=lambda *a, **k: order.append('launch')), \
                mock.patch.object(feed, '_log_viewer_move'):
            feed._failover(session, feed.REASON_NO_DATA, '')
        self.assertEqual(order, ['settle', 'launch'])
        self.assertEqual(session._left[0], frozenset({self.account.id}))

    def test_a_refusal_inside_the_settle_is_the_accounts_and_scores_nothing(self):
        now = time.monotonic()
        session = self._session(_left=(self._pool(), now - 1.0), launched_mono=now - 0.5)
        self.assertIsNone(feed._departure_score(session, feed.REASON_FFMPEG_EXITED, 'Invalid data'))

    def test_a_refusal_after_the_settle_scores_the_channel(self):
        now = time.monotonic()
        session = self._session(_left=(self._pool(), now - 10.0), launched_mono=now - 0.5)
        score = feed._departure_score(session, feed.REASON_FFMPEG_EXITED, 'Invalid data')[feed._SCORE_KEY]
        self.assertEqual((score['channel_id'], score['reason'], score['flat']),
                         (7, feed.REASON_FFMPEG_EXITED, False))

    def test_only_feed_verdicts_score_and_the_categorical_two_weigh_flat(self):
        session = self._session(launched_mono=time.monotonic() - 30)
        for reason in feed.REASON_TEXT:
            score = feed._departure_score(session, reason, '')
            self.assertEqual(score is not None, reason in feed.FEED_VERDICTS, reason)
            if score is not None:
                self.assertEqual(score[feed._SCORE_KEY]['flat'],
                                 reason in (feed.REASON_PLACEHOLDER, feed.REASON_TOO_FAST), reason)

    def test_a_browser_preview_never_scores(self):
        session = self._session(preview=True, launched_mono=time.monotonic() - 30)
        self.assertIsNone(feed._departure_score(session, feed.REASON_NO_DATA, ''))

    def test_every_reason_is_a_verdict_a_credit_or_neither_and_only_one(self):
        """dev/changelog/1841: a reason added later lands in none and fails here, never in a
        silent default."""
        sets = (feed.FEED_VERDICTS, feed.CREDITED_ENDS, feed.UNCREDITED_ENDS)
        for reason in feed.REASON_TEXT:
            self.assertEqual(sum(reason in s for s in sets), 1, reason)
        self.assertEqual(set().union(*sets), set(feed.REASON_TEXT))

    def _stretch(self, **kw):
        now = time.monotonic()
        kw.setdefault('_stretch', (7, now - feed.PLAY_CREDIT_MIN_SECONDS - 5))
        kw.setdefault('bytes_in', 1000)
        kw.setdefault('last_data_mono', now)
        return self._session(stderr_channel='Seven', **kw)

    @staticmethod
    def _credit(session, reason):
        with feed._lock:
            feed._claim_stretch_end(session, reason)
            return feed._stretch_credit(session)

    def test_only_a_credited_end_past_the_minimum_earns_credit(self):
        for reason in feed.REASON_TEXT:
            credit, _why = self._credit(self._stretch(), reason)
            self.assertEqual(credit is not None, reason in feed.CREDITED_ENDS, reason)
        credit, why = self._credit(self._stretch(), feed.REASON_MOVED_FOR_RECORDING)
        self.assertEqual((credit['channel_id'], why), (7, None))
        self.assertGreaterEqual(credit['seconds_on_channel'], feed.PLAY_CREDIT_MIN_SECONDS)

    def test_no_credit_short_quiet_silent_previewed_moved_by_hand_or_no_channel(self):
        now = time.monotonic()
        credit, why = self._credit(self._stretch(_stretch=(7, now - 60)), feed.REASON_CLIENT_GONE)
        self.assertEqual((credit, why), (None, 'it played 60s, under the 300s a play needs'))
        # A player that gave up on a frozen picture before the stall check ruled.
        quiet = self._stretch(last_data_mono=now - feed.PLAY_CREDIT_MAX_QUIET_SECONDS - 5)
        credit, why = self._credit(quiet, feed.REASON_CLIENT_GONE)
        self.assertIsNone(credit)
        self.assertIn('its stream had sent nothing for 20s when the play left it', why)
        for session, reason in ((self._stretch(bytes_in=0), feed.REASON_CLIENT_GONE),
                                (self._stretch(preview=True), feed.REASON_CLIENT_GONE),
                                (self._stretch(), feed.REASON_MOVED_BY_HAND), (self._stretch(), feed.REASON_MOVED_BY_TV),
                                (self._stretch(), feed.REASON_MOVED_ALONG),
                                (self._stretch(_stretch=None), feed.REASON_CLIENT_GONE)):
            self.assertEqual(self._credit(session, reason), (None, None), reason)

    def test_a_connection_only_browser_previews_were_on_earns_nothing(self):
        """dev/docs/BUGS.md 2026-12-27: a preview feeds no score, and the connection it plays
        through is not itself a preview."""
        def shared(**kw):
            return self._stretch(internal=True, ring=feed._FanRing(feed.READ_CHUNK * 2, 0), **kw)
        self.assertEqual(self._credit(shared(), feed.REASON_CLIENT_GONE), (None, None))
        self.assertIsNotNone(self._credit(shared(_watched=True), feed.REASON_CLIENT_GONE)[0])
        # A picture-in-picture picture is internal too, with an ffmpeg and a credit of its own.
        picture = self._stretch(internal=True)
        self.assertIsNotNone(self._credit(picture, feed.REASON_CLIENT_GONE)[0])

    def _spool(self, session, text=''):
        receiver(session).stderr_path = os.path.join(self.t._tmpdir, f'{session.id}.stderr')
        with open(receiver(session).stderr_path, 'w') as fh:
            fh.write(text)

    def test_the_stretch_is_read_before_the_spool_is_cleared(self):
        """The credit names the channel whose spool it was, counts its reconnects, and the
        fields are cleared for the next channel's launch."""
        session = self._stretch()
        self._spool(session, '[http @ 0x1] Will reconnect at 100 in 0 second(s), error=End of file.\n'
                             '[http @ 0x1] Will reconnect at 200 in 0 second(s), error=End of file.\n')
        with mock.patch.object(feed, '_queue_play') as queued:
            feed._remove_stderr(session, ended=feed.REASON_CLIENT_GONE).join(5)
        self.assertEqual((receiver(session).stderr_path, session.stderr_channel, session._stretch,
                          session._stretch_end), ('', '', None, None))
        entry = queued.call_args[0][1][feed._CREDIT_KEY]
        self.assertEqual((entry['channel_id'], entry['reconnects'], entry['reconnects_complete']),
                         (7, 2, True))

    def test_the_first_claim_wins_and_a_channel_is_credited_once(self):
        """A player leaving while a verdict's failover is still tearing the channel down must not
        credit the channel the verdict ruled on, nor credit it twice."""
        session = self._stretch()
        self._spool(session)
        with feed._lock:
            feed._claim_stretch_end(session, feed.REASON_NO_DATA)
        with mock.patch.object(feed, '_queue_play') as queued:
            feed._remove_stderr(session, ended=feed.REASON_CLIENT_GONE).join(5)
            self.assertIsNone(feed._remove_stderr(session, ended=feed.REASON_CLIENT_GONE))
        self.assertEqual(queued.call_count, 0)

    def test_a_spool_launched_but_not_yet_adopted_credits_nothing(self):
        """Between the next channel's launch and its adoption the old stretch is gone: a stop in
        that window must not credit the new channel with the old one's time."""
        session = self._stretch(_stretch=None)
        session.stderr_channel = 'Eight'
        self._spool(session)
        with mock.patch.object(feed, '_queue_play') as queued:
            feed._remove_stderr(session, ended=feed.REASON_CLIENT_GONE).join(5)
        self.assertEqual(queued.call_count, 0)

    def test_reconnects_lower_a_clean_stretchs_score_as_they_do_a_recordings(self):
        from app.database import CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION, Channel, ChannelEvent
        from app.health_score import (apply_clean_play_health_observation, observation_weight,
                                      score_recording_metrics_quality)
        ch = make_channel(self.account, name='Seven')
        ch.health_score, ch.health_score_sample_count = 50.0, 4
        db.session.commit()
        cfg = load_config()
        apply_clean_play_health_observation(ch.id, 1800, 3, True, cfg=cfg)
        event = ChannelEvent.query.filter_by(
            channel_id=ch.id, event_type=CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION).one()
        extra = json.loads(event.extra_data)
        want, _ = score_recording_metrics_quality(0, 0, 1800, cfg, reconnect_count=3)
        self.assertEqual(extra['quality'], want)
        self.assertLess(want, 100)
        self.assertAlmostEqual(extra['blend_breakdown']['source_weight'],
                               observation_weight(1800, cfg))
        self.assertIn('for 30m, and ffmpeg reconnected to it on its own 3 times '
                      f'(scored {want}/100)', event.detail)
        db.session.remove()
        self.assertGreater(db.session.get(Channel, ch.id).health_score, 50.0)

    def test_a_play_someone_else_is_ending_is_never_scored(self):
        """The reaper can read an ffmpeg a player's leaving, a take-over or a preemption has just
        killed: _finish() sets _finishing before it kills, and that channel did nothing wrong."""
        session = self._session(launched_mono=time.monotonic() - 30, fails_over=True)
        session._finishing = True
        with mock.patch.object(feed, '_queue_play') as queued, \
                mock.patch.object(feed, '_failover') as failover:
            feed._member_died(session, feed.REASON_FFMPEG_EXITED, 'exit -9')
        self.assertEqual((queued.call_count, failover.call_count), (0, 0))
        single = self._session(id='s2', launched_mono=time.monotonic() - 30, fails_over=False)
        with mock.patch.object(feed, '_queue_play') as queued, \
                mock.patch.object(feed, '_finish', return_value=False):
            feed._member_died(single, feed.REASON_FFMPEG_EXITED, 'exit -9')
        self.assertEqual(queued.call_count, 0)


class SportsScreenRuleTests(_FeedCase):
    """Which sports plays with nothing left go back to the screen, and why (dev/docs/BUGS.md
    2026-11-30 @ 04:21:57 PM): only a game whose channels this play failed on or could not
    seat; a game that is gone, blocked or left out still ends by name."""

    def _held(self, member, refused=()):
        session = mock.Mock(event_id=5)
        with mock.patch.object(feed, '_resolve_again',
                               return_value=None if member is None else feed.Play(1, 'x', member=member)):
            return feed._held_for(session, {}, set(refused))

    def test_why_a_play_waits(self):
        from app import sports_screen as ss
        self.assertEqual(self._held(mock.Mock(id=3)), ss.HELD_CHANNELS_FAILED)
        self.assertEqual(self._held(mock.Mock(id=3), refused=[3]), ss.HELD_NO_CONNECTION)
        self.assertIsNone(self._held(None))

    def test_the_screen_waits_its_own_rung(self):
        from app import sports_screen as ss
        proc = mock.Mock()
        proc.poll.return_value = None
        # The clip the reaper read is still the session's: one a swap replaced is not judged.
        session = mock.Mock(app=object(), recheck_due=False, _rechecking=False, live=True, proc=proc,
                            last_data_mono=time.monotonic(), stall_timeout=30.0,
                            last_recheck_mono=time.monotonic() - 40, recheck_seconds=60.0,
                            screen_held=ss.HELD_CHANNELS_FAILED, up_next_number=None, pip_row_id=None)
        with mock.patch.object(feed.threading, 'Thread') as thread:
            feed._check_waiting(session, proc, time.monotonic())
        self.assertEqual(thread.call_count, 0, 'asked again 40 s in, on a 60 s rung')
        session.last_recheck_mono = time.monotonic() - 61
        with mock.patch.object(feed.threading, 'Thread') as thread:
            feed._check_waiting(session, proc, time.monotonic())
        self.assertEqual(thread.call_count, 1)


class RingReaderTests(unittest.TestCase):
    """Who may read a play's ring across a move its TV asked for (dev/changelog/2328)."""

    def _held(self):
        ring = feed.Ring(feed.READ_CHUNK * 8, 0)
        ring.append(b'old')
        ring.hold_for_reader()
        ring.mark()
        ring.append(b'new')
        return ring

    def test_the_old_response_reads_up_to_the_new_source_and_no_further(self):
        ring = self._held()
        self.assertEqual(ring.take(0, reader=0), b'old')
        with self.assertRaises(feed.ReaderGone):
            ring.take(0, reader=0)
        self.assertFalse(ring.ends_with(0))
        self.assertEqual(ring.take_up(), 1)
        self.assertEqual(ring.take(0, reader=1), b'new')

    def test_what_is_left_of_the_old_channels_is_dropped(self):
        ring = self._held()
        ring.mark()
        ring.append(b'newest')
        self.assertEqual(ring.take_up(), 1)
        self.assertEqual((ring.size, ring.take(0, reader=1)), (6, b'newest'))
        with self.assertRaises(feed.ReaderGone):
            ring.take(0, reader=0)
        self.assertEqual((ring.ends_with(0), ring.ends_with(1)), (False, True))

    def test_nothing_is_held_without_a_move(self):
        ring = feed.Ring(feed.READ_CHUNK * 8, 0)
        ring.mark()
        ring.append(b'x')
        self.assertIsNone(ring.take_up())
        self.assertIs(ring.take(0, reader=0), feed.SOURCE_MARK)
        self.assertTrue(ring.ends_with(0))

    def test_a_tv_that_never_comes_back_reads_as_idle(self):
        self.assertGreater(self._held().untaken_age(time.monotonic() + 40), 30)

    def test_a_tv_that_has_just_come_back_does_not(self):
        ring = feed.Ring(feed.READ_CHUNK * 8, 0)
        ring.hold_for_reader()
        ring.mark()
        ring.append(b'new', now=time.monotonic() - 40)
        ring.take_up()
        self.assertLess(ring.untaken_age(), 1.0)


class HandMoveTests(_Relay):
    """Watching now's "Move to another channel" (output_feed.move_by_hand, dev/changelog/1675):
    a play moves off the channel it is on at a person's word and never comes back to it, and what
    else is kept about the channel it left is the stop-using dialog's answer (dev/changelog/1889):
    with Try it last everywhere it is passed over by everything else until its score adjustment
    is set back. When there is nowhere to go the play is left exactly as it was. The answer is
    kept BEFORE the move is asked for, so a refused move or one that ends the play keeps it
    (dev/docs/BUGS.md 2026-12-13 @ 07:17:52 PM, dev/changelog/2018)."""

    def _group(self, accounts=None):
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=accounts or other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        return other, a, b, group

    LAST = {'keep': 'last', 'reach': 'stream', 'reason': 'broadcast', 'note': ''}

    def _move(self, session, expect=200, **answer):
        resp = self.client.post(f'/api/iptv-output/plays/{session.id}/move', json={**self.LAST, **answer})
        self.assertEqual(resp.status_code, expect, resp.get_json())
        return resp.get_json()

    def test_a_move_puts_the_play_on_the_next_channel_and_marks_the_one_it_left(self):
        from app.database import Channel, ChannelEvent, CHANNEL_HEALTH_OVERRIDE_CHANGED
        other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        old_proc = receiver(session).proc
        body = self._move(session)
        self.assertTrue(body['success'])
        self.assertEqual(body['moved_to'], 'Feed b')
        self.assertIn('score adjustment of -100, so a merged channel, a game or a recording tries it last',
                      body['message'])
        self.assertEqual((body['moved'], body['kept'], body['warning']), (True, channel_avoids.KEPT_ADJUSTED, False))
        self.assertIsNotNone(old_proc.poll(), 'the channel it left is stopped')
        self.assertTrue(session.live)
        self.assertEqual((session.channel_id, session.account_id), (b.id, other.id))
        self.assertEqual(connlim._holders.get(other.id), [seat_holder(session)])
        self.assertEqual(connlim._holders.get(self.account.id, []), [])
        self.assertEqual(session.failovers, [('Feed a', 'Feed b', feed.REASON_MOVED_BY_HAND, self.account.name, 'Other')])
        self.assertEqual(feed.move_text(*session.failovers[0]),
                         'Moved from "Feed a" to "Feed b" by hand, from Watching now.')
        self.assertIn(a.id, session.failed_ids)
        before = session.bytes_sent
        self._read(resp, 2)
        self.assertGreater(session.bytes_sent, before, 'the same response plays on')
        db.session.expire_all()
        left = db.session.get(Channel, a.id)
        self.assertEqual(left.manual_health_adjustment, -100)
        self.assertIn('Tried last everywhere, from Watching now: I don\'t like the broadcast', left.manual_health_note)
        event = ChannelEvent.query.filter_by(channel_id=a.id,
                                             event_type=CHANNEL_HEALTH_OVERRIDE_CHANGED).one()
        self.assertIn('-100', event.detail)
        self.assertEqual(json.loads(event.extra_data)['reason'], 'broadcast')
        self.assertEqual(db.session.get(Channel, b.id).manual_health_adjustment, 0)
        group_event = ChannelGroupEvent.query.filter_by(group_id=group.id,
                                                        event_type=GROUP_VIEWER_FAILOVER).one()
        self.assertIn('by hand', group_event.detail)

    def test_a_move_that_is_reopened_ends_the_old_response_and_plays_on_the_new_one(self):
        """The old response gets nothing of the channel moved to: a provider's opening burst is
        the picture's head start, and it starts at a keyframe (dev/changelog/2328)."""
        _other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        arrived, append = [], session.ring.append

        def note(data, *args, **kwargs):
            arrived.append(data)
            append(data, *args, **kwargs)
        with mock.patch.object(session.ring, 'append', side_effect=note):
            body, status = play_moves.move(
                session, {'keep': 'play', 'reach': 'one', 'reason': 'broadcast', 'note': ''},
                'the TV "Den"', channel_avoids.SOURCE_TV, reopen=True)
            self.assertEqual((status, body['moved'], session.channel_id), (200, True, b.id))
            for _chunk in resp.response:
                pass
            _wait(lambda: arrived[-1] is not feed.SOURCE_MARK, 10)
        mark = max(i for i, data in enumerate(arrived) if data is feed.SOURCE_MARK)
        resp.close()
        self.assertTrue(session.live, 'the old response closing does not end the play')
        reader = session.ring.take_up()
        body = feed.stream(session, reader=reader)
        self.assertIs(next(body), arrived[mark + 1], 'the new channel is kept from its first byte')
        self.assertIsNone(session.ring.take_up(), 'once')
        body.close()
        self.assertFalse(session.live)
        self.assertEqual(session.reason, feed.REASON_CLIENT_GONE)

    def test_a_refused_move_holds_nothing_back(self):
        a = self._clip_channel('Feed a', clip='a.ts')
        group = make_group('One feed', members=[a])
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        with self.assertRaises(feed.FeedRefused):
            feed.move_by_hand(session.id, reopen=True)
        self.assertFalse(session.ring.holding)
        self._read(resp, 1)

    def test_a_tvs_move_says_so_and_names_the_account_when_both_copies_have_one_name(self):
        """dev/changelog/2302: a move asked from a paired TV was worded as one from Watching now,
        and a move between two copies of one name said "Moved from X to X"."""
        from app import play_moves
        from app.database import Channel, ChannelEvent, CHANNEL_HEALTH_OVERRIDE_CHANGED
        _other, a, b, group = self._group()
        b.name = 'Feed a'
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        body, status = play_moves.move(session, dict(self.LAST), 'the TV "Den"', channel_avoids.SOURCE_TV)
        self.assertEqual((status, body['moved']), (200, True), body)
        self.assertTrue(body['message'].startswith('Moved to "Feed a" on Other. '), body['message'])
        self.assertEqual(feed.move_text(*session.failovers[0]),
                         f'Moved from "Feed a" on {self.account.name} to "Feed a" on Other by hand, from the TV.')
        self.assertEqual(session.stretches[0].left_reason, feed.REASON_MOVED_BY_TV)
        self.assertEqual(feed.stretch_left_text(feed.REASON_MOVED_BY_TV),
                         'Moved to another channel by hand, from the TV.')
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, b.id).manual_health_adjustment, 0)
        event = ChannelEvent.query.filter_by(channel_id=a.id, event_type=CHANNEL_HEALTH_OVERRIDE_CHANGED).one()
        self.assertEqual(json.loads(event.extra_data)['source'], 'tv')
        timeline = ChannelGroupEvent.query.filter_by(group_id=group.id, event_type=GROUP_VIEWER_FAILOVER).one()
        self.assertIn(f'moved from "Feed a" on {self.account.name} to "Feed a" on Other: the copy it left was left '
                      f'by hand, from the TV.', timeline.detail)

    def test_a_tv_not_told_whole_reasons_hears_no_account_and_no_other_copies(self):
        """Which account a play is on and where its copies are is the owner's to see
        (dev/changelog/2292, 2302): a kept answer's reply counted and named them."""
        from app import play_moves
        _other, a, b, group = self._group()
        b.name = 'Feed a'
        third = self._clip_channel('Third copy', clip='a.ts', account=make_account('Third', max_connections=1))
        one_stream(a, third)
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        body, _status = play_moves.move(self._session(), {**self.LAST, 'keep': 'hide'}, 'the TV "Den"',
                                        channel_avoids.SOURCE_TV, whole=False)
        self.assertTrue(body['moved'], body)
        db.session.expire_all()
        self.assertTrue(db.session.get(type(a), third.id).hidden_override, 'the copy was hidden, and not said')
        self.assertEqual(body['message'], 'Moved to another copy of "Feed a". "Feed a" is hidden, and listed with '
                                          'your hidden channels.')

    def test_only_the_words_tell_a_tvs_move_from_the_websites(self):
        """A branch naming one of MOVED_BY_PERSON and not the others treats a TV's move as a failure:
        the waiting screen, the copies with no connection free."""
        import ast
        import inspect
        one_only = set()
        for fn in [n for n in ast.walk(ast.parse(inspect.getsource(feed))) if isinstance(n, ast.FunctionDef)]:
            for cmp in [n for n in ast.walk(fn) if isinstance(n, ast.Compare)]:
                if any(isinstance(n, ast.Name) and n.id in ('REASON_MOVED_BY_HAND', 'REASON_MOVED_BY_TV',
                                                                     'REASON_MOVED_ALONG')
                       for n in ast.walk(cmp)):
                    one_only.add(fn.name)
        self.assertEqual(one_only, {'_died_phrase', 'move_text'})

    def test_the_next_play_of_the_group_starts_on_the_channel_it_did_not_leave(self):
        _other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        self._move(self._session())
        resp.close()
        self.assertTrue(_wait(lambda: not feed.live_sessions(), 5))
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        self.assertEqual(self._session().channel_id, b.id,
                         'the -100 puts the channel it left below one scored 50')

    def test_a_second_move_never_returns_to_the_channel_it_left(self):
        _other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self._move(session)
        proc = receiver(session).proc
        body = self._move(session, expect=409, keep='play', reach='one', reason='picture')
        self.assertIn('No other channel', body['error'])
        self.assertIn('stays on "Feed b"', body['error'])
        self.assertIs(receiver(session).proc, proc)
        self.assertEqual(session.channel_id, b.id)
        self.assertEqual(len(session.failovers), 1)

    def test_with_nowhere_to_go_the_play_is_left_alone_and_the_answer_is_kept(self):
        """The answer is kept before the move is asked for, so a refused move keeps it and says both
        (dev/docs/BUGS.md 2026-12-13 @ 07:17:52 PM): the person can stop and tune in again."""
        from app.database import Channel
        other, a, b, group = self._group()
        self.assertTrue(connlim.try_acquire(other.id, 'recording', 4242))
        self.addCleanup(connlim.release, other.id, 'recording', 4242)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        proc = receiver(session).proc
        body = self._move(session)
        self.assertEqual((body['success'], body['moved'], body['warning']), (True, False, True))
        self.assertEqual(body['kept'], channel_avoids.KEPT_ADJUSTED)
        self.assertIn('"Feed a" now has a score adjustment of -100', body['message'])
        self.assertIn('It could not move: The only other channel that could play it now, "Feed b"', body['message'])
        self.assertIn('no connection free', body['message'])
        self.assertIsNone(proc.poll(), 'nothing was stopped')
        self.assertIs(receiver(session).proc, proc)
        self.assertEqual((session.channel_id, session.failovers, session.failed_ids), (a.id, [], set()))
        self.assertFalse(session._failing_over)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, a.id).manual_health_adjustment, -100)
        before = session.bytes_sent
        self._read(resp, 2)
        self.assertGreater(session.bytes_sent, before)

    def test_a_refused_move_with_hide_leaves_the_channel_hidden(self):
        """Hide it everywhere was chosen twice on a Spanish-audio channel and both moves were
        refused; nothing was kept and every retune went back to it (dev/docs/BUGS.md 2026-12-13 @
        07:17:52 PM)."""
        from app.database import Channel, ChannelAvoid
        other, a, b, group = self._group()
        self.assertTrue(connlim.try_acquire(other.id, 'recording', 4242))
        self.addCleanup(connlim.release, other.id, 'recording', 4242)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        body = self._move(session, keep='hide', reach='one', reason='language')
        self.assertEqual((body['moved'], body['kept']), (False, channel_avoids.KEPT_HIDDEN))
        self.assertIn('"Feed a" is hidden, and listed with your hidden channels.', body['message'])
        self.assertIn('It could not move', body['message'])
        self.assertEqual(session.channel_id, a.id)
        db.session.expire_all()
        self.assertTrue(db.session.get(Channel, a.id).hidden_override)
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual((ans.channel_id, ans.scope, ans.source), (a.id, 'all', 'move'))

    def test_just_this_play_with_nowhere_to_go_is_refused_as_before(self):
        from app.database import Channel, ChannelEvent
        other, a, b, group = self._group()
        self.assertTrue(connlim.try_acquire(other.id, 'recording', 4242))
        self.addCleanup(connlim.release, other.id, 'recording', 4242)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        body = self._move(session, expect=409, keep='play', reach='one', reason='picture')
        self.assertIn('no connection free', body['error'])
        self.assertEqual(session.channel_id, a.id)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, a.id).manual_health_adjustment, 0)
        self.assertEqual(ChannelEvent.query.filter_by(channel_id=a.id).count(), 0)

    def test_an_answer_that_cannot_be_kept_moves_nothing(self):
        """Save fails: the move is never asked for, so the dialog can stay open with the error."""
        from sqlalchemy.exc import SQLAlchemyError
        _other, a, _b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        proc = receiver(session).proc
        with mock.patch('app.channel_avoids.act', side_effect=SQLAlchemyError('disk on fire')):
            body = self._move(session, expect=503)
        self.assertIn('could not be saved, so nothing changed', body['error'])
        self.assertIs(receiver(session).proc, proc)
        self.assertEqual((session.channel_id, session.failovers), (a.id, []))

    def test_a_play_that_moved_by_itself_keeps_the_answer_for_the_channel_judged_and_stays(self):
        """The dialog names the channel it was opened on: when the play has since moved off it by
        itself, the answer is kept for that channel and the play is not moved again off one nobody
        judged (dev/changelog/2018)."""
        from app.database import Channel
        _other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self._move(session, keep='play', reach='one', reason='picture')
        self.assertEqual(session.channel_id, b.id)
        proc = receiver(session).proc
        body = self._move(session, channel_id=a.id)
        self.assertEqual((body['moved'], body['kept']), (False, channel_avoids.KEPT_ADJUSTED))
        self.assertIn('It had already moved to "Feed b" by itself.', body['message'])
        self.assertIs(receiver(session).proc, proc)
        self.assertEqual(session.channel_id, b.id)
        self.assertFalse(session._failing_over)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, a.id).manual_health_adjustment, -100)
        self.assertEqual(db.session.get(Channel, b.id).manual_health_adjustment, 0)

    def test_a_channel_left_keeps_the_game_it_played_not_the_one_on_now(self):
        """A sports play that moved on by itself to the next game keeps a channel it left off the
        game that channel carried (its stretch's event_id), never the game playing now."""
        from app.database import ChannelAvoid, SportsEvent, SportsLeague
        _other, a, b, group = self._group()
        league = SportsLeague(tsdb_id=9300, name='Pretend League', sport='Pretend Ball')
        db.session.add(league)
        db.session.flush()
        first, second = (SportsEvent(tsdb_id=9301 + i, league_id=league.id, name=n, start_at=datetime.utcnow(),
                                     local_date=datetime.utcnow().date()) for i, n in enumerate(('A vs B', 'C vs D')))
        db.session.add_all([first, second])
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self._move(session, keep='play', reach='one', reason='picture')
        with feed._lock:
            for leg in session.stretches:
                leg.event_id = first.id if leg.channel_id == a.id else second.id
        session.event_id = second.id
        proc = receiver(session).proc
        with mock.patch('app.scheduler.queue_sports_match'):
            body = self._move(session, channel_id=a.id, keep='game', reach='one', reason='wrong_game')
        self.assertEqual((body['moved'], body['kept']), (False, channel_avoids.KEPT_OFF))
        self.assertIn('"Feed a" is kept off A vs B.', body['message'])
        self.assertIs(receiver(session).proc, proc)
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual((ans.channel_id, ans.event_id), (a.id, first.id))

    def test_a_channel_the_play_was_never_on_is_refused_and_nothing_kept(self):
        from app.database import Channel
        _other, a, b, group = self._group()
        stranger = self._clip_channel('Stranger', clip='a.ts')
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        for bad in (stranger.id, 'x', True):
            with self.subTest(channel_id=bad):
                self._move(session, expect=409, channel_id=bad)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, stranger.id).manual_health_adjustment, 0)
        self.assertEqual(session.channel_id, a.id)

    def test_a_move_goes_past_a_channel_on_a_full_account_to_one_with_a_connection_free(self):
        """The pick's own preference for a free account (resolve_play, dev/changelog/1642) is
        what passes "Feed b" over; the move must not refuse on the better-ranked full one."""
        other = make_account('Other', max_connections=1)
        third = make_account('Third', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        c = self._clip_channel('Feed c', clip='b.ts', account=third)
        a.health_score, b.health_score, c.health_score = 90.0, 50.0, 30.0
        group = make_group('Game feeds', members=[a, b, c])
        db.session.commit()
        self.assertTrue(connlim.try_acquire(other.id, 'recording', 4242))
        self.addCleanup(connlim.release, other.id, 'recording', 4242)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        body = self._move(session)
        self.assertEqual(body['moved_to'], 'Feed c')
        self.assertEqual((session.channel_id, session.account_id), (c.id, third.id))
        self.assertEqual(connlim._holders.get(third.id), [seat_holder(session)])

    def test_an_error_after_the_old_channel_stopped_ends_the_play_by_name(self):
        from unittest import mock
        other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        old_proc = receiver(session).proc
        with mock.patch.object(feed, '_launch', side_effect=RuntimeError('boom')):
            body = self._move(session)
        self.assertEqual((body['moved'], body['kept'], body['warning']), (False, channel_avoids.KEPT_ADJUSTED, True))
        self.assertIn('"Feed a" now has a score adjustment of -100', body['message'])
        self.assertIn('Nothing else would start, so the play ended.', body['message'])
        self.assertIn('boom', body['message'])
        self.assertIsNotNone(old_proc.poll())
        self.assertFalse(session.live, 'a play with no ffmpeg is never reaped, so it is ended here')
        self.assertEqual(session.reason, feed.REASON_LAUNCH_FAILED)
        self.assertEqual(connlim._holders.get(self.account.id, []), [])
        self.assertFalse(session._failing_over)
        self.assertFalse(session._swap_lock.locked())

    def test_a_move_on_the_same_account_keeps_its_seat(self):
        self.account.max_connections = 1
        _other, a, b, group = self._group(accounts=self.account)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        # The move waits out the settle on the full account; how long it waits is
        # SettleAndScoreRuleTests' subject.
        with mock.patch.object(feed, 'SETTLE_SECONDS', 0.3):
            self._move(session)
        self.assertEqual((session.channel_id, session.account_id), (b.id, self.account.id))
        self.assertEqual(connlim._holders.get(self.account.id), [seat_holder(session)])

    def test_a_move_marks_every_copy_of_the_stream_it_left_but_not_the_one_playing(self):
        from app.database import Channel, ChannelEvent, CHANNEL_HEALTH_OVERRIDE_CHANGED
        other, a, b, group = self._group()
        third = make_account('Third', max_connections=1)
        fourth = make_account('Fourth', max_connections=1)
        a_copy = self._clip_channel('Feed a', clip='a.ts', account=third)
        a_marked = self._clip_channel('Feed a', clip='a.ts', account=fourth)
        a_marked.manual_health_adjustment = -100
        one_stream(a, a_copy, a_marked)
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        body = self._move(session)
        self.assertEqual(session.channel_id, b.id, 'a copy of the stream it left is tried last')
        self.assertIn('1 other copy of its stream was given the same.', body['message'])
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, a.id).manual_health_adjustment, -100)
        copy = db.session.get(Channel, a_copy.id)
        self.assertEqual(copy.manual_health_adjustment, -100)
        event = ChannelEvent.query.filter_by(channel_id=a_copy.id,
                                             event_type=CHANNEL_HEALTH_OVERRIDE_CHANGED).one()
        self.assertIn('Tried last everywhere', event.detail)
        self.assertEqual(ChannelEvent.query.filter_by(
            channel_id=a_marked.id, event_type=CHANNEL_HEALTH_OVERRIDE_CHANGED).count(), 0,
            'one already marked is written nothing')
        self.assertEqual(db.session.get(Channel, b.id).manual_health_adjustment, 0)

    def _plain_with_copies(self):
        second = make_account('Second', max_connections=1)
        third = make_account('Third', max_connections=1)
        ch = self._clip_channel('HBO', clip='a.ts')
        copy = self._clip_channel('HBO', clip='b.ts', account=second)
        copy3 = self._clip_channel('HBO', clip='b.ts', account=third)
        # The channel shows as its lead carrier, the best-scored row.
        ch.health_score = 90.0
        copy.health_score, copy3.health_score = 80.0, 60.0
        ch.in_guide = True
        one_stream(ch, copy, copy3)
        db.session.commit()
        return ch, copy, copy3, second

    def test_a_plain_channels_move_for_one_row_goes_to_a_copy_and_marks_only_the_row_left(self):
        from app.database import Channel
        ch, copy, copy3, second = self._plain_with_copies()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(feed.move_offer(session), feed.MOVE_OFFERED)
        body = self._move(session, reach='one', reason='picture')
        self.assertEqual((session.channel_id, session.account_id), (copy.id, second.id))
        self.assertNotIn('other copy', body['message'])
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, ch.id).manual_health_adjustment, -100)
        self.assertEqual(db.session.get(Channel, copy3.id).manual_health_adjustment, 0)
        self.assertEqual(db.session.get(Channel, copy.id).manual_health_adjustment, 0,
                         'nobody has said the copy now playing is bad')
        resp.close()
        self.assertTrue(_wait(lambda: not feed.live_sessions(), 5))
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        self.assertEqual(self._session().channel_id, copy.id,
                         'the row marked bad no longer leads its stream, so the channel\'s '
                         'next play starts on the best-scored row')

    def test_an_answer_for_every_copy_never_moves_to_a_copy(self):
        """An answer kept for every copy says the stream is not wanted (dev/changelog/1889), so the
        play does not move to another account's copy of it: a plain channel, whose only other rows
        are copies, is refused before anything moves. The answer was kept first, so every copy
        has it (dev/changelog/2018)."""
        from app.database import Channel
        ch, copy, copy3, _second = self._plain_with_copies()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        proc = receiver(session).proc
        body = self._move(session)
        self.assertFalse(body['moved'])
        self.assertIn('It could not move: No other channel', body['message'])
        self.assertIn('2 other copies of its stream were given the same.', body['message'])
        self.assertIs(receiver(session).proc, proc)
        self.assertEqual((session.channel_id, session.failed_ids), (ch.id, set()))
        db.session.expire_all()
        for cid in (ch.id, copy.id, copy3.id):
            self.assertEqual(db.session.get(Channel, cid).manual_health_adjustment, -100)

    def test_a_group_move_for_every_copy_passes_the_copies_over(self):
        from app.database import ChannelAvoid
        other = make_account('Other', max_connections=1)
        third = make_account('Third', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        a_copy = self._clip_channel('Feed a', clip='a.ts', account=other)
        c = self._clip_channel('Feed c', clip='b.ts', account=third)
        a.health_score, a_copy.health_score, c.health_score = 90.0, 80.0, 30.0
        one_stream(a, a_copy)
        group = make_group('Game feeds', members=[a, a_copy, c])
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        body = self._move(session, keep='all', reach='stream', reason='language', expect=409)
        self.assertIn('not of a game', body['error'])
        body = self._move(session, keep='hide', reach='stream', reason='language')
        self.assertEqual(session.channel_id, c.id, 'the copy of the stream left is passed over')
        self.assertEqual(body['kept'], channel_avoids.KEPT_HIDDEN)
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual((ans.channel_id, ans.reach), (a.id, 'stream'))

    def test_a_kept_answer_on_a_plays_game_queues_a_match_run(self):
        """A move that keeps an answer rejects listings, which can move a game's start: it queues
        a match run, as Remove does (dev/changelog/1889)."""
        from unittest import mock
        from app.database import ChannelAvoid, SportsEvent, SportsLeague, SportsMatch
        league = SportsLeague(tsdb_id=9100, name='Pretend League', sport='Pretend Ball')
        db.session.add(league)
        db.session.flush()
        event = SportsEvent(tsdb_id=9101, league_id=league.id, name='A vs B', start_at=datetime.utcnow(),
                            local_date=datetime.utcnow().date())
        db.session.add(event)
        a = self._clip_channel('Feed a', clip='a.ts')
        db.session.flush()
        db.session.add(SportsMatch(event_id=event.id, provider_channel_id=_pc_of(a), kind='guide', strength='strong',
                                   airing='first', reason='x', program_start_time=event.start_at, title_key='a'))
        db.session.commit()
        with mock.patch('app.scheduler.queue_sports_match') as queued:
            done = channel_avoids.keep_off_channel('league', a.id, 'one', 'language', '', channel_avoids.SOURCE_MOVE,
                                                   event_id=event.id, where='Watching now')
        self.assertEqual(done.outcome, channel_avoids.KEPT_OFF)
        self.assertEqual(done.kept_off, 'Every Pretend League game')
        self.assertEqual(queued.call_count, 1)
        db.session.expire_all()
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual((ans.scope, ans.league_id, ans.source), ('league', league.id, 'move'))
        self.assertEqual(SportsMatch.query.one().avoid_id, ans.id)

    def test_just_this_play_moves_and_writes_nothing(self):
        """Just this play (dev/changelog/1889, the start for a play with no game, 2296): the play's own failed_ids
        keeps it off the channel, and nothing else is written."""
        from app.database import Channel, ChannelAvoid, ChannelEvent
        _other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        body = self._move(session, keep='play', reach='one', reason='picture')
        self.assertEqual((body['moved'], body['kept']), (True, None))
        self.assertIn('Nothing else changes', body['message'])
        self.assertEqual(session.channel_id, b.id)
        self.assertIn(a.id, session.failed_ids)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, a.id).manual_health_adjustment, 0)
        self.assertEqual(ChannelEvent.query.filter_by(channel_id=a.id).count(), 0)
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_an_unusable_answer_is_refused_before_the_play_moves(self):
        """No reason, Something else with no reminder, or a game's scope on a play of no game: the
        play stays where it is."""
        _other, a, _b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        proc = receiver(session).proc
        for answer, status in (({'reason': ''}, 400), ({'reason': 'other', 'note': ' '}, 400),
                               ({'keep': 'league'}, 409), ({'keep': 'nope'}, 400)):
            with self.subTest(answer=answer):
                self._move(session, expect=status, **answer)
        self.assertIs(receiver(session).proc, proc)
        self.assertEqual((session.channel_id, session.failovers), (a.id, []))

    def test_hide_it_everywhere_hides_the_channel_left_only_with_one_reach(self):
        from app.database import Channel, ChannelAvoid
        _other, a, b, group = self._group()
        third = make_account('Third', max_connections=1)
        a_copy = self._clip_channel('Feed a', clip='a.ts', account=third)
        one_stream(a, a_copy)
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        body = self._move(session, keep='hide', reach='one', reason='picture')
        self.assertEqual(body['kept'], channel_avoids.KEPT_HIDDEN)
        db.session.expire_all()
        self.assertTrue(db.session.get(Channel, a.id).hidden_override)
        self.assertIsNone(db.session.get(Channel, a_copy.id).hidden_override)
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual((ans.channel_id, ans.scope, ans.reach, ans.source), (a.id, 'all', 'one', 'move'))

    def test_move_options_name_the_play_account_and_the_stream(self):
        other, a, b, group = self._group()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        body = self.client.get(f'/api/iptv-output/plays/{session.id}/move-options').get_json()
        self.assertTrue(body['success'], body)
        self.assertIsNone(body['game'])
        self.assertEqual(body['play_account']['id'], self.account.id)
        self.assertEqual(body['streams'][0]['channel_id'], a.id)
        codes = [r['code'] for r in body['reasons']]
        self.assertIn('wrong_show', codes)
        self.assertNotIn('wrong_game', codes)
        self.assertEqual(body['keep_default'], 'play')
        self.assertEqual(self.client.get('/api/iptv-output/plays/nope/move-options').status_code, 404)

    def test_move_options_start_a_play_with_a_game_on_this_game(self):
        """dev/changelog/2296: a person flipping between channels who chose
        Just this play would come straight back to the bad one, so a play with a game starts on
        This game, on the website and a TV alike. Just this play is still offered."""
        from app.database import SportsEvent, SportsLeague
        _other, _a, _b, group = self._group()
        league = SportsLeague(tsdb_id=9200, name='Pretend League', sport='Pretend Ball')
        db.session.add(league)
        db.session.flush()
        event = SportsEvent(tsdb_id=9201, league_id=league.id, name='A vs B', start_at=datetime.utcnow(),
                            local_date=datetime.utcnow().date())
        db.session.add(event)
        db.session.commit()
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        session = self._session()
        session.event_id = event.id
        body = self.client.get(f'/api/iptv-output/plays/{session.id}/move-options').get_json()
        self.assertTrue(body['success'], body)
        self.assertEqual(body['game']['name'], 'A vs B')
        self.assertEqual(body['keep_default'], 'game')

    def test_a_single_channel_says_there_is_nowhere_to_go(self):
        from app.database import Channel
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(feed.move_offer(session), feed.MOVE_NOWHERE)
        self.assertEqual(session.to_dict()['move_why'], feed.MOVE_NOWHERE_TEXT)
        proc = receiver(session).proc
        body = self._move(session, expect=409)
        self.assertIn('single channel', body['error'])
        self.assertIs(receiver(session).proc, proc)
        db.session.expire_all()
        self.assertEqual(db.session.get(Channel, ch.id).manual_health_adjustment, 0)


class MoveOfferTests(_FeedCase):
    """What Watching now offers a play built by hand, with no ffmpeg (dev/changelog/1675)."""

    def _session(self, **kw):
        fields = dict(id=f'm{time.monotonic_ns()}', feed_id=2, label='group 1 (Game)',
                      client='10.0.0.2', group_id=1, channel_id=1, channel_name='One',
                      account_id=self.account.id, ring=feed.Ring(1024, 0),
                      started_mono=time.monotonic(), fails_over=True,
                      state=feed.STATE_STREAMING)
        fields.update(kw)
        session = feed.RelaySession(**fields)
        with feed._lock:
            feed._sessions[session.id] = session
        return session

    def test_each_kind_of_play_gets_its_own_answer(self):
        self.assertEqual(feed.move_offer(self._session()), feed.MOVE_OFFERED)
        self.assertEqual(feed.move_offer(self._session(fails_over=False)), feed.MOVE_NOWHERE)
        self.assertEqual(feed.move_offer(self._session(state=feed.STATE_WAITING)),
                         feed.MOVE_NO_CHANNEL)
        self.assertEqual(feed.move_offer(self._session(state=feed.STATE_SHOWING)),
                         feed.MOVE_NO_CHANNEL)
        self.assertEqual(feed.move_offer(self._session(state=feed.STATE_STOPPED)),
                         feed.MOVE_NO_CHANNEL)
        with self.assertRaises(ValueError):
            feed.move_offer(self._session(state='SOMETHING_NEW'))

    def test_a_play_already_changing_channel_is_refused_and_left_alone(self):
        session = self._session(app=self.t.app, proc=object())
        self.addCleanup(setattr, session, 'proc', None)
        session._failing_over = True
        resp = self.client.post(f'/api/iptv-output/plays/{session.id}/move',
                                json={'keep': 'play', 'reach': 'one', 'reason': 'picture'})
        self.assertEqual(resp.status_code, 409)
        self.assertIn('changing channel', resp.get_json()['error'])
        self.assertTrue(session._failing_over, 'the failover in flight still owns its flag')
        self.assertEqual(session.failovers, [])

    def test_an_unknown_play_is_404(self):
        resp = self.client.post('/api/iptv-output/plays/nope/move')
        self.assertEqual(resp.status_code, 404)


class SportsRelayTests(_Relay):
    """A sports channel through the relay (app/sports_feed.py, dev/changelog/1517): it plays the
    channel whose guide lists the game, and a dead one is replaced by another carrying the same
    game, with no group to log against."""

    def _team_channel(self, *clip_names, scores=(90.0, 50.0)):
        from app import sports_feed
        from app.database import SportsEvent, SportsFollow, SportsLeague
        now = datetime.utcnow()
        league = SportsLeague(tsdb_id=9001, name='Pretend League', match_terms='[]')
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        start = now - timedelta(minutes=30)
        event = SportsEvent(tsdb_id=7001, league_id=league.id, name='g', home_team_id=101, away_team_id=102,
                            home_name='Ironvale Bears', away_name='Harborview Gulls', start_at=start,
                            local_date=start.date())
        db.session.add(event)
        db.session.flush()
        members = []
        for clip, score in zip(clip_names, scores):
            account = self.account if not members else make_account(f'Other {len(members)}', max_connections=1)
            ch = self._clip_channel(f'Local {clip}', clip=clip, account=account)
            ch.health_score = score
            make_guide_match(event, ch, start, title='g', reason='r')
            members.append(ch)
        db.session.commit()
        sports_feed.set_team_channel(league.id, 101, True)
        from app.database import SportsFeedChannel
        return feed.feed_id_for_sports(SportsFeedChannel.query.one().id), members

    def test_a_dead_channel_is_replaced_by_another_carrying_the_game(self):
        feed_id, (a, b) = self._team_channel('a.ts', 'b.ts')
        resp = self._play(feed_id)
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        self.assertIsNone(session.group_id)
        self.assertIn('Harborview Gulls at Ironvale Bears', session.label)
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers) and session.channel_id == b.id, 15), session)
        self.assertTrue(session.live)
        self.assertEqual(connlim._holders.get(b.account_id), [seat_holder(session)])
        self.assertEqual(connlim._holders.get(self.account.id, []), [])
        before = session.bytes_sent
        self._read(resp, 2)
        self.assertGreater(session.bytes_sent, before)
        self.assertEqual(ChannelGroupEvent.query.count(), 0, 'a sports channel is not a group')

    def test_a_failover_stays_on_the_game_the_play_started_on(self):
        from app.database import SportsEvent
        feed_id, (a, b) = self._team_channel('a.ts', 'b.ts')
        resp = self._play(feed_id)
        self._read(resp, 1)
        session = self._session()
        first = SportsEvent.query.one()
        self.assertEqual(session.event_id, first.id)
        # The team's next game starts being listed, on a healthier channel, while this play runs.
        start = datetime.utcnow() - timedelta(minutes=1)
        later = SportsEvent(tsdb_id=7002, league_id=first.league_id, name='h', home_team_id=103,
                            away_team_id=101, home_name='Northgate Panthers', away_name='Ironvale Bears',
                            start_at=start, local_date=start.date())
        db.session.add(later)
        db.session.flush()
        c = self._clip_channel('Local c', clip='a.ts', account=make_account('Third', max_connections=1))
        c.health_score = 99.0
        make_guide_match(later, c, start, title='h', reason='r')
        db.session.commit()
        self.assertEqual(feed.resolve_play(feed_id).member.id, c.id, 'a new tune-in gets the later game')
        receiver(session).proc.kill()
        self.assertTrue(_wait(lambda: bool(session.failovers), 15), session)
        self.assertEqual(session.channel_id, b.id)

    def test_a_move_by_hand_goes_past_a_channel_on_a_full_account(self):
        """dev/docs/BUGS.md 2026-12-13 @ 03:20:25 PM: a game's play could not be moved off a
        channel in the wrong language because the next channel down was on a full account, while
        a channel further down, on an account with a connection free, carried the same game. The
        refusal also threw away the person's answer, so the channel was never hidden."""
        from app.database import Channel
        feed_id, (a, b, c) = self._team_channel('a.ts', 'b.ts', 'a.ts', scores=(90.0, 50.0, 30.0))
        self.assertTrue(connlim.try_acquire(b.account_id, 'recording', 4242))
        self.addCleanup(connlim.release, b.account_id, 'recording', 4242)
        resp = self._play(feed_id)
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, a.id)
        body = self.client.post(f'/api/iptv-output/plays/{session.id}/move',
                                json={'keep': 'hide', 'reach': 'one', 'reason': 'picture', 'note': ''})
        self.assertEqual(body.status_code, 200, body.get_json())
        self.assertEqual(body.get_json()['moved_to'], c.name)
        self.assertEqual((session.channel_id, session.account_id), (c.id, c.account_id))
        self.assertEqual(connlim._holders.get(c.account_id), [seat_holder(session)])
        db.session.expire_all()
        self.assertTrue(db.session.get(Channel, a.id).hidden, 'the answer was kept once the play moved')

    def test_a_move_by_hand_with_every_other_channel_full_names_them_and_stays(self):
        feed_id, (a, b, c) = self._team_channel('a.ts', 'b.ts', 'a.ts', scores=(90.0, 50.0, 30.0))
        for i, ch in enumerate((b, c)):
            self.assertTrue(connlim.try_acquire(ch.account_id, 'recording', 4242 + i))
            self.addCleanup(connlim.release, ch.account_id, 'recording', 4242 + i)
        resp = self._play(feed_id)
        self._read(resp, 1)
        session = self._session()
        proc = receiver(session).proc
        body = self.client.post(f'/api/iptv-output/plays/{session.id}/move',
                                json={'keep': 'play', 'reach': 'one', 'reason': 'picture', 'note': ''})
        self.assertEqual(body.status_code, 409)
        error = body.get_json()['error']
        self.assertIn('The 2 other channels that could play it now are on 2 accounts, none with a '
                      'connection free', error)
        self.assertIn(f'the first is "{b.name}" on Other 1', error)
        self.assertIn(f'stays on "{a.name}"', error)
        self.assertIs(receiver(session).proc, proc)
        self.assertEqual((session.channel_id, session.failovers), (a.id, []))
        self.assertNotIn(b.id, session.failed_ids, 'a refused move leaves nothing behind')

    def test_nothing_left_carrying_the_game_goes_back_to_the_waiting_screen(self):
        """dev/docs/BUGS.md 2026-11-30 @ 04:21:57 PM: a sports play whose game's channels had all
        failed ended, and the player had to tune in again, where a recording of the game waits and
        tries again (dev/changelog/1793). It now waits on its waiting screen, its seat given back,
        and asks again on the recorder's dead-stream ladder."""
        from app import sports_screen as ss
        feed_id, (a,) = self._team_channel('a.ts')
        resp = self._play(feed_id)
        self._read(resp, 1)
        session = self._session()
        receiver(session).proc.kill()
        # The note is written after the screen and its ladder step: `waiting` alone is set first,
        # under the lock, and reading the rest on it raced their writes (dev/docs/BUGS.md
        # 2026-12-01 @ 03:38:16 PM).
        self.assertTrue(_wait(lambda: 'went back to the waiting screen' in feed.play_notes(session), 15),
                        session.to_dict())
        self.assertTrue(session.waiting)
        self.assertTrue(session.live)
        self.assertEqual(session.screen_held, ss.HELD_CHANNELS_FAILED)
        self.assertEqual(session.failed_rounds, 1)
        self.assertEqual(session.recheck_seconds, 60.0, 'the first rung of the ladder is a minute')
        self.assertIsNone(session.channel_id)
        self.assertEqual(connlim._holders.get(self.account.id, []), [])
        self.assertIn('went back to the waiting screen', feed.play_notes(session))
        self.assertFalse(session.counted, 'a play on its waiting screen holds no slot')

        # Its turn on the ladder: the game's channels are tried again, and the game comes back.
        with feed._lock:
            session.recheck_due = True
        self.assertTrue(_wait(lambda: session.state == feed.STATE_STREAMING, 20), session.to_dict())
        self.assertEqual(session.channel_id, a.id)
        self.assertEqual(session.recheck_seconds, feed.SCREEN_RECHECK_SECONDS)

    def test_a_freed_seat_never_cuts_the_ladder_short(self):
        """A play waiting because its game's channels all failed is not one a free seat helps."""
        from app import sports_screen as ss
        session = mock.Mock(live=True, waiting=True, on_card=False,
                            screen_held=ss.HELD_CHANNELS_FAILED, recheck_due=False)
        held = mock.Mock(live=True, waiting=True, on_card=False,
                         screen_held=ss.HELD_NO_CONNECTION, recheck_due=False)
        with feed._lock:
            feed._sessions.update({'failed': session, 'held': held})
        try:
            feed.recheck_waiting(held_only=True)
        finally:
            with feed._lock:
                feed._sessions.pop('failed')
                feed._sessions.pop('held')
        self.assertFalse(session.recheck_due)
        self.assertTrue(held.recheck_due)

    def test_the_ladder_is_the_recorders(self):
        from app import sports_screen as ss
        session = mock.Mock(screen_held=ss.HELD_CHANNELS_FAILED)
        rungs = []
        for rounds in (1, 2, 3, 4, 5):
            session.failed_rounds = rounds
            rungs.append(feed._recheck_interval(session, {'watchdog': {
                'dead_stream_retry_max_delay_minutes': 10}}))
        self.assertEqual(rungs, [60.0, 120.0, 300.0, 600.0, 600.0])
        session.screen_held = None
        self.assertEqual(feed._recheck_interval(session, {}), feed.SCREEN_RECHECK_SECONDS)


# ── Redirect mode ──────────────────────────────────────────────────────────────────────────

class RedirectModeTests(_FeedCase):
    FEED = _feed_cfg(mode='redirect')

    def test_a_play_is_a_302_to_the_member_chosen_now(self):
        a = make_channel(self.account, name='A')
        b = make_channel(self.account, name='B')
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('G', members=[a, b])
        db.session.commit()
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_for_group(group.id)}.ts')
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers['Location'], a.stream_url)
        a.health_score = 10.0
        db.session.commit()
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_for_group(group.id)}.ts')
        self.assertEqual(resp.headers['Location'], b.stream_url)
        self.assertEqual(feed.live_sessions(), [], 'nothing flows through ChannelBin')
        self.assertEqual([r['channel_id'] for r in feed.recent_redirects()], [b.id, a.id])
        # Home's Watching now says what it cannot see; the tune-ins are on IPTV Output's
        # Activity tab (mockup 92, dev/changelog/1992).
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('In redirect mode ChannelBin cannot see who is watching', html)
        self.assertNotIn('group ' + str(group.id) + ' (G)', html)

    def test_held_seats_are_subtracted_where_a_connection_is_taken(self):
        self.t.sandbox_config(_feed_cfg(mode='redirect', held_seats={str(self.account.id): 1}))
        self.assertFalse(connlim.try_acquire(self.account.id, 'recording', 1))
        self.t.sandbox_config(_feed_cfg(mode='proxy', held_seats={str(self.account.id): 1}))
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 1))
        connlim.release(self.account.id, 'recording', 1)
        self.t.sandbox_config(_feed_cfg(mode='redirect', held_seats={str(self.account.id): 1},
                                        enabled=False))
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 1))
        connlim.release(self.account.id, 'recording', 1)


# ── Mixed mode (dev/changelog/1536) ────────────────────────────────────────────────────────

class MixedModeDecisionTests(unittest.TestCase):
    def test_relays_is_decided_by_the_feed_id_kind(self):
        ch, grp, sp = feed.feed_id_for_channel(3), feed.feed_id_for_group(3), feed.feed_id_for_sports(3)
        self.assertEqual([feed.relays({'mode': 'proxy'}, f) for f in (ch, grp, sp)], [True, True, True])
        self.assertEqual([feed.relays({'mode': 'mixed'}, f) for f in (ch, grp, sp)], [False, True, True])
        self.assertEqual([feed.relays({'mode': 'redirect'}, f) for f in (ch, grp, sp)], [False, False, False])
        self.assertTrue(feed.relays({'mode': 'nonsense'}, ch), 'an unknown mode is proxy, as mode_of says')
        self.assertIn('mixed', feed.MODES)


class MixedModeHeldSeatTests(_FeedCase):
    """In mixed mode the held seats are the IPTV players': a relayed play ("viewer") is never
    kept off one, and one it sits on is not taken from recordings a second time."""

    def _mixed(self, account, held, connections):
        account.max_connections = connections
        db.session.commit()
        self.t.sandbox_config(_feed_cfg(mode='mixed', held_seats={str(account.id): held}))

    def _seat(self, kind, holder):
        self.assertTrue(connlim.try_acquire(self.account.id, kind, holder), (kind, holder))
        self.addCleanup(connlim.release, self.account.id, kind, holder)

    def test_held_seats_apply_in_mixed_mode(self):
        self._mixed(self.account, held=1, connections=1)
        self.assertFalse(connlim.try_acquire(self.account.id, 'recording', 1))

    def test_a_relayed_play_may_use_a_held_seat(self):
        self._mixed(self.account, held=1, connections=1)
        self._seat('viewer', 'v1')

    def test_a_relayed_play_on_a_held_seat_leaves_the_other_seat_to_recordings(self):
        self._mixed(self.account, held=1, connections=2)
        self._seat('viewer', 'v1')
        self._seat('recording', 7)
        self.assertFalse(connlim.try_acquire(self.account.id, 'recording', 8), 'two seats, both used')

    def test_a_recording_never_ends_a_play_sitting_on_a_held_seat(self):
        from app.recorder import _try_acquire_slot_with_preemption
        self._mixed(self.account, held=1, connections=1)
        self._seat('viewer', 'v1')
        rec = make_recording(status='SCHEDULED', name='Held', channel_id=None)
        db.session.commit()
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)
        self.assertEqual(connlim.preempt_viewers_for_slot(self.account.id), [])
        self.assertFalse(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
        self.assertEqual(connlim._holders.get(self.account.id), [('viewer', 'v1')])

    def test_only_the_plays_beyond_the_held_seats_are_preempted(self):
        self._mixed(self.account, held=1, connections=2)
        self._seat('viewer', 'v1')
        self._seat('viewer', 'v2')
        self.assertFalse(connlim.try_acquire(self.account.id, 'recording', 9))
        self.assertEqual(connlim.preempt_viewers_for_slot(self.account.id), [('v2', self.account.id)])
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 9))
        connlim.release(self.account.id, 'recording', 9)

    def test_a_recording_waiting_on_held_seats_says_so(self):
        """DESIGN-output-feed.md 5.3 promised it; the wait blamed "another recording"."""
        from app.recorder import _slot_wait_reason
        self.assertIn('in use by another recording', _slot_wait_reason(self.account.id))
        self._mixed(self.account, held=1, connections=1)
        why = _slot_wait_reason(self.account.id)
        self.assertIn('1 connection is left alone for IPTV players', why)
        self.assertNotIn('another recording', why)
        self.t.sandbox_config(_feed_cfg(mode='redirect', held_seats={str(self.account.id): 1}))
        self.assertIn('left alone for IPTV players', _slot_wait_reason(self.account.id))

    def test_a_recordings_seat_standing_counts_a_play_on_a_held_seat_as_in_its_way(self):
        """dev/changelog/1642: a play on a held seat is never preempted (dev/changelog/1536), so
        an account whose only seat it holds is full for a recording, not "free by cutting it
        off" - and one with a second seat is free outright."""
        self._mixed(self.account, held=1, connections=1)
        self._seat('viewer', 'v1')
        self.assertEqual(connlim.seat_standing([self.account.id], 'recording'),
                         {self.account.id: connlim.SEAT_NONE})
        self._mixed(self.account, held=1, connections=2)
        self.assertEqual(connlim.seat_standing([self.account.id], 'recording'),
                         {self.account.id: connlim.SEAT_FREE})
        self._seat('viewer', 'v2')
        self.assertEqual(connlim.seat_standing([self.account.id], 'recording'),
                         {self.account.id: connlim.SEAT_BY_CUTTING_VIEWER})

    def test_recent_plays_offers_both_kinds_a_mixed_output_writes(self):
        from app.output_feed_view import _recent
        from app.database import FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, FEED_PLAY_REFUSED
        with self.t.app.test_request_context('/iptv-output'):
            chips = _recent({}, feed.MODE_MIXED, {}, {}, datetime.utcnow(), None, False)['chips']
        self.assertEqual([c['key'] for c in chips],
                         ['all', FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, FEED_PLAY_REFUSED])

    def test_proxy_mode_still_preempts_every_viewer(self):
        self.account.max_connections = 1
        db.session.commit()
        self.t.sandbox_config(_feed_cfg(mode='proxy', held_seats={str(self.account.id): 1}))
        self._seat('viewer', 'v1')
        self.assertEqual(connlim.preempt_viewers_for_slot(self.account.id), [('v1', self.account.id)])


class MixedModeRouteTests(_Relay):
    FEED = _feed_cfg(mode='mixed')

    def test_a_plain_channel_is_redirected_and_a_group_is_relayed(self):
        plain = self._clip_channel('Plain')
        plain.in_guide = True
        member = self._clip_channel('Member', clip='b.ts')
        group = make_group('G', members=[member])
        db.session.commit()
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(plain)}.ts')
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers['Location'], plain.stream_url)
        self.assertEqual([r['channel_id'] for r in feed.recent_redirects()], [plain.id])
        self.assertEqual(feed.live_sessions(), [])
        resp = self._play(feed.feed_id_for_group(group.id))
        self.assertEqual(resp.mimetype, 'video/mp2t')
        self._read(resp, 1)
        session = self._session()
        self.assertEqual(session.channel_id, member.id)
        self.assertEqual(connlim._holders.get(self.account.id), [seat_holder(session)])

    def test_a_recording_ends_only_the_play_beyond_the_held_seats(self):
        from app.recorder import _try_acquire_slot_with_preemption
        self.account.max_connections = 2
        db.session.commit()
        self.t.sandbox_config(_feed_cfg(mode='mixed', held_seats={str(self.account.id): 1}))
        a = self._clip_channel('A')
        b = self._clip_channel('B', clip='b.ts')
        ga, gb = make_group('GA', members=[a]), make_group('GB', members=[b])
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=a.id)
        db.session.commit()
        self._read(self._play(feed.feed_id_for_group(ga.id)), 1)
        first = feed.live_sessions()[0]
        self._read(self._play(feed.feed_id_for_group(gb.id)), 1)
        second = [s for s in feed.live_sessions() if s is not first][0]
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)
        self.assertTrue(first.live, 'the play on the held seat plays on')
        # A group's play is moved rather than ended when it can be; with nowhere to go, the
        # move ends it by the same name (dev/changelog/1642).
        self.assertTrue(_wait(lambda: not second.live, 10))
        self.assertEqual(second.reason, feed.REASON_PREEMPTED)
        self.assertTrue(_wait(lambda: _fresh_count(
            lambda: Alert.query.filter_by(alert_type='VIEWER_PREEMPTED')) == 1, 5),
            'the move thread has finished with the play before the test tears down')
        self.assertEqual(sorted(map(str, connlim._holders.get(self.account.id))),
                         sorted(map(str, [seat_holder(first), ('recording', rec.id)])))

    def test_the_page_dashboard_and_readiness_say_how_each_plays(self):
        from html import unescape
        plain = self._clip_channel('Plain')
        plain.in_guide = True
        member = self._clip_channel('Member', clip='b.ts')
        make_group('G', members=[member])
        db.session.commit()
        self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(plain)}.ts')
        items = output_items(self.client)
        self.assertEqual(items['Plain']['plays']['how'], 'Straight from your IPTV provider')
        self.assertEqual(items['G']['plays']['how'], 'Through ChannelBin')
        html = unescape(self.client.get('/iptv-output').get_data(as_text=True))
        self.assertIn('In mixed mode merged channels, sports channels, Up next channels and every play on a login that does not play straight from your provider go through ChannelBin', html)
        self.assertIn('Recordings leave alone', html)
        # How many play from each account through ChannelBin, under its name on the Overview.
        self.assertIn(' playing</span>', html)
        self.assertIn('<option value="mixed" selected>', html)
        # A redirected tune-in is on IPTV Output's Activity tab, not Home (dev/changelog/1992).
        self.assertNotIn('sent to Plain', self.client.get('/').get_data(as_text=True))
        from app.readiness import Context, _check_output_feed
        self.assertIn('merged channels and sports channels relayed through ChannelBin',
                      _check_output_feed(Context()).found)


# ── Surfaces ───────────────────────────────────────────────────────────────────────────────

class ReadinessCheckTests(_FeedCase):
    def _result(self):
        from app.readiness import Context, _check_output_feed
        return _check_output_feed(Context())

    def test_off_is_nothing_to_check(self):
        from app.readiness import NOTHING
        self.t.sandbox_config({})
        self.assertEqual(self._result().status, NOTHING)

    def test_on_with_no_login_on_is_a_problem(self):
        from app.readiness import PROBLEM
        self.login.enabled = False
        db.session.commit()
        r = self._result()
        self.assertEqual(r.status, PROBLEM)
        self.assertIn('no login is turned on', r.found)

    def test_a_reserve_the_ring_cannot_hold_is_a_problem(self):
        from app.readiness import PROBLEM
        self.t.sandbox_config(_feed_cfg(buffer_mb=1, reserve_seconds=5))
        self.assertEqual(self._result().status, PROBLEM)

    def test_an_empty_guide_needs_attention_and_a_served_guide_is_ready(self):
        from app.readiness import ATTENTION, READY
        self.assertEqual(self._result().status, ATTENTION)
        make_channel(self.account, name='A', in_guide=True)
        db.session.commit()
        r = self._result()
        self.assertEqual(r.status, READY)
        self.assertIn('1 channel served', r.found)

    def test_held_seats_for_a_missing_account_need_attention(self):
        from app.readiness import ATTENTION
        make_channel(self.account, name='A', in_guide=True)
        db.session.commit()
        self.t.sandbox_config(_feed_cfg(mode='redirect', held_seats={'9999': 1}))
        r = self._result()
        self.assertEqual(r.status, ATTENTION)
        self.assertIn('9999', r.found)


class DashboardAndBundleTests(_FeedCase):
    def test_home_lists_the_live_viewer_and_leaves_the_ended_one_to_recent_plays(self):
        ch = make_channel(self.account, name='Alpha', in_guide=True)
        db.session.commit()
        session = feed.RelaySession(
            id='s1', feed_id=feed.feed_id_of(ch), label=f'channel {ch.id} (Alpha)',
            client='10.0.0.9', group_id=None, channel_id=ch.id, channel_name='Alpha',
            account_id=self.account.id, ring=feed.Ring(1024, 0), started_mono=time.monotonic())
        ended = feed.RelaySession(
            id='s0', feed_id=session.feed_id, label=session.label, client='10.0.0.9',
            group_id=None, channel_id=ch.id, channel_name='Alpha', account_id=self.account.id,
            ring=feed.Ring(1024, 0), state=feed.STATE_STOPPED, reason=feed.REASON_PREEMPTED,
            detail='recording 7 took the connection', ended_at=datetime.utcnow())
        with feed._lock:
            feed._sessions.update({'s1': session, 's0': ended})
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('id="h-watching"', html)
        card = re.search(r'id="h-watching".*?</section>', html, re.S).group(0)
        self.assertEqual(card.count('class="band-row side-row side-stack"'), 1)
        self.assertIn('>Connecting</span>', card)
        self.assertIn('10.0.0.9', card)
        self.assertNotIn('recording 7 took the connection', html)

    def test_an_ended_plays_elapsed_stops_at_its_end(self):
        """dev/docs/BUGS.md 2026-12-07 @ 08:18:21 PM: an ended play's Elapsed was the time
        since it started, so a two-minute play read an hour an hour later and kept growing."""
        ch = make_channel(self.account, name='Alpha', in_guide=True)
        db.session.commit()
        session = feed.RelaySession(
            id='s1', feed_id=feed.feed_id_of(ch), label='channel (Alpha)',
            client='10.0.0.9', group_id=None, channel_id=ch.id, channel_name='Alpha',
            account_id=self.account.id, ring=feed.Ring(1024, 0),
            started_mono=time.monotonic() - 120)
        with feed._lock:
            feed._sessions['s1'] = session
        self.assertTrue(feed._finish(session, feed.REASON_CLIENT_GONE))
        first = session.to_dict()['elapsed_seconds']
        time.sleep(0.3)
        self.assertEqual(session.to_dict()['elapsed_seconds'], first)
        self.assertAlmostEqual(first, 120, delta=2)

    def test_the_bundle_carries_the_feed_without_its_credentials(self):
        import io
        import json
        import zipfile
        from app.support_bundle import build_support_bundle
        data = json.loads(zipfile.ZipFile(io.BytesIO(build_support_bundle()))
                          .read('output_feed.json'))
        self.assertTrue(data['enabled'])
        self.assertNotIn('username', data)
        self.assertNotIn('password', data)
        self.assertEqual(data['viewers_now'], 0)


class DashboardRightNowTests(_FeedCase):
    """Home's Watching now is IPTV Output's own card: the plays live now, each named and
    badged as that page does it (mockup 92, dev/changelog/1992). An ended or refused play is on
    IPTV Output's Recent plays, not here. /api/nav-status carries a signature that moves when a
    play starts or ends, so the card follows without a reload (dev/docs/BUGS.md 2026-12-07 @
    08:18:21 PM, where a play that had ended long ago stayed listed)."""

    def setUp(self):
        super().setUp()
        self.ch = make_channel(self.account, name='Alpha', in_guide=True)
        db.session.commit()

    def _session(self, sid, **kw):
        s = feed.RelaySession(
            id=sid, feed_id=feed.feed_id_of(self.ch), label=f'channel {sid}',
            client='10.0.0.9', group_id=None, channel_id=self.ch.id, channel_name='Alpha',
            account_id=self.account.id, ring=feed.Ring(1024, 0),
            started_mono=time.monotonic(), **kw)
        with feed._lock:
            feed._sessions[sid] = s
        return s

    def _ended(self, sid, seconds_ago, detail):
        return self._session(sid, state=feed.STATE_STOPPED, reason=feed.REASON_PREEMPTED,
                             detail=detail,
                             ended_at=datetime.utcnow() - timedelta(seconds=seconds_ago))

    def _viewers(self):
        html = self.client.get('/').get_data(as_text=True)
        return re.search(r'<section class="card band-list" id="h-watching".*?</section>', html, re.S).group(0)

    def _sig(self):
        return self.client.get('/api/nav-status').get_json()['feed_signature']

    def test_a_live_play_is_listed_and_an_ended_one_is_not(self):
        self._session('live')
        self._ended('fresh', 5, 'ended a moment ago')
        viewers = self._viewers()
        self.assertEqual(viewers.count('class="band-row side-row side-stack"'), 1)
        self.assertIn('Connecting</span>', viewers)
        self.assertNotIn('ended a moment ago', viewers)

    def test_a_refused_play_is_not_listed(self):
        fid = feed.feed_id_of(self.ch)
        feed._note_refused(fid, 'channel 1 (Alpha)', '10.0.0.9', 'Refused still trying.')
        viewers = self._viewers()
        self.assertNotIn('Refused still trying.', viewers)
        self.assertIn('No IPTV player is watching', viewers)

    def test_the_page_carries_the_signature_the_poll_reports(self):
        self._session('live')
        html = self.client.get('/').get_data(as_text=True)
        self.assertIn(f'data-feed-sig="{self._sig()}"', html)

    def test_the_signature_moves_when_a_play_ends(self):
        live = self._session('live')
        steady = self._sig()
        self.assertEqual(self._sig(), steady)
        self.assertTrue(feed._finish(live, feed.REASON_CLIENT_GONE))
        self.assertNotEqual(self._sig(), steady)

    def test_a_player_retrying_a_refused_play_does_not_move_it(self):
        """A player retries about every half minute; a signature that moved with each try
        would redraw the card on every poll."""
        fid = feed.feed_id_of(self.ch)
        feed._note_refused(fid, 'channel 1 (Alpha)', '10.0.0.9', 'Refused.')
        first = self._sig()
        feed._note_refused(fid, 'channel 1 (Alpha)', '10.0.0.9', 'Refused.')
        self.assertEqual(self._sig(), first)

    def test_the_signature_is_empty_while_the_feed_is_off(self):
        self.t.sandbox_config(_feed_cfg(enabled=False))
        self.assertEqual(self._sig(), '')

    # The top bar's IPTV output chip (dev/changelog/2019) counts the plays this card lists, and
    # its list is this card's rows.

    def _streaming(self, sid):
        s = self._session(sid, state=feed.STATE_STREAMING)
        s.stretches = [feed.PlayStretch(self.ch.id, 'Alpha', self.account.id, host='h1.example.test:8080',
                                        login_name='Second login', started_at=datetime.utcnow())]
        s._leg = s.stretches[0]
        return s

    def _count(self):
        return self.client.get('/api/nav-status').get_json()['watching_count']

    def test_the_poll_counts_the_plays_through_channelbin_and_not_an_ended_one(self):
        self.assertEqual(self._count(), 0)
        self._streaming('live')
        self._session('screen', state=feed.STATE_WAITING)
        self._ended('fresh', 5, 'ended a moment ago')
        self.assertEqual(self._count(), 2)

    def test_the_count_is_zero_while_the_feed_is_off(self):
        self._streaming('live')
        self.t.sandbox_config(_feed_cfg(enabled=False))
        self.assertEqual(self._count(), 0)

    def test_the_list_names_where_each_play_comes_from(self):
        self._streaming('live')
        self._ended('fresh', 5, 'ended a moment ago')
        d = self.client.get('/api/iptv-output/watching').get_json()
        self.assertTrue(d['success'])
        self.assertEqual(d['count'], 1)
        html = d['html']
        self.assertEqual(html.count('class="pop-row"'), 1)
        self.assertEqual(html.count(f'href="/channels/{self.ch.id}"'), 1,
                         'a row that is the channel itself names it once, as Watching now does')
        self.assertIn(f'href="/accounts/{self.account.id}"', html)
        self.assertIn('login Second login on h1.example.test:8080', html)
        self.assertIn('10.0.0.9', html)
        self.assertNotIn('ended a moment ago', html)
        self.assertNotIn('Stop this play', html, 'links only: Stop and Move are on Watching now')

    def test_a_play_on_the_waiting_screen_says_so(self):
        self._session('screen', state=feed.STATE_WAITING)
        d = self.client.get('/api/iptv-output/watching').get_json()
        self.assertEqual(d['count'], 1)
        self.assertIn('Waiting screen', d['html'])

    def test_the_list_is_empty_while_the_feed_is_off(self):
        self._streaming('live')
        self.t.sandbox_config(_feed_cfg(enabled=False))
        self.assertEqual(self.client.get('/api/iptv-output/watching').get_json(),
                         {'success': True, 'count': 0, 'html': ''})


class _TakeOver(_Relay):
    """What the two take-over classes share: the reverse proxy believed, so an address names one
    player, and two channels to change between."""

    def setUp(self):
        super().setUp()
        from app import proxy_trust
        self.t.app.config[proxy_trust.CONFIG_KEY] = proxy_trust.Policy(web=True)

    def _play_from(self, address, feed_id, expect=200):
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed_id}.ts',
                               environ_base={'REMOTE_ADDR': address})
        self.assertEqual(resp.status_code, expect, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        if expect == 200:
            self.open.append(resp)
        return resp

    def _two_channels(self, same_account=False):
        ch = self._clip_channel('Paced')
        ch.in_guide = True
        account = self.account if same_account else make_account('Other', max_connections=1)
        ch2 = self._clip_channel('Second', account=account)
        ch2.in_guide = True
        db.session.commit()
        return ch, ch2

    def _ended(self, session):
        with session._teardown_lock:
            pass
        return session.live, session.reason

class ChannelChangeTakeOverTests(_TakeOver):
    """dev/docs/BUGS.md 2026-11-26 @ 12:53:03 AM: an IPTV player changing channel kept the old
    connection open 10 to 27 s, past SWITCH_GRACE_SECONDS, so the new channel was held or
    refused by the play it replaced. With flask.behind_proxy on, the address names the player,
    and its own old play is ended at once."""

    def test_a_channel_change_takes_the_old_plays_seat_and_never_a_copy_on_another_account(self):
        """A plain channel with a copy of its stream elsewhere (dev/changelog/1876): the seat
        its own player's old play holds is not its account being full."""
        ch, ch2 = self._two_channels(same_account=True)
        other = make_account('Other', max_connections=1)
        copy = self._clip_channel('Second', account=other)
        one_stream(ch2, copy)
        db.session.commit()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        old = self._session()
        self._play_from('10.0.0.5', feed.feed_id_of(ch2))
        self.assertEqual(self._ended(old), (False, feed.REASON_REPLACED))
        new = self._session()
        self.assertEqual((new.channel_id, new.account_id), (ch2.id, self.account.id))
        self.assertEqual(connlim._holders.get(other.id, []), [], 'one TV, one connection')
        self.assertEqual(feed.play_notes(new), '')

    def test_another_players_play_on_the_account_still_sends_the_channel_to_its_copy(self):
        ch, ch2 = self._two_channels(same_account=True)
        other = make_account('Other', max_connections=1)
        copy = self._clip_channel('Second', account=other)
        one_stream(ch2, copy)
        db.session.commit()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        self._play_from('10.0.0.6', feed.feed_id_of(ch2))
        live = {s.channel_id: s.account_id for s in feed.live_sessions()}
        self.assertEqual(live, {ch.id: self.account.id, copy.id: other.id})

    def test_at_the_viewer_cap_the_same_player_changing_channel_ends_its_old_play_at_once(self):
        self.t.sandbox_config(_feed_cfg(max_viewers=1))
        ch, ch2 = self._two_channels()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        old = self._session()
        asked = time.monotonic()
        self._play_from('10.0.0.5', feed.feed_id_of(ch2))
        self.assertLess(time.monotonic() - asked, feed.SWITCH_GRACE_SECONDS / 2,
                        'the change must not wait out the grace for a play its own player is leaving')
        self.assertEqual(self._ended(old), (False, feed.REASON_REPLACED))
        self.assertEqual(self._session().channel_id, ch2.id)
        self.assertEqual(feed.recent_refused(), [])
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_REFUSED').count(), 0)

    def test_on_a_one_connection_account_the_same_player_takes_its_old_plays_seat(self):
        self.t.sandbox_config(_feed_cfg(max_viewers=3))
        ch, ch2 = self._two_channels(same_account=True)
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        old = self._session()
        asked = time.monotonic()
        self._play_from('10.0.0.5', feed.feed_id_of(ch2))
        self.assertLess(time.monotonic() - asked, feed.SWITCH_GRACE_SECONDS / 2)
        self.assertEqual(self._ended(old), (False, feed.REASON_REPLACED))
        new = self._session()
        self.assertEqual(connlim._holders.get(self.account.id), [seat_holder(new)])

    def test_a_seat_on_another_account_is_not_a_reason_to_end_the_old_play(self):
        """Under the cap, on a free account: nothing is in the way, so nothing is ended -
        a multi-view TV adding a second channel keeps the first."""
        self.t.sandbox_config(_feed_cfg(max_viewers=3))
        ch, ch2 = self._two_channels()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        old = self._session()
        self._play_from('10.0.0.5', feed.feed_id_of(ch2))
        self.assertTrue(old.live)
        self.assertEqual(len(feed.live_sessions()), 2)

    def test_another_players_play_is_waited_for_and_never_ended(self):
        self.t.sandbox_config(_feed_cfg(max_viewers=1))
        ch, ch2 = self._two_channels()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        old = self._session()
        from unittest import mock
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0.3):
            self._play_from('10.0.0.6', feed.feed_id_of(ch2), expect=503)
        self.assertTrue(old.live)

    def test_without_behind_proxy_the_address_names_no_player_and_the_old_play_is_waited_for(self):
        from app import proxy_trust
        self.t.app.config[proxy_trust.CONFIG_KEY] = proxy_trust.Policy()
        self.t.sandbox_config(_feed_cfg(max_viewers=1))
        ch, ch2 = self._two_channels()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        old = self._session()
        from unittest import mock
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0.3):
            self._play_from('10.0.0.5', feed.feed_id_of(ch2), expect=503)
        self.assertTrue(old.live)
        self.assertEqual(old.player, '')

    def test_tuning_back_to_the_channel_a_play_took_over_from_waits(self):
        """Two players behind one address past the cap: the one that was cut tunes back in to
        its channel, and ending the play that cut it would start the two cutting each other on
        every retry. A new channel still takes over at once."""
        self.t.sandbox_config(_feed_cfg(max_viewers=1))
        ch, ch2 = self._two_channels()
        third = make_account('Third', max_connections=1)
        ch3 = self._clip_channel('Third', account=third)
        ch3.in_guide = True
        db.session.commit()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        first = self._session()
        self._play_from('10.0.0.5', feed.feed_id_of(ch2))
        self.assertEqual(self._ended(first), (False, feed.REASON_REPLACED))
        second = self._session()
        from unittest import mock
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0.3):
            self._play_from('10.0.0.5', feed.feed_id_of(ch), expect=503)
        self.assertTrue(second.live)
        self._play_from('10.0.0.5', feed.feed_id_of(ch3))
        self.assertEqual(self._ended(second), (False, feed.REASON_REPLACED))
        self.assertEqual(self._session().channel_id, ch3.id)

    def test_a_seat_the_old_play_is_not_in_the_way_of_is_not_a_reason_to_end_it(self):
        """The new channel's account is full because of a recording; the old play is on another
        account, so ending it would free nothing."""
        self.t.sandbox_config(_feed_cfg(max_viewers=3))
        ch, ch2 = self._two_channels()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch2)))
        old = self._session()
        from unittest import mock
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0.3):
            self._play_from('10.0.0.5', feed.feed_id_of(ch), expect=409)
        self.assertTrue(old.live)

    def test_a_reconnect_to_the_same_channel_is_not_called_a_channel_change(self):
        self.t.sandbox_config(_feed_cfg(max_viewers=1))
        ch, _ch2 = self._two_channels()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        old = self._session()
        self._play_from('10.0.0.5', feed.feed_id_of(ch))
        self.assertEqual(self._ended(old), (False, feed.REASON_REPLACED))
        self.assertNotIn('changed channel', old.reason_text())
        self.assertIn('tuned in again', old.reason_text())

    def test_a_player_with_two_plays_has_neither_ended(self):
        """A multi-view TV at the cap: which of its two plays it is leaving cannot be told."""
        self.t.sandbox_config(_feed_cfg(max_viewers=2))
        ch, ch2 = self._two_channels()
        third = make_account('Third', max_connections=1)
        ch3 = self._clip_channel('Third', account=third)
        ch3.in_guide = True
        db.session.commit()
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch)))
        self._read(self._play_from('10.0.0.5', feed.feed_id_of(ch2)))
        from unittest import mock
        with mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0.3):
            self._play_from('10.0.0.5', feed.feed_id_of(ch3), expect=503)
        self.assertEqual(len(feed.live_sessions()), 2)


class TwoTvsOneAddressTests(_TakeOver):
    """dev/docs/BUGS.md 2026-12-25: two paired TVs on one login that reach ChannelBin from one
    address were taken for one player, and starting a channel on one ended the other's play."""

    HOUSE = '192.168.1.254'

    def setUp(self):
        super().setUp()
        self.config()
        player_api.reset_for_tests()
        self.addCleanup(player_api.reset_for_tests)
        self.living, self.bedroom = self._pair('Living room'), self._pair('Bedroom')
        self.plays = 0

    def config(self, **over):
        cfg = _feed_cfg(**over)
        cfg['integrations']['player_api'] = {'enabled': True}
        self.t.sandbox_config(cfg)

    def _pair(self, name):
        made = player_api.start_pairing(self.HOUSE, '0.14.0')
        player_api.claim(made['code'], name, self.login.id)
        return player_api.poll_pairing(made['code'], made['poll'])[1]['token']

    def _tv(self, token, channel, expect=200):
        """`token`'s TV starts `channel`: its play when it starts, else the refusal's body."""
        self.plays += 1
        play_id = f'p-{self.plays}'
        resp = self.client.get(f'/api/player/v1/stream/{feed.feed_id_of(channel)}.ts?play={play_id}',
                               headers={'Authorization': f'Bearer {token}'},
                               environ_base={'REMOTE_ADDR': self.HOUSE})
        self.assertEqual(resp.status_code, expect)
        if expect != 200:
            return resp.get_json()
        self.open.append(resp)
        return next(s for s in feed.live_sessions() if s.play_id == play_id)

    def _short_grace(self):
        patcher = mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _third(self):
        ch = self._clip_channel('Third', account=make_account('Third', max_connections=1))
        ch.in_guide = True
        db.session.commit()
        return ch

    def test_a_second_tv_never_takes_the_first_ones_connection(self):
        self._short_grace()
        ch, ch2 = self._two_channels(same_account=True)
        first = self._tv(self.living, ch)
        said = self._tv(self.bedroom, ch2, expect=409)
        self.assertTrue(first.live)
        self.assertIn('Acct', said['error'], 'the refusal names the account that is full')

    def test_a_second_tv_plays_the_copy_on_another_account(self):
        ch, ch2 = self._two_channels(same_account=True)
        other = make_account('Other', max_connections=1)
        copy = self._clip_channel('Second', account=other)
        one_stream(ch2, copy)
        db.session.commit()
        first = self._tv(self.living, ch)
        second = self._tv(self.bedroom, ch2)
        self.assertTrue(first.live)
        self.assertEqual((second.channel_id, second.account_id), (copy.id, other.id))

    def test_a_second_tv_at_the_player_cap_or_the_logins_limit_ends_nothing(self):
        self._short_grace()
        ch, ch2 = self._two_channels()
        first = self._tv(self.living, ch)
        self.config(max_viewers=1)
        self._tv(self.bedroom, ch2, expect=503)
        self.assertTrue(first.live)
        self.config()
        self.login.max_streams = 1
        db.session.commit()
        self._tv(self.bedroom, ch2, expect=503)
        self.assertTrue(first.live)

    def test_a_tv_changing_channel_ends_its_own_play_and_not_the_other_tvs(self):
        self.login.max_streams = 2
        db.session.commit()
        ch, ch2 = self._two_channels()
        third = self._third()
        living, old = self._tv(self.living, ch), self._tv(self.bedroom, ch2)
        asked = time.monotonic()
        self._tv(self.bedroom, third)
        self.assertLess(time.monotonic() - asked, feed.SWITCH_GRACE_SECONDS / 2)
        self.assertEqual(self._ended(old), (False, feed.REASON_REPLACED))
        self.assertTrue(living.live)

    def test_a_tv_changes_channel_at_once_where_no_proxy_is_believed(self):
        from app import proxy_trust
        self.t.app.config[proxy_trust.CONFIG_KEY] = proxy_trust.Policy()
        self._short_grace()
        ch, ch2 = self._two_channels(same_account=True)
        old = self._tv(self.living, ch)
        self._tv(self.living, ch2)
        self.assertEqual(self._ended(old), (False, feed.REASON_REPLACED))

    def test_a_tv_goes_straight_back_to_its_last_channel(self):
        self._short_grace()
        ch, ch2 = self._two_channels(same_account=True)
        self._tv(self.living, ch)
        second = self._tv(self.living, ch2)
        self._tv(self.living, ch)
        self.assertEqual(self._ended(second), (False, feed.REASON_REPLACED))

    def test_an_iptv_player_beside_a_tv_and_the_tv_never_end_each_other(self):
        self._short_grace()
        ch, ch2 = self._two_channels(same_account=True)
        tv = self._tv(self.living, ch)
        self._play_from(self.HOUSE, feed.feed_id_of(ch2), expect=409)
        self.assertTrue(tv.live)
        feed.stop_session(tv.id)
        self._play_from(self.HOUSE, feed.feed_id_of(ch2))
        player = self._session()
        self._tv(self.living, ch, expect=409)
        self.assertTrue(player.live)


class SharedConnectionTests(_Relay):
    """dev/docs/DESIGN-shared-connection.md 3 to 7: a provider's channel is received once,
    however many plays want it. Every account here allows one connection, so a second
    connection for the same channel is a refusal."""

    def _on(self, *addresses, channel=None, feed_id=None):
        """One play per address of `channel` (or `feed_id`), each read once: the plays, oldest
        first."""
        feed_id = feed_id if feed_id is not None else feed.feed_id_of(channel)
        for address in addresses:
            self._read(self._play_from(address, feed_id), 1)
        plays = sorted(feed.live_sessions(), key=lambda s: s.started_mono)
        self.assertEqual(len(plays), len(addresses), plays)
        return plays

    def _play_from(self, address, feed_id, expect=200):
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed_id}.ts', environ_base={'REMOTE_ADDR': address})
        self.assertEqual(resp.status_code, expect, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        if expect == 200:
            self.open.append(resp)
        return resp

    def _viewer_seats(self, account):
        return [h for h in connlim._holders.get(account.id, []) if h[0] == 'viewer']

    def _two_account_group(self):
        """A merged channel of two channels, the better one on the account every test has and
        the other on a second account, with a recording scheduled on the better one."""
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=a.id)
        db.session.commit()
        return other, a, b, group, rec

    def _preempt(self, rec):
        from app.recorder import _try_acquire_slot_with_preemption
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)

    def test_a_second_play_of_a_channel_joins_the_first_ones_connection(self):
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        first, second = self._on('10.0.0.5', '10.0.0.6', channel=ch)
        self.assertIs(receiver(first), receiver(second))
        self.assertIsNot(receiver(first), first, 'the ffmpeg is the connection\'s, not a play\'s')
        self.assertEqual(self._viewer_seats(self.account), [seat_holder(first)],
                         'one seat on the account for the two of them')
        self.assertIsNone(first.proc)
        self.assertIsNone(second.proc)
        self.assertEqual((second.channel_id, second.account_id), (ch.id, self.account.id))

    def test_one_leaving_changes_nothing_and_the_last_one_out_closes_it(self):
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        first, second = self._on('10.0.0.5', '10.0.0.6', channel=ch)
        conn = receiver(first)
        proc = conn.proc
        self.open[0].close()
        self.assertTrue(_wait(lambda: not first.live, 5))
        self.assertEqual(first.reason, feed.REASON_CLIENT_GONE)
        self.assertTrue(second.live)
        self.assertTrue(conn.live)
        self.assertIsNone(proc.poll(), 'the others\' ffmpeg plays on')
        self.assertEqual(self._viewer_seats(self.account), [('viewer', conn.id)])
        self.assertTrue(self._read(self.open[1], 1))
        self.open[1].close()
        self.assertTrue(_wait(lambda: not second.live and not conn.live, 5))
        self.assertIsNotNone(proc.poll(), 'a connection held for nobody')
        self.assertEqual(self._viewer_seats(self.account), [])
        self.assertEqual(feed.receiving([ch.id]), frozenset())
        # dev/docs/BUGS.md 2026-12-27: the ended plays stay listed for Recent plays, and each
        # still reaches the connection through its clock.
        self.assertIs(second.clock._source, conn.ring)
        self.assertEqual(conn.ring.window.size, 0, 'none of the channel is kept once nobody is on it')
        self.assertEqual(conn.ring.size, 0)

    def test_two_tune_ins_in_the_same_moment_end_up_on_one_connection(self):
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        feed_id, app, made, errors = feed.feed_id_of(ch), self.t.app, [], []

        def tune(n):
            try:
                with app.app_context():
                    made.append(feed.start_session(feed_id, f'10.0.0.{n}', login=feed.feed_login_for(
                        feed.feed_config(load_config()), USER, PASS)))
            except Exception as exc:  # noqa: BLE001 - reported by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=tune, args=(n,)) for n in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(made), 3)
        self.assertEqual(len({id(receiver(s)) for s in made}), 1)
        self.assertEqual(len(self._viewer_seats(self.account)), 1)

    def test_a_play_that_stops_reading_ends_alone(self):
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        first, second = self._on('10.0.0.5', '10.0.0.6', channel=ch)
        conn = receiver(first)
        second.idle_timeout = 0.3
        self.assertTrue(_wait(lambda: self._read(self.open[0], 1) and not second.live, 10))
        self.assertEqual(second.reason, feed.REASON_IDLE)
        self.assertTrue(first.live)
        self.assertTrue(conn.live)
        self.assertIsNone(conn.proc.poll())

    def test_a_dead_channel_is_one_failure_and_the_plays_meet_again_on_the_next(self):
        from app.database import ChannelEvent
        other, a, b, group, _rec = self._two_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        old = receiver(first)
        a_id, b_id = a.id, b.id
        self.assertEqual(old.channel_id, a_id)
        old.proc.kill()
        # A move is written down after the play is on its next channel: wait for the whole move.
        self.assertTrue(_wait(lambda: first.channel_id == b_id and second.channel_id == b_id
                              and first.conn is not None and second.conn is not None
                              and not (first._failing_over or second._failing_over), 15))
        self.assertIs(receiver(first), receiver(second))
        self.assertFalse(old.live)
        self.assertEqual(self._viewer_seats(self.account), [])
        self.assertEqual(self._viewer_seats(other), [seat_holder(first)])
        self.assertEqual([len(s.failovers) for s in (first, second)], [1, 1])
        self.assertEqual([s.failed_ids for s in (first, second)], [{a_id}, {a_id}])
        feed.flush_play_log()
        db.session.remove()
        scored = [e for e in ChannelEvent.query.filter_by(channel_id=a_id).all()
                  if 'HEALTH_OBSERVATION' in e.event_type]
        self.assertEqual(len(scored), 1, 'one failure, counted once')
        for resp in self.open:
            self.assertTrue(self._read(resp, 1))

    def test_a_play_that_joins_in_the_middle_of_its_response_is_sent_its_own_timestamps(self):
        """The second play's history is made an hour and a half longer than the first's. When
        their channel dies the first opens the next one's connection, at its own timestamps,
        and the second joins it: what it is sent carries on from its own, not the first's."""
        from app.proc_utils import OutputClock
        other, a, b, group, _rec = self._two_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        b_id = b.id
        for _ in range(5):
            self._read(self.open[1], 1)
        with feed._lock:
            # Named a source of its own first, so the connection's next reading cannot move it back.
            second.clock.new_source(object())
            second.clock.start_at(5400.0)
        receiver(first).proc.kill()
        self.assertTrue(_wait(lambda: second.channel_id == b_id and second.conn is not None
                              and first.conn is not None, 15))
        self.assertEqual(first._shifts, {}, 'the play that opened it is sent it as ffmpeg wrote it')
        self.assertEqual(len(second._shifts), 1)
        self.assertGreater(next(iter(second._shifts.values())), 5300.0)
        seen = OutputClock()
        seen.new_source(self)
        body = iter(self.open[1].response)

        def carried_on():
            seen.feed(next(body), self)
            return seen.end > 5390.0
        self.assertTrue(_wait(carried_on, 15, interval=0), seen.end)
        self.assertLess(seen.end, 5460.0)

    def test_a_play_waits_for_the_launch_it_would_join_and_tries_by_itself_when_that_is_refused(self):
        """Section 4: the second caller waits for the first one's launch; a refused launch is
        the first one's refusal, and the second asks for a seat of its own."""
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        feed_id, app = feed.feed_id_of(ch), self.t.app
        real, entered, go, calls, out = subprocess.Popen, threading.Event(), threading.Event(), [], {}

        def popen(cmd, *a, **kw):
            calls.append(cmd)
            if len(calls) == 1:
                entered.set()
                go.wait(10)
                raise OSError('no ffmpeg this once')
            return real(cmd, *a, **kw)

        def tune(n):
            try:
                with app.app_context():
                    out[n] = feed.start_session(feed_id, f'10.0.0.{n}', login=feed.feed_login_for(
                        feed.feed_config(load_config()), USER, PASS))
            except feed.FeedRefused as exc:
                out[n] = exc

        with mock.patch.object(feed.subprocess, 'Popen', popen):
            one = threading.Thread(target=tune, args=(1,))
            one.start()
            self.assertTrue(entered.wait(10))
            two = threading.Thread(target=tune, args=(2,))
            two.start()
            time.sleep(0.5)
            self.assertNotIn(2, out, 'the second waits for the first one\'s launch')
            go.set()
            one.join(15)
            two.join(15)
        self.assertIsInstance(out[1], feed.FeedRefused)
        self.assertEqual(out[1].status, 500)
        self.assertIsInstance(out[2], feed.RelaySession, out[2])
        self.assertTrue(out[2].live)
        self.assertEqual(self._viewer_seats(self.account), [seat_holder(out[2])])
        self.assertEqual(len(calls), 2)

    def test_a_play_does_not_join_a_connection_carried_by_an_account_it_may_not_come_from(self):
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        (first,) = self._on('10.0.0.5', channel=ch)
        self.assertEqual(receiver(first).carrier_account_id, self.account.id)
        carriers = feed._carriers

        def elsewhere(session, cfg=None):
            return frozenset({424242}) if session.client == '10.0.0.6' else carriers(session, cfg)

        with mock.patch.object(feed, '_carriers', elsewhere):
            self._play_from('10.0.0.6', feed.feed_id_of(ch), expect=409)
        self.assertEqual(feed.plays_on(receiver(first)), [first])
        self.assertTrue(first.live)

    def test_a_move_by_hand_takes_one_play_and_leaves_the_connection_for_the_other(self):
        other, a, b, group, _rec = self._two_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        conn = receiver(first)
        moved = feed.move_by_hand(second.id)
        self.assertEqual(moved.to_name, b.name)
        self.assertEqual((first.channel_id, second.channel_id), (a.id, b.id))
        self.assertIs(receiver(first), conn)
        self.assertTrue(conn.live)
        self.assertIsNone(conn.proc.poll())
        self.assertIsNot(receiver(second), conn)
        self.assertEqual(self._viewer_seats(self.account), [('viewer', conn.id)])
        self.assertEqual(self._viewer_seats(other), [seat_holder(second)])

    def test_a_play_alone_on_its_connection_keeps_its_seat_through_a_move(self):
        """The seat goes with the play in one step, never released and asked for again."""
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts')
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        (play,) = self._on('10.0.0.5', feed_id=feed.feed_id_for_group(group.id))
        self.assertEqual(play.channel_id, a.id)
        with mock.patch.object(connlim, 'try_acquire', wraps=connlim.try_acquire) as asked, \
                mock.patch.object(connlim, 'hand_seat_to', wraps=connlim.hand_seat_to) as handed:
            feed.move_by_hand(play.id)
        self.assertEqual(play.channel_id, b.id)
        asked.assert_not_called()
        self.assertEqual(handed.call_count, 2, 'from the old connection to the play, and on to the new one')
        self.assertEqual(self._viewer_seats(self.account), [seat_holder(play)])

    def test_a_recording_taking_the_seat_ends_the_connection_and_tells_each_play_once(self):
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=ch.id)
        db.session.commit()
        first, second = self._on('10.0.0.5', '10.0.0.6', channel=ch)
        conn = receiver(first)
        proc = conn.proc
        self._preempt(rec)
        self.assertIsNotNone(proc.poll(), 'the connection is closed before the recording opens its own')
        self.assertTrue(_wait(lambda: not first.live and not second.live, 10))
        self.assertEqual({first.reason, second.reason}, {feed.REASON_PREEMPTED})
        self.assertFalse(conn.live)
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec.id)])
        self.assertTrue(_wait(lambda: _fresh_count(
            lambda: Alert.query.filter_by(alert_type='VIEWER_PREEMPTED')) >= 1, 5))
        self.assertEqual(_fresh_count(lambda: Alert.query.filter_by(alert_type='VIEWER_PREEMPTED')), 1,
                         'one alert for the connection, not one a play')

    def test_a_recording_moves_every_play_that_can_move(self):
        other, a, b, group, rec = self._two_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        old_proc = receiver(first).proc
        self._preempt(rec)
        self.assertIsNotNone(old_proc.poll(), 'the connection is closed before the recording opens its own')
        self.assertTrue(_wait(lambda: first.channel_id == b.id and second.channel_id == b.id
                              and first.conn is not None and second.conn is not None, 15))
        self.assertTrue(first.live and second.live)
        self.assertIs(receiver(first), receiver(second))
        self.assertEqual(self._viewer_seats(other), [seat_holder(first)])

    def test_plays_moved_for_a_recording_meet_again_however_long_the_first_takes(self):
        """dev/docs/BUGS.md 2026-12-27 @ 12:11:39 PM: both plays were moved at the same time, so the
        second could ask while the first held the other account's one seat and had no connection
        to join yet, and was cut."""
        other, a, b, group, rec = self._two_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        launch = feed._launch

        def slow(session, *args, **kwargs):
            if session in (first, second):
                time.sleep(0.5)     # its seat is taken, its connection not yet there to join
            return launch(session, *args, **kwargs)

        with mock.patch.object(feed, '_launch', slow):
            self._preempt(rec)
            self.assertTrue(_wait(lambda: not (first.live and second.live)
                                  or (first.conn is not None and second.conn is not None), 15))
        self.assertTrue(first.live and second.live, (first.reason, second.reason))
        self.assertEqual((first.channel_id, second.channel_id), (b.id, b.id))
        self.assertIs(receiver(first), receiver(second))
        self.assertEqual(self._viewer_seats(other), [seat_holder(first)])

    def test_a_login_that_may_not_use_the_account_does_not_join(self):
        other, a, b, group, _rec = self._two_account_group()
        add_login('guest', 'guestpw', name='Guest', provider_direct=False,
                  accounts=json.dumps([other.id]))
        (first,) = self._on('10.0.0.5', feed_id=feed.feed_id_for_group(group.id))
        self.assertEqual(first.channel_id, a.id)
        resp = self.client.get(f'/live/guest/guestpw/{feed.feed_id_for_group(group.id)}.ts',
                               environ_base={'REMOTE_ADDR': '10.0.0.6'})
        self.assertEqual(resp.status_code, 200)
        self.open.append(resp)
        guest = next(s for s in feed.live_sessions() if s.feed_login == 'guest')
        self.assertEqual((guest.channel_id, guest.account_id), (b.id, other.id))
        self.assertIsNot(receiver(guest), receiver(first))

    def test_a_tune_in_walks_past_a_channel_received_through_an_account_it_may_not_use(self):
        """dev/docs/BUGS.md 2026-12-28 (four ways a connection was left): with a second connection free
        on the account, the play took it, was then refused the channel and ended, with another
        channel of its own free further down."""
        other, a, b, group, _rec = self._two_account_group()
        self.account.max_connections = 2
        db.session.commit()
        (first,) = self._on('10.0.0.5', feed_id=feed.feed_id_for_group(group.id))
        self.assertEqual(first.channel_id, a.id)
        receiver(first).carrier_account_id = other.id + 99      # another account's login carries it
        add_login('guest', 'guestpw', name='Guest', provider_direct=False,
                  accounts=json.dumps([self.account.id, other.id]))
        resp = self.client.get(f'/live/guest/guestpw/{feed.feed_id_for_group(group.id)}.ts',
                               environ_base={'REMOTE_ADDR': '10.0.0.6'})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        self.open.append(resp)
        guest = next(s for s in feed.live_sessions() if s.feed_login == 'guest')
        self.assertEqual(guest.channel_id, b.id)
        self.assertEqual(self._viewer_seats(self.account), [seat_holder(first)])

    def test_a_channel_being_received_is_picked_over_a_better_one_with_no_connection(self):
        """A copy further down is reached exactly when the better ones have no connection
        (section 4): the group's best member is on an account a recording holds."""
        other, a, b, group, _rec = self._two_account_group()
        self.assertTrue(connlim.try_acquire(self.account.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.account.id, 'recording', 4242)
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        self.assertEqual((first.channel_id, second.channel_id), (b.id, b.id))
        self.assertEqual(feed.play_notes(second), '', 'joining what is running is not a seat refused')
        self.assertEqual(self._viewer_seats(other), [seat_holder(first)])

    def test_in_mixed_mode_a_tune_in_that_would_be_redirected_joins_what_is_running(self):
        self.t.sandbox_config(_feed_cfg(mode='mixed'))
        add_login('relayed', 'relayedpw', name='Relayed', provider_direct=False)
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        url = f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts'
        self.assertEqual(self.client.get(url).status_code, 302, 'nobody on it: straight to the provider')
        resp = self.client.get(f'/live/relayed/relayedpw/{feed.feed_id_of(ch)}.ts')
        self.assertEqual(resp.status_code, 200)
        self.open.append(resp)
        self._read(resp, 1)
        resp = self.client.get(url, environ_base={'REMOTE_ADDR': '10.0.0.6'})
        self.assertEqual(resp.status_code, 200, 'already being received: relayed, on that connection')
        self.open.append(resp)
        self._read(resp, 1)
        plays = feed.live_sessions()
        self.assertEqual(len(plays), 2)
        self.assertIs(receiver(plays[0]), receiver(plays[1]))

    def test_a_late_joiner_starts_on_a_program_table_and_is_sent_a_keyframe(self):
        from app.proc_utils import ts_join_points
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        (first,) = self._on('10.0.0.5', channel=ch)
        for _ in range(40):
            self._read(self.open[0], 1)
        time.sleep(2.5)
        resp = self._play_from('10.0.0.6', feed.feed_id_of(ch))
        got = b''.join(self._read(resp, 3))
        self.assertEqual(got[0], 0x47)
        self.assertEqual((got[1] & 0x1F, got[2]), (0, 0), 'its first packet is the program table')
        whole = got[:len(got) - len(got) % 188]
        self.assertTrue(ts_join_points(whole)[1], 'and a keyframe follows')
        joiner = next(s for s in feed.live_sessions() if s is not first)
        self.assertEqual(joiner._shifts, {}, 'a fresh response is sent the timestamps as they are')

    # ── Moving everyone, the account's time, and the pages (dev/changelog/2397) ──

    def _one_account_group(self):
        """A merged channel whose two channels are on the one account, which has one connection."""
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts')
        a.health_score, b.health_score = 90.0, 50.0
        a.in_guide = True
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        return a, b, group

    def _ask_move(self, play, expect=200, **body):
        sent = {'keep': 'play', 'reach': 'one', 'reason': 'picture', 'channel_id': play.channel_id, **body}
        resp = self.client.post(f'/api/iptv-output/plays/{play.id}/move', json=sent)
        self.assertEqual(resp.status_code, expect, resp.get_json())
        return resp.get_json()

    def test_the_owners_move_takes_everyone_on_an_account_with_one_connection(self):
        """The next channel is on the account's only connection, so it is free only once both
        have left: the seat goes with the play asked about and the other joins it there."""
        a, b, group = self._one_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        old = receiver(first)
        body = self._ask_move(second)
        self.assertEqual((first.channel_id, second.channel_id), (b.id, b.id))
        self.assertTrue(first.live and second.live)
        self.assertFalse(old.live)
        self.assertIs(receiver(first), receiver(second))
        self.assertEqual(self._viewer_seats(self.account), [seat_holder(first)])
        self.assertEqual([s.failed_ids for s in (first, second)], [{a.id}, {a.id}])
        self.assertFalse(first._failing_over or second._failing_over)
        self.assertFalse(first._swap_lock.locked() or second._swap_lock.locked())
        self.assertIn(f'10.0.0.5 ({USER}) moved too.', body['message'])
        self.assertIn(f'along with 10.0.0.6 ({USER}), who was on the same connection', feed.play_notes(first), 'the owner\'s pages say who asked')
        self.assertEqual(feed.play_notes(second), '')
        for resp in self.open:
            self.assertTrue(self._read(resp, 1))

    def test_with_the_switch_off_only_the_play_asked_about_moves(self):
        other, a, b, group, _rec = self._two_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        body = self._ask_move(second, others=False)
        self.assertEqual((first.channel_id, second.channel_id), (a.id, b.id))
        self.assertNotIn('10.0.0.5', body['message'])

    def test_one_with_nowhere_to_go_stays_and_keeps_the_connection(self):
        other, a, b, group, _rec = self._two_account_group()
        a.in_guide = True
        db.session.commit()
        group_id = feed.feed_id_for_group(group.id)
        self._read(self._play_from('10.0.0.5', group_id), 1)
        self._read(self._play_from('10.0.0.6', group_id), 1)
        self._read(self._play_from('10.0.0.7', feed.feed_id_of(a)), 1)
        by = {s.client: s for s in feed.live_sessions()}
        conn = receiver(by['10.0.0.7'])
        options = self.client.get(f'/api/iptv-output/plays/{by["10.0.0.5"].id}/move-options').get_json()
        self.assertEqual([(o['who'], o['name'], o['stays']) for o in options['others']],
                         [(f'10.0.0.6 ({USER})', 'Game feeds', False), (f'10.0.0.7 ({USER})', 'Feed a', True)])
        body = self._ask_move(by['10.0.0.5'])
        self.assertEqual({c: s.channel_id for c, s in by.items()},
                         {'10.0.0.5': b.id, '10.0.0.6': b.id, '10.0.0.7': a.id})
        self.assertTrue(conn.live)
        self.assertIs(receiver(by['10.0.0.7']), conn)
        self.assertIn(f'10.0.0.7 ({USER}) stayed: this is a single channel', body['message'])
        self.assertEqual(by['10.0.0.7'].failed_ids, set())

    def test_a_move_refused_for_the_play_asked_about_moves_nobody(self):
        a, b, group = self._one_account_group()
        group_id = feed.feed_id_for_group(group.id)
        self._read(self._play_from('10.0.0.5', group_id), 1)
        self._read(self._play_from('10.0.0.7', feed.feed_id_of(a)), 1)
        by = {s.client: s for s in feed.live_sessions()}
        # The one that must stay holds the account's only connection.
        self._ask_move(by['10.0.0.5'], expect=409)
        self.assertEqual([s.channel_id for s in by.values()], [a.id, a.id])
        self.assertTrue(all(s.live and not s._failing_over and not s.failed_ids for s in by.values()))
        self.assertFalse(any(s._swap_lock.locked() for s in by.values()))

    def _dies_while_deciding(self, name, play):
        """`play`'s connection drops by itself while the move asked for it reads what `name`
        answers, and the reaper has moved everyone before the answer comes back."""
        real = getattr(feed, name)

        def dies(*args, **kwargs):
            conn = receiver(play)
            try:
                return real(*args, **kwargs)
            finally:
                if conn is not None and conn.live and conn.channel_name == 'Feed a':
                    feed._connection_died(conn, feed.REASON_NO_DATA, '')
        return mock.patch.object(feed, name, side_effect=dies)

    def test_a_connection_that_drops_while_a_move_is_decided_moves_everyone_once(self):
        for name, others in (('_all_can_leave', True), ('_next_channel_or_refuse', False)):
            with self.subTest(name):
                a, b, group = self._one_account_group()
                first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
                with self._dies_while_deciding(name, second):
                    body = self._ask_move(second, expect=409, others=others)
                self.assertIn('It had already moved to "Feed b" by itself.', body['error'])
                self.assertEqual([s.channel_id for s in (first, second)], [b.id, b.id])
                self.assertTrue(first.live and second.live)
                self.assertFalse(any(s._failing_over or s._swap_lock.locked() for s in (first, second)))
                self.assertTrue(all(a.id in s.failed_ids and b.id not in s.failed_ids for s in (first, second)))
                for resp in self.open:
                    resp.close()
                self.assertTrue(_wait(lambda: not feed.live_sessions(), 5))
                self.open.clear()
                a.in_guide = False
                db.session.commit()

    def _drops_as_the_move_starts(self, a, b, group, others):
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        self.assertEqual(second.channel_id, a.id)
        conn, real = receiver(second), feed._failover

        def drops_first(session, *args, **kwargs):
            if conn.live:
                feed._connection_died(conn, feed.REASON_NO_DATA, '')
            return real(session, *args, **kwargs)
        with mock.patch.object(feed, '_failover', side_effect=drops_first), \
                mock.patch.object(second.ring, 'hold_for_reader') as held:
            body = self._ask_move(second, expect=409, others=others)
        self.assertIn('It had already moved to "Feed b" by itself.', body['error'])
        held.assert_not_called()
        self.assertTrue(first.live and second.live)
        self.assertEqual([s.channel_id for s in (first, second)], [b.id, b.id])
        self.assertEqual(sorted(s.client for s in receiver(second).ring.viewers()),
                         ['10.0.0.5', '10.0.0.6'], 'each play is on the connection once')
        self.assertFalse(any(s._failing_over or s._swap_lock.locked() for s in (first, second)))
        self.assertTrue(all(b.id not in s.failed_ids for s in (first, second)))

    def test_a_refused_move_names_the_play_as_its_page_does(self):
        a = self._clip_channel('Feed a')
        group = make_group('Game feeds', members=[a])
        db.session.commit()
        (play,) = self._on('10.0.0.5', feed_id=feed.feed_id_for_group(group.id))
        body = self._ask_move(play, expect=409)
        self.assertIn('No other channel can play Game feeds right now.', body['error'])
        self.assertNotIn(f'{group.id} (', body['error'])

    def test_a_connection_that_drops_as_the_move_starts_moves_the_play_once(self):
        """dev/docs/BUGS.md 2026-12-28 (a move by hand and a dying connection): the drop lands after
        the move's last look at the connection and before the move takes the play off it."""
        _other, a, b, group, _rec = self._two_account_group()
        self._drops_as_the_move_starts(a, b, group, others=False)

    def test_a_connection_that_drops_as_everyone_is_moved_moves_each_once(self):
        a, b, group = self._one_account_group()
        self._drops_as_the_move_starts(a, b, group, others=True)

    def _cuts(self, rec_id):
        """(alerts, notes on the recording's timeline) about viewers it took a connection from."""
        feed.flush_play_log()
        db.session.remove()
        return (Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').count(),
                RecordingEvent.query.filter_by(recording_id=rec_id, event_type=DIAGNOSTICS).count())

    def test_a_tune_in_still_waiting_for_a_seat_lost_nothing_to_a_recording(self):
        """dev/docs/BUGS.md 2026-12-28 (a play between channels)."""
        on, wanted = self._clip_channel('On'), self._clip_channel('Wanted', clip='b.ts')
        on.in_guide = wanted.in_guide = True
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=on.id)
        db.session.commit()
        rec_id, url, got = rec.id, f'/live/{USER}/{PASS}/{feed.feed_id_of(wanted)}.ts', []
        (play,) = self._on('10.0.0.5', channel=on)
        asking = threading.Thread(target=lambda: got.append(self.t.app.test_client().get(
            url, environ_base={'REMOTE_ADDR': '10.0.0.6'})), daemon=True)
        with mock.patch.object(feed, '_SWITCH_POLL', 1.0), mock.patch.object(feed, 'SWITCH_GRACE_SECONDS', 3.0):
            asking.start()
            self.assertTrue(_wait(lambda: any(s._seatless for s in feed.live_sessions()), 5))
            self._preempt(rec)
            asking.join(15)
        self.assertEqual([r.status_code for r in got], [409])
        self.assertEqual(play.reason, feed.REASON_PREEMPTED)
        self.assertEqual(self._cuts(rec_id), (1, 1), 'only the play that had the connection')

    def test_a_seat_taken_as_the_play_comes_to_its_new_connection_is_told(self):
        """The same entry: the ffmpeg had started, so the connection was not "still starting", and
        the play was not on it yet, so nobody was cut."""
        ch = self._clip_channel('On')
        ch.in_guide = True
        rec = make_recording(status='SCHEDULED', name='The big game', channel_id=ch.id)
        db.session.commit()
        rec_id, attach, taken = rec.id, feed._attach, []

        def a_recording_first(session, conn, member, opened):
            if not taken:
                taken.append(conn.proc is not None)
                self._preempt(rec)
            return attach(session, conn, member, opened)
        with mock.patch.object(feed, '_attach', a_recording_first):
            self._play_from('10.0.0.5', feed.feed_id_of(ch), expect=409)
        self.assertEqual(taken, [True])
        self.assertEqual(self._cuts(rec_id), (1, 1))

    def test_a_note_made_while_the_line_is_being_written_is_on_it(self):
        """dev/docs/BUGS.md 2026-12-28 (the replayed video)."""
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        (play,) = self._on('10.0.0.5', channel=ch)
        queue, lines = feed._queue_play, []

        def a_note_first(app, entry, *args, **kwargs):
            if entry.get('kind') == feed.FEED_PLAY_ENDED:
                feed._note_once(play, 'Said just now.')
                lines.append(entry)
            return queue(app, entry, *args, **kwargs)
        with mock.patch.object(feed, '_queue_play', a_note_first):
            self.open[0].close()
            self.assertTrue(_wait(lambda: lines, 10))
        self.assertEqual(lines[0]['message'].count('Said just now.'), 1)

    def _reconnected(self):
        from app.proc_utils import ReconnectJumps
        return mock.patch.object(feed, 'read_reconnect_jumps', return_value=ReconnectJumps((20.0, 21.0), (), True))

    def test_what_a_reconnect_was_sent_again_is_said_on_every_play_that_was_on_it(self):
        """dev/docs/BUGS.md 2026-12-28 (the replayed video): the note went to the connection, which has
        no line in Recent plays and which no page reads."""
        a, b, group = self._one_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        with self._reconnected():
            receiver(first).proc.kill()
            for play in (first, second):
                self.assertTrue(_wait(lambda: 'sent "Feed a" again 2 times' in feed.play_notes(play), 10),
                                feed.play_notes(play))
        self.assertTrue(first.live and second.live)

    def test_a_play_that_was_the_last_one_on_it_has_it_in_its_line(self):
        from app.database import OutputFeedPlay
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        (play,) = self._on('10.0.0.5', channel=ch)
        with self._reconnected(), mock.patch.object(feed, '_LOG_INTERVAL', 60):
            self.open[0].close()
            self.assertTrue(_wait(lambda: 'again 2 times' in feed.play_notes(play), 10))
        feed.flush_play_log()
        db.session.remove()
        line, = OutputFeedPlay.query.filter_by(client='10.0.0.5').all()
        self.assertEqual(line.message.count('sent "Shared" again 2 times'), 1)

    # ── Sound and no picture ──────────────────────────────────────────────────────

    SOUND = 'sound and no video frame at all for 30s'

    def _sound_only(self, conn, *had_one):
        """`conn`'s channel measured as sending sound alone, to plays of which `had_one` have had
        a picture before."""
        plays = feed.live_sessions()
        with feed._lock:
            conn.video = None           # nothing here reads the clip's own frames
            conn.seen_video = False
            for play in plays:
                play.seen_video = play in had_one
            conn.no_picture = self.SOUND

    @staticmethod
    def _moved(play, times):
        """Whether `play` has moved `times` times and its new channel is sending. A move names the
        new channel while the play still reads as streaming from the old one and is on no
        connection; the move is written down with the state put back to starting, so only a
        state read after it is the new channel's."""
        return len(play.failovers) >= times and play.state == feed.STATE_STREAMING

    def _scored(self, channel_id):
        from app.database import CHANNEL_PLAY_HEALTH_OBSERVATION, ChannelEvent
        feed.flush_play_log()
        db.session.remove()
        return ChannelEvent.query.filter_by(channel_id=channel_id,
                                            event_type=CHANNEL_PLAY_HEALTH_OBSERVATION).count()

    def test_everyone_who_had_a_picture_leaves_a_channel_that_sends_only_sound(self):
        """dev/docs/BUGS.md 2026-12-28 (sound and no picture), on the one connection their
        account has: the next channel can only open once both have left."""
        a, b, group = self._one_account_group()
        a_id, b_id = a.id, b.id
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        self._sound_only(receiver(first), first, second)
        for play in (first, second):
            self.assertTrue(_wait(lambda: play.failovers and play.channel_id == b_id, 15), play.to_dict())
            self.assertEqual(play.failovers[0].reason, feed.REASON_NO_PICTURE)
            self.assertTrue(play.live)
        self.assertIs(receiver(first), receiver(second))
        self.assertEqual(self._scored(a_id), 1)

    def test_a_play_that_never_had_a_picture_keeps_the_sound_the_other_one_leaves(self):
        """A radio station plays, and whoever wants a picture still gets one."""
        other, a, b, group, rec = self._two_account_group()
        a_id, b_id = a.id, b.id
        radio, tv = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        conn = receiver(radio)
        held = conn._no_picture_held = [4242]       # scored already, for a play that stayed
        self._sound_only(conn, tv)
        self.assertTrue(_wait(lambda: tv.failovers and tv.channel_id == b_id, 15), tv.to_dict())
        self.assertEqual((radio.failovers, radio.channel_id, receiver(radio)), ([], a_id, conn))
        self.assertTrue(radio.live and conn.live)
        self.assertEqual(self._scored(a_id), 0, 'one score, however many it cost')
        self.assertIs(next(iter(tv.copy_owed.values())).holder, held, 'a later answer could not settle it')

    def test_a_play_of_a_game_wants_a_picture_from_its_first_channel(self):
        ch = self._clip_channel('Only one')
        ch.in_guide = True
        db.session.commit()
        (play,) = self._on('10.0.0.5', channel=ch)
        play.seen_video = False
        self.assertFalse(feed._wants_picture(play))
        play.event_id = 4242
        self.assertTrue(feed._wants_picture(play))
        play.event_id = None

    def test_with_nowhere_to_go_the_play_stays_on_the_sound_and_says_so(self):
        ch = self._clip_channel('Only one')
        ch.in_guide = True
        db.session.commit()
        ch_id = ch.id
        (play,) = self._on('10.0.0.5', channel=ch)
        conn = receiver(play)
        self._sound_only(conn, play)
        self.assertTrue(_wait(lambda: 'so it stayed on the sound' in feed.play_notes(play), 10))
        asked = play._picture_ask_mono
        time.sleep(0.5)         # five turns of the reaper
        self.assertEqual(play._picture_ask_mono, asked, 'asked again before its time')
        self.assertTrue(play.live and conn.live)
        self.assertIs(receiver(play), conn)
        self.assertEqual(self._scored(ch_id), 1)
        self.assertEqual(len(conn._no_picture_held), 1, 'the id of what was written')
        play._picture_ask_mono = 0.0
        self.assertTrue(_wait(lambda: play._picture_ask_mono > asked, 5))
        self.assertEqual(self._scored(ch_id), 1, 'scored once, however often it asks')

    def test_when_the_next_channel_dies_too_the_play_goes_back_to_the_sound(self):
        a, b, group = self._one_account_group()
        a_id, b_id = a.id, b.id
        (play,) = self._on('10.0.0.5', feed_id=feed.feed_id_for_group(group.id))
        self._sound_only(receiver(play), play)
        self.assertTrue(_wait(lambda: self._moved(play, 1), 15), play.to_dict())
        self.assertEqual(play.channel_id, b_id)
        receiver(play).proc.kill()
        self.assertTrue(_wait(lambda: self._moved(play, 2), 20), play.to_dict())
        self.assertEqual(play.channel_id, a_id)
        self.assertIn('went back to "Feed a", which sends only sound', feed.play_notes(play))
        # And the sound stopping there too is the end of it.
        receiver(play).proc.kill()
        self.assertTrue(_wait(lambda: not play.live, 20), play.to_dict())
        self.assertEqual(play.reason, feed.REASON_NO_MEMBER)

    def test_an_error_as_a_channel_drops_leaves_no_connection_behind(self):
        """dev/docs/BUGS.md 2026-12-28 (four ways a connection was left): the plays were ended and the
        connection stayed, claimed for an end nothing would give it, holding its seat."""
        a, b, group = self._one_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        conn = receiver(first)
        with mock.patch.object(feed, '_judge_departure', side_effect=RuntimeError('boom')), \
                self.assertRaises(RuntimeError):
            feed._connection_died(conn, feed.REASON_NO_DATA, '')
        self.assertFalse(first.live or second.live or conn.live)
        self.assertEqual(self._viewer_seats(self.account), [])
        self.assertEqual(feed._connections, {})

    def test_nobody_joins_a_connection_everyone_is_being_moved_off(self):
        a, b, group = self._one_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        real, seen = feed._park_along, []

        def parks(*args):
            before = feed.receiving([a.id])
            done = real(*args)
            with feed._lock:
                seen.append((before, done, feed._joinable_locked(a)))
            seen.append(feed.receiving([a.id]))
            return done
        with mock.patch.object(feed, '_park_along', side_effect=parks):
            self._ask_move(second)
        self.assertEqual(seen, [(frozenset({a.id}), True, None), frozenset()])
        self.assertEqual((first.channel_id, second.channel_id), (b.id, b.id))

    def test_one_whose_player_leaves_during_the_move_is_not_said_to_have_ended(self):
        a, b, group = self._one_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        real = feed._failover

        def leaves(session, *args, **kwargs):
            if session is first:
                feed._finish(session, feed.REASON_CLIENT_GONE)
                return None
            return real(session, *args, **kwargs)
        with mock.patch.object(feed, '_failover', side_effect=leaves):
            body = self._ask_move(second)
        self.assertNotIn('10.0.0.5', body['message'])
        self.assertFalse(first._swap_lock.locked())

    def test_a_person_who_left_and_came_back_is_named_once(self):
        ch = self._clip_channel('Shared')
        session = feed.RelaySession(id='s1', feed_id=1, label='x', client='10.0.0.5', group_id=None,
                                    channel_id=ch.id, channel_name='Shared', account_id=self.account.id,
                                    ring=feed.Ring(1024, 0))
        session.shared_with = {
            'p1': {'login': 'mia', 'who': '10.0.0.6', 'seconds': 300.0},
            'p2': {'login': 'mia', 'who': '10.0.0.6', 'seconds': 3600.0},
            'p3': {'login': 'zoe', 'who': '10.0.0.7', 'seconds': 4.0}}
        self.assertEqual(json.loads(feed._shared_entry(session)),
                         [{'login': 'mia', 'who': '10.0.0.6', 'seconds': 3900}])

    def test_a_guests_move_never_takes_the_others(self):
        from app import channel_avoids, play_moves
        from app.database import GUEST_MOVE_CHOOSE
        other, a, b, group, _rec = self._two_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        answer = {'keep': 'play', 'reach': 'one', 'reason': 'picture', 'others': True}
        body, status = play_moves.move(second, answer, 'the TV "Den"', channel_avoids.SOURCE_TV,
                                       rule=play_moves.MoveRule(GUEST_MOVE_CHOOSE))
        self.assertEqual(status, 200, body)
        self.assertEqual((first.channel_id, second.channel_id), (a.id, b.id))

    def test_an_owners_tv_takes_the_others_and_is_not_told_who_they_are(self):
        from app import channel_avoids, play_moves
        a, b, group = self._one_account_group()
        first, second = self._on('10.0.0.5', '10.0.0.6', feed_id=feed.feed_id_for_group(group.id))
        body, status = play_moves.move(second, {'keep': 'play', 'reach': 'one', 'reason': 'picture'},
                                       'the TV "Den"', channel_avoids.SOURCE_TV)
        self.assertEqual(status, 200, body)
        self.assertEqual((first.channel_id, second.channel_id), (b.id, b.id))
        self.assertNotIn('10.0.0.5', json.dumps(body))
        # A TV app may keep quiet about moved_by_tv, so the one that did not ask gets its own code.
        self.assertEqual([[m.reason for m in s.failovers] for s in (first, second)],
                         [[feed.REASON_MOVED_ALONG], [feed.REASON_MOVED_BY_TV]])
        said = feed.move_text('Feed a', 'Feed b', feed.REASON_MOVED_ALONG)
        self.assertEqual(said, 'Moved from "Feed a" to "Feed b" by hand.')

    def test_the_accounts_time_is_counted_once_and_each_play_keeps_its_own(self):
        from app import account_stats
        from app.database import AccountStatDay, OutputFeedPlay, OutputFeedPlayStretch
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        first, second = self._on('10.0.0.5', '10.0.0.6', channel=ch)
        conn = receiver(first)
        with feed._lock:
            # On it since 100 and 60 seconds ago; the first is about to leave.
            now = time.monotonic()
            conn._counted_to = now - 100
            for s, ago in ((first, 100), (second, 60)):
                conn._aboard[s.id] = (s, now - ago)
                s._phase = (conn, self.account.id, now - ago)
                s.started_mono = now - ago
        self.open[0].close()
        self.assertTrue(_wait(lambda: not first.live, 5))
        with feed._lock:
            conn._counted_to -= 40    # and 40 seconds later the second does
            _s, since = conn._aboard[second.id]
            conn._aboard[second.id] = (second, since - 40)
            second._phase = (conn, self.account.id, since - 40)
            second.started_mono -= 40
        self.open[1].close()
        self.assertTrue(_wait(lambda: not second.live, 5))
        feed.flush_play_log()
        db.session.remove()
        lines = {p.client: p for p in OutputFeedPlay.query.all()}
        legs = {leg.play_id: leg for leg in OutputFeedPlayStretch.query.all()}
        got = {c: (legs[p.id].seconds, legs[p.id].account_seconds) for c, p in lines.items()}
        for have, want in zip(got['10.0.0.5'] + got['10.0.0.6'], (100, 100, 100, 40)):
            self.assertAlmostEqual(have, want, delta=5)
        shared = json.loads(lines['10.0.0.5'].shared_with)
        self.assertEqual([(x['login'], x['who']) for x in shared], [(USER, '10.0.0.6')])
        self.assertAlmostEqual(shared[0]['seconds'], 60, delta=5)
        account_stats.refresh_ledger()
        db.session.remove()
        self.assertAlmostEqual(sum(d.output_seconds for d in AccountStatDay.query.all()), 140, delta=8)

    def test_a_connection_is_one_row_on_every_page_with_a_line_for_each_person(self):
        a, b, group = self._one_account_group()
        self._read(self._play_from('10.0.0.5', feed.feed_id_for_group(group.id)), 1)
        self._read(self._play_from('10.0.0.6', feed.feed_id_of(a)), 1)
        self.assertTrue(_wait(lambda: all(s.state == feed.STATE_STREAMING for s in feed.live_sessions()), 5))
        db.session.remove()
        for path, card in (('/iptv-output', 'of-watching'), ('/', 'h-watching')):
            html = self.client.get(path).get_data(as_text=True)
            text = html.split(f'id="{card}"')[1].split('</section>')[0]
            self.assertEqual(text.count('side-stack'), 1, path)
            self.assertEqual(text.count('class="side-person"'), 2, path)
            self.assertIn('2 watching', text)
            self.assertIn('on 1 connection<', text)
            self.assertIn('on the channel itself', text)
            self.assertEqual(text.count('data-act="stop"'), 2, 'each person has a menu')
            self.assertIn('data-others="[&#34;10.0.0.6&#34;]"', text)
        activity = self.client.get('/iptv-output?tab=activity').get_data(as_text=True)
        self.assertIn('On 1 connection · up to', activity)
        table = activity.split('id="of-watching-all"')[1].split('</section>')[0]
        self.assertEqual(table.count('One connection'), 1)
        self.assertEqual(table.count('The connection above'), 2)
        self.assertNotIn('Not shared', table)
        got = self.client.get('/api/iptv-output/watching').get_json()
        self.assertEqual((got['count'], got['html'].count('class="pop-row"'), got['html'].count('pop-who')), (2, 1, 2))
        from app.routes.accounts import holder_views
        with self.t.app.test_request_context():
            seat = holder_views({'k': connlim.account_holders(self.account.id) and [
                ('viewer', receiver(feed.live_sessions()[0]).id, None)]}, self.account.id, None)['k']
        self.assertEqual([line[0][0] for line in seat],
                         ['2 watching', f'IPTV player 10.0.0.5 ({USER})', f'IPTV player 10.0.0.6 ({USER})'])

    def test_a_finished_play_says_who_it_shared_with(self):
        from app import output_feed_view
        from app.database import OutputFeedPlay

        def said(seconds, *shared):
            return output_feed_view.shared_text(OutputFeedPlay(
                id=1, seconds=seconds, feed_login='den', shared_with=json.dumps(
                    [{'login': login, 'who': who, 'seconds': n} for login, who, n in shared]) if shared else None))
        self.assertEqual(said(900), '')
        self.assertEqual(said(9000, ('mia', '10.0.0.6', 4800)), ', shared with mia for 1h 20m')
        self.assertEqual(said(4805, ('mia', '10.0.0.6', 4800)), ', all of it shared with mia')
        self.assertEqual(said(4800, ('den', 'Bedroom', 4800)), ', all of it shared with Bedroom')
        self.assertIn('and 1 other', said(9000, *((f'u{n}', '', 4800) for n in range(4))))

    def test_watching_now_reads_the_channels_ffmpeg_from_the_connection(self):
        ch = self._clip_channel('Shared')
        ch.in_guide = True
        db.session.commit()
        first, second = self._on('10.0.0.5', '10.0.0.6', channel=ch)
        self.assertTrue(_wait(lambda: bool(feed.play_readings(second)['ffmpeg_streams']), 10),
                        'the second play shows what the shared ffmpeg opened')
        self.assertTrue(_wait(lambda: feed.play_readings(second)['bytes_in'] > 0, 5))


class _Riding(_Relay):
    """A recording that is capturing, for a play to read: a real ffmpeg writing its segment
    file, its seat held, its live state and segment row as the recorder leaves them."""

    def setUp(self):
        super().setUp()
        from app import capture_readers
        self.readers = capture_readers
        self.addCleanup(capture_readers.reset_for_tests)
        settle = mock.patch.object(feed, 'SETTLE_SECONDS', 0.0)
        settle.start()
        self.addCleanup(settle.stop)

    def _channel(self, name='Recorded', clip='a.ts', account=None):
        ch = self._clip_channel(name, clip=clip, account=account)
        ch.in_guide = True
        db.session.commit()
        return ch

    def _write_segment(self, rec, ch, segment, clip='a.ts', channel=None):
        """A real ffmpeg copying the clip into the recording's segment file at real time, the
        first seconds at once, with the segment's row: what the recorder's launch leaves."""
        from app.database import RecordingSegment
        path = os.path.join(self.t._tmpdir, f'rec{rec.id}_seg{segment:03d}.ts')
        proc = subprocess.Popen(
            ['ffmpeg', '-v', 'error', '-y', '-readrate', '1', '-readrate_initial_burst', '8',
             '-stream_loop', '-1', '-i', os.path.join(self.clips, clip), '-c', 'copy',
             '-flush_packets', '1', '-f', 'mpegts', path], stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        db.session.add(RecordingSegment(
            recording_id=rec.id, channel_id=(channel or ch).id, segment_number=segment,
            file_path=path, started_at=datetime.utcnow(), stall_count=0,
            carrier_account_id=(channel or ch).account_id))
        db.session.commit()
        self.assertTrue(_wait(lambda: os.path.exists(path) and os.path.getsize(path) > 100_000, 15))
        return proc, path

    def _recording(self, ch, name='The game', **fields):
        """A recording of `ch` that is capturing: its seat taken, its live state registered and
        its first segment being written. (the recording, its live state, the capture's ffmpeg,
        the segment file's path)."""
        from app import recorder
        rec = make_recording(status='IN_PROGRESS', name=name, channel_id=ch.id, **fields)
        db.session.commit()
        self.assertTrue(connlim.try_acquire(ch.account_id, 'recording', rec.id))
        self.addCleanup(connlim.release, ch.account_id, 'recording', rec.id)
        proc, path = self._write_segment(rec, ch, 1)
        state = recorder.RecordingState()
        state.process, state.current_segment_num = proc, 1
        recorder._active[rec.id] = state
        return rec, state, proc, path

    def _next_segment(self, rec, state, ch, segment, channel=None):
        """The recorder closes the segment it was writing and starts `segment`."""
        from app.database import RecordingSegment
        old = state.process
        old.kill()
        old.wait()
        RecordingSegment.query.filter_by(recording_id=rec.id, ended_at=None).update(
            {'ended_at': datetime.utcnow()})
        db.session.commit()
        proc, path = self._write_segment(rec, ch, segment, channel=channel)
        state.process = proc
        state.current_segment_num = segment
        return proc, path

    def _finish_recording(self, rec, state, ch):
        from app import recorder
        state.process.kill()
        state.process.wait()
        recorder._active.pop(rec.id, None)
        rec.status = 'COMPLETED'
        db.session.commit()
        connlim.release(ch.account_id, 'recording', rec.id)

    def _viewer_seats(self, account):
        return [h for h in connlim._holders.get(account.id, []) if h[0] == 'viewer']

    def _growing(self, path, seconds=1.5):
        before = os.path.getsize(path)
        time.sleep(seconds)
        return os.path.getsize(path) - before


class RideRecordingTests(_Riding):
    """dev/docs/DESIGN-shared-connection.md 7, 8: a play of a channel a recording is capturing
    reads the recording's segment file as it is written, on no connection of its own, and
    nothing it does reaches the capture. The account allows one connection and the recording
    holds it, so a play that gets a picture here got it from the file."""

    def test_a_play_of_a_channel_being_recorded_reads_the_recordings_file(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        rec_id = rec.id
        resp = self._play(feed.feed_id_of(ch))
        self.assertTrue(b''.join(self._read(resp, 3)))
        play = self._session()
        conn = receiver(play)
        self.assertIsNot(conn, play)
        self.assertIsNotNone(conn.ride)
        self.assertEqual((conn.ride.recording_id, conn.ride.segment_number), (rec.id, 1))
        self.assertIsNone(conn.proc, 'no ffmpeg: the bytes are the recording\'s')
        self.assertEqual(self._viewer_seats(self.account), [], 'a rider holds no seat')
        self.assertEqual(self.readers.readers(rec.id), [conn.id])
        self.assertIn(f'from the recording "{rec.name}"', feed.play_notes(play))
        self.assertEqual(play.stretches[-1].rode_recording_id, rec.id)
        self.assertEqual(feed.receiving([ch.id]), frozenset({ch.id}))
        feed.play_readings(play)
        resp.close()
        self.assertTrue(_wait(lambda: not play.live and not conn.live, 5))
        self.assertEqual(play.reason, feed.REASON_CLIENT_GONE)
        self.assertEqual(self.readers.readers(rec.id), [], 'still listed as reading the recording')
        self.assertFalse(conn.ride.thread.is_alive())
        self.assertIsNone(proc.poll(), 'the capture was touched')
        self.assertEqual(play.account_seconds, {}, 'time on the account is the recording\'s')
        feed.flush_play_log()
        from app.database import OutputFeedPlayStretch
        db.session.remove()
        self.assertEqual([s.rode_recording_id for s in OutputFeedPlayStretch.query.all()], [rec_id])

    def test_the_same_tune_in_is_refused_once_nothing_is_capturing_it(self):
        """The control for every test here: with the recording's state gone and its seat still
        held, the account has nothing for a play."""
        from app import recorder
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        recorder._active.pop(rec.id)
        self._play(feed.feed_id_of(ch), expect=409)
        self.assertEqual(feed.receiving([ch.id]), frozenset())

    def _card(self, path, card):
        db.session.remove()
        return self.client.get(path).get_data(as_text=True).split(f'id="{card}"')[1].split('</section>')[0]

    def _ridden_by(self, ch, *addresses):
        for address in addresses:
            resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                                   environ_base={'REMOTE_ADDR': address})
            self.assertEqual(resp.status_code, 200)
            self.open.append(resp)
            self._read(resp, 1)
        self.assertTrue(_wait(lambda: all(s.state == feed.STATE_STREAMING for s in feed.live_sessions()), 5))

    def test_the_pages_say_a_play_is_from_a_recording_and_uses_no_connection(self):
        """dev/docs/DESIGN-shared-connection.md 12, mockup 112's recording half."""
        ch = self._channel()
        rec, _state, _proc, _path = self._recording(ch)
        rec_url = f'/recordings/{rec.id}'
        self._ridden_by(ch, '10.0.0.5')
        for path, card in (('/iptv-output', 'of-watching'), ('/', 'h-watching')):
            text = self._card(path, card)
            self.assertIn('>A recording</a>', text, path)
            self.assertIn(f'href="{rec_url}"', text)
            self.assertIn('on 0 connections<', text)
            self.assertIn('1 person is watching from a recording', text)
            self.assertNotIn(f'href="/accounts/{self.account.id}"', text, 'it is on no account\'s connection')
            self.assertIn('data-recording="The game"', text)
        table = self._card('/iptv-output?tab=activity', 'of-watching-all')
        self.assertIn('>A recording</a>', table)
        self.assertIn('>A recording</a>', self.client.get('/api/iptv-output/watching').get_json()['html'])
        self._ridden_by(ch, '10.0.0.6')
        text = self._card('/iptv-output', 'of-watching')
        self.assertEqual((text.count('side-stack'), text.count('>A recording</a>')), (1, 1), 'said once for both')
        self.assertIn('They are watching one recording', text)
        self.assertIn('2 people are watching from a recording', text)
        table = self._card('/iptv-output?tab=activity', 'of-watching-all')
        self.assertIn('From one recording', table)
        self.assertEqual(table.count('The recording above'), 2)
        self.assertNotIn('One connection', table)

    def test_the_recordings_own_pages_say_who_is_watching_it(self):
        ch = self._channel()
        rec, _state, _proc, _path = self._recording(ch)
        rec_id = rec.id
        page = f'/recordings/{rec_id}'
        self.assertNotIn('watching</a>', self.client.get(page).get_data(as_text=True))
        before = self.client.get('/api/nav-status').get_json()['recording_signature']
        self._ridden_by(ch, '10.0.0.5', '10.0.0.6')
        db.session.remove()
        html = self.client.get(page).get_data(as_text=True)
        self.assertIn('2 watching</a>', html)
        self.assertIn(f'10.0.0.6 ({USER}), for', html)
        home = self._card('/', 'h-recordings')
        self.assertIn('2 watching</span>', home)
        self.assertNotEqual(self.client.get('/api/nav-status').get_json()['recording_signature'], before,
                            'Home would not redraw the row')
        from app.routes.accounts import holder_views
        with self.t.app.test_request_context():
            seat = holder_views({'k': [('recording', rec_id, None)]}, self.account.id, None)['k']
        self.assertEqual([[words for words, _url in line] for line in seat], [
            ['Recording', '"The game"'],
            ['Watched by', f'IPTV player 10.0.0.5 ({USER})', 'on the same connection'],
            ['Watched by', f'IPTV player 10.0.0.6 ({USER})', 'on the same connection']])

    def test_a_recording_that_sent_its_viewers_away_says_so(self):
        ch = self._channel()
        rec, _state, _proc, _path = self._recording(ch)
        self.readers.join(rec.id, 'x', 1)
        self.readers.recorder_stalled(rec.id, 1)
        self.readers.verdict(rec.id, 'x')
        self.readers.leave(rec.id, 'x')
        self.readers.join(rec.id, 'x', 2)
        self.readers.recorder_stalled(rec.id, 2)
        html = self.client.get(f'/recordings/{rec.id}').get_data(as_text=True)
        self.assertIn('Not open to watch</span>', html)
        rec.status = 'COMPLETED'
        db.session.commit()
        self.assertNotIn('Not open to watch', self.client.get(f'/recordings/{rec.id}').get_data(as_text=True))

    def test_the_dialog_is_told_the_play_is_from_a_recording(self):
        copy = self._channel('Copy')
        ch = self._channel()
        group = make_group('Feeds', members=[ch, copy])
        db.session.commit()
        self._recording(ch)
        self._play(feed.feed_id_for_group(group.id))
        body = self.client.get(f'/api/iptv-output/plays/{self._session().id}/move-options').get_json()
        self.assertIs(body['recording'], True, body)
        note = feed._along_note(ch.id, self._session(), 'the TV', feed.ride_of(self._session()) is not None)
        self.assertTrue(note.endswith('along with the TV, who was watching from the same recording.'), note)

    def test_a_finished_play_says_how_much_of_it_came_from_a_recording(self):
        from app import output_feed_view
        from app.database import OutputFeedPlayStretch

        def said(*legs):
            return output_feed_view.ridden_text(None, [
                OutputFeedPlayStretch(seconds=n, rode_recording_id=rid) for n, rid in legs])
        self.assertEqual(said((900, None)), '')
        self.assertEqual(said(), '')
        self.assertEqual(said((2640, 7)), ' from a recording, no connection of its own')
        self.assertEqual(said((4, None), (2640, 7)), ' from a recording, no connection of its own')
        self.assertEqual(said((7200, None), (2400, 7)), ', 40m of it from a recording')
        self.assertEqual(said((7200, None), (3, 7)), '')

    def test_a_paused_recording_is_not_joined_by_a_new_tune_in(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        rec.status = 'PAUSED'
        db.session.commit()
        self._play(feed.feed_id_of(ch), expect=409)

    def test_two_plays_ride_one_reader(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        first = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                                environ_base={'REMOTE_ADDR': '10.0.0.5'})
        second = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                                 environ_base={'REMOTE_ADDR': '10.0.0.6'})
        self.open += [first, second]
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self._read(first, 1), self._read(second, 1)
        a, b = sorted(feed.live_sessions(), key=lambda s: s.started_mono)
        self.assertIs(receiver(a), receiver(b))
        self.assertEqual(self.readers.readers(rec.id), [receiver(a).id], 'one reader of the file')
        first.close()
        self.assertTrue(_wait(lambda: not a.live, 5))
        self.assertTrue(b.live and receiver(b).live)
        self.assertTrue(self._read(second, 1))

    def test_the_reader_goes_with_the_recording_to_its_next_segment(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 2)
        play = self._session()
        conn = receiver(play)
        first_ride = conn.ride
        self.assertTrue(_wait(lambda: conn.clock.end > 9.0, 10))
        before = conn.clock.end
        self._next_segment(rec, state, ch, 2)
        self.assertTrue(_wait(lambda: conn.ride is not first_ride and conn.ride.segment_number == 2, 5))
        self.assertFalse(first_ride.thread.is_alive())
        self.assertEqual(self.readers.readers(rec.id), [conn.id])
        # The new file starts its own timestamps again at 1.4 s; the connection's carry on
        # from where the first file's stood, so every play on it is sent one timeline.
        self.assertTrue(_wait(lambda: conn.clock.source_seconds() is not None, 10))
        starts = conn.clock._first
        self.assertGreaterEqual(starts, before, 'the next segment went out on its own timestamps')
        self.assertLess(starts, conn.clock._base + 2.0)
        self.assertTrue(_wait(lambda: conn.clock.end > starts + 1.0, 10), (starts, conn.clock.end))
        self.assertTrue(play.live)
        self.assertTrue(self._read(resp, 2))
        self.assertEqual(len(play.stretches), 1, 'the same channel, the same stretch')

    def test_a_clip_at_the_end_of_a_segment_is_held_and_dropped_at_the_next_one(self):
        """dev/docs/BUGS.md 2026-12-27: the recorder learns that a segment ended in the
        provider's offline clip when its ffmpeg exits. By then a play reading the file had been
        sent all of it."""
        from tests.support.mpegts import pes
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 2)
        play = self._session()
        conn = receiver(play)
        ride = conn.ride
        self.assertTrue(_wait(lambda: conn.clock.end > 9.0, 10))
        proc.kill()
        proc.wait()
        self.assertTrue(_wait(lambda: conn.bytes_in and time.monotonic() - conn.last_data_mono > 0.5, 10))
        ends = conn.clock.end
        with open(path, 'ab') as fh:
            fh.write(b'\xff' * (-os.path.getsize(path) % 188))
            fh.write(b''.join(pes(ends + i) for i in range(1, 601)))
        self.assertTrue(_wait(lambda: conn.ring.holding_source, 10), 'the clip was passed on')
        self.assertTrue(play.ring.holding_source)
        self._next_segment(rec, state, ch, 2)
        self.assertTrue(_wait(lambda: conn.ride is not ride and conn.clock.source_seconds() is not None, 10))
        self.assertLess(conn.clock.end, ends + 60.0, 'the next segment follows ten minutes of clip')
        self.assertLess(play.clock.end, ends + 60.0)
        self.assertGreater(play.clip_bytes_kept_back, 188 * 590)
        self.assertFalse(play.ring.holding_source)
        self.assertTrue(play.live)
        self.assertTrue(self._read(resp, 2))
        self.assertTrue(_wait(lambda: play.clock.end > ends + 1.0, 10), 'its clock stopped reading')

    def test_a_recording_that_moves_to_another_channel_ends_the_ride(self):
        ch = self._channel()
        other = self._channel('Elsewhere', clip='b.ts', account=make_account('Other', max_connections=1))
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        rec.channel_id = other.id
        db.session.commit()
        self._next_segment(rec, state, ch, 2, channel=other)
        self.assertTrue(_wait(lambda: not play.live, 5))
        self.assertEqual(play.reason, feed.REASON_RECORDING_LEFT)
        self.assertFalse(conn.live)
        self.assertEqual(self.readers.readers(rec.id), [])
        self.assertIsNone(state.process.poll())

    def test_a_merged_channels_viewer_follows_the_recording_to_its_next_channel(self):
        """The recorder names its next segment before it starts the ffmpeg. A viewer that moved
        on in between found the next channel's one connection taken by the recording and
        nothing to read, and ended with "Nothing left to play"."""
        ch = self._channel()
        elsewhere = make_account('Other', max_connections=1)
        other = self._channel('Elsewhere', clip='b.ts', account=elsewhere)
        group = make_group('Feeds', members=[ch, other])
        db.session.commit()
        rec, state, _proc, _path = self._recording(ch)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        play = self._session()
        self.assertEqual(play.channel_id, ch.id)
        self.assertTrue(connlim.try_acquire(elsewhere.id, 'recording', rec.id))
        self.addCleanup(connlim.release, elsewhere.id, 'recording', rec.id)
        rec.channel_id = other.id
        db.session.commit()
        dead = state.process
        proc, _path = self._next_segment(rec, state, ch, 2, channel=other)
        state.process = dead
        time.sleep(1.5)
        self.assertTrue(play.live, play.to_dict())
        state.process = proc
        self.assertTrue(_wait(lambda: play.channel_id == other.id or not play.live, 10))
        self.assertTrue(play.live, play.to_dict())
        self.assertTrue(_wait(lambda: self.readers.readers(rec.id), 5))
        self.assertEqual(feed.ride_of(play)['id'], rec.id)

    def test_the_first_stall_drops_the_reader_and_the_second_ends_every_rider(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        first_ride = conn.ride
        self.readers.recorder_stalled(rec.id, 1)
        self.assertTrue(_wait(lambda: first_ride.dropped, 5))
        self.assertFalse(first_ride.thread.is_alive(), 'still reading the stalled segment')
        self.assertEqual(self.readers.readers(rec.id), [])
        self.assertTrue(play.live, 'the first stall ends nobody')
        self.assertEqual(feed.receiving([ch.id]), frozenset({ch.id}),
                         'its own connection is still what receives the channel')
        self._next_segment(rec, state, ch, 2)
        self.assertTrue(_wait(lambda: conn.ride.segment_number == 2 and conn.ride.reading, 5))
        self.assertTrue(self._read(resp, 1))
        self.readers.recorder_stalled(rec.id, 2)
        self.assertTrue(_wait(lambda: not play.live, 5))
        self.assertEqual(play.reason, feed.REASON_RECORDING_FIRST)
        self.assertEqual(play.reason_text(), self.readers.ENDED_TEXT)
        self.assertIsNone(state.process.poll())
        self.assertEqual(feed.receiving([ch.id]), frozenset(), 'closed to readers until it ends')
        self._play(feed.feed_id_of(ch), expect=409)

    def test_riders_of_a_recording_that_stopped_receiving_wait_then_walk_on(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        conn.stall_timeout = 1.0
        proc.kill()
        proc.wait()
        time.sleep(0.5)
        self.assertTrue(play.live, 'it waits as a stalled channel is waited for')
        self.assertTrue(_wait(lambda: not play.live, 5))
        self.assertEqual(play.reason, feed.REASON_RECORDING_QUIET)
        self.assertIn(rec.name, play.detail)

    def test_a_recording_that_finishes_leaves_its_riders_on_a_connection_of_their_own(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        self._finish_recording(rec, state, ch)
        self.assertTrue(_wait(lambda: conn.ride is None and conn.proc is not None, 10), play.reason)
        self.assertTrue(play.live)
        self.assertIs(receiver(play), conn, 'the same connection, on an ffmpeg of its own now')
        self.assertEqual(self._viewer_seats(self.account), [('viewer', conn.id)])
        self.assertEqual([leg.rode_recording_id for leg in play.stretches], [rec.id, None])
        self.assertEqual(play.stretches[0].left_reason, feed.REASON_RECORDING_DONE)
        self.assertNotIn('no connection', feed.stretch_left_text(play.stretches[0].left_reason))
        self.assertIn('carried on with a connection of its own', feed.play_notes(play))
        self.assertTrue(self._read(resp, 2))
        resp.close()
        self.assertTrue(_wait(lambda: not conn.live, 5))
        self.assertEqual(self._viewer_seats(self.account), [])
        self.assertEqual(list(play.account_seconds), [self.account.id])

    def test_a_recording_that_finishes_with_no_connection_free_ends_its_riders(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        # Another recording takes the connection the moment this one gives it up.
        connlim.release(ch.account_id, 'recording', rec.id)
        self.assertTrue(connlim.try_acquire(ch.account_id, 'recording', 987654))
        self.addCleanup(connlim.release, ch.account_id, 'recording', 987654)
        self._finish_recording(rec, state, ch)
        self.assertTrue(_wait(lambda: not play.live, 10))
        self.assertEqual(play.reason, feed.REASON_RECORDING_ENDED)
        self.assertEqual(self._viewer_seats(self.account), [])

    def test_another_recording_on_the_account_does_not_cut_a_rider(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        self.assertFalse(feed.preempt_for_account(self.t.app, self.account.id, 987654))
        time.sleep(0.4)
        self.assertTrue(play.live and receiver(play).live)
        self.assertFalse(play.preempted)

    def test_a_move_by_a_rider_moves_the_play_and_never_the_recording(self):
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        rec, state, proc, path = self._recording(a)
        rec_id, a_id, b_id = rec.id, a.id, b.id
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        self.assertEqual(play.channel_id, a_id, 'a channel being recorded is free to join')
        self.assertIsNotNone(conn.ride)
        result = feed.move_by_hand(play.id)
        self.assertEqual(result.outcome, feed.MOVE_MOVED)
        self.assertEqual(play.channel_id, b_id)
        self.assertTrue(_wait(lambda: not conn.live, 5))
        self.assertIsNone(proc.poll(), 'the move reached the capture')
        self.assertIs(state.process, proc)
        self.assertEqual(state.current_segment_num, 1)
        db.session.remove()
        self.assertEqual(db.session.get(type(rec), rec_id).channel_id, a_id)
        self.assertEqual(self.readers.readers(rec_id), [])
        self.assertGreater(self._growing(path), 0)

    def test_a_login_watching_its_own_recordings_channel_adds_no_stream(self):
        """Section 7: at a limit of one stream the login's stream is its recording, and tuning
        in to the channel it records is watching it. Another channel is still over the limit."""
        self.login.max_streams = 1
        db.session.commit()
        ch = self._channel()
        other = self._channel('Another', clip='b.ts', account=make_account('Other', max_connections=1))
        rec, state, proc, path = self._recording(ch, made_by_login_id=self.login.id)
        self._play(feed.feed_id_of(other), expect=503)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        self.assertIsNotNone(receiver(play).ride)
        self._play(feed.feed_id_of(other), expect=503)
        self.assertTrue(play.live)

    def test_a_ride_runs_none_of_the_live_checks(self):
        """Section 8.2: the recorder's verdict acts. A ride's turn in the reaper never asks a
        delivery check, and a file that stands still while the recorder is still on it is the
        recorder's to judge."""
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        conn.stall_timeout = 0.3
        turns, real = [], feed._check_ride

        def turn(session, now):
            turns.append(session)
            return real(session, now)
        with mock.patch.object(feed, '_live_verdict', side_effect=AssertionError('judged')), \
                mock.patch.object(feed, '_member_died', side_effect=AssertionError('judged')), \
                mock.patch.object(feed, '_check_ride', side_effect=turn):
            os.kill(proc.pid, 19)       # SIGSTOP: the file stands still, its ffmpeg not exited
            try:
                time.sleep(1.2)
            finally:
                os.kill(proc.pid, 18)
        self.assertTrue(play.live and conn.live)
        self.assertTrue(turns and all(session is conn for session in turns),
                        'the reaper\'s turn for the connection is the ride\'s own, and only its')


class RideEdgesTests(_Riding):
    """What the fresh-context review of dev/changelog/2394 found untested: the login's stream
    limit once a play stops reading its own login's recording, a connection of its own that
    cannot start, the opener's place, a file that will not read, and the wait after a drop."""

    def _own_group(self):
        """A login that plays one stream at a time, recording the better channel of a group
        from its TV, with the group's other channel on an account that has a connection."""
        self.login.max_streams = 1
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        return a, b, group

    def test_a_play_that_was_watching_its_logins_recording_does_not_become_a_second_stream(self):
        a, b, group = self._own_group()
        rec, state, proc, path = self._recording(a, made_by_login_id=self.login.id)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        self.assertEqual(conn.ride.made_by_login_id, self.login.id)
        conn.ride.error = 'Input/output error'
        self.assertTrue(_wait(lambda: not play.live, 5))
        self.assertEqual(play.reason, feed.REASON_RECORDING_QUIET)
        self.assertEqual(play.failovers, [], 'it moved to another channel beside its recording')
        self.assertIn('plays 1 stream at a time, and its recording is one of them', play.detail)

    def test_another_logins_rider_of_the_same_recording_moves_on_as_any_play_does(self):
        a, b, group = self._own_group()
        b_id = b.id
        rec, state, proc, path = self._recording(a)          # nobody's: made on the website
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        play = self._session()
        receiver(play).ride.error = 'Input/output error'
        self.assertTrue(_wait(lambda: play.failovers, 5), play.to_dict())
        self.assertTrue(play.live)
        self.assertEqual(play.channel_id, b_id)
        self.assertEqual(play.failovers[0][2], feed.REASON_RECORDING_QUIET)

    def test_two_tvs_watching_their_logins_recording_fit_the_limit_again_when_it_ends(self):
        self.login.max_streams = 1
        ch = self._channel()
        rec, state, proc, path = self._recording(ch, made_by_login_id=self.login.id)
        first = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                                environ_base={'REMOTE_ADDR': '10.0.0.5'})
        second = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                                 environ_base={'REMOTE_ADDR': '10.0.0.6'})
        self.open += [first, second]
        self.assertEqual((first.status_code, second.status_code), (200, 200),
                         'watching the recording adds no stream, from either TV')
        self._read(first, 1), self._read(second, 1)
        older, newer = sorted(feed.live_sessions(), key=lambda s: s.started_mono)
        conn = receiver(older)
        self._finish_recording(rec, state, ch)
        self.assertTrue(_wait(lambda: not newer.live, 10))
        self.assertEqual(newer.reason, feed.REASON_RECORDING_ENDED)
        self.assertIn('plays 1 stream at a time', newer.detail)
        self.assertTrue(_wait(lambda: conn.ride is None and conn.proc is not None, 10))
        self.assertTrue(older.live, 'the one the limit has room for carries on')

    def test_a_tune_in_let_in_as_watching_that_took_a_connection_is_refused_after_all(self):
        """The file cannot be read, and the account has a second connection: without the look
        after the start the login would hold its recording and a live play at a limit of one."""
        self.login.max_streams = 1
        self.account.max_connections = 2
        ch = self._channel()
        rec, state, proc, path = self._recording(ch, made_by_login_id=self.login.id)
        with mock.patch.object(feed, '_start_ride', return_value=False) as start:
            resp = self._play(feed.feed_id_of(ch), expect=503)
        self.assertEqual(start.call_count, 1, 'the same file was opened again for the same play')
        self.assertIn('counts as one of its streams', resp.get_json()['error'] if resp.is_json
                      else resp.get_data(as_text=True))
        self.assertEqual(feed.live_sessions(), [])
        self.assertTrue(_wait(lambda: self._viewer_seats(self.account) == [], 5))
        self.assertEqual(self.readers.readers(rec.id), [])

    def test_a_file_that_cannot_be_read_leaves_no_reader_and_the_play_asks_for_a_connection(self):
        from app.database import RecordingSegment
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        RecordingSegment.query.filter_by(recording_id=rec.id).update(
            {'file_path': os.path.join(self.t._tmpdir, 'not-there.ts')})
        db.session.commit()
        with self.assertLogs('app.output_feed', level='WARNING') as logged:
            self._play(feed.feed_id_of(ch), expect=409)      # the recording holds the one connection
        said = [line for line in logged.output if 'could not be read' in line]
        self.assertEqual(len(said), 1, 'said once, however long the tune-in waited for a seat')
        self.assertEqual(self.readers.readers(rec.id), [], 'a reader nobody will ever take off')
        self.assertEqual(feed.receiving([ch.id]), frozenset({ch.id}))
        self.assertEqual(len(feed._connections), 0)
        # A play that keeps asking for the channel (a tune-in waiting out a channel change for
        # a seat asks every few milliseconds) does not open the same file again.
        asking = feed.RelaySession(id='asking', feed_id=feed.feed_id_of(ch), label='x', client='',
                                   group_id=None, channel_id=ch.id, channel_name=ch.name,
                                   account_id=ch.account_id, ring=feed.Ring(1 << 20, 0.0),
                                   app=self.t.app)
        with mock.patch.object(feed, '_start_ride', return_value=False) as start:
            self.assertIsNone(feed._open_ride(asking, ch, None))
            self.assertIsNone(feed._open_ride(asking, ch, None))
        self.assertEqual(start.call_count, 1)

    def test_the_play_that_opens_a_ride_holds_a_place_on_it_while_it_starts(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        seen, real = [], feed._start_ride

        def start(conn):
            seen.append((set(conn._pending), feed._claim_close_locked(conn)))
            return real(conn)
        with mock.patch.object(feed, '_start_ride', side_effect=start):
            resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        (pending, closable), = seen
        self.assertEqual(pending, {play.id})
        self.assertFalse(closable, 'another play leaving could have closed it under its start')
        self.assertEqual(receiver(play)._pending, set())

    def test_a_play_that_may_not_come_from_the_recordings_account_does_not_read_its_file(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        outsider = feed.RelaySession(id='outsider', feed_id=feed.feed_id_of(ch), label='x', client='',
                                     group_id=None, channel_id=ch.id, channel_name=ch.name,
                                     account_id=ch.account_id, ring=feed.Ring(1 << 20, 0.0),
                                     app=self.t.app)
        self.assertIsNone(feed._open_ride(outsider, ch, frozenset({self.account.id + 99})))
        self.assertEqual(self.readers.readers(rec.id), [])
        self.assertEqual(len(feed._connections), 0)

    def test_a_connection_of_its_own_that_cannot_start_ends_the_plays_and_holds_nothing(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        with mock.patch.object(feed, 'build_relay_cmd', side_effect=RuntimeError('boom')), \
                self.assertLogs('app.output_feed', level='ERROR'):
            self._finish_recording(rec, state, ch)
            self.assertTrue(_wait(lambda: not play.live, 10), 'left live with nothing feeding it')
        self.assertEqual(play.reason, feed.REASON_RECORDING_ENDED)
        self.assertFalse(conn.live)
        self.assertEqual(self._viewer_seats(self.account), [], 'the seat taken for it was kept')

    def test_a_reader_that_dies_of_anything_moves_its_plays_on(self):
        """dev/docs/BUGS.md 2026-12-28 (four ways a connection was left): an error of ChannelBin's own
        in the file reader said nothing, and its plays sat on a file nobody was reading."""
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        self._read(self._play(feed.feed_id_of(ch)), 1)
        play = self._session()
        with mock.patch.object(feed, '_take_chunk', side_effect=RuntimeError('boom')), \
                self.assertLogs('app.output_feed', level='ERROR'):
            self.assertTrue(_wait(lambda: not play.live, 10), 'left live with nothing feeding it')
        self.assertEqual(play.reason, feed.REASON_RECORDING_QUIET)
        self.assertIsNone(proc.poll(), 'the capture is not touched')

    def test_a_file_that_would_not_start_leaves_the_connections_clock_where_it_was(self):
        """The same entry: the clock had read the other recording's file, so the ffmpeg that took
        over next carried on from timestamps no player was ever sent."""
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        self._read(self._play(feed.feed_id_of(ch)), 1)
        conn = receiver(self._session())
        conn.clock.start_at(5000.0)
        ride = feed._Ride(rec.id, rec.name, state, 1, path, key='another')
        with mock.patch.object(feed.threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")):
            self.assertFalse(feed._start_ride(conn, ride))
        self.assertIn('new thread', ride.error)
        self.assertEqual(conn.clock.end, 5000.0)
        self.assertIsNot(conn.ride, ride)
        self.assertNotIn('another', self.readers.readers(rec.id))

    def test_after_a_drop_the_plays_wait_out_the_recorders_restart_delay_too(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        conn = receiver(play)
        ride = conn.ride
        self.assertEqual(ride.patience, conn.stall_timeout + 30, 'the restart delay on top of the stall timeout')
        conn.stall_timeout = 0.3
        self.readers.recorder_stalled(rec.id, 1)
        self.assertTrue(_wait(lambda: ride.dropped, 5))
        time.sleep(1.0)
        self.assertTrue(play.live, 'given only the stall timeout, it walked on before the restart')
        ride.patience = 0.5
        self.assertTrue(_wait(lambda: not play.live, 5))
        self.assertEqual(play.reason, feed.REASON_RECORDING_QUIET)


class RideLeavesTheCaptureAloneTests(_Riding):
    """Product principle 2 for a rider: whatever the play reading the file does, the capture
    writes on at its pace, its process and its segment untouched. The capture here is an
    ffmpeg writing a file, held to the clip's own rate over two seconds after the rider has
    misbehaved; the real recorder and its watchdog with a rider on them are the capture
    tier's (tests/capture/scenario_ride_recording.py), judged by the simulator's answer key."""

    def _ridden(self):
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp = self._play(feed.feed_id_of(ch))
        self._read(resp, 1)
        play = self._session()
        return rec, state, proc, path, resp, play

    def _assert_untouched(self, state, proc, path):
        # The clip's own rate: what a capture nobody reads writes in the same two seconds.
        clip = os.path.join(self.clips, 'a.ts')
        pace = os.path.getsize(clip) / 40.0
        grew = self._growing(path, 2.0)
        self.assertGreater(grew, pace * 2.0 * 0.6, 'the capture fell behind its pace')
        self.assertLess(grew, pace * 2.0 * 1.6)
        self.assertIsNone(proc.poll())
        self.assertIs(state.process, proc)
        self.assertEqual(state.current_segment_num, 1)
        self.assertFalse(state.stop_event.is_set())

    def test_a_rider_that_stops_reading_ends_alone(self):
        rec, state, proc, path, resp, play = self._ridden()
        play.idle_timeout = 0.5         # it reads nothing more from here
        self.assertTrue(_wait(lambda: not play.live, 10))
        self.assertEqual(play.reason, feed.REASON_IDLE)
        self._assert_untouched(state, proc, path)

    def test_a_rider_that_disconnects_ends_alone(self):
        rec, state, proc, path, resp, play = self._ridden()
        resp.close()
        self.assertTrue(_wait(lambda: not play.live, 5))
        self._assert_untouched(state, proc, path)

    def test_a_rider_that_is_killed_ends_alone(self):
        rec, state, proc, path, resp, play = self._ridden()
        conn = receiver(play)
        self.assertTrue(feed.stop_session(play.id))
        self.assertTrue(_wait(lambda: not conn.live, 5))
        self.assertFalse(conn.ride.thread.is_alive())
        self._assert_untouched(state, proc, path)

    def test_a_reader_whose_file_read_fails_ends_its_plays_only(self):
        rec, state, proc, path, resp, play = self._ridden()
        conn = receiver(play)
        conn.ride.error = 'Input/output error'
        self.assertTrue(_wait(lambda: not play.live, 5))
        self.assertEqual(play.reason, feed.REASON_RECORDING_QUIET)
        self._assert_untouched(state, proc, path)


class HandOverTests(_Riding):
    """dev/docs/DESIGN-shared-connection.md 9: a recording that takes the connection its own
    channel is being watched on cuts and moves nobody. The plays carry on from its file, in
    the same response, and the recording has its seat before any of that happens."""

    def _takes_the_seat(self, ch, name='The game', **fields):
        """A scheduled recording of `ch` takes its seat the way the recorder does, and is not
        capturing yet."""
        from app.recorder import _try_acquire_slot_with_preemption
        rec = make_recording(status='SCHEDULED', name=name, channel_id=ch.id, **fields)
        db.session.commit()
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, ch.account_id,
                                                          channel_id=ch.id))
        self.addCleanup(connlim.release, ch.account_id, 'recording', rec.id)
        return rec

    def _captures(self, rec, ch):
        """The recording that holds its seat starts capturing: what the launch leaves."""
        from app import recorder
        rec.status = 'IN_PROGRESS'
        db.session.commit()
        proc, path = self._write_segment(rec, ch, 1)
        state = recorder.RecordingState()
        state.process, state.current_segment_num = proc, 1
        recorder._active[rec.id] = state
        self.addCleanup(recorder._active.pop, rec.id, None)
        return state, proc, path

    def _on_the_file(self, play, conn, rec_id, note):
        """Whether `conn` reads recording `rec_id`'s file and `play` is all the way onto it. The
        read starts first; the play's stretch and then its note (`note`, a part of it) follow on
        the thread doing the move, so a look at either waits for the note
        (dev/docs/BUGS.md 2026-12-27)."""
        ride = conn.ride
        return (ride is not None and ride.recording_id == rec_id and ride.reading
                and play.stretches[-1].rode_recording_id == rec_id
                and note in feed.play_notes(play))

    def _watching(self, ch, address='10.0.0.5'):
        resp = self.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                               environ_base={'REMOTE_ADDR': address})
        self.assertEqual(resp.status_code, 200)
        self.open.append(resp)
        self._read(resp, 1)
        return resp, max(feed.live_sessions(), key=lambda s: s.started_mono)

    def _pages_name_the_recording(self, play, rec_id, waiting):
        """From the moment the recording has the connection, the pages say the play is the
        recording's and uses none, whether or not the file is being read yet."""
        db.session.remove()
        for path, card in (('/iptv-output', 'of-watching'), ('/iptv-output?tab=activity', 'of-watching-all'),
                           ('/', 'h-watching')):
            text = self.client.get(path).get_data(as_text=True).split(f'id="{card}"')[1].split('</section>')[0]
            self.assertIn('on 0 connections<', text, path)
            self.assertIn(f'href="/recordings/{rec_id}"', text, path)
            self.assertIn('data-recording="The game"', text, path)
            self.assertNotIn(f'href="/accounts/{self.account.id}"', text, path)
            self.assertEqual('as soon as that has started' in text, waiting, path)

    def test_the_recording_takes_the_seat_and_the_play_carries_on_from_its_file(self):
        ch = self._channel()
        resp, play = self._watching(ch)
        conn = receiver(play)
        own = conn.proc
        self.assertEqual(self._viewer_seats(self.account), [('viewer', conn.id)])
        rec = self._takes_the_seat(ch)
        rec_id, rec_name, ch_id = rec.id, rec.name, ch.id
        # The moment the acquire returns: the seat is the recording's, the provider connection
        # is closed, and the play is neither ended nor moved.
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec_id)])
        self.assertIsNotNone(own.poll(), 'the viewers\' ffmpeg outlived the seat it lost')
        self.assertTrue(play.live and conn.live)
        self.assertIs(receiver(play), conn)
        self.assertIsNone(conn.ride)
        self.assertTrue(feed.uses_no_seat(play), 'it is on no provider connection from here on')
        self.assertEqual(feed.ride_of(play), {'id': rec_id, 'name': '', 'waiting': True})
        self._pages_name_the_recording(play, rec_id, waiting=True)
        rec, ch = db.session.get(type(rec), rec_id), db.session.get(type(ch), ch_id)
        signature = self.client.get('/api/nav-status').get_json()['feed_signature']
        state, proc, path = self._captures(rec, ch)
        self.assertTrue(_wait(lambda: self._on_the_file(play, conn, rec_id, 'started on'), 10),
                        play.reason)
        self.assertNotEqual(self.client.get('/api/nav-status').get_json()['feed_signature'], signature,
                            'Home would go on showing the account: the channel did not change')
        self.assertEqual(conn.ride.recording_id, rec_id)
        self._pages_name_the_recording(play, rec_id, waiting=False)
        ch = db.session.get(type(ch), ch_id)
        sent = play.bytes_sent
        self.assertTrue(self._read(resp, 3), 'the same response carries on')
        self.assertTrue(_wait(lambda: play.bytes_sent > sent, 5))
        self.assertTrue(play.live)
        self.assertEqual(play.failovers, [], 'a hand-over is not a move')
        self.assertEqual([leg.rode_recording_id for leg in play.stretches], [None, rec_id])
        self.assertEqual(play.stretches[0].left_reason, feed.REASON_HANDED_TO_RECORDING)
        self.assertIn(f'The recording "{rec_name}" started on "{ch.name}"', feed.play_notes(play))
        # Nothing of the hand-over took a seat, the recording's least of all.
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec_id)])
        self.assertEqual(self.readers.readers(rec_id), [conn.id])
        self.assertIsNone(proc.poll(), 'the capture was touched')
        db.session.remove()
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').count(), 0)
        said = [e for e in RecordingEvent.query.filter_by(recording_id=rec_id).all()
                if 'carried on from this recording' in (e.detail or '')]
        self.assertEqual(len(said), 1, 'the recording\'s timeline does not say what it took')
        # Time on the account stopped where the provider connection did.
        self.assertEqual(list(play.account_seconds), [self.account.id])
        before = play.account_seconds[self.account.id]
        time.sleep(0.5)
        resp.close()
        self.assertTrue(_wait(lambda: not play.live and not conn.live, 5))
        self.assertEqual(play.account_seconds[self.account.id], before)

    def test_everybody_on_the_connection_carries_on(self):
        ch = self._channel()
        first, a = self._watching(ch)
        second, b = self._watching(ch, '10.0.0.6')
        conn = receiver(a)
        self.assertIs(receiver(b), conn)
        rec = self._takes_the_seat(ch)
        self._captures(rec, ch)
        self.assertTrue(_wait(lambda: conn.ride is not None and conn.ride.reading, 10))
        self.assertTrue(a.live and b.live)
        self.assertTrue(self._read(first, 2) and self._read(second, 2))
        self.assertEqual(sorted(feed.plays_on(conn), key=lambda s: s.started_mono), [a, b])
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec.id)])
        # One leaves: the other is not touched.
        first.close()
        self.assertTrue(_wait(lambda: not a.live, 5))
        self.assertTrue(b.live and conn.live)

    def test_a_play_that_joins_while_the_file_is_waited_for_is_timed_on_no_account(self):
        """dev/docs/BUGS.md 2026-12-28 (a play joining a hand-over): there is no provider connection
        then, and what the old one last sent is not shown before the recording's file."""
        ch = self._channel()
        first, a = self._watching(ch)
        conn = receiver(a)
        rec = self._takes_the_seat(ch)
        self.assertIsNotNone(conn._handing)
        url, got = f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts', []
        # The answer is held until there is something to send, so it is asked for beside the rest.
        asking = threading.Thread(target=lambda: got.append(self.t.app.test_client().get(
            url, environ_base={'REMOTE_ADDR': '10.0.0.6'})), daemon=True)
        asking.start()
        self.assertTrue(_wait(lambda: len(feed.live_sessions()) == 2, 10))
        b = max(feed.live_sessions(), key=lambda s: s.started_mono)
        self.assertTrue(_wait(lambda: b._phase is not None, 5))
        self.assertIs(receiver(b), conn)
        self.assertEqual((b.stretches[0].host, b._phase[1], b.ring.size), ('', None, 0))
        self._captures(rec, ch)
        self.assertTrue(_wait(lambda: conn.ride is not None, 10))
        conn.seen_video = a.seen_video = False
        conn.ride.state.seen_video = True
        self.assertTrue(_wait(lambda: a.seen_video, 5), 'the file it reads has had a picture')
        asking.join(15)
        self.assertEqual([r.status_code for r in got], [200])
        self.open.extend(got)
        self.assertTrue(self._read(got[0], 2))
        self.assertEqual(b.account_seconds, {})

    def test_the_first_bytes_read_of_the_file_are_never_dropped(self):
        """A reader that runs before its connection is on the file drops what it reads, and the
        picture then has a hole (dev/changelog/2409)."""
        ch = self._channel()
        self._watching(ch)
        on_the_file = []
        ride_loop, start = feed._ride_loop, threading.Thread.start

        def reads(c, ride, *args):
            on_the_file.append(c.ride is ride)
            ride_loop(c, ride, *args)

        def and_runs(thread):
            start(thread)
            if thread.name.startswith('relay-ride-'):
                time.sleep(0.3)         # it is well into the file before start() returns
        with mock.patch.object(feed, '_ride_loop', reads), \
                mock.patch.object(threading.Thread, 'start', and_runs):
            rec = self._takes_the_seat(ch)
            self._captures(rec, ch)
            # The reader itself: `ride.reading` is set before its thread is started.
            self.assertTrue(_wait(lambda: on_the_file, 10))
        self.assertEqual(on_the_file, [True])

    def test_a_play_on_the_file_is_not_moved_for_what_the_old_connection_sent(self):
        """The recorder judges its own stream, and may have the picture back by now."""
        ch = self._channel()
        resp, play = self._watching(ch)
        conn = receiver(play)
        rec = self._takes_the_seat(ch)
        rec_id = rec.id
        self._captures(rec, ch)
        self.assertTrue(_wait(lambda: self._on_the_file(play, conn, rec_id, 'started on'), 10))
        with mock.patch.object(feed, '_leave_for_a_picture') as leave:
            play.seen_video, conn.no_picture = True, 'sound and no video frame at all for 30s'
            time.sleep(0.5)     # five turns of the reaper
        leave.assert_not_called()

    def test_a_recording_that_never_captures_cuts_the_play_with_the_alert(self):
        ch = self._channel()
        resp, play = self._watching(ch)
        conn = receiver(play)
        conn.stall_timeout = 0.6
        rec = self._takes_the_seat(ch)
        self.assertTrue(play.live, 'cut before the recording had a chance to start')
        self.assertTrue(_wait(lambda: not play.live, 10))
        self.assertEqual(play.reason, feed.REASON_PREEMPTED)
        self.assertIn('was not receiving the channel in time', play.detail)
        self.assertTrue(_wait(lambda: not conn.live, 5))
        self.assertEqual(connlim._holders.get(self.account.id), [('recording', rec.id)])
        db.session.remove()
        self.assertEqual(Alert.query.filter_by(alert_type='VIEWER_PREEMPTED').count(), 1)

    def test_a_recording_that_did_not_start_is_not_waited_for(self):
        ch = self._channel()
        resp, play = self._watching(ch)
        rec = self._takes_the_seat(ch)
        rec.status = 'FAILED'
        db.session.commit()
        self.assertTrue(_wait(lambda: not play.live, 5), 'waited out the stall timeout')
        self.assertEqual(play.reason, feed.REASON_PREEMPTED)
        self.assertIn('the recording did not start', play.detail)

    def test_a_merged_channels_play_moves_when_the_recording_never_captures(self):
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        a_id, b_id = a.id, b.id
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        play = self._session()
        self.assertEqual(play.channel_id, a_id)
        receiver(play).stall_timeout = 0.6
        self._takes_the_seat(a)
        self.assertTrue(_wait(lambda: play.failovers, 10), play.to_dict())
        self.assertTrue(play.live)
        self.assertEqual(play.channel_id, b_id)
        self.assertEqual(play.failovers[0][2], feed.REASON_MOVED_FOR_RECORDING)
        self.assertEqual(play.stretches[0].left_reason, feed.REASON_MOVED_FOR_RECORDING)

    def test_a_recording_of_another_channel_still_cuts_the_play(self):
        """The control: only the channel the recording captures is handed over."""
        ch = self._channel()
        other = self._channel('Another', clip='b.ts')
        resp, play = self._watching(ch)
        from app.recorder import _try_acquire_slot_with_preemption
        rec = make_recording(status='SCHEDULED', name='Elsewhere', channel_id=other.id)
        db.session.commit()
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec.id, self.account.id,
                                                          channel_id=other.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', rec.id)
        self.assertFalse(play.live)
        self.assertEqual(play.reason, feed.REASON_PREEMPTED)

    def test_a_play_barred_from_the_recordings_account_is_cut_and_the_rest_carry_on(self):
        ch = self._channel()
        first, a = self._watching(ch)
        second, b = self._watching(ch, '10.0.0.6')
        conn = receiver(a)
        real = feed._carriers

        def carriers(session, cfg=None):
            return frozenset({self.account.id + 99}) if session is b else real(session, cfg)

        rec = self._takes_the_seat(ch)
        with mock.patch.object(feed, '_carriers', carriers):
            self._captures(rec, ch)
            self.assertTrue(_wait(lambda: conn.ride is not None and conn.ride.reading, 10))
        self.assertFalse(b.live)
        self.assertEqual(b.reason, feed.REASON_PREEMPTED)
        self.assertIn('may not play from the account the recording is on', b.detail)
        self.assertTrue(a.live and conn.live)
        self.assertEqual(feed.plays_on(conn), [a])

    def test_the_last_play_leaving_while_the_recording_opens_closes_the_connection(self):
        ch = self._channel()
        resp, play = self._watching(ch)
        conn = receiver(play)
        self._takes_the_seat(ch)
        resp.close()
        self.assertTrue(_wait(lambda: not play.live and not conn.live, 5))
        self.assertEqual(play.reason, feed.REASON_CLIENT_GONE)
        self.assertEqual(len(feed._connections), 0)

    def _duplicate(self):
        """An account with room for both: a play of a channel, and then a recording of it that
        took the spare connection and left the play alone."""
        self.account.max_connections = 3
        db.session.commit()
        ch = self._channel()
        resp, play = self._watching(ch)
        conn = receiver(play)
        rec, state, proc, path = self._recording(ch)
        self.assertIsNotNone(conn.proc, 'a recording with a connection to spare touched the play')
        self.assertIsNone(conn.ride)
        feed._duplicates_looked = 0.0
        feed._note_duplicates()
        self.assertEqual(feed._duplicating, {conn.id: rec.id})
        return ch, resp, play, conn, rec

    def test_a_connection_that_duplicates_a_recording_gives_its_seat_up_first(self):
        ch, resp, play, conn, rec = self._duplicate()
        rec_id, rec_name = rec.id, rec.name
        # An older play of another channel, which by age alone would be the one cut.
        other = self._channel('Another', clip='b.ts')
        other_resp, watching = self._watching(other, '10.0.0.6')
        watching.started_mono = play.started_mono - 100
        receiver(watching).started_mono = conn.started_mono - 100
        self.assertEqual(feed.viewer_give_way(), {conn.id: connlim.VIEWER_DUPLICATE})
        third = self._channel('Third', clip='b.ts')
        from app.recorder import _try_acquire_slot_with_preemption
        new = make_recording(status='SCHEDULED', name='Third game', channel_id=third.id)
        db.session.commit()
        self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, new.id, self.account.id,
                                                          channel_id=third.id))
        self.addCleanup(connlim.release, self.account.id, 'recording', new.id)
        self.assertTrue(watching.live and receiver(watching).proc.poll() is None,
                        'the play that would lose its picture was cut first')
        self.assertTrue(_wait(lambda: self._on_the_file(play, conn, rec_id, 'was receiving it too'), 10),
                        play.reason)
        self.assertEqual(conn.ride.recording_id, rec_id)
        self.assertTrue(play.live)
        self.assertTrue(self._read(resp, 2))
        self.assertIn(f'The recording "{rec_name}" was receiving it too', feed.play_notes(play))
        self.assertEqual(sorted(h[0] for h in connlim._holders.get(self.account.id)),
                         ['recording', 'recording', 'viewer'])

    def test_the_look_for_duplicates_forgets_a_recording_that_ended(self):
        ch, resp, play, conn, rec = self._duplicate()
        from app import recorder
        recorder._active.pop(rec.id)
        feed._duplicates_looked = 0.0
        feed._note_duplicates()
        self.assertEqual(feed._duplicating, {})
        self.assertEqual(feed.viewer_give_way(), {})

    def test_a_login_at_its_limit_moves_onto_its_own_recording(self):
        """Its recording took a spare connection, so nothing needed the play's. The login plays
        one stream at a time all the same: the play moves onto the recording, which adds none,
        and does not end."""
        self.login.max_streams = 1
        self.account.max_connections = 2
        db.session.commit()
        ch = self._channel()
        resp, play = self._watching(ch)
        conn = receiver(play)
        own = conn.proc
        rec = make_recording(status='SCHEDULED', name='My game', channel_id=ch.id,
                             made_by_login_id=self.login.id)
        db.session.commit()
        rec_id = rec.id
        feed.recording_starting(self.login.id, rec_id, rec.name)
        self.assertTrue(connlim.try_acquire(ch.account_id, 'recording', rec_id))
        self.addCleanup(connlim.release, ch.account_id, 'recording', rec_id)
        self._captures(rec, ch)
        self.assertTrue(_wait(lambda: self._on_the_file(play, conn, rec_id, 'made from a TV on this login'),
                              10), play.reason)
        self.assertTrue(play.live, play.reason)
        self.assertIsNotNone(own.poll())
        self.assertEqual(conn.ride.recording_id, rec_id)
        # Given up last, once the play is on the file (_switch_to_recording).
        self.assertTrue(_wait(lambda: self._viewer_seats(self.account) == [], 5),
                        'it kept the connection it gave up')
        self.assertIn('made from a TV on this login', feed.play_notes(play))
        self.assertTrue(self._read(resp, 2))
        time.sleep(0.5)
        self.assertTrue(play.live, 'ended for the limit after all')

    def test_a_login_and_an_account_both_at_one_keep_the_picture(self):
        """The TV records the channel it is watching, on a login of one stream and an account
        of one connection: the recording takes the connection and the play is handed to it.
        The login's limit, which the reaper settles, must leave a play alone while its
        connection is being handed over, however the two threads' looks fall."""
        self.login.max_streams = 1
        db.session.commit()
        ch = self._channel()
        resp, play = self._watching(ch)
        conn = receiver(play)
        rec = make_recording(status='SCHEDULED', name='My game', channel_id=ch.id,
                             made_by_login_id=self.login.id)
        db.session.commit()
        rec_id = rec.id
        from app.recorder import _try_acquire_slot_with_preemption
        feed.recording_starting(self.login.id, rec_id, rec.name)
        real = feed._take_up

        def slow_take_up(*args, **kw):
            # The reaper gets several turns between the file appearing and the hand-over.
            time.sleep(0.6)
            return real(*args, **kw)

        with mock.patch.object(feed, '_take_up', slow_take_up):
            self.assertTrue(_try_acquire_slot_with_preemption(self.t.app, rec_id, ch.account_id,
                                                              channel_id=ch.id))
            self.addCleanup(connlim.release, ch.account_id, 'recording', rec_id)
            self._captures(rec, ch)
            self.assertTrue(_wait(lambda: (conn.ride is not None and conn.ride.reading)
                                  or not play.live, 10))
        self.assertTrue(play.live, play.reason)
        self.assertEqual(conn.ride.recording_id, rec_id)
        time.sleep(0.5)
        self.assertTrue(play.live, 'ended for the limit after the hand-over')

    def test_a_recording_of_another_channel_leaves_a_connection_between_two_recordings_alone(self):
        """A connection going from a finished recording's file to the next recording's has
        neither file nor ffmpeg for a moment, and never had a seat: another recording's
        preemption on the account must find nothing of its to cut."""
        self.account.max_connections = 2
        db.session.commit()
        ch = self._channel()
        rec, state, proc, path = self._recording(ch, name='First half')
        resp, play = self._watching(ch)
        conn = receiver(play)
        nxt, nxt_state, nxt_proc, nxt_path = self._recording(ch, name='Second half')
        next_id = nxt.id
        real = feed._take_up
        cut = []

        def take_up_after_a_preemption(*args, **kw):
            cut.append(feed.preempt_for_account(self.t.app, self.account.id, 987654, movers=[]))
            return real(*args, **kw)

        with mock.patch.object(feed, '_take_up', take_up_after_a_preemption):
            self._finish_recording(rec, state, ch)
            self.assertTrue(_wait(lambda: cut and conn.ride is not None
                                  and conn.ride.recording_id == next_id and conn.ride.reading, 10),
                            play.reason)
        self.assertEqual(cut, [False], 'a recording cut a connection that held no seat')
        self.assertTrue(play.live and conn.live)
        self.assertFalse(conn.preempted or conn._closing)

    def test_a_login_at_its_limit_still_gives_way_on_another_channel(self):
        """The control for the test above: a play of a channel its recording is not on ends."""
        self.login.max_streams = 1
        self.account.max_connections = 2
        db.session.commit()
        ch = self._channel()
        other = self._channel('Another', clip='b.ts')
        resp, play = self._watching(other)
        rec = make_recording(status='SCHEDULED', name='My game', channel_id=ch.id,
                             made_by_login_id=self.login.id)
        db.session.commit()
        feed.recording_starting(self.login.id, rec.id, rec.name)
        self.assertTrue(connlim.try_acquire(ch.account_id, 'recording', rec.id))
        self.addCleanup(connlim.release, ch.account_id, 'recording', rec.id)
        self._captures(rec, ch)
        self.assertTrue(_wait(lambda: not play.live, 10))
        self.assertEqual(play.reason, feed.REASON_OWN_RECORDING)

    def test_a_recording_that_ends_hands_its_riders_to_the_next_one_on_the_channel(self):
        self.account.max_connections = 2
        db.session.commit()
        ch = self._channel()
        rec, state, proc, path = self._recording(ch, name='First half')
        resp, play = self._watching(ch)
        conn = receiver(play)
        self.assertEqual(conn.ride.recording_id, rec.id)
        nxt, nxt_state, nxt_proc, nxt_path = self._recording(ch, name='Second half')
        first_id, next_id = rec.id, nxt.id
        self._finish_recording(rec, state, ch)
        self.assertTrue(_wait(lambda: self._on_the_file(play, conn, next_id, '"Second half" was receiving'),
                              10), play.reason)
        self.assertTrue(play.live)
        self.assertIsNone(conn.proc)
        self.assertEqual(self._viewer_seats(self.account), [], 'it took a seat it did not need')
        self.assertEqual([leg.rode_recording_id for leg in play.stretches], [first_id, next_id])
        self.assertIn('"Second half" was receiving', feed.play_notes(play))
        self.assertTrue(self._read(resp, 2))
        self.assertEqual(self.readers.readers(next_id), [conn.id])
        self.assertIsNone(nxt_proc.poll())

    def test_the_connection_of_its_own_after_a_recording_waits_for_the_provider_to_let_go(self):
        """dev/docs/BUGS.md 2026-12-27: the connection that read the recording is itself what
        is registered for the channel, which the settle wait took for a channel already being
        received and so never waited. A provider still counting the recording's connection
        then refused the play's own, and the play ended."""
        ch = self._channel()
        rec, state, proc, path = self._recording(ch)
        resp, play = self._watching(ch)
        conn = receiver(play)
        with mock.patch.object(feed, 'SETTLE_SECONDS', 1.5):
            self._finish_recording(rec, state, ch)
            ended = time.monotonic()
            self.assertTrue(_wait(lambda: conn.proc is not None or not play.live, 10, 0.02))
            waited = time.monotonic() - ended
        self.assertTrue(play.live, play.reason)
        self.assertGreaterEqual(waited, 1.3, 'opened while the provider may still count the recording')

    def test_a_ride_that_ended_for_want_of_a_seat_does_not_mark_the_channel_failed(self):
        other = make_account('Other', max_connections=1)
        a = self._clip_channel('Feed a', clip='a.ts')
        b = self._clip_channel('Feed b', clip='b.ts', account=other)
        a.health_score, b.health_score = 90.0, 50.0
        group = make_group('Game feeds', members=[a, b])
        db.session.commit()
        a_id, b_id = a.id, b.id
        rec, state, proc, path = self._recording(a)
        resp = self._play(feed.feed_id_for_group(group.id))
        self._read(resp, 1)
        play = self._session()
        self.assertEqual(play.channel_id, a_id)
        # Another recording takes the connection the moment this one gives it up.
        connlim.release(a.account_id, 'recording', rec.id)
        self.assertTrue(connlim.try_acquire(a.account_id, 'recording', 987654))
        self.addCleanup(connlim.release, a.account_id, 'recording', 987654)
        self._finish_recording(rec, state, a)
        # The next channel is named before it is opened, and the one left is passed over until
        # the move is done (dev/docs/BUGS.md 2026-12-29 @ 12:14:16 PM).
        self.assertTrue(_wait(lambda: play.channel_id == b_id and not play._failing_over, 10), play.to_dict())
        self.assertTrue(play.live)
        self.assertNotIn(a_id, play.failed_ids, 'the channel was fine: only the seat was missing')


class FanRingRestartTests(unittest.TestCase):
    """_FanRing.restart_viewers(): what a connection does to its plays when its bytes start
    coming from somewhere else in the middle of their responses."""

    def _viewer(self):
        return feed.RelaySession(id='v', feed_id=1, label='x', client='', group_id=None,
                                 channel_id=1, channel_name='x', account_id=1,
                                 ring=feed.Ring(1 << 20, 0.0))

    def test_what_arrives_while_paused_reaches_no_play_until_the_restart(self):
        ring = feed._FanRing(1 << 20, 0.0)
        viewer = self._viewer()
        viewer.clock.new_source(ring)
        ring.join(viewer, 0.0)
        packet = bytes([0x47, 0x1f, 0xff, 0x10]) + bytes(184)
        ring.append(packet * 10, time.monotonic(), at=5.0)
        self.assertEqual(viewer.ring.size, 1880)
        ring.pause()
        ring.mark()
        ring.append(packet * 10, time.monotonic(), at=1.4)
        self.assertEqual(viewer.ring.size, 1880, 'a paused ring handed a play the new source')
        self.assertEqual(ring.restart_viewers(), [viewer])
        self.assertEqual(ring.viewers(), [viewer])
        self.assertEqual(viewer.ring.size, 3760, 'the restart gave the play what had arrived')
        ring.append(packet * 10, time.monotonic(), at=1.6)
        self.assertEqual(viewer.ring.size, 5640, 'still paused after the restart')
        # Its timestamps carry on from what it was sent, not from the new source's own.
        self.assertGreater(viewer.clock.end, 5.0)


class PauseAndRewindTests(_Relay):
    """dev/docs/DESIGN-own-player.md 16, on a real connection: a TV that pauses is sent the
    channel whole when it plays again, and a skip back is a stream a player can start on."""

    def _video(self, data):
        path = os.path.join(self.t._tmpdir, f'got-{time.monotonic_ns()}.ts')
        with open(path, 'wb') as fh:
            fh.write(data)
        out = subprocess.run(['ffprobe', '-v', 'error', '-of', 'json', '-select_streams', 'v',
                              '-show_entries', 'packet=pts_time,flags', path],
                             capture_output=True, text=True, timeout=60, check=True)
        return [(float(p['pts_time']), p['flags'].startswith('K')) for p in json.loads(out.stdout)['packets']]

    def _read_for(self, it, seconds):
        got, end = [], time.monotonic() + seconds
        while time.monotonic() < end:
            got.append(next(it))
        return b''.join(got)

    def test_a_pause_and_a_skip_back_on_a_channel_that_is_playing(self):
        root = os.path.join(self.t._tmpdir, 'kept')
        os.mkdir(root)
        cfg = {'integrations': {'output_feed': {'rewind': True, 'rewind_minutes': 1, 'rewind_dir': root}}}
        ch = self._clip_channel('Paused')
        ch.in_guide = True
        db.session.commit()
        resp = self._play(feed.feed_id_of(ch))
        it = iter(resp.response)
        first = next(it)
        s = self._session()
        feed.offer_rewind(s, cfg, True)
        self.assertIsNotNone(receiver(s).ring.stretch)
        got = first + self._read_for(it, 1.5)
        s.idle_timeout = 0.5
        self.assertEqual(feed.rewind_pause(s)[0], '')
        time.sleep(2.5)         # the TV takes nothing, for longer than an idle player is given
        self.assertTrue(s.live, s.reason)
        self.assertTrue(feed.rewind_play(s))
        got += self._read_for(it, 2.5)
        packets = sorted(pts for pts, _key in self._video(got))
        self.assertGreater(packets[-1] - packets[0], 3.0, 'it was sent what arrived while it was paused')
        self.assertLess(max(b - a for a, b in zip(packets, packets[1:])), 0.1,
                        'with no frame missing across the pause')
        self.assertEqual(len(packets), len(set(packets)), 'and none twice')
        self.assertEqual((s.ring.dropped, s.ring.dropped_unripe), (0, 0))

        # Two seconds back from the picture, which is as far into the response as its last frame.
        # (This stand-in has loaded nothing ahead, so its picture is at live, and two seconds
        # from live would count as live.)
        from app import rewind
        with mock.patch.object(rewind, 'LIVE_WITHIN_SECONDS', 0.5):
            done = feed.rewind_seek(s, None, position=packets[-1] - packets[0], by=-2.0)
        self.assertEqual(done.get('reopen'), True, done)
        self.assertGreaterEqual(done['behind'], 1.9)
        earlier = feed.stream(s, reader=s.ring.take_up())
        video = self._video(self._read_for(earlier, 1.0))
        # The same stream's clock for both: the new response's timestamps were moved on.
        went_back = packets[-1] - (video[0][0] - s._shifts.get(s.ring.source, 0.0))
        self.assertGreaterEqual(went_back, 1.9, 'back from the picture, never forward')
        self.assertLess(went_back, 3.3, 'to the keyframe before, and these come every second')
        packets = sorted(packets + [pts for pts, _key in video])

        done = feed.rewind_seek(s, 5.0)
        self.assertEqual(done.get('reopen'), True, done)
        self.assertGreaterEqual(done['behind'], 5.0)
        again = feed.stream(s, reader=s.ring.take_up())
        back = self._read_for(again, 1.0)
        video = self._video(back)
        self.assertTrue(video[0][1], 'the new response starts on a keyframe')
        self.assertGreater(video[0][0], packets[-1], 'its timestamps carry on from what the TV was sent')
        self.assertTrue(s.live)
        again.close()
        self.assertFalse(s.live)
        self.assertTrue(_wait(lambda: not os.listdir(root), 5), 'the folder is empty once the play has ended')


if __name__ == '__main__':
    unittest.main()
