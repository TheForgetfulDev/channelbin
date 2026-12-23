"""Manual channel grouping routes: Groups tab list, per-group detail page, group
CRUD, and the suggest-duplicates helper. Group semantics live in app/channel_groups.py."""
import collections
import json
import logging
import re
from datetime import datetime

from flask import Blueprint, render_template, request, jsonify, url_for, abort
from sqlalchemy.orm import selectinload

from .. import (db, health_bands, channel_hiding, check_line, duplicate_streams, channel_collections, history_filter,
                output_feed, pip_channels)
from ..database import (
    Channel, ChannelGroup, ChannelGroupMember, ChannelEvent, ChannelTest, Tag, LINEUP_PLACE_NONE,
    Recording, RecordingEvent, RecordingProfile, HealthCheckProfile, OnDemandTestJob,
    CHANNEL_GROUPED, CHANNEL_UNGROUPED, GROUP_MEMBER_SELECTED, GROUP_FAILOVER,
    CHANNEL_FAILOVER_HEALTH_OBSERVATION, CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION,
    CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION, CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION,
    CHANNEL_PLAY_HEALTH_OBSERVATION, CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION,
    ChannelGroupEvent, PIP_SOURCE_GROUP, SportsEvent,
    GROUP_FORMAT_STRATEGIES,
    GROUP_FORMAT_HIGHEST_SCORE, GROUP_FORMAT_MANUAL,
    GROUP_WARNING_KINDS,
    group_event_channel_links,
    REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED,
    OD_JOB_STATUS_QUEUED, OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_RUNNING,
    OD_JOB_STATUS_COMPLETED, OD_JOB_STATUS_CANCELLED,
)
from ..accounts import (
    lifecycle_states_for_channels,
    tags_matching, transfer_keeper_problem,
)
from ..channel_groups import (
    ROW_PAGE_SIZES, read_row_page_size, blocked_account_ids_now, effective_score, rank_members, suggest_candidates, group_reference_key,
    channel_counts, member_stream_key, stream_candidates, stream_count,
    derived_reference_key, lock_ranking_ids, resolution_pixels,
    classify_group_formats, group_format_outliers, format_key, format_label,
    member_channels, recording_members, test_member_ids, pick_best_member,
    participation_is_recording, participating_member_ids, group_manages_format,
    PARTICIPATION_FIELDS, set_participation, format_eligible_members,
    pinned_format_offenders, set_warning_muted,
    set_guide_listings_member, guide_listings_member, guide_listings_pin_is_stale,
    set_default_profile,
    guide_invariant_check, demote_group_from_guide, log_guide_change,
    group_scheduled_recordings,
    group_live_recordings, cancel_scheduled_recordings,
    deregister_cancelled_recordings,
    report_orphaned_guide_groups, resolve_broken_guide_row,
    evaluate_and_reconcile_group, teardown_test_job,
    apply_format_strategy, strategy_lock_plan, bitrate_window_days,
    FORMAT_STRATEGY_LABELS, FORMAT_STRATEGIES,
    DEFAULT_FAILING_STREAK_THRESHOLD, plan_format_selection,
    MATCH_REASON_STRENGTH, FORMAT_STATUS_STRENGTH,
    build_group_with_members, group_name_conflict, name_taken_text, taken_group_names, serving_member, touch_group,
    schedule_is_live, set_delete_at, parse_delete_at, delete_status,
    delete_alert_source,
    is_member, member_of, members_by_channel_id, new_members, remove_uncarried_members,
    set_account_off, shown_as, uncarried_members,
)
from .. import check_owner, provider_channels, provider_lineups
from ..alerts import GROUP_DELETE_HELD, dismiss_open_alerts
from ..channel_successors import group_stranded_view, stranded_match_counts
from ..config import load_config
from ..db_utils import retry_on_locked
from ..output_arrangement import Refused, forget_items
from ..fmt_utils import initials, iso_or_none, plural
from ..logo_cache import resolve_logo_url
from ..tz_utils import local_input_value, format_local
from .channel_tests import (
    _serialize_dup_groups, _suggested_keep_id, _latest_tests_by_channel, _test_status_label,
    _recent_tests_by_channel,
    _channel_result_row, stream_tally, get_job_result_counts, latest_results_by_job,
    tally_tests, _recur_label, _fmt_et,
    ANY_JOB,
)

log = logging.getLogger(__name__)

channel_groups_bp = Blueprint('channel_groups', __name__)


def _next_guide_sort_order():
    """Groups and channels share one guide ordering space - next slot after both."""
    max_ch = db.session.query(db.func.max(Channel.guide_sort_order))\
        .filter_by(in_guide=True).scalar() or 0  # guide-flag-read-ok: own rows' sort slots
    max_gr = db.session.query(db.func.max(ChannelGroup.guide_sort_order))\
        .filter_by(in_guide=True).scalar() or 0  # guide-flag-read-ok: a group's own row flag
    return max(max_ch, max_gr) + 1


def _format_warnings(existing_members, new_channels):
    """The format questions for a pending create / add / clone.

    Returns (mismatch, unverified_new):

      - `mismatch` is a JSON-able {'groups': [...], 'untested': [...]} when >= 2 distinct
        KNOWN formats would coexist in the group, else None. **It is a warning, and adding
        a member is never refused over its format** (dev/changelog/762). A member whose
        format does not match is skipped where members are CHOSEN and stays exactly as the
        user left it (DESIGN-channel-groups-model.md 4.1, DECIDED 11), so a group holding a
        mix is a legal, recoverable, self-healing setup rather than a state to keep the user
        out of - the same call 4.3 already made for recording from an unmonitored member.
        The rationale the earlier hard refusal shipped with, that a mixed concat/remux
        breaks, was measured false on this machine: concat, stream-copy and re-encode all
        exit 0 on a 720p30 + 1080p60 pair (dev/changelog/754).
      - `unverified_new` is the NEW channels with no usable test, for the caller's soft
        `unverified_format` warning. Existing untested members don't warn - they were
        already accepted when they were added.

    Mismatch is decided only on channels with a KNOWN format: an untested channel is
    unknown, not proven-different, which is the same call format_eligible_members() makes
    where it matters."""
    all_members = list(existing_members) + list(new_channels)
    latest = _latest_tests_by_channel([ch.id for ch in all_members])
    cls = classify_group_formats(all_members, latest)

    mismatch = None
    if cls['distinct_known'] >= 2:
        mismatch = {
            'groups': [
                {'format': format_label(key),
                 'channels': [{'channel_id': ch.id, 'channel_name': ch.name} for ch in chans]}
                for key, chans in sorted(cls['buckets'].items(), key=lambda kv: kv[0])
            ],
            'untested': [{'channel_id': ch.id, 'channel_name': ch.name}
                         for ch in cls['untested']],
        }

    new_ids = {ch.id for ch in new_channels}
    unverified_new = [ch for ch in cls['untested'] if ch.id in new_ids]
    return mismatch, unverified_new


def _serialize_dup_sets(sets, cfg, **kwargs):
    """`duplicate_streams.duplicate_sets()` for the Remove Duplicates modal: the shared
    serializer, with each set's lead as the pre-selected keeper and the provider named for
    the banner and the add-time note to put into words."""
    out = _serialize_dup_groups([s['channels'] for s in sets], cfg, **kwargs)
    for s, o in zip(sets, out):
        o['suggested_keep_id'] = s['lead'].id
        o['provider'] = s['provider']
    return out


def _pending_warnings(existing_members, new_channels, force, ask_format):
    """Every pre-commit warning create_group and add_members raise, in one place so the
    two cannot give different answers to the same question - which they did until
    dev/changelog/762, where create refused a mixed selection outright while adding the
    identical channels to the identical group one request later succeeded.

    Empty (proceed) when `force` is set - that flag is the user's press of Proceed anyway.

    `ask_format` is the caller's recording gate: a group nobody records from yet
    (participation_is_recording() is False) accepts any mix of channels, and the format
    questions are asked when it is promoted (DESIGN-channel-groups-model.md 14.1), not
    while it is being assembled. A group being created or cloned has no recording member
    by construction, so only add_members ever asks. The duplicate-stream warning rides the
    same gate because it is a sentence about a group that records: two rows of one stream
    are one member to it (DESIGN-provider-streams.md 8.2).

    Warnings, all soft:
      - format_mismatch / unverified_format: _format_warnings() above
      - duplicate_warning + dup_groups: duplicate sets within the would-be member list -
        the same stream URL, or the same channel through a provider
        (duplicate_streams.duplicate_sets(), DESIGN-account-providers.md §9) - that
        involve at least one NEW channel (sets purely among existing members were already
        accepted when they were added). Each set's pre-selected keeper is an existing
        member when it has one.
    """
    if force or not ask_format:
        return {}
    warnings = {}

    new_ids = {ch.id for ch in new_channels}
    # Existing members first, so each set's default lead - its first channel - is one the
    # group already holds.
    dup_sets = [
        s for s in duplicate_streams.duplicate_sets(list(existing_members) + list(new_channels))
        if any(ch.id in new_ids for ch in s['channels'])
    ]
    if dup_sets:
        cfg = load_config()
        warnings['duplicate_warning'] = True
        warnings['dup_groups'] = _serialize_dup_sets(dup_sets, cfg)

    mismatch, unverified_new = _format_warnings(existing_members, new_channels)
    if mismatch:
        warnings['format_mismatch'] = mismatch
    if unverified_new:
        warnings['unverified_format'] = [
            {'channel_id': ch.id, 'channel_name': ch.name} for ch in unverified_new]

    return warnings


def _load_channels_or_error(channel_ids):
    if not channel_ids or not isinstance(channel_ids, list):
        return None, (jsonify({'error': 'No channels specified'}), 400)
    channels = Channel.query.filter(Channel.id.in_(channel_ids)).all()
    if len(channels) != len(set(channel_ids)):
        return None, (jsonify({'error': 'One or more channels not found'}), 404)
    return channels, None


def _grouping_events(channels, group, event_type, detail):
    for ch in channels:
        db.session.add(ChannelEvent(
            channel_id=ch.id, event_type=event_type,
            detail=detail.format(group_name=group.name),
        ))


# ── Groups tab list + per-group detail ──────────────────────────────────────

def _group_view(g, latest_by_channel=None, monitored_ids=None, memberships=None,
                streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """Ranked members + format state for one group - shared by the group
    list, the detail page, and the Browse "In Your Guide → Groups" sub-list.

    `latest_by_channel`: pass a pre-batched channel_id→latest-ChannelTest map spanning
    (at least) this group's members to avoid a per-group query on list views - it's sliced
    down to this group's members before use, so a map covering many groups is fine. When
    None (the detail page's single-group call), this runs its own scoped query.

    `monitored_ids`: pass the batched `monitored_channel_ids()` set to populate
    `unmonitored_count` (Part H drift-coverage warning) on list views without a per-group
    query. When None, `unmonitored_count` is None (the detail page computes its own).

    `memberships`: pass a pre-batched list of this group's ChannelGroupMember rows to
    avoid the per-group `g.memberships` query on list views (that relationship is
    `lazy=True`, so N groups in a loop is N queries otherwise). When None (the detail
    page's single-group call), falls back to `g.memberships`.

    Format state (lock-aware, Part F): `latest_by_channel` for this group's members,
    the effective `reference_key`/`reference_label` (locked or derived),
    `format_offenders` (the recording-enabled members off a hand-pinned format, in rank
    order - the only thing a group format warning is about, dev/changelog/925) with
    `format_override` (the pin filtered every one of them, so a recording bypasses it),
    and the empty-group `no_active_match` flag (a reference exists but no *active* member
    reports it - e.g. a locked format no live feed conforms to)."""
    memberships = list(memberships) if memberships is not None else list(g.memberships)
    unranked = member_channels(memberships)
    member_ids = [ch.id for ch in unranked]
    if latest_by_channel is None:
        latest_by_channel = _latest_tests_by_channel(member_ids)
    else:
        # Scope the batched map to this group's members so the returned view (and its
        # stored latest_by_channel) stays per-group, same as the un-batched path.
        latest_by_channel = {cid: latest_by_channel[cid]
                             for cid in member_ids if cid in latest_by_channel}
    members = rank_members(unranked, latest_by_channel, streak_threshold=streak_threshold)

    ref_key = group_reference_key(g, memberships, latest_by_channel, streak_threshold)
    recording_ids = {m.channel_id for m in memberships if m.recording_enabled}
    tested_ids = test_member_ids(memberships)
    participating_ids = participating_member_ids(g, memberships)
    active = recording_members(memberships)
    active_matches_reference = ref_key is not None and any(
        format_key(latest_by_channel.get(ch.id)) == ref_key for ch in active)
    no_active_match = ref_key is not None and not active_matches_reference
    format_offenders = pinned_format_offenders(
        g, [ch for ch in members if ch.id in recording_ids], latest_by_channel)
    format_override = bool(format_offenders) and format_eligible_members(
        g, active, latest_by_channel).override

    # List-view summary stats: the best recording-enabled member (where a group
    # recording actually starts) and the most recent test across all members.
    disabled = [ch for ch in members if ch.id not in participating_ids]
    # Named by the row its member shows as: a recording may start through another account.
    best_active = shown_as(memberships)(
        pick_best_member(active, latest_by_channel, streak_threshold=streak_threshold))
    tested_at = [t.test_started_at for t in latest_by_channel.values()
                 if t and t.test_started_at]
    last_tested = max(tested_at) if tested_at else None

    # Part H drift-coverage: participating members not in any active recurring health
    # check (their format could drift without the group's mismatch state being
    # re-verified). Same scope as the detail page's count (group_detail_rows).
    unmonitored_count = (sum(1 for ch in members
                             if ch.id in participating_ids and ch.id not in monitored_ids)
                         if monitored_ids is not None else None)

    return {
        'group': g,
        'members': members,
        # Per-member participation, read by templates rather than off the channel row:
        # the two switches as id sets, so a template asks `ch.id in ...` for either,
        # plus the one that answers "taking part in what this group is FOR" - the set
        # every dimmed/disabled display reads (app/channel_groups.py).
        'recording_ids': recording_ids,
        'tested_ids': tested_ids,
        'participating_ids': participating_ids,
        'latest_by_channel': latest_by_channel,
        'scores': {ch.id: effective_score(ch) for ch in members},
        'reference_key': ref_key,
        'reference_label': format_label(ref_key),
        'locked': g.locked_format_key is not None,
        'format_offenders': format_offenders,
        'format_override': format_override,
        'no_active_match': no_active_match,
        'active_count': len(active),
        'disabled_count': len(disabled),
        'best_active': best_active,
        'best_active_id': best_active.id if best_active else None,
        'best_active_score': effective_score(best_active) if best_active else None,
        'last_tested': last_tested,
        'unmonitored_count': unmonitored_count,
    }


_TERMINAL_RECORDING_STATUSES = (REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED)

# Tooltip shown on a member whose Recording switch is off. One reason now, because
# nothing but a human turns it off (DESIGN-channel-groups-model.md 4.1) - a format
# mismatch no longer disables anything, it filters at selection time and carries its own
# per-row warning instead.
_RECORDING_OFF_TOOLTIP = ('Recording is off for this channel. Excluded from this merged channel only - '
    'still usable everywhere else, including its other merged channels.')
_TEST_DISABLED_TOOLTIP = ('Testing is turned off for this channel (Channels &rsaquo; toggle). '
    'It still appears in the TV Guide, but the automatic health check skips it.')


def _member_ctx(ch, latest_by_channel, disabled_tooltip, is_best):
    """One member row's worth of display fields - the same shape for every group, so the
    page renders them all with one template block."""
    t = latest_by_channel.get(ch.id)
    return {
        'id': ch.id,
        # Under the name and logo its lineup gives it, both read from the row.
        'name': ch.shown_name,
        'url': url_for('channels.channel_detail', channel_id=ch.id),
        'logo_url': resolve_logo_url(ch) or None,
        'initials': initials(ch.shown_name),
        'account_id': ch.account_id,
        'account_name': ch.account.name,
        'account_color': ch.account.color,
        'score': effective_score(ch) if ch.health_score is not None else None,
        'resolution': t.resolution if t else None,
        'fps': round(t.fps) if t and t.fps else None,
        'bitrate_kbps': round(t.bitrate_kbps, 1) if t and t.bitrate_kbps else None,
        'tested_et': _fmt_et(t.test_started_at) if t and t.test_started_at else None,
        'tested_iso': t.test_started_at.isoformat() if t and t.test_started_at else '',
        'status': _test_status_label(t),
        'disabled': disabled_tooltip,
        'is_best': is_best,
    }


def _fold_members(rows, channels, position_by_channel=None):
    """A Groups list row's channels, one per provider stream from `_member_ctx()` rows and
    the channels they were built from, in the order given: what its logo and its search
    read, as many as the row's count says (`stream_count()`).

    Folded the way the group's own page folds (static/js/group-detail.js::allStreams): the
    status, score and format are the row a recording of the stream starts on (its first row
    that is not switched off, or its first), and the name is the copy that joined the group
    first, which no switch moves. `accounts` is every account holding a row of the stream,
    that row's first; `names` is every copy's name, for the list's search box."""
    position_by_channel = position_by_channel or {}
    by_stream = {}
    for row, ch in zip(rows, channels):
        by_stream.setdefault(member_stream_key(ch), []).append((row, ch))
    out = []
    for pairs in by_stream.values():
        lead = next((row for row, _ in pairs if not row['disabled']), pairs[0][0])
        named = min(pairs, key=lambda p: position_by_channel.get(p[1].id, float('inf')))[0]
        accounts = {}
        for row in [lead] + [row for row, _ in pairs]:
            accounts.setdefault(row['account_id'], {
                'name': row['account_name'], 'color': row['account_color'],
                'url': url_for('accounts.account_detail', account_id=row['account_id'])})
        out.append({
            **lead,
            'name': named['name'], 'logo_url': named['logo_url'], 'initials': named['initials'],
            'is_best': any(row['is_best'] for row, _ in pairs),
            'accounts': list(accounts.values()),
            'names': ' '.join(dict.fromkeys(row['name'] for row, _ in pairs)),
        })
    return out


def _check_ctx(job, channel_ids, inherited, tests_by_job=None, ct_cfg=None):
    """One health-check chip's worth of display fields for a group row - the group's own
    check (inherited=False) or the TV Guide's check covering this group's members incidentally
    (inherited=True, §14.5). Those are two different facts about a row and each has its
    own chip; a group carries exactly one check of its own (dev/changelog/1077).

    `tests_by_job`: the batched {job_id: {channel_id: test}} map from
    `latest_results_by_job()`. List views MUST pass it - without it this runs one
    query per check, which is an N+1 across the page (guarded by
    tests/test_scaling_pages.py::test_groups_page_with_attached_checks).

    `ct_cfg`: the channel_testing config sub-dict, forwarded to `_recur_label()` - any
    per-row caller must hoist it once rather than let `_recur_label` call load_config()
    itself (CLAUDE.md no-hidden-I/O-in-per-row-loops)."""
    if tests_by_job is None:
        counts = get_job_result_counts(job.id, channel_ids)
    else:
        counts = tally_tests(tests_by_job.get(job.id, {}), channel_ids, tests_by_job.stream_keys)
    return {
        'job_id': job.id,
        'name': job.name,
        'status': job.status,
        'recurring': job.recurring,
        'recur_paused': job.recur_paused,
        'recur_description': _recur_label(job, ct_cfg),
        'scheduled_et': _fmt_et(job.scheduled_start_time),
        'completed_et': _fmt_et(job.completed_at),
        'completed_iso': job.completed_at.isoformat() if job.completed_at else '',
        'has_schedule': bool(job.recurring or job.status == OD_JOB_STATUS_SCHEDULED),
        # Narrower than has_schedule, which a paused recurring job still satisfies:
        # this one is "will it actually fire", and is what a coverage claim reads.
        'schedule_live': schedule_is_live(job),
        # What the chip renders, decided once here rather than in a template branch
        # chain, so the filter dimension below and the chip can never disagree about
        # which state a check is in.
        'state': _check_state(job),
        'inherited': inherited,
        'profile_name': job.profile.name if job.profile else None,
        'detail_url': url_for('channels.health_check_detail', job_id=job.id),
        'channel_count': len(channel_ids),
        **counts,
    }


def _check_state(job):
    """The one enumeration of what a group's health check is doing right now:

      running   - a run is in progress
      cancelled - a run was stopped before it finished
      recur     - a recurrence that will fire
      paused    - a recurrence that is switched off
      once      - a one-off run still ahead of us
      none      - no schedule at all (never run, or run and finished)

    Every OnDemandTestJob status maps onto one of them, so the chip that renders this
    needs no trailing `else` standing in for a real state (CLAUDE.md "states are
    enumerated"). Order matters: a CANCELLED recurring check will not fire again, so it
    must not read as a live recurrence, and a run in progress outranks everything.

    Returns None for a status outside the vocabulary, which the caller renders as an
    unknown state naming the status rather than as any of the six above."""
    if job.status == OD_JOB_STATUS_RUNNING:
        return 'running'
    if job.status == OD_JOB_STATUS_CANCELLED:
        return 'cancelled'
    if job.status == OD_JOB_STATUS_SCHEDULED:
        if job.recurring:
            return 'paused' if job.recur_paused else 'recur'
        return 'once'
    if job.status in (OD_JOB_STATUS_QUEUED, OD_JOB_STATUS_COMPLETED):
        return 'none'
    return None


def _check_dimension(check):
    """Group-level 'Health check' filter dimension (§14.6): recur | once | none.

    A check either repeats, has a single run still ahead of it, or has no schedule.
    There is no "no check at all" bucket - every group carries one
    (dev/changelog/1077) - so this reads the schedule rather than the run state:
    `recurring` survives a run (the status is RUNNING for its duration) and a paused
    recurrence is still a recurrence the filter should find.

    Reads the group's OWN check and nothing else. Folding the inherited automatic check
    in here filed a group with no schedule of its own under "On a schedule", which is the
    opposite of what somebody filtering for gaps in their monitoring is asking."""
    if check is None:
        return 'none'
    if check['recurring']:
        return 'recur'
    if check['status'] == OD_JOB_STATUS_SCHEDULED:
        return 'once'
    return 'none'


def _check_health(check):
    """(class, label) for one health check's own state. Every state is named - a check
    with no run is 'Never run', not a fall-through. `check` is None when nothing is
    attached at all."""
    if check is None:
        return 'none', 'No health check attached'
    if check['status'] == OD_JOB_STATUS_RUNNING:
        return 'run', 'Running now'
    if check['status'] == OD_JOB_STATUS_CANCELLED:
        return 'none', 'Cancelled'
    if check['fail_count']:
        return 'bad', f"{check['fail_count']} failing"
    if check['warn_count']:
        return 'warn', f"{check['warn_count']} with warnings"
    if check['pass_count']:
        return 'ok', 'All passing'
    return 'none', 'Never run'


# Worst-first, so a merged pair item shows the half that needs attention. A green pair
# header sitting on top of a failing check hides the one thing the row exists to surface.
# 'run' (a check running now) is not an alarm - it ranks below 'bad'/'warn' but above the
# neutral states, distinct from 'live' (an actual in-progress recording, which this map never
# sees - dev/changelog/816).
_HEALTH_RANK = {'bad': 0, 'run': 1, 'warn': 2, 'none': 3, 'ok': 4}


def _worst_health(states):
    """`states` is a list of (class, label). Returns the worst by _HEALTH_RANK."""
    return min(states, key=lambda s: _HEALTH_RANK[s[0]])


def _check_bar(check, member_count):
    """The groups list's bar of its channels' latest checks, whichever check ran each
    (design/standard.md 4.25): how many worked, failed and were not checked, one count per
    provider stream as the tally counts them. A warning played, so it is one that worked."""
    if check is None:
        return {'works': 0, 'failed': 0, 'unchecked': member_count, 'total': member_count}
    works = check['pass_count'] + check['warn_count']
    failed = check['fail_count']
    return {'works': works, 'failed': failed,
            'unchecked': max(0, member_count - works - failed), 'total': member_count}


def _last_activity(members, checks):
    stamps = [m['tested_iso'] for m in members if m['tested_iso']]
    stamps += [c['completed_iso'] for c in checks if c['completed_iso']]
    return max(stamps) if stamps else ''


def _other_carriers(memberships) -> dict:
    """{provider channel id: [(channel id, channel name, account id, account name, account
    color)]} for every account's row of these members' streams: what a Groups list row adds
    to the rows its members show as, so its account dots and its search box still cover a
    channel's other accounts (dev/changelog/2032). One query however many groups."""
    from ..database import Account
    streams = sorted({m.provider_channel_id for m in memberships
                      if m.provider_channel_id is not None})
    out = {}
    for start in range(0, len(streams), 900):
        for row in (db.session.query(Channel.provider_channel_id, Channel.id, Channel.name,
                                     Account.id, Account.name, Account.color)
                    .join(Account, Account.id == Channel.account_id)
                    .filter(Channel.provider_channel_id.in_(streams[start:start + 900]))
                    .order_by(Channel.id)):
            out.setdefault(row[0], []).append(tuple(row[1:]))
    return out


def _channel_group_row(g, latest_by_channel, monitored_ids, system_job, system_channel_ids,
                       memberships, job, blocking_recordings, tests_by_job,
                       streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD, ct_cfg=None, cfg=None,
                       carriers=None):
    view = _group_view(g, latest_by_channel, monitored_ids, memberships, streak_threshold)
    off_tooltip = (_RECORDING_OFF_TOOLTIP if participation_is_recording(g, memberships)
                   else _TEST_DISABLED_TOOLTIP)
    members = [
        _member_ctx(ch, latest_by_channel,
                    None if ch.id in view['participating_ids'] else off_tooltip,
                    ch.id == view['best_active_id'])
        for ch in view['members']
    ]
    member_ids = [ch.id for ch in view['members']]

    # The group's own check, and separately whatever the automatic TV Guide check covers
    # here. Two different facts about the row, so two chips, never one list the template
    # has to tell apart (dev/changelog/1077). `job` is None only for a group the unique
    # index should have made impossible; say so rather than render a silent gap.
    check = (_check_ctx(job, member_ids, inherited=False, tests_by_job=tests_by_job,
                        ct_cfg=ct_cfg) if job is not None else None)
    if check is None:
        log.warning('Merged channel %s (%s) carries no health check - every merged channel is minted with '
                    'one, so this row is missing a check the schema requires', g.id, g.name)
    inherited_check = None
    if system_job is not None:
        covered = [cid for cid in member_ids if cid in system_channel_ids]
        if covered:
            inherited_check = _check_ctx(system_job, covered, inherited=True,
                                         tests_by_job=tests_by_job, ct_cfg=ct_cfg)
    checks = [c for c in (check, inherited_check) if c is not None]

    recordings = [{'id': r.id, 'name': r.name, 'status': r.status,
                  'when': _fmt_et(r.start_time)} for r in blocking_recordings]

    unmon = view['unmonitored_count'] or 0
    hscore = round(g.health_score) if g.health_score is not None else None
    band = health_bands.band_for(hscore, health_bands.resolve_bands(cfg or {}))
    offenders = view['format_offenders']
    if offenders:
        health_cls, health_label = 'bad', 'Mixed format'
    elif not members:
        health_cls, health_label = 'none', 'No channels'
    elif band == health_bands.POOR:
        health_cls, health_label = 'bad', f'Poor health ({hscore})'
    elif band == health_bands.FAIR:
        health_cls, health_label = 'warn', f'Fair health ({hscore})'
    # "Not monitored" outranks a healthy score but not an unhealthy one: a group nothing
    # tests has a score that is merely old, so it must not paint the row green - but it is
    # still less urgent than a score that is actively bad.
    elif unmon:
        health_cls, health_label = 'warn', 'Not monitored'
    elif band == health_bands.UNTESTED:
        health_cls, health_label = 'none', 'No health data'
    elif band == health_bands.GOOD:
        health_cls, health_label = 'ok', f'Good health ({hscore})'
    elif band == health_bands.GREAT:
        health_cls, health_label = 'ok', f'Great health ({hscore})'
    else:
        # Not the rendering of any real band - every one is named above. Reachable only if a
        # band is added to health_bands.BAND_KEYS without a branch here, which is exactly the
        # silent-swallow this shape exists to make loud.
        log.warning('Merged channel %s has health band %r with no branch - showing it unbanded', g.id, band)
        health_cls, health_label = 'none', f'Health {hscore}'

    issues = []
    # The token keeps its old spelling so a saved `?issue=mismatch` link still filters;
    # what it matches is the badge's condition, not "any member differs".
    if offenders:
        issues.append('mismatch')
    if unmon:
        issues.append('unmon')
    if not members:
        issues.append('empty')
    if any(m['status'] == 'WAITING' for m in members):
        issues.append('untested')

    # The group's own health class and its check's, both `st-` prefixed for the list's
    # health filter: one row has to match if EITHER matches. `health_cls` below is the
    # worse of the two - that is what colours the row and drives the sort. The inherited
    # automatic check is not this group's and never colours it.
    health_set = [f'st-{health_cls}']
    if check is not None:
        check_cls, check_label = _check_health(check)
        health_set.append(f'st-{check_cls}')
        health_cls, health_label = _worst_health([(health_cls, health_label),
                                                  (check_cls, check_label)])

    table = _fold_members(members, view['members'],
                          {m.channel_id: m.position for m in memberships or ()})
    member_count = stream_count(view['members'])
    check_bar = _check_bar(check, member_count)
    recording_count = stream_count(ch for ch in view['members'] if ch.id in view['recording_ids'])
    # The row leads with the logo of the channel a recording would start on, or of the
    # group's top-ranked channel when nothing records (design/standard.md 4.9).
    best = next((m for m in table if m['is_best']), None)
    lead_row = best or (table[0] if table else None)
    lead = ({'logo_url': lead_row['logo_url'], 'initials': lead_row['initials'],
             'tip': (f"{lead_row['name']}.\nThe channel a recording of this merged channel starts on."
                     if best else f"{lead_row['name']}.\nThe merged channel's best-scoring channel.")}
            if lead_row else {'logo_url': None, 'initials': initials(g.name), 'tip': None})
    accounts = {}
    for m in members:
        accounts.setdefault(m['account_id'], {'id': m['account_id'], 'name': m['account_name'],
                                              'color': m['account_color']})
    # The channels' rows on other accounts: the group can reach them there too.
    shown = {ch.id for ch in view['members']}
    others = [row for ch in view['members']
              for row in (carriers or {}).get(ch.provider_channel_id, ()) if row[0] not in shown]
    for _cid, _name, account_id, account_name, color in others:
        accounts.setdefault(account_id, {'id': account_id, 'name': account_name, 'color': color})
    return {
        'id': g.id, 'name': g.name,
        'in_guide': g.in_guide, 'format_strategy': g.format_strategy,
        'health_score': hscore, 'health_cls': health_cls, 'health_label': health_label,
        'health_set': health_set, 'health_n': g.health_score_sample_count,
        'attached_checks': [check] if check is not None else [],
        # Counted in channels, as the group's own page counts them: a provider stream once,
        # however many accounts' rows of it are members (dev/changelog/1893).
        'member_count': member_count,
        'search_names': ' '.join(dict.fromkeys(
            [m['names'] for m in table] + [row[1] for row in others])),
        'stream_keys': {member_stream_key(ch) for ch in view['members']},
        'lead': lead,
        'account_list': sorted(accounts.values(), key=lambda a: a['name'].lower()),
        'check_bar': check_bar,
        'recording_count': recording_count,
        # "Health check only" is a group with channels, none of which records: an empty
        # group checks nothing (its row says "No channels yet").
        'check_only': bool(member_count) and not recording_count,
        'disabled_count': view['disabled_count'],
        # What the Mixed format badge's tooltip names: the pin, and each member off it.
        'format_warning': {
            'lock_label': format_label(g.locked_format_key),
            'override': view['format_override'],
            'offenders': [{'name': ch.name,
                           'format': format_label(format_key(view['latest_by_channel'].get(ch.id)))}
                          for ch in offenders],
        } if offenders else None,
        'unmonitored_count': unmon,
        'reference_label': view['reference_label'] if view['reference_key'] else None,
        'locked': view['locked'],
        'check': check, 'inherited_check': inherited_check,
        'check_dim': _check_dimension(check),
        'recordings': recordings,
        'accounts': sorted({a['name'] for a in accounts.values()}),
        'issues': issues,
        # Needs attention: the row's health class (a mixed format, a poor or fair score,
        # channels nothing monitors, a failing or warning check), or a channel that failed its
        # latest check whatever state the check is in now, so a group the "Failed their last check"
        # number counts is always one its filter shows.
        'attention': health_cls in ('bad', 'warn') or bool(check_bar['failed']),
        'last_activity': _last_activity(members, checks),
        'detail_url': url_for('channel_groups.group_detail', group_id=g.id),
    }


@channel_groups_bp.route('/channel-groups')
def groups_page():
    """The Groups tab (DESIGN.md §14): every ChannelGroup, one list.

    There is one kind of group. A group used only for health checking is one whose
    members are all recording-disabled,
    which is a configuration rather than a separate type - so this page no longer
    sections by kind and no longer merges a group with its schedule into a "pair"
    (DESIGN-channel-groups-model.md DECIDED 2).

    Every per-group lookup below is batched once across all groups rather than
    queried inside the per-group loop (CLAUDE.md's no-N+1 rule) - both
    `ChannelGroup.memberships` and `OnDemandTestJob.group`'s `check` backref are
    `lazy=True`, so touching either per group in the loop is one query per group."""
    from ..channel_tester import monitored_channel_ids, health_check_signature

    # Read before any row, as the Accounts list does: a result that lands in between costs
    # one extra refresh, where a signature read after the rows would vouch for a state the
    # page never showed (dev/changelog/1158).
    hc_sig = health_check_signature()['sig']
    cfg = load_config()
    ct_cfg = cfg.get('channel_testing', {})
    streak_threshold = ct_cfg.get('failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)

    groups = ChannelGroup.query.order_by(db.func.lower(ChannelGroup.name)).all()
    stored_group_ids = [g.id for g in groups]

    memberships_by_group = {}
    if stored_group_ids:
        rows = (ChannelGroupMember.query
                .filter(ChannelGroupMember.group_id.in_(stored_group_ids))
                .order_by(ChannelGroupMember.position).all())
        for m in rows:
            memberships_by_group.setdefault(m.group_id, []).append(m)

    # One job per group, so a {group_id: job} map is provably unique - the unique index on
    # on_demand_test_jobs.group_id is the argument (CLAUDE.md "keyed lookups need a
    # uniqueness argument", dev/changelog/1077).
    job_by_group = {}
    if groups:
        for job in OnDemandTestJob.query.filter(OnDemandTestJob.group_id.in_(stored_group_ids)).all():
            job_by_group[job.group_id] = job

    all_member_ids = set()
    for gid, memberships in memberships_by_group.items():
        all_member_ids.update(m.channel_id for m in memberships if m.channel is not None)
    # The TV Guide's own check is not drawn here (it lives on the TV Guide, dev/changelog/1967);
    # only what it covers of each group's channels is (the row's "+ TV Guide check").
    system_job = check_owner.guide_job()
    system_channels, system_targets = [], None
    if system_job is not None:
        system_targets = check_owner.target_lists(system_job)
        system_channels = system_targets[0]
    latest = _latest_tests_by_channel(list(all_member_ids))
    monitored_ids = monitored_channel_ids(system_targets=system_targets)
    # Each channel's latest result from any check, read once: per check is an N+1 across the
    # page, and every group carries a check.
    tests_by_job = latest_results_by_job(list(job_by_group.values()), list(all_member_ids))

    system_channel_ids = {ch.id for ch in system_channels}

    blocking_by_group = {}
    if stored_group_ids:
        recs = (Recording.query
                .filter(Recording.group_id.in_(stored_group_ids),
                        Recording.status.notin_(_TERMINAL_RECORDING_STATUSES))
                .order_by(Recording.start_time).all())
        for r in recs:
            blocking_by_group.setdefault(r.group_id, []).append(r)

    carriers = _other_carriers([m for rows in memberships_by_group.values() for m in rows])
    group_rows = [_channel_group_row(g, latest, monitored_ids, system_job, system_channel_ids,
                                     memberships_by_group.get(g.id, []), job_by_group.get(g.id),
                                     blocking_by_group.get(g.id, []),
                                     tests_by_job, streak_threshold, ct_cfg, cfg,
                                     carriers=carriers)
                  for g in groups]
    # A group's delete date (dev/changelog/1839), from the column alone: what a due one waits
    # on is its own page's question, so the list asks nothing per row.
    from ..tz_utils import get_display_tz, is_24h, to_local
    tz, h24, now = get_display_tz(), is_24h(), datetime.utcnow()
    delete_at = {g.id: g.delete_at for g in groups if g.delete_at is not None}
    for r in group_rows:
        at = delete_at.get(r['id'])
        local = to_local(at, tz) if at else None
        r['delete'] = ({'due': at <= now, 'day': f"{local.strftime('%b ')}{local.day}",
                        'at': format_local(at, 'day_datetime', tz=tz, h24=h24)} if at else None)
    group_rows.sort(key=lambda r: r['name'].lower())
    # Auto-record rules that name each group, for the delete confirm: deleting the group
    # stops them (DESIGN-autoschedule.md §3.2). One query for the page.
    rules_by_group = _rules_by_group()
    # The "not in last sync" badge: members whose account's last sync did not list them, and
    # how many of those have a replacement waiting (DESIGN-channel-successors.md section 9).
    # Asked once for every group, then counted per row from the memberships already loaded.
    match_counts = stranded_match_counts()
    for row in group_rows:
        row['auto_rules'] = rules_by_group.get(row['name'], [])
        here = [match_counts[m.channel_id] for m in memberships_by_group.get(row['id'], [])
                if m.channel_id in match_counts]
        row['stranded'] = ({'count': len(here), 'ready': sum(1 for n in here if n)}
                           if here else None)

    # For the Create-group modal's client-side name-conflict check and its Manual format
    # mode. Both are per-request, never per row. No health-check profile payload and no
    # schedule-picker template: this page no longer opens a check modal at all - a check
    # is scheduled from its group's own Settings (dev/changelog/1078).
    resolution_options, fps_options = _format_option_sets({'resolution': '', 'fps': None})
    return render_template('channels/groups.html',
        group_rows=group_rows,
        stats=_groups_stats(group_rows),
        guide_check_url=check_owner.page(system_job) if system_job is not None else None,
        group_names=taken_group_names(),
        resolution_options=resolution_options, fps_options=fps_options,
        hc_sig=hc_sig)


def _groups_stats(rows) -> dict:
    """The groups list's four big numbers (design/standard.md 4.6), from the rows already
    built. A channel in two groups is one channel in "Channels in groups", counted by
    provider stream as every count of a group's channels is (dev/changelog/1893)."""
    streams = set()
    for r in rows:
        streams |= r.pop('stream_keys')
    accounts = {a['id'] for r in rows for a in r['account_list']}
    failing = [r for r in rows if r['check_bar']['failed']]
    return {
        'groups': len(rows),
        'check_only': sum(1 for r in rows if r['check_only']),
        'in_guide': sum(1 for r in rows if r['in_guide']),
        'channels': len(streams),
        'accounts': len(accounts),
        'failed': sum(r['check_bar']['failed'] for r in failing),
        'failed_groups': len(failing),
        'attention': sum(1 for r in rows if r['attention']),
    }


def _rules_by_group() -> dict:
    """{group name: [auto-record rule names]} for every rule whose search names the group."""
    from ..auto_rules import rules_naming
    out = {}
    for rule_name, groups in rules_naming('group'):
        for name in groups:
            out.setdefault(name, []).append(rule_name)
    return out


def _group_tests(job_names, recordings):
    """The ChannelTests a group's own work produced: every test run by a check in
    `job_names`, plus the pre-recording checks run for `recordings`.

    Two disjoint scopes rather than one, because a pre-check carries no job_id at all -
    it is named by the recording it protected (DESIGN-prerecord-checks.md 3), and that
    recording is what makes it this group's. One query whatever the member count, per
    CLAUDE.md's no-hidden-I/O rule; an empty scope runs none."""
    rec_ids = [r.id for r in recordings]
    scopes = []
    if job_names:
        scopes.append(ChannelTest.job_id.in_(list(job_names)))
    if rec_ids:
        scopes.append(ChannelTest.pre_check_recording_id.in_(rec_ids))
    if not scopes:
        return []
    return ChannelTest.query.filter(db.or_(*scopes)).all()


def _build_group_timeline(group, job):
    """Merge this group's ChannelTests + group-backed Recordings + those recordings'
    GROUP_* RecordingEvents + members' grouping ChannelEvents + the group's own
    ChannelGroupEvents into one chronological (newest-first) list of dicts, for the group
    detail Activity Timeline. Each entry carries a `source` label (which member/recording
    it came from), since a group aggregates across members - mirrors
    _build_channel_timeline in routes/channels.py.

    A test entry is here because THIS GROUP'S OWN WORK produced it, never because of who
    is a member today (dev/changelog/790): the tests the group's one check ran, plus the
    pre-recording checks run for this group's own recordings. Scoping them by current
    membership instead put another group's check on a shared feed, and a one-off "Test
    now", on this page as if this check had run them - while a channel that WAS in a run
    and has since been removed vanished from its own history.

    `group` is None for the TV Guide's own check, which has its tests and its channels'
    events and none of a group's recordings or changes. Its channels come from
    check_owner.target_lists(), as every check's do.

    The members' ChannelEvent pull is deliberately narrow - grouping and failover only.
    The CHANNEL_GROUP_FORMAT_* pair is per-membership and lives on ChannelGroupEvent, so
    it arrives already scoped to this group by the query below; reading it off
    ChannelEvent showed a group format events raised by a *different* group that happened
    to share a member (dev/changelog/789).

    Every query below is batched across all members - the per-member loop this used to
    run was 2 queries per channel, which on the TV Guide's check is 2 per guide row."""
    entries = []
    members, _ = check_owner.target_lists(job)
    member_ids = [ch.id for ch in members]
    urls = {ch.id: url_for('channels.channel_detail', channel_id=ch.id) for ch in members}
    names = {ch.id: ch.name for ch in members}

    recordings = Recording.query.filter_by(group_id=group.id).all() if group is not None else []
    tests = _group_tests({job.id: job.name}, recordings)

    # A test may sit on a channel that has since left the group, so its name is resolved
    # with the same batched extra lookup the group's own events below use rather than
    # assumed present in the members map.
    extra_ids = {t.channel_id for t in tests if t.channel_id not in names}

    if member_ids:
        for e in (ChannelEvent.query
                  .filter(ChannelEvent.channel_id.in_(member_ids))
                  .filter(ChannelEvent.event_type.in_(
                      [CHANNEL_GROUPED, CHANNEL_UNGROUPED,
                       CHANNEL_FAILOVER_HEALTH_OBSERVATION,
                       CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION,
                       CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION,
                       CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION,
                       CHANNEL_PLAY_HEALTH_OBSERVATION,
                       CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION])).all()):
            extra = json.loads(e.extra_data) if e.extra_data else {}
            entries.append({'kind': 'channel_event', 'ts': e.timestamp, 'obj': e,
                            'source': names[e.channel_id], 'source_url': urls[e.channel_id],
                            'blend_breakdown': extra.get('blend_breakdown')})

    # The group's own facts (DESIGN-channel-groups-model.md 4.5). channel_id is nullable -
    # a fact about the group as a whole carries no source - and when it is set the channel
    # may no longer be a member, so its name is resolved with one extra batched query
    # rather than assumed present in the members map. That query is shared with the tests
    # above, which can name a departed member for the same reason.
    group_events = (ChannelGroupEvent.query.filter_by(group_id=group.id).all()
                    if group is not None else [])
    extra_ids |= {e.channel_id for e in group_events
                  if e.channel_id is not None and e.channel_id not in names}
    ge_names = ({c.id: c.name for c in Channel.query.filter(Channel.id.in_(extra_ids)).all()}
                if extra_ids else {})
    for e in group_events:
        src = names.get(e.channel_id) or ge_names.get(e.channel_id)
        entries.append({
            'kind': 'group_event', 'ts': e.timestamp, 'obj': e,
            'source': src,
            'source_url': (url_for('channels.channel_detail', channel_id=e.channel_id)
                           if src else None),
        })

    from ..event_channels import game_words
    before_game = game_words(tests)
    for t in tests:
        src = names.get(t.channel_id) or ge_names.get(t.channel_id)
        entries.append({
            'kind': 'test', 'ts': t.test_started_at, 'obj': t,
            'before_game': before_game.get(t.id),
            'source': src,
            'source_url': (url_for('channels.channel_detail', channel_id=t.channel_id)
                           if src else None),
            'run_label': job.name if t.job_id is not None else 'Pre-recording check',
            'quality_breakdown': json.loads(t.quality_breakdown) if t.quality_breakdown else None,
            'blend_breakdown': json.loads(t.blend_breakdown) if t.blend_breakdown else None,
        })

    rec_names = {r.id: r.name for r in recordings}
    rec_urls = {r.id: url_for('recordings.recording_detail', recording_id=r.id) for r in recordings}
    # The channel a recording ran on (its FINAL member, if it failed over) - not necessarily
    # a current group member, so looked up separately from the members-only names/urls above.
    rec_channel_ids = {r.channel_id for r in recordings if r.channel_id is not None}
    rec_channels = ({c.id: c for c in Channel.query.filter(Channel.id.in_(rec_channel_ids)).all()}
                     if rec_channel_ids else {})
    for r in recordings:
        rec_ch = rec_channels.get(r.channel_id)
        entries.append({
            'kind': 'recording', 'ts': r.completed_at or r.start_time, 'obj': r,
            'source': rec_ch.name if rec_ch else None,
            'source_url': url_for('channels.channel_detail', channel_id=rec_ch.id) if rec_ch else None,
            'quality_breakdown': json.loads(r.health_quality_breakdown) if r.health_quality_breakdown else None,
            'blend_breakdown': json.loads(r.health_blend_breakdown) if r.health_blend_breakdown else None,
            'correction_breakdown': json.loads(r.capture_quality_breakdown) if r.capture_quality_breakdown else None,
        })
    if recordings:
        rec_events = (RecordingEvent.query
                      .filter(RecordingEvent.recording_id.in_(list(rec_names)))
                      .filter(RecordingEvent.event_type.in_([GROUP_MEMBER_SELECTED, GROUP_FAILOVER])).all())
        event_links = group_event_channel_links(rec_events)
        for ev in rec_events:
            entries.append({'kind': 'recording_event', 'ts': ev.timestamp, 'obj': ev,
                            'source': rec_names[ev.recording_id], 'source_url': rec_urls[ev.recording_id],
                            'channel_links': event_links.get(ev.id)})

    entries.sort(key=lambda e: e['ts'], reverse=True)
    return entries


def _format_option_sets(group_format):
    """(resolution_options, fps_options) for the Part J Group Format dropdowns.

    resolution_options: distinct probed resolutions ∪ {1920x1080, 1280x720, 640x480}
    ∪ current locked value, sorted by pixel area descending.
    fps_options: [{value:int, label:str}] - distinct rounded probed FPS ∪ {30, 60}
    ∪ current locked value, deduped on the rounded int, ascending; 30→"29.97/30",
    60→"59.97/60", every other value its plain number.
    """
    res_set = {(r[0] or '').strip() for r in
               db.session.query(ChannelTest.resolution)
               .filter(ChannelTest.resolution.isnot(None)).distinct().all()}
    res_set.discard('')
    res_set.update(['1920x1080', '1280x720', '640x480'])
    if group_format['resolution']:
        res_set.add(group_format['resolution'])
    resolution_options = sorted(res_set, key=resolution_pixels, reverse=True)

    fps_set = {round(f[0]) for f in
               db.session.query(ChannelTest.fps)
               .filter(ChannelTest.fps.isnot(None)).distinct().all() if f[0]}
    fps_set.update([30, 60])
    if group_format['fps']:
        fps_set.add(int(group_format['fps']))
    _fps_labels = {30: '29.97/30', 60: '59.97/60'}
    fps_options = [{'value': v, 'label': _fps_labels.get(v, str(v))}
                   for v in sorted(fps_set)]
    return resolution_options, fps_options


# ── Unified group / health-check detail page ────────────────────────────────
#
# ONE page and ONE builder back `/channel-groups/<id>`, which
# `/channels/health-checks/<job_id>` redirects to for a group's check (dev/changelog/273). A ChannelGroup is the
# object and its one OnDemandTestJob is the schedule it carries (dev/changelog/1077), so
# the page's structure is driven by two booleans:
#   is_stored = a channel group's page, as opposed to the TV Guide's own health check, which
#               has no group and is drawn by the same builder at /channels/health-checks/guide
#   records   = at least one member has Recording on, so a recording (and a guide row)
#               can start from this group at all - what the page says about itself
# Every section keys off those, through build_group_detail_context().
# The cards of the Channels tab a person can arrange (design/standard.md 4.4): the big
# numbers, the channels, and the two small cards under them. What's on, Activity and Settings
# are tabs of their own (dev/changelog/1968), so they are not arranged.
GROUP_DETAIL_SECTIONS = ('stats', 'channels', 'check', 'format')
# Which view of the Settings tab is open, Basic or Advanced, kept for this page alone
# (design/standard.md 4.14, dev/changelog/1969).
GROUP_SETTINGS_VIEW_PREF = 'group_detail_settings_view'

# Optional Channels-table columns, per facet. Structural columns (select, the logo,
# Channel, the menu) are never user-hideable and are not listed here.
# `rec` and `test` follow the account on a stored group's list: they are what the page exists
# to set, and DECIDED 6 chose two checkboxes over a multiselect precisely so each can be sorted
# and filtered on its own (dev/changelog/755). The TV Guide's check has no memberships,
# so it has neither column.
#
# `account` is a column of its own carrying the account's colour dot and its name
# (dev/changelog/1064). It was a dot inside the Channel cell until then, which made it the
# one entry the Columns popover could not reorder. A user with a single account still turns
# it off here, which is why it was a hideable entry in the first place (dev/changelog/758);
# the phone card draws it under the name rather than in a track.
GROUP_DETAIL_COLUMNS = {
    'check': ('account', 'rec', 'test', 'status', 'score', 'res', 'fps', 'audio', 'framePct', 'bitrate', 'drops', 'shot', 'epg', 'tested'),
    'channel': ('account', 'rec', 'test', 'score', 'res', 'fps', 'audio', 'bitrate', 'epg'),
    'system': ('account', 'status', 'score', 'res', 'fps', 'audio', 'framePct', 'bitrate', 'drops', 'shot', 'epg', 'tested'),
}
# FPS is off by default because the Format column repeats it as a subtitle; Frames is
# off by default too - available, just not shown until asked for. Audio joins them: a health
# check measures five audio facts on every member and the list could show none of them
# (dev/changelog/769), but a column that is on for everybody would push the video stats right
# on the many groups whose members all carry the same stereo AAC. EPG id joins them for the
# same reason and is turned on for you by the mismatch banner's own Review members button,
# which is the one moment it answers a question (dev/changelog/904). Drops joins them
# (dev/changelog/1064): a drop count is a detail you go looking for after the health score
# and the frame percentage have already told you a feed is unwell, and on the overwhelming
# majority of members it is a column of zeroes.
#
# A browser that already stored a layout keeps whatever it stored - a default only ever
# decides what a key starts as, and overriding a visibility the user is already storing is
# the app answering a question that belongs to them.
# The starting columns fit 1440 wide with the sidebar open, and a column whose facts another
# shows starts off: Status beside Score, the screenshot the opened row carries, Last checked
# (design/standard.md 4.11, dev/changelog/1968).
GROUP_DETAIL_COLUMNS_OFF = ('fps', 'framePct', 'audio', 'epg', 'drops', 'status', 'shot', 'tested')


def _format_source_map(latest, latest_any):
    """{channel_id: {...}} describing the test a member's format verdict was decided on,
    for the members where that is NOT the test the table renders.

    The detail table renders each channel's latest FINISHED test while every lock-derived
    fact reads its newest test of any kind, finished or not - two maps, because the lock
    must agree with the recorder (dev/changelog/890) and a row must not show a test that is
    still running or was cancelled (dev/changelog/1887). They differ only when the newest
    test was cancelled or has not ended and still carries a reading. When they do, the row
    states one format in its Format column and judges on another in its mismatch pill, and
    that has to be named on screen: group 5's member 4137 once rendered "1920x1080 @ 60"
    beside a Format mismatch pill whose own tooltip read "this member is 1920x1080 @ 60 and
    the group is pinned by hand to 1920x1080 @ 60" (dev/docs/BUGS.md 2026-09-14) -
    principle 1, a number the user cannot explain is worse than no number.

    Empty for every member whose two tests are the same row, which is the normal case, so
    the client renders nothing extra unless there is genuinely something to disclose. One
    batched query for the job names; nothing per row."""
    # Narrowed to the members where the newer check produced a competing READING - its own
    # resolution and frame rate, differing from the rendered check's. Two narrowings, both
    # about noise:
    #   - A newer check measuring the same thing contradicts nothing, and flagging those
    #     would put a tooltip on most of the table for no information.
    #   - A newer check that measured nothing (it failed before ffprobe got a usable
    #     answer) has not disagreed with anybody, so it is not what this says. That row is
    #     already untested-for-format everywhere, and "unknown is not proven-different."
    # Deliberately raw readings rather than format_key(): a failed check's numbers do not
    # count as a format (that is the point of the status gate), but they are still a real
    # number the user can see on the test, so a row showing a different one has to say so.
    def _reading(t):
        return (t.resolution, round(t.fps)) if t is not None and t.resolution and t.fps else None

    differing = {cid: t for cid, t in latest_any.items()
                 if t is not None and latest.get(cid) is not t
                 and _reading(t) is not None
                 and _reading(t) != _reading(latest.get(cid))}
    if not differing:
        return {}
    # The check's or the game's name, as the row's source line has it (test_source_map()).
    names = test_source_map(differing, lambda t: False)
    return {
        cid: {
            'game_name': names[cid]['game_name'],
            'label': format_label(format_key(t)) if format_key(t) else None,
            # What the newer check measured even when it does not count as a format -
            # "it failed, and these were the numbers" is the honest sentence, and a bare
            # "unknown" would hide the black-placeholder reading that raised the question.
            'measured': f'{t.resolution} @ {round(t.fps)}',
            'status': _test_status_label(t),
            # Named by the same classifier as the row's source line (_test_source_kind): a
            # test with no job is a recording's pre-check only when it names the recording,
            # and otherwise a test run on its own (a single test, a game's check, an
            # account's check). "Another check" would send the user looking for a
            # scheduled check that does not exist.
            'kind': _test_source_kind(t),
            'pre_check': _test_source_kind(t) == TEST_SOURCE_PRE_CHECK,
            'tested_at': _fmt_et(t.test_started_at),
            'job_name': names[cid]['job_name'],
        }
        for cid, t in differing.items()
    }


# Where a row's test came from when it is not the page's own check: another health check
# (named), a game's health check (named, ChannelTest.game_check_event_id, dev/changelog/1888),
# a recording's pre-check, or a test run on its own - a single-channel test or an account's
# stream check, which store nothing that tells them apart. A game's tests from before
# dev/changelog/1888 stored no game and read as a test on its own.
TEST_SOURCE_CHECK = 'check'
TEST_SOURCE_GAME = 'game'
TEST_SOURCE_PRE_CHECK = 'pre_check'
TEST_SOURCE_ALONE = 'alone'


def _test_source_kind(t):
    """Which of the four a test is - the one classifier, so a row's source line and its
    format note can never name one test two ways. A recording's own check of its game is the
    game's check, ahead of the recording it was stamped for."""
    if t.job_id is not None:
        return TEST_SOURCE_CHECK
    if t.game_check_event_id is not None:
        return TEST_SOURCE_GAME
    if t.pre_check_recording_id is not None:
        return TEST_SOURCE_PRE_CHECK
    return TEST_SOURCE_ALONE


def _test_source_map(latest, job):
    """{channel_id: {...}} naming the source of each row's test that `job` did not run, for
    the row to say so (dev/changelog/1887): a row showing another check's result must never
    read the same as one showing this check's. Empty with no check to compare against."""
    if job is None:
        return {}
    return test_source_map(latest, lambda t: t.job_id == job.id)


def test_source_map(latest, is_own):
    """{channel_id: {...}} naming the source of each test in `latest` that `is_own(test)` says
    is not the page's own check's: the group page's rows and a game's check page's
    (app/game_check_view.py) alike. One batched query each for the check names and the game
    names; nothing per row."""
    from ..sports_data import event_game_name
    foreign = {cid: t for cid, t in latest.items() if t is not None and not is_own(t)}
    if not foreign:
        return {}
    job_ids = {t.job_id for t in foreign.values() if t.job_id is not None}
    names = dict(db.session.query(OnDemandTestJob.id, OnDemandTestJob.name)
                 .filter(OnDemandTestJob.id.in_(job_ids)).all()) if job_ids else {}
    event_ids = {t.game_check_event_id for t in foreign.values() if t.game_check_event_id is not None}
    games = ({e.id: event_game_name(e) for e in SportsEvent.query.filter(SportsEvent.id.in_(event_ids))}
             if event_ids else {})
    out = {}
    for cid, t in foreign.items():
        kind = _test_source_kind(t)
        out[cid] = {
            'kind': kind,
            # None for a check deleted since: the row then says "another health check".
            'job_name': names.get(t.job_id),
            # None for a game deleted since: the row then says "a game's health check".
            'game_name': games.get(t.game_check_event_id) if kind == TEST_SOURCE_GAME else None,
            'game_url': (url_for('sports.game_check_page', event_id=t.game_check_event_id)
                         if kind == TEST_SOURCE_GAME and t.game_check_event_id in games else None),
            'tested_at': _fmt_et(t.test_started_at),
        }
    return out


def _auto_backups(group, channels, latest_any, cfg, streak_threshold):
    """{stream key: [copy, ...]} for the page's "auto backup" lines: each member's row on
    another account than the one it shows as, one an account, which the group falls back
    to while it records the channel (DESIGN-provider-streams.md 8.1). Asked of
    channel_groups.stream_candidates(), the one place a group's copies are gathered, with
    every member whatever its switches, so the page lists what a recording would be
    handed and nothing else: none on an account under a block
    right now. An account the person turned off for a channel
    (ChannelGroupMember.account_offs) is listed too, with `off`, so it can be turned back
    on. Keyed by str(stream key), a JSON object's key.

    A fixed handful of queries however many members: the streams' rows, the narrowing,
    the rows on accounts turned off, and the copies' accounts."""
    from ..database import Account
    # A copy of the map: stream_candidates() fills in each copy's entry, and the caller's
    # map is the one the rows and the lock facts are read from.
    streams = stream_candidates(group, channels, dict(latest_any), cfg,
                                streak_threshold=streak_threshold)
    copies = [ch for ch in streams.channels if ch.id in streams.brought]
    off_ids = set()
    off_by_stream = {m.provider_channel_id: m.off_account_ids
                     for m in group.memberships if m.account_offs}
    if off_by_stream:
        shown = {ch.id for ch in channels}
        seen = set()
        for row in (Channel.query
                    .filter(Channel.provider_channel_id.in_(sorted(off_by_stream)))
                    .order_by(Channel.id)):
            key = (row.provider_channel_id, row.account_id)
            if (row.id in shown or key in seen
                    or row.account_id not in off_by_stream[row.provider_channel_id]):
                continue
            seen.add(key)
            off_ids.add(row.id)
            copies.append(row)
    if not copies:
        return {}
    accounts = {a.id: a for a in
                Account.query.filter(Account.id.in_({ch.account_id for ch in copies}))}
    out = {}
    for ch in copies:
        account = accounts.get(ch.account_id)
        out.setdefault(str(duplicate_streams.row_key(ch)), []).append({
            'channel_id': ch.id,
            'channel_name': ch.name,
            'account_id': ch.account_id,
            'account_name': account.name if account is not None else '',
            'account_color': account.color if account is not None else None,
            'health_score': ch.health_score,
            'manual_health_adjustment': ch.manual_health_adjustment,
            'health_score_sample_count': ch.health_score_sample_count,
            'off': ch.id in off_ids,
        })
    return out



def _uncarried_payload(members) -> list:
    """[{id, name}] for a group's members no account has a row for, by name: `id` is the
    provider channel's, whose own page says why nothing opens it. One query, none for no
    members."""
    from .. import provider_lineups
    names = provider_lineups.without_row(m.provider_channel_id for m in members)
    out = [{'id': m.provider_channel_id,
            'name': (names.get(m.provider_channel_id) or (None, None))[0]
            or provider_lineups.UNNAMED_CHANNEL}
           for m in members if m.provider_channel_id is not None]
    return sorted(out, key=lambda item: (item['name'].casefold(), item['id']))


def group_detail_rows(group, job):
    """Member rows + tallies + duplicate sets for the unified detail page.

    Feeds both the first paint (embedded in the template) and the live-refresh
    endpoint, so the table can never be handed two different row shapes. Every
    per-member lookup is batched before the loop, never inside it.

    `group` is None for the TV Guide's own check, whose channels are worked out from the
    guide (check_owner.target_lists()): its rows carry no switch, format or banner."""
    from ..channel_tester import monitored_channel_ids, resolve_health_check_settings

    cfg = load_config()
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)

    stored = group is not None
    memberships = list(group.memberships) if stored else []

    if stored:
        unranked = member_channels(memberships)
        channel_ids = [ch.id for ch in unranked]
    else:
        channels, disabled_ids = check_owner.target_lists(job)
        sitting_out_ids = disabled_ids
        channel_ids = [ch.id for ch in channels]

    # Three maps, each answering its own question (dev/changelog/1887, which reverses the
    # per-check row scope of dev/changelog/890):
    # - `latest` is what the ROWS render: the channel's latest FINISHED test whatever ran
    #   it - this check, another group's, a game's check, a single test or a recording's
    #   pre-check. A test result belongs to the channel; a row whose test is not this
    #   check's names its source (`test_source`). Finished only, so a test running right
    #   now on another check (a FAILED placeholder until it ends) or one that was cancelled
    #   never replaces a real result.
    # - `latest_any` is each channel's newest test of any kind, and every lock-derived fact
    #   below reads it, because that is what the recorder, evaluate_and_reconcile_group()
    #   and apply_format_strategy() read (dev/changelog/890, CLAUDE.md "Format lock
    #   filters, health score ranks"). The row order ranks on it for the same reason.
    # - `run_tests` is THIS check's own latest test per channel, read only for the "Last
    #   run results" bar, which is about one run of this check and nothing else.
    # ANY_JOB, never None, when there is no check: `for_job_id=None` filters on `job_id IS
    # NULL` and returns only pre-check rows.
    from ..test_lookup import latest_finished_tests_by_channel
    latest = latest_finished_tests_by_channel(channel_ids)
    latest_any = _latest_tests_by_channel(channel_ids, for_job_id=ANY_JOB)
    run_tests = (_latest_tests_by_channel(channel_ids, for_job_id=job.id)
                 if job is not None else latest)
    if stored:
        channels = rank_members(unranked, latest_any, streak_threshold=streak_threshold)
        # A stored group's ROWS carry their two participation switches directly, so no row
        # is "disabled" any more: an unticked member is a choice the user made and the
        # switch one column over already says so. DECIDED 3 (membership is indicators, not
        # a status) is what deletes the derived flag rather than renaming it - keeping it
        # would also have left every member unselectable for the bulk switches, since a
        # disabled row carries no checkbox (dev/changelog/755).
        disabled_ids = set()
        # The duplicates modal is a DIFFERENT consumer and keeps the old meaning: it is
        # picking which of several identical feeds to keep, and "this one is sitting out"
        # is a fact worth having in that decision. It renders no red status pill and no
        # select checkbox, so DECIDED 3 does not reach it.
        sitting_out_ids = {ch.id for ch in channels
                           if ch.id not in participating_member_ids(group, memberships)}

    # The recency window the standing strategy ranks bitrate over, loaded only for a group
    # whose strategy ranks on buckets - the banner must describe the lock the engine
    # would write, from the same tests (dev/changelog/1487).
    window_any = (_recent_tests_by_channel(channel_ids, bitrate_window_days(cfg))
                  if stored and group.format_strategy in FORMAT_STRATEGIES else None)

    ref_key = (group_reference_key(group, memberships, latest_any, streak_threshold)
               if stored else None)
    derived_ref_key = (derived_reference_key(memberships, latest_any, streak_threshold)
                       if stored else None)
    _, outliers = (group_format_outliers(channels, latest_any, reference_key=ref_key,
                                         streak_threshold=streak_threshold)
                   if stored else (None, []))
    outlier_ids = {ch.id for ch in outliers}
    best_active_id = None
    if stored:
        best = shown_as(memberships)(pick_best_member(
            recording_members(memberships), latest_any, streak_threshold=streak_threshold))
        best_active_id = best.id if best else None

    # Which members the format lock would drop at selection time, asked of the one helper
    # every selection site asks so the row pill and the recorder cannot disagree about who
    # is servable (CLAUDE.md "Format lock filters, health score ranks"). `filtered` is
    # empty when `override` is True, which is right: a lock that left nothing is bypassed,
    # so it blocks nobody and no row should claim otherwise.
    format_blocked_ids = set()
    format_override = False
    if stored:
        sel = format_eligible_members(group, recording_members(memberships), latest_any)
        format_blocked_ids = {shown_as(memberships)(ch).id for ch in sel.filtered}
        format_override = sel.override
    recording_ids = {m.channel_id for m in memberships if m.recording_enabled}
    test_ids = test_member_ids(memberships)
    participating_ids = participating_member_ids(group, memberships) if stored else set()

    # The measurement the lock-derived facts above were decided on, whenever it is NOT the
    # one this table renders. Both maps are already loaded, so this costs one query for the
    # job names and nothing per row.
    format_source_by_channel = _format_source_map(latest, latest_any) if stored else {}
    # Which check produced each row's test, for the rows whose test is not this check's.
    test_source_by_channel = _test_source_map(latest, job)

    monitored_ids = monitored_channel_ids() if stored else set()
    # Computed once here and handed to _serialize_dup_groups (never recomputed there) -
    # the row table and the missing-channels notice below both need it too.
    lifecycle_by_channel = lifecycle_states_for_channels(channels, cfg)

    # One duplicate set per stream, by URL or through a provider, read from the stored fold
    # (DESIGN-account-providers.md §9, dev/changelog/1175). A stored group's lead is the
    # copy it would record from first: `channels` is already in rank_members() order, and a
    # recording-enabled copy beats one the group does not record from, so removing the
    # extras never changes which feed the group records. The TV Guide's own check has no
    # switches, and keeps the guide-first keeper rule the health check pages use.
    if stored:
        def lead_of(chs):
            return next((ch for ch in chs if ch.id in recording_ids), chs[0])
    else:
        def lead_of(chs):
            keep_id = _suggested_keep_id(chs, lifecycle_by_channel)
            return next(ch for ch in chs if ch.id == keep_id)
    dup_sets = duplicate_streams.duplicate_sets(channels, lead_of)
    dup_groups = _serialize_dup_sets(dup_sets, cfg, tests_by_channel=latest,
                                     disabled_ids=sitting_out_ids,
                                     lifecycle_by_channel=lifecycle_by_channel)

    test_duration = resolve_health_check_settings(
        cfg.get('channel_testing', {}), job.profile if job else None)['test_duration_seconds']

    # Every tag once, patterns eagerly, ABOVE the row loop - the member list's Tag filter
    # asks tags_matching() per row and a lazy `tag.patterns` inside the comprehension would
    # be a query per row (CLAUDE.md "No hidden I/O in per-row loops"; guarded by
    # tests/test_scaling_pages.py's two group cases).
    all_tags = Tag.query.options(selectinload(Tag.patterns)).all()

    # Which copy stood in for each row the check did not itself test, read once
    # (stream_tests.coverage, DESIGN-provider-streams.md 6.1).
    from ..stream_tests import coverage
    covered = coverage(channels, latest)

    # The page draws one row per provider stream (dev/changelog/1893), so each member row
    # says which stream it is and when it joined the group: the row is named after the
    # copy that joined first, a name no switch moves.
    position_by_channel = ({m.channel_id: m.position for m in memberships
                            if m.channel is not None} if stored else {})
    own_account_off = ({m.channel_id for m in memberships if m.channel is not None
                        and m.channel.account_id in m.off_account_ids} if stored else set())
    brings_copies = stored
    # Member rows past the first of one stream on one account: the same stream through the
    # same connection, which is the one kind of copy the page still calls a duplicate.
    held, repeat_rows = set(), 0
    for ch in channels:
        key = (duplicate_streams.row_key(ch), ch.account_id)
        repeat_rows += key in held
        held.add(key)
    others = (_auto_backups(group, channels, latest_any, cfg, streak_threshold)
              if brings_copies else {})

    # A channel a lineup names is drawn under that name and logo, and says what the lineups
    # and the subscriptions say of it (DESIGN-provider-lineups.md 4.2, 5.3, 7.1).
    lineup_names = provider_lineups.named(ch.provider_channel_id for ch in channels)
    list_rules = provider_lineups.list_rules()
    rows = [
        _channel_result_row(
            ch, latest.get(ch.id), test_duration, covered,
            channel_name=provider_lineups.shown_name(lineup_names, ch),
            logo_url=resolve_logo_url(
                ch, (lineup_names.get(ch.provider_channel_id) or (None, None))[1]),
            not_carried=ch.stream_carried is False,
            not_in_lineup=(ch.account_id in list_rules.lineup_account_ids
                           and ch.lineup_place == LINEUP_PLACE_NONE),
            in_guide=ch.in_guide,
            disabled=ch.id in disabled_ids,
            disabled_tip=(_TEST_DISABLED_TOOLTIP if ch.id in disabled_ids else None),
            is_best=ch.id == best_active_id,
            mismatch=ch.id in outlier_ids,
            monitored=ch.id in monitored_ids,
            # Whether the "N channels not monitored" banner would count this row: the row's
            # own "not monitored" note is drawn from the same answer, so the two agree
            # (dev/changelog/1931).
            participating=ch.id in participating_ids,
            # The two switches, and what the lock does to this member right now. A
            # non-stored group has no memberships at all, so its rows carry neither.
            recording_enabled=stored and ch.id in recording_ids,
            test_enabled=stored and ch.id in test_ids,
            # The id the section 8 mismatch banner tallies, carried per row so the member
            # list can be filtered to the members that banner names rather than only being
            # told how many there are (dev/changelog/904). Already loaded on `ch` - reading
            # it here costs no query. Empty string rather than None: it is a filter value
            # and a column, and "no EPG id" is a bucket of its own on both.
            epg_channel_id=ch.epg_channel_id or '',
            format_blocked=ch.id in format_blocked_ids,
            format_source=format_source_by_channel.get(ch.id),
            test_source=test_source_by_channel.get(ch.id),
            lifecycle=(lc := lifecycle_by_channel.get(ch.id, (None, None)))[0],
            lifecycle_date=lc[1].strftime('%Y-%m-%d') if lc[1] else '',
            # Which tags this member's own NAME carries, through the one definition of
            # "carries this tag" (accounts.py::tags_matching). Deliberately the channel-name
            # question and not channel_search.py's wider channel-grain one ("airs something
            # matching"): on a member list the tag is being read as a label on the feed - a
            # 4K variant, a backup - and the two tags that live in program titles rather than
            # channel names correctly offer nothing here.
            tags=tags_matching(all_tags, ch.name),
            stream=duplicate_streams.row_key(ch),
            position=position_by_channel.get(ch.id),
            # The person turned this row's own account off for the channel in this group.
            account_off=ch.id in own_account_off,
        )
        for ch in channels
    ]
    from ..duplicate_streams import stream_keys
    # The bar is "Last run results": this check's own run, counted per provider stream.
    # `from_other_checks` is how many rows show another check's result instead, so the bar
    # and the rows can say why they differ rather than seem to argue.
    counts = stream_tally(run_tests, channel_ids, stream_keys(channel_ids))
    counts['from_other_checks'] = len(test_source_by_channel)
    missing_channels = [
        {'channel_id': ch.id, 'channel_name': ch.name, 'account_name': ch.account.name,
         'lifecycle_date': lifecycle_by_channel[ch.id][1].strftime('%Y-%m-%d')}
        for ch in channels
        if lifecycle_by_channel.get(ch.id, (None, None))[0] == 'missing'
    ]
    # Members whose account's last sync did not list them, with any channel that carries the
    # same stream now (DESIGN-channel-successors.md section 9). Nothing on the TV Guide's
    # check, whose channels are guide rows rather than memberships a replacement moves.
    stranded = group_stranded_view(group.id) if stored else {}
    bare = uncarried_members(memberships) if stored else []
    return {
        'rows': rows,
        'dup_groups': dup_groups,
        'missing_channels': missing_channels,
        'stranded': {str(cid): view for cid, view in stranded.items()},
        'counts': counts,
        'total': len(channel_ids),
        # Read again on every refresh: the group leaves the guide in place when its last
        # recording channel goes, and the page's guide button follows (dev/changelog/1932).
        'in_guide': bool(stored and group.in_guide),
        # `total` is member rows; a channel on several accounts is one channel.
        'channel_total': stream_count(channels),
        # Channels of the group that no account carries right now: kept, since the stream
        # can come back, and removable from the page (dev/changelog/2032).
        'uncarried_count': len(bare),
        # Each by the name its lineup gives it, for the page's notice to list and link
        # (dev/changelog/2048); a channel no lineup names any more has no name.
        'uncarried': _uncarried_payload(bare),
        # The auto backup lines by stream, and whether the group brings copies at all.
        'others': others,
        'brings_copies': brings_copies,
        'repeat_rows': repeat_rows,
        'reference_key': ref_key,
        'reference_label': format_label(ref_key) if ref_key else None,
        # The LOCK, which is not always the effective reference: an unlocked group still
        # derives one from its best member, and 16.1's pill has to name the thing that
        # actually filtered this member rather than a value nothing enforces.
        'lock_label': (format_label(group.locked_format_key)
                       if stored and group.locked_format_key else None),
        # What the data alone points at, with any lock ignored - the format the
        # `highest_score` strategy would follow. Separate from both of the above because
        # the settings picker labelled that strategy from `lock_label or reference_label`
        # and so named the group's existing lock back at it (dev/changelog/890).
        'derived_reference_label': format_label(derived_ref_key) if derived_ref_key else None,
        'mismatch_count': len(outlier_ids),
        # Participating members only - the same scope _banner_facts' copy of this count
        # takes, so the header figure and the banner cannot disagree.
        'unmonitored_count': (sum(1 for ch in channels
                                  if ch.id in participating_ids and ch.id not in monitored_ids)
                              if stored else 0),
        'warnings': _banner_facts(group, channels, latest_any, recording_ids,
                                  format_blocked_ids, format_override, best_active_id,
                                  monitored_ids, ref_key,
                                  lock_ranking_ids(memberships) if stored else None,
                                  participating_ids=participating_ids,
                                  window_by_channel=window_any)
        if stored else None,
    }


def _banner_facts(group, channels, latest, recording_ids, format_blocked_ids,
                  format_override, best_active_id, monitored_ids, ref_key,
                  rank_ids=None, participating_ids=None, window_by_channel=None):
    """Everything section 16's warning banners need, decided server-side.

    The banners are gated and counted here rather than in group-detail.js because every
    input is already on this side and two answers to "do these members span more than one
    format" is a disagreement the user reads as the page arguing with itself. The client
    renders and words them; it decides nothing.

    Scoped to the RECORDING-ENABLED members throughout, with one named exception.
    Section 16.1: "If record is disabled then no need to show the same warnings, because
    it isn't set to record anyways" - a member sitting out is not part of what this group
    would record, so it is not part of what a warning about that recording describes.
    The exception is `unmonitored_count`, which is scoped to the PARTICIPATING members
    (either switch on): the drift warning has to fire for a group nobody records from,
    whose recording set is empty by design, and a member with both switches off is
    deliberately sitting out and is not a drift risk (dev/changelog/1077).

    `latest` is the ANY_JOB map of each member's newest test, finished or not, not the
    finished-only one the rows render: every banner here describes what the lock and the
    recorder would do, and those read the newest test whatever job produced it
    (dev/changelog/890, 1887). `rank_ids` narrows the
    strategy ranking the same way apply_format_strategy() narrows it.

    Every value is derived from data the caller already loaded; nothing here queries."""
    recording = [ch for ch in channels if ch.id in recording_ids]
    if participating_ids is None:
        participating_ids = recording_ids

    # The EPG tally behind the section 8 banner. Members with no id at all are counted
    # separately: unknown is not mismatched, and saying so is what keeps the banner from
    # reading as an accusation against a feed that simply has no listings.
    epg_ids = collections.Counter(
        ch.epg_channel_id for ch in recording if ch.epg_channel_id)
    best = next((ch for ch in channels if ch.id == best_active_id), None)

    # The no-winner state made visible while it is true, rather than only in the one
    # GROUP_FORMAT_STRATEGY_BLOCKED event written on the way into it. Right after a
    # database wipe every group is here, so a banner that only appeared at the transition
    # would be missing for exactly the users who need it. Same pure engine call
    # apply_format_strategy() makes, over the same member list AND the same ranking
    # population, so the two agree - passing everything here while the engine ranked over
    # the recording-enabled members is how this banner came to describe a different
    # group's lock than the one on the row (dev/changelog/890).
    plan = strategy_lock_plan(group, channels, latest, rank_ids=rank_ids,
                              window_by_channel=window_by_channel)
    entry = plan['entry'] or {}
    no_winner = plan['manages_lock'] and entry.get('key') is None

    return {
        'strategy': group.format_strategy,
        'strategy_label': FORMAT_STRATEGY_LABELS.get(group.format_strategy),
        'no_winner': no_winner,
        'no_winner_rationale': entry.get('rationale') if no_winner else None,
        'manages_format': group_manages_format(group),
        # The one definition of "this group records": a member has Recording on. Not
        # the strategy, which a group carries whether or not anyone records from it.
        'is_source': bool(recording_ids),
        'muted': [k for k in GROUP_WARNING_KINDS if k in group.muted_warning_set()],
        'recording_count': len(recording),
        'in_guide': bool(group.in_guide),
        # 15's breach state made visible. Not one of 16's mutable warnings and not gated
        # on the strategy the way they are: a group holding a guide row has necessarily
        # been promoted, and this is the explanation for why the row cannot produce a
        # file - which 16.2 says is exactly the kind of warning nobody may hide.
        'guide_broken': bool(group.in_guide and not recording_ids),
        # How many willing members the lock is currently skipping, and whether it skipped
        # every one of them (15.2's override, where the lock is bypassed rather than the
        # recording abandoned). `format_blocked_ids` is empty under an override by design,
        # so the two are read together, never one from the other.
        'format_blocked_count': len(format_blocked_ids & recording_ids),
        'format_override': bool(format_override),
        # The gate on every format warning this page shows - both banners and the loud
        # per-member pill: a hand-pinned format with a recording-enabled member off it. The
        # same helper answers the groups list's badge, so the two pages cannot disagree
        # (dev/changelog/925). Distinct from `manages_format`, which says whether a lock
        # FILTERS, a question an automatic strategy also answers yes to.
        'format_warns': bool(pinned_format_offenders(group, recording, latest)),
        # Who the recording would actually run from under an override, so the banner can
        # name it rather than saying "some member". Same pick_best_member answer the star
        # in the table renders, so the two cannot name different feeds.
        'override_member_name': best.name if best is not None else None,
        'override_member_format': (format_label(format_key(latest.get(best.id)))
                                   if best is not None and format_key(latest.get(best.id))
                                   else None),
        # Whether the member a recording would actually START on has a measured format.
        # Everything the page says about who would be used if a recording ran right now
        # hangs on this: with no format for the lead there is nothing for section 5.1's
        # pin to be, so no row may be dimmed as proven-different and the reference the
        # page displays is a lower-ranked member's rather than the one it would open at
        # (dev/changelog/765).
        'best_format_known': best is not None and format_key(latest.get(best.id)) is not None,
        # How many willing members share the format the group would record as. Stated once
        # on the Group format chip so the count and the dimmed rows cannot disagree, and
        # counted the same way both of them are decided - against the effective reference,
        # locked or derived. None when there is no reference to count against.
        'format_match_count': (sum(1 for ch in recording
                                   if format_key(latest.get(ch.id)) == ref_key)
                               if ref_key else None),
        'epg_ids': [{'epg_channel_id': eid, 'count': n}
                    for eid, n in epg_ids.most_common()],
        'epg_missing_count': sum(1 for ch in recording if not ch.epg_channel_id),
        # The drift-coverage warning, moved off the template so it follows a Health check
        # switch instead of waiting for a reload (handed forward by dev/changelog/756).
        # Every other banner on this page is already decided here for the same reason.
        'unmonitored_count': sum(1 for ch in channels
                                 if ch.id in participating_ids and ch.id not in monitored_ids),
    }


def _schedule_ctx(job, ct_cfg=None):
    """The Settings modal's schedule block: a mode plus only the fields that mode
    needs. `mode` is derived, never stored - the DB carries recurring/
    scheduled_start_time and this renders them (dev/changelog/272 round 4).

    `use_window` is produced here and carries three values, which is the one place
    they are all named: True = the maintenance window, False = an exact time, None =
    this check has never answered the question, so the seam states no opinion and the
    picker's own rendered default (the window) stands. Only a RECURRING check has ever
    answered it - on a one-off or an unscheduled check, `recur_use_window` is an
    untouched column default, not a choice. schedule-fields.js::prefill() is the reader
    and treats an explicit False as a real answer, and `setMode()` never moves the radio
    afterwards, so shipping that default lands the user on an exact time nobody picked
    the moment the block is switched to Recurring (dev/changelog/1074, `1075`).

    `ct_cfg`: forwarded to `_recur_label()`, see `_check_ctx()`'s docstring."""
    if job is None:
        return None
    if job.recurring:
        mode = 'recur'
    elif job.status == OD_JOB_STATUS_SCHEDULED and job.scheduled_start_time:
        mode = 'once'
    else:
        mode = 'manual'
    if mode == 'manual':
        label = 'None'
    elif mode == 'once':
        label = f'One time, {_fmt_et(job.scheduled_start_time)}'
    else:
        label = _recur_label(job, ct_cfg)
    # Two adjacent keys, two different questions, so two predicates. `recur_time` is a
    # seed for a schedule being built from nothing, which is `manual` only; a stored
    # hour, or its absence on a window check, belongs to whoever set the schedule.
    never_scheduled = mode == 'manual'
    no_window_opinion = mode != 'recur'
    return {
        'mode': mode,
        'label': label,
        'recur_day': job.recur_day if job.recur_day is not None else 0,
        'recur_time': ('03:00' if never_scheduled
                       else f'{job.recur_hour or 0:02d}:{job.recur_minute or 0:02d}'),
        'use_window': None if no_window_opinion else bool(job.recur_use_window),
        'oneoff_value': (local_input_value(job.scheduled_start_time)
                         if job.scheduled_start_time else ''),
        # The instant the wall text above stands for, so the field keeps it across a DST
        # change (util.js::wallTimeField, dev/changelog/1477).
        'oneoff_utc': (job.scheduled_start_time.strftime('%Y-%m-%dT%H:%M:%SZ')
                       if job.scheduled_start_time else ''),
        'paused': job.recur_paused,
        'next_run_et': (_fmt_et(job.scheduled_start_time)
                        if mode != 'manual' and not job.recur_paused else None),
    }


# Every state the group page's status/action bar can be in, and the one place the list
# exists. `unknown` is the safety net: a status outside OD_JOB_STATUSES renders as itself
# rather than borrowing whatever the last branch happened to draw.
#
# Three separate branch chains used to derive this in Jinja - one for the badge, one for
# the message, one for the buttons - and each ended in a trailing `{% else %}` that
# rendered a real state. A recurring SCHEDULED check matched no branch in the actions
# chain, fell into its else, and got the one button wired to a route that refuses it
# (dev/changelog/1076, dev/docs/BUGS.md 2026-09-21). CLAUDE.md's "states are enumerated"
# rule applied literally: the chain is written once, in Python, against the constants.
BAR_RUNNING            = 'running'              # this job's test loop is live right now
BAR_STUCK              = 'stuck'                # status RUNNING, but no tester behind it
BAR_SCHEDULED_ONCE     = 'scheduled_once'       # a one-off trigger is armed
BAR_SCHEDULED_RECUR    = 'scheduled_recurring'  # a cron or window trigger is armed
BAR_QUEUED             = 'queued'               # exists, no schedule
BAR_COMPLETED          = 'completed'
BAR_CANCELLED          = 'cancelled'
BAR_UNKNOWN            = 'unknown'

BAR_STATES = (
    BAR_RUNNING, BAR_STUCK, BAR_SCHEDULED_ONCE, BAR_SCHEDULED_RECUR,
    BAR_QUEUED, BAR_COMPLETED, BAR_CANCELLED, BAR_UNKNOWN,
)


def _action_bar_state(job, tester_status):
    """Which of BAR_STATES the group page's status bar is in, or None with no check.

    RUNNING splits on whether the tester is actually working on THIS job: a row left
    RUNNING by a killed process is a different thing to say and a different thing to
    offer (Force Cancel, not Stop), and the two are only distinguishable by asking the
    tester rather than the row."""
    if job is None:
        return None
    if job.status == OD_JOB_STATUS_RUNNING:
        live = (tester_status.get('is_running')
                and tester_status.get('current_job_id') == job.id)
        return BAR_RUNNING if live else BAR_STUCK
    if job.status == OD_JOB_STATUS_SCHEDULED:
        return BAR_SCHEDULED_RECUR if job.recurring else BAR_SCHEDULED_ONCE
    if job.status == OD_JOB_STATUS_QUEUED:
        return BAR_QUEUED
    if job.status == OD_JOB_STATUS_COMPLETED:
        return BAR_COMPLETED
    if job.status == OD_JOB_STATUS_CANCELLED:
        return BAR_CANCELLED
    return BAR_UNKNOWN


# The /api/user-prefs key holding the saved filters of a channel group's page, one list for
# every group. Written into the page so the script posts back to the key the route read.
GROUP_SAVED_FILTERS_PREF = 'group_saved_filters'


def build_group_detail_context(group, job):
    """Everything the unified detail template renders for one group and its one check, or,
    with `group` None, for the TV Guide's own health check, which no group owns.

    `job` is `group.check` - every group carries exactly one, so there is nothing to pin
    and the Activity Timeline is always the group's (dev/changelog/1077)."""
    from .channels import _ListPagination, CHANNEL_HEALTH_PAGE_SIZES
    from ..channel_tester import get_status, health_check_profile_payload

    cfg = load_config()
    ct_cfg = cfg.get('channel_testing', {})
    from ..check_window import format_window_label
    window_label = format_window_label(ct_cfg)
    is_stored = group is not None
    payload = group_detail_rows(group, job)

    # What the page may SAY it is. A recording and a guide row both start from
    # recording_members(), so a group with none records nothing whatever its format
    # strategy says, and must not describe itself as a recording source. The same fact participation_is_recording() reads
    # (dev/changelog/1077); spelled through it so the two cannot drift apart again.
    records = is_stored and participation_is_recording(group)

    # The Channels table's own status pills are corrected live by group-detail.js
    # (rowStatus() vs. testerStatus), but the Activity Timeline below is server-rendered
    # only - so its "test" entries need the same in-progress override _activity_list.html
    # applies for the channel detail page (CLAUDE.md "one flag, one meaning; states are
    # enumerated" - a ChannelTest row is created with status='FAILED' as a placeholder
    # and only gets its real terminal status once the test finishes).
    tester_status = get_status()
    in_progress_test_id = None
    if tester_status['is_running'] and tester_status['current_channel_id'] is not None:
        # The row under test's own newest row, never a copy's result (own_only).
        running_test = _latest_tests_by_channel(
            [tester_status['current_channel_id']], for_job_id=ANY_JOB, own_only=True
        ).get(tester_status['current_channel_id'])
        if running_test is not None:
            in_progress_test_id = running_test.id

    group_format = None
    if is_stored:
        # The EFFECTIVE reference (the locked value when set, else the one derived from
        # the best member) - not the stored lock columns. Switching the Settings modal to
        # Manual must pre-select the format the group is actually using today, which for
        # an unlocked group is the derived one and for a locked one is the pinned one.
        ref_key = payload['reference_key']
        group_format = {
            'locked': group.locked_format_key is not None,
            'reference_label': payload['reference_label'],
            'resolution': ref_key[0] if ref_key else '',
            'fps': ref_key[1] if ref_key else '',
            'strategy': group.format_strategy,
        }
    # Built for the TV Guide check's page too: the page's script reads the option sets
    # whichever of the two it is drawing.
    resolution_options, fps_options = _format_option_sets(
        group_format or {'resolution': '', 'fps': None})

    # What the timeline is scoped to, said rather than left to be inferred - the whole
    # defect it replaces was a reader taking these entries for one check's own work
    # (dev/changelog/790).
    timeline_scope = ("Health tests this merged channel's check and pre-recording checks ran, plus "
                      'its recordings and changes.')
    per_page = request.args.get('timeline_per_page', '25')
    if per_page not in CHANNEL_HEALTH_PAGE_SIZES:
        per_page = '25'
    page = request.args.get('timeline_page', 1, type=int)

    def page_url(**args):
        """This page's own address, for the timeline's chips and pages."""
        if group is None:
            return url_for('channels.channels_health_checks_guide', **args)
        return url_for('channel_groups.group_detail', group_id=group.id, **args)
    # The timeline's filter chips (app/history_filter.py): filtered before it is paged, so
    # a chip's count is the whole timeline's and the pages are of what the chip keeps.
    timeline_hist = history_filter.pick(request.args.get('hist'), history_filter.TIMELINE_FILTERS)
    timeline_hist_qs = f'&hist={timeline_hist}' if timeline_hist != history_filter.ALL else ''
    timeline_chips, all_entries = history_filter.apply(
        _build_group_timeline(group, job),
        lambda e: history_filter.TIMELINE_KIND_BUCKETS.get(e['kind']),
        history_filter.TIMELINE_FILTERS, timeline_hist,
        lambda key: page_url(tab='activity',
                             timeline_per_page=(per_page if per_page != '25' else None),
                             hist=(key if key != history_filter.ALL else None)))
    if per_page == 'all':
        entries, pagination = all_entries, None
    else:
        per = int(per_page)
        pagination = _ListPagination(page, per, len(all_entries))
        start = (page - 1) * per
        entries = all_entries[start:start + per]

    channel_ids = [r['channel_id'] for r in payload['rows']]

    # Whether this group is covered incidentally by the automatic TV Guide check, for
    # the unmonitored banner's copy. Asked of the check's own target set, exactly as the
    # groups list asks it of its batched copy (_channel_group_row) - never re-derived
    # from Channel.in_guide, which since dev/changelog/752 answers a different question:
    # the automatic check probes one member per guide row plus one per scheduleless
    # group, and whether a member also holds its own guide row has nothing to do with
    # whether it is one of them. The group's own in_guide is not a gate either, because
    # the scheduleless fallback covers groups that are not in the guide at all. One
    # resolve per page render, not per row.
    inherited_check = None
    if is_stored and channel_ids:
        system_job = check_owner.guide_job()
        if system_job is not None:
            system_ids = {ch.id for ch in check_owner.target_lists(system_job)[0]}
            covered = sum(1 for cid in channel_ids if cid in system_ids)
            if covered:
                inherited_check = {
                    'job_id': system_job.id,
                    'name': system_job.name,
                    'recur_description': _recur_label(system_job, ct_cfg),
                    # Its schedule is the user's to remove (dev/changelog/1068), and an
                    # unscheduled check covers nothing - so the two surfaces that
                    # advertise this coverage say which it is rather than assuming.
                    'schedule_live': schedule_is_live(system_job),
                    'recur_paused': system_job.recur_paused,
                    'channel_count': covered,
                    'detail_url': url_for('channels.health_check_detail', job_id=system_job.id),
                }

    from ..database import UserPref
    profiles = HealthCheckProfile.query.order_by(HealthCheckProfile.name).all()
    # Two pages, a group's and the TV Guide check's, each with its own saved layout. The key
    # names are the ones the pages have always saved under ('both' was a group with its
    # check, which every group now is; 'check' the TV Guide's), so a layout saved before
    # dev/changelog/1077 still applies. The TV Guide check's column key is its own: it has no
    # participation switches to show and must not inherit a saved column order that names
    # them.
    sec_key = 'both' if is_stored else 'check'
    col_key = 'check' if is_stored else 'system'
    sec_pref = db.session.get(UserPref, f'group_detail_sections_{sec_key}')
    col_pref = db.session.get(UserPref, f'group_detail_columns_{col_key}')
    view_pref = db.session.get(UserPref, GROUP_SETTINGS_VIEW_PREF)
    from .recordings import read_saved_filters, read_section_pref

    # Clone-provenance note (dev/changelog/501): a one-time "created from" pointer, not a
    # live pairing. The source may since have been deleted, converted or renamed, so the
    # link is offered only while it still resolves; the name always renders from the
    # snapshot taken at clone time either way.
    cloned_from = None
    if is_stored and group.cloned_from_group_id:
        src_group = db.session.get(ChannelGroup, group.cloned_from_group_id)
        cloned_from = {
            'name': group.cloned_from_name or (src_group.name if src_group else 'a deleted merged channel'),
            'detail_url': (url_for('channel_groups.group_detail', group_id=src_group.id)
                           if src_group is not None else None),
        }

    # The What's On card (dev/changelog/1324): any stored group with a channel carrying an
    # EPG id, in the guide or not - checking a group before it goes in is half the point.
    # Decided from the rows already built; the grid itself is fetched by guide.js.
    whatson = None
    if is_stored and any(r['epg_channel_id'] for r in payload['rows']):
        from .guide import (read_group_whatson_layout, GROUP_WHATSON_LAYOUT_PREF_KEY,
                            GROUP_WHATSON_LAYOUT_MOBILE_PREF_KEY)
        from .channels import airing_search_url
        whatson = {
            'layout': read_group_whatson_layout(cfg),
            'layout_mobile': read_group_whatson_layout(cfg, mobile=True),
            'layout_pref_key': GROUP_WHATSON_LAYOUT_PREF_KEY,
            'layout_mobile_pref_key': GROUP_WHATSON_LAYOUT_MOBILE_PREF_KEY,
            'window_days': max(1, int(cfg.get('sync', {}).get('epg_days_ahead', 3) or 3)),
            'program_airings_url': airing_search_url(fields=('epg-title',)),
            # "Search whole guide" while the card's search or Filter is on (mockup 105).
            'airing_search_url': airing_search_url(),
        }
    # The TV Guide's check manages no format, so it has no Format card.
    sections = [s for s in GROUP_DETAIL_SECTIONS if is_stored or s != 'format']
    from .. import group_moves
    auto_rules = _rules_by_group().get(group.name, []) if is_stored else []

    return {
        'group': group,
        'page_name': group.name if is_stored else check_owner.owner_name(job),
        # What the page's script asks for its rows again, and what a delete of the channels
        # missing here is scoped to (routes/channels.py::_missing_delete_candidates()).
        'rows_url': (url_for('channel_groups.group_detail_rows_api', group_id=group.id) if is_stored
                     else url_for('channels.guide_check_rows_api')),
        'missing_scope': {'group_id': group.id} if is_stored else {'check': 'guide'},
        'job': job,
        'is_stored': is_stored,
        # One list of saved filters for every group's page (dev/changelog/2199).
        'saved_filters': {'key': GROUP_SAVED_FILTERS_PREF, 'list': read_saved_filters(GROUP_SAVED_FILTERS_PREF)},
        'whatson': whatson,
        # For the delete confirm - deleting the group stops these (DESIGN-autoschedule.md §3.2).
        'auto_rules': auto_rules,
        # The move to a channel collection (app/group_moves.py): which one its menu has, and
        # whether the page brings it up by itself.
        'move_kind': group_moves.movable(group) if is_stored else None,
        'move_offer': group_moves.offer(group, auto_rules) if is_stored else None,
        # The delete date and what, once it has come, the delete waits on (dev/changelog/1839).
        'delete_at': iso_or_none(group.delete_at) if is_stored else None,
        'delete_status': delete_status(group, datetime.utcnow()) if is_stored else None,
        'records': records,
        # Preview plays the group as the IPTV output would, offered there or not (dev/changelog/1645).
        'preview_feed_id': output_feed.feed_id_for_group(group.id) if is_stored and records else None,
        'bar_state': _action_bar_state(job, tester_status),
        # A run of this check waiting for the tester (app/check_line.py) - beside bar_state, never
        # one of its states: a check that completed can have a run waiting, as can a scheduled one.
        'check_waiting': check_line.page_view(check_line.for_job(job.id)) if job is not None else None,
        'is_system': not is_stored,
        'payload': payload,
        'group_format': group_format,
        'resolution_options': resolution_options,
        'fps_options': fps_options,
        'schedule': _schedule_ctx(job, ct_cfg),
        'window_label': window_label,
        'health_check_profiles': profiles,
        # Folded once for the page - see the note in groups_page().
        'check_profiles': health_check_profile_payload(ct_cfg, profiles),
        'inherited_check': inherited_check,
        'cloned_from': cloned_from,
        'guide_listings': _guide_listings_ctx(group) if is_stored else None,
        'default_profile': _default_profile_ctx(group) if is_stored else None,
        'recording_profiles': (RecordingProfile.query.order_by(RecordingProfile.name).all()
                               if is_stored else []),
        # Client-side name-conflict check for the Create-channel-group modal. One query,
        # names only - never hydrated per row.
        'group_names': taken_group_names(),
        'tester_status': tester_status,
        'in_progress_test_id': in_progress_test_id,
        'last_run_et': _fmt_et(job.completed_at) if job.completed_at else None,
        'sec_key': sec_key,
        'col_key': col_key,
        'section_pref': json.loads(sec_pref.value) if sec_pref and sec_pref.value else None,
        # A phone keeps a layout of its own (design/standard.md 4.4, dev/changelog/1969).
        'section_pref_phone': read_section_pref(f'group_detail_sections_{sec_key}_phone'),
        'settings_view': 'advanced' if view_pref and view_pref.value == '"advanced"' else 'basic',
        'column_pref': json.loads(col_pref.value) if col_pref and col_pref.value else None,
        'row_page_size': read_row_page_size(),
        'row_page_sizes': list(ROW_PAGE_SIZES),
        'sections': sections,
        'columns': list(GROUP_DETAIL_COLUMNS[col_key]),
        'columns_off': list(GROUP_DETAIL_COLUMNS_OFF),
        'timeline_entries': entries,
        'timeline_total': timeline_chips[0]['count'],
        'timeline_chips': timeline_chips,
        'timeline_hist': timeline_hist,
        'timeline_hist_qs': timeline_hist_qs,
        'timeline_scope': timeline_scope,
        'timeline_per_page': per_page,
        'timeline_pagination': pagination,
        'page_sizes': CHANNEL_HEALTH_PAGE_SIZES,
    }


def _guide_listings_ctx(group):
    """Where this group's guide row takes its listings from, for the settings bar and the
    Settings modal. `stale` is a pin whose channel has left the group through a path that
    could not clear it, which the page names rather than showing "Automatic" and leaving
    the reader to wonder where their pin went (dev/changelog/1116)."""
    pinned = guide_listings_member(group)
    return {
        'channel_id': pinned.id if pinned is not None else None,
        'channel_name': pinned.name if pinned is not None else None,
        'stale': guide_listings_pin_is_stale(group),
    }


def _default_profile_ctx(group):
    """The group's default recording profile, for the settings bar and the Settings modal."""
    p = group.default_profile
    return {'profile_id': p.id if p is not None else None,
            'profile_name': p.name if p is not None else None}


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/detail-rows')
def group_detail_rows_api(group_id):
    """Live refresh for the unified detail page's Channels table: each channel's latest
    finished test from any check, and the group's own check's last run for the bar
    (group_detail_rows())."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    return jsonify(detail_rows_answer(group, group.check))


def detail_rows_answer(group, job):
    """The live refresh's answer, for a group's page and for the TV Guide check's
    (`group` None)."""
    from ..channel_tester import get_status
    return {
        'success': True,
        'job_status': job.status if job else None,
        'tester_status': get_status(),
        **group_detail_rows(group, job),
    }


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/format-plan')
def group_format_plan(group_id):
    """Read-only: for each auto-select-format strategy, which video format wins and
    why, over the group's current members.

    **Always scoped ANY_JOB, and always ranked over the lock population.** This endpoint
    exists to answer "what would applying this strategy do", and apply_format_strategy()
    is the thing that would do it - so it reads what that reads or it is previewing a
    different app. It used to take a `job_id` and narrow to that health check's results,
    which was wrong here: on group 5 the job-scoped view
    ranked 1080p60 first at a median 3957 kbps while the engine's any-job view ranked
    720p30 first, and refreshing never reconciled them because they were not stale copies
    of one answer (dev/changelog/890).

    `rank_scope=all` opts out of the recording-enabled narrowing, for the clone preview:
    a clone's members are all Recording-off by model default, so the new group's own
    engine will rank over everyone and a preview narrowed to the SOURCE's recording-enabled
    members would describe neither group."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    memberships = list(group.memberships)
    channels = member_channels(memberships)
    rank_ids = (None if request.args.get('rank_scope') == 'all'
                else lock_ranking_ids(memberships))

    channel_ids = [ch.id for ch in channels]
    latest = _latest_tests_by_channel(channel_ids, for_job_id=ANY_JOB)
    window = _recent_tests_by_channel(channel_ids, bitrate_window_days())
    plan = plan_format_selection(channels, latest, rank_ids=rank_ids, window_by_channel=window)
    return jsonify({'success': True, **plan})


@channel_groups_bp.route('/channel-groups/<int:group_id>')
def group_detail(group_id):
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        abort(404)
    return render_template('channels/group_detail.html',
                           **build_group_detail_context(group, group.check))


# ── Group CRUD ──────────────────────────────────────────────────────────────

@channel_groups_bp.route('/api/channel-groups')
def list_groups():
    """Lightweight list for the group modal's "add to existing group" dropdown."""
    groups = (ChannelGroup.query
              .order_by(db.func.lower(ChannelGroup.name)).all())
    counts = channel_counts(g.id for g in groups)
    return jsonify({'groups': [
        {'id': g.id, 'name': g.name, 'format_strategy': g.format_strategy,
         'member_count': counts[g.id].channels, 'in_guide': g.in_guide,
         'delete_at': iso_or_none(g.delete_at)}
        for g in groups
    ]})


@channel_groups_bp.route('/api/channel-groups', methods=['POST'])
def create_group():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name or len(name) > 255:
        return jsonify({'error': 'Merged channel name is required (max 255 characters)'}), 400
    if group_name_conflict(name):
        return jsonify({'error': name_taken_text(name)}), 409
    # A group is created as a health check and promoted deliberately
    # (DESIGN-channel-groups-model.md 14): every member arrives with Health check on and
    # Recording off, and the five format questions are not asked here because at creation
    # time no member has been tested and every strategy would return "run a check first".
    strategy = data.get('format_strategy') or GROUP_FORMAT_HIGHEST_SCORE
    if strategy not in GROUP_FORMAT_STRATEGIES:
        return jsonify({'error': f'Unknown format strategy "{strategy}"'}), 400

    # 'channel_ids' entirely omitted (as opposed to present-but-empty, still an
    # error below) means "create empty, add members later" - the Groups tab's
    # "+ New Group" modal (DESIGN.md §14) creates a bare group by name only;
    # every other caller (Browse tab's "Group Selected") always sends the array.
    if 'channel_ids' not in data:
        channels = []
    else:
        channels, err = _load_channels_or_error(data.get('channel_ids'))
        if err:
            return err

    if channels:
        # Never asked here: a new group records from nobody, and a sweep - every member
        # health checked, nothing recording-enabled - is the default shape of a new group
        # rather than a special case (DESIGN-channel-groups-model.md 7), so asking the
        # format question would put a warning in front of the most ordinary thing a user
        # does with this app. The question is asked when the group is promoted (14.1).
        warnings = _pending_warnings([], channels, bool(data.get('force')), ask_format=False)
        if warnings:
            return jsonify({'success': False, **warnings})

    channel_ids = [ch.id for ch in channels]

    # The create+commit is its own retry_on_locked unit (re-fetch inside): a locked
    # retry re-runs only this, and the prior rolled-back INSERT leaves no duplicate.
    # Reconcile runs AFTER, as its own unit - never a second commit inside this closure.
    @retry_on_locked()
    def _create():
        group = build_group_with_members(name, channel_ids, strategy)
        db.session.commit()
        return group.id
    group_id = _create()

    group = db.session.get(ChannelGroup, group_id)
    evaluate_and_reconcile_group(group)
    return jsonify({
        'success': True,
        'group_id': group.id,
        'group_name': group.name,
        'detail_url': url_for('channel_groups.group_detail', group_id=group.id),
    })


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/delete-at', methods=['POST'])
def set_group_delete_at(group_id):
    """Set, move or clear the group's delete date (`delete_at`: an ISO instant, or null to clear
    it), from its Settings or the banner's Keep the group. A time already past is refused. A change
    takes down a kept-for-a-recording alert: the date it was about is not the date any more
    (dev/changelog/1839)."""
    from ..scheduler import schedule_group_deletes
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    data = request.get_json(silent=True) or {}
    if 'delete_at' not in data:
        return jsonify({'error': 'delete_at is required (null clears it).'}), 400
    when, why = parse_delete_at(data.get('delete_at'), datetime.utcnow())
    if why:
        return jsonify({'error': why}), 400

    @retry_on_locked()
    def _set():
        g = db.session.get(ChannelGroup, group_id)
        changed = set_delete_at(g, when)
        db.session.commit()
        return changed
    changed = _set()
    if changed:
        dismiss_open_alerts(GROUP_DELETE_HELD, delete_alert_source(group_id))
        schedule_group_deletes()
    group = db.session.get(ChannelGroup, group_id)
    return jsonify({'success': True, 'changed': changed,
                    'delete_at': iso_or_none(group.delete_at),
                    'status': delete_status(group, datetime.utcnow())})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/members', methods=['POST'])
def add_members(group_id):
    """Add channels to a group. A new member starts with Recording off and Health check on.

    A member is a provider channel: a row whose stream the group already holds, through
    this account or another, adds nothing and is named in `already`
    (dev/changelog/2032).

    `recording_enabled` / `test_enabled` (optional booleans) are the person's answer for
    the members this request adds, written through set_participation() in the add's own
    unit so each is logged like any other move of a switch. Recording on needs no gate
    here, as on the participation routes: on only adds to the set a recording chooses
    from."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    data = request.get_json(silent=True) or {}
    switches = {}
    for field in PARTICIPATION_FIELDS:
        if data.get(field) is None:
            continue
        if not isinstance(data[field], bool):
            return jsonify({'error': f'{field} must be true or false'}), 400
        switches[field] = data[field]
    channels, err = _load_channels_or_error(data.get('channel_ids'))
    if err:
        return err

    new_channels, seen = [], set()
    for ch in channels:
        stream = duplicate_streams.row_key(ch)
        if is_member(group, ch) or stream in seen:
            continue
        seen.add(stream)
        new_channels.append(ch)
    existing_channels = member_channels(group.memberships)

    warnings = _pending_warnings(
        existing_channels, new_channels, bool(data.get('force')),
        ask_format=participation_is_recording(group))
    if warnings:
        return jsonify({'success': False, **warnings})

    new_ids = [ch.id for ch in new_channels]

    @retry_on_locked()
    def _add():
        g = db.session.get(ChannelGroup, group_id)
        next_pos = max((m.position for m in g.memberships), default=-1) + 1
        # new_members() flushes, so each new row holds its column defaults and a switch
        # value that matches one is the no-op set_participation() logs nothing for.
        added, _already = new_members(g, new_ids, position=next_pos)
        added_ids = [cid for cid, _m in added]
        by_id = {ch.id: ch for ch in Channel.query.filter(Channel.id.in_(added_ids)).all()}
        _grouping_events([by_id[cid] for cid in added_ids], g,
                         CHANNEL_GROUPED, 'Added to merged channel "{group_name}"')
        for _cid, m in added:
            for field, enabled in switches.items():
                set_participation(m, field, enabled)
        # Membership protects every account's row of the stream from hiding.
        channel_hiding.recompute(provider_channels.with_other_carriers(added_ids))
        touch_group(g)
        db.session.commit()
        return added_ids
    new_ids = _add()

    group = db.session.get(ChannelGroup, group_id)
    evaluate_and_reconcile_group(group)
    if switches.get('recording_enabled') and new_ids:
        # A row that joins with Recording on gives a guide row something to record from,
        # as the participation routes' own switch does (dev/changelog/933).
        resolve_broken_guide_row(group_id)
    return jsonify({'success': True, 'group_id': group.id, 'group_name': group.name,
                    'added': new_ids,
                    'already': [ch.id for ch in channels if ch.id not in new_ids]})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/members/account', methods=['POST'])
def set_member_account(group_id):
    """Turn one account off, or back on, for one channel of the group: the Recording switch
    of that account's line under the channel on the group page. Off means the group never
    reaches the channel through that account, as a fallback included; the member's own
    switches do not move (channel_groups.set_account_off()).

    Body: `channel_id` (any row of the member's stream on the account in question) and
    `off`. Turning off the last account a recording-enabled member could be reached through
    is refused: that is the channel's own Recording switch, which asks what the guide row
    needs to know first."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('off'), bool):
        return jsonify({'error': 'off must be true or false'}), 400
    channels, err = _load_channels_or_error([data.get('channel_id')])
    if err:
        return err
    off = data['off']

    @retry_on_locked()
    def _set_and_commit():
        g = db.session.get(ChannelGroup, group_id)
        if g is None:
            return None, ('Merged channel not found', 404)
        ch = db.session.get(Channel, channels[0].id)
        member = member_of(g, ch)
        if member is None:
            return None, ('That channel is not in this merged channel', 404)
        from ..database import Account
        account = db.session.get(Account, ch.account_id)
        if off and member.recording_enabled:
            others = {row.account_id for row in provider_channels.carriers(
                member.provider_channel_id)} - member.off_account_ids - {account.id}
            if not others:
                return None, (
                    f'"{account.name}" is the only account this merged channel can record '
                    f'"{ch.name}" through. Turn Recording off for the channel instead.', 409)
        changed = set_account_off(member, account, off)
        db.session.commit()
        return changed, None

    changed, problem = _set_and_commit()
    if problem is not None:
        return jsonify({'error': problem[0]}), problem[1]
    return jsonify({'success': True, 'changed': changed, 'off': off})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/members/remove-uncarried',
                         methods=['POST'])
def remove_uncarried(group_id):
    """Remove the group's channels that no account carries any more
    (channel_groups.uncarried_members()). They record nothing, so the guide invariant has
    nothing to ask; a group left in the guide with nothing to record from already says so."""
    @retry_on_locked()
    def _remove_and_commit():
        g = db.session.get(ChannelGroup, group_id)
        if g is None:
            return None
        count = remove_uncarried_members(g)
        db.session.commit()
        return count

    count = _remove_and_commit()
    if count is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    return jsonify({'success': True, 'removed': count})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/members/remove', methods=['POST'])
def remove_members(group_id):
    """Remove members from a group - the plain "remove this channel" action, and
    (via `removals`/`transfer`) the Remove Duplicate Channels modal's dedup path, which
    can optionally transfer each removed channel's guide listing/group membership/
    scheduled recordings/health-check enrollment to the channel kept in its place
    (channel_successors.replace() with DEDUP_PIECES, the same writer Re-point uses).

    Removing the last recording-enabled member is 15's breach path 3, and it takes the
    same _invariant_gate the two participation routes take - a member leaving empties the
    recording-enabled set exactly as unticking it does, and the user is standing right
    here, so it is confirmed rather than merely alerted.

    The retried unit is the closure below, not the whole view: the removal, the transfer
    and the demotion share one commit, and a retry re-runs exactly that unit from a
    rolled-back session. replace() is pure database work (guide flags, membership rows,
    scheduled-recording repoints, event rows) and is safe to re-run from inside it - its
    own docstring asks to be called only there; its side effects run after the commit. What a view-level decorator
    over a body with more than one commit would do is re-run work that had already landed,
    which is the duplicate-row defect the one-commit-per-closure rule exists for."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    data = request.get_json(silent=True) or {}
    # `removals` (dedup path) carries a keep_channel_id per entry; the plain removal path
    # only ever sends bare ids, so it's normalized into the same shape here.
    removals = data.get('removals')
    if removals is None:
        channel_ids = data.get('channel_ids') or ([data['channel_id']] if data.get('channel_id') else [])
        removals = [{'channel_id': cid} for cid in channel_ids]
    transfer = bool(data.get('transfer'))

    # Every id the request could take out of this group, whether by removal or by a
    # transfer onto a keeper that is already a member (which deletes the source's own
    # membership). Both empty the recording-enabled set the same way, so 15's gate is
    # asked about the whole set before any of it happens.
    losing_ids = [r.get('channel_id') for r in removals if r.get('channel_id')]
    err, state = _invariant_gate(group, losing_ids, bool(data.get('confirm')))
    if err is not None:
        return err
    demoting = bool(state['breaches'] and state['in_guide'])
    from .. import channel_successors as successors
    results = []

    # One commit, one closure: everything it touches is re-fetched inside, so a lock retry
    # re-runs the whole read-modify-write from fresh rows.
    @retry_on_locked()
    def _remove():
        g = db.session.get(ChannelGroup, group_id)
        # Any account's row of a member's stream names the member.
        by_channel = members_by_channel_id(g, [r.get('channel_id') for r in removals])
        shown_ids = {m.channel_id for m in g.memberships if m.channel is not None}
        pinned = next((m for m in g.memberships
                       if g.guide_listings_provider_channel_id is not None
                       and m.provider_channel_id == g.guide_listings_provider_channel_id), None)
        gone_members = set()
        cfg = load_config() if transfer else None
        removed = []
        transferred = []
        results.clear()     # a retried attempt names only what it moved
        transfer_skipped = []
        # Groups other than this one whose membership a transfer may have deleted - a
        # source channel can belong to several. Checked after the commit, never here.
        touched_group_ids = set()
        for r in removals:
            m = by_channel.get(r.get('channel_id'))
            if m is None or m.id in gone_members:
                continue
            ch = db.session.get(Channel, r.get('channel_id'))
            did_transfer = False
            if transfer:
                keep_id = r.get('keep_channel_id')
                keeper = db.session.get(Channel, keep_id) if keep_id else None
                # The same stream either way the group page's sets are built: one URL, or
                # one stored duplicate cluster (a copy through a provider,
                # dev/changelog/1175).
                problem = transfer_keeper_problem(
                    ch, keeper, member_ids=shown_ids, where=' in this merged channel',
                    same_stream=lambda src, kp: (
                        kp.stream_url == src.stream_url
                        or (kp.provider_channel_id is not None
                            and kp.provider_channel_id == src.provider_channel_id)))
                if problem:
                    transfer_skipped.append({'channel_id': ch.id, 'reason': problem})
                else:
                    touched_group_ids.update(mm.group_id for mm in ch.group_memberships)
                    results.append(successors.replace(
                        ch, keeper, successors.DEDUP_PIECES, successors.SURFACE_DEDUP, cfg=cfg))
                    transferred.append(ch.id)
                    gone_members.add(m.id)
                    did_transfer = True
            if not did_transfer:
                removed.append(ch)
                gone_members.add(m.id)
                db.session.delete(m)
        # A pin on a channel that just left - removed, or transferred onto a keeper - is
        # cleared here, where a person is doing it, rather than left to come back to life if
        # the channel is ever re-added. Paths that drop a membership with nobody present
        # leave it for guide_listings_member() to ignore and the group page to name.
        if pinned is not None and pinned.id in gone_members:
            set_guide_listings_member(g, None, reason='removed')
        # Transferred channels get their own event trail from replace() (a group event
        # naming both channels, guide and scheduled-recording events) - a plain "Removed
        # from channel group" event here would misdescribe what happened to them.
        _grouping_events(removed, g, CHANNEL_UNGROUPED,
                         'Removed from merged channel "{group_name}"')
        cancelled = _apply_demotion(g, state) if demoting else []
        # Transferred channels are already covered - replace() recomputes both ends
        # itself, because it moves guide rows as well as memberships.
        db.session.flush()
        channel_hiding.recompute(provider_channels.with_other_carriers(ch.id for ch in removed))
        # A transfer changes this group's member set too - the source's membership is
        # reassigned to the keeper or deleted - so the date moves for either outcome,
        # not only for a plain removal. replace() also touches every group it moves a
        # membership in, which covers the OTHER groups the source belonged to; this
        # covers the one the request was aimed at.
        if removed or transferred:
            touch_group(g)
        db.session.commit()
        return ([ch.id for ch in removed], transferred, transfer_skipped, cancelled,
                touched_group_ids - {group_id})

    removed_ids, transferred, transfer_skipped, cancelled, touched = _remove()
    successors.after_commit(results)
    deregister_cancelled_recordings(cancelled)
    # A transfer can also strip the last recording-enabled member out of some OTHER group
    # the source channel belonged to - one nobody is looking at and cannot be prompted
    # about. That is 15's breach path 3 with no human present, so it is alerted rather
    # than acted on: those groups keep their guide rows and say they are broken.
    report_orphaned_guide_groups(touched)
    return jsonify({'success': True, 'removed': removed_ids,
                    'transferred': transferred, 'transfer_skipped': transfer_skipped,
                    'left_guide': bool(demoting and removed_ids),
                    'cancelled_recordings': len(cancelled)})


def _live_recording_refusal(group, rec, doing: str):
    """The 409 every path that could strand a running recording answers with: the gate below
    and delete_group. `doing` is the action in the sentence ("Turning off the last member it
    can record from", "Deleting the group"). static/js reads `recording_in_progress`, so the
    payload keys are an API."""
    until = format_local(rec.stop_time, style='clock', none_value='an unknown time')
    return jsonify({
        'error': (f'"{group.name}" is recording until {until}. {doing} would leave that '
                  'recording with nowhere to fail over to. Let it finish, or abort it '
                  'deliberately, then come back to this.'),
        'recording_in_progress': {'recording_id': rec.id, 'name': rec.name, 'until': until},
    }), 409


def _invariant_gate(group, losing_channel_ids, confirmed):
    """DESIGN-channel-groups-model.md 15, enforced. Returns (error_response, state) -
    `error_response` is non-None when the caller must stop.

    Every path that can empty a group's recording-enabled set goes through this one
    function: the single switch, the bulk switch and member removal (the Pick best format
    modal's remove option was the fourth until dev/changelog/1077 retired it). That is the
    point. A bulk action that counted members its own way would be a guard the user can
    walk around by selecting two rows instead of one, and 15 is the only thing in this
    model that is enforced rather than warned about. All of the paths are
    held down by tests/test_group_guide_invariant.py.

    Two different answers, and the difference is 15.1's:

    - **A capture is under way: refused, full stop.** No `confirm` overrides it. Killing
      a live recording as a side effect of a checkbox is what product principle 2
      forbids; aborting one is its own deliberate verb and the user has to reach for it.
    - **Otherwise: confirmed, then carried out.** 409 the first time with the facts the
      dialog has to name, and go ahead once the client says `confirm`. The client cannot
      skip this by never asking - it is the server that refuses, and the confirm flag
      only says the sentence was shown.
    """
    state = guide_invariant_check(group, losing_channel_ids)
    if not state['breaches']:
        return None, state
    if state['live']:
        return _live_recording_refusal(
            group, state['live'][0], 'Turning off the last channel it can record from'), state
    if not confirmed:
        return (jsonify({
            'error': 'This would leave the merged channel with no channel to record from.',
            'confirm_required': {
                'group_name': group.name,
                'in_guide': state['in_guide'],
                'losing': [{'channel_id': ch.id, 'channel_name': ch.name}
                           for ch in state['losing']],
                'scheduled_count': len(state['scheduled']),
            },
        }), 409), state
    return None, state


def _apply_demotion(group, state):
    """The write half of the gate above, for a breach the user has confirmed.

    Called INSIDE the caller's retry_on_locked closure, so the participation write and
    the demotion commit together - a half-applied breach is a guide row that cannot
    record, which is the state this whole item exists to refuse. Returns the recording
    ids the caller deregisters after that commit lands.

    A group that is not in the guide has nothing to demote: 15's confirm still happens
    (the user is told they are turning off the last one) but there is no row to remove
    and no schedule counting on it, so this is correctly a no-op.

    The scheduled list is re-read here rather than taken from `state`, which was built
    before the closure: a lock-retry rolls the session back and expires everything it
    held, so the pre-gate list is exactly the stale read retry_on_locked's whole-unit
    rule exists to avoid. `state` is consulted only for the guide flag, which the gate
    and this call cannot disagree about within one request."""
    if not state['in_guide']:
        return []
    scheduled = group_scheduled_recordings(group)
    detail = (f'Removed from the TV Guide - no channel of "{group.name}" is switched on '
              'for recording.')
    if scheduled:
        n = len(scheduled)
        detail += f" {n} scheduled {plural(n, 'recording')} cancelled."
    return demote_group_from_guide(group, scheduled, detail)


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/members/participation',
                         methods=['POST'])
def set_member_participation(group_id):
    """Set one membership's Recording or Health check switch, from the group page.

    The write itself goes through channel_groups.py::set_participation(), the only
    writer of either column and the one place the change is logged; this route is one of
    its two callers (the other is the health check's own channel list,
    channel_tests.py::toggle_job_channel_enabled). An unknown field is a 400 here rather
    than a ValueError from the helper - enforcement lives server-side, never in whichever
    control happened to post it.

    Turning Recording off does NOT remove the member from anything else - the guide, its
    standalone recordings and its health checks are untouched, and the member stays
    listed on the group page. The one exception is 15's invariant: turning off the LAST
    recording-enabled member of a group that holds a guide row takes the row with it,
    which is why that case is gated (_invariant_gate) rather than simply done.
    """
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    data = request.get_json(silent=True) or {}
    cid = data.get('channel_id')
    field = data.get('field')
    if not cid:
        return jsonify({'error': 'channel_id is required'}), 400
    if field not in PARTICIPATION_FIELDS:
        return jsonify({'error': f'Unknown participation field "{field}"'}), 400
    enabled = bool(data.get('enabled'))

    # Only Recording-off can breach 15 - the health-check switch has no bearing on
    # whether the group can produce a file, and Recording-on only ever adds to the set.
    breaching = field == 'recording_enabled' and not enabled
    err, state = ((None, None) if not breaching else
                  _invariant_gate(group, [cid], bool(data.get('confirm'))))
    if err is not None:
        return err

    demoting = bool(breaching and state['breaches'] and state['in_guide'])

    @retry_on_locked()
    def _set():
        m = members_by_channel_id(db.session.get(ChannelGroup, group_id), [cid]).get(cid)
        if m is None:
            return None, []
        changed = set_participation(m, field, enabled)
        cancelled = []
        if changed:
            # Inside the same closure and the same commit as the switch itself: a guide
            # row that outlived the member holding it up is precisely the state 15 exists
            # to refuse, so the two facts must land together or not at all.
            if demoting:
                cancelled = _apply_demotion(db.session.get(ChannelGroup, group_id), state)
            db.session.commit()
        return changed, cancelled

    changed, cancelled = _set()
    if changed is None:
        return jsonify({'error': 'Channel is not in this merged channel'}), 404
    deregister_cancelled_recordings(cancelled)
    if changed:
        # The recording-enabled set defines the group's derived format reference, so
        # moving it can change which members read as outliers - re-evaluate so the
        # mismatch log and alert stay honest. Detection only; it writes no membership.
        evaluate_and_reconcile_group(db.session.get(ChannelGroup, group_id))
        # Either direction of this switch can end the broken-guide-row state: Recording
        # back on gives the row something to record from, and a confirmed demotion took
        # the row out of the guide. The helper re-asks the invariant rather than inferring
        # it from which branch ran (dev/changelog/933).
        resolve_broken_guide_row(group_id)
    # `left_guide` is what the client turns into its own sentence, and it is reported
    # rather than inferred: the client's copy of group.in_guide can be a refresh out of
    # date, and a switch that did not actually move demotes nothing.
    return jsonify({'success': True, 'field': field, 'enabled': enabled,
                    'left_guide': bool(demoting and changed),
                    'cancelled_recordings': len(cancelled)})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/members/participation/bulk',
                         methods=['POST'])
def set_members_participation_bulk(group_id):
    """Set one participation switch across several members at once.

    The bulk half of the switch above, for the group page's selection. It writes through
    the same set_participation() the single-member route does - one call per membership,
    so every move gets its own GROUP_MEMBER_PARTICIPATION event and the Activity Timeline
    reads the same whichever control was used. A bulk path that wrote the columns itself
    would be a second writer, which is exactly what
    tests/test_static_invariants.py::ParticipationWriteBypassTests exists to refuse.

    `moved` is the count that actually changed, not the count submitted: a switch that was
    already where it was asked to go is not something that happened, and the caller says
    so rather than claiming work it did not do.

    It goes through the SAME 15 gate the single switch does (_invariant_gate). A guard a
    bulk action can walk around is not a guard, and selecting every row is the easiest
    way there is to empty a group's recording-enabled set.
    """
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    data = request.get_json(silent=True) or {}
    field = data.get('field')
    cids = data.get('channel_ids')
    if field not in PARTICIPATION_FIELDS:
        return jsonify({'error': f'Unknown participation field "{field}"'}), 400
    if not isinstance(cids, list) or not cids:
        return jsonify({'error': 'channel_ids must be a non-empty list'}), 400
    enabled = bool(data.get('enabled'))

    breaching = field == 'recording_enabled' and not enabled
    err, state = ((None, None) if not breaching else
                  _invariant_gate(group, cids, bool(data.get('confirm'))))
    if err is not None:
        return err
    demoting = bool(breaching and state['breaches'] and state['in_guide'])

    @retry_on_locked()
    def _set():
        # Any account's row of a member's stream names the member, once.
        members = list({m.id: m for m in members_by_channel_id(
            db.session.get(ChannelGroup, group_id), cids).values()}.values())
        if not members:
            return None, []
        moved = sum(1 for m in members if set_participation(m, field, enabled))
        cancelled = []
        if moved:
            if demoting:
                cancelled = _apply_demotion(db.session.get(ChannelGroup, group_id), state)
            db.session.commit()
        return moved, cancelled

    moved, cancelled = _set()
    if moved is None:
        return jsonify({'error': 'None of those channels are in this merged channel'}), 404
    deregister_cancelled_recordings(cancelled)
    if moved:
        # Same reason as the single-member route: the recording-enabled set defines the
        # derived format reference, so moving it can change who reads as an outlier.
        evaluate_and_reconcile_group(db.session.get(ChannelGroup, group_id))
        resolve_broken_guide_row(group_id)
    return jsonify({'success': True, 'field': field, 'enabled': enabled, 'moved': moved,
                    'left_guide': bool(demoting and moved),
                    'cancelled_recordings': len(cancelled)})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/rename', methods=['POST'])
@retry_on_locked()
def rename_group(group_id):
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    name = ((request.get_json(silent=True) or {}).get('name') or '').strip()
    if not name or len(name) > 255:
        return jsonify({'error': 'Merged channel name is required (max 255 characters)'}), 400
    if group_name_conflict(name, exclude_group_id=group_id):
        return jsonify({'error': name_taken_text(name)}), 409
    # An auto-record rule naming the group follows the rename in this same commit
    # (DESIGN-autoschedule.md §3.2).
    from ..auto_rules import rename_in_rules
    rename_in_rules('group', group.name, name)
    # And an IPTV output category whose search names it (DESIGN-output-feed.md 17.3).
    from ..channel_collections import rename_in_searches
    rename_in_searches('group', group.name, name)
    group.name = name
    db.session.commit()
    return jsonify({'success': True, 'group_name': group.name})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/guide-toggle', methods=['POST'])
@retry_on_locked()
def toggle_group_guide(group_id):
    """Put the group in the TV Guide, or take it out.

    Adding it is 15's breach path 1, and the ONE place in this model where blocking is
    the right answer rather than warning: a guide row exists to be recorded from, and the
    fix is a single switch away - the promotion walkthrough (14.1) offers it in the same
    click. Refusing costs the user one dialog; allowing it produces a row that looks
    perfectly normal and cannot produce a file.

    Taking it OUT is never refused. Nothing is lost by it and the group keeps its members,
    their switches and its schedule.

    Either direction leaves a trace, through the one writer log_guide_change() - the guide
    row is the group's most visible state and the timeline has to be able to say when it
    appeared or went (dev/changelog/764). The flag and its event are written here, inside
    the route's own retry_on_locked unit, so neither can land without the other."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    if group.in_guide:
        # hidden-recompute-ok: ChannelGroup.in_guide. A member is protected from being
        # hidden by its MEMBERSHIP row, not by whether its group is a guide row, so
        # neither branch of this route can change any channel's hidden state.
        group.in_guide = False
        log_guide_change(group, False, 'Taken out of the TV Guide.')
    else:
        if not any(m.recording_enabled for m in group.memberships):
            return jsonify({
                'error': (f'No channel of "{group.name}" is switched on for recording, so '
                          'a guide row for it could not produce a file. Turn Recording on '
                          'for at least one channel first.'),
                'needs_recording_member': True,
            }), 409
        group.in_guide = True  # hidden-recompute-ok: ChannelGroup.in_guide, as above
        group.guide_sort_order = _next_guide_sort_order()
        log_guide_change(group, True, 'Added to the TV Guide.')
    db.session.commit()
    # Taking the group out of the guide ends the broken-row state outright: there is no
    # row left to be unable to record from. Called after the commit above so the helper
    # reads the flag this request just wrote (dev/changelog/933).
    resolve_broken_guide_row(group_id)
    return jsonify({'success': True, 'in_guide': group.in_guide})


_RESOLUTION_RE = re.compile(r'^\d{2,5}x\d{2,5}$')


def _needs_promotion_or_none(group):
    """The gate on the two Settings-side format writers (dev/changelog/1077): a group no
    member of which has Recording on has no format to be, so `POST .../format` and
    `POST .../format-strategy` refuse with a 409 carrying `needs_promotion` - the same
    shape toggle_group_guide's `needs_recording_member` takes, so the client opens the
    walkthrough it already has. `POST .../promote` is the one door: it writes the
    strategy, the pin, the switches and the guide flag together, so the group is never
    left carrying a chosen format that nothing records under. Returns None when the
    write may proceed."""
    if participation_is_recording(group):
        return None
    return jsonify({
        'error': (f'No channel of "{group.name}" is switched on for recording, so it has '
                  'no format to choose yet. Set up recording first - that asks which '
                  'format the merged channel should be and which channels it may record from.'),
        'needs_promotion': True,
    }), 409


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/format', methods=['POST'])
def set_group_format(group_id):
    """Lock the group format to a resolution+fps, or clear the lock (back to derived).

    Body: {'resolution': '1920x1080', 'fps': 60} to lock; {} or {'clear': true} to
    unlock. On success re-evaluates the group so a new lock's mismatches are logged and
    alerted. The lock filters members where they are chosen; it unticks nothing.

    **Writing a pin by hand IS choosing the `manual` strategy**, so this sets the strategy
    in the same commit (dev/changelog/762). `manual` is the only strategy whose lock belongs
    to the user (DESIGN-channel-groups-model.md 16.2) - and the symmetric half of that rule,
    that setting a non-manual strategy clears the lock, is already enforced in
    set_group_format_strategy and promote. Doing it here is what makes pinning ONE request:
    the settings modal used to post /format and then /format-strategy, so a failed second
    request stranded the pin under the old strategy, where it went on filtering members
    forever while the page said "Healthiest member's format". A client that issues two
    requests is exactly the case that proves the server has to own the invariant."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    refused = _needs_promotion_or_none(group)
    if refused is not None:
        return refused

    data = request.get_json(silent=True) or {}
    clear = bool(data.get('clear')) or (data.get('resolution') in (None, '') and data.get('fps') in (None, ''))

    resolution = fps = None
    if not clear:
        resolution = (data.get('resolution') or '').strip()
        if not _RESOLUTION_RE.match(resolution):
            return jsonify({'error': 'Resolution must look like "1920x1080".'}), 400
        try:
            fps = int(data.get('fps'))
        except (TypeError, ValueError):
            return jsonify({'error': 'Frame rate must be a whole number.'}), 400
        if fps <= 0:
            return jsonify({'error': 'Frame rate must be a positive whole number.'}), 400

    @retry_on_locked()
    def _save():
        g = db.session.get(ChannelGroup, group_id)
        g.set_locked_format(resolution, fps)
        # Clearing is left alone: a group on `manual` with no pin filters nothing, which is
        # a legal resting state and the repair action for a pin somebody regrets. It is
        # storing one that has to imply the strategy.
        if not clear:
            g.format_strategy = GROUP_FORMAT_MANUAL
        db.session.commit()
        return g
    group = _save()

    evaluate_and_reconcile_group(group)
    return jsonify({'success': True, 'locked': group.locked_format_key is not None,
                    'format': format_label(group.locked_format_key),
                    'format_strategy': group.format_strategy})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/format-strategy', methods=['POST'])
def set_group_format_strategy(group_id):
    """Set the group's standing format strategy - which format the group should be
    (DESIGN-channel-groups-model.md 4.4).

    It replaces the old auto-disable toggle, which no longer has anything to toggle: a
    strategy writes the format LOCK, and the lock filters members at selection time
    rather than unticking them.

    The choice is **applied as well as stored** (dev/changelog/753). A standing setting
    that visibly does nothing until the next health check run reads as broken, and the
    engine is the same one that runs nightly, so the two can never disagree about what
    the setting means. It only ever moves the lock - a member that does not match is
    filtered where members are chosen and never removed, because destroying membership
    rows is not something a dropdown should do on change.

    Refused with `needs_promotion` on a group no member of which records
    (_needs_promotion_or_none): Settings edits a group that records, the walkthrough
    promotes one (dev/changelog/1077).
    """
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    refused = _needs_promotion_or_none(group)
    if refused is not None:
        return refused

    strategy = (request.get_json(silent=True) or {}).get('strategy')
    if strategy not in GROUP_FORMAT_STRATEGIES:
        return jsonify({'error': f'Unknown format strategy "{strategy}"'}), 400

    @retry_on_locked()
    def _save():
        g = db.session.get(ChannelGroup, group_id)
        g.format_strategy = strategy
        # `manual` is the ONLY strategy whose lock belongs to the user. Every other value
        # either writes the lock itself (the four bucket-ranking ones, below) or does not
        # use it at all, so a pin left behind by a previous `manual` has no standing under
        # the new choice - and leaving it would make the choice a lie: group_reference_key
        # returns the lock ahead of anything derived, so "Healthiest member's format"
        # would go on enforcing yesterday's pin instead of following the healthiest
        # member. Clearing here also leaves the four engine strategies a clean slate: they
        # write their winner immediately below, and a no-winner run correctly leaves the
        # group filtering nothing rather than filtering to a format nothing chose.
        if strategy != GROUP_FORMAT_MANUAL:
            g.set_locked_format(None, None)
        db.session.commit()
        return g
    group = _save()

    plan = apply_format_strategy(group) or {}
    # apply_format_strategy only reconciles when it actually moved the lock, so the
    # no-move path still needs this: the strategy gate itself changes which members are
    # filtered, and a mismatch that just became relevant has to reach its surfaces.
    if not plan.get('moved'):
        evaluate_and_reconcile_group(group)
    return jsonify({'success': True, 'format_strategy': group.format_strategy,
                    'format': format_label(group.locked_format_key),
                    'lock_moved': bool(plan.get('moved'))})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/promote', methods=['POST'])
def promote_group(group_id):
    """The promotion walkthrough's one write (DESIGN-channel-groups-model.md 14.1).

    A group is created as a health check and promoted deliberately (14), and promoting it
    is four decisions the user makes in one dialog: the format strategy (plus a pinned
    format when that strategy is `manual`), which members may record, whether the members
    that do not match keep being health checked, and whether the group joins the TV Guide.

    They land as ONE request rather than as four calls from the client. Two reasons, both
    learned here: a client-side Promise.all over several endpoints discards every later
    write when an earlier one fails (dev/changelog/756), and a partial promotion is a
    genuinely bad state - a guide row whose strategy was set but whose members were not,
    or members switched on for a lock that never got written.

    Body: {'strategy', 'resolution'/'fps' (manual only), 'enable': 'matching'|'all'|'none',
    'enable_channel_ids' (what the click that opened the walkthrough was going to switch
    on), 'unmatched_checks': 'keep'|'stop', 'add_to_guide': bool}.

    Ordering inside the closure is load bearing: the pin is written BEFORE the strategy is
    applied, because under `manual` the reconcile reads the stored lock; and the guide row
    is added LAST, after the switches, so 15's invariant is already satisfied by the time
    anything is in the guide.
    """
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    data = request.get_json(silent=True) or {}
    strategy = data.get('strategy')
    if strategy not in GROUP_FORMAT_STRATEGIES:
        return jsonify({'error': f'Unknown format strategy "{strategy}"'}), 400
    enable = data.get('enable', 'none')
    if enable not in ('matching', 'all', 'none'):
        return jsonify({'error': "enable must be 'matching', 'all' or 'none'"}), 400
    unmatched_checks = data.get('unmatched_checks', 'keep')
    if unmatched_checks not in ('keep', 'stop'):
        return jsonify({'error': "unmatched_checks must be 'keep' or 'stop'"}), 400
    add_to_guide = bool(data.get('add_to_guide'))

    resolution = fps = None
    if strategy == GROUP_FORMAT_MANUAL:
        resolution = (data.get('resolution') or '').strip()
        if not _RESOLUTION_RE.match(resolution):
            return jsonify({'error': 'Pick a format to pin, like "1920x1080".'}), 400
        try:
            fps = int(data.get('fps'))
        except (TypeError, ValueError):
            return jsonify({'error': 'Frame rate must be a whole number.'}), 400
        if fps <= 0:
            return jsonify({'error': 'Frame rate must be a positive whole number.'}), 400

    pending_ids = {cid for cid in (data.get('enable_channel_ids') or []) if cid}

    @retry_on_locked()
    def _promote():
        g = db.session.get(ChannelGroup, group_id)
        g.format_strategy = strategy
        # Same rule set_group_format_strategy() enforces: `manual` is the only strategy
        # whose lock belongs to the user, so every other value starts from a clean slate
        # rather than inheriting a pin nothing chose.
        if strategy == GROUP_FORMAT_MANUAL:
            g.set_locked_format(resolution, fps)
        else:
            g.set_locked_format(None, None)
        db.session.commit()
        return g
    group = _promote()

    # Outside the closure: its own read-modify-write unit, and it must not be re-run by a
    # retry of the write above. This is what turns the four bucket-ranking strategies into
    # an actual lock, so it has to happen before "which members match" is asked.
    apply_format_strategy(group)

    group = db.session.get(ChannelGroup, group_id)
    members = member_channels(group.memberships)
    latest = _latest_tests_by_channel([ch.id for ch in members])
    reference = group_reference_key(group, group.memberships, latest)
    # Asked of the one helper that defines "which members clash with the reference", so
    # the answer here is the one the mismatch banner gives. Its two rules do the work: an
    # unmeasured member is never an outlier (unknown is not proven-different), and NO
    # reference means no outliers - and equally nothing provably matching, so
    # enable='matching' with no reference turns on nothing. Spelled inline, this counted
    # every untested member as matching a None reference and switched Recording on for
    # exactly the members nothing had measured (dev/docs/BUGS.md 2026-09-21).
    _ref, outliers = group_format_outliers(members, latest, reference_key=reference)
    unmatched_ids = {ch.id for ch in outliers}
    matching_ids = ({ch.id for ch in members
                     if format_key(latest.get(ch.id)) is not None and ch.id not in unmatched_ids}
                    if reference is not None else set())

    if enable == 'all':
        turn_on = {ch.id for ch in members}
    elif enable == 'matching':
        turn_on = set(matching_ids)
    else:
        turn_on = set()
    turn_on |= pending_ids

    @retry_on_locked()
    def _switches():
        rows = ChannelGroupMember.query.filter_by(group_id=group_id).all()
        on = sum(1 for m in rows
                 if m.channel_id in turn_on and set_participation(m, 'recording_enabled', True))
        off = 0
        if unmatched_checks == 'stop':
            off = sum(1 for m in rows
                      if m.channel_id in unmatched_ids
                      and set_participation(m, 'test_enabled', False))
        g = db.session.get(ChannelGroup, group_id)
        joined = False
        # 15's invariant, satisfied by construction rather than checked afterwards: the
        # guide flag is only written once the switches above have gone in, and only if
        # something is actually switched on.
        if add_to_guide and not g.in_guide and any(m.recording_enabled for m in rows):
            # hidden-recompute-ok: ChannelGroup.in_guide - promotion adds no memberships,
            # and a membership is what protects a channel from being hidden.
            g.in_guide = True
            g.guide_sort_order = _next_guide_sort_order()
            log_guide_change(g, True, 'Added to the TV Guide when the merged channel was promoted.')
            joined = True
        if on or off or joined:
            db.session.commit()
        return on, off, joined
    enabled_count, unchecked_count, joined_guide = _switches()

    group = db.session.get(ChannelGroup, group_id)
    evaluate_and_reconcile_group(group)
    # The walkthrough's whole job is turning Recording on, so it is the most likely path
    # of all to end a broken guide row (dev/changelog/933).
    resolve_broken_guide_row(group_id)
    return jsonify({
        'success': True,
        'format_strategy': group.format_strategy,
        'format': format_label(group.locked_format_key),
        'enabled': enabled_count,
        'unchecked': unchecked_count,
        'in_guide': group.in_guide,
        'joined_guide': joined_guide,
        'recording_members': sum(1 for m in group.memberships if m.recording_enabled),
    })


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/warnings', methods=['POST'])
def set_group_warnings(group_id):
    """Hide or re-arm this group's warning banners
    (DESIGN-channel-groups-model.md 16.2).

    Body: {'warnings': {kind: shown_bool, ...}} - the Settings modal's Warnings block
    posts the whole set it rendered, and a kind it did not send is left alone rather than
    treated as re-armed. The value is what the user sees on the switch (**shown**), which
    is the inverse of what is stored, so the flip happens here rather than in the client:
    a UI that has to remember to invert a boolean will eventually forget.

    The banner's own "Hide this warning" button posts a single-entry map through the same
    route. There is no second endpoint for it, because there is no second decision.

    Every move writes its own GROUP_WARNING_MUTED event through set_warning_muted(), the
    one writer of the column - so a warning cannot go quiet without the group's Activity
    Timeline saying who silenced it and when.
    """
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    shown = (request.get_json(silent=True) or {}).get('warnings')
    if not isinstance(shown, dict) or not shown:
        return jsonify({'error': 'warnings must be a non-empty object'}), 400
    unknown = [k for k in shown if k not in GROUP_WARNING_KINDS]
    if unknown:
        return jsonify({'error': f'Unknown warning kind "{unknown[0]}"'}), 400

    @retry_on_locked()
    def _save():
        g = db.session.get(ChannelGroup, group_id)
        moved = sum(1 for kind, is_shown in shown.items()
                    if set_warning_muted(g, kind, not is_shown))
        if moved:
            db.session.commit()
        return g, moved
    group, moved = _save()

    muted = group.muted_warning_set()
    return jsonify({'success': True, 'moved': moved,
                    'muted': [k for k in GROUP_WARNING_KINDS if k in muted]})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/guide-listings', methods=['POST'])
def set_group_guide_listings(group_id):
    """Pin the member whose listings fill this group's TV Guide row, or set it back to
    automatic. Body: {'channel_id': <member id> | null}.

    Display only - who records, fails over and gets health-checked is untouched. Written
    through set_guide_listings_member(), the column's one writer, which logs
    GROUP_GUIDE_LISTINGS_SET (dev/changelog/1116)."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    raw = (request.get_json(silent=True) or {}).get('channel_id')
    if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int)):
        return jsonify({'error': 'channel_id must be a channel id or null'}), 400
    if raw is not None and raw not in members_by_channel_id(group, [raw]):
        return jsonify({'error': 'That channel is not a channel of this merged channel'}), 400

    @retry_on_locked()
    def _save():
        g = db.session.get(ChannelGroup, group_id)
        channel = db.session.get(Channel, raw) if raw is not None else None
        moved = set_guide_listings_member(g, channel)
        if moved:
            db.session.commit()
        return moved
    moved = _save()
    return jsonify({'success': True, 'moved': moved,
                    **_guide_listings_ctx(db.session.get(ChannelGroup, group_id))})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/default-profile', methods=['POST'])
def set_group_default_profile(group_id):
    """Set the recording profile the record modal pre-selects for this group's guide row,
    or clear it. Body: {'profile_id': <recording profile id> | null}.

    A pre-selection only - the modal can still change it per recording. Written through
    set_default_profile(), the column's one writer, which logs GROUP_DEFAULT_PROFILE_SET
    (dev/changelog/1117)."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    raw = (request.get_json(silent=True) or {}).get('profile_id')
    if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int)):
        return jsonify({'error': 'profile_id must be a recording profile id or null'}), 400
    if raw is not None and db.session.get(RecordingProfile, raw) is None:
        return jsonify({'error': 'That recording profile no longer exists'}), 400

    @retry_on_locked()
    def _save():
        g = db.session.get(ChannelGroup, group_id)
        profile = db.session.get(RecordingProfile, raw) if raw is not None else None
        moved = set_default_profile(g, profile)
        if moved:
            db.session.commit()
        return moved
    moved = _save()
    return jsonify({'success': True, 'moved': moved,
                    **_default_profile_ctx(db.session.get(ChannelGroup, group_id))})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/delete', methods=['POST'])
def delete_group(group_id):
    """Dissolve the group. Its members are untouched: each keeps whatever guide row it
    had of its own, because grouping never took one away (dev/changelog/751). The group's
    own row goes with the group. This used to be a restore contract - Channel.in_guide
    doubled as "put this back as a row if the group dissolves" - and that second meaning
    is what made the column unreadable.

    A group is its health check's channel list (groups unification 3/4), and the check
    dies with the group - this is the ONE path that deletes an OnDemandTestJob: scheduler
    entry and ChannelTest rows via teardown_test_job(), then the row. Blocked only while
    the check is actively RUNNING, since cascading through a live test run isn't safe.

    Recordings take DESIGN-channel-groups-model.md 15.1's split, the same one the
    participation switch takes, because dissolving the group is strictly the more
    destructive action of the two (dev/changelog/763):

    - **A capture under way refuses the delete outright**, with no confirm that
      overrides it. Foreign keys are off, so the delete would otherwise succeed and
      leave Recording.group_id dangling - and failover_group_member() reads that as
      "no group" and stops failing over, silently, mid-recording.
    - **Scheduled recordings are named, then cancelled** once the user confirms. They
      cannot survive the group: a SCHEDULED row pointing at a deleted group fires later
      and records with no member to resolve.

    The gate runs before the closure below and the scheduler work after it, so the
    retried unit is the database write alone."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404
    job = group.check
    if job is not None and job.status == OD_JOB_STATUS_RUNNING:
        return jsonify({'error': f'Health check "{job.name}" still running - stop before deleting this merged channel'}), 409

    live = group_live_recordings(group)
    if live:
        return _live_recording_refusal(group, live[0], 'Deleting the merged channel')
    scheduled = group_scheduled_recordings(group)
    if scheduled and not (request.get_json(silent=True) or {}).get('confirm'):
        return jsonify({
            'error': 'This merged channel has scheduled recordings that would be cancelled.',
            'confirm_required': {
                'group_name': group.name,
                'scheduled_count': len(scheduled),
                'scheduled': [{'recording_id': r.id, 'name': r.name,
                               'start': format_local(r.start_time, style='clock',
                                                     none_value='an unknown time')}
                              for r in scheduled[:5]],
            },
        }), 409

    cancelled = dissolve_group(group_id)
    return jsonify({'success': True, 'cancelled_recordings': len(cancelled)})


def dissolve_in_unit(g, said):
    """Take a merged channel down inside the caller's own unit, without committing: cancels
    what is still scheduled on it, deletes the check it still holds, its memberships and the
    row, and everything elsewhere that names it. `said` is what each channel's timeline says
    happened. Returns (cancelled recording ids, screenshot paths, PiP rows) for
    after_dissolve(), which the caller runs once its commit has landed. Shared by
    dissolve_group() and the move to a channel collection, which repoints the check first
    (app/group_moves.py), so the two teardowns cannot differ."""
    cancelled = cancel_scheduled_recordings(group_scheduled_recordings(g), f'Merged channel "{g.name}" was deleted.')
    screenshot_paths = []
    if g.check is not None:
        screenshot_paths = teardown_test_job(g.check)
        db.session.delete(g.check)
    members = member_channels(g.memberships)
    for ch in members:
        db.session.add(ChannelEvent(channel_id=ch.id, event_type=CHANNEL_UNGROUPED, detail=said))
    pip_rows = pip_channels.detach_refs(PIP_SOURCE_GROUP, [g.id])
    # Group ids are reused: its place on the IPTV output and its id in a login's channel
    # list go with it (dev/changelog/1797).
    forget_items(feed_ids=[output_feed.feed_id_for_group(g.id)])
    # And its place in every channel collection (DESIGN-output-feed.md 17.12).
    channel_collections.forget_groups([g.id])
    db.session.delete(g)  # membership rows go via the delete-orphan cascade
    # After the group delete, not before it: the memberships that protect these
    # channels only stop existing when that cascade flushes, and a recompute run one
    # line earlier would still see them and leave every deferred hide deferred.
    channel_hiding.recompute([ch.id for ch in members])
    return cancelled, screenshot_paths, pip_rows


def after_dissolve(group_id, undo):
    """What a taken-down merged channel leaves to do once its commit has landed: `undo` is
    dissolve_in_unit()'s answer."""
    cancelled, screenshot_paths, pip_rows = undo
    from ..recorder import delete_files
    delete_files(screenshot_paths)
    deregister_cancelled_recordings(cancelled)
    # The group is gone, so an alert saying its guide row cannot record names a row that
    # no longer exists - and its deep link would 404 (dev/changelog/933).
    resolve_broken_guide_row(group_id)
    # Nothing is left for a kept-for-a-recording alert to be about (dev/changelog/1839).
    dismiss_open_alerts(GROUP_DELETE_HELD, delete_alert_source(group_id))
    pip_channels.refresh_detached(pip_rows, 'merged channel')


def dissolve_group(group_id, ungrouped='Merged channel "{group_name}" was deleted'):
    """delete_group's write half, for a caller that has already asked its two questions: no
    check RUNNING and no capture under way on the group. Cancels what is still scheduled on
    it, deletes the check, the memberships and the group, then unlinks the check's
    screenshots and deregisters the cancelled recordings once that has committed. Returns
    the cancelled recording ids. Shared with Delete the examples (app/examples.py) and the
    delete-date sweep (channel_groups.delete_due_groups()); `ungrouped` is what each member's
    timeline says happened."""
    @retry_on_locked()
    def _delete():
        g = db.session.get(ChannelGroup, group_id)
        undo = dissolve_in_unit(g, ungrouped.format(group_name=g.name))
        db.session.commit()
        return undo

    undo = _delete()
    after_dissolve(group_id, undo)
    return undo[0]


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/collection', methods=['GET', 'POST'])
def group_to_collection(group_id):
    """Move a merged channel, or its test-only channels, to a channel collection
    (app/group_moves.py, DESIGN-collections.md 7.3). GET is what the move would do, for the
    dialog. POST {'kind': 'all' | 'test_only', 'name'} does it, and answers with the
    collection's address. `kind` is what the person was shown: one that no longer fits is
    refused rather than read as the other move."""
    from .. import group_moves
    try:
        if request.method == 'GET':
            return jsonify({'success': True, **group_moves.preview(group_id)})
        data = request.get_json(silent=True) or {}
        kind, name = data.get('kind'), data.get('name')
        if not isinstance(name, str):
            return jsonify({'error': 'Send the name as text'}), 400
        if kind == group_moves.MOVE_ALL:
            done = group_moves.move_group(group_id, name)
        elif kind == group_moves.MOVE_TEST_ONLY:
            done = group_moves.split_group(group_id, name)
        else:
            return jsonify({'error': "kind must be 'all' or 'test_only'"}), 400
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    return jsonify({'success': True, **done,
                    'url': url_for('channel_collections.collection_page', collection_id=done['id'])})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/clone', methods=['POST'])
def clone_group(group_id):
    """Clone a group's membership into a new group (DESIGN.md §14.5). `channel_ids` lets
    the caller narrow the copy, so a prune flow clones only the surviving set the user
    picked rather than cloning-then-pruning."""
    src = db.session.get(ChannelGroup, group_id)
    if src is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name or len(name) > 255:
        return jsonify({'error': 'Merged channel name is required (max 255 characters)'}), 400
    if group_name_conflict(name):
        return jsonify({'error': name_taken_text(name)}), 409
    strategy = data.get('format_strategy') or src.format_strategy
    if strategy not in GROUP_FORMAT_STRATEGIES:
        return jsonify({'error': f'Unknown format strategy "{strategy}"'}), 400

    src_channels = member_channels(src.memberships)
    requested_ids = data.get('channel_ids')
    if requested_ids is not None:
        keep = set(requested_ids)
        src_channels = [ch for ch in src_channels if ch.id in keep]
    if not src_channels:
        return jsonify({'error': 'A merged channel needs at least one channel'}), 400

    # Group settings the Create-group modal sets at creation time (dev/changelog/322).
    # All optional - a plain clone passes none of them. Deliberately no format warning
    # here: a clone's members all start with Recording off (14), so the copy records from
    # nobody and the format question belongs to its promotion, exactly as create_group
    # reasons (dev/changelog/1077).
    in_guide = bool(data.get('in_guide'))
    fmt_res = (data.get('format_resolution') or '').strip() or None
    fmt_fps = data.get('format_fps')
    fmt_fps = int(fmt_fps) if str(fmt_fps or '').strip().isdecimal() else None
    if (fmt_res is None) != (fmt_fps is None):
        return jsonify({'error': 'A manual merged channel format needs both a resolution and a frame rate'}), 400

    channel_ids = [ch.id for ch in src_channels]
    # A stored format lock belongs to `manual` and to nothing else
    # (DESIGN-channel-groups-model.md 16.2). Every other strategy either writes the lock
    # itself or does not read one, so a pin carried in under one of them would filter
    # members on a format nothing chose while the group's own settings card named a
    # different rule - and nothing would ever clear it. Refused rather than stored, and
    # reported rather than silently dropped.
    pin_refused = False
    if (fmt_res is not None or fmt_fps is not None) and strategy != GROUP_FORMAT_MANUAL:
        fmt_res, fmt_fps, pin_refused = None, None, True
    # 15's invariant applies to a clone exactly as it does to a switch. A clone's members
    # take the model defaults - Recording OFF on every one of them (14) - so a clone that
    # honored in_guide would land a guide row with nothing behind it at the moment of
    # creation. The copy is made out of the guide and the caller is told to promote it,
    # which is the walkthrough's job and asks the format question properly.
    guide_refused = in_guide

    # The clone's own check is minted with it, like every group's. `copy_schedule` carries
    # the source check's profile and, when the source's schedule is live, its schedule
    # over too (dev/changelog/1077). A paused or absent schedule is not copied - the copy
    # then has a check with no schedule, and the response says so.
    copy_schedule = bool(data.get('copy_schedule'))
    src_check = src.check
    profile_id = src_check.profile_id if (copy_schedule and src_check is not None) else None
    sched = None
    if copy_schedule and src_check is not None and schedule_is_live(src_check):
        sched = {'recurring': src_check.recurring,
                 'use_window': src_check.recur_use_window,
                 'recur_day': src_check.recur_day,
                 'recur_hour': src_check.recur_hour,
                 'recur_minute': src_check.recur_minute,
                 'scheduled_start_time': src_check.scheduled_start_time}
        if not sched['recurring'] and (sched['scheduled_start_time'] is None
                                       or sched['scheduled_start_time'] <= datetime.utcnow()):
            sched = None

    @retry_on_locked()
    def _clone():
        # The one builder every group goes through: memberships in position order with
        # the model's participation defaults (a clone is not a promotion, so Recording
        # starts off on every member), CHANNEL_GROUPED events, the hiding recompute and
        # the group's check, in one commit. Out of the TV Guide - only one group can be
        # the guide row for a set of channels, and a clone has nothing to record from.
        group = build_group_with_members(
            name, channel_ids, strategy, profile_id=profile_id,
            cloned_from_group_id=src.id, cloned_from_name=src.name,
            format_resolution=fmt_res, format_fps=fmt_fps)
        db.session.commit()
        return group.id
    new_id = _clone()

    group = db.session.get(ChannelGroup, new_id)
    # Outside the commit closure on purpose: it is its own read-modify-write unit and
    # must not be re-run by a retry of the create above.
    evaluate_and_reconcile_group(group)
    if sched is not None:
        from .channel_tests import apply_job_schedule
        apply_job_schedule(group.check, sched, OD_JOB_STATUS_QUEUED)
    return jsonify({'success': True, 'group_id': group.id, 'group_name': group.name,
                    'format_strategy': strategy,
                    # Reported, not silently dropped: the caller asked for a guide row and
                    # did not get one, and product principle 1 says the reason belongs on
                    # a surface rather than in a log line nobody reads. Same for a format
                    # pin the clone's strategy has no standing to hold, and for a schedule
                    # that was asked for and could not be copied.
                    'guide_refused': guide_refused,
                    'format_pin_refused': pin_refused,
                    'schedule_copied': sched is not None,
                    'profile_copied': profile_id is not None,
                    'detail_url': url_for('channel_groups.group_detail', group_id=group.id)})


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/clone-info', methods=['GET'])
def clone_info(group_id):
    """Seed data for the unified Clone modal (clone-modal.js) - one canonical shape so
    the list page and every detail page's kebab feed the same modal identically instead
    of each hand-building its own ad hoc payload (dev/changelog/542).

    `channel_settings` is always present - every group has guide and format settings
    (dev/changelog/741) - and `check` carries the group's one check's profile and
    schedule, which the clone route copies when its copy-schedule option is sent.
    `schedule_live` says whether that schedule will actually fire, which is the only
    thing the clone route can carry over and therefore what the modal's copy-schedule
    option defaults to.

    The old "has schedule" key is gone (dev/changelog/1078). It meant "a check is
    attached to this group at all", which every group now satisfies, while _check_ctx
    above spelled that same name "runs on a schedule rather than being a one-off" - one
    name, two meanings, in two payloads of this one file.

    A backticked lowercase name in this docstring is a field of the response, and
    tests/test_clone_modal.py checks that it still is one."""
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    memberships = list(group.memberships)
    channels = member_channels(memberships)
    channel_ids = [ch.id for ch in channels]
    latest = _latest_tests_by_channel(channel_ids, for_job_id=ANY_JOB)
    participating_ids = participating_member_ids(group, memberships)
    off_tooltip = (_RECORDING_OFF_TOOLTIP if participation_is_recording(group)
                   else _TEST_DISABLED_TOOLTIP)
    channel_payload = [
        _member_ctx(ch, latest,
                    None if ch.id in participating_ids else off_tooltip,
                    is_best=False)
        for ch in channels
    ]

    channel_settings = {
        'in_guide': group.in_guide,
        'format_mode': 'manual' if (group.format_resolution and group.format_fps) else 'auto',
        'format_resolution': group.format_resolution,
        'format_fps': group.format_fps,
        'format_strategy': group.format_strategy,
        # Whether the source records from anybody, which is what decides whether its
        # format settings mean anything to copy (dev/changelog/1077).
        'records': participation_is_recording(group, memberships),
    }

    job = group.check
    check_payload = None
    if job is not None:
        ct_cfg = load_config().get('channel_testing', {})
        check_payload = {
            'job_id': job.id,
            'profile_id': job.profile_id,
            'schedule': _schedule_ctx(job, ct_cfg),
            'schedule_live': schedule_is_live(job),
        }

    return jsonify({
        'id': group.id, 'name': group.name,
        'channels': channel_payload,
        'channel_settings': channel_settings,
        'check': check_payload,
    })


@channel_groups_bp.route('/api/channel-groups/<int:group_id>/record-context', methods=['GET'])
def group_record_context(group_id):
    """What the shared scheduling modal has to say out loud about a GROUP target
    (`templates/_record_modal.html`, `static/js/guide.js::openModal`, dev/changelog/904).

    A group-backed recording does not record "the group" - it records one member, chosen
    at record-start time by the format lock and the health score, and it can hand off to
    another member mid-run. Every one of those decisions was already made and logged; the
    modal was simply the one surface that never mentioned them, so scheduling against a
    group looked identical to scheduling a single channel while quietly meaning something
    else. Product principle 1 - the app says what it is about to do on your behalf.

    Answered fresh per Record click rather than carried on the row payload, and that is the
    point: `Recording.channel_id` is stamped when the recording is created and RE-RESOLVED
    at start (`app/recorder.py::start_recording`), so the stamped member is provisional and
    an Edit opened days later would otherwise name a channel the recorder has already
    stopped preferring.

    `serving` is null when nothing is eligible - a group with no recording-enabled member.
    The modal says so rather than falling silent; a group that cannot produce a file is
    exactly the state the user must not have to infer.

    `format_override` is the lock's zero-survivors case (DESIGN-channel-groups-model.md
    15.2): the recording will run anyway, off the group's locked format. It has always been
    disclosed three times, but every one of them lands at or after record start - this is
    the only one the user sees while the choice to schedule is still theirs.

    Read-only, one group, no per-row work.
    """
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        return jsonify({'error': 'Merged channel not found'}), 404

    memberships = list(group.memberships)
    cfg = load_config()
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    latest = _latest_tests_by_channel([m.channel_id for m in memberships], for_job_id=ANY_JOB)
    choice = serving_member(group, latest, streak_threshold=streak_threshold,
                            blocked_account_ids=blocked_account_ids_now())
    serving = choice.member
    counts = channel_counts([group.id])[group.id]

    return jsonify({
        'success': True,
        'group': {'id': group.id, 'name': group.name},
        'serving': None if serving is None else {
            'id': serving.id,
            'name': serving.name,
            'account_name': serving.account.name if serving.account else '',
        },
        'member_count': counts.channels,
        'recording_member_count': counts.recording,
        'format_override': choice.selection.override,
        # Named only when the lock actually filtered. A strategy that follows the data has
        # no lock to show, and showing the last key it derived would read as a setting the
        # user made (dev/changelog/762).
        'locked_format': (format_label(choice.selection.reference)
                          if choice.selection.reference else ''),
    })


# ── Suggest-duplicates helper ───────────────────────────────────────────────

@channel_groups_bp.route('/api/channel-groups/suggest')
def suggest():
    """Candidates likely to be the same logical channel as the seed. Seed with
    ?channel_id=N, or ?group_id=N (union of suggestions across all members)."""
    channel_id = request.args.get('channel_id', type=int)
    group_id = request.args.get('group_id', type=int)

    group = None
    if channel_id:
        seed = db.session.get(Channel, channel_id)
        if seed is None:
            return jsonify({'error': 'Channel not found'}), 404
        seed_channels = [seed]
    elif group_id:
        group = db.session.get(ChannelGroup, group_id)
        if group is None:
            return jsonify({'error': 'Merged channel not found'}), 404
        seed_channels = member_channels(group.memberships)
        if not seed_channels:
            return jsonify({'results': []})
    else:
        return jsonify({'error': 'channel_id or group_id required'}), 400

    all_channels = Channel.query.all()
    latest_by_channel = _latest_tests_by_channel([c.id for c in all_channels])
    cfg = load_config()
    # A guide id the provider put on unrelated channels, or one the user stopped using, is
    # no evidence two channels are one. Asked once, of the channels carrying a seed's id.
    from .. import epg_sources
    seed_epg_ids = {(c.epg_channel_id or '').strip() for c in seed_channels} - {''}
    epg_id_not_identity = epg_sources.provider_ids_not_identity(
        [c for c in all_channels if (c.epg_channel_id or '').strip() in seed_epg_ids],
        epg_sources.case_sensitive_matching(cfg))

    # The reference format every candidate is classified against - lock-aware for a group
    # (group_reference_key: locked format, else best active member), or the single seed's
    # own format for the Browse-tab channel seed. Classifying against ONE reference is what
    # keeps a 720p candidate from reading "same format" just because it matches one of a
    # mixed group's 720p members.
    if group is not None:
        streak_threshold = cfg.get('channel_testing', {}).get(
            'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
        ref_key = group_reference_key(group, list(group.memberships), latest_by_channel,
                                      streak_threshold)
    else:
        ref_key = format_key(latest_by_channel.get(seed_channels[0].id))

    # Union candidates across all seeds, keeping the strongest match reason AND the
    # best (most-confident) format status seen from any seed.
    best = {}   # channel_id -> {'ch', 'reason', 'status'}
    for seed in seed_channels:
        for ch, reason, status in suggest_candidates(
                seed, all_channels, latest_by_channel, reference_key=ref_key,
                epg_id_not_identity=epg_id_not_identity):
            cur = best.get(ch.id)
            if cur is None:
                best[ch.id] = {'ch': ch, 'reason': reason, 'status': status}
            else:
                if MATCH_REASON_STRENGTH[reason] < MATCH_REASON_STRENGTH[cur['reason']]:
                    cur['reason'] = reason
                if FORMAT_STATUS_STRENGTH[status] < FORMAT_STATUS_STRENGTH[cur['status']]:
                    cur['status'] = status

    seed_ids = {c.id for c in seed_channels}
    # A 'different' candidate is listed with a red "mismatch" badge and can be added like
    # any other: adding is never refused over format (dev/changelog/762, 1930).
    results = []
    for entry in best.values():
        ch, reason, status = entry['ch'], entry['reason'], entry['status']
        if ch.id in seed_ids:
            continue
        test = latest_by_channel.get(ch.id)
        results.append({
            'channel_id': ch.id,
            'channel_name': ch.name,
            'account_name': ch.account.name,
            'account_color': ch.account.color,
            'reason': reason,
            'format_status': status,
            'format': format_label(format_key(test)),
            'resolution': (test.resolution if test else None),
            'fps': (round(test.fps) if test and test.fps else None),
            'bitrate_kbps': (test.bitrate_kbps if test else None),
            'effective_score': effective_score(ch),
            'health_score': ch.health_score,
            'in_guide': ch.in_guide,
        })
    results.sort(key=lambda r: (FORMAT_STATUS_STRENGTH[r['format_status']],
                                MATCH_REASON_STRENGTH[r['reason']], -r['effective_score']))
    results = results[:100]
    # Provider-removed state for just the returned rows, batched - the same signal the
    # Remove Duplicates modal and the member table badge (dev/changelog/652, 1042). Marked,
    # never filtered or demoted: the user decides whether a dropped feed is still wanted.
    lifecycle_by_channel = lifecycle_states_for_channels(
        [best[r['channel_id']]['ch'] for r in results], load_config())
    for r in results:
        state, since = lifecycle_by_channel.get(r['channel_id'], (None, None))
        r['lifecycle'] = state
        r['lifecycle_date'] = since.strftime('%Y-%m-%d') if since else ''
    # Existing memberships (any kind) for just the returned rows, one batched query -
    # never a per-channel lazy load over the whole candidate set.
    result_ids = [r['channel_id'] for r in results]
    groups_by_channel = {}
    if result_ids:
        from ..channel_groups import memberships_of_channels_q
        rows = (memberships_of_channels_q(ChannelGroup.name)
                .join(ChannelGroup, ChannelGroupMember.group_id == ChannelGroup.id)
                .filter(Channel.id.in_(result_ids))
                .order_by(db.func.lower(ChannelGroup.name)).all())
        for cid, gname in rows:
            groups_by_channel.setdefault(cid, []).append(gname)
    for r in results:
        r['current_groups'] = groups_by_channel.get(r['channel_id'], [])
    different_count = sum(1 for r in results if r['format_status'] == 'different')
    return jsonify({
        'results': results,
        'seed_format': format_label(ref_key),
        'seed_format_known': ref_key is not None,
        'different_count': different_count,
    })
