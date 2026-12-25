"""A guest's login (OutputFeedLogin.is_guest, dev/changelog/2322): what its TVs may do about a
channel with something wrong, held in the route whatever the app sends; what a TV outside is told
while it waits; and what the IPTV output's public port switch and a restored backup end."""
import os
import sqlite3
import unittest
from datetime import datetime
from unittest import mock

import yaml

import app.config as cfgmod
import app.output_feed as feed
from app import channel_avoids, db, play_moves, player_api, public_listener
from app.config import _deep_merge, load_config
from app.database import (GUEST_MOVE_CHOOSE, GUEST_MOVE_OFF, GUEST_MOVE_SET, Channel, ChannelAvoid, OutputFeedLogin,
                          SportsEvent, SportsLeague)
from app.output_feed_view import _waiting_text
from app.sports_screen import HELD_CHANNELS_FAILED, HELD_NO_CONNECTION, HELD_NO_SLOT
from tests.support.output_feed import FeedCase
from tests.test_player_api import _PlayerCase
from tests.test_public_listener import public_cfg


class _GuestCase(_PlayerCase):
    def guest(self, how, keep='game', on=True):
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.is_guest, row.guest_move, row.guest_move_keep = on, how, keep
        db.session.commit()

    def play(self, game=False):
        """A live play of the TV's that has somewhere to go, of a game when asked."""
        s = self.tv_play()
        s.fails_over = True
        if game:
            league = SportsLeague(tsdb_id=9200, name='Pretend League', sport='Pretend Ball')
            db.session.add(league)
            db.session.flush()
            now = datetime.utcnow()
            event = SportsEvent(tsdb_id=9201, league_id=league.id, name='A vs B', start_at=now,
                                local_date=now.date())
            db.session.add(event)
            db.session.commit()
            s.event_id = event.id
        return s

    def ask_to_move(self, **body):
        """What a move sent from the TV kept: the call to move_by_hand() is refused, so the
        answer kept before it is all that changes."""
        sent = {'keep': 'hide', 'reach': 'stream', 'reason': 'picture', **body}
        with mock.patch.object(feed, 'move_by_hand', side_effect=feed.FeedRefused('no', 409)) as moved:
            resp = self.send('/plays/play-1/move', sent)
        return resp, moved

    def hidden(self):
        db.session.expire_all()
        return db.session.get(Channel, self.alpha.id).hidden_override


class GuestMoveTests(_GuestCase):
    def test_off_offers_nothing_and_refuses_with_nothing_kept(self):
        self.play()
        self.guest(GUEST_MOVE_OFF)
        view = self.api('/plays/play-1').get_json()
        self.assertEqual((view['move_offered'], view['move_why']), (False, play_moves.NOT_ALLOWED_TEXT))
        self.assertEqual(self.api('/plays/play-1/move-options').status_code, 403)
        resp, moved = self.ask_to_move()
        self.assertEqual((resp.status_code, resp.get_json()), (403, {'error': f'{play_moves.NOT_ALLOWED_TEXT}.'}))
        moved.assert_not_called()
        self.assertIsNone(self.hidden())
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_a_play_with_nowhere_to_go_says_that_and_not_that_it_is_not_allowed(self):
        self.tv_play()
        self.guest(GUEST_MOVE_OFF)
        view = self.api('/plays/play-1').get_json()
        self.assertEqual((view['move_offered'], view['move_why']), (False, feed.MOVE_NOWHERE_TEXT))

    def test_a_set_answer_is_the_only_one_offered_and_replaces_the_one_sent(self):
        self.play()
        self.guest(GUEST_MOVE_SET, 'play')
        got = self.api('/plays/play-1/move-options').get_json()
        self.assertEqual(([k['code'] for k in got['keeps']], got['keep_default'], got['keep_fixed']),
                         (['play'], 'play', True))
        resp, moved = self.ask_to_move(keep='hide')
        moved.assert_called_once()
        self.assertEqual(moved.call_args.args[1].choice, 'play')
        self.assertIsNone(self.hidden())

    def test_the_owners_answer_is_kept_though_the_tv_sent_another(self):
        self.play()
        self.guest(GUEST_MOVE_SET, 'hide')
        self.ask_to_move(keep='play', reach='stream', reason='picture')
        self.assertTrue(self.hidden())
        # The reason's own copies, never the TV's to widen: a bad picture is one copy's.
        (kept,) = ChannelAvoid.query.all()
        self.assertEqual((kept.scope, kept.reach), ('all', channel_avoids.REACH_ONE))

    def test_a_game_answer_is_this_game_with_one_and_just_this_play_without(self):
        s = self.play(game=True)
        self.guest(GUEST_MOVE_SET, 'league')
        self.assertEqual(self.api('/plays/play-1/move-options').get_json()['keep_default'], 'league')
        self.ask_to_move(keep='hide')
        (kept,) = ChannelAvoid.query.all()
        self.assertEqual(kept.scope, 'league')
        s.event_id = None
        s.failovers.clear()
        self.assertEqual(self.api('/plays/play-1/move-options').get_json()['keep_default'], 'play')
        with mock.patch.object(feed, 'played_channels', return_value={self.alpha.id: None}):
            _resp, moved = self.ask_to_move(keep='hide')
        self.assertEqual(moved.call_args.args[1].choice, 'play')

    def test_every_answer_the_form_offers_is_one_a_move_takes(self):
        self.assertEqual([o['code'] for o in channel_avoids.SET_KEEP_OPTIONS], list(channel_avoids.KEEPS))

    def test_choose_gets_every_answer(self):
        self.play()
        self.guest(GUEST_MOVE_CHOOSE)
        got = self.api('/plays/play-1/move-options').get_json()
        self.assertEqual([k['code'] for k in got['keeps']], ['play', 'last', 'hide'])
        self.assertFalse(got['keep_fixed'])
        self.ask_to_move(keep='hide')
        self.assertTrue(self.hidden())

    def test_a_login_that_is_not_a_guests_is_held_to_nothing(self):
        self.play()
        self.guest(GUEST_MOVE_OFF, on=False)
        self.assertTrue(self.api('/plays/play-1').get_json()['move_offered'])
        self.ask_to_move(keep='hide')
        self.assertTrue(self.hidden())

    def test_the_website_moves_a_guests_play_as_ever(self):
        s = self.play()
        self.guest(GUEST_MOVE_OFF)
        got = self.client.get(f'/api/iptv-output/plays/{s.id}/move-options')
        self.assertEqual(got.status_code, 200)
        self.assertEqual([k['code'] for k in got.get_json()['keeps']], ['play', 'last', 'hide'])

    def test_the_event_stream_says_the_same_as_the_route(self):
        s = self.play()
        watch = player_api._PlayWatch(self.device_id, True, False, False)
        s.state = feed.STATE_WAITING
        watch.look()
        s.state = feed.STATE_STREAMING
        ((name, view),) = watch.look()
        self.assertEqual((name, view['move_offered'], view['move_why']),
                         ('play-started', False, play_moves.NOT_ALLOWED_TEXT))

    def test_the_event_stream_opens_with_the_logins_rule(self):
        self.guest(GUEST_MOVE_OFF)
        device = player_api.device_for(self._cfg(), self.token)
        # Changed since the request's gate read the login, before the stream could be told.
        self.guest(GUEST_MOVE_CHOOSE)
        with mock.patch.object(player_api, '_PlayWatch', side_effect=RuntimeError) as watch:
            with self.assertRaises(RuntimeError):
                next(player_api.events(self.t.app, device, self.token, True))
        self.assertIs(watch.call_args.args[3], True)


class LoginFormTests(_GuestCase):
    def edit(self, **body):
        return self.client.post(f'/api/iptv-output/logins/{self.login.id}', json=body)

    def test_the_first_login_is_the_owners_and_a_later_one_a_guests(self):
        made = self.client.post('/api/iptv-output/logins', json={'name': 'Kim', 'username': 'kim'}).get_json()
        kim = db.session.get(OutputFeedLogin, made['id'])
        self.assertEqual((kim.is_guest, kim.guest_move, kim.guest_move_keep), (True, GUEST_MOVE_SET, 'game'))
        own = self.client.post('/api/iptv-output/logins',
                               json={'name': 'Me', 'username': 'me', 'is_guest': False}).get_json()
        self.assertFalse(db.session.get(OutputFeedLogin, own['id']).is_guest)
        player_api.reset_for_tests()
        for row in OutputFeedLogin.query.all():
            self.client.delete(f'/api/iptv-output/logins/{row.id}')
        first = self.client.post('/api/iptv-output/logins', json={'name': 'A', 'username': 'a'}).get_json()
        self.assertFalse(db.session.get(OutputFeedLogin, first['id']).is_guest)

    def test_a_change_reaches_an_open_event_stream_and_ends_no_play(self):
        s = self.play()
        with mock.patch.object(player_api, 'close_streams') as closed:
            self.assertEqual(self.edit(name='Mom').status_code, 200)
            closed.assert_not_called()
            self.assertEqual(self.edit(is_guest=True, guest_move='off').status_code, 200)
            closed.assert_called_once_with(self.device_id)
        self.assertTrue(s.live)
        self.assertFalse(self.api('/plays/play-1').get_json()['move_offered'])

    def test_the_recording_switches_reach_an_open_event_stream_too(self):
        # dev/docs/BUGS.md 2026-12-25: a TV drew Record by the answer it had when it connected.
        for switch in ('can_record', 'can_watch_recordings'):
            for on in (True, False):
                with self.subTest(switch=switch, on=on), mock.patch.object(player_api, 'close_streams') as closed:
                    self.assertEqual(self.edit(**{switch: on}).status_code, 200)
                    closed.assert_called_once_with(self.device_id)
                    closed.reset_mock()
                    self.assertEqual(self.edit(**{switch: on}).status_code, 200)
                    closed.assert_not_called()

    def test_a_value_that_is_none_of_them_is_refused(self):
        for body in ({'is_guest': 'yes'}, {'guest_move': 'all'}, {'guest_move_keep': ['hide']},
                     {'guest_move_keep': 'everything'}):
            self.assertEqual(self.edit(**body).status_code, 400, body)

    def test_the_page_says_what_each_kind_of_guest_may_do(self):
        for how in (GUEST_MOVE_OFF, GUEST_MOVE_SET, GUEST_MOVE_CHOOSE):
            self.guest(how, 'last')
            page = self.client.get('/iptv-output?tab=logins').get_data(as_text=True)
            self.assertIn(f'data-guest="1" data-guest-move="{how}" data-guest-keep="last"', page)
            self.assertIn('>Guest</span>', page)

    def test_an_upgrade_makes_no_login_a_guests_and_runs_again(self):
        from app.migrations import _m206_guest_logins
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.execute('CREATE TABLE output_feed_logins (id INTEGER PRIMARY KEY, username TEXT)')
        conn.execute("INSERT INTO output_feed_logins (username) VALUES ('kim')")
        for _ in range(2):
            _m206_guest_logins(conn, conn.cursor())
        self.assertEqual(conn.execute('SELECT is_guest, guest_move, guest_move_keep FROM output_feed_logins')
                         .fetchone(), (0, 'set', 'game'))


class WaitingWordsTests(_PlayerCase):
    def test_a_tv_not_told_whole_reasons_gets_a_waiting_sentence_of_its_own(self):
        """dev/docs/BUGS.md 2026-12-25: the owner's sentence, which can name a setting, went to
        every TV."""
        s = self.tv_play()
        s.state, s.waiting_for = feed.STATE_WAITING, 'Bruins at Leafs'
        for held in (HELD_NO_SLOT, HELD_NO_CONNECTION, HELD_CHANNELS_FAILED):
            s.screen_held = held
            self.assertEqual(player_api.play_view(s, True)['text'], _waiting_text(s))
            self.assertEqual(player_api.play_view(s, False)['text'],
                             'Waiting for Bruins at Leafs. It is on now, and starts here as soon as it can.')
        s.screen_held = None
        self.assertEqual(player_api.play_view(s, False)['text'], 'Waiting for Bruins at Leafs')
        s.waiting_for = ''
        self.assertEqual(player_api.play_view(s, False)['text'], 'Nothing scheduled')


class OffThePublicPortTests(FeedCase):
    """dev/docs/BUGS.md 2026-12-25: a play from outside outlived the switch it came in through."""
    FEED = public_cfg()

    def three(self):
        """An IPTV player's play from outside, one from home, and a TV's from outside."""
        outside, home, tv = (self.session(feed.feed_id_of(self.alpha)) for _ in range(3))
        outside.public = tv.public = True
        tv.device_id = 7
        return outside, home, tv

    def test_the_switch_going_off_ends_its_players_plays_from_outside_and_no_other(self):
        outside, home, tv = self.three()
        resp = self.client.post('/api/settings/field',
                                json={'path': 'integrations.output_feed.public', 'value': False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual((outside.live, home.live, tv.live), (False, True, True))
        self.assertEqual((outside.reason, outside.detail), (feed.REASON_NOT_PUBLIC, ''))
        self.assertIn(feed.REASON_NOT_PUBLIC, feed.CREDITED_ENDS)

    def test_turning_it_on_ends_nothing(self):
        outside, home, tv = self.three()
        self.client.post('/api/settings/field', json={'path': 'integrations.output_feed.public', 'value': True})
        self.assertTrue(outside.live and home.live and tv.live)

    def test_a_play_that_was_starting_when_it_went_off_does_not_run(self):
        from werkzeug.test import Client
        s = self.session(feed.feed_id_of(self.alpha))
        s.public = True

        def start(*_a, **_k):
            self.t.sandbox_config(public_cfg(feed_public=False))
            return s
        with mock.patch.object(feed, 'start_session', side_effect=start), \
                mock.patch.object(feed, 'stream', return_value=iter(())):
            resp = Client(public_listener.PublicOnly(self.t.app)).get(
                f'/live/{self.login.username}/{self.login.password}/{s.feed_id}.ts')
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(s.live)

    def restore(self, block):
        from app.config_backup import _BACKUP_SUFFIX, get_backup_dir
        os.makedirs(get_backup_dir(), exist_ok=True)
        name = f'2026-01-01-00-00-00{_BACKUP_SUFFIX}'
        body = _deep_merge({'config_version': cfgmod.CURRENT_CONFIG_VERSION, **self.t._sandbox_paths}, block)
        with open(os.path.join(get_backup_dir(), name), 'w') as f:
            yaml.safe_dump(body, f)
        self.addCleanup(cfgmod.set_restart_needed, False)
        resp = self.client.post('/api/settings/rollback', json={'filename': name})
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_a_restored_backup_that_turns_the_output_off_ends_its_plays(self):
        outside, home, tv = self.three()
        self.restore({'integrations': {'output_feed': {'enabled': False}}})
        self.assertFalse(load_config()['integrations']['output_feed']['enabled'])
        self.assertFalse(outside.live or home.live or tv.live)

    def test_a_restored_backup_that_changes_no_switch_ends_nothing(self):
        outside, home, tv = self.three()
        self.restore(self.FEED)
        self.assertTrue(outside.live and home.live and tv.live)


if __name__ == '__main__':
    unittest.main()
