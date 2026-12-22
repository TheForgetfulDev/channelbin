"""Tier 0 - the Dashboard timeline keeps time, driven in a real DOM.

Guards dev/docs/BUGS.md 2026-09-21 "The Dashboard timeline froze at page load". Every
position the card draws comes from TL.data.now, the server's render time embedded in the
page, and nothing reassigned it - so the axis, the bars and a live recording's fill stayed
where they were while the row beneath them counted up from SSE. Invariants:

  (a) The page registers a 60-second tick.
  (b) After a minute the drawing has moved: the hour ticks, the grid lines and every bar
      slide left by PX_PER_MIN_DESKTOP pixels per elapsed minute, and the captured share of
      a live recording's bar grows.
  (c) The now-line does NOT move, and neither does the track width. TL.start is always
      now - TL_BACK_HOURS, so tlPx(now) is a constant: NOW is a fixed post and the drawing
      slides underneath it. This is asserted so a later change cannot "fix" it.
  (d) A hidden tab renders nothing, however many periods pass.
  (e) Becoming visible again renders immediately, catching up all of it at once.
  (f) The rebuild keeps the region whole - the scroller, the bar count and the tooltip every
      bar carries survive it.
  (g) No hour label sits under the NOW line, which would cross it (mockup 92); its grid
      line stays.

tests/support/dashboard_timeline.mjs replays this against the markup the dashboard route
really rendered; every assertion lives here.

  python3 -m unittest tests.test_dashboard_timeline_tick
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.database import REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_recording  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'dashboard_timeline.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

# static/js/util.js - the one timeline scale, shared with the TV Guide. Restated here as the
# expected result rather than imported, because a test that derived it from the same source
# as the code would pass whatever that source said.
PX_PER_MIN_DESKTOP = 4

_RESULT = {}


def _observe(zone=None):
    """The harness's measurements, with the page's display timezone replaced by `zone` when
    one is given (the server renders it into a meta tag the script reads)."""
    if zone in _RESULT:
        return _RESULT[zone]
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='dashboard_timeline_js_')
    try:
        with t.app.app_context():
            acc = make_account(name='Acct One')
            ch = make_channel(acc, name='Channel One')
            # Seeded around the render time by make_recording's defaults: an hour in and an
            # hour to go, so the bar is inside the window with a fill that can grow.
            make_recording(status=REC_STATUS_IN_PROGRESS, name='Live', channel_id=ch.id)
            make_recording(status=REC_STATUS_SCHEDULED, name='Upcoming', channel_id=ch.id)
            # Past the window's far edge, so the count line has something to call "later".
            far = datetime.utcnow() + timedelta(days=3)
            make_recording(status=REC_STATUS_SCHEDULED, name='Far off', channel_id=ch.id,
                           start_time=far, stop_time=far + timedelta(hours=1))
            db.session.commit()
        html = t.app.test_client().get('/').get_data(as_text=True)
        if zone:
            html, n = re.subn(r'(<meta name="display-tz" content=")[^"]*(")', rf'\g<1>{zone}\g<2>', html)
            assert n == 1, 'the page names its display timezone once'
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(html)
        proc = subprocess.run(['node', HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stderr[-4000:]}')
        _RESULT[zone] = json.loads(proc.stdout)
        return _RESULT[zone]
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class TimelineClockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_the_page_ran_without_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_seeded_page_drew_a_timeline_to_measure(self):
        """Without this the movement assertions below would pass on an empty card."""
        self.assertTrue(self.obs['initial']['scrollerPresent'])
        self.assertGreaterEqual(self.obs['initial']['bars'], 2)
        self.assertTrue(self.obs['initial']['tickLefts'])
        self.assertTrue(self.obs['initial']['fillWidths'])

    def test_the_count_line_says_where_the_rest_are_and_what_is_drawn(self):
        """dev/changelog/1292: "9 jobs in this window, 3 outside it" on an empty install
        left a new user asking what jobs they had set up, and where "outside" was."""
        counts = self.obs['initial']['counts']
        self.assertIn('1 more later', counts)
        self.assertNotIn('outside', counts)
        self.assertNotIn('earlier', counts, 'a finished recording is not on Home')
        self.assertTrue(any(t.startswith("Of ChannelBin's own work, the health checks")
                            for t in self.obs['initial']['tips']))

    def test_with_no_long_job_there_is_no_other_job_key(self):
        """Other job is keyed only when one is drawn (mockup 92); the four others always."""
        legend = self.obs['initial']['legend']
        self.assertEqual(legend[:4], ['Recording', 'Finishing', 'Scheduled', 'Health check'])
        self.assertNotIn('Other job', legend)

    def test_no_hour_label_sits_under_the_now_line(self):
        """(g) - drawn at five past an hour, so that hour's line is under NOW every run."""
        snap = self.obs['nearTheHour']
        for key in ('initial', 'afterOneMinute', 'afterBecomingVisible', 'nearTheHour'):
            for left in self.obs[key]['tickLefts']:
                self.assertGreaterEqual(abs(left - self.obs[key]['nowLeft']), 30, key)
        under = [g for g in snap['gridLefts'] if abs(g - snap['nowLeft']) < 30]
        self.assertEqual(len(under), 1, 'the hour under NOW keeps its grid line')

    def test_a_sixty_second_tick_is_registered(self):
        self.assertEqual(self.obs['ticksFound'], 1,
                         f"interval periods registered: {self.obs['intervalPeriods']}")

    def _shift(self, before, after, minutes):
        self.assertEqual(len(before), len(after))
        self.assertTrue(before)
        for b, a in zip(before, after):
            self.assertAlmostEqual(b - a, PX_PER_MIN_DESKTOP * minutes, places=1)

    def _shift_ticks(self, before, after, minutes):
        """The hour ticks, matched by the hour each one names rather than by position.

        The window is anchored to `now`, so advancing the clock across an hour boundary
        adds a tick at one end and drops one off the other: index N is a different hour in
        the two snapshots, and comparing by position reports a whole hour of travel
        (240px) as a regression. That made this test fail purely on what time of day the
        suite ran (dev/docs/BUGS.md 2026-09-21 @ 08:08:00 AM ET)."""
        b = dict(zip(before['tickLabels'], before['tickLefts']))
        a = dict(zip(after['tickLabels'], after['tickLefts']))
        shared = [k for k in b if k in a]
        self.assertTrue(shared, 'no hour survived the advance - nothing was compared')
        for k in shared:
            self.assertAlmostEqual(b[k] - a[k], PX_PER_MIN_DESKTOP * minutes, places=1, msg=k)

    def test_the_axis_slides_left_one_scale_step_per_minute(self):
        i, m = self.obs['initial'], self.obs['afterOneMinute']
        self._shift_ticks(i, m, 1)

    def test_the_hour_ticks_sit_on_grid_lines(self):
        """Both come from one loop over the same hours, so every label sits on a grid line;
        the grid has one more only where the label under NOW was left off."""
        for key in ('initial', 'afterOneMinute', 'afterBecomingVisible'):
            snap = self.obs[key]
            self.assertTrue(set(snap['tickLefts']) <= set(snap['gridLefts']), key)
            self.assertLessEqual(len(snap['gridLefts']) - len(snap['tickLefts']), 1, key)

    def test_every_bar_slides_with_the_axis(self):
        i, m = self.obs['initial'], self.obs['afterOneMinute']
        self._shift(i['barLefts'], m['barLefts'], 1)

    def test_a_live_recordings_fill_grows(self):
        i, m = self.obs['initial'], self.obs['afterOneMinute']
        self.assertEqual(len(i['fillWidths']), len(m['fillWidths']))
        for b, a in zip(i['fillWidths'], m['fillWidths']):
            self.assertGreater(a, b)

    def test_the_now_line_and_the_track_width_never_move(self):
        for key in ('afterOneMinute', 'afterHiddenTicks', 'afterBecomingVisible'):
            self.assertEqual(self.obs[key]['nowLeft'], self.obs['initial']['nowLeft'], key)
            self.assertEqual(self.obs[key]['trackWidth'], self.obs['initial']['trackWidth'], key)

    def test_a_hidden_tab_renders_nothing(self):
        self.assertEqual(self.obs['afterHiddenTicks'], self.obs['afterOneMinute'])

    def test_becoming_visible_catches_up_every_skipped_period_at_once(self):
        m, v = self.obs['afterOneMinute'], self.obs['afterBecomingVisible']
        self._shift_ticks(m, v, 10)
        self._shift(m['barLefts'], v['barLefts'], 10)

    def test_the_rebuild_keeps_the_region_whole(self):
        for key in ('afterOneMinute', 'afterBecomingVisible'):
            after = self.obs[key]
            self.assertTrue(after['scrollerPresent'], key)
            self.assertEqual(after['bars'], self.obs['initial']['bars'], key)
            # The phone bottom sheet is built from the tapped node's own data-tip, so a
            # rebuild that dropped it would take the only way to read a bar on a phone. Its
            # first line names the bar; a later one ("starts in 2h") ages with the clock.
            self.assertEqual([t.split('\n')[0] for t in after['tips']],
                             [t.split('\n')[0] for t in self.obs['initial']['tips']], key)
            self.assertEqual(after['counts'], self.obs['initial']['counts'], key)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class TimelineHourTicksFollowTheDisplayZoneTests(unittest.TestCase):
    """The ticks were cut at the browser's hour and labeled in the configured zone, so a zone a
    half hour off the browser's read ":30" on every tick (dev/changelog/2174)."""

    def test_every_tick_is_on_the_hour_in_a_half_hour_zone(self):
        for zone in ('Asia/Kolkata', 'America/St_Johns', 'Asia/Kathmandu'):
            obs = _observe(zone)
            self.assertEqual(obs['errors'], [], zone)
            labels = obs['initial']['tickLabels']
            self.assertTrue(labels, zone)
            for label in labels:
                self.assertRegex(label, r':00(\s|$)', f'{zone}: {label!r}')

    def test_ticks_stay_one_hour_apart(self):
        lefts = _observe('Asia/Kolkata')['initial']['gridLefts']
        gaps = {round(b - a, 1) for a, b in zip(lefts, lefts[1:])}
        self.assertEqual(gaps, {PX_PER_MIN_DESKTOP * 60.0})


if __name__ == '__main__':
    unittest.main()
