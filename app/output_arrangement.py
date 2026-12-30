"""The IPTV output's arrangement: its categories, with ids that stay put, and where each channel
sits in them (dev/docs/DESIGN-output-feed.md 16, dev/changelog/1797).

A category is an `output_categories` row and its id is the `category_id` an IPTV player is sent.
An item is what moves as one piece: a feed row, or all of a league's numbered sports channels
(`item_key()`). These functions, and nothing else, write these tables:

- `reconcile()` gives a new item or category its row, at the end of the category or list it
  arrives in, and deletes an item whose row is gone. It runs after every write request, after
  the sports placement pass, after a sync and at startup.
- `arrange()` applies what is stored to catalog()'s rows. It never writes: the list is built on
  a player's GET.
- `forget_items()` deletes an item inside the unit that deletes the row it names, since channel,
  group and league ids are reused.
- `carry_item()` hands a channel's place to the channel its guide row moved to.
- `rename_item()` and `rename_category()` set or clear the owner's output name (16.7, dev/changelog/1800).
- `move_category()`, `move_item()`, `make_category()`, `delete_category()` and
  `put_back()` are the owner's moves (16.2, 16.4).
- `set_category_sort()` and `set_item_sort()` set how the categories, and a category's
  channels, are ordered for everyone; `set_hidden()` hides a category from every player (16.10,
  dev/changelog/1866). A sorted list is ordered when it is read, from `sort_keys()`; an arrow on
  one first stores the sorted order as its positions and switches it to Manual.
- `backfill()` discharges migration 159 once, from today's order.

A dynamic category (17, app/dynamic_categories.py) is a category of origin `dynamic`, built on a
channel collection (dev/changelog/2262), holding one item of kind `dynamic`, which stands for
every channel the collection sends through it, as a league's
item stands for its numbered channels. Its category and item are made together by
`make_category()` and deleted together by `delete_category()`; nothing is moved into it or out
of it, and the order inside is its own sort, never an order made by hand.

One login can have its own version (16.6, dev/changelog/1804): the renames and the two moves take
a `login_id` and then store only what differs from everyone's, in `output_login_items`,
`output_login_categories` and `OutputFeedLogin.category_order`; `put_back()` removes one
difference; `forget_login()` all of them. `Arrangement` is the one reader of the whole thing,
everyone's and a login's, for arrange(), the writes and the Arrange page alike.

An item's category is fixed when it is placed. A provider renaming or dropping a category moves
nothing (16.2)."""

import json
import logging
import unicodedata
from datetime import datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from . import db
from .database import (OUTPUT_BUILTIN_CHANNELBIN, OUTPUT_BUILTIN_UNCATEGORIZED,
                       OUTPUT_CATEGORY_ARRIVED, OUTPUT_CATEGORY_DYNAMIC, OUTPUT_CATEGORY_MADE,
                       OUTPUT_CATEGORY_SORTS, OUTPUT_ITEM_DYNAMIC, OUTPUT_ITEM_ENTRY, OUTPUT_ITEM_FEED,
                       OUTPUT_ITEM_LEAGUE, OUTPUT_ITEM_SORTS, OUTPUT_SORT_ADDED,
                       OUTPUT_SORT_CHANGED, OUTPUT_SORT_MANUAL, OUTPUT_SORT_NAME,
                       OUTPUT_SORT_PROVIDER, OUTPUT_SORT_SCORE, OutputArrangementState,
                       OutputCategory, OutputFeedLogin, OutputItem, OutputLoginCategory,
                       OutputLoginItem)
from .db_utils import retry_on_locked
from .event_channels import is_event_category
from .fmt_utils import counted

log = logging.getLogger(__name__)

#: How often reconcile() moves a category's `last_sent_at`: the page shows a date, so a write on
#: every run would buy nothing and make every web UI write a second one.
LAST_SENT_STEP = timedelta(hours=1)

#: How long after something last arrived in it an empty category nobody sends is kept, with its
#: place and its settings: an account deleted and added again finds its categories as they were.
LEFTOVER_KEEP = timedelta(days=7)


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
    league's item, a dynamic category's channel its category's (17.3), a channel in a category of
    the owner's own the entry's that brings it (18.2), everything else its own
    feed row's (a picture-in-picture channel's swapped copy its channel's, as in a lineup)."""
    from . import output_feed as of
    if row.kind == of.KIND_SPORTS and not row.row.is_team:
        return OUTPUT_ITEM_LEAGUE, row.row.league.id
    if row.kind in of.DYNAMIC_KINDS:
        return OUTPUT_ITEM_DYNAMIC, row.dynamic_category
    if row.kind in of.LISTED_KINDS:
        return OUTPUT_ITEM_ENTRY, row.entry_id
    if row.kind in (of.KIND_CHANNEL, of.KIND_GROUP, of.KIND_SPORTS, of.KIND_UP_NEXT, of.KIND_PIP):
        return OUTPUT_ITEM_FEED, of.lineup_key(row.feed_id)
    raise ValueError(f'unknown feed row kind {row.kind!r}')


def category_name(cat) -> str:
    """What a category is sent as: the owner's name, else the one it arrived with."""
    return cat.name or cat.source_name or ''


def renamable(kind: str) -> bool:
    """Whether a feed row of this kind can be given an output name: a channel and a group can;
    ChannelBin's own channels keep their generated names (16.7), and a dynamic category's
    channel has no place of its own to carry one (17.10). One in a category of the owner's own
    carries its name on its listing (output_listings.rename()), and a login's own name for it on
    its item when it was put in by hand."""
    from . import output_feed as of
    if kind in (of.KIND_CHANNEL, of.KIND_GROUP, *of.LISTED_KINDS):
        return True
    if kind in (of.KIND_SPORTS, of.KIND_UP_NEXT, of.KIND_PIP, of.KIND_DYNAMIC, of.KIND_DYNAMIC_GROUP):
        return False
    raise ValueError(f'unknown feed row kind {kind!r}')


# ── Reading it: everyone's, and one login's ────────────────────────────────────────────────

def merge_order(stored: list, present: list) -> list:
    """A stored order against what is there now (16.6): an id `present` no longer has is
    skipped, and one `stored` does not name goes right after the nearest id ahead of it in
    `present` that is already placed, or first when there is none. `present` is everyone's
    order of the same list, so a channel or category added later lands where everyone has it,
    with no write to any login."""
    have = set(present)
    out, seen = [], set()
    for x in stored:
        if x in have and x not in seen:
            out.append(x)
            seen.add(x)
    for i, x in enumerate(present):
        if x in seen:
            continue
        at = 0
        for j in range(i - 1, -1, -1):
            if present[j] in seen:
                at = out.index(present[j]) + 1
                break
        out.insert(at, x)
        seen.add(x)
    return out


def _id_list(raw, what: str):
    """A stored JSON list of ids, or None for "follows everyone's". A value that does not read
    as one is logged and read as None, so a damaged row costs the login its own order and never
    its channels."""
    if raw is None:
        return None
    try:
        ids = json.loads(raw)
        if not isinstance(ids, list):
            raise ValueError('not a list')
        return [int(i) for i in ids]
    except (TypeError, ValueError) as exc:
        log.warning('IPTV output: %s cannot be read (%s), so it follows everyone\'s order', what, exc)
        return None


# ── Sorting ────────────────────────────────────────────────────────────────────────────────

#: The sorts that need more than the arrangement's own rows: the name a player is sent, the
#: health score and the provider's position come from the feed rows (sort_keys()).
_KEYED_SORTS = (OUTPUT_SORT_NAME, OUTPUT_SORT_SCORE, OUTPUT_SORT_PROVIDER)


def name_key(name) -> str:
    """A name as the Name sorts compare it: case-folded, with any leading marks skipped, so a
    "| US | " or a star in front does not decide where it goes."""
    text = name or ''
    i = 0
    while i < len(text) and not text[i].isalnum():
        i += 1
    return text[i:].casefold()


def _sorted_ids(ids, key_of, direction: int, tie) -> list:
    """`ids` by key_of(id), descending when `direction` is -1; an id with no key (None) goes last
    either way. Ties, and the ones with no key, keep the order `tie(id)` gives them."""
    have = sorted((i for i in ids if key_of(i) is not None), key=tie)
    none = sorted((i for i in ids if key_of(i) is None), key=tie)
    have.sort(key=key_of, reverse=direction < 0)
    return have + none


def sort_keys(rows, items_by_key: dict) -> dict:
    """{item id: (name, score, provider position)} for every item among catalog()'s `rows`, what
    a category's Name, Health score and In provider's order sorts read (16.10). The name is the
    one everyone is sent; a group's score is its best channel's and its position its earliest
    channel's. ChannelBin's own channels have neither. A collection in a category of the owner's
    own is one item of many rows: its own name, its best channel's score, its earliest channel's
    position. One pass over the rows, no query: a group's members came with it."""
    from . import output_feed as of
    out = {}
    for row in rows:
        item = items_by_key.get(item_key(row))
        if item is None or (item.id in out and row.kind not in of.LISTED_KINDS):
            continue
        score = position = None
        if row.kind in (of.KIND_CHANNEL, of.KIND_LISTED):
            score, position = row.row.health_score, row.row.provider_position
            real = row.entry_name or row.given_name or row.name
        elif row.kind in (of.KIND_GROUP, of.KIND_LISTED_GROUP):
            channels = [m.channel for m in row.row.memberships if m.channel is not None]
            scores = [c.health_score for c in channels if c.health_score is not None]
            places = [c.provider_position for c in channels if c.provider_position is not None]
            score = max(scores) if scores else None
            position = min(places) if places else None
            real = row.entry_name or row.given_name or row.name
        elif item.item_kind == OUTPUT_ITEM_LEAGUE:
            real = row.row.league.name
        elif row.kind in (of.KIND_SPORTS, of.KIND_UP_NEXT, of.KIND_PIP, *of.DYNAMIC_KINDS):
            real = row.name
        else:
            raise ValueError(f'unknown feed row kind {row.kind!r}')
        if item.id in out:
            _name, best, first = out[item.id]
            score = max((s for s in (best, score) if s is not None), default=None)
            position = min((p for p in (first, position) if p is not None), default=None)
        out[item.id] = (name_key(item.name or real), score, position)
    return out


def _keys_now(items: dict) -> dict:
    """sort_keys() for a caller with no rows of its own (a write on a sorted list): the feed's
    rows before any arrangement, from one catalog build. Only asked when a list it touches is
    sorted by something its rows know."""
    from .config import load_config
    from .output_feed import listed_rows, unarranged_rows
    cfg = load_config()
    return sort_keys(unarranged_rows(cfg) + listed_rows(cfg), {(i.item_kind, i.item_id): i for i in items.values()})


def category_sort() -> tuple:
    """(how the categories are ordered for everyone, which way): Manual when nothing is stored.
    A stored word it does not know is read as Manual with a WARNING, so a damaged row costs the
    sort and never a player's list."""
    state = db.session.get(OutputArrangementState, 1)
    if state is None:
        return OUTPUT_SORT_MANUAL, 1
    if state.category_sort not in OUTPUT_CATEGORY_SORTS:
        log.warning('IPTV output: the categories\' sort "%s" is not one ChannelBin knows, so they are '
                    'in their order by hand', state.category_sort)
        return OUTPUT_SORT_MANUAL, 1
    return state.category_sort, -1 if state.category_sort_dir < 0 else 1


class Arrangement:
    """The stored arrangement, loaded once: everyone's categories and items, and with `login_id`
    that login's own rows (16.5, 16.6). It answers, for that login, the order of the categories,
    the order inside each, the category each item is in and the names; without a login, for
    everyone. Three queries, three more with a login, none per row.

    Everyone's order of a sorted list is worked out here from its sort (16.10): the categories'
    from their own rows, a category's channels from `keys` (sort_keys()), which arrange() hands
    in from the rows it has and which are read once from a catalog build when nobody did.

    A login row that names a category or item that is gone is read as following everyone's, so
    nothing here needs a write to stay right after a delete."""

    def __init__(self, login_id=None, keys=None):
        self.cats = {c.id: c for c in OutputCategory.query.all()}
        self.items = {i.id: i for i in OutputItem.query.all()}
        self.cat_sort = category_sort()
        self.keys = keys
        self.login_id = login_id
        self.login = None
        self.cat_order = None
        self.own_cats = {}
        self.own_items = {}
        if login_id is not None:
            self.login = db.session.get(OutputFeedLogin, login_id)
            if self.login is not None:
                self.cat_order = _id_list(self.login.category_order,
                                          f'the category order of login {self.login.username}')
            # login_id is UNIQUE with category_id, and with item_id.
            self.own_cats = {r.category_id: r for r in OutputLoginCategory.query.filter_by(login_id=login_id)}
            self.own_items = {r.item_id: r for r in OutputLoginItem.query.filter_by(login_id=login_id)}
        self._groups = None

    def changed(self) -> None:
        """Forget what was worked out, after a write changed a loaded row."""
        self._groups = None

    def use_keys(self, keys: dict) -> None:
        self.keys = keys
        self._groups = None

    # Categories
    def everyone_cat_ids(self) -> list:
        """Everyone's order of the categories: by their positions on Manual, else by the sort."""
        by_position = [c.id for c in sorted(self.cats.values(), key=lambda c: (c.position, c.id))]
        sort, direction = self.cat_sort
        if sort == OUTPUT_SORT_MANUAL:
            return by_position
        rank = {cid: n for n, cid in enumerate(by_position)}
        cats = self.cats
        if sort == OUTPUT_SORT_NAME:
            def key_of(cid):
                return name_key(category_name(cats[cid]))
        elif sort == OUTPUT_SORT_ADDED:
            def key_of(cid):
                return cats[cid].created_at
        elif sort == OUTPUT_SORT_CHANGED:
            def key_of(cid):
                return cats[cid].changed_at or cats[cid].created_at
        else:
            raise ValueError(f'unknown category sort {sort!r}')
        return _sorted_ids(by_position, key_of, direction, rank.get)

    def sorted_by(self, cat_id: int):
        """How everyone gets a category's channels ordered, when it is not by their positions:
        (sort, which way), else None. A stored word it does not know is read as Manual with a
        WARNING, as category_sort() does."""
        cat = self.cats.get(cat_id)
        if cat is None or cat.item_sort in (None, OUTPUT_SORT_MANUAL):
            return None
        if cat.item_sort not in OUTPUT_ITEM_SORTS:
            log.warning('IPTV output: the sort "%s" of category %d is not one ChannelBin knows, so its '
                        'channels are in their order by hand', cat.item_sort, cat_id)
            return None
        return cat.item_sort, (1 if cat.item_sort == OUTPUT_SORT_PROVIDER or cat.item_sort_dir >= 0 else -1)

    def cat_ids(self) -> list:
        everyone = self.everyone_cat_ids()
        return everyone if self.cat_order is None else merge_order(self.cat_order, everyone)

    def own_cat_name(self, cat_id: int):
        own = self.own_cats.get(cat_id)
        return own.name if own is not None else None

    def cat_name(self, cat) -> str:
        """What the login is sent the category as: its own name, else everyone's."""
        return self.own_cat_name(cat.id) or category_name(cat)

    # Items
    def own_cat_of(self, item):
        """The category the login has `item` in apart from everyone, or None."""
        own = self.own_items.get(item.id)
        if own is None or own.category_id is None or own.category_id not in self.cats:
            return None
        return own.category_id

    def cat_of(self, item) -> int:
        own = self.own_cat_of(item)
        return item.category_id if own is None else own

    def own_item_name(self, item):
        own = self.own_items.get(item.id)
        return own.name if own is not None else None

    def item_name(self, item, real):
        """What the login is sent a channel or group as: its own name, else everyone's output
        name, else `real`."""
        return self.own_item_name(item) or item.name or real

    def _grouped(self) -> tuple:
        """({category id: item ids by position}, {category id: the login's items there, by
        position}, {category id: everyone's order, worked out when first asked}). A category's
        sort is applied only when its order is asked for, so a write to a Manual category never
        builds the keys a sorted one elsewhere needs."""
        if self._groups is None:
            ordered = sorted(self.items.values(), key=lambda i: (i.position, i.id))
            by_position, here = {}, {}
            for item in ordered:
                by_position.setdefault(item.category_id, []).append(item.id)
                here.setdefault(self.cat_of(item), []).append(item)
            self._groups = (by_position, here, {})
        return self._groups

    def _sorted_items(self, ids: list, sort: str, direction: int) -> list:
        if sort in _KEYED_SORTS and self.keys is None:
            self.keys = _keys_now(self.items)
        keys, items = self.keys, self.items
        rank = {iid: n for n, iid in enumerate(ids)}
        slot = {OUTPUT_SORT_NAME: 0, OUTPUT_SORT_SCORE: 1, OUTPUT_SORT_PROVIDER: 2}
        if sort == OUTPUT_SORT_ADDED:
            def key_of(iid):
                return items[iid].created_at
        elif sort in slot:
            n = slot[sort]

            def key_of(iid):
                found = keys.get(iid)
                return found[n] if found is not None else None
        else:
            raise ValueError(f'unknown item sort {sort!r}')
        # Ties, and whatever the key cannot say (last), keep their order by hand: before the
        # first sync has written the provider's positions, In provider's order is the old order.
        return _sorted_ids(ids, key_of, direction, rank.get)

    def everyone_in(self, cat_id: int) -> list:
        """Everyone's order inside a category: item ids, by position on Manual, else by its sort."""
        by_position, _here, done = self._grouped()
        if cat_id not in done:
            ids = by_position.get(cat_id, [])
            sort = self.sorted_by(cat_id)
            done[cat_id] = self._sorted_items(ids, *sort) if sort is not None and ids else list(ids)
        return list(done[cat_id])

    def present_in(self, cat_id: int) -> list:
        """Everyone's order of what the login has in a category: without what it moved out, and
        with what only it has there last, since those have no place in everyone's order of it."""
        here = self._grouped()[1].get(cat_id, [])
        mine = {i.id for i in here if i.category_id == cat_id}
        return ([iid for iid in self.everyone_in(cat_id) if iid in mine]
                + [i.id for i in here if i.category_id != cat_id])

    def stored_order_in(self, cat_id: int):
        own = self.own_cats.get(cat_id)
        if own is None:
            return None
        return _id_list(own.item_order, f'login {self.login_id}\'s order inside category {cat_id}')

    def order_in(self, cat_id: int) -> list:
        """The login's order inside a category: its stored list against what is there now. An
        item only the login has there that the list does not name goes last, since it has no
        place in everyone's order of the category to follow (16.6)."""
        present = self.present_in(cat_id)
        stored = self.stored_order_in(cat_id)
        if stored is None:
            return present
        named = set(stored)
        last = [iid for iid in present if iid not in named and self.items[iid].category_id != cat_id]
        return merge_order(stored, [iid for iid in present if iid not in set(last)]) + last

    def moved_for_login(self, item) -> bool:
        """Whether the login has `item` in another category than everyone has it: what the page
        marks. A login's stored category that everyone's has since caught up with still holds it
        there for the login (a later move for everyone does not reach it) but is not shown as
        somewhere else."""
        own = self.own_cat_of(item)
        return own is not None and own != item.category_id

    def has_own(self) -> bool:
        """Whether the login has anything of its own."""
        return self.cat_order is not None or bool(self.own_cats) or bool(self.own_items)


def login_has_own(row) -> bool:
    """Whether an OutputFeedLogin has anything of its own in the arrangement: what puts its id in
    its catalog answers' key (output_feed.login_key(), 16.8), so every login nobody customized
    still shares one. One query, on top of the row the caller already read."""
    if row.category_order is not None:
        return True
    cats = db.session.query(OutputLoginCategory.id).filter(OutputLoginCategory.login_id == row.id).exists()
    items = db.session.query(OutputLoginItem.id).filter(OutputLoginItem.login_id == row.id).exists()
    return bool(db.session.query(or_(cats, items)).scalar())


def logins_with_own() -> set:
    """The ids of the logins with a name, category or order inside a category of their own: two
    queries for every login at once, for a page that lists them. A login whose only difference
    is its category order is not among them; the caller has its row and reads
    `category_order` itself."""
    ids = {i for (i,) in db.session.query(OutputLoginCategory.login_id).distinct()}
    return ids | {i for (i,) in db.session.query(OutputLoginItem.login_id).distinct()}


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


def _name_holder(item):
    """The row that carries the name everyone is sent for an item: the item itself, or for a
    thing put in a category of the owner's own the channel's listing there. Raises Refused for a
    collection, which is not one channel."""
    if item.item_kind == OUTPUT_ITEM_ENTRY:
        from .output_listings import name_holder
        return name_holder(item.item_id)
    return item


def _real_name(item) -> str:
    """The name ChannelBin itself uses for a channel's or group's item. Raises Refused for an
    item that cannot be renamed, or whose row is gone."""
    from . import output_feed as of
    from .database import ChannelGroup
    if item.item_kind == OUTPUT_ITEM_LEAGUE:
        raise Refused('A league\'s numbered sports channels keep the names ChannelBin gives them.')
    if item.item_kind == OUTPUT_ITEM_DYNAMIC:
        raise Refused('The channels of a category built on a channel collection keep their own names.')
    if item.item_kind == OUTPUT_ITEM_ENTRY:
        from .output_listings import real_name
        return real_name(_name_holder(item))
    if item.item_kind != OUTPUT_ITEM_FEED:
        raise ValueError(f'unknown output item kind {item.item_kind!r}')
    kind, row_id = of.decode_feed_id(item.item_id)
    if not renamable(kind):
        raise Refused('ChannelBin names its own channels, so this one keeps its name.')
    # A plain channel's item names its provider channel, shown as its guide row.
    row = of.guide_row_of(row_id) if kind == of.KIND_CHANNEL else db.session.get(ChannelGroup, row_id)
    if row is None:
        raise Refused('That channel is not in the TV Guide any more.', 404)
    return row.name


#: A login's change to an item or category that refers to a login that was deleted meanwhile.
_NO_LOGIN = 'That login no longer exists.'


def _check_login(login_id) -> None:
    """Raises Refused when `login_id` names no login. Inside the caller's retried unit."""
    if db.session.get(OutputFeedLogin, login_id) is None:
        raise Refused(_NO_LOGIN, 404)


def _own_item_row(arr: Arrangement, item_id: int):
    own = arr.own_items.get(item_id)
    if own is None:
        own = OutputLoginItem(login_id=arr.login_id, item_id=item_id)
        db.session.add(own)
        arr.own_items[item_id] = own
    return own


def _own_cat_row(arr: Arrangement, cat_id: int):
    own = arr.own_cats.get(cat_id)
    if own is None:
        own = OutputLoginCategory(login_id=arr.login_id, category_id=cat_id)
        db.session.add(own)
        arr.own_cats[cat_id] = own
    return own


def _drop_empty(arr: Arrangement) -> None:
    """Delete the login's rows whose every field is NULL (16.3): no row means "follows
    everyone's"."""
    for key, own in list(arr.own_items.items()):
        if own.name is None and own.category_id is None:
            if own.id is not None:
                db.session.delete(own)
            else:
                db.session.expunge(own)
            del arr.own_items[key]
    for key, own in list(arr.own_cats.items()):
        if own.name is None and own.item_order is None:
            if own.id is not None:
                db.session.delete(own)
            else:
                db.session.expunge(own)
            del arr.own_cats[key]
    arr.changed()


def rename_item(item_id: int, name, login_id=None) -> dict:
    """Give a channel's or group's item the name an IPTV player is sent, or clear it with None
    so the player gets the real name again. A name equal to the real one stores nothing. With
    `login_id` the name is that login's alone, and None (or everyone's name) puts it back to
    everyone's (16.6). Its own commit; the route's after-request hook drops the kept answers.
    Raises Refused."""
    name = _clean(name)

    @retry_on_locked()
    def _rename_and_commit():
        item = db.session.get(OutputItem, item_id)
        if item is None:
            raise Refused('That channel has no place on the IPTV output any more.', 404)
        real = _real_name(item)
        holder = _name_holder(item)
        if login_id is None:
            holder.name = None if name is None or name == real else name
            db.session.commit()
            return {'name': holder.name or real, 'real': real, 'renamed': holder.name is not None}
        _check_login(login_id)
        arr = Arrangement(login_id)
        everyone = holder.name or real
        _own_item_row(arr, item.id).name = None if name is None or name == everyone else name
        _drop_empty(arr)
        db.session.commit()
        own = arr.own_item_name(item)
        return {'name': own or everyone, 'real': real, 'everyone': everyone, 'renamed': own is not None}

    return _rename_and_commit()


def category_name_taken(name: str, cats, except_id=None, login_names=()):
    """The category other than `except_id` that a player could not tell apart from one called
    `name` (16.7): one sent under that name, or arriving under it, or one a login's own name in
    `login_names` ((category id, name) pairs) calls that. None when there is none."""
    key = source_key(name)
    by_id = {c.id: c for c in cats}
    for cat in cats:
        if cat.id == except_id:
            continue
        if source_key(category_name(cat)) == key or (cat.source_key is not None and cat.source_key == key):
            return cat
    for cat_id, own in login_names:
        if cat_id != except_id and own and source_key(own) == key and cat_id in by_id:
            return by_id[cat_id]
    return None


def _taken_text(other, arr=None) -> str:
    shown = arr.cat_name(other) if arr is not None else category_name(other)
    return (f'Another category is already called "{shown}", or arrives with that name, so an IPTV '
            'player could not tell the two apart.')


def _check_everyone_name(name: str, cats, except_id=None) -> None:
    """Raises Refused when a category name typed for everyone could be told apart from another
    category by no player: by everyone's names and the names they arrive with, then by every
    login's own names (16.7)."""
    other = category_name_taken(name, cats, except_id=except_id)
    if other is not None:
        raise Refused(_taken_text(other), 409)
    theirs = [(r.category_id, r.name) for r in
              OutputLoginCategory.query.filter(OutputLoginCategory.name.isnot(None))]
    if any(cid != except_id and source_key(own) == source_key(name) for cid, own in theirs):
        raise Refused(f'A login has its own name "{name}" for another category, so its IPTV player '
                      'could not tell the two apart.', 409)


def rename_category(category_id: int, name, login_id=None) -> dict:
    """Give a category the name an IPTV player is sent, or clear it with None so it is sent
    under the name it arrives with. A name another category has, or arrives with, is refused,
    after the same normalizing as a category's identity; one typed for everyone is also checked
    against every login's own names, and one typed for a login against that login's own. A
    category the owner made, or one nobody sends any more, has no name to go back to, so it cannot be cleared for everyone; for
    a login None goes back to everyone's name (16.6, 16.7). Its own commit. Raises Refused."""
    name = _clean(name)

    @retry_on_locked()
    def _rename_and_commit():
        cats = OutputCategory.query.all()
        cat = next((c for c in cats if c.id == category_id), None)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        kept = nobody_sends(cat)
        if cat.origin in (OUTPUT_CATEGORY_MADE, OUTPUT_CATEGORY_DYNAMIC) or kept:
            if name is None and login_id is None:
                raise Refused('A category of your own needs a name.' if kept else 'A category you made needs a name.')
        elif cat.origin != OUTPUT_CATEGORY_ARRIVED:
            raise ValueError(f'unknown output category origin {cat.origin!r}')
        if login_id is not None:
            _check_login(login_id)
            arr = Arrangement(login_id)
            if name is not None:
                mine = [(cid, own.name) for cid, own in arr.own_cats.items()]
                other = category_name_taken(name, cats, except_id=cat.id, login_names=mine)
                if other is not None:
                    raise Refused(_taken_text(other, arr), 409)
            everyone = category_name(cat)
            _own_cat_row(arr, cat.id).name = None if name is None or name == everyone else name
            _drop_empty(arr)
            db.session.commit()
            own = arr.own_cat_name(cat.id)
            return {'name': own or everyone, 'source': cat.source_name or '', 'everyone': everyone,
                    'renamed': own is not None}
        if name is not None:
            _check_everyone_name(name, cats, except_id=cat.id)
        # On one nobody sends, the arriving name typed back is still the owner's own name.
        cat.name = None if name is None or (name == cat.source_name and not kept) else name
        cat.changed_at = datetime.utcnow()
        if cat.origin == OUTPUT_CATEGORY_DYNAMIC:
            # A name typed here is the category's own from now on: it stops following its
            # channel collection's (DESIGN-collections.md D12). The check is the collection's
            # and keeps the collection's name.
            from .dynamic_categories import renamed
            renamed(cat.id)
        db.session.commit()
        return {'name': category_name(cat), 'source': cat.source_name or '',
                'renamed': cat.name is not None and cat.origin == OUTPUT_CATEGORY_ARRIVED and not kept}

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
        placed = rows_by_id[row_id]
        if placed.position != n:
            placed.position = n


def _sorted_categories() -> list:
    return sorted(OutputCategory.query.all(), key=lambda c: (c.position, c.id))


def move_category(category_id: int, place: str, after=None, login_id=None) -> dict:
    """Put a category first, last, or right after another in the list everyone gets. When the
    categories are sorted, the move starts from the sorted order and switches them to Manual
    (16.10), and the answer says so (`manual`). With `login_id` the order is that login's alone:
    its whole list is stored, or nothing when the move leaves it exactly as everyone's (16.6),
    and everyone's sort is left alone. Its own commit. Raises Refused."""
    @retry_on_locked()
    def _move_and_commit():
        if login_id is not None:
            _check_login(login_id)
            arr = Arrangement(login_id)
            cat = arr.cats.get(category_id)
            if cat is None:
                raise Refused('That category is not on the IPTV output any more.', 404)
            order = _placed(arr.cat_ids(), cat.id, place, after)
            arr.login.category_order = None if order == arr.everyone_cat_ids() else json.dumps(order)
            db.session.commit()
            return {'name': arr.cat_name(cat), 'own': arr.login.category_order is not None}
        arr = Arrangement()
        cat = arr.cats.get(category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        was_sorted = arr.cat_sort[0] != OUTPUT_SORT_MANUAL
        _renumber(arr.cats, _placed(arr.everyone_cat_ids(), cat.id, place, after))
        if was_sorted:
            _store_category_sort(OUTPUT_SORT_MANUAL, 1)
        db.session.commit()
        return {'name': category_name(cat), 'manual': was_sorted}

    return _move_and_commit()


def move_item(item_id: int, category_id: int, place: str, after=None, login_id=None) -> dict:
    """Put an item in a category, first, last or right after another item there: another
    category than the one it is in, or the same one to change its place. Its home, the category
    it arrived in, is kept, so it can be put back. Its own commit. Raises Refused.

    In a sorted category (16.10) a move inside it starts from the sorted order and switches the
    category to Manual, and the answer says so (`manual`); one moved in from elsewhere goes where
    the sort puts it (`sorted`), whatever `place` says. Both categories' "Date changed" moves
    when the item changes category.

    With `login_id` it is that login's alone (16.6): the item's category for the login (nothing
    when it is everyone's), and the destination's whole order for the login (nothing when it
    comes out as everyone's). Nothing is stored for the category it left: its list is everyone's
    without an item that is not there.

    Into a category built on a channel collection nothing is moved: a channel or a channel
    group is added to that collection by hand and stays where it arrived as well
    (dynamic_categories.add_item(), dev/changelog/2262), and the answer says so (`added`).

    A thing in a category of the owner's own moves only to another of theirs, for everyone, and
    its channels keep their feed ids (output_listings.move_entry())."""
    from .dynamic_categories import add_item
    added = add_item(item_id, category_id, login_id)
    if added is not None:
        return added

    @retry_on_locked()
    def _move_and_commit():
        item = db.session.get(OutputItem, item_id)
        if item is None:
            raise Refused('That channel has no place on the IPTV output any more.', 404)
        dest = db.session.get(OutputCategory, category_id)
        if dest is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        # Nothing is moved out of a category built on a channel collection, for everyone or
        # for a login: a channel moved by hand would be a second answer to "is this in it"
        # (17.3). Into one is add_item()'s, above.
        if item.item_kind == OUTPUT_ITEM_DYNAMIC:
            raise Refused('This category\'s channels come from a channel collection, so they are not '
                          'moved by hand. Leave a channel out on the collection\'s page, or turn it '
                          'off for players here.')
        if dest.origin == OUTPUT_CATEGORY_DYNAMIC:
            raise Refused(_CHANGED, 409)
        if dest.id != item.category_id:
            from .output_listings import move_entry, refuse_twice
            if item.item_kind == OUTPUT_ITEM_ENTRY:
                if login_id is not None:
                    raise Refused('What is in a category you made is the same for every login. Pick '
                                  'Everyone in Arranging for to move it.')
                move_entry(item.item_id, dest)
                item.home_category_id = dest.id
            elif item.item_kind == OUTPUT_ITEM_FEED:
                refuse_twice(dest.id, item.item_id)
        if login_id is not None:
            done = _move_item_for_login(item, dest, place, after, login_id)
            db.session.commit()
            return done
        arr = Arrangement()
        item = arr.items[item.id]
        dest = arr.cats[dest.id]
        left = item.category_id
        sort = arr.sorted_by(dest.id)
        manual = False
        if sort is not None and left != dest.id:
            # It goes where the sort puts it; its position only matters once the category is
            # switched to Manual, and then the sorted order is stored first.
            item.position = max((i.position for i in arr.items.values() if i.category_id == dest.id),
                                default=-1) + 1
        else:
            order = arr.everyone_in(dest.id)
            by_id = {iid: arr.items[iid] for iid in order}
            by_id[item.id] = item
            _renumber(by_id, _placed(order, item.id, place, after))
            if sort is not None:
                dest.item_sort, dest.item_sort_dir, manual = OUTPUT_SORT_MANUAL, 1, True
        if left != dest.id:
            now = datetime.utcnow()
            dest.changed_at = now
            if left in arr.cats:
                arr.cats[left].changed_at = now
        item.category_id = dest.id
        db.session.commit()
        return {'category': category_name(dest), 'home': item.category_id == item.home_category_id,
                'manual': manual, 'sorted': sort is not None and not manual}

    try:
        return _move_and_commit()
    except Refused:
        # Refused can come after move_entry() has moved its rows: a later commit on this session
        # must not save half a move.
        db.session.rollback()
        raise


def _move_item_for_login(item, dest, place: str, after, login_id: int) -> dict:
    """move_item()'s login half, inside its retried unit, which commits."""
    _check_login(login_id)
    arr = Arrangement(login_id)
    item = arr.items[item.id]
    left = arr.cat_of(item)
    # order_in(dest) holds the item when the login has it there already, and _placed() takes
    # it out before putting it back.
    order = _placed(arr.order_in(dest.id), item.id, place, after)
    _own_item_row(arr, item.id).category_id = None if dest.id == item.category_id else dest.id
    arr.changed()
    present = arr.present_in(dest.id)
    full = merge_order(order, present)
    _own_cat_row(arr, dest.id).item_order = None if full == present else json.dumps(full)
    # The category it left: its stored order is not rewritten, but when taking the item out
    # leaves it exactly as everyone's, this write is what makes it so, and nothing stays stored.
    if left != dest.id and arr.stored_order_in(left) is not None:
        if arr.order_in(left) == arr.present_in(left):
            arr.own_cats[left].item_order = None
    _drop_empty(arr)
    return {'category': arr.cat_name(dest), 'own': arr.moved_for_login(item)}


def make_category(name, place: str = PLACE_BOTTOM, after=None, origin: str = OUTPUT_CATEGORY_MADE,
                  also=None) -> dict:
    """Make a category of the owner's own, at `place` in the list. It holds only what is moved
    into it, and a player is sent it once something in it is on the output (16.2). Its name is
    checked as a rename is. Its own commit. Raises Refused.

    With `origin` OUTPUT_CATEGORY_DYNAMIC it is one built on a channel collection (17.3,
    DESIGN-collections.md 6): it has no sort for an order made by hand, and its one `dynamic`
    item is made with it, since reconcile() makes items only from rows the catalog lists and an
    empty category lists none. `also(category)` adds the caller's own rows to the same unit
    (dynamic_categories.put_on_output(), output_listings.make_with())."""
    name = _clean(name)
    if name is None:
        raise Refused('Type a name.')
    if origin not in (OUTPUT_CATEGORY_MADE, OUTPUT_CATEGORY_DYNAMIC):
        raise ValueError(f'a category cannot be made with origin {origin!r}')
    dynamic = origin == OUTPUT_CATEGORY_DYNAMIC

    @retry_on_locked()
    def _make_and_commit():
        cats = _sorted_categories()
        _check_everyone_name(name, cats)
        now = datetime.utcnow()
        cat = OutputCategory(origin=origin, name=name, position=len(cats), created_at=now,
                             changed_at=now, item_sort=None if dynamic else OUTPUT_SORT_MANUAL)
        db.session.add(cat)
        db.session.flush()
        if dynamic:
            db.session.add(OutputItem(item_kind=OUTPUT_ITEM_DYNAMIC, item_id=cat.id, category_id=cat.id,
                                      home_category_id=cat.id, position=0, created_at=now))
        if also is not None:
            also(cat)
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


def _forget_category_for_logins(cat_id: int) -> int:
    """A category is going: delete every login's own name and order for it, and send every item
    a login had moved into it back to everyone's category for it (16.6). A login's category
    order that names it needs no write: merge_order() skips an id that is gone, and the id is
    never reused. Mutates without committing. How many items went back."""
    OutputLoginCategory.query.filter(OutputLoginCategory.category_id == cat_id).delete(synchronize_session=False)
    moved = OutputLoginItem.query.filter(OutputLoginItem.category_id == cat_id).all()
    for own in moved:
        own.category_id = None
        if own.name is None:
            db.session.delete(own)
    return len(moved)


def _forget_items_for_logins(item_ids) -> None:
    """Items are going: delete every login's own rows for them. Mutates without committing. An
    order list that names one needs no write (merge_order() skips it; ids are never reused)."""
    ids = sorted(set(item_ids))
    if ids:
        OutputLoginItem.query.filter(OutputLoginItem.item_id.in_(ids)).delete(synchronize_session=False)


def forget_login(login_id: int) -> None:
    """Delete everything a login had of its own, inside the unit that deletes the login (16.6).
    Its category order goes with its row. Mutates without committing."""
    OutputLoginCategory.query.filter(OutputLoginCategory.login_id == login_id).delete(synchronize_session=False)
    OutputLoginItem.query.filter(OutputLoginItem.login_id == login_id).delete(synchronize_session=False)


#: What put_back() takes back for a login: one difference each, or all of them (16.6).
BACK_ITEM_NAME = 'item-name'
BACK_ITEM_CATEGORY = 'item-category'
BACK_CATEGORY_NAME = 'category-name'
BACK_CATEGORY_ORDER = 'category-order'      # the order inside one category
BACK_CATEGORIES = 'categories'              # the order of the categories
BACK_ALL = 'all'
BACKS = (BACK_ITEM_NAME, BACK_ITEM_CATEGORY, BACK_CATEGORY_NAME, BACK_CATEGORY_ORDER,
         BACK_CATEGORIES, BACK_ALL)


def put_back(login_id: int, what: str, target_id=None) -> dict:
    """Take one of a login's differences back to everyone's: an item's name or category, a
    category's name or the order inside it (`target_id` names the item or category), the order
    of the categories, or with BACK_ALL everything. Putting back something already everyone's
    changes nothing. Its own commit. Raises Refused."""
    if what not in BACKS:
        raise Refused(f'Say what to put back: one of {", ".join(BACKS)}.')

    @retry_on_locked()
    def _back_and_commit():
        _check_login(login_id)
        arr = Arrangement(login_id)
        if what == BACK_ALL:
            arr.login.category_order = None
            forget_login(login_id)
            db.session.commit()
            return {'login': arr.login.name or arr.login.username}
        if what == BACK_CATEGORIES:
            arr.login.category_order = None
        elif what in (BACK_ITEM_NAME, BACK_ITEM_CATEGORY):
            diff = arr.own_items.get(target_id)
            if diff is not None:
                if what == BACK_ITEM_NAME:
                    diff.name = None
                else:
                    diff.category_id = None
        elif what in (BACK_CATEGORY_NAME, BACK_CATEGORY_ORDER):
            diff = arr.own_cats.get(target_id)
            if diff is not None:
                if what == BACK_CATEGORY_NAME:
                    diff.name = None
                else:
                    diff.item_order = None
        else:
            raise ValueError(f'unknown put-back {what!r}')
        _drop_empty(arr)
        db.session.commit()
        return {'login': arr.login.name or arr.login.username}

    return _back_and_commit()


def delete_category(category_id: int, to=TO_HOME) -> dict:
    """Delete a category of the owner's. What is in it goes to the end of `to`, a category id,
    or with TO_HOME each item back to the category it arrived in; an item whose home is this
    one, or is gone, goes to the built-in Uncategorized category. What a person put in it is only
    listed there, so that goes with it and stays everywhere else it is (`listed`, how many
    channels). An arrived category can be
    deleted once nobody sends its name (nobody_sends()); until then it would come straight
    back. Deleting a category built on a channel collection
    takes the collection off the output and keeps the collection, its channels and its health
    check (DESIGN-collections.md 6). Its own commit. Raises Refused."""
    @retry_on_locked()
    def _delete_and_commit():
        placer = _Placer(datetime.utcnow())
        cats = {c.id: c for c in OutputCategory.query.all()}
        cat = cats.get(category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        if cat.origin == OUTPUT_CATEGORY_ARRIVED and not nobody_sends(cat):
            raise Refused('Your IPTV provider or a league still sends this category, so it would come '
                          'straight back. Hide it instead.')
        if cat.origin == OUTPUT_CATEGORY_DYNAMIC:
            # Everything the category's create path made goes with it (17.12): its item, its
            # settings, its channels' places in the logins' lists and every login's own rows
            # for it. The channels themselves are the collection's and stay.
            from .dynamic_categories import forget_category as forget_dynamic
            sent, collection_id = forget_dynamic(cat.id)
            own = [i for i in placer.items.values() if i.category_id == cat.id]
            _forget_items_for_logins(i.id for i in own)
            for item in own:
                db.session.delete(item)
            logins_moved = _forget_category_for_logins(cat.id)
            db.session.delete(cat)
            db.session.commit()
            return {'moved': 0, 'logins_moved': logins_moved, 'channels': sent}, collection_id
        if cat.origin not in (OUTPUT_CATEGORY_MADE, OUTPUT_CATEGORY_ARRIVED):
            raise ValueError(f'unknown output category origin {cat.origin!r}')
        target = None
        if to != TO_HOME:
            target = cats.get(to)
            if target is None or target.id == cat.id or target.origin == OUTPUT_CATEGORY_DYNAMIC:
                raise Refused(_CHANGED, 409)
        from .output_listings import forget_category as forget_listings
        listed = forget_listings(cat.id)
        put_in = [i for i in placer.items.values() if i.item_kind == OUTPUT_ITEM_ENTRY and i.category_id == cat.id]
        _forget_items_for_logins(i.id for i in put_in)
        for item in put_in:
            del placer.items[(item.item_kind, item.item_id)]
            db.session.delete(item)
        items = list(placer.items.values())
        held = sorted((i for i in items if i.category_id == cat.id), key=lambda i: (i.position, i.id))
        for item in held:
            dest = target or cats.get(item.home_category_id)
            if dest is None or dest.id == cat.id:
                dest = placer.category(_arrived_as(''), SENDER_PROVIDER)
            dest.changed_at = placer.now
            item.category_id = dest.id
            item.position = placer.item_end.get(dest.id, 0)
            placer.item_end[dest.id] = item.position + 1
        _rehome(cat.id, items)
        logins_moved = _forget_category_for_logins(cat.id)
        db.session.delete(cat)
        db.session.commit()
        return {'moved': len(held), 'logins_moved': logins_moved, 'listed': listed}, None

    done, collection_id = _delete_and_commit()
    if collection_id is not None:
        # Off the output there is no bar: a channel it held under one is in again, which only
        # the collection's refresh writes.
        from .channel_collections import of_collection, refresh_now
        done['refresh'] = refresh_now(of_collection(collection_id), 'taken off the IPTV output')
    return done


def nobody_sends(cat) -> bool:
    """Whether `cat` arrived once and no provider and no league has its name any more (16.2):
    it is the owner's from then on, like one they made. The exact name and the leagues are
    asked first, so the whole list of names is read only when both miss."""
    from .database import Channel, SportsLeague
    if cat.origin != OUTPUT_CATEGORY_ARRIVED or cat.builtin is not None:
        return False
    if db.session.query(Channel.id).filter(Channel.category_name == cat.source_name).first() is not None:
        return False
    if any(source_key(n) == cat.source_key for (n,) in db.session.query(SportsLeague.name)):
        return False
    return cat.source_key not in sent_names_now()[0]


def _drop_empty_leftovers(items, now: datetime) -> int:
    """Delete every category nobody sends (nobody_sends()) with nothing in it for everyone or
    for any login, once nothing has arrived in it for LEFTOVER_KEEP, and say how many. One the
    owner renamed or hid, or a login has its own name or order for, is kept: that is an answer
    somebody gave. If the name arrives again later it is a new row with a new id. No commit."""
    used = {i.category_id for i in items}
    used |= {cid for (cid,) in db.session.query(OutputLoginItem.category_id).distinct()}
    used |= {cid for (cid,) in db.session.query(OutputLoginCategory.category_id).distinct()}
    dropped = 0
    for cat in OutputCategory.query.filter_by(origin=OUTPUT_CATEGORY_ARRIVED, builtin=None, name=None,
                                              hidden=False).all():
        if cat.id in used or (cat.last_sent_at or cat.created_at) > now - LEFTOVER_KEEP:
            continue
        if not nobody_sends(cat):
            continue
        from .output_listings import forget_category as forget_listings
        forget_listings(cat.id)     # what left it earlier; one with anything put in it is in `used`
        _rehome(cat.id, items)
        _forget_category_for_logins(cat.id)
        db.session.delete(cat)
        dropped += 1
    return dropped


# ── Sorts and hiding (16.10) ───────────────────────────────────────────────────────────────

def _store_category_sort(sort: str, direction: int) -> None:
    """Write how the categories are ordered for everyone. Mutates without committing."""
    state = db.session.get(OutputArrangementState, 1)
    if state is None:
        state = OutputArrangementState(id=1)
        db.session.add(state)
    state.category_sort = sort
    state.category_sort_dir = -1 if direction < 0 else 1


def _direction(direction) -> int:
    if direction not in (1, -1):
        raise Refused('Say which way: 1 or -1.')
    return direction


def set_category_sort(sort: str, direction: int = 1) -> dict:
    """Order the categories for everyone by `sort` (OUTPUT_CATEGORY_SORTS), `direction` 1 or -1.
    Picking Manual stores the order shown right now as the positions, so the list does not jump:
    the order made by hand before a sort was picked is not kept (the page asks before leaving
    Manual). A login's own order of the categories is left alone (16.6). Its own commit. Raises
    Refused."""
    if sort not in OUTPUT_CATEGORY_SORTS:
        raise Refused(f'Say how to sort the categories: one of {", ".join(OUTPUT_CATEGORY_SORTS)}.')
    direction = 1 if sort == OUTPUT_SORT_MANUAL else _direction(direction)

    @retry_on_locked()
    def _sort_and_commit():
        arr = Arrangement()
        if sort == OUTPUT_SORT_MANUAL:
            _renumber(arr.cats, arr.everyone_cat_ids())
        _store_category_sort(sort, direction)
        db.session.commit()
        return {'sort': sort, 'dir': direction}

    return _sort_and_commit()


def item_sorts_of(cat) -> tuple:
    """The sorts a category's channels can have (16.10): a provider's category, and
    Uncategorized, have every one; one the owner made has all but the provider's order; a
    league's and ChannelBin's own have none, which `item_sort` NULL records. A dynamic
    category has none here either: its channels are ordered by its own sort
    (dynamic_categories.set_sort()), never by positions (17.3)."""
    if cat.origin == OUTPUT_CATEGORY_MADE:
        return tuple(k for k in OUTPUT_ITEM_SORTS if k != OUTPUT_SORT_PROVIDER)
    if cat.origin == OUTPUT_CATEGORY_DYNAMIC:
        return ()
    if cat.origin != OUTPUT_CATEGORY_ARRIVED:
        raise ValueError(f'unknown output category origin {cat.origin!r}')
    return OUTPUT_ITEM_SORTS if cat.item_sort is not None else ()


def set_item_sort(category_id: int, sort: str, direction: int = 1) -> dict:
    """Order a category's channels for everyone by `sort`, from the ones item_sorts_of() offers
    it. Manual stores the order shown right now as the positions, as set_category_sort() does.
    In provider's order has no direction. Its own commit. Raises Refused."""
    @retry_on_locked()
    def _sort_and_commit():
        arr = Arrangement()
        cat = arr.cats.get(category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        offered = item_sorts_of(cat)
        if not offered:
            raise Refused("This category's channels keep the order ChannelBin gives them, or the one "
                          "you give them with the arrows.")
        if sort not in offered:
            raise Refused(f'Say how to sort its channels: one of {", ".join(offered)}.')
        way = 1 if sort in (OUTPUT_SORT_MANUAL, OUTPUT_SORT_PROVIDER) else _direction(direction)
        if sort == OUTPUT_SORT_MANUAL:
            order = arr.everyone_in(cat.id)
            _renumber({iid: arr.items[iid] for iid in order}, order)
        cat.item_sort, cat.item_sort_dir = sort, way
        db.session.commit()
        return {'name': category_name(cat), 'sort': sort, 'dir': way}

    return _sort_and_commit()


def set_hidden(category_id: int, hidden: bool) -> dict:
    """Hide a category from every IPTV player, or show it again (16.10). Its channels' own
    switches are not touched, so showing it sends exactly what it sent before. Ending the plays
    of its channels is the caller's, after this commit. Its own commit. Raises Refused."""
    @retry_on_locked()
    def _hide_and_commit():
        cat = db.session.get(OutputCategory, category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        moved = bool(cat.hidden) != hidden
        cat.hidden = hidden  # hidden-cache-write-ok: OutputCategory.hidden, the owner's switch, not Channel's cache
        db.session.commit()
        return {'name': category_name(cat), 'hidden': hidden, 'moved': moved}

    return _hide_and_commit()


#: How many hours before an event ChannelBin TV shows a channel it hides, until a person says
#: otherwise, and the most they can say: events are not known further ahead (channel_events.HORIZON).
TV_HOURS_BEFORE = 2
TV_HOURS_MAX = 48
#: Whether ChannelBin TV sorts a league's own category by event start until a person says otherwise.
TV_SORTS = OutputCategory.tv_sort_events.default.arg
#: The same for naming a row after its game, and for one row per game.
TV_NAMES = OutputCategory.tv_name_games.default.arg
TV_ONE_ROW = OutputCategory.tv_one_row.default.arg


def tv_hides_by_itself(cat) -> bool:
    """Whether ChannelBin TV hides a category's channels with nothing on while nobody has chosen:
    its name, or the one it arrives with, reads as pay-per-view or events."""
    return is_event_category(category_name(cat)) or is_event_category(cat.source_name)


def tv_hides(cat) -> bool:
    return bool(cat.tv_hide_quiet) if cat.tv_hide_quiet is not None else tv_hides_by_itself(cat)


def tv_hours(cat) -> int:
    return cat.tv_hours_before if cat.tv_hours_before is not None else TV_HOURS_BEFORE


def tv_hiding() -> dict:
    """{category id: hours before an event} of the categories whose channels with nothing on
    ChannelBin TV hides. One query."""
    return {cat.id: tv_hours(cat) for cat in OutputCategory.query.all() if tv_hides(cat)}


def tv_sortable() -> set:
    """The categories ChannelBin TV can sort by event start and name rows after games in: the ones ChannelBin makes for a
    league's sports channels, numbered or a team's. Those channels arrive in it, and it was made for
    them, which `item_sort` NULL records (item_sorts_of()): a provider's category of the league's
    name, one the owner made and one they moved a sports channel into are not among them. One query."""
    from . import output_feed as of
    return {cid for (cid,) in db.session.query(OutputCategory.id)
            .join(OutputItem, OutputItem.home_category_id == OutputCategory.id)
            .filter(OutputCategory.origin == OUTPUT_CATEGORY_ARRIVED, OutputCategory.item_sort.is_(None), or_(
                OutputItem.item_kind == OUTPUT_ITEM_LEAGUE,
                (OutputItem.item_kind == OUTPUT_ITEM_FEED) & (OutputItem.item_id >= of.SPORTS_FEED_BASE)
                & (OutputItem.item_id < of.UP_NEXT_FEED_BASE))).distinct()}


def tv_sorting() -> set:
    """The categories ChannelBin TV does sort by event start. Two queries at most."""
    on = {cid for (cid,) in db.session.query(OutputCategory.id).filter(OutputCategory.tv_sort_events.is_(True))}
    return on & tv_sortable() if on else on


def tv_games() -> dict:
    """{category id: {'hours_before', 'name', 'one_row'}} of the categories where ChannelBin TV names
    a sports channel's row after its game, shows one row per game, or both. `hours_before` is how
    early a game counts, the hours a hidden channel comes up by. Two queries at most."""
    on = OutputCategory.query.filter(or_(OutputCategory.tv_name_games.is_(True), OutputCategory.tv_one_row.is_(True))).all()
    can = tv_sortable() if on else set()
    return {cat.id: {'hours_before': tv_hours(cat), 'name': bool(cat.tv_name_games), 'one_row': bool(cat.tv_one_row)}
            for cat in on if cat.id in can}


def set_tv(category_id: int, hide: bool = None, hours: int = None, sort: bool = None, name_games: bool = None,
           one_row: bool = None) -> dict:
    """What ChannelBin TV does with a category, for every login: whether it hides the channels with
    nothing on, how early one comes up, and in tv_sortable() alone whether it sorts by event start,
    names a row after its game and shows one row per game.
    None leaves that one as it is. No other IPTV player changes. Its own commit. Raises Refused."""
    if hours is not None and not 0 <= hours <= TV_HOURS_MAX:
        raise Refused(f'The hours before an event must be from 0 to {TV_HOURS_MAX}. '
                      f'ChannelBin looks {TV_HOURS_MAX} hours ahead for events.', 400)

    @retry_on_locked()
    def _set_and_commit():
        cat = db.session.get(OutputCategory, category_id)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        if (sort, name_games, one_row) != (None, None, None) and category_id not in tv_sortable():
            raise Refused("Only a league's own category, the one ChannelBin makes for its sports channels, "
                          'can be sorted by event start or show its games as rows.')
        if sort is not None:
            cat.tv_sort_events = sort
        if name_games is not None:
            cat.tv_name_games = name_games
        if one_row is not None:
            cat.tv_one_row = one_row
        if hide is not None:
            cat.tv_hide_quiet = hide
        if hours is not None:
            cat.tv_hours_before = hours
        db.session.commit()
        games = tv_games().get(cat.id, {})
        return {'name': category_name(cat), 'hide': tv_hides(cat), 'hours': tv_hours(cat),
                'sort': cat.id in tv_sorting(), 'name_games': games.get('name', False),
                'one_row': games.get('one_row', False)}

    return _set_and_commit()


def hidden_category_of(feed_id: int, login_id=None) -> str:
    """The name of the hidden category a feed row sits in for `login_id` (everyone's for None),
    '' when it is in none: what a tune-in to it is refused for (16.10). A login that has the row
    in another category of its own is not refused. Four small queries at most."""
    from . import output_feed as of
    from .database import SportsFeedChannel
    keys = [(OUTPUT_ITEM_FEED, of.lineup_key(feed_id))]
    kind, row_id = of.decode_feed_id(feed_id)
    if kind in of.LISTED_KINDS:
        # What is in a category of the owner's own is the same for every login, so its category is
        # the listing's, whether or not it is still in it.
        from .database import OutputListing
        listing = db.session.get(OutputListing, row_id)
        cat = db.session.get(OutputCategory, listing.category_id) if listing is not None else None
        return category_name(cat) if cat is not None and cat.hidden else ''
    if kind in of.DYNAMIC_KINDS:
        from .dynamic_categories import category_id_of, output_member
        member = output_member(row_id)
        if member is None:
            return ''
        keys = [(OUTPUT_ITEM_DYNAMIC, category_id_of(member))]
    if kind == of.KIND_SPORTS:
        sports = db.session.get(SportsFeedChannel, row_id)
        if sports is not None and not sports.team_tsdb_id:
            keys = [(OUTPUT_ITEM_LEAGUE, sports.league_id)]
    item = OutputItem.query.filter_by(item_kind=keys[0][0], item_id=keys[0][1]).first()
    if item is None:
        # Not recorded yet: a bug path arrange() already names; it is asked about no category.
        return ''
    cat = None
    if login_id is not None:
        own = OutputLoginItem.query.filter_by(login_id=login_id, item_id=item.id).first()
        if own is not None and own.category_id is not None:
            # A login row naming a category that is gone follows everyone's (Arrangement.own_cat_of).
            cat = db.session.get(OutputCategory, own.category_id)
    if cat is None:
        cat = db.session.get(OutputCategory, item.category_id)
    if cat is None or not cat.hidden:
        return ''
    return category_name(cat)


def sent_names_now() -> tuple:
    """(provider keys, league keys): the source keys of every category name a provider's channel
    list has right now, whether or not the channel is in the guide, and of every league's name.
    An arrived category whose key is in neither is the owner's now (nobody_sends(), 16.2). Two queries; the first
    reads ix_channels_category_name."""
    from .database import Channel, SportsLeague
    provider = {source_key(n) for (n,) in db.session.query(Channel.category_name).distinct() if n}
    leagues = {source_key(n) for (n,) in db.session.query(SportsLeague.name) if n}
    return provider, leagues


# ── What the output could list ─────────────────────────────────────────────────────────────

def _arrived_as(category_name_) -> str:
    from .output_feed import UNCATEGORIZED
    return (category_name_ or '').strip() or UNCATEGORIZED


#: Who sends the category a new item arrives in (_arrivals()), which decides whether that
#: category gets a sort for its channels when it is made (16.10).
SENDER_PROVIDER = 'provider'   # a provider's category, or Uncategorized
SENDER_LEAGUE = 'league'       # a league's own category
SENDER_CHANNELBIN = 'channelbin'


def sender_of_row(row) -> str:
    """Who sends the category a catalog FeedRow arrives in."""
    from . import output_feed as of
    if row.kind in (of.KIND_CHANNEL, of.KIND_GROUP):
        return SENDER_PROVIDER
    if row.kind == of.KIND_SPORTS:
        return SENDER_LEAGUE
    if row.kind == of.KIND_UP_NEXT:
        return SENDER_LEAGUE if row.category != of.UP_NEXT_CATEGORY else SENDER_CHANNELBIN
    if row.kind in (of.KIND_PIP, *of.DYNAMIC_KINDS, *of.LISTED_KINDS):
        return SENDER_CHANNELBIN
    raise ValueError(f'unknown feed row kind {row.kind!r}')


def _arrivals(known) -> list:
    """[(item key, the category it arrives in, who sends that category)] for every item the
    output could list, in the catalog's order. Reads identities and names only - no health, no games, no ORM objects for
    the guide's rows - so it is cheap enough to run after every write. A group's category is
    read only when it has no item in `known` (None for one that has), since nothing else needs
    it: a group with no pinned listings member arrives in its first member's category, where
    the catalog would ask which member plays now, and the answer is used once, when the group is
    placed. Eight queries, nine with a new group."""
    # duplicated from output_feed.guide_rows and _own_rows - the same rows in the same order,
    # without the health and game reads those need for a play
    from . import output_feed as of
    from . import sports_feed, sports_up_next
    from .channel_groups import guide_row_sort_key, own_guide_row_expr
    from .database import Channel, ChannelGroup, ChannelGroupMember, PipChannel
    guide = []
    own = (db.session.query(Channel.id, Channel.name, Channel.category_name, Channel.guide_sort_order,
                            Channel.provider_channel_id)
           .filter(own_guide_row_expr(), Channel.provider_channel_id.isnot(None)).all())
    for pc, ch in ((r.provider_channel_id, r) for r in own):
        guide.append((guide_row_sort_key(ch), (OUTPUT_ITEM_FEED, of.feed_id_for_channel(pc)),
                      _arrived_as(ch.category_name), SENDER_PROVIDER))
    groups = (db.session.query(ChannelGroup.id, ChannelGroup.name, ChannelGroup.guide_sort_order,
                               ChannelGroup.guide_listings_provider_channel_id)
              .filter(ChannelGroup.in_guide.is_(True)).all())
    new = {g.id for g in groups if (OUTPUT_ITEM_FEED, of.feed_id_for_group(g.id)) not in known}
    members = {}
    if new:
        for group_id, channel_id, category in (
                db.session.query(ChannelGroupMember.group_id, ChannelGroupMember.provider_channel_id,
                                 Channel.category_name)
                .join(Channel, Channel.id == ChannelGroupMember.channel_id)
                .filter(ChannelGroupMember.group_id.in_(new))
                .order_by(ChannelGroupMember.group_id, ChannelGroupMember.position)):
            members.setdefault(group_id, []).append((channel_id, category))
    for g in groups:
        name = None
        if g.id in new:
            # channel_groups.guide_listings_member(): a pin on a channel that left is ignored.
            listed = members.get(g.id, [])
            lead = next((c for i, c in listed if i == g.guide_listings_provider_channel_id),
                        listed[0][1] if listed else '')
            name = _arrived_as(lead)
        guide.append((guide_row_sort_key(g), (OUTPUT_ITEM_FEED, of.feed_id_for_group(g.id)), name,
                      SENDER_PROVIDER))
    guide.sort(key=lambda e: e[0])
    out = [(key, name, sender) for _order, key, name, sender in guide]
    by_league = {}
    for ch in sports_up_next.channels(everything=True):
        key = (OUTPUT_ITEM_FEED, of.feed_id_for_up_next(ch.number))
        if ch.everything:
            out.append((key, of.UP_NEXT_CATEGORY, SENDER_CHANNELBIN))
        else:
            by_league.setdefault(ch.league.id, (ch.league, []))[1].append((key, ch.league.name, SENDER_LEAGUE))
    for one in sports_feed.served_channels():
        key = ((OUTPUT_ITEM_FEED, of.feed_id_for_sports(one.row.id)) if one.is_team
               else (OUTPUT_ITEM_LEAGUE, one.league.id))
        by_league.setdefault(one.league.id, (one.league, []))[1].append((key, one.league.name, SENDER_LEAGUE))
    for _id, (_league, items) in sorted(by_league.items(), key=lambda kv: (kv[1][0].name.lower(), kv[0])):
        out += items
    for (pip_id,) in db.session.query(PipChannel.id).order_by(PipChannel.id):
        out.append(((OUTPUT_ITEM_FEED, of.feed_id_for_pip(pip_id)), of.UP_NEXT_CATEGORY, SENDER_CHANNELBIN))
    return out


# ── Placing ────────────────────────────────────────────────────────────────────────────────

class _Placer:
    """The stored categories and items, loaded once, and the one way a new one is added: at the
    end of the list, or of its category. `as_today` is the backfill's: a category it makes
    is recording the order its channels already have, so it starts on Manual."""

    def __init__(self, now: datetime, as_today: bool = False):
        self.now = now
        self.as_today = as_today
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

    def category(self, source_name: str, sender: str):
        """The category `source_name` names, made at the end of the list when it has no row. A
        provider's category, and Uncategorized, which holds a provider's channels that came with
        none, start sorted In provider's order, or on Manual when the order being recorded is
        the one a player already has (`as_today`); a league's and ChannelBin's own have no sort
        for their channels (16.10)."""
        key = source_key(source_name)
        cat = self.by_key.get(key)
        if cat is None:
            builtin = _builtin_of(key)
            if builtin == OUTPUT_BUILTIN_UNCATEGORIZED or (builtin is None and sender == SENDER_PROVIDER):
                item_sort = OUTPUT_SORT_MANUAL if self.as_today else OUTPUT_SORT_PROVIDER
            elif builtin is not None or sender in (SENDER_LEAGUE, SENDER_CHANNELBIN):
                item_sort = None
            else:
                raise ValueError(f'unknown category sender {sender!r}')
            cat = OutputCategory(origin=OUTPUT_CATEGORY_ARRIVED, builtin=builtin,
                                 source_key=key, source_name=source_name.strip(),
                                 position=self.cat_end, last_sent_at=self.now,
                                 created_at=self.now, changed_at=self.now, item_sort=item_sort)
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

    def item(self, key: tuple, source_name, sender: str) -> None:
        """Place `key` in the category `source_name` names, unless it has a place. For one that
        has, only stamp that category when it exists: an item's category is fixed once placed,
        so a name it arrives under now makes no row of its own (16.2). `source_name` is None
        when the caller did not read it (an existing group's)."""
        if key in self.items:
            cat = self.by_key.get(source_key(source_name)) if source_name is not None else None
            if cat is not None:
                self.stamp(cat)
            return
        cat = self.category(source_name, sender)
        self.stamp(cat)
        cat.changed_at = self.now
        position = self.item_end.get(cat.id, 0)
        item = OutputItem(item_kind=key[0], item_id=key[1], category_id=cat.id,
                          home_category_id=cat.id, position=position, created_at=self.now)
        db.session.add(item)
        self.items[key] = item
        self.item_end[cat.id] = position + 1
        self.added += 1


def _gone_items(items: dict) -> list:
    """The stored items whose channel, group, league or ChannelBin channel no longer exists. One
    query over every kind that has items. A plain channel's item names its provider channel
    and is gone when that is, or when no account's row carries it any more. The Up next channel for everything has no row of its
    own and is never gone. A dynamic category's item is gone only with its category: its key is
    the category's id, never a feed id to decode."""
    from sqlalchemy import literal, select, union_all
    from . import output_feed as of
    from .database import (Channel, ChannelGroup, OutputEntry, PipChannel, ProviderChannel, SportsFeedChannel,
                           SportsLeague, SportsUpNextChannel)
    by_table = {ProviderChannel: {}, ChannelGroup: {}, SportsFeedChannel: {}, SportsUpNextChannel: {},
                PipChannel: {}, SportsLeague: {}, OutputCategory: {}, OutputEntry: {}}
    table_of = {of.KIND_CHANNEL: ProviderChannel, of.KIND_GROUP: ChannelGroup, of.KIND_SPORTS: SportsFeedChannel,
                of.KIND_UP_NEXT: SportsUpNextChannel, of.KIND_PIP: PipChannel}
    for key, item in items.items():
        if key[0] == OUTPUT_ITEM_LEAGUE:
            by_table[SportsLeague].setdefault(key[1], []).append(item)
            continue
        if key[0] == OUTPUT_ITEM_DYNAMIC:
            by_table[OutputCategory].setdefault(key[1], []).append(item)
            continue
        if key[0] == OUTPUT_ITEM_ENTRY:
            by_table[OutputEntry].setdefault(key[1], []).append(item)
            continue
        if key[0] != OUTPUT_ITEM_FEED:
            raise ValueError(f'unknown output item kind {key[0]!r}')
        kind, row_id = of.decode_feed_id(key[1])
        if kind == of.KIND_UP_NEXT and row_id == 0:
            continue
        by_table[table_of[kind]].setdefault(row_id, []).append(item)
    asked = [(table.__tablename__, table, wanted) for table, wanted in by_table.items() if wanted]
    if not asked:
        return []
    def _present(name, table, wanted):
        found = select(literal(name).label('t'), table.id).where(table.id.in_(list(wanted)))
        if table is ProviderChannel:
            # One no channel row names has no place on the output, whatever else keeps it.
            found = found.where(select(Channel.id).where(
                Channel.provider_channel_id == ProviderChannel.id).exists())
        return found

    have = set(db.session.execute(union_all(*[_present(*one) for one in asked])).all())
    return [item for name, _table, wanted in asked for row_id, found in wanted.items()
            if (name, row_id) not in have for item in found]


def reconcile(now: datetime = None) -> int:
    """Record every item and category the output could list that has no row yet, stamp the
    categories something arrives in, and delete the items whose row is gone (16.4) and the empty
    categories nobody sends any more (_drop_empty_leftovers()). How many
    rows it wrote; usually none, and then it commits nothing. Drops the kept catalog answers
    after a commit that changed anything. Takes no admission ticket: tens of rows."""
    @retry_on_locked()
    def _reconcile_and_commit():
        placer = _Placer(now or datetime.utcnow())
        gone = _gone_items(placer.items)
        _forget_items_for_logins(item.id for item in gone)
        left = {item.category_id for item in gone}
        for item in gone:
            del placer.items[(item.item_kind, item.item_id)]
            db.session.delete(item)
        if left:
            for cat in OutputCategory.query.filter(OutputCategory.id.in_(sorted(left))):
                cat.changed_at = placer.now
        for key, source_name, sender in _arrivals(placer.items):
            placer.item(key, source_name, sender)
        from .channel_collections import sweep_gone
        from .output_listings import sweep_gone as sweep_listings
        written = placer.added + len(gone) + sweep_gone() + sweep_listings() + _drop_empty_leftovers(
            list(placer.items.values()), placer.now)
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
    order - and stamp the obligation in the same commit. Run from create_app() before the scheduler starts. Adds only what has no row, so a
    second run after a crash before the stamp changes nothing it already wrote.

    Every category it makes starts on Manual: an upgrade changes no player's channel numbers,
    which is what step 166 gives the categories of a database that crossed step 159 in an
    earlier start. One that crosses both in one start has no category when 166 runs, and
    In provider's order would re-sort each by a provider position no sync has written yet
    (dev/docs/BUGS.md 2026-12-07)."""
    from .migrations import _BF_OUTPUT_ARRANGEMENT, finish_obligation, obligation_pending
    from .output_feed import unarranged_rows
    if not obligation_pending(_BF_OUTPUT_ARRANGEMENT):
        return

    @retry_on_locked()
    def _fill_and_commit():
        placer = _Placer(datetime.utcnow(), as_today=True)
        for row in unarranged_rows(cfg):
            placer.item(item_key(row), row.category, sender_of_row(row))
        finish_obligation(_BF_OUTPUT_ARRANGEMENT)
        db.session.commit()
        return len(placer.by_key), len(placer.items)

    cats, items = _fill_and_commit()
    log.info('IPTV output: recorded today\'s order as %s in %s',
             counted(items, 'item'), counted(cats, 'category', 'categories'))


# ── Deleting ───────────────────────────────────────────────────────────────────────────────

def forget_entry_items(entry_ids) -> None:
    """Delete the places of things taken out of a category of the owner's own, with every login's
    own rows for them. Called by app/output_listings.py inside its unit; no commit."""
    ids = sorted(set(entry_ids))
    if not ids:
        return
    going = OutputItem.query.filter(OutputItem.item_kind == OUTPUT_ITEM_ENTRY, OutputItem.item_id.in_(ids))
    _forget_items_for_logins(i for (i,) in going.with_entities(OutputItem.id))
    going.delete(synchronize_session=False)


def forget_items(feed_ids=(), league_ids=()) -> None:
    """Delete the items of these feed rows and leagues, and take the feed ids out of every
    login's channel list (output_feed.forget_lineup_ids()). Called inside the unit that deletes
    the rows, by every path that deletes a channel, a group, a league or a picture-in-picture
    channel: their ids can be handed out again, and an item left behind would give the next row
    with that id this one's place. Mutates without committing; reconcile() deletes any it still
    finds as a second net."""
    from .output_feed import KIND_CHANNEL, KIND_GROUP, decode_feed_id, forget_lineup_ids, league_pick, lineup_key
    from .output_listings import forget_targets
    named = [decode_feed_id(f) for f in feed_ids]
    # And out of every category of the owner's own that lists them.
    forget_targets([i for kind, i in named if kind == KIND_CHANNEL], [i for kind, i in named if kind == KIND_GROUP])
    keys = sorted({lineup_key(f) for f in feed_ids})
    leagues = sorted(set(league_ids))
    left = set()
    for kind, ids in ((OUTPUT_ITEM_FEED, keys), (OUTPUT_ITEM_LEAGUE, leagues)):
        if not ids:
            continue
        going = OutputItem.query.filter(OutputItem.item_kind == kind, OutputItem.item_id.in_(ids))
        rows = going.with_entities(OutputItem.id, OutputItem.category_id).all()
        _forget_items_for_logins(i for i, _c in rows)
        left.update(c for _i, c in rows)
        going.delete(synchronize_session=False)
    if left:
        # A channel leaving a category moves its "Date changed" (16.10).
        OutputCategory.query.filter(OutputCategory.id.in_(sorted(left))).update(
            {OutputCategory.changed_at: datetime.utcnow()}, synchronize_session=False)
    # A league picked whole in a login's list goes too (dev/changelog/1842), for the same reason.
    picks = keys + [league_pick(i) for i in leagues]
    if picks:
        forget_lineup_ids(picks)


def stored_channel_keys() -> set:
    """The feed id of every arranged item that is a plain channel's. One query."""
    from . import output_feed as of
    return {key for (key,) in db.session.query(OutputItem.item_id).filter(OutputItem.item_kind == OUTPUT_ITEM_FEED)
            if key >= 0 and of.decode_feed_id(key)[0] == of.KIND_CHANNEL}


def rekey_channel_items(new_key: dict, rank: dict) -> dict:
    """Give every plain channel's item its new feed id (`new_key`, {old: new}), for the one
    time those ids changed (output_feed.backfill_provider_channels()). Where several items
    come to one id, they were copies of one stream: the one with the lowest `rank[old]`, then
    the lowest id, is kept, and the others go with their logins' own rows. An item with no
    entry named a row that is gone and goes too. Mutates without committing. Returns
    {'moved', 'folded', 'gone'} as counts."""
    from . import output_feed as of
    items = [i for i in OutputItem.query.filter(OutputItem.item_kind == OUTPUT_ITEM_FEED)
             if i.item_id >= 0 and of.decode_feed_id(i.item_id)[0] == of.KIND_CHANNEL]
    by_new, going = {}, []
    for item in items:
        if item.item_id in new_key:
            by_new.setdefault(new_key[item.item_id], []).append(item)
        else:
            going.append(item)
    gone = len(going)
    keep = {}
    for new, found in by_new.items():
        found.sort(key=lambda i: (rank.get(i.item_id, ()), i.id))
        keep[new] = found[0]
        going += found[1:]
    if going:
        _forget_items_for_logins(i.id for i in going)
        now = datetime.utcnow()
        for cat in OutputCategory.query.filter(OutputCategory.id.in_(sorted({i.category_id for i in going}))):
            cat.changed_at = now
        for item in going:
            db.session.delete(item)
        db.session.flush()
    # Old and new ids share one number space under a unique constraint, so every item first
    # steps aside to a number no feed row has.
    moving = [(item, new) for new, item in keep.items() if item.item_id != new]
    for item, _new in moving:
        item.item_id = -item.id
    db.session.flush()
    for item, new in moving:
        item.item_id = new
    db.session.flush()
    return {'moved': len(moving), 'folded': len(going) - gone, 'gone': gone}


def carry_item(old_feed_id: int, new_feed_id: int) -> None:
    """A channel's guide row moved to another channel (a Re-point, a duplicate removed with
    transfer): the new one takes the old one's place on the output, so its number and folder
    stay what the player had; the logins' own rows name the item, not the channel, so they come
    along. When the new one already has a place, the owner arranged it, so that one is kept and
    the old one's is deleted with its logins' rows (DESIGN-output-feed.md 16.1). Mutates without
    committing: called inside the move's own unit."""
    from .output_feed import lineup_key
    old_key, new_key = lineup_key(old_feed_id), lineup_key(new_feed_id)
    if old_key == new_key:
        return
    old = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=old_key).first()
    if old is None:
        return
    if OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=new_key).first() is not None:
        _forget_items_for_logins([old.id])
        left = db.session.get(OutputCategory, old.category_id)
        if left is not None:
            left.changed_at = datetime.utcnow()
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


def arrange(rows: list, login_id=None, arrangement: 'Arrangement' = None) -> list:
    """catalog()'s rows, unnumbered, in the stored arrangement (16.5): each row's `category` and
    `category_id` are its item's category's, its `sent_name` the owner's output name for a
    channel or group (else its real `name`, which is left alone), its `item_id` its item's, its
    `arrives_in` the category name it arrived with (what `category` held), categories in their order, items in theirs, and a
    row keeps its place inside its item (a league's numbered channels in number order, a
    picture-in-picture channel's swapped copy after it). Three queries, none per row; with
    `login_id`, that login's version (16.6): its own category, names and orders where it has
    them, everyone's elsewhere, three queries more. A category's sorted order is worked out from
    these rows (sort_keys()), and a row in a hidden category is marked `category_hidden` (16.10).
    `arrangement` is a caller's own Arrangement of the same login, which then carries the keys
    the rows gave, so a page reading both sees one order.

    It never writes. A row with no item is a write path that missed reconcile(): it goes at the
    end of the category it arrives in, and a category with no row goes at the end of the list
    under its arriving name, with the id the next reconcile() will most likely give it. The
    answer is not kept (output_feed.answer_not_kept()) and a WARNING names each row, so the
    next ask, after any write, comes out recorded."""
    from .output_feed import answer_not_kept
    arr = arrangement if arrangement is not None else Arrangement(login_id)
    cats = arr.cats
    items = {(i.item_kind, i.item_id): i for i in arr.items.values()}
    arr.use_keys(sort_keys(rows, items))
    by_key = {c.source_key: c for c in cats.values() if c.source_key is not None}
    cat_rank = {cid: n for n, cid in enumerate(arr.cat_ids())}
    item_rank, item_end = {}, {}
    for cid in cat_rank:
        order = arr.order_in(cid)
        item_rank.update((iid, n) for n, iid in enumerate(order))
        item_end[cid] = len(order)
    cat_end = len(cat_rank)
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
            cat = cats.get(arr.cat_of(item)) if item is not None else None
            if cat is not None:
                spot = (cat_rank[cat.id], cat.id, item_rank[item.id], item.id, arr.cat_name(cat),
                        arr.item_name(item, None) if renamable(row.kind) else None)
            else:
                unrecorded.append(f'{row.name} ({row.feed_id})')
                arrived = _arrived_as(row.category)
                cat = by_key.get(source_key(arrived))
                if cat is not None:
                    cat_pos, cat_id, name = cat_rank[cat.id], cat.id, arr.cat_name(cat)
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
        row.category_hidden = bool(cats[spot[1]].hidden) if spot[1] in cats else False
        row.category = spot[4]
        row.item_id = spot[3]
        row.sent_name = spot[5] or row.given_name or row.name
    if unrecorded:
        answer_not_kept()
        log.warning('IPTV output: %s on the channel list had no place recorded, so a write path '
                    'missed recording it; listed at the end of its category until the next write: %s',
                    counted(len(unrecorded), 'row'), ', '.join(unrecorded))
    return [k[2] for k in keyed]
