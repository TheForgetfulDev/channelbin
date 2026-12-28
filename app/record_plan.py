"""What a recording will be, before it exists: the one planner, its schedule-time checks and the
one create path (dev/changelog/2320).

The website's Record and bulk schedule (routes/recordings.py), auto-record rules
(app/auto_rules.py), a league page's Record (app/sports_view.py) and a game's second recording
(app/sports_follow.py) all plan and create here, so none of them can record a program differently
from another. A route reads its request, calls this and answers; nothing here reads a request.

Every write is its own retry_on_locked unit, and no scheduler call runs inside one.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import NamedTuple

from . import db, fmt_utils, seat_moves
from .account_blocks import set_recording_blocks
from .accounts import normalize_url
from .channel_groups import (DEFAULT_FAILING_STREAK_THRESHOLD, format_eligible_members, is_member,
                             members_by_channel_id, pick_best_member, recording_members)
from .config import load_config
from .database import (
    Account, Channel, ChannelGroup, EPGEntry, Recording, RecordingEvent, RecordingProfile,
    RECORDING_CREATED, RECORDING_CREATED_AFTER_EVENT_START, RECORDING_REPLACED_OTHER,
    RECORDING_SOURCES, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_SCHEDULED,
    add_recording_event, detach_recording_references, recording_source,
)
from .db_utils import retry_on_locked
from .health_score import evaluate_and_alert_recording
from .recorder import end_capture_wait, game_members
from .scheduler import schedule_recording, unschedule_recording
from .tz_utils import format_local

BULK_OK = 'ok'
BULK_WARN = 'warn'      # overlaps something in time - proceedable
BULK_HARD = 'hard'      # overlaps on one account with too few connections - proceedable, loud
BULK_SKIP = 'skip'      # not created at all; `reason` says why


# ── Schedule-time checks ────────────────────────────────────────────────────

class _WindowSeats:
    """Who holds which provider seat across one window, as the schedule-time checks see it.

    The schedule-time twin of connection_limits' pools (account_blocks.account_pools()): an
    account with logins has one pool per login, sized by the login and taken in list order;
    one without has its own pool sized by `max_connections` or the global default. A login
    shared by two accounts is ONE pool, so the model takes in every account reachable through
    a shared login, not just the asked ones - two recordings on two accounts holding one
    single-seat login are one seat too many even though neither account is full on its own.

    Every overlapping SCHEDULED/IN_PROGRESS/PAUSED recording (and `pending`, the rest of a
    bulk schedule) is one commitment per distinct channel, seated greedily in start order on
    the first pool of its account with room. A commitment on the asked channel itself is left
    out of that channel's answer: same-channel overlap is a handoff, not a second seat. Any
    overlap counts as concurrent, as it always has - the check warns, record start decides
    (dev/changelog/854, 858). A fixed number of queries whatever the member count."""

    def __init__(self, account_ids, start_utc, stop_utc, exclude_recording_id=None,
                 pending=None, cfg=None):
        from .account_links import login_seats_for_accounts, login_siblings
        from .account_blocks import account_pools
        from .connection_limits import limit_for_account
        cfg = cfg if cfg is not None else load_config()
        default_max = cfg.get('accounts', {}).get('default_max_connections', 1)
        ids = {a for a in account_ids if a is not None}
        seats = login_seats_for_accounts(ids)
        frontier = {a for a in ids if seats.get(a)}
        while frontier:
            reached = {other for found in login_siblings(frontier).values() for other in found}
            frontier = reached - ids
            if frontier:
                seats.update(login_seats_for_accounts(frontier))
                ids |= frontier
        accounts = {a.id: a for a in Account.query.filter(Account.id.in_(ids)).all()} if ids else {}
        self.accounts = accounts
        self.limits = {a_id: limit_for_account(a, default_max, seats.get(a_id))
                       for a_id, a in accounts.items()}
        self.pools = {a_id: account_pools(a_id, seats.get(a_id), self.limits[a_id])
                      for a_id in accounts}

        rows = []
        if accounts:
            q = (Recording.query
                 .join(Channel, Recording.channel_id == Channel.id)
                 .filter(Channel.account_id.in_(set(accounts)),
                         Recording.status.in_([REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS,
                                               REC_STATUS_PAUSED]),
                         Recording.start_time < stop_utc,
                         Recording.stop_time > start_utc))
            if exclude_recording_id is not None:
                q = q.filter(Recording.id != exclude_recording_id)
            rows = q.all()
        #: [(account_id, channel_id, start, recording or pending dict)] in seating order.
        self.commitments = sorted(
            [(r.channel.account_id, r.channel_id, r.start_time, r) for r in rows]
            + [(p['account_id'], p['channel_id'], p['start'], p)
               for p in _pending_overlapping(pending, start_utc, stop_utc)
               if p['account_id'] in accounts],
            key=lambda c: (c[2], c[1]))

    def _sharing(self, account_id) -> set:
        """The accounts whose pools overlap `account_id`'s, itself included."""
        mine = {pool for pool, _ in self.pools.get(account_id, [])}
        return {a for a, pools in self.pools.items() if mine & {pool for pool, _ in pools}}

    def free_for(self, account_id, channel_id) -> bool:
        """Whether a recording on `channel_id` (on `account_id`) finds a seat in the window."""
        pools = self.pools.get(account_id)
        if pools is None:
            return True
        used, seen = {}, set()
        for owner, ch_id, _, _ in self.commitments:
            if ch_id == channel_id or ch_id in seen:
                continue
            seen.add(ch_id)
            for pool, size in self.pools.get(owner, []):
                if used.get(pool, 0) < size:
                    used[pool] = used.get(pool, 0) + 1
                    break
        return any(used.get(pool, 0) < size for pool, size in pools)

    def contenders(self, account_id, channel_id) -> list:
        """The commitments competing with a recording on `channel_id` for `account_id`'s
        seats: every one on an account sharing a pool with it, on another channel."""
        sharing = self._sharing(account_id)
        return [c[3] for c in self.commitments if c[0] in sharing and c[1] != channel_id]


def _check_account_connection_limit(account_id, new_channel_id, start_utc, stop_utc,
                                     exclude_recording_id=None, pending=None):
    """Return a dict {'message': str, 'conflicts': [...]} if scheduling new_channel_id
    from start_utc to stop_utc would find no free seat on this account; None if OK.

    Each entry in 'conflicts' describes one overlapping recording (id, channel_name,
    title, start_time/stop_time already formatted for display) so the caller can render
    a clickable link to it.

    Seats are counted the way record start counts them (_WindowSeats): per login when the
    account lists logins, so a recording on another account holding the same login takes a
    seat from this one too. Same-channel overlap is intentionally excluded - that's a
    handoff (old recording gracefully stopped when the new one starts), not a conflict.
    Recordings with channel_id=None (ad-hoc URL) can't be attributed to an account and are
    invisible to this check - an accepted gap.

    `pending` is recordings a bulk schedule is about to create alongside this one
    (_pending_overlapping()); they count exactly as a stored one would, or eight showings
    picked at once on a one-connection account would each pass alone (dev/changelog/1157).

    A non-None result used to be a hard 400 refusal; since dev/changelog/854 made the
    connection limit a hard ceiling enforced at record-start time, the schedule-time
    check has nothing left to protect by refusing, so callers now fold this into a
    soft, proceedable warning instead (dev/changelog/858;
    _pending_recording_warnings() below).
    """
    seats = _WindowSeats([account_id], start_utc, stop_utc,
                         exclude_recording_id=exclude_recording_id, pending=pending)
    account = seats.accounts.get(account_id)
    if account is None or seats.free_for(account_id, new_channel_id):
        return None
    limit = seats.limits[account_id]
    found = seats.contenders(account_id, new_channel_id)
    stored = [c for c in found if isinstance(c, Recording)]
    batch = [c for c in found if not isinstance(c, Recording)]
    conflicts = [
        {
            'recording_id': r.id,
            'channel_name': r.channel.name if r.channel else 'Unknown channel',
            'title': r.name,
            'start_time': format_local(r.start_time),
            'stop_time': format_local(r.stop_time),
        }
        for r in sorted(stored, key=lambda r: (r.channel.name if r.channel else '', r.start_time))
    ] + [_serialize_pending(p) for p in batch]
    names = sorted({c['channel_name'] for c in conflicts})
    others = sorted({seats.accounts[r.channel.account_id].name for r in stored
                     if r.channel.account_id != account_id}
                    | {seats.accounts[p['account_id']].name for p in batch
                       if p['account_id'] != account_id})
    shared = (f' Its login is shared with {fmt_utils.join_labels(others)}, so recordings '
              'there can take its connections.' if others else '')
    return {
        'message': (f'This would exceed "{account.name}"\'s connection limit ({limit}).{shared} '
                    f'Overlaps with recordings on: {", ".join(names)}.'),
        'conflicts': conflicts,
    }


def _overlap_conflicts(channel_id, group_id, start_utc, stop_utc, exclude_recording_id=None):
    """Every SCHEDULED/IN_PROGRESS/PAUSED recording whose window overlaps
    [start_utc, stop_utc), across every account - the general schedule-time overlap
    warning (dev/changelog/858). Unlike _check_account_connection_limit, this is not
    scoped to one account: two overlapping recordings on different accounts are
    exactly the case that used to pass in complete silence.

    Same-channel and same-group overlap is excluded: that is a graceful handoff (the
    earlier recording gracefully stops when the new one starts, or the group's serving
    member changes), not a conflict, and warning about it as one would misrepresent
    normal behavior. A recording with no channel of its own (an ad-hoc URL, or a group
    row that failed to resolve to any member) is never excluded by that rule and always
    counts as a conflict if its window overlaps.
    """
    q = Recording.query.filter(
        Recording.status.in_([REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED]),
        Recording.start_time < stop_utc,
        Recording.stop_time > start_utc,
    )
    if exclude_recording_id is not None:
        q = q.filter(Recording.id != exclude_recording_id)
    if channel_id is not None:
        q = q.filter(db.or_(Recording.channel_id.is_(None), Recording.channel_id != channel_id))
    if group_id is not None:
        q = q.filter(db.or_(Recording.group_id.is_(None), Recording.group_id != group_id))
    return q.all()


def _pending_overlapping(pending, start_utc, stop_utc):
    """The not-yet-created recordings of a bulk schedule whose window overlaps this one.

    Each is a dict of plain values ('channel_id', 'group_id', 'account_id', 'start',
    'stop', 'name', 'channel_name') - never a Recording, since none exists yet."""
    return [p for p in (pending or []) if p['start'] < stop_utc and p['stop'] > start_utc]


def _serialize_pending(p):
    """A pending bulk-schedule recording in the shape _serialize_overlap_conflicts() gives a
    stored one, with no recording id to link to and `in_batch` saying why."""
    return {
        'recording_id': None,
        'in_batch': True,
        'channel_name': p['channel_name'],
        'title': p['name'],
        'start_time': format_local(p['start']),
        'stop_time': format_local(p['stop']),
    }


def _serialize_overlap_conflicts(conflicts):
    def label(r):
        if r.channel:
            return r.channel.name
        if r.group:
            return r.group.name
        return 'Manual URL'

    return [
        {
            'recording_id': r.id,
            'channel_name': label(r),
            'title': r.name,
            'start_time': format_local(r.start_time),
            'stop_time': format_local(r.stop_time),
        }
        for r in sorted(conflicts, key=lambda r: (r.start_time, r.id))
    ]


def _pending_recording_warnings(channel_id, group_id, start_utc, stop_utc,
                                exclude_recording_id=None, pending_blocks=None,
                                pending=None, moves_when_full=False):
    """Every soft, proceedable schedule-time warning new_recording_json and
    edit_recording_json raise before committing a create/edit, in one place - the
    recording-scheduling counterpart to routes/channel_groups.py::_pending_warnings().
    Empty (proceed) when there is nothing to warn about; the caller skips calling this
    at all once the user has pressed Proceed anyway (`force`).

    Two independent warnings, both keyed so a caller can render either or both:
      - 'overlap_warning': any other overlapping recording, any account - see
        _overlap_conflicts() above.
      - 'connection_limit_warning': the narrower, same-account provider-connection-limit
        conflict _check_account_connection_limit() computes. Kept distinct rather than
        merged into the general list because it names a specific, different consequence
        (the provider connection ceiling) rather than just "something else is running
        then too" - a recording that trips it is very likely also present in
        'overlap_warning', and that is fine, the two answer different questions.

    `pending` is the rest of a bulk schedule (_pending_overlapping()), counted in both
    warnings under the same same-channel / same-group handoff rule as a stored recording.

    `moves_when_full` (_moves_when_full()) adds MOVE_WHEN_FULL_NOTE to the connection and block
    warnings of a single-channel recording, whose start may move it (app/seat_moves.py). The
    auto-record planner leaves it False: its own seat choice reads these messages as the reason
    a channel was passed over.
    """
    if channel_id is None:
        return {}
    warnings = {}

    overlaps = _overlap_conflicts(channel_id, group_id, start_utc, stop_utc, exclude_recording_id)
    batch = [p for p in _pending_overlapping(pending, start_utc, stop_utc)
             if p['channel_id'] != channel_id
             and (group_id is None or p['group_id'] != group_id)]
    if overlaps or batch:
        n = len(overlaps) + len(batch)
        warnings['overlap_warning'] = {
            'message': f'Overlaps {n} other scheduled {fmt_utils.plural(n, "recording")}.',
            'conflicts': (_serialize_overlap_conflicts(overlaps)
                          + [_serialize_pending(p) for p in batch]),
        }

    ch = db.session.get(Channel, channel_id)
    if ch is not None:
        limit_conflict = _check_account_connection_limit(
            ch.account_id, channel_id, start_utc, stop_utc,
            exclude_recording_id=exclude_recording_id, pending=pending)
        if limit_conflict:
            warnings['connection_limit_warning'] = limit_conflict
        block_warning = _account_block_warning(ch, group_id, start_utc, stop_utc,
                                               exclude_recording_id, pending_blocks)
        if block_warning:
            warnings['account_block_warning'] = block_warning
        if moves_when_full and group_id is None:
            for key in ('connection_limit_warning', 'account_block_warning'):
                if key in warnings:
                    warnings[key]['message'] += ' ' + MOVE_WHEN_FULL_NOTE

    return warnings


def _account_block_warning(ch, group_id, start_utc, stop_utc, exclude_recording_id,
                           pending_blocks):
    """The account this recording would record from is blocked for some of its window
    (app/account_blocks.py). Asked only when there is nowhere else to go - a single channel,
    or a group whose every recording member is blocked then - since a group with an unblocked
    member simply records from that one. Counts the blocks this very request is setting, so
    "block the account I am recording from" is caught before it is saved."""
    from .account_blocks import blocked_account_ids, blocks_overlapping
    if group_id is not None:
        group = db.session.get(ChannelGroup, group_id)
        accounts = {m.account_id for m in recording_members(group.memberships)} if group else set()
    else:
        accounts = {ch.account_id}
    accounts.discard(None)
    if not accounts:
        return None
    blocked = blocked_account_ids(accounts, start=start_utc, stop=stop_utc,
                                  pending=pending_blocks,
                                  exclude_recording_id=exclude_recording_id)
    if blocked != accounts:
        return None
    windows = blocks_overlapping(start_utc, stop_utc, accounts, exclude_recording_id)
    names = sorted(a.name for a in Account.query.filter(Account.id.in_(accounts)).all())
    whole = (bool(pending_blocks) and set(pending_blocks) >= accounts) or any(
        b.start <= start_utc and b.stop >= stop_utc for b in windows)
    subject = ('this channel\'s account' if group_id is None
               else 'every account this merged channel can record from')
    return {'message': (
        f'{subject[0].upper()}{subject[1:]} ({", ".join(names)}) is blocked for '
        + ('all' if whole else 'part') + ' of this window. The recording waits for the '
        'block to end and records what is left'
        + (', so as things stand it will not record anything.' if whole else '.'))}


def _moves_when_full(cfg, profile_id, own, program=True):
    """Whether a single-channel recording with this profile and its own answer `own` (None =
    inherit) would move off a full account at start - what the schedule-time warnings say.
    Never for one with no guide listing (`program` False): there is nothing to match it on."""
    if not program:
        return False
    if own is not None:
        return own
    profile = db.session.get(RecordingProfile, profile_id) if profile_id is not None else None
    return seat_moves.move_allowed(cfg, profile)


#: Said after a connection or block warning on a single-channel recording that will move.
MOVE_WHEN_FULL_NOTE = ('If the account still has no connection free when the recording starts, '
                       'the recording moves to another channel with this program on an account '
                       'that has one, if there is one.')


def _members_committed_in_window(members, start_utc, stop_utc, exclude_recording_id=None,
                                 pending=None):
    """Of `members`, the channel ids _check_account_connection_limit() would refuse.

    The schedule-time counterpart to recorder._busy_account_channel_ids(). Live slot
    occupancy answers "can this start right now"; a recording scheduled for tomorrow
    evening needs the same question asked of *its own window*, which is the overlap the
    limit check above already computes. Same model (_WindowSeats), so the two cannot
    disagree: only SCHEDULED/IN_PROGRESS/PAUSED recordings count, distinct channels are the
    unit, seats are per login, and a member's own channel is excluded because same-channel
    overlap is a handoff.

    One model over every member account - the limit check runs per candidate and would
    otherwise re-read the config and re-query per member (CLAUDE.md, no hidden I/O in
    per-row loops).
    """
    account_ids = {ch.account_id for ch in members if ch.account_id is not None}
    if not account_ids:
        return set()
    seats = _WindowSeats(account_ids, start_utc, stop_utc,
                         exclude_recording_id=exclude_recording_id, pending=pending)
    return {ch.id for ch in members
            if ch.account_id in seats.accounts and not seats.free_for(ch.account_id, ch.id)}


def _listing_provider_channel_id(entry):
    """The provider channel a guide listing is of, which is what a recording keeps as its source
    (Recording.source_provider_channel_id, dev/changelog/2044). An event channel's stand-in
    listing names the row it was read from, so that row's provider channel is asked (one query);
    None when it has none."""
    from .provider_channels import of_rows
    if isinstance(entry, EPGEntry):
        return entry.provider_channel_id
    return of_rows([entry.channel_id]).get(entry.channel_id)


def _listing_of(source, of_stream=None):
    """The listing a recording is (or will be) made from, in the shape recorder.game_members()
    reads: `source` is the guide entry at schedule time, or the recording itself at an edit.
    `of_stream` is the listing's provider channel when the caller already has it (a plan over many
    showings holds each one's row), which saves a stand-in listing its lookup."""
    if isinstance(source, Recording):
        return source
    return SimpleNamespace(id=None, source_provider_channel_id=of_stream or _listing_provider_channel_id(source),
                           program_start_time=source.start_time, program_title=source.title)


def _resolve_group_member(group, channel_id, start_utc, stop_utc, streak_threshold,
                          exclude_recording_id=None, pending_blocks=None, pending=None,
                          listing=None, cfg=None):
    """The member a group-backed recording should be stamped with for [start_utc, stop_utc).

    Returns (channel_id, reason). The supplied `channel_id` is kept (reason None) unless it
    is genuinely unusable in this window - not a recording-enabled member, outside the
    format lock, on an account already committed then, showing another game than the one
    `listing` is of, or kept off that game by a person - so a schedule that would have gone
    through is never quietly moved to a different feed. `listing` (_listing_of()) is asked the question record start asks,
    recorder.game_members(): a group of local stations shows each city's own game, and the
    member named before the start should be one that shows this one (dev/changelog/1758).
    No member showing it is an override, never a skip: the stamp is then chosen as if no
    game were known, and record start says so when it comes to it. Otherwise the best member on
    an uncommitted account wins, and `reason` says why the supplied one was passed over.
    A channel kept off the game, and one like it, is left out as record start leaves it out
    (recorder._pick_group_start()): used before the recording would wait, the ones alike first.
    Every account committed is an override, never a skip: the supplied member is kept if
    it is one, else the plain best member is taken. (None, None) only when the group has
    no member to stamp and nothing usable was supplied.

    Shared by create and edit so the two cannot disagree (dev/changelog/855, 1025).
    """
    from .routes.channel_tests import _latest_tests_by_channel
    from .account_blocks import blocked_account_ids
    from .recording_copies import kept_off_for, like_marked_for
    enabled = recording_members(group.memberships)
    latest_by_channel = _latest_tests_by_channel([ch.id for ch in enabled])
    # Members showing another game come out before the format lock, as at record start, so
    # its zero-survivors override never counts one.
    by_game = game_members(listing, enabled) if listing is not None else None
    in_game = by_game.members if by_game is not None and by_game.members else enabled
    kept_off = kept_off_for(listing) if listing is not None else frozenset()
    like = like_marked_for(listing, enabled, cfg) if listing is not None else frozenset()
    # A member on an account blocked in this window is as unusable as one on a full
    # account - including a block this same request is setting (dev/changelog/1151). Only
    # the stamp: record start re-decides against the blocks as they stand then.
    blocked = blocked_account_ids({ch.account_id for ch in in_game}, start=start_utc,
                                  stop=stop_utc, pending=pending_blocks,
                                  exclude_recording_id=exclude_recording_id)
    known = by_game is not None and bool(by_game.members)
    shows_other = dict((ch.id, what) for ch, what in by_game.skipped) if known else {}
    # Format lock filters, health score ranks (DESIGN-channel-groups-model.md 5). Asked first
    # without the members left out for the game, then with them, until one has a connection.
    first = None
    for left_out in dict.fromkeys((kept_off | like, kept_off, frozenset())):
        pool = [ch for ch in in_game if ch.id not in left_out]
        no_guide = set()
        if known and pool:
            # In record start's order: blocked members drop out first, then a member whose
            # guide shows the game goes ahead of one with no guide. A blocked member stays a
            # candidate here so the stamp can say its account is blocked.
            free = [ch for ch in pool if ch.account_id not in blocked] or pool
            no_guide = {ch.id for ch in free} - {ch.id for ch in by_game.preferred(free)}
            pool = [ch for ch in pool if ch.id not in no_guide]
        active = format_eligible_members(group, pool, latest_by_channel).members if pool else []
        committed = _members_committed_in_window(
            active, start_utc, stop_utc, exclude_recording_id=exclude_recording_id,
            pending=pending)
        committed |= {ch.id for ch in active if ch.account_id in blocked}
        first = first or (active and (active, committed, left_out, no_guide)) or None
        if any(ch.id not in committed for ch in active):
            break
    else:
        # None has: the recording waits, on what it would have started from.
        active, committed, left_out, no_guide = first or ([], set(), frozenset(), set())

    supplied_is_member = (channel_id is not None
                          and channel_id in members_by_channel_id(group, [channel_id]))
    active_ids = {ch.id for ch in active}
    if supplied_is_member and channel_id in active_ids and channel_id not in committed:
        return channel_id, None

    if not supplied_is_member:
        reason = 'it is no longer a channel of this merged channel'
    elif channel_id not in {ch.id for ch in enabled}:
        reason = 'it is no longer enabled for recording in this merged channel'
    elif channel_id in left_out:
        reason = ('you kept it off this game' if channel_id in kept_off
                  else 'it is like a channel you marked for this game')
    elif channel_id in shows_other:
        reason = (f'its guide shows {shows_other[channel_id]} at this time, not '
                  f'{by_game.game}')
    elif channel_id in no_guide:
        reason = (f'its guide does not say what it shows at this time, and another channel\'s '
                  f'shows {by_game.game}')
    elif channel_id not in active_ids:
        reason = "it does not match the merged channel's format lock"
    elif _account_of(active, channel_id) in blocked:
        reason = 'its account is blocked in this window'
    else:
        reason = 'its account has no free connection in this window'

    member = pick_best_member(active, latest_by_channel, exclude_ids=committed,
                              streak_threshold=streak_threshold)
    if member is None and supplied_is_member and not (channel_id in shows_other
                                                      or channel_id in no_guide
                                                      or channel_id in left_out):
        return channel_id, None
    if member is None:
        # Nothing on an uncommitted account and nothing supplied to fall back on: stamp
        # the plain best member and let the limit check speak to it.
        member = pick_best_member(active, latest_by_channel, streak_threshold=streak_threshold)
    if member is None:
        return None, None
    return member.id, reason


def _account_of(members, channel_id):
    return next((ch.account_id for ch in members if ch.id == channel_id), None)


# ── The planner ─────────────────────────────────────────────────────────────

def _plan_bulk_schedule(items, profile_choice, cfg, skip_overlapped=True, rows=None):
    """One plan per requested showing, in request order - what would be created and what
    each one would be warned about.

    Every showing is judged against the recordings already stored AND the showings before
    it in this same request (`pending`), so eight overlapping picks on a one-connection
    account are seven hard warnings rather than eight clean rows. Each plan carries its
    private create arguments under '_create'; bulk_plan_payload() strips them.

    `skip_overlapped=False` turns off the "Already scheduled / Already being recorded" skip,
    for auto-record rules only (DESIGN-autoschedule.md §4.3). That state comes from
    match_recording(), an overlap test against a recording's PADDED window, so a padded
    neighbor on the same channel reads as this program and a race starting inside the
    previous race's post-padding would never be recorded. A rule judges identity and full
    coverage itself, and a partial overlap is a handoff, exactly as for a person's
    recordings. The person-facing bulk scheduler keeps the skip.

    `rows` ({EPG id: channel id}) plans a showing on another account's row of its provider
    channel than the one its listings stand on: a game's showing whose lead row a "this
    copy only" answer keeps off the game (auto_rules._stand_off_kept_rows()). A row of
    another provider channel is ignored. Never read from a request."""
    from .accounts import default_profile_for
    from .channel_search_rows import (
        REC_STATE_PAST, REC_STATE_RECORDING, REC_STATE_SCHEDULED,
        _record_state, _recordings_for)
    from .database import Tag
    from .tz_utils import get_display_tz

    now = datetime.utcnow()
    epg_ids = [epg_id for epg_id, _ in items]
    entries = {e.id: e for e in EPGEntry.query.filter(EPGEntry.id.in_(epg_ids)).all()}
    # {provider channel id: the row its listings stand on}: a showing is its provider
    # channel's, scheduled on the lead carrier, and the carrier is chosen again at the start
    # (dev/changelog/2039, 2033).
    from .provider_channels import lead_rows
    channels = lead_rows({e.provider_channel_id for e in entries.values()})
    recordings = _recordings_for(list(entries.values()), channels) if skip_overlapped else {}
    group_ids = {g for _, g in items if g is not None}
    groups = ({g.id: g for g in ChannelGroup.query.filter(ChannelGroup.id.in_(group_ids)).all()}
              if group_ids else {})
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    tags_by_name = {t.name: t for t in Tag.query.all()}
    tz = get_display_tz()
    ctx = SimpleNamespace(now=now)

    plans, pending, seen = [], [], set()
    for epg_id, group_id in items:
        plan = {'epg_id': epg_id, 'group_id': group_id, 'verdict': BULK_SKIP,
                'reason': None, 'warnings': {}}
        plans.append(plan)
        if epg_id in seen:
            plan['reason'] = 'Listed twice - scheduled once.'
            continue
        seen.add(epg_id)
        entry = entries.get(epg_id)
        ch = channels.get(entry.provider_channel_id) if entry is not None else None
        if entry is None or ch is None:
            plan['reason'] = 'This showing is no longer in the guide data.'
            continue
        if rows and rows.get(epg_id) not in (None, ch.id):
            other = db.session.get(Channel, rows[epg_id])
            if other is not None and other.provider_channel_id == entry.provider_channel_id:
                ch = other
        plan.update(title=entry.title or ch.name, sub_title=entry.sub_title or '',
                    channel_name=ch.name, program_start=_iso_utc(entry.start_time),
                    program_stop=_iso_utc(entry.stop_time))

        state = _record_state(entry, recordings.get(epg_id), ctx)
        if state == REC_STATE_RECORDING:
            plan['reason'] = 'Already being recorded.'
            continue
        if state == REC_STATE_SCHEDULED:
            plan['reason'] = 'Already scheduled.'
            continue
        if state == REC_STATE_PAST:
            plan['reason'] = 'Already over.'
            continue

        group = None
        if group_id is not None:
            group = groups.get(group_id)
            if group is None or not is_member(group, ch):
                plan['reason'] = 'This showing is not on a channel of that merged channel.'
                continue
            plan['group_name'] = group.name

        profile = (default_profile_for(ch, group) if profile_choice == 'default'
                   else profile_choice)
        start, stop = _padded(entry, profile)

        target_id = ch.id
        if group is not None:
            # The same resolver the record modal's group path uses, counting this request's
            # earlier picks, so a multi-account group rolls onto an account with room.
            resolved, _reason = _resolve_group_member(
                group, ch.id, start, stop, streak_threshold, pending=pending,
                listing=_listing_of(entry, ch.provider_channel_id), cfg=cfg)
            if resolved is None:
                group = None
                plan['group_id'] = None
                plan.pop('group_name', None)
            else:
                target_id = resolved
        target = channels.get(target_id) or db.session.get(Channel, target_id)
        _fill_plan(plan, entry, ch, group, target, profile, cfg, tags_by_name, tz, pending, now)
    return plans


def _padded(entry, profile):
    pre = (profile.pre_padding_minutes or 0) if profile is not None else 0
    post = (profile.post_padding_minutes or 0) if profile is not None else 0
    return (entry.start_time - timedelta(minutes=pre), entry.stop_time + timedelta(minutes=post))


def _fill_plan(plan, entry, ch, group, target, profile, cfg, tags_by_name, tz, pending, now):
    """A showing's plan once its channel and profile are settled: its name, window, warnings and
    the create arguments. The one tail of every plan, a listing's or an event channel's."""
    from .accounts import filename_naming_for
    from .channel_search_rows import _suggested_naming
    start, stop = _padded(entry, profile)
    # Named by the profile the showing is actually scheduled with, which is the chosen
    # one when a profile was picked - not the channel's default (dev/docs/BUGS.md
    # 2026-09-29 @ 08:56). Nobody types these names, so a template's {sports:...} fields are
    # kept for the join as they are (dev/changelog/1498).
    name, sports_template = _suggested_naming(ch, entry, filename_naming_for(cfg, profile),
                                              tags_by_name, tz)
    warnings = _pending_recording_warnings(
        target.id, group.id if group else None, start, stop, pending=pending)
    plan.update(
        name=name,
        member_name=target.name if group is not None else None,
        start_time=_iso_utc(start), stop_time=_iso_utc(stop),
        started=start < now,
        profile_name=profile.name if profile is not None else None,
        warnings=warnings,
        verdict=(BULK_HARD if 'connection_limit_warning' in warnings
                 else BULK_WARN if warnings else BULK_OK),
        # Whether its start may move it off a full account (app/seat_moves.py), so the bulk
        # dialog's connection warning says what will happen. A group picks its own channel.
        moves_when_full=group is None and seat_moves.move_allowed(cfg, profile),
    )
    plan['_create'] = dict(
        name=name, url=normalize_url(target.stream_url, target.account, cfg),
        start_utc=start, stop_utc=stop, channel_id=target.id,
        group_id=group.id if group else None,
        profile_id=profile.id if profile is not None else None, entry=entry,
        sports_name_template=sports_template)
    pending.append({'channel_id': target.id, 'group_id': group.id if group else None,
                    'account_id': target.account_id, 'start': start, 'stop': stop,
                    'name': name, 'channel_name': group.name if group else target.name})


def _plan_event_schedule(channel_id, title, start, stop, profile_choice, cfg):
    """One plan, in _plan_bulk_schedule()'s shape, for a game an auto-record rule reads from an
    event channel's name, which has no listing to plan from (DESIGN-sports-data.md 10,
    dev/changelog/1491). The stand-in listing carries the game's title and the start the rule
    stands behind, so the recording's program times say what it was scheduled for; the rest is
    the same profile, padding, name and warnings any showing gets."""
    from .accounts import default_profile_for
    from .database import Tag
    from .tz_utils import get_display_tz
    plan = {'epg_id': None, 'group_id': None, 'verdict': BULK_SKIP, 'reason': None, 'warnings': {}}
    ch = db.session.get(Channel, channel_id)
    if ch is None:
        plan['reason'] = 'The event channel is no longer in your channels.'
        return plan
    entry = SimpleNamespace(channel_id=ch.id, provider_channel_id=ch.provider_channel_id, start_time=start, stop_time=stop, title=title,  # provider-channel-write-ok: a stand-in listing in memory, never a row
                            sub_title=None, description=None, category=None, rating=None)
    plan.update(title=title, sub_title='', channel_name=ch.name, program_start=_iso_utc(start),
                program_stop=_iso_utc(stop))
    profile = default_profile_for(ch, None) if profile_choice == 'default' else profile_choice
    _fill_plan(plan, entry, ch, None, ch, profile, cfg, {t.name: t for t in Tag.query.all()},
               get_display_tz(), [], datetime.utcnow())
    return plan


def _iso_utc(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S') if dt else None


def bulk_plan_payload(plan):
    return {k: v for k, v in plan.items() if not k.startswith('_')}


# ── The create path, and arming again after a re-plan ───────────────────────

def _create_scheduled_recording(cfg, *, name, url, start_utc, stop_utc, channel_id,
                                 group_id, profile_id, entry=None, blocks=None, link=None,
                                 sports_name_template=None, source=None, move_when_full=None,
                                 sports_record_tsdb_id=None, sports_window=None, sports_start_from=None,
                                 picked=None, made_by=None):
    """Create one SCHEDULED recording and arm its start - the one create path, shared by
    the record modal (new_recording_json), the bulk schedule (bulk_schedule_json) and
    auto-record rules (app/auto_rules.py), so none of them can drift in what a new
    recording carries (dev/changelog/1157).

    `sports_name_template` is the name's template with its {sports:...} fields still to fill
    (Recording.sports_name_template), or None when the name has none or was typed.
    `sports_record_tsdb_id` is the game a league page's Record made it for, already checked by
    the caller (Recording.sports_record_tsdb_id). `sports_window` is (start, stop) when those are
    the times Record worked out for it, so it follows the game's time (Recording.sports_window_start).
    `sports_start_from` is where an event-channel pick's start came from (Recording.sports_start_from).
    `picked` is the auto_rules.PickReason for a person's create from a league page's Record: why
    that channel, said on the create event (dev/changelog/1661).

    `entry` is the EPGEntry being recorded, or None for a manual URL. `blocks` is the
    account-block picker's {account_id: slots}, or None to set none. A start already in
    the past is moved to now and logged as such.

    `link(recording)` runs inside the create's own commit unit, after the row is flushed
    (so it has an id) and before the commit, so whatever it writes lands with the recording
    or not at all - a rule's provenance, its event and its ledger row (DESIGN-autoschedule.md
    §4.4). It returns False to call the create off, and then nothing is written and this
    returns None.

    `move_when_full` is the record dialog's "if the account is full" answer (None = use the
    profile's, Recording.move_when_account_full).

    `made_by` is (IPTV output login id, the TV's name) for a recording made from a ChannelBin
    TV (Recording.made_by_login_id, app/player_recordings.py), never read from a request body;
    its create event names the TV.

    `source` is where a person made it, as the request sent it; database.recording_source()
    reads it. A create with no `link` is a person's, and its RECORDING_CREATED event is
    written in the same commit; a rule's `link` writes the rule's own event instead.

    Returns the committed Recording, or None when `link` called it off.
    """
    now_utc = datetime.utcnow()
    created_after_start = start_utc < now_utc
    if created_after_start:
        start_utc = now_utc

    # Snapshot the EPG program's own air time (independent of what the user
    # typed into the form) at creation, so it stays put even if the program
    # later shifts in the guide or the recording is edited/adjusted. The one
    # exception is an auto-record rule's recording, which retrack moves with
    # its program while nobody has edited its times (dev/changelog/1188).
    # A plain read - not wrapped in retry_on_locked - whose result is captured
    # into plain local variables (not an ORM object reference) before the
    # write closure below, so nothing here is affected by a rollback+retry
    # inside that closure.
    #
    # The same read also seeds the metadata_* family - the program's synopsis, genre and
    # rating. Those are NOT an immutable snapshot: recorder.start_recording() refreshes
    # them from the program's listing as it stands at air time. Seeding them here anyway
    # is what makes the data survive at all, because epg_keep_days prunes the listing a
    # day after it airs and nothing can recover it afterwards (dev/changelog/1055).
    program_start_time = program_stop_time = None
    program_title = program_sub_title = None
    metadata_description = metadata_category = metadata_rating = None
    source_provider_channel_id = None
    if entry is not None:
        source_provider_channel_id = _listing_provider_channel_id(entry)
        program_start_time = entry.start_time
        program_stop_time = entry.stop_time
        program_title = entry.title
        program_sub_title = entry.sub_title
        metadata_description = entry.description
        metadata_category = entry.category
        metadata_rating = entry.rating

    # Each step below is its own retry unit rather than the whole route, so a
    # retried second commit can never re-run db.session.add(rec) and create a
    # duplicate Recording row (see dev/docs/BUGS.md for the same class of bug fixed here
    # after being caught in create_on_demand_job).
    source_key = recording_source(source)

    @retry_on_locked()
    def _create_recording_and_commit():
        r = Recording(
            name=name,
            url=url,
            start_time=start_utc,
            stop_time=stop_utc,
            scheduled_start_time=start_utc,
            scheduled_stop_time=stop_utc,
            program_start_time=program_start_time,
            program_stop_time=program_stop_time,
            program_title=program_title,
            program_sub_title=program_sub_title,
            source_provider_channel_id=source_provider_channel_id,
            sports_name_template=sports_name_template,
            sports_record_tsdb_id=sports_record_tsdb_id,
            # The start a recording made after its own start time is given, so it stays ChannelBin's.
            sports_window_start=start_utc if sports_window else None,
            sports_window_stop=sports_window[1] if sports_window else None,
            sports_start_from=sports_start_from,
            metadata_description=metadata_description,
            metadata_category=metadata_category,
            metadata_rating=metadata_rating,
            status=REC_STATUS_SCHEDULED,
            channel_id=channel_id,
            group_id=group_id,
            profile_id=profile_id,
            move_when_account_full=move_when_full,
            made_by_login_id=made_by[0] if made_by else None,
            made_by_device=made_by[1] if made_by else None,
        )
        db.session.add(r)
        db.session.flush()
        if link is not None:
            if not link(r):
                db.session.rollback()
                return None
        else:
            why = f' Record picked this channel. {picked.text}' if picked is not None and picked.text else ''
            add_recording_event(
                r.id, RECORDING_CREATED,
                detail=(f'Scheduled from the TV "{made_by[1]}".{why}' if made_by
                        else f'Scheduled by hand from {RECORDING_SOURCES[source_key]}.{why}'),
                extra={'source': source_key, **(picked.extra() if picked is not None else {})})
        db.session.commit()
        return r

    rec = _create_recording_and_commit()
    if rec is None:
        return None

    # Saved before the start is armed, so a recording created after its own start time
    # never opens a stream on an account it was asked to keep off.
    if blocks:
        set_recording_blocks(rec.id, blocks)

    if created_after_start:
        @retry_on_locked()
        def _log_created_after_start_and_commit():
            db.session.add(RecordingEvent(
                recording_id=rec.id,
                event_type=RECORDING_CREATED_AFTER_EVENT_START,
                detail='The program had already started, so the recording started right away',
            ))
            db.session.commit()

        _log_created_after_start_and_commit()
    else:
        # Schedule-time half of DESIGN-prerecord-checks.md §2 (dev/changelog/478): warn now
        # if the channel/group this recording just landed on is already failing, rather than
        # waiting for the next scheduled test to happen to run assess_scheduled_recording_impact.
        # Before the start is armed, so the start's own dismiss always comes after it; and
        # not for a recording starting right away, which a pre-start warning cannot help
        # and which used to keep one over a finished recording (dev/changelog/1361).
        evaluate_and_alert_recording(rec, cfg)

    from flask import current_app
    schedule_recording(current_app._get_current_object(), rec.id, start_utc, stop_utc)

    # Last, once the start is armed: a link only describes the recording, so a locked database it
    # waits out must never hold up the arming. Its one writer swallows its own failures
    # (DESIGN-sports-data.md 9, dev/changelog/1464).
    if entry is not None:
        from .sports_data import link_recording
        link_recording(rec.id)

    return rec


def _rearm_replanned(recording_id, start_utc, stop_utc, start_moved):
    """The tail of every re-plan of a SCHEDULED recording, after its commit - a user edit
    (routes/recordings.py), and auto-record retrack moving a recording with its program
    (app/auto_rules.py::_rearm_moved). The old jobs come off before the new ones go on, so
    a re-arm that fails part way never leaves a start armed at the old time."""
    unschedule_recording(recording_id)
    from flask import current_app
    schedule_recording(current_app._get_current_object(), recording_id, start_utc, stop_utc)
    if start_moved:
        # A new start time is a new plan: a hold on the old one is over, and one that
        # carried over would date the next wait from before the edit (dev/changelog/1141).
        end_capture_wait(recording_id)


# ── What the record dialog's create does around the create path ─────────────

def settle_group(cfg, group_id, channel_id, start_utc, stop_utc, *, listed=None,
                 exclude_recording_id=None, pending_blocks=None):
    """(group_id, channel_id) a new recording is stamped with. A group that is gone, or has no
    channel to stamp, leaves a single-channel recording on the channel supplied.

    The channel supplied for a group is the guide's serving member - the app's own ranking, not
    a feed the user picked by hand - so a multi-account group rolls over to an account with room
    in this window rather than stamping a member the limit check would refuse. `listed` is the
    EPGEntry being recorded, or None."""
    group = db.session.get(ChannelGroup, group_id) if group_id is not None else None
    if group is None:
        return None, channel_id
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    resolved, _reason = _resolve_group_member(
        group, channel_id, start_utc, stop_utc, streak_threshold,
        exclude_recording_id=exclude_recording_id, pending_blocks=pending_blocks,
        listing=_listing_of(listed) if listed is not None else None, cfg=cfg)
    if resolved is None:
        return None, channel_id
    return group_id, resolved


class GameMark(NamedTuple):
    """The game a league page's Record makes a recording for, as the recording keeps it."""
    entry: object = None        # the EPGEntry, or an event channel's stand-in listing
    tsdb_id: object = None      # Recording.sports_record_tsdb_id
    window: object = None       # (start, stop) when the recording follows the game's time
    start_from: object = None   # Recording.sports_start_from


def game_mark(event_id, entry, channel_id, profile_id, start_utc, stop_utc) -> tuple:
    """(GameMark, '') for a recording of `entry` made from the game `event_id` (None = no game),
    or (None, why) when the game cannot be recorded from that event channel any more."""
    if event_id is None:
        return GameMark(entry), ''
    from .sports_follow import record_window, same_minute
    from .sports_view import event_record_check, record_mark
    if entry is not None:
        # A league page's Record on a listing: marked as that game's only when the listing is
        # one the matcher found for it (dev/changelog/1630).
        tsdb_id = record_mark(event_id, entry)
        window = None
        if tsdb_id is not None:
            # Saved at the times Record worked out, the recording follows the game's time; at times
            # the person set, it keeps them (app/sports_follow.py, dev/changelog/1631).
            suggested = record_window(tsdb_id, entry, profile_id)
            if (suggested is not None and same_minute(suggested[0], start_utc)
                    and same_minute(suggested[1], stop_utc)):
                window = (start_utc, stop_utc)
        return GameMark(entry, tsdb_id, window), ''
    # A league page's Record on a game only an event channel names (dev/changelog/1539): no
    # listing to snapshot, so the program times are the pick's, worked out again here from
    # the event, as an auto-record rule's are (_plan_event_schedule). Saved at the pick's times
    # under the profile's padding, one on TheSportsDB's time moves with it; at times the person
    # set, or on the time a channel's name gives, it keeps them (app/sports_follow.py,
    # dev/changelog/1660).
    from .auto_rules_sports import START_FROM_TSDB
    from .edit_window import padding as profile_padding
    entry, why = event_record_check(event_id, channel_id)
    if entry is None:
        return None, why
    window = None
    pre, post = profile_padding(profile_id)
    if (entry.start_from == START_FROM_TSDB and same_minute(entry.start_time - pre, start_utc)
            and same_minute(entry.stop_time + post, stop_utc)):
        window = (start_utc, stop_utc)
    return GameMark(entry, entry.sports_event_tsdb_id, window, entry.start_from), ''


def create_for_person(cfg, event_id, mark, *, group_id, **args):
    """Create a person's recording through _create_scheduled_recording(), with what `mark`
    (game_mark()) ties it to, and Cover both's second recording when it needs one. `args` are
    the create path's own."""
    picked = None
    if mark.tsdb_id is not None:
        from .sports_view import record_reason
        picked = record_reason(event_id, mark.entry, group_id)
    rec = _create_scheduled_recording(
        cfg, group_id=group_id, entry=mark.entry, sports_record_tsdb_id=mark.tsdb_id,
        sports_window=mark.window, sports_start_from=mark.start_from, picked=picked, **args)
    if mark.window is not None:
        # Cover both's second recording, when the two starts are too far apart for one.
        from .sports_follow import follow_guarded
        follow_guarded([rec.id])
    return rec


def replace_recording(recording_id, replaced_id):
    """Delete the SCHEDULED recording `replaced_id` that `recording_id` was made to replace
    ("Find Another Airing"), once the new one exists, so a failure never loses the original."""
    unschedule_recording(replaced_id)

    @retry_on_locked()
    def _delete_replaced_and_commit():
        old = db.session.get(Recording, replaced_id)
        detach_recording_references(replaced_id)
        detail = 'Created via Find Another Airing'
        if old is not None:
            detail += (f', replacing scheduled recording #{old.id} "{old.name}" '
                       f'({old.start_time} – {old.stop_time} UTC), which was deleted')
            db.session.delete(old)  # hidden-recompute-ok: a Recording, not a group or membership
        db.session.add(RecordingEvent(
            recording_id=recording_id,
            event_type=RECORDING_REPLACED_OTHER,
            detail=detail,
        ))
        db.session.commit()

    _delete_replaced_and_commit()
    from .sports_follow import drop_seconds_of
    drop_seconds_of(replaced_id)
