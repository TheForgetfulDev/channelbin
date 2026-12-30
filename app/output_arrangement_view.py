"""What the Channels on the IPTV output pages draw (DESIGN-output-feed.md 16.10, dev/changelog/1800,
rebuilt to mockup 76 in dev/changelog/1867): the list page (templates/iptv_output_arrange.html,
arrange_context()), every category as one row in the order a player gets them, and a category's
own page (templates/iptv_output_category.html, category_context()), its channels in a table. With
a login, that login's version (16.6, dev/changelog/1804): what it gets, numbered as it gets it,
with everything it has of its own marked against everyone's.

One build serves both pages: one catalog read (output_feed.catalog(everything=True)), the
arrangement (Arrangement, with the login's rows when one is picked), what the IPTV Output page
says about each row (output_feed_view.RowFacts, so the two pages agree on a channel's Plays from,
Cannot play, switch and Preview), every login's own rows for the picker, and the two lists of
names that arrive now (output_arrangement.sent_names_now()), so either page costs the same
queries however many channels the output has.

A category built on a channel collection (17, app/dynamic_categories.py, DESIGN-collections.md
6) is drawn by the same two templates. On the list it shows the channels it sends, from the
catalog's rows; on its own page every channel its collection holds, sent or not
(_member_items()), with which collection that is (_source_view()). The search, the history and
the health check are on the collection's page (app/channel_collections_view.py).

A category of the owner's own (18, DESIGN-collections.md D23 to D25) draws a row for every channel
listed there. One a collection brings has no item of its own (`id` 0) and says which entry brings
it (`block`): the page draws each collection as a block over its channels (_blocks())."""

from flask import url_for

from . import db, output_feed
from .database import (DYNAMIC_IN, DYNAMIC_NO_MATCH, DYNAMIC_SORTS, DYNAMIC_TRIGGER_CHECK,
                       DYNAMIC_TRIGGER_DELETED, DYNAMIC_TRIGGER_EDIT, DYNAMIC_TRIGGER_EPG,
                       DYNAMIC_TRIGGER_HOURLY, DYNAMIC_TRIGGER_SYNC, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING,
                       OUTPUT_BUILTIN_CHANNELBIN, OUTPUT_BUILTIN_UNCATEGORIZED, OUTPUT_CATEGORY_ARRIVED,
                       OUTPUT_CATEGORY_DYNAMIC, OUTPUT_CATEGORY_MADE, OUTPUT_SORT_ADDED,
                       OUTPUT_SORT_CHANGED, OUTPUT_SORT_MANUAL, OUTPUT_SORT_NAME, OUTPUT_SORT_PROVIDER,
                       OUTPUT_ITEM_ENTRY, OUTPUT_SORT_SCORE, Channel, OutputCategoryBar, OutputDynamicCategory,
                       OutputDynamicMember, OutputFeedLogin, OutputLoginItem, ProviderChannel)
from .fmt_utils import counted, join_labels
from .health_bands import failing_threshold
from .output_arrangement import (NAME_MAX, TV_HOURS_BEFORE, TV_HOURS_MAX, Arrangement, category_name,
                                 item_sorts_of, logins_with_own, renamable, sent_names_now, source_key, tv_hides,
                                 tv_hides_by_itself, tv_hours, tv_sortable, TV_NAMES, TV_ONE_ROW,
                                 TV_SORTS)
from .output_feed_view import (KIND_TEXT, RowFacts, channel_url_maker, feed_state, numbered_summary,
                               page_logo, seen_sessions)
from .tz_utils import format_local, get_display_tz

#: Where a channel stands on the output (_status()), each named: sent and playable, sent and a
#: play would fail right now, held back by its category being hidden, switched off by the owner,
#: or switched on and not listed right now (a league's number with no game today, a channel on an
#: account the output does not play from).
STATUS_IN = 'in'
STATUS_PROBLEM = 'problem'
STATUS_CATHID = 'cathid'
STATUS_OFF = 'off'
STATUS_UNLISTED = 'unlisted'
#: (badge class, label, what it means), and the order a sort by Status puts them in.
STATUS_WORDS = {
    STATUS_IN: ('b-done', 'Included', 'IPTV players get it.'),
    STATUS_PROBLEM: ('b-warn', 'Cannot play', 'IPTV players get it, but a play would fail right now'),
    STATUS_UNLISTED: ('b-abort', 'Not listed now', 'Not on the output right now. It keeps its place here.'),
    STATUS_CATHID: ('b-abort', 'Category hidden', 'Its category is hidden, so IPTV players do not get it. '
                                                   'Its own switch stays on for when the category is shown again.'),
    STATUS_OFF: ('b-abort', 'Off the output', 'Its On the output switch is off, so IPTV players do not get '
                                              'it. It keeps its place here for when it is turned on.'),
}

#: Where a channel a search matched stands in its category, beside the five above, which a
#: channel it sends can also be in (_member_status()): the owner left it out, or the refresh
#: found it does not match, is under the bar, or has never been checked.
STATUS_LEFT_OUT = 'leftout'
STATUS_NO_MATCH = 'nomatch'
STATUS_UNDER = 'under'
STATUS_WAITING = 'waiting'
#: Every status the page of a category built on a channel collection can show, in the order a
#: sort by Status puts them.
DYNAMIC_STATUS_WORDS = {
    STATUS_IN: STATUS_WORDS[STATUS_IN],
    STATUS_PROBLEM: STATUS_WORDS[STATUS_PROBLEM],
    STATUS_UNLISTED: ('b-abort', 'Not listed now', 'Its channel collection holds it, and it is not on the '
                                                   'output right now.'),
    STATUS_CATHID: STATUS_WORDS[STATUS_CATHID],
    # Turned off for IPTV players on this page (DESIGN-collections.md D20).
    STATUS_OFF: ('b-neutral', 'Off', 'You turned it off for players on this page. It stays in the channel '
                                     'collection, and its health check still tests it.'),
    STATUS_UNDER: ('b-warn', 'Under the bar', 'Its channel collection holds it, and its latest check is '
                                              'under the bar.'),
    STATUS_WAITING: ('b-paused', 'Untested', 'Its channel collection holds it, and it has not been checked yet.'),
}
#: Every status the page of a category of the owner's own can show (D24, D25).
OWN_STATUS_WORDS = dict(STATUS_WORDS, **{
    STATUS_OFF: ('b-abort', 'Off the output', 'Its On the output switch is off here, so IPTV players do not get it '
                                              'from this category. Anywhere else it is has its own switch.'),
    STATUS_UNDER: ('b-warn', 'Under the bar', "A channel collection brings it, and it is under this category's bar."),
    STATUS_WAITING: ('b-paused', 'Untested', 'A channel collection brings it, and it has not been checked yet.')})
_HELD_STATUS = {DYNAMIC_UNDER_BAR: STATUS_UNDER, DYNAMIC_WAITING: STATUS_WAITING}
#: What ran a category's last refresh, in words.
_TRIGGER_WORDS = {DYNAMIC_TRIGGER_SYNC: 'after an account sync', DYNAMIC_TRIGGER_EPG: 'after a guide import',
                  DYNAMIC_TRIGGER_CHECK: 'after a health check', DYNAMIC_TRIGGER_HOURLY: 'on the hour',
                  DYNAMIC_TRIGGER_EDIT: 'when you changed it', DYNAMIC_TRIGGER_DELETED: 'when a channel was deleted'}

#: How many channels the list page draws under the row of a category built on a collection, or of
#: one of the owner's own.
LIST_ROWS = 200

#: Who sends a category now (_origin()), with the icon its row carries. ORIGIN_SEARCH is a
#: category built on a channel collection; the value is kept from when a search filled it.
ORIGIN_SEARCH = 'search'
ORIGIN_MADE = 'made'
ORIGIN_CHANNELBIN = 'channelbin'
ORIGIN_UNCATEGORIZED = 'uncategorized'
ORIGIN_LEAGUE = 'league'
ORIGIN_PROVIDER = 'provider'
ORIGIN_NOBODY = 'nobody'

_ORIGIN_TEXT = {
    ORIGIN_SEARCH: 'Its channels come from a channel collection.',
    ORIGIN_MADE: 'A category you made. It holds what you put in it.',
    ORIGIN_CHANNELBIN: "ChannelBin's own channels.",
    ORIGIN_UNCATEGORIZED: 'Channels that arrived with no category.',
    ORIGIN_LEAGUE: "A league's own category: its sports channels.",
    ORIGIN_PROVIDER: "Your IPTV provider's category.",
}
#: What a category's row says it is, in a few words, ahead of its counts (design/standard.md 4.9).
_ORIGIN_WORDS = {ORIGIN_SEARCH: 'From a channel collection', ORIGIN_MADE: 'Made by you', ORIGIN_CHANNELBIN: "ChannelBin's own",
                 ORIGIN_UNCATEGORIZED: 'Arrived with no category', ORIGIN_LEAGUE: "A league's channels",
                 ORIGIN_PROVIDER: "From your IPTV provider", ORIGIN_NOBODY: 'Yours, kept from before'}
_ORIGIN_ICON = {ORIGIN_SEARCH: 'collection', ORIGIN_MADE: 'layout', ORIGIN_CHANNELBIN: 'nav-iptv-output', ORIGIN_UNCATEGORIZED: 'channel',
                ORIGIN_LEAGUE: 'nav-sports', ORIGIN_PROVIDER: 'channel', ORIGIN_NOBODY: 'channel'}

#: The words of each sort, and of its two directions (1 is ascending: A to Z, oldest, worst).
CATEGORY_SORT_WORDS = {OUTPUT_SORT_MANUAL: 'Manual', OUTPUT_SORT_NAME: 'Name', OUTPUT_SORT_ADDED: 'Date added',
                       OUTPUT_SORT_CHANGED: 'Date changed'}
ITEM_SORT_WORDS = {OUTPUT_SORT_PROVIDER: "In provider's order", OUTPUT_SORT_MANUAL: 'Manual',
                   OUTPUT_SORT_NAME: 'Name', OUTPUT_SORT_ADDED: 'Date added', OUTPUT_SORT_SCORE: 'Health score'}
assert set(DYNAMIC_SORTS) <= set(ITEM_SORT_WORDS)
DIRECTION_WORDS = {OUTPUT_SORT_NAME: {'1': 'A to Z', '-1': 'Z to A'},
                   OUTPUT_SORT_ADDED: {'1': 'Oldest first', '-1': 'Newest first'},
                   OUTPUT_SORT_CHANGED: {'1': 'Oldest first', '-1': 'Newest first'},
                   OUTPUT_SORT_SCORE: {'1': 'Worst first', '-1': 'Best first'}}
#: The keys whose first pick puts the most recent or the best first.
_STARTS_HIGH = (OUTPUT_SORT_ADDED, OUTPUT_SORT_CHANGED, OUTPUT_SORT_SCORE)


def _sort_menu(keys: dict) -> list:
    """A stored order as static/js/sort-menu.js draws it (design/standard.md 4.15): each key, the
    way it starts and the words for each way; Manual and the provider's order are fixed, as they
    have no direction."""
    def way(words):
        return words if words[:2] in ('A ', 'Z ') else words[0].lower() + words[1:]
    menu = []
    for k, label in keys.items():
        dirs = DIRECTION_WORDS.get(k)
        if dirs is None:
            menu.append({'k': k, 'label': label, 'fixed': True})
        else:
            menu.append({'k': k, 'label': label, 'start': -1 if k in _STARTS_HIGH else 1,
                         'up': way(dirs['1']), 'down': way(dirs['-1'])})
    return menu


#: The categories' Sort.
_CATEGORY_SORT_MENU = _sort_menu(CATEGORY_SORT_WORDS)
assert [m['k'] for m in _CATEGORY_SORT_MENU] == list(CATEGORY_SORT_WORDS)

#: The short name of what a row is, for the category page's What it is filter.
_KIND_LABEL = {output_feed.KIND_CHANNEL: 'Channel', output_feed.KIND_GROUP: 'Merged channel',
               output_feed.KIND_SPORTS: 'Sports channel', output_feed.KIND_UP_NEXT: 'Up next channel',
               output_feed.KIND_PIP: 'Picture in picture', output_feed.KIND_DYNAMIC: 'Channel',
               output_feed.KIND_DYNAMIC_GROUP: 'Merged channel', output_feed.KIND_LISTED: 'Channel',
               output_feed.KIND_LISTED_GROUP: 'Merged channel'}
_LEAGUE_LABEL = 'Numbered sports channels'


def _origin(cat, provider: set, leagues: set) -> str:
    """Who sends a category now (16.2): derived from the name it arrives with against what
    arrives right now, never from what is in it, since the owner moves things in and out."""
    if cat.origin == OUTPUT_CATEGORY_MADE:
        return ORIGIN_MADE
    if cat.origin == OUTPUT_CATEGORY_DYNAMIC:
        return ORIGIN_SEARCH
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


def _status(rows: list, lead_view: dict) -> tuple:
    """(STATUS_*, the reason in words) of an item from its feed rows. Every state is named."""
    if any(r.offered for r in rows):
        if lead_view['problem']:
            return STATUS_PROBLEM, f"{STATUS_WORDS[STATUS_PROBLEM][2]}: {lead_view['problem']}"
        return STATUS_IN, STATUS_WORDS[STATUS_IN][2]
    listed = rows[0].kind in output_feed.LISTED_KINDS
    if listed and rows[0].on_output and rows[0].held_state:
        state = _HELD_STATUS[rows[0].held_state]
        return state, rows[0].held_back or OWN_STATUS_WORDS[state][2]
    would = [r for r in rows if r.on_output and not r.left_out]
    if would and any(r.category_hidden for r in would):
        return STATUS_CATHID, STATUS_WORDS[STATUS_CATHID][2]
    if any(not r.on_output for r in rows):
        if listed:
            return STATUS_OFF, OWN_STATUS_WORDS[STATUS_OFF][2]
        # A channel or a group is in the TV Guide too; ChannelBin's own channels are not.
        guide = ' It stays in your TV Guide.' if rows[0].kind in (output_feed.KIND_CHANNEL, output_feed.KIND_GROUP) else ''
        return STATUS_OFF, STATUS_WORDS[STATUS_OFF][2] + guide
    why = next((r.left_out for r in rows if r.left_out), '')
    return STATUS_UNLISTED, (f'Not on the output right now: {why}. It keeps its place here.' if why
                             else STATUS_WORDS[STATUS_UNLISTED][2])


def _low_score(group: list, failing_below) -> bool:
    """Whether an item a player gets would play from a channel whose health score is under
    `failing_below` (health_bands.failing_threshold()): the channel itself, or the member a
    group would pick right now (FeedRow.plays). The score is the one every page shows, the
    manual adjustment included (channel_groups.effective_score). A channel never measured has
    no score and is not low."""
    from .channel_groups import effective_score
    if failing_below is None:
        return False
    for row in group:
        ch = row.plays if row.offered else None
        if ch is not None and ch.health_score is not None and effective_score(ch) < failing_below:
            return True
    return False


def channel_counts(rows: list, facts: dict, failing_below=None) -> dict:
    """What a list of catalog rows sends, counted as Channels on the IPTV output counts it
    (16.10), for its chips and line and for the IPTV Output page's summary alike: `listed`, the
    channel numbers a player lists (a league's numbers and a swapped copy each count), in
    `categories` (by id: two sent under one name are two), `by_search` of them in a category a
    search fills, and over the items a page shows as one
    row, `all` of them, the `hidden` ones (Off the output or Category hidden), the `problem` ones
    (Cannot play) and the `low_score` ones (sent and playable, from a channel scoring under
    `failing_below`; never also counted as a problem). `facts` is {feed id: RowFacts.view()}."""
    items = {}
    for row in rows:
        # A search's channels share their category's one item, and each is a row of its own.
        # So are a collection's in a category of the owner's own.
        own_row = not row.item_id or row.kind in output_feed.DYNAMIC_KINDS + output_feed.LISTED_KINDS
        items.setdefault(('row', output_feed.lineup_key(row.feed_id)) if own_row else row.item_id, []).append(row)
    statuses = [_status(group, facts[group[0].feed_id])[0] for group in items.values()]
    low_score = sum(1 for st, group in zip(statuses, items.values())
                    if st == STATUS_IN and _low_score(group, failing_below))
    offered = [r for r in rows if r.offered]
    listed, categories = len(offered), len({r.category_id for r in offered})
    by_search = sum(1 for r in offered if r.kind in output_feed.DYNAMIC_KINDS)
    counts = {'all': len(statuses), 'listed': listed, 'categories': categories, 'by_search': by_search,
              'hidden': sum(1 for st in statuses if st in (STATUS_OFF, STATUS_CATHID)),
              'problem': sum(1 for st in statuses if st == STATUS_PROBLEM), 'low_score': low_score}
    counts['words'] = {
        'listed': f"{counted(listed, 'channel')} in {counted(categories, 'category', 'categories')}",
        # A search's channels are counted apart from the TV Guide's and ChannelBin's own (17.14).
        'by_search': counted(by_search, 'channel') if by_search else '',
        'hidden': counted(counts['hidden'], 'channel'), 'problem': counted(counts['problem'], 'channel')}
    return counts


def _account(account) -> dict:
    if account is None:
        return None
    return {'name': account.name, 'color': account.color,
            'url': url_for('accounts.account_detail', account_id=account.id)}


def _plays(lead, views: list, status: str) -> dict:
    """Plays from, as the IPTV Output page's card said it (DESIGN-output-feed.md 16.10): what a
    play would come from if a player tuned in now, `text` in words, with the `channel` and
    `account` it is on where it is one of the provider's, and `sub`, a line under it saying more
    (for a sports channel, where the game plays from, or the next game)."""
    v = views[0]
    out = {'text': '', 'sub': '', 'channel': None, 'account': None, 'warn': False,
           'how': v['how'], 'how_tip': v['how_tip']}
    if status == STATUS_PROBLEM or (v['problem'] and not v['category_hidden']):
        out.update(text=v['problem'], warn=True)
    elif lead.kind == output_feed.KIND_SPORTS and not lead.row.is_team:
        # A league's numbered channels: each game a tune-in would play now and the number it is
        # on, or the next game when none is near.
        games = [f"{x['sports_now']}, {x['sports_when']}, on {x['name']}" for x in views if x.get('sports_now')]
        if games:
            more = f'; and {len(games) - 2} more on its other channels' if len(games) > 2 else ''
            out['text'] = '; '.join(games[:2]) + more
        else:
            out['text'] = 'Nothing on right now'
            out['sub'] = next((f"{x['note']}, on {x['name']}" for x in views if x['note'].startswith('Next: ')),
                              views[0]['note'])
    elif lead.kind == output_feed.KIND_SPORTS:
        out['text'] = f"{v['sports_now']}, {v['sports_when']}" if v.get('sports_now') else 'Nothing on right now'
        out['sub'] = v['note']
    elif lead.kind == output_feed.KIND_PIP and v['pip']:
        out['text'] = ', '.join(f"{w['label']}: {w['channel']['name'] if w['channel'] else w['text']}"
                                for w in v['pip'])
    elif lead.kind in (output_feed.KIND_UP_NEXT, output_feed.KIND_PIP):
        out['text'] = "ChannelBin's own picture"
    elif v['plays']:
        plays = v['plays']
        if plays['name']:
            out['channel'] = {'name': plays['name'], 'url': plays['url']}
        out['account'] = _account(plays['account'])
        out['text'] = v['note']
    return out


def _listed_score(row):
    """The health score of a channel in a category of the owner's own, as the bar reads it; a merged
    channel's is its best channel's. None when nothing was measured."""
    from .channel_groups import effective_score
    channels = ([m.channel for m in row.row.memberships if m.channel is not None]
                if row.kind in output_feed.MERGED_KINDS else [row.row])
    return max((effective_score(ch) for ch in channels if ch.health_score is not None), default=None)


def _listed_view(row, lg, ctx: dict) -> dict:
    """What _item_view() says of a channel in a category of the owner's own beside every other
    row: the entry it came with, how it got there, its own switch, and where else a player finds
    it. What is in the category is the same for every login, so its switch is locked for one."""
    tip = ('On the output.\nThe same for every login. Pick Everyone in Arranging for to change it.' if lg is not None
           else 'On the output.\nOff keeps this category from sending it. Anywhere else it is has its own switch.')
    return {'listing': output_feed.decode_feed_id(row.feed_id)[1], 'entry': row.entry_id,
            'block': row.entry_id if row.entry_name else 0, 'from': row.entry_name or 'By hand',
            'score': _listed_score(row),
            'switch': {'feed': row.feed_id, 'on': bool(row.on_output), 'can': lg is None, 'tip': tip}}


def _item_view(rows: list, item, ctx: dict, moved_here: set) -> dict:
    """One item as both pages show it: `rows` are its feed rows, in order, and `item` its
    output_items row (None for one not recorded yet). `moved_here` is the item ids the login
    being arranged has somewhere else in this category than everyone has them."""
    arr, lg, facts = ctx['arr'], ctx['login'], ctx['facts']
    cats = arr.cats
    lead = rows[0]
    views = [facts[r.feed_id] for r in rows]
    offered = [r for r in rows if r.offered]
    numbered = lead.kind == output_feed.KIND_SPORTS and not lead.row.is_team
    if numbered:
        real = (lead.name if len(rows) == 1
                else f'{lead.row.league.name} {lead.row.row.number} to {rows[-1].row.row.number}')
        kind_text = numbered_summary(len(rows), len(offered), ' that move together')
        kind_label = _LEAGUE_LABEL
    elif lead.kind == output_feed.KIND_PIP and len(rows) > 1:
        real = lead.name
        kind_text = 'Picture-in-picture channel, with its swapped copy right after it'
        kind_label = _KIND_LABEL[lead.kind]
    else:
        real = lead.name
        kind_text = views[0]['sub'] if lead.kind in (output_feed.KIND_SPORTS, output_feed.KIND_UP_NEXT) \
            else KIND_TEXT[lead.kind]
        kind_label = _KIND_LABEL[lead.kind]
    # One a channel collection brings to a category of the owner's own has no item, so a login has
    # no name of its own for it (output_listings.rename() is everyone's).
    listed = lead.kind in output_feed.LISTED_KINDS
    in_block = bool(listed and lead.entry_name)
    can = renamable(lead.kind) and not (in_block and lg is not None)
    sent = lead.sent_name if can else real
    status, why = _status(rows, views[0])
    home = cats.get(item.home_category_id) if item is not None else None
    moved = item is not None and home is not None and item.category_id != home.id
    # A channel the provider has filed somewhere else since it was placed stays where it is
    # (16.2); the page says what it arrives as now. Only for a channel still where it arrived:
    # one the owner moved is not where it arrives on purpose. A group's arriving category is its
    # lead member's, which changes with health, so a group is not told this.
    refiled = ''
    if (item is not None and not moved and home is not None and lead.kind == output_feed.KIND_CHANNEL
            and home.source_key is not None and source_key(lead.arrives_in) != home.source_key
            and _origin(home, ctx['provider'], ctx['leagues']) != ORIGIN_NOBODY):
        refiled = lead.arrives_in
    everyone = ((item.name if item is not None else '') or lead.given_name or real) if can else real
    own_name = bool(lg is not None and item is not None and can and arr.own_item_name(item))
    own_cat = item.category_id if lg is not None and item is not None and arr.moved_for_login(item) else None
    own_place = bool(item is not None and item.id in moved_here)
    # The switch is the row's own (set_on_output() for every login); a league's numbers are
    # turned on from its page in Sports, and a login's view cannot change everyone's.
    switch = {'feed': lead.feed_id, 'on': bool(lead.on_output), 'can': views[0]['switchable'] and not numbered,
              'tip': views[0]['switch_tip']}
    if numbered:
        switch['tip'] = "Turned on and off from the league's page in Sports."
    elif lg is not None and switch['can']:
        switch['can'] = False
        switch['tip'] = (f'On the output is for every login. To leave it out for {lg.name or lg.username} '
                         'alone, use Choose channels on the IPTV Output page.')
    if numbered:
        shown = [r for r in rows if r.offered]
        previews = [{'name': r.name, 'feed': r.feed_id, 'channel': None, 'why': ''} for r in shown]
        if not previews:
            previews = [{'name': lead.name, 'feed': lead.feed_id, 'channel': None,
                         'why': 'None of its channels is listed today.'}]
    else:
        p = views[0]['preview']
        previews = [{'name': lead.name, 'feed': p['feed'], 'channel': p['channel'], 'why': p['why']}]
    keys = arr.keys or {}
    score = keys[item.id][1] if item is not None and item.id in keys else None
    nums = [r.num for r in offered]
    view = {
        'id': 0 if in_block else lead.item_id, 'feed_id': lead.feed_id, 'name': sent, 'real': real, 'everyone': everyone,
        'renamed': can and sent != real, 'renamed_all': bool(can and ((item is not None and item.name) or lead.given_name)),
        'renamable': can, 'kind': 'league' if numbered else lead.kind, 'kind_label': kind_label,
        'kind_text': kind_text, 'url': views[0].get('url', '') if not lead.kind == output_feed.KIND_PIP else '',
        'num': _span(nums), 'num_sort': nums[0] if nums else None, 'sent': len(nums),
        'status': status, 'why': why, 'score': score,
        'low': status == STATUS_IN and _low_score(rows, ctx['failing_below']),
        'plays': _plays(lead, views, status),
        'switch': switch, 'watching': sum(v['watching'] for v in views), 'previews': previews,
        'home_id': home.id if moved else 0, 'home_name': category_name(home) if moved else '',
        'refiled': refiled, 'first': False, 'last': False,
        'own_name': own_name, 'own_cat': own_cat is not None,
        'everyone_cat': category_name(cats[item.category_id]) if own_cat is not None else '',
        'own_place': own_place, 'differs': own_name or own_cat is not None or own_place,
        'tip': '\n'.join(r.name + ('' if r.offered else ' (not listed now)') for r in rows) if len(rows) > 1 else '',
        'hay': ' '.join({sent, real, everyone} | {r.name for r in rows}).lower(),
    }
    if listed:
        view.update(_listed_view(lead, lg, ctx))
    return view


def _member_status(member, row, view) -> tuple:
    """(STATUS_*, the reason in words) of one channel of a category built on a channel
    collection. `row` is its feed row in this build, None when the build has none for it; `view`
    that row's facts. Only a channel the collection holds reaches here (_member_items()). One
    turned off for players says so whatever else is true of it (D20), and every state is named."""
    if member.left_out_at is not None or member.state == DYNAMIC_NO_MATCH:
        raise ValueError(f'member {member.id} is not in its channel collection right now')
    if member.output_off_at is not None:
        return STATUS_OFF, DYNAMIC_STATUS_WORDS[STATUS_OFF][2]
    if member.state == DYNAMIC_UNDER_BAR:
        return STATUS_UNDER, member.reason or DYNAMIC_STATUS_WORDS[STATUS_UNDER][2]
    if member.state == DYNAMIC_WAITING:
        return STATUS_WAITING, member.reason or DYNAMIC_STATUS_WORDS[STATUS_WAITING][2]
    if member.state != DYNAMIC_IN:
        raise ValueError(f'unknown dynamic member state {member.state!r}')
    if row is None:
        return STATUS_UNLISTED, "Not one of this login's channels."
    if row.offered:
        if view['problem']:
            return STATUS_PROBLEM, f"{STATUS_WORDS[STATUS_PROBLEM][2]}: {view['problem']}"
        return STATUS_IN, STATUS_WORDS[STATUS_IN][2]
    if row.category_hidden and not row.left_out:
        return STATUS_CATHID, STATUS_WORDS[STATUS_CATHID][2]
    return STATUS_UNLISTED, f'Not sent: {row.left_out}.' if row.left_out else DYNAMIC_STATUS_WORDS[STATUS_UNLISTED][2]


def _member_switch(member, ctx: dict) -> dict:
    """A member's On the output switch (D20): the category's own answer, the same for every
    login, so it is dimmed while arranging for one."""
    on = member.output_off_at is None
    if ctx['login'] is not None:
        return {'feed': 0, 'member': member.id, 'on': on, 'can': False,
                'tip': 'On the output.\nThe same for every login. Pick Everyone in Arranging for to change it.'}
    return {'feed': 0, 'member': member.id, 'on': on, 'can': True,
            'tip': 'On the output.\nOn: IPTV players get it from this category. Off: they do not, and it '
                   'stays in the channel collection.'}


def _measured(member, ch, ctx: dict, checks_off: bool = False) -> dict:
    """What the checks say about one channel of a dynamic category: its score as the bar
    reads it, the picture its latest passing check measured, when it was last checked and
    how, and which parts of the bar it misses, each with its words (17.7, 17.14)."""
    from .channel_groups import effective_score
    from .dynamic_categories import judge_group, picture_height
    from .database import TEST_STATUS_COMPLETED
    if ch is None:
        # A channel group with no channel it could play from: nothing was measured for it.
        return {'score': None, 'format': '', 'format_sort': None, 'checked': '', 'checked_sort': None,
                'checked_ok': False, 'checked_on': '', 'checks_off': False, 'miss': {}}
    last, passed = ctx['dyn_last'].get(ch.id), ctx['dyn_passed'].get(ch.id)
    height = picture_height(passed.resolution) if passed is not None else None
    fps = round(passed.fps) if passed is not None and passed.fps else None
    misses = {}
    if member.state != DYNAMIC_NO_MATCH:
        # judge_group() is judge() for a channel that is there, so one call reads both kinds.
        misses = judge_group(ctx['dyn_bar'], ch, last, passed, checks_on=not checks_off).misses
    return {
        'score': effective_score(ch) if ch.health_score is not None else None,
        'format': f'{height}p{fps or ""}' if height else '', 'format_sort': height,
        'checked': ctx['dyn_when'](last.test_ended_at) if last is not None else '',
        'checked_sort': last.test_ended_at.isoformat() if last is not None else None,
        'checked_ok': last is not None and last.status == TEST_STATUS_COMPLETED,
        # The account whose copy of this stream the check ran on, '' when it ran on this row.
        'checked_on': ctx.get('dyn_checked_on', {}).get(ch.id, ''),
        'checks_off': checks_off or not ch.test_enabled,
        'miss': misses,
    }


def _member_item(member, ch, row, ctx: dict, name: str) -> dict:
    """One channel of a dynamic category as both pages show it, in the shape _item_view() gives an
    arranged item, so one table draws either. It has no item of its own (`id` 0): it is not
    renamed or moved, and its On the output switch is its category's own (`member`, D20). `name`
    is the one a player is sent."""
    view = ctx['facts'][row.feed_id] if row is not None else None
    status, why = _member_status(member, row, view)
    # One account view for all its channels: building it per row is a url_for() per row.
    views = ctx['account_views']
    if ch.account_id not in views:
        views[ch.account_id] = _account(ctx['accounts'].get(ch.account_id))
    account = views[ch.account_id]
    plays = {'text': '', 'sub': '', 'channel': None, 'account': account, 'warn': False, 'how': '', 'how_tip': ''}
    if view is not None:
        plays.update(how=view['how'], how_tip=view['how_tip'])
        if view['problem'] and status in (STATUS_PROBLEM, STATUS_UNLISTED):
            plays.update(text=view['problem'], warn=True)
    num = row.num if row is not None and row.offered else 0
    since = format_local(member.state_since if member.left_out_at is None else member.left_out_at,
                         'date', none_value='', tz=ctx['tz'], h24=False)
    return {
        'id': 0, 'member': member.id, 'feed_id': output_feed.feed_id_for_dynamic(member.id),
        'name': name, 'real': name, 'everyone': name, 'renamed': False, 'renamed_all': False,
        'renamable': False, 'kind': output_feed.KIND_DYNAMIC, 'kind_label': 'Channel', 'kind_text': 'Channel',
        'url': ctx['channel_url'](ch.id),
        'num': str(num) if num else '', 'num_sort': num or None, 'sent': 1 if num else 0,
        'status': status, 'why': why, 'plays': plays, **_measured(member, ch, ctx),
        'switch': _member_switch(member, ctx), 'out_off': member.output_off_at is not None,
        'watching': view['watching'] if view is not None else 0,
        'previews': [{'name': name, 'feed': None, 'channel': ch.id, 'why': ''}],
        'home_id': 0, 'home_name': '', 'refiled': '', 'first': False, 'last': False,
        'own_name': False, 'own_cat': False, 'everyone_cat': '', 'own_place': False, 'differs': False,
        'tip': '', 'hay': (name if name == ch.name else f'{name} {ch.name}').lower(),
        'left_out': member.left_out_at is not None, 'matches': member.state != DYNAMIC_NO_MATCH,
        'since': since, 'since_sort': (member.left_out_at or member.state_since).isoformat(),
        'is_group': False, 'by_hand': False,
    }


def _group_member_item(member, group, serving, row, ctx: dict) -> dict:
    """One channel group of a dynamic category (17.13), in _member_item()'s shape. `serving` is
    the channel it would play from now (channel_collections.serving_channels()), None when it
    has none: what its score, picture and last check are read from, since that is what the bar
    judges it by. `by_hand` says the owner added it, so its menu takes it out again."""
    view = ctx['facts'][row.feed_id] if row is not None else None
    status, why = _member_status(member, row, view)
    feed_id = output_feed.feed_id_for_dynamic(member.id, group=True)
    plays = {'text': '', 'sub': '', 'channel': None, 'account': None, 'warn': False, 'how': '', 'how_tip': ''}
    if serving is not None:
        views = ctx['account_views']
        if serving.account_id not in views:
            views[serving.account_id] = _account(ctx['accounts'].get(serving.account_id))
        plays.update(channel={'name': serving.name, 'url': ctx['channel_url'](serving.id)},
                     account=views[serving.account_id],
                     text=f"The best of {counted(ctx['dyn_group_counts'][group.id].channels, 'channel')}"
                          " in the merged channel right now")
    else:
        plays.update(text='No channel in the merged channel can be played', warn=True)
    if view is not None:
        plays.update(how=view['how'], how_tip=view['how_tip'])
        if view['problem'] and status in (STATUS_PROBLEM, STATUS_UNLISTED):
            plays.update(text=view['problem'], warn=True, channel=None, account=None)
    num = row.num if row is not None and row.offered else 0
    since = format_local(member.state_since if member.left_out_at is None else member.left_out_at,
                         'date', none_value='', tz=ctx['tz'], h24=False)
    kind_text = 'Merged channel, added by you' if member.added_at is not None else 'Merged channel'
    return {
        'id': 0, 'member': member.id, 'feed_id': feed_id,
        'name': group.name, 'real': group.name, 'everyone': group.name, 'renamed': False, 'renamed_all': False,
        'renamable': False, 'kind': output_feed.KIND_DYNAMIC_GROUP, 'kind_label': 'Merged channel',
        'kind_text': kind_text, 'url': url_for('channel_groups.group_detail', group_id=group.id),
        'num': str(num) if num else '', 'num_sort': num or None, 'sent': 1 if num else 0,
        'status': status, 'why': why, 'plays': plays,
        **_measured(member, serving, ctx,
                    checks_off=serving is not None and (group.id, serving.id) in ctx['dyn_group_off']),
        'switch': _member_switch(member, ctx), 'out_off': member.output_off_at is not None,
        'watching': view['watching'] if view is not None else 0,
        'previews': [{'name': group.name, 'feed': feed_id, 'channel': None,
                      'why': '' if serving is not None else 'No channel in the merged channel can be played.'}],
        'home_id': 0, 'home_name': '', 'refiled': '', 'first': False, 'last': False,
        'own_name': False, 'own_cat': False, 'everyone_cat': '', 'own_place': False, 'differs': False,
        'tip': '', 'hay': f"{group.name} {serving.name if serving is not None else ''}".lower(),
        'left_out': member.left_out_at is not None, 'matches': member.state != DYNAMIC_NO_MATCH,
        'since': since, 'since_sort': (member.left_out_at or member.state_since).isoformat(),
        'is_group': True, 'by_hand': member.added_at is not None,
    }


def _sent_item(row, ctx: dict) -> dict:
    """One channel a dynamic category sends, for the list page's row of it: built from its feed
    row alone, with no read of its member row."""
    view = ctx['facts'][row.feed_id]
    if row.offered:
        status = STATUS_PROBLEM if view['problem'] else STATUS_IN
        why = f"{STATUS_WORDS[STATUS_PROBLEM][2]}: {view['problem']}" if view['problem'] else STATUS_WORDS[STATUS_IN][2]
    elif row.category_hidden and not row.left_out:
        status, why = STATUS_CATHID, STATUS_WORDS[STATUS_CATHID][2]
    else:
        status = STATUS_UNLISTED
        why = f'Not sent: {row.left_out}.' if row.left_out else STATUS_WORDS[STATUS_UNLISTED][2]
    num = row.num if row.offered else 0
    return {'id': 0, 'feed_id': row.feed_id, 'name': row.name, 'real': row.name, 'renamed': False,
            'low': status == STATUS_IN and _low_score([row], ctx['failing_below']),
            'kind': row.kind, 'kind_label': _KIND_LABEL[row.kind], 'kind_text': _KIND_LABEL[row.kind],
            'url': view['url'],
            'num': str(num) if num else '', 'num_sort': num or None, 'sent': 1 if num else 0,
            'status': status, 'why': why, 'watching': view['watching'], 'own_cat': False,
            'hay': row.name.lower()}


def checked_on_accounts(latest: dict) -> dict:
    """{channel id: account name} for each channel whose latest check ran on another account's
    copy of its stream (app/test_lookup.py): the account that copy is on, which the Last
    checked cell names. One query per 900 copies that stood in."""
    from .database import Account
    from .db_utils import chunked
    stood_in = {cid: t.channel_id for cid, t in latest.items() if t.channel_id != cid}
    names = {}
    for ids in chunked(sorted(set(stood_in.values())), 900):
        names.update(db.session.query(Channel.id, Account.name)
                     .join(Account, Account.id == Channel.account_id)
                     .filter(Channel.id.in_(ids)).all())
    return {cid: names.get(other, '') for cid, other in stood_in.items()}


def _member_items(cat, dyn, rows: list, ctx: dict) -> list:
    """Every channel and channel group the category's channel collection holds right now, for
    the category's page, in the category's own sort (dynamic_categories.in_order()): the
    order a player gets the ones it is sent, with one that is not sent at the place it would
    take. So a row's On the output switch, and a bar's verdict, never move it
    (dev/changelog/2265). One the collection left out or no longer finds is not the category's to show:
    it is on the collection's page. One query for the channels, two per 900 of them for their
    latest checks, and a fixed number more when the collection holds a group."""
    from .database import ChannelGroup
    from .channel_collections import _checked_filter, serving_channels, unchecked_in_groups
    from . import provider_lineups
    from .dynamic_categories import bar_of, check_time_words, in_order
    from .test_lookup import latest_finished_tests_by_channel
    by_feed = {r.feed_id: r for r in rows}
    # A channel member is a provider channel, shown as its lead carrier.
    found = (db.session.query(OutputDynamicMember, Channel)
             .join(ProviderChannel, ProviderChannel.id == OutputDynamicMember.provider_channel_id)
             .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
             .filter(OutputDynamicMember.collection_id == dyn.collection_id, _checked_filter()).all())
    group_members = OutputDynamicMember.query.filter(OutputDynamicMember.collection_id == dyn.collection_id,
                                                     OutputDynamicMember.group_id.isnot(None),
                                                     _checked_filter()).all()
    groups, serving = {}, {}
    ctx['dyn_group_off'] = set()
    if group_members:
        group_ids = sorted({m.group_id for m in group_members})
        serving = serving_channels(group_ids)
        ctx['dyn_group_off'] = unchecked_in_groups(group_ids)
        from .channel_groups import channel_counts, member_eager_options
        groups = {g.id: g for g in ChannelGroup.query.filter(ChannelGroup.id.in_(group_ids))
                  .options(*member_eager_options())}
        ctx['dyn_group_counts'] = channel_counts(group_ids)
    ids = [ch.id for _m, ch in found] + [ch.id for ch in serving.values() if ch is not None]
    ctx.update(dyn_bar=bar_of(dyn), dyn_when=check_time_words(ctx['tz'], ctx['h24']),
               dyn_last=latest_finished_tests_by_channel(ids),
               dyn_passed=latest_finished_tests_by_channel(ids, passed_only=True))
    ctx['dyn_checked_on'] = checked_on_accounts(ctx['dyn_last'])
    names = provider_lineups.named(ch.provider_channel_id for _m, ch in found)
    held = []
    for member, ch in found:
        feed_id = output_feed.feed_id_for_dynamic(member.id)
        # The name a lineup gives it is the one a player is sent.
        held.append((member, ch, _member_item(member, ch, by_feed.get(feed_id), ctx,
                                              provider_lineups.shown_name(names, ch))))
    for member in group_members:
        group = groups.get(member.group_id)
        if group is None:
            continue    # deleted under this page: its teardown takes the row
        feed_id = output_feed.feed_id_for_dynamic(member.id, group=True)
        held.append((member, group, _group_member_item(member, group, serving.get(group.id), by_feed.get(feed_id), ctx)))
    return [item for _member, _held, item in in_order(held, dyn, lambda one: one[2]['name'])]


def _source_view(dyn, check, ctx: dict) -> dict:
    """What a category's Settings tab says about where its channels come from
    (DESIGN-collections.md D5, D13): its channel collection by name with a link, how the
    collection is filled, how many channels it holds, and the collection's health check in a
    line. None of it is changed here: the search, what was added and left out, the check and
    the history are the collection's own page's. Two small queries."""
    from .channel_collections import _checked_filter
    from .database import ChannelCollection
    coll = db.session.get(ChannelCollection, dyn.collection_id)
    if coll is None:
        return None
    held = OutputDynamicMember.query.filter(OutputDynamicMember.collection_id == coll.id,
                                            _checked_filter()).count()
    if check is None:
        check_words = 'It has no health check, which should not happen.'
    else:
        check_words = check['schedule']['label']
        if check['schedule'].get('next_run_et'):
            check_words += f", next run {check['schedule']['next_run_et']}"
        check_words += f". Last run {check['last_run']}." if check.get('last_run') else '. It has not run yet.'
    return {'id': coll.id, 'name': coll.name or '', 'by_search': bool(coll.search_params),
            'url': url_for('channel_collections.collection_page', collection_id=coll.id),
            'settings_url': url_for('channel_collections.collection_page', collection_id=coll.id, tab='settings'),
            'history_url': url_for('channel_collections.collection_page', collection_id=coll.id, tab='history'),
            'held': held, 'held_words': counted(held, 'channel'),
            'waiting': coll.refresh_waiting or '', 'error': coll.refresh_error or '',
            'follows': bool(dyn.name_follows), 'check': check_words}


def _bar_view(dyn, items: list) -> dict:
    """The bar card: the bar in words, its stored parts for the Edit dialog, and how many of
    the collection's channels are in, under it and waiting (17.7)."""
    from .dynamic_categories import BAR_HEIGHTS, bar_of
    bar = bar_of(dyn)
    matching = items    # every one is a channel the collection holds (_member_items())
    return {'set': bar.set, 'words': bar.words(), 'alive': bar.alive, 'min_score': bar.min_score,
            'min_height': bar.min_height, 'heights': list(BAR_HEIGHTS),
            'under': sum(1 for it in matching if it['status'] == STATUS_UNDER),
            'waiting': sum(1 for it in matching if it['status'] == STATUS_WAITING),
            'never': sum(1 for it in matching if not it['checked'] and not it['checks_off']),
            'checks_off': sum(1 for it in matching if it['checks_off']),
            'matching': len(matching)}


def _own_bar_view(category_id: int, items: list) -> dict:
    """_bar_view() for a category of the owner's own (D25): its bar judges what a collection
    brings, so only those are counted."""
    from .dynamic_categories import BAR_HEIGHTS, REASON_CHECKS_OFF, bar_of
    bar = bar_of(db.session.get(OutputCategoryBar, category_id) or OutputCategoryBar(bar_alive=False))
    brought = [it for it in items if it.get('block')]
    return {'set': bar.set, 'words': bar.words(), 'alive': bar.alive, 'min_score': bar.min_score,
            'min_height': bar.min_height, 'heights': list(BAR_HEIGHTS),
            'under': sum(1 for it in brought if it['status'] == STATUS_UNDER),
            'waiting': sum(1 for it in brought if it['status'] == STATUS_WAITING),
            'checks_off': sum(1 for it in brought if it['why'] == REASON_CHECKS_OFF),
            'matching': len(brought)}


def _blocks(cat, items: list, arr) -> list:
    """The channel collections in a category of the owner's own, each with what its block's head
    says: its channels, how many are sent and their numbers, and the category it is by itself, if
    it is one. One that holds nothing is among them, since it can be taken out. Two queries."""
    from .database import ChannelCollection, OutputEntry
    from .dynamic_categories import categories_by_collection
    entries = {i.item_id: i.id for i in arr.items.values()
               if i.item_kind == OUTPUT_ITEM_ENTRY and i.category_id == cat.id}
    found = (db.session.query(OutputEntry.id, ChannelCollection).join(
        ChannelCollection, ChannelCollection.id == OutputEntry.collection_id)
        .filter(OutputEntry.category_id == cat.id).all())
    own = categories_by_collection([coll.id for _e, coll in found])
    out = []
    for entry_id, coll in found:
        if entry_id not in entries:
            continue    # no place recorded yet: the list page's button records it
        mine = [it for it in items if it.get('block') == entry_id]
        nums = [it['num_sort'] for it in mine if it['num_sort'] is not None]
        own_id, own_name = own.get(coll.id, (0, ''))
        out.append({'id': entries[entry_id], 'entry': entry_id, 'name': coll.name or '',
                    'url': url_for('channel_collections.collection_page', collection_id=coll.id),
                    'by_search': bool(coll.search_params), 'n': len(mine), 'sent': len(nums),
                    'range': [min(nums), max(nums)] if nums else [], 'own_id': own_id, 'own_name': own_name})
    return out


#: How a TV Guide row came to be in a category of the owner's own, in its Added as column.
FROM_MOVED, FROM_ARRIVED = 'Moved in', 'Arrived here'


def _own_context(cat, view: dict, build: dict) -> dict:
    """What the page of a category of the owner's own draws beside any category's: each row's Also
    in, its collections as blocks, and `things`, the item ids of its rows and blocks in the order
    players get them, which is what an arrow steps through."""
    from .channel_collections import held_filter
    from .database import ChannelCollection, OutputEntry
    from .output_listings import places_of, target_of
    arr, items = build['arr'], view['items']
    blocks = _blocks(cat, items, arr)
    by_entry = {b['entry']: b for b in blocks}
    places = places_of(build['by_feed'].values())
    held = {}
    if blocks:
        for name, pc, group_id in (db.session.query(ChannelCollection.name, OutputDynamicMember.provider_channel_id,
                                                    OutputDynamicMember.group_id)
                                   .join(OutputEntry, OutputEntry.collection_id == OutputDynamicMember.collection_id)
                                   .join(ChannelCollection, ChannelCollection.id == OutputEntry.collection_id)
                                   .filter(OutputEntry.category_id == cat.id, held_filter())):
            held.setdefault((pc, group_id), name or '')
    for it in items:
        row = build['by_feed'][it['feed_id']]
        block = by_entry.get(it.get('block'))
        # The head of its block says the collection is a category too.
        skip = {cat.id, block['own_id'] if block else 0}
        it['also'] = sorted({name for cid, name in places.get(target_of(row), {}).items() if cid not in skip},
                            key=str.lower)
        it.setdefault('from', FROM_MOVED if it['home_id'] else FROM_ARRIVED)
        # Taken out, it stays: a collection in here holds it too.
        it['through'] = '' if it.get('block') or not it.get('entry') else held.get(target_of(row), '')
    shown = {it['id'] for it in items if it['id']} | {b['id'] for b in blocks}
    things = [iid for iid in arr.order_in(cat.id) if iid in shown]
    for one in [it for it in items if it['id']] + blocks:
        one['first'], one['last'] = one['id'] == things[0], one['id'] == things[-1]
    return {'blocks': blocks, 'things': things,
            'hand': [it['name'] for it in items if it.get('entry') and not it.get('block')],
            'moved': [it['name'] for it in items if not it.get('entry') and it['home_id']]}


def _not_sent_words(items: list) -> str:
    """Why some of a category's channels are not sent, for the line under its name."""
    lost = sum(1 for it in items if not it['sent'])
    if not lost:
        return ''
    why = [f'{n} {words}' for n, words in (
        (sum(1 for it in items if it['status'] == STATUS_UNDER), 'under the bar'),
        (sum(1 for it in items if it['status'] == STATUS_WAITING), 'waiting for a check'),
        (sum(1 for it in items if it['status'] == STATUS_OFF), 'turned off here')) if n]
    return (f" {lost} of its {counted(len(items), 'channel')} {'is' if lost == 1 else 'are'} not sent"
            + (f" ({', '.join(why)})." if why else '.'))


def _check_estimate(job, ct_cfg: dict, count: int) -> dict:
    """How long a category's check takes, and for one in the maintenance window what the
    window's other checks leave it a night and how many nights a full pass takes (17.8). A
    default and an estimate, never a cap. The other checks' time is the busiest night's for an
    every-day check, since that is the night that decides how long a pass takes."""
    import math
    from .check_window import estimate_terms, format_window_label, window_plan
    from .fmt_utils import fmt_duration_phrase
    terms = estimate_terms(job, ct_cfg)
    seconds = terms['seconds']
    out = {'count': count, 'accounts': terms['accounts'], 'seconds': seconds, 'phrase': fmt_duration_phrase(seconds) if seconds else '',
           'window': None}
    if not (job.recurring and job.recur_use_window) or not seconds:
        return out
    plan = window_plan(ct_cfg)
    day = job.recur_day or 0
    days = [plan['days'][day]] if day else [plan['days'][d] for d in range(1, 8)]
    others = max(d['total_seconds'] for d in days)
    left = max(0, plan['window_seconds'] - others)
    ahead = sum(1 for c in plan['categories'] if c['id'] != job.id and c['recur_day'] in (0, day) or
                (c['id'] != job.id and not day))
    out['window'] = {
        'label': format_window_label(ct_cfg),
        'others': fmt_duration_phrase(others) if others else '',
        'left': fmt_duration_phrase(left) if left else '',
        'nights': math.ceil(seconds / left) if left else None,
        'shared_with': ahead,
    }
    return out


def check_view(job, cfg: dict, ctx: dict) -> dict:
    """The Health check card of a channel collection (17.8, 17.14, dev/changelog/2262), for
    its one check `job`: its schedule, its estimate, how its last run went and what it can be
    asked to do now. None when it has no check, which the card says. A fixed number of
    queries."""
    from . import check_line, check_owner
    from .channel_tester import first_test, get_status, health_check_profile_payload, no_profile_label
    from .check_window import format_window_label
    from .database import HealthCheckProfile
    from .routes.channel_groups import _action_bar_state, _schedule_ctx
    from .tester_view import with_live
    if job is None:
        return None
    ct_cfg = cfg.get('channel_testing', {})
    tester = with_live(get_status())
    state = _action_bar_state(job, tester)
    profiles = HealthCheckProfile.query.order_by(HealthCheckProfile.name).all()
    is_live = bool(tester.get('is_running') and tester.get('current_job_id') == job.id)
    # What it is on, for the card's Running now line: the channel, or how many accounts.
    on = tester['live']['on'] if tester['live'] else (first_test(tester) or {}).get('channel_name') or ''
    return {
        'job_id': job.id, 'name': job.name, 'state': state,
        'schedule': _schedule_ctx(job, ct_cfg),
        'window_label': format_window_label(ct_cfg),
        'profile_id': job.profile_id,
        'no_profile': no_profile_label(ct_cfg),
        'last_run_note': job.last_run_note,
        'profiles': [{'id': p.id, 'name': p.name} for p in profiles],
        'check_profiles': health_check_profile_payload(ct_cfg, profiles),
        'estimate': _check_estimate(job, ct_cfg, check_owner.run_count(job)),
        'last_run': format_local(job.completed_at, 'datetime', none_value='', tz=ctx['tz'], h24=ctx['h24']),
        'last_full': format_local(job.last_full_run_at, 'datetime', none_value='', tz=ctx['tz'], h24=ctx['h24']),
        'progress': ({'done': tester.get('completed_channels', 0), 'total': tester.get('total_channels', 0), 'on': on}
                     if is_live else None),
        # For the running check's own cards (channels/_check_live.html).
        'is_live': is_live, 'tester': tester,
        # A run of it waiting for the tester (app/check_line.py), beside `state`, never one of them.
        'waiting': check_line.page_view(check_line.for_job(job.id)),
    }


def history_view(owner, ctx: dict) -> dict:
    """The history of a channel collection for its page (17.11, dev/changelog/2262): one
    line per refresh that changed anything, newest first, each count a link to a search of
    exactly those channels. Three queries; a line's channels are fetched when it is opened."""
    from urllib.parse import urlencode
    from . import channel_collections
    from .channel_search import catchange_url_params
    from .database import (DYNAMIC_CHANGE_HELD, DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT,
                           DYNAMIC_CHANGE_NO_MATCH, DYNAMIC_CHANGE_UNDER, DYNAMIC_CHANGE_UNHELD,
                           DYNAMIC_CHANGE_WAITING)
    base = url_for('channels.channel_browser')
    lines, total = channel_collections.history(owner)
    counted_rows = channel_collections.row_counts([line.id for line in lines])
    out = []
    for line in lines:
        counts = []
        for kind, n, one, many in ((DYNAMIC_CHANGE_JOINED, line.joined, 'joined', 'joined'),
                                   (DYNAMIC_CHANGE_LEFT, line.left, 'left', 'left'),
                                   (DYNAMIC_CHANGE_HELD, counted_rows.get((line.id, DYNAMIC_CHANGE_HELD), 0),
                                    'held back by the bar', 'held back by the bar'),
                                   (DYNAMIC_CHANGE_UNHELD, counted_rows.get((line.id, DYNAMIC_CHANGE_UNHELD), 0),
                                    'no longer held back', 'no longer held back'),
                                   (DYNAMIC_CHANGE_WAITING, line.new_waiting, 'waiting for a check',
                                    'waiting for a check'),
                                   (DYNAMIC_CHANGE_UNDER, counted_rows.get((line.id, DYNAMIC_CHANGE_UNDER), 0),
                                    'not sent and now under the bar',
                                    'not sent and now under the bar'),
                                   (DYNAMIC_CHANGE_NO_MATCH, line.no_longer_match, 'no longer matches',
                                    'no longer match')):
            if n:
                counts.append({'text': f'{n} {one if n == 1 else many}',
                               'url': f'{base}?{urlencode(catchange_url_params(line.id, kind))}'})
        why = _TRIGGER_WORDS.get(line.trigger, '')
        if line.trigger_label:
            why = f'after {line.trigger_label}' if line.trigger in (DYNAMIC_TRIGGER_SYNC, DYNAMIC_TRIGGER_EPG) \
                else f'{why}: {line.trigger_label}' if why else line.trigger_label
        out.append({'id': line.id, 'when': format_local(line.at, 'datetime', tz=ctx['tz'], h24=ctx['h24']),
                    'why': why, 'counts': counts})
    return {'lines': out, 'total': total, 'keep_days': channel_collections.HISTORY_KEEP_DAYS}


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
    """What a login has of its own, in words, for its notice (16.10): read from what is stored, so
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


def _build(cfg: dict, login_id=None, detail: int = 0) -> dict:
    """The one build both pages draw from: every category in the order the login being arranged
    (or everyone) gets them, each with its items. A row the arrangement has no place for yet (a
    write path that missed output_arrangement.reconcile()) is listed under the category it was
    put in for this answer and counted in `unrecorded`, which the list page says with a button
    that records it. `detail` is the category whose own page asks: every row of it is drawn, where
    the list page draws the first LIST_ROWS of a category that can hold thousands."""
    login = db.session.get(OutputFeedLogin, login_id) if login_id is not None else None
    login_missing = login_id is not None and login is None
    arr = Arrangement(login.id if login is not None else None)
    rows = output_feed.catalog(cfg, everything=True, arrange_for=arr.login_id, arrangement=arr)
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
    fcfg = output_feed.feed_config(cfg)
    failing_below = failing_threshold(cfg)
    row_facts = RowFacts(cfg, rows, seen_sessions(fcfg, feed_state(fcfg, output_feed.has_login())))
    facts = {r.feed_id: row_facts.view(r) for r in rows}
    cats_by_id = arr.cats
    provider, leagues = sent_names_now()
    by_cat = {}
    dyn_rows = {}
    unrecorded = 0
    for row in rows:
        if row.kind in output_feed.DYNAMIC_KINDS:
            # A search's channels are one item to the arrangement and one row each on a page.
            dyn_rows.setdefault(row.dynamic_category, []).append(row)
            continue
        groups = by_cat.setdefault(row.category_id, [])
        # What a collection brings to a category of the owner's own is one item and a row each.
        key = (('listed', row.feed_id) if row.entry_name and row.item_id
               else row.item_id or ('row', output_feed.lineup_key(row.feed_id)))
        if not row.item_id:
            unrecorded += 1
        if groups and groups[-1][0] == key:
            groups[-1][1].append(row)
        else:
            groups.append((key, [row]))
    known = set(cats_by_id)
    # What each category holds as stored, which counts an item that is out of the guide and so
    # not among the rows: it still keeps a category from being forgotten.
    # What the owner put in one of their own is only listed there: a delete asks about the rest.
    held, put_in = {}, {}
    for item in arr.items.values():
        into = put_in if item.item_kind == OUTPUT_ITEM_ENTRY else held
        into[item.category_id] = into.get(item.category_id, 0) + 1
    login_held = {}
    for (cat_id,) in OutputLoginItem.query.filter(OutputLoginItem.category_id.isnot(None)) \
            .with_entities(OutputLoginItem.category_id):
        login_held[cat_id] = login_held.get(cat_id, 0) + 1
    cat_ids = arr.cat_ids()
    moved_cats = set()
    if arr.cat_order is not None:
        keep = in_step(cat_ids, arr.everyone_cat_ids())
        moved_cats = {cid for cid in cat_ids if cid not in keep}
    # What each dynamic category holds beside what it sends: {category id: {(state, left out): n}}.
    dyn_counts = {}
    for cat_id, state, left_out, n in (
            db.session.query(OutputDynamicCategory.category_id, OutputDynamicMember.state,
                             OutputDynamicMember.left_out_at.isnot(None), db.func.count(OutputDynamicMember.id))
            .join(OutputDynamicCategory, OutputDynamicCategory.collection_id == OutputDynamicMember.collection_id)
            .group_by(OutputDynamicCategory.category_id, OutputDynamicMember.state,
                      OutputDynamicMember.left_out_at.isnot(None))):
        dyn_counts.setdefault(cat_id, {})[(state, bool(left_out))] = n
    # The channel collection each such category is built on, and whether the category takes
    # its name (DESIGN-collections.md D12): {category id: (collection name, follows)}. One query.
    from .database import ChannelCollection
    dyn_source = {cat_id: (name or '', bool(follows)) for cat_id, name, follows in (
        db.session.query(OutputDynamicCategory.category_id, ChannelCollection.name, OutputDynamicCategory.name_follows)
        .join(ChannelCollection, ChannelCollection.id == OutputDynamicCategory.collection_id))}
    ctx = {'arr': arr, 'login': login, 'provider': provider, 'leagues': leagues, 'tz': row_facts.tz,
           'h24': row_facts.h24, 'accounts': row_facts.accounts, 'dyn_rows': dyn_rows, 'dyn_counts': dyn_counts,
           'dyn_source': dyn_source,
           'account_views': {}, 'channel_url': channel_url_maker(),
           'held': held, 'put_in': put_in, 'detail': detail, 'login_held': login_held, 'moved_cats': moved_cats, 'facts': facts,
           'failing_below': failing_below}
    views = [_category_view(cats_by_id[cat_id], by_cat.get(cat_id, []), ctx) for cat_id in cat_ids]
    # A category this answer made up for an unrecorded row (arrange()) is shown last, as it sends.
    for cat_id, groups in by_cat.items():
        if cat_id not in known:
            views.append(_category_view(None, groups, ctx, cat_id=cat_id, name=groups[0][1][0].category))
    # Two categories a player is sent under one name (16.7): a rename refuses it, but a category
    # that arrives later under a name already typed for another cannot be refused.
    names = {}
    for view in views:
        if view['sent']:
            names.setdefault(source_key(view['name']), []).append(view)
    for same in names.values():
        for view in same:
            view['shares_name'] = len(same) > 1
    for view in views:
        view['badge'] = _category_badge(view, login)
    recorded = [v for v in views if v['recorded']]
    for n, view in enumerate(recorded):
        view['first'], view['last'] = n == 0, n == len(recorded) - 1
    who = (login.name or login.username) if login is not None else ''
    # The list page's chips find channels among the rows it draws, so they count those rows:
    # every row but the ones past LIST_ROWS in a category that is cut there.
    past = {r.feed_id for mine in dyn_rows.values() for r in mine[LIST_ROWS:]}
    past |= {r.feed_id for cat_id, groups in by_cat.items() if _is_cut(cat_id, groups, detail)
             for _key, rows_ in groups[LIST_ROWS:] for r in rows_}
    drawn = (channel_counts([r for r in rows if r.feed_id not in past], facts, failing_below=failing_below)
             if past else None)
    return {'arr': arr, 'login_row': login, 'who': who, 'login_missing': login_missing, 'ctx': ctx,
            'drawn_counts': drawn, 'by_feed': {r.feed_id: r for r in rows},
            'categories': views, 'unrecorded': unrecorded, 'sent_everyone': sent_everyone,
            'counts': channel_counts(rows, facts, failing_below=failing_below)}


def _is_cut(cat_id: int, groups: list, detail: int) -> bool:
    """Whether the list page draws only the first LIST_ROWS of a category: one with something put
    in it, and more rows than that. A category's own page draws them all."""
    return (cat_id != detail and len(groups) > LIST_ROWS
            and any(rows[0].kind in output_feed.LISTED_KINDS for _key, rows in groups))


def _login_notice(build: dict) -> dict:
    """The words over a login's view (16.10): what it gets and what it has of its own. None for
    everyone."""
    login, arr = build['login_row'], build['arr']
    if login is None:
        return None
    who = build['who']
    sent = sum(c['sent'] for c in build['categories'])
    total = build['sent_everyone']
    gets = (f'{who} gets all {total} channels on the output' if sent == total
            else f'{who} gets {sent} of the {total} channels on the output')
    words = _diff_words(arr)
    msg = f'{gets}, and follows Everyone except for {join_labels(words)}.' if words else f'{gets}, and follows Everyone exactly.'
    if sent != total:
        msg += ' Which channels a login gets is Choose channels and Choose accounts on the IPTV Output page.'
    msg += f' A change here is kept for {who} only.'
    return {'msg': msg, 'has_own': arr.has_own(), 'own_cat_order': arr.cat_order is not None}


def _sort_view(keys: dict, key: str, direction: int) -> dict:
    """A sort setting as a page draws it: its choices, the one picked, and the direction's words
    (none for Manual and the provider's order, which have no direction)."""
    dirs = DIRECTION_WORDS.get(key)
    return {'keys': [[k, w] for k, w in keys.items()], 'key': key, 'dir': direction,
            'dir_words': dirs[str(direction)] if dirs else '', 'menu': _sort_menu(keys)}


def _page_common(build: dict) -> dict:
    login = build['login_row']
    return {'logins': _logins_summary(build['arr'].login_id),
            'login': {'id': login.id, 'name': build['who']} if login is not None else None,
            'login_missing': build['login_missing'], 'name_max': NAME_MAX,
            'login_notice': _login_notice(build)}


def arrange_context(cfg: dict, login_id=None) -> dict:
    """Everything templates/iptv_output_arrange.html draws, for everyone or with `login_id` for
    that login's version."""
    build = _build(cfg, login_id)
    views = build['categories']
    counts = build['counts']
    if build['drawn_counts'] is not None:
        counts = dict(counts, **{k: build['drawn_counts'][k] for k in ('all', 'hidden', 'problem', 'low_score')})
    sent = sum(c['sent'] for c in views)
    sent_categories = sum(1 for c in views if c['sent'])
    whose = f"{build['who']}'s" if build['login_row'] is not None else 'a'
    # The list's one band (design/standard.md 4.8): the order is the one players get, whatever
    # Sort is set to, since Sort is a setting of that order, not a view of it.
    band = {'name': f'In the order {whose} player gets them',
            'n': (f"{counted(sent_categories, 'category', 'categories')} · {counted(sent, 'channel')}"
                  if sent else 'Nothing is sent')}
    sort, direction = build['arr'].cat_sort
    return dict(_page_common(build), categories=views, counts=counts, unrecorded=build['unrecorded'],
                sent=sent, sent_categories=sent_categories, band=band,
                sent_everyone=build['sent_everyone'],
                cat_sort=_sort_view(CATEGORY_SORT_WORDS, sort, direction), cat_sort_menu=_CATEGORY_SORT_MENU,
                status_words=dict(OWN_STATUS_WORDS, **STATUS_WORDS))


def _with_logos(items: list, build: dict) -> list:
    """`items` with the logo tile each leads with on a category's page (design/standard.md
    4.22), from its feed row; a channel this login is not sent has no row here, and shows its
    initials. Only for the one category on screen: the list page draws no logos."""
    rows = build['by_feed']
    for it in items:
        it['lead'] = page_logo(rows.get(it['feed_id']), it['name'])
    return items


def _tv_view(cat, build: dict, cfg: dict) -> dict:
    """The On ChannelBin TV card of a category's Settings tab: its settings beside what each
    starts as, the ones about games only where there are sports channels (tv_sortable()), and how many
    of the channels it sends ChannelBin TV hides right now, from the answer
    the TVs are sent (channel_events.shown_times()). Reads nothing more while hiding is off."""
    from datetime import datetime
    from .channel_events import events_on, is_hidden, shown_times
    from .player_api import watched_feeds
    hides, hours = tv_hides(cat), tv_hours(cat)
    out = {'hide': hides, 'hide_default': tv_hides_by_itself(cat), 'hours': hours, 'hours_default': TV_HOURS_BEFORE,
           'hours_max': TV_HOURS_MAX, 'hidden': 0, 'total': 0,
           'sortable': cat.id in tv_sortable(), 'sort': bool(cat.tv_sort_events),
           'sort_default': TV_SORTS, 'name_games': bool(cat.tv_name_games), 'name_games_default': TV_NAMES,
           'one_row': bool(cat.tv_one_row), 'one_row_default': TV_ONE_ROW}
    if hides:
        rows = [row for row in build['by_feed'].values() if row.category_id == cat.id and row.offered]
        login, now = build['login_row'], datetime.utcnow()
        accounts = output_feed.accounts_of(login) if login is not None else None
        watched, tz = watched_feeds(), get_display_tz()
        found = events_on(rows, cfg, accounts, now)
        out['total'] = len(rows)
        out['hidden'] = sum(is_hidden(shown_times(found[row.feed_id], hours, now, tz, row.feed_id in watched), now)
                            for row in rows)
    return out


def category_context(cfg: dict, category_id: int, login_id=None):
    """Everything templates/iptv_output_category.html draws for one category, or None when there
    is no such category. Its table is drawn by static/js/iptv-output-category.js from `boot`."""
    from .output_listings import holds_things
    build = _build(cfg, login_id, detail=category_id)
    views = [c for c in build['categories'] if c['recorded']]
    view = next((c for c in views if c['id'] == category_id), None)
    if view is None:
        return None
    arr = build['arr']
    cat = arr.cats[category_id]
    if cat.origin == OUTPUT_CATEGORY_DYNAMIC:
        return _dynamic_context(build, view, views, cat, cfg)
    # One a provider or a league sends again keeps what was put in it, and the page to manage it on.
    own = _own_context(cat, view, build) if view['made'] or holds_things(cat.id) else None
    sorts = item_sorts_of(cat)
    sorted_by = arr.sorted_by(category_id)
    item_sort, sort_note = None, ''
    if sorts:
        key, direction = sorted_by if sorted_by is not None else (OUTPUT_SORT_MANUAL, 1)
        item_sort = _sort_view({k: ITEM_SORT_WORDS[k] for k in sorts}, key, direction)
        if key != OUTPUT_SORT_MANUAL:
            how = ("in your IPTV provider's order" if key == OUTPUT_SORT_PROVIDER
                   else f"by {ITEM_SORT_WORDS[key].lower()}, {item_sort['dir_words'].lower()}")
            sort_note = (f', sorted {how}, so a channel that arrives goes where the sort puts it; an arrow '
                         'switches it to Manual')
    if view['hidden']:
        lead = f"Hidden from IPTV players. {view['origin_text']}"
    elif view['sent']:
        rows_sent = sum(1 for it in view['items'] if it['sent'])
        shared = (f", in {counted(rows_sent, 'row')}: a league's numbered channels share one"
                  if view['sent'] > rows_sent else '')
        numbers = (f"channel number {view['range']}" if '-' not in view['range']
                   else f"channel numbers {view['range'].replace('-', ' to ')}")
        lead = f"{counted(view['sent'], 'channel')} included, {numbers}{shared}. {view['origin_text']}"
    else:
        lead = f"Nothing in it is on the output right now, so a player is not sent this category. {view['origin_text']}"
    if own is not None:
        # A hidden category sends none of them, for a reason the line has said already.
        why = '' if view['hidden'] else _not_sent_words(view['items'])
        lead = (lead + why if view['items'] or own['blocks']
                else f"Nothing is in it yet, so players are not sent this category. {view['origin_text']}")
    common = _page_common(build)
    boot = {'category': {k: view[k] for k in ('id', 'name', 'everyone_name', 'source', 'made', 'dynamic', 'hidden',
                                              'renamed', 'renamed_all', 'own_name', 'own_order', 'first',
                                              'last', 'kept', 'held', 'put_in', 'login_held')},
            'items': _with_logos(view['items'], build), 'item_sort': item_sort,
            'categories': [{'id': c['id'], 'name': c['name'], 'dynamic': c['dynamic'], 'made': c['made']}
                           for c in views],
            'login': common['login'], 'name_max': NAME_MAX,
            'status_words': {k: list(v) for k, v in (OWN_STATUS_WORDS if own else STATUS_WORDS).items()}}
    bar = None
    if own is not None:
        bar = _own_bar_view(cat.id, view['items'])
        boot.update(blocks=own['blocks'], things=own['things'], bar=bar,
                    search_url=url_for('channels.channel_browser'))
    return dict(common, category=view, lead=lead, item_sort=item_sort, sort_note=sort_note, boot=boot,
                source=None, bar=bar, own=own, sent_everyone=build['sent_everyone'], tv=_tv_view(cat, build, cfg))


def _dynamic_context(build: dict, view: dict, views: list, cat, cfg: dict) -> dict:
    """category_context() for a category built on a channel collection (17.14,
    DESIGN-collections.md D5, D13): every channel the collection holds, which collection it is,
    the bar, and the order players get its channels in."""
    from . import channel_collections
    ctx = build['ctx']
    dyn = OutputDynamicCategory.query.filter_by(category_id=cat.id).first()
    if dyn is None:
        return None
    items = _member_items(cat, dyn, ctx['dyn_rows'].get(cat.id, []), ctx)
    bar = _bar_view(dyn, items)
    check = check_view(channel_collections.check_job(channel_collections.of_collection(dyn.collection_id)), cfg, ctx)
    source = _source_view(dyn, check, ctx)
    if source is None:
        return None
    view = dict(view, items=items)
    sort = dyn.sort if dyn.sort in DYNAMIC_SORTS else OUTPUT_SORT_NAME
    item_sort = _sort_view({k: ITEM_SORT_WORDS[k] for k in DYNAMIC_SORTS}, sort, -1 if dyn.sort_dir < 0 else 1)
    sent = view['sent']
    held_back = sum(1 for it in items if not it['sent'])
    turned_off = sum(1 for it in items if it['out_off'])
    origin = f"Its channels come from the channel collection {source['name']}."
    if view['hidden']:
        lead = f"Hidden from IPTV players. {origin}"
    elif sent:
        numbers = (f"channel number {view['range']}" if '-' not in view['range']
                   else f"channel numbers {view['range'].replace('-', ' to ')}")
        lead = f"{counted(sent, 'channel')} included, {numbers}. {origin}"
    else:
        lead = f"Nothing in it is on the output right now, so a player is not sent this category. {origin}"
    if held_back:
        lead += f" {counted(held_back, 'channel')} of the collection's {'is' if held_back == 1 else 'are'} not sent."
        held_why = []
        if bar['under']:
            held_why.append(f"{bar['under']} under the bar")
        if bar['waiting']:
            held_why.append(f"{bar['waiting']} waiting for a check")
        if turned_off:
            held_why.append(f"{turned_off} turned off for players on this page")
        if held_why:
            lead += f" ({', '.join(held_why)})"
    common = _page_common(build)
    boot = {'category': dict({k: view[k] for k in ('id', 'name', 'everyone_name', 'source', 'made', 'dynamic', 'hidden',
                                                   'renamed', 'renamed_all', 'own_name', 'own_order', 'first',
                                                   'last', 'kept', 'held', 'login_held')},
                             follows=source['follows'], collection=source['name'], collection_url=source['url']),
            'items': _with_logos(items, build), 'item_sort': item_sort,
            'categories': [{'id': c['id'], 'name': c['name'], 'dynamic': c['dynamic'], 'made': c['made']}
                           for c in views],
            'login': common['login'], 'name_max': NAME_MAX,
            'status_words': {k: list(v) for k, v in DYNAMIC_STATUS_WORDS.items()},
            'bar': bar}
    return dict(common, category=view, lead=lead, item_sort=item_sort, sort_note='', boot=boot, source=source,
                bar=bar, own=None, sent_everyone=build['sent_everyone'], tv=_tv_view(cat, build, cfg))


def _category_badge(view: dict, login) -> dict:
    """The one badge a category's row carries (16.10): Hidden, else what differs for the login
    being arranged, else that it shares a name. None
    when nothing needs saying."""
    if view['hidden']:
        return {'cls': 'b-abort', 'label': 'Hidden', 'tip': 'Hidden from IPTV players.\nTurn its switch on to '
                                                              'send it again. Its channels keep their own switches.'}
    if view['differs']:
        who = login.name or login.username
        return {'cls': 'b-paused', 'label': f'Own for {who}', 'tip': f"For {who}: {view['differs']}."}
    if view['shares_name']:
        return {'cls': 'b-warn', 'label': 'Shares a name',
                'tip': 'Another category is sent under this name too, so an IPTV player shows two folders '
                       'it cannot tell apart. Rename one of them.'}
    return None


def _category_view(cat, groups: list, ctx: dict, cat_id: int = 0, name: str = '') -> dict:
    arr, lg = ctx['arr'], ctx['login']
    moved_here = set()
    if cat is not None and lg is not None and arr.stored_order_in(cat.id) is not None:
        mine = arr.order_in(cat.id)
        keep = in_step(mine, arr.present_in(cat.id))
        moved_here = {iid for iid in mine if iid not in keep
                      and arr.own_cat_of(arr.items[iid]) is None}
    dynamic = cat is not None and cat.origin == OUTPUT_CATEGORY_DYNAMIC
    if dynamic:
        # The channels it sends, in the order a player gets them; its own page lists the rest
        # too (category_context()).
        # The list page draws only the first LIST_ROWS of them (a category can send thousands):
        # the counts are of every row, and its own page lists them all.
        mine = ctx['dyn_rows'].get(cat.id, [])
        items = [_sent_item(r, ctx) for r in mine[:LIST_ROWS]]
        groups = [(None, [r]) for r in mine]
    else:
        cut = groups[LIST_ROWS:] if _is_cut(cat_id if cat is None else cat.id, groups, ctx['detail']) else []
        items = [_item_view(rows, arr.items.get(key) if isinstance(key, int) else None, ctx, moved_here)
                 for key, rows in groups[:len(groups) - len(cut)]]
    # The ends of a category's order, for its rows' arrows: only a recorded item can move, so an
    # unrecorded one (which arrange() put at the end) is no end.
    recorded = [it for it in items if it['id']]
    for n, it in enumerate(recorded):
        it['first'], it['last'] = n == 0, n == len(recorded) - 1
    all_rows = [r for _key, rows in groups for r in rows]
    nums = [r.num for r in all_rows if r.offered]
    would = sum(1 for r in all_rows if r.on_output and not r.left_out and not r.held_state)
    if cat is None:
        view = {'id': cat_id, 'name': name, 'everyone_name': name, 'source': name, 'renamed': False,
                'made': False, 'recorded': False, 'origin_text': 'Not recorded yet.', 'hidden': False,
                'kept': False, 'held': 0, 'put_in': 0, 'login_held': 0,
                'own_name': False, 'own_order': False, 'own_place': False, 'renamed_all': False,
                'icon': 'channel', 'kind_words': 'Not recorded yet', 'dynamic': False,
                'collection': '', 'follows': False}
    else:
        own_name = lg is not None and bool(arr.own_cat_name(cat.id))
        own_order = lg is not None and arr.stored_order_in(cat.id) is not None
        own_place = cat.id in ctx['moved_cats']
        everyone_name = category_name(cat)
        origin = _origin(cat, ctx['provider'], ctx['leagues'])
        # The owner's own has no arriving name to go back to.
        renamed_all = (cat.origin == OUTPUT_CATEGORY_ARRIVED and cat.name is not None
                       and origin != ORIGIN_NOBODY)
        # Nobody sends the name any more: a provider that left or renamed it, or a renamed league.
        # It is the owner's from here on, with nothing to warn about (dev/changelog/2382).
        kept = origin == ORIGIN_NOBODY
        if kept:
            origin_text = (f'It arrived as "{cat.source_name}", which nobody sends any more, so it is yours: '
                           'rename it, move channels in or out, or delete it.')
        else:
            origin_text = _ORIGIN_TEXT[origin]
            if dynamic and ctx['dyn_source'].get(cat.id):
                origin_text = f"Its channels come from the channel collection {ctx['dyn_source'][cat.id][0]}."
            if (renamed_all or own_name) and cat.source_name:
                origin_text += f' It arrives as "{cat.source_name}".'
        if own_name:
            origin_text += f' Everyone else gets it as "{everyone_name}".'
        held = ctx['held'].get(cat.id, 0)
        login_held = ctx['login_held'].get(cat.id, 0)
        view = {'id': cat.id, 'name': arr.cat_name(cat), 'everyone_name': everyone_name,
                'hidden': bool(cat.hidden), 'source': '' if kept else cat.source_name or '',
                'renamed': renamed_all or own_name, 'renamed_all': renamed_all,
                'made': kept or cat.origin == OUTPUT_CATEGORY_MADE, 'kept': kept, 'dynamic': dynamic, 'recorded': True,
                'origin_text': origin_text, 'held': held, 'put_in': ctx['put_in'].get(cat.id, 0),
                'login_held': login_held,
                'own_name': own_name, 'own_order': own_order, 'own_place': own_place,
                'icon': _ORIGIN_ICON[origin], 'kind_words': _ORIGIN_WORDS[origin],
                'collection': ctx['dyn_source'].get(cat.id, ('', False))[0] if dynamic else '',
                'follows': ctx['dyn_source'].get(cat.id, ('', False))[1] if dynamic else False}
    differs = []
    if view['own_name']:
        differs.append('its own name')
    if view['own_order']:
        differs.append('its own order')
    if view['own_place']:
        differs.append('its own place in the list')
    if any(it['own_cat'] for it in items):
        differs.append('channels moved in')
    # Why a category is not sent, or what it sends (16.10).
    if view['hidden']:
        meta = f"{counted(would, 'channel')} it would send" if would else 'Nothing in it is on the output'
    elif not nums:
        meta = (f"Not sent: {counted(len(groups), 'channel')} in it, none on the output" if items
                else 'Not sent: nothing in it')
    else:
        meta = counted(len(nums), 'channel')
    if nums:
        meta += f' · #{_span(nums)}'
    if dynamic:
        counts = ctx['dyn_counts'].get(cat.id, {})
        # What its channel collection holds: a channel left out of the collection is not in it.
        matching = sum(n for (state, out), n in counts.items() if state != DYNAMIC_NO_MATCH and not out)
        if not view['hidden'] and not nums:
            meta = 'Not sent: its channel collection holds nothing right now' if not matching else \
                f"Not sent: {counted(matching, 'channel')} in its collection, none on the output"
    if len(items) < len(groups):
        meta += f' · first {len(items)} listed here'
    # Over every row, listed here or not: `items` may be only the first LIST_ROWS.
    problems = (sum(1 for r in all_rows if r.offered and ctx['facts'][r.feed_id]['problem']) if dynamic
                else sum(1 for it in items if it['status'] == STATUS_PROBLEM)
                + sum(1 for _key, rows in cut if _status(rows, ctx['facts'][rows[0].feed_id])[0] == STATUS_PROBLEM))
    health = 'st-none' if not nums else 'st-warn' if problems else 'st-ok'
    view['problems'] = problems
    view['listed_all'] = len(items) == len(groups)
    view['total_rows'] = len(groups)
    # Over every row, not only the ones listed: hiding the category cuts them all.
    view['watching'] = sum(ctx['facts'][r.feed_id]['watching'] for r in all_rows)
    view.update({'items': items, 'sent': len(nums), 'would': would, 'range': _span(nums), 'meta': meta,
                 'health': health, 'differs': join_labels(differs) if differs else '', 'shares_name': False,
                 'first': False, 'last': False,
                 'hay': ' '.join((view['name'], view['everyone_name'], view['source'])).lower()})
    return view
