"""Tier 0 - the Hide channels page's list and its Account filter, driven in a real DOM.

The rules are a plain table (static/js/plain-table.js) and + Filter holds Status, Type and
Account. "Account is X" lists X's own rules and no others - a rule for every account is the
value "Every account" - with Matches counted on X alone, and the big numbers above follow it
(dev/changelog/1678 made the account pills count per account; mockup 100's answer, "One
account should be just that account", made the list X's own rules). All of it is
client-side rendering, so the server markup cannot show it.

tests/support/hide_rules_page.mjs runs the shipped util.js, sort-menu.js, filter-bar.js,
plain-table.js and hide-rules.js against the page the Flask app really rendered and reports;
every assertion lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_hide_rules_page_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import channel_hiding, db  # noqa: E402
from app.database import (  # noqa: E402
    ChannelHideRule, HIDE_TARGET_CATEGORY_EXACT, HIDE_TARGET_CATEGORY_GLOB,
    HIDE_TARGET_LINEUP_REPEAT, HIDE_TARGET_NAME_GLOB)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'hide_rules_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _seed():
    """Three accounts and four rules:

    - `AR|*`, every account: Alpha 2 hidden, Beta 1 kept visible (in the guide).
    - `US| *` (category), every account: Gamma 1 hidden.
    - `UK| News` (exact), Alpha only: Alpha 1 hidden.
    - `ZZ*`, Gamma only, switched off, never counted by account (a pass that has not run since
      it was saved).
    """
    ChannelHideRule.query.delete()
    alpha = seed.make_account(name='Alpha')
    beta = seed.make_account(name='Beta')
    gamma = seed.make_account(name='Gamma')
    seed.make_channel(alpha, name='AR| One', category_name='AR| News')
    seed.make_channel(alpha, name='AR| Two', category_name='AR| News')
    seed.make_channel(alpha, name='BBC', category_name='UK| News')
    seed.make_channel(beta, name='AR| Three', category_name='AR| News', in_guide=True)
    seed.make_channel(gamma, name='CNN', category_name='US| News')
    rules = [ChannelHideRule(target=HIDE_TARGET_NAME_GLOB, pattern='AR|*'),
             ChannelHideRule(target=HIDE_TARGET_CATEGORY_GLOB, pattern='US| *'),
             ChannelHideRule(target=HIDE_TARGET_CATEGORY_EXACT, pattern='UK| News',
                             account_id=alpha.id),
             ChannelHideRule(target=HIDE_TARGET_NAME_GLOB, pattern='ZZ*', account_id=gamma.id,
                             enabled=False)]
    db.session.add_all(rules)
    db.session.flush()
    channel_hiding.recompute()
    channel_hiding.refresh_rule_stats()
    rules[3].account_counts = None
    db.session.commit()
    return {'accounts': {'Alpha': alpha.id, 'Beta': beta.id, 'Gamma': gamma.id},
            'rules': {r.pattern: r.id for r in rules}}


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='hide_rules_page_js_')
    try:
        with t.app.app_context():
            ids = _seed()
        resp = t.app.test_client().get('/channels/hide-rules')
        if resp.status_code != 200:
            raise AssertionError(f'/channels/hide-rules answered {resp.status_code}')
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(resp.get_data(as_text=True))
        with open(os.path.join(tmp, 'ids.json'), 'w', encoding='utf-8') as f:
            json.dump(ids, f)
        resp = t.app.test_client().get(
            '/channels/hide-rules?new=category_exact&pattern=UK%7C%20News')
        with open(os.path.join(tmp, 'prefill.html'), 'w', encoding='utf-8') as f:
            f.write(resp.get_data(as_text=True))
        with t.app.app_context():
            db.session.add(ChannelHideRule(target=HIDE_TARGET_LINEUP_REPEAT, pattern='20'))
            db.session.commit()
        resp = t.app.test_client().get('/channels/hide-rules')
        with open(os.path.join(tmp, 'headings.html'), 'w', encoding='utf-8') as f:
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
class AccountFilterTests(unittest.TestCase):

    def _view(self, name):
        got = _observe()[name]
        self.assertNotIn('error', got, got.get('error'))
        self.assertEqual(got['errors'], [], name)
        return got

    def _matches(self, view):
        return {r['pattern']: (r['matches'], r['kept']) for r in view['rows']}

    def test_with_no_filter_every_rule_shows_its_total(self):
        v = self._view('boot')
        self.assertEqual(self._matches(v), {
            'AR|*': ('3', '+1 kept visible'), 'US| *': ('1', None),
            'UK| News': ('1', None), 'ZZ*': ('0', None)})
        self.assertEqual(v['chips'], [])

    def test_the_numbers_open_on_what_the_server_rendered(self):
        """Server-rendered first paint equals the nothing-filtered state JS draws, except
        for the line under Rules enabled, which the page's own script writes."""
        v = self._view('boot')
        served = dict(v['tiles_served'], rules_sub=v['tiles']['rules_sub'])
        self.assertEqual(v['tiles'], served)
        self.assertEqual((v['tiles']['hidden'], v['tiles']['deferred'], v['tiles']['offered'],
                          v['tiles']['rules_on'], v['tiles']['rules']), ('4', '1', '1', '3', '4'))
        self.assertEqual(v['tiles']['rules_sub'], 'every rule')

    def test_a_phone_card_keeps_a_rules_pieces_and_its_matches_line(self):
        """design/standard.md 4.10: the Type cell is the card's chips, the Pattern its name,
        the menu its own; the Matches column's number and kept-visible note go on a line in the
        name's cell, since a card shows no other column, and a rule not counted by account says
        so rather than reading "Hides 0"."""
        v = self._view('two_accounts')
        zz = next(r for r in v['rows'] if r['pattern'] == 'ZZ*')
        self.assertEqual(zz['card'], 'Not counted by account yet')
        boot = self._view('boot')
        ar = next(r for r in boot['rows'] if r['pattern'] == 'AR|*')
        self.assertEqual(ar['card'], 'Hides 3 +1 kept visible')
        for r in boot['rows']:
            self.assertEqual(len(r['cells']), 6)
            self.assertIn('pc-chips', r['cells'][0])
            self.assertIn('pc-main', r['cells'][1])
            self.assertIn('pc-menu', r['cells'][5])
            self.assertEqual(r['card_switches'], 1)
        self.assertIn('pcard', _observe()['table_class']['cls'])

    def test_is_not_an_account_counts_every_other_account(self):
        v = self._view('not_alpha')
        self.assertEqual(sorted(r['pattern'] for r in v['rows']), ['AR|*', 'US| *', 'ZZ*'])
        t = v['tiles']
        # Beta and Gamma: 0 + 1 hidden, 1 kept visible, 2 channels.
        self.assertEqual((t['hidden'], t['deferred'], t['offered']), ('1', '1', '1'))
        self.assertEqual(t['hidden_sub'], 'channels on Beta and Gamma')

    def test_a_phone_rows_menu_is_the_bottom_sheet(self):
        """design/standard.md 4.10: on a phone a kebab opens the bottom sheet, not a floating
        popover, and a tap on Delete rule runs the page's own delete confirm."""
        v = self._view('phone_menu')
        self.assertFalse(v['popover_open'])
        self.assertIn('Delete rule', v['acts'])
        self.assertEqual(v['confirm'], ['Delete rule'])
        self.assertTrue(v['title'])

    def test_a_disabled_rule_is_a_dim_row(self):
        rows = {r['pattern']: r['dim'] for r in self._view('boot')['rows']}
        self.assertEqual(rows, {'AR|*': False, 'US| *': False, 'UK| News': False, 'ZZ*': True})

    def test_an_account_lists_its_own_rules_and_no_others(self):
        v = self._view('one_account')
        self.assertEqual(self._matches(v), {'UK| News': ('1', None)})
        tip = v['rows'][0]['tip']
        self.assertEqual(tip, '1 of 3 channels on Alpha')

    def test_an_account_with_no_rules_of_its_own_lists_none(self):
        v = self._view('account_without_rules')
        self.assertEqual(v['rows'], [])
        self.assertEqual((v['tiles']['hidden'], v['tiles']['deferred']), ('0', '1'))

    def test_an_account_rescopes_the_numbers(self):
        t = self._view('one_account')['tiles']
        self.assertEqual((t['hidden'], t['deferred'], t['offered'], t['rules_on'], t['rules']),
                         ('3', '0', '0', '1', '1'))
        self.assertFalse(t['deferred_warn'])
        self.assertEqual((t['hidden_sub'], t['offered_sub'], t['rules_sub']),
                         ('channels on Alpha', 'channels on Alpha', 'the rules the list shows'))

    def test_two_accounts_are_summed(self):
        v = self._view('two_accounts')
        self.assertEqual(self._matches(v), {'UK| News': ('1', None), 'ZZ*': ('-', None)})
        t = v['tiles']
        self.assertEqual((t['hidden'], t['offered'], t['rules_on'], t['rules']), ('4', '0', '1', '2'))
        self.assertEqual(t['hidden_sub'], 'channels on Alpha and Gamma')

    def test_every_account_lists_the_all_accounts_rules_at_their_totals(self):
        v = self._view('every_account')
        self.assertEqual(self._matches(v), {'AR|*': ('3', '+1 kept visible'), 'US| *': ('1', None)})
        t = v['tiles']
        self.assertEqual((t['hidden'], t['offered'], t['hidden_sub']),
                         ('4', '1', 'channels on every account'))

    def test_an_account_beside_every_account_counts_the_all_accounts_rules_on_that_account(self):
        v = self._view('alpha_and_every_account')
        self.assertEqual(self._matches(v), {'AR|*': ('2', None), 'US| *': ('0', None),
                                            'UK| News': ('1', None)})
        tip = next(r['tip'] for r in v['rows'] if r['pattern'] == 'AR|*')
        self.assertEqual(tip, '2 of 3 channels on Alpha')

    def test_a_rule_never_counted_by_account_says_so_rather_than_zero(self):
        v = self._view('two_accounts')
        row = next(r for r in v['rows'] if r['pattern'] == 'ZZ*')
        self.assertEqual(row['matches'], '-')
        self.assertIn('Not counted by account yet', row['tip'])

    def test_status_and_type_are_filters(self):
        self.assertEqual([r['pattern'] for r in self._view('disabled')['rows']], ['ZZ*'])
        self.assertEqual([r['pattern'] for r in self._view('by_type')['rows']], ['UK| News'])
        self.assertEqual((self._view('disabled')['tiles']['rules_on'],
                          self._view('disabled')['tiles']['rules']), ('0', '1'))

    def test_clearing_the_filter_puts_the_totals_back(self):
        v = self._view('cleared')
        boot = self._view('boot')
        self.assertEqual(v['chips'], [])
        self.assertEqual(v['rows'], boot['rows'])
        self.assertEqual(v['tiles'], boot['tiles'])

    def test_a_rule_that_hides_everything_is_switched_on_after_asking(self):
        """dev/docs/BUGS.md 2026-12-07 @ 04:03:42 PM ET: switching on a rule that hides its
        whole scope showed the API's "Send confirm to save it anyway" as an error, and nothing
        on the page could send `confirm`, so the rule could only be deleted and made again."""
        v = _observe()['toggle_confirmed']
        self.assertEqual(v['errors'], [])
        self.assertEqual(v['title'], 'Turn on a rule that hides everything?')
        self.assertIn('all 5 of them', v['body'])
        self.assertNotIn('Send confirm', v['body'])
        self.assertEqual(v['buttons'], ['Cancel', 'Turn on'])
        self.assertEqual([c['body'] for c in v['calls']],
                         [{'enabled': True}, {'enabled': True, 'confirm': True}])
        self.assertTrue(v['checked'])

    def test_cancelling_leaves_the_rule_off(self):
        v = _observe()['toggle_cancelled']
        self.assertEqual(v['errors'], [])
        self.assertEqual(len(v['calls']), 1)
        self.assertFalse(v['checked'])

    def test_matches_sorts_on_the_scoped_count(self):
        v = self._view('sorted_by_matches')
        # The column starts most first; the second click reverses it.
        self.assertEqual(v['first'], ['AR|*', 'UK| News', 'US| *'])
        self.assertEqual(v['second'], ['US| *', 'UK| News', 'AR|*'])



@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class OpenedWithARuleTests(unittest.TestCase):
    """Another page's "Hide this category..." opens the page with the rule filled in
    (dev/changelog/2233)."""

    def test_the_form_opens_filled_in_and_says_what_it_would_hide(self):
        got = _observe()['prefilled']
        self.assertEqual(got['errors'], [])
        self.assertEqual(got['title'], 'Add rule - a whole category')
        self.assertEqual((got['pattern'], got['account'], got['label']),
                         ('UK| News', '', 'Category'))
        self.assertEqual(got['calls'], [{
            'url': '/api/channel-hide-rules/preview', 'method': 'POST',
            'body': {'target': 'category_exact', 'account_id': None, 'pattern': 'UK| News'}}])
        self.assertIn('1 matched in all accounts', got['headline'])
        self.assertEqual(got['lineups'], '3 lineup lines (2 channels) in Curated')
        self.assertIs(got['save_disabled'], False)

    def test_the_address_loses_the_rule_so_a_reload_does_not_open_it_again(self):
        self.assertEqual(_observe()['prefilled']['search'], '')

    def test_a_preview_that_answers_during_the_save_leaves_save_off(self):
        got = _observe()['saving']
        self.assertEqual(got['errors'], [])
        self.assertEqual((got['disabled'], got['label'], got['saves']), (True, 'Saving…', 1))


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class HeadingsRuleTests(unittest.TestCase):
    """The rule for a lineup's repeated headings (dev/changelog/2471)."""

    def test_its_row_reads_in_words_and_counts_lineup_lines(self):
        got = _observe()['headings']
        self.assertEqual(got['errors'], [])
        self.assertTrue(got['row'][0].startswith('Repeated headings'), got['row'])
        self.assertTrue(got['row'][1].startswith('More than 20 names on one stream'), got['row'])
        self.assertEqual(got['row'][2:], ['Every lineup', '0lineup lines'])
        self.assertIn('not channels', got['tip'])

    def test_add_rule_opens_the_one_there_is_with_what_goes_and_what_stays(self):
        got = _observe()['headings']
        self.assertEqual((got['title'], got['number'], got['account'], got['save_disabled']),
                         ('Edit rule - repeated headings', '20', False, False))
        self.assertEqual(got['save_off'], {'abc': True, '0': True, '': True, '15': False})
        self.assertEqual(got['calls'], [{
            'url': '/api/channel-hide-rules/preview', 'method': 'POST',
            'body': {'target': 'lineup_repeat', 'account_id': None, 'pattern': '20'}}])
        self.assertEqual(got['headline'], '5 lineup lines in Curated')
        self.assertEqual(got['rows'], [
            ['NBC4 names', 'OHIO, <b>UTAH</b>3 lineup lines', 'NBC HD'],
            ['NCAAF 85:4 names', 'GOLF2 lineup lines', 'None'],
            ['ELSEWHERE4 names', 'None0 lineup lines', 'None']])
        self.assertIn('1 channel has no line left to be shown under: "NCAAF 85:".', got['warn'])


if __name__ == '__main__':
    unittest.main()
