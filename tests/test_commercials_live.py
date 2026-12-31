"""Commercials on live channels (app/commercials/live.py, dev/docs/DESIGN-commercials.md 4.5): which
streams are checked, that the relay never waits for it, every way a check ends, and what is kept.

The detector's process is the real one with a stand-in for the image model, as in
tests/test_commercials.py; what it says of the made-up clip means nothing and is not tested here."""
import json
import os
import signal
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import app.output_feed as feed
from app import db
from app.commercials import image_model, live, service
from app.database import CommercialCheck, EPGEntry, detach_channel_references
from app.proc_utils import OutputClock
from tests.support import clips
from tests.support.player_api import PlayerCase
from tests.test_commercials import HERE, STAND_IN, WAIT, _clip

SPORT = live.Showing(live.WHY_CATEGORY, 'Gulls at Bears', None, None, None)


class LiveCase(PlayerCase):
    def setUp(self):
        super().setUp()
        live.reset_for_tests()
        self.addCleanup(live.reset_for_tests)
        self.addCleanup(service.shutdown)
        code = STAND_IN % (os.path.join(HERE, 'app', 'commercials'), '')
        for patch in (mock.patch.object(service, 'WORKER', [sys.executable, '-c', code]),
                      mock.patch.object(service, 'problem', return_value=None),
                      # The keeper is turned by hand here.
                      mock.patch.object(live, 'ensure_keeper')):
            patch.start()
            self.addCleanup(patch.stop)
        with open(os.path.join(clips.shared('commercials', _clip), 'clip.ts'), 'rb') as fh:
            self.stream = fh.read()
        live._on = True
        self.clock = OutputClock()

    def watch(self, tv=True):
        """A play of Alpha on a shared connection."""
        s = self.tv_play() if tv else self.session(feed.feed_id_of(self.alpha))
        s.ring = feed.Ring(64 * 1024 * 1024, 0.0)
        conn = self.session(s.feed_id)
        conn.ring = feed._FanRing(64 * 1024 * 1024, 0.0)
        conn.internal = True
        with feed._lock:
            feed._sessions.pop(conn.id, None)
            feed._internal[conn.id] = conn
            feed._connections[s.channel_id] = conn
        self.join(s, conn)
        return s, conn

    def join(self, s, conn):
        with feed._lock:
            s.conn = conn
            s.clock.new_source(conn.ring)
            conn.ring.join(s, 0.0)

    def push(self, conn, a=0, b=None, size=188 * 300):
        end = len(self.stream) if b is None else b
        if a == 0:
            self.clock.new_source(conn)
        for i in range(a, end, size):
            chunk = self.stream[i:min(i + size, end)]
            self.clock.feed(chunk, conn)
            conn.ring.append(chunk, time.monotonic(), at=self.clock.end)

    def turn(self, showing=SPORT):
        with mock.patch.object(live, 'showing_on', return_value=showing):
            return live.turn()

    def until(self, what):
        end = time.monotonic() + WAIT
        while not what():
            self.assertLess(time.monotonic(), end, 'nothing came of it in time')
            time.sleep(0.02)

    def checked(self, tv=True):
        """A play whose channel is being checked and has been answered for a while."""
        s, conn = self.watch(tv)
        half = len(self.stream) // 188 // 2 * 188
        self.push(conn, 0, half)
        self.turn()
        check, self.sent = conn.ring.check, half

        def more():
            # A channel keeps sending, and ffmpeg holds its last pictures back until it does.
            if len(check._said) > 3:
                return True
            step = min(self.sent + 188 * 100, len(self.stream) // 188 * 188)
            self.push(conn, self.sent, step)
            self.sent = step
            return False
        self.until(more)
        return s, conn, check

    def finish(self, conn, check):
        """The rest of the clip and the end of it. A clip that only stops leaves its last pictures in
        ffmpeg, a different number of them each run (dev/changelog/2480)."""
        self.push(conn, self.sent)
        check._detector.end_of_stream()
        self.until(lambda: check.over)
        self.assertGreaterEqual(len(check._said), 44)

    def ffmpegs(self):
        import psutil
        worker = service._worker
        return [c for c in psutil.Process(worker.proc.pid).children() if c.status() != psutil.STATUS_ZOMBIE]


class WhichTests(LiveCase):
    def test_a_stream_is_checked_only_with_the_switch_a_tv_and_a_sport(self):
        yes = live.Asked(True, True, SPORT)
        self.assertTrue(live.should_check(yes))
        self.assertTrue(live.should_check(yes._replace(recording_id=4)), 'a recording\'s stream is no different')
        for no in ({'switched_on': False}, {'tv_watching': False}, {'showing': live.Showing('', 'The News')}):
            self.assertFalse(live.should_check(yes._replace(**no)), no)

    def test_another_iptv_player_is_not_a_tv(self):
        _s, conn = self.watch(tv=False)
        self.push(conn, 0, 188 * 3000)
        self.assertEqual(feed.tv_sources(), [])
        self.assertFalse(self.turn())
        self.assertIsNone(conn.ring.check)

    def test_it_is_asked_again_in_a_minute_and_a_yes_is_final(self):
        _s, conn = self.watch()
        self.push(conn, 0, 188 * 3000)
        with mock.patch.object(live, 'showing_on', return_value=live.Showing()) as asked:
            live.turn()
            live.turn()
            self.assertEqual(asked.call_count, 1)
            live._asked = {k: time.monotonic() - 1 for k in live._asked}
            asked.return_value = SPORT
            live.turn()
            self.assertIsNotNone(conn.ring.check)
            asked.return_value = live.Showing('', 'The News')
            conn.ring.check.looked_mono -= 61
            live.turn()
        self.assertFalse(conn.ring.check.over, 'the game ran past its listing')
        self.assertEqual([p[1] for p in conn.ring.check.programs], ['Gulls at Bears', 'The News'])

    def listing(self, **more):
        now = datetime.utcnow()
        db.session.add(EPGEntry(**{'provider_channel_id': self.alpha.provider_channel_id, 'title': 'Gulls at Bears',
                                   'start_time': now - timedelta(hours=1), 'stop_time': now + timedelta(hours=1), **more}))
        db.session.commit()
        return now

    def test_the_guide_says_what_is_on(self):
        now = self.listing(category='News')
        self.assertEqual(live.showing_on(self.alpha.id, None, now)[:2], ('', 'Gulls at Bears'))
        EPGEntry.query.update({'category': 'Sports event'})
        self.assertEqual(live.showing_on(self.alpha.id, None, now).why, live.WHY_CATEGORY)
        self.assertEqual(live.showing_on(self.alpha.id, None, now + timedelta(hours=2)), live.Showing())

    def test_a_guide_with_no_category_says_it_at_the_end_of_the_description(self):
        now = self.listing(category=None)
        for description, want in (('Miami faces Utah. (sports) - 2026-12-30', live.WHY_CATEGORY),
                                  ('Miami faces Utah. (Sports)', live.WHY_CATEGORY),
                                  ('The week in games. (Sports talk) - 2026-12-30', ''),
                                  ('Before the game. (Football) - 2026-12-30', ''),
                                  ('A bar (sports) owner is found dead. (Crime drama) - 2004-02-01', ''), (None, '')):
            EPGEntry.query.update({'description': description})
            self.assertEqual(live.showing_on(self.alpha.id, None, now).why, want, description)

    def test_a_matched_game_counts_while_its_listing_is_on(self):
        from app.database import SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_KIND_GUIDE
        now = self.listing(category='')
        start = EPGEntry.query.one().start_time
        event = SimpleNamespace(id=77)
        for kind, listed_at, window, want in (
                (SPORTS_MATCH_KIND_GUIDE, start, None, live.WHY_GAME),
                (SPORTS_MATCH_KIND_GUIDE, start + timedelta(hours=3), None, ''),
                (SPORTS_MATCH_KIND_CHANNEL_NAME, None, (now - timedelta(hours=1), now + timedelta(hours=1)), live.WHY_GAME),
                (SPORTS_MATCH_KIND_CHANNEL_NAME, None, (now + timedelta(hours=1), now + timedelta(hours=2)), ''),
                (SPORTS_MATCH_KIND_CHANNEL_NAME, None, None, '')):
            with mock.patch('app.sports_match.strong_on_streams', return_value=[(1, kind, None, listed_at, event, 'NHL')]), \
                    mock.patch('app.sports_feed.event_window', return_value=window):
                self.assertEqual(live.showing_on(self.alpha.id, None, now).why, want, (kind, listed_at, window))

    def test_a_sports_channels_game_counts_whatever_the_guide_says(self):
        self.assertEqual(live.showing_on(self.alpha.id, 12, datetime.utcnow()).why, live.WHY_SPORTS_CHANNEL)


class RelayTests(LiveCase):
    def test_it_starts_from_what_is_held_and_every_play_is_sent_the_same_bytes(self):
        s, conn, check = self.checked()
        self.finish(conn, check)
        self.assertEqual(s.ring.size, len(self.stream) // 188 * 188)
        self.assertNotIn(None, check._took[:-1], 'all but the last second, which the clip ends inside')
        self.assertAlmostEqual(check._gaps[0], 2.0, delta=0.05)
        self.assertGreater(len(check._clock), 2)

    def test_a_jump_in_the_stream_does_not_move_the_answers_off_the_picture(self):
        """The relay passes a jump of a few seconds on and the detector's ffmpeg closes it, so the two
        count apart from there unless the check knows."""
        from app.proc_utils import shift_timestamps
        half = len(self.stream) // 188 // 2 * 188
        self.stream = self.stream[:half] + shift_timestamps(self.stream[half:len(self.stream) // 188 * 188], 5.0)
        _s, conn, check = self.checked()
        self.finish(conn, check)
        (_after, length), = check._jumps
        self.assertAlmostEqual(length, 5.0, delta=0.3)
        # Within what the clip's chunks hold, over a second each.
        self.assertAlmostEqual(check._newest_at - check._starts_at, 50.0, delta=1.5)
        self.assertAlmostEqual(check._second_of(check._newest_at), 45.0, delta=1.5)
        self.assertAlmostEqual(check._second_of(check._newest_at - 40), 10.0, delta=1.5)
        self.assertAlmostEqual(check._keyframe, 44.0, delta=0.5, msg='which is how the detector counts it')
        self.assertLess(max(check._gaps), 3.0, 'its ffmpeg closed the jump')
        self.assertEqual(len(json.loads(check.row()['measures'])['jumps']), 1)

    def test_a_connection_holding_more_than_may_wait_gives_the_newest_of_it(self):
        _s, conn = self.watch()
        self.push(conn)
        with mock.patch.object(live, 'START_MAX_BYTES', 188 * 3000):
            self.turn()
        check = conn.ring.check
        self.assertGreater(check._starts_at, 5.0)
        self.assertLess(check._newest_at - check._starts_at, 20.0)

    def test_two_tvs_on_one_channel_are_one_check(self):
        s, conn, check = self.checked()
        second = self.tv_play('play-2')
        second.ring = feed.Ring(64 * 1024 * 1024, 0.0)
        self.join(second, conn)
        self.turn()
        self.assertIs(conn.ring.check, check)
        conn.ring.leave(s)
        self.assertFalse(check.over, 'one is still on it')
        conn.ring.leave(second)
        self.assertEqual(check.ended_why, live.ENDED_LEFT)

    def test_a_detector_that_has_stopped_never_holds_up_the_relay(self):
        s, conn, check = self.checked()
        stopped = [service._worker.proc.pid, *(p.pid for p in self.ffmpegs())]
        for pid in stopped:
            os.kill(pid, signal.SIGSTOP)
        self.addCleanup(lambda: [os.kill(pid, signal.SIGKILL) for pid in stopped])
        self.addCleanup(mock.patch.object(service, 'STOP_SECONDS', 0.2).start)
        s.ring.capacity = s.ring.pressure = 1 << 40
        chunk, slowest, sent = b'\x47' + b'\0' * 187, 0.0, s.ring.total_in
        chunk *= 5000
        for _ in range(130):
            began = time.monotonic()
            conn.ring.append(chunk, began, at=None)
            slowest = max(slowest, time.monotonic() - began)
        self.assertLess(slowest, 0.5)
        self.assertEqual(s.ring.total_in - sent, 130 * len(chunk), 'the TV was sent all of it')
        self.until(lambda: check.over)
        self.assertEqual(check.ended_why, service.ENDED_SLOW)
        self.turn()
        self.assertIs(conn.ring.check, check, 'this source had its turn and is not checked again')
        self.assertEqual(CommercialCheck.query.one().ended_why, service.ENDED_SLOW)

    def test_a_detector_that_dies_ends_the_check_and_not_the_channel(self):
        s, conn, check = self.checked()
        os.kill(service._worker.proc.pid, signal.SIGKILL)
        self.until(lambda: check.over)
        self.assertEqual(check.ended_why, service.ENDED_STOPPED)
        before = s.ring.total_in
        self.push(conn, 0, 188 * 300)
        self.assertGreater(s.ring.total_in, before)

    def test_a_new_source_is_a_new_check_with_nothing_carried_over(self):
        _s, conn, check = self.checked()
        conn.ring.mark()
        self.assertEqual((check.over, check.ended_why), (True, live.ENDED_SOURCE))
        self.assertIsNone(conn.ring.check)
        self.until(lambda: not self.ffmpegs())
        self.clock = OutputClock()
        self.push(conn, 0, 188 * 3000)
        self.turn()
        again = conn.ring.check
        self.assertIsNot(again, check)
        self.assertEqual((again._said, again.over), ([], False))
        self.assertEqual(again._starts_at, conn.ring.window.joiner_chunks(float('inf'))[1])

    def test_a_check_for_a_source_that_has_gone_is_not_started(self):
        _s, conn = self.watch()
        self.push(conn, 0, 188 * 300)
        (source,) = feed.tv_sources()
        conn.ring.mark()
        check = live.LiveCheck({}, source, SPORT)
        self.assertFalse(conn.ring.start_check(check, source.source))
        self.assertIsNone(check._detector)

    def test_every_way_a_channel_ends_ends_its_check_and_its_ffmpeg(self):
        for how, why in ((lambda s, conn: conn.ring.leave(s), live.ENDED_LEFT),
                         (lambda s, conn: conn.ring.leave_all(), live.ENDED_CHANNEL),
                         (lambda s, conn: conn.ring.clear(), live.ENDED_CHANNEL),
                         (lambda s, conn: feed.stop_session(s.id), live.ENDED_LEFT),
                         (lambda s, conn: feed.stop_all(), live.ENDED_LEFT)):
            self.clock = OutputClock()
            s, conn, check = self.checked()
            how(s, conn)
            self.assertTrue(check.over, why)
            self.assertIn(check.ended_why, (why, live.ENDED_CHANNEL))
            self.assertIsNone(conn.ring.check)
            self.until(lambda: not self.ffmpegs())
            self.turn()
            self.assertNotIn(check, live._checks)
            feed.stop_all()
            with feed._lock:
                feed._connections.clear()

    def test_the_switch_going_off_ends_every_check_and_nothing_starts(self):
        _s, conn, check = self.checked()
        live.refresh({'integrations': {'output_feed': {'find_commercials': False}}})
        self.assertEqual((check.ended_why, conn.ring.check), (live.ENDED_OFF, None))
        self.assertFalse(self.turn(), 'written, and nothing left to look after')
        self.assertEqual(CommercialCheck.query.one().ended_why, live.ENDED_OFF)
        live.refresh({'integrations': {'output_feed': {'find_commercials': True}}})
        self.turn()
        self.assertIsNotNone(conn.ring.check)

    def test_the_reaper_wakes_the_keeper_only_for_a_tv_and_only_when_on(self):
        self.watch()
        feed._reap_turn()
        self.assertEqual(live.ensure_keeper.call_count, 1)
        live._on = False
        feed._reap_turn()
        self.assertEqual(live.ensure_keeper.call_count, 1)


class KeptTests(LiveCase):
    def test_a_running_check_is_written_and_then_its_end(self):
        s, conn, check = self.checked()
        check.saved_mono -= 61
        self.turn()
        row = CommercialCheck.query.one()
        self.assertEqual((row.channel_id, row.why, row.ended_at), (self.alpha.id, live.WHY_CATEGORY, None))
        answers = json.loads(row.answers)
        self.assertEqual({len(answers['is']), len(answers['sure']), len(answers['took'])}, {row.seconds})
        self.assertEqual(json.loads(row.programs), [[0, 'Gulls at Bears', None, None, None]])
        (t, cpu, memory, checks), = json.loads(row.measures)['load']['rows']
        self.assertGreater(memory, 20)
        self.assertEqual(checks, 1)
        conn.ring.leave(s)
        self.turn()
        db.session.expire_all()
        row = CommercialCheck.query.one()
        self.assertEqual(row.ended_why, live.ENDED_LEFT)
        self.assertEqual(row.ad_seconds, len(json.loads(row.answers)['is'].replace('s', '')))

    def test_where_a_tvs_picture_is_is_kept_beside_how_far_the_answers_were(self):
        s, conn, check = self.checked()
        body = feed.stream(s)
        next(body)
        s.ring.response_at = check._starts_at + 2.0
        feed.note_player_reading(s, {'position_seconds': 3.0, 'buffered_seconds': 20.0})
        (t, device, picture, answered, buffered, paused), = check._pictures
        self.assertEqual((device, picture, buffered, paused), (self.device_id, 5.0, 20.0, 0))
        self.assertGreater(answered, 3)
        feed.note_player_reading(s, {'fps': 60})
        self.assertEqual(len(check._pictures), 1, 'a TV that does not say where it is')
        del body

    def test_a_channel_deleted_while_it_is_checked_stays_unlinked(self):
        _s, _conn, check = self.checked()
        check.saved_mono -= 61
        self.turn()
        detach_channel_references([self.alpha.id])
        db.session.commit()
        check.saved_mono -= 61
        self.turn()
        db.session.expire_all()
        self.assertEqual((CommercialCheck.query.one().channel_id, CommercialCheck.query.one().channel_name), (None, 'Alpha'))

    def row(self, started, **more):
        db.session.add(CommercialCheck(channel_name='Old', started_at=started, saved_at=started + timedelta(minutes=9),
                                       answers='{}', measures='{}', **more))
        db.session.commit()

    def test_the_start_closes_what_a_stop_left_open_and_drops_what_is_past_its_days(self):
        now = datetime.utcnow()
        self.row(now - timedelta(days=live.KEEP_DAYS + 1))
        self.row(now - timedelta(hours=1))
        live.settle_at_start()
        row = CommercialCheck.query.one()
        self.assertEqual((row.ended_why, row.ended_at), (live.ENDED_RESTART, row.saved_at))

    def test_step_230_makes_the_models_table_and_runs_twice(self):
        import sqlite3
        from app.migrations import _m230_commercial_checks
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        for _ in range(2):
            _m230_commercial_checks(conn, conn.cursor())
        info = conn.execute('PRAGMA table_info(commercial_checks)').fetchall()
        self.assertEqual({(r[1], bool(r[3]), bool(r[5])) for r in info},
                         {(c.name, not c.nullable, c.primary_key) for c in CommercialCheck.__table__.columns})
        self.assertEqual({r[1] for r in conn.execute('PRAGMA index_list(commercial_checks)')},
                         {i.name for i in CommercialCheck.__table__.indexes})


class KeeperTests(PlayerCase):
    def test_the_thread_ends_when_there_is_nothing_left_and_starts_again_when_asked(self):
        live.reset_for_tests()
        self.addCleanup(live.reset_for_tests)
        turns = [True, ValueError('one bad turn'), False]
        with mock.patch.object(live, 'turn', side_effect=turns), mock.patch.object(live, 'TURN_SECONDS', 0.01), \
                self.assertLogs('app.commercials.live', 'ERROR'):
            live.ensure_keeper(self.t.app)
            first = live._keeper
            first.join(5)
        self.assertFalse(first.is_alive())
        done = threading.Event()
        with mock.patch.object(live, 'turn', side_effect=lambda: done.set() or False):
            live.ensure_keeper(self.t.app)
            self.assertTrue(done.wait(5))
            live._keeper.join(5)

    def test_a_missing_image_model_is_fetched_and_a_failure_waits_an_hour(self):
        live.reset_for_tests()
        self.addCleanup(live.reset_for_tests)
        with mock.patch.object(service, 'problem', return_value=image_model.NOT_HERE), \
                mock.patch.object(image_model, 'download', return_value='No.') as fetch:
            self.assertFalse(live._ready(100.0))
            self.assertFalse(live._ready(200.0))
            self.assertEqual(fetch.call_count, 1)
            fetch.return_value = None
            self.assertTrue(live._ready(100.0 + live.DOWNLOAD_AGAIN_SECONDS))


class SwitchTests(PlayerCase):
    PATH = 'integrations.output_feed.find_commercials'

    def setUp(self):
        super().setUp()
        live.reset_for_tests()
        self.addCleanup(live.reset_for_tests)

    def save(self, value):
        return self.client.post('/api/settings/field', json={'path': self.PATH, 'value': value})

    def test_it_is_off_as_shipped(self):
        from app.config import _DEFAULTS
        self.assertIs(_DEFAULTS['integrations']['output_feed']['find_commercials'], False)

    def test_it_goes_on_only_once_the_detector_can_run(self):
        with mock.patch.object(service, 'problem', return_value=image_model.NOT_HERE), \
                mock.patch.object(image_model, 'download', return_value='The internet is out.') as fetch:
            r = self.save(True)
            self.assertEqual((r.status_code, r.get_json()['error']),
                             (400, 'Looking for commercials stays off. The internet is out.'))
            self.assertFalse(live.switched_on())
            self.assertFalse(self._cfg())
            fetch.return_value = None
            self.assertEqual(self.save(True).status_code, 200)
        self.assertTrue(live.switched_on())
        self.assertTrue(self._cfg())
        with mock.patch.object(service, 'problem', side_effect=AssertionError('off needs nothing')):
            self.assertEqual(self.save(False).status_code, 200)
        self.assertFalse(live.switched_on())
        self.assertEqual(self.save('yes').status_code, 400)

    def _cfg(self):
        from app.config import load_config
        return load_config()['integrations']['output_feed']['find_commercials']

    def test_a_restart_goes_by_the_config_and_closes_what_was_open(self):
        from tests.support.app import make_test_app
        with mock.patch.object(live, 'settle_at_start') as settled:
            t = make_test_app(extra_overrides={'integrations': {'output_feed': {'find_commercials': True}}})
            self.addCleanup(t.cleanup)
        self.assertTrue(live.switched_on())
        self.assertEqual(settled.call_count, 1)

    def test_a_problem_that_was_put_right_is_not_still_shown(self):
        live._problem = image_model.NOT_HERE
        live.refresh({'integrations': {'output_feed': {'find_commercials': True}}})
        self.assertNotIn('cannot check', live.status_words())

    def test_the_page_has_the_switch_and_what_it_is_doing(self):
        live._on, live._running = True, 1
        html = self.client.get('/iptv-output?tab=settings').get_data(as_text=True)
        self.assertIn(f'data-setting-path="{self.PATH}"', html)
        self.assertIn('Checking 1 channel now.', html)


if __name__ == '__main__':
    unittest.main()
