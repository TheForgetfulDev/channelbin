"""Make a channel group from a game, driven in jsdom over the shipped scripts (dev/changelog/1839,
mockup 73). The game's menu opens the New channel group flow (static/js/group-create-flow.js) on the
channels carrying it: the explainer, the game's name, a list whose names link to each channel's page
in a new tab and whose health pills sit in a column of their own, and a delete date that starts at
the game's end, offered only for a new group. Adding to a group with a delete date says so. The
health check screen is the shipped one, and its create carries the game and the delete date; the add
carries the game. No dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_game_group_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HARNESS = os.path.join(REPO, 'tests', 'support', 'game_group.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

from tests.support.app import make_test_app  # noqa: E402


def schedule_fields() -> str:
    """The schedule fields' template exactly as GET /api/sports/events/<id>/group renders it."""
    t = make_test_app()
    try:
        from flask import render_template_string
        with t.app.test_request_context():
            return render_template_string(
                "{% from '_macros.html' import recur_schedule_fields %}"
                '<template id="cc-schedule-fields">{{ recur_schedule_fields("browsesched", "Start Time", w) }}</template>',
                w='Maintenance window (2:00 AM-6:00 AM)')
    finally:
        t.cleanup()


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class MakeGroupScriptTests(unittest.TestCase):
    observed = None

    def setUp(self):
        if MakeGroupScriptTests.observed is None:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, 'fields.html')
                with open(path, 'w', encoding='utf-8') as fh:
                    fh.write(schedule_fields())
                proc = subprocess.run([shutil.which('node'), HARNESS, REPO, path], capture_output=True,
                                      text=True, cwd=REPO, timeout=120)
            if proc.returncode != 0:
                raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
            MakeGroupScriptTests.observed = json.loads(proc.stdout)
        self.obs = MakeGroupScriptTests.observed

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_it_opens_the_new_channel_group_flow_wide(self):
        self.assertEqual(self.obs['calls'][0], 'GET /api/sports/events/1/group')
        g = self.obs['group']
        self.assertEqual(g['title'], 'New channel group')
        self.assertNotIn('modal-narrow', g['cls'])
        self.assertTrue(self.obs['template'], "the route's schedule fields are on the page for the check screen")

    def test_the_group_screen_says_what_a_game_adds(self):
        g = self.obs['group']
        self.assertIn("You don't need to create a group to perform a one-off check", g['lead'])
        self.assertNotIn('<strong>', g['lead'])
        self.assertEqual(g['why'], 'The 3 channels carrying it live, the same 3 its league page counts, healthiest first.')
        self.assertEqual(g['name'], 'Harborview Gulls at Ironvale Bears - Dec 1')
        self.assertEqual(g['delLabel'], 'Delete this group and its health check after the game')
        self.assertEqual(g['del'], {'on': False, 'row': True, 'at': False, 'value': '2099-12-01T22:30'})

    def test_the_list_links_each_channel_and_lines_up_its_health(self):
        rows = self.obs['group']['rows']
        self.assertTrue(self.obs['group']['scored'])
        self.assertEqual([r['href'] for r in rows], ['/channels/11', '/channels/12', '/channels/13'])
        self.assertEqual({r['target'] for r in rows}, {'_blank'})
        self.assertEqual(rows[0]['name'], 'PHL <11>', 'the name is escaped, not markup')
        self.assertEqual([r['health'] for r in rows], ['90', '40', '-'])
        self.assertEqual(rows[0]['meta'], '1080p60')

    def test_a_list_without_scores_keeps_three_columns(self):
        self.assertEqual(self.obs['plain'], {'scored': False, 'health': False, 'href': '/channels/3'})

    def test_the_delete_date_starts_at_the_end_and_refuses_the_past(self):
        self.assertTrue(self.obs['delOn']['del']['at'])
        self.assertEqual(self.obs['pastRefused']['title'], 'New channel group')
        self.assertIn('already passed', self.obs['pastRefused']['error'])

    def test_an_existing_group_hides_the_delete_date_and_says_its_own(self):
        e = self.obs['existing']
        self.assertFalse(e['del']['row'])
        self.assertFalse(e['del']['at'])
        self.assertEqual(e['primary'], 'Add channels')
        self.assertIn('Add to "PHL usual" (9) - deletes Dec', e['options'][1])
        self.assertEqual(e['options'][2], 'Add to "Keepers" (4)')
        self.assertIn('"PHL usual" is set to be deleted', e['notices'])
        self.assertIn('The channels you add go with it', e['notices'])
        b = self.obs['backToNew']
        self.assertTrue(b['del']['on'] and b['del']['at'], 'back to a new group, the delete date is as it was left')

    def test_create_is_the_shipped_check_screen_and_carries_the_game_and_date(self):
        self.assertEqual(self.obs['check']['title'], 'New channel group')
        c = self.obs['create']
        self.assertEqual(c['group_name'], 'Harborview Gulls at Ironvale Bears - Dec 1')
        self.assertEqual(c['channel_ids'], [11, 12, 13])
        self.assertEqual(c['event_id'], 1)
        self.assertEqual(c['delete_at'], '2099-12-02T08:30:00.000Z')
        self.assertIn('It is deleted', self.obs['toast'])

    def test_the_add_carries_the_game(self):
        self.assertEqual(self.obs['add']['event_id'], 1)
        self.assertEqual(self.obs['add']['channel_ids'], [11, 12, 13])

    def test_a_greyed_item_says_why_and_asks_nothing(self):
        self.assertEqual(self.obs['why']['calls'], 0)
        self.assertIn('Nothing carries this game live', self.obs['why']['toast'])


if __name__ == '__main__':
    unittest.main()
