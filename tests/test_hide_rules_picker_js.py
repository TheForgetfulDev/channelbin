"""Tier 0 - the Hide Channels page's category picker, driven in a real DOM.

Three behaviors added to the picker (dev/changelog/1995):

- A category an *enabled* rule already hides never reaches the picker - neither the flat
  list nor the grouped one - and a line above the controls says how many were left out.
- Each row's "Edit as pattern" opens the pattern form prefilled with that category, and Back
  (from there, or from a group's "Hide all") returns to the picker with its search, view,
  account filter, sort and ticks exactly as they were - never a fresh picker.
- The Grouped view gets its own Sort for the groups themselves (name / category count /
  channel count, each both ways, defaulting to name A-Z), separate from the column sort
  inside each group.

tests/support/hide_rules_picker.mjs runs the shipped util.js, sort-menu.js, filter-bar.js,
plain-table.js and hide-rules.js against the page the Flask app really rendered; the picker's own categories/preview calls are
faked here since they are not what this file is about. Every assertion lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_hide_rules_picker_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'hide_rules_picker.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='hide_rules_picker_js_')
    try:
        with t.app.app_context():
            acct = seed.make_account(name='Alpha')
            db.session.commit()
            acct_id = acct.id
        resp = t.app.test_client().get('/channels/hide-rules')
        if resp.status_code != 200:
            raise AssertionError(f'/channels/hide-rules answered {resp.status_code}')
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(resp.get_data(as_text=True))
        with open(os.path.join(tmp, 'ids.json'), 'w', encoding='utf-8') as f:
            json.dump({'account_id': acct_id}, f)
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        _RESULT = json.loads(proc.stdout)
        return _RESULT
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class CategoryPickerTests(unittest.TestCase):

    def _view(self, name):
        got = _observe()[name]
        self.assertNotIn('error', got, got.get('error'))
        self.assertEqual(got.get('errors', []), [], name)
        return got

    def test_hidden_categories_are_left_off_the_flat_list(self):
        v = self._view('flat_list')
        self.assertEqual(sorted(v['names']),
                         sorted(['AR| News', 'AR| Sports', 'AR| Movies', 'ZZ| Sports',
                                'ZZ| Movies', 'BBC News']))
        self.assertNotIn('UK| News', v['names'])
        self.assertNotIn('FR| News', v['names'])
        self.assertEqual(v['leftOut'], '2 categories already hidden aren\'t listed.')

    def test_hidden_categories_are_left_off_the_grouped_list(self):
        v = self._view('grouped_list')
        self.assertNotIn('UK| News', v['names'])
        self.assertNotIn('FR| News', v['names'])
        self.assertEqual(v['leftOut'], '2 categories already hidden aren\'t listed.')

    def test_a_category_whose_rule_is_disabled_is_not_left_out(self):
        v = self._view('disabled_rule_shown')
        self.assertIn('DE| Sport', v['names'])
        self.assertEqual(v['leftOut'], '')

    def test_edit_as_pattern_opens_the_form_prefilled(self):
        v = self._view('edit_as_pattern')
        self.assertEqual(v['form']['title'], 'Add rule - category pattern')
        self.assertEqual(v['form']['pattern'], 'AR| Sports')
        self.assertEqual(v['form']['account'], '1')

    def test_back_from_edit_as_pattern_keeps_the_pickers_state(self):
        v = self._view('edit_as_pattern_back')
        self.assertTrue(v['pickerReopened'])
        self.assertEqual(v['search'], 'ar')
        self.assertEqual(v['view'], 'grouped')
        self.assertEqual(v['pickedCount'], '1 selected')

    def test_back_from_hide_all_returns_to_the_picker(self):
        v = self._view('hideall_back')
        self.assertTrue(v['pickerReopened'])
        self.assertEqual(v['view'], 'grouped')

    def test_grouped_view_defaults_to_name_a_to_z(self):
        v = self._view('group_sort_default')
        self.assertEqual(v['order'], ['AR|', 'BBC', 'ZZ|', '(other)'])

    def test_grouped_view_name_sort_reverses_and_keeps_other_last(self):
        v = self._view('group_sort_name_reversed')
        self.assertEqual(v['order'], ['ZZ|', 'BBC', 'AR|', '(other)'])

    def test_grouped_view_sorts_by_category_count_both_ways(self):
        v = self._view('group_sort_category_count')
        self.assertEqual(v['first_click'], ['AR|', 'ZZ|', 'BBC'])
        self.assertEqual(v['second_click'], ['BBC', 'ZZ|', 'AR|'])

    def test_grouped_view_sorts_by_channel_count(self):
        v = self._view('group_sort_channel_count')
        self.assertEqual(v['order'], ['ZZ|', 'AR|', 'BBC'])

    def test_the_column_sort_inside_a_group_is_unaffected_by_the_group_sort(self):
        v = self._view('inner_column_sort_unaffected')
        self.assertEqual(v['innerNames'], ['AR| Sports', 'AR| News', 'AR| Movies'])
        self.assertEqual(v['groupOrderBefore'], v['groupOrderAfter'])
        self.assertEqual(v['groupOrderBefore'], ['ZZ|', 'AR|', 'BBC'])


if __name__ == '__main__':
    unittest.main()
