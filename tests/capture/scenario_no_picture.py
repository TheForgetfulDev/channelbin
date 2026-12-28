"""A channel that sends sound and declares no video, reached after a picture: a play and a
recording both treat it as a channel that has failed (dev/docs/BUGS.md 2026-12-28, sound and no
picture).

- An IPTV player watching a merged channel of three: the first channel's picture stops, the
  second opens with sound alone, and the play goes on to the third, saying why.
- A recording that comes back from a stall on sound alone: the file grows by its audio, no frame
  count is ever printed, and the capture is restarted until the picture is back.

Before this, both stayed there to the end: a feed with no video at all is what a radio station
looks like, and nothing asked whether there had been a picture. The recording runs at the
production stall timeout of 30 s, as scenario_video_stops does and for its reason.
"""
import unittest

import app.output_feed as feed
from app import db
from app.database import (CAPTURE_VIDEO_RESUMED, CAPTURE_VIDEO_STOPPED, ChannelGroup,
                          REC_STATUS_COMPLETED, SEGMENT_EXIT_VIDEO_STOPPED, STALL_DETECTED)

from ..support.output_feed import ensure_login
from .support import CaptureCase, Tv, at, leave_tv

USER, PASS = 'tv', 'sofa'


class NoPictureOnAPlayScenario(CaptureCase):
    config = {'watchdog': {'stall_timeout_seconds': 15}}

    def test_a_play_passes_through_a_channel_with_no_picture(self):
        self.configure({'integrations': {'output_feed': {
            'enabled': True, 'max_viewers': 1, 'reserve_seconds': 0}}})
        ensure_login(USER, PASS)
        first, silent, last = self.channel('cove-tv'), self.channel('reed-tv'), self.channel('cove-tv', 1)
        group = self.group([first, silent, last])
        db.session.get(ChannelGroup, group.id).in_guide = True
        db.session.commit()
        self.sim.inject('no_video_track', self.label(silent.id), start=at(-1), end=at(900))
        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_for_group(group.id)}.ts')
        self.assertEqual(resp.status_code, 200)
        self.addCleanup(leave_tv, Tv(resp, name='capture-no-picture-tv'))
        play = feed.live_sessions()[0]
        self.wait_for(lambda: play.state == feed.STATE_STREAMING and play.seen_video, 40,
                      'a picture to reach the TV')
        self.assertEqual(play.channel_id, first.id)
        self.sim.inject('video_stops', self.label(first.id), start=at(0), end=at(900))
        self.wait_for(lambda: len(play.failovers) == 2, 120,
                      lambda: f'the play to move twice: {play.to_dict()}')
        self.assertEqual([m.reason for m in play.failovers],
                         [feed.REASON_VIDEO_STOPPED, feed.REASON_NO_PICTURE], play.failovers)
        self.assertEqual(play.channel_id, last.id)
        self.assertTrue(play.live, play.to_dict())
        self.wait_for(lambda: play.state == feed.STATE_STREAMING and play.conn.seen_video, 40,
                      'the third channel\'s picture')


class NoPictureOnARecordingScenario(CaptureCase):
    config = {'watchdog': {'stall_timeout_seconds': 30}}

    def test_a_recording_back_on_sound_alone_is_restarted_for_the_picture(self):
        ch = self.channel()
        label = self.label(ch.id)
        rid = self.record(ch, seconds=130)
        stalled = self.sim.inject('throttle', label, rate=0.02, start=at(12), end=at(600))
        self.wait_event(rid, STALL_DETECTED, 80)
        gone = self.sim.inject('no_video_track', label, start=at(-1), end=at(600))
        self.sim.clear(stalled)
        stopped = self.wait_event(rid, CAPTURE_VIDEO_STOPPED, 90)
        self.sim.clear(gone)
        self.assertIn('sound and no video frame at all', stopped.detail)
        rec = self.finish(rid, 200)

        self.assertEqual(rec.status, REC_STATUS_COMPLETED, self.event_types(rid))
        self.assertEvent(rid, CAPTURE_VIDEO_RESUMED)
        self.assertIn(SEGMENT_EXIT_VIDEO_STOPPED, [s.exit_reason for s in self.segments(rid)])


if __name__ == '__main__':
    unittest.main()
