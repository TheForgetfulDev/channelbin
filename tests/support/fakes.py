"""Process stand-ins shared by the conversion and join supervisor tests.

FakePopen stands in for a supervised ffmpeg. alive_ticks=None means it never exits on its
own; otherwise poll() answers None for that many calls, then the returncode. Signals are
recorded rather than swallowed, for two reasons the two former copies each gave: a fake
that cannot take a signal is not a faithful one, since terminate_or_kill() continues a
possibly-suspended child before every teardown (dev/changelog/952); and SIGSTOP/SIGCONT are
how a conversion yields without dying, so a fake that accepted SIGSTOP silently would let
a suspension that never happened look exactly like one that did.

One copy, here, where tests/test_conversion_monitor.py and tests/test_conversion_collision.py
each used to spell it (dev/changelog/1246).
"""
import contextlib
import errno
import itertools
import os
import signal
import threading
import time
from unittest import mock


class FakeTestFfmpeg:
    """Stands in for the ffmpeg a channel test opens: it stays connected and sends nothing,
    until it is stopped. `signalled` says whether anything terminated or killed it, which is
    how a test tells a preempted test from one left alone. Shared by the tester's
    per-account tests (dev/changelog/2418, 2419); FakePopen above is the supervised
    conversion's and has no stderr pipe for the tester to hand its reader."""

    def __init__(self):
        self.stderr = None
        self._returncode = None
        self.signalled = False

    def send_signal(self, sig):
        pass

    def poll(self):
        return self._returncode

    def terminate(self):
        self.signalled = True
        self._returncode = -15

    def kill(self):
        self.signalled = True
        self._returncode = -9

    def wait(self, timeout=None):
        self._returncode = self._returncode if self._returncode is not None else 0
        return self._returncode


@contextlib.contextmanager
def own_app_context(app):
    """An app context for the block when this thread has none, for a stand-in that a test
    patches over a call the code makes both on the test's own thread (inside the context
    make_test_app() users push) and on a worker thread (which has none). A nested context on
    the test's thread would be a second session beside the one holding its rows."""
    from flask import has_app_context
    if has_app_context():
        yield
        return
    with app.app_context():
        yield


class FakeTime:
    """A clock only sleep() moves, so a rest takes no real time and its length can be read.
    `workers` stands in for channel_tester.AccountWorkers to put a run on it, one that hands
    out its channels one at a time (_PickedInOrder)."""

    def __init__(self):
        self.now = 0.0
        self.slept = []
        self._lock = threading.Lock()
        self.on_sleep = None
        # Off for a test whose own stand-ins must all be reached at the same moment.
        self.in_order = True

    def clock(self):
        return self.now

    def sleep(self, seconds):
        if self.on_sleep is not None:
            self.on_sleep()
        with self._lock:
            self.now += seconds
            self.slept.append(seconds)

    def workers(self, *args, **kw):
        from app import test_workers
        source, *rest = args
        if self.in_order:
            source = _PickedInOrder(source)
        return test_workers.AccountWorkers(source, *rest, clock=self.clock, sleep=self.sleep, **kw)


class _PickedInOrder:
    """A run's source whose next pick waits until the last one has reached its stand-in test
    (TurnsInOrder.turn()) or ended. A run picks its channels in order, but each on its own
    thread, so on a busy machine the second could get to its stand-in before the first."""
    _mine = threading.local()

    def __init__(self, source, timeout: float = 20.0):
        self._source = source
        self._picking = threading.Lock()
        self._timeout = timeout

    def has_more(self, account_id):
        return self._source.has_more(account_id)

    def next_for(self, account_id):
        if not self._picking.acquire(timeout=self._timeout):
            raise AssertionError('the last channel picked never reached its stand-in test')
        self._mine.held = self._picking
        turn = None
        try:
            turn = self._source.next_for(account_id)
        finally:
            if not callable(turn):
                self.reached()
        if not callable(turn):
            return turn

        def run():
            try:
                return turn()
            finally:
                self.reached()
        return run

    @classmethod
    def reached(cls) -> None:
        """This thread's pick got to its stand-in, or came to nothing: the next may be made."""
        held, cls._mine.held = getattr(cls._mine, 'held', None), None
        if held is not None:
            held.release()


class TurnsInOrder:
    """Lines up the stand-in tests of a run that tests on several accounts at once, so what
    the run comes to never depends on which thread was quicker. A stand-in wraps its body in
    `with gate.turn():`; the body runs only once every other worker of the run is inside a
    stand-in too or parked (test_workers.AccountWorkers.parked()), and the stand-ins end in
    the order they began. That is a run whose tests all take the same time. Outside such a
    run (no workers) a turn passes straight through."""

    def __init__(self, timeout: float = 20.0):
        self._lock = threading.Lock()
        self._inside: list = []
        self._seq = itertools.count()
        self._timeout = timeout

    @contextlib.contextmanager
    def turn(self):
        import app.channel_tester as channel_tester
        with channel_tester._lock:
            workers = channel_tester._state.workers
        if workers is None:
            yield
            return
        with self._lock:
            n = next(self._seq)
            self._inside.append(n)
        _PickedInOrder.reached()
        try:
            deadline = time.monotonic() + self._timeout
            while True:
                parked, total = workers.parked()
                with self._lock:
                    ready = self._inside[0] == n and parked + len(self._inside) >= total
                if ready:
                    break
                if time.monotonic() > deadline:
                    raise AssertionError(
                        f'the run never settled: {parked} of {total} workers parked, '
                        f'{len(self._inside)} inside a test')
                time.sleep(0.001)
            yield
        finally:
            with self._lock:
                self._inside.remove(n)


def patched_run_start():
    """Patch routes/channel_tests.py::_start_job_run for a route test that must not start a
    real run. The route claims the tester before it calls it (channel_tester.claim_for_job(),
    dev/changelog/1900), so the stand-in gives the claim back the way a run's own end would;
    a bare mock would leave the tester held and every later test of the module waiting on it.
    A context manager yielding the mock, whose calls say what would have started."""
    import app.channel_tester as channel_tester
    return mock.patch('app.routes.channel_tests._start_job_run',
                      side_effect=lambda *a, **k: channel_tester._end_run())


def fake_http_response(content_type='image/png', body=b'\x89PNG-fake-bytes', status=200):
    """What `requests.get(..., stream=True)` hands back, for a test that patches it: a context
    manager (MagicMock, so `with requests.get(...) as resp:` works and its close is countable
    through __exit__), headers, raise_for_status and iter_content. Shared by the logo cache's
    tests and the IPTV output's logo route tests, which both go through
    app/logo_cache.py::download_logo."""
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    resp.headers = {'Content-Type': content_type}
    resp.raise_for_status = mock.Mock()
    if status >= 400:
        resp.raise_for_status.side_effect = Exception(f'HTTP {status}')
    resp.iter_content = lambda chunk_size=65536: [body]
    return resp


def stale_stat(paths):
    """os.stat that answers ESTALE for `paths` and delegates everything else - how a
    storage test makes a directory under its own tmpdir behave like a dead network
    mount, which no clean checkout can provoke. Patching os.stat globally without the
    delegation takes the interpreter down with it."""
    real = os.stat
    paths = {str(p) for p in paths}

    def fake(path, *a, **kw):
        if str(path) in paths:
            raise OSError(errno.ESTALE, os.strerror(errno.ESTALE), str(path))
        return real(path, *a, **kw)
    return fake


class FakePopen:
    def __init__(self, *args, alive_ticks=None, returncode=0, **kwargs):
        self._polls = 0
        self._alive_ticks = alive_ticks
        self._rc = returncode
        self.returncode = None
        self.terminated = False
        self.signals = []

    def send_signal(self, sig):
        self.signals.append(sig)

    @property
    def suspended(self):
        stops = [s for s in self.signals if s in (signal.SIGSTOP, signal.SIGCONT)]
        return bool(stops) and stops[-1] == signal.SIGSTOP

    def poll(self):
        self._polls += 1
        if self._alive_ticks is not None and self._polls > self._alive_ticks:
            self.returncode = self._rc
            return self._rc
        return None

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = self._rc

    def kill(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = self._rc

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = self._rc
        return self.returncode
