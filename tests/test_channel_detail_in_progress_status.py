"""Guards dev/docs/BUGS.md 2026-08-11: a health check actively running against a channel
rendered as "Failed" (badge-failed, status text FAILED) on that channel's detail page, and
only corrected itself once the check finished and the row's real terminal status was
written.

Root cause: ChannelTest rows are created with status='FAILED' as a placeholder
(app/channel_tester.py::run_channel_test's _create_test_row_and_commit) and only updated to
COMPLETED/FAILED/CANCELLED at _finalize_test - so the placeholder is indistinguishable from a
real failure by status alone. templates/channels/detail.html rendered latest_test.status
directly with no explicit "still running" branch, in three places on the same page.
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.tester import running_status as _running_status  # noqa: E402
from app import db  # noqa: E402


class ChannelDetailInProgressStatusTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.acc = seed.make_account()
        self.ch = seed.make_channel(self.acc, stream_id=1, name='Test Channel')

    def tearDown(self):
        self.t.cleanup()

    def test_running_test_does_not_render_as_failed(self):
        """The channel's only ChannelTest row is the in-progress placeholder (status=
        FAILED, test_ended_at=None) and the tester module reports it running against this
        exact channel - the page must say so, not render Failed/FAIL."""
        seed.make_channel_test(self.ch)  # status='FAILED', test_ended_at=None (in progress)
        db.session.commit()

        with patch('app.routes.channels.get_status', return_value=_running_status(self.ch.id)):
            resp = self.t.client.get(f'/channels/{self.ch.id}')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertNotIn('badge b-fail', body)
        self.assertNotIn('>Fail<', body)
        self.assertIn('Testing now', body)
        self.assertIn('badge b-running', body)

    def test_finished_failed_test_still_renders_as_failed(self):
        """A genuinely terminal FAILED test (tester idle) must still say Failed - the fix
        must not blanket-suppress the real FAILED state."""
        seed.make_channel_test(self.ch)  # status='FAILED', test_ended_at=None
        db.session.commit()

        with patch('app.routes.channels.get_status',
                    return_value={'is_running': False, 'current_channel_id': None}):
            resp = self.t.client.get(f'/channels/{self.ch.id}')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('badge b-fail', body)
        self.assertNotIn('Testing now', body)

    def test_running_test_on_a_different_channel_does_not_upgrade_this_one(self):
        """The tester is busy, but on some other channel - this channel's own stale
        FAILED test must not be mislabeled as in-progress."""
        other = seed.make_channel(self.acc, stream_id=2, name='Other Channel')
        seed.make_channel_test(self.ch)
        db.session.commit()

        with patch('app.routes.channels.get_status', return_value=_running_status(other.id)):
            resp = self.t.client.get(f'/channels/{self.ch.id}')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('badge b-fail', body)
        self.assertNotIn('Testing now', body)


class GroupDetailTimelineInProgressStatusTests(unittest.TestCase):
    """Same defect, second surface: the health-check-detail page (channels/group_detail.html)
    shares _activity_list.html with the channel page. Its Channels table is corrected live by
    group-detail.js, but the Activity Timeline below it is server-rendered only."""

    def setUp(self):
        self.t = make_test_app()
        self.acc = seed.make_account()
        self.ch = seed.make_channel(self.acc, stream_id=1, name='Test Channel')
        self.job = seed.make_test_job(name='Job', channels=[self.ch])

    def tearDown(self):
        self.t.cleanup()

    def test_running_test_in_timeline_does_not_render_as_failed(self):
        seed.make_channel_test(self.ch, job_id=self.job.id)  # in-progress placeholder
        db.session.commit()

        with patch('app.channel_tester.get_status', return_value=_running_status(self.ch.id)):
            resp = self.t.client.get(f'/channel-groups/{self.job.group_id}')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertNotIn('>Fail<', body)
        self.assertIn('badge b-running', body)

    def test_finished_failed_test_in_timeline_still_renders_as_failed(self):
        seed.make_channel_test(self.ch, job_id=self.job.id)
        db.session.commit()

        with patch('app.channel_tester.get_status',
                    return_value={'is_running': False, 'current_channel_id': None}):
            resp = self.t.client.get(f'/channel-groups/{self.job.group_id}')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('>Fail<', body)


if __name__ == '__main__':
    unittest.main()
