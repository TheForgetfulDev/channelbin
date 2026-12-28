"""Who reads a capturing recording, and when they give way (app/capture_readers.py,
dev/docs/DESIGN-shared-connection.md 8.2, dev/changelog/2321): the two-step rule, the
recorder's side of it never waiting, and the preview's follower acting on its answers."""
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from app import capture_readers as cr
from app import preview

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RuleTests(unittest.TestCase):
    def setUp(self):
        cr.reset_for_tests()
        self.addCleanup(cr.reset_for_tests)

    def test_the_first_stall_drops_the_readers_of_that_segment_until_the_next(self):
        self.assertEqual(cr.join(7, 'a', 3), '')
        self.assertEqual(cr.join(7, 'b', 3), '')
        cr.recorder_stalled(7, 3)
        self.assertEqual(cr.verdict(7, 'a'), cr.DROPPED)
        self.assertEqual(cr.verdict(7, 'b'), cr.DROPPED)
        cr.leave(7, 'a')
        cr.leave(7, 'b')
        # Not back onto the segment that stalled, and welcome on the one after it.
        self.assertEqual(cr.join(7, 'a2', 3), cr.DROPPED_TEXT)
        self.assertEqual(cr.join(7, 'a2', 4), '')
        self.assertIsNone(cr.verdict(7, 'a2'))
        self.assertFalse(cr.closed(7))

    def test_asking_whether_a_segment_takes_readers_is_joins_answer_and_joins_nobody(self):
        """open_to_readers() is how an IPTV output play decides a recording's file is somewhere
        to read its channel from (output_feed._capturing): the same answer join() would give,
        with nobody listed as reading."""
        self.assertTrue(cr.open_to_readers(7, 3))
        self.assertEqual(cr.readers(7), [])
        cr.join(7, 'a', 3)
        cr.recorder_stalled(7, 3)
        self.assertFalse(cr.open_to_readers(7, 3))
        self.assertTrue(cr.open_to_readers(7, 4))
        cr.leave(7, 'a')
        cr.join(7, 'a', 4)
        cr.recorder_stalled(7, 4)
        self.assertFalse(cr.open_to_readers(7, 4))
        self.assertFalse(cr.open_to_readers(7, 5), 'closed until the recording has ended')
        cr.recording_ended(7)
        self.assertTrue(cr.open_to_readers(7, 5))

    def test_a_second_stall_within_ten_minutes_ends_every_reader_and_closes_it(self):
        cr.join(7, 'a', 3)
        cr.recorder_stalled(7, 3)
        cr.verdict(7, 'a')
        cr.leave(7, 'a')
        cr.join(7, 'a', 4)
        cr.join(7, 'finished-segment-reader', 4)
        cr.recorder_stalled(7, 4)
        self.assertEqual(cr.verdict(7, 'a'), cr.ENDED)
        self.assertEqual(cr.verdict(7, 'finished-segment-reader'), cr.ENDED)
        self.assertTrue(cr.closed(7))
        cr.leave(7, 'a')
        self.assertEqual(cr.join(7, 'a', 5), cr.CLOSED_TEXT)
        # Another recording is untouched, and this one takes readers again once it has ended.
        self.assertEqual(cr.join(8, 'x', 0), '')
        cr.recording_ended(7)
        self.assertEqual(cr.join(7, 'a', 0), '')

    def test_a_second_stall_after_the_window_is_a_first_one_again(self):
        cr.join(7, 'a', 3)
        cr.recorder_stalled(7, 3)
        cr.verdict(7, 'a')
        cr.leave(7, 'a')
        with cr._lock:
            seg, at = cr._first[7]
            cr._first[7] = (seg, at - cr.SECOND_STALL_SECONDS - 1)
        cr.join(7, 'a', 4)
        cr.recorder_stalled(7, 4)
        self.assertEqual(cr.verdict(7, 'a'), cr.DROPPED)
        self.assertFalse(cr.closed(7))

    def test_a_stall_nobody_was_reading_counts_for_nothing(self):
        cr.recorder_stalled(7, 3)                # nobody reading at all
        cr.join(7, 'late', 3)                    # joined after the stall
        self.assertIsNone(cr.verdict(7, 'late'))
        cr.join(7, 'other-segment', 2)
        cr.recorder_stalled(7, 9)                # a segment nobody is on
        self.assertIsNone(cr.verdict(7, 'other-segment'))
        with cr._lock:
            self.assertNotIn(7, cr._first)

    def test_the_recorders_side_never_waits_on_the_readers_lock(self):
        """recorder_stalled() is called from the watchdog between a stall and its restart. It
        must return while a reader holds the module's lock for as long as it likes."""
        done = threading.Event()

        def stall():
            cr.recorder_stalled(7, 3)
            done.set()

        with cr._lock:
            t = threading.Thread(target=stall, daemon=True)
            t.start()
            self.assertTrue(done.wait(2.0), 'recorder_stalled() waited on the readers\' lock')
        t.join(2.0)

    def test_marks_are_bounded_however_often_an_unread_recording_stalls(self):
        for n in range(5000):
            cr.recorder_stalled(7, n)
        self.assertLessEqual(len(cr._marks), 200)

    def test_moved_on_names_both_ways_the_recorder_leaves_a_file(self):
        state = SimpleNamespace(current_segment_num=3)
        with mock.patch('app.recorder.get_state', return_value=state):
            self.assertIsNone(cr.moved_on(7, state, 3))
            self.assertEqual(cr.moved_on(7, state, 2), (cr.SEGMENT_CHANGED, 3))
            self.assertEqual(cr.moved_on(7, SimpleNamespace(current_segment_num=3), 3),
                             (cr.CAPTURE_STOPPED, None))
        with mock.patch('app.recorder.get_state', return_value=None):
            self.assertEqual(cr.moved_on(7, state, 3), (cr.CAPTURE_STOPPED, None))


class WatchdogTests(unittest.TestCase):
    def test_the_watchdog_says_so_before_it_writes_the_stall_and_restarts(self):
        with open(os.path.join(ROOT, 'app', 'watchdog.py'), encoding='utf-8') as fh:
            source = fh.read()
        said = source.index('capture_readers.recorder_stalled(self.recording_id, seg_num)')
        self.assertLess(said, source.index('rec = _record_segment_end_and_commit()'))


class FollowerTests(unittest.TestCase):
    """The preview's follower (the website's player and a TV's) acts on the module's answers."""

    def setUp(self):
        preview.reset_for_tests()
        self.addCleanup(preview.reset_for_tests)
        self.state = SimpleNamespace(current_segment_num=3)
        patcher = mock.patch('app.recorder.get_state', return_value=self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def follower(self, owner='', segment=3):
        place = preview.CapturePlace(segment_number=segment, base=0.0, follow_state=self.state, live=True)
        s = preview.PreviewSession(
            id=f'f-{time.monotonic_ns()}', channel_id=None, channel_name='', account_id=None, dir='',
            stderr_path='', transcode_audio=False, idle_timeout=15, max_seconds=None,
            connect_timeout=60, source=preview.SOURCE_FILE, recording_id=7, recording_name='Game',
            capture=place, following=True, owner=owner, started_mono=time.monotonic())
        self.assertEqual(cr.join(7, s.id, segment), '')
        with preview._lock:
            preview._sessions[s.id] = s
        return s

    def test_a_stall_ends_the_follower_as_gave_way_and_frees_its_place(self):
        s = self.follower()
        self.assertFalse(preview._capture_moved_on(s))
        cr.recorder_stalled(7, 3)
        self.assertTrue(preview._capture_moved_on(s))
        self.assertEqual((s.state, s.reason), (preview.STATE_STOPPED, preview.REASON_GAVE_WAY))
        self.assertEqual(s.reason_text(), cr.DROPPED_TEXT)
        self.assertEqual(cr.readers(7), [])

    def test_a_second_stall_ends_every_follower_with_the_recording_first_sentence(self):
        first = self.follower()
        cr.recorder_stalled(7, 3)
        preview._capture_moved_on(first)
        self.state.current_segment_num = 4
        web, tv = self.follower(segment=4), self.follower(owner=preview.tv_owner(1), segment=4)
        cr.recorder_stalled(7, 4)
        for s in (web, tv):
            self.assertTrue(preview._capture_moved_on(s))
            self.assertEqual(s.reason, preview.REASON_RECORDING_FIRST)
            self.assertEqual(s.reason_text(), 'Stopped so the recording can carry on.')

    def test_a_follower_refused_its_place_never_touches_the_session_being_watched(self):
        watched = self.follower()
        cr.recorder_stalled(7, 3)
        cr.verdict(7, watched.id)
        place = preview.CapturePlace(segment_number=3, base=0.0, follow_state=self.state)
        with self.assertRaises(preview.PreviewRefused) as caught:
            preview.start_file_playback(7, 'Game', '/nowhere/seg.ts', 0, False, capture=place)
        self.assertEqual(caught.exception.status, 409)
        self.assertTrue(watched.live)

    def test_a_follower_whose_start_raises_gives_its_place_back(self):
        """dev/docs/BUGS.md 2026-12-27: the place is taken before the session exists, and only
        the session's end gave it back, so a start that raised in between left a reader that
        was nobody: every stall of the recording then counted as watched."""
        watched = self.follower()
        place = preview.CapturePlace(segment_number=3, base=0.0, follow_state=self.state)
        with mock.patch.object(preview, '_finish', side_effect=RuntimeError('boom')), \
                self.assertRaises(RuntimeError):
            preview.start_file_playback(7, 'Game', '/nowhere/seg.ts', 0, False, capture=place)
        self.assertEqual(cr.readers(7), [watched.id])

    def test_a_segment_change_and_a_stopped_capture_still_end_it_as_before(self):
        s = self.follower()
        self.state.current_segment_num = 4
        self.assertTrue(preview._capture_moved_on(s))
        self.assertEqual(s.reason, preview.REASON_SEGMENT_CHANGED)
        s2 = self.follower(segment=4)
        with mock.patch('app.recorder.get_state', return_value=None):
            self.assertTrue(preview._capture_moved_on(s2))
        self.assertEqual(s2.reason, preview.REASON_CAPTURE_STOPPED)


class SlotTests(unittest.TestCase):
    """A watched session replaces only its own owner's (dev/changelog/2321)."""

    def setUp(self):
        preview.reset_for_tests()
        self.addCleanup(preview.reset_for_tests)

    def session(self, owner):
        s = preview.PreviewSession(
            id=f's-{owner}-{time.monotonic_ns()}', channel_id=None, channel_name='', account_id=None,
            dir='', stderr_path='', transcode_audio=False, idle_timeout=15, max_seconds=None,
            connect_timeout=20, source=preview.SOURCE_FILE, recording_id=1, owner=owner,
            started_mono=time.monotonic())
        with preview._lock:
            preview._sessions[s.id] = s
        return s

    def test_each_owner_has_its_own_watched_session(self):
        web, tv1, tv2 = self.session(''), self.session(preview.tv_owner(1)), self.session(preview.tv_owner(2))
        self.assertIs(preview.live_session(), web)
        self.assertIs(preview.live_session(owner=preview.tv_owner(1)), tv1)
        self.assertIs(preview.live_session(owner=preview.tv_owner(2)), tv2)
        self.assertEqual(preview.stop_owner(preview.tv_owner(1)), 1)
        self.assertFalse(tv1.live)
        self.assertTrue(web.live and tv2.live)

    def test_a_tvs_file_play_leaves_the_websites_and_another_tvs_alone(self):
        web, other = self.session(''), self.session(preview.tv_owner(2))
        with mock.patch('app.preview.subprocess.Popen', return_value=mock.Mock(poll=lambda: None)), \
                mock.patch('app.preview._ensure_reaper'), \
                mock.patch('app.preview.terminate_or_kill'):
            mine = preview.start_file_playback(1, 'Show', '/nowhere/show.ts', 0, False,
                                               owner=preview.tv_owner(1))
            self.assertTrue(web.live and other.live and mine.live)
            again = preview.start_file_playback(1, 'Show', '/nowhere/show.ts', 30, False,
                                                owner=preview.tv_owner(1))
            # A skip replaces this TV's own session and nobody else's.
            self.assertFalse(mine.live)
            self.assertEqual(mine.reason, preview.REASON_REPLACED)
            self.assertTrue(web.live and other.live and again.live)

    def test_two_starts_sent_together_leave_one_ffmpeg(self):
        """dev/docs/BUGS.md 2026-12-27: a second start for the same owner, landing while the
        first was between "end the one being watched" and its ffmpeg, ended the first with no
        process to kill; the first then started its ffmpeg on a session already ended, and
        nothing ever stopped it. A TV's token reaches this from the public port."""
        owner = preview.tv_owner(1)
        procs, killed, out = [], [], {}
        real_mkdtemp = preview.tempfile.mkdtemp
        second = threading.Thread(target=lambda: out.setdefault('second', self._start(owner, 30)))

        def popen(*_a, **_k):
            procs.append(mock.Mock(poll=lambda: None))
            return procs[-1]

        def mkdtemp(*a, **k):
            if not second.ident:
                second.start()
                second.join(0.5)     # with the fix it waits its turn, and this times out
            return real_mkdtemp(*a, **k)

        with mock.patch('app.preview.subprocess.Popen', side_effect=popen), \
                mock.patch('app.preview._ensure_reaper'), \
                mock.patch('app.preview.tempfile.mkdtemp', side_effect=mkdtemp), \
                mock.patch('app.preview.terminate_or_kill', side_effect=lambda p, **_k: killed.append(p)):
            first = self._start(owner, 0)
            second.join(5)
        live = [s for s in (first, out.get('second')) if s is not None and s.live]
        self.assertEqual(len(live), 1)
        self.assertEqual(len(procs), 2)
        for proc in procs:
            if proc is not live[0].proc:
                self.assertIn(proc, killed, 'an ffmpeg nobody will ever stop')

    @staticmethod
    def _start(owner, offset):
        try:
            return preview.start_file_playback(1, 'Show', '/nowhere/show.ts', offset, False, owner=owner)
        except preview.PreviewRefused:
            return None

    def test_a_play_stopped_while_its_ffmpeg_started_leaves_no_ffmpeg(self):
        owner = preview.tv_owner(1)
        proc, killed = mock.Mock(poll=lambda: None), []

        def popen(*_a, **_k):
            preview.stop_owner(owner)        # the TV was removed as its play started
            return proc

        with mock.patch('app.preview.subprocess.Popen', side_effect=popen), \
                mock.patch('app.preview._ensure_reaper'), \
                mock.patch('app.preview.terminate_or_kill', side_effect=lambda p, **_k: killed.append(p)), \
                self.assertRaises(preview.PreviewRefused):
            preview.start_file_playback(1, 'Show', '/nowhere/show.ts', 0, False, owner=owner)
        self.assertIn(proc, killed)
        self.assertIsNone(preview.live_session(owner=owner))

    def test_ended_sessions_are_kept_per_owner(self):
        web = self.session('')
        preview._finish(web, preview.REASON_USER)
        for _ in range(preview._KEEP_ENDED + 3):
            preview._finish(self.session(preview.tv_owner(1)), preview.REASON_USER)
        with preview._lock:
            preview._prune_ended_locked()
        self.assertIsNotNone(preview.get_session(web.id))
        self.assertEqual(len(preview.owner_sessions(preview.tv_owner(1))), preview._KEEP_ENDED)


if __name__ == '__main__':
    unittest.main()
