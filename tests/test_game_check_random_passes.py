"""A game check's queue over many small random passes (dev/changelog/2439).

channel_tester._GameQueue hands a game's channels to the accounts that carry them, several at
once, with refusals, held seats, deleted channels and second tests in between. Which account is
quicker changes what happens, and the two ways a pass once hung forever needed four accounts and
a refusal at the right moment. So this runs the real queue and the real workers over made-up
passes and asks what has to hold whatever the order: the pass ends, no channel is lost or has two
turns, no row is opened twice, and the counts are right. The tests themselves are stand-ins that
take a few milliseconds; no database.

A failure names its seed. Which thread is quicker is not part of the seed, so run that seed
several times. A longer run takes GAME_CHECK_PASSES, and GAME_CHECK_FIRST for the seed it starts at.

  python3 -m unittest tests.test_game_check_random_passes
"""
import collections
import contextlib
import os
import random
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_tester, game_check as gc, stream_tests  # noqa: E402

PASSES = int(os.environ.get('GAME_CHECK_PASSES', 240))
FIRST = int(os.environ.get('GAME_CHECK_FIRST', 0))
STUCK = 20      # seconds before a pass that takes milliseconds is called stuck


class _App:
    def app_context(self):
        return contextlib.nullcontext()


class _Made:
    """One made-up pass: its candidates, its plan, and what each row's test comes to."""

    def __init__(self, seed):
        self.rnd = rnd = random.Random(seed)
        accounts = list(range(1, rnd.randint(1, 4) + 1))
        self.account_of, self.cands = {}, gc.CandidateList()
        for k in range(rnd.randint(1, 7)):
            key = rnd.choice([100 + k, 100 + k, 100 + k, 100 + max(0, k - 1)])
            used = {r.account_id for c in self.cands if c.stream_key == key for r in c.carriers()}
            free = [a for a in accounts if a not in used]
            if not free:
                continue
            mine = rnd.choice(free)
            own = self._row(mine)
            copies = tuple(gc.Copy(self._row(a), 'copy', a, f'account {a}')
                           for a in free if a != mine and rnd.random() < .6)
            self.cands.append(gc.Candidate(own, 'channel', mine, f'account {mine}', stream_key=key, copies=copies,
                                           recent_pass=rnd.random() < .1, own=not copies or rnd.random() < .85))
        self.refuses = {a for a in accounts if rnd.random() < .2}
        self.verdict = {i: rnd.choice(['works', 'works', 'stream', 'account', 'account', 'cut', 'gone'])
                        for i in self.account_of}
        n = rnd.randint(1, len(self.cands))
        rule, count = rnd.choice(gc.RULES), rnd.randint(1, n)
        self.plan = (gc.Plan(rule, n) if rule == gc.RULE_CHECKS else gc.Plan(rule, count, max_checks=n)
                     if rule == gc.RULE_WORKING
                     else gc.Plan(rule, count, accounts=rnd.randint(1, count), max_checks=n,
                                  prior_working=rnd.randint(0, 2),
                                  prior_accounts=frozenset(rnd.sample(accounts, rnd.randint(0, 1)))))
        self.wait = rnd.choice([0, .004])
        self.opened, self.lock = [], threading.Lock()

    def _row(self, account_id):
        self.account_of[len(self.account_of) + 1] = account_id
        return len(self.account_of)

    def answers(self, row):
        """Whether a test of `row` can run at all."""
        return row.account_id not in self.refuses and self.verdict[row.channel_id] != 'gone'

    def test(self, _app, channel_id, settings=None, on_test_held=None):
        time.sleep(self.rnd.random() * .003)
        if on_test_held is not None and self.rnd.random() < .1:
            on_test_held()
            return None
        if self.account_of[channel_id] in self.refuses or self.verdict[channel_id] == 'gone':
            return None
        with self.lock:
            self.opened.append(channel_id)
        return channel_id

    def turn(self, _app, cand, test_id, _rec, _cfg, _event, ran_on=None):
        v = self.verdict[test_id]
        outcome = {'works': gc.OUTCOME_PASSED, 'cut': gc.OUTCOME_CANCELLED}.get(v, gc.OUTCOME_FAILED)
        return gc.Turn(cand, outcome, '', test_id, stream_fact=v in ('works', 'stream'), ran_on=ran_on)

    def why(self, _app, row):
        return 'busy' if row.account_id in self.refuses else channel_tester._CHANNEL_GONE

    def run(self):
        """The Pass, None when it never ended, or the error it raised."""
        out = {}

        def go():
            try:
                out['pass'] = channel_tester._game_check_walk(_App(), self.cands, self.plan, self.wait, None, {})
            except Exception as exc:
                out['pass'] = exc
        t = threading.Thread(target=go, daemon=True)
        t.start()
        t.join(STUCK)
        return out.get('pass')


class RandomPassTests(unittest.TestCase):

    def setUp(self):
        self.addCleanup(self._reset)
        for target, name, new in (
                (stream_tests, 'standing', lambda names, *a, **k: {i: (stream_tests.STAND_FREE, '') for i in names}),
                (stream_tests, 'refused_words', lambda _account: 'busy'),
                (channel_tester.AccountWorkers, 'pause', lambda _self, _seconds: time.sleep(.001))):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def _reset(self):
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()

    def test_every_pass_ends_with_each_channel_answered_once(self):
        for seed in range(FIRST, FIRST + PASSES):
            with self.subTest(seed=seed):
                self._reset()
                made = _Made(seed)
                with mock.patch.object(channel_tester, 'run_channel_test', made.test), \
                        mock.patch.object(channel_tester, '_game_check_turn', made.turn), \
                        mock.patch.object(channel_tester, '_refusal_words', made.why):
                    p = made.run()
                if p is None:
                    self.fail('the pass never ended')     # its thread is a daemon
                self.assertIsInstance(p, gc.Pass, p)
                self.assertEqual(len(made.opened), len(set(made.opened)), 'a row was opened twice')
                turns = collections.Counter(t.candidate.channel_id for t in p.turns)
                self.assertEqual([c for c, n in turns.items() if n > 1], [], 'a channel has two turns')
                self.assertLessEqual(p.checked(), made.plan.ceiling)
                self.assertEqual(channel_tester._state.completed_channels, p.checked(), 'the progress shown')
                if p.stop == gc.STOP_END:
                    lost = [c.channel_id for c in made.cands if c.channel_id not in turns
                            and any(made.answers(r) for r in c.carriers())]
                    self.assertEqual(lost, [], 'a channel an account could test was left out')


if __name__ == '__main__':
    unittest.main()
