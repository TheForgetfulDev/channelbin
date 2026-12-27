"""What each ChannelBin TV is set to show, kept by ChannelBin (app/player_settings.py,
dev/changelog/2380): the TV sends its own, the website changes them, and a new TV can start with
another's. No dev/docs/BUGS.md entry: a feature."""
import sqlite3
import threading
from unittest import mock

from sqlalchemy import event

from app import db, player_api, player_settings
from app.database import PlayerDevice
from tests.support.output_feed import add_login
from tests.support.player_api import PlayerCase

HOURS = {'key': 'guide_hours', 'group': 'TV guide', 'label': 'Hours across', 'about': 'How many', 'kind': 'choice',
         'default': 2, 'choices': [{'value': n, 'label': str(n)} for n in (1, 2, 3)]}
TITLE = {'key': 'guide_box_title', 'group': 'On each program', 'label': 'Title', 'about': '', 'kind': 'switch',
         'default': True}


class _SettingsCase(PlayerCase):
    def setUp(self):
        super().setUp()
        self.url = f'/api/iptv-output/tvs/{self.device_id}/settings'

    def say(self, values=None, offers=None, token=None):
        body = {k: v for k, v in (('values', values), ('offers', offers)) if v is not None}
        return self.send('/settings', body, token=token)

    def kept(self, token=None):
        return self.api('/settings', token=token).get_json()['values']

    def page(self, values=None):
        return self.client.get(self.url) if values is None else self.client.post(self.url, json={'values': values})

    def drawn(self):
        return {one['key']: one['value'] for one in self.page().get_json()['settings']}


class TvTests(_SettingsCase):
    def test_a_tv_that_never_said_is_told_so_and_one_as_it_comes_is_not(self):
        self.assertEqual(self.api('/settings').get_json(), {'version': '', 'values': None})
        self.assertIsNone(self.say(offers=[TITLE]).get_json()['values'])
        self.assertEqual(self.say(values={'guide_hours': None}).get_json()['values'], {})
        self.assertEqual(self.kept(), {})
        self.assertIn('settings', self.api('/hello').get_json()['capabilities'])

    def test_a_change_leaves_the_rest_and_null_forgets_one(self):
        self.say({'guide_hours': 3, 'guide_box_title': False})
        self.say({'guide_box_title': None, 'channel_view': 'now_and_next'})
        self.assertEqual(self.kept(), {'guide_hours': 3, 'channel_view': 'now_and_next'})

    def test_a_setting_this_version_never_heard_of_is_handed_back(self):
        self.say({'from_a.newer_app': 7}, [TITLE])
        self.page({'guide_box_title': False})
        self.assertEqual(self.kept(), {'from_a.newer_app': 7, 'guide_box_title': False})

    def test_each_tv_has_its_own(self):
        token, _id = self.pair('Den')
        self.say({'guide_hours': 3})
        self.assertIsNone(self.kept(token))

    def test_what_cannot_be_kept_is_refused_and_nothing_is_written(self):
        self.say({'guide_hours': 3})
        for body in ({'values': []}, {'values': {'Not A Key': 1}}, {'values': {'a': 1.5}}, {'values': {'a': [1]}},
                     {'values': {'a': 'x' * 301}}, {'values': {f'k{n}': 1 for n in range(201)}},
                     {'offers': {}}, {'offers': ['x']}, {'offers': [TITLE, TITLE]}, {'offers': [{**TITLE, 'label': ''}]},
                     {'offers': [{**TITLE, 'default': 1}]}, {'offers': [{**TITLE, 'kind': 'slider'}]},
                     {'offers': [{**HOURS, 'choices': []}]}, {'offers': [{**HOURS, 'default': 9}]},
                     {'offers': [{**HOURS, 'key': ['x']}]}, {'values': {'b': 1}, 'offers': [{}]}):
            got = self.send('/settings', body)
            self.assertEqual(got.status_code, 400, body)
            self.assertTrue(got.get_json()['error'], body)
        self.assertEqual(self.kept(), {'guide_hours': 3})
        self.say({f'k{n}': 1 for n in range(199)})
        self.assertEqual(self.say({'one_more': 1}).status_code, 400)

    def test_the_same_again_writes_nothing(self):
        self.say({'guide_hours': 3}, [HOURS])
        written = []

        def note(*args):
            written.append(args)

        event.listen(PlayerDevice, 'before_update', note)
        self.addCleanup(event.remove, PlayerDevice, 'before_update', note)
        self.assertEqual(self.say({'guide_hours': 3}, [HOURS]).status_code, 200)
        self.assertEqual(written, [])
        self.say({'guide_hours': 1})
        self.assertEqual(len(written), 1)


class WebsiteTests(_SettingsCase):
    def test_the_page_draws_the_apps_own_settings_with_what_each_is(self):
        self.say({'guide_hours': 3}, [HOURS, TITLE])
        got = self.page().get_json()
        self.assertEqual(got['name'], 'Living room')
        self.assertEqual(got['settings'], [{**HOURS, 'value': 3}, {**TITLE, 'value': True}])

    def test_a_value_the_app_no_longer_has_is_drawn_as_it_comes(self):
        self.say({'guide_hours': 9, 'guide_box_title': 1}, [HOURS, TITLE])
        self.assertEqual(self.drawn(), {'guide_hours': 2, 'guide_box_title': True})

    def test_a_tv_that_has_not_said_says_what_to_do(self):
        for step in (lambda: None, lambda: self.say(offers=[TITLE])):
            step()
            for got in (self.page(), self.page({'guide_box_title': False})):
                self.assertEqual(got.status_code, 409)
                self.assertIn('Open ChannelBin TV', got.get_json()['error'])
        self.assertIsNone(self.kept())

    def test_only_what_the_app_offers_at_a_value_it_can_have(self):
        self.say({}, [HOURS, TITLE])
        for values in ({'guide_hours': 7}, {'guide_hours': True}, {'guide_box_title': 0}, {'other': True},
                       {'guide_box_title': None}):
            self.assertEqual(self.page(values).status_code, 409, values)
        self.assertEqual(self.client.post(self.url, json={}).status_code, 400)
        self.assertEqual(self.kept(), {})

    def test_put_back_as_it_comes_is_kept_as_nothing(self):
        self.say({'guide_hours': 3}, [HOURS, TITLE])
        self.assertEqual(self.page({'guide_hours': 2}).status_code, 200)
        self.assertEqual(self.kept(), {})

    def test_an_open_tv_is_told(self):
        self.say({}, [HOURS])
        self.assertFalse(self.page({'guide_hours': 1}).get_json()['on_now'])
        q = player_api._subscribe(self.device_id)
        self.assertTrue(self.page({'guide_hours': 3}).get_json()['on_now'])
        self.assertEqual(q.get_nowait(), player_api._NUDGE)

    def test_the_event_stream_says_settings_changed(self):
        self.say({}, [HOURS])
        with mock.patch.object(player_api, 'EVENT_SETTLE_SECONDS', 0), \
                mock.patch.object(player_api, 'EVENT_TICK_SECONDS', 0.01):
            device = player_api.device_for(self._cfg(), self.token)
            stream = player_api.events(self.t.app, device, self.token, True)
            self.addCleanup(stream.close)
            next(stream)
            self.page({'guide_hours': 3})
            said = next(stream)
        self.assertIn('event: settings-changed', said)
        self.assertIn(self.api('/settings').get_json()['version'], said)

    def test_a_tv_that_is_gone(self):
        self.client.delete(f'/api/iptv-output/tvs/{self.device_id}')
        self.assertEqual((self.page().status_code, self.page({'a': 1}).status_code), (404, 404))

    def test_the_tv_and_the_website_saving_at_once_both_count(self):
        """Each changes one key of one stored object, so a write between the other's read and write
        would be lost."""
        self.say({}, [HOURS, TITLE])
        merged, started = player_settings._merged, []

        def slow(text, changes):
            if not started:
                started.append(threading.Thread(target=self._save_elsewhere))
                started[0].start()
                started[0].join(0.3)
            return merged(text, changes)

        with mock.patch.object(player_settings, '_merged', slow):
            player_settings.save_from_page(self.device_id, {'guide_hours': 3})
            started[0].join(10)
        self.assertEqual(self.kept(), {'guide_hours': 3, 'guide_box_title': False})

    def _save_elsewhere(self):
        with self.t.app.app_context():
            player_settings.save_from_tv(self.device_id, {'guide_box_title': False})


class CopyTests(_SettingsCase):
    def add(self, settings_from, login=None):
        made = player_api.start_pairing('192.168.1.61')
        got = self.client.post('/api/iptv-output/tvs', json={
            'code': made['code'], 'name': 'New', 'login_id': (login or self.login).id, 'settings_from': settings_from})
        return got, made

    def test_a_new_tv_starts_with_anothers_and_then_keeps_its_own(self):
        self.say({'guide_hours': 3}, [HOURS])
        got, made = self.add(self.device_id)
        self.assertEqual(got.status_code, 200)
        token = player_api.poll_pairing(made['code'], made['poll'])[1]['token']
        self.assertEqual(self.kept(token), {'guide_hours': 3})
        new = PlayerDevice.query.filter_by(name='New').one().id
        waiting = self.client.get(f'/api/iptv-output/tvs/{new}/settings')
        self.assertEqual(waiting.status_code, 409)
        self.assertIn('starts with the settings it was given', waiting.get_json()['error'])
        self.say({'guide_hours': 1}, token=token)
        self.assertEqual(self.kept(), {'guide_hours': 3})

    def test_only_a_tv_of_that_login_that_has_said(self):
        self.assertEqual(self.add(self.device_id)[0].status_code, 409)
        self.say({'guide_hours': 3})
        self.assertEqual(self.add(self.device_id, add_login('kim', 'pw', name='Kim'))[0].status_code, 409)
        self.assertEqual(self.add('1')[0].status_code, 400)
        self.assertEqual(PlayerDevice.query.count(), 1)
        self.assertEqual(self.add(None)[0].status_code, 200)

    def test_the_card_says_which_tvs_can_be_copied(self):
        def card():
            return self.client.get('/iptv-output').get_data(as_text=True)
        row = f'data-tv="{self.device_id}" data-login-id="{self.login.id}" data-has-settings="%s"'
        self.assertIn(row % '', card())
        self.say({})
        self.assertIn(row % '1', card())


class MigrationTests(PlayerCase):
    def test_step_217_adds_the_models_columns_and_runs_twice(self):
        from app.migrations import _m204_player_devices, _m217_tv_settings
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        _m217_tv_settings(conn, conn.cursor())      # no table yet: nothing to do
        _m204_player_devices(conn, conn.cursor())
        for _ in range(2):
            _m217_tv_settings(conn, conn.cursor())
        have = {r[1]: (r[2], r[3]) for r in conn.execute('PRAGMA table_info(player_devices)')}
        self.assertEqual((have['app_settings'], have['app_settings_offer']), (('TEXT', 0), ('TEXT', 0)))
        row = db.session.get(PlayerDevice, self.device_id)
        self.assertEqual((row.app_settings, row.app_settings_offer), (None, None))
