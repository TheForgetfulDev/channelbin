"""One provider connection for everyone on a channel, counted by the provider: the IPTV output
relays a simulated provider's stream to several players and the simulator says how many
connections its login holds (dev/docs/DESIGN-shared-connection.md 3 to 5). The login allows
one connection, so a second one would be refused by the simulator itself.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sim_shared_connection
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim import serve_for_test  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.output_feed import PASS, USER, add_login, receiver  # noqa: E402
from tests.support.sim_streams import library, live_ids, stream_world, wait_until  # noqa: E402
from app import db  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
import app.output_feed as feed  # noqa: E402

FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0, 'max_viewers': 5}}}


class ProviderSeesOneConnectionTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        connlim._holders.clear()
        connlim._seat_of.clear()
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)
        self.t.sandbox_config(FEED_ON)
        add_login(USER, PASS)
        world = stream_world()
        self.sim = serve_for_test(self, world, content=library())
        urls = self.sim.stream_urls('cove-tv', 'reeduser')
        account = seed.make_account(name='cove', max_connections=1)
        self.channels = []
        for sid in live_ids(world)[:2]:
            ch = seed.make_channel(account, stream_id=sid, name=f'ch{sid}', pace_realtime=False)
            ch.stream_url = ch.raw_stream_url = urls[sid]
            ch.in_guide = True
            self.channels.append(ch)
        db.session.commit()
        self.open = []
        self.addCleanup(lambda: [r.close() for r in self.open])

    def play(self, channel, address):
        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(channel)}.ts',
                                 environ_base={'REMOTE_ADDR': address})
        self.assertEqual(resp.status_code, 200)
        self.open.append(resp)
        return resp, iter(resp.response)

    def test_three_players_on_one_channel_are_one_connection_until_the_last_leaves(self):
        ch = self.channels[0]
        bodies = [self.play(ch, f'10.0.0.{n}')[1] for n in (5, 6, 7)]
        for body in bodies:
            self.assertTrue(next(body), 'every player is sent the channel')
        plays = feed.live_sessions()
        self.assertEqual(len(plays), 3)
        self.assertEqual(len({id(receiver(s)) for s in plays}), 1)
        self.assertEqual(self.sim.connections('reeduser'), 1, 'the provider holds one connection')
        self.open[0].close()
        self.open[1].close()
        self.assertTrue(wait_until(lambda: len(feed.live_sessions()) == 1))
        self.assertEqual(self.sim.connections('reeduser'), 1)
        self.assertTrue(next(bodies[2]), 'the one still watching goes on being sent it')
        self.open[2].close()
        self.assertTrue(wait_until(lambda: self.sim.connections('reeduser') == 0),
                        'and the connection closes with the last player')
        self.assertEqual(connlim._holders.get(ch.account_id), None)

    def test_a_player_on_another_channel_of_the_account_is_still_refused(self):
        """Sharing saves a connection only on the same channel."""
        _resp, body = self.play(self.channels[0], '10.0.0.5')
        self.assertTrue(next(body))
        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(self.channels[1])}.ts',
                                 environ_base={'REMOTE_ADDR': '10.0.0.6'})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.sim.connections('reeduser'), 1)


if __name__ == '__main__':
    unittest.main()
