"""make_test_app(): the one throwaway-app builder for DB-backed tests.

Every Tier 2 test uses this instead of hand-rolling Flask()+db.init_app so there is a
single, safe app-building path. Guarantees:
  * a fresh temp SQLite file per app (never the live dvr.db),
  * config overrides deep-merged on top of config.yaml via create_app(config_overrides=…),
  * config.yaml itself is sandboxed to a temp file for the app's whole lifetime, so a
    runtime load_config()/_load_config_file() call - direct, or via any route - reads
    _DEFAULTS plus this app's own temp paths, never the developer's real repo-root file
    (see the _CONFIG_PATH patch below),
  * the real APScheduler/jobstore/resume machinery skipped (start_scheduler=False),
  * output dirs (dvr, thumbnails, screenshots) and the log file redirected into a temp dir,
  * the ERROR+ alert-log handler stripped so tests don't spawn Alert rows or stack handlers
    across repeated make_test_app() calls,
  * app/'s process-global mutable state reset (see reset_module_globals) so the previous
    test module cannot decide this one's assertions,
  * background work stopped and drained before the test ends (see
    _teardown_background_work) so a live recording, channel-test run or scheduler job
    cannot spill its side effects into a later, unrelated test.

The schema is copied from a per-process template DB rather than rebuilt (see
`_template_db_path`), which is why this is ~130ms per app and not ~340ms. Pass
`fresh_schema=True` if a test is specifically about the from-scratch create_all path.

Usage (unittest):

    class MyTest(unittest.TestCase):
        def setUp(self):
            self.t = make_test_app()
        def tearDown(self):
            self.t.cleanup()

        def test_thing(self):
            resp = self.t.client.get('/')
            ...

The app_context is already pushed, so `Model.query` / `db.session` work directly in the
test body; `self.t.client` is a Flask test client.
"""
import atexit
import contextlib
import logging
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from app import create_app, db  # noqa: E402
from app import config as cfgmod  # noqa: E402
from app.config import _deep_merge  # noqa: E402
import yaml  # noqa: E402


# Captured at import time, before any test file gets a chance to monkeypatch _CONFIG_PATH -
# this is the one stable reference for "nobody has sandboxed config.yaml yet" that
# TestApp.__init__ below compares against. See its own comment for why.
_REAL_CONFIG_PATH = cfgmod._CONFIG_PATH

# The recording.* keys TestApp points into its temp dir, both for create_app() and in the
# sandboxed config.yaml a runtime load_config() reads.
_SANDBOXED_RECORDING_DIRS = ('dvr_output_dir', 'capture_log_dir', 'images_dir')


def sandbox_runtime_paths(root):
    """The output and backup dirs a runtime load_config() resolves, pointed under `root`
    and created there. The one spelling of "these paths stay out of the real /dvr and
    instance/config-backups", shared by TestApp's own sandbox and ConfigSandbox
    (dev/changelog/1130)."""
    paths = {
        'recording': {
            'dvr_output_dir': os.path.join(root, 'dvr'),
            # Capture stderr spools (dev/changelog/430): its default is app-root-relative,
            # so without this a test that reaches _launch_segment spools into the repo.
            'capture_log_dir': os.path.join(root, 'capture-logs'),
            'images_dir': os.path.join(root, 'images'),
        },
        'config_backup': {'backup_dir': os.path.join(root, 'config-backups')},
    }
    for d in paths['recording'].values():
        os.makedirs(d, exist_ok=True)
    return paths

# Schema template: built once per process, copied per test. See _template_db_path().
_template_lock = threading.Lock()
_template_dir = None
_template_path = None


def _template_db_path():
    """Path to a process-wide template DB carrying the finished schema, built on demand.

    db.create_all() emits 39 DDL statements across 20 tables and cost ~110ms of every
    single make_test_app() call - roughly a third of the suite's wall time, spent
    rebuilding a schema that is byte-identical every time. So build it once and let each
    test start from a copy (~0.5ms for a 200KB file).

    The template is produced by a real create_app() run (fresh_schema=True below), so it
    carries exactly what a from-scratch build produces - schema, the CURRENT_SCHEMA_VERSION
    user_version stamp, the pinned system health job, and the seeded default tags. Copying
    it in before create_app() therefore changes nothing a test can observe: create_all()
    finds every table present and emits no DDL, and run_migrations() finds the stamp already
    current and returns without running a step.

    Two consequences worth knowing before you touch this:
      * `is_fresh_db()` is False for a preseeded app, so the fresh-DB branch of
        run_migrations() no longer runs. A test that is *about* that branch must pass
        fresh_schema=True (tests/test_migrations_runner.py::FreshDbStampTests does).
      * The template must never be handed to a test directly - each test gets its own copy,
        or one test's writes would bleed into the next.

    **Snapshotted with VACUUM INTO, never shutil.copyfile.** The builder app is still live and
    the database is in WAL mode, so most of what it just wrote is in `dvr.db-wal` rather than
    in `dvr.db` - a plain file copy of the main file alone captured a 4KB stub with no schema
    and no seed rows in it. VACUUM INTO is SQLite's own "write a complete, consistent copy",
    it is what app/migrations.py already uses to snapshot before a migration, and it preserves
    the `user_version` stamp that run_migrations() reads. This copy used to work only by
    accident of ordering - WAL was not switched on until after the schema had been written -
    and stopped the moment that ordering changed (dev/changelog/423).
    """
    global _template_dir, _template_path
    with _template_lock:
        if _template_path is not None:
            return _template_path
        _template_dir = tempfile.mkdtemp(prefix='dvr_test_template_')
        path = os.path.join(_template_dir, 'schema.db')
        builder = TestApp(fresh_schema=True)
        try:
            _snapshot_db(builder, path)
        finally:
            builder.cleanup()
        _template_path = path
        atexit.register(shutil.rmtree, _template_dir, True)
        return _template_path


def _snapshot_db(source_app: 'TestApp', dest_path: str):
    """Write a complete copy of a live TestApp's database to dest_path.

    The session is released first so no read transaction is holding the WAL open, then
    VACUUM INTO does the copy - one statement, and the only correct way to duplicate a
    database with an active write-ahead log. See _template_db_path for why.
    """
    from sqlalchemy import text
    db.session.remove()
    with source_app.app.app_context():
        with db.engine.connect() as conn:
            conn.execute(text('VACUUM INTO :dest'), {'dest': dest_path})


def _strip_alert_handlers():
    """Remove the in-app ERROR+ alert log handler(s) from the root logger.

    _setup_logging() attaches one on every create_app() call; in a test process that
    would (a) write Alert rows into the temp DB on any logged error and (b) stack up
    across repeated make_test_app() calls. Neither is wanted, so pull them here.
    """
    root = logging.getLogger()
    for h in list(root.handlers):
        if type(h).__name__ == '_AlertHandler':
            root.removeHandler(h)


# Set only by deliberately_missing_config() below. Module-level rather than a TestApp
# argument because the state it describes is process-global (app.config._CONFIG_PATH) and
# is established before any TestApp exists.
_missing_config_is_deliberate = False


@contextlib.contextmanager
def deliberately_missing_config():
    """Declare that _CONFIG_PATH pointing at a nonexistent file is this test's fixture.

    A missing config.yaml is a real state the app has behavior for - it alerts on an
    established install and stays silent on a fresh one (dev/changelog/185) - so a test
    has to be able to build an app in it. Everything else that reaches TestApp with a
    missing _CONFIG_PATH is a patch some earlier test never restored, which TestApp
    refuses by name. Only this makes the difference between the two declarable, so the
    guard can stay strict.
    """
    global _missing_config_is_deliberate
    was = _missing_config_is_deliberate
    _missing_config_is_deliberate = True
    try:
        yield
    finally:
        _missing_config_is_deliberate = was


def write_sandbox_config(path, data):
    """Write a test's sandboxed config.yaml the way production writes the real one.

    A plain `open(path, 'w')` truncates first and dumps after, so any concurrent
    `load_config()` in that window parses a half-written file and raises a ruamel
    ParserError - out of whatever thread happened to be reading (an APScheduler worker, a
    watchdog, a check-window dispatch thread), about a file no test edited. The suite runs
    real background threads, so the window is real: it produced an unexplained
    `ParserError: while parsing a flow node` in test_contention's setUp under a sharded
    run (dev/changelog/724). Production forbids the same shape for the same reason
    (CLAUDE.md "config.yaml is written atomically, under one lock", dev/changelog/671).

    Reuses app/config.py's own temp-file primitive rather than restating it - temp file in
    the target's OWN directory (os.replace() is atomic only within one filesystem), then an
    atomic replace - so a reader sees the old file or the new one and never a torn one. The
    parsed-config cache is dropped inside the lock, so no reader can cache pre-write content
    under a post-write stat key.

    What production's writer does and this deliberately does not: fsync the file and its
    directory. That guards a power loss, which a temp file deleted seconds later cannot
    care about, and the two syncs were ~3ms of every make_test_app() (dev/changelog/1167).
    The rename is what defends against the torn read; the fsync never was.
    """
    with cfgmod.config_write_lock:
        fd, tmp_path = cfgmod._config_tmp_file(path)
        try:
            with os.fdopen(fd, 'w') as f:
                yaml.dump(data, f)
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        cfgmod._yaml_cache = None


# Ceiling for "work that was in flight when its test ended is genuinely stuck", not an
# expected wait. A tester loop checks stop_requested every second at worst
# (channel_tester._interruptible_sleep) and an APScheduler job body is shorter than that,
# so the normal cost of both drains below is microseconds.
_TEARDOWN_DRAIN_SECONDS = 10.0


def stop_channel_tester_run(timeout=None):
    """Stop a channel-test run that is still going and wait for it to unwind.

    Returns None when nothing was running, or a description of what was found - the
    caller decides whether that is worth failing over.

    A run that stops cleanly is still reported. Stopping it fixes the damage (nothing of
    it reaches the next test) but says nothing about the test that leaked it, and the
    leak was always cheap to fix once you knew which test it was: every recorded instance
    cost a re-run and a blind hunt through a shard log instead. So teardown repairs the
    state and names the culprit, rather than quietly repairing it forever.

    A tester run does not own its thread: it is started on an APScheduler worker
    (scheduler._on_demand_job_trigger, _precheck_job), on a named daemon thread from a
    route or the window dispatcher, or on an unnamed one from startup reconciliation. So
    this waits on the run's own state rather than trying to find a thread to join, which
    covers every one of those callers and any later one for free.

    Why teardown has to do this at all: _run_channel_loop tests a channel, sleeps
    wait_sec, tests the next. A run that outlives its test therefore keeps spawning ffmpeg
    at the seeded stream URL every few seconds, and netguard blames whichever test happens
    to be draining when one fires - a real leak reported against an innocent module
    (dev/docs/BUGS.md 2026-09-17 @ 05:17:19 PM ET, dev/changelog/1015).
    """
    import app.channel_tester as channel_tester
    from app.proc_utils import terminate_or_kill

    # Read at call time, not bound as a default, so a test about the stuck-work branch can
    # shorten it without waiting out the real ceiling.
    timeout = _TEARDOWN_DRAIN_SECONDS if timeout is None else timeout

    with channel_tester._lock:
        # is_running alone is the wrong signal: several tests set that flag by hand as a
        # display fixture, with no thread behind it and nothing that will ever clear it
        # (test_dashboard_nav_count, test_tester_preemption). Waiting on one of those would
        # burn the whole timeout and then fail an innocent test - the exact mistake this
        # helper exists to stop. run_started_at is stamped only by _reset_run_state(), which
        # is the one way a real run begins, so it separates a run in flight from a flag.
        state = channel_tester._state
        if not (state.is_running and state.run_started_at is not None):
            return None
        procs = [t.proc for t in state.tests.values() if t.proc is not None]
        # Snapshotted before the stop: RunState.clear() blanks the channel and phase, so
        # reading them afterwards describes every leak as an idle run on no channel.
        found = (f'a channel-test run (kind={state.run_kind!r}, '
                 f'job_id={state.current_job_id}, phase={state.current_phase!r}, '
                 f'testing={[t.channel_name for t in state.tests.values()]!r}, '
                 f'{state.completed_channels}/{state.total_channels} done)')

    channel_tester.request_stop()
    # The loop only re-checks stop_requested between connection attempts, so a run parked
    # in ffmpeg's own wait would sit out the whole timeout. Killing the child is what makes
    # the stop prompt rather than eventual.
    for proc in procs:
        try:
            terminate_or_kill(proc, hard=True)
        except OSError:
            pass  # already reaped; nothing to kill

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not channel_tester.is_running():
            return f'{found} was still going when its test ended; teardown stopped it'
        time.sleep(0.02)
    return f'{found} did not stop within {timeout:g}s of request_stop()'


def stop_preview_sessions():
    """Stop a live channel preview and wait for its reaper thread to exit.

    Same contract as stop_channel_tester_run(): None when nothing was live, otherwise a
    description so the test that leaked it fails by name. A preview's ffmpeg holds a
    connection slot and re-reads its source until stopped, so one left running spawns
    into the next test exactly the way a leaked tester run does (dev/changelog/1018).
    """
    import app.preview as preview

    session = preview.live_session(None)
    if session is None:
        preview.wait_for_reaper(_TEARDOWN_DRAIN_SECONDS)
        return None
    found = (f'a live channel preview (session={session.id}, channel={session.channel_name!r}, '
             f'state={session.state})')
    preview.stop_all(preview.REASON_SHUTDOWN)
    if not preview.wait_for_reaper(_TEARDOWN_DRAIN_SECONDS):
        return f'{found} was still going when its test ended and its reaper did not exit'
    return f'{found} was still going when its test ended; teardown stopped it'


def stop_viewer_sessions():
    """Stop every output-feed relay and wait for its reaper to exit - the preview's
    contract above, for the IPTV player's session: a relay's ffmpeg holds a seat and reads its
    source until stopped."""
    import app.output_feed as output_feed

    live = output_feed.live_sessions()
    if not live:
        output_feed.wait_for_reaper(_TEARDOWN_DRAIN_SECONDS)
        # The Recent plays writer is not a leak the test made: a refused play queues a line
        # by design. It still must not outlive the test's database.
        output_feed.discard_play_log(_TEARDOWN_DRAIN_SECONDS)
        return None
    found = (f'{len(live)} live output-feed relay(s) (first: session={live[0].id}, '
             f'{live[0].label}, state={live[0].state})')
    output_feed.stop_all(output_feed.REASON_SHUTDOWN)
    output_feed.discard_play_log(_TEARDOWN_DRAIN_SECONDS)
    if not output_feed.wait_for_reaper(_TEARDOWN_DRAIN_SECONDS):
        return f'{found} still going when the test ended and the reaper did not exit'
    return f'{found} still going when the test ended; teardown stopped it'


def _assert_nothing_outlived_the_test(leftovers):
    """Fail the test that leaked background work, rather than cleaning up quietly.

    Same argument as netguard's drain, one layer up: teardown could stop this work and say
    nothing, and the suite would stay green while a test kept handing its work to the next
    one. The failure lands on the test that started it, which is the whole point - every
    recorded instance of this leak was reported against an innocent module instead
    (dev/docs/BUGS.md 2026-09-17 @ 05:17:19 PM ET, dev/changelog/1015).
    """
    if not leftovers:
        return
    raise AssertionError(
        'background work outlived this test and had to be stopped in teardown '
        '(see CLAUDE.md §Testing - tests must not leak live recordings or threads):\n\n'
        + '\n\n'.join(leftovers))


def reset_module_globals():
    """Return app/'s process-global mutable state to its pristine value.

    These outlive TestApp.cleanup() because they are module attributes, not app or DB
    state: nothing about tearing down an app touches them. A test module that leaves one
    dirty then decides the NEXT module's assertions, which is a real defect and not a
    theoretical one - it is invisible under today's alphabetical ordering and produced 5
    false failures the first time the suite was run in a different module order
    (dev/docs/BUGS.md 2026-08-11, dev/changelog/583).

    Called on the way IN rather than from cleanup(), so a test is protected no matter who
    dirtied the process - including code that ran outside a TestApp entirely, and including
    a test that crashed before its own cleanup.

    Every module-level mutable global in app/ is either reset here or listed in
    tests/test_global_state_isolation.py's allowlist with a reason. That test is what keeps
    this list from rotting the next time one is added.
    """
    import app.account_links as account_links
    from app.commercials import live as commercials_live, service as commercials
    commercials_live.reset_for_tests()
    commercials.shutdown()
    import app.event_channels as event_channels
    event_channels.forget_records()
    event_channels.set_answers({})
    import app.player_app as player_app
    import app.provider_stalls as provider_stalls
    import app.logo_cache as logo_cache
    import app.account_stats as account_stats
    import app.accounts as accounts
    import app.connection_limits as connection_limits
    import app.admission as admission
    import app.long_jobs as long_jobs
    import app.auth as auth
    import app.public_listener as public_listener
    import app.proxy_trust as proxy_trust
    import app.channel_search as channel_search
    import app.check_window as check_window
    import app.channel_tester as channel_tester
    import app.concatenator as concatenator
    import app.config as config
    import app.fs_utils as fs_utils
    import app.game_auto_check as game_auto_check
    import app.output_feed as output_feed
    import app.postprocessor as postprocessor
    import app.preview as preview
    import app.probe as probe
    import app.readiness as readiness
    import app.routes.ai_mcp as ai_mcp_routes
    import app.routes.channel_search as channel_search_routes
    import app.routes.system as system_routes
    import app.scheduler as scheduler
    import app.search_index as search_index
    import app.routes.sports as routes_sports
    import app.sports_screen as sports_screen
    import app.setup_steps as setup_steps
    import app.examples as examples
    import app.toolchain as toolchain

    # Read from an app file in the last module's temp folder.
    player_app._known.clear()
    # A check's kept estimate is the last module's database's, not this one's.
    check_window._estimates.clear()
    # ESPN's look for games near their end is held to once a minute; a test's clock starts fresh.
    import app.sports_espn as sports_espn
    sports_espn._armed_at = None
    # A game the sweep looked at in one module must not be skipped as already looked at in the next.
    game_auto_check.forget_looks()
    # A start or stop that raised in one module must not count as a retry in the next.
    scheduler._job_errors.clear()
    scheduler._starts_in_flight.clear()
    # A test of the stop path must not leave the next module's submit errors demoted.
    scheduler._stopping = False
    # A run abandoned mid-flight leaves its admission ticket held, and the next module's
    # sync or maintenance job is then refused by a blocker that no longer exists.
    # What each port heard from a reverse proxy is the readiness check's input.
    proxy_trust.reset_for_tests()
    admission.reset_for_tests()
    # A job a test left running or finished must not answer the next module's poll.
    long_jobs._jobs.clear()
    # A catch-up left running is a live thread into a torn-down app, and a failed one's
    # error would show as a notice on the next module's Accounts pages.
    account_stats.reset_for_tests()
    # A health-check run left mid-flight reports is_running() True forever after, so the
    # next module's job rows read RUNNING instead of SCHEDULED. Stopped before the swap,
    # never just swapped out from under: _run_channel_loop re-reads the module global on
    # every iteration, so a fresh RunState hands a still-running loop stop_requested=False
    # and makes it unstoppable for the rest of the process while hiding it from
    # is_running() (dev/changelog/1015).
    stop_channel_tester_run()
    channel_tester._state = channel_tester.RunState()
    # A count kept for one module's database is not the next one's.
    import app.kept_facts as kept_facts
    kept_facts.reset_for_tests()
    routes_sports._checked_leagues.clear()
    routes_sports._checked_teams.clear()
    sports_screen._making.clear()
    sports_screen._procs.clear()
    # Paired with the RunState above: the smoother carries the previous run's rate and its
    # +/-20% clamp, so leaving it would drag the next module's first estimate toward a
    # number measured over different channels.
    channel_tester._eta_smoother = None
    channel_tester._eta_last_sample = 0.0
    # A preview left live holds a connection slot on an account id the next module's
    # seed will reuse, so its first recording or test is refused at the limit. Stopped
    # (ffmpeg killed, slot released) and forgotten, never just cleared.
    preview.reset_for_tests()
    # The output feed's relays hold a seat the same way, and its redirect history would
    # otherwise show one module's plays on the next module's dashboard.
    output_feed.reset_for_tests()
    # Recent plays' writer wakes on its own every half second, so on a busy box it took a
    # line between a test's request and its flush_play_log(). A test decides when lines are
    # written; one about the writer waking by itself sets its own interval.
    output_feed._LOG_INTERVAL = 60.0
    # A pairing code one module left waiting, an event stream's queue and a TV's last-seen
    # stamp are keyed on ids the next module's rows reuse.
    import app.player_api as player_api
    player_api.reset_for_tests()
    # A restart one module left counting down would answer the next one's restart request.
    import app.routes.settings as settings_routes
    settings_routes._restart_at = None
    settings_routes._restart_held = []
    settings_routes._restart_forced = False
    # The recordings list's own change count is one module's, not the next one's.
    import app.player_recordings as player_recordings
    player_recordings._changes = 0
    player_recordings._file_grants.clear()
    # When the player API last logged a plain-http refusal on the public port.
    import app.routes.player_api as player_api_routes
    player_api_routes._plain_logged['at'] = None
    # A step's in-memory half: which account a queue is syncing and why it is holding.
    import app.sync_queue as sync_queue
    sync_queue.reset_for_tests()
    # A roll attempt recorded by one module's stall test puts the next module's roll inside
    # the cooldown, so its resolution failure rolls nothing.
    account_links._last_roll_attempt.clear()
    account_links._last_login_roll_attempt.clear()
    # A lineup a module's refresh left marked as running would read "Refreshing" on the
    # next module's pages, whose ids start from 1 again.
    import app.provider_lineups as provider_lineups
    with provider_lineups._refreshing_lock:
        provider_lineups._refreshing.clear()
    import app.lineup_conversion as lineup_conversion
    lineup_conversion._retry_at.clear()
    # The host-check line and its pacing: a module that queued checks would hand the next
    # one a busy line and a gap still to wait out.
    import app.host_checks as host_checks
    host_checks.reset_for_tests()
    provider_stalls._recent.clear()
    logo_cache._next_sweep_at = None
    logo_cache._fetching.clear()
    # What one module's recording learned about its stream's copies would be handed to the
    # next module's recording with the same id.
    import app.recorder as recorder
    recorder._copy_memory.clear()
    # Where each held seat was counted, and the seats themselves. A seat a test took and
    # never released (a capture scenario that failed while its recording was running: the
    # teardown kills the recording without going through its normal end) would otherwise be
    # counted against the next test's account with the same id, whose plays are then refused
    # as "at its connection limit" (dev/docs/BUGS.md 2026-12-26: one red capture scenario
    # turned the 14 after it red).
    connection_limits._seat_of.clear()
    connection_limits._holders.clear()
    # rebuild_in_progress() True makes the dashboard's background-activity indicator read
    # 'active' when the next module expects 'hidden'.
    search_index._rebuilding = False
    # A GPU trial that passed is remembered for the process, keyed on binary and device;
    # a module that patched the trial to pass would hand the next module a GPU it does
    # not have. Only the trial is dropped - the tool and capability probes are machine
    # facts and stay (tests/test_global_state_isolation.py).
    toolchain._gpu_trial.clear()
    # Lockout counters are keyed by IP, and every test client is 127.0.0.1.
    auth.web_login.reset()
    ai_mcp_routes.key_failures.reset()
    # A public port a test opened is a listening socket and a serving thread; stop() shuts
    # both and puts the status back to off (app/public_listener.py).
    public_listener.reset_for_tests()
    # Latched after the first probe that cannot run ffprobe, so a module that exercised the
    # missing-binary path leaves the next one's identical probe silent - i.e. no warning and
    # no standing alert where the test set up a freshly-missing tool.
    probe._missing_reported = False
    # The disk-readout warning fires only on a change of outcome, so an entry left by a
    # previous module makes this module's first probe of the same path look unchanged -
    # i.e. no warning where the test set up a freshly-unreachable mount.
    fs_utils._last_logged_outcome.clear()
    # The Readiness card's on-demand answers and its 30s nav-count cache are both keyed on
    # nothing but the check id, so a result from a previous module's install (a provider
    # login that "passed" against a patched client) would be served to this one as though
    # it had been asked for here - and the cached nav counts would survive a test that
    # seeds a completely different database.
    readiness.reset_for_tests()
    # The menu's "N left" is cached the same way and for the same reason.
    setup_steps.reset_for_tests()
    # The footer's last measured stats, drawn at first paint: a previous module's patched
    # disk would otherwise render on this module's pages.
    system_routes._last_stats.clear()
    # A load the previous module started (or a test left marked running) would refuse every
    # later load and removal as "still loading".
    examples.reset_for_tests()
    # Only sync_account's thread wrapper pops a sync's progress; a test that drives _do_sync
    # or an import directly leaves it set, and account ids restart at 1 in every temp DB, so
    # the next module's account 1 read a phantom "Reading program listings" sync.
    accounts._sync_progress.clear()
    # save_config() latches this for any RESTART_REQUIRED_KEYS write, so one module's
    # settings save leaves the next module's pages rendering a restart-required banner.
    config._restart_needed = False
    # A tag id is only unique within one test's temp DB, so a stale cache entry from a
    # previous module's tag with the same id would serve the wrong channel-id set here.
    channel_search._tag_channel_ids_cache.clear()
    # Same reasoning, plus one of its own: this cache expires on a wall clock rather than on a
    # watermark, so an entry from a previous module is served to this one for up to a minute -
    # long enough to outlive several test methods.
    channel_search._now_tag_channel_ids_cache.clear()
    # Same reasoning as the tag cache above: the standing-breakdown cache's key carries no
    # per-test identity, so a stale entry from a previous module's temp DB would otherwise
    # serve the wrong total/hidden counts here.
    channel_search._standing_breakdown_cache.clear()
    # Search-session ids are supplied by the caller, so two modules that both use a short
    # literal ('page-1') would share an entry - and a leftover high seq makes the next
    # module's first request read as already superseded, i.e. a 409 where it expects rows.
    # Not in test_global_state_isolation.py's RESET map on purpose: that map is checked
    # against a scan that only sees `global` rebinds and empty container literals, and this
    # is an object, so naming it there would fail the "RESET still matches the source" test.
    channel_search_routes.SEARCH_GENERATIONS.reset()
    # Display-only, unlike its _active_concats sibling on the allowlist: it tracks no
    # thread and no child process, so nothing is orphaned by clearing it. A leftover entry
    # is keyed on a recording id that only exists in the previous module's temp DB, and the
    # next module's same-id row would render a join percentage for work that never ran.
    concatenator._concat_progress.clear()
    # The live-chain claim is a test-and-set on a recording id, not a handle on a thread
    # or a child: clearing it orphans nothing (the children are _active_join_procs and
    # postprocessor._active_conversions, which cleanup() has already killed), and a chain
    # still winding down releases with a pop that tolerates the entry being gone. It
    # stayed on the allowlist while only the worker thread took the claim and released it
    # in its own finally; since the Retry-conversion route takes it in the request and
    # hands it to the worker (dev/changelog/1242), a test that mocks the worker leaves the
    # claim held, and the next module's same-id recording is then refused its join as
    # "already in progress".
    concatenator._active_concats.clear()
    # Same reasoning as its _concat_progress sibling above, and the same contrast with the
    # _active_conversions entry on the allowlist: this one tracks no child process, so
    # clearing it orphans nothing. A leftover entry is keyed on a recording id that only
    # exists in the previous module's temp DB, and the next module's same-id row would
    # render an analysis percentage for a pass that never ran.
    postprocessor._analysis_progress.clear()

    # NOT reset: channel_tester._log_seq. It is documented as monotonic for the process
    # lifetime (_append_log relies on it never going backwards), so resetting it would
    # break the thing it exists to guarantee. It is append-only and carries no state a
    # later test can read wrongly.


def _assert_jobstore_is_sandboxed(tmpdir):
    """Fail loudly if the live scheduler's jobstore isn't pointed at the temp DB.

    A test process must never be able to write apscheduler_jobs rows into the real
    dvr.db: those rows reference test-module functions, and production then fails to
    reconstitute them at every startup (BUGS.md 2026-07-18). The ORM is sandboxed via
    create_app(config_overrides=…), but the jobstore builds its own engine - so it gets
    its own check here rather than being assumed to follow.
    """
    import app.scheduler as sched
    url = str(sched._scheduler._lookup_jobstore('default').engine.url)
    if tmpdir not in url:
        sched._scheduler.shutdown(wait=False)
        raise AssertionError(
            f'APScheduler jobstore escaped the test sandbox: {url!r} is not under {tmpdir!r}. '
            'init_scheduler() must build its engine from app.config[\'SQLALCHEMY_DATABASE_URI\'].'
        )


def _assert_db_backup_dir_is_sandboxed(overrides, tmpdir):
    """Fail loudly if this app's pre-migration snapshots would land outside the temp dir.

    The third sibling of the two asserts around it, guarding the resource that is worst to
    get wrong: a snapshot is the whole rollback story, the directory is pruned to
    migration_backups_keep, and a test app depositing into the operator's folder evicts the
    real snapshots to keep three copies of an empty database (dev/changelog/1052). The
    destination is derived from database.path, so a test that redirects only the database
    follows it automatically - what this catches is an extra_overrides that names a
    backup_dir of its own somewhere outside the sandbox.
    """
    from app.config import db_backup_dir
    resolved = db_backup_dir(overrides)
    if not resolved.startswith(tmpdir):
        raise AssertionError(
            f'Pre-migration DB backup dir escaped the test sandbox: {resolved!r} is not '
            f'under {tmpdir!r}. A migrating test app would deposit snapshots there and then '
            'prune that directory to database.migration_backups_keep.')


def _assert_runtime_paths_are_sandboxed(sandbox_paths):
    """Fail loudly if a runtime load_config() would resolve an output or backup dir to
    anything but the temp path this app hands create_app().

    create_app() sees the overrides once; everything that reads config later (a scheduled
    job, a route, a background thread) sees only the sandboxed config.yaml. With the paths
    missing from that file, those reads resolved to the real /dvr and the real
    instance/config-backups - a test wrote into production on this box and failed on a
    runner without /dvr, and prune_backups() pointed there would evict the operator's
    backups (dev/changelog/1130). Checked through the same readers production uses. The
    bound is the system temp dir rather than this app's own, because a test may redirect a
    dir into a temp dir of its own through extra_overrides (test_capture_stderr does).

    `sandbox_paths=None` is the outer-sandbox form (ConfigSandbox, a hand-patched
    _CONFIG_PATH): that file is the test's own fixture, so the paths are not required to
    equal this app's, only to stay under the temp dir.
    """
    from app.config_backup import get_backup_dir
    rec = cfgmod.load_config()['recording']
    found = {f'recording.{k}': rec[k] for k in _SANDBOXED_RECORDING_DIRS}
    found['config_backup.backup_dir'] = get_backup_dir()
    temp_root = os.path.realpath(tempfile.gettempdir())
    if sandbox_paths is None:
        wanted = dict(found)
        fix = (f'expected each under {temp_root!r}. The outer sandbox at '
               f'{cfgmod._CONFIG_PATH} must name them: ConfigSandbox._write_cfg() merges '
               'its own temp dirs in unless told not to, and a hand-patched _CONFIG_PATH '
               'writes sandbox_runtime_paths() into its file.')
    else:
        wanted = {f'recording.{k}': v for k, v in sandbox_paths['recording'].items()}
        wanted['config_backup.backup_dir'] = sandbox_paths['config_backup']['backup_dir']
        fix = (f'expected {wanted!r} under {temp_root!r}. TestApp must write them into its '
               'sandboxed config.yaml.')
    escaped = {k: v for k, v in found.items()
               if v != wanted[k] or not os.path.realpath(v).startswith(temp_root + os.sep)}
    if escaped:
        raise AssertionError(
            f'Runtime config paths escaped the test sandbox: {escaped!r}, {fix} Otherwise '
            'a runtime load_config() writes into (and prunes) the real directories.')


def _assert_engines_are_sandboxed(app, wanted_path):
    """Fail loudly if this app's ORM engines aren't pointed at the DB the overrides named.

    The sibling of _assert_jobstore_is_sandboxed above, and it exists for the same reason
    in the other direction: that one guards an engine create_app() does not build, this one
    guards the two it does. create_app() derives both the default and the background bind
    from load_config(overrides=config_overrides), so the override reaching them is not
    something a test can assume - anything that replaces load_config itself displaces it
    silently, and the app comes up bound to whatever that replacement returns.

    Not hypothetical: a test whose worker thread held a mock.patch on app.config.load_config
    outlived its own test, mock.patch being process-global rather than thread-local, and the
    NEXT make_test_app() in that process built an app on the real dvr.db while its _tmpdir
    was a perfectly ordinary temp directory. Three junk recordings reached the live database
    before anything noticed, and nothing in the suite could have (dev/changelog/986).
    """
    from app import db as _db
    wanted = 'sqlite:///' + wanted_path
    with app.app_context():
        found = {name: str(engine.url) for name, engine in _db.engines.items()}
    escaped = {name: url for name, url in found.items() if url != wanted}
    if escaped:
        raise AssertionError(
            f'ORM engine(s) escaped the test sandbox: {escaped!r} - expected {wanted!r}. '
            'create_app() builds both binds from load_config(overrides=config_overrides), '
            'so something displaced that call - most likely a leaked thread still holding a '
            'mock.patch on app.config.load_config from an earlier test.')


class TestApp:
    """A live test app + client bound to a temp DB and temp dirs. Call cleanup() when done."""

    def __init__(self, extra_overrides=None, start_scheduler=False, fresh_schema=False,
                 csrf=True):
        reset_module_globals()
        self._tmpdir = tempfile.mkdtemp(prefix='dvr_test_')
        self.db_path = os.path.join(self._tmpdir, 'dvr.db')

        overrides = {
            'database': {
                'path': self.db_path,
                # No migration snapshots in tests: the temp DB is created fresh by
                # create_all(), so there is never a pending step to back up.
                'pre_migration_backup': False,
                'backup_dir': os.path.join(self._tmpdir, 'db-backups'),
            },
            **sandbox_runtime_paths(self._tmpdir),
            'logging': {'file': os.path.join(self._tmpdir, 'test.log')},
            # No real webhooks ever fire from a test.
            'notifications': {'base_url': ''},
            # Own private pidfile per TestApp, not the real repo's instance/channelbin.pid -
            # otherwise every start_scheduler=True test across every sharded worker process
            # would fight over the same file and spuriously trip the second-instance guard
            # (app/scheduler.py::init_scheduler, dev/docs/BUGS.md 2026-08-14).
            'flask': {'pidfile_path': os.path.join(self._tmpdir, 'channelbin.pid')},
        }
        if extra_overrides:
            overrides = _deep_merge(overrides, extra_overrides)

        # Preseed the schema unless this app IS the template build, or the caller asked
        # for the real from-scratch path. The path check keeps the copy honest: an
        # extra_overrides that redirected database.path would otherwise seed a file
        # create_app() never opens, silently reverting this app to create_all().
        if not fresh_schema and overrides['database']['path'] == self.db_path:
            shutil.copyfile(_template_db_path(), self.db_path)

        # Sandbox config.yaml itself, not just the ORM/output-dir overrides above. Without
        # this, config_overrides only reaches create_app()'s own one-time cfg variable - any
        # OTHER runtime load_config() call (a route, a scheduled job, a background thread)
        # re-reads the real repo-root file, which is how three tests silently depended on
        # whatever the developer's own config.yaml happened to contain (dev/docs/BUGS.md
        # 2026-08-08 08:27 PM). tests/support/config_sandbox.py::ConfigSandbox already fixed
        # this per-test, opt-in; this makes it the unconditional default so no test can skip it.
        #
        # Cooperative, not unconditional: only install our own sandbox if _CONFIG_PATH still
        # points at the real file. A test that has already patched it away (ConfigSandbox, or
        # a hand-rolled equivalent - test_config_cache.py, test_ha_auth.py, etc. all do this in
        # their own setUp before calling make_test_app()) owns that file's content on purpose
        # (a specific HA API key, a comment-preservation fixture, a deliberately-missing path);
        # blindly overwriting it here clobbers that fixture instead of protecting anything -
        # confirmed empirically: an unconditional version of this patch broke exactly those 20
        # tests, all in files that already sandbox themselves, and none of them a genuine
        # dependency on the real file.
        #
        # A _CONFIG_PATH that is neither the real file nor an existing one is normally
        # nobody's live sandbox - it is a patch some earlier test never restored (a setUp
        # that raises after patching skips its own tearDown entirely). Left unnamed it
        # turns every later test in the process into a mystery: this app defers to the
        # stale path, sandbox_config() cannot write, and load_config() quietly serves
        # _DEFAULTS. A test that is ABOUT the missing-config path says so with
        # deliberately_missing_config() rather than being guessed at from the outside.
        if (cfgmod._CONFIG_PATH != _REAL_CONFIG_PATH
                and not _missing_config_is_deliberate
                and not os.path.exists(cfgmod._CONFIG_PATH)):
            raise AssertionError(
                f'app.config._CONFIG_PATH points at {cfgmod._CONFIG_PATH}, which does not '
                'exist - an earlier test patched it and never put it back, so every config '
                'read in this process is now serving defaults. Find that test rather than '
                'working around it here.')
        # The same paths create_app() is handed, so a runtime load_config() resolves them
        # into the temp dir too rather than to the real /dvr and instance/config-backups
        # (dev/changelog/1130). Taken from the merged overrides, so an extra_overrides that
        # redirects one of them is honored at runtime as well.
        self._sandbox_paths = {
            'recording': {k: overrides['recording'][k] for k in _SANDBOXED_RECORDING_DIRS},
            'config_backup': {'backup_dir': overrides['config_backup']['backup_dir']},
        }
        self._cfg_path = None
        if cfgmod._CONFIG_PATH == _REAL_CONFIG_PATH:
            self._orig_cfg_path = cfgmod._CONFIG_PATH
            fd, self._cfg_path = tempfile.mkstemp(suffix='.yaml', prefix='dvr_test_cfg_')
            os.close(fd)
            # Stamped at the current config_version, not left empty: an unstamped file
            # makes migrate_config() think it needs a pre-migration backup on every single
            # test-app build, which used to escape the sandbox entirely (dev/changelog/620).
            write_sandbox_config(self._cfg_path,
                                 {'config_version': cfgmod.CURRENT_CONFIG_VERSION,
                                  **self._sandbox_paths})
            cfgmod._CONFIG_PATH = self._cfg_path
            cfgmod._yaml_cache = None
            # Before create_app(), so a failure leaves nothing built and hands _CONFIG_PATH
            # back.
            try:
                _assert_runtime_paths_are_sandboxed(self._sandbox_paths)
            except AssertionError:
                cfgmod._CONFIG_PATH = self._orig_cfg_path
                cfgmod._yaml_cache = None
                os.remove(self._cfg_path)
                shutil.rmtree(self._tmpdir, ignore_errors=True)
                raise
        elif not (_missing_config_is_deliberate and not os.path.exists(cfgmod._CONFIG_PATH)):
            # An outer sandbox holds a fixture its test wrote on purpose, so its paths are
            # its own - but they still may not resolve to the real dirs. A deliberately
            # missing file cannot name any path at all, and is the one exemption.
            try:
                _assert_runtime_paths_are_sandboxed(None)
            except AssertionError:
                shutil.rmtree(self._tmpdir, ignore_errors=True)
                raise

        self.app = create_app(config_overrides=overrides, start_scheduler=start_scheduler)
        if not csrf:
            # The one spelling of "this file is about the route body, not the token"; a
            # test that exercises the protection itself keeps the default and reads the
            # token through tests/support/csrf.py::csrf_token().
            self.app.config['WTF_CSRF_ENABLED'] = False
        # A long request's body runs in the request thread, so a route test reads the answer
        # it always read; tests/test_long_jobs.py turns this off to exercise the job itself.
        self.app.config['LONG_JOBS_INLINE'] = True
        _assert_engines_are_sandboxed(self.app, overrides['database']['path'])
        _assert_db_backup_dir_is_sandboxed(overrides, self._tmpdir)
        self._started_scheduler = start_scheduler
        if start_scheduler:
            _assert_jobstore_is_sandboxed(self._tmpdir)
        _strip_alert_handlers()
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.client = self.app.test_client()

    def sandbox_config(self, overrides, keep_sandbox_paths=True):
        """Write `overrides` into this app's sandboxed config.yaml so a runtime
        load_config() call - a background thread or scheduled job re-importing it
        locally, not just create_app()'s one-time config_overrides - sees them too
        (CLAUDE.md's Testing section: overrides passed to make_test_app() are otherwise
        invisible to any load_config() call made after startup).

        `overrides` is merged over this app's temp output and backup dirs, so writing one
        recording.* key does not send the others back to the real /dvr. Pass
        keep_sandbox_paths=False only for a test about a config that sets nothing (the
        Settings page's changed-from-default marks): runtime reads then resolve those dirs
        to their real defaults, so such a test must not reach a capture, a probe or a
        config backup.

        Raises if this app never got its own sandbox (see __init__'s 'cooperative, not
        unconditional' note) - the request cannot be honored, and returning quietly is
        worse than failing. A silent no-op here means the test reads pure _DEFAULTS
        instead of what it just asked for, so it fails much later on a value that looks
        like an application bug: the capture-scratch-dir test failed exactly this way,
        with `None != '/tmp/dvr_test_.../custom_scratch'` and nothing pointing at the
        config sandbox (dev/changelog/724)."""
        if self._cfg_path is None:
            raise AssertionError(
                'sandbox_config() cannot write: this TestApp deferred to an outer config '
                f'sandbox already pointing app.config._CONFIG_PATH at {cfgmod._CONFIG_PATH}. '
                'Either write the values into that sandbox instead (ConfigSandbox._write_cfg), '
                'or find the test that patched _CONFIG_PATH and never restored it.')
        data = {'config_version': cfgmod.CURRENT_CONFIG_VERSION}
        if keep_sandbox_paths:
            data = _deep_merge(data, self._sandbox_paths)
        data = _deep_merge(data, overrides)
        write_sandbox_config(self._cfg_path, data)

    def cleanup(self):
        try:
            db.session.remove()
        finally:
            try:
                self._teardown_active_recordings()
                from .notifyguard import cancel_pending
                cancel_pending()
            finally:
                # Bound before the try: the finally chain below reads it, so a raise inside
                # _teardown_background_work() would otherwise surface as a NameError that
                # hides whatever actually went wrong.
                leftovers = []
                try:
                    leftovers = self._teardown_background_work()
                finally:
                    try:
                        self.ctx.pop()
                    finally:
                        try:
                            shutil.rmtree(self._tmpdir, ignore_errors=True)
                        finally:
                            if self._cfg_path is not None:
                                cfgmod._CONFIG_PATH = self._orig_cfg_path
                                cfgmod._yaml_cache = None
                                if os.path.exists(self._cfg_path):
                                    os.remove(self._cfg_path)
                            self._assert_no_network_attempts()
                            _assert_nothing_outlived_the_test(leftovers)

    def _teardown_background_work(self):
        """Stop the scheduler, stop any channel-test run, then wait for both to unwind.

        Returns the list of things still alive afterwards (normally empty).

        The order is the whole point. Stopping dispatch first means no NEW job can start
        while we are draining. Asking the tester to stop before waiting on the pool is what
        keeps that wait short: a health check run is minutes long by design, so draining a
        worker that is in the middle of one without asking it to stop first would hang the
        suite rather than fix it.

        Draining before _assert_no_network_attempts() is the fix for the leak this whole
        path exists for: work that was in flight now finishes inside its OWN test, so a
        blocked ffmpeg spawn is recorded against the test that started it instead of
        against whoever happens to be tearing down when it fires.
        """
        scheduler = self._stop_scheduler_dispatch()
        return [msg for msg in (stop_channel_tester_run(),
                                stop_preview_sessions(),
                                stop_viewer_sessions(),
                                self._drain_scheduler_jobs(scheduler)) if msg]

    @staticmethod
    def _assert_no_network_attempts():
        """Fail the test if anything tried to reach the network during this app's life.

        The guard in tests/support/netguard.py already blocks the call, but a block on a
        background thread (an APScheduler worker, a watchdog) gets swallowed by the broad
        error handling in the production code that made the call - the recording just goes
        FAILED and the test still passes. Draining here is what makes the violation
        surface as a test failure instead of a silent no-op.
        """
        from .netguard import drain_violations
        found = drain_violations()
        if found:
            raise AssertionError(
                f'{len(found)} network access attempt(s) were blocked during this test '
                f'(see CLAUDE.md §Testing - the suite must never reach the network):\n\n'
                + '\n\n'.join(found))

    @staticmethod
    def _teardown_active_recordings():
        """Kill anything left in recorder._active before this app goes away.

        A test that reaches start_recording() (directly, or via a scheduled job that
        fires during the test) leaves a live ffmpeg child and a WatchdogThread behind.
        Those are daemon threads, so nothing reaps them: the watchdog keeps polling
        load_config() about once a second and keeps relaunching ffmpeg for the rest of
        the process. That leak is what made the config-parse scaling guards flake
        (tests/support/iocount.py), and it is why a stale test could spawn ffmpeg at a
        network URL long after the test that created it had passed.

        Deliberately in cleanup() rather than in any one test: no test should have to
        remember this, and the next one to start a recording by accident is covered too.
        """
        import app.recorder as recorder
        from app.proc_utils import terminate_or_kill

        with recorder._lock:
            states = list(recorder._active.items())
            recorder._active.clear()

        for _rid, state in states:
            state.stop_event.set()
            if state.process is not None:
                try:
                    terminate_or_kill(state.process, hard=True)
                except OSError:
                    pass  # already reaped; nothing to kill
            if state.watchdog is not None:
                state.watchdog.join(timeout=5)
            # A pending relaunch after a failed spawn waits on the same stop_event, so it
            # is already unblocked above; joining keeps it from outliving the app whose
            # context it would push (app/recorder.py::_schedule_launch_retry).
            if getattr(state, 'launch_retry', None) is not None:
                state.launch_retry.join(timeout=5)

        # A recording that ended inside the test hands its files to a join and then a
        # conversion, each an ffmpeg child on a daemon thread, and neither is in _active. A
        # test that stops waiting before they finish - a failed capture-tier scenario, above
        # all - used to leave them running: five re-encodes of deleted temp files ran at full
        # CPU for half an hour after their tests had ended (dev/docs/BUGS.md 2026-10-18).
        # The same two calls run.py makes on SIGTERM.
        from app.concatenator import kill_active_joins
        from app.postprocessor import kill_active_conversions
        kill_active_joins()
        kill_active_conversions()

    def _stop_scheduler_dispatch(self):
        """Stop the BackgroundScheduler this TestApp started and clear the module globals.

        Without this each start_scheduler=True setUp leaks a live scheduler thread that
        keeps polling a jobstore whose DB file is about to be deleted, and leaves
        app.scheduler._scheduler/_app pointing at a torn-down app for the next test.

        Returns the scheduler so cleanup() can drain its worker pool afterwards, or None.
        shutdown(wait=False) stops the dispatch loop and joins its thread but deliberately
        does NOT wait on jobs already handed to a worker - draining those is a separate
        step because a tester run has to be asked to stop first or the wait is unbounded.
        """
        if not self._started_scheduler:
            return None
        import app.scheduler as sched
        from apscheduler.schedulers.base import SchedulerNotRunningError
        scheduler = sched._scheduler
        try:
            scheduler.shutdown(wait=False)
        except (SchedulerNotRunningError, AttributeError):
            pass  # already stopped, or never got far enough to be assigned
        sched._scheduler = None
        sched._app = None
        return scheduler

    @staticmethod
    def _drain_scheduler_jobs(scheduler, timeout=None):
        """Wait for jobs already dispatched to the scheduler's worker pool to finish.

        Returns None once the pool is idle, or a description of what is still running
        after `timeout`.

        Drains each executor rather than calling scheduler.shutdown(wait=True) a second
        time: BaseScheduler.shutdown raises SchedulerNotRunningError once the state is
        STOPPED, so a second call returns instantly and waits for nothing at all.
        Executor.shutdown(True) is the real wait - it joins the underlying
        concurrent.futures pool's threads, which are the ThreadPoolExecutor-N_M threads
        netguard named in every recorded instance of this leak - and it is idempotent, so
        running it after shutdown(wait=False) already shut the same pool down is safe.
        scheduler._executors is private, which is why APScheduler is pinned <4.0
        (CLAUDE.md §Environment); the alternative is joining threads by name, and a name
        cannot say which pool a thread belongs to.

        The join itself is bounded because Executor.shutdown(True) has no timeout of its
        own - running it on a helper thread is what turns "wait forever" into "wait, then
        say what is stuck".
        """
        if scheduler is None:
            return None
        timeout = _TEARDOWN_DRAIN_SECONDS if timeout is None else timeout

        def _wait():
            for executor in list(scheduler._executors.values()):
                executor.shutdown(True)

        drainer = threading.Thread(target=_wait, name='test-scheduler-drain', daemon=True)
        drainer.start()
        drainer.join(timeout)
        if not drainer.is_alive():
            return None
        return (f'an APScheduler job was still running on a worker thread {timeout:.0f}s '
                f'after the scheduler was shut down (live pool threads: '
                f'{[t.name for t in threading.enumerate() if t.name.startswith("ThreadPoolExecutor-")]})')


def make_test_app(extra_overrides=None, start_scheduler=False, fresh_schema=False, csrf=True):
    """Build and return a TestApp (temp DB, scheduler off, dirs/log redirected).

    extra_overrides: nested dict deep-merged on top of the built-in test overrides
        (e.g. to flip a feature flag for one test).
    start_scheduler: opt back into the real APScheduler/jobstore - only the contention
        suite needs this (against its own temp DB).
    fresh_schema: build the schema with db.create_all() instead of copying the process
        template (_template_db_path). Only for tests asserting on the from-scratch path
        itself - it costs ~110ms more, and every other test observes the same DB either way.
    csrf: False turns the app-wide CSRF check off, for a route test that is about the
        route body rather than the token. On by default so route tests exercise production
        behavior unless they opt out; a test that posts WITH the token reads it through
        tests/support/csrf.py::csrf_token().
    """
    return TestApp(extra_overrides=extra_overrides, start_scheduler=start_scheduler,
                   fresh_schema=fresh_schema, csrf=csrf)
