"""A Cancel recording button names the state it saw, so a recording that started while its
dialog sat open is refused and never aborted (dev/docs/BUGS.md 2026-12-22 @ 10:49:02 AM ET,
dev/changelog/2177)."""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import database, db  # noqa: E402
from app.database import Recording, REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED  # noqa: E402


class CancelExpectTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.acc = seed.make_account()
        self.ch = seed.make_channel(self.acc, stream_id=1, name='Ch')
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _rec(self, status):
        future = datetime.utcnow() + timedelta(days=3650)
        rec = seed.make_recording(status=status, channel_id=self.ch.id,
                                  start_time=future, stop_time=future + timedelta(hours=1))
        db.session.commit()
        return rec.id

    def _cancel(self, rid, **body):
        return self.t.client.post(f'/recordings/{rid}/cancel-json', json=body or None)

    def test_a_recording_that_started_is_refused_not_aborted(self):
        rid = self._rec(REC_STATUS_IN_PROGRESS)
        with mock.patch('app.routes.recordings._abort_and_delete_files') as abort:
            resp = self._cancel(rid, expect=REC_STATUS_SCHEDULED)
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True))
        self.assertIn('already started', resp.get_json()['error'])
        self.assertFalse(abort.called, 'its segments were deleted by a button that promised a removal')
        db.session.expire_all()
        self.assertEqual(db.session.get(Recording, rid).status, REC_STATUS_IN_PROGRESS)

    def test_a_scheduled_recording_with_the_matching_expect_is_removed(self):
        rid = self._rec(REC_STATUS_SCHEDULED)
        resp = self._cancel(rid, expect=REC_STATUS_SCHEDULED)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        db.session.expire_all()
        self.assertIsNone(db.session.get(Recording, rid))

    def test_without_expect_the_abort_buttons_keep_their_meaning(self):
        rid = self._rec(REC_STATUS_IN_PROGRESS)
        with mock.patch('app.routes.recordings._abort_and_delete_files') as abort:
            resp = self._cancel(rid)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        abort.assert_called_once_with(rid)

    def _cancelled_as_it_starts(self, path):
        rid = self._rec(REC_STATUS_SCHEDULED)
        real = database.delete_recording_row

        def starts_first(recording_id, **kw):
            Recording.query.filter_by(id=recording_id).update({'status': REC_STATUS_IN_PROGRESS})
            db.session.commit()
            return real(recording_id, **kw)

        with mock.patch('app.routes.recordings.delete_recording_row', starts_first), \
                mock.patch('app.routes.recordings.unschedule_recording') as unschedule:
            resp = self.t.client.post(f'/recordings/{rid}/{path}')
        self.assertFalse(unschedule.called, 'the jobs that stop it on time were removed')
        db.session.expire_all()
        self.assertEqual(db.session.get(Recording, rid).status, REC_STATUS_IN_PROGRESS)
        return resp

    def test_one_that_starts_between_the_check_and_the_delete_keeps_its_row(self):
        """dev/docs/BUGS.md 2026-12-25 (cancel against a start)."""
        resp = self._cancelled_as_it_starts('cancel-json')
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True))
        self.assertIn('already started', resp.get_json()['error'])

    def test_one_that_went_meanwhile_is_not_said_to_have_started(self):
        from app.database import delete_recording_row
        from app.routes import recordings as routes

        def gone(recording_id, only_status=None):
            delete_recording_row(recording_id)
            return False
        rid = self._rec(REC_STATUS_SCHEDULED)
        with mock.patch.object(routes, 'delete_recording_row', gone):
            resp = self._cancel(rid)
        self.assertEqual((404, 'Recording not found.'), (resp.status_code, resp.get_json()['error']))

    def test_the_form_cancel_answers_the_same(self):
        self._cancelled_as_it_starts('cancel')
        with self.t.client.session_transaction() as session:
            self.assertIn('already started', session['_flashes'][-1][1])


if __name__ == '__main__':
    unittest.main()
