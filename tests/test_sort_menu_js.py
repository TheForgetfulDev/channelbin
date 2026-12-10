"""Tier 0 - two shared parts the Recordings list built first (dev/changelog/1966), driven in
a real DOM: static/js/sort-menu.js::createSortMenu() (design/standard.md 4.15) and
util.js::logoTile() (4.22).

Sort: the button names the order in use in words, the menu marks the key in use and its way,
picking the key in use again reverses it, and picking another starts it its own way round.
Every sort reverses (dev/changelog/1955). The logo tile shows a logo on a
light tile, or the initials when there is none or it fails to load, never a broken image.

  python3 -m unittest tests.test_sort_menu_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'sort_menu.mjs')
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
class SortMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_button_names_the_order_in_use(self):
        start = self.obs['atStart']
        self.assertEqual(start['btn'], 'Date, newest first')
        self.assertEqual(start['icon'], 'sort-desc')
        self.assertEqual(start['note'], 'Pick the one in use again to reverse it.')

    def test_the_menu_marks_the_key_in_use_and_its_way(self):
        menu = self.obs['atStart']['menu']
        self.assertEqual([(m['k'], m['on'], m['checked'], m['dir']) for m in menu],
                         [('date', True, 'true', 'newest first'), ('name', False, 'false', '')])

    def test_another_key_starts_its_own_way_round(self):
        after = self.obs['afterName']
        self.assertEqual(after['state'], {'k': 'name', 'dir': 1})
        self.assertEqual(after['btn'], 'Name, A to Z')
        self.assertEqual(after['icon'], 'sort-asc')
        self.assertEqual([m['k'] for m in after['menu'] if m['on']], ['name'])

    def test_the_key_in_use_again_reverses_it(self):
        again = self.obs['afterNameAgain']
        self.assertEqual(again['state'], {'k': 'name', 'dir': -1})
        self.assertEqual(again['btn'], 'Name, Z to A')
        self.assertEqual(again['icon'], 'sort-desc')

    def test_set_is_the_same_choice_a_table_heading_makes(self):
        self.assertEqual(self.obs['afterSetDate']['btn'], 'Date, newest first')
        self.assertEqual(self.obs['changes'], [{'k': 'name', 'dir': 1}, {'k': 'name', 'dir': -1},
                                               {'k': 'date', 'dir': -1}])

    def test_manual_has_no_direction_and_is_left_only_when_the_list_agrees(self):
        """A `fixed` key (Manual, design/standard.md 4.15, dev/changelog/1980) is named alone,
        picking it again does nothing, and beforeChange can keep the order."""
        self.assertEqual(self.obs['manual'], {'btn': 'Manual', 'icon': 'drag', 'dirs': ['', ''], 'note': True})
        self.assertEqual(self.obs['manualAgain'], {'asked': 0, 'changes': 0})
        refused = self.obs['refused']
        self.assertEqual((refused['state'], refused['btn']), ({'k': 'manual', 'dir': 1}, 'Manual'))
        self.assertEqual(refused['asked'], [[{'k': 'name', 'dir': 1}, {'k': 'manual', 'dir': 1}]])
        self.assertEqual(self.obs['agreed'], {'state': {'k': 'name', 'dir': 1}, 'btn': 'Name, A to Z',
                                              'changes': [{'k': 'name', 'dir': 1}]})


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class LogoTileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_a_logo_sits_on_the_light_tile(self):
        self.assertEqual(self.obs['tiles'][0], {'cls': 'logo-tile', 'text': '', 'img': True,
                                                'ini': 'FOX'})

    def test_no_logo_is_the_initials_and_the_size_class(self):
        self.assertEqual(self.obs['tiles'][1], {'cls': 'logo-tile xs none', 'text': 'NBC',
                                                'img': False, 'ini': None})

    def test_initials_are_text_never_markup(self):
        self.assertEqual(self.obs['tiles'][2]['text'], '<b>')

    def test_a_logo_that_fails_to_load_falls_back_to_the_initials(self):
        self.assertEqual(self.obs['afterError'], {'cls': 'logo-tile none', 'text': 'FOX',
                                                  'img': False})


if __name__ == '__main__':
    unittest.main()
