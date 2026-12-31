"""The player API (app/player_api.py, app/routes/player_api.py, dev/changelog/2292): what a
ChannelBin TV app talks to. Pairing, the token gate, the channel list and guide, a play tied to
its TV, the event stream's look at a TV's plays, readings, and what removing a TV lets go of."""
import json
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

import app.output_feed as feed
from app import channel_avoids, connection_limits, db, play_moves, player_api, player_facts
from app.database import (EPG_SOURCE_KINDS, AccountBlock, ChannelGroupMemberAccountOff, EPGEntry, EpgSource,
                          OutputFeedLogin, PlayerDevice, Tag, TagPattern)
from tests.support.app import make_test_app
from tests.support.csrf import csrf_token
from tests.support.output_feed import PASS, USER, add_login, both_on
from tests.support.player_api import V1, PlayerCase
from tests.support.seed import make_channel, make_channel_test, make_group, make_recording, one_stream

class GateTests(PlayerCase):
    def test_everything_is_404_while_the_player_api_is_off(self):
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        for path in ('/hello', '/catalog', '/events', '/plays/x'):
            self.assertEqual(self.api(path).status_code, 404, path)
        self.assertEqual(self.send('/pair').status_code, 404)

    def test_everything_is_404_while_the_iptv_output_is_off(self):
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': False},
                                                'player_api': {'enabled': True}}})
        self.assertEqual(self.api('/hello').status_code, 404)
        self.assertEqual(self.api('/catalog').status_code, 404)

    def test_no_token_and_a_wrong_token_get_the_same_401(self):
        none = self.client.get(V1 + '/catalog')
        wrong = self.api('/catalog', token='not-a-token')
        self.assertEqual((none.status_code, wrong.status_code), (401, 401))
        self.assertEqual(none.get_json(), wrong.get_json())
        self.assertEqual(none.get_json(), {'error': 'Invalid or missing device token'})

    def test_a_right_token_is_let_in(self):
        self.assertEqual(self.api('/catalog').status_code, 200)

    def test_a_login_turned_off_refuses_its_tv(self):
        self.login.enabled = False
        db.session.commit()
        self.assertEqual(self.api('/catalog').status_code, 401)

    def test_wrong_tokens_lock_the_address_out_and_then_a_right_one_is_refused_too(self):
        for _ in range(feed.LOGIN_MAX_FAILURES):
            self.api('/catalog', token='guess')
        # A 429, never the 401 the app reads as "this TV was removed": a lockout is caused by
        # whoever shares the address, and must not un-pair a TV (dev/changelog/2307).
        locked = self.api('/catalog')
        self.assertEqual(locked.status_code, 429)
        self.assertIn('still paired', locked.get_json()['error'])
        self.assertEqual(self.api('/catalog', token='guess').status_code, 429)
        self.assertEqual(self.client.get(V1 + '/catalog').status_code, 429)
        # And an IPTV player at that address: one door, one count.
        self.assertEqual(self.get('/player_api.php').status_code, 401)

    def test_a_locked_out_address_can_still_pair_again(self):
        """A TV that was removed and kept asking with its old token locks its own address out;
        pairing again is its way back, and needs a person's yes on the page."""
        for _ in range(feed.LOGIN_MAX_FAILURES):
            self.api('/catalog', token='the-token-of-a-removed-tv')
        self.assertEqual(self.client.get(V1 + '/hello').status_code, 200)
        # A right token is not looked at while the lockout lasts, here either.
        self.assertFalse(self.api('/hello').get_json()['paired'])
        made = self.send('/pair', token='the-token-of-a-removed-tv')
        self.assertEqual(made.status_code, 200)
        self.assertEqual(self.client.post(V1 + '/pair/poll', json=made.get_json()).get_json(),
                         {'status': 'waiting'})

    def test_hello_is_open_and_tells_only_a_paired_tv_the_version(self):
        open_answer = self.client.get(V1 + '/hello').get_json()
        self.assertEqual(open_answer['api'], player_api.API_VERSION)
        self.assertFalse(open_answer['paired'])
        self.assertNotIn('version', open_answer)
        paired = self.api('/hello').get_json()
        self.assertTrue(paired['paired'])
        self.assertIn('version', paired)
        self.assertEqual(paired['device'], {'id': self.device_id, 'name': 'Living room'})

    def test_a_number_too_large_to_store_is_refused_once_the_token_is_right(self):
        """The app-wide JSON body check runs after the token gate (tests/
        test_malformed_input_routes.py sweeps every other route with no token)."""
        r = self.client.post(V1 + '/plays/x/readings', data='{"fps": 1e999}',
                             content_type='application/json', headers=self.auth())
        self.assertEqual(r.status_code, 400)
        self.assertIn('too large', r.get_json()['error'])

    def test_a_feed_id_past_64_bits_is_no_address(self):
        self.assertEqual(self.api(f'/stream/{10 ** 20}.ts?play=p').status_code, 404)
        self.assertEqual(self.api(f'/logo/{10 ** 20}').status_code, 404)

    def test_a_request_with_no_token_is_refused_for_that_whatever_its_body(self):
        r = self.client.post(V1 + '/plays/x/readings', data='[1, 2]', content_type='application/json')
        self.assertEqual(r.status_code, 401)


class CsrfAndSessionTests(unittest.TestCase):
    """The CSRF exemption is safe only while no route trusts what a browser sends by itself."""

    def setUp(self):
        self.t = make_test_app()   # the CSRF check on, as in production
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(player_api.reset_for_tests)
        player_api.reset_for_tests()
        self.t.sandbox_config(both_on())
        self.login = add_login(USER, PASS)

    def test_the_exemptions_are_the_mcp_and_player_api_blueprints_alone(self):
        from app import csrf
        self.assertEqual({getattr(bp, 'name', bp) for bp in csrf._exempt_blueprints}, {'mcp', 'player_api'})
        self.assertEqual(csrf._exempt_views, set())

    def test_a_post_with_no_csrf_token_reaches_the_route(self):
        self.assertEqual(self.client.post(V1 + '/pair', json={}).status_code, 200)

    def test_a_logged_in_browser_session_is_not_a_token(self):
        from werkzeug.security import generate_password_hash
        self.t.sandbox_config({'auth': {'enabled': True, 'password_hash': generate_password_hash('pw-1234567')},
                               **both_on()})
        tok = csrf_token(self.client)
        self.client.post('/login', data={'password': 'pw-1234567', 'csrf_token': tok})
        self.assertEqual(self.client.get('/api/alerts').status_code, 200)   # logged in
        r = self.client.get(V1 + '/catalog')
        self.assertEqual(r.status_code, 401)
        self.assertNotIn('Location', r.headers)

    def test_a_token_works_with_the_password_gate_on_and_no_session(self):
        from werkzeug.security import generate_password_hash
        made = player_api.start_pairing('192.168.1.60')
        player_api.claim(made['code'], 'Den', self.login.id)
        token = player_api.poll_pairing(made['code'], made['poll'])[1]['token']
        self.t.sandbox_config({'auth': {'enabled': True, 'password_hash': generate_password_hash('pw-1234567')},
                               **both_on()})
        r = self.client.get(V1 + '/catalog', headers={'Authorization': f'Bearer {token}'})
        self.assertEqual(r.status_code, 200)

    def test_off_the_public_port_until_its_own_switch_is_on(self):
        """The player API is a service of the public port, off by default
        (tests/test_player_api_public.py holds what it does there)."""
        from werkzeug.test import Client
        from app import public_listener
        self.t.sandbox_config({**both_on(), 'public': {'port': 38517}})
        self.assertFalse(public_listener.service_public(self._load(), public_listener.SERVICE_PLAYER_API))
        resp = Client(public_listener.PublicOnly(self.t.app)).get(V1 + '/hello', base_url='https://tv.example.com')
        self.assertEqual((resp.status_code, resp.get_data()), (404, b'Not found\n'))

    @staticmethod
    def _load():
        from app.config import load_config
        return load_config()


class PairingTests(PlayerCase):
    def start(self):
        r = self.client.post(V1 + '/pair', json={'app_version': '0.2.0'})
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def poll(self, made, secret=None):
        return self.client.post(V1 + '/pair/poll', json={'code': made['code'], 'poll': secret or made['poll']})

    def claim(self, code, name='Den', login_id=None):
        return self.client.post('/api/iptv-output/tvs', json={
            'code': code, 'name': name, 'login_id': login_id or self.login.id})

    def test_a_tv_waits_until_a_person_types_its_code_then_gets_its_token_once(self):
        made = self.start()
        self.assertEqual(len(made['code']), player_api.PAIR_CODE_LENGTH)
        self.assertEqual(made['pair_path'], f'/iptv-output?pair={made["code"]}')
        self.assertEqual(self.poll(made).get_json(), {'status': 'waiting'})
        claimed = self.claim(made['code'])
        self.assertEqual(claimed.status_code, 200)
        self.assertEqual(claimed.get_json()['name'], 'Den')
        got = self.poll(made).get_json()
        self.assertEqual(got['status'], 'paired')
        self.assertEqual(self.api('/hello', token=got['token']).get_json()['device']['name'], 'Den')
        # Handed over once: the code is gone, and the token is nowhere in memory.
        self.assertEqual(self.poll(made).status_code, 404)

    def test_the_token_is_stored_only_as_its_hash(self):
        row = db.session.get(PlayerDevice, self.device_id)
        self.assertEqual(row.token_hash, player_api.token_hash(self.token))
        self.assertNotIn(self.token, json.dumps([str(v) for v in vars(row).values()]))
        self.assertEqual(row.app_version, '0.1.0')

    def test_a_code_is_typed_in_any_case_with_spaces(self):
        made = self.start()
        typed = f' {made["code"][:3].lower()}-{made["code"][3:].lower()} '
        self.assertEqual(self.claim(typed).status_code, 200)

    def test_knowing_a_code_is_not_enough_to_take_its_token(self):
        made = self.start()
        self.claim(made['code'])
        self.assertEqual(self.poll(made, secret='someone-else').status_code, 404)
        self.assertEqual(self.poll(made).get_json()['status'], 'paired')

    def test_a_code_runs_out(self):
        made = self.start()
        with mock.patch.object(player_api.time, 'monotonic',
                               return_value=time.monotonic() + player_api.PAIR_CODE_SECONDS + 1):
            self.assertEqual(self.claim(made['code']).status_code, 404)
            self.assertEqual(self.poll(made).status_code, 404)
        self.assertEqual(PlayerDevice.query.count(), 1)   # the rig's own TV only

    def test_a_code_works_once(self):
        made = self.start()
        self.assertEqual(self.claim(made['code']).status_code, 200)
        again = self.claim(made['code'], name='Other')
        self.assertEqual(again.status_code, 404)
        self.assertEqual(PlayerDevice.query.filter_by(name='Other').count(), 0)

    def test_an_unknown_code_a_blank_name_and_a_missing_login_are_refused_with_nothing_written(self):
        made = self.start()
        self.assertEqual(self.claim('ZZZZZZ').status_code, 404)
        self.assertEqual(self.claim(made['code'], name='  ').status_code, 400)
        self.assertEqual(self.claim(made['code'], login_id=99999).status_code, 404)
        self.assertEqual(PlayerDevice.query.count(), 1)
        self.assertEqual(self.poll(made).get_json(), {'status': 'waiting'})

    def test_the_page_refuses_to_pair_while_the_switch_is_off(self):
        made = player_api.start_pairing('192.168.1.60')
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        self.assertEqual(self.claim(made['code']).status_code, 409)

    def test_codes_waiting_are_bounded(self):
        with mock.patch.object(player_api, 'MAX_PENDING_PAIRS', 3):
            codes = [player_api.start_pairing('a')['code'] for _ in range(5)]
        self.assertEqual(len(player_api._pending), 3)
        self.assertIn(codes[-1], player_api._pending)
        self.assertNotIn(codes[0], player_api._pending)

    def test_several_tvs_share_a_login(self):
        token, device_id = self.pair('Bedroom')
        self.assertNotEqual(device_id, self.device_id)
        self.assertEqual(self.api('/catalog', token=token).status_code, 200)
        self.assertEqual(PlayerDevice.query.filter_by(login_id=self.login.id).count(), 2)


class CatalogTests(PlayerCase):
    def test_the_channels_are_the_logins_own_as_an_iptv_player_gets_them(self):
        got = self.api('/catalog').get_json()
        mine = [(c['feed_id'], c['number'], c['name']) for cat in got['categories'] for c in cat['channels']]
        theirs = sorted((s['stream_id'], s['num'], s['name']) for s in self.streams())
        self.assertEqual(sorted(mine), theirs)
        self.assertTrue(got['changed'])
        kinds = {c['name']: c['kind'] for cat in got['categories'] for c in cat['channels']}
        self.assertEqual((kinds['Alpha'], kinds['Game feeds']), ('channel', 'merged'))

    def test_a_tv_holding_the_version_is_not_sent_the_list_again(self):
        first = self.api('/catalog').get_json()
        again = self.api(f'/catalog?have={first["version"]}').get_json()
        self.assertFalse(again['changed'])
        self.assertNotIn('categories', again)
        self.assertIn('on', again)

    def test_the_version_moves_when_the_list_does(self):
        first = self.api('/catalog').get_json()['version']
        self.switch(feed.KIND_CHANNEL, self.beta.provider_channel_id, False)
        feed.forget_answers()
        self.assertNotEqual(self.api('/catalog').get_json()['version'], first)

    def test_a_narrowed_login_gets_only_its_channels(self):
        kim = add_login('kim', 'pw', name='Kim', lineup=json.dumps([feed.feed_id_of(self.alpha)]))
        token, _ = self.pair('Kim TV', login=kim)
        got = self.api('/catalog', token=token).get_json()
        self.assertEqual([c['name'] for cat in got['categories'] for c in cat['channels']], ['Alpha'])

    def test_no_logo_address_carries_the_logins_password(self):
        self.alpha.logo_url = 'http://logos.example/alpha.png'
        db.session.commit()
        feed.forget_answers()
        text = self.api('/catalog').get_data(as_text=True)
        self.assertNotIn(PASS, text)
        logos = [c['logo'] for cat in json.loads(text)['categories'] for c in cat['channels'] if c['logo']]
        self.assertTrue(logos)
        self.assertTrue(all(logo.startswith(V1 + '/logo/') or logo.startswith('/static/') for logo in logos))

    def _listing(self, channel, title, start, hours=1):
        db.session.add(EPGEntry(provider_channel_id=channel.provider_channel_id, title=title,
                                start_time=start, stop_time=start + timedelta(hours=hours)))

    def test_now_and_next(self):
        now = datetime.utcnow().replace(microsecond=0)
        self._listing(self.alpha, 'Earlier', now - timedelta(hours=3))
        self._listing(self.alpha, 'On now', now - timedelta(minutes=20))
        self._listing(self.alpha, 'On next', now + timedelta(minutes=40))
        self._listing(self.alpha, 'Later', now + timedelta(hours=2))
        db.session.commit()
        feed.forget_answers()
        on = self.api('/catalog').get_json()['on'][str(feed.feed_id_of(self.alpha))]
        self.assertEqual((on['now']['title'], on['next']['title']), ('On now', 'On next'))
        self.assertTrue(on['now']['start'].endswith('Z'))

    def test_the_guide_for_named_channels_and_hours(self):
        now = datetime.utcnow().replace(microsecond=0)
        self._listing(self.alpha, 'In the window', now + timedelta(hours=1))
        self._listing(self.alpha, 'After it', now + timedelta(hours=9))
        self._listing(self.loose, 'Not a channel of the output', now + timedelta(hours=1))
        db.session.commit()
        fid, loose = feed.feed_id_of(self.alpha), feed.feed_id_of(self.loose)
        got = self.api(f'/guide?feeds={fid},{loose}&from={player_api.utc_text(now)}'
                       f'&to={player_api.utc_text(now + timedelta(hours=4))}').get_json()
        self.assertEqual([p['title'] for p in got['programs'][str(fid)]], ['In the window'])
        self.assertNotIn(str(loose), got['programs'])

    def test_the_guide_refuses_what_it_cannot_read(self):
        for query in ('', '?feeds=abc&from=x&to=y', '?feeds=1&from=2026-01-01T00:00:00Z&to=2026-01-01T00:00:00Z',
                      # A time whose offset carries it past year 1 or 9999 answered 500.
                      '?feeds=1&from=0001-01-01T00:00:00%2B05:00&to=2026-01-01T00:00:00Z',
                      '?feeds=1&from=2026-01-01T00:00:00Z&to=9999-12-31T23:59:59-05:00'):
            self.assertEqual(self.api('/guide' + query).status_code, 400, query)

    def _count_catalogs(self):
        """Counts the channel lists built from here on, each held up a moment so that asks sent
        together really overlap. The channels are given their places first, as any write does: a
        list holding one with none is never kept."""
        from app.output_arrangement import reconcile
        reconcile()
        db.session.commit()
        feed.forget_answers()
        built, real = [], feed.catalog

        def counted(*args, **kwargs):
            built.append(1)
            time.sleep(0.2)
            return real(*args, **kwargs)
        patcher = mock.patch.object(feed, 'catalog', counted)
        patcher.start()
        self.addCleanup(patcher.stop)
        return built

    def test_the_pieces_a_tv_asks_for_at_once_share_one_channel_list(self):
        """A TV asks for its guide in many small pieces together. Each building the whole channel
        list took every database connection on prod (dev/changelog/2478)."""
        now = datetime.utcnow().replace(microsecond=0)
        self._listing(self.alpha, 'In the window', now + timedelta(hours=1))
        db.session.commit()
        fid = feed.feed_id_of(self.alpha)
        path = (f'{V1}/guide?feeds={fid}&from={player_api.utc_text(now)}'
                f'&to={player_api.utc_text(now + timedelta(hours=4))}')
        built, got = self._count_catalogs(), []

        def ask():
            got.append(self.t.app.test_client().get(path, headers=self.auth()).get_json())
        threads = [threading.Thread(target=ask) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual([[p['title'] for p in one['programs'][str(fid)]] for one in got],
                         [['In the window']] * 6)
        self.assertEqual(len(built), 1)

    def test_a_guide_import_brings_a_new_channel_list(self):
        """The TV asks again the moment it hears of an import, and then not for a quarter of an hour."""
        now = datetime.utcnow().replace(microsecond=0)
        path = (f'/guide?feeds={feed.feed_id_of(self.alpha)}&from={player_api.utc_text(now)}'
                f'&to={player_api.utc_text(now + timedelta(hours=4))}')
        built = self._count_catalogs()
        for version in ('one', 'one', 'two'):
            with mock.patch.object(player_api, 'guide_version', lambda version=version: version):
                self.assertEqual(self.api(path).get_json()['version'], version)
        self.assertEqual(len(built), 2)

    def test_xmltv_and_the_guide_are_written_from_one_answer(self):
        now = datetime.utcnow().replace(microsecond=0)
        self._listing(self.alpha, 'Shared <program>', now + timedelta(hours=1))
        db.session.commit()
        feed.forget_answers()
        self.assertIn('Shared &lt;program&gt;', self.get('/xmltv.php').get_data(as_text=True))
        fid = feed.feed_id_of(self.alpha)
        got = self.api(f'/guide?feeds={fid}&from={player_api.utc_text(now)}'
                       f'&to={player_api.utc_text(now + timedelta(hours=4))}').get_json()
        self.assertEqual(got['programs'][str(fid)][0]['title'], 'Shared <program>')


class FactsTests(PlayerCase):
    """GET /facts: what the TV guide's marks are drawn from (app/player_facts.py)."""

    def facts(self, channel=None):
        feed.forget_answers()
        got = self.api('/facts').get_json()
        return got['channels'][str(feed.feed_id_of(channel or self.alpha))]

    def test_a_channels_health_check_and_picture(self):
        now = datetime.utcnow().replace(microsecond=0)
        self.alpha.health_score = 92.4
        make_channel_test(self.alpha, status='COMPLETED', test_ended_at=now - timedelta(hours=2),
                          resolution='1920x1080', fps=59.94, bitrate_kbps=5600.4, audio_codec='ac3',
                          audio_channels=6)
        make_channel_test(self.alpha, status='FAILED', test_ended_at=now, error_detail='Refused by the provider')
        db.session.commit()
        got = self.facts()
        self.assertEqual((got['health'], got['band'], got['band_name']), (92, 'great', 'Great'))
        self.assertEqual(got['check'], {'result': 'fail', 'name': 'Fail', 'at': player_api.utc_text(now),
                                        'why': 'Refused by the provider'})
        # What the picture is comes from the last check that passed, not the one that failed.
        self.assertEqual((got['format'], got['bitrate_kbps'], got['audio']), ('1080p60', 5600, 'AC3 5.1'))
        self.assertEqual((got['copies'], got['accounts']), (1, ['Acct']))

    def test_a_channel_never_checked_says_so_and_is_not_poor(self):
        got = self.facts()
        self.assertEqual((got['health'], got['band'], got['band_name'], got['check']),
                         (None, 'untested', 'Never tested', None))

    def test_a_merged_channel_is_told_as_the_member_a_play_would_start_from(self):
        self.member.health_score = 60
        db.session.commit()
        feed.forget_answers()
        got = self.api('/facts').get_json()['channels'][str(feed.feed_id_for_group(self.group.id))]
        self.assertEqual((got['health'], got['band'], got['copies'], got['accounts']), (60, 'fair', 1, ['Other']))

    def test_a_connection_in_use_is_told_at_once_and_so_is_its_end(self):
        self.assertTrue(self.facts()['free'])
        fid = str(feed.feed_id_of(self.alpha))
        self.assertTrue(connection_limits.try_acquire(self.account.id, 'viewer', 'someone'))
        self.addCleanup(connection_limits.release, self.account.id, 'viewer', 'someone')
        # From the kept answer, which `free` is never part of.
        self.assertFalse(self.api('/facts').get_json()['channels'][fid]['free'])
        connection_limits.release(self.account.id, 'viewer', 'someone')
        self.assertTrue(self.api('/facts').get_json()['channels'][fid]['free'])

    def test_a_channel_already_being_watched_or_recorded_is_free(self):
        """Its account's one connection is taken, by the very play or recording a tune-in would
        join: seen on a TV as "Not free" beside a channel that then played at once."""
        self.assertTrue(connection_limits.try_acquire(self.account.id, 'viewer', 'someone'))
        self.addCleanup(connection_limits.release, self.account.id, 'viewer', 'someone')
        self.assertFalse(self.facts()['free'])
        with mock.patch.object(feed, 'receiving', side_effect=lambda ids: frozenset(ids) & {self.alpha.id}) as asked:
            self.assertTrue(self.facts()['free'])
            self.assertIn(self.member.id, asked.call_args[0][0], 'a merged channel is asked about too')
        with mock.patch.object(feed, 'receiving', side_effect=lambda ids: frozenset(ids) & {self.member.id}):
            self.assertFalse(self.facts()['free'], 'another channel being watched frees nothing')

    def test_what_is_recorded_is_told_at_the_programs_own_times(self):
        start = datetime.utcnow().replace(microsecond=0) + timedelta(hours=2)
        stop = start + timedelta(hours=1)
        make_recording('SCHEDULED', channel_id=self.alpha.id, start_time=start - timedelta(minutes=5),
                       stop_time=stop + timedelta(minutes=30), program_start_time=start, program_stop_time=stop)
        make_recording('ABORTED', channel_id=self.alpha.id, start_time=start, stop_time=stop)
        db.session.commit()
        self.assertEqual(self.facts()['recordings'], [
            {'start': player_api.utc_text(start), 'stop': player_api.utc_text(stop), 'state': 'scheduled'}])

    def test_every_recording_status_has_a_state_or_is_left_out_on_purpose(self):
        from app import database
        statuses = [v for k, v in vars(database).items() if k.startswith('REC_STATUS_') and isinstance(v, str)]
        self.assertGreater(len(statuses), 8)
        self.assertEqual([s for s in statuses if player_facts._recording_state(s) is None], ['ABORTED'])

    def test_a_login_not_told_whole_reasons_is_not_told_what_is_the_owners(self):
        make_channel_test(self.alpha, status='FAILED', test_ended_at=datetime.utcnow(), error_detail='Secret host')
        make_recording('SCHEDULED', channel_id=self.alpha.id,
                       start_time=datetime.utcnow() + timedelta(hours=2), stop_time=datetime.utcnow() + timedelta(hours=3))
        self.login.full_refusals = False
        db.session.commit()
        got = self.facts()
        self.assertFalse(self.api('/facts').get_json()['whole'])
        self.assertNotIn('accounts', got)
        self.assertNotIn('recordings', got)
        self.assertEqual(sorted(got['check']), ['at', 'name', 'result'])

    def test_a_login_with_its_own_accounts_hears_of_those_alone(self):
        self.login.accounts = json.dumps([self.other.id])
        db.session.commit()
        feed.forget_answers()
        channels = self.api('/facts').get_json()['channels']
        self.assertEqual(list(channels), [str(feed.feed_id_for_group(self.group.id))])

    def group_facts(self):
        feed.forget_answers()
        return self.api('/facts').get_json()['channels'].get(str(feed.feed_id_for_group(self.group.id)))

    def test_a_merged_channel_can_play_through_a_copy_its_member_has_on_another_account(self):
        one_stream(self.member, make_channel(self.account, name='Member copy'))
        db.session.commit()
        connection_limits.try_acquire(self.other.id, 'viewer', 'someone')
        self.addCleanup(connection_limits.release, self.other.id, 'viewer', 'someone')
        got = self.group_facts()
        self.assertEqual((got['free'], got['accounts'], got['copies']), (True, ['Acct', 'Other'], 1))
        # Never through an account the owner turned off for that channel in the group.
        membership = self.group.memberships[0]
        db.session.add(ChannelGroupMemberAccountOff(member_id=membership.id, account_id=self.account.id))
        db.session.commit()
        db.session.expire_all()
        got = self.group_facts()
        self.assertEqual((got['free'], got['accounts']), (False, ['Other']))

    def test_a_merged_channel_on_a_blocked_account_is_still_told(self):
        one_stream(self.member, make_channel(self.account, name='Member copy'))
        now = datetime.utcnow()
        db.session.add(AccountBlock(account_id=self.other.id, start_time=now - timedelta(hours=1),
                                    stop_time=now + timedelta(hours=1)))
        db.session.commit()
        self.assertTrue(self.group_facts()['free'])

    def test_a_login_with_its_own_accounts_is_told_of_its_own_copy(self):
        copy = make_channel(self.other, name='Alpha copy')
        one_stream(self.alpha, copy)
        self.alpha.health_score, copy.health_score = 95, 10
        make_channel_test(self.alpha, status='FAILED', test_ended_at=datetime.utcnow(),
                          error_detail='Acct login refused')
        self.login.accounts = json.dumps([self.other.id])
        db.session.commit()
        got = self.facts()
        self.assertEqual((got['health'], got['check'], got['accounts']), (10, None, ['Other']))

    def test_a_channel_no_account_lists_is_not_free(self):
        self.alpha.stream_carried = False
        db.session.commit()
        got = self.facts()
        self.assertEqual((got['free'], got['copies']), (False, 0))

    def test_the_channel_count_does_not_change_the_queries(self):
        from tests.support.iocount import IOCounter, all_engines
        self.api('/facts')
        feed.forget_answers()
        with IOCounter(all_engines()) as few:
            self.api('/facts')
        for n in range(12):
            make_channel(self.account, name=f'More {n}', in_guide=True)
            make_group(f'Group {n}', members=[make_channel(self.other, name=f'In group {n}')])
        db.session.commit()
        feed.forget_answers()
        with IOCounter(all_engines()) as many:
            got = self.api('/facts').get_json()
        self.assertGreater(len(got['channels']), 24)
        self.assertEqual(few.queries, many.queries)

    def test_the_guide_carries_the_sources_marks_and_the_owners_tags(self):
        now = datetime.utcnow().replace(microsecond=0)
        db.session.add(EPGEntry(provider_channel_id=self.alpha.provider_channel_id, title='Football',
                                start_time=now + timedelta(hours=1), stop_time=now + timedelta(hours=2),
                                is_live=True, rating='TV-PG'))
        tag = Tag(name='Sport', color='#ff0000')
        tag.patterns.append(TagPattern(pattern='football'))
        db.session.add(tag)
        db.session.commit()
        fid = feed.feed_id_of(self.alpha)
        got = self.api(f'/guide?feeds={fid}&from={player_api.utc_text(now)}'
                       f'&to={player_api.utc_text(now + timedelta(hours=4))}').get_json()['programs'][str(fid)][0]
        self.assertEqual((got['live'], got['new'], got['rating']), (True, False, 'TV-PG'))
        self.assertEqual(got['tags'], [{'name': 'Sport', 'color': '#ff0000'}])
        # A tag's name is the owner's own word.
        self.login.full_refusals = False
        db.session.commit()
        got = self.api(f'/guide?feeds={fid}&from={player_api.utc_text(now)}'
                       f'&to={player_api.utc_text(now + timedelta(hours=4))}').get_json()['programs'][str(fid)][0]
        self.assertEqual(got['tags'], [])


class HalfSurrogateTests(PlayerCase):
    def test_text_nothing_can_encode_is_refused_not_a_500(self):
        """dev/docs/BUGS.md 2026-12-24: `"\\ud800"` is JSON that json.loads reads and sha256 and
        SQLite cannot take. The open pairing poll answered 500 to anyone."""
        made = self.client.post(V1 + '/pair', json={}).get_json()
        resp = self.client.post(V1 + '/pair/poll', data='{"code": "%s", "poll": "\\ud800"}' % made['code'],
                                content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(V1 + '/pair', data='{"\\udfff": 1}', content_type='application/json')
        self.assertEqual(resp.status_code, 400)


class StreamTests(PlayerCase):
    def start(self, play='abc-123', mode=None, **kwargs):
        if mode:
            self.t.sandbox_config(both_on(mode=mode))
        fid = feed.feed_id_of(self.alpha)
        with mock.patch.object(feed, 'start_session',
                               side_effect=feed.FeedRefused('The whole reason, naming a setting.', 409)) as start, \
                mock.patch.object(feed, 'redirect_play') as redirect:
            resp = self.api(f'/stream/{fid}.ts?play={play}', **kwargs)
        return resp, start, redirect

    def test_a_login_changed_mid_start_is_not_told_as_a_removed_tv(self):
        """dev/docs/BUGS.md 2026-12-24: start_session() raises its 401 when the login's password
        changes while a play starts. The TV is still paired, and an app drops its token on a 401."""
        fid = feed.feed_id_of(self.alpha)
        refusal = feed.FeedRefused(feed.AUTH_FAILED_MESSAGE, 401)
        with mock.patch.object(feed, 'start_session', side_effect=refusal):
            resp = self.api(f'/stream/{fid}.ts?play=p-1')
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.api('/catalog').status_code, 200)

        def removed(*_a, **_k):
            player_api.remove(self.device_id)
            raise refusal

        with mock.patch.object(feed, 'start_session', side_effect=removed):
            self.assertEqual(self.api(f'/stream/{fid}.ts?play=p-2').status_code, 401)

    def test_a_play_starts_through_start_session_tied_to_the_tv_and_its_play_id(self):
        resp, start, _ = self.start()
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(start.call_args.kwargs['device'], feed.PlayDevice(self.device_id, 'Living room', 'abc-123'))
        self.assertEqual(start.call_args.kwargs['login'].feed_login_id, self.login.id)

    def test_a_tv_tune_in_is_relayed_whatever_the_mode_and_the_login(self):
        """The rig's login may be sent straight to the provider (provider_direct), so only the
        TV makes this tune-in one that is relayed in every mode, from its first moment."""
        login = feed.feed_login_for(feed.feed_config(self._cfg()), USER, PASS)
        self.assertTrue(login.provider_direct)
        seen = []

        def build(*args, **kwargs):
            seen.append(feed._tuning_always_relayed())
            return self.session(feed.feed_id_of(self.alpha))

        with mock.patch.object(feed, '_start_session', side_effect=build):
            feed.start_session(1, 'c', self._cfg(), login=login)
            feed.start_session(1, 'c', self._cfg(), login=login, device=feed.PlayDevice(7, 'Den', 'p-1'))
        self.assertEqual(seen, [False, True])
        self.assertFalse(feed._tuning_always_relayed())

    def test_two_tune_ins_naming_one_play_id_cannot_both_keep_it(self):
        login = feed.feed_login_for(feed.feed_config(self._cfg()), USER, PASS)
        first = self.tv_play('same')
        built = self.session(feed.feed_id_of(self.beta))
        with mock.patch.object(feed, '_start_session', return_value=built):
            with self.assertRaises(feed.FeedRefused) as refused:
                feed.start_session(built.feed_id, 'c', self._cfg(), login=login,
                                   device=feed.PlayDevice(self.device_id, 'Living room', 'same'))
        self.assertEqual(refused.exception.status, 409)
        self.assertFalse(built.live)
        self.assertTrue(first.live)
        self.assertEqual(feed.device_plays(self.device_id, 'same'), [first])

    def test_a_tv_removed_while_its_play_was_starting_does_not_keep_the_play(self):
        """The play is listed before it carries its TV, so remove() cannot end it then."""
        built = self.session(feed.feed_id_of(self.alpha))

        def start(*args, **kwargs):
            player_api.remove(self.device_id)
            return built

        # A body that ends, so a play wrongly kept is a failed assertion and not a hung test.
        with mock.patch.object(feed, 'start_session', side_effect=start), \
                mock.patch.object(feed, 'stream', return_value=iter([b''])):
            resp = self.api(f'/stream/{built.feed_id}.ts?play=p-1')
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(built.live)

    def test_a_play_of_a_tv_is_relayed_in_every_mode_once_it_runs(self):
        s = self.tv_play()
        s.provider_direct = True
        self.assertTrue(s.always_relayed)
        self.assertTrue(feed.seen_in_mode(s, feed.MODE_REDIRECT))

    def test_a_refusal_says_its_whole_reason_only_to_a_login_that_is_told_it(self):
        resp, _, _ = self.start()
        self.assertEqual(resp.get_json()['error'], 'The whole reason, naming a setting.')
        self.login.full_refusals = False
        db.session.commit()
        resp, _, _ = self.start()
        self.assertEqual(resp.get_json()['error'], feed.SHORT_REFUSALS[409])

    def test_a_play_needs_an_id_of_the_tvs_own_and_a_new_one_each_time(self):
        fid = feed.feed_id_of(self.alpha)
        self.assertEqual(self.api(f'/stream/{fid}.ts').status_code, 400)
        self.assertEqual(self.api(f'/stream/{fid}.ts?play=has%20space').status_code, 400)
        self.tv_play('used')
        self.assertEqual(self.api(f'/stream/{fid}.ts?play=used').status_code, 409)

    def test_start_session_stamps_the_tv_on_whatever_play_it_built(self):
        built = self.session(feed.feed_id_of(self.alpha))
        login = feed.feed_login_for(feed.feed_config(self._cfg()), USER, PASS)
        with mock.patch.object(feed, '_start_session', return_value=built):
            got = feed.start_session(built.feed_id, '192.168.1.60', self._cfg(), login=login,
                                     device=feed.PlayDevice(7, 'Den', 'p-9'))
        self.assertEqual((got.device_id, got.device_name, got.play_id), (7, 'Den', 'p-9'))
        self.assertEqual(got.to_dict()['device_name'], 'Den')


class PlayRouteTests(PlayerCase):
    def test_a_tv_reads_its_own_play_and_nobody_elses(self):
        self.tv_play('mine')
        other_token, other_id = self.pair('Bedroom')
        self.assertEqual(self.api('/plays/mine').get_json()['state'], 'streaming')
        self.assertEqual(self.api('/plays/mine', token=other_token).status_code, 404)
        for path in ('/plays/mine/readings', '/plays/mine/move', '/plays/mine/stopped'):
            self.assertEqual(self.send(path, {'fps': 50}, token=other_token).status_code, 404, path)
        self.assertEqual(self.api('/plays/mine/move-options', token=other_token).status_code, 404)

    def test_readings_are_kept_on_the_play_and_shown(self):
        s = self.tv_play()
        sent = {'fps': 49.97, 'dropped_frames': 3, 'buffered_seconds': 4.5, 'decoder': 'c2.amlogic.avc.decoder',
                'width': 1920, 'height': 1080, 'speed': 1, 'made_up_by_a_newer_app': 'x'}
        self.assertEqual(self.send('/plays/play-1/readings', sent).get_json(), {'kept': sorted(
            k for k in sent if k != 'made_up_by_a_newer_app')})
        kept = feed.play_readings(s)['player']
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]['fps'], 49.97)
        self.assertNotIn('made_up_by_a_newer_app', kept[0])
        facts = self.client.get('/api/iptv-output/plays').get_json()['plays'][0]
        self.assertEqual(facts['device'], 'Living room')
        self.assertEqual(facts['readings']['player'][0]['decoder'], 'c2.amlogic.avc.decoder')
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('The TV says: 49.97 frames a second, 3 dropped, 4.5 s buffered, 1920x1080', page)
        self.assertIn('>Living room</span>', page)

    def test_a_play_on_an_iptv_player_has_no_tv_readings_and_shows_its_address(self):
        s = self.session(feed.feed_id_of(self.alpha))
        self.assertEqual(feed.play_readings(s)['player'], [])
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertNotIn('The TV says', page)
        self.assertIn('192.168.1.23', page)

    def test_only_the_last_ten_minutes_of_readings_are_kept(self):
        s = self.tv_play()
        for n in range(feed.PLAYER_READINGS_KEPT + 5):
            feed.note_player_reading(s, {'fps': n})
        kept = feed.player_readings(s)
        self.assertEqual(len(kept), feed.PLAYER_READINGS_KEPT)
        self.assertEqual(kept[-1]['fps'], feed.PLAYER_READINGS_KEPT + 4)

    def test_a_reading_that_is_not_one_is_refused_whole(self):
        s = self.tv_play()
        # A good number beside each bad value: a reading is kept whole or not at all.
        for bad in ({'fps': 'fast'}, {'fps': -1}, {'fps': True}, {'decoder': 5}):
            self.assertEqual(self.send('/plays/play-1/readings', {'buffered_seconds': 3, **bad}).status_code,
                             400, bad)
        for bad in ({'nothing_known': 1}, {}):
            self.assertEqual(self.send('/plays/play-1/readings', bad).status_code, 400, bad)
        self.assertEqual(feed.player_readings(s), [])

    def test_a_reading_for_a_play_that_ended_is_refused(self):
        s = self.tv_play()
        feed.stop_session(s.id)
        self.assertEqual(self.send('/plays/play-1/readings', {'fps': 50}).status_code, 409)

    def test_stopped_ends_the_play_as_a_player_that_left_with_the_tvs_reason(self):
        s = self.tv_play()
        got = self.send('/plays/play-1/stopped', {'why': 'changed_channel'}).get_json()
        self.assertEqual((got['state'], got['reason']), ('stopped', feed.REASON_CLIENT_GONE))
        self.assertEqual((s.state, s.reason, s.detail),
                         (feed.STATE_STOPPED, feed.REASON_CLIENT_GONE, 'The TV changed channel.'))
        # Said twice: the play keeps the reason it ended for.
        self.send('/plays/play-1/stopped', {'why': 'closed'})
        self.assertEqual(s.detail, 'The TV changed channel.')

    def test_a_reason_this_server_does_not_know_is_still_a_stop(self):
        s = self.tv_play()
        self.send('/plays/play-1/stopped', {'why': 'something a newer app says'})
        self.assertEqual(s.detail, player_api.STOPPED_OTHER)

    def test_an_ended_plays_detail_is_told_only_to_a_login_that_is_told_whole_reasons(self):
        s = self.tv_play()
        feed.stop_session(s.id, feed.REASON_NO_MEMBER, detail='Names a setting on a page.')
        got = self.api('/plays/play-1').get_json()
        self.assertEqual((got['state'], got['reason'], got['detail']),
                         ('stopped', feed.REASON_NO_MEMBER, 'Names a setting on a page.'))
        self.assertEqual(got['text'], feed.REASON_TEXT[feed.REASON_NO_MEMBER])
        self.login.full_refusals = False
        db.session.commit()
        self.assertNotIn('detail', self.api('/plays/play-1').get_json())


class MoveTests(PlayerCase):
    def test_the_tv_and_the_page_ask_the_one_function(self):
        s = self.tv_play()
        with mock.patch.object(play_moves, 'options', return_value=({'streams': []}, 200)) as options, \
                mock.patch.object(play_moves, 'move', return_value=({'moved': True}, 200)) as move:
            tv_options = self.api('/plays/play-1/move-options').get_json()
            page_options = self.client.get(f'/api/iptv-output/plays/{s.id}/move-options').get_json()
            tv_move = self.send('/plays/play-1/move', {'keep': 'play'}).get_json()
            page_move = self.client.post(f'/api/iptv-output/plays/{s.id}/move', json={'keep': 'play'}).get_json()
        self.assertEqual([c.args[0] for c in options.call_args_list], [s, s])
        self.assertEqual(tv_options, {'streams': []})
        self.assertEqual(page_options, {'success': True, 'streams': [], 'others': [], 'recording': False})
        self.assertEqual([c.args[2] for c in move.call_args_list], ['the TV "Living room"', 'Watching now'])
        self.assertEqual([c.args[3] for c in move.call_args_list],
                         [channel_avoids.SOURCE_TV, channel_avoids.SOURCE_MOVE])
        self.assertEqual(move.call_args_list[0].kwargs, {'whole': True, 'rule': play_moves.OWNER_RULE, 'reopen': False})
        self.assertEqual(move.call_args_list[1].kwargs, {'name_others': True})
        self.assertEqual(tv_move, {'moved': True})
        self.assertEqual(page_move, {'success': True, 'moved': True})

    def test_a_moved_play_is_opened_again_once_and_only_by_its_own_tv(self):
        s = self.tv_play()
        again = '/plays/play-1/stream.ts'
        self.assertEqual(self.api(again).status_code, 409, 'nothing has moved')

        def moves(session, *_args, **kwargs):
            self.assertIs(kwargs['reopen'], True)
            session.ring.hold_for_reader()
            session.ring.mark()
            session.ring.append(b'new channel')
            return {'moved': True}, 200
        with mock.patch.object(play_moves, 'move', side_effect=moves):
            self.assertEqual(self.send('/plays/play-1/move', {'keep': 'play', 'reopen': True}).get_json(),
                             {'moved': True, 'reopen': True})
        other, _id = self.pair('Den')
        self.assertEqual(self.api(again, token=other).status_code, 404)
        self.assertEqual(self.client.head(V1 + again, headers=self.auth()).status_code, 200)
        r = self.api(again)
        self.assertEqual((r.status_code, r.mimetype), (200, 'video/mp2t'))
        self.assertEqual(next(iter(r.response)), b'new channel')
        self.assertEqual(self.api(again).status_code, 409, 'once')
        r.close()
        self.assertFalse(s.live)
        self.assertEqual(self.api(again).status_code, 409)

    def test_a_move_that_ends_on_the_card_is_opened_again_too(self):
        s = self.tv_play()
        s.fails_over = True

        def to_card(*_args, **kwargs):
            self.assertIs(kwargs['reopen'], True)
            s.ring.hold_for_reader()
            s.ring.mark()
            return feed.MoveResult(s.channel_id, s.channel_name, '', feed.MOVE_TO_CARD)
        self.assertIs(self.api('/plays/play-1').get_json()['reopen'], False)
        with mock.patch.object(feed, 'move_by_hand', side_effect=to_card):
            r = self.send('/plays/play-1/move', {'keep': 'play', 'reach': 'one', 'reason': 'broadcast',
                                                 'reopen': True})
        self.assertEqual((r.status_code, r.get_json()['reopen']), (409, True), r.get_json())
        self.assertIs(self.api('/plays/play-1').get_json()['reopen'], True, 'for a TV that never heard')

    def test_a_tv_that_does_not_ask_keeps_its_stream(self):
        self.tv_play()
        with mock.patch.object(play_moves, 'move', return_value=({'moved': True}, 200)) as move:
            for said in ({}, {'reopen': 'yes'}):
                self.assertEqual(self.send('/plays/play-1/move', said).get_json(), {'moved': True})
        self.assertEqual([c.kwargs['reopen'] for c in move.call_args_list], [False, False])

    def test_a_single_channel_has_nowhere_to_move_from_the_tv_either(self):
        self.tv_play()
        r = self.api('/plays/play-1/move-options')
        self.assertEqual((r.status_code, r.get_json()), (409, {'error': feed.MOVE_NOWHERE_TEXT}))
        self.assertEqual(self.send('/plays/play-1/move', {'keep': 'play'}).status_code, 409)
        play = self.api('/plays/play-1').get_json()
        self.assertEqual((play['move_offered'], play['move_why']), (False, feed.MOVE_NOWHERE_TEXT))

    def test_a_group_play_offers_the_dialogs_answer_to_the_tv(self):
        s = self.tv_play()
        s.fails_over = True
        got = self.api('/plays/play-1/move-options').get_json()
        self.assertEqual(got['play_account']['name'], 'Acct')
        self.assertTrue(got['streams'] and got['reasons'])
        # No game, so the one answer that keeps nothing comes first (dev/changelog/2296).
        self.assertEqual(got['keep_default'], 'play')
        self.assertEqual(got['channel_id'], s.channel_id)
        self.assertEqual([k['code'] for k in got['keeps']], ['play', 'last', 'hide'])
        play = self.api('/plays/play-1').get_json()
        self.assertEqual((play['move_offered'], play['move_why']), (True, ''))

    def test_a_login_not_told_whole_reasons_is_not_told_the_owners_accounts_either(self):
        s = self.tv_play()
        s.fails_over = True
        self.login.full_refusals = False
        db.session.commit()
        got = self.api('/plays/play-1/move-options').get_json()
        self.assertEqual(sorted(got), ['channel', 'channel_id', 'game', 'keep_default', 'keep_fixed', 'keeps', 'reasons'])
        self.assertEqual(got['channel_id'], s.channel_id)
        self.assertNotIn('Acct', json.dumps(got))
        with mock.patch.object(play_moves, 'move', return_value=({'moved': True}, 200)) as move:
            self.send('/plays/play-1/move', {'keep': 'play'})
        self.assertEqual(move.call_args.kwargs, {'whole': False, 'rule': play_moves.OWNER_RULE, 'reopen': False})

    def test_a_refused_move_says_its_whole_sentence_only_when_asked_whole(self):
        s = self.tv_play()
        s.fails_over = True
        refusal = feed.FeedRefused('Names a setting on a page.', 409)
        data = {'keep': 'play', 'reach': 'one', 'reason': 'other', 'note': 'x'}
        with mock.patch.object(feed, 'move_by_hand', side_effect=refusal):
            whole = play_moves.move(s, dict(data), 'Watching now', channel_avoids.SOURCE_MOVE)
            short = play_moves.move(s, dict(data), 'the TV "Den"', channel_avoids.SOURCE_TV, whole=False)
        self.assertEqual(whole, ({'error': 'Names a setting on a page.'}, 409))
        self.assertEqual(short, ({'error': feed.SHORT_REFUSALS[409]}, 409))


class KeptAnswersTests(PlayerCase):
    """A TV's readings arrive every ten seconds: they must not throw away the output's kept
    channel list and guide, or run the arrangement's reconcile, as an owner's write does."""

    def test_a_tvs_chatter_forgets_nothing_and_its_move_does(self):
        self.tv_play()
        with mock.patch.object(feed, 'forget_answers') as forget, \
                mock.patch.object(play_moves, 'move', return_value=({'moved': True}, 200)):
            self.send('/plays/play-1/readings', {'fps': 50})
            self.send('/pair')
            self.send('/plays/play-1/stopped', {'why': 'closed'})
            forget.assert_not_called()
            self.send('/plays/play-1/move', {'keep': 'play'})
            forget.assert_called()


class EventTests(PlayerCase):
    def setUp(self):
        super().setUp()
        for name, value in (('EVENT_TICK_SECONDS', 0.01), ('EVENT_SETTLE_SECONDS', 0.0)):
            patcher = mock.patch.object(player_api, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def stream(self, device=None):
        device = device or player_api.device_for(self._cfg(), self.token)
        gen = player_api.events(self.t.app, device, self.token, device.login.full_refusals)
        self.addCleanup(gen.close)
        self.assertIn(': connected', next(gen))
        return gen

    def event(self, gen):
        text = next(gen)
        name, _, data = text.partition('\n')
        return name.removeprefix('event: '), json.loads(data.removeprefix('data: '))

    def test_a_plays_life_is_told_in_order(self):
        gen = self.stream()
        s = self.tv_play()
        s.state = feed.STATE_STARTING
        name, data = self.event(gen)
        self.assertEqual((name, data['play'], data['channel']), ('play-started', 'play-1', 'Alpha'))
        # Starting to streaming is nothing a TV is told: the picture says it.
        s.state = feed.STATE_STREAMING
        s.failovers.append(('Alpha', 'Beta', feed.REASON_NO_DATA))
        s.channel_name = 'Beta'
        name, data = self.event(gen)
        self.assertEqual(name, 'play-moved')
        self.assertEqual((data['from'], data['to'], data['reason']), ('Alpha', 'Beta', feed.REASON_NO_DATA))
        self.assertEqual(data['text'], 'Moved from "Alpha" to "Beta": "Alpha" stopped sending.')
        s.state, s.waiting_for = feed.STATE_WAITING, 'Bruins at Leafs'
        name, data = self.event(gen)
        self.assertEqual((name, data['text']), ('play-waiting', 'Waiting for Bruins at Leafs'))
        s.state = feed.STATE_STREAMING
        self.assertEqual(self.event(gen)[0], 'play-started')
        feed.stop_session(s.id, feed.REASON_PREEMPTED)
        name, data = self.event(gen)
        self.assertEqual((name, data['reason'], data['text']),
                         ('play-ended', feed.REASON_PREEMPTED, feed.REASON_TEXT[feed.REASON_PREEMPTED]))

    def test_a_move_and_the_end_it_led_to_are_both_told(self):
        gen = self.stream()
        s = self.tv_play()
        self.assertEqual(self.event(gen)[0], 'play-started')
        s.failovers.append(('Alpha', 'Beta', feed.REASON_NO_DATA))
        feed.stop_session(s.id, feed.REASON_NO_MEMBER)
        self.assertEqual([self.event(gen)[0], self.event(gen)[0]], ['play-moved', 'play-ended'])

    def test_two_copies_with_one_name_are_told_apart_only_to_a_login_told_whole_reasons(self):
        s = self.tv_play()
        watches = {whole: player_api._PlayWatch(self.device_id, whole) for whole in (True, False)}
        s.failovers.append(feed.FeedMove('Alpha', 'Alpha', feed.REASON_MOVED_BY_TV, 'Acct', 'Other'))
        told = {whole: watch.look()[0][1] for whole, watch in watches.items()}
        self.assertEqual(told[True]['text'], 'Moved from "Alpha" on Acct to "Alpha" on Other by hand, from the TV.')
        self.assertEqual(told[False]['text'], 'Moved to another copy of "Alpha" by hand, from the TV.')
        self.assertEqual(told[False]['reason'], 'moved_by_tv')
        self.assertNotIn('Other', json.dumps(told[False]))

    def test_every_play_state_has_an_event_or_a_stated_silence(self):
        device = player_api.device_for(self._cfg(), self.token)
        for state in feed.STATES:
            watch = player_api._PlayWatch(device.id, True)
            s = self.tv_play(f'p-{state}')
            s.state = state
            if state == feed.STATE_STOPPED:
                s.reason = feed.REASON_STOPPED
            names = [name for name, _ in watch.look()]
            self.assertEqual(len(names), 1, state)
            self.assertEqual(player_api.play_view(s, True)['state'], state.lower())

    def test_a_reconnect_is_told_nothing_it_missed(self):
        s = self.tv_play()
        s.failovers.append(('Alpha', 'Beta', feed.REASON_NO_DATA))
        watch = player_api._PlayWatch(self.device_id, True)
        self.assertEqual(watch.look(), [])

    def test_another_tvs_play_is_not_told_to_this_one(self):
        _, other = self.pair('Bedroom')
        watch = player_api._PlayWatch(self.device_id, True)
        self.tv_play('theirs', device_id=other)
        self.assertEqual(watch.look(), [])

    def test_a_changed_channel_list_is_said_once_it_really_differs(self):
        gen = self.stream()
        # A write that changes nothing a TV would draw: a nudge and no event.
        feed.forget_answers()
        self.switch(feed.KIND_CHANNEL, self.beta.provider_channel_id, False)
        feed.forget_answers()
        name, data = self.event(gen)
        self.assertEqual(name, 'catalog-changed')
        self.assertEqual(data['version'], self.api('/catalog').get_json()['version'])

    def test_a_finished_guide_import_is_said(self):
        gen = self.stream()
        db.session.add(EpgSource(kind=EPG_SOURCE_KINDS[0], name='Guide', owner_account_id=self.account.id,
                                 last_success_at=datetime.utcnow().replace(microsecond=0)))
        db.session.commit()
        with mock.patch.object(player_api, 'EVENT_KEEPALIVE_SECONDS', 0.0):
            name, data = self.event(gen)
        self.assertEqual(name, 'guide-changed')
        self.assertEqual(data['version'], self.api('/catalog').get_json()['guide_version'])

    def test_a_removed_tv_has_its_stream_closed_and_its_queue_let_go(self):
        gen = self.stream()
        self.assertEqual(player_api.listening_count(), 1)
        mine = player_api._listeners[self.device_id][0]
        player_api.remove(self.device_id)
        # Told to close at once, not left to find out at its next keepalive.
        self.assertEqual(list(mine.queue), [player_api._CLOSE])
        with self.assertRaises(StopIteration):
            next(gen)
        self.assertEqual(player_api.listening_count(), 0)

    def test_a_login_turned_off_ends_the_stream_at_its_next_keepalive(self):
        gen = self.stream()
        self.login.enabled = False
        db.session.commit()
        with mock.patch.object(player_api, 'EVENT_KEEPALIVE_SECONDS', 0.0):
            with self.assertRaises(StopIteration):
                next(gen)

    def test_a_quiet_stream_sends_a_keepalive(self):
        gen = self.stream()
        with mock.patch.object(player_api, 'EVENT_KEEPALIVE_SECONDS', 0.0):
            self.assertEqual(next(gen), ': keepalive\n\n')

    def test_a_tv_that_hangs_up_lets_go_of_its_queue(self):
        gen = self.stream()
        gen.close()
        self.assertEqual(player_api.listening_count(), 0)

    def test_a_full_queue_drops_the_nudge_and_never_waits(self):
        self.stream()
        for _ in range(player_api.EVENT_QUEUE_MAX + 20):
            player_api.catalog_may_have_changed()

    def test_the_route_answers_an_event_stream(self):
        r = self.api('/events', buffered=False)
        self.assertEqual((r.status_code, r.mimetype), (200, 'text/event-stream'))
        self.assertIn(b'connected', next(r.response))
        r.close()
        self.assertEqual(player_api.listening_count(), 0)


class ReadinessAndBundleTests(PlayerCase):
    """The player API's own readiness line and support-bundle lines (DESIGN-output-feed.md 12,
    "Self-contained in visibility"; dev/changelog/2364)."""

    def _check(self):
        from types import SimpleNamespace
        from app import readiness
        return readiness._check_player_api(SimpleNamespace(player=player_api.facts(self._cfg())))

    def _held(self, version):
        from app import player_app
        return mock.patch.object(player_app, 'current',
                                 return_value=player_app.AppBuild(version, 12, '', 0, None))

    def test_a_paired_tv_on_a_working_setup_is_ready_and_counted(self):
        from app import readiness
        result = self._check()
        self.assertEqual(result.status, readiness.READY)
        self.assertIn('1 TV paired', result.found)

    def test_on_while_the_iptv_output_is_off_is_a_problem(self):
        from app import readiness
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': False},
                                                'player_api': {'enabled': True}}})
        result = self._check()
        self.assertEqual(result.status, readiness.PROBLEM)
        self.assertIn('every TV is refused', result.found)

    def test_a_tv_too_old_to_update_itself_needs_attention_and_says_what_to_install(self):
        from app import readiness
        with self._held('0.5.0'):       # the rig's TV said 0.1.0, before the first self-updater
            result = self._check()
        self.assertEqual(result.status, readiness.ATTENTION)
        self.assertIn('1 paired TV runs a ChannelBin TV build too old to update itself', result.found)
        self.assertIn('Install 0.5.0', result.found)

    def test_a_tv_that_will_update_itself_is_ready_and_said(self):
        from app import readiness
        db.session.get(PlayerDevice, self.device_id).app_version = '0.4.2'
        db.session.commit()
        with self._held('0.5.0'):
            result = self._check()
        self.assertEqual(result.status, readiness.READY)
        self.assertIn('1 is on an older build and will offer 0.5.0 by itself', result.found)

    def test_switched_off_is_ready_and_reads_no_tv(self):
        """READY, not NOTHING: the capability it stands behind is an IPTV player's too."""
        from app import readiness
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True},
                                                'player_api': {'enabled': False}}})
        with mock.patch.object(PlayerDevice, 'query', new_callable=mock.PropertyMock,
                               side_effect=AssertionError('read the TVs while off')):
            result = self._check()
        self.assertEqual(result.status, readiness.READY)

    def test_the_check_is_registered_behind_a_capability(self):
        from app import readiness
        self.assertIn('player_api', readiness.CHECKS_BY_ID)
        self.assertTrue(readiness.CHECKS_BY_ID['player_api'].advisory,
                        'an old TV build is a nudge: it must not hold the Readiness badge up')
        self.assertTrue(any('player_api' in cap.needs for cap in readiness.CAPABILITIES))
        with self.t.app.test_request_context():
            rows = {r['id']: r for r in readiness.evaluate()['checks']}
        self.assertEqual(rows['player_api']['status'], readiness.READY)

    def test_the_bundle_carries_counts_and_versions_and_no_tv_by_name(self):
        import io
        import zipfile
        from app.support_bundle import build_support_bundle
        self.tv_play('p1')
        raw = zipfile.ZipFile(io.BytesIO(build_support_bundle())).read('player_api.json').decode()
        data = json.loads(raw)
        self.assertEqual((data['switched_on'], data['output_on'], data['tvs_paired'], data['plays_now']),
                         (True, True, 1, 1))
        self.assertEqual(data['app_versions'], {'0.1.0': 1})
        self.assertNotIn('Living room', raw)
        self.assertNotIn('192.168.1.60', raw)


class TeardownTests(PlayerCase):
    def test_removing_a_tv_ends_its_plays_and_refuses_its_token(self):
        mine = self.tv_play('mine')
        _, other_id = self.pair('Bedroom')
        theirs = self.tv_play('theirs', device_id=other_id)
        r = self.client.delete(f'/api/iptv-output/tvs/{self.device_id}')
        self.assertEqual(r.get_json(), {'success': True, 'name': 'Living room', 'ended': 1})
        self.assertFalse(mine.live)
        self.assertTrue(theirs.live)
        self.assertEqual(self.api('/catalog').status_code, 401)
        self.assertEqual(self.client.delete(f'/api/iptv-output/tvs/{self.device_id}').status_code, 404)

    def test_deleting_a_login_takes_its_tvs_with_it(self):
        kim = add_login('kim', 'pw', name='Kim')
        token, device_id = self.pair('Kim TV', login=kim)
        gen = player_api.events(self.t.app, player_api.device_for(self._cfg(), token), token, False)
        next(gen)
        theirs = player_api._listeners[device_id][0]
        self.assertEqual(self.client.delete(f'/api/iptv-output/logins/{kim.id}').status_code, 200)
        self.assertIn(player_api._CLOSE, list(theirs.queue))
        self.assertIsNone(db.session.get(PlayerDevice, device_id))
        self.assertIsNotNone(db.session.get(PlayerDevice, self.device_id))
        with mock.patch.object(player_api, 'EVENT_TICK_SECONDS', 0.01):
            with self.assertRaises(StopIteration):
                next(gen)
        self.assertEqual(self.api('/catalog', token=token).status_code, 401)

    def test_turning_the_player_api_off_ends_its_plays_and_keeps_the_tvs(self):
        mine = self.tv_play()
        tivimate = self.session(feed.feed_id_of(self.beta))
        r = self.client.post('/api/settings/field', json={'path': 'integrations.player_api.enabled', 'value': False})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual((mine.live, mine.reason), (False, feed.REASON_DISABLED))
        self.assertTrue(tivimate.live)
        self.assertEqual(PlayerDevice.query.count(), 1)
        self.assertEqual(self.api('/hello').status_code, 404)

    def test_rename(self):
        r = self.client.post(f'/api/iptv-output/tvs/{self.device_id}', json={'name': ' Den '})
        self.assertEqual(r.get_json(), {'success': True, 'name': 'Den'})
        self.assertEqual(self.client.post(f'/api/iptv-output/tvs/{self.device_id}', json={'name': ''}).status_code, 400)
        self.assertEqual(self.client.post('/api/iptv-output/tvs/99999', json={'name': 'x'}).status_code, 404)

    def test_last_seen_is_written_at_most_once_a_minute(self):
        self.api('/catalog')
        first = db.session.get(PlayerDevice, self.device_id).last_seen_at
        self.assertIsNotNone(first)
        with mock.patch.object(player_api, 'retry_on_locked', wraps=player_api.retry_on_locked) as write:
            self.assertEqual(self.api('/catalog').status_code, 200)
            self.assertEqual(self.api('/plays/none').status_code, 404)
        write.assert_not_called()


class PageTests(PlayerCase):
    def test_the_tvs_card_lists_each_tv_with_its_login(self):
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('id="of-tvs"', page)
        self.assertIn(f'data-tv="{self.device_id}"', page)
        self.assertIn('Main login (tv) · not seen yet · app 0.1.0', page)
        self.assertIn('<div class="row-name">Let ChannelBin TV apps connect</div>', page)

    def test_a_playing_tv_says_so_once(self):
        self.tv_play()
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('Main login (tv) · playing now · app 0.1.0', page)
        self.assertIn('data-act="tv-add"', page)

    def test_the_card_is_only_its_switch_and_a_sentence_while_off(self):
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertNotIn('data-act="tv-add"', page)
        self.assertIn('1 paired TV cannot connect while it is off.', page)

    def test_the_card_and_the_setting_say_the_app_is_still_in_testing(self):
        """Until ChannelBin TV is released (dev/changelog/2349). The README and
        docs/player-api.md say the same in their own words ("has not been released yet"),
        and all four lose it together."""
        said = 'The ChannelBin TV app has not been released yet. It is in testing and will be available soon.'
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        self.assertIn(said, self.client.get('/iptv-output').get_data(as_text=True))
        self.assertIn(said, self.client.get('/settings').get_data(as_text=True))

    def test_the_tv_count_does_not_change_the_pages_queries(self):
        from tests.support.iocount import IOCounter, all_engines
        with IOCounter(all_engines()) as few:
            self.client.get('/iptv-output')
        for n in range(12):
            db.session.add(PlayerDevice(name=f'TV {n}', token_hash=f'{n:064d}', login_id=self.login.id,
                                        paired_at=datetime.utcnow()))
        db.session.commit()
        with IOCounter(all_engines()) as many:
            self.client.get('/iptv-output')
        self.assertEqual(few.queries, many.queries)


class ModelTests(unittest.TestCase):
    def test_the_table_the_migration_makes_is_the_models(self):
        t = make_test_app()
        self.addCleanup(t.cleanup)
        cols = {row[1] for row in db.session.execute(db.text('PRAGMA table_info(player_devices)'))}
        self.assertEqual(cols, {c.name for c in PlayerDevice.__table__.columns})
        self.assertEqual(OutputFeedLogin.query.count(), 0)


if __name__ == '__main__':
    unittest.main()
