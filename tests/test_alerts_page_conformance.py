"""The Alerts page's Alerts tab against the design that produced it.

/alerts was converted onto the generic components in dev/changelog/446 and rebuilt from
mockup 106 in dev/changelog/2135 (design/standard.md 4.5 tabs, 4.6 big numbers, 4.8 and 4.9
the band list and its rows, 4.12 the list bar). Each case here is a decision a careless edit
would quietly undo:

  * The page is the first of three tabs (Alerts, Hidden, Notifications), each a link to its
    own address, and the header's one line is the count alone ("2 unread, 1 need you").
  * Severity is a chip in words leading the row, and an unread row's EDGE takes its color,
    never its background (DESIGN.md 3.4 rules status tints out app-wide).
  * Row actions live behind a kebab, and a row offers only the actions still open to it.
  * The title is the link to what the alert is about; no "Search ->" words under it.
  * The details start closed, but the bell's Show details (?open=<id>) opens its alert's.
  * Active alerts (still happening, cleared by the app) offer no Dismiss, asserted on the
    routes too (dev/changelog/932).

The page's JavaScript is static/js/alerts.js; an inline <script> here would mean it came back.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_alerts_page_conformance
"""
import os
import re
import unittest
from datetime import datetime, timedelta

from tests.support.app import make_test_app
from app import db
from app.database import Alert

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _div_at(html, start):
    """The full <div>...</div> beginning at `start`, matched by depth.

    A row contains nested divs and the markup after the last row is more divs, so
    "up to the next row opener" and "up to the next </div>" are both wrong - each
    one silently folds the card's own closing markup into the final row and makes
    every per-row assertion pass for the wrong reason.
    """
    depth = 0
    for m in re.finditer(r'<div\b|</div>', html[start:]):
        depth += 1 if m.group(0) == '<div' else -1
        if depth == 0:
            return html[start:start + m.end()]
    raise AssertionError('unbalanced <div> in the rendered page')


def _title(row):
    """An alert row's title: the link's words, or the plain span's."""
    return re.search(r'class="al-t"[^>]*>(.*?)</', row, re.S).group(1)


def _alert(**kw):
    kw.setdefault('alert_type', 'TEST')
    kw.setdefault('severity', 'ERROR')
    kw.setdefault('title', 'Something happened')
    kw.setdefault('created_at', datetime.utcnow())
    a = Alert(**kw)
    db.session.add(a)
    return a


class AlertsPageConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # One app and one render for the whole class: every case reads the markup and
        # none rewrites the state it was rendered from (dev/changelog/979).
        cls.t = make_test_app()
        cls.client = cls.t.app.test_client()
        with cls.t.app.app_context():
            crit = _alert(severity='CRIT', title='Capture died', source='capture',
                          body='a long traceback\nsecond line')
            _alert(severity='WARN', title='Stream stalled', read_at=datetime.utcnow())
            info = _alert(severity='INFO', title='Sync finished',
                          read_at=datetime.utcnow(), dismissed_at=datetime.utcnow())
            db.session.commit()
            cls.crit_id, cls.info_id = crit.id, info.id
        cls.html = cls.client.get('/alerts').get_data(as_text=True)
        # The dismissed alert is only on the page that asks for it, so the
        # "what can this row still do" cases read the include_dismissed view.
        cls.html_all = cls.client.get('/alerts?include_dismissed=1').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def _rows(self, html=None):
        """Each rendered alert row, as its own balanced chunk of markup."""
        html = self.html if html is None else html
        return [_div_at(html, m.start())
                for m in re.finditer(r'<div class="band-row al-row[^"]*"', html)]

    def _by_title(self, html=None):
        return {_title(r): r for r in self._rows(html)}

    def test_the_page_renders(self):
        self.assertEqual(self.client.get('/alerts').status_code, 200)

    def test_the_about_says_how_long_a_not_capturing_alert_waits(self):
        """Finding 27 of dev/docs/UX-first-time-user-2026-10.md: the alert stood about a
        minute after the stream returned on a page saying alerts clear themselves. The
        About text names the watchdog's own early-fail window, the key it clears on."""
        from app.config import load_config
        window = load_config()['watchdog']['early_fail_window_seconds']
        self.assertRegex(self.html, rf'has run for\s+{window} s\b')

    def test_page_has_exactly_one_h1_and_it_names_the_page(self):
        """DESIGN.md 3.10 - the page used to title itself with an h2."""
        h1s = re.findall(r'<h1[^>]*>(.*?)</h1>', self.html, re.S)
        self.assertEqual(len(h1s), 1)
        self.assertIn('Alerts', h1s[0])

    def test_three_tabs_each_a_link_to_its_own_address(self):
        """Alerts, Hidden (the old Ignored page) and Notifications are one page's tabs, each
        at the address it had, so an old bookmark lands on its tab (dev/changelog/2135)."""
        strip = re.search(r'<nav class="tabs" id="al-tabs"[^>]*>(.*?)</nav>', self.html, re.S).group(1)
        tabs = re.findall(r'<a class="tab( active)?" href="([^"]+)"[^>]*>\s*(\w+)', strip)
        self.assertEqual([(t[1], t[2]) for t in tabs],
                         [('/alerts', 'Alerts'), ('/alerts/ignored', 'Hidden'),
                          ('/settings/notifications', 'Notifications')])
        self.assertEqual([t[2] for t in tabs if t[0]], ['Alerts'])

    def test_the_header_line_is_the_count_alone(self):
        """Mockup 106: the line under the title is the count, "4 unread,
        3 need you" - need you being the bell's count, which never includes INFO."""
        self.assertRegex(self.html, r'<p class="page-lede"><span id="al-unread">1 unread, 1 need you</span>')

    def test_the_lists_are_band_list_cards(self):
        """A card a section (Active, Cleared recently, Past), a row an alert. The seeded alerts
        are one-time types, so they render in the Past card (dev/changelog/932)."""
        self.assertRegex(self.html, r'<section class="card band-list al-card" id="al-card-past" data-section="past">')
        self.assertIn('<div id="alerts-past">', self.html)
        self.assertNotIn('id="al-card-active"', self.html)

    def test_four_big_numbers_and_hidden_opens_its_tab(self):
        tiles = re.search(r'<div id="al-tiles">(.*?)<div id="al-live"', self.html, re.S).group(1)
        self.assertEqual(re.findall(r'<div class="m-k">([^<]+)</div>', tiles),
                         ['Unread', 'Active', 'Cleared recently', 'Hidden'])
        self.assertIn('data-href="/alerts/ignored"', tiles)

    def test_severity_is_a_chip_in_words(self):
        """Severity in words (mockup 106): the chip the bell draws, from
        alerts.SEVERITY_CHIPS, never the old upper-case `.alert-severity` code."""
        by = self._by_title()
        self.assertIn('<span class="badge b-fail">Critical</span>', by['Capture died'])
        self.assertIn('<span class="badge b-warn">Warning</span>', by['Stream stalled'])
        self.assertNotIn('alert-severity', ''.join(self._rows()))

    def test_severity_is_a_row_edge_not_a_row_tint(self):
        """DESIGN.md 3.4: a status renders as a chip plus optionally the row's left edge -
        never a row tint. An unread row draws a 3px `::before` bar in its severity's color;
        the row element itself never carries a per-severity background."""
        with open(os.path.join(REPO, 'static/css/style.css'), encoding='utf-8') as fh:
            css = fh.read()
        for tone in ('al-bad', 'al-warn'):
            self.assertRegex(css, rf'\.band-row\.al-row\.unread\.{tone}::before\s*{{[^}}]*background')
        self.assertIsNone(re.search(r'\.al-row\.unread\.al-\w+\s*{[^}]*background', css))
        self.assertIn('al-bad unread', self._by_title()['Capture died'].split('>')[0])

    def test_row_actions_are_behind_a_kebab(self):
        """DESIGN.md 3.6. Every row gets exactly one menu, and the actions are inside it."""
        rows = self._rows(self.html_all)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row.count('data-menu'), 1)
            self.assertEqual(row.count('<div class="menu">'), 1)
            for act in re.findall(r'data-act="(read|dismiss|hide)"', row):
                self.assertLess(row.index('<div class="menu">'), row.index(f'data-act="{act}"'), act)

    def test_a_row_offers_only_the_actions_still_open_to_it(self):
        """Read and dismissed are separate states. An already-read alert must not offer Mark
        read, and a dismissed one must not offer Dismiss or Hide."""
        by = self._by_title(self.html_all)
        unread = by['Capture died']
        self.assertIn('data-act="read"', unread)
        self.assertIn('data-act="dismiss"', unread)
        self.assertIn('data-act="hide"', unread)

        read_only = by['Stream stalled']
        self.assertNotIn('data-act="read"', read_only)
        self.assertIn('data-act="dismiss"', read_only)
        self.assertIn('data-act="hide"', read_only)

        gone = by['Sync finished']
        self.assertNotIn('data-act="read"', gone)
        self.assertNotIn('data-act="dismiss"', gone)
        self.assertNotIn('data-act="hide"', gone)

    def test_hide_is_named_hide_never_ignore(self):
        """Mockup 106: "Hide", never "Stop" or "Ignore", in every word the user reads."""
        self.assertIn('Hide alerts like this...', self.html)
        self.assertNotRegex(self.html, r'>[^<]*\bIgnore')

    def test_unread_is_a_class_on_the_row_the_edge_rules_key_off(self):
        by = self._by_title()
        self.assertIn(' unread', by['Capture died'].split('>')[0])
        self.assertNotIn('unread', by['Stream stalled'].split('>')[0])

    def test_the_alert_body_is_a_disclosure_and_starts_closed(self):
        """The body is a raw multi-line string, behind a toggle rather than clipped; `hidden`
        works because the global reset carries [hidden] (DESIGN.md 16.6). The source moved into
        the details with it."""
        row = self._by_title()['Capture died']
        self.assertIn('data-act="detail"', row)
        self.assertIn('<div class="al-detail" hidden>', row)
        self.assertIn('Source: <code>capture</code>', row)
        # An alert with neither a body nor a source gets no toggle at all.
        self.assertNotIn('data-act="detail"', self._by_title()['Stream stalled'])

    def test_show_details_opens_its_alerts_details(self):
        """The bell's Show details is /alerts?open=<id>#alert-<id>: that alert's details start
        open, every other row's closed."""
        html = self.client.get(f'/alerts?open={self.crit_id}').get_data(as_text=True)
        row = self._by_title(html)['Capture died']
        self.assertIn('<div class="al-detail">', row)
        self.assertIn('aria-expanded="true">Hide details', row)

    def test_show_details_of_a_dismissed_alert_brings_the_dismissed_ones(self):
        html = self.client.get(f'/alerts?open={self.info_id}').get_data(as_text=True)
        self.assertIn(f'id="alert-{self.info_id}"', html)

    def test_the_page_script_is_a_file_not_an_inline_block(self):
        body = self.html.split('{% block content %}')[-1]
        self.assertIn('js/alerts.js', body)
        self.assertIn('js/filter-bar.js', body)
        self.assertNotIn('function markRead', body)
        self.assertNotIn('function dismissAll', body)

    def test_the_list_bar_is_the_shared_one(self):
        """A search and + Filter (Severity, Kind, Status), filter-bar.js's own (4.12)."""
        bar = re.search(r'<div class="toolbar list-bar" id="al-bar"[^>]*>', self.html).group(0)
        self.assertNotIn('hidden', bar)
        self.assertIn('id="al-q"', self.html)
        self.assertRegex(self.html, r'<button type="button" class="chip chip-add" data-menu>')

    def test_dismissed_alerts_are_hidden_by_default_and_reachable(self):
        self.assertNotIn('Sync finished', self.html)
        self.assertIn('Sync finished', self.html_all)
        self.assertIn('include_dismissed=1', self.html)

    def test_the_empty_state_is_the_shared_component(self):
        """DESIGN.md 3.14 - the page had its own `.alerts-empty` variant."""
        empty = make_test_app()
        try:
            html = empty.client.get('/alerts').get_data(as_text=True)
        finally:
            empty.cleanup()
        self.assertIn('<div class="empty-state">', html)
        self.assertRegex(html, r'id="al-bar" hidden')
        self.assertNotIn('class="mtile', html.split('id="al-tiles"')[1].split('id="al-live"')[0])

    def test_no_em_dash_in_the_template_or_its_script(self):
        """CLAUDE.md: no em dashes in anything this project outputs."""
        for path in ('templates/alerts.html', 'templates/_alerts_parts.html', 'static/js/alerts.js'):
            with open(os.path.join(REPO, path), encoding='utf-8') as fh:
                self.assertNotIn('\u2014', fh.read(), path)


class AlertsPageStaleCountTests(unittest.TestCase):
    """The header count is the server's own number, not a hardcoded one - the
    JS re-reads it after every action, so it has to be addressable."""

    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def test_unread_count_is_rendered_and_addressable(self):
        with self.t.app.app_context():
            _alert(title='one')
            _alert(title='two')
            _alert(title='three', read_at=datetime.utcnow() - timedelta(minutes=1))
            db.session.commit()
        html = self.client.get('/alerts').get_data(as_text=True)
        self.assertRegex(html, r'id="al-unread"[^>]*>\s*2 unread')


class AlertsActivePastSplitTests(unittest.TestCase):
    """The page's two cards (dev/changelog/932).

    "Active alerts" holds problems that are STILL TRUE - limited to the types the app
    dismisses by itself, because the card offers no Dismiss and a row nothing could ever
    clear would be stuck in it. "Past alerts" holds everything else. The governing
    constraint, recorded at dev/changelog/932: "if something is going to be called `Active
    Alerts` or even `Still Happening` then it needs to be limited to items that will clear
    automatically."

    The no-Dismiss half is asserted on the ROUTES as well as the markup. A hidden menu item
    is presentation, and CLAUDE.md's "enforcement lives server-side" rule exists because a
    stale page, a replayed request or a bulk action walks straight around presentation.
    """

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _seed(self):
        """One of each: a standing problem the app clears itself, and a one-time failure."""
        with self.t.app.app_context():
            active = _alert(alert_type='STORAGE_PATH_UNUSABLE', severity='ERROR',
                            title='DVR output directory is unusable', source='/dvr')
            past = _alert(alert_type='CONCATENATION_FAILED', severity='ERROR',
                          title='Concatenation failed', source='concatenator')
            db.session.commit()
            return active.id, past.id

    def _card(self, html, which):
        m = re.search(rf'<section class="[^"]*" id="al-card-{which}"', html)
        if not m:
            return None
        return html[m.start():html.index('</section>', m.start())]

    def _titles(self, card):
        return re.findall(r'class="al-t"[^>]*>(.*?)</', card or '', re.S)

    def test_a_still_true_problem_is_active_and_a_one_time_failure_is_past(self):
        self._seed()
        html = self.client.get('/alerts').get_data(as_text=True)
        self.assertEqual(self._titles(self._card(html, 'active')),
                         ['DVR output directory is unusable'])
        self.assertEqual(self._titles(self._card(html, 'past')), ['Concatenation failed'])

    def test_an_active_row_offers_no_dismiss_and_says_why(self):
        self._seed()
        html = self.client.get('/alerts').get_data(as_text=True)
        card = self._card(html, 'active')
        self.assertNotIn('data-act="dismiss"', card)
        self.assertIn('Clears itself once fixed', card)
        # Mark read and Hide are untouched: neither one claims the problem is over.
        self.assertIn('data-act="read"', card)
        self.assertIn('data-act="hide"', card)

    def test_a_past_row_still_offers_dismiss(self):
        self._seed()
        card = self._card(self.client.get('/alerts').get_data(as_text=True), 'past')
        self.assertIn('data-act="dismiss"', card)

    def test_a_dismissed_self_clearing_alert_is_past_not_active(self):
        """Dismissed means the row is no longer describing a live condition, so it is
        history - and a card with no Dismiss is no place for a row already dismissed."""
        with self.t.app.app_context():
            now = datetime.utcnow()
            _alert(alert_type='STORAGE_PATH_UNUSABLE', severity='ERROR',
                   title='an old storage problem', source='/dvr-old',
                   read_at=now, dismissed_at=now)
            db.session.commit()
        html = self.client.get('/alerts?include_dismissed=1').get_data(as_text=True)
        self.assertIsNone(self._card(html, 'active'))
        self.assertEqual(self._titles(self._card(html, 'past')), ['an old storage problem'])

    def test_the_dismiss_route_refuses_an_active_alert(self):
        active_id, _ = self._seed()
        resp = self.client.post(f'/api/alerts/{active_id}/dismiss')
        self.assertEqual(resp.status_code, 409)
        self.assertIn('still happening', resp.get_json()['error'])
        with self.t.app.app_context():
            self.assertIsNone(db.session.get(Alert, active_id).dismissed_at)

    def test_the_dismiss_route_still_dismisses_a_past_alert(self):
        _, past_id = self._seed()
        resp = self.client.post(f'/api/alerts/{past_id}/dismiss')
        self.assertEqual(resp.status_code, 200)
        with self.t.app.app_context():
            self.assertIsNotNone(db.session.get(Alert, past_id).dismissed_at)

    def test_dismiss_all_read_leaves_a_read_active_alert_standing(self):
        """The bulk path is the easiest route to hiding every standing problem at once, so
        it is excluded in the UPDATE rather than only in the row markup."""
        with self.t.app.app_context():
            now = datetime.utcnow()
            active = _alert(alert_type='STORAGE_PATH_UNUSABLE', severity='ERROR',
                            title='DVR output directory is unusable', source='/dvr',
                            read_at=now)
            past = _alert(alert_type='CONCATENATION_FAILED', severity='ERROR',
                          title='Concatenation failed', source='concatenator', read_at=now)
            db.session.commit()
            active_id, past_id = active.id, past.id
        self.assertEqual(self.client.post('/api/alerts/dismiss_all').status_code, 200)
        with self.t.app.app_context():
            self.assertIsNone(db.session.get(Alert, active_id).dismissed_at,
                              'a problem that is still happening was dismissed in bulk')
            self.assertIsNotNone(db.session.get(Alert, past_id).dismissed_at)

    def test_the_json_list_says_which_rows_are_still_happening(self):
        self._seed()
        by_title = {a['title']: a for a in self.client.get('/api/alerts').get_json()}
        active = by_title['DVR output directory is unusable']
        past = by_title['Concatenation failed']
        self.assertTrue(active['self_clearing'])
        self.assertTrue(active['is_active_problem'])
        # Typed deliberately without a clearing path: nothing re-runs a concatenation that
        # found nothing, so it is Past by nature (dev/changelog/930).
        self.assertFalse(past['self_clearing'])
        self.assertFalse(past['is_active_problem'])

    def test_the_about_explains_the_cards(self):
        html = self.client.get('/alerts').get_data(as_text=True)
        self.assertIn('Active alerts are problems that are still happening', html)
        self.assertIn('so it has no Dismiss', html)
        self.assertIn('Past alerts stay until you dismiss them', html)

    def test_the_empty_state_still_appears_when_neither_card_has_rows(self):
        html = self.client.get('/alerts').get_data(as_text=True)
        self.assertIn('<div class="empty-state">', html)
        self.assertIsNone(self._card(html, 'active'))
        self.assertIsNone(self._card(html, 'past'))


class AlertsChannelLifecycleLinkTests(unittest.TestCase):
    """SYNC_CHANNELS_NEW / SYNC_CHANNELS_MISSING deep-link into the channel search's
    `other` filter, pre-filtered to the account they're about (dev/changelog/479). A
    synthetic alert row is enough: triggering a real provider sync is out of scope for a
    page-conformance test."""

    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def test_new_and_missing_alerts_link_to_their_filtered_view(self):
        with self.t.app.app_context():
            from tests.support import seed
            acct = seed.make_account(name='Gamma')
            _alert(alert_type='SYNC_CHANNELS_NEW', title='Gamma: 3 new channel(s)',
                  source=f'account:{acct.id}:channels-new')
            _alert(alert_type='SYNC_CHANNELS_MISSING', title='Gamma: 2 channel(s) missing',
                  source=f'account:{acct.id}:channels-missing')
            db.session.commit()
            acct_id = acct.id
        html = self.client.get('/alerts').get_data(as_text=True)
        # The title is the link: no "Search ->" words under it (mockup 106, round 1).
        self.assertIn(f'<a class="al-t" href="/channels?f.other=new&amp;f.acct={acct_id}">', html)
        self.assertIn(f'<a class="al-t" href="/channels?f.other=removed&amp;f.acct={acct_id}">', html)
        self.assertNotIn('data-icon="forward"', html.split('id="al-live"')[1])

    def test_an_alert_with_no_recognizable_source_gets_no_link(self):
        """A malformed or missing `source` must not crash the page - it just gets no
        deep link, the same as any other alert type."""
        with self.t.app.app_context():
            _alert(alert_type='SYNC_CHANNELS_NEW', title='no source at all')
            _alert(alert_type='SYNC_CHANNELS_NEW', title='malformed source',
                  source='not-the-expected-shape')
            db.session.commit()
        html = self.client.get('/alerts').get_data(as_text=True)
        self.assertEqual(html.count('<a class="al-t"'), 0)
        self.assertEqual(html.count('<span class="al-t">'), 2)
