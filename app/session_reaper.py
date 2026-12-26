"""The thread that looks after live streaming sessions, once (dev/changelog/2365).

The IPTV output's relay (app/output_feed.py) and the live preview (app/preview.py) each hold
sessions that own an ffmpeg and a provider connection, and each needs the same thing watching
them: a daemon thread that is started with the first session, takes a turn every interval,
and ends by itself when nothing is left, with no moment where a session is live and no thread
is. Both modules wrote that thread for themselves, word for word but for one difference that
mattered: the relay's loop outlives a check that raises, and the preview's did not, so one
exception in a preview's check ended its reaper for good and no later preview was ever looked
at again. This is the one copy, with the relay's behavior.

What is NOT shared, on purpose: what a turn does to a session (each module's `_check`), how a
session is started (`_launch`), and how it ends (`_finish`). Those are the two products, and
each module says so at its own copy.
"""
import logging
import threading
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)


class SessionReaper:
    """One module's reaper thread.

    `lock` is the module's own session lock. Start and exit both happen under it: ensure()
    starts a thread only when none is registered, and the loop deregisters itself in the same
    critical section in which it found nothing left, so a session registered under that lock
    either sees this thread about to take another turn or sees none and starts one. Never a
    live session with no reaper.

    `work_locked()` is called under the lock at the top of each turn and returns the sessions
    to check, or None when there is nothing left to look after (the thread then ends). An
    empty list keeps the thread for another turn. `check(session)` runs outside the lock for
    each; `turn()`, when given, runs once after them for whatever else the module tends.
    Any of the three raising is logged and the loop goes on: one session's failure must not
    end the watching of every other, and ensure() replaces a thread that died anyway.

    `interval` is a callable so a test can shorten the module's own constant."""

    def __init__(self, name: str, lock, interval: Callable[[], float],
                 work_locked: Callable[[], Optional[list]], check: Callable,
                 turn: Optional[Callable[[], None]] = None, noun: str = 'Session'):
        self.name = name
        self.lock = lock
        self.interval = interval
        self.work_locked = work_locked
        self.check = check
        self.turn = turn
        self.noun = noun
        self.thread: Optional[threading.Thread] = None

    def ensure(self) -> None:
        """Start the thread unless one is registered. Call after registering a session."""
        with self.lock:
            # A registered thread that is no longer alive died of something the loop does
            # not catch; it is replaced, never trusted to still be watching.
            if self.thread is not None and self.thread.is_alive():
                return
            self.thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
            self.thread.start()

    def wait(self, timeout: float = 5.0) -> bool:
        """Block until the thread has ended (nothing left to look after). True if it has."""
        with self.lock:
            thread = self.thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _loop(self) -> None:
        while True:
            time.sleep(self.interval())
            with self.lock:
                try:
                    live = self.work_locked()
                except Exception:   # noqa: BLE001 - asked again next turn; never an exit
                    log.exception('%s: could not list what to look after', self.name)
                    live = []
                if live is None:
                    self.thread = None
                    return
            for session in live:
                try:
                    self.check(session)
                except Exception:   # noqa: BLE001 - the loop must outlive one session's failure
                    log.exception('%s %s: reaper check failed', self.noun,
                                  getattr(session, 'id', '?'))
            if self.turn is not None:
                try:
                    self.turn()
                except Exception:   # noqa: BLE001 - the loop must outlive one turn's failure
                    log.exception('%s: the reaper\'s own turn failed', self.name)
