"""Two TVs watch a channel while it is being recorded, through a stall and the restart that
follows it, and on past the recording's end (dev/docs/DESIGN-shared-connection.md 8).

The plays read the segment file the recorder is writing: no second connection to the provider,
whose login allows one, and nothing a play does may reach the capture. So the capture is judged
here exactly as scenario_stall_restart judges one nobody watched: the answer key's reading of
what was captured agrees with ChannelBin's own figures, the only content lost is what the
trickle withheld, and the join drops nothing the segments held. The plays' side: the provider
never holds more than its one connection; one TV stops reading and ends alone; at the stall the
reader is dropped and picks up on the recording's next segment in the same response
(app/capture_readers.py's first strike); and when the recording finishes, the TV still
watching carries on with a connection of its own.
"""
import time

import app.output_feed as feed
from app import capture_readers
from app.database import REC_STATUS_COMPLETED, RESTART_SUCCEEDED, STALL_DETECTED
from sim import answer_key as ak

from ..support.output_feed import ensure_login
from .support import BURST, CaptureCase, Tv, at, leave_tv

USER, PASS = 'tv', 'sofa'


class RideRecordingScenario(CaptureCase):

    def _tune(self, ch, address):
        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                                 environ_base={'REMOTE_ADDR': address})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        return resp

    def test_two_tvs_ride_a_recording_through_a_stall_and_the_capture_loses_nothing(self):
        self.configure({'integrations': {'output_feed': {
            'enabled': True, 'max_viewers': 3, 'reserve_seconds': 0, 'idle_timeout_seconds': 10}}})
        ensure_login(USER, PASS)
        ch = self.guide_row(self.channel())
        login = self.username('cove-tv')
        rid = self.record(ch, seconds=50)
        self.wait_capturing(rid, 40, min_bytes=500_000)
        self.assertEqual(self.sim.connections(login), 1)

        tv = Tv(self._tune(ch, '10.0.0.5'), name='capture-ride-tv')
        self.addCleanup(leave_tv, tv)
        play = feed.live_sessions()[0]
        conn = play.conn
        self.assertIsNotNone(conn.ride, 'the play did not read the recording\'s file')
        self.assertEqual(conn.ride.recording_id, rid)
        self.wait_for(lambda: tv.got > 100_000, 20, 'the TV to be sent the channel')
        # A second TV that tunes in and never reads a byte.
        frozen = self._tune(ch, '10.0.0.6')
        self.addCleanup(frozen.close)
        stuck = next(s for s in feed.live_sessions() if s is not play)
        self.assertIs(stuck.conn, conn)
        self.assertEqual(self.sim.connections(login), 1, 'a rider opened a provider connection')
        self.assertEqual(capture_readers.readers(rid), [conn.id])
        first_segment = conn.ride.segment_number

        trickle = self.sim.inject('throttle', self.label(ch.id), rate=0.02, start=at(1),
                                  end=at(600))
        self.wait_event(rid, STALL_DETECTED, 60)
        self.sim.clear(trickle)
        self.wait_for(lambda: conn.ride.segment_number > first_segment and conn.ride.reading, 60,
                      lambda: f'the reader to pick up the next segment ({conn.ride})')
        self.assertTrue(play.live, play.to_dict())
        sent = tv.got
        self.wait_for(lambda: tv.got > sent + 100_000, 30, 'the TV to be sent the next segment')
        self.assertLessEqual(self.sim.connections(login), 1)
        self.wait_for(lambda: not stuck.live, 30, 'the TV that reads nothing to end')
        self.assertIn(stuck.reason, (feed.REASON_IDLE, feed.REASON_CLIENT_TOO_SLOW), stuck.to_dict())
        self.assertTrue(play.live and conn.live, 'one TV ending took the other with it')

        rec = self.finish(rid, 150)
        # The recording gave its connection up; the TV still watching takes one of its own.
        self.wait_for(lambda: conn.ride is None and conn.proc is not None or not play.live, 30,
                      lambda: f'the play to carry on by itself ({play.to_dict()})')
        self.assertTrue(play.live, play.to_dict())
        sent, since = tv.got, time.monotonic()
        self.wait_for(lambda: tv.got > sent + 100_000, 40, 'the TV to be sent its own connection')
        self.assertEqual(self.sim.connections(login), 1)
        self.assertEqual([leg.rode_recording_id for leg in play.stretches], [rid, None])
        self.assertLess(tv.longest_gap(since), 30)
        # The TV leaves, so the provider's ledger holds nothing open when the capture is judged.
        leave_tv(tv)
        self.wait_for(lambda: self.sim.connections(login) == 0, 15, 'the play\'s connection to close')

        # The capture, judged as if nobody had watched it (scenario_stall_restart).
        self.assertEqual(rec.status, REC_STATUS_COMPLETED, self.event_types(rid))
        self.assertEvent(rid, RESTART_SUCCEEDED)
        answer = self.answer(rid)
        self.assertNoProblems(answer)
        self.assertAgrees(answer, self.claims(rid))
        unsent = self.lost(answer, ak.REASON_NOT_SENT)
        self.assertEqual(len(unsent), 1, answer.describe())
        self.assertEqual({x.reason for x in answer.lost},
                         {ak.REASON_NOT_SENT, ak.REASON_NOT_RECORDED}, answer.describe())
        self.assertGreaterEqual(rec.total_downtime_seconds, unsent[0].seconds - BURST,
                                answer.describe())
        joined = self.answer_joined(rid)
        self.assertNoProblems(joined)
        self.assertAlmostEqual(joined.distinct_seconds, answer.distinct_seconds, delta=0.3)
