"""Regression-suite timing harness and runner: a test for the tests.

Runs the same unittest discovery `run_tests.sh` used to run directly, but times it,
appends one record per run to `tests/timing_history.jsonl` (committed), and prints a
single grep-able status line comparing this run against a rolling baseline plus a hard
ceiling. Timing NEVER changes the exit code - the unittest pass/fail result governs it
(non-fatal by design, decided 2026-07-21). Invoked as `python3 -m tests.support.timing`
from run_tests.sh; importing under the `tests` package installs netguard/notifyguard first
(tests/__init__.py), so the same isolation guarantees apply as a direct discover run.

The status line always prints, both to make a regression impossible to miss and so the
agent running the suite can relay it every time (CLAUDE.md ## Testing).

## Sharding (added 2026-08-11, dev/changelog/583)

By default the suite is split across `DEFAULT_JOBS` worker processes (4 since
dev/changelog/989, when this box went from 2 cores to 4). `-j 1` restores the original single-process path exactly and is the
escape hatch for debugging anything order-dependent.

Sharding is here rather than in a second runner because this module already owns the run,
the record and the status line, and two runners would drift. It is process-based, not
thread-based, for two independent reasons: the tests patch module-level state
(`app.config._CONFIG_PATH`, `recorder._active`) that is process-global, and roughly a third
of the suite's wall clock is a single process *waiting* - 59s in `time.sleep` and 74s on
379 child processes - so the win comes from overlapping idle time, not from cores. That is
also why 3 shards beat 2 on the old 2-core box.

Shards are built from whole **modules**, never individual tests, so a class keeps its
`setUpClass` in one worker; they are packed by measured cost from the last passing history
record, longest first. Full measurement record and method: `dev/docs/PERF-test-suite.md`.

## Noticing drift, not only spikes (added 2026-08-21, dev/changelog/777)

A rolling median rejects noise well and absorbs a step change completely - the slower run
joins the window the next run is judged against - and the hard ceiling that was supposed to
backstop that has been re-baselined six times, twice with no measurement behind it. So the
line also reports **milliseconds per test** on every run and warns when that figure has
stepped up and stayed up. ms/test is the size-independent half of the story: the wall clock
grows when tests are added, which is not a regression, and every re-baseline note in the
wall-clock era said per-test cost was the number to watch. Since 2026-08-27 the ceiling reads
it too (`CEILINGS_MS_PER_TEST`), so the wall clock is now watched only by the rolling median,
which moves with the suite instead of having to be re-baselined by hand.

## Naming the contention (added 2026-08-27, dev/changelog/835)

Every run also records how much CPU the box spent on work that was NOT this suite, and the
status line says so. This box has two cores and no swap, and a run sharing it with a browser
or a build measures ~30s slower than the same tree measured alone - which for a long time was
the single largest term in the `[SUITE-TIMING]` number and the only one a reader could not
see. It is disclosure, not yet a gate: no recorded run carries the figure, so a comparability
threshold cannot be chosen by replay the way every other threshold here was, and inventing one
is what the ceiling redesign exists to stop.

## Keeping a red run diagnosable (added 2026-08-17, dev/changelog/717)

A run that fails leaves two artifacts behind, because otherwise it leaves none: the failing
test ids go into the history record next to the counts, and every worker's verbose output is
captured under `dev/test-logs/<timestamp>/`. Before this, a shard that reported FAILED and a
rerun that came back green destroyed the identity of the failure permanently, so the only
move left was to re-run the suite and guess. Both artifacts are strictly best-effort - a log
file that cannot be opened or written degrades to no capture and never changes the run's
result, the same way timing itself is non-fatal.
"""
import argparse
import json
import os
import platform
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone

# tests/support/timing.py -> repo root is two dirs up from support/
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))
HISTORY_PATH = os.path.join(_REPO, 'tests', 'timing_history.jsonl')
# The capture tier's runs, kept apart from the default suite's: a capture scenario is minutes of
# real-time recording, so one of its records in the shared file would be picked up as the
# shard-weight source (_module_weights reads the latest passing record of any tier) and would
# push the default suite's records out of the 300-line window (dev/changelog/1223).
CAPTURE_HISTORY_PATH = os.path.join(_REPO, 'tests', 'capture', 'timing_history.jsonl')
CAPTURE_DIR = os.path.join(_REPO, 'tests', 'capture')
CAPTURE_PREFIX = 'scenario_'
# Selected runs (`--select`), kept apart from the whole suite's for the same reason as the
# capture tier's: a run of 40 modules says nothing about a baseline built from 646, and would
# push whole-suite records out of the window. Gitignored, so a task's runs never become a
# commit of their own (dev/changelog/1780).
SELECTED_HISTORY_PATH = os.path.join(_REPO, 'tests', '.timing_selected.jsonl')
FULL_TIER = '0-2'
SELECTED_TIER = 'selected'
# What a selected run prints when its time budget left modules out; the close-out lifts the
# line into its own block (dev/changelog/1907).
SELECT_PREFIX = '[TEST-SELECT]'
LEFT_OUT_NAME = 'left-out.txt'
# A tree scan the spec names (`scans`) joins the first part when the newest green whole run
# charged it no more than this. The commonest red run was a whole-tree invariant the change
# broke, and those take a few seconds; a scan heavier than this would hold the other shards idle at the end
# of the first part on every green run to save minutes on a rare red one (dev/changelog/1909).
SCAN_FIRST_MAX_S = 15.0
FAILED_MODULE_RE = re.compile(r'\b(tests\.test_\w+)')

# Rolling-baseline tolerance: flag a run that exceeds the recent median by more than this.
TOL = 0.30
# Minimum passing same-tier runs before a baseline comparison is meaningful.
MIN_BASELINE_RUNS = 3
# How many recent passing same-tier runs feed the rolling median.
BASELINE_WINDOW = 10
# Absolute hard ceiling, in MILLISECONDS PER TEST - the backstop against slow creep the
# rolling median would otherwise "boil-frog" past. The unit is in the name because it used to
# be wall-clock seconds, and a wall clock cannot express the thing this is watching: it moves
# when the suite GROWS (2,756 -> 4,630 tests in 15 days, no slowdown involved) and when
# something ELSE is using the box, so it fired on 8 of the last 30 green runs and had been
# re-baselined seven times, the last two with no measurement behind them. ms/test is
# size-independent - it read 80.8ms across the first 30 recorded green runs and 85.7ms across
# the last 30, through that same 68% growth - and is the figure every one of those seven
# re-baseline notes already named as the one to watch.
#
# Derivation is the same one every prior ceiling used, measured level plus ~30% headroom.
#   -j 3: 85.7ms/test, the median of the last 30 green records, x 1.30. Replayed over all 227
#     green -j 3 records, 110 fires on 1 of them - against 16 for the 400s wall ceiling it
#     replaces, and 8 of the last 30.
#   -j 1: 161.1ms/test, measured fresh (747.8s / 4,643 tests, green), because the 300-record
#     history cap had aged out every serial record and there was nothing to replay against.
#     That measurement itself carried 10% foreign CPU, so it reads a little high and the
#     ceiling derived from it is correspondingly loose - the right direction for the
#     diagnostic path, where a WARNING nobody is acting on costs more than it earns.
#   -j 4: 65.6ms/test, the median of the last 30 green records, x 1.30 = 85 (2026-09-30,
#     dev/changelog/1167). The first value, 65, came from ONE run (49.5ms/test on the day
#     the box went to 4 cores, dev/changelog/989) and fired on 23 of the next 30 green runs
#     - not noise and not a busy box, but the suite's mix getting heavier: jsdom page
#     fixtures went from 8% to 15% of charged time, make_test_app() from 40ms to 52ms, and
#     four CPU-bound shards on four cores stretch every test once nothing is left idle.
#     Replayed over all 162 green -j 4 records, 85 fires on 0 (70 on 1, 65 on 25).
#     Re-derived 2026-12-06 (dev/changelog/1906): 87.9ms/test, the median of the last 30
#     green -j 4 records, x 1.30 = 115. 85 fired on 23 of those 30 at 5-14% foreign CPU, after
#     the waste found in the biggest movers came out first; the tests added since 2026-11-16
#     are heavier than the average (real-ffmpeg relay and picture-in-picture plays, the MCP
#     server) and make_test_app() is back to 52ms with 424 routes.
#   ('0-2', 16), 2026-12-15 (dev/changelog/2038): a second, faster dev box (12 cores, 16 GB)
#     runs 16 shards, which no other box does: 13.1 and 13.2ms/test over two green runs there,
#     x 1.30 = 17. The keys are shard counts, not boxes, so ('0-2', 4) - set on the first box -
#     is loose on the second (45ms/test there).
# Full reasoning, the replay table, and the history of the wall-clock era:
# `dev/docs/PERF-test-suite.md` §6 - that file is the record, not this comment.
CEILINGS_MS_PER_TEST = {('0-2', 1): 210.0, ('0-2', 3): 110.0, ('0-2', 4): 115.0,
                        ('0-2', 16): 17.0}

# ── Per-test drift (added 2026-08-21, dev/changelog/777) ─────────────────────
# Neither check above can see a permanent step that lands under TOL: the slower run joins the
# window the next run compares against, so the rolling median walks up to meet it, and the
# ceiling - the thing that was supposed to backstop exactly that - had been raised seven times,
# the last two without a fresh measurement behind them. Between them the two devices agree to
# absorb any regression that arrives in small enough pieces.
#
# The figure this check reads is the one every one of those re-baselines already named as the
# number to watch, and nothing computed it: **milliseconds per test**. It is derived, never
# stored (total_wall / test_count), and it is the right statistic here because it is
# size-independent - the suite's wall clock grows when tests are ADDED, which is not a
# regression, while ms/test does not.
#
# Same sustained-shift shape as dev/tools/search_timing_check.py, and segmented by the same
# _passing_same_tier the median already uses, because ms/test is no more comparable across a
# -j change than total_wall is. Replayed over the 300 committed records these thresholds fire
# 4 times, all of them multi-run elevated sessions; the current suite (~85ms/test at -j 3) is
# flat, which is the answer to "has the suite been quietly drifting" - measured continuously
# now instead of by hand at each re-baseline.
#
# Re-verified 2026-08-27 (dev/changelog/835) rather than re-tuned. The +11% step that was
# filed as a drift has receded on its own: ms/test reads 80.8 as a median over the first 30
# recorded green runs and 85.7 over the last 30, at 68% more tests. So the arm that had been
# firing alongside the ceiling was the CEILING, and these thresholds are left exactly as they
# were - a check that fires on 4 of 227 green runs is calibrated, not noisy.
PER_TEST_DRIFT_TOL = 0.10
PER_TEST_DRIFT_FLOOR_MS = 5.0
DRIFT_WINDOW = 20
DRIFT_RECENT = 3
DRIFT_MIN_PRIOR = 5
# Keep the committed history from growing without bound.
MAX_HISTORY_LINES = 300
# Captured worker output, one directory per run. Local disk, gitignored.
LOG_ROOT = os.path.join(_REPO, 'dev', 'test-logs')
# How many runs' logs to keep. A red run whose rerun is green must still have its own
# directory afterwards, which is the whole point - so this has to be more than one.
MAX_LOG_RUNS = 10
# Ceiling on the ids stored per record. A catastrophic run can fail thousands of tests and
# tests/timing_history.jsonl is committed; `failures` + `errors` still carry the true totals,
# so a stored list shorter than their sum means it was truncated here.
MAX_FAILED_IDS = 50
# Shards for a default run. On 4 cores, 4 shards ran 297.3s against 366.6s for 3 on the same
# box (dev/changelog/989). Must have an entry in CEILINGS_MS_PER_TEST, or the default run is
# never judged against a ceiling at all.
DEFAULT_JOBS = 4

STATUS_PREFIX = '[SUITE-TIMING]'


class _TimingResult(unittest.TextTestResult):
    """TextTestResult that records per-test wall time (keeps the -v per-test output).

    Also records FIXTURE time - everything that happens between one test stopping and the
    next one starting, which is setUpClass/tearDownClass/setUpModule. That is invisible to
    startTest..stopTest, and the blind spot was not academic: on 2026-08-05
    tests/test_channel_search_page_js.py was the single most expensive module in the suite
    at 34.6s (154 tests, ALL of their work done in one setUpClass) and had never once
    appeared in a `[SUITE-TIMING]` movers list, because per_module reported it as 0.0s.
    The gap is charged to the class that was about to run, which is the one whose
    setUpClass just paid for it.
    """
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.timings = []          # list[(seconds, test_id)]
        self.fixtures = {}         # {ClassName: seconds spent in its setUpClass}
        self._last_stop = None

    def startTestRun(self):
        # Anchor here, not on the first stopTest: discovery has already finished by the
        # time the runner calls this, so the gap to the FIRST test is that test's own
        # setUpClass. Leaving it unanchored is not a rounding error - the alphabetically
        # first module is test_channel_search_page_js, whose whole 26s fixture is paid
        # before its first test and would be the one bucket the fix still missed.
        super().startTestRun()
        self._last_stop = time.perf_counter()

    def startTest(self, test):
        now = time.perf_counter()
        if self._last_stop is not None:
            key = _class_key(test.id())
            self.fixtures[key] = self.fixtures.get(key, 0.0) + (now - self._last_stop)
        self._t0 = now
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        now = time.perf_counter()
        self.timings.append((now - self._t0, test.id()))
        self._last_stop = now


def _failed_ids(result):
    """Ids of the tests that failed or errored, deduplicated and in a stable order.

    A `setUpClass`/`setUpModule` error arrives as a `_ErrorHolder` whose `id()` reads
    `setUpClass (tests.test_x.FooTests)`; that is kept as-is, because naming the fixture is
    exactly as useful as naming a test method.
    """
    return sorted({t.id() for t, _ in result.failures} | {t.id() for t, _ in result.errors})


# A failing subTest's id is the test id plus whatever the assertion was parametrized on:
# `tests.test_x.FooTests.test_y (file='dev/tasks/...', dep="...")`. Group 1 requires a dot,
# which is what separates a dotted test id from an `_ErrorHolder`'s `setUpClass (tests.x.Y)`
# - there the parenthesis names the class and is the useful half, so it must survive.
_SUBTEST_ID = re.compile(r'^([\w.]+\.[\w.]+) \(.*\)$', re.DOTALL)


def _history_safe_ids(failed_ids):
    """Failed-test ids with any subTest parameter suffix dropped, deduplicated in order.

    tests/timing_history.jsonl is committed AND published, so every byte written here is
    published text. A subTest suffix is arbitrary - it carries whatever the test happened to
    be parametrized on - and twice now that has been a path under `dev/tasks/` and a personal
    name, which the leak scanner then refuses (`dev/changelog/881`, and again on 2026-09-13).
    The bare id still answers the question the field exists for: which test failed.
    """
    seen = []
    for tid in failed_ids:
        m = _SUBTEST_ID.match(tid)
        safe = m.group(1) if m else tid
        if safe not in seen:
            seen.append(safe)
    return seen


def _prepare_log_dir():
    """Make this run's capture directory and prune old ones. None if it cannot be made.

    Capture is best-effort by construction: a run must never fail, change its exit code, or
    lose its status line because a log file could not be created.
    """
    try:
        os.makedirs(LOG_ROOT, exist_ok=True)
        existing = sorted(
            d for d in os.listdir(LOG_ROOT)
            if os.path.isdir(os.path.join(LOG_ROOT, d)))
        for old in existing[:max(0, len(existing) - (MAX_LOG_RUNS - 1))]:
            shutil.rmtree(os.path.join(LOG_ROOT, old), ignore_errors=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        path = os.path.join(LOG_ROOT, stamp)
        suffix = 1
        while os.path.exists(path):
            suffix += 1
            path = os.path.join(LOG_ROOT, f'{stamp}-{suffix}')
        os.makedirs(path)
        return path
    except OSError:
        return None


def _open_log(log_dir, name):
    """A capture file under `log_dir`, or None when capture is off or unavailable."""
    if not log_dir:
        return None
    try:
        return open(os.path.join(log_dir, name), 'w', encoding='utf-8')
    except OSError as e:
        print(f'{STATUS_PREFIX} could not capture output to {name}: {e}',
              file=sys.stderr, flush=True)
        return None


class _Tee:
    """Write-through to a live stream and a capture file at once.

    Used on the `-j 1` path, which has no worker pipe for `_pump` to intercept. Only the
    handful of methods `unittest.TextTestRunner` reaches for through its `_WritelnDecorator`
    are implemented, and a write to the capture file can never propagate.
    """

    def __init__(self, stream, fh):
        self._stream = stream
        self._fh = fh

    def write(self, s):
        written = self._stream.write(s)
        try:
            self._fh.write(s)
        except (OSError, ValueError):
            pass  # best-effort capture: a full disk must not fail the run
        return written

    def flush(self):
        self._stream.flush()
        try:
            self._fh.flush()
        except (OSError, ValueError):
            pass  # see write()


def _cpu_snapshot():
    """`(whole-box busy CPU seconds, this process tree's CPU seconds, stolen seconds)`, or None.

    The first two are read together because only their difference means anything: subtracting
    our own consumption from the box's leaves the CPU that went to something else, which is the
    one term in a run's wall clock that nothing had ever recorded.

    The third is `/proc/stat`'s steal column on its own: time the hypervisor ran something
    other than this guest while the guest wanted the core. It is kept separate because the
    busy-minus-own difference cannot see it. This box's kernel accounts a task's CPU from the
    scheduler clock (`CONFIG_PARAVIRT_TIME_ACCOUNTING` unset), so a stolen tick is charged to
    whatever process was on the core as if it had run - it lands in `own` and in `busy` alike
    and cancels out of "foreign". Measured on 2026-10-30: sar read 15-19% steal through a suite
    run whose record said 7-9% foreign CPU (dev/changelog/1350). A box with no steal column
    (bare metal, an old kernel) reports 0.0, which is what it has.

    `RUSAGE_CHILDREN` accumulates a descendant's CPU into ours as each level reaps it, so a
    worker's ffmpeg and node children are counted as ours rather than as foreign - provided
    they were waited for. A leaked child is not, and reading it as foreign load is the honest
    answer anyway.

    Best-effort, exactly like the log capture: a box with no `/proc/stat` (or a `sysconf`
    that will not answer) returns None and the run simply records no contention figure.
    """
    try:
        with open('/proc/stat', 'r') as fh:
            fields = [int(x) for x in fh.readline().split()[1:]]
        hz = os.sysconf('SC_CLK_TCK')
    except (OSError, ValueError, IndexError):
        return None
    if len(fields) < 5 or not hz:
        return None
    idle = fields[3] + fields[4]          # idle + iowait
    steal = fields[7] if len(fields) > 7 else 0
    own = 0.0
    for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN):
        ru = resource.getrusage(who)
        own += ru.ru_utime + ru.ru_stime
    return (sum(fields) - idle) / hz, own, steal / hz


def _foreign_cpu(before, after, wall):
    """`(seconds, share of the box)` that went to other work, or None when unmeasured.

    The share is against `wall * cpu_count` - the core-seconds the box had to give - so it
    reads as "this fraction of the machine was somebody else's" rather than as a load average
    nobody can interpret. Clamped at both ends: sampling is not atomic with the run, and a
    negative or above-1 figure would be an artifact rather than a measurement.
    """
    if before is None or after is None or not wall or wall <= 0:
        return None
    seconds = max(0.0, (after[0] - before[0]) - (after[1] - before[1]))
    cores = os.cpu_count() or 1
    return seconds, min(1.0, seconds / (wall * cores))


def _stolen_cpu(before, after, wall):
    """`(seconds, share of the box)` the hypervisor took from this guest, or None.

    Read from the steal column `_cpu_snapshot` carries as its third element, against the same
    `wall * cpu_count` denominator as the foreign share, so the two read side by side: "this
    fraction went to other work on the box, and this fraction the box never had". A snapshot
    without the column (one taken before it existed) answers None, never zero.
    """
    if before is None or after is None or not wall or wall <= 0:
        return None
    if len(before) < 3 or len(after) < 3:
        return None
    seconds = max(0.0, after[2] - before[2])
    cores = os.cpu_count() or 1
    return seconds, min(1.0, seconds / (wall * cores))


def _git_info():
    def _run(args):
        try:
            return subprocess.run(
                ['git'] + args, cwd=_REPO, capture_output=True, text=True, timeout=10
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ''
    commit = _run(['rev-parse', '--short', 'HEAD']) or 'unknown'
    dirty = bool(_run(['status', '--porcelain']))
    return commit, dirty


def _class_key(test_id):
    """The per-class bucket a test id belongs to: 'test_mod.ClassName'.

    test.id() looks like 'tests.test_mod.ClassName.test_method'. The module is part of the
    key because class names repeat across modules - `AgedRenderTests` is declared in four
    page-JS modules and `RouteTests` in six - and a bare-name bucket summed them, so the
    movers list named a class that no single file held and a new module's classes read as
    growth in an old one (dev/changelog/1167). Records written before then carry bare
    names; `_module_weights` reads either.
    """
    parts = test_id.split('.')
    if len(parts) >= 3:
        return f'{parts[-3]}.{parts[-2]}'
    return parts[-2] if len(parts) >= 2 else test_id


def _per_module(timings):
    """Aggregate per-test timings into {'test_mod.ClassName': seconds}."""
    agg = {}
    for dur, tid in timings:
        key = _class_key(tid)
        agg[key] = agg.get(key, 0.0) + dur
    return agg


def _charged(record):
    """Total time charged to each class: its tests plus its own setUpClass.

    `per_module` keeps meaning exactly what it has always meant (in-test time) so the
    committed history stays comparable across the re-baselines; this is the figure the
    movers list should actually rank on. Records written before 2026-08-05 carry no
    fixture key and simply read as zero.
    """
    agg = dict(record.get('per_module', {}))
    for k, v in record.get('per_module_fixture', {}).items():
        agg[k] = agg.get(k, 0.0) + v
    return agg


def _load_history(path=HISTORY_PATH):
    if not os.path.exists(path):
        return []
    records = []
    with open(path, 'r') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # tolerate a partially-written trailing line; skip it
    return records


def _append_history(record, path=HISTORY_PATH):
    records = _load_history(path)
    records.append(record)
    if len(records) > MAX_HISTORY_LINES:
        records = records[-MAX_HISTORY_LINES:]
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        for r in records:
            f.write(json.dumps(r, sort_keys=True) + '\n')
    os.replace(tmp, path)


def _median(values):
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def _jobs_of(record):
    """How many worker processes a record was produced by.

    Records written before sharding existed carry no `jobs` key and were all serial, so
    they read as 1 - which keeps every one of them comparable against a `-j 1` run today.
    """
    return record.get('jobs', 1)


def _passing_same_tier(records, tier, jobs, shard_order='forward', mapped=False):
    """Prior passing runs comparable with this one.

    Filtered on `jobs` as well as `tier` for the same reason `tier` was there first: a
    3-shard wall clock and a serial wall clock measure different things, and a median
    mixing them would describe neither.

    `shard_order` segments it once more. `--reverse-shards` packs lightest-first on purpose,
    which produces a deliberately worse-balanced split and therefore a slower run (232.6s
    against 217.9s forward, measured). It is a correctness check, not a performance
    measurement, so its records must not drag the forward baseline up and mask a real
    regression. Records predating this key read as forward, which is what they were.

    `mapped` segments a run that built the test map (`--map`): its recorder costs about 6% of
    a whole run (dev/changelog/1780), so a mapped run against a plain baseline
    would read as a slowdown, and a plain one against mapped runs would hide one.

    And the box: the history is committed and every dev box appends to it, and one box ran
    the suite in 785 s where another took 1570 s at the same shard count (dev/changelog/2037).
    A record with no `host` is taken to be this box's; every real one has it.
    """
    here = platform.node()
    return [
        r for r in records
        if r.get('tier') == tier and _jobs_of(r) == jobs
        and r.get('shard_order', 'forward') == shard_order
        and bool(r.get('mapped')) == bool(mapped)
        and r.get('host', here) == here
        and r.get('failures', 0) == 0 and r.get('errors', 0) == 0
    ]


def _ms_per_test(record):
    """Milliseconds of wall clock per test, or None when the record cannot answer.

    Derived rather than stored, so every one of the 300 committed records already carries it
    and no migration is needed. A record with no `test_count` (or a run that collected
    nothing) has no per-test cost at all - it must read as absent rather than as zero, or a
    missing figure would look like the fastest suite ever recorded.
    """
    count = record.get('test_count') or 0
    wall = record.get('total_wall')
    if not count or not isinstance(wall, (int, float)):
        return None
    return float(wall) / count * 1000.0


def _per_test_drift(prior_passing, record):
    """`(before, recent)` ms/test when per-test cost has stepped up and stayed, else None.

    The last DRIFT_RECENT runs (this one included) against the earlier ones in the window,
    both sides as medians so one contended run cannot invent a drift, and the current run has
    to still be over the earlier level - a suite that has already come back down is not
    drifting now. `prior_passing` is already tier/jobs/shard_order filtered by the caller.
    """
    now = _ms_per_test(record)
    if now is None:
        return None
    series = [v for v in (_ms_per_test(r) for r in prior_passing) if v is not None]
    window = (series + [now])[-DRIFT_WINDOW:]
    if len(window) < DRIFT_RECENT + DRIFT_MIN_PRIOR:
        return None
    recent = _median(window[-DRIFT_RECENT:])
    before = _median(window[:-DRIFT_RECENT])

    def _over(value):
        return (before > 0 and value > before * (1 + PER_TEST_DRIFT_TOL)
                and (value - before) > PER_TEST_DRIFT_FLOOR_MS)

    return (before, recent) if _over(recent) and _over(now) else None


def _top_movers(this_pm, base_pm, n=5):
    deltas = []
    for k in set(this_pm) | set(base_pm):
        d = this_pm.get(k, 0.0) - base_pm.get(k, 0.0)
        if d > 0.05:
            deltas.append((d, k))
    deltas.sort(reverse=True)
    return deltas[:n]


def _status_line(record, prior_passing):
    """Build the always-printed INFO/WARNING status line for this run."""
    tier = record['tier']
    total = record['total_wall']
    count = record['test_count']
    jobs = _jobs_of(record)
    ceiling = CEILINGS_MS_PER_TEST.get((tier, jobs))

    # Sum of per-test plus setUpClass time. Read it as "how much test-time this run
    # accounted for", NOT as a machine-independent constant: it is per-test *wall* time, so
    # it inflates under contention - 620.2s across 3 shards against 388.7s for the same
    # tests serially, a 1.6x stretch from three workers sharing 2 cores. Useful within a
    # fixed -j (it is what the movers list ranks on) and useful as a contention read; not
    # comparable across a -j change. Only compare it against a run with the same `jobs`,
    # which is exactly what _passing_same_tier already enforces.
    charged = record.get('total_charged')
    jobs_txt = f", {jobs} shards, {charged:.1f}s charged" if jobs > 1 and charged else ''
    per_test = _ms_per_test(record)
    per_test_txt = _facts_text(record)

    window = prior_passing[-BASELINE_WINDOW:]
    if len(window) < MIN_BASELINE_RUNS:
        return (f"{STATUS_PREFIX} INFO {total:.1f}s / {count} tests{per_test_txt} - baseline "
                f"warming up ({len(window)}/{MIN_BASELINE_RUNS} passing runs recorded at "
                f"-j {jobs}){jobs_txt}")

    baseline = _median([r['total_wall'] for r in window])
    over_baseline = total > baseline * (1 + TOL)
    # Against ms/test, never the wall clock: a run cannot be over the ceiling merely for
    # having more tests in it. A run that collected nothing has no per-test cost and so
    # cannot be judged here - the shard-partition and missing-emit checks own that failure.
    over_ceiling = ceiling is not None and per_test is not None and per_test > ceiling
    # Deliberately reads the WHOLE passing same-tier history, not `window`: a step change is
    # only visible while the window still remembers both sides of it, and the rolling median
    # is capped at 10 runs precisely so it forgets quickly.
    drift = _per_test_drift(prior_passing, record)

    # Reported on every line, INFO included: fixture time is the half of the suite that
    # per_module cannot see, and a 34.6s module hid inside it for a week (_TimingResult).
    fixture = sum(record.get('per_module_fixture', {}).values())
    fixture_txt = f", {fixture:.1f}s in setUpClass" if fixture >= 1.0 else ''

    if not (over_baseline or over_ceiling or drift):
        return (f"{STATUS_PREFIX} INFO {total:.1f}s / {count} tests{per_test_txt} OK - "
                f"within baseline (median {baseline:.1f}s over last {len(window)}, ceiling "
                f"{'n/a' if ceiling is None else f'{ceiling:.0f}ms/test'}"
                f"{fixture_txt}{jobs_txt})")

    reasons = []
    if over_baseline:
        pct = (total / baseline - 1) * 100
        reasons.append(f"+{pct:.0f}% vs baseline {baseline:.1f}s")
    if over_ceiling:
        reasons.append(f"over ceiling {ceiling:.0f}ms/test")
    if drift:
        before, recent = drift
        reasons.append(f"per-test cost drifting {before:.1f} -> {recent:.1f}ms/test "
                       f"(+{(recent / before - 1) * 100:.0f}%) over the last "
                       f"{DRIFT_RECENT} runs")
    if fixture_txt:
        reasons.append(fixture_txt.lstrip(', '))
    if jobs_txt:
        reasons.append(jobs_txt.lstrip(', '))
    movers = _top_movers(_charged(record), _charged(window[-1]))
    movers_txt = ('; top movers: ' + ', '.join(f"{k} +{d:.1f}s" for d, k in movers)) if movers else ''
    return (f"{STATUS_PREFIX} WARNING {total:.1f}s / {count} tests{per_test_txt} - "
            f"{', '.join(reasons)}{movers_txt}")


def _facts_text(record):
    """` (ms/test, foreign CPU, stolen CPU, skipped)` for a status line, or ''."""
    # Named on every line, INFO included: wall clock grows when tests are added, so ms/test is
    # the figure that says whether the suite got SLOWER rather than bigger, and six ceiling
    # re-baselines in a row have said so in prose without anything printing the number.
    # The foreign-CPU share rides in the same parenthesis and for the same reason: it is the
    # other half of why a wall clock moves, and until it was measured a reader had no way to
    # tell a contended run from a slow one.
    per_test = _ms_per_test(record)
    share = record.get('foreign_cpu_share')
    facts = ([f'{per_test:.1f}ms/test'] if per_test is not None else [])
    if share is not None:
        facts.append(f'{share * 100:.0f}% foreign CPU')
    # The hypervisor's share rides next to it: it is the term foreign CPU cannot see on this
    # kernel (see _cpu_snapshot), and the 2026-10-29 step from 76 to 89 ms/test at one commit
    # was entirely this figure going from 1% to 17% (dev/changelog/1350).
    stolen = record.get('steal_cpu_share')
    if stolen is not None:
        facts.append(f'{stolen * 100:.0f}% stolen by the host')
    # A skip counts as a pass, so a suite that silently shrank reads OK with a normal-looking
    # test count. Naming the skips on every line is what makes that visible even when a
    # future gate lands without a run_tests.sh guard behind it (dev/changelog/1135). Records
    # from before the key existed carry none, and a missing count is unknown, never zero.
    skipped = record.get('skipped')
    if skipped is not None:
        facts.append(f'{skipped} skipped')
    return f" ({', '.join(facts)})" if facts else ''


# ── Sharding ──────────────────────────────────────────────────────────────────

def _discover_modules():
    """Every test module, as dotted names. Sorted, so a shard split is reproducible.

    A flat listing of `tests/test_*.py` rather than a `loader.discover()` walk, because the
    parent must not import the suite: importing it in the parent AND in every worker would
    pay the whole import cost N+1 times. There are no test modules below `tests/` itself
    (`tests/support` and `tests/fixtures` hold no `test_*.py`), so the two agree, and
    _assert_no_module_was_dropped is what proves they still do.

    The capture tier (`tests/capture/scenario_*.py`) is left out on purpose and by name, in
    both this listing and the `-j 1` discover: a scenario is a real-time recording measured
    in minutes, and it has its own runner, `--capture` (dev/changelog/1223).
    `tests/test_capture_tier_layout.py` fails if a `test_*.py` ever lands in that folder.
    """
    tests_dir = os.path.join(_REPO, 'tests')
    return sorted(
        'tests.' + f[:-3] for f in os.listdir(tests_dir)
        if f.startswith('test_') and f.endswith('.py')
    )


def _module_weights(modules, history):
    """Estimated seconds per module, from the most recent passing run.

    History is per *class*, not per module, so each module is read once to find out which
    classes it declares. That is a cheap text scan, not an import. A module with no history
    (brand new, or renamed) gets the mean, which is a better guess than zero - zero would
    pile every new module into one shard.

    A record from a sharded run carries per-test times inflated by contention (~1.6x on this
    box), so the absolute planned-load figures printed at the start of a run read high after
    the first parallel record lands. Packing only ever compares weights against each other,
    so that scales out. A selected run's time budget reads them as seconds, and divides by
    the shard count of the record they came from (`_within_budget`): a record's module times
    sum to its wall clock times its shards.
    """
    # A whole-suite record only: a selected run's record holds a few modules, and every
    # other module would fall back to the mean.
    record = _newest_green_full(history)
    charged = _charged(record) if record else {}
    if not charged:
        return {m: 1.0 for m in modules}

    weights = {}
    for mod in modules:
        path = os.path.join(_REPO, mod.replace('.', os.sep) + '.py')
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                classes = re.findall(r'^class (\w+)', fh.read(), re.M)
        except OSError:
            classes = []
        # Module-qualified keys first (every record since dev/changelog/1167); a bare
        # class name is what an older record holds, and is only read when no qualified
        # bucket exists so a name shared across modules is never counted twice.
        base = mod.rsplit('.', 1)[-1]
        weights[mod] = sum(charged.get(f'{base}.{c}', charged.get(c, 0.0)) for c in classes)

    known = [w for w in weights.values() if w > 0]
    fallback = (sum(known) / len(known)) if known else 1.0
    return {m: (w if w > 0 else fallback) for m, w in weights.items()}


def _pack_shards(modules, jobs, weights, reverse=False):
    """Greedy longest-processing-time bin packing: heaviest module into the lightest shard.

    Whole modules only, never individual tests, so a class cannot be separated from the
    `setUpClass` that pays for it. LPT is the right algorithm here because the distribution
    is long-tailed - one 25s module and a hundred sub-second ones - and it measured 139/139/139
    against a 205.7s run, i.e. balanced enough that a smarter packer would buy nothing.

    `reverse` packs lightest-first instead. It produces a *different but still valid* split
    and exists so the shuffle check in dev/docs/PERF-test-suite.md can prove the suite is
    order-independent rather than merely surviving one particular arrangement.
    """
    shards = [[] for _ in range(jobs)]
    load = [0.0] * jobs
    ordered = sorted(modules, key=lambda m: (weights.get(m, 0.0), m), reverse=not reverse)
    for mod in ordered:
        i = load.index(min(load))
        shards[i].append(mod)
        load[i] += weights.get(mod, 0.0)
    # Drop shards that got nothing (only possible with -j above the module count) and their
    # loads together, so the printed plan always has one entry per worker actually spawned.
    kept = [(s, load[i]) for i, s in enumerate(shards) if s]
    return [s for s, _ in kept], [w for _, w in kept]


def _assert_no_module_was_dropped(modules, shards):
    """A module that lands in no shard is a silently smaller suite that still prints OK.

    That is the exact false-assurance failure that got the `--all` flag removed
    (dev/changelog/513), so it is a hard error rather than a warning.
    """
    assigned = [m for s in shards for m in s]
    missing = sorted(set(modules) - set(assigned))
    dupes = sorted({m for m in assigned if assigned.count(m) > 1})
    if missing or dupes:
        raise SystemExit(
            f'{STATUS_PREFIX} FATAL shard split is not a partition of the suite - '
            f'missing={missing} duplicated={dupes}')


def _pump(stream, tag, lock, log_fh=None):
    """Relay one worker's verbose output live, tagged with its shard number.

    Line-buffered on purpose. unittest's verbosity=2 writes a test's description and its
    result in two separate calls, so reading by line reassembles `... ok` onto the line it
    belongs to; reading by chunk would shred three workers' output into each other.

    `log_fh` gets the same lines untagged, which is what survives the run for a later reader.
    """
    try:
        for line in stream:
            if log_fh is not None:
                try:
                    log_fh.write(line)
                except (OSError, ValueError):
                    pass  # best-effort capture: a full disk must not fail the run
            with lock:
                sys.stderr.write(f'[{tag}] {line}')
    finally:
        if log_fh is not None:
            log_fh.close()
        stream.close()


def _run_worker(modules, emit_path, map_emit=None):
    """The worker half: run this shard's modules and write the result where the parent reads it.

    With `map_emit`, each module is imported and run inside its own testmap window and what
    each read is written there too (tests/support/testmap.py)."""
    loader = unittest.TestLoader()
    mapper = None
    if map_emit:
        from tests.support.testmap import MappedModule, ModuleMap
        mapper = ModuleMap(_REPO)
        mapper.start()
        suite = unittest.TestSuite([MappedModule(m, mapper, loader) for m in modules])
    else:
        suite = unittest.TestSuite(loader.loadTestsFromNames(modules))
    runner = unittest.TextTestRunner(
        resultclass=_TimingResult, verbosity=2, stream=sys.stderr,
    )
    t0 = time.perf_counter()
    result = runner.run(suite)
    if mapper is not None:
        mapper.stop()
        with open(map_emit, 'w', encoding='utf-8') as fh:
            json.dump(mapper.as_dict(), fh)
    payload = {
        'wall': time.perf_counter() - t0,
        'test_count': result.testsRun,
        'skipped': len(result.skipped),
        'failures': len(result.failures),
        'errors': len(result.errors),
        'per_module': _per_module(result.timings),
        'fixtures': {k: v for k, v in result.fixtures.items() if v >= 0.05},
        'failed_ids': _failed_ids(result),
        'successful': result.wasSuccessful(),
    }
    with open(emit_path, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh)
    # The worker's own exit code is advisory - the parent decides from the merged payload -
    # but keep it honest so a shard can be re-run by hand and behave normally.
    return 0 if result.wasSuccessful() else 1


def _run_sharded(shards, log_dir=None, mapping=False, tag=''):
    """Spawn one worker per shard, relay their output, and merge their results.

    Returns a dict shaped like the fields `main()` needs, plus `successful`, and with
    `mapping` a `map` of what each module read. `tag` prefixes the shard labels and log
    names, so a selected run's two phases stay apart.
    """
    tmpdir = tempfile.mkdtemp(prefix='dvr_suite_shards_')
    procs, emits, pumps = [], [], []
    lock = threading.Lock()
    t0 = time.perf_counter()
    for i, shard in enumerate(shards):
        emit = os.path.join(tmpdir, f'shard{i}.json')
        emits.append(emit)
        extra = ['--map-emit', emit + '.map'] if mapping else []
        proc = subprocess.Popen(
            [sys.executable, '-m', 'tests.support.timing', '--worker', '--emit', emit]
            + extra + shard,
            cwd=_REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        procs.append(proc)
        t = threading.Thread(target=_pump,
                             args=(proc.stdout, f'{tag}{i}', lock,
                                   _open_log(log_dir, f'{tag}shard{i}.log')),
                             daemon=True)
        t.start()
        pumps.append(t)

    for proc, t in zip(procs, pumps):
        proc.wait()
        t.join(timeout=30)
    total_wall = time.perf_counter() - t0

    merged = {'test_count': 0, 'skipped': 0, 'failures': 0, 'errors': 0,
              'per_module': {}, 'fixtures': {}, 'failed_ids': [], 'successful': True,
              'total_wall': total_wall, 'map': {} if mapping else None}
    for i, (proc, emit) in enumerate(zip(procs, emits)):
        if not os.path.exists(emit):
            # A worker that died without reporting means an unknown number of tests never
            # ran. Never let that read as a pass.
            raise SystemExit(
                f'{STATUS_PREFIX} FATAL shard {i} exited {proc.returncode} without writing '
                f'a result - {len(shards[i])} modules did not report. Re-run with -j 1.')
        with open(emit, 'r', encoding='utf-8') as fh:
            payload = json.load(fh)
        merged['test_count'] += payload['test_count']
        merged['skipped'] += payload['skipped']
        merged['failures'] += payload['failures']
        merged['errors'] += payload['errors']
        merged['successful'] = merged['successful'] and payload['successful']
        # A worker written before this key existed cannot occur (parent and worker are one
        # file), but a hand-run older worker could, so read it defensively.
        merged['failed_ids'].extend(payload.get('failed_ids', []))
        for key in ('per_module', 'fixtures'):
            for k, v in payload[key].items():
                merged[key][k] = merged[key].get(k, 0.0) + v
        if mapping:
            try:
                with open(emit + '.map', 'r', encoding='utf-8') as fh:
                    merged['map'].update(json.load(fh))
            except (OSError, ValueError) as e:
                raise SystemExit(f'{STATUS_PREFIX} FATAL shard {i} wrote no test map ({e}); '
                                 'a map missing a shard would silently select too little')
        print(f'{STATUS_PREFIX} shard {tag}{i}: {payload["test_count"]} tests '
              f'({payload["skipped"]} skipped), {payload["wall"]:.1f}s, '
              f'{"OK" if payload["successful"] else "FAILED"}',
              file=sys.stderr, flush=True)

    merged['failed_ids'] = sorted(set(merged['failed_ids']))
    shutil.rmtree(tmpdir, ignore_errors=True)
    return merged


def _discover_capture_modules():
    """Every capture-tier scenario module, as dotted names, sorted."""
    return sorted(
        'tests.capture.' + f[:-3] for f in os.listdir(CAPTURE_DIR)
        if f.startswith(CAPTURE_PREFIX) and f.endswith('.py')
    )


def _run_capture(args):
    """The capture tier: every scenario (or the named ones), serially, in this process.

    Serially because each scenario is a real-time recording against a simulator in this
    process, and two at once would share the CPU and the simulator's clock. With `--repeat N`
    the whole set runs N times and stops at the first red pass, which is the admission rule
    (DESIGN-simulator.md §4: 20 runs in a row). Each pass writes one record to its own
    history file under the tier `capture`, or `capture:<names>` for a partial run, so a
    partial run is never compared with a whole one."""
    modules = _discover_capture_modules()
    if args.scenario:
        wanted = [f'tests.capture.{CAPTURE_PREFIX}{n.removeprefix(CAPTURE_PREFIX)}'
                  for n in args.scenario]
        unknown = [m for m in wanted if m not in modules]
        if unknown:
            raise SystemExit(f'{STATUS_PREFIX} FATAL no capture scenario {unknown}; there are '
                             f'{[m.rsplit(".", 1)[1] for m in modules]}')
        modules = wanted
    tier = 'capture' if not args.scenario else 'capture:' + ','.join(
        sorted(m.rsplit('.', 1)[1] for m in modules))
    log_dir = _prepare_log_dir()
    passed = 0
    for n in range(1, args.repeat + 1):
        started_utc = datetime.now(timezone.utc).isoformat(timespec='seconds')
        cpu_before = _cpu_snapshot()
        suite = unittest.TestLoader().loadTestsFromNames(modules)
        log_fh = _open_log(log_dir, f'capture-pass{n}.log')
        runner = unittest.TextTestRunner(
            resultclass=_TimingResult, verbosity=2,
            stream=_Tee(sys.stderr, log_fh) if log_fh is not None else sys.stderr)
        t0 = time.perf_counter()
        try:
            result = runner.run(suite)
        finally:
            if log_fh is not None:
                log_fh.close()
        wall = time.perf_counter() - t0
        cpu_after = _cpu_snapshot()
        foreign = _foreign_cpu(cpu_before, cpu_after, wall)
        stolen = _stolen_cpu(cpu_before, cpu_after, wall)
        commit, dirty = _git_info()
        failed_ids = _failed_ids(result)
        record = {
            'ts_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'started_utc': started_utc,
            'git_commit': commit, 'git_dirty': dirty, 'tier': tier, 'jobs': 1,
            'host': platform.node(), 'python': platform.python_version(),
            'total_wall': round(wall, 2), 'test_count': result.testsRun,
            'skipped': len(result.skipped), 'failures': len(result.failures),
            'errors': len(result.errors),
            'per_module': {k: round(v, 2) for k, v in _per_module(result.timings).items()},
            'pass': n, 'of': args.repeat,
        }
        if foreign is not None:
            record['cpu_count'] = os.cpu_count() or 1
            record['foreign_cpu_s'] = round(foreign[0], 2)
            record['foreign_cpu_share'] = round(foreign[1], 4)
        if stolen is not None:
            record['steal_cpu_s'] = round(stolen[0], 2)
            record['steal_cpu_share'] = round(stolen[1], 4)
        if failed_ids:
            record['failed_ids'] = _history_safe_ids(failed_ids)[:MAX_FAILED_IDS]
        prior = _passing_same_tier(_load_history(CAPTURE_HISTORY_PATH), tier, 1)
        line = _status_line(record, prior)
        try:
            _append_history(record, CAPTURE_HISTORY_PATH)
        except OSError as e:
            line += f'  (history write failed: {e})'
        for tid in failed_ids:
            print(f'{STATUS_PREFIX} FAILED {tid}', file=sys.stderr, flush=True)
        print(f'{line} - capture pass {n} of {args.repeat}', file=sys.stderr, flush=True)
        if not result.wasSuccessful():
            break
        passed = n
    if log_dir:
        print(f'{STATUS_PREFIX} output captured to {os.path.relpath(log_dir, _REPO)}/',
              file=sys.stderr, flush=True)
    print(f'{STATUS_PREFIX} capture tier: {passed} of {args.repeat} pass(es) green in a row',
          file=sys.stderr, flush=True)
    sys.exit(0 if passed == args.repeat else 1)


def _parse_args(argv):
    p = argparse.ArgumentParser(prog='run_tests.sh', add_help=True)
    p.add_argument('-j', '--jobs', type=int,
                   default=int(os.environ.get('TEST_JOBS', DEFAULT_JOBS)),
                   help=f'worker processes to split the suite across (default {DEFAULT_JOBS}; '
                        '1 runs everything in one process, the original path)')
    p.add_argument('--reverse-shards', action='store_true',
                   help='pack shards lightest-first - a different valid split, for proving '
                        'the suite is order-independent')
    p.add_argument('--capture', action='store_true',
                   help='run the capture tier (tests/capture/scenario_*.py) instead of the '
                        'default suite: real recordings against the simulator, serially')
    p.add_argument('--repeat', type=int, default=1,
                   help='with --capture: run it this many times, stopping at the first red '
                        'pass (the admission rule is 20 in a row)')
    p.add_argument('--scenario', action='append',
                   help='with --capture: run only this scenario module (repeatable), named '
                        'with or without its scenario_ prefix')
    p.add_argument('--select', metavar='FILE',
                   help='run the modules a JSON file names ({"first": [...], "modules": [...], '
                        '"scans": [...], "all": bool, "why": "...", "budget_s": N, '
                        '"weights_from": PATH}): "first", the modules the last red run on this '
                        'commit named and the "scans" a measured run says are cheap, then '
                        'the rest in the order given, stopping when the first part is red or '
                        'when the estimated wall time passes "budget_s" (the modules left out '
                        'are counted on the status line, which says "covered_by" covers them). '
                        'Recorded apart from the whole suite (tests/.timing_selected.jsonl)')
    p.add_argument('--map', metavar='PATH',
                   help='run the whole suite and write to PATH which repo files each test '
                        'module read (tests/support/testmap.py)')
    p.add_argument('--history', metavar='PATH',
                   help='keep the whole-suite timing record in PATH instead of '
                        'tests/timing_history.jsonl; a new file starts as a copy of that one')
    # Internal: how the parent invokes a worker. Not for humans.
    p.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--emit', help=argparse.SUPPRESS)
    p.add_argument('--map-emit', help=argparse.SUPPRESS)
    p.add_argument('modules', nargs='*', help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main(argv=None):
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.worker:
        sys.exit(_run_worker(args.modules, args.emit, args.map_emit))
    if args.capture:
        _run_capture(args)
    if args.repeat != 1 or args.scenario:
        raise SystemExit(f'{STATUS_PREFIX} FATAL --repeat and --scenario apply to --capture only')
    if args.modules:
        # This runner never takes a bare module list: a whole run produces one comparable
        # history record, and a selected run is asked for by --select, which says why it
        # ran what it ran. Silently ignoring a named module would run the entire suite while
        # the caller believed they had asked for one file - so say so instead.
        raise SystemExit(
            f'{STATUS_PREFIX} FATAL this runner takes no module arguments '
            f'(got {args.modules}). For one module: python3 -m unittest ' + args.modules[0])
    if args.select and args.map:
        raise SystemExit(f'{STATUS_PREFIX} FATAL --map describes the whole suite and cannot '
                         'be built from a --select run')

    jobs = max(1, args.jobs)
    log_dir = _prepare_log_dir()
    if args.select:
        sys.exit(_run_selected(args, jobs, log_dir))
    sys.exit(_run_full(args, jobs, log_dir))


def _history_path(args):
    """The whole-suite history this run reads and appends to. A `--history` file that does
    not exist yet starts as a copy of the committed one, so its baseline is warm from the
    first run (the nightly keeps its own, since its checkout is gone by morning)."""
    path = getattr(args, 'history', None)
    if not path:
        return HISTORY_PATH
    if not os.path.exists(path) and os.path.exists(HISTORY_PATH):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        shutil.copy(HISTORY_PATH, path)
    return path


def _measure(started_utc, cpu_before, merged):
    """The record fields every run shares, measured now that `merged` has finished."""
    cpu_after = _cpu_snapshot()
    foreign = _foreign_cpu(cpu_before, cpu_after, merged['total_wall'])
    stolen = _stolen_cpu(cpu_before, cpu_after, merged['total_wall'])
    per_module = {k: round(v, 2) for k, v in merged['per_module'].items()}
    per_fixture = {k: round(v, 2) for k, v in merged['fixtures'].items()}
    commit, dirty = _git_info()
    record = {
        'ts_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        # When the run began, before discovery. The close-out compares a changed file's
        # mtime against this, not ts_utc: a file edited while the suite ran is older than
        # the run's end and was still never tested (dev/changelog/1486).
        'started_utc': started_utc,
        'git_commit': commit,
        'git_dirty': dirty,
        'host': platform.node(),
        'python': platform.python_version(),
        'total_wall': round(merged['total_wall'], 2),
        # Sum of per-test and setUpClass wall time. Compare it only against runs with the
        # same `jobs` - see the note in _status_line for why it is not a -j-independent
        # figure. total_wall is what a person waits through.
        'total_charged': round(sum(per_module.values()) + sum(per_fixture.values()), 2),
        'test_count': merged['test_count'],
        'skipped': merged['skipped'],
        'failures': merged['failures'],
        'errors': merged['errors'],
        'per_module': per_module,
        # setUpClass/tearDownClass cost, which per_module cannot see. See _TimingResult.
        'per_module_fixture': per_fixture,
    }
    if foreign is not None:
        # Written only where it could be measured, so a record without these keys means
        # "unknown", never "the box was idle". Nothing may read a missing key as zero.
        record['cpu_count'] = os.cpu_count() or 1
        record['foreign_cpu_s'] = round(foreign[0], 2)
        record['foreign_cpu_share'] = round(foreign[1], 4)
    if stolen is not None:
        record['steal_cpu_s'] = round(stolen[0], 2)
        record['steal_cpu_share'] = round(stolen[1], 4)
    failed_ids = merged.get('failed_ids', [])
    if failed_ids:
        # Written only on a red run, so `grep failed_ids` over the history file lists every
        # one of them. A green record carries no such key and nothing may require it.
        # Sanitized on the way into the file and nowhere else: the stderr lines below keep
        # the full subTest suffix, which is what a developer debugging the red run needs,
        # while the committed file gets only bare ids.
        record['failed_ids'] = _history_safe_ids(failed_ids)[:MAX_FAILED_IDS]
    return record


def _report(line, failed_ids, log_dir):
    # Named before the status line, never folded into it: the status line is the one an
    # agent relays verbatim, and burying a failure list inside it would cost it that job.
    for tid in failed_ids:
        print(f'{STATUS_PREFIX} FAILED {tid}', file=sys.stderr, flush=True)
    if log_dir:
        print(f'{STATUS_PREFIX} output captured to '
              f'{os.path.relpath(log_dir, _REPO)}/', file=sys.stderr, flush=True)
    print(line, file=sys.stderr, flush=True)


def _run_full(args, jobs, log_dir):
    """The whole suite: one comparable record in the whole-suite history, and with `--map`
    the test map. Returns the exit code."""
    tier = FULL_TIER
    shard_order = 'reverse' if args.reverse_shards else 'forward'
    history_path = _history_path(args)
    mapping = bool(getattr(args, 'map', None))

    # Brackets discovery and shard planning as well as the run itself. Both of those are our
    # own CPU, which cancels out of the busy-minus-own subtraction, so the figure stays a
    # measure of OTHER work - it is only the denominator (total_wall) that is a shade short.
    started_utc = datetime.now(timezone.utc).isoformat(timespec='seconds')
    cpu_before = _cpu_snapshot()

    if jobs == 1 and not mapping:
        # The original single-process path: one discover, one runner, no worker pipe. The
        # only addition is the capture tee, since there is no `_pump` here to intercept.
        loader = unittest.TestLoader()
        suite = loader.discover(os.path.join(_REPO, 'tests'), pattern='test_*.py')
        log_fh = _open_log(log_dir, 'run.log')
        runner = unittest.TextTestRunner(
            resultclass=_TimingResult, verbosity=2,
            stream=_Tee(sys.stderr, log_fh) if log_fh is not None else sys.stderr,
        )
        t0 = time.perf_counter()
        try:
            result = runner.run(suite)
        finally:
            if log_fh is not None:
                log_fh.close()
        modules = _discover_modules()
        merged = {
            'total_wall': time.perf_counter() - t0,
            'test_count': result.testsRun,
            'skipped': len(result.skipped),
            'failures': len(result.failures),
            'errors': len(result.errors),
            'per_module': _per_module(result.timings),
            'fixtures': {k: v for k, v in result.fixtures.items() if v >= 0.05},
            'failed_ids': _failed_ids(result),
            'successful': result.wasSuccessful(),
        }
    else:
        modules = _discover_modules()
        weights = _module_weights(modules, _load_history(history_path))
        shards, load = _pack_shards(modules, jobs, weights, reverse=args.reverse_shards)
        _assert_no_module_was_dropped(modules, shards)
        print(f'{STATUS_PREFIX} {len(modules)} modules over {len(shards)} shards, '
              f'planned {[round(x) for x in load]}s', file=sys.stderr, flush=True)
        merged = _run_sharded(shards, log_dir, mapping=mapping)
        jobs = len(shards)

    record = _measure(started_utc, cpu_before, merged)
    record['tier'] = tier
    record['jobs'] = jobs
    # Only meaningful when jobs > 1. A reverse run is a correctness check, not a
    # performance measurement - see _passing_same_tier.
    record['shard_order'] = shard_order
    if mapping:
        # The recorder costs a little; a record that carried it says so, so a reader can
        # tell a mapped run from a plain one (the nightly's are mapped).
        record['mapped'] = True

    # Baseline is computed from prior runs only; this run is appended afterward so it does
    # not compare against itself. A failed run is still recorded (for history) but never
    # feeds a future baseline (_passing_same_tier filters it out).
    prior_passing = _passing_same_tier(_load_history(history_path), tier, jobs, shard_order,
                                       mapped=mapping)
    line = _status_line(record, prior_passing)
    try:
        _append_history(record, history_path)
    except OSError as e:
        line += f"  (history write failed: {e})"
    if mapping:
        line += _write_map(args.map, merged, record)

    _report(line, merged.get('failed_ids', []), log_dir)
    _write_report(getattr(args, 'report', ''), modules, merged)
    # Timing is non-fatal: exit code mirrors the unittest result, never the timing check.
    return 0 if merged['successful'] else 1


def _tracked_files():
    try:
        out = subprocess.run(['git', 'ls-files', '-z'], cwd=_REPO, capture_output=True,
                             timeout=60).stdout.decode('utf-8', 'replace')
    except (OSError, subprocess.SubprocessError):
        return None
    return set(filter(None, out.split('\0'))) or None


MAP_VERSION = 2


def _map_index(per_module, tracked):
    """The workers' per-module records turned round: for each file, which modules touched it
    at all (`any`), opened it as text (`open`) and ran each of its functions (`fn`); for each
    listed folder, which modules listed it. A set of modules is a bitmask over the sorted
    module list, written as hex - most functions are run by hundreds of modules, and a list
    of names for each would make the map tens of megabytes."""
    names = sorted(per_module)
    files, dirs = {}, {}

    def entry(f):
        return files.setdefault(f, {'any': 0, 'open': 0, 'fn': {}})

    for i, mod in enumerate(names):
        bit = 1 << i
        rec = per_module[mod]
        for f in rec.get('opened', ()):
            if tracked is None or f in tracked:
                e = entry(f)
                e['any'] |= bit
                e['open'] |= bit
        for f, quals in rec.get('code', {}).items():
            if tracked is None or f in tracked:
                e = entry(f)
                e['any'] |= bit
                for q in quals:
                    e['fn'][q] = e['fn'].get(q, 0) | bit
        for d in rec.get('dirs', ()):
            dirs[d] = dirs.get(d, 0) | bit
    return names, {
        f: {'any': format(e['any'], 'x'), 'open': format(e['open'], 'x'),
            'fn': {q: format(m, 'x') for q, m in sorted(e['fn'].items())}}
        for f, e in sorted(files.items())}, {d: format(m, 'x') for d, m in sorted(dirs.items())}


def _write_map(path, merged, record):
    """Write the test map; the text appended to the status line saying it did, or why not."""
    names, files, dirs = _map_index(merged.get('map') or {}, _tracked_files())
    data = {'version': MAP_VERSION, 'built_utc': record['ts_utc'],
            'commit': record['git_commit'], 'dirty': record['git_dirty'],
            'test_count': record['test_count'],
            'red': bool(record['failures'] or record['errors']),
            'modules': names, 'files': files, 'dirs': dirs}
    modules = names
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, sort_keys=True)
        os.replace(tmp, path)
    except OSError as e:
        return f'; test map NOT written ({e})'
    return f'; test map of {len(modules)} modules written to {path}'


def _last_red_modules(head):
    """Test modules the newest run named as red, when that run was on this commit: the ones a
    retry must prove fixed first. Read from both histories, since either kind of run can be
    the last. A red run on another commit belongs to other work and is ignored."""
    newest = None
    for path in (HISTORY_PATH, SELECTED_HISTORY_PATH):
        for record in _load_history(path):
            if newest is None or record.get('ts_utc', '') > newest.get('ts_utc', ''):
                newest = record
    if (not newest or not (newest.get('failures') or newest.get('errors'))
            or newest.get('git_commit') != head):
        return set()
    found = set()
    for tid in newest.get('failed_ids', []):
        m = FAILED_MODULE_RE.search(tid)
        if m:
            found.add(m.group(1))
    return found


def _read_select(path):
    try:
        with open(path, encoding='utf-8') as fh:
            spec = json.load(fh)
    except (OSError, ValueError) as e:
        raise SystemExit(f'{STATUS_PREFIX} FATAL --select {path} could not be read ({e})')
    if not isinstance(spec, dict):
        raise SystemExit(f'{STATUS_PREFIX} FATAL --select {path} is not a JSON object')
    budget = spec.get('budget_s')
    return {'all': bool(spec.get('all')), 'first': list(spec.get('first') or []),
            'scans': list(spec.get('scans') or []),
            'modules': list(spec.get('modules') or []), 'why': str(spec.get('why') or ''),
            'budget_s': float(budget) if isinstance(budget, (int, float)) and budget > 0 else None,
            'weights_from': str(spec.get('weights_from') or ''),
            'covered_by': str(spec.get('covered_by') or 'the next run of the whole suite'),
            'proven': list(spec.get('proven') or []),
            'report': str(spec.get('report') or '')}


def _newest_green_full(history):
    """The newest green whole-suite record, this box's when it has one.

    Its module times are seconds a selected run's budget is measured in, and a faster box
    spends fewer of them on each module: another box's record would cut a run here to a
    fraction of its budget. Another box's is still better than none."""
    here = platform.node()
    found = None
    for record in reversed(history):
        if (record.get('failures', 0) == 0 and record.get('errors', 0) == 0
                and record.get('tier', FULL_TIER) == FULL_TIER):
            if record.get('host', here) == here:
                return record
            found = found or record
    return found


def _selection_history(args, spec):
    """The whole-suite history a selected run takes its module weights from: this checkout's,
    or the one the spec names when its newest green run is the newer of the two. A checkout
    that runs only selections appends nothing to its own. A named history that cannot be read
    is as good as none."""
    own = _load_history(_history_path(args))
    try:
        other = _load_history(spec['weights_from']) if spec['weights_from'] else []
    except OSError:
        other = []
    a, b = _newest_green_full(own), _newest_green_full(other)
    here = platform.node()
    a_here = bool(a) and a.get('host', here) == here
    b_here = bool(b) and b.get('host', here) == here
    if a_here != b_here:
        # The nightly runs on one box only; a second box's own record wins even when older.
        return own if a_here else other
    if b and (not a or b.get('ts_utc', '') > a.get('ts_utc', '')):
        return other
    return own


def _within_budget(first, rest, weights, jobs, budget):
    """(kept, left, seconds): the head of `rest`, in the order given, that fits `budget`
    seconds of estimated wall time beside the first part, what it leaves, and the estimate
    for the whole selection. The first part always runs, and a run with no first part runs
    at least the head of the list, so a budget never leaves a run with nothing in it. `jobs`
    is the shard count of the record the weights came from: its module times sum to its
    wall clock times that."""
    def wall(mods):
        return sum(weights.get(m, 0.0) for m in mods) / max(1, jobs)

    whole = wall(first) + wall(rest)
    if budget is None or whole <= budget:
        return list(rest), [], whole
    spent, kept = wall(first), []
    for i, mod in enumerate(rest):
        spent += wall([mod])
        if spent > budget and (first or kept):
            return kept, list(rest[i:]), whole
        kept.append(mod)
    return kept, [], whole


def _note_left_out(left, kept, whole_s, budget, log_dir, covered_by, follow_up=False):
    """The sentence a budgeted run carries about what it did not run, printed as its own
    line too. The names go beside the run's logs: a count on the line, never a silent cut."""
    where = ''
    if log_dir:
        try:
            with open(os.path.join(log_dir, LEFT_OUT_NAME), 'w', encoding='utf-8') as fh:
                fh.write('\n'.join(left) + '\n')
            where = f', named in {os.path.relpath(log_dir, _REPO)}/{LEFT_OUT_NAME}'
        except OSError as e:
            where = f' (their names could not be written: {e})'
    note = (f'{len(left)} more module(s) read what changed and were left to {covered_by}: '
            f'the selection is about {whole_s / 60:.0f} min against a budget of '
            f'{budget / 60:.0f}, so the {kept} most direct '
            f'{"are the selection" if follow_up else "ran"}{where}')
    print(f'{SELECT_PREFIX} INFO {note}', file=sys.stderr, flush=True)
    return note


def _module_verdicts(ran, merged):
    """(green, red) module names for a finished run of `ran`. A module is green only when
    the run timed at least one of its tests and named no failure in it. A red run proves
    nothing green at all when a failure cannot be laid at a module that ran: one no module
    name can be read from (an import that failed, a worker's own error), one named for a
    module outside `ran` (a test class another module defines), or none named."""
    red, unread = set(), False
    for tid in merged.get('failed_ids', []):
        m = FAILED_MODULE_RE.search(tid)
        if m:
            red.add(m.group(1))
        else:
            unread = True
    if unread or red - set(ran) or (not merged['successful'] and not red):
        return [], sorted(red)
    timed = {key.split('.', 1)[0] for key in merged.get('per_module', {})}
    return sorted(m for m in ran if m not in red and m.rsplit('.', 1)[-1] in timed), sorted(red)


def _write_report(path, ran, merged, left=()):
    """Which modules this run proved green, for the caller that asked (`report` in the
    spec): the close-out records them with the tree they ran against, so the next run does
    not repeat them (dev/changelog/1908). `merged` None is a run with nothing left to run.
    Written last, so a run that died leaves no report and proves nothing."""
    if not path:
        return
    green, red = _module_verdicts(ran, merged) if merged else ([], [])
    try:
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump({'ran': sorted(ran), 'green': green, 'red': red, 'left': list(left)}, fh)
    except OSError as e:
        print(f'{STATUS_PREFIX} the module report could not be written to {path} ({e}); '
              'the next run will not skip what this one proved', file=sys.stderr, flush=True)


def _merge_phases(a, b):
    out = dict(a)
    for key in ('test_count', 'skipped', 'failures', 'errors', 'total_wall'):
        out[key] = a[key] + b[key]
    for key in ('per_module', 'fixtures'):
        out[key] = dict(a[key])
        for k, v in b[key].items():
            out[key][k] = out[key].get(k, 0.0) + v
    out['failed_ids'] = sorted(set(a['failed_ids']) | set(b['failed_ids']))
    out['successful'] = a['successful'] and b['successful']
    return out


def _selected_line(record, n_modules, n_all, why, first, stopped, left_note='', proven=0):
    total = record['total_wall']
    text = (f"{STATUS_PREFIX} INFO selected run: {record['test_count']} tests from {n_modules} "
            f"of {n_all} modules in {total:.1f}s{_facts_text(record)}")
    if first:
        text += f"; {first} run first{' and were red, so the rest did not run' if stopped else ''}"
    if proven:
        text += (f'; a follow-up: {proven} more module(s) an earlier run proved green on '
                 'unchanged inputs were not run again')
    if left_note:
        text += f'; {left_note}'
    return text + f" - {why}; a selected run is not judged against the whole suite's baseline"


def _run_selected(args, jobs, log_dir):
    """`--select`: the first part (the spec's own, the last red run's modules and the spec's
    tree scans under SCAN_FIRST_MAX_S), then the rest, as one record in the selected
    history. A first part that is red ends the run: the rest would only take minutes to say
    nothing new. A selection over the spec's time budget
    runs the head of its list and says how many modules it left out, however much of the
    suite it is. Only `all` runs the whole suite (after the first part): the caller had no
    selection to make. With no green whole-suite record there is nothing to estimate from,
    so the budget is not applied and the run says so.

    A spec's `proven` modules are not run (a follow-up, dev/changelog/1908). They are taken
    out after the budget's cut, never before it: the cut is made over the whole list, so a
    follow-up covers what a fresh run would and a module the budget left out is not pulled
    in to fill the room. A module the last red run on this commit named always runs."""
    spec = _read_select(args.select)
    modules = _discover_modules()
    known = set(modules)
    unknown = sorted(m for m in spec['first'] + spec['modules'] if m not in known)
    if unknown:
        raise SystemExit(f'{STATUS_PREFIX} FATAL --select names modules that do not exist: '
                         f'{unknown[:10]}')
    commit, _dirty = _git_info()
    red = _last_red_modules(commit) & known
    first = sorted(set(spec['first']) | red)
    history = _selection_history(args, spec)
    measured = _newest_green_full(history)
    weights = _module_weights(modules, history)
    # Unmeasured, every weight is the same guess and none of them says a scan is cheap.
    selected = set(spec['modules'])
    scans = {m for m in spec['scans'] if m in selected
             and weights.get(m, 0.0) <= SCAN_FIRST_MAX_S} if measured else set()
    first = sorted(set(first) | scans)
    in_first = set(first)
    ordered = [m for m in dict.fromkeys(spec['modules']) if m not in in_first]
    budget = spec['budget_s'] if measured else None
    unmeasured_note = ''
    if spec['budget_s'] and not measured and not spec['all']:
        unmeasured_note = ('no green run of the whole suite is recorded to estimate from, so '
                           'the time budget was not applied and every selected module ran')
        print(f'{SELECT_PREFIX} INFO {unmeasured_note}', file=sys.stderr, flush=True)
    rest, left, whole_s = _within_budget(first, ordered, weights,
                                         _jobs_of(measured) if measured else jobs, budget)
    kept_n = len(in_first | set(rest))
    proven = set() if spec['all'] else (set(spec['proven']) & (in_first | set(rest))) - red
    first = [m for m in first if m not in proven]
    rest = [m for m in rest if m not in proven]
    chosen = set(first) | set(rest)
    args.report = spec['report']
    why = spec['why'] or 'selected'

    started_utc = datetime.now(timezone.utc).isoformat(timespec='seconds')
    cpu_before = _cpu_snapshot()
    merged = None
    if first:
        what = []
        if red:
            what.append(f'{len(red)} the last red run named')
        changed = set(first) & set(spec['first'])
        if changed - red:
            what.append(f'{len(changed - red)} changed')
        if set(first) - red - changed:
            what.append(f'{len(set(first) - red - changed)} cheap that list a changed folder')
        print(f'{STATUS_PREFIX} first: {len(first)} module(s) ({", ".join(what)})',
              file=sys.stderr, flush=True)
        shards, _load = _pack_shards(first, min(jobs, len(first)), weights)
        merged = _run_sharded(shards, log_dir, tag='first-')
        if not merged['successful']:
            record = _measure(started_utc, cpu_before, merged)
            record.update(tier=SELECTED_TIER, jobs=len(shards), modules=len(first))
            if proven:
                record['proven'] = len(proven)
            line = _selected_line(record, len(first), len(modules), why, len(first), True,
                                  proven=len(proven))
            try:
                _append_history(record, SELECTED_HISTORY_PATH)
            except OSError as e:
                line += f'  (history write failed: {e})'
            _report(line, merged['failed_ids'], log_dir)
            _write_report(args.report, first, merged, left)
            return 1

    if spec['all']:
        print(f'{STATUS_PREFIX} running the whole suite: there was no selection to make ({why})',
              file=sys.stderr, flush=True)
        return _run_full(args, jobs, log_dir)

    left_note = (_note_left_out(left, kept_n, whole_s, budget, log_dir,
                                spec['covered_by'], bool(proven)) if left else unmeasured_note)
    if rest:
        shards, load = _pack_shards(rest, min(jobs, len(rest)), weights)
        print(f'{STATUS_PREFIX} {len(rest)} selected modules over {len(shards)} shards, '
              f'planned {[round(x) for x in load]}s', file=sys.stderr, flush=True)
        second = _run_sharded(shards, log_dir)
        merged = second if merged is None else _merge_phases(merged, second)
    if merged is None and not proven:
        raise SystemExit(f'{STATUS_PREFIX} FATAL --select named no modules to run')
    if merged is None:
        # Nothing was measured, so no history record: the line and the report say why.
        line = (f'{STATUS_PREFIX} INFO selected run: 0 tests from 0 of {len(modules)} modules; '
                f'a follow-up: all {len(proven)} module(s) inside the budget were proven green '
                'by an earlier run on unchanged inputs and were not run again'
                + (f'; {left_note}' if left_note else '') + f' - {why}')
        _report(line, [], log_dir)
        _write_report(args.report, [], None, left)
        return 0
    record = _measure(started_utc, cpu_before, merged)
    record.update(tier=SELECTED_TIER, jobs=min(jobs, len(chosen)), modules=len(chosen))
    if left:
        record.update(left_out=len(left), budget_s=budget)
    if proven:
        record['proven'] = len(proven)
    line = _selected_line(record, len(chosen), len(modules), why, len(first), False, left_note,
                          proven=len(proven))
    try:
        _append_history(record, SELECTED_HISTORY_PATH)
    except OSError as e:
        line += f'  (history write failed: {e})'
    _report(line, merged['failed_ids'], log_dir)
    _write_report(args.report, sorted(chosen), merged, left)
    return 0 if merged['successful'] else 1


if __name__ == '__main__':
    main()
