"""Tier 2 - work a restart cut off carries on by itself (app/restart_resume.py, dev/changelog/2459).

A health check goes back in line with the channels it had not tested, five minutes on, with a
Cancel; an account sync, an EPG source's refresh and a lineup's refresh are tried again whole
instead of waiting for their next interval; and none of them restarts ChannelBin in a loop.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
    python3 -m unittest tests.test_restart_resume
"""
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

from app import channel_tester, check_line, db, provider_lineups, restart_resume
from app import scheduler as sched
from app.database import (Account, AccountSyncLog, Alert, ChannelTest, EpgSource,
                          OnDemandTestJob, ProviderLineup)
from tests.support import jobs_render, seed
from tests.support.app import make_test_app

CT = {'window': {'start': '02:00', 'end': '06:00'}}


class _Base(unittest.TestCase):
    start_scheduler = False

    def setUp(self):
        self.t = make_test_app(csrf=False, start_scheduler=self.start_scheduler)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(channel_tester._end_run, kick=False)
        self.client = self.t.app.test_client()
        self.acct = seed.make_account(name='Resume Acct')
        self.chans = [seed.make_channel(self.acct, name=f'Resume {n}') for n in range(4)]
        db.session.commit()
        self.ids = [c.id for c in self.chans]
        self.began = datetime.utcnow() - timedelta(minutes=30)

    def _job(self, state=True, **kw):
        kw.setdefault('status', 'RUNNING')
        job = seed.make_test_job(name=kw.pop('name', 'Cut Off'), channels=self.chans, **kw)
        if state:
            job.run_state = json.dumps(self._state(**(state if isinstance(state, dict) else {})))
        db.session.commit()
        return job.id

    def _state(self, **over):
        return {'started': self.began.isoformat(), 'channel_ids': self.ids, 'whole': True,
                'asked_for': [], 'note': None, 'short_runs': 0, 'window_end': None,
                'resumed_at': None, **over}

    def _tested(self, job_id, channel_id, status='COMPLETED', at=None, open_=False):
        at = at or self.began + timedelta(minutes=1)
        db.session.add(ChannelTest(channel_id=channel_id, job_id=job_id, status=status,
                                   test_started_at=at,
                                   test_ended_at=None if open_ else at + timedelta(seconds=30)))
        db.session.commit()

    def _recover(self):
        restart_resume.recover_checks(CT)
        db.session.expire_all()

    def _entry(self, job_id):
        db.session.expire_all()
        return check_line.for_job(job_id)

    def _job_row(self, job_id):
        db.session.expire_all()
        return db.session.get(OnDemandTestJob, job_id)


class CutOffCheckTests(_Base):
    def test_a_one_off_waits_with_the_channels_it_had_left(self):
        job_id = self._job()
        self._tested(job_id, self.ids[0])
        self._tested(job_id, self.ids[1], status='FAILED')
        self._tested(job_id, self.ids[2], status='CANCELLED')
        before = datetime.utcnow()
        self._recover()
        entry = self._entry(job_id)
        self.assertEqual(json.loads(entry.request)['channel_ids'], self.ids[2:])
        self.assertGreaterEqual(entry.not_before, before + restart_resume.RESUME_DELAY)
        job = self._job_row(job_id)
        self.assertEqual((job.status, job.run_state), ('CANCELLED', None))

    def test_a_recurring_check_waits_too_and_keeps_its_schedule(self):
        job_id = self._job(recurring=True, recur_day=0, recur_hour=3, recur_minute=0)
        self._recover()
        self.assertEqual(json.loads(self._entry(job_id).request)['channel_ids'], self.ids)
        self.assertEqual(self._job_row(job_id).status, 'SCHEDULED')

    def test_an_older_runs_results_do_not_count(self):
        job_id = self._job()
        for cid in self.ids:
            self._tested(job_id, cid, at=self.began - timedelta(days=1))
        self._recover()
        self.assertEqual(json.loads(self._entry(job_id).request)['channel_ids'], self.ids)

    def test_a_run_with_nothing_left_is_finished(self):
        job_id = self._job(state={'note': 'Left some out.'})
        for cid in self.ids:
            self._tested(job_id, cid)
        self._recover()
        self.assertIsNone(self._entry(job_id))
        job = self._job_row(job_id)
        self.assertEqual((job.status, job.last_run_note), ('COMPLETED', 'Left some out.'))

    def test_a_run_that_noted_nothing_is_only_put_to_rest(self):
        job_id = self._job(state=False)
        self._recover()
        self.assertIsNone(self._entry(job_id))
        self.assertEqual(self._job_row(job_id).status, 'CANCELLED')

    def test_a_run_a_person_stopped_does_not_carry_on(self):
        job_id = self._job()
        with channel_tester._lock:
            channel_tester._state.is_running = True
            channel_tester._state.run_kind = 'job'
            channel_tester._state.current_job_id = job_id
        self.assertEqual(self.client.post(f'/api/channel-tests/on-demand/{job_id}/stop').status_code, 200)
        self._recover()
        self.assertIsNone(self._entry(job_id))

    def test_a_check_this_process_already_started_is_left_alone(self):
        job_id = self._job()
        with channel_tester._lock:
            channel_tester._state.is_running = True
            channel_tester._state.current_job_id = job_id
        self._recover()
        self.assertEqual(self._job_row(job_id).status, 'RUNNING')
        self.assertIsNone(self._entry(job_id))

    def test_a_part_cut_off_while_the_run_waits_joins_it(self):
        job_id = self._job(state={'window_end': (datetime.utcnow() + timedelta(hours=3)).isoformat()})
        self._tested(job_id, self.ids[0])
        self._recover()
        self._tested(job_id, self.ids[1], at=datetime.utcnow())
        job = self._job_row(job_id)
        job.status = 'RUNNING'
        job.run_state = json.dumps(self._state(
            started=datetime.utcnow().isoformat(), whole=False, channel_ids=[self.ids[2]],
            asked_for=[self.ids[2]]))
        db.session.commit()
        self._recover()
        request = json.loads(self._entry(job_id).request)
        self.assertEqual(request['channel_ids'], self.ids[2:])
        self.assertEqual(request['asked_for'], [self.ids[2]])
        self.assertIsNotNone(request['resume']['window_end'])
        self.assertTrue(request['resume']['whole'])

    def test_a_channel_picked_again_is_not_taken_for_tested(self):
        job_id = self._job()
        self._tested(job_id, self.ids[0])
        self._recover()
        job = self._job_row(job_id)
        job.status = 'RUNNING'
        job.run_state = json.dumps(self._state(
            started=datetime.utcnow().isoformat(), whole=False, channel_ids=[self.ids[0]],
            asked_for=[self.ids[0]]))
        db.session.commit()
        self._recover()
        self.assertEqual(json.loads(self._entry(job_id).request)['channel_ids'], self.ids)

    def test_a_second_restart_during_the_wait_gives_the_whole_delay_again(self):
        job_id = self._job()
        self._recover()
        entry = self._entry(job_id)
        entry.not_before = datetime.utcnow() - timedelta(minutes=1)
        db.session.commit()
        self._recover()
        self.assertGreater(self._entry(job_id).not_before, datetime.utcnow() + timedelta(minutes=4))

    def test_a_waiting_run_of_the_same_check_takes_the_channels_in(self):
        job_id = self._job()
        self._tested(job_id, self.ids[0])
        check_line.add_job(job_id, [self.ids[0]])
        self._recover()
        entry = self._entry(job_id)
        self.assertEqual(json.loads(entry.request)['channel_ids'], self.ids)
        self.assertIsNotNone(entry.not_before)


class WindowTests(_Base):
    def _window(self, ends_in):
        return self._job(state={'window_end': (datetime.utcnow() + ends_in).isoformat()},
                         recurring=True, recur_use_window=True, recur_day=0)

    def test_it_carries_on_while_the_window_is_open(self):
        job_id = self._window(timedelta(hours=1))
        self._recover()
        self.assertIsNotNone(self._entry(job_id))

    def test_it_does_not_when_the_window_closes_first(self):
        job_id = self._window(timedelta(minutes=3))
        self._recover()
        self.assertIsNone(self._entry(job_id))
        self.assertEqual(self._job_row(job_id).status, 'SCHEDULED')

    def test_one_still_waiting_when_the_window_closes_leaves_the_line(self):
        job_id = self._window(timedelta(hours=1))
        self._recover()
        entry = self._entry(job_id)
        request = json.loads(entry.request)
        request['resume']['window_end'] = (datetime.utcnow() - timedelta(minutes=1)).isoformat()
        entry.request, entry.not_before = json.dumps(request), datetime.utcnow()
        db.session.commit()
        self.assertEqual(check_line.dispatch(self.t.app), check_line.DROPPED)
        self.assertIsNone(self._entry(job_id))


class LoopTests(_Base):
    def _cut_again(self, short_runs, ran_for):
        resumed = self.began + timedelta(minutes=5)
        job_id = self._job(state={'short_runs': short_runs, 'resumed_at': resumed.isoformat()})
        self._tested(job_id, self.ids[0], at=resumed + ran_for)
        self._recover()
        return job_id

    def _alerts(self):
        return Alert.query.filter_by(alert_type='HEALTH_CHECK_NOT_RESUMED').count()

    def test_the_third_short_resume_in_a_row_stops_with_an_alert(self):
        job_id = self._cut_again(2, timedelta(minutes=2))
        self.assertIsNone(self._entry(job_id))
        self.assertEqual(self._alerts(), 1)

    def test_the_second_is_tried_again_and_counted(self):
        job_id = self._cut_again(1, timedelta(minutes=2))
        self.assertEqual(json.loads(self._entry(job_id).request)['resume']['short_runs'], 2)
        self.assertEqual(self._alerts(), 0)

    def test_a_resume_that_ran_a_while_starts_the_count_over(self):
        job_id = self._cut_again(2, timedelta(minutes=15))
        self.assertEqual(json.loads(self._entry(job_id).request)['resume']['short_runs'], 0)


class LineTests(_Base):
    def setUp(self):
        super().setUp()
        self.job_id = self._job()
        self._tested(self.job_id, self.ids[0])
        self._recover()
        thread = mock.patch('app.check_line.threading.Thread')
        self.thread = thread.start()
        self.addCleanup(thread.stop)

    def _due(self):
        self._entry(self.job_id).not_before = datetime.utcnow()
        db.session.commit()

    def test_it_does_not_start_before_its_time_and_the_line_is_asked_again_then(self):
        with mock.patch.object(sched, 'schedule_check_line_resume') as again:
            self.assertIsNone(check_line.dispatch(self.t.app))
        self.thread.assert_not_called()
        again.assert_called_once_with(self._entry(self.job_id).not_before)

    def test_a_check_put_in_line_later_goes_past_it(self):
        other = seed.make_test_job(name='Other', channels=self.chans[:1], status='COMPLETED')
        db.session.commit()
        check_line.add_job(other.id)
        self.assertEqual(check_line.dispatch(self.t.app), check_line.STARTED)
        self.assertEqual(self.thread.call_args.kwargs['args'][1], other.id)
        self.assertIsNotNone(self._entry(self.job_id))

    def test_a_time_set_before_this_process_began_does_not_start_it(self):
        self._entry(self.job_id).not_before = check_line._PROCESS_BEGAN - timedelta(minutes=1)
        db.session.commit()
        self.assertIsNone(check_line.dispatch(self.t.app))
        self.thread.assert_not_called()

    def test_it_starts_at_its_time_with_what_is_left_then(self):
        self._tested(self.job_id, self.ids[1], at=datetime.utcnow())
        self._due()
        self.assertEqual(check_line.dispatch(self.t.app), check_line.STARTED)
        kwargs = self.thread.call_args.kwargs['kwargs']
        self.assertEqual(kwargs['channel_id_subset'], self.ids[2:])
        self.assertEqual(kwargs['resumed']['channel_ids'], self.ids)

    def test_it_leaves_the_line_when_everything_was_tested_meanwhile(self):
        for cid in self.ids[1:]:
            self._tested(self.job_id, cid, at=datetime.utcnow())
        self._due()
        self.assertEqual(check_line.dispatch(self.t.app), check_line.DROPPED)
        self.thread.assert_not_called()

    def test_a_failed_start_keeps_its_time(self):
        self._due()
        at = self._entry(self.job_id).not_before
        self.thread.return_value.start.side_effect = RuntimeError('no thread')
        with self.assertLogs('app.check_line', level='ERROR'):
            self.assertEqual(check_line.dispatch(self.t.app), check_line.HELD)
        self.assertEqual(self._entry(self.job_id).not_before, at)

    def test_asking_for_the_whole_check_takes_its_place_and_picks_nothing(self):
        self.assertEqual(check_line.covered_by_run(self.job_id), [])
        self.assertIsNone(self._entry(self.job_id))

    def test_a_person_asking_for_channels_ends_the_wait(self):
        check_line.add_job(self.job_id, [self.ids[0]])
        entry = self._entry(self.job_id)
        self.assertIsNone(entry.not_before)
        self.assertEqual(json.loads(entry.request)['channel_ids'], self.ids)

    def test_a_games_automatic_check_is_not_held_back_by_the_wait(self):
        self.assertFalse(check_line.anything_ready())
        self._due()
        self.assertTrue(check_line.anything_ready())

    def test_cancel_takes_it_out(self):
        entry_id = self._entry(self.job_id).id
        self.assertEqual(self.client.post(f'/api/check-line/{entry_id}/cancel').status_code, 200)
        self.assertIsNone(self._entry(self.job_id))

    def test_every_page_says_what_waits_and_when(self):
        from app.routes.jobs import _waiting_rows
        from app.tz_utils import format_local
        entry = self._entry(self.job_id)
        at = format_local(entry.not_before, 'clock')
        view = check_line.page_view(entry)
        self.assertEqual(view['what'], 'the 3 channels it had left when ChannelBin stopped')
        self.assertEqual(view['when'], f'It starts by itself at {at}.')
        group_id = self._job_row(self.job_id).group_id
        html = self.client.get(f'/channel-groups/{group_id}').get_data(as_text=True)
        self.assertIn(f'It starts by itself at {at}.', html)
        [row] = _waiting_rows()
        self.assertIn('The 3 channels it had left', row['what'])
        self.assertIn(at, row['next_run_et'])
        self.assertIn(f'Carries on at {at}', self.client.get('/channels/health-checks').get_data(as_text=True))


class RunTests(_Base):
    """The run itself: what it writes down, and a resumed run as the rest of one run."""

    def _run(self, job_id, done=True, **kw):
        seen = {}

        def loop(app, streams, wait, job_id=None, **_kw):
            seen['streams'] = [s[0].id for s in streams]
            with app.app_context():
                seen['state'] = json.loads(db.session.get(OnDemandTestJob, job_id).run_state)
            return done
        with mock.patch.object(channel_tester, '_run_channel_loop', side_effect=loop), \
                mock.patch.object(channel_tester, '_settle_group_formats') as settle:
            channel_tester.run_on_demand_test_job(self.t.app, job_id, **kw)
        seen['settled'] = settle.call_args.args[1]
        return seen

    def test_a_run_notes_its_channels_while_it_runs_and_not_after(self):
        job_id = self._job(state=False, status='COMPLETED')
        seen = self._run(job_id)
        self.assertEqual(seen['state']['channel_ids'], self.ids)
        self.assertTrue(seen['state']['whole'])
        self.assertIsNone(self._job_row(job_id).run_state)

    def test_a_part_is_noted_as_a_part(self):
        job_id = self._job(state=False, status='COMPLETED')
        seen = self._run(job_id, channel_id_subset=self.ids[:2])
        self.assertEqual((seen['state']['channel_ids'], seen['state']['whole']), (self.ids[:2], False))

    def test_a_window_check_notes_when_its_window_ends(self):
        job_id = self._job(state=False, status='SCHEDULED', recurring=True, recur_use_window=True,
                           recur_day=0)
        end = datetime.utcnow() + timedelta(hours=1)
        with mock.patch('app.check_window.occurrence_containing', return_value=(self.began, end)):
            self.assertEqual(self._run(job_id)['state']['window_end'], end.isoformat())

    def test_a_resumed_run_keeps_the_first_ones_start_list_and_note(self):
        job_id = self._job(state=False, status='CANCELLED')
        seen = self._run(job_id, channel_id_subset=self.ids[2:],
                         resumed=self._state(note='Left some out.', short_runs=1))
        self.assertEqual(seen['streams'], self.ids[2:])
        self.assertEqual(seen['state']['started'], self.began.isoformat())
        self.assertEqual(seen['state']['channel_ids'], self.ids)
        self.assertEqual(seen['state']['short_runs'], 1)
        self.assertIsNotNone(seen['state']['resumed_at'])
        self.assertEqual(seen['settled'], self.ids, 'the formats of the whole run are settled')
        job = self._job_row(job_id)
        self.assertEqual((job.status, job.last_run_note), ('COMPLETED', 'Left some out.'))


    def test_a_recording_holding_it_back_puts_it_in_line_for_the_gap(self):
        job_id = self._job(state=False, status='CANCELLED')
        now = datetime.utcnow()
        seed.make_recording(status='SCHEDULED', channel_id=self.ids[0], name='Soon',
                            start_time=now + timedelta(minutes=5), stop_time=now + timedelta(minutes=65))
        db.session.commit()
        with mock.patch.object(channel_tester, '_run_channel_loop') as loop:
            channel_tester.run_on_demand_test_job(self.t.app, job_id, channel_id_subset=self.ids[2:],
                                                  resumed=self._state())
        loop.assert_not_called()
        entry = self._entry(job_id)
        self.assertGreaterEqual(entry.not_before, now + timedelta(minutes=65))
        self.assertEqual(json.loads(entry.request)['resume']['channel_ids'], self.ids)
        self.assertEqual(self._job_row(job_id).status, 'CANCELLED')

    def test_a_gap_past_its_window_is_no_promise(self):
        job_id = self._job(state=False, status='SCHEDULED')
        with mock.patch('app.scheduler.health_check_slot',
                        return_value=datetime.utcnow() + timedelta(hours=2)):
            when = restart_resume.wait_again(job_id, self._state(
                window_end=(datetime.utcnow() + timedelta(hours=1)).isoformat()), self.ids, CT)
        self.assertIsNone(when)
        self.assertIsNone(self._entry(job_id))

    def test_it_never_waits_for_no_time_at_all(self):
        job_id = self._job(state=False, status='SCHEDULED')
        now = datetime.utcnow()
        with mock.patch('app.scheduler.health_check_slot', return_value=now):
            when = restart_resume.wait_again(job_id, self._state(), self.ids, CT)
        self.assertGreaterEqual(when, now + restart_resume.RESUME_DELAY)

    def test_a_time_on_another_day_has_its_date(self):
        now = datetime.utcnow()
        self.assertIn('/', check_line.at_words(now + timedelta(days=1)))
        self.assertNotIn('/', check_line.at_words(now))


class StartupTests(_Base):
    """The startup sweep and the retries it arms, on a real scheduler."""
    start_scheduler = True

    def _restart(self):
        cut_off = sched.resume_in_progress_recordings(self.t.app)
        sched.retry_cut_off_refreshes(cut_off)
        db.session.expire_all()

    def _retry(self, job_id):
        return sched.get_scheduler().get_job(job_id)

    def _syncing(self, history=0):
        now = datetime.utcnow()
        acct = db.session.get(Account, self.acct.id)
        acct.status, acct.sync_enabled, acct.last_sync_at = 'SYNCING', True, now - timedelta(days=1)
        for n in range(history):
            db.session.add(AccountSyncLog(account_id=acct.id, status='CANCELLED',
                                          started_at=now - timedelta(hours=2 + n),
                                          error_message='Interrupted by service restart'))
        db.session.add(AccountSyncLog(account_id=acct.id, status='IN_PROGRESS', started_at=now))
        db.session.commit()

    def test_a_check_is_put_in_line_and_its_time_is_armed(self):
        job_id = self._job()
        self._restart()
        entry = self._entry(job_id)
        self.assertIsNotNone(entry)
        check_line.dispatch(self.t.app)
        armed = self._retry(sched.CHECK_LINE_RESUME_JOB_ID)
        self.assertGreaterEqual(armed.next_run_time.replace(tzinfo=None), entry.not_before)

    def test_a_cut_off_sync_runs_again_in_five_minutes(self):
        self._syncing()
        self._restart()
        job = self._retry(sched.sync_retry_job_id(self.acct.id))
        self.assertIsNotNone(job)
        wait = job.next_run_time.replace(tzinfo=None) - datetime.utcnow()
        self.assertTrue(timedelta(minutes=4) < wait <= restart_resume.RESUME_DELAY, wait)

    def test_the_third_in_a_row_waits_for_its_regular_time(self):
        self._syncing(history=2)
        self._restart()
        self.assertIsNone(self._retry(sched.sync_retry_job_id(self.acct.id)))

    def test_a_sync_put_off_in_between_does_not_start_the_count_over(self):
        self._syncing(history=2)
        now = datetime.utcnow()
        for minutes in (30, 150):
            db.session.add(AccountSyncLog(account_id=self.acct.id, status='SKIPPED',
                                          started_at=now - timedelta(minutes=minutes)))
        db.session.commit()
        self._restart()
        self.assertIsNone(self._retry(sched.sync_retry_job_id(self.acct.id)))

    def test_a_sync_or_refresh_this_process_runs_is_left_alone(self):
        from app import accounts
        source_id = self._source()
        self._syncing()
        with accounts._get_sync_lock(self.acct.id), accounts._get_source_lock(source_id):
            self._restart()
        self.assertEqual(db.session.get(Account, self.acct.id).status, 'SYNCING')
        self.assertIsNotNone(db.session.get(EpgSource, source_id).refresh_started_at)
        self.assertIsNone(self._retry(sched.sync_retry_job_id(self.acct.id)))

    def test_a_guides_retry_outlives_a_second_restart(self):
        source_id = self._source()      # no interval of its own
        self._restart()
        sched.schedule_all_epg_source_refreshes(self.t.app)
        self.assertIsNotNone(self._retry(sched.epg_source_retry_job_id(source_id)))

    def test_one_whose_regular_run_comes_sooner_is_left_to_it(self):
        self._syncing()
        sched._add_job(func=sched._account_sync_job, trigger='interval', hours=12,
                       id=f'account_sync_{self.acct.id}', replace_existing=True,
                       next_run_time=datetime.utcnow() + timedelta(minutes=2),
                       kwargs={'account_id': self.acct.id})
        self._restart()
        self.assertIsNone(self._retry(sched.sync_retry_job_id(self.acct.id)))

    def test_a_retry_does_nothing_once_the_account_has_synced(self):
        acct = db.session.get(Account, self.acct.id)
        acct.sync_enabled, acct.last_sync_at = True, datetime.utcnow()
        db.session.commit()
        with mock.patch('app.accounts.sync_account') as sync:
            sched._account_sync_job(self.acct.id, retry=True,
                                    owed_since=datetime.utcnow() - timedelta(minutes=5))
        sync.assert_not_called()

    def _source(self, **kw):
        src = seed.make_epg_source(self.acct, kind='url', name='Guide', url='http://example.test/g.xml')
        src.refresh_started_at = datetime.utcnow()
        for key, value in kw.items():
            setattr(src, key, value)
        db.session.commit()
        return src.id

    def test_a_cut_off_guide_refresh_runs_again(self):
        source_id = self._source(refresh_interval_hours=12)
        self._restart()
        self.assertIsNotNone(self._retry(sched.epg_source_retry_job_id(source_id)))
        self.assertEqual(db.session.get(EpgSource, source_id).cut_off_in_row, 1)

    def test_a_guide_cut_off_again_and_again_waits(self):
        source_id = self._source(refresh_interval_hours=12, cut_off_in_row=2)
        self._restart()
        self.assertIsNone(self._retry(sched.epg_source_retry_job_id(source_id)))

    def test_a_refresh_that_ends_starts_the_count_over(self):
        from app.accounts import _set_refreshing
        source_id = self._source(cut_off_in_row=2)
        _set_refreshing(source_id, False)
        db.session.expire_all()
        self.assertEqual(db.session.get(EpgSource, source_id).cut_off_in_row, 0)

    def test_a_guide_inside_a_cut_off_sync_comes_back_with_the_sync(self):
        source_id = self._source()
        self._syncing()
        self._restart()
        self.assertIsNone(self._retry(sched.epg_source_retry_job_id(source_id)))
        self.assertIsNotNone(self._retry(sched.sync_retry_job_id(self.acct.id)))

    def _lineup(self):
        lineup = ProviderLineup(name='List', owner_account_id=self.acct.id, url='http://example.test/l.m3u')
        db.session.add(lineup)
        db.session.commit()
        return lineup.id

    def test_a_lineup_is_stamped_while_it_refreshes_and_retried_when_cut_off(self):
        lineup_id = self._lineup()
        seen = []

        def refresh(i, force=False):
            db.session.expire_all()
            seen.append(db.session.get(ProviderLineup, i).refresh_started_at)
        with mock.patch.object(provider_lineups, 'refresh', side_effect=refresh):
            provider_lineups.refresh_standalone(self.t.app, lineup_id)
        self.assertIsNotNone(seen[0])
        db.session.expire_all()
        lineup = db.session.get(ProviderLineup, lineup_id)
        self.assertIsNone(lineup.refresh_started_at)
        lineup.refresh_started_at = datetime.utcnow()
        db.session.commit()
        self._restart()
        self.assertIsNotNone(self._retry(sched.provider_lineup_retry_job_id(lineup_id)))
        self.assertIsNone(db.session.get(ProviderLineup, lineup_id).refresh_started_at)

    def test_the_jobs_page_names_the_restart_and_can_cancel_the_retry(self):
        from app.routes.jobs import _build_job_list
        self._syncing()
        self._restart()
        retry_id = sched.sync_retry_job_id(self.acct.id)
        with self.t.app.test_request_context():
            [row] = [r for r in _build_job_list() if r['id'] == retry_id]
        self.assertIn('ChannelBin stopped while it was running', row['schedule_description'])
        self.assertEqual(self.client.post(row['cancel_url']).status_code, 200)
        self.assertIsNone(self._retry(retry_id))
        self.assertEqual(self.client.post(row['cancel_url']).status_code, 404)
        self.assertEqual(self.client.post('/api/jobs/db_maintenance_daily/cancel-retry').status_code, 400)

    @unittest.skipIf(not jobs_render.available(), 'node or jsdom not installed')
    def test_the_jobs_page_draws_the_cancel(self):
        self._syncing()
        self._restart()
        card = jobs_render.jobs_card(self.client.get('/jobs').get_data(as_text=True))
        self.assertIn('Cancel this retry', card)


if __name__ == '__main__':
    unittest.main()
