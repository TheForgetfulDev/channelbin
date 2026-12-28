"""A whole health check run over one provider stream on two accounts, by the real tester and
real ffmpeg against the simulator: one test per stream, and one more on the other account
when the first could not say whose failure it was (dev/docs/DESIGN-provider-streams.md
sections 6 and 4.3, dev/changelog/1884).

The check lists both accounts' rows of the stream (tests/support/sim_copies.py). Nothing
about an outcome is mocked: each test's scope comes from what ffmpeg itself printed, and the
count of tests is the count of connections the simulator was asked for.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sim_stream_checks
"""
import collections
import gc
import os
import sys
import threading
import unittest
import warnings
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import seed  # noqa: E402
from tests.support.sim_copies import FERN, OneStreamTwoHostsRig  # noqa: E402
from app import channel_tester, db, stream_tests  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ChannelTest, SCOPE_ACCOUNT, SCOPE_STREAM, TEST_STATUS_COMPLETED,
    TEST_STATUS_FAILED)
from app.test_lookup import latest_tests_by_channel  # noqa: E402


class _RunRig(OneStreamTwoHostsRig):

    def setUp(self):
        super().setUp()
        channels = [db.session.get(Channel, self.a), db.session.get(Channel, self.b)]
        self.job_id = seed.make_test_job(name='Cove check', channels=channels).id
        db.session.commit()

    def run_job(self, first=None) -> list:
        """The run's tests in order. `first` gives the stream's first test to that row's
        account, for a test about what one account's failure leads to; otherwise either may
        take it (dev/changelog/2438)."""
        real = stream_tests.carriers

        def carriers(*args, **kw):
            rows, names = real(*args, **kw)
            if first is None:
                return rows, names
            rows = [{a: p for a, p in by.items() if p.channel_id == first} for by in rows]
            return rows, {a: n for a, n in names.items() if any(a in by for by in rows)}

        with mock.patch.object(channel_tester, 'imminent_recording_conflict', return_value=None), \
                mock.patch.object(stream_tests, 'carriers', carriers):
            channel_tester.run_on_demand_test_job(self.t.app, self.job_id, force=True)
        db.session.expire_all()
        return ChannelTest.query.order_by(ChannelTest.id).all()


class OneTestPerStreamTests(_RunRig):

    def test_a_stream_that_plays_is_tested_once_and_both_rows_read_it(self):
        tests = self.run_job()
        # Either account may be the one that takes it (dev/changelog/2438).
        self.assertEqual(len(tests), 1)
        self.assertIn(tests[0].channel_id, (self.a, self.b))
        self.assertEqual((tests[0].status, tests[0].scope), (TEST_STATUS_COMPLETED, SCOPE_STREAM),
                         tests[0].error_detail)
        latest = latest_tests_by_channel([self.a, self.b], for_job_id=self.job_id)
        self.assertEqual({cid: t.id for cid, t in latest.items()},
                         {self.a: tests[0].id, self.b: tests[0].id})
        self.assertEqual(channel_tester.get_status()['total_channels'], 1)
        self.assertAlmostEqual(self.row(self.a).health_score, self.row(self.b).health_score, places=6)

    def test_a_host_that_refuses_one_login_costs_one_more_test_and_the_stream_is_answered(self):
        self.sim.inject('wrong_reseller_login', self.h1, accepts=[FERN[0]])
        tests = self.run_job(first=self.a)
        self.assertEqual([t.channel_id for t in tests], [self.a, self.b])
        refused, played = tests
        self.assertEqual((refused.status, refused.scope), (TEST_STATUS_FAILED, SCOPE_ACCOUNT),
                         refused.error_detail)
        self.assertEqual((played.status, played.scope), (TEST_STATUS_COMPLETED, SCOPE_STREAM),
                         played.error_detail)
        self.assertEqual(played.confirms_test_id, refused.id)
        # The row whose account was refused reads the stream's answer, and sits below the
        # copy on the account that works.
        self.assertEqual(latest_tests_by_channel([self.a])[self.a].id, played.id)
        self.assertGreater(self.row(self.b).health_score, self.row(self.a).health_score)
        self.assert_replay_matches(self.a)
        self.assert_replay_matches(self.b)

    def test_a_stream_dead_on_both_accounts_is_the_streams_after_two_tests_and_no_third(self):
        self.sim.inject('refuse_at_open', self.label)
        tests = self.run_job()
        self.assertCountEqual([t.channel_id for t in tests], [self.a, self.b])
        self.assertEqual([t.status for t in tests], [TEST_STATUS_FAILED, TEST_STATUS_FAILED])
        self.assertEqual([t.scope for t in tests], [SCOPE_STREAM, SCOPE_STREAM],
                         [t.error_detail for t in tests])
        self.assertEqual(tests[1].confirms_test_id, tests[0].id)
        # Both failures count on both copies, and a replay gives the stored number.
        self.assertEqual((self.row(self.a).consecutive_test_failures,
                          self.row(self.b).consecutive_test_failures), (2, 2))
        self.assert_replay_matches(self.a)
        self.assert_replay_matches(self.b)


class StderrHandleTests(_RunRig):
    """dev/docs/BUGS.md 2026-12-07: a test's ffmpeg wrote its stderr to a pipe the tester read
    to the end and never closed, so the handle stayed open until the garbage collector found
    it (`ResourceWarning: unclosed file`, at the lines that drop the finished process)."""

    def _run_collecting_warnings(self, first=None):
        before = set(threading.enumerate())
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            tests = self.run_job(first)
            for th in set(threading.enumerate()) - before:
                th.join(timeout=10)
            gc.collect()
        return tests, [str(w.message) for w in caught
                       if issubclass(w.category, ResourceWarning) and 'unclosed file' in str(w.message)]

    def test_a_test_that_plays_leaves_no_handle_for_the_collector(self):
        tests, unclosed = self._run_collecting_warnings()
        self.assertEqual([t.status for t in tests], [TEST_STATUS_COMPLETED])
        self.assertEqual(unclosed, [])

    def test_a_test_that_fails_to_connect_leaves_none_either(self):
        self.sim.inject('wrong_reseller_login', self.h1, accepts=[FERN[0]])
        tests, unclosed = self._run_collecting_warnings(first=self.a)
        self.assertEqual(len(tests), 2)
        self.assertEqual(unclosed, [])


class DrainClosesThePipeTests(unittest.TestCase):

    def test_the_reader_closes_the_pipe_at_its_end(self):
        r, w = os.pipe()
        with os.fdopen(w, 'w') as out:
            out.write('one\ntwo\n')
        pipe = os.fdopen(r, 'r')
        buf = collections.deque(maxlen=50)
        channel_tester._drain_stderr(pipe, buf)
        self.assertEqual(list(buf), ['one', 'two'])
        self.assertTrue(pipe.closed)


class OfflineClipRunTests(_RunRig):
    extra = ('test_tiny_black',)

    def test_the_offline_clip_is_the_streams_at_once_and_gets_no_second_test(self):
        self.sim.inject('placeholder', self.label, profile='test_tiny_black')
        tests = self.run_job()
        self.assertEqual(len(tests), 1)
        self.assertEqual((tests[0].status, tests[0].scope), (TEST_STATUS_FAILED, SCOPE_STREAM),
                         tests[0].error_detail)
        self.assertEqual({t.id for t in latest_tests_by_channel([self.a, self.b]).values()}, {tests[0].id})


if __name__ == '__main__':
    unittest.main()
