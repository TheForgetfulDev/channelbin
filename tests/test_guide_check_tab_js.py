"""The TV Guide's Health check tab in a browser's terms (static/js/guide-check.js, mockup 105,
dev/changelog/2118): the two tabs hide and show the grid and the pane and give each an
address, and the pane's buttons call the check's own routes, the schedule through the shared
dialog (schedule-fields.js::openCheckSchedule). Driven by tests/support/guide_check_tab.mjs
over the page the server drew.

    python3 -m unittest tests.test_guide_check_tab_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.database import ChannelGroup, JobRun  # noqa: E402
from tests.support import make_test_app, seed  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(shutil.which('node'), 'node is not on PATH')
class GuideCheckTabJsTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        t = make_test_app()
        try:
            with t.app.app_context():
                acct = seed.make_account()
                ch = seed.make_channel(acct, stream_id=1, name='Fox Sports 1', in_guide=True)
                group = ChannelGroup.query.filter_by(is_system=True).one()
                job = seed.set_check(group, status='SCHEDULED', recurring=True, recur_day=0,
                                     recur_hour=3, recur_minute=0, recur_paused=True)
                cls.job_id = job.id
                t0 = datetime.utcnow() - timedelta(hours=5)
                db.session.add(JobRun(job_id=f'od_job_{job.id}', started_at=t0,
                                      finished_at=t0 + timedelta(minutes=3), outcome='SUCCESS'))
                seed.make_channel_test(ch, all_null=False, status='COMPLETED', job_id=job.id,
                                       test_started_at=t0 + timedelta(seconds=5))
                db.session.commit()
                html = t.client.get('/guide?tab=check').get_data(as_text=True)
        finally:
            t.cleanup()
        with tempfile.NamedTemporaryFile('w', suffix='.html', delete=False) as fh:
            fh.write(html)
            page = fh.name
        try:
            proc = subprocess.run(['node', os.path.join(REPO, 'tests', 'support', 'guide_check_tab.mjs'),
                                   REPO, page], capture_output=True, text=True, timeout=60, cwd=REPO)
        finally:
            os.unlink(page)
        if proc.returncode:
            raise AssertionError(proc.stderr)
        cls.out = json.loads(proc.stdout)

    def api(self, tail):
        return f'/api/channel-tests/on-demand/{self.job_id}/{tail}'

    def test_no_script_errors(self):
        self.assertEqual(self.out['errors'], [])

    def test_the_check_tab_shows_the_pane_and_hides_the_grid(self):
        self.assertEqual(self.out['opened'], {'toolbar': False, 'card': False, 'pane': True})
        self.assertEqual(self.out['check_tab'], {'toolbar': False, 'card': False, 'pane': True})

    def test_the_guide_tab_shows_the_grid_and_has_an_address(self):
        self.assertEqual(self.out['guide_tab'], {'toolbar': True, 'card': True, 'pane': False})
        self.assertEqual(self.out['guide_address'], '?tab=guide')

    def test_choosing_the_check_tab_reads_the_pane_again(self):
        self.assertGreaterEqual(self.out['gets_after_check'], 1)

    def test_resume_schedule_and_test_now_call_the_checks_routes(self):
        self.assertEqual([p['url'] for p in self.out['resume']], [self.api('resume-schedule')])
        self.assertEqual([p['url'] for p in self.out['start']], [self.api('start')])

    def test_change_the_schedule_opens_the_shared_dialog_and_saves_none_as_unschedule(self):
        self.assertIn('Schedule', self.out['dialog_title'])
        self.assertEqual(self.out['dialog_modes'], ['None', 'One time', 'Recurring*'])
        self.assertEqual([p['url'] for p in self.out['unschedule']], [self.api('unschedule')])
        self.assertTrue(self.out['pane_after']['pane'])


if __name__ == '__main__':
    unittest.main()
