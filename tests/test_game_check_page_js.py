"""A game's health check page in jsdom, over the real page (dev/changelog/1888, mockup 77).

The channel group page's script in its game mode: the table has # and Last checked (last by
default) and no participation switches; the category sits under the name; a row whose test
another game's check took names and links that game; the bar counts the game's last pass; Test
selected runs the game's check over every picked channel; Remove opens the stop-using dialog,
waits for a reason and posts the answer; the row menu has Preview, Test this channel now
and Remove; Stop posts to the game's own stop route.

The page and its rows are what the Flask app renders for a seeded game; the scripts are the
shipped files; the network is faked by tests/support/game_check_page.mjs.

    python3 -m unittest tests.test_game_check_page_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HARNESS = os.path.join(REPO, 'tests', 'support', 'game_check_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

from app import channel_tester  # noqa: E402
from app.database import OnDemandTestJob, SportsEvent, SportsFollow, SportsLeague, db  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.tester import running_status  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test,  # noqa: E402
                                make_guide_match, one_stream)

_OBS = None


def _observe():
    global _OBS
    if _OBS is not None:
        return _OBS
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='game_check_page_js_')
    try:
        now = datetime.utcnow().replace(microsecond=0)
        race = now + timedelta(hours=2)
        league = SportsLeague(tsdb_id=9401, name='Pretend Racing', sport='Motorsport', current_season='2099',
                              match_terms=json.dumps(['PFL']))
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        event = SportsEvent(tsdb_id=8401, league_id=league.id, name='Grand Final', start_at=race,
                            guide_start=race, local_date=race.date())
        other = SportsEvent(tsdb_id=8402, league_id=league.id, name='Qualifying', start_at=race - timedelta(days=1),
                            local_date=race.date())
        job = OnDemandTestJob(name='Racing feeds', status='COMPLETED')
        db.session.add_all([event, other, job])
        db.session.flush()
        chs = []
        for i, (name, score) in enumerate((('Alpha East', 90), ('Bravo West', 70), ('Charlie HD', 50)), 1):
            ch = make_channel(make_account(f'Account {i}'), stream_id=700 + i, name=name,
                              category_name='Sport Networks')
            ch.health_score = score
            db.session.flush()
            make_guide_match(event, ch, race - timedelta(minutes=30), hours=3.5, title='PFL Racing')
            chs.append(ch)
        a, b, c = chs
        make_channel_test(a, all_null=False, status='COMPLETED', game_check_event_id=event.id)
        make_channel_test(b, all_null=False, status='COMPLETED', game_check_event_id=other.id)
        make_channel_test(c, all_null=False, status='FAILED', job_id=job.id)
        event.channel_check_at = now
        event.channel_check = json.dumps({
            'summary': 'Checked the channels carrying the game when asked: "Alpha East" worked.', 'manual': True, 'recording_id': None, 'running': False,
            'started_at': now.isoformat(), 'ended_at': now.isoformat(), 'plan': 'check 3 channels', 'total': 3,
            'stop': 'count', 'turns': [
                {'channel_id': a.id, 'account_id': a.account_id, 'outcome': 'passed', 'test_id': None, 'covered': False},
                {'channel_id': c.id, 'account_id': c.account_id, 'outcome': 'failed', 'test_id': None, 'covered': False},
                {'channel_id': b.id, 'account_id': b.account_id, 'outcome': 'refused', 'test_id': None, 'covered': False}]})
        db.session.commit()
        path = f'/sports/events/{event.id}/check'
        meta = {}
        idle = {'is_running': False, 'run_kind': 'job', 'logs': []}
        running = {'is_running': True, 'run_kind': 'game_check', 'game_check_event_id': event.id,
                   'tests': [dict(running_status(a.id)['tests'][0], channel_name=a.name)],
                   'completed_channels': 1, 'total_channels': 3,
                   'current_phase': 'testing', 'logs': [], 'run_started_at': now.isoformat()}
        for key, status in (('done', idle), ('running', running), ('folded', idle)):
            if key == 'folded':
                # A second account's copy of Alpha East's stream, which a recording takes after it,
                # and whose turn failed (dev/changelog/2189).
                d = make_channel(make_account('Account 4'), stream_id=704, name='Alpha East',
                                 category_name='Sport Networks')
                d.health_score = 40
                db.session.flush()
                one_stream(a, d)
                check = json.loads(event.channel_check)
                check['turns'].append({'channel_id': d.id, 'account_id': d.account_id, 'outcome': 'failed',
                                       'test_id': None, 'covered': False})
                event.channel_check = json.dumps(check)
                chs.append(d)
                db.session.commit()
            with channel_tester._lock:
                channel_tester._state = channel_tester.RunState(
                    is_running=status['is_running'], run_kind=status['run_kind'],
                    game_check_event_id=status.get('game_check_event_id'))
            page = t.client.get(path)
            assert page.status_code == 200, page.status_code
            rows = t.client.get(f'/api/sports/events/{event.id}/check/rows')
            assert rows.status_code == 200, rows.status_code
            with open(os.path.join(tmp, f'{key}.html'), 'w', encoding='utf-8') as fh:
                fh.write(page.get_data(as_text=True))
            with open(os.path.join(tmp, f'{key}-rows.json'), 'w', encoding='utf-8') as fh:
                json.dump(rows.get_json(), fh)
            meta[key] = {'path': path, 'event_id': event.id, 'channel_ids': [ch.id for ch in chs], 'status': status}
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()
        with open(os.path.join(tmp, 'meta.json'), 'w', encoding='utf-8') as fh:
            json.dump(meta, fh)
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stderr[-4000:]}')
        _OBS = {'obs': json.loads(proc.stdout), 'meta': meta}
        return _OBS
    finally:
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class GameCheckPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.meta = got['obs'], got['meta']
        m = cls.meta['done']
        cls.A, cls.B, cls.C = m['channel_ids']
        cls.eid = m['event_id']

    def _ran_clean(self, obs):
        self.assertNotIn('threw', obs)
        self.assertEqual(obs['errors'], [])

    def test_both_pages_boot_clean(self):
        self.assertEqual(self.obs['done']['errors'], [])
        self.assertEqual(self.obs['running']['errors'], [])

    def test_the_table_is_the_games(self):
        obs = self.obs['done']['table']
        self._ran_clean(obs)
        headers = [h for h in obs['headers'] if h]
        self.assertEqual(headers[:3], ['#', 'Channel', 'Status'])
        self.assertEqual(headers[-1], 'Last checked', 'Last checked is the last column by default')
        self.assertNotIn('Recording', headers)
        self.assertNotIn('Health check', headers)
        self.assertEqual(obs['order'], [self.A, self.B, self.C], 'in the order a recording takes them')
        self.assertEqual(obs['stars'], [obs['order'][0]], 'one star, on the channel a recording takes first')
        self.assertEqual(obs['sub_a'], 'Sport Networks', 'the category is on a line under the name')
        self.assertEqual(obs['source_b'], 'From the check of Qualifying', "another game's check is named and linked")
        self.assertIn('Today, ', obs['tested_c'])
        self.assertIn('just now', obs['tested_c'])
        self.assertIn('Worked 1', obs['legend'])
        self.assertIn('Failed 1', obs['legend'])
        self.assertIn('Skipped 1', obs['legend'])
        self.assertIn('Reached 3 / 3', obs['legend'])
        self.assertIn('when asked', obs['label'])

    def test_the_summary_card_says_how_far_and_no_more(self):
        """dev/docs/BUGS.md 2026-12-06 @ 04:00:36 PM: the card printed game_check.summary()
        whole, a sentence per channel the table below already shows (3,500 characters for a
        14-channel game)."""
        obs = self.obs['done']['table']
        self._ran_clean(obs)
        self.assertEqual(obs['plan'], 'How far it goes: check 3 channels.')
        self.assertNotIn('Alpha East', obs['plan'])

    def test_test_selected_runs_the_games_check_over_the_picked(self):
        obs = self.obs['done']['test_selected']
        self._ran_clean(obs)
        self.assertTrue(obs['disabled_before'])
        self.assertFalse(obs['disabled_after'])
        # Every picked channel, whatever is filtered out of view; the server walks them in the order
        # a recording takes them, whatever order they arrive in.
        [post] = obs['posts']
        self.assertEqual(post['url'], f'/api/sports/events/{self.eid}/check')
        self.assertEqual(sorted(post['body']['channel_ids']), sorted([self.A, self.C]))

    def test_remove_asks_why_and_posts_the_answer(self):
        """Remove opens the stop-using dialog (dev/changelog/1889): nothing is sent until a reason is
        picked, then the answer goes to the game's remove route and the dialog closes."""
        obs = self.obs['done']['remove']
        self._ran_clean(obs)
        self.assertTrue(obs['disabled_before'])
        self.assertFalse(obs['disabled_after'])
        self.assertEqual(obs['dialog']['title'], 'Remove "Bravo West" from this game')
        self.assertEqual(obs['dialog']['buttons'], ['Cancel', 'Remove'])
        self.assertEqual(obs['dialog']['note'], 'Pick a reason first.')
        self.assertIn('stops counting for this game, kept as "Not this game"', obs['what'])
        self.assertEqual(obs['posts'], [
            {'url': f'/api/sports/events/{self.eid}/remove',
             'body': {'keep': 'game', 'reach': 'stream', 'reason': 'wrong_game', 'note': '', 'channel_ids': [self.B]}}])
        self.assertFalse(obs['open_after'])

    def test_the_row_menu_is_the_games(self):
        obs = self.obs['done']['row_menu']
        self._ran_clean(obs)
        self.assertEqual(obs['items'], ['Channel details', 'Preview', 'Test this channel now', 'Remove…'])

    def test_each_accounts_copy_of_a_stream_is_in_its_opened_row(self):
        """dev/docs/BUGS.md 2026-12-22 (the game check page shows each account's copy): a game's row
        named one account's copy of a stream and said nothing of the others a recording moves to.
        Its opened row lists every account, as a group's page does, the copy a recording starts on
        marked used first and the others as backups with no switch; the bar counts a stream once,
        at the best its copies did, so an older check's turn on another copy is not a fourth
        channel."""
        obs = self.obs['folded']['table']
        self._ran_clean(obs)
        d = self.meta['folded']['channel_ids'][3]
        self.assertEqual(obs['order'], [self.A, self.B, self.C], 'the other copy is not a row of its own')
        self.assertEqual(obs['stars'], [self.A])
        opened = self.obs['folded']['opened']
        self._ran_clean(opened)
        self.assertIn('One channel, on 2 accounts.', opened['lede'])
        self.assertEqual([(x['own'], x['other']) for x in opened['lines']], [(self.A, None), (None, d)])
        self.assertIn('used first', opened['lines'][0]['text'])
        self.assertIn('Account 4', opened['lines'][1]['text'])
        self.assertIn('backup', opened['lines'][1]['text'])
        self.assertEqual(opened['lines'][1]['switches'], 0, "a game's copy has no group switch to move")

    def test_the_bar_counts_a_stream_once(self):
        """dev/docs/BUGS.md 2026-12-22 (the game check page shows each account's copy): a check's
        turns on two accounts' copies of one stream counted as two channels. The bar counts the
        stream once, at the best its copies did."""
        obs = self.obs['folded']['table']
        self._ran_clean(obs)
        self.assertIn('Reached 3 / 3', obs['legend'], 'three streams, not four turns')
        self.assertIn('Worked 1', obs['legend'])
        self.assertIn('Failed 1', obs['legend'], 'the failed copy does not count against a stream that worked')

    def test_stop_posts_to_the_games_own_route(self):
        obs = self.obs['running']['stop']
        self._ran_clean(obs)
        self.assertTrue(obs['hero'], 'a running check shows its live progress')
        self.assertEqual(obs['posts'], [{'url': f'/api/sports/events/{self.eid}/check/stop', 'body': None}])


if __name__ == '__main__':
    unittest.main()
