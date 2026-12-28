"""Tier 2 - the tester keeps one test's state per account (dev/changelog/2418).

Everything about a test in flight lives in its own record (channel_tester.ActiveTest), kept in
RunState.tests by the account whose connection it holds. That is what lets a recording take
its own account's connection back without touching a test on any other account, and what a
health check testing on several accounts at once is built on. The invariant of
DESIGN-concurrency.md 5.1 holds per account: a test's ffmpeg never outlives the slot that
authorized it.

No real ffmpeg: subprocess.Popen is patched, and a preemption is driven from inside a patched
call, so every interleaving here is deterministic.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.database import ChannelTest  # noqa: E402
from app import channel_tester, connection_limits as connlim, recorder  # noqa: E402


class FakeProc:
    """Stands in for a Popen'd ffmpeg that stays connected and sends nothing."""

    def __init__(self):
        self.stderr = None
        self._returncode = None
        self.signalled = False

    def send_signal(self, sig):
        pass

    def poll(self):
        return self._returncode

    def terminate(self):
        self.signalled = True
        self._returncode = -15

    def kill(self):
        self.signalled = True
        self._returncode = -9

    def wait(self, timeout=None):
        self._returncode = self._returncode if self._returncode is not None else 0
        return self._returncode


class _Case(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        with self.t.app.app_context():
            a = seed.make_account(name='Account A', max_connections=1)
            b = seed.make_account(name='Account B', max_connections=1)
            ch_a = seed.make_channel(a, stream_id='1001', name='Channel on A')
            ch_b = seed.make_channel(b, stream_id='2001', name='Channel on B')
            rec = seed.make_recording(status='SCHEDULED')
            db.session.commit()
            self.a, self.b = a.id, b.id
            self.ch_a, self.ch_b = ch_a.id, ch_b.id
            self.recording_id = rec.id
        connlim._holders.clear()

    def tearDown(self):
        with channel_tester._lock:
            channel_tester._state.tests.clear()
        channel_tester._end_run()
        connlim._holders.clear()
        self.t.cleanup()

    def _preempt_as_recording(self, account_id):
        """Exactly what a starting recording does when it needs the slot."""
        recorder._try_acquire_slot_with_preemption(self.t.app, self.recording_id, account_id)

    def _in_flight(self, account_id, channel_id):
        """A test holding its account's connection with ffmpeg running, as run_channel_test()
        has it mid-capture."""
        with self.t.app.app_context():
            self.assertTrue(connlim.try_acquire(account_id, 'test', channel_id))
        test = channel_tester.ActiveTest(account_id=account_id, channel_id=channel_id,
                                         proc=FakeProc())
        with channel_tester._lock:
            channel_tester._state.is_running = True
            channel_tester._state.tests[account_id] = test
        return test

    def _no_data(self):
        """Patches under which a test connects, receives nothing and fails."""
        return [
            mock.patch.object(channel_tester.subprocess, 'Popen', lambda *a, **kw: FakeProc()),
            mock.patch.object(channel_tester, '_drain_stderr', lambda *a, **kw: None),
            mock.patch.object(channel_tester, 'wait_for_file_data', lambda *a, **kw: False),
            mock.patch.object(channel_tester, '_interruptible_sleep', lambda _d: None),
        ]

    def _latest_row(self, channel_id):
        with self.t.app.app_context():
            db.session.expire_all()
            return (ChannelTest.query.filter_by(channel_id=channel_id)
                    .order_by(ChannelTest.id.desc()).first())


class RecordingStopsOnlyItsOwnAccountsTestTests(_Case):

    def test_a_recording_on_a_stops_as_test_and_not_bs(self):
        on_a = self._in_flight(self.a, self.ch_a)
        on_b = self._in_flight(self.b, self.ch_b)

        self._preempt_as_recording(self.a)

        self.assertTrue(channel_tester._is_preempted(on_a))
        self.assertTrue(on_a.proc.signalled, "account A's test ffmpeg must be killed")
        self.assertFalse(channel_tester._is_preempted(on_b),
                         "a recording on account A flagged account B's test")
        self.assertFalse(on_b.proc.signalled, "a recording on account A killed account B's test")
        self.assertEqual(connlim._holders.get(self.a), [('recording', self.recording_id)])
        self.assertEqual(connlim._holders.get(self.b), [('test', self.ch_b)])

    def test_the_kill_helper_answers_for_its_own_account_only(self):
        self._in_flight(self.b, self.ch_b)
        self.assertFalse(channel_tester.kill_active_test_for_account(self.t.app, self.a))
        self.assertTrue(channel_tester.kill_active_test_for_account(self.t.app, self.b))

    def test_a_test_past_its_verdict_is_not_matched(self):
        test = self._in_flight(self.a, self.ch_a)
        with channel_tester._lock:
            test.preemptible = False
        self.assertFalse(channel_tester.kill_active_test_for_account(self.t.app, self.a))
        self.assertFalse(channel_tester._is_preempted(test))


class ConnectionTakenToFfmpegStartedTests(_Case):

    def test_a_preemption_as_the_connection_is_taken_never_launches_ffmpeg(self):
        """The earliest a recording can take the connection back: the instant the test has
        it. The test's record is registered before the slot is asked for, so the kill finds
        it; registered after, the recording stripped the slot unseen and the test launched
        ffmpeg on a one-connection account."""
        real_acquire = connlim.try_acquire
        popen_calls = []

        def _acquire_then_preempt(account_id, kind, holder_id, *a, **kw):
            got = real_acquire(account_id, kind, holder_id, *a, **kw)
            if kind == 'test':
                self._preempt_as_recording(account_id)
            return got

        def _popen(*a, **kw):
            popen_calls.append(a)
            return FakeProc()

        with mock.patch.object(connlim, 'try_acquire', _acquire_then_preempt), \
                mock.patch.object(channel_tester.subprocess, 'Popen', _popen), \
                mock.patch.object(channel_tester, '_drain_stderr', lambda *a, **kw: None), \
                mock.patch.object(channel_tester, 'wait_for_file_data', lambda *a, **kw: False), \
                mock.patch.object(channel_tester, '_interruptible_sleep', lambda _d: None):
            channel_tester.run_channel_test(self.t.app, self.ch_a)

        self.assertEqual(popen_calls, [], 'no ffmpeg may be launched once the slot is gone')
        self.assertEqual(connlim._holders.get(self.a), [('recording', self.recording_id)])
        row = self._latest_row(self.ch_a)
        self.assertEqual(row.status, 'CANCELLED')
        self.assertIn('Interrupted by recording start', row.error_detail or '')

    def test_a_refused_test_leaves_no_record(self):
        """The record goes on before the slot is asked for, so a refusal has to take it back
        off."""
        with self.t.app.app_context():
            self.assertTrue(connlim.try_acquire(self.a, 'recording', self.recording_id))
        self.assertIsNone(channel_tester.run_channel_test(self.t.app, self.ch_a))
        with channel_tester._lock:
            self.assertEqual(channel_tester._state.tests, {})
        self.assertEqual(connlim._holders.get(self.a), [('recording', self.recording_id)])


class TeardownTests(_Case):
    """The record and the connection go on every path."""

    def _assert_nothing_left(self, account_id):
        with channel_tester._lock:
            self.assertEqual(channel_tester._state.tests, {})
        self.assertEqual(connlim._holders.get(account_id, []), [])

    def test_after_a_test_that_ran(self):
        patches = self._no_data()
        for p in patches:
            p.start()
        try:
            self.assertIsNotNone(channel_tester.run_channel_test(self.t.app, self.ch_a))
        finally:
            for p in reversed(patches):
                p.stop()
        self._assert_nothing_left(self.a)

    def test_after_a_preempted_test(self):
        def _wait_then_preempt(*a, **kw):
            channel_tester.kill_active_test_for_account(self.t.app, self.a)
            return False

        patches = self._no_data()
        patches[2] = mock.patch.object(channel_tester, 'wait_for_file_data', _wait_then_preempt)
        for p in patches:
            p.start()
        try:
            channel_tester.run_channel_test(self.t.app, self.ch_a)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(self._latest_row(self.ch_a).status, 'CANCELLED')
        self._assert_nothing_left(self.a)

    def test_after_an_exception(self):
        with mock.patch.object(channel_tester, '_run_channel_test_inner',
                               side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                channel_tester.run_channel_test(self.t.app, self.ch_a)
        self._assert_nothing_left(self.a)

    def test_a_test_takes_only_its_own_record_off(self):
        """A thread left over from an earlier run ends after the next run has registered a
        test on the same account: it must leave that test listed."""
        later = channel_tester.ActiveTest(account_id=self.a, channel_id=self.ch_a)

        def _inner(*a, **kw):
            with channel_tester._lock:
                channel_tester._state.tests[self.a] = later
            return None

        with mock.patch.object(channel_tester, '_run_channel_test_inner', side_effect=_inner):
            channel_tester.run_channel_test(self.t.app, self.ch_a)
        with channel_tester._lock:
            self.assertIs(channel_tester._state.tests.get(self.a), later)


class WhatATestHandsBackAndShowsTests(_Case):

    def _run(self, channel_id, during=None):
        patches = self._no_data()
        if during is not None:
            def _wait(*a, **kw):
                during()
                return False
            patches[2] = mock.patch.object(channel_tester, 'wait_for_file_data', _wait)
        for p in patches:
            p.start()
        try:
            return channel_tester.run_channel_test_signals(self.t.app, channel_id)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_signals_come_back_from_the_test_itself(self):
        """A connection that hung is this test's signal, handed back with its id, and the
        next test starts with none of it."""
        ran = self._run(self.ch_a)
        self.assertIsNotNone(ran.test_id)
        self.assertTrue(ran.signals.hung)

        with self.t.app.app_context():
            self.assertTrue(connlim.try_acquire(self.b, 'recording', self.recording_id))
        skipped = channel_tester.run_channel_test_signals(self.t.app, self.ch_b)
        self.assertIsNone(skipped.test_id)
        self.assertFalse(skipped.signals.hung, "a test that never ran carried another test's signals")

    def test_a_stream_check_sample_carries_each_tests_own_signals(self):
        """app/stream_check.py tells a refused login from a dead channel by these: the sample
        hands back the signals of the test it ran, and its lines name the account."""
        before = {e['seq'] for e in channel_tester.get_status()['logs']}
        patches = self._no_data()
        for p in patches:
            p.start()
        try:
            results, busy = channel_tester.run_channel_sample(
                self.t.app, self.a, [self.ch_a], channel_tester.global_test_settings({}), 0)
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertIsNone(busy)
        [result] = results
        self.assertIsNotNone(result['test_id'])
        self.assertTrue(result['signals'].hung)
        heading = [e for e in channel_tester.get_status()['logs']
                   if e['seq'] not in before and 'Testing: Channel on A' in e['msg']]
        self.assertEqual([e['account'] for e in heading], ['Account A'])

    def test_the_status_lists_the_test_in_flight(self):
        seen = {}
        # The first connection attempt's reading; the test retries twice more.
        ran = self._run(self.ch_a,
                        during=lambda: seen or seen.update(channel_tester.get_status()))
        [test] = seen['tests']
        self.assertEqual((test['account_id'], test['account_name'], test['channel_id'],
                          test['channel_name']),
                         (self.a, 'Account A', self.ch_a, 'Channel on A'))
        self.assertEqual(test['connect_attempt'], 1)
        self.assertIsNotNone(test['started_at'])
        self.assertEqual(channel_tester.testing_channel_ids(seen), {self.ch_a})
        self.assertEqual(channel_tester.first_test(seen), test)
        self.assertIsNotNone(ran.test_id)
        self.assertEqual(channel_tester.get_status()['tests'], [])
        self.assertIsNone(channel_tester.first_test(channel_tester.get_status()))

    def test_a_tests_log_lines_name_its_account(self):
        before = {e['seq'] for e in channel_tester.get_status()['logs']}
        channel_tester._append_log('INFO', 'a line about the whole run')
        self._run(self.ch_a, during=lambda: channel_tester.kill_active_test_for_account(
            self.t.app, self.a))
        lines = [e for e in channel_tester.get_status()['logs'] if e['seq'] not in before]
        whole_run, of_test = lines[0], lines[1:]
        self.assertEqual((whole_run['account_id'], whole_run['account']), (None, None))
        self.assertTrue(of_test)
        self.assertEqual({(e['account_id'], e['account']) for e in of_test},
                         {(self.a, 'Account A')})
        self.assertTrue(any('a recording is starting' in e['msg'] for e in of_test))
        channel_tester._append_log('INFO', 'after the test')
        self.assertIsNone(channel_tester.get_status()['logs'][-1]['account_id'])


if __name__ == '__main__':
    unittest.main()
