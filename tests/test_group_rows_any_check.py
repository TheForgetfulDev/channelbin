"""A check page's channel rows show each channel's latest finished test, whichever check ran it.

dev/changelog/1887. A group made right after a game's health check said "No shot" on every
row while each channel's own page showed the screenshot that check had just taken, because
group_detail_rows() scoped the rows to the group's own check. A test result belongs to the
channel; a row whose result is not this check's names where it came from, and the "Last run
results" bar stays this check's own run.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_group_rows_any_check
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_group  # noqa: E402
from app import db  # noqa: E402
from app.database import ChannelTest, SCOPE_STREAM  # noqa: E402
from app.routes.channel_groups import group_detail_rows  # noqa: E402


class RowsReadAnyCheckTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        self.acct = make_account()
        self.ch = make_channel(self.acct, name='Sharks feed')
        self.grp = make_group(name='From a game', members=[self.ch], recording=False)
        self.job = self.grp.check
        other_grp = make_group(name='Hockey', members=[self.ch], recording=False,
                               job_name='Hockey check')
        self.other = other_grp.check
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _test(self, job_id=None, status='COMPLETED', minutes_ago=0, ended=True,
              channel=None, **kw):
        started = datetime.utcnow() - timedelta(minutes=minutes_ago)
        t = ChannelTest(channel_id=(channel or self.ch).id, job_id=job_id, status=status,
                        resolution='1920x1080', fps=59.94, bitrate_kbps=5000,
                        test_started_at=started,
                        test_ended_at=started + timedelta(seconds=30) if ended else None,
                        **kw)
        db.session.add(t)
        db.session.commit()
        return t

    def _payload(self):
        return group_detail_rows(self.grp, self.job)

    def _row(self, payload=None, channel=None):
        rows = (payload or self._payload())['rows']
        return next(r for r in rows if r['channel_id'] == (channel or self.ch).id)

    def test_a_game_checks_screenshot_shows_on_a_new_groups_row(self):
        """The reported case: the group's own check never ran, a game's check (no job, no
        recording) took a screenshot. The row shows it and says where it came from; the
        bar, this check's run, has tested nothing."""
        self._test(screenshot_path='/dvr/tmp/shots/sharks.jpg')
        payload = self._payload()
        row = self._row(payload)
        self.assertIsNotNone(row['last_test'])
        self.assertEqual(row['last_test']['screenshot_filename'], 'sharks.jpg')
        self.assertEqual(row['test_source']['kind'], 'alone')
        self.assertEqual(payload['counts']['tested_count'], 0)
        self.assertEqual(payload['counts']['from_other_checks'], 1)

    def test_another_checks_result_names_that_check(self):
        self._test(job_id=self.job.id, status='FAILED', minutes_ago=30)
        self._test(job_id=self.other.id)
        row = self._row()
        self.assertEqual(row['last_test']['status'], 'COMPLETED')
        self.assertEqual(row['test_source']['kind'], 'check')
        self.assertEqual(row['test_source']['job_name'], 'Hockey check')
        self.assertTrue(row['test_source']['tested_at'])

    def test_a_pre_check_is_named_as_one(self):
        from tests.support.seed import make_recording
        rec = make_recording(channel_id=self.ch.id)
        self._test(pre_check_recording_id=rec.id)
        self.assertEqual(self._row()['test_source']['kind'], 'pre_check')

    def test_this_checks_own_newest_result_names_no_source(self):
        self._test(job_id=self.other.id, minutes_ago=30)
        self._test(job_id=self.job.id)
        payload = self._payload()
        self.assertIsNone(self._row(payload)['test_source'])
        self.assertEqual(payload['counts']['from_other_checks'], 0)
        self.assertEqual(payload['counts']['tested_count'], 1)

    def test_a_test_running_on_another_check_never_replaces_a_real_result(self):
        """A test is written FAILED before its probe starts and gets its real status when
        it ends; a row reading the newest test of any kind would flash Fail on every page
        listing the channel while another check tests it."""
        self._test(job_id=self.job.id, minutes_ago=30)
        self._test(job_id=self.other.id, status='FAILED', ended=False)
        row = self._row()
        self.assertEqual(row['last_test']['status'], 'COMPLETED')
        self.assertIsNone(row['test_source'])

    def test_a_cancelled_test_never_replaces_a_real_result(self):
        self._test(job_id=self.other.id, minutes_ago=30)
        self._test(job_id=self.job.id, status='CANCELLED')
        row = self._row()
        self.assertEqual(row['last_test']['status'], 'COMPLETED')
        self.assertEqual(row['test_source']['job_name'], 'Hockey check')

    def test_a_copys_stream_test_answers_for_the_row(self):
        """Stream-aware, as every reader of a channel's tests must be: another account's
        copy of the same stream tested at stream scope answers for this row."""
        other_acct = make_account(name='Second account')
        copy = make_channel(other_acct, name='Sharks feed (copy)')
        self.ch.duplicate_cluster_id = self.ch.id
        copy.duplicate_cluster_id = self.ch.id
        db.session.commit()
        self._test(channel=copy, scope=SCOPE_STREAM)
        row = self._row()
        self.assertIsNotNone(row['last_test'])
        self.assertEqual(row['test_source']['kind'], 'alone')
        self.assertEqual(row['covered']['channel_id'], copy.id)


if __name__ == '__main__':
    unittest.main()
