"""The AI MCP page against what mockup 70 approved (dev/changelog/1815) and mockup 100 built it
in tabs: a header with its On chip, banners above four tabs, big numbers, the History as rows on
the shared history-filter chips, the reads table as cards on a phone, the menu entry under Setup,
and the shared helpers in its script.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.mcp_tools import write_tools  # noqa: E402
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

    @staticmethod
    def _page(key, on):
        """The page with a key set (or not) and the switch on (or off)."""
        from app.config import save_config
        t = make_test_app()
        try:
            from app.auth import new_api_key
            with t.app.app_context():
                cfg = {'integrations': {'mcp': {
                    'api_key_hash': new_api_key()[1] if key else '', 'enabled': on}}}
                save_config(cfg)
            return t.app.test_client().get('/ai-mcp').get_data(as_text=True)
        finally:
            t.cleanup()

    def test_the_page_is_four_tabs_under_a_header_and_its_banners(self):
        for needle in ('class="page-head"', '<h1>AI MCP <span class="badge b-sched tip-plain beta-mark"',
                       'data-about-open', 'id="ai-state"', 'notice-banner notice-banner-warn of-banner',
                       'class="tabs" id="ai-tabs"'):
            self.assertIn(needle, self.body)
        self.assertEqual(re.findall(r'data-tab-panel="(\w+)"', self.body),
                         ['connect', 'history', 'reads', 'settings'])
        self.assertEqual(re.findall(r'<button type="button" class="tab[^"]*" data-tab="(\w+)"', self.body),
                         ['connect', 'history', 'reads', 'settings'])
        self.assertLess(self.body.index('id="ai-state"'), self.body.index('id="ai-tabs"'))
        for card in ('id="ai-connect"', 'id="ai-history"', 'id="ai-reads"', 'id="ai-settings"'):
            self.assertIn(card, self.body)
        self.assertNotIn('id="ai-key"', self.body)

    def test_the_on_chip_opens_settings(self):
        """With a key and the switch on, the header's On chip is a link that chooses Settings."""
        on = self._page(key=True, on=True)
        chip = on[on.index('id="ai-chip"'):on.index('</span>', on.index('id="ai-chip"'))]
        self.assertIn('data-tab-go="settings"', chip)
        self.assertIn('>On<', chip)
        off = self._page(key=True, on=False)
        self.assertIn('>Off<', off[off.index('id="ai-chip"'):off.index('id="ai-chip"') + 200])
        self.assertNotIn('data-tab-go', off[off.index('id="ai-chip"'):off.index('id="ai-chip"') + 200])

    def test_an_app_is_a_chip_not_a_nested_tab(self):
        self.assertEqual(len(re.findall(r'class="chip[^"]*" role="tab"[^>]*data-act="app"', self.body)), 6)
        self.assertNotIn('of-tabs', self.body)

    def test_the_big_numbers_lead_the_connect_tab(self):
        stats = self.body[self.body.index('id="ai-stats"'):self.body.index('id="ai-connect"')]
        self.assertEqual(len(re.findall(r'class="mtile', stats)), 3)
        for label in ('Requests, 30 days', 'Refused, 30 days', '>Key<'):
            self.assertIn(label, stats)

    def test_the_key_and_the_switch_are_settings_rows(self):
        settings = self.body[self.body.index('id="ai-settings"'):]
        self.assertEqual(len(re.findall(r'class="frow', settings)), 3 + len(write_tools()))
        self.assertIn('data-act="changes"', settings)
        self.assertIn('data-act="power"', settings)
        self.assertIn('data-act="key-generate"', settings)

    def test_the_history_is_rows_with_the_shared_chips(self):
        t = make_test_app()
        try:
            from app import database as dbm
            from app import mcp_history
            with t.app.app_context():
                mcp_history.record(dbm.MCP_KEY_GENERATED, address='10.0.0.2')
            body = t.app.test_client().get('/ai-mcp?hist=changes').get_data(as_text=True)
        finally:
            t.cleanup()
        self.assertIn('<ul class="act-list">', body)
        self.assertIn('class="act-row" data-kind="', body)
        self.assertIn('data-hist="changes"', body)
        self.assertNotIn('data-tab-panel="history" hidden', body)

    def test_the_reads_and_changes_tables_are_card_lists_on_a_phone(self):
        tables = re.findall(r'<table class="([^"]+)"', self.body)
        self.assertEqual(len(tables), 2)
        for table in tables:
            self.assertIn('pcard', table.split())
        self.assertNotIn('tbl-cards', self.body)
        self.assertIn('<td class="pc-main', self.body)

    def test_the_key_icon_is_in_the_registry(self):
        from app.icons import ICONS
        self.assertEqual(ICONS['key'], 'key-variant')

    def test_a_snippet_is_the_shared_block(self):
        self.assertIn('class="code-snip"', self.body)
        self.assertIn('.code-snip pre', _read('static/css/style.css'))

    def test_the_key_is_generated_never_made(self):
        self.assertNotRegex(self.body + self.js, r'(?i)make a (new )?key|makes a new key')
        self.assertIn('Generate a key', self.body)

    def test_the_script_uses_the_shared_helpers(self):
        for helper in ('initTabs(', 'jsonFetch(', 'confirmModal(', 'copyText(', 'swapFromServer(',
                       'bindHistoryChips(', 'showToast('):
            self.assertIn(helper, self.js)
        self.assertNotRegex(self.js, r'(?<![\w.])confirm\(')

    def test_the_menu_entry_sits_under_setup(self):
        setup = self.body[self.body.index('data-fold="setup"'):self.body.index('data-fold="system"')]
        self.assertIn('href="/ai-mcp"', setup)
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
