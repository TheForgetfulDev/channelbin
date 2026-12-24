"""A play's timestamps carry on across a change of source (dev/changelog/2298).

Every ffmpeg the relay starts writes its own MPEG-TS from 1.4 s. Sent as they are, the second
source of a play (a move, a failover, a waiting screen, the game after it) has timestamps behind
the first's, and ChannelBin TV's player froze on every move (dev/changelog/2297).
proc_utils.OutputClock reads the latest timestamp out of the bytes a play is sent, and the next
source's ffmpeg is told to start from there (resume_ts_args()).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

import app.connection_limits as connlim  # noqa: E402
from app import db  # noqa: E402
import app.output_feed as feed  # noqa: E402
import app.proc_utils as pu  # noqa: E402
from app.config import load_config  # noqa: E402

_HAVE_FFMPEG = shutil.which('ffmpeg') is not None and shutil.which('ffprobe') is not None
_VIDEO_PID = 0x100


def _packet(pid: int, payload: bytes, start: bool = True, stuffing: int = 0) -> bytes:
    """One 188-byte transport packet; `stuffing` bytes of adaptation field before the payload."""
    head = bytes([0x47, (0x40 if start else 0) | (pid >> 8), pid & 0xFF])
    if stuffing:
        body = bytes([0x30, stuffing]) + (b'\x00' + b'\xff' * (stuffing - 1))[:stuffing]
    else:
        body = bytes([0x10])
    out = head + body + payload
    return out + b'\xff' * (188 - len(out))


def _pes(seconds: float, stuffing: int = 0, pid: int = _VIDEO_PID) -> bytes:
    """A packet starting a PES packet whose PTS is `seconds` (taken modulo the 33-bit wrap)."""
    pts = int(round(seconds * 90000)) % (1 << 33)
    stamp = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE),
                   (pts >> 7) & 0xFF, 0x01 | ((pts << 1) & 0xFE)])
    return _packet(pid, b'\x00\x00\x01\xe0\x00\x00\x80\x80\x05' + stamp, stuffing=stuffing)


def _table() -> bytes:
    """A PAT's first packet: a payload start that is no PES packet."""
    return _packet(0, b'\x00\x00\xb0\x0d\x00\x01\xc1\x00\x00\x00\x01\xf0\x00')


def _filler() -> bytes:
    return _packet(_VIDEO_PID, b'\x00\x00\x01\xe0' * 8, start=False)


class OutputClockTests(unittest.TestCase):

    def setUp(self):
        self.clock = pu.OutputClock()
        self.source = object()
        self.clock.new_source(self.source)

    def test_nothing_sent_means_no_resume_point(self):
        self.assertEqual(self.clock.resume_at(), 0.0)

    def test_it_reads_the_latest_timestamp(self):
        self.clock.feed(_table() + _pes(1.4) + _filler() + _pes(1.5) + _pes(1.45), self.source)
        self.assertAlmostEqual(self.clock.end, 1.5, places=3)
        self.assertAlmostEqual(self.clock.resume_at(), 1.5 + pu.RESUME_GAP_SECONDS, places=3)

    def test_a_timestamp_behind_an_adaptation_field_is_read(self):
        self.clock.feed(_pes(7.25, stuffing=20), self.source)
        self.assertAlmostEqual(self.clock.end, 7.25, places=3)

    def test_packets_split_across_reads_are_put_back_together(self):
        data = _table() + _pes(2.0) + _filler() + _pes(3.0)
        for cut in (1, 100, 188, 189, 400, len(data) - 5):
            clock = pu.OutputClock()
            clock.new_source(self.source)
            clock.feed(data[:cut], self.source)
            clock.feed(data[cut:], self.source)
            self.assertAlmostEqual(clock.end, 3.0, places=3, msg=f'cut at {cut}')

    def test_a_new_source_starts_on_its_own_first_byte(self):
        self.clock.feed(_pes(2.0) + _pes(2.5)[:60], self.source)     # killed mid-packet
        other = object()
        self.clock.new_source(other)
        self.clock.feed(_pes(3.1), other)
        self.assertAlmostEqual(self.clock.end, 3.1, places=3)

    def test_another_sources_bytes_are_ignored(self):
        self.clock.feed(_pes(2.0), self.source)
        other = object()
        self.clock.new_source(other)
        self.clock.feed(_pes(9.0), self.source)      # the old reader, still draining
        self.assertAlmostEqual(self.clock.end, 2.0, places=3)

    def test_bytes_that_are_not_mpeg_ts_change_nothing_and_raise_nothing(self):
        self.clock.feed(_pes(2.0), self.source)
        self.clock.feed(b'\x00\x40' * 500, self.source)
        self.clock.feed(_pes(50.0), self.source)
        self.assertAlmostEqual(self.clock.end, 2.0, places=3)
        other = object()
        self.clock.new_source(other)
        self.clock.feed(_pes(2.6), other)
        self.assertAlmostEqual(self.clock.end, 2.6, places=3)

    def test_it_counts_on_through_the_33_bit_wrap(self):
        wrap = (1 << 33) / 90000
        for hours in (8, 16, 24):      # a long play gets there a step at a time
            self.clock.feed(_pes(hours * 3600.0), self.source)
        self.clock.feed(_pes(wrap - 1.0), self.source)
        self.clock.feed(_pes(wrap + 2.0), self.source)      # written as 2.0
        self.assertAlmostEqual(self.clock.end, wrap + 2.0, places=3)
        other = object()
        self.clock.new_source(other)
        self.clock.feed(_pes(wrap + 2.6), other)
        self.assertAlmostEqual(self.clock.end, wrap + 2.6, places=3)

    def test_a_source_that_started_over_takes_the_clock_with_it(self):
        """What was really sent last is what the next source follows."""
        self.clock.feed(_pes(40.0), self.source)
        other = object()
        self.clock.new_source(other)
        self.clock.feed(_pes(1.4) + _pes(1.6), other)
        self.assertAlmostEqual(self.clock.end, 1.6, places=3)


class ResumeArgsTests(unittest.TestCase):

    def setUp(self):
        self.cfg = load_config()

    def _offset(self, cmd):
        self.assertIn('-output_ts_offset', cmd)
        at = cmd.index('-output_ts_offset')
        self.assertLess(at, cmd.index('pipe:1'), 'an output option goes before the output')
        self.assertGreater(at, max(i for i, a in enumerate(cmd) if a == '-i'))
        return float(cmd[at + 1])

    def test_a_first_source_is_left_as_it_was(self):
        self.assertEqual(pu.resume_ts_args(0.0), [])
        self.assertNotIn('-output_ts_offset', pu.build_relay_cmd(self.cfg, 'http://h/1.ts'))
        self.assertNotIn('-output_ts_offset', pu.build_screen_play_cmd(self.cfg, '/x/clip.ts'))

    def test_the_offset_allows_for_where_the_muxer_starts(self):
        self.assertAlmostEqual(
            self._offset(pu.build_relay_cmd(self.cfg, 'http://h/1.ts', resume_at=100.0)),
            100.0 - pu.MPEGTS_FIRST_TS_SECONDS, places=3)

    def test_a_clip_and_a_combined_picture_resume_too(self):
        self.assertAlmostEqual(
            self._offset(pu.build_screen_play_cmd(self.cfg, '/x/clip.ts', resume_at=30.0)),
            30.0 - pu.MPEGTS_FIRST_TS_SECONDS, places=3)
        cmd = pu.build_pip_combiner_cmd({'ffmpeg': {'path': 'ffmpeg'}}, '/dev/dri/renderD128',
                                        pu.pip_geometry(pu.PIP_LAYOUT_CORNER, 'br', 'm'), resume_at=30.0)
        self.assertAlmostEqual(self._offset(cmd), 30.0 - pu.MPEGTS_FIRST_TS_SECONDS, places=3)


class _Built(Exception):
    pass


class AChannelThatTakesOverResumesTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-24 12:06 PM: the launch a move and a failover go through hands
    the play's clock to the command it builds."""

    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)

    def test_a_channels_ffmpeg_is_built_from_the_plays_clock(self):
        account = make_account()
        member = make_channel(account)
        db.session.commit()
        session = feed.RelaySession(
            id='resume', feed_id=1, label='ch', client='192.0.2.9', group_id=None,
            channel_id=member.id, channel_name=member.name, account_id=account.id,
            ring=feed.Ring(1024, 0), started_mono=time.monotonic(), app=self.t.app)
        old = object()
        session.clock.new_source(old)
        session.clock.feed(_pes(40.0), old)
        seen = {}

        def build(cfg, url, *a, **kw):
            seen.update(kw)
            raise _Built()

        with mock.patch.object(feed, 'build_relay_cmd', build), self.assertRaises(_Built):
            feed._launch(session, member, load_config())
        connlim.release(account.id, 'viewer', session.id)
        self.assertAlmostEqual(seen['resume_at'], 40.0 + pu.RESUME_GAP_SECONDS, places=3)


@unittest.skipUnless(_HAVE_FFMPEG, 'ffmpeg not available')
class AChangeOfSourceCarriesOnTests(unittest.TestCase):
    """Two sources through the relay's own launch, reader and ring, read back with ffprobe."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix='channelbin-clock-')
        for name, tone in (('a.ts', 440), ('b.ts', 880)):
            subprocess.run(
                ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=192x108:rate=30',
                 '-f', 'lavfi', '-i', f'sine=frequency={tone}:sample_rate=48000', '-t', '8',
                 '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '30', '-bf', '2', '-pix_fmt', 'yuv420p',
                 '-c:a', 'aac', '-f', 'mpegts', os.path.join(cls.dir, name)],
                check=True, timeout=120)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def _wait_for_bytes(self, session, more: int):
        want = session.ring.total_in + more
        deadline = time.monotonic() + 20
        while session.ring.total_in < want and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(session.ring.total_in, want, 'the clip sent nothing')

    def test_the_second_sources_timestamps_follow_the_firsts(self):
        cfg = load_config()
        session = feed.RelaySession(id='clock', feed_id=1, label='l', client='c', group_id=None,
                                    channel_id=1, channel_name='n', account_id=None,
                                    ring=feed.Ring(64 * 1024 * 1024, 0.0))
        self.addCleanup(feed._stop_current, session)
        feed._launch_clip(session, os.path.join(self.dir, 'a.ts'), cfg)
        self._wait_for_bytes(session, 100_000)
        feed._stop_current(session)
        first_end = session.clock.end
        self.assertGreater(first_end, pu.MPEGTS_FIRST_TS_SECONDS)
        feed._launch_clip(session, os.path.join(self.dir, 'b.ts'), cfg)
        self._wait_for_bytes(session, 100_000)
        feed._stop_current(session)

        joined = os.path.join(self.dir, 'joined.ts')
        with open(joined, 'wb') as out:
            while True:
                chunk = session.ring.take(0.0)
                if chunk is None:
                    break
                out.write(chunk)
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'packet=stream_index,dts_time', '-of', 'csv=p=0',
             joined], capture_output=True, text=True, timeout=60, check=True)
        last, steps = {}, {}
        for line in probe.stdout.split():
            stream, _, dts = line.partition(',')
            try:
                dts = float(dts.strip(','))
            except ValueError:
                continue
            if stream in last:
                self.assertGreaterEqual(dts, last[stream], f'stream {stream} went back in time')
                steps[stream] = max(steps.get(stream, 0.0), dts - last[stream])
            last[stream] = dts
        self.assertEqual(len(last), 2, 'a picture and a sound track')
        for stream, step in steps.items():
            # The join is the one step bigger than a frame, and it is short.
            self.assertLess(step, 1.5, f'stream {stream} skipped {step:.2f} s at the join')
        self.assertGreater(session.clock.end, first_end)


if __name__ == '__main__':
    unittest.main()
