"""Tier 0 - hovering and clicking where recordings run on a guide grid (mockup 105,
dev/changelog/2117).

Hovering lit the one program cell under the pointer, so it read as if a click would act on that
program, while a recording often covers parts of several. Now the recordings under the pointer
light, band and outline together on every piece of them, and the cell keeps its resting look;
where two meet both light. A click where a recording runs asks every time what to open: each
recording there, earliest first, then the program.

Runs the shipped util.js + filter-bar.js + guide.js against the real /guide page and the
/api/guide/epg payload the real routes produced (tests/support/guide_recording_hover.mjs).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import db  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'guide_recording_hover.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='guide_recording_hover_js_')
    try:
        with t.app.app_context():
            acc = seed.make_account()
            one = seed.make_channel(acc, stream_id=1, name='Channel One', in_guide=True)
            two = seed.make_channel(acc, stream_id=2, name='Channel Two', in_guide=True)
            base = (datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
                    + timedelta(hours=2))

            def at(minutes):
                return base + timedelta(minutes=minutes)

            for ch, titles in ((one, ('Morning Show', 'Midday Movie', 'Evening Show')),
                               (two, ('Late Show', 'Late Movie', 'Late Show Again'))):
                for i, title in enumerate(titles):
                    seed.make_epg_entry(ch, title=title, start_time=at(60 * i), duration_minutes=60)
            # A starts inside the morning show and meets B for five minutes; D follows B with no
            # gap; C is finished; E crosses the stretch a search for "show" cuts out.
            for name, ch, start, stop, status in (
                    ('Rec A', one, 10, 70, 'SCHEDULED'),
                    ('Rec B', one, 65, 110, 'SCHEDULED'),
                    ('Rec D', one, 110, 120, 'SCHEDULED'),
                    ('Rec C', one, 130, 170, 'COMPLETED'),
                    ('Rec E', two, 40, 140, 'SCHEDULED')):
                seed.make_recording(status=status, name=name, channel_id=ch.id,
                                    start_time=at(start), stop_time=at(stop))
            db.session.commit()
            html = t.client.get('/guide').get_data(as_text=True)
            start = base - timedelta(hours=3)
            epg = t.client.get(f'/api/guide/epg?start={start:%Y-%m-%dT%H:%M:%S}'
                               f'&end={start + timedelta(hours=24):%Y-%m-%dT%H:%M:%S}').get_json()
        with open(os.path.join(tmp, 'guide.html'), 'w', encoding='utf-8') as f:
            f.write(html)
        with open(os.path.join(tmp, 'epg.json'), 'w', encoding='utf-8') as f:
            json.dump(epg, f)
        proc = subprocess.run(['node', HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stderr[-4000:]}')
        _RESULT = json.loads(proc.stdout)
        return _RESULT
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class RecordingHoverTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_booted_clean(self):
        self.assertEqual(self.obs['errors'], [])
        self.assertEqual(self.obs['collapsed']['errors'], [])

    def test_off_a_recording_nothing_lights_and_the_cell_keeps_its_own_hover(self):
        self.assertEqual(self.obs['hover_off_recording'],
                         {'bands': [], 'outlines': [], 'on_rec': []})

    def test_over_one_recording_it_lights_band_and_outline(self):
        self.assertEqual(self.obs['hover_one'],
                         {'bands': ['Rec A'], 'outlines': ['Rec A'], 'on_rec': ['Morning Show']})

    def test_where_two_meet_both_light(self):
        got = self.obs['hover_two_meet']
        self.assertEqual(got['bands'], ['Rec A', 'Rec B'])
        self.assertEqual(got['outlines'], ['Rec A', 'Rec B'])

    def test_back_to_back_the_later_one_alone(self):
        self.assertEqual(self.obs['hover_back_to_back']['bands'], ['Rec D'])

    def test_leaving_the_grid_or_the_window_clears_it(self):
        for case in ('hover_off_grid', 'hover_out_of_window'):
            self.assertEqual(self.obs[case], {'bands': [], 'outlines': [], 'on_rec': []}, case)

    def test_every_piece_of_a_recording_lights_with_collapse_gaps_on(self):
        got = self.obs['collapsed']
        self.assertEqual(got['pieces'], 2)
        self.assertEqual(got['bands'], ['Rec E', 'Rec E'])
        self.assertEqual(got['outlines'], ['Rec E', 'Rec E'])


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class RecordingClickTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_off_a_recording_the_program_opens_with_no_question(self):
        got = self.obs['click_off_recording']
        self.assertIsNone(got['menu'])
        self.assertEqual(got['chooser'], ['Morning Show'])

    def test_on_a_recording_it_asks_the_recording_then_the_program(self):
        got = self.obs['click_one']
        self.assertEqual(got['title'], 'Open the recording or the program?')
        self.assertEqual([i['text'] for i in got['items']],
                         ['Edit recording: Rec A', 'This program: Morning Show'])

    def test_choosing_the_recording_opens_it_on_the_program_it_starts_on(self):
        got = self.obs['click_one_choose']
        self.assertEqual(len(got['modal']), 1)
        self.assertEqual(got['modal'][0]['title'], 'Morning Show')
        self.assertEqual(got['modal'][0]['recording_id'], self.obs['rec_ids']['Rec A'])
        self.assertEqual(got['modal'][0]['recording_name'], 'Rec A')
        self.assertFalse(got['menu_open'])

    def test_where_two_meet_it_names_both_earliest_first(self):
        got = self.obs['click_two_meet']
        self.assertEqual(got['title'], 'Two recordings meet here')
        self.assertEqual([i['text'] for i in got['items']],
                         ['Edit recording: Rec A', 'Edit recording: Rec B',
                          'This program: Midday Movie'])
        self.assertEqual(self.obs['click_two_meet_program']['chooser'][-1], 'Midday Movie')

    def test_a_finished_recording_is_a_link_to_its_page(self):
        item = self.obs['click_completed']['items'][0]
        self.assertEqual(item['text'], 'Recording page: Rec C')
        self.assertEqual(item['tag'], 'a')
        self.assertRegex(item['href'], r'^/recordings/\d+$')

    def test_scrolling_the_grid_closes_the_menu(self):
        self.assertEqual(self.obs['menu_scroll'], {'after_no_move': True, 'after_move': False})

    def test_the_menu_stays_open_on_a_page_scrolled_down(self):
        """The scroll lock's own pin read as the page moving and closed the menu as it opened
        (dev/docs/BUGS.md 2026-12-19 05:39 PM)."""
        self.assertEqual(self.obs['menu_scrolled_page'], {'open': True, 'locked': True})

    def test_the_dialog_names_the_recording_not_the_program(self):
        """Edit recording filled the name with the program's suggested name, so a save renamed
        a recording its owner had named (dev/docs/BUGS.md 2026-12-19 04:23 PM)."""
        self.assertEqual(self.obs['dialog_name_from_chooser'], 'Rec A')
        self.assertEqual(self.obs['dialog_name_from_menu'], 'Rec B')

    def test_a_phone_asks_in_a_sheet(self):
        sheet = self.obs['click_phone'][-1]
        self.assertEqual(sheet['title'], 'Two recordings meet here')
        self.assertEqual(len(sheet['items']), 4)
        self.assertEqual(sheet['items'][2], '-')
        self.assertTrue(sheet['items'][0].startswith('Edit recording: Rec A ('))


if __name__ == '__main__':
    unittest.main()
