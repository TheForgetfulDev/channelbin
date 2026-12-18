"""A recording's page against design/standard.md and approved mockup 102 (dev/changelog/2084 to
2086, built in dev/changelog/2092, 2093 and 2095).

The frame (header, buttons, banner, big numbers, tabs) and Overview are held by the modules
that grew with them (test_recording_page_numbers, test_recording_page_live_state,
test_recording_story and the rest); this module holds what the last part rebuilt and what a
careless edit would quietly undo:

  * **Segments is a table its headings sort** (4.11), a phone card each under 960px (4.10), not
    the old label-and-value cards: the card's main cell names the segment and says its length,
    size, stalls and channel again, How it ended is a badge in its reason's tone, and a phone
    sorts with the Sort button.
  * **The Event log is the Activity timeline's rows** (4.9): a lead naming the row's kind in the
    event's tone, the type's plain name over its detail, then when; the chips stay the server's
    (?hist=), and the search, the order and Show 25 more are the page's, held across the 15s
    refresh. Every row is in the markup, so the search finds in all of them.
  * **The old parts are gone**: the dot-and-line log, its phone clip and the exit pills.
  * **The 20b browser check's four findings stay fixed**: the picture's Play stands out on a
    light placeholder, the key's red mark covers a feed that ran faster than live, the banner
    is one line on a phone held sideways, and the Details card's long values sit under their
    keys in the side column.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_recording_detail_page_conformance
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app import history_filter  # noqa: E402
from app.database import (DIAGNOSTICS, FAST_DELIVERY_DETECTED, RecordingEvent,  # noqa: E402
                          STALL_DETECTED)
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'recording_log_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
HAVE_NODE = shutil.which('node') is not None and os.path.isdir(JSDOM)


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as f:
        return f.read()


def _between(html, start, end):
    i = html.index(start)
    return html[i:html.index(end, i)]


class _Base(unittest.TestCase):
    EVENTS = 40

    def setUp(self):
        self.t = make_test_app()
        self.now = datetime.utcnow().replace(microsecond=0)
        acct = seed.make_account(name='Northwind')
        self.ch = seed.make_channel(acct, name='Northwind One')
        stop = self.now - timedelta(minutes=10)
        start = stop - timedelta(minutes=60)
        self.rec = seed.make_recording(status='COMPLETED', name='The Match', channel_id=self.ch.id,
                                       start_time=start, stop_time=stop, started_at=start,
                                       recorded_duration_seconds=3600)
        # Three segments of different sizes and lengths, so each sort key gives its own order.
        sizes = (500_000, 3_000_000, 1_000_000)
        lengths = (10, 30, 20)
        at = start
        for n, (size, mins) in enumerate(zip(sizes, lengths)):
            seg = seed.make_segment(self.rec, self.ch, at, at + timedelta(minutes=mins),
                                    segment_number=n, stall_count=n, exit_reason='STALL_KILLED')
            seg.bytes_recorded = size
            at += timedelta(minutes=mins)
        kinds = (STALL_DETECTED, FAST_DELIVERY_DETECTED, DIAGNOSTICS)
        for i in range(self.EVENTS):
            db.session.add(RecordingEvent(
                recording_id=self.rec.id, event_type=kinds[i % 3],
                timestamp=start + timedelta(seconds=30 * i),
                detail=f'needle {i}' if i % 10 == 0 else f'event {i}'))
        db.session.commit()
        self.ev_ids = [e.id for e in sorted(self.rec.events, key=lambda e: e.timestamp)]

    def tearDown(self):
        self.t.cleanup()

    def page(self, qs=''):
        resp = self.t.client.get(f'/recordings/{self.rec.id}{qs}')
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)


class SegmentsTabTests(_Base):
    def setUp(self):
        super().setUp()
        self.html = self.page('?tab=segments')
        self.card = _between(self.html, '<section class="card band-list" id="rec-segs">', '</section>')

    def test_the_table_is_a_phone_card_table_its_headings_sort(self):
        self.assertIn('<table class="tbl pcard cards-under-900 seg-tbl" id="seg-table">', self.card)
        sorts = re.findall(r'<th class="num sortable" data-sort="(\w+)"', self.card)
        self.assertEqual(sorts, ['n', 'len', 'size', 'stalls'])
        self.assertIn('<div class="toolbar list-bar pc-sortbar">', self.card)
        self.assertIn('id="seg-sort-btn"', self.card)
        self.assertIn('<th>How it ended</th>', self.card)
        self.assertNotIn('tbl-cards', self.card)
        self.assertNotIn('data-label=', self.card)

    def test_a_narrow_window_sorts_its_cards_with_the_button(self):
        css = _read('static/css/style.css')
        block = _between(css, '@container rec-segs (max-width: 900px) {', '\n}')
        self.assertIn('.toolbar.pc-sortbar { display: flex; }', block)
        self.assertIn('#rec-segs .seg-sorthint { display: none; }', block)
        self.assertIn('#rec-segs { container-type: inline-size; container-name: rec-segs; }', css)

    def test_each_row_carries_its_sort_values_and_its_phone_card(self):
        rows = re.findall(r'<tr data-order="(\d)" data-n="(\d)" data-len="(\d+)"\s+'
                          r'data-size="(\d+)" data-stalls="(\d)">', self.card)
        self.assertEqual(rows, [('0', '0', '600', '500000', '0'), ('1', '1', '1800', '3000000', '1'),
                                ('2', '2', '1200', '1000000', '2')])
        self.assertIn('<div class="row-name pc-only">Segment 1</div>', self.card)
        self.assertIn('<div class="pc-only pc-fact"><span class="pc-fact-k">Stalls</span>1</div>', self.card)
        self.assertIn('<div class="pc-only pc-fact"><span class="pc-fact-k">Channel</span>Northwind One</div>', self.card)
        self.assertIn('<td class="pc-chips">', self.card)

    def test_a_row_stays_one_line_tall_on_a_desktop(self):
        # The whole stamp in Started and Ended and a file name broken anywhere made a row 193px
        # tall at 1440 (dev/changelog/2096): the clock shows, the stamp is its tooltip, the name
        # is cut short with the path in its tooltip.
        self.assertRegex(self.card, r'<span class="mono pc-desk seg-at tip-plain" data-tip="[^"]+">'
                                    r'\d+:\d\d:\d\d [AP]M</span>')
        self.assertRegex(self.card, r'<span class="seg-at tip-plain" data-tip="[^"]+">\d+:\d\d:\d\d [AP]M</span>')
        self.assertIn('<span class="seg-fname tip-plain" data-tip="/tmp/seed_', self.card)
        css = _read('static/css/style.css')
        self.assertIn('.seg-tbl .seg-at { white-space: nowrap; }', css)
        rule = _between(css, '.seg-tbl .seg-fname {', '}')
        self.assertIn('text-overflow: ellipsis', rule)
        self.assertNotIn('overflow-wrap: anywhere', _between(css, '.seg-tbl td.seg-file {', '}'))

    def test_how_it_ended_is_a_badge_in_its_reasons_tone(self):
        self.assertIn('<span class="badge b-warn tip-plain" data-tip="The file stopped growing.', self.card)
        self.assertIn('>STALL_KILLED</span>', self.card)

    def test_a_scheduled_recording_says_its_first_segment_is_still_to_come(self):
        with self.t.app.app_context():
            rec = seed.make_recording(status='SCHEDULED', channel_id=self.ch.id)
            db.session.commit()
            rid = rec.id
        html = self.t.client.get(f'/recordings/{rid}?tab=segments').get_data(as_text=True)
        card = _between(html, 'id="rec-segs"', '</section>')
        self.assertIn('<strong>No segments yet</strong>', card)
        self.assertIn('The first one starts with the recording.', card)
        self.assertNotIn('id="seg-table"', card)


class EventLogTabTests(_Base):
    def setUp(self):
        super().setUp()
        self.html = self.page('?tab=log')
        self.card = _between(self.html, '<section class="card band-list" id="panel-eventlog"', '</section>')

    def test_the_list_bar_holds_the_search_the_chips_and_the_order(self):
        bar = _between(self.card, '<div class="toolbar list-bar">', '<ul class="act-list rec-evlist" id="evlog">')
        self.assertIn('id="ev-q" type="search" placeholder="Find an event"', bar)
        self.assertIn('<div class="rl-filter">', bar)
        self.assertIn('data-hist="stream"', bar)
        self.assertIn('id="ev-order"', bar)
        self.assertIn('Newest first', bar)

    def test_each_row_leads_with_its_kind_in_the_events_tone(self):
        rows = re.findall(r'<li class="act-row" data-tone="(\w+)" data-ev-id="(\d+)"( hidden)?>\s*'
                          r'<span class="act-lead"><span class="badge ([\w-]+)">([^<]+)</span>',
                          self.card)
        self.assertEqual(len(rows), self.EVENTS)
        self.assertEqual([int(r[1]) for r in rows], list(reversed(self.ev_ids)))
        by_kind = {(tone, cls, label) for tone, _id, _h, cls, label in rows}
        self.assertEqual(by_kind, {('warn', 'b-warn', 'Stream trouble'),
                                   ('info', 'b-neutral', 'Technical detail')})
        self.assertIn(f'<span class="ev-code">{STALL_DETECTED}</span>', self.card)
        self.assertIn('<div class="row-name">Stream stalled</div>', self.card)
        self.assertRegex(self.card, r'<div class="act-when"><span class="mono">\d+:\d\d:\d\d')

    def test_the_first_25_show_and_the_rest_wait_for_show_more(self):
        hidden = re.findall(r'<li class="act-row"[^>]*?( hidden)?>', self.card)
        self.assertEqual([bool(h) for h in hidden], [False] * 25 + [True] * 15)
        self.assertIn('<div class="card-foot ev-foot">', self.card)
        self.assertIn('id="ev-more">Show 15 more of 40</button>', self.card)
        self.assertIn('<div class="empty-state" id="ev-none" hidden>', self.card)

    def test_a_chip_with_no_rows_says_so_and_keeps_the_bar(self):
        with self.t.app.app_context():
            rec = seed.make_recording(status='COMPLETED', channel_id=self.ch.id)
            db.session.add(RecordingEvent(recording_id=rec.id, event_type=DIAGNOSTICS, detail='x'))
            db.session.commit()
            rid = rec.id
        html = self.t.client.get(f'/recordings/{rid}?hist=file').get_data(as_text=True)
        card = _between(html, 'id="panel-eventlog"', '</section>')
        self.assertIn('id="ev-q"', card)
        self.assertIn('<strong>Nothing here for that filter</strong>', card)
        self.assertNotIn('id="evlog"', card)

    def test_every_bucketed_event_type_has_a_label(self):
        self.assertEqual(set(history_filter.RECORDING_LABELS), set(history_filter.RECORDING_BUCKETS))
        self.assertEqual(history_filter.RECORDING_LABELS[STALL_DETECTED], 'Stream trouble')


class OldPartsGoneTests(unittest.TestCase):
    """The dot-and-line log, its phone clip and the exit pills were the recording page's alone."""

    def test_their_css_is_deleted(self):
        css = _read('static/css/style.css')
        for rule in ('.evlog', '.ev::before', '.ev-head', '.ev-type', '.ev-seg', '.ev-detail',
                     '.ev-more', '.ev-clip', '.exit-pill'):
            self.assertNotRegex(css, re.escape(rule) + r'[\s.{:,>]', rule)

    def test_the_template_draws_none_of_them(self):
        tpl = _read('templates/recording_detail.html')
        for gone in ('class="evlog', 'ev-clip', 'exit-pill', 'ev-newest-first', 'tbl-cards',
                     '__applyEvOrder', '__applyEvShowAll'):
            self.assertNotIn(gone, tpl, gone)


class BrowserCheckFixesTests(unittest.TestCase):
    """The four findings of 20b's browser check (dev/changelog/2095)."""

    def setUp(self):
        self.css = _read('static/css/style.css')

    def test_play_on_the_picture_is_the_primary_fill_not_a_tooltips(self):
        rule = _between(self.css, '.pic-play {', '}')
        self.assertIn('background: var(--accent-solid)', rule)
        self.assertNotIn('--tooltip-bg', rule)

    def test_the_keys_red_mark_covers_a_feed_running_faster_than_live(self):
        tpl = _read('templates/recording_detail.html')
        self.assertIn("'FAST_DELIVERY_DETECTED': 'fail'", tpl)
        self.assertIn("'fail': 'Failed, or the feed ran faster than live'", tpl)

    def test_the_banner_is_one_line_on_a_phone_held_sideways(self):
        block = self.css[self.css.index('@media (max-width: 960px) and (max-height: 500px) {\n  .page-actbar { display: none; }'):]
        block = block[:block.index('\n}\n')]
        self.assertIn('#status-strip-slot .notice-banner { flex-wrap: nowrap;', block)
        self.assertIn('#status-strip-slot .notice-banner-body { display: flex;', block)
        self.assertIn('#status-strip-slot .banner-parts { margin-top: 0;', block)

    def test_a_wide_details_row_goes_under_its_key_in_the_side_column(self):
        self.assertIn('[data-layout-col="side"] .statlist .srow.wide { display: block; }', self.css)
        self.assertNotIn('word-break: break-all', _between(self.css, '.statlist .srow.wide .sv {', '}'))
        tpl = _read('templates/recording_detail.html')
        self.assertIn('<div class="srow wide"><span class="sk">Captured</span>', tpl)


@unittest.skipUnless(HAVE_NODE, 'needs node and node_modules/jsdom')
class PageScriptTests(_Base):
    """The search, the order, Show 25 more and the Segments sort, in the page's own scripts."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        super().setUp()
        with open(os.path.join(self._tmp.name, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(self.page('?tab=log'))
        proc = subprocess.run(['node', HARNESS, self._tmp.name, REPO], capture_output=True,
                              text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.out = json.loads(proc.stdout)
        self.newest = list(reversed(self.ev_ids))

    def test_no_script_errors(self):
        self.assertEqual(self.out['errors'], [])

    def test_25_then_show_more_brings_the_rest(self):
        self.assertEqual(self.out['start']['shown'], self.newest[:25])
        self.assertEqual(self.out['start']['foot'], {'hidden': False, 'text': 'Show 15 more of 40'})
        self.assertEqual(self.out['more']['shown'], self.newest)
        self.assertTrue(self.out['more']['foot']['hidden'])

    def test_the_order_button_turns_the_list_round(self):
        self.assertEqual(self.out['start']['order'], 'Newest first')
        self.assertEqual(self.out['oldest']['order'], 'Oldest first')
        self.assertEqual(self.out['oldest']['shown'], self.ev_ids)

    def test_the_search_finds_among_every_row(self):
        needles = [self.ev_ids[i] for i in (30, 20, 10, 0)]
        self.assertEqual(self.out['search']['shown'], needles)
        self.assertTrue(self.out['search']['none'])
        self.assertTrue(self.out['search']['foot']['hidden'])
        # A hidden foot keeps the last words it showed, never a count gone below zero
        # (dev/changelog/2096).
        self.assertNotIn('-', self.out['search']['foot']['text'])
        self.assertEqual(self.out['nothing'], {'shown': [], 'none': False})

    def test_a_swap_keeps_what_someone_is_typing_and_what_it_finds(self):
        sw = self.out['swapped']
        self.assertTrue(sw['replaced'])
        self.assertEqual(sw['value'], 'needle')
        self.assertTrue(sw['focused'])
        self.assertEqual(sw['shown'], [self.ev_ids[i] for i in (30, 20, 10, 0)])

    def test_the_segments_headings_and_sort_button_order_the_rows(self):
        segs = self.out['segs']
        self.assertEqual(segs['start'], [0, 1, 2])
        self.assertEqual(segs['heads'], [['n', 'ascending']])
        self.assertEqual(segs['size']['order'], [1, 2, 0])
        self.assertEqual(segs['size']['heads'], [['size', 'descending']])
        self.assertIn('Size, largest first', segs['size']['btn'])
        self.assertEqual(segs['sizeUp']['order'], [0, 2, 1])
        self.assertEqual(segs['afterSwap'], segs['sizeUp'])
        self.assertEqual(segs['byMenu'], {'order': [0, 1, 2], 'heads': [['n', 'ascending']]})


if __name__ == '__main__':
    unittest.main()
