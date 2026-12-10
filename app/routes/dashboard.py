import hashlib
import json
import logging
import os
import queue
from datetime import datetime, timedelta

from flask import Blueprint, render_template, Response, stream_with_context, jsonify, url_for

from sqlalchemy import func
from sqlalchemy.orm import selectinload

from .. import db
from ..database import (
    Recording, RecordingEvent, Account, EpgSource, STALL_DETECTED,
    REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED,
    REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
    REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
    WINDOW_OPEN_STATUSES, ACCOUNT_STATUS_ERROR, ACCOUNT_STATUS_SYNCING,
)
from .. import events as ev
from .. import account_stats_view, setup_steps
from ..config import load_config
from ..tz_utils import UTC, get_display_tz, is_24h, to_local, to_naive_utc, format_local, relative
from ..accounts import get_sync_progress, next_sync_map, sync_signature
from .channel_tests import get_active_run_summary, schedule_phrase
from ..fmt_utils import REC_STATUS_DISPLAY, counted, initials, rec_is_waiting, rec_status_display
from ..logo_cache import resolve_logo_url
from ..recording_story import partial_note, stopped_early_note

dashboard_bp = Blueprint('dashboard', __name__)
log = logging.getLogger(__name__)

# The dashboard's recording rows reuse the one status vocabulary rather than a second copy,
# so the two surfaces cannot silently color - or name - the same status two different ways
# (CLAUDE.md: "one flag, one meaning; states are enumerated"). The label half was left
# behind here for as long as the table existed, which is why the template printed the raw
# enum and the Dashboard said CONCATENATING where every other page said JOINING
# (dev/changelog/961).
REC_ROW_STATUS_CLASS = {status: row[1] for status, row in REC_STATUS_DISPLAY.items()}

# ── The machine-readable half of a background-task row ───────────────────────
# `label` and `detail` on a task are display text: they are reworded whenever the wording
# is wrong, and the Dashboard's own history has two entries doing exactly that. `kind` is
# what a client keys a DECISION off, so that a reword cannot silently switch a behavior
# off. dashboard.js watches for BG_KIND_HEALTH_CHECK to know a health check has started or
# ended; nothing else reads one yet, and every row carries one anyway so the next reader
# does not have to add the field to four call sites first (dev/changelog/1082).
BG_KIND_HEALTH_CHECK = 'health_check'
BG_KIND_ACCOUNT_SYNC = 'account_sync'
BG_KIND_EPG_SOURCE_REFRESH = 'epg_source_refresh'
BG_KIND_POST_CAPTURE = 'post_capture'
BG_KIND_SEARCH_INDEX = 'search_index'
BG_KIND_MAINTENANCE = 'maintenance'
BG_KIND_EPG_SCAN = 'epg_scan'


# ── DESIGN.md 16.1/16.2: the sections, their order, and their one jump-off ───
# The order and the enabled set are USER state, stored in one /api/user-prefs row and read
# back here so the first paint is already correct - JS may upgrade the server's markup, it
# must never be required to calm it down (CLAUDE.md, Frontend rendering).
#
# Each section carries exactly one action and it is a forward jump-off naming its page
# (16.2). A section with no entry renders no control, so a section added later cannot
# silently inherit somebody else's page.
DASHBOARD_SECTIONS_PREF = 'dashboard_sections'

DASHBOARD_SECTIONS = {
    'timeline': {'label': 'Timeline',
                 'hint': 'Recordings and scheduled jobs on one time axis.',
                 'to': 'Jobs', 'endpoint': 'jobs.jobs_page'},
    'live': {'label': 'Recordings in progress',
             'hint': 'Capturing or finishing right now.',
             'to': 'Recordings', 'endpoint': 'recordings.index'},
    'upcoming': {'label': 'Upcoming recordings',
                 'hint': 'Scheduled, not started yet.',
                 'to': 'Recordings', 'endpoint': 'recordings.index'},
    'accounts': {'label': 'Account sync status',
                 'hint': 'Channel counts, last and next sync, sync errors.',
                 'to': 'Accounts', 'endpoint': 'accounts.accounts_list'},
    'health': {'label': 'Channel health check',
               'hint': 'Progress of a running health check run.',
               'to': 'Groups', 'endpoint': 'channel_groups.groups_page'},
    # Only while the output feed is on: the view leaves it out of the defs it renders and
    # offers in Customize otherwise, so a module that is off has no card and no toggle
    # (DESIGN-output-feed.md 12).
    'viewers': {'label': 'Watching now',
                'hint': 'IPTV players playing through the IPTV output, and how the last sessions ended.',
                'to': 'Settings', 'endpoint': 'settings.settings'},
}
DASHBOARD_FEED_SECTION = 'viewers'

# `upcoming` starts OFF because the timeline above it already answers "what is booked and
# when" - leaving both on ships the same recordings twice. One toggle in Customize brings
# it back. Everything else is on.
DASHBOARD_SECTION_ORDER = ['timeline', 'live', 'upcoming', 'accounts', 'health', 'viewers']
DASHBOARD_SECTION_ON = {'timeline': True, 'live': True, 'upcoming': False,
                        'accounts': True, 'health': True, 'viewers': True}

# Every status the Dashboard's two recording sections render - which is every status that is
# not an outcome. recording_signature() reads the same set, so the page and the signature it
# re-renders on cannot disagree about which rows exist.
DASHBOARD_REC_STATUSES = (*WINDOW_OPEN_STATUSES, REC_STATUS_CONCATENATING,
                          REC_STATUS_ANALYZING, REC_STATUS_CONVERTING, REC_STATUS_SCHEDULED)


def recording_signature() -> str:
    """A short string that changes whenever the set of recordings still under way changes.
    /api/nav-status carries it and the Dashboard renders the one its rows were read at, so
    the page knows a recording started, finished, was scheduled elsewhere or was edited
    without reloading (dev/changelog/1143). Built for more readers than the Dashboard: the
    Recordings list and the TV Guide's recording chips need the same trigger.

    Hashes, per row in DASHBOARD_REC_STATUSES: id and status, which move on every
    transition - a finished, failed or aborted row got there FROM one of these statuses, so
    no outcome is reached without the set changing; the parked and held-start fields, which
    change a row's cells with no status change and no SSE frame; and name, channel and the
    two times, which an edit from another tab moves. count(*) over the whole table adds the
    one change that touches no unfinished row: deleting a finished recording.

    Deliberately NOT hashed: anything SSE already keeps current inside a row (bytes, progress,
    ETA, stalls). Those move every second, and a signature that moved with them would re-render
    the page on every poll. updated_at is left out for the same reason - capture and conversion
    rewrite it constantly. A scan of a small table on every nav poll: ~0.04 ms on the live
    database."""
    rows = (db.session.query(
                Recording.id, Recording.status, Recording.name, Recording.channel_id,
                Recording.start_time, Recording.stop_time,
                Recording.postprocess_waiting_since, Recording.postprocess_waiting_on_name,
                Recording.start_deferred_since, Recording.start_deferred_for)
            .filter(Recording.status.in_(DASHBOARD_REC_STATUSES))
            .order_by(Recording.id).all())
    total = db.session.query(func.count(Recording.id)).scalar() or 0
    digest = hashlib.blake2s(repr([tuple(r) for r in rows]).encode(), digest_size=8).hexdigest()
    return f'{total}|{len(rows)}|{digest}'


#: How long an ended play stays on Watching now after it ended, and a refused one after its
#: last try. The Dashboard shows what is happening right now; the IPTV Output page's Recent
#: plays keeps the history. A player retries a refused play about every half minute, so a
#: refusal that is still going on stays listed (dev/changelog/1948).
FEED_RECENT_SECONDS = 60


def feed_rows(fcfg: dict, now: datetime) -> dict:
    """Watching now's plays at `now` (naive UTC), for an output feed that is on: the live
    ones this mode relays, the ended and refused ones of the last FEED_RECENT_SECONDS, and
    the redirected tune-ins, which ChannelBin never sees end. feed_signature() is built from
    this same answer, so the page and the trigger that re-renders it cannot disagree."""
    from .. import output_feed
    mode = output_feed.mode_of(fcfg)
    cutoff = now - timedelta(seconds=FEED_RECENT_SECONDS)
    # In redirect mode the plays ChannelBin sees are its own pictures (a waiting screen, an
    # Up next channel) and every play on a login not sent straight to the provider
    # (output_feed.seen_in_mode).
    live = [s for s in output_feed.live_sessions() if output_feed.seen_in_mode(s, mode)]
    # Two reads of the sessions: a play that ended between them is already in `live`, where
    # it renders as ended, and is not drawn a second time.
    live_ids = {s.id for s in live}
    return {
        'mode': mode,
        'live': live,
        'ended': [s for s in output_feed.recent_ended()
                  if s.id not in live_ids and s.ended_at is not None
                  and s.ended_at >= cutoff][:5],
        # Proxy mode redirects nothing; a tune-in kept from before a change of mode is still
        # on the IPTV Output page's Recent plays.
        'redirects': (output_feed.recent_redirects()[:5]
                      if output_feed.redirects_some(fcfg) else []),
        'refused': [r for r in output_feed.recent_refused() if r['at'] >= cutoff][:5],
    }


def feed_signature(rows: dict) -> str:
    """A short string that changes whenever Watching now's rows change: a play starts, ends,
    changes state or channel, or an ended or refused one ages out of feed_rows(). Read from
    memory, no database. /api/nav-status carries it and the Dashboard renders the one its rows
    were read at. A refused play's last try and count are left out, and its rows are keyed
    in a fixed order rather than the newest-first order they render in, since a player
    retrying every half minute would otherwise re-render the section on every poll; the
    minute tick keeps those and the elapsed times current."""
    key = (rows['mode'],
           [(s.id, s.state, s.channel_id, len(s.failovers)) for s in rows['live']],
           [s.id for s in rows['ended']],
           [(r['at'], r['feed_id'], r['feed_login']) for r in rows['redirects']],
           sorted((r['feed_id'], r['message'], r['feed_login']) for r in rows['refused']))
    return hashlib.blake2s(repr(key).encode(), digest_size=8).hexdigest()


def current_feed_signature(cfg=None) -> str:
    """feed_signature() of the rows Watching now would render now, '' while the output feed
    is off (the section is not on the page then)."""
    from .. import output_feed
    fcfg = output_feed.feed_config(cfg)
    if not output_feed.is_enabled(fcfg):
        return ''
    return feed_signature(feed_rows(fcfg, datetime.utcnow()))


def _section_state():
    """(order, enabled_map) for the dashboard's sections, from the user's stored prefs.

    One /api/user-prefs row holds both. It is user-written JSON, so anything that is not the
    shape this expects falls back to the defaults rather than being allowed to 500 a page it
    only arranges. Unknown keys are dropped and missing ones appended in their default
    position, so adding a section later cannot strand a user on a stored order that predates
    it - the new section simply appears.
    """
    from ..database import UserPref

    pref = db.session.get(UserPref, DASHBOARD_SECTIONS_PREF)
    try:
        stored = json.loads(pref.value) if pref and pref.value else None
    except ValueError:
        log.warning('Stored dashboard section prefs are not valid JSON - using defaults.')
        stored = None
    if not isinstance(stored, dict):
        return list(DASHBOARD_SECTION_ORDER), dict(DASHBOARD_SECTION_ON)

    raw_order = stored.get('order')
    order = [k for k in raw_order if k in DASHBOARD_SECTIONS] if isinstance(raw_order, list) else []
    order += [k for k in DASHBOARD_SECTION_ORDER if k not in order]

    raw_on = stored.get('on')
    on = dict(DASHBOARD_SECTION_ON)
    if isinstance(raw_on, dict):
        for key in DASHBOARD_SECTIONS:
            if key in raw_on:
                on[key] = bool(raw_on[key])
    return order, on


def _converting_detail(r):
    """Dashboard bg-task detail for a CONVERTING row: enrich with the persisted progress
    snapshot when it's fresh (updated within ~30s), else just the name. Reads only fields
    already on the row - no extra query. All fields nullable-guarded (Jinja/py rule)."""
    name = r.name
    updated = r.conversion_updated_at
    if not updated or (datetime.utcnow() - updated).total_seconds() > 30:
        return name
    pct = r.conversion_progress_pct
    eta = r.conversion_eta_seconds
    bits = []
    if pct is not None:
        bits.append(f'{pct:.0f}%')
    if eta is not None:
        mins = eta // 60
        bits.append(f'~{mins} min left' if mins >= 1 else '~<1 min left')
    return f'{name} - {", ".join(bits)}' if bits else name


def _joining_detail(r):
    """Dashboard bg-task detail for a CONCATENATING row: the live join's own numbers when an
    ffmpeg is running, else just the name.

    The registry read is a dict lookup, not a query - the join's progress is in memory
    because a join always re-runs from the top rather than resuming (see
    concatenator._concat_progress). No entry means the row is queued behind another job,
    which is a real state and reads as the bare name rather than a fabricated 0%."""
    from ..concatenator import concat_progress, concat_progress_parts
    prog = concat_progress(r.id)
    if prog is None:
        return r.name
    return f'{r.name} - {", ".join(concat_progress_parts(prog))}'


def _analyzing_detail(r):
    """Dashboard bg-task detail for an ANALYZING row: which whole-file read is running and
    how far through it is, else just the name.

    Same registry read and the same reasoning as _joining_detail above
    (postprocessor._analysis_progress). No entry means no pass is reading - between the two
    passes, or before the first one - which reads as the bare name rather than a 0% that
    describes nothing."""
    from ..postprocessor import analysis_progress, analysis_progress_parts
    prog = analysis_progress(r.id)
    if prog is None:
        return r.name
    return f'{r.name} - {", ".join(analysis_progress_parts(prog))}'


# ── DESIGN.md 16.1: the metric strip ────────────────────────────────────────
# The strip is why this page is not just a list. Every tile is DERIVED from state the page
# already holds - nothing here is hardcoded, and nothing is measured specially for it. That
# is deliberate and load-bearing: what the tiles show is expected to change once someone has
# lived with them, and it stays a one-function edit only while every value is derived.

# How far back "errors, last hour" looks, and how much of the log it is willing to read to
# answer. The cap is what keeps this a bounded read on a page with a scaling test: a busy
# hour can outrun it, in which case the tile undercounts rather than reading a 200MB file.
_ERROR_WINDOW = timedelta(hours=1)
_ERROR_SCAN_LINES = 4000

# How far back the timeline reaches for recordings that have already finished, so one that
# stalled and ended a few minutes ago is still on the axis rather than gone from the page the
# moment it completed (dev/changelog/1270).
# duplicated from static/js/dashboard.js TL_BACK_HOURS - the server picks the finished rows
# the axis's back half can show, the browser draws the axis.
TIMELINE_BACK = timedelta(hours=2)
FINISHED_STATUSES = (REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED)


def recently_finished(now):
    """Recordings that captured something and whose window ended inside TIMELINE_BACK.
    One query; segments come with them for partial_note()."""
    return (Recording.query.options(selectinload(Recording.segments))
            .filter(Recording.status.in_(FINISHED_STATUSES),
                    Recording.started_at.isnot(None),
                    Recording.stop_time > now - TIMELINE_BACK,
                    Recording.start_time < now)
            .order_by(Recording.start_time).all())


def _stalls_last_hour(recordings, now):
    """(stalls, recordings that had one) in the last hour, from the STALL_DETECTED events of
    the recordings handed in - the ones under way or finished inside TIMELINE_BACK, which is
    every recording that can have a stall that recent. Counted from the events rather than
    from a recording's running total, so a stall from three hours into a long capture is not
    counted as this hour's, and a recording that finished a minute ago still is."""
    ids = [r.id for r in recordings if r.started_at]
    if not ids:
        return 0, 0
    stalls, recs = (db.session.query(func.count(RecordingEvent.id),
                                     func.count(func.distinct(RecordingEvent.recording_id)))
                    .filter(RecordingEvent.recording_id.in_(ids),
                            RecordingEvent.event_type == STALL_DETECTED,
                            RecordingEvent.timestamp >= now - _ERROR_WINDOW)
                    .one())
    return stalls or 0, recs or 0


def _recent_error_counts(now):
    """(errors, criticals, lines_seen) in the last hour, from the tail of the log file.

    Returns (None, None, 0) when there is no readable log - the tile then says so rather
    than claiming zero errors, which is the one wrong answer here (a missing log is not a
    quiet hour).
    """
    from .logs import _log_file_path, _parse_lines, _tail_lines

    path = _log_file_path()
    if not path or not os.path.isfile(path):
        return None, None, 0
    try:
        records = _parse_lines(_tail_lines(path, _ERROR_SCAN_LINES))
    except OSError as exc:
        log.warning('Could not read the log file for the dashboard error tile: %s', exc)
        return None, None, 0

    cutoff = (now - _ERROR_WINDOW).strftime('%Y-%m-%d %H:%M:%S')
    errors = crits = seen = 0
    for rec in records:
        # String comparison, not parsing: the format is fixed-width and lexically ordered,
        # so this avoids building 4000 datetimes to answer one count. A record's ts carries
        # a ',mmm' the cutoff does not, which makes a record ON the cutoff second sort after
        # it - i.e. in-window, which is the right side to round toward.
        if rec['ts'] < cutoff:
            continue
        seen += 1
        if rec['level'] == 'CRITICAL':
            crits += 1
            errors += 1
        elif rec['level'] == 'ERROR':
            errors += 1
    return errors, crits, seen


def _metric_tiles(recordings, accounts, now, finished=()):
    """The six tiles of DESIGN.md 16.1's metric strip, each derived from data already read.

    `cls` is one of '', 'ok', 'warn', 'bad' and drives the tile's left rule and value color.
    """
    from ..fmt_utils import fmt_bytes
    from .recordings import time_ago_filter
    from .system import DVR_DIR_ROLE, _disk_bytes, disk_level, disk_used_pct

    capturing = [r for r in recordings if r.status == REC_STATUS_IN_PROGRESS]
    # "Finishing" is the umbrella for the three post-capture phases - joining, checking,
    # converting. It used to be "converting", which is also the badge for the third phase
    # alone, so a tile reading "1 converting" sat over a row badged JOINING
    # (dev/changelog/1247). The same word labels the timeline legend and the HA sensor.
    finishing = [r for r in recordings
                 if r.status in (REC_STATUS_CONVERTING, REC_STATUS_CONCATENATING,
                                 REC_STATUS_ANALYZING)]
    scheduled = [r for r in recordings if r.status == REC_STATUS_SCHEDULED]

    dvr_dir = load_config()['recording']['dvr_output_dir']
    disk_total, disk_free = _disk_bytes(dvr_dir, DVR_DIR_ROLE)
    used_pct = disk_used_pct(disk_total, disk_free)

    err_accounts = [a for a in accounts if a.status == ACCOUNT_STATUS_ERROR]
    synced = [a.last_sync_at for a in accounts if a.last_sync_at]
    oldest_sync = min(synced) if synced else None

    # logging's %(asctime)s writes SYSTEM-local wall clock, not UTC and not the configured
    # display timezone, so the cutoff is datetime.now() rather than utcnow().
    errors, crits, log_lines = _recent_error_counts(datetime.now())

    stalls, stalled_recs = _stalls_last_hour(list(recordings) + list(finished), now)
    nxt = scheduled[0] if scheduled else None

    return [
        {'key': 'Capturing now', 'value': str(len(capturing)),
         'sub': f'{len(finishing)} finishing' if finishing else 'nothing finishing',
         'cls': 'ok' if capturing else ''},
        {'key': 'Next recording',
         'value': relative(nxt.start_time, style='compact', now=now) if nxt else None,
         'sub': (nxt.channel.name if nxt and nxt.channel else nxt.name) if nxt else 'nothing scheduled',
         'cls': '', 'tip': nxt.name if nxt else None,
         # Deliberate exception to "never fill a tile with a per-record number" above -
         # this tile already names one specific recording, so linking it through is a
         # click-target fix (dev/changelog/666), not a new per-record fact.
         'href': url_for('recordings.recording_detail', recording_id=nxt.id) if nxt else None},
        {'key': 'Disk free', 'value': fmt_bytes(disk_free) if disk_free is not None else None,
         'sub': f'{used_pct}% used on {dvr_dir}' if used_pct is not None else f'{dvr_dir} is not mounted',
         'cls': disk_level(used_pct) or ''},
        # Both tiles name what they count. "Errors 0" beside a recording that had just
        # stalled six times read as the app saying nothing went wrong: a stall is logged as
        # a warning, not an error, and the stall tile counted only what was capturing at
        # that moment (dev/changelog/1270). "60 min" rather than "last hour" because the
        # longer key was cut to "LOG ERRORS, LAS..." at 1280 (dev/changelog/1292).
        {'key': 'Errors, 60 min',
         'value': None if errors is None else str(errors),
         'sub': ('no readable log file' if errors is None
                 else f'{crits} critical' if crits else f'{log_lines} log lines'),
         'cls': '' if errors is None else 'bad' if crits else 'warn' if errors else 'ok',
         'tip': ('ERROR and CRITICAL lines ChannelBin wrote to its log in the last hour.\n'
                 'A stall is a warning, not an error - the stall tile counts those.')},
        {'key': 'Stalls, 60 min', 'value': str(stalls),
         'sub': f'on {counted(stalled_recs, "recording")}' if stalls else 'none',
         'cls': 'bad' if stalls > 5 else 'warn' if stalls else 'ok',
         'tip': ('Times a stream stopped delivering video in the last hour, on any recording - '
                 'capturing now or already finished. Each recording\'s page says what '
                 'happened and what ChannelBin did about it.')},
        {'key': 'Accounts', 'value': f'{len(accounts) - len(err_accounts)} of {len(accounts)}',
         'sub': 'never synced' if oldest_sync is None else f'oldest sync {time_ago_filter(oldest_sync)}',
         'cls': 'bad' if err_accounts else 'ok'},
    ]


# ── DESIGN.md 16.3/16.4: what the timeline is drawn from ────────────────────

def _timeline_payload(recordings, accounts, now, finished=()):
    """Everything the timeline draws, as one JSON blob on the page (the GUIDE_CONFIG
    pattern) rather than a second endpoint - it is the same data this render already read.

    Times are epoch milliseconds UTC so the client does no timezone arithmetic; the labels
    on the axis are formatted by the browser in the user's own zone.

    Every job's runtime estimate, and the recording guard the scheduler will apply to it,
    are `_build_job_list()`'s - the same numbers /jobs shows, so the two pages cannot
    disagree about how long a job runs or whether it will yield (DESIGN.md 16.3, 16.4). A
    job with no run history arrives with `est_seconds: None` and draws as an outline with
    no length, never a number invented to make the bar legible.
    """
    from .jobs import _build_job_list, TIMELINE_HORIZON_HOURS

    account_color = {a.id: a.color for a in accounts}

    def _ms(dt):
        return int(dt.replace(tzinfo=UTC).timestamp() * 1000)

    rows = []
    for r in recordings:
        rows.append({
            'id': r.id,
            'name': r.name,
            'status': r.status,
            'channel': r.channel.name if r.channel else None,
            'color': account_color.get(r.channel.account_id) if r.channel else None,
            'start': _ms(r.start_time),
            'end': _ms(r.stop_time),
            'url': f'/recordings/{r.id}',
        })
    # A finished row says how it went, since its bar no longer carries a live state: a
    # partial file, stalls, a failure or a cancel each read differently from a clean one.
    for r in finished:
        if r.status == REC_STATUS_FAILED:
            note, trouble = 'Failed - open the recording for why.', True
        elif r.status == REC_STATUS_ABORTED:
            note, trouble = 'Cancelled.', False
        else:
            partial = partial_note(r)
            # The user's own Stop is said, and is not trouble (dev/changelog/1287).
            stopped = stopped_early_note(r)
            stalls = r.total_stall_count or 0
            parts = ([f'Partial: {partial}'] if partial else []) + (
                [stopped] if stopped else []) + (
                [f'Finished after {counted(stalls, "stall")}.'] if stalls else [])
            note = ' '.join(parts) or 'Finished cleanly.'
            trouble = bool(partial or stalls)
        rows.append({
            'id': r.id,
            'name': r.name,
            'status': r.status,
            'channel': r.channel.name if r.channel else None,
            'color': account_color.get(r.channel.account_id) if r.channel else None,
            'start': _ms(r.started_at or r.start_time),
            'end': _ms(r.stop_time),
            'url': f'/recordings/{r.id}',
            'note': note,
            'trouble': trouble,
        })

    jobs = []
    for job in _build_job_list():
        if not job.get('next_run_utc'):
            continue
        # The recording start/stop jobs are dropped, and ONLY those: they are the same
        # recordings the lanes above already draw, so keeping them would put every
        # scheduled capture on the page twice - once as a bar and once as a pip on the
        # rail beneath it. Everything else is kept by default, so a job type added to
        # _build_job_list later appears here rather than being silently missing.
        if job['id'].startswith(('start_', 'active_')):
            continue
        # One mark per occurrence inside the window, not one per job: a 6-hour sync fires
        # twice in 12 hours and a recording booked over the second run deferred it with
        # nothing on the axis saying so (dev/changelog/1354). The later runs are the
        # trigger's own, listed by _build_job_list for recording-guarded jobs only - the
        # 5-minute probes would put 144 marks a day on the rail.
        occurrences = [job['next_run_utc']] + list(job.get('later_runs_utc') or [])
        for n, when in enumerate(occurrences):
            jobs.append({
                'id': job['id'],
                'name': job['display_name'],
                'start': _ms(datetime.fromisoformat(when)),
                # 0 is the next run; a later one says "runs again" in its tooltip.
                'occurrence': n,
                'est_seconds': job['est_seconds'],
                # /jobs' own sentence, so the tooltip and the table word it once.
                'duration_line': job.get('duration_line'),
                # None for a job no recording can defer - only those with one are eligible
                # to be marked (16.4).
                'guard': job.get('recording_guard'),
                'url': '/jobs',
            })

    return {
        'now': _ms(now),
        'recordings': rows,
        'jobs': jobs,
        # The axis's forward reach, so the client draws the window the occurrences above
        # were listed for rather than a constant of its own.
        'horizon_hours': TIMELINE_HORIZON_HOURS,
    }


def _live_row_stats(rows, now):
    """Elapsed/remaining/bytes for each live row, so the page paints real numbers.

    The three stat cells used to render a literal '-' and wait for an SSE STATS_SNAPSHOT to
    fill them. Only a capturing recording emits those, so a PAUSED, RETRYING or
    CONCATENATING row sat on dashes indefinitely - and CLAUDE.md's frontend rule is that
    server-rendered initial state must already be right, with JS upgrading it rather than
    being required to calm it down.

    Reads only fields the caller has already loaded (`selectinload`-ed segments included):
    no query and no disk access per row, which `test_scaling_pages::test_dashboard_page`
    enforces. An in-flight segment's not-yet-recorded bytes are therefore missing here; SSE
    supplies them within a tick on the one status that has an in-flight segment at all.
    """
    stats = {}
    for r in rows:
        elapsed = (now - r.started_at).total_seconds() if r.started_at else 0
        stats[r.id] = (
            max(0, elapsed),
            max(0, (r.stop_time - now).total_seconds()),
            sum((s.bytes_recorded or 0) for s in r.segments if s.ended_at),
        )
    return stats


def _postcapture_row_cells(rows):
    """The three stat cells of a JOINING or ANALYZING row: what the phase is doing and how
    far it has got, from the same in-memory progress registries the Recordings list reads,
    plus the bytes the capture left. {id: [(key, value, tip), ...]}.

    These rows are past their stop time, so the Elapsed/Remaining pair the capture rows
    show would read "Remaining 0s" under an Elapsed still counting from the capture start -
    capture-era numbers under labels that read as current (dev/changelog/1247). Both
    registry reads are dict lookups under a lock, never a query, so
    test_scaling_pages::test_dashboard_page holds.
    """
    from ..concatenator import concat_progress, concat_progress_parts
    from ..postprocessor import analysis_progress, analysis_progress_parts

    cells = {}
    for r in rows:
        captured = sum((s.bytes_recorded or 0) for s in r.segments if s.ended_at)
        recorded = ('Captured', captured,
                    'Bytes the capture wrote to its segments. The finished file is what the '
                    'join produces from them.')
        # The words come from the two shared builders, never spelled here, so the Dashboard
        # and the Recordings list cannot describe one join two ways (tests/test_progress_parts).
        if r.status == REC_STATUS_CONCATENATING:
            prog = concat_progress(r.id)
            if prog is None:
                cells[r.id] = [('Joining', 'queued',
                                'Waiting for another join to finish before this one starts.'),
                               ('Segments', '-', None), recorded]
            else:
                parts = concat_progress_parts(prog)   # [pct?, 'N of M segments']
                cells[r.id] = [('Joining', parts[0] if len(parts) > 1 else 'running',
                                'How far the join of the segments has got.'),
                               ('Segments', parts[-1],
                                'Segments joined so far, of the segments being joined.'),
                               recorded]
        elif r.status == REC_STATUS_ANALYZING:
            prog = analysis_progress(r.id)
            if prog is None:
                cells[r.id] = [('Checking', 'between passes',
                                'No whole-file read is running right now: between two passes, '
                                'or before the first one.'),
                               ('Progress', '-', None), recorded]
            else:
                parts = analysis_progress_parts(prog)   # ['label (n of m)', pct?]
                cells[r.id] = [('Checking', parts[0],
                                'Which whole-file read of the joined file is running.'),
                               ('Progress', parts[1] if len(parts) > 1 else '-',
                                'How far through the joined file this pass has read.'),
                               recorded]
    return cells


def _epg_finding_lines(accounts) -> list[dict]:
    """One line per account whose EPG findings someone should act on, under the account rows
    (dev/changelog/1718), linking to the account's EPG sources card, where each source's line
    and its page are. Stored by the EPG check; three queries whatever the account count."""
    from ..database import EpgSource
    from ..epg_scorecard import dashboard_text, stored_findings
    found = stored_findings([a.id for a in accounts])
    if not any(found.values()):
        return []
    names = dict(db.session.query(EpgSource.id, EpgSource.name)
                 .filter(EpgSource.id.in_({f.source_id for rows in found.values()
                                           for f, _at in rows})))
    lines = []
    for a in accounts:
        text = dashboard_text([f for f, _at in found[a.id]], names)
        if text:
            lines.append({'account': a.name, 'text': text,
                          'url': url_for('accounts.account_detail', account_id=a.id,
                                         _anchor='acct-sources-head')})
    return lines


@dashboard_bp.route('/')
def dashboard():
    # Read before the rows: a change landing between the two then makes the next poll
    # re-render once more, where the other order would leave that change unseen.
    rec_sig = recording_signature()
    sync_sig = sync_signature()
    # Before any row this page renders: its Readiness write probe rolls back the session,
    # which would expire every loaded row and reload each one lazily (app/setup_steps.py).
    # After the two signatures, so a change landing in between re-renders the banner too.
    try:
        setup = setup_steps.evaluate()
    except Exception as exc:                              # noqa: BLE001 - logged; never break the page
        # The banner is a pointer, not the page: a Readiness context that cannot be built
        # costs the banner, never the dashboard under it. nav_summary() makes the same call.
        log.warning('dashboard: setup steps could not be read, banner left out: %s', exc)
        setup = None
    # selectinload segments: the active-card template counts `rec.segments | length` per
    # non-scheduled row, which is a lazy per-row load (N+1) without this - one batched query
    # instead. Guarded by test_scaling_pages::test_dashboard_page.
    active = Recording.query.options(selectinload(Recording.segments)).filter(
        Recording.status.in_(DASHBOARD_REC_STATUSES)
    ).order_by(Recording.start_time).all()
    accounts = Account.query.order_by(Account.created_at).all()
    finished = recently_finished(datetime.utcnow())
    # The account rows' second line (DESIGN.md 16.1): the same macros /accounts draws, from
    # the same numbers, so the two pages cannot disagree about an account's health. Rows
    # only - the windowed Usage section stays on /accounts (dev/changelog/1063). Unlike
    # section_context() this commits nothing, so it does not have to run before the queries
    # above; see its docstring.
    cfg = load_config()
    acct_stats = account_stats_view.rows_context(cfg, accounts)
    epg_findings = _epg_finding_lines(accounts)
    health_check = get_active_run_summary()
    # What the Channel health section says while nothing runs: when the guide's own check
    # next tests anything. It used to send a new user to Channel Groups to start one, beside
    # a health check that already existed (dev/changelog/1289).
    guide_check = None
    if health_check is None:
        from ..database import OnDemandTestJob
        sys_job = OnDemandTestJob.query.filter_by(is_system=True).first()
        if sys_job is not None:
            guide_check = (sys_job.name,
                           schedule_phrase(sys_job, cfg.get('channel_testing', {})))
    now = datetime.utcnow()

    # The two record sections are cut from the ONE query above rather than re-queried, so a
    # section's head count and the rows under it cannot come from two computations
    # (DESIGN.md 16.6).
    live = [r for r in active if r.status != REC_STATUS_SCHEDULED]
    upcoming = [r for r in active if r.status == REC_STATUS_SCHEDULED]

    order, enabled = _section_state()
    from .. import output_feed
    feed_cfg = output_feed.feed_config(cfg)
    section_defs = dict(DASHBOARD_SECTIONS)
    if output_feed.is_enabled(feed_cfg):
        rows = feed_rows(feed_cfg, now)
        feed = {'mode': rows['mode'], 'signature': feed_signature(rows),
                'live': [s.to_dict() for s in rows['live']],
                'ended': [s.to_dict() for s in rows['ended']],
                'redirects': rows['redirects'], 'refused': rows['refused']}
        # Named as the IPTV Output page names them: the guide row and its kind, never the
        # label the logs use (dev/changelog/1746).
        from ..output_feed_view import play_names
        feed['names'], feed['games'] = play_names(
            cfg, feed['live'] + feed['ended'] + feed['redirects'] + feed['refused'])
    else:
        feed = None
        section_defs.pop(DASHBOARD_FEED_SECTION, None)
        order = [k for k in order if k != DASHBOARD_FEED_SECTION]

    return render_template(
        'dashboard.html',
        recordings=active, accounts=accounts, health_check=health_check,
        guide_check=guide_check, feed=feed,
        acct_stats=acct_stats, epg_findings=epg_findings,
        next_sync=next_sync_map(accounts),
        live=live, upcoming=upcoming, now=now, live_stats=_live_row_stats(live, now),
        postcapture_cells=_postcapture_row_cells(live),
        rec_status_class=REC_ROW_STATUS_CLASS,
        # Per row rather than through the rec_status_label filter, because the parked
        # derivation needs a second column off the row. Built from the rows already
        # loaded - a dict build, no query (tests/test_scaling_pages.py::test_dashboard_page).
        rec_status_text={r.id: rec_status_display(
            r.status, waiting=bool(r.postprocess_waiting_since))[3] for r in active},
        rec_waiting_ids={r.id for r in active
                         if rec_is_waiting(r.status, r.postprocess_waiting_since)},
        section_defs=section_defs, section_order=order, section_on=enabled,
        section_pref_key=DASHBOARD_SECTIONS_PREF,
        # The signals dashboard.js swaps its self-refreshing regions on. Each signature is the
        # same one /api/nav-status carries, so the comparison is between two readings of one
        # function rather than between a page and a lookalike. The health kind is handed over
        # for the same reason the status labels above are: a client decision keyed on a
        # string the server owns.
        sync_sig=sync_sig,
        rec_sig=rec_sig,
        setup=setup,
        bg_health_kind=BG_KIND_HEALTH_CHECK,
        metrics=_metric_tiles(active, accounts, now, finished),
        timeline=_timeline_payload(active, accounts, now, finished),
    )


@dashboard_bp.route('/api/stats/<int:recording_id>')
def stats_snapshot(recording_id):
    """JSON snapshot of current recording stats (for initial page load)."""
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return jsonify({'error': 'not found'}), 404

    now = datetime.utcnow()
    elapsed = (now - rec.started_at).total_seconds() if rec.started_at else 0
    remaining = max(0, (rec.stop_time - now).total_seconds())

    # Current segment bytes (last segment without ended_at, or last segment)
    current_bytes = 0
    active_seg = None
    for seg in reversed(rec.segments):
        if seg.ended_at is None:
            active_seg = seg
            break
    if active_seg:
        try:
            current_bytes = os.path.getsize(active_seg.file_path)
        except OSError:  # segment file not on disk yet (or already cleaned up)
            current_bytes = 0

    total_bytes = sum((s.bytes_recorded or 0) for s in rec.segments if s.ended_at) + current_bytes

    return jsonify({
        'recording_id': recording_id,
        'name': rec.name,
        'status': rec.status,
        'elapsed_seconds': elapsed,
        'remaining_seconds': remaining,
        'total_bytes': total_bytes,
        'final_file_size': rec.final_file_size,
        'stall_count': rec.total_stall_count,
        'restart_count': rec.total_restart_count,
        'consecutive_failures': rec.consecutive_failures,
        'consecutive_failures_peak': rec.consecutive_failures_peak,
        'downtime_seconds': rec.total_downtime_seconds,
        'segment_count': len(rec.segments),
        'current_segment': active_seg.segment_number if active_seg else None,
    })


def _sse_response(recording_id=None):
    """Build an SSE Response subscribed to a single recording, or all recordings if None."""
    q = ev.subscribe(recording_id)

    def generate():
        # The first yield sits inside the try: a client that leaves before the first event
        # or keepalive closes the generator right here, and only the finally unsubscribes
        # its queue (dev/docs/BUGS.md 2026-10-19 @ 04:39:29 PM).
        try:
            yield ': connected\n\n'
            while True:
                try:
                    data = q.get(timeout=15)
                    yield f'data: {data}\n\n'
                except queue.Empty:
                    yield ': keepalive\n\n'
        finally:
            ev.unsubscribe(q, recording_id)

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive',
        },
    )


@dashboard_bp.route('/api/stream')
def stream_all():
    """SSE endpoint streaming events for all recordings."""
    return _sse_response()


@dashboard_bp.route('/api/stream/<int:recording_id>')
def stream_recording(recording_id):
    """SSE endpoint streaming events for a single recording."""
    return _sse_response(recording_id)


# Every WINDOW_OPEN_STATUSES member, explicitly - a status added to that tuple without a
# label here raises rather than rendering as somebody else's state.
_WINDOW_OPEN_LABEL = {
    REC_STATUS_IN_PROGRESS: 'Recording',
    REC_STATUS_PAUSED:      'Paused',
    REC_STATUS_RETRYING:    'Waiting to retry',
}


#: How many scheduled recordings the top bar's Recordings list shows; its foot links to the rest.
SCHEDULED_ROWS = 4


def _tester_run_href(ct: dict) -> str:
    """Where the running tester's row in the top bar's jobs list goes: what the run works on
    (design/standard.md §4.16). A check its owner's page (check_owner.page()), a game's check
    the game, a pre-recording check its recording, a stream check its account. A one-off test
    of a channel goes to that channel. Anything else, or an owner that is gone, the Jobs page."""
    from .. import check_owner
    from ..database import OnDemandTestJob
    kind = ct.get('run_kind')
    if kind == 'job' and ct.get('current_job_id') is not None:
        job = db.session.get(OnDemandTestJob, ct['current_job_id'])
        page = check_owner.page(job) if job is not None else None
        if page:
            return page
    elif kind == 'game_check' and ct.get('game_check_event_id') is not None:
        return url_for('sports.game_check_page', event_id=ct['game_check_event_id'])
    elif kind == 'pre_check' and ct.get('pre_check_recording_id') is not None:
        return url_for('recordings.recording_detail', recording_id=ct['pre_check_recording_id'])
    elif kind == 'stream_check' and ct.get('stream_check_account_id') is not None:
        return url_for('accounts.account_detail', account_id=ct['stream_check_account_id'])
    elif kind == 'one_off' and ct.get('current_channel_id') is not None:
        return url_for('channels.channel_detail', channel_id=ct['current_channel_id'])
    elif kind not in ('job', 'game_check', 'pre_check', 'stream_check', 'one_off', None):
        log.warning('The tester is running a %r, which the top bar does not know where to send.', kind)
    return url_for('jobs.jobs_page')


def _activity_status_dict():
    """Dict snapshot of current recording and background activity for the header indicators."""
    now = datetime.utcnow()

    def _fmt_et(dt_utc):
        return format_local(dt_utc, 'day_datetime')

    def _relative(dt_utc):
        return relative(dt_utc, style='compact', now=now)

    # ── Recording indicator ───────────────────────────────────────────────────
    # Two queries, not one. WINDOW_OPEN_STATUSES rows are already past their start, so they
    # must NOT carry the future-start_time clause - PAUSED and RETRYING were once filtered
    # alongside SCHEDULED under it and matched nothing, leaving a paused or retrying
    # recording invisible in this indicator (dev/changelog/663).
    live_recs = Recording.query.filter(
        Recording.status.in_(WINDOW_OPEN_STATUSES),
    ).order_by(Recording.start_time).all()
    scheduled_recs = Recording.query.filter(
        Recording.status == REC_STATUS_SCHEDULED,
        Recording.start_time > now,
    ).order_by(Recording.start_time).all()

    if live_recs:
        rec_state = 'active'
    elif scheduled_recs:
        rec_state = 'dim'
    else:
        rec_state = 'hidden'

    # The top bar's Recordings list (design/standard.md §4.16): each row names its channel
    # and when it ends or starts, the clock alone on the same day, with how far off it is.
    # The zone and clock are read once: _at() runs per row (CLAUDE.md, no hidden I/O).
    tz, h24 = get_display_tz(), is_24h()
    today = to_local(now, tz).date()

    def _at(dt_utc):
        style = 'clock' if to_local(dt_utc, tz).date() == today else 'weekday_time'
        return format_local(dt_utc, style, tz=tz, h24=h24)

    def _channel(r):
        # channel and group are joined loads on Recording, so this reads no row.
        if r.group is not None:
            return r.group.name
        return r.channel.name if r.channel is not None else ''

    def _logo(r):
        # The logo tile beside a row (design/standard.md 4.22), for the name _channel() gives
        # it: a group's row names the group, so it wears the group's initials, never its
        # serving channel's logo (dev/changelog/1252). A pure function of loaded columns.
        if r.group is not None or r.channel is None:
            return ''
        return resolve_logo_url(r.channel)

    active_rec_data = []
    for r in live_recs:
        secs_remaining = max(0, (r.stop_time - now).total_seconds())
        active_rec_data.append({
            'id': r.id,
            'name': r.name,
            'channel': _channel(r),
            'logo': _logo(r), 'initials': initials(_channel(r)),
            'href': url_for('recordings.recording_detail', recording_id=r.id),
            'status': r.status,
            # Named, not just counted: "3 recordings" is a lie when one of them is a dead
            # stream backing off toward a reconnect. Same wording the recordings list uses.
            'state_label': _WINDOW_OPEN_LABEL[r.status],
            'seconds_remaining': int(secs_remaining),
            'stop_time_et': _fmt_et(r.stop_time),
            'ends_at': _at(r.stop_time),
            'ends_in': _relative(r.stop_time),
        })

    next_sched = None
    if scheduled_recs:
        r = scheduled_recs[0]
        next_sched = {
            'id': r.id,
            'name': r.name,
            'href': url_for('recordings.recording_detail', recording_id=r.id),
            'start_et': _fmt_et(r.start_time),
            'start_relative': _relative(r.start_time),
        }
    scheduled_rows = [{
        'id': r.id,
        'name': r.name,
        'channel': _channel(r),
        'logo': _logo(r), 'initials': initials(_channel(r)),
        'href': url_for('recordings.recording_detail', recording_id=r.id),
        'status': r.status,
        'starts_at': _at(r.start_time),
        'starts_in': _relative(r.start_time),
    } for r in scheduled_recs[:SCHEDULED_ROWS]]

    recording_payload = {
        'state': rec_state,
        'active': active_rec_data,
        'scheduled_count': len(scheduled_recs),
        'next_scheduled': next_sched,
        'scheduled': scheduled_rows,
    }

    # ── Background indicator ──────────────────────────────────────────────────
    from ..channel_tester import get_status as ct_status, running_words
    ct = ct_status()

    # Every row carries an `href`: the chip's tooltip renders each task as a link to the
    # thing it is about, so a job the user can see is a job the user can reach in one click
    # (dev/changelog/949). A task whose work has no page of its own points at the page that
    # lists its kind - /jobs or /maintenance - never at nothing.
    bg_tasks = []

    # Channel health test
    if ct['is_running']:
        total = ct.get('total_channels') or 0
        done = ct.get('completed_channels') or 0
        ch_name = ct.get('current_channel_name', '')
        if ch_name:
            detail = f'Testing {ch_name} ({done + 1} of {total})' if total else f'Testing {ch_name}'
        else:
            detail = f'{done} of {total} channels tested' if total else 'Starting…'
        bg_tasks.append({'kind': BG_KIND_HEALTH_CHECK,
                         # What the tester runs, by name ('Health check "NBC"').
                         'label': running_words() or 'Channel health test', 'detail': detail,
                         'href': _tester_run_href(ct)})

    # Account sync
    syncing_accounts = Account.query.filter_by(status=ACCOUNT_STATUS_SYNCING).all()
    for acc in syncing_accounts:
        progress = get_sync_progress(acc.id)
        if progress and progress['phase'] == 'channels' and progress['total']:
            detail = f"Syncing {acc.name} - {progress['done']:,} of {progress['total']:,} channels"
        elif progress and progress['phase'] == 'epg':
            detail = f"Syncing {acc.name} - {progress['done']:,} EPG entries"
        else:
            detail = f'Syncing {acc.name}'
        bg_tasks.append({'kind': BG_KIND_ACCOUNT_SYNC,
                         'label': 'Account sync', 'detail': detail,
                         'href': url_for('accounts.account_detail', account_id=acc.id)})

    # An EPG source refreshing on its own - its interval job or Refresh now. One inside an
    # account's sync is that sync's work and already shown above.
    syncing_ids = {acc.id for acc in syncing_accounts}
    for src in EpgSource.query.filter(EpgSource.refresh_started_at.isnot(None)).all():
        if src.owner_account_id in syncing_ids:
            continue
        bg_tasks.append({'kind': BG_KIND_EPG_SOURCE_REFRESH,
                         'label': 'EPG source refresh', 'detail': f'Refreshing {src.name}',
                         'href': (url_for('accounts.account_detail',
                                          account_id=src.owner_account_id)
                                  if src.owner_account_id is not None
                                  else url_for('accounts.accounts_list')
                                  + f'#provider-{src.owner_provider_id}')})

    # The three post-capture phases - already counted via `live` on the Dashboard's own
    # recording sections (IN_PROGRESS + CONCATENATING + ANALYZING + CONVERTING all render as
    # one "Recordings in progress" list there). Each label names its own phase: the analysis
    # pass is a whole-file read that reaches hours on a large capture, so a background-task
    # row calling it "Concatenating" is the defect dev/changelog/867 removed.
    for status_val, label in [(REC_STATUS_CONCATENATING, 'Joining segments'),
                              (REC_STATUS_ANALYZING, 'Checking the joined file'),
                              (REC_STATUS_CONVERTING, 'Converting')]:
        recs_in_status = Recording.query.filter_by(status=status_val).all()
        for r in recs_in_status:
            detail = r.name
            # Per-row, never rebinding the loop's own `label` - a second recording in the
            # same status would otherwise inherit the first one's parked wording.
            row_label = label
            if rec_is_waiting(status_val, r.postprocess_waiting_since):
                # Parked to let another recording have the machine, so the phase labels
                # above describe work that has stopped. Same display-only derivation the
                # recordings list makes; the row's status is untouched (dev/changelog/954).
                row_label = ('Conversion paused' if status_val == REC_STATUS_CONVERTING
                             else 'Waiting to convert')
                detail = f'{r.name} - waiting on "{r.postprocess_waiting_on_name}"'
            elif status_val == REC_STATUS_CONVERTING:
                detail = _converting_detail(r)
            elif status_val == REC_STATUS_CONCATENATING:
                detail = _joining_detail(r)
            elif status_val == REC_STATUS_ANALYZING:
                detail = _analyzing_detail(r)
            bg_tasks.append({'kind': BG_KIND_POST_CAPTURE,
                             'label': row_label, 'detail': detail,
                             'href': url_for('recordings.recording_detail', recording_id=r.id)})

    # Search index rebuild - the window between "sync complete" and "index rebuilt" (up to
    # ~90s) used to have no indicator at all, even though real work was still happening
    # (dev/changelog/461).
    from ..search_index import rebuilding_index_names
    for name in rebuilding_index_names():
        bg_tasks.append({'kind': BG_KIND_SEARCH_INDEX,
                         'label': 'Search index rebuild', 'detail': f'Rebuilding {name} index',
                         'href': url_for('system.maintenance') + '#m-index'})

    # The admission registry (app/admission.py) is the only record of a maintenance job -
    # retention sweeps and the daily database maintenance leave no row anywhere else, so
    # this chip was silent for their whole duration while they held the database axis. The
    # other three kinds are deliberately NOT read from here: tester, sync and rebuild each
    # already have a row above built from the database, with progress detail the registry
    # does not carry, and reporting them twice would say the same work is happening twice.
    from ..admission import KIND_EPG_SCAN, KIND_MAINTENANCE, describe_active
    admission_held = describe_active()
    for kind, label, _age in admission_held:
        if kind == KIND_MAINTENANCE:
            bg_tasks.append({'kind': BG_KIND_MAINTENANCE,
                             'label': 'Database maintenance', 'detail': label or 'Running',
                             'href': url_for('system.maintenance')})
        elif kind == KIND_EPG_SCAN:
            # The EPG similarity scan (dev/changelog/1325): the registry is its only
            # live record too, the same way as maintenance above.
            bg_tasks.append({'kind': BG_KIND_EPG_SCAN,
                             'label': 'EPG similarity scan', 'detail': label or 'Running',
                             'href': url_for('epg_manager.epg_manager', tab='similar')})

    # Health checks waiting for the tester (app/check_line.py): the top bar's jobs list shows
    # them under the running work (design/standard.md §4.16). The Jobs page's own rows, so the
    # two say the same thing; a fixed number of queries whatever the line holds.
    from .jobs import _waiting_rows
    queued = [{'label': row['display_name'], 'detail': row['what'],
               'href': row['edit_url'] or url_for('jobs.jobs_page')}
              for row in _waiting_rows()]

    bg_active = bool(bg_tasks)

    # Dim state: a background job scheduled to start within the next hour. Bounded
    # deliberately - an unbounded "any future job" check would leave this chip dim almost
    # permanently, defeating the point of a "something's imminent" signal (decided
    # 2026-08-05). Which jobs count is routes/jobs.py::dims_background_chip's call, by
    # cadence: a job that recurs within the hour is always imminent and so never news,
    # while a daily or multi-hour one is (dev/changelog/1353).
    _BG_DIM_WINDOW = timedelta(minutes=60)
    next_bg_job = None
    future_jobs = []
    try:
        from ..scheduler import get_scheduler, scheduler_is_live
        from .jobs import RECURRING_META, dims_background_chip, retry_base_job_id
        scheduler = get_scheduler()
        # A dead loop's registered jobs are not upcoming; readiness says why the chip is
        # gone (dev/changelog/1114).
        if scheduler and scheduler_is_live():
            # label, and the page that job's kind is managed from - the tooltip row is a
            # link like every other one, so each entry owns its own destination rather
            # than every scheduled job landing on the same generic list. System jobs are
            # named from the table /jobs names them from.
            from ..database import OnDemandTestJob
            sys_job = OnDemandTestJob.query.filter_by(is_system=True).first()
            jobs_url = url_for('jobs.jobs_page')

            def _bg_label(job_id):
                base = retry_base_job_id(job_id) or job_id
                if base in RECURRING_META:
                    name, edit_url, _what = RECURRING_META[base]
                    return (name, edit_url or jobs_url)
                # Real job id is per-account (`account_sync_<id>`, or its deferred-retry
                # sibling `account_sync_retry_<id>`) - there is no single global sync job.
                if base.startswith('account_sync_'):
                    return ('Account / EPG Sync', url_for('accounts.accounts_list'))
                if base.startswith('epg_source_refresh_'):
                    return ('EPG refresh', jobs_url)
                if sys_job is not None and base == f'od_job_{sys_job.id}':
                    return (sys_job.name, jobs_url)
                if base.startswith('od_job_'):
                    return ('Health check', jobs_url)
                return (base, jobs_url)

            cutoff = now + _BG_DIM_WINDOW
            # One get_jobs() read, and a retry's base job resolved from it: the
            # scheduler's get_job() is a SELECT on the jobstore, and this runs on every
            # nav-status poll of every open tab.
            all_jobs = scheduler.get_jobs()
            by_id = {j.id: j for j in all_jobs}
            for j in all_jobs:
                if j.next_run_time is None:
                    continue
                nrt_utc = to_naive_utc(j.next_run_time)
                if nrt_utc > cutoff:
                    continue
                if not dims_background_chip(j, by_id.get):
                    continue
                label, href = _bg_label(j.id)
                future_jobs.append((nrt_utc, label, href))
            if future_jobs:
                future_jobs.sort(key=lambda t: t[0])
                nrt_utc, label, href = future_jobs[0]
                next_bg_job = {
                    'label': label,
                    'href': href,
                    'time_et': _fmt_et(nrt_utc),
                    'relative': _relative(nrt_utc),
                }
    except Exception as exc:
        # Indicator is best-effort - never let it break the nav-status poll - but a
        # failure here must not be silent (this used to swallow everything unlogged).
        log.warning('Could not read scheduler jobs for activity status: %s', exc)
        next_bg_job = None
        future_jobs = []
    bg_has_scheduled = bool(future_jobs)

    if bg_active:
        bg_state = 'active'
    elif bg_has_scheduled:
        bg_state = 'dim'
    else:
        bg_state = 'hidden'

    background_payload = {
        'state': bg_state,
        'tasks': bg_tasks,
        'queued': queued,
        'next_scheduled': next_bg_job,
        # Every held admission ticket, whether or not it also earned a `tasks` row above.
        # Two readers: a leaked ticket presents only as work that never runs and this is
        # where its age shows, and it is the sole way an out-of-process reader can see the
        # registry at all - it lives in this process's memory, not in the database.
        'admission': [{'kind': kind, 'label': label, 'age_seconds': age}
                      for kind, label, age in admission_held],
    }

    return {
        'recording': recording_payload,
        'background': background_payload,
    }


@dashboard_bp.route('/api/activity/status')
def activity_status():
    return jsonify(_activity_status_dict())


def _search_readiness_dict():
    """Search-index readiness, keyed by which index SET a field selection needs.

    THE KEY NAMES ARE NOT INDEX NAMES. `channels` is the answer for a search over channel
    columns only; `programs` is the answer for one that also touches a program column, so
    it covers BOTH indexes and is False whenever either is unusable. The client mirrors
    channel_search._index_names() to pick between them - see __applySearchReadiness in
    static/js/channel-search.js, which carries the same warning. The tuple keys
    readiness_map() returns are not JSON-serializable, which is why they are flattened
    here rather than passed through.

    `rebuild_refused` is why the search page's notice may not offer a rebuild right now, and
    is read only while something is unusable, since a healthy poll has no notice to fill.

    This runs on EVERY page in the app, not just the search page: 4 state rows plus 4
    watermark lookups per poll, all index hits. dev/changelog/427.
    """
    from ..search_index import (SEARCH_INDEX_CHANNELS, SEARCH_INDEX_NAMES,
                                manual_rebuild_refusal, readiness_map)
    ready = readiness_map()
    refused = '' if all(answer[0] for answer in ready.values()) else manual_rebuild_refusal()
    return {name: {'ready': ready[names][0], 'reason': ready[names][1], 'rebuild_refused': refused}
            for name, names in (('channels', (SEARCH_INDEX_CHANNELS,)),
                                ('programs', SEARCH_INDEX_NAMES))}


@dashboard_bp.route('/api/nav-status')
def nav_status():
    """Combined nav-bar payload: system stats + unread alert summary + activity indicators.

    Replaces what used to be 3 separate polling loops in base.html with a single
    endpoint polled at `display.nav_poll_interval_seconds`.

    `account_sync` is `accounts.sync_signature()`, which /accounts compares against the one
    its rows were rendered at to know when to re-render itself. `alert_signature` does the
    same job for /alerts (dev/changelog/1131), and `recording_signature` for the Dashboard's
    recording regions (dev/changelog/1143). `health_check` is
    `channel_tester.health_check_signature()`, which the Groups list and the Channel page
    follow a test run on (dev/changelog/1158). `feed_signature` is the Dashboard's Watching
    now trigger, '' while the output feed is off.
    """
    from .system import _system_stats_dict
    from ..channel_tester import health_check_signature
    from .alerts import _unread_alert_summary, alert_signature
    from ..readiness import nav_summary
    sync_sig = sync_signature()
    # The sidebar's Recordings count, the same COUNT inject_globals renders it from.
    recordings_total = db.session.query(func.count(Recording.id)).scalar() or 0
    payload = dict(
        stats=_system_stats_dict(),
        alerts=_unread_alert_summary(),
        activity=_activity_status_dict(),
        search=_search_readiness_dict(),
        account_sync=sync_sig,
        alert_signature=alert_signature(),
        recording_signature=recording_signature(),
        feed_signature=current_feed_signature(),
        recordings_total=recordings_total,
        health_check=health_check_signature(),
    )
    # The Get started link's count. Cached like Readiness's, and keyed on the sync signature
    # and the recording count read just above, so a first sync or a first recording moves it
    # at the next poll. Before Readiness's own: an evaluation here refreshes that cache too,
    # so the two never cost two evaluations in one poll.
    payload['setup'] = setup_steps.nav_summary(sync_sig, recordings_total)
    # Cached for 30s inside nav_summary(), and never able to run an on-demand check - a poll
    # that spawned a process or opened a provider connection would be the exact thing the
    # Readiness page refuses to do on page load (dev/changelog/950).
    payload['readiness'] = nav_summary()
    return jsonify(**payload)


