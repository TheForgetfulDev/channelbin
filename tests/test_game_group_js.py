"""Make a channel collection from a game, driven in jsdom over the shipped scripts (dev/changelog/1839,
2266, mockup 73). The game's menu opens one dialog (static/js/game-channels.js) on the channels
carrying it: the explainer, the game's name, a list whose names link to each channel's page in a new
tab and whose health pills sit in a column of their own, a delete date that starts at the game's end,
offered only for a new collection, and running the health check at once. Adding to a collection with a
delete date says so. What is made and what is added both carry the game. No dev/docs/BUGS.md entry: a
feature.

  python3 -m unittest tests.test_game_group_js
"""
import json
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'game_group.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
NAME = 'Harborview Gulls at Ironvale Bears - Dec 1'


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class MakeCollectionScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO], capture_output=True,
                              text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        cls.obs = json.loads(proc.stdout)

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_it_opens_one_wide_dialog_that_says_what_it_is(self):
        self.assertEqual(self.obs['calls'], ['GET /api/channel-collections', 'GET /api/sports/events/1/collection'])
        o = self.obs['first']
        self.assertEqual(o['title'], 'Make a channel collection')
        self.assertNotIn('modal-narrow', o['cls'])
        self.assertIn("You don't need this to check, record or stream this game once.", o['lead'])
        self.assertEqual(o['name'], NAME)
        self.assertEqual(o['shows'], {'name': True, 'del': True, 'at': False})
        self.assertEqual(o['at'], '2099-12-01T22:30', 'the delete date waits at the end of the game')

    def test_the_list_links_each_channel_and_lines_up_its_health(self):
        rows = self.obs['first']['rows']
        self.assertTrue(self.obs['first']['scored'])
        self.assertEqual([r['href'] for r in rows], ['/channels/11', '/channels/12', '/channels/13'])
        self.assertEqual({r['target'] for r in rows}, {'_blank'})
        self.assertEqual(rows[0]['name'], 'PHL <11>', 'the name is escaped, not markup')
        self.assertEqual([r['health'] for r in rows], ['90', '40', '-'])

    def test_a_list_without_scores_keeps_three_columns(self):
        self.assertEqual(self.obs['plain'], {'scored': False, 'health': False, 'href': '/channels/3'})

    def test_a_past_delete_date_is_refused_before_anything_is_sent(self):
        self.assertTrue(self.obs['delOn']['shows']['at'])
        self.assertIn('already passed', self.obs['past']['error'])
        self.assertEqual(self.obs['past']['sent'], 0)

    def test_a_blank_name_is_refused_before_anything_is_sent(self):
        self.assertIn('a name', self.obs['nameless']['error'])
        self.assertEqual(self.obs['nameless']['sent'], 0)

    def test_an_existing_one_hides_what_only_a_new_one_has_and_says_its_date(self):
        e = self.obs['existing']
        self.assertEqual(e['options'], ['Make a new one', 'Add to "PHL usual" (9 channels)', 'Add to "Keepers" (1 channel)'])
        self.assertEqual(e['shows'], {'name': False, 'del': False, 'at': False})
        self.assertEqual(e['primary'], 'Add channels')
        self.assertIn('"PHL usual" is set to be deleted', e['notice'])
        self.assertIn('Its schedule stays as it is', e['runSays'])
        b = self.obs['backToNew']
        self.assertEqual(b['shows'], {'name': True, 'del': True, 'at': True}, 'the delete date is as it was left')
        self.assertEqual(b['notice'], '')

    def test_making_one_sends_the_game_and_the_date_then_runs_its_check(self):
        made, start = self.obs['made']['sent']
        self.assertEqual(made['url'], '/api/channel-collections')
        self.assertEqual(made['body'], {'channel_ids': [11, 12, 13], 'event_id': 1, 'name': NAME,
                                        'delete_at': '2099-12-02T08:30:00.000Z'})
        self.assertEqual(start['url'], '/api/channel-tests/on-demand/41/start')
        self.assertEqual(start['body'], {'wait': True, 'keep_schedule': True})
        self.assertFalse(self.obs['made']['open'])
        for said in (f'Made {NAME} with 3 channels', 'It will be deleted', 'Its health check is running now.'):
            self.assertIn(said, self.obs['made']['toast'])

    def test_adding_to_one_sends_the_game_and_runs_nothing_unasked(self):
        self.assertEqual([(c['url'], c['body']) for c in self.obs['added']['sent']],
                         [('/api/channel-collections/5/channels', {'channel_ids': [11, 12, 13], 'event_id': 1})])
        self.assertIn('2 channels added to PHL usual. 1 channel was in it already.', self.obs['added']['toast'])

    def test_a_check_that_cannot_start_is_said_and_the_collection_stays(self):
        self.assertIn('Its health check did not start: A recording is about to start.', self.obs['refused']['toast'])
        self.assertFalse(self.obs['refused']['open'])

    def test_a_greyed_item_says_why_and_asks_nothing(self):
        self.assertEqual(self.obs['why']['calls'], 0)
        self.assertIn('Nothing carries this game live', self.obs['why']['toast'])


if __name__ == '__main__':
    unittest.main()
