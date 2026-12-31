"""A game's check and an account's stream check on the per-account workers
(dev/changelog/2426).

A game's check used to test one channel at a time and kept its own stagger across accounts;
an account's stream check had its own loop and wait. Both run on app/test_workers.py now, the
workers a health check runs on (dev/changelog/2419): a game's check has a test in flight on
every account it needs at once, and nothing but AccountWorkers decides who rests.

Nothing here sleeps for a guessed time to line threads up. Tests that must overlap wait on a
barrier all of them have to reach; everywhere else the stand-in tests end in the order they
began, each once the rest of the pass has settled (tests/support/fakes.py TurnsInOrder, which
polls for that with a deadline), and a rest runs on a clock the test reads (FakeTime).

  python3 -m unittest tests.test_game_check_accounts_at_once
"""
import os
import sys
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.fakes import FakeTime, TurnsInOrder  # noqa: E402
from tests.support.game_check import GameRig, LeaguePlanRig  # noqa: E402

from app import channel_tester, connection_limits as connlim, db, game_check as gc, stream_tests, test_workers  # noqa: E402
from app.channel_avoids import LAST_ADJUSTMENT  # noqa: E402
from app.database import (PRE_CHECK_PASSED, RECORDING_MOVED_AFTER_CHECK, PRE_CHECK_SKIPPED, SCOPE_ACCOUNT,  # noqa: E402
                          SCOPE_STREAM, AccountBlock, Channel, Recording, SportsEvent)

WAIT = 10   # seconds a test here will wait on another thread before it calls the run stuck


class _Pass(GameRig):
    """A person's check of the game on a plan of their own, over channels made here."""

    def wide(self, n, per_account=1):
        """`n` channels carrying the game, healthiest first, `per_account` to an account
        (an account's channels are next to each other in the order)."""
        out, acct = [], None
        for i in range(n):
            if i % per_account:
                ch = self.channel(f'Sport {i + 1}', 90 - i, account=acct)
            else:
                ch = self.channel(f'Sport {i + 1}', 90 - i)
                acct = ch.account
            self.lists(ch, self.race - timedelta(minutes=30), hours=3.5)
            out.append(ch)
        return out

    def start(self, fake=None, **data):
        plan, why = gc.plan_from(data)
        self.assertIsNone(why)
        with mock.patch.object(channel_tester, 'run_channel_test',
                               side_effect=fake or self._fake_test):
            self.assertIsNone(channel_tester.start_game_check(self.t.app, self.event.id,
                                                              wait=True, plan=plan))
        db.session.expire_all()
        return gc._check_record(db.session.get(SportsEvent, self.event.id))


class AtOnceTests(_Pass):

    def test_every_account_has_a_check_in_flight_at_the_same_time(self):
        self.clock.in_order = False
        chans = self.wide(4)
        barrier = threading.Barrier(4)
        seen = []

        def fake(app, channel_id, *a, **kw):
            # Passes only when all four are inside their test together.
            barrier.wait(WAIT)
            seen.append(channel_tester.get_status()['accounts'])
            return self._fake_test(app, channel_id)

        self.start(fake, rule=gc.RULE_CHECKS, count=4)
        self.assertEqual(sorted(self.checked), sorted(c.id for c in chans))
        self.assertEqual({a['account_id'] for a in seen[0] if a['state'] == test_workers.STATE_TESTING},
                         {c.account_id for c in chans})

    def test_checks_start_in_rank_order(self):
        chans = self.wide(5)
        self.start(rule=gc.RULE_CHECKS, count=5)
        self.assertEqual(self.checked, [c.id for c in chans])

    def test_no_more_checks_are_in_flight_than_the_plan_still_needs(self):
        """Looking for two that work, with five accounts free: two checks, as one at a time
        made, not five."""
        chans = self.wide(5)
        self.start(rule=gc.RULE_WORKING, count=2, max_checks=5)
        self.assertEqual(self.checked, [chans[0].id, chans[1].id])

    def test_a_failure_is_made_up_on_the_next_account(self):
        chans = self.wide(5)
        self.verdicts[chans[0].id] = 'FAILED'
        self.start(rule=gc.RULE_WORKING, count=2, max_checks=5)
        self.assertEqual(self.checked, [c.id for c in chans[:3]])

    def test_the_ceiling_counts_checks_started(self):
        chans = self.wide(6)
        for ch in chans:
            self.verdicts[ch.id] = 'FAILED'
        found = self.start(rule=gc.RULE_WORKING, count=3, max_checks=4)
        self.assertEqual(self.checked, [c.id for c in chans[:4]])
        self.assertEqual(found['stop'], gc.STOP_MAX_CHECKS)

    def test_an_accounts_second_check_waits_for_its_rest_while_the_other_account_checks(self):
        chans = self.wide(4, per_account=2)
        self.t.sandbox_config({'channel_testing': {'wait_between_channels_seconds': 30}})
        self.start(rule=gc.RULE_CHECKS, count=4)
        self.assertEqual(self.checked, [chans[0].id, chans[2].id, chans[1].id, chans[3].id])
        self.assertTrue(self.clock.slept)

    def test_a_pass_that_ends_on_its_ceiling_does_not_rest_first(self):
        """The account's rest is owed before a check. After the last check the ceiling
        allows there is none to make, so the pass ends there."""
        chans = self.wide(3, per_account=3)
        for ch in chans:
            self.verdicts[ch.id] = 'FAILED'
        self.t.sandbox_config({'channel_testing': {'wait_between_channels_seconds': 30}})
        found = self.start(rule=gc.RULE_WORKING, count=1, max_checks=2)
        self.assertEqual(self.checked, [chans[0].id, chans[1].id])
        self.assertEqual(found['stop'], gc.STOP_MAX_CHECKS)
        self.assertEqual(sum(self.clock.slept), 30.0, 'one rest, between the two checks')

    def test_a_check_that_raises_ends_the_pass_with_its_error(self):
        chans = self.wide(4, per_account=2)

        def fake(app, channel_id, *a, **kw):
            out = self._fake_test(app, channel_id)
            if channel_id == chans[0].id:
                raise RuntimeError('boom')
            return out

        plan, _ = gc.plan_from({'rule': gc.RULE_CHECKS, 'count': 4})
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake), \
                self.assertRaises(RuntimeError):
            channel_tester.start_game_check(self.t.app, self.event.id, wait=True, plan=plan)
        db.session.expire_all()
        self.assertFalse(channel_tester.is_running())
        found = gc._check_record(db.session.get(SportsEvent, self.event.id))
        self.assertIn('boom', found['error'])
        # The other account's check was in flight and is kept; no account began a second.
        self.assertEqual(self.checked, [chans[0].id, chans[2].id])
        self.assertEqual([t['channel_id'] for t in found['turns']], [chans[2].id])


class ProfileWaitTests(LeaguePlanRig):

    def test_the_rest_is_the_wait_of_the_profile_the_pass_runs_on(self):
        """Never the global number when the league's checks have a profile."""
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        twin = self.channel('Event 12 HD', account=lone.account)
        self.lists(twin, self.race)
        self.t.sandbox_config({'channel_testing': {'wait_between_channels_seconds': 30}})
        self.own(check_plan={'rule': gc.RULE_CHECKS, 'count': 2}, check_profile=self.profile(wait=5))
        rid = self.recording(lone)
        self.run_seeing(rid)
        self.assertEqual(self.checked, [lone.id, twin.id])
        self.assertEqual(sum(self.clock.slept), 5.0)


class SeatTests(GameRig):

    def test_a_seat_another_test_holds_is_waited_for_not_refused(self):
        """Two accounts on one login share its seats: the second waits for the first's test
        to end and is then checked, where a refusal would have dropped it and its channels."""
        lone, wide = self.supercars(wide_scores=(80,))
        real = stream_tests.standing
        fake, ended = self._fake_test, []

        def note_end(app, channel_id, *a, **kw):
            out = fake(app, channel_id, *a, **kw)
            ended.append(channel_id)
            return out
        self._fake_test = note_end

        def standing(accounts):
            out = real(accounts)
            if lone.account_id in accounts and not ended:
                out[lone.account_id] = (stream_tests.STAND_WAIT, 'another test has its seat')
            return out

        rid = self.recording(lone)
        with mock.patch.object(stream_tests, 'standing', side_effect=standing):
            self.run_check(rid)
        self.assertEqual(self.checked, [wide[0].id, lone.id])
        self.assertEqual(self.events(rid, PRE_CHECK_SKIPPED), [])
        self.assertNotIn('was not checked', self.events(rid, PRE_CHECK_PASSED)[0].detail)

    def _lines_after(self, rid):
        """{account id: its 'cannot'} as the pass's workers left it."""
        kept = []

        make = channel_tester.AccountWorkers

        def keep(*a, **kw):
            kept.append(make(*a, **kw))
            return kept[-1]

        with mock.patch.object(channel_tester, 'AccountWorkers', keep):
            self.run_check(rid)
        return {e['account_id']: e['cannot'] for e in kept[-1].status()}

    def test_an_account_the_pass_gave_up_on_keeps_why_on_its_line(self):
        """dev/changelog/2436: its worker ends there, and "Done" would hide the refusal."""
        lone, wide = self.supercars(wide_scores=(80,))
        self.verdicts[lone.id] = None
        rid = self.recording(lone)
        self.assertTrue(connlim.try_acquire(lone.account_id, 'recording', 999))
        self.addCleanup(connlim.release, lone.account_id, 'recording', 999)
        lines = self._lines_after(rid)
        self.assertEqual(lines[lone.account_id], 'Its connection was in use by a recording')
        self.assertEqual(lines[wide[0].account_id], '')

    def test_a_seat_lost_to_another_test_at_the_last_moment_is_tried_again(self):
        lone, wide = self.supercars(wide_scores=(80,))
        fake, tries = self._fake_test, []

        def held_once(app, channel_id, *a, **kw):
            if channel_id == lone.id and not tries:
                tries.append(True)
                self.checked.append(channel_id)
                kw['on_test_held']()
                return None
            return fake(app, channel_id, *a, **kw)
        self._fake_test = held_once
        rid = self.recording(lone)
        self.run_check(rid)
        self.assertEqual(self.checked.count(lone.id), 2)
        self.assertNotIn('was not checked', self.events(rid, PRE_CHECK_PASSED)[0].detail)


class CarriersTests(_Pass):
    """A channel is checked by any account that carries it (dev/changelog/2439)."""

    def carried(self, n, accounts=2, **copy):
        """`n` channels carrying the game, all listed on one account, each also carried by
        `accounts` more: ([listed rows], [each one's other rows])."""
        main = seed.make_account('Harbor main', max_connections=1)
        spare = [seed.make_account(f'Harbor {k}', max_connections=1) for k in range(accounts)]
        listed, others = [], []
        for i in range(n):
            ch = self.channel(f'Sport {i + 1}', 90 - i, account=main)
            rows = [self.channel(f'Sport {i + 1} copy', 10, account=a, **copy) for a in spare]
            seed.one_stream(ch, *rows)
            self.lists(ch, self.race - timedelta(minutes=30), hours=3.5)
            listed.append(ch)
            others.append(rows)
        db.session.commit()
        return listed, others

    def accounts_checked(self):
        return {db.session.get(Channel, cid).account_id for cid in self.checked}

    def streams_checked(self):
        return sorted(db.session.get(Channel, cid).provider_channel_id for cid in self.checked)

    def test_three_accounts_check_one_accounts_channels_at_once(self):
        self.clock.in_order = False
        listed, others = self.carried(3)
        barrier = threading.Barrier(3)

        def fake(app, channel_id, *a, **kw):
            barrier.wait(WAIT)      # passes only with all three inside their check
            return self._fake_test(app, channel_id)

        found = self.start(fake, rule=gc.RULE_CHECKS, count=3)
        self.assertEqual(len(self.accounts_checked()), 3)
        self.assertEqual(self.streams_checked(), sorted(c.provider_channel_id for c in listed), 'each once')
        self.assertEqual({t['channel_id'] for t in found['turns']}, {c.id for c in listed},
                         'a turn is the listed channel\'s, whichever copy was opened')
        self.assertEqual({t['account_id'] for t in found['turns']}, self.accounts_checked())

    def test_a_copy_a_person_said_no_to_is_never_opened(self):
        listed, _others = self.carried(3, test_enabled=False)
        self.start(rule=gc.RULE_CHECKS, count=3)
        self.assertEqual(self.checked, [c.id for c in listed])

    def test_a_copy_kept_off_this_game_is_never_opened(self):
        listed, others = self.carried(3, accounts=1)
        with mock.patch('app.channel_avoids.kept_off_rows', return_value={r.id: 1 for rows in others for r in rows}):
            self.start(rule=gc.RULE_CHECKS, count=3)
        self.assertEqual(self.checked, [c.id for c in listed])

    def test_a_blocked_account_is_not_used_and_the_others_check_its_channels(self):
        listed, others = self.carried(2)
        for blocked, left in ((others[0][0].account_id, 2), (listed[0].account_id, 1)):
            db.session.add(AccountBlock(account_id=blocked, start_time=self.now - timedelta(hours=1),
                                        stop_time=self.now + timedelta(days=2)))
            db.session.commit()
            reach = gc.check_reach(self.event, {}, datetime.utcnow())
            self.assertEqual((reach['channels'], reach['accounts']), (2, left))
            self.assertNotIn(blocked, {a for able in reach['order'] for a in able})
        self.start(rule=gc.RULE_CHECKS, count=2)
        self.assertEqual(self.accounts_checked(), {others[0][1].account_id})
        self.assertEqual(len(self.checked), 2)

    def test_the_dialog_counts_every_account_that_can_check(self):
        listed, others = self.carried(2)
        reach = gc.check_reach(self.event, {}, datetime.utcnow())
        self.assertEqual((reach['channels'], reach['accounts']), (2, 3))
        for ch, rows, able in zip(listed, others, reach['order']):
            self.assertEqual(able[0], ch.account_id)
            self.assertEqual(set(able), {ch.account_id, *(r.account_id for r in rows)})
            self.assertEqual(set(gc.checking_accounts([ch.id], {})[ch.id]), set(able))

    def own(self):
        """A recording's own channel, which one more account carries: (its row, the other row)."""
        ch = self.channel('Event 12')
        copy = self.channel('Event 12 copy')
        seed.one_stream(ch, copy)
        self.lists(ch, self.race)
        return ch, copy

    def test_a_recordings_own_channel_is_checked_on_its_own_account(self):
        own, _copy = self.own()
        self.carried(1)
        rec = db.session.get(Recording, self.recording(own))
        first, second = gc.candidates(rec, own.id, {}, datetime.utcnow())
        self.assertEqual([r.channel_id for r in first.carriers()], [own.id])
        self.assertEqual(len(second.carriers()), 3)

    def test_a_recording_moves_to_the_copy_that_was_seen_working(self):
        own, _copy = self.own()
        listed, others = self.carried(1, accounts=1)
        rid = self.recording(own)
        self.verdicts[own.id] = 'FAILED'
        # The listed row's account has no connection free, so the other account's copy is checked.
        self.verdicts[listed[0].id] = None
        self.run_check(rid)
        self.assertEqual((self.checked[0], self.checked[-1]), (own.id, others[0][0].id))
        self.assertEqual(db.session.get(Recording, rid).channel_id, others[0][0].id)

    def passed_lately(self, ch):
        seed.make_channel_test(ch, all_null=False, status='COMPLETED', scope=SCOPE_STREAM,
                               test_started_at=self.now, test_ended_at=self.now)
        db.session.commit()

    def test_a_recordings_own_row_is_never_another_channels_copy(self):
        """The game's list can have another account's row of the recording's own stream. The
        recording's row was then checked twice, and it "moved" to where it already was."""
        own = self.channel('Own row')
        lead = self.channel('Lead row')
        seed.one_stream(lead, own)
        self.lists(lead, self.race)
        rid = self.recording(own)
        self.verdicts[own.id] = 'FAILED'
        self.verdicts[lead.id] = None
        self.run_check(rid)
        self.assertEqual(self.checked.count(own.id), 1)
        self.assertEqual(db.session.get(Recording, rid).channel_id, own.id)
        self.assertEqual(self.events(rid, RECORDING_MOVED_AFTER_CHECK), [])

    def test_a_recording_never_moves_to_a_blocked_account(self):
        """The one copy that worked is set to be tried last: still the one to move to, not the
        listed row, which nothing opened."""
        own, _copy = self.own()
        listed, others = self.carried(1, accounts=1)
        others[0][0].manual_health_adjustment = LAST_ADJUSTMENT
        db.session.add(AccountBlock(account_id=listed[0].account_id, start_time=self.now - timedelta(hours=1),
                                    stop_time=self.now + timedelta(days=2)))
        rid = self.recording(own)
        self.verdicts[own.id] = 'FAILED'
        self.run_check(rid)
        self.assertEqual(db.session.get(Recording, rid).channel_id, others[0][0].id)

    def test_a_recent_pass_counts_for_the_account_it_was_seen_on(self):
        listed, others = self.carried(2, accounts=1)
        self.passed_lately(others[0][0])
        self.verdicts[listed[1].id] = None      # the listed account has no connection free
        found = self.start(rule=gc.RULE_ACCOUNTS, count=2, accounts=2, max_checks=2)
        self.assertEqual({t['account_id'] for t in found['turns']}, {others[0][0].account_id})
        self.assertNotEqual(found['stop'], gc.STOP_ENOUGH, 'one account was seen working, not two')

    def test_a_recent_pass_on_a_copy_is_not_the_recordings_own_check(self):
        """Neither a copy the list does not name nor the row the list has of its stream."""
        own = self.channel('Own row')
        lead = self.channel('Lead row')
        seed.one_stream(lead, own)
        self.lists(lead, self.race)
        self.passed_lately(lead)
        self.run_check(self.recording(own))
        self.assertEqual(self.checked[0], own.id)

    def test_the_games_list_knows_which_channel_a_copy_under_test_is(self):
        listed, others = self.carried(1, accounts=1)
        self.verdicts[listed[0].id] = None
        seen = []

        def fake(app, channel_id, *a, **kw):
            with app.app_context():
                ch = db.session.get(Channel, channel_id)
                record = channel_tester.ActiveTest(account_id=ch.account_id, account_name=ch.account.name,
                                                   channel_id=ch.id, stream=ch.provider_channel_id,
                                                   channel_name=ch.name, channel_url='')
            with channel_tester._lock:
                channel_tester._state.tests[ch.account_id] = record
            seen.append((channel_id, gc.running_pass(self.event.id, [])))
            return self._fake_test(app, channel_id)

        self.start(fake, rule=gc.RULE_CHECKS, count=1)
        running = next(r for cid, r in seen if cid == others[0][0].id)
        row, = gc.channel_list(self.event, {}, datetime.utcnow())['channels']
        self.assertEqual(row['id'], listed[0].id)
        self.assertIn((others[0][0].id, row['stream'], others[0][0].account.name),
                      [(t['channel_id'], t['stream'], t['account']) for t in running['tests']])


class SameStreamTests(unittest.TestCase):
    """The walk itself over hand-made candidates: one stream on two accounts."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(self._reset_tester)
        one, two = seed.make_account(name='harbor-one'), seed.make_account(name='harbor-two')
        self.a = seed.make_channel(one, name='News on one')
        self.b = seed.make_channel(two, name='News on two')
        self.c = seed.make_channel(two, name='Weather on two')
        db.session.commit()
        self.ids = (self.a.id, self.b.id, self.c.id)
        self.cands = gc.CandidateList([
            gc.Candidate(self.a.id, 'News on one', one.id, 'harbor-one', stream_key=7),
            gc.Candidate(self.b.id, 'News on two', two.id, 'harbor-two', stream_key=7),
            gc.Candidate(self.c.id, 'Weather on two', two.id, 'harbor-two', stream_key=8)])
        self.gate = TurnsInOrder()
        self.tested = []
        self.rows = {}      # channel id -> (status, scope) its check writes

    def _reset_tester(self):
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()

    def _fake(self, app, channel_id, **_):
        self.tested.append(channel_id)
        status, scope = self.rows.get(channel_id, ('COMPLETED', SCOPE_STREAM))
        with self.gate.turn(), app.app_context():
            row = seed.make_channel_test(db.session.get(Channel, channel_id), status=status,
                                         scope=scope, error_detail='refused' if status == 'FAILED' else None)
            db.session.commit()
            return row.id

    def walk(self, plan, **kw):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake):
            return channel_tester._game_check_walk(self.t.app, self.cands, plan, 0, None, {}, **kw)

    def test_a_copy_of_a_stream_being_tested_takes_its_answer_and_opens_nothing(self):
        a, b, c = self.ids
        p = self.walk(gc.Plan(rule=gc.RULE_CHECKS, count=3))
        # Account two tests its other channel while its copy of the news waits.
        self.assertEqual(self.tested, [a, c])
        by_channel = {t.candidate.channel_id: t for t in p.turns}
        self.assertTrue(by_channel[b].covered)
        self.assertEqual(by_channel[b].outcome, gc.OUTCOME_PASSED)
        self.assertEqual(p.checked(), 2)

    def test_a_copy_is_tested_itself_when_the_answer_was_only_the_other_accounts(self):
        a, b, c = self.ids
        self.rows[a] = ('FAILED', SCOPE_ACCOUNT)
        p = self.walk(gc.Plan(rule=gc.RULE_CHECKS, count=3))
        self.assertEqual(self.tested, [a, c, b])
        self.assertFalse(any(t.covered for t in p.turns))

    def test_the_best_ranked_copy_is_the_one_tested(self):
        """Whichever account's thread is quicker: a worse-ranked copy never goes first."""
        a, b, _c = self.ids
        self.cands.pop()
        p = self.walk(gc.Plan(rule=gc.RULE_CHECKS, count=2))
        self.assertEqual(self.tested, [a])
        self.assertEqual([(t.candidate.channel_id, t.covered) for t in p.turns], [(a, False), (b, True)])

    def _copies(self, *extra):
        """Account one's news, then its weather, which account two carries too."""
        one, two = self.cands[0].account_id, self.cands[1].account_id
        news = gc.Candidate(self.a.id, 'News on one', one, 'harbor-one', stream_key=7)
        self.w = seed.make_channel(db.session.get(Channel, self.a.id).account, name='Weather on one')
        db.session.commit()
        copy = gc.Copy(self.c.id, 'Weather on two', two, 'harbor-two')
        weather = gc.Candidate(self.w.id, 'Weather on one', one, 'harbor-one', stream_key=8, copies=(copy,) + extra)
        self.cands = gc.CandidateList([news, weather])
        return news, weather

    def test_a_copys_own_failure_sends_the_channel_to_its_own_account_once(self):
        a, _b, c = self.ids
        self._copies()
        self.rows[c] = ('FAILED', SCOPE_ACCOUNT)
        p = self.walk(gc.Plan(rule=gc.RULE_CHECKS, count=2))
        self.assertEqual(self.tested, [a, c, self.w.id])
        self.assertEqual([(t.candidate.channel_id, t.outcome, t.ran_on) for t in p.turns],
                         [(a, gc.OUTCOME_PASSED, None), (self.w.id, gc.OUTCOME_PASSED, None)])
        self.assertEqual(p.checked(), 2, 'the first try takes no place under the ceiling')

    def test_a_failure_that_is_the_streams_is_not_tried_again(self):
        a, _b, c = self.ids
        self._copies()
        self.rows[c] = ('FAILED', SCOPE_STREAM)
        p = self.walk(gc.Plan(rule=gc.RULE_CHECKS, count=2))
        self.assertEqual(self.tested, [a, c])
        self.assertEqual([t.outcome for t in p.turns], [gc.OUTCOME_PASSED, gc.OUTCOME_FAILED])
        self.assertIn('"Weather on two" (harbor-two) failed', gc._turn_words(p.turns[1], p))

    def test_an_account_already_counted_leaves_the_next_check_to_another(self):
        """An earlier pass found enough working channels, all on account one. Only an account is
        missing, so account one, which is asked first and could check either, checks neither."""
        _a, _b, c = self.ids
        news, weather = self._copies()
        weather.copies = (gc.Copy(c, 'Weather on two', weather.copies[0].account_id, 'harbor-two'),)
        plan = gc.Plan(rule=gc.RULE_ACCOUNTS, count=2, accounts=2, max_checks=5, prior_working=2,
                       prior_accounts=frozenset({news.account_id}))
        asked, ask = threading.Event(), channel_tester._GameQueue.next_for

        def one_first(queue, account_id):
            if account_id != news.account_id:
                asked.wait(10)
                return ask(queue, account_id)
            try:
                return ask(queue, account_id)
            finally:
                asked.set()
        with mock.patch.object(channel_tester._GameQueue, 'next_for', one_first):
            p = self.walk(plan)
        self.assertEqual(self.tested, [c])
        self.assertEqual(p.stop, gc.STOP_ENOUGH)

    def test_a_counted_account_checks_when_no_other_can(self):
        """Nothing is left on another account: the pass goes on as it did, to its end."""
        a = self.ids[0]
        news, _weather = self._copies()
        self.cands = gc.CandidateList([news])
        p = self.walk(gc.Plan(rule=gc.RULE_ACCOUNTS, count=2, accounts=2, max_checks=5, prior_working=2,
                              prior_accounts=frozenset({news.account_id})))
        self.assertEqual((self.tested, p.stop), ([a], gc.STOP_END))

    def test_a_counted_account_checks_the_channel_another_is_held_behind(self):
        """Account two's only channel is the same stream as account one's, so it cannot start
        until account one's check is over: account one must not wait for it."""
        a, b, _c = self.ids
        self.cands.pop()
        self.rows[a] = ('FAILED', SCOPE_ACCOUNT)
        p = self.walk(gc.Plan(rule=gc.RULE_ACCOUNTS, count=2, accounts=2, max_checks=5, prior_working=2,
                              prior_accounts=frozenset({self.cands[0].account_id})))
        self.assertEqual((self.tested, p.stop), ([a, b], gc.STOP_ENOUGH))

    def test_a_channels_second_test_is_its_own_accounts_while_that_can_be_used(self):
        _news, weather = self._copies(gc.Copy(99, 'Weather on three', 3, 'harbor-three'))
        q = channel_tester._GameQueue(self.t.app, self.cands, gc.Plan(rule=gc.RULE_CHECKS, count=2), gc.Pass(),
                                      None, {}, None, None, None, None)
        copy = weather.copies[0]
        self.assertTrue(q._goes_back(weather, copy, gc.Turn(weather, gc.OUTCOME_FAILED, ran_on=copy)))
        self.assertEqual([r.channel_id for r in q._rows(weather)], [self.w.id])
        q._refused.add(weather.account_id)
        self.assertEqual([r.channel_id for r in q._rows(weather)], [99], 'then another that carries it')

    def test_an_account_whose_worker_had_ended_is_started_for_the_channel_that_came_back(self):
        """Account one had nothing left while account two had its only channel. The channel is
        account one's from then on: a third account that carries it is free and is not asked."""
        from app.stream_tests import standing as real
        _a, _b, c = self.ids
        three = seed.make_account(name='harbor-three')
        third = seed.make_channel(three, name='Weather on three')
        db.session.commit()
        _news, weather = self._copies(gc.Copy(third.id, third.name, three.id, 'harbor-three'))
        self.cands = gc.CandidateList([weather])
        self.rows[c] = self.rows[third.id] = ('FAILED', SCOPE_ACCOUNT)
        started = threading.Event()

        def standing(names, *a, **kw):
            if weather.account_id in names and not started.is_set():
                self.assertTrue(started.wait(WAIT))
            return real(names, *a, **kw)

        def fake(app, channel_id, **kw):
            started.set()
            return self._fake(app, channel_id, **kw)

        with mock.patch.object(stream_tests, 'standing', standing), \
                mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake):
            p = channel_tester._game_check_walk(self.t.app, self.cands, gc.Plan(rule=gc.RULE_CHECKS, count=1),
                                                0, None, {})
        self.assertIn(self.tested[0], (c, third.id))
        self.assertEqual(self.tested[1:], [self.w.id])
        self.assertEqual([(t.candidate.channel_id, t.outcome) for t in p.turns], [(self.w.id, gc.OUTCOME_PASSED)])

    def test_an_account_that_refuses_leaves_the_channel_to_the_others(self):
        a, _b, c = self.ids
        self._copies()

        def fake(app, channel_id, **kw):
            if channel_id == a:
                with self.gate.turn():
                    return None
            return self._fake(app, channel_id, **kw)

        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake):
            p = channel_tester._game_check_walk(self.t.app, self.cands, gc.Plan(rule=gc.RULE_CHECKS, count=2),
                                                0, None, {})
        self.assertEqual(self.tested, [c])
        by = {t.candidate.channel_id: t for t in p.turns}
        self.assertEqual((by[a].outcome, by[self.w.id].outcome), (gc.OUTCOME_REFUSED, gc.OUTCOME_PASSED))
        self.assertEqual(p.working_accounts(), {self.cands[1].copies[0].account_id})

    def test_one_more_account_is_asked_and_no_third(self):
        """The channel's own account is blocked: another that carries it gives the second answer,
        and with its own account free no third account is ever opened."""
        three, four = (seed.make_account(name=f'harbor-{n}') for n in ('three', 'four'))
        rows = [seed.make_channel(acct, name=f'Weather on {acct.name}') for acct in (three, four)]
        db.session.commit()
        more = tuple(gc.Copy(r.id, r.name, r.account_id, r.name) for r in rows)
        both = self.cands
        for own in (False, True):
            with self.subTest(own=own):
                self.tested.clear()
                self.cands = both
                _news, weather = self._copies(*more)
                weather.own = own
                self.cands = gc.CandidateList([weather])
                everyone = {r.channel_id for r in weather.carriers()}
                for cid in everyone:
                    self.rows[cid] = ('FAILED', SCOPE_ACCOUNT)
                p = self.walk(gc.Plan(rule=gc.RULE_WORKING, count=1, max_checks=5))
                self.assertLessEqual(len(self.tested), 2)
                if own:
                    self.assertEqual(self.tested[-1], self.w.id, 'its own account answers last')
                else:
                    self.assertEqual(len(set(self.tested)), 2)
                self.assertEqual([t.outcome for t in p.turns], [gc.OUTCOME_FAILED])

    def test_a_check_that_answered_nothing_is_kept_when_the_pass_ends_on_an_error(self):
        a, _b, c = self.ids
        self._copies()
        self.rows[c] = ('FAILED', SCOPE_ACCOUNT)

        def fake(app, channel_id, **kw):
            if channel_id == self.w.id:
                raise RuntimeError('boom')
            return self._fake(app, channel_id, **kw)

        kept = []
        real = channel_tester._GameQueue.end

        def end(queue):
            try:
                real(queue)
            finally:
                kept.extend(queue.p.turns)
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake), \
                mock.patch.object(channel_tester._GameQueue, 'end', end), self.assertRaises(RuntimeError):
            channel_tester._game_check_walk(self.t.app, self.cands, gc.Plan(rule=gc.RULE_CHECKS, count=2),
                                            0, None, {})
        self.assertEqual([t.tested.channel_id for t in kept], [a, c])

    def test_a_copys_failure_is_kept_when_its_own_account_cannot_answer(self):
        a, _b, c = self.ids
        self._copies()
        self.rows[c] = ('FAILED', SCOPE_ACCOUNT)

        def fake(app, channel_id, **kw):
            if channel_id == self.w.id:
                return None
            return self._fake(app, channel_id, **kw)

        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake):
            p = channel_tester._game_check_walk(self.t.app, self.cands, gc.Plan(rule=gc.RULE_CHECKS, count=2),
                                                0, None, {})
        self.assertEqual(self.tested, [a, c])
        self.assertEqual([(t.outcome, t.tested.channel_id) for t in p.turns],
                         [(gc.OUTCOME_PASSED, a), (gc.OUTCOME_FAILED, c)])

    def test_no_check_starts_once_the_connection_must_be_left_free(self):
        a, _b, c = self.ids
        late = []

        def fake(app, channel_id, **kw):
            out = self._fake(app, channel_id, **kw)
            late.append(True)
            return out

        self.rows[a] = ('FAILED', SCOPE_ACCOUNT)
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake):
            p = channel_tester._game_check_walk(self.t.app, self.cands, gc.Plan(rule=gc.RULE_CHECKS, count=3),
                                                0, None, {}, out_of_time=lambda: bool(late))
        # The two in flight when time ran out finished and are kept; the third never began.
        self.assertEqual(self.tested, [a, c])
        self.assertEqual(p.stop, gc.STOP_TIME)
        self.assertEqual(p.checked(), 2)


class SampleTests(unittest.TestCase):
    """An account's stream check (run_channel_sample) on the same workers."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(self._reset_tester)
        acct = seed.make_account(name='harbor-one')
        self.account_id = acct.id
        self.ids = [seed.make_channel(acct, name=f'Channel {i}').id for i in range(3)]
        db.session.commit()
        self.clock = FakeTime()
        self.ran = []
        self.fail_on = None
        for patcher in (
                mock.patch.object(channel_tester, 'AccountWorkers', self.clock.workers),
                mock.patch.object(channel_tester, 'run_channel_test_signals', side_effect=self._fake),
                mock.patch.object(channel_tester, '_settle_group_formats')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _reset_tester(self):
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()

    def _fake(self, app, channel_id, **kw):
        self.ran.append((channel_id, self.clock.now))
        if channel_id == self.fail_on:
            raise RuntimeError('boom')
        return channel_tester.TestRun(1000 + channel_id, channel_tester.TestSignals())

    def sample(self, wait=20, stop_after=None):
        return channel_tester.run_channel_sample(
            self.t.app, self.account_id, self.ids, channel_tester.global_test_settings({}), wait,
            stop_after=stop_after)

    def test_the_channels_are_tested_in_order_with_the_wait_between_them(self):
        results, busy = self.sample(wait=20)
        self.assertIsNone(busy)
        self.assertEqual([r['channel_id'] for r in results], self.ids)
        self.assertEqual(self.ran, [(self.ids[0], 0.0), (self.ids[1], 20.0), (self.ids[2], 40.0)])
        self.assertEqual(self.clock.now, 40.0, 'no wait after the last channel')
        self.assertFalse(channel_tester.is_running())

    def test_the_page_sees_the_wait(self):
        seen = []
        self.clock.on_sleep = lambda: seen.append(channel_tester.get_status())
        self.sample(wait=20)
        self.assertTrue(seen)
        self.assertTrue(all(s['current_phase'] == 'waiting' and s['wait_duration_seconds'] == 20.0
                            and s['wait_started_at'] for s in seen))
        self.assertEqual({a['state'] for s in seen for a in s['accounts']}, {test_workers.STATE_RESTING})

    def test_the_answer_being_in_ends_it_without_another_wait(self):
        results, _busy = self.sample(wait=20, stop_after=lambda result: len(self.ran) == 2)
        self.assertEqual([r['channel_id'] for r in results], self.ids[:2])
        self.assertEqual(self.clock.now, 20.0)

    def test_stop_ends_it(self):
        def stop(_result):
            channel_tester.request_stop()
            return False
        results, _busy = self.sample(wait=20, stop_after=stop)
        self.assertEqual(len(results), 1)
        self.assertEqual(self.clock.slept, [])
        self.assertIn('Stream check stopped by user after 1 channels',
                      [e['msg'] for e in channel_tester.get_status()['logs']])

    def test_a_test_that_raises_reaches_the_caller_and_frees_the_tester(self):
        self.fail_on = self.ids[1]
        with self.assertRaises(RuntimeError):
            self.sample(wait=20)
        self.assertEqual([c for c, _at in self.ran], self.ids[:2])
        self.assertFalse(channel_tester.is_running())


class WorkerTests(unittest.TestCase):
    """What the game check needed of AccountWorkers itself."""

    def test_a_wake_between_the_answer_and_the_pause_is_not_slept_through(self):
        answers = []

        class Source:
            def has_more(self, _account):
                return len(answers) < 2

            def next_for(self, _account):
                if answers:
                    answers.append(True)
                    return None
                answers.append(True)
                workers.wake()      # what changed while this answer was being worked out
                return test_workers.Wait('', 3600)

        workers = test_workers.AccountWorkers(Source(), 0, lambda: False)
        thread = threading.Thread(target=workers.run, args=([(1, 'one')],), daemon=True)
        thread.start()
        thread.join(WAIT)
        self.assertFalse(thread.is_alive(), 'the worker slept through a wake')

    def test_a_rest_ends_when_nothing_is_left_for_the_account(self):
        clock = FakeTime()
        asked = []

        class Source:
            def has_more(self, _account):
                asked.append(True)
                return len(asked) <= 2      # before its one turn, and once after it

            def next_for(self, _account):
                return lambda: True

        test_workers.AccountWorkers(Source(), 30, lambda: False, clock=clock.clock,
                                    sleep=clock.sleep).run([(1, 'one')])
        self.assertEqual(clock.slept, [], 'a run that is over does not wait a rest out')

    def test_parked_counts_the_workers_nothing_will_move(self):
        inside = threading.Event()
        go = threading.Event()

        class Source:
            done = False

            def has_more(self, _account):
                return not self.done

            def next_for(self, account):
                if account == 2:
                    return None if self.done else test_workers.Wait('', 3600)

                def turn():
                    inside.set()
                    go.wait(WAIT)
                    self.done = True
                    return False
                return turn

        workers = test_workers.AccountWorkers(Source(), 0, lambda: False)
        thread = threading.Thread(target=workers.run, args=([(1, 'one'), (2, 'two')],), daemon=True)
        thread.start()
        self.assertTrue(inside.wait(WAIT))
        deadline = threading.Event()
        for _ in range(WAIT * 100):
            if workers.parked() == (1, 2):
                break
            deadline.wait(0.01)
        self.assertEqual(workers.parked(), (1, 2), 'account two is paused, account one is in its turn')
        go.set()
        workers.wake()
        thread.join(WAIT)
        self.assertFalse(thread.is_alive())
        self.assertEqual(workers.parked(), (2, 2), 'both have ended')


if __name__ == '__main__':
    unittest.main()
