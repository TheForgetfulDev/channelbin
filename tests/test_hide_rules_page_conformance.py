"""The Hide channels page against the design that produced it.

The page (dev/changelog/780) was rebuilt from mockup 100 (design/standard.md 4.6, 4.11, 4.12).
The rules table and its filters are drawn client-side by static/js/hide-rules.js from
window.HIDE_RULES_CONFIG, so what this file can check from a server-rendered response is the
shell around it - each a decision a careless edit would quietly undo:

  * The big numbers are `.stat-row`/`.mtile` (style.css), the same component the dashboard
    and the Accounts list use, each with its icon tile - not a page-local lookalike.
  * The numbers are real `Channel.hidden`/`hidden_deferred` aggregates read once per request,
    not client-recomputed - CLAUDE.md's "Measurements: when a stat earns a column" already
    settled that a stat with a column is read from the column, and re-deriving it in JS
    against a client-side rules snapshot would be a second, driftable copy of the same sum.
  * `window.HIDE_RULES_CONFIG` carries the rules/accounts/target-label data hide-rules.js
    needs to render without a second request - a rule saved a moment ago must show up in
    that blob on the very next load, not just in a follow-up fetch.
  * The rules are one plain table in one band-list card, and the page carries none of the
    old page's pieces: the Account pills row, a hand-built sortable table, "Rules active".
  * The page is reached from the sidebar's Setup section - in BOTH nav shells - and is not
    one of the Channels hub's tabs, which are on their way out (dev/changelog/782).

The account-filter/sort/modal behavior itself is covered by tests/test_hide_rules_page_js.py
and tests/test_hide_rules_picker_js.py, which drive hide-rules.js in jsdom.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_hide_rules_page_conformance
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.database import ChannelHideRule, HIDE_TARGET_NAME_GLOB  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as fh:
        return fh.read()


class HideRulesPageTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # One app and one render for the whole class: every case reads the markup and
        # none rewrites the state it was rendered from (dev/changelog/979).
        cls.t = make_test_app()
        cls.app = cls.t.app
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            # The divider-row defaults every install starts with (dev/changelog/1276) would
            # change the rule tiles' counts; this page's tiles are tested over one known rule.
            ChannelHideRule.query.delete()
            acct = seed.make_account(name='Test Provider')
            cls.acct_id = acct.id
            # One channel offered, one hidden by hand, one hidden-but-deferred (in the
            # guide) - real Channel.hidden/hidden_deferred values, exactly what
            # app/channel_hiding.py::recompute() would have written.
            seed.make_channel(acct, name='Offered Channel')
            seed.make_channel(acct, name='Hidden Channel', hidden=True,
                              hidden_reason='manual')
            seed.make_channel(acct, name='Deferred Channel', hidden_deferred=True,
                              in_guide=True)
            db.session.add(ChannelHideRule(target=HIDE_TARGET_NAME_GLOB, pattern='TEST*',
                                           account_id=None, enabled=True, match_count=1,
                                           deferred_count=0))
            db.session.commit()
        cls.resp = cls.client.get('/channels/hide-rules')
        cls.html = cls.resp.get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def _config(self):
        m = re.search(r'window\.HIDE_RULES_CONFIG = (\{.*?\});', self.html, re.S)
        self.assertIsNotNone(m, 'HIDE_RULES_CONFIG blob not found in the page')
        # A JS object literal (bare keys, trailing comma before `}`), not strict JSON - quote
        # the five known keys and drop the trailing comma so json.loads can parse it. Each
        # VALUE is still real `| tojson` output, so this only reshapes the wrapper.
        raw = re.sub(r'(rules|accounts|targetLabels|totals|prefill):', r'"\1":', m.group(1))
        raw = re.sub(r',(\s*\})', r'\1', raw)
        return json.loads(raw)

    def test_page_loads(self):
        self.assertEqual(self.resp.status_code, 200)

    def test_big_numbers_are_the_shared_stat_row_with_icon_tiles(self):
        self.assertIn('stat-row row-4', self.html)
        self.assertIn('class="mtile"', self.html)
        row = re.search(r'<div class="stat-row row-4" id="hr-tiles">(.*?)\n</div>', self.html, re.S).group(1)
        self.assertEqual(row.count('class="icon-tile'), 4)
        # Not a page-local lookalike class.
        self.assertNotIn('hr-summary-tile', self.html)

    def _tile_value(self, label):
        m = re.search(re.escape(label) + r'</div><div class="m-v"[^>]*>([^<]*)</div>', self.html)
        self.assertIsNotNone(m, f'{label!r} tile not found in rendered page')
        return m.group(1).strip()

    def test_summary_tiles_carry_real_aggregates(self):
        # Seed: 3 channels total, 1 hand-hidden, 1 deferred (matched but kept visible by the
        # guide), 1 rule (enabled). These are Channel.hidden/hidden_deferred read straight
        # off the row - not a display-cache or client-side recomputation.
        self.assertEqual(self._tile_value('Hidden now'), '1')
        self.assertEqual(self._tile_value('Kept visible'), '1')
        self.assertEqual(self._tile_value('Still offered'), '2')
        rules_enabled = re.sub(r'<[^>]+>', '', self._tile_value_raw('Rules enabled'))
        self.assertEqual(' '.join(rules_enabled.split()), '1 of 1')     # enabled of total

    def _tile_value_raw(self, label):
        m = re.search(re.escape(label) + r'</div><div class="m-v"[^>]*>(.*?)</div><div class="m-s"', self.html)
        self.assertIsNotNone(m, f'{label!r} tile not found in rendered page')
        return m.group(1)

    def test_reached_from_the_sidebar_not_a_channels_tab(self):
        # base.html renders nav_sections() twice (desktop sidebar + mobile drawer), and
        # BOTH copies must carry the active state - a glyph or state that differed between
        # the two shells is a defect (DESIGN.md 2 / 9.7).
        links = re.findall(r'<a class="nav-link([^"]*)" href="/channels/hide-rules"', self.html)
        self.assertEqual(len(links), 2, f'expected both nav shells to link Hide Channels, got {links}')
        for cls in links:
            self.assertIn('active', cls)
        # Named for what it does, in the menu and on the page (dev/changelog/1363).
        self.assertIn('<title>Hide channels - ChannelBin</title>', self.html)
        self.assertRegex(self.html, r'<h1>Hide channels</h1>')
        self.assertNotIn('>Hide Rules<', self.html)
        # Setup, not Channels, and never a hub tab: a tab would be a destination with no
        # menu entry (dev/changelog/782). The Channels tab strip itself is gone
        # (dev/changelog/1277), so no page may include it again.
        self.assertFalse(os.path.exists(os.path.join(REPO, 'templates/channels/_tabs.html')))
        self.assertNotIn('channels/_tabs.html', _read('templates/channels/hide_rules.html'))

    def test_config_blob_carries_the_seeded_rule(self):
        cfg = self._config()
        patterns = [r['pattern'] for r in cfg['rules']]
        self.assertIn('TEST*', patterns)
        names = [a['name'] for a in cfg['accounts']]
        self.assertIn('Test Provider', names)
        self.assertIn('targetLabels', cfg)
        self.assertEqual(cfg['totals'], {'channels': 3, 'hidden': 1, 'deferred': 1})

    def test_config_blob_splits_the_tiles_by_account(self):
        """The Account pills rescope the tiles from these, so they have to be the same
        Channel.hidden / hidden_deferred reads the tiles total (dev/changelog/1678)."""
        acct = next(a for a in self._config()['accounts'] if a['id'] == self.acct_id)
        self.assertEqual((acct['channels'], acct['hidden'], acct['deferred']), (3, 1, 1))

    def test_tiles_carry_the_ids_the_account_filter_rewrites(self):
        for tile_id in ('hr-t-hidden', 'hr-t-hidden-s', 'hr-t-rules-on', 'hr-t-rules',
                        'hr-t-rules-s', 'hr-t-deferred', 'hr-t-deferred-tile', 'hr-t-offered',
                        'hr-t-offered-s'):
            self.assertIn(f'id="{tile_id}"', self.html)

    def test_no_superseded_ui_classes(self):
        # DESIGN.md 3.4: .table is retired and .qbadge is the TV Guide's own compact badge,
        # so neither belongs on this page.
        tpl = _read('templates/channels/hide_rules.html')
        self.assertNotRegex(tpl, r'class="[^"]*\btable\b[^"]*"')
        self.assertNotIn('qbadge-', tpl)

    def test_page_scaffold_has_js_mount_points(self):
        # The rules table is rendered entirely by hide-rules.js on plain-table.js - the
        # server ships the mount point inside one band-list card, not a pre-filled "nothing
        # active" table that JS would have to reconcile against.
        self.assertRegex(self.html, r'(?s)<section class="card band-list" id="hr-rules">.*?id="rules-section"')
        self.assertIn('id="hr-add-btn"', self.html)
        for src in ('plain-table.js', 'filter-bar.js', 'sort-menu.js', 'hide-rules.js'):
            self.assertIn(f"js/{src}", self.html)

    def test_the_old_pages_pieces_are_gone(self):
        """The Account pills row and its mount, the hand-built rules table's classes and the
        old tile label went with the rebuild (mockup 100, dev/changelog/2123)."""
        self.assertNotIn('id="scope-pills"', self.html)
        self.assertNotIn('Rules active', self.html)
        tpl = _read('templates/channels/hide_rules.html')
        for gone in ('rule-target-badge', 'rule-scope-badge', 'rule-match-n', 'rule-deferred-note',
                     'rule-disabled-row', 'rules-empty'):
            self.assertNotIn(gone, tpl)
            self.assertNotIn(gone, _read('static/js/hide-rules.js'))

    def test_a_rule_the_list_shows_is_a_plain_table_not_a_hand_built_one(self):
        js = _read('static/js/hide-rules.js')
        self.assertIn('createPlainTable(', js)
        self.assertNotIn('tbl-cards', js)
        self.assertNotIn("wireSortHeaders(el, ruleSort", js)


if __name__ == '__main__':
    unittest.main()
