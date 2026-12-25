"""ChannelBin TV from another house: the player API as a service of the public port
(app/public_listener.py, app/routes/player_api.py, dev/changelog/2307).

What these hold: the port answers the player API only while its own switch is on, and exactly
its blueprint's routes; nothing of it answers there except over https, as a reverse proxy
ChannelBin believes says; a TV outside is never told the reason written for the owner, whatever
its login says; a wrong token counts on the open routes there; nobody outside can push out the
code a TV at home is showing, and one address can push out only its own; a pairing there is
handed no page to scan; a play from there is marked as the public port's; and switching the
service off cuts what came in there. The API itself is tests/test_player_api.py.
"""
import ipaddress
from unittest import mock

from werkzeug.test import Client

import app.output_feed as feed
from app import db, player_api, proxy_trust, public_listener, readiness
from app.proxy_trust import Policy
from app.public_listener import PublicOnly, SERVICE_PLAYER_API, SERVICES
from app.routes import player_api as routes
from tests.support.output_feed import FeedCase

V1 = '/api/player/v1'
PROXY = '192.168.1.10'
SERVING = {'state': 'serving', 'host': '0.0.0.0', 'port': 38517, 'error': ''}


def outside_cfg(*, tv_public=True, feed_public=False, url='https://tv.example.com', **feed_over):
    block = {'enabled': True, 'public': feed_public}
    block.update(feed_over)
    return {'public': {'port': 38517, 'url': url, 'behind_proxy': True},
            'integrations': {'output_feed': block,
                             'player_api': {'enabled': True, 'public': tv_public}}}


class _OutsideCase(FeedCase):
    FEED = outside_cfg()

    def setUp(self):
        super().setUp()
        player_api.reset_for_tests()
        self.addCleanup(player_api.reset_for_tests)
        routes._plain_logged['at'] = None
        # The public port believes its reverse proxy, which is the only caller on the list.
        self.t.app.config[proxy_trust.CONFIG_KEY] = Policy(
            public=True, networks=(ipaddress.ip_network(PROXY),))
        self.public = Client(PublicOnly(self.t.app))
        self.token, self.device_id = self.pair('Mom')

    def pair(self, name, outside=True):
        made = player_api.start_pairing('203.0.113.7', '0.6.0', outside=outside)
        player_api.claim(made['code'], name, self.login.id)
        _status, found = player_api.poll_pairing(made['code'], made['poll'])
        return found['token'], found['device']['id']

    def ask(self, path, *, token='', method='GET', json=None, proto='https', visitor='203.0.113.7',
            peer=PROXY, client=None):
        """A request as the reverse proxy passes one on: the visitor's address and the scheme it
        reached the proxy over."""
        headers = {'X-Forwarded-For': visitor}
        if proto:
            headers['X-Forwarded-Proto'] = proto
        if token:
            headers['Authorization'] = f'Bearer {token}'
        return (client or self.public).open(V1 + path, method=method, json=json, headers=headers,
                                            environ_base={'REMOTE_ADDR': peer})

    def tv_play(self, play_id='play-1', public=True):
        s = self.session(feed.feed_id_of(self.alpha))
        s.device_id, s.device_name, s.play_id = self.device_id, 'Mom', play_id
        s.feed_login_id, s.feed_login = self.login.id, self.login.username
        s.public = public
        return s

    def whole_login(self):
        self.login.full_refusals = True
        db.session.commit()


class AllowlistTests(_OutsideCase):
    def test_the_allowlist_is_exactly_the_blueprints_routes(self):
        """A route added to the player API is not public until it is named in SERVICES."""
        endpoints = {rule.endpoint for rule in self.t.app.url_map.iter_rules()
                     if rule.endpoint.startswith('player_api.')}
        self.assertEqual(endpoints, set(SERVICES[SERVICE_PLAYER_API]))

    def test_it_answers_only_while_its_own_switch_is_on(self):
        self.assertEqual(self.ask('/hello').status_code, 200)
        self.t.sandbox_config(outside_cfg(tv_public=False, feed_public=True))
        resp = self.ask('/hello')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_data(), b'Not found\n')      # the allowlist's, not the route's
        self.assertEqual(self.ask('/catalog', token=self.token).status_code, 404)

    def test_switched_public_but_turned_off_it_is_the_routes_own_404(self):
        cfg = outside_cfg()
        cfg['integrations']['player_api']['enabled'] = False
        self.t.sandbox_config(cfg)
        resp = self.ask('/hello')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json(), {'error': 'Not found'})

    def test_the_web_ui_stays_off_the_port(self):
        for path in ('/', '/iptv-output', '/iptv-output?pair=ABCDEF', '/settings',
                     '/api/iptv-output/tvs', '/api/iptv-output/plays', '/static/js/util.js',
                     V1, V1 + '/', V1 + '/../../settings', '/api/player/v2/hello',
                     '/player_api.php'):
            resp = self.public.get(path, headers={'X-Forwarded-Proto': 'https'},
                                   environ_base={'REMOTE_ADDR': PROXY})
            self.assertEqual(resp.status_code, 404, path)
            self.assertEqual(resp.get_data(), b'Not found\n', path)
        claim = self.public.post('/api/iptv-output/tvs', json={'code': 'ABCDEF', 'name': 'x', 'login_id': 1},
                                 headers={'X-Forwarded-Proto': 'https'}, environ_base={'REMOTE_ADDR': PROXY})
        self.assertEqual(claim.status_code, 404)

    def test_a_method_a_route_does_not_take_is_a_404(self):
        self.assertEqual(self.ask('/hello', method='DELETE').status_code, 404)
        self.assertEqual(self.ask('/pair', method='GET').status_code, 404)
        self.assertEqual(self.ask('/catalog', token=self.token, method='DELETE').status_code, 404)

    def test_channelbins_own_logo_answers_for_a_tv_too(self):
        resp = self.public.get(feed.OWN_LOGO_PATH)
        self.assertEqual(resp.status_code, 200)
        self.t.sandbox_config(outside_cfg(tv_public=False))
        self.assertEqual(self.public.get(feed.OWN_LOGO_PATH).status_code, 404)

    def test_the_whole_api_works_from_outside(self):
        self.assertEqual(self.ask('/catalog', token=self.token).status_code, 200)
        self.assertEqual(self.ask('/app', token=self.token).status_code, 404)   # none uploaded
        self.assertEqual(self.ask('/app', token=self.token).get_json()['error'], routes._NO_APP)
        self.tv_play()
        self.assertEqual(self.ask('/plays/play-1', token=self.token).get_json()['state'], 'streaming')


class HttpsOnlyTests(_OutsideCase):
    def test_plain_http_is_refused_on_every_route_open_ones_included(self):
        for path, method in (('/hello', 'GET'), ('/pair', 'POST'), ('/pair/poll', 'POST'),
                             ('/catalog', 'GET'), ('/events', 'GET'), ('/app/download', 'GET')):
            resp = self.ask(path, token=self.token, method=method, json={} if method == 'POST' else None,
                            proto='http')
            self.assertEqual(resp.status_code, 403, path)
            self.assertEqual(resp.get_json(), {'error': routes.NEEDS_HTTPS}, path)
        self.assertEqual(player_api._pending, {})

    def test_a_request_with_no_word_from_a_proxy_is_plain_http(self):
        self.assertEqual(self.ask('/hello', proto='').status_code, 403)

    def test_a_proxy_that_is_not_believed_cannot_say_https(self):
        """With the public port's proxy switch off nothing says how a request arrived, so a TV
        is refused until the owner turns it on: the refusal's sentence and the log say so."""
        self.t.app.config[proxy_trust.CONFIG_KEY] = Policy()
        with self.assertLogs('app.routes.player_api', 'WARNING') as logs:
            resp = self.ask('/hello')
        self.assertEqual(resp.status_code, 403)
        self.assertIn('The public port is behind a reverse proxy', resp.get_json()['error'])
        self.assertIn('No reverse proxy was believed', logs.output[0])

    def test_the_refusal_is_logged_once_not_per_request(self):
        with self.assertLogs('app.routes.player_api', 'WARNING') as logs:
            for _ in range(5):
                self.ask('/hello', proto='http')
        self.assertEqual(len(logs.output), 1)

    def test_plain_http_counts_nothing_and_writes_nothing(self):
        for _ in range(feed.LOGIN_MAX_FAILURES + 2):
            self.ask('/catalog', token='guess', proto='http')
        self.assertEqual(feed.login_failures.locked_out(), [])

    def test_at_home_plain_http_still_works(self):
        resp = self.client.get(V1 + '/catalog', headers={'Authorization': f'Bearer {self.token}'})
        self.assertEqual(resp.status_code, 200)


class OwnersWordsTests(_OutsideCase):
    """`full_refusals` counts at home only, as for an IPTV player (routes/output_feed.py)."""

    def setUp(self):
        super().setUp()
        self.whole_login()

    def home(self, path, **kwargs):
        return self.client.open(V1 + path, headers={'Authorization': f'Bearer {self.token}'}, **kwargs)

    def test_a_refused_play_says_only_what_kind_of_refusal_it_is(self):
        fid = feed.feed_id_of(self.alpha)
        refused = feed.FeedRefused('Account "Acct" is blocked: see /accounts', 409)
        with mock.patch.object(feed, 'start_session', side_effect=refused):
            outside = self.ask(f'/stream/{fid}.ts?play=p1', token=self.token)
            home = self.home(f'/stream/{fid}.ts?play=p2')
        self.assertEqual(home.get_json()['error'], refused.message)
        self.assertEqual(outside.get_json()['error'], refused.short_message)
        self.assertNotIn('Acct', outside.get_json()['error'])

    def test_an_ended_plays_detail_stays_home(self):
        s = self.tv_play()
        feed.stop_session(s.id, feed.REASON_STOPPED, 'Stopped from /iptv-output by the owner')
        self.assertIn('detail', self.home('/plays/play-1').get_json())
        self.assertNotIn('detail', self.ask('/plays/play-1', token=self.token).get_json())
        stopped = self.ask('/plays/play-1/stopped', token=self.token, method='POST', json={})
        self.assertNotIn('detail', stopped.get_json())

    def test_move_options_leave_out_the_owners_accounts(self):
        self.tv_play()
        body = {'game': None, 'reasons': [], 'keeps': [], 'keep_default': 'play', 'keep_fixed': False, 'channel_id': 1,
                'channel': 'Alpha', 'account': 'Acct', 'copies': ['Other']}
        with mock.patch('app.play_moves.options', return_value=(dict(body), 200)):
            outside = self.ask('/plays/play-1/move-options', token=self.token).get_json()
            home = self.home('/plays/play-1/move-options').get_json()
        self.assertIn('account', home)
        self.assertNotIn('account', outside)
        self.assertNotIn('copies', outside)

    def test_a_move_is_asked_for_without_the_whole_reason(self):
        self.tv_play()
        with mock.patch('app.play_moves.move', return_value=({'error': 'x'}, 409)) as move:
            self.ask('/plays/play-1/move', token=self.token, method='POST', json={})
            self.assertIs(move.call_args.kwargs['whole'], False)
            self.home('/plays/play-1/move', method='POST', json={})
            self.assertIs(move.call_args.kwargs['whole'], True)

    def test_the_event_stream_is_opened_without_the_whole_reason(self):
        with mock.patch.object(player_api, 'events', return_value=iter(())) as events:
            self.ask('/events', token=self.token)
            self.assertIs(events.call_args.args[3], False)
            self.home('/events')
            self.assertIs(events.call_args.args[3], True)


class TokenTests(_OutsideCase):
    def test_a_wrong_token_on_hello_counts_from_outside(self):
        for _ in range(feed.LOGIN_MAX_FAILURES):
            self.assertFalse(self.ask('/hello', token='guess').get_json()['paired'])
        self.assertEqual([f.address for f in feed.login_failures.locked_out()], ['203.0.113.7'])
        # Locked out, a right token is no longer looked at, and pairing is still the way back.
        self.assertFalse(self.ask('/hello', token=self.token).get_json()['paired'])
        self.assertEqual(self.ask('/catalog', token=self.token).status_code, 429)
        self.assertEqual(self.ask('/pair', method='POST', json={}).status_code, 200)

    def test_hello_with_no_token_or_a_right_one_counts_nothing(self):
        for _ in range(feed.LOGIN_MAX_FAILURES + 2):
            self.ask('/hello')
            self.assertTrue(self.ask('/hello', token=self.token).get_json()['paired'])
        self.assertEqual(feed.login_failures.locked_out(), [])

    def test_at_home_a_wrong_token_on_hello_still_counts_nothing(self):
        for _ in range(feed.LOGIN_MAX_FAILURES + 2):
            self.client.get(V1 + '/hello', headers={'Authorization': 'Bearer the-token-of-a-removed-tv'})
        self.assertEqual(feed.login_failures.locked_out(), [])

    def test_each_visitor_is_counted_by_their_own_address(self):
        for _ in range(feed.LOGIN_MAX_FAILURES):
            self.ask('/catalog', token='guess', visitor='198.51.100.9')
        self.assertEqual(self.ask('/catalog', token=self.token, visitor='198.51.100.9').status_code, 429)
        self.assertEqual(self.ask('/catalog', token=self.token).status_code, 200)

    def test_hello_tells_a_stranger_no_version(self):
        said = self.ask('/hello').get_json()
        self.assertEqual(set(said), {'name', 'api', 'capabilities', 'paired'})


class PairingTests(_OutsideCase):
    def test_a_pairing_from_outside_is_handed_no_page_to_scan(self):
        made = self.ask('/pair', method='POST', json={'app_version': '0.6.0'}).get_json()
        self.assertEqual(made['pair_path'], '')
        self.assertIs(made['outside'], True)
        home = self.client.post(V1 + '/pair', json={}).get_json()
        self.assertEqual(home['pair_path'], f'/iptv-output?pair={home["code"]}')
        self.assertIs(home['outside'], False)

    def test_a_tv_outside_pairs_with_a_code_typed_on_the_page_at_home(self):
        made = self.ask('/pair', method='POST', json={}).get_json()
        poll = {'code': made['code'], 'poll': made['poll']}
        self.assertEqual(self.ask('/pair/poll', method='POST', json=poll).get_json(), {'status': 'waiting'})
        with self.assertLogs('app.player_api', 'INFO') as logs:
            claimed = self.client.post('/api/iptv-output/tvs',
                                       json={'code': made['code'], 'name': 'Mike', 'login_id': self.login.id})
        self.assertEqual(claimed.status_code, 200)
        self.assertIn('from 203.0.113.7, through the public port', logs.output[-1])
        got = self.ask('/pair/poll', method='POST', json=poll).get_json()
        self.assertEqual(got['status'], 'paired')
        self.assertEqual(self.ask('/catalog', token=got['token']).status_code, 200)

    def test_nobody_outside_can_push_out_a_code_a_tv_at_home_is_showing(self):
        with mock.patch.object(player_api, 'MAX_PENDING_PAIRS', 4):
            home = player_api.start_pairing('192.168.1.60')['code']
            for n in range(30):
                player_api.start_pairing(f'203.0.113.{n}', outside=True)
            self.assertIn(home, player_api._pending)
            self.assertEqual(sum(1 for p in player_api._pending.values() if p.outside), 4)
            # And the other way about.
            outside = [c for c, p in player_api._pending.items() if p.outside]
            for _ in range(10):
                player_api.start_pairing('192.168.1.61')
            self.assertTrue(set(outside) <= set(player_api._pending))
            self.assertEqual(sum(1 for p in player_api._pending.values() if not p.outside), 4)

    def test_one_address_outside_pushes_out_only_its_own_codes(self):
        moms = player_api.start_pairing('203.0.113.7', outside=True)['code']
        theirs = [player_api.start_pairing('198.51.100.9', outside=True)['code'] for _ in range(40)]
        self.assertIn(moms, player_api._pending)
        kept = [c for c in theirs if c in player_api._pending]
        self.assertEqual(kept, theirs[-player_api.PAIR_CODES_PER_OUTSIDE_ADDRESS:])

    def test_one_homes_ipv6_range_is_one_address(self):
        codes = [player_api.start_pairing(f'2001:db8:1:2::{n:x}', outside=True)['code'] for n in range(1, 9)]
        self.assertEqual([c for c in codes if c in player_api._pending],
                         codes[-player_api.PAIR_CODES_PER_OUTSIDE_ADDRESS:])

    def test_a_code_a_person_has_typed_is_never_pushed_out(self):
        made = player_api.start_pairing('203.0.113.7', outside=True)
        player_api.claim(made['code'], 'Mike', self.login.id)
        with mock.patch.object(player_api, 'MAX_PENDING_PAIRS', 2):
            for n in range(12):
                player_api.start_pairing(f'198.51.100.{n}', outside=True)
            for _ in range(6):
                player_api.start_pairing('203.0.113.7', outside=True)
        status, found = player_api.poll_pairing(made['code'], made['poll'])
        self.assertEqual(status, player_api.PAIR_DONE)
        self.assertTrue(found['token'])

    def test_codes_pushed_out_from_outside_are_logged_once_and_at_home_never(self):
        with mock.patch.object(player_api, 'MAX_PENDING_PAIRS', 2):
            with self.assertLogs('app.player_api', 'WARNING') as logs:
                for n in range(8):
                    player_api.start_pairing(f'198.51.100.{n}', outside=True)
            self.assertEqual(len(logs.output), 1)
            self.assertIn('asking for codes over', logs.output[0])
            with self.assertNoLogs('app.player_api', 'WARNING'):
                for n in range(8):
                    player_api.start_pairing(f'192.168.1.{n}')
        # One address replacing its own is not news either.
        player_api.reset_for_tests()
        with self.assertNoLogs('app.player_api', 'WARNING'):
            for _ in range(8):
                player_api.start_pairing('203.0.113.7', outside=True)

    def test_at_home_one_address_may_hold_many_codes(self):
        codes = [player_api.start_pairing('192.168.1.60')['code'] for _ in range(10)]
        self.assertTrue(set(codes) <= set(player_api._pending))


class PlayTests(_OutsideCase):
    def test_a_play_from_outside_is_started_as_the_public_ports(self):
        fid = feed.feed_id_of(self.alpha)
        with mock.patch.object(feed, 'start_session', side_effect=feed.FeedRefused('stub', 409)) as start:
            self.ask(f'/stream/{fid}.ts?play=p1', token=self.token)
            self.assertIs(start.call_args.kwargs['public'], True)
            self.assertEqual(start.call_args.args[1], '203.0.113.7')
            self.client.get(V1 + f'/stream/{fid}.ts?play=p2', headers={'Authorization': f'Bearer {self.token}'})
            self.assertIs(start.call_args.kwargs['public'], False)

    def test_switching_it_off_the_port_cuts_what_came_in_there_and_nothing_else(self):
        outside, home = self.tv_play('out'), self.tv_play('home', public=False)
        other = self.session(feed.feed_id_of(self.beta))      # an IPTV player's, on the public port
        other.public = True
        with mock.patch.object(player_api, 'close_streams') as close:
            resp = self.client.post('/api/settings/field',
                                    json={'path': 'integrations.player_api.public', 'value': False})
        self.assertEqual(resp.status_code, 200, resp.get_data())
        self.assertFalse(outside.live)
        self.assertEqual(outside.reason, feed.REASON_NOT_PUBLIC)
        self.assertTrue(home.live)
        self.assertTrue(other.live)
        close.assert_called_once_with()
        self.assertEqual(self.ask('/hello').status_code, 404)

    def test_the_raw_editor_cuts_them_too(self):
        """Both ways a setting is saved end what the switch ended."""
        import yaml
        from app.config import load_config
        outside, home = self.tv_play('out'), self.tv_play('home', public=False)
        cfg = load_config()
        raw = {'public': dict(cfg['public']),
               'integrations': {'output_feed': {'enabled': True},
                                'player_api': {'enabled': True, 'public': False}}}
        resp = self.client.post('/settings', data={'config_yaml': yaml.safe_dump(raw)})
        self.assertEqual(resp.status_code, 302, resp.get_data())
        self.assertIs(load_config()['integrations']['player_api']['public'], False)
        self.assertFalse(outside.live)
        self.assertTrue(home.live)

    def test_a_play_that_was_starting_as_the_switch_went_off_does_not_stay(self):
        fid = feed.feed_id_of(self.alpha)
        started = []

        def start(*args, **kwargs):
            started.append(self.tv_play('racing'))
            self.t.sandbox_config(outside_cfg(tv_public=False))
            return started[0]
        # The body is stood in for: a play left running would hold this test open for good,
        # where it should go red.
        with mock.patch.object(feed, 'start_session', side_effect=start), \
                mock.patch.object(feed, 'stream', return_value=iter(())):
            resp = self.ask(f'/stream/{fid}.ts?play=racing', token=self.token)
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(started[0].live)

    def test_the_switch_takes_only_a_real_yes_or_no(self):
        resp = self.client.post('/api/settings/field',
                                json={'path': 'integrations.player_api.public', 'value': 'yes'})
        self.assertEqual(resp.status_code, 400)


class PagesTests(_OutsideCase):
    def page(self):
        with mock.patch.object(public_listener, 'status', return_value=dict(SERVING)):
            return self.client.get('/iptv-output').get_data(as_text=True)

    def note(self, html):
        at = html.index('id="of-tv-outside"')
        return html[at:html.index('\n', at)]

    def test_the_tvs_card_hands_out_the_outside_address(self):
        html = self.page()
        self.assertIn('https://tv.example.com', self.note(html))
        self.assertIn('On your home network, and from outside it.', html)

    def test_an_outside_address_that_is_not_https_is_called_out(self):
        self.t.sandbox_config(outside_cfg(url='http://tv.example.com'))
        html = self.page()
        self.assertIn('is not https', self.note(html))
        self.assertNotIn('and from outside it', html)

    def test_every_state_of_the_port_has_its_own_words(self):
        said = set()
        words = {public_listener.REACH_OFF: 'turn on "ChannelBin TV answers on it"',
                 public_listener.REACH_NO_URL: 'is not set',
                 public_listener.REACH_FAILED: 'could not be opened',
                 public_listener.REACH_WAITING: 'once ChannelBin is restarted',
                 public_listener.REACH_NO_PORT: 'no public port is set'}
        for cfg, listener in (
                (outside_cfg(tv_public=False), SERVING),
                (outside_cfg(url=''), SERVING),
                (outside_cfg(), {**SERVING, 'state': 'failed', 'error': 'Address already in use'}),
                (outside_cfg(), {'state': 'off', 'host': '', 'port': 0, 'error': ''}),
                ({**outside_cfg(), 'public': {'port': 0}}, {'state': 'off', 'host': '', 'port': 0, 'error': ''})):
            self.t.sandbox_config(cfg)
            with mock.patch.object(public_listener, 'status', return_value=dict(listener)):
                html = self.client.get('/iptv-output').get_data(as_text=True)
                state = public_listener.reach(self._cfg(), SERVICE_PLAYER_API)['say']
            said.add(state)
            self.assertIn(words[state], self.note(html), state)
            self.assertNotIn('and from outside it', html)
        self.assertEqual(said | {public_listener.REACH_OPEN}, set(public_listener.REACH_STATES))
        self.assertEqual(set(words) | {public_listener.REACH_OPEN}, set(public_listener.REACH_STATES))

    def test_nothing_is_said_about_outside_while_tvs_are_off(self):
        cfg = outside_cfg()
        cfg['integrations']['player_api']['enabled'] = False
        self.t.sandbox_config(cfg)
        self.assertNotIn('id="of-tv-outside"', self.page())

    def test_settings_has_the_switch(self):
        html = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('integrations.player_api.public', html)
        self.assertIn('ChannelBin TV answers on it', html)

    def _cfg(self):
        from app.config import load_config
        return load_config()


class ReadinessTests(_OutsideCase):
    def check(self, cfg):
        self.t.sandbox_config(cfg)
        with mock.patch.object(public_listener, 'status', return_value=dict(SERVING)):
            return readiness._check_public_port(readiness.Context())

    def test_ready_names_channelbin_tv(self):
        found = self.check(outside_cfg(feed_public=True))
        self.assertEqual(found.status, readiness.READY)
        self.assertIn('the IPTV output and ChannelBin TV', found.found)

    def test_an_outside_address_that_is_not_https_needs_attention(self):
        found = self.check(outside_cfg(url='http://tv.example.com'))
        self.assertEqual(found.status, readiness.ATTENTION)
        self.assertIn('not https', found.found)

    def test_an_empty_proxy_list_needs_attention_while_channelbin_tv_is_public(self):
        self.t.app.config[proxy_trust.CONFIG_KEY] = Policy(public=True)
        found = self.check(outside_cfg())
        self.assertEqual(found.status, readiness.ATTENTION)
        self.assertIn('Reverse proxy addresses', found.found)
        self.assertEqual(self.check(outside_cfg(tv_public=False, feed_public=True)).status, readiness.READY)

    def test_without_channelbin_tv_an_http_address_is_not_its_business(self):
        found = self.check(outside_cfg(tv_public=False, feed_public=True, url='http://tv.example.com'))
        self.assertEqual(found.status, readiness.READY)

    def test_switched_public_but_turned_off_is_said(self):
        cfg = outside_cfg()
        cfg['integrations']['player_api']['enabled'] = False
        found = self.check(cfg)
        self.assertIn('ChannelBin TV is switched public but turned off', found.found)


class RealPortTests(_OutsideCase):
    """Over a real socket, with request lines no HTTP client would write: what a scanner sends."""

    def setUp(self):
        super().setUp()
        import socket
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]
        cfg = outside_cfg()
        cfg['public'].update(port=self.port, host='127.0.0.1')
        self.t.sandbox_config(cfg)
        # Loopback is the believed proxy here: the probes below are the proxy's own requests.
        self.t.app.config[proxy_trust.CONFIG_KEY] = Policy(public=True)
        self.addCleanup(public_listener.stop)
        self.assertEqual(public_listener.start(self.t.app, cfg)['state'], 'serving')

    def raw(self, request_line, *headers, body=b''):
        import socket
        lines = [request_line, 'Host: tv.example.com', 'Connection: close', *headers]
        if body:
            lines += ['Content-Type: application/json', f'Content-Length: {len(body)}']
        with socket.create_connection(('127.0.0.1', self.port), timeout=10) as s:
            s.sendall('\r\n'.join(lines).encode() + b'\r\n\r\n' + body)
            got = b''
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                got += chunk
        head, _, rest = got.partition(b'\r\n\r\n')
        return int(head.split()[1]) if head else 0, rest

    HTTPS = 'X-Forwarded-Proto: https'

    def test_the_api_answers_and_nothing_else_does(self):
        code, body = self.raw(f'GET {V1}/hello HTTP/1.1', self.HTTPS)
        self.assertEqual(code, 200)
        self.assertIn(b'"ChannelBin"', body)
        code, _ = self.raw(f'GET {V1}/catalog HTTP/1.1', self.HTTPS, f'Authorization: Bearer {self.token}')
        self.assertEqual(code, 200)

    def test_no_spelling_of_a_path_reaches_a_page(self):
        for line in (
                'GET /settings HTTP/1.1',
                'GET //settings HTTP/1.1',
                f'GET {V1}/../../../settings HTTP/1.1',
                f'GET {V1}/hello/../../../../settings HTTP/1.1',
                f'GET {V1}/%2e%2e/%2e%2e/%2e%2e/settings HTTP/1.1',
                f'GET {V1}/..%2f..%2f..%2fsettings HTTP/1.1',
                f'GET {V1}/hello%2f..%2f..%2f..%2f..%2fsettings HTTP/1.1',
                f'GET {V1}/hello;/../../../../settings HTTP/1.1',
                'GET /api/player/v1/../../iptv-output/tvs HTTP/1.1',
                'GET http://127.0.0.1/settings HTTP/1.1',
                'GET /static/../settings HTTP/1.1',
                'GET /api/iptv-output/plays HTTP/1.1',
                'GET /api/settings/reveal?path=integrations.mcp.api_key_hash HTTP/1.1',
                f'GET {V1}/logo/sports/..%2f..%2f..%2fconfig.yaml HTTP/1.1',
                'OPTIONS /settings HTTP/1.1',
                'TRACE / HTTP/1.1'):
            code, body = self.raw(line, self.HTTPS, f'Authorization: Bearer {self.token}')
            # The allowlist's own answer: none of them reached the app at all.
            self.assertEqual((code, body), (404, b'Not found\n'), line)

    def test_a_header_naming_another_path_changes_nothing(self):
        for header in ('X-Original-URL: /settings', 'X-Rewrite-URL: /settings',
                       'X-Forwarded-Prefix: /settings', 'X-HTTP-Method-Override: DELETE'):
            code, body = self.raw(f'GET {V1}/hello HTTP/1.1', self.HTTPS, header)
            self.assertEqual(code, 200, header)
            self.assertIn(b'"capabilities"', body, header)

    def test_the_page_that_takes_a_code_is_not_there(self):
        body = b'{"code": "ABCDEF", "name": "x", "login_id": 1}'
        code, _ = self.raw('POST /api/iptv-output/tvs HTTP/1.1', self.HTTPS, body=body)
        self.assertEqual(code, 404)

    def test_plain_http_on_the_wire_is_refused(self):
        code, body = self.raw(f'GET {V1}/hello HTTP/1.1')
        self.assertEqual(code, 403)
        self.assertIn(b'https', body)
        code, _ = self.raw(f'GET {V1}/catalog HTTP/1.1', f'Authorization: Bearer {self.token}')
        self.assertEqual(code, 403)


class LimitsTests(_OutsideCase):
    """What one caller can make ChannelBin hold: a stranger on the open routes, and a token."""

    def test_a_body_larger_than_any_real_one_is_refused_before_it_is_read(self):
        big = b'{"app_version": "' + b'x' * (player_api.MAX_BODY_BYTES + 1) + b'"}'
        resp = self.public.post(V1 + '/pair', data=big, content_type='application/json',
                                headers={'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '203.0.113.7'},
                                environ_base={'REMOTE_ADDR': PROXY})
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp.get_json(), {'error': 'That request is larger than the player API takes.'})
        self.assertEqual(player_api._pending, {})
        home = self.client.post(V1 + '/pair', data=big, content_type='application/json')
        self.assertEqual(home.status_code, 413)

    def test_one_tv_holds_only_so_many_event_streams_and_the_newest_wins(self):
        device = player_api.device_for(self._cfg(), self.token)
        streams = []
        for _ in range(player_api.MAX_EVENT_STREAMS_PER_DEVICE + 2):
            gen = player_api.events(self.t.app, device, self.token, False)
            next(gen)
            streams.append(gen)
        self.assertEqual(player_api.listening_count(), player_api.MAX_EVENT_STREAMS_PER_DEVICE)
        with mock.patch.object(player_api, 'EVENT_TICK_SECONDS', 0.01):
            for old in streams[:2]:
                self.assertEqual(list(old), [])          # told to close: it ends
        for gen in streams:
            gen.close()
        self.assertEqual(player_api.listening_count(), 0)

    def test_a_stream_that_is_not_reading_is_still_told_to_close(self):
        device = player_api.device_for(self._cfg(), self.token)
        stuck = player_api._subscribe(device.id)
        for _ in range(player_api.EVENT_QUEUE_MAX):
            stuck.put_nowait(player_api._NUDGE)
        for _ in range(player_api.MAX_EVENT_STREAMS_PER_DEVICE):
            player_api._subscribe(device.id)
        words = []
        while not stuck.empty():
            words.append(stuck.get_nowait())
        self.assertIn(player_api._CLOSE, words)
        player_api._unsubscribe(device.id, stuck)       # already off the list: nothing to do
        self.assertEqual(player_api.listening_count(), player_api.MAX_EVENT_STREAMS_PER_DEVICE)

    def test_another_tvs_streams_are_not_counted_against_this_one(self):
        other_token, _other_id = self.pair('Mike')
        mine = player_api.device_for(self._cfg(), self.token)
        theirs = player_api.device_for(self._cfg(), other_token)
        gens = [player_api.events(self.t.app, d, t, False)
                for d, t in ((mine, self.token), (theirs, other_token))
                for _ in range(player_api.MAX_EVENT_STREAMS_PER_DEVICE)]
        for gen in gens:
            next(gen)
        self.assertEqual(player_api.listening_count(), 2 * player_api.MAX_EVENT_STREAMS_PER_DEVICE)
        for gen in gens:
            gen.close()

    def _cfg(self):
        from app.config import load_config
        return load_config()
