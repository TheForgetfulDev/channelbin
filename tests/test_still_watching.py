"""A ChannelBin TV's "Are you still watching?" (dev/changelog/2323): ChannelBin holds the clock and
stops the play, only a person's press starts the wait again, and an app that cannot ask is left
alone."""
import sqlite3
import time
from unittest import mock

from tests.support.output_feed import receiver  # noqa: E402
import app.output_feed as feed
from app import db, player_api
from app.database import GUEST_MOVE_OFF, OutputFeedLogin
from app.output_feed_view import _ask_line
from tests.support.player_api import PlayerCase

HOUR = 3600.0


class _AskCase(PlayerCase):
    def setUp(self):
        super().setUp()
        self.now = float(int(time.monotonic()))     # whole, so a boundary is met exactly
        clock = mock.patch.object(feed.time, 'monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def asking_play(self, minutes=240, **kwargs):
        s = self.tv_play(**kwargs)
        s.started_mono = self.now
        feed.watch_over(s, minutes)
        return s

    def later(self, s, seconds):
        self.now += seconds
        return feed._check_watching(s, self.now)

    def view(self, play_id='play-1'):
        return self.api(f'/plays/{play_id}').get_json()


class ClockTests(_AskCase):
    def test_it_asks_when_the_wait_is_over_and_stops_five_minutes_later(self):
        s = self.asking_play()
        self.assertFalse(self.later(s, 4 * HOUR - 1))
        self.assertIsNone(self.view()['ending'])
        self.assertFalse(self.later(s, 1))
        self.assertEqual(self.view()['ending'],
                         {'why': 'not_watching', 'seconds': 300, 'text': 'Are you still watching?'})
        self.assertFalse(self.later(s, 299))
        self.assertTrue(s.live)
        self.assertTrue(self.later(s, 1))
        view = self.view()
        self.assertEqual((view['state'], view['reason'], view['ending']), ('stopped', 'not_watching', None))
        self.assertEqual(view['text'], feed.REASON_TEXT[feed.REASON_NOT_WATCHING])

    def test_the_reaper_is_what_asks_and_stops(self):
        s = self.asking_play(minutes=1)
        receiver(s).proc = mock.Mock(**{'poll.return_value': None})
        s.last_data_mono = s.launched_mono = self.now
        with mock.patch.object(feed, 'terminate_or_kill'):
            for seconds in (61, 301):
                self.now += seconds
                s.last_data_mono = self.now
                feed._check(s)
        self.assertEqual(s.reason, feed.REASON_NOT_WATCHING)

    def test_an_answer_starts_the_whole_wait_again(self):
        s = self.asking_play()
        self.later(s, 4 * HOUR)
        self.later(s, 200)
        resp = self.send('/plays/play-1/still-watching')
        self.assertEqual((resp.status_code, resp.get_json()['ending']), (200, None))
        self.assertFalse(self.later(s, 4 * HOUR - 1))
        self.assertIsNone(self.view()['ending'])
        self.later(s, 1)
        self.assertEqual(self.view()['ending']['seconds'], 300)

    def test_an_answer_after_the_deadline_is_told_so_and_not_thanked(self):
        """The reaper claims the deadline before it tears the play down: an answer landing
        between the two is refused, never accepted for a play that then ends."""
        s = self.asking_play()
        self.later(s, 4 * HOUR)
        answers = []

        def finish(session, reason, *a, **k):
            answers.append(self.send('/plays/play-1/still-watching').status_code)
            return True

        with mock.patch.object(feed, '_finish', side_effect=finish):
            self.later(s, 300)
        self.assertEqual(answers, [409])

    def test_an_answer_for_an_ended_play_and_for_another_tvs(self):
        s = self.asking_play()
        other, _id = self.pair('Den')
        self.assertEqual(self.send('/plays/play-1/still-watching', token=other).status_code, 404)
        feed.stop_session(s.id)
        self.assertEqual(self.send('/plays/play-1/still-watching').status_code, 409)

    def test_nothing_channelbin_does_by_itself_starts_the_wait_again(self):
        s = self.asking_play()
        self.later(s, 3 * HOUR)
        s.failovers.append(feed.FeedMove('Alpha', 'Beta', feed.REASON_NO_DATA))
        s.launched_mono = self.now
        s.state = feed.STATE_WAITING
        self.later(s, HOUR)
        self.assertIsNotNone(s.asked_mono)

    def test_a_move_asked_from_the_tv_does_and_one_refused_to_a_guest_does_not(self):
        s = self.asking_play()
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.is_guest, row.guest_move = True, GUEST_MOVE_OFF
        db.session.commit()
        self.later(s, 4 * HOUR)
        self.send('/plays/play-1/move', {'keep': 'play', 'reach': 'one', 'reason': 'picture'})
        self.assertIsNotNone(s.asked_mono)
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.is_guest = False
        db.session.commit()
        self.send('/plays/play-1/move', {'keep': 'play', 'reach': 'one', 'reason': 'picture'})
        self.assertIsNone(s.asked_mono)
        self.assertEqual(s.chose_mono, self.now)

    def test_never_and_an_app_that_cannot_ask(self):
        never = self.asking_play(minutes=0)
        old = self.tv_play('play-2')
        for s in (never, old):
            self.assertFalse(self.later(s, 100 * HOUR))
            self.assertFalse(self.later(s, HOUR))
            self.assertTrue(s.live)
            self.assertIsNone(s.asked_mono)

    def test_the_channel_is_credited_and_the_line_says_what_is_up(self):
        self.assertIn(feed.REASON_NOT_WATCHING, feed.CREDITED_ENDS)
        s = self.asking_play()
        self.assertEqual(_ask_line(s), '')
        self.later(s, 4 * HOUR)
        self.assertEqual(_ask_line(s), 'The TV is asking "Are you still watching?" It stops in about '
                                       '5 minutes if nobody answers.')
        self.later(s, 270)
        self.assertIn('in under a minute', _ask_line(s))


class ToldTests(_AskCase):
    def test_the_question_and_its_end_are_events(self):
        watch = player_api._PlayWatch(self.device_id, True)
        s = self.asking_play()

        def told():
            return [(name, data['ending'] is not None) for name, data in watch.look()]

        self.assertEqual(told(), [('play-started', False)])
        self.later(s, 4 * HOUR)
        self.assertEqual((told(), told()), ([('play-ending', True)], []))
        feed.still_watching(s)
        self.assertEqual((told(), told()), ([('play-kept', False)], []))
        self.later(s, 4 * HOUR)
        self.assertEqual(told(), [('play-ending', True)])
        self.later(s, 300)
        self.assertEqual(told(), [('play-ended', False)])

    def test_a_tune_in_says_whether_its_app_can_ask(self):
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.ask_after_minutes = 90
        db.session.commit()
        fid = feed.feed_id_of(self.alpha)
        for query, expected in (('&asks=1', (True, 90 * 60.0)), ('', (False, 0.0))):
            s = self.tv_play(f'x{len(query)}')
            with mock.patch.object(feed, 'start_session', return_value=s), \
                    mock.patch.object(feed, 'stream', return_value=iter([b''])):
                self.assertEqual(self.api(f'/stream/{fid}.ts?play=new-{len(query)}{query}').status_code, 200)
            self.assertEqual((s.asks, s.ask_after), expected)
        self.assertIn('still_watching', self.api('/hello').get_json()['capabilities'])

    def test_a_channel_the_app_opened_again_carries_on_the_wait(self):
        fid = feed.feed_id_of(self.alpha)
        for n, (idle, already) in enumerate((('&idle=7200', 7200), ('', 0), ('&idle=-5', 0), ('&idle=soon', 0),
                                             ('&idle=' + '9' * 40, 0))):
            s = self.tv_play(f'x{n}')
            with mock.patch.object(feed, 'start_session', return_value=s), \
                    mock.patch.object(feed, 'stream', return_value=iter([b''])), \
                    mock.patch.object(feed.time, 'monotonic', return_value=self.now):
                self.assertEqual(self.api(f'/stream/{fid}.ts?play=again-{n}&asks=1{idle}').status_code, 200)
            self.assertEqual(self.now - s.chose_mono, already, idle)


class LoginTests(_AskCase):
    def save(self, value):
        return self.client.post(f'/api/iptv-output/logins/{self.login.id}', json={'ask_after_minutes': value})

    def test_a_save_reaches_the_play_running(self):
        s = self.asking_play()
        self.later(s, HOUR)
        self.assertEqual(self.save(60).get_json()['ended'], 0)
        self.later(s, 0)
        self.assertIsNotNone(s.asked_mono)
        self.save(120)
        self.assertIsNone(s.asked_mono)
        self.later(s, HOUR)
        self.assertIsNotNone(s.asked_mono)
        self.save(0)
        self.assertIsNone(s.asked_mono)
        self.assertFalse(self.later(s, 100 * HOUR))
        self.assertIsNone(s.asked_mono)

    def test_a_save_does_not_start_asking_an_app_that_cannot_ask(self):
        s = self.tv_play()
        self.save(60)
        self.assertFalse(self.later(s, 100 * HOUR))
        self.assertFalse(self.later(s, HOUR))
        self.assertIsNone(s.asked_mono)

    def test_what_is_no_wait_is_refused(self):
        for value in (None, -1, 1.5, True, '60', 10 ** 12):
            self.assertEqual(self.save(value).status_code, 400, value)
        db.session.expire_all()
        self.assertEqual(db.session.get(OutputFeedLogin, self.login.id).ask_after_minutes, 240)

    def test_the_page_carries_it_for_the_form(self):
        self.save(90)
        self.assertIn('data-ask-after="90"', self.client.get('/iptv-output?tab=logins').get_data(as_text=True))

    def test_an_upgrade_starts_every_login_at_four_hours_and_runs_again(self):
        from app.migrations import _m207_still_watching
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.execute('CREATE TABLE output_feed_logins (id INTEGER PRIMARY KEY, username TEXT)')
        conn.execute("INSERT INTO output_feed_logins (username) VALUES ('kim')")
        for _ in range(2):
            _m207_still_watching(conn, conn.cursor())
        self.assertEqual(conn.execute('SELECT ask_after_minutes FROM output_feed_logins').fetchone(), (240,))
