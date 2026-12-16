import hashlib
import json
import logging
import os
import queue
import re
from datetime import datetime, timedelta

from flask import Blueprint, render_template, Response, stream_with_context, jsonify, url_for

from sqlalchemy import func
from sqlalchemy.orm import selectinload

from .. import db
from ..database import (
    Recording, Account, EpgSource,
    REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
    REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
    WINDOW_OPEN_STATUSES, ACCOUNT_STATUS_SYNCING,
)
from .. import events as ev
from .. import account_expiry, account_stats_view, setup_steps
from ..config import load_config
from ..tz_utils import UTC, get_display_tz, is_24h, to_local, to_naive_utc, format_local, relative
from ..accounts import get_sync_progress, next_sync_map, sync_signature
from .channel_tests import get_active_run_summary, schedule_phrase
from ..fmt_utils import counted, initials, rec_is_waiting, rec_status_display
from ..logo_cache import resolve_logo_url

dashboard_bp = Blueprint('dashboard', __name__)
log = logging.getLogger(__name__)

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


# ── Home's cards and how a person arranges them (design/standard.md 4.4, mockup 92) ───
# Customize this page keeps a layout per device under HOME_LAYOUT_PREF (and its `_phone`
# twin), read here so the first paint is already the person's arrangement. The order below is
# each column's own; the big numbers sit across the top.
HOME_LAYOUT_PREF = 'home_layout'
HOME_SECTIONS = ('stats', 'watching', 'recordings', 'timeline', 'accounts', 'health', 'chart')
HOME_COLS = {'stats': 'top', 'watching': 'main', 'recordings': 'main', 'timeline': 'main',
             'accounts': 'side', 'health': 'side', 'chart': 'side'}
HOME_NAMES = {'stats': 'Big numbers', 'watching': 'Watching now', 'recordings': 'Recordings',
              'timeline': 'Timeline', 'accounts': 'Accounts', 'health': 'Health check',
              'chart': 'The last 14 days'}
# Only while the IPTV output is on: off, Watching now has no card and no place in Customize.
HOME_FEED_SECTION = 'watching'

# The Dashboard's layout before Home (one list for every device, {'order', 'on'}), read only to
# carry the cards a person had hidden over to Home until they arrange Home themselves. The order
# is not carried: Home starts on mockup 92's order (dev/changelog/1992). "live" and
# "upcoming" are Home's one Recordings card, hidden only when both were.
DASHBOARD_SECTIONS_PREF = 'dashboard_sections'
_CARRIED = {'timeline': ('timeline',), 'watching': ('viewers',), 'accounts': ('accounts',),
            'health': ('health',), 'recordings': ('live', 'upcoming')}

# Every status Home's three lists of recordings render - which is every status that is not an
# outcome. recording_signature() reads the same set, so the page and the signature it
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


def feed_signature(sessions, mode: str) -> str:
    """A short string that changes whenever Watching now's rows change: a play starts, ends,
    or changes state, channel or how often it moved. Read from memory, no database.
    /api/nav-status carries it and Home renders the one its rows were read at; the minute tick
    keeps each play's elapsed time current."""
    key = (mode, sorted((s.id, s.state, s.channel_id, len(s.failovers)) for s in sessions))
    return hashlib.blake2s(repr(key).encode(), digest_size=8).hexdigest()


def current_feed_watching(cfg=None) -> tuple:
    """(feed_signature(), how many plays) of the plays Watching now would show now, ('', 0)
    while the IPTV output is off (Home has no Watching now then). The top bar's IPTV output chip
    counts this list, so the chip and Watching now never disagree; read from memory."""
    from .. import output_feed
    from ..output_feed_view import STATE_ON, seen_sessions
    fcfg = output_feed.feed_config(cfg)
    if not output_feed.is_enabled(fcfg):
        return '', 0
    sessions = seen_sessions(fcfg, STATE_ON)
    return feed_signature(sessions, output_feed.mode_of(fcfg)), len(sessions)


def _carried_layout():
    """The layout Home starts on for a person who has not arranged it yet: mockup 92's order,
    with the cards they had hidden on the Dashboard hidden (_CARRIED), or None when they never
    arranged the Dashboard either. Stored JSON a person's browser wrote, so a value of any
    other shape counts as never arranged."""
    from ..database import UserPref
    pref = db.session.get(UserPref, DASHBOARD_SECTIONS_PREF)
    try:
        stored = json.loads(pref.value) if pref and pref.value else None
    except ValueError:
        log.warning('The stored Dashboard layout is not valid JSON - Home starts on its own.')
        return None
    on = stored.get('on') if isinstance(stored, dict) else None
    if not isinstance(on, dict):
        return None
    hidden = [card for card, old in _CARRIED.items()
              if all(key in on and not on[key] for key in old)]
    return {'order': list(HOME_SECTIONS), 'hidden': hidden}


def home_layout(sections) -> dict:
    """Everything Customize this page and the first paint need: each device's stored layout
    (or the carried one), the column each card sits in on a desktop, and each device's order
    and hidden cards settled the way util.js::initSectionLayout settles them, so the page is
    drawn as it will stay and no card moves or vanishes once the script runs."""
    from .recordings import read_section_pref
    from ..sports_view import layout_columns
    carried = None
    prefs = {}
    for device, key in (('desk', HOME_LAYOUT_PREF), ('phone', HOME_LAYOUT_PREF + '_phone')):
        pref = read_section_pref(key)
        if pref is None:
            if carried is None:
                carried = _carried_layout() or {}
            pref = carried or None
        prefs[device] = pref

    def settle(pref):
        # duplicated from static/js/util.js::initSectionLayout's settle() - the server draws
        # the first paint the script would otherwise rearrange.
        order = [s for s in (pref or {}).get('order') or [] if s in sections]
        for i, s in enumerate(sections):
            if s not in order:
                order.insert(i, s)
        hidden = [s for s in (pref or {}).get('hidden') or [] if s in sections]
        return {'order': order, 'hidden': hidden}

    cols = {k: HOME_COLS[k] for k in sections}
    return {
        'sections': list(sections), 'cols': cols,
        'names': {k: HOME_NAMES[k] for k in sections},
        'key': HOME_LAYOUT_PREF,
        'pref': prefs['desk'], 'pref_phone': prefs['phone'],
        'at': layout_columns(prefs['desk'], cols),
        'desk': settle(prefs['desk']), 'phone': settle(prefs['phone']),
    }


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


# ── Home's three lists of recordings (mockup 92): work in progress only ──────
# Every status a row can be in is named in exactly one list, so a status added later lands in
# none until it is placed. A finished, failed or cancelled recording is on Recordings, not here.
HOME_UNDER_WAY = WINDOW_OPEN_STATUSES
HOME_FINISHING = (REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING)
#: How many of the scheduled recordings Coming up lists; a link opens the rest on Recordings.
HOME_COMING_ROWS = 3


def _attention():
    """Needs attention's two counts, each with the page that has the detail: the unread alerts
    the bell counts (errors and warnings, never INFO, design/standard.md 4.16) and the
    Readiness tasks the sidebar's Readiness count counts (capabilities blocked or degraded).
    Both are reads the nav poll already makes. Called before the route loads any row: with a
    cold cache, nav_summary() evaluates Readiness, whose write probe rolls the session back
    and would expire every row already loaded."""
    from .alerts import _unread_severity_counts
    from ..readiness import nav_summary
    counts = _unread_severity_counts()
    ready = nav_summary()
    alerts = counts['error_count'] + counts['warn_count']
    tasks = (ready.get('blocked') or 0) + (ready.get('degraded') or 0)
    out = []
    if alerts:
        out.append({'n': alerts, 'text': counted(alerts, 'alert'), 'href': url_for('alerts.alert_center')})
    if tasks:
        out.append({'n': tasks, 'text': counted(tasks, 'Readiness task'),
                    'href': url_for('system.readiness_page')})
    return out


def _big_numbers(live, finishing, coming, now, attention):
    """Home's four big numbers (design/standard.md 4.6, mockup 92), each one the app produces:
    what is recording, the next recording, what needs attention and the recordings' disk."""
    from ..fmt_utils import fmt_bytes
    from .system import DVR_DIR_ROLE, _disk_bytes, disk_level, disk_used_pct

    dvr_dir = load_config()['recording']['dvr_output_dir']
    disk_total, disk_free = _disk_bytes(dvr_dir, DVR_DIR_ROLE)
    used_pct = disk_used_pct(disk_total, disk_free)
    nxt = coming[0] if coming else None
    need = sum(a['n'] for a in attention)
    return [
        {'key': 'recording', 'icon': 'record', 'tone': 'red', 'label': 'Recording now',
         'value': str(len(live)),
         'sub': f'{len(finishing)} finishing' if finishing else 'Nothing finishing',
         'tip': 'Recordings under way: capturing, retrying or paused.\n'
                'Under it, how many are joining, checking or converting.',
         'scroll': 'h-recordings'},
        {'key': 'next', 'icon': 'time', 'tone': 'red', 'label': 'Next recording',
         'value': relative(nxt.start_time, style='compact', now=now).removeprefix('in ') if nxt else '-',
         'sub': f'On {nxt.group.name if nxt.group else nxt.channel.name if nxt.channel else nxt.name}'
                if nxt else 'Nothing scheduled',
         'tip': nxt.name if nxt else None,
         'href': url_for('recordings.recording_detail', recording_id=nxt.id) if nxt else None},
        {'key': 'attention', 'icon': 'warning', 'tone': 'amber', 'label': 'Needs attention',
         'value': str(need), 'links': attention, 'sub': None if attention else 'All clear',
         'cls': 'warn' if attention else '',
         'tip': ('Alerts you have not read, and Readiness tasks not done.\n'
                 'Each line under the number opens its page.') if attention
                else 'No unread alerts, and nothing left to do on Readiness.',
         'href': attention[0]['href'] if attention else None},
        {'key': 'disk', 'icon': 'disk', 'tone': 'teal', 'label': 'Disk free',
         'value': fmt_bytes(disk_free) if disk_free is not None else '-',
         'sub': f'{used_pct}% used on {dvr_dir}' if used_pct is not None else f'{dvr_dir} is not mounted',
         'cls': disk_level(used_pct) or '',
         'tip': 'Where recordings are written.\nAmber at 80% used, red at 90%.',
         'href': url_for('system.maintenance') + '#m-storage'},
    ]


# ── The Timeline (mockup 92): recordings in progress and ChannelBin's own scheduled work ──

#: A job is drawn on the Timeline when the Jobs page's average says a run takes this long or
#: longer. The short ones that run all through the day (most syncs, the search index, cleanup)
#: would bury the lane in slivers; Jobs lists every one.
TIMELINE_JOB_MIN_SECONDS = 60
# A health check's rows on the job list. The checks are drawn from _check_runs(), the plan the
# Health check card words, so their job rows are read for the guard and the page alone.
_CHECK_JOB_ID = re.compile(r'^od_(?:job_retry|job|window)_(\d+)$')


def _timeline_payload(recordings, accounts, now, checks=None, cfg=None):
    """Everything the Timeline draws, as one JSON blob on the page (the GUIDE_CONFIG pattern)
    rather than a second endpoint - it is the same data this render already read.

    Times are epoch milliseconds UTC so the client does no timezone arithmetic; the labels on
    the axis are formatted by the browser in the user's own zone.

    `recordings` are the ones in progress only: a finished, failed or cancelled recording is on
    Recordings, not here. `checks` is _check_runs()' answer: each health check where it would
    run and for how long, with what its settings say a run takes beside it. `jobs` are the
    other scheduled jobs whose Jobs-page average (`_build_job_list()`'s, so the two pages cannot
    disagree) is TIMELINE_JOB_MIN_SECONDS or more, once per run inside the window, each with
    the recording guard the scheduler applies to it (DESIGN.md 16.4); a job with no average is
    left off, never drawn at an invented length.
    """
    from .jobs import _build_job_list, _check_group_url, _check_guard, TIMELINE_HORIZON_HOURS
    from ..check_window import kept_estimate

    account_color = {a.id: a.color for a in accounts}

    def _ms(dt):
        return int(dt.replace(tzinfo=UTC).timestamp() * 1000)

    rows = []
    for r in recordings:
        rows.append({
            'id': r.id,
            'name': r.name,
            'status': r.status,
            # What the row under the card names: the group a recording records, else its channel.
            'channel': r.group.name if r.group else r.channel.name if r.channel else None,
            'color': account_color.get(r.channel.account_id) if r.channel else None,
            'start': _ms(r.start_time),
            'end': _ms(r.stop_time),
            'url': f'/recordings/{r.id}',
            'waiting': rec_is_waiting(r.status, r.postprocess_waiting_since),
            'waiting_on': r.postprocess_waiting_on_name,
            'stalls': r.total_stall_count or 0,
        })

    check_rows = {}
    jobs = []
    for job in _build_job_list():
        m = _CHECK_JOB_ID.match(job['id'])
        if m:
            check_rows.setdefault(int(m.group(1)), job)
            continue
        if not job.get('next_run_utc'):
            continue
        # The recording start/stop jobs are the recordings the lanes above already draw.
        if job['id'].startswith(('start_', 'active_')):
            continue
        est = job.get('est_seconds')
        if not est or est < TIMELINE_JOB_MIN_SECONDS:
            continue
        # One bar per occurrence inside the window, not one per job: a 6-hour job fires twice
        # in 12 hours, and a recording booked over the second run defers it (dev/changelog/1354).
        occurrences = [job['next_run_utc']] + list(job.get('later_runs_utc') or [])
        for n, when in enumerate(occurrences):
            start = _ms(datetime.fromisoformat(when))
            jobs.append({
                'id': job['id'],
                'name': job['display_name'],
                'start': start,
                'stop': start + int(est * 1000),
                # 0 is the next run; a later one says "runs again" in its tooltip.
                'occurrence': n,
                'est_seconds': est,
                # /jobs' own sentence, so the tooltip and the table word it once.
                'duration_line': job.get('duration_line'),
                # None for a job no recording can defer (16.4).
                'guard': job.get('recording_guard'),
                'url': '/jobs',
            })

    work, window = [], None
    if checks is not None:
        ct_cfg = (cfg or load_config()).get('channel_testing', {})
        plan = checks['window']
        # The window's checks it closes on before they start are said, not silently left off.
        window = {'start': _ms(plan['start']), 'end': _ms(plan['end']),
                  'left_over': [j.name for j in plan.get('left_over', [])]}
        for run in checks['runs']:
            job = run['job']
            row = check_rows.get(job.id) or {}
            terms = kept_estimate(job, ct_cfg)
            work.append({
                'id': job.id,
                'name': job.name,
                'start': _ms(run['start']),
                'stop': _ms(run['stop']),
                'seconds': run['seconds'],
                # How many runs the length is the average of; 0 while it is the settings'.
                'runs': run['runs'],
                'window': run['window'],
                # A retry runs once, at its own time: the check's schedule is not when it runs.
                'retry': run['retry'],
                'schedule': None if run['window'] or run['retry'] else schedule_phrase(job, ct_cfg),
                'est_seconds': terms['seconds'],
                'channels': terms['channels'],
                'test_seconds': terms['test_seconds'],
                'wait_seconds': terms['wait_seconds'],
                'profile': terms['profile'],
                'guard': row.get('recording_guard') or _check_guard(ct_cfg, job),
                'url': row.get('edit_url') or _check_group_url(job),
            })

    return {
        'now': _ms(now),
        'recordings': rows,
        'checks': work,
        'window': window,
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


def _check_runs(cfg, now, health_check) -> dict:
    """The health checks still to run, each with where it would run: the window's checks from
    check_window.tonight_plan() (the dispatcher's order and ticks) and every other scheduled
    check at its own time, each as long as check_window.check_seconds() says. Read from the
    scheduler's registered jobs, never a second schedule of its own. {'window': the plan's
    start, end, label and left_over, 'runs': [{'job', 'start', 'stop', 'seconds', 'runs',
    'window', 'retry'}] by start}. A check put off past a recording has a one-off retry before
    its usual time; the earlier of the two is its next run, and `retry` says which it is."""
    from ..check_window import check_seconds, tonight_plan
    from ..database import OnDemandTestJob, OD_JOB_STATUS_SCHEDULED
    ct_cfg = cfg.get('channel_testing', {})
    from ..scheduler import get_scheduler, scheduler_is_live
    dispatch_next, timed, retry = None, {}, set()
    try:
        scheduler = get_scheduler()
        if scheduler and scheduler_is_live():
            for job in scheduler.get_jobs():
                if job.next_run_time is None:
                    continue
                if job.id == 'hc_window_dispatch':
                    dispatch_next = to_naive_utc(job.next_run_time)
                m = re.match(r'^od_job_(retry_)?(\d+)$', job.id)
                if m:
                    at, jid = to_naive_utc(job.next_run_time), int(m.group(2))
                    if jid not in timed or at < timed[jid]:
                        timed[jid] = at
                        retry.discard(jid)
                        if m.group(1):
                            retry.add(jid)
    except Exception as exc:                              # noqa: BLE001 - logged; the card says less
        log.warning('Home could not read the scheduler for the next health checks: %s', exc)
    busy = (now + timedelta(seconds=health_check['eta_seconds'])
            if health_check and health_check.get('eta_seconds') else None)
    plan = tonight_plan(ct_cfg, now, dispatch_next=dispatch_next, busy_until=busy)
    runs = [dict(c, window=True, retry=False) for c in plan['checks']]
    jobs = (OnDemandTestJob.query.filter(OnDemandTestJob.id.in_(list(timed)),
                                         OnDemandTestJob.status == OD_JOB_STATUS_SCHEDULED).all()
            if timed else [])
    seconds = check_seconds(jobs, ct_cfg)
    for job in jobs:
        secs, n = seconds[job.id]
        at = timed[job.id]
        runs.append({'job': job, 'start': at, 'stop': at + timedelta(seconds=secs),
                     'seconds': secs, 'runs': n, 'window': False, 'retry': job.id in retry})
    runs.sort(key=lambda r: r['start'])
    return {'window': plan, 'runs': runs}


def _next_check_words(checks, now, guide_check) -> str:
    """What the Health check card says while nothing runs (mockup 92): the next check, when and
    for about how long, then the window's others. With none scheduled, the TV Guide check's own
    schedule sentence, so an install whose guide check is off says so (dev/changelog/1289)."""
    from ..fmt_utils import fmt_duration_phrase, join_labels
    runs = [r for r in checks['runs'] if r['start'] >= now]
    if not runs:
        if guide_check and guide_check[1]:
            return f'"{guide_check[0]}" tests the channels in your TV Guide {guide_check[1]}.'
        if guide_check:
            return f'"{guide_check[0]}" has no schedule, so nothing tests your TV Guide channels on its own.'
        return 'No health check is scheduled. Test now on a channel\'s page checks it once.'
    tz, h24 = get_display_tz(), is_24h()
    today = to_local(now, tz).date()

    def when(dt):
        style = 'clock' if to_local(dt, tz).date() == today else 'weekday_time'
        return format_local(dt, style, tz=tz, h24=h24)

    first = runs[0]
    words = (f'Next: {first["job"].name}, at {when(first["start"])} '
             f'({relative(first["start"], style="compact", now=now)}), '
             f'for {fmt_duration_phrase(first["seconds"])}.')
    rest = [r['job'].name for r in runs[1:] if r['window']]
    if rest:
        words += f' Then {join_labels(rest)}, in the health check window, {checks["window"]["label"]}.'
    left = [j.name for j in checks['window'].get('left_over') or []]
    if left:
        words += f' The window closes before {join_labels(left)} can start.'
    return words


@dashboard_bp.route('/')
def dashboard():
    # Read before the rows: a change landing between the two then makes the next poll
    # re-render once more, where the other order would leave that change unseen.
    from .alerts import alert_signature
    rec_sig = recording_signature()
    sync_sig = sync_signature()
    alert_sig = alert_signature()
    # Before any row this page renders: its Readiness write probe rolls back the session,
    # which would expire every loaded row and reload each one lazily (app/setup_steps.py).
    # After the two signatures, so a change landing in between re-renders the banner too.
    try:
        setup = setup_steps.evaluate()
    except Exception as exc:                              # noqa: BLE001 - logged; never break the page
        # The banner is a pointer, not the page: a Readiness context that cannot be built
        # costs the banner, never the page under it. nav_summary() makes the same call.
        log.warning('Home: setup steps could not be read, banner left out: %s', exc)
        setup = None
    # After setup's own evaluation, which warms the Readiness cache, and before any row.
    attention = _attention()
    # selectinload segments: a row's line sums its segments' bytes, which is a lazy per-row
    # load (N+1) without this - one batched query instead. Guarded by
    # test_scaling_pages::test_dashboard_page.
    active = Recording.query.options(selectinload(Recording.segments)).filter(
        Recording.status.in_(DASHBOARD_REC_STATUSES)
    ).order_by(Recording.start_time).all()
    accounts = Account.query.order_by(Account.created_at).all()
    # The account rows' health line: the same numbers and macros /accounts draws, so the two
    # pages cannot disagree about an account's health. Rows only - the windowed Usage section
    # stays on /accounts (dev/changelog/1063). This commits nothing, so it does not have to run
    # before the queries above.
    cfg = load_config()
    acct_stats = account_stats_view.rows_context(cfg, accounts)
    epg_findings = _epg_finding_lines(accounts)
    health_check = get_active_run_summary()
    now = datetime.utcnow()
    guide_check = None
    from ..database import OnDemandTestJob
    sys_job = OnDemandTestJob.query.filter_by(is_system=True).first()
    if sys_job is not None:
        guide_check = (sys_job.name, schedule_phrase(sys_job, cfg.get('channel_testing', {})))
    checks = _check_runs(cfg, now, health_check)

    # The three lists are cut from the ONE query above rather than re-queried, so a band's
    # count and the rows under it cannot come from two computations.
    live = [r for r in active if r.status in HOME_UNDER_WAY]
    finishing = [r for r in active if r.status in HOME_FINISHING]
    coming = [r for r in active if r.status == REC_STATUS_SCHEDULED]

    from .. import connection_limits as connlim
    from .. import output_feed
    feed_cfg = output_feed.feed_config(cfg)
    feed_on = output_feed.is_enabled(feed_cfg)
    watching, feed_sig = [], ''
    if feed_on:
        from ..output_feed_view import STATE_ON, seen_sessions, watching_rows
        feed_sig = feed_signature(seen_sessions(feed_cfg, STATE_ON), output_feed.mode_of(feed_cfg))
        watching = watching_rows(cfg)
    sections = [k for k in HOME_SECTIONS if feed_on or k != HOME_FEED_SECTION]

    # A row names its group when it records one, else its channel, as the top bar's list does;
    # each a pure function of loaded columns (channel and group are joined loads).
    acct_name = {a.id: a.name for a in accounts}
    rec_where = {}
    for r in active:
        if r.group is not None:
            rec_where[r.id] = {'name': r.group.name, 'logo': '', 'initials': initials(r.group.name),
                               'url': url_for('channel_groups.group_detail', group_id=r.group.id),
                               'account': ''}
        elif r.channel is not None:
            rec_where[r.id] = {'name': r.channel.name, 'logo': resolve_logo_url(r.channel),
                               'initials': initials(r.channel.name),
                               'url': url_for('channels.channel_detail', channel_id=r.channel.id),
                               'account': acct_name.get(r.channel.account_id, '')}
        else:
            rec_where[r.id] = {'name': '', 'logo': '', 'initials': initials(r.name), 'url': '',
                               'account': ''}

    return render_template(
        'dashboard.html',
        accounts=accounts, health_check=health_check, guide_check=guide_check,
        next_check_words=_next_check_words(checks, now, guide_check),
        feed_on=feed_on, watching=watching, feed_sig=feed_sig,
        feed_mode=output_feed.mode_of(feed_cfg) if feed_on else '',
        acct_stats=acct_stats, epg_findings=epg_findings,
        chart=account_stats_view.home_chart(cfg),
        next_sync=next_sync_map(accounts),
        in_use=connlim.holder_counts(),
        expiry=account_expiry.account_notices([a.id for a in accounts], now),
        limits=connlim.limits_for_accounts(
            accounts, cfg.get('accounts', {}).get('default_max_connections', 1)),
        live=live, finishing=finishing, coming=coming[:HOME_COMING_ROWS],
        coming_total=len(coming), now=now,
        live_stats=_live_row_stats(live, now),
        postcapture_cells=_postcapture_row_cells(finishing),
        rec_where=rec_where,
        # Per row rather than through the rec_status_label filter, because the parked
        # derivation needs a second column off the row. Built from the rows already
        # loaded - a dict build, no query (tests/test_scaling_pages.py::test_dashboard_page).
        rec_status_text={r.id: rec_status_display(
            r.status, waiting=bool(r.postprocess_waiting_since))[3] for r in active},
        rec_waiting_ids={r.id for r in active
                         if rec_is_waiting(r.status, r.postprocess_waiting_since)},
        layout=home_layout(sections),
        # The signals dashboard.js swaps its self-refreshing regions on. Each signature is the
        # same one /api/nav-status carries, so the comparison is between two readings of one
        # function rather than between a page and a lookalike. The health kind is handed over
        # for the same reason the status labels above are: a client decision keyed on a
        # string the server owns.
        sync_sig=sync_sig, rec_sig=rec_sig, alert_sig=alert_sig,
        setup=setup,
        bg_health_kind=BG_KIND_HEALTH_CHECK,
        big_numbers=_big_numbers(live, finishing, coming, now, attention),
        timeline=_timeline_payload(active, accounts, now, checks, cfg),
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
                if base.startswith('provider_lineup_refresh_'):
                    return ('Lineup refresh', jobs_url)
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
    now trigger, '' while the output feed is off, and `watching_count` the number of its plays,
    which the top bar's IPTV output chip shows (its list is /api/iptv-output/watching, read
    only when it is opened).
    """
    from .system import _system_stats_dict
    from ..channel_tester import health_check_signature
    from .alerts import _unread_alert_summary, alert_signature
    from ..readiness import nav_summary
    sync_sig = sync_signature()
    # The sidebar's Recordings count, the same COUNT inject_globals renders it from.
    recordings_total = db.session.query(func.count(Recording.id)).scalar() or 0
    feed_sig, watching_count = current_feed_watching()
    payload = dict(
        stats=_system_stats_dict(),
        alerts=_unread_alert_summary(),
        activity=_activity_status_dict(),
        search=_search_readiness_dict(),
        account_sync=sync_sig,
        alert_signature=alert_signature(),
        recording_signature=recording_signature(),
        feed_signature=feed_sig,
        watching_count=watching_count,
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


