"""Tier 0 - the bottom edge of a phone screen, in util.js and style.css.

On a phone the tab bar covers the bottom of the window, so the usable screen ends at its top
edge, not at `window.innerHeight`. Guards dev/docs/BUGS.md 2026-12-23 "A + Filter popover
opened low on a phone ran behind the tab bar" (`positionMenu()` flipped a menu up only at the
window's edge) and the shared Back to the top button (design/standard.md 5.3,
dev/changelog/2251): one button, made and started by util.js on every page, shown on a
phone after about a screen of scrolling and never on a desktop.

jsdom computes no layout, so the harness stubs every rect; where the button and a sheet sit
on a real phone is browser work (dev/sim/ui.py).

  python3 -m unittest tests.test_phone_bottom_edge_js
"""
import json
import os
import re
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'phone_bottom_edge.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULTS = {}


def _observe(phone):
    if phone not in _RESULTS:
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO, '1' if phone else '0'],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
        _RESULTS[phone] = json.loads(proc.stdout)
    return _RESULTS[phone]


def _read(*parts):
    with open(os.path.join(REPO, *parts), encoding='utf-8') as fh:
        return fh.read()


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class PhoneTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe(True)

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_bottom_edge_is_the_tab_bars_top(self):
        self.assertEqual(self.obs['edge'], 812 - 64)

    def test_a_menu_that_would_end_under_the_tab_bar_flips_up(self):
        """BUGS.md 2026-12-23: it fit above the window's bottom, so it opened down and its
        foot sat behind the tab bar."""
        self.assertLessEqual(self.obs['menuBottom'], 812 - 64 - 8)
        self.assertLess(self.obs['menuTop'], 510)

    def test_one_button_however_often_it_is_asked_for(self):
        self.assertEqual(self.obs['buttons'], 1)
        self.assertEqual(self.obs['label'], 'Back to the top')
        self.assertTrue(self.obs['hasIcon'])

    def test_it_shows_only_after_about_a_screen(self):
        self.assertTrue(self.obs['hiddenAtTop'])
        self.assertTrue(self.obs['hiddenAtHalf'])
        self.assertFalse(self.obs['hiddenAfterAScreen'])

    def test_it_takes_the_page_to_the_top(self):
        self.assertEqual(self.obs['scrolledTo'], {'top': 0, 'behavior': 'smooth'})

    def test_a_scroll_lock_does_not_read_as_the_top(self):
        """A lock pins the body and scrollY reads 0; the CSS hides the button under it, and
        the script leaves its state for when the dialog closes."""
        self.assertFalse(self.obs['hiddenUnderLock'])


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class DesktopTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe(False)

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_with_no_tab_bar_the_edge_is_the_window(self):
        self.assertEqual(self.obs['edge'], 812)

    def test_a_menu_that_fits_the_window_opens_down(self):
        self.assertEqual(self.obs['menuTop'], 545)

    def test_a_desktop_never_shows_the_button(self):
        self.assertTrue(self.obs['hiddenAfterAScreen'])


class WiringTests(unittest.TestCase):

    def test_util_js_starts_it_once_on_every_page(self):
        """util.js is loaded in base.html's <head> on every page, and starts it itself, so no
        page calls it (an inline call in base.html ran before util.js in the jsdom rigs)."""
        util = _read('static', 'js', 'util.js')
        self.assertEqual(len(re.findall(r'initBackToTop\(\);', util)), 1)
        self.assertIn("addEventListener('DOMContentLoaded', () => { initSecretReveal(); initLocalReveal(); initBackToTop(); })", util)
        self.assertNotIn('initBackToTop', _read('templates', 'base.html'))

    def test_the_icon_is_a_registry_meaning(self):
        self.assertIn("'to-top': 'arrow-collapse-up'", _read('app', 'icons.py'))

    def test_the_rule_sits_on_the_tab_bar_and_hides_under_a_dialog_and_a_toast(self):
        css = _read('static', 'css', 'style.css')
        self.assertRegex(css, r'\.to-top:not\(\[hidden\]\) \{[^}]*bottom: calc\(16px \+ var\(--shell-bottom\)\)')
        self.assertIn('body.scroll-locked .to-top', css)
        self.assertIn('body:has(.toast.toast-show) .to-top', css)
        self.assertIn('body:has(.page-actbar) .to-top', css)

    def test_no_page_draws_a_button_of_its_own(self):
        for root in ('templates', os.path.join('static', 'js')):
            for dirpath, _, files in os.walk(os.path.join(REPO, root)):
                for name in files:
                    path = os.path.join(dirpath, name)
                    if path.endswith(os.path.join('static', 'js', 'util.js')):
                        continue
                    with open(path, encoding='utf-8', errors='replace') as fh:
                        text = fh.read()
                    self.assertIsNone(re.search(r"className = 'to-top'|class=\"to-top\"", text), path)


if __name__ == '__main__':
    unittest.main()
