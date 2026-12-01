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
                       OUTPUT_CATEGORY_ARRIVED, OUTPUT_CATEGORY_MADE, OUTPUT_ITEM_FEED,
                       OUTPUT_ITEM_LEAGUE, OutputCategory, OutputFeedLogin, OutputItem,
                       OutputLoginCategory, OutputLoginItem)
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


class Arrangement:
    """The stored arrangement, loaded once: everyone's categories and items, and with `login_id`
    that login's own rows (16.5, 16.6). It answers, for that login, the order of the categories,
    the order inside each, the category each item is in and the names; without a login, for
    everyone. Two queries, three more with a login, none per row.

    A login row that names a category or item that is gone is read as following everyone's, so
    nothing here needs a write to stay right after a delete."""

    def __init__(self, login_id=None):
        self.cats = {c.id: c for c in OutputCategory.query.all()}
        self.items = {i.id: i for i in OutputItem.query.all()}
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

    # Categories
    def everyone_cat_ids(self) -> list:
        return [c.id for c in sorted(self.cats.values(), key=lambda c: (c.position, c.id))]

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
        if self._groups is None:
            ordered = sorted(self.items.values(), key=lambda i: (i.position, i.id))
            everyone, here = {}, {}
            for item in ordered:
                everyone.setdefault(item.category_id, []).append(item.id)
                here.setdefault(self.cat_of(item), []).append(item)
            self._groups = (everyone, here)
        return self._groups

    def everyone_in(self, cat_id: int) -> list:
        """Everyone's order inside a category: item ids."""
        return list(self._grouped()[0].get(cat_id, []))

    def present_in(self, cat_id: int) -> list:
        """Everyone's order of what the login has in a category: without what it moved out, and
        with what only it has there last, since those have no place in everyone's order of it."""
        here = self._grouped()[1].get(cat_id, [])
        return ([i.id for i in here if i.category_id == cat_id]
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
        if login_id is None:
            item.name = None if name is None or name == real else name
            db.session.commit()
            return {'name': item.name or real, 'real': real, 'renamed': item.name is not None}
        _check_login(login_id)
        arr = Arrangement(login_id)
        everyone = item.name or real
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
    category the owner made has no name to go back to, so it cannot be cleared for everyone; for
    a login None goes back to everyone's name (16.6, 16.7). Its own commit. Raises Refused."""
    name = _clean(name)

    @retry_on_locked()
    def _rename_and_commit():
        cats = OutputCategory.query.all()
        cat = next((c for c in cats if c.id == category_id), None)
        if cat is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        if cat.origin == OUTPUT_CATEGORY_MADE:
            if name is None and login_id is None:
                raise Refused('A category you made needs a name.')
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
        placed = rows_by_id[row_id]
        if placed.position != n:
            placed.position = n


def _sorted_categories() -> list:
    return sorted(OutputCategory.query.all(), key=lambda c: (c.position, c.id))


def move_category(category_id: int, place: str, after=None, login_id=None) -> dict:
    """Put a category first, last, or right after another in the list everyone gets. Moving it
    clears its "placed automatically" mark (16.4). With `login_id` the order is that login's
    alone: its whole list is stored, or nothing when the move leaves it exactly as everyone's
    (16.6), and the mark stays, since everyone's place for it is unchanged. Its own commit.
    Raises Refused."""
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


def move_item(item_id: int, category_id: int, place: str, after=None, login_id=None) -> dict:
    """Put an item in a category, first, last or right after another item there: another
    category than the one it is in, or the same one to change its place. Its home, the category
    it arrived in, is kept, so it can be put back. Moving it clears its "placed automatically"
    mark. Its own commit. Raises Refused.

    With `login_id` it is that login's alone (16.6): the item's category for the login (nothing
    when it is everyone's), and the destination's whole order for the login (nothing when it
    comes out as everyone's). Nothing is stored for the category it left: its list is everyone's
    without an item that is not there."""
    @retry_on_locked()
    def _move_and_commit():
        item = db.session.get(OutputItem, item_id)
        if item is None:
            raise Refused('That channel has no place on the IPTV output any more.', 404)
        dest = db.session.get(OutputCategory, category_id)
        if dest is None:
            raise Refused('That category is not on the IPTV output any more.', 404)
        if login_id is not None:
            done = _move_item_for_login(item, dest, place, after, login_id)
            db.session.commit()
            return done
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
        _check_everyone_name(name, cats)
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
        logins_moved = _forget_category_for_logins(cat.id)
        db.session.delete(cat)
        db.session.commit()
        return {'moved': len(held), 'logins_moved': logins_moved}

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
        if OutputLoginItem.query.filter(OutputLoginItem.category_id == cat.id).first() is not None:
            raise Refused('A login has something moved into it. Move it out while arranging for that '
                          'login first.', 409)
        if any(name is not None and source_key(name) == cat.source_key for _key, name in _arrivals(items)):
            raise Refused('Something on the output still arrives in it, so it would come straight back.', 409)
        _rehome(cat.id, items.values())
        _forget_category_for_logins(cat.id)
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
        _forget_items_for_logins(item.id for item in gone)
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
    from .output_feed import forget_lineup_ids, league_pick, lineup_key
    keys = sorted({lineup_key(f) for f in feed_ids})
    leagues = sorted(set(league_ids))
    for kind, ids in ((OUTPUT_ITEM_FEED, keys), (OUTPUT_ITEM_LEAGUE, leagues)):
        if not ids:
            continue
        going = OutputItem.query.filter(OutputItem.item_kind == kind, OutputItem.item_id.in_(ids))
        _forget_items_for_logins(i for (i,) in going.with_entities(OutputItem.id))
        going.delete(synchronize_session=False)
    # A league picked whole in a login's list goes too (dev/changelog/1842), for the same reason.
    picks = keys + [league_pick(i) for i in leagues]
    if picks:
        forget_lineup_ids(picks)


def carry_item(old_feed_id: int, new_feed_id: int) -> None:
    """A channel's guide row moved to another channel (a Re-point, a duplicate removed with
    transfer): the new one takes the old one's place on the output, so its number and folder
    stay what the player had; the logins' own rows name the item, not the channel, so they come
    along. When the new one already has a place, the owner arranged it, so that one is kept and
    the old one's is deleted with its logins' rows (DESIGN-output-feed.md 16.1). Mutates without
    committing: called inside the move's own unit."""
    from .output_feed import lineup_key
    old_key, new_key = lineup_key(old_feed_id), lineup_key(new_feed_id)
    old = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=old_key).first()
    if old is None:
        return
    if OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=new_key).first() is not None:
        _forget_items_for_logins([old.id])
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


def arrange(rows: list, login_id=None) -> list:
    """catalog()'s rows, unnumbered, in the stored arrangement (16.5): each row's `category` and
    `category_id` are its item's category's, its `sent_name` the owner's output name for a
    channel or group (else its real `name`, which is left alone), its `item_id` its item's, its
    `arrives_in` the category name it arrived with (what `category` held), categories in their order, items in theirs, and a
    row keeps its place inside its item (a league's numbered channels in number order, a
    picture-in-picture channel's swapped copy after it). Two queries, none per row; with
    `login_id`, that login's version (16.6): its own category, names and orders where it has
    them, everyone's elsewhere, three queries more.

    It never writes. A row with no item is a write path that missed reconcile(): it goes at the
    end of the category it arrives in, and a category with no row goes at the end of the list
    under its arriving name, with the id the next reconcile() will most likely give it. The
    answer is not kept (output_feed.answer_not_kept()) and a WARNING names each row, so the
    next ask, after any write, comes out recorded."""
    from .output_feed import answer_not_kept
    arr = Arrangement(login_id)
    cats = arr.cats
    items = {(i.item_kind, i.item_id): i for i in arr.items.values()}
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
        row.category = spot[4]
        row.item_id = spot[3]
        row.sent_name = spot[5] or row.name
    if unrecorded:
        answer_not_kept()
        log.warning('IPTV output: %s on the channel list had no place recorded, so a write path '
                    'missed recording it; listed at the end of its category until the next write: %s',
                    counted(len(unrecorded), 'row'), ', '.join(unrecorded))
    return [k[2] for k in keyed]
