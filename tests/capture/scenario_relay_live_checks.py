"""Three of the recorder's live checks on an IPTV output play of a group, through the simulator
(dev/docs/BUGS.md 2026-11-30 @ 04:04:46 PM): a member that races ahead of real time, one whose
picture stops while its sound flows, and one that answers with the provider's offline clip.
Each time the play moves to the other member, naming the check that moved it.
"""
import unittest

import app.output_feed as feed
from app import db
from app.database import ChannelGroup

from ..support.output_feed import ensure_login
from .support import CaptureCase, Tv, at, leave_tv

USER, PASS = 'tv', 'sofa'


class RelayLiveChecksScenario(CaptureCase):
    config = {'watchdog': {'fast_delivery_window_seconds': 20, 'stall_timeout_seconds': 15}}

    def _watch_group(self, reserve=0):
        self.configure({'integrations': {'output_feed': {
            'enabled': True, 'max_viewers': 1, 'reserve_seconds': reserve}}})
        ensure_login(USER, PASS)
        first, second = self.channel('cove-tv'), self.channel('reed-tv')
        group = self.group([first, second])
        row = db.session.get(ChannelGroup, group.id)
        row.in_guide = True
        db.session.commit()
        return first, second, group

    def _tune(self, group, name):
        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_for_group(group.id)}.ts')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        tv = Tv(resp, name=name)
        self.addCleanup(leave_tv, tv)
        return feed.live_sessions()[0]

    def _moves_off(self, fault, reason, **params):
        first, second, group = self._watch_group()
        play = self._tune(group, f'capture-{fault}-tv')
        self.wait_for(lambda: play.state == feed.STATE_STREAMING, 40, 'the play to reach the TV')
        playing = play.channel_id
        other = second.id if playing == first.id else first.id
        self.sim.inject(fault, self.label(playing), start=at(0), end=at(900), **params)
        self.wait_for(lambda: play.failovers, 120, lambda: f'the play to move: {play.to_dict()}')
        self.assertEqual(play.failovers[0][2], reason, play.failovers)
        self.assertTrue(play.live, play.to_dict())
        self.assertEqual(play.channel_id, other)

    def test_a_member_racing_ahead_of_real_time_is_left(self):
        self._moves_off('fast_reserve', feed.REASON_TOO_FAST)

    def test_a_member_whose_picture_stops_under_its_sound_is_left(self):
        self._moves_off('video_stops', feed.REASON_VIDEO_STOPPED)

    def test_a_member_answering_with_the_offline_clip_is_left(self):
        first, second, group = self._watch_group()
        # The clip answers the member the play opens on first, from its first connect.
        from app.database import Channel
        db.session.get(Channel, first.id).health_score = 90.0
        db.session.get(Channel, second.id).health_score = 50.0
        db.session.commit()
        self.sim.inject('placeholder', self.label(first.id), clip_seconds=600.0,
                        start=at(-5), end=at(900))
        play = self._tune(group, 'capture-placeholder-tv')
        self.wait_for(lambda: play.failovers, 60, lambda: f'the play to leave the clip: {play.to_dict()}')
        self.assertEqual(play.failovers[0][2], feed.REASON_PLACEHOLDER, play.failovers)
        self.assertTrue(play.live, play.to_dict())
        self.assertEqual(play.channel_id, second.id)

    def test_none_of_the_offline_clip_reaches_the_tv(self):
        """dev/docs/BUGS.md 2026-12-26: on a 1 s reserve, production's, the whole 600 s clip
        had gone to the TV by the time its ffmpeg exited and the relay knew it for the clip;
        the TV then played ten minutes of black ahead of the next channel. Its bytes are held
        from their first half second, dropped on the verdict, and the next channel's
        timestamps carry on from what the TV was sent, not from the end of the clip."""
        first, second, group = self._watch_group(reserve=1)
        from app.database import Channel
        db.session.get(Channel, first.id).health_score = 90.0
        db.session.get(Channel, second.id).health_score = 50.0
        db.session.commit()
        self.sim.inject('placeholder', self.label(first.id), clip_seconds=600.0,
                        start=at(-5), end=at(900))
        with self.assertLogs('app.output_feed', 'INFO') as logs:
            play = self._tune(group, 'capture-clip-held-tv')
            self.wait_for(lambda: play.failovers, 60,
                          lambda: f'the play to leave the clip: {play.to_dict()}')
        self.assertEqual(play.failovers[0][2], feed.REASON_PLACEHOLDER, play.failovers)
        self.assertTrue(any('holding it back from the player' in line for line in logs.output),
                        'the clip was never held')
        # The clip is about 14 MB (600 s at 193 kb/s); all of it was still in the ring.
        self.assertGreater(play.clip_bytes_kept_back, 12_000_000)
        self.wait_for(lambda: play.channel_id == second.id and play.state == feed.STATE_STREAMING,
                      60, lambda: f'the second channel to play: {play.to_dict()}')
        self.assertLess(play.clock.end, 300.0,
                        'the second channel started after the clip\'s ten minutes of timestamps')
        self.assertTrue(play.live, play.to_dict())


if __name__ == '__main__':
    unittest.main()
