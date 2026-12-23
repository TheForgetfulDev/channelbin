"""The page header and its About dialog (design/standard.md 4.1 and 4.2, dev/changelog/1963).

What a page is for used to sit open under its header on every visit, then in a closed <details>
panel under it (dev/changelog/1377). It is now an About button among the header's actions,
opening a dialog that stays until the person closes it, and every page's header is the one
`page_head()` macro. Things a careless edit would undo:

  * a page writing its own `.page-head` markup again, so headers drift apart;
  * a new page putting its intro straight under the header as a bare paragraph;
  * the About text leaving its button, or the button stopping working once a page swaps its
    header for a fresh render.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_page_about
"""
import json
import os
import re
import shutil
import subprocess
import unittest

from tests.support.app import make_test_app

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL_DIR = os.path.join(REPO, 'templates')
HARNESS = os.path.join(REPO, 'tests', 'support', 'page_about.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_COMMENT_RE = re.compile(r'\A\s*\{#.*?#\}', re.S)
_BARE_INTRO_RE = re.compile(r'\A\s*<(p|div)\b[^>]*class="[^"]*\bpage-(intro|sub)\b')
_HEAD_CALL_RE = re.compile(r'\{%\s*call\s+(?:m\.)?page_head\(.*?%\}.*?\{%\s*endcall\s*%\}\s*'
                           r'|\{\{\s*(?:m\.)?page_head\(.*?\)\s*\}\}\s*', re.S)


def _templates():
    for root, _dirs, files in os.walk(TPL_DIR):
        for name in files:
            if name.endswith('.html'):
                path = os.path.join(root, name)
                with open(path, encoding='utf-8') as fh:
                    yield os.path.relpath(path, REPO), fh.read()


def _after_page_head(text):
    """The markup that follows a page_head() call, Jinja comments stripped, or None.

    A nested `{% call page_about() %}` inside the head's block ends with its own endcall, so
    the outer endcall is found by counting calls, not by the first endcall."""
    m = re.search(r'\{\{\s*(?:m\.)?page_head\(.*?\)\s*\}\}', text, re.S)
    if m:
        rest = text[m.end():]
    else:
        start = re.search(r'\{%\s*call\s+(?:m\.)?page_head\(', text)
        if not start:
            return None
        depth = 0
        for t in re.finditer(r'\{%\s*(call|endcall)\b', text[start.start():]):
            depth += 1 if t.group(1) == 'call' else -1
            if depth == 0:
                rest = text[start.start() + t.end():]
                rest = rest[rest.index('%}') + 2:]
                break
        else:
            return None
    while _COMMENT_RE.match(rest):
        rest = rest[_COMMENT_RE.match(rest).end():]
    return rest


class PageHeadIsTheMacroTests(unittest.TestCase):
    def test_no_template_writes_its_own_page_head(self):
        """Every page header is `page_head()`, so they are one markup (design/standard.md
        4.1). 36 pages wrote their own before dev/changelog/1963, each a little different."""
        offenders = [path for path, text in _templates()
                     if not path.endswith('_macros.html') and 'class="page-head' in text]
        self.assertEqual(offenders, [],
                         'Use page_head() from _macros.html for the page header:\n  '
                         + '\n  '.join(sorted(offenders)))

    def test_about_is_called_inside_a_page_head(self):
        """About is a button among the header's actions, so its call sits in page_head()'s
        block. A call outside it would draw the button loose on the page."""
        offenders = []
        for path, text in _templates():
            if path.endswith('_macros.html') or 'page_about(' not in text:
                continue
            outside = _HEAD_CALL_RE.sub('', text)
            if re.search(r'\{%\s*call\s+(?:m\.)?page_about\(', outside):
                offenders.append(path)
        self.assertEqual(offenders, [])


class NoBareIntroUnderAPageHeadTests(unittest.TestCase):
    def test_no_page_opens_with_a_bare_intro_paragraph(self):
        """What a page is for goes in `{% call page_about() %}`, never a paragraph left open
        under the header (design/standard.md 4.2)."""
        offenders = [path for path, text in _templates()
                     if (rest := _after_page_head(text)) is not None and _BARE_INTRO_RE.match(rest)]
        self.assertEqual(offenders, [],
                         'Put the page intro in {% call page_about() %} (_macros.html):\n  '
                         + '\n  '.join(sorted(offenders)))

    def test_the_check_sees_the_old_shape(self):
        old = ("{% call page_head('Tags') %}{% call page_about('Tags') %}x{% endcall %}{% endcall %}\n"
               '{# why #}\n<p class="page-intro">Tags find...</p>')
        self.assertRegex(_after_page_head(old), _BARE_INTRO_RE)
        new = ("{{ page_head('Tags') }}\n<div class=\"card\"></div>")
        self.assertNotRegex(_after_page_head(new), _BARE_INTRO_RE)


class RenderedAboutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        cls.client = cls.t.app.test_client()
        cls.pages = {url: cls.client.get(url).get_data(as_text=True)
                     for url in ('/channel-groups', '/tags')}

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def _head(self, url):
        html = self.pages[url]
        start = html.index('<div class="page-head">')
        return html[start:html.index('<template', start)
                    + len(html[html.index('<template', start):].split('</template>')[0])]

    def test_the_button_is_in_the_header_actions(self):
        for url in self.pages:
            with self.subTest(url=url):
                head = self._head(url)
                acts = head[head.index('<div class="ph-acts">'):]
                self.assertRegex(acts, r'<button type="button" class="btn" data-about-open '
                                       r'aria-label="About [^"]+">.*data-icon="about".*About</span></button>')

    def test_the_text_waits_in_a_template_named_for_the_page(self):
        head = self._head('/channel-groups')
        self.assertIn('<template data-about-text data-title="About Merged channels">', head)
        self.assertIn('A merged channel holds copies of the same channel', head)
        self.assertIn('Tags can be used to match items', self._head('/tags'))

    def test_one_about_per_page_and_no_old_panel(self):
        for url, html in self.pages.items():
            with self.subTest(url=url):
                self.assertEqual(html.count('data-about-open'), 1)
                self.assertNotIn('class="page-about"', html)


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
class AboutDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_button_opens_the_text_in_a_dialog(self):
        first = self.obs['first']
        self.assertIsNotNone(first)
        self.assertEqual(self.obs['openAfterOpen'], 1)
        self.assertEqual(first['title'], 'About Tags')
        self.assertEqual(first['paras'], ['Tags can be used to match items.', 'Second paragraph.'])
        self.assertIn('modal-about', first['panelClass'])
        self.assertIn('it-violet', first['tile'])
        self.assertTrue(first['hasClose'])
        self.assertEqual(first['buttons'], [['Close', 'btn btn-primary']])

    def test_it_closes_and_the_text_stays_for_the_next_time(self):
        self.assertEqual(self.obs['afterEscape'], 0)
        self.assertTrue(self.obs['templateKept'])
        self.assertEqual(self.obs['afterClose'], 0)

    def test_a_swapped_header_still_opens(self):
        """rules.js and sports.js swap `.page-head` for a fresh render; the handler is
        delegated, so the new button works."""
        self.assertIsNotNone(self.obs['second'])
        self.assertEqual(self.obs['second']['title'], 'About Tags')

    def test_another_button_opens_nothing(self):
        self.assertEqual(self.obs['afterOtherClick'], 0)


if __name__ == '__main__':
    unittest.main()
