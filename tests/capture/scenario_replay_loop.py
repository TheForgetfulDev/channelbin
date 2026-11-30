"""A channel's source freezes, and every reconnect is sent the same last stretch and then
dropped. Both readers of it move on by the same check (dev/changelog/1825, dev/docs/BUGS.md
2026-11-30 @ 01:35:43 PM):

- an IPTV player watching a group through the output feed: ffmpeg's own reconnects fetch the
  frozen stretch again and again, bytes keep reaching the TV and the content position keeps
  moving, and the play moves to the other member, saying it kept sending the same video again
  and how often the channel it left reconnected;
- a recording of a frozen channel: the file grows at full rate with the same stretch over and
  over, and the capture is closed as a replay loop and restarted, and the recording completes.

Without the check taking reconnect replays out of its window, the play shows the same few
seconds for as long as ffmpeg keeps reconnecting - on prod, about ten times before ffmpeg gave
up - and the recording keeps the loop with nothing said. The window is scaled down with the
tier's other timings (60 s by default, 20 s here).
"""
import unittest

import app.output_feed as feed
from app import db
from app.database import (ChannelGroup, REC_STATUS_COMPLETED, RESTART_SUCCEEDED,
                          STALL_DETECTED, RecordingSegment, SEGMENT_EXIT_REPLAY_LOOP)

from ..support.output_feed import ensure_login
from .support import CaptureCase, Tv, at, leave_tv

USER, PASS = 'tv', 'sofa'


class ReplayLoopScenario(CaptureCase):
    config = {'watchdog': {'slow_delivery_window_seconds': 20}}

    def test_a_play_on_a_frozen_member_moves_to_the_other_one(self):
        self.configure({'integrations': {'output_feed': {
            'enabled': True, 'max_viewers': 1, 'reserve_seconds': 0}}})
        ensure_login(USER, PASS)
        first, second = self.channel('cove-tv'), self.channel('reed-tv')
        group = self.group([first, second])
        row = db.session.get(ChannelGroup, group.id)
        row.in_guide = True
        db.session.commit()

        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_for_group(group.id)}.ts')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        tv = Tv(resp, name='capture-loop-tv')
        self.addCleanup(leave_tv, tv)
        play = feed.live_sessions()[0]
        self.wait_for(lambda: play.state == feed.STATE_STREAMING, 40, 'the play to reach the TV')
        playing, name = play.channel_id, play.channel_name
        other = second.id if playing == first.id else first.id
        self.sim.inject('frozen_feed', self.label(playing), start=at(0), end=at(900),
                        hold_seconds=1.0)
        self.wait_for(lambda: play.failovers, 90, lambda: f'the play to move: {play.to_dict()}')

        self.assertEqual(play.failovers[0][2], feed.REASON_REPLAYING, play.failovers)
        self.assertTrue(play.live, play.to_dict())
        self.assertEqual(play.channel_id, other)
        self.assertIn('kept sending the same video again', feed.move_text(*play.failovers[0]))
        self.wait_for(lambda: f'The provider sent "{name}" again' in feed.play_notes(play), 10,
                      lambda: f'the note on the play: {feed.play_notes(play)!r}')

    def test_a_recording_of_a_frozen_channel_restarts_and_completes(self):
        ch = self.channel()
        rid = self.record(ch, seconds=50)
        self.wait_capturing(rid, 30, min_bytes=300_000)
        frozen = self.sim.inject('frozen_feed', self.label(ch.id), start=at(0), end=at(900),
                                 hold_seconds=1.0)
        self.wait_event(rid, STALL_DETECTED, 90)
        self.sim.clear(frozen)
        rec = self.finish(rid, 150)

        self.assertEqual(rec.status, REC_STATUS_COMPLETED, self.event_types(rid))
        stall = self.assertEvent(rid, STALL_DETECTED)
        self.assertIn('Sending the same video again', stall.detail)
        self.assertIn('"stall_reason": "replay_loop"', stall.extra_data)
        self.assertEvent(rid, RESTART_SUCCEEDED)
        db.session.remove()
        first = RecordingSegment.query.filter_by(recording_id=rid).order_by(
            RecordingSegment.segment_number).first()
        self.assertEqual(first.exit_reason, SEGMENT_EXIT_REPLAY_LOOP)


if __name__ == '__main__':
    unittest.main()
