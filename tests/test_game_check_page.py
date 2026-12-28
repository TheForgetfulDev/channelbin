"""A game's health check page (dev/changelog/1888): the stored link from a test to the game check
that ran it, the pass kept on the game as it goes, Stop, Test selected, Remove on channels,
the page and its rows, and the group page naming a game's check as a row's source."""
import json
import os
import re
import sqlite3
import sys
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.fakes import TurnsInOrder, own_app_context  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test, make_group,  # noqa: E402
                                make_guide_match, make_recording)

from app import admission, channel_tester, db, game_check, migrations  # noqa: E402
from app.database import (REC_STATUS_SCHEDULED, ChannelTest, OnDemandTestJob, SportsEvent,  # noqa: E402
                          SportsFollow, SportsLeague, SportsMatch)

TITLE = 'PFL Racing'


class _Game(unittest.TestCase):
    """One race two hours out on three channels, each on an account of its own."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(self._reset_tester)
        self.t.sandbox_config({
            'display': {'timezone': 'America/New_York', 'time_format': '12h'},
            'recording': {'live_thumbnail': {'enabled': False}},
            'channel_testing': {'connect_retries': 0, 'connect_timeout_seconds': 1,
                                'connect_retry_delay_seconds': 0, 'test_duration_seconds': 1,
                                'wait_between_channels_seconds': 0}})
        self.now = datetime.utcnow().replace(second=0, microsecond=0)
        self.race = self.now + timedelta(hours=2)
        league = SportsLeague(tsdb_id=9301, name='Pretend Racing', sport='Motorsport',
                              current_season='2099', match_terms=json.dumps(['PFL']))
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        self.event = SportsEvent(tsdb_id=8301, league_id=league.id, name='Pretend Grand Final Race 35',
                                 start_at=self.race, guide_start=self.race, local_date=self.race.date())
        db.session.add(self.event)
        db.session.commit()
        self.channels = []
        for i, score in enumerate((80, 60, 40), 1):
            acc = make_account(f'Account {i}', max_connections=1)
            ch = make_channel(acc, stream_id=900 + i, name=f'Sport {i}')
            ch.health_score = score
            db.session.flush()
            make_guide_match(self.event, ch, self.race - timedelta(minutes=30), hours=3.5, title=TITLE)
            self.channels.append(ch)
        db.session.commit()
        self.checked = []
        self.verdicts = {}
        self.during = None   # called inside each fake test, before it returns
        self.gate = TurnsInOrder()

    def _reset_tester(self):
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()

    def _fake_test(self, app, channel_id, *a, **kw):
        self.checked.append(channel_id)
        verdict = self.verdicts.get(channel_id, 'COMPLETED')
        # A pass checks on every account at once (dev/changelog/2426), so this runs on a
        # worker's thread for all but the first account. The stand-ins end in the order they
        # began, each once the rest of the pass has settled.
        with self.gate.turn(), own_app_context(app):
            if self.during:
                self.during(channel_id)
            if verdict is None:
                return None
            return self._write_test(app, channel_id, verdict)

    def _write_test(self, app, channel_id, verdict):
        with app.app_context():
            from app.database import Channel
            t = make_channel_test(db.session.get(Channel, channel_id), all_null=False, status=verdict,
                                  resolution='1920x1080', fps=60,
                                  test_started_at=datetime.utcnow(), test_ended_at=datetime.utcnow())
            db.session.commit()
            return t.id

    def start(self, **kw):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            found = channel_tester.start_game_check(self.t.app, self.event.id, wait=True, **kw)
        db.session.expire_all()
        return found

    def record(self):
        db.session.expire_all()
        return game_check._check_record(db.session.get(SportsEvent, self.event.id))

    def wait_for_check(self):
        """Wait for the game check a route started on a thread of its own."""
        for thread in threading.enumerate():
            if thread.name == f'gamecheck-event-{self.event.id}':
                thread.join(20)
                self.assertFalse(thread.is_alive(), 'the game check never ended')
        db.session.expire_all()


class TestLinkAndPassTests(_Game):

    def test_a_game_checks_tests_name_the_game(self):
        """Each test a game's check runs carries the game (ChannelTest.game_check_event_id), so any
        page can name that check as a row's source; a test of anything else carries none."""
        # A day old, so the pass checks the channel again rather than counting a recent pass.
        other = make_channel_test(self.channels[0], all_null=False, status='COMPLETED',
                                  test_started_at=self.now - timedelta(days=1),
                                  test_ended_at=self.now - timedelta(days=1))
        db.session.commit()
        self.assertIsNone(self.start(plan=game_check.Plan(game_check.RULE_CHECKS, 3, own=True)))
        tests = ChannelTest.query.filter(ChannelTest.id != other.id).all()
        self.assertEqual(len(tests), 3)
        self.assertTrue(all(t.game_check_event_id == self.event.id for t in tests))
        self.assertIsNone(db.session.get(ChannelTest, other.id).game_check_event_id)

    def test_the_pass_is_kept_on_the_game_turn_by_turn(self):
        """While the pass runs, each finished turn is already on the game; a finished pass keeps its
        turns and its stop, and is no longer marked running."""
        seen = []
        self.during = lambda cid: seen.append(len(self.record().get('turns') or []))
        self.verdicts[self.channels[1].id] = 'FAILED'
        self.start(plan=game_check.Plan(game_check.RULE_CHECKS, 3, own=True))
        self.assertEqual(seen, [0, 1, 2], 'each turn was written as it ended')
        rec = self.record()
        self.assertFalse(rec['running'])
        self.assertEqual([t['outcome'] for t in rec['turns']], ['passed', 'failed', 'passed'])
        self.assertEqual(rec['stop'], game_check.STOP_COUNT)
        self.assertTrue(rec['manual'])
        view = game_check.pass_view(db.session.get(SportsEvent, self.event.id), live=False)
        self.assertEqual(view['state'], game_check.PASS_DONE)
        self.assertEqual(game_check.pass_counts(view['turns']),
                         {'worked': 2, 'failed': 1, 'skipped': 0, 'cut_off': 0, 'reached': 3, 'checks': 3})

    def test_a_pass_that_never_finished_reads_as_cut_off(self):
        """A pass started and never ended (ChannelBin stopped while it ran) is not the pass before it:
        with nothing live behind it the page says it did not finish, and what it reached stays."""
        game_check.note_pass_start(self.event.id, True, None, 'check 3 channels', 3)
        turn = game_check.Turn(game_check.Candidate(self.channels[0].id, 'Sport 1', None, ''),
                               game_check.OUTCOME_PASSED, test_id=None)
        game_check.note_turn(self.event.id, turn)
        db.session.expire_all()
        ev = db.session.get(SportsEvent, self.event.id)
        self.assertEqual(game_check.pass_view(ev, live=False)['state'], game_check.PASS_CUT_OFF)
        self.assertEqual(game_check.pass_view(ev, live=True)['state'], game_check.PASS_RUNNING)
        self.assertEqual(len(game_check.pass_view(ev, live=False)['turns']), 1)
        self.assertIsNone(ev.channel_check_at, 'a start never moves the time the automatic check reads')

    def test_a_check_that_could_not_run_leaves_no_old_turns(self):
        """A refusal kept on the game (no pass) carries no turns from a pass before it, and the page
        says it could not run, in its words, never that the last check finished."""
        self.start(plan=game_check.Plan(game_check.RULE_CHECKS, 1, own=True))
        game_check.note_event_pass(self.event.id, 'The check could not run: busy.', None, manual=False)
        self.assertEqual(self.record()['turns'], [])
        view = game_check.pass_view(db.session.get(SportsEvent, self.event.id), live=False)
        self.assertEqual(view['state'], game_check.PASS_NOT_RUN)
        self.assertEqual(view['summary'], 'The check could not run: busy.')

    def test_the_pass_is_not_running_when_the_tester_is_given_back(self):
        """The walk keeps its end on the game before the tester is released, so the page, which
        reads 'running with nothing live' as cut off, never sees a finished pass that way."""
        seen = []
        real = channel_tester._end_run

        def spy():
            seen.append(self.record().get('running'))
            real()
        with mock.patch.object(channel_tester, '_end_run', side_effect=spy):
            self.start(plan=game_check.Plan(game_check.RULE_CHECKS, 2, own=True))
        self.assertEqual(seen, [False])

    def test_a_running_pass_never_shows_the_words_of_the_pass_before(self):
        """The words are the pass's own: empty while it runs and until they are written."""
        self.start(plan=game_check.Plan(game_check.RULE_CHECKS, 1, own=True))
        ev = lambda: db.session.get(SportsEvent, self.event.id)  # noqa: E731
        self.assertTrue(game_check.pass_view(ev(), live=False)['summary'])
        game_check.note_pass_start(self.event.id, True, None, 'check 1 channel', 1)
        db.session.expire_all()
        self.assertEqual(game_check.pass_view(ev(), live=True)['summary'], '')
        game_check.note_pass_end(self.event.id, game_check.Pass())
        db.session.expire_all()
        view = game_check.pass_view(ev(), live=False)
        self.assertEqual(view['state'], game_check.PASS_DONE)
        self.assertEqual(view['summary'], '', 'its words are not written yet')

    def test_a_walk_that_raises_keeps_what_it_reached_and_says_so(self):
        """A pass that raises is not left running: what it reached stays, the error is kept, the
        page says it ended on an error, and the tester is given back. The sweep's words after it
        sum that pass up and keep its turns."""
        def boom(cid):
            if cid == self.channels[1].id:
                raise RuntimeError('probe exploded')
        self.during = boom
        with self.assertRaises(RuntimeError):
            self.start(plan=game_check.Plan(game_check.RULE_CHECKS, 3, own=True))
        rec = self.record()
        self.assertFalse(rec['running'])
        self.assertIn('probe exploded', rec['error'])
        # The first account's check had ended, and the third's was in flight and finished.
        self.assertEqual([t['channel_id'] for t in rec['turns']], [self.channels[0].id, self.channels[2].id])
        view = game_check.pass_view(db.session.get(SportsEvent, self.event.id), live=False)
        self.assertEqual(view['state'], game_check.PASS_ERROR)
        self.assertFalse(channel_tester.is_running())
        self.assertNotIn(admission.KIND_TESTER, admission.active_kinds())
        game_check.note_event_pass(self.event.id, 'The check ended on an error: probe exploded', None, manual=False)
        db.session.expire_all()
        view = game_check.pass_view(db.session.get(SportsEvent, self.event.id), live=False)
        self.assertEqual(view['state'], game_check.PASS_ERROR)
        self.assertEqual(len(view['turns']), 2)
        self.assertEqual(view['summary'], 'The check ended on an error: probe exploded')


class StopTests(_Game):

    def test_stop_ends_the_pass_and_gives_the_tester_back(self):
        """Stop on the game's page stops its check at the next turn: the pass says it was stopped,
        keeps what it reached, the tester and its admission ticket are released, and the game's
        record is no longer running."""
        client = self.t.app.test_client()
        # A second channel on the first account: it would be that account's next check.
        extra = make_channel(self.channels[0].account, stream_id=990, name='Sport 1 HD')
        make_guide_match(self.event, extra, self.race - timedelta(minutes=30), hours=3.5, title=TITLE)
        db.session.commit()
        pressed = []

        def press(cid):
            # As the first check ends, with the other two accounts' checks in flight.
            if not pressed:
                pressed.append(cid)
                r = client.post(f'/api/sports/events/{self.event.id}/check/stop')
                self.assertEqual(r.status_code, 200, r.get_json())
        self.during = press
        self.start(plan=game_check.Plan(game_check.RULE_CHECKS, 4, own=True))
        self.assertEqual(sorted(self.checked), sorted(c.id for c in self.channels),
                         'nothing after the stop was checked')
        rec = self.record()
        self.assertEqual(rec['stop'], game_check.STOP_STOPPED)
        self.assertFalse(rec['running'])
        self.assertEqual(len(rec['turns']), 3, 'the checks in flight finished and are kept')
        self.assertIn('Stop was pressed', rec['summary'])
        self.assertFalse(channel_tester.is_running())
        self.assertNotIn(admission.KIND_TESTER, admission.active_kinds())
        view = game_check.pass_view(db.session.get(SportsEvent, self.event.id), live=False)
        self.assertEqual(view['state'], game_check.PASS_STOPPED)

    def test_stop_refuses_when_no_check_of_this_game_runs(self):
        client = self.t.app.test_client()
        r = client.post(f'/api/sports/events/{self.event.id}/check/stop')
        self.assertEqual(r.status_code, 409)
        self.assertFalse(channel_tester._state.stop_requested)

    def test_stop_never_stops_another_run(self):
        """Another game's check, or a group's, is never the run this page's Stop stops."""
        client = self.t.app.test_client()
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState(is_running=True, run_kind='game_check',
                                                            game_check_event_id=self.event.id + 1)
        self.assertEqual(client.post(f'/api/sports/events/{self.event.id}/check/stop').status_code, 409)
        self.assertFalse(channel_tester._state.stop_requested)
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState(is_running=True, run_kind='job', current_job_id=4)
        self.assertEqual(client.post(f'/api/sports/events/{self.event.id}/check/stop').status_code, 409)
        self.assertFalse(channel_tester._state.stop_requested)

    def test_stop_reaches_a_recordings_own_check_of_the_game(self):
        """A recording's own check of this game is a check of its channels, shown running on the
        page, so the page's Stop stops it too."""
        from app.database import RecordingSports
        rec = make_recording(status=REC_STATUS_SCHEDULED, name='race', channel_id=self.channels[0].id,
                             start_time=self.race, stop_time=self.race + timedelta(hours=3))
        db.session.flush()
        db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=self.event.tsdb_id, league_name='x',
                                       event_name='x', strength='strong', airing='first', reason='x',
                                       linked_at=self.now, updated_at=self.now))
        db.session.commit()
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState(is_running=True, run_kind='pre_check',
                                                            pre_check_recording_id=rec.id)
        r = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check/stop')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(channel_tester._state.stop_requested)


class TestSelectedTests(_Game):

    def test_test_selected_checks_just_the_picked_channels_afresh(self):
        """Test selected checks only the channels picked, in the order a recording takes them, and
        checks a channel that passed within the last two hours again, since a person asked for a new
        test."""
        make_channel_test(self.channels[2], all_null=False, status='COMPLETED',
                          test_started_at=self.now - timedelta(minutes=10), test_ended_at=self.now - timedelta(minutes=9))
        db.session.commit()
        picked = [self.channels[2].id, self.channels[0].id]
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            r = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check',
                                              json={'channel_ids': picked})
            self.wait_for_check()
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(sorted(self.checked), sorted(picked))
        self.assertEqual(self.checked[0], self.channels[0].id, 'in the order a recording takes them')

    def test_test_selected_says_which_picked_channels_it_left_out(self):
        """A picked channel the game's list leaves out (here switched off for health checks) is not
        checked, and the route names it so the page can say so; the pass looks for what it can check."""
        off = self.channels[2]
        off.test_enabled = False  # participation-write-ok: the channel-wide switch, set up by the test
        db.session.commit()
        picked = [self.channels[0].id, off.id]
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            r = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check',
                                              json={'channel_ids': picked})
            self.wait_for_check()
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()['left_out'], [off.id])
        self.assertEqual(self.checked, [self.channels[0].id])
        self.assertEqual(self.record()['total'], 1)
        self.assertEqual(self.record()['plan'], 'check 1 channel', 'it looks for what it can check')

    def test_test_selected_takes_no_other_choices(self):
        client = self.t.app.test_client()
        r = client.post(f'/api/sports/events/{self.event.id}/check', json={'channel_ids': [1], 'rule': 'checks'})
        self.assertEqual(r.status_code, 400)
        r = client.post(f'/api/sports/events/{self.event.id}/check', json={'channel_ids': []})
        self.assertEqual(r.status_code, 400)


class RemoveTests(_Game):
    """Remove on the game page goes through the stop-using dialog's route (dev/changelog/1889)."""

    def remove(self, client, ids, **kw):
        body = {'channel_ids': ids, 'keep': 'game', 'reach': 'one', 'reason': 'wrong_game', 'note': '', **kw}
        return client.post(f'/api/sports/events/{self.event.id}/remove', json=body)

    def test_remove_on_channels_takes_their_listings_of_this_game_and_undo_puts_them_back(self):
        client = self.t.app.test_client()
        cid = self.channels[1].id
        with mock.patch('app.scheduler.queue_sports_match'):
            r = self.remove(client, [cid])
            self.assertEqual(r.status_code, 200, r.get_json())
            (answer_id,) = r.get_json()['answer_ids']
            db.session.expire_all()
            marked = {m.channel_id for m in SportsMatch.query.filter(SportsMatch.rejected_at.isnot(None))}
            self.assertEqual(marked, {cid})
            self.assertEqual(client.post(f'/api/channel-avoids/{answer_id}/undo').status_code, 200)
        db.session.expire_all()
        self.assertEqual(SportsMatch.query.filter(SportsMatch.rejected_at.isnot(None)).count(), 0)

    def test_undo_never_takes_back_a_listing_marked_wrong_before(self):
        """A listing of the channel already marked wrong (in the listings dialog, before answers were
        kept) is not one this answer marked, so its Undo leaves it marked."""
        client = self.t.app.test_client()
        ch = self.channels[1]
        earlier = make_guide_match(self.event, ch, self.event.start_at + timedelta(hours=6), title='PFL Replay')
        earlier.rejected_at = datetime.utcnow()
        db.session.commit()
        earlier_id = earlier.id
        with mock.patch('app.scheduler.queue_sports_match'):
            r = self.remove(client, [ch.id])
            self.assertEqual(r.status_code, 200, r.get_json())
            client.post(f'/api/channel-avoids/{r.get_json()["answer_ids"][0]}/undo')
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(SportsMatch, earlier_id).rejected_at)

    def test_remove_refuses_a_bad_body(self):
        client = self.t.app.test_client()
        self.assertEqual(self.remove(client, 'x').status_code, 400)
        self.assertEqual(self.remove(client, [self.channels[1].id], reason='').status_code, 400)


class PageTests(_Game):

    def test_the_page_lists_the_games_channels_with_each_tests_source(self):
        """The rows are the game's channels in order; a row whose latest test this game's check took
        names no source, one another check took names that check."""
        job = OnDemandTestJob(name='Racing feeds', status='COMPLETED')
        db.session.add(job)
        db.session.flush()
        make_channel_test(self.channels[0], all_null=False, status='COMPLETED', game_check_event_id=self.event.id)
        make_channel_test(self.channels[1], all_null=False, status='COMPLETED', job_id=job.id)
        db.session.commit()
        client = self.t.app.test_client()
        page = client.get(f'/sports/events/{self.event.id}/check')
        self.assertEqual(page.status_code, 200)
        html = page.data.decode()
        self.assertIn('isGame: true', html)
        self.assertIn('Run a health check', html)
        # The shared Channels card speaks of a game's page: no participation switches, no members.
        self.assertNotIn('participation', html.lower())
        self.assertIn('for every game&#39;s health check page', html)
        data = client.get(f'/api/sports/events/{self.event.id}/check/rows').get_json()
        rows = {r['channel_id']: r for r in data['rows']}
        self.assertEqual([r['order'] for r in data['rows']], [1, 2, 3])
        self.assertIsNone(rows[self.channels[0].id]['test_source'])
        self.assertEqual(rows[self.channels[1].id]['test_source']['kind'], 'check')
        self.assertEqual(rows[self.channels[1].id]['test_source']['job_name'], 'Racing feeds')
        self.assertEqual(data['pass']['state'], game_check.PASS_NEVER)
        # The script compares states against the server's names, never typed copies.
        found = re.search(r'passStates: (\{[^}]*\}),', html)
        self.assertIsNotNone(found)
        self.assertEqual(json.loads(found.group(1)), game_check.PASS_STATES)
        # The star: the channel a recording would start on now (sports_view.channel_now()), only it.
        self.assertEqual({cid: r['best'] for cid, r in rows.items() if r['best']},
                         {self.channels[0].id: 'record'})

    def test_a_missing_game_is_a_404(self):
        client = self.t.app.test_client()
        self.assertEqual(client.get('/sports/events/99999/check').status_code, 404)
        self.assertEqual(client.get('/api/sports/events/99999/check/rows').status_code, 404)


class GroupSourceTests(_Game):

    def test_a_group_row_names_the_games_check_and_links_its_page(self):
        """dev/changelog/1887 called a game's check "a test on its own"; with the stored link the
        group page names the game and links to its check page."""
        group = make_group('Racing', [self.channels[0]])
        db.session.commit()
        make_channel_test(self.channels[0], all_null=False, status='COMPLETED', game_check_event_id=self.event.id)
        db.session.commit()
        data = self.t.app.test_client().get(f'/api/channel-groups/{group.id}/detail-rows').get_json()
        src = data['rows'][0]['test_source']
        self.assertEqual(src['kind'], 'game')
        self.assertEqual(src['game_name'], 'Pretend Grand Final Race 35')
        self.assertEqual(src['url'], f'/sports/events/{self.event.id}/check')


class MigrationTests(unittest.TestCase):

    def test_the_column_and_its_index_are_added_and_the_step_reruns(self):
        conn = sqlite3.connect(':memory:')
        cur = conn.cursor()
        cur.execute('CREATE TABLE channel_tests (id INTEGER PRIMARY KEY, channel_id INTEGER)')
        cur.execute('INSERT INTO channel_tests (channel_id) VALUES (1)')
        conn.commit()
        migrations._m171_test_game_check(conn, cur)
        self.assertIn('game_check_event_id', {r[1] for r in cur.execute('PRAGMA table_info(channel_tests)')})
        self.assertIn('ix_channel_tests_game_check_event_id',
                      {r[1] for r in cur.execute('PRAGMA index_list(channel_tests)')})
        self.assertIsNone(cur.execute('SELECT game_check_event_id FROM channel_tests').fetchone()[0])
        migrations._m171_test_game_check(conn, cur)
        conn.close()


if __name__ == '__main__':
    unittest.main()
