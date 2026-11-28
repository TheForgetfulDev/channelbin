"""What the Arrange page draws (templates/iptv_output_arrange.html, DESIGN-output-feed.md 16.10,
dev/changelog/1800): the IPTV output's list as a player gets it, categories in order with their
items, each with the name a player is sent and the real one, what was placed automatically, and
which categories nothing arrives in any more. With a login, that login's version (16.6,
dev/changelog/1804): what it gets, numbered as it gets it, with everything it has of its own
marked against everyone's.

One catalog read (output_feed.catalog(everything=True)), the arrangement (Arrangement, with the
login's rows when one is picked), every login's own rows for the picker, and the two lists of
names that arrive now (output_arrangement.sent_names_now()), so the page costs the same queries
however many channels the output has."""

from . import db, output_feed
from .database import (OUTPUT_BUILTIN_CHANNELBIN, OUTPUT_BUILTIN_UNCATEGORIZED,
                       OUTPUT_CATEGORY_ARRIVED, OUTPUT_CATEGORY_MADE, OutputFeedLogin, OutputLoginItem)
from .fmt_utils import counted, join_labels
from .output_arrangement import (NAME_MAX, Arrangement, category_name, logins_with_own, renamable,
                                 sent_names_now, source_key)
from .output_feed_view import KIND_TEXT
from .tz_utils import format_local, get_display_tz

#: Where an item stands on the output (_item_view()): sent to a player, switched off by the
#: owner, or switched on and left out for a reason (FeedRow.left_out).
STATE_SENT = 'sent'
STATE_OFF = 'off'
STATE_LEFT_OUT = 'left_out'

#: Who sends a category now, said under its name (_origin()).
ORIGIN_MADE = 'made'
ORIGIN_CHANNELBIN = 'channelbin'
ORIGIN_UNCATEGORIZED = 'uncategorized'
ORIGIN_LEAGUE = 'league'
ORIGIN_PROVIDER = 'provider'
ORIGIN_NOBODY = 'nobody'

_ORIGIN_TEXT = {
    ORIGIN_MADE: 'A category you made. It holds only what you move into it.',
    ORIGIN_CHANNELBIN: "ChannelBin's own channels.",
    ORIGIN_UNCATEGORIZED: 'Channels that arrived with no category.',
    ORIGIN_LEAGUE: "The league's own category.",
    ORIGIN_PROVIDER: "Your IPTV provider's category.",
}


def _origin(cat, provider: set, leagues: set) -> str:
    """Who sends a category now (16.2): derived from the name it arrives with against what
    arrives right now, never from what is in it, since the owner moves things in and out."""
    if cat.origin == OUTPUT_CATEGORY_MADE:
        return ORIGIN_MADE
    if cat.origin != OUTPUT_CATEGORY_ARRIVED:
        raise ValueError(f'unknown output category origin {cat.origin!r}')
    if cat.builtin == OUTPUT_BUILTIN_CHANNELBIN:
        return ORIGIN_CHANNELBIN
    if cat.builtin == OUTPUT_BUILTIN_UNCATEGORIZED:
        return ORIGIN_UNCATEGORIZED
    if cat.builtin is not None:
        raise ValueError(f'unknown built-in output category {cat.builtin!r}')
    if cat.source_key in leagues:
        return ORIGIN_LEAGUE
    if cat.source_key in provider:
        return ORIGIN_PROVIDER
    return ORIGIN_NOBODY


def _span(nums: list) -> str:
    """'7', or '7-21' for a run of channel numbers; '' for none."""
    if not nums:
        return ''
    return str(nums[0]) if nums[0] == nums[-1] else f'{nums[0]}-{nums[-1]}'


def in_step(mine: list, theirs: list) -> set:
    """The ids two orders keep in the same relative order (a longest common subsequence), so the
    page marks exactly the rows a login has somewhere else, not every row after the first one
    that moved. Tens of ids."""
    b = [x for x in theirs if x in set(mine)]
    a = [x for x in mine if x in set(b)]
    n, m = len(a), len(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            dp[i][j] = 1 + dp[i + 1][j + 1] if a[i] == b[j] else max(dp[i + 1][j], dp[i][j + 1])
    keep, i, j = set(), 0, 0
    while i < n and j < m:
        if a[i] == b[j]:
            keep.add(a[i])
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return keep


def _item_view(rows: list, item, ctx: dict, moved_here: set) -> dict:
    """One item as the page shows it: `rows` are its feed rows, in order, and `item` its
    output_items row (None for one not recorded yet). `moved_here` is the item ids the login
    being arranged has somewhere else in this category than everyone has them."""
    arr, lg = ctx['arr'], ctx['login']
    cats = arr.cats
    lead = rows[0]
    offered = [r for r in rows if r.offered]
    if lead.kind == output_feed.KIND_SPORTS and not lead.row.is_team:
        real = (lead.name if len(rows) == 1
                else f'{lead.row.league.name} {lead.row.row.number} to {rows[-1].row.row.number}')
        lead_text = f"{counted(len(rows), 'numbered sports channel')}, one row here"
        rest = len(rows) - len(offered)
        kind_text = (f'{lead_text}. {len(offered)} listed right now; the other {rest} come back on a day '
                     'they have a game' if rest and offered else
                     f'{lead_text}. None listed right now; each comes back on a day it has a game'
                     if rest else lead_text)
    elif lead.kind == output_feed.KIND_PIP and len(rows) > 1:
        real = lead.name
        kind_text = 'Picture-in-picture channel, with its swapped copy right after it'
    else:
        real = lead.name
        kind_text = KIND_TEXT[lead.kind]
    can = renamable(lead.kind)
    sent = lead.sent_name if can else real
    # One of three, like the IPTV Output page's rows: sent, switched off by the owner, or
    # switched on and still not sent, with the reason the catalog gives.
    if offered:
        state, off = STATE_SENT, ''
    elif any(not r.on_output for r in rows):
        state, off = STATE_OFF, 'Off the output. It keeps its place here for when it is turned on.'
    else:
        state = STATE_LEFT_OUT
        why = next((r.left_out for r in rows if r.left_out), '')
        who = f' to {lg.name or lg.username}' if lg is not None else ''
        off = (f'Not sent{who} right now: {why}. It keeps its place here.' if why
               else f'Not sent{who} right now. It keeps its place here.')
    home = cats.get(item.home_category_id) if item is not None else None
    moved = item is not None and home is not None and item.category_id != home.id
    # A channel the provider has filed somewhere else since it was placed stays where it is
    # (16.2); the page says what it arrives as now. Only for a channel still where it arrived:
    # one the owner moved is not where it arrives on purpose. A group's arriving category is its
    # lead member's, which changes with health, so a group is not told this.
    refiled = ''
    if (item is not None and not moved and home is not None and lead.kind == output_feed.KIND_CHANNEL
            and home.source_key is not None and source_key(lead.arrives_in) != home.source_key):
        refiled = lead.arrives_in
    everyone = (item.name or real) if item is not None and can else real
    own_name = bool(lg is not None and item is not None and can and arr.own_item_name(item))
    own_cat = item.category_id if lg is not None and item is not None and arr.moved_for_login(item) else None
    own_place = bool(item is not None and item.id in moved_here)
    return {
        'id': lead.item_id, 'feed_id': lead.feed_id, 'name': sent, 'real': real,
        'everyone': everyone,
        'renamed': can and sent != real, 'renamed_all': bool(can and item is not None and item.name),
        'renamable': can, 'kind_text': kind_text,
        'num': _span([r.num for r in offered]) or '-', 'state': state, 'off': off,
        'auto': bool(item is not None and item.placed_auto),
        'home_id': home.id if moved else 0, 'home_name': category_name(home) if moved else '',
        'refiled': refiled, 'first': False, 'last': False,
        'own_name': own_name, 'own_cat': own_cat is not None,
        'everyone_cat': category_name(cats[item.category_id]) if own_cat is not None else '',
        'own_place': own_place, 'differs': own_name or own_cat is not None or own_place,
        'tip': '\n'.join(r.name + ('' if r.offered else ' (not listed now)') for r in rows) if len(rows) > 1 else '',
        'hay': ' '.join({sent, real, everyone} | {r.name for r in rows}).lower(),
    }


def _logins_summary(arr_login_id) -> list:
    """Every login for the picker, each with whether it has anything of its own: three queries,
    whatever the number of logins."""
    own = logins_with_own()
    out = []
    for row in OutputFeedLogin.query.order_by(db.func.lower(OutputFeedLogin.name), OutputFeedLogin.id):
        out.append({'id': row.id, 'name': row.name or row.username,
                    'own': row.id in own or row.category_order is not None,
                    'picked': row.id == arr_login_id})
    return out


def _diff_words(arr) -> list:
    """What a login has of its own, in words, for the bar (16.10): read from what is stored, so
    a difference on a channel the login does not get right now is still named, as the "Put
    everything back" button and the IPTV Output page's mark count it."""
    items = [arr.items[iid] for iid in arr.own_items if iid in arr.items]
    names = sum(1 for item in items if arr.own_item_name(item))
    moved = sum(1 for item in items if arr.moved_for_login(item))
    cats = [arr.cats[cid] for cid in arr.own_cats if cid in arr.cats]
    cat_names = sum(1 for cat in cats if arr.own_cat_name(cat.id))
    orders = [category_name(cat) for cat in sorted(cats, key=lambda c: (c.position, c.id))
              if arr.stored_order_in(cat.id) is not None]
    parts = []
    if names:
        parts.append(counted(names, 'channel name'))
    if cat_names:
        parts.append(counted(cat_names, 'category name'))
    if moved:
        parts.append(f"{counted(moved, 'channel')} in another category")
    if arr.cat_order is not None:
        parts.append('the order of the categories')
    if orders:
        parts.append(f'the order inside {join_labels(orders)}')
    return parts


def arrange_context(cfg: dict, login_id=None) -> dict:
    """Everything templates/iptv_output_arrange.html draws, for everyone or with `login_id` for
    that login's version. A row the arrangement has no place for yet (a write path that missed
    output_arrangement.reconcile()) is listed under the category it was put in for this answer
    and counted in `unrecorded`, which the page says with a button that records it."""
    login = db.session.get(OutputFeedLogin, login_id) if login_id is not None else None
    login_missing = login_id is not None and login is None
    arr = Arrangement(login.id if login is not None else None)
    rows = output_feed.catalog(cfg, everything=True, arrange_for=arr.login_id)
    sent_everyone = sum(1 for r in rows if r.offered)
    if login is not None:
        # The login's list as it gets it (16.6): what its channel list leaves out is not shown,
        # what its own accounts leave out says so, and the numbers count only what it gets.
        lineup, excluded = output_feed.lineup_of(login), output_feed.excluded_of(login)
        accounts = output_feed.accounts_of(login)
        kept = []
        for row in rows:
            if not output_feed.lineup_offers(lineup, row.feed_id, excluded):
                continue
            if accounts is not None:
                row.left_out = output_feed.left_out_for_login(row, accounts)
            kept.append(row)
        rows = kept
        n = 0
        for row in rows:
            if row.offered:
                n += 1
                row.num = n
            else:
                row.num = 0
    cats_by_id = arr.cats
    provider, leagues = sent_names_now()
    tz = get_display_tz()
    by_cat = {}
    unrecorded = 0
    for row in rows:
        groups = by_cat.setdefault(row.category_id, [])
        key = row.item_id or ('row', output_feed.lineup_key(row.feed_id))
        if not row.item_id:
            unrecorded += 1
        if groups and groups[-1][0] == key:
            groups[-1][1].append(row)
        else:
            groups.append((key, [row]))
    known = set(cats_by_id)
    views = []
    counts = {'all': 0, 'auto': 0, 'renamed': 0, 'differs': 0, 'off': 0}
    # What each category holds as stored, which counts an item that is out of the guide and so
    # not among the rows: it still keeps a category from being forgotten.
    held = {}
    for item in arr.items.values():
        held[item.category_id] = held.get(item.category_id, 0) + 1
    login_held = {}
    for (cat_id,) in OutputLoginItem.query.filter(OutputLoginItem.category_id.isnot(None)) \
            .with_entities(OutputLoginItem.category_id):
        login_held[cat_id] = login_held.get(cat_id, 0) + 1
    cat_ids = arr.cat_ids()
    moved_cats = set()
    if arr.cat_order is not None:
        keep = in_step(cat_ids, arr.everyone_cat_ids())
        moved_cats = {cid for cid in cat_ids if cid not in keep}
    ctx = {'arr': arr, 'login': login, 'provider': provider, 'leagues': leagues, 'tz': tz,
           'held': held, 'login_held': login_held, 'moved_cats': moved_cats}
    for cat_id in cat_ids:
        views.append(_category_view(cats_by_id[cat_id], by_cat.get(cat_id, []), counts, ctx))
    # A category this answer made up for an unrecorded row (arrange()) is shown last, as it sends.
    for cat_id, groups in by_cat.items():
        if cat_id not in known:
            views.append(_category_view(None, groups, counts, ctx, cat_id=cat_id, name=groups[0][1][0].category))
    # Two categories a player is sent under one name (16.7): a rename refuses it, but a category
    # that arrives later under a name already typed for another cannot be refused.
    names = {}
    for view in views:
        if view['sent']:
            names.setdefault(source_key(view['name']), []).append(view)
    for same in names.values():
        for view in same:
            view['shares_name'] = len(same) > 1
    recorded = [v for v in views if v['recorded']]
    for n, view in enumerate(recorded):
        view['first'], view['last'] = n == 0, n == len(recorded) - 1
    logins = _logins_summary(arr.login_id)
    sent = sum(c['sent'] for c in views)
    sent_categories = sum(1 for c in views if c['sent'])
    if login is not None:
        who = login.name or login.username
        # `sent` counts what this login is sent, after its channel list and its own accounts.
        gets = (f'{who} gets all {sent_everyone} channels on the output' if sent == sent_everyone
                else f'{who} gets {sent} of the {sent_everyone} channels on the output')
        words = _diff_words(arr)
        msg = (f'{gets}, and follows Everyone except for {join_labels(words)}.' if words
               else f'{gets}, arranged exactly as for Everyone. A change made here is kept for {who} only.')
        if sent != sent_everyone:
            msg += (' Which channels a login gets is Choose channels and Choose accounts on the IPTV '
                    'Output page.')
    else:
        who = ''
        own = [lg['name'] for lg in logins if lg['own']]
        msg = (f"{counted(sent, 'channel')} in {counted(sent_categories, 'category', 'categories')} on the output. "
               + (f"{join_labels(own)} {'has' if len(own) == 1 else 'have'} some things of "
                  f"{'its' if len(own) == 1 else 'their'} own." if own else ''))
    return {'categories': views, 'counts': counts, 'unrecorded': unrecorded, 'name_max': NAME_MAX,
            'gone': [v for v in views if v['gone']] if login is None else [],
            'sent': sent, 'sent_categories': sent_categories, 'msg': msg.strip(),
            'logins': logins, 'login': {'id': login.id, 'name': who} if login is not None else None,
            'login_missing': login_missing,
            'has_own': login is not None and arr.has_own(),
            'own_cat_order': login is not None and arr.cat_order is not None}


def _category_view(cat, groups: list, counts: dict, ctx: dict, cat_id: int = 0, name: str = '') -> dict:
    arr, lg = ctx['arr'], ctx['login']
    moved_here = set()
    if cat is not None and lg is not None and arr.stored_order_in(cat.id) is not None:
        mine = arr.order_in(cat.id)
        keep = in_step(mine, arr.present_in(cat.id))
        moved_here = {iid for iid in mine if iid not in keep
                      and arr.own_cat_of(arr.items[iid]) is None}
    items = [_item_view(rows, arr.items.get(key) if isinstance(key, int) else None, ctx, moved_here)
             for key, rows in groups]
    # The ends of a category's order, for its rows' arrows: only a recorded item can move, so an
    # unrecorded one (which arrange() put at the end) is no end.
    recorded = [it for it in items if it['id']]
    for n, it in enumerate(recorded):
        it['first'], it['last'] = n == 0, n == len(recorded) - 1
    for it in items:
        counts['all'] += 1
        counts['auto'] += 1 if it['auto'] else 0
        counts['renamed'] += 1 if it['renamed'] else 0
        counts['differs'] += 1 if it['differs'] else 0
        counts['off'] += 1 if it['state'] == STATE_OFF else 0
    nums = [r.num for _key, rows in groups for r in rows if r.offered]
    if cat is None:
        view = {'id': cat_id, 'name': name, 'everyone_name': name, 'source': name, 'renamed': False,
                'made': False, 'recorded': False, 'origin_text': 'Not recorded yet.', 'auto': False,
                'gone': '', 'gone_text': '', 'forgettable': False, 'held': 0, 'login_held': 0,
                'own_name': False, 'own_order': False, 'own_place': False, 'renamed_all': False}
    else:
        renamed_all = cat.origin == OUTPUT_CATEGORY_ARRIVED and cat.name is not None
        own_name = lg is not None and bool(arr.own_cat_name(cat.id))
        own_order = lg is not None and arr.stored_order_in(cat.id) is not None
        own_place = cat.id in ctx['moved_cats']
        everyone_name = category_name(cat)
        origin = _origin(cat, ctx['provider'], ctx['leagues'])
        gone = gone_text = ''
        if origin == ORIGIN_NOBODY:
            # A provider that stopped sending the name, or a league renamed by TheSportsDB. Which
            # one is not recorded, and what is in it now says nothing (the owner moves things), so
            # the words name both. 'date' has no clock, so no hour-format read per category.
            gone = 'No longer sent'
            seen = format_local(cat.last_sent_at, 'date', none_value='', tz=ctx['tz'], h24=False)
            gone_text = (f'Nothing arrives as "{cat.source_name}" any more: your IPTV provider sends no '
                         'category by that name, and no league is called that.')
            if seen:
                gone_text += f' Something on the output last arrived in it on {seen}.'
            stored = ctx['held'].get(cat.id, 0)
            if items:
                origin_text = gone_text + ' What is in it stays in it until you move it.'
            elif stored:
                origin_text = gone_text + (f" It still holds {counted(stored, 'channel')} that "
                                           f"{'is' if stored == 1 else 'are'} not in your TV Guide right now.")
            else:
                origin_text = gone_text + ' Nothing is in it, so you can forget it from its menu.'
        else:
            origin_text = _ORIGIN_TEXT[origin]
            if renamed_all or own_name:
                origin_text += f' It arrives as "{cat.source_name}".' if cat.source_name else ''
        if own_name:
            origin_text += f' Everyone else gets it as "{everyone_name}".'
        held = ctx['held'].get(cat.id, 0)
        login_held = ctx['login_held'].get(cat.id, 0)
        view = {'id': cat.id, 'name': arr.cat_name(cat), 'everyone_name': everyone_name,
                'source': cat.source_name or '',
                'renamed': renamed_all or own_name, 'renamed_all': renamed_all,
                'made': cat.origin == OUTPUT_CATEGORY_MADE, 'recorded': True,
                'origin_text': origin_text, 'auto': bool(cat.placed_auto), 'gone': gone,
                'gone_text': gone_text, 'forgettable': bool(gone) and not held and not login_held,
                'held': held, 'login_held': login_held,
                'own_name': own_name, 'own_order': own_order, 'own_place': own_place}
        counts['renamed'] += 1 if view['renamed'] else 0
        counts['auto'] += 1 if cat.placed_auto else 0
        counts['differs'] += 1 if own_name or own_place or own_order else 0
    view.update({'items': items, 'sent': len(nums), 'range': _span(nums), 'shares_name': False,
                 'first': False, 'last': False})
    return view
