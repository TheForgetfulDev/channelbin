"""Tier 0 - the Tags page's rows, driven in a real DOM.

A tag's row is a band row that opens the tag's dialog (design/standard.md 4.9); its kebab only
opens its menu, and the menu's Edit and Delete tag each open their own dialog (a keyboard
uses that menu: the row holds a real button, so it is not one itself). All of it is click
handling in static/js/tags.js, so the server markup cannot show it.

tests/support/tags_page.mjs runs the shipped util.js, tag-modal.js and tags.js against the page
the Flask app really rendered and reports; every assertion lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_tags_page_js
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
from app import db  # noqa: E402
from app.database import Tag, TagPattern  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'tags_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='tags_page_js_')
    try:
        with t.app.app_context():
            for tag in Tag.query.all():
                db.session.delete(tag)
            tag = Tag(name='live', color='#f85149')
            db.session.add(tag)
            db.session.flush()
            db.session.add(TagPattern(tag_id=tag.id, pattern='LIVE'))
            db.session.commit()
        resp = t.app.test_client().get('/tags')
        if resp.status_code != 200:
            raise AssertionError(f'/tags answered {resp.status_code}')
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(resp.get_data(as_text=True))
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
class TagRowTests(unittest.TestCase):

    def _view(self, name):
        got = _observe()[name]
        self.assertNotIn('error', got, got.get('error'))
        self.assertEqual(got['errors'], [], name)
        return got['dialogs']

    def test_clicking_a_row_opens_that_tags_dialog(self):
        self.assertEqual(self._view('row_click'), ['Edit "live"'])

    def test_the_kebab_opens_no_dialog(self):
        self.assertEqual(self._view('kebab_click'), [])

    def test_the_menus_edit_opens_one_dialog_not_two(self):
        """The click on Edit is inside the row; the row's own handler must not open a
        second dialog on top of the one the menu item opened."""
        self.assertEqual(self._view('menu_edit'), ['Edit "live"'])

    def test_the_menus_delete_opens_the_delete_confirm(self):
        self.assertEqual(self._view('menu_delete'), ['Delete tag'])

    def test_on_a_phone_the_kebab_is_the_bottom_sheet(self):
        got = _observe()['phone_menu']
        self.assertNotIn('error', got, got.get('error'))
        self.assertEqual(got['errors'], [])
        self.assertEqual(got['acts'], ['Edit', 'Delete tag'])
        self.assertEqual(got['dialogs'], ['Edit "live"'])

    def test_add_tag_opens_an_empty_dialog(self):
        self.assertEqual(self._view('add'), ['Add a tag'])


if __name__ == '__main__':
    unittest.main()
