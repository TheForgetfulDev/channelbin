"""A long request answered within a second or handed back as a job (app/long_jobs.py).

dev/docs/BUGS.md 2026-12-07 @ 04:03:41 PM ET: Delete missing channels, deleting an EPG source
and saving a hide rule ran inside the request with nothing on screen moving, so a person could
not tell whether the click had landed. A decorated view now runs on a thread of its own and
the request waits a moment for it; past that it answers 202 with a job the page polls.

Every other test runs the body inline (tests/support/app.py sets LONG_JOBS_INLINE); these turn
that off and drive the real route, Delete missing channels, with its body stood in for.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import g, jsonify  # noqa: E402

from app import long_jobs  # noqa: E402
from tests.support import make_test_app  # noqa: E402


class LongJobTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.t.app.config['LONG_JOBS_INLINE'] = False
        self.t.app.config['LONG_JOB_WAIT_SECONDS'] = 0.05
        self.release = threading.Event()

    def tearDown(self):
        self.release.set()
        self.t.cleanup()

    def _post(self):
        return self.t.client.post('/channels/missing-delete', json={'account_id': None})

    def _poll_until_done(self, job_id, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            body = self.t.client.get(f'/api/long-jobs/{job_id}').get_json()
            if not body['running']:
                return body
            time.sleep(0.02)
        self.fail('the job never finished')

    def test_a_quick_body_is_answered_as_it_always_was(self):
        self.t.app.config['LONG_JOB_WAIT_SECONDS'] = 5
        with mock.patch('app.routes.channels._missing_delete',
                        return_value=(jsonify({'success': True, 'deleted_count': 0}), 200)):
            resp = self._post()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {'success': True, 'deleted_count': 0})

    def test_a_slow_body_hands_back_a_job_that_reports_progress_and_its_answer(self):
        def slow(*_a, **_kw):
            long_jobs.report(done=1, total=3)
            self.release.wait(5)
            return jsonify({'success': True, 'deleted_count': 3})

        with mock.patch('app.routes.channels._missing_delete', side_effect=slow):
            resp = self._post()
            self.assertEqual(resp.status_code, 202)
            job = resp.get_json()['job']
            self.assertTrue(resp.get_json()['running'])
            self.assertEqual(job['label'], 'Deleting missing channels')
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                now = self.t.client.get(f'/api/long-jobs/{job["id"]}').get_json()
                if now['job']['done'] == 1:
                    break
                time.sleep(0.02)
            self.assertTrue(now['running'])
            self.assertEqual((now['job']['done'], now['job']['total']), (1, 3))
            self.release.set()
            done = self._poll_until_done(job['id'])
        self.assertEqual(done['job']['result'], {'status': 200,
                                                 'body': {'success': True, 'deleted_count': 3}})

    def test_a_refusal_keeps_its_status(self):
        def refuse(*_a, **_kw):
            self.release.wait(5)
            return jsonify({'error': 'An account sync is already running'}), 409

        with mock.patch('app.routes.channels._missing_delete', side_effect=refuse):
            job = self._post().get_json()['job']
            self.release.set()
            done = self._poll_until_done(job['id'])
        self.assertEqual(done['job']['result']['status'], 409)
        self.assertIn('sync', done['job']['result']['body']['error'])

    def test_a_body_that_raises_is_answered_in_words(self):
        def boom(*_a, **_kw):
            self.release.wait(5)
            raise ValueError('nope')

        with mock.patch('app.routes.channels._missing_delete', side_effect=boom), \
                self.assertLogs('app.long_jobs', level='ERROR'):
            job = self._post().get_json()['job']
            self.release.set()
            done = self._poll_until_done(job['id'])
        result = done['job']['result']
        self.assertEqual(result['status'], 500)
        self.assertIn('Deleting missing channels stopped with an error (ValueError)',
                      result['body']['error'])

    def test_the_score_replays_a_job_owes_are_run_at_its_end(self):
        def queues(*_a, **_kw):
            g.health_rescore_queued = True
            self.release.wait(5)
            return jsonify({'success': True})

        with mock.patch('app.routes.channels._missing_delete', side_effect=queues), \
                mock.patch('app.health_recompute.settle_stream_changes') as settle:
            job = self._post().get_json()['job']
            self.release.set()
            self._poll_until_done(job['id'])
        settle.assert_called_once()

    def test_an_unknown_job_is_a_404_in_words(self):
        resp = self.t.client.get('/api/long-jobs/not-a-job')
        self.assertEqual(resp.status_code, 404)
        self.assertIn('Reload the page', resp.get_json()['error'])


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'long_job_fetch.mjs')
_OBS = None


def _observe():
    global _OBS
    if _OBS is None:
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO], capture_output=True,
                              text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        _OBS = json.loads(proc.stdout)
    return _OBS


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(os.path.join(REPO, 'node_modules', 'jsdom')),
                 'jsdom not installed (npm install)')
class JsonFetchFollowsJobsTests(unittest.TestCase):
    """util.js's jsonFetch follows a 202 job to its end, so every page that already calls it
    gets the busy toast and the final answer with no change of its own."""

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_no_scenario_threw(self):
        self.assertEqual(self.obs['errors'], [])

    def test_an_ordinary_answer_is_not_polled(self):
        seen = self.obs['plain']
        self.assertEqual(seen['result'], {'success': True, 'deleted_count': 1})
        self.assertEqual(seen['polls'], [])

    def test_a_job_resolves_to_its_answer_and_shows_progress_while_it_runs(self):
        seen = self.obs['finishes']
        self.assertEqual(seen['result'], {'success': True, 'deleted_count': 4})
        self.assertEqual(seen['polls'], ['/api/long-jobs/j1'] * 2)
        self.assertEqual([s['toast'] for s in seen['seen']],
                         ['Deleting missing channels: 0 of 4', 'Deleting missing channels: 2 of 4'])
        self.assertTrue(all(s['busy'] for s in seen['seen']))
        self.assertFalse(seen['toastLeftUp'])

    def test_a_job_that_ends_refused_throws_its_error_and_status(self):
        seen = self.obs['refused']
        self.assertIsNone(seen['result'])
        self.assertEqual(seen['error'], {'message': 'An account sync is already running',
                                         'status': 409})
        self.assertFalse(seen['toastLeftUp'])

    def test_one_dropped_poll_is_asked_again_not_reported_as_a_failure(self):
        seen = self.obs['dropped_poll']
        self.assertEqual(seen['result'], {'success': True})
        self.assertIsNone(seen['error'])

    def test_a_forgotten_job_throws_the_server_s_words(self):
        seen = self.obs['forgotten']
        self.assertEqual(seen['error']['status'], 404)
        self.assertIn('no longer knows', seen['error']['message'])
        self.assertFalse(seen['toastLeftUp'])


if __name__ == '__main__':
    unittest.main()
