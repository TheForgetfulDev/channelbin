"""The picture-in-picture engine's parts that need no play (app/pip_engine.py,
dev/docs/DESIGN-pip-channels.md 6.1, 6.4, 7.1): the picture buffer and its readers, the small
window's card frame, reading a picture's format from bytes already held, and the GPU checks
with their Readiness line. No dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_pip_engine_units
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402

import app.output_feed as feed  # noqa: E402
import app.pip_channels as pip  # noqa: E402
import app.pip_engine as engine  # noqa: E402
from app import config as cfgmod  # noqa: E402
from app import normalize as nz  # noqa: E402
from app import readiness, toolchain  # noqa: E402
from app.database import FEED_PICTURE_CARD, FEED_PLAY_PICTURE  # noqa: E402
from app.proc_utils import PIP_LAYOUT_CORNER, pip_frame_bytes, pip_geometry  # noqa: E402

DEVICE = '/dev/dri/renderD128'


class PictureBufferTests(unittest.TestCase):
    def setUp(self):
        self.buf = engine.PictureBuffer()
        self.buf.mark()

    def test_two_readers_each_keep_their_own_place(self):
        a, b = self.buf.reader(), self.buf.reader()
        self.buf.append(b'one', now=100.0)
        self.buf.append(b'two', now=100.1)
        self.assertEqual([a.take(0), a.take(0), a.take(0)], [b'one', b'two', None])
        self.assertEqual(b.take(0), b'one', 'what one reader took is still there for the other')

    def test_a_new_reader_starts_six_seconds_back_not_at_the_live_edge(self):
        with mock.patch.object(engine.time, 'monotonic', return_value=110.0):
            for at, data in ((101.0, b'old'), (104.5, b'back'), (109.0, b'new')):
                self.buf.append(data, now=at)
            reader = self.buf.reader()
        self.assertEqual(engine.READER_BACK_SECONDS, 6.0)
        self.assertEqual(reader.take(0), b'back')

    def test_it_keeps_twenty_seconds_and_never_more_than_its_cap(self):
        # Room for a small picture read only as fast as the combiner takes it (dev/changelog/1824).
        self.assertEqual(engine.BUFFER_KEEP_SECONDS, 20.0)
        self.buf.append(b'a' * 10, now=100.0)
        self.buf.append(b'b' * 10, now=110.0)
        self.buf.append(b'c' * 10, now=121.0)
        self.assertEqual(self.buf.size, 20, 'the chunk older than BUFFER_KEEP_SECONDS is gone')
        with mock.patch.object(engine, 'BUFFER_MAX_BYTES', 25):
            self.buf.append(b'd' * 10, now=121.1)
        self.assertEqual(self.buf.size, 20)
        self.assertEqual(self.buf.total_in, 40)

    def test_a_reader_that_fell_behind_goes_on_from_the_oldest_byte_held(self):
        reader = self.buf.reader()
        self.buf.append(b'lost', now=100.0)
        self.buf.append(b'kept', now=120.0)
        self.buf.append(b'newest', now=120.1)
        self.assertEqual(reader.take(0), b'kept')
        self.assertEqual(reader.skipped, 1)

    def test_a_new_source_ends_the_readers_of_the_old_one_and_a_new_reader_starts_on_it(self):
        self.buf.append(b'old source', now=100.0)
        reader = self.buf.reader()
        self.buf.mark()
        self.assertIs(reader.take(0), engine.NEW_SOURCE)
        self.assertIs(reader.take(0), engine.NEW_SOURCE, 'and every time after')
        with mock.patch.object(engine.time, 'monotonic', return_value=100.5):
            self.buf.append(b'new source', now=100.4)
            fresh = self.buf.reader()
        self.assertEqual(fresh.take(0), b'new source', 'never the old source\'s bytes, however recent')

    def test_ready_once_a_source_holds_enough_or_has_been_arriving_long_enough(self):
        self.assertFalse(self.buf.ready(now=100.0))
        self.buf.append(b'x' * 10, now=100.0)
        self.assertFalse(self.buf.ready(now=100.1))
        self.assertTrue(self.buf.ready(now=100.0 + engine.READY_SECONDS))
        self.buf.mark()
        self.assertFalse(self.buf.ready(now=200.0), 'a new source starts from nothing')
        self.buf.append(b'x' * engine.READY_BYTES, now=200.0)
        self.assertTrue(self.buf.ready(now=200.0))

    def test_the_snapshot_is_the_current_sources_start_up_to_a_limit(self):
        self.buf.append(b'old', now=100.0)
        self.buf.mark()
        self.buf.append(b'abc', now=100.1)
        self.buf.append(b'def', now=100.2)
        self.assertEqual(self.buf.snapshot(), b'abcdef')
        self.assertEqual(self.buf.snapshot(limit=4), b'abcd')

    def test_it_answers_what_the_relay_asks_of_a_ring_and_nothing_a_reader_does_reaches_it(self):
        self.buf.append(b'x' * 100, now=100.0)
        self.buf.clear()
        self.buf.set_reserve(8.0)
        self.assertEqual((self.buf.size, self.buf.reserve), (100, 0.0), 'a stopped session leaves its bytes')
        self.assertEqual((self.buf.dropped, self.buf.dropped_unripe, self.buf.released_early), (0, 0, 0))
        self.assertEqual(self.buf.untaken_age(), 0.0, 'a picture is never an idle IPTV player')


class SilentCombinerTests(unittest.TestCase):
    """Combined.silent_for(), the combiner hang check (dev/docs/BUGS.md 2026-11-25 @ 08:02:19 PM),
    on a play stood in for by its fields."""

    def _combined(self):
        c = object.__new__(engine.Combined)
        c.session = SimpleNamespace(last_data_mono=100.0)
        c.big = SimpleNamespace(live=True, buffer=SimpleNamespace(total_in=1000, source_no=1))
        c.big_now = (engine.INPUT_LIVE, 1)
        c._out_mark = (None, 0, None)
        return c

    def test_silence_runs_from_the_big_picture_arriving_again_not_from_the_last_output(self):
        c = self._combined()
        self.assertIsNone(c.silent_for(100.5))          # the output's mark
        self.assertIsNone(c.silent_for(110.0), 'the big picture paused: its stall, not the combiner\'s')
        c.big.buffer.total_in = 1500                     # it comes back 29 s after the last output
        self.assertEqual(c.silent_for(129.0), 0.0)
        self.assertEqual(c.silent_for(140.0), 11.0)

    def test_output_moving_again_resets_it(self):
        c = self._combined()
        c.silent_for(100.5)
        c.big.buffer.total_in = 1500
        self.assertEqual(c.silent_for(101.0), 0.0)
        self.assertEqual(c.silent_for(101.5), 0.5)
        c.session.last_data_mono = 102.0
        self.assertIsNone(c.silent_for(102.5))

    def test_a_big_picture_between_sources_or_on_its_card_never_counts(self):
        c = self._combined()
        c.silent_for(100.5)
        c.big.buffer.total_in = 1500
        c.big.buffer.source_no = 2
        self.assertIsNone(c.silent_for(140.0))
        c.big.buffer.source_no = 1
        c.big_now = (engine.INPUT_CARD, 'over', 'A game', '')
        self.assertIsNone(c.silent_for(140.0))


class ArrivalTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-11-30: how a picture's bytes arrived is measured, so a provider
    that sends in lumps can be named in the log, and a reader knows how far behind it is."""

    def setUp(self):
        self.buf = engine.PictureBuffer()
        self.buf.mark()

    def test_the_longest_wait_between_arrivals_and_the_waits_over_a_second_are_counted_per_source(self):
        for at in (100.0, 100.1, 104.1, 104.2, 105.5):
            self.buf.append(b'x' * 1000, now=at)
        self.assertAlmostEqual(self.buf.gap_max, 4.0)
        self.assertEqual(self.buf.gaps_over_1s, 2)
        self.assertEqual(self.buf.arrival_words(), '4.9 KB arrived, at most 4.0s apart, 2 waits over 1s')
        self.buf.mark()
        self.assertEqual((self.buf.gap_max, self.buf.gaps_over_1s), (0.0, 0))
        self.assertEqual(self.buf.arrival_words(), 'nothing arrived')
        self.buf.append(b'x', now=200.0)
        self.assertEqual(self.buf.gap_max, 0.0, "the wait for a new source's first bytes is not a gap")

    def test_a_reader_knows_how_far_behind_the_newest_bytes_it_is(self):
        reader = self.buf.reader()
        self.assertEqual(reader.behind(), 0.0)
        for at in (100.0, 104.0, 112.0):
            self.buf.append(b'x', now=at)
        self.assertEqual(reader.behind(), 12.0)
        reader.take(0)
        self.assertEqual(reader.behind(), 8.0)
        reader.take(0)
        reader.take(0)
        self.assertEqual(reader.behind(), 0.0, 'caught up')


class FrameQueueTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-11-30: the small picture's frames are handed to the combiner in
    order, every one of them, and a full queue holds the decoder back rather than dropping any."""

    def setUp(self):
        r, w = os.pipe()
        self.src, self.dst = os.fdopen(r, 'rb', buffering=0), os.fdopen(w, 'wb', buffering=0)
        self.addCleanup(self._close)
        self.stop = threading.Event()
        self.q = engine.FrameQueue(4, depth=2)
        self.drain = threading.Thread(target=self.q.read_from, args=(self.src, self.stop), daemon=True)
        self.drain.start()

    def _close(self):
        self.stop.set()
        try:
            self.dst.close()
        except OSError:
            pass   # already closed

    def wait(self, cond):
        end = time.monotonic() + 5
        while not cond() and time.monotonic() < end:
            time.sleep(0.01)
        return cond()

    def test_frames_go_out_in_order_and_a_full_queue_holds_the_decoder_back(self):
        self.dst.write(b'aaaabbbbccccdddd')
        self.assertTrue(self.wait(lambda: self.q.count == 2))
        time.sleep(0.3)
        self.assertEqual(self.q.count, 2, 'full: the drain waits for the pacer and drops nothing')
        now = time.monotonic()
        self.assertEqual([self.q.take(now) for _ in range(2)], [b'aaaa', b'bbbb'])
        self.assertTrue(self.wait(lambda: self.q.count == 4))
        self.assertEqual([self.q.take(time.monotonic()) for _ in range(2)], [b'cccc', b'dddd'])

    def test_with_none_waiting_the_last_frame_goes_again_and_then_the_card(self):
        self.dst.write(b'aaaa')
        self.assertTrue(self.wait(lambda: self.q.count == 1))
        decoded = self.q.at
        self.assertEqual(self.q.take(decoded), b'aaaa')
        self.assertEqual(self.q.take(decoded + engine.CARD_AFTER_SECONDS), b'aaaa', 'held through a hiccup')
        self.assertIsNone(self.q.take(decoded + engine.CARD_AFTER_SECONDS + 0.1), 'then the card')

    def test_a_restart_on_the_same_picture_keeps_the_last_frame_and_a_new_picture_does_not(self):
        self.dst.write(b'aaaabbbb')
        self.assertTrue(self.wait(lambda: self.q.count == 2))
        self.q.take(time.monotonic())
        self.q.clear(keep_last=True)
        self.assertEqual(self.q.waiting(), 0)
        self.assertEqual(self.q.take(time.monotonic()), b'aaaa')
        self.q.clear()
        self.assertIsNone(self.q.take(time.monotonic()))

    def test_a_drain_waiting_on_a_full_queue_ends_when_it_is_stopped(self):
        self.dst.write(b'aaaabbbbcccc')
        self.assertTrue(self.wait(lambda: self.q.count == 2))
        self.stop.set()
        self.drain.join(timeout=2)
        self.assertFalse(self.drain.is_alive(), 'stopped with the decoder still running')


def _picture(name='Small one', live=True):
    return SimpleNamespace(buffer=engine.PictureBuffer(), words=('', ''), live=live, _asking=False,
                           pane_writes=1, pane=pip.Pane(pip.PANE_LIVE if live else pip.PANE_BUSY, None, name),
                           session=SimpleNamespace(channel_id=7, channel_name=name, account_id=3))


def _combined():
    pair = SimpleNamespace(pictures={pip.ROLE_MAIN: _picture('Big one'), pip.ROLE_INSET: _picture()})
    session = SimpleNamespace(id='v1', feed_id=9, label='PiP 1', client='192.168.1.23', app=None, live=True)
    c = engine.Combined(session, pair, False, pip_geometry(PIP_LAYOUT_CORNER), '/dev/dri/x', {})
    c.small.buffer.mark()
    return c


class SmallWindowTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-11-30: what a play does about its small picture, and says of it."""

    def test_the_decoder_starts_before_the_combiner_so_the_head_start_is_not_a_card(self):
        c = _combined()
        order = []
        c._rebuild_decoder = lambda want: order.append(('decoder', want))
        c._rebuild_combiner = lambda want, why: order.append(('combiner', want))
        c._rebuild_both(('live', 1), ('live', 2))
        self.assertEqual(order, [('decoder', ('live', 2)), ('combiner', ('live', 1))])

    def test_a_small_picture_far_behind_its_stream_is_restarted_only_while_the_combiner_takes_frames(self):
        c = _combined()
        buf = c.small.buffer
        c._small_reader = buf.reader()
        buf.append(b'x', now=100.0)
        buf.append(b'x', now=100.0 + engine.SMALL_BEHIND_SECONDS + 1)
        now = time.monotonic()
        self.assertIsNone(c._small_trouble(now), 'the combiner waits on its big picture: by design')
        c._paced_at = now
        what, behind = c._small_trouble(now)
        self.assertEqual((what, round(behind)), ('behind', round(engine.SMALL_BEHIND_SECONDS + 1)))

    def look(self, c, at):
        c._paced_at = at
        return c._small_trouble(at)

    def test_a_decoder_putting_out_nothing_while_its_stream_arrives_is_stuck(self):
        c = _combined()
        buf = c.small.buffer
        stuck = engine.DECODER_STUCK_SECONDS
        self.assertIsNone(self.look(c, 1000.0), 'the first look marks where it is')
        self.assertIsNone(self.look(c, 1000.0 + stuck + 1),
                          "its stream did not arrive either: the picture's own stall, not the decoder's")
        # The stream comes back after that pause: the decoder has the whole time from then.
        buf.append(b'x' * 100, now=1007.5)
        self.assertIsNone(self.look(c, 1007.6), 'just back from a pause is not stuck')
        self.assertIsNone(self.look(c, 1007.6 + stuck - 0.5))
        buf.append(b'x' * 100, now=1013.0)
        what, seconds = self.look(c, 1007.6 + stuck + 1)
        self.assertEqual((what, round(seconds)), ('stuck', round(stuck + 1)))
        c.frames._q.append(b'f' * c.frame_bytes)
        self.assertIsNone(self.look(c, 1007.6 + stuck + 1), 'a frame is waiting')

    def test_a_frame_put_out_ends_a_run_of_deaths(self):
        c = _combined()
        c.decoder_deaths = engine.DECODER_MAX_DEATHS - 1
        self.assertIsNone(self.look(c, 1000.0))
        c.frames.count += 1
        self.assertIsNone(self.look(c, 1000.5))
        self.assertEqual(c.decoder_deaths, 0, 'DECODER_MAX_DEATHS is in a row')

    def test_no_back_line_for_a_small_picture_that_was_still_on_its_first_ask(self):
        c = _combined()
        small = c.small
        small.live, small._asking, small.pane_writes = False, True, 0
        small.pane = pip.Pane(pip.PANE_BUSY, None, '')
        with mock.patch.object(feed, '_queue_play') as queued:
            c._note_small()
            small.live, small._asking, small.pane_writes = True, False, 1
            small.pane = pip.Pane(pip.PANE_LIVE, None, 'Small one')
            c._note_small()
            self.assertEqual(queued.call_args_list, [], 'its start is not its coming back')
            small.live = False
            small.pane = pip.Pane(pip.PANE_RECONNECTING, None, 'Small one', why='its stream stopped')
            c._note_small()
        self.assertEqual(queued.call_count, 1, 'a real stop still has its line')

    def test_a_running_combiner_is_never_handed_frames_of_a_new_layouts_size(self):
        """dev/docs/BUGS.md 2026-12-07: a layout save replaced the play's layout and frame queue
        at once, and the pacer of the combiner still running read both live, so until the
        rebuild it wrote frames of the new size into a pipe read at the old size."""
        c = _combined()
        old = c.geometry
        new = pip_geometry(PIP_LAYOUT_CORNER, 'br', 'l')
        self.assertNotEqual(pip_frame_bytes(old), pip_frame_bytes(new))
        c.set_geometry(new)
        c.frames._q.append(b'f' * pip_frame_bytes(new))     # the new decoder's first frame
        now = time.monotonic()
        frame = c._frame(old, now)                           # the old combiner's pacer
        self.assertEqual(len(frame), pip_frame_bytes(old), 'its card, at the size it reads')
        self.assertEqual(c.frames.waiting(), 1, 'the new layout\'s frame is not taken from it')
        self.assertEqual(c._frame(new, now), b'f' * pip_frame_bytes(new))

    def test_a_cards_words_are_counted_as_it_is_written(self):
        c = _combined()
        frame = c._frame(c.geometry, time.monotonic())
        self.assertEqual(len(frame), c.frame_bytes)
        self.assertEqual((c.written, c.cards, c.card_words), (1, 1, {engine.SMALL_STARTING: 1}))

    def test_the_end_says_what_the_small_window_showed_and_a_long_card_goes_to_recent_plays(self):
        fps = pip_geometry(PIP_LAYOUT_CORNER).small_fps
        cases = (({engine.SMALL_RECONNECTING: 20 * fps, 'Paused for a recording': 10 * fps}, feed.REASON_CLIENT_GONE, 1),
                 ({engine.SMALL_STARTING: 4 * fps, 'Paused for a recording': 30 * fps}, feed.REASON_CLIENT_GONE, 0),
                 ({engine.SMALL_RECONNECTING: 20 * fps}, feed.REASON_SHUTDOWN, 0))
        for cards, reason, lines in cases:
            with self.subTest(cards=cards, reason=reason):
                c = _combined()
                c.small.buffer.append(b'x' * 2000, now=100.0)
                c.small.buffer.append(b'x' * 2000, now=104.0)
                c.written, c.card_words = 40 * fps, dict(cards)
                with mock.patch.object(feed, '_queue_play') as queued, \
                        self.assertLogs('app.pip_engine', 'INFO') as said:
                    c._say_how_small_went(reason)
                self.assertIn('its small window (Small one) over 40.0s of picture: on its card', said.output[0])
                self.assertIn("The small picture's stream: 3.9 KB arrived, at most 4.0s apart, 1 waits over 1s",
                              said.output[0])
                self.assertEqual(queued.call_count, lines)
                if lines:
                    entry = queued.call_args[0][1]
                    self.assertEqual((entry['kind'], entry['reason']), (FEED_PLAY_PICTURE, FEED_PICTURE_CARD))
                    self.assertIn('was on its card for 20s of 40s', entry['message'])
                    self.assertIn('at most 4.0s apart', entry['message'])


class CardFrameTests(unittest.TestCase):
    def test_a_card_is_one_nv12_frame_of_the_windows_size_in_tv_range(self):
        frame = engine.card_frame('Paused for a recording', 480, 270)
        self.assertEqual(len(frame), 480 * 270 * 3 // 2)
        luma, chroma = frame[:480 * 270], frame[480 * 270:]
        self.assertGreaterEqual(min(luma), 16)
        self.assertLessEqual(max(luma), 235)
        self.assertGreater(max(luma), 180, 'the words are drawn light')
        self.assertLess(luma[0], 60, 'on a dark ground')
        self.assertTrue(all(100 < c < 156 for c in chroma[:64]), 'the ground is near neutral')

    def test_different_words_are_different_frames_and_the_same_words_are_drawn_once(self):
        a = engine.card_frame('Reconnecting', 640, 360)
        self.assertIsNot(a, engine.card_frame('Starts at 4:25 PM', 640, 360))
        self.assertNotEqual(a, engine.card_frame('Starts at 4:25 PM', 640, 360))
        self.assertIs(a, engine.card_frame('Reconnecting', 640, 360))

    def test_long_words_wrap_inside_the_window(self):
        frame = engine.card_frame('Paused: the big picture needed its connection', 480, 270)
        rows = [frame[y * 480:(y + 1) * 480] for y in range(270)]
        lit = [y for y, row in enumerate(rows) if max(row) > 150]
        self.assertGreater(lit[-1] - lit[0], 270 // 9 * 1.5, 'more than one line of words')
        self.assertTrue(all(max(row[:12]) < 60 and max(row[-12:]) < 60 for row in rows), 'none at the edges')


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg not available')
class ProbePictureTests(unittest.TestCase):
    CFG = {'ffmpeg': {'path': 'ffmpeg'}}

    def _ts(self, size, extra=()):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        path = os.path.join(d, 'x.ts')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc=size={size}:rate=25',
                        '-t', '2', '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                        *extra, '-f', 'mpegts', path], check=True, timeout=120)
        with open(path, 'rb') as fh:
            return fh.read()

    def test_the_streams_own_matrix_wins_and_an_untagged_one_goes_by_its_size(self):
        self.assertEqual(engine.probe_picture(self.CFG, self._ts('320x240')), (nz.MATRIX_BT601, False))
        self.assertEqual(engine.probe_picture(self.CFG, self._ts('1280x720')), (nz.MATRIX_BT709, False))
        tagged = self._ts('320x240', ('-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709'))
        self.assertEqual(engine.probe_picture(self.CFG, tagged), (nz.MATRIX_BT709, False))

    def test_an_interlaced_stream_is_named_interlaced(self):
        data = self._ts('720x576', ('-flags', '+ilme+ildct', '-top', '1', '-x264opts', 'tff=1'))
        self.assertEqual(engine.probe_picture(self.CFG, data), (nz.MATRIX_BT601, True))

    def test_bytes_that_are_no_stream_are_bt709_and_not_interlaced_and_nothing_raises(self):
        self.assertEqual(engine.probe_picture(self.CFG, b'\x00' * 4096), (nz.MATRIX_BT709, False))
        self.assertEqual(engine.probe_picture({'ffmpeg': {'ffprobe_path': '/nowhere/ffprobe'}}, b'x'),
                         (nz.MATRIX_BT709, False))


def _trial(rc, tail=''):
    calls = []

    def run(ffmpeg_path, device, *a):
        calls.append((ffmpeg_path, device))
        return rc, tail
    run.calls = calls
    return run


class GpuOverlayTrialTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)
        toolchain.reset_cache()
        self.addCleanup(toolchain.reset_cache)

    def test_the_trial_lays_one_uploaded_picture_over_another_and_encodes_it(self):
        cmd = toolchain.gpu_overlay_trial_cmd('ffmpeg', DEVICE)
        self.assertEqual(cmd[cmd.index('-vaapi_device') + 1], DEVICE)
        graph = cmd[cmd.index('-filter_complex') + 1]
        self.assertEqual(graph.count('hwupload'), 2)
        self.assertIn('overlay_vaapi', graph)
        self.assertIn('h264_vaapi', cmd)
        self.assertEqual(cmd[-3:], ['-f', 'null', '-'])

    def test_a_pass_is_cached_and_a_failure_is_asked_again(self):
        ok = _trial(0)
        with mock.patch.object(toolchain, '_run_gpu_overlay_trial', ok):
            first = toolchain.check_gpu_overlay('ffmpeg', DEVICE)
            second = toolchain.check_gpu_overlay('ffmpeg', DEVICE)
        self.assertTrue(first.ok and second.ok and second.cached)
        self.assertEqual(len(ok.calls), 1)
        toolchain.reset_cache()
        bad = _trial(234, 'No such filter: overlay_vaapi')
        with mock.patch.object(toolchain, '_run_gpu_overlay_trial', bad):
            one = toolchain.check_gpu_overlay('ffmpeg', DEVICE)
            toolchain.check_gpu_overlay('ffmpeg', DEVICE)
        self.assertFalse(one.ok)
        self.assertIn('overlay_vaapi', one.error)
        self.assertEqual(len(bad.calls), 2)

    def test_an_encode_pass_is_never_read_as_an_overlay_pass(self):
        with mock.patch.object(toolchain, '_run_gpu_trial', _trial(0)):
            toolchain.check_gpu_encoder('ffmpeg', DEVICE, 'h264', report=False)
        bad = _trial(1, 'overlay failed')
        with mock.patch.object(toolchain, '_run_gpu_overlay_trial', bad):
            self.assertFalse(toolchain.check_gpu_overlay('ffmpeg', DEVICE).ok)
        self.assertEqual(len(bad.calls), 1)

    def _state(self, device_exists=True, encode=0, overlay=0, tail=''):
        cfg = cfgmod._deep_merge(cfgmod.load_config(), {'recording': {'post_process': {'vaapi_device': DEVICE}}})
        with mock.patch.object(engine.os.path, 'exists', return_value=device_exists), \
                mock.patch.object(toolchain, '_run_gpu_trial', _trial(encode, tail)), \
                mock.patch.object(toolchain, '_run_gpu_overlay_trial', _trial(overlay, tail)):
            return engine.gpu_state(cfg), engine.gpu_notice(cfg)

    def test_the_engine_combines_only_when_the_device_is_there_and_passes_both_trials(self):
        self.assertEqual(self._state(), ((DEVICE, ''), ''))
        (device, why), _notice = self._state(device_exists=False)
        self.assertEqual(device, '')
        self.assertIn('no GPU device', why)
        toolchain.reset_cache()
        (device, why), notice = self._state(encode=1, tail='Failed to open the VA display')
        self.assertEqual(device, '')
        self.assertIn('test encode', why)
        self.assertEqual(notice, why, 'the page says what the last tune-in found, and runs nothing')
        toolchain.reset_cache()
        (device, why), notice = self._state(overlay=1, tail='No such filter: overlay_vaapi')
        self.assertEqual(device, '')
        self.assertIn('combining two pictures', why)
        self.assertIn('overlay_vaapi', notice)

    def test_a_passing_gpu_is_tried_once_however_often_a_play_asks(self):
        """Characterization (dev/changelog/1737): a card play asks gpu_state() at every
        re-check and every tune-in asks it too, and the two trials' passes are kept for the
        life of the process (toolchain._gpu_trial), so the asking spawns nothing after the
        first pass. A cache dropped here would put two GPU processes on every 30 s re-check."""
        cfg = cfgmod._deep_merge(cfgmod.load_config(), {'recording': {'post_process': {'vaapi_device': DEVICE}}})
        encode, overlay = _trial(0), _trial(0)
        with mock.patch.object(engine.os.path, 'exists', return_value=True), \
                mock.patch.object(toolchain, '_run_gpu_trial', encode), \
                mock.patch.object(toolchain, '_run_gpu_overlay_trial', overlay):
            answers = [engine.gpu_state(cfg) for _ in range(5)]
        self.assertEqual(answers, [(DEVICE, '')] * 5)
        self.assertEqual((len(encode.calls), len(overlay.calls)), (1, 1))

    def test_a_conversion_running_does_not_stop_a_play_combining(self):
        """Characterization: the engine asks nothing about conversions today, so this passes
        until someone makes it yield as the browser preview does, which is the decision it
        holds (dev/docs/DESIGN-pip-channels.md 7.3)."""
        import app.postprocessor as pp
        with mock.patch.object(pp, 'has_active_conversion', return_value=True):
            self.assertEqual(self._state()[0], (DEVICE, ''))

    def test_the_pages_notice_starts_no_process(self):
        cfg = cfgmod._deep_merge(cfgmod.load_config(), {'recording': {'post_process': {'vaapi_device': DEVICE}}})
        run = _trial(1, 'x')
        with mock.patch.object(engine.os.path, 'exists', return_value=True), \
                mock.patch.object(toolchain, '_run_gpu_trial', run), \
                mock.patch.object(toolchain, '_run_gpu_overlay_trial', run):
            self.assertEqual(engine.gpu_notice(cfg), '')
        self.assertEqual(run.calls, [])

    # -- Readiness ---------------------------------------------------------------------------

    def _ctx(self, device=DEVICE, found=True):
        cfg = cfgmod._deep_merge(cfgmod.load_config(), {'recording': {'post_process': {'vaapi_device': device}}})
        return SimpleNamespace(cfg=cfg, tools={'ffmpeg': {'found': found, 'path': '/x/ffmpeg'}})

    def _pip(self):
        import app.pip_channels as pip
        from app.database import PipChannel
        from app import db
        db.session.add(PipChannel(name='PiP 1', layout='corner', corner='br', size='m'))
        db.session.commit()
        return pip

    def test_with_no_pip_channel_the_check_is_ready_and_starts_nothing(self):
        run = _trial(1, 'x')
        with mock.patch.object(toolchain, '_run_gpu_overlay_trial', run):
            got = readiness._check_gpu_overlay(self._ctx())
        self.assertEqual(got.status, readiness.READY)
        self.assertIn('Not in use', got.found)
        self.assertEqual(run.calls, [])

    def test_with_a_pip_channel_a_pass_is_ready_and_a_failure_needs_attention_and_says_what_plays(self):
        self._pip()
        with mock.patch.object(readiness.os.path, 'exists', return_value=True):
            with mock.patch.object(toolchain, '_run_gpu_overlay_trial', _trial(0)):
                got = readiness._check_gpu_overlay(self._ctx())
            self.assertEqual(got.status, readiness.READY)
            self.assertIn(DEVICE, got.found)
            toolchain.reset_cache()
            with mock.patch.object(toolchain, '_run_gpu_overlay_trial', _trial(1, 'No such filter')):
                got = readiness._check_gpu_overlay(self._ctx())
        self.assertEqual(got.status, readiness.ATTENTION)
        self.assertIn('big picture alone', got.found)
        self.assertIn('No such filter', got.found)

    def test_with_a_pip_channel_and_no_device_it_needs_attention_without_a_trial(self):
        self._pip()
        run = _trial(0)
        with mock.patch.object(readiness.os.path, 'exists', return_value=False), \
                mock.patch.object(toolchain, '_run_gpu_overlay_trial', run):
            got = readiness._check_gpu_overlay(self._ctx())
        self.assertEqual(got.status, readiness.ATTENTION)
        self.assertIn('no GPU device', got.found)
        self.assertEqual(run.calls, [])

    def test_the_check_is_registered_on_demand(self):
        check = next(c for c in readiness.CHECKS if c.id == 'gpu_overlay')
        self.assertEqual(check.cost, readiness.ON_DEMAND)


class CombinerEdgeTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-06 @ 08:38 PM: a combiner that never sent a byte was restarted every 20 s
    for good; a rebuild that waited out a move to the card killed the card's clip; a combiner
    that died with no big picture to build on raised; a decoder that could not start left its
    stderr spool behind."""

    def test_a_combiner_that_never_sent_anything_died_in_its_first_seconds(self):
        combined = mock.Mock()
        proc = mock.Mock()
        proc.poll.return_value = None
        session = SimpleNamespace(combined=combined, launched_mono=100.0)
        engine.check(session, proc, 100.0 + feed.CONNECT_TIMEOUT_SECONDS + 1, feed.STATE_STARTING)
        self.assertEqual(combined.combiner_died.call_args.kwargs, {'worked_until': 100.0})

    def test_a_rebuild_does_not_stop_what_a_play_that_left_is_playing(self):
        c = _combined()
        c.session.combined = None           # the play went to its card
        c.session._finishing = False
        c._stop_combiner = mock.Mock()
        c._rebuild_combiner((engine.INPUT_LIVE, 1), '')
        self.assertEqual(c._stop_combiner.call_count, 0)

    def test_a_combiner_that_dies_with_no_big_picture_to_build_waits_for_one(self):
        c = _combined()
        proc = object()
        c.session.proc = proc
        c.session.stderr_path = ''
        c.big_now = None
        c._want_big = lambda: None
        c._start_job = lambda job, args: job(*args)
        c._rebuild_combiner = mock.Mock()
        c._go_alone = mock.Mock()
        c.combiner_died(proc, 'the combining ffmpeg exited with code 1')
        self.assertEqual((c._rebuild_combiner.call_count, c._go_alone.call_count), (0, 0))

    def test_a_decoder_that_cannot_start_leaves_no_stderr_spool(self):
        c = _combined()
        c.session._finishing = False
        made = []
        real = tempfile.mkstemp

        def mkstemp(*a, **k):
            fd, path = real(*a, **k)
            made.append(path)
            return fd, path
        with mock.patch.object(engine, 'probe_picture', return_value=(None, False)), \
                mock.patch.object(engine, 'build_decoder_cmd', return_value=['ffmpeg']), \
                mock.patch.object(engine.tempfile, 'mkstemp', side_effect=mkstemp), \
                mock.patch.object(engine.subprocess, 'Popen', side_effect=OSError('no ffmpeg')), \
                mock.patch.object(feed, '_note_once'):
            c._rebuild_decoder((engine.INPUT_LIVE, 1))
        self.assertEqual(len(made), 1)
        self.assertFalse(os.path.exists(made[0]))


if __name__ == '__main__':
    unittest.main()
