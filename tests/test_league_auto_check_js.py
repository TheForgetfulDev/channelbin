"""static/js/league-auto-check.js, a league page's Automatic health checks dialog (mockup 80),
driven in jsdom over the shipped util.js, check-modal.js and game-channels.js. The league's dialog
offers Off and On; On shows game-channels.js's plan rows with a stored "every channel" choice and
no All N button, Skip channels already checked only with a number of channels or every channel, a
readout of the checks still to make over the games on the page, Save held back on a plan the
server would refuse, and one PUT of the whole answer. A team's dialog offers the league's, its own
and off; Add a team picks among the teams without one; Remove asks first. No dev/docs/BUGS.md
entry: a feature.

  python3 -m unittest tests.test_league_auto_check_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'league_auto_check.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class LeagueAutoCheckScriptTests(unittest.TestCase):
    observed = None

    def setUp(self):
        if LeagueAutoCheckScriptTests.observed is None:
            proc = subprocess.run([shutil.which('node'), HARNESS, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
            if proc.returncode != 0:
                raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
            LeagueAutoCheckScriptTests.observed = json.loads(proc.stdout)
        self.obs = LeagueAutoCheckScriptTests.observed

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_the_leagues_dialog_opens_wide_on_off_with_the_rows_hidden(self):
        o = self.obs['opened']
        self.assertEqual(o['title'], 'Automatic health checks: PBL')
        self.assertNotIn('modal-narrow', o['panel'])
        self.assertEqual((o['uses'], o['use'], o['ownShown']), (['off', 'on'], 'off', False))

    def test_the_time_estimate_runs_the_checks_on_every_account_at_once(self):
        """gkRunSeconds(), which this dialog and a game's check dialog both read, walks the
        checks as the server does (dev/changelog/2426): every account at once, an account
        resting after its own check, and no more at once than the plan still needs."""
        self.assertEqual(self.obs['runSeconds'], {
            'fourAccounts': 30,           # four checks at the same moment
            'twoAccountsTwoEach': 90,     # check, rest, check on each of two accounts
            'oneAccount': 150,            # one account: one after another with its rest
            'twoWorkingOfSix': 90,        # two at a time when every check fails
            'twoOnThreeAccounts': 60,     # three at a time: it needs three accounts
            'fewerThanListed': 30,        # two checks, on the first two accounts in order
            'threeAccountsCarryAll': 30,  # one listed account, two more that carry them too
        })

    def test_every_channel_is_a_choice_of_its_own_with_no_all_button(self):
        o = self.obs['all']
        self.assertEqual(o['rules'], ['checks', 'all', 'working', 'accounts'])
        self.assertFalse(o['all'])
        self.assertEqual(o['meta'], 'Checks every channel carrying each game, as your guide lists them, whatever they find.')

    def test_the_readout_counts_the_checks_left_over_the_games_on_the_page(self):
        r = self.obs['all']['readout']
        self.assertIn('Of the 2 upcoming games on this page it would decide, 1 is listed on channels it can check.', r)
        self.assertIn('up to 4 checks', r)
        self.assertIn('1 game is not in your guide yet', r)
        self.assertIn('Every channel means every one', r)

    def test_the_skip_leaves_out_what_was_checked_lately_in_the_readout(self):
        o = self.obs['skip']
        self.assertTrue(o['hoursShown'])
        self.assertIn('up to 2 checks', o['readout'])
        self.assertIn('2 channels checked in the last 24 hours wait until that check is 24 hours old.', o['readout'])

    def test_ever_checked_leaves_them_out_for_good_and_shows_no_hours(self):
        o = self.obs['skipEver']
        self.assertFalse(o['hoursShown'])
        self.assertIn('up to 2 checks', o['readout'])
        self.assertIn('2 channels checked before are skipped.', o['readout'])

    def test_enough_working_has_no_skip_and_says_a_later_failure_is_replaced(self):
        o = self.obs['working']
        self.assertFalse(o['skipShown'])
        self.assertIn('If a channel that worked fails a later check, it looks for another within the hour, '
                      'while it has checks left.', o['meta'])

    def test_a_plan_the_server_would_refuse_holds_save_back_with_the_reason(self):
        o = self.obs['refused']
        self.assertTrue(o['save']['disabled'])
        self.assertEqual(o['note'], 'Finding 5 working channels takes at least 5 checks.')

    def test_save_sends_the_whole_answer_in_one_put_and_redraws(self):
        s = self.obs['saved']
        self.assertEqual(s['put']['body'], {'team': None, 'answer': {
            'rule': 'all', 'count': None, 'accounts': 1, 'max_checks': None, 'skip': 48, 'profile': None}})
        self.assertIsNone(s['dialog'])
        self.assertEqual(s['toast'], 'Saved. The next sweep, within 10 minutes, picks it up.')
        self.assertEqual(s['redraws'], 1)

    def test_it_reopens_on_what_was_saved_and_off_saves_null(self):
        o = self.obs['reopened']
        self.assertEqual((o['use'], o['hoursShown']), ('on', True))
        self.assertEqual(self.obs['offPut']['body'], {'team': None, 'answer': None})

    def test_add_a_team_offers_the_teams_without_one_and_saves_its_own(self):
        o = self.obs['adding']
        self.assertEqual(o['title'], 'Automatic health checks: a team')
        self.assertEqual(o['uses'], ['league', 'own', 'off'])
        self.assertEqual(o['use'], 'own')
        self.assertEqual(o['teams'], ['Pretend Owls', 'Pretend Hawks', 'Pretend Gulls'])
        self.assertEqual(self.obs['addPut']['body'], {'team': 12, 'answer': {
            'rule': 'checks', 'count': 3, 'accounts': 1, 'max_checks': None, 'skip': None, 'profile': 7}})

    def test_a_teams_dialog_opens_on_its_own_and_off_saves_off(self):
        self.assertEqual(self.obs['team']['title'], 'Automatic health checks: Pretend Hawks')
        self.assertEqual(self.obs['team']['use'], 'own')
        self.assertEqual(self.obs['teamOffPut']['body'], {'team': 12, 'answer': 'off'})

    def test_remove_asks_first_and_takes_the_teams_answer_away(self):
        c = self.obs['confirm']
        self.assertIn("Remove Pretend Hawks' own setting?", c['text'])
        self.assertIn("Pretend Hawks games go by the PBL's setting again.", c['text'])
        self.assertEqual(c['buttons'], ['Cancel', 'Remove'])
        self.assertEqual(self.obs['removePut']['body'], {'team': 12, 'answer': None})


if __name__ == '__main__':
    unittest.main()
