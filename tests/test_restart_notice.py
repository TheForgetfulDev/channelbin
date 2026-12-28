"""A restart tells the TVs that are on first, and the start that follows takes the notice down
(app/player_messages.py, app/routes/settings.py, dev/changelog/2398). No dev/docs/BUGS.md entry: a
feature. What the app does with it is tested in the ChannelBin TV repo."""
import sqlite3
import unittest
from unittest import mock

from app import db, migrations, player_api, player_messages
from app.database import OutputFeedLogin, PlayerDevice, PlayerMessage, PlayerMessageTv
from app.routes import settings
from app.version import INSTANCE_ID
from tests.support.app import make_test_app
from tests.support.player_api import PlayerCase

NOTICE = '/api/settings/restart-notice'


class _NoticeCase(PlayerCase):
    """Living room is on with an app that comes back, Bedroom is on with one that does not, and
    Den is off."""

    def setUp(self):
        super().setUp()
        self.bed_token, self.bed_id = self.pair('Bedroom')
        self.den_token, self.den_id = self.pair('Den')
        self.version(self.device_id, '0.20.0')
        self.version(self.bed_id, '0.19.0')
        self.version(self.den_id, '0.20.0')
        self.living = player_api._subscribe(self.device_id)
        player_api._subscribe(self.bed_id)
        settings._restart_at = None
        self.addCleanup(setattr, settings, '_restart_at', None)
        self.addCleanup(setattr, settings, '_restart_held', [])

    def version(self, device_id, version):
        PlayerDevice.query.filter_by(id=device_id).update({'app_version': version})
        db.session.commit()

    def shows(self, token=None):
        return [m['text'] for m in self.api('/messages', token=token).get_json()['messages']]

    def restart(self, **body):
        """The button's request, with nothing really restarted: (answer, timer, restart now)."""
        with mock.patch.object(settings.threading, 'Timer') as timer, \
             mock.patch.object(settings, '_restart_now') as now:
            return self.client.post('/api/settings/restart', json=body).get_json(), timer, now


class NoticeTests(_NoticeCase):
    def test_each_tv_that_is_on_is_told_what_is_true_of_its_app(self):
        self.assertEqual(self.client.post(NOTICE).get_json()['tvs'], 2)
        self.assertEqual(self.shows(), [player_messages.RESTART_COMES_BACK])
        self.assertEqual(self.shows(self.bed_token), [player_messages.RESTART_STOPS])
        self.assertEqual(self.shows(self.den_token), [])
        self.assertEqual(self.living.get_nowait(), player_api._NUDGE)

    def test_a_second_notice_takes_the_place_of_the_first(self):
        self.client.post(NOTICE)
        self.client.post(NOTICE)
        self.assertEqual(self.shows(), [player_messages.RESTART_COMES_BACK])

    def test_the_next_start_takes_it_down_and_leaves_the_owners_messages(self):
        player_messages.send('Movie night', None, 'read', set())
        self.client.post(NOTICE)
        player_messages.clear_restart_notices()
        self.assertEqual(self.shows(), ['Movie night'])
        self.assertEqual(self.shows(self.bed_token), ['Movie night'])
        self.assertEqual(PlayerMessageTv.query.count(), 3)

    def test_one_taken_back_goes_off_the_tvs(self):
        self.client.post(NOTICE)
        while not self.living.empty():
            self.living.get_nowait()
        self.assertEqual(self.client.delete(NOTICE).get_json()['tvs'], 2)
        self.assertEqual(self.shows(), [])
        self.assertEqual(self.living.get_nowait(), player_api._NUDGE)

    def test_a_tv_that_would_not_show_it_is_not_counted(self):
        self.version(self.bed_id, '0.11.0')
        self.assertEqual(self.client.post(NOTICE).get_json()['tvs'], 1)
        OutputFeedLogin.query.update({'enabled': False})
        db.session.commit()
        self.assertEqual(self.client.post(NOTICE).get_json()['tvs'], 0)
        self.assertEqual(PlayerMessage.query.count(), 0)

    def test_which_apps_come_back(self):
        for version, back in (('0.19.9', False), ('0.20.0', True), ('0.20.0-dev', True), ('1.0.0', True),
                              ('', False), (None, False)):
            self.assertEqual(player_messages.comes_back(version), back, version)


class ButtonTests(_NoticeCase):
    def test_it_waits_for_them_to_read_it(self):
        got, timer, now = self.restart()
        self.assertEqual((got['starts_in'], got['tvs_told']), (settings.RESTART_NOTICE_SECONDS, 2))
        self.assertEqual(timer.call_args.args, (settings.RESTART_NOTICE_SECONDS, settings._restart_after_notice))
        now.assert_not_called()

    def test_a_second_press_starts_no_second_restart(self):
        self.restart()
        got, timer, now = self.restart()
        timer.assert_not_called()
        now.assert_not_called()
        self.assertGreater(got['starts_in'], 0)

    def after(self, **body):
        """Press, let `_restart_after_notice` run: whether it restarted."""
        timer = self.restart(**body)[1]
        if self.meanwhile:
            self.meanwhile()
        with mock.patch.object(settings, '_restart_now') as now:
            settings._restart_after_notice(*timer.call_args.kwargs['args'])
        return now.called

    meanwhile = None

    def held(self):
        return self.client.get('/api/settings/restart-status').get_json()['held']

    def test_someone_who_began_to_watch_meanwhile_stops_it(self):
        self.assertTrue(self.after())
        settings._restart_at = None
        self.meanwhile = self.tv_play
        self.assertFalse(self.after())
        self.assertIn('Someone is watching', self.held()[0])
        self.assertEqual(self.shows(), [])
        self.assertTrue(self.after(force=True), 'a forced one is for them too')
        self.assertEqual(self.held(), [])

    def test_a_forced_press_while_one_waits_is_the_one_that_counts(self):
        """dev/docs/BUGS.md 2026-12-27: the first press forced nothing, someone began to watch
        in its seconds, and the press that forced it over them was dropped."""
        timer = self.restart()[1]
        self.tv_play()
        got, second, _now = self.restart(force=True)
        second.assert_not_called()
        self.assertGreater(got['starts_in'], 0)
        with mock.patch.object(settings, '_restart_now') as now:
            settings._restart_after_notice(*timer.call_args.kwargs['args'])
        now.assert_called_once_with()
        self.assertEqual(self.held(), [])

    def test_a_press_that_forces_nothing_does_not_inherit_the_last_ones_force(self):
        self.assertTrue(self.after(force=True))
        settings._restart_at = None
        self.meanwhile = self.tv_play
        self.assertFalse(self.after())

    def test_a_second_look_that_raises_still_restarts(self):
        """dev/docs/BUGS.md 2026-12-27: the timer is the only thing that restarts, so an error
        in its second look left the dialog waiting on a restart that never came."""
        timer = self.restart()[1]
        with mock.patch.object(settings, '_restart_blocking_rows', side_effect=RuntimeError('boom')), \
                mock.patch.object(settings, '_restart_now') as now, \
                self.assertLogs('app.routes.settings', level='WARNING'):
            settings._restart_after_notice(*timer.call_args.kwargs['args'])
        now.assert_called_once_with()

    def test_a_notice_that_cannot_be_taken_back_still_calls_it_off(self):
        timer = self.restart()[1]
        self.tv_play()
        with mock.patch.object(player_messages, 'clear_restart_notices', side_effect=RuntimeError('boom')), \
                mock.patch.object(settings, '_restart_now') as now, \
                self.assertLogs('app.routes.settings', level='WARNING'):
            settings._restart_after_notice(*timer.call_args.kwargs['args'])
        now.assert_not_called()
        self.assertIn('Someone is watching', self.held()[0])

    def test_with_no_tv_on_it_restarts_at_once(self):
        player_api.reset_for_tests()
        got, timer, now = self.restart()
        self.assertEqual((got['starts_in'], got['tvs_told']), (0, 0))
        timer.assert_not_called()
        now.assert_called_once_with()

    def test_a_refused_restart_tells_nobody(self):
        self.tv_play()
        with mock.patch.object(settings, '_restart_now') as now:
            self.assertEqual(self.client.post('/api/settings/restart', json={}).status_code, 409)
        now.assert_not_called()
        self.assertEqual(PlayerMessage.query.count(), 0)

    def test_someone_watching_still_blocks_and_the_row_says_who_comes_back(self):
        self.tv_play()
        self.tv_play('play-2', self.bed_id)
        rows = self.client.get('/api/settings/restart-check').get_json()['blocking']
        self.assertEqual([('by itself afterwards' in r['label']) for r in rows], [True, False])


class HelloTests(_NoticeCase):
    def test_a_paired_tv_can_tell_one_process_from_the_next(self):
        self.assertEqual(self.api('/hello').get_json()['instance'], INSTANCE_ID)
        self.assertNotIn('instance', self.client.get('/api/player/v1/hello').get_json())


class StartTests(unittest.TestCase):
    def test_a_start_takes_the_notice_down(self):
        with mock.patch.object(player_messages, 'clear_restart_notices') as clear:
            self.addCleanup(make_test_app().cleanup)
        clear.assert_called_once_with()


class MigrationTests(unittest.TestCase):
    def test_the_messages_there_are_none_of_them_notices(self):
        conn = sqlite3.connect(':memory:')
        cur = conn.cursor()
        cur.execute('CREATE TABLE player_messages (id INTEGER PRIMARY KEY, text TEXT)')
        cur.execute("INSERT INTO player_messages (text) VALUES ('Hi')")
        for _again in range(2):
            migrations._m220_restart_notice(conn, cur)
        self.assertEqual(cur.execute('SELECT restart_notice FROM player_messages').fetchall(), [(0,)])
