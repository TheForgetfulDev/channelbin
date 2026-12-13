"""The theme dialog in a real DOM (static/js/theme.js; design/standard.md 4.28 to 4.30;
dev/changelog/2011).

tests/support/theme_dialog.mjs loads a page the real app rendered, evaluates util.js,
nav-alerts.js and theme.js into it, answers the theme routes with the real server's catalog
and clicks through the dialog. Every assertion lives here. The server's half (the map, the
first paint, the routes) is tests/test_themes.py.

What it cannot cover: jsdom computes no layout and no colors, so how a theme looks, and the
dialog on a phone, are browser work.

  python3 -m unittest tests.test_theme_dialog_js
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

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'theme_dialog.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    try:
        client = t.app.test_client()
        html = client.get('/').get_data(as_text=True)
        cat = client.get('/api/theme').get_json()
    finally:
        t.cleanup()
    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, 'page.html')
        catp = os.path.join(tmp, 'cat.json')
        with open(page, 'w', encoding='utf-8') as fh:
            fh.write(html)
        with open(catp, 'w', encoding='utf-8') as fh:
            json.dump(cat, fh)
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO, page, catp],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
    _RESULT = json.loads(proc.stdout)
    return _RESULT


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class ThemeDialogTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_it_opens_on_the_row_of_three_then_the_rest(self):
        o = self.obs['open']
        self.assertEqual(o['title'], 'Theme')
        self.assertEqual(o['top'], ['system', 'channelbin-dark', 'channelbin-light'])
        self.assertEqual(o['heads'], ['More themes 13', 'Yours 1'])
        self.assertEqual(o['on'], ['system'])
        self.assertEqual(o['systemLayers'], 2, "System's picture is Dark with Light across its corner")
        self.assertEqual(o['systemMeta'], 'As your device is set: dark now')
        self.assertEqual(o['ownRows'], 7)
        self.assertEqual(o['addLine'], "Paste a base16 scheme's YAML to add any theme you want.")
        self.assertEqual(o['startFrom'], 'Start from ChannelBin Dark')

    def test_picking_previews_on_the_page(self):
        p = self.obs['picked']
        self.assertEqual(p['css'], '/*preview nord */')
        self.assertEqual(p['on'], ['nord'])
        self.assertTrue(p['lastCall']['url'].endswith('/api/theme/preview'))

    def test_cancel_puts_the_saved_theme_back_and_saves_nothing(self):
        c = self.obs['cancelled']
        self.assertEqual(c['css'], self.obs['initialCss'])
        self.assertFalse(c['open'])
        self.assertEqual(c['saves'], 0)

    def test_an_accent_previews_and_save_keeps_it(self):
        self.assertEqual(self.obs['accent']['css'], '/*preview dracula #ec4899*/')
        self.assertEqual(self.obs['accent']['swatchOn'], ['#ec4899'])
        s = self.obs['saved']
        self.assertEqual((s['body']['choice']['theme'], s['body']['choice']['accent']), ('dracula', '#ec4899'))
        self.assertEqual(s['css'], '/*saved dracula*/', 'the page takes the CSS the save answered with')
        self.assertFalse(s['open'])
        self.assertIn('Theme saved: Dracula.', s['toast'])

    def test_changing_one_of_your_own_colors_picks_your_own(self):
        self.assertEqual(self.obs['ownInput']['on'], ['own'])
        self.assertTrue(self.obs['ownInput']['sameInput'], 'a picker being dragged is never redrawn away')
        p = self.obs['ownPreview']
        self.assertEqual((p['theme'], p['page']), ('own', '#102030'))
        self.assertEqual(p['css'], '/*preview own */')

    def test_a_pasted_scheme_says_what_is_missing_or_is_added_and_picked(self):
        self.assertEqual(self.obs['addBad'], {'msg': 'That has 1 of the 16 colors. Missing: base01.', 'err': True})
        g = self.obs['addGood']
        self.assertEqual(g['msg'], 'Added Pasted, and picked it.')
        self.assertEqual(g['theme'], 'user-1')
        self.assertEqual([s['id'] for s in g['schemes']], ['user-1'])
        self.assertEqual(self.obs['afterCancel'], '/*saved dracula*/', 'Cancel drops the pasted scheme and its preview')

    def test_theme_in_mores_foot_closes_more_and_opens_the_dialog(self):
        self.assertEqual(self.obs['more'], {'found': True, 'sheetGone': True, 'dialogOpen': True})

    def test_a_save_that_lands_after_the_dialog_closed_still_takes(self):
        """Closing the dialog while its Save is on the way puts the old theme back; the save's
        answer then puts the saved one on the page and says it saved, never that it failed."""
        c = self.obs['closedDuringSave']
        self.assertEqual(c['cssWhileWaiting'], '/*saved dracula*/')
        self.assertEqual(c['css'], '/*saved everforest*/')
        self.assertIn('Theme saved: Everforest.', c['toast'])
        self.assertFalse(c['open'])

    def test_pressing_the_button_twice_opens_one_dialog(self):
        self.assertEqual(self.obs['doubleOpen']['dialogs'], 1)

    def test_at_the_most_schemes_kept_a_paste_is_refused_in_words(self):
        a = self.obs['atMost']
        self.assertEqual(a['msg'], 'You have 2 schemes of your own, the most ChannelBin keeps.')
        self.assertEqual(a['asked'], 0)


if __name__ == '__main__':
    unittest.main()
