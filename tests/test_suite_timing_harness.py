"""Tier 0 - the timing harness reports the whole run, including setUpClass.

Guards dev/docs/BUGS.md 2026-08-04 10:03 PM "suite timing harness reported a 34.6s module as
0.0s". Design and measurements: dev/changelog/468.

`_TimingResult` used to time only startTest..stopTest, so every second spent in
setUpClass/tearDownClass/setUpModule fell outside `per_module` entirely. That is not a
rounding error on this suite: tests/test_channel_search_page_js.py does ALL of its work in
one setUpClass (a node/jsdom run) and its 154 tests each report ~0.0s, so the single most
expensive module in the suite was invisible to the `[SUITE-TIMING]` movers list that exists
precisely to name what got slower.

Nothing here runs the real suite or writes tests/timing_history.jsonl - it drives
_TimingResult over a synthetic suite whose fixtures sleep known amounts.
  python3 -m unittest tests.test_suite_timing_harness
"""
import io
import json
import os
import platform
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import timing  # noqa: E402
from tests.support.timing import (  # noqa: E402
    CEILINGS_MS_PER_TEST, DRIFT_MIN_PRIOR, DRIFT_RECENT, MAX_LOG_RUNS, STATUS_PREFIX, _Tee,
    _assert_no_module_was_dropped, _charged, _cpu_snapshot, _discover_modules, _failed_ids,
    _foreign_cpu, _history_safe_ids, _module_weights, _ms_per_test, _open_log, _pack_shards,
    _stolen_cpu,
    _passing_same_tier, _per_module, _per_test_drift, _prepare_log_dir, _pump, _status_line,
    _TimingResult,
)

FIXTURE_SLEEP = 0.30
TEST_SLEEP = 0.05

J3_HISTORY_FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures',
                                  'timing_history_j3.jsonl')


class _Expensive:
    """Everything in setUpClass, nothing in the tests - test_channel_search_page_js's
    shape, which is the shape the old harness could not see at all."""

    @classmethod
    def setUpClass(cls):
        time.sleep(FIXTURE_SLEEP)

    def test_one(self):
        pass

    def test_two(self):
        pass


class _Cheap:
    """The ordinary shape: no class fixture, the cost is inside the test."""

    def test_one(self):
        time.sleep(TEST_SLEEP)


def _key(cls):
    """The bucket a class's time lands in: module-qualified since dev/changelog/1167."""
    return f"{cls.__module__.rsplit('.', 1)[-1]}.{cls.__name__}"


def _run(*classes):
    """Drive _TimingResult over the given classes and return (result, wall).

    `_Expensive` and `_Cheap` become a TestCase only here: declared as one at module level,
    the real suite would collect and run them too (dev/changelog/1260)."""
    cases = [c if issubclass(c, unittest.TestCase)
             else type(c.__name__, (c, unittest.TestCase), {'__module__': c.__module__})
             for c in classes]
    suite = unittest.TestSuite(
        unittest.TestLoader().loadTestsFromTestCase(c) for c in cases)
    runner = unittest.TextTestRunner(resultclass=_TimingResult, verbosity=0,
                                     stream=io.StringIO())
    t0 = time.perf_counter()
    result = runner.run(suite)
    return result, time.perf_counter() - t0


class FixtureTimeIsAttributedTests(unittest.TestCase):

    def test_setupclass_time_lands_in_the_fixture_bucket(self):
        """The headline defect: a class whose whole cost is setUpClass reported zero."""
        result, _ = _run(_Cheap, _Expensive)

        self.assertGreaterEqual(result.fixtures.get(_key(_Expensive), 0.0),
                                FIXTURE_SLEEP * 0.8,
                                'setUpClass time was not charged to the class that paid it')

    def test_the_first_class_in_the_run_is_not_exempt(self):
        """The specific miss the first attempt at this still had. Anchoring the gap on the
        first stopTest instead of on startTestRun exempts whichever class runs FIRST - and
        alphabetically that is test_channel_search_page_js, the one module the fix was
        written for. Its 26s fixture would have stayed invisible."""
        result, _ = _run(_Expensive, _Cheap)

        self.assertGreaterEqual(result.fixtures.get(_key(_Expensive), 0.0),
                                FIXTURE_SLEEP * 0.8,
                                'the run-leading class paid no fixture time')

    def test_in_test_plus_fixture_accounts_for_the_whole_run(self):
        """The invariant that makes the number trustworthy: nothing may fall between the
        two buckets, or the next expensive fixture hides in the remainder the same way."""
        result, wall = _run(_Expensive, _Cheap)

        accounted = sum(_per_module(result.timings).values()) + sum(result.fixtures.values())
        self.assertAlmostEqual(accounted, wall, delta=max(0.15, wall * 0.1),
                               msg=f'{wall - accounted:.2f}s of the run is in neither bucket')

    def test_a_cheap_class_is_not_charged_a_fixture_it_never_had(self):
        """The counterpart: the gap is real elapsed time, not a flat allowance."""
        result, _ = _run(_Cheap, _Expensive)

        self.assertLess(result.fixtures.get(_key(_Cheap), 0.0), FIXTURE_SLEEP / 2)


class ChargedAndStatusLineTests(unittest.TestCase):
    """What the two figures are used for once recorded."""

    def test_charged_sums_the_tests_and_the_fixture_of_each_class(self):
        record = {'per_module': {'A': 1.0, 'B': 2.0}, 'per_module_fixture': {'A': 4.0}}

        self.assertEqual(_charged(record), {'A': 5.0, 'B': 2.0})

    def test_charged_reads_a_pre_2026_08_04_record_as_zero_fixture(self):
        """tests/timing_history.jsonl is committed and every record predating the
        per_module_fixture key carries none; a KeyError there would break the movers list
        on the first run after the upgrade."""
        self.assertEqual(_charged({'per_module': {'A': 1.0}}), {'A': 1.0})

    def test_a_class_with_only_fixture_time_still_appears(self):
        """test_channel_search_page_js is exactly this row - 0.0s of tests, 26s of
        setUpClass - and it must be rankable."""
        record = {'per_module': {}, 'per_module_fixture': {'JsdomTests': 26.0}}

        self.assertEqual(_charged(record), {'JsdomTests': 26.0})

    def _line(self, **over):
        # 1000 tests, not 10: the ceiling reads ms/test since dev/changelog/835, and a
        # 10-test record would be 10,000ms/test - over any ceiling, for the wrong reason.
        record = {'tier': '0-2', 'total_wall': 100.0, 'test_count': 1000,
                  'per_module': {'A': 60.0}, 'per_module_fixture': {'B': 33.5}}
        record.update(over)
        prior = [{'tier': '0-2', 'total_wall': 100.0, 'failures': 0, 'errors': 0,
                  'per_module': {'A': 60.0}}] * 5
        return _status_line(record, prior)

    def test_the_status_line_names_the_fixture_time_on_a_healthy_run(self):
        """Reported on INFO too, not only on WARNING - the blind spot lasted as long as it
        did because every run in that window was reporting INFO."""
        line = self._line()

        self.assertIn(f'{STATUS_PREFIX} INFO', line)
        self.assertIn('33.5s in setUpClass', line)

    def test_a_run_with_no_class_fixtures_says_nothing_about_them(self):
        line = self._line(per_module_fixture={})

        self.assertNotIn('setUpClass', line)


class PerTestDriftTests(unittest.TestCase):
    """Per-test cost, and the drift check built on it (dev/changelog/777).

    The rolling median absorbs any step that lands under TOL - the slower run joins the window
    the next run is compared against - and the hard ceiling that was supposed to backstop that
    has been re-baselined six times, the last two with no measurement behind them. ms/test is
    the figure every one of those notes names as the one to watch, and nothing computed it.
    """

    @staticmethod
    def _run(wall, tests, **over):
        record = {'tier': '0-2', 'jobs': 3, 'total_wall': wall, 'test_count': tests,
                  'total_charged': wall * 3, 'failures': 0, 'errors': 0,
                  'per_module': {'A': wall}, 'per_module_fixture': {}}
        record.update(over)
        return record

    def _history(self, *pairs):
        return [self._run(wall, tests) for wall, tests in pairs]

    def test_per_test_cost_is_derived_from_the_record(self):
        self.assertAlmostEqual(_ms_per_test(self._run(100.0, 1000)), 100.0)

    def test_a_record_that_collected_no_tests_has_no_per_test_cost(self):
        """Zero must read as absent, not as zero - a missing figure that reads as 0.0ms/test
        would look like the fastest suite ever recorded and drag every later comparison."""
        self.assertIsNone(_ms_per_test(self._run(100.0, 0)))
        self.assertIsNone(_ms_per_test({'total_wall': 100.0}))

    def test_a_step_that_stayed_up_is_drift(self):
        prior = self._history(*([(100.0, 1000)] * DRIFT_MIN_PRIOR),
                              *([(120.0, 1000)] * (DRIFT_RECENT - 1)))
        drift = _per_test_drift(prior, self._run(120.0, 1000))
        self.assertIsNotNone(drift)
        self.assertAlmostEqual(drift[0], 100.0)
        self.assertAlmostEqual(drift[1], 120.0)

    def test_one_contended_run_on_its_own_is_not_drift(self):
        """The suite's own history has these - 460.4s at 4001 tests between two runs at ~340s
        - and calling a single stretched run a drift is how the check would lose its
        credibility on the first week."""
        prior = self._history(*([(100.0, 1000)] * (DRIFT_RECENT + DRIFT_MIN_PRIOR)))
        self.assertIsNone(_per_test_drift(prior, self._run(160.0, 1000)))

    def test_a_suite_that_came_back_down_is_not_drifting_now(self):
        prior = self._history(*([(100.0, 1000)] * DRIFT_MIN_PRIOR),
                              *([(120.0, 1000)] * (DRIFT_RECENT - 1)))
        self.assertIsNone(_per_test_drift(prior, self._run(100.0, 1000)))

    def test_adding_tests_is_not_drift(self):
        """The whole reason the check reads ms/test rather than total_wall: six ceiling
        re-baselines in a row concluded "volume, not regression", and a wall-clock rule
        cannot tell those apart."""
        prior = self._history((100.0, 1000), (110.0, 1100), (120.0, 1200), (130.0, 1300),
                              (140.0, 1400), (150.0, 1500), (160.0, 1600), (170.0, 1700))
        self.assertIsNone(_per_test_drift(prior, self._run(180.0, 1800)))

    def test_a_short_history_yields_no_drift_verdict(self):
        prior = self._history(*([(100.0, 1000)] * DRIFT_RECENT))
        self.assertIsNone(_per_test_drift(prior, self._run(200.0, 1000)))

    def test_a_faster_suite_is_never_drift(self):
        prior = self._history(*([(200.0, 1000)] * DRIFT_MIN_PRIOR),
                              *([(100.0, 1000)] * (DRIFT_RECENT - 1)))
        self.assertIsNone(_per_test_drift(prior, self._run(100.0, 1000)))

    def test_drift_warns_even_though_the_wall_clock_is_inside_the_baseline(self):
        """The defect in one assertion: +20% is under TOL and under the ceiling, so before
        this the run reported INFO and its reading then became the baseline.

        50 -> 60ms/test rather than 100 -> 120: the ceiling reads ms/test since
        dev/changelog/835, and at 120 this would be over it, so the assertion would no
        longer be evidence that DRIFT is what caught the step.
        """
        prior = self._history(*([(50.0, 1000)] * DRIFT_MIN_PRIOR),
                              *([(60.0, 1000)] * (DRIFT_RECENT - 1)))
        line = _status_line(self._run(60.0, 1000), prior)

        self.assertTrue(line.startswith(f'{STATUS_PREFIX} WARNING'), line)
        self.assertIn('per-test cost drifting 50.0 -> 60.0ms/test', line)
        self.assertNotIn('over ceiling', line)

    def test_the_per_test_figure_is_named_on_a_healthy_line_too(self):
        prior = self._history(*([(100.0, 1000)] * DRIFT_MIN_PRIOR))
        line = _status_line(self._run(100.0, 1000), prior)

        self.assertTrue(line.startswith(f'{STATUS_PREFIX} INFO'), line)
        self.assertIn('100.0ms/test', line)

    def test_a_serial_run_is_not_drifted_against_shard_history(self):
        """ms/test is no more comparable across a -j change than total_wall is: the same
        tests cost ~150ms serially and ~84ms across three shards."""
        prior = self._history(*([(100.0, 1000)] * (DRIFT_RECENT + DRIFT_MIN_PRIOR)))
        serial = self._run(300.0, 1000, jobs=1)
        self.assertEqual(_passing_same_tier(prior, '0-2', 1), [])
        self.assertIsNone(_per_test_drift(_passing_same_tier(prior, '0-2', 1), serial))


class PerTestCeilingTests(unittest.TestCase):
    """The hard ceiling reads ms/test, not wall clock - dev/changelog/835.

    Guards dev/docs/BUGS.md 2026-08-27 "the suite timing ceiling fired on green runs". A
    wall-clock ceiling moves for two reasons that are not slowdowns - the suite grew, or
    something else was using the box - so it fired on 8 of the last 30 green runs and had been
    re-baselined seven times. ms/test moves for neither: it read 80.8ms over the first 30
    recorded green runs and 85.7ms over the last 30, through 68% growth in test count.
    """

    @staticmethod
    def _run(wall, tests, **over):
        record = {'tier': '0-2', 'jobs': 3, 'total_wall': wall, 'test_count': tests,
                  'failures': 0, 'errors': 0, 'per_module': {'A': wall},
                  'per_module_fixture': {}}
        record.update(over)
        return record

    def _prior(self, wall, tests, n=10):
        return [self._run(wall, tests) for _ in range(n)]

    def test_the_ceiling_is_expressed_in_ms_per_test(self):
        """The unit is the whole change, so it gets an assertion rather than a comment. The
        wall-clock ceilings this replaced were 450 and 400; the serial suite's own measured
        per-test cost is ~155ms, so anything in the hundreds is still a wall clock."""
        self.assertEqual(set(CEILINGS_MS_PER_TEST), {('0-2', 1), ('0-2', 3), ('0-2', 4), ('0-2', 16)})
        for value in CEILINGS_MS_PER_TEST.values():
            self.assertLess(value, 300.0, 'a ceiling this large is still a wall clock')

    def test_the_default_shard_count_has_a_ceiling(self):
        """The lookup is a .get() that quietly skips the check on a miss, so moving
        DEFAULT_JOBS without adding its ceiling would leave every default run unjudged
        (dev/changelog/989)."""
        self.assertIn(('0-2', timing.DEFAULT_JOBS), CEILINGS_MS_PER_TEST)

    def test_a_suite_that_only_grew_does_not_trip_the_ceiling(self):
        """The headline defect. The same per-test cost over twice the tests doubles the wall
        clock, which is what a wall-clock ceiling would have called a regression."""
        ceiling = CEILINGS_MS_PER_TEST[('0-2', 3)]
        per_test = ceiling / 2
        small = self._run(per_test * 2000 / 1000, 2000)
        large = self._run(per_test * 8000 / 1000, 8000)

        for record in (small, large):
            line = _status_line(record, self._prior(record['total_wall'], record['test_count']))
            self.assertIn(f'{STATUS_PREFIX} INFO', line)
            self.assertNotIn('over ceiling', line)
        self.assertGreater(large['total_wall'], 4 * small['total_wall'] - 1)

    def test_a_suite_that_got_slower_per_test_trips_the_ceiling(self):
        """The other direction, at an UNCHANGED test count - which is what the ceiling is
        for, and the case a wall-clock number can only reach by coincidence."""
        ceiling = CEILINGS_MS_PER_TEST[('0-2', 3)]
        record = self._run((ceiling + 20) * 4000 / 1000, 4000)

        line = _status_line(record, self._prior(record['total_wall'], 4000))

        self.assertTrue(line.startswith(f'{STATUS_PREFIX} WARNING'), line)
        self.assertIn(f'over ceiling {ceiling:.0f}ms/test', line)

    def test_the_healthy_line_names_the_ceiling_in_the_same_unit(self):
        """A number on the line in one unit and a comparison made in another is how a reader
        stops being able to check the tool's arithmetic."""
        ceiling = CEILINGS_MS_PER_TEST[('0-2', 3)]
        record = self._run(200.0, 4000)

        line = _status_line(record, self._prior(200.0, 4000))

        self.assertIn(f'ceiling {ceiling:.0f}ms/test', line)
        self.assertNotIn(f'ceiling {ceiling:.0f}s', line)

    def test_a_run_that_collected_nothing_is_not_judged_by_the_ceiling(self):
        """No per-test cost means no verdict. Reading it as 0.0ms/test would call a suite
        that ran nothing the healthiest run ever recorded."""
        record = self._run(500.0, 0)

        line = _status_line(record, self._prior(200.0, 4000))

        self.assertNotIn('over ceiling', line)

    def test_the_recorded_history_would_not_have_warned_under_this_ceiling(self):
        """Replay, not theory. The recorded history is the fixture that proves the change
        does what it claims: the 400s wall ceiling fired on many more green -j 3 runs than
        the ms/test ceiling does, so the WARNING goes back to meaning something.

        Replays a frozen copy of every green forward -j 3 run ever committed (2026-08-13 to
        2026-09-16, when the default moved to -j 4), never the live history file: that one
        keeps only the last MAX_HISTORY_LINES runs, so each -j 4 run pushed a -j 3 one out
        until this test failed on every run (dev/docs/BUGS.md 2026-09-26 08:11 PM,
        dev/changelog/1142)."""
        with open(J3_HISTORY_FIXTURE, 'r', encoding='utf-8') as fh:
            records = [json.loads(line) for line in fh if line.strip()]
        green = [r for r in records
                 if r.get('jobs', 1) == 3 and r.get('shard_order', 'forward') == 'forward'
                 and not r.get('failures', 0) and not r.get('errors', 0)]
        self.assertGreater(len(green), 100, 'history too thin to replay against')

        wall_hits = sum(1 for r in green if r['total_wall'] > 400.0)
        ceiling = CEILINGS_MS_PER_TEST[('0-2', 3)]
        costs = sorted(c for c in (_ms_per_test(r) for r in green) if c is not None)
        per_test_hits = sum(1 for c in costs if c > ceiling)
        median = costs[len(costs) // 2]

        self.assertGreaterEqual(wall_hits, 10)
        self.assertLessEqual(per_test_hits, 3)
        self.assertLess(per_test_hits, wall_hits)
        # The ceiling stays tied to what was actually measured. Every wall-clock re-baseline
        # drifted further from the suite's real cost until 400s sat five times over it, and a
        # backstop that far out backstops nothing.
        self.assertLess(ceiling, median * 1.75,
                        'ceiling has drifted away from the measured per-test cost')


class ForeignCpuTests(unittest.TestCase):
    """How much of the box went to work that was not this suite - dev/changelog/835.

    The two-core box has no swap and the suite is routinely run alongside a browser or a
    build; three runs of ONE unchanged tree once spanned 67.6s. That contention was the
    largest term in the number nobody could explain, and nothing recorded it.
    """

    def test_foreign_is_the_box_minus_our_own_process_tree(self):
        before, after = (100.0, 40.0), (160.0, 90.0)

        seconds, share = _foreign_cpu(before, after, wall=30.0)

        self.assertAlmostEqual(seconds, 10.0)          # 60 busy - 50 ours
        self.assertAlmostEqual(share, 10.0 / (30.0 * (os.cpu_count() or 1)))

    def test_an_idle_box_reports_no_foreign_work(self):
        """Our own CPU accounting for the whole box's busy time is what "the run had the
        machine to itself" looks like, and it must not read as a small positive."""
        self.assertEqual(_foreign_cpu((0.0, 0.0), (50.0, 50.0), wall=30.0)[0], 0.0)

    def test_sampling_skew_can_never_produce_a_negative_share(self):
        """The snapshots are not atomic with the run, so `own` can land slightly ahead of
        `busy`. A negative figure is an artifact, and printing one would discredit the
        number in the only place anybody reads it."""
        seconds, share = _foreign_cpu((0.0, 0.0), (10.0, 12.0), wall=30.0)

        self.assertEqual(seconds, 0.0)
        self.assertEqual(share, 0.0)

    def test_an_unmeasurable_box_yields_no_figure_rather_than_a_zero(self):
        """A platform with no /proc/stat records nothing. Absent must not read as idle."""
        self.assertIsNone(_foreign_cpu(None, (1.0, 1.0), wall=30.0))
        self.assertIsNone(_foreign_cpu((1.0, 1.0), None, wall=30.0))
        self.assertIsNone(_foreign_cpu((1.0, 1.0), (2.0, 2.0), wall=0.0))

    def test_a_snapshot_on_this_box_charges_our_own_work_to_us(self):
        """The claim the whole measurement rests on: CPU this process burns must land in the
        `own` term, or every run would report its own work as somebody else's."""
        before = _cpu_snapshot()
        if before is None:
            self.skipTest('no /proc/stat on this platform')
        sum(range(4_000_000))
        after = _cpu_snapshot()

        self.assertGreater(after[1] - before[1], 0.0)
        seconds, _ = _foreign_cpu(before, after, wall=10.0)
        self.assertLess(seconds, after[0] - before[0])

    def test_the_status_line_names_the_contention(self):
        record = {'tier': '0-2', 'jobs': 3, 'total_wall': 400.0, 'test_count': 4600,
                  'per_module': {'A': 1.0}, 'per_module_fixture': {},
                  'foreign_cpu_share': 0.34}
        prior = [dict(record, failures=0, errors=0) for _ in range(10)]

        self.assertIn('34% foreign CPU', _status_line(record, prior))

    def test_a_run_with_no_contention_figure_says_nothing_about_it(self):
        """Older records carry no such key, and inventing a 0% for them would assert an
        idle box that was never measured."""
        record = {'tier': '0-2', 'jobs': 3, 'total_wall': 400.0, 'test_count': 4600,
                  'per_module': {'A': 1.0}, 'per_module_fixture': {}}
        prior = [dict(record, failures=0, errors=0) for _ in range(10)]

        self.assertNotIn('foreign CPU', _status_line(record, prior))

    def test_stolen_is_the_steal_column_on_its_own(self):
        """dev/changelog/1350: on a kernel that charges a stolen tick to the task that was on
        the core, busy minus own cancels the steal away - a suite run sar read at 15-19% steal
        recorded 7-9% foreign CPU. So the figure is read from the column, never derived."""
        before, after = (100.0, 40.0, 5.0), (160.0, 90.0, 17.0)

        seconds, share = _stolen_cpu(before, after, wall=30.0)

        self.assertAlmostEqual(seconds, 12.0)
        self.assertAlmostEqual(share, 12.0 / (30.0 * (os.cpu_count() or 1)))

    def test_a_snapshot_without_the_steal_column_yields_no_figure(self):
        """A two-element snapshot predates the column; absent must not read as zero."""
        self.assertIsNone(_stolen_cpu((1.0, 1.0), (2.0, 2.0), wall=30.0))
        self.assertIsNone(_stolen_cpu(None, (1.0, 1.0, 0.0), wall=30.0))
        self.assertIsNone(_stolen_cpu((1.0, 1.0, 0.0), (2.0, 2.0, 1.0), wall=0.0))
        self.assertEqual(_stolen_cpu((0.0, 0.0, 5.0), (1.0, 1.0, 4.0), wall=30.0)[0], 0.0)

    def test_a_snapshot_on_this_box_carries_the_steal_column(self):
        snap = _cpu_snapshot()
        if snap is None:
            self.skipTest('no /proc/stat on this platform')
        self.assertEqual(len(snap), 3)
        self.assertGreaterEqual(snap[2], 0.0)

    def test_the_status_line_names_what_the_host_took(self):
        record = {'tier': '0-2', 'jobs': 4, 'total_wall': 900.0, 'test_count': 10000,
                  'per_module': {'A': 1.0}, 'per_module_fixture': {},
                  'foreign_cpu_share': 0.07, 'steal_cpu_share': 0.17}
        prior = [dict(record, failures=0, errors=0) for _ in range(10)]

        line = _status_line(record, prior)
        self.assertIn('7% foreign CPU', line)
        self.assertIn('17% stolen by the host', line)

    def test_a_run_with_no_steal_figure_says_nothing_about_it(self):
        record = {'tier': '0-2', 'jobs': 4, 'total_wall': 900.0, 'test_count': 10000,
                  'per_module': {'A': 1.0}, 'per_module_fixture': {},
                  'foreign_cpu_share': 0.07}
        prior = [dict(record, failures=0, errors=0) for _ in range(10)]

        self.assertNotIn('stolen', _status_line(record, prior))

    def test_the_status_line_names_the_skip_count(self):
        """A skip counts as a pass, so a suite that shrank reads OK unless the line says so.

        Guards dev/docs/BUGS.md 2026-09-26 (dev/changelog/1135): with no node_modules, every
        jsdom-backed test skipped itself and the status line was indistinguishable from a
        whole run.
        """
        record = {'tier': '0-2', 'jobs': 3, 'total_wall': 400.0, 'test_count': 4600,
                  'per_module': {'A': 1.0}, 'per_module_fixture': {}, 'skipped': 949}
        prior = [dict(record, failures=0, errors=0) for _ in range(10)]

        self.assertIn('949 skipped', _status_line(record, prior))
        self.assertIn('0 skipped', _status_line(dict(record, skipped=0), prior))

    def test_a_run_with_no_skip_count_says_nothing_about_it(self):
        """Older records carry no such key, and a missing count is unknown, never zero."""
        record = {'tier': '0-2', 'jobs': 3, 'total_wall': 400.0, 'test_count': 4600,
                  'per_module': {'A': 1.0}, 'per_module_fixture': {}}
        prior = [dict(record, failures=0, errors=0) for _ in range(10)]

        self.assertNotIn('skipped', _status_line(record, prior))


class ShardSplitTests(unittest.TestCase):
    """The shard split must be a partition of the suite - dev/changelog/583.

    A module that lands in no shard is a suite that quietly runs fewer tests and still
    prints OK, which is the false-assurance failure that got the `--all` flag removed
    (dev/changelog/513). These assert the split is total and disjoint, over the real module
    list rather than a synthetic one, so a new test file cannot slip out of the run.
    """

    def _weights(self, modules):
        return {m: float(i % 7 + 1) for i, m in enumerate(modules)}

    def test_every_module_lands_in_exactly_one_shard(self):
        modules = _discover_modules()
        self.assertGreater(len(modules), 100, 'module discovery found almost nothing')

        for jobs in (2, 3, 5):
            shards, _load = _pack_shards(modules, jobs, self._weights(modules))
            assigned = [m for s in shards for m in s]
            self.assertCountEqual(assigned, modules, f'-j {jobs} is not a partition')

    def test_the_reverse_split_is_a_different_partition_of_the_same_modules(self):
        """The shuffle check relies on this: a valid but differently-ordered split is what
        proves the suite is order-independent rather than surviving one arrangement."""
        modules = _discover_modules()
        weights = self._weights(modules)
        fwd, _ = _pack_shards(modules, 3, weights)
        rev, _ = _pack_shards(modules, 3, weights, reverse=True)

        self.assertCountEqual([m for s in rev for m in s], modules)
        self.assertNotEqual(fwd, rev, 'reverse packing produced the identical split')

    def test_this_very_module_is_in_the_discovered_set(self):
        """_discover_modules() lists tests/test_*.py directly instead of importing the
        suite. If that ever drifts from what discovery finds, it drifts silently."""
        self.assertIn('tests.test_suite_timing_harness', _discover_modules())

    def test_a_dropped_module_is_a_hard_error_not_a_smaller_suite(self):
        with self.assertRaises(SystemExit) as caught:
            _assert_no_module_was_dropped(['a', 'b', 'c'], [['a'], ['b']])

        self.assertIn('c', str(caught.exception))

    def test_a_duplicated_module_is_a_hard_error_too(self):
        """Running a module twice inflates test_count and double-charges its time, so the
        history record stops meaning what it says."""
        with self.assertRaises(SystemExit) as caught:
            _assert_no_module_was_dropped(['a', 'b'], [['a', 'b'], ['b']])

        self.assertIn('b', str(caught.exception))

    def test_a_module_with_no_history_gets_the_mean_not_zero(self):
        """A brand new module weighted zero would pile into whichever shard is lightest at
        the end, which is how one shard ends up carrying every new test file."""
        history = [{'failures': 0, 'errors': 0,
                    'per_module': {'AlphaTests': 10.0}, 'per_module_fixture': {}}]
        weights = _module_weights(['tests.test_suite_timing_harness'], history)

        self.assertGreater(weights['tests.test_suite_timing_harness'], 0.0)

    def test_a_class_name_shared_by_two_modules_is_not_summed_into_one_bucket(self):
        """dev/changelog/1167: `AgedRenderTests` lives in four page-JS modules and
        `RouteTests` in six, and a bare-name bucket added them together - so the movers
        list named a class no single file held. The key carries the module."""
        self.assertEqual(timing._class_key('tests.test_alpha.RouteTests.test_x'),
                         'test_alpha.RouteTests')
        self.assertNotEqual(timing._class_key('tests.test_alpha.RouteTests.test_x'),
                            timing._class_key('tests.test_beta.RouteTests.test_x'))

    def test_module_weights_read_the_qualified_key_before_a_bare_one(self):
        """A record that holds both spellings (the run that introduced the qualified key
        packs against a bare-name record; later records never carry bare names) counts
        this module's class once, from the qualified bucket, never both."""
        history = [{'failures': 0, 'errors': 0, 'per_module_fixture': {},
                    'per_module': {'test_suite_timing_harness._Cheap': 7.0, '_Cheap': 100.0}}]
        weights = _module_weights(['tests.test_suite_timing_harness'], history)

        self.assertEqual(weights['tests.test_suite_timing_harness'], 7.0)

    def test_module_weights_still_read_a_bare_name_record(self):
        """The committed history holds ~300 bare-name records; the first run after the key
        change packs its shards from one of them and must not read every module as new."""
        history = [{'failures': 0, 'errors': 0, 'per_module_fixture': {},
                    'per_module': {'_Cheap': 7.0}}]
        weights = _module_weights(['tests.test_suite_timing_harness'], history)

        self.assertEqual(weights['tests.test_suite_timing_harness'], 7.0)

    def test_a_failed_run_never_supplies_the_weights(self):
        """Same rule the baseline already follows: a run that failed may have died early,
        so its per-module numbers describe a partial suite."""
        history = [
            {'failures': 0, 'errors': 0, 'per_module': {'X': 5.0}, 'per_module_fixture': {}},
            {'failures': 3, 'errors': 0, 'per_module': {'X': 999.0}, 'per_module_fixture': {}},
        ]
        weights = _module_weights(['tests.test_suite_timing_harness'], history)

        self.assertLess(max(weights.values()), 999.0)


class BaselineSegmentationTests(unittest.TestCase):
    """A parallel wall clock and a serial one measure different things (dev/changelog/583).

    Mixing them into one rolling median describes neither, so `jobs` segments the history
    exactly the way `tier` already did.
    """

    def _rec(self, **over):
        r = {'tier': '0-2', 'failures': 0, 'errors': 0, 'total_wall': 100.0}
        r.update(over)
        return r

    def test_a_serial_run_is_not_compared_against_shard_history(self):
        history = [self._rec(jobs=3) for _ in range(5)]

        self.assertEqual(_passing_same_tier(history, '0-2', 1), [])

    def test_a_sharded_run_is_not_compared_against_serial_history(self):
        history = [self._rec(jobs=1) for _ in range(5)]

        self.assertEqual(_passing_same_tier(history, '0-2', 3), [])

    def test_a_reverse_split_run_does_not_drag_the_forward_baseline(self):
        """--reverse-shards is deliberately worse-balanced (232.6s against 217.9s forward),
        so it is a correctness check, not a performance measurement. Letting its records
        into the forward median would raise the bar the wrong way and mask a regression."""
        history = [self._rec(jobs=3, shard_order='reverse') for _ in range(5)]

        self.assertEqual(_passing_same_tier(history, '0-2', 3), [])

    def test_a_reverse_run_is_compared_against_other_reverse_runs(self):
        history = [self._rec(jobs=3, shard_order='reverse') for _ in range(5)]

        self.assertEqual(len(_passing_same_tier(history, '0-2', 3, 'reverse')), 5)

    def test_another_boxs_runs_are_not_this_boxs_baseline(self):
        """The history is committed and every dev box appends to it; one box ran the suite in
        785 s where another took 1570 s at 4 shards (dev/changelog/2037)."""
        here = platform.node()
        history = ([self._rec(jobs=4, host=here + '-other') for _ in range(5)]
                   + [self._rec(jobs=4, host=here) for _ in range(2)])

        self.assertEqual(len(_passing_same_tier(history, '0-2', 4)), 2)

    def test_a_record_written_before_sharding_existed_reads_as_serial(self):
        """The 300 committed records carry no `jobs` key and were all single-process, so
        they must stay comparable with a `-j 1` run rather than being discarded."""
        history = [self._rec() for _ in range(5)]

        self.assertEqual(len(_passing_same_tier(history, '0-2', 1)), 5)

    def test_the_status_line_names_the_shard_count_and_the_charged_time(self):
        """A parallel line must say it is parallel. total_wall alone does not distinguish
        "the suite got 1.8x faster" from "the suite got 1.8x smaller", and total_charged is
        the figure that shows the tests were all still run (and, read against the same -j,
        how much of the stretch is contention)."""
        record = {'tier': '0-2', 'jobs': 3, 'total_wall': 205.0, 'total_charged': 350.0,
                  'test_count': 2564, 'per_module': {'A': 60.0}, 'per_module_fixture': {}}
        prior = [{'tier': '0-2', 'jobs': 3, 'total_wall': 205.0, 'failures': 0,
                  'errors': 0, 'per_module': {'A': 60.0}}] * 5

        line = _status_line(record, prior)

        self.assertIn('3 shards', line)
        self.assertIn('350.0s charged', line)

    def test_a_serial_line_says_nothing_about_shards(self):
        record = {'tier': '0-2', 'jobs': 1, 'total_wall': 386.0, 'total_charged': 350.0,
                  'test_count': 2564, 'per_module': {'A': 60.0}, 'per_module_fixture': {}}
        prior = [{'tier': '0-2', 'total_wall': 386.0, 'failures': 0, 'errors': 0,
                  'per_module': {'A': 60.0}}] * 5

        self.assertNotIn('shards', _status_line(record, prior))


def _synthetic_failures():
    """A failing case and an erroring case, declared inside a function on purpose.

    A module-level TestCase that fails is collected by the real suite and turns it red, so
    these exist only for the duration of the test that asks for them.
    """
    class _Fails(unittest.TestCase):
        def test_boom(self):
            self.fail('deliberate')

    class _Errors(unittest.TestCase):
        def test_raises(self):
            raise RuntimeError('deliberate')

    return _Fails, _Errors


def _broken_fixture():
    class _BadSetup(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            raise RuntimeError('deliberate')

        def test_never_runs(self):
            pass

    return _BadSetup


class FailedIdTests(unittest.TestCase):
    """A red run must name its failures - dev/changelog/717.

    The history record carried only counts (`failures: 1`), so once the rerun came back
    green the identity of the failure was gone permanently and the only move left was to
    re-run the suite and guess.
    """

    def test_both_a_failure_and_an_error_are_named(self):
        fails, errors = _synthetic_failures()
        result, _ = _run(fails, errors, _Cheap)

        ids = _failed_ids(result)

        self.assertEqual(len(ids), 2, ids)
        self.assertTrue(any(i.endswith('.test_boom') for i in ids), ids)
        self.assertTrue(any(i.endswith('.test_raises') for i in ids), ids)

    def test_a_green_run_names_nothing(self):
        result, _ = _run(_Cheap, _Expensive)

        self.assertEqual(_failed_ids(result), [])

    def test_a_broken_setupclass_is_named_by_its_fixture(self):
        """A setUpClass explosion arrives as a _ErrorHolder rather than a test, and it is
        the single most useful thing to name: none of the class's tests ran at all."""
        result, _ = _run(_broken_fixture())

        ids = _failed_ids(result)

        self.assertEqual(len(ids), 1, ids)
        self.assertIn('setUpClass', ids[0])

    def test_the_ids_are_deduplicated_and_ordered(self):
        """They are merged across shards, so a stable order is what makes two records
        comparable at all."""
        class _Test:
            def __init__(self, tid):
                self._tid = tid

            def id(self):
                return self._tid

        result = mock.Mock(failures=[(_Test('b'), ''), (_Test('a'), '')],
                           errors=[(_Test('a'), '')])

        self.assertEqual(_failed_ids(result), ['a', 'b'])


class HistorySafeIdTests(unittest.TestCase):
    """What reaches tests/timing_history.jsonl is bounded - dev/docs/BUGS.md 2026-09-13.

    That file is committed and published, so a failing subTest's parameter suffix is
    published text. `dev/changelog/881` scrubbed one such leak by hand and deliberately left
    the write path alone, trusting the scanner as the control; thirteen days later the same
    test parametrized on the same `blocked_by` value put a personal name back in.
    """

    def test_a_subtest_suffix_is_dropped(self):
        # The dev/tasks/ name below is sample subTest text, not a citation - the whole
        # point of the test is that it must NOT reach timing_history.jsonl.
        leaked = ('tests.test_worklog.WorklogFrontMatterTests.test_blocked_by_resolves '
                  '(file=\'dev/tasks/TASKS-x-do-next.md\', dep="{\'somebody\': \'a note\'}")')  # task-ref-ok: sample text

        self.assertEqual(
            _history_safe_ids([leaked]),
            ['tests.test_worklog.WorklogFrontMatterTests.test_blocked_by_resolves'])

    def test_a_multiline_suffix_is_dropped_too(self):
        """A subTest parametrized on a multi-line value is still one id, and a regex that
        stops at the first newline would leave the rest of it in the file."""
        self.assertEqual(
            _history_safe_ids(['tests.test_x.FooTests.test_y (msg=\'one\ntwo\')']),
            ['tests.test_x.FooTests.test_y'])

    def test_a_fixture_id_keeps_its_class(self):
        """`setUpClass (tests.test_x.FooTests)` is an _ErrorHolder id, not a subTest - the
        parenthesis names the class, which is the only useful half."""
        self.assertEqual(_history_safe_ids(['setUpClass (tests.test_x.FooTests)']),
                         ['setUpClass (tests.test_x.FooTests)'])

    def test_a_plain_id_is_untouched(self):
        self.assertEqual(_history_safe_ids(['tests.test_x.FooTests.test_y']),
                         ['tests.test_x.FooTests.test_y'])

    def test_truncation_collapses_subtests_of_one_test_into_one_id(self):
        """Otherwise a test parametrized 40 ways spends the whole MAX_FAILED_IDS budget
        saying the same thing, and order still has to be stable across shards."""
        ids = _history_safe_ids([
            'tests.test_x.FooTests.test_y (case=1)',
            'tests.test_x.FooTests.test_y (case=2)',
            'tests.test_x.FooTests.test_z',
        ])

        self.assertEqual(ids, ['tests.test_x.FooTests.test_y', 'tests.test_x.FooTests.test_z'])

    def test_the_committed_history_carries_no_suffix_today(self):
        """The file itself, not just the function - the leak that prompted this was already
        committed, so a green function with a dirty file would still block a publish."""
        path = os.path.join(timing._REPO, 'tests', 'timing_history.jsonl')
        with open(path, encoding='utf-8') as fh:
            for lineno, line in enumerate(fh, 1):
                ids = json.loads(line).get('failed_ids') or []
                self.assertEqual(_history_safe_ids(ids), ids,
                                 'timing_history.jsonl:%d carries a subTest suffix' % lineno)


class LogCaptureTests(unittest.TestCase):
    """Worker output survives the run - dev/changelog/717.

    run_tests.sh streamed each shard to the terminal and kept nothing, so a failure that
    scrolled past was unrecoverable.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='timing_logs_')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(timing, 'LOG_ROOT', self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_run_directory_is_created(self):
        path = _prepare_log_dir()

        self.assertIsNotNone(path)
        self.assertTrue(os.path.isdir(path))

    def test_two_runs_in_the_same_second_do_not_share_a_directory(self):
        """The directory name is a timestamp to one second; two runs colliding would have
        the second overwrite the first shard log, which is the artifact being kept."""
        first = _prepare_log_dir()
        second = _prepare_log_dir()

        self.assertNotEqual(first, second)

    def test_older_runs_are_pruned_but_more_than_one_is_kept(self):
        """Keeping only the current run would defeat the point: the case this exists for is
        a red run followed immediately by a green rerun."""
        for i in range(MAX_LOG_RUNS + 5):
            os.makedirs(os.path.join(self.tmp, f'20260101-0000{i:02d}'))

        _prepare_log_dir()

        self.assertEqual(len(os.listdir(self.tmp)), MAX_LOG_RUNS)

    def test_a_directory_that_cannot_be_made_turns_capture_off_rather_than_failing(self):
        """Capture is best-effort: it must never change the run's result."""
        with mock.patch.object(timing.os, 'makedirs', side_effect=OSError('nope')):
            self.assertIsNone(_prepare_log_dir())

        self.assertIsNone(_open_log(None, 'shard0.log'))

    def test_pump_writes_every_line_to_both_the_terminal_and_the_log(self):
        path = os.path.join(self.tmp, 'shard0.log')
        lines = ['test_one ... ok\n', 'test_two ... FAIL\n']
        live = io.StringIO()

        with mock.patch.object(timing.sys, 'stderr', live):
            _pump(io.StringIO(''.join(lines)), 0, threading.Lock(), open(path, 'w'))

        with open(path) as fh:
            captured = fh.read()
        self.assertEqual(captured, ''.join(lines))
        self.assertIn('[0] test_two ... FAIL', live.getvalue())

    def test_pump_survives_a_log_file_that_cannot_be_written(self):
        live = io.StringIO()
        broken = mock.Mock()
        broken.write.side_effect = OSError('disk full')

        with mock.patch.object(timing.sys, 'stderr', live):
            _pump(io.StringIO('test_one ... ok\n'), 1, threading.Lock(), broken)

        self.assertIn('[1] test_one ... ok', live.getvalue())

    def test_the_tee_writes_to_both_and_a_broken_capture_cannot_propagate(self):
        """The -j 1 path has no worker pipe, so it captures through this instead."""
        live = io.StringIO()
        broken = mock.Mock()
        broken.write.side_effect = OSError('disk full')
        broken.flush.side_effect = OSError('disk full')

        tee = _Tee(live, broken)
        tee.write('hello')
        tee.flush()

        self.assertEqual(live.getvalue(), 'hello')

        good = io.StringIO()
        _Tee(live, good).write(' world')
        self.assertEqual(good.getvalue(), ' world')
        self.assertEqual(live.getvalue(), 'hello world')


_SHARD_MODULE = '''
import unittest


class SyntheticShardTests(unittest.TestCase):

    def test_passes(self):
        pass

    def test_boom(self):
        self.fail('deliberate')
'''


class ShardedRunCarriesTheEvidenceTests(unittest.TestCase):
    """End to end over a real worker process - dev/changelog/717.

    The unit tests above cover the pieces; this one proves the parent actually merges what a
    worker reports and that the worker's output lands on disk, which is the whole path that
    used to drop the evidence. One shard, one synthetic module, no app import.
    """

    def test_a_failing_shard_reports_its_ids_and_leaves_a_log_behind(self):
        tmp = tempfile.mkdtemp(prefix='timing_shard_')
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, 'synthetic_shard_mod.py'), 'w') as fh:
            fh.write(_SHARD_MODULE)
        log_dir = os.path.join(tmp, 'logs')
        os.makedirs(log_dir)

        # The worker is a child process started from the repo root, so the synthetic module
        # reaches it the only way it can: on the inherited PYTHONPATH.
        env_patch = mock.patch.dict(
            os.environ, {'PYTHONPATH': tmp + os.pathsep + os.environ.get('PYTHONPATH', '')})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        with mock.patch.object(timing.sys, 'stderr', io.StringIO()):
            merged = timing._run_sharded([['synthetic_shard_mod']], log_dir)

        self.assertFalse(merged['successful'])
        self.assertEqual(merged['failures'], 1)
        self.assertEqual(
            merged['failed_ids'], ['synthetic_shard_mod.SyntheticShardTests.test_boom'])

        with open(os.path.join(log_dir, 'shard0.log')) as fh:
            captured = fh.read()
        self.assertIn('test_boom', captured)
        self.assertIn('deliberate', captured)


_MAP_MODULE = '''
import os
import unittest

from tests.support import timing

REPO = timing._REPO


class Reads(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(REPO, 'run_tests.sh')) as fh:
            fh.read(10)

    def test_reads_ranks_and_lists(self):
        with open(os.path.join(REPO, 'README.md')) as fh:
            fh.read(10)
        self.assertEqual(timing._median([1, 2, 3]), 2)
        os.listdir(os.path.join(REPO, 'sim'))
'''


class MappedRunTests(unittest.TestCase):
    """`--map` end to end over a real worker: what a module read reaches the map, the
    setUpClass half included (tests/support/testmap.py, dev/changelog/1780)."""

    def test_a_mapped_shard_reports_what_each_module_read(self):
        tmp = tempfile.mkdtemp(prefix='timing_map_')
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, 'synthetic_map_mod.py'), 'w') as fh:
            fh.write(_MAP_MODULE)
        env_patch = mock.patch.dict(
            os.environ, {'PYTHONPATH': tmp + os.pathsep + os.environ.get('PYTHONPATH', '')})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        with mock.patch.object(timing.sys, 'stderr', io.StringIO()):
            merged = timing._run_sharded([['synthetic_map_mod']], None, mapping=True)
        self.assertTrue(merged['successful'])
        entry = merged['map']['synthetic_map_mod']
        self.assertIn('run_tests.sh', entry['opened'])      # opened in setUpClass
        self.assertIn('README.md', entry['opened'])         # opened in a test
        self.assertIn('_median', entry['code']['tests/support/timing.py'])  # a function it ran
        self.assertIn('sim', entry['dirs'])
        self.assertFalse([f for f in list(entry['opened']) + list(entry['code'])
                          if f.endswith('.pyc') or '__pycache__' in f])

    def test_the_written_map_keeps_tracked_files_only_and_says_when_and_where(self):
        tmp = tempfile.mkdtemp(prefix='timing_map_')
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, 'out', 'test-map.json')
        merged = {'map': {
            'tests.test_b': {'opened': ['README.md'], 'dirs': ['app'],
                             'code': {'app/x.py': ['f', 'C.m'], 'dvr/untracked.py': ['g']}},
            'tests.test_a': {'opened': [], 'dirs': [], 'code': {'app/x.py': ['f']}}}}
        record = {'ts_utc': '2026-11-27T08:00:00+00:00', 'git_commit': 'abc1234',
                  'git_dirty': False, 'test_count': 3, 'failures': 1, 'errors': 0}
        with mock.patch.object(timing, '_tracked_files', return_value={'README.md', 'app/x.py'}):
            tail = timing._write_map(path, merged, record)
        self.assertIn('test map of 2 modules written to', tail)
        with open(path) as fh:
            data = json.load(fh)
        self.assertEqual((data['version'], data['built_utc'], data['red']),
                         (timing.MAP_VERSION, record['ts_utc'], True))
        # Bit 0 is tests.test_a, bit 1 tests.test_b: the sorted module list.
        self.assertEqual(data['modules'], ['tests.test_a', 'tests.test_b'])
        self.assertEqual(data['files'], {
            'README.md': {'any': '2', 'open': '2', 'fn': {}},
            'app/x.py': {'any': '3', 'open': '0', 'fn': {'C.m': '2', 'f': '3'}}})
        self.assertEqual(data['dirs'], {'app': '2'})


class TestMapRecorderTests(unittest.TestCase):
    """The audit half of the recorder, driven directly."""

    def setUp(self):
        from tests.support.testmap import ModuleMap
        self.m = ModuleMap(timing._REPO)
        self.m.current = 'tests.test_x'
        self.m.files['tests.test_x'] = set()
        self.m.code['tests.test_x'] = {}
        self.m.dirs['tests.test_x'] = set()

    def audit(self, event, *args):
        self.m._on_audit(event, args)

    def test_opens_inside_the_repo_are_kept_and_outside_dropped(self):
        self.audit('open', os.path.join(timing._REPO, 'README.md'), 'r', 0)
        self.audit('open', '/etc/hostname', 'r', 0)
        self.audit('open', os.path.join(timing._REPO, 'node_modules', 'x.js'), 'r', 0)
        self.audit('open', 7, 'r', 0)
        self.assertEqual(self.m.files['tests.test_x'], {'README.md'})

    def test_a_git_ls_files_covers_the_whole_tree(self):
        self.audit('subprocess.Popen', 'git', ['git', 'ls-files', '-z'], timing._REPO, None)
        self.assertEqual(self.m.dirs['tests.test_x'], {'**'})

    def test_a_repo_file_in_a_childs_argv_counts_as_opened(self):
        """node reads a jsdom driver itself, where no hook of ours can see it."""
        self.audit('subprocess.Popen', 'node',
                   ['node', 'tests/support/guide_live.mjs', '/tmp/x'], timing._REPO, None)
        self.assertEqual(self.m.files['tests.test_x'], {'tests/support/guide_live.mjs'})

    def test_a_recursive_glob_covers_the_folder_below(self):
        self.audit('glob.glob', os.path.join(timing._REPO, 'app', '**', '*.py'), True)
        self.audit('glob.glob', os.path.join(timing._REPO, 'static', '*.css'), False)
        self.assertEqual(self.m.dirs['tests.test_x'], {'app/**', 'static'})

    def test_the_import_systems_own_folder_listing_is_not_the_modules(self):
        """dev/changelog/2211: importlib's finder re-lists a package folder after anything
        wrote to it, and that listing of tests/ was credited to 30 modules that list nothing,
        all owed by every changed test module. The hook sees it as os.listdir called from
        `_fill_cache` in importlib's own file."""
        scope = {'hook': self.m._on_audit, 'path': os.path.join(timing._REPO, 'tests')}
        exec(compile('def _fill_cache():\n    hook("os.listdir", (path,))\n_fill_cache()\n',
                     '<frozen importlib._bootstrap_external>', 'exec'), scope)
        self.assertEqual(self.m.dirs['tests.test_x'], set())
        self.audit('os.listdir', os.path.join(timing._REPO, 'tests'))
        self.assertEqual(self.m.dirs['tests.test_x'], {'tests'}, 'a test listing it still counts')

    def test_nothing_is_recorded_outside_a_module_window(self):
        self.m.current = None
        self.audit('open', os.path.join(timing._REPO, 'README.md'), 'r', 0)
        self.assertEqual(self.m.files['tests.test_x'], set())


class SelectedRunTests(unittest.TestCase):
    """`--select` (dev/changelog/1780, 1907): a red first part stops the run, a selection
    over its time budget runs the head of its list and counts what it left out, only `all`
    runs the whole suite, and a selected run never touches the whole suite's history."""

    MODULES = ['tests.test_a', 'tests.test_b', 'tests.test_c', 'tests.test_d', 'tests.test_e']

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='timing_select_')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.full = os.path.join(self.tmp, 'timing_history.jsonl')
        self.selected = os.path.join(self.tmp, 'selected.jsonl')
        self.runs = []
        self.red = set()
        self.weights = {}
        for target, value in (
                ('HISTORY_PATH', self.full), ('SELECTED_HISTORY_PATH', self.selected),
                ('_discover_modules', lambda: list(self.MODULES)),
                ('_module_weights', lambda mods, hist: {m: self.weights.get(m, 1.0)
                                                        for m in mods}),
                ('_git_info', lambda: ('abc1234', True)),
                ('_run_sharded', self._fake_run),
                ('_run_full', self._fake_full)):
            p = mock.patch.object(timing, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(timing.sys, 'stderr', io.StringIO())
        self.err = p.start()
        self.addCleanup(p.stop)
        self.full_runs = 0

    def _fake_run(self, shards, log_dir=None, mapping=False, tag=''):
        mods = sorted(m for s in shards for m in s)
        self.runs.append(mods)
        bad = sorted(self.red & set(mods))
        return {'test_count': len(mods), 'skipped': 0, 'failures': len(bad), 'errors': 0,
                'per_module': {f'{m.rsplit(".", 1)[-1]}.T': 0.1 for m in mods},
                'fixtures': {}, 'total_wall': 1.0, 'map': None,
                'failed_ids': [f'{m}.T.test_x' for m in bad], 'successful': not bad}

    def _fake_full(self, args, jobs, log_dir):
        self.full_runs += 1
        return 0

    def measured(self, jobs=4):
        """A green whole-suite record: without one a budget has nothing to estimate from."""
        timing._append_history({'ts_utc': '2026-12-01T00:00:00+00:00', 'failures': 0,
                                'errors': 0, 'jobs': jobs, 'per_module': {}}, self.full)

    def run_select(self, spec):
        path = os.path.join(self.tmp, 'select.json')
        with open(path, 'w') as fh:
            json.dump(spec, fh)
        args = timing._parse_args(['--select', path])
        return timing._run_selected(args, 4, None)

    def test_the_first_part_runs_before_the_rest(self):
        code = self.run_select({'first': ['tests.test_a'], 'modules': ['tests.test_a',
                                                                        'tests.test_b']})
        self.assertEqual(code, 0)
        self.assertEqual(self.runs, [['tests.test_a'], ['tests.test_b']])
        rec = timing._load_history(self.selected)[-1]
        self.assertEqual((rec['tier'], rec['modules'], rec['test_count']), ('selected', 2, 2))
        self.assertFalse(os.path.exists(self.full), 'a selected run wrote the suite history')
        self.assertIn('[SUITE-TIMING] INFO selected run: 2 tests from 2 of 5 modules',
                      self.err.getvalue())

    def test_a_red_first_part_ends_the_run_and_says_so(self):
        self.red = {'tests.test_a'}
        code = self.run_select({'first': ['tests.test_a'], 'modules': ['tests.test_a',
                                                                        'tests.test_b']})
        self.assertEqual(code, 1)
        self.assertEqual(self.runs, [['tests.test_a']])
        out = self.err.getvalue()
        self.assertIn('[SUITE-TIMING] FAILED tests.test_a.T.test_x', out)
        self.assertIn('were red, so the rest did not run', out)
        self.assertEqual(timing._load_history(self.selected)[-1]['failures'], 1)

    def test_the_last_red_run_on_this_commit_goes_first(self):
        timing._append_history({'ts_utc': '2026-11-27T01:00:00+00:00', 'git_commit': 'abc1234',
                                'failures': 1, 'errors': 0,
                                'failed_ids': ['tests.test_c.T.test_y']}, self.selected)
        self.run_select({'modules': ['tests.test_b']})
        self.assertEqual(self.runs, [['tests.test_c'], ['tests.test_b']])

    def test_a_red_run_on_another_commit_is_someone_elses(self):
        timing._append_history({'ts_utc': '2026-11-27T01:00:00+00:00', 'git_commit': 'fff0000',
                                'failures': 1, 'errors': 0,
                                'failed_ids': ['tests.test_c.T.test_y']}, self.full)
        self.run_select({'modules': ['tests.test_b']})
        self.assertEqual(self.runs, [['tests.test_b']])

    def test_most_of_the_suite_is_still_a_selection(self):
        """No share of the suite turns a selection into the whole suite (dev/changelog/1907)."""
        self.run_select({'first': [], 'modules': self.MODULES})
        self.assertEqual((self.full_runs, self.runs), (0, [sorted(self.MODULES)]))
        self.assertFalse(os.path.exists(self.full))

    def test_with_no_green_whole_run_the_budget_is_not_applied_and_the_run_says_so(self):
        """Every weight is then a guess of 1.0, and a cut made from guesses would be a cut
        nobody could explain."""
        self.weights = {m: 9000.0 for m in self.MODULES}
        self.run_select({'modules': self.MODULES, 'budget_s': 250})
        self.assertEqual(self.runs, [sorted(self.MODULES)])
        note = 'the time budget was not applied and every selected module ran'
        out = self.err.getvalue()
        self.assertIn('[TEST-SELECT] INFO no green run of the whole suite is recorded', out)
        self.assertIn(note, [ln for ln in out.splitlines()
                             if ln.startswith('[SUITE-TIMING] INFO selected')][-1])

    def test_a_budget_never_leaves_a_run_with_nothing_in_it(self):
        self.measured()
        self.weights = {m: 4000.0 for m in self.MODULES}
        code = self.run_select({'modules': ['tests.test_c', 'tests.test_a'], 'budget_s': 250})
        self.assertEqual((code, self.runs), (0, [['tests.test_c']]))
        self.assertIn('1 more module(s) read what changed', self.err.getvalue())

    def test_the_estimate_divides_by_the_shards_of_the_record_the_weights_came_from(self):
        self.measured(jobs=2)
        self.weights = {m: 400.0 for m in self.MODULES}   # 200 s of wall each at 2 shards
        self.run_select({'modules': self.MODULES, 'budget_s': 450})
        self.assertEqual(self.runs, [['tests.test_a', 'tests.test_b']])

    def test_a_selection_over_its_budget_runs_the_head_of_the_list_and_counts_the_rest(self):
        # 400 s of module time each on 4 shards is 100 s of wall apiece.
        self.measured()
        self.weights = {m: 400.0 for m in self.MODULES}
        log_dir = os.path.join(self.tmp, 'logs')
        os.makedirs(log_dir)
        path = os.path.join(self.tmp, 'select.json')
        with open(path, 'w') as fh:
            json.dump({'modules': ['tests.test_d', 'tests.test_b', 'tests.test_e',
                                   'tests.test_a', 'tests.test_c'], 'budget_s': 250,
                       'covered_by': 'the nightly'}, fh)
        code = timing._run_selected(timing._parse_args(['--select', path]), 4, log_dir)
        self.assertEqual(code, 0)
        self.assertEqual(self.runs, [['tests.test_b', 'tests.test_d']], 'not the first two given')
        out = self.err.getvalue()
        note = '3 more module(s) read what changed and were left to the nightly: '
        self.assertIn('[TEST-SELECT] INFO ' + note, out)
        status = [ln for ln in out.splitlines() if ln.startswith('[SUITE-TIMING] INFO selected')]
        self.assertIn(note, status[-1], 'a reused line must still say what was left out')
        self.assertIn('2 of 5 modules', status[-1])
        with open(os.path.join(log_dir, timing.LEFT_OUT_NAME)) as fh:
            self.assertEqual(fh.read().split(), ['tests.test_e', 'tests.test_a', 'tests.test_c'])
        rec = timing._load_history(self.selected)[-1]
        self.assertEqual((rec['modules'], rec['left_out'], rec['budget_s']), (2, 3, 250.0))
        self.assertEqual(self.full_runs, 0)

    def test_the_first_part_always_runs_and_counts_against_the_budget(self):
        self.measured()
        self.weights = {m: 400.0 for m in self.MODULES}
        self.run_select({'first': ['tests.test_e', 'tests.test_d', 'tests.test_c'],
                         'modules': ['tests.test_a', 'tests.test_b'], 'budget_s': 250})
        self.assertEqual(self.runs, [['tests.test_c', 'tests.test_d', 'tests.test_e']])
        self.assertIn('2 more module(s) read what changed and were left to the next run of '
                      'the whole suite', self.err.getvalue())

    def test_a_red_first_part_under_a_budget_still_ends_the_run(self):
        self.measured()
        self.weights = {m: 400.0 for m in self.MODULES}
        self.red = {'tests.test_e'}
        code = self.run_select({'first': ['tests.test_e'], 'modules': self.MODULES,
                                'budget_s': 250})
        self.assertEqual((code, self.runs), (1, [['tests.test_e']]))
        self.assertNotIn('[TEST-SELECT]', self.err.getvalue())

    def test_a_last_red_module_the_selection_also_names_runs_once(self):
        timing._append_history({'ts_utc': '2026-12-02T00:00:00+00:00', 'git_commit': 'abc1234',
                                'failures': 1, 'errors': 0,
                                'failed_ids': ['tests.test_c.T.test_y']}, self.selected)
        self.run_select({'modules': ['tests.test_b', 'tests.test_c']})
        self.assertEqual(self.runs, [['tests.test_c'], ['tests.test_b']])

    def test_a_cheap_tree_scan_runs_in_the_first_part(self):
        """The commonest red close-out from 2026-11-28 to 12-06 (15 of 37) was a whole-tree
        invariant the change broke, a few seconds of work found minutes in (dev/changelog/1909)."""
        self.measured()
        self.weights = {'tests.test_a': 2.0, 'tests.test_b': 300.0, 'tests.test_c': 5.0}
        self.run_select({'modules': ['tests.test_a', 'tests.test_b', 'tests.test_c'],
                         'scans': ['tests.test_c']})
        self.assertEqual(self.runs, [['tests.test_c'], ['tests.test_a', 'tests.test_b']])
        self.assertIn('first: 1 module(s) (1 cheap that list a changed folder)',
                      self.err.getvalue())

    def test_a_red_tree_scan_ends_the_run_before_the_rest(self):
        self.measured()
        self.weights = {'tests.test_a': 2.0, 'tests.test_b': 300.0, 'tests.test_c': 5.0}
        self.red = {'tests.test_c'}
        code = self.run_select({'modules': ['tests.test_a', 'tests.test_b', 'tests.test_c'],
                                'scans': ['tests.test_c']})
        self.assertEqual((code, self.runs), (1, [['tests.test_c']]))
        self.assertIn('were red, so the rest did not run', self.err.getvalue())

    def test_a_heavy_tree_scan_stays_with_the_rest(self):
        self.measured()
        heavy = timing.SCAN_FIRST_MAX_S + 1
        self.weights = {'tests.test_a': 2.0, 'tests.test_c': heavy}
        self.run_select({'modules': ['tests.test_a', 'tests.test_c'], 'scans': ['tests.test_c']})
        self.assertEqual(self.runs, [['tests.test_a', 'tests.test_c']])

    def test_with_no_green_whole_run_no_scan_is_called_cheap(self):
        """Unmeasured, every weight is the same guess of 1.0."""
        self.run_select({'modules': ['tests.test_a', 'tests.test_c'], 'scans': ['tests.test_c']})
        self.assertEqual(self.runs, [['tests.test_a', 'tests.test_c']])

    def test_a_scan_the_selection_does_not_owe_is_not_run(self):
        self.measured()
        self.run_select({'modules': ['tests.test_a'], 'scans': ['tests.test_c']})
        self.assertEqual(self.runs, [['tests.test_a']])

    def test_a_selection_inside_its_budget_leaves_nothing_out_and_says_nothing(self):
        self.measured()
        self.run_select({'modules': self.MODULES, 'budget_s': 480})
        self.assertEqual(self.runs, [sorted(self.MODULES)])
        self.assertNotIn('left to', self.err.getvalue())
        self.assertNotIn('left_out', timing._load_history(self.selected)[-1])

    def test_a_spec_with_no_budget_runs_everything_it_names(self):
        self.weights = {m: 9000.0 for m in self.MODULES}
        self.run_select({'modules': self.MODULES})
        self.assertEqual(self.runs, [sorted(self.MODULES)])

    def test_weights_come_from_the_newer_of_the_two_whole_suite_histories(self):
        """Tasks run selections, so the committed history alone goes stale; the spec names
        the nightly's."""
        nightly = os.path.join(self.tmp, 'nightly.jsonl')
        green = {'failures': 0, 'errors': 0, 'per_module': {}}
        timing._append_history(dict(green, ts_utc='2026-12-01T00:00:00+00:00'), self.full)
        timing._append_history(dict(green, ts_utc='2026-12-05T00:00:00+00:00'), nightly)
        timing._append_history(dict(green, ts_utc='2026-12-06T00:00:00+00:00', failures=1),
                               nightly)
        args = timing._parse_args(['--select', 'x'])
        spec = {'weights_from': nightly}
        self.assertEqual(timing._selection_history(args, spec)[0]['ts_utc'],
                         '2026-12-05T00:00:00+00:00')
        timing._append_history(dict(green, ts_utc='2026-12-07T00:00:00+00:00'), self.full)
        self.assertEqual(timing._selection_history(args, spec)[-1]['ts_utc'],
                         '2026-12-07T00:00:00+00:00')
        self.assertEqual(len(timing._selection_history(args, {'weights_from': ''})), 2)
        gone = {'weights_from': os.path.join(self.tmp, 'no', 'such.jsonl')}
        self.assertEqual(len(timing._selection_history(args, gone)), 2)
        self.assertEqual(len(timing._selection_history(args, {'weights_from': self.tmp})), 2,
                         'a history that cannot be read is as good as none')

    def test_this_boxs_whole_suite_history_beats_a_newer_one_from_another_box(self):
        """The nightly runs on one box. Its module times are seconds on that box, and a
        selection's budget read from them on a box twice as fast leaves out half of what fits
        (dev/changelog/2037)."""
        here = platform.node()
        nightly = os.path.join(self.tmp, 'nightly.jsonl')
        green = {'failures': 0, 'errors': 0, 'per_module': {}}
        timing._append_history(dict(green, ts_utc='2026-12-01T00:00:00+00:00', host=here),
                               self.full)
        timing._append_history(dict(green, ts_utc='2026-12-02T00:00:00+00:00',
                                    host=here + '-other'), self.full)
        timing._append_history(dict(green, ts_utc='2026-12-05T00:00:00+00:00',
                                    host=here + '-other'), nightly)
        args = timing._parse_args(['--select', 'x'])
        chosen = timing._selection_history(args, {'weights_from': nightly})
        self.assertEqual(timing._newest_green_full(chosen)['ts_utc'],
                         '2026-12-01T00:00:00+00:00')
        # With no record of this box's anywhere, another box's is still better than none.
        others = [dict(green, ts_utc='2026-12-03T00:00:00+00:00', host=here + '-other')]
        self.assertEqual(timing._newest_green_full(others)['ts_utc'],
                         '2026-12-03T00:00:00+00:00')

    def test_all_runs_the_first_part_then_the_whole_suite(self):
        self.run_select({'all': True, 'first': ['tests.test_e']})
        self.assertEqual(self.runs, [['tests.test_e']])
        self.assertEqual(self.full_runs, 1)

    def test_a_module_that_does_not_exist_is_refused(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_select({'modules': ['tests.test_nope']})
        self.assertIn('do not exist', str(cm.exception))

    def test_a_bare_module_list_is_still_refused(self):
        with self.assertRaises(SystemExit) as cm:
            timing.main(['tests.test_a'])
        self.assertIn('takes no module arguments', str(cm.exception))

    # --- a follow-up: `proven` modules are not run again (dev/changelog/1908) ---

    def report(self, spec):
        path = os.path.join(self.tmp, 'modules.json')
        code = self.run_select(dict(spec, report=path))
        with open(path) as fh:
            return code, json.load(fh)

    def test_a_proven_module_is_not_run_again_and_the_line_counts_it(self):
        code = self.run_select({'first': ['tests.test_a'],
                                'modules': ['tests.test_a', 'tests.test_b', 'tests.test_c'],
                                'proven': ['tests.test_a', 'tests.test_c']})
        self.assertEqual(code, 0)
        self.assertEqual(self.runs, [['tests.test_b']])
        self.assertIn('a follow-up: 2 more module(s) an earlier run proved green on unchanged '
                      'inputs were not run again', self.err.getvalue())
        rec = timing._load_history(self.selected)[-1]
        self.assertEqual((rec['tier'], rec['modules'], rec['proven']), ('selected', 1, 2))
        self.assertFalse(os.path.exists(self.full), 'a follow-up wrote the suite history')

    def test_the_budget_is_cut_before_the_proven_modules_come_out(self):
        """A proven module's room is not handed to one the budget left out: a follow-up covers
        what a fresh run would, no more."""
        self.measured()
        self.weights = {m: 400.0 for m in self.MODULES}
        self.run_select({'modules': ['tests.test_d', 'tests.test_b', 'tests.test_e',
                                     'tests.test_a'], 'budget_s': 250,
                         'proven': ['tests.test_d']})
        self.assertEqual(self.runs, [['tests.test_b']])
        out = self.err.getvalue()
        self.assertIn('2 more module(s) read what changed and were left to', out)
        self.assertIn('so the 2 most direct are the selection', out)
        self.assertEqual(timing._load_history(self.selected)[-1]['left_out'], 2)

    def test_a_module_the_last_red_run_named_runs_even_when_called_proven(self):
        timing._append_history({'ts_utc': '2026-11-27T01:00:00+00:00', 'git_commit': 'abc1234',
                                'failures': 1, 'errors': 0,
                                'failed_ids': ['tests.test_c.T.test_y']}, self.selected)
        self.run_select({'modules': ['tests.test_b', 'tests.test_c'],
                         'proven': ['tests.test_b', 'tests.test_c']})
        self.assertEqual(self.runs, [['tests.test_c']])

    def test_nothing_left_to_run_is_a_green_line_and_no_record(self):
        code, report = self.report({'modules': ['tests.test_a', 'tests.test_b'],
                                    'proven': ['tests.test_a', 'tests.test_b']})
        self.assertEqual((code, self.runs), (0, []))
        self.assertIn('[SUITE-TIMING] INFO selected run: 0 tests from 0 of 5 modules; a '
                      'follow-up: all 2 module(s)', self.err.getvalue())
        self.assertEqual(report['green'], [])
        self.assertFalse(os.path.exists(self.selected))

    def test_a_spec_that_names_nothing_at_all_is_still_refused(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_select({'modules': []})
        self.assertIn('named no modules', str(cm.exception))

    def test_the_whole_suite_ignores_proven(self):
        self.run_select({'all': True, 'modules': [], 'proven': ['tests.test_a']})
        self.assertEqual(self.full_runs, 1)

    def test_the_report_names_what_was_green_red_and_left_out(self):
        self.measured()
        self.weights = {m: 400.0 for m in self.MODULES}
        self.red = {'tests.test_b'}
        code, report = self.report({'modules': ['tests.test_d', 'tests.test_b', 'tests.test_e'],
                                    'budget_s': 250})
        self.assertEqual(code, 1)
        self.assertEqual(report, {'ran': ['tests.test_b', 'tests.test_d'],
                                  'green': ['tests.test_d'], 'red': ['tests.test_b'],
                                  'left': ['tests.test_e']})

    def test_a_red_first_part_reports_only_what_ran(self):
        self.red = {'tests.test_a'}
        code, report = self.report({'first': ['tests.test_a', 'tests.test_c'],
                                    'modules': ['tests.test_a', 'tests.test_c', 'tests.test_b']})
        self.assertEqual(code, 1)
        self.assertEqual((report['green'], report['red']), (['tests.test_c'], ['tests.test_a']))
        self.assertNotIn('tests.test_b', report['ran'])

    def test_a_failure_that_cannot_be_laid_at_a_module_that_ran_proves_nothing_green(self):
        """An import that failed is reported under unittest's own loader, not the module;
        a test class another module defines is reported under that module."""
        ran = ['tests.test_a', 'tests.test_b']
        timed = {'test_a.T': 0.1, 'test_b.T': 0.1}

        def verdicts(failed, successful=False):
            return timing._module_verdicts(ran, {'failed_ids': failed, 'per_module': timed,
                                                 'successful': successful})
        self.assertEqual(verdicts(['unittest.loader._FailedTest.test_b']), ([], []))
        self.assertEqual(verdicts([]), ([], []))
        self.assertEqual(verdicts(['tests.test_z.T.test_y']), ([], ['tests.test_z']))
        self.assertEqual(verdicts(['setUpClass (tests.test_b.T)']),
                         (['tests.test_a'], ['tests.test_b']))
        self.assertEqual(verdicts([], successful=True), (ran, []))

    def test_a_module_the_run_timed_no_test_of_is_not_green(self):
        merged = {'failed_ids': [], 'successful': True, 'per_module': {'test_a.T': 0.1}}
        self.assertEqual(timing._module_verdicts(['tests.test_a', 'tests.test_b'], merged),
                         (['tests.test_a'], []))


class SelectedAndMappedRecordsStayApartTests(unittest.TestCase):

    def test_shard_weights_come_from_a_whole_suite_record_only(self):
        # Real modules, since weights are read from each module's own class names. Both
        # must ship publicly: a dev-only module is absent from the public checkout, so its
        # weight falls back to 1.0 there and this test goes red only on the public CI.
        a, b = 'tests.test_suite_timing_harness', 'tests.test_static_invariants'
        whole = {'tier': '0-2', 'failures': 0, 'errors': 0,
                 'per_module': {
                     'test_suite_timing_harness.SelectedAndMappedRecordsStayApartTests': 10.0,
                     'test_static_invariants.TaskFileReferenceTests': 2.0}}
        selected = {'tier': 'selected', 'failures': 0, 'errors': 0,
                    'per_module': {'test_static_invariants.TaskFileReferenceTests': 30.0}}
        weights = timing._module_weights([a, b], [whole, selected])
        self.assertEqual((weights[a], weights[b]), (10.0, 2.0))

    def test_a_mapped_run_is_judged_only_against_mapped_runs(self):
        plain = {'tier': '0-2', 'jobs': 4, 'failures': 0, 'errors': 0}
        mapped = dict(plain, mapped=True)
        self.assertEqual(timing._passing_same_tier([plain, mapped], '0-2', 4), [plain])
        self.assertEqual(timing._passing_same_tier([plain, mapped], '0-2', 4, mapped=True),
                         [mapped])

    def test_a_new_history_file_starts_as_a_copy_of_the_committed_one(self):
        tmp = tempfile.mkdtemp(prefix='timing_hist_')
        self.addCleanup(shutil.rmtree, tmp, True)
        committed = os.path.join(tmp, 'committed.jsonl')
        with open(committed, 'w') as fh:
            fh.write('{"tier": "0-2"}\n')
        target = os.path.join(tmp, 'nightly', 'suite_history.jsonl')
        args = timing._parse_args(['--history', target])
        with mock.patch.object(timing, 'HISTORY_PATH', committed):
            self.assertEqual(timing._history_path(args), target)
        with open(target) as fh:
            self.assertEqual(fh.read(), '{"tier": "0-2"}\n')
        self.assertEqual(timing._history_path(timing._parse_args([])), timing.HISTORY_PATH)


if __name__ == '__main__':
    unittest.main(verbosity=2)
