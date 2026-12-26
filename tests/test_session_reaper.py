"""The one reaper thread the IPTV output's relay and the live preview both use
(app/session_reaper.py, dev/changelog/2365).

Guards dev/docs/BUGS.md 2026-12-26 (a preview check that raised ended the preview's reaper for
good): the two modules each had their own copy of the loop, and only the relay's outlived a
check that raised. The preview's thread died with `_reaper` still set, so no later preview was
ever looked at again: never ended for being idle, never ended when its ffmpeg died.
"""
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.feed_plays import wait_for  # noqa: E402

from app import output_feed, preview  # noqa: E402
from app.session_reaper import SessionReaper  # noqa: E402


def _wait(predicate, timeout=5.0):
    return wait_for(predicate, timeout, interval=0.01)


class SessionReaperTests(unittest.TestCase):
    def setUp(self):
        self.lock = threading.Lock()
        self.work = []
        self.checked = []
        self.turns = []

    def _reaper(self, check=None, turn=None):
        return SessionReaper('test-reaper', self.lock, lambda: 0.01,
                             lambda: list(self.work) or None,
                             check or self.checked.append, turn=turn)

    def test_it_checks_each_session_every_turn_and_ends_when_none_is_left(self):
        reaper = self._reaper(turn=lambda: self.turns.append(1))
        self.work[:] = ['a', 'b']
        reaper.ensure()
        self.assertTrue(_wait(lambda: self.checked.count('a') >= 2 and self.checked.count('b') >= 2))
        self.assertTrue(self.turns)
        self.assertFalse(reaper.wait(0.05), 'it ended with sessions still live')
        del self.work[:]
        self.assertTrue(reaper.wait(5))
        self.assertIsNone(reaper.thread)

    def test_one_thread_however_often_it_is_asked_for(self):
        reaper = self._reaper()
        self.work[:] = ['a']
        reaper.ensure()
        first = reaper.thread
        reaper.ensure()
        self.assertIs(reaper.thread, first)
        del self.work[:]
        self.assertTrue(reaper.wait(5))

    def test_a_new_one_starts_after_the_last_ended(self):
        reaper = self._reaper()
        reaper.ensure()
        self.assertTrue(reaper.wait(5), 'nothing to look after: it ends at its first turn')
        self.work[:] = ['a']
        reaper.ensure()
        self.assertTrue(_wait(lambda: 'a' in self.checked))
        del self.work[:]
        self.assertTrue(reaper.wait(5))

    def test_a_check_that_raises_does_not_end_the_watching_of_the_others(self):
        def check(session):
            self.checked.append(session)
            if session == 'bad':
                raise RuntimeError('boom')
        reaper = self._reaper(check=check)
        self.work[:] = ['bad', 'good']
        with self.assertLogs('app.session_reaper', 'ERROR') as logs:
            reaper.ensure()
            self.assertTrue(_wait(lambda: self.checked.count('good') >= 2))
        self.assertIn('reaper check failed', logs.output[0])
        self.assertTrue(reaper.thread.is_alive())
        del self.work[:]
        self.assertTrue(reaper.wait(5))

    def test_a_turn_that_raises_does_not_end_it_either(self):
        def turn():
            self.turns.append(1)
            raise RuntimeError('boom')
        reaper = self._reaper(turn=turn)
        self.work[:] = ['a']
        with self.assertLogs('app.session_reaper', 'ERROR'):
            reaper.ensure()
            self.assertTrue(_wait(lambda: len(self.turns) >= 2))
        del self.work[:]
        self.assertTrue(reaper.wait(5))


    def test_a_listing_that_raises_is_asked_again_and_never_an_exit(self):
        calls = []

        def work():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('boom')
            return list(self.work) or None
        reaper = SessionReaper('test-reaper', self.lock, lambda: 0.01, work, self.checked.append)
        self.work[:] = ['a']
        with self.assertLogs('app.session_reaper', 'ERROR'):
            reaper.ensure()
            self.assertTrue(_wait(lambda: 'a' in self.checked), 'the thread ended at the raise')
        del self.work[:]
        self.assertTrue(reaper.wait(5))

    def test_a_thread_that_died_anyway_is_replaced_at_the_next_ask(self):
        reaper = self._reaper()
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        reaper.thread = dead        # registered, and no longer watching anything
        self.work[:] = ['a']
        reaper.ensure()
        self.assertIsNot(reaper.thread, dead)
        self.assertTrue(_wait(lambda: 'a' in self.checked))
        del self.work[:]
        self.assertTrue(reaper.wait(5))


class BothModulesUseItTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)

    def test_the_relay_and_the_preview_each_hold_one_over_their_own_lock(self):
        for module, name in ((output_feed, 'relay-reaper'), (preview, 'preview-reaper')):
            with self.subTest(module=module.__name__):
                self.assertIsInstance(module._reaper, SessionReaper)
                self.assertEqual(module._reaper.name, name)
                self.assertIs(module._reaper.lock, module._lock)
                self.assertTrue(module.wait_for_reaper(0.1))

    def test_a_preview_check_that_raises_leaves_its_reaper_running(self):
        """The defect itself, through the preview's own reaper."""
        session = mock.Mock(live=True, id='p1')
        seen = []

        def boom(s):
            seen.append(s)
            raise RuntimeError('boom')

        with mock.patch.object(preview, '_REAP_INTERVAL', 0.01), \
                mock.patch.object(preview, '_check', side_effect=boom), \
                self.assertLogs('app.session_reaper', 'ERROR'):
            with preview._lock:
                preview._sessions['p1'] = session
            preview._ensure_reaper()
            self.assertTrue(_wait(lambda: len(seen) >= 3), 'the reaper died at the first raise')
            session.live = False
            self.assertTrue(preview.wait_for_reaper(5))
        with preview._lock:
            preview._sessions.pop('p1', None)


if __name__ == '__main__':
    unittest.main()
