"""One provider stream on two accounts, each reached through its own stream host, served by the
simulator for the real channel tester and real ffmpeg (dev/docs/DESIGN-provider-streams.md,
dev/changelog/1883, 1884).

The simulator serves one backend on two stream hosts with two logins. The two accounts are on
one provider, so the duplicate fold makes their rows of a stream id one cluster: `a` is the
first account's row on the first host, `b` the second account's on the second. A fault on one
host, or on the stream itself, is then the difference between a fact about an account and a
fact about the stream, and nothing about the outcome is mocked: the scope comes from what
ffmpeg itself printed.
"""
import shutil
import unittest

from sim import serve_for_test

from app import account_links as links
from app import channel_tester, db, duplicate_streams
from app import connection_limits as connlim
from app.config import load_config
from app.database import Channel, ChannelTest
from app.health_recompute import observation_ledger, replay
from app.stream_check import test_settings
from tests.support import seed
from tests.support.app import make_test_app
from tests.support.sim_streams import library, live_ids, stream_world

REED, FERN = ('reeduser', 'reedpass1'), ('fernuser', 'fernpass1')

#: Health check settings short enough for the tiny test loop: three seconds, no retry, no
#: wait, and a bitrate floor a 320x180 loop at a few hundred kbps clears.
CHECK_SETTINGS = {'bitrate_fail_480p_kbps': 50, 'bitrate_fail_720p_kbps': 50, 'test_duration_seconds': 3,
                  'connect_retries': 0, 'wait_between_channels_seconds': 0}


class OneStreamTwoHostsRig(unittest.TestCase):
    """`self.a` and `self.b` are the ids of the two accounts' rows of one stream. `extra`
    names more content profiles to render (the offline clip)."""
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

        self.first = seed.make_account(name='cove-reed')
        self.second = seed.make_account(name='cove-fern')
        self.a = self._channel(self.first, self.h1, REED)
        self.b = self._channel(self.second, self.h2, FERN)
        db.session.commit()
        links.create_provider('Cove', [self.first.id, self.second.id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(Channel, self.a).duplicate_cluster_id,
                             'the two rows are not one stream, so the test proves nothing')
        # The test loop is 320x180 at a few hundred kbps: a real picture, under the bitrate a
        # 720p channel has to reach. The floor is lowered so a loop that plays passes.
        self.t.sandbox_config({'channel_testing': dict(CHECK_SETTINGS)})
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
