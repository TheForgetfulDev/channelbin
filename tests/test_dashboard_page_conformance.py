"""Home against the design that produced it: mockup 92 (dev/changelog/1985 to 1989), built by
dev/changelog/1992 to dev/docs/design/standard.md.

Every case here is a decision from Home's design rounds, or a defect an earlier version of the
page shipped, that a careless edit would quietly undo:

  * Home shows what is happening now (design round 2, dev/changelog/1986): recordings under way, finishing or
    coming up, never a finished, failed or cancelled one; Coming up lists the next three and
    links to the rest.
  * Four big numbers, each one the app produces. Needs attention counts what the bell counts
    (unread errors and warnings, never INFO) plus the Readiness tasks not done, each a link to
    the page with the detail.
  * Watching now is IPTV Output's own card, and only while the output is on.
  * A person's arrangement is drawn by the server, per device, before any script runs, and the
    cards they had hidden on the Dashboard stay hidden until they arrange Home themselves
    (Home starts on the mockup's order, dev/changelog/1992).
  * The page's own old furniture - the section heads, the six-tile strip, the sortable row
    grid, the old Customize modal - is gone, with its CSS.

Painted geometry - the columns at 1440, the phone's cards, the timeline's bars - needs real
layout and is the browser check's, not anything this file can assert.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_dashboard_page_conformance
"""
import json
import re
import unittest
from datetime import datetime, timedelta
from html import unescape
from unittest import mock

from app import db
from app.routes.dashboard import (
    DASHBOARD_SECTIONS_PREF, HOME_LAYOUT_PREF, HOME_SECTIONS, _carried_layout, home_layout,
)
from tests.support.app import make_test_app
from tests.support.output_feed import ensure_login
from tests.support.seed import make_account, make_channel, make_recording


def _card(html, key):
    """One card's markup, from its opening tag to the next card or column."""
    m = re.search(rf'<section class="card[^"]*" id="h-{key}".*?</section>', html, re.S)
    return m.group(0) if m else None


class HomePageConformanceTests(unittest.TestCase):
    """One render with a recording in every status a row can be in, a finished, a failed and a
    cancelled one beside them, four scheduled and the IPTV output on."""

    @classmethod
    def setUpClass(cls):
        # One app and one render for the whole class: every case reads the markup and none
        # rewrites the state it was rendered from (dev/changelog/979).
        cls.t = make_test_app()
        cls.client = cls.t.app.test_client()
        cls.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        now = datetime.utcnow()
        cls.ids = {}
        with cls.t.app.app_context():
            ensure_login('tv', 'tv')
            acc = make_account(name='Acct One', channel_count=100, hidden_channel_count=40)
            ch = make_channel(acc, name='Channel One')
            for status in ('IN_PROGRESS', 'PAUSED', 'RETRYING', 'CONCATENATING', 'ANALYZING',
                           'CONVERTING', 'COMPLETED', 'FAILED', 'ABORTED'):
                rec = make_recording(status=status, name=f'{status} show', channel_id=ch.id,
                                     start_time=now - timedelta(minutes=20),
                                     stop_time=now + timedelta(minutes=40),
                                     started_at=now - timedelta(minutes=20), with_segment=True)
                cls.ids[status] = rec.id
            for n in range(4):
                rec = make_recording(status='SCHEDULED', name=f'Booked {n}', channel_id=ch.id,
                                     start_time=now + timedelta(hours=1 + n),
                                     stop_time=now + timedelta(hours=2 + n), started_at=None)
                cls.ids[f'SCHEDULED{n}'] = rec.id
            db.session.commit()
        cls.html = cls.client.get('/').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def test_the_page_renders_with_its_header(self):
        self.assertIn('<h1>Home</h1>', self.html)
        self.assertIn('class="page-lede">What ChannelBin is doing right now', self.html)
        self.assertIn('id="sse-status"', self.html)
        self.assertIn('id="h-customize"', self.html)
        self.assertIn('data-about-open aria-label="About Home"', self.html)

    def test_the_old_dashboard_is_gone(self):
        """The section heads with one jump-off each, the six-tile strip, the sortable row grid
        and the old Customize modal were the Dashboard's, all replaced by mockup 92's parts."""
        for marker in ('class="dash-sec', 'class="drow', 'class="dash-head', 'class="sec-head',
                       'id="btn-customize"', 'dash-sections-pref', 'Errors, 60 min',
                       'Stalls, 60 min'):
            self.assertNotIn(marker, self.html, f'{marker} is the old Dashboard')
        with open('static/css/style.css') as fh:
            css = fh.read()
        for rule in ('.dash-sec', '.drow', '.dash-head', '.cz-row', '.dash-empty'):
            self.assertNotIn(rule, css, f'{rule} outlived the page that drew it')

    def test_four_big_numbers(self):
        stats = re.search(r'<div class="stat-row row-4" id="h-stats".*?(?=<div class="lg-col")',
                          self.html, re.S).group(0)
        labels = re.findall(r'<div class="m-k">([^<]+)</div>', stats)
        self.assertEqual(['Recording now', 'Next recording', 'Needs attention', 'Disk free'], labels)

    def test_recording_now_counts_what_is_under_way_and_finishing_under_it(self):
        tile = re.search(r'id="h-num-recording".*?</div>\s*</div>', self.html, re.S).group(0)
        self.assertRegex(tile, r'class="m-v">3<')
        self.assertIn('3 finishing', tile)

    def test_the_next_recording_tile_opens_that_recording(self):
        tile = re.search(r'<div class="mtile[^>]*id="h-num-next"[^>]*>', self.html).group(0)
        self.assertIn(f'data-href="/recordings/{self.ids["SCHEDULED0"]}"', tile)

    def test_only_work_in_progress_is_on_the_recordings_card(self):
        """Home's round 2: the recordings card shows what is happening, never a finished, failed
        or cancelled recording."""
        card = _card(self.html, 'recordings')
        for status in ('IN_PROGRESS', 'PAUSED', 'RETRYING', 'CONCATENATING', 'ANALYZING', 'CONVERTING'):
            self.assertIn(f'id="card-{self.ids[status]}"', card, f'{status} is missing')
        for status in ('COMPLETED', 'FAILED', 'ABORTED'):
            self.assertNotIn(f'{status} show', card, f'a {status} recording is on Home')

    def test_each_status_sits_under_its_own_band(self):
        card = _card(self.html, 'recordings')
        bands = re.split(r'<div class="band">', card)
        now_band = next(b for b in bands if 'Recording now' in b[:80])
        finishing = next(b for b in bands if 'Finishing' in b[:80])
        for status in ('IN_PROGRESS', 'PAUSED', 'RETRYING'):
            self.assertIn(f'id="card-{self.ids[status]}"', now_band)
        for status in ('CONCATENATING', 'ANALYZING', 'CONVERTING'):
            self.assertIn(f'id="card-{self.ids[status]}"', finishing)

    def test_coming_up_lists_three_and_links_to_the_rest(self):
        card = _card(self.html, 'recordings')
        for n in range(3):
            self.assertIn(f'id="card-{self.ids[f"SCHEDULED{n}"]}"', card)
        self.assertNotIn(f'id="card-{self.ids["SCHEDULED3"]}"', card)
        self.assertRegex(card, r'class="fold-row more" href="/recordings"><b>1 more coming up</b>')
        self.assertRegex(card, r'<span class="band-name">Coming up</span><span class="band-n">4</span>')

    def test_the_live_numbers_are_server_rendered_not_left_as_dashes(self):
        """Only a capturing recording emits STATS_SNAPSHOT, so a paused or retrying row never
        gets an SSE patch - a '-' here would be permanent (dev/changelog/663)."""
        card = _card(self.html, 'recordings')
        for status in ('IN_PROGRESS', 'PAUSED', 'RETRYING'):
            rid = self.ids[status]
            for kind in ('elapsed', 'remaining', 'bytes'):
                cell = re.search(rf'id="{kind}-{rid}">([^<]*)<', card)
                self.assertIsNotNone(cell, f'{status} has no {kind} cell for SSE to write')
                self.assertNotEqual(cell.group(1), '-', f'{status} {kind} was left for JS')

    def test_each_row_is_badged_as_its_own_status(self):
        """The word every other surface uses for the status (dev/changelog/961)."""
        expect = {'IN_PROGRESS': 'Recording', 'PAUSED': 'Paused', 'RETRYING': 'Retrying',
                  'CONCATENATING': 'Joining', 'ANALYZING': 'Analyzing', 'CONVERTING': 'Converting',
                  'SCHEDULED0': 'Scheduled'}
        for key, label in expect.items():
            m = re.search(rf'id="badge-{self.ids[key]}">(?:<span class="pulse"></span>)?([^<]*)</span>',
                          self.html)
            self.assertIsNotNone(m, f'no badge for {key}')
            self.assertEqual(label, m.group(1).strip())

    def test_a_row_opens_its_recording_and_names_its_channel_as_a_link(self):
        rid = self.ids['IN_PROGRESS']
        row = re.search(rf'<div class="band-row h-row" id="card-{rid}"[^>]*>(.*?)<div class="row-acts">',
                        self.html, re.S)
        self.assertIsNotNone(row)
        self.assertIn(f'data-href="/recordings/{rid}"', row.group(0))
        self.assertRegex(row.group(1), r'<a class="row-link" href="/channels/\d+">Channel One</a> · Acct One')

    def test_watching_now_is_on_the_page_while_the_output_is_on(self):
        card = _card(self.html, 'watching')
        self.assertIsNotNone(card)
        self.assertIn('data-feed-sig="', card)
        self.assertIn('href="/iptv-output"', card)

    def test_the_account_row_carries_its_health_line_not_its_configuration(self):
        """dev/changelog/1063: Home carries what moves on its own; how an account is set up
        stays on /accounts."""
        card = _card(self.html, 'accounts')
        self.assertIn('Not tested yet', card)
        for label in ('In your groups', 'Recording in groups', 'Guide rows', 'With EPG'):
            self.assertNotIn(label, card)

    def test_the_account_row_names_its_channels_and_how_many_are_hidden(self):
        card = _card(self.html, 'accounts')
        self.assertIn('100 channels', card)
        self.assertIn('40 hidden.', card)
        self.assertRegex(card, r'\d+ of \d+ in use')

    def test_the_layout_is_drawn_before_any_script_runs(self):
        """design/standard.md 4.4: each device's order is drawn by the server, so no card moves
        or vanishes when util.js takes over (CLAUDE.md, initial state equals the settled one)."""
        style = re.search(r'<style id="h-layout-first">(.*?)</style>', self.html, re.S)
        self.assertIsNotNone(style)
        self.assertIn('@media (min-width: 961px)', style.group(1))
        self.assertIn('@media (max-width: 960px)', style.group(1))
        boot = json.loads(re.search(r'id="dash-layout">(.*?)</script>', self.html, re.S).group(1))
        self.assertEqual(list(HOME_SECTIONS), boot['sections'])
        self.assertEqual('home_layout', boot['key'])
        main = re.search(r'data-layout-col="main">(.*?)<div class="lg-col" data-layout-col="side">',
                         self.html, re.S).group(1)
        self.assertEqual(['watching', 'recordings', 'timeline'],
                         re.findall(r'<section class="card[^"]*" id="h-[a-z]+" data-section="([a-z]+)"', main))

    def test_the_timeline_reads_its_own_data(self):
        payload = json.loads(re.search(r'id="dash-timeline">(.*?)</script>', self.html, re.S).group(1))
        names = {r['name'] for r in payload['recordings']}
        self.assertIn('Booked 3', names, 'the timeline lost what Coming up folds away')
        for job in payload['jobs']:
            self.assertFalse(job['id'].startswith(('start_', 'active_')))


class FeedOffTests(unittest.TestCase):
    def test_no_watching_now_while_the_output_is_off(self):
        """Off, Watching now has no card and no place in Customize."""
        t = make_test_app()
        try:
            t.sandbox_config({'integrations': {'output_feed': {'enabled': False}}})
            html = t.app.test_client().get('/').get_data(as_text=True)
            self.assertIsNone(_card(html, 'watching'))
            boot = json.loads(re.search(r'id="dash-layout">(.*?)</script>', html, re.S).group(1))
            self.assertNotIn('watching', boot['sections'])
        finally:
            t.cleanup()


class NeedsAttentionTests(unittest.TestCase):
    """The big number counts the unread alerts the bell counts and the Readiness tasks not
    done, each opening its own page (mockup 92; design/standard.md 4.16)."""

    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _tile(self, ready):
        with mock.patch('app.readiness.nav_summary', return_value=ready):
            html = self.client.get('/').get_data(as_text=True)
        return re.search(r'<div class="mtile[^>]*id="h-num-attention".*?</div>\s*</div>', html, re.S).group(0)

    def test_it_counts_errors_and_warnings_but_never_info(self):
        from app.database import Alert
        with self.t.app.app_context():
            for sev in ('ERROR', 'WARN', 'INFO'):
                db.session.add(Alert(alert_type='T', severity=sev, title=f'{sev} one'))
            db.session.commit()
        tile = self._tile({'blocked': 1, 'degraded': 1})
        self.assertRegex(tile, r'class="m-v">4<')
        self.assertIn('<a class="h-mlink" href="/alerts">2 alerts</a>', tile)
        self.assertIn('<a class="h-mlink" href="/readiness">2 Readiness tasks</a>', tile)
        self.assertIn('data-href="/alerts"', tile)
        self.assertIn('mtile warn', tile)

    def test_nothing_to_count_reads_all_clear_and_opens_nothing(self):
        tile = self._tile({'blocked': 0, 'degraded': 0})
        self.assertRegex(tile, r'class="m-v">0<')
        self.assertIn('All clear', tile)
        self.assertNotIn('data-href', tile)


class CarriedLayoutTests(unittest.TestCase):
    """Home starts on mockup 92's order for everyone, with the cards a person had hidden on
    the Dashboard still hidden, until they arrange Home themselves (dev/changelog/1992)."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _store(self, key, value):
        from app.database import UserPref
        db.session.add(UserPref(key=key, value=value if isinstance(value, str) else json.dumps(value)))
        db.session.commit()

    def test_nothing_stored_is_nothing_carried(self):
        with self.t.app.app_context():
            self.assertIsNone(_carried_layout())

    def test_the_hidden_cards_carry_over_and_the_order_does_not(self):
        """A stored Dashboard order put the timeline first; Home's order is the mockup's."""
        with self.t.app.app_context():
            self._store(DASHBOARD_SECTIONS_PREF, {
                'order': ['timeline', 'viewers', 'live', 'upcoming', 'accounts', 'health'],
                'on': {'timeline': True, 'viewers': False, 'live': True, 'upcoming': False,
                       'accounts': True, 'health': False}})
            carried = _carried_layout()
        self.assertEqual(list(HOME_SECTIONS), carried['order'])
        self.assertEqual(['watching', 'health'], carried['hidden'])

    def test_recordings_is_hidden_only_when_both_its_sections_were(self):
        with self.t.app.app_context():
            self._store(DASHBOARD_SECTIONS_PREF, {'on': {'live': False, 'upcoming': True}})
            self.assertNotIn('recordings', _carried_layout()['hidden'])
        with self.t.app.app_context():
            from app.database import UserPref
            db.session.get(UserPref, DASHBOARD_SECTIONS_PREF).value = json.dumps(
                {'on': {'live': False, 'upcoming': False}})
            db.session.commit()
            self.assertIn('recordings', _carried_layout()['hidden'])

    def test_a_malformed_pref_counts_as_never_arranged(self):
        with self.t.app.app_context():
            self._store(DASHBOARD_SECTIONS_PREF, '{not json')
            self.assertIsNone(_carried_layout())

    def test_homes_own_layout_wins_and_each_device_keeps_its_own(self):
        with self.t.app.app_context():
            self._store(DASHBOARD_SECTIONS_PREF, {'on': {'timeline': False}})
            self._store(HOME_LAYOUT_PREF, {'order': ['stats', 'accounts', 'recordings'], 'hidden': [],
                                           'cols': {'accounts': 'main'}})
            layout = home_layout(list(HOME_SECTIONS))
        self.assertEqual([], layout['desk']['hidden'])
        self.assertEqual(['timeline'], layout['phone']['hidden'], 'the phone keeps the carried one')
        self.assertEqual('main', layout['at']['accounts'])
        # A card the stored order lacks goes back at its own place, as util.js puts it.
        self.assertEqual(['stats', 'watching', 'accounts', 'timeline', 'recordings', 'health'],
                         layout['desk']['order'])

    def test_a_hidden_card_is_hidden_in_the_first_paint(self):
        with self.t.app.app_context():
            self._store(DASHBOARD_SECTIONS_PREF, {'on': {'timeline': False}})
        html = self.t.app.test_client().get('/').get_data(as_text=True)
        style = re.search(r'<style id="h-layout-first">(.*?)</style>', html, re.S).group(1)
        self.assertRegex(style, r'\[data-section="timeline"\] \{ order: \d+; display: none; \}')


class ParkedRowTests(unittest.TestCase):
    def test_a_parked_post_processing_row_badges_as_waiting(self):
        """dev/changelog/961: one derivation in fmt_utils.rec_status_display, so the top bar's
        jobs list and the row's chip cannot disagree. A join is never parked, so it keeps
        reading Joining even with the column set."""
        t = make_test_app()
        try:
            now = datetime.utcnow()
            with t.app.app_context():
                ch = make_channel(make_account())
                parked = make_recording(status='ANALYZING', name='Parked', channel_id=ch.id,
                                        started_at=now - timedelta(minutes=10))
                joining = make_recording(status='CONCATENATING', name='Joining', channel_id=ch.id,
                                         started_at=now - timedelta(minutes=10))
                parked.postprocess_waiting_since = now
                joining.postprocess_waiting_since = now
                db.session.commit()
                ids = parked.id, joining.id
            html = t.app.test_client().get('/').get_data(as_text=True)
            for rid, word in zip(ids, ('Waiting', 'Joining')):
                m = re.search(rf'id="badge-{rid}">([^<]*)</span>', html)
                self.assertEqual(word, m.group(1).strip())
        finally:
            t.cleanup()

    def test_the_page_hands_its_javascript_the_same_label_table_it_rendered(self):
        """dashboard.js relabels a badge from an SSE frame's status through base.html's
        `rec-status-labels` table, never a second copy (dev/changelog/961, 1083)."""
        from app.fmt_utils import REC_STATUS_DISPLAY, REC_WAITING_LABEL
        t = make_test_app()
        try:
            html = t.app.test_client().get('/').get_data(as_text=True)
        finally:
            t.cleanup()
        vocab = json.loads(unescape(re.search(r'<meta name="rec-status-labels" content="([^"]*)"', html).group(1)))
        self.assertEqual({s: row[3] for s, row in REC_STATUS_DISPLAY.items()}, vocab['labels'])
        self.assertEqual(REC_WAITING_LABEL, vocab['waiting'])


class AccountRowWordsTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _row(self, **kw):
        with self.t.app.app_context():
            acc = make_account(name='Row Acct', **{k: v for k, v in kw.items() if k != 'status'})
            if 'status' in kw:
                acc.status = kw['status']
            db.session.commit()
            acct_id = acc.id
        html = self.t.app.test_client().get('/').get_data(as_text=True)
        m = re.search(rf'data-acct="{acct_id}".*?<div class="row-acts">', html, re.S)
        self.assertIsNotNone(m)
        return m.group(0)

    def test_auto_sync_off_says_off(self):
        """dev/docs/BUGS.md 2026-09-21: a bare "-" read as "nothing scheduled right now"."""
        self.assertIn('next <span class="text-faint">off</span>', self._row(sync_enabled=False))

    def test_a_syncing_account_says_running(self):
        self.assertIn('next <span class="text-muted">running</span>', self._row(status='SYNCING'))

    def test_the_last_error_is_on_the_row(self):
        self.assertIn('401 Unauthorized', self._row(last_error='401 Unauthorized'))


class TimelineCodeTests(unittest.TestCase):
    def test_the_timeline_bar_class_names_every_status_explicitly(self):
        """CLAUDE.md's states-are-enumerated rule (dev/changelog/663)."""
        with open('static/js/dashboard.js') as fh:
            src = fh.read()
        table = re.search(r'const TL_BAR_CLASS = \{(.*?)\};', src, re.S)
        self.assertIsNotNone(table)
        from app.database import (
            REC_STATUS_SCHEDULED, REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING,
            REC_STATUS_CONVERTING, WINDOW_OPEN_STATUSES,
        )
        for status in (*WINDOW_OPEN_STATUSES, REC_STATUS_SCHEDULED, REC_STATUS_CONCATENATING,
                       REC_STATUS_ANALYZING, REC_STATUS_CONVERTING):
            self.assertIn(f'{status}:', table.group(1))

    def test_the_tooltip_words_every_status_the_bars_draw(self):
        with open('static/js/dashboard.js') as fh:
            src = fh.read()
        keys = {name: set(re.findall(r'^\s+([A-Z_]+):', re.search(
            rf'const {name} = \{{(.*?)\}};', src, re.S).group(1), re.M))
            for name in ('TL_BAR_CLASS', 'TL_STATE_WORDS')}
        self.assertTrue(keys['TL_BAR_CLASS'])
        self.assertEqual(keys['TL_BAR_CLASS'], keys['TL_STATE_WORDS'])

    def test_a_phone_sheets_open_names_what_it_opens(self):
        """Open recording, Open the check, Open Jobs (mockup 92): every kind of bar that
        opens a sheet has its own label."""
        with open('static/js/dashboard.js') as fh:
            src = fh.read()
        kinds = set(re.findall(r'data-sheet="([a-z]+)"', src))
        labels = dict(re.findall(r"(\w+): '(Open [^']+)'", re.search(
            r'const TL_OPEN_LABEL = \{(.*?)\};', src, re.S).group(1)))
        self.assertEqual(kinds, {'rec', 'check', 'job'})
        self.assertEqual(set(labels), kinds)

    def test_the_clash_legend_and_the_clash_tooltip_describe_one_outcome(self):
        """A clashing job is deferred, not dropped (dev/changelog/941, 1084)."""
        with open('static/js/dashboard.js') as fh:
            src = fh.read()
        legend = re.search(r'<i class="jobclash"></i>([^<]+)</span>', src)
        self.assertIsNotNone(legend)
        self.assertIn('deferred', legend.group(1).lower())
        clash = re.search(r'function jobClash\(.*?\n\}', src, re.S)
        for sentence in re.findall(r'`(Will be [^`]*)`', clash.group(0)):
            self.assertIn('deferred', sentence.lower())


class TimeAxisScaleTests(unittest.TestCase):
    """The timeline's scale is READ from util.js, not copied: a second hand-typed copy
    diverges the first time either is tuned, invisibly on either page alone."""

    SCALE_CONSTANTS = ('PX_PER_MIN_DESKTOP', 'PX_PER_MIN_MOBILE', 'NOW_SCROLL_DIVISOR')

    def test_each_scale_constant_is_declared_exactly_once_in_the_tree(self):
        import glob
        for name in self.SCALE_CONSTANTS:
            sites = []
            for path in glob.glob('static/js/*.js'):
                with open(path) as fh:
                    if re.search(rf'^\s*(const|let|var)\s+{name}\s*=', fh.read(), re.M):
                        sites.append(path)
            self.assertEqual(sites, ['static/js/util.js'])

    def test_both_surfaces_read_the_shared_constants(self):
        for path in ('static/js/guide.js', 'static/js/dashboard.js'):
            with open(path) as fh:
                src = fh.read()
            self.assertIn('PX_PER_MIN_DESKTOP', src)
            self.assertIn('PX_PER_MIN_MOBILE', src)


class HiddenAttributeResetTests(unittest.TestCase):
    """`hidden` is a user-agent rule, so any author rule setting `display` beats it; the global
    reset carries !important, and no page keeps a local workaround (DESIGN.md 16.6)."""

    def test_the_global_reset_ships_and_carries_important(self):
        with open('static/css/style.css') as fh:
            css = fh.read()
        self.assertRegex(css, r'\[hidden\]\s*\{\s*display:\s*none\s*!important\s*;?\s*\}')

    def test_no_page_carries_its_own_hidden_workaround(self):
        import glob
        for path in glob.glob('static/css/*.css'):
            if path.endswith('style.css'):
                continue
            with open(path) as fh:
                self.assertNotIn('[hidden]', fh.read(), path)


if __name__ == '__main__':
    unittest.main()
