"""static/js/game-channels.js, driven in jsdom over the shipped util.js (dev/changelog/1806, mockup
68). Channel it would use on a league page and the IPTV Output page opens the game's channel list:
its answer from GET .../channel-now on top, the channels from GET .../channels below, twelve rows
and then all of them, the channel a recording would start on and the one its sports channel would
play marked; Check channels posts the check and the list follows it while it runs. The recording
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
        self.assertTrue(m['text'].startswith('If this game started now, a recording would start on Local 11'))
        self.assertIn('would play the same channel', m['text'])
        self.assertIn('Nothing checks these channels on its own', m['text'])
        self.assertEqual([b['text'] for b in m['buttons']], ['Close', 'Check channels'])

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

    def test_check_channels_posts_and_follows_the_check(self):
        c = self.obs['checking']
        self.assertEqual(c['calls'][0], {'url': '/api/sports/events/1/check', 'method': 'POST', 'body': '{}'})
        self.assertIn('Checking 2 of up to 6: Local 12', c['modal']['text'])
        self.assertIn('Checking now', c['modal']['text'])
        self.assertEqual(c['modal']['buttons'][1], {'text': 'Checking...', 'disabled': True})
        done = self.obs['checked']
        self.assertNotIn('Checking now', done['text'])
        self.assertEqual(done['buttons'][1], {'text': 'Check channels', 'disabled': False})

    def test_two_answers_mark_two_rows_and_name_the_group(self):
        m = self.obs['two']['modal']
        self.assertIn('of the group Locals', m['first'])
        self.assertIn('A recording would start here', m['first'])
        self.assertIn('would play Local 22', m['text'])
        self.assertIn('A recording of a group picks its channel as it starts.', m['text'])

    def test_the_quality_line_names_each_side_and_a_passed_over_channel_says_why(self):
        """The league's recording and IPTV output quality (dev/changelog/1807, mockup 69)."""
        m = self.obs['two']['modal']
        self.assertIn('Recording quality: Highest resolution: 1920x1080 @ 60', m['text'])
        self.assertIn('IPTV output quality: Healthiest channel', m['text'])
        self.assertIn("Chosen per league, on NFL's game time settings card.", m['text'])
        self.assertIn('Recording passes over: another format', m['text'])
        self.assertIn('this channel measured 1280x720 @ 60', m['html'])
        self.assertNotIn('Recording passes over', m['first'], 'the group channel is not marked')

    def test_one_quality_line_when_both_sides_agree(self):
        text = self.obs['one']['modal']['text']
        self.assertEqual(text.count('Healthiest channel: no channel is passed over'), 1)
        self.assertIn('Recording and IPTV output quality: Healthiest channel', text)
        self.assertNotIn('Recording quality:', text)

    def test_no_quality_in_the_payload_draws_no_line(self):
        self.assertNotIn('quality:', self.obs['none']['modal']['text'])

    def test_names_are_escaped(self):
        html = self.obs['two']['modal']['html']
        self.assertIn('Local &lt;21&gt;', html)
        self.assertIn('Acct One&lt;b&gt;', html)
        self.assertNotIn('<b>', html)

    def test_nothing_to_list_says_why_and_greys_check(self):
        m = self.obs['none']['modal']
        self.assertIn('No channel in your guide carries this game live', m['text'])
        self.assertIn('not in your guide yet', m['text'])
        self.assertEqual(m['buttons'][1], {'text': 'Check channels', 'disabled': True})

    def test_a_refusal_is_said(self):
        m = self.obs['gone']['modal']
        self.assertIn('no longer stored', m['text'])
        self.assertTrue(m['buttons'][1]['disabled'])

    def test_a_greyed_out_button_says_why_and_asks_nothing(self):
        why = self.obs['why']
        self.assertEqual(why['calls'], [])
        self.assertIsNone(why['modal'])
        self.assertIn('does not list this game yet', why['toast'])

    def test_the_recording_card_asks_for_its_order_and_checks_for_it(self):
        card = self.obs['card']
        self.assertEqual(card['calls'], [{'url': '/api/sports/events/1/channels?recording=77', 'method': 'GET'}])
        self.assertIn('Starts here', card['first'])
        self.assertEqual(self.obs['cardCheck'], [{'url': '/api/sports/events/1/check', 'method': 'POST',
                                                  'body': '{"recording_id":77}'}])


if __name__ == '__main__':
    unittest.main()
