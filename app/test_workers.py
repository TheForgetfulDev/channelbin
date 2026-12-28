"""One worker per IPTV account: how a run of channel tests uses every account at once
(dev/changelog/2419).

An IPTV provider's limit is one connection per account, not one in total, so each account can
run a test of its own at the same moment. This module is the part of that which is the same
whatever is being tested: a worker per account that asks its run for the next thing to do on
that account, does it, and rests before the account's next test. It answers three questions
and nothing else: which accounts have a worker, whether an account has rested, and who is
doing what right now (status()).

What to test, and whether an account can take a test at all, are the run's own to answer (its
`source`); whether a test may connect is still connection_limits.try_acquire() inside the test.

    source.has_more(account_id) -> bool
        Whether anything is left that this account could do. False ends the worker without a
        rest; ensure() starts one again if work for the account turns up later.
    source.next_for(account_id) -> a callable, a Wait, or None
        Asked once the account has rested. A callable is the turn: it is called with no
        arguments on the worker's thread, and the account rests afterward unless it returns
        False (the turn's own call: one that tried nothing and has more to do at once). A
        Wait is "nothing right now, ask again".
        None is "nothing", the same as has_more() False.

Both are called with no lock of this module's held, so they may read the database and take
the run's own locks. This module's lock is a leaf: nothing of the run's is called while it is
held (the one call made under it is starting a worker's thread, so that join() can never see
a thread that is listed and not yet started).

One worker is one account's turns in order, so an account never runs two at once. The first
account's worker runs on the thread that called run(), so a run on one account has no extra
thread and behaves exactly as a plain loop would.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import NamedTuple, Optional

from .fmt_utils import iso_or_none

log = logging.getLogger(__name__)

#: What a worker is doing, as status() names it.
STATE_IDLE = 'idle'            # between turns, for an instant
STATE_TESTING = 'testing'      # inside a turn
STATE_RESTING = 'resting'      # its account's rest after a turn
STATE_WAITING = 'waiting'      # its run had nothing for it right now (`why` says what)
STATE_DONE = 'done'            # nothing left for its account
STATES = (STATE_IDLE, STATE_TESTING, STATE_RESTING, STATE_WAITING, STATE_DONE)


class Wait(NamedTuple):
    """next_for()'s "nothing for this account right now": `why` in words for the page (the
    end of a sentence, as stream_tests.standing() gives it), and how long before asking
    again."""
    why: str = ''
    seconds: float = 1.0


class _Worker:
    """One account's entry. Guarded by AccountWorkers._cond."""

    def __init__(self, account_id, name):
        self.account_id = account_id
        self.name = name
        self.alive = False
        # Which thread's run of _work() the entry belongs to: a fresh object per claim. A
        # thread that is ending and one ensure() started in its place can overlap for a
        # moment, and only the owner may write the entry.
        self.owner = None
        self.state = STATE_IDLE
        self.why = ''
        self.rested_at = 0.0                       # monotonic: when its next turn may start
        self.rest_started_at: Optional[datetime] = None
        self.rest_seconds: Optional[float] = None


class AccountWorkers:
    """The workers of one run. `rest_seconds` is how long an account rests after a turn;
    `stop_requested()` is asked at every turn and about once a second through a rest.

    The hooks are all optional and all called on a worker's thread with no lock held:
    `on_change()` after any worker's state moved, `on_rest(account_id, seconds)` as a rest
    begins, and `on_error(account_id, exc, fatal)` when a turn raised (the worker carries on)
    or the source did (`fatal`: that account's worker is gone for the rest of the run).
    `clock` and `sleep` are time.monotonic and time.sleep, named so a test can stand in for
    them."""

    def __init__(self, source, rest_seconds: float, stop_requested, on_change=None,
                 on_rest=None, on_error=None, clock=time.monotonic, sleep=time.sleep):
        self._source = source
        self._rest = max(0.0, float(rest_seconds or 0))
        self._stop = stop_requested
        self._on_change = on_change
        self._on_rest = on_rest
        self._on_error = on_error
        self._clock = clock
        self._sleep = sleep
        self._cond = threading.Condition(threading.Lock())
        self._workers: dict = {}
        self._threads: list = []

    # ── starting and ending ──────────────────────────────────────────────────

    def run(self, accounts) -> None:
        """Work `accounts` ([(id, name)]) until every worker has ended, including any that
        ensure() started along the way. The first account's worker runs on this thread."""
        accounts = list(accounts)
        try:
            for account_id, name in accounts[1:]:
                self.ensure(account_id, name)
            if accounts:
                first_id, first_name = accounts[0]
                token = self._claim(first_id, first_name)
                if token is not None:
                    self._work(first_id, token)
        finally:
            # Whatever happened on this thread, no worker outlives the run.
            self.join()

    def ensure(self, account_id, name: str = '') -> None:
        """Make sure `account_id` has a worker: start one when it has none running. Called by
        a run that has just put work aside for an account (a stream's second test), whose
        worker may have ended, or which had none because the check lists no row on it."""
        token = self._claim(account_id, name)
        if token is None:
            return
        thread = threading.Thread(target=self._work, args=(account_id, token), daemon=True,
                                  name=f'test-worker-{account_id}')
        with self._cond:
            self._threads.append(thread)
            thread.start()

    def _claim(self, account_id, name):
        """Mark the account's worker as running and return the token that owns its entry,
        or None when one is already running."""
        with self._cond:
            worker = self._workers.get(account_id)
            if worker is None:
                worker = self._workers[account_id] = _Worker(account_id, name)
            if worker.alive:
                return None
            worker.alive = True
            worker.owner = object()
            return worker.owner

    def _retire(self, worker, token, done: bool = False) -> bool:
        """End `token`'s hold on the entry, if it still has it: from here ensure() starts a
        new worker for the account. `done` also marks the entry STATE_DONE. False, and
        nothing written, when another thread has taken the entry over meanwhile."""
        with self._cond:
            if worker.owner is not token:
                return False
            worker.alive = False
            if done:
                worker.state = STATE_DONE
                worker.why = ''
                worker.rest_started_at = None
                worker.rest_seconds = None
            return True

    def join(self) -> None:
        """Wait for every worker thread, the ones started while waiting included: a worker can
        only be started by another that is still running, so when none is, none will be."""
        while True:
            with self._cond:
                running = [t for t in self._threads if t.is_alive()]
            if not running:
                return
            for thread in running:
                thread.join()

    def wake(self) -> None:
        """Something changed that a waiting worker may care about: ask again now."""
        with self._cond:
            self._cond.notify_all()

    # ── what the pages read ──────────────────────────────────────────────────

    def status(self) -> list:
        """One dict per account that has had a worker, in the order they were first seen:
        'account_id', 'account_name', 'state' (STATE_*), 'why' (a waiting worker's reason),
        and for a resting one 'rest_started_at' (ISO, UTC) and 'rest_seconds'."""
        with self._cond:
            return [{
                'account_id': w.account_id,
                'account_name': w.name,
                'state': w.state,
                'why': w.why,
                'rest_started_at': iso_or_none(w.rest_started_at),
                'rest_seconds': w.rest_seconds,
            } for w in self._workers.values()]

    def phase(self) -> tuple:
        """(whether any account is inside a turn, the rest that ends first as (account id,
        when it began (UTC), its seconds) or None): what a run that shows one phase shows."""
        with self._cond:
            workers = list(self._workers.values())
            testing = any(w.state == STATE_TESTING for w in workers)
            resting = [w for w in workers if w.state == STATE_RESTING]
            if not resting:
                return testing, None
            first = min(resting, key=lambda w: w.rested_at)
            return testing, (first.account_id, first.rest_started_at, first.rest_seconds)

    # ── one worker ───────────────────────────────────────────────────────────

    def _set(self, worker, state, why='', rest_started_at=None, rest_seconds=None):
        with self._cond:
            worker.state = state
            worker.why = why
            worker.rest_started_at = rest_started_at
            worker.rest_seconds = rest_seconds
        if self._on_change is not None:
            self._on_change()

    def pause(self, seconds: float) -> None:
        """Wait up to `seconds`, or until wake()."""
        with self._cond:
            self._cond.wait(timeout=max(0.0, seconds))

    def _rest_out(self, worker) -> bool:
        """Wait until the account has rested. False when the run was stopped meanwhile."""
        left = worker.rested_at - self._clock()
        if left > 0:
            self._set(worker, STATE_RESTING, rest_started_at=datetime.utcnow(),
                      rest_seconds=left)
            if self._on_rest is not None:
                self._on_rest(worker.account_id, left)
        while True:
            if self._stop():
                return False
            left = worker.rested_at - self._clock()
            if left <= 0:
                return True
            # In slices, since a stop has no way to wake a rest by itself.
            self._sleep(min(1.0, left))

    def _work(self, account_id, token) -> None:
        worker = self._workers[account_id]
        try:
            while True:
                self._turns(worker)
                # Ending is two steps so work put aside for this account in between is not
                # lost: give the entry up first (from here ensure() starts a new worker),
                # then look once more and carry on when something arrived just before that.
                self._retire(worker, token)
                if self._stop() or not self._source.has_more(account_id):
                    return
                token = self._claim(account_id, worker.name)
                if token is None:
                    return      # ensure() got there first: that worker has it
        except Exception as exc:    # the source raised: this account's worker is gone
            self._report(account_id, exc, fatal=True)
        finally:
            if self._retire(worker, token, done=True) and self._on_change is not None:
                self._on_change()
            self.wake()

    def _turns(self, worker) -> None:
        account_id = worker.account_id
        while not self._stop() and self._source.has_more(account_id):
            if not self._rest_out(worker):
                return
            turn = self._source.next_for(account_id)
            if turn is None:
                return
            if isinstance(turn, Wait):
                self._set(worker, STATE_WAITING, why=turn.why)
                self.pause(turn.seconds)
                continue
            self._set(worker, STATE_TESTING)
            rest = True
            try:
                rest = turn() is not False
            except Exception as exc:    # one turn failing must not end the account's others
                self._report(account_id, exc, fatal=False)
            if rest:
                worker.rested_at = self._clock() + self._rest
            self._set(worker, STATE_IDLE)
            self.wake()

    def _report(self, account_id, exc, fatal: bool) -> None:
        if self._on_error is not None:
            self._on_error(account_id, exc, fatal)
        else:
            log.error('Test worker for account %s failed', account_id, exc_info=exc)
