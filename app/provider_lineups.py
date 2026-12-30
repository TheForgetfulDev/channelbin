"""Lineups: a curated channel list that belongs to a provider.

A curator publishes a playlist for one IPTV provider: better names, categories and an order,
usually with a guide. Its stream URLs point at a host and login that do not work; the one
useful thing in each is the provider's stream id. A lineup stores that list once, one entry
per line, and names its owner's provider channels by stream id. It holds no host, no login
and no seat, and nothing is ever opened on it.

**The owner** is a provider, or one account that is on no provider (`owner_of()`). An
account that owns a lineup and then joins a provider hands the lineup to that provider
(`fold_changed()`), since from then on its stream ids are the provider's.

**One writer.** This module is the only writer of `provider_lineups`,
`provider_lineup_entries`, `provider_listing_order` and `provider_lineup_events`, and of four
columns of `provider_channels`: `name`, `logo_url`, `named_by_lineup_id`, `listed`.

**`place(owner)` is the one function that decides what the lineups say about a channel.** It
matches each entry to a provider channel by the stream id in its URL, inside the owner and
by nothing else, and writes the entry's channel and the channel's four columns. It is a
function of the rows held, re-runnable from the top, and every path that changes its inputs
ends in it: a refresh, the duplicate fold's recompute (a sync, a provider join or leave, an
account or channel delete), a change to the order or to a lineup's switch, a lineup delete, a
hide rule change.

**A stream a provider's enabled lineup names that no subscription lists** gets a provider
channel all the same, not carried, which the first sync that lists the stream makes carried.
The fold makes it, like every provider channel (`provider_channels.assign()`): a placement
that finds such a stream without one runs the fold's recompute, which ends in the placement. An account's own lineup makes none: its channels are
keyed on addresses, so there is nothing stable to key one on, and such an entry simply names
no channel until the account's sync lists the id.

**A refresh** fetches the file outside any transaction, then replaces the entries and
places in one. It runs under admission's sync ticket, since it ends in the writes an account
sync ends in. A file that comes back empty or with under half the lines held is refused and
the entries kept.

Design: dev/docs/DESIGN-provider-lineups.md 3.3, 4, 5 and 8, dev/changelog/2046.
"""
import json
import logging
import threading

import requests
from datetime import datetime, timedelta
from typing import NamedTuple, Optional
from urllib.parse import urlsplit

from sqlalchemy import (DateTime, Text, and_, bindparam, case, cast, delete, func, insert, literal,
                        null, or_, select, text, update)

from . import admission, db, lineup_headings
from .database import (Account, Channel, EpgSource, HIDE_TARGET_LINEUP_REPEAT, LineupConversion, Provider,
                       ProviderChannel, ProviderLineup,
                       ProviderLineupEntry, ProviderLineupEvent, ProviderListingOrder,
                       LINEUP_REFRESH_FAILED, LINEUP_REFRESH_OK, LINEUP_REFRESH_REFUSED,
                       LINEUP_PLACE_HIDDEN, LINEUP_PLACE_NAMED, LINEUP_PLACE_NONE,
                       LISTING_ORDER_LINEUP, LISTING_ORDER_OWN_LISTS)
from .db_utils import chunked, in_ids, retry_on_locked
from .fmt_utils import counted, join_labels, plural
from .url_utils import fetch_failure_sentence, mask_account_urls_in_text, mask_url_path

log = logging.getLogger(__name__)

EVENT_ADDED = 'added'
EVENT_EDITED = 'edited'
EVENT_ENABLED = 'enabled'
EVENT_DISABLED = 'disabled'
EVENT_MOVED = 'moved'
EVENT_SWITCH = 'switch'
EVENT_REFRESHED = 'refreshed'
EVENT_REFRESH_FAILED = 'refresh_failed'
EVENT_CAME_BACK = 'came_back'
EVENT_LEFT = 'left'
EVENT_OVERRIDE_LOST = 'override_lost'
EVENT_ENTRY_OVERRIDE = 'entry_override'
EVENT_HANDED_OVER = 'handed_over'
EVENT_GUIDE_IDS = 'guide_ids_changed'
EVENT_CONVERTED = 'converted'
EVENT_NO_LINE_LEFT = 'no_line_left'
EVENT_KINDS = (EVENT_ADDED, EVENT_EDITED, EVENT_ENABLED, EVENT_DISABLED, EVENT_MOVED,
               EVENT_SWITCH, EVENT_REFRESHED, EVENT_REFRESH_FAILED, EVENT_CAME_BACK, EVENT_LEFT,
               EVENT_OVERRIDE_LOST, EVENT_ENTRY_OVERRIDE, EVENT_HANDED_OVER,
               EVENT_GUIDE_IDS, EVENT_CONVERTED, EVENT_NO_LINE_LEFT)

SWITCH_SHOW_OUTSIDE = 'show_outside_lineups'
SWITCH_SHOW_UNCARRIED = 'show_uncarried'
SWITCHES = (SWITCH_SHOW_OUTSIDE, SWITCH_SHOW_UNCARRIED)
#: The two settings' names on screen, shared by the search's standing options
#: (channel_search.STANDING_OPTIONS) so a setting and the option that looks past it read alike.
SWITCH_LABELS = {SWITCH_SHOW_OUTSIDE: 'Show channels outside your lineups',
                 SWITCH_SHOW_UNCARRIED: 'Show channels not on your accounts'}

#: What a line of a lineup is to a person (entries_view()): its stream is on a subscription,
#: on none, its URL has no stream id, or it has not been placed yet.
ENTRY_CARRIED = 'carried'
ENTRY_UNCARRIED = 'uncarried'
ENTRY_NO_ID = 'no_id'
ENTRY_UNPLACED = 'unplaced'
#: Every entry state by its name, for the screens: the LINEUP_ENTRY Jinja global and the
#: lineup pages' scripts read these, never a spelling of their own.
ENTRY_STATES = {'CARRIED': ENTRY_CARRIED, 'UNCARRIED': ENTRY_UNCARRIED, 'NO_ID': ENTRY_NO_ID,
                'UNPLACED': ENTRY_UNPLACED}

MOVE_UP = 'up'
MOVE_DOWN = 'down'

#: Spelled out at the two calls that raise and clear it, where the self-clearing scan reads it.
ALERT_REFRESH_FAILED = 'PROVIDER_LINEUP_REFRESH_FAILED'

#: A refresh that returns fewer than this share of the lines held is refused.
COLLAPSE_SHARE = 0.5
#: The attributes of a line that have a column of their own; every other one goes in `tags`.
_COLUMN_ATTRS = ('tvg-name', 'tvg-logo', 'tvg-id', 'group-title', 'CUID')
#: What a refresh is to a job its sync ticket refuses (admission.Ticket.what).
_REFRESH_WHAT = 'a lineup refresh'
#: How many dropped entries an event names before it counts the rest.
_NAMED_IN_EVENT = 10
#: The lineups refresh_standalone() is running, so a page can say "Refreshing".
_refreshing: set = set()
_refreshing_lock = threading.Lock()


class Owner(NamedTuple):
    """Who a lineup, an order or a switch belongs to: exactly one of the two is set."""
    provider_id: Optional[int] = None
    account_id: Optional[int] = None


class RefreshResult(NamedTuple):
    status: str
    lines: int = 0
    added: int = 0
    removed: int = 0
    message: str = ''
    #: Channels whose new guide id the lineup's guide holds no listings for yet, and that
    #: guide: refresh_standalone() refreshes it once the lineup's own refresh has ended.
    guide_waiting: int = 0
    guide_source_id: Optional[int] = None


# ── Owners ────────────────────────────────────────────────────────────────────

def owner_of(lineup: ProviderLineup) -> Owner:
    return Owner(lineup.owner_provider_id, lineup.owner_account_id)


def provider_owner(provider_id: int) -> Owner:
    return Owner(provider_id=int(provider_id))


def account_owner(account_id: int) -> Owner:
    return Owner(account_id=int(account_id))


def owner_name(owner: Owner) -> str:
    if owner.provider_id is not None:
        row = db.session.get(Provider, owner.provider_id)
    else:
        row = db.session.get(Account, owner.account_id)
    return row.name if row is not None else 'a deleted owner'


def _owned(model_provider, model_account, owner: Owner):
    """The WHERE term for rows of `owner`, over a table with the either-owner pair."""
    if owner.provider_id is not None:
        return model_provider == owner.provider_id
    return model_account == owner.account_id


def lineups_of(owner: Owner) -> list:
    """The owner's lineups in listing order."""
    return list(db.session.execute(
        select(ProviderLineup)
        .join(ProviderListingOrder, ProviderListingOrder.lineup_id == ProviderLineup.id)
        .where(_owned(ProviderLineup.owner_provider_id, ProviderLineup.owner_account_id, owner))
        .order_by(ProviderListingOrder.position)).scalars())


def owners_with_lineups() -> list:
    return [Owner(p, a) for p, a in db.session.execute(
        select(ProviderLineup.owner_provider_id, ProviderLineup.owner_account_id).distinct())]


def owned_names(owner: Owner) -> list:
    """The names of the lineups that go when this owner is deleted, for its delete dialog."""
    return list(db.session.execute(
        select(ProviderLineup.name)
        .where(_owned(ProviderLineup.owner_provider_id, ProviderLineup.owner_account_id, owner))
        .order_by(ProviderLineup.name)).scalars())


def switches(owner: Owner) -> dict:
    """{switch: value} for an owner. An account has no "Show channels not on your accounts":
    its lineup makes no channel nobody lists."""
    if owner.provider_id is not None:
        row = db.session.get(Provider, owner.provider_id)
        return {SWITCH_SHOW_OUTSIDE: bool(row.show_outside_lineups),
                SWITCH_SHOW_UNCARRIED: bool(row.show_uncarried)} if row is not None else {}
    row = db.session.get(Account, owner.account_id)
    return {SWITCH_SHOW_OUTSIDE: bool(row.show_outside_lineups)} if row is not None else {}


def listings(*columns):
    """A SELECT of `columns` over what the lineups list: the entries of enabled lineups that
    are not hidden and name a channel. The one spelling of "a lineup lists this channel
    here", for every reader that matches a name or a category or draws one."""
    return (select(*columns).select_from(ProviderLineupEntry)
            .join(ProviderLineup, ProviderLineup.id == ProviderLineupEntry.lineup_id)
            .where(ProviderLineup.enabled, ProviderLineupEntry.hidden.is_(False),
                   ProviderLineupEntry.provider_channel_id.isnot(None)))


def hidden_listings(*columns):
    """A SELECT of `columns` over the entries of enabled lineups that are hidden and name a
    channel: what listings() leaves out. For a reader that shows hidden channels."""
    return (select(*columns).select_from(ProviderLineupEntry)
            .join(ProviderLineup, ProviderLineup.id == ProviderLineupEntry.lineup_id)
            .where(ProviderLineup.enabled, ProviderLineupEntry.hidden.is_(True),
                   ProviderLineupEntry.provider_channel_id.isnot(None)))


def hidden_only(pc_ids) -> dict:
    """{provider channel id: {name, lineup, listings}} for the channels among `pc_ids`
    that lineups list only on hidden lines, so no lineup names them: the first such line's
    name, in listing order then file order, its lineup's name, and every such line as
    [{name, category, lineup_id, lineup}]. What a page that shows hidden channels draws one
    under. One query per 900 ids, none for no ids."""
    out = {}
    for chunk in chunked(sorted({p for p in pc_ids if p is not None}), 900):
        for pc_id, name, category, lineup_id, lineup in db.session.execute(
                hidden_listings(ProviderLineupEntry.provider_channel_id,
                                ProviderLineupEntry.name, ProviderLineupEntry.category,
                                ProviderLineup.id, ProviderLineup.name)
                .join(ProviderChannel,
                      ProviderChannel.id == ProviderLineupEntry.provider_channel_id)
                .outerjoin(ProviderListingOrder,
                           ProviderListingOrder.lineup_id == ProviderLineup.id)
                .where(ProviderLineupEntry.provider_channel_id.in_(chunk),
                       ProviderChannel.listed, ProviderChannel.named_by_lineup_id.is_(None))
                .order_by(ProviderListingOrder.position, ProviderLineupEntry.position,
                          ProviderLineupEntry.id)):
            have = out.setdefault(pc_id, {'name': name, 'lineup': lineup, 'listings': []})
            have['listings'].append({'name': name, 'category': category or '',
                                     'lineup_id': lineup_id, 'lineup': lineup or ''})
    return out


def categories_by_channel() -> dict:
    """{provider channel id: (category, ...)} for every channel a lineup lists, in listing
    order then file order, each category once. One query over every listing: for a reader
    that counts over many channels at once."""
    out = {}
    for pc_id, category in db.session.execute(
            listings(ProviderLineupEntry.provider_channel_id, ProviderLineupEntry.category)
            .outerjoin(ProviderListingOrder, ProviderListingOrder.lineup_id == ProviderLineup.id)
            .where(ProviderLineupEntry.category.isnot(None), ProviderLineupEntry.category != '')
            .order_by(ProviderListingOrder.position, ProviderLineupEntry.position,
                      ProviderLineupEntry.id)):
        have = out.setdefault(pc_id, [])
        if category not in have:
            have.append(category)
    return {pc_id: tuple(have) for pc_id, have in out.items()}


def category_names() -> list:
    """Every category a lineup lists a channel in, sorted: a category facet's vocabulary."""
    return sorted(db.session.execute(
        listings(ProviderLineupEntry.category)
        .where(ProviderLineupEntry.category.isnot(None), ProviderLineupEntry.category != '')
        .distinct()).scalars())


def shown(pc_ids) -> dict:
    """{provider channel id: {...}} for the channels among `pc_ids` a lineup lists, for a
    page that draws them (DESIGN-provider-lineups.md 7.1, 7.2):

    - `name`, `logo_url`, `lineup_id`, `lineup`: what the placement resolved and the lineup
      that named it; all None for a channel listed only through hidden entries.
    - `listings`: [{name, category, lineup_id, lineup}] for every listing of it, in listing order
      then file order, a repeated (name, category) once.

    Two queries per chunk, none for no ids."""
    out = {}
    lineup_names = None
    for chunk in chunked(sorted({p for p in pc_ids if p is not None}), 900):
        if lineup_names is None:
            lineup_names = dict(db.session.execute(
                select(ProviderLineup.id, ProviderLineup.name)).all())
        for pc_id, name, logo, by in db.session.execute(
                select(ProviderChannel.id, ProviderChannel.name, ProviderChannel.logo_url,
                       ProviderChannel.named_by_lineup_id)
                .where(ProviderChannel.id.in_(chunk), ProviderChannel.listed)):
            out[pc_id] = {'name': name, 'logo_url': logo, 'lineup_id': by,
                          'lineup': lineup_names.get(by), 'listings': []}
        seen = set()
        for pc_id, name, category, lineup_id in db.session.execute(
                listings(ProviderLineupEntry.provider_channel_id, ProviderLineupEntry.name,
                         ProviderLineupEntry.category, ProviderLineupEntry.lineup_id)
                .outerjoin(ProviderListingOrder,
                           ProviderListingOrder.lineup_id == ProviderLineup.id)
                .where(ProviderLineupEntry.provider_channel_id.in_(chunk))
                .order_by(ProviderListingOrder.position, ProviderLineupEntry.position,
                          ProviderLineupEntry.id)):
            if pc_id in out and (pc_id, name, category) not in seen:
                seen.add((pc_id, name, category))
                out[pc_id]['listings'].append(
                    {'name': name, 'category': category or '', 'lineup_id': lineup_id,
                     'lineup': lineup_names.get(lineup_id) or ''})
    return out


def named(pc_ids) -> dict:
    """{provider channel id: (name, logo_url)} for the channels among `pc_ids` a lineup
    names: what a page draws in place of the lead carrier's own name and logo
    (DESIGN-provider-lineups.md 7.1). One query per 900 ids, none for no ids."""
    out = {}
    for chunk in chunked(sorted({p for p in pc_ids if p is not None}), 900):
        for pc_id, name, logo in db.session.execute(
                select(ProviderChannel.id, ProviderChannel.name, ProviderChannel.logo_url)
                .where(ProviderChannel.id.in_(chunk),
                       ProviderChannel.named_by_lineup_id.isnot(None))):
            out[pc_id] = (name, logo)
    return out


def without_row(pc_ids) -> dict:
    """{provider channel id: (name, logo_url)} for the channels among `pc_ids` that no
    account has a row for: what a page draws for a group member, a recording or a rule
    pick that points at one (DESIGN-provider-lineups.md 4.2). The name and logo are its
    lineup's; both are None for a channel no enabled lineup names any more, kept only
    because something points at it. One query per 900 ids, none for no ids."""
    from .provider_channels import no_row_expr
    out = {}
    for chunk in chunked(sorted({p for p in pc_ids if p is not None}), 900):
        for pc_id, name, logo, by in db.session.execute(
                select(ProviderChannel.id, ProviderChannel.name, ProviderChannel.logo_url,
                       ProviderChannel.named_by_lineup_id)
                .where(ProviderChannel.id.in_(chunk), no_row_expr())):
            out[pc_id] = (name, logo) if by is not None else (None, None)
    return out


#: What a page calls a channel no account has a row for that no lineup names either.
UNNAMED_CHANNEL = 'A channel none of your accounts lists'


def shown_name(names: dict, channel) -> str:
    """The name a channel row is drawn under, from a named() answer: its lineup's, else
    its own account's."""
    return (names.get(channel.provider_channel_id) or (None,))[0] or channel.name


class ListRules(NamedTuple):
    """What the owners' switches take out of a list (DESIGN-provider-lineups.md 5.3, 4.2),
    as account ids a list can test a row's account against. Nothing is left out for an
    owner with no enabled lineup that holds a line: it shows everything, as it did before
    lineups."""
    #: Some owner has an enabled lineup, so the two lists below can ever be non-empty.
    any_lineup: bool = False
    #: Accounts whose owner has an enabled lineup and does not show streams outside its
    #: lineups: their rows of a channel no lineup lists are left out.
    outside_account_ids: frozenset = frozenset()
    #: Accounts on a provider with an enabled lineup that hides channels no subscription
    #: lists: their rows of a channel that is not carried are left out.
    uncarried_account_ids: frozenset = frozenset()
    #: Accounts whose owner has an enabled lineup, whatever its switches say: where a
    #: channel no lineup lists is "not in a lineup".
    lineup_account_ids: frozenset = frozenset()
    #: One of the owners above is an account's own lineup. A channel such an account shares
    #: with another account on no provider can then be listed through the other's row.
    account_owned: bool = False
    #: Providers with an enabled lineup that hide channels no subscription lists: what
    #: `uncarried_account_ids` is built from, for a reader of a channel that has no
    #: account's row to test.
    uncarried_provider_ids: frozenset = frozenset()


NO_LIST_RULES = ListRules()


def list_rules(accounts=None) -> ListRules:
    """The ListRules in force. One query when nobody has an enabled lineup, three otherwise
    (two when the caller hands over the accounts it already loaded)."""
    owners = db.session.execute(
        select(ProviderLineup.owner_provider_id, ProviderLineup.owner_account_id)
        # A lineup that holds no line yet (just added, or never refreshed successfully)
        # lists nothing, so it cannot put every stream of its owner "outside".
        .where(ProviderLineup.enabled, ProviderLineup.entry_count > 0).distinct()).all()
    if not owners:
        return NO_LIST_RULES
    if accounts is None:
        accounts = Account.query.all()
    provider_ids = {p for p, _a in owners if p is not None}
    own_ids = {a for _p, a in owners if a is not None}
    shows, hides = {}, {}
    if provider_ids:
        for pid, show, show_unc in db.session.execute(
                select(Provider.id, Provider.show_outside_lineups, Provider.show_uncarried)
                .where(Provider.id.in_(sorted(provider_ids)))):
            shows[pid], hides[pid] = bool(show), not show_unc
    outside, uncarried, account_owned, with_lineup = set(), set(), False, set()
    for account in accounts:
        if account.provider_id in provider_ids or (
                account.provider_id is None and account.id in own_ids):
            with_lineup.add(account.id)
        if account.provider_id in provider_ids:
            if not shows.get(account.provider_id, False):
                outside.add(account.id)
            if hides.get(account.provider_id, True):
                uncarried.add(account.id)
        elif account.id in own_ids and not account.show_outside_lineups:
            outside.add(account.id)
            account_owned = True
    return ListRules(True, frozenset(outside), frozenset(uncarried), frozenset(with_lineup),
                     account_owned,
                     frozenset(pid for pid in provider_ids if hides.get(pid, True)))


# ── Events ────────────────────────────────────────────────────────────────────

def add_event(owner: Owner, kind: str, detail: str, lineup_id=None, extra=None) -> None:
    """One line of a lineup's activity. Inserts, does not commit."""
    db.session.add(ProviderLineupEvent(
        lineup_id=lineup_id, provider_id=owner.provider_id, account_id=owner.account_id,
        kind=kind, detail=detail, extra_data=json.dumps(extra) if extra else None))
    log.info('Lineups (%s): %s', owner_name(owner), detail)


# ── The listing order ─────────────────────────────────────────────────────────

def _order_rows(owner: Owner) -> list:
    return list(db.session.execute(
        select(ProviderListingOrder)
        .where(_owned(ProviderListingOrder.provider_id, ProviderListingOrder.account_id, owner))
        .order_by(ProviderListingOrder.position)).scalars())


def _renumber(rows) -> None:
    for i, row in enumerate(rows, start=1):
        row.position = i


def _place_in_order(owner: Owner, lineup_id: int) -> None:
    """A new lineup goes directly above the slot for the subscriptions' own lists, which is
    made here with the owner's first lineup."""
    rows = _order_rows(owner)
    if not any(r.entry == LISTING_ORDER_OWN_LISTS for r in rows):
        slot = ProviderListingOrder(provider_id=owner.provider_id, account_id=owner.account_id,
                                    position=len(rows) + 1, entry=LISTING_ORDER_OWN_LISTS)
        db.session.add(slot)
        rows.append(slot)
    at = next(i for i, r in enumerate(rows) if r.entry == LISTING_ORDER_OWN_LISTS)
    new = ProviderListingOrder(provider_id=owner.provider_id, account_id=owner.account_id,
                               position=0, entry=LISTING_ORDER_LINEUP, lineup_id=lineup_id)
    db.session.add(new)
    rows.insert(at, new)
    _renumber(rows)


def _leave_order(owner: Owner, lineup_ids) -> None:
    """Take lineups out of the order; the slot goes with the owner's last lineup."""
    gone = set(lineup_ids)
    rows = _order_rows(owner)
    keep = []
    for row in rows:
        if row.lineup_id in gone:
            db.session.delete(row)
        else:
            keep.append(row)
    if not any(r.entry == LISTING_ORDER_LINEUP for r in keep):
        for row in keep:
            db.session.delete(row)
        keep = []
    _renumber(keep)


def move(owner: Owner, order_id: int, direction: str) -> str:
    """Move one row of the owner's order one place, as shown. Returns the event's text, or
    raises LookupError / ValueError. Places. Does not commit."""
    if direction not in (MOVE_UP, MOVE_DOWN):
        raise ValueError('The direction is up or down.')
    rows = _order_rows(owner)
    at = next((i for i, r in enumerate(rows) if r.id == int(order_id)), None)
    if at is None:
        raise LookupError('That is not on this list.')
    to = at - 1 if direction == MOVE_UP else at + 1
    if to < 0 or to >= len(rows):
        raise ValueError(f'It is already at the {"top" if direction == MOVE_UP else "bottom"}.')
    row = rows[at]
    rows[at], rows[to] = rows[to], rows[at]
    _renumber(rows)
    if row.entry == LISTING_ORDER_LINEUP:
        what = f'"{db.session.get(ProviderLineup, row.lineup_id).name}"'
    else:
        what = "Your accounts' own channel lists"
    detail = f'{what} moved {direction} to place {to + 1} of {len(rows)} in the listing order.'
    add_event(owner, EVENT_MOVED, detail, lineup_id=row.lineup_id)
    db.session.flush()
    place(owner)
    return detail


def set_switch(owner: Owner, switch: str, value: bool) -> Optional[str]:
    """The one writer of an owner's two switches. Returns the event's text, None when it
    already had that value. Does not commit; nothing is placed, since a switch is read where
    channels are listed."""
    if switch not in SWITCHES:
        raise ValueError(f'Unknown switch {switch!r}.')
    if owner.provider_id is not None:
        row = db.session.get(Provider, owner.provider_id)
    elif switch == SWITCH_SHOW_UNCARRIED:
        raise ValueError('That switch is a provider\'s.')
    else:
        row = db.session.get(Account, owner.account_id)
    if row is None:
        raise LookupError('Not found.')
    value = bool(value)
    if bool(getattr(row, switch)) == value:
        return None
    setattr(row, switch, value)
    detail = f'"{SWITCH_LABELS[switch]}" turned {"on" if value else "off"} for {row.name}.'
    add_event(owner, EVENT_SWITCH, detail, extra={'switch': switch, 'value': value})
    return detail


# ── Add, edit, delete ─────────────────────────────────────────────────────────

def _clean_url(url) -> str:
    if not isinstance(url, str):
        raise ValueError('The address must start with http:// or https://.')
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.netloc:
        raise ValueError('The address must start with http:// or https://.')
    return url


def _clean_interval(hours) -> int:
    try:
        hours = int(hours)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('The refresh interval is a number of hours.') from None
    if hours < 1 or hours > 24 * 30:
        raise ValueError('The refresh interval is between 1 hour and 30 days.')
    return hours


def _clean_name(owner: Owner, name, but_id=None) -> str:
    name = name.strip() if isinstance(name, str) else ''
    if not name:
        raise ValueError('A lineup needs a name.')
    if len(name) > 255:
        raise ValueError('That name is too long.')
    clash = db.session.execute(
        select(ProviderLineup.id)
        .where(_owned(ProviderLineup.owner_provider_id, ProviderLineup.owner_account_id, owner),
               func.lower(ProviderLineup.name) == name.lower(),
               ProviderLineup.id != (but_id or 0))).first()
    if clash:
        raise ValueError(f'{owner_name(owner)} already has a lineup named "{name}".')
    return name


def _clean_source(owner: Owner, source_id) -> Optional[int]:
    """The guide that goes with a lineup is a source its owner owns."""
    if source_id in (None, '', 0):
        return None
    if isinstance(source_id, bool) or not isinstance(source_id, (int, str)):
        raise ValueError('The EPG source is named by its id.')
    try:
        source_id = int(source_id)
    except ValueError:
        raise ValueError('The EPG source is named by its id.') from None
    source = db.session.get(EpgSource, source_id) if abs(source_id) < 2 ** 63 else None
    if source is None or (source.owner_provider_id, source.owner_account_id) != tuple(owner):
        raise ValueError(f'That EPG source does not belong to {owner_name(owner)}.')
    return source.id


def _check_owner(owner: Owner) -> None:
    if owner.provider_id is not None:
        if db.session.get(Provider, owner.provider_id) is None:
            raise LookupError('Provider not found.')
        return
    account = db.session.get(Account, owner.account_id)
    if account is None:
        raise LookupError('Account not found.')
    if account.provider_id is not None:
        provider = db.session.get(Provider, account.provider_id)
        raise ValueError(f'{account.name} is on the provider {provider.name}, so a lineup for '
                         'its channels belongs to the provider. Add it there.')


def add(owner: Owner, name, url, refresh_interval_hours=24, epg_source_id=None) -> ProviderLineup:
    """Add a lineup to an owner, enabled, above the slot for the subscriptions' own lists.
    It holds no entry until its first refresh, which the caller starts. Raises ValueError
    with a sentence for the user, LookupError for an owner that is gone. Does not commit."""
    _check_owner(owner)
    lineup = ProviderLineup(
        name=_clean_name(owner, name), url=_clean_url(url),
        owner_provider_id=owner.provider_id, owner_account_id=owner.account_id,
        refresh_interval_hours=_clean_interval(refresh_interval_hours),
        epg_source_id=_clean_source(owner, epg_source_id))
    db.session.add(lineup)
    db.session.flush()
    _place_in_order(owner, lineup.id)
    add_event(owner, EVENT_ADDED, f'Lineup "{lineup.name}" added to {owner_name(owner)}.',
              lineup_id=lineup.id)
    db.session.flush()
    return lineup


def add_from_account(account: Account, refresh_interval_hours: int) -> ProviderLineup:
    """A curated-list account's channel rows as a lineup of its provider, with nothing
    fetched (DESIGN-provider-lineups.md 9.3): one entry per row, each remembering the row it
    was made from (`from_channel_id`). A hide override set on a row is its entry's. A hide
    rule for this one account reaches no provider's lineup, so what it hides now becomes
    "always hide" on those entries, for the caller to report. Places. Does not commit.

    `file_id` is the row's stream id where the file gave its lines an id of their own; a line
    whose id can only have come from its URL keeps none. Either way the first refresh finds
    an entry made here by its stream, category and name too (store_lines()), and the curator's tags
    come with that refresh."""
    owner = provider_owner(account.provider_id)
    name, n = account.name, 2
    while True:
        try:
            name = _clean_name(owner, name)
            break
        except ValueError:
            if n > 50:
                raise
            name, n = f'{account.name[:240]} ({n})', n + 1
    lineup = add(owner, name, account.m3u_url, refresh_interval_hours)
    entry, ch = ProviderLineupEntry, Channel
    now = datetime.utcnow()
    # Below zero is a row that gave up its number, not one the file gave (dev/changelog/2381).
    own_id = case((ch.provider_stream_id == cast(ch.stream_id, Text), null()), (ch.stream_id < 0, null()),
                  else_=cast(ch.stream_id, Text))
    db.session.execute(insert(entry).from_select(
        ['lineup_id', 'file_id', 'from_channel_id', 'position', 'stream_key', 'name', 'category',
         'logo_url', 'guide_id', 'hidden', 'hidden_override', 'first_seen_at', 'last_seen_at'],
        select(literal(lineup.id), own_id, ch.id,
               func.row_number().over(order_by=(ch.provider_position.is_(None),
                                                ch.provider_position, ch.id)) - 1,
               func.nullif(ch.provider_stream_id, ''), func.coalesce(ch.name, '(no name)'),
               func.nullif(ch.category_name, ''), func.nullif(ch.logo_url, ''),
               func.nullif(ch.epg_channel_id, ''), literal(False), ch.hidden_override,
               func.coalesce(ch.first_seen_at, literal(now, DateTime)),
               func.coalesce(ch.last_seen_at, literal(now, DateTime)))
        .where(ch.account_id == account.id)))
    from .channel_hiding import load_rules
    own_rules = [r for r in load_rules() if r.account_id == account.id]
    if own_rules:
        _hide_entries(lineup, own_rules, as_owner=account.id)
        db.session.execute(
            update(entry).where(entry.lineup_id == lineup.id, entry.hidden,
                                entry.hidden_override.is_(None))
            .values(hidden_override=True), execution_options={'synchronize_session': False})
    if account.last_sync_at is not None:
        lineup.last_refresh_at = lineup.last_success_at = account.last_sync_at
        lineup.last_status = LINEUP_REFRESH_OK
    db.session.flush()
    _hide_entries(lineup)
    place(owner)
    db.session.flush()
    return lineup


_UNSET = object()


def edit(lineup: ProviderLineup, name=_UNSET, url=_UNSET, refresh_interval_hours=_UNSET,
         epg_source_id=_UNSET) -> list:
    """Change what a person typed about a lineup. Returns the names of the fields that
    changed ('name', 'url', 'refresh_interval_hours', 'epg_source_id'); a changed address
    is the caller's cue to refresh. A changed guide is read by that guide's next refresh,
    like a changed guide id. Does not commit."""
    owner = owner_of(lineup)
    changed = []
    if name is not _UNSET:
        new = _clean_name(owner, name, but_id=lineup.id)
        if new != lineup.name:
            lineup.name = new
            changed.append('name')
    if url is not _UNSET:
        new = _clean_url(url)
        if new != lineup.url:
            lineup.url = new
            changed.append('url')
    if refresh_interval_hours is not _UNSET:
        new = _clean_interval(refresh_interval_hours)
        if new != lineup.refresh_interval_hours:
            lineup.refresh_interval_hours = new
            changed.append('refresh_interval_hours')
    if epg_source_id is not _UNSET:
        new = _clean_source(owner, epg_source_id)
        if new != lineup.epg_source_id:
            lineup.epg_source_id = new
            changed.append('epg_source_id')
    if changed:
        labels = {'name': 'name', 'url': 'address', 'refresh_interval_hours': 'refresh interval',
                  'epg_source_id': 'guide'}
        add_event(owner, EVENT_EDITED,
                  f'Lineup "{lineup.name}": {join_labels([labels[c] for c in changed])} changed.',
                  lineup_id=lineup.id, extra={'changed': changed})
    return changed


def set_enabled(lineup: ProviderLineup, enabled: bool) -> Optional[str]:
    """The one writer of a lineup's Use switch. Returns the event's text, None when
    nothing changed. Places. Does not commit."""
    enabled = bool(enabled)
    if bool(lineup.enabled) == enabled:
        return None
    lineup.enabled = enabled
    owner = owner_of(lineup)
    detail = (f'Lineup "{lineup.name}" turned on.' if enabled else
              f'Lineup "{lineup.name}" turned off: it names no channel and lists none until '
              'it is turned on again. Its lines are kept.')
    add_event(owner, EVENT_ENABLED if enabled else EVENT_DISABLED, detail, lineup_id=lineup.id)
    db.session.flush()
    place(owner)
    return detail


def _unplace(lineup_ids) -> None:
    """Take what these lineups say off every provider channel they name or list, before
    their entries go: for a path whose owner will not be placed again."""
    ids = list(lineup_ids)
    pointed = select(ProviderLineupEntry.provider_channel_id).where(
        ProviderLineupEntry.lineup_id.in_(ids), ProviderLineupEntry.provider_channel_id.isnot(None))
    unnamed = list(db.session.execute(select(ProviderChannel.id).where(
        ProviderChannel.named_by_lineup_id.in_(ids))).scalars())
    db.session.execute(
        update(ProviderChannel)
        .where(or_(ProviderChannel.named_by_lineup_id.in_(ids), ProviderChannel.id.in_(pointed)))
        .values(name=None, logo_url=None, named_by_lineup_id=None, listed=False),
        execution_options={'synchronize_session': False})
    _copy_place_to_rows()
    _forget_guides_without_row(unnamed)


def _forget_guides_without_row(pc_ids) -> int:
    """The guide of each of these channels that no account has a row for goes: called with
    the channels the lineups just stopped naming. A lineup's name is the only thing that
    gives such a channel a guide (epg_sources.load_units()), so once it is gone nothing
    would refresh or remove the listings it left (dev/changelog/2048). A person's key and
    source answers are kept, as for any channel that may be seen again. Returns how many
    channels gave up a guide. Does not commit."""
    from . import epg_sources
    from .provider_channels import no_row_expr
    bare = []
    for chunk in chunked(sorted({p for p in pc_ids if p is not None}), 900):
        bare += list(db.session.execute(
            select(ProviderChannel.id).where(ProviderChannel.id.in_(chunk), no_row_expr(),
                                             ProviderChannel.named_by_lineup_id.is_(None))
        ).scalars())
    if bare:
        epg_sources.forget_provider_channels(bare, keep_answers=True)
    return len(bare)


def _delete_rows(owner: Owner, lineups, why: str, owner_goes: bool = False) -> list:
    """Delete these lineups of one owner with their entries, their activity and their rows
    of the order. A lineup's activity is read by its id alone, so nothing could show it once
    the lineup is gone; the log keeps the line that says it was deleted. With `owner_goes`
    the owner's own activity (its switches and its order) is deleted too, since a provider's
    id can be issued again. Returns [(id, name)]."""
    gone = [(lu.id, lu.name) for lu in lineups]
    ids = [lid for lid, _name in gone]
    if owner_goes:
        db.session.execute(
            delete(ProviderLineupEvent)
            .where(_owned(ProviderLineupEvent.provider_id, ProviderLineupEvent.account_id, owner)),
            execution_options={'synchronize_session': False})
    if not ids:
        return []
    options = {'synchronize_session': False}
    for model in (ProviderLineupEntry, ProviderLineupEvent):
        db.session.execute(delete(model).where(model.lineup_id.in_(ids)),
                           execution_options=options)
    # A lineup that was an account holds that account's old usage and its report.
    from . import account_stats
    account_stats.forget_lineups(ids)
    db.session.execute(delete(LineupConversion).where(LineupConversion.lineup_id.in_(ids)),
                       execution_options=options)
    _leave_order(owner, ids)
    for lineup in lineups:
        log.info('Lineups (%s): lineup "%s" deleted%s', owner_name(owner), lineup.name, why)
        db.session.delete(lineup)
    db.session.flush()
    return gone


def delete_lineup(lineup: ProviderLineup) -> str:
    """Delete a lineup: its entries and its place in the order go, and its owner's channels
    fall back to the next lineup that lists them or to the subscriptions' own names. The
    caller removes its refresh jobs and its alert (forget_jobs()). Returns its name. Does
    not commit."""
    owner = owner_of(lineup)
    name = lineup.name
    _delete_rows(owner, [lineup], '')
    place(owner)
    return name


def forget_provider(provider_id: int) -> list:
    """A provider is being deleted: its lineups and its listing order go with it, since a
    lineup with no provider matches nothing, and nothing of them is left on a provider
    channel. Called inside the delete's own unit, before the row goes. Returns [(id, name)]
    for the caller's forget_jobs(). Does not commit."""
    owner = provider_owner(provider_id)
    lineups = list(db.session.execute(
        select(ProviderLineup).where(ProviderLineup.owner_provider_id == provider_id)).scalars())
    _unplace([lu.id for lu in lineups])
    gone = _delete_rows(owner, lineups, ' with its provider', owner_goes=True)
    for row in _order_rows(owner):
        db.session.delete(row)
    db.session.execute(
        update(ProviderChannel)
        .where(ProviderChannel.provider_id == provider_id,
               or_(ProviderChannel.listed, ProviderChannel.named_by_lineup_id.isnot(None)))
        .values(name=None, logo_url=None, named_by_lineup_id=None, listed=False),
        execution_options={'synchronize_session': False})
    _copy_place_to_rows()
    return gone


def forget_account(account_id: int) -> list:
    """An account is being deleted: a lineup it owns goes with it, and nothing of it is left
    on a provider channel another account also carries. Called inside the delete's own unit.
    Returns [(id, name)]. Does not commit."""
    owner = account_owner(account_id)
    lineups = list(db.session.execute(
        select(ProviderLineup).where(ProviderLineup.owner_account_id == account_id)).scalars())
    _unplace([lu.id for lu in lineups])
    gone = _delete_rows(owner, lineups, ' with its account', owner_goes=True)
    for row in _order_rows(owner):
        db.session.delete(row)
    return gone


def forget_jobs(lineup_ids) -> None:
    """A deleted lineup's refresh jobs and its standing alert go with it."""
    from .accounts import _raise_or_resolve_standing_alert
    from .scheduler import remove_provider_lineup_jobs
    for lineup_id in lineup_ids:
        remove_provider_lineup_jobs(lineup_id)
        _raise_or_resolve_standing_alert('PROVIDER_LINEUP_REFRESH_FAILED', source=_alert_source(lineup_id),
                                         active=False)


# ── Hide rules on entries ─────────────────────────────────────────────────────

def apply_hide_rules(account_id=None) -> int:
    """Rewrite `hidden` / `hidden_reason` on entries from the hide rules and each entry's
    own override, then place the owners whose entries moved. Every lineup, or only the
    lineups one account owns. A rule for every account applies to every lineup; a rule for
    one account applies to a lineup that account owns and to no provider's. Called by the
    hide rules' materializer and by a refresh. Does not commit. Returns the entries whose
    answer moved."""
    q = select(ProviderLineup)
    if account_id is not None:
        q = q.where(ProviderLineup.owner_account_id == int(account_id))
    from .channel_hiding import load_rules
    rules = load_rules()
    moved, owners = 0, set()
    for lineup in db.session.execute(q).scalars():
        before = lineup_headings.left_with_no_line(lineup)
        n = _hide_entries(lineup, rules)
        if n:
            _say_no_line_left(lineup, before)
            moved += n
            owners.add(owner_of(lineup))
    for owner in owners:
        place(owner)
    return moved


def _say_no_line_left(lineup: ProviderLineup, before: set) -> None:
    """Say in the lineup's activity which channels the headings rule has just left with no line
    that is shown, so a real channel that went with its headings can be found and set to always
    show. `before` is lineup_headings.left_with_no_line() from before the pass."""
    gone = lineup_headings.left_with_no_line(lineup) - before
    if not gone:
        return
    names = lineup_headings.names_of(lineup, gone)
    more = len(names) - _NAMED_IN_EVENT
    shown = join_labels([f'"{n}"' for n in names[:_NAMED_IN_EVENT]]) if more <= 0 else (
        ', '.join(f'"{n}"' for n in names[:_NAMED_IN_EVENT]) + f' and {more:,} more')
    add_event(owner_of(lineup), EVENT_NO_LINE_LEFT,
              f'{counted(len(gone), "channel")} in "{lineup.name}" {plural(len(gone), "has", "have")} '
              f'no line left to be shown under: {shown}. The rule for repeated headings hid '
              'the lines, and no lineup shows one with the name your accounts use, so '
              f'{plural(len(gone), "it is", "they are")} hidden from search. To bring one back, '
              'set one of its lines to always show.',
              lineup_id=lineup.id, extra={'streams': sorted(gone)})


def _entry_term(target: str, pattern: str):
    """A hide rule's test of one lineup entry, or None for a target no entry reads."""
    from .channel_hiding import (HIDE_TARGET_CATEGORY_EXACT, HIDE_TARGET_CATEGORY_GLOB,
                                 HIDE_TARGET_NAME_GLOB)
    entry = ProviderLineupEntry
    # duplicated from app/channel_hiding.py::match_predicate - the same three targets
    # over an entry's columns, which are not `channels` columns
    if target == HIDE_TARGET_NAME_GLOB:
        return entry.name.op('GLOB')(pattern)
    if target == HIDE_TARGET_CATEGORY_GLOB:
        return entry.category.op('GLOB')(pattern)
    if target == HIDE_TARGET_CATEGORY_EXACT:
        return entry.category == pattern
    return None


def rule_preview(target: str, pattern: str, account_id=None) -> dict:
    """What an unsaved hide rule would hide in the lineups, for the rule form's preview:
    {'lines', 'channels', 'lineups'}, the lines of enabled lineups it matches that are not
    hidden already and that no person set to always show, the channels those lines name,
    and the lineups' names. A rule for every account reads every lineup and a rule for one
    account the lineups that account owns, as apply_hide_rules() applies them. One query."""
    term = _entry_term(target, pattern)
    if term is None:
        return {'lines': 0, 'channels': 0, 'lineups': []}
    entry = ProviderLineupEntry
    where = [ProviderLineup.enabled, entry.hidden.is_(False), entry.stream_key.isnot(None),
             entry.hidden_override.isnot(False), term]
    if account_id is not None:
        where.append(ProviderLineup.owner_account_id == int(account_id))
    rows = db.session.execute(
        select(ProviderLineup.name, func.count(entry.id),
               func.count(func.distinct(entry.stream_key)))
        .join(ProviderLineup, ProviderLineup.id == entry.lineup_id)
        .where(*where).group_by(ProviderLineup.id).order_by(ProviderLineup.name)).all()
    return {'lines': sum(r[1] for r in rows), 'channels': sum(r[2] for r in rows),
            'lineups': [r[0] for r in rows]}


def _hide_entries(lineup: ProviderLineup, rules=None, as_owner=None) -> int:
    """One lineup's entries against the enabled hide rules (`rules`, read here when the
    caller has not). `as_owner` reads them as that account's own list would."""
    from .channel_hiding import (HIDE_REASON_CATEGORY_EXACT, HIDE_REASON_CATEGORY_GLOB,
                                 HIDE_REASON_LINEUP_REPEAT, HIDE_REASON_MANUAL,
                                 HIDE_REASON_NAME_GLOB, load_rules)
    if rules is None:
        rules = load_rules()
    entry = ProviderLineupEntry
    terms = {HIDE_REASON_NAME_GLOB: [], HIDE_REASON_CATEGORY_GLOB: [],
             HIDE_REASON_CATEGORY_EXACT: [], HIDE_REASON_LINEUP_REPEAT: []}
    for rule in rules:
        if rule.target == HIDE_TARGET_LINEUP_REPEAT:
            # Last of the reasons, so a line a pattern hides too keeps the pattern's.
            ids = lineup_headings.heading_ids(lineup, int(rule.pattern))
            if ids:
                terms[HIDE_REASON_LINEUP_REPEAT].append(in_ids(entry.id, ids))
            continue
        if rule.account_id is not None and rule.account_id != (as_owner or lineup.owner_account_id):
            continue
        term = _entry_term(rule.target, rule.pattern)
        if term is None:
            log.warning('Hide rule %s has an unknown target %r; no lineup entry reads it',
                        rule.id, rule.target)
        else:
            terms[rule.target].append(term)
    whens = [(entry.hidden_override.is_(True), HIDE_REASON_MANUAL),
             (entry.hidden_override.is_(False), null())]
    whens += [(or_(*found), reason) for reason, found in terms.items() if found]
    reason = case(*whens, else_=null())
    result = db.session.execute(
        update(entry)
        .where(entry.lineup_id == lineup.id,
               or_(entry.hidden != reason.isnot(None),
                   entry.hidden_reason.is_distinct_from(reason)))
        .values(hidden=reason.isnot(None), hidden_reason=reason),
        execution_options={'synchronize_session': False})
    return result.rowcount


def set_entry_hidden_override(entry: ProviderLineupEntry, value) -> Optional[str]:
    """The one writer of the one answer a person gives about an entry: True hides it
    whatever the rules say, False shows it whatever they say, None follows the rules.
    Returns the event's text, None when nothing changed. Places. Does not commit."""
    if value is not None:
        value = bool(value)
    if entry.hidden_override == value:
        return None
    entry.hidden_override = value
    lineup = db.session.get(ProviderLineup, entry.lineup_id)
    owner = owner_of(lineup)
    answer = {True: 'always hidden', False: 'always shown', None: 'following the hide rules'}
    detail = f'"{entry.name}" in lineup "{lineup.name}" is {answer[value]} now.'
    add_event(owner, EVENT_ENTRY_OVERRIDE, detail, lineup_id=lineup.id,
              extra={'entry_id': entry.id, 'value': value})
    db.session.flush()
    _hide_entries(lineup)
    place(owner)
    return detail


# ── The placement ─────────────────────────────────────────────────────────────

def _channels_by_key(owner: Owner, keys) -> dict:
    """{stream id: (provider channel id, carried)} inside one owner, for the ids that name a
    channel. A provider's is the id-keyed channel with that key. An account's is found
    through its own row that carries the id; two rows of one account with one id name the
    lower-numbered channel. A channel is one row per stream, so where another account on no
    provider plays the same address, the lineup names that account's channel too: it is
    the same channel."""
    from .provider_channels import KIND_ID
    out = {}
    pc = ProviderChannel
    for chunk in chunked(sorted(keys), 900):
        if owner.provider_id is not None:
            rows = db.session.execute(
                select(pc.stream_key, pc.id, pc.carried)
                .where(pc.key_kind == KIND_ID, pc.provider_id == owner.provider_id,
                       pc.stream_key.in_(chunk)))
        else:
            rows = db.session.execute(
                select(Channel.provider_stream_id, pc.id, pc.carried)
                .join(pc, pc.id == Channel.provider_channel_id)
                .where(Channel.account_id == owner.account_id,
                       Channel.provider_stream_id.in_(chunk))
                .order_by(pc.id.desc()))
        for key, pc_id, carried in rows:
            out[str(key)] = (pc_id, bool(carried))
    return out


def place(owner: Owner, in_fold: bool = False) -> dict:
    """Decide what the owner's lineups say about its channels and write it
    (DESIGN-provider-lineups.md 5.2): each entry's `provider_channel_id` and `carried`, each
    lineup's four counts, and each provider channel's `listed`, `name`, `logo_url` and
    `named_by_lineup_id`.

    * An entry names the channel with its stream id inside the owner, and nothing else.
    * A channel is `listed` when an enabled lineup has an entry for it, hidden or not.
    * Its name and logo come from the first enabled lineup in the order with an entry for
      it that is not hidden, and from that lineup's earliest such entry.
    * A channel no enabled lineup lists holds none of this.

    A function of the rows held: run twice it writes nothing the second time. Says in the
    lineup's activity how many of its streams came onto, or left, the owner's subscriptions
    since the placement before. Does not commit. Returns counts.

    A provider's enabled lineup may name a stream that has no channel yet. Only the fold
    makes provider channels, so a placement outside it (`in_fold` false) that finds one runs
    duplicate_streams.recompute(), which makes it and ends in this placement for every owner."""
    db.session.flush()
    entry = ProviderLineupEntry
    lineups = list(db.session.execute(
        select(ProviderLineup, ProviderListingOrder.position)
        .outerjoin(ProviderListingOrder, ProviderListingOrder.lineup_id == ProviderLineup.id)
        .where(_owned(ProviderLineup.owner_provider_id, ProviderLineup.owner_account_id, owner))
        .order_by(ProviderListingOrder.position, ProviderLineup.id)))
    by_id = {lu.id: lu for lu, _pos in lineups}
    rank = {lu.id: i for i, (lu, _pos) in enumerate(lineups)}
    rows = []
    if by_id:
        rows = db.session.execute(
            select(entry.id, entry.lineup_id, entry.position, entry.stream_key,
                   entry.provider_channel_id, entry.carried, entry.hidden, entry.name,
                   entry.logo_url)
            .where(entry.lineup_id.in_(list(by_id)))).all()
    rows.sort(key=lambda r: (rank[r.lineup_id], r.position, r.id))

    found = _channels_by_key(owner, {r.stream_key for r in rows if r.stream_key})
    unmade = ({r.stream_key for r in rows if r.stream_key and by_id[r.lineup_id].enabled}
              - set(found) if owner.provider_id is not None else set())
    if unmade and not in_fold:
        from . import duplicate_streams
        duplicate_streams.recompute()
        if not duplicate_streams.is_suspended():
            return {'entries': len(rows), 'moved': 0, 'made': len(unmade), 'channels': 0,
                    'refolded': True}
    elif unmade:
        log.warning('Lineups (%s): %d stream(s) a lineup names still have no channel after '
                    'the fold; they name nothing until the next one', owner_name(owner),
                    len(unmade))

    moved, listed, named = [], set(), {}
    tally = {lid: {'lines': 0, 'no_id': 0, 'carried': set(), 'uncarried': set(),
                   'came_back': set(), 'left': set()} for lid in by_id}
    for r in rows:
        t = tally[r.lineup_id]
        t['lines'] += 1
        pc_id, carried = found.get(r.stream_key, (None, False)) if r.stream_key else (None, None)
        if not r.stream_key:
            t['no_id'] += 1
        else:
            t['carried' if carried else 'uncarried'].add(r.stream_key)
            if r.carried is False and carried:
                t['came_back'].add(r.stream_key)
            elif r.carried is True and not carried:
                t['left'].add(r.stream_key)
        if (r.provider_channel_id, r.carried) != (pc_id, carried):
            moved.append({'b_id': r.id, 'b_pc': pc_id, 'b_carried': carried})
        if pc_id is None or not by_id[r.lineup_id].enabled:
            continue
        listed.add(pc_id)
        if not r.hidden and pc_id not in named:
            named[pc_id] = (r.name, r.logo_url or None, r.lineup_id)

    table = entry.__table__
    for chunk in chunked(moved, 5000):
        db.session.execute(
            table.update().where(table.c.id == bindparam('b_id'))
            .values(provider_channel_id=bindparam('b_pc'),  # provider-channel-write-ok: an entry's own pointer, derived here
                    carried=bindparam('b_carried')), chunk)

    for lid, t in tally.items():
        lineup = by_id[lid]
        counts = (t['lines'], len(t['carried']), len(t['uncarried']), t['no_id'])
        if counts != (lineup.entry_count, lineup.carried_count, lineup.uncarried_count,
                      lineup.no_id_count):
            (lineup.entry_count, lineup.carried_count, lineup.uncarried_count,
             lineup.no_id_count) = counts
        if t['came_back']:
            n = len(t['came_back'])
            add_event(owner, EVENT_CAME_BACK,
                      f'{counted(n, "channel")} from "{lineup.name}" {plural(n, "is", "are")} '
                      f'now on your accounts.', lineup_id=lid, extra={'streams': n})
        if t['left']:
            n = len(t['left'])
            add_event(owner, EVENT_LEFT,
                      f'{counted(n, "channel")} from "{lineup.name}" {plural(n, "is", "are")} '
                      'no longer on any of your accounts.', lineup_id=lid,
                      extra={'streams': n})

    written = _write_channels(owner, list(by_id), listed, named)
    return {'entries': len(rows), 'moved': len(moved), 'made': 0, 'channels': written,
            'refolded': False}


def _write_channels(owner: Owner, lineup_ids, listed: set, named: dict) -> int:
    """Bring the owner's provider channels in line with `listed` and `named`, touching only
    the rows whose answer moved."""
    pc = ProviderChannel
    stale = [pc.named_by_lineup_id.in_(lineup_ids)] if lineup_ids else []
    if owner.provider_id is not None:
        stale.append(and_(pc.provider_id == owner.provider_id,
                          or_(pc.listed, pc.named_by_lineup_id.isnot(None))))
    else:
        mine = select(Channel.provider_channel_id).where(Channel.account_id == owner.account_id)
        stale.append(and_(pc.id.in_(mine), or_(pc.listed, pc.named_by_lineup_id.isnot(None))))
    current = {}
    columns = (pc.id, pc.listed, pc.name, pc.logo_url, pc.named_by_lineup_id)
    for row in db.session.execute(select(*columns).where(or_(*stale))):
        current[row.id] = tuple(row)[1:]
    for chunk in chunked(sorted(listed - set(current)), 900):
        for row in db.session.execute(select(*columns).where(pc.id.in_(chunk))):
            current[row.id] = tuple(row)[1:]
    changes = []
    for pc_id, have in current.items():
        want = (pc_id in listed,) + named.get(pc_id, (None, None, None))
        if (bool(have[0]),) + tuple(have[1:]) != want:
            changes.append({'b_id': pc_id, 'b_listed': want[0], 'b_name': want[1],
                            'b_logo': want[2], 'b_by': want[3]})
    table = pc.__table__
    for chunk in chunked(changes, 5000):
        db.session.execute(
            table.update().where(table.c.id == bindparam('b_id'))
            .values(listed=bindparam('b_listed'), name=bindparam('b_name'),
                    logo_url=bindparam('b_logo'), named_by_lineup_id=bindparam('b_by')), chunk)
    _copy_place_to_rows()
    _forget_guides_without_row(c['b_id'] for c in changes
                               if c['b_by'] is None and current[c['b_id']][3] is not None)
    return len(changes)


#: The first category a named channel's listings put it in, in listing order then file
#: order ('' when they give none): what shown() leads a row's categories with.
_FIRST_CATEGORY_SQL = """coalesce((
    SELECT e.category FROM provider_lineup_entries AS e
    JOIN provider_lineups AS l ON l.id = e.lineup_id
    LEFT JOIN provider_listing_order AS o ON o.lineup_id = l.id
    WHERE e.provider_channel_id = pc.id AND l.enabled AND e.hidden = 0
      AND e.category IS NOT NULL AND e.category != ''
    ORDER BY o.position, e.position, e.id LIMIT 1), '')"""

#: Channel.lineup_name, .lineup_category and .lineup_logo_url brought in line with the
#: placement, for the rows holding LINEUP_PLACE_NAMED; only a row whose copy is wrong is
#: written. The rows are found as the partial index ix_channels_lineup_place spells them.
#: A lineup's empty name names nothing: the row keeps its own name and category.
_COPY_SHOWN_SQL = f"""
    UPDATE channels SET lineup_name = shown.name, lineup_category = shown.category,
                        lineup_logo_url = shown.logo
    FROM (SELECT pc.id AS pc_id, nullif(pc.name, '') AS name,
                 CASE WHEN nullif(pc.name, '') IS NULL THEN NULL
                      ELSE {_FIRST_CATEGORY_SQL} END AS category,
                 nullif(pc.logo_url, '') AS logo
          FROM provider_channels AS pc
          WHERE pc.listed AND pc.named_by_lineup_id IS NOT NULL) AS shown
    WHERE channels.lineup_place != {LINEUP_PLACE_NONE}
      AND channels.lineup_place = {LINEUP_PLACE_NAMED}
      AND channels.provider_channel_id = shown.pc_id
      AND (channels.lineup_name IS NOT shown.name
           OR channels.lineup_category IS NOT shown.category
           OR channels.lineup_logo_url IS NOT shown.logo)"""


def _copy_place_to_rows() -> int:
    """Channel.lineup_place, the copy every row of a channel holds of what the placement
    wrote on it, so a list can leave a row out on it (dev/changelog/2047), and with it
    Channel.lineup_name, .lineup_category and .lineup_logo_url, the name, first category
    and logo the lineup shows the channel under, so a list can sort on them and a page can
    draw them from the row (dev/changelog/2228, 2231). Whole table,
    whoever's placement this is: a row that left its owner (an account that left a provider)
    is no longer among the owner's. Only a row whose copy is wrong is written, found from
    the listed channels and from the rows holding a place. A row that leaves
    LINEUP_PLACE_NAMED gives up all three in the statement that moves it."""
    pc = ProviderChannel
    options = {'synchronize_session': False}
    named = select(pc.id).where(pc.listed, pc.named_by_lineup_id.isnot(None))
    only_hidden = select(pc.id).where(pc.listed, pc.named_by_lineup_id.is_(None))
    wrote = db.session.execute(
        update(Channel)
        .where(Channel.lineup_place != LINEUP_PLACE_NAMED,
               Channel.provider_channel_id.in_(named))
        .values(lineup_place=LINEUP_PLACE_NAMED), execution_options=options).rowcount
    wrote += db.session.execute(
        update(Channel)
        .where(Channel.lineup_place != LINEUP_PLACE_HIDDEN,
               Channel.provider_channel_id.in_(only_hidden))
        .values(lineup_place=LINEUP_PLACE_HIDDEN, lineup_name=None, lineup_category=None,
                lineup_logo_url=None),
        execution_options=options).rowcount
    wrote += db.session.execute(
        update(Channel)
        # Spelled as the partial index ix_channels_lineup_place is (a bound value would
        # not match it), so SQLite reads the rows that hold a place and not the table.
        .where(text(f'channels.lineup_place != {LINEUP_PLACE_NONE}'),
               or_(Channel.provider_channel_id.is_(None),
                   Channel.provider_channel_id.notin_(select(pc.id).where(pc.listed))))
        .values(lineup_place=LINEUP_PLACE_NONE, lineup_name=None, lineup_category=None,
                lineup_logo_url=None),
        execution_options=options).rowcount
    wrote += db.session.execute(text(_COPY_SHOWN_SQL)).rowcount
    return wrote


def fold_changed() -> None:
    """The duplicate fold was recomputed: channels were made, merged or removed, rows came
    and went, accounts joined or left providers. Called at the end of
    duplicate_streams.recompute(), inside its transaction. Hands an account's lineup to the
    provider the account is now on, hides the repeated headings again where what the accounts
    call a stream moved (lineup_headings.py), then places every owner that has a lineup. One
    query when nobody has one. Does not commit."""
    if db.session.execute(select(ProviderLineup.id).limit(1)).first() is None:
        return
    joined = db.session.execute(
        select(ProviderLineup, Account.provider_id, Account.name)
        .join(Account, Account.id == ProviderLineup.owner_account_id)
        .where(Account.provider_id.isnot(None))).all()
    for lineup, provider_id, account_name in joined:
        _hand_to_provider(lineup, provider_id, account_name)
    _recheck_headings()
    for owner in owners_with_lineups():
        place(owner, in_fold=True)


def _recheck_headings() -> None:
    """Hide the repeated headings again in each lineup whose answer is old. The fold is what a
    sync, an account delete and an account that joins or leaves a provider all end in, and each
    can change the names a line is kept by. Places nothing and does not commit."""
    from .channel_hiding import load_rules
    rules = load_rules()
    limits = [int(r.pattern) for r in rules if r.target == HIDE_TARGET_LINEUP_REPEAT]
    if not limits:
        return
    for lineup in db.session.execute(select(ProviderLineup)).scalars().all():
        if lineup_headings.is_stale(lineup, limits[0]):
            before = lineup_headings.left_with_no_line(lineup)
            _hide_entries(lineup, rules)
            _say_no_line_left(lineup, before)


def _hand_to_provider(lineup: ProviderLineup, provider_id: int, account_name: str) -> None:
    was = owner_of(lineup)
    now = provider_owner(provider_id)
    _unplace([lineup.id])
    _leave_order(was, [lineup.id])
    lineup.owner_account_id, lineup.owner_provider_id = None, provider_id
    db.session.flush()
    _place_in_order(now, lineup.id)
    add_event(now, EVENT_HANDED_OVER,
              f'Lineup "{lineup.name}" belongs to the provider {owner_name(now)} now: '
              f'{account_name}, which owned it, joined that provider, so its stream ids are '
              "the provider's.", lineup_id=lineup.id)
    db.session.flush()
    source = db.session.get(EpgSource, lineup.epg_source_id) if lineup.epg_source_id else None
    if source is not None:
        guide_left_owner(source)


def _pointed_provider_channels():
    return select(ProviderLineupEntry.provider_channel_id)


def _register_pointer():
    """A provider channel an entry names is kept while the entry is: for a stream no
    subscription lists, the entry is all that names it (provider_channels.register_pointer())."""
    from . import provider_channels
    provider_channels.register_pointer(_pointed_provider_channels)


_register_pointer()


# ── The guide ─────────────────────────────────────────────────────────────────

def any_guided() -> bool:
    """Whether any enabled lineup names a guide: one query, asked once by a reader about to
    look up many channels."""
    return db.session.execute(
        select(ProviderLineup.id)
        .where(ProviderLineup.enabled, ProviderLineup.epg_source_id.isnot(None))
        .limit(1)).first() is not None


def guide_keys(pc_ids) -> dict:
    """{provider channel id: ((source id, guide id), ...)}: what the enabled lineups say
    each of these channels is called in the guide that goes with the lineup, in listing
    order and then file order, hidden entries left out (DESIGN-provider-lineups.md 8). One
    query; the caller chunks."""
    entry, lineup, order = ProviderLineupEntry, ProviderLineup, ProviderListingOrder
    out = {}
    for pc_id, source_id, guide_id in db.session.execute(
            select(entry.provider_channel_id, lineup.epg_source_id, entry.guide_id)
            .join(lineup, lineup.id == entry.lineup_id)
            .outerjoin(order, order.lineup_id == lineup.id)
            .where(entry.provider_channel_id.in_(list(pc_ids)), lineup.enabled,
                   lineup.epg_source_id.isnot(None), entry.hidden.is_(False),
                   entry.guide_id.isnot(None), entry.guide_id != '')
            .order_by(order.position, entry.position, entry.id)):
        keys = out.setdefault(pc_id, [])
        if (source_id, guide_id) not in keys:
            keys.append((source_id, guide_id))
    return {pc_id: tuple(keys) for pc_id, keys in out.items()}


def sources_deleted(source_ids) -> None:
    """EPG sources are being deleted: a lineup that named one as its guide names none. Its
    entries keep their guide ids, which mean something again when a guide is chosen. Called
    inside the delete's own unit. Does not commit."""
    ids = list(source_ids)
    if not ids:
        return
    db.session.execute(
        update(ProviderLineup).where(ProviderLineup.epg_source_id.in_(ids))
        .values(epg_source_id=None), execution_options={'synchronize_session': False})


def guide_left_owner(source: EpgSource) -> int:
    """This EPG source, or a lineup that names it as its guide, has just changed owner: a
    lineup whose owner is no longer the source's gives the guide up (_clean_source() lets a
    person choose only a source the lineup's owner owns), says so in its activity, and the
    channels it named owe a fresh choice of guide from the listings held. The source stays
    where it was moved: taking it along would change what every account reading it shows.
    Returns how many lineups gave it up. Does not commit."""
    from .epg_sources import owe_guide_resolve
    owned = (source.owner_provider_id, source.owner_account_id)
    lineups = [lu for lu in db.session.execute(select(ProviderLineup).where(
        ProviderLineup.epg_source_id == source.id)).scalars() if tuple(owner_of(lu)) != owned]
    for lineup in lineups:
        owner = owner_of(lineup)
        belongs = owner_name(Owner(*owned))
        lineup.epg_source_id = None
        add_event(owner, EVENT_EDITED,
                  f'Lineup "{lineup.name}" has no guide now: its guide, EPG source '
                  f'"{source.name}", belongs to {belongs}, and a lineup can only use a guide '
                  f'that belongs to {owner_name(owner)}. Its lines keep their guide ids, which '
                  'are used again when you choose a guide for it.',
                  lineup_id=lineup.id, extra={'changed': ['epg_source_id']})
        owe_guide_resolve(db.session.execute(
            select(ProviderLineupEntry.provider_channel_id)
            .where(ProviderLineupEntry.lineup_id == lineup.id,
                   ProviderLineupEntry.provider_channel_id.isnot(None)).distinct()).scalars())
    db.session.flush()
    return len(lineups)


# ── The refresh ───────────────────────────────────────────────────────────────

def parse_lines(streams) -> list:
    """The lines of a parsed playlist (accounts._parse_m3u_as_streams()) as entry fields, in
    file order. The stream id is taken from each URL by the one parse
    (accounts.url_provider_stream_id()); the rest of the URL, its host and login included,
    is dropped here and stored nowhere."""
    from .accounts import url_provider_stream_id
    out = []
    for stream in streams:
        attrs = stream.get('_attrs') or {}
        tags = {k: v for k, v in attrs.items() if k not in _COLUMN_ATTRS}
        out.append({
            'file_id': (attrs.get('CUID') or '').strip() or None,
            'stream_key': url_provider_stream_id(stream.get('_stream_url') or ''),
            'name': (stream.get('name') or '').strip()[:512] or '(no name)',
            'category': (stream.get('category_name') or '').strip()[:255] or None,
            'logo_url': (stream.get('stream_icon') or '').strip()[:2048] or None,
            'guide_id': (stream.get('epg_channel_id') or '').strip()[:255] or None,
            'tags': json.dumps(tags, sort_keys=True) if tags else None,
        })
    return out


def fetch_lines(url: str, timeout: int, cfg=None) -> list:
    """Fetch a lineup's file and parse it. No database work, so a caller's lock retry never
    downloads it twice. Raises on a failed fetch or on an answer that is no playlist."""
    from .accounts import _looks_like_m3u, _parse_m3u_as_streams, _request_headers
    log.info('Fetching lineup from %s', mask_url_path(url))
    resp = requests.get(url, timeout=timeout, headers=_request_headers(cfg))
    resp.raise_for_status()
    text = resp.content.decode('utf-8-sig', errors='replace').strip()
    if not _looks_like_m3u(text):
        raise ValueError(f'{mask_url_path(url)} did not send an M3U playlist. '
                         f'What it sent starts: {text[:200]!r}')
    return parse_lines(_parse_m3u_as_streams(text))


def _identities(rows, key_of):
    """Give each row its identity across refreshes: the file's own id for the line, else
    the stream, the category and the name; with the place among lines that share one, in
    file order, so a file that repeats a line keeps one entry per line."""
    seen = {}
    out = []
    for row in rows:
        base = key_of(row)
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.append((base, n))
    return out


def _text_key(line):
    return ('line', line['stream_key'], line['category'], line['name'])


def _line_key(line):
    if line['file_id']:
        return ('file', line['file_id'])
    return _text_key(line)


_ENTRY_FIELDS = ('file_id', 'stream_key', 'name', 'category', 'logo_url', 'guide_id', 'tags')


def store_lines(lineup: ProviderLineup, lines: list, force: bool = False) -> RefreshResult:
    """Replace a lineup's entries with the lines of its file, keeping the identity (and so
    the hide override and the first-seen time) of every line that is still there, then
    apply the hide rules and place. A file with no line, or with under COLLAPSE_SHARE of the
    lines held, is refused and nothing changes, unless `force`. Stamps the refresh. Does
    not commit."""
    now = datetime.utcnow()
    owner = owner_of(lineup)
    held = db.session.execute(
        select(func.count(ProviderLineupEntry.id))
        .where(ProviderLineupEntry.lineup_id == lineup.id)).scalar() or 0
    lineup.last_refresh_at = max(lineup.last_refresh_at or now, now)
    if not lines or (not force and held and len(lines) < held * COLLAPSE_SHARE):
        what = ('came back empty' if not lines else
                f'came back with {len(lines):,} channels and dividers, under half the '
                f'{held:,} it had')
        message = (f'The lineup {what}, which reads as a broken download and not as the '
                   'lineup changing. The channels from the refresh before are still in use.')
        lineup.last_status, lineup.last_error = LINEUP_REFRESH_REFUSED, message
        add_event(owner, EVENT_REFRESH_FAILED, f'Lineup "{lineup.name}" was not refreshed. '
                  f'{message}', lineup_id=lineup.id)
        return RefreshResult(LINEUP_REFRESH_REFUSED, len(lines), message=message)

    no_line_before = lineup_headings.left_with_no_line(lineup)
    entry = ProviderLineupEntry
    existing = db.session.execute(
        select(entry.id, entry.position, entry.hidden_override, entry.from_channel_id,
               *[getattr(entry, f) for f in _ENTRY_FIELDS])
        .where(entry.lineup_id == lineup.id).order_by(entry.position, entry.id)).all()
    have = dict(zip(_identities(existing, lambda r: _line_key(r._mapping)), existing))
    # An entry made from a channel row knows the file's own id only where the row's stream id
    # says it (add_from_account()), so until a refresh has given it one it is also found by
    # what the line says.
    made = [r for r in existing if r.from_channel_id is not None]
    by_line = dict(zip(_identities(made, lambda r: _text_key(r._mapping)), made)) if made else {}
    text_ids = _identities(lines, _text_key) if made else [None] * len(lines)
    by_id = {r.id: identity for identity, r in have.items()}
    direct = {identity for identity in _identities(lines, _line_key)} if made else ()
    fresh, changed, guide_moved, rekeyed = [], [], 0, {}
    for position, (identity, text_id, line) in enumerate(
            zip(_identities(lines, _line_key), text_ids, lines)):
        row = have.pop(identity, None)
        if row is None and text_id in by_line:
            other = by_line[text_id]
            # Never one another line of the file names by its id.
            if by_id[other.id] in have and by_id[other.id] not in direct:
                row = have.pop(by_id[other.id])
        if row is None:
            fresh.append({'lineup_id': lineup.id, 'position': position, 'hidden': False,
                          'first_seen_at': now, 'last_seen_at': now, **line})
            continue
        if row.position != position or any(getattr(row, f) != line[f] for f in _ENTRY_FIELDS):
            if row.guide_id != line['guide_id']:
                guide_moved += 1
                rekeyed[row.id] = (row.guide_id, line['guide_id'])
            changed.append({'b_id': row.id, 'b_position': position,
                            **{f'b_{f}': line[f] for f in _ENTRY_FIELDS}})
    table = entry.__table__
    options = {'synchronize_session': False}
    dropped = list(have.values())
    for chunk in chunked([r.id for r in dropped], 900):
        db.session.execute(delete(entry).where(entry.id.in_(chunk)), execution_options=options)
    for chunk in chunked(changed, 5000):
        db.session.execute(
            table.update().where(table.c.id == bindparam('b_id'))
            .values(position=bindparam('b_position'),
                    **{f: bindparam(f'b_{f}') for f in _ENTRY_FIELDS}), chunk)
    for chunk in chunked(fresh, 5000):
        db.session.execute(table.insert(), chunk)
    db.session.execute(update(entry).where(entry.lineup_id == lineup.id)
                       .values(last_seen_at=now), execution_options=options)

    lost = [r.name for r in dropped if r.hidden_override is not None]
    if lost:
        shown = join_labels([f'"{n}"' for n in lost[:_NAMED_IN_EVENT]])
        more = len(lost) - _NAMED_IN_EVENT
        add_event(owner, EVENT_OVERRIDE_LOST,
                  f'"{lineup.name}" no longer lists {counted(len(lost), "channel")} you had '
                  f'set to always show or always hide: {shown}'
                  + (f' and {more:,} more' if more > 0 else '') + '. That answer went with '
                  + plural(len(lost), 'it', 'them') + '.',
                  lineup_id=lineup.id, extra={'names': lost})
    lineup.last_status, lineup.last_error, lineup.last_success_at = LINEUP_REFRESH_OK, None, now
    db.session.flush()
    _hide_entries(lineup)
    _say_no_line_left(lineup, no_line_before)
    place(owner)
    db.session.flush()
    guide_waiting = 0
    if guide_moved and lineup.epg_source_id:
        guide_waiting = _move_rekeyed_listings(owner, lineup, rekeyed, guide_moved)
    channels = lineup.carried_count + lineup.uncarried_count
    message = (f'{counted(channels, "channel")}: {lineup.carried_count:,} on your accounts, '
               f'{lineup.uncarried_count:,} not'
               + (f', and {counted(lineup.no_id_count, "divider")}' if lineup.no_id_count else '')
               + '.')
    if lineup.entry_count and not lineup.carried_count:
        message += ' This list may be for a different provider.'
    add_event(owner, EVENT_REFRESHED, f'Lineup "{lineup.name}" refreshed. {message}',
              lineup_id=lineup.id,
              extra={'added': len(fresh), 'removed': len(dropped), 'changed': len(changed)})
    return RefreshResult(LINEUP_REFRESH_OK, len(lines), len(fresh), len(dropped), message,
                         guide_waiting=guide_waiting,
                         guide_source_id=lineup.epg_source_id if guide_waiting else None)


def _alert_source(lineup_id: int) -> str:
    return f'provider-lineup:{lineup_id}'


def _update_alert(lineup_id: int) -> None:
    """Raise or clear the lineup's standing alert from its last refresh."""
    from .accounts import _raise_or_resolve_standing_alert
    lineup = db.session.get(ProviderLineup, lineup_id)
    if lineup is None:
        return
    failed = bool(lineup.enabled and lineup.last_status in (LINEUP_REFRESH_FAILED,
                                                             LINEUP_REFRESH_REFUSED))
    body = ''
    if failed:
        from .tz_utils import format_local
        last = (f'Its last good refresh was {format_local(lineup.last_success_at)}.'
                if lineup.last_success_at else 'It has not had a good refresh yet.')
        body = (f'Lineup "{lineup.name}" ({owner_name(owner_of(lineup))}) could not be '
                f'refreshed: {lineup.last_error} {last} The channels from the refresh before are '
                'still in use. This alert clears itself at its next good refresh.')
    _raise_or_resolve_standing_alert(
        'PROVIDER_LINEUP_REFRESH_FAILED', source=_alert_source(lineup_id), active=failed,
        title=f'Lineup "{lineup.name}" was not refreshed' if failed else '', body=body)
    # A delete that committed while this was being raised has already cleared the lineup's
    # alerts (forget_jobs()), so one raised after it is cleared here or by nobody.
    if failed and db.session.execute(
            select(ProviderLineup.id).where(ProviderLineup.id == lineup_id)).first() is None:
        _raise_or_resolve_standing_alert('PROVIDER_LINEUP_REFRESH_FAILED',
                                         source=_alert_source(lineup_id), active=False)


def _move_rekeyed_listings(owner: Owner, lineup: ProviderLineup, rekeyed: dict,
                           lines: int) -> int:
    """A refresh changed the guide id of `rekeyed` ({entry id: (old id, new id)}): move the
    listings of the channels those entries name now, through the guide's own mover
    (epg_sources.lineup_keys_changed()), and say in the lineup's activity what moved and
    what follows at the guide's next refresh. Only an entry that gives its channel the id it
    reads (the first not hidden, guide_keys()) changes anything; a lineup that is switched
    off names no guide id at all. After the placement, which says which channel each entry
    names. Does not commit. Returns how many channels wait on the guide's next refresh, which
    the refresh that called this then starts (refresh_standalone())."""
    from . import epg_sources
    from .config import load_config
    source = db.session.get(EpgSource, lineup.epg_source_id)
    guide = f'EPG source "{source.name}"' if source is not None else 'its guide'
    changes = {}
    if lineup.enabled and source is not None:
        entry = ProviderLineupEntry
        for chunk in chunked(sorted(rekeyed), 900):
            for entry_id, pc_id, hidden in db.session.execute(
                    select(entry.id, entry.provider_channel_id, entry.hidden)
                    .where(entry.id.in_(chunk), entry.provider_channel_id.isnot(None))
                    .order_by(entry.position, entry.id)):
                if not hidden:
                    changes.setdefault(pc_id, rekeyed[entry_id])
        # Only the id a channel reads in this guide moves its listings: an earlier line, or
        # a lineup ahead of this one in the listing order, may name it something else.
        reads = {}
        for chunk in chunked(sorted(changes), 900):
            reads.update(guide_keys(chunk))
        changes = {pc_id: pair for pc_id, pair in changes.items()
                   if next((key for src, key in reads.get(pc_id, ()) if src == source.id),
                           None) == pair[1]}
    done = (epg_sources.lineup_keys_changed(
        source.id, changes, epg_sources.case_sensitive_matching(load_config()))
        if changes else {'moved': 0, 'waiting': 0, 'left': 0})
    later = done['waiting'] + done['left']
    detail = f'"{lineup.name}" changed the guide id of {counted(lines, "channel")}.'
    if done['moved']:
        detail += (f' The listings of {counted(done["moved"], "channel")} moved to the new '
                   f'id at once.')
    if not lineup.enabled:
        detail += ' The lineup is switched off, so it names no guide id and no listings move.'
    elif later:
        detail += (f' The listings of {counted(later, "channel")} follow when {guide} is '
                   + ('refreshed. It is switched off, so nothing refreshes it.'
                      if source is not None and not source.enabled else
                      'refreshed. ChannelBin asks for that refresh as soon as this one has '
                      'finished, and it waits its turn if something else is syncing.'))
    elif not done['moved']:
        detail += (f' No channel reads its guide id from those lines, or {guide} holds nothing '
                   f'for the new ids yet; its next refresh brings what there is.')
    add_event(owner, EVENT_GUIDE_IDS, detail, lineup_id=lineup.id,
              extra={'lines': lines, **done})
    return later if lineup.enabled else 0


def refresh(lineup_id: int, force: bool = False) -> Optional[RefreshResult]:
    """Refresh one lineup now: fetch its file, then replace its entries and place, in one
    commit. A failed fetch keeps the entries, stamps the reason and raises the lineup's
    alert, which a good refresh clears. The caller holds admission's sync ticket. None for
    a lineup that is gone, or whose account is being deleted."""
    from .accounts import account_being_deleted
    from .config import load_config
    lineup = db.session.get(ProviderLineup, lineup_id)
    if lineup is None:
        return None
    if account_being_deleted(lineup.owner_account_id):
        log.info('Refresh of lineup %d skipped: its account is being deleted', lineup_id)
        return None
    cfg = load_config()
    url = lineup.url
    # End the read before the download. Held open, the session would hand the store below
    # this same row as it stood before the fetch, without asking the database: a lineup
    # switched off, deleted or handed to a provider while its file was downloading was
    # stored and placed as if it had not been.
    db.session.rollback()
    lines, error = None, None
    try:
        lines = fetch_lines(url, cfg.get('sync', {}).get('request_timeout_seconds', 30), cfg)
    except (requests.RequestException, OSError, ValueError) as exc:
        # A fetch that failed or an answer that is no playlist: stored on the lineup and
        # alerted on, never raised into the job that asked.
        # The sentence is what the lineup, its alert and the Jobs tab show; the
        # exception's own text goes to the log (dev/changelog/2153).
        error = fetch_failure_sentence(exc, url)
        log.warning('Lineup %d: refresh failed: %s (%s)', lineup_id, error,
                    mask_account_urls_in_text(f'{type(exc).__name__}: {exc}', url))
    if error is not None:
        return _record_failure(lineup_id, error)

    @retry_on_locked()
    def _store_and_commit():
        current = db.session.get(ProviderLineup, lineup_id)
        # Asked again after the download: a delete of its account that began meanwhile is
        # taking the channels this would place.
        if current is None or account_being_deleted(current.owner_account_id):
            return None
        result = store_lines(current, lines, force=force)
        db.session.commit()
        return result

    result = _store_and_commit()
    if result is not None:
        _update_alert(lineup_id)
    return result


def _record_failure(lineup_id: int, error: str) -> Optional[RefreshResult]:
    """Stamp a refresh that did not happen on its lineup, in its activity and in its
    standing alert. The entries are untouched."""
    @retry_on_locked()
    def _stamp_and_commit():
        current = db.session.get(ProviderLineup, lineup_id)
        if current is None:
            return None
        now = datetime.utcnow()
        current.last_refresh_at = max(current.last_refresh_at or now, now)
        current.last_status, current.last_error = LINEUP_REFRESH_FAILED, error
        add_event(owner_of(current), EVENT_REFRESH_FAILED,
                  f'Lineup "{current.name}" was not refreshed: {error} The channels from '
                  'the refresh before are still in use.', lineup_id=lineup_id)
        db.session.commit()
        return RefreshResult(LINEUP_REFRESH_FAILED, message=error)

    result = _stamp_and_commit()
    if result is not None:
        _update_alert(lineup_id)
    return result


def _stamp_refreshing(lineup_id: int, on: bool) -> None:
    """Note on the row that its refresh runs, or has ended, so startup can tell one a restart cut
    off (take_cut_off()). Never moves `updated_at`: nothing about the lineup changed."""
    @retry_on_locked()
    def _stamp_and_commit():
        values = {'refresh_started_at': datetime.utcnow() if on else None,
                  'updated_at': ProviderLineup.updated_at}
        if not on:
            values['cut_off_in_row'] = 0
        ProviderLineup.query.filter_by(id=lineup_id).update(values, synchronize_session=False)
        db.session.commit()

    _stamp_and_commit()


def take_cut_off() -> list:
    """Startup's: the ids of the lineups whose refresh a restart cut off and that are to be
    refreshed again early (app/restart_resume.py). Clears their stamp. Commits."""
    from .restart_resume import MAX_CUT_OFF

    @retry_on_locked()
    def _take_and_commit():
        running = refreshing_ids()   # one whose missed job fired as the scheduler started
        found = [lu for lu in ProviderLineup.query.filter(ProviderLineup.refresh_started_at.isnot(None))
                 if lu.id not in running]
        for lineup in found:
            lineup.refresh_started_at = None
            lineup.cut_off_in_row += 1
        again = [lu.id for lu in found if lu.enabled and lu.cut_off_in_row < MAX_CUT_OFF]
        if found:
            db.session.commit()
        return again

    return _take_and_commit()


def refresh_standalone(app, lineup_id: int, ticket=None, force: bool = False):
    """One lineup's refresh on its own: its interval job, Refresh now, or a deferred retry.
    Returns the admission Refusal when it could not start (the caller decides where that
    goes), else None. A `ticket` already granted is used and released here."""
    if ticket is None:
        with app.app_context():
            lineup = db.session.get(ProviderLineup, lineup_id)
            if lineup is None:
                return None
            label = f'"{lineup.name}"'
            from .lineup_conversion import open_for_lineup
            if open_for_lineup(lineup_id) is not None:
                return None     # the conversion schedules its first refresh when it is done
        ticket = admission.try_start(admission.KIND_SYNC, label, what=_REFRESH_WHAT)
        if not ticket.granted:
            return ticket
    with _refreshing_lock:
        _refreshing.add(lineup_id)
    result = None
    try:
        with app.app_context():
            _stamp_refreshing(lineup_id, True)
            try:
                result = refresh(lineup_id, force=force)
            except Exception as exc:
                # The boundary of a background refresh: whatever stopped it after the fetch
                # (a write that could not be made) is logged, stamped on the lineup and
                # alerted on, since nobody is waiting on this thread to hear it.
                log.exception('Lineup %d: refresh stopped', lineup_id)
                db.session.rollback()
                _record_failure(lineup_id, 'ChannelBin could not store what the file held '
                                           f'({type(exc).__name__}). The log has the detail.')
            finally:
                _stamp_refreshing(lineup_id, False)
    finally:
        with _refreshing_lock:
            _refreshing.discard(lineup_id)
        admission.release(ticket)
    if result is not None and result.guide_waiting:
        try:
            _refresh_guide_for_new_ids(app, lineup_id, result)
        except Exception:  # noqa: BLE001 - the boundary of a background refresh, which is done
            log.exception('Lineup %d: its guide\'s refresh could not be started; the guide '
                          'refreshes at its own next time', lineup_id)
    return None


def _refresh_guide_for_new_ids(app, lineup_id: int, result: RefreshResult) -> None:
    """A lineup's refresh gave channels guide ids its guide holds no listings for yet: refresh
    that guide now and not at its own interval, up to 6 hours off, during which those
    channels go on showing the old id's listings (dev/changelog/2154). Once per lineup
    refresh that left ids waiting, after its sync ticket is back, through the one door a
    refresh outside a sync uses: admission is asked there, and a refusal waits its turn."""
    from .accounts import start_source_refresh
    with app.app_context():
        source = db.session.get(EpgSource, result.guide_source_id)
        if source is None or not source.enabled:
            log.info('Lineup %d: %d channel(s) wait on new guide ids, and its guide is %s, '
                     'so nothing was refreshed', lineup_id, result.guide_waiting,
                     'gone' if source is None else 'switched off')
            return
        started, message = start_source_refresh(app, source.id)
        log.info('Lineup %d: %d channel(s) have guide ids "%s" holds no listings for yet. %s',
                 lineup_id, result.guide_waiting, source.name, message)


def refreshing_ids() -> frozenset:
    """The lineups this process is refreshing right now, for the pages' Refreshing chip."""
    with _refreshing_lock:
        return frozenset(_refreshing)


def start_refresh(app, lineup_id: int, force: bool = False) -> tuple:
    """Refresh one lineup now, in the background: Refresh now, and the refresh a new or
    re-pointed lineup gets at once. Returns (started, message for the user). Admission is
    asked here, in the request, so a refusal can be answered; a refused refresh waits and
    says what it waits behind, except a forced one, which says to try again."""
    lineup = db.session.get(ProviderLineup, lineup_id)
    if lineup is None:
        return False, 'That lineup no longer exists.'
    name = lineup.name
    from .lineup_conversion import open_for_lineup
    if open_for_lineup(lineup_id) is not None:
        return False, f'"{name}" is still being set up. Refresh it once that has finished.'
    from .accounts import account_being_deleted
    if account_being_deleted(lineup.owner_account_id):
        return False, f'"{name}" was not refreshed. Its account is being deleted.'
    ticket = admission.try_start(admission.KIND_SYNC, f'"{name}"', what=_REFRESH_WHAT)
    if not ticket.granted:
        reason = f'{ticket.reason[0].upper()}{ticket.reason[1:]}'
        if force:
            return False, (f'{reason}, so the forced refresh of "{name}" did not start. Try '
                           'again once that has finished.')
        from .scheduler import defer_provider_lineup_refresh
        from .tz_utils import format_local
        when = defer_provider_lineup_refresh(lineup_id, ticket.reason)
        later = (f'It will start at {format_local(when)}.' if when
                 else 'Use Refresh now again once that has finished.')
        return False, f'{reason}, so the refresh of "{name}" waits. {later}'
    # Marked before the thread starts, so the page the request redraws says it is running;
    # refresh_standalone() marks it again and clears it when it ends.
    with _refreshing_lock:
        _refreshing.add(lineup_id)
    try:
        threading.Thread(target=refresh_standalone, args=(app, lineup_id),
                         kwargs={'ticket': ticket, 'force': force}, daemon=True,
                         name=f'provider-lineup-refresh-{lineup_id}').start()
    except RuntimeError:
        with _refreshing_lock:
            _refreshing.discard(lineup_id)
        admission.release(ticket)
        raise
    if force:
        return True, f'Refreshing "{name}" now, keeping what it sends however much smaller it is.'
    return True, f'Refreshing "{name}" now.'


def next_refresh_at(lineup: ProviderLineup) -> Optional[datetime]:
    """When the lineup is next due by its own interval; None when it is off."""
    if not lineup.enabled:
        return None
    since = lineup.last_refresh_at or lineup.created_at or datetime.utcnow()
    return since + timedelta(hours=lineup.refresh_interval_hours)


# ── Views ─────────────────────────────────────────────────────────────────────

def lineup_view(lineup: ProviderLineup, sources=None) -> dict:
    from .fmt_utils import iso_or_none
    source = (sources or {}).get(lineup.epg_source_id) if lineup.epg_source_id else None
    return {
        'id': lineup.id, 'name': lineup.name, 'url': mask_url_path(lineup.url),
        'enabled': bool(lineup.enabled),
        'refresh_interval_hours': lineup.refresh_interval_hours,
        'epg_source_id': lineup.epg_source_id, 'epg_source_name': source,
        'last_refresh_at': iso_or_none(lineup.last_refresh_at),
        'last_success_at': iso_or_none(lineup.last_success_at),
        'last_status': lineup.last_status, 'last_error': lineup.last_error,
        'lines': lineup.entry_count, 'streams_carried': lineup.carried_count,
        'streams_uncarried': lineup.uncarried_count, 'lines_without_id': lineup.no_id_count,
    }


def owner_view(owner: Owner) -> dict:
    """An owner's listing order, lineups and switches, for its card. A fixed number of
    queries whatever it holds."""
    lineups = {lu.id: lu for lu in lineups_of(owner)}
    source_ids = {lu.epg_source_id for lu in lineups.values() if lu.epg_source_id}
    sources = dict(db.session.execute(
        select(EpgSource.id, EpgSource.name).where(EpgSource.id.in_(source_ids))).all()) \
        if source_ids else {}
    order = []
    for row in _order_rows(owner):
        if row.entry == LISTING_ORDER_LINEUP:
            if row.lineup_id not in lineups:
                continue
            order.append({'order_id': row.id, 'entry': row.entry, 'position': row.position,
                          'lineup': lineup_view(lineups[row.lineup_id], sources)})
        elif row.entry == LISTING_ORDER_OWN_LISTS:
            order.append({'order_id': row.id, 'entry': row.entry, 'position': row.position,
                          'lineup': None})
        else:
            log.warning('Listing order row %d has an unknown entry %r', row.id, row.entry)
    return {'order': order, 'switches': switches(owner)}


def entries_view(lineup: ProviderLineup, offset: int = 0, limit: int = 500) -> dict:
    """A page of a lineup's lines in file order, each with the state a person reads: on a
    subscription, on none, or no stream id. Two queries."""
    entry = ProviderLineupEntry
    limit = max(1, min(int(limit), 2000))
    offset = max(0, int(offset))
    rows = db.session.execute(
        select(entry).where(entry.lineup_id == lineup.id)
        .order_by(entry.position, entry.id).offset(offset).limit(limit)).scalars().all()
    total = db.session.execute(
        select(func.count(entry.id)).where(entry.lineup_id == lineup.id)).scalar() or 0
    out = []
    for e in rows:
        if not e.stream_key:
            state = ENTRY_NO_ID
        elif e.carried is None:
            state = ENTRY_UNPLACED
        elif e.carried:
            state = ENTRY_CARRIED
        else:
            state = ENTRY_UNCARRIED
        out.append({'id': e.id, 'position': e.position, 'name': e.name, 'category': e.category,
                    'logo_url': e.logo_url, 'guide_id': e.guide_id, 'stream_id': e.stream_key,
                    'provider_channel_id': e.provider_channel_id, 'state': state,
                    'hidden': bool(e.hidden), 'hidden_reason': e.hidden_reason,
                    'hidden_override': e.hidden_override,
                    'tags': json.loads(e.tags) if e.tags else {}})
    return {'total': total, 'offset': offset, 'entries': out}


def events_view(lineup_id: int, limit: int = 100) -> list:
    from .fmt_utils import iso_or_none
    rows = db.session.execute(
        select(ProviderLineupEvent).where(ProviderLineupEvent.lineup_id == lineup_id)
        .order_by(ProviderLineupEvent.created_at.desc(), ProviderLineupEvent.id.desc())
        .limit(limit)).scalars()
    return [{'kind': e.kind, 'detail': e.detail, 'at': iso_or_none(e.created_at)} for e in rows]
