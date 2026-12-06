"""static/js/game-channels.js's league plan dialog (openCheckPlan) and a game's health check dialog
opening on its league's own choices, driven in jsdom over the shipped util.js (dev/changelog/1840,
mockup 74). How far the check goes on a league page opens a wide dialog on Use the default; Its
own shows the rows a game's health check uses, a plan the server would refuse holds Save back with
the reason, Save sends the whole plan in one PUT, a refusal keeps the dialog open and says why,
and Use the default saves null. Run a health check on a game opens on the league's own profile
and numbers, and says so. No dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_check_plan_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'check_plan.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class CheckPlanScriptTests(unittest.TestCase):
    observed = None

    def setUp(self):
        if CheckPlanScriptTests.observed is None:
            proc = subprocess.run([shutil.which('node'), HARNESS, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
            if proc.returncode != 0:
                raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
            CheckPlanScriptTests.observed = json.loads(proc.stdout)
        self.obs = CheckPlanScriptTests.observed

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_it_opens_wide_on_the_default_with_the_rows_hidden(self):
        o = self.obs['opened']
        self.assertEqual(o['title'], 'How far the check goes: NFL')
        self.assertIn('modal-xwide', o['panel'])
        self.assertEqual(o['use'], 'default')
        self.assertFalse(o['ownShown'])
        self.assertIn('Use the defaultUntil 2 work on different accounts, at most 6 checks.', o['text'])
        self.assertFalse(o['save']['disabled'])

    def test_settings_opens_in_a_new_tab_on_the_game_check_rows(self):
        self.assertEqual(self.obs['opened']['link'],
                         {'href': '/settings?q=channel_testing.game_check', 'target': '_blank'})

    def test_its_own_shows_the_shared_rows_from_the_defaults_numbers(self):
        o = self.obs['own']
        self.assertTrue(o['ownShown'])
        self.assertEqual(o['values']['rule'], 'accounts')
        self.assertEqual((o['values']['count'], o['values']['accounts'], o['values']['max']), ('2', '2', '6'))
        self.assertTrue(o['ruleWide'], "Stop when's names need the wide control")
        self.assertFalse(o['all'], 'a league has no fixed number of channels, so no All button')

    def test_a_plan_the_server_would_refuse_holds_save_back_with_the_reason(self):
        o = self.obs['short']
        self.assertTrue(o['save']['disabled'])
        self.assertEqual(o['note'], 'Finding 4 working channels takes at least 4 checks.')
        self.assertFalse(self.obs['ready']['save']['disabled'])
        self.assertEqual(self.obs['ready']['note'], '')

    def test_a_refused_save_keeps_the_dialog_and_says_why(self):
        r = self.obs['refused']
        self.assertIsNotNone(r['dialog'])
        self.assertFalse(r['dialog']['save']['disabled'])
        self.assertIn('takes at least 4 checks', r['toast'])
        self.assertEqual((r['saved'], r['own']), (0, None))

    def test_save_sends_the_whole_plan_in_one_put_and_redraws(self):
        s = self.obs['saved']
        self.assertEqual(s['calls'], [{'url': '/api/sports/leagues/2/game-times', 'method': 'PUT',
                                       'body': {'check_plan': {'rule': 'accounts', 'count': 4,
                                                               'max_checks': 12, 'accounts': 3}}}])
        self.assertIsNone(s['dialog'])
        self.assertEqual(s['saved'], 1)

    def test_reopened_it_shows_the_leagues_own_plan(self):
        o = self.obs['reopened']
        self.assertEqual(o['use'], 'own')
        self.assertEqual((o['values']['count'], o['values']['accounts'], o['values']['max']), ('4', '3', '12'))

    def test_use_the_default_saves_null(self):
        self.assertFalse(self.obs['backDefault']['ownShown'])
        t = self.obs['toDefault']
        self.assertEqual(t['calls'], [{'url': '/api/sports/leagues/2/game-times', 'method': 'PUT',
                                       'body': {'check_plan': None}}])
        self.assertEqual(t['saved'], 2)

    def test_a_games_health_check_opens_on_its_leagues_own_choices(self):
        g = self.obs['game']
        self.assertEqual(g['title'], 'Health check: Gulls at Bears')
        self.assertIn('modal-xwide', g['panel'])
        self.assertEqual(g['values']['profile'], '7')
        self.assertEqual((g['values']['rule'], g['values']['count'], g['values']['max']), ('working', '3', '9'))
        self.assertIn("It opens on NFL's own settings for its check before a game.", g['text'])
        self.assertTrue(g['all'], "a game's dialog keeps its All button")
        self.assertTrue(g['ruleWide'])


    def test_a_games_dialog_offers_all_eligible_channels_and_a_league_does_not(self):
        rules = [v for v, _label in self.obs['game']['rules']]
        self.assertEqual(rules, ['checks', 'all', 'working', 'accounts'])
        self.assertIn(['all', 'It has checked all eligible channels'], self.obs['game']['rules'])
        self.assertNotIn('all', [v for v, _label in self.obs['own']['rules']],
                         'a league has no fixed number of channels to check them all')

    def test_all_eligible_channels_hides_every_number_and_counts_them_all(self):
        g = self.obs['gameAll']
        self.assertEqual(g['shown'], {'checks': False, 'count': False, 'accounts': False, 'max': False})
        self.assertEqual(g['meta'], 'Checks all 8 channels that can be checked, whatever they find.')
        self.assertIn('It makes 8 checks', g['readout'])
        self.assertFalse(g['save']['disabled'])

    def test_all_eligible_channels_sends_what_a_number_of_channels_and_all_sends(self):
        sent = self.obs['gameAllStart']
        self.assertEqual(sent, [{'url': '/api/sports/events/9/check',
                                 'body': {'rule': 'checks', 'count': 8, 'profile_id': 7}}])
        self.assertEqual(sent, self.obs['gameAllButtonStart'])


if __name__ == '__main__':
    unittest.main()
