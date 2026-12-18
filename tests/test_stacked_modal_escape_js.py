"""Escape closes only the dialog on top when one dialog is opened from another
(static/js/util.js::wireModal).

Guards dev/docs/BUGS.md 2026-12-17 @ 08:13:59 PM "Escape in a dialog opened from a dialog
closed both". Every wired overlay listens for Escape on `document`, so with two open both
heard the key; the Add account dialog's "See each form" table was the case found.
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'stacked_modals.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class StackedModalEscapeTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
        cls.obs = json.loads(proc.stdout)

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_escape_closes_the_top_dialog_alone(self):
        self.assertEqual(self.obs['open'], ['Under', 'Over'])
        self.assertEqual(self.obs['afterOne'], ['Under'])

    def test_the_next_escape_closes_the_one_under_it(self):
        self.assertEqual(self.obs['afterTwo'], [])

    def test_a_dialog_closed_by_its_button_hands_escape_down(self):
        self.assertEqual(self.obs['afterButtonThenEscape'], [])


if __name__ == '__main__':
    unittest.main()
