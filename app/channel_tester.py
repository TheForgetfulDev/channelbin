"""
Channel quality testing.

Connects to each in-guide channel for a configurable duration, records a short
clip, then extracts resolution/fps/bitrate/drop metrics and a screenshot.

Run state lives in a single module-level RunState instance (_state), protected
by _lock. Only one test run can be active at a time; is_running covers both the
active tests and the wait period between channels. Everything about one test in
flight lives in its own ActiveTest record, kept in RunState.tests by account id
(dev/changelog/2418). Every run tests on every account at once, one worker per account
(app/test_workers.py): a health check (_run_channel_loop, dev/changelog/2419), a game's check
and an account's stream check (_GameQueue, _SampleQueue, dev/changelog/2426). Nothing else in
the app rests an account between tests or decides which account tests next.
"""
import collections
import itertools
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import List, NamedTuple, Optional

from . import admission, check_skip, event_channels
from .account_links import (is_credential_refusal, is_resolution_failure,
                            note_refusal_for_holder, render_held_login,
                            roll_host_for_channel)
from .config import config_default
from .fmt_utils import counted, iso_or_none, plural
from .postprocessor import EtaSmoother
from .proc_utils import GrowthMonitor, terminate_or_kill, wait_for_file_data
from .request_memo import once
from .storage_dirs import SCREENSHOTS, image_dir
from .test_lookup import NO_PICTURE_DETAIL, no_picture
from .test_workers import AccountWorkers, Wait
from .toolchain import ffprobe_missing
from .url_utils import mask_creds, mask_creds_in_text

log = logging.getLogger(__name__)

_lock = threading.Lock()

#: What a test's error_detail carries when the provider served its "channel offline" clip.
#: stream_check.stored_outcome() reads a stored test's kind of failure from it.
PLACEHOLDER_DETAIL = 'Provider placeholder clip'

# A provider starts some channels (most 24/7 ones) only when somebody tunes in. Until one is up it
# answers with nothing, with a 5xx or with its "channel offline" clip, so none of those says the
# channel is down the first time: a test asks again, patiently, before it fails the channel
# (dev/changelog/2461). Measured on three providers: a starting channel plays on the second or
# third ask, and a dead one gives the clip every time.
_ASK_AGAIN_WAITS = (10.0, 20.0)     # seconds before the second ask, and before the third
_ASK_AGAIN_CONNECT_SECONDS = 20.0   # a starting channel took up to 15s to send its first byte
_SILENT_ASKS = 2                    # asks in all for a channel that has sent nothing yet
_CLIP_KEEP_SECONDS = 5.0                # how much of a clip is worth capturing: its picture
#: The widest 480p picture: 854 rounded up to a multiple of 16, as some encoders do.
_SD_MAX_WIDTH = 864


@dataclass
class TestSignals:
    """What the latest single test saw on its way to its verdict, for a caller that has to
    tell a refused login from a dead channel (app/stream_check.py, dev/changelog/1665). The
    ChannelTest row keeps the verdict and the masked error text; this keeps the raw signals,
    in memory only, and only for the test just run.

    stderr: ffmpeg's stderr from the last connection attempt that failed ('' when none did).
    hung: that attempt was killed with the connection open and nothing received.
    placeholder: the provider answered with its finite "channel offline" clip."""
    stderr: str = ''
    hung: bool = False
    placeholder: bool = False


@dataclass
class ActiveTest:
    """One test in flight: everything about it that is not the run's. Guarded by _lock.

    run_channel_test_signals() makes one and registers it in RunState.tests under its account
    id just before it asks for the account's connection, and removes it in its `finally`, so
    a record never outlives its test and nothing of one test is left for the next.

    proc, preempted, preemptible: how a recording takes this account's connection back
    (kill_active_test_for_account(), DESIGN-concurrency.md 5.1). `preempted` means a recording
    took this test's connection, and nothing else; it is never reset, since the record ends
    with the test. `preemptible` goes False once the test has read that flag for its verdict:
    from there it can no longer act on one, so the kill must not match it.

    signals: this test's raw failure signals (TestSignals), handed back to the caller.
    The rest is what the pages show while it runs."""
    account_id: int
    account_name: str = ''
    channel_id: Optional[int] = None
    # Which provider stream that row is (duplicate_streams.row_key()): a page that lists
    # another account's row of it marks that row as being tested.
    stream: Optional[int] = None
    channel_name: str = ''
    channel_url: Optional[str] = None
    test_id: Optional[int] = None      # its ChannelTest row, once that is written
    proc: Optional[subprocess.Popen] = None
    preempted: bool = False
    preemptible: bool = True
    signals: TestSignals = field(default_factory=TestSignals)
    started_at: Optional[datetime] = None
    drop_count: int = 0
    screenshot_path: Optional[str] = None
    live_bytes: int = 0
    connect_attempt: int = 0
    max_connect_attempts: int = 1
    # Its verdict, as fmt_utils.TEST_RESULT_WORDS names one; None until it has one.
    result: Optional[str] = None

    def status(self) -> dict:
        """This test as get_status() lists it. The caller holds _lock."""
        shot = (f'/channel-tests/screenshots/{os.path.basename(self.screenshot_path)}'
                if self.screenshot_path else None)
        return {
            'account_id': self.account_id,
            'account_name': self.account_name,
            'channel_id': self.channel_id,
            'stream': self.stream,
            'channel_name': self.channel_name,
            'channel_url': mask_creds(self.channel_url),
            'test_id': self.test_id,
            'started_at': iso_or_none(self.started_at),
            'drop_count': self.drop_count,
            'live_bytes': self.live_bytes,
            'connect_attempt': self.connect_attempt,
            'max_connect_attempts': self.max_connect_attempts,
            'screenshot_url': shot,
            'result': self.result,
        }


class TestRun(NamedTuple):
    """What run_channel_test_signals() hands back: the ChannelTest id (None when the test
    never ran) and what the test saw on its way to its verdict."""
    test_id: Optional[int]
    signals: TestSignals


@dataclass
class RunState:
    """All mutable run state, guarded by _lock. _reset_run_state() swaps in a
    fresh instance at run start so every field (including any added later)
    returns to its default automatically; clear() is the partial end-of-run
    reset that keeps the last-run summary fields for the status UI."""
    is_running: bool = False
    stop_requested: bool = False

    # The tests in flight, by the account whose connection each holds (ActiveTest). One per
    # account at most: an account runs one test at a time whatever its connection limit.
    # Registered the instant the connection is taken and removed by that test's own
    # `finally`, so clear() leaves it alone - recorder.py finds a test here to take its
    # connection back (kill_active_test_for_account() below and app/connection_limits.py).
    tests: dict = field(default_factory=dict)

    # The last test each account finished in this run, as ActiveTest.status() gave it at its
    # end plus 'ended_at', by account id: what an account's line shows while it rests.
    # Written by the test's own `finally`; clear() leaves it, and a new run swaps the state.
    last_tests: dict = field(default_factory=dict)

    # The run's per-account workers (test_workers.AccountWorkers) while a health check, a
    # game's check or an account's stream check is testing, else None (a Test now and a
    # recording's one-channel check have none). get_status() reads who is testing, resting
    # or unable to test from it. Gone when the run ends: a finished run has no accounts at work.
    workers: object = None

    total_channels: int = 0
    completed_channels: int = 0
    run_started_at: Optional[datetime] = None
    last_skip_reason: Optional[str] = None
    current_job_id: Optional[int] = None   # set while running an on-demand job

    # One flag, one meaning (CLAUDE.md): which kind of run this is. 'job' covers both
    # system and custom OnDemandTestJob runs (current_job_id set or None respectively);
    # 'pre_check' is a DESIGN-prerecord-checks.md §3 run, where current_job_id is always
    # None and pre_check_recording_id names the recording being protected instead.
    # 'one_off' is a channel page's Test now, which names its channel in one_off_channel_id;
    # 'stream_check' is an account's stream check (app/stream_check.py), which names its
    # account in stream_check_account_id. Every
    # render/branch site of run state must name both kinds explicitly, never infer the
    # kind from current_job_id being None/set.
    run_kind: str = 'job'
    pre_check_recording_id: Optional[int] = None
    stream_check_account_id: Optional[int] = None
    one_off_channel_id: Optional[int] = None
    # 'game_check' is a check of a game's channels with no recording to protect (a person's
    # health check of a game, or a league that checks games nobody records - app/game_check.py,
    # dev/changelog/1806); it names its game here. A recording's own game check is 'pre_check'.
    game_check_event_id: Optional[int] = None

    # Live visibility state
    log_entries: collections.deque = field(default_factory=lambda: collections.deque(maxlen=500))
    current_phase: str = 'idle'            # 'idle' | 'testing' | 'waiting'
    wait_started_at: Optional[datetime] = None
    wait_duration_seconds: Optional[float] = None

    # How long one channel is expected to cost in wall time (its test duration plus the
    # wait that follows it), resolved once per run from the job's health check settings.
    # It is the denominator of the in-flight fraction below, so it is a plan, not a
    # measurement - the estimate corrects itself against the measured rate as the run goes.
    nominal_channel_seconds: float = 0.0

    # Last smoothed estimate of wall seconds left in the run, or None for "not saying yet".
    # Written only by _advance_eta(); get_status() reads it. See _eta_smoother for why a
    # reader must never be the thing that advances it.
    eta_seconds: Optional[float] = None

    # Between-channel context (populated during 'waiting' phase)
    last_channel_name: str = ''
    last_channel_id: Optional[int] = None
    next_channel_name: str = ''
    next_channel_id: Optional[int] = None

    # The app/admission.py ticket this run holds, acquired in _reset_run_state and given
    # back in _end_run. Deliberately NOT touched by clear(): _end_run reads it out first,
    # and a clear() that dropped it would leak the ticket instead of releasing it.
    admission_ticket: object = None

    def clear(self):
        """Partial end-of-run reset: back to idle, but keep the last-run summary
        (totals, run_started_at, last_skip_reason, log_entries) so the status UI can
        still show the finished run. `tests` is not touched: each record is removed by
        its own test's `finally`, and every run ends after its tests do.
        Must be called with _lock held."""
        self.is_running = False
        self.current_phase = 'idle'
        self.wait_started_at = None
        self.wait_duration_seconds = None
        self.last_channel_name = ''
        self.last_channel_id = None
        self.next_channel_name = ''
        self.next_channel_id = None
        self.current_job_id = None
        self.run_kind = 'job'
        self.pre_check_recording_id = None
        self.stream_check_account_id = None
        self.one_off_channel_id = None
        self.game_check_event_id = None
        self.eta_seconds = None
        self.workers = None


_state = RunState()

# The run's ETA smoother, and the monotonic reading at which it last took a sample.
# Both are swapped out wholesale by _reset_run_state, so a finished run's smoothing
# can never bleed into the next one.
_eta_smoother: Optional[EtaSmoother] = None
_eta_last_sample: float = 0.0

# Monotonic across the process lifetime - see _append_log for why it must never reset.
_log_seq = itertools.count(1)

# Whose test this thread is writing log lines about: (account id, account name), or unset.
# Per thread, so a line needs no lock to find its account and two accounts' tests on two
# threads can never label each other's lines.
_log_account = threading.local()


@contextmanager
def _logging_as(account_id: Optional[int], account_name: str = ''):
    """For the length of the block, every _append_log() on this thread names this account.
    Puts back what was there before, so a test's block inside a caller's leaves the caller's."""
    before = getattr(_log_account, 'who', None)
    _log_account.who = (account_id, account_name) if account_id is not None else None
    try:
        yield
    finally:
        _log_account.who = before


# ── Public API ────────────────────────────────────────────────────────────────

def _account_of(ch) -> tuple:
    """(account id, account name) of a channel row for _logging_as(), or (None, '') for a row
    that is gone. Reads the row's account, so the caller is inside an app context."""
    if ch is None:
        return None, ''
    return ch.account_id, ch.account.name if ch.account else f'#{ch.account_id}'


def _append_log(level: str, message: str, account: Optional[tuple] = None):
    """Append a timestamped log entry to the in-memory ring buffer.

    Each entry names the account its line is about ('account_id', 'account'), or None for a
    line about the whole run: `account` (id, name) when the caller is not that test's own
    thread (a recording taking the connection), else whatever _logging_as() set on this one.

    Lock-free by design (deque.append and next() on an itertools.count are both
    atomic) - callers invoke it both with and without _lock held, and _lock is not
    reentrant. Don't replace _log_seq with a plain `+= 1` counter; that read-modify-write
    is not atomic and would break that contract.

    'seq' lets the UI render the log append-only instead of rebuilding the whole node
    (which destroys any text the user has highlighted). It must never reset: the deque
    evicts from the front once maxlen is hit, so a positional diff would silently skip or
    duplicate lines, and a per-run reset would let a client re-append a previous run's
    entries."""
    who = account or getattr(_log_account, 'who', None) or (None, None)
    _state.log_entries.append({
        'ts': datetime.utcnow().isoformat(),
        'level': level,
        'msg': message,
        'seq': next(_log_seq),
        'account_id': who[0],
        'account': who[1] or None,
    })


# Floor on how often the ETA takes a sample. The real interval is one channel's nominal
# cost, so the smoother's +/-20% per-update clamp means "the estimate may move at most a
# fifth per channel's worth of wall time" - a bound a person can hold in their head. A
# faster cadence would keep that clamp from bounding anything over a channel, which is the
# yo-yo this display had before (dev/changelog/276 fixed the same failure on conversions).
_ETA_MIN_SAMPLE_SECONDS = 10.0

# Below this many channels the run is over before an estimate could earn any trust, and
# the elapsed/duration readouts already say everything there is to say.
_ETA_MIN_CHANNELS = 2


def _advance_eta():
    """Take an ETA sample if enough wall time has passed since the last one.

    Called only from the tester's own threads - the run loop at each channel boundary and
    the in-test growth poll. A reader must NEVER call this: EtaSmoother carries state
    across samples, so driving it from get_status() would make the estimate depend on how
    many browser tabs happen to be open. get_status() reads _state.eta_seconds instead.

    Progress is counted in fractional channels - completed, plus how far into each test in
    flight we are - because whole channels alone step once every half-minute or so, and a
    step function is what makes an estimate lurch. The in-flight fraction is capped just
    under a whole channel so a channel that overruns flattens progress and pushes the
    estimate UP, rather than letting it sit still and read as a stopped clock."""
    global _eta_last_sample
    with _lock:
        s = _state
        smoother = _eta_smoother
        if (not s.is_running or smoother is None or s.run_started_at is None
                or s.total_channels < _ETA_MIN_CHANNELS):
            return
        nominal = s.nominal_channel_seconds
        now_mono = time.monotonic()
        if now_mono - _eta_last_sample < max(_ETA_MIN_SAMPLE_SECONDS, nominal):
            return
        _eta_last_sample = now_mono

        wall = (datetime.utcnow() - s.run_started_at).total_seconds()
        fraction = 0.0
        if nominal > 0:
            now = datetime.utcnow()
            fraction = sum(min(0.99, max(0.0, (now - t.started_at).total_seconds() / nominal))
                           for t in s.tests.values() if t.started_at)
        progress = min(float(s.total_channels), s.completed_channels + fraction)

        eta = smoother.update(wall, progress)
        # Floored at a minute because every surface renders this with fmt_duration, whose
        # smallest unit is the minute - an unfloored 45s estimate reads "~0m". Rounding an
        # estimate up to the coarsest bucket it can be shown in is well inside what the
        # tilde already claims.
        if eta is not None:
            eta = max(60.0, eta)
        # Nothing has actually been measured until a channel has finished; before that the
        # only input is the configured per-channel cost, and an estimate built from the
        # settings alone would just be reading them back.
        s.eta_seconds = eta if s.completed_channels >= 1 else None


def get_status() -> dict:
    with _lock:
        s = _state
        # Read under _lock: the workers' own lock is a leaf (nothing is called while it is
        # held), so taking it inside this one cannot deadlock.
        accounts = s.workers.status() if s.workers is not None else []
        for entry in accounts:
            entry['last_test'] = s.last_tests.get(entry['account_id'])
        return {
            'is_running': s.is_running,
            'stop_requested': s.stop_requested,
            # Every test in flight, one per account, in the order they started
            # (ActiveTest.status()). Empty between tests and while the run rests.
            'tests': [t.status() for t in s.tests.values()],
            # One entry per account the run is testing on, in a fixed order: its 'state'
            # (test_workers.STATE_*), 'why' it is waiting, why it 'cannot' test, its rest, and
            # 'last_test' (the test it last finished, or None). app/tester_view.py puts these
            # in words for the pages. Empty for a run of one test (a Test now, a
            # recording's one-channel check).
            'accounts': accounts,
            'current_phase': s.current_phase,
            'wait_started_at': iso_or_none(s.wait_started_at),
            'wait_duration_seconds': s.wait_duration_seconds,
            'last_channel_name': s.last_channel_name,
            'last_channel_id': s.last_channel_id,
            'next_channel_name': s.next_channel_name,
            'next_channel_id': s.next_channel_id,
            'total_channels': s.total_channels,
            'completed_channels': s.completed_channels,
            'eta_seconds': s.eta_seconds,
            'run_started_at': iso_or_none(s.run_started_at),
            'last_skip_reason': s.last_skip_reason,
            'current_job_id': s.current_job_id,
            'run_kind': s.run_kind,
            'pre_check_recording_id': s.pre_check_recording_id,
            'stream_check_account_id': s.stream_check_account_id,
            'one_off_channel_id': s.one_off_channel_id,
            'game_check_event_id': s.game_check_event_id,
            'logs': list(s.log_entries),
        }


def first_test(status: dict) -> Optional[dict]:
    """The first test in flight in a get_status() answer, or None: the one there is, for a
    check on one account. Whatever shows a check on several asks tester_view.live_run()."""
    tests = status.get('tests') or []
    return tests[0] if tests else None


def testing_channel_ids(status: dict) -> set:
    """The channel ids under test right now in a get_status() answer."""
    return {t['channel_id'] for t in status.get('tests') or [] if t['channel_id'] is not None}


def is_running() -> bool:
    """Whether a test run is active. The cheap cross-module read - other actors
    (the sync job) must use this rather than reaching into _state, and rather than
    get_status(), which rebuilds the whole status dict including the log ring buffer."""
    with _lock:
        return _state.is_running


def health_check_signature() -> dict:
    """{'sig', 'busy'}: a short string that changes whenever a page showing test results
    could have gone stale, plus whether the tester is running. /api/nav-status carries it,
    and the Groups list and the Channel page render the one they were read at, so each
    knows when to swap in a fresh render (dev/changelog/1158).

    One part per way a result lands, because each is invisible to the others:
      run_started_at, is_running  a run starting or ending - a health check, a one-off
                                  Test now or a pre-recording check alike
      completed_channels          a channel finishing mid-run; it moves after that
                                  channel's test row is written, so a render made after it
                                  holds the result
      the channels under test     a test starting, before its row exists
      max(ChannelTest.id)         a test row being created
      RUNNING job ids             a check's own status, written just after the tester
                                  starts and just before it stops - without it a render in
                                  either gap shows the wrong chip and nothing moves after
      the check line's ids        a run put in line, cancelled or taken out as it starts
                                  (app/check_line.py) - the Jobs page and a check's own page
                                  show what waits
    Two in-memory reads and three small queries (a primary-key max, a scan of the
    one-per-group jobs table and one of the line, which is a handful of rows at most), on every
    nav poll of every page."""
    from . import db
    from sqlalchemy import func
    from .database import CheckLineEntry, ChannelTest, OnDemandTestJob, OD_JOB_STATUS_RUNNING
    with _lock:
        s = _state
        busy = s.is_running
        run = (s.run_started_at.isoformat() if s.run_started_at else '',
               int(s.is_running), s.completed_channels,
               ','.join(str(t.channel_id) for t in s.tests.values()))
    latest_test = db.session.query(func.max(ChannelTest.id)).scalar() or 0
    running_jobs = [job_id for (job_id,) in db.session.query(OnDemandTestJob.id)
                    .filter(OnDemandTestJob.status == OD_JOB_STATUS_RUNNING)
                    .order_by(OnDemandTestJob.id)]
    waiting = [entry_id for (entry_id,) in db.session.query(CheckLineEntry.id).order_by(CheckLineEntry.id)]
    sig = '|'.join(str(p) for p in (*run, latest_test, ','.join(map(str, running_jobs)),
                                    ','.join(map(str, waiting))))
    return {'sig': sig, 'busy': busy}


def request_stop():
    with _lock:
        _state.stop_requested = True
    log.info('Channel test stop requested')


def request_stop_if(matches) -> bool:
    """Ask the running run to stop only if `matches(run_kind, game_check_event_id,
    pre_check_recording_id)` says it is the one meant, deciding and flagging under one lock, so a
    run that ended in between and the next one that started are never the run stopped. `matches`
    is called under the lock and must do no I/O (game_check.runs_this_game()). True when the flag
    was set."""
    with _lock:
        s = _state
        hit = s.is_running and matches(s.run_kind, s.game_check_event_id, s.pre_check_recording_id)
        if hit:
            s.stop_requested = True
    if hit:
        log.info('Channel test stop requested for a game check')
    return hit


def kill_active_test_for_account(app, account_id: int) -> bool:
    """Preempt the test running on account_id, if there is one, and no other account's.
    Called by recorder.py when a recording needs the connection slot the test holds -
    recordings always win over tests. Returns True if the test was preempted.

    The flag is set on that account's record even when no ffmpeg process is registered
    yet: the record is registered at slot-acquire time, so a match with proc=None means
    the test is inside the acquire→Popen window (or a connect-retry sleep). Returning
    False there would let it launch ffmpeg after its slot was already stripped - two
    provider connections on a one-slot account. The test re-reads its flag at every
    connect-loop boundary and aborts itself; see _run_channel_test_inner. Do not add a
    `proc is None` early return.

    A record past `preemptible` is in its finalize tail: its ffmpeg is dead and it has
    already read its flag, so it is not matched (ActiveTest)."""
    with _lock:
        test = _state.tests.get(account_id)
        if test is None or not test.preemptible:
            return False
        proc = test.proc
        test.preempted = True
        who = (test.account_id, test.account_name)
    log.warning('Channel test on account %d preempted by a starting recording', account_id)
    _append_log('WARN', 'Test interrupted - a recording is starting and needs this connection slot',
                account=who)
    if proc is not None:
        terminate_or_kill(proc)
    return True


def _reset_run_state(job_id=None, run_kind='job', pre_check_recording_id=None, label='',
                     game_check_event_id=None):
    """Start-of-run reset: swap in a fresh RunState so every field returns to
    its default. Must be called with _lock held.

    Also registers the run on the database-contention axis (app/admission.py) in the same
    critical section that sets is_running, so no other actor can ever observe one without
    the other - that gap is precisely the check-then-act race the registry closes
    (dev/changelog/679). The tester is refused by nothing, so this always grants; the
    ticket is given back by _end_run(), which every path that ends a run must call."""
    global _state, _eta_smoother, _eta_last_sample
    _state = RunState(
        is_running=True,
        current_phase='testing',
        run_started_at=datetime.utcnow(),
        current_job_id=job_id,
        run_kind=run_kind,
        pre_check_recording_id=pre_check_recording_id,
        game_check_event_id=game_check_event_id,
    )
    # Swapped rather than reset, for the same reason RunState itself is: a smoother
    # carried over from the previous run would clamp this one's first estimates toward
    # a number measured on a different set of channels.
    _eta_smoother = None
    _eta_last_sample = time.monotonic()
    _state.admission_ticket = admission.try_start(admission.KIND_TESTER, label)


def _end_run(kick: bool = True):
    """End-of-run teardown: clear the run state and give the admission ticket back.

    Every path that ends a run goes through this rather than calling _state.clear()
    directly - the ticket is acquired alongside is_running, so it has to be released
    wherever that state is torn down, or the kinds that yield to the tester defer forever.
    Must be called WITHOUT _lock held (release() logs, and logging is I/O)."""
    with _lock:
        ticket = _state.admission_ticket
        _state.admission_ticket = None
        _state.clear()
    admission.release(ticket)
    _note_check_ended()
    # `kick=False` only from the line's own failed start, which must not start itself again
    # over the entry it just failed on (app/check_line.py).
    if kick:
        _kick_check_line()


def _kick_check_line():
    """The tester is free: start the first health check waiting in line (app/check_line.py,
    dev/changelog/1900). On a thread of its own, since this runs in every run's teardown and the
    next run must not start inside the one that just ended. A failure to kick is logged; the line
    is asked again when the next run ends and at startup."""
    from .scheduler import kick_check_line
    try:
        kick_check_line()
    except RuntimeError:
        log.warning('Could not start the health check line after a run ended', exc_info=True)


def _note_check_ended():
    """Tell the IPTV output's dynamic categories that a check run ended: any check can move a
    channel across a category's bar (DESIGN-output-feed.md 17.6). Best-effort, since this runs
    in every run's teardown: a failure is logged and the hourly refresh covers it."""
    from sqlalchemy.exc import SQLAlchemyError
    from .scheduler import note_check_ended
    try:
        note_check_ended()
    except SQLAlchemyError:
        log.warning('Could not queue the dynamic categories\' refresh after a health check; the '
                    'hourly refresh covers it', exc_info=True)


def _pick_for_stream(app, target_ids, never):
    """stream_tests.pick() for one stream's targets, in its own short context. An account
    busy with another of the run's tests still counts as able: its own worker runs what is
    picked when that test is over."""
    with app.app_context():
        from .config import load_config
        from .stream_tests import pick
        return pick(target_ids, load_config(), never, waits_out_tests=True)


class _StreamQueue:
    """A health check's streams, handed out to the accounts that can test them: the `source`
    of the run's AccountWorkers (app/test_workers.py, dev/changelog/2419).

    Each account's worker takes the next stream in the run's order that its account carries
    and that nobody has taken, whether or not the check lists that account's row
    (stream_tests.carriers(), dev/changelog/2438). A stream is taken under `_q`, so it is
    tested once however many accounts carry it. What an account may do is stream_tests.standing(), asked
    as its turn comes:

    - free: it takes the next open stream it carries.
    - its seat is held by another test (two accounts on one login): it waits, quietly.
    - it cannot test (a recording has its connection, a block, switched off): it leaves a
      stream another account carries to that account. A stream whose accounts all cannot is
      settled as a run always has: stream_tests.pick() is asked once more, and with nobody
      able the stream's first row is tried, whose test is refused and says why.

    A test that is not this worker's account's to run (that pick, or a stream's second test)
    is put aside for the account it is on (`_directed`) and run by that account's worker at
    its next turn, so one account never has two tests at once and never waits on another.

    `_q` guards everything below it and is a leaf lock: no I/O, no logging and no other lock
    while it is held. A stream is done (and the run's count moves) only after its test row,
    and its second test's, are written."""

    def __init__(self, app, streams, rows, names, wait_sec, job_id, never):
        self.app = app
        self.n = len(streams)
        self.wait_sec = wait_sec
        self.job_id = job_id
        self.never = never
        self.rows = rows
        self.target_ids = [[t.id for t in targets] for targets in streams]
        self.first_names = [targets[0].name for targets in streams]
        self.listed = [len(targets) for targets in streams]
        self.workers: Optional[AccountWorkers] = None
        self._q = threading.Lock()
        self._names = dict(names)
        self._by_account = {a: [i for i, by in enumerate(rows) if a in by] for a in names}
        self._cursor = {a: 0 for a in names}
        self._taken: set = set()
        self._done: set = set()
        self._number: dict = {}             # stream -> its place in the order tests began
        self._announced: set = set()        # what has had its heading lines written
        # account -> the turns put aside for it, each (stream, turn)
        self._directed: dict = collections.defaultdict(collections.deque)
        self._cannot: dict = {}             # account -> its last standing was STAND_CANNOT
        self._gone: set = set()             # accounts whose worker died
        self._held_tries: dict = {}         # stream -> times another test held its seat
        self._solo = len(names) == 1        # one account carries it all: show its wait
        self._last: dict = {}               # account -> the Pick it last tested

    # ── what the workers ask ─────────────────────────────────────────────────

    def _open(self, account_id):
        """The streams still open to `account_id`, in run order. The caller holds _q."""
        mine = self._by_account.get(account_id, ())
        at = self._cursor.get(account_id, 0)
        while at < len(mine) and mine[at] in self._done:
            at += 1
        self._cursor[account_id] = at
        for i in mine[at:]:
            if i not in self._taken and i not in self._done:
                yield i

    def has_more(self, account_id) -> bool:
        with self._q:
            return (bool(self._directed.get(account_id))
                    or next(self._open(account_id), None) is not None)

    def next_for(self, account_id):
        from .stream_tests import STAND_CANNOT, STAND_FREE, STAND_WAIT, standing
        if _is_stop_requested():
            return None
        with self._q:
            name = self._names.get(account_id, f'#{account_id}')
        with self.app.app_context():
            state, why = standing({account_id: name})[account_id]
        with self._q:
            self._cannot[account_id] = state == STAND_CANNOT
        self.workers.note_cannot(account_id, why if state == STAND_CANNOT else '')
        with self._q:
            if state == STAND_WAIT:
                return Wait(why)
            if self._directed.get(account_id):
                # Put aside for this account by another's worker. Run whatever the standing:
                # a refusal there is the test's own to word.
                return self._directed[account_id].popleft()[1]
            if state == STAND_FREE:
                i = next(self._open(account_id), None)
                if i is None:
                    return None
                return self._take(i, self._listed_test(i, self.rows[i][account_id]))
            if state != STAND_CANNOT:
                raise ValueError(f'unknown standing {state!r}')
            any_open = False
            for i in self._open(account_id):
                any_open = True
                if all(self._cannot.get(a) or a in self._gone for a in self.rows[i]):
                    return self._take(i, self._nobody_can(i, account_id))
            # What is left is another account's to test. Asked again every few seconds: the
            # recording may end, or that account may lose its own connection.
            return Wait(why, 5.0) if any_open else None

    def _take(self, i, turn):
        """Mark stream `i` taken and number it. The caller holds _q."""
        self._taken.add(i)
        if i not in self._number:
            self._number[i] = len(self._number) + 1
        return turn

    # ── the turns ────────────────────────────────────────────────────────────

    def _listed_test(self, i, pick):
        """The turn that tests stream `i` on the row `pick` names. When another test turns
        out to hold the seat, the stream goes back for whoever is free first."""
        def put_back():
            with self._q:
                self._taken.discard(i)
                others = [(a, self._names.get(a, '')) for a in self.rows[i]
                          if a != pick.account_id and a not in self._gone]
            _append_log('INFO', 'Another test has this account\'s connection, so this channel '
                                'goes back in line.')
            # The stream's other accounts may have ended with nothing left to do: it is
            # theirs to take again, and one of them may be the only one that can.
            for account_id, name in others:
                self.workers.ensure(account_id, name)
        return lambda: self._first_test(i, pick, put_back)

    def _nobody_can(self, i, account_id):
        """The turn for a stream none of whose accounts can test now: ask pick(), whose reads
        are a moment newer, and have its answer run by the account it is on. With
        nobody able that is the stream's first row, whose refused test says why."""
        def turn():
            try:
                pick = _pick_for_stream(self.app, self.target_ids[i], self.never)
            except Exception:
                self._finish(i)
                raise
            if pick is None:
                _append_log('WARN', f'[{self._place(i)}/{self.n}] {self.first_names[i]} is no '
                                    f'longer in the channel list - not tested')
                self._finish(i)
                return False

            def run():
                return self._first_test(
                    i, pick, lambda: self._direct(i, pick.account_id, run, front=True))

            if pick.account_id == account_id:
                return run()
            self._direct(i, pick.account_id, run, name=pick.account_name)
            # Rested after, though this account opened nothing: it cannot test, and without
            # the rest it would hand over everything it lists in one burst.
            return True
        return turn

    def _direct(self, i, account_id, turn, name: str = '', front: bool = False):
        """Put stream `i`'s `turn` aside for `account_id`'s worker and make sure it has one.
        An account whose worker died can run nothing: the stream is said to be untested and
        finished, never left waiting on it."""
        with self._q:
            if name:
                self._names.setdefault(account_id, name)
            name = self._names.get(account_id, name)
            gone = account_id in self._gone
            if not gone and front:
                self._directed[account_id].appendleft((i, turn))
            elif not gone:
                self._directed[account_id].append((i, turn))
        if gone:
            self._give_up(i, account_id, name)
            return
        self.workers.ensure(account_id, name)
        self.workers.wake()

    def _give_up(self, i, account_id, name):
        _append_log('WARN', f'{self.first_names[i]}: the test owed on this account did not '
                            f'run, since testing on it stopped after an internal error.',
                    account=(account_id, name))
        self._finish(i)

    def _place(self, i) -> int:
        with self._q:
            if i not in self._number:
                self._number[i] = len(self._number) + 1
            return self._number[i]

    def _announce(self, key) -> bool:
        """Whether `key`'s heading lines are still to write (a test tried again after another
        test held its seat is announced once)."""
        with self._q:
            if key in self._announced:
                return False
            self._announced.add(key)
            return True

    def _first_test(self, i, pick, put_back):
        """Test stream `i` on `pick`'s row, on the calling worker's thread, and ask for its
        second test when the result leaves the stream unanswered. False (no rest) when another
        test held the seat: `put_back()` has the stream tried again."""
        from .stream_tests import PICK_COPY
        held = []
        try:
            with _logging_as(pick.account_id, pick.account_name):
                if self._announce((i, pick.account_id)):
                    log.info('Testing channel %d/%d: %s (id=%d)', self._place(i), self.n,
                             pick.name, pick.channel_id)
                    _append_log('INFO', f'[{self._place(i)}/{self.n}] Testing: {pick.name}')
                    if pick.why:
                        _append_log('INFO', pick.why)
                    # The listed rows this test also answers for: a copy is none of them.
                    others = self.listed[i] - (0 if pick.kind == PICK_COPY else 1)
                    if self.listed[i] > 1:
                        _append_log('INFO', f'Same stream as {others} other listed '
                                            f'{plural(others, "channel")}: tested once, on '
                                            f'account "{pick.account_name}"')
                    _append_log('INFO', f'URL: {mask_creds(pick.stream_url)}')
                # defer_group_format: a run settles its groups' formats once at the end, over
                # a complete test map - see _settle_group_formats (dev/changelog/934).
                test_id = run_channel_test(self.app, pick.channel_id, job_id=self.job_id,
                                           defer_group_format=True,
                                           on_test_held=self._may_retry(i, held))
                if held:
                    put_back()
                    # try_acquire() and the standing that sent us here disagreed for a moment.
                    self.workers.pause(1.0)
                    return False
                if test_id is not None:
                    self.workers.note_cannot(pick.account_id)   # it could: this test ran
                with self._q:
                    self._last[pick.account_id] = pick
                owed = test_id is not None and self._ask_for_second(i, test_id)
        except Exception:
            self._finish(i)
            raise
        if not owed:
            self._finish(i)
        return True

    #: How many times one stream's test may be put off because another test held its seat
    #: at the last moment. The standing asked beforehand keeps an account whose seat is
    #: held from trying at all, so each of these is a lost race; past this many something
    #: else is wrong, and the next refusal is logged as the skip it would always have been.
    _HELD_TRIES = 5

    def _may_retry(self, i, held: list):
        """run_channel_test()'s `on_test_held` for stream `i`: notes the refusal in `held`.
        None once the stream has used its tries."""
        with self._q:
            tries = self._held_tries.get(i, 0)
            if tries >= self._HELD_TRIES:
                return None
            self._held_tries[i] = tries + 1
        return lambda: held.append(True)

    def _ask_for_second(self, i, first_test_id) -> bool:
        """The one more test a stream gets, on another account's copy, when its test failed
        for a reason that is the account's or not yet anyone's (stream_tests.needs_second,
        DESIGN-provider-streams.md 4.3). Put aside for that account's worker, which runs it
        when the account is free and rested; the account that asked carries on. True when one
        is owed (the stream is finished by it). Says why not when a copy exists and none can
        take it. Never a third: this is asked once per stream, of its first test."""
        with self.app.app_context():
            from . import db
            from .config import load_config
            from .database import ChannelTest
            from .stream_outcome import SCOPE_ACCOUNT, SCOPE_UNCONFIRMED
            from .stream_tests import has_second_copy, needs_second, second_pick
            first = db.session.get(ChannelTest, first_test_id)
            if first is None or not needs_second(first):
                return False
            cfg = load_config()
            # An account busy with another of this run's tests still counts: its worker
            # takes this when that test is over.
            choice = second_pick(first.channel_id, self.target_ids[i], cfg, self.never,
                                 waits_out_tests=True)
            # Read only when nothing was picked: most failed channels have no other row of
            # their stream, and a line about a copy that does not exist is noise on every one.
            has_copy = choice is None and has_second_copy(first.channel_id, cfg, self.never)
            first_scope = first.scope
        if choice is None:
            if not has_copy:
                return False
            # needs_second() let only these two scopes through.
            if first_scope == SCOPE_ACCOUNT:
                _append_log('INFO', 'That failure was this account\'s, and no copy on another '
                                    'account can take a test now, so the stream itself was not '
                                    'checked.')
            elif first_scope == SCOPE_UNCONFIRMED:
                _append_log('INFO', 'That failure could be the stream\'s or one account\'s, and no '
                                    'copy on another account can take a test now to tell which. It '
                                    'stays on this copy.')
            else:
                raise ValueError(f'unexpected scope for a second test: {first_scope!r}')
            return False
        _append_log('INFO', f'One more test of this stream is owed on account '
                            f'"{choice.account_name}", to learn whose that failure was. It runs '
                            f'when that account is next free.')
        self._direct(i, choice.account_id, self._second_test(i, first_test_id, choice),
                     name=choice.account_name)
        return True

    def _second_test(self, i, first_test_id, choice):
        """The turn that runs a stream's second test on `choice`'s account and settles the
        pair. The stream is finished when it ends, however it ends."""
        def turn():
            held = []
            try:
                with _logging_as(choice.account_id, choice.account_name):
                    if self._announce(('second', i)):
                        _append_log('INFO', choice.why)
                        _append_log('INFO', f'URL: {mask_creds(choice.stream_url)}')
                    second_id = run_channel_test(self.app, choice.channel_id, job_id=self.job_id,
                                                 defer_group_format=True,
                                                 on_test_held=self._may_retry(i, held))
                    if held:
                        self._direct(i, choice.account_id, turn, front=True)
                        self.workers.pause(1.0)
                        return False
                    if second_id is None:
                        _append_log('INFO', 'That test did not run, so nothing was learned. The '
                                            'first failure stays on its own copy.')
                    else:
                        self.workers.note_cannot(choice.account_id)
                        _append_log('INFO', self._settle(first_test_id, second_id))
            except Exception:
                self._finish(i)
                raise
            self._finish(i)
            return True
        return turn

    def _settle(self, first_test_id, second_id) -> str:
        with self.app.app_context():
            from . import db
            from .config import load_config
            from .db_utils import retry_on_locked
            from .stream_tests import SETTLED_WORDS, settle
            cfg = load_config()

            @retry_on_locked()
            def _settle_and_commit():
                found = settle(first_test_id, second_id, cfg)
                db.session.commit()
                return found

            return SETTLED_WORDS[_settle_and_commit()]

    def _finish(self, i):
        """Stream `i` is done: every row it owes is written. Moves the run's count once."""
        with self._q:
            if i in self._done:
                return
            self._done.add(i)
            self._taken.discard(i)
        with _lock:
            _state.completed_channels += 1
        # A finished stream is a sample point as well as the in-test poll, so the estimate
        # keeps moving through a connect-retry loop or a rest, where no growth poll is
        # running. It is deliberately NOT forced past the interval floor: a sample taken
        # moments after the previous one has an almost zero denominator, and feeding that to
        # the EWMA is the jitter this is avoiding.
        _advance_eta()
        if self.workers is not None:
            self.workers.wake()

    # ── the run's own ends ───────────────────────────────────────────────────

    def drop_gone(self):
        """Streams whose every listed row was deleted before the run began: said and done."""
        for i, by_account in enumerate(self.rows):
            if not by_account:
                _append_log('WARN', f'[{self._place(i)}/{self.n}] {self.first_names[i]} is no '
                                    f'longer in the channel list - not tested')
                self._finish(i)

    def not_done(self) -> list:
        """The first row's name of every stream the run ended without finishing."""
        with self._q:
            return [self.first_names[i] for i in range(self.n) if i not in self._done]

    # ── the workers' hooks ───────────────────────────────────────────────────

    def rest_began(self, account_id, _seconds):
        with self._q:
            name = self._names.get(account_id, '')
        _append_log('INFO', f'Waiting {self.wait_sec}s before next channel…',
                    account=(account_id, name))

    def worker_failed(self, account_id, exc, fatal: bool):
        """A turn raised, or (`fatal`) the account's worker is gone. Logged inside an app
        context, which is what lets the ERROR reach the log-to-alert handler."""
        owed = []
        with self._q:
            name = self._names.get(account_id, '')
            if fatal:
                self._gone.add(account_id)
                owed = [i for i, _turn in self._directed.pop(account_id, ())]
        with self.app.app_context():
            log.error('Health check: %s on account %s failed',
                      'the test worker' if fatal else 'a test', account_id, exc_info=exc)
        if fatal:
            _append_log('ERROR', 'Testing on this account stopped after an internal error - see '
                                 'the application log. Channels only it carries are not tested.',
                        account=(account_id, name))
        else:
            _append_log('ERROR', 'A test failed with an internal error - see the application log',
                        account=(account_id, name))
        for i in owed:
            self._give_up(i, account_id, name)

    def refresh_phase(self):
        """Keep the run's own phase in step with its workers. A check only one account carries
        shows what a run always has: 'testing' while it tests (or while another account runs
        the second test it asked for), 'waiting' through its rest, with the last and next
        channel. A check on several accounts has no one wait and no one next channel, so it
        stays 'testing' and each account's own state is in get_status()['accounts'].

        Read and written in one hold of _lock, so two workers changing state at once cannot
        leave the older reading standing. The workers' lock and _q are taken inside it, in
        that direction only (both are leaves)."""
        with _lock:
            s = _state
            testing, rest = self.workers.phase()
            if not self._solo or testing or rest is None:
                s.current_phase = 'testing'
                s.wait_started_at = None
                s.wait_duration_seconds = None
                return
            with self._q:
                last = self._last.get(rest[0])
                i = next(self._open(rest[0]), None)
                upcoming = self.rows[i][rest[0]] if i is not None else None
            s.current_phase = 'waiting'
            s.wait_started_at = rest[1]
            s.wait_duration_seconds = float(self.wait_sec)
            s.last_channel_name = last.name if last else ''
            s.last_channel_id = last.channel_id if last else None
            s.next_channel_name = upcoming.name if upcoming else ''
            s.next_channel_id = upcoming.channel_id if upcoming else None


def _run_channel_loop(app, streams, wait_sec, job_id=None, test_duration_sec=None,
                      never=frozenset()):
    """One test for each provider stream among a check's targets, on every account at once.

    Called by run_on_demand_test_job for custom and system jobs alike. `streams` is
    stream_tests.fold() over the targets: each entry is the target rows that are one stream
    (a list of one when the check lists one account's row). Each account that carries any of
    them, listed or not, gets a worker (app/test_workers.py), which takes the next stream in
    order that it carries and nobody has taken, tests it, and rests `wait_sec` before its own next test; no account
    waits for another. Which account tests a stream is so decided when its turn comes
    (_StreamQueue), since an account free when the run began may not be an hour in; the rows
    not tested read the same test through app/test_lookup.py. The run's total and its
    progress count streams. `never` is the ids the check lists and skips (a Health check
    switch a person turned off), which are never tested in a target's place.

    `wait_sec` is the wait the check's health check profile resolves to
    (resolve_health_check_settings), per account: an account rests after its own test.

    test_duration_sec is the job's resolved per-channel test length. Together with
    wait_sec it is what one channel is expected to cost, which is the denominator the
    ETA measures itself against; it falls back to the configured default so a caller
    that does not resolve settings still gets a usable estimate. Neither the number of
    accounts nor a stream's second test is in that plan: the estimate corrects itself
    against the measured rate.

    Every worker has ended before this returns, so the caller's _end_run() never leaves a
    test in flight behind it (DESIGN-concurrency.md G17). False when the run was stopped.
    """
    global _eta_smoother
    n = len(streams)
    rows = sum(len(s) for s in streams)
    if test_duration_sec is None:
        test_duration_sec = config_default('channel_testing.test_duration_seconds')
    with _lock:
        _state.total_channels = n
        _state.nominal_channel_seconds = float(test_duration_sec or 0) + float(wait_sec or 0)
        _eta_smoother = EtaSmoother(float(n))

    plan, names = [], {}
    if streams:
        with app.app_context():
            from .config import load_config
            from .stream_tests import carriers
            plan, names = carriers(streams, load_config(), never)

    on = f' on {counted(len(names), "account")}' if names else ''
    _append_log('INFO', f'Starting run - {n} {plural(n, "channel")} to test{on}')
    if len(names) > 1:
        rest = f' and rests {wait_sec}s after it' if wait_sec else ''
        _append_log('INFO', f'Each account tests one channel at a time{rest}. The accounts do '
                            f'not wait for each other.')
    if rows != n:
        _append_log('INFO', f'The {rows} channels listed are {n} provider streams: a stream '
                            f'several accounts carry is tested once, and its other copies '
                            f'read that test.')
    log.info('Starting channel test run: %d streams over %d channel rows on %d accounts',
             n, rows, len(names))

    queue = _StreamQueue(app, streams, plan, names, wait_sec, job_id, never)
    workers = AccountWorkers(queue, wait_sec, _is_stop_requested,
                             on_change=queue.refresh_phase, on_rest=queue.rest_began,
                             on_error=queue.worker_failed)
    queue.workers = workers
    with _lock:
        _state.workers = workers
    queue.drop_gone()
    workers.run(names.items())

    with _lock:
        done = _state.completed_channels
        stopped = _state.stop_requested
    if stopped:
        log.info('Channel test run cancelled after %d/%d channels', done, n)
        _append_log('WARN', f'Run stopped by user after {done}/{n} channels')
        return False  # cancelled
    for name in queue.not_done():
        _append_log('WARN', f'{name} was not tested: the tests on its account stopped early')
    log.info('Channel test run finished: %d/%d channels tested', done, n)
    _append_log('INFO', f'Run complete - {done}/{n} channels tested')
    return True  # completed normally


# (HealthCheckProfile attribute, channel_testing.* config key, built-in default).
# One list so resolve_health_check_settings() and health_check_profile_payload() can
# never disagree about which fields a profile overrides - the payload's `from_default`
# is exactly the inverse of the resolver's per-field pick. The defaults are read from
# _DEFAULTS, never restated: two of them had drifted to 120 and 180 (dev/changelog/1003).
_HEALTH_CHECK_SETTINGS = tuple(
    (field, key, config_default(f'channel_testing.{key}'))
    for field, key in (
        ('test_duration_seconds',         'test_duration_seconds'),
        ('wait_between_channels_seconds', 'wait_between_channels_seconds'),
        ('screenshots_enabled',           'screenshots_enabled'),
        ('connect_retries',               'connect_retries'),
        ('connect_timeout_seconds',       'connect_timeout_seconds'),
        ('connect_retry_delay_seconds',   'connect_retry_delay_seconds'),
    )
)


class DefaultProfile(NamedTuple):
    """The default health check profile's stored values, plain so one request can share them."""
    id: int
    name: str
    skip_checked: object
    test_duration_seconds: Optional[int]
    wait_between_channels_seconds: Optional[int]
    screenshots_enabled: Optional[bool]
    connect_retries: Optional[int]
    connect_timeout_seconds: Optional[int]
    connect_retry_delay_seconds: Optional[int]


def default_health_check_profile(ct_cfg: dict) -> Optional[DefaultProfile]:
    """The profile every check that names none runs on (channel_testing.default_profile_id), or
    None when none is chosen or the chosen one no longer exists. One query, once a request."""
    pid = ct_cfg.get('default_profile_id')
    if pid is None:
        return None

    def read():
        from . import db
        from .database import HealthCheckProfile
        p = db.session.get(HealthCheckProfile, pid)
        return None if p is None else DefaultProfile(**{f: getattr(p, f) for f in DefaultProfile._fields})
    return once(('default_health_check_profile', pid), read)


def no_profile_label(ct_cfg: dict) -> str:
    """What a list of profiles calls choosing none."""
    default = default_health_check_profile(ct_cfg)
    return 'Global defaults (no profile)' if default is None else f'The default ({default.name})'


def global_test_settings(ct_cfg: dict) -> dict:
    """The channel_testing.* numbers alone: what a field a profile leaves unset falls back to."""
    return {field: ct_cfg.get(key, default) for field, key, default in _HEALTH_CHECK_SETTINGS}


def resolve_health_check_settings(ct_cfg: dict, profile) -> dict:
    """Effective channel-test execution settings: a HealthCheckProfile field
    overrides the channel_testing.* config default when set, per field. A check with no profile
    (None) runs on the default profile when there is one."""
    if profile is None:
        profile = default_health_check_profile(ct_cfg)

    def pick(field, key, default):
        if profile is not None:
            val = getattr(profile, field)
            if val is not None:
                return val
        return ct_cfg.get(key, default)
    return {field: pick(field, key, default)
            for field, key, default in _HEALTH_CHECK_SETTINGS}


# Every threshold below is expressed against the duration the test actually asked for.
# A test captures `-t <duration>` of content, so "the stream died early" can only ever be
# a statement about the shortfall against THAT number - an absolute floor silently inverts
# into "every short profile fails" the moment someone configures a duration below it
# (dev/docs/BUGS.md 2026-08-28: a 5s profile failed every channel it touched, message and
# all: "only 5s (expected 5s)").
_HARD_FAIL_CEILING_SECONDS = 10.0   # a capture shorter than this always failed; now a cap
_HARD_FAIL_FRACTION = 0.5
_WARN_FRACTION = 0.8
# Slack for mux/rounding noise. A stream copy stops at the first packet PAST -t, so a healthy
# capture lands slightly over; at a 1s duration the 80% warn band sits 0.2s away from the
# requested length, close enough that container rounding alone could spend a -10 warn penalty.
# A shortfall under half a second is not a finding at any duration.
_SHORT_GRACE_SECONDS = 0.5


def empty_probe_warning() -> str:
    """The WARN line for a test whose probe reported no video stream.

    A test log is the only surface that explains that test's numbers, so it must not
    report ChannelBin's own missing binary as a fault in the channel. parse_ffprobe()
    returns {} for both, and this test used to render the stream verdict unconditionally
    (dev/changelog/911). Every measured field is None in the missing-ffprobe state and
    none of them is evidence about the feed, which is why the two lines say opposite
    things about what was learned rather than differing in wording.
    """
    if ffprobe_missing():
        return ('ffprobe is not installed, so this test could not inspect the stream - '
                'no resolution, frame or track data was measured. See Maintenance > '
                'External tools.')
    return 'ffprobe found no video stream in recording'


def short_capture_verdict(actual: float, requested: float):
    """How badly a test's captured clip fell short of the duration it asked for.

    Returns (verdict, message) where verdict is 'fail' (the stream died with too little
    to say anything about), 'warn' (short but usable), or None (fine).

    The hard-fail threshold is min(10s, half the requested duration): unchanged at every
    duration of 20s or more, and scaling down from there so a deliberately short profile
    is judged against what it asked for.
    """
    if not requested or requested <= 0 or actual is None:
        return None, None
    fail_threshold = min(_HARD_FAIL_CEILING_SECONDS, requested * _HARD_FAIL_FRACTION)
    if actual < fail_threshold:
        return 'fail', (f'Stream ended early - captured only {actual:.1f}s '
                        f'of the {requested:.0f}s requested')
    if actual < requested * _WARN_FRACTION and (requested - actual) > _SHORT_GRACE_SECONDS:
        return 'warn', (f'Short recording: only {actual:.1f}s of the '
                        f'{requested:.0f}s requested')
    return None, None


def effective_profile(job, ct_cfg: dict):
    """The profile a health check job's run goes by: its own, else the default one, else None."""
    return job.profile or default_health_check_profile(ct_cfg)


def job_skip(job, ct_cfg: dict):
    """Which already checked channels a run of `job`'s whole list leaves out (app/check_skip.py)."""
    profile = effective_profile(job, ct_cfg)
    return profile.skip_checked if profile is not None else None


def skip_note(n: int, total: int, skip) -> str:
    """What a run says about the channels its profile left out."""
    if n == total:
        what = 'its one channel' if total == 1 else f'every one of its {total} channels'
        return f'It had nothing to test: {what} {check_skip.was(skip)}, and its health check profile skips those.'
    return (f'It left out {n} of its {total} channels: {"it" if n == 1 else "each"} {check_skip.was(skip)}, '
            f'and its health check profile skips those.')


def _skip_payload(profile) -> dict:
    skip = profile.skip_checked if profile is not None else None
    return {'skip_checked': skip, 'skip_words': check_skip.which(skip) if skip is not None else ''}


def health_check_profile_payload(ct_cfg: dict, profiles) -> dict:
    """Everything the Create-health-check modal's "What this will do" readout renders,
    for every profile at once: each profile's *effective* settings plus the list of
    fields that fell back to the global default (which is what earns the grey `default`
    pill in the UI).

    `ct_cfg` is the already-loaded `channel_testing` config dict and `profiles` the
    already-queried HealthCheckProfile list - this is built ONCE per request and handed
    to the template, never per group row (CLAUDE.md no-hidden-I/O-in-loops). Deliberately
    has no "loads config if omitted" argument for the same reason.

    A profile field set to a falsy-but-real value (screenshots_enabled=False) is a
    profile value, not an unset one: `from_default` tests `is None`, never truthiness.
    """
    default = default_health_check_profile(ct_cfg)
    entries = [{
        'id': None,
        'name': no_profile_label(ct_cfg),
        'settings': resolve_health_check_settings(ct_cfg, None),
        **_skip_payload(default),
        'from_default': [field for field, _key, _d in _HEALTH_CHECK_SETTINGS
                         if default is None or getattr(default, field) is None],
    }]
    for p in profiles:
        entries.append({
            'id': p.id,
            'name': p.name,
            'settings': resolve_health_check_settings(ct_cfg, p),
            **_skip_payload(p),
            'from_default': [field for field, _key, _d in _HEALTH_CHECK_SETTINGS
                             if getattr(p, field) is None],
        })
    return {'defaults': global_test_settings(ct_cfg), 'profiles': entries}


def monitored_channel_ids(system_targets=None):
    """Set of channel IDs covered by at least one *active recurring* health-check job -
    i.e. channels whose resolution/FPS drift will be re-checked on an ongoing basis.

    "Active recurring" is channel_groups.active_recurring_jobs()' definition, read from
    there rather than restated. Effective set per job:
      - system 'TV Guide health check' job: **one channel per guide row, plus one per group
        with no schedule of its own** - a standalone in-guide channel, or the member
        currently serving a group's row (channel_groups.system_check_targets,
        dev/changelog/752). A group's non-serving members are deliberately NOT covered:
        they go stale unless that group carries a schedule of its own, which is the
        accepted division of labor (DESIGN-channel-groups-model.md 6). This is also why
        a guide group with no schedule stops reporting its serving member as unmonitored.
      - custom job: its group's members that a run would actually test
        (channel_groups.check_run_channels - the memberships whose test_enabled is on,
        minus any whose channel-wide Channel.test_enabled is off).
      - a dynamic IPTV output category's job: the channels its search matches that are not
        left out and have checks switched on (channel_collections.check_targets).
    Which of the three a job is comes from check_owner, never from its columns.

    Single batched computation - call once and membership-test against the returned set.
    `system_targets` is check_owner.target_lists() of the TV Guide's check when the caller already holds it: working it out ranks every group's members, and a page
    that needs both asks once.
    Must be called inside an app context."""
    from . import check_owner
    from .channel_groups import active_recurring_jobs

    monitored: set[int] = set()
    for job in active_recurring_jobs():
        if system_targets is not None and check_owner.kind(job) == check_owner.OWNER_GUIDE:
            channels, skipped = system_targets
            monitored.update(ch.id for ch in channels if ch.id not in skipped)
        else:
            monitored.update(check_owner.run_ids(job))
    return monitored


def live_job_id() -> Optional[int]:
    """The check this process is running, or None. Its row is RUNNING for a reason."""
    with _lock:
        return _state.current_job_id if _state.is_running else None


def imminent_recording_conflict() -> Optional[str]:
    """A recording starting soon that argues against starting a health-check run right now.

    None = no conflict. Mirrors sync's skip_sync_if_recording_within_minutes guard
    (DESIGN-concurrency.md 5.5) - shared by run_on_demand_test_job's own defer-with-retry
    path (scheduled fires, applies to system and custom jobs alike; the occurrence is
    queued for the first free gap rather than dropped, dev/changelog/941) and the manual
    Run Now routes' warn+force pre-check (same shape as accounts.sync_conflicts, 5.4).
    """
    # Re-imported locally so tests can patch app.config.load_config (CLAUDE.md Testing).
    from .config import load_config
    from .database import Recording, REC_STATUS_SCHEDULED

    within_minutes = load_config().get('channel_testing', {}).get('skip_if_recording_within_minutes', 10)
    if not within_minutes or within_minutes <= 0:
        return None

    cutoff = datetime.utcnow() + timedelta(minutes=within_minutes)
    upcoming = Recording.query.filter(
        Recording.status == REC_STATUS_SCHEDULED,
        Recording.start_time <= cutoff,
    ).order_by(Recording.start_time).first()
    if upcoming is None:
        return None
    return (f'A recording starts within {within_minutes} minutes ("{upcoming.name}") - '
            'starting a health check run now may compete for the connection limit.')


#: What will run a check after a run of it that could not be placed (_after_unplaced_run()).
AFTER_SCHEDULE = 'schedule'   # a schedule of its own that is still ahead of it
AFTER_RESTART = 'restart'     # a one-time schedule left standing in the past
AFTER_NOTHING = 'nothing'


def _after_unplaced_run(job) -> str:
    """An AFTER_* for `job`, read before its run steps aside. A recurrence that is not paused
    fires again, and so does a one-time schedule kept through a start by hand (still
    registered, still ahead). A one-time check whose own trigger is the run stepping aside
    keeps its row SCHEDULED at a time now past, which nothing fires but startup's "missed
    scheduled time" start. Anything else has nothing ahead of it."""
    from .database import OD_JOB_STATUS_SCHEDULED
    if job.recurring:
        return AFTER_NOTHING if job.recur_paused else AFTER_SCHEDULE
    ahead = bool(job.scheduled_start_time and job.scheduled_start_time > datetime.utcnow())
    if ahead and (job.scheduler_job_id or job.status == OD_JOB_STATUS_SCHEDULED):
        return AFTER_SCHEDULE
    if job.status == OD_JOB_STATUS_SCHEDULED:
        return AFTER_RESTART
    return AFTER_NOTHING


def _defer_run_past_recording(job_id: int, ct_cfg: dict, reason: str,
                              channel_id_subset: Optional[List[int]] = None,
                              after: str = AFTER_SCHEDULE,
                              asked_for: Optional[List[int]] = None,
                              resumed: Optional[dict] = None) -> Optional[datetime]:
    """A recording blocks this scheduled run: queue one retry at the first gap long enough to
    finish it, and say so on the run log and the last-skip reason every other skip path here
    already writes to.

    The occurrence used to be dropped outright, so a recurring daily check that collided with
    a recording waited another full day and a one-off waited forever, with nothing anywhere
    saying the run had been lost (dev/changelog/941). The slot itself is found by the shared
    helper in app/scheduler.py, which the account sync's deferral also uses - the two had the
    identical skip-and-drop shape, so they get one implementation rather than two.

    A run that cannot be placed still says so rather than pretending: `retry_at` is None and
    the reason names it, which is the only honest answer when every hour in the horizon is
    inside a recording.

    `channel_id_subset`: a partial run (Test selected, a resume) stays partial across the
    deferral, so the retry carries its channels. `after` is _after_unplaced_run()'s answer,
    which words the line for a run that could not be placed: only a check with a schedule
    still ahead of it is told it runs at its next scheduled time (dev/changelog/1934).
    `resumed`: a run a restart cut off goes back in line for that time instead
    (restart_resume.wait_again()), where it can be seen and cancelled and stays one run.

    Called with _lock released, like every other skip path in this file - `_append_log` and
    the state write take _lock themselves, briefly.
    """
    from .scheduler import defer_health_check_past_recording
    from .tz_utils import format_local

    if resumed:
        from .restart_resume import wait_again
        retry_at = wait_again(job_id, resumed, channel_id_subset, ct_cfg)
    else:
        retry_at = defer_health_check_past_recording(job_id, ct_cfg, reason,
                                                     channel_id_subset=channel_id_subset,
                                                     asked_for=asked_for)
    partial = channel_id_subset is not None
    what = (f'this run of {counted(len(channel_id_subset), "channel")}' if partial
            else 'this run')
    if retry_at is not None and partial:
        # "They will be tested", not "it will retry": the check's one retry may already owe
        # more channels than these, and then tests them together.
        detail = (f'{reason} - {what} was deferred: they will be tested at '
                  f'{format_local(retry_at)}.')
    elif retry_at is not None:
        detail = f'{reason} - this run was deferred and will retry at {format_local(retry_at)}.'
    # Below, deliberately not naming WHY no retry was queued: no gap inside the horizon and
    # no scheduler to queue one on are two different causes, both logged at their own site,
    # and a run-log line that picked one would be wrong half the time.
    elif after == AFTER_SCHEDULE and partial:
        detail = (f'{reason} - {what} was skipped and could not be deferred. The check\'s next '
                  'scheduled run tests them with the rest.')
    elif after == AFTER_SCHEDULE:
        detail = (f'{reason} - this run was skipped and could not be deferred, so it will '
                  'run at its next scheduled time.')
    elif after == AFTER_RESTART:
        detail = (f'{reason} - {what} was skipped and could not be deferred. Its scheduled '
                  'time has passed, so it starts when ChannelBin next restarts unless you '
                  'start it by hand first.')
    elif after == AFTER_NOTHING:
        detail = (f'{reason} - {what} was skipped and could not be deferred. Nothing will run '
                  'it later: start it again by hand.')
    else:
        raise ValueError(f'unknown AFTER_* {after!r}')

    with _lock:
        _state.last_skip_reason = detail
    _append_log('WARN', f'Run deferred - {detail}')
    return retry_at


def _running_snapshot() -> tuple:
    """(run_kind, job id, pre-check recording id, stream-check account id) of the run holding
    the tester: _describe_run()'s arguments. Must be called with _lock held."""
    return (_state.run_kind, _state.current_job_id, _state.pre_check_recording_id,
            _state.stream_check_account_id)


def claim_for_job(job_id: int) -> Optional[tuple]:
    """Take the tester for a run of health check `job_id`, deciding and registering under one
    lock, or say what holds it: None once it is this job's, else _running_snapshot() of the run
    that has it (describe_running() words it). A route claims before it answers, so "started" is
    true when it is said and a start that loses the race is told so instead of being dropped
    behind the answer (dev/changelog/1900). The claimed run is handed to
    run_on_demand_test_job(claimed=True); a caller that cannot hand it over calls _end_run()."""
    with _lock:
        if _state.is_running:
            return _running_snapshot()
        _reset_run_state(job_id=job_id, label=f'health check job {job_id}')
    return None


def describe_running(running: tuple) -> str:
    """claim_for_job()'s answer in words, as the subject of a sentence. Needs an app context."""
    return _describe_run(*running)


def running_words() -> Optional[str]:
    """What the tester is busy with, as the subject of a sentence, or None when it is free.
    Needs an app context."""
    with _lock:
        running = _running_snapshot() if _state.is_running else None
    return _describe_run(*running) if running is not None else None


def _describe_run(run_kind: str, job_id: Optional[int], pre_check_recording_id: Optional[int],
                  stream_check_account_id: Optional[int]) -> str:
    """What the tester is busy with, as the subject of a sentence ("A manual channel test").
    Every RunState.run_kind is named, so a skip always names the real thing holding the
    tester. Needs an app context."""
    from . import db
    from .database import Account, OnDemandTestJob, Recording

    if run_kind == 'pre_check':
        rec = db.session.get(Recording, pre_check_recording_id or 0)
        return (f'A pre-recording check for "{rec.name}"' if rec is not None
                else 'A pre-recording check')
    if run_kind == 'one_off':
        return 'A manual channel test'
    if run_kind == 'game_check':
        return "A check of a game's channels"
    if run_kind == 'stream_check':
        acct = db.session.get(Account, stream_check_account_id or 0)
        return (f'The stream check of "{acct.name}"' if acct is not None
                else 'Another account\'s stream check')
    if run_kind == 'job':
        if job_id is not None:
            job = db.session.get(OnDemandTestJob, job_id)
            if job is not None:
                return f'Health check "{job.name}"'
        return 'Another health check'
    log.warning('Unknown tester run kind %r', run_kind)
    return f'A tester run of an unknown kind ({run_kind})'


def _record_skipped_for_busy_tester(app, job_id: int, running_kind: str,
                                    running_job_id: Optional[int],
                                    running_pre_check_recording_id: Optional[int]):
    """Record a scheduled fire dropped because the tester was already busy with something
    else, on the run log and last-skip reason every other skip path here already writes to
    (dev/changelog/928). Called with _lock released - do the DB work below outside _lock,
    never under it (get_status()/other lock users would deadlock); the state write and log
    append take _lock themselves, briefly, once that work is done.

    running_kind enumerates every RunState.run_kind value explicitly (CLAUDE.md "states
    are enumerated") so the reason always names the real thing holding the slot, not just
    "another health check" - a scheduled job can just as easily collide with a
    pre-recording check or a manual one-off test as with another job.
    """
    with app.app_context():
        from . import db
        from .database import OnDemandTestJob

        skipped_job = db.session.get(OnDemandTestJob, job_id)
        skipped_name = skipped_job.name if skipped_job is not None else f'job {job_id}'
        running_desc = _describe_run(running_kind, running_job_id,
                                     running_pre_check_recording_id, None)

    # The run log only. `_state.last_skip_reason` and `current_job_id` describe the run that
    # is currently going, and this skip belongs to a different job - writing them here would
    # give one field two meanings and overwrite the live run's own state, which is why the
    # log line names the skipped job explicitly instead.
    _append_log('WARN', f'Run skipped for "{skipped_name}" - '
                        f'{running_desc} is already running')


def _wait_in_line_for_busy_tester(app, job_id: int, running: tuple,
                                  channel_id_subset: Optional[List[int]],
                                  asked_for: Optional[List[int]] = None):
    """An unclaimed run found the tester busy with something else: it waits in line and starts
    when the tester is free (app/check_line.py), rather than being skipped. Named on the run log
    with what holds the tester. Called with _lock released."""
    from .check_line import add_job
    with app.app_context():
        from . import db
        from .database import OnDemandTestJob
        job = db.session.get(OnDemandTestJob, job_id)
        if job is None:
            log.error('run_on_demand_test_job: job %d not found', job_id)
            return
        name = job.name
        running_desc = _describe_run(*running)
        # A scheduled fire keeps whatever schedule it has: nothing about waiting changes it.
        add_job(job_id, channel_id_subset, keep_schedule=True, asked_for=asked_for)
    log.info('Health check job %d is waiting in line - %s is using the tester', job_id, running_desc)
    _append_log('WARN', f'Health check "{name}" is waiting in line: {running_desc} is using the '
                        'tester. It starts by itself when the tester is free.')


def _drop_covered_line_entry(app, job_id: int) -> List[int]:
    """A run of a check's whole list has started: the same check waiting in line has nothing
    left to do (check_line.covered_by_run()). Returns the channels a person picked for it, which
    this run then tests whatever its profile skips. Best-effort: the entry would only run the
    check once more."""
    from sqlalchemy.exc import SQLAlchemyError
    from .check_line import covered_by_run
    try:
        with app.app_context():
            return covered_by_run(job_id)
    except SQLAlchemyError:
        log.warning('Could not take health check job %d out of the line as its run started', job_id,
                    exc_info=True)
        return []


def _revert_job_status_after_busy_skip(app, job_id: int, deferred_until: Optional[datetime] = None):
    """Put a job row back to a resting status after a run that never tested anything.

    Every manual entry point goes through routes/channel_tests.py::_start_job_run, which commits
    status='RUNNING' and only then spawns the thread. A run that then steps aside (a recording
    running or about to start) never reaches the save of a final status, and the row would stay
    RUNNING with nothing behind it - recoverable only through the manual force-cancel route. A
    row stranded RUNNING that reaches the busy branch is put back the same way.

    Reverting only a row that still reads RUNNING is what keeps a scheduled fire (whose row was
    never set RUNNING) untouched. The caller must not call this for the job that is itself the
    busy run - see the call sites.

    `deferred_until` is the retry a run that stepped aside armed: the row then reads SCHEDULED at
    that time, which is what will happen, rather than CANCELLED over a run still to come.
    """
    with app.app_context():
        from . import db
        from .database import OnDemandTestJob
        from .db_utils import retry_on_locked
        from .database import OD_JOB_STATUS_RUNNING, OD_JOB_STATUS_SCHEDULED
        from .scheduler import finalize_on_demand_job_status

        @retry_on_locked()
        def _revert_status_and_commit():
            job = db.session.get(OnDemandTestJob, job_id)
            if job is None or job.status != OD_JOB_STATUS_RUNNING:
                return None
            if deferred_until is not None:
                job.status = OD_JOB_STATUS_SCHEDULED
                job.scheduled_start_time = deferred_until
                db.session.commit()
                return 'deferred', job.status
            kind = finalize_on_demand_job_status(job, False)
            new_status = job.status
            db.session.commit()
            return kind, new_status

        result = _revert_status_and_commit()

    if result is not None:
        kind, new_status = result
        log.warning('On-demand job %d was marked RUNNING by its manual start but its run tested '
                    'nothing - reverted to %s (%s)', job_id, new_status, kind)


def run_on_demand_test_job(app, job_id: int, channel_id_subset: Optional[List[int]] = None,
                            force: bool = False, claimed: bool = False,
                            asked_for: Optional[List[int]] = None, resumed: Optional[dict] = None):
    """Test the channels of the job's owner (check_owner.run_channels: a group's stored
    membership in position order, the live in-guide+test_enabled set for the system 'TV Guide
    health check' group, which also honors channel_testing.skip_if_recording_active, or what a
    dynamic IPTV output category's search matches, least recently checked first).

    Called from a background thread. Only one run can be active at a time.
    channel_id_subset: if provided, only test channels whose IDs appear in this list
    (in the original channel order). Used by resume/restart routes.
    asked_for: channels a person picked that this run of the whole list also answers for (the
    ones a new check was made with, or a Test selected it was merged with): tested whatever
    the check's profile skips.
    resumed: the run_state of the run a restart cut off and this one carries on
    (app/restart_resume.py); channel_id_subset is then what that run had left, and the two
    together are one run of the check.
    claimed: the caller already holds the tester for this job (claim_for_job()) - every manual
    route and the check line do, so what they told a person is what happens. Unclaimed callers
    (a schedule's trigger, a deferral's retry, the window, startup) claim here, and one that
    finds the tester busy waits in line (app/check_line.py) instead of being skipped, unless it
    is this same check's own trigger firing while it runs (dev/changelog/1900).
    force: skips the imminent_recording_conflict() check below (DESIGN-concurrency.md 5.5).
    Manual routes set this after the user has already been warned and opted to proceed
    (same warn+force shape as accounts.sync_conflicts, 5.4); a scheduled fire never passes
    it, so the check always applies there. NOTE: run_pre_check (future "Pre-record checks
    C", DESIGN-prerecord-checks.md §6) intentionally bypasses this guard entirely - it is
    not read here, so no change is needed on this end when that lands.

    Uses two short-lived app contexts (setup + teardown) with NO outer context
    wrapping _run_channel_loop. This avoids a SQLite "database is locked" error
    caused by nested app context teardowns (db.session.remove()) pulling out the
    connection that the outer context's session was using mid-loop.
    """
    running = None if claimed else claim_for_job(job_id)
    if running is not None:
        running_kind, running_job_id, running_pre_check_recording_id, _acct = running
        if running_job_id == job_id and running_kind == 'job':
            # This check's own trigger firing while it runs: the run it would start is the one
            # going now, so it is skipped and its row is left alone - reverting it would take
            # the live run's row out of RUNNING while it is still testing channels.
            log.info('Health check job %d is already running - its trigger was skipped', job_id)
            _record_skipped_for_busy_tester(app, job_id, running_kind, running_job_id,
                                             running_pre_check_recording_id)
            return
        _wait_in_line_for_busy_tester(app, job_id, running, channel_id_subset, asked_for)
        _revert_job_status_after_busy_skip(app, job_id)
        return

    channels = []
    streams = []
    skipped_ids = set()
    note = None
    wait_sec = 180
    completed = False
    skipped = False
    deferred_until = None
    loop_started = None
    whole = channel_id_subset is None or bool(resumed and resumed['whole'])

    try:
        if channel_id_subset is None:
            asked_for = sorted({*(asked_for or ()), *_drop_covered_line_entry(app, job_id)})
        # ── Phase 1: load data, set RUNNING (short-lived context) ─────────────
        with app.app_context():
            from . import db
            from .config import load_config
            from .database import (OnDemandTestJob, Recording, REC_STATUS_IN_PROGRESS,
                                   OD_JOB_STATUS_RUNNING)
            from . import check_owner

            from .db_utils import retry_on_locked

            job = db.session.get(OnDemandTestJob, job_id)
            if job is None:
                log.error('run_on_demand_test_job: job %d not found', job_id)
                # Self-heal: whatever registered this run (almost always a stray recurring
                # CronTrigger left behind after the DB row is gone - dev/docs/BUGS.md
                # 2026-08-10) would otherwise keep firing this same error forever.
                from .scheduler import health_check_retry_job_id, remove_job_if_exists
                remove_job_if_exists(f'od_job_{job_id}')
                remove_job_if_exists(health_check_retry_job_id(job_id))
                skipped = True
                return
            is_system = job.is_system

            cfg = load_config()
            ct_cfg = cfg.get('channel_testing', {})

            active_rec = None
            if is_system and ct_cfg.get('skip_if_recording_active', True):
                active_rec = Recording.query.filter_by(status=REC_STATUS_IN_PROGRESS).first()
            if active_rec is not None:
                msg = 'A recording is currently in progress'
                log.info('Deferring TV Guide health check run - %s', msg)
                deferred_until = _defer_run_past_recording(
                    job_id, ct_cfg, msg, channel_id_subset=channel_id_subset,
                    after=_after_unplaced_run(job), asked_for=asked_for, resumed=resumed)
                skipped = True
                return

            if not force:
                conflict_reason = imminent_recording_conflict()
                if conflict_reason:
                    log.info('Deferring on-demand job %d - %s', job_id, conflict_reason)
                    deferred_until = _defer_run_past_recording(
                        job_id, ct_cfg, conflict_reason, channel_id_subset=channel_id_subset,
                        after=_after_unplaced_run(job), asked_for=asked_for, resumed=resumed)
                    skipped = True
                    return

            @retry_on_locked()
            def _mark_job_running_and_commit():
                j = db.session.get(OnDemandTestJob, job_id)
                if j is not None:
                    j.status = OD_JOB_STATUS_RUNNING
                    if channel_id_subset is None:
                        j.last_run_note = None
                    db.session.commit()
                return j

            job = _mark_job_running_and_commit()

            job_settings = resolve_health_check_settings(ct_cfg, job.profile)
            wait_sec = job_settings['wait_between_channels_seconds']
            test_duration_sec = job_settings['test_duration_seconds']

            if check_owner.kind(job) == check_owner.OWNER_NONE:
                log.error('run_on_demand_test_job: job %d has no owner', job_id)
            listed, skipped_ids = check_owner.target_lists(job)
            candidates = [ch for ch in listed if ch.id not in skipped_ids]
            subset_set = set(channel_id_subset) if channel_id_subset is not None else None
            channels = [ch for ch in candidates
                        if subset_set is None or ch.id in subset_set]
            # A run of the whole list leaves out what its profile skips. A subset was named by a
            # person or is what an earlier run still owes, so it is tested whole.
            skip = job_skip(job, ct_cfg) if channel_id_subset is None else None
            if skip is not None and channels:
                gone = check_skip.skipped_ids({ch.id for ch in channels} - set(asked_for or ()), skip,
                                              datetime.utcnow())
                if gone:
                    note = skip_note(len(gone), len(channels), skip)
                    channels = [ch for ch in channels if ch.id not in gone]
            # One test per provider stream (DESIGN-provider-streams.md 6.1). Folded after
            # the subset: a resume names the rows still owed, and a row whose stream was
            # answered through another copy is not among them.
            from .stream_tests import fold
            streams = fold(channels)
        # Phase 1 context closed - connection released; channel objects are now
        # detached but their column attributes (id, name, stream_url) are intact.

        if note:
            log.info('Health check job %d: %s', job_id, note)
            _append_log('INFO', note)
        if resumed:
            note = resumed.get('note')
            _append_log('INFO', f'Carrying on where ChannelBin stopped: {len(channels)} of '
                                f'{counted(len(resumed["channel_ids"]), "channel")} left to test')
        if not channels and note:
            completed = True    # every channel was left out on purpose: a finished run, not a failure
        elif not channels:
            log.info('On-demand job %d: no valid channels found', job_id)
            if is_system:
                _append_log('WARN', 'No testable guide channels found - check Guide and Test Enabled flags')
            else:
                _append_log('WARN', 'No valid channels found for this job')
        else:
            # ── Phase 2: run tests - no outer app context ──────────────────────
            # run_channel_test() opens its own short-lived context per channel,
            # so there are no nested/concurrent sessions to cause lock conflicts.
            with app.app_context():
                from .restart_resume import note_start
                note_start(job_id, ct_cfg, [ch.id for ch in channels], whole, asked_for=asked_for,
                           note=note, resumed=resumed)
            loop_started = datetime.utcnow()
            completed = _run_channel_loop(app, streams, wait_sec, job_id=job_id,
                                          test_duration_sec=test_duration_sec,
                                          never=frozenset(skipped_ids))

    finally:
        # ── Phase 3: save final status + clear module state ───────────────────
        # A skipped run never left SCHEDULED (and never ran), so there is no final
        # status to record - just clear the module state.
        try:
            if not skipped:
                _save_job_final_status(app, job_id, completed, note, whole=whole)
            else:
                # A manual start marks the row RUNNING before its thread runs; a run that then
                # stepped aside (a recording running or about to start) never reaches the save
                # above, and the row would stay RUNNING with nothing behind it. A scheduled
                # fire's row was never RUNNING and is left as it is.
                _revert_job_status_after_busy_skip(app, job_id, deferred_until)
        except Exception:
            log.exception('run_on_demand_test_job: failed to save final status for job %d', job_id)
        # In the `finally` on purpose: a run stopped, cancelled or aborted part-way still
        # settles its groups from whatever it did measure, rather than leaving them on the
        # half-updated state the run created.
        if not skipped and channels:
            _settle_group_formats(app, sorted({*(ch.id for ch in channels),
                                               *(resumed['channel_ids'] if resumed else ())}))
        if loop_started is not None and channel_id_subset is None:
            _record_check_run(app, job_id, loop_started, completed)
        _end_run()


def _record_check_run(app, job_id: int, started: datetime, completed: bool):
    """One run of the whole check into its job's run history (`od_job_<id>`, the id its
    APScheduler entry has), which the deferral past a recording sizes its gap from and /jobs
    and the Dashboard timeline read their runtime estimate off (dev/changelog/592, 941). A
    resumed or restarted run covers only part of the group, so it is never recorded - its
    time is not the check's. A run stopped short is recorded FAILED, which the estimate
    leaves out. Best-effort: history is never worth failing a run's teardown over."""
    from sqlalchemy.exc import SQLAlchemyError
    from .database import JOB_RUN_FAILED, JOB_RUN_SUCCESS, record_job_run
    try:
        with app.app_context():
            record_job_run(f'od_job_{job_id}', started, datetime.utcnow(),
                           JOB_RUN_SUCCESS if completed else JOB_RUN_FAILED)
    except SQLAlchemyError:
        log.exception('Could not record the run history of health check job %d', job_id)


def _settle_group_formats(app, tested_channel_ids):
    """Settle the format state of every group this run gathered data for, once, when the
    run is over - the trigger half of DECIDED 9 (dev/changelog/753), plus the reconcile
    pass that used to run after every single test (dev/changelog/934).

    **Keyed on the channels actually tested, not on the job's own group.** The automatic
    "TV Guide health check" job probes one member of each guide row and one member of each
    scheduleless group (dev/changelog/752), so it has no
    group of its own - reading `job.group` instead would starve exactly the groups the
    fallback exists to serve.

    **Once per run, over a complete test map.** Mid-run half a group's members carry this
    run's numbers and the rest carry the previous run's, so the ranking that picks the
    format - the strategy's bucket, or the derived reference under highest_score - keeps
    changing and settles only by accident. Measured on the live database: Fox Sports 1's
    reference moved to 1080p60 and back to 720p60 inside 18 minutes on 2026-09-11, and
    CW's lock moved 1080p60 to 720p30 and back within 15 minutes on 09-04, each move
    changing which member a recording would start on. A format that follows the data is
    the point; one that changes several times while the data is still arriving is not.

    Both halves per group, because apply_format_strategy() reconciles only when it
    actually moved or cleared the lock: a strategy that manages no lock (highest_score,
    unmanaged) would otherwise never reconcile at all now that the per-test pass is gone.

    Best-effort per group - a failure on one must not abort the others or the run's
    teardown."""
    if not tested_channel_ids:
        return
    with app.app_context():
        from . import db
        from .config import load_config
        from .database import Channel, ChannelGroupMember
        from .channel_groups import (apply_format_strategy, evaluate_and_reconcile_group,
                                     DEFAULT_FAILING_STREAK_THRESHOLD, bitrate_window_days)
        try:
            # Hoisted once for the whole loop (CLAUDE.md no-hidden-I/O-in-per-row-loops).
            cfg = load_config()
            streak_threshold = cfg.get('channel_testing', {}).get(
                'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
            window_days = bitrate_window_days(cfg)
            # A test of one row is the format of every copy of its stream
            # (app/test_lookup.py), so a group that holds any of them has new data.
            from .test_lookup import stream_rows
            measured = set(tested_channel_ids)
            for rows in stream_rows(measured).values():
                measured.update(rows)
            groups = set()
            for start in range(0, len(measured), 900):
                streams = db.session.query(Channel.provider_channel_id).filter(
                    Channel.id.in_(sorted(measured)[start:start + 900]))
                groups.update(m.group for m in ChannelGroupMember.query.filter(
                    ChannelGroupMember.provider_channel_id.in_(streams)).all()
                    if m.group is not None)
        except Exception:
            log.exception('format strategy: could not resolve the merged channels for this run')
            return
        for group in groups:
            try:
                plan = apply_format_strategy(group, streak_threshold, window_days)
                # apply_format_strategy() reconciles for itself when it moved or cleared
                # the lock; every other case still needs the pass that logs which members
                # now differ from the group's format.
                if not (plan or {}).get('moved'):
                    evaluate_and_reconcile_group(group, streak_threshold)
            except Exception:
                log.exception('format settle failed for merged channel %s',
                              getattr(group, 'id', '?'))


def _save_job_final_status(app, job_id: int, completed: bool, note: Optional[str] = None,
                           whole: bool = True):
    with app.app_context():
        from . import db
        from .database import OnDemandTestJob
        from .db_utils import retry_on_locked
        from .scheduler import finalize_on_demand_job_status, cancel_on_demand_job_schedule

        # The scheduler next-run lookups inside are idempotent reads, safe to re-run.
        @retry_on_locked()
        def _save_final_status_and_commit():
            job = db.session.get(OnDemandTestJob, job_id)
            if job is None:
                return None
            if whole:    # a part's note is its route's: it knows what was left out
                job.last_run_note = note
            kind = finalize_on_demand_job_status(job, completed)
            if kind == 'recurring':
                is_window_job = job.recur_use_window
                db.session.commit()
                return ('recurring', is_window_job)
            if kind == 'kept':
                db.session.commit()
                return None
            # 'finished' - a genuinely-finished one-off run; a recurring job or a kept
            # schedule returns above and stays silent. A finished run announces nothing:
            # the job row it just committed carries the outcome and the time it finished,
            # and the run log carries what was tested (dev/changelog/928).
            cancel_on_demand_job_schedule(job)
            db.session.commit()
            return ('finished', None)

        result = _save_final_status_and_commit()

        if result is None:
            return
        kind, payload = result

        if kind == 'recurring':
            is_window_job = payload
            if is_window_job:
                # Outside the retry closure - a non-idempotent side effect (thread spawn)
                # must never live inside a decorated commit unit. Kicks the next window
                # job immediately instead of waiting up to dispatch_interval_minutes.
                import threading
                from .check_window import dispatch_tick
                threading.Thread(
                    target=dispatch_tick, args=(app,), daemon=True,
                    name='check-window-dispatch-kick',
                ).start()
            return


# Covers probe/screenshot/finalize time after the connect loop in the pre-check margin
# guard's worst-case formula (DESIGN-prerecord-checks.md §3) - a module constant since it's
# not something worth exposing as a config knob.
_PRE_CHECK_OVERHEAD_SECONDS = 60


def _pre_check_skip(app, recording_id: int, rec_name: Optional[str], reason: str,
                    extra: Optional[dict] = None):
    """Log PRE_CHECK_SKIPPED on the recording naming why - every skip path in run_pre_check
    funnels through here so a silently-skipped pre-check is never indistinguishable from a
    passed one (DESIGN-prerecord-checks.md §4).

    The event on the recording is the whole surface: a skipped pre-check is a fact about
    that recording, and its detail page is where somebody asking "was this checked first"
    already looks (dev/changelog/928). `rec_name` is kept for the log line below, which is
    the only place a recording is identified by name rather than by row.
    """
    from . import db
    from .database import add_recording_event, PRE_CHECK_SKIPPED
    from .db_utils import retry_on_locked

    with app.app_context():
        @retry_on_locked()
        def _commit():
            add_recording_event(recording_id, PRE_CHECK_SKIPPED, detail=reason, extra=extra)
            db.session.commit()
        _commit()

    log.info('run_pre_check: recording %s (%d) skipped - %s',
             rec_name or '?', recording_id, reason)



def _plan_test_settings(plan, ct_cfg: dict) -> dict:
    """The health check settings a game check's tests run on: its plan's profile
    (game_check.Plan.profile_id) over the global settings, or the global settings alone. Reads
    the profile; one gone since the plan was made runs on what a check with no profile does."""
    profile = None
    if plan.profile_id is not None:
        from . import db
        from .database import HealthCheckProfile
        profile = db.session.get(HealthCheckProfile, plan.profile_id)
    # A game's check needs a working channel soon out of many that are dark: one ask each.
    return dict(resolve_health_check_settings(ct_cfg, profile), ask_again=False)


def _pre_check_budget(ct_cfg: dict, test: Optional[dict] = None) -> tuple:
    """(worst_case, min_margin, retry_minutes): one check's worst-case length in seconds, the
    slack required beyond it before the recording starts, and the tester-busy retry cadence.
    Shared by run_pre_check and run_game_check (DESIGN-prerecord-checks.md §3). The length is
    `test`'s (resolve_health_check_settings(), the profile a game's check runs on,
    dev/changelog/1840) or what a check with no profile runs on (a pre-check has none). Needs an
    app context."""
    pc_cfg = ct_cfg.get('pre_check', {})
    src = test if test is not None else resolve_health_check_settings(ct_cfg, None)
    connect_retries = src['connect_retries']
    connect_timeout = src['connect_timeout_seconds']
    retry_delay = src['connect_retry_delay_seconds']
    test_duration = src['test_duration_seconds']
    worst_case = ((1 + connect_retries) * connect_timeout
                  + connect_retries * retry_delay
                  + test_duration + _PRE_CHECK_OVERHEAD_SECONDS)
    if src.get('ask_again', True):
        # A channel that may still be starting is asked again before it fails.
        worst_case += sum(_ASK_AGAIN_WAITS) + len(_ASK_AGAIN_WAITS) * (
            max(connect_timeout, _ASK_AGAIN_CONNECT_SECONDS) + _CLIP_KEEP_SECONDS)
    return worst_case, pc_cfg.get('min_margin_seconds', 60), pc_cfg.get('retry_minutes', 5)


def _game_check_covers(rec, cfg: dict) -> bool:
    """True when the game check is on and has already checked a channel for `rec`: it walks the
    recording's own channel first, so a pre-check would test it twice. Read from the tests it
    stamped, never from whether the recording is of a game - a game check that found no game
    then, was skipped or was never armed has checked nothing, and the pre-check runs as before."""
    from .database import ChannelTest
    from .game_check import settings
    return bool(settings(cfg)['enabled']) and ChannelTest.query.filter_by(
        pre_check_recording_id=rec.id).first() is not None


def _group_check_target(rec, recording_id: int, ct_cfg: dict) -> Optional[int]:
    """The row a group recording's start would pick right now, for a check before it starts
    (run_pre_check, run_game_check): record start's own pick (recorder._pick_group_start),
    so the check tests the row the start would use, another account's copy of a member
    included (DESIGN-provider-streams.md 7.1, 8.1). Blocks are asked about at the
    recording's START, not now: a block set on this recording begins when it does, and this
    runs minutes ahead of it (dev/changelog/1151). None when no member qualifies."""
    from .config import load_config
    from .recorder import _pick_group_start
    cfg = load_config()
    if ct_cfg:
        cfg = dict(cfg, channel_testing=ct_cfg)
    best = _pick_group_start(rec, recording_id, cfg, at=rec.start_time).best
    return best.id if best is not None else None


def run_pre_check(app, recording_id: int):
    """Pre-recording health check (DESIGN-prerecord-checks.md §3): test a recording's
    channel - or, for a group-backed recording, whichever member record-start would pick
    right now - a configurable lead time before the recording starts, so a dead channel
    surfaces before the recording is committed to it.

    Runs the normal single-channel path (run_channel_test), never
    run_on_demand_test_job - so it is not subject to that function's
    imminent_recording_conflict() guard (see that function's docstring for the sanctioned
    structural exception, §6). Called from scheduler.py's precheck_<recording_id>
    DateTrigger job, synchronously in the scheduler callback thread (same as
    _start_job/_stop_job).

    Uses three short-lived app contexts (load+guards / run / outcome), with NO outer
    context wrapping the run_channel_test call - same shape as run_on_demand_test_job,
    for the same reason (nested app-context teardown mid-test can pull the connection out
    from under an outer context holding a session open across the whole test duration).
    """
    from .database import Recording, ChannelTest, Channel, add_recording_event
    from .database import PRE_CHECK_PASSED, PRE_CHECK_FAILED, REC_STATUS_SCHEDULED
    from .db_utils import retry_on_locked
    from .recording_copies import start_target

    channel_id = None
    skip_reason = None
    rec_name = None
    # Set when the check tests another account's copy of the recording's stream, because
    # that is where the recording would start (dev/changelog/1885).
    copy_note = ''

    # ── Phase 1: load recording + run every guard (short-lived context) ────────
    with app.app_context():
        from . import db
        from .config import load_config

        rec = db.session.get(Recording, recording_id)
        if rec is None or rec.status != REC_STATUS_SCHEDULED:
            log.info('run_pre_check: recording %d missing or not SCHEDULED, skipping', recording_id)
            return
        rec_name = rec.name

        cfg = load_config()
        ct_cfg = cfg.get('channel_testing', {})
        pc_cfg = ct_cfg.get('pre_check', {})

        # Step 2: enablement - RecordingProfile.pre_check_enabled overrides the global
        # flag when set (tri-state: None = inherit).
        enabled = pc_cfg.get('enabled', False)
        if rec.profile is not None and rec.profile.pre_check_enabled is not None:
            enabled = rec.profile.pre_check_enabled
        if not enabled:
            log.debug('run_pre_check: disabled for recording %d, no-op', recording_id)
            return
        if _game_check_covers(rec, cfg):
            log.debug('run_pre_check: recording %d is of a game; its game check covers it',
                      recording_id)
            return

        # Step 3: margin guard - must provably vacate the connection slot before
        # rec.start_time. Worst-case test duration from what a check with no
        # profile runs on (a pre-check has none of its own).
        worst_case, min_margin, retry_minutes = _pre_check_budget(ct_cfg)

        now = datetime.utcnow()
        margin = (rec.start_time - now).total_seconds()
        if margin < worst_case + min_margin:
            skip_reason = (f'Not enough time before recording start for a pre-check '
                           f'(need ~{int(worst_case + min_margin)}s, have {int(max(margin, 0))}s)')
        else:
            # Step 4: single-run-globally check.
            with _lock:
                busy = _state.is_running
                if not busy:
                    _reset_run_state(run_kind='pre_check', pre_check_recording_id=recording_id,
                                     label=f'pre-check for recording {recording_id}')
            if busy:
                retry_at = now + timedelta(minutes=retry_minutes) if retry_minutes else None
                retry_ok = (retry_at is not None and
                           (rec.start_time - retry_at).total_seconds() >= worst_case + min_margin)
                if retry_ok:
                    from .scheduler import reschedule_precheck
                    reschedule_precheck(recording_id, retry_at)
                    log.info('run_pre_check: recording %d - tester busy, retrying at %s',
                             recording_id, retry_at)
                    return
                skip_reason = ('Tester busy with another run and no time left for a retry '
                               'before recording start' if retry_minutes else
                               'Tester busy with another run (retries disabled)')
            else:
                # Step 6: resolve the channel to test - direct, or (group-backed) the
                # row record-start would pick right now, which is record start's own
                # pick (recorder._pick_group_start).
                #
                # Guarded because the run is already registered at this point: a raise here
                # would carry is_running=True and the admission ticket out of the function
                # with no teardown, wedging the tester and everything that yields to it
                # (dev/changelog/679).
                try:
                    if rec.group_id is not None and rec.group is not None:
                        channel_id = _group_check_target(rec, recording_id, ct_cfg)
                    else:
                        channel_id = rec.channel_id
                        own = db.session.get(Channel, channel_id) if channel_id else None
                        if own is not None:
                            # The copy the start would use, so the check never passes on one
                            # account for a recording about to start on another
                            # (DESIGN-provider-streams.md 7.1).
                            from .recording_copies import kept_off_for
                            target = start_target(own, recording_id, cfg, at=rec.start_time,
                                                  kept_off=kept_off_for(rec))
                            if not target.own:
                                channel_id = target.channel.id
                                on = target.channel.account
                                copy_note = (
                                    f' Tested on account '
                                    f'"{on.name if on else target.channel.account_id}", '
                                    f'where this recording would start right now: '
                                    f'{target.why}.')
                except Exception:
                    log.exception('run_pre_check: recording %d - could not resolve a channel',
                                  recording_id)
                    channel_id = None
                    skip_reason = 'Could not resolve a channel to pre-check'
                if channel_id is not None and skip_reason is None:
                    # Nothing to learn from a channel the recording cannot start on, and the
                    # test itself would open the connection the block exists to keep free.
                    from .account_blocks import blocked_account_ids, blocked_reason, describe
                    target = db.session.get(Channel, channel_id)
                    if target is not None and blocked_account_ids(
                            [target.account_id], at=rec.start_time):
                        why = (blocked_reason(target.account_id, target.account.name,
                                              capital=True, at=rec.start_time)
                               or describe(target.account.name, None, capital=True))
                        skip_reason = why + ' when this recording starts'
                        channel_id = None
                    elif target is not None and target.stream_carried is False:
                        # The start waits for a sync to list the channel
                        # (recorder._defer_start_not_carried()); a check would open nothing.
                        from .provider_channels import NOT_CARRIED_WORDS
                        skip_reason = (NOT_CARRIED_WORDS[0].upper() + NOT_CARRIED_WORDS[1:]
                                       + ', so there is nothing to check')
                        channel_id = None
                if channel_id is None:
                    if skip_reason is None:
                        skip_reason = 'No selectable channel to pre-check (direct or via merged channel)'
                    _end_run()

    if skip_reason is not None:
        _pre_check_skip(app, recording_id, rec_name, skip_reason)
        return

    # ── Phase 2: run the test - no outer app context ────────────────────────────
    try:
        test_id = run_channel_test(app, channel_id)
    finally:
        _end_run()

    # ── Phase 3: outcome recording (short-lived context) ────────────────────────
    with app.app_context():
        from . import db
        from .database import TEST_STATUS_COMPLETED, TEST_STATUS_FAILED

        if test_id is None:
            _pre_check_skip(app, recording_id, rec_name,
                            'Could not acquire a connection slot for the pre-check')
            return

        test = db.session.get(ChannelTest, test_id)
        if test is None:
            return
        channel = db.session.get(Channel, channel_id)

        if test.status == TEST_STATUS_COMPLETED:
            from .channel_groups import effective_score
            score = effective_score(channel) if channel is not None else None
            detail = (f'{channel.name if channel else "channel"} tested OK '
                      f'(effective score {score}).{copy_note}' if copy_note else
                      f'{channel.name if channel else "channel"} tested OK '
                      f'(effective score {score})')

            @retry_on_locked()
            def _finish_passed():
                t = db.session.get(ChannelTest, test_id)
                if t is not None:
                    t.pre_check_recording_id = recording_id
                add_recording_event(recording_id, PRE_CHECK_PASSED, detail=detail)
                db.session.commit()
            _finish_passed()
        elif test.status == TEST_STATUS_FAILED:
            from .config import load_config
            from .health_score import channel_failing_reason
            reason = (channel_failing_reason(test, channel, load_config())
                     if channel is not None else test.error_detail)
            detail = f'{channel.name if channel else "channel"}: {reason or test.error_detail}'
            if copy_note:
                detail += f'.{copy_note}'

            @retry_on_locked()
            def _finish_failed():
                t = db.session.get(ChannelTest, test_id)
                if t is not None:
                    t.pre_check_recording_id = recording_id
                add_recording_event(recording_id, PRE_CHECK_FAILED, detail=detail)
                db.session.commit()
            _finish_failed()
        else:
            # CANCELLED - most likely preempted by the very recording it protects (P2).
            # Not a channel verdict, so it is observable as a skip rather than a failure;
            # still stamp provenance so the test row shows which recording it served.
            @retry_on_locked()
            def _finish_cancelled():
                t = db.session.get(ChannelTest, test_id)
                if t is not None:
                    t.pre_check_recording_id = recording_id
                db.session.commit()
            _finish_cancelled()
            cancel_reason = test.error_detail or 'aborted'
            skip_reason = f'Pre-check was cancelled before it finished ({cancel_reason})'

    if skip_reason is not None:
        _pre_check_skip(app, recording_id, rec_name, skip_reason)


def run_game_check(app, recording_id: int):
    """Check a recorded game's channels before it starts (app/game_check.py, dev/changelog/1805):
    the channel the recording would start on, then the game's channels in the order it would move
    along them, as far as its league's plan goes (game_check.plan_for(): the league's own numbers
    and profile, or channel_testing.game_check's, dev/changelog/1840), until the connection has to
    be left free for the start, another recording's check wants the tester, or a person presses
    Stop. Each check is a normal ChannelTest stamped with the recording it protects. One
    PRE_CHECK_* event per pass names every channel's turn (game_check.pass_event()). A
    single-channel recording whose own channel failed moves to the first that worked. A first
    pass that found too few working channels - or found the recording not yet of a game - arms
    one more pass game_check.LAST_PASS_LEAD before the start.

    A PPV, event or team channel is left out of the first pass and arms the last one, which then
    checks only those when the first found enough, and those first when it did not
    (DESIGN-sports-data.md 20.3). What that pass
    learns of them is for this recording's order alone (event_channels.passed_before_start()).

    A run of the tester like a pre-check (run kind 'pre_check', the same guards and margin), so
    it never runs beside another tester run and never takes a connection a recording or an IPTV
    viewer holds (run_channel_test). Called on a thread of its own from scheduler.py's
    gamecheck_<id> job: a pass can hold the tester for several minutes. Short-lived app
    contexts around each step and none across a test, for run_pre_check's reason."""
    from . import game_check as gc
    from .database import REC_STATUS_SCHEDULED, Recording

    skip_reason = None
    cands = []

    # ── Phase 1: load the recording, run every guard, list the channels ─────────
    with app.app_context():
        from . import db
        from .config import load_config
        from .sports_data import event_game_name
        from .sports_match import recording_live_game
        from .tz_utils import format_local

        rec = db.session.get(Recording, recording_id)
        if rec is None or rec.status != REC_STATUS_SCHEDULED:
            log.info('run_game_check: recording %d missing or not SCHEDULED, skipping', recording_id)
            return
        cfg = load_config()
        ct_cfg = cfg.get('channel_testing', {})
        opts = gc.settings(cfg)
        if not opts['enabled']:
            log.debug('run_game_check: disabled, recording %d left alone', recording_id)
            return
        start = rec.start_time
        now = datetime.utcnow()
        last = gc.is_last_pass(start, now)
        event = recording_live_game(rec)
        if event is None:
            # A recording can be linked to its game after this fired (a snapshot or a match that
            # arrives later), so a first pass looks once more before the start.
            if not last and start - gc.LAST_PASS_LEAD > now:
                from .scheduler import reschedule_game_check
                reschedule_game_check(recording_id, start - gc.LAST_PASS_LEAD)
            log.debug('run_game_check: recording %d is of no game played live', recording_id)
            return
        game, event_id = event_game_name(event), event.id
        rec_name, group_id, own_id = rec.name, rec.group_id, rec.channel_id
        rule = gc.rule_for(event, cfg)
        if not gc.selects(rule, recorded=True, on_output=event.id in gc.on_output_ids([event], cfg)):
            from .sports_times import check_phrase
            skip_reason = (f"The channels carrying {game} were not checked: its league "
                           f"{check_phrase(rule)} before they start, set on its page under Sports "
                           f"Schedules.")
            _pre_check_skip(app, recording_id, rec_name, skip_reason,
                            extra={'kind': 'game', 'event_id': event_id, 'rule': rule})
            return
        # The league's profile and how far it goes, or the defaults in Settings (dev/changelog/1840).
        plan = gc.plan_for(event, cfg)
        test_settings = _plan_test_settings(plan, ct_cfg)
        # Each test reads the global settings itself unless a profile replaces them.
        walk_settings = test_settings if plan.profile_id is not None else None
        worst_case, min_margin, retry_minutes = _pre_check_budget(ct_cfg, test_settings)
        wait_seconds = float(test_settings['wait_between_channels_seconds'])
        base_extra = {'kind': 'game', 'event_id': event_id, 'last_pass': last, 'start': start.isoformat()}
        early, second = [], start - gc.LAST_PASS_LEAD
        enough = last and _first_pass_found_enough(recording_id, start)
        start_id = None

        margin = (start - now).total_seconds()
        if margin < worst_case + min_margin:
            skip_reason = (f'Not enough time before the recording starts to check the channels '
                           f'carrying {game} (need about {int(worst_case + min_margin)} s, '
                           f'have {int(max(margin, 0))} s).')
        else:
            with _lock:
                busy = _state.is_running
                if not busy:
                    _reset_run_state(run_kind='pre_check', pre_check_recording_id=recording_id,
                                     label=f'game check for recording {recording_id}')
            if busy:
                retry_at = now + timedelta(minutes=retry_minutes) if retry_minutes else None
                if (retry_at is not None
                        and (start - retry_at).total_seconds() >= worst_case + min_margin):
                    from .scheduler import reschedule_game_check
                    reschedule_game_check(recording_id, retry_at)
                    log.info('run_game_check: recording %d - tester busy, retrying at %s',
                             recording_id, retry_at)
                    return
                skip_reason = (f'The tester was busy with another run and no time was left to wait '
                               f'for it, so the channels carrying {game} were not checked.')
            else:
                # Guarded because the run is registered: a raise here would carry
                # is_running=True and the admission ticket out with no teardown
                # (dev/changelog/679).
                try:
                    start_id = (_group_check_target(rec, recording_id, ct_cfg)
                                if group_id is not None and rec.group is not None else own_id)
                    cands = gc.candidates(rec, start_id, cfg, now)
                except Exception:
                    log.exception("run_game_check: recording %d - could not list the game's "
                                  'channels', recording_id)
                    cands = []
                    skip_reason = f'Could not work out which channels carry {game}.'
                if last and enough and skip_reason is None:
                    cands = gc.only(cands, lambda c: c.early)
                    if not cands:
                        log.info('run_game_check: recording %d - no PPV, event or team channel left to '
                                 'check, and its first pass found enough', recording_id)
                        _end_run()
                        return
                elif last:
                    # It always looks at those, so they go before the others, after its own channel.
                    cands.sort(key=lambda c: (c.channel_id != start_id, not c.early))
                else:
                    early = [c for c in cands if c.early]
                    cands = gc.only(cands, lambda c: not c.early)
                    if early and not cands:
                        skip_reason = gc.early_words(early, f'at {format_local(second, "day_datetime")}')
                        base_extra['reached'] = False
                if not cands and skip_reason is None:
                    skip_reason = gc.skip_words(gc.Pass())
                if skip_reason is not None:
                    _end_run()
                else:
                    with _lock:
                        _state.total_channels = min(len(cands), plan.ceiling)

    if skip_reason is not None:
        _pre_check_skip(app, recording_id, rec_name, skip_reason, extra=base_extra)
        if early:
            from .scheduler import reschedule_game_check
            reschedule_game_check(recording_id, second)
        return

    # ── Phase 2: the checks - no outer app context ──────────────────────────────
    try:
        p = _game_check_walk(
            app, cands, plan, wait_seconds, recording_id, cfg,
            out_of_time=lambda: (start - datetime.utcnow()).total_seconds() < worst_case + min_margin,
            settings=walk_settings, yield_to=_yield_for(plan, recording_id, protects_start=True, last=last),
            event_id=event_id, manual=False, for_recording=recording_id)
    finally:
        _end_run()

    # ── Phase 3: the event, a last pass, the move ───────────────────────────────
    # Read the recording again: an edit, a cancel or a delete may have landed during the pass,
    # and what was read before it must not re-arm a job they removed or replaced.
    with app.app_context():
        from . import db
        from .database import add_recording_event
        from .db_utils import retry_on_locked
        from .tz_utils import format_local

        now_rec = db.session.get(Recording, recording_id, populate_existing=True)
        if now_rec is None:
            log.info('run_game_check: recording %d was deleted during its check', recording_id)
            # The pass still ended: left as running, the game's page would call it cut off.
            gc.note_event_pass(event_id, gc.summary(p, game, plan, None), recording_id, manual=False, p=p)
            return
        unchanged = now_rec.status == REC_STATUS_SCHEDULED and now_rec.start_time == start
        next_at, later, reached = None, '', plan.reached(p)
        if unchanged and p.stop != gc.STOP_STOPPED and (early or not reached) and not last:
            if second > datetime.utcnow():
                from .scheduler import reschedule_game_check
                reschedule_game_check(recording_id, second)
                at = f'at {format_local(second, "day_datetime")}'
                next_at, later = None if reached else at, gc.early_words(early, at)
        moves = group_id is None and own_id is not None
        p.last = last
        event_type, detail = gc.pass_event(p, game, plan, next_at, start_id, moves,
                                           setup='' if plan.plain else plan.setup_words(), later=later)
        extra = {**base_extra, 'stop': p.stop, 'reached': reached,
                 'turns': [{'channel_id': t.candidate.channel_id,
                            'account_id': t.tested.account_id,
                            'outcome': t.outcome, 'test_id': t.test_id} for t in p.turns]}

        @retry_on_locked()
        def _note_pass():
            add_recording_event(recording_id, event_type, detail=detail, extra=extra)
            db.session.commit()
        _note_pass()
        gc.note_event_pass(event_id, detail, recording_id, manual=False, p=p)
        log.info('run_game_check: recording %s (%d) - %s', rec_name, recording_id, detail)

        if moves and unchanged:
            target = gc.move_target(p, own_id)
            if target is not None:
                gc.move_recording(recording_id, own_id, target, cfg, p)


def _first_pass_found_enough(recording_id: int, start: datetime) -> bool:
    """Whether the recording's first pass, for the start it has now, found what it looks for: its
    last pass is then for the PPV, event and team channels the first left out. Read from the
    pass's own event, so a restart between the two changes nothing."""
    from .database import PRE_CHECK_FAILED, PRE_CHECK_PASSED, PRE_CHECK_SKIPPED, RecordingEvent
    for event in (RecordingEvent.query.filter(
            RecordingEvent.recording_id == recording_id,
            RecordingEvent.event_type.in_((PRE_CHECK_PASSED, PRE_CHECK_FAILED, PRE_CHECK_SKIPPED)))
            .order_by(RecordingEvent.id.desc())):
        try:
            extra = json.loads(event.extra_data or '{}')
        except ValueError:
            continue
        if extra.get('kind') == 'game' and 'reached' in extra and extra.get('start') == start.isoformat():
            return bool(extra['reached'])
    return False


def _yield_for(plan, recording_id: Optional[int], protects_start: bool = False, last: bool = False):
    """What a pass on `plan` gives the tester up to between its checks, or None. Own numbers - a
    person's, or a league's (dev/changelog/1840) - can run to hundreds of checks, so such a pass
    yields to a recording's check or a health check due soon (scheduler.tester_wanted_soon()),
    never to its own recording's jobs. The default numbers make a short pass and keep the tester,
    as they always have.

    A recording's own check (`protects_start`) is the one that keeps it off a dead channel, so it
    gives way only to another recording's check, never to a health check, which can wait; and not
    at all on its `last` pass, since nothing checks again before the start."""
    if not plan.own or (protects_start and last):
        return None
    from .scheduler import tester_wanted_soon
    if protects_start:
        return lambda: tester_wanted_soon(exclude_recording=recording_id, health_checks=False)
    return lambda: tester_wanted_soon(exclude_recording=recording_id)


def _game_check_walk(app, cands, plan, wait_seconds: float, recording_id: Optional[int], cfg: dict,
                     out_of_time=None, settings: Optional[dict] = None, yield_to=None,
                     event_id: Optional[int] = None, manual: bool = False,
                     for_recording: Optional[int] = None, auto: bool = False):
    """One pass down `cands` (game_check), the tester already registered by the caller, which
    ends the run. Stops once `plan` (game_check.Plan) has what it looks for, after its ceiling of
    checks, when `out_of_time()` says the connection must be left free, when `yield_to()` says a
    recording's check or a health check wants the tester soon, or when a person presses Stop. A
    channel that passed within game_check.RECENT_PASS is counted, not checked; a channel that is
    the same provider stream as one this pass already checked takes that answer when it was
    about the stream (game_check.covered_turn) and is not checked either; an account that
    refuses a connection is not asked again, and its channels go to the other accounts that
    carry them. Each test runs on `settings` (a
    health check profile's, resolve_health_check_settings()) or the global ones, and is stamped
    with `recording_id` (None for a game nobody's recording is being checked for).

    The pass tests on every account at once (_GameQueue, dev/changelog/2426): each account
    checks the best-ranked channel left on it and is asked for another connection only
    `wait_seconds` after its own check ended, the pause a health check gives a provider; no
    account waits for another. Which account is free, which has rested and who tests next are
    app/test_workers.py's to answer, as for a health check: the walk keeps no stagger of its own.
    No more checks are in flight than the plan still needs, so a pass that looks for two working
    channels checks on two accounts at once, not on all of them. A turn keeps its place in the
    order (Turn.rank), so what worked is still read best-ranked first.

    Under a league's recording quality (`cands.judge`, game_check.PassJudge, dev/changelog/1807)
    only a channel that worked in the format it lands on counts toward the plan, and that format
    is worked out again after each check, in an app context of its own. A choice that compares
    formats (PassJudge.compares) spends the whole ceiling instead of stopping at the plan's count
    when the plan says so (Plan.compare_formats).

    `event_id` is the game: each test is stamped with it, and the pass is kept on the game as it
    goes (game_check.note_pass_start(), note_turn(), dev/changelog/1888), so its check page shows
    each turn as it ends and a pass cut off by a restart still shows what it reached. `manual`,
    `for_recording` and `auto` (the game's automatic health check) say whose pass it is."""
    from . import game_check as gc
    p = gc.Pass()
    if event_id is not None:
        with app.app_context():
            gc.note_pass_start(event_id, manual, for_recording, plan.how_words(),
                               min(len(cands), plan.ceiling), auto=auto)

    # The walk's end is kept on the game before the caller gives the tester back, on an error
    # too: a pass left marked running with nothing live behind it reads as cut off.
    try:
        queue = _GameQueue(app, cands, plan, p, recording_id, cfg, settings, out_of_time,
                           yield_to, event_id)
        workers = AccountWorkers(queue, wait_seconds, _is_stop_requested,
                                 on_error=queue.worker_failed)
        queue.workers = workers
        with _lock:
            _state.current_phase = 'testing'
            _state.workers = workers
        queue.begin()
        workers.run(queue.accounts())
        queue.end()
    except Exception as exc:
        if event_id is not None:
            with app.app_context():
                gc.note_pass_end(event_id, p, error=f'{type(exc).__name__}: {exc}')
        raise
    if event_id is not None:
        with app.app_context():
            gc.note_pass_end(event_id, p)
    return p


class _GameQueue:
    """A game check's channels, handed out to the accounts they are on: the `source` of the
    pass's AccountWorkers (app/test_workers.py, dev/changelog/2426), as _StreamQueue is a
    health check's. Each account's worker takes the best-ranked channel left that its account
    carries, tests it, and rests before its next; no account waits for another.

    What a pass promises holds with several tests in flight:

    - No test starts once the pass is closed: the plan has what it looks for, the ceiling is
      reached, `out_of_time()` or `yield_to()` said so, a person pressed Stop, or a turn
      raised. Tests in flight then finish and are kept as turns.
    - The ceiling counts tests started: the checks made plus the tests in flight. A test the
      account refused gives its place back.
    - A channel that is the same stream as one being tested now is not handed out. It takes
      that test's answer when the answer is about the stream (Pass.note_stream()), and is
      open again when it is not; its account takes its next channel meanwhile.
    - A turn that needs no connection (a recent pass, a covered channel) is kept when it
      reaches the front of the order, as a walk one at a time keeps it.
    - A channel is tested once, by the first free account that carries it
      (Candidate.carriers(), dev/changelog/2439). When that was another account's copy and its
      failure is not the stream's, the channel goes back once: for its own account, or for
      another copy when its own cannot be used. That answer is then the channel's, and the two
      tests take one place under the ceiling, kept for it meanwhile. An account that refuses a
      test leaves the channel to the others that carry it.

    `_q` guards `pending`, `_flying`, `_refused`, `_spent`, `_owed`, `_closed`, `p.turns` and `p.stop`, and is a
    leaf: no I/O, no logging and no other lock while it is held. `_one` makes the pass's
    database work (game_check.note_turn(), PassJudge.refresh()) one at a time; `_q` is taken
    inside it and never the other way round."""

    #: As _StreamQueue._HELD_TRIES: how many times one channel's test may be put off because
    #: another test held its account's seat at the last moment.
    _HELD_TRIES = 5

    def __init__(self, app, cands, plan, p, recording_id, cfg, settings, out_of_time,
                 yield_to, event_id):
        self.app, self.plan, self.p = app, plan, p
        self.recording_id, self.cfg, self.settings = recording_id, cfg, settings
        self.out_of_time, self.yield_to, self.event_id = out_of_time, yield_to, event_id
        self.judge = getattr(cands, 'judge', None)
        self.workers: Optional[AccountWorkers] = None
        self.pending = list(enumerate(cands))       # (rank, Candidate), best first
        self._names: dict = {}
        for cand in cands:
            for row in cand.carriers():
                self._names.setdefault(row.account_id, row.account_name)
        self._q = threading.Lock()
        self._one = threading.Lock()
        self._flying: dict = {}                     # account -> the Candidate it is testing
        self._refused: set = set()
        self._spent: set = set()                    # rows (channel ids) not to be opened again
        self._owed: dict = {}                       # channel -> a copy's turn that answered nothing
        self._seat_wait: set = set()                # accounts whose seat another test holds
        self._closed = False
        self._held_tries: dict = {}                 # channel -> times a test held its seat
        self._error: Optional[BaseException] = None

    def accounts(self) -> list:
        """[(account id, name)] of every account that carries a channel to test, the
        best-ranked first."""
        ids = dict.fromkeys(row.account_id for _rank, c in self.pending
                            if not c.recent_pass and c.answered_by is None for row in self._rows(c))
        return [(account_id, self._names[account_id]) for account_id in ids]

    # ── the pass's own ends ──────────────────────────────────────────────────

    def begin(self):
        with self._one:
            self._refresh_quality()
        self._settle()

    def end(self):
        """After every worker has ended: a turn's error goes to the caller, a Stop that left
        channels unchecked is said, and what needs no connection at the front is kept."""
        if self._error is not None:
            self._keep_owed()
            raise self._error
        if _is_stop_requested():
            with self._q:
                if not self._closed and self.pending and not self._found():
                    self.p.stop = self._gc.STOP_STOPPED
        else:
            self._settle()
        self._keep_owed()
        with self._q:
            if self.plan.reached(self.p):
                self.p.stop = self.plan.done_stop

    @property
    def _gc(self):
        from . import game_check
        return game_check

    def _to_ceiling(self) -> bool:
        """A choice that compares formats can only rank what it has measured, so the pass
        spends its whole ceiling when the plan says so (Plan.compare_formats)."""
        return self.plan.compare_formats and self.judge is not None and self.judge.compares

    def _found(self) -> bool:
        """Whether the pass has what it looks for. The caller holds _q."""
        return self.plan.reached(self.p) and not self._to_ceiling()

    def _close(self, stop: Optional[str] = None):
        """No test starts from here. `stop` is why, kept from the first to say so."""
        with self._q:
            if not self._closed:
                self._closed = True
                if stop is not None:
                    self.p.stop = stop
        self.workers.wake()

    def _refresh_quality(self):
        """The caller holds _one."""
        if self.judge is not None:
            with self.app.app_context():
                self.p.quality = self.judge.refresh()

    def _note(self, turn):
        """The caller holds _one, and has put `turn` in p.turns."""
        if self.event_id is not None:
            with self.app.app_context():
                self._gc.note_turn(self.event_id, turn)

    def _keep_owed(self):
        """Keep the turn of each channel whose copy was checked and answered nothing, and whose
        second test never came: that check is what is known of it."""
        with self._q:
            owed = sorted(self._owed.values(), key=lambda t: t.rank)
            self._owed.clear()
            self.p.turns.extend(owed)
        self._count(len(owed))

    @staticmethod
    def _count(n: int = 1):
        """`n` more channels checked, on the run's progress."""
        with _lock:
            _state.completed_channels += n

    def _rows(self, cand) -> list:
        """The rows of `cand` a test may still open: one waiting for its second test is its own
        account's while that can be used. The caller holds _q."""
        rows = [r for r in cand.carriers()
                if r.account_id not in self._refused and r.channel_id not in self._spent]
        if cand.channel_id in self._owed:
            return [r for r in rows if r.channel_id == cand.channel_id] or rows
        return rows

    def _front_needs_no_test(self) -> bool:
        """Whether _settle() has a channel to take off the front of the order without a
        test. The caller holds _q."""
        if not self.pending:
            return False
        cand = self.pending[0][1]
        return cand.recent_pass or cand.answered_by is not None or not self._rows(cand)

    def _settle(self):
        """Keep the turns at the front of the order that need no connection, and close the
        pass once it has what it looks for."""
        gc = self._gc
        while True:
            counted = False
            with self._one:
                with self._q:
                    if self._closed:
                        return
                    # A channel waiting for its second test that needs none now (its stream was
                    # answered) or can get none takes the answer it has, wherever it is in the
                    # order, so no place is kept for a test that will not come.
                    stuck = next((i for i, (_r, c) in enumerate(self.pending)
                                  if c.channel_id in self._owed
                                  and (c.answered_by is not None or not self._rows(c))), None)
                    if stuck is not None:
                        _rank, cand = self.pending.pop(stuck)
                        self.pending.insert(0, (_rank, cand))
                    if self._found():
                        self._closed = True
                        break
                    if not self.pending:
                        return
                    rank, cand = self.pending[0]
                    if cand.recent_pass:
                        turn = gc.Turn(cand, gc.OUTCOME_RECENT, rank=rank, ran_on=cand.recent_on)
                    elif cand.answered_by is not None:
                        # The same stream as a channel this pass checked, whose answer was
                        # about the stream: no connection is opened to learn it again.
                        turn = gc.covered_turn(cand, rank)
                        self._owed.pop(cand.channel_id, None)
                    elif not self._rows(cand):
                        turn = self._owed.pop(cand.channel_id, None)
                        counted = turn is not None
                    elif self.plan.ceiling - self.p.checked() <= 0 and not self._flying:
                        # A channel is left to check and the ceiling leaves it no place:
                        # said now, not after its account has rested for a check that
                        # will not be made.
                        self._closed = True
                        self.p.stop = gc.STOP_MAX_CHECKS
                        break
                    else:
                        return
                    self.pending.pop(0)
                    if turn is not None:
                        self.p.turns.append(turn)
                if turn is not None:
                    self._note(turn)
            if counted:
                self._count()
        self.workers.wake()

    # ── what the workers ask ─────────────────────────────────────────────────

    def _picks(self) -> tuple:
        """({account: (the index in `pending` of the channel it would test next, the row of it
        that account has)}, the accounts with a channel held back for its stream). A channel is held back while the same
        stream is being tested on another account, or a better-ranked channel of it
        still has its turn to come: a stream is checked on its best-ranked channel,
        and once. The caller holds _q."""
        flying = {c.stream_key: a for a, c in self._flying.items() if c.stream_key is not None}
        first: dict = {}        # stream -> its best-ranked channel left
        picks: dict = {}
        held = set()
        for at, (_rank, cand) in enumerate(self.pending):
            if cand.recent_pass or cand.answered_by is not None:
                continue
            rows = self._rows(cand)
            if not rows:
                continue
            key = cand.stream_key
            if key is not None:
                lead = first.setdefault(key, cand)
            for row in rows:
                account_id = row.account_id
                if key is not None and (flying.get(key, account_id) != account_id
                                        or lead is not cand):
                    held.add(account_id)
                    continue
                picks.setdefault(account_id, (at, row))
        return picks, held

    def has_more(self, account_id) -> bool:
        with self._q:
            if self._closed:
                return False
            picks, held = self._picks()
            return account_id in picks or account_id in held

    _STREAM_WAIT = 'Its next channel is the same stream as one on another account'

    def next_for(self, account_id):
        from .stream_tests import STAND_CANNOT, STAND_FREE, STAND_WAIT, standing
        gc = self._gc
        if _is_stop_requested():
            self._close(gc.STOP_STOPPED)
            return None
        self._settle()
        with self._q:
            if self._closed:
                return None
            picks, held = self._picks()
            checked = self.p.checked()
        if account_id not in picks:
            return Wait(self._STREAM_WAIT) if account_id in held else None
        # Asked before every start, on every account: a test that starts has its whole
        # worst-case length left before the recording does, however many are in flight.
        if self.out_of_time is not None and self.out_of_time():
            self._close(gc.STOP_TIME)
            return None
        if self.yield_to is not None and checked and self.yield_to():
            self._close(gc.STOP_YIELD)
            return None
        if account_id is not None:
            with self.app.app_context():
                state, why = standing({account_id: self._names[account_id]})[account_id]
            self.workers.note_cannot(account_id, why if state == STAND_CANNOT else '')
            if state == STAND_WAIT:
                # Another of the pass's tests has the seat (two accounts on one login). It
                # frees itself; a refusal there would drop this account for nothing.
                with self._q:
                    new = account_id not in self._seat_wait
                    self._seat_wait.add(account_id)
                if new:
                    self.workers.wake()     # the accounts ranked after it need not wait for it
                return Wait(why)
            # Free, or it cannot test (a recording or a viewer has its connection, a block,
            # switched off): the check is tried either way, and a refusal there is the
            # test's own to word and drops the account from the pass.
            if state not in (STAND_FREE, STAND_CANNOT):
                raise ValueError(f'unknown standing {state!r}')
        resting = self.workers.resting()
        last = False
        with self._q:
            self._seat_wait.discard(account_id)
            if self._closed:
                return None
            picks, held = self._picks()
            if account_id not in picks:
                return Wait(self._STREAM_WAIT) if account_id in held else None
            at, row = picks[account_id]
            # The ceiling counts tests started: the checks made and the tests in flight.
            # And no more tests are in flight than the plan still needs to be reached, so
            # a pass that would stop at two working channels does not open a connection on
            # every account to find them. A pass that compares formats needs every check
            # up to its ceiling.
            # The channel ahead of it may have started since this account's _settle() above,
            # and what is at the front now may be a recent pass that is all the plan still
            # needs. It is counted before this decides, or a connection is opened for nothing.
            unsettled = self._front_needs_no_test()
            # A channel waiting for its second test keeps its place, which only it can use.
            kept = sum(1 for _r, c in self.pending
                       if c.channel_id in self._owed and c is not self.pending[at][1])
            left = self.plan.ceiling - self.p.checked() - kept
            # Accounts whose check could not help: the plan has its working channels and wants
            # them on more accounts. They leave the next check to an account not seen working
            # yet, while there is one that could start a channel or is checking (dev/changelog/2440).
            # One that is only held back does not count: it may be waiting for theirs.
            # A second test is its channel's answer and is made all the same.
            idle = frozenset() if self._to_ceiling() else self.plan.counted_accounts(self.p)
            if not (set(picks) | set(self._flying)) - idle:
                idle = frozenset()
            needs = left if self._to_ceiling() else min(left, self.plan.short(self.p))
            if unsettled:
                pass
            elif self._found():
                self._closed = last = True
            elif left <= 0 and not self._flying and not kept:
                self._closed = last = True
                self.p.stop = gc.STOP_MAX_CHECKS
            elif needs <= len(self._flying):
                # One of the tests running may fail or be refused, and then another starts.
                return Wait('The tests running now may be the last this check needs')
            elif account_id in idle and self.pending[at][1].channel_id not in self._owed:
                return Wait('A channel working on it is already counted, so another account checks next')
            elif any(i < at and other not in self._flying and other not in resting and other not in idle
                     and other not in self._seat_wait for other, (i, _row) in picks.items()):
                # Tests start in rank order: an account that could start a better-ranked
                # channel now goes first, so the recording's own channel is first and the
                # last places under the ceiling go to the best channels. It is asked again
                # the moment that account starts (the wake below), or within half a second
                # when that account turned out to be resting.
                return Wait('A better-ranked channel starts first', 0.5)
            else:
                rank, cand = self.pending.pop(at)
                self._flying[account_id] = cand
        if unsettled:
            return self.next_for(account_id)    # its _settle() takes that channel off
        self.workers.wake()
        if last:
            return None
        return lambda: self._test(rank, cand, row)

    # ── one turn ─────────────────────────────────────────────────────────────

    def _test(self, rank, cand, row):
        """Check `cand` by opening `row`, the calling worker's account's copy of it, and keep
        its turn. False (no rest) when no connection was opened."""
        gc = self._gc
        account_id = row.account_id
        ran_on = row if row.channel_id != cand.channel_id else None
        held = []
        with self._q:
            tries = self._held_tries.get(row.channel_id, 0)
            self._held_tries[row.channel_id] = tries + 1
        on_held = (lambda: held.append(True)) if tries < self._HELD_TRIES else None
        turn = None
        try:
            # The channel under test is named by the test's own record (RunState.tests), as
            # in every other run kind: the game's channel list and the health checks' widget
            # read it from there (dev/docs/BUGS.md 2026-11-28 10:11 PM).
            with _logging_as(account_id, row.account_name):
                if not tries:
                    copy = f', this account\'s copy of "{cand.name}"' if row.name != cand.name else ''
                    _append_log('INFO', f'Game check: {row.name} ({row.account_name}){copy}')
                test_id = run_channel_test(self.app, row.channel_id, settings=self.settings,
                                           on_test_held=on_held)
            if held:
                pass        # no turn: the channel goes back in its place
            elif test_id is None:
                why = _refusal_words(self.app, row)
                if why != _CHANNEL_GONE and account_id is not None:
                    # The pass gives this account up (_land): why, for its line on the page.
                    from .stream_tests import refused_words
                    with self.app.app_context():
                        words = refused_words(account_id)
                    self.workers.note_cannot(account_id, words, lasting=True)
                turn = gc.Turn(cand, gc.OUTCOME_REFUSED, why, rank=rank, ran_on=ran_on)
            else:
                self.workers.note_cannot(account_id)    # it could: this test ran
                turn = _game_check_turn(self.app, cand, test_id, self.recording_id, self.cfg,
                                        self.event_id, ran_on=ran_on)
                turn.rank = rank
        except Exception as exc:
            # Closed before the channel goes back, so the wake that follows starts nothing.
            self._fail(exc)
            raise
        finally:
            self._land(rank, cand, row, turn)
        if held:
            # try_acquire() and the standing that sent us here disagreed for a moment.
            self.workers.pause(1.0)
            return False
        return test_id is not None

    def _put_back(self, rank, cand):
        """`cand` is to be tested after all: first when it waits for its second test, else in its
        place. First, because the place kept for that test is one no other channel can use: an
        account offered another channel before it would wait for a place for ever. The caller
        holds _q."""
        at = 0
        if cand.channel_id not in self._owed:
            at = next((i for i, (r, c) in enumerate(self.pending)
                       if r > rank and c.channel_id not in self._owed), len(self.pending))
        self.pending.insert(at, (rank, cand))

    def _goes_back(self, cand, row, turn) -> bool:
        """Whether `cand` is still to be tested after `row`'s `turn`, by another account that
        carries it; when so, the turn is held in `_owed` in case none gets to it. The caller
        holds _q."""
        gc = self._gc
        if turn.outcome == gc.OUTCOME_REFUSED:
            # A channel deleted mid-pass says nothing about its account, whose other channels
            # still get their turn.
            if turn.reason == _CHANNEL_GONE:
                self._spent.add(row.channel_id)
            else:
                self._refused.add(row.account_id)
            return bool(self._rows(cand))
        if turn.ran_on is None or turn.stream_fact or turn.outcome == gc.OUTCOME_PASSED:
            return False
        # The copy's failure may be its account's alone. One more account is asked, the channel's
        # own when it can be (_rows()), and no other: a channel dead everywhere must not cost a
        # connection on each.
        if cand.channel_id in self._owed:
            return False        # that was its second test
        self._spent.add(row.channel_id)
        if not self._rows(cand):
            return False
        self._owed[cand.channel_id] = turn
        return True

    def _land(self, rank, cand, row, turn):
        """`row`'s test for `cand` is over: it stops counting as in flight in the same hold of
        _q that keeps its turn, so the ceiling and a waiting copy of its stream never see
        neither. With no turn (another test held the seat, or the test raised), and when
        another account is still to test it (_goes_back()), the channel goes back in the order
        (_put_back())."""
        gc = self._gc
        with self._one:
            with self._q:
                self._flying.pop(row.account_id, None)
                if turn is not None and self._goes_back(cand, row, turn):
                    turn = None
                tested = turn is not None and turn.outcome != gc.OUTCOME_REFUSED
                if turn is None:
                    self._put_back(rank, cand)
                else:
                    owed = self._owed.pop(cand.channel_id, None)
                    if owed is not None and not tested:
                        turn, tested = owed, True   # a check's answer says more than a refusal
                    self.p.turns.append(turn)
                    if tested:
                        self.p.note_stream(turn, self.pending)
            if turn is not None:
                self._note(turn)
                if tested:
                    self._refresh_quality()
        if tested:
            self._count()
        self._settle()
        # A worker ends when nothing is left for its account, and this turn may have given it
        # something: a channel that went back, or one whose own account has just refused a test.
        with self._q:
            picks, held = ({}, set()) if self._closed else self._picks()
        for account_id in {*picks, *held} - {row.account_id}:
            self.workers.ensure(account_id, self._names[account_id])
        self.workers.wake()

    def _fail(self, exc) -> bool:
        """Close the pass on `exc`. True when it is the error end() will raise (the first)."""
        with self._q:
            first = self._error is None
            if first:
                self._error = exc
        self._close()
        return first

    def worker_failed(self, account_id, exc, _fatal: bool):
        """A turn raised, or the worker did: the pass ends as a walk one at a time ends on
        an error. No new test starts, the ones in flight finish, and end() raises the first.
        An error after the first reaches nobody that way, so it is logged here, inside an app
        context, which is what lets the ERROR reach the log-to-alert handler."""
        with self._q:
            first = self._error is None or self._error is exc
        self._fail(exc)
        if not first:
            with self.app.app_context():
                log.error('Game check: a check on account %s failed after the pass had already '
                          'ended on an error', account_id, exc_info=exc)


class GameCheckRefusal(NamedTuple):
    """Why start_game_check() started nothing: `words` for a person, `busy` when it was only the
    tester being busy with something else (worth trying again soon, unlike the rest)."""
    words: str
    busy: bool = False


def start_game_check(app, event_id: int, recording_id: Optional[int] = None,
                     manual: bool = True, wait: bool = False,
                     plan=None, channel_ids=None, left_out=None, auto=None,
                     on: bool = False) -> Optional['GameCheckRefusal']:
    """Check a game's channels now (dev/changelog/1806): a person's health check of a game
    (`manual`), or the automatic check of a game nobody records that its league checks. With
    `recording_id` the order is that recording's (its own channel first; a running recording's
    channel left out, since it holds that connection) and a SCHEDULED single-channel recording
    whose channel failed moves to one that worked, as before its start.

    `plan` (game_check.Plan, never with `recording_id`) is a person's own setup
    (dev/changelog/1835): how far the pass goes and the health check profile each check runs on,
    the league's recording quality judging what counts as working. Without it the pass runs on
    its league's (game_check.plan_for(), dev/changelog/1840): the league's own profile and numbers
    or the defaults in Settings, the quality judging only under the league's own numbers for a
    game nobody records. A pass on own numbers gives the tester up between checks when a
    recording's check or a health check is due soon (_yield_for()).

    `channel_ids` (a person's, never with `recording_id` or `plan`) is Test selected on the game's
    check page (dev/changelog/1888): the pass checks just those, in the game's own order (the one a
    recording takes), each one afresh (a pass within game_check.RECENT_PASS is not counted for
    them, since a person asked for a new test), on its league's profile. A picked channel the
    game's list leaves out (switched off for health checks, a blocked or switched-off account, no
    longer carrying the game) is not checked; its id goes on `left_out`, a list the caller passes,
    so the page can say so.

    `auto` (game_auto_check.AutoGame, never with anything above) is a pass of the game's automatic
    health check: its plan and profile are the answer's (AutoGame.base_plan()), the channels are
    the game's walk less what it already has (AutoGame.narrow()), it gives the tester up whenever
    `auto.yield_to()` says anything else wants it, and its words never move the time the check
    before the game reads (game_check.note_auto_pass()). The pass is left on `auto.result`.

    `on` (never with anything above) is the check of a game's PPV, event and team channels while it is
    on (game_check.on_events(), DESIGN-sports-data.md 20.3), recorded or not: those channels only, none
    begun later than event_channels.CHECK_UNTIL into it. The automatic check before a game leaves
    those same channels out; a person's takes what they ask for.

    Returns a GameCheckRefusal saying why nothing started, or None once the pass is under way - on a thread of its own unless `wait`, since a pass holds the tester for
    minutes. The same walk, stops and seats as a recording's own check (_game_check_walk()); a
    pass's result is kept on the game (game_check.note_event_pass()) and, for a recording, on it
    as a PRE_CHECK_* event."""
    from . import game_check as gc
    from .database import REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED, Recording, SportsEvent
    from .scheduler import tester_wanted_soon

    with app.app_context():
        from . import db
        from .config import load_config
        from .sports_data import event_game_name
        cfg = load_config()
        event = db.session.get(SportsEvent, event_id)
        if event is None:
            return GameCheckRefusal("That game is no longer stored.")
        game = event_game_name(event)
        picked = None
        if channel_ids is not None:
            if recording_id is not None or plan is not None:
                raise ValueError("Test selected runs on the game's own list, never with a recording or a plan")
            picked = set(channel_ids)
            base = gc.plan_for(event, cfg)
            plan = gc.Plan(gc.RULE_CHECKS, len(picked), profile_id=base.profile_id,
                           profile_name=base.profile_name, own=True, profile_gone=base.profile_gone)
        if plan is not None and tester_wanted_soon():
            return GameCheckRefusal(
                f"A recording's check or a scheduled health check is due to start in the next few minutes "
                f"and gets the tester first, so the channels carrying {game} were not checked. Try again "
                f"once it has run.", busy=True)
        rec = db.session.get(Recording, recording_id) if recording_id is not None else None
        if recording_id is not None and (rec is None or rec.status not in (REC_STATUS_SCHEDULED,
                                                                           REC_STATUS_IN_PROGRESS)):
            return GameCheckRefusal('The recording has finished, so there is nothing left to check for it.')
        ct_cfg = cfg.get('channel_testing', {})
        own_plan = plan is not None
        if own_plan and recording_id is not None:
            raise ValueError("a recording's check runs on its league's plan, never a person's")
        if auto is not None and (own_plan or recording_id is not None or manual):
            raise ValueError("an automatic health check runs on its own answer, for no recording and no person")
        plan = auto.base_plan() if auto is not None else (plan if own_plan else gc.plan_for(event, cfg))
        if own_plan and plan.profile_id is not None:
            from .database import HealthCheckProfile
            if db.session.get(HealthCheckProfile, plan.profile_id) is None:
                return GameCheckRefusal('That health check profile no longer exists.')
        if on and (own_plan or recording_id is not None or manual or auto is not None):
            raise ValueError('the check while a game is on is nobody\'s but the sweep\'s')
        if not on and not own_plan and auto is None and rec is None and plan.rule == gc.RULE_CHECKS and plan.profile_id is not None:
            # Its league's plan is a list of channels to check, so it skips what its profile does.
            # A plan that stops at enough working channels never skips one that works, and a check
            # before a recording is about the channels it may use.
            from .database import HealthCheckProfile
            plan = replace(plan, skip_checked_hours=db.session.get(HealthCheckProfile, plan.profile_id).skip_checked)
        test_settings = _plan_test_settings(plan, ct_cfg)
        # Each test reads the global settings itself unless a profile replaces them.
        walk_settings = test_settings if plan.profile_id is not None else None
        wait_seconds = float(test_settings['wait_between_channels_seconds'])
        now = datetime.utcnow()
        with _lock:
            busy = _state.is_running
            running = (_state.run_kind, _state.current_job_id, _state.pre_check_recording_id,
                       _state.stream_check_account_id)
            if not busy:
                if rec is not None:
                    _reset_run_state(run_kind='pre_check', pre_check_recording_id=recording_id,
                                     label=f'game check for recording {recording_id}')
                else:
                    _reset_run_state(run_kind='game_check', game_check_event_id=event_id,
                                     label=f'game check for event {event_id}')
        if busy:
            return GameCheckRefusal(
                f"{_describe_run(*running)} is using the tester, which runs one thing at a time, so "
                f"the channels carrying {game} were not checked. Try again when it finishes.", busy=True)
        out_of_time = None
        start_id = None
        early = 0
        try:
            moves = rec is not None and rec.status == REC_STATUS_SCHEDULED and rec.group_id is None
            own_id = rec.channel_id if rec is not None else None
            if on:
                cands = gc.on_candidates(event, cfg, now, judged=plan.own)
                ends = event.start_at + event_channels.CHECK_UNTIL

                def _over():
                    return datetime.utcnow() >= ends
                out_of_time = _over
            elif rec is None:
                cands = gc.event_candidates(event, cfg, now, judged=plan.own)
                if not manual and auto is None:
                    early = len(cands)
                    cands = gc.only(cands, lambda c: not c.early)
                    early -= len(cands)
                if auto is not None:
                    cands, plan = auto.narrow(cands, now)
                    out_of_time = auto.out_of_time
                elif picked is not None:
                    listed = cands
                    cands = gc.CandidateList(replace(c, recent_pass=False) for c in listed
                                             if c.channel_id in picked)
                    cands.judge = getattr(listed, 'judge', None)
                    if left_out is not None:
                        kept = {c.channel_id for c in cands}
                        left_out.extend(sorted(cid for cid in picked if cid not in kept))
                    if cands:
                        # What it looks for is what it can check, so its words count those.
                        plan = replace(plan, count=len(cands))
                elif plan.skip_checked_hours is not None:
                    # Read when the check starts, so one that waited in line skips what was
                    # checked while it waited (dev/changelog/1947).
                    cands, skipped = gc.skip_checked(cands, plan.skip_checked_hours, now)
                    plan = replace(plan, skipped=skipped)
            elif rec.status == REC_STATUS_SCHEDULED:
                # Its own channel first, or the member its group would start on, as its own check
                # walks them; and the same margin, so the connection is free again for the start.
                start_id = (_group_check_target(rec, recording_id, ct_cfg)
                            if rec.group_id is not None and rec.group is not None else own_id)
                cands = gc.candidates(rec, start_id, cfg, now)
                worst_case, min_margin, _retry = _pre_check_budget(ct_cfg, test_settings)
                begins = rec.start_time

                def _late():
                    return (begins - datetime.utcnow()).total_seconds() < worst_case + min_margin
                out_of_time = _late
            else:
                listed = gc.candidates(rec, None, cfg, now)
                cands = gc.CandidateList(c for c in listed if c.channel_id != own_id)
                cands.judge = listed.judge
        except Exception:
            # Guarded because the run is registered: a raise here would carry is_running and the
            # admission ticket out with no teardown (dev/changelog/679).
            log.exception('start_game_check: event %d - could not list its channels', event_id)
            _end_run()
            return GameCheckRefusal(f'Could not work out which channels carry {game}.')
        if not cands:
            _end_run()
            if auto is not None:
                return GameCheckRefusal(f'Nothing is left for the automatic health check of {game} to check now.')
            if on:
                return GameCheckRefusal(f'No PPV, event or team channel carrying {game} can be checked now.')
            if early and not plan.skipped:
                return GameCheckRefusal(
                    f'Every channel carrying {game} that can be checked is a PPV, event or team channel, which is '
                    f'checked once the game is on, when a check of it counts.')
            if picked is not None:
                return GameCheckRefusal(
                    'None of the channels you picked can be checked: each is switched off for health '
                    'checks, on an account that is blocked or switched off, or no longer carries the game.')
            if plan.skipped:
                return GameCheckRefusal(
                    f'Every channel carrying {game} that can be checked {check_skip.was(plan.skip_checked_hours)}, '
                    f'so none was left to check.')
            return GameCheckRefusal(gc.skip_words(gc.Pass()))
        with _lock:
            _state.total_channels = min(len(cands), plan.ceiling)
        if auto is not None:
            when, setup, yield_to = auto.when, auto.setup_words(plan), auto.yield_to
        else:
            when = 'when asked' if manual else 'while it was on' if on else 'before it starts'
            setup = '' if plan.plain else plan.setup_words()
            # A run on own numbers gives the tester up between its checks when a recording's check
            # or a health check is due (dev/changelog/1835, 1840). The automatic sweep also asks
            # before each game, and on the default numbers makes a short pass it keeps whole.
            yield_to = _yield_for(plan, recording_id)

    def _work():
        # A person's check is not stamped as the recording's: stamped tests make the pre-check
        # step aside (_game_check_covers()), and a check pressed days ahead protects no start.
        stamp = recording_id if not manual else None
        try:
            p = _game_check_walk(app, cands, plan, wait_seconds, stamp, cfg, out_of_time=out_of_time,
                                 settings=walk_settings, yield_to=yield_to, event_id=event_id,
                                 manual=manual, for_recording=recording_id, auto=auto is not None)
        finally:
            _end_run()
        if auto is not None:
            auto.result = p
        with app.app_context():
            _finish_game_check(app, event_id, recording_id, game, p, plan, when,
                               own_id, start_id, moves, manual, cfg, setup=setup, auto=auto is not None, on=on)

    if wait:
        _work()
    else:
        try:
            threading.Thread(target=_run_logged, args=(_work, f'game check of event {event_id}'),
                             name=f'gamecheck-event-{event_id}', daemon=True).start()
        except RuntimeError:
            # No thread, no pass: the run registered above must not outlive it.
            _end_run()
            raise
    return None


def _run_logged(fn, what: str):
    """Run `fn` on a thread of its own, logging a raise rather than losing it to stderr."""
    try:
        fn()
    except Exception:
        log.exception('%s raised', what)


def _finish_game_check(app, event_id, recording_id, game, p, plan, when, own_id,
                       start_id, moves, manual, cfg, setup: str = '', auto: bool = False, on: bool = False):
    """A started check's last step: its words on the game and, for a recording, a PRE_CHECK_*
    event and the move a failed own channel gets (as run_game_check's Phase 3). Reads the
    recording again: an edit, a start or a cancel during the pass wins."""
    from . import db
    from . import game_check as gc
    from .database import REC_STATUS_SCHEDULED, Recording, add_recording_event
    from .db_utils import retry_on_locked
    if recording_id is None:
        detail = gc.summary(p, game, plan, None, when=when, setup=setup, resumes=auto, on=on)
        if auto:
            gc.note_auto_pass(event_id, detail, p)
        else:
            # One that gave the tester up is looked at again while there is time.
            gc.note_event_pass(event_id, detail, None, manual, p=p, on=on and p.stop != gc.STOP_YIELD)
        log.info('Game check of %s (event %d): %s', game, event_id, detail)
        return
    rec = db.session.get(Recording, recording_id, populate_existing=True)
    if rec is None:
        gc.note_event_pass(event_id, gc.summary(p, game, plan, None, when=when, setup=setup), None, manual, p=p)
        return
    still = moves and rec.status == REC_STATUS_SCHEDULED and rec.channel_id == own_id
    p.last = gc.is_last_pass(rec.start_time, datetime.utcnow())
    event_type, detail = gc.pass_event(p, game, plan, None, start_id, still, when=when, setup=setup)
    extra = {'kind': 'game', 'event_id': event_id, 'manual': bool(manual), 'stop': p.stop,
             'turns': [{'channel_id': t.candidate.channel_id, 'account_id': t.tested.account_id,
                        'outcome': t.outcome, 'test_id': t.test_id} for t in p.turns]}

    @retry_on_locked()
    def _note():
        add_recording_event(recording_id, event_type, detail=detail, extra=extra)
        db.session.commit()
    _note()
    gc.note_event_pass(event_id, detail, recording_id, manual, p=p)
    if still:
        target = gc.move_target(p, own_id)
        if target is not None:
            gc.move_recording(recording_id, own_id, target, cfg, p)


_CHANNEL_GONE = 'the channel is gone'


def _refusal_words(app, cand) -> str:
    """Why run_channel_test took no connection for `cand` (a game_check Candidate or Copy): the user's switch or block when one
    applies, else a full account (its other refusal, a channel gone, has no account to name)."""
    with app.app_context():
        from . import db
        from .account_blocks import blocked_reason
        from .account_links import unusable_reason
        from .database import Channel
        if db.session.get(Channel, cand.channel_id) is None:
            return _CHANNEL_GONE
        why = (unusable_reason(cand.account_id, cand.account_name)
               or blocked_reason(cand.account_id, cand.account_name))
        return why or 'its account had no connection free'


def _game_check_turn(app, cand, test_id: int, recording_id: int, cfg: dict,
                     event_id: Optional[int] = None, ran_on=None):
    """What one finished check came to (`ran_on`: the copy of `cand` it opened, when not its own), with the test stamped as the recording's and as the
    game's check (ChannelTest.game_check_event_id, dev/changelog/1888)."""
    from . import game_check as gc
    from .database import (Channel, ChannelTest, SCOPE_STREAM, TEST_STATUS_COMPLETED,
                           TEST_STATUS_FAILED)
    from .db_utils import retry_on_locked
    with app.app_context():
        from . import db
        from .health_score import channel_failing_reason

        @retry_on_locked()
        def _stamp():
            t = db.session.get(ChannelTest, test_id)
            if t is None:
                return None
            t.pre_check_recording_id = recording_id
            t.game_check_event_id = event_id
            db.session.commit()
            return t.status, t.error_detail, t.scope == SCOPE_STREAM, no_picture(t)
        found = _stamp()
        if found is None:
            return gc.Turn(cand, gc.OUTCOME_CANCELLED, 'its result was not kept', test_id, ran_on=ran_on)
        status, error, stream_fact, silent = found
        if silent:
            # Working for a radio channel, and no channel to watch or record a game from.
            return gc.Turn(cand, gc.OUTCOME_FAILED, NO_PICTURE_DETAIL, test_id, stream_fact=stream_fact,
                           ran_on=ran_on)
        if status == TEST_STATUS_COMPLETED:
            return gc.Turn(cand, gc.OUTCOME_PASSED, '', test_id, stream_fact=stream_fact,
                           ran_on=ran_on)
        if status == TEST_STATUS_FAILED:
            test = db.session.get(ChannelTest, test_id)
            channel = db.session.get(Channel, (ran_on or cand).channel_id)
            reason = (channel_failing_reason(test, channel, cfg)
                      if channel is not None and test is not None else None) or error or ''
            return gc.Turn(cand, gc.OUTCOME_FAILED, reason, test_id, stream_fact=stream_fact,
                           ran_on=ran_on)
        # CANCELLED: a recording took the connection mid-check, or a person pressed Stop. Not
        # the channel's verdict.
        return gc.Turn(cand, gc.OUTCOME_CANCELLED, error or '', test_id, ran_on=ran_on)


def run_single_channel_test(app, channel_id: int, settings: Optional[dict] = None) -> Optional[int]:
    """Run one channel's test on its own, outside any health check ("Test now" on the
    channel detail page). `settings` is a health check profile's settings
    (resolve_health_check_settings()) when the caller named one, else the global ones apply.

    Deliberately NOT a one-channel OnDemandTestJob: a job would leave a permanent
    group and job row behind for every click. The result is a normal
    ChannelTest with job_id NULL, so it feeds the lifetime score and shows up in the
    channel's Test History exactly like any other observation.

    Sets the shared run state so the tester is visibly busy for the duration - a one-off
    test occupies the same single-run-globally slot as a health check, and
    run_channel_test() enforces the account connection limit underneath. Returns the
    ChannelTest id, or None when the run never happened (already busy, channel gone, or
    the account was at its connection limit)."""
    with _lock:
        if _state.is_running:
            return None
        _reset_run_state(run_kind='one_off', label='one-off test')
        _state.total_channels = 1
        _state.one_off_channel_id = channel_id

    # Everything below is guarded, not just the test: the run is already registered above,
    # so a raise anywhere past that point - a contended-SQLite OperationalError on the
    # channel fetch is the realistic one - would carry is_running=True and the KIND_TESTER
    # ticket out of this bare thread with no teardown, deferring every later sync and
    # maintenance job for the life of the process (dev/changelog/722).
    try:
        with app.app_context():
            from . import db
            from .database import Channel
            ch = db.session.get(Channel, channel_id)
            name = ch.name if ch is not None else ''
            who = _account_of(ch)

        with _logging_as(*who):
            _append_log('INFO', f'One-off test: {name}')
            return run_channel_test(app, channel_id, settings=settings)
    except Exception:
        # Logged, then re-raised - never swallowed. This runs on a bare daemon thread with
        # no excepthook, so an unlogged raise reaches stderr and nothing else, while the
        # page that started the test waits for a refresh that never comes. The app context
        # is what lets the ERROR record reach the log-to-alert handler in app/__init__.py.
        with app.app_context():
            log.exception('One-off test for channel %d failed', channel_id)
        _append_log('ERROR', 'One-off test failed - see the application log for details')
        raise
    finally:
        with _lock:
            _state.completed_channels = 1
        _end_run()


def run_channel_sample(app, account_id: int, channel_ids: List[int], settings: dict,
                       wait_seconds: float, stop_after=None):
    """Test `channel_ids` one at a time as an account's stream check (app/stream_check.py),
    resting the account `wait_seconds` between them: one account, so one worker of
    app/test_workers.py, on the caller's thread (_SampleQueue, dev/changelog/2426).

    Returns (results, busy): `busy` is the sentence naming what already holds the tester when
    nothing ran, else None. Each result is {'channel_id', 'test_id', 'signals'} - test_id
    None when the test never ran (channel gone, no free seat, a block). `stop_after(result)`
    is asked after each channel; a true answer ends the sample there. A user's Stop on the
    health check page ends it too, as it ends any run.

    One run of the tester like any other: it holds the one-run slot and the KIND_TESTER
    ticket, each test takes the account's seat through run_channel_test() so a starting
    recording preempts it, and the tested channels' groups settle once at the end
    (_settle_group_formats). Never inside an app context of the caller's."""
    with _lock:
        busy = _state.is_running
        if busy:
            running = (_state.run_kind, _state.current_job_id, _state.pre_check_recording_id,
                       _state.stream_check_account_id)
        else:
            _reset_run_state(run_kind='stream_check', label=f'stream check of account {account_id}')
            _state.stream_check_account_id = account_id
            _state.total_channels = len(channel_ids)
            _state.nominal_channel_seconds = (float(settings['test_duration_seconds'])
                                              + float(wait_seconds))
    if busy:
        with app.app_context():
            return [], _describe_run(*running)

    sample = _SampleQueue(app, channel_ids, settings, wait_seconds, stop_after)
    try:
        _append_log('INFO', f'Stream check - up to {len(channel_ids)} channels to test')
        workers = AccountWorkers(sample, wait_seconds, _is_stop_requested,
                                 on_change=sample.refresh_phase, on_error=sample.worker_failed)
        sample.workers = workers
        with _lock:
            _state.workers = workers
        with app.app_context():
            from . import db
            from .database import Account
            account = db.session.get(Account, account_id)
            name = account.name if account is not None else f'#{account_id}'
        # One account, so one worker, on this thread.
        workers.run([(account_id, name)])
        sample.end()
    finally:
        tested = [r['channel_id'] for r in sample.results if r['test_id'] is not None]
        if tested:
            _settle_group_formats(app, tested)
        _end_run()
    return sample.results, None


class _SampleQueue:
    """An account stream check's channels, in order: the `source` of its one worker
    (app/test_workers.py, dev/changelog/2426), so the rest between its tests is the same
    code every other run of tests rests on. Used from one thread (one account, whose worker
    runs on the caller's), so it has no lock."""

    def __init__(self, app, channel_ids, settings, wait_seconds, stop_after):
        self.app, self.channel_ids, self.settings = app, list(channel_ids), settings
        self.wait_seconds, self.stop_after = wait_seconds, stop_after
        self.workers: Optional[AccountWorkers] = None
        self.results: list = []
        self._at = 0
        self._closed = False
        self._error: Optional[BaseException] = None

    def has_more(self, _account_id) -> bool:
        return not self._closed and self._at < len(self.channel_ids)

    def next_for(self, account_id):
        if not self.has_more(account_id):
            return None
        i = self._at
        self._at += 1
        return lambda: self._test(i)

    def _test(self, i):
        channel_id = self.channel_ids[i]
        with self.app.app_context():
            from . import db
            from .database import Channel
            ch = db.session.get(Channel, channel_id)
            name = ch.name if ch is not None else ''
            who = _account_of(ch)
        with _logging_as(*who):
            _append_log('INFO', f'[{i + 1}/{len(self.channel_ids)}] Testing: {name}')
            ran = run_channel_test_signals(self.app, channel_id, defer_group_format=True,
                                           settings=self.settings)
        with _lock:
            _state.completed_channels = i + 1
        self.results.append({'channel_id': channel_id, 'test_id': ran.test_id,
                             'signals': ran.signals})
        if self.stop_after is not None and self.stop_after(self.results[-1]):
            self._closed = True
        return True

    def end(self):
        if self._error is not None:
            raise self._error
        if _is_stop_requested() and self.has_more(None):
            _append_log('WARN', f'Stream check stopped by user after {self._at} channels')

    def worker_failed(self, _account_id, exc, _fatal: bool):
        """A test raised: the sample ends there and end() hands the error to the caller.
        One account and one worker, so there is no second error to lose."""
        if self._error is None:
            self._error = exc
        self._closed = True

    def refresh_phase(self):
        """'waiting' through the account's rest, 'testing' otherwise, as a stream check has
        always shown."""
        with _lock:
            _testing, rest = self.workers.phase()
            _state.current_phase = 'waiting' if rest is not None else 'testing'
            _state.wait_started_at = rest[1] if rest is not None else None
            _state.wait_duration_seconds = float(self.wait_seconds) if rest is not None else None


def run_channel_test(app, channel_id: int, job_id: Optional[int] = None,
                     defer_group_format: bool = False,
                     settings: Optional[dict] = None, on_test_held=None) -> Optional[int]:
    """Run a quality test for a single channel, respecting the channel's account
    connection limit (shared with recordings - see app/connection_limits.py).

    A thin wrapper around _run_channel_test_inner(): resolves the channel's
    account and tries to reserve a connection slot before doing any real work. If
    the account is already at its limit (e.g. a recording is using its one slot),
    the test is skipped rather than run - _run_channel_loop() already treats a
    plain return here as "done with this channel, move to the next." The slot is
    always released via `finally`, however the inner test finishes (including via
    a recording preempting it mid-test through kill_active_test_for_account()).

    Returns the created ChannelTest.id, or None if the test never ran (channel
    not found, or the account was at its connection limit) - run_pre_check needs
    to distinguish "ran" from "skipped at the slot". run_channel_test_signals() is
    the same test for a caller that also wants what it saw (TestSignals).

    `defer_group_format` leaves this test's groups to the caller's own end-of-run settle
    pass rather than reconciling them here - see _settle_group_formats. A separate
    parameter rather than a read of `job_id`, because "which health check produced this
    test" and "will somebody else settle the groups afterward" are two questions and one
    flag cannot mean both.

    `settings` replaces the resolved health check settings for this one test (a dict shaped
    like resolve_health_check_settings()' answer) - an account's stream check runs short
    tests that are not any job's (app/stream_check.py). `ask_again` False in it fails a channel
    on its first answer, for a run that needs many answers quickly (_ASK_AGAIN_WAITS).

    `on_test_held` is for a run that tests on several accounts at once: when the account's
    connection is refused and nothing but another test holds it (two accounts on one login
    share their seats), it is called with no arguments in place of the skip line, and the
    caller tries the channel again once that test has ended. None still comes back.
    """
    return run_channel_test_signals(app, channel_id, job_id=job_id,
                                    defer_group_format=defer_group_format,
                                    settings=settings, on_test_held=on_test_held).test_id


def run_channel_test_signals(app, channel_id: int, job_id: Optional[int] = None,
                             defer_group_format: bool = False,
                             settings: Optional[dict] = None, on_test_held=None) -> TestRun:
    """run_channel_test(), handing back the test's raw signals beside its id (TestRun). The
    signals are this test's own, carried on its record and never through shared state, so a
    caller that has to tell a refused login from a dead channel (app/stream_check.py) reads
    the test it asked for and no other. The parameters are run_channel_test()'s."""
    with app.app_context():
        from . import db
        from .database import Channel
        from .duplicate_streams import row_key
        ch = db.session.get(Channel, channel_id)
        if ch is None:
            log.error('run_channel_test: channel %d not found', channel_id)
            _append_log('ERROR', f'Channel {channel_id} not found in database')
            return TestRun(None, TestSignals())
        account_id, account_name = _account_of(ch)
        carried = ch.stream_carried is not False
        test = ActiveTest(account_id=account_id, account_name=account_name,
                          channel_id=channel_id, stream=row_key(ch), channel_name=ch.name,
                          channel_url=ch.stream_url)

    with _logging_as(account_id, test.account_name):
        if not carried:
            # Nothing opens a channel none of the subscriptions lists
            # (DESIGN-provider-lineups.md 4.2). Not a health observation: nothing was read.
            from .provider_channels import NOT_CARRIED_WORDS
            log.info('Channel %d: skipping test - %s', channel_id, NOT_CARRIED_WORDS)
            _append_log('INFO', f'Skipped test - {NOT_CARRIED_WORDS}, so there is nothing '
                                f'to open')
            return TestRun(None, test.signals)
        return TestRun(_run_on_account(app, channel_id, test, job_id, defer_group_format,
                                       settings, on_test_held), test.signals)


def _run_on_account(app, channel_id: int, test: ActiveTest, job_id: Optional[int],
                    defer_group_format: bool, settings: Optional[dict],
                    on_test_held=None) -> Optional[int]:
    """Take the account's connection for `test`, run it and give the connection back.
    run_channel_test_signals()'s body, with this thread's log lines already naming the
    account. None when the account had no connection for it."""
    from . import connection_limits as connlim
    account_id = test.account_id
    held = False
    # Register the test's record BEFORE asking for the slot, not after and not later
    # alongside the ffmpeg proc: kill_active_test_for_account() finds the test by it, so
    # any gap between the acquire and the registration is a window where a preempting
    # recording strips the slot silently and the test launches ffmpeg without one. A
    # record with no slot yet is harmless: a kill is only ever sent for a slot that was
    # held, and a refusal takes the record back off in the `finally` below.
    with _lock:
        _state.tests[account_id] = test
    try:
        with app.app_context():
            held = connlim.try_acquire(account_id, 'test', channel_id)
            if not held:
                # A block is not a limit being hit and must not read as one: the user asked
                # for the account to be left alone, and this skip is that request being
                # honored.
                from .account_blocks import blocked_reason
                from .account_links import unusable_reason
                name = test.account_name
                # Every host or login turned off is the user's switch too
                # (dev/changelog/1670).
                blocked = unusable_reason(account_id, name) or blocked_reason(account_id, name)
                if blocked:
                    log.info('Channel %d: skipping test - %s', channel_id, blocked)
                    _append_log('INFO', f'Skipped test - {blocked}')
                    return None
                if (on_test_held is not None and connlim.test_seat_standing([account_id])
                        .get(account_id) != connlim.SEAT_NONE):
                    # Not a skip: only a test has the seat, which frees itself when that test
                    # ends (or already has, between the refusal and this question), and the
                    # caller asked to be told so it can try again (run_channel_test()).
                    log.debug('Channel %d: account %d is held by another test', channel_id,
                              account_id)
                    on_test_held()
                    return None
                log.info('Channel %d: skipping test - account %d at its connection limit',
                         channel_id, account_id)
                _append_log('WARN', 'Skipped test - account at its connection limit (in use '
                                    'by a recording)')
                return None
        return _run_channel_test_inner(app, channel_id, test, job_id=job_id,
                                       defer_group_format=defer_group_format,
                                       settings_override=settings)
    finally:
        # The connection and the record go on every path: a test that finished, one a
        # recording preempted, one that raised, one that was refused its slot. Only this
        # test's own record: a thread left over from an earlier run must not take another
        # run's test off the list.
        try:
            if held:
                with app.app_context():
                    connlim.release(account_id, 'test', channel_id)
        finally:
            with _lock:
                test.proc = None
                test.preemptible = False
                if _state.tests.get(account_id) is test:
                    del _state.tests[account_id]
                    if test.test_id is not None:
                        # Only a test that ran: a refused one showed nothing worth keeping.
                        _state.last_tests[account_id] = {
                            **test.status(), 'ended_at': datetime.utcnow().isoformat()}


def _run_channel_test_inner(app, channel_id: int, test: ActiveTest,
                            job_id: Optional[int] = None,
                            defer_group_format: bool = False,
                            settings_override: Optional[dict] = None):
    """Run a quality test for a single channel and persist results to ChannelTest.

    `test` is this test's record, already registered by the caller: everything this
    function knows about the test in flight is written there, never on the run.
    `defer_group_format` and `settings_override`: see run_channel_test."""
    with app.app_context():
        from . import db
        from .config import load_config, resolve_ffmpeg_path
        from .database import (
            Channel, ChannelTest, OnDemandTestJob,
            TEST_STATUS_COMPLETED, TEST_STATUS_FAILED, TEST_STATUS_CANCELLED,
        )

        ch = db.session.get(Channel, channel_id)
        if ch is None:
            log.error('run_channel_test: channel %d not found', channel_id)
            _append_log('ERROR', f'Channel {channel_id} not found in database')
            return

        cfg = load_config()
        from .accounts import normalize_url
        stream_url = normalize_url(ch.stream_url, ch.account, cfg)
        # The seat run_channel_test() took may be on one of the account's listed logins;
        # the test is launched with that login's credentials (app/account_links.py).
        stream_url, _login_id, test_host_login_id, carrier = render_held_login(
            stream_url, ch.account_id, 'test', channel_id)
        with _lock:
            # Overrides the stored spelling the record was made with - this is the URL
            # actually handed to ffmpeg below, so the live status/log must reflect any
            # normalization-mode change too.
            test.channel_url = stream_url
        ct_cfg = cfg.get('channel_testing', {})
        job = db.session.get(OnDemandTestJob, job_id) if job_id else None
        settings = (settings_override if settings_override is not None
                    else resolve_health_check_settings(ct_cfg, job.profile if job else None))
        duration = settings['test_duration_seconds']
        screenshots_enabled = settings['screenshots_enabled']
        screenshot_dir = image_dir(cfg, SCREENSHOTS)
        keep_screenshots = ct_cfg.get('screenshots_keep_count', 5)
        keep_history = ct_cfg.get('test_history_keep', 0)
        connect_retries = settings['connect_retries']
        connect_timeout = settings['connect_timeout_seconds']
        retry_delay = settings['connect_retry_delay_seconds']
        placeholder_check_enabled = ct_cfg.get('placeholder_source_check', True)
        ffmpeg_path = resolve_ffmpeg_path(cfg['ffmpeg']['path'])
        stall_threshold = 15

        test_started = datetime.utcnow()

        with _lock:
            test.started_at = test_started

        from .db_utils import retry_on_locked

        with _lock:
            run_kind = _state.run_kind if _state.is_running else None

        @retry_on_locked()
        def _create_test_row_and_commit():
            row = ChannelTest(
                channel_id=channel_id,
                job_id=job_id,
                run_kind=run_kind,
                test_started_at=test_started,
                status=TEST_STATUS_FAILED,
                drop_count=0,
                # Who carries the test's stream (DESIGN-provider-lineups.md 6.1).
                **carrier.columns(),
            )
            db.session.add(row)
            # The id is read before the commit, not after: reading it afterward reloads the
            # row, and that read's transaction would keep a pooled connection checked out
            # for the whole capture. With a test per account in flight that is a connection
            # per account held idle (8 of the background pool's 12, measured,
            # dev/changelog/2419).
            db.session.flush()
            row_id = row.id
            db.session.commit()
            return row_id

        channel_name = ch.name
        test_id = _create_test_row_and_commit()
        with _lock:
            test.test_id = test_id

        # A bounded test can be 100-200+ MB and a health-check run does this once per
        # channel for hours; '' (the default) uses the system temp dir, same as any
        # other bounded scratch file. channel_testing.capture_scratch_dir lets an
        # operator redirect it if their system temp dir is constrained.
        scratch_dir = ct_cfg.get('capture_scratch_dir') or None
        if scratch_dir:
            os.makedirs(scratch_dir, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(suffix='.ts', prefix=f'ch_test_{channel_id}_',
                                            dir=scratch_dir)
        os.close(tmp_fd)
        clip_path = f'{tmp_path}.clip'      # an offline clip kept while the channel is asked again

        proc = None
        connected = False
        drop_count = 0
        error_detail = None
        quality_fail_msg = None
        bytes_received = 0
        resolution = None
        fps = None
        bitrate_kbps = None
        actual_duration = None
        frame_count = None
        frame_pct = None
        expected_frames = None
        # Stream quality profile (DESIGN-stream-quality-profile.md) - informational only.
        video_codec = None
        pix_fmt = None
        bit_depth = None
        chroma_subsampling = None
        interlaced = None
        coded_resolution = None
        is_vfr = None
        bpp_frame = None
        timeline_gap_count = None
        timeline_gap_seconds = None
        video_track_count = None
        audio_track_count = None
        extra_tracks_json = None
        screenshot_path = None
        status = TEST_STATUS_FAILED
        connect_attempts_used = 0
        probe = {}

        from .proc_utils import build_capture_cmd
        # Paced: a bounded test must occupy its configured wall-clock duration or stall
        # detection and bitrate sampling run over an abbreviated window
        # (dev/docs/BUGS.md 2026-06-28 04:40 pm).
        cmd = build_capture_cmd(cfg, stream_url, tmp_path, duration, pace_realtime=True)

        max_attempts = connect_retries + 1
        with _lock:
            test.max_connect_attempts = max_attempts

        try:
            launch_mono = None
            stderr_thread = None

            clip_seconds = None     # how long the offline clip said it was, when one was served

            def is_clip(head) -> bool:
                return placeholder_check_enabled and declared_input_seconds(head) is not None

            asks = 1 + len(_ASK_AGAIN_WAITS) if settings.get('ask_again', True) else 1
            for ask in range(asks):
                ask_connect_timeout = (max(connect_timeout, _ASK_AGAIN_CONNECT_SECONDS)
                                       if ask else connect_timeout)
                connected, error_detail, stderr_thread, stderr_head = False, None, None, []
                drop_count = 0          # what stalled in a clip says nothing about the channel
                attempts = 1 if ask else max_attempts
                for attempt in range(attempts):
                    if _is_stop_requested():
                        break
                    if _is_preempted(test):
                        break

                    connect_attempts_used += 1
                    with _lock:
                        test.connect_attempt = attempt + 1

                    if attempts > 1:
                        _append_log('INFO', f'Connection attempt {attempt + 1}/{attempts}')
                    else:
                        _append_log('INFO', 'Connecting to stream…')

                    # Clear temp file for a fresh attempt
                    try:
                        open(tmp_path, 'wb').close()
                    except OSError:
                        pass

                    preempted_after_register = False
                    try:
                        proc = subprocess.Popen(
                            cmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE,  # drained by _drain_stderr thread below
                            text=True,
                        )
                        stderr_buf: collections.deque = collections.deque(maxlen=50)
                        stderr_head: list = []
                        stderr_thread = threading.Thread(
                            target=_drain_stderr,
                            args=(proc.stderr, stderr_buf, stderr_head),
                            daemon=True,
                        )
                        stderr_thread.start()
                        with _lock:
                            test.proc = proc
                            # Re-read the flag in the SAME locked block that registers the
                            # proc. This is what makes the race airtight: a preempting
                            # recording either sees the registered proc and kills it, or set
                            # the flag before registration and we kill our own proc one
                            # instruction later. Never split this read into its own lock.
                            preempted_after_register = test.preempted
                    except Exception as exc:
                        error_detail = f'Failed to launch ffmpeg: {mask_creds_in_text(str(exc))}'
                        log.error('Channel %d: %s', channel_id, error_detail)
                        _append_log('ERROR', error_detail)
                        _append_log('ERROR', f'Stream URL: {mask_creds(stream_url)}')
                        break

                    if preempted_after_register:
                        terminate_or_kill(proc)
                        proc = None
                        with _lock:
                            test.proc = None
                        break

                    launch_mono = time.monotonic()
                    got_byte = wait_for_file_data(lambda: tmp_path, ask_connect_timeout,
                                                  stop_check=_is_stop_requested, proc=proc)

                    if got_byte:
                        _append_log('INFO', 'Stream connected' + (f' on attempt {attempt + 1}' if attempt else ''))
                        connected = True
                        break

                    # No data - classify failure, kill, and maybe retry
                    exit_code_before_kill = proc.poll()
                    if exit_code_before_kill is None:
                        # ffmpeg still running: server never sent data (hung connection)
                        terminate_or_kill(proc, hard=True)
                        fail_class = 'Connection timed out - server did not respond (hung connection)'
                    else:
                        fail_class = None  # filled below after stderr drain

                    stderr_thread.join(timeout=2.0)
                    stderr_snippet = _extract_stderr_error(list(stderr_buf))
                    with _lock:
                        test.signals = TestSignals(
                            stderr='\n'.join(stderr_buf), hung=exit_code_before_kill is None)

                    # ffmpeg exited because the stream host did not resolve: the one failure
                    # that rolls the account's host list (app/account_links.py). Rate-limited
                    # there, so asking on every attempt costs nothing; this test still fails on
                    # the host it opened, and the next one opens on the rolled URL.
                    if exit_code_before_kill is not None and is_resolution_failure('\n'.join(stderr_buf)):
                        roll_host_for_channel(channel_id, trigger=f'Health check of channel {channel_id}',
                                              host_login_id=test_host_login_id)
                    # Likewise a refusal of the login this test's seat is on: stamped so the
                    # next capture on the account takes a seat on another login.
                    if exit_code_before_kill is not None and is_credential_refusal('\n'.join(stderr_buf)):
                        note_refusal_for_holder('test', channel_id,
                                                trigger=f'Health check of channel {channel_id}',
                                                stderr_tail='\n'.join(stderr_buf))

                    if exit_code_before_kill is not None:
                        code_str = f' (exit code {exit_code_before_kill})'
                        if stderr_snippet:
                            fail_class = f'Connection failed - ffmpeg exited with error: {stderr_snippet}{code_str}'
                        else:
                            fail_class = f'Connection failed - ffmpeg exited immediately{code_str}'

                    proc = None
                    with _lock:
                        test.proc = None

                    if attempt < attempts - 1:
                        _append_log('WARN', f'Attempt {attempt + 1}/{attempts}: {fail_class} - waiting {retry_delay}s before retry')
                        _interruptible_sleep(retry_delay)
                        # proc is None across the sleep, so a preemption landing here is
                        # exactly the G2 window - re-check before looping into another Popen.
                        if _is_preempted(test):
                            break
                    else:
                        error_detail = f'No data received after {connect_attempts_used} connection {plural(connect_attempts_used, "attempt")}: {fail_class}'
                        _append_log('ERROR', error_detail)
                        _append_log('ERROR', f'URL: {mask_creds(stream_url)}')

                if connected and proc:
                    # Stall-poll for remaining duration. The floor keeps a slow-connecting
                    # test polling for a useful window, but never past the length the test
                    # asked for - a 5s profile that sat here for a 10s minimum would spend
                    # more time watching a finished capture than making one.
                    elapsed = time.monotonic() - launch_mono if launch_mono else 0
                    remaining = max(min(10.0, duration), duration - elapsed)
                    drop_count = _poll_for_stalls(
                        tmp_path,
                        duration=remaining,
                        stall_threshold=stall_threshold,
                        proc=proc,
                        stop_check=lambda: _is_stop_requested() or (
                            time.monotonic() - launch_mono >= _CLIP_KEEP_SECONDS
                            and is_clip(stderr_head)),
                        test=test,
                    )

                if os.path.exists(tmp_path):
                    try:
                        bytes_received = os.path.getsize(tmp_path)
                    except OSError:
                        bytes_received = 0

                if proc is not None:
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        terminate_or_kill(proc, hard=True)
                    proc = None
                    with _lock:
                        test.proc = None

                if stderr_thread is not None:
                    stderr_thread.join(timeout=2.0)

                if connected:
                    clip_seconds = (declared_input_seconds(stderr_head)
                                    if placeholder_check_enabled else None)
                elif clip_seconds is not None:
                    # Asked again and nothing came: the clip is still all this channel has
                    # shown, and its picture is still there to look at.
                    os.replace(clip_path, tmp_path)
                    bytes_received = os.path.getsize(tmp_path)
                    connected, error_detail = True, None
                if clip_seconds is not None:
                    why = f'The provider answered with a {clip_seconds:.0f}s clip instead of the channel'
                elif not connected and ask + 1 < _SILENT_ASKS and _may_be_starting(test.signals):
                    why = 'Nothing came from the channel'
                else:
                    break
                if ask + 1 >= asks or _is_stop_requested() or _is_preempted(test):
                    break
                wait = _ASK_AGAIN_WAITS[ask]
                _append_log('WARN', f'{why}. It may still be starting, so asking again in {wait:.0f}s')
                if clip_seconds is not None:
                    os.replace(tmp_path, clip_path)
                _interruptible_sleep(wait)

            if connected:
                _append_log('INFO', f'Recording complete - {bytes_received:,} bytes received')

            if connected:
                try:
                    probe = _parse_ffprobe(tmp_path)
                    resolution = probe.get('resolution')
                    fps = probe.get('fps')
                    actual_duration = probe.get('duration')
                    frame_count = probe.get('frame_count')

                    # Stream quality profile - reads more of the same ffprobe JSON, no
                    # extra decode. Informational only (never feeds health_score).
                    video_codec = probe.get('video_codec')
                    pix_fmt = probe.get('pix_fmt')
                    bit_depth = probe.get('bit_depth')
                    chroma_subsampling = probe.get('chroma_subsampling')
                    interlaced = probe.get('interlaced')
                    coded_resolution = probe.get('coded_resolution')
                    is_vfr = probe.get('is_vfr')

                    # Multi-track detection (dev/changelog/564) - video_codec/audio_codec
                    # above already describe track 0; this captures everything beyond it.
                    probe_video_tracks = probe.get('video_tracks') or []
                    probe_audio_tracks = probe.get('audio_tracks') or []
                    video_track_count = len(probe_video_tracks) or None
                    audio_track_count = len(probe_audio_tracks) or None
                    extra_tracks = (
                        [{'type': 'video', **t} for t in probe_video_tracks[1:]]
                        + [{'type': 'audio', **t} for t in probe_audio_tracks[1:]]
                    )
                    if extra_tracks:
                        extra_tracks_json = json.dumps(extra_tracks)
                        _append_log('INFO', f'{len(probe_video_tracks)} video, '
                                    f'{len(probe_audio_tracks)} audio track(s) detected')

                    if actual_duration is not None:
                        bitrate_kbps = (bytes_received * 8) / actual_duration / 1000 if actual_duration > 0 else None
                    else:
                        bitrate_kbps = (bytes_received * 8) / duration / 1000

                    # Quality-profile stats (informational). bits/pixel/frame is a pure
                    # efficiency number; the timeline scan is a second ffprobe over the
                    # same clip (reuse of the seek-damage scanner), bounded by clip length.
                    from .probe import (bits_per_pixel_frame, expected_frame_count,
                                        scan_video_timeline)
                    if resolution and fps and bitrate_kbps:
                        try:
                            w_px, h_px = (int(x) for x in resolution.split('x'))
                            bpp_frame = bits_per_pixel_frame(bitrate_kbps * 1000, w_px, h_px, fps)
                        except (ValueError, AttributeError):
                            bpp_frame = None
                    timeline = scan_video_timeline(tmp_path)
                    if timeline:
                        timeline_gap_count = timeline.get('gap_count')
                        timeline_gap_seconds = timeline.get('gap_seconds')

                    # Scanned before this, not after: the decode span it measures is the
                    # only honest denominator here, and the container duration it replaces
                    # cost every short test a few points of health score for frames that
                    # were never missing (dev/changelog/896).
                    if frame_count:
                        expected_frames = expected_frame_count(
                            fps,
                            dts_span_seconds=(timeline or {}).get('dts_span_seconds'),
                            fallback_duration=actual_duration)
                        if expected_frames and expected_frames > 0:
                            frame_pct = round(frame_count / expected_frames * 100, 1)

                    if resolution:
                        fps_str = f'{fps:.1f}fps' if fps else 'unknown fps'
                        dur_str = f'{actual_duration:.0f}s' if actual_duration else '?s'
                        frame_str = f'  |  frames: {frame_count:,}/{int(expected_frames):,} ({frame_pct:.1f}%)' if frame_pct is not None else ''
                        _append_log('INFO', f'Video: {resolution} @ {fps_str}  |  bitrate: {bitrate_kbps:.0f} kbps  |  duration: {dur_str}{frame_str}')
                    else:
                        _append_log('WARN', empty_probe_warning())
                    if probe.get('audio_codec'):
                        ach = probe.get('audio_channels') or 0
                        asr = probe.get('audio_sample_rate') or 0
                        abr = probe.get('audio_bitrate_kbps')
                        lang = probe.get('audio_language') or ''
                        a_parts = [probe['audio_codec'].upper()]
                        if ach:
                            a_parts.append(f'{ach}ch')
                        if asr:
                            a_parts.append(f'{asr // 1000}kHz')
                        if abr:
                            a_parts.append(f'{abr:.0f}kbps')
                        if lang:
                            a_parts.append(lang)
                        _append_log('INFO', 'Audio: ' + ' '.join(a_parts))
                except Exception as exc:
                    _append_log('WARN', f'ffprobe failed: {exc}')

            # Whatever is judged below, a channel that sent a picture gets a screenshot of it: a
            # verdict can be wrong, and the clip a provider sends can say why.
            got_picture = connected and bytes_received > 0

            # Is the provider serving a FILE rather than a feed? Read from the capture's own
            # connection (declared_input_seconds()) and before the bitrate rule below, so a
            # clip is named as one instead of being reported as a channel with a bad picture
            # (dev/changelog/957, 2461).
            if connected and clip_seconds is not None:
                with _lock:
                    test.signals.placeholder = True
                connected = False
                status = TEST_STATUS_FAILED
                asked = f', asked {ask + 1} times' if ask else ''
                quality_fail_msg = error_detail = (
                    f'{PLACEHOLDER_DETAIL}: this URL serves a finite {clip_seconds:.0f}s file, '
                    f'not a live stream{asked} - the provider is answering with its "channel '
                    f'offline" clip')
                _append_log('ERROR', error_detail)

            if connected and bitrate_kbps is not None and resolution:
                br_threshold, tier_label = bitrate_limit(resolution, ct_cfg)
                if bitrate_kbps <= br_threshold:
                    fail_msg = f'Low bitrate: {bitrate_kbps:.0f} kbps for {resolution} ({tier_label} threshold: {br_threshold} kbps)'
                    error_detail = (error_detail + '; ' + fail_msg) if error_detail else fail_msg
                    quality_fail_msg = fail_msg
                    _append_log('ERROR', fail_msg)

            if connected and actual_duration is not None:
                verdict, verdict_msg = short_capture_verdict(actual_duration, duration)
                if verdict == 'fail':
                    connected = False
                    status = TEST_STATUS_FAILED
                    error_detail = verdict_msg
                    _append_log('ERROR', f'{verdict_msg} - marking FAILED')
                elif verdict == 'warn':
                    error_detail = verdict_msg
                    _append_log('WARN', verdict_msg)

            if screenshots_enabled and got_picture:
                shot_name = f'ch_{channel_id}_{test_started.strftime("%Y%m%d_%H%M%S")}.jpg'
                shot_path = os.path.join(screenshot_dir, shot_name)
                # images_dir can change in Settings without a restart, so the folder the
                # startup pass created may not be this one.
                try:
                    os.makedirs(screenshot_dir, exist_ok=True)
                except OSError as exc:
                    _append_log('WARN', f'Cannot create screenshot directory {screenshot_dir}: {exc}')
                shot_ok, color_warn, recaptured = _capture_screenshot_with_recapture(
                    tmp_path, shot_path, ffmpeg_path, probe, actual_duration)
                if shot_ok:
                    screenshot_path = shot_path
                    with _lock:
                        test.screenshot_path = shot_path
                    if color_warn:
                        note = ' - recaptured from later in the clip, still blank' if recaptured else ''
                        full_warn = color_warn + note
                        _append_log('WARN', full_warn)
                        # A failed test already says why; a black clip is not a second reason.
                        if connected:
                            error_detail = (error_detail + '; ' + full_warn) if error_detail else full_warn
                    elif recaptured:
                        _append_log('WARN', 'First screenshot was blank/uniform - recaptured from later in the clip and found real content')
                    else:
                        _append_log('INFO', 'Screenshot captured')
                else:
                    _append_log('WARN', 'Screenshot capture failed (stream may be audio-only or clip too short)')

            if connected and not quality_fail_msg and probe.get('audio_codec') and not (video_codec or resolution):
                # It works, for a radio channel; a game is never taken from it (test_lookup.no_picture()).
                error_detail = f'{error_detail}; {NO_PICTURE_DETAIL}' if error_detail else NO_PICTURE_DETAIL
                _append_log('WARN', NO_PICTURE_DETAIL)

            with _lock:
                was_preempted = test.preempted
                # Stop being preemptible in the SAME locked block that reads the flag.
                # This test can no longer act on a preemption, so from here on
                # kill_active_test_for_account() must not match it: a preempt landing in
                # the finalize tail below (health scoring, group recheck, screenshot
                # cleanup - seconds of DB work) would report a test stopped that had
                # already finished with its own verdict. The record stays listed until
                # run_channel_test's `finally`, so the pages keep showing the channel.
                # Safe because the capture ffmpeg is already dead and deregistered above,
                # and connection_limits.preempt_tests_for_slot() strips the slot from
                # _holders whatever this helper answers, so the recording still gets it.
                test.preemptible = False
            # An aborted test says nothing about the channel, so it must never reach
            # 'FAILED' - score_test_quality applies the fail floor to every FAILED test
            # and would tank the health score of a perfectly good channel. Both aborts
            # are external: a recording reclaiming the slot, or the user stopping the run.
            cancelled = was_preempted or _is_stop_requested()
            if was_preempted:
                connected = False
                error_detail = 'Interrupted by recording start (connection slot needed by a recording)'
                _append_log('WARN', 'Test aborted - connection slot reclaimed by a starting recording')
            elif cancelled:
                connected = False
                error_detail = 'Cancelled before the test finished (run stopped by user)'
                _append_log('WARN', 'Test cancelled - run stopped by user')

            if cancelled:
                status = TEST_STATUS_CANCELLED
            else:
                status = TEST_STATUS_COMPLETED if (connected and not quality_fail_msg) else TEST_STATUS_FAILED
            if status == TEST_STATUS_CANCELLED:
                _append_log('WARN', f'CANCELLED - {error_detail}')
            elif status == TEST_STATUS_COMPLETED:
                parts = []
                if resolution:
                    parts.append(resolution)
                if fps:
                    parts.append(f'{fps:.0f}fps')
                if bitrate_kbps:
                    parts.append(f'{bitrate_kbps:.0f}kbps')
                if actual_duration:
                    parts.append(f'{actual_duration:.0f}s')
                if frame_pct is not None:
                    parts.append(f'{frame_pct:.1f}% frames')
                parts.append(f'{drop_count} {plural(drop_count, "drop")}')
                _append_log('SUCCESS', 'PASSED - ' + ' · '.join(parts))
            else:
                _append_log('ERROR', f'FAILED - {error_detail or "no data received"}')

            log.info(
                'Channel %d (%s): %s - res=%s fps=%s bitrate=%.0f kbps drops=%d dur=%s frame_pct=%s attempts=%d',
                channel_id, channel_name, status,
                resolution or 'n/a',
                f'{fps:.1f}' if fps else 'n/a',
                bitrate_kbps or 0,
                drop_count,
                f'{actual_duration:.0f}s' if actual_duration else 'n/a',
                f'{frame_pct:.1f}%' if frame_pct is not None else 'n/a',
                connect_attempts_used,
            )

        except Exception as exc:
            log.exception('Unexpected error testing channel %d: %s', channel_id, exc)
            terminate_or_kill(proc, hard=True)
            # log.exception is masked on its way to dvr.log by CredentialMaskingFilter,
            # but _append_log and error_detail below bypass logging entirely (the ring
            # buffer and ChannelTest.error_detail are not log handlers), so exc must be
            # masked explicitly here too.
            error_detail = mask_creds_in_text(str(exc))
            # Read the flag here too: an abort that surfaced as an exception is still an
            # abort, so it must not take the fail floor either.
            with _lock:
                was_preempted = test.preempted
                test.preemptible = False  # same reason as the normal path above
            status = TEST_STATUS_CANCELLED if (was_preempted or _is_stop_requested()) else TEST_STATUS_FAILED
            _append_log('ERROR', f'Unexpected error: {error_detail}')

        finally:
            for path in (tmp_path, clip_path):
                try:
                    if os.path.exists(path):
                        os.unlink(path)
                except OSError:
                    pass  # best-effort temp-file cleanup

        from .routes.channel_tests import _test_status_label
        result = _test_status_label(SimpleNamespace(status=status, error_detail=error_detail))
        with _lock:
            test.result = result
        _finalize_test(app, test_id, connected, drop_count, bitrate_kbps,
                       resolution, fps, actual_duration, connect_attempts_used,
                       screenshot_path, status, error_detail,
                       probe.get('audio_codec'), probe.get('audio_channels'),
                       probe.get('audio_sample_rate'), probe.get('audio_bitrate_kbps'),
                       probe.get('audio_language'),
                       test_started, frame_count, frame_pct,
                       quality_profile={
                           'video_codec': video_codec,
                           'pix_fmt': pix_fmt,
                           'bit_depth': bit_depth,
                           'chroma_subsampling': chroma_subsampling,
                           'interlaced': interlaced,
                           'coded_resolution': coded_resolution,
                           'is_vfr': is_vfr,
                           'bits_per_pixel_frame': bpp_frame,
                           'timeline_gap_count': timeline_gap_count,
                           'timeline_gap_seconds': timeline_gap_seconds,
                           'video_track_count': video_track_count,
                           'audio_track_count': audio_track_count,
                           'extra_tracks': extra_tracks_json,
                       })

        from .health_score import apply_test_health_observation, assess_scheduled_recording_impact
        # This test's own raw signals, from which its outcome and so whose fact it is are read
        # (app/stream_outcome.py): carried on its own record, so never another test's.
        with _lock:
            signals = test.signals
        apply_test_health_observation(app, test_id, signals=signals)
        assess_scheduled_recording_impact(app, test_id)

        # A test inside a health check run leaves this to that run's own settle pass, which
        # runs once at the end over a complete test map (_settle_group_formats). A one-off
        # test or a pre-check IS the whole run, so it reconciles here and now.
        if not defer_group_format:
            _recheck_group_format(app, channel_id)

        if screenshots_enabled:
            _cleanup_old_screenshots(app, channel_id, job_id, screenshot_dir, keep_screenshots)

        if keep_history > 0:
            _cleanup_old_tests(app, channel_id, job_id, keep_history)

        return test_id


def _recheck_group_format(app, channel_id: int):
    """Deferred format re-check: a member admitted with unknown format can only be proven
    a mismatch once a health test finally measures it. After each test lands, if this
    channel is in a group, re-run the reconcile engine for the whole group. Runs
    regardless of whether THIS channel is the outlier - its now-known format can change
    the derived reference, or let another member start conforming - and
    evaluate_and_reconcile_group owns the mismatch/resolve ChannelGroupEvent log entries
    and GROUP_FORMAT_MISMATCH alerts (Part E).

    Every group the channel belongs to is evaluated, which is why Part E's transition
    state has to be per-membership: these calls run back to back, so a channel-scoped
    state let each group overwrite the previous one's verdict (dev/changelog/789).
    Best-effort - a failure here must never break the test run."""
    with app.app_context():
        from . import db
        from .config import load_config
        from .database import Channel
        from .channel_groups import evaluate_and_reconcile_group, DEFAULT_FAILING_STREAK_THRESHOLD

        try:
            ch = db.session.get(Channel, channel_id)
            if ch is None:
                return
            # Hoisted once for this channel's groups (CLAUDE.md no-hidden-I/O-in-loops).
            streak_threshold = load_config().get('channel_testing', {}).get(
                'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
            # A channel may be in several groups now - re-evaluate each one, and each group
            # that holds another copy of its stream, whose format this test also is
            # (app/test_lookup.py).
            from .database import ChannelGroupMember
            from .test_lookup import stream_rows
            rows = stream_rows([channel_id]).get(channel_id, [channel_id])
            streams = db.session.query(Channel.provider_channel_id).filter(Channel.id.in_(rows))
            groups = {m.group for m in ChannelGroupMember.query.filter(
                ChannelGroupMember.provider_channel_id.in_(streams)).all() if m.group is not None}
            for group in sorted(groups, key=lambda g: g.id):
                evaluate_and_reconcile_group(group, streak_threshold)
        except Exception:
            log.exception('merged channel format re-check failed for channel %d', channel_id)


# ── Internal helpers ──────────────────────────────────────────────────────────

def _finalize_test(app, test_id, connected, drop_count, bitrate_kbps,
                   resolution, fps, duration_seconds, connect_attempts,
                   screenshot_path, status, error_detail,
                   audio_codec, audio_channels, audio_sample_rate,
                   audio_bitrate_kbps, audio_language,
                   test_started, frame_count=None, frame_pct=None,
                   quality_profile=None):
    # quality_profile: dict of the DESIGN-stream-quality-profile.md §2 fields plus the
    # multi-track columns (video_track_count/audio_track_count/extra_tracks), or None
    # (never measured, e.g. a failed connect). Only its keys that match ChannelTest
    # columns are applied.
    quality_profile = quality_profile or {}
    with app.app_context():
        from . import db
        from .database import ChannelTest
        from .db_utils import retry_on_locked

        @retry_on_locked()
        def _persist_results_and_commit():
            test = db.session.get(ChannelTest, test_id)
            if test is None:
                return
            test.test_ended_at = datetime.utcnow()
            test.connected = connected
            test.drop_count = drop_count or 0
            test.bitrate_kbps = bitrate_kbps
            test.resolution = resolution
            test.fps = fps
            test.duration_seconds = duration_seconds
            test.connect_attempts = connect_attempts or 1
            test.screenshot_path = screenshot_path
            test.status = status
            test.error_detail = error_detail
            test.audio_codec = audio_codec
            test.audio_channels = audio_channels
            test.audio_sample_rate = audio_sample_rate
            test.audio_bitrate_kbps = audio_bitrate_kbps
            test.audio_language = audio_language
            test.frame_count = frame_count
            test.frame_pct = frame_pct
            for col, value in quality_profile.items():
                setattr(test, col, value)
            db.session.commit()

        _persist_results_and_commit()


def _is_stop_requested() -> bool:
    with _lock:
        return _state.stop_requested


def _is_preempted(test: ActiveTest) -> bool:
    """Whether a recording has taken this test's connection (ActiveTest.preempted). The
    end-of-test block in _run_channel_test_inner reads the same flag to turn it into the
    test's CANCELLED result."""
    with _lock:
        return test.preempted


def bitrate_limit(resolution: str, ct_cfg: dict) -> tuple:
    """(kbps, the tier's name) a picture of `resolution` ("1280x720") must beat to pass. Standard
    definition is judged by width as well as height: a 720p film cropped to 1280x464 is not it."""
    try:
        width, height = (int(n) for n in resolution.split('x'))
    except (ValueError, AttributeError):
        return ct_cfg.get('bitrate_fail_720p_kbps', 1000), 'unknown'
    if height <= 480 and width <= _SD_MAX_WIDTH:
        return ct_cfg.get('bitrate_fail_480p_kbps', 300), '≤480p'
    if height <= 720:
        return ct_cfg.get('bitrate_fail_720p_kbps', 1000), '≤720p'
    if height <= 1080:
        return ct_cfg.get('bitrate_fail_1080p_kbps', 2000), '≤1080p'
    return ct_cfg.get('bitrate_fail_4k_kbps', 3000), '>1080p'


def _may_be_starting(signals: TestSignals) -> bool:
    """Whether a read that got nothing looks like a channel its provider is still starting: held
    open with nothing sent, closed again with nothing sent, or a 5xx. Not a refusal (4xx, a
    login, no server), and not an answer that is no stream at all, which a dead channel gives at
    once and every time. Pure."""
    from .stream_outcome import OUT_HTTP_ERROR, OUT_NO_ANSWER, OUT_NO_DATA, failure_outcome
    if not signals.stderr and not signals.hung:
        return False        # ffmpeg never ran
    outcome = failure_outcome(signals.stderr, hung=signals.hung)
    if outcome == OUT_HTTP_ERROR:
        return bool(_HTTP_5XX.search(signals.stderr))
    return outcome == OUT_NO_ANSWER or (
        outcome == OUT_NO_DATA and 'Invalid data found' not in signals.stderr)


_HTTP_5XX = re.compile(r'(?:HTTP error|Server returned) 5', re.IGNORECASE)
_INPUT_DURATION = re.compile(r'^\s*Duration: (?:(\d+):(\d\d):(\d\d(?:\.\d+)?)|N/A)')


def declared_input_seconds(stderr_head) -> Optional[float]:
    """The length ffmpeg gave its input as it opened it, or None for a live feed. Pure.

    The one test for "the provider is serving a file, not a channel": a live MPEG-TS has no
    end, so ffmpeg prints `Duration: N/A`, while a served file has a length. Not the bitrate or
    the black picture: a clip encoded well passes both, and neither says what is wrong. Read
    from the capture's own stderr and never by a second connection: a provider that is starting
    a channel answers one with the clip and the next with the channel, so a second one judges
    something the test did not capture (dev/changelog/957, 2461). The recorder's own test for
    the same clip is proc_utils.classify_placeholder_segment()."""
    for line in list(stderr_head):
        m = _INPUT_DURATION.match(line)
        if m:
            if m.group(1) is None:
                return None
            seconds = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            return seconds if seconds > 0 else None
    return None


_STDERR_HEAD_LINES = 200    # far past where ffmpeg describes its input


def _drain_stderr(pipe, buf: collections.deque, head: Optional[list] = None):
    """Read stderr lines into buf until EOF, then close the pipe. Runs in a background thread.
    `head` keeps the first lines, which `buf` drops once ffmpeg has printed enough progress.

    The close belongs here: this thread is the pipe's only reader and the one place that
    knows it has reached EOF, on every way a test ends (finished, failed to connect, stopped,
    preempted). Left open, the handle lived until the garbage collector found it
    (dev/changelog/1936)."""
    try:
        for line in pipe:
            buf.append(line.rstrip('\n'))
            if head is not None and len(head) < _STDERR_HEAD_LINES:
                head.append(line.rstrip('\n'))
    except (OSError, ValueError):
        pass  # pipe closed when the ffmpeg process exits - nothing left to drain
    finally:
        try:
            pipe.close()
        except OSError:
            pass  # best-effort: the read end of a dead child's pipe


_HTTP_CLASS_ONLY = re.compile(r'Server returned [45]XX')
_HTTP_CODE_LINE = re.compile(r'HTTP error \d{3}\b.*')


def _extract_stderr_error(lines: list) -> str:
    """Return the most relevant error line from ffmpeg stderr, or empty string.

    The keyword list below includes 'http', so the line most likely to be
    selected is often the one embedding the full stream URL - ffmpeg routinely
    prints the input URL in its error lines. Mask before returning: this value
    flows into ChannelTest.error_detail, the live run log, and recording
    events, and stream-URL path segments are credentials for Xtream accounts."""
    ERROR_KEYWORDS = ('error', 'http', 'connection', 'refused', 'timeout',
                      'forbidden', '403', '404', '401', '500', 'failed', 'invalid')
    best = None
    for line in reversed(lines):
        if any(k in line.lower() for k in ERROR_KEYWORDS):
            best = line.strip()
            break
    if best is None:
        for line in reversed(lines):
            if line.strip():
                best = line.strip()
                break
    if best and _HTTP_CLASS_ONLY.search(best):
        # ffmpeg's last line names only the class of an unusual code ("4XX Client Error"); its
        # http protocol logged the code itself earlier.
        coded = [m.group(0) for m in map(_HTTP_CODE_LINE.search, lines) if m]
        best = coded[-1].strip() if coded else best
    best = mask_creds_in_text(best) if best else best
    return (best[:200] + '…') if best and len(best) > 200 else (best or '')


def _poll_for_stalls(filepath: str, duration: float, stall_threshold: float,
                     proc, stop_check, test: Optional[ActiveTest] = None) -> int:
    """Poll file size growth; return count of stall events detected. `test` is the test's
    record, whose live byte and drop counts the pages show; None for a caller with no test
    in flight to show.

    A stall is when the file hasn't grown for >= stall_threshold seconds.
    We count it and reset (no restart - this is a bounded test).

    The tick scales down with the window so a short test isn't held here for a full 5s
    after ffmpeg has already exited; stall semantics are unaffected, since GrowthMonitor
    measures elapsed time rather than counting ticks. Unchanged at 20s and above.
    """
    POLL_INTERVAL = min(5.0, max(0.5, duration / 4))
    drop_count = 0
    monitor = GrowthMonitor()
    deadline = time.monotonic() + duration + 15

    while time.monotonic() < deadline:
        if stop_check():
            terminate_or_kill(proc)
            break

        if proc and proc.poll() is not None:
            break

        try:
            current_size = os.path.getsize(filepath) if os.path.exists(filepath) else 0
        except OSError:
            current_size = 0

        if test is not None:
            with _lock:
                test.live_bytes = current_size

        if monitor.update(current_size) >= stall_threshold:
            drop_count += 1
            if test is not None:
                with _lock:
                    test.drop_count = drop_count
            _append_log('WARN', f'Stall #{drop_count} detected - stream paused at {monitor.last_size:,} bytes')
            log.debug('Channel test stall #%d detected at %d bytes', drop_count, monitor.last_size)
            monitor.reset()

        _advance_eta()
        time.sleep(POLL_INTERVAL)

    return drop_count


def _parse_ffprobe(filepath: str) -> dict:
    """Thin wrapper - delegates to the shared probe utility."""
    from .probe import parse_ffprobe
    return parse_ffprobe(filepath)



def _capture_screenshot(filepath: str, output_path: str, ffmpeg_path: str,
                        probe: Optional[dict] = None,
                        seek_args: Optional[list] = None) -> bool:
    """Extract a single JPEG frame from near the 5s mark (or seek_args, if given).

    Thin delegate - the real implementation lives in screenshot.py (shared with
    the recording-detail live-thumbnail route, which needs a different seek point).
    """
    from .screenshot import capture_screenshot
    return capture_screenshot(filepath, output_path, ffmpeg_path, probe=probe, seek_args=seek_args)


def _capture_screenshot_with_recapture(filepath: str, output_path: str, ffmpeg_path: str,
                                       probe: Optional[dict], actual_duration: Optional[float]
                                       ) -> tuple:
    """Capture a screenshot, and if it comes back blank/uniform, try once more from later
    in the same already-recorded clip before giving up.

    The clip at `filepath` is the test's full local recording, not a live stream, so a
    recapture is just a second ffmpeg seek+grab on disk - no new connection, no
    connection-limit interaction. Returns (success, warning, recaptured):
    - success: whether a screenshot file exists at output_path at all.
    - warning: the blank/uniform message if the frame ultimately kept is still uniform,
      else None.
    - recaptured: whether a second capture attempt was made.
    """
    from .screenshot import seek_args_for_clip
    first_seek_args = seek_args_for_clip(actual_duration)
    if not _capture_screenshot(filepath, output_path, ffmpeg_path, probe=probe,
                               seek_args=first_seek_args):
        return False, None, False
    warn = _check_screenshot_uniform(output_path, ffmpeg_path)
    if not warn:
        return True, None, False

    # Only worth retrying if there's real distance from the first seek point to move to -
    # a short clip has nowhere else to grab from.
    first_seek = float(first_seek_args[1])
    if not actual_duration or actual_duration < first_seek + 5:
        return True, warn, False

    retry_offset = max(first_seek + 1, actual_duration - 3)
    if not _capture_screenshot(filepath, output_path, ffmpeg_path, probe=probe,
                               seek_args=['-ss', str(retry_offset)]):
        return True, warn, False
    warn2 = _check_screenshot_uniform(output_path, ffmpeg_path)
    return True, warn2, True


def _check_screenshot_uniform(filepath: str, ffmpeg_path: str) -> Optional[str]:
    """Return a warning string if the screenshot is black or a near-uniform color, else None.

    Two tests, because black and "solid color" fail differently (dev/changelog/1488):

    **Black is a full-size pixel count** - `screenshot.frame_bright_percent()`, the rule the
    poster frame uses: under BLACK_FRAME_MAX_BRIGHT_PERCENT of the pixels brighter than
    BLACK_FRAME_LUMA. A contrast figure on a downscale answers the wrong question here: over
    1,362 real frames the 64x64 standard deviation called 3 frames with people in them black
    (dim scenes, 6-10% of their pixels lit, spread too evenly to raise the contrast), while a
    station logo alone on black raised it enough to read as a picture (dev/changelog/1433).

    **White and solid color are a full-size count too** - `screenshot.frame_main_color()`: at
    least SOLID_FRAME_MIN_PERCENT of the pixels within a few levels of one color, judged in
    color. The 64x64 gray contrast test it replaced called dim scenes, text cards and a
    football pitch solid (dev/changelog/1910). A dark picture never reaches the share, so
    the black count alone decides a dark frame; only when that count could not be measured is
    a near-black solid frame named black.
    """
    from .screenshot import (BLACK_FRAME_LUMA, frame_bright_percent, frame_main_color,
                             is_black_frame, is_solid_frame)
    bright = frame_bright_percent(filepath, ffmpeg_path)
    if is_black_frame(bright):
        return 'Screenshot nearly all black - stream may not be showing content'
    main = frame_main_color(filepath)
    if not is_solid_frame(main):
        return None
    percent, _, luma = main
    if luma <= BLACK_FRAME_LUMA and bright is None:
        desc = 'nearly all black'
    elif luma > 235:
        desc = 'nearly all white'
    else:
        desc = f'appears solid color ({int(percent)}% of it one color)'
    return f'Screenshot {desc} - stream may not be showing content'


def _job_filter(job_id: Optional[int]):
    """ChannelTest.job_id filter clause - NULL for guide tests, exact match for on-demand jobs."""
    from .database import ChannelTest
    return ChannelTest.job_id.is_(None) if job_id is None else ChannelTest.job_id == job_id


def delete_tests_collecting_screenshots(query):
    """Bulk-delete the ChannelTest rows matched by `query`, returning the screenshot_path
    values the deleted rows carried. `query` must already carry every filter needed - this
    is a plain DB read + write, safe to call from inside a retry_on_locked() closure.

    The caller must unlink the returned paths with app.recorder.delete_files() only AFTER
    that closure's commit has durably succeeded - never from inside it. Unlinking is a
    non-idempotent side effect (CLAUDE.md, tests/test_static_invariants.py::
    RetryOnLockedSideEffectTests), so it cannot live in this function alongside the delete.

    The deleted tests' health-score exclusions go in the same unit: an exclusion left
    behind names an id the next test may be issued (dev/changelog/1129).
    """
    from .database import ChannelHealthExclusion, ChannelTest
    from .health_recompute import SOURCE_TEST
    paths = [p for (p,) in query.with_entities(ChannelTest.screenshot_path).all() if p]
    # Before the tests, while the subquery still matches them.
    ChannelHealthExclusion.query.filter(
        ChannelHealthExclusion.source_kind == SOURCE_TEST,
        ChannelHealthExclusion.source_id.in_(query.with_entities(ChannelTest.id)),
    ).delete(synchronize_session=False)
    query.delete(synchronize_session=False)
    return paths


def _cleanup_old_screenshots(app, channel_id: int, job_id: Optional[int], screenshot_dir: str, keep_count: int):
    """Delete screenshot files beyond keep_count for this channel *within this job/test
    scope* (job_id=None means the recurring guide test), keeping the newest keep_count.

    Scoped per (channel_id, job_id) rather than per channel_id alone, so a channel
    tested by multiple on-demand jobs and/or the recurring guide test doesn't have one
    job's screenshots evicted by another job's runs. Marks the pruned ChannelTest rows
    so the UI can show a "pruned" placeholder instead of a broken image.
    """
    with app.app_context():
        from . import db
        from .database import ChannelTest
        from .db_utils import retry_on_locked

        tests = (
            ChannelTest.query
            .filter(ChannelTest.channel_id == channel_id, _job_filter(job_id))
            .filter(ChannelTest.screenshot_path.isnot(None))
            .order_by(ChannelTest.test_started_at.desc())
            .all()
        )
        to_prune = tests[keep_count:]
        if not to_prune:
            return

        for t in to_prune:
            try:
                os.unlink(t.screenshot_path)
            except OSError as exc:
                log.debug('Screenshot cleanup: failed to unlink %s: %s', t.screenshot_path, exc)

        prune_ids = [t.id for t in to_prune]

        @retry_on_locked()
        def _mark_pruned_and_commit():
            ChannelTest.query.filter(ChannelTest.id.in_(prune_ids)).update(
                {'screenshot_pruned': True}, synchronize_session=False
            )
            db.session.commit()

        _mark_pruned_and_commit()


def _cleanup_old_tests(app, channel_id: int, job_id: Optional[int], keep_count: int):
    """Delete oldest ChannelTest rows beyond keep_count for this channel *within this
    job/test scope* - same (channel_id, job_id) scoping as _cleanup_old_screenshots,
    so one job's history isn't deleted by another job's tests of the same channel."""
    if keep_count <= 0:
        return
    with app.app_context():
        from . import db
        from .database import ChannelTest
        from .db_utils import retry_on_locked
        from .recorder import delete_files

        @retry_on_locked()
        def _delete_old_tests_and_commit():
            tests = (
                ChannelTest.query
                .filter(ChannelTest.channel_id == channel_id, _job_filter(job_id))
                .order_by(ChannelTest.test_started_at.desc())
                .with_entities(ChannelTest.id)
                .all()
            )
            prune_ids = [t.id for t in tests[keep_count:]]
            if not prune_ids:
                return []
            paths = delete_tests_collecting_screenshots(
                ChannelTest.query.filter(ChannelTest.id.in_(prune_ids)))
            db.session.commit()
            return paths

        delete_files(_delete_old_tests_and_commit())


def _interruptible_sleep(seconds: float):
    """Sleep in 1-second chunks, checking stop_requested each iteration."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with _lock:
            if _state.stop_requested:
                return
        time.sleep(min(1.0, deadline - time.monotonic()))
