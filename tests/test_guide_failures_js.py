"""Tier 0 - the TV Guide says so when a request it makes fails, driven in a real DOM.

A failed grid fetch was logged to the console only, so a first load that failed left an empty
guide with nothing said for up to five minutes, and a failed layout save, saved-search save or
saved-search delete was swallowed by an empty .catch (dev/changelog/2174). Invariants:

  (a) A grid that cannot be loaded says so, once per run of failures; a good load ends the run,
      so the next failure says so again.
  (b) A layout that does not save says so and why.
  (c) A saved search that is not saved, or not deleted, says so and why.
  (d) None of these says anything when the request works.

tests/support/guide_failures.mjs replays each scenario against the page the route rendered.

  python3 -m unittest tests.test_guide_failures_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'guide_failures.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='guide_failures_js_')
    try:
        with t.app.app_context():
            acc = seed.make_account()
            seed.make_channel(acc, name='Test Channel', in_guide=True)
            db.session.commit()
            html = t.client.get('/guide').get_data(as_text=True)
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(html)
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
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
class _Base:
    SCENARIO = ''

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()[cls.SCENARIO]
        if 'error' in cls.obs:
            raise AssertionError(f'{cls.SCENARIO} threw in the page:\n{cls.obs["error"]}')

    def test_the_page_ran_without_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def said(self):
        return [t['message'] for t in self.obs['toasts']]


class GridFailsAtLoadTests(_Base, unittest.TestCase):
    SCENARIO = 'grid_fails_at_load'

    def test_a_first_load_that_fails_says_so(self):
        self.assertEqual(self.obs['first'], 1)
        self.assertIn('could not be loaded', self.said()[0])
        self.assertEqual(self.obs['toasts'][0]['type'], 'error')

    def test_a_server_that_stays_down_is_not_toasted_every_try(self):
        self.assertEqual(self.obs['afterTwoMoreFailures'], 1)


class GridFailsAgainTests(_Base, unittest.TestCase):
    SCENARIO = 'grid_fails_again_after_a_good_load'

    def test_a_good_load_ends_the_run_so_the_next_failure_says_so_again(self):
        self.assertEqual(self.obs['afterGood'], 1)
        self.assertEqual(self.obs['afterNextFailure'], 2)


class GridLoadsTests(_Base, unittest.TestCase):
    SCENARIO = 'grid_loads'

    def test_a_load_that_works_says_nothing(self):
        self.assertEqual(self.obs['toasts'], [])


class LayoutSaveFailsTests(_Base, unittest.TestCase):
    SCENARIO = 'layout_save_fails'

    def test_a_layout_that_does_not_save_says_so_and_why(self):
        self.assertEqual(len(self.obs['toasts']), 1)
        self.assertIn('layout was not saved', self.said()[0])
        self.assertIn('prefs failed', self.said()[0])
        self.assertEqual(self.obs['toasts'][0]['type'], 'error')


class LayoutSavesTests(_Base, unittest.TestCase):
    SCENARIO = 'layout_saves'

    def test_a_layout_that_saves_says_nothing(self):
        self.assertEqual(self.obs['toasts'], [])


class SavedSearchFailsTests(_Base, unittest.TestCase):
    SCENARIO = 'saved_search_fails'

    def test_a_search_that_is_not_saved_and_one_that_is_not_deleted_each_say_so(self):
        said = self.said()
        self.assertEqual(len(said), 2)
        self.assertIn('was not saved', said[0])
        self.assertIn('searches failed', said[0])
        self.assertIn('was not deleted', said[1])


class SavedSearchWorksTests(_Base, unittest.TestCase):
    SCENARIO = 'saved_search_works'

    def test_working_saves_and_deletes_say_nothing_and_run_their_callbacks(self):
        self.assertEqual(self.obs['toasts'], [])
        self.assertEqual(self.obs['saved'], 1)
        self.assertEqual(self.obs['deleted'], 1)


if __name__ == '__main__':
    unittest.main()
