"""The provider's "channel offline" clip is kept back from the player, not sent ahead of the
verdict (dev/docs/BUGS.md 2026-12-26: ten minutes of black queued on the TV).

The clip is 600 s of black in about 6 s. The relay knows it for the clip when its ffmpeg exits
cleanly, and until this fix the ring had released all of it by then. Now the bytes of a channel
that arrive the way the clip does are held (proc_utils.arriving_like_placeholder(),
output_feed._judge_arrival(), Ring.hold_source()), the verdict drops them, and the play's clock
goes back to what the player was really sent (OutputClock.rewind()). It is judged for as long as
the channel plays: ffmpeg's own reconnect can be handed the clip hours in (dev/docs/BUGS.md
2026-12-27).
"""
import io
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.mpegts import pes as _pes  # noqa: E402

from tests.support.output_feed import receiver  # noqa: E402
import app.output_feed as feed  # noqa: E402
import app.proc_utils as pu  # noqa: E402


def _program(start, stop):
    """Program as a stream carries it, a timestamp a second, from `start` to `stop` seconds in."""
    steps = [start + i for i in range(int(stop - start) + 1)]
    return b''.join(_pes(1.4 + s) for s in steps)


class ArrivingLikeThePlaceholderTests(unittest.TestCase):
    def test_the_measured_clip_crosses_the_line_half_a_second_in(self):
        # 600 s in 6 s: 100 s of program for every second of wall clock.
        self.assertFalse(pu.arriving_like_placeholder(40.0, 0.4, 10))
        self.assertTrue(pu.arriving_like_placeholder(60.0, 0.6, 10))
        self.assertTrue(pu.arriving_like_placeholder(600.0, 6.0, 10))

    def test_a_real_opening_burst_never_does(self):
        # 13 to 29 s at once, then real time (dev/changelog/942, 997).
        for wall in (0.0, 0.1, 1.0, 30.0, 3600.0):
            self.assertFalse(pu.arriving_like_placeholder(29.0 + wall, wall, 10), wall)

    def test_a_bigger_burst_falls_back_under_the_line_as_real_time_catches_up(self):
        self.assertTrue(pu.arriving_like_placeholder(100.0 + 1.0, 1.0, 10))
        self.assertFalse(pu.arriving_like_placeholder(100.0 + 7.0, 7.0, 10))

    def test_unmeasured_or_switched_off_is_never_the_clip(self):
        self.assertFalse(pu.arriving_like_placeholder(None, 1.0, 10))
        self.assertFalse(pu.arriving_like_placeholder(600.0, None, 10))
        self.assertFalse(pu.arriving_like_placeholder(600.0, 6.0, 0))
        self.assertFalse(pu.arriving_like_placeholder(0.0, 6.0, 10))


class RingHoldTests(unittest.TestCase):
    def test_a_held_source_is_not_released_and_the_one_before_it_still_is(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=0)
        ring.append(b'old')
        ring.mark()
        ring.hold_source(True)
        ring.append(b'clip')
        self.assertEqual(ring.take(timeout=0.05), b'old')
        self.assertIs(ring.take(timeout=0.05), feed.SOURCE_MARK)
        self.assertIsNone(ring.take(timeout=0.1), 'the held source went out')
        self.assertEqual(ring.untaken_age(time.monotonic() + 60), 0.0,
                         'a held chunk read as a player that stopped reading')
        ring.hold_source(False)
        self.assertEqual(ring.take(timeout=0.05), b'clip')

    def test_the_hold_gives_way_to_a_full_ring_as_the_reserve_does(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=0)
        ring.hold_source(True)
        for i in range(7):
            ring.append(bytes([i]) * feed.READ_CHUNK)
        self.assertEqual(ring.take(timeout=0.05), b'\x00' * feed.READ_CHUNK)
        self.assertEqual(ring.released_early, feed.READ_CHUNK)
        self.assertIsNone(ring.take(timeout=0.05), 'back at the pressure mark the hold stands')

    def test_the_next_source_is_not_held_by_the_last_ones_hold(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=0)
        ring.hold_source(True)
        ring.append(b'held')
        ring.mark()
        ring.append(b'next')
        self.assertEqual(ring.take(timeout=0.05), b'held')

    def test_clear_says_how_far_the_player_was_sent_of_the_source_playing(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=0)
        ring.append(b'a', at=50.0)
        self.assertEqual(ring.take(timeout=0.05), b'a')
        ring.mark()
        ring.take(timeout=0.05)
        ring.hold_source(True)
        ring.append(b'clip', at=650.0)
        self.assertIsNone(ring.clear(), 'nothing of the source playing was taken')
        self.assertFalse(ring.holding_source)
        ring.append(b'b', at=51.0)
        ring.take(timeout=0.05)
        self.assertEqual(ring.clear(), 51.0)


class RingDropHeldTests(unittest.TestCase):
    def test_only_the_held_source_is_dropped_and_what_was_sent_of_it_is_said(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=0)
        ring.append(b'old', at=10.0)
        ring.mark()
        ring.append(b'first', at=12.0)
        self.assertEqual(ring.take(timeout=0.05), b'old')
        self.assertIs(ring.take(timeout=0.05), feed.SOURCE_MARK)
        self.assertEqual(ring.take(timeout=0.05), b'first')
        ring.hold_source(True)
        ring.append(b'clipclip', at=600.0)
        self.assertEqual(ring.drop_held(), (8, 12.0))
        self.assertEqual(ring.size, 0)
        self.assertFalse(ring.holding_source)
        self.assertEqual(ring.drop_held(), (0, None))

    def test_what_came_before_the_held_source_stays(self):
        ring = feed.Ring(capacity=feed.READ_CHUNK * 8, reserve=5.0)
        ring.append(b'old', at=10.0)
        ring.mark()
        ring.hold_source(True)
        ring.append(b'clip', at=600.0)
        self.assertEqual(ring.drop_held(), (4, None))
        self.assertEqual(ring.size, 3)


class ClockRewindTests(unittest.TestCase):
    def test_a_source_counts_its_own_program_and_a_dropped_one_is_taken_back(self):
        clock = pu.OutputClock()
        first, clip = object(), object()
        clock.new_source(first)
        clock.feed(_pes(1.4) + _pes(31.4), first)
        self.assertAlmostEqual(clock.source_seconds(), 30.0, places=3)
        clock.new_source(clip)
        self.assertIsNone(clock.source_seconds())
        clock.feed(_pes(31.9) + _pes(631.9), clip)
        self.assertAlmostEqual(clock.source_seconds(), 600.0, places=3)
        self.assertAlmostEqual(clock.end, 631.9, places=3)
        clock.rewind()
        self.assertAlmostEqual(clock.end, 31.4, places=3, msg='the next source would start ten '
                               'minutes of timestamps ahead of the player')
        clock.feed(_pes(700.0), clip)
        self.assertAlmostEqual(clock.end, 31.4, places=3, msg='a dropped source moved the clock')

    def test_a_source_partly_sent_is_taken_back_to_what_went_out(self):
        clock = pu.OutputClock()
        src = object()
        clock.new_source(src)
        clock.feed(_program(0, 600), src)
        clock.rewind(46.0)
        self.assertAlmostEqual(clock.end, 46.0, places=3)


class JudgeArrivalTests(unittest.TestCase):
    """The hold over a session built by hand: the reader's append, the reaper's turn, the
    verdict, and the play leaving a held source."""

    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.reset_for_tests)

    def _session(self, proc=None, ring=None):
        proc = proc or mock.Mock()
        if isinstance(proc, mock.Mock):
            proc.poll.return_value = None
        session = feed.RelaySession(
            id='hold1', feed_id=2, label='channel 1 (One)', client='10.0.0.2', group_id=None,
            channel_id=1, channel_name='One', account_id=1,
            ring=ring or feed.Ring(64 * 1024 * 1024, 1.0), started_mono=time.monotonic(), proc=proc)
        session.placeholder_ratio = 10.0
        receiver(session)._judged_proc = proc
        session.state = feed.STATE_STREAMING
        session.launched_mono = time.monotonic() - 6.0
        session.last_data_mono = time.monotonic()
        session.clock.new_source(proc)
        with feed._lock:
            feed._sessions[session.id] = session
        return session

    def _arrive(self, session, seconds, now):
        """The stream has now sent `seconds` of program, the last of it at `now`."""
        source = receiver(session)
        so_far = getattr(self, '_sent', 0.0)
        self._sent = seconds
        kept = session.ring.total_in
        feed._take_chunk(session, source.proc, _program(so_far, seconds), now)
        return session.ring.total_in > kept

    def _died(self, session):
        calls = []
        with mock.patch.object(feed, '_member_died',
                               side_effect=lambda s, reason, detail: calls.append((reason, detail))):
            feed._check(session)
        return calls

    def _spool(self, session, text):
        receiver(session).stderr_path = os.path.join(self.t._tmpdir, 'relay-hold1.stderr')
        with open(receiver(session).stderr_path, 'w') as fh:
            fh.write(text)

    CLIP_PROGRESS = ('frame=18000 fps=3000 q=-1.0 size=14133kB time=00:10:00.00 '
                     'bitrate=192.9kbits/s speed=100x\n')

    def test_the_clip_is_held_then_dropped_and_the_clock_goes_back(self):
        session = self._session()
        t0 = time.monotonic() - 6.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 600.0, t0 + 0.5)
        self.assertTrue(session.ring.holding_source)
        self.assertIsNone(session.ring.take(timeout=0.05), 'the clip went to the player')
        receiver(session).proc.poll.return_value = 0
        self._spool(session, self.CLIP_PROGRESS)
        held = session.ring.size
        self.assertEqual([c[0] for c in self._died(session)], [feed.REASON_PLACEHOLDER])
        self.assertEqual(session.ring.size, 0)
        self.assertEqual(session.clip_bytes_kept_back, held)
        self.assertEqual(session.clock.end, 0.0, 'the next channel would start after the clip')
        self.assertEqual(session.clock.resume_at(), 0.0)

    def test_the_tail_its_reader_is_still_draining_is_never_queued(self):
        """The verdict comes when the ffmpeg has exited, which can be before its reader has
        emptied the pipe. A chunk that arrives after the ring was cleared would be held
        again and then let out at the next channel's mark."""
        session = self._session()
        t0 = time.monotonic() - 6.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 600.0, t0 + 0.5)
        receiver(session).proc.poll.return_value = 0
        self._spool(session, self.CLIP_PROGRESS)
        self._died(session)
        self.assertFalse(self._arrive(session, 640.0, t0 + 6.1), 'the tail was queued')
        self.assertEqual(session.ring.size, 0)
        self.assertFalse(session.ring.holding_source)

    def test_a_held_clip_behind_a_slow_connect_is_still_the_clip(self):
        """The verdict counts wall clock from the launch and the hold from the first byte: a
        connect that took a minute made 600 s of program look like 9 times real time."""
        session = self._session()
        session.launched_mono = time.monotonic() - 66.0
        t0 = time.monotonic() - 6.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 600.0, t0 + 0.5)
        receiver(session).proc.poll.return_value = 0
        self._spool(session, self.CLIP_PROGRESS)
        calls = self._died(session)
        self.assertEqual([c[0] for c in calls], [feed.REASON_PLACEHOLDER], calls)
        self.assertIn('600.0s of video arrived in 6.', calls[0][1])

    def test_a_clip_with_no_progress_line_is_still_judged_from_its_own_timestamps(self):
        session = self._session()
        t0 = time.monotonic() - 6.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 600.0, t0 + 0.5)
        receiver(session).proc.poll.return_value = 0
        receiver(session).stderr_path = os.path.join(self.t._tmpdir, 'no-such-spool.stderr')
        self.assertEqual([c[0] for c in self._died(session)], [feed.REASON_PLACEHOLDER])

    def test_a_held_source_the_play_leaves_any_other_way_is_dropped_not_sent(self):
        """An exit with an error, or a stall, is no clip verdict. What was held still must not
        go out ahead of the next channel."""
        session = self._session()
        session.ring.append(b'earlier', at=1.0)
        session.ring.take(timeout=1.5)
        t0 = time.monotonic() - 6.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 600.0, t0 + 0.5)
        held = session.ring.size
        self.assertTrue(session.ring.holding_source)
        with self.assertLogs('app.output_feed', 'WARNING') as logs:
            reader = feed._adopt(session, mock.Mock(stdout=io.BytesIO(b'')), account_id=1)
        reader.join(5)
        self.assertIn('was still held back', logs.output[0])
        self.assertEqual(session.ring.size, 0)
        self.assertEqual(session.clip_bytes_kept_back, held)
        self.assertFalse(session.ring.holding_source)
        self.assertEqual(session.clock.end, 1.0, 'back to the last timestamp that went out')

    def test_a_real_feed_that_opened_big_is_let_go_when_real_time_catches_up(self):
        session = self._session()
        t0 = time.monotonic() - 20.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 100.0, t0 + 0.2)
        self.assertTrue(session.ring.holding_source)
        size = session.ring.size
        self._arrive(session, 107.0, t0 + 7.2)
        self.assertFalse(session.ring.holding_source)
        self.assertGreater(session.ring.size, size, 'the hold dropped what it held')
        self.assertIsNotNone(session.ring.take(timeout=0.05))

    def test_the_reaper_lets_a_quiet_feed_go_by_the_clock_alone(self):
        session = self._session()
        t0 = time.monotonic() - 20.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 100.0, t0 + 0.2)
        self.assertTrue(session.ring.holding_source)
        self.assertEqual(self._died(session), [])
        self.assertFalse(session.ring.holding_source, 'real time had caught up 20 s on')

    def test_an_ordinary_opening_burst_is_never_held(self):
        session = self._session()
        t0 = time.monotonic() - 5.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 29.0, t0 + 0.1)
        self.assertFalse(session.ring.holding_source)

    def test_a_step_in_the_timestamps_after_the_opening_is_not_read_as_the_clip(self):
        session = self._session()
        t0 = time.monotonic() - 120.0
        self._arrive(session, 0.0, t0)
        for second in (20.0, 40.0, 60.0):
            self._arrive(session, second, t0 + second)
        for ahead in (3700.0, 3700.04, 90000.0):
            feed._take_chunk(session, session.proc, _pes(ahead), t0 + 60.1)
        self.assertIs(session._judged_proc, session.proc, 'it is watched to its end')
        self.assertFalse(session.ring.holding_source)

    def test_a_hold_does_not_outlast_its_longest(self):
        session = self._session()
        t0 = time.monotonic() - 200.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 3600.0, t0 + 1.0)
        self.assertTrue(session.ring.holding_source)
        over = t0 + 1.0 + feed.HOLD_MAX_SECONDS + 2
        with self.assertLogs('app.output_feed', 'INFO') as logs:
            self._arrive(session, 3602.0, over)
        self.assertFalse(session.ring.holding_source)
        self.assertIn('without ending as the offline clip does', logs.output[0])
        self._arrive(session, 3604.0, over + 1)
        self.assertFalse(session.ring.holding_source, 'the same burst was held a second time')
        self._arrive(session, 3604.0, over + 400)
        self._arrive(session, 4204.0, over + 401)
        self.assertTrue(session.ring.holding_source, 'a later clip is still caught')

    # ── The clip hours in (dev/docs/BUGS.md 2026-12-27) ─────────────────────────────────

    def _two_hours_then_the_clip(self, session):
        """Real time for two hours, half a minute of nothing, and then the clip on the same
        ffmpeg, in half-second pieces over six seconds. When it began."""
        t0 = time.monotonic() - 7266.0
        session.launched_mono = t0
        for minute in range(121):
            for second in (0, 30):
                self._arrive(session, minute * 60.0 + second, t0 + minute * 60.0 + second)
            while session.ring.take(timeout=0) is not None:
                pass
        clip = t0 + 7260.0
        self._arrive(session, 7231.0, t0 + 7231.0)
        for i in range(1, 13):
            self._arrive(session, 7231.0 + 50.0 * i, clip + 0.5 * i - 0.5)
        return clip

    def test_a_clip_two_hours_in_is_held_from_its_first_byte_and_left(self):
        session = self._session(ring=feed.Ring(64 * 1024 * 1024, 3600.0))
        self._two_hours_then_the_clip(session)
        self.assertTrue(session.ring.holding_source)
        # Neither released by a reserve of an hour nor held: the last of the game.
        before = len(_program(7230, 7231))
        receiver(session).proc.poll.return_value = 0
        self._spool(session, 'frame=450000 fps=60 q=-1.0 size=1kB time=02:10:31.00 '
                             'bitrate=1.0kbits/s speed=1.08x\n')
        size = session.ring.size
        calls = self._died(session)
        self.assertEqual([c[0] for c in calls], [feed.REASON_PLACEHOLDER], calls)
        self.assertIn('600.0s of video', calls[0][1])
        self.assertGreaterEqual(session.ring.size, before, 'the game ahead of the clip was dropped')
        self.assertEqual(session.clip_bytes_kept_back, size - session.ring.size)
        self.assertGreater(session.clip_bytes_kept_back, 188 * 590)
        self.assertAlmostEqual(session.clock.end, 7232.4, delta=0.01,
                               msg='the next channel carries on from the game')

    def test_a_reconnects_replayed_buffer_mid_play_is_not_held(self):
        session = self._session()
        t0 = time.monotonic() - 400.0
        self._arrive(session, 0.0, t0)
        self._arrive(session, 300.0, t0 + 300.0)
        self._arrive(session, 329.0, t0 + 330.0)
        self.assertFalse(session.ring.holding_source)

    def test_a_judge_for_an_ffmpeg_the_play_has_left_changes_nothing(self):
        session = self._session()
        old = receiver(session).proc
        reader = feed._adopt(session, mock.Mock(stdout=io.BytesIO(b'')), account_id=1)
        reader.join(5)
        feed._judge_arrival(session, old, time.monotonic())
        self.assertFalse(session.ring.holding_source)


class SharedConnectionHoldTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-27: what a hold on a shared connection leaves each play's timestamps at."""

    def rig(self, reserve):
        def session(sid, ring, **kw):
            return feed.RelaySession(id=sid, feed_id=2, label='x', client='', group_id=None, channel_id=1,
                                     channel_name='One', account_id=1, ring=ring, placeholder_ratio=10.0,
                                     started_mono=time.monotonic(), **kw)
        conn = session('c', feed._FanRing(64 * 1024 * 1024, reserve), internal=True)
        play = session('v', feed.Ring(64 * 1024 * 1024, reserve))
        source = object()
        conn.clock.new_source(source)
        conn._judged_proc = conn.proc = source
        play.conn = conn
        play.ring.mark()
        play.clock.new_source(conn.ring)
        conn.ring.join(play, 0)
        began = time.monotonic() - 100
        for second in range(60):
            feed._take_chunk(conn, source, _pes(1.4 + second), began + second)
        self.take_all(play)
        return conn, play, source

    def take_all(self, play):
        while play.ring.take(timeout=0) is not None:
            pass

    def clip(self, conn, source, play=None):
        for second in range(600):
            feed._take_chunk(conn, source, _pes(61.4 + second), time.monotonic())
            if play is not None:
                self.take_all(play)
        self.assertTrue(conn.ring.holding_source)

    def test_the_connection_and_its_plays_carry_on_from_what_was_sent(self):
        conn, play, source = self.rig(3.0)
        self.clip(conn, source)
        with feed._lock:
            feed._drop_held_locked(conn)
        self.assertAlmostEqual(conn.clock.end, 60.4, delta=0.1)
        self.assertAlmostEqual(play.clock.end, 60.4, delta=0.1)
        after = object()
        conn.ring.mark()
        conn.clock.new_source(after)
        for second in range(30):
            feed._take_chunk(conn, after, _pes(61.0 + second), time.monotonic())
        self.assertAlmostEqual(play.clock.end, conn.clock.end, delta=0.1, msg='the play stopped reading the time')

    def test_it_never_goes_back_past_what_a_play_on_no_reserve_was_sent(self):
        conn, play, source = self.rig(0.0)
        self.clip(conn, source, play)
        sent = play.ring._taken[1]
        self.assertGreater(sent, 61.0)
        with feed._lock:
            feed._drop_held_locked(conn)
        self.assertGreaterEqual(conn.clock.end, sent)

    def test_a_play_that_leaves_takes_none_of_the_held_time_with_it(self):
        conn, play, source = self.rig(3.0)
        self.clip(conn, source)
        with feed._lock:
            feed._detach_locked(play)
        self.assertAlmostEqual(play.clock.end, 60.4, delta=0.1)
        self.assertFalse(play.ring.holding_source)


class AdoptAndReadTests(unittest.TestCase):
    """_adopt() and the reader thread themselves: which sources are judged, and that the
    reader judges a chunk before it queues it."""

    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.reset_for_tests)

    def _session(self, ring):
        session = feed.RelaySession(
            id='adopt1', feed_id=2, label='channel 1 (One)', client='10.0.0.2', group_id=None,
            channel_id=1, channel_name='One', account_id=1, ring=ring,
            started_mono=time.monotonic())
        session.placeholder_ratio = 10.0
        with feed._lock:
            feed._sessions[session.id] = session
        return session

    def _adopt(self, session, data=b'', account_id=1):
        proc = mock.Mock(stdout=io.BytesIO(data))
        reader = feed._adopt(session, proc, account_id=account_id)
        reader.join(5)
        return proc

    def test_a_providers_channel_is_judged_and_channelbins_own_picture_is_not(self):
        session = self._session(feed.Ring(64 * 1024 * 1024, 1.0))
        proc = self._adopt(session, account_id=7)
        self.assertIs(receiver(session)._judged_proc, proc)
        self._adopt(session, account_id=None)
        self.assertIsNone(receiver(session)._judged_proc)

    def test_a_picture_in_picture_pictures_own_buffer_is_not_judged(self):
        from app import pip_engine
        session = self._session(pip_engine.PictureBuffer())
        self._adopt(session, data=_program(0, 600), account_id=7)
        self.assertIsNone(receiver(session)._judged_proc)
        self.assertGreater(session.ring.size, 0, 'its bytes still reach its buffer')

    def test_the_reader_holds_a_clip_before_a_response_can_take_it(self):
        session = self._session(feed.Ring(64 * 1024 * 1024, 0))
        self._adopt(session, data=_program(0, 600), account_id=7)
        self.assertTrue(session.ring.holding_source, 'the reader queued the clip unjudged')
        self.assertIs(session.ring.take(timeout=0.05), feed.SOURCE_MARK)
        self.assertIsNone(session.ring.take(timeout=0.05), 'on a reserve of 0 the clip went out')

    def test_an_ordinary_channel_goes_straight_through_the_reader(self):
        session = self._session(feed.Ring(64 * 1024 * 1024, 0))
        self._adopt(session, data=_program(0, 20), account_id=7)
        self.assertFalse(session.ring.holding_source)
        self.assertIs(session.ring.take(timeout=0.05), feed.SOURCE_MARK)
        self.assertIsNotNone(session.ring.take(timeout=0.05))


if __name__ == '__main__':
    unittest.main()
