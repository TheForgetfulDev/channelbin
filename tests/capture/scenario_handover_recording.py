"""Two TVs are watching a channel on a login that allows one connection when a recording of
that channel starts (dev/docs/DESIGN-shared-connection.md 9).

The recording takes the connection, as a recording always does. The TVs are neither cut nor
moved: their connection's ffmpeg stops, the recording opens its own, and both TVs carry on in
the same response from the file the recording is writing. So the provider never holds more
than its one connection, the capture is judged here exactly as one nobody was watching
(scenario_scheduled_stop's reading: everything sent up to the stop is kept), and the only
thing a TV sees is a break the length of a channel opening, which is measured and printed.

The second class is the same hand-over against a provider that goes on counting a closed
connection for a few seconds and refuses any open meanwhile (what a real one-connection login
was seen doing, scenario_settle_wait): the recording's own first open is the one refused, the
recorder gets past that the way it does with nobody watching, and the TVs wait for its file.

Guards the hand-over itself: without it the two plays end REASON_PREEMPTED the moment the
recording takes its seat.
"""
import copy
import time
import unittest

import app.output_feed as feed
from app import capture_readers
from app.database import REC_STATUS_COMPLETED

from ..support.output_feed import ensure_login
from .support import CAPTURE_WORLD, CaptureCase, Tv, leave_tv

USER, PASS = 'tv', 'sofa'
HOLD_SECONDS = 3.0
PROVIDER_BEHAVIORS = ('release_hold',)


def _held_world() -> dict:
    world = copy.deepcopy(CAPTURE_WORLD)
    world['backends'][0]['over_limit'] = {'policy': 'refuse', 'release_hold_seconds': HOLD_SECONDS}
    return world


class HandOverScenario(CaptureCase):
    #: The longest the hand-over may take, from the viewers' ffmpeg stopping.
    longest_break = 8.0

    def _tune(self, ch, address):
        resp = self.t.client.get(f'/live/{USER}/{PASS}/{feed.feed_id_of(ch)}.ts',
                                 environ_base={'REMOTE_ADDR': address})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True)[:300]
                         if resp.status_code != 200 else '')
        return resp

    def test_two_tvs_carry_on_from_the_recording_that_takes_their_connection(self):
        self.configure({'integrations': {'output_feed': {
            'enabled': True, 'max_viewers': 3, 'reserve_seconds': 0, 'idle_timeout_seconds': 30}}})
        ensure_login(USER, PASS)
        ch = self.guide_row(self.channel())
        login = self.username('cove-tv')

        tv = Tv(self._tune(ch, '10.0.0.5'), name='capture-handover-tv')
        self.addCleanup(leave_tv, tv)
        play = feed.live_sessions()[0]
        other = Tv(self._tune(ch, '10.0.0.6'), name='capture-handover-tv-2')
        self.addCleanup(other.join, 10)
        second = next(s for s in feed.live_sessions() if s is not play)
        conn = play.conn
        self.assertIs(second.conn, conn)
        self.wait_for(lambda: tv.got > 300_000 and other.got > 300_000, 40,
                      'both TVs to be sent the channel')
        self.assertEqual(self.sim.connections(login), 1)
        self.assertIsNotNone(conn.proc)

        # The provider's count, watched for the whole hand-over.
        most = [0]

        def handed_over():
            most[0] = max(most[0], self.sim.connections(login))
            return (conn.ride is not None and conn.ride.reading) or not play.live

        rid = self.record(ch, seconds=45, start_in=2)
        self.wait_for(lambda: conn.proc is None or not play.live, 30,
                      'the recording to take the connection', poll=0.05)
        taken = time.monotonic()
        self.assertTrue(play.live and second.live, (play.to_dict(), second.to_dict()))
        self.wait_for(handed_over, 40, lambda: f'the plays to read the recording ({play.to_dict()})',
                      poll=0.05)
        waited = time.monotonic() - taken
        self.assertTrue(play.live and second.live, (play.to_dict(), second.to_dict()))
        self.assertEqual(conn.ride.recording_id, rid)
        self.assertLessEqual(most[0], 1, 'the provider held two connections during the hand-over')
        self.assertEqual(capture_readers.readers(rid), [conn.id])

        sent, sent_other = tv.got, other.got
        self.wait_for(lambda: tv.got > sent + 300_000 and other.got > sent_other + 300_000, 40,
                      'both TVs to be sent the recording\'s file')
        # From the viewers' ffmpeg stopping to the recording's file being read: the break.
        print(f'\n[HAND-OVER] {waited:.2f}s from the connection being taken to the plays '
              f'reading the recording ({type(self).__name__})')
        self.assertLess(waited, self.longest_break)
        self.assertEqual(play.failovers, [])
        self.assertEqual([leg.rode_recording_id for leg in play.stretches], [None, rid])
        self.assertEqual(self.sim.connections(login), 1)

        # One TV is switched off: the other is not touched.
        self.assertTrue(feed.stop_session(second.id))
        self.wait_for(lambda: not second.live, 10, 'the second TV\'s play to end')
        self.assertTrue(play.live and conn.live)

        rec = self.finish(rid, 150)
        # The recording gave its connection up; the TV still watching takes one of its own.
        self.wait_for(lambda: conn.ride is None and conn.proc is not None or not play.live, 30,
                      lambda: f'the play to carry on by itself ({play.to_dict()})')
        self.assertTrue(play.live, play.to_dict())
        self.assertLessEqual(self.sim.connections(login), 1)
        leave_tv(tv)
        self.wait_for(lambda: self.sim.connections(login) == 0, 15, 'the play\'s connection to close')

        # The capture, judged as if nobody had been watching.
        self.assertEqual(rec.status, REC_STATUS_COMPLETED, self.event_types(rid))
        answer = self.answer(rid)
        self.assertNoProblems(answer)
        self.assertAgrees(answer, self.claims(rid))
        self._judge_capture(rid, rec, answer)

    def _judge_capture(self, rid, rec, answer):
        self.assertEqual(len(self.segments(rid)), 1, self.event_types(rid))
        self.assertFalse(rec.total_stall_count or rec.total_restart_count, self.event_types(rid))
        self.assertEqual(answer.lost, [], answer.describe())


class HandOverHeldScenario(HandOverScenario):
    """The same, with the provider still counting the viewers' closed connection when the
    recording opens its own."""
    world_source = _held_world()
    longest_break = 20.0

    def _judge_capture(self, rid, rec, answer):
        # What the hold costs the recording is the recorder's own business and the same with
        # nobody watching: its start is what the provider refused. Nothing here is the plays'.
        self.assertEqual(rec.status, REC_STATUS_COMPLETED)


if __name__ == '__main__':
    unittest.main()
