"""static/js/game-channels.js's league plan dialog (openCheckPlan) and a game's health check dialog
opening on its league's own choices, driven in jsdom over the shipped util.js (dev/changelog/1840,
mockup 74). How far the check goes on a league page opens a wide dialog on Use the default; Its
own shows the rows a game's health check uses, a plan the server would refuse holds Save back with
the reason, Save sends the whole plan in one PUT, a refusal keeps the dialog open and says why,
and Use the default saves null. Run a health check on a game opens on the league's own profile
and numbers, and says so; with a number of channels it can skip the ones checked lately
or ever (dev/changelog/1947), starting on the profile's own answer. No dev/docs/BUGS.md entry: a feature.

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
        self.assertNotIn('modal-narrow', o['panel'])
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
        self.assertNotIn('modal-narrow', g['panel'])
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
        self.assertEqual(g['shown'], {'checks': False, 'count': False, 'accounts': False, 'max': False,
                                      'skip': True})
        self.assertEqual(g['meta'], 'Checks all 8 channels that can be checked, whatever they find.')
        self.assertIn('It makes 8 checks', g['readout'])
        self.assertFalse(g['save']['disabled'])

    def test_all_eligible_channels_sends_what_a_number_of_channels_and_all_sends(self):
        sent = self.obs['gameAllStart']
        self.assertEqual(sent, [{'url': '/api/sports/events/9/check',
                                 'body': {'rule': 'checks', 'count': 8, 'profile_id': 7}}])
        self.assertEqual(sent, self.obs['gameAllButtonStart'])

    # Skip channels checked lately (dev/changelog/1947). The setup's checked_ago puts the four
    # channels on account 2 inside 24 hours and none inside an hour.

    def test_skip_is_offered_only_with_a_number_of_channels(self):
        self.assertFalse(self.obs['skipOpened']['shown']['skip'], 'Enough work at the quality offers no skip')
        self.assertTrue(self.obs['skipChecks']['shown']['skip'])
        self.assertFalse(self.obs['skipChecks']['hoursShown'], 'the hours show once they count')
        self.assertFalse(self.obs['skipWorking']['shown']['skip'])

    def test_skip_starts_off_on_24_hours(self):
        self.assertEqual(self.obs['skipChecks']['values']['skip-hours'], '24')
        self.assertEqual(self.obs['skipChecks']['allText'], 'All 8')

    def test_turned_on_it_says_how_many_it_skips_and_all_counts_the_rest(self):
        o = self.obs['skipOn']
        self.assertTrue(o['hoursShown'])
        self.assertEqual(o['skipMeta'], '4 of the 8 channels were checked in the last 24 hours and are skipped.')
        self.assertEqual(o['allText'], 'All 4')

    def test_the_readout_counts_the_accounts_of_what_is_left(self):
        self.assertIn('It checks on your 2 accounts at once.', self.obs['skipChecks']['readout'])
        self.assertIn('All of them are on one account', self.obs['skipOn']['readout'])

    def test_the_count_follows_the_hours(self):
        o = self.obs['skipHour']
        self.assertEqual(o['skipMeta'], 'None of the 8 channels was checked in the last 1 hour, so none is skipped.')
        self.assertEqual(o['allText'], 'All 8')

    def test_hours_that_are_not_a_whole_number_hold_start_back(self):
        o = self.obs['skipBadHours']
        self.assertTrue(o['save']['disabled'])
        self.assertEqual(o['note'], 'The hours must be a whole number of 1 or more.')

    def test_all_eligible_counts_and_sends_only_what_is_left_with_the_hours(self):
        o = self.obs['skipAll']
        self.assertEqual(o['meta'], 'Checks all 4 channels that can be checked, whatever they find.')
        self.assertIn('It makes 4 checks', o['readout'])
        want = [{'url': '/api/sports/events/9/check',
                 'body': {'rule': 'checks', 'count': 4, 'profile_id': 7, 'skip_checked_hours': 24}}]
        self.assertEqual(self.obs['skipAllStart'], want)
        self.assertEqual(self.obs['skipAllButton']['values']['checks'], '4')
        self.assertEqual(self.obs['skipAllButtonStart'], want)

    def test_a_profile_starts_the_skip_on_its_own_answer(self):
        o = self.obs['skipProfile']
        self.assertEqual((o['skip'], o['hoursShown']), ('ever', False))
        self.assertEqual(o['skipMeta'], '6 of the 8 channels were checked before and are skipped.')
        self.assertEqual(self.obs['skipEverStart'], [{'url': '/api/sports/events/9/check', 'body': {
            'rule': 'checks', 'count': 2, 'profile_id': 8, 'skip_checked_hours': 'ever'}}])

    def test_a_person_can_turn_a_profiles_skip_off_for_one_check(self):
        self.assertEqual(self.obs['skipProfileOffStart'], [{'url': '/api/sports/events/9/check', 'body': {
            'rule': 'checks', 'count': 4, 'profile_id': 8}}])

    def test_enough_work_never_sends_a_skip(self):
        self.assertEqual(self.obs['skipWorkingStart'],
                         [{'url': '/api/sports/events/9/check',
                           'body': {'rule': 'working', 'count': 3, 'max_checks': 9, 'profile_id': 7}}])

    def test_left_off_a_number_of_channels_sends_no_skip(self):
        self.assertEqual(self.obs['skipOffStart'],
                         [{'url': '/api/sports/events/9/check',
                           'body': {'rule': 'checks', 'count': 4, 'profile_id': 7}}])


if __name__ == '__main__':
    unittest.main()
