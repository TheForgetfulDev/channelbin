"""The Settings tab's table of PPV, event and team categories (static/js/sports.js), driven in jsdom
over the Sports page as the app rendered it (tests/support/sports_event_cats.mjs, dev/changelog/2449).
Throwaway temp SQLite DB - never the live dvr.db."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from tests.support.app import make_test_app

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'sports_event_cats.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class EventCategoriesScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t = make_test_app(csrf=False)
        try:
            html = t.client.get('/sports').get_data(as_text=True)
        finally:
            t.cleanup()
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'list.html'), 'w', encoding='utf-8') as fh:
                fh.write(html)
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True, text=True,
                                  cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        cls.obs = json.loads(proc.stdout)

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_list_is_read_once_and_only_when_the_tab_is_shown(self):
        self.assertEqual((self.obs['asked_on_events'], self.obs['asked_on_settings'], self.obs['asked_again']), (0, 1, 1))

    def test_it_lists_what_counts_by_name_25_at_a_time(self):
        self.assertEqual(self.obs['first'][:4], ['Harbor PPV', 'Mine', 'Quay Hub', 'Zone 00 PPV'])
        self.assertEqual(len(self.obs['first']), 25)
        self.assertIn('categories', self.obs['foot'])
        self.assertEqual(self.obs['why'], ['By its name', 'You added it', 'Found by its guide'])

    def test_remove_and_put_back(self):
        self.assertEqual(self.obs['remove_body'], {'method': 'PUT', 'body': {'names': ['Harbor PPV'], 'counts': False}})
        self.assertFalse(self.obs['after_remove'])
        self.assertEqual(self.obs['removed_view'], ['Gone Teams', 'Harbor PPV'])
        self.assertEqual(self.obs['back_body'], {'method': 'PUT', 'body': {'names': ['Gone Teams'], 'counts': None}})
        self.assertEqual(self.obs['removed_after_back'], ['Harbor PPV'])

    def test_add_searches_every_category_and_says_which_already_count(self):
        self.assertTrue(self.obs['hit_html'], 'a category name is escaped')
        self.assertTrue(self.obs['counted_hit']['disabled'])
        self.assertIn('Already counts.', self.obs['counted_hit']['text'])
        self.assertEqual(self.obs['add_body'], {'method': 'PUT', 'body': {'names': ['News <b>'], 'counts': True}})
        self.assertEqual(self.obs['added_why'], 'You added it')


if __name__ == '__main__':
    unittest.main()
