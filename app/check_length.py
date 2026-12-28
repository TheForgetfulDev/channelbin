"""How long a health check takes on several accounts at once (dev/changelog/2441).

A check gives each provider stream to the first free account that carries it, and an account
rests between its own tests (channel_tester._StreamQueue, app/test_workers.py). So its length is
the busiest account's, not the channels added up, and it depends on which accounts carry what.
`run_length()` plays the run through with the test and wait times it is given;
`accounts_by_stream()` reads who carries each stream. The one place this sum is made: the
maintenance window, Home, a collection's page and the new-check dialog all ask here.

It is an estimate: every test is taken to last its set time, and no second test, failed
connection, recording or viewer is in it. Must be called inside an app context, except
run_length(), which is pure."""
from __future__ import annotations

import heapq
from typing import NamedTuple

from . import db


class Length(NamedTuple):
    """`seconds` a run takes and how many `accounts` test in it."""
    seconds: int
    accounts: int


def run_length(streams, test_seconds, wait_seconds, seats=None) -> Length:
    """The Length of a run over `streams`, a list of the account ids that can test each one, in
    the order the run takes them. `seats` is {account id: login id} for the accounts whose tests
    take turns with those of another account on that login."""
    seats = seats or {}
    carried: dict = {}
    for i, accounts in enumerate(streams):
        for account in accounts:
            carried.setdefault(account, []).append(i)
    cursor = dict.fromkeys(carried, 0)
    taken = [False] * len(streams)
    seat_free: dict = {}
    used, end = set(), 0
    free = [(0, account) for account in sorted(carried)]
    heapq.heapify(free)
    while free:
        at, account = heapq.heappop(free)
        mine, n = carried[account], cursor[account]
        while n < len(mine) and taken[mine[n]]:
            n += 1
        cursor[account] = n
        if n == len(mine):
            continue
        seat = seats.get(account)
        if seat is not None and seat_free.get(seat, 0) > at:
            heapq.heappush(free, (seat_free[seat], account))
            continue
        taken[mine[n]] = True
        used.add(account)
        done = at + test_seconds
        end = max(end, done)
        if seat is not None:
            seat_free[seat] = done
        heapq.heappush(free, (done + wait_seconds, account))
    return Length(end, len(used))


def accounts_by_stream(id_lists, cfg=None) -> tuple:
    """(streams, seats) for several checks at once: `streams` has, per list of channel ids in
    `id_lists`, run_length()'s list for the provider streams among them, in the list's order (a
    stream at the place of its first channel, as stream_tests.fold() has it); `seats` is its
    {account id: login id}.

    The accounts are the ones stream_tests.carriers() gives a run: every account the provider
    still lists the stream on, less a row whose own health checks are off. An account that is
    blocked now or switched off is left out, unless nobody else carries the stream: a run tries
    the listed account then. A fixed number of queries per 900 channels, whatever the number of
    checks."""
    from sqlalchemy import func, select
    from .account_blocks import blocked_account_ids
    from .account_links import login_seats_for_accounts, unusable_reasons
    from .database import Channel
    from .db_utils import chunked
    from .duplicate_streams import missing_expr, own_key
    lists = [list(dict.fromkeys(i for i in ids if i is not None)) for ids in id_lists]
    rows, carriers = {}, {}
    for chunk in chunked(sorted(set().union(*lists)), 900):
        for channel_id, stream, account_id in db.session.execute(
                select(Channel.id, Channel.provider_channel_id, Channel.account_id)
                .where(Channel.id.in_(chunk))):
            rows[channel_id] = (stream if stream is not None else own_key(channel_id), account_id)
    for chunk in chunked(sorted({s for s, _a in rows.values() if s > 0}), 900):
        for stream, accounts in db.session.execute(
                select(Channel.provider_channel_id, func.group_concat(Channel.account_id.distinct()))
                .where(Channel.provider_channel_id.in_(chunk), Channel.test_enabled.is_(True),
                       ~missing_expr(cfg))
                .group_by(Channel.provider_channel_id)):
            carriers[stream] = {int(a) for a in accounts.split(',')}
    everyone = {a for _s, a in rows.values()}.union(*carriers.values())
    if not everyone:
        return [[] for _ in lists], {}
    barred = set(blocked_account_ids(everyone)) | set(unusable_reasons(everyone))
    out = []
    for ids in lists:
        listed: dict = {}
        for channel_id in ids:
            if channel_id in rows:
                stream, account_id = rows[channel_id]
                listed.setdefault(stream, []).append(account_id)
        out.append([sorted((carriers.get(stream, set()) | set(own)) - barred) or own[:1]
                    for stream, own in listed.items()])
    # An account takes turns on a login only when that is the one login it can use and it has one
    # seat.
    seats = {}
    for account_id, held in login_seats_for_accounts(everyone, cfg).items():
        usable = [(login_id, n) for login_id, n, _refused in held if n > 0]
        if len(usable) == 1 and usable[0][1] == 1:
            seats[account_id] = usable[0][0]
    return out, seats
