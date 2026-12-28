"""A health check tests each provider stream once (dev/docs/DESIGN-provider-streams.md
sections 6 and 4.3, dev/changelog/1884).

What this file pins:

  - LookupTests: a row a check did not itself test reads the stream-scoped test of another
    copy of its stream through app/test_lookup.py; a failure that is one account's, or not
    yet anyone's, is never another copy's answer; `own_only` is the row's own tests.
  - FoldAndPickTests: a check's targets fold by stream, and the row tested is the target
    itself while its account can take a test, then another target of the stream, then a copy
    the check does not list.
  - SecondPickTests: the one more test goes to a copy on a different account, prefers one
    sharing neither login nor host, and never one sharing both.
  - SettleTests: what the pair of answers says, for every pair of scopes.
  - RunTests: a run makes one test per stream, at most one more per stream and never a
    third, on any account that carries it whether or not the check lists that account's row
    (dev/changelog/2438), and its total counts streams.
  - PageTests: a check's tally counts each stream once and a covered row names the copy that
    stood in for it.
  - GameWalkTests: in a game check's pass a copy of a stream that was just checked takes
    that answer when it was about the stream, and is not checked itself.
  - SeatAndPageTests: the pick asks about a seat as a test would; the channel page and a
    category's Checked cell name the copy a test ran on.

No network, no ffmpeg: tests/test_sim_stream_checks.py runs the same run against the
simulator with the real tester.
Run standalone:
  python3 -m unittest tests.test_stream_tests
"""
import os
import sys
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import account_blocks, db, duplicate_streams  # noqa: E402
from app import account_links as links  # noqa: E402
from app import channel_tester, stream_tests  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app import game_check as gc  # noqa: E402
from app.channel_tester import PLACEHOLDER_DETAIL, TestSignals  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    Channel, ChannelTest, SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED,
    TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
from app.health_recompute import observation_ledger, replay  # noqa: E402
from app.health_score import apply_test_health_observation  # noqa: E402
from app.test_lookup import (  # noqa: E402
    latest_finished_tests_by_channel, latest_tests_by_channel, one_per_stream,
    recent_tests_by_channel, stream_rows, stream_total)
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.fakes import own_app_context  # noqa: E402
from tests.support.iocount import IOCounter, all_engines  # noqa: E402

REFUSED = 'Server returned 401 Unauthorized (authorization failed)'
TIMED_OUT = 'Connection timed out'


class _Case(unittest.TestCase):
    """One provider stream on three accounts (`a`, `b`, `c`: one provider, one stream id,
    `a` and `b` on one stream host and `c` on another), and a channel of account A's own
    that shares its stream with nobody (`solo`)."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.ctx = self.t.app.app_context()
        self.ctx.push()
        connlim._holders.clear()
        connlim._seat_of.clear()
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)
        self.t.sandbox_config({'channel_testing': {'wait_between_channels_seconds': 0}})
        self.acct_a = seed.make_account(name='harbor-one')
        self.acct_b = seed.make_account(name='harbor-two')
        self.acct_c = seed.make_account(name='harbor-three')
        self.a = self._copy(self.acct_a, 'Harbor News', 'one.example')
        self.b = self._copy(self.acct_b, 'Harbor News HD', 'one.example')
        self.c = self._copy(self.acct_c, 'Harbor News (C)', 'two.example')
        self.solo = seed.make_channel(self.acct_a, name='Harbor Weather')
        db.session.commit()
        links.create_provider('Harbor', [self.acct_a.id, self.acct_b.id, self.acct_c.id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.assertEqual(len({ch.duplicate_cluster_id for ch in (self.a, self.b, self.c)}), 1)
        self.assertIsNotNone(self.a.duplicate_cluster_id)
        self.cfg = load_config()
        self._age = 600

    def tearDown(self):
        self.ctx.pop()
        self.t.cleanup()

    @staticmethod
    def _copy(account, name, host):
        ch = seed.make_channel(account, name=name)
        ch.stream_url = ch.raw_stream_url = f'http://{host}/live/u{account.id}/p/501.ts'
        ch.provider_stream_id = '501'
        return ch

    def observe(self, channel, status=TEST_STATUS_COMPLETED, stderr='', placeholder=False,
                job_id=None, **fields):
        """One finished test of `channel` put through the real blending path, later than
        the last one made."""
        self._age -= 10
        played = status == TEST_STATUS_COMPLETED
        ct = seed.make_channel_test(
            channel, status=status, connected=played, duration_seconds=120,
            frame_pct=100.0 if played else None, drop_count=0, job_id=job_id,
            error_detail=(f'{PLACEHOLDER_DETAIL}: finite clip' if placeholder else (stderr or None)),
            **fields)
        ct.test_started_at = datetime.utcnow() - timedelta(minutes=self._age)
        db.session.commit()
        apply_test_health_observation(
            self.t.app, ct.id, signals=TestSignals(stderr=stderr, placeholder=placeholder))
        db.session.expire_all()
        return db.session.get(ChannelTest, ct.id)

    def fill(self, account):
        """Take the account's one connection, as a recording would."""
        self.assertTrue(connlim.try_acquire(account.id, 'recording', 9000 + account.id))

    def assert_replay_matches(self, channel):
        db.session.expire_all()
        row = db.session.get(Channel, channel.id)
        got, _count, _ = replay(observation_ledger(row.id, self.cfg), self.cfg)
        self.assertAlmostEqual(got, row.health_score, places=6)


class LookupTests(_Case):

    def test_a_row_not_tested_reads_the_test_of_its_streams_other_copy(self):
        passed = self.observe(self.a, resolution='1920x1080', fps=60.0, bitrate_kbps=6000)
        self.assertEqual(passed.scope, SCOPE_STREAM)
        latest = latest_tests_by_channel([self.a.id, self.b.id, self.c.id, self.solo.id])
        self.assertEqual({cid: t.id for cid, t in latest.items()},
                         {self.a.id: passed.id, self.b.id: passed.id, self.c.id: passed.id})
        self.assertEqual(latest[self.b.id].resolution, '1920x1080')

    def test_a_failure_about_one_account_is_never_another_copys_answer(self):
        refused = self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        self.assertEqual(refused.scope, SCOPE_ACCOUNT)
        latest = latest_tests_by_channel([self.a.id, self.b.id])
        self.assertEqual(list(latest), [self.a.id])

    def test_a_failure_not_yet_anyones_is_never_another_copys_answer(self):
        failed = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        self.assertEqual(failed.scope, SCOPE_UNCONFIRMED)
        self.assertNotIn(self.b.id, latest_tests_by_channel([self.b.id]))
        self.assertNotIn(self.b.id, latest_finished_tests_by_channel([self.b.id]))

    def test_the_offline_clip_is_every_copys_answer(self):
        clip = self.observe(self.a, TEST_STATUS_FAILED, placeholder=True)
        self.assertEqual(latest_tests_by_channel([self.b.id])[self.b.id].id, clip.id)
        self.assertEqual(latest_finished_tests_by_channel([self.c.id])[self.c.id].id, clip.id)

    def test_a_rows_own_newer_failure_is_its_latest_over_a_copys_older_pass(self):
        self.observe(self.a)
        refused = self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        self.assertEqual(latest_tests_by_channel([self.b.id])[self.b.id].id, refused.id)

    def test_own_only_is_the_rows_own_tests(self):
        passed = self.observe(self.a)
        own = latest_tests_by_channel([self.a.id, self.b.id], own_only=True)
        self.assertEqual({cid: t.id for cid, t in own.items()}, {self.a.id: passed.id})
        self.assertEqual(latest_finished_tests_by_channel([self.b.id], own_only=True), {})
        self.assertEqual(recent_tests_by_channel([self.b.id], 7, own_only=True), {})

    def test_a_test_stored_before_scopes_stays_its_own_rows(self):
        old = seed.make_channel_test(self.a, status=TEST_STATUS_COMPLETED, connected=True)
        db.session.commit()
        self.assertIsNone(old.scope)
        self.assertNotIn(self.b.id, latest_tests_by_channel([self.b.id]))

    def test_a_job_scoped_lookup_reads_the_copy_inside_that_job_only(self):
        job = seed.make_test_job(name='Nightly', channels=[self.a, self.b])
        other = seed.make_test_job(name='Other', channels=[self.b])
        db.session.commit()
        passed = self.observe(self.a, job_id=job.id)
        self.assertEqual(latest_tests_by_channel([self.b.id], for_job_id=job.id)[self.b.id].id, passed.id)
        self.assertEqual(latest_tests_by_channel([self.b.id], for_job_id=other.id), {})

    def test_the_lists_batch_reads_any_checks_result(self):
        """The Merged channels list and the Health checks page count a channel's latest result
        whichever check ran it, over the channels each check tests (dev/changelog/2266)."""
        from app.routes.channel_tests import latest_results_by_job
        job = seed.make_test_job(name='Nightly', channels=[self.a, self.solo])
        other = seed.make_test_job(name='Other', channels=[self.solo])
        db.session.commit()
        self.observe(self.solo, TEST_STATUS_FAILED, stderr=TIMED_OUT, job_id=job.id)
        newest = self.observe(self.solo, job_id=other.id)
        by_hand = self.observe(self.a)
        batch = latest_results_by_job([job, other], [self.a.id, self.solo.id])
        self.assertEqual({cid: t.id for cid, t in batch[job.id].items()},
                         {self.a.id: by_hand.id, self.solo.id: newest.id})
        self.assertEqual({cid: t.id for cid, t in batch[other.id].items()}, {self.solo.id: newest.id})

    def test_the_lists_batch_leaves_out_a_channel_whose_health_check_is_off(self):
        from app.routes.channel_tests import latest_results_by_job
        job = seed.make_test_job(name='Nightly', channels=[self.a, self.solo])
        next(m for m in job.group.memberships if m.channel_id == self.solo.id).test_enabled = False
        db.session.commit()
        self.observe(self.a)
        self.observe(self.solo)
        batch = latest_results_by_job([job], [self.a.id, self.solo.id])
        self.assertEqual(set(batch[job.id]), {self.a.id})

    def test_the_bitrate_window_holds_a_copys_measurements(self):
        first = self.observe(self.a, bitrate_kbps=5000)
        second = self.observe(self.c, bitrate_kbps=7000)
        window = recent_tests_by_channel([self.b.id, self.solo.id], 7)
        self.assertEqual([t.id for t in window[self.b.id]], [first.id, second.id])
        self.assertNotIn(self.solo.id, window)

    def test_the_latest_passing_check_comes_from_whichever_copy_passed(self):
        passed = self.observe(self.c, resolution='1280x720', fps=60.0)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        self.assertEqual(
            latest_finished_tests_by_channel([self.b.id], passed_only=True)[self.b.id].id, passed.id)

    def test_stream_rows_leaves_out_a_channel_no_other_account_carries(self):
        rows = stream_rows([self.a.id, self.solo.id])
        self.assertEqual(rows, {self.a.id: sorted([self.a.id, self.b.id, self.c.id])})

    def test_a_lookup_costs_the_same_queries_for_one_stream_or_many(self):
        """No query per row: three more streams of three copies each cost what one does."""
        from sqlalchemy import event
        extra = []
        for n in range(3):
            for acct in (self.acct_a, self.acct_b, self.acct_c):
                ch = seed.make_channel(acct, name=f'More {n}')
                ch.stream_url = ch.raw_stream_url = f'http://one.example/live/u{acct.id}/p/{600 + n}.ts'
                ch.provider_stream_id = str(600 + n)
                extra.append(ch)
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        for ch in (self.a, extra[0], extra[3], extra[6]):
            self.observe(ch)

        def count(ids):
            seen = []

            def _on(conn, cursor, statement, *_):
                seen.append(statement)
            event.listen(db.engine, 'before_cursor_execute', _on)
            try:
                for fn in (latest_tests_by_channel, latest_finished_tests_by_channel):
                    fn(ids)
                recent_tests_by_channel(ids, 7)
            finally:
                event.remove(db.engine, 'before_cursor_execute', _on)
            return len(seen)

        self.assertEqual(count([self.b.id]), count([self.b.id] + [ch.id for ch in extra]))


class ColumnsTests(_Case):
    """`columns` reads the same tests as the whole rows, copies included (dev/changelog/2391)."""

    def test_the_same_test_for_every_row_and_nothing_else_of_it(self):
        for ch, scope in ((self.a, SCOPE_STREAM), (self.b, SCOPE_ACCOUNT), (self.solo, SCOPE_STREAM)):
            seed.make_channel_test(ch, all_null=False, status=TEST_STATUS_COMPLETED,
                                   resolution='1280x720', fps=59.94, scope=scope)
        db.session.commit()
        ids = [ch.id for ch in (self.a, self.b, self.c, self.solo)]
        whole = latest_tests_by_channel(ids)
        some = latest_tests_by_channel(ids, columns=(ChannelTest.status, ChannelTest.fps))
        self.assertEqual(set(whole), set(ids))
        self.assertEqual({c: (t.id, t.status, t.fps) for c, t in some.items()},
                         {c: (t.id, t.status, t.fps) for c, t in whole.items()})
        with self.assertRaises(AttributeError):
            some[self.a.id].resolution


class FoldAndPickTests(_Case):

    def test_targets_fold_by_stream_in_the_order_a_run_takes_them(self):
        streams = stream_tests.fold([self.solo, self.b, self.a])
        self.assertEqual([[ch.id for ch in s] for s in streams],
                         [[self.solo.id], [self.b.id, self.a.id]])

    def test_the_target_itself_is_tested_while_its_account_can_take_it(self):
        pick = stream_tests.pick([self.a.id, self.b.id], self.cfg)
        self.assertEqual((pick.channel_id, pick.kind, pick.why), (self.a.id, stream_tests.PICK_TARGET, ''))

    def test_another_target_of_the_stream_stands_in_for_one_whose_account_is_full(self):
        self.fill(self.acct_a)
        pick = stream_tests.pick([self.a.id, self.b.id], self.cfg)
        self.assertEqual((pick.channel_id, pick.kind), (self.b.id, stream_tests.PICK_OTHER_TARGET))
        self.assertIn('harbor-one', pick.why)
        self.assertIn('no connection free', pick.why)

    def test_a_copy_the_check_does_not_list_stands_in_when_no_target_can(self):
        self.fill(self.acct_a)
        pick = stream_tests.pick([self.a.id], self.cfg)
        self.assertEqual(pick.kind, stream_tests.PICK_COPY)
        self.assertIn(pick.channel_id, (self.b.id, self.c.id))

    def test_a_copy_whose_health_checks_are_off_never_stands_in(self):
        self.fill(self.acct_a)
        self.b.test_enabled = False  # participation-write-ok: the channel-wide off switch, set by the test
        self.c.test_enabled = False  # participation-write-ok: the channel-wide off switch, set by the test
        db.session.commit()
        pick = stream_tests.pick([self.a.id], self.cfg)
        self.assertEqual((pick.channel_id, pick.kind), (self.a.id, stream_tests.PICK_TARGET))

    def test_a_blocked_account_is_passed_over_and_named(self):
        account_blocks.add_account_block(self.acct_a.id, datetime.utcnow() + timedelta(hours=1))
        pick = stream_tests.pick([self.a.id, self.b.id], self.cfg)
        self.assertEqual(pick.channel_id, self.b.id)
        self.assertIn('blocked', pick.why)

    def test_with_nobody_able_to_the_target_is_tried_so_its_own_account_is_named(self):
        for acct in (self.acct_a, self.acct_b, self.acct_c):
            self.fill(acct)
        pick = stream_tests.pick([self.a.id, self.b.id], self.cfg)
        self.assertEqual((pick.channel_id, pick.kind), (self.a.id, stream_tests.PICK_TARGET))

    def test_a_channel_no_other_account_carries_is_itself(self):
        self.fill(self.acct_a)
        pick = stream_tests.pick([self.solo.id], self.cfg)
        self.assertEqual((pick.channel_id, pick.kind), (self.solo.id, stream_tests.PICK_TARGET))

    def test_targets_that_are_gone_give_nothing(self):
        self.assertIsNone(stream_tests.pick([987654], self.cfg))


class SecondPickTests(_Case):

    def test_it_is_a_copy_on_another_account_and_prefers_another_host(self):
        # b ranks ahead of c on score, and shares a's host; c shares neither.
        self.b.health_score, self.c.health_score = 95, 40
        db.session.commit()
        pick = stream_tests.second_pick(self.a.id, [self.a.id, self.b.id, self.c.id], self.cfg)
        self.assertEqual(pick.channel_id, self.c.id)
        self.assertIn('harbor-three', pick.why)

    def test_a_copy_sharing_only_the_host_is_used_when_it_is_all_there_is(self):
        self.fill(self.acct_c)
        pick = stream_tests.second_pick(self.a.id, [self.a.id], self.cfg)
        self.assertEqual(pick.channel_id, self.b.id)

    def test_a_copy_sharing_login_and_host_is_never_used(self):
        self.fill(self.acct_c)
        login = links.add_login(self.acct_a.id, 'Shared', 'shareduser', 'sharedpass', 2)
        links.share_login(login.id, self.acct_b.id)
        self.assertIsNone(stream_tests.second_pick(self.a.id, [self.a.id, self.b.id], self.cfg))

    def test_never_a_second_row_of_the_same_account(self):
        twin = self._copy(self.acct_a, 'Harbor News twin', 'two.example')
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        self.fill(self.acct_b)
        self.fill(self.acct_c)
        self.assertIsNone(stream_tests.second_pick(self.a.id, [self.a.id, twin.id], self.cfg))

    def test_a_channel_no_other_account_carries_has_no_second(self):
        self.assertIsNone(stream_tests.second_pick(self.solo.id, [self.solo.id], self.cfg))

    def test_an_account_that_cannot_take_a_test_is_not_asked(self):
        self.fill(self.acct_b)
        self.fill(self.acct_c)
        self.assertIsNone(stream_tests.second_pick(self.a.id, [self.a.id], self.cfg))


class SettleTests(_Case):

    def _settle(self, first, second):
        found = stream_tests.settle(first.id, second.id, self.cfg)
        db.session.commit()
        db.session.expire_all()
        return found, db.session.get(ChannelTest, first.id), db.session.get(ChannelTest, second.id)

    def test_a_second_account_that_plays_makes_the_first_failure_its_accounts(self):
        first = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        second = self.observe(self.c)
        found, first, second = self._settle(first, second)
        self.assertEqual(found, stream_tests.SETTLED_ACCOUNT)
        self.assertEqual((first.scope, second.scope), (SCOPE_ACCOUNT, SCOPE_STREAM))
        self.assertEqual(second.confirms_test_id, first.id)
        self.assertGreater(db.session.get(Channel, self.c.id).health_score,
                           db.session.get(Channel, self.a.id).health_score)
        for ch in (self.a, self.b, self.c):
            self.assert_replay_matches(ch)

    def test_a_second_account_that_fails_the_same_way_makes_both_the_streams(self):
        first = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        second = self.observe(self.c, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        self.assertIsNone(db.session.get(Channel, self.b.id).health_score)
        found, first, second = self._settle(first, second)
        self.assertEqual(found, stream_tests.SETTLED_STREAM)
        self.assertEqual((first.scope, second.scope), (SCOPE_STREAM, SCOPE_STREAM))
        # The copy nobody tested now carries the dead stream too.
        self.assertIsNotNone(db.session.get(Channel, self.b.id).health_score)
        self.assertEqual(latest_tests_by_channel([self.b.id])[self.b.id].id, second.id)
        for ch in (self.a, self.b, self.c):
            self.assert_replay_matches(ch)

    def test_the_offline_clip_on_the_second_account_makes_the_first_the_streams(self):
        first = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        second = self.observe(self.c, TEST_STATUS_FAILED, placeholder=True)
        found, first, second = self._settle(first, second)
        self.assertEqual(found, stream_tests.SETTLED_STREAM)
        self.assertEqual((first.scope, second.scope), (SCOPE_STREAM, SCOPE_STREAM))

    def test_a_second_account_that_fails_for_its_own_reason_teaches_nothing(self):
        first = self.observe(self.a, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        second = self.observe(self.c, TEST_STATUS_FAILED, stderr=REFUSED)
        found, first, second = self._settle(first, second)
        self.assertEqual(found, stream_tests.SETTLED_NOTHING)
        self.assertEqual((first.scope, second.scope), (SCOPE_UNCONFIRMED, SCOPE_ACCOUNT))
        self.assertEqual(second.confirms_test_id, first.id)

    def test_a_first_failure_that_was_the_accounts_is_never_raised(self):
        first = self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        second = self.observe(self.c, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        found, first, second = self._settle(first, second)
        self.assertEqual(found, stream_tests.SETTLED_NOTHING)
        self.assertEqual((first.scope, second.scope), (SCOPE_ACCOUNT, SCOPE_UNCONFIRMED))

    def test_a_refused_first_and_a_second_that_plays_leaves_the_refusal_alone(self):
        first = self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        second = self.observe(self.c)
        found, first, second = self._settle(first, second)
        self.assertEqual(found, stream_tests.SETTLED_ACCOUNT)
        self.assertEqual(first.scope, SCOPE_ACCOUNT)

    def test_which_results_ask_for_a_second_test(self):
        for scope, wanted in ((SCOPE_ACCOUNT, True), (SCOPE_UNCONFIRMED, True),
                              (SCOPE_STREAM, False), (None, False)):
            self.assertEqual(stream_tests.needs_second(mock.Mock(scope=scope)), wanted, scope)
        self.assertFalse(stream_tests.needs_second(None))
        with self.assertRaises(ValueError):
            stream_tests.needs_second(mock.Mock(scope='somebody'))

    def test_every_settlement_has_words(self):
        self.assertEqual(set(stream_tests.SETTLED_WORDS), set(stream_tests.SETTLEMENTS))


class RunTests(_Case):
    """A whole run of a check, the single test replaced by one that writes the result named
    for the row: everything else is the real run."""

    def setUp(self):
        super().setUp()
        self.job = seed.make_test_job(name='Nightly', channels=[self.a, self.b, self.c, self.solo])
        db.session.commit()
        self.job_id = self.job.id
        self.results = {}
        # What the stream's first test answers, whichever account's copy it runs on: every
        # account that carries it is free to take it (dev/changelog/2438).
        self.first_result = None
        self.tested = []
        self._one_at_a_time = threading.Lock()   # observe() keeps a counter of its own

    def _fake(self, app, channel_id, job_id=None, **_):
        """Runs on whichever account's worker has the test: a stream's second test is on a
        thread of its own (dev/changelog/2419), so it brings its own app context, and the
        order of `tested` across accounts is not fixed."""
        with self._one_at_a_time, own_app_context(app):
            first = channel_id in self.copies() and not self.stream_tested()
            self.tested.append(channel_id)
            status, stderr = self.results.get(channel_id, (TEST_STATUS_COMPLETED, ''))
            if first and self.first_result is not None:
                status, stderr = self.first_result
            if status is None:
                return None
            return self.observe(db.session.get(Channel, channel_id), status, stderr=stderr,
                                job_id=job_id).id

    def copies(self):
        return {self.a.id, self.b.id, self.c.id}

    def stream_tested(self):
        """The shared stream's tests in the order they began, wherever each ran."""
        return [cid for cid in self.tested if cid in self.copies()]

    def assert_two_tests_of_the_stream(self):
        """Two, on two accounts, and the channel nobody else carries tested once. Returns
        (first, second), the channel ids."""
        both = self.stream_tested()
        self.assertEqual((len(both), len(set(both))), (2, 2), self.tested)
        self.assertEqual(self.tested.count(self.solo.id), 1)
        return both

    def run_job(self):
        with mock.patch.object(channel_tester, 'imminent_recording_conflict', return_value=None), \
             mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake):
            channel_tester.run_on_demand_test_job(self.t.app, self.job_id, force=True)
        db.session.expire_all()

    def test_one_test_for_a_stream_three_accounts_carry(self):
        self.run_job()
        self.assertEqual(len(self.stream_tested()), 1, self.tested)
        self.assertEqual(self.tested.count(self.solo.id), 1)
        self.assertEqual(channel_tester.get_status()['total_channels'], 2)
        self.assertEqual(ChannelTest.query.count(), 2)
        latest = latest_tests_by_channel(self.copies(), for_job_id=self.job_id)
        self.assertEqual({cid: t.channel_id for cid, t in latest.items()},
                         dict.fromkeys(self.copies(), self.stream_tested()[0]))

    def test_every_account_that_carries_a_stream_can_take_it(self):
        """The check lists harbor-one's row of the stream only. The other two accounts are
        given workers all the same (dev/changelog/2438)."""
        targets = [[db.session.get(Channel, self.a.id)], [db.session.get(Channel, self.solo.id)]]
        rows, names = stream_tests.carriers(targets, self.cfg)
        self.assertEqual({a: p.channel_id for a, p in rows[0].items()},
                         {self.acct_a.id: self.a.id, self.acct_b.id: self.b.id, self.acct_c.id: self.c.id})
        self.assertEqual({a: p.kind for a, p in rows[0].items()},
                         {self.acct_a.id: stream_tests.PICK_TARGET, self.acct_b.id: stream_tests.PICK_COPY,
                          self.acct_c.id: stream_tests.PICK_COPY})
        self.assertEqual(list(rows[1]), [self.acct_a.id])
        self.assertEqual(names, {self.acct_a.id: 'harbor-one', self.acct_b.id: 'harbor-two',
                                 self.acct_c.id: 'harbor-three'})

    def test_an_account_a_person_said_no_to_is_given_nothing(self):
        """A copy whose own health checks are off, one this check skips, and one whose
        account has every login switched off."""
        db.session.get(Channel, self.b.id).test_enabled = False
        db.session.commit()
        targets = [[db.session.get(Channel, self.a.id)]]
        rows, _names = stream_tests.carriers(targets, self.cfg)
        self.assertEqual(set(rows[0]), {self.acct_a.id, self.acct_c.id})
        rows, _names = stream_tests.carriers(targets, self.cfg, never={self.c.id})
        self.assertEqual(set(rows[0]), {self.acct_a.id})
        with mock.patch.object(links, 'unusable_reasons',
                               return_value={self.acct_c.id: links.UNUSABLE_LOGINS}):
            rows, names = stream_tests.carriers(targets, self.cfg)
        self.assertEqual(set(rows[0]), {self.acct_a.id})
        self.assertEqual(set(names), {self.acct_a.id})

    def test_a_blocked_account_is_never_tested_on(self):
        until = datetime.utcnow() + timedelta(hours=1)
        account_blocks.add_account_block(self.acct_b.id, until)
        account_blocks.add_account_block(self.acct_c.id, until)
        rows, _names = stream_tests.carriers([[db.session.get(Channel, self.a.id)]], self.cfg)
        self.assertEqual(set(rows[0]), {self.acct_a.id, self.acct_b.id, self.acct_c.id},
                         'a blocked account joins the check when its block ends mid-run')
        self.run_job()
        self.assertEqual(self.stream_tested(), [self.a.id])

    def test_after_a_first_test_on_an_unlisted_copy_the_second_goes_to_the_listed_row(self):
        """harbor-three shares nothing with harbor-two and would answer more about the stream,
        but the check lists harbor-one's row, which would be left with no result."""
        self.assertEqual(stream_tests.second_pick(self.b.id, [self.a.id], self.cfg).channel_id, self.a.id)
        # From a listed row the copy that shares the least is still the better question.
        self.assertEqual(stream_tests.second_pick(self.a.id, [self.a.id], self.cfg).channel_id, self.c.id)

    def test_the_reads_do_not_grow_with_the_channels(self):
        def cost(n):
            targets = [[c] for c in Channel.query.filter_by(account_id=self.acct_a.id).limit(n)]
            self.assertEqual(len(targets), n)
            with IOCounter(all_engines()) as io:
                stream_tests.carriers(targets, self.cfg)
            return io.queries
        for i in range(40):
            for acct in (self.acct_a, self.acct_b):
                ch = seed.make_channel(acct, name=f'Pier {i}')
                ch.stream_url = ch.raw_stream_url = f'http://one.example/live/u{acct.id}/p/{900 + i}.ts'
                ch.provider_stream_id = str(900 + i)
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        cost(2)
        few = cost(4)
        self.assertGreater(few, 0)
        self.assertEqual(few, cost(40))

    def test_an_unclear_failure_gets_one_more_test_on_another_account_and_never_a_third(self):
        self.results = dict.fromkeys(self.copies(), (TEST_STATUS_FAILED, TIMED_OUT))
        self.run_job()
        first, second = self.assert_two_tests_of_the_stream()
        tests = {t.channel_id: t for t in ChannelTest.query.all()}
        self.assertEqual(tests[second].confirms_test_id, tests[first].id)
        self.assertEqual((tests[first].scope, tests[second].scope), (SCOPE_STREAM, SCOPE_STREAM))
        for cid in self.copies():
            self.assertIsNotNone(db.session.get(Channel, cid).health_score)

    def test_a_failure_about_the_account_gets_the_stream_its_one_answer(self):
        self.first_result = (TEST_STATUS_FAILED, REFUSED)
        self.run_job()
        refused, played = self.assert_two_tests_of_the_stream()
        second = ChannelTest.query.filter_by(channel_id=played).one()
        self.assertEqual(second.scope, SCOPE_STREAM)
        self.assertEqual(ChannelTest.query.filter_by(channel_id=refused).one().scope, SCOPE_ACCOUNT)
        # The stream played, so the row that was refused reads the pass as its latest.
        self.assertEqual(latest_tests_by_channel([refused])[refused].id, second.id)

    def test_a_stream_that_played_gets_no_second_test(self):
        self.run_job()
        self.assertEqual(len(self.stream_tested()), 1, self.tested)

    def test_a_channel_nobody_else_carries_gets_no_second_test(self):
        self.results = {self.solo.id: (TEST_STATUS_FAILED, TIMED_OUT)}
        self.run_job()
        self.assertEqual(self.tested.count(self.solo.id), 1)
        self.assertEqual(len(self.stream_tested()), 1, self.tested)
        self.assertEqual(ChannelTest.query.filter_by(channel_id=self.solo.id).one().scope,
                         SCOPE_UNCONFIRMED)

    def _log(self):
        return [e['msg'] for e in channel_tester._state.log_entries]

    def test_a_failed_channel_with_no_copies_says_nothing_about_a_copy(self):
        """dev/docs/BUGS.md 2026-12-07: every failed channel that shares its stream with
        nobody logged "no copy on another account can take a test now", as if one existed."""
        self.results = {self.solo.id: (TEST_STATUS_FAILED, TIMED_OUT)}
        self.run_job()
        self.assertEqual([m for m in self._log() if 'copy on another account' in m], [])

    def test_an_unclear_failure_whose_copies_are_all_busy_says_so(self):
        self.results = {self.a.id: (TEST_STATUS_FAILED, TIMED_OUT)}
        self.fill(self.acct_b)
        self.fill(self.acct_c)
        self.run_job()
        self.assertEqual(self.tested, [self.a.id, self.solo.id])
        said = [m for m in self._log() if 'copy on another account' in m]
        self.assertEqual(len(said), 1)
        self.assertIn("could be the stream's or one account's", said[0])

    def test_a_copy_on_a_blocked_account_is_still_a_copy(self):
        """Blocked is "cannot take a test now", not "no copy": the line is still written."""
        self.results = {self.a.id: (TEST_STATUS_FAILED, TIMED_OUT)}
        until = datetime.utcnow() + timedelta(hours=1)
        account_blocks.add_account_block(self.acct_b.id, until)
        account_blocks.add_account_block(self.acct_c.id, until)
        self.run_job()
        self.assertEqual(self.tested, [self.a.id, self.solo.id])
        self.assertEqual(len([m for m in self._log() if 'copy on another account' in m]), 1)

    def test_an_account_failure_whose_copies_are_all_busy_is_not_called_unclear(self):
        """Same entry: a refused login is already the account's, and the line called it
        "the stream's or one account's"."""
        self.results = {self.a.id: (TEST_STATUS_FAILED, REFUSED)}
        self.fill(self.acct_b)
        self.fill(self.acct_c)
        self.run_job()
        said = [m for m in self._log() if 'copy on another account' in m]
        self.assertEqual(len(said), 1)
        self.assertIn("That failure was this account's", said[0])
        self.assertNotIn("could be the stream's", said[0])

    def test_a_second_test_that_never_ran_changes_nothing(self):
        self.results = dict.fromkeys(self.copies(), (None, ''))
        self.first_result = (TEST_STATUS_FAILED, TIMED_OUT)
        self.run_job()
        first, _never_ran = self.assert_two_tests_of_the_stream()
        self.assertEqual(ChannelTest.query.filter_by(channel_id=first).one().scope,
                         SCOPE_UNCONFIRMED)

    def test_the_copy_on_an_account_busy_with_another_test_is_still_tested(self):
        """An account mid-test is a wait, not a reason to skip the stream: with the listed
        account unable, a copy's account is waited for and tests it when its test is over."""
        self.fill(self.acct_a)
        self.results = {self.solo.id: (None, '')}
        self.assertTrue(connlim.try_acquire(self.acct_b.id, 'test', 777))
        self.assertTrue(connlim.try_acquire(self.acct_c.id, 'test', 778))
        real = stream_tests.standing
        asked = []
        one = threading.Lock()      # both copies' workers ask at once

        def standing(accounts):
            answer = real(accounts)
            with one:
                if self.acct_a.id not in accounts and not asked:
                    # The first time either copy's account asks, it is told to wait; the tests
                    # in their way end now, so the next ask finds the seat free.
                    asked.append(1)
                    connlim.release(self.acct_b.id, 'test', 777)
                    connlim.release(self.acct_c.id, 'test', 778)
            return answer

        with mock.patch.object(stream_tests, 'standing', standing):
            self.run_job()
        self.assertEqual(asked, [1], 'no copy\'s account was asked')
        self.assertEqual(len(self.stream_tested()), 1, self.tested)
        self.assertNotIn(self.a.id, self.tested)
        self.assertEqual([m for m in self._log() if 'Skipped' in m and 'connection limit' in m], [])

    def test_the_copy_on_a_free_account_is_tested_when_the_targets_is_full(self):
        self.fill(self.acct_a)
        self.results = {self.solo.id: (None, '')}
        self.run_job()
        self.assertEqual(len(self.stream_tested()), 1, self.tested)
        self.assertNotIn(self.a.id, self.tested)

    def _resume(self):
        from app.database import OD_JOB_STATUS_CANCELLED, OnDemandTestJob
        db.session.get(OnDemandTestJob, self.job_id).status = OD_JOB_STATUS_CANCELLED
        db.session.commit()
        client = self.t.app.test_client()
        from tests.support.fakes import patched_run_start
        with patched_run_start() as start:
            resp = client.post(f'/api/channel-tests/on-demand/{self.job_id}/resume', json={'force': True})
        return resp, start

    def test_a_resume_does_not_owe_a_row_its_copy_answered_for(self):
        self.run_job()
        resp, start = self._resume()
        self.assertEqual(resp.status_code, 400, resp.get_json())
        self.assertIn('already completed', resp.get_json()['error'])
        start.assert_not_called()

    def test_a_resume_owes_only_the_stream_that_was_not_answered(self):
        self.results = {self.solo.id: (TEST_STATUS_FAILED, TIMED_OUT)}
        self.run_job()
        resp, start = self._resume()
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(start.call_args.kwargs['subset'], [self.solo.id])

    def test_a_channel_whose_health_check_switch_is_off_is_tested_through_no_account(self):
        """The switch is the channel's since dev/changelog/2032, with no per-account half:
        off, no account's copy of it is tested, in its own place or another's."""
        job = seed.make_test_job(name='Switches', channels=[self.a, self.solo],
                                 disabled=[self.a.id])
        db.session.commit()
        self.job_id = job.id
        self.results = {self.solo.id: (None, '')}
        self.run_job()
        self.assertEqual(self.tested, [self.solo.id])

    def test_the_estimate_counts_streams(self):
        from app import check_owner
        from app.database import OnDemandTestJob
        self.assertEqual(check_owner.run_count(db.session.get(OnDemandTestJob, self.job_id)), 2)


class PageTests(_Case):

    def setUp(self):
        super().setUp()
        self.job = seed.make_test_job(name='Nightly', channels=[self.a, self.b, self.c, self.solo])
        db.session.commit()
        self.client = self.t.app.test_client()

    def _results(self):
        resp = self.client.get(f'/api/channel-tests/on-demand/{self.job.id}/results')
        self.assertEqual(resp.status_code, 200)
        return {r['channel_id']: r for r in resp.get_json()['results']}

    def test_a_covered_row_names_the_copy_that_was_tested(self):
        # The check's page has one row per channel, the copy it shows as
        # (dev/changelog/2032); a test through another account's copy is named on it.
        copies = (self.a, self.b, self.c)
        shown = next(cid for cid in self._results() if cid in {ch.id for ch in copies})
        tested = next(ch for ch in copies if ch.id != shown)
        passed = self.observe(tested, job_id=self.job.id)
        rows = self._results()
        self.assertEqual(sorted(rows), sorted([shown, self.solo.id]))
        self.assertIsNone(rows[self.solo.id]['covered'])
        covered = rows[shown]['covered']
        self.assertEqual((covered['kind'], covered['channel_id'], covered['account_name']),
                         ('covered', tested.id, tested.account.name))
        self.assertEqual(rows[shown]['last_test']['id'], passed.id)

    def test_a_result_that_is_one_accounts_is_named_on_the_rows_it_did_not_reach(self):
        # Scored, so the copy the channel shows as stays a's when b's test gives b a score.
        self.a.health_score = 90.0
        db.session.commit()
        shown, tested = self.a.id, self.b
        self.observe(tested, TEST_STATUS_FAILED, stderr=REFUSED, job_id=self.job.id)
        rows = self._results()
        self.assertIsNone(rows[shown]['last_test'])
        covered = rows[shown]['covered']
        self.assertEqual((covered['kind'], covered['channel_id']), ('not_shared', tested.id))

    def test_the_tally_counts_a_stream_once(self):
        from app.routes.channel_tests import get_job_result_counts
        self.observe(self.a, job_id=self.job.id)
        counts = get_job_result_counts(self.job.id, [self.a.id, self.b.id, self.c.id, self.solo.id])
        self.assertEqual((counts['total'], counts['tested_count'], counts['pass_count']), (2, 1, 1))

    def test_two_account_failures_of_one_stream_are_one_failure(self):
        from app.routes.channel_tests import get_job_result_counts
        self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED, job_id=self.job.id)
        self.observe(self.c, TEST_STATUS_FAILED, stderr=REFUSED, job_id=self.job.id)
        counts = get_job_result_counts(self.job.id, [self.a.id, self.b.id, self.c.id])
        self.assertEqual((counts['total'], counts['tested_count'], counts['fail_count']), (1, 1, 1))

    def test_the_batched_tally_is_the_single_one(self):
        from app.routes.channel_tests import (get_job_result_counts, latest_results_by_job,
                                              tally_tests)
        self.observe(self.a, job_id=self.job.id)
        ids = [self.a.id, self.b.id, self.c.id, self.solo.id]
        batch = latest_results_by_job([self.job], ids)
        self.assertEqual(tally_tests(batch.get(self.job.id, {}), ids, batch.stream_keys),
                         get_job_result_counts(self.job.id, ids))

    def test_one_per_stream_and_the_total_are_pure(self):
        t1, t2 = mock.Mock(id=1), mock.Mock(id=2)
        keys = {10: 10, 11: 10, 12: 12}
        self.assertEqual(one_per_stream({10: t1, 11: t2, 12: t1}, keys, {10, 11}), [t2])
        self.assertEqual(stream_total([10, 11, 12], keys), 2)


class GameWalkTests(unittest.TestCase):

    def _cand(self, cid, key):
        return gc.Candidate(cid, f'ch{cid}', cid, f'acct{cid}', stream_key=key)

    def test_an_answer_about_the_stream_reaches_its_waiting_copies(self):
        first, copy, other = self._cand(1, 7), self._cand(2, 7), self._cand(3, 9)
        p = gc.Pass()
        turn = gc.Turn(first, gc.OUTCOME_PASSED, test_id=5, stream_fact=True)
        p.turns.append(turn)
        p.note_stream(turn, [(1, copy), (2, other)])
        self.assertIs(copy.answered_by, turn)
        self.assertIsNone(other.answered_by)
        self.assertFalse(copy.recent_pass, 'a copy nobody checked must not read as a recent pass')

    def test_an_answer_about_one_account_reaches_nobody(self):
        first, copy = self._cand(1, 7), self._cand(2, 7)
        p = gc.Pass()
        p.note_stream(gc.Turn(first, gc.OUTCOME_FAILED, 'refused', test_id=5, stream_fact=False),
                      [(1, copy)])
        p.note_stream(gc.Turn(first, gc.OUTCOME_CANCELLED, test_id=6, stream_fact=True), [(1, copy)])
        self.assertIsNone(copy.answered_by)

    def test_a_covered_turn_says_it_was_not_checked_and_proves_no_account(self):
        first, copy = self._cand(1, 7), self._cand(2, 7)
        passed = gc.Turn(first, gc.OUTCOME_PASSED, test_id=5, stream_fact=True)
        copy.answered_by = passed
        covered = gc.covered_turn(copy, 1)
        self.assertEqual((covered.outcome, covered.covered, covered.test_id),
                         (gc.OUTCOME_PASSED, True, None))
        p = gc.Pass(turns=[passed, covered])
        self.assertEqual(p.checked(), 1)
        self.assertEqual(len(p.working()), 2)
        self.assertEqual(p.working_accounts(), {1})
        words = gc._turn_words(covered, p)
        self.assertIn('was not checked', words)
        self.assertIn('the same stream as "ch1" (acct1), which worked', words)
        copy.answered_by = gc.Turn(first, gc.OUTCOME_FAILED, 'offline clip', test_id=6, stream_fact=True)
        failed = gc.covered_turn(copy, 1)
        self.assertEqual(failed.outcome, gc.OUTCOME_FAILED)
        self.assertIn('which failed: offline clip', gc._turn_words(failed))

    def test_the_walk_checks_a_dead_stream_once(self):
        """The real walk, with the single test replaced: three candidates of one stream and
        the offline clip on the first open one connection."""
        t = make_test_app(csrf=False)
        self.addCleanup(t.cleanup)
        with t.app.app_context():
            acct = seed.make_account(name='harbor-one')
            ch = seed.make_channel(acct, name='Harbor News')
            db.session.commit()
            cid = ch.id
        cands = gc.CandidateList([gc.Candidate(cid, 'Harbor News', 1, 'one', stream_key=7),
                                  gc.Candidate(cid + 1000, 'Copy B', 2, 'two', stream_key=7),
                                  gc.Candidate(cid + 2000, 'Copy C', 3, 'three', stream_key=7)])
        tested = []

        def _fake(app, channel_id, **_):
            tested.append(channel_id)
            with app.app_context():
                row = seed.make_channel_test(db.session.get(Channel, cid), status=TEST_STATUS_FAILED,
                                             connected=False, scope=SCOPE_STREAM,
                                             error_detail=f'{PLACEHOLDER_DETAIL}: finite clip')
                db.session.commit()
                return row.id

        plan = gc.Plan(rule=gc.RULE_WORKING, count=1, max_checks=5)
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=_fake):
            p = channel_tester._game_check_walk(t.app, cands, plan, 0, None, {})
        self.assertEqual(tested, [cid])
        self.assertEqual([(turn.outcome, turn.covered) for turn in p.turns],
                         [(gc.OUTCOME_FAILED, False), (gc.OUTCOME_FAILED, True),
                          (gc.OUTCOME_FAILED, True)])
        self.assertIn('same stream as "Harbor News"', p.turns[1].reason)
        self.assertEqual(p.checked(), 1)


class SeatAndPageTests(_Case):

    def test_a_tests_standing_counts_another_test_as_in_the_way(self):
        """A recording preempts a channel test, a test preempts nobody: the pick asks as a
        test, so an account whose one connection another test holds is not free."""
        self.assertTrue(connlim.try_acquire(self.acct_a.id, 'test', 77))
        self.assertEqual(connlim.seat_standing([self.acct_a.id], 'test')[self.acct_a.id],
                         connlim.SEAT_NONE)
        self.assertEqual(connlim.seat_standing([self.acct_a.id], 'recording')[self.acct_a.id],
                         connlim.SEAT_FREE)
        pick = stream_tests.pick([self.a.id, self.b.id], self.cfg)
        self.assertEqual(pick.channel_id, self.b.id)

    def test_the_channel_page_says_whose_test_it_is_showing(self):
        self.observe(self.a, resolution='1920x1080', fps=60.0, bitrate_kbps=6000)
        client = self.t.app.test_client()
        covered = client.get(f'/channels/{self.b.id}').get_data(as_text=True)
        self.assertIn('another account&#39;s copy of this stream', covered.replace("account's", 'account&#39;s'))
        self.assertIn(f'/channels/{self.a.id}', covered)
        own = client.get(f'/channels/{self.a.id}').get_data(as_text=True)
        self.assertNotIn('copy of this stream', own)

    def test_a_categorys_checked_cell_names_the_account_the_check_ran_on(self):
        from app import output_arrangement_view as view
        from app.database import DYNAMIC_NO_MATCH
        passed = self.observe(self.a, resolution='1920x1080', fps=60.0)
        ctx = {'dyn_last': {self.b.id: passed}, 'dyn_passed': {self.b.id: passed},
               'dyn_when': lambda at: 'just now', 'dyn_checked_on': {self.b.id: 'harbor-one'}}
        member = mock.Mock(state=DYNAMIC_NO_MATCH)
        self.assertEqual(view._measured(member, db.session.get(Channel, self.b.id), ctx)['checked_on'],
                         'harbor-one')
        self.assertEqual(view._measured(member, db.session.get(Channel, self.a.id),
                                        dict(ctx, dyn_last={self.a.id: passed}))['checked_on'], '')


if __name__ == '__main__':
    unittest.main()
