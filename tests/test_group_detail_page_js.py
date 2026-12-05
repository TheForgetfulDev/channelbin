"""The group page's confirm dialogs and Remove selected, driven in jsdom over the real page.

dev/docs/BUGS.md 2026-12-05: group-detail.js declared its own `confirmModal(o)`, taking `lines`,
inside its closure. Remove, Force cancel, Remove schedule and Skip next run had been rewritten
to util.js::confirmModal({message, ...}), reached the local one instead and threw
`Cannot read properties of undefined (reading 'map')` on every click, on every group page.
Each of the four is clicked here and must open its dialog and reach its route.

A row showing another check's result names that check (dev/changelog/1887).

Remove selected (dev/changelog/1886) takes the visible selection out of the group in one
request to the route a single Remove uses, behind one confirm naming the count. The server's
two refusals reach it as they reach a single Remove: the last channel with Recording on asks
the §15 question, and a recording running right now refuses outright.

The page and its rows are what the Flask app renders for seeded groups; the scripts are the
shipped files; the network is faked by tests/support/group_detail_page.mjs.

    python3 -m unittest tests.test_group_detail_page_js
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
HARNESS = os.path.join(REPO, 'tests', 'support', 'group_detail_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

from app.database import db  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test,  # noqa: E402
                                make_group, set_check)

_OBS = None


def _observe():
    global _OBS
    if _OBS is not None:
        return _OBS
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='group_detail_page_js_')
    try:
        acc = make_account()
        chs = [make_channel(acc, name=n) for n in ('Alpha East', 'Bravo West', 'Charlie HD')]
        sched = make_group(name='Sharks feeds', members=chs, in_guide=False)
        set_check(sched, status='SCHEDULED', recurring=True)
        stuck = make_group(name='Stuck check', members=chs[:1], in_guide=False)
        set_check(stuck, status='RUNNING')
        # Alpha East's latest finished test is another check's, Bravo West's this one's.
        hockey = make_group(name='Hockey', members=chs[:1], in_guide=False, recording=False,
                            job_name='Hockey check')
        db.session.flush()
        make_channel_test(chs[0], job_id=hockey.check.id, status='COMPLETED')
        make_channel_test(chs[1], job_id=sched.check.id, status='COMPLETED')
        db.session.commit()
        meta = {}
        for key, grp in (('sched', sched), ('stuck', stuck)):
            path = f'/channel-groups/{grp.id}'
            page = t.client.get(path)
            assert page.status_code == 200, page.status_code
            rows = t.client.get(f'/api/channel-groups/{grp.id}/detail-rows?job_id={grp.check.id}')
            assert rows.status_code == 200, rows.status_code
            with open(os.path.join(tmp, f'{key}.html'), 'w', encoding='utf-8') as fh:
                fh.write(page.get_data(as_text=True))
            with open(os.path.join(tmp, f'{key}-rows.json'), 'w', encoding='utf-8') as fh:
                json.dump(rows.get_json(), fh)
            meta[key] = {'path': path, 'group_id': grp.id, 'job_id': grp.check.id,
                         'group_name': grp.name, 'channel_ids': [c.id for c in chs]}
        with open(os.path.join(tmp, 'meta.json'), 'w', encoding='utf-8') as fh:
            json.dump(meta, fh)
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stderr[-4000:]}')
        _OBS = {'obs': json.loads(proc.stdout), 'meta': meta}
        return _OBS
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class GroupPageDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.meta = got['obs'], got['meta']
        m = cls.meta['sched']
        cls.job_api = f"/api/channel-tests/on-demand/{m['job_id']}"
        cls.remove_url = f"/api/channel-groups/{m['group_id']}/members/remove"
        cls.A, cls.B, cls.C = m['channel_ids']

    def _ran_clean(self, obs):
        self.assertNotIn('threw', obs)
        self.assertEqual(obs['errors'], [])

    def test_both_pages_boot_clean(self):
        self.assertEqual(self.obs['sched']['errors'], [])
        self.assertEqual(self.obs['stuck']['errors'], [])

    def test_a_row_showing_another_checks_result_names_it(self):
        """dev/changelog/1887: a row's test from another check never reads the same as this
        check's own; the row names the check, and the bar says how many rows differ."""
        o = self.obs['sched']['sources']
        self._ran_clean(o)
        self.assertEqual([s['text'] for s in o['alpha']], ['From Hockey check'])
        self.assertIn('the "Hockey check" health check', o['alpha'][0]['tip'])
        self.assertEqual(o['bravo'], [])
        self.assertIn('1 channel from another test', o['legend'])
        self.assertIn('1 channel in the list shows the result of another test', o['bar_tip'])
        self.assertIn('This check has no finished test of it newer than that one', o['alpha'][0]['tip'])

    def test_a_status_note_wraps_instead_of_widening_the_table(self):
        """dev/docs/BUGS.md 2026-12-05 @ 08:06:11 AM: every .gd-table cell is held to one line, so a
        "From <check name>" note under a status widened the Status column until the table no
        longer fit a laptop window and the page drew its phone cards. The note sits in the
        status cell, and that cell's notes are the ones style.css lets wrap."""
        o = self.obs['sched']['sources']
        self._ran_clean(o)
        self.assertEqual([s['cell'] for s in o['alpha']], ['gd-c-status'])
        with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as fh:
            css = fh.read()
        self.assertRegex(css, r'\.gd-table td\.gd-c-status \.gd-sub\s*\{[^}]*white-space:\s*normal')

    def test_skip_next_run_asks_then_posts(self):
        o = self.obs['sched']['skip_next']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Skip next run')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Skip next run'])
        self.assertEqual([(p['method'], p['url']) for p in o['posts']],
                         [('POST', f'{self.job_api}/skip-next')])

    def test_remove_schedule_asks_then_posts(self):
        o = self.obs['sched']['unschedule']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Remove schedule')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Remove schedule'])
        self.assertEqual([(p['method'], p['url']) for p in o['posts']],
                         [('POST', f'{self.job_api}/unschedule')])

    def test_force_cancel_asks_then_posts(self):
        o = self.obs['stuck']['force_cancel']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Force cancel check')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Force cancel'])
        job = self.meta['stuck']['job_id']
        self.assertEqual([(p['method'], p['url']) for p in o['posts']],
                         [('POST', f'/api/channel-tests/on-demand/{job}/force-cancel')])

    def test_remove_one_channel_asks_then_posts(self):
        o = self.obs['sched']['remove_one']
        self._ran_clean(o)
        self.assertEqual(o['menu_label'], 'Remove from group')
        self.assertEqual(o['dialog']['title'], 'Remove from group')
        self.assertIn('"Alpha East" is removed from this group. It is not deleted', o['dialog']['body'])
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Remove'])
        self.assertEqual(o['posts'], [{'url': self.remove_url, 'method': 'POST',
                                       'body': {'channel_ids': [self.A], 'confirm': False}}])

    def test_remove_selected_is_off_until_something_is_selected(self):
        o = self.obs['sched']['remove_selected']
        self.assertIs(o['disabled_before'], True)
        self.assertIs(o['disabled_after'], False)

    def test_remove_selected_asks_once_naming_the_count_and_posts_them_together(self):
        o = self.obs['sched']['remove_selected']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Remove from group')
        self.assertIn('2 channels are removed from this group. They are not deleted', o['dialog']['body'])
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Remove'])
        self.assertEqual(o['posts'], [{'url': self.remove_url, 'method': 'POST',
                                       'body': {'channel_ids': [self.B, self.C], 'confirm': False}}])
        self.assertEqual(o['still_selected'], [], 'a removed channel stays selected')

    def test_the_last_recording_channel_leaving_asks_and_resends_with_confirm(self):
        o = self.obs['sched']['remove_last_recording']
        self._ran_clean(o)
        self.assertEqual(o['first']['title'], 'Remove from group')
        self.assertEqual(o['second']['title'], 'Turn off the last recording member?')
        self.assertIn('The 2 selected members are the last members', o['second']['body'])
        self.assertIn('1 scheduled recording', o['second']['body'])
        bodies = [p['body'] for p in o['posts'] if p['url'] == self.remove_url]
        self.assertEqual(bodies, [{'channel_ids': [self.B, self.C], 'confirm': False},
                                  {'channel_ids': [self.B, self.C], 'confirm': True}])

    def test_a_running_recording_refuses_with_no_way_to_force_it(self):
        o = self.obs['sched']['remove_while_recording']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'This group is recording right now')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Open the recording'])
        bodies = [p['body'] for p in o['posts'] if p['url'] == self.remove_url]
        self.assertEqual(bodies, [{'channel_ids': [self.B], 'confirm': False}])


if __name__ == '__main__':
    unittest.main()
