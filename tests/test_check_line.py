"""Health checks wait in line for the tester instead of being refused or dropped (app/check_line.py,
dev/changelog/1900).

Guards dev/docs/BUGS.md 2026-12-05 @ 11:47:14 PM ET: a run route answered "started" before it
held the tester, so a start that lost the race was dropped behind a success; a scheduled run
that fired while the tester was busy was skipped, leaving a one-off check SCHEDULED with a trigger
already used up; and a manual start that then stepped aside for a recording left its row RUNNING
with nothing behind it.
"""
import json
import unittest
from unittest import mock

from app import channel_tester, check_line, db
from app.database import (CHECK_LINE_GAME, CHECK_LINE_JOB, CheckLineEntry, OnDemandTestJob,
                          SportsEvent, SportsLeague)
from tests.support import jobs_render, seed
from tests.support.app import make_test_app


def _make_tester_busy(job_id=None, kind='job'):
    """The state a run in progress leaves, without an admission ticket (_reset_run_state() would
    take one this module would then have to give back)."""
    with channel_tester._lock:
        channel_tester._state.is_running = True
        channel_tester._state.run_kind = kind
        channel_tester._state.current_job_id = job_id


def _free_tester():
    channel_tester._end_run()


class _Base(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(_free_tester)
        self.client = self.t.app.test_client()
        acct = seed.make_account(name='Line Acct')
        self.chans = [seed.make_channel(acct, name=f'Line {n}') for n in range(3)]
        self.job = seed.make_test_job(name='Waiting Check', channels=self.chans, status='COMPLETED')
        self.other = seed.make_test_job(name='Busy Check', channels=self.chans[:1], status='RUNNING')
        db.session.commit()
        self.job_id, self.other_id = self.job.id, self.other.id

    def _entries(self):
        db.session.expire_all()
        return CheckLineEntry.query.order_by(CheckLineEntry.id).all()

    def _request(self, entry):
        return json.loads(entry.request)

    def _status(self, job_id):
        db.session.expire_all()
        return db.session.get(OnDemandTestJob, job_id).status


class RouteClaimsBeforeAnsweringTests(_Base):
    """A run route says "started" only once the tester is this run's (the race, BUGS.md entry)."""

    def test_start_holds_the_tester_for_the_job_when_it_answers(self):
        with mock.patch('app.routes.channel_tests.threading.Thread'):
            resp = self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/start', json={})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        status = channel_tester.get_status()
        self.assertTrue(status['is_running'], 'the route answered before it took the tester')
        self.assertEqual(status['current_job_id'], self.job_id)

    def test_the_thread_is_handed_the_claim(self):
        with mock.patch('app.routes.channel_tests.threading.Thread') as thread:
            self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/start', json={})
        self.assertTrue(thread.call_args.kwargs['kwargs']['claimed'])

    def test_a_thread_that_cannot_start_gives_the_tester_back(self):
        with mock.patch('app.routes.channel_tests.threading.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError("can't start new thread")
            resp = self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/start', json={})
        self.assertEqual(resp.status_code, 500)
        self.assertFalse(channel_tester.is_running())


class BusyRouteOffersToWaitTests(_Base):
    def setUp(self):
        super().setUp()
        _make_tester_busy(self.other_id)

    def test_start_is_refused_with_can_wait_and_what_holds_the_tester(self):
        resp = self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/start', json={})
        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertTrue(body['can_wait'])
        self.assertIn('Busy Check', body['error'])
        self.assertEqual(self._entries(), [])

    def test_start_with_wait_puts_the_whole_check_in_line(self):
        resp = self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/start', json={'wait': True})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()['waiting'])
        self.assertIn('when health check "Busy Check" finishes', resp.get_json()['message'])
        [entry] = self._entries()
        self.assertEqual((entry.kind, entry.job_id), (CHECK_LINE_JOB, self.job_id))
        self.assertIsNone(self._request(entry)['channel_ids'])
        self.assertEqual(self._status(self.job_id), 'COMPLETED', 'a waiting run is not RUNNING')

    def test_test_selected_waits_for_its_channels_and_a_second_ask_adds_up(self):
        a, b = self.chans[0].id, self.chans[1].id
        self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/test-selected',
                         json={'channel_ids': [a], 'wait': True})
        self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/test-selected',
                         json={'channel_ids': [b], 'wait': True})
        [entry] = self._entries()
        self.assertEqual(self._request(entry)['channel_ids'], sorted([a, b]))

    def test_the_whole_list_wins_over_a_part(self):
        self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/test-selected',
                         json={'channel_ids': [self.chans[0].id], 'wait': True})
        self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/start', json={'wait': True})
        [entry] = self._entries()
        self.assertIsNone(self._request(entry)['channel_ids'])

    def test_test_selected_on_the_check_that_runs_can_wait(self):
        """The check holding the tester may have some of its channels tested again after."""
        resp = self.client.post(f'/api/channel-tests/on-demand/{self.other_id}/test-selected',
                                json={'channel_ids': [self.chans[0].id]})
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(resp.get_json()['can_wait'])

    def test_test_selected_on_a_collections_check_takes_its_channels_and_no_other(self):
        from app import channel_collections as cc
        a, b, c = (ch.id for ch in self.chans)
        coll = cc.make_collection('Films', '', [a, b])['id']
        job_id = cc.check_job(cc.of_collection(coll)).id
        db.session.remove()
        resp = self.client.post(f'/api/channel-tests/on-demand/{job_id}/test-selected',
                                json={'channel_ids': [a, c], 'wait': True})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        [entry] = self._entries()
        self.assertEqual((entry.job_id, self._request(entry)['channel_ids']), (job_id, [a]))

    def test_a_waiting_one_off_keeps_its_schedule_until_it_starts(self):
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.status, job.scheduler_job_id = 'SCHEDULED', f'od_job_{self.job_id}'
        db.session.commit()
        self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/start',
                         json={'wait': True, 'keep_schedule': False})
        db.session.expire_all()
        self.assertEqual(db.session.get(OnDemandTestJob, self.job_id).scheduler_job_id, f'od_job_{self.job_id}')
        self.assertFalse(self._request(self._entries()[0])['keep_schedule'])

    def test_create_and_run_waits_in_line_once_the_group_is_made(self):
        resp = self.client.post('/api/channel-tests/on-demand', json={
            'group_name': 'Made While Busy', 'channel_ids': [c.id for c in self.chans],
            'action': 'start', 'wait': True})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        body = resp.get_json()
        self.assertTrue(body['waiting'])
        self.assertIn('Waiting to run', body['waiting_message'])
        [entry] = self._entries()
        self.assertEqual(entry.job_id, body['job_id'])


class ScheduledFireWaitsTests(_Base):
    """A run with nobody present that finds the tester busy waits in line (the stuck one-off)."""

    def test_a_one_off_scheduled_fire_waits_instead_of_being_skipped(self):
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.status = 'SCHEDULED'
        db.session.commit()
        _make_tester_busy(self.other_id)
        channel_tester.run_on_demand_test_job(self.t.app, self.job_id)
        [entry] = self._entries()
        self.assertEqual(entry.job_id, self.job_id)
        self.assertIsNone(self._request(entry)['channel_ids'])
        self.assertEqual(self._status(self.job_id), 'SCHEDULED')

    def test_a_check_whose_own_trigger_fires_while_it_runs_does_not_wait(self):
        _make_tester_busy(self.job_id)
        channel_tester.run_on_demand_test_job(self.t.app, self.job_id)
        self.assertEqual(self._entries(), [])

    def test_a_run_of_the_whole_list_takes_its_waiting_entry_out(self):
        check_line.add_job(self.job_id)
        with mock.patch.object(channel_tester, '_run_channel_loop', return_value=True), \
                mock.patch.object(channel_tester, '_settle_group_formats'):
            channel_tester.run_on_demand_test_job(self.t.app, self.job_id)
        self.assertEqual(self._entries(), [])


class SkippedManualStartRevertsTests(_Base):
    """A manual start marks the row RUNNING; a run that then steps aside for a recording must not
    leave it there (BUGS.md entry)."""

    def test_a_run_that_steps_aside_for_a_recording_leaves_running(self):
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.status = 'RUNNING'
        db.session.commit()
        with mock.patch.object(channel_tester, 'imminent_recording_conflict',
                               return_value='A recording starts in 2 minutes'):
            channel_tester.run_on_demand_test_job(self.t.app, self.job_id)
        self.assertNotEqual(self._status(self.job_id), 'RUNNING')
        self.assertFalse(channel_tester.is_running())

    def test_a_run_deferred_past_a_recording_reads_scheduled_at_its_retry(self):
        """Not CANCELLED over a run still to come: the row says when the retry runs."""
        from datetime import datetime, timedelta
        retry_at = (datetime.utcnow() + timedelta(hours=2)).replace(microsecond=0)
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.status = 'RUNNING'
        db.session.commit()
        with mock.patch.object(channel_tester, 'imminent_recording_conflict',
                               return_value='A recording starts in 2 minutes'), \
                mock.patch('app.scheduler.defer_health_check_past_recording', return_value=retry_at):
            channel_tester.run_on_demand_test_job(self.t.app, self.job_id)
        db.session.expire_all()
        job = db.session.get(OnDemandTestJob, self.job_id)
        self.assertEqual(job.status, 'SCHEDULED')
        self.assertEqual(job.scheduled_start_time, retry_at)


class AddingKicksTheLineTests(_Base):
    """The run holding the tester can end between a route finding it busy and the entry's commit;
    that run's end found the line empty, so the add itself asks the line to start."""

    def test_add_job_kicks(self):
        with mock.patch('app.scheduler.kick_check_line') as kick:
            check_line.add_job(self.job_id)
        kick.assert_called_once()

    def test_add_game_kicks(self):
        with mock.patch('app.scheduler.kick_check_line') as kick:
            check_line.add_game(424242, {})
        kick.assert_called_once()


class WindowDispatchClaimsTests(_Base):
    """A window check that loses the tester to another run between the window's is_running() read
    and its start does nothing, as before: it never waits in line, where it could start after the
    window closed."""

    def test_a_window_check_that_loses_the_race_does_not_wait(self):
        from datetime import datetime, timedelta
        from app import check_window
        _make_tester_busy(self.other_id)
        now = datetime.utcnow()
        with mock.patch.object(channel_tester, 'is_running', return_value=False), \
                mock.patch.object(check_window, 'occurrence_containing', return_value=(now, now + timedelta(hours=1))), \
                mock.patch.object(check_window, 'due_jobs', return_value=[db.session.get(OnDemandTestJob, self.job_id)]), \
                mock.patch('threading.Thread') as thread:
            check_window.dispatch_tick(self.t.app)
        thread.assert_not_called()
        self.assertEqual(self._entries(), [])

    def test_a_window_check_hands_its_claim_to_the_run(self):
        from datetime import datetime, timedelta
        from app import check_window
        now = datetime.utcnow()
        with mock.patch.object(check_window, 'occurrence_containing', return_value=(now, now + timedelta(hours=1))), \
                mock.patch.object(check_window, 'due_jobs', return_value=[db.session.get(OnDemandTestJob, self.job_id)]), \
                mock.patch('threading.Thread') as thread:
            check_window.dispatch_tick(self.t.app)
        self.assertTrue(thread.call_args.kwargs['kwargs']['claimed'])
        self.assertEqual(channel_tester.get_status()['current_job_id'], self.job_id)


class DispatchTests(_Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch('app.check_line.threading.Thread')
        self.thread = patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_first_entry_starts_when_the_tester_is_free(self):
        second = seed.make_test_job(name='Second', channels=self.chans[:1], status='COMPLETED')
        db.session.commit()
        check_line.add_job(self.job_id, [self.chans[0].id])
        check_line.add_job(second.id)
        self.assertEqual(check_line.dispatch(self.t.app), check_line.STARTED)
        kwargs = self.thread.call_args.kwargs
        self.assertEqual(kwargs['args'][1], self.job_id)
        self.assertEqual(kwargs['kwargs'], {'channel_id_subset': [self.chans[0].id], 'claimed': True,
                                            'asked_for': []})
        self.assertEqual(channel_tester.get_status()['current_job_id'], self.job_id)
        self.assertEqual([e.job_id for e in self._entries()], [second.id])

    def test_nothing_starts_while_the_tester_is_busy(self):
        check_line.add_job(self.job_id)
        _make_tester_busy(self.other_id)
        self.assertIsNone(check_line.dispatch(self.t.app))
        self.assertEqual(len(self._entries()), 1)
        self.thread.assert_not_called()

    def test_an_entry_whose_check_is_gone_leaves_and_the_next_starts(self):
        check_line.add_job(987654)
        check_line.add_job(self.job_id)
        with self.assertLogs('app.check_line', level='WARNING') as said:
            self.assertEqual(check_line.dispatch(self.t.app), check_line.STARTED)
        self.assertEqual(self._entries(), [])
        self.assertEqual(self.thread.call_args.kwargs['args'][1], self.job_id)
        self.assertTrue(any('no longer exists' in m for m in said.output), said.output)

    def test_a_one_off_drops_its_schedule_as_it_starts_unless_kept(self):
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.status, job.scheduler_job_id = 'SCHEDULED', f'od_job_{self.job_id}'
        db.session.commit()
        check_line.add_job(self.job_id, keep_schedule=False)
        check_line.dispatch(self.t.app)
        db.session.expire_all()
        self.assertIsNone(db.session.get(OnDemandTestJob, self.job_id).scheduler_job_id)

    def test_a_run_that_cannot_start_keeps_its_place_and_frees_the_tester(self):
        first = check_line.add_job(self.job_id)
        self.thread.return_value.start.side_effect = RuntimeError("can't start new thread")
        with self.assertLogs('app.check_line', level='ERROR'):
            self.assertEqual(check_line.dispatch(self.t.app), check_line.HELD)
        self.assertFalse(channel_tester.is_running())
        [entry] = self._entries()
        self.assertEqual(entry.job_id, self.job_id)
        self.assertNotEqual(entry.id, first, 'put back as a new row in its old place')

    def test_a_kept_schedule_stays(self):
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.status, job.scheduler_job_id = 'SCHEDULED', f'od_job_{self.job_id}'
        db.session.commit()
        check_line.add_job(self.job_id, keep_schedule=True)
        check_line.dispatch(self.t.app)
        db.session.expire_all()
        self.assertEqual(db.session.get(OnDemandTestJob, self.job_id).scheduler_job_id, f'od_job_{self.job_id}')


class GameEntryTests(_Base):
    def setUp(self):
        super().setUp()
        league = SportsLeague(tsdb_id=99301, name='Line League', sport='Soccer', current_season='2099')
        db.session.add(league)
        db.session.flush()
        from datetime import datetime
        now = datetime.utcnow()
        self.event = SportsEvent(tsdb_id=99302, league_id=league.id, name='Home vs Away',
                                 start_at=now, guide_start=now, local_date=now.date())
        db.session.add(self.event)
        db.session.commit()
        self.event_id = self.event.id

    def _add(self):
        check_line.add_game(self.event_id, {'channel_ids': [self.chans[0].id], 'junk': 1})

    def test_only_the_request_keys_are_kept(self):
        self._add()
        [entry] = self._entries()
        self.assertEqual((entry.kind, entry.event_id), (CHECK_LINE_GAME, self.event_id))
        self.assertEqual(self._request(entry), {'channel_ids': [self.chans[0].id]})

    def test_it_starts_through_the_game_check(self):
        self._add()
        with mock.patch.object(channel_tester, 'start_game_check', return_value=None) as start:
            self.assertEqual(check_line.dispatch(self.t.app), check_line.STARTED)
        self.assertEqual(start.call_args.kwargs['channel_ids'], [self.chans[0].id])
        self.assertTrue(start.call_args.kwargs['manual'])
        self.assertEqual(self._entries(), [])

    def test_wanted_soon_holds_it_in_its_place_and_asks_again_later(self):
        self._add()
        later = check_line.add_job(self.job_id)
        queued_at = self._entries()[0].queued_at
        refusal = channel_tester.GameCheckRefusal('due soon', busy=True)
        with mock.patch.object(channel_tester, 'start_game_check', return_value=refusal), \
                mock.patch('app.scheduler.schedule_check_line_retry') as retry:
            self.assertEqual(check_line.dispatch(self.t.app), check_line.HELD)
        retry.assert_called_once_with(check_line.GAME_RETRY_SECONDS)
        line = check_line.entries()
        self.assertEqual([e.kind for e in line], [CHECK_LINE_GAME, CHECK_LINE_JOB])
        self.assertEqual(line[0].queued_at, queued_at)
        self.assertEqual(line[1].id, later)

    def test_it_is_out_of_the_line_while_its_check_starts(self):
        """A refusal after the check claimed the tester ends that run, which kicks the line; the
        entry must already be gone so a second dispatch cannot start it too."""
        self._add()
        seen = []

        def _start(*a, **k):
            seen.append(len(check_line.entries()))
            return None

        with mock.patch.object(channel_tester, 'start_game_check', side_effect=_start):
            check_line.dispatch(self.t.app)
        self.assertEqual(seen, [0])

    def test_a_refusal_for_good_leaves_the_line_with_its_reason(self):
        self._add()
        refusal = channel_tester.GameCheckRefusal('Nothing carries it any more.')
        with mock.patch.object(channel_tester, 'start_game_check', return_value=refusal):
            self.assertEqual(check_line.dispatch(self.t.app), check_line.DROPPED)
        self.assertEqual(self._entries(), [])
        logs = [e['msg'] for e in channel_tester.get_status()['logs']]
        self.assertTrue(any('Nothing carries it any more.' in m for m in logs), logs)

    def test_the_route_offers_to_wait_and_puts_the_check_in_line(self):
        _make_tester_busy(self.other_id)
        url = f'/api/sports/events/{self.event_id}/check'
        resp = self.client.post(url, json={'channel_ids': [self.chans[0].id]})
        self.assertEqual(resp.status_code, 409, resp.get_json())
        self.assertTrue(resp.get_json()['can_wait'])
        resp = self.client.post(url, json={'channel_ids': [self.chans[0].id], 'wait': True})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()['waiting'])
        self.assertEqual([e.event_id for e in self._entries()], [self.event_id])

    def test_a_pruned_game_takes_its_waiting_check_with_it(self):
        self._add()
        check_line.forget_events([self.event_id])
        db.session.commit()
        self.assertEqual(self._entries(), [])

    def test_the_game_page_shows_it_waiting(self):
        self._add()
        html = self.client.get(f'/sports/events/{self.event_id}/check').get_data(as_text=True)
        self.assertIn('id="check-waiting"', html)
        self.assertIn('a test of 1 channel', html)


class TeardownAndCancelTests(_Base):
    def test_deleting_a_check_takes_its_waiting_run_with_it(self):
        from app.channel_groups import teardown_test_job
        check_line.add_job(self.job_id)
        teardown_test_job(db.session.get(OnDemandTestJob, self.job_id))
        db.session.commit()
        self.assertEqual(self._entries(), [])

    def test_cancel_takes_it_out_and_a_second_cancel_is_404(self):
        entry_id = check_line.add_job(self.job_id)
        resp = self.client.post(f'/api/check-line/{entry_id}/cancel')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._entries(), [])
        self.assertEqual(self.client.post(f'/api/check-line/{entry_id}/cancel').status_code, 404)

    def test_every_run_end_asks_the_line(self):
        with mock.patch('app.scheduler.kick_check_line') as kick:
            channel_tester._end_run()
        kick.assert_called_once()


class PagesShowTheLineTests(_Base):
    def test_the_group_page_shows_the_waiting_run_with_cancel(self):
        _make_tester_busy(self.other_id)
        entry_id = check_line.add_job(self.job_id)
        group_id = db.session.get(OnDemandTestJob, self.job_id).group_id
        html = self.client.get(f'/channel-groups/{group_id}').get_data(as_text=True)
        self.assertIn('id="check-waiting"', html)
        self.assertIn(f'/api/check-line/{entry_id}/cancel', html)
        self.assertIn('when health check &#34;Busy Check&#34; finishes', html)

    def test_the_jobs_list_has_a_row_per_waiting_run_first_in_line_first(self):
        from app.routes.jobs import _build_job_list
        second = seed.make_test_job(name='Second', channels=self.chans[:1], status='COMPLETED')
        db.session.commit()
        check_line.add_job(self.job_id)
        check_line.add_job(second.id, [self.chans[0].id])
        rows = [r for r in _build_job_list() if r['type'] == 'waiting']
        self.assertEqual([r['display_name'] for r in rows], ['Health check: Waiting Check', 'Health check: Second'])
        self.assertTrue(all(r['cancel_url'] and r['cancel_waiting'] for r in rows))
        self.assertIn('A test of 1 channel', rows[1]['what'])
        self.assertEqual(rows[1]['next_run_relative'], '1 ahead of it')

    @unittest.skipIf(not jobs_render.available(), 'node or jsdom not installed')
    def test_the_jobs_page_renders_the_waiting_row(self):
        check_line.add_job(self.job_id)
        card = jobs_render.jobs_card(self.client.get('/jobs').get_data(as_text=True))
        self.assertIn('Cancel waiting run', card)
        self.assertIn('<span class="badge b-warn">Waiting</span>', card)

    def test_the_signature_moves_when_a_run_joins_or_leaves_the_line(self):
        before = channel_tester.health_check_signature()['sig']
        entry_id = check_line.add_job(self.job_id)
        joined = channel_tester.health_check_signature()['sig']
        check_line.cancel(entry_id)
        left = channel_tester.health_check_signature()['sig']
        self.assertNotEqual(before, joined)
        self.assertNotEqual(joined, left)


class WordsTests(unittest.TestCase):
    def test_when_words_name_what_holds_the_tester_and_the_line_ahead(self):
        self.assertEqual(check_line.when_words(0, 'Health check "A"'),
                         'It starts by itself when health check "A" finishes.')
        self.assertEqual(check_line.when_words(2, 'Health check "A"'),
                         'It starts by itself when health check "A" finishes and 2 checks ahead of it '
                         'in line have run.')
        self.assertEqual(check_line.when_words(1, None),
                         'It starts by itself when 1 check ahead of it in line has run.')
        self.assertEqual(check_line.when_words(0, None), 'It starts in a moment.')


if __name__ == '__main__':
    unittest.main()
