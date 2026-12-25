"""Each stream fault as ffmpeg meets it: the recorder's own argv on the ffmpeg this app ships,
pointed at the simulator, showing the signature the changelog measured on a real feed or a
real capture (DESIGN-simulator.md §3.11, §7).

Characterization tests of the simulator against those measurements, not guards for a past
defect: what ChannelBin does about each fault is the capture tier's. The checks that need
minutes of real time - a 256 KiB write cadence, a replay after a read timeout - are
dev/tools/sim_stream_signatures.py's, reported in dev/changelog/1221.
"""
import copy
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import _DEFAULTS  # noqa: E402
from app.proc_utils import build_capture_cmd, build_relay_cmd, read_reconnect_jumps  # noqa: E402
from sim import serve_for_test  # noqa: E402

from tests.support.sim_streams import library, live_ids, origin, stream_world  # noqa: E402

AUDIO_PID = 0x101
TIMED_OUT = 'Error opening input: Connection timed out'


def at(seconds: float) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(seconds=seconds)


def audio_of(packet: bytes) -> bytes:
    """The AAC one of the test loop's transport packets carries."""
    if ((packet[1] & 0x1F) << 8 | packet[2]) != AUDIO_PID or not packet[3] & 0x10:
        return b''
    body = packet[4 + (1 + packet[4] if packet[3] & 0x20 else 0):]
    return body[9 + body[8]:] if packet[1] & 0x40 else body


def audio_missing(data: bytes):
    """After each packet of the test loop's `data`: how many bytes the ADTS frame being sent
    still lacks, 0 between frames or before its length has been sent."""
    es = bytearray()
    for i in range(0, len(data), 188):
        es += audio_of(data[i:i + 188])
        lacks = 0
        while len(es) >= 7:
            size = (es[3] & 3) << 11 | es[4] << 3 | es[5] >> 5
            if size > len(es):
                lacks = size - len(es)
                break
            del es[:size]
        yield lacks


class _Capture(unittest.TestCase):
    backend = {}
    extra = ()

    def setUp(self):
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            self.skipTest('ffmpeg and ffprobe are needed')
        self.lib = library(*self.extra)
        self.world = stream_world(**self.backend)
        self.sim = serve_for_test(self, self.world, content=self.lib)
        self.ids = live_ids(self.world)
        self.sid = self.ids[0]
        self.url = self.sim.stream_urls('cove-tv', 'reeduser')[self.sid]
        self.label = f'cove:{self.sid}'
        self.dir = tempfile.mkdtemp(prefix='sim-signature-')
        self.addCleanup(shutil.rmtree, self.dir, True)

    def argv(self, url, seconds=0, read_timeout=1, keep_video_track=True):
        cfg = copy.deepcopy(_DEFAULTS)
        cfg['ffmpeg']['read_timeout_seconds'] = read_timeout
        out = os.path.join(self.dir, f'capture-{time.monotonic_ns()}.ts')
        return build_capture_cmd(cfg, url, out, seconds, pace_realtime=False,
                                 keep_video_track=keep_video_track), out

    def capture(self, url=None, seconds=0, *, read_timeout=1, keep_video_track=True,
                stop_after=30.0, grace=5.0, argv=None):
        """Run a capture to its end or for `stop_after` seconds, whichever comes first.
        Returns (exit code, stderr, output bytes, wall seconds). stderr goes to a file, never
        a pipe (dev/changelog/430)."""
        if argv is None:
            argv, out = self.argv(url or self.url, seconds, read_timeout, keep_video_track)
        else:
            out = argv[-1]
        err_path = os.path.join(self.dir, f'stderr-{time.monotonic_ns()}.txt')
        started = time.monotonic()
        with open(err_path, 'wb') as err:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=err)
            try:
                rc = proc.wait(stop_after)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    rc = proc.wait(grace)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    rc = proc.wait()
        with open(err_path, encoding='utf-8', errors='replace') as f:
            text = f.read()
        size = os.path.getsize(out) if os.path.exists(out) else 0
        return rc, text, size, time.monotonic() - started

    def progress(self, text) -> list:
        """(frame, seconds) from each progress line."""
        out = []
        for frame, h, m, s in re.findall(r'frame=\s*(\d+).*?time=(\d+):(\d+):([\d.]+)', text):
            out.append((int(frame), int(h) * 3600 + int(m) * 60 + float(s)))
        return out


class OpenSignatureTests(_Capture):
    extra = ('test_tiny_black',)

    def test_405_at_open_ends_the_capture_with_nothing(self):
        """dev/changelog/436: `HTTP error 405 Method Not Allowed` at input open, exit 8, zero
        bytes, on every attempt."""
        self.sim.inject('refuse_at_open', self.label)
        for _ in range(2):
            rc, text, size, _ = self.capture(seconds=4)
            self.assertEqual((rc, size), (8, 0))
            self.assertIn('HTTP error 405 Method Not Allowed', text)
            self.assertIn('Server returned 4XX Client Error, but not one of 40{0,1,3,4}', text)

    def test_a_first_byte_slower_than_the_read_timeout_fails_the_open(self):
        """dev/changelog/958: -rw_timeout bounds the first read, and ffmpeg does not reconnect
        out of a timed-out open."""
        # ffmpeg gives up about 0.1 s past the read timeout. Each delay sits seconds from that
        # edge, because a loaded box eats into the margin from both sides: the simulator
        # answers late, and a starved ffmpeg can wake to an answer that came after its
        # deadline. A 0.5 s delay against a 1 s timeout went red in a full suite run
        # (dev/changelog/1328).
        f = self.sim.inject('slow_first_byte', self.label, seconds=6.0)
        rc, text, size, _ = self.capture(seconds=3, read_timeout=3)
        self.assertNotEqual(rc, 0)
        self.assertEqual(size, 0)
        self.assertIn(TIMED_OUT, text)
        self.sim.clear(f)
        self.sim.inject('slow_first_byte', self.label, seconds=0.5)
        rc, text, size, _ = self.capture(seconds=3, read_timeout=3)
        self.assertEqual(rc, 0)
        self.assertGreater(size, 0)

    def test_no_answer_at_open_times_the_open_out(self):
        """3.7% of prod's health checks: the server never answered."""
        self.sim.inject('no_answer', self.label)
        rc, text, size, _ = self.capture(seconds=3)
        self.assertNotEqual(rc, 0)
        self.assertEqual(size, 0)
        self.assertIn(TIMED_OUT, text)

    def test_the_placeholder_drains_in_seconds_and_exits_0(self):
        """dev/changelog/957 and dev recording 2's stderr: 600 s of clip in about 5 to 7 s,
        then two reconnects at its last byte that read End of file, then an I/O error and
        exit 0."""
        self.sim.inject('placeholder', self.label, profile='test_tiny_black')
        rc, text, size, wall = self.capture()
        self.assertEqual(rc, 0)
        length = next(r.bytes for r in self.sim.ledger.entries(endpoint='stream')
                      if r.status == 200 and 'the placeholder clip ended' in r.note)
        # Answered as a file, the clip is seekable, so ffmpeg reads its tail at open for the
        # duration and logs two reconnects there too; the real tail kept starts after it.
        after_open = text.split('Press [q]')[1]
        self.assertIn('Duration: 00:10:00.0', text)
        self.assertEqual(re.findall(r'Will reconnect at (\d+) in (\d) second\(s\), '
                                    r'error=End of file', after_open),
                         [(str(length), '0'), (str(length), '1')])
        self.assertIn('Error during demuxing: Input/output error', after_open)
        self.assertAlmostEqual(self.progress(text)[-1][1], 600.0, delta=0.5)
        self.assertGreater(wall, 4.0)
        self.assertLess(wall, 12.0)


class StreamSignatureTests(_Capture):
    def test_a_silent_socket_is_repaired_by_a_reconnect_inside_the_capture(self):
        """dev/changelog/958: `Will reconnect at N in 0 second(s), error=Connection timed out`,
        and the capture carries on."""
        self.sim.inject('silent_socket', self.label, after_bytes=300_000, times=1)
        rc, text, size, _ = self.capture(seconds=6)
        sent = 300_000 // 188 * 188
        self.assertEqual(rc, 0)
        self.assertIn(f'Will reconnect at {sent} in 0 second(s), error=Connection timed out',
                      text)
        self.assertGreater(size, sent)

    def test_a_connection_closed_mid_stream_reads_as_prods_capture_tails_did(self):
        """Prod's DIAGNOSTICS tails (dev/changelog/430): `Stream ends prematurely` then
        `Will reconnect ... error=Input/output error`."""
        self.sim.inject('close_mid_stream', self.label, after_bytes=300_000, times=1)
        rc, text, _, _ = self.capture(seconds=6)
        sent = 300_000 // 188 * 188
        self.assertEqual(rc, 0)
        self.assertIn(f'Stream ends prematurely at {sent}, should be 18446744073709551615',
                      text)
        self.assertIn(f'Will reconnect at {sent} in 0 second(s), error=Input/output error', text)

    def test_a_feed_that_keeps_dropping_reconnects_inside_one_capture(self):
        """Recording 32's capture (dev/docs/BUGS.md 2026-11-03): several drops in one ffmpeg, each
        answered from the buffer, which ffmpeg logs as a closed backward jump."""
        self.sim.inject('keeps_dropping', self.label, after_bytes=250_000)
        _, text, _, _ = self.capture(stop_after=15.0)
        self.assertGreater(text.count('Will reconnect at'), 1, text[-1500:])
        self.assertIn('timestamp discontinuity', text)

    def test_a_frozen_feed_is_sent_again_on_every_reconnect(self):
        """dev/changelog/1825: ffmpeg's own reconnect fetches the frozen stretch again and
        again inside one process, and closes each backward jump as a replay of the same length -
        the shape an IPTV output play showed about ten times."""
        self.sim.inject('frozen_feed', self.label, start=at(-1), hold_seconds=0.5)
        _, text, _, _ = self.capture(stop_after=8.0)
        self.assertGreater(text.count('Will reconnect at'), 2, text[-1500:])
        spool = os.path.join(self.dir, 'spool.txt')
        with open(spool, 'w', encoding='utf-8') as f:
            f.write(text)
        replays = read_reconnect_jumps(spool).replays
        self.assertGreater(len(replays), 1, replays)
        self.assertLess(max(replays) - min(replays), 0.2, replays)

    def test_a_cut_that_leaves_one_stray_audio_byte_does_not_end_ffmpeg(self):
        """dev/docs/BUGS.md 2026-12-25 (dev/changelog/2324): the byte came out of the reconnect as
        an audio packet of its own, the MPEG-TS muxer refused it, and ffmpeg exited where the
        reconnect should have carried on. A recording and an IPTV output play both copy audio
        into MPEG-TS, so both are run. The feed is frozen at a cut that does it every time, since
        only about one cut in 1,600 does."""
        cfg = copy.deepcopy(_DEFAULTS)
        cfg['ffmpeg']['read_timeout_seconds'] = 1
        self.sim.inject('frozen_feed', self.label, start=self.stray_byte_moment(),
                        hold_seconds=0.5)
        for name, argv in (('recording', self.argv(self.url)[0]),
                           ('play', build_relay_cmd(cfg, self.url))):
            with self.subTest(name):
                rc, text, _, _ = self.capture(argv=argv, stop_after=3.0)
                self.assertNotIn('AAC packet too short', text)
                self.assertEqual(rc, 255, f'ffmpeg ended on its own: {text[-1500:]}')
                self.assertGreater(text.count('Will reconnect at'), 1, text[-1500:])

    def stray_byte_moment(self) -> dt.datetime:
        """The last time this channel stood at a cut whose reconnect gives ffmpeg a one-byte audio
        packet: the new connection's audio has a frame marker one byte past where the cut frame
        is filled up. Each is tried on a plain ffmpeg first, so the cut returned really ends one."""
        feed = self.sim.headend.timing(self.label, 'test_tiny')
        loop = feed.loop
        burst = int(self.world.backends['cove'].burst_seconds * 27_000_000)
        turn = feed.send_time(self.sim.headend.clock.now_ns()) // loop.L27 - 1
        first = turn * loop.n
        opening = {}        # the first audio a connection opened at a cut point is sent
        for i, lacks in enumerate(audio_missing(loop.cut(first, first + loop.n, 0))):
            sent, due = loop.send_time(first + i), loop.send_time(first + i + 1)
            if not lacks or due - sent < 27_000:    # a millisecond, to land surely between
                continue
            at_ticks = (sent + due) // 2
            start = loop.cut_packet(max(loop.cuts_through(at_ticks - burst) - 1, 0))
            if start not in opening:
                data = loop.cut(start, start + 400, 0)
                opening[start] = b''.join(audio_of(data[k:k + 188])
                                          for k in range(0, len(data), 188))
            marker = opening[start][lacks + 1:lacks + 3]
            if marker[:1] != b'\xff' or marker[1] & 0xF0 != 0xF0:
                continue
            stretch = loop.cut(start, first + i + 1, 0)
            plain = subprocess.run(
                ['ffmpeg', '-v', 'error', '-f', 'mpegts', '-i', 'pipe:0', '-map', '0:v', '-map',
                 '0:a', '-c', 'copy', '-f', 'mpegts', '-y', os.devnull],
                input=stretch * 2, capture_output=True, timeout=30)
            if b'AAC packet too short' in plain.stderr:
                ns = (at_ticks - feed.off27) * 1000 // 27
                return dt.datetime(1970, 1, 1) + dt.timedelta(microseconds=ns // 1000)
        self.fail('no cut in the test loop leaves ffmpeg a one-byte audio packet')

    def test_a_clock_going_back_after_a_reconnect_is_read_as_a_reset(self):
        """dev/docs/BUGS.md 2026-11-16 (recording 37): a provider whose clock goes back some
        time after a reconnect. ffmpeg logs the same closure for both, and only how soon after
        the reconnect it comes tells them apart; the reset was read as the reconnect's hole.

        Which stream's packet ffmpeg closes first is the box's timing, not the feed's: under
        load the reconnect, and the reset, are each sometimes closed once per stream, the
        second closure a hole as long as the first (6 and 2 of 44 runs with five busy
        loops on four cores, dev/changelog/1604). Either way there is one replay and one reset."""
        self.sim.inject('close_mid_stream', self.label, after_bytes=300_000, times=1)
        self.sim.inject('timestamp_jump', self.label, start=at(7), seconds=-30)
        _, text, _, _ = self.capture(stop_after=13.0)
        self.assertEqual(text.count('Will reconnect at'), 1, text[-1500:])
        spool = os.path.join(self.dir, 'spool.txt')
        with open(spool, 'w', encoding='utf-8') as f:
            f.write(text)
        jumps = read_reconnect_jumps(spool)
        self.assertEqual(len(jumps.replays), 1, jumps)
        self.assertLessEqual(len(jumps.holes), 1, jumps)
        for hole in jumps.holes:
            self.assertAlmostEqual(hole, jumps.replays[0], delta=1.0, msg=jumps)
        self.assertEqual(len(jumps.resets), 1, jumps)
        self.assertAlmostEqual(jumps.resets[0], 30.0, delta=0.2)
        self.assertIn(jumps.reset_holes, ((), jumps.resets), jumps)

    def test_hls_with_the_raw_stream_reconnect_flags_spins_on_the_playlist(self):
        """dev/changelog/195: a playlist answers EOF on every GET, so -reconnect_at_eof re-fetches
        it in a tight loop and nothing is written. The shipped argv leaves the flags off HLS."""
        hls = f'{origin(self.url)}/live/fernuser/fernpass1/{self.sid}.m3u8'
        ts_argv, out = self.argv(self.url, 6)
        self.assertIn('-reconnect_at_eof', ts_argv)
        forced = [hls if a == self.url else a for a in ts_argv]
        rc, text, size, _ = self.capture(argv=forced, stop_after=3)
        self.assertEqual(size, 0)
        self.assertGreater(text.count('error=End of file'), 20)
        self.assertIn("Skip ('#EXTM3U')", text)
        rc, text, size, _ = self.capture(hls, 3)
        self.assertEqual(rc, 0)
        self.assertGreater(size, 0)


class VideoOutSignatureTests(_Capture):
    """A 20 s burst puts a window in the channel's past where the capture reads it at once."""
    backend = {'burst_seconds': 20.0}

    def test_video_stopping_freezes_frame_and_time_on_7_1(self):
        """dev/changelog/1209, ffmpeg 7.1: frame= and time= both stop where the video did. The
        file growing in 256 KiB steps needs minutes; the dev runner checks that."""
        self.sim.inject('video_stops', self.label, start=at(-10), end=at(60))
        rc, text, _, _ = self.capture(seconds=30, stop_after=4)
        last = self.progress(text)[-1]
        # 10 s of video before the stop, plus up to one keyframe interval (2.14 s on this loop)
        # because a connection opens at the cut point before its burst.
        self.assertGreaterEqual(last[1], 9.5)
        self.assertLess(last[1], 12.8)
        self.assertLess(last[0], 12.8 * 30000 / 1001)
        tail = [p for p in self.progress(text)][-3:]
        self.assertEqual(len({p for p in tail}), 1, 'progress does not move')

    def test_connecting_while_the_video_is_out_drops_or_keeps_the_track(self):
        """dev/changelog/1210: under ffmpeg's default selection the video track has no codec
        parameters and is dropped; with -map 0:v? it is kept, with frame=0."""
        self.sim.inject('video_stops', self.label, start=at(-40), end=at(60))
        _, text, _, _ = self.capture(seconds=4, keep_video_track=False, stop_after=3, grace=1)
        self.assertIn('Could not find codec parameters for stream 0 (Video: h264', text)
        self.assertIn('unspecified size', text)
        mapping = text.split('Stream mapping:')[1].split('Press [q]')[0]
        self.assertNotIn('Stream #0:0 ->', mapping)
        _, text, _, _ = self.capture(seconds=4, keep_video_track=True, stop_after=3, grace=1)
        mapping = text.split('Stream mapping:')[1].split('Press [q]')[0]
        self.assertIn('Stream #0:0 -> #0:0 (copy)', mapping)
        frames = re.findall(r'frame=\s*(\d+)', text)
        self.assertTrue(frames)
        self.assertEqual(set(frames), {'0'}, 'the outage shows as frame=0 from the start')


if __name__ == '__main__':
    unittest.main()
