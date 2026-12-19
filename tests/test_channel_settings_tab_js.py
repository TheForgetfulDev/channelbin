"""Tier 0 - a channel page's Settings tab saves each setting as it changes (dev/changelog/2101).

The Settings dialog gave way to a Settings list (design/standard.md 4.14, mockup 102): Basic and
Advanced at its top, a band per subject, each setting saved the moment it changes with a toast
naming it. A refused save puts its control back, so the list never shows a value the server did
not take. The guide check's route flips rather than sets, so a second change while the first save
is out sends nothing. A save swaps the parts of the page it moves (the score, the banner, the
Settings card on Overview) from a fresh render, where the dialog reloaded the whole page.

tests/support/channel_settings_tab.mjs runs the shipped util.js and channel-detail.js against the
page the Flask app really rendered and reports; every assertion lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_channel_settings_tab_js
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
from app import db  # noqa: E402
from app.database import OnDemandTestJob, RecordingProfile  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'channel_settings_tab.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='channel_settings_tab_js_')
    try:
        acc = seed.make_account(name='Sports Pack')
        ch = seed.make_channel(acc, stream_id=1, name='FS1', in_guide=True)
        db.session.add(RecordingProfile(name='Racing'))
        db.session.commit()
        # The TV Guide's own health check, made at first start, offers the guide check switch.
        assert OnDemandTestJob.query.filter_by(is_system=True).first() is not None
        client = t.app.test_client()
        before = client.get(f'/channels/{ch.id}?tab=settings').get_data(as_text=True)
        ch.manual_health_adjustment = -100
        ch.notes = 'Blacks out on Sundays'
        # The guide check switch off: the health checks that test it move with it.
        from app import channel_answers
        channel_answers.store(ch, test_enabled=False)
        db.session.commit()
        after = client.get(f'/channels/{ch.id}?tab=settings').get_data(as_text=True)
        # Marks the history the save's swap must bring in with the signature.
        after = after.replace('id="cd-timeline"', 'id="cd-timeline" data-fixture="after"', 1)
        # The harness serves the page at /channels/1, whatever id the seed gave it.
        for name, html in (('before', before), ('after', after)):
            with open(os.path.join(tmp, f'{name}.html'), 'w', encoding='utf-8') as f:
                f.write(html.replace(f'/channels/{ch.id}/', '/channels/1/'))
        out = subprocess.run(['node', HARNESS, tmp, REPO], capture_output=True, text=True, timeout=120)
        if out.returncode != 0:
            raise RuntimeError(f'harness failed: {out.stderr}')
        _RESULT = json.loads(out.stdout)
        return _RESULT
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        t.cleanup()


@unittest.skipUnless(shutil.which('node') and os.path.isdir(JSDOM), 'needs node and jsdom')
class SettingsTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = _observe()

    def test_no_script_errors(self):
        for name, scenario in self.r.items():
            self.assertEqual(scenario.get('errors'), [], name)

    def test_the_list_has_its_bands_and_tiers(self):
        rows = self.r['rows']
        self.assertTrue(rows['tierBar'])
        self.assertEqual(rows['view'], 'basic')
        self.assertEqual(rows['bands'], ['Recording', 'Health', 'Testing', 'Notes'])
        tiers = {x['id']: x['tier'] for x in rows['rows'] if x['id']}
        self.assertEqual(tiers['profile'], 'basic')
        self.assertEqual(tiers['pace'], 'advanced')
        self.assertEqual(tiers['adjust'], 'advanced')
        self.assertEqual(tiers['notes'], 'basic')

    def test_each_change_saves_on_its_own(self):
        s = self.r['saves']
        paths = [p['path'] for p in s['posts']]
        self.assertEqual(paths, ['/channels/1/default-profile', '/channels/1/pace-realtime',
                                 '/channels/1/health-adjustment', '/channels/1/notes'])
        bodies = [p['body'] for p in s['posts']]
        self.assertIsInstance(bodies[0]['profile_id'], int)
        self.assertEqual(bodies[1], {'pace_realtime': True})
        # Held to -100..100 before it is sent, and the box shows what was sent.
        self.assertEqual(bodies[2], {'adjustment': -100, 'note': ''})
        self.assertEqual(s['adjustShown'], '-100')
        self.assertEqual(bodies[3], {'notes': 'Blacks out on Sundays'})
        self.assertTrue(s['profileChanged'])

    def test_a_save_toasts_and_swaps_what_it_moves(self):
        s = self.r['saves']
        self.assertIn('Notes saved.', ' '.join(s['toasts']))
        # Four saves in a row swap once.
        self.assertEqual(s['swaps'], 1)
        self.assertIn('Note added', s['setsumAfter'])
        self.assertIn('-100', s['setsumAfter'])

    def test_a_save_swaps_the_history_with_the_signature_it_brings(self):
        """The save's swap brings in the banners' health-check signature, so it swaps the history
        too, or the live refresh would see the new signature and never swap it."""
        s = self.r['saves']
        self.assertTrue(s['timelineSwapped'])

    def test_a_save_moves_the_health_checks_it_is_in(self):
        s = self.r['saves']
        self.assertNotIn('TV Guide health check', s['checksRow'])
        self.assertIn('No health check tests this channel', s['checksRow'])
        self.assertNotIn('TV Guide health check', s['inguideAfter'])

    def test_each_band_counts_its_settings(self):
        # Recording, then Testing (the switch and the checks) and Notes, a full-width row that is
        # a setting too; Health shows in Advanced alone.
        counts = self.r['saves']['bandCounts']
        self.assertEqual([counts[0], counts[2], counts[3]], ['1 of 2', '2 settings', '1 setting'])

    def test_a_save_waits_for_an_open_menu_and_then_swaps_once(self):
        w = self.r['waitsForMenu']
        self.assertEqual(w['whileOpen'], 0)
        self.assertEqual(w['afterClose'], 1)

    def test_a_reason_typed_while_the_adjustment_saves_is_kept(self):
        k = self.r['typingKept']
        self.assertEqual(k['note'], 'Drops every')
        self.assertEqual(k['adjust'], '-30')

    def test_a_refused_save_puts_the_control_back(self):
        r = self.r['refused']
        self.assertEqual(r['after'], r['before'])
        self.assertIn('That profile is gone.', ' '.join(r['toasts']))
        self.assertEqual(r['swaps'], 0)

    def test_the_guide_check_is_never_flipped_twice_at_once(self):
        g = self.r['guideCheck']
        self.assertTrue(g['found'])
        self.assertTrue(g['disabledWhileOut'])
        self.assertEqual(g['sentWhileOut'], 1)
        self.assertEqual(g['sent'], 1)
        # The route answered that it is off now.
        self.assertFalse(g['after'])
        self.assertTrue(g['enabledAfter'])

    def test_the_view_a_person_picks_is_kept(self):
        v = self.r['tierView']
        self.assertEqual(v['view'], 'advanced')
        self.assertEqual(v['posts'], [{'path': '/api/user-prefs/channel_detail_settings_view',
                                       'body': {'value': 'advanced'}}])

    def test_a_link_to_a_setting_opens_the_tab_at_its_row(self):
        f = self.r['focusLink']
        self.assertTrue(f['settingsShown'])
        # An Advanced row opens Advanced for this visit without keeping it.
        self.assertEqual(f['view'], 'advanced')
        self.assertTrue(f['lit'])
        self.assertEqual(f['posts'], [])

    def test_overview_takes_over_from_the_first_paint(self):
        o = self.r['overview']
        self.assertTrue(o['firstPaintGone'])
        self.assertEqual(o['cards'], ['health', 'whatson', 'inguide', 'setsum', 'recent'])
        self.assertFalse(o['allHiddenShown'])


if __name__ == '__main__':
    unittest.main()
