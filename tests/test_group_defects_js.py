"""Test now on the Groups list, and the create flow when its formats request fails, in jsdom.

dev/docs/BUGS.md 2026-12-07 (dev/changelog/1929): "Test now" in a group's menu on the Channel
Groups list posted the start route with no body, and the route drops a one-time schedule unless
told to keep it, so a check scheduled once for later lost its schedule with nothing asked. The
list now asks the question the group's own page asks; the clone dialog's "Run it now", which
has nowhere to ask, keeps the schedule.

dev/docs/BUGS.md 2026-12-07 (dev/changelog/1932): the create flow read a failed
/api/channel-tests/formats request as "no formats", labelled every picked channel "untested" and,
adding to a locked group in the guide, listed every one as never health checked.

The Groups page is what the Flask app renders for seeded groups; the scripts are the shipped
files; the network is faked by tests/support/group_defects.mjs.

    python3 -m unittest tests.test_group_defects_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HARNESS = os.path.join(REPO, 'tests', 'support', 'group_defects.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

from app.database import db  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402

_OBS = None


def _observe():
    global _OBS
    if _OBS is not None:
        return _OBS
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='group_defects_js_')
    try:
        acct = seed.make_account(name='Acct')
        once = seed.make_group(name='Once', members=[seed.make_channel(acct, name='Alpha')],
                               in_guide=False)
        seed.set_check(once, status='SCHEDULED', recurring=False,
                       scheduled_start_time=datetime.utcnow() + timedelta(days=2))
        recur = seed.make_group(name='Recur', members=[seed.make_channel(acct, name='Bravo')],
                                in_guide=False)
        seed.set_check(recur, status='SCHEDULED', recurring=True, recur_hour=3, recur_minute=0)
        db.session.commit()
        meta = {'once': {'job_id': once.check.id}, 'recur': {'job_id': recur.check.id}}
        page = t.client.get('/channel-groups')
        assert page.status_code == 200, page.status_code
        with open(os.path.join(tmp, 'groups.html'), 'w', encoding='utf-8') as fh:
            fh.write(page.get_data(as_text=True))
        with open(os.path.join(tmp, 'meta.json'), 'w', encoding='utf-8') as fh:
            json.dump(meta, fh)
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        _OBS = {'obs': json.loads(proc.stdout), 'meta': meta}
        return _OBS
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class _Base:
    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.meta = got['obs'], got['meta']

    def test_the_harness_ran_without_an_error(self):
        self.assertNotIn('threw', self.obs)
        for key, o in self.obs.items():
            self.assertEqual(o['errors'], [], key)


class GroupsListTestNowTests(_Base, unittest.TestCase):

    def _start(self, key):
        return f"/api/channel-tests/on-demand/{self.meta[key]['job_id']}/start"

    def test_a_recurring_check_starts_without_a_question(self):
        o = self.obs['recur']
        self.assertIsNone(o['asked'])
        self.assertEqual([(p['url'], p['body']) for p in o['posts']], [(self._start('recur'), {})])

    def test_a_check_scheduled_once_asks_before_anything_is_sent(self):
        o = self.obs['once_cancel']
        self.assertEqual(o['asked']['title'], 'Run the health check of "Once" now')
        self.assertEqual(o['asked']['buttons'],
                         ['Cancel', 'Run and drop the schedule', 'Run and keep it'])
        self.assertIn('scheduled to run at', o['asked']['body'])
        self.assertEqual(o['posts'], [])

    def test_keep_and_drop_each_send_their_own_answer(self):
        self.assertEqual([(p['url'], p['body']) for p in self.obs['once_keep']['posts']],
                         [(self._start('once'), {'keep_schedule': True})])
        self.assertEqual([(p['url'], p['body']) for p in self.obs['once_drop']['posts']],
                         [(self._start('once'), {'keep_schedule': False})])

    def test_the_clone_dialogs_run_it_now_keeps_the_schedule(self):
        """A source check: the dialog has nowhere to ask, so it sends the answer that loses
        nothing."""
        with open(os.path.join(REPO, 'static/js/create-group-modal.js'), encoding='utf-8') as fh:
            js = fh.read()
        start = js.index('/start`', js.index('data-cg="run-check"'))
        self.assertIn("body: JSON.stringify({ keep_schedule: true })", js[start:start + 200])


class CreateFlowFormatsTests(_Base, unittest.TestCase):

    def test_a_loaded_answer_names_formats_and_the_untested(self):
        o = self.obs['formats_ok']
        self.assertEqual(o['meta'][1], 'untested')
        self.assertNotEqual(o['meta'][0], 'untested')
        self.assertNotIn('Could not load', o['picked'])
        self.assertIn('Bravo - never health checked', o['notice'])
        self.assertNotIn('Alpha', o['notice'])

    def test_a_failed_request_calls_no_channel_untested(self):
        o = self.obs['formats_failed']
        self.assertEqual(o['meta'], ['', ''])
        self.assertIn("Could not load these channels' formats", o['picked'])

    def test_a_failed_request_lists_nobody_as_never_health_checked(self):
        o = self.obs['formats_failed']
        self.assertIn('locked to 1920x1080 @ 60', o['notice'])
        self.assertIn('could not be loaded', o['notice'])
        self.assertNotIn('never health checked', o['notice'])


class CreateFlowScreensTests(_Base, unittest.TestCase):
    """Search's Merge into one channel, start to end (dev/changelog/2266)."""

    def test_the_intro_is_shown_again_and_sends_a_set_to_test_elsewhere(self):
        o = self.obs['made_running']
        self.assertEqual(o['errors'], [])
        self.assertEqual(o['intro']['title'], 'New merged channel')
        self.assertIn('several copies of one channel', o['intro']['body'])
        self.assertIn('use Add to a channel collection instead', o['intro']['body'])
        self.assertNotIn('Test these channels', o['intro']['body'])

    def test_the_last_screen_offers_the_tv_guide_once_it_exists(self):
        o = self.obs['made_running']
        self.assertIn('Alpha feeds was made from 2 channels. Its health check is running now.', o['last']['body'])
        self.assertEqual(o['last']['buttons'], ['Not now', 'Set it up for the TV Guide'])
        self.assertEqual(o['link'], '/channel-groups/40')
        self.assertNotIn('None of these channels has been checked', o['last']['body'])

    def test_with_nothing_measured_it_says_to_wait_for_the_first_check(self):
        body = self.obs['made_unmeasured']['last']['body']
        self.assertIn('None of these channels has been checked yet', body)
        self.assertIn('Its health check has no schedule', body)


if __name__ == '__main__':
    unittest.main()
