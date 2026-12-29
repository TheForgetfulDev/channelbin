import os
import threading
from datetime import datetime

from flask import (
    Blueprint, request, jsonify, redirect,
    send_from_directory, current_app, make_response, url_for,
)

from ..json_numbers import whole_number, whole_number_or_none
from .. import db
from ..fmt_utils import iso_or_none
from ..database import (
    Account, Channel, ChannelTest, OnDemandTestJob, HealthCheckProfile,
    ChannelGroup, Recording,
    TEST_STATUS_COMPLETED, TEST_STATUS_CANCELLED, TEST_STATUS_FAILED,
    OD_JOB_STATUS_QUEUED, OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_RUNNING,
    OD_JOB_STATUS_CANCELLED, OD_JOB_IDLE_STATUSES,
)
from ..accounts import (
    duplicate_groups_within, lifecycle_states_for_channels,
    transfer_keeper_problem,
)
from ..channel_groups import (effective_score,
                              set_participation, build_group_with_members,
                              group_name_conflict, name_taken_text, evaluate_and_reconcile_group,
                              touch_group, schedule_is_live)
from .. import channel_hiding, check_owner
from ..config import load_config, config_default
from ..db_utils import retry_on_locked
from ..logo_cache import resolve_logo_url
from ..tz_utils import to_naive_utc, parse_form_time, format_local, parse_hhmm, format_clock

channel_tests_bp = Blueprint('channel_tests', __name__)


def _test_status_label(t) -> str:
    """PASS/WARN/FAIL/CANCELLED/WAITING for a ChannelTest - the single derivation shared by
    every surface. Exposed to Jinja as the `test_status_label` filter and mirrored in JS by
    util.js::testStatusLabel(); the three template copies and two JS copies this replaced
    all rendered a CANCELLED test as "FAIL". Callers layer their own context-only states
    (DISABLED, TESTING) on top of the result.

    Pure function of its argument - no config, disk, or ORM access - so it is safe inside a
    `{% for %}` loop (CLAUDE.md, no hidden I/O in per-row loops)."""
    if t is None:
        return 'WAITING'
    if t.status == TEST_STATUS_COMPLETED:
        return 'WARN' if t.error_detail else 'PASS'
    if t.status == TEST_STATUS_CANCELLED:
        return 'CANCELLED'
    return 'FAIL'


# The badge class per label. Mirrors static/js/group-detail.js::statusBadge, the group
# page's rendering of the same five labels (dev/changelog/1212).
TEST_LABEL_BADGES = {
    'PASS': 'b-done',
    'WARN': 'b-warn',
    'FAIL': 'b-fail',
    'CANCELLED': 'b-abort',
    'WAITING': 'b-abort',
}


def _suggested_keep_id(group, lifecycle_by_channel):
    """Which member of a duplicate set to pre-select as the keeper: never one the provider
    has removed (lifecycle 'missing') while a non-removed member exists in the group - a
    channel the provider dropped is never the right default to keep. Within whatever's
    left, one that's already in the TV Guide wins outright; otherwise the highest effective
    health score, tie-broken by oldest id (groups arrive id-ascending from
    duplicate_groups_within)."""
    pool = [ch for ch in group
            if lifecycle_by_channel.get(ch.id, (None, None))[0] != 'missing'] or group
    in_guide = [ch for ch in pool if ch.in_guide]
    candidates = in_guide or pool
    return min(candidates, key=lambda ch: (-effective_score(ch), ch.id)).id


def _serialize_dup_groups(groups, cfg, tests_by_channel=None, disabled_ids=frozenset(),
                           lifecycle_by_channel=None):
    """Serialize duplicate_groups_within() output into JSON-friendly dicts for the
    Remove Duplicates modal.

    tests_by_channel/disabled_ids are optional because only the health-check callers have
    them; without them the modal simply omits the per-row test line and DISABLED badge.

    Lifecycle state (provider-removed / new) is computed once over every channel across
    every group, never per-row, matching lifecycle_states_for_channels' own batching
    contract. A caller that already computed it for the same request (group_detail_rows,
    which also needs it for the row table and the missing-channels notice) can hand it
    over via `lifecycle_by_channel` instead of paying for a second identical query.
    """
    tests_by_channel = tests_by_channel or {}
    if lifecycle_by_channel is None:
        all_channels = [ch for group in groups for ch in group]
        lifecycle_by_channel = lifecycle_states_for_channels(all_channels, cfg)
    return [
        {
            'suggested_keep_id': _suggested_keep_id(group, lifecycle_by_channel),
            'channels': [
                {
                    'channel_id': ch.id,
                    'channel_name': ch.name,
                    'account_name': ch.account.name,
                    'in_guide': ch.in_guide,
                    'category_name': ch.category_name or '',
                    'score': effective_score(ch),
                    'health_score_sample_count': ch.health_score_sample_count,
                    'disabled': ch.id in disabled_ids,
                    # Groups are id-ascending, so index 0 is the longest-standing entry.
                    'is_oldest': ci == 0,
                    'test_status': _test_status_label(tests_by_channel.get(ch.id)),
                    'tested_et': format_local(
                        getattr(tests_by_channel.get(ch.id), 'test_started_at', None),
                        'monthday_time', none_value=None,
                    ),
                    'lifecycle': (lc := lifecycle_by_channel.get(ch.id, (None, None)))[0],
                    'lifecycle_date': lc[1].strftime('%Y-%m-%d') if lc[1] else '',
                }
                for ci, ch in enumerate(group)
            ],
        }
        for group in groups
    ]


def _fmt_audio(t) -> str | None:
    """Format audio metadata as compact string e.g. 'AAC 2ch 48kHz'."""
    if not t or not t.audio_codec:
        return None
    parts = [t.audio_codec.upper()]
    if t.audio_channels:
        parts.append(f'{t.audio_channels}ch')
    if t.audio_sample_rate:
        parts.append(f'{t.audio_sample_rate // 1000}kHz')
    return ' '.join(parts)


# The two lookups live in app/test_lookup.py; these names are what the route modules and
# their tests have always imported.
from ..test_lookup import (ANY_JOB, latest_tests_by_channel as _latest_tests_by_channel,  # noqa: E402,F401
                           recent_tests_by_channel as _recent_tests_by_channel)


def _build_test_dict(t, test_duration_seconds=config_default('channel_testing.test_duration_seconds')):
    """Serialize a ChannelTest to a JSON-safe dict for API responses."""
    if t is None:
        return None
    return {
        'id': t.id,
        'status': t.status,
        'started_et': format_local(t.test_started_at, 'monthday_time', none_value=None),
        # Naive-UTC ISO string so the client can compute test age (the "not tested in 24h"
        # filter). JS appends 'Z' when parsing, matching the rest of this page's timestamps.
        'tested_at': iso_or_none(t.test_started_at),
        'resolution': t.resolution,
        'fps': round(t.fps, 1) if t.fps else None,
        'frame_count': t.frame_count,
        'frame_pct': round(t.frame_pct, 1) if t.frame_pct is not None else None,
        'bitrate_kbps': round(t.bitrate_kbps, 1) if t.bitrate_kbps else None,
        'drop_count': t.drop_count,
        'duration_seconds': round(t.duration_seconds, 0) if t.duration_seconds else None,
        'connect_attempts': t.connect_attempts or 1,
        'screenshot_filename': os.path.basename(t.screenshot_path) if t.screenshot_path else None,
        'screenshot_pruned': bool(t.screenshot_pruned),
        'error_detail': t.error_detail,
        'audio_codec': t.audio_codec,
        'audio_channels': t.audio_channels,
        'audio_sample_rate': t.audio_sample_rate,
        'audio_bitrate_kbps': round(t.audio_bitrate_kbps, 1) if t.audio_bitrate_kbps else None,
        'audio_language': t.audio_language,
        'audio_summary': _fmt_audio(t),
        # Stream quality profile (DESIGN-stream-quality-profile.md) - informational only.
        'video_codec': t.video_codec,
        'pix_fmt': t.pix_fmt,
        'bit_depth': t.bit_depth,
        'chroma_subsampling': t.chroma_subsampling,
        'interlaced': t.interlaced,
        'coded_resolution': t.coded_resolution,
        'is_vfr': t.is_vfr,
        'bits_per_pixel_frame': round(t.bits_per_pixel_frame, 4) if t.bits_per_pixel_frame else None,
        'timeline_gap_count': t.timeline_gap_count,
        'timeline_gap_seconds': round(t.timeline_gap_seconds, 1) if t.timeline_gap_seconds else None,
        'expected_duration_seconds': test_duration_seconds,
    }


def _channel_result_row(ch, t, test_duration_seconds, coverage=None, **extra):
    """Common per-channel row for test-results JSON endpoints; extras are caller-specific keys.
    `coverage` is stream_tests.coverage() for the page's rows, read once above the loop: a
    row whose answer is another copy's test says which copy (`covered`)."""
    row = {
        'covered': (coverage or {}).get(ch.id),
        'channel_id': ch.id,
        # Under the name its lineup gives it, read from the row; the logo below is the
        # lineup's too when it gives one (resolve_logo_url()).
        'channel_name': ch.shown_name,
        'category_name': ch.shown_category,
        'logo_url': resolve_logo_url(ch),
        'account_id': ch.account_id,
        'account_color': ch.account.color,
        'account_name': ch.account.name,
        'last_test': _build_test_dict(t, test_duration_seconds),
        'test_duration_seconds': test_duration_seconds,
        'health_score': ch.health_score,
        'manual_health_adjustment': ch.manual_health_adjustment,
        'health_score_sample_count': ch.health_score_sample_count,
    }
    row.update(extra)
    return row


class JobTests(dict):
    """{job_id: {channel_id: latest ChannelTest}}, with the stream each channel is
    (`stream_keys`, duplicate_streams.stream_keys() over the same channels) so a tally of
    one job's channels counts each provider stream once without asking again per job."""
    stream_keys: dict = {}


def latest_results_by_job(jobs, channel_ids):
    """{job_id: {channel_id: latest finished ChannelTest}} over the channels each check tests,
    whichever check ran each: a result belongs to the channel, so one tested an hour ago by
    another check counts, as on the Health checks page (app/health_checks_view.py) and the
    Channel collections list (dev/changelog/2266). A channel whose Health check is off has none
    here. A fixed number of queries however many checks: a call per check is an N+1
    (tests/test_scaling_pages.py::test_groups_page_with_attached_checks)."""
    from ..duplicate_streams import stream_keys
    from ..test_lookup import latest_finished_tests_by_channel
    out = JobTests()
    if not jobs or not channel_ids:
        return out
    latest = latest_finished_tests_by_channel(channel_ids)
    for job_id, ids in check_owner.run_ids_by_job(jobs).items():
        out[job_id] = {i: latest[i] for i in ids if i in latest}
    out.stream_keys = stream_keys(channel_ids)
    return out


def tally_tests(by_channel, channel_ids, stream_keys):
    """The pass/warn/fail tally of `channel_ids` from an already-fetched {channel_id: test}
    map, for callers that must not re-query (the batched path above). One count per provider
    stream, with `total` the number of streams (stream_tally())."""
    return stream_tally(by_channel, channel_ids, stream_keys)


def stream_tally(by_channel, channel_ids, stream_keys):
    """_tally() over one test per provider stream among `channel_ids`, plus `total`: how
    many streams those channels are. A check tests each stream once and the rows it covered
    read the same test, so a tally per row would count one test once per account
    (DESIGN-provider-streams.md 6.1). Pure."""
    from ..test_lookup import one_per_stream, stream_total
    wanted = set(channel_ids)
    counts = _tally(one_per_stream(by_channel, stream_keys, wanted))
    counts['total'] = stream_total(wanted, stream_keys)
    return counts


def get_job_result_counts(job_id, channel_ids):
    """Pass/warn/fail counts for an on-demand job, one tally per provider stream (latest
    test only - a channel re-tested via Test Again/Resume can have multiple ChannelTest rows
    for the same job), and `total`, how many streams the channels are."""
    from ..duplicate_streams import stream_keys
    return stream_tally(_latest_tests_by_channel(channel_ids, for_job_id=job_id),
                        channel_ids, stream_keys(channel_ids))


def _tally(tests):
    # An unfinished row is the test running RIGHT NOW and is not a result yet. The row is
    # inserted with status=FAILED as a placeholder before ffmpeg spawns and only gets its
    # real status from _finalize_test(), so counting it reported the channel under test as
    # a failure while it was still connecting - the summary bar drew a red segment that
    # turned green seconds later (dev/docs/BUGS.md 2026-08-28 06:14 pm). test_ended_at is the
    # authority for "in progress" the same way it is for scheduler.py's startup sweep, which
    # closes as CANCELLED any row that outlived the process that opened it - so a row cannot
    # sit here excluded forever.
    tests = [t for t in tests if t.test_ended_at is not None]
    # CANCELLED tests are excluded entirely, tested_count included: they produced no result
    # about the channel. Counting them in tested_count would leave pass+warn+fail short of
    # the total and silently under-fill the percentage bars in _macros.html.
    passed = sum(1 for t in tests if t.status == TEST_STATUS_COMPLETED and not t.error_detail)
    warned = sum(1 for t in tests if t.status == TEST_STATUS_COMPLETED and t.error_detail)
    failed = sum(1 for t in tests if t.status == TEST_STATUS_FAILED)
    cancelled = sum(1 for t in tests if t.status == TEST_STATUS_CANCELLED)
    return {'tested_count': len(tests) - cancelled, 'pass_count': passed,
            'warn_count': warned, 'fail_count': failed}


def get_active_run_summary():
    """Summary of the currently active channel-test run, for the Live Dashboard widget.
    Returns None if no run is active. run_kind names which kind: an OnDemandTestJob run
    (the automatic guide run is the TV Guide's own check), a pre-recording health check
    (DESIGN-prerecord-checks.md §3), which belongs to no job at all, or an account's stream
    check (app/stream_check.py). A one-off Test now is shown on its channel page only.
    `live` is a line per account of a run on several (tester_view.live_run())."""
    from ..channel_tester import get_status
    from ..tester_view import live_run
    status = get_status()
    if not status['is_running']:
        return None

    if status['run_kind'] == 'pre_check':
        rec = db.session.get(Recording, status.get('pre_check_recording_id') or 0)
        if rec is None:
            return None
        return {
            'active': True, 'live': live_run(status),
            'kind': 'pre_check',
            'name': f'Pre-check: {rec.name}',
            'detail_url': url_for('recordings.recording_detail', recording_id=rec.id),
            'completed_channels': status['completed_channels'],
            'total_channels': status['total_channels'] or 1,
            'run_started_at': status['run_started_at'],
            'eta_seconds': status['eta_seconds'],
            'tested_count': 0, 'pass_count': 0, 'warn_count': 0, 'fail_count': 0,
        }

    if status['run_kind'] == 'stream_check':
        acct = db.session.get(Account, status.get('stream_check_account_id') or 0)
        if acct is None:
            return None
        return {
            'active': True, 'live': live_run(status),
            'kind': 'stream_check',
            'name': f'Stream check: {acct.name}',
            'detail_url': url_for('accounts.account_detail', account_id=acct.id),
            'completed_channels': status['completed_channels'],
            'total_channels': status['total_channels'] or 1,
            'run_started_at': status['run_started_at'],
            'eta_seconds': status['eta_seconds'],
            'tested_count': 0, 'pass_count': 0, 'warn_count': 0, 'fail_count': 0,
        }

    if status['run_kind'] == 'one_off':
        # Test now on a channel page: the channel page is its surface, not this widget.
        return None

    if status['run_kind'] == 'game_check':
        # A check of a game's channels with no recording (dev/changelog/1806): its surface is the
        # game's channel list on its league page.
        from ..database import SportsEvent
        from ..sports_data import event_game_name
        event = db.session.get(SportsEvent, status.get('game_check_event_id') or 0)
        if event is None:
            return None
        return {
            'active': True, 'live': live_run(status),
            'kind': 'game_check',
            'name': f'Game check: {event_game_name(event)}',
            'detail_url': url_for('sports.league_page', league_id=event.league_id),
            'completed_channels': status['completed_channels'],
            'total_channels': status['total_channels'] or 1,
            'run_started_at': status['run_started_at'],
            'eta_seconds': status['eta_seconds'],
            'tested_count': 0, 'pass_count': 0, 'warn_count': 0, 'fail_count': 0,
        }

    job = db.session.get(OnDemandTestJob, status.get('current_job_id') or 0)
    if job is None:
        return None
    channels, _disabled = job_channel_lists(job)

    return {
        'active': True, 'live': live_run(status),
        'kind': 'guide' if check_owner.kind(job) == check_owner.OWNER_GUIDE else 'on_demand',
        'name': job.name,
        'detail_url': url_for('channels.health_check_detail', job_id=job.id),
        'completed_channels': status['completed_channels'],
        'total_channels': status['total_channels'],
        'run_started_at': status['run_started_at'],
        'eta_seconds': status['eta_seconds'],
        **get_job_result_counts(job.id, [ch.id for ch in channels]),
    }


def _fmt_et(dt_utc):
    return format_local(dt_utc, 'short_datetime', none_value=None)


_RECUR_DAY_LABELS = {
    0: 'Every day', 1: 'Sunday', 2: 'Monday', 3: 'Tuesday',
    4: 'Wednesday', 5: 'Thursday', 6: 'Friday', 7: 'Saturday',
}


def _recur_label(job, ct_cfg=None):
    """Human-readable recurrence description, e.g. 'Every day at 2:00 AM' or (for a
    maintenance-window job) 'Every day in the maintenance window (2:00-6:00 AM)'; None if
    the job isn't recurring.

    ct_cfg (the channel_testing config sub-dict) is only consulted for a window job's
    start/end times - pass the precomputed value from any per-row loop caller (CLAUDE.md
    no-hidden-I/O-in-per-row-loops); single-job callers may omit it and pay one load_config()."""
    if not job.recurring:
        return None
    day = _RECUR_DAY_LABELS.get(job.recur_day, 'Every day')
    if job.recur_use_window:
        if ct_cfg is None:
            ct_cfg = load_config().get('channel_testing', {})
        from ..check_window import window_bounds
        start_t, end_t = window_bounds(ct_cfg)
        window_str = f'{format_clock(start_t.hour, start_t.minute)}-{format_clock(end_t.hour, end_t.minute)}'
        label = f'{day} in the maintenance window ({window_str})'
    else:
        h = job.recur_hour or 0
        mnt = job.recur_minute or 0
        label = f'{day} at {format_clock(h, mnt)}'
    if job.recur_paused:
        label += ' (Paused)'
    return label


def schedule_phrase(job, ct_cfg=None):
    """When `job` will next test anything, as a phrase that ends a sentence ("every day at
    2:00 AM", "once, on Oct 23 at 9:00 PM"), or None when nothing will fire on its own.

    Gated on schedule_is_live(), the one answer to "will this check still run", so no
    sentence built on it can promise a test from a paused or unscheduled check."""
    if job is None or not schedule_is_live(job):
        return None
    if job.recurring:
        label = _recur_label(job, ct_cfg)
        return label[0].lower() + label[1:]
    if job.scheduled_start_time is None:
        return None
    return f'once, on {format_local(job.scheduled_start_time)}'


def guide_check_note(job, ct_cfg=None):
    """The sentence every Add to Guide path says about the automatic TV Guide health check,
    which a channel joins by gaining a guide row. Without it the channel's Testing
    chip changed on its own and the user was never told why (dev/changelog/1271).

    Worded for one channel or many, so the bulk add and the single add share it. None when
    there is no system check to speak of. The caller leaves it out for a channel whose own
    health checks are switched off, which the check skips."""
    if job is None:
        return None
    phrase = schedule_phrase(job, ct_cfg)
    if phrase:
        return (f'Channels in the guide are also tested by "{job.name}", which ChannelBin '
                f'keeps by itself, {phrase}.')
    return (f'Channels in the guide also join "{job.name}", which ChannelBin keeps by '
            'itself, but it has no schedule right now, so nothing tests them on its own.')


# ── Legacy URL redirects ─────────────────────────────────────────────────────

@channel_tests_bp.route('/channel-tests')
def channel_tests():
    """Old URL - moved to the consolidated Channels hub."""
    return redirect(url_for('channels.channels_health_checks'))


@channel_tests_bp.route('/channel-tests/guide')
def guide_channel_tests():
    """Old URL - moved to the consolidated Channels hub."""
    return redirect(url_for('channels.channels_health_checks_guide'))


@channel_tests_bp.route('/api/channel-tests/status')
def channel_tests_status():
    """Live tester-module state - polled by the health-check detail page while a run is
    active (lighter than the per-job /results endpoint)."""
    from ..channel_tester import get_status
    from ..tester_view import with_live
    return jsonify(with_live(get_status()))


@channel_tests_bp.route('/api/channel-tests/active-run')
def channel_tests_active_run():
    """Summary of the currently active run for the Live Dashboard."""
    return jsonify(get_active_run_summary() or {'active': False})


@channel_tests_bp.route('/api/channel-tests/formats')
def channel_measured_formats():
    """The measured format of each requested channel: {id: {resolution, fps}}.

    A channel's format is its latest health test's resolution + fps and nothing else - no
    test, no format, never a guess, the same rule app/channel_groups.py applies. A channel
    with no measurement is simply absent from the map, which is what lets a caller tell
    "unknown" from "proven different"; those are not the same claim, and only the second
    one is ever filtered on (DESIGN-channel-groups-model.md 5).

    Exists for the group-create flow, whose picked-channel list names each channel's
    format and whose one true warning has to bucket the selection against a group's stored
    lock before anything is written (dev/changelog/831). The channel search's own row
    payload deliberately carries neither field, and widening it for one modal would put
    two joins on every row of a 136,130-channel search.
    """
    raw = (request.args.get('channel_ids') or '').split(',')
    ids = []
    for part in raw:
        part = part.strip()
        if part.isdecimal() and whole_number_or_none(part) is not None:
            ids.append(int(part))
    # The id list arrives from the client, so it is bounded here the same way the delete
    # scopes are - this is one modal's selection, not a sweep.
    if len(ids) > 5000:
        return jsonify({'error': 'Too many channels requested'}), 400
    formats = {}
    for cid, t in _latest_tests_by_channel(ids).items():
        if t.resolution:
            formats[str(cid)] = {'resolution': t.resolution, 'fps': t.fps}
    return jsonify({'success': True, 'formats': formats})


@channel_tests_bp.route('/api/channel-tests/estimate', methods=['POST'])
def channel_tests_estimate():
    """How long one run over `channel_ids` takes with each health check profile, for the
    new-check dialog: `profiles` is [{id, seconds, accounts}], id null for no profile, and `off`
    is how many of the channels a run leaves out because their health checks are off. The ids
    come in the body because a selection can be too long for an address. Changes nothing."""
    from ..channel_tester import resolve_health_check_settings
    from ..check_length import accounts_by_stream, run_length
    from ..db_utils import chunked

    raw = (request.get_json(silent=True) or {}).get('channel_ids')
    ids = [whole_number_or_none(i) for i in raw] if isinstance(raw, list) else []
    if not ids or None in ids:
        return jsonify({'error': 'channel_ids must be a list of channel ids'}), 400
    ct_cfg = load_config().get('channel_testing', {})
    off = set()
    for chunk in chunked(ids, 900):
        off.update(i for (i,) in db.session.query(Channel.id).filter(
            Channel.id.in_(chunk), Channel.test_enabled.is_(False)))
    (streams,), seats = accounts_by_stream([[i for i in ids if i not in off]])
    out = []
    for profile in [None] + HealthCheckProfile.query.order_by(HealthCheckProfile.id).all():
        s = resolve_health_check_settings(ct_cfg, profile)
        length = run_length(streams, s['test_duration_seconds'], s['wait_between_channels_seconds'], seats)
        out.append({'id': profile.id if profile else None, 'seconds': length.seconds,
                    'accounts': length.accounts})
    return jsonify({'success': True, 'off': len(off), 'profiles': out})


@channel_tests_bp.route('/api/channel-tests/window-plan')
def channel_tests_window_plan():
    """The maintenance window's capacity payload (app/check_window.py::window_plan) plus
    its bounds - feeds both the create/edit check modal's over-capacity warning and the
    settings page's "is my window big enough" line, so the capacity math has one home."""
    from ..check_window import window_bounds, window_plan
    from ..tz_utils import format_clock

    ct_cfg = load_config().get('channel_testing', {})
    start_t, end_t = window_bounds(ct_cfg)
    plan = window_plan(ct_cfg)
    return jsonify({
        'success': True,
        'start': f'{start_t.hour:02d}:{start_t.minute:02d}',
        'end': f'{end_t.hour:02d}:{end_t.minute:02d}',
        'start_label': format_clock(start_t.hour, start_t.minute),
        'end_label': format_clock(end_t.hour, end_t.minute),
        **plan,
    })


@channel_tests_bp.route('/channel-tests/screenshots/<path:filename>')
def serve_screenshot(filename):
    from ..storage_dirs import SCREENSHOTS, image_dir
    return send_from_directory(image_dir(load_config(), SCREENSHOTS), filename)


def job_channel_lists(job):
    """(ordered channel list, disabled-id set) for a job's display/run bookkeeping: its
    group's membership, what the guide shows right now for the TV Guide's own check, or what
    its channel collection holds, as check_owner.target_lists()
    answers. A job with no owner lists empty."""
    return check_owner.target_lists(job)


def _editable_job_group_or_error(job):
    """(group, None) when a job's channel list may be edited through the job routes,
    else (None, (json, status)). Only a group's may: the TV Guide's and a channel collection's are
    worked out rather than stored, so there is no row here to edit."""
    owner = check_owner.kind(job)
    if owner == check_owner.OWNER_GUIDE:
        return None, (jsonify({'error': 'The TV Guide health check tests whatever is in the guide - manage channels from the guide instead'}), 400)
    if owner == check_owner.OWNER_COLLECTION:
        return None, (jsonify({'error': 'This check tests the channels its channel collection holds. Add '
                                        'channels, or leave one out, on the collection\'s page'}), 400)
    if owner == check_owner.OWNER_NONE:
        return None, (jsonify({'error': 'This check has no attached merged channel'}), 409)
    if owner != check_owner.OWNER_GROUP:
        raise ValueError(f'unknown check owner {owner!r}')
    return job.group, None


# ── On-demand job routes ──────────────────────────────────────────────────────

def _run_preflight(data):
    """(force, None) when a run may go ahead as far as recordings go, else (None, (json, status)).

    The recording half of "may this run start": the run would land on top of an imminent
    recording. Each route still owns its own status precondition, because those genuinely
    differ - resume needs CANCELLED, test-selected needs a subset, start takes anything idle.
    Whether the tester is free is not asked here: _start_or_wait() claims it, deciding and
    taking it under one lock (dev/changelog/1900).

    `force` is the caller's explicit override of the recording conflict. Same warn-then-let-
    the-user-decide shape as manual sync (DESIGN-concurrency.md 5.4/5.5) - the user is present,
    so they decide, but never silently.

    Written once because the four hand-written copies this replaces had already begun to
    drift in the order of their checks, which is how the next divergence slips in unseen
    (dev/changelog/1076)."""
    from ..channel_tester import imminent_recording_conflict

    force = bool(data.get('force'))
    if not force:
        conflict = imminent_recording_conflict()
        if conflict:
            return None, (jsonify({'error': f'Health check not started: {conflict}',
                                   'conflicts': [conflict]}), 409)
    return force, None


def busy_refusal(running_words, why: str = None):
    """The 409 a run route answers when the tester is busy and the person did not ask to wait:
    `can_wait` tells the page to offer "Wait and run it after" (util.js offerCheckWait()), which
    sends the request again with `wait: true`; `error` is the sentence it opens with. `why`
    replaces it when the tester is not held yet but wanted soon (a game check's own refusal).
    One spelling for every run route, a game's included."""
    return jsonify({
        'error': why or f'{running_words} is using the tester, which runs one check at a time.',
        'can_wait': True,
        'running': running_words,
    }), 409


def waiting_answer(running_words, entry_id: int):
    """The answer to a run that went into the line (app/check_line.py)."""
    from ..fmt_utils import lower_first
    if running_words:
        when = f'when {lower_first(running_words)} finishes'
    else:
        when = 'in a moment'
    return jsonify({'success': True, 'waiting': True, 'entry_id': entry_id,
                    'message': f'Waiting to run. It starts by itself {when}.'})


def _parse_schedule(data):
    """(fields, None) for a validated schedule request, else (None, (json, status)).

    `fields` is a dict of exactly what the caller stores: recurring, use_window, recur_day,
    recur_hour, recur_minute, scheduled_start_time. The non-applicable half of each shape is
    None, so a caller may write all six without re-deciding which mode it is in.

    One copy rather than two, because create and reschedule validate the same two shapes and
    a rule enforced on only one of them is a rule the other path walks around."""
    recurring = bool(data.get('recurring'))
    use_window = bool(data.get('use_window'))
    recur_day = recur_hour = recur_minute = None
    scheduled_start_time = None

    if recurring:
        try:
            recur_day = whole_number(data.get('recur_day'))
            if recur_day not in range(0, 8):
                raise ValueError
            if not use_window:
                recur_hour, recur_minute = parse_hhmm(data.get('recur_time'))
        except (ValueError, TypeError):
            return None, (jsonify({'error': 'Invalid recurring schedule - pick a test day and time'}), 400)
    else:
        scheduled_time_str = data.get('scheduled_time')
        if not scheduled_time_str:
            return None, (jsonify({'error': 'scheduled_time is required'}), 400)
        try:
            # The instant beside the wall text: a time a DST change repeats cannot say which
            # pass it means (util.js::wallTimeField, dev/changelog/1477).
            scheduled_start_time = parse_form_time(
                scheduled_time_str, str(data.get('scheduled_time_utc') or ''))
        except ValueError:
            return None, (jsonify({'error': 'Invalid scheduled_time format'}), 400)
        if scheduled_start_time <= datetime.utcnow():
            return None, (jsonify({'error': 'Scheduled time must be in the future'}), 400)

    return {
        'recurring': recurring,
        'use_window': use_window,
        'recur_day': recur_day,
        'recur_hour': recur_hour,
        'recur_minute': recur_minute,
        'scheduled_start_time': scheduled_start_time,
    }, None


def apply_job_schedule(job, sched, prior_status):
    """Put `sched` (a _parse_schedule() dict) on `job` and register it with the scheduler.
    Returns (aps_job_id, next_run).

    Three steps, two commits, in this order and no other: the recurrence fields are
    committed BEFORE schedule_on_demand_job() so the jobstore never registers a job whose
    recurrence the database does not durably have yet, and the status is committed AFTER
    it, recording where the scheduler actually put the run. Each commit is its own
    retry_on_locked unit and the scheduler call sits between them, per CLAUDE.md's
    non-idempotent-side-effect rule. Create, reschedule and clone all schedule through
    this one function (dev/changelog/1077).

    `prior_status` is what Remove schedule restores; it is left alone when the job was already
    SCHEDULED (an edit of an existing schedule)."""
    from ..scheduler import schedule_on_demand_job
    recurring = sched['recurring']
    use_window = sched['use_window']

    @retry_on_locked()
    def _set_recurrence_and_commit():
        job.recurring = recurring
        job.recur_day = sched['recur_day'] if recurring else None
        job.recur_use_window = use_window if recurring else False
        # A toggle into window mode leaves recur_hour/recur_minute exactly as they were -
        # they are not meaningful while use_window is set, but restoring exact-time mode
        # later should bring back the last time the user actually picked, not 00:00.
        if recurring and not use_window:
            job.recur_hour = sched['recur_hour']
            job.recur_minute = sched['recur_minute']
        elif not recurring:
            job.recur_hour = None
            job.recur_minute = None
        job.recur_paused = False
        if not recurring:
            job.scheduled_start_time = sched['scheduled_start_time']
        if prior_status != OD_JOB_STATUS_SCHEDULED:
            job.status_before_schedule = prior_status
        # In this unit rather than the status one below: the recurrence fields are the
        # schedule the user edited, while the second commit only records where the
        # scheduler put it (dev/changelog/1047).
        check_owner.touch(job)
        db.session.commit()

    _set_recurrence_and_commit()
    aps_job_id, next_run = schedule_on_demand_job(job)

    @retry_on_locked()
    def _mark_scheduled_and_commit():
        job.status = OD_JOB_STATUS_SCHEDULED
        job.scheduled_start_time = next_run
        job.scheduler_job_id = aps_job_id
        db.session.commit()

    _mark_scheduled_and_commit()
    return aps_job_id, next_run


def _start_job_run(job_id, subset=None, force=False, keep_schedule=True, asked_for=None):
    """Start a run of an on-demand job whose tester the caller already claimed
    (channel_tester.claim_for_job()): drop a one-off schedule unless kept, mark it RUNNING and
    spawn its background test thread with the claim handed over. Anything that raises before
    the thread owns the claim gives the tester back, so a failed start never leaves it held.
    subset is the channel_id_subset passed through to run_on_demand_test_job (resume and
    test-selected only)."""
    from ..channel_tester import _end_run, run_on_demand_test_job
    from ..scheduler import cancel_on_demand_job_schedule

    @retry_on_locked()
    def _mark_running_and_commit():
        j = db.session.get(OnDemandTestJob, job_id)
        # Recurring jobs keep their CronTrigger - running now is an extra ad hoc run, the
        # regular cadence is untouched. A one-off job's schedule goes too unless the caller
        # kept it ("Run and keep it"): job.scheduler_job_id is then left pointing at the
        # still-registered DateTrigger, and run_on_demand_test_job()'s finally block reverts
        # back to SCHEDULED once this run finishes instead of going terminal. A COMPLETED or
        # CANCELLED job has no live trigger, so this only clears a stale deferred retry.
        if not j.recurring and not keep_schedule:
            cancel_on_demand_job_schedule(j)
        j.status = OD_JOB_STATUS_RUNNING
        j.completed_at = None
        db.session.commit()

    try:
        _mark_running_and_commit()
        app = current_app._get_current_object()
        threading.Thread(
            target=run_on_demand_test_job,
            args=(app, job_id),
            kwargs={'channel_id_subset': subset, 'force': force, 'claimed': True, 'asked_for': asked_for},
            daemon=True,
            name=f'od-test-job-{job_id}',
        ).start()
    except BaseException:
        _end_run()
        raise


def _start_or_wait(job_id, data, subset=None, force=False, keep_schedule=True, extra=None,
                   asked_for=None):
    """The shared tail of every run route once its own preconditions passed: take the tester and
    start the run, or - when something else holds it - answer busy_refusal(), or with
    `wait: true` in the body put the run in line (app/check_line.py) to start by itself when the
    tester is free. A wait request that finds the tester free simply starts."""
    from .. import check_line
    from ..channel_tester import claim_for_job, describe_running

    running = claim_for_job(job_id)
    if running is not None:
        words = describe_running(running)
        if not data.get('wait'):
            return busy_refusal(words)
        entry_id = check_line.add_job(job_id, subset, keep_schedule=keep_schedule, asked_for=asked_for)
        return waiting_answer(words, entry_id)
    _start_job_run(job_id, subset=subset, force=force, keep_schedule=keep_schedule, asked_for=asked_for)
    return jsonify({'success': True, 'job_id': job_id, **(extra or {})})


@channel_tests_bp.route('/api/check-line/<int:entry_id>/cancel', methods=['POST'])
def cancel_check_line_entry(entry_id):
    """Take a waiting health check out of the line (app/check_line.py). 404 when it is not
    waiting any more: it started, or was cancelled already."""
    from .. import check_line
    if not check_line.cancel(entry_id):
        return jsonify({'error': 'That run is not waiting any more: it has started, or was cancelled '
                                 'already.'}), 404
    return jsonify({'success': True})


@channel_tests_bp.route('/api/channel-tests/on-demand', methods=['POST'])
def create_on_demand_job():
    """Make a merged channel or a channel collection with its health check, and optionally
    start or schedule the check.

    Two request shapes, and only two (dev/changelog/1077):
      - `group_name` + `channel_ids`: the create flow's own screen, minting a real user
        group named by the user. The check is the group's, named `<group> - health check`.
      - `name` + `channel_ids` with no group name: "Test this channel" on a channel's own page
        and in the search, which makes a channel collection called that. A merged channel
        is copies of one channel that record as one, and a channel somebody only wants
        tested is not that (dev/changelog/2280).
    A health check is a schedule its owner carries, so there is no shape that creates a
    check on its own or attaches a second one to an existing group - every group already
    has its one, and a request that asks for another (`attach_group_id`) is told where to
    find it rather than silently given a duplicate."""
    from ..channel_tester import running_words

    data = request.get_json(force=True, silent=True) or {}
    name = (data.get('name') or '').strip()
    group_name = (data.get('group_name') or '').strip()
    channel_ids = data.get('channel_ids') or []
    action = data.get('action', 'start')   # 'start' | 'schedule' | 'queue'
    profile_id_raw = data.get('profile_id')
    profile_id = whole_number_or_none(profile_id_raw) if profile_id_raw not in (None, '') else None
    if profile_id is None and profile_id_raw not in (None, ''):
        return jsonify({'error': 'profile_id must be a health check profile id'}), 400
    if profile_id is not None and db.session.get(HealthCheckProfile, profile_id) is None:
        profile_id = None

    if data.get('attach_group_id') is not None:
        attach_group = db.session.get(ChannelGroup, data.get('attach_group_id'))
        if attach_group is None:
            return jsonify({'error': 'Merged channel not found'}), 404
        return jsonify({
            'error': (f'"{attach_group.name}" already carries its health check - every '
                      'merged channel has exactly one. Schedule or run it from its own page, and '
                      'add channels to it to have them tested.'),
            'detail_url': url_for('channel_groups.group_detail', group_id=attach_group.id),
        }), 409

    if not channel_ids:
        return jsonify({'error': 'At least one channel is required'}), 400

    # Deduplicate while preserving order
    seen = set()
    unique_ids = []
    for cid in channel_ids:
        if cid not in seen:
            seen.add(cid)
            unique_ids.append(cid)
    duplicate_count = len(channel_ids) - len(unique_ids)

    # Validate all channel IDs exist
    valid_channels = Channel.query.filter(Channel.id.in_(unique_ids)).all()
    valid_ids = {ch.id for ch in valid_channels}
    unique_ids = [cid for cid in unique_ids if cid in valid_ids]
    if not unique_ids:
        return jsonify({'error': 'None of the specified channels exist'}), 400

    if not group_name and not name:
        return jsonify({'error': 'A name is required'}), 400

    # The group this request is about to mint is a real user group, named by the user on
    # the create flow's own screen, so a collision is refused here the same way
    # POST /api/channel-groups refuses one - not silently allowed to make a second group
    # with a name that already means something else.
    if group_name and group_name_conflict(group_name):
        return jsonify({'error': name_taken_text(group_name)}), 409

    # Deliberately not _run_preflight(): this request is creating the check as well as
    # running it, so a recording conflict must not leave a half-made object behind. A busy
    # tester is refused before anything is written unless the person asked to wait; the claim
    # after the write is the authority, and one lost there waits rather than failing a create
    # that already happened (dev/changelog/1900).
    if action == 'start' and not data.get('wait'):
        busy = running_words()
        if busy:
            return busy_refusal(busy)

    sched = None
    if action == 'schedule':
        sched, err = _parse_schedule(data)
        if err:
            return err

    if not group_name:
        return _create_collection_and_check(name, unique_ids, profile_id, action, sched, duplicate_count)

    # Each step below is its own retry unit rather than the whole function, so a
    # retried commit can never re-run the adds and create a duplicate row.
    @retry_on_locked()
    def _create_group_and_commit():
        # One commit for group + membership + check: a locked-retry rolls all three back
        # together. The one builder every group-with-members goes through, so a group
        # minted here is the same object POST /api/channel-groups mints - CHANNEL_GROUPED
        # events on each member, the hiding recompute and the check included
        # (dev/changelog/831, 1077).
        g = build_group_with_members(group_name, unique_ids, profile_id=profile_id)
        db.session.commit()
        return g.id

    group = db.session.get(ChannelGroup, _create_group_and_commit())
    job = group.check
    # Same follow-up POST /api/channel-groups runs after its own create, as its own unit
    # rather than a second commit inside the closure above.
    evaluate_and_reconcile_group(group)

    waiting = _start_or_schedule(job, action, sched)
    return jsonify({
        **_created_answer(job, duplicate_count, waiting),
        # The group this request minted. The create flow's closing toast links at it, and
        # the id is only knowable here - the same request made it.
        'group_id': group.id,
        'group_name': group.name,
        'detail_url': url_for('channel_groups.group_detail', group_id=group.id),
        # Its channels: two rows of one stream are one.
        'channel_count': len(group.memberships),
    })


def _start_or_schedule(job, action, sched):
    """What the create dialog's When to run asked of a check just made: run it now, or in line
    when the tester is busy, put `sched` on it, or neither ('queue'). Returns the answer of a
    run that waits, None otherwise."""
    if action == 'start':
        # Every channel on it was picked just now, so none is skipped for being checked lately.
        answer = _start_or_wait(job.id, {'wait': True}, asked_for=check_owner.run_ids(job)).get_json()
        return answer if answer.get('waiting') else None
    if action == 'schedule':
        apply_job_schedule(job, sched, OD_JOB_STATUS_QUEUED)
    return None


def _created_answer(job, duplicate_count, waiting) -> dict:
    """The part of a create's answer that is about the check itself."""
    return {
        'success': True,
        'job_id': job.id,
        'name': job.name,
        'status': job.status,
        'duplicate_count': duplicate_count,
        'scheduled_start_time_et': _fmt_et(job.scheduled_start_time) if job.scheduled_start_time else None,
        'recurring': job.recurring,
        'recur_description': _recur_label(job),
        # Run now with the tester busy: the check is in line (app/check_line.py), and the
        # toast says so rather than "is running now".
        'waiting': bool(waiting),
        'waiting_message': waiting['message'] if waiting else None,
    }


def _create_collection_and_check(name, channel_ids, profile_id, action, sched, duplicate_count):
    """The "Test this channel" half of create_on_demand_job(): a channel collection called
    `name` holding `channel_ids`, its check on `profile_id`, started or scheduled as asked."""
    from .. import channel_collections as cc
    # A collection holds provider channels, which a row gets from the sync that stored it.
    if not any(pc for (pc,) in db.session.query(Channel.provider_channel_id).filter(Channel.id.in_(channel_ids))):
        return jsonify({'error': 'ChannelBin has not finished adding this channel. Sync its account, then '
                                 'try again.'}), 409
    try:
        made = cc.make_collection(name, channel_ids=channel_ids, profile_id=profile_id, daily=False)
    except cc.Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    job = db.session.get(OnDemandTestJob, made['job_id'])
    refresh = made['refresh']
    if action == 'start' and refresh.get('queued'):
        # Its channels join at a refresh, which yields to a sync: a run now would find none.
        waiting = {'message': f'Its channels join once {refresh["waiting_for"]} is done, so nothing ran yet. '
                              'Run it from its page then.'}
    else:
        waiting = _start_or_schedule(job, action, sched)
    return jsonify({
        **_created_answer(job, duplicate_count, waiting),
        'collection_id': made['id'],
        'collection_name': made['name'],
        'detail_url': url_for('channel_collections.collection_page', collection_id=made['id']),
        'channel_count': made['added']['added'],
    })


@channel_tests_bp.route('/api/channel-tests/on-demand', methods=['GET'])
def list_on_demand_jobs():
    """List all health-check jobs with summary stats - the pinned system row first,
    then custom jobs newest-first."""
    jobs = OnDemandTestJob.query.order_by(
        OnDemandTestJob.is_system.desc(), OnDemandTestJob.created_at.desc()
    ).all()
    ct_cfg = load_config().get('channel_testing', {})
    result = []
    for job in jobs:
        channels, _disabled = job_channel_lists(job)
        channel_ids = [ch.id for ch in channels]
        counts = get_job_result_counts(job.id, channel_ids)

        result.append({
            'id': job.id,
            'name': job.name,
            'is_system': job.is_system,
            'status': job.status,
            'created_et': _fmt_et(job.created_at),
            'completed_et': _fmt_et(job.completed_at),
            'scheduled_et': _fmt_et(job.scheduled_start_time),
            'channel_count': len(channel_ids),
            'recurring': job.recurring,
            'recur_paused': job.recur_paused,
            'recur_description': _recur_label(job, ct_cfg),
            **counts,
        })
    return jsonify({'jobs': result})


@channel_tests_bp.route('/channel-tests/on-demand/<int:job_id>')
def on_demand_job_detail(job_id):
    """Old URL - moved to the consolidated Channels hub."""
    return redirect(url_for('channels.health_check_detail', job_id=job_id))


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/results')
def on_demand_job_results(job_id):
    """Per-channel results for an on-demand job (for live refresh)."""
    from ..channel_tester import get_status, resolve_health_check_settings

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404

    cfg = load_config()
    test_duration_seconds = resolve_health_check_settings(cfg.get('channel_testing', {}), job.profile)['test_duration_seconds']

    channels, disabled_ids = job_channel_lists(job)
    channel_ids = [ch.id for ch in channels]
    tests_by_channel = _latest_tests_by_channel(channel_ids, for_job_id=job_id)
    dup_groups = _serialize_dup_groups(duplicate_groups_within(channels), cfg,
                                       tests_by_channel, set(disabled_ids))

    from ..stream_tests import coverage
    covered = coverage(channels, tests_by_channel, for_job_id=job_id)
    rows = []
    for ch in channels:
        t = tests_by_channel.get(ch.id)
        rows.append(_channel_result_row(ch, t, test_duration_seconds, covered,
                                        in_guide=ch.in_guide, disabled=ch.id in disabled_ids))

    from ..tester_view import with_live
    tester_status = with_live(get_status())
    return jsonify({
        'results': rows,
        'dup_groups': dup_groups,
        'job_status': job.status,
        'is_this_job_running': tester_status['is_running'] and tester_status['current_job_id'] == job_id,
        'tester_status': tester_status,
    })


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/start', methods=['POST'])
def start_on_demand_job(job_id):
    """Run a health check now, from any status that is not already running.

    The one run route: "Test now" means the same thing on a check that has never run, one
    that is waiting on a schedule, and one that finished or was cancelled - re-test the whole
    channel list. There used to be a second route (`/restart`) accepting only COMPLETED and
    CANCELLED while this one accepted only QUEUED and SCHEDULED, which between them named
    four of the five statuses and left a recurring SCHEDULED check able to reach neither
    (dev/changelog/1076, dev/docs/BUGS.md 2026-09-21).

    Prior ChannelTest rows are kept - a re-test adds a row rather than replacing one, and the
    detail views resolve "current" through _latest_tests_by_channel(), so per-channel history
    on Channel Detail survives every run. With the tester busy it answers busy_refusal(), or with
    `wait: true` puts the run in line (app/check_line.py).
    """
    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status not in OD_JOB_IDLE_STATUSES:
        return jsonify({'error': f'Job is {job.status} and cannot be started'}), 409

    data = request.get_json(silent=True) or {}
    force, err = _run_preflight(data)
    if err:
        return err
    # The schedule is dropped or kept by _start_job_run(), once the tester is this run's, or
    # when the run leaves the line: a run that waits keeps it until it starts.
    return _start_or_wait(job_id, data, force=force,
                          keep_schedule=bool(data.get('keep_schedule', False)))


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/reschedule', methods=['POST'])
def reschedule_on_demand_job(job_id):
    """Set or update scheduled_start_time on a job - from QUEUED/COMPLETED/CANCELLED (first
    schedule, or re-scheduling a job that already ran) or SCHEDULED (editing an existing
    schedule, including flipping recurring on/off)."""
    from ..scheduler import cancel_on_demand_job_schedule

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status not in OD_JOB_IDLE_STATUSES:
        return jsonify({'error': f'Job is {job.status} and cannot be rescheduled'}), 409
    prior_status = job.status

    data = request.get_json(silent=True) or {}
    sched, err = _parse_schedule(data)
    if err:
        return err

    cancel_on_demand_job_schedule(job)
    _aps_job_id, next_run = apply_job_schedule(job, sched, prior_status)

    return jsonify({
        'job_id': job_id,
        'status': job.status,
        'scheduled_et': _fmt_et(next_run),
        'recurring': job.recurring,
        'recur_description': _recur_label(job),
    })


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/profile', methods=['POST'])
@retry_on_locked()
def update_on_demand_job_profile(job_id):
    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    raw = (request.get_json(silent=True) or {}).get('profile_id')
    profile_id = whole_number_or_none(raw) if raw not in (None, '') else None
    if profile_id is None and raw not in (None, ''):
        return jsonify({'error': 'profile_id must be a health check profile id'}), 400
    if profile_id is not None and db.session.get(HealthCheckProfile, profile_id) is None:
        return jsonify({'error': 'Profile not found'}), 404
    job.profile_id = profile_id
    # The profile is a health check setting that happens to be stored on the job row, so
    # nothing would otherwise move the group's "Updated" date (dev/changelog/1047).
    check_owner.touch(job)
    db.session.commit()
    return jsonify({'success': True, 'profile_id': job.profile_id})


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/unschedule', methods=['POST'])
@retry_on_locked()
def unschedule_on_demand_job(job_id):
    """Remove a job's schedule (one-off or recurring) entirely, reverting it to whatever
    status it was in before it was scheduled. Does not touch existing test results.

    The system TV Guide check is unscheduled by exactly this route, like any other check
    (dev/changelog/1068). Its row still cannot be deleted and its channel list is still
    computed from the guide - only the schedule goes, and nothing re-arms it: the startup
    sweep in scheduler.py only re-registers jobs already in SCHEDULED, and
    check_window.due_jobs() only dispatches those. What that costs is disclosed where the
    coverage is claimed, so a group is never told an unscheduled check is watching it."""
    from ..scheduler import cancel_on_demand_job_schedule

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status != OD_JOB_STATUS_SCHEDULED:
        return jsonify({'error': f'Job is {job.status}, not SCHEDULED'}), 409

    cancel_on_demand_job_schedule(job)
    job.status = job.status_before_schedule or OD_JOB_STATUS_QUEUED
    job.status_before_schedule = None
    job.recurring = False
    job.recur_day = None
    job.recur_hour = None
    job.recur_minute = None
    job.recur_paused = False
    job.recur_use_window = False
    job.window_skip_until = None
    job.scheduled_start_time = None
    check_owner.touch(job)  # a schedule setting, stored on the job row
    db.session.commit()
    return jsonify({'success': True, 'job_id': job_id, 'status': job.status})


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/pause-schedule', methods=['POST'])
@retry_on_locked()
def pause_on_demand_schedule(job_id):
    """Pause a recurring job's schedule - keeps the recurrence settings intact but removes
    the active APScheduler job so it won't fire automatically until resumed."""
    from ..scheduler import cancel_on_demand_job_schedule

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status != OD_JOB_STATUS_SCHEDULED or not job.recurring:
        return jsonify({'error': 'Only a recurring, scheduled job can be paused'}), 409
    if job.recur_paused:
        return jsonify({'error': 'Job schedule is already paused'}), 409

    cancel_on_demand_job_schedule(job)
    job.recur_paused = True
    check_owner.touch(job)  # a schedule setting, stored on the job row
    db.session.commit()
    return jsonify({'success': True, 'job_id': job_id, 'recur_paused': True, 'recur_description': _recur_label(job)})


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/resume-schedule', methods=['POST'])
def resume_on_demand_schedule(job_id):
    """Re-enable a paused recurring job's schedule."""
    from ..scheduler import schedule_on_demand_job

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status != OD_JOB_STATUS_SCHEDULED or not job.recurring or not job.recur_paused:
        return jsonify({'error': 'Job schedule is not paused'}), 409

    aps_job_id, next_run = schedule_on_demand_job(job)

    @retry_on_locked()
    def _mark_resumed_and_commit():
        job.recur_paused = False
        job.scheduler_job_id = aps_job_id
        job.scheduled_start_time = next_run
        check_owner.touch(job)  # a schedule setting, stored on the job row
        db.session.commit()

    _mark_resumed_and_commit()
    return jsonify({
        'job_id': job_id,
        'recur_paused': False,
        'scheduled_et': _fmt_et(next_run),
        'recur_description': _recur_label(job),
    })


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/skip-next', methods=['POST'])
def skip_next_on_demand_job(job_id):
    """Skip a recurring job's next scheduled occurrence, advancing to the one after it -
    the skipped run never fires. Reuses the generic APScheduler skip_next_run() helper (also
    used by the /jobs page's other recurring jobs) and mirrors its result into
    scheduled_start_time, since that DB column (not a live scheduler lookup) is what every
    on-demand-job view displays."""
    from ..scheduler import skip_next_run

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if (job.status != OD_JOB_STATUS_SCHEDULED or not job.recurring or job.recur_paused
            or not (job.recur_use_window or job.scheduler_job_id)):
        return jsonify({'error': 'Only an active recurring schedule can skip its next run'}), 409

    if job.recur_use_window:
        # A window job has no APScheduler job to modify - window_skip_until is what
        # due_jobs() (app/check_window.py) checks instead. scheduled_start_time is always
        # exactly an occurrence start (written by next_occurrence_start), so
        # occurrence_containing resolves that occurrence's end correctly, including the
        # midnight-crossing case.
        from ..check_window import occurrence_containing, next_occurrence_start

        ct_cfg = load_config().get('channel_testing', {})
        occ = occurrence_containing(ct_cfg, job.scheduled_start_time)
        if occ is None:
            return jsonify({'error': 'Could not determine the next run'}), 500
        _occurrence_start, occurrence_end = occ
        new_next_utc = next_occurrence_start(ct_cfg, job, occurrence_end)

        @retry_on_locked()
        def _commit_window():
            job.window_skip_until = occurrence_end
            job.scheduled_start_time = new_next_utc
            db.session.commit()

        _commit_window()
        return jsonify({'success': True, 'job_id': job_id, 'scheduled_et': _fmt_et(new_next_utc)})

    new_next = skip_next_run(job.scheduler_job_id)
    if new_next is None:
        return jsonify({'error': 'Could not determine the next run'}), 500
    new_next_utc = to_naive_utc(new_next)

    @retry_on_locked()
    def _commit():
        job.scheduled_start_time = new_next_utc
        db.session.commit()

    _commit()
    return jsonify({'success': True, 'job_id': job_id, 'scheduled_et': _fmt_et(new_next_utc)})


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/force-cancel', methods=['POST'])
@retry_on_locked()
def force_cancel_on_demand_job(job_id):
    """Recover a RUNNING job when the background thread has died unexpectedly - reverts a
    recurring job back to SCHEDULED (its cadence keeps going), or CANCELLED otherwise (unless
    it was a "Run Now, keep schedule" one-off job, which also reverts to SCHEDULED)."""
    from ..channel_tester import get_status
    from ..scheduler import finalize_on_demand_job_status

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status != OD_JOB_STATUS_RUNNING:
        return jsonify({'error': f'Job is {job.status}, not RUNNING'}), 400

    status = get_status()
    if status['is_running'] and status['current_job_id'] == job_id:
        return jsonify({'error': 'Job is actively running - use Stop instead'}), 409

    # completed=False: the background thread died mid-run, so this was never a genuine
    # finish - the only terminal outcome here is CANCELLED (never COMPLETED).
    finalize_on_demand_job_status(job, False)
    db.session.commit()
    return jsonify({'success': True, 'job_id': job_id, 'status': job.status})


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/stop', methods=['POST'])
def stop_on_demand_job(job_id):
    """Request cancellation of a running on-demand job."""
    from ..channel_tester import request_stop, get_status

    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404

    status = get_status()
    if not (status['is_running'] and status['current_job_id'] == job_id):
        return jsonify({'error': 'This job is not currently running'}), 409

    request_stop()
    from ..restart_resume import forget
    forget(job_id)
    return jsonify({'success': True})


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/resume', methods=['POST'])
def resume_on_demand_job(job_id):
    """Resume a CANCELLED job, re-testing only channels that didn't complete."""
    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status != OD_JOB_STATUS_CANCELLED:
        return jsonify({'error': f'Job is {job.status} - only CANCELLED jobs can be resumed'}), 400

    data = request.get_json(silent=True) or {}
    force, err = _run_preflight(data)
    if err:
        return err

    channels, disabled_ids = job_channel_lists(job)
    all_ids = [ch.id for ch in channels]
    # COMPLETED only: both FAILED and CANCELLED are re-tested on resume. A CANCELLED test
    # was aborted before it measured anything (recording took the slot, or the run was
    # stopped), so it is exactly the case resume exists to pick back up.
    #
    # The LATEST test per channel for this job, not any-completed-across-all-history: restart
    # deliberately keeps prior rows, so a history-wide set meant that once a job had completed
    # once, every later cancelled re-run resumed to an empty subset and the route answered
    # "All channels are already completed" for a run that had barely started.
    latest = _latest_tests_by_channel(all_ids, for_job_id=job_id)
    completed_ids = {cid for cid, t in latest.items() if t.status == TEST_STATUS_COMPLETED}
    subset = [cid for cid in all_ids if cid not in completed_ids and cid not in disabled_ids]

    if not subset:
        return jsonify({'error': 'All channels are already completed'}), 400
    # A resume finishes the run its profile started, so of the channels this check has no result
    # for it leaves out what that run would. One it tried and could not finish is owed another
    # try, however recent the failure.
    from .. import check_skip
    from ..channel_tester import job_skip, skip_note
    skip = job_skip(job, load_config().get('channel_testing', {}))
    gone = check_skip.skipped_ids([cid for cid in subset if cid not in latest], skip, datetime.utcnow())
    subset = [cid for cid in subset if cid not in gone]
    if not subset:
        return jsonify({'error': f'Nothing is left to test: every channel it did not finish {check_skip.was(skip)}, '
                                 f'and its health check profile skips those.'}), 400

    # The run being finished said what it left out, and that still stands.
    note = job.last_run_note or (skip_note(len(gone), len(all_ids) - len(disabled_ids), skip) if gone else None)
    return _start_part(job_id, data, subset, force, note)


def _start_part(job_id, data, subset, force, note):
    """Start (or put in line) a run of a part of a check's list, and put `note` on the check when
    it was taken: a part's run leaves the note alone, since only its route knows what it is a
    part of."""
    answer = make_response(_start_or_wait(job_id, data, subset=subset, force=force,
                                          extra={'channels_to_test': len(subset)}))
    if answer.status_code == 200:
        @retry_on_locked()
        def _note_and_commit():
            j = db.session.get(OnDemandTestJob, job_id)
            if j is not None and j.last_run_note != note:
                j.last_run_note = note
                db.session.commit()

        _note_and_commit()
    return answer


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/test-selected', methods=['POST'])
def test_selected_on_demand_job(job_id):
    """Re-test only a caller-supplied subset of this job's channels (bulk-select-then-test).

    Reuses run_on_demand_test_job's channel_id_subset path (same mechanism as resume). The
    subset is intersected with the job's own enabled channels, so a stale/forged channel id
    can't test something outside this health check.
    """
    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404

    # A check that is running is refused by the claim in _start_or_wait(), which can offer to
    # wait: testing a few of its channels once it finishes is a fair thing to ask for.
    data = request.get_json(silent=True) or {}
    force, err = _run_preflight(data)
    if err:
        return err

    requested = data.get('channel_ids')
    if not isinstance(requested, list) or not requested:
        return jsonify({'error': 'No channels selected'}), 400
    try:
        requested_ids = {whole_number(c) for c in requested}
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid channel_ids'}), 400

    channels, disabled_ids = job_channel_lists(job)
    testable_ids = {ch.id for ch in channels} - set(disabled_ids)
    subset = [cid for cid in requested_ids if cid in testable_ids]
    if not subset:
        return jsonify({'error': 'None of the selected channels can be tested in this health check'}), 400

    return _start_part(job_id, data, subset, force, None)


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/remove-duplicates', methods=['POST'])
def remove_duplicate_channels(job_id):
    """Bulk-remove losing duplicate channels from a job (and its ChannelTest history),
    optionally also removing them from the TV Guide, and optionally transferring each
    removed channel's guide listing/group membership/scheduled recordings/health-check
    enrollment to the channel kept in its place (channel_successors.replace() with
    DEDUP_PIECES, the same writer Re-point uses)."""
    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status == OD_JOB_STATUS_RUNNING:
        return jsonify({'error': 'Cannot modify a running job'}), 409
    group, error = _editable_job_group_or_error(job)
    if group is None:
        return error

    data = request.get_json(force=True, silent=True) or {}
    removals = data.get('removals') or []  # [{channel_id, remove_from_guide, keep_channel_id}, ...]
    transfer = bool(data.get('transfer'))
    if not removals:
        return jsonify({'error': 'No channels specified'}), 400
    if not isinstance(removals, list) or not all(
            isinstance(r, dict) and isinstance(r.get('channel_id'), int)
            and not isinstance(r.get('channel_id'), bool) for r in removals):
        return jsonify({'error': 'removals must be a list of objects, each with a channel_id.'}), 400

    from ..channel_groups import members_by_channel_id
    # A member is a provider channel: any account's row of it names the member.
    by_channel = members_by_channel_id(
        group, [r.get('channel_id') for r in removals if isinstance(r.get('channel_id'), int)])
    shown_ids = {m.channel_id for m in group.memberships if m.channel is not None}
    remove_ids = [r['channel_id'] for r in removals if r.get('channel_id') in by_channel]
    if not remove_ids:
        return jsonify({'error': 'None of the specified channels are in this job'}), 400
    if len(group.memberships) - len({by_channel[cid].id for cid in remove_ids}) < 1:
        return jsonify({'error': 'Cannot remove every channel from a test'}), 400

    cfg = load_config()

    from .. import channel_successors as successors
    from ..health_recompute import apply_tests_deletion
    from ..recorder import delete_files
    results = []

    @retry_on_locked()
    def _remove_and_commit():
        guide_removed = []
        transferred = []
        results.clear()     # a retried attempt names only what it moved
        transfer_skipped = []
        # Transferred channels are not here: replace() recomputes both ends.
        left_the_group = []
        for r in removals:
            cid = r.get('channel_id')
            if cid not in remove_ids:
                continue
            ch = db.session.get(Channel, cid)
            did_transfer = False
            if transfer and ch is not None:
                keep_id = r.get('keep_channel_id')
                keeper = db.session.get(Channel, keep_id) if keep_id else None
                problem = transfer_keeper_problem(ch, keeper, member_ids=shown_ids,
                                                  where=' in this test')
                if problem:
                    transfer_skipped.append({'channel_id': cid, 'reason': problem})
                else:
                    results.append(successors.replace(
                        ch, keeper, successors.DEDUP_PIECES, successors.SURFACE_DEDUP, cfg=cfg))
                    transferred.append(cid)
                    did_transfer = True
            if not did_transfer:
                if by_channel[cid] not in db.session.deleted:
                    db.session.delete(by_channel[cid])
                left_the_group.append(cid)
                if r.get('remove_from_guide') and ch and ch.in_guide:
                    from .. import channel_answers
                    channel_answers.take_guide_row(ch)
                    guide_removed.append(cid)
        # Every channel that left the check's group, guide row or not: that membership can
        # be the last protection it had. After the deletes, since a recompute that runs
        # first still sees the membership (dev/changelog/1138).
        channel_hiding.recompute(left_the_group)

        # Each channel's tests on this check go with it, and a channel whose stored score
        # still counts one of them is recomputed from what remains - the way deleting one
        # test from Test History already does (health_recompute.apply_test_deletion), so a
        # score never carries tests that are no longer on record. Only channels where a
        # deleted test counted move, or the pruned-residual shortfall would move scores
        # for no visible reason (dev/changelog/1149).
        screenshot_paths = []
        for cid in remove_ids:
            channel = db.session.get(Channel, cid)
            if channel is None:
                continue
            _result, paths = apply_tests_deletion(
                channel, ChannelTest.query.filter_by(job_id=job_id, channel_id=cid), cfg,
                reason=f'its tests on health check "{job.name}" were deleted')
            screenshot_paths.extend(paths)
        # Both outcomes change the group's member set: a plain removal deletes the
        # membership, and a transfer moves it onto the keeper.
        touch_group(group)
        db.session.commit()
        return guide_removed, transferred, transfer_skipped, screenshot_paths

    guide_removed, transferred, transfer_skipped, screenshot_paths = _remove_and_commit()
    successors.after_commit(results)
    delete_files(screenshot_paths)
    return jsonify({
        'success': True,
        'job_id': job_id,
        'removed': remove_ids,
        'guide_removed': guide_removed,
        'transferred': transferred,
        'transfer_skipped': transfer_skipped,
        'channel_count': len(by_channel) - len(remove_ids),
    })


@channel_tests_bp.route('/api/channel-tests/on-demand/<int:job_id>/channels/<int:channel_id>/toggle', methods=['POST'])
@retry_on_locked()
def toggle_job_channel_enabled(job_id, channel_id):
    """Enable/disable a channel within a job without removing it or its history.

    For the system TV Guide health check job this flips Channel.test_enabled - the same flag
    the check's own channel list reads - rather than a membership row (it has none). Otherwise it flips the membership's own test_enabled, through
    channel_groups.py::set_participation() so the move reaches the group's Activity
    Timeline: this route wrote the column directly for one commit, which is the whole
    reason that helper exists (dev/changelog/748)."""
    job = db.session.get(OnDemandTestJob, job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    if job.status == OD_JOB_STATUS_RUNNING:
        return jsonify({'error': 'Cannot modify a running job'}), 409

    if check_owner.kind(job) == check_owner.OWNER_GUIDE:
        ch = db.session.get(Channel, channel_id)
        if ch is None or not ch.in_guide:
            return jsonify({'error': 'Channel is not part of this job'}), 404
        # The channel-wide off switch, a different column from the group-scoped membership
        # one below, and the channel's on whichever account's row it was flipped.
        from .. import channel_answers
        channel_answers.store(ch, test_enabled=not ch.test_enabled)
        db.session.commit()
        return jsonify({'success': True, 'job_id': job_id, 'channel_id': channel_id,
                        'disabled': not ch.test_enabled})

    group, error = _editable_job_group_or_error(job)
    if group is None:
        return error

    from ..channel_groups import members_by_channel_id
    membership = members_by_channel_id(group, [channel_id]).get(channel_id)
    if membership is None:
        return jsonify({'error': 'Channel is not part of this job'}), 404

    now_disabled = membership.test_enabled
    set_participation(membership, 'test_enabled', not membership.test_enabled,
                      surface='check_channel_list')
    db.session.commit()
    return jsonify({'success': True, 'job_id': job_id, 'channel_id': channel_id, 'disabled': now_disabled})


@channel_tests_bp.app_template_filter('test_status_label')
def test_status_label_filter(t):
    """The one PASS/WARN/FAIL/CANCELLED/WAITING derivation, in the words a person reads
    (fmt_utils.TEST_RESULT_WORDS, sentence case)."""
    from ..fmt_utils import test_result_word
    return test_result_word(_test_status_label(t))


@channel_tests_bp.app_template_filter('test_status_badge')
def test_status_badge_filter(t):
    """The `.b-*` badge class for a ChannelTest, keyed on its label so a WARN reads amber
    rather than sharing PASS's color. Pure."""
    return TEST_LABEL_BADGES[_test_status_label(t)]
