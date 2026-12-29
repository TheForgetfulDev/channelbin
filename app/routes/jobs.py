"""
Scheduled Jobs page and API.

GET /jobs              - HTML page listing all APScheduler jobs
GET /api/jobs/scheduled - JSON list of all jobs with metadata
"""
import functools
import logging
import os
import re
import subprocess
import threading
from datetime import datetime, timedelta

from flask import Blueprint, render_template, jsonify, current_app, request, url_for

log = logging.getLogger(__name__)

from ..fmt_utils import counted, plural
from ..tz_utils import to_naive_utc, is_24h, format_local, relative

jobs_bp = Blueprint('jobs', __name__)

# Recurring jobs (other than the account_sync_<id> and od_job_<id> families, which are
# matched and handled separately) that run_job_now() actually implements: config backup,
# which it runs inline, plus scheduler.RUN_NOW_SYSTEM_JOBS (dev/changelog/1159). Anything
# else gets a greyed-out, still-clickable Run Now item explaining why - see
# _RUN_NOW_REASONS in _build_job_list() - instead of a button that promises an action the
# backend will 400 on (dev/changelog/613).
def _run_now_supported_jobs() -> frozenset:
    from ..scheduler import RUN_NOW_SYSTEM_JOBS
    return RUN_NOW_SYSTEM_JOBS | {'config_backup_daily'}


# The one-shot jobs a single recording arms besides its start/stop pair
# (app/scheduler.py). Each is a detail of that recording's row, not a row of its own:
# every scheduled recording has a pre-check, so a row apiece would double the page and
# mark each recording as overlapping its own start. The value is the line shown on the
# recording's row, and the statuses its row is rendered for.
_RECORDING_SIDE_JOBS = {
    'precheck': ('pre-recording check', 'Pre-recording check'),
    # Armed for every recording and decided when it fires (app/game_check.py), so its line
    # says it only checks anything for a game.
    'gamecheck': ('game check, if it is of a game,', 'Game check'),
    'retry': ('dead-stream retry', 'Dead-stream retry'),
    'resume': ('resumes', 'Resume'),
}
_RECORDING_JOB_RE = re.compile(r'^(?:start|stop|precheck|gamecheck|retry|resume)_\d+$')

# Known recurring jobs (non-sync): the name, where its settings are, and one line on
# what it does - a first-time user met "Maintenance Window Dispatch" and "Search Index
# Janitor" with nothing to say what either was for (dev/changelog/1293). Module-level
# because the nav's background chip names its next job from the same table
# (routes/dashboard.py::_activity_status_dict), so the two surfaces cannot spell one
# job two ways.
RECURRING_META = {
    'config_backup_daily': ('Config Backup', '/settings?q=config_backup',
                            'Saves a copy of your settings file.'),
    'recording_retention_daily': ('Recording Retention', '/settings?q=retention_days',
                                  'Deletes finished recordings older than you chose to '
                                  'keep them.'),
    'db_maintenance_daily': ('Database Maintenance', '/settings?q=keep_days',
                             'Clears out old dismissed alerts and past guide listings.'),
    'hc_window_dispatch': ('Health Check Window: Start', '/settings?q=channel_testing.window',
                           'Starts the next health check that is due, while the health '
                           'check window is open.'),
    'hc_window_close': ('Health Check Window: End', '/settings?q=channel_testing.window',
                        'Stops any health check still running when the window closes.'),
    'logo_cache_fetch': ('Channel Logo Download', '/settings?q=logo_cache',
                         'Saves channel logos locally, so pages do not load them from '
                         'the provider.'),
    'search_index_janitor': ('Search Index Repair',
                             '/maintenance#m-index',
                             'Checks every 10 minutes for a search index that is stale or '
                             'broken, and repairs it if nothing else is.'),
    'storage_dirs_check': ('Storage Folder Check', '/readiness',
                           'Checks that the folders recordings are saved to can still be '
                           'written.'),
    'account_stats_fold': ('Account Stats Update', '/accounts',
                           'Adds the last hour\'s usage to each account\'s numbers.'),
    'host_resolve_check': ('Stream Host Check', '/settings?q=hosts',
                           'Checks each account\'s stream hosts: a lookup only, or the '
                           'full check if Settings says so.'),
    'epg_source_expiry': ('EPG Source Expiry Check', '/accounts',
                          'Says when an EPG source you gave an expiration date is about to '
                          'expire, or has.'),
    'account_expiry': ('IPTV Subscription Expiry Check', '/accounts',
                       'Says when the IPTV subscription an account\'s provider reports is '
                       'about to end, or has.'),
    'recording_start_check': ('Recording Start Check', '/recordings',
                              'Checks that every recording due soon has its start armed, '
                              'and arms one that does not.'),
    'auto_rule_sweep': ('Auto-record Rules', '/rules',
                        'Schedules what your auto-record rules match.'),
    'output_categories_hourly': ('Collections and Output Categories', '/channel-collections',
                                 'Runs the saved search of each channel collection, so channels '
                                 'join and leave it, and applies the bar of each IPTV output '
                                 'category built on one.'),
    # The one-shot a sync or a guide import (or a refused run) queues
    # (app/scheduler.py::queue_output_categories_refresh).
    'output_categories_refresh': ('Collections and Output Categories refresh', '/channel-collections',
                                  'Runs the saved search of each channel collection, and applies '
                                  'the bar of each IPTV output category built on one, after a sync '
                                  'or a guide import.'),
    'sports_worker': ('Sports schedules', '/sports',
                      'Keeps the schedules of the leagues you follow up to date, one call at a '
                      'time. Only here while something is followed.'),
    'game_check_sweep': ('Game Channel Check', '/sports',
                         "Checks the channels of games nobody records before they start, and every game's PPV, "
                         "event and team channels once it is on, when the game's league checks it. Only here while something is followed."),
    'group_delete_sweep': ('Merged channel Delete Dates', '/channel-groups',
                           'Deletes a merged channel and its health check when its delete date comes, '
                           'once nothing running or scheduled needs it. Only here while a merged channel has one.'),
    'lineup_conversions': ('Accounts becoming lineups', '/accounts',
                           'Turns an account that is really a curated list into a lineup once '
                           'nothing is recording, being checked or playing. Only here while one waits.'),
    # The one-shot a sync, a guide import or a schedule update queues (app/scheduler.py::queue_sports_match).
    'sports_match': ('Sports schedules match', '/sports',
                     'Finds the games you follow in the new listings and channel names.'),
    # The one-shot a guide import (or a refused run) queues (app/scheduler.py::queue_epg_check).
    'epg_check': ('EPG Source Check', '/accounts',
                  'Compares the EPG sources each account reads, channel by channel, for '
                  'their scorecard.'),
    # The one-shot a guide import, a sync, a start or a person's answer queues
    # (app/scheduler.py::queue_event_categories).
    'event_categories': ('PPV, event and team categories', '/sports?tab=settings',
                         'Finds the categories whose guides say they hold event channels, and counts '
                         'the health checks of a category again when its answer changed.'),
    'account_sync_queue': ('Account Sync Queue', '/readiness',
                           'Syncs the accounts you asked for, one at a time.'),
    # The one-shot a guide import (or a refused run) queues: one evaluation of every
    # enabled rule, coalesced on this id (app/scheduler.py::queue_auto_rule_evaluation).
    'auto_rules_evaluate': ('Auto-record Rules check', '/rules',
                            'Checks your auto-record rules against the new listings.'),
    # Never a job id of its own - only ever seen as `channel_hide_materialize_retry`,
    # the one-shot queued when a hide-rule pass was refused. Named here so the retry
    # branch below renders it as "Hide Channels retry" rather than a raw job id
    # (dev/changelog/928).
    'channel_hide_materialize': ('Hide Channels', '/channels/hide-rules',
                                 'Applies your hide rules to the channel list.'),
}

# Jobs that are a few queries or a stat() every few minutes and own no run history: they
# cannot get in another job's way, so the overlap check leaves them out on both sides.
# With them in, 4 of 10 rows on the dev box were yellow and none was a real conflict - a
# dot that is usually wrong teaches people to ignore it (dev/changelog/1352). An explicit
# set rather than a runtime threshold because none of these has history to measure.
PROBE_JOBS = frozenset({
    'hc_window_dispatch', 'hc_window_close', 'storage_dirs_check', 'host_resolve_check',
    'account_stats_fold', 'epg_source_expiry', 'account_expiry', 'recording_start_check',
})

# How far ahead the Dashboard timeline looks (static/js/dashboard.js reads it from the
# payload), and so how far a recording-guarded job's later occurrences are listed.
TIMELINE_HORIZON_HOURS = 12
_LATER_RUNS_CAP = 48

# A job recurring at least this often is always about to run, so "starts within the hour"
# says nothing about it; only a job on a longer cadence dims the nav's background chip.
BG_DIM_MIN_CADENCE = timedelta(hours=1)


def _trigger_cadence(trigger):
    """How often a job recurs, or None for a one-shot. Every CronTrigger this app registers
    is a daily or weekly wall-clock time, so it reads as a day without inspecting its
    fields - either is longer than the hour the one caller compares against."""
    name = type(trigger).__name__
    if name == 'IntervalTrigger':
        return getattr(trigger, 'interval', None)
    if name == 'CronTrigger':
        return timedelta(days=1)
    return None


def retry_base_job_id(job_id: str):
    """The job a one-shot retry stands in for: `db_maintenance_daily_retry` ->
    `db_maintenance_daily`, `account_sync_retry_5` -> `account_sync_5`,
    `od_job_retry_3` -> `od_job_3`. None when `job_id` is not a retry."""
    if job_id.endswith('_retry'):
        return job_id[:-len('_retry')]
    m = re.match(r'^(account_sync|epg_source_refresh|provider_lineup_refresh|od_job)'
                 r'_retry_(\d+)$', job_id)
    return f'{m.group(1)}_{m.group(2)}' if m else None


def dims_background_chip(job, get_job) -> bool:
    """Whether this scheduled job, due soon, should put the nav's background chip in its
    dim "something starts within the hour" state.

    The rule is cadence, not a list of names: a job that recurs every 5 or 60 minutes is
    always imminent, so dimming for it would leave the chip dim permanently - which is
    what the hand-picked list it replaces (three kinds, 2026-08-05) was protecting
    against. A daily or multi-hour job is real news when it is an hour out. A recording's
    own jobs belong to the Recording chip; a probe (PROBE_JOBS) is never news; a booked
    health check is; a retry inherits its base job's answer, and a one-shot with no base
    (the rules check an import queues, the hide-rule retry) or whose base is no longer
    scheduled is work nobody waits for (dev/changelog/1353).
    `get_job` resolves a base job by id, so a retry can be judged by what it retries."""
    if _RECORDING_JOB_RE.match(job.id) or job.id in PROBE_JOBS:
        return False
    cadence = _trigger_cadence(job.trigger)
    if cadence is not None:
        return cadence > BG_DIM_MIN_CADENCE
    if re.match(r'^od_job_\d+$', job.id):
        return True
    base = retry_base_job_id(job.id)
    if base is None:
        return False
    base_job = get_job(base)
    # A retry whose base is no longer scheduled is orphaned (the hide-rule retry's base
    # is never a job at all), and nothing waits for an orphan.
    return base_job is not None and dims_background_chip(base_job, get_job)


def _later_fire_times(job, until_utc: datetime) -> list:
    """ISO naive-UTC times of the job's occurrences after its next run and up to
    `until_utc`, walked with the trigger's own get_next_fire_time() the way skip_next_run
    does - so the timeline draws what APScheduler will do, not an interval arithmetic of its
    own. Empty for a one-shot or a stand-in without a trigger."""
    nxt = getattr(getattr(job, 'trigger', None), 'get_next_fire_time', None)
    if nxt is None or job.next_run_time is None:
        return []
    out = []
    prev = job.next_run_time
    while len(out) < _LATER_RUNS_CAP:
        fire = nxt(prev, prev)
        if fire is None:
            break
        fire_utc = to_naive_utc(fire)
        if fire_utc > until_utc:
            break
        out.append(fire_utc.isoformat())
        prev = fire
    return out


def _fmt_et(dt_utc: datetime) -> str:
    return format_local(dt_utc, 'day_datetime')


def _relative(dt_utc: datetime) -> str:
    return relative(dt_utc, style='long')


def _check_group_url(od) -> str:
    """Where a health-check row's Edit goes: its owner's page, a group's or a dynamic IPTV
    output category's, since a check is its owner's one schedule (dev/changelog/1077,
    check_owner.page()). `od` may be None for an APScheduler entry whose job row is gone;
    the check URL then 404s honestly rather than guessing."""
    from .. import check_owner
    page = check_owner.page(od) if od is not None else None
    if page is not None:
        return page
    return f'/channels/health-checks/{od.id if od is not None else 0}'


def _trigger_description(job) -> str:
    """Return a human-readable schedule description from an APScheduler trigger."""
    t = job.trigger
    tname = type(t).__name__

    if tname == 'IntervalTrigger':
        # APScheduler 3.x stores interval as a timedelta on .interval
        td = getattr(t, 'interval', None)
        if td is None:
            return 'interval'
        secs = int(td.total_seconds())
        if secs % 3600 == 0:
            h = secs // 3600
            return f'every {h} {plural(h, "hour")}'
        if secs % 60 == 0:
            m = secs // 60
            return f'every {m} {plural(m, "minute")}'
        return f'every {secs}s'

    if tname == 'CronTrigger':
        # Inspect the fields list to build a description
        fields = {f.name: str(f) for f in t.fields}
        hour = fields.get('hour', '*')
        minute = fields.get('minute', '0')
        dow = fields.get('day_of_week', '*')

        try:
            h = int(hour)
            m = int(minute)
            if is_24h():
                time_str = f'{h:02d}:{m:02d}'
            else:
                suffix = 'AM' if h < 12 else 'PM'
                disp_h = h % 12 or 12
                time_str = f'{disp_h}:{m:02d} {suffix}'
        except (ValueError, TypeError):
            time_str = f'{hour}:{minute}'

        _DOW_NAMES = {
            'mon': 'Mondays', 'tue': 'Tuesdays', 'wed': 'Wednesdays',
            'thu': 'Thursdays', 'fri': 'Fridays', 'sat': 'Saturdays', 'sun': 'Sundays',
        }
        if dow == '*' or dow == '0-6':
            return f'daily at {time_str}'
        return f'{_DOW_NAMES.get(dow, dow)} at {time_str}'

    if tname == 'DateTrigger':
        return None  # one-off - no schedule description

    return tname


# Job kinds this page has run-history for (dev/changelog/592) - hc_window_dispatch/
# hc_window_close are deliberately excluded, matching the approved dev/mockups/29 rail
# contract, which doesn't track them either. Account syncs and health checks are tracked
# too, under their own families (see _history_key).
_DURATION_TRACKED_SYSTEM_JOBS = {
    'config_backup_daily', 'recording_retention_daily', 'db_maintenance_daily',
    'logo_cache_fetch', 'search_index_janitor', 'auto_rule_sweep',
}


def _history_key(row_id: str):
    """The run history a row's runtime estimate is read from, or None for a job with none
    tracked at all (distinct from a tracked job with zero completed runs yet, which still
    gets a real "not known yet" line). A retry runs its base job's body, so it
    reads the base job's history - its own id never has any."""
    m = re.match(r'^account_sync(?:_retry)?_(\d+)$', row_id)
    if m:
        return ('sync', int(m.group(1)))
    m = re.match(r'^od_(?:job_(?:retry_)?|window_)(\d+)$', row_id)
    if m:
        return f'od_job_{m.group(1)}'
    base = row_id[:-len('_retry')] if row_id.endswith('_retry') else row_id
    return base if base in _DURATION_TRACKED_SYSTEM_JOBS else None


#: The last-run line's tones, read by the template as a class on the line.
LAST_RUN_OK, LAST_RUN_WARN, LAST_RUN_BAD = 'ok', 'warn', 'bad'
_UNTRACKED_LAST_RUN_LINE = 'Past runs are not recorded for this job.'
_DETAIL_MAX = 160


@functools.lru_cache(maxsize=None)
def _warn_unknown_outcome(outcome):
    """Once per unknown word for the life of the process - the page is rendered on every
    nav poll, and a WARNING per render would say nothing the first one did not."""
    log.warning('Scheduled Jobs: run outcome %r has no wording, shown as is', outcome)


def _last_run_phrase(outcome: str, seconds, detail: str):
    """(phrase, tone) for one recorded run, from the outcome vocabulary of whichever
    history table it came from. Every member is named: an outcome this does not know is
    shown as its own word in the warning tone and logged, never dropped."""
    from ..database import (
        JOB_RUN_SUCCESS, JOB_RUN_FAILED, SYNC_LOG_SUCCESS, SYNC_LOG_PARTIAL, SYNC_LOG_ERROR,
        SYNC_LOG_CANCELLED, SYNC_LOG_SKIPPED, EPG_STATUS_OK, EPG_STATUS_FAILED,
        EPG_STATUS_REFUSED, EPG_STATUS_TRUNCATED,
    )
    from ..fmt_utils import fmt_duration_phrase

    took = f' in {fmt_duration_phrase(seconds)}' if seconds is not None else ''
    # JobRun and AccountSyncLog both spell their good outcome SUCCESS; the two FAILED/ERROR
    # spellings are different tables' words for the same thing.
    words = {
        JOB_RUN_SUCCESS: (f'finished{took}', LAST_RUN_OK),
        JOB_RUN_FAILED: ('failed', LAST_RUN_BAD),
        SYNC_LOG_SUCCESS: (f'finished{took}', LAST_RUN_OK),
        SYNC_LOG_PARTIAL: (f'finished with problems{took}', LAST_RUN_WARN),
        SYNC_LOG_ERROR: ('failed', LAST_RUN_BAD),
        SYNC_LOG_CANCELLED: ('canceled', LAST_RUN_WARN),
        SYNC_LOG_SKIPPED: ('skipped', LAST_RUN_WARN),
        EPG_STATUS_OK: ('finished', LAST_RUN_OK),
        EPG_STATUS_FAILED: ('failed', LAST_RUN_BAD),
        EPG_STATUS_REFUSED: ('refused', LAST_RUN_WARN),
        EPG_STATUS_TRUNCATED: ('stopped early', LAST_RUN_WARN),
    }
    if outcome in words:
        phrase, tone = words[outcome]
    else:
        _warn_unknown_outcome(outcome)
        phrase, tone = str(outcome).lower(), LAST_RUN_WARN
    if detail and tone != LAST_RUN_OK:
        detail = ' '.join(str(detail).split())
        if len(detail) > _DETAIL_MAX:
            detail = detail[:_DETAIL_MAX - 3].rstrip() + '...'
        phrase = f'{phrase} - {detail}'
    return phrase, tone


def _set_last_run(item, started, finished, outcome, detail):
    """Write one recorded run onto a row: when it ended, how it went, and the line that
    says so. `finished` None (a source whose refresh is dated once) reads as the start."""
    from ..fmt_utils import fmt_job_last_run_line
    ended = finished or started
    seconds = (finished - started).total_seconds() if finished and started else None
    phrase, tone = _last_run_phrase(outcome, seconds, detail)
    item['last_run_utc'] = ended.isoformat()
    item['last_run_tone'] = tone
    item['last_run_line'] = fmt_job_last_run_line(_fmt_et(ended), phrase)
    item['last_run_tracked'] = True


def _apply_run_history(items):
    """Fill every row's est_seconds / runs / duration_line and its last-run fields from
    four batched queries (two per history table), and stretch a row with an estimate to
    its expected end so the overlap check below sees the run's length rather than its
    start alone. A recurring job with no history tracked says so in words; a tracked one
    with no run yet keeps the estimate line's own "not known yet" and no last-run line, so
    the two sentences never say one thing twice (dev/changelog/1351)."""
    from ..accounts import get_sync_duration_estimates, get_sync_last_runs
    from ..database import get_job_duration_estimates, get_job_last_runs
    from ..fmt_utils import fmt_job_duration_line

    keyed = [(item, _history_key(item['id'])) for item in items]
    keys = {key for _item, key in keyed if key is not None}
    account_ids = {k[1] for k in keys if isinstance(k, tuple)}
    job_ids = {k for k in keys if isinstance(k, str)}
    estimates = {('sync', aid): est for aid, est in
                 get_sync_duration_estimates(account_ids).items()}
    estimates.update(get_job_duration_estimates(job_ids))
    last_runs = {('sync', aid): run for aid, run in get_sync_last_runs(account_ids).items()}
    last_runs.update(get_job_last_runs(job_ids))
    for item, key in keyed:
        item.setdefault('last_run_line', None)
        item.setdefault('last_run_tone', None)
        item.setdefault('last_run_utc', None)
        item.setdefault('last_run_tracked', key is not None)
        if key is None:
            item['est_seconds'], item['runs'] = None, 0
            if item['type'] == 'recurring' and not item['last_run_tracked']:
                item['last_run_line'] = _UNTRACKED_LAST_RUN_LINE
            continue
        avg_seconds, runs = estimates.get(key, (None, 0))
        item['est_seconds'], item['runs'] = avg_seconds, runs
        item['duration_line'] = fmt_job_duration_line(avg_seconds, runs)
        if avg_seconds:
            item['_end_utc'] = item['_start_utc'] + timedelta(seconds=avg_seconds)
        if key in last_runs:
            _set_last_run(item, *last_runs[key])


_OVERLAP_WARN_SECONDS = 300  # 5 minutes


def _intervals_overlap(a_start, a_end, b_start, b_end) -> bool:
    """Return True if [a_start, a_end) and [b_start, b_end) overlap."""
    return a_start < b_end and b_start < a_end


def _interval_gap_seconds(a_start, a_end, b_start, b_end) -> float:
    """Return gap in seconds between non-overlapping intervals (0 if they overlap)."""
    if _intervals_overlap(a_start, a_end, b_start, b_end):
        return 0.0
    if a_end <= b_start:
        return (b_start - a_end).total_seconds()
    return (a_start - b_end).total_seconds()


def _recording_guard(what: str, section: dict, active_key: str, within_key: str,
                     within_default: int, active_applies: bool = True):
    """What the scheduler does with this job when a recording is near it at fire time, as
    data the dashboard's timeline can mark it from (DESIGN.md 16.4). Read from the same
    config keys the guards themselves read, never retyped: `active` = deferred while any
    recording is capturing, `within_minutes` = deferred when one starts that soon (0 = off)."""
    return {
        'what': what,
        'active': bool(active_applies and section.get(active_key, True)),
        'within_minutes': int(section.get(within_key, within_default) or 0),
    }


def _check_guard(ct_cfg: dict, od) -> dict:
    """A health check's recording guard (channel_tester.run_on_demand_test_job): the
    starts-soon one applies to every scheduled run, the capturing one to the automatic
    TV Guide health check only."""
    from .. import check_owner
    return _recording_guard('health check', ct_cfg, 'skip_if_recording_active',
                            'skip_if_recording_within_minutes', 10,
                            active_applies=(od is not None
                                            and check_owner.kind(od) == check_owner.OWNER_GUIDE))


def _retry_why(job, otherwise: str) -> str:
    """Why a sync's or a refresh's one-shot retry is armed: a restart cut the last one off
    (scheduler.retry_cut_off_refreshes()), or it was deferred."""
    return ('ChannelBin stopped while it was running, so it runs again'
            if (job.kwargs or {}).get('owed_since') else otherwise)


#: The one-shot retries a person can cancel: the regular schedule each stands in for goes on.
_CANCELLABLE_RETRY_RE = re.compile(r'^(?:account_sync|epg_source_refresh|provider_lineup_refresh)_retry_\d+$')


def _retry_cancel_url(job_id: str) -> str:
    return f'/api/jobs/{job_id}/cancel-retry'


def _waiting_rows() -> list:
    """One row per health check waiting for the tester (app/check_line.py, dev/changelog/1900),
    first in line first: what waits, what it waits for, and its Cancel. A fixed number of
    queries whatever the line holds. No `next_run_utc`, so the Dashboard's timeline leaves them
    out: only a check a restart cut off has a time, and it may still wait for the tester then."""
    from flask import url_for
    from .. import check_line
    from ..channel_tester import running_words
    from ..database import CHECK_LINE_GAME, CHECK_LINE_JOB, OnDemandTestJob, SportsEvent
    from ..sports_data import event_game_name
    line = check_line.entries()
    if not line:
        return []
    job_ids = [e.job_id for e in line if e.job_id is not None]
    event_ids = [e.event_id for e in line if e.event_id is not None]
    od_jobs = ({o.id: o for o in OnDemandTestJob.query.filter(OnDemandTestJob.id.in_(job_ids))}
               if job_ids else {})
    events = ({e.id: e for e in SportsEvent.query.filter(SportsEvent.id.in_(event_ids))}
              if event_ids else {})
    running = running_words()
    rows = []
    for ahead, entry in enumerate(line):
        if entry.kind == CHECK_LINE_JOB:
            od = od_jobs.get(entry.job_id)
            name = f'Health check: {od.name}' if od is not None else f'Health check #{entry.job_id}'
            edit_url = _check_group_url(od)
        elif entry.kind == CHECK_LINE_GAME:
            event = events.get(entry.event_id)
            name = (f'Game check: {event_game_name(event)}' if event is not None
                    else f'Game check #{entry.event_id}')
            edit_url = url_for('sports.game_check_page', event_id=entry.event_id)
        else:
            log.warning('check line entry %d has an unknown kind %r', entry.id, entry.kind)
            name, edit_url = f'Waiting run #{entry.id} (unknown kind {entry.kind})', None
        part = check_line.what_words(entry)
        at = check_line.starts_at(entry)
        rows.append({
            'id': f'check_line_{entry.id}',
            'display_name': name,
            'what': (f'{part[0].upper()}{part[1:]}. ' if part else '') + check_line.start_words(entry, ahead, running),
            'type': 'waiting',
            'next_run_utc': None,
            'next_run_et': 'When the tester is free' if at is None else _fmt_et(at),
            'next_run_relative': (_relative(at) if at is not None else
                                  'next in line' if ahead == 0 else f'{ahead} ahead of it'),
            'stop_run_et': None,
            'schedule_description': f'In line since {_fmt_et(entry.queued_at)}',
            'edit_url': edit_url,
            'edit_label': 'Open',
            'cancel_url': check_line.cancel_url(entry.id),
            'cancel_waiting': True,
            'overlap': 'green',
            'overlap_waiting': True,
        })
    return rows


def _build_job_list():
    """Return a list of job dicts for the jobs page/API."""
    from ..scheduler import get_scheduler
    from .. import db
    from ..database import (
        Recording, OnDemandTestJob, Account, AccountStreamCheck, EpgSource, ProviderLineup,
        REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
        OD_JOB_STATUS_SCHEDULED, WINDOW_OPEN_STATUSES,
    )

    scheduler = get_scheduler()
    if scheduler is None:
        # The line is stored, not scheduled, and still waits with no scheduler running.
        return _waiting_rows()

    from ..config import load_config
    from ..scheduler import CHECK_LINE_RESUME_JOB_ID, CHECK_LINE_RETRY_JOB_ID

    raw_jobs = scheduler.get_jobs()
    now = datetime.utcnow()
    horizon_utc = now + timedelta(hours=TIMELINE_HORIZON_HOURS)
    # One load_config() for the whole list - the guards, the window checks and the
    # post-script tail all read it.
    cfg = load_config()
    ct_cfg = cfg.get('channel_testing', {})
    sync_guard = _recording_guard('sync', cfg.get('sync', {}),
                                  'skip_sync_if_recording_active',
                                  'skip_sync_if_recording_within_minutes', 5)

    # Separate recording start/stop jobs from others
    start_ids: dict[int, object] = {}  # recording_id → job
    stop_ids: dict[int, object] = {}
    side_jobs: list = []  # (kind, recording_id, job) - see _RECORDING_SIDE_JOBS
    other_jobs: list = []

    for job in raw_jobs:
        m = re.match(r'^(precheck|gamecheck|retry|resume)_(\d+)$', job.id)
        if m:
            side_jobs.append((m.group(1), int(m.group(2)), job))
            continue
        m = re.match(r'^start_(\d+)$', job.id)
        if m:
            start_ids[int(m.group(1))] = job
            continue
        m = re.match(r'^stop_(\d+)$', job.id)
        if m:
            stop_ids[int(m.group(1))] = job
            continue
        if job.id in (CHECK_LINE_RETRY_JOB_ID, CHECK_LINE_RESUME_JOB_ID):
            # The line asking itself again: the waiting rows below say what waits, and for what.
            continue
        other_jobs.append(job)

    # Batch-fetch every row the loops below need, keyed by id - CLAUDE.md's no-hidden-I/O
    # rule. Resolving these per job made the page cost one SELECT per scheduled recording
    # and one per account sync job (dev/docs/BUGS.md 2026-08-18). A missing id is a normal
    # state here, not an error: an APScheduler job can outlive the row it names, which is
    # exactly what the `Recording #<id>` / `Account <id>` fallback labels below are for.
    rec_ids = set(start_ids) | set(stop_ids) | {rid for _k, rid, _j in side_jobs}
    recordings = ({r.id: r for r in Recording.query.filter(Recording.id.in_(rec_ids)).all()}
                  if rec_ids else {})
    account_ids = {int(m.group(1)) for m in
                   (re.match(r'^account_sync(?:_retry)?_(\d+)$', j.id) for j in other_jobs)
                   if m}
    accounts = ({a.id: a for a in Account.query.filter(Account.id.in_(account_ids)).all()}
                if account_ids else {})
    source_ids = {int(m.group(1)) for m in
                  (re.match(r'^epg_source_refresh(?:_retry)?_(\d+)$', j.id) for j in other_jobs)
                  if m}
    sources = ({src.id: src for src in EpgSource.query.filter(EpgSource.id.in_(source_ids)).all()}
               if source_ids else {})
    lineup_ids = {int(m.group(1)) for m in
                  (re.match(r'^provider_lineup_refresh(?:_retry)?_(\d+)$', j.id)
                   for j in other_jobs) if m}
    lineups = ({lu.id: lu for lu in
                ProviderLineup.query.filter(ProviderLineup.id.in_(lineup_ids)).all()}
               if lineup_ids else {})
    od_ids = {int(m.group(1)) for m in
              (re.match(r'^od_job_(?:retry_)?(\d+)$', j.id) for j in other_jobs) if m}
    od_jobs = ({o.id: o for o in
                OnDemandTestJob.query.filter(OnDemandTestJob.id.in_(od_ids)).all()}
               if od_ids else {})
    # A waiting stream check's retry (app/stream_check.py): {check id: account name}.
    check_ids = {int(m.group(1)) for m in
                 (re.match(r'^stream_check_(\d+)$', j.id) for j in other_jobs) if m}
    check_accounts = ({cid: (aid, name) for cid, aid, name in
                       db.session.query(AccountStreamCheck.id, Account.id, Account.name)
                       .join(Account, Account.id == AccountStreamCheck.account_id)
                       .filter(AccountStreamCheck.id.in_(check_ids))}
                      if check_ids else {})

    items = []

    # Recording rows - scheduled (has start job)
    for rec_id, start_job in start_ids.items():
        stop_job = stop_ids.get(rec_id)
        next_run = start_job.next_run_time
        if next_run is None:
            continue
        next_run_utc = to_naive_utc(next_run)

        stop_run_et = None
        stop_run_utc = None
        if stop_job and stop_job.next_run_time:
            stop_run_utc = to_naive_utc(stop_job.next_run_time)
            stop_run_et = _fmt_et(stop_run_utc)

        rec = recordings.get(rec_id)
        if rec and rec.status != REC_STATUS_SCHEDULED:
            continue  # orphaned start job for a recording that already progressed/finished
        name = rec.name if rec else f'Recording #{rec_id}'
        edit_url = f'/recordings/{rec_id}'

        items.append({
            '_start_utc': next_run_utc,
            '_end_utc': stop_run_utc or next_run_utc,
            '_next_run_utc': next_run_utc,
            'id': f'start_{rec_id}',
            'display_name': f'Recording: {name}',
            'type': 'one_off',
            'next_run_utc': next_run_utc.isoformat(),
            'next_run_et': _fmt_et(next_run_utc),
            'next_run_relative': _relative(next_run_utc),
            'stop_run_et': stop_run_et,
            'schedule_description': None,
            'edit_url': edit_url,
            'overlap': 'green',
        })

    # Recording rows - active/paused (only stop job remains; start already fired)
    for rec_id, stop_job in stop_ids.items():
        if rec_id in start_ids:
            continue  # already handled above
        next_run = stop_job.next_run_time
        if next_run is None:
            continue
        stop_run_utc = to_naive_utc(next_run)

        rec = recordings.get(rec_id)
        if rec and rec.status not in WINDOW_OPEN_STATUSES:
            continue  # orphaned stop job for a finished/aborted recording
        name = rec.name if rec else f'Recording #{rec_id}'
        started = (rec.started_at or rec.start_time) if rec else now

        items.append({
            '_start_utc': started,
            '_end_utc': stop_run_utc,
            '_next_run_utc': started,
            'id': f'active_{rec_id}',
            'display_name': f'Recording: {name}',
            'type': 'active',
            'next_run_utc': started.isoformat(),
            'next_run_et': _fmt_et(started),
            'next_run_relative': 'in progress',
            'stop_run_et': _fmt_et(stop_run_utc),
            'schedule_description': None,
            'edit_url': f'/recordings/{rec_id}',
            'overlap': 'green',
        })

    # A recording's side jobs: a line on its row, or - when that row is not on the page, e.g.
    # a retry armed for a recording whose stop job is gone - a one-off row of their own,
    # named, since the catch-all below would render a raw id as a skippable recurring job.
    rows_by_rec = {}
    for item in items:
        m = re.match(r'^(?:start|active)_(\d+)$', item['id'])
        if m:
            rows_by_rec[int(m.group(1))] = item
    for kind, rec_id, job in sorted(side_jobs, key=lambda t: t[0]):
        if job.next_run_time is None:
            continue
        run_utc = to_naive_utc(job.next_run_time)
        line_label, row_label = _RECORDING_SIDE_JOBS[kind]
        parent = rows_by_rec.get(rec_id)
        if parent is not None:
            parent.setdefault('pending_lines', []).append(f'{line_label} {_fmt_et(run_utc)}')
            # The same, as data for a script that keeps clear of them (dev/changelog/2204).
            parent.setdefault('pending_runs', []).append({'kind': kind, 'id': job.id,
                                                          'next_run_utc': run_utc.isoformat()})
            continue
        rec = recordings.get(rec_id)
        if rec is not None and rec.status not in (
                REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED,
                REC_STATUS_RETRYING):
            continue  # orphaned, same as the start/stop rows above
        name = rec.name if rec else f'Recording #{rec_id}'
        items.append({
            '_start_utc': run_utc,
            '_end_utc': run_utc,
            '_next_run_utc': run_utc,
            'id': job.id,
            'display_name': f'{row_label}: {name}',
            'type': 'one_off',
            'next_run_utc': run_utc.isoformat(),
            'next_run_et': _fmt_et(run_utc),
            'next_run_relative': _relative(run_utc),
            'stop_run_et': None,
            'schedule_description': None,
            'edit_url': f'/recordings/{rec_id}',
            'edit_label': 'Edit',
            'overlap': 'green',
        })

    # On-demand test job rows, and the one-shot od_job_retry_<id> a run deferred past a
    # recording leaves behind (dev/changelog/941). The retry is rendered by the same branch
    # because it IS that job's next attempt - a second row named after the same health check
    # would read as two runs booked, which is exactly what it is not. Only its schedule line
    # differs, since a retry is one-off however the job it belongs to recurs.
    for job in other_jobs[:]:
        m = re.match(r'^od_job_(retry_)?(\d+)$', job.id)
        if not m:
            continue
        other_jobs.remove(job)
        is_retry = bool(m.group(1))
        job_id = int(m.group(2))
        next_run = job.next_run_time
        if next_run is None:
            continue
        next_run_utc = to_naive_utc(next_run)

        od = od_jobs.get(job_id)
        if od and od.status != OD_JOB_STATUS_SCHEDULED:
            continue  # orphaned APScheduler job for a job that already finished
        label = f'Health check #{job_id}'
        if od and od.name:
            label = f'Health check: {od.name}'
        is_recurring = bool(od and od.recurring) and not is_retry

        od_item = {
            '_start_utc': next_run_utc,
            '_end_utc': next_run_utc,
            '_next_run_utc': next_run_utc,
            'id': job.id,
            'display_name': label,
            'type': 'recurring' if is_recurring else 'one_off',
            'next_run_utc': next_run_utc.isoformat(),
            'next_run_et': _fmt_et(next_run_utc),
            'next_run_relative': _relative(next_run_utc),
            'stop_run_et': None,
            'schedule_description': ('deferred past a recording' if is_retry
                                     else _trigger_description(job) if is_recurring else None),
            'edit_url': _check_group_url(od),
            'overlap': 'green',
            'recording_guard': _check_guard(ct_cfg, od),
            # Every occurrence inside the timeline's window, not only the next one, so a
            # recording booked over the second run is marked too (dev/changelog/1354).
            'later_runs_utc': _later_fire_times(job, horizon_utc) if is_recurring else [],
        }
        if is_retry:
            # No Run Now and no Skip: this row is already the deferral of a run that could not
            # go ahead, and both controls address the schedule it came from, not this one-shot.
            pass
        elif is_recurring:
            od_item['skip_url'] = f'/api/channel-tests/on-demand/{job_id}/skip-next'
        else:
            od_item['run_url'] = f'/api/channel-tests/on-demand/{job_id}/start'
            od_item['run_keep_schedule_prompt'] = True
            od_item['cancel_url'] = f'/api/channel-tests/on-demand/{job_id}/unschedule'
        items.append(od_item)

    # Recurring maintenance-window checks (recur_use_window=True) have no APScheduler job
    # at all - hc_window_dispatch owns starting them (app/check_window.py) - so they never
    # match the od_job_<id> regex above and would otherwise vanish from this page entirely.
    from ..scheduler import next_on_demand_run_for_job
    from .channel_tests import _recur_label

    # recur_paused=False matches the exact-time branch above: pausing a schedule calls
    # cancel_on_demand_job_schedule(), which removes the APScheduler row and so drops it
    # off this page too - a paused window job (no row to begin with) gets the same result
    # by being excluded here instead.
    window_jobs = OnDemandTestJob.query.filter_by(
        recurring=True, recur_use_window=True,
        status=OD_JOB_STATUS_SCHEDULED, recur_paused=False).all()
    for od in window_jobs:
        next_run_utc = next_on_demand_run_for_job(od, ct_cfg)
        if next_run_utc is None:
            continue
        label = f'Health check: {od.name}' if od.name else f'Health check #{od.id}'
        items.append({
            '_start_utc': next_run_utc,
            '_end_utc': next_run_utc,
            '_next_run_utc': next_run_utc,
            'id': f'od_window_{od.id}',
            'display_name': label,
            'type': 'recurring',
            'next_run_utc': next_run_utc.isoformat(),
            'next_run_et': _fmt_et(next_run_utc),
            'next_run_relative': _relative(next_run_utc),
            'stop_run_et': None,
            'schedule_description': _recur_label(od, ct_cfg),
            'edit_url': _check_group_url(od),
            'skip_url': f'/api/channel-tests/on-demand/{od.id}/skip-next',
            'overlap': 'green',
            'recording_guard': _check_guard(ct_cfg, od),
        })

    # Explains, per job, what it does and why Run Now isn't offered - shown in the greyed
    # Run Now item's toast for anything not in _run_now_supported_jobs(). dispatch_minutes is
    # read from the same ct_cfg already loaded above rather than a second load_config() call.
    dispatch_minutes = ct_cfg.get('window', {}).get('dispatch_interval_minutes', 5)
    _RUN_NOW_REASONS = {
        'hc_window_dispatch': (
            'Health Check Window: Start runs the next due health check inside your '
            f'configured maintenance window, checking every {dispatch_minutes} '
            f'{plural(dispatch_minutes, "minute")} '
            '(channel_testing.window.dispatch_interval_minutes). Run now is not offered: '
            'outside the window it does nothing, and inside it the next check is at most '
            'one interval away.'
        ),
        'hc_window_close': (
            'Health Check Window: End hard-stops any health checks still running when the '
            'maintenance window ends, and reports what was left over. Run now is not '
            'offered, because running it by hand would stop checks that are mid-run.'
        ),
        'search_index_janitor': (
            'Search Index Repair repairs a search index that is unusable with nothing else '
            'repairing it. To rebuild right now, use Maintenance -> Search index -> Rebuild now.'
        ),
    }

    run_now_supported = _run_now_supported_jobs()
    for job in other_jobs:
        next_run = job.next_run_time
        if next_run is None:
            continue
        next_run_utc = to_naive_utc(next_run)

        # Per-account sync jobs: account_sync_<id>
        m = re.match(r'^account_sync_(\d+)$', job.id)
        if m:
            account_id = int(m.group(1))
            account = accounts.get(account_id)
            account_name = account.name if account else f'Account {account_id}'
            td = getattr(job.trigger, 'interval', None)
            hours = int(td.total_seconds() / 3600) if td else '?'
            items.append({
                '_start_utc': next_run_utc,
                '_end_utc': next_run_utc,
                '_next_run_utc': next_run_utc,
                'id': job.id,
                'display_name': f'Sync: {account_name}',
                'type': 'recurring',
                'next_run_utc': next_run_utc.isoformat(),
                'next_run_et': _fmt_et(next_run_utc),
                'next_run_relative': _relative(next_run_utc),
                'stop_run_et': None,
                'schedule_description': f'every {hours} {plural(hours, "hour")}',
                'edit_url': f'/accounts/{account_id}/edit',
                'run_url': f'/api/jobs/{job.id}/run-now',
                'skip_url': f'/api/jobs/{job.id}/skip-next',
                'overlap': 'green',
                'recording_guard': sync_guard,
                'later_runs_utc': _later_fire_times(job, horizon_utc),
            })
            continue

        # A url source's own refresh job, and the retry a refused one queues
        # (app/scheduler.py, dev/changelog/1104). Edit goes to the owner account's page,
        # where the source's row is.
        m = re.match(r'^epg_source_refresh(_retry)?_(\d+)$', job.id)
        if m:
            is_retry, source_id = bool(m.group(1)), int(m.group(2))
            src = sources.get(source_id)
            src_name = src.name if src else f'EPG source {source_id}'
            td = getattr(job.trigger, 'interval', None)
            hours = int(td.total_seconds() / 3600) if td else '?'
            epg_item = {
                '_start_utc': next_run_utc,
                '_end_utc': next_run_utc,
                '_next_run_utc': next_run_utc,
                'id': job.id,
                'display_name': (f'EPG refresh retry: {src_name}' if is_retry
                                 else f'EPG refresh: {src_name}'),
                'type': 'one_off' if is_retry else 'recurring',
                'next_run_utc': next_run_utc.isoformat(),
                'next_run_et': _fmt_et(next_run_utc),
                'next_run_relative': _relative(next_run_utc),
                'stop_run_et': None,
                'schedule_description': (_retry_why(job, 'deferred behind an account sync or a '
                                                         'channel test run')
                                         if is_retry else
                                         f'every {hours} {plural(hours, "hour")}'),
                'cancel_url': _retry_cancel_url(job.id) if is_retry else None,
                'cancel_retry': is_retry,
                'edit_url': ((f'/accounts/{src.owner_account_id}' if src.owner_account_id
                              else f'/accounts#provider-{src.owner_provider_id}')
                             if src else None),
                'run_url': None if is_retry else f'/api/jobs/{job.id}/run-now',
                'skip_url': None,
                'overlap': 'green',
            }
            # A source's run history is the row itself (last_refresh_at / last_status /
            # last_error), already fetched above - no JobRun rows are written for it.
            epg_item['last_run_tracked'] = True
            refreshed = (src.last_refresh_at or src.last_success_at) if src else None
            if src is not None and src.last_status and refreshed is not None:
                _set_last_run(epg_item, refreshed, None, src.last_status, src.last_error)
            items.append(epg_item)
            continue

        # A lineup's own refresh job, and the retry a refused one queues (app/scheduler.py,
        # dev/changelog/2046). Its history is the row itself, like an EPG source's.
        m = re.match(r'^provider_lineup_refresh(_retry)?_(\d+)$', job.id)
        if m:
            is_retry, lineup_id = bool(m.group(1)), int(m.group(2))
            lineup = lineups.get(lineup_id)
            lineup_name = lineup.name if lineup else f'Lineup {lineup_id}'
            td = getattr(job.trigger, 'interval', None)
            hours = int(td.total_seconds() / 3600) if td else '?'
            lineup_item = {
                '_start_utc': next_run_utc,
                '_end_utc': next_run_utc,
                '_next_run_utc': next_run_utc,
                'id': job.id,
                'display_name': (f'Lineup refresh retry: {lineup_name}' if is_retry
                                 else f'Lineup refresh: {lineup_name}'),
                'type': 'one_off' if is_retry else 'recurring',
                'next_run_utc': next_run_utc.isoformat(),
                'next_run_et': _fmt_et(next_run_utc),
                'next_run_relative': _relative(next_run_utc),
                'stop_run_et': None,
                'schedule_description': (_retry_why(job, 'deferred behind an account sync or a '
                                                         'channel test run')
                                         if is_retry else
                                         f'every {hours} {plural(hours, "hour")}'),
                'cancel_url': _retry_cancel_url(job.id) if is_retry else None,
                'cancel_retry': is_retry,
                # Its lineup's page (dev/changelog/2051), while the lineup is there.
                'edit_url': f'/accounts/lineups/{lineup_id}' if lineup is not None else None,
                'edit_label': 'Open the lineup',
                'run_url': None if is_retry else f'/api/jobs/{job.id}/run-now',
                'skip_url': None,
                'overlap': 'green',
                'last_run_tracked': True,
            }
            if lineup is not None and lineup.last_status and lineup.last_refresh_at is not None:
                _set_last_run(lineup_item, lineup.last_refresh_at, None, lineup.last_status,
                              lineup.last_error)
            items.append(lineup_item)
            continue

        # One-shot deferred-sync retries: account_sync_retry_<id>. Own branch because
        # they don't match the account_sync_<id> regex above and would otherwise render
        # as a raw job id, with a Run Now button that run_job_now() answers 400 to.
        m = re.match(r'^account_sync_retry_(\d+)$', job.id)
        if m:
            account_id = int(m.group(1))
            account = accounts.get(account_id)
            account_name = account.name if account else f'Account {account_id}'
            items.append({
                '_start_utc': next_run_utc,
                '_end_utc': next_run_utc,
                '_next_run_utc': next_run_utc,
                'id': job.id,
                'display_name': f'Sync retry: {account_name}',
                'recording_guard': sync_guard,
                'type': 'one_off',
                'next_run_utc': next_run_utc.isoformat(),
                'next_run_et': _fmt_et(next_run_utc),
                'next_run_relative': _relative(next_run_utc),
                'stop_run_et': None,
                'schedule_description': _retry_why(job, 'deferred past a recording, a channel test '
                                                        'run or another sync'),
                'cancel_url': _retry_cancel_url(job.id),
                'cancel_retry': True,
                'edit_url': f'/accounts/{account_id}/edit',
                'run_url': None,
                'skip_url': None,
                'overlap': 'green',
            })
            continue

        # A waiting stream check's retry: stream_check_<check id>. Run Now is not offered -
        # the account page's Test a few channels is that button.
        m = re.match(r'^stream_check_(\d+)$', job.id)
        if m:
            owner = check_accounts.get(int(m.group(1)))
            account_name = owner[1] if owner else 'a deleted account'
            items.append({
                '_start_utc': next_run_utc,
                '_end_utc': next_run_utc,
                '_next_run_utc': next_run_utc,
                'id': job.id,
                'display_name': f'Stream check retry: {account_name}',
                'type': 'one_off',
                'next_run_utc': next_run_utc.isoformat(),
                'next_run_et': _fmt_et(next_run_utc),
                'next_run_relative': _relative(next_run_utc),
                'stop_run_et': None,
                'schedule_description': 'waiting for the channel tester, a recording or a '
                                        'block on the account',
                'edit_url': f'/accounts/{owner[0]}' if owner else None,
                'run_url': None,
                'skip_url': None,
                'overlap': 'green',
            })
            continue

        # One-shot deferred-maintenance retries: <base>_retry, queued when admission
        # refused a maintenance job (app/scheduler.py::_defer_job_for_contention). Same
        # shape as the sync retry above, named off the base job so the two read as a pair
        # rather than as an unexplained raw job id.
        if job.id.endswith('_retry') and job.id[:-len('_retry')] in RECURRING_META:
            base_name, edit_url, what = RECURRING_META[job.id[:-len('_retry')]]
            items.append({
                '_start_utc': next_run_utc,
                '_end_utc': next_run_utc,
                '_next_run_utc': next_run_utc,
                'id': job.id,
                'display_name': f'{base_name} retry',
                'what': what,
                'type': 'one_off',
                'next_run_utc': next_run_utc.isoformat(),
                'next_run_et': _fmt_et(next_run_utc),
                'next_run_relative': _relative(next_run_utc),
                'stop_run_et': None,
                'schedule_description': 'deferred past heavier database work',
                'edit_url': edit_url,
                'run_url': None,
                'skip_url': None,
                'overlap': 'green',
            })
            continue

        display_name, edit_url, what = RECURRING_META.get(job.id, (job.id, None, None))
        if job.id in ('auto_rules_evaluate', 'account_sync_queue', 'sports_match', 'epg_check',
                      'output_categories_refresh', 'event_categories'):
            if job.id == 'account_sync_queue':
                left = len((job.kwargs or {}).get('pending') or [])
                reason = f'{counted(left, "account")} left to sync, one at a time'
            else:
                reason = (job.kwargs or {}).get('reason')
            items.append({
                '_start_utc': next_run_utc,
                '_end_utc': next_run_utc,
                '_next_run_utc': next_run_utc,
                'id': job.id,
                'display_name': display_name,
                'what': what,
                'type': 'one_off',
                'next_run_utc': next_run_utc.isoformat(),
                'next_run_et': _fmt_et(next_run_utc),
                'next_run_relative': _relative(next_run_utc),
                'stop_run_et': None,
                'schedule_description': reason or 'queued after a guide import',
                'edit_url': edit_url,
                'run_url': None,
                'skip_url': None,
                'overlap': 'green',
            })
            continue
        item = {
            '_start_utc': next_run_utc,
            '_end_utc': next_run_utc,
            '_next_run_utc': next_run_utc,
            'id': job.id,
            'display_name': display_name,
            'what': what,
            'type': 'recurring',
            'next_run_utc': next_run_utc.isoformat(),
            'next_run_et': _fmt_et(next_run_utc),
            'next_run_relative': _relative(next_run_utc),
            'stop_run_et': None,
            'schedule_description': _trigger_description(job),
            'edit_url': edit_url,
            'skip_url': f'/api/jobs/{job.id}/skip-next',
            'overlap': 'green',
        }
        if job.id in run_now_supported:
            item['run_url'] = f'/api/jobs/{job.id}/run-now'
        else:
            item['run_disabled_reason'] = _RUN_NOW_REASONS.get(
                job.id, f'Running "{display_name}" on demand is not supported yet.')
        items.append(item)

    _apply_run_history(items)

    # Sort by _next_run_utc
    items.sort(key=lambda x: x['_next_run_utc'])

    # Overlap detection: interval-based. A probe (PROBE_JOBS) is on neither side of it: it
    # takes a moment and cannot get in anything's way, so it neither colors a neighbor nor
    # takes a color from one. Its own dot says so (overlap_probe) rather than claiming
    # "nothing nearby" when something is.
    for i, a in enumerate(items):
        if a['id'] in PROBE_JOBS:
            a['overlap_probe'] = True
            continue
        for j, b in enumerate(items):
            if i == j or b['id'] in PROBE_JOBS:
                continue
            if _intervals_overlap(a['_start_utc'], a['_end_utc'], b['_start_utc'], b['_end_utc']):
                a['overlap'] = 'red'
            elif (a['overlap'] != 'red' and
                  _interval_gap_seconds(a['_start_utc'], a['_end_utc'],
                                        b['_start_utc'], b['_end_utc']) < _OVERLAP_WARN_SECONDS):
                a['overlap'] = 'yellow'

    # Strip internal keys before returning
    for item in items:
        del item['_start_utc']
        del item['_end_utc']
        del item['_next_run_utc']

    # Health checks waiting for the tester, first in line first, at the top: they run before
    # anything with a time of its own. Outside the overlap pass, having no time to compare.
    items[:0] = _waiting_rows()

    # Event-triggered jobs (not APScheduler-scheduled; run after each recording's pipeline)
    _ps = cfg['recording'].get('post_script', {})
    if _ps.get('enabled', True):
        items.append({
            'id': 'post_complete_script',
            'display_name': 'Post-completion script: ' + (os.path.basename(_ps.get('path', '')) or '(not set)'),
            'type': 'on_event',
            'next_run_utc': None,
            'next_run_et': '-',
            'next_run_relative': 'after each recording completes',
            'stop_run_et': None,
            'schedule_description': 'Runs after each recording finishes post-processing',
            'edit_url': '/settings?q=post_script',
            'run_url': '/api/jobs/run-post-script',
            'overlap': 'green',
        })

    return items


@jobs_bp.route('/jobs')
def jobs_page():
    from .. import db
    with db.engine.connect():
        job_list = _build_job_list()
    return render_template('jobs.html', jobs=job_list)


@jobs_bp.route('/api/jobs/scheduled')
def jobs_api():
    from .. import db
    with db.engine.connect():
        job_list = _build_job_list()
    return jsonify(job_list)


@jobs_bp.route('/api/jobs/run-post-script', methods=['POST'])
def run_post_script():
    from ..config import load_config
    cfg = load_config()
    ps = cfg['recording'].get('post_script', {})

    if not ps.get('enabled', True):
        return jsonify({'error': 'Post-completion script is disabled'}), 400

    path = ps.get('path', '').strip()
    if not path:
        return jsonify({'error': 'No script path configured'}), 400

    timeout = ps.get('timeout_seconds', 300)
    cwd = os.path.dirname(os.path.abspath(path)) or None

    def _run():
        log.info('Manual post-script run: %s (cwd=%s)', path, cwd)
        try:
            result = subprocess.run([path], cwd=cwd, capture_output=True, timeout=timeout)
            if result.returncode == 0:
                log.info('Manual post-script succeeded: %s', path)
            else:
                stderr = result.stderr.decode(errors='replace').strip()[-500:]
                log.error('Manual post-script failed (exit %d): %s - %s', result.returncode, path, stderr)
        except subprocess.TimeoutExpired:
            log.error('Manual post-script timed out after %ds: %s', timeout, path)
        except Exception as exc:
            log.exception('Manual post-script error (%s): %s', path, exc)

    thread = threading.Thread(target=_run, daemon=True, name='manual_post_script')
    thread.start()
    return jsonify({'success': True, 'message': f'Script started: {path}'})


@jobs_bp.route('/api/jobs/<job_id>/skip-next', methods=['POST'])
def skip_next(job_id):
    from ..scheduler import get_scheduler, skip_next_run

    scheduler = get_scheduler()
    if scheduler is None or scheduler.get_job(job_id) is None:
        return jsonify({'error': 'Job not found'}), 404

    new_next = skip_next_run(job_id)
    if new_next is None:
        return jsonify({'error': 'Could not determine next run time'}), 400

    new_next_utc = to_naive_utc(new_next)
    return jsonify({
        'success': True,
        'next_run_et': _fmt_et(new_next_utc),
        'next_run_relative': _relative(new_next_utc),
    })


@jobs_bp.route('/api/jobs/<job_id>/cancel-retry', methods=['POST'])
def cancel_retry(job_id):
    """Take a sync's or a refresh's one-shot retry away. Its regular schedule is untouched."""
    from ..scheduler import remove_job_if_exists
    if not _CANCELLABLE_RETRY_RE.match(job_id):
        return jsonify({'error': 'That job is not a retry that can be cancelled.'}), 400
    if not remove_job_if_exists(job_id):
        return jsonify({'error': 'That retry is not waiting any more: it has started, or was '
                                 'cancelled already.'}), 404
    return jsonify({'success': True})


@jobs_bp.route('/api/jobs/<job_id>/run-now', methods=['POST'])
def run_job_now(job_id):
    from ..scheduler import get_scheduler

    scheduler = get_scheduler()
    if scheduler is None or scheduler.get_job(job_id) is None:
        return jsonify({'error': 'Job not found'}), 404

    app_obj = current_app._get_current_object()

    m = re.match(r'^account_sync_(\d+)$', job_id)
    if m:
        from ..database import Account
        from .. import db
        from ..accounts import manual_sync_restarts_schedule, run_manual_sync, sync_conflicts
        from ..config import load_config

        account_id = int(m.group(1))
        account = db.session.get(Account, account_id)
        if account is None:
            return jsonify({'error': 'Account not found'}), 404

        # Same shared check as the accounts page (DESIGN-concurrency.md 5.4) - refuse with
        # the reasons, and let an explicit force=true in the body override.
        body = request.get_json(silent=True) or {}
        if not body.get('force'):
            conflicts = sync_conflicts(account_id)
            if conflicts:
                return jsonify({
                    'error': f'Sync not started for "{account.name}": ' + ' '.join(conflicts),
                    'conflicts': conflicts,
                    # Where "Run when it's done" posts: the same line the Accounts page's
                    # dialog offers, since both are one refusal (app/sync_queue.py::add()).
                    'queue_url': url_for('accounts.queue_sync_api', account_id=account_id),
                }), 409

        # A manual sync like Sync now, so it follows the same setting: with no dialog here
        # to ask, the configured default decides whether it replaces the next scheduled run.
        restart = account.sync_enabled and manual_sync_restarts_schedule(load_config())
        threading.Thread(
            target=run_manual_sync, args=(app_obj, account_id),
            kwargs={'restart_schedule': restart},
            daemon=True, name=f'account-sync-{account_id}',
        ).start()
        message = f'Sync started for "{account.name}"'
        if restart:
            message += '. If it succeeds, it replaces the next scheduled sync'
        return jsonify({'success': True, 'message': message})

    m = re.match(r'^epg_source_refresh_(\d+)$', job_id)
    if m:
        from ..accounts import start_source_refresh
        started, message = start_source_refresh(app_obj, int(m.group(1)))
        return jsonify({'success': True, 'refresh_started': started, 'message': message})

    m = re.match(r'^provider_lineup_refresh_(\d+)$', job_id)
    if m:
        from ..provider_lineups import start_refresh
        started, message = start_refresh(app_obj, int(m.group(1)))
        return jsonify({'success': True, 'refresh_started': started, 'message': message})

    from ..scheduler import RUN_NOW_SYSTEM_JOBS, run_system_job_now
    if job_id in RUN_NOW_SYSTEM_JOBS:
        refusal = run_system_job_now(job_id)
        if refusal is not None:
            return jsonify({'error': f'Not started: {refusal.reason}'}), 409
        # No message: the page names the job itself ("Storage Folder Check started.").
        return jsonify({'success': True})

    if job_id == 'config_backup_daily':
        from ..config_backup import do_backup

        try:
            do_backup()
            return jsonify({'success': True, 'message': 'Backup completed'})
        except Exception as exc:
            return jsonify({'error': str(exc)}), 500

    return jsonify({'error': 'Run Now is not supported for this job'}), 400
