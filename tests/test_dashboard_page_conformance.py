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

from app import account_stats, db
from app.database import (Account, AccountStatDay, AccountStatState, ChannelTest,
                          FEED_PLAY_ENDED, OutputFeedPlay)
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

    def test_the_status_chip_is_hidden_until_the_updates_stop(self):
        """The Live chip read Live whenever the page was fine, on an app full of live TV. The
        chip now renders hidden and dashboard.js shows it only after the stream has been down a
        few seconds (dev/changelog/2173); what the page says about it must match."""
        tag = re.search(r'<span[^>]*id="sse-status"[^>]*>', self.html).group(0)
        self.assertIn(' hidden', tag)
        self.assertNotIn('Live chip', self.html)
        self.assertIn("Reconnecting chip appears in the page's header", self.html)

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
        for label in ('In your merged channels', 'Recording in merged channels', 'Guide rows', 'With EPG'):
            self.assertNotIn(label, card)

    def test_the_account_row_names_its_channels_and_how_many_are_hidden(self):
        card = _card(self.html, 'accounts')
        self.assertIn('100 channels', card)
        self.assertIn('40 hidden by your hide rules.', card)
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
        self.assertEqual(['watching', 'recordings', 'chart', 'health', 'timeline'],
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
        self.assertEqual(['stats', 'watching', 'accounts', 'chart', 'health', 'timeline',
                          'recordings'], layout['desk']['order'])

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
        self.assertEqual({s: row[2] for s, row in REC_STATUS_DISPLAY.items()}, vocab['labels'])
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


class ChartCardTests(unittest.TestCase):
    """The last 14 days (mockup 92, dev/changelog/1994): every account together, a column a
    day, read from the account stats ledger as it stands."""

    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': False}}})
        with self.t.app.app_context():
            self.account_ids = [make_account(name='Chart A').id, make_account(name='Chart B').id]
            db.session.commit()

    def tearDown(self):
        account_stats.reset_for_tests()
        self.t.cleanup()

    def _day(self, account, days_ago, **values):
        with self.t.app.app_context():
            day = (account_stats.today_local() - timedelta(days=days_ago)).isoformat()
            db.session.add(AccountStatDay(account_id=self.account_ids[account], day=day, **values))
            db.session.commit()

    def _page(self):
        return self.client.get('/').get_data(as_text=True)

    def _row(self, card, key):
        m = re.search(rf'<div class="h-crow" data-row="{key}">.*?(?=<div class="h-crow)', card, re.S)
        return m.group(0) if m else None

    def test_it_sits_in_the_main_column_and_customize_names_it(self):
        """The last 14 days is in the main column, after Recordings (dev/changelog/2173)."""
        html = self._page()
        side = html.split('<div class="lg-col" data-layout-col="side">', 1)[1]
        self.assertNotIn('id="h-chart"', side)
        main = html.split('<div class="lg-col" data-layout-col="main">', 1)[1].split(
            '<div class="lg-col" data-layout-col="side">', 1)[0]
        self.assertIn('id="h-chart"', main)
        boot = json.loads(re.search(r'id="dash-layout">(.*?)</script>', html, re.S).group(1))
        self.assertEqual('main', boot['cols']['chart'])
        self.assertEqual('The last 14 days', boot['names']['chart'])
        self.assertIn('js/account-stats.js', html, 'the columns have no tooltip without it')

    def test_each_total_adds_every_account_over_14_days(self):
        self._day(0, 0, capture_seconds=3600, recordings=1, stalls=2, checks_passed=5)
        self._day(1, 13, capture_seconds=1800, recordings=2, stalls=1, checks_failed=3)
        self._day(0, 14, capture_seconds=36000, recordings=40, stalls=40, checks_passed=400,
                  checks_failed=400)
        card = _card(self._page(), 'chart')
        self.assertIn('>1.5 h · 3 recordings<', self._row(card, 'recorded'))
        self.assertIn('>5 worked · 3 failed<', self._row(card, 'checks'))
        self.assertIn('>3 stalls<', self._row(card, 'stalls'))

    def test_every_row_draws_14_days_and_one_axis_counts_back_from_today(self):
        self._day(0, 0, checks_passed=1)
        card = _card(self._page(), 'chart')
        for key in ('recorded', 'checks', 'stalls'):
            row = self._row(card, key)
            self.assertEqual(14, row.count('class="acst-col"'), f'{key} lost a day')
            self.assertNotIn('acst-axis', row, 'each row carried its own day axis')
        self.assertIn('<i class="zero"></i>', self._row(card, 'stalls'),
                      'a number that was zero all along is stubs, not an empty box')
        self.assertEqual(1, card.count('acst-axis'))
        axis = re.search(r'<div class="acst-axis">(.*?)</div>', card, re.S).group(1)
        spans = re.findall(r'<span>([^<]*)</span>', axis)
        self.assertEqual(14, len(spans))
        self.assertEqual('Today', spans[-1])
        self.assertEqual([False, True] * 7, [bool(s) for s in spans])

    def test_a_days_tooltip_names_today_and_its_recordings(self):
        self._day(0, 0, capture_seconds=3600, recordings=2)
        row = self._row(_card(self._page(), 'chart'), 'recorded')
        tips = json.loads(unescape(re.search(r'data-tips="([^"]*)"', row).group(1)))
        self.assertEqual('Today', tips[-1]['title'])
        self.assertEqual('2 recordings', tips[-1]['rows'][0]['detail'])

    def test_the_output_row_follows_the_output_and_its_history(self):
        self._day(0, 0, checks_passed=1)
        self.assertNotIn('data-row="watched"', _card(self._page(), 'chart'))
        self._day(1, 3, output_seconds=7200)
        self.assertIn('>2.0 h<', self._row(_card(self._page(), 'chart'), 'watched'),
                      'time already on the ledger stays after the output is turned off')

    def test_the_output_row_is_there_while_the_output_is_on(self):
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        self._day(0, 0, checks_passed=1)
        self.assertIn('data-row="watched"', _card(self._page(), 'chart'))

    def test_nothing_at_all_says_so_instead_of_flat_rows(self):
        card = _card(self._page(), 'chart')
        self.assertIn('Nothing counted in the last 14 days yet', card)
        self.assertNotIn('h-crow', card)

    def test_home_never_folds_the_ledger(self):
        """A fold commits, and Home is the landing page (dev/changelog/1063): a finished test
        the ledger has not read stays unread."""
        with self.t.app.app_context():
            ch = make_channel(db.session.get(Account, self.account_ids[0]))
            now = datetime.utcnow()
            db.session.add(ChannelTest(channel_id=ch.id, status='COMPLETED',
                                       test_started_at=now, test_ended_at=now))
            db.session.commit()
        self._page()
        with self.t.app.app_context():
            self.assertEqual(0, AccountStatDay.query.count())
            self.assertEqual(1, account_stats.pending_rows())

    def test_a_recount_under_way_is_said_on_the_card(self):
        with self.t.app.app_context():
            db.session.add(AccountStatState(id=1, segment_watermark=0, test_watermark=0,
                                            event_watermark=0, play_watermark=0, tz_name='UTC',
                                            rebuild_started_at=datetime.utcnow()))
            db.session.commit()
        self.assertIn('These numbers are being recounted', _card(self._page(), 'chart'))

    def test_a_failed_catch_up_is_said_on_the_card(self):
        with mock.patch.dict(account_stats._catch_up, {'error': 'disk full'}):
            card = _card(self._page(), 'chart')
        self.assertRegex(card, r'<div class="notice notice-warn">[^<]*failed \(disk full\)')

    def test_a_failed_hourly_fold_is_said_on_the_card_until_one_works(self):
        """The routine fold is inline, and a failure there was only a log line while Home
        went on showing old numbers."""
        with self.t.app.app_context():
            now = datetime.utcnow()
            db.session.add(OutputFeedPlay(kind=FEED_PLAY_ENDED, at=now, first_at=now, feed_id=1))
            db.session.commit()
            with mock.patch.object(account_stats, '_fold_all', side_effect=OSError('no room')):
                with self.assertRaises(OSError):
                    account_stats.ensure_fresh(self.t.app)
        self.assertIn('failed (no room)', _card(self._page(), 'chart'))
        with self.t.app.app_context():
            self.assertIsNone(account_stats.ensure_fresh(self.t.app))
        self.assertNotIn('no room', _card(self._page(), 'chart'))

    def test_a_new_timezone_is_said_before_the_recount_starts(self):
        with self.t.app.app_context():
            db.session.add(AccountStatState(id=1, segment_watermark=0, test_watermark=0,
                                            event_watermark=0, play_watermark=0,
                                            tz_name='Pacific/Chatham'))
            db.session.commit()
        self.assertIn('The display timezone changed', _card(self._page(), 'chart'))


class ChartAxisCssTests(unittest.TestCase):
    def test_a_day_label_wider_than_its_column_stays_centered(self):
        """dev/docs/BUGS.md 2026-12-11: text-align centers only text that fits its box, so a
        label wider than its column sat between two columns. jsdom computes no layout, so the
        rule itself is what is checked."""
        with open('static/css/style.css') as fh:
            rule = re.search(r'^\.acst-axis span \{([^}]*)\}', fh.read(), re.M).group(1)
        self.assertIn('display: flex', rule)
        self.assertIn('justify-content: center', rule)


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
