"""The duplicate fold: which channels are one stream, and which copy of each is kept.

Two channels are the same stream when they share a KEY, and a channel has exactly one:

    provider key   (the account's provider, the channel's provider_stream_id)
                   when the account is on a provider AND the channel has an id
    URL key        the channel's stream_url
                   otherwise

Everything here is a derived cache with one writer, this module, the same kind of column as
`Channel.hidden`:

* `Channel.duplicate_cluster_id` - the lowest channel id among the channels sharing this
  channel's key, NULL when it shares its key with nobody. `Channel.is_duplicate_stream` is
  that column read as a yes/no, not a second stored fact.
* `Channel.is_duplicate_loser` - True on every member of a cluster except the one kept.
  No search hides a copy on it: a search row is a provider channel, shown as the copy kept
  (channel_search._is_lead(), dev/changelog/2030, dev/changelog/2039).

**The keep rule is a CASCADE** - each rung only gets a say when the one above it ties: not
hidden, then still in the provider's feed (listed by the account's last sync, then not gone
for `sync.channel_missing_after_days`), then the best health score, then the lowest
channel id. (Group membership was a rung until a member became the stream itself, which
every copy of it shares: dev/changelog/2032. "Already in the guide" was one until a guide
row became the stream's too: dev/changelog/2043.) `keep_order()` is its one
spelling, ranked over `_ranking_inputs()`.

**Stored, not ranked per search, and that is measured** (dev/changelog/1172). Ranking in the
search query was fine while a URL match flagged ~1,600 rows; with accounts on a provider
the flagged set was 154,733 of 201,057 channels and one channel search went from 0.8s to
6.6s, because the window is re-ranked in the row query and again in every facet aggregate.

**What keeps the stored answer current.** Cluster membership and the feed rung move only at
a sync, a provider change, a re-normalization or a channel delete, and each of those runs
`recompute()` over the whole table. The other rungs move one channel at a time, and
those re-rank only the clusters involved through `rerank()`:

* hidden changes, from `channel_hiding.recompute()`, which every one of them already
  passes through;
* health score and manual adjustment written through the ORM, from the session's
  after-flush listener below.

The cascade has no guide rung: "its own guide row" is the provider channel's answer and
every row of a stream holds the same copy of it (dev/changelog/2043), so it ranks nothing.

A bulk `UPDATE channels SET health_score ...` reaches neither and must call
`rerank()` itself; `tests/test_static_invariants.py::DuplicateFoldWriteTests` fails on
one that does not say so.

The worst a missed re-rank can do is show the wrong copy as kept until the next sync: one
member of every cluster is always the one not flagged, so nothing leaves the search.

Design: dev/docs/DESIGN-account-providers.md §8.
"""
import contextlib
import contextvars
import logging

from flask import g, has_request_context
from sqlalchemy import and_, case, event, func, inspect, null, or_, select, update

from . import db
from .database import Account, Channel, ChannelGroupMember, Provider
from .db_utils import chunked, in_ids, retry_on_locked

log = logging.getLogger(__name__)

#: The Channel attributes whose ORM change re-ranks that channel's cluster.
_RANK_INPUTS = ('health_score', 'manual_health_adjustment')

_suspended = contextvars.ContextVar('duplicate_fold_suspended', default=False)


@contextlib.contextmanager
def suspended():
    """Run a block with the fold's writers switched off.

    For the migration runner alone: its steps run ORM code against a database whose channels
    table does not have these columns yet, and a re-rank there is a "no such column" that
    aborts the upgrade. Migration 88 registers the obligation to compute everything once the
    schema is current, so nothing is lost by skipping the writes before it."""
    token = _suspended.set(True)
    try:
        yield
    finally:
        _suspended.reset(token)


# ---------------------------------------------------------------------------
# The key and the cascade, as SQL
# ---------------------------------------------------------------------------

def in_any_group_expr():
    """"Is this channel in any channel group at all", as a correlated EXISTS. ANY group,
    deliberately - a channel in a group nobody records from is still one the user curated
    (dev/changelog/759). A member is a provider channel, so this is true of every account's
    row of a member's stream (dev/changelog/2032), which is also why the keep rule below
    has no group rung: the rows it ranks against each other are one stream."""
    return select(ChannelGroupMember.id).where(
        ChannelGroupMember.provider_channel_id == Channel.provider_channel_id
    ).correlate(Channel).exists()


def effective_health():
    """The score the badges show: the observed score plus the manual adjustment.

    Deliberately unclamped. `health_score_badge` clamps to 0-100 for display, but clamping
    cannot move a value across the 80 or 50 cut points, so banding on the raw sum is the same
    answer with one less expression in every query.
    """
    return Channel.health_score + Channel.manual_health_adjustment


def _missing_days_cfg(cfg):
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    return cfg


def unlisted_expr():
    """1 for a row its account's last sync did not list, else 0, as SQL over `Channel`
    (accounts.unlisted_channel_expr() over accounts.last_sync_bounds(), read here once per
    statement). The feed rung's first half: a copy the last sync listed is kept over one it
    did not, at once and not only after `sync.channel_missing_after_days`. A provider that
    re-lists a stream under a new row keeps the stream's place everywhere that points at
    it, a channel group's member first (dev/changelog/2032)."""
    from .accounts import last_sync_bounds, unlisted_channel_expr
    return case((unlisted_channel_expr(last_sync_bounds()), 1), else_=0)


def missing_expr(cfg=None, joined: bool = False):
    """The 'missing from the feed' condition the Missing badge uses - one definition, in
    accounts.missing_channel_expr()."""
    from .accounts import missing_channel_expr
    return missing_channel_expr(_missing_days_cfg(cfg), joined=joined)


def key_columns() -> tuple:
    """(keyed, key_provider, key, key_own): the fold's key as SQL over `Channel` joined to
    its `Account`, and its one spelling. Rows are one stream when all three of the last
    values match. `keyed` says the row is keyed on (provider, stream id) and not on its URL.
    A URL with no scheme is malformed or truncated, not a duplicate signal: `key_own` is the
    row's own id there, so it never shares a partition."""
    keyed = and_(Channel.provider_stream_id.isnot(None), Account.provider_id.isnot(None))
    return (keyed,
            case((keyed, Account.provider_id), else_=null()),
            case((keyed, Channel.provider_stream_id), else_=Channel.stream_url),
            case((Channel.stream_url.contains('://'), null()), else_=Channel.id))


def _ranking_inputs(cfg, *where):
    """One row per channel carrying its key and everything the keep rule reads, as a
    subquery joined to its account.

    Evaluated here once per row and ranked in the query around it, rather than spelled as
    correlated expressions inside the window: on 201,057 channels the same recompute took
    3.4s with the account lookups inside the PARTITION BY and ORDER BY and 1.2s with them
    resolved first (dev/changelog/1172)."""
    _keyed, key_provider, key, key_own = key_columns()
    stmt = select(
        Channel.id.label('id'),
        key_provider.label('key_provider'),
        key.label('key'),
        key_own.label('key_own'),
        Channel.duplicate_cluster_id.label('cluster'),
        Channel.hidden.label('hidden'),
        unlisted_expr().label('unlisted'),
        missing_expr(cfg, joined=True).label('missing'),
        effective_health().label('health'),
    ).join(Account, Account.id == Channel.account_id)
    if where:
        stmt = stmt.where(*where)
    return stmt.subquery()


def keep_order(inputs) -> list:
    """The keep-rule cascade as an ORDER BY over `_ranking_inputs()` - rank 1 is the copy
    kept. Its one spelling.

    **The hidden rung is at the top and is not optional**: a hidden channel that won a
    cluster would take every visible copy out of the search with it (dev/changelog/775).
    The feed rung sits directly under it for the same reason one step removed - a copy the
    provider stopped listing must not hold a live copy folded behind it. SQLite sorts NULL
    lowest, so DESC puts a never-scored channel behind a scored one."""
    c = inputs.c
    return [c.hidden.asc(), c.unlisted.asc(), c.missing.asc(), c.health.desc(),
            c.id.asc()]


# ---------------------------------------------------------------------------
# The writers
# ---------------------------------------------------------------------------

def recompute(cfg=None) -> int:
    """Rewrite `duplicate_cluster_id` and `is_duplicate_loser` for the whole table.

    Derives every value from the current rows rather than from a diff, so running it twice
    is always safe. One UPDATE ... FROM that touches only the rows whose answer moved: no id
    list crosses into Python, and there is no state in which the cluster column is new and
    the loser column is old.

    Does NOT commit - the caller owns the commit (`recompute_and_commit()` is the bare
    closure most callers want). Returns the number of rows whose answer changed."""
    if _suspended.get():
        return 0
    db.session.flush()
    before = _observed_streams()
    inputs = _ranking_inputs(cfg)
    partition = [inputs.c.key_provider, inputs.c.key, inputs.c.key_own]
    ranked = select(
        inputs.c.id,
        func.count().over(partition_by=partition).label('n'),
        func.min(inputs.c.id).over(partition_by=partition).label('first_id'),
        func.row_number().over(partition_by=partition,
                               order_by=keep_order(inputs)).label('rn'),
    ).subquery()
    cluster = case((ranked.c.n > 1, ranked.c.first_id), else_=null())
    loser = case((and_(ranked.c.n > 1, ranked.c.rn > 1), True), else_=False)
    changed = db.session.execute(
        update(Channel)
        .where(Channel.id == ranked.c.id,
               or_(Channel.duplicate_cluster_id.is_distinct_from(cluster),
                   Channel.is_duplicate_loser != loser))
        .values(duplicate_cluster_id=cluster, is_duplicate_loser=loser)
        .returning(Channel.id),
        execution_options={'synchronize_session': False}).scalars().all()
    if changed:
        _queue_rescores(before)
    # Every recompute, whether or not a cluster moved: a new row that shares its key with
    # nobody changes no fold column and still needs its provider channel.
    from . import provider_channels
    stats = provider_channels.assign(cfg, changed)
    if stats.get('merged'):
        # Two channels became one: a group that held both now holds it once.
        from . import channel_groups
        channel_groups.repoint_merged_members()
    if stats.get('merges') or stats.get('removed_ids'):
        # And the IPTV output's own pointers follow a merge, or go with a channel that went.
        from . import output_feed
        output_feed.provider_channels_changed(stats.get('merges') or {}, stats.get('removed_ids') or ())
    # And the guide, which is the provider channel's (dev/changelog/2039). Every recompute:
    # a channel whose last row went but that something still points at is found here too.
    from . import epg_sources
    epg_sources.provider_channels_changed(stats.get('merges') or {},
                                          stats.get('removed_ids') or ())
    # And the sports matches, which are of a provider channel (dev/changelog/2044).
    if stats.get('merges') or stats.get('removed_ids'):
        from . import sports_match
        sports_match.provider_channels_changed(stats.get('merges') or {}, stats.get('removed_ids') or ())
    # And a person's answers about a channel, which every row of it holds a copy of
    # (dev/changelog/2042).
    from . import channel_answers
    channel_answers.fold_changed(stats)
    # And the hide pass, for a row that came onto or off a stream a group holds: a group
    # protects every row of its member's stream (dev/changelog/2145).
    from . import channel_hiding
    channel_hiding.fold_changed(stats)
    # And what the lineups say about each channel, which is decided from the channels and
    # carriers this just settled (dev/changelog/2046).
    from . import provider_lineups
    provider_lineups.fold_changed()
    return len(changed)


def is_suspended() -> bool:
    """Whether recompute() is switched off right now, so a caller that needed it to run
    knows it did not."""
    return bool(_suspended.get())


def _observed_streams() -> dict:
    """{channel id: frozenset of the ids of its stream's rows} for every row whose score reads
    a fact about its stream (`Channel.stream_observed`), as the stored fold has it right now.
    Two small queries off the partial index and the cluster index: the rows somebody has
    observed are a few hundred of a table of hundreds of thousands (dev/changelog/1883)."""
    observed = db.session.execute(
        select(Channel.id, Channel.duplicate_cluster_id)
        .where(Channel.stream_observed)).all()
    clusters = sorted({cluster for _cid, cluster in observed if cluster is not None})
    members = {}
    for chunk in chunked(clusters, 500):
        for cid, cluster in db.session.execute(
                select(Channel.id, Channel.duplicate_cluster_id)
                .where(Channel.duplicate_cluster_id.in_(chunk))):
            members.setdefault(cluster, set()).add(cid)
    return {cid: frozenset(members[cluster]) if cluster is not None else frozenset({cid})
            for cid, cluster in observed}


def _queue_rescores(before: dict) -> int:
    """Queue a score replay for every row of a stream somebody has observed whose set of
    copies this recompute changed (HealthRescorePending), in the transaction that moved the
    fold: a copy that joined reads facts it did not, and one that left stops reading them
    (dev/docs/DESIGN-provider-streams.md 5.3). A cluster that only changed its id (its lowest
    row went) or its kept copy queues nothing. `before` is `_observed_streams()` from before
    the write. health_recompute.settle_stream_changes() does the replays, after the commit."""
    if not before:
        return 0
    after = _observed_streams()
    owed = set()
    for cid, was in before.items():
        now = after.get(cid, frozenset())
        if was != now:
            owed |= was | now
    return _queue(owed)


@retry_on_locked()
def _recompute_and_commit() -> None:
    recompute()
    db.session.commit()


def recompute_and_commit() -> None:
    """`recompute()` as its own retried commit unit, then the score replays it queued, in
    theirs. The commit unit is kept bare: whatever else shares a `retry_on_locked` closure
    with a whole-table write is redone on every lock retry and holds the write lock while it
    runs (dev/changelog/685)."""
    _recompute_and_commit()
    from .health_recompute import settle_stream_changes
    settle_stream_changes()
    # A merge leaves the channel it folded into owing a re-resolve of its guide, which
    # commits in chunks and so cannot run inside the recompute (dev/changelog/2039).
    from . import epg_sources
    epg_sources.settle_owed_guides()


def rerank(channel_ids, cfg=None) -> int:
    """Re-rank the clusters these channels belong to, after something the cascade reads
    changed on them. Membership is not re-derived - that is `recompute()`'s job - so this
    is an index seek per cluster and costs nothing for a channel in none.

    Does NOT commit, and does not flush: the caller's change must already be on the
    connection (`channel_hiding.recompute()` and the after-flush listener both guarantee
    it)."""
    if _suspended.get():
        return 0
    ids = {int(cid) for cid in channel_ids if cid is not None}
    if not ids:
        return 0
    return _rerank_ids(db.session, ids, cfg)


def stream_key():
    """Which stream a channel row is, as a SQL expression over `Channel`: the id of its
    provider channel (app/provider_channels.py), which never changes. Two rows with one value
    are one provider stream however many accounts carry it; rows of one name on one account
    with different provider stream ids are different streams and get different values. The
    one spelling of the unit a game's counts are taken in (dev/changelog/1879).

    A row a sync inserted and the recompute has not reached yet names no provider channel;
    it keys as `own_key()` of itself, a negative number no provider channel id can equal."""
    return func.coalesce(Channel.provider_channel_id, -Channel.id)


def own_key(channel_id) -> int:
    """The stream key of a channel row that names no provider channel: a row the recompute
    has not reached, or one that is gone. What a `{channel id: stream key}` lookup falls back
    to, never the bare channel id, which is a number some provider channel also has."""
    return -int(channel_id)


def stream_keys(channel_ids) -> dict:
    """{channel id: stream_key()} for these channels, one query per 900 ids (none for no ids)."""
    ids = sorted({c for c in channel_ids if c is not None})
    out = {}
    for chunk in chunked(ids, 900):
        out.update(db.session.execute(
            select(Channel.id, stream_key()).where(Channel.id.in_(chunk))).all())
    return out


def same_stream_ids(channel_id) -> frozenset:
    """The other channels that are the same stream as `channel_id` (its cluster, less itself),
    read from the stored fold: what a play leaving a dead feed keeps out of its walk, since a
    copy of a stream that just died is most likely dead too (output_feed._failover()). Empty
    for a channel in no cluster. One query."""
    if channel_id is None:
        return frozenset()
    cluster = select(Channel.duplicate_cluster_id).where(Channel.id == channel_id).scalar_subquery()
    rows = db.session.execute(
        select(Channel.id).where(Channel.duplicate_cluster_id.isnot(None),
                                 Channel.duplicate_cluster_id == cluster,
                                 Channel.id != channel_id)).scalars()
    return frozenset(rows)


def stream_copy_rows(channel) -> list:
    """Every other row of `channel`'s stream, lowest id first: its cluster, less itself. A
    copy the provider has stopped listing or a person has hidden is still the same stream and
    is included, which is what a fact about the stream has to reach (dev/changelog/1883);
    `playable_copies()` is the narrower list a play may use. No query for a channel in no
    cluster, one otherwise."""
    if channel is None or channel.duplicate_cluster_id is None:
        return []
    return list(db.session.execute(
        select(Channel)
        .where(Channel.duplicate_cluster_id == channel.duplicate_cluster_id,
               Channel.id != channel.id)
        .order_by(Channel.id.asc())).scalars())


def queue_rescores_for_deleted(channel_ids=None, account_id=None) -> int:
    """Queue a score replay for the surviving copies of channels that are about to be
    deleted, when their stream is one somebody has observed. Call BEFORE the delete, in its
    unit: afterwards the rows and their observations are gone, the fold's own recompute sees
    a cluster that merely shrank by a row nobody can name, and the copies would go on
    counting facts that no longer exist (dev/changelog/1883). `channel_ids` names the rows
    going, or `account_id` every row of an account that is. Does not commit. Returns how many
    rows were queued."""
    # Off the partial index first: the rows somebody has observed are few, whatever is going.
    observed = select(Channel.id, Channel.duplicate_cluster_id).where(
        Channel.stream_observed, Channel.duplicate_cluster_id.isnot(None))
    going = {int(c) for c in channel_ids or () if c is not None}
    if account_id is not None:
        rows = db.session.execute(observed.where(Channel.account_id == account_id)).all()
    else:
        rows = [r for r in db.session.execute(observed).all() if r[0] in going]
    owed = set()
    for chunk in chunked(sorted({cluster for _cid, cluster in rows}), 500):
        staying = select(Channel.id).where(Channel.duplicate_cluster_id.in_(chunk))
        if account_id is not None:
            staying = staying.where(Channel.account_id != account_id)
        owed.update(db.session.execute(staying).scalars())
    return _queue(owed - going)


def queue_rescores(channel_ids) -> int:
    """Queue a score replay for these rows, whose own history just gained another row's
    (health_recompute.rehome_rows()). Does not commit. Returns how many were queued."""
    return _queue(set(channel_ids))


def _queue(owed) -> int:
    """Write a HealthRescorePending row for each of `owed` that is a live channel and not
    already queued, and mark the request (if there is one) as owing a settle."""
    from .database import HealthRescorePending
    queued = 0
    for chunk in chunked(sorted(owed), 500):
        have = {c for (c,) in db.session.execute(
            select(HealthRescorePending.channel_id)
            .where(HealthRescorePending.channel_id.in_(chunk)))}
        for cid in db.session.execute(select(Channel.id).where(Channel.id.in_(chunk))).scalars():
            if cid not in have:
                db.session.add(HealthRescorePending(channel_id=cid))
                queued += 1
    if queued:
        db.session.flush()
        if has_request_context():
            g.health_rescore_queued = True
    return queued


def playable_copies(channel, cfg=None) -> list:
    """The other rows of `channel`'s stream that could play in its place, best first: its
    cluster, less itself and less any copy the provider has stopped listing, by the score the
    badges show and then the lowest id. A hidden copy is kept - hiding is about what a search
    shows, and the stream behind it plays the same. Whose account may be used is the caller's
    to narrow. No query for a channel in no cluster, one otherwise (dev/changelog/1876)."""
    if channel is None or channel.duplicate_cluster_id is None:
        return []
    return list(db.session.execute(
        select(Channel)
        .where(Channel.duplicate_cluster_id == channel.duplicate_cluster_id,
               Channel.id != channel.id, ~missing_expr(cfg))
        .order_by(effective_health().desc(), Channel.id.asc())).scalars())


def playable_rows_by_stream(channels, cfg=None) -> dict:
    """{row_key(): [rows]} for the clusters `channels` are in: every row of each that the
    provider still lists, `channels`' own among them, best first as playable_copies() orders
    one. The batched form for a caller holding many rows at once (a group's members): one
    query per 500 clusters, none when no row is in a cluster."""
    clusters = sorted({ch.duplicate_cluster_id for ch in channels
                       if ch is not None and ch.duplicate_cluster_id is not None})
    out: dict = {}
    for chunk in chunked(clusters, 500):
        for row in db.session.execute(
                select(Channel)
                .where(Channel.duplicate_cluster_id.in_(chunk), ~missing_expr(cfg))
                .order_by(effective_health().desc(), Channel.id.asc())).scalars():
            out.setdefault(row_key(row), []).append(row)
    return out


def narrow_copies(copies, blocked, allowed=None) -> list:
    """`copies` less the ones whose account cannot be used right now: an account under a block
    (`blocked`, the caller's one read of account_blocks.blocked_account_ids()), one outside
    `allowed` (None for no such list), and one whose logins or hosts are all switched off
    (account_links.unusable_reasons()). The order is kept. Whether an account has a seat
    free is the caller's to ask afterward, since a play, a test and a recording each ask it
    as a different holder. The one narrowing the IPTV output and a health check share
    (DESIGN-provider-streams.md 3). A fixed handful of queries, none for no copies."""
    kept = [c for c in copies
            if c.account_id not in blocked and (allowed is None or c.account_id in allowed)]
    if not kept:
        return kept
    from .account_links import unusable_reasons
    off = unusable_reasons({c.account_id for c in kept})
    return [c for c in kept if c.account_id not in off]


def usable_copies(channel, cfg=None, blocked=None, allowed=None) -> list:
    """playable_copies() narrowed by narrow_copies(): the other rows of `channel`'s stream on
    an account that could be used right now, best first. `blocked` is read here when the
    caller has not already. No query for a channel in no cluster."""
    copies = playable_copies(channel, cfg)
    if not copies:
        return copies
    if blocked is None:
        from .account_blocks import blocked_account_ids
        blocked = blocked_account_ids(None)
    return narrow_copies(copies, blocked, allowed)


def row_key(channel):
    """stream_key() for a loaded Channel row, or for a stand-in with no such column."""
    return getattr(channel, 'provider_channel_id', None) or own_key(channel.id)


def copies_by_independence(first, copies) -> list:
    """[(shared, copy)] for the `copies` of `first`'s stream that could answer a question
    `first`'s account could not, the order kept: on another account, and not sharing both a
    login and a stream host with `first`, whose answer would prove nothing. `shared` is how
    much the copy still shares with it (0 neither, 1 a login or the host), so the copy that
    rules out the most is the lowest (DESIGN-provider-streams.md 4.3). The one spelling a
    health check's second test and a recording's move share. One read of the logins."""
    from .account_links import host_of, login_siblings
    shared_logins = login_siblings([first.account_id]).get(first.account_id, {})
    first_host = host_of(first.stream_url)
    out = []
    for ch in copies:
        if ch.account_id == first.account_id:
            continue
        same_login = ch.account_id in shared_logins
        same_host = first_host is not None and host_of(ch.stream_url) == first_host
        if same_login and same_host:
            continue
        out.append((int(same_login) + int(same_host), ch))
    return out


def _rerank_ids(session, ids, cfg=None) -> int:
    touched = (select(Channel.duplicate_cluster_id)
               .where(in_ids(Channel.id, ids),
                      Channel.duplicate_cluster_id.isnot(None)))
    inputs = _ranking_inputs(cfg, Channel.duplicate_cluster_id.in_(touched))
    ranked = select(
        inputs.c.id,
        func.row_number().over(partition_by=inputs.c.cluster,
                               order_by=keep_order(inputs)).label('rn'),
    ).subquery()
    loser = case((ranked.c.rn > 1, True), else_=False)
    result = session.execute(
        update(Channel)
        .where(Channel.id == ranked.c.id, Channel.is_duplicate_loser != loser)
        .values(is_duplicate_loser=loser),
        execution_options={'synchronize_session': False})
    if result.rowcount:
        from . import provider_channels
        provider_channels.relead(touched.correlate(None))
    return result.rowcount


def _rerank_after_flush(session, flush_context):
    """Re-rank the clusters of every channel whose cascade inputs this flush wrote."""
    if _suspended.get():
        return
    ids = set()
    for obj in session.dirty:
        if isinstance(obj, Channel):
            attrs = inspect(obj).attrs
            if any(attrs[name].history.has_changes() for name in _RANK_INPUTS):
                ids.add(obj.id)
    if ids:
        _rerank_ids(session, ids)


def install_listener() -> None:
    """Attach the after-flush re-rank to the app's session. Idempotent - create_app() runs
    once per test app in one process."""
    if not event.contains(db.session, 'after_flush', _rerank_after_flush):
        event.listen(db.session, 'after_flush', _rerank_after_flush)


def backfill_fold(cfg) -> None:
    """Discharge migration 88's obligation: compute both columns for a database that just
    gained them. Run from create_app() rather than inside the step because the ranking reads
    `sync.channel_missing_after_days`, and a migration step has no business reading config.

    Gated on the ledger and stamped in the same commit as the work; a recompute, so a retry
    after a crash between the two is harmless."""
    from .migrations import _BF_DUPLICATE_FOLD, finish_obligation, obligation_pending
    if not obligation_pending(_BF_DUPLICATE_FOLD):
        return

    @retry_on_locked()
    def _fold_and_commit():
        changed = recompute(cfg)
        finish_obligation(_BF_DUPLICATE_FOLD)
        db.session.commit()
        return changed

    changed = _fold_and_commit()
    log.info('Backfill: duplicate fold computed (%d channel(s) updated)', changed)



# ---------------------------------------------------------------------------
# Naming a cluster's key
# ---------------------------------------------------------------------------

KEY_PROVIDER = 'provider'
KEY_URL = 'url'


def key_payload(provider_stream_id, provider_name) -> dict:
    """What a cluster is keyed on, for a badge or a page to put into words. `provider_name`
    is None for a channel whose account is on no provider."""
    if provider_name is not None and provider_stream_id is not None:
        return {'kind': KEY_PROVIDER, 'stream_id': provider_stream_id,
                'provider': provider_name}
    return {'kind': KEY_URL}


def describe_key(channel) -> dict:
    """`key_payload()` for one loaded channel. Two primary-key reads - for a page showing
    one channel, never a row loop."""
    account = db.session.get(Account, channel.account_id)
    provider = (db.session.get(Provider, account.provider_id)
                if account is not None and account.provider_id is not None else None)
    return key_payload(channel.provider_stream_id, provider.name if provider else None)


# ---------------------------------------------------------------------------
# Duplicate sets inside one group
# ---------------------------------------------------------------------------

COPY_SAME_URL = 'same_url'
COPY_OTHER_LOGIN = 'other_login'
COPY_SAME_LOGIN = 'same_login'
COPY_SAME_ACCOUNT = 'same_account'


def url_key(url):
    """The fold's URL rule: a URL with no scheme is malformed, not a duplicate signal."""
    return url if url and '://' in url else None


def stream_sets(channels) -> list:
    """The channels in `channels` that are one stream more than once: one list per stream,
    in order of each list's first channel, each in `channels`' order. Two channels are one
    stream when they share an exact stream URL or a stored `duplicate_cluster_id`, and a set
    is the connected whole, so a channel matching one copy by URL and another through a
    provider lands in ONE set. Pure: reads only loaded columns, no query."""
    parent = {ch.id: ch.id for ch in channels}

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_by_key: dict = {}
    for ch in channels:
        for key in (('url', url_key(ch.stream_url)), ('cluster', ch.duplicate_cluster_id)):
            if key[1] is None:
                continue
            first = first_by_key.setdefault(key, ch.id)
            if first != ch.id:
                parent[root(ch.id)] = root(first)

    grouped: dict = {}
    for ch in channels:
        grouped.setdefault(root(ch.id), []).append(ch)
    return [m for m in grouped.values() if len(m) > 1]


def duplicate_sets(channels, lead_of=None) -> list:
    """The channels in `channels` that are one stream more than once, as SETS - one per
    stream - each with the copy a group keeps (its lead) and, for every other copy, which
    copy it duplicates and how (DESIGN-account-providers.md §9, dev/changelog/1175).

    Two channels are one stream when they share an exact stream URL or a stored
    `duplicate_cluster_id`. A set is the connected whole, so a channel matching one copy by
    URL and another by provider stream id lands in ONE set: a group page that showed it in
    two would offer to keep it in one and remove it in the other.

    `lead_of(set_channels)` picks each set's lead and defaults to its first channel. Sets
    come back in order of their first channel, each set's channels in `channels`' order.

    Returns [{'channels': [...], 'lead': channel, 'provider': name or None,
              'copies': {channel_id: {'of': channel, 'situation': COPY_*,
                                      'provider': name or None}}}],
    `provider` naming the provider when the set holds a copy reached through one.

    No query unless a set holds two different URLs; three batched queries when one does."""
    members_list = stream_sets(channels)
    if not members_list:
        return []

    def same_url(a, b):
        return url_key(a.stream_url) is not None and a.stream_url == b.stream_url

    def related(a, b):
        return same_url(a, b) or (a.duplicate_cluster_id is not None
                                  and a.duplicate_cluster_id == b.duplicate_cluster_id)

    by_cluster = [m for m in members_list if len({ch.stream_url for ch in m}) > 1]
    accounts, providers, siblings = {}, {}, {}
    if by_cluster:
        account_ids = {ch.account_id for m in by_cluster for ch in m}
        accounts = {a.id: a for a in db.session.query(Account.id, Account.provider_id)
                    .filter(Account.id.in_(account_ids))}
        provider_ids = {a.provider_id for a in accounts.values() if a.provider_id is not None}
        if provider_ids:
            providers = dict(db.session.query(Provider.id, Provider.name)
                             .filter(Provider.id.in_(provider_ids)))
            from .account_links import login_siblings
            siblings = login_siblings(account_ids)

    def provider_of(ch):
        acct = accounts.get(ch.account_id)
        return providers.get(acct.provider_id) if acct is not None else None

    out = []
    for members in members_list:
        lead = (lead_of(members) if lead_of is not None else None) or members[0]
        copies = {}
        set_provider = None
        for ch in members:
            if ch is lead:
                continue
            # Told against the lead when the two match directly; a copy that joined the set
            # through another copy is told against the first one it does match, because
            # "a duplicate of the lead" would then be a claim nothing measured.
            of = lead if related(ch, lead) else next(o for o in members
                                                     if o is not ch and related(ch, o))
            if same_url(ch, of):
                situation, provider = COPY_SAME_URL, None
            else:
                provider = provider_of(ch)
                if ch.account_id == of.account_id:
                    situation = COPY_SAME_ACCOUNT
                elif of.account_id in siblings.get(ch.account_id, {}):
                    situation = COPY_SAME_LOGIN
                else:
                    situation = COPY_OTHER_LOGIN
                set_provider = set_provider or provider
            copies[ch.id] = {'of': of, 'situation': situation, 'provider': provider}
        out.append({'channels': members, 'lead': lead, 'provider': set_provider,
                    'copies': copies})
    return out


def copy_note(situation, provider) -> str:
    """How one copy duplicates another, in a few words - the one spelling, for the group
    page's badge. The situation is kept because it is what tells a real backup (another
    login) from one that covers nothing (the same login or account)."""
    if situation == COPY_SAME_URL:
        return 'Same stream URL.'
    where = f'Same channel on {provider}' if provider else 'Same channel'
    if situation == COPY_OTHER_LOGIN:
        return f'{where}, through a different login.'
    if situation == COPY_SAME_LOGIN:
        return f'{where}, on the same login.'
    if situation == COPY_SAME_ACCOUNT:
        return f'{where}, on the same account.'
    raise ValueError(f'unknown copy situation {situation!r}')
