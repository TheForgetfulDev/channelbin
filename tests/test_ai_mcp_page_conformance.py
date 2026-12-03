"""The AI MCP page against what mockup 70 approved (dev/changelog/1815): the IPTV Output page's
shell, the History on the shared history-filter chips, tables that turn into cards on a phone,
the menu entry under Setup, and the shared helpers in its script.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


class AiMcpPageConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t = make_test_app()
        try:
            cls.body = t.app.test_client().get('/ai-mcp').get_data(as_text=True)
        finally:
            t.cleanup()
        cls.js = _read('static/js/ai-mcp.js')

    def test_the_shell_is_the_iptv_output_pages(self):
        for needle in ('class="page-head"', '<h1>AI MCP <span class="badge b-sched tip-plain beta-mark"',
                       'class="page-about"', 'class="gd-statezone" id="ai-state"',
                       'class="gd-sections" id="ai-sections"', 'notice-banner notice-banner-warn of-banner',
                       'class="tabs of-tabs"', 'id="ai-key"', 'id="ai-connect"', 'id="ai-history"',
                       'id="ai-reads"'):
            self.assertIn(needle, self.body)

    def test_every_table_is_a_card_list_on_a_phone(self):
        tables = re.findall(r'<table class="([^"]+)"', self.body)
        self.assertTrue(tables)
        for cls in tables:
            self.assertIn('tbl-cards', cls)
        for td in re.findall(r'<td[^>]*>', self.body):
            self.assertIn('data-label=', td)

    def test_a_snippet_is_the_shared_block(self):
        self.assertIn('class="code-snip"', self.body)
        self.assertIn('.code-snip pre', _read('static/css/style.css'))

    def test_the_key_is_generated_never_made(self):
        self.assertNotRegex(self.body + self.js, r'(?i)make a (new )?key|makes a new key')
        self.assertIn('Generate a key', self.body)

    def test_the_script_uses_the_shared_helpers(self):
        for helper in ('jsonFetch(', 'confirmModal(', 'copyText(', 'swapFromServer(',
                       'bindHistoryChips(', 'showToast('):
            self.assertIn(helper, self.js)
        self.assertNotRegex(self.js, r'(?<![\w.])confirm\(')

    def test_the_menu_entry_sits_under_setup(self):
        setup = self.body[self.body.index('data-fold="setup"'):self.body.index('data-fold="system"')]
        self.assertIn('href="/ai-mcp"', setup)
        self.assertIn('<span class="nav-hn">AI MCP</span>', setup)
        self.assertRegex(setup, r'nav-link active" href="/ai-mcp"')


class NoticeActWrapsTests(unittest.TestCase):
    def test_a_notice_button_wraps_under_its_text_before_the_text_gets_narrow(self):
        """dev/docs/BUGS.md 2026-11-29 @ 05:14:26 PM: on a 375px phone `.notice-act` squeezed
        its sentence to a 71px column beside a long button, on every page that uses it."""
        css = _read('static/css/style.css')
        rule = re.search(r'^\.notice-act \{([^}]*)\}', css, re.M)
        self.assertIsNotNone(rule)
        self.assertIn('flex-wrap: wrap', rule.group(1))
        child = re.search(r'^\.notice-act > :first-child \{([^}]*)\}', css, re.M)
        self.assertRegex(child.group(1), r'flex:\s*1 1 [1-9][\d.]*rem')

    def test_no_notice_is_turned_into_a_column(self):
        """dev/docs/BUGS.md 2026-12-03 @ 08:53:37 AM: in a column a flex-basis is a height, so a
        `.notice-act` turned into a column held its sentence in a 14rem-tall box, about half
        a phone screen of blank space. The wrap above already puts the buttons under it."""
        for path in [os.path.join('static', 'css', f) for f in os.listdir(os.path.join(ROOT, 'static', 'css'))
                     if f.endswith('.css')]:
            for sel, body in re.findall(r'([^{}]*\.notice-act[^{}]*)\{([^}]*)\}', _read(path)):
                self.assertNotRegex(body, r'flex-direction:\s*column', f'{path}: {sel.strip()}')


if __name__ == '__main__':
    unittest.main()
