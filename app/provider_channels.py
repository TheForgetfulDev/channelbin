"""Provider channels: one stored row per stream, with an id that never changes.

The duplicate fold (app/duplicate_streams.py) says which channel rows are one stream. This
module gives each of those streams a row in `provider_channels` and writes its id on every
row that carries it (`Channel.provider_channel_id`), so something can point at a stream and
still find it after any one account's row of it is deleted.

**One writer.** `assign()` runs inside `duplicate_streams.recompute()`, in the transaction
that writes the fold and with the rows that write moved, and `relead()` inside its re-rank. Nothing else writes the table or the
column (`tests/test_static_invariants.py::ProviderChannelWriteTests`).

**The key is the fold's key.** A row on a provider with a stream id in its URL is the stream
(`provider_id`, `stream_key`), held to one row by a partial unique index. Every other row is
keyed on its URL, and a URL is not a stable thing to store: a host roll rewrites it on every
carrier together. So a URL-keyed channel stores no key and is known by the rows that name it.

**How rows keep their channel when the fold moves** (`_settle()`), in order:

1. An id-keyed channel owns the group of rows that has its key, always.
2. Any other channel follows its lead carrier's group, else the group holding most of its
   rows. It then takes that group's key: a URL-keyed channel whose account joined a provider
   becomes the id-keyed one, and an id-keyed channel whose only carrier left its provider
   becomes URL-keyed. An id-keyed channel never takes a different stream id. A URL-keyed
   one is its rows, whatever key they come to have.
3. Where two channels end up wanting one group, the group's owner wins, else the one with
   most rows there. The other is merged: it keeps its row only as `merged_into_id`, holding no
   key, while something still points at it.
4. A group nobody claims gets a new channel.

A channel with no carrier is kept, as not carried, while anything points at it
(`register_pointer()`), and removed otherwise. A stream an enabled lineup of a provider names
that no sync lists is given a channel here too, in the same recompute (`_name_lineup_streams()`). One kept that way gives up its key when its
provider is deleted.

Design: dev/docs/DESIGN-provider-lineups.md 3.2 and 12, dev/changelog/2029.
"""
import logging
from datetime import datetime

from sqlalchemy import and_, bindparam, case, delete, func, or_, select, text, update
from sqlalchemy.orm import aliased

from . import db
from .database import Account, Channel, Provider, ProviderChannel
from .db_utils import chunked, retry_on_locked

log = logging.getLogger(__name__)

KIND_ID = 'id'
KIND_URL = 'url'

#: Above this many rows to settle, the whole table is read in one query instead of being
#: gathered group by group: a first backfill, or an account joining a provider.
_FULL_READ_AT = 5000

#: Callables returning a SELECT of provider channel ids that something points at. A channel
#: named by one is never removed. Each area that stores a provider channel id registers here.
_pointers = []


#: What every surface that will not open a channel says of it (DESIGN-provider-lineups.md
#: 4.2): the recorder's wait and failure, a health check's skip, an IPTV output play's end,
#: a preview's refusal. One spelling, so a person meets the same words everywhere.
NOT_CARRIED_WORDS = 'none of your IPTV subscriptions lists this channel right now'


def register_pointer(select_ids) -> None:
    """Keep every provider channel `select_ids()` returns: a recording, a group member or
    anything else that stores a provider channel id registers the SELECT of the ids it holds,
    once, at import. Idempotent."""
    if select_ids not in _pointers:
        _pointers.append(select_ids)


def resolve(provider_channel_id):
    """The provider channel an id means now: itself, or the channel it was merged into,
    followed to the end. None for an id that no longer exists. One query per link, and a
    channel that was never merged is one query."""
    seen = set()
    current = provider_channel_id
    while current is not None and current not in seen:
        seen.add(current)
        row = db.session.execute(
            select(ProviderChannel.id, ProviderChannel.merged_into_id)
            .where(ProviderChannel.id == current)).first()
        if row is None:
            return None
        if row.merged_into_id is None:
            return row.id
        current = row.merged_into_id
    log.warning('Provider channel #%s: its merge links loop back on themselves', provider_channel_id)
    return None


def carriers(provider_channel_id) -> list:
    """The channel rows that carry a provider channel, lowest id first. One query."""
    if provider_channel_id is None:
        return []
    return list(db.session.execute(
        select(Channel).where(Channel.provider_channel_id == provider_channel_id)
        .order_by(Channel.id.asc())).scalars())


def of_rows(channel_ids) -> dict:
    """{channel row id: its provider channel id} for the rows that name one. What a reader
    holding row ids asks before it reads anything stored per provider channel (a guide
    listing, dev/changelog/2039). One query per 900 ids."""
    out = {}
    for chunk in chunked(sorted({int(c) for c in channel_ids if c is not None}), 900):
        out.update((cid, pc_id) for cid, pc_id in db.session.execute(
            select(Channel.id, Channel.provider_channel_id)
            .where(Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None))))
    return out


def lead_rows(provider_channel_ids) -> dict:
    """{provider channel id: the Channel it shows as}, its lead carrier, for the ones that
    have a carrier. The row a listing, a search result or a link stands on when what is held
    is the provider channel. One query per 900 ids."""
    out = {}
    for chunk in chunked(sorted({int(p) for p in provider_channel_ids if p is not None}), 900):
        for pc_id, channel in db.session.execute(
                select(ProviderChannel.id, Channel)
                .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
                .where(ProviderChannel.id.in_(chunk))):
            out[pc_id] = channel
    return out


def no_row_expr():
    """A provider channel no account has a row for, as a WHERE over ProviderChannel: it has
    no lead and no row names it. The one spelling, for every reader that lists or names
    such channels (dev/changelog/2048). The lead alone would do once the fold has run; the
    row test is what makes it true between a delete and the fold that follows it."""
    pc = ProviderChannel
    return and_(pc.lead_channel_id.is_(None), pc.merged_into_id.is_(None),
                ~select(Channel.id).where(Channel.provider_channel_id == pc.id)
                .correlate(pc).exists())


def with_other_carriers(channel_ids) -> list:
    """These channel rows and every other row of the provider channels they carry, sorted:
    what an answer a person gives about a channel is written to, while it is still stored on
    each account's row (a hide from the search, dev/changelog/2030). A row that names no
    provider channel yet stands for itself. Two queries per 900 ids."""
    ids = sorted({int(c) for c in channel_ids if c is not None})
    out = set(ids)
    for chunk in chunked(ids, 900):
        streams = select(Channel.provider_channel_id).where(
            Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None))
        out.update(db.session.execute(
            select(Channel.id).where(Channel.provider_channel_id.in_(streams))).scalars())
    return sorted(out)


def losing_last_carrier(channel_ids, going=None) -> set:
    """The provider channels these channel rows name that would have no row left once the
    delete they are part of is done: the ones no row outside `going` names (`going` is every
    id that delete takes; None means `channel_ids` is all of it). What a delete asks before
    the rows go, so whatever points at such a channel is taken down with it and whatever
    points at one another account still carries is left alone. Two queries per 900 ids."""
    ids = sorted({int(c) for c in channel_ids if c is not None})
    named = set()
    for chunk in chunked(ids, 900):
        named.update(db.session.execute(
            select(Channel.provider_channel_id)
            .where(Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None))
            .distinct()).scalars())
    going = set(ids) if going is None else {int(c) for c in going if c is not None} | set(ids)
    kept = set()
    for chunk in chunked(sorted(named), 900):
        for pc_id, cid in db.session.execute(
                select(Channel.provider_channel_id, Channel.id)
                .where(Channel.provider_channel_id.in_(chunk))):
            if cid not in going:
                kept.add(pc_id)
    return named - kept


# ---------------------------------------------------------------------------
# Reading the fold's groups
# ---------------------------------------------------------------------------

def _group_of(cid, key_provider, key, key_own) -> tuple:
    """The fold's partition of one row, as a hashable: the same three values
    duplicate_streams.recompute() partitions by."""
    if key_own is not None:
        return ('own', cid)
    if key_provider is not None:
        return (KIND_ID, key_provider, key)
    return (KIND_URL, key)


def _stored_key(group) -> tuple:
    """(key_kind, provider_id, stream_key) a channel of this group stores."""
    if group[0] == KIND_ID:
        return KIND_ID, group[1], group[2]
    return KIND_URL, None, None


def _rows(*where) -> list:
    """[(channel id, group, provider channel id, is the fold's kept copy, cluster id)]"""
    from .duplicate_streams import key_columns
    _keyed, key_provider, key, key_own = key_columns()
    stmt = (select(Channel.id, key_provider, key, key_own, Channel.provider_channel_id,
                   Channel.is_duplicate_loser, Channel.duplicate_cluster_id)
            .join(Account, Account.id == Channel.account_id))
    if where:
        stmt = stmt.where(*where)
    return [(cid, _group_of(cid, kp, k, own), pc, not loser, cluster)
            for cid, kp, k, own, pc, loser, cluster in db.session.execute(stmt)]


def _mismatched() -> set:
    """The ids of the rows that name no provider channel, or one whose stored key is not the
    row's own: one pass in SQL, a primary key lookup per row and nothing read into Python
    while the table is settled (0.27 s on 330,651 rows, dev/changelog/2029). A URL-keyed row
    has no stored key to compare, so for those this sees only a channel of the wrong kind;
    a URL group that gained or lost a row is seen through the fold columns it changed, which
    is what `assign()` is handed."""
    from .duplicate_streams import key_columns
    keyed, _kp, _key, _own = key_columns()
    pc = ProviderChannel
    by_id = and_(keyed, Channel.stream_url.contains('://'))
    wrong = case(
        (by_id, or_(pc.key_kind != KIND_ID, pc.provider_id != Account.provider_id,
                    pc.stream_key != Channel.provider_stream_id)),
        else_=pc.key_kind != KIND_URL)
    return set(db.session.execute(
        select(Channel.id)
        .join(Account, Account.id == Channel.account_id)
        .outerjoin(pc, pc.id == Channel.provider_channel_id)
        .where(or_(pc.id.is_(None), pc.merged_into_id.isnot(None), wrong))).scalars())


def _work_set(seed) -> dict:
    """{channel id: (group, provider channel id, kept)} for every row that has to be settled:
    the `seed` rows, every other row of their clusters, and every other row of the provider
    channels they name, so each group and each channel in the answer is whole. `seed` None
    reads every row."""
    if seed is not None and not seed:
        return {}
    if seed is None or len(seed) > _FULL_READ_AT:
        return {cid: (group, pc, kept) for cid, group, pc, kept, _cluster in _rows()}
    known, clusters, clusters_done, pcs_done = {}, set(), set(), set()

    def _take(rows):
        for cid, group, pc, kept, cluster in rows:
            known[cid] = (group, pc, kept)
            if cluster is not None:
                clusters.add(cluster)

    for chunk in chunked(sorted(seed), 900):
        _take(_rows(Channel.id.in_(chunk)))
    while True:
        new_clusters = clusters - clusters_done
        new_pcs = {pc for _g, pc, _k in known.values() if pc is not None} - pcs_done
        if not new_clusters and not new_pcs:
            return known
        clusters_done |= new_clusters
        pcs_done |= new_pcs
        for chunk in chunked(sorted(new_clusters), 900):
            _take(_rows(Channel.duplicate_cluster_id.in_(chunk)))
        for chunk in chunked(sorted(new_pcs), 900):
            _take(_rows(Channel.provider_channel_id.in_(chunk)))


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------

def assign(cfg=None, changed=None) -> dict:
    """Bring `provider_channels` and `Channel.provider_channel_id` in line with the fold as
    the session holds it. Called by duplicate_streams.recompute() after its own write, and by
    nothing else in the app. Derives everything from the current rows, so running it twice is
    safe.

    `changed` is the ids of the rows whose fold columns that write moved: with the rows
    `_mismatched()` finds, they are every row whose provider channel can have changed, since
    a row cannot enter or leave a group of two or more without some row's cluster moving.
    None settles every row from scratch, the slow form that assumes nothing.

    Does NOT commit. Returns what it did, as counts, with `merges` ({merged id: the id it
    became}) and `removed_ids` for the caller that has pointers of its own to move or drop
    (output_feed.provider_channels_changed()), and `moved_rows` ({channel row id: (the
    provider channel it named before or None, the one it names now)}) with `created_ids`
    for the answers each row copies from its channel (channel_answers.fold_changed())."""
    now = datetime.utcnow()
    seed = None if changed is None else _mismatched() | {int(c) for c in changed}
    work = _work_set(seed)
    stats = (_settle(work, now) if work
             else {'created': 0, 'rekeyed': 0, 'merged': 0, 'rows': 0, 'merges': {},
                   'moved_rows': {}, 'created_ids': set()})
    whole = seed is None or len(seed) > _FULL_READ_AT
    stats['facts'] = _write_facts(cfg, now, None if whole else set(work) | seed)
    stats['removed_ids'] = _remove_unused()
    stats['removed'] = len(stats['removed_ids'])
    stats['named'] = _name_lineup_streams(now)
    if stats['created'] or stats['rekeyed'] or stats['merged'] or stats['removed']:
        log.info('Provider channels: %d new, %d took a new key, %d merged into another, '
                 '%d removed; %d channel row(s) changed which one they carry',
                 stats['created'], stats['rekeyed'], stats['merged'], stats['removed'],
                 stats['rows'])
    return stats


def _settle(known: dict, now) -> dict:
    """Decide which provider channel each group of `known` is, by the module docstring's four
    rules, and write it."""
    pc = ProviderChannel
    groups, counts = {}, {}
    for cid, (group, pcid, _kept) in known.items():
        groups.setdefault(group, []).append(cid)
        if pcid is not None:
            in_group = counts.setdefault(pcid, {})
            in_group[group] = in_group.get(group, 0) + 1

    stored = {}
    cols = (pc.id, pc.key_kind, pc.provider_id, pc.stream_key, pc.merged_into_id,
            pc.lead_channel_id)
    for chunk in chunked(sorted(counts), 900):
        for row in db.session.execute(select(*cols).where(pc.id.in_(chunk))):
            stored[row.id] = row
    owners, by_provider = {}, {}
    for group in groups:
        if group[0] == KIND_ID:
            by_provider.setdefault(group[1], []).append(group[2])
    for provider_id, keys in by_provider.items():
        for chunk in chunked(sorted(keys), 900):
            for row in db.session.execute(
                    select(*cols).where(pc.key_kind == KIND_ID, pc.provider_id == provider_id,
                                        pc.stream_key.in_(chunk))):
                stored[row.id] = row
                owners[(KIND_ID, row.provider_id, row.stream_key)] = row.id

    claims = {}
    for pcid, in_group in counts.items():
        row = stored.get(pcid)
        if row is None or row.merged_into_id is not None:
            continue
        if row.key_kind == KIND_ID and (KIND_ID, row.provider_id, row.stream_key) in groups:
            continue                      # rule 1: it owns that group and claims no other
        lead = known.get(row.lead_channel_id)
        if lead is not None and lead[1] == pcid:
            target = lead[0]
        else:
            target = max(in_group, key=lambda g: (in_group[g], -min(groups[g])))
        if row.key_kind == KIND_ID and target[0] == KIND_ID and target[2] != row.stream_key:
            continue                      # never a different stream id
        claims.setdefault(target, []).append(pcid)

    winner, merged = {}, {}
    for group in groups:
        won = owners.get(group)
        claimants = claims.get(group, ())
        if won is None and claimants:
            won = min(claimants, key=lambda p: (-counts[p].get(group, 0), p))
        for pcid in claimants:
            if pcid != won:
                merged[pcid] = won
        winner[group] = won

    table = pc.__table__
    if merged:
        # A merged channel gives up its key, so the key's group can be owned again later.
        db.session.execute(
            table.update().where(table.c.id == bindparam('b_id')).values(
                merged_into_id=bindparam('b_into'), key_kind=KIND_URL, provider_id=None,
                stream_key=None, lead_channel_id=None, carried=False,
                last_carried_at=case((table.c.carried, now), else_=table.c.last_carried_at)),
            [{'b_id': pcid, 'b_into': into} for pcid, into in sorted(merged.items())])
    rekeyed = []
    for group, won in winner.items():
        if won is None:
            continue
        kind, provider_id, stream_key = _stored_key(group)
        row = stored[won]
        if (row.key_kind, row.provider_id, row.stream_key) != (kind, provider_id, stream_key):
            rekeyed.append({'b_id': won, 'b_kind': kind, 'b_provider': provider_id,
                            'b_key': stream_key})
    if rekeyed:
        db.session.execute(
            table.update().where(table.c.id == bindparam('b_id')).values(
                key_kind=bindparam('b_kind'), provider_id=bindparam('b_provider'),
                stream_key=bindparam('b_key')), rekeyed)

    fresh = []
    for group, won in winner.items():
        if won is None:
            kind, provider_id, stream_key = _stored_key(group)
            kept = [cid for cid in groups[group] if known[cid][2]]
            fresh.append((group, {'key_kind': kind, 'provider_id': provider_id,
                                  'stream_key': stream_key, 'carried': False,
                                  'lead_channel_id': min(kept or groups[group]),
                                  'first_seen_at': now}))
    if fresh:
        # The new ids are read back by lead carrier, among the rows this insert made: a
        # carrier leads one group, and an older channel may still name the same carrier.
        before = db.session.execute(select(func.max(pc.id))).scalar() or 0
        for chunk in chunked([values for _group, values in fresh], 5000):
            db.session.execute(table.insert(), chunk)
        made = dict(db.session.execute(
            select(pc.lead_channel_id, pc.id).where(pc.id > before)).all())
        for group, values in fresh:
            winner[group] = made[values['lead_channel_id']]

    moved = [{'b_id': cid, 'b_pc': winner[group]}
             for cid, (group, pcid, _kept) in known.items() if winner[group] != pcid]
    channels = Channel.__table__
    for chunk in chunked(moved, 5000):
        db.session.execute(
            channels.update().where(channels.c.id == bindparam('b_id'))
            # updated_at is kept: this is a derived column, not a change to the channel.
            .values(provider_channel_id=bindparam('b_pc'),
                    updated_at=channels.c.updated_at), chunk)
    return {'created': len(fresh), 'rekeyed': len(rekeyed), 'merged': len(merged),
            'rows': len(moved), 'merges': dict(merged),
            'moved_rows': {cid: (pcid, winner[group])
                           for cid, (group, pcid, _kept) in known.items()
                           if winner[group] != pcid},
            'created_ids': {winner[group] for group, _values in fresh}}


def _write_facts(cfg, now, row_ids) -> int:
    """`lead_channel_id` and `carried` for the provider channels, from their rows.

    The lead is the copy the fold keeps. It can only have moved on the channels the rows
    `row_ids` carry (the rows whose fold columns or provider channel just changed); None
    re-reads it for every channel. A channel whose last row went has neither.

    `carried` is whether any row is still in its account's feed, by the fold's own feed rung
    (accounts.missing_channel_expr()). That rung moves with the clock and with every sync, so
    it is re-read for the whole table each time, from the rows that are missing, which are
    few: the channels with a missing row, less the ones that also have a row that is not.
    `last_carried_at` moves when `carried` does."""
    from .duplicate_streams import missing_expr
    pc = ProviderChannel
    options = {'synchronize_session': False}
    wrote = 0
    kept_copy = update(pc).where(
        Channel.provider_channel_id == pc.id, Channel.is_duplicate_loser.is_(False),
        pc.lead_channel_id.is_distinct_from(Channel.id)).values(lead_channel_id=Channel.id)
    if row_ids is None:
        wrote += db.session.execute(kept_copy, execution_options=options).rowcount
    else:
        named = set()
        for chunk in chunked(sorted(row_ids), 900):
            named.update(db.session.execute(
                select(Channel.provider_channel_id)
                .where(Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None))
                .distinct()).scalars())
        for chunk in chunked(sorted(named), 900):
            wrote += db.session.execute(kept_copy.where(pc.id.in_(chunk)),
                                        execution_options=options).rowcount
    has_row = (select(Channel.id).where(Channel.provider_channel_id == pc.id)
               .correlate(pc).exists())
    wrote += db.session.execute(
        update(pc)
        .where(or_(pc.lead_channel_id.isnot(None), pc.carried), ~has_row)
        # Its own guide row goes with its last row (dev/changelog/2043): a channel kept only
        # because something points at it must not come back into the guide by itself the
        # day a sync lists the stream again. The one answer this module writes, and only to
        # clear it; app/channel_answers.py owns it otherwise.
        .values(lead_channel_id=None, carried=False, in_guide=False, guide_sort_order=0,
                last_carried_at=case((pc.carried, now), else_=pc.last_carried_at)),
        execution_options=options).rowcount

    missing = missing_expr(cfg, joined=True)
    named_by = (select(Channel.provider_channel_id)
                .join(Account, Account.id == Channel.account_id)
                .where(Channel.provider_channel_id.isnot(None)).distinct())
    gone = set(db.session.execute(named_by.where(missing)).scalars())
    for chunk in chunked(sorted(gone), 900):
        gone -= set(db.session.execute(
            named_by.where(Channel.provider_channel_id.in_(chunk), ~missing)).scalars())
    marked_gone = set(db.session.execute(
        select(pc.id).where(pc.carried.is_(False), pc.lead_channel_id.isnot(None))).scalars())
    flips = [(pc_id, True) for pc_id in sorted(marked_gone - gone)]
    for chunk in chunked(sorted(gone - marked_gone), 900):
        flips += [(pc_id, False) for pc_id in db.session.execute(
            select(pc.id).where(pc.id.in_(chunk), pc.carried)).scalars()]
    table = pc.__table__
    for chunk in chunked([{'b_id': pc_id, 'b_carried': carried} for pc_id, carried in flips],
                         5000):
        db.session.execute(
            table.update().where(table.c.id == bindparam('b_id'))
            .values(carried=bindparam('b_carried'), last_carried_at=now), chunk)
    return wrote + len(flips) + _copy_carried_to_rows()


def _copy_carried_to_rows() -> int:
    """Channel.stream_carried, the copy of `carried` every row of a channel holds so a list
    can leave a row out on it (dev/changelog/2047). Only a row whose copy is wrong is
    written: one whose channel stopped being carried, and one holding "not carried" whose
    channel is carried again or that names no channel. Two statements, each starting from
    the few channels or rows that are not carried."""
    pc = ProviderChannel
    options = {'synchronize_session': False}
    gone = select(pc.id).where(pc.carried.is_(False), pc.lead_channel_id.isnot(None))
    wrote = db.session.execute(
        update(Channel)
        .where(Channel.stream_carried.is_(True), Channel.provider_channel_id.in_(gone))
        .values(stream_carried=False), execution_options=options).rowcount
    wrote += db.session.execute(
        update(Channel)
        # Spelled as the partial index ix_channels_stream_not_carried is, so SQLite reads
        # the few rows that hold "not carried" and not the table.
        .where(text('channels.stream_carried = 0'),
               or_(Channel.provider_channel_id.is_(None),
                   Channel.provider_channel_id.in_(select(pc.id).where(pc.carried))))
        .values(stream_carried=True), execution_options=options).rowcount
    return wrote


def relead(clusters) -> int:
    """Move `lead_channel_id` to the copy now kept in each of these clusters (a SELECT of, or
    a list of, `duplicate_cluster_id` values), after duplicate_streams' re-rank changed which
    copy that is. Does not commit."""
    pc = ProviderChannel
    result = db.session.execute(
        update(pc)
        .where(Channel.provider_channel_id == pc.id,
               Channel.is_duplicate_loser.is_(False),
               Channel.duplicate_cluster_id.in_(clusters),
               pc.lead_channel_id.is_distinct_from(Channel.id))
        .values(lead_channel_id=Channel.id),
        execution_options={'synchronize_session': False})
    return result.rowcount


def _name_lineup_streams(now) -> int:
    """Give a provider channel to every stream an enabled lineup of a provider names that has
    none: a stream no subscription's sync lists (DESIGN-provider-lineups.md 3.2, 4.2,
    dev/changelog/2046). The channel is id-keyed with no carrier, so it is not carried; rule 1
    of _settle() hands it the rows of the first sync that lists the stream. Run last in
    assign(), after _remove_unused(): the lineup's entries point at it only once the
    placement that follows this recompute has run, and it is kept from then on because they
    do (register_pointer()). One read, and one insert when it finds any. Returns how many it
    made."""
    from .database import ProviderLineup, ProviderLineupEntry
    pc, lineup, entry = ProviderChannel, ProviderLineup, ProviderLineupEntry
    have = (select(pc.id).where(pc.key_kind == KIND_ID,
                                pc.provider_id == lineup.owner_provider_id,
                                pc.stream_key == entry.stream_key)
            .correlate(lineup, entry).exists())
    wanted = db.session.execute(
        select(lineup.owner_provider_id, entry.stream_key)
        .join(lineup, lineup.id == entry.lineup_id)
        .where(lineup.enabled, lineup.owner_provider_id.isnot(None),
               entry.stream_key.isnot(None), ~have)
        .distinct()).all()
    if wanted:
        db.session.execute(pc.__table__.insert(), [
            {'key_kind': KIND_ID, 'provider_id': provider_id, 'stream_key': stream_key,
             'carried': False, 'first_seen_at': now, 'last_carried_at': now}
            for provider_id, stream_key in wanted])
    return len(wanted)


def _pointed_at():
    """A SELECT of every provider channel id something points at, or None when nothing
    registered a pointer. NULLs are dropped here: a pointer over a nullable column would
    otherwise make every `NOT IN` below unknown, and nothing would ever be removed."""
    if not _pointers:
        return None
    selects = [fn() for fn in _pointers]
    held = (selects[0].union(*selects[1:]) if len(selects) > 1 else selects[0]).subquery()
    column = list(held.c)[0]
    return select(column).where(column.isnot(None))


def _remove_unused() -> list:
    """Delete the provider channels nothing needs: a merged one nothing points at, then one
    with no carrier that nothing points at and nothing was merged into. One with a carrier is
    never removed. Returns the ids that went."""
    pc = ProviderChannel
    pointed = _pointed_at()
    options = {'synchronize_session': False}
    # A channel kept with no carrier must not go on holding the key of a provider that was
    # deleted: `providers.id` can be issued again, and the next provider's stream of the same
    # id would be handed this channel and everything pointing at it.
    db.session.execute(
        update(pc).where(pc.key_kind == KIND_ID,
                         pc.provider_id.notin_(select(Provider.id)))
        .values(key_kind=KIND_URL, provider_id=None, stream_key=None),
        execution_options=options)
    merged_gone = [pc.merged_into_id.isnot(None)]
    if pointed is not None:
        merged_gone.append(pc.id.notin_(pointed))
    removed = list(db.session.execute(select(pc.id).where(*merged_gone)).scalars())
    for chunk in chunked(removed, 900):
        db.session.execute(delete(pc).where(pc.id.in_(chunk)), execution_options=options)
    absorbed = aliased(ProviderChannel)
    has_row = (select(Channel.id).where(Channel.provider_channel_id == pc.id)
               .correlate(pc).exists())
    has_merged = (select(absorbed.id).where(absorbed.merged_into_id == pc.id)
                  .correlate(pc).exists())
    unused = [pc.lead_channel_id.is_(None), pc.merged_into_id.is_(None), ~has_row, ~has_merged]
    if pointed is not None:
        unused.append(pc.id.notin_(pointed))
    gone = list(db.session.execute(select(pc.id).where(*unused)).scalars())
    for chunk in chunked(gone, 900):
        db.session.execute(delete(pc).where(pc.id.in_(chunk)), execution_options=options)
    return removed + gone


def backfill(cfg) -> None:
    """Discharge migration 176's obligation: give every channel row its provider channel on a
    database that just gained the column. Run from create_app() because the writer is the
    fold's recompute, which reads config. Gated on the ledger and stamped in the commit that
    holds the work; a recompute, so a retry is harmless."""
    from . import duplicate_streams
    from .migrations import _BF_PROVIDER_CHANNELS, finish_obligation, obligation_pending
    if not obligation_pending(_BF_PROVIDER_CHANNELS):
        return

    @retry_on_locked()
    def _assign_and_commit():
        duplicate_streams.recompute(cfg)
        total = db.session.execute(select(func.count(ProviderChannel.id))).scalar() or 0
        finish_obligation(_BF_PROVIDER_CHANNELS)
        db.session.commit()
        return total

    total = _assign_and_commit()
    log.info('Backfill: every channel row now names its provider channel (%d provider '
             'channel(s))', total)
