"""The Recordings list against the design standard it was rebuilt to (design/standard.md 4.6 to
4.15 and 4.22, mockup 88, dev/changelog/1966).

Each case is a decision a careless edit would quietly undo:

  * The page header has its one line and an About; Schedule recording is the main action and
    Auto-record sits beside it.
  * Four big numbers: Recording now, Scheduled with the next one, Finished in 30 days with what
    it recorded, Failed or cancelled in 30 days (amber while any). Each opens what it counts.
  * One card holds the list (a list is rows inside one card, never a stack of cards): its list
    bar - a search whose hint fits, the All / Now / Upcoming / Finished / Failed or cancelled
    chips with counts, + Filter, Saved, the Sort button, Columns - then one table, a band over
    each section: Now, Coming up, then a band a day, newest first.
  * A row: the picture or the channel's logo tile, the status chip, the name over its channel
    (a link with its logo), its group and the rule that made it, then why it failed or was
    cancelled, or how far it has got. Each cell names its place in the phone card, so a phone
    draws the same rows as cards, never "label: value" lines.
  * Health is the recording's own score in its band's tint, with the stalls behind it in the
    tooltip and a warning mark when it stalled.
  * Every failure and cancel reason has its own short sentence.
  * Status words are sentence case, from the one table.
  * The minute tick re-labels the day bands and moves the progress bars.
  * The hybrid list and its phone form are gone from the page, and the page uses the shared
    Columns and Sort parts rather than copies of its own.

  python3 -m unittest tests.test_recordings_page_conformance
"""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db, recording_story  # noqa: E402
from app.database import (AutoRule, CANCEL_REASONS, FAILURE_REASONS,  # noqa: E402
                          REC_STATUS_ABORTED, REC_STATUS_COMPLETED, REC_STATUS_FAILED,
                          REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED)
from app.fmt_utils import REC_STATUS_DISPLAY  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as f:
        return f.read()


def _text(fragment):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', fragment)).strip()


class RecordingsPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        now = datetime.utcnow()

        # A finished day's recordings at fixed UTC hours, so each lands on its own local day
        # whatever the clock says when the suite runs (BUGS.md 2026-12-11).
        def day(n, hour):
            return (now - timedelta(days=n)).replace(hour=hour, minute=0, second=0, microsecond=0)

        acc = seed.make_account(name='Acct A')
        fox = seed.make_channel(acc, name='Fox Sports 1', logo_url='http://example.test/fox.png')
        nbc = seed.make_channel(acc, name='NBC Boston')
        group = seed.make_group(name='NFL feeds', members=[fox, nbc])
        rule = AutoRule(name='Patriots games', search_params='q=patriots')
        db.session.add(rule)
        db.session.flush()
        mk = seed.make_recording
        cls.ids = {
            'live': mk(status=REC_STATUS_IN_PROGRESS, name='Live game', channel_id=fox.id,
                       group_id=group.id, with_segment=True, rule_id=rule.id,
                       start_time=now - timedelta(minutes=30), stop_time=now + timedelta(minutes=30)).id,
            'soon': mk(status=REC_STATUS_SCHEDULED, name='Later show', channel_id=nbc.id,
                       start_time=now + timedelta(hours=2), stop_time=now + timedelta(hours=3)).id,
            'done': mk(status=REC_STATUS_COMPLETED, name='Old show', channel_id=nbc.id,
                       with_segment=True, health_quality_score=93, total_stall_count=2,
                       start_time=day(2, 17), stop_time=day(2, 18)).id,
            'failed': mk(status=REC_STATUS_FAILED, name='Dead feed', channel_id=nbc.id,
                         failure_reason='NO_VALID_SEGMENTS',
                         start_time=day(3, 17), stop_time=day(3, 18)).id,
            'cancelled': mk(status=REC_STATUS_ABORTED, name='Called off', channel_id=nbc.id,
                            cancel_reason='BEFORE_START',
                            start_time=day(3, 15), stop_time=day(3, 16)).id,
            'old': mk(status=REC_STATUS_COMPLETED, name='Ancient show', channel_id=nbc.id,
                      with_segment=True,
                      start_time=now - timedelta(days=60), stop_time=now - timedelta(days=60) + timedelta(hours=1)).id,
        }
        cls.rule_id = rule.id
        db.session.commit()
        cls.html = cls.t.client.get('/recordings').get_data(as_text=True)
        cls.times = cls.t.client.get('/api/recordings/times').get_json()

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def _row(self, key):
        rows = re.findall(r'<tr class="rec-row" data-href="/recordings/%d"(.*?)</tr>'
                          % self.ids[key], self.html, re.S)
        self.assertEqual(len(rows), 1)
        return rows[0]

    # ── The header and the big numbers ──

    def test_the_header_has_its_line_its_about_and_one_main_action(self):
        head = self.html.split('<div class="page-head">', 1)[1].split('id="rec-stats"', 1)[0]
        self.assertIn('<p class="page-lede">Everything recorded, recording now and coming up.</p>', head)
        self.assertIn('aria-label="About Recordings"', head)
        self.assertEqual(head.count('btn btn-primary'), 1)
        self.assertRegex(head, r'class="btn btn-primary" data-menu data-sched-menu')
        self.assertIn('<a href="/rules" class="btn">Auto-record', head)

    def test_four_big_numbers_each_opening_what_it_counts(self):
        stats = re.search(r'<div class="stat-row row-4" id="rec-stats">(.*?)\n</div>', self.html, re.S).group(1)
        tiles = re.findall(r'<div class="mtile([^"]*)" data-quick="(\w+)".*?<div class="m-k">(.*?)</div>'
                           r'<div class="m-v">(.*?)</div><div class="m-s">(.*?)</div>', stats, re.S)
        self.assertEqual([(q, k, v) for _c, q, k, v, _s in tiles], [
            ('now', 'Recording now', '1'), ('upcoming', 'Scheduled', '1'),
            ('done', 'Finished in 30 days', '1'), ('problem', 'Failed or cancelled', '2')])
        self.assertTrue(tiles[1][4].startswith('Next: Today') or tiles[1][4].startswith('Next: Tomorrow'),
                        tiles[1][4])
        self.assertTrue(tiles[2][4].endswith('recorded'), tiles[2][4])
        self.assertEqual(tiles[3][0], ' warn', 'failed or cancelled recordings need attention')

    # ── One card: the list bar, then the band list ──

    def test_one_card_holds_the_list_bar_and_the_table(self):
        self.assertEqual(self.html.count('class="card band-list rec-card"'), 1)
        card = self.html.split('class="card band-list rec-card"', 1)[1]
        bar = card.split('<div class="table-scroll" id="rec-list">', 1)[0]
        self.assertIn('placeholder="Find a recording, channel or group"', bar)
        chips = re.findall(r'data-quick="(\w+)"[^>]*>([^<]*)<span class="chip-n">(\d+)</span>', bar)
        self.assertEqual([(k, w.strip(), n) for k, w, n in chips], [
            ('all', 'All', '6'), ('now', 'Now', '1'), ('upcoming', 'Upcoming', '1'),
            ('done', 'Finished', '2'), ('problem', 'Failed or cancelled', '2')])
        self.assertIn('class="chip chip-add" data-menu', bar)
        self.assertIn('id="saved-filters-chip"', bar)
        self.assertIn('id="rec-sort-btn"', bar)
        self.assertIn('id="columns-menu"', bar)
        self.assertIn('<table class="tbl pcard cards-under-900 rec-tbl">', card)

    def test_the_bands_are_now_coming_up_then_a_day_each_newest_first(self):
        bands = re.findall(r'<tbody data-band="([^"]+)">\s*<tr class="band-head"><th colspan="10">'
                           r'<div class="band"><b class="band-name"[^>]*>([^<]*)</b>'
                           r'<span class="band-n">([^<]*)</span>', self.html)
        keys = [k for k, _l, _n in bands]
        self.assertEqual(keys[:2], ['now', 'upcoming'])
        self.assertEqual([lbl for _k, lbl, _n in bands[:2]], ['Now', 'Coming up'])
        days = keys[2:]
        self.assertEqual(days, sorted(days, reverse=True))
        self.assertEqual(len(days), 3, 'two days ago, three days ago and the one from 60 days ago')
        self.assertEqual(bands[3][2], '2 recordings', 'the failed and the cancelled one share a day')
        for key in days:
            self.assertRegex(self.html, rf'<b class="band-name" data-day="{key}">')

    # ── A row ──

    def test_each_cell_names_its_place_in_the_phone_card(self):
        row = self._row('done')
        self.assertIn('<td class="row-lead pc-lead">', row)
        self.assertIn('<td class="rec-st pc-chips">', row)
        self.assertIn('<td class="row-main pc-main">', row)
        self.assertIn('<td class="row-menu pc-menu">', row)
        self.assertRegex(row, r'<div class="row-sub pc-only"><span class="rec-day">')
        self.assertNotIn('data-label=', self.html)
        self.assertNotIn('tbl-cards', self.html)

    def test_the_line_under_the_name_links_the_channel_the_group_and_the_rule(self):
        row = self._row('live')
        sub = re.search(r'<div class="row-sub pc-desk">(.*?)</div>', row, re.S).group(1)
        links = re.findall(r'<a class="row-link[^"]*" href="([^"]+)"[^>]*>(.*?)</a>', sub, re.S)
        self.assertEqual([h for h, _t in links][1:], ['/channel-groups/%d' % self._group_id(),
                                                     '/rules/%d' % self.rule_id])
        self.assertRegex(links[0][0], r'^/channels/\d+$')
        self.assertIn('<span class="logo-tile xs"', links[0][1])
        self.assertIn('Fox Sports 1', _text(links[0][1]))
        self.assertEqual(_text(sub), 'Fox Sports 1 · group NFL feeds · rule Patriots games')

    def _group_id(self):
        return int(re.search(r'href="/channel-groups/(\d+)"', self._row('live')).group(1))

    def test_a_failed_or_cancelled_row_says_why(self):
        self.assertIn('<div class="row-note bad">The stream never sent any data.</div>',
                      self._row('failed'))
        self.assertIn('<div class="row-note warn">Cancelled before it started.</div>',
                      self._row('cancelled'))

    def test_a_live_row_shows_how_far_it_has_got(self):
        row = self._row('live')
        self.assertRegex(row, r'<span class="row-progress"><i style="width: [\d.]+%"></i></span>'
                              r'<span class="rec-pct">\d+%</span>')

    def test_health_is_the_score_in_its_band_with_the_stalls_in_the_tooltip(self):
        cell = re.search(r'<td class="num" data-col="health">(.*?)</td>', self._row('done'), re.S).group(1)
        self.assertRegex(cell, r'<span class="h-mini hb-great tip-plain" data-tip="[^"]*2 stalls[^"]*">'
                               r'<svg class="icon" data-icon="warning".*?</svg>93</span>')

    def test_a_row_without_a_picture_leads_with_its_channels_logo_tile(self):
        self.assertIn('<span class="rec-thumb"><span class="logo-tile none" aria-hidden="true">NBC</span></span>',
                      self._row('soon'))

    def test_status_words_are_sentence_case(self):
        self.assertIn('<span class="badge b-sched">Scheduled</span>', self._row('soon'))
        self.assertIn('<span class="badge b-abort">Cancelled</span>', self._row('cancelled'))
        for row in REC_STATUS_DISPLAY.values():
            label = row[3]
            self.assertEqual(label, label[0] + label[1:].lower(), label)

    # ── The clock ──

    def test_the_tick_relabels_each_day_and_moves_the_bars(self):
        days = re.findall(r'data-day="([^"]+)">([^<]*)</b>', self.html)
        for key, label in days:
            self.assertEqual(self.times['bands'][key], label)
        live = self.times['rows'][str(self.ids['live'])]
        self.assertGreater(live['pct'], 40)
        self.assertLess(live['pct'], 60)
        self.assertNotIn('pct', self.times['rows'][str(self.ids['done'])])


class ReasonWordsTests(unittest.TestCase):
    def test_every_failure_and_cancel_reason_has_its_own_sentence(self):
        self.assertEqual(set(recording_story.FAILURE_LIST_WORDS), set(FAILURE_REASONS))
        self.assertEqual(set(recording_story.CANCEL_LIST_WORDS), set(CANCEL_REASONS))
        words = list(recording_story.FAILURE_LIST_WORDS.values()) + list(
            recording_story.CANCEL_LIST_WORDS.values())
        self.assertEqual(len(words), len(set(words)), 'two reasons share one sentence')
        for w in words:
            self.assertTrue(w.endswith('.'), w)
            self.assertNotIn('\u2014', w)


class SharedPartsTests(unittest.TestCase):
    """The page is built from the shared parts, never a copy of its own (design/standard.md 4)."""

    def test_the_page_uses_the_shared_columns_and_sort(self):
        js = _read('static/js/recordings.js')
        html = _read('templates/index.html')
        self.assertIn('createColumnPicker(', js)
        self.assertIn('createSortMenu(', js)
        self.assertNotIn('duplicated from static/js/column-picker.js', js)
        self.assertIn("js/column-picker.js", html)
        self.assertIn("js/sort-menu.js", html)

    def test_the_hybrid_list_is_gone_from_the_page(self):
        html = _read('templates/index.html')
        for old in ('class="list-head', 'class="sec-head', 'class="rows', 'sort-chip-wrap',
                    'class="c-title', 'class="c-stats', 'channel_pill(', 'tech-line'):
            self.assertNotIn(old, html, old)


if __name__ == '__main__':
    unittest.main()
