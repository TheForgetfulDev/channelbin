"""What the Arrange page draws (templates/iptv_output_arrange.html, DESIGN-output-feed.md 16.10,
dev/changelog/1800): the IPTV output's list as a player gets it, categories in order with their
items, each with the name a player is sent and the real one.

One catalog read (output_feed.catalog(everything=True)) and the arrangement's two tables, so the
page costs the same queries however many channels the output has."""

from . import output_feed
from .database import (OUTPUT_BUILTIN_CHANNELBIN, OUTPUT_BUILTIN_UNCATEGORIZED,
                       OUTPUT_CATEGORY_ARRIVED, OUTPUT_CATEGORY_MADE, OutputCategory)
from .fmt_utils import counted
from .output_arrangement import NAME_MAX, category_name, renamable, source_key
from .output_feed_view import KIND_TEXT

#: Where an item stands on the output (_item_view()): sent to a player, switched off by the
#: owner, or switched on and left out for a reason (FeedRow.left_out).
STATE_SENT = 'sent'
STATE_OFF = 'off'
STATE_LEFT_OUT = 'left_out'

#: Where a category's channels come from, said under its name (_origin()).
ORIGIN_MADE = 'made'
ORIGIN_CHANNELBIN = 'channelbin'
ORIGIN_UNCATEGORIZED = 'uncategorized'
ORIGIN_LEAGUE = 'league'
ORIGIN_PROVIDER = 'provider'
ORIGIN_NOBODY = 'nobody'

_ORIGIN_TEXT = {
    ORIGIN_MADE: 'A category you made.',
    ORIGIN_CHANNELBIN: "ChannelBin's own channels.",
    ORIGIN_UNCATEGORIZED: 'Channels that arrived with no category.',
    ORIGIN_LEAGUE: "The league's own category.",
    ORIGIN_PROVIDER: "Your IPTV provider's category.",
    ORIGIN_NOBODY: 'Nothing on the output arrives in it right now.',
}


def _origin(cat, kinds: set) -> str:
    """Who sends a category now, derived from what is in it (16.2), never stored."""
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
    if kinds & {output_feed.KIND_SPORTS, output_feed.KIND_UP_NEXT}:
        return ORIGIN_LEAGUE
    if kinds & {output_feed.KIND_CHANNEL, output_feed.KIND_GROUP}:
        return ORIGIN_PROVIDER
    return ORIGIN_NOBODY


def _span(nums: list) -> str:
    """'7', or '7-21' for a run of channel numbers; '' for none."""
    if not nums:
        return ''
    return str(nums[0]) if nums[0] == nums[-1] else f'{nums[0]}-{nums[-1]}'


def _item_view(rows: list) -> dict:
    """One item as the page shows it: `rows` are its feed rows, in order."""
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
    return {
        'id': lead.item_id, 'feed_id': lead.feed_id, 'name': sent, 'real': real,
        'renamed': can and sent != real, 'renamable': can, 'kind_text': kind_text,
        'num': _span([r.num for r in offered]) or '-', 'state': state, 'off': off,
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
    counts = {'all': 0, 'renamed': 0, 'off': 0}
    for cat in cats:
        views.append(_category_view(cat, by_cat.get(cat.id, []), counts))
    # A category this answer made up for an unrecorded row (arrange()) is shown last, as it sends.
    for cat_id, groups in by_cat.items():
        if cat_id not in known:
            views.append(_category_view(None, groups, counts, cat_id=cat_id, name=groups[0][1][0].category))
    # Two categories a player is sent under one name (16.7): a rename refuses it, but a category
    # that arrives later under a name already typed for another cannot be refused.
    names = {}
    for view in views:
        if view['sent']:
            names.setdefault(source_key(view['name']), []).append(view)
    for same in names.values():
        for view in same:
            view['shares_name'] = len(same) > 1
    return {'categories': views, 'counts': counts, 'unrecorded': unrecorded, 'name_max': NAME_MAX,
            'sent': sum(c['sent'] for c in views), 'sent_categories': sum(1 for c in views if c['sent'])}


def _category_view(cat, groups: list, counts: dict, cat_id: int = 0, name: str = '') -> dict:
    items = [_item_view(rows) for _key, rows in groups]
    for it in items:
        counts['all'] += 1
        counts['renamed'] += 1 if it['renamed'] else 0
        counts['off'] += 1 if it['state'] == STATE_OFF else 0
    kinds = {r.kind for _key, rows in groups for r in rows}
    nums = [r.num for _key, rows in groups for r in rows if r.offered]
    if cat is None:
        view = {'id': cat_id, 'name': name, 'source': name, 'renamed': False, 'made': False,
                'recorded': False, 'origin_text': 'Not recorded yet.'}
    else:
        renamed = cat.origin == OUTPUT_CATEGORY_ARRIVED and cat.name is not None
        origin_text = _ORIGIN_TEXT[_origin(cat, kinds)]
        if renamed:
            origin_text += f' It arrives as "{cat.source_name}".'
        view = {'id': cat.id, 'name': category_name(cat), 'source': cat.source_name or '',
                'renamed': renamed, 'made': cat.origin == OUTPUT_CATEGORY_MADE, 'recorded': True,
                'origin_text': origin_text}
        counts['renamed'] += 1 if renamed else 0
    view.update({'items': items, 'sent': len(nums), 'range': _span(nums), 'shares_name': False})
    return view
