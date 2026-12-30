"""What a person sees of lineups: an owner's lineup rows (a provider's card, an account's
page), a lineup's page and one category's page (mockup 101, dev/changelog/2051,
DESIGN-provider-lineups.md 7.3, 7.4).

Read-only, and a fixed number of queries per page however many lineups, lines or providers
there are. Every write goes through app/provider_lineups.py; the routes are in
app/routes/providers.py.

The words are mockup 101's: a lineup counts channels (distinct streams, as the stored counts
do), never lines; a line with no stream id is a divider, not a channel; "on your accounts" is
a channel a sync lists, which is what plays.
"""
import json
import logging

from sqlalchemy import case, func, or_, select

from . import db
from .database import (Account, Channel, EpgSource, Provider, ProviderChannel, ProviderLineup,
                       ProviderLineupEntry, ProviderLineupEvent, ProviderListingOrder,
                       LINEUP_REFRESH_FAILED, LINEUP_REFRESH_OK, LINEUP_REFRESH_REFUSED,
                       LISTING_ORDER_LINEUP, LISTING_ORDER_OWN_LISTS)
from .account_stats import lineup_totals
from .account_stats_view import fmt_hours
from .db_utils import LIKE_ESCAPE, chunked, contains_pattern
from .tz_utils import full_date_label
from .url_utils import mask_url_path
from . import provider_lineups as pl
from .lineup_conversion import open_for_lineup, open_lineup_ids, report_for, words

log = logging.getLogger(__name__)

#: What a lineup is doing, one chip each (lineup_state()). NEW is its first refresh running;
#: WAITING is no refresh yet and none running (put off behind other work, or a restart came
#: first). SETUP is an account still being turned into it (app/lineup_conversion.py): it cannot
#: be refreshed or deleted until that is done. The templates compare against the LINEUP_STATE Jinja global, built from STATES.
STATE_OK = 'ok'
STATE_OFF = 'off'
STATE_NEW = 'new'
STATE_WAITING = 'waiting'
STATE_REFRESHING = 'refreshing'
STATE_FAILED = 'failed'
STATE_REFUSED = 'refused'
STATE_SETUP = 'setup'
STATES = {name[len('STATE_'):]: value for name, value in dict(globals()).items()
          if name.startswith('STATE_') and isinstance(value, str)}
#: Activity's chips: each event kind is under exactly one (tests/test_lineup_screens.py
#: holds every kind in provider_lineups.EVENT_KINDS to a chip).
ACTIVITY_REFRESH = 'refresh'
ACTIVITY_CHANNELS = 'channels'
ACTIVITY_HIDING = 'hiding'
ACTIVITY_CHANGE = 'change'
ACTIVITY_OF_KIND = {
    pl.EVENT_REFRESHED: ACTIVITY_REFRESH,
    pl.EVENT_REFRESH_FAILED: ACTIVITY_REFRESH,
    pl.EVENT_GUIDE_IDS: ACTIVITY_REFRESH,
    pl.EVENT_CAME_BACK: ACTIVITY_CHANNELS,
    pl.EVENT_LEFT: ACTIVITY_CHANNELS,
    pl.EVENT_OVERRIDE_LOST: ACTIVITY_HIDING,
    pl.EVENT_ENTRY_OVERRIDE: ACTIVITY_HIDING,
    pl.EVENT_NO_LINE_LEFT: ACTIVITY_HIDING,
    pl.EVENT_ADDED: ACTIVITY_CHANGE,
    pl.EVENT_EDITED: ACTIVITY_CHANGE,
    pl.EVENT_ENABLED: ACTIVITY_CHANGE,
    pl.EVENT_DISABLED: ACTIVITY_CHANGE,
    pl.EVENT_MOVED: ACTIVITY_CHANGE,
    pl.EVENT_SWITCH: ACTIVITY_CHANGE,
    pl.EVENT_HANDED_OVER: ACTIVITY_CHANGE,
    pl.EVENT_CONVERTED: ACTIVITY_CHANGE,
}
#: (key, chip label, what it lists), in the chips' order.
ACTIVITY_CHIPS = (
    (ACTIVITY_REFRESH, 'Refreshes', 'Refreshes, failed ones included.'),
    (ACTIVITY_CHANNELS, 'Channels', 'Its channels coming onto and leaving your accounts.'),
    (ACTIVITY_HIDING, 'Hiding', 'Channels set to always show or always hide.'),
    (ACTIVITY_CHANGE, 'Changes', 'Changes you made.'),
)
#: How many activity rows the page lists.
ACTIVITY_LIMIT = 200

#: What a search or a chip lists under a category's row on a lineup's page.
FIND_PER_CATEGORY = 10
#: The /api/user-prefs key a category page's Columns saves under, one for every lineup.
CATEGORY_COLUMNS_PREF = 'lineup_category_columns'


def lineup_state(lineup: ProviderLineup, refreshing, converting=()) -> str:
    """The one state a lineup's chip, its row and its page's banner say. `refreshing` is
    provider_lineups.refreshing_ids(), `converting` lineup_conversion.open_lineup_ids()."""
    if lineup.id in converting:
        return STATE_SETUP
    if not lineup.enabled:
        return STATE_OFF
    if lineup.id in refreshing:
        return STATE_REFRESHING if lineup.last_status is not None else STATE_NEW
    if lineup.last_status is None:
        return STATE_WAITING
    if lineup.last_status == LINEUP_REFRESH_OK:
        return STATE_OK
    if lineup.last_status == LINEUP_REFRESH_FAILED:
        return STATE_FAILED
    if lineup.last_status == LINEUP_REFRESH_REFUSED:
        return STATE_REFUSED
    log.warning('Lineup %d has an unknown refresh status %r; shown as failed',
                lineup.id, lineup.last_status)
    return STATE_FAILED


def _owner_key(owner: pl.Owner) -> str:
    return f'p:{owner.provider_id}' if owner.provider_id is not None else f'a:{owner.account_id}'


def _api_base(owner: pl.Owner) -> str:
    return (f'/api/providers/{owner.provider_id}' if owner.provider_id is not None
            else f'/api/accounts/{owner.account_id}')


def _category_counts(lineup_ids) -> dict:
    """{lineup id: (categories, channels not hidden, entries set by hand)}: one query."""
    if not lineup_ids:
        return {}
    e = ProviderLineupEntry
    rows = db.session.execute(
        select(e.lineup_id,
               func.count(func.distinct(func.coalesce(e.category, ''))),
               func.count(func.distinct(case((e.hidden.is_(False), e.stream_key)))),
               func.sum(case((e.hidden_override.isnot(None), 1), else_=0)))
        .where(e.lineup_id.in_(sorted(lineup_ids))).group_by(e.lineup_id))
    return {lid: (cats, shown, by_hand or 0) for lid, cats, shown, by_hand in rows}


def _outside_counts(owners) -> dict:
    """{owner: how many of its channels no enabled lineup lists}: one query per kind of
    owner. A provider's are its provider channels that are carried and not listed; an
    account's, the provider channels of its own rows."""
    out = {}
    pids = sorted(o.provider_id for o in owners if o.provider_id is not None)
    aids = sorted(o.account_id for o in owners if o.account_id is not None)
    pc = ProviderChannel
    if pids:
        for pid, n in db.session.execute(
                select(pc.provider_id, func.count(pc.id))
                .where(pc.provider_id.in_(pids), pc.carried.is_(True), pc.listed.is_(False),
                       pc.merged_into_id.is_(None))
                .group_by(pc.provider_id)):
            out[pl.provider_owner(pid)] = n
    if aids:
        for aid, n in db.session.execute(
                select(Channel.account_id, func.count(func.distinct(pc.id)))
                .join(pc, pc.id == Channel.provider_channel_id)
                .where(Channel.account_id.in_(aids), pc.carried.is_(True),
                       pc.listed.is_(False))
                .group_by(Channel.account_id)):
            out[pl.account_owner(aid)] = n
    return out


def _lineup_row(lineup: ProviderLineup, counts: tuple, sources: dict, refreshing,
                converting=()) -> dict:
    cats, shown, by_hand = counts
    channels = (lineup.carried_count or 0) + (lineup.uncarried_count or 0)
    return {
        'id': lineup.id, 'name': lineup.name, 'state': lineup_state(lineup, refreshing, converting),
        'enabled': bool(lineup.enabled),
        'channels': channels, 'carried': lineup.carried_count or 0,
        'uncarried': lineup.uncarried_count or 0, 'dividers': lineup.no_id_count or 0,
        'categories': cats, 'hidden': max(0, channels - shown), 'set_by_hand': by_hand,
        'guide': sources.get(lineup.epg_source_id) if lineup.epg_source_id else None,
        'refreshed_at': lineup.last_success_at, 'tried_at': lineup.last_refresh_at,
        'last_error': lineup.last_error, 'interval': lineup.refresh_interval_hours,
        'next_at': pl.next_refresh_at(lineup), 'created_at': lineup.created_at,
        # Every channel it lists is on none of the owner's accounts: a list for another
        # provider, most likely.
        'no_match': bool(channels and not lineup.carried_count),
    }


def owner_cards(owners, names=None) -> dict:
    """{owner: card} for every owner given: its listing order as rows (each lineup, and the
    slot for its accounts' own lists), its switches, and how many of its channels no lineup
    lists. A fixed number of queries however many owners and lineups. `names` is {owner:
    name} when the caller has them."""
    owners = list(owners)
    if not owners:
        return {}
    pids = sorted(o.provider_id for o in owners if o.provider_id is not None)
    aids = sorted(o.account_id for o in owners if o.account_id is not None)
    lu, order = ProviderLineup, ProviderListingOrder
    lineups = list(db.session.execute(select(lu).where(or_(
        lu.owner_provider_id.in_(pids), lu.owner_account_id.in_(aids)))).scalars())
    by_id = {x.id: x for x in lineups}
    orders = list(db.session.execute(select(order).where(or_(
        order.provider_id.in_(pids), order.account_id.in_(aids)))
        .order_by(order.position)).scalars())
    source_ids = sorted({x.epg_source_id for x in lineups if x.epg_source_id})
    sources = dict(db.session.execute(
        select(EpgSource.id, EpgSource.name).where(EpgSource.id.in_(source_ids))).all()) \
        if source_ids else {}
    counts = _category_counts(by_id)
    refreshing = pl.refreshing_ids()
    converting = open_lineup_ids() if by_id else frozenset()
    in_force = {pl.owner_of(x) for x in lineups if x.enabled and x.entry_count}
    outside = _outside_counts([o for o in owners if o in in_force])
    if names is None:
        names = {}
        if pids:
            names.update({pl.provider_owner(i): n for i, n in db.session.execute(
                select(Provider.id, Provider.name).where(Provider.id.in_(pids)))})
        if aids:
            names.update({pl.account_owner(i): n for i, n in db.session.execute(
                select(Account.id, Account.name).where(Account.id.in_(aids)))})
    switch_rows = {}
    if pids:
        switch_rows.update({pl.provider_owner(i): {pl.SWITCH_SHOW_OUTSIDE: bool(a),
                                                   pl.SWITCH_SHOW_UNCARRIED: bool(b)}
                            for i, a, b in db.session.execute(
                                select(Provider.id, Provider.show_outside_lineups,
                                       Provider.show_uncarried).where(Provider.id.in_(pids)))})
    if aids:
        switch_rows.update({pl.account_owner(i): {pl.SWITCH_SHOW_OUTSIDE: bool(a)}
                            for i, a in db.session.execute(
                                select(Account.id, Account.show_outside_lineups)
                                .where(Account.id.in_(aids)))})
    owned = {}
    for sid, sname, spid, said in db.session.execute(
            select(EpgSource.id, EpgSource.name, EpgSource.owner_provider_id,
                   EpgSource.owner_account_id)
            .where(or_(EpgSource.owner_provider_id.in_(pids),
                       EpgSource.owner_account_id.in_(aids)))
            .order_by(func.lower(EpgSource.name))):
        owned.setdefault(pl.Owner(spid, said), []).append({'id': sid, 'name': sname})
    out = {}
    for owner in owners:
        rows = []
        for r in orders:
            if (r.provider_id, r.account_id) != (owner.provider_id, owner.account_id):
                continue
            if r.entry == LISTING_ORDER_LINEUP:
                if r.lineup_id not in by_id:
                    continue
                row = _lineup_row(by_id[r.lineup_id], counts.get(r.lineup_id, (0, 0, 0)),
                                  sources, refreshing, converting)
                rows.append({'order_id': r.id, 'own': False, **row})
            elif r.entry == LISTING_ORDER_OWN_LISTS:
                rows.append({'order_id': r.id, 'own': True})
            else:
                log.warning('Listing order row %d has an unknown entry %r', r.id, r.entry)
        for i, row in enumerate(rows):
            row['place'], row['first'], row['last'] = i + 1, i == 0, i == len(rows) - 1
        out[owner] = {
            'key': _owner_key(owner), 'api': _api_base(owner),
            'kind': 'provider' if owner.provider_id is not None else 'account',
            'id': owner.provider_id if owner.provider_id is not None else owner.account_id,
            'name': names.get(owner, ''),
            'rows': rows, 'lineups': [r for r in rows if not r['own']],
            'switches': switch_rows.get(owner, {}),
            'in_force': owner in in_force, 'outside': outside.get(owner, 0),
            'uncarried': sum(r['uncarried'] for r in rows if not r['own'] and r['enabled']),
            # The EPG sources a lineup of it may name as its guide (_clean_source()).
            'sources': owned.get(owner, []),
        }
    return out


def owner_card(owner: pl.Owner, name: str = None) -> dict:
    return owner_cards([owner], {owner: name} if name is not None else None)[owner]


# ── A lineup's page ──────────────────────────────────────────────────────────────

def categories(lineup_id: int) -> list:
    """A lineup's categories in its own order (where each first appears), each with its
    counts: channels (distinct streams), the ones on and not on the owner's accounts,
    hidden ones, and dividers. One query."""
    e = ProviderLineupEntry
    key = func.coalesce(e.category, '')
    rows = db.session.execute(
        select(key, func.min(e.position),
               func.count(func.distinct(e.stream_key)),
               func.count(func.distinct(case((e.carried.is_(True), e.stream_key)))),
               func.count(func.distinct(case((e.carried.is_(False), e.stream_key)))),
               func.count(func.distinct(case((e.hidden.is_(False), e.stream_key)))),
               func.count(func.distinct(case(((e.hidden.is_(False)) & (e.carried.is_(False)),
                                              e.stream_key)))),
               func.sum(case((e.stream_key.is_(None), 1), else_=0)))
        .where(e.lineup_id == lineup_id).group_by(key).order_by(func.min(e.position)))
    out = []
    for name, _first, channels, carried, uncarried, shown, shown_unc, dividers in rows:
        out.append({'name': name, 'channels': channels, 'carried': carried,
                    'uncarried': uncarried, 'hidden': max(0, channels - shown),
                    'uncarried_shown': shown_unc, 'dividers': dividers or 0})
    return out


def multi_category_count(lineup_id: int) -> int:
    """How many of a lineup's channels it lists in more than one category. One query."""
    e = ProviderLineupEntry
    per = (select(e.stream_key).where(e.lineup_id == lineup_id, e.stream_key.isnot(None))
           .group_by(e.stream_key)
           .having(func.count(func.distinct(func.coalesce(e.category, ''))) > 1)).subquery()
    return db.session.execute(select(func.count()).select_from(per)).scalar() or 0


def activity(lineup_id: int, limit: int = ACTIVITY_LIMIT) -> list:
    """The lineup's activity, newest first, each row under one of ACTIVITY_CHIPS."""
    ev = ProviderLineupEvent
    out = []
    for e in db.session.execute(
            select(ev).where(ev.lineup_id == lineup_id)
            .order_by(ev.created_at.desc(), ev.id.desc()).limit(limit)).scalars():
        group = ACTIVITY_OF_KIND.get(e.kind)
        if group is None:
            log.warning('Lineup event %d has an unknown kind %r; listed as a change', e.id, e.kind)
            group = ACTIVITY_CHANGE
        out.append({'kind': e.kind, 'group': group, 'detail': e.detail, 'at': e.created_at,
                    'problem': e.kind == pl.EVENT_REFRESH_FAILED})
    return out


def lineup_page(lineup: ProviderLineup) -> dict:
    """Everything a lineup's page draws, but a category's channels."""
    owner = pl.owner_of(lineup)
    card = owner_card(owner)
    row = next((r for r in card['lineups'] if r['id'] == lineup.id), None)
    if row is None:
        # In no listing order: a lineup is placed in one when it is added, so this is a
        # defect, and the page still draws from the lineup itself.
        log.warning('Lineup %d is in no listing order', lineup.id)
        source = db.session.get(EpgSource, lineup.epg_source_id) if lineup.epg_source_id else None
        row = _lineup_row(lineup, _category_counts([lineup.id]).get(lineup.id, (0, 0, 0)),
                          {lineup.epg_source_id: source.name} if source else {},
                          pl.refreshing_ids(), open_lineup_ids())
    others = [r for r in card['lineups'] if r['id'] != lineup.id]
    in_use = [r for r in others if r['enabled']]
    return {
        'lineup': lineup, 'row': row, 'owner': card, 'owner_name': card['name'],
        'others': others,
        # Turning this one off or deleting it brings these back into search, when it is the
        # owner's only lineup in use.
        'last_one_outside': (card['outside'] if not in_use and card['in_force'] else 0),
        'multi': multi_category_count(lineup.id),
        'uncarried_shown': db.session.execute(
            select(func.count(func.distinct(ProviderLineupEntry.stream_key)))
            .where(ProviderLineupEntry.lineup_id == lineup.id,
                   ProviderLineupEntry.hidden.is_(False),
                   ProviderLineupEntry.carried.is_(False))).scalar() or 0,
        'set_by_hand': row['set_by_hand'],
        'guides': card['sources'],
        'masked_url': mask_url_path(lineup.url),
        **_once_an_account(lineup, row),
    }


def _once_an_account(lineup: ProviderLineup, row: dict) -> dict:
    """For a lineup made from an account (app/lineup_conversion.py): where that is while it is
    still going on, its report once done, and the usage counted on the account before."""
    conv = open_for_lineup(lineup.id) if row['state'] == STATE_SETUP else None
    return {'setup_words': words(conv) if conv is not None else None,
            'report': report_for(lineup.id),
            'old_usage': _old_usage(lineup.id)}


def _old_usage(lineup_id: int):
    u = lineup_totals([lineup_id]).get(lineup_id)
    if u is None:
        return None
    return {'span': (full_date_label(u['first']) if u['first'] == u['last'] else
                     f"{full_date_label(u['first'])} to {full_date_label(u['last'])}"),
            'cells': [('Recorded', fmt_hours(u['capture_seconds'])),
                      ('Health checks', f"{u['checks_passed'] + u['checks_failed']:,}"),
                      ('Checks passed', '-' if u['pass_rate'] is None else f"{u['pass_rate']:.0f}%"),
                      ('Watched on IPTV Output', fmt_hours(u['output_seconds']))]}


def find(lineup_id: int, q: str, chip: str, per: int = FIND_PER_CATEGORY) -> list:
    """What a search or a chip on a lineup's Channels tab finds, by category in the lineup's
    order: [{'category', 'total', 'hits': [entry, ...]}], at most `per` hits each. `chip` is
    'all' (every channel not hidden), 'uncarried' (not hidden and on none of the accounts)
    or 'hidden'. Dividers are never found."""
    e = ProviderLineupEntry
    where = [e.lineup_id == lineup_id, e.stream_key.isnot(None)]
    if chip == 'hidden':
        where.append(e.hidden.is_(True))
    elif chip == 'uncarried':
        where += [e.hidden.is_(False), e.carried.is_(False)]
    elif chip == 'all':
        where.append(e.hidden.is_(False))
    else:
        raise ValueError(f'Unknown chip {chip!r}.')
    q = (q or '').strip()
    if q:
        # Typed text is matched as text: a % or _ in it is not a wildcard.
        where.append(func.lower(e.name).like(contains_pattern(q.lower()), escape=LIKE_ESCAPE))
    # At most `per` rows of each category leave the database, however long the lineup is;
    # categories come in the order of their first row found.
    cat = func.coalesce(e.category, '')
    ranked = (select(e.id, e.position, e.name, e.category, e.logo_url, e.stream_key,
                     e.provider_channel_id, e.carried, e.hidden, e.hidden_reason,
                     e.hidden_override,
                     func.row_number().over(partition_by=cat, order_by=(e.position, e.id))
                     .label('rn'),
                     func.count().over(partition_by=cat).label('total'),
                     func.min(e.position).over(partition_by=cat).label('first'))
              .where(*where).subquery())
    rows = db.session.execute(select(ranked).where(ranked.c.rn <= per)
                              .order_by(ranked.c.first, ranked.c.position, ranked.c.id)).all()
    by_cat, order, totals = {}, [], {}
    for r in rows:
        key = r.category or ''
        if key not in by_cat:
            by_cat[key] = []
            order.append(key)
            totals[key] = r.total
        by_cat[key].append(r)
    carriers = _carriers([r.provider_channel_id for r in rows if r.provider_channel_id])
    return [{'category': key, 'total': totals[key],
             'hits': [_entry_view(r, carriers) for r in by_cat[key]]} for key in order]


# ── A category's page ────────────────────────────────────────────────────────────

def _carriers(pc_ids) -> dict:
    """{provider channel id: (lead channel id, [account id, ...])}, for the "On accounts"
    column and the channel's link: two queries per 900."""
    out = {}
    ids = sorted(set(pc_ids))
    for chunk in chunked(ids, 900):
        for pc_id, lead in db.session.execute(
                select(ProviderChannel.id, ProviderChannel.lead_channel_id)
                .where(ProviderChannel.id.in_(chunk))):
            out[pc_id] = (lead, [])
        for pc_id, account_id in db.session.execute(
                select(Channel.provider_channel_id, Channel.account_id).distinct()
                .where(Channel.provider_channel_id.in_(chunk))
                .order_by(Channel.provider_channel_id, Channel.account_id)):
            if pc_id in out:
                out[pc_id][1].append(account_id)
    return out


def _entry_view(r, carriers: dict) -> dict:
    lead, accounts = carriers.get(r.provider_channel_id, (None, [])) \
        if r.provider_channel_id else (None, [])
    if not r.stream_key:
        state = pl.ENTRY_NO_ID
    elif r.carried is None:
        state = pl.ENTRY_UNPLACED
    elif r.carried:
        state = pl.ENTRY_CARRIED
    else:
        state = pl.ENTRY_UNCARRIED
    if lead and state == pl.ENTRY_CARRIED:
        url = f'/channels/{lead}'
    elif r.provider_channel_id:
        url = f'/channels/provider/{r.provider_channel_id}'
    else:
        url = ''
    return {'id': r.id, 'pos': r.position, 'name': r.name, 'logo': r.logo_url or '',
            'sid': r.stream_key or '', 'state': state, 'hidden': bool(r.hidden),
            'why': r.hidden_reason or '', 'set': r.hidden_override,
            'accounts': accounts if state == pl.ENTRY_CARRIED else [], 'url': url}


def line_tags(raw) -> list:
    """A line's tags as [key, value] pairs in key order, as its file wrote them: the
    attributes of the line that have no column of their own. No key means anything here."""
    try:
        tags = json.loads(raw) if raw else {}
    except ValueError:
        return []
    if not isinstance(tags, dict):
        return []
    return [[str(k), '' if v is None else str(v)] for k, v in sorted(tags.items())]


def category_page(lineup: ProviderLineup, name: str) -> dict | None:
    """One category's lines in the lineup's order, for its page; None when the lineup has no
    such category. Each line carries what the page's chips, its search and its menu read;
    the page pages through them itself. A fixed number of queries per 900 channels."""
    e = ProviderLineupEntry
    cat = func.coalesce(e.category, '')
    rows = db.session.execute(
        select(e.id, e.position, e.name, e.category, e.logo_url, e.stream_key, e.guide_id,
               e.provider_channel_id, e.carried, e.hidden, e.hidden_reason, e.hidden_override,
               e.tags)
        .where(e.lineup_id == lineup.id, cat == name).order_by(e.position, e.id)).all()
    if not rows:
        return None
    carriers = _carriers([r.provider_channel_id for r in rows if r.provider_channel_id])
    # The other categories each channel is in, for "Also in".
    keys = sorted({r.stream_key for r in rows if r.stream_key})
    also = {}
    for chunk in chunked(keys, 900):
        for key, other, _first in db.session.execute(
                select(e.stream_key, cat, func.min(e.position))
                .where(e.lineup_id == lineup.id, e.stream_key.in_(chunk), cat != name)
                .group_by(e.stream_key, cat).order_by(e.stream_key, func.min(e.position))):
            also.setdefault(key, []).append(other)
    entries = []
    for r in rows:
        v = _entry_view(r, carriers)
        v['guide_id'] = r.guide_id or ''
        v['tags'] = line_tags(r.tags)
        v['also'] = also.get(r.stream_key, []) if r.stream_key else []
        entries.append(v)
    channels = [x for x in entries if x['state'] != pl.ENTRY_NO_ID]
    keys_all = {x['sid'] for x in channels}
    shown = {x['sid'] for x in channels if not x['hidden']}
    uncarried = {x['sid'] for x in channels if x['state'] == pl.ENTRY_UNCARRIED}
    # `uncarried` counts what the chip of that name lists (shown ones), `not_carried` all of
    # them, which is what the page's sentence says.
    return {'name': name, 'entries': entries,
            'channels': len(keys_all),
            'uncarried': len(uncarried & shown),
            'not_carried': len(uncarried),
            'hidden': len(keys_all - shown),
            'dividers': len(entries) - len(channels)}


def accounts_for_pills(owner: pl.Owner) -> dict:
    """{account id: {'name', 'color'}} for the accounts a lineup's channels can be on, and
    the provider's whole list for "All N"."""
    if owner.provider_id is not None:
        rows = Account.query.filter(Account.provider_id == owner.provider_id) \
            .order_by(func.lower(Account.name)).all()
    else:
        rows = Account.query.filter(Account.id == owner.account_id).all()
    return {a.id: {'name': a.name, 'color': a.color or ''} for a in rows}

