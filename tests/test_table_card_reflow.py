"""The `.tbl-cards` phone reflow, across every table that opts into it.

A `.tbl` opting into `.tbl-cards` loses its `<thead>` below 960px and draws each row as a
card of key/value lines, where the key is the cell's own `data-label` (DESIGN.md 3.2,
dev/changelog/1017). So a cell without one renders a bare value with nothing saying what it
measures - invisible to every other test in the suite, because jsdom computes no layout and
the markup is perfectly valid either way.

One module rather than a case in each page's `tests/test_<page>_page_conformance.py`: the
claim is the same sentence on every page, and REFLOWING below is the registry of who makes
it. A page added to that registry is checked for free; a page that opts in without joining
it is caught by test_every_opting_in_table_is_registered, which is the half that actually
stops this going stale.

The registry deliberately names the modal tables that must NOT opt in. A table inside a
sheet is already constrained by it, and reflowing one there was the specific thing 3.2's
opt-in shape was chosen to avoid.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_table_card_reflow
"""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test,  # noqa: E402
                                make_epg_source)
from tests.support import guide, seed  # noqa: E402
from app import db  # noqa: E402
from app.database import (AutoRule, EPGEntry, EpgAlternateEntry, EpgSourceChannel,  # noqa: E402
                          RULE_MATCH_SKIPPED_CAP, RULE_MATCH_SKIPPED_REPEAT, RuleMatch, Tag,
                          TagPattern, TEST_STATUS_COMPLETED)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Server-rendered pages: endpoint -> how many .tbl-cards tables it must draw.
REFLOWING_PAGES = {
    # /tags left in dev/changelog/2124: its rows are band rows (design/standard.md 4.9).
    # /accounts left in dev/changelog/2073: its comparison table is a phone card
    # (design/standard.md 4.10, `.pcard`), held by test_accounts_stats_conformance.
}

# Tables built in JavaScript, so no server render contains them. The source file is what
# gets read instead: (path, the function that builds the <tr>, how many tables opt in).
# Hide channels left it in dev/changelog/2123: its rules are a plain table that is a phone
# card (design/standard.md 4.10, `.pcard`), held by test_hide_rules_page_js.
REFLOWING_JS = []

JOBS = [
    {'id': 'sync_1', 'display_name': 'Account sync: provider-one', 'type': 'recurring',
     'next_run_et': 'Sep 04, 2026 03:00 AM', 'next_run_relative': 'in 8 hours',
     'stop_run_et': None, 'schedule_description': 'every 12 hours',
     'edit_url': '/settings?q=sync', 'run_url': '/api/accounts/1/sync',
     'skip_url': '/api/jobs/skip/sync_1', 'overlap': 'yellow'},
    {'id': 'active_9', 'display_name': 'Health check: Sports HD', 'type': 'active',
     'next_run_et': 'running', 'next_run_relative': 'now', 'stop_run_et': None,
     'schedule_description': 'running now', 'edit_url': None, 'overlap': 'green'},
]


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as fh:
        return fh.read()


def _card_tables(html):
    """Every <table> carrying .tbl-cards, as its inner markup."""
    return [m.group(1) for m in
            re.finditer(r'<table[^>]*\bclass="[^"]*\btbl-cards\b[^"]*"[^>]*>(.*?)</table>',
                        html, re.S)]


def _rows(table_html):
    body = table_html.split('<tbody>')[1].split('</tbody>')[0]
    return re.findall(r'<tr\b.*?</tr>', body, re.S)


def _cells(row_html):
    return re.findall(r'<td\b[^>]*>', row_html)


class LabelledCellTests(unittest.TestCase):
    """Every cell of a reflowing table says what it is, except a trailing actions cell."""

    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        cls.client = cls.t.app.test_client()
        with cls.t.app.app_context():
            tag = Tag(name='reflow-fixture', color='#22c55e')
            db.session.add(tag)
            db.session.flush()
            db.session.add(TagPattern(tag_id=tag.id, pattern='LIVE'))
            acc = make_account()
            # A synced account's stamp, so the Hosts card draws its row (dev/changelog/1176).
            acc.stream_host = 'example.test'
            src = make_epg_source(acc)
            src.last_status = 'OK'
            ch = make_channel(acc, name='Sports HD')
            # A file channel named like it, so the name-match review has a row to draw.
            db.session.add(EpgSourceChannel(source_id=src.id, xml_id='sports.test',
                                            display_names='["Sports HD"]', entry_count=10,
                                            distinct_titles=5))
            make_account(name='Second account')
            make_channel_test(ch, status=TEST_STATUS_COMPLETED, resolution='1920x1080')
            # A second guide listing the channel, so the comparison page has rows.
            other = make_epg_source(acc, kind='provider', name='Other guide')
            guide.set_first_source(ch, src.id)
            soon = datetime.utcnow() + timedelta(hours=1)
            db.session.add(EPGEntry(provider_channel_id=seed.stream_of(ch), source_id=src.id, title='News',
                                    start_time=soon, stop_time=soon + timedelta(hours=1)))
            db.session.add(EpgAlternateEntry(provider_channel_id=seed.stream_of(ch), source_id=other.id,
                                             title='News', start_time=soon,
                                             stop_time=soon + timedelta(hours=1)))
            rule = AutoRule(name='Reflow rule', search_params='grain=airings&q=News')
            db.session.add(rule)
            db.session.flush()
            # One showing on each side of now, so both of the rule page's ledger tables draw.
            for days, action in ((1, RULE_MATCH_SKIPPED_CAP), (-1, RULE_MATCH_SKIPPED_REPEAT)):
                at = datetime.utcnow() + timedelta(days=days)
                db.session.add(RuleMatch(rule_id=rule.id, title_key=f'news {days}',
                                         program_title='News', program_start_time=at,
                                         program_stop_time=at + timedelta(hours=1),
                                         action_taken=action, detail='A sentence.'))
            db.session.commit()
            cls.rule_id = rule.id
            cls.channel_id = ch.id
            cls.account_id = acc.id
            cls.source_id = src.id
        cls.patcher = mock.patch('app.routes.jobs._build_job_list', return_value=JOBS)
        cls.patcher.start()

    @classmethod
    def tearDownClass(cls):
        cls.patcher.stop()
        cls.t.cleanup()

    def _assert_labelled(self, where, table_html):
        rows = _rows(table_html)
        self.assertTrue(rows, f'{where}: a reflowing table rendered no rows to check')
        for row in rows:
            cells = _cells(row)
            for i, cell in enumerate(cells):
                if 'data-label=' in cell:
                    continue
                # A trailing actions cell has no column header, so it correctly has no
                # label. Anywhere else, the value loses its key when the thead goes.
                self.assertEqual(
                    i, len(cells) - 1,
                    f'{where}: cell {i + 1} of {len(cells)} has no data-label, and is not '
                    f'the trailing actions cell, so below 960px it renders a value with '
                    f'nothing saying what it measures (DESIGN.md 3.2): {cell}')

    def test_server_rendered_pages_label_every_cell(self):
        for url, expected in REFLOWING_PAGES.items():
            with self.subTest(url=url):
                html = self.client.get(url).get_data(as_text=True)
                tables = _card_tables(html)
                self.assertEqual(
                    expected, len(tables),
                    f'{url} drew {len(tables)} .tbl-cards table(s), expected {expected} - '
                    'a table that stopped opting in scrolls sideways on a phone again')
                for table in tables:
                    self._assert_labelled(url, table)

    def test_rule_page_draws_phone_cards(self):
        # Coming up and History left .tbl-cards for the phone card of design/standard.md 4.10
        # (dev/changelog/2168): a card shows the time, the main cell and the badge, so the
        # channel and the reason are said again in the main cell. Seeded: each table draws only
        # once the rule has judged a showing on that side of now (dev/changelog/1189).
        html = self.client.get(f'/rules/{self.rule_id}').get_data(as_text=True)
        self.assertEqual([], _card_tables(html))
        tables = re.findall(r'<table class="tbl pcard rl-tbl">(.*?)</table>', html, re.S)
        self.assertEqual(2, len(tables), 'Coming up and History')
        for table in tables:
            for row in _rows(table):
                for cls in ('pc-lead', 'pc-main', 'pc-chips'):
                    self.assertIn(f'class="{cls}', row)
                main = row.split('class="pc-main')[1].split('</td>')[0]
                for fact in ('Channel', 'Why'):
                    self.assertIn(f'<span class="pc-fact-k">{fact}</span>', main)
                self.assertIn('A sentence.', main)

    def test_ai_mcp_reads_draws_phone_cards(self):
        # What it can read left .tbl-cards the same way: the second column is said again
        # under the name, or a phone would show the names alone.
        html = self.client.get('/ai-mcp?tab=reads').get_data(as_text=True)
        self.assertEqual([], _card_tables(html))
        table = re.search(r'<table class="tbl pcard rl-tbl">(.*?)</table>', html, re.S).group(1)
        rows = _rows(table)
        self.assertGreater(len(rows), 1)
        for row in rows:
            summary = re.search(r'<span class="s pc-only">(.*?)</span>', row, re.S).group(1)
            self.assertIn(f'<td>{summary}</td>', row)

    def test_channel_detail_draws_phone_cards(self):
        # The Guide sources, carriers and history tables left .tbl-cards for the phone card
        # of design/standard.md 4.10 (dev/changelog/2103): each row's main cell says its
        # other columns again, so no cell needs a label. Seeded: the tables render only when
        # the channel has tests and an EPG source.
        html = self.client.get(f'/channels/{self.channel_id}').get_data(as_text=True)
        self.assertEqual([], _card_tables(html))
        tables = re.findall(r'<table class="tbl pcard[^"]*"[^>]*>(.*?)</table>', html, re.S)
        self.assertEqual(3, len(tables), 'the Guide source, carriers and Test history tables')
        for table in tables:
            for row in re.findall(r'<tbody>.*?</tbody>', table, re.S):
                self.assertIn('class="pc-main"', row)

    def test_recording_detail_draws_phone_cards(self):
        # The Segments table left .tbl-cards for the phone card of design/standard.md 4.10
        # (dev/changelog/2095): its main cell names the segment and says its other columns
        # again, so no cell needs a label.
        with self.t.app.app_context():
            from app.database import REC_STATUS_COMPLETED
            from tests.support.seed import make_recording
            rec = make_recording(status=REC_STATUS_COMPLETED, channel_id=self.channel_id,
                                 with_segment=True)
            db.session.commit()
            rid = rec.id
        html = self.client.get(f'/recordings/{rid}').get_data(as_text=True)
        self.assertEqual([], _card_tables(html))
        self.assertIn('<table class="tbl pcard cards-under-900 seg-tbl" id="seg-table">', html)
        self.assertIn('<div class="row-name pc-only">Segment 1</div>', html)

    def test_account_detail_draws_phone_cards(self):
        # The Hosts, Logins and EPG sources tables left .tbl-cards for the phone card of
        # design/standard.md 4.10 (dev/changelog/2075): each row's main cell says its other
        # columns again, so no cell needs a label. Seeded like the channel page: the EPG
        # sources table renders only when the account reads a source, the Hosts table only
        # once a sync has stamped where the streams are; the Logins table always renders.
        html = self.client.get(f'/accounts/{self.account_id}').get_data(as_text=True)
        self.assertEqual([], _card_tables(html))
        tables = re.findall(r'<table class="tbl pcard[^"]*">(.*?)</table>', html, re.S)
        self.assertEqual(3, len(tables), 'the Hosts, Logins and EPG sources tables')
        for table in tables:
            for row in re.findall(r'<tbody>.*?</tbody>', table, re.S):
                self.assertIn('class="pc-main"', row)

    def test_guide_compare_draws_phone_cards(self):
        # Seeded: the comparison draws a day's table only for a channel two sources list
        # (dev/changelog/1108). Its tables left .tbl-cards for the phone card of
        # design/standard.md 4.10 (dev/changelog/2104).
        html = self.client.get(f'/channels/{self.channel_id}/guide-compare').get_data(
            as_text=True)
        self.assertEqual([], _card_tables(html))
        tables = re.findall(r'<table class="tbl pcard[^"]*">(.*?)</table>', html, re.S)
        self.assertEqual(2, len(tables), 'the sources and one day of listings')
        for table in tables:
            for row in re.findall(r'<tbody>.*?</tbody>', table, re.S):
                self.assertIn('class="pc-main"', row)

    def test_js_built_rows_label_every_cell(self):
        for path, builder, expected in REFLOWING_JS:
            with self.subTest(path=path):
                src = _read(path)
                self.assertEqual(
                    expected, len(re.findall(r'class="tbl tbl-cards', src)),
                    f'{path}: expected {expected} table(s) opting into the reflow')
                body = src.split(f'function {builder}(')[1].split('\nfunction ')[0]
                cells = _cells(body)
                self.assertTrue(cells, f'{path}::{builder} built no <td> to check')
                for i, cell in enumerate(cells):
                    if 'data-label=' in cell:
                        continue
                    self.assertEqual(
                        i, len(cells) - 1,
                        f'{path}::{builder}: cell {i + 1} of {len(cells)} has no '
                        f'data-label and is not the trailing actions cell: {cell}')


class OptInTests(unittest.TestCase):
    """The reflow is opt-in, and stays that way."""

    def test_the_variant_never_lands_on_bare_tbl(self):
        """`.tbl-cards` selectors must never be written as plain `.tbl` ones. A reflow on
        `.tbl` itself would take the modal tables with it, which is the one thing 3.2's
        opt-in shape exists to prevent."""
        css = _read('static/css/style.css')
        block = css.split('Table as cards on a phone')[1].split('\n/* ──')[0]
        for selector in re.findall(r'^\s*([.\w\[\]="():,\-\s>]+?)\s*\{', block, re.M):
            self.assertIn(
                'tbl-cards', selector,
                'A rule in the .tbl-cards block does not name .tbl-cards, so it applies to '
                f'every .tbl in the app including the ones inside modals: {selector!r}')

    def test_every_opting_in_table_is_registered(self):
        """A page that opts in without joining the registry above is never checked for
        labels, which is the failure mode this whole module exists to close."""
        found = set()
        for root, _dirs, files in os.walk(os.path.join(REPO, 'templates')):
            for name in files:
                if name.endswith('.html'):
                    path = os.path.join(root, name)
                    if 'tbl-cards' in _read(os.path.relpath(path, REPO)):
                        found.add(os.path.relpath(path, REPO))
        for root, _dirs, files in os.walk(os.path.join(REPO, 'static/js')):
            for name in files:
                if name.endswith('.js'):
                    path = os.path.join(root, name)
                    if 'tbl-cards' in _read(os.path.relpath(path, REPO)):
                        found.add(os.path.relpath(path, REPO))
        # The Jobs tab left for the phone card of design/standard.md 4.10 (dev/changelog/1966).
        # A league's page left for it too (dev/changelog/1977), and the IPTV Output page; a
        # channel's page and its two other pages (dev/changelog/2103, 2104).
        registered = {'templates/_account_stats.html',
                      # The EPG Manager's three tables of numbers being compared, drawn in the
                      # script; every cell's data-label is checked by
                      # tests/test_epg_manager_page_js.py.
                      'static/js/epg-manager-page.js'} | {p for p, _b, _n in REFLOWING_JS}
        # util.js builds no table: its tooltip reads the class to find a card table's hidden
        # header (dev/changelog/1589), so it has no cells to check for a label.
        found.discard('static/js/util.js')
        self.assertEqual(
            registered, found,
            'A file opts into .tbl-cards but is not covered above (or is covered and no '
            'longer opts in). Add it to REFLOWING_PAGES / REFLOWING_JS and to this set, '
            'so its cells are checked for data-label.')

    def test_a_plain_table_that_is_cards_in_a_narrow_column_has_its_sort_button_there(self):
        """Cards have no headings to sort by. dev/docs/BUGS.md 2026-12-29 @ 07:38:45 AM."""
        css = _read('static/css/style.css')
        self.assertIn('.ptable:has(> .table-scroll > .cards-under-900) { container: ptable / inline-size; }', css)
        self.assertRegex(css, r'@container ptable \(max-width: 900px\) \{\s*\.ptable \.pt-sort,[^{]*\{ display: flex; \}')
        used = {n for f in os.listdir(os.path.join(REPO, 'static/js')) if f.endswith('.js')
                for n in re.findall(r"tableClass: '[^']*cards-under-(\d+)", _read(f'static/js/{f}'))}
        self.assertEqual(used, {'900'}, 'a plain table that turns to cards at another width needs its Sort button there')

    def test_modal_tables_do_not_opt_in(self):
        """The Hide Rules category picker and preview tables live inside a sheet that
        already constrains them; reflowing a table there buys nothing and was the reason
        3.2's variant is opt-in rather than a change to `.tbl`."""
        src = _read('static/js/hide-rules.js')
        for builder in ('cat-list-scroll', 'preview-table-wrap'):
            fragment = src.split(builder)[1][:120]
            self.assertNotIn(
                'tbl-cards', fragment,
                f'The {builder} table opted into the phone reflow; a table inside a modal '
                'is already constrained by the sheet (DESIGN.md 3.2)')


if __name__ == '__main__':
    unittest.main()
