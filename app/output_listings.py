"""What a person puts in a category of their own on the IPTV output, and the channels that come of
it (dev/docs/DESIGN-collections.md D23, D24, 11.4; the output's side is DESIGN-output-feed.md 18).

A category of the owner's own holds any mix of single channels, merged channels and channel
collections, and a channel may be in several of them. Two tables, both written only here:

- `output_entries`: one row per thing a person put in a category. It is what the arrangement
  places (an `output_items` row of kind `entry`), so a collection moves as one block.
- `output_listings`: one row per channel a category lists or has listed. Its id is the channel's
  feed id there (output_feed.LISTED_FEED_BASE), so the row stays when the channel leaves and the
  same id comes back with it. It carries that place's own On the output switch and name.

`sync()` is the one function that works the second out from the first and from what the collections
hold. Every path that changes either ends in it: an entry added, taken out or moved, a
collection's refresh, a channel left out of a collection, a channel replaced or merged. It is a
function of the stored rows and can be run again at any time.

The duties are split (DESIGN-collections.md): a collection says what it holds, this module says
which categories list it, and app/output_arrangement.py says where. The bar of a category built on
a collection is that category's and is never read here. The bar of one of the owner's own is set
here and judges only what a collection brings (D25): sync() stores the answer on each listing."""

import logging
from datetime import datetime

from . import db
from .database import (DYNAMIC_IN, OUTPUT_CATEGORY_ARRIVED, OUTPUT_CATEGORY_DYNAMIC, OUTPUT_CATEGORY_MADE,
                       OUTPUT_ITEM_ENTRY, OUTPUT_ITEM_FEED, Channel, ChannelCollection, ChannelGroup,
                       OutputCategory, OutputCategoryBar, OutputDynamicMember, OutputEntry, OutputItem, OutputListing,
                       ProviderChannel)
from .db_utils import chunked, retry_on_locked
from .output_arrangement import (PLACE_BOTTOM, Refused, category_name, forget_entry_items, make_category, nobody_sends,
                                 sent_names_now)

log = logging.getLogger(__name__)

REASON_TAKEN_OUT = 'You took it out'
REASON_NOT_HELD = 'Its channel collection no longer has it'
#: What a tune-in is told for a channel whose On the output switch is off in this category.
REASON_OFF = 'It is turned off for players in this category'

#: What one the category's bar holds back is told when nothing said why.
REASON_HELD = "It is under this category's bar"

_NOT_HERE = 'That category is not on the IPTV output any more.'
_NOT_IN_IT = 'That is not in the category any more.'

#: How many ids one IN list carries: under SQLite's oldest bound-variable limit.
_CHUNK = 900


# ── Reading it ─────────────────────────────────────────────────────────────────────────────

def _target(row) -> tuple:
    """What an entry or a listing names, as (provider channel id, group id): one of the two is
    None. (None, None) for an entry that names a collection."""
    return row.provider_channel_id, row.group_id


def listed_filter():
    """The predicate for a channel a category lists now, whether or not its switch is on."""
    return OutputListing.entry_id.isnot(None)


def sent_filter():
    """The predicate for a channel a player is sent from a category of the owner's own, before
    the category's own Hide is asked."""
    return db.and_(listed_filter(), OutputListing.off_at.is_(None), OutputListing.held_state.is_(None))


def feed_id_of(listing_id: int, group_id) -> int:
    from .output_feed import feed_id_for_listing
    return feed_id_for_listing(listing_id, group=group_id is not None)


def takes(cat) -> bool:
    """Whether things can be put in `cat`: one the owner made, or one that arrived and nobody
    sends any more, which is the owner's from then on. One that is sent again while it holds what
    was put in it still takes things, so a person can go on managing them. Any other provider's or
    league's, ChannelBin's own and one built on a channel collection stay as they are (D23)."""
    if cat.origin == OUTPUT_CATEGORY_MADE:
        return True
    if cat.origin == OUTPUT_CATEGORY_ARRIVED:
        return nobody_sends(cat) or holds_things(cat.id)
    if cat.origin == OUTPUT_CATEGORY_DYNAMIC:
        return False
    raise ValueError(f'unknown output category origin {cat.origin!r}')


def takers() -> list:
    """[(category id, name, hidden)] of every category things can be put in, by name with the hidden
    ones last: takes() asked of all of them at once, for Search's + Category. Four queries whatever there is."""
    cats = OutputCategory.query.filter(OutputCategory.origin.in_((OUTPUT_CATEGORY_MADE, OUTPUT_CATEGORY_ARRIVED))).all()
    holding = {cid for (cid,) in db.session.query(OutputEntry.category_id).distinct()}
    provider, leagues = sent_names_now()
    out = [(c.id, category_name(c), bool(c.hidden)) for c in cats
           if c.origin == OUTPUT_CATEGORY_MADE or c.id in holding
           or (c.builtin is None and c.source_key not in provider and c.source_key not in leagues)]
    return sorted(out, key=lambda c: (c[2], c[1].lower(), c[0]))


def holds_things(category_id: int) -> bool:
    """Whether anything a person put in is in the category. One small query."""
    return db.session.query(OutputEntry.id).filter_by(category_id=category_id).first() is not None


def _category(category_id: int):
    """The category, when things can be put in it. Raises Refused."""
    cat = db.session.get(OutputCategory, category_id)
    if cat is None:
        raise Refused(_NOT_HERE, 404)
    if not takes(cat):
        raise Refused(f'"{category_name(cat)}" is not a category you made, so nothing is added to it '
                      'here. Make a category of your own and add to that.')
    return cat


def in_category(category_id: int) -> dict:
    """{(provider channel id, group id): '' when it was put in by hand or moved in, else the name of the
    collection that brings it} for everything a category of the owner's own has now, and
    {('collection', id): ''} for its collections: what Add channels marks as already there. Raises
    Refused as add() does."""
    cat = _category(category_id)
    names = dict(db.session.query(OutputEntry.id, ChannelCollection.name).join(
        ChannelCollection, ChannelCollection.id == OutputEntry.collection_id).filter(OutputEntry.category_id == cat.id))
    out = {_target(row): names.get(row.entry_id) or '' for row in
           OutputListing.query.filter(OutputListing.category_id == cat.id, listed_filter())}
    out.update({target: '' for target in _moved_in(cat.id)})
    out.update({('collection', cid): '' for (cid,) in db.session.query(OutputEntry.collection_id).filter(
        OutputEntry.category_id == cat.id, OutputEntry.collection_id.isnot(None))})
    return out


def target_of(row):
    """What a feed row plays, as an entry names it: (provider channel id, None) or (None, group id).
    None for one of ChannelBin's own channels."""
    from . import output_feed as of
    if row.kind in of.SINGLE_KINDS:
        return row.row.provider_channel_id, None
    if row.kind in of.MERGED_KINDS:
        return None, row.row.id
    if row.kind in (of.KIND_SPORTS, of.KIND_UP_NEXT, of.KIND_PIP):
        return None
    raise ValueError(f'unknown feed row kind {row.kind!r}')


def places_of(rows) -> dict:
    """{target_of(row): {category id: the name a player is sent}} over the rows of a catalog() build
    that are sent: every category a player finds a channel in, for the Also in column and Add
    channels. No query."""
    out = {}
    for row in rows:
        target = target_of(row) if row.offered else None
        if target is not None:
            out.setdefault(target, {})[row.category_id] = row.category
    return out


def categories_of_collection(collection_id: int) -> list:
    """[(category id, name, hidden)] of the owner's own categories a collection is in. One query."""
    return own_categories_by_collection([collection_id]).get(collection_id, [])


def own_categories_by_collection(collection_ids=None) -> dict:
    """{collection id: [(category id, name, hidden)]} for the collections put in categories of the
    owner's own, all of them or those in `collection_ids`. One query."""
    q = db.session.query(OutputEntry.collection_id, OutputCategory).join(
        OutputCategory, OutputEntry.category_id == OutputCategory.id)
    q = q.filter(OutputEntry.collection_id.isnot(None) if collection_ids is None
                 else OutputEntry.collection_id.in_(sorted(set(collection_ids))))
    out = {}
    for coll_id, cat in q.order_by(OutputCategory.id):
        out.setdefault(coll_id, []).append((cat.id, category_name(cat), bool(cat.hidden)))
    return out


# ── Working out what each category lists ───────────────────────────────────────────────────

def sync(category_ids, now: datetime = None) -> int:
    """Make the listings of `category_ids` what their entries and the collections among them
    say. A channel put in by hand is listed by that entry; otherwise by the first added of the
    collections that hold it, so inside one category it is listed once (D24). One that is no
    longer in keeps its row, with when it left. Mutates without committing: called inside the unit
    of whatever changed. How many rows it wrote."""
    from .channel_collections import held_filter
    ids = sorted(set(category_ids))
    if not ids:
        return 0
    now = now or datetime.utcnow()
    db.session.flush()
    entries = OutputEntry.query.filter(OutputEntry.category_id.in_(ids)).order_by(OutputEntry.id).all()
    listings = OutputListing.query.filter(OutputListing.category_id.in_(ids)).all()
    held = {}
    collections = {e.collection_id for e in entries if e.collection_id is not None}
    if collections:
        for coll, pc, group_id in (db.session.query(
                OutputDynamicMember.collection_id, OutputDynamicMember.provider_channel_id,
                OutputDynamicMember.group_id)
                .filter(OutputDynamicMember.collection_id.in_(sorted(collections)), held_filter())
                .order_by(OutputDynamicMember.id)):
            held.setdefault(coll, []).append((pc, group_id))
    wanted = {}
    for entry in entries:
        if entry.collection_id is None:
            wanted[(entry.category_id, *_target(entry))] = entry.id
    for entry in entries:
        for target in held.get(entry.collection_id, ()) if entry.collection_id is not None else ():
            wanted.setdefault((entry.category_id, *target), entry.id)
    there = {(e.category_id, e.id) for e in entries}
    wrote, moved = 0, set()
    for row in listings:
        entry_id = wanted.pop((row.category_id, *_target(row)), None)
        if entry_id == row.entry_id:
            continue
        if entry_id is None:
            row.reason = REASON_NOT_HELD if (row.category_id, row.entry_id) in there else REASON_TAKEN_OUT
            row.left_at = now
        elif row.entry_id is None:
            row.left_at = row.reason = None
        row.entry_id = entry_id
        wrote += 1
        moved.add(row.category_id)
    for (category_id, pc, group_id), entry_id in wanted.items():
        # provider-channel-write-ok: a listing's pointer, not a channel row's
        db.session.add(OutputListing(category_id=category_id, provider_channel_id=pc, group_id=group_id,
                                     entry_id=entry_id, created_at=now))
        wrote += 1
        moved.add(category_id)
    if moved:
        OutputCategory.query.filter(OutputCategory.id.in_(sorted(moved))).update(
            {OutputCategory.changed_at: now}, synchronize_session=False)
        db.session.flush()
    return wrote + _judge(ids, {e.id for e in entries if e.collection_id is not None}, now)


def _judge(category_ids: list, by_collection: set, now: datetime) -> int:
    """Hold back, in each of `category_ids`, what a collection brings (its entry is in
    `by_collection`) and the category's bar does not pass, and let go what it does (D25). A channel
    put in by hand is never held. One that left keeps what it was held with: that is since when a
    player has not had it (why_not_sent()). Judged as a category built on a collection is
    (dynamic_categories.verdicts()). One query with no bar and nothing held. How many it wrote."""
    from .dynamic_categories import bar_of, group_verdicts, verdicts
    bars = {row.category_id: bar_of(row) for row in
            OutputCategoryBar.query.filter(OutputCategoryBar.category_id.in_(category_ids))}
    wrote = 0
    for category_id in category_ids:
        bar = bars.get(category_id)
        rows = OutputListing.query.filter(OutputListing.category_id == category_id, listed_filter())
        if bar is None or not bar.set:
            judged, rows = {}, rows.filter(OutputListing.held_state.isnot(None)).all()
        else:
            rows = rows.all()
            brought = [row for row in rows if row.entry_id in by_collection]
            leads = {}
            for chunk in chunked(sorted({r.provider_channel_id for r in brought if r.provider_channel_id}), _CHUNK):
                leads.update({pc: lead for pc, lead in db.session.query(
                    ProviderChannel.id, ProviderChannel.lead_channel_id).filter(ProviderChannel.id.in_(chunk)) if lead})
            channels = verdicts(bar, {lead: None for lead in leads.values()})
            groups = group_verdicts(bar, [r.group_id for r in brought if r.group_id is not None])
            judged = {row.id: groups[row.group_id] if row.group_id is not None
                      else channels.get(leads.get(row.provider_channel_id)) for row in brought}
        for row in rows:
            verdict = judged.get(row.id)
            held = verdict is not None and verdict.state != DYNAMIC_IN
            state, reason = (verdict.state, verdict.reason) if held else (None, None)
            if (row.held_state, row.held_reason) == (state, reason):
                continue
            if (row.held_state is None) != (state is None):
                row.held_since = now if held else None
            row.held_state, row.held_reason = state, reason
            wrote += 1
    return wrote


def collection_changed(collection_id: int) -> int:
    """What a collection holds changed: the categories it is in follow, inside the same unit.
    One small query for a collection in none."""
    return sync(c for (c,) in db.session.query(OutputEntry.category_id).filter(
        OutputEntry.collection_id == collection_id))


# ── What a person does ─────────────────────────────────────────────────────────────────────

def _forget_answers() -> None:
    from .output_feed import forget_answers
    forget_answers()


def _moved_in(category_id: int) -> set:
    """The targets already in a category as the TV Guide's own row, moved there: putting the same
    channel in by hand would be a second answer to where it is. One whose guide row is gone is
    not among them, since a player is not sent it."""
    from . import output_feed as of
    pcs, groups = set(), set()
    for (key,) in db.session.query(OutputItem.item_id).filter(
            OutputItem.item_kind == OUTPUT_ITEM_FEED, OutputItem.category_id == category_id):
        kind, row_id = of.decode_feed_id(key)
        if kind == of.KIND_CHANNEL:
            pcs.add(row_id)
        elif kind == of.KIND_GROUP:
            groups.add(row_id)
    out = set()
    for chunk in chunked(sorted(pcs), _CHUNK):
        out |= {(pc, None) for (pc,) in db.session.query(ProviderChannel.id).filter(
            ProviderChannel.id.in_(chunk),
            ProviderChannel.in_guide.is_(True))}  # guide-flag-read-ok: whether the guide row moved in here is one a player is sent
    for chunk in chunked(sorted(groups), _CHUNK):
        out |= {(None, gid) for (gid,) in db.session.query(ChannelGroup.id).filter(
            ChannelGroup.id.in_(chunk), ChannelGroup.in_guide.is_(True))}
    return out


def _picks(channel_ids, group_ids, collection_ids) -> tuple:
    """What a person picked as three sorted lists of ids. Raises Refused when that is nothing."""
    picked = tuple(sorted({int(i) for i in ids}) for ids in (channel_ids, group_ids, collection_ids))
    if not any(picked):
        raise Refused('Tick what to add first.')
    return picked


def _put_in(cat, channel_ids: list, group_ids: list, collection_ids: list, now: datetime) -> dict:
    """add()'s and make_with()'s work on a category that is there: an entry and its place for each
    thing not in it yet, then its listings. Mutates without committing, inside the caller's unit.
    A refusal rolls that unit back."""
    pcs, skipped, found = set(), 0, 0
    for chunk in chunked(channel_ids, _CHUNK):
        for (pc,) in db.session.query(Channel.provider_channel_id).filter(Channel.id.in_(chunk)):
            found += 1
            if pc is None:
                skipped += 1
            else:
                pcs.add(pc)
    groups, colls = set(), set()
    for chunk in chunked(group_ids, _CHUNK):
        groups |= {i for (i,) in db.session.query(ChannelGroup.id).filter(ChannelGroup.id.in_(chunk))}
    for chunk in chunked(collection_ids, _CHUNK):
        colls |= {i for (i,) in db.session.query(ChannelCollection.id).filter(ChannelCollection.id.in_(chunk))}
    if (found, len(groups), len(colls)) != (len(channel_ids), len(group_ids), len(collection_ids)):
        db.session.rollback()
        raise Refused('Something you picked no longer exists. Pick again.', 409)
    have = {(e.provider_channel_id, e.group_id, e.collection_id)
            for e in OutputEntry.query.filter_by(category_id=cat.id)}
    have |= {(*target, None) for target in _moved_in(cat.id)}
    picked = ([(pc, None, None) for pc in sorted(pcs)] + [(None, g, None) for g in sorted(groups)]
              + [(None, None, c) for c in sorted(colls)])
    new = [p for p in picked if p not in have]
    end = db.session.query(db.func.max(OutputItem.position)).filter(OutputItem.category_id == cat.id).scalar()
    end = -1 if end is None else end
    entry_ids = []
    for n, (pc, group_id, collection_id) in enumerate(new, start=1):
        # provider-channel-write-ok: an entry's pointer, not a channel row's
        entry = OutputEntry(category_id=cat.id, provider_channel_id=pc, group_id=group_id,
                            collection_id=collection_id, added_at=now)
        db.session.add(entry)
        db.session.flush()
        entry_ids.append(entry.id)
        db.session.add(OutputItem(item_kind=OUTPUT_ITEM_ENTRY, item_id=entry.id, category_id=cat.id,
                                  home_category_id=cat.id, position=end + n, created_at=now))
    if new:
        cat.changed_at = now
        sync([cat.id], now)
        db.session.flush()
    # One that was in it before comes back with the switch it had.
    off = sum(OutputListing.query.filter(OutputListing.entry_id.in_(chunk), listed_filter(),
                                         OutputListing.off_at.isnot(None)).count()
              for chunk in chunked(entry_ids, _CHUNK))
    return {'category': category_name(cat), 'added': len(new), 'already': len(picked) - len(new),
            'skipped': skipped, 'off': off}


def add(category_id: int, channel_ids=(), group_ids=(), collection_ids=()) -> dict:
    """Put channels (given as channel row ids, each added as its provider channel), merged
    channels and channel collections in a category of the owner's own, at its end. Nothing is
    moved from anywhere else (D24). What is already in it is counted and left as it is, and so is
    a channel row the fold has not given a provider channel yet (`skipped`). `off`: how many of the
    channels now listed for what was added were turned off there before, and still are. Its own
    commit. Raises Refused."""
    picked = _picks(channel_ids, group_ids, collection_ids)

    @retry_on_locked()
    def _add_and_commit():
        done = _put_in(_category(category_id), *picked, datetime.utcnow())
        if done['added']:
            db.session.commit()
        else:
            db.session.rollback()
        return done

    done = _add_and_commit()
    _forget_answers()
    return done


def make_with(name, channel_ids=(), group_ids=(), collection_ids=(), place: str = PLACE_BOTTOM, after=None) -> dict:
    """Make a category of the owner's own with things in it already, in one commit: when nothing
    can go in, no empty category is left behind. make_category()'s answer with add()'s in it.
    Raises Refused."""
    picked = _picks(channel_ids, group_ids, collection_ids)
    done = {}

    def _fill(cat):
        done.update(_put_in(cat, *picked, datetime.utcnow()))
        if not done['added']:
            db.session.rollback()
            raise Refused('ChannelBin has not finished reading those channels in, so nothing was made. '
                          "Try again after the account's next sync.", 409)

    made = make_category(name, place, after, also=_fill)
    _forget_answers()
    return {**done, **made}


def take_out(entry_id: int) -> dict:
    """Take one thing a person put in back out of its category. A channel a collection in the
    same category also holds stays, inside that collection's block. Its own commit. Raises
    Refused."""
    @retry_on_locked()
    def _take_and_commit():
        entry = db.session.get(OutputEntry, entry_id)
        if entry is None:
            raise Refused(_NOT_IN_IT, 404)
        category_id, target = entry.category_id, _target(entry)
        forget_entry_items([entry.id])
        db.session.delete(entry)
        sync([category_id])
        # Still listed when a collection there holds it: its place in that collection's block.
        kept = OutputListing.query.filter(OutputListing.category_id == category_id, listed_filter(),
                                          OutputListing.provider_channel_id == target[0],
                                          OutputListing.group_id == target[1]).first() is not None
        db.session.commit()
        return {'category_id': category_id, 'kept': kept}

    done = _take_and_commit()
    _forget_answers()
    return done


def set_off(listing_id: int, off: bool) -> dict:
    """Turn one channel off for IPTV players in this category, or back on. Everywhere else it is
    listed keeps its own switch (D24), and no refresh or sweep writes this one. Its own commit.
    Raises Refused."""
    @retry_on_locked()
    def _set_and_commit():
        row = db.session.get(OutputListing, listing_id)
        if row is None or row.entry_id is None:
            raise Refused(_NOT_IN_IT, 404)
        moved = (row.off_at is not None) != off
        if moved:
            row.off_at = datetime.utcnow() if off else None
            db.session.commit()
        return {'category_id': row.category_id, 'feed_id': feed_id_of(row.id, row.group_id), 'off': off,
                'moved': moved}

    done = _set_and_commit()
    _forget_answers()
    return done


def set_bar(category_id: int, alive: bool, min_score, min_height) -> dict:
    """The bar of a category of the owner's own, and every channel its collections bring judged against
    it now (D25). `min_score` is 0 to 100 or None, `min_height` one of
    dynamic_categories.BAR_HEIGHTS or None; with nothing asked for the row goes. Its own commit.
    Raises Refused."""
    from .dynamic_categories import check_bar
    check_bar(min_score, min_height)

    @retry_on_locked()
    def _store_and_commit():
        cat = _category(category_id)
        row = db.session.get(OutputCategoryBar, cat.id)
        if not alive and min_score is None and min_height is None:
            if row is not None:
                db.session.delete(row)
        else:
            if row is None:
                row = OutputCategoryBar(category_id=cat.id)
                db.session.add(row)
            row.bar_alive, row.bar_min_score, row.bar_min_height = bool(alive), min_score, min_height
        sync([cat.id])
        db.session.commit()
        held = OutputListing.query.filter(OutputListing.category_id == cat.id, listed_filter(),
                                          OutputListing.held_state.isnot(None)).count()
        return {'name': category_name(cat), 'held': held}

    done = _store_and_commit()
    _forget_answers()
    return done


def rename(listing_id: int, name) -> dict:
    """Give a channel the name an IPTV player shows for it in this category, or clear it with
    None. Anywhere else it is listed keeps its name. Its own commit. Raises Refused."""
    from .output_arrangement import _clean
    name = _clean(name)

    @retry_on_locked()
    def _rename_and_commit():
        row = db.session.get(OutputListing, listing_id)
        if row is None or row.entry_id is None:
            raise Refused(_NOT_IN_IT, 404)
        real = real_name(row)
        row.name = None if name is None or name == real else name
        db.session.commit()
        return {'name': row.name or real, 'real': real, 'renamed': row.name is not None}

    done = _rename_and_commit()
    _forget_answers()
    return done


def real_name(row) -> str:
    """The name ChannelBin itself uses for what an entry or a listing names: a lineup's for a
    channel one names, as everywhere on the output. Raises Refused when it is gone."""
    from . import provider_lineups
    if row.provider_channel_id is not None:
        ch = lead_channel(row.provider_channel_id)
        if ch is not None:
            return provider_lineups.shown_name(provider_lineups.named([row.provider_channel_id]), ch)
    elif row.group_id is not None:
        group = db.session.get(ChannelGroup, row.group_id)
        if group is not None:
            return group.name
    raise Refused(_NOT_IN_IT, 404)


def lead_channel(provider_channel_id):
    """The row a provider channel shows as, None while no account carries it."""
    if provider_channel_id is None:
        return None
    return (Channel.query.join(ProviderChannel, ProviderChannel.lead_channel_id == Channel.id)
            .filter(ProviderChannel.id == provider_channel_id).first())


def name_holder(entry_id: int):
    """The listing that carries the name everyone is sent for a thing put in by hand. Raises
    Refused for a collection, which is not one channel, and for an entry that is gone."""
    entry = db.session.get(OutputEntry, entry_id)
    if entry is None:
        raise Refused(_NOT_IN_IT, 404)
    if entry.collection_id is not None:
        raise Refused('A channel collection is renamed on its own page.')
    row = next((r for r in OutputListing.query.filter_by(entry_id=entry.id) if _target(r) == _target(entry)), None)
    if row is None:
        raise Refused(_NOT_IN_IT, 404)
    return row


def _brought_by_others(entry) -> set:
    """The targets a category would still list without `entry`: what its other entries name, and
    what the other collections in it hold. Two queries."""
    from .channel_collections import held_filter
    others = OutputEntry.query.filter(OutputEntry.category_id == entry.category_id, OutputEntry.id != entry.id).all()
    out = {_target(e) for e in others if e.collection_id is None}
    collections = sorted(e.collection_id for e in others if e.collection_id is not None)
    if collections:
        out |= {(pc, gid) for pc, gid in db.session.query(
            OutputDynamicMember.provider_channel_id, OutputDynamicMember.group_id).filter(
            OutputDynamicMember.collection_id.in_(collections), held_filter())}
    return out


def move_entry(entry_id: int, dest) -> None:
    """Move to another category, for a thing in a category of the owner's own: the entry goes to
    `dest` and its channels keep their feed ids. One that something else in the category it leaves
    still brings stays listed there as it is, and `dest` gets a place of its own for it, with the
    same name and switch. Called inside output_arrangement.move_item()'s
    unit, which places the item; no commit. Raises Refused when `dest` is not the owner's own or
    has it already."""
    entry = db.session.get(OutputEntry, entry_id)
    if entry is None:
        raise Refused(_NOT_IN_IT, 404)
    name = category_name(dest)
    if not takes(dest):
        raise Refused(f'"{name}" is not a category you made. What you put in your own categories can only '
                      'move to another one of yours.')
    there = {_target(row): row for row in OutputListing.query.filter_by(category_id=dest.id)}
    if entry.collection_id is not None:
        taken = OutputEntry.query.filter_by(category_id=dest.id, collection_id=entry.collection_id).first() is not None
    else:
        row = there.get(_target(entry))
        taken = (row is not None and row.entry_id is not None) or _target(entry) in _moved_in(dest.id)
    if taken:
        raise Refused(f'It is already in "{name}".', 409)
    left = entry.category_id
    stays = _brought_by_others(entry)
    going = []
    for row in OutputListing.query.filter_by(entry_id=entry.id).all():
        kept = there.get(_target(row))
        if _target(row) in stays:
            if kept is None:
                # provider-channel-write-ok: a listing's pointer, not a channel row's
                kept = OutputListing(category_id=dest.id, provider_channel_id=row.provider_channel_id,
                                     group_id=row.group_id, entry_id=entry.id, created_at=datetime.utcnow())
                db.session.add(kept)
            elif kept.entry_id is not None:
                continue
            kept.name, kept.off_at = row.name, row.off_at
        elif kept is None:
            going.append(row)
        elif kept.entry_id is None:
            # It was in `dest` once and left: the row a player has now is the one that stays.
            db.session.delete(kept)
            going.append(row)
        # Otherwise `dest` lists this channel already, under the id it has there.
    db.session.flush()
    for row in going:
        row.category_id = dest.id
    entry.category_id = dest.id
    sync([left, dest.id])


def refuse_twice(category_id: int, feed_id: int) -> None:
    """Move to another category, for a TV Guide row: refused into a category that has the same
    channel put in by hand, which would list it twice. Raises Refused."""
    from . import output_feed as of
    kind, row_id = of.decode_feed_id(feed_id)
    if kind == of.KIND_CHANNEL:
        same = OutputEntry.provider_channel_id == row_id
    elif kind == of.KIND_GROUP:
        same = OutputEntry.group_id == row_id
    else:
        return
    if OutputEntry.query.filter(OutputEntry.category_id == category_id, same).first() is not None:
        raise Refused('It is already in that category, because you added it there. Take it out of the '
                      'category first to move this one in.', 409)


# ── A tune-in ──────────────────────────────────────────────────────────────────────────────

def why_not_sent(listing_id: int, fetched_at) -> str:
    """Why a tune-in to a listing is refused, '' when it plays: the rule of a category built on a
    collection (dynamic_categories.why_not_sent()). Turned off by a person, it is refused at once.
    One that left keeps playing for a login whose player has not fetched its channel list since
    (`fetched_at`, None when no fetch is known)."""
    row = db.session.get(OutputListing, listing_id)
    if row is None:
        return ''
    if row.entry_id is not None and row.off_at is None and row.held_state is None:
        return ''
    cat = db.session.get(OutputCategory, row.category_id)
    name = (category_name(cat) if cat is not None else '') or 'its category'
    if row.entry_id is not None and row.off_at is not None:
        return f'it is not in "{name}" right now: {REASON_OFF[:1].lower()}{REASON_OFF[1:]}'
    # It stopped being sent at the first of the two: a player that already has a list without it
    # must not tune in because it then left as well.
    since = min(t for t in (row.held_since, row.left_at) if t is not None)
    # Turned off while it was still in it: refused at once then, and leaving since changes nothing.
    off_already = row.off_at is not None and row.left_at is not None and row.off_at <= row.left_at
    if not off_already and fetched_at is not None and since > fetched_at:
        return ''
    reason = (row.reason or REASON_NOT_HELD) if row.entry_id is None else row.held_reason or REASON_HELD
    text = f'it is not in "{name}" right now: {reason[:1].lower()}{reason[1:]}'
    if fetched_at is None:
        text += '. Reload the channel list in the IPTV player to see what is in it now'
    return text


# ── Teardown ───────────────────────────────────────────────────────────────────────────────

def forget_targets(provider_channel_ids=(), group_ids=()) -> int:
    """Provider channels no account carries any more, or merged channels, are going: their
    entries and listings go, with the entries' places. Called by output_arrangement.forget_items(),
    which every delete path calls, inside its unit; mutates without committing. How many
    listings went."""
    gone = 0
    for column, ids in (('provider_channel_id', provider_channel_ids), ('group_id', group_ids)):
        for chunk in chunked(sorted(set(ids)), _CHUNK):
            rows = OutputListing.query.filter(getattr(OutputListing, column).in_(chunk))
            cats = {c for (c,) in rows.with_entities(OutputListing.category_id)}
            entries = OutputEntry.query.filter(getattr(OutputEntry, column).in_(chunk))
            forget_entry_items([i for (i,) in entries.with_entities(OutputEntry.id)])
            entries.delete(synchronize_session=False)
            gone += rows.delete(synchronize_session=False)
            if cats:
                OutputCategory.query.filter(OutputCategory.id.in_(sorted(cats))).update(
                    {OutputCategory.changed_at: datetime.utcnow()}, synchronize_session=False)
    return gone


def forget_collection(collection_id: int) -> list:
    """A collection is being deleted: it leaves every category it is in, and its channels there
    with it, but for one put in by hand or that another collection there holds. Inside the
    delete's unit; no commit. The names of those categories."""
    used = categories_of_collection(collection_id)
    if not used:
        return []
    entries = OutputEntry.query.filter(OutputEntry.collection_id == collection_id)
    forget_entry_items([i for (i,) in entries.with_entities(OutputEntry.id)])
    entries.delete(synchronize_session=False)
    sync(cat_id for cat_id, _name, _hidden in used)
    return [name for _id, name, _hidden in used]


def forget_category(category_id: int) -> int:
    """A category is going: its entries, its listings and the pick of it whole in every login's
    channel list go with it. The channels stay everywhere else they are. Inside the delete's
    unit; no commit, and the items are the caller's. How many channels it listed."""
    from .output_feed import category_pick, forget_lineup_ids
    listings = OutputListing.query.filter(OutputListing.category_id == category_id)
    listed = listings.filter(listed_filter()).count()
    if listings.delete(synchronize_session=False):
        forget_lineup_ids([category_pick(category_id)])
    OutputEntry.query.filter(OutputEntry.category_id == category_id).delete(synchronize_session=False)
    OutputCategoryBar.query.filter(OutputCategoryBar.category_id == category_id).delete(synchronize_session=False)
    return listed


def carry(merges: dict) -> int:
    """Provider channels' places go to others (`merges`, {old id: the id it became}): a channel
    replaced by its successor, or several that turned out to be one stream each. A listing moves
    with its feed id, so a player's favorite keeps playing. Where a category has both, the one a
    player is being sent is kept (the new channel's when both are), with the name of either and a
    switch that is off on either staying off. Called after the collections' own members have
    moved, inside the same unit; no commit. How many listings moved or went.

    Every place is moved before any category is worked out again: sync() after the first of
    several would find the next one's new channel held by a collection with no listing yet, and
    give it a second id."""
    merges = {old: new for old, new in merges.items() if None not in (old, new) and old != new}
    if not merges:
        return 0
    entries, listings = {}, {}
    for chunk in chunked(sorted(set(merges) | set(merges.values())), _CHUNK):
        for model, found in ((OutputEntry, entries), (OutputListing, listings)):
            for row in model.query.filter(model.provider_channel_id.in_(chunk)):
                found.setdefault(row.provider_channel_id, {})[row.category_id] = row
    cats, moving, going, count = set(), {}, set(), 0
    for old, new in sorted(merges.items()):
        by_hand = entries.setdefault(new, {})
        for category_id, entry in entries.pop(old, {}).items():
            cats.add(category_id)
            if category_id in by_hand:
                going.add(entry)
            else:
                by_hand[category_id] = entry
                moving[entry] = new
        have = listings.setdefault(new, {})
        for category_id, row in listings.pop(old, {}).items():
            cats.add(category_id)
            count += 1
            other = have.get(category_id)
            if other is None:
                have[category_id] = row
                moving[row] = new
                continue
            keep, drop = (row, other) if row.entry_id is not None and other.entry_id is None else (other, row)
            keep.off_at = keep.off_at or drop.off_at
            keep.name = keep.name or drop.name
            going.add(drop)
            if keep is row:
                have[category_id] = row
                moving[row] = new
    forget_entry_items([row.id for row in going if isinstance(row, OutputEntry)])
    for row in going:
        db.session.delete(row)
    db.session.flush()
    for row, new in moving.items():
        if row not in going:
            row.provider_channel_id = new  # provider-channel-write-ok: an entry's or a listing's pointer, not a channel row's
    # The collections that hold a new channel too: an answer that left the old one out moved to
    # it with the member, and may have taken it out of a category that listed it already.
    for chunk in chunked(sorted(set(merges.values())), _CHUNK):
        cats |= {c for (c,) in db.session.query(OutputEntry.category_id).join(
            OutputDynamicMember, OutputDynamicMember.collection_id == OutputEntry.collection_id).filter(
            OutputDynamicMember.provider_channel_id.in_(chunk)).distinct()}
    sync(cats)
    return count


def pointed_provider_channels() -> set:
    """Every provider channel id an entry or a listing names. Two queries."""
    return {pc for model in (OutputEntry, OutputListing)
            for (pc,) in db.session.query(model.provider_channel_id).filter(
                model.provider_channel_id.isnot(None)).distinct()}


def sweep_gone() -> int:
    """Delete every entry and listing whose channel, merged channel, collection or category no
    longer exists: reconcile()'s second net behind the delete paths. Mutates without committing.
    How many, each kind named in a WARNING since it is a missed teardown."""
    if (db.session.query(OutputListing.id).first() is None
            and db.session.query(OutputEntry.id).first() is None):
        return 0
    gone = {}
    for model in (OutputEntry, OutputListing):
        lost = [db.and_(model.provider_channel_id.isnot(None), ~db.session.query(Channel.id).filter(
                    Channel.provider_channel_id == model.provider_channel_id).exists()),
                db.and_(model.group_id.isnot(None), ~db.session.query(ChannelGroup.id).filter(
                    ChannelGroup.id == model.group_id).exists()),
                ~db.session.query(OutputCategory.id).filter(OutputCategory.id == model.category_id).exists()]
        if model is OutputEntry:
            lost.append(db.and_(model.collection_id.isnot(None), ~db.session.query(ChannelCollection.id).filter(
                ChannelCollection.id == model.collection_id).exists()))
        gone[model] = db.session.query(model.id, model.category_id).filter(db.or_(*lost)).all()
    if not any(gone.values()):
        return 0
    forget_entry_items([i for i, _c in gone[OutputEntry]])
    for model, rows in gone.items():
        for chunk in chunked([i for i, _c in rows], _CHUNK):
            model.query.filter(model.id.in_(chunk)).delete(synchronize_session=False)
    sync({c for _i, c in gone[OutputEntry]} & {c for (c,) in db.session.query(OutputCategory.id)})
    log.warning('IPTV output: %d thing(s) put in your own categories and %d channel(s) listed there no longer '
                'exist and were not taken out when they were deleted; taken out now',
                len(gone[OutputEntry]), len(gone[OutputListing]))
    return len(gone[OutputEntry]) + len(gone[OutputListing])
