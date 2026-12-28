"""The whole of one provider connection for everyone on a channel, in one run
(dev/docs/DESIGN-shared-connection.md): two TVs watch a merged channel on one connection, a
recording of it starts and takes that connection, one TV is switched off, the channel dies and
the recording fails over to the other account, and the recording ends with a TV still watching.

Each account allows one connection. The provider's own count is read for the whole run, and it
never holds two connections on either login: that is the claim of the feature, and no single
step's own scenario (scenario_ride_recording, scenario_handover_recording) can make it.
"""
import threading
import unittest

import app.output_feed as feed
from app import capture_readers, db
from app.database import GROUP_FAILOVER, REC_STATUS_COMPLETED, ChannelGroup

from ..support.output_feed import ensure_login
from .support import CaptureCase, Tv, at, leave_tv

USER, PASS = 'tv', 'sofa'


class SharedConnectionScenario(CaptureCase):
    def _tune(self, feed_id, address):
        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed_id}.ts',
                                 environ_base={'REMOTE_ADDR': address})
        self.assertEqual(resp.status_code, 200)
        return resp

    def _count_connections(self, logins) -> dict:
        """The most connections the provider ever held on each login, read until the test ends."""
        most, done = {login: 0 for login in logins}, threading.Event()

        def look():
            while not done.wait(0.05):
                for login in logins:
                    most[login] = max(most[login], self.sim.connections(login))
        watcher = threading.Thread(target=look, name='capture-connection-count', daemon=True)
        watcher.start()
        self.addCleanup(watcher.join, 5)
        self.addCleanup(done.set)
        return most

    def test_two_tvs_a_recording_a_failover_and_the_end_on_one_connection_a_login(self):
        self.configure({'integrations': {'output_feed': {
            'enabled': True, 'max_viewers': 3, 'reserve_seconds': 0, 'idle_timeout_seconds': 60}}})
        ensure_login(USER, PASS)
        first, second = self.channel('cove-tv'), self.guide_row(self.channel('reed-tv'))
        first_label = self.label(first.id)
        group = self.group([first, second])
        db.session.get(ChannelGroup, group.id).in_guide = True
        db.session.commit()
        logins = [self.username('cove-tv'), self.username('reed-tv')]
        most = self._count_connections(logins)

        tv = Tv(self._tune(feed.feed_id_for_group(group.id), '10.0.0.5'), name='capture-shared-tv')
        self.addCleanup(leave_tv, tv)
        play = feed.live_sessions()[0]
        other = Tv(self._tune(feed.feed_id_for_group(group.id), '10.0.0.6'), name='capture-shared-tv-2')
        self.addCleanup(other.join, 10)
        away = next(s for s in feed.live_sessions() if s is not play)
        self.assertIs(play.conn, away.conn, 'two connections for one channel')
        self.assertEqual(play.channel_id, first.id)
        self.wait_for(lambda: tv.got > 300_000 and other.got > 300_000, 40, 'both TVs to be sent the channel')

        # Somebody else is on the other account, so the recording has no free connection to take
        # instead: with one, it would use that and leave the TVs alone.
        third = Tv(self._tune(feed.feed_id_of(second), '10.0.0.7'), name='capture-shared-tv-3')
        self.addCleanup(third.join, 10)
        busy = next(s for s in feed.live_sessions() if s.channel_id == second.id)
        self.wait_for(lambda: third.got > 300_000, 40, 'the third TV to be sent its channel')

        # The recording starts under them and both carry on from its file.
        rid = self.record(group=group, seconds=75, start_in=2)
        self.wait_for(lambda: capture_readers.readers(rid) or not play.live, 40,
                      lambda: f'the plays to read the recording ({play.to_dict()})')
        self.assertTrue(play.live and away.live, (play.to_dict(), away.to_dict()))
        self.assertEqual(len(feed.recording_viewers()[rid]), 2)

        # One of the two is switched off, and the third TV, whose account is free again.
        self.assertTrue(busy.live, 'the recording took the other account\'s connection too')
        for gone in (away, busy):
            self.assertTrue(feed.stop_session(gone.id))
            self.wait_for(lambda: not gone.live, 10, 'the play to end')
        self.assertTrue(play.live)

        # The channel dies for good: the recording fails over, and the TV ends up on its new channel.
        self.sim.inject('refuse_at_open', first_label, start=at(-1), end=at(600))
        self.assertEqual(self.sim.cut(logins[0]), 1, 'the recording\'s connection was the only one')
        self.wait_event(rid, GROUP_FAILOVER, 90)
        self.wait_for(lambda: play.channel_id == second.id and capture_readers.readers(rid) or not play.live, 60,
                      lambda: f'the TV to watch the recording\'s new channel ({play.to_dict()})')
        self.assertTrue(play.live, play.to_dict())
        sent = tv.got
        self.wait_for(lambda: tv.got > sent + 300_000, 30, 'the TV to be sent the new channel')

        # The recording ends with somebody watching.
        rec = self.finish(rid, 180)
        self.assertEqual(rec.status, REC_STATUS_COMPLETED, self.event_types(rid))
        self.assertEqual(rec.channel_id, second.id)
        self.wait_for(lambda: play.conn is not None and play.conn.proc is not None or not play.live, 30,
                      lambda: f'the TV to carry on by itself ({play.to_dict()})')
        self.assertTrue(play.live, play.to_dict())
        leave_tv(tv)
        self.wait_for(lambda: not any(self.sim.connections(login) for login in logins), 15,
                      'the last connection to close')
        self.assertEqual(most, {login: 1 for login in logins})
        self.assertNoProblems(self.answer(rid))


if __name__ == '__main__':
    unittest.main()
