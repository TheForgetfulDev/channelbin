"""Pause and rewind of live TV (dev/docs/DESIGN-own-player.md 16, dev/changelog/2453): the
minutes a connection keeps in a folder (app/rewind.py), a play's place in them, and what a TV
asks through the player API."""
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.support import clips
from tests.support.player_api import PlayerCase

import app.output_feed as feed
from app import db, rewind
from app.database import OutputFeedLogin
from app.proc_utils import TS_PACKET, OutputClock, first_timestamp, shift_timestamps, ts_join_points

_HAVE_FFMPEG = shutil.which('ffmpeg') is not None


def _wait(test, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return True
        time.sleep(0.01)
    return bool(test())


def _build(d):
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=30',
         '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '12',
         '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '30', '-bf', '2', '-pix_fmt', 'yuv420p',
         '-c:a', 'aac', '-f', 'mpegts', os.path.join(d, 'a.ts')],
        check=True, timeout=120)


class _Folder(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='cb-test-rewind-')
        self.addCleanup(shutil.rmtree, self.root, True)
        self.stretches = []
        self.addCleanup(lambda: [s.close() for s in self.stretches])

    def stretch(self, keep=60.0):
        s = rewind.Stretch(self.root, keep, label='"Alpha"')
        self.stretches.append(s)
        return s

    def written(self, s):
        return _wait(lambda: s._pending == 0 and s.dir)

    def folders(self):
        return [n for n in os.listdir(self.root) if n.startswith(rewind.FOLDER_PREFIX)]


class StretchTests(_Folder):
    def test_what_is_kept_reads_back_the_same_from_memory_and_from_its_file(self):
        s = self.stretch()
        chunks = [bytes([n]) * 1000 for n in range(40)]
        now = time.monotonic()
        files = {}
        for n, data in enumerate(chunks):
            s.append(data, now + n * 0.01, at=float(n), points=((), ()))
        self.assertTrue(self.written(s))
        self.assertTrue(all(e.data is None for e in s._index), 'none of it is held in memory once written')
        self.assertEqual([s.read(n, 0, files)[0] for n in range(40)], chunks)
        self.assertEqual(s.read(7, 0, files)[1:], (now + 0.07, 7.0))
        self.assertIsNone(s.read(40, 0, files), 'not arrived yet')
        self.assertEqual(len(files), 1)
        for fh in files.values():
            fh.close()
        self.assertEqual(len(os.listdir(s.dir)), 1)

    def test_the_oldest_file_goes_once_nothing_in_it_is_kept(self):
        s = self.stretch(keep=5.0)
        now = time.monotonic()
        with mock.patch.object(rewind, 'KEEP_MARGIN_SECONDS', 0.0):
            for n in range(60):      # a chunk a second for a minute: six files
                s.append(b'x' * 188, now + n, at=None, points=((), ()))
                if n % 10 == 9:
                    self.assertTrue(self.written(s))
            s.append(b'x' * 188, now + 60, at=None, points=((), ()))
            self.assertTrue(self.written(s))
        self.assertTrue(_wait(lambda: len(os.listdir(s.dir)) <= 2), os.listdir(s.dir))
        self.assertIs(s.read(0, 0, {}), rewind.Stretch.GONE)
        self.assertFalse(s.held(0, 0))
        self.assertTrue(s.held(60, 0))

    def test_a_new_source_keeps_nothing_of_the_one_before(self):
        s = self.stretch()
        now = time.monotonic()
        s.append(b'a' * 188, now, at=1.0, points=((), ()))
        self.assertTrue(self.written(s))
        s.mark()
        self.assertIs(s.read(0, 0, {}), rewind.Stretch.GONE, 'a place in the old source is gone')
        s.append(b'b' * 188, now + 1, at=2.0, points=((), ()))
        self.assertTrue(self.written(s))
        files = {}
        self.assertEqual(s.read(1, 1, files)[0], b'b' * 188)
        for fh in files.values():
            fh.close()
        self.assertTrue(_wait(lambda: len(os.listdir(s.dir)) == 1))

    def test_closing_removes_the_folder(self):
        s = self.stretch()
        s.append(b'a' * 188, time.monotonic(), at=None, points=((), ()))
        self.assertTrue(self.written(s))
        self.assertEqual(len(self.folders()), 1)
        s.close()
        self.assertTrue(_wait(lambda: not self.folders()))
        self.assertIs(s.read(0, 0, {}), rewind.Stretch.GONE)

    def test_a_folder_that_cannot_be_used_is_said_and_nothing_is_kept(self):
        s = rewind.Stretch(os.path.join(self.root, 'not-there'), 60.0)
        self.stretches.append(s)
        self.assertTrue(_wait(lambda: s.failed))
        self.assertIn('could not be used', s.failed)
        s.append(b'a' * 188, time.monotonic(), at=None, points=((), ()))
        self.assertEqual((len(s._index), s._pending), (0, 0))
        self.assertFalse(s.usable)

    def test_a_folder_too_small_for_the_length_is_said_with_both_sizes(self):
        usage = SimpleNamespace(free=64 * 1024 * 1024)
        with mock.patch.object(rewind.shutil, 'disk_usage', return_value=usage):
            s = self.stretch(keep=300.0)
            self.assertTrue(_wait(lambda: s.failed))
        self.assertIn('64.0 MB free', s.failed)
        self.assertIn('needs about', s.failed)
        self.assertTrue(_wait(lambda: not self.folders()), 'and its folder is not left behind')

    def test_a_folder_that_fills_up_ends_it_and_the_folder_goes(self):
        s = self.stretch()
        s.append(b'a' * 188, time.monotonic(), at=None, points=((), ()))
        self.assertTrue(self.written(s))
        with mock.patch.object(rewind.shutil, 'disk_usage', return_value=SimpleNamespace(free=1024)):
            s.append(b'a' * 188, time.monotonic() + 2 * rewind.PIECE_SECONDS, at=None, points=((), ()))
            self.assertTrue(_wait(lambda: s.failed))
        self.assertEqual(s.failed, rewind.FAILED_FULL)
        self.assertTrue(_wait(lambda: not self.folders()))

    def test_the_connection_never_waits_and_a_folder_that_cannot_keep_up_is_given_up(self):
        stuck = threading.Event()
        self.addCleanup(stuck.set)
        real = rewind.shutil.disk_usage

        def slow(path):
            stuck.wait(10)
            return real(path)
        with mock.patch.object(rewind.shutil, 'disk_usage', side_effect=slow), \
                mock.patch.object(rewind, 'PENDING_MAX_BYTES', 10_000):
            s = self.stretch()
            began = time.monotonic()
            for n in range(20):
                s.append(b'a' * 1000, began + n * 0.01, at=None, points=((), ()))
            took = time.monotonic() - began
            self.assertLess(took, 1.0, 'append returned while the folder was not answering')
            self.assertEqual(s.failed, rewind.FAILED_SLOW)
            self.assertEqual(s._pending, 0, 'and what was waiting is let go')
            stuck.set()
            self.assertTrue(_wait(lambda: not self.folders()))

    def test_a_skip_starts_at_the_table_before_the_newest_keyframe_old_enough(self):
        s = self.stretch()
        now = 1000.0
        # A chunk a second; a table at 0 and a keyframe at 188 in every fifth one.
        for n in range(30):
            s.append(b'x' * 376, now, at=float(n), points=((0,), (188,)) if n % 5 == 0 else ((), ()))
        # Every chunk arrived at once, as a provider's opening burst does: places go by the
        # stream's own timestamps, where chunk n covers n - 1 to n.
        self.assertEqual(s.newest_at(), 29.0)
        self.assertEqual(s.back_seconds(), 29.0)
        self.assertEqual(s.start_point(17.0), (15, 0, 14.0), 'the newest keyframe at or before 17 starts at 14')
        self.assertEqual(s.start_point(14.0)[0], 15)
        self.assertEqual(s.start_point(13.9)[0], 10)
        self.assertEqual(s.start_point(-500.0)[0], 0, 'further back than is kept: the oldest keyframe')
        self.assertEqual(s.start_point(500.0)[0], 25)

    def test_with_no_keyframe_kept_there_is_nowhere_to_start(self):
        s = self.stretch()
        s.append(b'x' * 188, 1000.0, at=None, points=((), ()))
        self.assertIsNone(s.start_point(1.0))


class SweepTests(_Folder):
    def test_what_a_dead_process_or_this_one_left_goes_and_a_running_ones_stays(self):
        dead = subprocess.Popen(['true'])
        dead.wait()
        names = {'dead': f'{rewind.FOLDER_PREFIX}{dead.pid}-abc', 'mine': f'{rewind.FOLDER_PREFIX}{os.getpid()}-abc',
                 'running': f'{rewind.FOLDER_PREFIX}{os.getppid()}-abc', 'other': 'something-else'}
        for name in names.values():
            os.mkdir(os.path.join(self.root, name))
            with open(os.path.join(self.root, name, '1.ts'), 'wb') as fh:
                fh.write(b'x')
        self.assertEqual(rewind.sweep(self.root), 2)
        self.assertEqual(sorted(os.listdir(self.root)), sorted([names['running'], names['other']]))

    def test_the_start_sweeps_once_whether_or_not_it_is_switched_on(self):
        left = os.path.join(self.root, f'{rewind.FOLDER_PREFIX}{os.getpid()}-abc')
        os.mkdir(left)
        feed._rewind_swept = False
        self.addCleanup(setattr, feed, '_rewind_swept', False)
        cfg = {'integrations': {'output_feed': {'rewind': False, 'rewind_dir': self.root}}}
        feed.sweep_rewind(cfg)
        self.assertFalse(os.path.isdir(left), 'switched off now, it may have been on when ChannelBin went down')
        os.mkdir(left)
        feed.sweep_rewind(cfg)
        self.assertTrue(os.path.isdir(left), 'once: a second look would take a running stretch\'s folder')


@unittest.skipUnless(_HAVE_FFMPEG, 'ffmpeg not available')
class FanTests(_Folder):
    """A connection's ring with a play that pauses, skips and goes back to live."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(clips.shared('rewind', _build), 'a.ts'), 'rb') as fh:
            data = fh.read()
        cls.data = data[:len(data) - len(data) % TS_PACKET]
        cls.half = (len(cls.data) // 2) // TS_PACKET * TS_PACKET

    def fan(self):
        fan = feed._FanRing(8 * 1024 * 1024, 0.0)
        fan.mark()
        self.addCleanup(fan.clear)
        clock = OutputClock()
        clock.new_source(self)
        return fan, clock

    def push(self, fan, clock, start, stop, now=None, step=0.01, size=8 * TS_PACKET):
        now = time.monotonic() - 60.0 if now is None else now
        for n, i in enumerate(range(start, stop, size)):
            piece = self.data[i:min(i + size, stop)]
            clock.feed(piece, self)
            fan.append(piece, now + n * step, at=clock.end)
        return now + ((stop - start) // size) * step

    def viewer(self, fan, on=True):
        v = SimpleNamespace(device_id=1, ring=feed.Ring(64 * 1024 * 1024, 0.0), clock=OutputClock(), _shifts={},
                            _behind=None, paused=False, conn=None, rewind_note='', rewind_detail='', rewind_turns=0, rewind_on=on, rewind_root=self.root,
                            rewind_keep=600.0, channel_name='Alpha', live=True, _finishing=False)
        v.clock.new_source(fan)
        fan.join(v, 0.0)
        return v

    def taken(self, viewer, reader=None):
        out = []
        while True:
            chunk = viewer.ring.take(0.0, reader=reader)
            if chunk is None:
                return b''.join(out)
            if chunk is not feed.SOURCE_MARK:
                out.append(chunk)

    def drained(self, viewer, want, reader=None, seconds=10.0):
        """What the play is sent, read until `want` bytes have come or the time runs out."""
        got = b''
        end = time.monotonic() + seconds
        while len(got) < want and time.monotonic() < end:
            more = self.taken(viewer, reader)
            got += more
            if not more:
                time.sleep(0.01)
        return got

    def test_the_stream_is_kept_only_while_a_play_that_can_pause_is_on_it(self):
        fan, clock = self.fan()
        plain = self.viewer(fan, on=False)
        self.assertIsNone(fan.stretch, 'an IPTV player alone: nothing is written')
        tv = self.viewer(fan)
        self.assertIsNotNone(fan.stretch)
        self.push(fan, clock, 0, self.half)
        self.assertTrue(_wait(lambda: self.folders()))
        fan.leave(tv)
        self.assertIsNone(fan.stretch)
        self.assertEqual(tv.rewind_turns, 0, 'a play at live that leaves is told nothing')
        self.assertTrue(_wait(lambda: not self.folders()), 'the folder goes with the last TV that could use it')
        self.assertEqual(self.taken(plain), self.data[:self.half], 'and the other play never noticed')

    def test_a_connection_that_ends_lets_go_of_what_it_kept(self):
        fan, clock = self.fan()
        self.viewer(fan)
        self.push(fan, clock, 0, self.half)
        self.assertTrue(_wait(lambda: self.folders()))
        fan.clear()
        self.assertIsNone(fan.stretch)
        self.assertTrue(_wait(lambda: not self.folders()))

    def test_everyone_leaving_at_once_lets_go_too(self):
        fan, clock = self.fan()
        tv = self.viewer(fan)
        self.push(fan, clock, 0, self.half)
        self.assertTrue(fan.go_behind(tv))
        follower = tv._behind
        self.assertEqual(fan.leave_all(), [tv])
        self.assertEqual((tv.rewind_note, tv.rewind_turns), (feed.REWIND_SWITCHED, 1),
                         'a play taken off what it was behind on is told it is at live')
        self.assertIsNone(tv._behind)
        self.assertTrue(follower._stop.is_set())
        self.assertTrue(_wait(lambda: not self.folders()))

    def test_a_paused_play_is_sent_every_byte_once_and_holds_only_a_little_while_it_reads_nothing(self):
        fan, clock = self.fan()
        tv, other = self.viewer(fan), self.viewer(fan, on=False)
        self.push(fan, clock, 0, self.half)
        got = self.taken(tv)
        self.assertTrue(fan.go_behind(tv))
        with mock.patch.object(rewind, 'FEED_LOW_WATER_BYTES', 64 * 1024):
            self.push(fan, clock, self.half, len(self.data))
            self.assertEqual(self.taken(other), self.data, 'the play at live is sent as ever')
            self.assertTrue(_wait(lambda: tv.ring.size >= 64 * 1024))
            time.sleep(0.2)
            self.assertLess(tv.ring.size, 64 * 1024 + 8 * TS_PACKET + 1,
                            'what it does not take waits in the folder, not in its buffer')
            self.assertEqual((tv.ring.dropped, tv.ring.dropped_unripe), (0, 0))
            got += self.drained(tv, len(self.data) - len(got))
        self.assertEqual(got, self.data, 'nothing skipped and nothing twice, across the pause')
        self.assertAlmostEqual(tv.clock.end, clock.end, places=3)

    def test_a_skip_back_is_a_new_response_from_a_keyframe_with_its_timestamps_carried_on(self):
        fan, clock = self.fan()
        tv = self.viewer(fan)
        self.push(fan, clock, 0, len(self.data), step=0.1)
        first = self.taken(tv)
        self.assertEqual(first, self.data)
        stood = tv.clock.end
        self.assertAlmostEqual(fan.newest_at(), clock.end, places=3)
        landed = clock.end - fan.seek(tv, clock.end - 5.0)
        self.assertGreaterEqual(landed, 5.0)
        self.assertLess(landed, 6.5, 'a keyframe a second, so it lands close')
        self.assertTrue(tv.ring.holding, 'the TV opens the play again for it')
        with self.assertRaises(feed.ReaderGone):
            tv.ring.take(0.0, reader=0)
        reader = tv.ring.take_up()
        shift = tv._shifts[tv.ring.source]
        tables, keys = ts_join_points(self.data)
        # Where it started: a table, with a keyframe before any other table.
        got = self.drained(tv, 1, reader=reader)
        self.assertTrue(_wait(lambda: tv._behind.seq >= fan.stretch.next_seq))
        got += self.taken(tv, reader)
        at = len(self.data) - len(got)
        self.assertIn(at, tables)
        self.assertEqual(got, self.data[at:], 'everything from there to the newest byte')
        self.assertTrue(any(at <= k < at + 200 * TS_PACKET for k in keys))
        moved = shift_timestamps(got, shift)
        self.assertGreater(first_timestamp(moved), stood, 'it carries on after what the TV was last sent')
        self.assertLess(first_timestamp(moved), stood + 3.0)

    def test_back_to_live_is_a_late_join_and_the_follower_stops(self):
        fan, clock = self.fan()
        tv = self.viewer(fan)
        self.push(fan, clock, 0, self.half, step=0.1)
        self.taken(tv)
        fan.seek(tv, clock.end - 3.0)
        follower = tv._behind
        self.assertTrue(fan.to_live(tv, reopen=True))
        self.assertIsNone(tv._behind)
        self.assertTrue(follower._stop.is_set())
        reader = tv.ring.take_up()
        self.taken(tv, reader)
        self.push(fan, clock, self.half, len(self.data), now=time.monotonic() - 1, step=0.0)
        self.assertEqual(self.taken(tv, reader), self.data[self.half:], 'sent by the connection again')
        self.assertEqual(len(fan.viewers()), 1)

    def test_a_new_source_under_a_play_that_is_behind_tells_it_its_place_is_gone(self):
        fan, clock = self.fan()
        tv = self.viewer(fan)
        self.push(fan, clock, 0, self.half)
        self.assertTrue(fan.go_behind(tv))
        follower = tv._behind
        lost = []
        with mock.patch.object(feed, '_rewind_lost', side_effect=lambda v, f: lost.append((v, f))):
            fan.mark()
            self.assertTrue(_wait(lambda: lost))
        self.assertEqual(lost, [(tv, follower)])

    def test_a_pause_longer_than_what_is_kept_ends_with_the_place_gone(self):
        fan, clock = self.fan()
        tv = self.viewer(fan)
        tv.rewind_keep = 1.0
        fan.leave(tv)
        fan.join(tv, 0.0)       # the stretch is opened with the short length
        lost = []
        with mock.patch.object(rewind, 'KEEP_MARGIN_SECONDS', 0.0), \
                mock.patch.object(rewind, 'FEED_LOW_WATER_BYTES', 0), \
                mock.patch.object(feed, '_rewind_lost', side_effect=lambda v, f: lost.append(f)):
            now = time.monotonic()
            self.push(fan, clock, 0, 80 * TS_PACKET, now=now)
            self.assertTrue(fan.go_behind(tv))
            self.push(fan, clock, 80 * TS_PACKET, 160 * TS_PACKET, now=now + 1)
            self.assertFalse(lost)
            self.push(fan, clock, 160 * TS_PACKET, 240 * TS_PACKET, now=now + 5)
            self.assertTrue(_wait(lambda: lost), 'the play took nothing and its place aged out')


class PlayTests(PlayerCase, _Folder):
    """What a TV asks, on a play that is on a connection."""

    def setUp(self):
        PlayerCase.setUp(self)
        _Folder.setUp(self)
        self.cfg = {'integrations': {'output_feed': {'rewind': True, 'rewind_minutes': 5, 'rewind_dir': self.root}}}

    def on_connection(self, offered=True, allowed=True):
        s = self.tv_play()
        s.ring = feed.Ring(8 * 1024 * 1024, 0.0)
        conn = self.session(s.feed_id)
        conn.ring = feed._FanRing(8 * 1024 * 1024, 0.0)
        conn.internal = True
        with feed._lock:
            feed._sessions.pop(conn.id, None)
            feed._internal[conn.id] = conn
            feed._connections[s.channel_id] = conn
            s.conn = conn
            s.clock.new_source(conn.ring)
            conn.ring.join(s, 0.0)
        if offered:
            feed.offer_rewind(s, self.cfg, allowed)
        return s, conn

    def feed_keyframes(self, conn, seconds=30, now=None):
        now = time.monotonic() - seconds if now is None else now
        with mock.patch.object(feed, 'ts_join_points', return_value=((0,), (188,))):
            for n in range(seconds):
                conn.ring.append(bytes([n]) * 376, now + n, at=float(n + 1))

    def test_a_tv_that_did_not_say_it_can_is_told_nothing_and_nothing_is_kept(self):
        s, conn = self.on_connection(offered=False)
        self.assertNotIn('rewind', self.api('/plays/play-1').get_json())
        self.assertIsNone(conn.ring.stretch)
        r = self.send('/plays/play-1/pause')
        self.assertEqual((r.status_code, r.get_json()['error']), (409, feed.REWIND_OFF))

    def test_switched_off_and_a_login_that_may_not_each_say_so(self):
        self.cfg['integrations']['output_feed']['rewind'] = False
        s, conn = self.on_connection()
        view = self.api('/plays/play-1').get_json()['rewind']
        self.assertEqual((view['on'], view['why']), (False, feed.REWIND_OFF))
        self.assertIsNone(conn.ring.stretch)
        self.cfg['integrations']['output_feed']['rewind'] = True
        feed.offer_rewind(s, self.cfg, False)
        r = self.send('/plays/play-1/pause')
        self.assertEqual((r.status_code, r.get_json()['error']), (409, feed.REWIND_LOGIN_OFF))
        self.assertIsNone(conn.ring.stretch)

    def test_a_play_on_no_channel_cannot_be_paused(self):
        s = self.tv_play()
        feed.offer_rewind(s, self.cfg, True)
        view = self.api('/plays/play-1').get_json()['rewind']
        self.assertEqual((view['on'], view['why']), (False, feed.REWIND_NOT_HERE))
        self.assertEqual(self.send('/plays/play-1/pause').status_code, 409)

    def test_a_paused_tv_is_not_an_idle_player_until_it_plays_again(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        s.asks, s.ask_after, s.chose_mono = True, 3600.0, time.monotonic() - 3000
        got = self.send('/plays/play-1/pause').get_json()['rewind']
        self.assertEqual((got['on'], got['paused'], got['live'], got['kept']), (True, True, False, 300))
        self.assertGreater(got['back'], 20)
        self.assertGreater(s.chose_mono, time.monotonic() - 5, 'a press of the remote')
        s.idle_timeout = 0.05
        s.started_mono = time.monotonic()
        time.sleep(0.1)
        self.assertGreater(s.ring.untaken_age(), 0.05)
        feed._check(s)
        self.assertTrue(s.live, 'it reads nothing and is left alone')
        s.chose_mono = 1.0
        self.assertFalse(self.send('/plays/play-1/play', {'auto': True}).get_json()['rewind']['paused'])
        self.assertEqual(s.chose_mono, 1.0, 'playing on by itself is nobody pressing anything')
        self.send('/plays/play-1/pause')
        s.chose_mono = 1.0
        self.assertFalse(self.send('/plays/play-1/play').get_json()['rewind']['paused'])
        self.assertGreater(s.chose_mono, 1.0)
        self.assertLess(s.ring.untaken_age(), 0.05, 'and is not counted idle for the pause it just ended')
        feed._check(s)
        self.assertTrue(s.live)
        time.sleep(0.1)
        feed._check(s)
        self.assertEqual((s.live, s.reason), (False, feed.REASON_IDLE), 'from then it is a player like any other')

    def test_a_skip_back_answers_where_it_landed_and_the_tv_opens_the_play_again(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        r = self.send('/plays/play-1/seek', {'behind': 10})
        got = r.get_json()
        self.assertEqual((r.status_code, got['reopen']), (200, True), got)
        self.assertGreaterEqual(got['behind'], 10)
        self.assertLess(got['behind'], 12.5)
        self.assertIs(got['rewind']['live'], False)
        again = self.api('/plays/play-1/stream.ts')
        self.assertEqual(again.status_code, 200)
        first = next(iter(again.response))
        self.assertEqual(first[:1], bytes([30 - round(got['behind'])]), 'from the chunk that arrived then')
        again.close()

    def test_a_skip_counts_from_the_picture_on_the_tv_not_from_what_arrived_last(self):
        """A provider opens with many seconds at once and a player loads most of a minute ahead,
        so the picture is far behind the newest bytes. Counted from those, "10 seconds back"
        jumped the picture forward on the onn (walked 2026-12-29)."""
        s, conn = self.on_connection()
        self.feed_keyframes(conn)                 # chunk n covers the stream's second n to n + 1
        body = feed.stream(s)       # kept: a response that is let go of ends its play
        self.assertEqual(next(body), bytes([0]) * 376)
        self.assertEqual(s.ring.response_at, 1.0, 'its response began at the first chunk it was handed')
        # The picture is 6 seconds into the response: the stream's second 7, with 30 arrived.
        got = self.send('/plays/play-1/pause', {'position': 6}).get_json()
        self.assertEqual(got['behind'], 23.0, 'behind live by the stream\'s own clock')
        got = self.send('/plays/play-1/seek', {'position': 6, 'by': -4}).get_json()
        self.assertEqual((got['reopen'], got['behind']), (True, 27.0), 'four seconds further back, not forward')
        again = self.api('/plays/play-1/stream.ts')
        self.assertEqual(next(iter(again.response))[:1], bytes([3]), 'from the stream\'s second 3')
        self.assertNotEqual(s.ring.response_at, 1.0, 'a new response counts from its own start')
        again.close()
        del body

    def test_a_skip_forward_to_within_a_few_seconds_of_live_is_live(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        body = feed.stream(s)
        next(body)
        got = self.send('/plays/play-1/seek', {'position': 20, 'by': 8}).get_json()
        self.assertEqual((got['reopen'], got['behind'], got['rewind']['live']), (True, 0.0, True))
        del body

    def test_live_from_behind_reopens_and_live_from_live_changes_nothing(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        got = self.send('/plays/play-1/seek', {'behind': 'live'}).get_json()
        self.assertEqual((got['reopen'], got['behind']), (False, 0.0))
        self.assertFalse(s.ring.holding)
        self.send('/plays/play-1/seek', {'behind': 15})
        got = self.send('/plays/play-1/seek', {'behind': 'live'}).get_json()
        self.assertEqual((got['reopen'], got['rewind']['live']), (True, True))
        self.assertIsNone(s._behind)
        got = self.send('/plays/play-1/seek', {'behind': 2}).get_json()
        self.assertEqual(got['rewind']['live'], True, 'a skip to within a few seconds of live is live')

    def test_a_skip_with_nothing_kept_and_a_bad_one_are_refused_in_a_sentence(self):
        s, conn = self.on_connection()
        r = self.send('/plays/play-1/seek', {'behind': 30})
        self.assertEqual((r.status_code, r.get_json()['error']), (409, feed.REWIND_NOTHING_KEPT))
        for bad in ({}, {'behind': 'yesterday'}, {'behind': -1}, {'behind': True}, {'by': -10},
                    {'by': 'lots', 'position': 3}, {'by': -10, 'position': -1}):
            self.assertEqual(self.send('/plays/play-1/seek', bad).status_code, 400, bad)

    def test_a_place_that_is_gone_puts_the_play_at_live_and_the_tv_is_told_why(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        self.send('/plays/play-1/pause')
        watch = feed_events(self)
        conn.ring.mark()
        self.assertTrue(_wait(lambda: s._behind is None))
        view = self.api('/plays/play-1').get_json()['rewind']
        self.assertEqual((view['live'], view['paused'], view['note'], view['turn']),
                         (True, False, feed.REWIND_SWITCHED, 1))
        self.assertEqual([(name, data['rewind']['note']) for name, data in watch.look()],
                         [('play-live', feed.REWIND_SWITCHED)])

    def test_a_folder_that_fails_puts_the_play_at_live_and_says_what_failed(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        self.send('/plays/play-1/pause')
        conn.ring.stretch._fail(rewind.FAILED_FULL)
        self.assertTrue(_wait(lambda: s._behind is None))
        view = self.api('/plays/play-1').get_json()['rewind']
        whole = f'{feed.REWIND_STOPPED} {rewind.FAILED_FULL}'
        self.assertEqual((view['on'], view['why'], view['note']), (False, whole, whole))
        self.assertTrue(s.live, 'the channel plays on')
        r = self.send('/plays/play-1/pause')
        self.assertEqual((r.status_code, r.get_json()['error']), (409, whole))
        # What failed names the folder: only a login told whole reasons hears it.
        self.login.full_refusals = False
        db.session.commit()
        view = self.api('/plays/play-1').get_json()['rewind']
        self.assertEqual((view['why'], view['note']), (feed.REWIND_STOPPED, feed.REWIND_STOPPED))
        self.assertEqual(self.send('/plays/play-1/pause').get_json()['error'], feed.REWIND_STOPPED)

    def test_a_long_pause_ended_by_channelbin_is_not_cut_as_idle_at_once(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        self.send('/plays/play-1/pause')
        s.idle_timeout = 0.2
        s.started_mono = time.monotonic()
        time.sleep(0.3)             # paused for longer than an idle player is given
        conn.ring.mark()
        self.assertTrue(_wait(lambda: s._behind is None))
        self.assertFalse(s.paused)
        feed._check(s)
        self.assertTrue(s.live, 'the TV has the idle time from now to act on being told')
        time.sleep(0.3)
        feed._check(s)
        self.assertEqual((s.live, s.reason), (False, feed.REASON_IDLE))

    def test_a_paused_play_moved_to_another_connection_is_told_and_is_at_live(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        self.send('/plays/play-1/pause')
        watch = feed_events(self)
        with feed._lock:
            feed._detach_locked(s)
        self.assertEqual((s._behind, s.paused, s.rewind_note), (None, False, feed.REWIND_SWITCHED))
        self.assertEqual([name for name, _data in watch.look()], ['play-live'])

    def test_switching_it_off_while_a_tv_is_paused_plays_it_from_live_and_lets_go(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        self.send('/plays/play-1/pause')
        self.assertTrue(_wait(lambda: self.folders()))
        self.cfg['integrations']['output_feed']['rewind'] = False
        feed.rewind_refresh(self.cfg)
        self.assertIsNone(conn.ring.stretch)
        self.assertEqual((s._behind, s.paused, s.rewind_note), (None, False, feed.REWIND_CHANGED))
        self.assertTrue(_wait(lambda: not self.folders()))
        self.assertEqual(self.send('/plays/play-1/pause').get_json()['error'], feed.REWIND_OFF)

    def test_a_login_switched_off_loses_it_and_a_new_length_starts_keeping_again(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        first = conn.ring.stretch
        self.cfg['integrations']['output_feed']['rewind_minutes'] = 9
        feed.rewind_refresh(self.cfg)
        self.assertIsNot(conn.ring.stretch, first)
        self.assertEqual((conn.ring.stretch.keep, s.rewind_keep), (540.0, 540.0))
        row = db.session.get(OutputFeedLogin, self.login.id)
        row.can_rewind = False
        db.session.commit()
        self.assertIsNotNone(conn.ring.stretch)
        feed.rewind_refresh(self.cfg)
        self.assertEqual((s.rewind_on, s.rewind_why), (False, feed.REWIND_LOGIN_OFF))
        self.assertIsNone(conn.ring.stretch, 'nobody on it can use what is kept, so it is let go')

    def test_the_play_ending_stops_its_follower_and_the_last_one_out_removes_the_folder(self):
        s, conn = self.on_connection()
        self.feed_keyframes(conn)
        self.send('/plays/play-1/pause')
        follower = s._behind
        self.assertTrue(_wait(lambda: self.folders()))
        feed.stop_session(s.id)
        self.assertTrue(follower._stop.is_set())
        self.assertTrue(_wait(lambda: not self.folders()))


class SettingsTests(PlayerCase, _Folder):
    def setUp(self):
        PlayerCase.setUp(self)
        _Folder.setUp(self)

    def save(self, leaf, value):
        return self.client.post('/api/settings/field',
                                json={'path': f'integrations.output_feed.{leaf}', 'value': value})

    def test_it_is_off_as_shipped_with_five_minutes_in_the_temporary_folder(self):
        from app.config import _DEFAULTS
        fcfg = _DEFAULTS['integrations']['output_feed']
        self.assertEqual(feed.rewind_settings(fcfg), (False, 300.0, ''))
        self.assertEqual(rewind.root_folder(''), tempfile.gettempdir())

    def test_the_length_has_a_floor_and_no_ceiling_and_the_folder_has_to_be_there(self):
        self.assertEqual(self.save('rewind_minutes', 0).status_code, 400)
        self.assertEqual(self.save('rewind_minutes', 'lots').status_code, 400)
        self.assertEqual(self.save('rewind_minutes', 600).status_code, 200)
        self.assertEqual(self.save('rewind', 'yes').status_code, 400)
        r = self.save('rewind_dir', os.path.join(self.root, 'nowhere'))
        self.assertEqual(r.status_code, 400)
        self.assertIn('cannot see a folder', r.get_json()['error'])
        self.assertEqual(self.save('rewind_dir', self.root).status_code, 200)
        self.assertEqual(self.save('rewind_dir', '').status_code, 200)

    def test_saving_a_setting_or_a_logins_switch_reaches_the_plays_that_are_running(self):
        for save in (lambda: self.save('rewind', True), lambda: self.save('rewind_minutes', 7),
                     lambda: self.save('rewind_dir', self.root),
                     lambda: self.client.post(f'/api/iptv-output/logins/{self.login.id}', json={'can_rewind': False})):
            with mock.patch.object(feed, 'rewind_refresh') as refresh:
                self.assertEqual(save().status_code, 200)
            self.assertEqual(refresh.call_count, 1)
        self.assertIs(db.session.get(OutputFeedLogin, self.login.id).can_rewind, False)

    def test_a_tv_says_it_can_on_its_stream_request_and_its_logins_switch_goes_with_it(self):
        s = self.session(feed.feed_id_of(self.alpha))
        with mock.patch.object(feed, 'start_session', return_value=s), \
                mock.patch.object(feed, 'stream', return_value=iter(())), \
                mock.patch.object(feed, 'offer_rewind') as offer:
            self.api(f'/stream/{s.feed_id}.ts?play=p-1')
            self.assertEqual(offer.call_count, 0, 'an app that did not say so is offered nothing')
            self.api(f'/stream/{s.feed_id}.ts?play=p-2&rewind=1')
        self.assertEqual((offer.call_args.args[0], offer.call_args.args[2]), (s, True))

    def test_an_upgrade_lets_every_login_pause_and_runs_again(self):
        import sqlite3
        from app.migrations import _m224_login_can_rewind
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.execute('CREATE TABLE output_feed_logins (id INTEGER PRIMARY KEY, username TEXT)')
        conn.execute("INSERT INTO output_feed_logins (username) VALUES ('kim')")
        for _ in range(2):
            _m224_login_can_rewind(conn, conn.cursor())
        self.assertEqual(conn.execute('SELECT can_rewind FROM output_feed_logins').fetchone(), (1,))

    def test_a_folder_of_its_own_is_one_of_the_folders_checked_for_writing(self):
        from app import storage_dirs
        cfg = {'integrations': {'output_feed': {'enabled': True, 'rewind': True, 'rewind_dir': self.root}}}
        self.assertIn((self.root, storage_dirs.REWIND_ROLE), storage_dirs.configured_write_dirs(cfg))
        for change in ({'rewind': False}, {'rewind_dir': ''}, {'enabled': False}):
            off = {'integrations': {'output_feed': {**cfg['integrations']['output_feed'], **change}}}
            self.assertNotIn(storage_dirs.REWIND_ROLE, [role for _p, role in storage_dirs.configured_write_dirs(off)])

    def test_the_page_puts_a_size_beside_the_length_and_the_room_beside_the_folder(self):
        from app import output_feed_view
        card = output_feed_view.rewind_card({'rewind': True, 'rewind_minutes': 5, 'rewind_dir': self.root,
                                             'max_viewers': 3})
        self.assertEqual((card['on'], card['minutes'], card['dir']), (True, 5, self.root))
        self.assertIn('At 5 minutes that is about 334.4 MB for each channel', card['size'])
        self.assertIn('up to 1003.1 MB with 3 players', card['size'])
        self.assertRegex(card['room'], rf'^{re.escape(self.root)} has [\d.]+ [KMGT]B free\.$')
        with mock.patch.object(rewind, 'free_bytes', return_value=64 * 1024 * 1024):
            small = output_feed_view.rewind_card({'rewind_minutes': 5})
        self.assertIn('too little for the length set', small['room'])
        html = self.client.get('/iptv-output?tab=settings').get_data(as_text=True)
        for leaf in ('rewind', 'rewind_minutes', 'rewind_dir'):
            self.assertIn(f'data-setting-path="integrations.output_feed.{leaf}"', html)
        self.assertIn('data-rewind="1"', self.client.get('/iptv-output?tab=logins').get_data(as_text=True))


def feed_events(case):
    from app import player_api
    return player_api._PlayWatch(case.device_id, True)
