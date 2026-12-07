"""Tier 2 - a feed that keeps delivering content faster than real time is caught DURING
the capture and the recording stops riding it.

Guards dev/docs/BUGS.md 2026-09-14 "A frozen provider feed is recorded for hours and
reported as a successful capture". Design, evidence and the measured ratios:
dev/changelog/964.

The defect: recording 19's last segment ran 2h18m, wrote 31.9 GB, kept ffmpeg's frame
counter moving and never stalled, so every liveness check the app had passed it - while
all 8h38m of the content it produced was one repeated stretch of a race, re-served at
3.76x. The watchdog measured whether the FILE was growing; nothing measured whether the
CONTENT was advancing.

No network anywhere: the stand-in capture is a local python child writing ffmpeg-shaped
progress lines into a real stderr spool, and every file is written under make_test_app's
temp dir (tests/support/netguard.py would refuse otherwise).
"""
import os
import subprocess
import sys
import json
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.config as cfgmod  # noqa: E402
import app.recorder as recorder  # noqa: E402
from app import db  # noqa: E402
from app.database import (  # noqa: E402
    CAPTURE_PACING_ENABLED, FAST_DELIVERY_DETECTED, CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION,
    STALL_DETECTED, Channel, ChannelEvent, Recording, RecordingEvent, RecordingSegment,
)
from app.proc_utils import (  # noqa: E402
    DeliveryRateMonitor, FastDelivery, FastDeliveryCheck, delivery_ratio, fast_delivery_detail,
    fast_delivery_evidence, read_capture_content_position, read_capture_progress_line,
    read_replay_seconds_since,
)
from app.recorder import RecordingState  # noqa: E402
from app.watchdog import WatchdogThread  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.watchdog import FAKE_PROGRESS_CAPTURE as _FAKE_CAPTURE  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402


class ContentPositionTests(unittest.TestCase):
    """Reading ffmpeg's content position out of a spool it is still writing."""

    def setUp(self):
        self.t = make_test_app()
        self.path = os.path.join(self.t._tmpdir, 'spool.log')

    def tearDown(self):
        self.t.cleanup()

    def _write(self, text):
        with open(self.path, 'w') as fh:
            fh.write(text)

    def test_reads_the_newest_position(self):
        self._write('frame=1 time=00:00:10.00 speed=1x\rframe=2 time=00:01:05.50 speed=1x\r')
        self.assertAlmostEqual(read_capture_content_position(self.path), 65.5, places=2)

    def test_hours_are_counted(self):
        self._write('time=02:18:41.00 speed=3.76x\r')
        self.assertAlmostEqual(read_capture_content_position(self.path), 8321.0, places=2)

    def test_a_partial_trailing_line_falls_back_to_the_last_complete_one(self):
        """A live spool's last line is often a partial write. A truncated position must
        fail to match rather than be read as a much smaller one - taking `time=00:00:4`
        for 4 seconds would invent a content position that went backwards."""
        self._write('time=00:05:00.00 speed=1x\rframe=9 time=00:0')
        self.assertAlmostEqual(read_capture_content_position(self.path), 300.0, places=2)

    def test_a_banner_only_spool_has_no_opinion(self):
        """Every spool opens with ffmpeg's banner, so an early read legitimately finds no
        position at all. That is None, never 0 - a zero would read as "no content yet"
        and anchor the window at a value that never existed."""
        self._write('ffmpeg version n7.1.5 Copyright (c) 2000-2026\n  configuration: --prefix\n')
        self.assertIsNone(read_capture_content_position(self.path))

    def test_a_missing_spool_has_no_opinion(self):
        self.assertIsNone(read_capture_content_position(
            os.path.join(self.t._tmpdir, 'nope.log')))
        self.assertIsNone(read_capture_content_position(None))

    def test_reads_the_end_of_a_long_spool(self):
        """A multi-hour capture's spool is unbounded on disk, so this seeks rather than
        reading it whole - and must still see the newest line."""
        self._write(('time=00:00:01.00 speed=1x\r' * 5000) + 'time=01:00:00.00 speed=1x\r')
        self.assertAlmostEqual(read_capture_content_position(self.path), 3600.0, places=2)


class DeliveryRatioTests(unittest.TestCase):
    """The one measurement, shared by the live detector and the post-capture disclosure."""

    def test_ratio(self):
        self.assertAlmostEqual(delivery_ratio(8321.0, 8275.0), 1.0056, places=3)
        self.assertAlmostEqual(delivery_ratio(31122.0, 8275.0), 3.7610, places=3)

    def test_unmeasurable_pairs_are_none_not_zero(self):
        """"Not measurable" is a different answer from "not fast" - a caller that treated
        them alike would fire on a zero-length window."""
        self.assertIsNone(delivery_ratio(100.0, 0))
        self.assertIsNone(delivery_ratio(100.0, -1))
        self.assertIsNone(delivery_ratio(None, 10.0))
        self.assertIsNone(delivery_ratio(100.0, None))


class DeliveryRateMonitorTests(unittest.TestCase):
    """Window mechanics, on an injected clock so no test waits on one."""

    def test_no_verdict_until_the_window_is_full(self):
        m = DeliveryRateMonitor(120)
        self.assertIsNone(m.update(0.0, now=1000.0))
        self.assertIsNone(m.update(400.0, now=1060.0))
        self.assertIsNone(m.update(790.0, now=1119.0))

    def test_a_full_window_yields_the_rolling_ratio(self):
        m = DeliveryRateMonitor(120)
        m.update(0.0, now=1000.0)
        m.update(200.0, now=1060.0)
        self.assertAlmostEqual(m.update(451.2, now=1120.0), 3.76, places=2)

    def test_the_measured_back_buffer_stays_under_the_default_trigger(self):
        """The worst per-connect back-buffer measured is 29s of content arriving at
        connect (dev/changelog/942). Over the 120s window it reads 1.24x, which is what
        makes a 1.5x trigger safe - and over 60s it would read 1.48x, which is why the
        window is not shorter."""
        m = DeliveryRateMonitor(120)
        m.update(0.0, now=0.0)
        self.assertAlmostEqual(m.update(149.0, now=120.0), 1.2417, places=3)

        short = DeliveryRateMonitor(60)
        short.update(0.0, now=0.0)
        self.assertAlmostEqual(short.update(89.0, now=60.0), 1.4833, places=3)

    def test_the_window_rolls_rather_than_averaging_from_the_start(self):
        """A feed that runs clean for an hour and then freezes must be caught on what it
        is doing now. ffmpeg's own cumulative `speed=` would still read ~1.0 here."""
        m = DeliveryRateMonitor(120)
        now = 0.0
        content = 0.0
        while now < 3600:                      # an hour at 1.0x
            now += 30.0
            content += 30.0
            m.update(content, now=now)
        for _ in range(4):                     # then 4x
            now += 30.0
            content += 120.0
            observed = m.update(content, now=now)
        self.assertAlmostEqual(observed, 4.0, places=2)

    def test_the_anchor_is_the_newest_sample_at_or_before_the_window_start(self):
        """Two ways to get this wrong, and the window has to be shorter than the sample
        history to tell them apart. Keeping every sample anchors on the FIRST one ever and
        measures a window that keeps growing (here: 300s over 100s, 3.0x). Pruning to
        "inside the window" leaves the oldest sample YOUNGER than the window and measures a
        shorter one than asked for. The rule is the newest sample at or before the window
        start - here t=50 - so the answer is 250s of content across 50s."""
        m = DeliveryRateMonitor(50)
        for i in range(0, 10):
            m.update(float(i) * 10.0, now=float(i) * 10.0)   # 1.0x for 90s
        observed = m.update(300.0, now=100.0)                # +210s of content in 10s
        self.assertAlmostEqual(observed, 5.0, places=2)

    def test_an_unreadable_sample_is_a_gap_not_a_datapoint(self):
        """Interpolating across a tick whose spool could not be read would attribute the
        missed interval's content to whichever sample landed next."""
        m = DeliveryRateMonitor(120)
        m.update(0.0, now=0.0)
        self.assertIsNone(m.update(None, now=60.0))
        self.assertAlmostEqual(m.update(240.0, now=120.0), 2.0, places=2)

    def test_reset_makes_the_window_refill_from_scratch(self):
        """What gives a restarted segment its warm-up: the reconnect's back-buffer lands
        in a window that is not yet full, so it can never be measured on its own."""
        m = DeliveryRateMonitor(120)
        m.update(0.0, now=0.0)
        self.assertAlmostEqual(m.update(600.0, now=120.0), 5.0, places=2)
        m.reset()
        self.assertIsNone(m.update(600.0, now=130.0))
        self.assertIsNone(m.update(700.0, now=200.0))


class FastDeliveryEvidenceTests(unittest.TestCase):
    """dev/changelog/1916: a verdict carries the video frame rate over its own window and
    ffmpeg's last progress line, in the same words and keys for a recording and a play."""

    def test_a_verdict_carries_the_frame_rate_over_its_window(self):
        check = FastDeliveryCheck(1.5, 120.0)
        self.assertIsNone(check.update(0.0, now=1000.0, frames=100))
        self.assertIsNone(check.update(120.0, now=1060.0, frames=3700))
        verdict = check.update(242.0, now=1121.0, frames=7360)
        self.assertEqual(round(verdict.ratio, 2), 2.0)
        self.assertEqual(round(verdict.frame_rate, 1), 60.0)

    def test_the_frames_never_decide_a_verdict_and_none_is_no_opinion(self):
        check = FastDeliveryCheck(1.5, 120.0)
        check.update(0.0, now=1000.0, frames=0)
        self.assertIsNone(check.update(121.0, now=1121.0, frames=999999), 'real time is real time')
        bare = FastDeliveryCheck(1.5, 120.0)
        bare.update(0.0, now=1000.0)
        self.assertIsNone(bare.update(242.0, now=1121.0).frame_rate)

    def test_a_count_that_went_back_and_a_reset_say_nothing(self):
        check = FastDeliveryCheck(1.5, 120.0)
        check.update(0.0, now=1000.0, frames=500)
        self.assertIsNone(check.update(242.0, now=1121.0, frames=20).frame_rate)
        check.reset()
        check.update(0.0, now=2000.0, frames=0)
        self.assertEqual(round(check.update(242.0, now=2121.0, frames=3630).frame_rate, 1), 30.0)

    def test_the_words_and_the_keys(self):
        verdict = FastDelivery(2.0, 120.0, 60.0, 'frame= 7260 fps= 60 time=00:04:02.00 speed=2x')
        self.assertEqual(fast_delivery_detail(verdict),
                         'the feed delivered video at 2.00x real time for 120s straight, 60.0 video '
                         'frames a second')
        self.assertEqual(fast_delivery_evidence(verdict), {
            'ratio': 2.0, 'window_seconds': 120.0, 'frame_rate': 60.0,
            'ffmpeg_progress': 'frame= 7260 fps= 60 time=00:04:02.00 speed=2x'})
        bare = FastDelivery(2.0, 120.0)
        self.assertEqual(fast_delivery_detail(bare),
                         'the feed delivered video at 2.00x real time for 120s straight')
        self.assertEqual(fast_delivery_evidence(bare), {'ratio': 2.0, 'window_seconds': 120.0})

    def test_the_newest_progress_line_is_read_from_a_live_spool(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        path = os.path.join(d, 'spool')
        with open(path, 'w') as fh:
            fh.write('ffmpeg version 7.1\n'
                     'frame=  100 fps= 25 q=-1.0 size=  1kB time=00:00:04.00 speed=1x    \r'
                     'frame=  250 fps= 50 q=-1.0 size=  2kB time=00:00:10.00 speed=2x    \r')
        self.assertEqual(read_capture_progress_line(path),
                         'frame= 250 fps= 50 q=-1.0 size= 2kB time=00:00:10.00 speed=2x')
        self.assertEqual(read_capture_progress_line(os.path.join(d, 'none')), '')


class FastDeliveryHealthObservationTests(unittest.TestCase):
    """The member takes the score hit, and the hit replays."""

    def setUp(self):
        self.t = make_test_app()
        self.now = datetime.utcnow()
        self.account = seed.make_account()
        self.ch = seed.make_channel(self.account, stream_id='1', name='Member A')
        db.session.commit()
        self.rec = seed.make_recording(status='IN_PROGRESS', name='fd',
                                       channel_id=self.ch.id, started_at=self.now,
                                       start_time=self.now,
                                       stop_time=self.now + timedelta(hours=1))
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def test_observation_lands_on_the_channel_and_is_replayable(self):
        from app.health_score import apply_fast_delivery_health_observation
        from app.health_recompute import SOURCE_FAST_DELIVERY, observation_ledger

        ch = db.session.get(Channel, self.ch.id)
        ch.health_score = 100.0
        ch.health_score_sample_count = 5
        ch.health_score_updated_at = self.now
        db.session.commit()

        apply_fast_delivery_health_observation(self.t.app, self.ch.id, self.rec.id, 3,
                                               3.76, 120.0)

        db.session.expire_all()
        ch = db.session.get(Channel, self.ch.id)
        self.assertLess(ch.health_score, 100.0)

        evt = ChannelEvent.query.filter_by(
            channel_id=self.ch.id,
            event_type=CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION).one()
        self.assertIn('3.76x', evt.detail)

        ledger = observation_ledger(self.ch.id, cfgmod.load_config())
        self.assertIn(SOURCE_FAST_DELIVERY, [o.kind for o in ledger])

    def test_a_recording_with_no_channel_is_a_no_op(self):
        from app.health_score import apply_fast_delivery_health_observation
        apply_fast_delivery_health_observation(self.t.app, None, self.rec.id, 1, 3.0, 120.0)
        self.assertEqual(ChannelEvent.query.filter_by(
            event_type=CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION).count(), 0)


# Recording 32's segment 1 as ffmpeg wrote it: position, then a reconnect, then its closure.
_REPLAY_SPOOL = (
    b'frame=1 time=00:01:00.00 speed=1.6x\r'
    b'[http @ 0x1] Will reconnect at 58732392 in 0 second(s), error=Input/output error.\n'
    b'[vist#0:0/h264 @ 0x2] timestamp discontinuity (stream id=256): -23290000, new offset= 1\n'
    b'frame=1 time=00:03:43.16 speed=1.6x\r'
    b'[http @ 0x1] Will reconnect at 58732392 in 0 second(s), error=Input/output error.\n'
    b'[vist#0:0/h264 @ 0x2] timestamp discontinuity (stream id=256): -25074678, new offset= 2\n'
    b'[aist#0:1/aac @ 0x3] timestamp discontinuity (stream id=257): -25000000, new offset= 3\n'
    b'[aist#0:1/aac @ 0x3] timestamp discontinuity (stream id=257): -24000000, new offset= 4\n'
    b'frame=1 time=00:03:50.00 speed=1.6x\r')


class ReplaySecondsTests(unittest.TestCase):
    """What the delivery window leaves out (dev/docs/BUGS.md 2026-11-03)."""

    def _spool(self, raw):
        fd, path = tempfile.mkstemp()
        with os.fdopen(fd, 'wb') as fh:
            fh.write(raw)
        self.addCleanup(os.unlink, path)
        return path

    def test_a_replay_and_its_hole_count_and_only_inside_the_window(self):
        path = self._spool(_REPLAY_SPOOL)
        self.assertAlmostEqual(read_replay_seconds_since(path, 30.0), 23.29 + 25.075 + 25.0, 3)
        self.assertAlmostEqual(read_replay_seconds_since(path, 200.0), 25.075 + 25.0, 3)

    def test_a_closure_with_no_reconnect_is_not_a_replay(self):
        """A provider's clock going back is not this app's reconnect, and a feed looping that
        way is what the detector is for."""
        path = self._spool(b'frame=1 time=00:01:00.00\r[vist#0:0/h264 @ 0x2] timestamp '
                           b'discontinuity (stream id=256): -23290000, new offset= 1\n')
        self.assertEqual(read_replay_seconds_since(path, 0.0), 0.0)

    def test_a_clock_reset_long_after_a_reconnect_is_not_its_replay(self):
        """dev/docs/BUGS.md 2026-11-16 (recording 37): a clock reset later in the segment was
        subtracted from the window as the last reconnect's replay, so a feed really delivering
        fast read as not fast."""
        path = self._spool(
            b'frame=1 time=00:01:00.00 speed=1.6x\r'
            b'[http @ 0x1] Will reconnect at 58732392 in 0 second(s), error=Input/output error.\n'
            b'frame=1 time=00:01:01.00 speed=1.6x\r'
            b'frame=1 time=00:01:02.00 speed=1.6x\r'
            b'frame=1 time=00:01:03.00 speed=1.6x\r'
            b'frame=1 time=00:05:00.00 speed=1.6x\r'
            b'[vist#0:0/h264 @ 0x2] timestamp discontinuity (stream id=256): -1020400000, '
            b'new offset= 1\n'
            b'[vist#0:0/h264 @ 0x2] timestamp discontinuity (stream id=256): -30400000, '
            b'new offset= 2\n')
        self.assertEqual(read_replay_seconds_since(path, 0.0), 0.0)

    def test_a_reconnects_wait_does_not_end_its_replay(self):
        """Progress lines repeating one position while the new connection opens are not the
        capture moving on (dev/changelog/1597)."""
        path = self._spool(
            b'frame=1 time=00:01:00.00 speed=1.6x\r'
            b'[http @ 0x1] Will reconnect at 58732392 in 0 second(s), error=Input/output error.\n'
            + b'frame=1 time=00:01:00.00 speed=1.6x\r' * 30
            + b'frame=1 time=00:01:00.50 speed=1.6x\r'
            b'[vist#0:0/h264 @ 0x2] timestamp discontinuity (stream id=256): -23290000, '
            b'new offset= 1\n')
        self.assertAlmostEqual(read_replay_seconds_since(path, 0.0), 23.29, 3)

    def test_an_unreadable_spool_explains_nothing(self):
        self.assertEqual(read_replay_seconds_since('/nonexistent/spool', 0.0), 0.0)

    def test_recording_32s_window_reads_as_real_time_without_its_replay(self):
        m = DeliveryRateMonitor(120)
        m.update(0.0, now=1000.0)
        self.assertAlmostEqual(m.update(193.2, now=1120.0), 1.61, 2)
        self.assertEqual(m.anchor_position(), 0.0)
        self.assertAlmostEqual(m.ratio_without(73.2), 1.0, 2)


class WatchdogFastDeliveryTests(unittest.TestCase):
    """The whole path, driven by the real WatchdogThread against a live spool: a capture
    delivering faster than real time is stopped, said out loud, and charged to nothing that
    means something else."""

    def setUp(self):
        self.t = make_test_app()
        self.wd = None
        self.launched = []
        self.failovers = []
        self.failover_result = False
        self.captured = mock.Mock(return_value=True)
        self.state = RecordingState(current_segment_num=0)
        now = datetime.utcnow()
        self.account = seed.make_account()
        self.ch = seed.make_channel(self.account, stream_id='1', name='Member A')
        db.session.commit()
        rec = seed.make_recording(status='IN_PROGRESS', name='wdfd', channel_id=self.ch.id,
                                  started_at=now, start_time=now,
                                  stop_time=now + timedelta(hours=1))
        self.rid = rec.id
        self.seg_path = os.path.join(self.t._tmpdir, f'rec_{self.rid}_seg_000.ts')
        with open(self.seg_path, 'wb') as fh:
            fh.write(b'\x47' * 4096)
        db.session.add(RecordingSegment(recording_id=self.rid, segment_number=0,
                                        channel_id=self.ch.id, file_path=self.seg_path,
                                        started_at=now))
        db.session.commit()
        with recorder._lock:
            recorder._active[self.rid] = self.state

    def tearDown(self):
        self.state.stop_event.set()
        if self.wd is not None:
            self.wd.join(timeout=15)
        proc = self.state.process
        if isinstance(proc, subprocess.Popen) and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        with recorder._lock:
            recorder._active.pop(self.rid, None)
        self.t.cleanup()

    def _start_fake_capture(self, rate, reconnects=0, replays=False):
        path, fh = recorder._open_segment_stderr_spool(self.t.app, self.rid, 0)
        self.state.stderr_path, self.state.stderr_fh = path, fh
        args = [str(rate), str(reconnects)] + (['replays'] if replays else [])
        proc = subprocess.Popen([sys.executable, '-c', _FAKE_CAPTURE, *args],
                                stdout=subprocess.DEVNULL,
                                stderr=(fh or subprocess.DEVNULL))
        self.state.process = proc
        return proc

    def _cfg(self, ratio=1.5, window=1.0, strikes=3, early_fail=99):
        return cfgmod._deep_merge(cfgmod.load_config(), {'watchdog': {
            'poll_interval_seconds': 0.2,
            # High enough that the non-growing stand-in file cannot trip the growth
            # detector inside the test's window - this test is about the other signal.
            'stall_timeout_seconds': 600,
            'restart_delay_seconds': 0,
            'max_consecutive_failures': 99,
            'early_fail_abort_count': early_fail,
            'stall_move_count': 0,
            'placeholder_content_ratio': 0,
            'fast_delivery_ratio': ratio,
            'fast_delivery_window_seconds': window,
            'fast_delivery_strike_count': strikes,
            # The other end of the same ratio reads the same positions; off, so a disabled
            # fast detector is proved to read none (tests/test_slow_delivery.py has its own).
            'slow_delivery_ratio': 0,
        }})

    def _run(self, rate=5.0, ratio=1.5, window=1.0, strikes=3, early_fail=99, timeout=30,
             reconnects=0, on_deadline=None, replays=False):
        def _stub_launch(app, recording_id, seg_num):
            self.launched.append(seg_num)

        def _stub_failover(app, recording_id, reason, demote=False, score_departure=True):
            self.failovers.append((reason, demote, score_departure))
            return self.failover_result

        self._start_fake_capture(rate, reconnects, replays)
        # The replacement segment is never really launched here, so the reconnect wait is
        # answered rather than left to time out against a row that will never exist. Without
        # it the stub turns every retry into a failed restart, which is the harness's
        # behavior and not the watchdog's.
        with mock.patch.object(cfgmod, 'load_config',
                               return_value=self._cfg(ratio, window, strikes, early_fail)), \
             mock.patch('app.watchdog.wait_for_file_data', return_value=True), \
             mock.patch.object(recorder, '_launch_segment', _stub_launch), \
             mock.patch.object(recorder, 'failover_group_member', _stub_failover), \
             mock.patch.object(recorder, '_capture_produced_data', self.captured), \
             mock.patch('app.concatenator.do_concatenation'):
            self.wd = WatchdogThread(self.rid, self.state, self.t.app)
            self.wd.start()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                db.session.expire_all()
                seg = RecordingSegment.query.filter_by(
                    recording_id=self.rid, segment_number=0).first()
                rec = db.session.get(Recording, self.rid)
                # Closing the segment is only the first half. Waiting for the branch that
                # follows it to reach a decision as well is what keeps stop_event from
                # landing mid-restart and being read as "the recording was stopped".
                resolved = (bool(self.launched or self.failovers) or rec.status == 'FAILED'
                            or rec.gave_up_reason is not None)
                if seg.ended_at is not None and resolved:
                    break
                time.sleep(0.1)
            # Before the thread is told to stop: a negative case's chance to see the
            # watchdog still alive and polling rather than long gone.
            if on_deadline is not None:
                on_deadline()
            self.state.stop_event.set()
            self.wd.join(timeout=15)
        db.session.expire_all()
        return RecordingSegment.query.filter_by(
            recording_id=self.rid, segment_number=0).first()

    # The default detection - a 5x feed, three strikes left, nowhere asked to fail over -
    # performed ONCE for the whole class and read by five tests. Same one-expensive-fixture
    # shape as tests/test_downtime_accounting.py::_growth_stall_run: the real WatchdogThread
    # has to watch a real window fill, so each run costs ~2s and five identical runs proved
    # nothing the five separate assertions do not already prove (dev/changelog/979). The
    # assertions stay separate so a partial fix cannot pass one and be excused by another.
    # Do not inline it back into the tests; a test that needs a different rate, ratio or
    # strike count still calls _run() itself.
    _default_run = None

    def _default_detection(self):
        if WatchdogFastDeliveryTests._default_run is None:
            seg = self._run(rate=5.0)
            evt = RecordingEvent.query.filter_by(
                recording_id=self.rid, event_type=FAST_DELIVERY_DETECTED).first()
            rec = db.session.get(Recording, self.rid)
            WatchdogFastDeliveryTests._default_run = {
                'ended': seg.ended_at is not None,
                'exit_reason': seg.exit_reason,
                'event_detail': evt.detail if evt is not None else None,
                'event_extra': json.loads(evt.extra_data) if evt is not None and evt.extra_data else {},
                'event_segment': evt.segment_number if evt is not None else None,
                'observations': ChannelEvent.query.filter_by(
                    channel_id=self.ch.id,
                    event_type=CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION).count(),
                'failovers': list(self.failovers),
                'launched': list(self.launched),
                'status': rec.status,
                'pacing_events': RecordingEvent.query.filter_by(
                    recording_id=self.rid, event_type=CAPTURE_PACING_ENABLED).count(),
            }
        return WatchdogFastDeliveryTests._default_run

    def test_a_fast_feed_has_its_capture_stopped(self):
        run = self._default_detection()
        self.assertTrue(run['ended'])
        self.assertEqual(run['exit_reason'], 'FAST_DELIVERY_KILLED')

    def test_the_detection_is_announced_on_the_recording(self):
        """Failure paths must be observable - stopping a capture that was still receiving
        data is the loudest thing this watchdog does."""
        run = self._default_detection()
        self.assertIsNotNone(run['event_detail'])
        self.assertIn('real time', run['event_detail'])
        self.assertEqual(run['event_segment'], 0)

    def test_the_event_keeps_the_frame_rate_and_ffmpegs_own_line(self):
        """dev/changelog/1916: what tells video read too fast from video stamped at the
        wrong speed is kept with the verdict, since nothing can measure it afterwards."""
        extra = self._default_detection()['event_extra']
        self.assertEqual(extra['frame_rate'], 0.0, 'the stand-in counts one frame, ever')
        self.assertRegex(extra['ffmpeg_progress'], r'^frame=1 time=\d\d:\d\d:\d\d\.\d\d speed=5\.00x$')
        self.assertGreaterEqual(extra['ratio'], 1.5)
        self.assertIn('0.0 video frames a second', self._default_detection()['event_detail'])

    def test_the_event_claims_only_what_the_ratio_measured(self):
        """The ratio proves the delivery rate. It does not prove the picture is frozen,
        and the app never looks at the picture - an event asserting a diagnosis this app
        cannot make is the unexplainable number Product Principle 1 forbids, pointed the
        other way (dev/changelog/964, and the correction it carries)."""
        lowered = self._default_detection()['event_detail'].lower()
        for claim in ('frozen', 'buffer', 'repeat', 'same few seconds', 'looping'):
            self.assertNotIn(claim, lowered, f'event should not claim {claim!r}')

    def test_it_is_not_counted_as_a_stall(self):
        """One flag, one meaning. Charging this to the stall counters would file the most
        expensive failure this app has under the name of a different one, and would arm
        the stall-rate demotion on evidence that is not stalls.

        Read on the give-up path deliberately: a successful restart assigns
        consecutive_failures = 0 on its way through, which would make this assertion pass
        whatever the detection did to it."""
        self.failover_result = False
        seg = self._run(rate=5.0, strikes=1)
        rec = db.session.get(Recording, self.rid)
        self.assertEqual(rec.total_stall_count, 0)
        self.assertEqual(rec.consecutive_failures, 0)
        self.assertEqual(seg.stall_count or 0, 0)
        self.assertEqual(RecordingEvent.query.filter_by(
            recording_id=self.rid, event_type=STALL_DETECTED).count(), 0)

    def test_the_member_takes_the_score_hit(self):
        self.assertEqual(self._default_detection()['observations'], 1)

    def _run_left_alone(self, **kw):
        """_run() for a case whose verdict is "nothing happened", with the two things that
        make that a verdict rather than an absence: the watchdog was still alive and
        polling when the wait ended, and the stand-in capture had written progress for it
        to read. The bare negatives (segment open, no event) are also what a watchdog that
        never polled, a spool nothing wrote to, or a reader returning None every tick
        would produce. Returns (segment, the content positions the detector read)."""
        samples = []
        alive_at_deadline = []
        spool_bytes = []

        def _at_deadline():
            alive_at_deadline.append(self.wd.is_alive())
            # Read here, with the capture still open: stop_event hands the state to the watchdog's
            # own teardown, which closes the spool and clears this path, and on a busy machine
            # that teardown can land before anything after _run() reads it (dev/docs/BUGS.md
            # 2026-11-05).
            spool_bytes.append(os.path.getsize(self.state.stderr_path))

        def _counting(path):
            pos = read_capture_content_position(path)
            samples.append(pos)
            return pos
        with mock.patch('app.watchdog.read_capture_content_position', _counting):
            seg = self._run(on_deadline=_at_deadline, **kw)
        self.assertEqual(alive_at_deadline, [True],
                         'the watchdog was not alive when the wait ended - it never sat '
                         'through the window, it left')
        self.assertGreater(spool_bytes[0], 0,
                           'the stand-in capture wrote no progress for the detector to read')
        return seg, samples

    def test_a_real_time_feed_is_left_alone(self):
        """The detector has to sit still through an ordinary capture. 1.0x for the whole
        run is what all 26 measured long segments look like."""
        seg, samples = self._run_left_alone(rate=1.0, timeout=6)
        self.assertIsNone(seg.ended_at)
        self.assertEqual(RecordingEvent.query.filter_by(
            recording_id=self.rid, event_type=FAST_DELIVERY_DETECTED).count(), 0)
        seen = [p for p in samples if p is not None]
        self.assertGreaterEqual(
            len(seen), 5,   # window 1.0s / poll 0.2s
            f'the detector read {len(seen)} real positions - not a window\'s worth, so '
            f'"left alone" is not a verdict it reached')

    def test_a_disabled_detector_keeps_the_capture(self):
        """ratio=0 means no DeliveryRateMonitor at all, so the proof here is the other
        half: the watchdog kept polling the live capture and read no positions by design."""
        seg, samples = self._run_left_alone(rate=5.0, ratio=0, timeout=6)
        self.assertIsNone(seg.ended_at)
        self.assertEqual(RecordingEvent.query.filter_by(
            recording_id=self.rid, event_type=FAST_DELIVERY_DETECTED).count(), 0)
        self.assertEqual(samples, [], 'a disabled detector must not read positions at all')

    def test_strikes_left_means_the_same_member_is_retried(self):
        """Nothing died here, and a provider stuck re-serving its buffer has a real chance
        of coming back on a fresh connection - deliberate, see dev/changelog/964."""
        run = self._default_detection()
        self.assertEqual(run['failovers'], [])
        self.assertEqual(run['launched'], [1])
        self.assertEqual(run['status'], 'IN_PROGRESS')

    def test_the_last_strike_moves_off_the_member(self):
        self.failover_result = True
        self._run(rate=5.0, strikes=1)
        self.assertEqual(len(self.failovers), 1)
        reason, demote, score_departure = self.failovers[0]
        self.assertIn('fast-delivery', reason)
        self.assertTrue(demote)
        # The detection already wrote the member's observation, so the failover must not
        # add a second one for the same departure.
        self.assertFalse(score_departure)

    def test_nowhere_to_go_stops_the_recording_and_joins_what_it_holds(self):
        """The one place this app stops a capture that is still receiving data, and what came
        before the replay is real, so it is joined (dev/changelog/1404). The reason is its own:
        nothing failed in the sense that word carries elsewhere - the connection held, the
        bytes flowed, every restart succeeded."""
        self.failover_result = False
        self._run(rate=5.0, strikes=1)
        db.session.expire_all()
        rec = db.session.get(Recording, self.rid)
        self.assertEqual(rec.gave_up_reason, 'FAST_DELIVERY_DETECTED')
        self.assertIsNone(rec.failure_reason)

    def test_nowhere_to_go_with_nothing_captured_fails_and_names_why(self):
        self.failover_result = False
        self.captured = mock.Mock(return_value=False)
        self._run(rate=5.0, strikes=1)
        db.session.expire_all()
        rec = db.session.get(Recording, self.rid)
        self.assertEqual(rec.status, 'FAILED')
        self.assertEqual(rec.failure_reason, 'FAST_DELIVERY_DETECTED')

    def test_a_dead_stream_abort_is_not_what_this_produces(self):
        """A fast-delivery kill is never an early failure. "The feed is dead" is the one
        thing this signature proves false, and the streak it would arm ends in a
        dead-stream abort naming the wrong cause - reached first, since that trip-wire is
        checked ahead of the strike ladder.

        A real fast-delivery segment is long and fat, so no default reaches the streak.
        This one is short and small by construction, which is what makes it able to prove
        the guard rather than the numbers - and it is run with strikes REMAINING, because
        that is the only path that reaches the dead-stream check at all. Out of strikes,
        the ladder gives up and returns first, and an unguarded streak would sit there
        unnoticed until the day someone raised the strike count."""
        self.failover_result = False
        self._run(rate=5.0, strikes=3, early_fail=1)
        db.session.expire_all()
        rec = db.session.get(Recording, self.rid)
        # Not diverted: the ordinary restart ran, on the same member, with the recording
        # still going.
        self.assertEqual(self.launched, [1])
        self.assertEqual(rec.status, 'IN_PROGRESS')
        self.assertEqual(RecordingEvent.query.filter_by(
            recording_id=self.rid, event_type='RECORDING_FAILED_DEAD_STREAM').count(), 0)


    # ── A reconnect's replay is not fast delivery (dev/docs/BUGS.md 2026-11-03) ───────────

    def test_a_feed_fast_only_by_its_replays_is_left_alone(self):
        """Recording 32: 1.61x, all of it replay, and the capture it stopped had lost nothing."""
        seg, samples = self._run_left_alone(rate=5.0, replays=True, timeout=6)
        self.assertIsNone(seg.ended_at)
        self.assertEqual(RecordingEvent.query.filter_by(
            recording_id=self.rid, event_type=FAST_DELIVERY_DETECTED).count(), 0)
        self.assertEqual(ChannelEvent.query.filter_by(
            channel_id=self.ch.id,
            event_type=CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION).count(), 0)
        seen = [p for p in samples if p is not None]
        self.assertGreater(seen[-1] / 6, 1.5, 'the stand-in never read as fast')

    def test_reconnects_without_replay_are_still_fast_delivery(self):
        """A reconnect with no closure behind it explains nothing about the speed."""
        self._run(rate=5.0, reconnects=3)
        self.assertEqual(RecordingEvent.query.filter_by(
            recording_id=self.rid, event_type=FAST_DELIVERY_DETECTED).count(), 1)
        self.assertEqual(self.launched, [1])

    def test_a_fast_delivery_stop_never_turns_on_pacing(self):
        """On a feed that keeps dropping -re loses video at every reconnect."""
        self._run(rate=5.0, reconnects=3)
        self.assertEqual(RecordingEvent.query.filter_by(
            recording_id=self.rid, event_type=CAPTURE_PACING_ENABLED).count(), 0)
        db.session.expire_all()
        self.assertIsNone(db.session.get(Channel, self.ch.id).pace_realtime)


if __name__ == '__main__':
    unittest.main()
