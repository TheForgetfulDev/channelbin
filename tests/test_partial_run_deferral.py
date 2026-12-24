"""A partial health check run that steps aside for a recording stays partial.

dev/docs/BUGS.md 2026-12-07 (dev/changelog/1934). A "Test selected" run that waited in the
check line starts without `force`, so a recording inside channel_testing.
skip_if_recording_within_minutes defers it. The deferral's retry carried only the job id, so
it came back as a run of the check's whole list; and when no gap could be found the run log
said "it will run at its next scheduled time", which is false for a check with no recurrence.

Also covers the one retry slot a check has: a new deferral never narrows what a pending one
already owes.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
    python3 -m unittest tests.test_partial_run_deferral
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from app import channel_tester, db
from app import scheduler as sched
from app.database import OnDemandTestJob
from tests.support import seed
from tests.support.app import make_test_app

CT_CFG = {'skip_if_recording_active': True, 'skip_if_recording_within_minutes': 10}


class _Base(unittest.TestCase):
    start_scheduler = False

    def setUp(self):
        self.t = make_test_app(start_scheduler=self.start_scheduler)
        acct = seed.make_account(name='Deferral Account')
        self.chans = [seed.make_channel(acct, name=f'Deferral {n}') for n in range(3)]
        self.job = seed.make_test_job(name='Selected', channels=self.chans, status='SCHEDULED')
        db.session.commit()
        self.job_id = self.job.id
        self.ids = [c.id for c in self.chans]

    def tearDown(self):
        self.t.cleanup()


class RetryCarriesTheSubsetTests(_Base):
    start_scheduler = True

    def setUp(self):
        super().setUp()
        now = datetime.utcnow()
        self.rec = seed.make_recording(status='IN_PROGRESS', channel_id=self.ids[0], name='Live',
                                       start_time=now - timedelta(minutes=5),
                                       stop_time=now + timedelta(minutes=45))
        db.session.commit()

    def _restart(self):
        """Startup's pass over the check rows, with no recording for it to resume."""
        self.rec.status = 'COMPLETED'
        db.session.commit()
        with mock.patch('app.channel_tester.run_on_demand_test_job') as run:
            sched.resume_in_progress_recordings(self.t.app)
        return run

    def _defer(self, subset):
        self.assertIsNotNone(sched.defer_health_check_past_recording(
            self.job_id, CT_CFG, 'a recording', channel_id_subset=subset))
        return sched.get_scheduler().get_job(sched.health_check_retry_job_id(self.job_id))

    def test_a_partial_runs_retry_names_its_channels(self):
        retry = self._defer(self.ids[:2])
        self.assertEqual(list(retry.args), [self.job_id, self.ids[:2]])

    def test_a_whole_runs_retry_names_none(self):
        self.assertEqual(list(self._defer(None).args), [self.job_id])

    def test_a_partial_deferral_never_narrows_a_pending_whole_run(self):
        self._defer(None)
        self.assertEqual(list(self._defer(self.ids[:1]).args), [self.job_id, None, self.ids[:1]])

    def test_a_whole_deferral_replaces_a_pending_partial_one(self):
        self._defer(self.ids[:1])
        self.assertEqual(list(self._defer(None).args), [self.job_id, None, self.ids[:1]])

    def test_two_partial_deferrals_are_both_owed(self):
        self._defer(self.ids[:2])
        retry = self._defer([self.ids[2], self.ids[0]])
        self.assertEqual(list(retry.args), [self.job_id, [self.ids[0], self.ids[1], self.ids[2]]])

    def test_a_restart_leaves_a_deferred_run_to_its_retry(self):
        """A run that stepped aside leaves its row SCHEDULED at the retry's time. Startup
        registered a trigger of the row's own for that time, which ran the whole check beside
        the retry carrying the run's channels."""
        retry = self._defer(self.ids[:2])
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.scheduled_start_time = retry.next_run_time.replace(tzinfo=None)
        db.session.commit()
        self._restart().assert_not_called()
        self.assertIsNone(sched.get_scheduler().get_job(f'od_job_{self.job_id}'))
        kept = sched.get_scheduler().get_job(sched.health_check_retry_job_id(self.job_id))
        self.assertEqual(list(kept.args), [self.job_id, self.ids[:2]])

    def test_a_restart_still_registers_a_one_time_schedule_with_no_retry(self):
        job = db.session.get(OnDemandTestJob, self.job_id)
        job.scheduled_start_time = datetime.utcnow() + timedelta(hours=3)
        db.session.commit()
        self._restart()
        self.assertIsNotNone(sched.get_scheduler().get_job(f'od_job_{self.job_id}'))

    def test_the_retry_runs_the_channels_it_carries(self):
        with mock.patch.object(sched, '_app', self.t.app), \
                mock.patch.object(channel_tester, 'run_on_demand_test_job') as run:
            sched._on_demand_job_trigger(self.job_id, self.ids[:2])
            sched._on_demand_job_trigger(self.job_id)
            sched._on_demand_job_trigger(self.job_id, None, self.ids[:1])
        self.assertEqual([(c.kwargs['channel_id_subset'], c.kwargs['asked_for']) for c in run.call_args_list],
                         [(self.ids[:2], None), (None, None), (None, self.ids[:1])])


class RunHandsItsSubsetToTheDeferralTests(_Base):

    def _run(self, subset, retry_at):
        with mock.patch.object(channel_tester, 'imminent_recording_conflict',
                               return_value='A recording starts in 2 minutes'), \
                mock.patch('app.scheduler.defer_health_check_past_recording',
                           return_value=retry_at) as defer:
            channel_tester.run_on_demand_test_job(self.t.app, self.job_id,
                                                  channel_id_subset=subset)
        return defer, [e['msg'] for e in channel_tester._state.log_entries][-1]

    def _recur(self):
        self._set(recurring=True, recur_hour=3, recur_minute=0)

    def _set(self, **fields):
        job = db.session.get(OnDemandTestJob, self.job_id)
        for k, v in fields.items():
            setattr(job, k, v)
        db.session.commit()

    def test_a_partial_run_defers_as_a_partial_run(self):
        retry_at = (datetime.utcnow() + timedelta(hours=2)).replace(microsecond=0)
        defer, said = self._run(self.ids[:2], retry_at)
        self.assertEqual(defer.call_args.kwargs['channel_id_subset'], self.ids[:2])
        self.assertIn('this run of 2 channels was deferred: they will be tested at', said)

    def test_a_whole_run_defers_as_a_whole_run(self):
        retry_at = (datetime.utcnow() + timedelta(hours=2)).replace(microsecond=0)
        defer, said = self._run(None, retry_at)
        self.assertIsNone(defer.call_args.kwargs['channel_id_subset'])
        self.assertIn('this run was deferred and will retry at', said)

    def test_a_check_with_no_schedule_is_not_promised_a_later_run(self):
        """Test selected on a check that is not scheduled: its row was never SCHEDULED."""
        self._set(status='COMPLETED')
        for subset in (self.ids[:1], None):
            _defer, said = self._run(subset, None)
            self.assertIn('Nothing will run it later', said)
            self.assertNotIn('next scheduled', said)

    def test_a_one_time_checks_own_fire_is_told_what_a_restart_does(self):
        """Its row stays SCHEDULED at a time now past, which startup starts as missed."""
        self._set(status='SCHEDULED', scheduled_start_time=datetime.utcnow() - timedelta(minutes=1))
        _defer, said = self._run(None, None)
        self.assertIn('it starts when ChannelBin next restarts', said)
        self.assertNotIn('next scheduled time', said)

    def test_a_kept_one_time_schedule_still_ahead_is_the_next_scheduled_time(self):
        self._set(status='SCHEDULED', scheduled_start_time=datetime.utcnow() + timedelta(days=1))
        _defer, said = self._run(self.ids[:1], None)
        self.assertIn("The check's next scheduled run tests them with the rest", said)

    def test_a_recurring_check_that_cannot_be_placed_runs_at_its_next_time(self):
        self._recur()
        _defer, said = self._run(None, None)
        self.assertIn('it will run at its next scheduled time', said)

    def test_a_partial_run_of_a_recurring_check_is_covered_by_its_next_run(self):
        self._recur()
        _defer, said = self._run(self.ids[:1], None)
        self.assertIn("The check's next scheduled run tests them with the rest", said)

    def test_a_paused_recurrence_promises_nothing(self):
        self._recur()
        self._set(recur_paused=True)
        _defer, said = self._run(None, None)
        self.assertIn('Nothing will run it later', said)


del _Base

if __name__ == '__main__':
    unittest.main()
