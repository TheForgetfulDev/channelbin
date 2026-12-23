"""Tier 0 - the Readiness check's empty failover row, its run-all button and its row toggles,
driven in a real DOM (dev/changelog/1271, 1366).

The first-time-user test opened "Survive a feed dropping mid-recording" right after a
recording had reconnected through a dropped feed, read "Nothing is set up for this yet. The
guide groups: No groups are in the guide" and found no way to set anything up, although the
card's intro promises one. "Run 4 checks that cost something" never said what they cost.
Invariants:

  (a) A capability with nothing set up, whose empty check says how to set it up, offers that
      check's link on its summary row, and the opened row carries a "How to set it up" line.
  (b) An empty check with no setup sentence offers no button - nothing there is the user's
      to change.
  (c) The run-all button's tooltip names every check it would run and what each costs, in
      the check's own words.
  (d) A click that ends a drag-select toggles nothing, on a capability row or a check row,
      and the selection survives it (dev/docs/BUGS.md 2026-10-31 @ 01:47:58 PM).
  (e) An empty capability's reason line prints the empty check's finding alone, without
      the check's noun in front of it - the finding is already a sentence
      (dev/changelog/1366).

tests/support/readiness_card.mjs drives the shipped util.js + readiness.js against the markup
/readiness rendered and the payload readiness.evaluate() built; every assertion lives here.

  python3 -m unittest tests.test_readiness_card_js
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
from app import db, readiness  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'readiness_card.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='readiness_card_js_')
    try:
        acc = seed.make_account()
        seed.make_channel(acc, stream_id=1, name='Northwind News', in_guide=True)
        db.session.commit()
        page = t.client.get('/readiness').get_data(as_text=True)
        payload = readiness.evaluate()
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(page)
        with open(os.path.join(tmp, 'payload.json'), 'w', encoding='utf-8') as f:
            json.dump(payload, f, default=str)
        proc = subprocess.run(['node', HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stderr[-4000:]}')
        _RESULT = {'dom': json.loads(proc.stdout), 'payload': payload}
        return _RESULT
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class ReadinessCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = _observe()['dom']
        cls.payload = _observe()['payload']

    def test_the_harness_ran_clean(self):
        self.assertEqual(self.r['errors'], [])

    def test_the_failover_row_names_a_backup_channel(self):
        self.assertIn('backup channel', self.r['capName'])
        self.assertIn('Nothing is set up for this yet', self.r['capWhy'])

    def test_an_empty_reason_line_does_not_repeat_the_checks_noun(self):
        """"The account syncs: There are no accounts to sync" said the same thing twice."""
        found = next(c['found'] for c in self.payload['checks'] if c['id'] == 'guide_groups')
        self.assertEqual(self.r['capWhy'], f'Nothing is set up for this yet. {found}.')

    def test_a_drag_select_on_a_capability_row_toggles_nothing(self):
        self.assertIs(self.r['capOpenedOverSelection'], False)
        self.assertIs(self.r['capSelectionKept'], True)
        self.assertIs(self.r['capOpenedOnClick'], True, 'a plain click must still open it')

    def test_a_drag_select_on_a_check_row_toggles_nothing(self):
        self.assertIs(self.r['rowOpenedOverSelection'], False)
        self.assertIn('How to set it up', self.r['rowDetail'], 'a plain click must still open it')

    def test_the_summary_row_links_to_where_it_is_set_up(self):
        self.assertEqual(self.r['capAction'], 'Merged channels')

    def test_the_opened_row_says_how_to_set_it_up(self):
        self.assertEqual(self.r['rowAction'], 'Merged channels')
        self.assertIn('How to set it up', self.r['rowDetail'])
        self.assertIn('reconnects to its own channel', self.r['rowDetail'])

    def test_an_empty_check_with_no_setup_offers_nothing(self):
        self.assertIs(self.r['testedLink'], False)

    def test_the_summary_line_adds_up_to_its_total(self):
        """dev/docs/BUGS.md 2026-10-26 09:35:03 AM: "24 checks · 16 ready · 2 need attention · 4 not run
        yet" added to 22 - the checks with nothing to look at were counted in the total and
        named nowhere."""
        import re
        parts = self.r['meta'].split(' · ')
        total = int(re.match(r'(\d+) checks$', parts[0]).group(1))
        named = sum(int(p.split(' ')[0]) for p in parts[1:] if not p.endswith('ignored'))
        self.assertEqual(named, total, self.r['meta'])
        self.assertTrue(self.payload['counts'][readiness.NOTHING],
                        'the seed must have a check with nothing to look at, or this proves nothing')

    def test_the_head_pill_uses_the_verdicts_words(self):
        """"DEGRADED" sat beside "Ready to record, but 1 thing needs attention" and read as
        a second, different answer (dev/changelog/1292)."""
        self.assertEqual(self.r['degradedPill'], 'Needs attention')

    def test_the_run_all_tooltip_says_what_each_check_costs(self):
        pending = [c for c in self.payload['checks'] if c['status'] == readiness.NOT_RUN]
        self.assertTrue(pending)
        for check in pending:
            self.assertIn(f"{check['label']}: {check['note']}", self.r['runAllTip'])


    def test_the_verdict_is_a_banner_in_its_level(self):
        """Mockup 106 (dev/changelog/2139): the verdict is the shared notice banner, its color
        the verdict's level."""
        level = self.payload['verdict']['level']
        self.assertEqual(self.r['bannerClass'], f'notice-banner notice-banner-{level}')

    def test_capabilities_are_band_rows_under_bands_in_order(self):
        """Needs you first, then Not set up, then Working; an empty band is left out; every
        capability is a band row with its icon tile, and none of the old parts are drawn."""
        order = ['need', 'none', 'can']
        self.assertTrue(self.r['bands'])
        self.assertEqual(self.r['bands'], [k for k in order if k in self.r['bands']])
        names = {'need': 'Needs you', 'none': 'Not set up', 'can': 'Working'}
        self.assertEqual(self.r['bandNames'], [names[k] for k in self.r['bands']])
        self.assertEqual(self.r['capRows'], self.r['capCount'])
        self.assertEqual(self.r['capTiles'], self.r['capCount'])
        self.assertEqual(self.r['oldParts'], 0)

    def test_ignore_lives_in_a_checks_menu(self):
        self.assertEqual(self.r['ignoreOutsideMenus'], 0)
        self.assertGreater(self.r['ignoreInMenus'], 0, 'the opened capability shows no ignorable check')


if __name__ == '__main__':
    unittest.main()
