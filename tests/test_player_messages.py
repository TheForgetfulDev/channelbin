"""Messages to the people watching on ChannelBin TV (app/player_messages.py, dev/changelog/2325):
every TV is sent its own and answers for itself, and one that is off is sent it only when the
owner said to keep it. No dev/docs/BUGS.md entry: a feature."""
import html
import json
import re
import sqlite3
from datetime import datetime, timedelta
from unittest import mock

from app import db, player_api, player_messages
from app.database import OutputFeedLogin, PlayerDevice, PlayerMessage, PlayerMessageTv
from tests.support.output_feed import add_login, both_on
from tests.support.player_api import PlayerCase

URL = '/api/iptv-output/messages'


class _MessageCase(PlayerCase):
    """Two TVs on the owner's login and one on Kim's. The rig's own TV is the one that is on."""

    def setUp(self):
        super().setUp()
        self.kim = add_login('kim', 'pw', name='Kim')
        self.bed_token, self.bed_id = self.pair('Bedroom')
        self.kim_token, self.kim_id = self.pair('Kim TV', login=self.kim)
        PlayerDevice.query.update({'app_version': '0.12.0'})
        db.session.commit()
        player_api._subscribe(self.device_id)

    def post(self, text='Restarting in 5 minutes', login_ids=None, keep='read'):
        return self.client.post(URL, json={'text': text, 'login_ids': login_ids, 'keep': keep})

    def shows(self, token=None):
        return [m['text'] for m in self.api('/messages', token=token).get_json()['messages']]

    def listed(self):
        return self.client.get(URL).get_json()['messages']

    def form(self):
        page = self.client.get('/iptv-output').get_data(as_text=True)
        return json.loads(html.unescape(re.search(r'id="of-tv-messages" data-form="([^"]*)"', page).group(1)))

    def age(self, **by):
        PlayerMessage.query.update({'expires_at': PlayerMessage.query.first().expires_at - timedelta(**by)})
        db.session.commit()


class SendTests(_MessageCase):
    def test_everyone_is_every_tv_and_a_login_is_its_own(self):
        self.assertEqual(self.post().get_json()['tvs'], 3)
        self.assertEqual(self.post('For Kim', [self.kim.id]).get_json()['tvs'], 1)
        self.assertEqual(self.shows(), ['Restarting in 5 minutes'])
        self.assertEqual(self.shows(self.bed_token), ['Restarting in 5 minutes'])
        self.assertEqual(self.shows(self.kim_token), ['Restarting in 5 minutes', 'For Kim'])

    def test_ok_on_one_tv_leaves_it_on_the_logins_other_tv(self):
        sent = self.post().get_json()['id']
        got = self.send(f'/messages/{sent}/read')
        self.assertEqual((got.status_code, got.get_json()), (200, {'messages': []}))
        self.assertEqual(self.shows(), [])
        self.assertEqual(self.shows(self.bed_token), ['Restarting in 5 minutes'])

    def test_a_tv_paired_later_is_not_sent_it(self):
        self.post()
        token, _id = self.pair('Den')
        self.assertEqual(self.shows(token), [])

    def test_only_tvs_that_are_on_are_sent_a_message_for_now(self):
        self.assertEqual(self.post(keep='now').get_json()['tvs'], 1)
        self.assertEqual(self.shows(), ['Restarting in 5 minutes'])
        self.assertEqual(self.shows(self.bed_token), [])

    def test_a_tv_playing_with_no_event_stream_is_on(self):
        self.tv_play(device_id=self.bed_id)
        self.assertEqual(player_api.tvs_on_now(), {self.device_id, self.bed_id})

    def test_nothing_is_sent_when_no_tv_would_show_it(self):
        off = self.post(login_ids=[self.kim.id], keep='now')
        self.assertEqual(off.status_code, 409)
        self.assertIn('None of those TVs is on', off.get_json()['error'])
        PlayerDevice.query.update({'app_version': '0.11.0'})
        db.session.commit()
        old = self.post(keep='now')
        self.assertEqual(old.status_code, 409)
        self.assertIn('too old', old.get_json()['error'])
        bare = add_login('sam', 'pw', name='Sam')
        self.assertEqual(self.post(login_ids=[bare.id]).status_code, 409)
        self.assertEqual(PlayerMessage.query.count(), 0)

    def test_a_login_that_is_off_is_sent_nothing_and_not_offered(self):
        OutputFeedLogin.query.filter_by(id=self.kim.id).update({'enabled': False})
        db.session.commit()
        self.assertEqual(self.post(login_ids=[self.kim.id]).status_code, 409)
        self.assertEqual(self.post().get_json()['tvs'], 2)
        self.assertEqual([login['id'] for login in self.form()['logins']], [self.login.id])

    def test_what_cannot_be_sent_is_refused_with_a_sentence(self):
        for body in ({'text': '  \n '}, {'text': None}, {'text': 'x' * 501}, {'keep': 'forever'},
                     {'keep': ['now']}, {'login_ids': []}, {'login_ids': ['1']}, {'login_ids': [True]},
                     {'login_ids': 5}):
            got = self.client.post(URL, json={'text': 'Hi', 'login_ids': None, 'keep': 'read', **body})
            self.assertEqual(got.status_code, 400, body)
            self.assertTrue(got.get_json()['error'], body)
        self.assertEqual(PlayerMessage.query.count(), 0)

    def test_line_breaks_are_kept_and_control_characters_are_not(self):
        self.post(' One\r\nTwo\x07\x00 ')
        self.assertEqual(self.shows(), ['One\nTwo'])

    def test_the_player_api_off_sends_nothing(self):
        cfg = both_on()
        cfg['integrations']['player_api']['enabled'] = False
        self.t.sandbox_config(cfg)
        self.assertEqual(self.post().status_code, 409)


class ShownTests(_MessageCase):
    def test_one_kept_for_a_day_runs_out(self):
        self.post(keep='day')
        self.age(hours=23)
        self.assertEqual(self.shows(self.bed_token), ['Restarting in 5 minutes'])
        self.age(hours=2)
        self.assertEqual(self.shows(self.bed_token), [])
        self.assertEqual(self.listed()[0]['tvs'][0]['state'], 'not read before it was taken down')

    def test_one_for_now_runs_out_after_an_hour_and_one_kept_until_read_never(self):
        self.post(keep='now')
        self.assertIsNotNone(PlayerMessage.query.one().expires_at)
        self.age(minutes=61)
        self.assertEqual(self.shows(), [])
        self.post('Stays', keep='read')
        later = datetime.utcnow() + timedelta(days=4000)
        self.assertEqual([m[1] for m in player_messages.unread(self.device_id, later)], ['Stays'])

    def test_a_tv_answers_only_what_it_was_sent(self):
        sent = self.post(login_ids=[self.kim.id]).get_json()['id']
        self.assertEqual(self.send(f'/messages/{sent}/read').status_code, 404)
        self.assertEqual(self.shows(self.kim_token), ['Restarting in 5 minutes'])

    def test_a_second_ok_keeps_the_first_ones_time(self):
        sent = self.post().get_json()['id']
        self.send(f'/messages/{sent}/read')
        first = db.session.get(PlayerMessageTv, (sent, self.device_id)).read_at
        self.assertEqual(self.send(f'/messages/{sent}/read').status_code, 200)
        db.session.expire_all()
        self.assertEqual(db.session.get(PlayerMessageTv, (sent, self.device_id)).read_at, first)

    def test_deleted_it_comes_off_and_its_id_is_never_used_again(self):
        sent = self.post().get_json()['id']
        self.assertEqual(self.client.delete(f'{URL}/{sent}').get_json(), {'success': True, 'taken_off': 3})
        self.assertEqual(self.shows(), [])
        self.assertEqual(PlayerMessageTv.query.count(), 0)
        self.assertEqual(self.client.delete(f'{URL}/{sent}').status_code, 404)
        self.assertGreater(self.post('Another').get_json()['id'], sent)
        self.assertEqual(self.send(f'/messages/{sent}/read').status_code, 404)

    def test_no_token_no_messages(self):
        self.assertEqual(self.api('/messages', token='nope').status_code, 401)


class TeardownTests(_MessageCase):
    def test_a_removed_tv_takes_what_it_was_sent_with_it(self):
        self.post()
        self.assertEqual(self.client.delete(f'/api/iptv-output/tvs/{self.bed_id}').status_code, 200)
        self.assertEqual({r.device_id for r in PlayerMessageTv.query}, {self.device_id, self.kim_id})

    def test_so_does_a_deleted_logins(self):
        self.post(login_ids=[self.kim.id])
        self.assertEqual(self.client.delete(f'/api/iptv-output/logins/{self.kim.id}').status_code, 200)
        self.assertEqual(PlayerMessageTv.query.count(), 0)
        self.assertEqual(self.listed()[0]['summary'], 'the TVs it went to were removed')


class EventTests(_MessageCase):
    def test_the_stream_says_so_when_one_is_sent_read_and_deleted(self):
        device = player_api.device_for(self._cfg(), self.token)
        with mock.patch.object(player_api, 'EVENT_TICK_SECONDS', 0.01), \
                mock.patch.object(player_api, 'EVENT_SETTLE_SECONDS', 0), \
                mock.patch.object(player_api, 'EVENT_KEEPALIVE_SECONDS', 0.2):
            stream = player_api.events(self.t.app, device, self.token, False)
            self.addCleanup(stream.close)
            next(stream)

            def told():
                for _ in range(200):
                    said = next(stream)
                    if said.startswith('event: '):
                        return said
                self.fail('nothing was said')

            sent = self.post().get_json()['id']
            self.assertEqual(told(), player_api.sse('messages-changed', {'version': str(sent)}))
            self.send(f'/messages/{sent}/read')
            self.assertEqual(told(), player_api.sse('messages-changed', {'version': ''}))
            again = self.post().get_json()['id']
            self.assertIn(str(again), told())
            self.client.delete(f'{URL}/{again}')
            self.assertEqual(told(), player_api.sse('messages-changed', {'version': ''}))

    def test_sending_and_deleting_wake_the_tvs_it_concerns(self):
        with mock.patch.object(player_api, 'messages_changed') as woken:
            self.post(login_ids=[self.kim.id])
            sent = self.post().get_json()['id']
            self.send(f'/messages/{sent}/read')
            self.client.delete(f'{URL}/{sent}')
        everyone = {self.device_id, self.bed_id, self.kim_id}
        self.assertEqual([set(call.args[0]) for call in woken.call_args_list],
                         [{self.kim_id}, everyone, everyone - {self.device_id}])

    def test_hello_says_the_server_has_messages(self):
        self.assertIn('messages', self.api('/hello').get_json()['capabilities'])


class OwnerTests(_MessageCase):
    def test_the_list_says_who_has_read_it_by_tv(self):
        PlayerDevice.query.filter_by(id=self.kim_id).update({'app_version': '0.11.0'})
        db.session.commit()
        said = self.post().get_json()
        self.assertEqual((said['tvs'], said['too_old']), (3, 1))
        sent = said['id']
        self.send(f'/messages/{sent}/read')
        row = self.listed()[0]
        self.assertEqual(row['summary'], 'read on 1 of 3 TVs')
        self.assertEqual(row['shown'], 'Shown until it is read')
        states = {tv['name']: tv['state'] for tv in row['tvs']}
        self.assertRegex(states['Living room'], r'^read \d')
        self.assertEqual(states['Bedroom'], 'not read yet')
        self.assertEqual(states['Kim TV'], 'not read: its app, 0.11.0, is too old to show messages')

    def test_app_versions(self):
        for version, old in (('0.11.0', True), ('0.12.0', False), ('0.12.0-dev', False), ('1.0.0', False),
                             ('0.9.0', True), ('stand-in-1', False), ('', False), (None, False)):
            self.assertEqual(player_messages.app_too_old(version), old, version)

    def test_the_card_shows_the_newest_and_offers_the_logins_with_tvs(self):
        add_login('sam', 'pw', name='Sam')
        self.post('First <b>one</b>')
        self.post('Second')
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('id="of-tv-messages"', page)
        self.assertIn('"Second" sent', page)
        self.assertNotIn('First', page)
        form = self.form()
        self.assertEqual({(login['id'], login['tvs']) for login in form['logins']},
                         {(self.login.id, 2), (self.kim.id, 1)})
        self.assertEqual([k['code'] for k in form['keeps']], list(player_messages.KEEPS))

    def test_with_the_switch_off_a_sent_message_can_be_deleted_and_none_sent(self):
        self.post()
        cfg = both_on()
        cfg['integrations']['player_api']['enabled'] = False
        self.t.sandbox_config(cfg)
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertNotIn('data-act="tv-message"', page)
        self.assertIn('data-act="tv-messages"', page)
        self.client.delete(f"{URL}/{self.listed()[0]['id']}")
        self.assertNotIn('of-tv-messages', self.client.get('/iptv-output').get_data(as_text=True))

    def test_more_messages_cost_no_more_queries(self):
        from tests.support.iocount import IOCounter, all_engines
        self.post()
        with IOCounter(all_engines()) as few:
            self.listed()
        for n in range(12):
            self.post(f'Message {n}')
        with IOCounter(all_engines()) as many:
            self.assertEqual(len(self.listed()), 13)
        self.assertEqual(few.queries, many.queries)


class MigrationTests(PlayerCase):
    def test_step_208_makes_the_models_tables_and_runs_twice(self):
        from app.migrations import _m208_player_messages, _m220_restart_notice
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        for _ in range(2):
            _m208_player_messages(conn, conn.cursor())
            _m220_restart_notice(conn, conn.cursor())
        for model in (PlayerMessage, PlayerMessageTv):
            table = model.__tablename__
            info = conn.execute(f'PRAGMA table_info({table})').fetchall()
            self.assertEqual({(r[1], bool(r[3]), bool(r[5])) for r in info},
                             {(c.name, not c.nullable, c.primary_key) for c in model.__table__.columns})
        self.assertEqual(OutputFeedLogin.query.count(), 1)
