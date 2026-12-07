"""The run-now question against a real confirm/cancel choice.

dev/changelog/555. jobs.js got this fix in dev/changelog/446 (a confirm()
overloading OK/Cancel to decide the fate of the *next scheduled run*, not
whether to run at all - Cancel meant "run it, and drop the schedule"). This
guards the equivalent run-now case on the group page, which used the same
overloaded confirm() until then. The question itself is util.js's
runCheckNowPrompt() since dev/changelog/1929, shared with the Groups list
and a dynamic category's page; tests/test_group_defects_js.py clicks it.

    python3 -m unittest tests.test_group_detail_run_now_modal
"""
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as fh:
        return fh.read()


class RunNowModalTests(unittest.TestCase):
    def setUp(self):
        util = _read('static/js/util.js')
        m = re.search(r'function runCheckNowPrompt\(.*?\n\}\n', util, re.S)
        self.assertIsNotNone(m, 'runCheckNowPrompt not found in util.js')
        self.prompt = m.group(0)
        js = _read('static/js/group-detail.js')
        m = re.search(r"case 'run-now':(.*?)\n        return;", js, re.S)
        self.assertIsNotNone(m, 'run-now case not found in group-detail.js')
        self.case_body = m.group(1)

    def test_no_blocking_browser_dialog(self):
        """The question must not fall back to a native confirm() - Cancel
        in the old dialog silently ran the job anyway."""
        for src in (self.prompt, self.case_body):
            self.assertNotIn('confirm(', re.sub(r'//[^\n]*', '', src))
        self.assertIn('buildModal(', self.prompt)
        self.assertIn('runCheckNowPrompt(', self.case_body)

    def test_cancel_is_a_real_option_that_does_not_run_the_job(self):
        """Three explicit buttons - Cancel carries no onClick, so it runs nothing."""
        cancel_entry = re.search(r"\{\s*label:\s*'Cancel'[^}]*\}", self.prompt)
        self.assertIsNotNone(cancel_entry)
        self.assertNotIn('onRun', cancel_entry.group(0))
        self.assertNotIn('onClick', cancel_entry.group(0))

    def test_both_run_outcomes_are_named_verbs(self):
        for label in ('Run and drop the schedule', 'Run and keep it', 'Cancel'):
            self.assertIn(label, self.prompt)

    def test_both_run_outcomes_hit_the_start_endpoint_with_the_right_flag(self):
        self.assertRegex(self.prompt, r"'Run and drop the schedule'[^}]*onRun\(false\)")
        self.assertRegex(self.prompt, r"'Run and keep it'[^}]*onRun\(true\)")
        self.assertIn("onRun: (keep) => runAndReload(jobApi('start'), { keep_schedule: keep })",
                      self.case_body)


if __name__ == '__main__':
    unittest.main()
