"""The parts a shared connection is built from (dev/docs/DESIGN-shared-connection.md 3, 5):
the seat that changes hands in one step, where a late joiner starts, and a play's timestamps
moved on the way out. The plays themselves are tests/test_output_feed.py::SharedConnectionTests.
"""
import json
import os
import shutil
import subprocess
import time
import unittest
from types import SimpleNamespace

from tests.support import clips

import app.connection_limits as connlim
import app.output_feed as feed
from app.pip_engine import PictureBuffer
from app.proc_utils import (TS_PACKET, OutputClock, first_timestamp, shift_timestamps,
                            ts_join_points)

_HAVE_FFMPEG = shutil.which('ffmpeg') is not None and shutil.which('ffprobe') is not None


def _build(d):
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=30',
         '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '12',
         '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '30', '-bf', '2', '-pix_fmt', 'yuv420p',
         '-c:a', 'aac', '-f', 'mpegts', os.path.join(d, 'a.ts')],
        check=True, timeout=120)


def _probe(path, *entries):
    out = subprocess.run(['ffprobe', '-v', 'error', '-of', 'json', *entries, path],
                         capture_output=True, text=True, timeout=60, check=True)
    return json.loads(out.stdout), out.stderr


class HandSeatTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(connlim._holders.clear)
        self.addCleanup(connlim._seat_of.clear)
        connlim._holders[7].append(('viewer', 'play'))
        connlim._seat_of[('viewer', 'play')] = (7, 7)

    def test_the_seat_changes_holder_where_it_is_counted_and_is_never_free_between(self):
        connlim._holders[7].append(('recording', 1))
        self.assertTrue(connlim.hand_seat_to('viewer', 'play', 'conn'))
        self.assertEqual(connlim._holders[7], [('viewer', 'conn'), ('recording', 1)])
        self.assertEqual(connlim.seat_of('viewer', 'conn'), (7, 7))
        self.assertIsNone(connlim.seat_of('viewer', 'play'))
        self.assertEqual(connlim.seated_holder_ids('viewer'), {'conn'})

    def test_nothing_changes_for_a_holder_with_no_seat_or_a_taker_that_has_one(self):
        self.assertFalse(connlim.hand_seat_to('viewer', 'nobody', 'conn'))
        connlim._holders[8].append(('viewer', 'conn'))
        connlim._seat_of[('viewer', 'conn')] = (8, 8)
        self.assertFalse(connlim.hand_seat_to('viewer', 'play', 'conn'))
        self.assertEqual(connlim._holders[7], [('viewer', 'play')])
        self.assertEqual(connlim._holders[8], [('viewer', 'conn')])


@unittest.skipUnless(_HAVE_FFMPEG, 'ffmpeg not available')
class StreamBytesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = os.path.join(clips.shared('shared-connection-units', _build), 'a.ts')
        with open(cls.path, 'rb') as fh:
            cls.data = fh.read()

    def test_the_keyframes_found_are_the_ones_ffprobe_names(self):
        tables, keys = ts_join_points(self.data)
        packets, _err = _probe(self.path, '-select_streams', 'v', '-show_entries', 'packet=pos,flags')
        named = [int(p['pos']) for p in packets['packets'] if p['flags'].startswith('K')]
        self.assertEqual(list(keys), named)
        self.assertGreaterEqual(len(keys), 10)
        self.assertGreater(len(tables), len(keys))
        for at in tables:
            self.assertEqual((self.data[at], self.data[at + 1] & 0x1F, self.data[at + 2]), (0x47, 0, 0))

    def test_the_first_timestamp_is_where_the_stream_starts(self):
        """What a reader of a recording's next segment file moves that file's timestamps by
        (output_feed._ride_loop): ffmpeg starts an MPEG-TS at 1.4 s, sound and picture within a
        frame or two of it."""
        first = first_timestamp(self.data[:TS_PACKET * 4000])
        self.assertIsNotNone(first)
        self.assertAlmostEqual(first, 1.4, delta=0.1)
        moved = first_timestamp(shift_timestamps(self.data[:TS_PACKET * 4000], 100.0))
        self.assertAlmostEqual(moved, first + 100.0, places=3)
        self.assertIsNone(first_timestamp(self.data[:TS_PACKET]), 'a table alone holds none')
        self.assertIsNone(first_timestamp(b'x' * TS_PACKET * 3))

    def test_bytes_that_are_not_whole_packets_have_no_join_points(self):
        self.assertEqual(ts_join_points(self.data[:TS_PACKET * 40 + 5]), ((), ()))
        self.assertEqual(ts_join_points(b'x' * TS_PACKET * 3), ((), ()))

    def test_every_timestamp_moves_and_the_stream_reads_back_the_same(self):
        moved = b''.join(shift_timestamps(self.data[i:i + TS_PACKET * 348], 5000.25)
                         for i in range(0, len(self.data), TS_PACKET * 348))
        self.assertEqual(len(moved), len(self.data))
        out = os.path.join(os.path.dirname(self.path), f'moved-{os.getpid()}-{id(self)}.ts')
        self.addCleanup(lambda: os.path.exists(out) and os.unlink(out))
        with open(out, 'wb') as fh:
            fh.write(moved)
        want = ('-show_entries', 'stream=codec_type,start_time,duration,nb_read_packets', '-count_packets')
        before, _e = _probe(self.path, *want)
        after, err = _probe(out, *want)
        self.assertEqual(err.strip(), '', 'ffprobe reads the moved stream without a complaint')
        for old, new in zip(before['streams'], after['streams']):
            self.assertEqual(new['nb_read_packets'], old['nb_read_packets'])
            self.assertAlmostEqual(float(new['start_time']) - float(old['start_time']), 5000.25, places=3)
            self.assertAlmostEqual(float(new['duration']), float(old['duration']), places=2)

    def test_a_move_of_nothing_and_bytes_it_cannot_read_come_back_untouched(self):
        chunk = self.data[:TS_PACKET * 100]
        self.assertIs(shift_timestamps(chunk, 0.0), chunk)
        odd = chunk[:-3]
        self.assertIs(shift_timestamps(odd, 10.0), odd)
        junk = b'x' * TS_PACKET * 2
        self.assertIs(shift_timestamps(junk, 10.0), junk)

    def _fan(self, reserve=1.0):
        fan = feed._FanRing(8 * 1024 * 1024, reserve)
        fan.mark()
        clock = OutputClock()
        clock.new_source(self)
        return fan, clock

    def _feed(self, fan, clock, start=0, stop=None, now=100.0, step=0.05, size=4096 + 77):
        """The clip into the fan in pieces that are not whole packets, as a pipe gives them."""
        data = self.data[start:stop]
        for n, i in enumerate(range(0, len(data), size)):
            piece = data[i:i + size]
            clock.feed(piece, self)
            fan.append(piece, now + n * step, at=clock.end)
        return now + (len(data) // size) * step

    def _viewer(self, resume=0.0):
        clock = OutputClock()
        if resume:
            clock.start_at(resume - 0.5)
        ring = feed.Ring(8 * 1024 * 1024, 0.0)
        # As a RelaySession at live whose TV cannot pause (dev/changelog/2453).
        return SimpleNamespace(device_id=None, ring=ring, clock=clock, _shifts={}, _behind=None, paused=False, rewind_on=False)

    def _taken(self, viewer):
        out = []
        while True:
            chunk = viewer.ring.take(0.0)
            if chunk is None:
                return b''.join(out)
            if chunk is not feed.SOURCE_MARK:
                out.append(chunk)

    def test_a_play_on_the_connection_from_its_first_byte_is_sent_every_byte_in_whole_packets(self):
        fan, clock = self._fan()
        viewer = self._viewer()
        viewer.clock.new_source(fan)
        self.assertEqual(fan.join(viewer, 0.0), 0.0)
        self._feed(fan, clock)
        got = self._taken(viewer)
        whole = len(self.data) - len(self.data) % TS_PACKET
        self.assertEqual(got, self.data[:whole])
        self.assertEqual(viewer._shifts, {})
        self.assertAlmostEqual(viewer.clock.end, clock.end, places=3)

    def test_a_late_joiner_starts_at_the_table_before_the_newest_keyframe_old_enough(self):
        import time
        fan, clock = self._fan(reserve=1.0)
        end = self._feed(fan, clock, now=time.monotonic() - 30.0, step=0.01)
        self.assertLess(end, time.monotonic() - 1.0, 'all of it arrived more than the reserve ago')
        viewer = self._viewer()
        viewer.clock.new_source(fan)
        fan.join(viewer, 0.0)
        got = self._taken(viewer)
        tables, keys = ts_join_points(self.data[:len(self.data) - len(self.data) % TS_PACKET])
        last_key = keys[-1]
        table = max(t for t in tables if t <= last_key)
        whole = len(self.data) - len(self.data) % TS_PACKET
        self.assertEqual(got, self.data[table:whole], 'from the table before the last keyframe to the newest byte')
        fan.append(self.data[:TS_PACKET], at=clock.end)
        self.assertEqual(self._taken(viewer), self.data[:TS_PACKET], 'and everything after')

    def test_a_joiner_in_the_middle_of_its_own_response_carries_its_timestamps_on(self):
        import time
        fan, clock = self._fan(reserve=0.0)
        self._feed(fan, clock, now=time.monotonic() - 30.0, step=0.01)
        viewer = self._viewer(resume=7200.0)
        viewer.ring.mark()
        viewer.clock.new_source(fan)
        shift = fan.join(viewer, viewer.clock.resume_at())
        self.assertEqual(viewer._shifts, {viewer.ring.source: shift})
        self.assertGreater(shift, 7180.0)
        self.assertAlmostEqual(viewer.clock.end, clock.end + shift, places=3,
                               msg='its clock stands where its own timeline has got to')
        # What it is sent, moved by that much, starts where its last source left off.
        got = shift_timestamps(self._taken(viewer), shift)
        first = OutputClock()
        first.new_source(self)
        first.feed(got[:TS_PACKET * 200], self)
        self.assertGreater(first.end, 7199.0)
        self.assertLess(first.end, 7202.0)

    def test_what_is_held_reaches_no_play_until_the_hold_ends_and_none_of_it_when_dropped(self):
        fan, clock = self._fan()
        viewer = self._viewer()
        viewer.clock.new_source(fan)
        fan.join(viewer, 0.0)
        fan.hold_source(True)
        self._feed(fan, clock, stop=TS_PACKET * 600)
        self.assertEqual(self._taken(viewer), b'')
        self.assertEqual(fan.dropped, 0)
        fan.hold_source(False)
        self.assertEqual(self._taken(viewer), self.data[:TS_PACKET * 600], 'in order, once let go')
        fan.hold_source(True)
        self._feed(fan, clock, start=TS_PACKET * 600, stop=TS_PACKET * 900)
        dropped, _sent_to = fan.drop_held()
        self.assertEqual(dropped, TS_PACKET * 300)
        self.assertEqual(self._taken(viewer), b'')

    def test_a_hold_reaches_back_to_what_each_play_was_already_handed(self):
        """dev/docs/BUGS.md 2026-12-27: a burst is only told from a feed once 45 s of it is in,
        and a connection hands every chunk straight on, so each play's own ring held the start of
        the clip and sent it when its reserve ran out."""
        fan, clock = self._fan()
        early, late = self._viewer(), self._viewer()
        early.clock.new_source(fan)
        fan.join(early, 0.0)
        self._feed(fan, clock, stop=TS_PACKET * 300, now=100.0, step=0.0)
        before = clock.end
        self._feed(fan, clock, start=TS_PACKET * 300, stop=TS_PACKET * 600, now=200.0, step=0.0)
        fan.hold_source(True, since=200.0)
        self._feed(fan, clock, start=TS_PACKET * 600, stop=TS_PACKET * 900, now=201.0, step=0.0)
        late.clock.new_source(fan)
        fan.join(late, 0.0)
        whole = self.data[:TS_PACKET * 300]
        self.assertEqual(self._taken(early), whole, 'only what came before the burst')
        self.assertTrue(whole.endswith(self._taken(late)), 'a play joining during the hold was sent the burst')
        self.assertEqual(early.ring.drop_held()[0], TS_PACKET * 300)
        late.ring.drop_held()
        self.assertLessEqual(early.clock.end, clock.end)
        self.assertGreater(clock.end, before)
        fan.hold_source(False)
        self.assertEqual(self._taken(early), self.data[TS_PACKET * 600:TS_PACKET * 900],
                         'and the rest goes out when the hold ends')

    def test_a_hold_gives_way_to_a_full_ring_and_nothing_is_lost(self):
        fan = feed._FanRing(feed.READ_CHUNK * 4, 1.0)
        fan.mark()
        viewer = self._viewer()
        viewer.clock.new_source(fan)
        fan.join(viewer, 0.0)
        fan.hold_source(True)
        whole = len(self.data) - len(self.data) % TS_PACKET
        for i in range(0, whole, TS_PACKET * 100):
            fan.append(self.data[i:i + TS_PACKET * 100])
        fan.hold_source(False)
        self.assertEqual(self._taken(viewer), self.data[:whole])
        self.assertEqual(fan.dropped, 0)
        self.assertGreater(fan.held_released, 0)

    def test_letting_go_of_a_big_burst_loses_none_of_it(self):
        """The start of a burst is held in the play's own ring and the rest here: let go together, they
        went past the size of the one ring and the oldest of a real feed was dropped."""
        whole = len(self.data) - len(self.data) % TS_PACKET
        size = max(whole, feed.READ_CHUNK * 2)
        fan = feed._FanRing(size, 1.0)
        fan.mark()
        viewer = SimpleNamespace(device_id=None, ring=feed.Ring(size, 1.0), clock=OutputClock(), _shifts={}, _behind=None, paused=False, rewind_on=False)
        viewer.clock.new_source(fan)
        fan.join(viewer, 0.0)
        got, step = b'', TS_PACKET * 100
        for lap in range(2):
            for i in range(0, whole, step):
                fan.append(self.data[i:i + step], 100.0)
                if (lap, i) == (0, step * 3):
                    fan.hold_source(True, 100.0)
                # The player takes whatever is handed to it at once.
                while (chunk := viewer.ring.take(timeout=0)) is not None:
                    got += chunk
        fan.hold_source(False)
        got += self._taken(viewer)
        self.assertEqual(viewer.ring.dropped, 0)
        self.assertEqual(got, self.data[:whole] * 2)

    def test_what_a_hold_let_go_is_not_read_as_an_idle_player(self):
        ring = feed.Ring(feed.READ_CHUNK * 4, 0.0)
        ring.mark()
        ring.append(b'x' * 100, time.monotonic() - 61)
        ring.hold_source(True)
        ring.hold_source(False)
        self.assertIs(ring.take(timeout=0), feed.SOURCE_MARK)
        self.assertLess(ring.untaken_age(), 1.0)

    def test_a_play_that_left_is_sent_nothing_more(self):
        fan, clock = self._fan()
        one, two = self._viewer(), self._viewer()
        for viewer in (one, two):
            viewer.clock.new_source(fan)
            fan.join(viewer, 0.0)
        self._feed(fan, clock, stop=TS_PACKET * 100)
        self.assertEqual(fan.leave(one), 1)
        self._feed(fan, clock, start=TS_PACKET * 100, stop=TS_PACKET * 200)
        self.assertEqual(len(self._taken(one)), TS_PACKET * 100)
        self.assertEqual(len(self._taken(two)), TS_PACKET * 200)
        self.assertEqual(fan.viewers(), [two])


class JoinerWindowTests(unittest.TestCase):
    def test_a_pictures_buffer_keeps_what_it_kept_and_a_connections_keeps_its_own(self):
        picture = PictureBuffer()
        window = PictureBuffer(keep_seconds=2.0, max_bytes=25)
        for buf in (picture, window):
            buf.append(b'a' * 10, now=100.0)
            buf.append(b'b' * 10, now=101.0)
            buf.append(b'c' * 10, now=103.5)
        self.assertEqual(picture.size, 30)
        self.assertEqual(window.size, 10, 'older than its two seconds, and over its 25 bytes')

    def test_with_no_keyframe_held_it_starts_at_the_first_byte_while_that_is_still_held(self):
        window = PictureBuffer(keep_seconds=60.0, max_bytes=1000)
        window.append(b'a' * 10, now=100.0, at=1.0, points=((), ()))
        window.append(b'b' * 10, now=100.1, at=1.1, points=((), ()))
        chunks, start_at = window.joiner_chunks(1.0, now=200.0)
        self.assertEqual([c[1] for c in chunks], [b'a' * 10, b'b' * 10])
        self.assertEqual(start_at, 1.0)

    def test_once_the_first_byte_has_aged_out_it_starts_at_the_oldest_table(self):
        window = PictureBuffer(keep_seconds=60.0, max_bytes=25)
        window.append(b'a' * 10, now=100.0, at=1.0, points=((), ()))
        window.append(b'b' * 10, now=100.1, at=1.1, points=((4,), ()))
        window.append(b'c' * 10, now=100.2, at=1.2, points=((), ()))
        chunks, start_at = window.joiner_chunks(1.0, now=200.0)
        self.assertEqual([c[1] for c in chunks], [b'b' * 6, b'c' * 10])
        self.assertEqual(start_at, 1.1)

    def test_a_keyframe_newer_than_the_reserve_is_not_where_it_starts(self):
        window = PictureBuffer(keep_seconds=60.0, max_bytes=1000)
        window.append(b'a' * 10, now=100.0, at=1.0, points=((0,), (2,)))
        window.append(b'b' * 10, now=104.0, at=5.0, points=((0,), (2,)))
        chunks, _start = window.joiner_chunks(2.0, now=105.0)
        self.assertEqual([c[1] for c in chunks], [b'a' * 10, b'b' * 10], 'the older keyframe, and on from it')
        chunks, _start = window.joiner_chunks(0.5, now=105.0)
        self.assertEqual([c[1] for c in chunks], [b'b' * 10])

    def test_nothing_of_the_source_held_is_nothing_to_join_on(self):
        window = PictureBuffer(keep_seconds=60.0, max_bytes=1000)
        self.assertEqual(window.joiner_chunks(1.0), ([], None))
        window.append(b'a' * 10, now=100.0, points=((0,), (0,)))
        window.mark()
        self.assertEqual(window.joiner_chunks(1.0, now=200.0), ([], None))


class ClockTests(unittest.TestCase):
    def test_a_connections_clock_starts_where_the_play_opening_it_stands(self):
        clock = OutputClock()
        clock.start_at(321.0)
        self.assertEqual(clock.resume_at(), 321.5)
        clock.start_at(0.0)
        self.assertEqual(clock.resume_at(), 0.0)

    def test_a_reading_is_taken_only_from_the_source_named(self):
        clock, mine, other = OutputClock(), object(), object()
        clock.new_source(mine)
        clock.note(10.0, other)
        self.assertEqual(clock.end, 0.0)
        clock.note(10.0, mine)
        clock.note(None, mine)
        clock.note(12.5, mine)
        self.assertEqual(clock.end, 12.5)
        self.assertEqual(clock.source_seconds(), 2.5)
        clock.rewind(11.0)
        clock.note(20.0, mine)
        self.assertEqual(clock.end, 11.0, 'nothing more is read from a source that was dropped')


if __name__ == '__main__':
    unittest.main()
