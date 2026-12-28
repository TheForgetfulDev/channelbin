"""static/js/game-channels.js, driven in jsdom over the shipped util.js (dev/changelog/1806, mockup
68). Channel it would use on a league page and the IPTV Output page opens the game's channel list:
its answer from GET .../channel-now on top, the channels from GET .../channels below, twelve rows
and then all of them, the channel a recording would start on and the one its sports channel would
play marked; its button opens the game's health check you set up (dev/changelog/1835), whose
Start posts the choices, and the list follows the check while it runs. The recording
page's card asks for that recording's order and checks for it. Nothing to list, a refusal and a
greyed-out button each say why. Replaces the one-answer-goes-straight-there behavior of
dev/changelog/1639. No dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_channel_now_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'channel_now.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class GameChannelsScriptTests(unittest.TestCase):
    observed = None

    def setUp(self):
        if GameChannelsScriptTests.observed is None:
            proc = subprocess.run([shutil.which('node'), HARNESS, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
            if proc.returncode != 0:
                raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
            GameChannelsScriptTests.observed = json.loads(proc.stdout)
        self.obs = GameChannelsScriptTests.observed

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_channel_it_would_use_opens_the_list_with_its_answer_on_top(self):
        one = self.obs['one']
        self.assertEqual(one['calls'], [{'url': '/api/sports/events/1/channel-now', 'method': 'GET'},
                                        {'url': '/api/sports/events/1/channels', 'method': 'GET'}])
        m = one['modal']
        self.assertEqual(m['title'], 'Gulls at Bears: channel it would use')
        # The words fold under Details, closed, and the rows follow it (dev/changelog/2091, mockup 104).
        self.assertTrue(m['text'].startswith('DetailsRecordingStarts on Local 11'), m['text'][:120])
        self.assertIn('<details class="ev-extra gc-about"><summary>Details</summary>', m['html'])
        self.assertRegex(m['html'], r'</dl></details><table class="tbl gc-tbl">')
        self.assertNotIn('class="sp-intro"', m['html'], 'no paragraph above the list')
        self.assertIn('Plays the same channel.', m['text'])
        self.assertIn('Nothing checks these channels on its own', m['text'])
        # How the list differs from the league page's count (dev/docs/BUGS.md 2026-12-01 @ 06:21:23 AM).
        self.assertIn('The league page counts 15 channels carrying this game. 1 channel that lists it is left out',
                      m['text'])
        self.assertEqual([b['text'] for b in m['buttons']],
                         ['Close', 'Make a channel collection...', 'Run a health check...'])

    def test_details_opens_closed_and_stays_open_through_a_redraw(self):
        """The list redraws every few seconds while a check runs; Details stays as the person left it
        (dev/changelog/2091)."""
        self.assertTrue(self.obs['aboutClosedAtFirst'])
        self.assertTrue(self.obs['aboutKeptOpen'])

    def test_twelve_rows_then_all(self):
        self.assertEqual(self.obs['one']['modal']['rows'], 12)
        self.assertEqual(self.obs['one']['modal']['more'], 'Show all 14 channels')
        self.assertEqual(self.obs['oneAll']['rows'], 14)
        self.assertEqual(self.obs['oneAll']['more'], 'Show the first 12')

    def test_rows_say_the_pick_and_each_latest_check(self):
        first = self.obs['one']['modal']['first']
        self.assertIn('A recording would start here', first)
        self.assertIn('Its sports channel would play this', first)
        self.assertIn('Worked', first)
        self.assertIn('1080p, 59.94 fps', first)
        text = self.obs['one']['modal']['text']
        self.assertIn('Failed', text)
        self.assertIn('No data received', text)
        self.assertIn('Never checked', text)
        self.assertIn('Health checks are off for this channel.', text)
        self.assertEqual(self.obs['one']['modal']['previews'], 12)

    def test_the_lists_button_opens_the_setup_on_todays_numbers(self):
        s = self.obs['setup']
        self.assertEqual(s['calls'], [{'url': '/api/sports/events/1/check', 'method': 'GET'}])
        self.assertEqual(s['modals'], 1, 'the setup takes the list\'s place')
        self.assertEqual(s['title'], 'Health check: Gulls at Bears')
        self.assertEqual([b['text'] for b in s['buttons']], ['Cancel', 'Start check'])
        self.assertFalse(s['buttons'][1]['disabled'])
        self.assertEqual(s['rule'], 'accounts')
        self.assertEqual(s['rows'], ['count', 'accounts', 'max'])
        self.assertIn('13 channels carrying it can be checked, on 2 accounts. 1 other is left out', s['text'])
        self.assertIn('The league page counts 14 channels carrying this game. 1 more channel comes from your '
                      'merged channels', s['text'])
        self.assertIn("Every check counts toward the channel's health score", s['text'])
        self.assertIn('Watches each channel for30s default', s['readout'])
        self.assertIn('It makes up to 6 checks: about 3 minutes of watching and pauses, more with connecting. '
                      'It checks on as many of your 2 accounts at once as it still needs working channels.',
                      s['readout'])

    def test_a_choice_the_server_would_refuse_holds_start_back_and_says_why(self):
        s = self.obs['setupBad']
        self.assertTrue(s['buttons'][1]['disabled'])
        self.assertIn('takes at least 9 checks', s['note'])
        self.assertIn("NFL's recording quality is Healthiest channel", s['text'])

    def test_the_rule_shows_only_its_own_numbers_and_the_profile_moves_the_estimate(self):
        s = self.obs['setupGood']
        self.assertEqual(s['rows'], ['checks'])
        self.assertFalse(s['buttons'][1]['disabled'])
        self.assertIn('Watches each channel for5s', s['readout'])
        self.assertNotIn('for5s default', s['readout'])
        self.assertIn('It makes 3 checks: under a minute of watching and pauses', s['readout'])
        self.assertIn('Quick &lt;check&gt;', s['html'])

    def test_start_posts_the_choices_and_goes_to_the_games_check_page(self):
        """Start posts the choices, closes the dialog and goes to the game's check page, where the
        check is followed and stopped (dev/changelog/1888); the page says it started."""
        c = self.obs['checking']
        self.assertEqual(c['calls'][0], {'url': '/api/sports/events/1/check', 'method': 'POST',
                                         'body': '{"rule":"checks","count":3,"profile_id":7}'})
        self.assertEqual(c['modals'], 0, 'the dialog closed')
        self.assertIn('Checking the channels now', c['pending']['message'])

    def test_a_listed_channel_is_marked_while_another_accounts_copy_is_checked(self):
        live = self.obs['live']
        self.assertEqual(live['now'], ['Local 12'])
        self.assertIn('Local 12 (Harbor spare)', live['status'], 'the account the check is on')

    def test_two_answers_mark_two_rows_and_name_the_group(self):
        m = self.obs['two']['modal']
        self.assertIn('of the merged channel Locals', m['first'])
        self.assertIn('A recording would start here', m['first'])
        self.assertIn('Plays Local 22', m['text'])
        self.assertIn('A recording of a merged channel picks its channel as it starts.', m['text'])

    def test_the_quality_line_names_each_side_and_a_passed_over_channel_says_why(self):
        """The league's recording and IPTV output quality (dev/changelog/1807, mockup 69)."""
        m = self.obs['two']['modal']
        self.assertIn('Recording 1920x1080 @ 60 (Highest resolution). IPTV output Healthiest channel.', m['text'])
        self.assertIn("Set on NFL's game time settings card; a merged channel follows its own format setting.", m['text'])
        self.assertIn('Recording passes over: another format', m['text'])
        self.assertIn('this channel measured 1280x720 @ 60', m['html'])
        self.assertNotIn('Recording passes over', m['first'], 'the group channel is not marked')

    def test_one_quality_line_when_both_sides_agree(self):
        text = self.obs['one']['modal']['text']
        self.assertEqual(text.count('Healthiest channel for both.'), 1)
        self.assertNotIn('IPTV output Healthiest', text)

    def test_no_quality_in_the_payload_draws_no_line(self):
        self.assertNotIn('<dt>Quality</dt>', self.obs['none']['modal']['html'])

    def test_espns_networks_are_a_line_of_details_home_and_away_each_their_own(self):
        """ESPN's word on where it airs, beside the answer and never part of it (dev/changelog/2091)."""
        m = self.obs['two']['modal']
        self.assertIn("<dt>ESPN</dt>", m['html'])
        self.assertIn('Fox<br>Home: WGN &lt;9&gt;<br>Away: NBCS', m['html'])
        self.assertIn("ESPN's word on where it airs. Your guide's listings pick the channel.", m['text'])
        self.assertNotIn('<dt>ESPN</dt>', self.obs['one']['modal']['html'], 'no line for a game ESPN names no network for')

    def test_names_are_escaped(self):
        html = self.obs['two']['modal']['html']
        self.assertIn('Local &lt;21&gt;', html)
        self.assertIn('Acct One&lt;b&gt;', html)
        self.assertNotIn('<b>', html)

    def test_nothing_to_list_says_why_and_greys_check(self):
        m = self.obs['none']['modal']
        self.assertIn('No channel in your guide carries this game live', m['text'])
        self.assertIn('not in your guide yet', m['text'])
        self.assertEqual(m['buttons'][2], {'text': 'Run a health check...', 'disabled': True})
        # Nothing listed is nothing to make a group of either (dev/changelog/1839).
        self.assertEqual(m['buttons'][1], {'text': 'Make a channel collection...', 'disabled': True})

    def test_a_refusal_is_said(self):
        m = self.obs['gone']['modal']
        self.assertIn('no longer stored', m['text'])
        self.assertTrue(m['buttons'][1]['disabled'])
        self.assertTrue(m['buttons'][2]['disabled'])

    def test_a_greyed_out_button_says_why_and_asks_nothing(self):
        why = self.obs['why']
        self.assertEqual(why['calls'], [])
        self.assertIsNone(why['modal'])
        self.assertIn('does not list this game yet', why['toast'])

    def test_run_a_health_check_with_a_reason_says_it_and_asks_nothing(self):
        w = self.obs['checkWhy']
        self.assertEqual(w['calls'], 0)
        self.assertIsNone(w['modal'])
        self.assertIn('no channels to check yet', w['toast'])

    def test_the_recording_card_asks_for_its_order_and_checks_for_it(self):
        card = self.obs['card']
        self.assertEqual(card['calls'], [{'url': '/api/sports/events/1/channels?recording=77', 'method': 'GET'}])
        self.assertIn('Starts here', card['first'])
        self.assertEqual(self.obs['cardCheck'], [{'url': '/api/sports/events/1/check', 'method': 'POST',
                                                  'body': '{"recording_id":77}'}])


class LoadingLineNamesNoEventWordTests(unittest.TestCase):
    def test_the_dialogs_loading_line_does_not_call_every_event_a_game(self):
        """The dialog opens for a race or a match too, and the line shows before the list says
        which it is, so it names neither (dev/docs/BUGS.md 2026-12-22)."""
        with open(os.path.join(REPO, 'static', 'js', 'game-channels.js'), encoding='utf-8') as fh:
            src = fh.read()
        self.assertIn('Loading the channels carrying it...', src)
        self.assertNotIn('Loading the channels carrying this game', src)


if __name__ == '__main__':
    unittest.main()
