"""
APScheduler integration.
- One DateTrigger job fires start_recording at start_time.
- One DateTrigger job fires stop_recording at stop_time.
- Job store persists jobs to dvr.db so they survive restarts.
- resume_in_progress_recordings() runs at startup to handle crashed sessions.
- Per-account account_sync_<id> IntervalTrigger jobs for EPG sync.
"""
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_STOPPED
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.jobstores.base import JobLookupError

from . import admission
from .config import config_default
from .db_utils import configure_sqlite_pragmas, retry_on_locked
from .fmt_utils import counted
from .tz_utils import to_naive_utc

log = logging.getLogger(__name__)

_scheduler: BackgroundScheduler = None
_app = None


# All jobstore writes must go through these three wrappers, never _scheduler.add_job/
# remove_job/modify_job directly: the jobstore's own engine can hit "database is locked" past
# busy_timeout, and an unretried failure 500s the calling route (seen live 2026-07-16).
# Safe to retry - a locked error means the write never happened, and add_job is only
# ever called with replace_existing=True. rollback_session=False because these never
# touch db.session.

@retry_on_locked(rollback_session=False)
def _add_job(**kwargs):
    return _scheduler.add_job(**kwargs)


@retry_on_locked(rollback_session=False)
def _remove_job(job_id):
    _scheduler.remove_job(job_id)


@retry_on_locked(rollback_session=False)
def _modify_job(job_id, **changes):
    _scheduler.modify_job(job_id, **changes)


def remove_job_if_exists(job_id) -> bool:
    """Remove a jobstore job, retrying on lock contention; False if it wasn't there.

    "If exists" covers the scheduler not existing either. A job cannot be present when
    nothing is running, and callers on a scheduler-less app (a test app, an early-startup
    path) were getting an AttributeError out of a function whose whole contract is that a
    missing job is fine."""
    if _scheduler is None:
        return False
    try:
        _remove_job(job_id)
        return True
    except JobLookupError:
        return False


# APScheduler 3.11.2's _process_jobs() guards only its get_due_jobs() read. The jobstore
# write it makes after handing a job to a worker (update_job for a recurring job,
# remove_job for a one-shot) is unguarded, and _main_loop() has no try around
# _process_jobs(), so any exception there ends the loop thread while scheduler.running
# stays True - only shutdown() clears it. Measured on this box with the app's own pragmas:
# a write lock held 14s across that bookkeeping raised "database is locked" on the DELETE,
# left running=True with the thread dead, and a job registered afterwards never ran
# (dev/changelog/1114). The two subclasses below answer that in layers: the store retries
# the write the way every other jobstore write in this module already does, and the
# scheduler keeps its loop alive through whatever still gets past that, and says so. Both
# override private members, which is one of the reasons APScheduler is pinned <4.0
# (CLAUDE.md §Environment); the test harness leans on _executors the same way.

class _RetryingJobStore(SQLAlchemyJobStore):
    """The jobstore, with the two writes APScheduler makes on its own retried on lock
    contention past busy_timeout - the same rule _add_job/_remove_job apply to ours."""

    @retry_on_locked(rollback_session=False)
    def update_job(self, job):
        super().update_job(job)

    @retry_on_locked(rollback_session=False)
    def remove_job(self, job_id):
        super().remove_job(job_id)


class _GuardedScheduler(BackgroundScheduler):
    """BackgroundScheduler whose loop survives a failed pass and reports a dead one.

    A pass that fails after dispatching is retried on the jobstore retry interval, the
    way APScheduler already retries a failed get_due_jobs(). The write that failed was
    never made, so the next pass sees the same due jobs: a job handed to a worker just
    before the failure can run a second time. That is accepted and said in the alert -
    a recording start is protected by its ownership claim (dev/changelog/987), a stop of
    a recording already stopped is a no-op, and a sync still running is refused by
    admission - because the alternative is the thread dying and nothing ever firing again.
    """

    def _process_jobs(self):
        try:
            return super()._process_jobs()
        except Exception as exc:
            if self.state == STATE_STOPPED:
                # shutdown() flips the state before it takes the jobstore lock, so a pass
                # already past its dispatch finds remove_job() looking only at pending jobs
                # and raising JobLookupError. Nothing is lost: the loop is ending anyway.
                log.info('Scheduler pass interrupted by shutdown after dispatching (%s: %s)',
                         type(exc).__name__, exc)
                return None
            log.error('Scheduler pass failed after dispatching its jobs; the loop continues '
                      'and retries in %ss', self.jobstore_retry_interval,
                      exc_info=True, extra={'already_alerted': True})
            _alert_from_scheduler_thread(
                'SCHEDULER_PASS_FAILED',
                title='A scheduler pass failed after starting its jobs',
                body=(f'The scheduler could not record the next run times after starting '
                      f'the jobs that were due ({type(exc).__name__}: {exc}). The loop is '
                      f'still running and will try again in {self.jobstore_retry_interval}s. '
                      'A job that started just before the failure may run a second time on '
                      'that retry: a recording start or stop is safe to repeat, and a sync '
                      'that is still running is refused, but check the jobs that were due '
                      'at this time.'))
            return self.jobstore_retry_interval

    def _main_loop(self):
        try:
            super()._main_loop()
        except BaseException:
            log.critical('The scheduler thread has exited; nothing scheduled will fire until '
                         'ChannelBin restarts', exc_info=True, extra={'already_alerted': True})
            _alert_from_scheduler_thread(
                'SCHEDULER_STOPPED',
                title='The scheduler has stopped',
                body=('The scheduler thread exited on an error. Scheduled recordings will '
                      'not start or stop, and account syncs, EPG refreshes, health check '
                      'windows and the nightly jobs will not run, until ChannelBin restarts. '
                      'The error is in the log. This alert clears itself when the scheduler '
                      'starts again.'),
                source='scheduler')
            raise


# True once the process has been told to stop (run.py's signal handler). After the main
# thread exits, Python closes every thread pool to new work while the scheduler's daemon
# thread is still running, so a job that comes due in that window cannot be handed to a
# worker and APScheduler logs it at ERROR (dev/docs/BUGS.md 2026-11-16, dev/changelog/1591).
_stopping = False


def stop_taking_work():
    """Stop the scheduler dispatching, without waiting on it. Safe in a signal handler:
    pause() sets the scheduler's state and tells its listeners, touching no database and
    taking only the listener and logging locks, both re-entrant and neither held across
    I/O by a pass. shutdown() takes the jobstore lock and joins the loop thread, and would
    hold a restart behind a pass that is waiting on a locked database. A paused scheduler's next pass
    returns before reading the jobstore, so nothing due is submitted and nothing is lost:
    the jobs are persisted and the next start fires what is overdue."""
    global _stopping
    _stopping = True
    scheduler = _scheduler
    if scheduler is not None and scheduler.running:
        scheduler.pause()


class _StoppingSubmitFilter(logging.Filter):
    """A pass already past its pause check when the stop arrived can still fail to submit.
    That is the stop itself, not a fault: keep the line, at INFO and with no traceback, so
    it raises no alert. Any other record, and this one while running, passes untouched."""

    def filter(self, record):
        if (_stopping and record.levelno >= logging.ERROR
                and str(record.msg).startswith('Error submitting job')):
            record.levelno = logging.INFO
            record.levelname = logging.getLevelName(logging.INFO)
            record.msg = 'Not started, ChannelBin is stopping: ' + str(record.msg)
            record.exc_info = None
            record.exc_text = None
        return True


logging.getLogger('apscheduler.scheduler').addFilter(_StoppingSubmitFilter())


def _alert_from_scheduler_thread(alert_type, title, body, source=None):
    """Raise an alert from the loop thread, which has no app context of its own.

    Best-effort by design: this runs on the one thread the app cannot afford to lose to
    a second failure, so a failed alert write is logged and nothing more.
    """
    if _app is None:
        return
    try:
        with _app.app_context():
            from .alerts import create_alert
            create_alert(alert_type, title=title, body=body, source=source)
    except Exception:
        log.warning('Could not raise %s from the scheduler thread', alert_type, exc_info=True)


def scheduler_is_live() -> bool:
    """True only if the scheduler exists, was started, and its loop thread is alive.

    scheduler.running is a state flag that only shutdown() clears, so it stays True after
    the loop thread has died. The thread is the fact; this is what readiness and the
    dashboard ask (dev/changelog/1114). After a clean shutdown() the attribute is deleted
    and falls back to the class-level None, which reads as not live, as it should.
    """
    scheduler = _scheduler
    if scheduler is None or not scheduler.running:
        return False
    thread = getattr(scheduler, '_thread', None)
    return thread is not None and thread.is_alive()


def _pid_is_alive(pid: int) -> bool:
    """Best-effort liveness check via signal 0 (sends nothing, just probes the pid)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just owned by another user
    return True


def _claim_singleton_pidfile(pidfile_path: str):
    """Single-writer guard for the live scheduler + startup recovery pass.

    Returns the pid of another live process already holding pidfile_path, or None after
    claiming it for this process (including reclaiming a stale file left by a process
    that is no longer running - the normal case on every clean restart). Not a hard lock
    (no flock/O_EXCL): the hazard this guards against is a second create_app(
    start_scheduler=True) call made long after the first is already running - e.g. an
    ad-hoc diagnostic script against production (dev/docs/BUGS.md 2026-08-14) - not two
    processes racing to start at the same instant.
    """
    try:
        with open(pidfile_path, 'r') as f:
            other_pid = int(f.read().strip())
    except (OSError, ValueError):
        other_pid = None

    if other_pid and other_pid != os.getpid() and _pid_is_alive(other_pid):
        return other_pid

    os.makedirs(os.path.dirname(pidfile_path), exist_ok=True)
    with open(pidfile_path, 'w') as f:
        f.write(str(os.getpid()))
    return None


def release_pidfile():
    """Best-effort cleanup on graceful shutdown. Not required for correctness - a stale
    pidfile from a crash is already handled by the liveness check in
    _claim_singleton_pidfile - just keeps the file from lingering after a clean stop."""
    if _app is None:
        return
    pidfile_path = _app.config.get('PIDFILE_PATH')
    if not pidfile_path:
        return
    try:
        with open(pidfile_path, 'r') as f:
            if int(f.read().strip()) == os.getpid():
                os.remove(pidfile_path)
    except (OSError, ValueError):
        pass


def init_scheduler(app):
    global _scheduler, _app
    _app = app

    # Refuse loudly rather than silently double-running startup recovery: a second live
    # process (this same guard's motivating incident was an ad-hoc diagnostic script's bare
    # create_app() call against production - dev/docs/BUGS.md 2026-08-14) would otherwise
    # get its own BackgroundScheduler + resume_in_progress_recordings() pass against the
    # SAME database, which can steal an actively-recording segment and would double-fire
    # every future scheduled job. This process still serves requests - it just doesn't run
    # background jobs.
    pidfile_path = app.config.get('PIDFILE_PATH')
    other_pid = _claim_singleton_pidfile(pidfile_path) if pidfile_path else None
    if other_pid is not None:
        log.error(
            'init_scheduler: refusing to start - pid %d already holds %s. This process will '
            'keep serving requests but will not start a scheduler or run startup recovery.',
            other_pid, pidfile_path, extra={'already_alerted': True})
        with app.app_context():
            from .alerts import create_alert
            create_alert(
                'SECOND_INSTANCE_DETECTED',
                title='A second live instance was refused startup recovery',
                body=(f'This process detected another live instance (pid {other_pid}) already '
                      f'holding {pidfile_path} and refused to start its own scheduler or run '
                      'startup recovery, to avoid duplicating in-progress recordings and '
                      'scheduled jobs against the same database.'),
                source='startup:second-instance-detected',
            )
        return

    # Past the pidfile claim, so this process is the one that owns startup recovery - which
    # is exactly the licence the spool sweep needs, since it deletes by directory listing and
    # cannot tell a dead process's leftover from a live process's open spool. It ran from
    # create_app() until dev/changelog/967, where every second app build against the real
    # config destroyed a running capture's diagnostics. Before resume_in_progress_recordings
    # below, which opens the spools this must not touch.
    from .recorder import sweep_stale_stderr_spools
    sweep_stale_stderr_spools(app)

    # The URI must come from app.config, never a fresh load_config(): create_app()
    # already resolved it (from config.yaml, or from config_overrides under a test app),
    # and reading config.yaml again here would point the jobstore at the production DB
    # while the ORM used the test's temp one - which is exactly how test runs came to
    # write jobs into the live dvr.db (dev/docs/BUGS.md 2026-07-18).
    #
    # Built as an explicit engine (not url=) so we can attach the same WAL + busy_timeout +
    # cache_size + journal_size_limit pragmas as the main Flask-SQLAlchemy engine - otherwise
    # this jobstore's connections use SQLite's fail-fast defaults (busy_timeout=0)
    # and this near-constant writer becomes the main source of lock errors. journal_size_limit
    # matters here for the same reason: it is per-connection, so a WAL bounded on the other
    # two engines would still be unbounded whenever this one happened to do the commit.
    jobstore_engine = create_engine(app.config['SQLALCHEMY_DATABASE_URI'])
    configure_sqlite_pragmas(
        jobstore_engine,
        cache_size_mb=app.config['SQLITE_CACHE_SIZE_MB'],
        wal_size_limit_mb=app.config['SQLITE_WAL_SIZE_LIMIT_MB'])
    job_store = _RetryingJobStore(engine=jobstore_engine)

    _scheduler = _GuardedScheduler(
        jobstores={'default': job_store},
        timezone='UTC',
        # misfire_grace_time: None = always fire missed jobs, no ceiling
        job_defaults={'misfire_grace_time': None},
    )
    _scheduler.start()
    log.info('APScheduler started')

    # The loop is back, which is the only thing that ends the condition a standing
    # SCHEDULER_STOPPED row describes (the clearing path its self_clearing flag promises).
    with app.app_context():
        from .alerts import SCHEDULER_STOPPED, dismiss_open_alerts
        dismiss_open_alerts(SCHEDULER_STOPPED, 'scheduler')

    cut_off = resume_in_progress_recordings(app)
    from .stream_check import recover_at_startup as recover_stream_checks
    recover_stream_checks(app)
    schedule_all_account_syncs(app)
    schedule_all_epg_source_refreshes(app)
    schedule_all_provider_lineup_refreshes(app)
    retry_cut_off_refreshes(cut_off)
    schedule_config_backup(app)
    schedule_recording_retention(app)
    schedule_db_maintenance(app)
    schedule_check_window_jobs(app)
    schedule_logo_cache_job(app)
    schedule_index_janitor(app)
    schedule_storage_dirs_check(app)
    schedule_account_stats_fold(app)
    schedule_host_resolve_check(app)
    schedule_epg_source_expiry_check(app)
    schedule_account_expiry_check(app)
    schedule_unarmed_start_check(app)
    schedule_auto_rule_sweep(app)
    schedule_output_categories_refresh(app)
    schedule_sports_worker(app)
    schedule_group_deletes()
    schedule_lineup_conversions()

    # One-shot reconcile of every group's format state (auto-disable mismatched members /
    # re-enable conforming ones). Runs after migrations so schema-v6 columns exist.
    from .channel_groups import sweep_all_groups
    sweep_all_groups(app)


def schedule_recording(app, recording_id: int, start_time: datetime, stop_time: datetime):
    """Register start and stop jobs for a recording."""
    _add_job(
        func=_start_job,
        trigger='date',
        run_date=start_time,
        args=[recording_id],
        id=f'start_{recording_id}',
        replace_existing=True,
    )
    _add_job(
        func=_stop_job,
        trigger='date',
        run_date=stop_time,
        args=[recording_id],
        id=f'stop_{recording_id}',
        replace_existing=True,
    )
    from .config import load_config
    cfg = load_config()
    _schedule_precheck_job(recording_id, start_time, cfg)
    _schedule_game_check_job(recording_id, start_time, cfg)
    log.info('Scheduled recording %d: start=%s stop=%s', recording_id, start_time, stop_time)


def missing_starts(recording_ids) -> set:
    """The ids among `recording_ids` with no start_<id> job: a SCHEDULED recording in that state
    will not start on its own. Every wait (a slot, a conversion, a raise) re-arms start_<id>, so
    a held start still has one. A start running right now has none either and is left out: its
    job came off when it fired, and it re-arms itself if it has to wait. Empty when the
    scheduler is not live, which could arm nothing. One jobstore read per id."""
    if not recording_ids or not scheduler_is_live():
        return set()
    with _starts_in_flight_lock:
        running = set(_starts_in_flight)
    return {rid for rid in recording_ids
            if rid not in running and _scheduler.get_job(f'start_{rid}') is None}


def rearm_missing_start(recording_id: int, now: datetime = None) -> bool:
    """Arm a recording found SCHEDULED with no start job at its own times, and say so on it.
    True when it was armed. A start already passed fires at once, as a restart's sweep starts
    a missed one. One whose window is over is left as it is: only a restart's sweep ends a
    missed recording. The job is asked about again here, after the row: a caller's own check
    may be minutes old, and a start that fired since, or an edit that re-armed it, has a job
    again or has left SCHEDULED. The one home of this repair (dev/changelog/1739, 1757): the
    sports pass and the periodic check both call it."""
    from . import db
    from .database import (REC_STATUS_SCHEDULED, RECORDING_START_REARMED, Recording,
                           add_recording_event)
    from .db_utils import retry_on_locked
    from .fmt_utils import iso_seconds_or_none
    from .tz_utils import format_local
    now = now or datetime.utcnow()
    rec = db.session.get(Recording, recording_id, populate_existing=True)
    state = (rec.status, rec.start_time, rec.stop_time) if rec is not None else None
    db.session.rollback()
    if state is None or state[0] != REC_STATUS_SCHEDULED or state[2] <= datetime.utcnow():
        return False
    if not missing_starts([recording_id]):
        return False
    _status, start, stop = state
    try:
        schedule_recording(_app, recording_id, start, stop)
    except Exception:
        log.warning('Recording %d: still has nothing armed to start it; the next check tries '
                    'again', recording_id, exc_info=True, extra={'recording_id': recording_id})
        return False
    when = ('now, its start time having passed' if start <= now
            else f'at {format_local(start, "day_datetime")}')
    detail = f'Found with nothing armed to start it, so ChannelBin armed it again: it starts {when}.'

    @retry_on_locked()
    def _note_rearmed_and_commit():
        if db.session.get(Recording, recording_id) is None:
            db.session.rollback()
            return
        add_recording_event(recording_id, RECORDING_START_REARMED, detail=detail,
                            extra={'start': iso_seconds_or_none(start),
                                   'stop': iso_seconds_or_none(stop)})
        db.session.commit()

    _note_rearmed_and_commit()
    log.info('Recording %d: had nothing armed to start it; armed again', recording_id,
             extra={'recording_id': recording_id})
    return True


def unschedule_recording(recording_id: int):
    # A cancel, a delete or an edit ends whatever retry a raised job had armed, and the
    # count with it: a later raise on this id is a first raise again, with its own alert.
    _clear_job_error('start', recording_id)
    _clear_job_error('stop', recording_id)
    for job_id in (f'start_{recording_id}', f'stop_{recording_id}', f'precheck_{recording_id}',
                   f'gamecheck_{recording_id}', f'retry_{recording_id}', f'resume_{recording_id}'):
        remove_job_if_exists(job_id)
    _release_unstarted_seat(recording_id)


def _release_unstarted_seat(recording_id: int):
    """Give back a connection seat held by a recording nothing is capturing. A start that
    raised after taking its seat leaves the row SCHEDULED and seated while the start is tried
    again; a cancel, a delete or an edit in those minutes removes the retry, and the seat
    would then be counted until the process restarted. A recording with live state is left
    alone: its own teardown gives the seat back. A start in flight that has not registered
    yet loses the seat here and asserts it again after its claim
    (recorder._hold_seat_after_claim)."""
    from . import connection_limits, recorder
    if recorder.has_live_state(recording_id):
        return
    if connection_limits.release_holder('recording', recording_id):
        log.info('Recording %d: gave back a connection seat it held with nothing capturing',
                 recording_id, extra={'recording_id': recording_id})


def unschedule_recording_resumes(recording_id: int):
    """Remove the two jobs that would bring a capture back - the dead-stream retry and the
    deferred resume - for a recording whose capture has just ended. The stop path's half of
    unschedule_recording: the stop job is the one firing, so it is left alone
    (dev/changelog/1242)."""
    for job_id in (f'retry_{recording_id}', f'resume_{recording_id}'):
        remove_job_if_exists(job_id)


def schedule_dead_stream_retry(recording_id: int, run_date: datetime):
    """Register/replace the one-shot retry_<id> job: dead-stream fast-fail backoff
    (CLAUDE.md Product Principle 2, app/watchdog.py::WatchdogThread._schedule_dead_stream_retry).
    Persists in the same jobstore as every other per-recording job, so it survives an app
    restart on its own (misfire_grace_time=None fires it immediately if overdue) - RETRYING is
    still in RESTART_BLOCKING_STATUSES as a belt-and-suspenders default regardless. Cancelled by
    unschedule_recording like every other per-recording job - no bespoke cancel path needed.

    No-ops (with a warning) if the scheduler isn't running - same defensive shape as
    remove_job_if_exists. A live production app always has one by the time any recording can
    reach RETRYING; this guard exists for test apps built with start_scheduler=False."""
    if _scheduler is None:
        log.warning('schedule_dead_stream_retry: no scheduler running, retry_%d not registered',
                    recording_id)
        return
    _add_job(
        func=_dead_stream_retry_job,
        trigger='date',
        run_date=run_date,
        args=[recording_id],
        id=f'retry_{recording_id}',
        replace_existing=True,
    )


def _dead_stream_retry_job(recording_id):
    with _app.app_context():
        from .recorder import fire_dead_stream_retry
        fire_dead_stream_retry(_app, recording_id)


def _schedule_precheck_job(recording_id: int, start_time: datetime, cfg: dict):
    """Register precheck_<id> at start_time - pre_check.lead_minutes (DESIGN-prerecord-
    checks.md §3). Registered unconditionally, enabled-or-not - the enable decision happens
    at fire time from a fresh load_config(), same runtime-read pattern as the retention job,
    so toggling the feature applies to already-scheduled recordings with no job surgery. If
    the lead has already passed, register at now instead - the margin guard inside
    run_pre_check decides at fire time whether it's still viable."""
    lead = cfg.get('channel_testing', {}).get('pre_check', {}).get('lead_minutes', 15)
    run_date = start_time - timedelta(minutes=lead)
    now = datetime.utcnow()
    if run_date < now:
        run_date = now
    _add_job(
        func=_precheck_job,
        trigger='date',
        run_date=run_date,
        args=[recording_id],
        id=f'precheck_{recording_id}',
        replace_existing=True,
    )


def _precheck_job(recording_id):
    with _app.app_context():
        from .channel_tester import run_pre_check
        run_pre_check(_app, recording_id)


def reschedule_precheck(recording_id: int, run_date: datetime):
    """Re-register precheck_<id> at a new run_date - used by run_pre_check's tester-busy
    retry (DESIGN-prerecord-checks.md §3 step 4). replace_existing=True keeps one pending
    retry job under the same teardown id, so unschedule_recording still removes it."""
    _add_job(
        func=_precheck_job,
        trigger='date',
        run_date=run_date,
        args=[recording_id],
        id=f'precheck_{recording_id}',
        replace_existing=True,
    )


def _schedule_game_check_job(recording_id: int, start_time: datetime, cfg: dict):
    """Register gamecheck_<id> at start_time - game_check.lead_minutes (app/game_check.py,
    dev/changelog/1805). Registered for every recording, as precheck_<id> is: whether the
    recording is of a game, and whether the check is on, is decided when it fires, so a
    recording linked to a game after it was scheduled is checked too. A lead already passed
    registers it at now; the margin guard decides whether it is still viable."""
    from .game_check import settings
    lead = settings(cfg)['lead_minutes']
    run_date = max(start_time - timedelta(minutes=int(lead)), datetime.utcnow())
    reschedule_game_check(recording_id, run_date)


def _game_check_job(recording_id):
    # A thread of its own: one pass can hold the tester for several minutes, and the
    # scheduler's pool is what starts recordings.
    threading.Thread(target=_run_game_check_logged, args=(recording_id,), daemon=True,
                     name=f'game-check-{recording_id}').start()


def _run_game_check_logged(recording_id):
    """run_game_check on its thread, a raise logged where the log and its alerts see it rather
    than lost to stderr (the bare-thread case dev/changelog/722 fixed for Test now)."""
    from .channel_tester import run_game_check
    try:
        run_game_check(_app, recording_id)
    except Exception:
        log.exception('Recording %d: its game check raised', recording_id,
                      extra={'recording_id': recording_id})


def reschedule_game_check(recording_id: int, run_date: datetime):
    """(Re-)register gamecheck_<id> at run_date: its first pass, a tester-busy retry, or the
    last pass before the start. replace_existing keeps one pending job under the id
    unschedule_recording removes."""
    _add_job(
        func=_game_check_job,
        trigger='date',
        run_date=run_date,
        args=[recording_id],
        id=f'gamecheck_{recording_id}',
        replace_existing=True,
    )


def reschedule_recording_start(recording_id: int, run_date: datetime):
    """Re-register start_<id> at a new run_date - used when start_recording defers itself
    because a live mp4 conversion is running (recording.post_process.collision_policy ==
    'wait'; DESIGN-concurrency.md's precedence doctrine extended to conversion CPU/disk
    contention). Same shape as reschedule_precheck above: replace_existing=True keeps this
    under the id unschedule_recording already tears down, and each retry re-enters
    start_recording, so the collision check re-runs fresh."""
    _add_job(
        func=_start_job,
        trigger='date',
        run_date=run_date,
        args=[recording_id],
        id=f'start_{recording_id}',
        replace_existing=True,
    )


def reschedule_recording_resume(recording_id: int, run_date: datetime):
    """Re-arm resume_<id> - used when resume_recording defers itself because every
    connection slot on the account is held by another recording (dev/changelog/854).

    Its own job id rather than a reuse of start_<id>: that one targets start_recording,
    which refuses anything not SCHEDULED, and a resuming recording is PAUSED, RETRYING or
    IN_PROGRESS. Torn down by unschedule_recording alongside every other per-recording
    job, so a cancel during the wait leaves nothing armed.

    No-ops (with a warning) if no scheduler is running - same defensive shape as
    schedule_dead_stream_retry, for test apps built with start_scheduler=False."""
    if _scheduler is None:
        log.warning('reschedule_recording_resume: no scheduler running, resume_%d not registered',
                    recording_id)
        return
    _add_job(
        func=_resume_job,
        trigger='date',
        run_date=run_date,
        args=[recording_id],
        id=f'resume_{recording_id}',
        replace_existing=True,
    )


def _resume_job(recording_id):
    with _app.app_context():
        from .recorder import resume_recording
        resume_recording(_app, recording_id)


def reschedule_recording_stop(recording_id: int, run_date: datetime):
    """Re-register stop_<id> alone at run_date - what a manual resume restores, and what a
    new end on a running recording moves. Both used to call schedule_recording(), which also
    re-armed start_<id> at a start time already passed, so each fired a start that refused
    itself as already IN_PROGRESS, and a pre-check that skipped itself as not SCHEDULED
    (dev/changelog/1242, 1677). Same shape as reschedule_recording_start above."""
    _add_job(
        func=_stop_job,
        trigger='date',
        run_date=run_date,
        args=[recording_id],
        id=f'stop_{recording_id}',
        replace_existing=True,
    )


def _register_stop_job(rec):
    """Register/replace the date-triggered job that fires _stop_job at rec.stop_time."""
    reschedule_recording_stop(rec.id, rec.stop_time)


# A shortfall under this is the ordinary cost of restarting the service within a minute
# of a recording's stop time, not an outage worth waking anyone for. Same threshold and
# same reasoning as RECORDING_STARTED_LATE / RECORDING_STOPPED_EARLY in app/recorder.py.
# The event is written either way - only the alert is gated.
_OUTAGE_ALERT_MIN_SECONDS = 60


def _report_capture_lost_to_outage(rec, stopped_at):
    """Say out loud that the service was down when this recording's stop time passed.

    Reaching the past-stop-time branch of resume_in_progress_recordings() *is* the proof:
    had the app been running, the stop job would have fired at stop_time and finished the
    recording normally. So capture ended when the app died, and everything between then
    and stop_time was never recorded. That used to be reported as a bare "missing 26%"
    percentage with nothing anywhere naming the cause, which is the silent-degradation
    case Product Principle 1 exists for (dev/docs/BUGS.md 2026-08-17).

    Deliberately does NOT touch the missing-content figure itself - the DIAGNOSTICS
    capture_health measurement is correct and stays exactly as it is. This adds the "why"
    beside it, nothing else. Caller must hold an app context.
    """
    from . import db
    from .database import CAPTURE_LOST_TO_OUTAGE, RecordingSegment, add_recording_event
    from .fmt_utils import fmt_duration_phrase

    if stopped_at is None:
        # Nothing was left open (the crash landed between segments), so the last closed
        # segment's own end is when capture stopped.
        stopped_at = db.session.query(db.func.max(RecordingSegment.ended_at)).filter(
            RecordingSegment.recording_id == rec.id).scalar()
    if stopped_at is None or rec.stop_time is None:
        return

    uncaptured = (rec.stop_time - stopped_at).total_seconds()
    if uncaptured <= 0:
        return   # capture reached the scheduled end; the outage cost this recording nothing

    noticed_after = (datetime.utcnow() - stopped_at).total_seconds()
    lost_phrase = fmt_duration_phrase(uncaptured)
    detail = (f'The service was not running when this recording\'s stop time passed, so '
              f'capture ended early: the last {lost_phrase} of the scheduled window was '
              f'never recorded. Capture stopped {fmt_duration_phrase(noticed_after)} '
              f'before the service came back up and found this recording still open.')

    log.warning('Recording %d: %.0fs of the scheduled window was never captured - the '
                'service was down from %s until now', rec.id, uncaptured, stopped_at)

    rec_id = rec.id   # never read the ORM object inside the retry unit: a rollback expires it

    @retry_on_locked()
    def _log_outage_and_commit():
        add_recording_event(
            rec_id, CAPTURE_LOST_TO_OUTAGE, detail=detail,
            extra={'uncaptured_seconds': round(uncaptured, 1),
                   'capture_stopped_at': stopped_at.isoformat(),
                   'noticed_after_seconds': round(noticed_after, 1)})
        db.session.commit()

    _log_outage_and_commit()

    if uncaptured >= _OUTAGE_ALERT_MIN_SECONDS:
        from .alerts import create_alert
        create_alert(
            'CAPTURE_LOST_TO_OUTAGE',
            title=f'Recording #{rec.id} lost {lost_phrase} - service was down',
            body=(f'"{rec.name}" was still recording when the service stopped running, and '
                  f'nothing was back up by the time its stop time passed. {detail}'),
            source=f'recording:{rec.id}:capture-lost-to-outage',
            recording_id=rec.id,
        )


def resume_in_progress_recordings(app):
    """Called once at startup. Resumes crashed recordings and re-registers future ones.

    Each DB mutate+commit unit below is wrapped in a small retry_on_locked-decorated
    helper so a transient lock (very unlikely at startup, but possible if a jobstore
    write races in) is retried by redoing the mutation - not just the bare commit,
    since a rolled-back session expires pending attribute changes. Side effects
    (thread starts, scheduler.add_job) always happen after their commit succeeds,
    never inside a retried block.
    """
    with app.app_context():
        from . import db
        from .database import (
            Recording, RECORDING_RESUMED, RECORDING_FAILED, Account,
            add_recording_event,
            REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED,
            REC_STATUS_RETRYING,
            REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
            REC_STATUS_FAILED,
            FAILURE_SOURCE_MISSING, FAILURE_CONVERSION_FAILED, FAILURE_MISSED_AT_STARTUP,
            FAILURE_START_ERROR, RECORDING_JOB_ERROR, RecordingEvent,
            ACCOUNT_STATUS_SYNCING, ACCOUNT_STATUS_ERROR, ACCOUNT_STATUS_UNSYNCED,
            SYNC_LOG_CANCELLED,
        )
        from .recorder import (resume_recording, stop_recording,
                               close_open_segment_after_unclean_stop, OPEN_SEG_REFUSED,
                               close_segments_left_open_on_ended_recordings)
        from .concatenator import do_concatenation, run_postprocess_claimed
        from .accounts import finalize_sync_state, refreshing_here, syncing_here
        from .restart_resume import MAX_CUT_OFF, recover_checks
        import threading

        @retry_on_locked()
        def _reset_stuck_accounts():
            # Reset any accounts stuck in SYNCING from a previous run - no sync
            # thread is alive at startup so these states are always orphaned.
            # UNSYNCED means "never synced" (account_detail.html renders it as
            # "Never synced. Nothing has been imported from this account yet.");
            # an account that has synced before goes to ERROR instead, so the
            # interruption is loud but the previously-imported data isn't
            # misreported as never having existed (CLAUDE.md "one flag, one
            # meaning"). last_sync_at is set only on a genuine successful sync
            # (app/accounts.py::_mark_success_and_commit), so it is a recorded
            # fact, not an inference.
            # One whose missed job fired as the scheduler started is syncing right now. The rows
            # are read before the locks, so a sync that began in between is seen by its lock.
            stuck_accounts = [acc for acc in Account.query.filter_by(status=ACCOUNT_STATUS_SYNCING).all()
                              if not syncing_here(acc.id)]
            for acc in stuck_accounts:
                resumed_status = (ACCOUNT_STATUS_ERROR if acc.last_sync_at is not None
                                  else ACCOUNT_STATUS_UNSYNCED)
                log.info('Account %d (%s) was SYNCING at startup - resetting to %s',
                         acc.id, acc.name, resumed_status)
                finalize_sync_state(
                    acc.id, resumed_status, SYNC_LOG_CANCELLED,
                    account_message='Sync interrupted by service restart',
                    log_message=_SYNC_CUT_OFF,
                )
            found = [(acc.id, acc.sync_enabled) for acc in stuck_accounts]
            if stuck_accounts:
                db.session.commit()
            return found

        stuck = _reset_stuck_accounts()
        accounts_cut_off = {aid for aid, _on in stuck}
        accounts_owed = [aid for aid, on in stuck if on and not _syncs_keep_being_cut_off(aid)]
        # A safety net for rows nothing else would close; failing it must not stop the
        # crashed captures below from being resumed.
        try:
            close_segments_left_open_on_ended_recordings()
        except SQLAlchemyError:
            log.exception('Could not close segments left open on ended recordings at startup')

        @retry_on_locked()
        def _clear_stale_source_refreshes():
            # Same reasoning as the stuck accounts above: no refresh thread survives a
            # restart, so every stamp this process did not set is orphaned, and one left set
            # would make the restart guard refuse forever (tools/check_busy.py).
            from .database import EpgSource
            stale = [s for s in EpgSource.query.filter(EpgSource.refresh_started_at.isnot(None)).all()
                     if not refreshing_here(s.id)]
            for source in stale:
                source.refresh_started_at = None
                source.cut_off_in_row += 1
            if stale:
                log.warning('Cleared %d EPG source refresh(es) interrupted by the restart',
                            len(stale))
            found = [(s.id, s.enabled and s.cut_off_in_row < MAX_CUT_OFF, s.owner_account_id)
                     for s in stale]
            db.session.commit()
            return found

        # Each interrupted source then gets the outcome the refresh never wrote: its import
        # may have deleted its window and stopped partway through the inserts, and with
        # only the stamp cleared the card kept the previous refresh's OK beside a guide
        # that stops partway through the window (dev/docs/BUGS.md 2026-10-26). Outside the
        # closure above: it raises an alert, and every commit of its own.
        from .accounts import report_refresh_interrupted
        cut_off_sources = _clear_stale_source_refreshes()
        for source_id, _again, _owner in cut_off_sources:
            report_refresh_interrupted(source_id)
        # A source refreshed inside its account's sync comes back with that sync.
        cut_off = CutOffRefreshes(
            accounts=accounts_owed,
            sources=[sid for sid, again, owner in cut_off_sources
                     if again and owner not in accounts_cut_off])

        @retry_on_locked()
        def _clear_stale_postprocess_waits():
            # postprocess_waiting_since says a post-processing chain is parked waiting on
            # another recording, and it is read by a process that cannot see this one
            # (tools/check_busy.py). No such chain survives a restart - the thread is gone
            # and any suspended conversion ffmpeg died with it - so every stamp present at
            # startup is orphaned, and one left set would tell the restart guard a working
            # recording is idle for the rest of its life (dev/changelog/952). Cleared before
            # any resume below re-parks a row and legitimately sets it again. All three
            # columns of the park go together through the one writer (dev/changelog/954).
            from .postprocessor import set_postprocess_wait
            stale = Recording.query.filter(
                Recording.postprocess_waiting_since.isnot(None)).all()
            for r in stale:
                log.info('Recording %d was parked waiting on recording "%s" at restart - '
                         'clearing the wait', r.id, r.postprocess_waiting_on_name)
                set_postprocess_wait(r, None)
            if stale:
                db.session.commit()

        _clear_stale_postprocess_waits()

        @retry_on_locked()
        def _record_event_and_commit(recording_id, event_type, detail=None):
            add_recording_event(recording_id, event_type, detail)
            db.session.commit()

        now = datetime.utcnow()

        # Case 1: was IN_PROGRESS when Flask died
        for rec in Recording.query.filter_by(status=REC_STATUS_IN_PROGRESS).all():
            if rec.stop_time <= now:
                log.warning(
                    'Recording %d was IN_PROGRESS and past stop_time → concatenating; the '
                    'service was not running when its stop time passed', rec.id)
                _record_event_and_commit(rec.id, RECORDING_RESUMED, 'Resuming to join the segments (past stop time)')
                # This branch used to go straight to concatenation, so a segment row left
                # open by an unclean stop stayed open forever - the recording detail page
                # then rendered it as still capturing, counting up, hours after the file
                # had been delivered (dev/docs/BUGS.md 2026-08-17). The window being over
                # is exactly why nothing else will ever close it.
                closed = close_open_segment_after_unclean_stop(rec.id)
                if closed.outcome == OPEN_SEG_REFUSED:
                    # Another live process owns this recording. Concatenating a file it is
                    # still writing would truncate the output and race its own finalize,
                    # so leave the row alone - the process that owns it will finish it.
                    # ERROR, marked already_alerted: the helper above raised the typed
                    # RECORDING_RESUME_REFUSED alert for this same condition, so the marker
                    # is what stops the second LOG_ERROR row. This used to be logged at
                    # WARNING to dodge that, which downgraded the log line to fix an alert
                    # problem - the level describes the log (dev/changelog/930).
                    log.error('Recording %d: not concatenating - segment %d is still being '
                              'written by another process', rec.id, closed.segment_number,
                              extra={'recording_id': rec.id, 'already_alerted': True})
                    continue
                _report_capture_lost_to_outage(rec, closed.stopped_at)
                threading.Thread(target=do_concatenation, args=(app, rec.id), daemon=True).start()
            else:
                log.info('Recording %d was IN_PROGRESS → resuming', rec.id)
                _record_event_and_commit(rec.id, RECORDING_RESUMED, 'Resuming mid-recording after service restart')
                resume_recording(app, rec.id)
                _register_stop_job(rec)

        # Case 1b: was PAUSED when Flask died
        for rec in Recording.query.filter_by(status=REC_STATUS_PAUSED).all():
            if rec.stop_time <= now:
                log.info('Recording %d was PAUSED and past stop_time → concatenating', rec.id)
                _record_event_and_commit(
                    rec.id, RECORDING_RESUMED,
                    'Joining a paused recording\'s segments (stop time passed at restart)',
                )
                threading.Thread(target=do_concatenation, args=(app, rec.id), daemon=True).start()
            else:
                log.info('Recording %d was PAUSED at restart → leaving as PAUSED', rec.id)
                _register_stop_job(rec)

        # Case 1b': was RETRYING (waiting out a dead-stream backoff) when Flask died. Without
        # this case the row's two persisted jobs both misfired on scheduler start and whichever
        # committed first decided the recording: stop_<id> joined what was captured, retry_<id>
        # failed it with no join (dev/changelog/988). stop_recording() is where both jobs now
        # land and where the join-or-give-up decision lives, so the sweep goes there too.
        for rec in Recording.query.filter_by(status=REC_STATUS_RETRYING).all():
            if rec.stop_time <= now:
                log.warning('Recording %d was RETRYING and past stop_time → joining what was '
                            'captured; the service was not running when its stop time passed',
                            rec.id)
                remove_job_if_exists(f'retry_{rec.id}')
                remove_job_if_exists(f'stop_{rec.id}')
                _record_event_and_commit(
                    rec.id, RECORDING_RESUMED,
                    'Ending a recording that was waiting to retry (stop time passed at restart)',
                )
                stop_recording(app, rec.id)
            else:
                # Re-registered rather than trusted to have survived in the jobstore: a row
                # left RETRYING with no retry job waits for nothing until its window closes.
                log.info('Recording %d was RETRYING at restart → leaving it waiting to retry',
                         rec.id)
                schedule_dead_stream_retry(rec.id, rec.next_retry_at or now)
                _register_stop_job(rec)

        # Case 1c: was CONVERTING when Flask died (e.g. restart.sh killed the conversion
        # ffmpeg - the origin of this whole feature). Nothing else resumes a CONVERTING row,
        # so this is the safety net. The restart-kill counts against the budget: increment
        # conversion_attempts first, and if that exhausts the budget mark FAILED (same
        # give-up path as the supervised loop) rather than resurrecting it forever.
        from .config import load_config as _load_config
        from .postprocessor import (is_conversion_active, conversion_finished,
                                    resume_after_conversion)
        from .database import CONVERSION_FAILED
        from . import alerts as _alerts
        _pp = _load_config()['recording']['post_process']
        _auto = _pp.get('auto_restart', True)
        _max_attempts = max(0, int(_pp.get('max_restart_attempts', 3) or 0))
        # Handed to case 1d below so it cannot pick the same row up a second time. The first
        # thing a relaunched do_postprocess() does is write ANALYZING, which is exactly what
        # 1d selects on - so a row resumed here reappears in 1d's query milliseconds later and
        # gets a second chain. Both then wait out the same collision window and spawn ffmpeg
        # on the same output, which is what this case's own is_conversion_active() guard is
        # for: that guard is checked once at entry and cannot see across a wait that lasts as
        # long as the recording being yielded to. Observed live on recording 17
        # (dev/changelog/951). Not a check-then-act race - both loops run in this one thread.
        resumed_here = set()
        for rec in Recording.query.filter_by(status=REC_STATUS_CONVERTING).all():
            ts_path = rec.output_path
            if is_conversion_active(rec.id):
                # A live conversion is already running for this id (shouldn't happen at
                # startup, but never launch a second ffmpeg on the same output).
                continue
            if conversion_finished(rec.id) and ts_path and os.path.exists(ts_path):
                # The conversion recorded finishing and output_path names its file: the
                # restart landed in the stretch after CONVERSION_DONE (source disposition,
                # a move that can take minutes, the sidecar, the script) and before the
                # COMPLETED write. Resume there. Reading output_path's extension instead
                # used to fail a finished recording as "source .ts missing"
                # (dev/changelog/1247).
                log.info('Recording %d was CONVERTING at restart with its conversion already '
                         'finished → finishing post-processing without converting again',
                         rec.id)
                resumed_here.add(rec.id)
                threading.Thread(target=resume_after_conversion, args=(app, rec.id),
                                 daemon=True).start()
                continue
            if not ts_path or not ts_path.endswith('.ts') or not os.path.exists(ts_path):
                log.warning('Recording %d was CONVERTING but source .ts is missing → marking FAILED', rec.id)

                @retry_on_locked()
                def _fail_missing_ts(rid=rec.id):
                    r = db.session.get(Recording, rid)
                    r.status = REC_STATUS_FAILED
                    r.completed_at = datetime.utcnow()
                    r.failure_reason = FAILURE_SOURCE_MISSING
                    add_recording_event(rid, CONVERSION_FAILED,
                                        'FAILED: source .ts missing at restart - cannot resume conversion')
                    db.session.commit()

                _fail_missing_ts()
                _alerts.create_alert('CONVERSION_FAILED', f'Conversion failed: {rec.name}',
                                     body='Source .ts missing at restart - cannot resume conversion.',
                                     source='scheduler', recording_id=rec.id)
                continue

            new_attempts = (rec.conversion_attempts or 0) + 1
            if _auto and _max_attempts > 0 and new_attempts > _max_attempts:
                log.info('Recording %d was CONVERTING but has exhausted its restart budget → marking FAILED', rec.id)

                @retry_on_locked()
                def _fail_exhausted(rid=rec.id, n=new_attempts):
                    r = db.session.get(Recording, rid)
                    r.status = REC_STATUS_FAILED
                    r.completed_at = datetime.utcnow()
                    r.conversion_attempts = n
                    r.failure_reason = FAILURE_CONVERSION_FAILED
                    add_recording_event(rid, CONVERSION_FAILED,
                                        f'FAILED: conversion budget exhausted after {n} attempt(s) '
                                        f'(interrupted by service restart)')
                    db.session.commit()

                _fail_exhausted()
                _alerts.create_alert('CONVERSION_FAILED', f'Conversion failed: {rec.name}',
                                     body=f'Restart budget exhausted after {new_attempts} attempts.',
                                     source='scheduler', recording_id=rec.id)
                continue

            log.info('Recording %d was CONVERTING at restart → resuming conversion (attempt %d)',
                     rec.id, new_attempts)

            @retry_on_locked()
            def _count_restart_kill(rid=rec.id, n=new_attempts):
                r = db.session.get(Recording, rid)
                r.conversion_attempts = n
                db.session.commit()

            _count_restart_kill()
            resumed_here.add(rec.id)
            # Under the live-chain claim, like every other launch of this chain. A resumed run
            # can park in the conversion collision wait for hours reading ANALYZING, and the
            # Retry-conversion route refuses only on that claim or a spawned ffmpeg - neither of
            # which existed for a bare do_postprocess() thread, so a Retry during the wait
            # started a second chain onto the same output (dev/changelog/988).
            threading.Thread(target=run_postprocess_claimed, args=(app, rec.id, ts_path),
                             daemon=True).start()

        # Case 1d: was CONCATENATING or ANALYZING when Flask died (crash, or a restart
        # killing the process mid-phase). Same safety net as CONVERTING above, and both
        # statuses take the same route because do_concatenation() is the one entry point
        # that can tell them apart: it asks committed_concat_output() and resumes at
        # post-processing when the output is already there, rather than re-running a
        # finished concat against segments that are gone.
        #
        # ANALYZING almost always has a committed output - that is what the status means -
        # but it is still asked rather than assumed, because a Retry after the output was
        # deleted genuinely does need a fresh concat. Unlike CONVERTING there is no
        # restart-attempts budget to exhaust in either case.
        from .concatenator import is_concat_active, committed_concat_output
        for rec in Recording.query.filter(
                Recording.status.in_((REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING))).all():
            if rec.id in resumed_here:
                # Case 1c launched this one moments ago and its chain wrote ANALYZING on the
                # way past; this is that write, not a stranded row.
                continue
            if is_concat_active(rec.id):
                # Same guard as the CONVERTING case above: a live chain already owns this
                # id, so relaunching would put a second ffmpeg on the same output.
                continue
            resuming_postprocess = committed_concat_output(rec) is not None
            phase = ('post-processing (the join is already complete)' if resuming_postprocess
                     else 'the join')
            log.info('Recording %d was %s at restart → resuming %s', rec.id, rec.status, phase)
            threading.Thread(
                target=do_concatenation, args=(app, rec.id),
                kwargs={'reason': f'Resuming {phase} after service restart'},
                daemon=True,
            ).start()

        # Post-processing alerts left standing over a recording that has since recovered.
        # Runs after the cases above so the rows they just re-launched are CONVERTING rather
        # than COMPLETED, and so the two that give up above keep the alert they just raised.
        from .postprocessor import reconcile_failure_alerts
        reconcile_failure_alerts()
        from .health_score import reconcile_recording_failing_alerts
        reconcile_recording_failing_alerts()

        # Case 2a: SCHEDULED but entirely missed (past stop_time) → mark FAILED
        import threading as _t

        @retry_on_locked()
        def _mark_expired_failed(expired_recs, start_errors):
            for rec in expired_recs:
                rec.status = REC_STATUS_FAILED
                rec.completed_at = now
                error = start_errors.get(rec.id)
                if error:
                    # The service was up for at least part of the window and the start
                    # raised: that is why it never started, not the restart that found it.
                    rec.failure_reason = FAILURE_START_ERROR
                    add_recording_event(
                        rec.id, RECORDING_FAILED,
                        f'Never started: its start hit an error inside ChannelBin, the last '
                        f'one "{error}", and its stop time had passed when the service '
                        'restarted')
                else:
                    rec.failure_reason = FAILURE_MISSED_AT_STARTUP
                    add_recording_event(rec.id, RECORDING_FAILED,
                                        'Recording missed entirely - stop time already passed at startup')
            if expired_recs:
                db.session.commit()

        expired = Recording.query.filter(
            Recording.status == REC_STATUS_SCHEDULED,
            Recording.stop_time <= now,
        ).all()
        # The last start error each one recorded, in one query; ascending id, so a later
        # event replaces an earlier one.
        start_errors = {}
        if expired:
            for ev in RecordingEvent.query.filter(
                    RecordingEvent.recording_id.in_([r.id for r in expired]),
                    RecordingEvent.event_type == RECORDING_JOB_ERROR,
            ).order_by(RecordingEvent.id).all():
                try:
                    extra = json.loads(ev.extra_data) if ev.extra_data else {}
                except ValueError:
                    extra = {}
                if extra.get('job') == 'start' and extra.get('error'):
                    start_errors[ev.recording_id] = extra['error']
        for rec in expired:
            log.info('Recording %d is SCHEDULED but past stop_time → marking FAILED', rec.id)
        _mark_expired_failed(expired, start_errors)
        # A row that was held behind a slot or a conversion when the process went down is
        # not waiting any more; every other way out of the wait clears the same two facts.
        from .recorder import end_capture_wait
        for rec in expired:
            end_capture_wait(rec.id)

        # Case 2b: SCHEDULED, past start_time but stop_time still in future → start now
        missed = Recording.query.filter(
            Recording.status == REC_STATUS_SCHEDULED,
            Recording.start_time <= now,
            Recording.stop_time > now,
        ).all()
        for rec in missed:
            missed_by = (now - rec.start_time).total_seconds()
            log.info('Recording %d missed start by %.0fs → starting now', rec.id, missed_by)
            # The persisted start_<id> job is overdue and misfire_grace_time is None, so
            # APScheduler dispatches it on its first pass - which init_scheduler triggers
            # by starting the scheduler immediately before this sweep runs. Dropping it here
            # means this sweep is the only starter in the ordinary case rather than one of
            # two; the claim inside start_recording is what covers the case where the job
            # already fired (dev/changelog/987).
            remove_job_if_exists(f'start_{rec.id}')
            _record_event_and_commit(
                rec.id, RECORDING_RESUMED,
                f'Started late by {missed_by:.0f}s after service restart',
            )
            _t.Thread(target=_start_watched, args=(app, rec.id), daemon=True).start()
            _register_stop_job(rec)

        # Case 3: future SCHEDULED recordings - re-register with scheduler
        future = Recording.query.filter(
            Recording.status == REC_STATUS_SCHEDULED,
            Recording.start_time > now,
        ).all()
        for rec in future:
            schedule_recording(app, rec.id, rec.start_time, rec.stop_time)

        # On-demand jobs: handle any that were RUNNING (mark CANCELLED, or auto-heal back to
        # SCHEDULED for a recurring job) or SCHEDULED
        from .database import (OnDemandTestJob, ChannelTest, TEST_STATUS_CANCELLED,
                               OD_JOB_STATUS_SCHEDULED)
        from .channel_tester import run_on_demand_test_job
        from .config import load_config
        ct_cfg = load_config().get('channel_testing', {})

        from .channel_tester import live_job_id

        @retry_on_locked()
        def _close_orphaned_channel_tests():
            # A channel_tests row is inserted before its ffmpeg probe spawns and closed when
            # the probe finishes, so a row still open at startup can only be one this restart
            # killed - no test thread survives a process exit. Nothing used to close them:
            # the row stayed open forever, shadowing the channel's real latest result and
            # rendering as a bare "Failed" with no reason, and it left the restart guard no
            # trustworthy signal to block on (dev/docs/BUGS.md 2026-08-18, dev/changelog/732).
            #
            # CANCELLED rather than FAILED, deliberately: health_score.py does not score a
            # cancelled test, so an interrupted probe must not apply the fail floor to a
            # channel nothing is wrong with - the same call the preempted-test path already
            # makes (dev/docs/BUGS.md 2026-07-20).
            # A check whose missed trigger fired as the scheduler started is running already.
            # The rows are read before the tester is asked, so one it opened since is seen.
            rows = ChannelTest.query.filter(ChannelTest.test_ended_at.is_(None)).all()
            live = live_job_id()
            orphaned = [t for t in rows if live is None or t.job_id != live]
            for test in orphaned:
                log.warning('ChannelTest %d (channel %d) was still running at restart - '
                            'closing as CANCELLED; its probe died with the previous process',
                            test.id, test.channel_id)
                test.test_ended_at = datetime.utcnow()
                test.status = TEST_STATUS_CANCELLED
                test.error_detail = 'Interrupted by service restart'
            if orphaned:
                db.session.commit()

        _close_orphaned_channel_tests()

        # A check caught RUNNING at startup was cut off by the restart, so it goes back to
        # SCHEDULED (recurring, or a kept one-off) or CANCELLED, and carries on in a while with
        # the channels it had left.
        recover_checks(ct_cfg)

        _unset = object()

        @retry_on_locked()
        def _update_ondemand_schedule(job_id, aps_job_id=_unset, next_run=_unset):
            job = db.session.get(OnDemandTestJob, job_id)
            if aps_job_id is not _unset:
                job.scheduler_job_id = aps_job_id
            if next_run is not _unset:
                job.scheduled_start_time = next_run
            db.session.commit()

        to_start_immediately = []
        for job in OnDemandTestJob.query.filter_by(status=OD_JOB_STATUS_SCHEDULED).all():
            if job.recurring and job.recur_paused:
                # Paused - no APScheduler job should exist; leave it that way across restarts.
                continue
            if job.recurring and job.recur_use_window:
                # Dispatcher-owned - never register a CronTrigger for these, just refresh
                # the displayed next-run time. Must be checked before the plain `recurring`
                # branch below, or it falls through and registers a CronTrigger at
                # recur_hour:recur_minute, running the check twice.
                #
                # Defensively cancel any stray APScheduler job first (a no-op when
                # scheduler_job_id is already unset, as it normally is): a row that had
                # recur_use_window flipped on outside the normal reschedule route - a
                # direct DB edit, a future migration - can otherwise leave its old
                # CronTrigger alive in the jobstore, firing independently of the
                # dispatcher and running the check twice.
                if job.scheduler_job_id:
                    cancel_on_demand_job_schedule(job)
                next_run = next_on_demand_run_for_job(job, ct_cfg)
                _update_ondemand_schedule(job.id, aps_job_id=None, next_run=next_run)
                continue
            if job.recurring:
                # The CronTrigger job persists in the jobstore across restarts - just refresh
                # the displayed next-run time, re-registering only if it somehow went missing.
                next_run = get_next_on_demand_run(job) if job.scheduler_job_id else None
                if next_run:
                    _update_ondemand_schedule(job.id, next_run=next_run)
                else:
                    aps_job_id, next_run = schedule_on_demand_job(job)
                    _update_ondemand_schedule(job.id, aps_job_id, next_run)
            elif _pending_retry(job.id)[0]:
                # The row reads SCHEDULED at a deferred retry's time, and that one-shot is
                # still in the jobstore, carrying the channels of the run that stepped aside
                # (a missed one fires at once: misfire_grace_time is None). A trigger of the
                # row's own, or a start from here, would run the whole check beside it.
                log.info('OnDemandTestJob %d has a deferred retry pending - left to it', job.id)
            elif job.scheduled_start_time and job.scheduled_start_time > now:
                aps_job_id, next_run = schedule_on_demand_job(job)
                _update_ondemand_schedule(job.id, aps_job_id, next_run)
            else:
                # Missed scheduled time - run immediately
                log.info('OnDemandTestJob %d missed scheduled time - starting now', job.id)
                _update_ondemand_schedule(job.id, aps_job_id=None)
                to_start_immediately.append(job.id)

        for job_id in to_start_immediately:
            import threading as _od_t
            _od_t.Thread(
                target=run_on_demand_test_job,
                args=(_app, job_id),
                daemon=True,
            ).start()

        # Sweep any od_job_<id> jobstore rows with no matching OnDemandTestJob (dev/docs/BUGS.md
        # 2026-08-10): every code path that deletes a job cancels its own scheduler entry first,
        # but a jobstore row can still outlive its DB row by other means (a since-fixed test
        # isolation bug wrote real od_job_1 into this exact production dvr.db on/before
        # 2026-07-18) - a stray recurring CronTrigger then fires forever, logging "job N not
        # found" on every occurrence. Self-heal at every startup rather than leaving it to repeat.
        existing_ids = {jid for (jid,) in db.session.query(OnDemandTestJob.id).all()}
        for aps_job in get_scheduler().get_jobs():
            m = re.fullmatch(r'od_job_(\d+)', aps_job.id)
            if m and int(m.group(1)) not in existing_ids:
                remove_job_if_exists(aps_job.id)
                log.warning('Removed orphaned APScheduler job %s - no matching OnDemandTestJob row',
                            aps_job.id)

        # Health checks that were waiting for the tester when ChannelBin stopped wait on: the
        # line is stored, and the tester is free at startup unless a missed run above took it.
        # The dispatch also arms the time of the first one waiting for its own.
        kick_check_line()
        return cut_off


class CutOffRefreshes(NamedTuple):
    """The syncs and guide refreshes startup found cut off that are to be tried again early."""
    accounts: list
    sources: list


#: What a sync's history says of one a restart cut off.
_SYNC_CUT_OFF = 'Interrupted by service restart'


def _syncs_keep_being_cut_off(account_id: int) -> bool:
    """Whether a restart cut off each of the account's last MAX_CUT_OFF syncs: the sync may be what
    brings ChannelBin down, so it waits for its regular time. A sync that was put off never ran,
    so it does not count either way."""
    from .database import AccountSyncLog, SYNC_LOG_CANCELLED, SYNC_LOG_SKIPPED
    from .restart_resume import MAX_CUT_OFF
    last = (AccountSyncLog.query.filter_by(account_id=account_id)
            .filter(AccountSyncLog.status != SYNC_LOG_SKIPPED)
            .order_by(AccountSyncLog.started_at.desc(), AccountSyncLog.id.desc()).limit(MAX_CUT_OFF).all())
    return len(last) == MAX_CUT_OFF and all(
        r.status == SYNC_LOG_CANCELLED and r.error_message == _SYNC_CUT_OFF for r in last)


def retry_cut_off_refreshes(owed: CutOffRefreshes) -> None:
    """Arm the one-shot retry of every sync and refresh a restart cut off, RESUME_DELAY from now
    (app/restart_resume.py). Their interval jobs had already moved to the next interval when they
    started, so each would otherwise wait a whole one. After the interval jobs are registered,
    since registering one takes a pending retry away. One whose regular run comes sooner is left
    to it."""
    from .provider_lineups import take_cut_off
    from .restart_resume import RESUME_DELAY
    now = datetime.utcnow()
    when = now + RESUME_DELAY
    with _app.app_context():
        lineups = take_cut_off()
    for func, key, ids, regular_id, retry_id in (
            (_account_sync_job, 'account_id', owed.accounts,
             lambda i: f'account_sync_{i}', sync_retry_job_id),
            (_epg_source_refresh_job, 'source_id', owed.sources, epg_source_job_id,
             epg_source_retry_job_id),
            (_provider_lineup_refresh_job, 'lineup_id', lineups, provider_lineup_job_id,
             provider_lineup_retry_job_id)):
        for i in ids:
            regular = _scheduler.get_job(regular_id(i))
            if (regular is not None and regular.next_run_time is not None
                    and to_naive_utc(regular.next_run_time) <= when):
                continue
            _add_job(func=func, trigger='date', run_date=when, id=retry_id(i), replace_existing=True,
                     kwargs={key: i, 'retry': True, 'owed_since': now})
            log.warning('%s was cut off by the restart and runs again at %s', regular_id(i), when)


# A start or stop job that raises is tried again on this interval. The raise is ChannelBin's
# own (a database that could not be reached, a bug), never a refused stream - that is the
# watchdog's to pace - so the retry opens no provider connection of its own.
JOB_ERROR_RETRY_SECONDS = 60
# A stop that keeps raising is given up on after this many tries; a start is bounded by the
# recording's own stop time instead.
STOP_JOB_MAX_TRIES = 10

# {(job, recording_id): {'tries': int, 'first_at': datetime, 'error': str, 'written': str|None}}
# for a job that has raised and not yet run clean. In memory only: after a restart the
# startup sweep owns a recording still SCHEDULED, and reads the reason from the events.
_job_errors = {}
_job_errors_lock = threading.Lock()

# Recording id -> how many starts of it are running right now (_start_watched; two can run
# at once, dev/changelog/987). A SCHEDULED row with no start_<id> job is either one of these
# or one nothing will start, and missing_starts() has to tell them apart: arming the first
# kind runs another start beside it. A start the executor has queued but not begun is not
# here yet, so the check can still arm one; the claim in start_recording() absorbs that.
_starts_in_flight = {}
_starts_in_flight_lock = threading.Lock()


def _describe_error(exc) -> str:
    text = f'{type(exc).__name__}: {exc}'.strip()
    return text if len(text) <= 300 else text[:297] + '...'


def _note_job_error(job, recording_id, exc):
    """Count one raise and return (entry copy, whether the event is still owed). The event is
    owed until it has been written for this error text, so a write that failed with the
    database is made on a later try."""
    error = _describe_error(exc)
    with _job_errors_lock:
        entry = _job_errors.setdefault(
            (job, recording_id), {'tries': 0, 'first_at': datetime.utcnow(), 'error': error,
                                  'written': None})
        entry['tries'] += 1
        entry['error'] = error
        return dict(entry), entry['written'] != error


def _clear_job_error(job, recording_id):
    with _job_errors_lock:
        return _job_errors.pop((job, recording_id), None)


def _rollback_quietly(recording_id):
    """Roll the session back on a path that is already handling a failure: a rollback that
    raises too (the database is usually why we are here) must not end the retry."""
    from .db_utils import rollback_quietly
    rollback_quietly(f'a job error on recording {recording_id}')


def _write_job_error_event(job, recording_id, entry, detail):
    """Write the RECORDING_JOB_ERROR event. False when the write itself failed: the cause of
    the raise is often the database, and a failed report must not end the retry."""
    from . import db
    from .database import RECORDING_JOB_ERROR, Recording, add_recording_event

    @retry_on_locked()
    def _add_and_commit():
        if db.session.get(Recording, recording_id) is None:
            return
        add_recording_event(recording_id, RECORDING_JOB_ERROR, detail,
                            extra={'job': job, 'error': entry['error'], 'tries': entry['tries']})
        db.session.commit()

    try:
        _add_and_commit()
    except Exception:
        log.warning('Recording %d: could not write the event for its %s error; it is tried '
                    'again with the next attempt', recording_id, job, exc_info=True)
        _rollback_quietly(recording_id)
        return False
    with _job_errors_lock:
        live = _job_errors.get((job, recording_id))
        if live is not None:
            live['written'] = entry['error']
    return True


def _rearm_after_job_error(job, recording_id, run_date):
    try:
        if job == 'start':
            reschedule_recording_start(recording_id, run_date)
        else:
            reschedule_recording_stop(recording_id, run_date)
        return True
    except Exception:
        log.critical('Recording %d: could not schedule another try of its %s after an error, '
                     'so nothing will %s it until ChannelBin restarts', recording_id, job, job,
                     exc_info=True, extra={'recording_id': recording_id})
        return False


def _fail_start_after_errors(recording_id, entry):
    """The window closed with every start try raising: FAILED, naming the error."""
    from . import db
    from .database import (
        FAILURE_START_ERROR, REC_STATUS_FAILED, REC_STATUS_SCHEDULED, RECORDING_FAILED,
        Recording, add_recording_event)
    detail = (f'Never started: {counted(entry["tries"], "try", "tries")} to start it hit an error '
              f'inside ChannelBin, the last one "{entry["error"]}", and its stop time passed '
              'before one worked')

    @retry_on_locked()
    def _fail_and_commit():
        rec = db.session.get(Recording, recording_id)
        if rec is None or rec.status != REC_STATUS_SCHEDULED:
            return None
        rec.status = REC_STATUS_FAILED
        rec.completed_at = datetime.utcnow()
        rec.failure_reason = FAILURE_START_ERROR
        add_recording_event(recording_id, RECORDING_FAILED, detail,
                            extra={'job': 'start', 'error': entry['error'],
                                   'tries': entry['tries']})
        account_id = rec.channel.account_id if (rec.channel_id and rec.channel) else None
        db.session.commit()
        return rec.name, account_id

    failed = _fail_and_commit()
    if failed is None:
        return
    name, account_id = failed
    unschedule_recording(recording_id)
    # What the other never-started paths in app/recorder.py take down. The row was still
    # SCHEDULED, so nothing was ever spawned, but a start that raised after taking the
    # account's seat left it held, and nothing else would give it back.
    if account_id is not None:
        from . import connection_limits as connlim
        connlim.release(account_id, 'recording', recording_id)
    from .health_score import dismiss_recording_failing_alerts
    from .recorder import end_capture_wait
    dismiss_recording_failing_alerts(recording_id)
    end_capture_wait(recording_id)
    log.error('Recording "%s" (#%d) failed: %s', name, recording_id, detail,
              extra={'recording_id': recording_id})


def _start_job_raised(recording_id, exc):
    """A start that raised leaves the row SCHEDULED with nothing armed to start it. Say so on
    the recording, and try again while its window is open (dev/changelog/1590)."""
    from . import db
    from .database import REC_STATUS_SCHEDULED, Recording
    entry, event_owed = _note_job_error('start', recording_id, exc)
    first = entry['tries'] == 1
    now = datetime.utcnow()
    _rollback_quietly(recording_id)
    try:
        rec = db.session.get(Recording, recording_id)
        state = (rec.status, rec.stop_time, rec.name) if rec is not None else None
    except Exception:
        # The database is what is failing. Assume the row is as the job found it and keep
        # trying: a later try reads it, and start_recording() refuses a row that moved on.
        log.warning('Recording %d: could not read the row after its start raised',
                    recording_id, exc_info=True)
        _rollback_quietly(recording_id)
        state = (REC_STATUS_SCHEDULED, None, None)
    if state is None:
        _clear_job_error('start', recording_id)
        return
    status, stop_time, name = state
    label = f'"{name}" (#{recording_id})' if name else f'#{recording_id}'

    if status != REC_STATUS_SCHEDULED:
        # The start got past its claim before it raised, so start_recording() would refuse
        # the row and this job has nothing to retry. start_recording() unwinds and re-arms
        # a raise after its claim itself (recorder._recover_claimed_launch), so reaching
        # here means that recovery could not run; whether a capture is running is unknown
        # to this job, and the event says what to check rather than claim either.
        _clear_job_error('start', recording_id)
        _write_job_error_event(
            'start', recording_id, entry,
            f'The start hit an error after the recording had left SCHEDULED '
            f'({entry["error"]}). It is {status} and the start is not tried again. If '
            'nothing is being captured, stop it and record it again; a restart of '
            'ChannelBin also picks it back up.')
        log.error('Recording %s: its start raised with the recording already %s (%s)', label,
                  status, entry['error'], exc_info=exc, extra={'recording_id': recording_id})
        return

    if stop_time is not None and stop_time <= now:
        try:
            _fail_start_after_errors(recording_id, entry)
        except Exception:
            # The failure could not be written either. Keep the count and come back: the
            # next try finds the window closed again and fails it then.
            log.warning('Recording %s: could not record that it failed to start; trying '
                        'again in %ds', label, JOB_ERROR_RETRY_SECONDS, exc_info=True)
            _rollback_quietly(recording_id)
            _rearm_after_job_error('start', recording_id,
                                   now + timedelta(seconds=JOB_ERROR_RETRY_SECONDS))
            return
        _clear_job_error('start', recording_id)
        return

    if event_owed:
        _write_job_error_event(
            'start', recording_id, entry,
            f'The start hit an error inside ChannelBin ({entry["error"]}). It is tried again '
            f'every {JOB_ERROR_RETRY_SECONDS} seconds until it works or the stop time passes.')
    _rearm_after_job_error('start', recording_id,
                           now + timedelta(seconds=JOB_ERROR_RETRY_SECONDS))
    # One alert for the first raise, not one a minute for as long as the cause lasts; the
    # failure, if it comes to that, raises its own.
    log.log(logging.ERROR if first else logging.WARNING,
            'Recording %s could not start (%s) - try %d, trying again every %ds until its '
            'stop time', label, entry['error'], entry['tries'], JOB_ERROR_RETRY_SECONDS,
            exc_info=exc if first else None, extra={'recording_id': recording_id})


def _start_job(recording_id):
    _start_watched(_app, recording_id)


def _start_watched(app, recording_id):
    """Run a recording's start, and answer a raise as _start_job_raised() does. Every caller
    that starts a SCHEDULED recording comes through here, the startup sweep's late start
    included: its thread has no scheduler job behind it, so a raise there left the row
    SCHEDULED with nothing armed to start it (dev/docs/BUGS.md 2026-11-23 @ 10:40:09 PM)."""
    with _starts_in_flight_lock:
        _starts_in_flight[recording_id] = _starts_in_flight.get(recording_id, 0) + 1
    try:
        with app.app_context():
            from .recorder import start_recording
            try:
                start_recording(app, recording_id)
            except Exception as exc:
                _start_job_raised(recording_id, exc)
                return
            entry = _clear_job_error('start', recording_id)
            if entry is not None:
                _start_job_recovered(recording_id, entry)
    finally:
        with _starts_in_flight_lock:
            left = _starts_in_flight.get(recording_id, 1) - 1
            if left > 0:
                _starts_in_flight[recording_id] = left
            else:
                _starts_in_flight.pop(recording_id, None)


def _start_job_recovered(recording_id, entry):
    """A start that ran clean after earlier raises. The stop job fired on time against a row
    that was still SCHEDULED and did nothing, so a recording that started after its stop
    time would have nothing left to stop it: arm it again (a past run_date fires at once)."""
    from . import db
    from .database import WINDOW_OPEN_STATUSES, Recording
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return
    log.info('Recording %d: its start ran after %s that raised', recording_id,
             counted(entry['tries'], 'try', 'tries'))
    if rec.status in WINDOW_OPEN_STATUSES:
        reschedule_recording_stop(recording_id, rec.stop_time)


def _stop_job_raised(recording_id, exc):
    """A stop that raised may have left the capture running past its stop time. Say so, and
    try the stop again: stopping a recording already stopped does nothing."""
    entry, event_owed = _note_job_error('stop', recording_id, exc)
    first = entry['tries'] == 1
    _rollback_quietly(recording_id)
    if entry['tries'] >= STOP_JOB_MAX_TRIES:
        _clear_job_error('stop', recording_id)
        _write_job_error_event(
            'stop', recording_id, entry,
            f'{counted(entry["tries"], "try", "tries")} to stop it hit an error inside ChannelBin, the '
            f'last one "{entry["error"]}". No more are made: stop it by hand if it is still '
            'capturing, or restart ChannelBin.')
        log.error('Recording #%d could not be stopped after %d tries (%s); giving up',
                  recording_id, entry['tries'], entry['error'], exc_info=exc,
                  extra={'recording_id': recording_id})
        return
    if event_owed:
        _write_job_error_event(
            'stop', recording_id, entry,
            f'The stop hit an error inside ChannelBin ({entry["error"]}), so the capture may '
            f'still be running past its stop time. It is tried again every '
            f'{JOB_ERROR_RETRY_SECONDS} seconds, {STOP_JOB_MAX_TRIES} times at most.')
    _rearm_after_job_error('stop', recording_id,
                           datetime.utcnow() + timedelta(seconds=JOB_ERROR_RETRY_SECONDS))
    log.log(logging.ERROR if first else logging.WARNING,
            'Recording #%d could not be stopped (%s) - try %d of %d, trying again in %ds',
            recording_id, entry['error'], entry['tries'], STOP_JOB_MAX_TRIES,
            JOB_ERROR_RETRY_SECONDS, exc_info=exc if first else None,
            extra={'recording_id': recording_id})


def _stop_job(recording_id):
    with _app.app_context():
        from .recorder import stop_recording
        try:
            stop_recording(_app, recording_id)
        except Exception as exc:
            _stop_job_raised(recording_id, exc)
            return
        _clear_job_error('stop', recording_id)


def schedule_on_demand_job(job):
    """Register an APScheduler job for an on-demand test job - a CronTrigger for a
    recurring job (job.recurring), or a one-shot DateTrigger using job.scheduled_start_time
    otherwise. Returns (aps_job_id, next_run_utc); next_run_utc is read off the registered
    APScheduler job so callers always get an accurate "next run" moment for display/sorting
    regardless of trigger type.

    A recurring job with recur_use_window=True (app/check_window.py) gets no APScheduler
    job at all - hc_window_dispatch owns starting it - so this returns (None, <next window
    occurrence>) instead.
    """
    if job.recurring and job.recur_use_window:
        from .check_window import next_occurrence_start
        from .config import load_config
        ct_cfg = load_config().get('channel_testing', {})
        return None, next_occurrence_start(ct_cfg, job, datetime.utcnow())

    aps_job_id = f'od_job_{job.id}'

    if job.recurring and (job.recur_hour is None or job.recur_minute is None):
        _refuse_timeless_recurring_job(job, aps_job_id)
        return None, None

    if job.recurring:
        from .tz_utils import get_display_tz_name
        tz_name = get_display_tz_name()
        kwargs = dict(
            func=_on_demand_job_trigger,
            trigger='cron',
            hour=job.recur_hour,
            minute=job.recur_minute,
            timezone=tz_name,
            args=[job.id],
            id=aps_job_id,
            replace_existing=True,
        )
        if job.recur_day in _DAY_MAP:
            kwargs['day_of_week'] = _DAY_MAP[job.recur_day]
        aps_job = _add_job(**kwargs)
        log.info('Scheduled recurring on-demand test job %d (aps_id=%s, next=%s)',
                 job.id, aps_job_id, aps_job.next_run_time)
    else:
        aps_job = _add_job(
            func=_on_demand_job_trigger,
            trigger='date',
            run_date=job.scheduled_start_time,
            args=[job.id],
            id=aps_job_id,
            replace_existing=True,
        )
        log.info('Scheduled on-demand test job %d at %s (aps_id=%s)',
                 job.id, job.scheduled_start_time, aps_job_id)

    next_run_utc = (
        to_naive_utc(aps_job.next_run_time)
        if aps_job.next_run_time else job.scheduled_start_time
    )
    return aps_job_id, next_run_utc


def _refuse_timeless_recurring_job(job, aps_job_id):
    """Say loudly that a recurring exact-time job has no hour or minute, instead of
    registering it. APScheduler reads CronTrigger(hour=None, minute=None) as every field a
    wildcard and fires it every second (dev/docs/BUGS.md 2026-09-23 @ 08:15:12 PM). The UI
    always sets a time, so only a migrated or hand-edited row gets here."""
    from .alerts import create_alert, has_open_alert
    log.warning('OnDemandTestJob %d (%r) repeats but has no hour/minute set - not scheduled',
                job.id, job.name)
    try:
        if has_open_alert('HEALTH_CHECK_SCHEDULE_INVALID', aps_job_id):
            return
        create_alert(
            'HEALTH_CHECK_SCHEDULE_INVALID',
            f'Health check "{job.name}" has no time set',
            body=('It is set to repeat, but has no time of day to run at, so it was not '
                  'scheduled and will not run on its own. Open the health check and set '
                  'its time.'),
            source=aps_job_id)
    except Exception:
        # The refusal above already stands; a failed alert write must not turn a startup
        # sweep or a route into a crash (CLAUDE.md, product principles corollary).
        log.exception('Could not raise the no-time alert for OnDemandTestJob %d', job.id)


def get_next_on_demand_run(job):
    """Return the next naive-UTC fire time for a job's registered APScheduler job, or None.

    Returns None for a window job (recur_use_window=True) - it has no registered
    APScheduler job by design. Callers that need an accurate next-run for a window job too
    must use next_on_demand_run_for_job() instead.

    None when there is no scheduler either, as remove_job_if_exists() treats it: a run that
    finishes after shutdown must still land its terminal status, not crash its thread."""
    if not job.scheduler_job_id or _scheduler is None:
        return None
    aps_job = _scheduler.get_job(job.scheduler_job_id)
    if aps_job is None or aps_job.next_run_time is None:
        return None
    return to_naive_utc(aps_job.next_run_time)


def next_on_demand_run_for_job(job, ct_cfg=None):
    """The next run time for a recurring on-demand job regardless of schedule mode -
    get_next_on_demand_run() for a normal job (reads its registered APScheduler job), or
    check_window.next_occurrence_start() for a window job (which has none).

    ct_cfg (the channel_testing config sub-dict): pass the precomputed value from any
    per-row loop caller rather than let this call load_config() itself (CLAUDE.md
    no-hidden-I/O-in-per-row-loops); single-job callers may omit it."""
    if job.recur_use_window:
        from .check_window import next_occurrence_start
        if ct_cfg is None:
            from .config import load_config
            ct_cfg = load_config().get('channel_testing', {})
        return next_occurrence_start(ct_cfg, job, datetime.utcnow())
    return get_next_on_demand_run(job)


def get_active_one_off_next_run(job):
    """For a non-recurring on-demand job, return its still-pending next-run time if the
    original one-off DateTrigger is still registered, or None otherwise.

    This is how "Run Now" (with keep_schedule=True) is distinguished from a normal ad hoc
    run afterward: keeping the schedule means cancel_on_demand_job_schedule() was never
    called, so job.scheduler_job_id still points at a live DateTrigger job. Used by every
    place that finalizes a RUNNING on-demand job's status, so a kept one-off schedule reverts
    to SCHEDULED instead of being wiped to COMPLETED/CANCELLED.
    """
    if job.recurring or not job.scheduler_job_id:
        return None
    return get_next_on_demand_run(job)


def finalize_on_demand_job_status(job, completed, ct_cfg=None):
    """Apply the "on-demand job stopped RUNNING" terminal-status decision tree to `job`,
    mutating its status/schedule fields in place. Does not commit - the caller owns its own
    retry_on_locked commit closure, and does not call cancel_on_demand_job_schedule() or raise
    any alert either, since those are call-site-specific (only a genuine test-loop finish
    alerts; only channel_tester's finish path clears the scheduler_job_id today).

    The tree, shared by every place that finalizes a RUNNING on-demand job (a normal finish,
    a crash-recovery sweep at startup, and the "recover a job whose background thread died"
    API route):
    - A recurring job never goes terminal - its CronTrigger persists and keeps firing on its
      own - so it always reverts to SCHEDULED with its next run computed.
      last_full_run_at only advances on an untruncated finish (completed=True) - it is
      due_jobs()'s ordering key, and a hard-stopped window run should leave it at its stale
      value so the next window occurrence floats back to the front of the queue.
    - A one-off "Run Now" with keep_schedule=True never cancelled its original DateTrigger -
      if it's still registered, this was just an extra ad hoc run, so it also reverts to
      SCHEDULED at the kept time rather than going terminal.
    - Otherwise the job is genuinely done: COMPLETED if `completed`, CANCELLED otherwise.

    ct_cfg (the channel_testing config sub-dict): pass the precomputed value from any per-row
    loop caller rather than let this call load_config() itself (CLAUDE.md
    no-hidden-I/O-in-per-row-loops); single-job callers may omit it.

    Returns 'recurring', 'kept', or 'finished' naming which branch was taken, so callers can
    layer their own side effects (an alert, a dispatch-thread kick, logging) on top.
    """
    from .database import (OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_COMPLETED,
                           OD_JOB_STATUS_CANCELLED)

    job.run_state = None
    job.completed_at = datetime.utcnow()
    if job.recurring:
        if completed:
            job.last_full_run_at = job.completed_at
        job.status = OD_JOB_STATUS_SCHEDULED
        next_run = next_on_demand_run_for_job(job, ct_cfg)
        if next_run:
            job.scheduled_start_time = next_run
        return 'recurring'

    kept_next_run = get_active_one_off_next_run(job)
    if kept_next_run:
        job.status = OD_JOB_STATUS_SCHEDULED
        job.scheduled_start_time = kept_next_run
        return 'kept'

    job.status = OD_JOB_STATUS_COMPLETED if completed else OD_JOB_STATUS_CANCELLED
    return 'finished'


def cancel_on_demand_job_schedule(job):
    """Remove the APScheduler job for an on-demand test job, if any.

    The pending deferred retry goes with it: a run that was deferred past a recording has a
    one-shot DateTrigger of its own, and leaving it behind would fire a cancelled, paused or
    deleted job's run hours later (CLAUDE.md "teardown releases everything the create path
    acquired"). Unconditional, because the retry exists independently of scheduler_job_id -
    a window job has no scheduler_job_id at all and can still have been deferred.
    """
    remove_job_if_exists(health_check_retry_job_id(job.id))
    if job.scheduler_job_id:
        if remove_job_if_exists(job.scheduler_job_id):
            log.info('Cancelled APScheduler job %s for on-demand job %d', job.scheduler_job_id, job.id)
        job.scheduler_job_id = None


def _on_demand_job_trigger(job_id, channel_id_subset=None, asked_for=None):
    """`channel_id_subset` is passed only by a deferred retry of a partial run
    (defer_health_check_past_recording()), and `asked_for` by one of the whole check that also owes
    channels a person picked; a schedule's own trigger tests the whole check."""
    from .channel_tester import run_on_demand_test_job
    run_on_demand_test_job(_app, job_id, channel_id_subset=channel_id_subset, asked_for=asked_for)


#: The one-shot that asks the health check line again (app/check_line.py). Not a row of its own
#: on /jobs: the waiting runs are, and say what they wait for.
CHECK_LINE_RETRY_JOB_ID = 'check_line_retry'
#: The one-shot that asks it when a check a restart cut off may carry on. Its own id, so a game's
#: retry never takes its place.
CHECK_LINE_RESUME_JOB_ID = 'check_line_resume'


def kick_check_line() -> bool:
    """Start the first health check waiting for the tester, on a thread of its own
    (check_line.dispatch()). False with no live scheduler - a test app, or before startup -
    where nothing is waiting on a kick: startup kicks once itself."""
    if _app is None or not scheduler_is_live():
        return False
    threading.Thread(target=_check_line_job, daemon=True, name='check-line-dispatch').start()
    return True


def schedule_check_line_retry(seconds: int) -> bool:
    """Ask the health check line again in `seconds`: its first entry could not start yet for a
    reason that no run's end will announce. False with no scheduler."""
    if _scheduler is None:
        return False
    _add_job(func=_check_line_job, trigger='date',
             run_date=datetime.utcnow() + timedelta(seconds=seconds),
             id=CHECK_LINE_RETRY_JOB_ID, replace_existing=True)
    return True


def schedule_check_line_resume(when: datetime) -> bool:
    """Ask the health check line again at `when`, the `not_before` of the entry that is first to
    get there. False with no scheduler."""
    if _scheduler is None:
        return False
    # Never in the past: an entry whose time was set before a restart is not ready until startup
    # has moved it, and a job due at once would ask for it over and over until then.
    _add_job(func=_check_line_job, trigger='date',
             run_date=max(when + timedelta(seconds=1), datetime.utcnow() + timedelta(seconds=5)),
             id=CHECK_LINE_RESUME_JOB_ID, replace_existing=True)
    return True


def _check_line_job():
    """The line's dispatch, on a kick's thread or the retry one-shot: a raise is logged here, since
    neither has anything above it that would."""
    from .check_line import dispatch
    try:
        dispatch(_app)
    except Exception:
        log.exception('The health check line could not start its next check')


def stream_check_job_id(check_id: int) -> str:
    return f'stream_check_{check_id}'


def schedule_stream_check(check_id: int, run_date) -> bool:
    """Queue a waiting stream check's retry (app/stream_check.py). False when there is no
    scheduler to queue it on - a test app or an early-startup path."""
    if _scheduler is None:
        return False
    _add_job(func=_stream_check_job, trigger='date', run_date=run_date, args=[check_id],
             id=stream_check_job_id(check_id), replace_existing=True)
    return True


def _stream_check_job(check_id):
    from .stream_check import run_check
    run_check(_app, check_id)


def account_sync_interval_hours(account, cfg) -> int:
    """Return the effective sync interval hours for an account."""
    if account.sync_interval_hours:
        return account.sync_interval_hours
    return cfg.get('sync', {}).get('sync_interval_hours', config_default('sync.sync_interval_hours'))


def _find_safe_next_run(candidate: datetime, existing_times: list, gap_minutes: int = 5) -> datetime:
    """Push candidate forward until it is gap_minutes clear of every existing time."""
    gap = timedelta(minutes=gap_minutes)
    max_iterations = len(existing_times) * 10 + 10
    for _ in range(max_iterations):
        conflict = False
        for t in existing_times:
            if t is None:
                continue
            if abs((candidate - t).total_seconds()) < gap.total_seconds():
                candidate += gap
                conflict = True
                break
        if not conflict:
            break
    return candidate


def schedule_account_sync(app, account_id: int, *, force_reschedule: bool = False) -> bool:
    """Register or update the IntervalTrigger sync job for a single account.

    A changed interval moves the next run too. It belongs one new interval after the last
    successful sync, and an account already past that syncs within the minute: keeping the
    run the old interval booked left an account overdue for hours by the very setting that
    had just been saved (dev/docs/BUGS.md 2026-11-05). Only a change of interval does this,
    read from the job's own trigger, so every other reschedule keeps a next_sync_at somebody
    set on purpose (_reanchor_account_sync).

    Returns True when the account was already past its new interval, so the caller can say
    a sync is about to start."""
    job_id = f'account_sync_{account_id}'
    past_new_interval = False

    # Nothing to register against. Named rather than crashed on: every write path that
    # edits an account calls this, and on a scheduler-less app (a test app, or a startup
    # ordering that puts a write before init_scheduler) an AttributeError here would 500 a
    # route whose actual work - saving the account - had already succeeded.
    if _scheduler is None:
        log.warning('No scheduler running - sync job for account %d was not (re)scheduled.',
                    account_id)
        return False

    with app.app_context():
        from . import db
        from .database import Account, ACCOUNT_STATUS_UNSYNCED
        from .config import load_config

        account = db.session.get(Account, account_id)
        if account is None:
            remove_job_if_exists(job_id)
            remove_job_if_exists(sync_retry_job_id(account_id))
            return False

        if not account.sync_enabled:
            remove_job_if_exists(sync_retry_job_id(account_id))
            if remove_job_if_exists(job_id):
                log.info('Removed sync job for account %d (%s) - sync disabled', account_id, account.name)
            return False

        cfg = load_config()
        interval = account_sync_interval_hours(account, cfg)

        existing = _scheduler.get_job(job_id)
        stored_td = getattr(existing.trigger, 'interval', None) if existing is not None else None
        stored_hours = int(stored_td.total_seconds() / 3600) if stored_td else None
        interval_changed = stored_hours is not None and stored_hours != interval
        if existing is not None and existing.next_run_time is not None and not force_reschedule:
            if stored_hours == interval:
                log.debug('Sync job for account %d already scheduled correctly (every %dh)', account_id, interval)
                return False
        if interval_changed:
            log.info('Sync interval changed for account %d: %dh→%dh', account_id, stored_hours, interval)

        now = datetime.utcnow()
        if interval_changed and account.last_sync_at is not None:
            due = account.last_sync_at + timedelta(hours=interval)
            past_new_interval = due <= now
            candidate = max(due, now + timedelta(minutes=1))
        elif account.next_sync_at is not None and account.next_sync_at > now:
            candidate = account.next_sync_at
        elif account.status == ACCOUNT_STATUS_UNSYNCED or account.next_sync_at is None:
            candidate = now + timedelta(minutes=1)
        else:
            candidate = now + timedelta(hours=interval)

        # Gather next_run_time of all OTHER account sync jobs for conflict avoidance
        other_times = []
        for job in _scheduler.get_jobs():
            if job.id == job_id:
                continue
            if re.match(r'^account_sync_\d+$', job.id) and job.next_run_time is not None:
                other_times.append(to_naive_utc(job.next_run_time))

        candidate = _find_safe_next_run(candidate, other_times)

        # Keep the displayed next_sync_at in sync with the job actually being
        # registered below - otherwise a reschedule that recomputes candidate (e.g.
        # after an interrupted sync resets status to UNSYNCED, or conflict avoidance
        # pushes the time forward) leaves the DB column stale while the real job runs
        # on time, and the dashboard shows a wrong/past "NEXT SYNC" value.
        if account.next_sync_at != candidate:
            @retry_on_locked()
            def _update_next_sync_at_and_commit(aid=account_id, when=candidate):
                acc = db.session.get(Account, aid)
                acc.next_sync_at = when
                db.session.commit()

            _update_next_sync_at_and_commit()

        _add_job(
            func=_account_sync_job,
            trigger='interval',
            hours=interval,
            id=job_id,
            replace_existing=True,
            next_run_time=candidate,
            kwargs={'account_id': account_id},
        )
        log.info('Sync job scheduled for account %d (%s) every %dh, next run at %s',
                 account_id, account.name, interval, candidate)
    return past_new_interval


def schedule_all_account_syncs(app, *, force_reschedule_defaults: bool = False) -> int:
    """Register sync jobs for all accounts. Called at startup and on global config change.
    Returns how many accounts were already past a changed interval."""
    if _scheduler is None:
        log.warning('No scheduler running - account sync jobs were not (re)scheduled.')
        return 0

    # Remove legacy global xtream_sync job if it's still in the store
    if remove_job_if_exists('xtream_sync'):
        log.info('Removed legacy global xtream_sync job from store')

    # Remove orphaned per-account jobs from the old xtream_sync_<id> naming -
    # schedule_account_sync below re-adds each one under account_sync_<id>.
    for job in _scheduler.get_jobs():
        if re.match(r'^xtream_sync_\d+$', job.id):
            if remove_job_if_exists(job.id):
                log.info('Removed legacy job %s from store', job.id)

    with app.app_context():
        from .database import Account
        accounts = Account.query.all()

    past_interval = 0
    for acc in accounts:
        force = force_reschedule_defaults and acc.sync_interval_hours is None
        past_interval += schedule_account_sync(app, acc.id, force_reschedule=force)
    return past_interval


# ── EPG source refresh jobs (DESIGN-epg-sources.md §8.1) ────────────────────────────
#
# A url source with its own refresh interval gets its own job; one with none rides its owner
# account's sync and has no job here. Only url sources have an interval (dev/changelog/1104).

def epg_source_job_id(source_id: int) -> str:
    return f'epg_source_refresh_{source_id}'


def epg_source_retry_job_id(source_id: int) -> str:
    """The one-shot retry a refused refresh queues. Public so every teardown path removes
    it with the interval job."""
    return f'epg_source_refresh_retry_{source_id}'


def remove_epg_source_jobs(source_id: int) -> None:
    remove_job_if_exists(epg_source_job_id(source_id))
    remove_job_if_exists(epg_source_retry_job_id(source_id))


def _interval_refresh_next_run(job_id: str, interval: int, last_refresh_at,
                               force_reschedule: bool, first_run):
    """When an interval refresh job (an EPG source's, a lineup's) should next run, or None
    when its job is already registered at this interval and nothing asked for a move. One
    interval after the last refresh attempt, or `first_run`, never in the past, and spaced
    from the account syncs and the other interval refreshes."""
    existing = _scheduler.get_job(job_id)
    if (existing is not None and existing.next_run_time is not None
            and not force_reschedule and first_run is None):
        td = getattr(existing.trigger, 'interval', None)
        if td is not None and int(td.total_seconds() / 3600) == interval:
            return None
    now = datetime.utcnow()
    candidate = first_run
    if candidate is None and last_refresh_at is not None:
        candidate = last_refresh_at + timedelta(hours=interval)
    if candidate is None or candidate <= now:
        candidate = now + timedelta(minutes=1)
    others = [to_naive_utc(j.next_run_time) for j in _scheduler.get_jobs()
              if j.id != job_id and j.next_run_time is not None
              and re.match(r'^(account_sync|epg_source_refresh|provider_lineup_refresh)_\d+$', j.id)]
    return _find_safe_next_run(candidate, others)


def schedule_epg_source_refresh(app, source_id: int, *, force_reschedule: bool = False,
                                first_run: datetime | None = None, at_startup: bool = False):
    """Register, move or remove a source's interval job to match the row. `at_startup` keeps a
    retry that is waiting for a source with no interval of its own: nothing else would run it.

    The next run is one interval after the source's last refresh attempt, or `first_run`
    when the caller has just started a refresh itself (a new or re-pointed source), so the
    job does not fetch the file again a minute later. Spaced from the account syncs and the
    other source jobs the same way the sync jobs are spaced from each other."""
    if _scheduler is None:
        log.warning('No scheduler running - refresh job for EPG source %d was not '
                    '(re)scheduled.', source_id)
        return
    job_id = epg_source_job_id(source_id)
    with app.app_context():
        from . import db
        from .database import EpgSource, EPG_SOURCE_URL
        source = db.session.get(EpgSource, source_id)
        if (source is None or source.kind != EPG_SOURCE_URL or not source.enabled
                or not source.refresh_interval_hours):
            if at_startup and source is not None and source.enabled:
                remove_job_if_exists(job_id)
            else:
                remove_epg_source_jobs(source_id)
            return
        interval = source.refresh_interval_hours
        candidate = _interval_refresh_next_run(job_id, interval, source.last_refresh_at,
                                               force_reschedule, first_run)
        if candidate is None:
            return
        _add_job(func=_epg_source_refresh_job, trigger='interval', hours=interval, id=job_id,
                 replace_existing=True, next_run_time=candidate,
                 kwargs={'source_id': source_id})
        log.info('Refresh job scheduled for EPG source %d (%s) every %dh, next run at %s',
                 source_id, source.name, interval, candidate)


def schedule_all_epg_source_refreshes(app):
    """Register every url source's job at startup, and drop jobs whose source is gone."""
    with app.app_context():
        from . import db
        from .database import EpgSource
        ids = [sid for (sid,) in db.session.query(EpgSource.id)]
    for job in _scheduler.get_jobs():
        m = re.match(r'^epg_source_refresh(?:_retry)?_(\d+)$', job.id)
        if m and int(m.group(1)) not in ids:
            remove_job_if_exists(job.id)
    for sid in ids:
        schedule_epg_source_refresh(app, sid, at_startup=True)


def _epg_source_refresh_job(source_id: int, retry: bool = False, owed_since: datetime = None):
    """A source's scheduled refresh, or the retry a refused one queued. A retry that runs
    re-anchors the interval on itself, for the reason _reanchor_account_sync does
    (dev/changelog/1103): otherwise it collides with the same account sync every time."""
    from .accounts import refresh_source_standalone
    with _app.app_context():
        from . import db
        from .database import EpgSource
        source = db.session.get(EpgSource, source_id)
        if source is None or not source.enabled:
            return
        if owed_since is not None and source.last_success_at and source.last_success_at >= owed_since:
            log.info('EPG source %d was refreshed since the restart - its retry has nothing to do',
                     source_id)
            return
    try:
        outcome = refresh_source_standalone(_app, source_id)
    except Exception:
        log.exception('Refresh of EPG source %d failed', source_id)
        outcome = None
    if isinstance(outcome, admission.Refusal):
        defer_source_refresh(source_id, outcome.reason)
    elif retry:
        schedule_epg_source_refresh(_app, source_id, force_reschedule=True)


def defer_source_refresh(source_id: int, reason: str) -> datetime | None:
    """Queue one retry of a refused source refresh, `sync.tester_defer_retry_minutes` out -
    the same knob and the same one-shot shape as a deferred account sync, and never a
    nudge of the interval trigger. Returns when it will run, or None with no scheduler.
    The pending retry is what the Sources card and /jobs show; the reason goes to the log."""
    from .accounts import update_source_stale_alert
    from .config import load_config
    run_date = None
    if _scheduler is not None:
        minutes = load_config().get('sync', {}).get('tester_defer_retry_minutes', 20) or 20
        run_date = datetime.utcnow() + timedelta(minutes=minutes)
        _add_job(func=_epg_source_refresh_job, trigger='date', run_date=run_date,
                 id=epg_source_retry_job_id(source_id), replace_existing=True,
                 kwargs={'source_id': source_id, 'retry': True})
    log.info('Deferred refresh of EPG source %d - %s; retry at %s', source_id, reason, run_date)
    with _app.app_context():
        update_source_stale_alert(source_id)
    return run_date


# ── Lineup refreshes (app/provider_lineups.py, dev/changelog/2046) ──────────────────────
#
# Every enabled lineup has an interval job of its own: a provider's lineup has no account
# sync to ride.

def provider_lineup_job_id(lineup_id: int) -> str:
    return f'provider_lineup_refresh_{lineup_id}'


def provider_lineup_retry_job_id(lineup_id: int) -> str:
    """The one-shot retry a refused refresh queues. Public so every teardown path removes
    it with the interval job."""
    return f'provider_lineup_refresh_retry_{lineup_id}'


def remove_provider_lineup_jobs(lineup_id: int) -> None:
    remove_job_if_exists(provider_lineup_job_id(lineup_id))
    remove_job_if_exists(provider_lineup_retry_job_id(lineup_id))


def schedule_provider_lineup_refresh(app, lineup_id: int, *, force_reschedule: bool = False,
                                     first_run: datetime | None = None):
    """Register, move or remove a lineup's interval job to match the row. The next run is
    one interval after its last refresh attempt, or `first_run` when the caller has just
    started a refresh itself, spaced from the account syncs and the other interval jobs
    the way an EPG source's is."""
    if _scheduler is None:
        log.warning('No scheduler running - refresh job for lineup %d was not (re)scheduled.',
                    lineup_id)
        return
    job_id = provider_lineup_job_id(lineup_id)
    with app.app_context():
        from . import db
        from .database import ProviderLineup
        lineup = db.session.get(ProviderLineup, lineup_id)
        if lineup is None or not lineup.enabled:
            remove_provider_lineup_jobs(lineup_id)
            return
        interval = lineup.refresh_interval_hours
        candidate = _interval_refresh_next_run(job_id, interval, lineup.last_refresh_at,
                                               force_reschedule, first_run)
        if candidate is None:
            return
        _add_job(func=_provider_lineup_refresh_job, trigger='interval', hours=interval,
                 id=job_id, replace_existing=True, next_run_time=candidate,
                 kwargs={'lineup_id': lineup_id})
        log.info('Refresh job scheduled for lineup %d (%s) every %dh, next run at %s',
                 lineup_id, lineup.name, interval, candidate)


def schedule_all_provider_lineup_refreshes(app):
    """Register every lineup's job at startup, and drop jobs whose lineup is gone."""
    with app.app_context():
        from . import db
        from .database import ProviderLineup
        ids = [lid for (lid,) in db.session.query(ProviderLineup.id)]
    for job in _scheduler.get_jobs():
        m = re.match(r'^provider_lineup_refresh(?:_retry)?_(\d+)$', job.id)
        if m and int(m.group(1)) not in ids:
            remove_job_if_exists(job.id)
    for lid in ids:
        schedule_provider_lineup_refresh(app, lid)


def _provider_lineup_refresh_job(lineup_id: int, retry: bool = False, owed_since: datetime = None):
    """A lineup's scheduled refresh, or the retry a refused one queued. A retry that runs
    re-anchors the interval on itself, as an EPG source's does (dev/changelog/1103)."""
    from .provider_lineups import refresh_standalone
    with _app.app_context():
        from . import db
        from .database import ProviderLineup
        lineup = db.session.get(ProviderLineup, lineup_id)
        if lineup is None or not lineup.enabled:
            return
        if owed_since is not None and lineup.last_success_at and lineup.last_success_at >= owed_since:
            log.info('Lineup %d was refreshed since the restart - its retry has nothing to do', lineup_id)
            return
    try:
        outcome = refresh_standalone(_app, lineup_id)
    except Exception:
        log.exception('Refresh of lineup %d failed', lineup_id)
        outcome = None
    if isinstance(outcome, admission.Refusal):
        defer_provider_lineup_refresh(lineup_id, outcome.reason)
    elif retry:
        schedule_provider_lineup_refresh(_app, lineup_id, force_reschedule=True)


def defer_provider_lineup_refresh(lineup_id: int, reason: str) -> datetime | None:
    """Queue one retry of a refused lineup refresh, `sync.tester_defer_retry_minutes` out:
    the knob and the one-shot shape a deferred EPG source refresh uses. Returns when it
    will run, or None with no scheduler. The reason goes to the log."""
    from .config import load_config
    run_date = None
    if _scheduler is not None:
        minutes = load_config().get('sync', {}).get('tester_defer_retry_minutes', 20) or 20
        run_date = datetime.utcnow() + timedelta(minutes=minutes)
        _add_job(func=_provider_lineup_refresh_job, trigger='date', run_date=run_date,
                 id=provider_lineup_retry_job_id(lineup_id), replace_existing=True,
                 kwargs={'lineup_id': lineup_id, 'retry': True})
    log.info('Deferred refresh of lineup %d - %s; retry at %s', lineup_id, reason, run_date)
    return run_date


def epg_source_schedule() -> dict:
    """{source_id: {'next': ..., 'retry': ...}} naive UTC, read off the jobs that will
    really fire. Empty with no scheduler."""
    out: dict = {}
    if _scheduler is None:
        return out
    for job in _scheduler.get_jobs():
        m = re.match(r'^epg_source_refresh(_retry)?_(\d+)$', job.id)
        if m and job.next_run_time is not None:
            out.setdefault(int(m.group(2)), {})['retry' if m.group(1) else 'next'] = \
                to_naive_utc(job.next_run_time)
    return out


# ── Deferred occurrences ────────────────────────────────────────────────────────────
#
# A background job that yields to a recording used to simply return, dropping the occurrence
# entirely: the next attempt was a whole interval away, and nothing said so. One 30-minute
# recording on 2026-09-10 landed on all four accounts' staggered sync slots at once and turned
# a 24h interval into a 48h gap (dev/changelog/941).
#
# These helpers are the shared half of deferring instead of dropping - they answer "when could
# this job actually run", so a caller can queue one one-shot retry there rather than polling
# and raising a skip record every time round. Deliberately generic: account sync and the
# scheduled health-check jobs have the identical skip-and-drop shape and both call in here.

#: What to assume an occurrence needs when nothing has ever measured it. A real account sync
#: took 2-4 minutes across the 2026-09-09 logs, and a job with no history gets the top of that
#: range rather than zero - a zero-length window makes every instant look free, which is the
#: bug the existing 5-minute lookahead already has.
DEFAULT_OCCURRENCE_SECONDS = 240

#: Multiplier over a measured estimate. A gap sized to the exact average is a coin flip, since
#: half of all runs are longer than their own average.
OCCURRENCE_SAFETY_FACTOR = 1.5

#: Stop looking for a slot past this. Beyond it the honest answer is "it cannot catch up",
#: which is what the overdue alert says - a retry queued two days out would be a worse lie
#: than the one this whole change removes.
MAX_DEFERRAL_HORIZON_HOURS = 48

#: How far ahead an IN_PROGRESS recording past its stop time still blocks. It is finishing
#: (the stop job has just fired) or overrunning, and either way it occupies the present. A
#: window of (now, now) is empty and blocks nothing, so a retry deferred past such a
#: recording was aimed at "now" from inside the running retry job, which APScheduler then
#: skipped as a second instance of the same job id and dropped (dev/docs/BUGS.md 2026-10-18
#: 04:07 PM, found by the full-stack long run, dev/changelog/1224).
OVERRUN_BLOCK = timedelta(minutes=5)


def occurrence_seconds(estimate_seconds) -> float:
    """How much clear time a job needs, from its measured average runtime."""
    if not estimate_seconds or estimate_seconds <= 0:
        return float(DEFAULT_OCCURRENCE_SECONDS)
    return estimate_seconds * OCCURRENCE_SAFETY_FACTOR


def recording_windows(*, include_active: bool = True, lead_minutes: int = 0,
                      now: datetime = None) -> list:
    """[(start, end)] naive-UTC intervals a recording guard would refuse to start inside.

    An IN_PROGRESS recording occupies from `now` to its stop time; one already past its stop
    time (finishing, or overrunning) occupies the next OVERRUN_BLOCK, so it still blocks the
    present. A SCHEDULED one
    occupies from `lead_minutes` BEFORE its start - the window the guard actually refuses in -
    through its stop time.

    The two parameters mirror the caller's own guard settings rather than re-deciding them: a
    window here that disagreed with the guard would aim a retry straight back into a skip.
    `include_active=False` is a caller whose in-progress guard is switched off; `lead_minutes=0`
    is one whose lookahead guard is off, and a scheduled recording then blocks only from its
    actual start.

    Must be called inside an app context.
    """
    from .database import Recording, REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS

    now = now or datetime.utcnow()
    windows = []

    if include_active:
        for rec in Recording.query.filter_by(status=REC_STATUS_IN_PROGRESS).all():
            end = rec.stop_time or now
            windows.append((now, end if end > now else now + OVERRUN_BLOCK))

    for rec in Recording.query.filter(
        Recording.status == REC_STATUS_SCHEDULED,
        Recording.stop_time > now,
    ).all():
        start = rec.start_time - timedelta(minutes=lead_minutes)
        windows.append((start, max(rec.stop_time, start)))

    return windows


def _merge_windows(windows: list) -> list:
    """Sorted, non-overlapping copy of [(start, end)]. Touching intervals merge."""
    ordered = sorted((w for w in windows if w[1] > w[0]), key=lambda w: w[0])
    merged = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def first_free_slot(needed_seconds: float, windows: list, *, now: datetime = None,
                    horizon_hours: int = MAX_DEFERRAL_HORIZON_HOURS):
    """First moment from `now` where `needed_seconds` clears every window, or None.

    None means "no such gap within the horizon" - a real answer the caller reports, not a
    failure. Queueing a retry anyway would just re-run the guard and defer again.

    The gap is sized to the whole run, not to its start: a job that begins in a five-minute
    hole and needs four minutes still has to FINISH before the next recording's guard window
    opens, which is what the existing lookahead never checked.
    """
    now = now or datetime.utcnow()
    deadline = now + timedelta(hours=horizon_hours)
    needed = timedelta(seconds=needed_seconds)

    candidate = now
    for start, end in _merge_windows(windows):
        if end <= candidate:
            continue
        if start - candidate >= needed:
            break
        candidate = max(candidate, end)

    return None if candidate > deadline else candidate


def _sync_job_times(pattern: str) -> dict:
    """{account_id: earliest naive-UTC next_run_time} over the sync jobs matching `pattern`.

    One get_jobs() call per caller. Never reach for this per row - the two public wrappers
    below are batched for exactly that reason.
    """
    if _scheduler is None:
        return {}
    times = {}
    for job in _scheduler.get_jobs():
        m = re.match(pattern, job.id)
        if not m or job.next_run_time is None:
            continue
        account_id = int(m.group(1))
        when = to_naive_utc(job.next_run_time)
        if account_id not in times or when < times[account_id]:
            times[account_id] = when
    return times


def pending_sync_retries() -> dict:
    """{account_id: naive-UTC run time} for every queued deferred-sync retry.

    Derived from the jobstore, never stored: the queued retry's existence IS the fact that this
    account owes a sync, so no second copy can go stale and no teardown path has to remember to
    clear it. Same argument as pending_hide_materialize() below, and the reason this change adds
    no column - Account.next_sync_at could not carry a catch-up time anyway, because
    schedule_account_sync() seeds the INTERVAL trigger from it and would re-anchor the regular
    schedule on the catch-up.
    """
    return _sync_job_times(r'^account_sync_retry_(\d+)$')


def next_sync_attempts() -> dict:
    """{account_id: when a sync will next actually be attempted}, naive UTC.

    The earliest of an account's regular interval job and any deferred-retry one-shot, read off
    the jobs that will really fire. Account.next_sync_at cannot answer this: it is written only
    when a sync succeeds and when the interval job is re-registered, so it goes stale the moment
    an occurrence is deferred - and it was already capable of sitting in the past, which is the
    "overdue" every surface displayed while the real job was hours away (dev/changelog/941).

    Empty when no scheduler is running, which is a real state (a test app, early startup) and
    not an error - accounts.next_sync_map() falls back to the stored column there.
    """
    return _sync_job_times(r'^account_sync(?:_retry)?_(\d+)$')


def _reserved_sync_windows(exclude_account_id: int) -> list:
    """Windows other accounts' syncs already claim, so a catch-up lands in a gap of its own.

    Admission refuses sync-while-sync, so four accounts released into one gap would produce one
    sync and three refusals - three more deferrals, three more skip records, and no catch-up.
    Spacing them is the cheaper half of the "one at a time" rule; the alternative was chaining
    each release off the previous sync's completion, which needs a completion hook and a queue
    that a restart could strand.

    Each window is sized by that account's own runtime estimate, not a shared constant: a
    34,012-channel sync and an 8,804-channel one are not the same job.
    """
    from .accounts import get_sync_duration_estimate

    if _scheduler is None:
        return []

    reserved = []
    for job in _scheduler.get_jobs():
        m = re.match(r'^account_sync(?:_retry)?_(\d+)$', job.id)
        if not m or job.next_run_time is None:
            continue
        other_id = int(m.group(1))
        if other_id == exclude_account_id:
            continue
        start = to_naive_utc(job.next_run_time)
        estimate, _ = get_sync_duration_estimate(other_id)
        reserved.append((start, start + timedelta(seconds=occurrence_seconds(estimate))))
    return reserved


def _account_sync_job(account_id: int, retry: bool = False, owed_since: datetime = None):
    """`retry` is True on the one-shot a deferral queued. When that run actually happens,
    the account's regular schedule is re-anchored on it (_reanchor_account_sync). `owed_since` is
    set on the one a restart armed for a sync it cut off: a sync that succeeded since has done it."""
    with _app.app_context():
        from . import db
        from .config import load_config
        from .database import Account, Recording, REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS
        from .accounts import sync_account

        account = db.session.get(Account, account_id)
        if account is None or not account.sync_enabled:
            return
        if owed_since is not None and account.last_sync_at and account.last_sync_at >= owed_since:
            log.info('Account %d has synced since the restart - its retry has nothing to do', account_id)
            return

        cfg = load_config()
        sync_cfg = cfg.get('sync', {})
        within_minutes = sync_cfg.get('skip_sync_if_recording_within_minutes', 5)
        guard_active = sync_cfg.get('skip_sync_if_recording_active', True)

        if guard_active:
            active = Recording.query.filter_by(status=REC_STATUS_IN_PROGRESS).first()
            if active:
                _defer_sync_past_recording(
                    account_id, account.name, sync_cfg,
                    f'Recording "{active.name}" (#{active.id}) is in progress')
                return

        if within_minutes > 0:
            cutoff = datetime.utcnow() + timedelta(minutes=within_minutes)
            upcoming = Recording.query.filter(
                Recording.status == REC_STATUS_SCHEDULED,
                Recording.start_time <= cutoff,
            ).order_by(Recording.start_time).first()
            if upcoming:
                _defer_sync_past_recording(
                    account_id, account.name, sync_cfg,
                    f'Recording "{upcoming.name}" (#{upcoming.id}) starts within '
                    f'{within_minutes} minutes')
                return

        # Sync yields to an active test run (DESIGN-concurrency.md 5.2, gap G3) and to
        # another in-flight sync. Unlike the recording guards above this one retries, so a
        # multi-hour test run can't starve sync.
        #
        # The decision is made inside sync_account(), under the admission lock, in the same
        # breath as the registration - it is deliberately NOT a channel_tester.is_running()
        # check here. That is what this used to be, and it lost the race it was written to
        # win: the check ran in the 4ms window before the tester registered itself
        # (app/admission.py, dev/changelog/679).
        ran_at = datetime.utcnow()
        try:
            outcome = sync_account(_app, account_id)
        except Exception as exc:
            log.error('Account sync failed for account %d: %s', account_id, exc)
            outcome = None
        if isinstance(outcome, admission.Refusal):
            _defer_sync_for_contention(account_id, account.name, sync_cfg, outcome.reason)
        elif retry:
            _reanchor_account_sync(account_id, ran_at)


def _reanchor_account_sync(account_id: int, ran_at: datetime):
    """Move an account's regular sync to one interval after a deferred sync actually ran.

    Without this the interval trigger keeps its original phase, so an account deferred behind
    another account's sync on the same schedule collides with it again on every occurrence -
    a skip, a retry 20 minutes later, and a skip record in the history every other run,
    forever (dev/docs/BUGS.md 2026-09-23 @ 09:15:49 AM). Done when the retry RUNS, never when
    it is queued: a deferral must not move the schedule for a sync that has not happened.
    schedule_account_sync() seeds the trigger from next_sync_at and spaces it from the other
    accounts' jobs, so this only has to say where the next run belongs."""
    from . import db
    from .config import load_config
    from .database import Account

    interval = None

    @retry_on_locked()
    def _set_next_sync_and_commit():
        nonlocal interval
        account = db.session.get(Account, account_id)
        if account is None or not account.sync_enabled:
            return
        interval = account_sync_interval_hours(account, load_config())
        account.next_sync_at = ran_at + timedelta(hours=interval)
        db.session.commit()

    _set_next_sync_and_commit()
    if interval is not None:
        schedule_account_sync(_app, account_id, force_reschedule=True)
        log.info('Sync schedule for account %d re-anchored on its deferred run: every %dh from %s',
                 account_id, interval, ran_at)

    # EPG cleanup is no longer piggybacked here - it runs from the visible daily
    # db_maintenance_daily job (schedule_db_maintenance) so it's controllable on /jobs.


def restart_schedule_after_manual_sync(account_id: int, ran_at: datetime) -> bool:
    """Let a manual sync stand in for the account's next scheduled one: move the interval
    to one period after `ran_at`, the manual sync's start (dev/changelog/1134). Returns
    whether the schedule moved. Needs an app context.

    Only a manual sync that SUCCEEDED moves it, judged by `last_sync_at`, which only the
    success commit writes - never by the sync thread having returned, which it does after a
    failure or a cancel too. A failed manual sync leaves the scheduled one standing, because
    that sync is still wanted. A deferred retry queued before the manual sync is dropped with
    the old slot: it was retrying work the manual sync has just done, and left in place it
    would run a second full sync shortly after, which is what the user asked to avoid."""
    from . import db
    from .database import Account

    account = db.session.get(Account, account_id)
    if account is None or not account.sync_enabled:
        return False
    if account.last_sync_at is None or account.last_sync_at < ran_at:
        log.info('Manual sync of account %d did not succeed - its next scheduled sync stays '
                 'where it was', account_id)
        return False
    remove_job_if_exists(sync_retry_job_id(account_id))
    _reanchor_account_sync(account_id, ran_at)
    return True


def sync_retry_job_id(account_id: int) -> str:
    """Job id of an account's pending deferred-sync retry. Public so the teardown
    paths that remove account_sync_<id> can remove this one in the same breath."""
    return f'account_sync_retry_{account_id}'


def _defer_sync_past_recording(account_id: int, account_name: str, sync_cfg: dict, reason: str):
    """A recording blocks this sync: queue one retry at the first gap long enough to finish
    it, instead of dropping the occurrence for a whole sync interval (dev/changelog/941).

    Why one dated retry rather than a poll: a 20-minute poll across a 4-hour recording writes
    a dozen SKIPPED rows into the account's sync history to say the same thing twelve times.
    The slot is computed from the recordings already on the books, so one retry lands where
    the job can actually run - and because it re-enters _account_sync_job, a recording
    scheduled in the meantime simply defers it again rather than forcing a sync through.

    Same one-shot DateTrigger and same job id as the contention deferral above, for the same
    reason (the interval trigger is not touched until the retry runs). Sharing the id means `replace_existing` collapses a contention deferral and a
    recording deferral into one pending retry, /jobs already renders it, and the teardown paths
    in schedule_account_sync() already remove it.
    """
    from .accounts import get_sync_duration_estimate, record_skipped_sync, update_overdue_alert
    from .tz_utils import format_local

    run_date = None
    if _scheduler is None:
        # A scheduler-less app (a test app, an early-startup path) has nowhere to queue the
        # retry, so the skip record is the only surface - same degenerate case the hide-rule
        # deferral below names. Production always has a scheduler.
        why = 'There was nowhere to queue a retry'
        log.warning('Sync for account %d not deferred - %s; no scheduler to queue a retry on',
                    account_id, reason)
    else:
        needed = occurrence_seconds(get_sync_duration_estimate(account_id)[0])
        windows = recording_windows(
            include_active=sync_cfg.get('skip_sync_if_recording_active', True),
            lead_minutes=sync_cfg.get('skip_sync_if_recording_within_minutes', 5),
        ) + _reserved_sync_windows(account_id)
        run_date = first_free_slot(needed, windows)
        why = (f'No gap long enough to finish a sync was found in the next '
               f'{MAX_DEFERRAL_HORIZON_HOURS} hours')

    if run_date is None:
        # Nothing within the horizon is clear enough to finish a sync in. Saying so beats
        # queueing a retry that would only defer again on arrival; update_overdue_alert()
        # below is what carries this to a surface once the account is actually behind.
        remove_job_if_exists(sync_retry_job_id(account_id))
        record_skipped_sync(
            account_id,
            f'{reason} - this sync was skipped automatically. {why}, so it will run at its '
            'next regular time.')
        log.warning('Skipped sync for account %d - %s; no retry queued (%s)',
                    account_id, reason, why)
    else:
        _add_job(
            func=_account_sync_job,
            trigger='date',
            run_date=run_date,
            id=sync_retry_job_id(account_id),
            replace_existing=True,
            kwargs={'account_id': account_id, 'retry': True},
        )
        record_skipped_sync(
            account_id,
            f'{reason} - this sync was deferred automatically and will retry at '
            f'{format_local(run_date)}.')
        log.info('Deferred sync for account %d - %s; retry at %s', account_id, reason, run_date)

    update_overdue_alert(account_id, sync_cfg)


def _defer_sync_for_contention(account_id: int, account_name: str, sync_cfg: dict, reason: str):
    """Skip this sync occurrence because something else holds the database axis, and queue
    one retry. `reason` is admission's own prose naming the blocker, so the alert says which
    actor it actually was rather than assuming the tester - since dev/changelog/679 a sync
    also yields to another in-flight sync.

    The config key stays `sync.tester_defer_retry_minutes`: it is the same knob with the
    same meaning (how long to wait before retrying a deferred sync), and renaming a live
    config key to widen its blurb is not worth breaking every existing config.yaml."""
    job_id = f'account_sync_{account_id}'
    retry_minutes = sync_cfg.get('tester_defer_retry_minutes', 20)

    if not retry_minutes or retry_minutes <= 0:
        _emit_job_skipped(
            job_id, f'Sync: {account_name}',
            f'{reason[0].upper()}{reason[1:]} - this sync was skipped automatically. '
            'It will run again at its next regular time.',
            account_id=account_id,
        )
        log.info('Skipping sync for account %d - %s (no retry configured)', account_id, reason)
        return

    # A one-shot DateTrigger, NOT modify_job() on the interval trigger: APScheduler 3.x
    # recomputes every later fire from a modified next_run_time, and moving the schedule
    # for a sync that has not happened yet is wrong - it moves when the retry actually
    # runs (_reanchor_account_sync).
    # replace_existing collapses repeated deferrals into a single pending retry, and the
    # retry re-enters _account_sync_job, so all guards (recordings, and admission for the
    # tester and other syncs) re-run fresh.
    run_date = datetime.utcnow() + timedelta(minutes=retry_minutes)
    _add_job(
        func=_account_sync_job,
        trigger='date',
        run_date=run_date,
        id=sync_retry_job_id(account_id),
        replace_existing=True,
        kwargs={'account_id': account_id, 'retry': True},
    )
    _emit_job_skipped(
        job_id, f'Sync: {account_name}',
        f'{reason[0].upper()}{reason[1:]} - this sync was deferred automatically '
        f'and will retry in {retry_minutes} minutes.',
        account_id=account_id,
    )
    log.info('Deferred sync for account %d - %s; retry at %s', account_id, reason, run_date)


def health_check_retry_job_id(job_id: int) -> str:
    """Job id of a health-check job's pending deferred retry. Public so every teardown path
    that removes od_job_<id> removes this one in the same breath - a DateTrigger left behind
    would fire against a job that has been cancelled, paused or deleted."""
    return f'od_job_retry_{job_id}'


def _pending_retry(job_id: int) -> tuple:
    """(whether a deferred retry of this check is waiting, the channels it carries, the ones
    among a whole check's that a person picked). The channels are None for a retry of the whole
    check, and when none is waiting."""
    pending = (_scheduler.get_job(health_check_retry_job_id(job_id))
               if _scheduler is not None else None)
    if pending is None:
        return False, None, None
    args = [*pending.args, None, None]    # a retry stored before a part or a pick has fewer
    return True, args[1], args[2]


def _merged_retry(job_id: int, channel_id_subset, asked_for=None) -> tuple:
    """(channels, asked_for) of a check's one deferred retry once this deferral joins it. A
    check has a single retry slot, so a new deferral must not narrow or drop what a pending one
    already owes: the whole check (None) wins over any part of it, and two parts are both
    tested, in the order they were asked for. A part the whole check takes in becomes its
    `asked_for`, so a profile that skips channels checked lately does not skip those."""
    pending, owed, owed_asked = _pending_retry(job_id)
    if not pending:
        return channel_id_subset, list(asked_for or ())
    if owed is None or channel_id_subset is None:
        return None, sorted({*(owed or ()), *(owed_asked or ()), *(channel_id_subset or ()), *(asked_for or ())})
    return list(dict.fromkeys(list(owed) + list(channel_id_subset))), []


def health_check_slot(job_id: int, ct_cfg: dict):
    """The first time from now a whole run of this check fits between recordings, or None when
    none does inside the horizon."""
    from .database import get_job_duration_estimate
    needed = occurrence_seconds(get_job_duration_estimate(f'od_job_{job_id}')[0])
    return first_free_slot(needed, recording_windows(
        include_active=ct_cfg.get('skip_if_recording_active', True),
        lead_minutes=ct_cfg.get('skip_if_recording_within_minutes', 10),
    ))


def defer_health_check_past_recording(job_id: int, ct_cfg: dict, reason: str,
                                      channel_id_subset=None, asked_for=None):
    """A recording blocks this scheduled health-check run: queue one retry at the first gap
    long enough to finish it. Returns the retry time, or None when there is no such gap.

    The sync half of this is _defer_sync_past_recording above, and both exist for the same
    reason - a scheduled run that yields to a recording used to be dropped outright, so the
    next attempt was a whole schedule away with nothing saying so (dev/changelog/941).

    Sized from the run's own measured history rather than a constant: a 4-channel group and a
    400-channel one are not the same job. The retry re-enters the job through the same trigger
    the schedule uses, so every guard - the recording checks, the busy-tester check, admission -
    is asked again fresh.

    `channel_id_subset`: the channels of a partial run, carried on the retry so it does not
    come back as the whole check (dev/changelog/1934); None is the whole check. `asked_for` is
    run_on_demand_test_job()'s, carried the same way.
    """
    if _scheduler is None:
        # Nowhere to queue the retry - a test app or an early-startup path. The caller's own
        # run-log line is then the only record, which is what the None return tells it.
        log.warning('Health check job %d not deferred - %s; no scheduler to queue a retry on',
                    job_id, reason)
        return None

    run_date = health_check_slot(job_id, ct_cfg)

    if run_date is None:
        remove_job_if_exists(health_check_retry_job_id(job_id))
        log.warning('Skipped health check job %d - %s; no free slot within %dh',
                    job_id, reason, MAX_DEFERRAL_HORIZON_HOURS)
        return None

    subset, asked = _merged_retry(job_id, channel_id_subset, asked_for)
    args = [job_id]
    if subset is not None:
        args.append([int(c) for c in subset])
    elif asked:
        args += [None, [int(c) for c in asked]]
    _add_job(
        func=_on_demand_job_trigger,
        trigger='date',
        run_date=run_date,
        args=args,
        id=health_check_retry_job_id(job_id),
        replace_existing=True,
    )
    log.info('Deferred health check job %d - %s; retry at %s', job_id, reason, run_date)
    return run_date


def _defer_job_for_contention(job_id: str, job_label: str, func, reason: str,
                              retry_minutes: int = 30):
    """Skip this occurrence of a deferrable maintenance job because something heavier holds
    the database axis (app/admission.py), and queue one retry.

    The retry exists so a daily job can't starve: db_maintenance_daily and
    recording_retention_daily fire at fixed times, so a sync that reliably overlaps that
    time would otherwise defer them forever, and EPG/alert pruning that never runs is how
    the database grows without bound.

    Same one-shot DateTrigger as the sync deferral above, for the same APScheduler 3.x
    reason - never modify_job() on the cron trigger, which would drift every later fire.
    replace_existing collapses repeated deferrals into one pending retry, and the retry
    re-enters the job function, so admission is asked again fresh."""
    run_date = datetime.utcnow() + timedelta(minutes=retry_minutes)
    _add_job(
        func=func,
        trigger='date',
        run_date=run_date,
        id=f'{job_id}_retry',
        replace_existing=True,
    )
    # No object of its own to record this on, and none is needed: the retry queued just
    # above is what /jobs renders, named after this job and dated (dev/changelog/928).
    log.info('Deferred %s - %s; retry at %s', job_id, reason, run_date)


HIDE_MATERIALIZE_RETRY_JOB_ID = 'channel_hide_materialize_retry'


def _hide_materialize_retry_job(reason: str = None):
    """Re-apply the channel hide rules after a pass was refused for database contention.

    `reason` is never read here - it rides in the job's own kwargs so the Hide Channels page
    can name what blocked the pass for as long as the retry is pending, which is what
    pending_hide_materialize() reads back.
    """
    from . import channel_hiding
    with _app.app_context():
        result = channel_hiding.materialize('deferred rule pass')
        if not result.granted:
            defer_hide_materialize(result.reason)


def defer_hide_materialize(reason: str, retry_minutes: int = 15) -> None:
    """A hide-rule pass was refused: say so, and queue one retry.

    The rules themselves are already committed, so nothing is lost - what is stale is
    `Channel.hidden`, the answer every browse surface reads. A person who just saved a rule
    and sees nothing change is owed the reason, which is why this alerts rather than logging
    quietly - the Hide Channels page reads that reason back off the queued retry - and owed the
    work actually happening, which is why it retries rather than waiting for the next sync to
    pick it up by accident.

    Same one-shot DateTrigger as the sync and maintenance deferrals, for the same APScheduler
    3.x reason, and `replace_existing` collapses a burst of rule edits into one pending
    retry. The retry re-enters `materialize()`, so admission is asked again fresh.
    """
    run_date = datetime.utcnow() + timedelta(minutes=retry_minutes)
    if _scheduler is None:
        # A scheduler-less app (a test app, an early-startup path) has nowhere to queue the
        # retry, so there is no pending job for the page to read and the log line is the only
        # record. Production always has a scheduler - this is the degenerate case, not the one
        # the surface is built for.
        log.warning('Hide rules not applied - %s; no scheduler to queue a retry on', reason)
    else:
        _add_job(func=_hide_materialize_retry_job, trigger='date', run_date=run_date,
                 id=HIDE_MATERIALIZE_RETRY_JOB_ID, replace_existing=True,
                 kwargs={'reason': reason})
    log.info('Deferred hide-rule materialize - %s; retry at %s', reason, run_date)


def pending_hide_materialize() -> dict | None:
    """{'reason', 'retry_at'} while a refused hide-rule pass waits to retry, else None.

    Derived from the jobstore, never stored: the queued retry's existence IS the fact that
    the rules are saved but not yet applied, and it disappears once the retry succeeds - so
    no second copy of the state can go stale, and no teardown path has to remember to clear
    it. The reason rides in the job's kwargs because admission's prose is what names the
    blocker and nothing else records it (dev/changelog/928).
    """
    if _scheduler is None:
        return None
    try:
        job = _scheduler.get_job(HIDE_MATERIALIZE_RETRY_JOB_ID)
    except JobLookupError:
        return None
    if job is None or job.next_run_time is None:
        return None
    return {'reason': (job.kwargs or {}).get('reason') or '',
            'retry_at': to_naive_utc(job.next_run_time)}


_DAY_MAP = {1: 'sun', 2: 'mon', 3: 'tue', 4: 'wed', 5: 'thu', 6: 'fri', 7: 'sat'}


AUTO_RULES_EVALUATE_JOB_ID = 'auto_rules_evaluate'
AUTO_RULE_SWEEP_JOB_ID = 'auto_rule_sweep'
SPORTS_WORKER_JOB_ID = 'sports_worker'
# A tick decides whether a call is due; the pace itself is sports_data.call_spacing_seconds. This is
# only how often an idle worker looks: after a call the job wakes itself at the stored next call, so a
# pace under it still holds without a tick, and two APScheduler log lines, every few seconds.
SPORTS_WORKER_TICK_SECONDS = 15
#: How long a refused evaluation waits before asking admission again. Short, because what it
#: yields to is usually a sync finishing, and the sync's own import queued it.
_AUTO_RULES_RETRY_MINUTES = 5


def queue_auto_rule_evaluation(delay_seconds: int = 30, reason: str = '') -> bool:
    """Arm the one-shot that evaluates every enabled auto-record rule (DESIGN-autoschedule.md
    §4.1). A fixed id and replace_existing, so several guide imports finishing together - or a
    refused run and a fresh import - become one evaluation. False, and nothing queued, when no
    scheduler is running: a test app or a stopped one has nowhere to put it."""
    if not scheduler_is_live():
        return False
    run_date = datetime.utcnow() + timedelta(seconds=delay_seconds)
    # max_instances=2: a check asked for while the previous queued one is still running would
    # otherwise reach its run date, be skipped as "max instances reached" and - being a date
    # job - removed, so a rule saved during a long check would wait for the hourly sweep. The
    # second instance is refused by admission instead and queues itself again.
    _add_job(func=_auto_rules_evaluate_job, trigger='date', run_date=run_date,
             id=AUTO_RULES_EVALUATE_JOB_ID, replace_existing=True, max_instances=2,
             kwargs={'reason': reason or None})
    log.info('Auto-record rule check queued for %s%s', run_date,
             f' ({reason})' if reason else '')
    return True


def auto_rule_next_check():
    """When every enabled rule is next checked - the queued evaluation or the sweep,
    whichever comes first - as naive UTC, or None when no scheduler is running. Read from
    the jobs themselves, so the Rules page never states a time nothing is armed for."""
    if not scheduler_is_live():
        return None
    times = [job.next_run_time for job in (_scheduler.get_job(AUTO_RULES_EVALUATE_JOB_ID),
                                           _scheduler.get_job(AUTO_RULE_SWEEP_JOB_ID))
             if job is not None and job.next_run_time is not None]
    return to_naive_utc(min(times)) if times else None


def _auto_rules_evaluate_job(reason: str = None):
    """The queued evaluation. `reason` only names why it was queued, for /jobs."""
    with _app.app_context():
        _run_auto_rules('queued')


def schedule_auto_rule_sweep(app):
    """Register the periodic auto-record rule sweep, every auto_scheduling.sweep_interval_hours
    with a floor of 1 (§4.1: it is the only evaluation that notices a failed original's replay
    or the guide draining, so it cannot be turned off). Re-registered only when the interval
    changed, so a restart does not push the next tick back by a whole interval."""
    from .config import load_config
    raw = (load_config().get('auto_scheduling') or {}).get('sweep_interval_hours', 1)
    try:
        hours = max(1, int(raw))
    except (TypeError, ValueError):
        log.warning('auto_scheduling.sweep_interval_hours is %r, not a whole number of hours - '
                    'sweeping every hour', raw)
        hours = 1
    existing = _scheduler.get_job(AUTO_RULE_SWEEP_JOB_ID)
    interval = getattr(getattr(existing, 'trigger', None), 'interval', None)
    if (existing is not None and existing.next_run_time is not None
            and interval == timedelta(hours=hours)):
        return
    _add_job(func=_auto_rule_sweep_job, trigger='interval', hours=hours,
             id=AUTO_RULE_SWEEP_JOB_ID, replace_existing=True)
    log.info('Auto-record rule sweep scheduled every %s', counted(hours, 'hour'))


OUTPUT_CATEGORIES_REFRESH_JOB_ID = 'output_categories_refresh'
OUTPUT_CATEGORIES_HOURLY_JOB_ID = 'output_categories_hourly'


def queue_output_categories_refresh(trigger: str, label: str = '', delay_seconds: int = 30) -> bool:
    """Arm the one-shot that refreshes every channel collection, on the IPTV output or not
    (DESIGN-output-feed.md 17.6, dev/changelog/2260). A fixed id and replace_existing, so a sync that imports four
    EPG sources refreshes once; the run carries the last ask's trigger and label. False, and
    nothing queued, when no scheduler is running. max_instances=2 for
    queue_auto_rule_evaluation()'s reason: a second instance is refused by admission and queues
    itself again, where a skipped date job would be dropped."""
    if not scheduler_is_live():
        return False
    run_date = datetime.utcnow() + timedelta(seconds=delay_seconds)
    _add_job(func=_output_categories_refresh_job, trigger='date', run_date=run_date,
             id=OUTPUT_CATEGORIES_REFRESH_JOB_ID, replace_existing=True, max_instances=2,
             kwargs={'trigger': trigger, 'label': label or '', 'reason': label or None})
    log.info('Collections and IPTV output categories refresh queued for %s%s', run_date,
             f' ({label})' if label else '')
    return True


def note_check_ended() -> bool:
    """A health check run of any kind ended (channel_tester._end_run()): queue the dynamic
    categories' refresh when one of them has a bar. In an app context of its own, since a run
    ends on a thread that may hold none; one indexed read. False when nothing was queued."""
    if _app is None or not scheduler_is_live():
        return False
    with _app.app_context():
        from .dynamic_categories import check_ended
        return check_ended()


def _output_categories_refresh_job(trigger: str, label: str = '', reason: str = None):
    """The queued refresh. `reason` only names why it was queued, for /jobs. A refusal queues
    its own retry and records why on each category (channel_collections.refresh())."""
    with _app.app_context():
        from .channel_collections import refresh
        refresh(None, trigger, label)


def _output_categories_hourly_job():
    """The hourly refresh: a search can read a health score or a tag that a recording, a check
    or the owner moved, and none of those is a trigger of its own (17.6). One read and no
    ticket when there is no channel collection."""
    with _app.app_context():
        from .database import DYNAMIC_TRIGGER_HOURLY
        from .channel_collections import refresh
        try:
            refresh(None, DYNAMIC_TRIGGER_HOURLY)
        except Exception:
            log.exception('Collections and IPTV output categories hourly refresh failed')


def schedule_output_categories_refresh(app):
    """Register the hourly refresh of the IPTV output's dynamic categories. Left alone when it
    is already armed, so a restart does not push the next tick back by an hour."""
    existing = _scheduler.get_job(OUTPUT_CATEGORIES_HOURLY_JOB_ID)
    if existing is not None and existing.next_run_time is not None:
        return
    _add_job(func=_output_categories_hourly_job, trigger='interval', hours=1,
             id=OUTPUT_CATEGORIES_HOURLY_JOB_ID, replace_existing=True)


def scheduler_app():
    """The app whose scheduler is running here, or None when no scheduler is (a test app, or the
    second instance init_scheduler refused)."""
    return _app if _scheduler is not None else None


LINEUP_CONVERSIONS_JOB_ID = 'lineup_conversions'
#: How often an account waiting to become a lineup is tried: it waits for a moment when nothing
#: records, is checked or plays.
LINEUP_CONVERSIONS_EVERY = timedelta(minutes=2)


def schedule_lineup_conversions(soon: bool = False):
    """Keep the job while an account is becoming a lineup (app/lineup_conversion.py), and
    remove it when none is. `soon` runs it at once: a person has just said yes."""
    from . import db
    from .database import LINEUP_CONVERSION_ENDED, LineupConversion
    if _scheduler is None:
        return
    with _app.app_context():
        waiting = db.session.query(LineupConversion.id).filter(
            LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED)).first() is not None
    if not waiting:
        remove_job_if_exists(LINEUP_CONVERSIONS_JOB_ID)
        return
    _add_job(func=_lineup_conversions_job, trigger='interval',
             seconds=int(LINEUP_CONVERSIONS_EVERY.total_seconds()),
             next_run_time=datetime.utcnow() + timedelta(seconds=1 if soon else 60),
             id=LINEUP_CONVERSIONS_JOB_ID, replace_existing=True)


def _lineup_conversions_job():
    from .lineup_conversion import run_pending
    if not run_pending(_app):
        schedule_lineup_conversions()


GROUP_DELETE_SWEEP_JOB_ID = 'group_delete_sweep'
#: How often the delete sweep looks for a group whose delete date has come: a delete lands within
#: this of its time, and a wait on a check or a capture is re-asked this often.
GROUP_DELETE_SWEEP_EVERY = timedelta(minutes=5)


def schedule_group_deletes():
    """Run the delete sweep only while some group or channel collection has a delete date
    (dev/changelog/1839, dev/changelog/2260): with none there is no job at all. Called at start-up and after anything that sets, clears or
    deletes one; left alone when already registered, so a save does not push the next pass back.
    A no-op with no scheduler running (a test app)."""
    if _scheduler is None or _app is None:
        return
    with _app.app_context():
        from .database import ChannelCollection, ChannelGroup
        wanted = (ChannelGroup.query.filter(ChannelGroup.delete_at.isnot(None)).first() is not None
                  or ChannelCollection.query.filter(ChannelCollection.delete_at.isnot(None)).first() is not None)
    existing = _scheduler.get_job(GROUP_DELETE_SWEEP_JOB_ID)
    if wanted and existing is None:
        _add_job(func=_group_delete_sweep_job, trigger='interval',
                 seconds=int(GROUP_DELETE_SWEEP_EVERY.total_seconds()), id=GROUP_DELETE_SWEEP_JOB_ID,
                 replace_existing=True, coalesce=True, max_instances=1)
    elif not wanted and existing is not None:
        _scheduler.remove_job(GROUP_DELETE_SWEEP_JOB_ID)


def _group_delete_sweep_job():
    """Delete every group and channel collection whose delete date has come, or wait or keep
    it as channel_groups.delete_due_groups() and channel_collections.delete_due() say.
    Deregisters itself once nothing has a date. Not an admission client: each delete is the one
    a person's Delete makes, one at a time, not bulk work."""
    with _app.app_context():
        from .channel_collections import delete_due
        from .channel_groups import delete_due_groups
        try:
            delete_due_groups(datetime.utcnow())
        except Exception:
            log.exception('The merged channel delete sweep failed; it runs again in %s',
                          GROUP_DELETE_SWEEP_EVERY)
        try:
            delete_due(datetime.utcnow())
        except Exception:
            log.exception('The channel collection delete sweep failed; it runs again in %s',
                          GROUP_DELETE_SWEEP_EVERY)
    schedule_group_deletes()


def schedule_sports_worker(app):
    """Run TheSportsDB's worker only while there is work for it. With nothing followed and nothing
    stored there is no job at all, not just no call (dev/docs/DESIGN-sports-data.md 1). Each tick makes at most
    one call, at the pace app/sports_data.py stores, so a tick is cheap and a restart cannot burst.
    Left alone when already registered, so a save does not push the next tick back."""
    with app.app_context():
        from .sports_data import worker_needed
        wanted = worker_needed()
    existing = _scheduler.get_job(SPORTS_WORKER_JOB_ID)
    if wanted and existing is None:
        _add_job(func=_sports_worker_job, trigger='interval', seconds=SPORTS_WORKER_TICK_SECONDS,
                 id=SPORTS_WORKER_JOB_ID, replace_existing=True, coalesce=True, max_instances=1)
    elif not wanted and existing is not None:
        _scheduler.remove_job(SPORTS_WORKER_JOB_ID)
    # The automatic check of games nobody records lives and dies with the worker: with nothing
    # followed there are no games to check (dev/changelog/1806).
    from .game_check import SWEEP_EVERY
    sweep = _scheduler.get_job(GAME_CHECK_SWEEP_JOB_ID)
    if wanted and sweep is None:
        _add_job(func=_game_check_sweep_job, trigger='interval',
                 seconds=int(SWEEP_EVERY.total_seconds()), id=GAME_CHECK_SWEEP_JOB_ID,
                 replace_existing=True, coalesce=True, max_instances=1)
    elif not wanted and sweep is not None:
        _scheduler.remove_job(GAME_CHECK_SWEEP_JOB_ID)


GAME_CHECK_SWEEP_JOB_ID = 'game_check_sweep'
_game_sweep_lock = threading.Lock()
_game_sweep_busy = False


def _game_check_sweep_job():
    """Look for games nobody records whose league checks them (game_check.due_events()) and
    check each in turn, soonest first, on a thread of its own: a pass can hold the tester for
    minutes, and the scheduler's pool is what starts recordings. One such thread at a time; a
    sweep that finds one still working leaves the games to it and the next sweep."""
    global _game_sweep_busy
    with _game_sweep_lock:
        if _game_sweep_busy:
            return
        _game_sweep_busy = True
    try:
        threading.Thread(target=_game_check_sweep_work, daemon=True, name='game-check-sweep').start()
    except Exception:
        with _game_sweep_lock:
            _game_sweep_busy = False
        raise


#: Job ids whose runs take the tester and matter more than a game nobody records: a recording's
#: own checks, and the health checks.
_TESTER_JOB_PREFIXES = ('gamecheck_', 'precheck_', 'od_job_')
#: How far ahead such a job holds the sweep back: about one pass of six checks.
_TESTER_JOB_AHEAD = timedelta(minutes=10)


def tester_wanted_soon(exclude_recording: int = None, health_checks: bool = True) -> bool:
    """Whether a recording's check or a health check is due within _TESTER_JOB_AHEAD and will
    take the tester, so the sweep should leave it free rather than start another game, and a
    person's check of a game gives it up (dev/changelog/1835). precheck_<id> and gamecheck_<id>
    are registered for every recording and decide when they fire whether to check, so one
    counts only while its check is switched on, and a game check only for a recording linked to
    a game. `exclude_recording` leaves out that recording's own jobs: a recording's game check on
    its league's numbers asks, and must not give the tester up to its own pre-check
    (dev/changelog/1840). `health_checks=False` asks about recordings' checks only: a recording's
    own check gives way to another recording's, never to a health check. False with no scheduler
    running."""
    from datetime import timezone
    if _scheduler is None:
        return False
    horizon = datetime.now(timezone.utc) + _TESTER_JOB_AHEAD
    own = ({f'precheck_{exclude_recording}', f'gamecheck_{exclude_recording}'}
           if exclude_recording is not None else set())
    due = [job.id for job in _scheduler.get_jobs()
           if job.id.startswith(_TESTER_JOB_PREFIXES) and job.next_run_time is not None
           and job.next_run_time <= horizon and job.id not in own
           and (health_checks or not job.id.startswith('od_job_'))]
    if not due:
        return False
    if any(j.startswith('od_job_') for j in due):
        return True
    with _app.app_context():
        from . import db
        from .config import config_default, load_config
        from .database import RecordingSports
        from .game_check import settings
        cfg = load_config()
        pre = cfg.get('channel_testing', {}).get('pre_check', {})
        if any(j.startswith('precheck_') for j in due) and pre.get(
                'enabled', config_default('channel_testing.pre_check.enabled')):
            return True
        games = {int(j.split('_', 1)[1]) for j in due if j.startswith('gamecheck_')}
        if not games or not settings(cfg)['enabled']:
            return False
        return db.session.query(RecordingSports.recording_id).filter(
            RecordingSports.recording_id.in_(games), RecordingSports.removed_at.is_(None)).first() is not None


def _on_check_sweep(tried: set) -> bool:
    """The PPV, event and team channels of every game that is on and due its check
    (game_check.on_events(), DESIGN-sports-data.md 20.3), soonest started first. Each game is asked
    once a sweep (`tried`): one that gave the tester up is still due at the next. False when the
    tester is busy or wanted, which ends the sweep."""
    from . import game_check as gc
    from .channel_tester import start_game_check
    while True:
        with _app.app_context():
            from .config import load_config
            due = [e.id for e in gc.on_events(load_config(), datetime.utcnow()) if e.id not in tried]
        if not due:
            return True
        event_id = due[0]
        if tester_wanted_soon():
            log.info('Game check sweep: a recording\'s check or a health check is due soon, so '
                     'the games that are on wait for the next sweep')
            return False
        tried.add(event_id)
        try:
            refusal = start_game_check(_app, event_id, manual=False, wait=True, on=True)
        except Exception:
            log.exception('Game check sweep: event %d raised while it was on', event_id)
            with _app.app_context():
                gc.note_on_done(event_id)
            continue
        if refusal is None:
            continue
        log.info('Game check sweep: event %d - %s', event_id, refusal.words)
        if refusal.busy:
            return False
        with _app.app_context():
            gc.note_on_done(event_id)


def _game_check_sweep_work():
    """The sweep's thread: the games that are on first (_on_check_sweep()), which have the shortest
    time left, and again between the others; then each due game checked and its result kept on it (a game none of whose
    channels can be checked is noted too, so it is not asked again). The tester being busy ends
    the sweep; the next one tries again while the game is still inside its lead. With every check
    before a game done, the automatic health checks of leagues and teams get the tester
    (_auto_check_sweep())."""
    global _game_sweep_busy
    from . import game_check as gc
    from .channel_tester import start_game_check
    try:
        with _app.app_context():
            from .config import load_config
            due = [(e.id, gc.game_start(e)) for e in gc.due_events(load_config(), datetime.utcnow())]
        tried = set()
        finished = _on_check_sweep(tried)
        for event_id, _start in due if finished else ():
            if not _on_check_sweep(tried):
                finished = False
                break
            if tester_wanted_soon():
                log.info('Game check sweep: a recording\'s check or a health check is due soon, so '
                         'the rest wait for the next sweep')
                finished = False
                break
            try:
                refusal = start_game_check(_app, event_id, manual=False, wait=True)
            except Exception as exc:
                log.exception('Game check sweep: event %d raised', event_id)
                with _app.app_context():
                    gc.note_event_pass(event_id, f'The check ended on an error: {exc}', None, manual=False)
                continue
            if refusal is None:
                continue
            if refusal.busy:
                log.info('Game check sweep: %s', refusal.words)
                finished = False
                break
            with _app.app_context():
                gc.note_event_pass(event_id, refusal.words, None, manual=False)
            log.info('Game check sweep: event %d - %s', event_id, refusal.words)
        if finished:
            _auto_check_sweep()
    except Exception:
        log.exception('Game check sweep raised')
    finally:
        with _game_sweep_lock:
            _game_sweep_busy = False


def _wanted_before_auto_check() -> bool:
    """Whether anything else wants the tester, so a game's automatic health check gives it up
    (app/game_auto_check.py): it is the tester's lowest priority. A recording's check or a health
    check due soon (tester_wanted_soon()), a check waiting in line (app/check_line.py) or a check
    before a game (game_check.due_events()) or while one is on (on_events()) that is due."""
    if tester_wanted_soon():
        return True
    with _app.app_context():
        from . import check_line
        from .config import load_config
        from .game_check import due_events, on_events
        cfg, now = load_config(), datetime.utcnow()
        return check_line.anything_ready() or bool(due_events(cfg, now)) or bool(on_events(cfg, now))


def _auto_check_yield(g):
    """What a pass of `g` asks between its checks: whether anything else wants the tester, or the
    answer it runs on was changed or switched off since it started."""
    def ask():
        if _wanted_before_auto_check():
            return True
        from . import game_auto_check as gac
        with _app.app_context():
            from .config import load_config
            return gac.answer_now(g.event_id, load_config()) != g.answer
    return ask


def _auto_check_sweep():
    """One pass over each game whose automatic health check has something to do
    (game_auto_check.due()), soonest first, while nothing else wants the tester. A pass that gave
    the tester up, or found it busy, ends the sweep; the next one goes on."""
    from . import game_auto_check as gac
    from .channel_tester import start_game_check
    from .game_check import STOP_YIELD
    with _app.app_context():
        from .config import load_config
        games = gac.due(load_config(), datetime.utcnow())
    for g in games:
        if _wanted_before_auto_check():
            log.info('Automatic health checks: another check wants the tester, so the rest wait for '
                     'the next sweep')
            return
        with _app.app_context():
            from .config import load_config
            # A person may have changed or switched off the answer while this sweep ran.
            if gac.answer_now(g.event_id, load_config()) != g.answer:
                continue
        g.yield_to = _auto_check_yield(g)
        try:
            refusal = start_game_check(_app, g.event_id, manual=False, wait=True, auto=g)
        except Exception:
            log.exception('Automatic health checks: event %d raised; it is looked at again within the hour',
                          g.event_id)
            gac.note_look(g, raised=True)
            continue
        gac.note_look(g, refusal)
        if refusal is not None:
            log.info('Automatic health checks: event %d - %s', g.event_id, refusal.words)
            if refusal.busy:
                return
        elif g.result is not None and g.result.stop == STOP_YIELD:
            return


def _sports_worker_job():
    with _app.app_context():
        from .sports_data import next_call_at, tick
        tick()
        due = next_call_at()
    _wake_sports_worker_at(due)


def _wake_sports_worker_at(due):
    """Bring the worker's next tick forward to `due` (naive UTC) when that is sooner than its interval
    would. A time already past is left to the interval: an idle worker's stored time stays in the
    past, and waking for it would tick without end."""
    if due is None or due <= datetime.utcnow():
        return
    job = _scheduler.get_job(SPORTS_WORKER_JOB_ID) if _scheduler is not None else None
    if job is None or job.next_run_time is None or to_naive_utc(job.next_run_time) <= due:
        return
    _modify_job(SPORTS_WORKER_JOB_ID, next_run_time=due)


SPORTS_MATCH_JOB_ID = 'sports_match'


def queue_sports_match(delay_seconds: int = 60, reason: str = '') -> bool:
    """Arm the one-shot that matches TheSportsDB's events to the guide (app/sports_match.py,
    DESIGN-sports-data.md 6.6). A fixed id, so several asks become one run, and a run already armed
    is only ever brought forward: an ask that would land later leaves it where it is. The worker
    asks again after every answer, and replacing the date each time held a guide import's match for
    33 minutes on 2026-11-14 (dev/changelog/1576). False, and nothing queued, when no scheduler is
    running."""
    if not scheduler_is_live():
        return False
    run_date = datetime.utcnow() + timedelta(seconds=delay_seconds)
    job = _scheduler.get_job(SPORTS_MATCH_JOB_ID)
    armed = to_naive_utc(job.next_run_time) if job is not None and job.next_run_time else None
    if armed is not None and armed <= run_date:
        log.info('Sports schedule match already queued for %s, sooner than this ask%s', armed,
                 f' ({reason})' if reason else '')
        return True
    _add_job(func=_sports_match_job, trigger='date', run_date=run_date, id=SPORTS_MATCH_JOB_ID,
             replace_existing=True, max_instances=2, kwargs={'reason': reason or None})
    log.info('Sports schedule match queued for %s%s', run_date, f' ({reason})' if reason else '')
    return True


EPG_CHECK_JOB_ID = 'epg_check'


def queue_epg_check(delay_seconds: int = 120, reason: str = '') -> bool:
    """Arm the one-shot that compares each account's EPG sources for the scorecard
    (app/epg_scorecard.py::run_check, dev/changelog/1717). A fixed id, so the imports of one
    sync become one run, and an armed run is only ever brought forward, as
    queue_sports_match(). False, and nothing queued, when no scheduler is running."""
    if not scheduler_is_live():
        return False
    run_date = datetime.utcnow() + timedelta(seconds=delay_seconds)
    job = _scheduler.get_job(EPG_CHECK_JOB_ID)
    armed = to_naive_utc(job.next_run_time) if job is not None and job.next_run_time else None
    if armed is not None and armed <= run_date:
        return True
    _add_job(func=_epg_check_job, trigger='date', run_date=run_date, id=EPG_CHECK_JOB_ID,
             replace_existing=True, max_instances=2, kwargs={'reason': reason or None})
    log.info('EPG source check queued for %s%s', run_date, f' ({reason})' if reason else '')
    return True


def _epg_check_job(reason: str = None):
    """The queued check. `reason` only names why it was queued, for /jobs."""
    with _app.app_context():
        from .epg_scorecard import run_check
        run_check()


EVENT_CATEGORIES_JOB_ID = 'event_categories'


def queue_event_categories(delay_seconds: int = 90, reason: str = '') -> bool:
    """Arm the one-shot that counts which categories' guides carry event markers and marks the
    checks of any category whose answer changed (app/event_categories.py::run). A fixed id, so the
    imports of one sync become one run, and an armed run is only ever brought forward, as
    queue_sports_match(). False, and nothing queued, when no scheduler is running."""
    if not scheduler_is_live():
        return False
    run_date = datetime.utcnow() + timedelta(seconds=delay_seconds)
    job = _scheduler.get_job(EVENT_CATEGORIES_JOB_ID)
    armed = to_naive_utc(job.next_run_time) if job is not None and job.next_run_time else None
    if armed is not None and armed <= run_date:
        return True
    _add_job(func=_event_categories_job, trigger='date', run_date=run_date, id=EVENT_CATEGORIES_JOB_ID,
             replace_existing=True, max_instances=2, kwargs={'reason': reason or None})
    log.info('Event categories check queued for %s%s', run_date, f' ({reason})' if reason else '')
    return True


def _event_categories_job(reason: str = None):
    """The queued check. `reason` only names why it was queued, for /jobs."""
    with _app.app_context():
        from .event_categories import run
        run()


def _sports_match_job(reason: str = None):
    """The queued match. `reason` only names why it was queued, for /jobs."""
    with _app.app_context():
        from .sports_match import run
        run()


def _auto_rule_sweep_admitted():
    """Run now's half of the sweep: the KIND_RULES ticket is already held by the request
    (run_system_job_now), so this runs the evaluation without asking again."""
    with _app.app_context():
        from .auto_rules import TRIGGER_SWEEP, run_admitted
        from .database import record_job_run, JOB_RUN_SUCCESS, JOB_RUN_FAILED
        started = datetime.utcnow()
        try:
            run_admitted(TRIGGER_SWEEP)
        except Exception:
            record_job_run(AUTO_RULE_SWEEP_JOB_ID, started, datetime.utcnow(), JOB_RUN_FAILED)
            raise
        record_job_run(AUTO_RULE_SWEEP_JOB_ID, started, datetime.utcnow(), JOB_RUN_SUCCESS)


def _auto_rule_sweep_job():
    with _app.app_context():
        from .database import record_job_run, JOB_RUN_SUCCESS, JOB_RUN_FAILED
        started = datetime.utcnow()
        try:
            ran = _run_auto_rules('sweep')
        except Exception:
            log.exception('Auto-record rule sweep failed')
            record_job_run(AUTO_RULE_SWEEP_JOB_ID, started, datetime.utcnow(), JOB_RUN_FAILED)
            return
        if ran:
            record_job_run(AUTO_RULE_SWEEP_JOB_ID, started, datetime.utcnow(), JOB_RUN_SUCCESS)


def _run_auto_rules(kind: str) -> bool:
    """One evaluation of every enabled rule; a refusal re-queues it rather than dropping it.
    True when it ran."""
    from .auto_rules import TRIGGER_QUEUED, TRIGGER_SWEEP, run_evaluation, waiting_phrase
    outcome = run_evaluation(TRIGGER_SWEEP if kind == 'sweep' else TRIGGER_QUEUED)
    if isinstance(outcome, admission.Refusal):
        queue_auto_rule_evaluation(delay_seconds=_AUTO_RULES_RETRY_MINUTES * 60,
                                   reason=waiting_phrase(outcome))
        return False
    return True


def _hc_window_dispatch_job():
    from .check_window import dispatch_tick
    dispatch_tick(_app)


def _hc_window_close_job():
    from .check_window import window_close
    window_close(_app)


def _register_window_close_job(ct_cfg):
    """(Re)register hc_window_close's CronTrigger at the window's end time. Split out of
    schedule_check_window_jobs() so reschedule_window_jobs() can re-point it alone when
    channel_testing.window.end changes, without touching hc_window_dispatch's interval."""
    from .check_window import window_bounds
    from .tz_utils import get_display_tz_name
    _start_t, end_t = window_bounds(ct_cfg)
    tz_name = get_display_tz_name()
    _add_job(
        func=_hc_window_close_job,
        trigger='cron',
        hour=end_t.hour,
        minute=end_t.minute,
        timezone=tz_name,
        id='hc_window_close',
        replace_existing=True,
    )
    log.info('Maintenance window close scheduled daily at %02d:%02d %s',
             end_t.hour, end_t.minute, tz_name)


def schedule_check_window_jobs(app):
    """Register the maintenance window's two system jobs (app/check_window.py):
    hc_window_dispatch (interval - starts the next due window check) and hc_window_close
    (cron at the window's end time - hard-stops anything still running and reports leftover
    work). No 'enabled' flag to check - a window with no checks assigned to it costs
    nothing, so both are registered unconditionally."""
    from .config import load_config
    ct_cfg = load_config().get('channel_testing', {})
    dispatch_minutes = ct_cfg.get('window', {}).get('dispatch_interval_minutes', 5)

    existing_dispatch = _scheduler.get_job('hc_window_dispatch')
    if existing_dispatch is None or existing_dispatch.next_run_time is None:
        _add_job(
            func=_hc_window_dispatch_job,
            trigger='interval',
            minutes=dispatch_minutes,
            id='hc_window_dispatch',
            replace_existing=True,
        )
        log.info('Maintenance window dispatcher scheduled every %d minute(s)', dispatch_minutes)

    _register_window_close_job(ct_cfg)


def reschedule_window_jobs():
    """Re-register hc_window_close (its cron hour/minute follow channel_testing.window.end)
    and refresh every window check's displayed next-run time - called from the settings
    save path when window.start/end change, same shape as the sync.sync_interval_hours
    side effect at app/routes/settings.py's api_settings_field. start/end are re-read on
    every dispatcher tick and by hc_window_close directly, so this is purely about keeping
    hc_window_close's own CronTrigger and the DB's displayed next-run in sync - not a
    prerequisite for the new bounds to take effect."""
    from . import db
    from .config import load_config
    from .database import OnDemandTestJob, OD_JOB_STATUS_SCHEDULED

    ct_cfg = load_config().get('channel_testing', {})
    _register_window_close_job(ct_cfg)

    @retry_on_locked()
    def _refresh_window_job_times():
        for job in OnDemandTestJob.query.filter_by(
                recurring=True, recur_use_window=True,
                status=OD_JOB_STATUS_SCHEDULED).all():
            job.scheduled_start_time = next_on_demand_run_for_job(job, ct_cfg)
        db.session.commit()

    _refresh_window_job_times()


def schedule_config_backup(app):
    """Register a daily CronTrigger job for config backup."""
    from .config import load_config
    cfg = load_config()
    cb_cfg = cfg.get('config_backup', {})

    if not cb_cfg.get('enabled', True):
        log.info('Config backup disabled - not scheduling daily backup job')
        return

    hour = cb_cfg.get('backup_hour_et', 1)

    existing = _scheduler.get_job('config_backup_daily')
    if existing is not None and existing.next_run_time is not None:
        log.info('Config backup job already in store, next run: %s', existing.next_run_time)
        return

    from .tz_utils import get_display_tz_name
    tz_name = get_display_tz_name()
    _add_job(
        func=_config_backup_job,
        trigger='cron',
        hour=hour,
        minute=0,
        timezone=tz_name,
        id='config_backup_daily',
        replace_existing=True,
    )
    log.info('Config backup scheduled daily at %02d:00 %s', hour, tz_name)


def _config_backup_job():
    with _app.app_context():
        from .config import load_config
        from .config_backup import do_backup, get_backup_dir, prune_backups
        from .database import record_job_run, JOB_RUN_SUCCESS, JOB_RUN_FAILED
        cfg = load_config()
        cb_cfg = cfg.get('config_backup', {})
        backup_dir = get_backup_dir()
        keep_days = cb_cfg.get('backup_retention_days', 14)
        started = datetime.utcnow()
        try:
            do_backup(backup_dir=backup_dir)
            prune_backups(backup_dir=backup_dir, keep_days=keep_days)
        except Exception as exc:
            log.error('Config backup failed: %s', exc)
            record_job_run('config_backup_daily', started, datetime.utcnow(), JOB_RUN_FAILED)
        else:
            record_job_run('config_backup_daily', started, datetime.utcnow(), JOB_RUN_SUCCESS)


def schedule_recording_retention(app):
    """Register the daily recording-retention sweep. Registered unconditionally: the
    job itself reads recording.retention_days (and per-profile overrides) at run time,
    so turning retention on/off in Settings takes effect without a restart."""
    from .tz_utils import get_display_tz_name
    tz_name = get_display_tz_name()
    _add_job(
        func=_recording_retention_job,
        trigger='cron',
        hour=4,
        minute=0,
        timezone=tz_name,
        id='recording_retention_daily',
        replace_existing=True,
    )
    log.info('Recording retention sweep scheduled daily at 04:00 %s', tz_name)


def _recording_retention_job():
    """Delete terminal recordings (and their files) older than their effective
    retention window. Effective window = the recording's profile.retention_days when
    set, else the global recording.retention_days; a value <= 0 means never delete.
    Only COMPLETED/FAILED/ABORTED rows are ever eligible - active/scheduled ones are
    untouched.

    Yields the database axis to every other background actor (app/admission.py): this
    hydrates every terminal recording row and then deletes files, and nothing about it is
    urgent enough to run alongside a sync or a rebuild."""
    ticket = admission.try_start(admission.KIND_MAINTENANCE, 'recording retention')
    if not ticket.granted:
        _defer_job_for_contention('recording_retention_daily', 'Recording Retention',
                                  _recording_retention_job, ticket.reason)
        return
    try:
        _recording_retention_sweep()
    finally:
        admission.release(ticket)


def _recording_retention_sweep():
    with _app.app_context():
        from .config import load_config
        from .database import (
            Recording, record_job_run, delete_recording_row,
            JOB_RUN_SUCCESS, JOB_RUN_FAILED,
            REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED,
        )
        from .recorder import recording_disk_paths, recording_image_paths, delete_files

        started = datetime.utcnow()
        try:
            cfg = load_config()
            rec_cfg = cfg.get('recording', {})
            global_days = rec_cfg.get('retention_days', 0) or 0
            delete_file = rec_cfg.get('retention_delete_file', False)
            now = datetime.utcnow()
            candidates = Recording.query.filter(
                Recording.status.in_((REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED))
            ).all()

            doomed = []
            for rec in candidates:
                days = global_days
                if rec.profile is not None and rec.profile.retention_days is not None:
                    days = rec.profile.retention_days
                if not days or days <= 0:
                    continue
                # completed_at is the true "done" moment; fall back to stop_time then
                # created_at so a row missing later timestamps is still eligible.
                anchor = rec.completed_at or rec.stop_time or rec.created_at
                if anchor is None:
                    continue
                if now - anchor >= timedelta(days=days):
                    doomed.append(rec.id)

            deleted = 0
            for rid in doomed:
                paths = (recording_disk_paths(rid, cfg) if delete_file
                         else recording_image_paths(rid, cfg))
                unschedule_recording(rid)
                delete_recording_row(rid)
                delete_files(paths)
                deleted += 1

            if deleted:
                log.info(
                    'Recording retention: deleted %d recording(s) past their window (files %s)',
                    deleted, 'removed' if delete_file else 'kept on disk',
                )
        except Exception:
            record_job_run('recording_retention_daily', started, datetime.utcnow(), JOB_RUN_FAILED)
            raise
        else:
            record_job_run('recording_retention_daily', started, datetime.utcnow(), JOB_RUN_SUCCESS)


def schedule_db_maintenance(app):
    """Register the daily DB-maintenance sweep (dismissed-alert + EPG-entry retention).

    Registered unconditionally: the job reads alerts.keep_days / sync.epg_keep_days at run
    time, so retention windows change from Settings without a restart. Staggered off
    recording_retention_daily (04:00) so the /jobs overlap detector doesn't flag them."""
    from .tz_utils import get_display_tz_name
    tz_name = get_display_tz_name()
    _add_job(
        func=_db_maintenance_job,
        trigger='cron',
        hour=4,
        minute=30,
        timezone=tz_name,
        id='db_maintenance_daily',
        replace_existing=True,
    )
    log.info('DB maintenance sweep scheduled daily at 04:30 %s', tz_name)


def _db_maintenance_job():
    """Prune dismissed alerts and old EPG entries, and report on the WAL. Each sub-task is
    self-contained (its own app_context + retry_on_locked commit) so one failing doesn't
    skip the others - so this job's own recorded outcome is SUCCESS whenever it completed
    all three sub-tasks, even if one of them logged its own failure above.

    Yields the database axis to every other background actor (app/admission.py): EPG
    cleanup drags a full `programs` index rebuild behind it, which makes this the heaviest
    recurring job in the app and the one most worth keeping off a sync's back."""
    ticket = admission.try_start(admission.KIND_MAINTENANCE, 'database maintenance')
    if not ticket.granted:
        _defer_job_for_contention('db_maintenance_daily', 'Database Maintenance',
                                  _db_maintenance_job, ticket.reason)
        return
    try:
        _db_maintenance_sweep()
    finally:
        admission.release(ticket)


def _db_maintenance_sweep():
    from .alerts import cleanup_old_alerts
    from .accounts import cleanup_old_epg_entries
    from .database import record_job_run, JOB_RUN_SUCCESS

    started = datetime.utcnow()
    try:
        cleanup_old_alerts(_app)
    except Exception:
        log.exception('DB maintenance: alert cleanup failed')
    try:
        cleanup_old_epg_entries(_app)
    except Exception:
        log.exception('DB maintenance: EPG cleanup failed')
    try:
        from .host_checks import cleanup_old_checks
        cleanup_old_checks(_app)
    except Exception:
        log.exception('DB maintenance: host check cleanup failed')
    try:
        with _app.app_context():
            from .channel_collections import prune_history
            pruned = prune_history()
            if pruned:
                log.info('DB maintenance: %d old lines of channel collection history deleted', pruned)
    except Exception:
        log.exception('DB maintenance: channel collection history cleanup failed')
    try:
        _wal_maintenance(_app)
    except Exception:
        log.exception('DB maintenance: WAL check failed')

    with _app.app_context():
        record_job_run('db_maintenance_daily', started, datetime.utcnow(), JOB_RUN_SUCCESS)


def _wal_maintenance(app):
    """Log the WAL size every day, and truncate it only when it is over the configured limit.

    **The log line is the point, not the truncate.** dvr.db-wal's size is a high-water mark
    with no timestamp on it, so a one-off reading cannot say what grew it - which is why
    2758.7MB of WAL against a 1598.6MB database could only be explained by inference
    (dev/changelog/424). A daily reading turns that into a series: the day a number jumps is
    the day to go looking, and the per-operation lines at the sync and index-rebuild
    close-outs then say which operation it was.

    **Truncating unconditionally would be a bug, not thoroughness.** journal_size_limit
    already gives the tail back on the first commit after a checkpoint rewinds the WAL, so in
    normal operation there is nothing here to reclaim, and a nightly wal_checkpoint(TRUNCATE)
    would take a healthy few-MB file to zero and make the next day's writes re-extend it from
    scratch - pure churn, every night, forever. Over the limit means the opposite: no
    rewinding checkpoint has managed to run at all (a reader has been pinning the WAL), which
    is the one case the pragma cannot fix on its own and the only one worth blocking writers
    briefly to repair. 04:30 is when that is cheapest.

    A partial checkpoint (busy=1) is a normal outcome under a live reader, not a failure.
    """
    from . import db
    from .db_utils import (BACKGROUND_BIND, _wal_size_limit_pragma_value,
                           current_wal_size_bytes)
    from .fmt_utils import fmt_bytes

    with app.app_context():
        limit = _wal_size_limit_pragma_value(app.config['SQLITE_WAL_SIZE_LIMIT_MB'])
        before = current_wal_size_bytes()
        if limit < 0 or before <= limit:
            log.info('DB maintenance: WAL is %s (limit %s) - nothing to reclaim',
                     fmt_bytes(before),
                     'none' if limit < 0 else fmt_bytes(limit))
            return
        # A dedicated connection rather than db.session: a checkpoint cannot run inside an
        # open transaction, and the session's may be one. Background pool by preference,
        # since that is where this job's other work already lives.
        engine = db.engines.get(BACKGROUND_BIND) or db.engine
        with engine.connect() as conn:
            # busy, log, checkpointed - see PRAGMA wal_checkpoint. busy=1 means a reader held it.
            row = conn.exec_driver_sql('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        after = current_wal_size_bytes()
        log.warning(
            'DB maintenance: WAL was %s, over the %s limit - truncated to %s '
            '(checkpoint result %s). A WAL this size means checkpoints could not rewind it, '
            'i.e. something held a read transaction open across a long run of writes.',
            fmt_bytes(before), fmt_bytes(limit), fmt_bytes(after), tuple(row) if row else None)


_LOGO_CACHE_BATCH_SIZE = 15
_LOGO_CACHE_INTERVAL_MINUTES = 5


def schedule_logo_cache_job(app):
    """Register the channel-logo-cache fetch job at startup, if the feature is on."""
    apply_logo_cache_schedule()


def apply_logo_cache_schedule() -> bool:
    """Register or remove logo_cache_fetch to match recording.logo_cache.enabled.
    Returns True if the job is scheduled afterwards.

    Called at startup and from every path that can move the setting, so turning the
    feature on or off still takes effect with no restart - the property the previous
    unconditional registration existed for. It is the registration that now follows the
    setting rather than the tick: a disabled install used to get a poll every 5 minutes
    that scanned the whole channels table and recorded a JobRun for doing nothing
    (dev/changelog/1056).

    Idempotent, and safe to call when the job is already in the state asked for - an
    already-live job is left alone rather than re-added, so a call does not reset the
    interval and push the next tick out by a fresh 5 minutes."""
    from .config import load_config
    enabled = (load_config().get('recording', {})
               .get('logo_cache', {}).get('enabled', False))

    existing = _scheduler.get_job('logo_cache_fetch') if _scheduler else None
    if not enabled:
        if remove_job_if_exists('logo_cache_fetch'):
            log.info('Logo caching is off - unscheduled the logo cache fetch job')
        return False

    if existing is not None and existing.next_run_time is not None:
        return True
    _add_job(
        func=_logo_cache_job,
        trigger='interval',
        minutes=_LOGO_CACHE_INTERVAL_MINUTES,
        id='logo_cache_fetch',
        replace_existing=True,
    )
    log.info('Logo cache fetch scheduled every %d minutes', _LOGO_CACHE_INTERVAL_MINUTES)
    return True


def _logo_cache_job():
    with _app.app_context():
        from .database import record_job_run, JOB_RUN_SUCCESS, JOB_RUN_FAILED
        from .logo_cache import run_logo_cache_batch

        started = datetime.utcnow()
        try:
            attempted = run_logo_cache_batch(limit=_LOGO_CACHE_BATCH_SIZE)
        except Exception:
            log.exception('Logo cache fetch failed')
            record_job_run('logo_cache_fetch', started, datetime.utcnow(), JOB_RUN_FAILED)
            return
        if attempted:
            log.info('Logo cache: attempted %d channel logo(s)', attempted)
        record_job_run('logo_cache_fetch', started, datetime.utcnow(), JOB_RUN_SUCCESS)


_INDEX_JANITOR_INTERVAL_MINUTES = 10


def schedule_index_janitor(app):
    """Register the search-index janitor, unconditionally like the other recurring jobs.

    Same "leave an existing live job alone" shape as apply_logo_cache_schedule, so a
    restart does not reset the interval and delay the next tick by a fresh 10 minutes."""
    existing = _scheduler.get_job('search_index_janitor')
    if existing is not None and existing.next_run_time is not None:
        return
    _add_job(
        func=_index_janitor_job,
        trigger='interval',
        minutes=_INDEX_JANITOR_INTERVAL_MINUTES,
        id='search_index_janitor',
        replace_existing=True,
    )
    log.info('Search index janitor scheduled every %d minutes', _INDEX_JANITOR_INTERVAL_MINUTES)


def _index_janitor_job():
    """Repair a search index that is unusable with nobody rebuilding it
    (app/search_index.py::run_index_janitor).

    Yields the database axis to a sync or another rebuild, from inside
    rebuild_search_indexes(refusable=True) rather than from a check here - a caller that
    reads who is running and then starts has rebuilt the race app/admission.py exists to
    close (dev/changelog/679).

    Records a JobRun only on a tick that actually rebuilt something. The overwhelming
    majority of ticks are four index-hit queries and a no-op, and recording those would
    average the /jobs "expected runtime" down to milliseconds - i.e. it would answer a
    question ("how long does this take when it runs?") with the cost of it not running."""
    with _app.app_context():
        from .database import record_job_run, JOB_RUN_SUCCESS, JOB_RUN_FAILED
        from .search_index import run_index_janitor

        started = datetime.utcnow()
        try:
            outcome = run_index_janitor()
        except Exception:
            log.exception('Search index janitor failed')
            record_job_run('search_index_janitor', started, datetime.utcnow(), JOB_RUN_FAILED)
            return
        if not outcome['results']:
            # Nothing due, or admission refused it - rebuild_search_indexes already logged
            # which. Neither is a run worth timing.
            return
        succeeded = all(outcome['results'].values())
        record_job_run('search_index_janitor', started, datetime.utcnow(),
                       JOB_RUN_SUCCESS if succeeded else JOB_RUN_FAILED)


_STORAGE_DIRS_INTERVAL_MINUTES = 5


def schedule_storage_dirs_check(app):
    """Register the storage-directory sweep, first tick shortly after startup.

    Unlike the janitor it is deliberately re-armed at every start rather than left on its
    old interval: a folder the process cannot write to is most often a fresh deploy's
    ownership mistake, and the alert is worth most in the first minute, not five minutes
    in. Off the startup thread because a stale network mount can hang a stat() for its
    whole timeout (dev/changelog/1009)."""
    _add_job(
        func=_storage_dirs_job,
        trigger='interval',
        minutes=_STORAGE_DIRS_INTERVAL_MINUTES,
        next_run_time=datetime.utcnow() + timedelta(seconds=10),
        id='storage_dirs_check',
        replace_existing=True,
    )
    log.info('Storage directory check scheduled every %d minutes',
             _STORAGE_DIRS_INTERVAL_MINUTES)


def _storage_dirs_job():
    """Probe every configured write directory and raise or clear its standing alert
    (app/storage_dirs.py). Without it, a folder only the DVR disk readout does not cover
    stayed broken with nothing but one startup log line to say so.

    Records no JobRun: every tick is a handful of stat() calls, and timing them would tell
    the /jobs page nothing."""
    with _app.app_context():
        from .config import load_config
        from .storage_dirs import sweep_write_dirs
        try:
            sweep_write_dirs(load_config(), _app.config.get('CAPTURE_LOG_DIR'))
        except Exception:
            log.exception('Storage directory check failed')


def schedule_host_resolve_check(app):
    """Register the account host list's DNS probe (app/account_links.py, design §4.5):
    every `hosts.check_interval_hours`, first tick a minute after startup. It resolves
    every listed host and stamps the verdict on the account page; it never rolls, because
    a probe that moved an account off a host still serving a running recording over a
    resolver hiccup would disturb a working capture. Re-armed at every start so a changed
    interval takes effect without waiting out the old one."""
    from .config import load_config
    if _scheduler is None:
        # A scheduler-less app (a test app, an early-startup settings save): nothing to arm.
        return
    hours = float((load_config().get('hosts') or {}).get('check_interval_hours', 6))
    _add_job(
        func=_host_resolve_job,
        trigger='interval',
        hours=hours,
        next_run_time=datetime.utcnow() + timedelta(seconds=60),
        id='host_resolve_check',
        replace_existing=True,
    )
    log.info('Stream host check scheduled every %g hours', hours)


def _host_resolve_job():
    """The scheduled host check (app/account_links.py::check_hosts). By default DNS only: no
    stream is opened and no panel is called. With `hosts.scheduled_check: full` it hands every
    listed host to the one host-check line (app/host_checks.py), which paces the checks one
    at a time on its own worker. Either way no seat and no admission ticket - a handful of
    lookups or connections, not bulk database or CPU work - and no JobRun, the same answer
    the storage-directory sweep gives."""
    with _app.app_context():
        from .account_links import check_hosts
        try:
            check_hosts(app=_app)
        except Exception:
            log.exception('Stream host check failed')


EPG_EXPIRY_JOB_ID = 'epg_source_expiry'


def schedule_epg_source_expiry_check(app):
    """Register the hourly check of EPG source expiration dates, first tick a minute after
    startup so a date that passed while the app was down is said at once. Hourly because a
    date passes at local midnight, and an hour late is close enough for a subscription
    (dev/changelog/1724)."""
    if _scheduler is None:
        return
    _add_job(
        func=_epg_source_expiry_job,
        trigger='interval',
        hours=1,
        next_run_time=datetime.utcnow() + timedelta(seconds=60),
        id=EPG_EXPIRY_JOB_ID,
        replace_existing=True,
    )


def _epg_source_expiry_job():
    """accounts.check_source_expiries(): a few rows, so no admission ticket and no JobRun,
    the same answer the storage-directory sweep gives."""
    with _app.app_context():
        from .accounts import check_source_expiries
        try:
            check_source_expiries()
        except Exception:
            log.exception('EPG source expiry check failed')


ACCOUNT_EXPIRY_JOB_ID = 'account_expiry'


def schedule_account_expiry_check(app):
    """Register the hourly check of the end dates IPTV providers report, first tick a minute
    after startup. Every sync re-asks for its own account; this is for the date that passes
    between syncs, and for the alert of an account that is gone (dev/changelog/2002)."""
    if _scheduler is None:
        return
    _add_job(
        func=_account_expiry_job,
        trigger='interval',
        hours=1,
        next_run_time=datetime.utcnow() + timedelta(seconds=60),
        id=ACCOUNT_EXPIRY_JOB_ID,
        replace_existing=True,
    )


def _account_expiry_job():
    """account_expiry.check_all(): a few rows, so no admission ticket and no JobRun, the
    same answer the EPG source expiry check gives."""
    with _app.app_context():
        from .account_expiry import check_all
        try:
            check_all()
        except Exception:
            log.exception('Account expiry check failed')


UNARMED_START_JOB_ID = 'recording_start_check'
_UNARMED_START_INTERVAL_MINUTES = 5
#: The least distance ahead of its start a recording is looked at: narrow enough that a pass
#: reads the jobstore for a handful of recordings, never every future one. The job widens it
#: to the pre-record check's lead plus two of its own intervals, so a recording armed again
#: here still gets its check.
UNARMED_START_HORIZON = timedelta(minutes=30)


def schedule_unarmed_start_check(app):
    """Register the check for SCHEDULED recordings nothing is armed to start, first tick two
    minutes after startup (the startup sweep has just armed every one). Arming a start can
    fail twice in a row (RECORDING_START_NOT_ARMED), and this is what looks again
    (dev/changelog/1757)."""
    if _scheduler is None:
        return
    _add_job(
        func=_unarmed_start_job,
        trigger='interval',
        minutes=_UNARMED_START_INTERVAL_MINUTES,
        next_run_time=datetime.utcnow() + timedelta(seconds=120),
        id=UNARMED_START_JOB_ID,
        replace_existing=True,
    )


def _unarmed_start_job():
    """Arm every SCHEDULED recording due within the horizon, or already due with
    its window still open, that has no start job. One query and one jobstore read per
    recording that close to its start, so no admission ticket and no JobRun, the same
    answer the storage-directory sweep gives. Returns how many it armed."""
    with _app.app_context():
        from . import db
        from .database import REC_STATUS_SCHEDULED, Recording
        from .config import load_config
        armed = 0
        try:
            now = datetime.utcnow()
            lead = load_config().get('channel_testing', {}).get('pre_check', {}).get(
                'lead_minutes', 15)
            horizon = max(UNARMED_START_HORIZON, timedelta(
                minutes=int(lead) + 2 * _UNARMED_START_INTERVAL_MINUTES))
            due = [rid for (rid,) in db.session.query(Recording.id).filter(
                Recording.status == REC_STATUS_SCHEDULED,
                Recording.start_time <= now + horizon,
                Recording.stop_time > now).all()]
            db.session.rollback()
            for rid in sorted(missing_starts(due)):
                try:
                    armed += bool(rearm_missing_start(rid, now))
                except Exception:
                    db.session.rollback()
                    log.error('Recording %d: has nothing armed to start it and could not be '
                              'armed again', rid, exc_info=True, extra={'recording_id': rid})
        except Exception:
            log.exception('Recording start check failed')
        return armed


_ACCOUNT_STATS_FOLD_INTERVAL_MINUTES = 60


def schedule_account_stats_fold(app):
    """Register the hourly account stats ledger fold (app/account_stats.py).

    The Accounts pages fold on every load, so this exists for the source rows nobody looks
    at before they are gone: a recording deleted, or a channel test pruned, before anyone
    opened an Accounts page would otherwise never reach the ledger at all. A row can still
    be lost inside the hour between finishing and this tick - the ledger's docstring and
    dev/changelog/1028 say so rather than hooking every delete path."""
    _add_job(
        func=_account_stats_fold_job,
        trigger='interval',
        minutes=_ACCOUNT_STATS_FOLD_INTERVAL_MINUTES,
        id='account_stats_fold',
        replace_existing=True,
    )
    log.info('Account stats ledger fold scheduled every %d minutes',
             _ACCOUNT_STATS_FOLD_INTERVAL_MINUTES)


def _account_stats_fold_job():
    """Fold new segments, tests and failover events into the account stats ledger.

    Through ensure_fresh(), so a large backlog goes to the admitted background catch-up
    rather than holding a scheduler thread, and a refusal is logged by name. Records no
    JobRun: a tick is a few indexed counts and usually folds nothing."""
    with _app.app_context():
        from .account_stats import ensure_fresh
        try:
            notice = ensure_fresh(_app)
        except Exception:
            log.exception('Account stats ledger fold failed')
            return
        if notice:
            log.info('Account stats ledger: %s', notice['text'])


# Run Now on /jobs for the system jobs (dev/changelog/1159). The two that do bulk database
# work ask admission in the request, so a refusal reaches the person who clicked instead of
# becoming the scheduled path's quiet defer-and-retry; the rest are cheap and already
# admission-routed (or need no ticket) inside their own job body.
_RUN_NOW_ADMITTED = {
    'recording_retention_daily': ('recording retention', _recording_retention_sweep),
    'db_maintenance_daily': ('database maintenance', _db_maintenance_sweep),
    AUTO_RULE_SWEEP_JOB_ID: ('auto-record rule check', _auto_rule_sweep_admitted),
}
#: The admission kind each of those asks for; maintenance unless named here.
_RUN_NOW_KINDS = {AUTO_RULE_SWEEP_JOB_ID: admission.KIND_RULES}
_RUN_NOW_PLAIN = {
    'logo_cache_fetch': _logo_cache_job,
    'storage_dirs_check': _storage_dirs_job,
    'account_stats_fold': _account_stats_fold_job,
    'host_resolve_check': _host_resolve_job,
    EPG_EXPIRY_JOB_ID: _epg_source_expiry_job,
    ACCOUNT_EXPIRY_JOB_ID: _account_expiry_job,
    UNARMED_START_JOB_ID: _unarmed_start_job,
}
RUN_NOW_SYSTEM_JOBS = frozenset(_RUN_NOW_ADMITTED) | frozenset(_RUN_NOW_PLAIN)


def run_system_job_now(job_id: str):
    """Start one of RUN_NOW_SYSTEM_JOBS on a background thread, outside its schedule.

    Returns None when it started, or the `admission.Refusal` naming what holds the axis.
    Leaves the job's own next run alone - skipping that is the page's separate request."""
    if job_id in _RUN_NOW_ADMITTED:
        label, sweep = _RUN_NOW_ADMITTED[job_id]
        ticket = admission.try_start(_RUN_NOW_KINDS.get(job_id, admission.KIND_MAINTENANCE),
                                     f'{label} (run now)')
        if not ticket.granted:
            return ticket

        def _run():
            try:
                sweep()
            except Exception:
                log.exception('Run now of %s failed', job_id)
            finally:
                admission.release(ticket)
    else:
        job_func = _RUN_NOW_PLAIN[job_id]
        ticket = None

        def _run():
            try:
                job_func()
            except Exception:
                log.exception('Run now of %s failed', job_id)

    log.info('Run now: %s', job_id)
    try:
        threading.Thread(target=_run, name=f'run-now-{job_id}', daemon=True).start()
    except Exception:
        admission.release(ticket)
        raise
    return None


def get_scheduler() -> BackgroundScheduler:
    """Return the running APScheduler instance."""
    return _scheduler


def skip_next_run(job_id: str):
    """Advance a recurring job's next_run_time to the following occurrence.

    Works for both IntervalTrigger and CronTrigger since both implement
    get_next_fire_time(previous_fire_time, now) on APScheduler's BaseTrigger.
    Returns the new next_run_time (tz-aware) or None if the job doesn't exist
    or has no next fire time.
    """
    job = _scheduler.get_job(job_id)
    if job is None or job.next_run_time is None:
        return None
    new_next = job.trigger.get_next_fire_time(job.next_run_time, job.next_run_time)
    if new_next is None:
        return None
    _modify_job(job_id, next_run_time=new_next)
    log.info('Skipped next run of %s - new next run: %s', job_id, new_next)
    return new_next


def _emit_job_skipped(job_id: str, job_label: str, body: str, recording_id: int = None,
                      account_id: int = None):
    """Record that a scheduled job was skipped, on the thing it concerns.

    An account sync (`account_id` given) writes a SKIPPED row to that account's own sync
    history, which the account page renders - so a sync that yielded says so where somebody
    looking at that account will see it. A maintenance job has no such object, and is
    surfaced instead by the retry this caller queues, which /jobs names and dates
    (dev/changelog/928). Either way the skip is logged by the caller.

    Does NOT touch next_run_time: by the time a job's own callback runs,
    APScheduler has already advanced next_run_time to the next occurrence
    (it does so when dispatching the job to the executor, before the job
    function body executes) - simply returning early is enough to "skip"
    the current occurrence. Calling skip_next_run() here would advance an
    already-advanced time and skip an extra occurrence.
    """
    if account_id is None:
        return
    from .accounts import record_skipped_sync
    record_skipped_sync(account_id, body)



