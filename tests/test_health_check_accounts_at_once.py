"""Tier 2 - a health check tests on every account at once (dev/changelog/2419).

An IPTV provider allows one connection per account, not one in total, so a run gives each
account that lists a channel a worker of its own (app/test_workers.py): it tests one channel,
rests the wait its health check profile sets, and takes the next, while the other accounts do
the same. A stream several accounts list is tested once.

Nothing here sleeps to line threads up. A test that must overlap another waits on a barrier
both have to reach; a rest runs on a clock the test moves; a stop and a recording are driven
from inside a patched call.
"""
import contextlib
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.fakes import FakeTestFfmpeg, FakeTime, own_app_context  # noqa: E402
from app import db  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ChannelTest, HealthCheckProfile, TEST_STATUS_CANCELLED, TEST_STATUS_COMPLETED,
    TEST_STATUS_FAILED)
from app import channel_collections as cc  # noqa: E402
from app import channel_tester, connection_limits as connlim, recorder, stream_tests  # noqa: E402
from app import test_workers  # noqa: E402

WAIT = 10   # seconds a test here will wait on another thread before it calls the run stuck


class _Row:
    """A target row as the loop holds it after its own context closed: an id and a name."""

    def __init__(self, channel_id, name):
        self.id, self.name = channel_id, name


class _Case(unittest.TestCase):
    """Accounts A and B with one connection each. `a1..a3` are A's own channels, `b1..b3`
    B's, and `shared_a`/`shared_b` are one stream listed on both."""

    def setUp(self):
        self.t = make_test_app()
        self.ctx = self.t.app.app_context()
        self.ctx.push()
        self.t.sandbox_config({'channel_testing': {'wait_between_channels_seconds': 0,
                                                   'connect_retries': 0}})
        self.acct_a = seed.make_account(name='Account A', max_connections=1)
        self.acct_b = seed.make_account(name='Account B', max_connections=1)
        self.a = [seed.make_channel(self.acct_a, name=f'A{i}') for i in (1, 2, 3)]
        self.b = [seed.make_channel(self.acct_b, name=f'B{i}') for i in (1, 2, 3)]
        self.shared_a = seed.make_channel(self.acct_a, name='Shared on A')
        self.shared_b = seed.make_channel(self.acct_b, name='Shared on B')
        self.recording_id = seed.make_recording(status='SCHEDULED').id
        db.session.commit()
        self.A, self.B = self.acct_a.id, self.acct_b.id
        self.a_ids, self.b_ids = [ch.id for ch in self.a], [ch.id for ch in self.b]
        self.account_of = {ch.id: ch.account_id for ch in
                           (*self.a, *self.b, self.shared_a, self.shared_b)}
        connlim._holders.clear()
        connlim._seat_of.clear()
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)
        self.tested = []            # (channel id, thread name), in the order tests began
        self._tested_lock = threading.Lock()

    def tearDown(self):
        with channel_tester._lock:
            channel_tester._state.tests.clear()
        channel_tester._end_run()
        self.ctx.pop()
        self.t.cleanup()

    def note(self, channel_id):
        with self._tested_lock:
            self.tested.append((channel_id, threading.current_thread().name))

    def ids_tested(self):
        return [cid for cid, _ in self.tested]

    def run_loop(self, streams, wait=0, fake=None, **patches):
        """_run_channel_loop() over `streams` as a run of the tester, the single test
        replaced by `fake` when one is given. Returns what the loop returned."""
        with channel_tester._lock:
            channel_tester._reset_run_state(label='test')
        with contextlib.ExitStack() as stack:
            if fake is not None:
                stack.enter_context(mock.patch.object(channel_tester, 'run_channel_test',
                                                      side_effect=fake))
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(channel_tester, name, value))
            return channel_tester._run_channel_loop(self.t.app, streams, wait)

    def log(self):
        return [e['msg'] for e in channel_tester._state.log_entries]

    def start_loop(self, streams, **kw):
        """run_loop() on a thread of its own, for a test that acts while the run goes.
        Returns (thread, [result]). A run a failed assertion leaves going is stopped at
        cleanup, and the thread is a daemon, so a red test cannot hang the suite."""
        result = []
        run = threading.Thread(target=lambda: result.append(self.run_loop(streams, **kw)),
                               daemon=True)
        self.addCleanup(run.join, WAIT)
        self.addCleanup(channel_tester.request_stop)
        run.start()
        return run, result

    def own(self):
        """Three streams only A lists and three only B lists, A's and B's in turn."""
        return [[ch] for pair in zip(self.a, self.b) for ch in pair]


class AccountsTestAtOnceTests(_Case):

    def test_two_accounts_tests_overlap_in_time(self):
        """Each account's first test waits until the other account's has begun too. One
        channel at a time, as a run was before, never gets both through the barrier."""
        both = threading.Barrier(2, timeout=WAIT)
        firsts = set()

        def fake(app, channel_id, **_):
            self.note(channel_id)
            account = self.account_of[channel_id]
            with self._tested_lock:
                first = account not in firsts
                firsts.add(account)
            if first:
                both.wait()
            return None

        self.assertTrue(self.run_loop(self.own(), fake=fake))
        self.assertFalse(both.broken)
        self.assertCountEqual(self.ids_tested(), [ch.id for ch in (*self.a, *self.b)])
        self.assertEqual(channel_tester.get_status()['completed_channels'], 6)

    def test_a_stream_two_accounts_list_is_tested_once(self):
        shared = [[seed.make_channel(self.acct_a, name=f'SA{i}'),
                   seed.make_channel(self.acct_b, name=f'SB{i}')] for i in range(8)]
        db.session.commit()
        stream_of = {ch.id: i for i, pair in enumerate(shared) for ch in pair}
        both = threading.Barrier(2, timeout=WAIT)
        firsts = set()

        def fake(app, channel_id, **_):
            self.note(channel_id)
            thread = threading.current_thread().name
            with self._tested_lock:
                first = thread not in firsts
                firsts.add(thread)
            if first:
                both.wait()     # both accounts are taking streams from the same list now
            return None

        self.assertTrue(self.run_loop(shared, fake=fake))
        self.assertFalse(both.broken, 'only one account took part')
        self.assertEqual(sorted(stream_of[cid] for cid in self.ids_tested()), list(range(8)))
        self.assertEqual(channel_tester.get_status()['completed_channels'], 8)

    def test_one_account_runs_on_the_callers_thread_as_a_run_always_did(self):
        def fake(app, channel_id, **_):
            self.note(channel_id)
            return None

        self.run_loop([[ch] for ch in self.a], fake=fake)
        me = threading.current_thread().name
        self.assertEqual(self.tested, [(ch.id, me) for ch in self.a])

    def test_the_opening_line_says_how_many_accounts(self):
        self.run_loop(self.own(), fake=lambda *a, **kw: None)
        self.assertIn('Starting run - 6 channels to test on 2 accounts', self.log())
        self.run_loop([[ch] for ch in self.a], fake=lambda *a, **kw: None)
        self.assertIn('Starting run - 3 channels to test on 1 account', self.log())

    def test_the_status_lists_each_account_and_its_test(self):
        seen = []
        # Read by the barrier itself, while both accounts' first tests are held at it.
        both = threading.Barrier(2, timeout=WAIT,
                                 action=lambda: seen.append(channel_tester.get_status()))

        def fake(app, channel_id, **_):
            if channel_id in (self.a[0].id, self.b[0].id):
                both.wait()
            return None

        self.run_loop(self.own(), fake=fake)
        accounts = {e['account_id']: e for e in seen[0]['accounts']}
        self.assertEqual(set(accounts), {self.A, self.B})
        self.assertEqual({e['state'] for e in accounts.values()}, {test_workers.STATE_TESTING})
        self.assertEqual(accounts[self.A]['account_name'], 'Account A')
        self.assertEqual(seen[0]['current_phase'], 'testing')
        self.assertEqual(seen[0]['next_channel_name'], '')
        after = {e['account_id']: e['state'] for e in channel_tester.get_status()['accounts']}
        self.assertEqual(after, {self.A: test_workers.STATE_DONE, self.B: test_workers.STATE_DONE})

    def test_the_count_moves_only_after_a_streams_test_is_over(self):
        counts = []

        def fake(app, channel_id, **_):
            counts.append(channel_tester.get_status()['completed_channels'])
            return None

        self.run_loop([[ch] for ch in self.a], fake=fake)
        self.assertEqual(counts, [0, 1, 2])
        self.assertEqual(channel_tester.get_status()['completed_channels'], 3)


class RestTests(_Case):

    def test_one_account_rests_the_wait_it_is_given_between_tests_and_not_after_the_last(self):
        clock = FakeTime()
        starts = []

        def fake(app, channel_id, **_):
            starts.append(clock.now)
            return None

        self.run_loop([[ch] for ch in self.a], wait=5, fake=fake, AccountWorkers=clock.workers)
        self.assertEqual(starts, [0.0, 5.0, 10.0])
        self.assertEqual(clock.now, 10.0, 'a rest after the last channel')

    def test_a_profile_set_to_5_seconds_rests_5_and_not_the_default(self):
        """The whole path: the wait is the one the check's health check profile resolves to,
        not the global setting (20 here) and not a fixed number."""
        self.t.sandbox_config({'channel_testing': {'wait_between_channels_seconds': 20}})
        profile = HealthCheckProfile(name='Quick', wait_between_channels_seconds=5)
        db.session.add(profile)
        job = seed.make_test_job(name='Nightly', channels=self.a)
        db.session.flush()
        job.profile_id = profile.id
        db.session.commit()
        clock = FakeTime()
        starts = []

        def fake(app, channel_id, **_):
            starts.append(clock.now)
            return None

        with mock.patch.object(channel_tester, 'imminent_recording_conflict', return_value=None), \
                mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake), \
                mock.patch.object(channel_tester, 'AccountWorkers', clock.workers):
            channel_tester.run_on_demand_test_job(self.t.app, job.id, force=True)
        self.assertEqual(starts, [0.0, 5.0, 10.0])

    def test_the_run_shows_the_wait_and_the_next_channel_with_one_account(self):
        clock = FakeTime()
        seen = []
        clock.on_sleep = lambda: seen.append(channel_tester.get_status())

        def fake(app, channel_id, **_):
            return seed_test(self, channel_id)

        self.run_loop([[ch] for ch in self.a[:2]], wait=5, fake=fake,
                      AccountWorkers=clock.workers)
        status = seen[0]
        self.assertEqual(status['current_phase'], 'waiting')
        self.assertEqual(status['wait_duration_seconds'], 5.0)
        self.assertIsNotNone(status['wait_started_at'])
        self.assertEqual((status['last_channel_name'], status['next_channel_name']), ('A1', 'A2'))
        self.assertEqual(status['accounts'][0]['state'], test_workers.STATE_RESTING)
        self.assertIn('Waiting 5s before next channel…', self.log())

    def test_a_check_on_several_accounts_shows_no_one_wait(self):
        """There is no one wait and no one next channel when each account rests on its own:
        the run stays 'testing' and each account's rest is its own entry's."""
        clock = FakeTime()
        seen = []
        clock.on_sleep = lambda: seen.append(channel_tester.get_status())
        self.run_loop(self.own(), wait=5, fake=lambda *a, **kw: None,
                      AccountWorkers=clock.workers)
        self.assertTrue(seen)
        self.assertEqual({s['current_phase'] for s in seen}, {'testing'})
        self.assertEqual({s['wait_started_at'] for s in seen}, {None})
        resting = [e for s in seen for e in s['accounts']
                   if e['state'] == test_workers.STATE_RESTING]
        self.assertTrue(resting)
        self.assertTrue(all(e['rest_started_at'] and e['rest_seconds'] for e in resting))

    def test_a_turn_that_opened_no_connection_is_not_rested_after(self):
        """The scheduler by itself: a turn that returns False starts the next at once."""
        clock = FakeTime()
        turns = [lambda: False, lambda: True, lambda: True]
        started = []

        class Source:
            def has_more(self, _a):
                return bool(turns)

            def next_for(self, _a):
                turn = turns.pop(0)
                return lambda: (started.append(clock.now), turn())[1]

        test_workers.AccountWorkers(Source(), 7, lambda: False, clock=clock.clock,
                                    sleep=clock.sleep).run([(1, 'one')])
        self.assertEqual(started, [0.0, 0.0, 7.0])


class WorkerEndingTests(unittest.TestCase):
    """The scheduler by itself: an account has one worker, whatever starts or ends when."""

    def test_ensure_starts_no_second_worker_for_an_account_that_has_one(self):
        inside = threading.Event()
        go_on = threading.Event()
        turns = [lambda: (inside.set(), go_on.wait(WAIT))]
        ran = []

        class Source:
            def has_more(self, _a):
                return bool(turns)

            def next_for(self, _a):
                turn = turns.pop(0)
                return lambda: (ran.append(threading.current_thread().name), turn())

        workers = test_workers.AccountWorkers(Source(), 0, lambda: False)
        run = threading.Thread(target=workers.run, args=([(1, 'one')],), daemon=True)
        run.start()
        self.assertTrue(inside.wait(WAIT))
        workers.ensure(1, 'one')
        self.assertEqual([t.name for t in threading.enumerate() if t.name == 'test-worker-1'], [])
        go_on.set()
        run.join(WAIT)
        self.assertEqual(len(ran), 1)

    def test_a_worker_that_lost_its_entry_does_not_mark_the_new_one_done(self):
        """A worker gives its entry up, and before it has finished ending ensure() starts
        another for the account. The first one's last step must leave that one's state
        alone, and must not mark the account free for a third."""
        workers = test_workers.AccountWorkers(None, 0, lambda: False)
        old = workers._claim(1, 'one')
        worker = workers._workers[1]
        self.assertTrue(workers._retire(worker, old))
        new = workers._claim(1, 'one')
        workers._set(worker, test_workers.STATE_TESTING)
        self.assertFalse(workers._retire(worker, old, done=True))
        self.assertEqual(workers.status()[0]['state'], test_workers.STATE_TESTING)
        self.assertIsNone(workers._claim(1, 'one'), 'the account was freed for a second worker')
        self.assertTrue(workers._retire(worker, new, done=True))
        self.assertEqual(workers.status()[0]['state'], test_workers.STATE_DONE)

    def test_no_worker_outlives_run_when_the_callers_own_worker_raises(self):
        go_on = threading.Event()
        left = {2: [lambda: go_on.wait(WAIT)]}

        class Source:
            def has_more(self, a):
                return bool(left.get(a))

            def next_for(self, a):
                return left[a].pop(0)

        def boom():
            raise KeyboardInterrupt

        workers = test_workers.AccountWorkers(Source(), 0, lambda: False, on_change=None)
        left[1] = [boom]
        threading.Timer(0.05, go_on.set).start()
        with self.assertRaises(KeyboardInterrupt):
            workers.run([(1, 'one'), (2, 'two')])
        self.assertEqual([t.name for t in threading.enumerate() if t.name == 'test-worker-2'], [])


def seed_test(case, channel_id, status=TEST_STATUS_COMPLETED):
    """A finished ChannelTest row for a fake test to hand back, written on whichever thread
    asked."""
    with own_app_context(case.t.app):
        row = seed.make_channel_test(db.session.get(Channel, channel_id), status=status,
                                     connected=status == TEST_STATUS_COMPLETED)
        db.session.commit()
        return row.id


class StopTests(_Case):

    def test_stop_ends_every_accounts_test_and_starts_no_more(self):
        both = threading.Barrier(3, timeout=WAIT)   # the two tests and this test's thread

        def fake(app, channel_id, **_):
            self.note(channel_id)
            both.wait()
            # A real test polls the stop flag about once a second and ends itself.
            while not channel_tester._is_stop_requested():
                threading.Event().wait(0.005)
            return None

        run, result = self.start_loop(self.own(), fake=fake)
        both.wait()
        self.assertEqual(len(channel_tester.get_status()['accounts']), 2)
        channel_tester.request_stop()
        run.join(WAIT)
        self.assertFalse(run.is_alive(), 'the run did not end after Stop')
        self.assertEqual(result, [False])
        self.assertCountEqual(self.ids_tested(), [self.a[0].id, self.b[0].id])
        self.assertEqual([t.name for t in threading.enumerate() if t.name.startswith('test-worker-')],
                         [], 'a worker outlived its run')
        self.assertTrue(any(m.startswith('Run stopped by user after') for m in self.log()))


class RecordingTakesOneAccountTests(_Case):

    def test_a_recording_on_a_mid_run_costs_only_as_test(self):
        """Real tests, ffmpeg faked. A recording takes account A's connection while A's first
        test and B's first test are both in flight. A's test is cancelled; B's is not; B goes
        on to test everything it lists, the shared stream included; the channels only A lists
        are skipped with the words a run has always used."""
        both = threading.Barrier(2, timeout=WAIT)
        fired = []

        def no_data(*_a, **_kw):
            who = getattr(channel_tester._log_account, 'who', None)
            with self._tested_lock:
                first = who[0] not in fired
                fired.append(who[0])
            if first:
                both.wait()
                if who[0] == self.A:
                    recorder._try_acquire_slot_with_preemption(self.t.app, self.recording_id, self.A)
            return False

        streams = [[self.a[0]], [self.b[0]], [self.a[1]], [self.b[1]],
                   [self.shared_a, self.shared_b]]
        with mock.patch.object(channel_tester.subprocess, 'Popen', lambda *a, **kw: FakeTestFfmpeg()), \
                mock.patch.object(channel_tester, '_drain_stderr', lambda *a, **kw: None), \
                mock.patch.object(channel_tester, 'wait_for_file_data', no_data):
            self.assertTrue(self.run_loop(streams))
        db.session.expire_all()
        status = {t.channel_id: t.status for t in ChannelTest.query.all()}
        self.assertEqual(status.get(self.a[0].id), TEST_STATUS_CANCELLED)
        self.assertEqual(status.get(self.b[0].id), TEST_STATUS_FAILED, "B's test was stopped too")
        self.assertEqual(status.get(self.b[1].id), TEST_STATUS_FAILED)
        self.assertEqual(status.get(self.shared_b.id), TEST_STATUS_FAILED,
                         'the shared stream was not left to the account that could test it')
        self.assertNotIn(self.a[1].id, status)
        self.assertNotIn(self.shared_a.id, status)
        self.assertEqual(connlim._holders.get(self.A), [('recording', self.recording_id)])
        self.assertIsNone(connlim._holders.get(self.B), 'a test left its connection held')
        self.assertEqual(len([m for m in self.log() if m.startswith('Skipped test - account at its '
                                                                    'connection limit')]), 1)
        self.assertEqual(channel_tester.get_status()['completed_channels'], 5)

    def test_a_test_in_flight_holds_no_database_connection(self):
        """Each test kept a pooled connection checked out for its whole capture (reading the
        new row's id after the commit opened a transaction nothing closed). One test at a
        time that was one connection; a test per account would be a connection per account
        of the background pool's twelve."""
        held = []
        # Counted by the barrier itself, while both tests are still held at it: a moment
        # later one of them is writing its result and has a connection by right.
        both = threading.Barrier(2, timeout=WAIT, action=lambda: held.append(
            sum(e.pool.checkedout() for e in db.engines.values())))

        def no_data(*_a, **_kw):
            both.wait()
            return False

        db.session.remove()     # this test's own session must not be the one counted
        with mock.patch.object(channel_tester.subprocess, 'Popen', lambda *a, **kw: FakeTestFfmpeg()), \
                mock.patch.object(channel_tester, '_drain_stderr', lambda *a, **kw: None), \
                mock.patch.object(channel_tester, '_ASK_AGAIN_WAITS', (0, 0)), \
                mock.patch.object(channel_tester, 'wait_for_file_data', no_data):
            self.run_loop([[_Row(self.a_ids[0], 'A1')], [_Row(self.b_ids[0], 'B1')]])
        self.assertEqual(held, [0, 0])      # a silent channel is asked twice

    def test_an_account_that_cannot_test_leaves_a_shared_stream_to_the_one_that_can(self):
        """A recording has A's connection from the start, and B is busy with its own channel
        when the shared stream's turn comes. A must wait for B to take it, saying why, and not
        use it up on a test that can only be refused."""
        connlim.try_acquire(self.A, 'recording', self.recording_id)
        waited = []

        def a_is_waiting():
            return [e for e in channel_tester.get_status()['accounts']
                    if e['account_id'] == self.A and e['state'] == test_workers.STATE_WAITING]

        def fake(app, channel_id, **_):
            self.note(channel_id)
            if channel_id == self.b[0].id:
                # B stays busy until A has had its turn at the shared stream and passed.
                gave_up = threading.Event()
                timer = threading.Timer(WAIT, gave_up.set)
                timer.start()
                while not a_is_waiting() and not gave_up.is_set():
                    threading.Event().wait(0.005)
                timer.cancel()
                waited.extend(a_is_waiting())
            return None

        self.assertTrue(self.run_loop([[self.b[0]], [self.shared_a, self.shared_b]], fake=fake))
        self.assertTrue(waited, 'account A never waited for the stream it shares with B')
        self.assertEqual(waited[0]['why'], 'Its connection is in use by a recording')
        self.assertEqual(waited[0]['cannot'], 'Its connection is in use by a recording')
        self.assertEqual(self.ids_tested(), [self.b[0].id, self.shared_b.id])
        self.assertEqual([m for m in self.log() if 'Skipped' in m], [])

    def test_a_stream_nobody_can_test_is_skipped_once_with_the_words_a_run_always_used(self):
        connlim.try_acquire(self.A, 'recording', self.recording_id)
        connlim.try_acquire(self.B, 'recording', self.recording_id + 1)
        self.assertTrue(self.run_loop([[self.shared_a, self.shared_b]]))
        self.assertEqual([m for m in self.log() if 'Skipped' in m],
                         ['Skipped test - account at its connection limit (in use by a recording)'])
        self.assertEqual(channel_tester.get_status()['completed_channels'], 1)
        self.assertEqual(ChannelTest.query.count(), 0)


class SharedSeatTests(_Case):

    def test_a_seat_held_by_another_test_is_waited_out_with_no_skip_line(self):
        """Two accounts on one login share its seats, and try_acquire() is what refuses the
        second. The refused test says so through on_test_held; its stream is tried again and
        nothing is logged as skipped."""
        refused = []

        def fake(app, channel_id, on_test_held=None, **_):
            self.note(channel_id)
            if channel_id == self.b[0].id and not refused:
                refused.append(channel_id)
                on_test_held()
            return None

        with mock.patch.object(test_workers.AccountWorkers, 'pause', lambda self, _s: None):
            self.assertTrue(self.run_loop(self.own(), fake=fake))
        self.assertEqual(self.ids_tested().count(self.b[0].id), 2, 'not tried again')
        self.assertEqual(channel_tester.get_status()['completed_channels'], 6)
        self.assertEqual([m for m in self.log() if 'Skipped' in m], [])
        self.assertEqual(len([m for m in self.log() if m.endswith('Testing: B1')]), 1,
                         'the second try wrote its heading again')

    def test_a_stream_put_back_is_taken_by_its_other_account_whose_worker_had_ended(self):
        """The account that first takes the shared stream is refused its seat at the last
        moment, and by then a recording has its connection. The other account's worker ended
        when it saw nothing left, and it is the only one that can test the stream now."""
        seen = {}

        def other_is_done(other):
            return any(e['account_id'] == other and e['state'] == test_workers.STATE_DONE
                       for e in channel_tester.get_status()['accounts'])

        def fake(app, channel_id, on_test_held=None, **_):
            self.note(channel_id)
            mine = self.account_of[channel_id]
            if not seen:
                other = self.B if mine == self.A else self.A
                seen.update(first=mine, other=other)
                gave_up = threading.Event()
                timer = threading.Timer(WAIT, gave_up.set)
                timer.start()
                while not other_is_done(other) and not gave_up.is_set():
                    threading.Event().wait(0.005)
                timer.cancel()
                seen['other_done'] = other_is_done(other)
                with own_app_context(app):
                    connlim.try_acquire(mine, 'recording', self.recording_id)
                on_test_held()
            return None

        with mock.patch.object(test_workers.AccountWorkers, 'pause', lambda self, _s: None):
            run, result = self.start_loop([[self.shared_a, self.shared_b]], fake=fake)
            run.join(WAIT)
        self.assertFalse(run.is_alive(), 'nothing restarted the account that could test it')
        self.assertTrue(seen['other_done'])
        self.assertEqual(result, [True])
        second = {self.A: self.shared_a.id, self.B: self.shared_b.id}[seen['other']]
        self.assertEqual(self.ids_tested()[-1], second)
        # Each account that tried wrote its own heading: the log names the one that tested.
        self.assertEqual(len([m for m in self.log() if 'Testing: Shared on' in m]), 2)
        self.assertEqual([m for m in self.log() if 'Skipped' in m], [])

    def test_a_stream_is_put_off_for_a_held_seat_only_so_many_times(self):
        calls = []

        def fake(app, channel_id, on_test_held=None, **_):
            calls.append(on_test_held is not None)
            if on_test_held is not None:
                on_test_held()
            return None

        with mock.patch.object(test_workers.AccountWorkers, 'pause', lambda self, _s: None):
            self.assertTrue(self.run_loop([[self.a[0]]], fake=fake))
        tries = channel_tester._StreamQueue._HELD_TRIES
        self.assertEqual(calls, [True] * tries + [False])
        self.assertEqual(channel_tester.get_status()['completed_channels'], 1)

    def test_a_seat_that_freed_just_after_the_refusal_is_tried_again_not_skipped(self):
        """try_acquire() refuses, and by the time the test asks who has the seat the other
        test has ended. That is still a test's refusal, not a recording's."""
        held = []
        with mock.patch.object(connlim, 'try_acquire', return_value=False):
            self.assertIsNone(channel_tester.run_channel_test(
                self.t.app, self.a[0].id, on_test_held=lambda: held.append(1)))
        self.assertEqual(held, [1])
        self.assertEqual([m for m in self.log() if 'Skipped' in m], [])

    def test_the_real_refusal_tells_a_test_from_a_recording(self):
        held = []
        connlim.try_acquire(self.A, 'test', 999)
        self.assertIsNone(channel_tester.run_channel_test(
            self.t.app, self.a[0].id, on_test_held=lambda: held.append(1)))
        self.assertEqual(held, [1])
        self.assertEqual([m for m in self.log() if 'Skipped' in m], [])
        connlim.release(self.A, 'test', 999)
        connlim.try_acquire(self.A, 'recording', 999)
        self.assertIsNone(channel_tester.run_channel_test(
            self.t.app, self.a[0].id, on_test_held=lambda: held.append(1)))
        self.assertEqual(held, [1])
        self.assertEqual(len([m for m in self.log() if 'Skipped' in m]), 1)

    def test_seat_standing_for_a_test(self):
        connlim.try_acquire(self.A, 'test', 999)
        connlim.try_acquire(self.B, 'recording', 999)
        free = seed.make_account(name='Account C', max_connections=1)
        db.session.commit()
        self.assertEqual(connlim.test_seat_standing([self.A, self.B, free.id]),
                         {self.A: connlim.SEAT_HELD_BY_TEST, self.B: connlim.SEAT_NONE,
                          free.id: connlim.SEAT_FREE})


class WorkerDiesTests(_Case):

    def test_a_dead_worker_neither_hangs_the_run_nor_strands_a_shared_stream(self):
        real = stream_tests.standing

        def standing(accounts):
            if self.A in accounts:
                raise RuntimeError('boom')
            return real(accounts)

        def fake(app, channel_id, **_):
            self.note(channel_id)
            return None

        streams = [[self.a[0]], [self.b[0]], [self.shared_a, self.shared_b], [self.b[1]]]
        with mock.patch.object(stream_tests, 'standing', standing):
            run, result = self.start_loop(streams, fake=fake)
            run.join(WAIT)
        self.assertFalse(run.is_alive(), 'the run is waiting on a worker that died')
        self.assertEqual(result, [True])
        self.assertCountEqual(self.ids_tested(), [self.b[0].id, self.shared_b.id, self.b[1].id])
        self.assertIn('A1 was not tested: the tests on its account stopped early', self.log())
        self.assertEqual(channel_tester.get_status()['completed_channels'], 3)

    def test_a_stream_shared_with_a_dead_worker_is_not_waited_on_by_one_that_cannot_test(self):
        """B cannot test and would leave the shared stream to A. A's worker is dead, so B has
        to take it or the run waits for ever. Its first row is A's, and nothing can run a
        test on A now: the stream is said to be untested and the run ends, with A's worker
        not started again to fail again."""
        real = stream_tests.standing
        connlim.try_acquire(self.B, 'recording', self.recording_id)

        def standing(accounts):
            if self.A in accounts:
                raise RuntimeError('boom')
            return real(accounts)

        with mock.patch.object(stream_tests, 'standing', standing):
            run, result = self.start_loop([[self.shared_a, self.shared_b]])
            run.join(WAIT)
        self.assertFalse(run.is_alive(), 'the run is waiting on a worker that died')
        self.assertEqual(result, [True])
        self.assertIn('Shared on A: the test owed on this account did not run, since testing '
                      'on it stopped after an internal error.', self.log())
        self.assertEqual(len([m for m in self.log() if m.startswith('Testing on this account '
                                                                    'stopped')]), 1)
        self.assertEqual(channel_tester.get_status()['completed_channels'], 1)

    def test_a_test_that_raises_ends_its_stream_and_the_account_carries_on(self):
        def fake(app, channel_id, **_):
            self.note(channel_id)
            if channel_id == self.a[0].id:
                raise RuntimeError('boom')
            return None

        self.assertTrue(self.run_loop(self.own(), fake=fake))
        self.assertCountEqual(self.ids_tested(), [ch.id for ch in (*self.a, *self.b)])
        self.assertEqual(channel_tester.get_status()['completed_channels'], 6)
        self.assertTrue(any('internal error' in m for m in self.log()))


class TestSelectedInACollectionTests(_Case):
    """Test selected on a collection's page (dev/changelog/2444), from its route to the run: a
    part of a check is tested on every account at once, as the whole of it is."""

    def tick_and_run(self, members, picked):
        """Post `picked` of a collection holding `members`, then do what the route's thread
        would. Each account's first test waits until the other's has begun."""
        coll = cc.make_collection('Films', '', members)['id']
        job_id = cc.check_job(cc.of_collection(coll)).id
        db.session.remove()
        self.t.app.config['WTF_CSRF_ENABLED'] = False
        both = threading.Barrier(2, timeout=WAIT)
        firsts = set()

        def fake(app, channel_id, **_):
            self.note(channel_id)
            account = self.account_of[channel_id]
            with self._tested_lock:
                first = account not in firsts
                firsts.add(account)
            if first:
                both.wait()
            return None

        with mock.patch.object(channel_tester, 'imminent_recording_conflict', return_value=None), \
                mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake):
            with mock.patch('app.routes.channel_tests.threading.Thread') as thread:
                resp = self.t.app.test_client().post(
                    f'/api/channel-tests/on-demand/{job_id}/test-selected',
                    json={'channel_ids': picked})
            self.assertEqual(resp.status_code, 200, resp.get_json())
            run = thread.call_args.kwargs
            run['target'](*run['args'], **run['kwargs'])
        self.assertFalse(both.broken, 'one account had to finish before the other began')

    def test_the_ticked_channels_of_two_accounts_are_tested_at_once_and_no_other(self):
        picked = self.a_ids[:2] + self.b_ids[:2]
        self.tick_and_run(self.a_ids + self.b_ids, picked)
        self.assertCountEqual(self.ids_tested(), picked)

    def test_ticked_channels_another_account_also_carries_are_shared_with_it(self):
        """Every ticked row is account A's, and B carries the same streams: B takes its share."""
        for mine, copy in zip(self.a[:2], self.b[:2]):
            seed.one_stream(mine, copy)
        db.session.commit()
        self.tick_and_run(self.a_ids, self.a_ids[:2])
        self.assertEqual({self.account_of[i] for i in self.ids_tested()}, {self.A, self.B})
        self.assertEqual(len(self.tested), 2, 'each stream is tested once')


if __name__ == '__main__':
    unittest.main()
