"""Which copy of its stream a recording uses when its own account cannot carry it.

A recording on a plain channel names one account's row of a provider stream. The other
accounts' rows of the same stream (duplicate_streams.usable_copies()) are the same feed
reached through another connection, so a recording may start on one, or move to one, when the
trouble is its account's and not the stream's (dev/docs/DESIGN-provider-streams.md section 7,
dev/changelog/1885). A channel group's recording does the same for the member it is on, among
the rows its group may use (group_allows(), section 8, dev/changelog/1891); which copies a
group brings in where it chooses a member is channel_groups.stream_candidates(). An IPTV
output play leaving a dead feed draws its copy from the same list (copies_after_failure(),
section 9), with the same group_allows().

This module only answers "which copies, in what order". It ranks nothing by itself: the order
is usable_copies()' own (the score the badges show), with a seat nobody has to give up
preferred, and after a failure a copy that shares the least with the feed just left. Taking
the seat, rewriting the recording and saying so are app/recorder.py's.
"""
from __future__ import annotations

from typing import NamedTuple, Optional


def group_allows(group):
    """Which rows a recording of `group` may be made from, as a predicate over a channel
    (DESIGN-provider-streams.md 8.1, 8.2; a member is a provider channel since
    dev/changelog/2032). A row of a member with Recording off never: that switch is the
    person's answer that this group does not record that channel. A row of a member with
    Recording on, unless its account is one the person turned off for that channel
    (channel_groups.set_account_off()). A row of no member (a game's channel) always. Every
    row for no group."""
    if group is None:
        return lambda ch: True
    members = {m.provider_channel_id: m for m in group.memberships}

    def _allows(ch):
        member = members.get(getattr(ch, 'provider_channel_id', None))
        if member is None or ch.provider_channel_id is None:
            return True
        return member.recording_enabled and ch.account_id not in member.off_account_ids

    return _allows


def kept_off_for(rec) -> frozenset:
    """The channel rows a "this copy only" answer keeps off the game `rec` is a recording of
    (channel_avoids.kept_off_rows()), as ids: rows every picker here leaves out, the way it
    leaves out a row that already failed. The game is the one the recording's listing is
    matched to or its snapshot names, a replay of it included
    (sports_match.recording_event()): the answer is about that account's copy of the
    stream, whenever the game is shown. Empty for a recording of no game, which costs no
    read of the answers. A kept-off row is a last resort and never a refusal: when nothing
    else can carry the recording it is used, and the recording says so (app/recorder.py,
    dev/changelog/2045)."""
    from .channel_avoids import kept_off_rows
    from .sports_match import recording_event
    event = recording_event(rec)
    return frozenset(kept_off_rows(event.id)) if event is not None else frozenset()


def like_marked_for(rec, channels, cfg=None) -> frozenset:
    """The ids among `channels`, and of their streams' rows on other accounts, that are like one a
    person marked for the game `rec` is a recording of (app/channel_likeness.py): tried after the
    game's other channels, like kept_off_for()'s and before them. Empty for a recording of no game."""
    from .channel_likeness import enabled, like_for
    from .sports_match import recording_event
    if not channels or not enabled(cfg):
        return frozenset()
    event = recording_event(rec)
    return (like_for(event.id, {ch.id for ch in channels}, cfg, copies=True) if event is not None
            else frozenset())


def target_of(rec):
    """The provider channel a recording (or a rule's ledger row) is of: the one stamped on
    it, followed through any merge, else its row's. None for a typed address."""
    from .provider_channels import resolve
    if rec.provider_channel_id is not None:
        return resolve(rec.provider_channel_id)
    row = getattr(rec, 'channel', None)
    return row.provider_channel_id if row is not None else None


def stamp_targets(session, _flush_context=None, _instances=None):
    """Before a flush: every recording and rule ledger row whose `channel_id` was just
    written is given that row's provider channel. The one writer of both
    `provider_channel_id` columns outside a bulk UPDATE, so every maker (Record, a rule,
    a game, Go live now) and every move stamps without a call of its own. A row with no
    channel keeps what it had: that is how a recording outlives its row. One query a
    flush, none when no such row changed (dev/changelog/2033)."""
    from sqlalchemy import inspect, select
    from .database import Channel, Recording, RuleMatch
    owed = []
    for obj in list(session.new) + list(session.dirty):
        if not isinstance(obj, (Recording, RuleMatch)):
            continue
        cid = obj.channel_id
        if cid is None and isinstance(obj, Recording) and obj.__dict__.get('channel') is not None:
            cid = obj.__dict__['channel'].id
        if cid is None:
            continue
        if obj in session.new or inspect(obj).attrs.channel_id.history.has_changes():
            owed.append((obj, cid))
    if not owed:
        return
    known = dict(session.execute(
        select(Channel.id, Channel.provider_channel_id)
        .where(Channel.id.in_({cid for _obj, cid in owed}))).all())
    for obj, cid in owed:
        # A row the fold has not stamped yet names nothing; target_of() reads the row then.
        obj.provider_channel_id = known.get(cid)  # provider-channel-write-ok: a recording's or a rule pick's pointer, not a channel row's


def install_listener() -> None:
    """Attach stamp_targets() to the app's session. Idempotent - create_app() runs once
    per test app in one process."""
    from sqlalchemy import event
    from . import db
    if not event.contains(db.session, 'before_flush', stamp_targets):
        event.listen(db.session, 'before_flush', stamp_targets)


def _pointed_provider_channels():
    from sqlalchemy import select
    from .database import CHANNEL_NEEDING_STATUSES, Recording
    return select(Recording.provider_channel_id).where(
        Recording.provider_channel_id.isnot(None),
        Recording.status.in_(CHANNEL_NEEDING_STATUSES))


def _register_pointer():
    """A provider channel a recording that has yet to finish is of is kept while no account
    carries it (provider_channels.register_pointer()). A finished recording holds none."""
    from . import provider_channels
    provider_channels.register_pointer(_pointed_provider_channels)


def backfill_targets(cfg: dict) -> None:
    """Discharge migration 178's obligation: every recording and rule ledger row that names
    a channel row is given that row's provider channel. Run from create_app() after
    provider_channels.backfill(). A recompute over the rows still unstamped, so a retry is
    harmless; a row whose channel is gone names nothing and is counted in the log line.

    Also where an install that had turned `recording.use_stream_copies` off learns the
    setting is gone, once, in the log: every account that carries a channel is a way to
    record it now."""
    from sqlalchemy import text
    from . import db
    from .db_utils import retry_on_locked
    from .migrations import _BF_RECORDING_TARGETS, finish_obligation, obligation_pending
    if not obligation_pending(_BF_RECORDING_TARGETS):
        return

    @retry_on_locked()
    def _stamp_and_commit():
        counts = {}
        for table in ('recordings', 'rule_matches'):
            moved = db.session.execute(text(
                f'UPDATE {table} SET provider_channel_id = '  # provider-channel-write-ok: a recording's or a rule pick's pointer
                f'(SELECT c.provider_channel_id FROM channels c WHERE c.id = {table}.channel_id) '
                'WHERE provider_channel_id IS NULL AND channel_id IS NOT NULL')).rowcount
            left = db.session.execute(text(
                f'SELECT COUNT(*) FROM {table} WHERE provider_channel_id IS NULL '
                'AND channel_id IS NOT NULL')).scalar() or 0
            none = db.session.execute(text(
                f'SELECT COUNT(*) FROM {table} WHERE channel_id IS NULL')).scalar() or 0
            counts[table] = (moved - left, left, none)
        finish_obligation(_BF_RECORDING_TARGETS)
        db.session.commit()
        return counts

    counts = _stamp_and_commit()
    import logging
    if (cfg.get('recording') or {}).get('use_stream_copies') is False:
        logging.getLogger(__name__).warning(
            'The setting "Use another account\'s copy of the same stream" '
            '(recording.use_stream_copies) was off and no longer exists: a recording is of '
            'a channel, and every account that carries it is a way to record it. To keep '
            'recordings off an account, block the account, or in a merged channel turn the '
            'account off for the channel on the merged channel\'s page. The key can be removed '
            'from config.yaml.')
    for table, what in (('recordings', 'recording(s)'), ('rule_matches', 'rule pick(s)')):
        stamped, gone, none = counts[table]
        logging.getLogger(__name__).info(
            'Backfill: %d %s now name their provider channel; %d name a channel row that no '
            'longer exists and %d name no channel at all, and those are left as they were',
            stamped, what, gone, none)


def _rows_left(streams, going, cfg) -> dict:
    """{provider channel id: the row a recording of it goes to} once the rows `going` are
    deleted: the best-scored row outside them that a provider still lists. A stream with
    no such row is left out."""
    from sqlalchemy import select
    from . import db
    from .database import Channel
    from .db_utils import chunked
    from .duplicate_streams import effective_health, missing_expr
    left = {}
    for chunk in chunked(sorted(s for s in streams if s is not None), 500):
        for row in db.session.execute(
                select(Channel).where(Channel.provider_channel_id.in_(chunk), ~missing_expr(cfg))
                .order_by(effective_health().desc(), Channel.id.asc())).scalars():
            if row.id not in going:
                left.setdefault(row.provider_channel_id, row)
    return left


def movable_rows(channel_ids, cfg) -> set:
    """The rows among `channel_ids` that a scheduled recording would be moved off if they
    were deleted (repoint_from_deleted()): another account's row of the same provider
    channel is left and still listed. What a delete asks before it refuses over a scheduled
    recording; the same rows-left answer the move itself uses."""
    from . import db
    from .database import Channel
    from .db_utils import chunked
    ids = {int(c) for c in channel_ids}
    stream_of = {}
    for chunk in chunked(sorted(ids), 500):
        stream_of.update(db.session.query(Channel.id, Channel.provider_channel_id).filter(
            Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None)).all())
    left = _rows_left(set(stream_of.values()), ids, cfg)
    return {cid for cid, pc in stream_of.items() if pc in left}


def repoint_from_deleted(channel_ids, going=None) -> int:
    """Put every scheduled recording on one of the rows being deleted onto another account's
    row of the same provider channel, when one is left: the best-scored row the provider
    still lists. Mutates without committing, inside the delete's own unit, before the rows
    go. One with no other row is left naming the gone row, as before; so is a recording that
    is capturing, whose seat and capture belong to the row it is on. A moved recording's
    rule ledger row moves with it. `going` is every row the caller's delete takes, when it
    calls this a chunk at a time: a recording never moves onto a row a later chunk deletes.
    Returns how many moved."""
    from .accounts import normalize_url
    from .config import load_config
    from .database import (RECORDING_MOVED_TO_COPY, REC_STATUS_SCHEDULED, Channel, Recording,
                           RuleMatch, add_recording_event)
    ids = set(channel_ids)
    recs = Recording.query.filter(Recording.channel_id.in_(ids),
                                  Recording.status == REC_STATUS_SCHEDULED).all()
    if not recs:
        return 0
    cfg = load_config()
    gone = {c.id: c for c in Channel.query.filter(Channel.id.in_({r.channel_id for r in recs}))}
    streams = {c.provider_channel_id for c in gone.values() if c.provider_channel_id is not None}
    left = _rows_left(streams, ids | {int(c) for c in (going or ())}, cfg)
    moved = 0
    for rec in recs:
        old = gone.get(rec.channel_id)
        new = left.get(old.provider_channel_id) if old is not None else None
        if new is None:
            continue
        account = new.account.name if new.account else f'account {new.account_id}'
        rec.channel_id = new.id
        rec.url = normalize_url(new.stream_url, new.account, cfg)
        # Its rule's ledger row names the same row and is left alone by the delete while the
        # recording is live, so it moves with it and never names a gone channel's id.
        RuleMatch.query.filter(RuleMatch.recording_id == rec.id,
                               RuleMatch.channel_id == old.id).update(
            {'channel_id': new.id,
             # provider-channel-write-ok: the rule pick's pointer follows its row
             'provider_channel_id': new.provider_channel_id}, synchronize_session=False)
        add_recording_event(
            rec.id, RECORDING_MOVED_TO_COPY,
            detail=(f'"{old.name}" was deleted, so this recording will use the same stream '
                    f'through account "{account}" ("{new.name}"). Both are the same provider '
                    f'stream, so what is recorded does not change.'),
            extra={'from_channel_id': old.id, 'from_account_id': old.account_id,
                   'to_channel_id': new.id, 'to_account_id': new.account_id,
                   'reason': 'row_deleted'})
        moved += 1
    return moved


def better_carrier(channel, recording_id: int, cfg: dict, blocked=None,
                   kept_off=frozenset()):
    """Another account's row of `channel`'s stream a recording should start on in its place,
    or None: one whose score is higher (the score the badges show), on an account that
    could be used now and has a seat nobody has to give up. The carrier is chosen when the
    stream is opened, and the row a recording was scheduled on is only where the choice
    starts from: it stays unless another is strictly better, so equal rows never trade
    places (DESIGN-provider-lineups.md 12, stage 3 (c)). Never a row in `kept_off`
    (kept_off_for()). usable_copies()' order, no ranking of its own."""
    from .channel_groups import effective_score
    from .duplicate_streams import usable_copies
    own = effective_score(channel)
    copies = [c for c in usable_copies(channel, cfg, blocked=blocked)
              if c.account_id != channel.account_id and c.id not in kept_off
              and effective_score(c) > own]
    for cost, copy in _seat_order(copies, recording_id):
        if cost == 0:
            return copy
    return None


def _seat_order(copies, recording_id) -> list:
    """`copies` less the ones whose account has no seat a recording could take, each with
    how much taking it costs: [(cost, copy)], the order kept. One seat read for all."""
    from . import connection_limits as connlim
    if not copies:
        return []
    standing = connlim.seat_standing({c.account_id for c in copies}, 'recording',
                                     exclude_holder=('recording', recording_id))
    cost = {connlim.SEAT_FREE: 0, connlim.SEAT_BY_PAUSING_PICTURE: 1,
            connlim.SEAT_BY_CUTTING_VIEWER: 2}
    return [(cost[standing[c.account_id]], c) for c in copies
            if standing.get(c.account_id) in cost]


def for_start(channel, recording_id: int, cfg: dict, blocked=None,
              kept_off=frozenset()) -> list:
    """The copies a recording that cannot start on `channel`'s account may start on, best
    first: on another account that is not blocked or switched off and has a seat a recording
    could take, a seat nobody gives up before one that pauses a picture-in-picture picture,
    before one that cuts an IPTV player off; the better score inside each. `blocked` is the
    caller's own read of the blocked accounts, for a start that is not now. Never a row in
    `kept_off` (kept_off_for())."""
    from .duplicate_streams import usable_copies
    copies = [c for c in usable_copies(channel, cfg, blocked=blocked)
              if c.account_id != channel.account_id and c.id not in kept_off]
    ranked = sorted(enumerate(_seat_order(copies, recording_id)),
                    key=lambda r: (r[1][0], r[0]))
    return [c for _order, (_cost, c) in ranked]


def after_failure(channel, recording_id: int, cfg: dict, left_accounts=frozenset(),
                  tried_ids=frozenset()) -> list:
    """The copies a recording whose feed on `channel` failed may move to, best first. Never
    one on an account this recording already left (`left_accounts`) or a row it already tried
    (`tried_ids`), and never one that shares both its login and its stream host with
    `channel`, whose answer would prove nothing (duplicate_streams.copies_by_independence()).
    A copy that shares neither goes first, then a seat nobody gives up, then the better
    score."""
    pairs = copies_after_failure(channel, cfg, left_accounts=left_accounts, tried_ids=tried_ids)
    apart = {c.id: shared for shared, c in pairs}
    copies = [c for _shared, c in pairs]
    ranked = sorted(enumerate(_seat_order(copies, recording_id)),
                    key=lambda r: (apart[r[1][1].id], r[1][0], r[0]))
    return [c for _order, (_cost, c) in ranked]


def copies_after_failure(channel, cfg: dict, left_accounts=frozenset(), tried_ids=frozenset(),
                         blocked=None, allowed=None) -> list:
    """[(shared, copy)] for the copies of `channel`'s stream that a run whose feed on
    `channel` failed may try next, in usable_copies()' order: on an account that could be
    used now (not blocked, inside `allowed`, not switched off), not one the run already left
    (`left_accounts`) or a row it already tried (`tried_ids`), and never one sharing both its
    login and its stream host with `channel` (duplicate_streams.copies_by_independence(),
    whose `shared` this keeps). The one list a recording's move (after_failure()) and an
    IPTV output play's move (output_feed._copy_after_failure()) are both drawn from, each
    asking about seats as its own kind of holder (DESIGN-provider-streams.md 4.3, 9)."""
    from .duplicate_streams import copies_by_independence, usable_copies
    return [(shared, c) for shared, c in copies_by_independence(
        channel, usable_copies(channel, cfg, blocked=blocked, allowed=allowed))
        if c.account_id not in left_accounts and c.id not in tried_ids]


class StartTarget(NamedTuple):
    """The row a recording would start on right now. `own` says it is the row the recording
    names; when it is not, `why` says why not: what keeps the recording off its own
    account, or, with `better`, that its account could carry it and this row is the better
    carrier (better_carrier()). `kept_off` says the row the recording names is one a "this
    copy only" answer keeps off its game: with `own` too, no other row could take it and
    the recording starts on that row as a last resort."""
    channel: object
    own: bool
    why: Optional[str] = None
    better: bool = False
    kept_off: bool = False


def kept_off_why(channel) -> str:
    """Why a recording of a game leaves `channel` when a "this copy only" answer keeps it
    off the game, in the words a move's event and the pre-record check both use."""
    name = channel.account.name if channel.account else f'account {channel.account_id}'
    return f'you kept this copy on account "{name}" off this game'


def start_target(channel, recording_id: int, cfg: dict, at=None,
                 kept_off=frozenset()) -> StartTarget:
    """Where a recording of `channel` would start: on `channel` while its account can carry
    it and no other row is better (better_carrier()), else on the first of for_start(), else
    on `channel` after all (the start waits there). `at` is when the start happens, for a block that begins or ends before then; the
    seat is read as it stands now. What the pre-record check tests, so it never passes on one
    account for a recording about to start on another. Advisory, as every seat read is: the
    start's own acquire decides.

    `kept_off` (kept_off_for()) are rows a "this copy only" answer keeps off the
    recording's game. None is ever the better carrier or the copy moved to, and `channel`
    being one is a reason to start elsewhere like an account that cannot carry it: the
    first of for_start(), else `channel` after all, with `kept_off` set on the answer."""
    from . import connection_limits as connlim
    from .account_blocks import blocked_account_ids
    from .account_links import describe_unusable, unusable_reasons
    name = channel.account.name if channel.account else f'account {channel.account_id}'
    blocked = blocked_account_ids(None, at=at)
    off = unusable_reasons([channel.account_id])
    own_kept_off = channel.id in kept_off
    if own_kept_off:
        why = kept_off_why(channel)
    elif channel.account_id in blocked:
        why = f'account "{name}" is blocked then'
    elif channel.account_id in off:
        why = describe_unusable(name, off[channel.account_id])
    elif connlim.seat_standing([channel.account_id], 'recording',
                               exclude_holder=('recording', recording_id)
                               ).get(channel.account_id) == connlim.SEAT_NONE:
        why = f'account "{name}" has no connection free'
    else:
        better = better_carrier(channel, recording_id, cfg, blocked=blocked,
                                kept_off=kept_off)
        if better is None:
            return StartTarget(channel, True)
        return StartTarget(better, False, f'its health score is higher than on "{name}"',
                           better=True)
    copies = for_start(channel, recording_id, cfg, blocked=blocked, kept_off=kept_off)
    if not copies:
        return StartTarget(channel, True, kept_off=own_kept_off)
    return StartTarget(copies[0], False, why, kept_off=own_kept_off)


_register_pointer()
