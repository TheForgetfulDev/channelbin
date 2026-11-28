"""What the Arrange page draws (templates/iptv_output_arrange.html, DESIGN-output-feed.md 16.10,
dev/changelog/1800): the IPTV output's list as a player gets it, categories in order with their
items, each with the name a player is sent and the real one, what was placed automatically, and
which categories nothing arrives in any more.

One catalog read (output_feed.catalog(everything=True)), the arrangement's two tables and the
two lists of names that arrive now (output_arrangement.sent_names_now()), so the page costs the
same queries however many channels the output has."""

from . import output_feed
from .database import (OUTPUT_BUILTIN_CHANNELBIN, OUTPUT_BUILTIN_UNCATEGORIZED,
                       OUTPUT_CATEGORY_ARRIVED, OUTPUT_CATEGORY_MADE, OutputCategory, OutputItem)
from .fmt_utils import counted
from .output_arrangement import NAME_MAX, category_name, renamable, sent_names_now, source_key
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


def _item_view(rows: list, item, cats: dict) -> dict:
    """One item as the page shows it: `rows` are its feed rows, in order, and `item` its
    output_items row (None for one not recorded yet)."""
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
        off = f'Not sent right now: {why}. It keeps its place here.' if why else 'Not sent right now. It keeps its place here.'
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
    return {
        'id': lead.item_id, 'feed_id': lead.feed_id, 'name': sent, 'real': real,
        'renamed': can and sent != real, 'renamable': can, 'kind_text': kind_text,
        'num': _span([r.num for r in offered]) or '-', 'state': state, 'off': off,
        'auto': bool(item is not None and item.placed_auto),
        'home_id': home.id if moved else 0, 'home_name': category_name(home) if moved else '',
        'refiled': refiled, 'first': False, 'last': False,
        'tip': '\n'.join(r.name + ('' if r.offered else ' (not listed now)') for r in rows) if len(rows) > 1 else '',
        'hay': ' '.join({sent, real} | {r.name for r in rows}).lower(),
    }


def arrange_context(cfg: dict) -> dict:
    """Everything templates/iptv_output_arrange.html draws. A row the arrangement has no place
    for yet (a write path that missed output_arrangement.reconcile()) is listed under the
    category it was put in for this answer and counted in `unrecorded`, which the page says
    with a button that records it."""
    rows = output_feed.catalog(cfg, everything=True)
    cats = sorted(OutputCategory.query.all(), key=lambda c: (c.position, c.id))
    cats_by_id = {c.id: c for c in cats}
    items = {i.id: i for i in OutputItem.query.all()}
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
    known = {c.id for c in cats}
    views = []
    counts = {'all': 0, 'auto': 0, 'renamed': 0, 'off': 0}
    # What each category holds as stored, which counts an item that is out of the guide and so
    # not among the rows: it still keeps a category from being forgotten.
    held = {}
    for item in items.values():
        held[item.category_id] = held.get(item.category_id, 0) + 1
    ctx = {'items': items, 'cats': cats_by_id, 'provider': provider, 'leagues': leagues, 'tz': tz,
           'held': held}
    for cat in cats:
        views.append(_category_view(cat, by_cat.get(cat.id, []), counts, ctx))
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
    return {'categories': views, 'counts': counts, 'unrecorded': unrecorded, 'name_max': NAME_MAX,
            'gone': [v for v in views if v['gone']],
            'sent': sum(c['sent'] for c in views), 'sent_categories': sum(1 for c in views if c['sent'])}


def _category_view(cat, groups: list, counts: dict, ctx: dict, cat_id: int = 0, name: str = '') -> dict:
    items = [_item_view(rows, ctx['items'].get(key) if isinstance(key, int) else None, ctx['cats'])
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
        counts['off'] += 1 if it['state'] == STATE_OFF else 0
    nums = [r.num for _key, rows in groups for r in rows if r.offered]
    if cat is None:
        view = {'id': cat_id, 'name': name, 'source': name, 'renamed': False, 'made': False,
                'recorded': False, 'origin_text': 'Not recorded yet.', 'auto': False, 'gone': '',
                'gone_text': '', 'forgettable': False, 'held': 0}
    else:
        renamed = cat.origin == OUTPUT_CATEGORY_ARRIVED and cat.name is not None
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
            if renamed:
                origin_text += f' It arrives as "{cat.source_name}".'
        view = {'id': cat.id, 'name': category_name(cat), 'source': cat.source_name or '',
                'renamed': renamed, 'made': cat.origin == OUTPUT_CATEGORY_MADE, 'recorded': True,
                'origin_text': origin_text, 'auto': bool(cat.placed_auto), 'gone': gone,
                'gone_text': gone_text, 'forgettable': bool(gone) and not ctx['held'].get(cat.id, 0),
                'held': ctx['held'].get(cat.id, 0)}
        counts['renamed'] += 1 if renamed else 0
        counts['auto'] += 1 if cat.placed_auto else 0
    view.update({'items': items, 'sent': len(nums), 'range': _span(nums), 'shares_name': False,
                 'first': False, 'last': False})
    return view
