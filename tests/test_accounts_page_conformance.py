"""Both Accounts surfaces and their JSON API against DESIGN.md section 17.

Chunk 5b of the fableUI rollout. Part 1 (dev/changelog/455) added `/accounts/<id>` - a page
that did not exist before - and the JSON API behind it; part 2 (dev/changelog/456) converted
`/accounts` to list rows and deleted what the account page replaced. Each case here is a
decision from section 17 that a careless edit would quietly undo:

  * **The status-dependent primary action is rendered ONCE**, in the page header
    (design/standard.md 4.1, dev/changelog/2075). The phone's sticky bottom bar that carried a
    second copy is gone: the header is at the top of every tab.
  * **The primary is enumerated per status** (17.3) - Sync now / Retry sync / Cancel sync /
    Sync for the first time - never a generic "Sync", and an unhandled status is loud
    rather than silently rendering the OK branch.
  * **The provider's error text must stay reachable** (17.6). It came OFF the list row in
    this redesign, so this page is the only place it appears; a banner that stopped
    rendering it would delete the answer to "why did this fail" rather than relocate it.
  * **An account's own URLs are masked in full** (17.4, DESIGN-secrets.md 4.2) - the path
    may BE the credential - and the stored password is never served back out, by any
    surface, in any form.
  * **An empty section still renders inside its own card, head and all** (17.3). A bare
    empty state where a card should be leaves the section unlabelled.
  * **An inherited setting is sent as no value**, so the Settings tab can tell a per-account
    override from the app default and mark the one that differs (dev/changelog/2075).
  * **No action is silently dropped by the redesign** (17.6). This replaces the check
    dev/mockups/build31.py ran while the design was being drawn.
  * **The list row's subtractions stay subtracted** (17.1, 17.5): no provider error text
    (not even inside a tooltip attribute), no inline sync table, no tooltip on a badge. A
    subtraction has no visible symptom when it silently comes back, which is exactly why it
    needs a test. The sparkline is the one deliberate exception (17.5 item 6, corrected
    2026-08-13, dev/changelog/616): its bars carry a `[data-tip]` with per-sync counts, kept
    out of row-navigation the same way `/recordings`' `NO_NAV` excludes tooltip targets.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_accounts_page_conformance
"""
import colorsys
import itertools
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy.exc import OperationalError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.database import Account, AccountSyncLog, XtreamAccount  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The password only ever exists in the DB. If this string appears in any response body the
# account page or its API has started handing a provider credential back out.
SECRET_PASSWORD = 'pw-must-never-be-served'


def _account(name, status='OK', **kw):
    """seed.make_account() hardcodes status and both URLs, and every case here is about
    one of those - so they are set on the way back rather than passed in."""
    overrides = {k: kw.pop(k) for k in ('m3u_url', 'epg_url') if k in kw}
    acc = seed.make_account(name=name, **kw)
    acc.status = status
    for key, value in overrides.items():
        setattr(acc, key, value)
    db.session.flush()
    return acc


def _cats_json(cats):
    if cats is None:
        return None
    return json.dumps([{'name': n, 'channels': c} for n, c in cats])


def _sync_log(account, *, status='SUCCESS', minutes_ago=60, channels=100, epg=1000,
              error=None, seconds=30, added=None, removed=None, malformed=None,
              duplicate=None, cats_added=None, cats_removed=None):
    """cats_added / cats_removed: [(name, channels), ...], or None for "not tracked"."""
    started = datetime.utcnow() - timedelta(minutes=minutes_ago)
    log = AccountSyncLog(
        account_id=account.id, started_at=started,
        completed_at=started + timedelta(seconds=seconds) if seconds is not None else None,
        status=status, channels_synced=channels, epg_entries_synced=epg,
        error_message=error, channels_added=added, channels_removed=removed,
        skipped_malformed_urls=malformed, skipped_duplicate_stream_ids=duplicate,
        categories_added=_cats_json(cats_added), categories_removed=_cats_json(cats_removed))
    db.session.add(log)
    db.session.flush()
    return log


class AccountPageTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _get(self, account):
        res = self.client.get(f'/accounts/{account.id}')
        self.assertEqual(res.status_code, 200)
        return res.get_data(as_text=True)

    @staticmethod
    def _card(html, card_id):
        """One card of the page, from its id to the end of its section (dev/changelog/2075:
        the page's cards are on five tabs, and only Overview's carry data-section)."""
        start = html.index(f'id="{card_id}"')
        return html[start:html.index('</section>', start)]

    @staticmethod
    def _srow(details_html, label):
        """The single .srow div for a given label. A plain string split on the label is
        unreliable here - several rows' data-tip text starts by repeating its own label."""
        m = re.search(r'<div class="srow[^"]*"><span class="sk">' + re.escape(label)
                      + r'</span>.*?</div>', details_html, re.S)
        return m.group(0) if m else ''

    def test_the_epg_sources_table_turns_to_cards_in_a_narrow_column(self):
        """dev/docs/BUGS.md 2026-11-24 @ 08:50 PM. The Sources card's seven columns need about
        820px and the card column is 619px at 961px, so the table scrolled sideways. The width
        is the browser suite's 961px check; this holds the opt-in that answers it."""
        acc = _account('Sources', 'OK')
        from tests.support.seed import make_epg_source
        make_epg_source(acc)
        db.session.commit()
        html = self._get(acc)
        table = re.search(r'id="acct-sources-body">.*?<table class="([^"]*)"',
                          html, re.S)
        self.assertIsNotNone(table)
        self.assertIn('cards-under-900', table.group(1).split())

    # ── The primary action: one copy, in the header, named per status ────────

    def test_status_action_is_rendered_once_in_the_header(self):
        """dev/changelog/2075: the header carries the primary, and the phone's sticky bar
        that repeated it is gone."""
        for status, label in (('OK', 'Sync now'), ('ERROR', 'Retry sync'),
                              ('SYNCING', 'Cancel sync'), ('UNSYNCED', 'Sync for the first time')):
            with self.subTest(status=status):
                acc = _account(f'Acct {status}', status)
                db.session.commit()
                html = self._get(acc)
                self.assertEqual(html.count(f'{label}</button>'), 1,
                                 f'{status}: the primary action must appear exactly once')
                head = html[html.index('class="page-head'):html.index('id="acct-tabs"')]
                self.assertIn(f'{label}</button>', head)
                self.assertNotIn('acct-stickybar', html)

    def test_primary_action_is_enumerated_never_generic(self):
        """17.3: each status names its own action, and no other status's."""
        cases = {
            'OK': ('Sync now', ['Retry sync', 'Cancel sync', 'Sync for the first time']),
            'ERROR': ('Retry sync', ['Cancel sync', 'Sync for the first time']),
            'SYNCING': ('Cancel sync', ['Retry sync', 'Sync for the first time']),
            'UNSYNCED': ('Sync for the first time', ['Retry sync', 'Cancel sync']),
        }
        for status, (expected, forbidden) in cases.items():
            with self.subTest(status=status):
                acc = _account(f'Enum {status}', status)
                db.session.commit()
                html = self._get(acc)
                self.assertIn(expected, html)
                for other in forbidden:
                    self.assertNotIn(f'{other}</button>', html,
                                     f'{status} must not offer {other}')

    def test_unknown_status_is_loud_rather_than_rendering_the_ok_branch(self):
        """A status nobody enumerated must not silently land in the OK branch and offer
        "Sync now" - the trailing branch says the page does not know what it is looking
        at, per CLAUDE.md's enumerated-status rule."""
        acc = _account('Weird', 'TELEPORTING')
        db.session.commit()
        html = self._get(acc)
        self.assertNotIn('Sync now</button>', html)
        self.assertIn('TELEPORTING', html)

    # ── Banners ─────────────────────────────────────────────────────────────

    def test_failed_sync_banner_carries_the_providers_own_error_text(self):
        """17.6: the error came off the list row, so this page is the only place it
        appears. Losing it here deletes the answer to "why did this fail"."""
        acc = _account('Broken', 'ERROR',
                                last_error='provider returned 403 Forbidden')
        _sync_log(acc, status='SUCCESS', minutes_ago=600)
        db.session.commit()
        html = self._get(acc)
        self.assertIn('provider returned 403 Forbidden', html)
        self.assertIn('The last sync failed', html)

    def test_no_error_banner_on_a_healthy_account(self):
        acc = _account('Fine', 'OK', last_error='stale text')
        db.session.commit()
        self.assertNotIn('The last sync failed', self._get(acc))

    def test_constructed_urls_banner_only_when_there_are_any(self):
        with_urls = _account('Constructed', 'OK',
                                      constructed_stream_url_count=42, channel_count=100)
        without = _account('Plain', 'OK', constructed_stream_url_count=0)
        db.session.commit()
        self.assertIn('stream URLs were built by ChannelBin', self._get(with_urls))
        self.assertNotIn('stream URLs were built by ChannelBin', self._get(without))

    def test_auto_sync_off_banner_only_for_a_synced_account(self):
        """A never-synced account's page already says so in its lead sentence and its
        action bar; a third copy of "nothing is arriving" is noise."""
        off = _account('Manual', 'OK', sync_enabled=False)
        never = _account('NewManual', 'UNSYNCED', sync_enabled=False)
        db.session.commit()
        self.assertIn('Automatic sync is off for this account', self._get(off))
        self.assertNotIn('Automatic sync is off for this account', self._get(never))

    # ── Sections ────────────────────────────────────────────────────────────

    def test_every_card_renders_on_its_tab_and_only_overview_is_arranged(self):
        """dev/changelog/2075: five tabs, each a panel; Customize arranges Overview alone,
        so only Overview's cards carry data-section and a card that moved to its own tab
        always shows there."""
        from app.routes.accounts import ACCOUNT_TABS, OVERVIEW_SECTIONS
        acc = _account('Sections', 'OK')
        db.session.commit()
        html = self._get(acc)
        panels = {}
        for tab in ACCOUNT_TABS:
            self.assertIn(f'data-tab-panel="{tab}"', html)
            start = html.index(f'data-tab-panel="{tab}"')
            ends = [html.find('data-tab-panel=', start + 1), html.find('<script', start)]
            panels[tab] = html[start:min(e for e in ends if e > 0)]
        homes = {'acct-stats': 'overview', 'acct-content': 'overview', 'usage-card': 'overview',
                 'acct-health': 'overview', 'acct-provider': 'overview',
                 'acct-logins': 'access', 'acct-hosts': 'access',
                 'acct-lineups': 'guide', 'acct-sources': 'guide',
                 'acct-sync-history': 'history', 'acct-activity': 'history',
                 'acct-settings': 'settings'}
        for card_id, tab in homes.items():
            with self.subTest(card=card_id):
                self.assertIn(f'id="{card_id}"', panels[tab])
        self.assertEqual(set(re.findall(r'data-section="([\w-]+)"', html)), set(OVERVIEW_SECTIONS))
        for tab in ACCOUNT_TABS:
            if tab != 'overview':
                self.assertNotIn('data-section=', panels[tab], tab)

    def test_a_tab_has_an_address_and_a_wrong_one_opens_overview(self):
        acc = _account('Tabbed', 'OK')
        db.session.commit()
        html = self.client.get(f'/accounts/{acc.id}?tab=history').get_data(as_text=True)
        self.assertRegex(html, r'data-tab-panel="history"\s*>')
        self.assertRegex(html, r'data-tab-panel="overview" hidden')
        self.assertRegex(html, r'id="acct-customize"[^>]*hidden', 'Customize is for Overview alone')
        html = self.client.get(f'/accounts/{acc.id}?tab=nonsense').get_data(as_text=True)
        self.assertRegex(html, r'data-tab-panel="overview"\s*>')

    def test_an_empty_section_still_renders_its_card_head(self):
        """17.3: a bare empty state where a card should be leaves the section
        unlabelled, which is unidentifiable on a page whose sections the user reorders."""
        acc = _account('NoSyncs', 'UNSYNCED')
        db.session.commit()
        html = self._get(acc)
        history = self._card(html, 'acct-sync-history')
        self.assertRegex(history, r'<h2>.*Sync history')
        self.assertIn('No syncs yet', history)
        activity = self._card(html, 'acct-activity')
        self.assertRegex(activity, r'<h2>.*Activity')
        self.assertIn('Nothing has happened yet', activity)

    def _settings_data(self, account):
        html = self._get(account)
        blob = re.search(r'<script type="application/json" id="acct-settings-data">(.*?)</script>',
                         html, re.S)
        self.assertIsNotNone(blob, 'the Settings tab is drawn from this blob')
        return json.loads(blob.group(1))

    def test_inherited_settings_are_sent_as_no_value_and_overrides_as_theirs(self):
        """17.3: "6h because this account says 6h" and "6h because Settings says 6h"
        behave differently the moment the global changes, so the Settings tab must be able to
        tell them apart: an inherited setting is sent empty, beside the global it follows."""
        inherited = _account('Inherits', 'OK',
                                      sync_interval_hours=None, max_connections=None)
        db.session.commit()
        data = self._settings_data(inherited)
        for key in ('url_normalization', 'sync_interval_hours', 'max_connections'):
            self.assertEqual(data['account'][key], '', key)
        self.assertIn('global_sync_hours', data)
        self.assertIn('global_max_connections', data)

        override = _account('Overrides', 'OK',
                                     sync_interval_hours=2, max_connections=5,
                                     url_normalization='hls')
        db.session.commit()
        data = self._settings_data(override)
        self.assertEqual(str(data['account']['sync_interval_hours']), '2')
        self.assertEqual(str(data['account']['max_connections']), '5')
        self.assertEqual(data['account']['url_normalization'], 'hls')

    def test_the_settings_tab_masks_the_account_urls_and_holds_no_password(self):
        """DESIGN-secrets.md 4.2: the page carries an account's addresses masked in full,
        and Change asks the API for the stored one. The password is in neither."""
        acc = XtreamAccount(name='Xt Settings', account_type='xtream',
                            base_url='http://x.test/abc123secret', username='u',
                            password=SECRET_PASSWORD, status='OK')
        db.session.add(acc)
        db.session.commit()
        data = self._settings_data(acc)
        self.assertNotIn('abc123secret', json.dumps(data))
        self.assertNotIn(SECRET_PASSWORD, json.dumps(data))
        self.assertTrue(data['account']['has_password'])
        api = self.client.get(f'/api/accounts/{acc.id}').get_json()
        self.assertEqual(api['account']['base_url'], 'http://x.test/abc123secret')
        self.assertNotIn(SECRET_PASSWORD, json.dumps(api))

    def test_provider_account_info_renders_for_xtream_only(self):
        """dev/changelog/534: the Xtream auth response's user_info fields (status, trial,
        expiry, connection entitlement, allowed formats) render only for an xtream account
        - an M3U account never authenticates this way and must not show the rows at all."""
        xt = XtreamAccount(name='Xt Provider Info', account_type='xtream',
                           base_url='http://x.test', username='u', password='p', status='OK',
                           provider_status='Active', provider_is_trial=False,
                           provider_max_connections=1, provider_active_connections=0,
                           provider_allowed_output_formats='ts,m3u8',
                           provider_stream_origin='http://cdn.x.test:80')
        db.session.add(xt)
        db.session.commit()
        details = self._get(xt).split('id="acct-provider"')[1].split('</section>')[0]
        self.assertIn('Provider status', details)
        self.assertIn('Active', details)
        self.assertIn('Trial account', details)
        self.assertIn('Provider max connections', details)
        self.assertIn('Active connections (last sync)', details)
        self.assertIn('Allowed output formats', details)
        self.assertIn('ts, m3u8', details)
        self.assertIn('Streams served from', details)
        self.assertIn('http://cdn.x.test:80', details)

        m3u = _account('M3u No Provider Info')
        db.session.commit()
        details = self._get(m3u).split('id="acct-provider"')[1].split('</section>')[0]
        self.assertNotIn('Provider status', details)
        self.assertNotIn('Streams served from', details)

    def test_provider_account_info_missing_fields_render_as_not_reported(self):
        """Different providers return different fields (dev/changelog/534) - a field the
        provider never sent must degrade to visible faint text, not disappear or crash."""
        xt = XtreamAccount(name='Xt No Provider Info', account_type='xtream',
                           base_url='http://x.test', username='u', password='p', status='OK')
        db.session.add(xt)
        db.session.commit()
        details = self._get(xt).split('id="acct-provider"')[1].split('</section>')[0]
        self.assertIn('not reported', details)

    def _pmax_row(self, name, configured, reported):
        acc = XtreamAccount(name=name, account_type='xtream', base_url='http://x.test',
                            username='u', password='p', status='OK',
                            max_connections=configured, provider_max_connections=reported)
        db.session.add(acc)
        db.session.commit()
        details = self._get(acc).split('id="acct-provider"')[1].split('</section>')[0]
        return self._srow(details, 'Provider max connections')

    def test_provider_max_connections_warns_only_when_channelbin_may_open_more(self):
        """dev/docs/BUGS.md 2026-10-22 10:19:03 PM. Amber is for the direction that can get
        a connection refused - ChannelBin allowed more than the provider allows. Using fewer
        is safe and says so in words, never in a warning color."""
        under = self._pmax_row('Under', configured=1, reported=5)
        self.assertNotIn('warn', under)
        self.assertIn('(ChannelBin uses 1)', under)
        self.assertIn('That is safe', under)

        over = self._pmax_row('Over', configured=3, reported=1)
        self.assertIn('sv warn', over)
        self.assertIn('(ChannelBin may open 3)', over)
        self.assertIn('Lower Max simultaneous connections to 1 on the Settings tab', over)

        matched = self._pmax_row('Matched', configured=5, reported=5)
        self.assertNotIn('warn', matched)
        self.assertNotIn('ChannelBin uses', matched)
        self.assertNotIn('ChannelBin may open', matched)

    def test_a_stream_host_unlike_the_server_says_that_is_normal(self):
        """dev/changelog/1272 (first-time-user finding 15): two hosts side by side read as a
        fault until the page said otherwise. Said in the page, not only a tooltip; the two
        stay separate rows."""
        def details_for(name, origin):
            acc = XtreamAccount(name=name, account_type='xtream', base_url='http://panel.test:8080',
                                username='u', password='p', status='OK',
                                provider_stream_origin=origin)
            db.session.add(acc)
            db.session.commit()
            return self._get(acc).split('id="acct-provider"')[1].split('</section>')[0]

        other = self._srow(details_for('Two hosts', 'http://cdn.other.test:80'), 'Streams served from')
        self.assertIn('http://cdn.other.test:80', other)
        self.assertIn('class="sv-note"', other)
        self.assertIn('which is normal', other)

        same = self._srow(details_for('One host', 'http://PANEL.test:80'), 'Streams served from')
        self.assertNotIn('sv-note', same)

    def test_a_zero_count_is_faint_text_rather_than_a_link_to_an_empty_page(self):
        """17.3: Content's numbers are jump-offs, but a zero has nothing to jump to."""
        acc = _account('Empty', 'UNSYNCED', channel_count=0,
                                epg_entry_count=0)
        db.session.commit()
        content = self._get(acc).split('id="acct-content"')[1].split('</section>')[0]
        self.assertNotIn('sv-link', content)

    def test_content_channels_row_names_how_many_are_hidden(self):
        """dev/docs/DESIGN-channel-hiding.md §11 "Counts": hidden_channel_count is rendered
        beside channel_count everywhere the latter already is, including the Content card's
        Channels row - and only when there is anything to name."""
        acc = _account('SomeHidden', 'OK', channel_count=100, hidden_channel_count=40)
        db.session.commit()
        content = self._get(acc).split('id="acct-content"')[1].split('</section>')[0]
        row = self._srow(content, 'Channels')
        self.assertIn('40', row)
        self.assertIn('hidden', row)

        none_hidden = _account('NoneHidden', 'OK', channel_count=100, hidden_channel_count=0)
        db.session.commit()
        content = self._get(none_hidden).split('id="acct-content"')[1].split('</section>')[0]
        row = self._srow(content, 'Channels')
        self.assertNotIn('hidden', row)

    def test_activity_shows_added_removed_breakdown_with_links(self):
        """dev/changelog/480: a SUCCESS/PARTIAL sync with tracked counts shows "N added,
        M removed" in the Activity card, each a deep link into /channels pre-filtered to
        this account and the matching lifecycle state."""
        acc = _account('Breakdown', 'OK')
        _sync_log(acc, added=3, removed=2)
        db.session.commit()
        html = self._get(acc)
        activity = html.split('id="acct-activity"')[1].split('</section>')[0]
        self.assertIn('3 added', activity)
        self.assertIn('2 removed', activity)
        self.assertIn("f.other=new", activity)
        self.assertIn("f.other=removed", activity)
        self.assertIn(f'f.acct={acc.id}', activity)

    def test_activity_breakdown_zero_counts_are_faint_not_links(self):
        """Same zero-has-nothing-to-jump-to convention as the Content card's counts."""
        acc = _account('BreakdownZero', 'OK')
        _sync_log(acc, added=0, removed=0)
        db.session.commit()
        activity = self._get(acc).split('id="acct-activity"')[1].split('</section>')[0]
        self.assertIn('0 added', activity)
        self.assertIn('0 removed', activity)
        self.assertNotIn('f.other=new', activity)
        self.assertNotIn('f.other=removed', activity)

    def test_activity_omits_breakdown_for_pre_migration_null_rows(self):
        """Product Principle 1: a sync from before this feature shipped must read as
        "not tracked", never render a false "0 added, 0 removed"."""
        acc = _account('BreakdownUntracked', 'OK')
        _sync_log(acc)  # added/removed default to None - the pre-migration shape
        db.session.commit()
        activity = self._get(acc).split('id="acct-activity"')[1].split('</section>')[0]
        self.assertNotIn('added', activity)
        self.assertNotIn('removed', activity)

    def test_activity_names_new_and_gone_categories_with_links(self):
        """dev/changelog/1211: each category is named with its channel count and links into
        search filtered to this account and that category."""
        acc = _account('Cats', 'OK')
        _sync_log(acc, added=0, removed=0, cats_added=[('AR| NETFLIX SERIES 4K', 212)],
                  cats_removed=[('UK| EVENTS', 1)])
        db.session.commit()
        activity = self._activity(acc)
        self.assertIn('New categories:', activity)
        self.assertIn('AR| NETFLIX SERIES 4K</a> <span class="text-faint">(212 channels)', activity)
        self.assertIn('Categories gone:', activity)
        self.assertIn('UK| EVENTS</a> <span class="text-faint">(1 channel)', activity)
        self.assertIn(f'f.acct={acc.id}&amp;f.cat=AR%7C+NETFLIX+SERIES+4K', activity)
        self.assertIn('f.cat=UK%7C+EVENTS', activity)

    def test_activity_puts_categories_past_the_first_five_behind_a_click(self):
        """A first sync lists every category the provider has. The overflow is still on the
        page - none is dropped - just collapsed."""
        acc = _account('ManyCats', 'OK')
        _sync_log(acc, cats_added=[(f'CAT {i:02d}', 100 - i) for i in range(12)],
                  cats_removed=[])
        db.session.commit()
        activity = self._activity(acc)
        self.assertIn('<summary>and 7 more</summary>', activity)
        head, more = activity.split('<details class="acct-act-more">')
        for i in range(5):
            self.assertIn(f'CAT {i:02d}</a>', head)
        for i in range(5, 12):
            self.assertIn(f'CAT {i:02d}</a>', more)
        self.assertNotIn('Categories gone:', activity)

    def test_activity_says_nothing_about_categories_when_none_changed_or_untracked(self):
        for name, kw in (('NoChange', {'cats_added': [], 'cats_removed': []}),
                         ('Untracked', {})):
            with self.subTest(name):
                acc = _account(name, 'OK')
                _sync_log(acc, **kw)
                db.session.commit()
                activity = self._activity(acc)
                self.assertNotIn('categor', activity.lower())

    def test_activity_reads_a_running_sync_as_started(self):
        """dev/docs/BUGS.md 2026-09-27 @ 04:50:19 PM: a running sync's log row says
        IN_PROGRESS, and the Activity line printed that word under a green dot."""
        acc = _account('Running', 'SYNCING')
        _sync_log(acc, status='IN_PROGRESS', minutes_ago=2, seconds=None, channels=0, epg=0)
        db.session.commit()
        activity = self._activity(acc)
        self.assertIn('Sync started.', activity)
        self.assertIn('b-running', activity)
        self.assertNotIn('IN_PROGRESS', activity)

    def _content(self, account):
        return self._get(account).split('id="acct-content"')[1].split('</section>')[0]

    def _activity(self, account):
        return self._get(account).split('id="acct-activity"')[1].split('</section>')[0]

    def test_content_shows_the_last_finished_syncs_skip_counts(self):
        """dev/changelog/926: the counts come from the newest SUCCESS or PARTIAL sync. A newer
        failed sync records none, so reading it would blank the rows every time a sync fails."""
        acc = _account('Skips', 'OK')
        _sync_log(acc, status='PARTIAL', minutes_ago=120, malformed=1250, duplicate=0)
        _sync_log(acc, status='ERROR', minutes_ago=30, error='provider returned 403')
        db.session.commit()
        content = self._content(acc)
        malformed = self._srow(content, 'Malformed URLs skipped (last sync)')
        self.assertIn('>1,250<', malformed)
        self.assertNotIn('faint', malformed)
        duplicate = self._srow(content, 'Duplicate stream IDs skipped (last sync)')
        self.assertIn('>0<', duplicate)
        self.assertIn('faint', duplicate, 'a zero is faint, the same as every other Content zero')

    def test_content_skip_counts_say_not_tracked_rather_than_zero(self):
        """Product Principle 1: a sync from before the columns, with no alert to recover its
        count from, must never render as a false 0."""
        acc = _account('SkipsUntracked', 'OK')
        _sync_log(acc)
        db.session.commit()
        content = self._content(acc)
        for label in ('Malformed URLs skipped (last sync)',
                      'Duplicate stream IDs skipped (last sync)'):
            row = self._srow(content, label)
            self.assertIn('Not tracked', row, label)
            self.assertNotIn('>0<', row, label)

    def test_content_skip_counts_are_a_dash_when_no_sync_has_finished(self):
        acc = _account('NeverFinished', 'ERROR')
        _sync_log(acc, status='ERROR', error='provider returned 403')
        db.session.commit()
        row = self._srow(self._content(acc), 'Malformed URLs skipped (last sync)')
        self.assertIn('>-<', row)
        self.assertNotIn('Not tracked', row, 'there is no sync to be untracked')

    def test_activity_names_skip_counts_only_when_something_was_skipped(self):
        acc = _account('SkipsActivity', 'OK')
        _sync_log(acc, malformed=1250, duplicate=332)
        db.session.commit()
        activity = self._activity(acc)
        self.assertIn('1,250 skipped as malformed URLs', activity)
        self.assertIn('332 skipped as duplicate stream IDs', activity)

        quiet = _account('SkipsQuiet', 'OK')
        _sync_log(quiet, minutes_ago=90, malformed=0, duplicate=0)
        _sync_log(quiet, minutes_ago=30)
        db.session.commit()
        self.assertNotIn('skipped', self._activity(quiet),
                         'a zero or an untracked sync reads as the plain line')

    def test_sync_history_shows_the_last_ten_and_offers_the_rest(self):
        acc = _account('Busy', 'OK')
        for i in range(14):
            _sync_log(acc, minutes_ago=i * 60)
        db.session.commit()
        html = self._get(acc)
        self.assertIn('All 14 syncs', html)
        # The rows themselves are rendered by account-detail.js from this blob, which is
        # the ONE shape both the first paint and the expand-in-place fetch read.
        blob = re.search(r'<script type="application/json" id="acct-state">(.*?)</script>',
                         html, re.S)
        self.assertIsNotNone(blob, 'the history renderer needs its data blob')
        self.assertEqual(len(json.loads(blob.group(1))['logs']), 10)

    def test_no_expand_control_when_everything_already_fits(self):
        acc = _account('Quiet', 'OK')
        _sync_log(acc)
        db.session.commit()
        self.assertNotIn('acct-hist-more', self._get(acc))

    # ── Secrets ─────────────────────────────────────────────────────────────

    def test_account_urls_are_masked_in_full(self):
        """17.4: for a path-token provider the path IS the credential, and no heuristic
        can tell which providers those are - so the whole path goes."""
        acc = _account('Tokened',
                       m3u_url='http://provider.test/abc123secret/list.m3u',
                       epg_url='http://provider.test/abc123secret/epg.xml')
        db.session.commit()
        html = self._get(acc)
        self.assertNotIn('abc123secret', html)
        self.assertIn('http://provider.test/***', html)

    def test_the_stored_password_never_reaches_the_page_or_the_api(self):
        acc = XtreamAccount(name='Xt', account_type='xtream', base_url='http://x.test',
                            username='someone', password=SECRET_PASSWORD, status='OK')
        db.session.add(acc)
        db.session.commit()
        self.assertNotIn(SECRET_PASSWORD, self._get(acc))
        api = self.client.get(f'/api/accounts/{acc.id}')
        self.assertEqual(api.status_code, 200)
        self.assertNotIn(SECRET_PASSWORD, api.get_data(as_text=True))
        self.assertTrue(api.get_json()['account']['has_password'],
                        'the modal still needs to know a password EXISTS, just not what it is')

    def test_the_password_eyeball_is_local_and_adds_no_reveal_endpoint(self):
        """17.4: this is deliberately narrower than 3.16's config-secret reveal, which
        serves a stored value back. A provider password is not ours to hand out again.

        Both surfaces that render a password field are checked, because the danger is a
        second copy quietly gaining a path: `data-secret-path` is the ONE thing that makes
        util.js fetch a stored value, and there is no endpoint that would answer for an
        account."""
        tab = open(os.path.join(REPO, 'static', 'js', 'account-detail.js')).read()
        add = open(os.path.join(REPO, 'static', 'js', 'account-modal.js')).read()
        for name, src in (('account-detail.js', tab), ('account-modal.js', add)):
            with self.subTest(source=name):
                self.assertNotIn('data-secret-path=', src)
                self.assertNotIn('/api/settings/reveal', src)
        self.assertIn('secret-reveal-btn', add, 'the Add account dialog still offers the eyeball')
        self.assertIn('initLocalReveal(body)', add)
        # Both go through the one shared local wirer rather than a hand-rolled copy each.
        self.assertIn('initLocalReveal', tab)
        util = open(os.path.join(REPO, 'static', 'js', 'util.js')).read()
        self.assertIn("input.type = revealed ? 'password' : 'text'", util)

    # ── The action inventory ────────────────────────────────────────────────

    def test_no_action_is_silently_dropped_by_the_redesign(self):
        """17.6, replacing the check dev/mockups/build31.py performs.

        Every mutating thing /accounts could do before the conversion must still have a
        home. Both surfaces now exist - the account page and the converted list page - and
        every action on each goes through the JSON API, so an `accounts.` endpoint still
        being named from the list template is either a new feature that needs a decision or
        a form POST that should have gone with the conversion."""
        known = {
            'account_detail': 'the row itself, and its name, link to the account page',
            'sync_queue_api': 'Sync All, through the JSON API like every other action',
        }
        src = open(os.path.join(REPO, 'templates', 'accounts.html')).read()
        today = set(re.findall(r"url_for\('accounts\.(\w+)'", src))
        missing = today - set(known)
        self.assertFalse(missing,
                         f'these /accounts actions have no home in the new design: {sorted(missing)}')

    def test_the_retired_routes_are_gone_not_merely_unlinked(self):
        """17.1 retired account_logs and 17.6 retired the form-POST actions; editing became
        a modal. An unlinked route is still a URL, and `edit_account` in particular would
        have served a form whose Save button 405s once its POST half went - so all of them
        are deleted, and this is what says so."""
        from app.routes import accounts as accounts_routes
        for gone in ('account_logs', 'edit_account', 'delete_account', 'sync_account_now',
                     'cancel_sync_account', 'dump_account_data', 'sync_from_dump'):
            with self.subTest(route=gone):
                self.assertFalse(hasattr(accounts_routes, gone),
                                 f'{gone} was retired by section 17 and must not come back')
        # The shared helpers they used to call stay - the JSON routes call the same ones.
        for kept in ('_start_sync', '_cancel_sync', '_delete_account_and_jobs',
                     '_dump_account', '_start_sync_from_dump'):
            self.assertTrue(hasattr(accounts_routes, kept), f'{kept} is still the one implementation')

    def test_the_retired_urls_no_longer_resolve(self):
        acc = _account('Retired', 'OK')
        db.session.commit()
        for path, method in ((f'/accounts/{acc.id}/logs', 'get'),
                             (f'/accounts/{acc.id}/edit', 'get'),
                             (f'/accounts/{acc.id}/delete', 'post')):
            with self.subTest(path=path):
                res = getattr(self.client, method)(path)
                self.assertIn(res.status_code, (404, 405), f'{path} still serves something')


class AccountsListRowTests(unittest.TestCase):
    """The /accounts list as mockup 100 draws it (dev/changelog/2073): one card, a band a
    provider, a row an account (templates/_account_row.html, the row Home draws too).

    The row says which account this is, whether it is healthy and how big it is. Each case
    below is a decision a careless edit would quietly undo; the ones that matter most are
    subtractions (what came OFF the row when the account page took it over), since a
    subtraction has no visible symptom when it silently comes back.
    """

    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _page(self, url='/accounts'):
        return self.client.get(url).get_data(as_text=True)

    def _rows(self):
        """(whole page, [one row's markup each]). Every "must not appear in a row" case needs
        the ROW, not the page: a slice to the end of the document would find the chrome's own
        tooltips and pass forever."""
        html = self._page()
        live = html.split('<div id="acct-live"')[1].split('id="acct-no-results"')[0]
        rows = ['<div class="band-row ac-row"' + part
                for part in live.split('<div class="band-row ac-row"')[1:]]
        return html, rows

    def test_the_page_has_three_tabs_each_with_its_address(self):
        """Standard 3.2: a page with views a person picks between shows one at a time, each
        with its own address. Providers shows only where providers_section() has a card."""
        _account('One', 'OK')
        _account('Two', 'OK')
        db.session.commit()
        html = self._page('/accounts?tab=usage')
        strip = html.split('id="acct-tabs"')[1].split('</nav>')[0]
        self.assertEqual(re.findall(r'data-tab="(\w+)"', strip), ['list', 'providers', 'usage'])
        self.assertIn('class="tab active" data-tab="usage"', strip)
        self.assertRegex(html, r'data-tab-panel="list" hidden')
        self.assertRegex(html, r'data-tab-panel="usage">')

    def test_no_accounts_has_no_usage_tab_and_its_address_opens_the_list(self):
        """A tab the page does not draw opens the list, never a blank page."""
        html = self._page('/accounts?tab=usage')
        strip = html.split('id="acct-tabs"')[1].split('</nav>')[0]
        self.assertNotIn('data-tab="usage"', strip)
        self.assertIn('class="tab active" data-tab="list"', strip)
        self.assertRegex(html, r'data-tab-panel="list">')

    def test_a_failed_sync_never_wears_the_last_good_sync_s_time(self):
        """last_sync_at is the last sync that WORKED, so "sync failed 3d ago" would put a
        time on the failure it never had. The row says when it last worked instead, on the
        list and on Home alike."""
        _account('Flaky', 'ERROR', last_sync_at=datetime.utcnow() - timedelta(days=3))
        db.session.commit()
        for url in ('/accounts', '/'):
            html = self._page(url)
            self.assertIn('sync failed</span>, last worked 3d', html, url)
            self.assertNotRegex(html, r'sync failed \d', url)

    def test_one_account_has_no_providers_tab(self):
        _account('Alone', 'OK')
        db.session.commit()
        strip = self._page('/accounts?tab=providers').split('id="acct-tabs"')[1].split('</nav>')[0]
        self.assertNotIn('data-tab="providers"', strip)
        self.assertIn('class="tab active" data-tab="list"', strip,
                      'a tab that is not there falls back to the list, never a blank page')

    def test_every_status_is_named_and_an_unknown_one_prints_its_raw_value(self):
        """States are enumerated (CLAUDE.md): each status is its own chip, and one nobody
        enumerated shows its raw value rather than rendering as healthy."""
        for status, word in (('OK', '>OK<'), ('SYNCING', 'Syncing<'), ('ERROR', '>Error<'),
                             ('UNSYNCED', '>Never synced<')):
            _account(f'Row {status}', status)
        _account('Weird', 'TELEPORTING')
        db.session.commit()
        _, rows = self._rows()
        self.assertEqual(len(rows), 5)
        for row, word in zip(rows, ('>OK<', 'Syncing<', '>Error<', '>Never synced<')):
            self.assertIn(word, row.split('class="row-acts"')[1])
        weird = rows[4].split('class="row-acts"')[1]
        self.assertIn('TELEPORTING', weird)
        self.assertNotIn('b-done', weird)

    def test_the_row_carries_its_numbers(self):
        """Last sync, next sync, channels, connections, and the fact column's syncs and guide
        reach: "mostly just a list" was about the loose buttons, never the numbers."""
        acc = _account('Numbers', 'OK', channel_count=1234, epg_entry_count=98765,
                       last_sync_at=datetime.utcnow() - timedelta(minutes=90))
        _sync_log(acc, minutes_ago=90)
        db.session.commit()
        _, rows = self._rows()
        row = rows[0]
        self.assertIn('synced 1h', row)
        self.assertIn('1,234 channels', row)
        self.assertRegex(row, r'\d+ of \d+ in use')
        self.assertIn('1 of last 1 sync worked', row)
        self.assertIn('class="row-check pc-desk"', row)

    def test_the_channels_count_says_how_many_are_hidden(self):
        """DESIGN-channel-hiding.md 11: the hidden count beside the channel count, on the
        row's tooltip (mockup 100), and as a link to the hide rules on the big number."""
        _account('Hidden', 'OK', channel_count=1234, hidden_channel_count=9441)
        db.session.commit()
        html, rows = self._rows()
        self.assertIn('data-tip="9,441 hidden by your hide rules."', rows[0])
        tile = html.split('<div class="m-k">Channels</div>')[1].split('</div></div>')[0]
        self.assertIn('9,441 hidden</a>', tile)

    def test_the_big_numbers_add_up_the_rows(self):
        """The Channels number is the sum of the rows beneath it, the hidden count beside it
        the same, never a separate query that could disagree with the visible rows."""
        _account('A', 'OK', channel_count=100, hidden_channel_count=40, epg_entry_count=7)
        _account('B', 'ERROR', channel_count=50, hidden_channel_count=5, epg_entry_count=3)
        db.session.commit()
        html = self._page()
        stats = html.split('id="acct-stats-row"')[1].split('id="ac-list"')[0]
        self.assertIn('<div class="m-v">150</div>', stats)
        self.assertIn('45 hidden</a>', stats)
        self.assertIn('<div class="m-v">10</div>', stats, 'Programs adds up the accounts')
        self.assertIn('1 sync failing', stats)
        self.assertIn('1 sync failed', stats, 'Needs attention names the failed sync')

    def test_needs_attention_counts_each_thing_once_and_says_all_clear_otherwise(self):
        from app.database import EpgSource, EpgSourceSubscription
        a = _account('Fine', 'OK')
        db.session.commit()
        stats = self._page().split('id="acct-stats-row"')[1].split('id="ac-list"')[0]
        self.assertIn('<div class="m-v">All clear</div>', stats)
        src = EpgSource(name='Refused guide', kind='url', url='http://example.test/x.xml',
                        enabled=True, last_status='REFUSED', owner_account_id=a.id)
        db.session.add(src)
        db.session.flush()
        db.session.add(EpgSourceSubscription(source_id=src.id, account_id=a.id, priority=1))
        db.session.commit()
        html, rows = self._rows()
        stats = html.split('id="acct-stats-row"')[1].split('id="ac-list"')[0]
        self.assertIn('1 guide refused', stats)
        self.assertIn('data-quick="attn"', stats, 'the number opens the accounts it is about')
        self.assertIn('data-attn="1"', rows[0], 'and the account it is about is in the chip')

    def test_the_list_is_banded_by_provider_and_by_nothing_with_no_provider(self):
        """Standard 3.3: a list of rows with no column headings keeps its bands."""
        from app.database import Provider
        p = Provider(name='Strong')
        db.session.add(p)
        db.session.flush()
        _account('On it', 'OK').provider_id = p.id
        _account('Loose', 'OK')
        db.session.commit()
        live = self._page().split('<div id="acct-live"')[1]
        self.assertLess(live.index('>Strong<'), live.index('>On no provider<'))
        self.assertLess(live.index('On it'), live.index('>On no provider<'))
        db.session.delete(db.session.get(Provider, p.id))
        for acc in Account.query.all():
            acc.provider_id = None
        db.session.commit()
        live = self._page().split('<div id="acct-live"')[1]
        self.assertNotIn('class="band"', live.split('id="acct-no-results"')[0])

    def test_the_sparkline_always_draws_five_bars(self):
        """17.1: the last five syncs. A shorter history pads with the "nothing" bar rather
        than drawing a shorter line - a 2-bar and a 5-bar sparkline side by side read as a
        measurement of something, and it would not be a measurement of anything."""
        busy = _account('Busy', 'OK')
        for i in range(8):
            _sync_log(busy, minutes_ago=i * 60)
        _account('Fresh', 'UNSYNCED')
        db.session.commit()
        _, rows = self._rows()
        self.assertEqual(len(rows), 2)
        for row in rows:
            spark = row.split('<span class="spark"')[1].split('</span>')[0]
            self.assertEqual(spark.count('<i '), 5, 'five bars, always')

    def test_chips_carry_no_tooltip_but_the_sparkline_does(self):
        """17.5 item 6 (dev/changelog/616). The row is the tap target that opens the account,
        and a whole chip cannot also be a tooltip trigger on a touch screen, so chips carry
        none; the sparkline's bars are the exception, skipped by accounts.js's NO_NAV."""
        acc = _account('Tipless', 'ERROR', last_error='provider returned 403',
                       constructed_stream_url_count=9, sync_enabled=False)
        _sync_log(acc, status='ERROR', minutes_ago=30, error='provider returned 403')
        db.session.commit()
        _, rows = self._rows()
        row = rows[0]
        chips = row.split('class="row-chips pc-only">')[1].split('</div>')[0]
        status = row.split('class="row-acts">')[1].split('<span class="row-menu')[0]
        self.assertIn('Auto-sync off', chips)
        for attr in ('data-tip', 'tip-plain', 'title='):
            self.assertNotIn(attr, chips, f'{attr} must not appear on a chip')
            self.assertNotIn(attr, status, f'{attr} must not appear on the status chip')
        self.assertIn('<i class="err tip-plain" data-tip=', row)

    def test_the_sparkline_tooltip_names_skip_counts_like_the_activity_feed(self):
        """sync_detail promises the tooltip and the account page's Activity line never say
        different things about one sync's numbers (dev/changelog/926)."""
        acc = _account('ListSkips', 'OK')
        _sync_log(acc, malformed=1250, duplicate=332)
        db.session.commit()
        _, rows = self._rows()
        self.assertIn('1,250 skipped as malformed URLs', rows[0])
        self.assertIn('332 skipped as duplicate stream IDs', rows[0])

    def test_the_sparkline_tooltip_counts_category_changes(self):
        """The list carries the counts the account page names (dev/changelog/1211)."""
        acc = _account('ListCats', 'OK')
        _sync_log(acc, cats_added=[('A', 3), ('B', 1)], cats_removed=[('C', 9)])
        db.session.commit()
        _, rows = self._rows()
        self.assertIn('2 new categories, 1 category gone', rows[0])

    def test_the_provider_error_text_is_not_on_the_row(self):
        """17.1: the status chip carries "this is broken"; the text that says WHY lives on
        the account page, which is the page this row opens."""
        acc = _account('Broken', 'ERROR', last_error='provider returned 403 Forbidden')
        _sync_log(acc, status='ERROR', minutes_ago=20, error='provider returned 403 Forbidden')
        db.session.commit()
        html, rows = self._rows()
        self.assertNotIn('403 Forbidden', html)
        self.assertIn('sync failed', rows[0])

    def test_the_menu_offers_exactly_the_settled_action_list(self):
        """17.5 item 2. Re-normalize URLs is not offered here; Block account use joined the
        list in dev/changelog/1151."""
        _account('Kebab', 'OK')
        db.session.commit()
        _, rows = self._rows()
        row = rows[0]
        self.assertEqual(set(re.findall(r'data-act="([\w-]+)"', row)),
                         {'sync', 'force-epg', 'block', 'delete'})
        self.assertIn('>Browse channels<', row)
        # Settings is the account page's tab now (dev/changelog/2075), not a dialog.
        self.assertRegex(row, r'href="/accounts/\d+\?tab=settings">Settings<')
        self.assertNotIn('Re-normalize', row)

    def test_a_syncing_row_offers_cancel_instead_of_sync_never_both(self):
        """One primary at a time: offering Sync now beside Cancel sync asks the user to
        pick between an action and its own undo."""
        _account('Running', 'SYNCING')
        db.session.commit()
        _, rows = self._rows()
        self.assertIn('data-act="cancel-sync"', rows[0])
        self.assertNotIn('data-act="sync"', rows[0])

    def test_home_draws_the_same_row(self):
        """One part for Home and the list (dev/changelog/2073): Home's is the short form."""
        _account('Shared', 'OK', channel_count=12)
        db.session.commit()
        home = self._page('/')
        self.assertIn('<div class="band-row side-row h-acct"', home)
        # The name is a real link, so a keyboard reaches the account and a script that reads
        # the page finds it (dev/sim's driver does).
        self.assertRegex(home, r'<a class="row-name-t row-open" href="/accounts/\d+">Shared</a>')
        self.assertNotIn('class="row-check', home.split('id="h-accounts"')[1].split('</section>')[0])
        for name in ('accounts.html', 'dashboard.html'):
            with open(os.path.join(REPO, 'templates', name)) as fh:
                self.assertIn('account_row(', fh.read(), name)

    def test_the_grid_tracks_are_fixed_lengths_and_fr(self):
        """Characterization, not a regression guard: CLAUDE.md's list-grid rule
        (dev/changelog/390) says every row is its own grid, so a content-sized track would size
        itself per row and walk the columns out of line. The account row takes the band row's
        tracks and adds none; jsdom computes no layout, so this reads the stylesheet text."""
        css = open(os.path.join(REPO, 'static', 'css', 'style.css')).read()
        rule = re.search(r'^\.band-row \{(.*?)\}', css, re.S | re.M)
        tracks = re.search(r'grid-template-columns:([^;]+);', rule.group(1)).group(1)
        self.assertNotRegex(tracks, r'fit-content|max-content|min-content')
        self.assertNotRegex(css, r'\.ac-row[^{]*\{[^}]*grid-template-columns',
                            'the account row adds no tracks of its own')


class AccountSyncSignatureTests(unittest.TestCase):
    """`accounts.sync_signature()`, the value /accounts compares against to know its rows
    have gone stale (dev/docs/BUGS.md 2026-09-11 06:38). The list was load-once, so a sync
    that finished while it was open read SYNCING until a manual reload. The browser half -
    that a changed signature re-renders the list - is tests/test_accounts_page_js.py; these
    are the server half's promises."""

    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _nav_sig(self):
        return self.client.get('/api/nav-status').get_json()['account_sync']

    def _page_sig(self):
        html = self.client.get('/accounts').get_data(as_text=True)
        return re.search(r'id="acct-live" data-sync-sig="([^"]*)"', html).group(1)

    def test_the_page_and_the_poll_agree_when_nothing_changed(self):
        acc = _account('Quiet', 'OK')
        _sync_log(acc)
        db.session.commit()
        self.assertEqual(self._page_sig(), self._nav_sig())

    def test_the_empty_state_carries_a_signature_too(self):
        """The empty state is inside the live region, so a first account can replace it."""
        self.assertEqual(self._page_sig(), self._nav_sig())

    def test_it_moves_when_a_sync_starts(self):
        acc = _account('Starts', 'OK')
        db.session.commit()
        before = self._page_sig()
        acc.status = 'SYNCING'
        _sync_log(acc, status='IN_PROGRESS', seconds=None)
        db.session.commit()
        self.assertNotEqual(self._nav_sig(), before)

    def test_it_moves_when_a_sync_finishes(self):
        acc = _account('Finishes', 'SYNCING')
        log = _sync_log(acc, status='IN_PROGRESS', seconds=None)
        db.session.commit()
        before = self._page_sig()
        acc.status = 'OK'
        log.status = 'SUCCESS'
        db.session.commit()
        self.assertNotEqual(self._nav_sig(), before)

    def test_it_moves_for_a_sync_that_started_and_failed_between_two_polls(self):
        """Seen from two polls, this sync never happened: the account read ERROR before it
        and reads ERROR after, and it was never SYNCING at a poll. The new sync-log row is
        the only trace, so a signature built from the syncing set alone misses it."""
        acc = _account('Blink', 'ERROR')
        _sync_log(acc, status='ERROR', minutes_ago=90, error='401')
        db.session.commit()
        before = self._page_sig()
        _sync_log(acc, status='ERROR', minutes_ago=0, error='401')
        db.session.commit()
        self.assertNotEqual(self._nav_sig(), before)


class AccountApiTests(unittest.TestCase):
    """The API is the enforcement half. The modal runs the same rules for presentation
    only, so every rule is asserted here against the endpoint."""

    def setUp(self):
        self.t = make_test_app()
        # The API is CSRF-protected app-wide (CLAUDE.md), which a browser satisfies from
        # base.html's meta tag and util.js's fetch wrapper. These cases are about the rules
        # the endpoint enforces, not about the token.
        self.t.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.t.app.test_client()
        self.acc = _account('Api', 'OK')
        db.session.commit()
        self.acc_id = self.acc.id

    def tearDown(self):
        self.t.cleanup()

    def test_save_rejects_an_empty_name(self):
        res = self.client.post(f'/api/accounts/{self.acc_id}',
                               json={'name': '  ', 'account_type': 'm3u',
                                     'm3u_url': 'http://x.test/a.m3u'})
        self.assertEqual(res.status_code, 400)
        self.assertIn('Name is required', res.get_json()['error'])

    def test_save_rejects_a_non_numeric_max_connections(self):
        res = self.client.post(f'/api/accounts/{self.acc_id}',
                               json={'name': 'Api', 'account_type': 'm3u',
                                     'm3u_url': 'http://x.test/a.m3u',
                                     'max_connections': 'lots'})
        self.assertEqual(res.status_code, 400)
        self.assertIn('positive whole number', res.get_json()['error'])

    def test_save_accepts_a_json_integer_where_the_form_sends_a_string(self):
        """The form page and the modal go through one validator, so it has to read both
        a werkzeug MultiDict (everything a string) and a JSON body (real ints)."""
        res = self.client.post(f'/api/accounts/{self.acc_id}',
                               json={'name': 'Api', 'account_type': 'm3u',
                                     'm3u_url': 'http://x.test/a.m3u',
                                     'max_connections': 4, 'sync_interval_hours': 2})
        self.assertEqual(res.status_code, 200)
        db.session.expire_all()
        acc = db.session.get(Account, self.acc_id)
        self.assertEqual(acc.max_connections, 4)
        self.assertEqual(acc.sync_interval_hours, 2)

    def test_a_blank_password_keeps_the_stored_one(self):
        acc = XtreamAccount(name='Keep', account_type='xtream', base_url='http://x.test',
                            username='u', password=SECRET_PASSWORD, status='OK')
        db.session.add(acc)
        db.session.commit()
        res = self.client.post(f'/api/accounts/{acc.id}',
                               json={'name': 'Keep', 'account_type': 'xtream',
                                     'base_url': 'http://x.test', 'username': 'u',
                                     'password': ''})
        self.assertEqual(res.status_code, 200)
        db.session.expire_all()
        self.assertEqual(db.session.get(Account, acc.id).password, SECRET_PASSWORD)

    def test_blank_interval_and_connections_mean_inherit_not_zero(self):
        self.client.post(f'/api/accounts/{self.acc_id}',
                         json={'name': 'Api', 'account_type': 'm3u',
                               'm3u_url': 'http://x.test/a.m3u',
                               'sync_interval_hours': '', 'max_connections': ''})
        db.session.expire_all()
        acc = db.session.get(Account, self.acc_id)
        self.assertIsNone(acc.sync_interval_hours)
        self.assertIsNone(acc.max_connections)

    def test_sync_on_an_already_syncing_account_is_refused_not_queued(self):
        self.acc.status = 'SYNCING'
        db.session.commit()
        res = self.client.post(f'/api/accounts/{self.acc_id}/sync', json={})
        self.assertEqual(res.status_code, 400)
        self.assertIn('already syncing', res.get_json()['error'])

    def test_missing_account_is_a_404_with_the_standard_envelope(self):
        for path, method in (('/api/accounts/99999', 'get'),
                             ('/api/accounts/99999/sync', 'post'),
                             ('/api/accounts/99999/syncs', 'get')):
            with self.subTest(path=path):
                res = getattr(self.client, method)(path, json={})
                self.assertEqual(res.status_code, 404)
                self.assertIn('error', res.get_json())

    def test_the_debug_only_routes_are_gated_server_side(self):
        """Enforcement lives server-side: the same flag that hides the buttons must also
        refuse the route, or the gate is decoration."""
        for path in (f'/api/accounts/{self.acc_id}/dump',
                     f'/api/accounts/{self.acc_id}/sync-from-dump'):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, json={}).status_code, 404)

    def test_the_syncs_endpoint_returns_every_run_in_the_history_shape(self):
        for i in range(12):
            _sync_log(self.acc, minutes_ago=i * 30)
        db.session.commit()
        res = self.client.get(f'/api/accounts/{self.acc_id}/syncs')
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data['total'], 12)
        self.assertEqual(len(data['logs']), 12)
        first = data['logs'][0]
        # Exactly the keys the page's own blob carries - one shape, or the first paint and
        # the expand disagree about what a run looked like.
        self.assertEqual(set(first), {'id', 'started_at', 'completed_at', 'status',
                                      'channels', 'epg', 'duration_seconds', 'error'})

    def test_delete_removes_the_account(self):
        res = self.client.delete(f'/api/accounts/{self.acc_id}')
        self.assertEqual(res.status_code, 200)
        db.session.expire_all()
        self.assertIsNone(db.session.get(Account, self.acc_id))


class CommitRetryTests(unittest.TestCase):
    """CHARACTERIZATION TEST, not a regression guard - it passes against both shapes.

    The add route (`create_account_api` since dev/changelog/2077) used to carry `@retry_on_locked()` on the whole view, which is the shape
    CLAUDE.md's commit rule warns about; it now retries only the insert tail. That change is
    rule compliance, NOT a bug fix, and this test is what established the difference: a
    whole-view retry duplicates a row only when the function has already committed something
    before the failing commit, and the add route has exactly one commit as its last DB
    action, so the retry's rollback discards the pending insert and no duplicate is possible.

    It is kept because it pins the property down the moment a second commit is ever added to
    that view - at which point the whole-view shape WOULD duplicate, and this case starts
    failing."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def test_a_locked_commit_does_not_create_two_accounts(self):
        real_commit = db.session.commit
        calls = {'n': 0}

        def flaky_commit():
            calls['n'] += 1
            if calls['n'] == 1:
                raise OperationalError('INSERT INTO accounts', {}, Exception('database is locked'))
            return real_commit()

        with mock.patch.object(db.session, 'commit', flaky_commit):
            res = self.client.post('/api/accounts', json={
                'name': 'Retried', 'account_type': 'm3u',
                'm3u_url': 'http://retry.test/list.m3u', 'color': '#58a6ff',
            })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Account.query.filter_by(name='Retried').count(), 1,
                         'a retried commit must not leave a duplicate account row')


class TimeUntilOverdueTests(unittest.TestCase):
    """DESIGN.md section 5: a scheduled time that has already passed is named as OVERDUE,
    never as "now". Rendering a stale timestamp as "now" is a claim rather than a reading -
    one real account's next sync read "now" indefinitely because nothing had rescheduled
    it (dev/docs/BUGS.md 2026-08-04). The filter is shared, so this is visible on every
    page that uses it."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _filter(self):
        return self.t.app.jinja_env.filters['time_until']

    def test_a_past_time_is_named_as_overdue(self):
        f = self._filter()
        self.assertEqual(f(datetime.utcnow() - timedelta(hours=8)), 'overdue by 8h')
        self.assertEqual(f(datetime.utcnow() - timedelta(minutes=20)), 'overdue by 20m')
        self.assertEqual(f(datetime.utcnow() - timedelta(days=2, hours=3)), 'overdue by 2d 3h')

    def test_the_first_minute_past_is_just_overdue(self):
        """"overdue by 3s" reads as a fault when it is the clock ticking past the mark."""
        self.assertEqual(self._filter()(datetime.utcnow() - timedelta(seconds=3)), 'overdue')

    def test_under_a_minute_is_not_a_seconds_countdown(self):
        """dev/changelog/1272 (first-time-user finding 11): every page using this filter is
        server-rendered and redraws at most once a minute, so "in 59s" sat still and read as
        a broken countdown."""
        f = self._filter()
        self.assertEqual(f(datetime.utcnow() + timedelta(seconds=50)), 'in under a minute')
        self.assertTrue(f(datetime.utcnow() + timedelta(minutes=3, seconds=30)).startswith('in 3m'))

    def test_the_next_sync_column_reads_under_a_minute_in_its_own_width(self):
        """Second first-time-user test, finding 16 (dev/changelog/1291): the list's Next sync
        column cut "in under a minute" to "in under a m..."."""
        a = _account('Soon', 'UNSYNCED')
        a.next_sync_at = datetime.utcnow() + timedelta(seconds=50)
        db.session.commit()
        html = self.t.app.test_client().get('/accounts').get_data(as_text=True)
        self.assertIn('in &lt;1m', html)
        self.assertNotIn('in under a minute', html)

    def test_no_past_time_renders_as_now(self):
        f = self._filter()
        for delta in (timedelta(seconds=1), timedelta(hours=5), timedelta(days=30)):
            self.assertNotEqual(f(datetime.utcnow() - delta), 'now')

    def test_a_future_time_is_unchanged(self):
        f = self._filter()
        self.assertTrue(f(datetime.utcnow() + timedelta(hours=3)).startswith('in '))
        self.assertEqual(f(None), '?')


class HiddenCountLinkTests(unittest.TestCase):
    """Second first-time-user test, finding 11 (dev/changelog/1291): "(3 hidden)" on the
    Accounts list and the account page said nothing about what hid them."""

    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)
        self.acct = _account('Northwind', channel_count=48)
        self.acct.hidden_channel_count = 3
        db.session.commit()

    def test_both_pages_link_the_count_to_hide_rules_and_say_what_hides_a_channel(self):
        client = self.t.app.test_client()
        for url in ('/accounts', f'/accounts/{self.acct.id}'):
            html = client.get(url).get_data(as_text=True)
            links = re.findall(r'<a class="hidden-link[^"]*" href="([^"]+)" data-tip="([^"]+)">'
                               r'3 hidden</a>', html)
            self.assertTrue(links, url)
            for href, tip in links:
                self.assertEqual(href, '/channels/hide-rules')
                self.assertIn('hide rule', tip)
                self.assertIn('Hide channel', tip)


class PresetColorTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-10-26 08:57:29 AM: the account and tag pickers offered "Green"
    and "Teal" two degrees of hue apart, and an "Orange" that read as pink."""

    @staticmethod
    def _hue(hexval):
        r, g, b = (int(hexval[i:i + 2], 16) / 255 for i in (1, 3, 5))
        return colorsys.rgb_to_hsv(r, g, b)[0] * 360

    def test_no_two_swatches_share_a_hue(self):
        from app.ui_constants import PRESET_COLORS
        for (a, la), (b, lb) in itertools.combinations(PRESET_COLORS, 2):
            gap = abs(self._hue(a) - self._hue(b))
            self.assertGreaterEqual(min(gap, 360 - gap), 15, f'{la} {a} and {lb} {b}')

    def test_no_vivid_swatch_shares_a_hue_with_a_status_color(self):
        """An account or tag color sits beside status badges and alerts everywhere, so a
        red, orange, yellow, green or blue swatch reads as a warning or an OK. A muted
        swatch (dark, or nearly gray) reads as brown or gray whatever its hue."""
        from app.ui_constants import PRESET_COLORS
        with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as f:
            css = f.read()
        status = {}
        for token in ('ok', 'bad', 'warn', 'accent', 'band-good', 'band-fair'):
            status[token] = re.search(rf'--{token}:\s*(#[0-9a-fA-F]{{6}})', css).group(1)
        for hexval, label in PRESET_COLORS:
            r, g, b = (int(hexval[i:i + 2], 16) / 255 for i in (1, 3, 5))
            _h, sat, val = colorsys.rgb_to_hsv(r, g, b)
            if sat < 0.2 or val < 0.6:
                continue
            for token, tok_hex in status.items():
                gap = abs(self._hue(hexval) - self._hue(tok_hex))
                self.assertGreaterEqual(min(gap, 360 - gap), 20,
                                        f'{label} {hexval} reads as --{token} {tok_hex}')

    def test_the_built_in_tags_are_not_status_colored(self):
        """The seeded live and new tags shipped red and green."""
        from app.ui_constants import PRESET_COLORS
        with open(os.path.join(REPO, 'app', '__init__.py'), encoding='utf-8') as f:
            src = f.read()
        seed_fn = src[src.index('def _seed_default_tags'):]
        seed_fn = seed_fn[:seed_fn.index('\ndef ')]
        self.assertNotIn('#f85149', seed_fn)
        self.assertNotIn('#3fb950', seed_fn)
        for label in re.findall(r"preset_color\('(\w+)'\)", seed_fn):
            self.assertIn(label, [name for _h, name in PRESET_COLORS])


class AddFirstAccountTests(unittest.TestCase):
    """Adding the first account, as a first-time user met it (dev/changelog/1272,
    `dev/docs/UX-first-time-user-2026-10.md` findings 11-15): a provider sends a server,
    a username and a password, the form must read as asking for exactly that, and what
    happens next must be said where the user lands. Add account is a dialog drawn by
    static/js/account-modal.js::openAddAccount since dev/changelog/2077."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _dialog(self):
        src = open(os.path.join(REPO, 'static', 'js', 'account-modal.js')).read()
        return src[src.index('function openAddAccount'):]

    def _boot(self):
        html = self.client.get('/accounts').get_data(as_text=True)
        m = re.search(r'<script type="application/json" id="acct-add-data">(.*?)</script>', html, re.S)
        self.assertIsNotNone(m, 'the list page carries the dialog\'s choices')
        return json.loads(m.group(1))

    def test_the_dialog_starts_on_xtream_described_as_what_a_provider_sends(self):
        js = self._dialog()
        self.assertIn("let type = 'xtream';", js)
        self.assertLess(js.index('data-aa-type="xtream"'), js.index('data-aa-type="m3u"'))
        self.assertIn('a server address, a username and a password: that is Xtream Codes', js)
        self.assertIn("label: 'Server'", js)
        self.assertNotIn('Base URL', js)

    def test_the_password_is_asked_for(self):
        js = self._dialog()
        self.assertIn("if (v.account_type === 'xtream' && !v.password) return 'Password is required.';", js)

    def test_the_help_text_names_no_config_key(self):
        """Finding 13, the Add account half only: Settings keeps its keys beside each label
        on purpose. Here they read as developer text, so a default says "(Settings)"."""
        js = self._dialog()
        for key in ('sync.url_normalization', 'sync.sync_interval_hours',
                    'accounts.default_max_connections'):
            self.assertNotIn(key, js, key)
        self.assertIn('(Settings)', js)

    def test_the_dialog_explains_the_guide_and_what_can_be_left_alone(self):
        js = self._dialog()
        self.assertIn("label: 'TV guide (EPG) URL'", js)
        self.assertIn("Logins and EPG sources can be added later, on the account\\'s page.", js)

    def test_the_normalization_choice_names_the_global_default_and_shows_every_mode(self):
        """The "Use global default" choice said nothing about which mode that is, and the
        only example appeared after picking a mode. See each form opens the table."""
        boot = self._boot()
        self.assertEqual(boot['norm_options'][0]['value'], '')
        self.assertRegex(boot['norm_options'][0]['label'],
                         r'Use global default \((Disabled|MPEG-TS without live|'
                         r'MPEG-TS with live|HLS)\)')
        self.assertIn(['MPEG-TS without live', 'http://example.com/live/AAA/BBB/1.m3u8',
                       'http://example.com/AAA/BBB/1'], boot['norm_table'])
        self.assertIn(['MPEG-TS with live', 'http://example.com/AAA/BBB/1',
                       'http://example.com/live/AAA/BBB/1.ts'], boot['norm_table'])
        self.assertIn(['HLS', 'http://example.com/AAA/BBB/1',
                       'http://example.com/live/AAA/BBB/1.m3u8'], boot['norm_table'])
        self.assertIn('data-aa-norm-table', self._dialog())

    def test_the_global_default_label_follows_the_setting(self):
        from app.routes.accounts import _norm_options
        # The default carries its mode's example, which the Settings tab shows under the
        # choice (dev/changelog/2075).
        self.assertEqual(_norm_options({'sync': {'url_normalization': 'hls'}})[0],
                         ('', 'Use global default (HLS)', 'http://example.com/live/AAA/BBB/1.m3u8'))
        self.assertEqual(_norm_options({})[0][1], 'Use global default (Disabled)')

    def test_an_xtream_account_needs_a_password_to_be_added(self):
        """dev/docs/BUGS.md 2026-10-22 10:19:01 PM."""
        base = {'name': 'No Pass', 'account_type': 'xtream', 'base_url': 'http://x.test',
                'username': 'u', 'color': '#58a6ff', 'sync_enabled': True}
        res = self.client.post('/api/accounts', json=base)
        self.assertEqual(res.status_code, 400)
        self.assertIn('Password is required.', res.get_json()['error'])
        self.assertEqual(Account.query.filter_by(name='No Pass').count(), 0)

        res = self.client.post('/api/accounts', json={**base, 'password': 'p'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Account.query.filter_by(name='No Pass').count(), 1)

    def test_the_added_toast_says_when_the_first_sync_starts_and_where_sync_now_is(self):
        """Finding 11: the toast said "Click Sync Now" where there was no such button. It
        also did not say a sync was already coming. The toast lands on the account's page,
        whose header holds Sync now (dev/changelog/2077)."""
        res = self.client.post('/api/accounts', json={
            'name': 'Fresh', 'account_type': 'xtream', 'base_url': 'http://x.test',
            'username': 'u', 'password': 'p', 'color': '#58a6ff', 'sync_enabled': True})
        body = res.get_json()
        self.assertNotIn('Click Sync Now', body['message'])
        self.assertIn('Its first sync starts', body['message'])
        self.assertIn('press Sync now', body['message'])
        self.assertEqual(body['url'], f"/accounts/{body['id']}")

    def test_the_provider_choice_puts_the_new_account_on_it(self):
        """Add account's Provider: None, one of yours, or New provider... with its name
        (mockup 100, dev/changelog/2077)."""
        from app.database import Provider
        base = {'account_type': 'm3u', 'color': '#58a6ff'}
        res = self.client.post('/api/accounts', json={**base, 'name': 'Alone', 'm3u_url': 'http://a.test/1.m3u',
                                                      'provider': ''})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertIsNone(Account.query.filter_by(name='Alone').one().provider_id)

        res = self.client.post('/api/accounts', json={**base, 'name': 'First', 'm3u_url': 'http://a.test/2.m3u',
                                                      'provider': 'new', 'provider_name': 'Harbor'})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        harbor = Provider.query.filter_by(name='Harbor').one()
        self.assertEqual(Account.query.filter_by(name='First').one().provider_id, harbor.id)
        self.assertIn('new provider "Harbor"', res.get_json()['message'])

        res = self.client.post('/api/accounts', json={**base, 'name': 'Second', 'm3u_url': 'http://a.test/3.m3u',
                                                      'provider': str(harbor.id)})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertEqual(Account.query.filter_by(name='Second').one().provider_id, harbor.id)
        self.assertIn('It is on Harbor.', res.get_json()['message'])

    def test_a_bad_provider_choice_adds_nothing(self):
        from app.account_links import create_provider
        create_provider('Harbor', [])
        db.session.commit()
        base = {'name': 'Nope', 'account_type': 'm3u', 'm3u_url': 'http://a.test/x.m3u'}
        for choice, words in (({'provider': 'new', 'provider_name': 'harbor'}, 'already exists'),
                              ({'provider': 'new', 'provider_name': '  '}, 'Give the provider a name'),
                              ({'provider': '99999'}, 'no longer exists'),
                              ({'provider': 'banana'}, 'Pick a provider')):
            with self.subTest(choice=choice):
                res = self.client.post('/api/accounts', json={**base, **choice})
                self.assertEqual(res.status_code, 400)
                self.assertIn(words, res.get_json()['error'])
        self.assertEqual(Account.query.filter_by(name='Nope').count(), 0)

    def test_joining_a_provider_asks_the_lineup_question_before_anything_is_made(self):
        """The accounts already on the provider get another account, which can make one of
        them a list (lineup_conversion.joining()); util.js::jsonFetch asks and sends again."""
        from app.account_links import create_provider
        there = seed.make_account(name='There')
        db.session.commit()
        harbor, _ = create_provider('Harbor', [there.id])
        db.session.commit()
        body = {'name': 'New', 'account_type': 'm3u', 'm3u_url': 'http://a.test/n.m3u',
                'provider': str(harbor.id)}
        question = {'error': 'Nothing was changed.', 'becomes_lineup': {'account_id': there.id}}
        with mock.patch('app.lineup_conversion.ask_first', return_value=question) as ask:
            res = self.client.post('/api/accounts', json=body)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json(), question)
        self.assertEqual(ask.call_args.args[1], there.id)
        self.assertEqual(Account.query.filter_by(name='New').count(), 0)

    def test_a_provider_step_that_breaks_still_answers_for_the_account_it_made(self):
        """A 500 after the account exists would invite a second press, and a second account."""
        from app.account_links import create_provider
        harbor, _ = create_provider('Harbor', [])
        db.session.commit()
        with mock.patch('app.account_links.move_account_provider', side_effect=RuntimeError('boom')):
            res = self.client.post('/api/accounts', json={
                'name': 'Made', 'account_type': 'm3u', 'm3u_url': 'http://a.test/m.m3u',
                'provider': str(harbor.id)})
        self.assertEqual(res.status_code, 200)
        self.assertIn('could not go on the provider', res.get_json()['message'])
        self.assertEqual(Account.query.filter_by(name='Made').count(), 1)

    def test_an_unknown_account_type_adds_nothing(self):
        res = self.client.post('/api/accounts', json={
            'name': 'Odd', 'account_type': 'Xtream', 'base_url': 'http://x.test',
            'username': 'u', 'password': 'p'})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Account.query.filter_by(name='Odd').count(), 0)

    def test_the_list_offers_the_providers_with_their_counts(self):
        from app.account_links import create_provider
        a = seed.make_account(name='On it')
        db.session.commit()
        create_provider('Harbor', [a.id])
        db.session.commit()
        self.assertIn({'id': a.provider_id, 'name': 'Harbor', 'accounts': 1}, self._boot()['providers'])

    def test_accounts_new_opens_the_dialog(self):
        res = self.client.get('/accounts/new')
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.headers['Location'].endswith('/accounts?add=1'))
        self.assertEqual(self.client.post('/accounts/new').status_code, 405)

    def test_the_toast_reads_the_scheduled_time(self):
        from app.routes.accounts import _added_message
        on = seed.make_account(name='Soon')
        on.next_sync_at = datetime.utcnow() + timedelta(seconds=50)
        off = seed.make_account(name='Off')
        off.sync_enabled = False
        db.session.commit()
        self.assertIn('Its first sync starts in about a minute', _added_message(on.id, 'Soon'))
        message = _added_message(off.id, 'Off')
        self.assertIn('Automatic sync is off', message)
        self.assertNotIn('first sync starts', message)

    def test_the_list_row_tells_the_dialog_whether_the_account_ever_synced(self):
        """dev/docs/BUGS.md 2026-10-22 10:19:00 PM: the Sync now dialog skips its
        skip-the-next-sync question for an account that has never synced."""
        never = _account('Never', 'UNSYNCED')
        synced = _account('Synced', 'OK', last_sync_at=datetime.utcnow() - timedelta(hours=1))
        db.session.commit()
        html = self.client.get('/accounts').get_data(as_text=True)

        def prompt(account):
            row = html.split(f'data-acct="{account.id}"')[1]
            raw = re.search(r'data-sync-prompt="([^"]*)"', row).group(1)
            return json.loads(raw.replace('&#34;', '"'))

        self.assertIs(prompt(never)['never_synced'], True)
        self.assertIs(prompt(synced)['never_synced'], False)


class KebabMenuFontTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-11-27: the account page's Hosts, Logins and EPG kebabs sit in a
    `.tbl .num` cell, whose monospace font and tabular figures the open menu inherited."""

    def setUp(self):
        with open(os.path.join(REPO, 'static', 'css', 'style.css')) as fh:
            self.css = fh.read()

    def test_a_menu_sets_its_own_font(self):
        base = re.search(r'^\.menu \{(.*?)\}', self.css, re.S | re.M)
        self.assertIsNotNone(base)
        self.assertIn('font-family: var(--font)', base.group(1))
        self.assertIn('font-variant-numeric: normal', base.group(1))

    def test_the_account_pages_kebabs_sit_in_the_row_menu_cell(self):
        # A table's kebab is in its .pc-menu cell (design/standard.md 4.10, dev/changelog/2075),
        # never a .num one; the font rule above holds wherever a menu lands.
        with open(os.path.join(REPO, 'templates', 'account_detail.html')) as fh:
            html = fh.read()
        self.assertNotRegex(html, r'<td class="num">\s*<span class="menu-wrap">')
        self.assertRegex(html, r'<td class="pc-menu row-menu">\s*<span class="menu-wrap">')


if __name__ == '__main__':
    unittest.main()


class LiveRegionCountTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-11-20: the account page's live refresh swapped a card's body but
    not its head, so a count in the heading (Activity 97) went stale beside a list that had
    grown (All 98). A card whose body is a live region and whose head carries a count must
    have its head refreshed too."""

    def test_every_counted_head_of_a_live_body_is_live(self):
        with open(os.path.join(REPO, 'templates', 'account_detail.html'), encoding='utf-8') as f:
            template = f.read()
        with open(os.path.join(REPO, 'static', 'js', 'account-detail.js'), encoding='utf-8') as f:
            script = f.read()
        block = re.search(r'const LIVE_REGIONS = \[(.*?)\];', script, re.S).group(1)
        live = set(re.findall(r"'#([\w-]+)'", block))
        cards = re.findall(r'<div class="card-head"( id="[\w-]+")?><h2>(.*?)</h2>.*?'
                           r'<div (?:class="[\w -]+" )?id="([\w-]+-body)"', template, re.S)
        self.assertGreaterEqual(len(cards), 6, 'the card pattern no longer matches the page')
        checked = 0
        for head_id, heading, body_id in cards:
            if body_id not in live or 'class="cnt"' not in heading:
                continue
            checked += 1
            with self.subTest(body=body_id):
                head = re.search(r'id="([\w-]+)"', head_id or '')
                self.assertIsNotNone(head, f'the head over #{body_id} has no id')
                self.assertIn(head.group(1), live)
        self.assertGreaterEqual(checked, 4)
