"""Customize this page with a main and a side column (util.js::initSectionLayout,
design/standard.md 4.4, dev/changelog/1971): a desktop keeps the column each card sits in, a card
moves across by its node moving into the other column, a stored column it cannot have is dropped,
and Reset to default puts every card back. Driven in jsdom by tests/support/section_layout_cols.mjs.

  python3 -m unittest tests.test_section_layout_cols_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'section_layout_cols.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
HOME = {'stats': 'layout', 'games': 'main', 'notes': 'main', 'setsum': 'side', 'about': 'side'}


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class SectionLayoutColumnsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO], capture_output=True, text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
        cls.obs = json.loads(proc.stdout)

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_stored_layout_puts_a_moved_card_in_its_column_and_drops_what_it_cannot_be(self):
        self.assertEqual(self.obs['start'], {**HOME, 'about': 'main'})

    def test_a_main_or_side_card_can_move_across_and_a_top_card_cannot(self):
        acts = {k: [t['act'] for t in v] for k, v in self.obs['tools'].items()}
        self.assertIn('secacross', acts['games'])
        self.assertIn('secacross', acts['about'])
        self.assertNotIn('secacross', acts['stats'])
        self.assertTrue(all(t['disabled'] for t in self.obs['tools']['stats'] if t['act'] == 'secmove'),
                        'a card across the top has nothing to move past')
        self.assertIn('to the other column', self.obs['bar_words'])

    def test_up_and_down_move_among_the_cards_of_the_same_column(self):
        setsum = {t['act']: t['disabled'] for t in self.obs['tools']['setsum'] if t['act'] == 'secmove'}
        self.assertTrue(setsum, self.obs['tools']['setsum'])
        self.assertTrue(all(t['disabled'] for t in self.obs['tools']['setsum'] if t['act'] == 'secmove'),
                        'the side column holds setsum alone once about moved to main')

    def test_moving_across_moves_the_node_and_saves_its_column(self):
        self.assertTrue(self.obs['moved'])
        self.assertEqual(self.obs['after_move'], {**HOME, 'about': 'main', 'games': 'side'})
        save = self.obs['saved_after_move']
        self.assertEqual(save['url'], '/api/user-prefs/sports_league_layout')
        self.assertEqual(save['body']['value']['cols'], {'about': 'main', 'games': 'side'})

    def test_moving_back_home_stores_nothing_for_it(self):
        self.assertEqual(self.obs['after_back'], {**HOME, 'about': 'main'})
        self.assertEqual(self.obs['saved_after_back']['body']['value']['cols'], {'about': 'main'})

    def test_reset_puts_every_card_home(self):
        self.assertEqual(self.obs['after_reset'], HOME)
        self.assertEqual(self.obs['saved_after_reset']['body']['value']['cols'], {})


if __name__ == '__main__':
    unittest.main()
