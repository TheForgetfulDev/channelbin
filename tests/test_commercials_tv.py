"""What a ChannelBin TV is told of the commercials on its play (output_feed.commercials_view(),
player_api._PlayWatch, dev/docs/DESIGN-commercials.md 4.6): where each answer is on that TV's own
timeline, what is sent and when, and what the TV says back. The detector is stood in for by its
answers; the real one is tests/test_commercials_live.py's."""
import json
import time
from unittest import mock

import app.output_feed as feed
from app import player_api
from app.commercials import live, service
from tests.support.player_api import PlayerCase

SPORT = live.Showing(live.WHY_CATEGORY, 'Gulls at Bears', None, None, None)
SHOW, AD, SIDE = service.SHOW, service.AD, service.AD_BESIDE_SHOW


class TvCase(PlayerCase):
    def setUp(self):
        super().setUp()
        live.reset_for_tests()
        self.addCleanup(live.reset_for_tests)
        live._on = live._mute = True

    def on_channel(self, asked=feed.COMMERCIALS_TOLD, resume_at=0.0, **play):
        s = self.tv_play(**play)
        s.ring, s.commercials = feed.Ring(8 * 1024 * 1024, 0.0), asked
        conn = self.session(s.feed_id)
        conn.ring, conn.internal = feed._FanRing(8 * 1024 * 1024, 0.0), True
        with feed._lock:
            feed._sessions.pop(conn.id, None)
            feed._internal[conn.id] = conn
            feed._connections[s.channel_id] = conn
            s.conn = conn
            s.clock.new_source(conn.ring)
            conn.ring.join(s, resume_at)
        return s, conn

    def check(self, conn, starts_at=100.0, showing=SPORT):
        """A check whose second 0 is the connection's timestamp `starts_at`."""
        (source,) = feed.tv_sources()
        check = live.LiveCheck({}, source, showing)
        check._starts_at = starts_at
        check._detector = mock.Mock(version='stand-in')
        conn.ring.check = check
        return check

    def say(self, check, *runs, sure=0.99):
        for state, seconds in runs:
            for _ in range(seconds):
                check._answer(len(check._said), state,
                              [sure if state == each else (1 - sure) / 2 for each in live.LETTERS])

    def sent(self, conn, *at):
        """The connection's bytes, a second to a chunk, ending at each timestamp of `at`."""
        for t in at:
            conn.ring.append(b'\x47' * 188, time.monotonic(), at=float(t))

    def read(self, s):
        """What the TV's response takes of what it was sent."""
        while s.ring.take(0.0, reader=s.ring.reader) is not None:
            pass

    def view(self, s, told=None):
        return feed.commercials_view(s, told)[0]

    def spans(self, view):
        return [(x['from'], x['to'], x['is']) for x in view['spans']]


class WhereTests(TvCase):
    def test_an_answer_is_placed_by_the_tvs_own_clock(self):
        s, conn = self.on_channel()
        self.sent(conn, 110, 111)
        self.read(s)
        check = self.check(conn, starts_at=100.0)
        self.say(check, (SHOW, 30), (AD, 20), (SIDE, 5))
        view = self.view(s)
        # The response began at the connection's 110, which is the check's second 10.
        self.assertEqual(self.spans(view), [(0.0, 20.0, SHOW), (20.0, 40.0, AD), (40.0, 45.0, SIDE)])
        self.assertEqual((view['on'], view['mute'], view['sport'], view['answered'], view['from'], view['why']),
                         (True, True, True, 45.0, 0.0, ''))
        self.assertEqual(view['learning_until'], live.LEARNING_SECONDS - 10.0)

    def test_it_is_the_other_way_of_where_a_tv_says_its_picture_is(self):
        s, conn = self.on_channel(resume_at=500.0)
        self.sent(conn, 110, 111)
        self.read(s)
        check = self.check(conn)
        self.say(check, (SHOW, 30), (AD, 20))
        begins = self.view(s)['spans'][1]['from']
        with feed._lock:
            at = feed._picture_at_locked(s, conn.ring, begins)
        self.assertAlmostEqual(check._second_of(at), 30.0, places=1)

    def test_a_jump_in_the_stream_moves_what_comes_after_it(self):
        s, conn = self.on_channel()
        self.sent(conn, 100)
        self.read(s)
        check = self.check(conn)
        check._jumps = [(125.0, 5.0), (160.0, 10.0)]
        self.say(check, (SHOW, 30), (AD, 20))
        for second in (0, 10, 19, 25, 30, 44, 46, 50):
            self.assertAlmostEqual(check._second_of(check._at_of(second)), second, places=6)
        self.assertEqual(self.spans(self.view(s)), [(0.0, 35.0, SHOW), (35.0, 65.0, AD)])

    def test_nothing_is_said_of_what_was_sent_before_the_source_playing_now(self):
        """A source that took over midway has a shift of its own: the minute of the old one the TV
        still holds must not be painted with the new one's answers."""
        s, conn = self.on_channel()
        self.sent(conn, 100, 101, 102)
        self.read(s)
        with feed._lock:
            # As to_live(reopen=False) puts a play back in the response it has.
            conn.ring._viewers = []
            s.ring.mark()
            conn.ring.join(s, 160.0)
        check = self.check(conn, starts_at=50.0)     # well before the TV came to it
        shift = conn.ring.shift_of(s)
        self.say(check, (AD, 150))
        begins = self.view(s)['spans'][0]['from']
        self.assertEqual(begins, 60.0)
        self.assertEqual(self.view(s)['spans'][0]['to'], round(200.0 + shift - 100.0, 2))

    def test_between_two_responses_nothing_is_said_and_the_next_is_another(self):
        s, conn = self.on_channel()
        self.sent(conn, 100)
        self.read(s)
        check = self.check(conn)
        self.say(check, (AD, 10))
        view, told = feed.commercials_view(s)
        s.ring.hold_for_reader()
        self.assertEqual(feed.commercials_view(s, told), (None, told))
        s.ring.mark()
        s.ring.take_up()
        self.assertEqual(feed.commercials_view(s, told), (None, told), 'the new one was handed nothing yet')
        # A chunk of its own for each second: a step of more is read as a jump of the stream.
        s.ring.holding = True
        self.sent(conn, 101, 102, 103, 104)
        s.ring.mark()
        s.ring.take_up()
        self.sent(conn, 105)
        self.read(s)
        again = self.view(s, told)
        self.assertEqual(again['response'], view['response'] + 2)
        self.assertEqual(self.spans(again), [(0.0, 5.0, AD)], 'all of it, by the new response\'s clock')

    def test_not_asked_is_told_nothing(self):
        s, conn = self.on_channel(asked='')
        self.sent(conn, 100)
        self.read(s)
        self.check(conn)
        self.assertEqual(feed.commercials_view(s), (None, None))
        self.assertNotIn('commercials', self.api('/plays/play-1').get_json())

    def test_a_channel_nobody_looks_at_says_why(self):
        s, conn = self.on_channel()
        self.sent(conn, 100)
        self.read(s)
        self.assertEqual((self.view(s)['on'], self.view(s)['why']), (False, live.NOT_HERE))
        check = self.check(conn, starts_at=None)
        self.assertEqual((self.view(s)['on'], self.view(s)['sport'], self.view(s)['answered']), (True, True, None),
                         'being looked at, with nothing answered yet')
        check._end(service.ENDED_SLOW)
        self.assertEqual((self.view(s)['on'], self.view(s)['why']), (False, service.ENDED_SLOW))
        live._on = False
        self.assertEqual((self.view(s)['why'], self.view(s)['mute']), (live.NOT_ON, False))

    def test_the_state_has_all_of_it(self):
        s, conn = self.on_channel()
        self.sent(conn, 100)
        self.read(s)
        self.say(self.check(conn), (SHOW, 5), (AD, 5))
        self.assertEqual(len(self.api('/plays/play-1').get_json()['commercials']['spans']), 2)


class SaidTests(TvCase):
    """When the event stream says something, and how much."""

    def setUp(self):
        super().setUp()
        self.s, self.conn = self.on_channel()
        self.sent(self.conn, 100)
        self.read(self.s)
        self.check_ = self.check(self.conn)
        self.watch = player_api._PlayWatch(self.device_id, True)

    def look(self, later=0.0):
        with mock.patch.object(player_api.time, 'monotonic', return_value=time.monotonic() + later):
            return [data['commercials'] for name, data in self.watch.look() if name == 'play-commercials']

    def test_the_first_is_everything_and_the_next_only_what_came_since(self):
        self.say(self.check_, (SHOW, 10), (AD, 10), (SHOW, 10))
        (all_of_it,) = self.look()
        self.assertEqual(len(all_of_it['spans']), 3)
        self.assertEqual(self.look(), [], 'nothing new')
        self.say(self.check_, (SHOW, 1))
        self.assertEqual(self.look(), [], 'a second more of the same waits')
        (later,) = self.look(later=3)
        self.assertEqual((later['from'], self.spans(later)), (20.0, [(20.0, 31.0, SHOW)]))

    def test_a_commercial_beginning_or_ending_is_said_at_once(self):
        self.say(self.check_, (SHOW, 10))
        self.look()
        self.say(self.check_, (AD, 1))
        (begun,) = self.look()
        self.assertEqual(self.spans(begun), [(0.0, 10.0, SHOW), (10.0, 11.0, AD)])

    def test_what_was_said_put_together_is_all_of_it(self):
        held = []
        for state, seconds in ((SHOW, 7), (SHOW, 3), (AD, 1), (AD, 30), (SHOW, 2), (SIDE, 9), (AD, 4)):
            self.say(self.check_, (state, seconds))
            for view in self.look(later=len(self.check_._said) * 10):
                held = [x for x in held if x[0] < view['from']] + self.spans(view)
        self.assertEqual(held, self.spans(self.view(self.s)))

    def test_a_switch_and_the_end_of_it_are_said_at_once(self):
        self.say(self.check_, (SHOW, 10))
        self.look()
        live._mute = False
        self.assertEqual([v['mute'] for v in self.look()], [False])
        self.conn.ring.check = None
        self.assertEqual([v['on'] for v in self.look()], [False])
        self.assertEqual(self.look(later=60), [], 'once')

    def test_the_next_check_starts_from_all_of_its_own(self):
        self.say(self.check_, (SHOW, 50))
        self.look()
        again = self.check(self.conn, starts_at=160.0)
        self.say(again, (AD, 20))
        (view,) = self.look()
        self.assertEqual((view['from'], self.spans(view)), (60.0, [(60.0, 80.0, AD)]),
                         'what the TV holds of the one before stays')

    def test_a_play_that_has_gone_is_forgotten(self):
        self.look()
        with feed._lock:
            del feed._sessions[self.s.id]
        self.watch.look()
        self.assertEqual(self.watch.commercials, {})


class SureTests(TvCase):
    def test_not_sure_is_an_average_and_not_one_answer(self):
        s, conn = self.on_channel()
        self.sent(conn, 100)
        self.read(s)
        check = self.check(conn)
        self.say(check, (SHOW, 10))
        self.say(check, (SHOW, 1), sure=0.5)
        self.assertEqual([x['unsure'] for x in self.view(s)['spans']], [False])
        self.say(check, (SHOW, 5), sure=0.5)
        self.assertEqual([x['unsure'] for x in self.view(s)['spans']], [False, True])

    def test_it_is_how_sure_it_is_of_what_it_says(self):
        # A break holds on through seconds that are likelier the show, and it is not sure of those.
        s, conn = self.on_channel()
        self.sent(conn, 100)
        self.read(s)
        check = self.check(conn)
        for second in range(10):
            check._answer(second, AD, [0.8, 0.2, 0.0])
        self.assertEqual([(x['is'], x['unsure']) for x in self.view(s)['spans']], [(AD, True)])


class WhichTests(TvCase):
    def test_a_tv_that_wants_everything_has_it_looked_for_whatever_is_on(self):
        news = live.Showing('', 'The News')
        self.assertTrue(live.should_check(live.Asked(True, True, news, None, True)))
        self.assertFalse(live.should_check(live.Asked(True, True, news)))
        self.assertFalse(live.should_check(live.Asked(False, True, news, None, True)))

    def test_it_is_asked_for_at_once_when_such_a_tv_joins(self):
        _s, conn = self.on_channel()
        self.sent(conn, 100)
        with mock.patch.object(live, 'showing_on', return_value=live.Showing('', 'The News')), \
                mock.patch.object(live, '_ready', return_value=False) as ready:
            live.turn()
            self.assertEqual(ready.call_count, 0)
            second = self.tv_play('play-2')
            second.ring, second.commercials = feed.Ring(1024, 0.0), feed.COMMERCIALS_EVERYTHING
            with feed._lock:
                conn.ring.join(second, 0.0)
            live.turn()
            self.assertEqual(ready.call_count, 1)

    def test_a_game_counts_as_a_sport_past_its_listing_and_not_for_ever(self):
        s, conn = self.on_channel()
        self.sent(conn, 100)
        self.read(s)
        check = self.check(conn)
        check.note_showing(live.Showing('', 'The News'))
        self.assertTrue(self.view(s)['sport'])
        check._sport_until = time.monotonic() - 1
        self.assertFalse(self.view(s)['sport'])
        check.note_showing(SPORT)
        self.assertTrue(self.view(s)['sport'])
        self.assertFalse(self.check(conn, showing=live.Showing('', 'The News')).sport)

    def test_the_stream_request_says_what_is_wanted(self):
        for n, (asked, kept) in enumerate((('', ''), ('&commercials=1', feed.COMMERCIALS_TOLD),
                                           ('&commercials=everything', feed.COMMERCIALS_EVERYTHING),
                                           ('&commercials=nonsense', ''))):
            s = self.tv_play(f'made-{n}')
            s.commercials = ''
            with mock.patch.object(feed, 'start_session', return_value=s), \
                    mock.patch.object(feed, 'stream', return_value=iter(())):
                r = self.api(f'/stream/{s.feed_id}.ts?play=asked-{n}{asked}')
            self.assertEqual((r.status_code, s.commercials), (200, kept))
        self.assertIn('commercials', self.api('/hello').get_json()['capabilities'])


class PressTests(TvCase):
    def setUp(self):
        super().setUp()
        self.s, self.conn = self.on_channel()
        self.s.asks, self.s.ask_after, self.s.chose_mono = True, 3600.0, 1.0

    def presses(self, check):
        return [tuple(r[1:]) for r in json.loads(check.row()['measures'])['presses']['rows']]

    def test_sound_on_is_kept_with_where_the_picture_was(self):
        self.sent(self.conn, 110)
        self.read(self.s)
        check = self.check(self.conn)
        self.say(check, (AD, 30))
        self.assertEqual(self.send('/plays/play-1/ad-sound', {'sound': True, 'position': 5}).get_json(), {'kept': True})
        self.send('/plays/play-1/ad-sound', {'sound': False})
        self.assertEqual(self.presses(check), [(self.device_id, feed.PRESS_SOUND_ON, 15.0),
                                               (self.device_id, feed.PRESS_SOUND_OFF, None)])
        self.assertGreater(self.s.chose_mono, 1.0, 'a press of the remote')

    def test_a_press_with_nothing_looking_is_answered_and_a_bad_one_refused(self):
        self.assertEqual(self.send('/plays/play-1/ad-sound', {'sound': True}).get_json(), {'kept': False})
        self.assertEqual(self.send('/plays/play-1/ad-sound', {'sound': 'on'}).status_code, 400)
        self.assertEqual(self.send('/plays/nope/ad-sound', {'sound': True}).status_code, 404)

    def test_a_press_after_the_check_has_ended_is_not_called_kept(self):
        self.sent(self.conn, 110)
        self.read(self.s)
        check = self.check(self.conn)
        self.say(check, (AD, 30))
        check._end(service.ENDED_SLOW)
        self.assertEqual(self.send('/plays/play-1/ad-sound', {'sound': True, 'position': 5}).get_json(), {'kept': False})

    def test_a_pause_the_tv_made_by_itself_is_nobody_pressing_anything(self):
        root = self.t._tmpdir
        feed.offer_rewind(self.s, {'integrations': {'output_feed': {'rewind': True, 'rewind_dir': root}}}, True)
        self.sent(self.conn, 110)
        self.read(self.s)
        check = self.check(self.conn)
        r = self.send('/plays/play-1/pause', {'position': 0, 'auto': True})
        self.assertEqual((r.status_code, r.get_json()['rewind']['paused']), (200, True))
        self.assertEqual(self.s.chose_mono, 1.0)
        self.assertEqual(self.presses(check), [(self.device_id, feed.PRESS_PAUSED, 10.0)])
        self.send('/plays/play-1/pause', {'position': 0})
        self.assertGreater(self.s.chose_mono, 1.0)
        self.assertEqual(len(self.presses(check)), 1, 'a person\'s own pause says nothing of the answers')


class SwitchTests(TvCase):
    PATH = 'integrations.output_feed.mute_commercials'

    def test_it_is_off_as_shipped_and_takes_hold_at_once(self):
        from app.config import _DEFAULTS
        self.assertIs(_DEFAULTS['integrations']['output_feed']['mute_commercials'], False)
        live.reset_for_tests()
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True, 'find_commercials': True},
                                                'player_api': {'enabled': True}}})
        live.refresh()
        self.assertFalse(live.may_mute())
        for value, on in ((True, True), (False, False)):
            r = self.client.post('/api/settings/field', json={'path': self.PATH, 'value': value})
            self.assertEqual((r.status_code, live.may_mute()), (200, on))
        self.assertEqual(self.client.post('/api/settings/field', json={'path': self.PATH, 'value': 1}).status_code, 400)

    def test_it_mutes_nothing_while_nothing_is_looked_for(self):
        live.refresh({'integrations': {'output_feed': {'find_commercials': False, 'mute_commercials': True}}})
        self.assertFalse(live.may_mute())
