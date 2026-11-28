"""The IPTV output's arrangement: its categories, with ids that stay put, and where each channel
sits in them (dev/docs/DESIGN-output-feed.md 16, dev/changelog/1797).

A category is an `output_categories` row and its id is the `category_id` an IPTV player is sent.
An item is what moves as one piece: a feed row, or all of a league's numbered sports channels
(`item_key()`). These functions, and nothing else, write these tables:

- `reconcile()` gives a new item or category its row, at the end of the category or list it
  arrives in, marked `placed_auto`, and deletes an item whose row is gone. It runs after every
  write request, after the sports placement pass, after a sync and at startup.
- `arrange()` applies what is stored to catalog()'s rows. It never writes: the list is built on
  a player's GET.
- `forget_items()` deletes an item inside the unit that deletes the row it names, since channel,
  group and league ids are reused.
- `carry_item()` hands a channel's place to the channel its guide row moved to.
- `rename_item()` and `rename_category()` set or clear the owner's output name (16.7, dev/changelog/1800).
- `move_category()`, `move_item()`, `make_category()`, `delete_category()`, `forget_category()`
  and `mark_fine()` are the owner's moves (16.2, 16.4).
- `backfill()` discharges migration 159 once, from today's order.

An item's category is fixed when it is placed. A provider renaming or dropping a category moves
nothing (16.2)."""

import logging
import unicodedata
from datetime import datetime, timedelta

from sqlalchemy.exc import OperationalError, SQLAlchemyError

from . import db
from .database import (OUTPUT_BUILTIN_CHANNELBIN, OUTPUT_BUILTIN_UNCATEGORIZED,
                       OUTPUT_CATEGORY_ARRIVED, OUTPUT_CATEGORY_MADE, OUTPUT_ITEM_FEED,
                       OUTPUT_ITEM_LEAGUE, OutputCategory, OutputItem)
from .db_utils import retry_on_locked
from .fmt_utils import counted

log = logging.getLogger(__name__)

#: How often reconcile() moves a category's `last_sent_at`: the page shows a date, so a write on
#: every run would buy nothing and make every web UI write a second one.
LAST_SENT_STEP = timedelta(hours=1)


def source_key(name) -> str:
    """A category's identity: the name it arrives with, stripped, inner whitespace collapsed and
    case-folded. The one spelling, at write and at lookup."""
    return ' '.join((name or '').split()).casefold()


def _builtin_of(key: str):
    from .output_feed import UNCATEGORIZED, UP_NEXT_CATEGORY
    if key == source_key(UNCATEGORIZED):
        return OUTPUT_BUILTIN_UNCATEGORIZED
    if key == source_key(UP_NEXT_CATEGORY):
        return OUTPUT_BUILTIN_CHANNELBIN
    return None


def item_key(row) -> tuple:
    """(item_kind, item_id) of a catalog FeedRow: a league's numbered sports channel is its
    league's item, everything else its own feed row's (a picture-in-picture channel's swapped
    copy its channel's, as in a lineup)."""
    from . import output_feed as of
    if row.kind == of.KIND_SPORTS and not row.row.is_team:
        return OUTPUT_ITEM_LEAGUE, row.row.league.id
    if row.kind in (of.KIND_CHANNEL, of.KIND_GROUP, of.KIND_SPORTS, of.KIND_UP_NEXT, of.KIND_PIP):
        return OUTPUT_ITEM_FEED, of.lineup_key(row.feed_id)
    raise ValueError(f'unknown feed row kind {row.kind!r}')


def category_name(cat) -> str:
    """What a category is sent as: the owner's name, else the one it arrived with."""
    return cat.name or cat.source_name or ''


def renamable(kind: str) -> bool:
    """Whether a feed row of this kind can be given an output name: a channel and a group can;
    ChannelBin's own channels keep their generated names (16.7)."""
    from . import output_feed as of
    if kind in (of.KIND_CHANNEL, of.KIND_GROUP):
        return True
    if kind in (of.KIND_SPORTS, of.KIND_UP_NEXT, of.KIND_PIP):
        return False
    raise ValueError(f'unknown feed row kind {kind!r}')


# ── Names ──────────────────────────────────────────────────────────────────────────────────

#: The longest output name, the width of the `name` columns (16.7).
NAME_MAX = 100


class Refused(Exception):
    """A change to the arrangement that cannot be made, said in words for the page. `status` is
    the HTTP status the route answers with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def name_problem(name) -> str:
    """Why `name` cannot be an output name, '' when it can (16.7). The playlist line carries a
    name inside double quotes and one line per channel, so neither a quote nor a line break may
    reach it; the other control characters and the Unicode line and paragraph separators go with
    them, since a player may split a line on those too."""
    if not isinstance(name, str) or not name.strip():
        return 'Type a name.'
    if len(name.strip()) > NAME_MAX:
        return f'A name can be at most {NAME_MAX} characters.'
    if any(unicodedata.category(ch) in ('Cc', 'Zl', 'Zp') for ch in name):
        return 'A name cannot have a line break or a tab in it.'
    if '"' in name:
        return 'A name cannot have a double quote (") in it: the playlist file an IPTV player reads cannot carry one.'
    return ''


def _clean(name):
    """`name` checked and trimmed, or None to clear. Raises Refused."""
    if name is None:
        return None
    problem = name_problem(name)
    if problem:
        raise Refused(problem)
    return name.strip()


def _real_name(item) -> str:
    """The name ChannelBin itself uses for a channel's or group's item. Raises Refused for an
    item that cannot be renamed, or whose row is gone."""
    from . import output_feed as of
    from .database import Channel, ChannelGroup
    if item.item_kind == OUTPUT_ITEM_LEAGUE:
        raise Refused('A league\'s numbered sports channels keep the names ChannelBin gives them.')
    if item.item_kind != OUTPUT_ITEM_FEED:
        raise ValueError(f'unknown output item kind {item.item_kind!r}')
    kind, row_id = of.decode_feed_id(item.item_id)
    if not renamable(kind):
        raise Refused('ChannelBin names its own channels, so this one keeps its name.')
    row = db.session.get(Channel if kind == of.KIND_CHANNEL else ChannelGroup, row_id)
    if row is None:
        raise Refused('That channel is not in the TV Guide any more.', 404)
    return row.name


def rename_item(item_id: int, name) -> dict:
    """Give a channel's or group's item the name an IPTV player is sent, or clear it with None
    so the player gets the real name again. A name equal to the real one stores nothing. Its own
    commit; the route's after-request hook drops the kept answers. Raises Refused."""
    name = _clean(name)

    @retry_on_locked()
    def _rename_and_commit():
        item = db.session.get(OutputItem, item_id)
        if item is None:
            raise Refused('That channel has no place on the IPTV output any more.', 404)
        real = _real_name(item)
        item.name = None if name is None or name == real else name
        db.session.commit()
        return {'name': item.name or real, 'real': real, 'renamed': item.name is not None}

    return _rename_and_commit()


def category_name_taken(name: str, cats, except_id=None):
    """The category other than `except_id` that a player could not tell apart from one called
    `name` (16.7): one sent under that name, or arriving under it. None when there is none."""
    key = source_key(name)
    for cat in cats:
        if cat.id == except_id:
            continue
        if source_key(category_name(cat)) == key or (cat.source_key is not None and cat.source_key == key):
            return cat
    return None


def rename_category(category_id: int, name) -> dict:
    """Give a category the name an IPTV player is sent, or clear it with None so it is sent
    under the name it arrives with. A name another category has, or arrives with, is refused,
    after the same normalizing as a category's identity. A category the owner made has no name
    to go back to, so it cannot be cleared. Its own commit. Raises Refused."""
    name = _clean(name)

    @retry_on_locked()
    def _rename_and_commit():
        cats = OutputCategory.query.all()
        cat = next((c for c in cats if c.id == category_id), None)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        if cat.origin == OUTPUT_CATEGORY_MADE:
            if name is None:
                raise Refused('A category you made needs a name.')
        elif cat.origin != OUTPUT_CATEGORY_ARRIVED:
            raise ValueError(f'unknown output category origin {cat.origin!r}')
        if name is not None:
            other = category_name_taken(name, cats, except_id=cat.id)
            if other is not None:
                raise Refused(f'Another category is already called "{category_name(other)}", or arrives '
                              'with that name, so an IPTV player could not tell the two apart.', 409)
        cat.name = None if name is None or name == cat.source_name else name
        db.session.commit()
        return {'name': category_name(cat), 'source': cat.source_name or '',
                'renamed': cat.name is not None and cat.origin == OUTPUT_CATEGORY_ARRIVED}

    return _rename_and_commit()


# ── Moving ─────────────────────────────────────────────────────────────────────────────────

#: Where a move puts something in its list: first, last, or right after a named one.
PLACE_TOP = 'top'
PLACE_BOTTOM = 'bottom'
PLACE_AFTER = 'after'
PLACES = (PLACE_TOP, PLACE_BOTTOM, PLACE_AFTER)

#: A move that names a row the page showed and the database no longer has.
_CHANGED = 'The list changed since the page was loaded. Reload the page and try again.'


def _placed(order: list, moving: int, place: str, after) -> list:
    """`order`, a list of ids, with `moving` taken out and put back at `place`. Raises Refused
    for a place it does not know or an `after` that is not in the list."""
    rest = [x for x in order if x != moving]
    if place == PLACE_TOP:
        at = 0
    elif place == PLACE_BOTTOM:
        at = len(rest)
    elif place == PLACE_AFTER:
        if after not in rest:
            raise Refused(_CHANGED, 409)
        at = rest.index(after) + 1
    else:
        raise Refused(f'Say where to put it: one of {", ".join(PLACES)}.')
    rest.insert(at, moving)
    return rest


def _renumber(rows_by_id: dict, order: list) -> None:
    """Write each row's `position` as its index in `order`: one pass, one commit by the caller,
    however long the list (16.3)."""
    for n, row_id in enumerate(order):
        row = rows_by_id[row_id]
        if row.position != n:
            row.position = n


def _sorted_categories() -> list:
    return sorted(OutputCategory.query.all(), key=lambda c: (c.position, c.id))


def move_category(category_id: int, place: str, after=None) -> dict:
    """Put a category first, last, or right after another in the list everyone gets. Moving it
    clears its "placed automatically" mark (16.4). Its own commit. Raises Refused."""
    @retry_on_locked()
    def _move_and_commit():
        cats = _sorted_categories()
        by_id = {c.id: c for c in cats}
        cat = by_id.get(category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        _renumber(by_id, _placed([c.id for c in cats], cat.id, place, after))
        cat.placed_auto = False
        db.session.commit()
        return {'name': category_name(cat)}

    return _move_and_commit()


def move_item(item_id: int, category_id: int, place: str, after=None) -> dict:
    """Put an item in a category, first, last or right after another item there: another
    category than the one it is in, or the same one to change its place. Its home, the category
    it arrived in, is kept, so it can be put back. Moving it clears its "placed automatically"
    mark. Its own commit. Raises Refused."""
    @retry_on_locked()
    def _move_and_commit():
        item = db.session.get(OutputItem, item_id)
        if item is None:
            raise Refused('That channel has no place on the IPTV output any more.', 404)
        dest = db.session.get(OutputCategory, category_id)
        if dest is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        there = (OutputItem.query.filter(OutputItem.category_id == dest.id)
                 .order_by(OutputItem.position, OutputItem.id).all())
        by_id = {i.id: i for i in there}
        by_id[item.id] = item
        order = _placed([i.id for i in there], item.id, place, after)
        item.category_id = dest.id
        _renumber(by_id, order)
        item.placed_auto = False
        db.session.commit()
        return {'category': category_name(dest), 'home': item.category_id == item.home_category_id}

    return _move_and_commit()


def make_category(name, place: str = PLACE_BOTTOM, after=None) -> dict:
    """Make a category of the owner's own, at `place` in the list. It holds only what is moved
    into it, and a player is sent it once something in it is on the output (16.2). Its name is
    checked as a rename is. Its own commit. Raises Refused."""
    name = _clean(name)
    if name is None:
        raise Refused('Type a name.')

    @retry_on_locked()
    def _make_and_commit():
        cats = _sorted_categories()
        other = category_name_taken(name, cats)
        if other is not None:
            raise Refused(f'A category is already called "{category_name(other)}", or arrives with '
                          'that name, so an IPTV player could not tell the two apart.', 409)
        cat = OutputCategory(origin=OUTPUT_CATEGORY_MADE, name=name, position=len(cats),
                             created_at=datetime.utcnow())
        db.session.add(cat)
        db.session.flush()
        by_id = {c.id: c for c in cats}
        by_id[cat.id] = cat
        _renumber(by_id, _placed([c.id for c in cats], cat.id, place, after))
        db.session.commit()
        return {'id': cat.id, 'name': name}

    return _make_and_commit()


#: delete_category()'s destination that sends each item back to the category it arrived in.
TO_HOME = 'home'


def _rehome(cat_id: int, items) -> None:
    """Every item whose home is the category about to go takes the category it is in now as its
    home, so "put back where it arrived" never names a row that is gone (16.6)."""
    for item in items:
        if item.home_category_id == cat_id:
            item.home_category_id = item.category_id


def delete_category(category_id: int, to=TO_HOME) -> dict:
    """Delete a category the owner made. What is in it goes to the end of `to`, a category id,
    or with TO_HOME each item back to the category it arrived in; an item whose home is this
    one, or is gone, goes to the built-in Uncategorized category. An arrived category is never
    deleted: forget_category() is its way out. Its own commit. Raises Refused."""
    @retry_on_locked()
    def _delete_and_commit():
        placer = _Placer(datetime.utcnow())
        cats = {c.id: c for c in OutputCategory.query.all()}
        cat = cats.get(category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        if cat.origin == OUTPUT_CATEGORY_ARRIVED:
            raise Refused('Only a category you made can be deleted. One that arrives can be forgotten '
                          'once nothing arrives in it and nothing is in it.')
        if cat.origin != OUTPUT_CATEGORY_MADE:
            raise ValueError(f'unknown output category origin {cat.origin!r}')
        target = None
        if to != TO_HOME:
            target = cats.get(to)
            if target is None or target.id == cat.id:
                raise Refused(_CHANGED, 409)
        items = list(placer.items.values())
        held = sorted((i for i in items if i.category_id == cat.id), key=lambda i: (i.position, i.id))
        for item in held:
            dest = target or cats.get(item.home_category_id)
            if dest is None or dest.id == cat.id:
                dest = placer.category(_arrived_as(''), auto=True)
            item.category_id = dest.id
            item.position = placer.item_end.get(dest.id, 0)
            placer.item_end[dest.id] = item.position + 1
        _rehome(cat.id, items)
        db.session.delete(cat)
        db.session.commit()
        return {'moved': len(held)}

    return _delete_and_commit()


def forget_category(category_id: int) -> dict:
    """Forget an arrived category that holds nothing and that nothing on the output arrives in
    any more (16.2), for everyone. If its name arrives again later it is a new row with a new
    id. The two built-in categories and the owner's own are never forgotten. Its own commit.
    Raises Refused."""
    @retry_on_locked()
    def _forget_and_commit():
        cat = db.session.get(OutputCategory, category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        if cat.origin == OUTPUT_CATEGORY_MADE:
            raise Refused('A category you made is deleted, not forgotten.')
        if cat.origin != OUTPUT_CATEGORY_ARRIVED:
            raise ValueError(f'unknown output category origin {cat.origin!r}')
        if cat.builtin is not None:
            raise Refused('ChannelBin keeps this category. It can be renamed or moved.')
        items = {(i.item_kind, i.item_id): i for i in OutputItem.query.all()}
        if any(i.category_id == cat.id for i in items.values()):
            raise Refused('Something is still in it. Move it out first.', 409)
        if any(name is not None and source_key(name) == cat.source_key for _key, name in _arrivals(items)):
            raise Refused('Something on the output still arrives in it, so it would come straight back.', 409)
        _rehome(cat.id, items.values())
        db.session.delete(cat)
        db.session.commit()
        return {'source': cat.source_name or ''}

    return _forget_and_commit()


def mark_fine(item_id: int = None, category_id: int = None) -> int:
    """The owner says something placed automatically is fine where it is: clear the mark on one
    item, one category, or with neither on all of them (16.4). How many marks it cleared. Its
    own commit."""
    @retry_on_locked()
    def _clear_and_commit():
        if item_id is not None:
            rows = [r for r in [db.session.get(OutputItem, item_id)] if r is not None]
        elif category_id is not None:
            rows = [r for r in [db.session.get(OutputCategory, category_id)] if r is not None]
        else:
            rows = (OutputItem.query.filter(OutputItem.placed_auto.is_(True)).all()
                    + OutputCategory.query.filter(OutputCategory.placed_auto.is_(True)).all())
        cleared = 0
        for row in rows:
            if row.placed_auto:
                row.placed_auto = False
                cleared += 1
        db.session.commit()
        return cleared

    return _clear_and_commit()


def sent_names_now() -> tuple:
    """(provider keys, league keys): the source keys of every category name a provider's channel
    list has right now, whether or not the channel is in the guide, and of every league's name.
    An arrived category whose key is in neither is no longer sent (16.2). Two queries; the first
    reads ix_channels_category_name."""
    from .database import Channel, SportsLeague
    provider = {source_key(n) for (n,) in db.session.query(Channel.category_name).distinct() if n}
    leagues = {source_key(n) for (n,) in db.session.query(SportsLeague.name) if n}
    return provider, leagues


# ── What the output could list ─────────────────────────────────────────────────────────────

def _arrived_as(category_name_) -> str:
    from .output_feed import UNCATEGORIZED
    return (category_name_ or '').strip() or UNCATEGORIZED


def _arrivals(known) -> list:
    """[(item key, the category it arrives in)] for every item the output could list, in the
    catalog's order. Reads identities and names only - no health, no games, no ORM objects for
    the guide's rows - so it is cheap enough to run after every write. A group's category is
    read only when it has no item in `known` (None for one that has), since nothing else needs
    it: a group with no pinned listings member arrives in its first member's category, where
    the catalog would ask which member plays now, and the answer is used once, when the group is
    placed. Eight queries, nine with a new group."""
    # duplicated from output_feed.guide_rows and _own_rows - the same rows in the same order,
    # without the health and game reads those need for a play
    from . import output_feed as of
    from . import sports_feed, sports_up_next
    from .channel_groups import guide_row_sort_key
    from .database import Channel, ChannelGroup, ChannelGroupMember, PipChannel
    guide = []
    for ch in (db.session.query(Channel.id, Channel.name, Channel.category_name, Channel.guide_sort_order)
               .filter(Channel.in_guide.is_(True))):  # guide-flag-read-ok: the feed's own-row half, as guide_rows()
        guide.append((guide_row_sort_key(ch), (OUTPUT_ITEM_FEED, of.feed_id_for_channel(ch.id)),
                      _arrived_as(ch.category_name)))
    groups = (db.session.query(ChannelGroup.id, ChannelGroup.name, ChannelGroup.guide_sort_order,
                               ChannelGroup.guide_listings_channel_id)
              .filter(ChannelGroup.in_guide.is_(True)).all())
    new = {g.id for g in groups if (OUTPUT_ITEM_FEED, of.feed_id_for_group(g.id)) not in known}
    members = {}
    if new:
        for group_id, channel_id, category in (
                db.session.query(ChannelGroupMember.group_id, ChannelGroupMember.channel_id, Channel.category_name)
                .join(Channel, Channel.id == ChannelGroupMember.channel_id)
                .filter(ChannelGroupMember.group_id.in_(new))
                .order_by(ChannelGroupMember.group_id, ChannelGroupMember.position)):
            members.setdefault(group_id, []).append((channel_id, category))
    for g in groups:
        name = None
        if g.id in new:
            # channel_groups.guide_listings_member(): a pin on a channel that left is ignored.
            listed = members.get(g.id, [])
            lead = next((c for i, c in listed if i == g.guide_listings_channel_id),
                        listed[0][1] if listed else '')
            name = _arrived_as(lead)
        guide.append((guide_row_sort_key(g), (OUTPUT_ITEM_FEED, of.feed_id_for_group(g.id)), name))
    guide.sort(key=lambda e: e[0])
    out = [(key, name) for _order, key, name in guide]
    by_league = {}
    for ch in sports_up_next.channels(everything=True):
        key = (OUTPUT_ITEM_FEED, of.feed_id_for_up_next(ch.number))
        if ch.everything:
            out.append((key, of.UP_NEXT_CATEGORY))
        else:
            by_league.setdefault(ch.league.id, (ch.league, []))[1].append((key, ch.league.name))
    for one in sports_feed.served_channels():
        key = ((OUTPUT_ITEM_FEED, of.feed_id_for_sports(one.row.id)) if one.is_team
               else (OUTPUT_ITEM_LEAGUE, one.league.id))
        by_league.setdefault(one.league.id, (one.league, []))[1].append((key, one.league.name))
    for _id, (_league, items) in sorted(by_league.items(), key=lambda kv: (kv[1][0].name.lower(), kv[0])):
        out += items
    for (pip_id,) in db.session.query(PipChannel.id).order_by(PipChannel.id):
        out.append(((OUTPUT_ITEM_FEED, of.feed_id_for_pip(pip_id)), of.UP_NEXT_CATEGORY))
    return out


# ── Placing ────────────────────────────────────────────────────────────────────────────────

class _Placer:
    """The stored categories and items, loaded once, and the one way a new one is added: at the
    end of the list, or of its category."""

    def __init__(self, now: datetime):
        self.now = now
        cats = OutputCategory.query.all()
        # source_key is UNIQUE, and NULL only on a made category, which nothing arrives in.
        self.by_key = {c.source_key: c for c in cats if c.source_key is not None}
        # (item_kind, item_id) is UNIQUE.
        self.items = {(i.item_kind, i.item_id): i for i in OutputItem.query.all()}
        self.cat_end = max((c.position for c in cats), default=-1) + 1
        self.item_end = {}
        for item in self.items.values():
            self.item_end[item.category_id] = max(self.item_end.get(item.category_id, 0), item.position + 1)
        self.stamped = set()
        self.added = 0

    def category(self, source_name: str, auto: bool):
        key = source_key(source_name)
        cat = self.by_key.get(key)
        if cat is None:
            cat = OutputCategory(origin=OUTPUT_CATEGORY_ARRIVED, builtin=_builtin_of(key),
                                 source_key=key, source_name=source_name.strip(),
                                 position=self.cat_end, placed_auto=auto, last_sent_at=self.now,
                                 created_at=self.now)
            db.session.add(cat)
            db.session.flush()
            self.by_key[key] = cat
            self.cat_end += 1
            self.added += 1
        return cat

    def stamp(self, cat) -> None:
        if cat.id in self.stamped:
            return
        self.stamped.add(cat.id)
        if cat.last_sent_at is None or cat.last_sent_at < self.now - LAST_SENT_STEP:
            cat.last_sent_at = self.now
            self.added += 1

    def item(self, key: tuple, source_name, auto: bool) -> None:
        """Place `key` in the category `source_name` names, unless it has a place. For one that
        has, only stamp that category when it exists: an item's category is fixed once placed,
        so a name it arrives under now makes no row of its own (16.2). `source_name` is None
        when the caller did not read it (an existing group's)."""
        if key in self.items:
            cat = self.by_key.get(source_key(source_name)) if source_name is not None else None
            if cat is not None:
                self.stamp(cat)
            return
        cat = self.category(source_name, auto)
        self.stamp(cat)
        position = self.item_end.get(cat.id, 0)
        item = OutputItem(item_kind=key[0], item_id=key[1], category_id=cat.id,
                          home_category_id=cat.id, position=position, placed_auto=auto,
                          created_at=self.now)
        db.session.add(item)
        self.items[key] = item
        self.item_end[cat.id] = position + 1
        self.added += 1


def _gone_items(items: dict) -> list:
    """The stored items whose channel, group, league or ChannelBin channel no longer exists. One
    query over every kind that has items. The Up next channel for everything has no row of its
    own and is never gone."""
    from sqlalchemy import literal, select, union_all
    from . import output_feed as of
    from .database import (Channel, ChannelGroup, PipChannel, SportsFeedChannel, SportsLeague,
                           SportsUpNextChannel)
    by_table = {Channel: {}, ChannelGroup: {}, SportsFeedChannel: {}, SportsUpNextChannel: {},
                PipChannel: {}, SportsLeague: {}}
    table_of = {of.KIND_CHANNEL: Channel, of.KIND_GROUP: ChannelGroup, of.KIND_SPORTS: SportsFeedChannel,
                of.KIND_UP_NEXT: SportsUpNextChannel, of.KIND_PIP: PipChannel}
    for key, item in items.items():
        if key[0] == OUTPUT_ITEM_LEAGUE:
            by_table[SportsLeague].setdefault(key[1], []).append(item)
            continue
        kind, row_id = of.decode_feed_id(key[1])
        if kind == of.KIND_UP_NEXT and row_id == 0:
            continue
        by_table[table_of[kind]].setdefault(row_id, []).append(item)
    asked = [(table.__tablename__, table, wanted) for table, wanted in by_table.items() if wanted]
    if not asked:
        return []
    have = set(db.session.execute(union_all(*[
        select(literal(name).label('t'), table.id).where(table.id.in_(list(wanted)))
        for name, table, wanted in asked])).all())
    return [item for name, _table, wanted in asked for row_id, found in wanted.items()
            if (name, row_id) not in have for item in found]


def reconcile(now: datetime = None) -> int:
    """Record every item and category the output could list that has no row yet, stamp the
    categories something arrives in, and delete the items whose row is gone (16.4). How many
    rows it wrote; usually none, and then it commits nothing. Drops the kept catalog answers
    after a commit that changed anything. Takes no admission ticket: tens of rows."""
    @retry_on_locked()
    def _reconcile_and_commit():
        placer = _Placer(now or datetime.utcnow())
        gone = _gone_items(placer.items)
        for item in gone:
            del placer.items[(item.item_kind, item.item_id)]
            db.session.delete(item)
        for key, source_name in _arrivals(placer.items):
            placer.item(key, source_name, auto=True)
        written = placer.added + len(gone)
        if written:
            db.session.commit()
        else:
            db.session.rollback()
        return written, len(gone)

    written, gone = _reconcile_and_commit()
    if written:
        from .output_feed import forget_answers
        forget_answers()
        if gone:
            log.info('IPTV output: forgot the place of %s whose row is gone', counted(gone, 'channel'))
    return written


def reconcile_guarded(where: str) -> int:
    """reconcile() for a caller whose own work must not fail with it: a write request already
    answered, a sync, the sports placement pass. A database error is logged with its traceback
    and the next run records what this one missed; until then a list built meanwhile places the
    item itself and says so (arrange())."""
    try:
        return reconcile()
    except SQLAlchemyError:
        db.session.rollback()
        log.warning('IPTV output: recording new channels\' places after %s failed; the next write '
                    'tries again', where, exc_info=True)
        return 0


def backfill(cfg) -> None:
    """Discharge migration 159's obligation: record today's catalog as the arrangement, in
    today's order - categories in the order their first channel comes, each one's items in
    order - with nothing marked placed automatically, and stamp the obligation in the same
    commit. Run from create_app() before the scheduler starts. Adds only what has no row, so a
    second run after a crash before the stamp changes nothing it already wrote."""
    from .migrations import _BF_OUTPUT_ARRANGEMENT, finish_obligation, obligation_pending
    from .output_feed import unarranged_rows
    if not obligation_pending(_BF_OUTPUT_ARRANGEMENT):
        return

    @retry_on_locked()
    def _fill_and_commit():
        placer = _Placer(datetime.utcnow())
        for row in unarranged_rows(cfg):
            placer.item(item_key(row), row.category, auto=False)
        finish_obligation(_BF_OUTPUT_ARRANGEMENT)
        db.session.commit()
        return len(placer.by_key), len(placer.items)

    cats, items = _fill_and_commit()
    log.info('IPTV output: recorded today\'s order as %s in %s',
             counted(items, 'item'), counted(cats, 'category', 'categories'))


# ── Deleting ───────────────────────────────────────────────────────────────────────────────

def forget_items(feed_ids=(), league_ids=()) -> None:
    """Delete the items of these feed rows and leagues, and take the feed ids out of every
    login's channel list (output_feed.forget_lineup_ids()). Called inside the unit that deletes
    the rows, by every path that deletes a channel, a group, a league or a picture-in-picture
    channel: their ids can be handed out again, and an item left behind would give the next row
    with that id this one's place. Mutates without committing; reconcile() deletes any it still
    finds as a second net."""
    from .output_feed import forget_lineup_ids, lineup_key
    keys = sorted({lineup_key(f) for f in feed_ids})
    if keys:
        OutputItem.query.filter(OutputItem.item_kind == OUTPUT_ITEM_FEED,
                                OutputItem.item_id.in_(keys)).delete(synchronize_session=False)
        forget_lineup_ids(keys)
    leagues = sorted(set(league_ids))
    if leagues:
        OutputItem.query.filter(OutputItem.item_kind == OUTPUT_ITEM_LEAGUE,
                                OutputItem.item_id.in_(leagues)).delete(synchronize_session=False)


def carry_item(old_feed_id: int, new_feed_id: int) -> None:
    """A channel's guide row moved to another channel (a Re-point, a duplicate removed with
    transfer): the new one takes the old one's place on the output, so its number and folder
    stay what the player had. When the new one already has a place, the owner arranged it, so
    that one is kept and the old one's is deleted (DESIGN-output-feed.md 16.1). Mutates without
    committing: called inside the move's own unit."""
    from .output_feed import lineup_key
    old_key, new_key = lineup_key(old_feed_id), lineup_key(new_feed_id)
    old = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=old_key).first()
    if old is None:
        return
    if OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=new_key).first() is not None:
        db.session.delete(old)
    else:
        old.item_id = new_key


# ── Applying it ────────────────────────────────────────────────────────────────────────────

def _next_category_id(cats: dict) -> int:
    """The id SQLite will give the next category: one past the highest it ever issued, which
    sqlite_sequence holds for an AUTOINCREMENT table."""
    from sqlalchemy import text
    try:
        seq = db.session.execute(text("SELECT seq FROM sqlite_sequence WHERE name = 'output_categories'")).scalar()
    except OperationalError:
        seq = None
    return max(seq or 0, max(cats, default=0)) + 1


def arrange(rows: list) -> list:
    """catalog()'s rows, unnumbered, in the stored arrangement (16.5): each row's `category` and
    `category_id` are its item's category's, its `sent_name` the owner's output name for a
    channel or group (else its real `name`, which is left alone), its `item_id` its item's, its
    `arrives_in` the category name it arrived with (what `category` held), categories in their order, items in theirs, and a
    row keeps its place inside its item (a league's numbered channels in number order, a
    picture-in-picture channel's swapped copy after it). Two queries, none per row.

    It never writes. A row with no item is a write path that missed reconcile(): it goes at the
    end of the category it arrives in, and a category with no row goes at the end of the list
    under its arriving name, with the id the next reconcile() will most likely give it. The
    answer is not kept (output_feed.answer_not_kept()) and a WARNING names each row, so the
    next ask, after any write, comes out recorded."""
    from .output_feed import answer_not_kept
    cats = {c.id: c for c in OutputCategory.query.all()}
    items = {(i.item_kind, i.item_id): i for i in OutputItem.query.all()}
    by_key = {c.source_key: c for c in cats.values() if c.source_key is not None}
    cat_end = max((c.position for c in cats.values()), default=-1) + 1
    item_end = {}
    for item in items.values():
        item_end[item.category_id] = max(item_end.get(item.category_id, 0), item.position + 1)
    provisional = {}
    next_id = None
    spots = {}
    unrecorded = []
    keyed = []
    for index, row in enumerate(rows):
        key = item_key(row)
        spot = spots.get(key)
        if spot is None:
            item = items.get(key)
            cat = cats.get(item.category_id) if item is not None else None
            if cat is not None:
                spot = (cat.position, cat.id, item.position, item.id, category_name(cat),
                        item.name if renamable(row.kind) else None)
            else:
                unrecorded.append(f'{row.name} ({row.feed_id})')
                arrived = _arrived_as(row.category)
                cat = by_key.get(source_key(arrived))
                if cat is not None:
                    cat_pos, cat_id, name = cat.position, cat.id, category_name(cat)
                else:
                    if source_key(arrived) not in provisional:
                        if next_id is None:
                            next_id = _next_category_id(cats)
                        provisional[source_key(arrived)] = (cat_end, next_id, arrived)
                        cat_end += 1
                        next_id += 1
                    cat_pos, cat_id, name = provisional[source_key(arrived)]
                position = item_end.get(cat_id, 0)
                item_end[cat_id] = position + 1
                spot = (cat_pos, cat_id, position, 0, name, None)
            spots[key] = spot
        keyed.append((spot[:4], index, row, spot))
    keyed.sort(key=lambda k: (k[0], k[1]))
    for _order, _index, row, spot in keyed:
        row.arrives_in = _arrived_as(row.category)
        row.category_id = spot[1]
        row.category = spot[4]
        row.item_id = spot[3]
        row.sent_name = spot[5] or row.name
    if unrecorded:
        answer_not_kept()
        log.warning('IPTV output: %s on the channel list had no place recorded, so a write path '
                    'missed recording it; listed at the end of its category until the next write: %s',
                    counted(len(unrecorded), 'row'), ', '.join(unrecorded))
    return [k[2] for k in keyed]
