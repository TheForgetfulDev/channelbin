"""Test now on a named health check profile, and a channel's tests read back as JSON
(dev/changelog/2204).

What has to hold: a test-now that names a profile runs on that profile's settings and one that
names none runs on the global ones, an unknown profile is refused before anything starts, and
the tests read returns the row's own tests above `after` (or the newest), oldest first, saying whether each has
finished, how it came out and whether the score counted it - never another row's.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.database import (HealthCheckProfile, TEST_NOT_COUNTED_OUTSIDE_GAME,  # noqa: E402
                          TEST_STATUS_COMPLETED)

_IDLE = {'is_running': False, 'current_channel_id': None}


class _Thread:
    """Stands in for threading.Thread: keeps what would have run, runs nothing."""
    started = []

    def __init__(self, target=None, args=(), **_kw):
        self.target, self.args = target, args

    def start(self):
        _Thread.started.append(self.args)


class TestNowProfileTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.acc = seed.make_account()
        self.ch = seed.make_channel(self.acc, name='NHL | 03 - 7pm Devils @ Rangers')
        self.quick = HealthCheckProfile(name='Quick check', test_duration_seconds=5,
                                        wait_between_channels_seconds=10, connect_retries=1,
                                        connect_timeout_seconds=10)
        db.session.add(self.quick)
        db.session.commit()
        _Thread.started = []

    def tearDown(self):
        self.t.cleanup()

    def _post(self, body=None):
        with patch('app.channel_tester.get_status', return_value=_IDLE), \
                patch('app.routes.channels.threading.Thread', _Thread):
            return self.t.client.post(f'/api/channels/{self.ch.id}/test-now', json=body or {})

    def test_a_named_profile_runs_on_its_settings(self):
        resp = self._post({'profile_id': self.quick.id})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(len(_Thread.started), 1)
        _app, channel_id, settings = _Thread.started[0]
        self.assertEqual(channel_id, self.ch.id)
        self.assertEqual(settings['test_duration_seconds'], 5)
        self.assertEqual(settings['connect_retries'], 1)
        self.assertEqual(settings['connect_timeout_seconds'], 10)

    def test_no_profile_runs_on_the_global_settings(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(_Thread.started[0][2])

    def test_an_unknown_profile_is_refused_and_nothing_starts(self):
        for bad in (self.quick.id + 99, 'quick'):
            resp = self._post({'profile_id': bad})
            self.assertEqual(resp.status_code, 400)
            self.assertIn('profile', resp.get_json()['error'])
        self.assertEqual(_Thread.started, [])

    def test_the_settings_reach_the_test_itself(self):
        """run_single_channel_test() hands the settings on to run_channel_test()."""
        from app import channel_tester
        seen = {}

        def fake_run(app, channel_id, job_id=None, defer_group_format=False, settings=None):
            seen['settings'] = settings
            return 7

        with patch.object(channel_tester, 'run_channel_test', side_effect=fake_run):
            got = channel_tester.run_single_channel_test(self.t.app, self.ch.id,
                                                         {'test_duration_seconds': 5})
        self.assertEqual(got, 7)
        self.assertEqual(seen['settings'], {'test_duration_seconds': 5})


class ChannelTestsJsonTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.acc = seed.make_account()
        self.ch = seed.make_channel(self.acc, name='NHL | New Jersey Devils')
        self.other = seed.make_channel(self.acc, name='Another channel')
        now = datetime.utcnow()
        self.old = seed.make_channel_test(self.ch, status=TEST_STATUS_COMPLETED,
                                          test_started_at=now - timedelta(hours=2),
                                          resolution='1920x1080', fps=59.94)
        self.failed = seed.make_channel_test(
            self.ch, test_started_at=now - timedelta(hours=1),
            error_detail='The provider served its offline clip',
            not_counted=TEST_NOT_COUNTED_OUTSIDE_GAME, not_counted_event_id=42)
        self.running = seed.make_channel_test(self.ch, test_started_at=now, test_ended_at=None)
        self.elsewhere = seed.make_channel_test(self.other, status=TEST_STATUS_COMPLETED)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _get(self, after=None, channel=None):
        q = f'?after={after}' if after is not None else ''
        return self.t.client.get(f'/api/channels/{(channel or self.ch).id}/tests{q}')

    def test_the_rows_own_tests_oldest_first(self):
        tests = self._get().get_json()['tests']
        self.assertEqual([t['id'] for t in tests], [self.old.id, self.failed.id, self.running.id])
        self.assertNotIn(self.elsewhere.id, [t['id'] for t in tests])

    def test_with_no_after_the_newest_page(self):
        from app.routes import channels as routes
        with patch.object(routes, '_TESTS_PAGE', 2):
            tests = self._get().get_json()['tests']
        self.assertEqual([t['id'] for t in tests], [self.failed.id, self.running.id])

    def test_after_leaves_out_what_the_caller_has(self):
        tests = self._get(after=self.old.id).get_json()['tests']
        self.assertEqual([t['id'] for t in tests], [self.failed.id, self.running.id])

    def test_each_says_how_it_finished(self):
        by_id = {t['id']: t for t in self._get().get_json()['tests']}
        self.assertEqual(by_id[self.old.id]['result'], 'PASS')
        self.assertEqual(by_id[self.old.id]['resolution'], '1920x1080')
        self.assertTrue(by_id[self.old.id]['finished'])
        self.assertEqual(by_id[self.failed.id]['result'], 'FAIL')
        self.assertEqual(by_id[self.failed.id]['not_counted'], TEST_NOT_COUNTED_OUTSIDE_GAME)
        self.assertEqual(by_id[self.failed.id]['not_counted_event_id'], 42)
        self.assertIsNone(by_id[self.old.id]['pre_check_recording_id'])
        self.assertNotIn('expected_duration_seconds', by_id[self.old.id])
        self.assertFalse(by_id[self.running.id]['finished'])
        self.assertIsNone(by_id[self.running.id]['result'])

    def test_bad_requests(self):
        self.assertEqual(self._get(after='x').status_code, 400)
        self.assertEqual(self.t.client.get('/api/channels/999999/tests').status_code, 404)


if __name__ == '__main__':
    unittest.main()
