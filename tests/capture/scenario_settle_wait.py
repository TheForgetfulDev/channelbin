"""An IPTV output play of a group whose two channels are on one single-connection account: the
first channel's stream ends, and the provider goes on counting that closed connection for a
few seconds, refusing any open in the meantime. The play waits before it opens the second
channel on the same account, so the open is served and the play goes on
(dev/changelog/1830, 1917).

What the provider does is what a real one-connection login was seen doing on 2026-11-29: opens
0.0, 0.6 and 1.7 s after its stream ended were refused and the one at 3.3 s played. Here the
backend refuses over the limit and holds a closed connection for 3 s.

Guards dev/docs/BUGS.md 2026-11-30 (right after a channel ends on a one-connection account,
the next channels' opens fail and are ruled out): with `output_feed.SETTLE_SECONDS` at 0 the
second channel is opened inside the hold, refused, and the play ends with nothing left to try.
"""
import copy
import unittest

import app.output_feed as feed
from app import db
from app.database import Channel, ChannelGroup

from sim import answer_key as ak

from ..support.output_feed import ensure_login
from .support import CAPTURE_WORLD, CaptureCase, Tv, at, leave_tv

USER, PASS = 'tv', 'sofa'
HOLD_SECONDS = 3.0
PROVIDER_BEHAVIORS = ('release_hold',)


def _world() -> dict:
    world = copy.deepcopy(CAPTURE_WORLD)
    world['backends'][0]['over_limit'] = {'policy': 'refuse', 'release_hold_seconds': HOLD_SECONDS}
    return world


class SettleWaitScenario(CaptureCase):
    world_source = _world()

    def test_the_next_channel_on_a_full_account_opens_after_the_provider_lets_go(self):
        self.configure({'integrations': {'output_feed': {
            'enabled': True, 'max_viewers': 1, 'reserve_seconds': 0}}})
        ensure_login(USER, PASS)
        first, second = self.channel('cove-tv', 0), self.channel('cove-tv', 1)
        first_label, second_label = self.label(first.id), self.label(second.id)
        group = self.group([first, second])
        db.session.get(ChannelGroup, group.id).in_guide = True
        db.session.get(Channel, first.id).health_score = 90.0
        db.session.get(Channel, second.id).health_score = 50.0
        db.session.commit()
        # The first channel's first connection ends 1.5 MB in, and every open of it after the
        # one already playing is refused, so its ffmpeg cannot mend it in-process (the shape
        # scenario_group_failover uses, and why the close is set before the play starts).
        self.sim.inject('close_mid_stream', first_label, after_bytes=1_500_000, times=1)

        with self.assertLogs('app.output_feed', 'INFO') as logs:
            resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_for_group(group.id)}.ts')
            self.assertEqual(resp.status_code, 200)
            tv = Tv(resp, name='capture-settle-tv')
            self.addCleanup(leave_tv, tv)
            play = feed.live_sessions()[0]
            self.wait_for(lambda: play.state == feed.STATE_STREAMING, 40, 'the play to reach the TV')
            self.assertEqual(play.channel_id, first.id)
            self.sim.inject('refuse_at_open', first_label, start=at(-1), end=at(600))
            self.wait_for(lambda: play.failovers or not play.live, 120,
                          lambda: f'the play to leave its first channel: {play.to_dict()}')
            self.wait_for(lambda: not play.live or (play.channel_id == second.id
                                                    and play.state == feed.STATE_STREAMING),
                          60, lambda: f'the second channel to play: {play.to_dict()}')

        self.assertTrue(play.live, play.to_dict())
        self.assertEqual(play.channel_id, second.id)
        self.assertTrue(any('waiting' in line and 'is at its limit' in line for line in logs.output),
                        'the wait was not said in the log')

        # The provider's side: the second channel was never refused, and its connection opened
        # only once the hold on the first one's closed connection had run out.
        rows = self.sim.ledger.entries(endpoint='stream')
        of_second = [r for r in rows if r.channel == second_label]
        self.assertEqual([r.seq for r in of_second if 'over the connection limit' in (r.note or '')],
                         [], 'the second channel was opened while the closed connection was counted')
        closed = [r for r in rows if r.channel == first_label and 'close_mid_stream' in r.faults]
        self.assertEqual(len(closed), 1, [(r.seq, r.status, r.faults) for r in rows])
        served = [r for r in of_second if r.status in ak.SERVED]
        self.assertTrue(served, [(r.seq, r.status, r.note) for r in of_second])
        # A row's `at` is when its request was answered, and `seconds` how long it then ran.
        self.assertGreaterEqual(min(r.at for r in served),
                                closed[0].at + closed[0].seconds + HOLD_SECONDS - 0.5)


if __name__ == '__main__':
    unittest.main()
