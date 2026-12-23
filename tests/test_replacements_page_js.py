"""Tier 0 - the Replacements page's list, driven in a real DOM.

The page is a plain table (static/js/plain-table.js, design/standard.md 4.11 to 4.13, mockup
100): headings that sort it, a search and + Filter with Status (Ready, Needs a choice, No
match), Account and Group, an Account column in place of the account bands, and a bulk bar that
appears once a row is ticked, with Accept selected and no Accept all. A row's state comes from
the chosen target account and the person's picks, so it is worked out in the page's script;
the server markup cannot show it.

tests/support/replacements_page.mjs runs the shipped util.js, sort-menu.js, filter-bar.js,
plain-table.js and replacements.js against the page the Flask app really rendered, with the
accept request faked and recorded; every assertion lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_replacements_page_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.database import AccountSyncLog  # noqa: E402
from tests.support import make_test_app, seed  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'replacements_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None
_IDS = {}


def _seed():
    """One account, synced an hour ago, and four channels in groups its sync did not list:

    - ESPN: one listed channel carries its stream id, so it is Ready.
    - TNT: two listed channels carry its stream id, so it Needs a choice.
    - CNN: nothing carries its stream id, so it has No match.
    - FS1: ready too, in a second group.
    """
    now = datetime.utcnow().replace(microsecond=0)
    start = now - timedelta(hours=1)
    acct = seed.make_account(name='Account A')
    acct.last_sync_at = start + timedelta(minutes=5)
    db.session.add(AccountSyncLog(account_id=acct.id, started_at=start,
                                  completed_at=start + timedelta(minutes=5), status='SUCCESS'))
    db.session.flush()

    def old(name, psid):
        ch = seed.make_channel(acct, name=name)
        ch.provider_stream_id = psid
        ch.last_seen_at = start - timedelta(hours=3)
        db.session.flush()
        return ch

    def new(name, psid):
        ch = seed.make_channel(acct, name=name)
        ch.provider_stream_id = psid
        ch.last_seen_at = start + timedelta(minutes=1)
        db.session.flush()
        return ch

    espn, tnt, cnn, fs1 = old('ESPN', '1001'), old('TNT', '2002'), old('CNN', '3003'), old('FS1', '4004')
    new('ESPN HD', '1001')
    new('TNT HD', '2002')
    new('TNT East', '2002')
    new('FS1 HD', '4004')
    seed.make_group(name='Sports', members=[espn, tnt, cnn])
    seed.make_group(name='Fox', members=[fs1])
    db.session.commit()
    return {'espn': espn.id, 'tnt': tnt.id, 'cnn': cnn.id, 'fs1': fs1.id}


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app(csrf=False)
    tmp = tempfile.mkdtemp(prefix='replacements_page_js_')
    try:
        with t.app.app_context():
            _IDS.update(_seed())
        resp = t.app.test_client().get('/channels/replacements')
        if resp.status_code != 200:
            raise AssertionError(f'/channels/replacements answered {resp.status_code}')
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(resp.get_data(as_text=True))
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        _RESULT = json.loads(proc.stdout)
        return _RESULT
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class ReplacementsTableTests(unittest.TestCase):

    def _view(self, name):
        got = _observe()[name]
        self.assertNotIn('error', got, got.get('error'))
        return got

    def _names(self, v):
        return sorted(r['old'] for r in v['rows'])

    def test_every_row_is_listed_with_its_account_in_a_column_not_a_band(self):
        v = self._view('boot')
        self.assertEqual(self._names(v), ['CNN', 'ESPN', 'FS1', 'TNT'])
        self.assertEqual(v['errors'], [])
        self.assertFalse(v['has_scope_bands'])
        self.assertTrue(all('Account A' in r['acct'] for r in v['rows']))
        self.assertIn('Account', v['headings'])
        self.assertEqual(v['count'], '4')
        self.assertEqual(v['stats'], '2 ready · 1 need a choice · 1 no match · in 2 merged channels')

    def test_the_bulk_bar_stays_away_until_a_row_is_ticked_and_there_is_no_accept_all(self):
        v = self._view('boot')
        self.assertTrue(v['bulk_hidden'])
        self.assertFalse(v['has_accept_all'])

    def test_a_phone_card_has_its_cells(self):
        """design/standard.md 4.10: the name is the card's main cell, the replacement its chips
        cell, the button its menu cell; the checkbox leads."""
        cells = self._view('boot')['rows'][0]['cells']
        self.assertEqual(len(cells), 7)
        self.assertIn('pc-lead', cells[0])
        self.assertIn('pc-main', cells[1])
        self.assertIn('pc-chips', cells[4])
        self.assertIn('pc-menu', cells[6])

    def test_status_is_a_filter(self):
        self.assertEqual(self._names(self._view('ready_only')), ['ESPN', 'FS1'])
        self.assertEqual(self._names(self._view('needs_a_choice')), ['TNT'])
        self.assertEqual(self._names(self._view('no_match')), ['CNN'])

    def test_only_a_ready_row_has_an_accept_button(self):
        rows = {r['old']: r['accept'] for r in self._view('boot')['rows']}
        self.assertEqual(rows, {'CNN': False, 'ESPN': True, 'FS1': True, 'TNT': False})

    def test_accept_selected_sends_the_ready_rows_and_says_it_passed_over_the_rest(self):
        v = self._view('accept_selected')
        self.assertFalse(v['before']['bulk_hidden'])
        self.assertEqual(v['before']['bulk'], '2 selected')
        self.assertEqual(len(v['calls']), 1)
        call = v['calls'][0]
        self.assertEqual(call['url'], '/api/replacements/accept')
        self.assertEqual(len(call['body']['pairs']), 1)
        self.assertIn('Replaced 1 channel; 1 ticked channel still needs a choice or has no match', v['toast'] or '')
        # The accepted row leaves; the one passed over stays, still ticked.
        self.assertEqual(len(v['after']['rows']), 3)
        self.assertEqual(v['after']['bulk'], '1 selected')

    def test_select_all_takes_every_row_the_filter_lets_through(self):
        v = self._view('select_all_under_a_filter')
        self.assertEqual(v['bulk'], '2 selected')
        self.assertEqual(v['picked'], 2)

    def test_the_list_opens_on_a_group_when_the_address_names_one(self):
        """A group's page links here with ?group=, which the route hands the script."""
        v = self._view('group_start')
        self.assertEqual(self._names(v), ['FS1'])
        self.assertEqual(len(v['chips']), 1)
        self.assertIn('Fox', v['chips'][0])

    def test_an_account_says_when_it_last_synced_on_a_desktop_row_and_a_phone_card(self):
        v = self._view('account_cell')
        self.assertIn('last synced', v['acct'])
        self.assertIn('last synced', v['phone_fact'])

    def test_the_menus_count_follows_an_accept(self):
        """base.html's Replacements link carries the number of rows still waiting."""
        v = self._view('single_accept')
        self.assertEqual(v['nav'], '3')
        self.assertFalse(v['nav_hidden'])

    def test_the_rows_accept_button_sends_that_one_pair(self):
        v = self._view('single_accept')
        self.assertEqual(len(v['calls']), 1)
        self.assertEqual(len(v['calls'][0]['body']['pairs']), 1)
        self.assertEqual(len(v['after']['rows']), 3)


class RemoveFromGroupTests(unittest.TestCase):
    """A channel nothing replaces can be taken out of its groups from here, through each
    group's own remove route, so the group's guard still asks (dev/changelog/2201)."""

    def _view(self, name):
        v = _observe()[name]
        if 'error' in v:
            self.fail(v['error'])
        return v

    def test_the_bulk_bar_offers_it(self):
        v = self._view('remove_no_match')
        self.assertEqual(v['label'], 'Remove from merged channel')
        self.assertIn('1 channel will leave "Sports"', v['dialog'])
        self.assertIn('Delete missing channels', v['dialog'])

    def test_it_goes_through_the_groups_remove_route(self):
        v = self._view('remove_no_match')
        ids = _IDS
        self.assertEqual(len(v['calls']), 1)
        self.assertRegex(v['calls'][0]['url'], r'^/api/channel-groups/\d+/members/remove$')
        self.assertEqual(v['calls'][0]['body'], {'channel_ids': [ids['cnn']]})

    def test_the_channel_leaves_the_list_and_the_menus_count(self):
        v = self._view('remove_no_match')
        self.assertNotIn('CNN', [r['old'] for r in v['after']['rows']])
        self.assertEqual(v['nav'], '3')
        self.assertIn('Removed 1 channel from 1 merged channel', v['toast'] or '')

    def test_the_groups_guard_asks_first_and_is_answered(self):
        v = self._view('remove_asks_first')
        self.assertIn('would have no channel left to record from', v['second'])
        self.assertIn('2 scheduled recordings are cancelled', v['second'])
        self.assertEqual([c['body'].get('confirm') for c in v['calls']], [None, True])
        self.assertNotIn('CNN', [r['old'] for r in v['after']['rows']])

    def test_a_ticked_channel_with_a_match_is_passed_over_and_named(self):
        v = self._view('remove_passes_over_a_match')
        self.assertIn('1 other ticked channel is left as it is', v['dialog'])
        self.assertEqual([c['body'] for c in v['calls']], [{'channel_ids': [_IDS['cnn']]}])
        self.assertIn('ESPN', [r['old'] for r in v['after']['rows']])
        self.assertIn('1 other ticked channel left as it was', v['toast'] or '')


if __name__ == '__main__':
    unittest.main()
