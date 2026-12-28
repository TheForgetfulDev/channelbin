"""Tier 0 - a dialog whose button starts work that runs for a while takes one press, counts
while it runs and keeps a refusal readable (util.js::runFromDialog()), driven through the
Delete account dialog in a real DOM.

dev/docs/BUGS.md 2026-12-28 (Delete account's live button): a second press was refused, and the
refusal closed the dialog while the first delete carried on.

  python3 -m unittest tests.test_run_from_dialog_js
"""
import json
import os
import re
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'run_from_dialog.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class RunFromDialogTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO],
                              capture_output=True, text=True, cwd=REPO, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
        cls.obs = json.loads(proc.stdout)

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_first_press_turns_the_button_off_and_a_second_sends_nothing(self):
        self.assertTrue(self.obs['pressed']['disabled'])
        self.assertEqual(self.obs['pressed']['button'], 'Deleting…')
        self.assertEqual(self.obs['pressed']['cancel'], 'Close', 'Cancel does not call the delete off')
        self.assertEqual(self.obs['sentAfterTwoPresses'], 1)

    def test_the_button_counts_what_the_job_has_done(self):
        self.assertEqual(self.obs['counting']['button'], 'Deleting… 500 of 20,000')

    def test_progress_is_said_in_the_dialog_and_in_a_toast_only_once_it_is_closed(self):
        counting = self.obs['counting']
        self.assertEqual(counting['toast'], '', 'it would sit over Close on a phone')
        self.assertIn('Deleting the account', counting['working'])
        closed = self.obs['closedWhileRunning']
        self.assertFalse(closed['open'])
        self.assertIn('Deleting the account', closed['toast'])

    def test_a_finished_run_closes_the_dialog(self):
        self.assertFalse(self.obs['finished']['open'])
        self.assertEqual(self.obs['finished']['log'], ['done'])

    def test_a_refusal_stays_in_the_dialog_and_the_button_comes_back(self):
        got = self.obs['refused']
        self.assertEqual(got['refusals'], ['A sync is <still> running.'])
        self.assertFalse(got['disabled'])
        self.assertEqual((got['button'], got['cancel']), ('Delete account', 'Cancel'))
        self.assertEqual(self.obs['pressedAgain']['refusals'], [], 'the old refusal outlived the next press')

    def test_a_refusal_after_the_dialog_was_closed_goes_to_the_page(self):
        self.assertEqual(self.obs['refusedAfterClose'], {'open': False, 'log': ['error: Not now.']})


class LongJobDialogsTests(unittest.TestCase):
    """The dialogs that stay open over a request that can run long all go through it."""

    CALLS = {'account-actions.js': 1, 'account-detail.js': 3, 'account-providers.js': 1, 'hide-rules.js': 1}

    def test_a_refusal_the_dialog_shows_is_not_said_twice(self):
        for name in ('account-detail.js', 'account-providers.js'):
            with open(os.path.join(REPO, 'static', 'js', name)) as fh:
                src = fh.read()
            self.assertEqual(len(re.findall(r'runFromDialog\(btn, \S+, \(onJob\) => (?:post|send)\(', src)),
                             src.count('quiet: true'), name)

    def test_every_such_dialog_uses_the_helper(self):
        for name, count in self.CALLS.items():
            with open(os.path.join(REPO, 'static', 'js', name)) as fh:
                self.assertEqual(len(re.findall(r'\brunFromDialog\(btn, ', fh.read())), count, name)


if __name__ == '__main__':
    unittest.main()
