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
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim import serve_for_test  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.sim_streams import library, live_ids, stream_world  # noqa: E402
from app import db, duplicate_streams  # noqa: E402
from app import account_links as links  # noqa: E402
from app import channel_tester  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ChannelTest, SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED,
    TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from app.health_recompute import observation_ledger, replay  # noqa: E402
from app.stream_check import test_settings  # noqa: E402

REED, FERN = ('reeduser', 'reedpass1'), ('fernuser', 'fernpass1')


class _Rig(unittest.TestCase):
    extra = ()

    def setUp(self):
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            self.skipTest('ffmpeg and ffprobe are needed')
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        connlim._holders.clear()
        connlim._seat_of.clear()
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)
        self.world = stream_world()
        self.sim = serve_for_test(self, self.world, content=library(*self.extra))
        self.h1, self.h2 = self.world.backends['cove'].stream_host_names()
        self.sid = live_ids(self.world)[0]
        self.label = f'cove:{self.sid}'

        first = seed.make_account(name='cove-reed')
        second = seed.make_account(name='cove-fern')
        self.a = self._channel(first, self.h1, REED)
        self.b = self._channel(second, self.h2, FERN)
        db.session.commit()
        links.create_provider('Cove', [first.id, second.id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(Channel, self.a).duplicate_cluster_id,
                             'the two rows are not one stream, so the test proves nothing')
        # The test loop is 320x180 at a few hundred kbps: a real picture, under the bitrate a
        # 720p channel has to reach. The floor is lowered so a loop that plays passes.
        self.t.sandbox_config({'channel_testing': {'bitrate_fail_720p_kbps': 50}})
        self.cfg = load_config()
        self.settings = dict(test_settings(self.cfg.get('channel_testing', {})),
                             test_duration_seconds=3, connect_retries=0)

    def _channel(self, account, host, cred) -> int:
        ch = seed.make_channel(account, stream_id=self.sid, name=f'Cove {self.sid}')
        ch.stream_url = ch.raw_stream_url = self.sim.url(host, f'/{cred[0]}/{cred[1]}/{self.sid}')
        ch.provider_stream_id = str(self.sid)
        return ch.id

    def run_test(self, channel_id) -> ChannelTest:
        test_id = channel_tester.run_channel_test(self.t.app, channel_id, settings=self.settings)
        self.assertIsNotNone(test_id, 'the test never ran')
        db.session.expire_all()
        return db.session.get(ChannelTest, test_id)

    def row(self, channel_id) -> Channel:
        db.session.expire_all()
        return db.session.get(Channel, channel_id)

    def assert_replay_matches(self, channel_id):
        row = self.row(channel_id)
        got, _count, _at = replay(observation_ledger(channel_id, self.cfg), self.cfg)
        self.assertAlmostEqual(got, row.health_score, places=6)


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
