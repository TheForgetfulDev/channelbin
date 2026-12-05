"""Watching now's "Move to another channel" in the browser (static/js/play-move.js), driven in
jsdom by tests/support/play_move.mjs: it opens the stop-using dialog (avoid-channel.js), which
waits for a reason and starts on Just this play, posts the answer once to the play's own address,
and shows the server's sentence. dev/changelog/1675, 1889. No dev/docs/BUGS.md entry: a feature.
  python3 -m unittest tests.test_play_move_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'play_move.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
_OBSERVED = {}


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class PlayMoveScriptTests(unittest.TestCase):
    def setUp(self):
        if not _OBSERVED:
            proc = subprocess.run([shutil.which('node'), HARNESS, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=60)
            if proc.returncode != 0:
                raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
            _OBSERVED.update(json.loads(proc.stdout))
        self.obs = _OBSERVED

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_it_asks_why_first_and_starts_on_just_this_play(self):
        shown = self.obs['cancelled']['shown']
        self.assertEqual(shown['title'], 'Move off "Feed a"')
        self.assertIn('moves off "Feed a"', shown['intro'])
        self.assertIn('plays Game feeds', shown['intro'])
        self.assertEqual(shown['keep'], 'play')
        self.assertEqual(shown['note'], 'Pick a reason first.')
        self.assertIn('Pick a reason', shown['what'])
        self.assertEqual(shown['confirm'], 'Move')

    def test_cancel_posts_nothing(self):
        self.assertEqual(self.obs['cancelled']['posts'], [])
        self.assertFalse(self.obs['cancelled']['result'])

    def test_a_move_posts_once_to_the_plays_address_and_shows_the_servers_sentence(self):
        moved = self.obs['moved']
        self.assertEqual([p['call'] for p in moved['posts']], ['POST /api/iptv-output/plays/s%2F1/move'])
        self.assertEqual(moved['posts'][0]['body'],
                         {'keep': 'play', 'reach': 'one', 'reason': 'picture', 'note': '', 'channel_ids': [11, 12]})
        self.assertTrue(moved['result'])
        self.assertEqual(len(moved['toasts']), 1)
        self.assertIn('Moved to "Feed b".', moved['toasts'][0]['text'])

    def test_a_score_that_could_not_be_saved_is_a_warning(self):
        self.assertIn('warning', self.obs['unsaved']['toasts'][0]['cls'])
        self.assertNotIn('warning', self.obs['moved']['toasts'][0]['cls'])

    def test_a_refusal_says_why_and_still_asks_the_page_to_redraw(self):
        refused = self.obs['refused']
        self.assertTrue(refused['result'])
        self.assertIn('No other channel can play it right now.', refused['toasts'][0]['text'])
        self.assertIn('error', refused['toasts'][0]['cls'])


if __name__ == '__main__':
    unittest.main()
