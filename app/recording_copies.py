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


def enabled(cfg: dict) -> bool:
    """Whether recordings may use another account's copy of their stream at all:
    `recording.use_stream_copies`, on unless turned off."""
    return bool((cfg.get('recording') or {}).get('use_stream_copies', True))


#: Said on a recording that would have used a copy while the setting is off.
NOTE_TURNED_OFF = ('Another account carries the same stream, but using another account\'s copy '
                   'is turned off (Settings, Recording).')


def group_allows(group, cfg: dict):
    """Which rows a recording of `group` may be made from, as a predicate over a channel
    (DESIGN-provider-streams.md 8.1, 8.2; a member is a provider channel since
    dev/changelog/2032). A row of a member with Recording off never: that switch is the
    person's answer that this group does not record that channel. A row of a member with
    Recording on, unless its account is one the person turned off for that channel
    (channel_groups.set_account_off()); while recordings may not use another account's
    copy (`recording.use_stream_copies` off), only the one row the member starts from
    (channel_groups.recording_rows()). A row of no member (a game's channel) while
    recordings may use another account's copy. Every row for no group."""
    if group is None:
        return lambda ch: True
    from .channel_groups import recording_rows
    members = {m.provider_channel_id: m for m in group.memberships}
    starts = {row.id for row in recording_rows(group.memberships).values()}
    bring = enabled(cfg)

    def _allows(ch):
        member = members.get(getattr(ch, 'provider_channel_id', None))
        if member is None or ch.provider_channel_id is None:
            return bring
        if not member.recording_enabled or ch.account_id in member.off_account_ids:
            return False
        return bring or ch.id in starts

    return _allows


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


def for_start(channel, recording_id: int, cfg: dict, blocked=None) -> list:
    """The copies a recording that cannot start on `channel`'s account may start on, best
    first: on another account that is not blocked or switched off and has a seat a recording
    could take, a seat nobody gives up before one that pauses a picture-in-picture picture,
    before one that cuts an IPTV player off; the better score inside each. `blocked` is the
    caller's own read of the blocked accounts, for a start that is not now."""
    from .duplicate_streams import usable_copies
    copies = [c for c in usable_copies(channel, cfg, blocked=blocked)
              if c.account_id != channel.account_id]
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
    names; when it is not, `why` says what keeps the recording off its own account."""
    channel: object
    own: bool
    why: Optional[str] = None


def start_target(channel, recording_id: int, cfg: dict, at=None) -> StartTarget:
    """Where a recording of `channel` would start: on `channel` while its account can carry
    it, else on the first of for_start(), else on `channel` after all (the start waits
    there). `at` is when the start happens, for a block that begins or ends before then; the
    seat is read as it stands now. What the pre-record check tests, so it never passes on one
    account for a recording about to start on another. Advisory, as every seat read is: the
    start's own acquire decides."""
    from . import connection_limits as connlim
    from .account_blocks import blocked_account_ids
    from .account_links import describe_unusable, unusable_reasons
    name = channel.account.name if channel.account else f'account {channel.account_id}'
    blocked = blocked_account_ids(None, at=at)
    off = unusable_reasons([channel.account_id])
    if channel.account_id in blocked:
        why = f'account "{name}" is blocked then'
    elif channel.account_id in off:
        why = describe_unusable(name, off[channel.account_id])
    elif connlim.seat_standing([channel.account_id], 'recording',
                               exclude_holder=('recording', recording_id)
                               ).get(channel.account_id) == connlim.SEAT_NONE:
        why = f'account "{name}" has no connection free'
    else:
        return StartTarget(channel, True)
    if not enabled(cfg):
        return StartTarget(channel, True)
    copies = for_start(channel, recording_id, cfg, blocked=blocked)
    if not copies:
        return StartTarget(channel, True)
    return StartTarget(copies[0], False, why)
