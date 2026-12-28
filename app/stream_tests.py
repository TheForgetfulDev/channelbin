"""A health check tests each provider stream once (dev/docs/DESIGN-provider-streams.md 6 and
4.3, dev/changelog/1884).

A check's targets are channel rows, and several of them can be one provider stream reached
through different accounts. This module is the decisions a check makes about that:

- `fold()`: which of its targets are one stream;
- `carriers()`: which accounts may test each stream, and on which row: every account that
  carries it, and the first one free takes it;
- `pick()`: which row to try when none of those accounts can take a test;
- `second_pick()` and `settle()`: the one more test on another account after a failure that
  could not be called the stream's, and what the pair of answers says;
- `coverage()`: for a page, which row stood in for each row that was not itself tested.

Nothing is stored for a covered row: every reader of "this row's latest test" goes through
app/test_lookup.py, which reads a stream-scoped test from whichever copy it ran on.

Must be called inside an app context. Nothing here opens a stream or holds a seat:
channel_tester.run_channel_test() does both, and its try_acquire() stays the only thing that
decides whether a test may connect.
"""
from __future__ import annotations

import logging
from typing import NamedTuple, Optional

from . import db
from .database import SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED

log = logging.getLogger(__name__)

#: Which row pick() chose, in the order it prefers them.
PICK_TARGET = 'target'          # the first target row of the stream
PICK_OTHER_TARGET = 'other'     # another target row of the same stream
PICK_COPY = 'copy'              # another account's row of the stream, not one the check lists
PICKS = (PICK_TARGET, PICK_OTHER_TARGET, PICK_COPY)

#: What settle() found, for the run's log and the second test's row.
SETTLED_STREAM = 'stream'           # the second account failed too: the stream's fault
SETTLED_ACCOUNT = 'account'         # the second account played: the first account's fault
SETTLED_NOTHING = 'nothing'         # the second test could not answer the question
SETTLEMENTS = (SETTLED_STREAM, SETTLED_ACCOUNT, SETTLED_NOTHING)


class Pick(NamedTuple):
    """The row a check tests for one stream. `why` is a sentence for the run's log when the
    row is not the stream's first target, '' when it is."""
    channel_id: int
    name: str
    stream_url: str
    account_id: int
    account_name: str
    kind: str
    why: str


def fold(channels) -> list:
    """`channels` (a check's targets, in the order a run takes them) as a list of lists: the
    rows of one provider stream together, each stream at the place of its first row. A
    channel in no cluster is a list of one. One query."""
    from .duplicate_streams import own_key, stream_keys
    keys = stream_keys(ch.id for ch in channels)
    by_stream: dict = {}
    for ch in channels:
        by_stream.setdefault(keys.get(ch.id, own_key(ch.id)), []).append(ch)
    return list(by_stream.values())


def _account_name(ch) -> str:
    return ch.account.name if ch.account is not None else f'account {ch.account_id}'


def _why_not(ch, blocked, off, full) -> str:
    """Why `ch`'s account cannot take a test now, as the end of a sentence. Every reason
    _can_take() refuses for is named; the last one is the seat."""
    if ch.account_id in off or ch.account_id in blocked or ch.account_id in full:
        return _why_words(ch.account_id, _account_name(ch), blocked, off)
    raise ValueError(f'account {ch.account_id} can take a test')


def _why_words(account_id, name, blocked, off) -> str:
    """The reason an account that cannot take a test cannot: switched off, then blocked, and
    with neither, the seat."""
    from .account_links import describe_unusable
    if account_id in off:
        return describe_unusable(name, off[account_id])
    if account_id in blocked:
        return f'account "{name}" is blocked right now'
    return f'account "{name}" has no connection free'


def cannot_words(account_id, blocked, off, past: bool = False) -> str:
    """_why_words() as the line an account has on a running check's card, where its name is
    already beside it: a sentence without its full stop, naming what has the connection.
    `past` words it as it was when a run gave the account up. Needs an app context."""
    from . import connection_limits as connlim
    from .account_links import UNUSABLE_HOSTS, UNUSABLE_LOGIN_HOSTS, UNUSABLE_LOGINS
    be = 'was' if past else 'is'
    if account_id in off:
        words = {UNUSABLE_HOSTS: f'Every host on it {be} turned off',
                 UNUSABLE_LOGINS: f'Every login on it {be} turned off',
                 UNUSABLE_LOGIN_HOSTS: f'Every host its logins would use {be} turned off'}
        return words[off[account_id]]
    if account_id in blocked:
        return 'It was blocked' if past else 'It is blocked right now'
    held_by = connlim.describe_holders(account_id, ignore_kinds=('test',))
    if held_by:
        return f'Its connection {be} in use by {held_by}'
    if _login_held_elsewhere(account_id):
        return f'Its login {be} in use on another account'
    return 'It had no connection free' if past else 'It has no connection free'


def _login_held_elsewhere(account_id) -> bool:
    """Whether another account's recording, viewer or preview is on a login this one shares."""
    from . import connection_limits as connlim
    from . import db
    from .database import AccountLogin
    logins = [lid for (lid,) in db.session.query(AccountLogin.login_id)
              .filter(AccountLogin.account_id == account_id)]
    return any(kind != 'test' and owner != account_id
               for held in connlim.pool_holders(logins).values() for kind, _id, owner in held)


def refused_words(account_id) -> str:
    """cannot_words() for an account a run has just been refused by and gives up on, asked now."""
    from .account_blocks import blocked_account_ids
    from .account_links import unusable_reasons
    return cannot_words(account_id, blocked_account_ids(None), unusable_reasons({account_id}), past=True)


def _usable_now(rows, waits_out_tests: bool = False) -> tuple:
    """(blocked account ids, {account id: UNUSABLE_*}, the account ids with no seat a test
    could take) for the accounts of `rows`: the three reads _can_take() needs, each asked
    once for all of them. The seat is connection_limits.seat_standing() asked as a test,
    which counts every holder as the test's own try_acquire() does. `waits_out_tests` leaves
    an account whose only missing seat is held by another test out of the third: the asker
    will wait for that test to end (a run testing on several accounts, second_pick())."""
    from . import connection_limits as connlim
    from .account_blocks import blocked_account_ids
    from .account_links import unusable_reasons
    accounts = {r.account_id for r in rows}
    if waits_out_tests:
        standing = connlim.test_seat_standing(accounts)
        full = {a for a in accounts if standing.get(a) == connlim.SEAT_NONE}
    else:
        standing = connlim.seat_standing(accounts, 'test')
        full = {a for a in accounts if standing.get(a) != connlim.SEAT_FREE}
    return blocked_account_ids(None), unusable_reasons(accounts), full


#: standing()'s answers: what an account can do for a run that tests on several at once.
STAND_FREE = 'free'        # it can take a test now
STAND_WAIT = 'wait'        # its seat is held by another test, which ends by itself
STAND_CANNOT = 'cannot'    # a recording or a viewer has its connection, a block, switched off
STANDINGS = (STAND_FREE, STAND_WAIT, STAND_CANNOT)


def standing(accounts: dict) -> dict:
    """{account id: (STAND_*, why)} for `accounts` ({id: name}), asked now: what each
    account's worker in a health check may do next (channel_tester._run_channel_loop).
    `why` is the reason as an account's line on the check's card says it (cannot_words()),
    '' for STAND_FREE. Advisory, as pick() is: it decides who tries, and the test's own try_acquire() still decides who connects.
    A fixed handful of reads for any number of accounts."""
    from . import connection_limits as connlim
    from .account_blocks import blocked_account_ids
    from .account_links import unusable_reasons
    ids = set(accounts)
    blocked, off = blocked_account_ids(None), unusable_reasons(ids)
    seats = connlim.test_seat_standing(ids)
    out = {}
    for account_id in accounts:
        seat = seats.get(account_id, connlim.SEAT_NONE)
        if account_id in off or account_id in blocked or seat == connlim.SEAT_NONE:
            out[account_id] = (STAND_CANNOT, cannot_words(account_id, blocked, off))
        elif seat == connlim.SEAT_HELD_BY_TEST:
            out[account_id] = (STAND_WAIT, 'Another test is using its login')
        elif seat == connlim.SEAT_FREE:
            out[account_id] = (STAND_FREE, '')
        else:
            raise ValueError(f'unknown seat standing {seat!r}')
    return out


def carriers(streams, cfg=None, never=frozenset()) -> tuple:
    """(rows, names) for a run's `streams` (fold()'s answer): `rows` is, per stream and in
    the same order, {account id: Pick} of the row each account would test, and `names` is
    {account id: account name} for every account in it.

    Every account that carries a stream is in it, not only the ones whose row the check
    lists (dev/changelog/2438): a merged channel or a collection holds the provider's channel
    and lists one account's row for it, so its other accounts would sit idle. A listed row is
    its account's row; an account with none gets its best row the provider still lists
    (duplicate_streams.playable_rows_by_stream()). Left out are what a person said no to: a
    row whose own health checks are off, a row in `never` (as in pick()), and an account
    whose logins or hosts are all switched off. An account under a block is kept, since a
    block can end mid-run: standing() keeps tests off it until then, and says so.

    A stream whose listed rows are all gone since the run was put together is an empty dict.
    A fixed handful of reads per 500 streams and one per account, never one per stream."""
    from .account_links import unusable_reasons
    from .duplicate_streams import playable_rows_by_stream, row_key
    loaded = {c.id: c for c in _load([t.id for targets in streams for t in targets])}
    copies = {key: [c for c in found if c.id not in never and c.test_enabled]
              for key, found in playable_rows_by_stream(loaded.values(), cfg).items()}
    off = unusable_reasons({c.account_id for found in copies.values() for c in found})
    rows, names = [], {}
    for targets in streams:
        by_account: dict = {}
        present = [loaded[t.id] for t in targets if t.id in loaded]
        for ch in present:
            if ch.account_id in by_account:
                continue
            names[ch.account_id] = _account_name(ch)
            by_account[ch.account_id] = Pick(
                ch.id, ch.name, ch.stream_url, ch.account_id, names[ch.account_id],
                PICK_TARGET if ch is present[0] else PICK_OTHER_TARGET, '')
        for ch in copies.get(row_key(present[0]), ()) if present else ():
            if ch.account_id in by_account or ch.account_id in off:
                continue
            names[ch.account_id] = _account_name(ch)
            # Said only when the names differ: the log would otherwise name a channel the
            # check's own list does not have.
            why = '' if ch.name == present[0].name else f'This account\'s copy of "{present[0].name}".'
            by_account[ch.account_id] = Pick(
                ch.id, ch.name, ch.stream_url, ch.account_id, names[ch.account_id], PICK_COPY, why)
        rows.append(by_account)
    return rows, names


def _can_take(ch, blocked, off, full) -> bool:
    return (ch.account_id not in blocked and ch.account_id not in off
            and ch.account_id not in full)


def _load(channel_ids) -> list:
    """The Channel rows for `channel_ids`, in that order, accounts loaded; a row that has
    been deleted since the run began is left out."""
    from sqlalchemy.orm import joinedload
    from .database import Channel
    ids = list(channel_ids)
    rows = {}
    for start in range(0, len(ids), 900):
        rows.update((c.id, c) for c in Channel.query.options(joinedload(Channel.account))
                    .filter(Channel.id.in_(ids[start:start + 900])))
    return [rows[i] for i in ids if i in rows]


def pick(target_ids, cfg=None, never=frozenset(), waits_out_tests: bool = False) -> Optional[Pick]:
    """The row to test for the stream whose targets are `target_ids`, asked now
    (DESIGN-provider-streams.md 6.1): the first target when its account can take a test,
    else the first other target whose account can, else the best copy the check does not
    list whose account can (duplicate_streams.usable_copies(), less a copy whose own health
    checks are switched off). With nobody able to, the first target again, so the skip that
    follows names its own account as it always has. None when every target is gone.

    `never` is the ids this check lists and skips: a group member whose Health check switch
    is off in the group, a channel a category's check leaves out. That switch is a person's
    answer (the participation-switch rule), so such a row never stands in for a target
    either, however its account is doing.

    "Can take a test" is advisory, as connection_limits.at_limit() documents: it
    chooses which row to try, and the test's own try_acquire() still decides.
    `waits_out_tests` as in second_pick(): for a run whose accounts each have a worker, an
    account busy with another test only is still able, and runs this when that is over."""
    from .duplicate_streams import usable_copies
    targets = _load(target_ids)
    if not targets:
        return None
    first = targets[0]
    if len(targets) == 1 and not first.is_duplicate_stream:
        return Pick(first.id, first.name, first.stream_url, first.account_id, _account_name(first), PICK_TARGET, '')
    listed = {t.id for t in targets}
    copies = [c for c in usable_copies(first, cfg)
              if c.id not in listed and c.id not in never and c.test_enabled]
    blocked, off, full = _usable_now(targets + copies, waits_out_tests)
    if _can_take(first, blocked, off, full):
        return Pick(first.id, first.name, first.stream_url, first.account_id, _account_name(first), PICK_TARGET, '')
    reason = _why_not(first, blocked, off, full)
    for kind, rows in ((PICK_OTHER_TARGET, targets[1:]), (PICK_COPY, copies)):
        for ch in rows:
            if _can_take(ch, blocked, off, full):
                return Pick(ch.id, ch.name, ch.stream_url, ch.account_id, _account_name(ch), kind,
                            f'Testing the copy of "{first.name}" on account "{_account_name(ch)}": '
                            f'{reason}.')
    return Pick(first.id, first.name, first.stream_url, first.account_id, _account_name(first), PICK_TARGET, '')


def second_pick(first_channel_id: int, target_ids, cfg=None, never=frozenset(),
                waits_out_tests: bool = False) -> Optional[Pick]:
    """The one copy to test after `first_channel_id`'s test could not be called the stream's
    (DESIGN-provider-streams.md 4.3): a row of the same stream on a DIFFERENT account that
    can take a test now. A copy that shares neither a login nor a stream host with the first
    is preferred, since its answer rules out the most; one that shares both proves nothing
    and is never used. Among equals a row the check lists goes before one it does not, then
    the better score. When the first test ran on a row the check does not list, a listed row
    goes before everything: that failure is not the listed row's answer, so testing another
    unlisted copy could leave the check with no result for a channel it was asked about. None when no such copy exists - nothing is learned then, and nothing
    else is tried. `never` as in pick(): a row the check lists and skips is not tested.
    `waits_out_tests`: an account busy with another test only still counts as able, for a run
    that hands the second test to that account's own worker to run when it is free."""
    from .database import Channel
    from .duplicate_streams import copies_by_independence
    first = db.session.get(Channel, first_channel_id)
    if first is None:
        return None
    listed = set(target_ids)
    copies = _second_copies(first, cfg, never)
    if not copies:
        return None
    blocked, off, full = _usable_now(copies, waits_out_tests)
    ranked = []
    for order, (shared, ch) in enumerate(copies_by_independence(first, copies)):
        if not _can_take(ch, blocked, off, full):
            continue
        unlisted = 0 if ch.id in listed else 1
        ranked.append((unlisted if first.id not in listed else 0, shared, unlisted, order, ch))
    if not ranked:
        return None
    ch = min(ranked, key=lambda r: r[:4])[4]
    return Pick(ch.id, ch.name, ch.stream_url, ch.account_id, _account_name(ch), PICK_COPY,
                f'Testing "{first.name}" once more on account "{_account_name(ch)}", to learn '
                f'whether that failure was the stream\'s or account "{_account_name(first)}"\'s.')


def _second_copies(first, cfg, never, usable_now: bool = True):
    """The rows a second test of `first`'s stream may be run on. `usable_now` False keeps the
    ones on an account that is blocked or switched off at the moment."""
    from .duplicate_streams import playable_copies, usable_copies
    copies = usable_copies(first, cfg) if usable_now else playable_copies(first, cfg)
    return [c for c in copies
            if c.account_id != first.account_id and c.id not in never and c.test_enabled]


def has_second_copy(first_channel_id: int, cfg=None, never=frozenset()) -> bool:
    """Whether `first_channel_id`'s stream has a row on another account a second test could
    ever be run on, whatever that account's state right now (blocked, switched off, full).
    False is "this stream has no such copy", a different answer from "it has one and none can
    take a test now" (second_pick() returning None over a True here)."""
    from .database import Channel
    first = db.session.get(Channel, first_channel_id)
    return first is not None and bool(_second_copies(first, cfg, never, usable_now=False))


def needs_second(test) -> bool:
    """Whether `test`'s result leaves the stream unanswered, so one copy on another account
    is worth a test: a failure that is the account's, or not yet anyone's. A stream fact
    (it played, or the offline clip) answered already, and a test with no scope observed
    nothing (never ran, interrupted) and is not a reason to open a second connection. Every
    scope is named."""
    scope = test.scope if test is not None else None
    if scope in (SCOPE_ACCOUNT, SCOPE_UNCONFIRMED):
        return True
    if scope == SCOPE_STREAM or scope is None:
        return False
    raise ValueError(f'unknown observation scope {scope!r}')


def settle(first_test_id: int, second_test_id: int, cfg) -> str:
    """Record that `second_test_id` was run to settle `first_test_id`, and raise what the
    pair of answers allows (DESIGN-provider-streams.md 4.3). Returns a SETTLED_*. Mutates
    and does NOT commit: the caller's one retry_on_locked unit owns it.

    - The second played: an unconfirmed first failure was its account's.
    - The second failed and not for an account reason (the offline clip, or another failure
      that could be either): the stream is the problem, and each of the two that was
      unconfirmed becomes the stream's.
    - The second failed for an account reason, or observed nothing: nothing was learned.

    A first failure that was already the account's is never raised: it was known whose it
    was, and the second test was the stream's one chance of an answer in this run."""
    from .database import ChannelTest
    from .health_recompute import SOURCE_TEST, raise_scope
    from .stream_outcome import OUT_PLAYED, stored_outcome
    first = db.session.get(ChannelTest, first_test_id)
    second = db.session.get(ChannelTest, second_test_id)
    if first is None or second is None:
        return SETTLED_NOTHING
    second.confirms_test_id = first.id
    if second.scope == SCOPE_STREAM and stored_outcome(second) == OUT_PLAYED:
        if first.scope == SCOPE_UNCONFIRMED:
            raise_scope(SOURCE_TEST, first.id, SCOPE_ACCOUNT, cfg)
        return SETTLED_ACCOUNT
    if second.scope in (SCOPE_STREAM, SCOPE_UNCONFIRMED):
        if first.scope != SCOPE_UNCONFIRMED:
            return SETTLED_NOTHING
        raise_scope(SOURCE_TEST, first.id, SCOPE_STREAM, cfg)
        if second.scope == SCOPE_UNCONFIRMED:
            raise_scope(SOURCE_TEST, second.id, SCOPE_STREAM, cfg)
        return SETTLED_STREAM
    if second.scope == SCOPE_ACCOUNT or second.scope is None:
        return SETTLED_NOTHING
    raise ValueError(f'unknown observation scope {second.scope!r}')


SETTLED_WORDS = {
    SETTLED_STREAM: 'It failed there too, so the failure is counted as the stream\'s, on every '
                    'account\'s copy.',
    SETTLED_ACCOUNT: 'It played there, so the first failure is counted against its own account '
                     'only.',
    SETTLED_NOTHING: 'That did not answer it, so the first failure stays on its own copy. No '
                     'other copy is tried.',
}


def coverage(channels, latest_by_channel, for_job_id=None) -> dict:
    """{channel id: {...}} for the rows among `channels` whose answer in `latest_by_channel`
    (an app/test_lookup.py answer for the same job) is not a test of the row itself, for a
    check's page to say so on the row (DESIGN-provider-streams.md 6.1: a row with no test
    and no reason looks like a row the check forgot):

    - `kind: 'covered'`: the row reads a test of another copy of its stream. `channel_id`,
      `channel_name`, `account_name` and `account_color` name the copy that was tested.
    - `kind: 'not_shared'`: the row has no newer answer than a test of another copy that
      failed for a reason about that copy's account, or one not yet known to be the
      stream's, so that result is not this row's. The same fields name that copy.

    `for_job_id` narrows the second kind to one check's tests (None for any). A fixed number
    of queries, none per row."""
    from .database import ChannelTest
    from .test_lookup import stream_rows
    out = {}
    stood_in = {ch.id: latest_by_channel[ch.id] for ch in channels
                if ch.id in latest_by_channel and latest_by_channel[ch.id].channel_id != ch.id}
    reach = stream_rows(ch.id for ch in channels)
    # The latest test of each row of these streams, of any scope: a row's own answer loses
    # to a newer one on a copy only for saying "that one was not yours".
    others = {c for rows in reach.values() for c in rows}
    newest = {}
    for start in range(0, len(others), 900):
        chunk = sorted(others)[start:start + 900]
        q = (db.session.query(ChannelTest.channel_id, db.func.max(ChannelTest.id))
             .filter(ChannelTest.channel_id.in_(chunk), ChannelTest.test_ended_at.isnot(None)))
        if for_job_id is not None:
            q = q.filter(ChannelTest.job_id == for_job_id)
        newest.update(q.group_by(ChannelTest.channel_id).all())
    unshared = {}
    for ch in channels:
        if ch.id in stood_in:
            continue
        own = latest_by_channel.get(ch.id)
        best = max(((newest[c], c) for c in reach.get(ch.id, ()) if c != ch.id and c in newest),
                   default=None)
        if best is not None and (own is None or best[0] > own.id):
            unshared[ch.id] = best
    scopes = {}
    ids = sorted({tid for tid, _ in unshared.values()})
    for start in range(0, len(ids), 900):
        scopes.update(db.session.query(ChannelTest.id, ChannelTest.scope)
                      .filter(ChannelTest.id.in_(ids[start:start + 900])).all())
    names = {c.id: c for c in _load(sorted({t.channel_id for t in stood_in.values()}
                                           | {c for _, c in unshared.values()}))}

    def _named(kind, cid):
        src = names.get(cid)
        account = src.account if src is not None else None
        return {'kind': kind, 'channel_id': cid,
                'channel_name': src.name if src is not None else f'channel {cid}',
                'account_name': _account_name(src) if src is not None else '',
                'account_color': account.color if account is not None else None}

    for cid, t in stood_in.items():
        out[cid] = _named('covered', t.channel_id)
    for cid, (tid, other) in unshared.items():
        # Only a result that did not reach this row: a stream-scoped one would have been
        # its answer already.
        if scopes.get(tid) in (SCOPE_ACCOUNT, SCOPE_UNCONFIRMED):
            out[cid] = _named('not_shared', other)
    return out
