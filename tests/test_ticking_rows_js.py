"""Tier 0 - util.js's ticking rows (dev/changelog/2198), driven in a real DOM.

On every list whose rows start with a checkbox and then a channel's logo, the checkbox was a
small target beside a logo that opened the channel, and coming Back lost what was ticked. So
the checkbox's whole cell (`.pick-cell`) ticks the row, a shift-click ticks every row between
the last one ticked and this one, and `pickMemory()` keeps the ticks for a Back or Forward to
the page and for nothing else.

  python3 -m unittest tests.test_ticking_rows_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'ticking_rows.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is None:
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
        _RESULT = json.loads(proc.stdout)
    return _RESULT


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class TickingRowsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_a_click_beside_the_box_ticks_the_row(self):
        self.assertEqual(self.obs['after_cell_click'], [1])

    def test_a_shift_click_ticks_every_row_between(self):
        """Rows 1 to 4, though the page redraws every row on each tick."""
        self.assertEqual(self.obs['after_shift_range'], [1, 2, 3, 4])

    def test_a_shift_click_that_unticks_unticks_the_range(self):
        """From row 4 back to row 2, a shift-click on the cell rather than the box."""
        self.assertEqual(self.obs['after_shift_untick'], [1])

    def test_a_range_survives_a_page_that_replaces_its_whole_table(self):
        """The EPG Manager redraws everything under its root on a tick; the root carries
        data-pick-list, so the anchor is not a table that is gone."""
        self.assertEqual(self.obs['whole_redraw_range'], [1, 2, 3])

    def test_the_epg_manager_marks_the_element_that_stays(self):
        with open(os.path.join(REPO, 'templates', 'epg_manager.html'), encoding='utf-8') as f:
            self.assertIn('<div id="em-root" data-pick-list>', f.read())

    def test_every_drawn_tick_box_opts_out_of_the_browsers_form_restore(self):
        """On Back the browser put a tick back by its place in the form, on another row once the
        list was drawn again, while pickMemory restored it by channel: a group's page showed a
        box ticked that the bulk bar did not count (dev/changelog/2198)."""
        import re
        for name in ('channel-search.js', 'group-detail.js', 'plain-table.js', 'epg-manager-page.js'):
            with open(os.path.join(REPO, 'static', 'js', name), encoding='utf-8') as f:
                js = f.read()
            boxes = re.findall(r'pick-cell[^<]*"?>?\s*<input type="checkbox"([^>]*)>', js)
            self.assertTrue(boxes, name)
            for attrs in boxes:
                self.assertIn('autocomplete="off"', attrs, name)

    def test_a_plain_click_on_the_box_still_ticks_it(self):
        self.assertEqual(self.obs['after_box_click'], [0, 1])

    def test_the_ticks_come_back_on_a_back_and_only_then(self):
        self.assertEqual(json.loads(self.obs['stored']), [3, 5])
        self.assertEqual(self.obs['restored_on_back'], [3, 5])
        self.assertIsNone(self.obs['restored_on_navigate'])
        self.assertIsNone(self.obs['forgotten_after_navigate'])


class LogoOpensNothingTests(unittest.TestCase):
    """Only the channel's name opens it: the logo beside the tick took the clicks that missed
    the box (dev/changelog/2198)."""

    def test_search_rows_and_cards_have_no_opening_logo(self):
        with open(os.path.join(REPO, 'static', 'js', 'channel-search.js'), encoding='utf-8') as fh:
            js = fh.read()
        self.assertNotIn('class="a-logo" data-act="open-channel"', js)
        self.assertNotIn('class="cc-logo" data-act="open-channel"', js)
        self.assertIn("'a, button, input, label, .pick-cell, .a-logocell'", js)
        self.assertEqual(js.count('class="pick-cell"'), 4)


if __name__ == '__main__':
    unittest.main()
