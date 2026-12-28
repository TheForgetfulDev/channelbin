"""Where Home says each health check will run (mockup 92, dev/changelog/1992).

app/check_window.py::tonight_plan() projects the window's checks the way the dispatcher runs
them: in due_jobs()' order, one at a time, each at the first dispatch tick after the one before
it ends, none once the window has closed, each as long as check_seconds() says - the average of
its last successful runs, as Jobs shows it, else its settings' estimate. Home's Health check card
words the next one from it.

  python3 -m unittest tests.test_home_check_plan
"""
import json
import os
import shutil
import subprocess
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from app import check_window
from tests.support.app import make_test_app

START = datetime(2026, 12, 12, 7, 0)       # naive UTC, a window of four hours
END = START + timedelta(hours=4)
CFG = {'window': {'dispatch_interval_minutes': 5}}


def _job(jid, name='Check'):
    return SimpleNamespace(id=jid, name=f'{name} {jid}')


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TonightPlanTests(unittest.TestCase):
    def _plan(self, jobs, seconds, now=START - timedelta(hours=2), **kw):
        with mock.patch.object(check_window, 'next_occurrence', return_value=(START, END)), \
                mock.patch.object(check_window, 'due_jobs', return_value=jobs), \
                mock.patch.object(check_window, 'check_seconds',
                                  return_value={j.id: (s, 3) for j, s in zip(jobs, seconds)}):
            return check_window.tonight_plan(CFG, now, **kw)

    def test_checks_run_one_at_a_time_on_the_dispatchers_ticks(self):
        """The ticks fall where hc_window_dispatch's next run puts them, every 5 minutes."""
        plan = self._plan([_job(1), _job(2)], [3600 + 60, 600],
                          dispatch_next=START + timedelta(minutes=3))
        starts = [c['start'] for c in plan['checks']]
        self.assertEqual(starts[0], START + timedelta(minutes=3))
        # The first ends at 08:04, so the second waits for the 08:08 tick.
        self.assertEqual(starts[1], START + timedelta(hours=1, minutes=8))
        self.assertEqual(plan['checks'][1]['stop'], starts[1] + timedelta(seconds=600))

    def test_without_the_dispatchers_next_run_the_ticks_fall_on_the_windows_start(self):
        plan = self._plan([_job(1)], [60])
        self.assertEqual(plan['checks'][0]['start'], START)

    def test_a_check_the_window_closes_on_is_not_listed_but_left_over(self):
        plan = self._plan([_job(1), _job(2), _job(3)], [3 * 3600, 3600, 60])
        self.assertEqual([c['job'].id for c in plan['checks']], [1, 2])
        self.assertEqual([j.id for j in plan['left_over']], [3])
        self.assertEqual(self._plan([_job(1)], [60])['left_over'], [])

    def test_a_check_running_now_moves_the_first_one_back(self):
        now = START + timedelta(minutes=10)
        plan = self._plan([_job(1)], [60], now=now, busy_until=now + timedelta(minutes=12))
        self.assertEqual(plan['checks'][0]['start'], START + timedelta(minutes=25))


class CheckSecondsTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_the_average_of_its_runs_else_its_settings_estimate(self):
        """The Jobs page's own average (database.get_job_duration_estimates), so the two pages
        never draw two lengths for one check; a run stopped short is FAILED and left out."""
        from app.database import JOB_RUN_FAILED, JOB_RUN_SUCCESS, record_job_run
        t0 = datetime.utcnow() - timedelta(days=1)
        record_job_run('od_job_1', t0, t0 + timedelta(seconds=600), JOB_RUN_SUCCESS)
        record_job_run('od_job_1', t0, t0 + timedelta(seconds=800), JOB_RUN_SUCCESS)
        record_job_run('od_job_1', t0, t0 + timedelta(seconds=30), JOB_RUN_FAILED)
        with mock.patch.object(check_window, 'estimates', return_value={2: {'seconds': 999}}):
            got = check_window.check_seconds([_job(1), _job(2)], CFG)
        self.assertEqual(got[1], (700, 2))
        self.assertEqual(got[2], (999, 0))


class NextOccurrenceTests(unittest.TestCase):
    """The window a plan is drawn in: the one open now, else the next to open, in the display
    timezone, across midnight included."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _at(self, local_day, hh, mm=0):
        from app.tz_utils import to_naive_utc
        return to_naive_utc(datetime.combine(local_day, datetime.min.time()).replace(hour=hh, minute=mm))

    def test_a_window_across_midnight(self):
        from app.tz_utils import to_local
        cfg = {'window': {'start': '23:00', 'end': '01:00'}}
        day = to_local(datetime.utcnow()).date()
        # Open now: the occurrence that opened tonight.
        self.assertEqual(check_window.next_occurrence(cfg, self._at(day, 23, 30)),
                         (self._at(day, 23), self._at(day + timedelta(days=1), 1)))
        # Midday: tonight's, ending tomorrow.
        start, end = check_window.next_occurrence(cfg, self._at(day, 12))
        self.assertEqual(start, self._at(day, 23))
        self.assertEqual(end, self._at(day + timedelta(days=1), 1))

    def test_after_the_window_closed_it_is_tomorrows(self):
        from app.tz_utils import to_local
        cfg = {'window': {'start': '02:00', 'end': '06:00'}}
        day = to_local(datetime.utcnow()).date()
        start, end = check_window.next_occurrence(cfg, self._at(day, 7))
        self.assertEqual(start, self._at(day + timedelta(days=1), 2))
        self.assertEqual(end, self._at(day + timedelta(days=1), 6))

    def test_a_settings_estimate_is_kept_not_counted_on_every_render(self):
        """Home renders on every region swap; an estimate counts a check's streams
        (dev/changelog/1992)."""
        with mock.patch.object(check_window, 'estimates', return_value={5: {'seconds': 300}}) as est:
            check_window.check_seconds([_job(5)], CFG)
            check_window.check_seconds([_job(5)], CFG)
        self.assertEqual(est.call_count, 1)


class NextCheckWordsTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_the_next_check_then_the_windows_others(self):
        from app.routes.dashboard import _next_check_words
        now = datetime.utcnow()
        runs = [{'job': _job(1, 'NBC'), 'start': now + timedelta(hours=2), 'seconds': 1500,
                 'window': True},
                {'job': _job(2, 'FS1'), 'start': now + timedelta(hours=3), 'seconds': 600,
                 'window': True}]
        words = _next_check_words({'runs': runs, 'window': {'label': '2:00 AM-6:00 AM'}}, now, None)
        self.assertTrue(words.startswith('Next: NBC 1, at '), words)
        self.assertIn('(in 2h), for about 25 minutes.', words)
        self.assertIn('Then FS1 2, in the health check window, 2:00 AM-6:00 AM.', words)

    def test_a_check_the_window_closes_on_is_named(self):
        from app.routes.dashboard import _next_check_words
        now = datetime.utcnow()
        runs = [{'job': _job(1, 'NBC'), 'start': now + timedelta(hours=2), 'seconds': 600,
                 'window': True}]
        words = _next_check_words({'runs': runs, 'window': {'label': '', 'left_over': [
            _job(2, 'FS1'), _job(3, 'FS2')]}}, now, None)
        self.assertTrue(words.endswith('The window closes before FS1 2 and FS2 3 can start.'), words)

    def test_nothing_scheduled_says_what_the_tv_guide_check_does(self):
        from app.routes.dashboard import _next_check_words
        now = datetime.utcnow()
        empty = {'runs': [], 'window': {'label': ''}}
        self.assertIn('has no schedule, so nothing tests your TV Guide channels',
                      _next_check_words(empty, now, ('TV Guide health check', '')))
        self.assertEqual('"TV Guide health check" tests the channels in your TV Guide every day.',
                         _next_check_words(empty, now, ('TV Guide health check', 'every day')))



class TimelineCheckPayloadTests(unittest.TestCase):
    """Home's Timeline draws each check of the plan as a bar (mockup 92, dev/changelog/1993):
    as long as the plan says, with what its settings say beside it, its guard and its page."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_a_window_check_carries_its_length_its_settings_and_its_page(self):
        from app.config import load_config
        from app.database import JOB_RUN_SUCCESS, record_job_run
        from app.routes.dashboard import _timeline_payload
        from tests.support import seed
        acc = seed.make_account(name='Acct')
        channels = [seed.make_channel(acc, name=f'Ch {i}') for i in range(2)]
        job = seed.make_test_job(name='NBC - health check', channels=channels,
                                 status='SCHEDULED', recurring=True, recur_use_window=True)
        t0 = datetime(2026, 1, 1)
        record_job_run(f'od_job_{job.id}', t0, t0 + timedelta(minutes=20), JOB_RUN_SUCCESS)
        now = datetime(2026, 12, 12, 1, 0)
        start = now + timedelta(hours=2)
        late = seed.make_test_job(name='Late', status='SCHEDULED')
        checks = {'window': {'start': start, 'end': start + timedelta(hours=4), 'label': '',
                             'left_over': [late]},
                  'runs': [{'job': job, 'start': start, 'stop': start + timedelta(minutes=20),
                            'seconds': 1200, 'runs': 1, 'window': True, 'retry': False}]}
        cfg = load_config()
        payload = _timeline_payload([], [acc], now, checks, cfg)
        ms = payload['now']
        self.assertEqual(payload['window'], {'start': ms + 2 * 3600000, 'end': ms + 6 * 3600000,
                                             'left_over': ['Late']})
        check, = payload['checks']
        self.assertEqual((check['start'] - ms, check['stop'] - ms),
                         (2 * 3600000, 2 * 3600000 + 1200000))
        self.assertEqual((check['seconds'], check['runs'], check['window']), (1200, 1, True))
        self.assertEqual((check['channels'], check['accounts']), (2, 1))
        self.assertEqual(check['est_seconds'],
                         check_window.estimate_terms(job, cfg['channel_testing'])['seconds'])
        self.assertEqual(check['est_seconds'],
                         2 * check['test_seconds'] + check['wait_seconds'])
        self.assertIsNone(check['schedule'], 'a window check runs when the window lets it')
        self.assertEqual(check['guard']['what'], 'health check')
        self.assertEqual(check['url'], f'/channel-groups/{job.group_id}')


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
class CheckTipTests(unittest.TestCase):
    def tip(self, accounts):
        with open(os.path.join(REPO, 'static', 'js', 'dashboard.js'), encoding='utf-8') as f:
            src = f.read()
        fn = src[src.index('function checkTip('):src.index('function jobTip(')]
        check = {'name': 'A', 'channels': 53, 'accounts': accounts, 'test_seconds': 5, 'wait_seconds': 10,
                 'profile': 'Quick', 'runs': 0, 'est_seconds': 200, 'start': 0, 'stop': 1, 'schedule': 'daily'}
        js = ("const TL = {data: {}}; const counted = (n, w) => `${n} ${w}s`; const fmtClock = String; "
              f"const tlDur = (ms) => `${{ms / 1000}}s`; {fn} console.log(checkTip({json.dumps(check)}, ''));")
        return subprocess.run(['node', '-e', js], capture_output=True, text=True, timeout=60, check=True).stdout

    def test_the_tooltip_names_the_accounts_testing_at_once(self):
        self.assertIn('53 channels, 5 s each and 10 s between, on 4 accounts at once (Quick)', self.tip(4))
        self.assertIn('10 s between (Quick)', self.tip(1))


if __name__ == '__main__':
    unittest.main()
