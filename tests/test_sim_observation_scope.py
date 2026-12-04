"""One provider stream on two accounts, each reached through its own host, tested by the real
channel tester and real ffmpeg against the simulator: what a test learns about the stream
reaches both copies, what it learns about one account's host stays on that copy
(dev/docs/DESIGN-provider-streams.md sections 4 and 5, dev/changelog/1883).

The simulator serves one backend on two stream hosts with two logins. The two accounts are on
one provider, so the duplicate fold makes their rows of a stream id one cluster. A
`wrong_reseller_login` fault on the first host makes it refuse the first account's login
while the same stream plays for the second account on the other host - the case the design
exists for: a refused login must not read as a dead stream, and the stream that plays must
count for the copy that could not be tested. Nothing about the outcome is mocked: the scope
comes from what ffmpeg itself printed.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sim_observation_scope
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import (  # noqa: E402
    SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from tests.support.sim_copies import FERN, OneStreamTwoHostsRig as _Rig  # noqa: E402


class OneStreamTwoHostsTests(_Rig):

    def test_a_refused_login_is_the_accounts_and_the_stream_that_plays_is_everyones(self):
        self.sim.inject('wrong_reseller_login', self.h1, accepts=[FERN[0]])

        refused = self.run_test(self.a)
        self.assertEqual(refused.status, TEST_STATUS_FAILED)
        self.assertEqual(refused.scope, SCOPE_ACCOUNT, refused.error_detail)
        self.assertIsNotNone(self.row(self.a).health_score)
        self.assertIsNone(self.row(self.b).health_score,
                          'a refused login on one account scored the other account\'s copy')
        self.assertEqual(self.row(self.b).consecutive_test_failures, 0)

        played = self.run_test(self.b)
        self.assertEqual(played.status, TEST_STATUS_COMPLETED, played.error_detail)
        self.assertEqual(played.scope, SCOPE_STREAM)
        a, b = self.row(self.a), self.row(self.b)
        # The stream plays, so the copy on the account that works leads, and the copy that
        # could not be tested has the pass on its record: its streak is over and its score is
        # above the fail floor it sat at.
        self.assertGreater(b.health_score, a.health_score)
        self.assertGreater(a.health_score,
                           self.cfg['channel_testing'].get('health_score_test_fail_floor', 10))
        self.assertEqual(a.consecutive_test_failures, 0)
        self.assertTrue(a.stream_observed and b.stream_observed)
        self.assert_replay_matches(self.a)
        self.assert_replay_matches(self.b)

    def test_a_stream_the_provider_refuses_for_everyone_is_not_yet_anyones(self):
        self.sim.inject('refuse_at_open', self.label)
        failed = self.run_test(self.a)
        self.assertEqual(failed.status, TEST_STATUS_FAILED)
        self.assertEqual(failed.scope, SCOPE_UNCONFIRMED, failed.error_detail)
        self.assertIsNone(self.row(self.b).health_score)


class OfflineClipTests(_Rig):
    extra = ('test_tiny_black',)

    def test_the_offline_clip_is_the_streams_and_fails_both_copies(self):
        self.sim.inject('placeholder', self.label, profile='test_tiny_black')
        clip = self.run_test(self.a)
        self.assertEqual(clip.status, TEST_STATUS_FAILED, clip.error_detail)
        self.assertEqual(clip.scope, SCOPE_STREAM, clip.error_detail)
        a, b = self.row(self.a), self.row(self.b)
        self.assertAlmostEqual(b.health_score, a.health_score, places=6)
        self.assertEqual((a.consecutive_test_failures, b.consecutive_test_failures), (1, 1))


if __name__ == '__main__':
    unittest.main()
