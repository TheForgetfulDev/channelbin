"""A channel the provider starts only when somebody tunes in is not failed for the offline clip it
is answered with meanwhile, and a check that got any picture keeps a screenshot of it
(dev/docs/BUGS.md 2026-12-29, dev/changelog/2461).

The real channel tester and real ffmpeg against the simulator. Measured on three real providers:
such a channel answers with the clip (or nothing) while it starts and plays seconds later, where
a dead channel answers with the clip every time it is asked.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_offline_clip_asked_again
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_tester  # noqa: E402
from app.database import SCOPE_STREAM, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED  # noqa: E402
from tests.support.sim_copies import OneStreamTwoHostsRig  # noqa: E402


class AskedAgainTests(OneStreamTwoHostsRig):
    extra = ('test_tiny_black',)

    def setUp(self):
        super().setUp()
        for name, value in (('_CLIP_KEEP_SECONDS', 1.0),
                            ('_interruptible_sleep', lambda seconds: self.meanwhile())):
            p = mock.patch.object(channel_tester, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.settings['ask_again'] = True      # the rig's settings are a stream check's
        self.waits = 0
        self.then = lambda: None        # what the provider does during the first wait

    def meanwhile(self):
        # ffmpeg opens a served file with several requests, so the change is made between two
        # asks and never by counting requests.
        self.waits += 1
        if self.waits == 1:
            self.then()

    def clip(self):
        return self.sim.inject('placeholder', self.label, profile='test_tiny_black',
                               clip_seconds=60)

    def assertPictured(self, test):
        self.assertTrue(test.screenshot_path and os.path.getsize(test.screenshot_path),
                        'no screenshot of what the channel sent')

    def test_a_channel_that_starts_after_the_clip_passes(self):
        clip = self.clip()
        self.then = lambda: self.sim.clear(clip)
        test = self.run_test(self.a)
        self.assertEqual(self.waits, 1)
        self.assertEqual(test.status, TEST_STATUS_COMPLETED, test.error_detail)
        self.assertIsNone(test.error_detail)
        self.assertPictured(test)

    def test_a_channel_that_only_ever_sends_the_clip_fails_with_its_picture(self):
        self.clip()
        test = self.run_test(self.a)
        self.assertEqual((test.status, test.scope), (TEST_STATUS_FAILED, SCOPE_STREAM))
        self.assertIn('finite 60s file, not a live stream, asked 3 times', test.error_detail)
        self.assertNotIn('black', test.error_detail)
        self.assertPictured(test)

    def test_a_clip_then_no_answer_is_still_the_clip(self):
        self.clip()
        self.then = lambda: self.sim.inject('refuse_at_open', self.label)
        test = self.run_test(self.a)
        self.assertEqual(self.waits, 2)
        self.assertEqual(test.status, TEST_STATUS_FAILED)
        self.assertIn(channel_tester.PLACEHOLDER_DETAIL, test.error_detail)
        self.assertPictured(test)

    def test_a_channel_that_sent_nothing_while_it_started_passes(self):
        refused = self.sim.inject('refuse_at_open', self.label, status=503)
        self.then = lambda: self.sim.clear(refused)
        test = self.run_test(self.a)
        self.assertEqual((self.waits, test.status), (1, TEST_STATUS_COMPLETED), test.error_detail)

    def test_a_held_connection_is_asked_again(self):
        held = self.sim.inject('no_answer', self.label, seconds=30)
        self.settings['connect_timeout_seconds'] = 1
        self.then = lambda: self.sim.clear(held)
        test = self.run_test(self.a)
        self.assertEqual((self.waits, test.status), (1, TEST_STATUS_COMPLETED), test.error_detail)

    def test_a_refusal_is_not_asked_again(self):
        self.sim.inject('refuse_at_open', self.label, status=404)
        self.assertEqual(self.run_test(self.a).status, TEST_STATUS_FAILED)
        self.assertEqual(self.waits, 0)

    def test_a_run_that_needs_quick_answers_asks_once(self):
        self.settings['ask_again'] = False
        self.clip()
        test = self.run_test(self.a)
        self.assertEqual((self.waits, test.status), (0, TEST_STATUS_FAILED))
        self.assertNotIn('asked', test.error_detail)
        self.assertPictured(test)

    def test_the_verdict_is_about_the_connection_that_was_captured(self):
        """A second connection used to decide, and could be handed the clip after a good capture."""
        real = channel_tester._parse_ffprobe

        def after_the_capture(path):
            self.clip()
            return real(path)

        with mock.patch.object(channel_tester, '_parse_ffprobe', after_the_capture):
            test = self.run_test(self.a)
        self.assertEqual(test.status, TEST_STATUS_COMPLETED, test.error_detail)

    def test_the_scratch_files_are_gone_afterwards(self):
        scratch = os.path.join(self.t._tmpdir, 'scratch')
        self.t.sandbox_config({'channel_testing': {'bitrate_fail_480p_kbps': 50, 'bitrate_fail_720p_kbps': 50,
                                                   'capture_scratch_dir': scratch}})
        self.clip()
        self.run_test(self.a)
        self.assertEqual(self.waits, 2)
        self.assertEqual(os.listdir(scratch), [])


class MayBeStartingTests(unittest.TestCase):
    def test_what_is_worth_asking_again(self):
        def starting(stderr, hung=False):
            return channel_tester._may_be_starting(
                channel_tester.TestSignals(stderr=stderr, hung=hung))
        self.assertTrue(starting('', hung=True))
        self.assertTrue(starting('Server returned 5XX Server Error reply'))
        self.assertTrue(starting("Input #0, mpegts, from 'http://x':\nInput/output error"))
        for dead in ('Error opening input: Invalid data found when processing input',
                     'Server returned 404 Not Found', 'Server returned 403 Forbidden',
                     'Connection refused', ''):
            self.assertFalse(starting(dead), dead)


class DeclaredInputSecondsTests(unittest.TestCase):
    def test_a_file_has_a_length_and_a_live_feed_does_not(self):
        read = channel_tester.declared_input_seconds
        self.assertAlmostEqual(read(['x', '  Duration: 00:10:00.05, start: 1.400000, bitrate: 192 kb/s']),
                               600.05)
        self.assertIsNone(read(['  Duration: N/A, start: 51.509800, bitrate: N/A']))
        self.assertIsNone(read([]))
        self.assertIsNone(read(['  Duration: N/A, start: 0', '  Duration: 00:10:00.05, start: 0']))


if __name__ == '__main__':
    unittest.main()
