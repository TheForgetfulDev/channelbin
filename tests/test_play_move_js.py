"""Watching now's "Problem with this channel?" in the browser (static/js/play-move.js), driven in
jsdom by tests/support/play_move.mjs: it opens the stop-using dialog (avoid-channel.js), which
waits for a reason and starts on the server's keep_default (This game for a play with a game,
Just this play without one, dev/changelog/2296), posts the answer once to the play's own address
with the channel it was opened on, and shows the server's sentence. dev/changelog/1675, 1889.

The dialog stays open with the error when the server could not keep the answer, and closes when
it was kept even though the play did not move (dev/docs/BUGS.md 2026-12-13 @ 07:17:52 PM, a
refused move that lost "Hide it everywhere"). A finished play opens the same dialog
with nothing to move (dev/changelog/2018).
  python3 -m unittest tests.test_play_move_js
"""
import json
import os
import shutil
import subprocess
import unittest

from app import channel_avoids

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'play_move.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
_OBSERVED = {}


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class PlayMoveScriptTests(unittest.TestCase):
    def setUp(self):
        if not _OBSERVED:
            game = {'name': 'Bruins at Leafs', 'one': 'game', 'league': 'NHL', 'league_one': 'game',
                    'sport': 'Ice Hockey', 'leagues': ['NHL']}
            # The server's own lists, so the dialog is driven with the words it really gets.
            keeps = {'move': channel_avoids.keep_options(channel_avoids.MODE_MOVE, None),
                     'past': channel_avoids.keep_options(channel_avoids.MODE_PAST, None),
                     'game': channel_avoids.keep_options(channel_avoids.MODE_MOVE, game)}
            proc = subprocess.run([shutil.which('node'), HARNESS, REPO, json.dumps(keeps)], capture_output=True,
                                  text=True, cwd=REPO, timeout=60)
            if proc.returncode != 0:
                raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
            _OBSERVED.update(json.loads(proc.stdout))
        self.obs = _OBSERVED

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_it_asks_why_first_and_starts_on_just_this_play(self):
        shown = self.obs['cancelled']['shown']
        self.assertEqual(shown['title'], 'Problem with "Feed a"?')
        self.assertIn('what is wrong with "Feed a"', shown['intro'])
        self.assertIn('next best channel showing the same thing', shown['intro'])
        self.assertEqual(shown['keep'], 'play')
        self.assertEqual(shown['note'], 'Pick a reason first.')
        self.assertIn('Pick a reason', shown['what'])
        self.assertEqual(shown['confirm'], 'Move to another channel')

    def test_a_play_with_a_game_starts_on_this_game_and_still_offers_just_this_play(self):
        game = self.obs['game']
        self.assertEqual(game['shown']['keep'], 'game')
        self.assertEqual(game['shown']['keeps'], ['play', 'game', 'league', 'sport', 'all', 'last', 'hide'])
        self.assertEqual(game['shown']['labels'][1:3], ['This game', 'Every NHL game'], "the server's words")
        self.assertEqual(game['posts'][0]['body']['keep'], 'game')

    def test_the_channels_like_it_have_a_switch_that_starts_on(self):
        """dev/changelog/2425: offered only when the server says so, sent as `like`."""
        self.assertIsNone(self.obs['game']['likeSeen'])
        self.assertNotIn('like', self.obs['game']['posts'][0]['body'])
        like = self.obs['like']
        self.assertTrue(like['likeSeen']['on'])
        self.assertIn('Skip channels like it', like['likeSeen']['row'])
        self.assertIn("Channels like it are tried after this game's others.", like['likeSeen']['what'])
        self.assertIs(like['posts'][0]['body']['like'], True)
        self.assertIn("this game's others, for this play.", self.obs['likePlay']['likeSeen']['what'])

    def test_turned_off_it_says_so_and_only_the_summary_changes(self):
        off = self.obs['likeOff']
        self.assertEqual((off['likeSeen']['off']['on'], off['likeSeen']['off']['focused']), (False, True))
        self.assertIn('Channels like it keep their usual place in this game.', off['likeSeen']['off']['what'])
        self.assertEqual(off['likeSeen']['off']['changed'], 1)
        self.assertIs(off['posts'][0]['body']['like'], False)

    def test_cancel_posts_nothing(self):
        self.assertEqual(self.obs['cancelled']['posts'], [])
        self.assertFalse(self.obs['cancelled']['result'])

    def test_a_move_posts_once_to_the_plays_address_and_shows_the_servers_sentence(self):
        moved = self.obs['moved']
        self.assertEqual([p['call'] for p in moved['posts']], ['POST /api/iptv-output/plays/s%2F1/move'])
        self.assertEqual(moved['posts'][0]['body'],
                         {'keep': 'play', 'reach': 'one', 'reason': 'picture', 'note': '', 'channel_ids': [11, 12],
                          'channel_id': 11})
        self.assertTrue(moved['result'])
        self.assertEqual(len(moved['toasts']), 1)
        self.assertIn('Moved to "Feed b".', moved['toasts'][0]['text'])

    def test_a_kept_answer_whose_move_was_refused_closes_with_a_warning_saying_both(self):
        kept = self.obs['keptNotMoved']
        self.assertFalse(kept['stayed'])
        self.assertTrue(kept['result'], 'the page redraws: the channel is hidden now')
        self.assertEqual(kept['posts'][0]['body']['keep'], 'hide')
        self.assertIn('warning', kept['toasts'][0]['cls'])
        self.assertIn('is hidden', kept['toasts'][0]['text'])
        self.assertIn('It could not move', kept['toasts'][0]['text'])
        self.assertNotIn('warning', self.obs['moved']['toasts'][0]['cls'])

    def test_an_answer_that_could_not_be_saved_leaves_the_dialog_open_with_why(self):
        unsaved = self.obs['unsaved']
        self.assertTrue(unsaved['stayed'], 'nothing the person chose is lost')
        self.assertEqual(unsaved['footAfter'], 'What you chose could not be saved, so nothing changed.')
        self.assertFalse(unsaved['result'], 'nothing changed, so the page need not redraw')

    def test_a_finished_play_opens_the_same_dialog_with_nothing_to_move(self):
        past = self.obs['past']
        shown = past['shown']
        self.assertEqual(shown['title'], 'Problem with "Feed a"?')
        self.assertEqual(shown['confirm'], 'Save')
        self.assertNotIn('play', shown['keeps'], 'Just this play: nothing is playing')
        self.assertIn('Nothing is playing now, so nothing moves', shown['intro'])
        self.assertIn('The game it played is no longer stored.', shown['intro'])
        self.assertIn('/api/iptv-output/history/7/stop-options?channel_id=11', self.obs['gets'])
        self.assertEqual([p['call'] for p in past['posts']], ['POST /api/iptv-output/history/7/stop'])
        self.assertEqual(past['posts'][0]['body']['channel_id'], 11)
        self.assertFalse(past['stayed'])
        self.assertIn('success', past['toasts'][0]['cls'])

    def test_a_finished_plays_answer_that_was_refused_stays_open(self):
        refused = self.obs['pastRefused']
        self.assertTrue(refused['stayed'])
        self.assertEqual(refused['footAfter'], 'The channel it played is no longer stored.')

    def test_the_others_on_the_connection_come_along_unless_the_switch_is_turned_off(self):
        everyone, alone = self.obs['everyone'], self.obs['alone']
        self.assertIs(everyone['shown']['everyone'], True)
        self.assertEqual(everyone['shown']['along'], [
            'mia moves too, to the next best channel for Game feeds.',
            '10.0.0.7 stays: Feed a has no other channel to move to.'])
        self.assertIs(everyone['posts'][0]['body']['others'], True)
        self.assertEqual(alone['alongOff'], {'lines': ['mia stays on this channel.', '10.0.0.7 stays on this channel.'],
                                             'focused': True})
        self.assertIs(alone['posts'][0]['body']['others'], False)
        self.assertIs(self.obs['everyoneAgain']['shown']['everyone'], True, 'on again each time it opens')

    def test_a_play_alone_on_its_connection_has_no_switch(self):
        for run in ('moved', 'past', 'game'):
            self.assertIsNone(self.obs[run]['shown']['everyone'], run)
            self.assertNotIn('others', self.obs[run]['posts'][0]['body'], run)

    def test_stop_says_whether_the_connection_is_free_after_it(self):
        self.assertIn('mia and 10.0.0.7 keep watching, so the connection stays in use.', self.obs['stopShared'])
        self.assertNotIn('free again', self.obs['stopShared'])
        self.assertIn('10.0.0.7 keeps watching', self.obs['stopTwice'], 'two players at one address')
        self.assertIn('its connection is free again', self.obs['stopAlone'])

    def test_a_play_from_a_recording_is_told_the_recording_carries_on(self):
        self.assertIn('The recording it is watching carries on.', self.obs['stopRecording'])
        self.assertNotIn('connection', self.obs['stopRecording'])
        shown = self.obs['recording']['shown']
        self.assertIn('watching from a recording, which stays on "Feed a"', shown['intro'])
        self.assertIn('2 other people are watching this recording.', shown['others'])
        self.assertNotIn('recording', self.obs['everyone']['shown']['intro'] + self.obs['everyone']['shown']['others'])

    def test_a_refusal_of_just_this_play_closes_saying_why_and_asks_the_page_to_redraw(self):
        refused = self.obs['refused']
        self.assertFalse(refused['stayed'], 'Just this play has nothing to keep, so it closes as before')
        self.assertTrue(refused['result'])
        self.assertIn('No other channel can play it right now.', refused['toasts'][0]['text'])
        self.assertIn('error', refused['toasts'][0]['cls'])


if __name__ == '__main__':
    unittest.main()
