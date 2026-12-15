"""Tier 2 - /api/guide/epg correctness (dev/changelog/268, chunk 5).

Pins three shipped guide-API defects, each of which rendered a real recording
invisible or mis-attributed in the TV Guide grid:

  * Two recordings on one channel: the row must report BOTH, and each program's
    has_recording/recording_id must point at the recording that actually overlaps
    that program's window - not whichever was scheduled last (the dict-keyed-by-URL
    overwrite bug, BUGS.md 2026-06-29 11:01 PM).
  * A recording whose URL ends in `.m3u8` must still match its channel - the loose
    normalization strips `.ts`/`.m3u8` on both sides (BUGS.md 2026-07-16 02:42 PM).
  * Group rows expose a numeric group_id, and every program carries a numeric
    channel_id (the active member), never a synthetic `g<id>` string
    (BUGS.md 2026-07-17 07:02 AM).

DB-backed against a make_test_app() temp DB seeded with guide channels/EPG.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.database import EPGEntry  # noqa: E402


def _iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S')


class GuideEpgApiTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        # A fixed anchor so program/recording windows are deterministic; all rows
        # live inside [anchor, anchor+3h] which is the query window.
        self.anchor = datetime(2026, 7, 17, 18, 0, 0)
        self.acc = seed.make_account()
        # stream_id=1 → stream_url http://example.test/live/1
        self.ch = seed.make_channel(self.acc, stream_id=1, name='Guide Ch', in_guide=True)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _epg(self, offset_h, dur_h=1, title='Prog'):
        start = self.anchor + timedelta(hours=offset_h)
        e = EPGEntry(provider_channel_id=seed.stream_of(self.ch), title=title,
                     start_time=start, stop_time=start + timedelta(hours=dur_h))
        db.session.add(e)
        db.session.flush()
        return e

    def _get_window(self):
        resp = self.t.client.get(
            f'/api/guide/epg?start={_iso(self.anchor)}&end={_iso(self.anchor + timedelta(hours=3))}')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()

    def _row_for(self, data, row_id):
        for row in data['channels']:
            if row['id'] == row_id:
                return row
        self.fail(f'row {row_id!r} not in response: {[r["id"] for r in data["channels"]]}')

    def test_two_recordings_on_one_channel_both_reported(self):
        """BUGS.md 2026-06-29 11:01 PM - the second recording must not overwrite the first."""
        a = self._epg(0, title='First')       # 18:00–19:00
        b = self._epg(1, title='Second')      # 19:00–20:00
        rec1 = seed.make_recording(status='SCHEDULED', name='rec1', channel_id=self.ch.id,
                                   url='http://example.test/live/1',
                                   start_time=a.start_time, stop_time=a.stop_time)
        rec2 = seed.make_recording(status='SCHEDULED', name='rec2', channel_id=self.ch.id,
                                   url='http://example.test/live/1',
                                   start_time=b.start_time, stop_time=b.stop_time)
        db.session.commit()

        row = self._row_for(self._get_window(), self.ch.id)
        rec_ids = {r['id'] for r in row['recordings']}
        self.assertEqual(rec_ids, {rec1.id, rec2.id},
                         'both recordings on the channel must be reported')

        by_title = {p['title']: p for p in row['programs']}
        self.assertTrue(by_title['First']['has_recording'])
        self.assertEqual(by_title['First']['recording_id'], rec1.id)
        self.assertTrue(by_title['Second']['has_recording'])
        self.assertEqual(by_title['Second']['recording_id'], rec2.id,
                         'each program must match the recording overlapping ITS window')

    def _failed(self, entry, **kw):
        kw.setdefault('channel_id', self.ch.id)
        return seed.make_recording(status='FAILED', name='failed', url='http://example.test/live/1',
                                   start_time=entry.start_time, stop_time=entry.stop_time, **kw)

    def _program(self, title):
        row = self._row_for(self._get_window(), self.ch.id)
        return row, {p['title']: p for p in row['programs']}[title]

    def test_a_failed_recording_marks_its_program_and_leaves_it_recordable(self):
        """dev/changelog/1457: the route left FAILED out, so the guide showed nothing where
        a recording had failed. It is a fact of its own and never `has_recording`, which is
        what takes Record off the program."""
        a = self._epg(0, title='Lost')
        self._epg(1, title='Untouched')
        rec = self._failed(a)
        db.session.commit()
        row, lost = self._program('Lost')
        self.assertEqual(lost['failed_recording_id'], rec.id)
        self.assertFalse(lost['has_recording'])
        self.assertIsNone(lost['recording_id'])
        self.assertIsNone(lost['recording_status'])
        self.assertEqual(row['recordings'], [], 'a failed recording draws no band')
        self.assertIsNone(self._program('Untouched')[1]['failed_recording_id'])

    def test_a_cancelled_recording_leaves_no_mark(self):
        a = self._epg(0, title='Cancelled')
        seed.make_recording(status='ABORTED', name='gone', channel_id=self.ch.id,
                            url='http://example.test/live/1',
                            start_time=a.start_time, stop_time=a.stop_time)
        db.session.commit()
        _row, prog = self._program('Cancelled')
        self.assertIsNone(prog['failed_recording_id'])
        self.assertFalse(prog['has_recording'])

    def test_a_live_recording_of_the_same_program_wins_the_cell(self):
        a = self._epg(0, title='Retried')
        self._failed(a)
        again = seed.make_recording(status='SCHEDULED', name='again', channel_id=self.ch.id,
                                    url='http://example.test/live/1',
                                    start_time=a.start_time, stop_time=a.stop_time)
        db.session.commit()
        _row, prog = self._program('Retried')
        self.assertTrue(prog['has_recording'])
        self.assertEqual(prog['recording_id'], again.id)
        self.assertIsNone(prog['failed_recording_id'])

    def test_two_failures_name_the_latest(self):
        a = self._epg(0, title='Twice')
        self._failed(a)
        second = self._failed(a)
        db.session.commit()
        self.assertEqual(self._program('Twice')[1]['failed_recording_id'], second.id)

    def test_m3u8_recording_url_matches_channel(self):
        """BUGS.md 2026-07-16 02:42 PM - a .m3u8 recording URL must still match."""
        a = self._epg(0, title='OnAir')
        rec = seed.make_recording(status='SCHEDULED', name='m3u8rec', channel_id=self.ch.id,
                                  url='http://example.test/live/1.m3u8',
                                  start_time=a.start_time, stop_time=a.stop_time)
        db.session.commit()

        row = self._row_for(self._get_window(), self.ch.id)
        self.assertIn(rec.id, {r['id'] for r in row['recordings']})
        prog = next(p for p in row['programs'] if p['title'] == 'OnAir')
        self.assertTrue(prog['has_recording'], '.m3u8 recording URL failed to match channel')
        self.assertEqual(prog['recording_id'], rec.id)

    def test_missing_channel_reports_lifecycle(self):
        """dev/changelog/626 - the guide's channel column must surface a channel the
        provider stopped sending, the same 'missing' state /channels already carries
        (app/accounts.py::channel_lifecycle_state). A healthy channel and a group row
        must not pick up a stale/spurious flag."""
        since = self.anchor - timedelta(days=30)
        missing_ch = seed.make_channel(self.acc, stream_id=2, name='Gone Ch', in_guide=True,
                                       last_seen_at=since)
        self.acc.last_sync_at = self.anchor
        m1 = seed.make_channel(self.acc, name='Member A')
        group = seed.make_group(name='Grp', members=[m1])
        db.session.commit()

        data = self._get_window()
        missing_row = self._row_for(data, missing_ch.id)
        self.assertEqual(missing_row['lifecycle'], 'missing')
        self.assertEqual(missing_row['lifecycle_date'], since.strftime('%Y-%m-%d'))
        self.assertEqual(missing_row['replacement_count'], 0,
                         'no other channel carries this stream, so nothing to replace it with')

        healthy_row = self._row_for(data, self.ch.id)
        self.assertIsNone(healthy_row['lifecycle'])
        self.assertEqual(healthy_row['lifecycle_date'], '')
        self.assertEqual(healthy_row['replacement_count'], 0)
        self.assertFalse(healthy_row['lifecycle_unlisted'])

        group_row = self._row_for(data, f'g{group.id}')
        self.assertIsNone(group_row['lifecycle'],
                          "a group's lifecycle isn't a single member channel's to report")

    def test_missing_duplicate_channel_reports_a_replacement(self):
        """dev/changelog/627 - the guide's Missing pill only offers the replace hint when a
        real replacement exists: the proposals the channel page's Replace offers
        (channel_successors.guide_rows_view, DESIGN-channel-successors.md section 9), not
        guessed from a cheaper guide-scoped signal. The plain-missing case in the test above
        (no duplicate) already proves the zero side."""
        since = self.anchor - timedelta(days=30)
        missing_ch = seed.make_channel(self.acc, stream_id=2, name='Gone Ch', in_guide=True,
                                       last_seen_at=since, duplicate_cluster_id=1)
        survivor = seed.make_channel(self.acc, stream_id=3, name='Survivor Ch', in_guide=False,
                                     duplicate_cluster_id=1)
        missing_ch.stream_url = 'http://example.test/live/shared-repoint'
        survivor.stream_url = 'http://example.test/live/shared-repoint'
        self.acc.last_sync_at = self.anchor
        db.session.commit()

        missing_row = self._row_for(self._get_window(), missing_ch.id)
        self.assertEqual(missing_row['lifecycle'], 'missing')
        self.assertEqual(missing_row['replacement_count'], 1)

    def test_group_row_ids_are_numeric(self):
        """BUGS.md 2026-07-17 07:02 AM - programs carry a numeric channel_id (active
        member), and the row a numeric group_id; the synthetic 'g<id>' key never leaks
        into channel_id."""
        m1 = seed.make_channel(self.acc, name='Member A')
        m2 = seed.make_channel(self.acc, name='Member B')
        group = seed.make_group(name='Grp', members=[m1, m2])
        self._epg(0, title='GroupProg')  # EPG lives on self.ch, not the group; group
        # members have their own - add one to the member the group renders from.
        db.session.add(EPGEntry(provider_channel_id=seed.stream_of(m1), title='GroupProg',
                                start_time=self.anchor,
                                stop_time=self.anchor + timedelta(hours=1)))
        db.session.add(EPGEntry(provider_channel_id=seed.stream_of(m2), title='GroupProg',
                                start_time=self.anchor,
                                stop_time=self.anchor + timedelta(hours=1)))
        db.session.commit()

        row = self._row_for(self._get_window(), f'g{group.id}')
        self.assertTrue(row['is_group'])
        self.assertEqual(row['group_id'], group.id)
        self.assertIsInstance(row['group_id'], int)
        member_ids = {m1.id, m2.id}
        for prog in row['programs']:
            self.assertIsInstance(prog['channel_id'], int,
                                  'program channel_id must be a numeric member id')
            self.assertIn(prog['channel_id'], member_ids)
            self.assertEqual(prog['group_id'], group.id)


if __name__ == '__main__':
    unittest.main(verbosity=2)
