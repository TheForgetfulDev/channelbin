"""The MCP server's tools for channel collections: find the provider categories, try a channel
search and see what its words leave out, read the collections there are, and make or change one
(dev/docs/DESIGN-ai-mcp.md 3.4, dev/changelog/2472).

The writes are app/channel_collections.py's own functions, the ones the collection pages call, so
an AI app meets the same checks and refusals as a person does. One tool per kind of change, never
a general one: the AI app asks its user per tool, and the AI MCP page switches each off by itself.

A write tool's answer carries `changed` (whether anything was written) and `summary`, one
sentence saying what was done. app/mcp_handler.py puts the sentence in the History.
"""
from dataclasses import replace
from urllib.parse import parse_qs, urlencode

from . import channel_collections as cc
from .channel_collections_view import STATUS_IN, STATUS_LEFT_OUT, STATUS_NO_MATCH, detail_context, list_context
from .fmt_utils import counted, join_labels
from .mcp_tool_base import (Tool, ToolArgumentError, ToolUnavailable, account_named, bool_arg, id_arg,
                            id_list_arg, int_arg, str_arg, text_list_arg)
from .output_arrangement import Refused

CATEGORIES_DEFAULT = 100
CATEGORIES_MAX = 500
NAMES_DEFAULT = 300
NAMES_MAX = 1000
CHANNELS_DEFAULT = 100
CHANNELS_MAX = 500
IDS_MAX = 500

#: The arguments that make up a search.
_SEARCH_ARGS = ('query', 'match', 'categories', 'exclude_categories', 'accounts', 'exclude_accounts')

#: The `status` argument -> the collection page's own status (channel_collections_view).
_STATUS_ARGS = {'in': STATUS_IN, 'left_out': STATUS_LEFT_OUT, 'no_longer_matches': STATUS_NO_MATCH}

_QUERY_HELP = (
    'Words matched anywhere in a channel\'s name, ignoring case. Every word must be there (see '
    'match), and a word or a quoted phrase starting with - must not be: nbc -telemundo -"news '
    'now". Only parts of a name count, not whole words, so -news also removes "Newport News"; '
    'quote a longer phrase to be exact. * stands for any run of characters and ? for one.')

_SEARCH_PROPERTIES = {
    'query': {'type': 'string', 'description': _QUERY_HELP},
    'match': {'type': 'string', 'enum': ['all', 'any'],
              'description': 'Whether every wanted word must be in the name, or any one of them. A '
                             'word starting with - always removes the channel. all unless said.'},
    'categories': {'type': 'array', 'items': {'type': 'string'},
                   'description': 'Only channels in any of these provider categories, each spelled '
                                  'exactly as channel_categories gives it.'},
    'exclude_categories': {'type': 'array', 'items': {'type': 'string'},
                           'description': 'No channels in these provider categories.'},
    'accounts': {'type': 'array', 'items': {'type': 'string'},
                 'description': 'Only channels of these IPTV provider accounts, by name.'},
    'exclude_accounts': {'type': 'array', 'items': {'type': 'string'},
                         'description': 'No channels of these IPTV provider accounts, by name.'},
}

_COLLECTION_ID = {'type': 'integer', 'minimum': 1, 'description': 'The id channel_collections gives.'}


# ── The search ─────────────────────────────────────────────────────────────────────────────

def _sends_a_search(arguments: dict) -> bool:
    return any(arguments.get(name) is not None for name in _SEARCH_ARGS)


def _names_a_search(arguments: dict) -> bool:
    """Whether there is anything to search for: an AI app may send every argument, empty ones too."""
    return any(arguments.get(name) for name in _SEARCH_ARGS if name != 'match')


def _search_from(arguments: dict, stored: str = '') -> tuple:
    """(state, params_text) of the search the arguments describe, checked and spelled as a
    collection stores one (cc.clean_search()). Over `stored`, a collection's search, only what
    was sent changes, so a filter these tools cannot set (a tag, a health band) stays."""
    params = parse_qs(stored or '', keep_blank_values=True)

    def put(key, values):
        if values:
            params[key] = values
        else:
            params.pop(key, None)

    if arguments.get('query') is not None:
        put('q', [q] if (q := str_arg(arguments, 'query')) else [])
    if arguments.get('match') is not None:
        match = str_arg(arguments, 'match')
        if match not in ('all', 'any'):
            raise ToolArgumentError('match must be all or any')
        put('match', ['any'] if match == 'any' else [])
    named = set()
    for name, key in (('categories', 'f.cat'), ('exclude_categories', 'x.cat')):
        values = text_list_arg(arguments, name)
        if values is not None:
            put(key, values)
            named |= set(values)
    for name, key in (('accounts', 'f.acct'), ('exclude_accounts', 'x.acct')):
        values = text_list_arg(arguments, name)
        if values is not None:
            put(key, [str(account_named({name: v}, name).id) for v in values])
    try:
        state, text = cc.clean_search(urlencode(params, doseq=True))
    except Refused as exc:
        raise ToolArgumentError(exc.message) from None
    _refuse_unknown_categories(state, named)
    return state, text


def _refuse_unknown_categories(state, named: set) -> None:
    """A category sent with a typo would match nothing and look like a real answer."""
    if not named:
        return
    from .auto_rules import gone_values, known_names
    unknown = sorted(gone_values(state, known_names([state]))['cat'] & named)
    if unknown:
        raise ToolArgumentError(f'no category is called {join_labels([repr(n) for n in unknown])}; '
                                'channel_categories gives each one\'s exact spelling')


def _account_names() -> dict:
    from .database import Account
    return {a.id: a.name for a in Account.query.with_entities(Account.id, Account.name)}


def _describe_search(params_text, accounts: dict):
    """A stored search as the arguments that would make it, and in words, which name the filters
    no argument here can set. None for a collection with no search."""
    from .channel_search import SearchStateError, describe_state
    if not params_text:
        return None
    try:
        state = cc.parse_search(params_text)
    except SearchStateError as exc:
        return {'problem': f'This search can no longer be read: {exc}'}

    def of(key):
        f = state.filter_for(key)
        return (list(f.values), list(f.ex)) if f is not None else ([], [])
    cats, not_cats = of('cat')
    accts, not_accts = ([accounts.get(int(v), v) if str(v).isdecimal() else v for v in side] for side in of('acct'))
    return {'query': state.q, 'match': 'all' if state.match_all else 'any',
            'categories': cats, 'exclude_categories': not_cats, 'accounts': accts, 'exclude_accounts': not_accts,
            'in_words': describe_state(state, account_names=accounts)['summary']}


def _get(collection_id: int):
    try:
        return cc.get_collection(collection_id)
    except Refused as exc:
        raise ToolArgumentError(f'{exc.message} channel_collections lists the ones there are.') from None


def _link(endpoint: str, **values):
    from flask import url_for
    try:
        return url_for(endpoint, _external=True, **values)
    except RuntimeError:
        return None


def _page_of(rows: list, page: int, limit: int) -> tuple:
    start = (page - 1) * limit
    return rows[start:start + limit], start + limit < len(rows)


# ── Reads ──────────────────────────────────────────────────────────────────────────────────

def _channel_categories(arguments: dict) -> dict:
    from .channel_search import SearchState
    from .routes.channel_search import facets_search
    contains = str_arg(arguments, 'contains')
    account = account_named(arguments)
    limit = int_arg(arguments, 'limit', CATEGORIES_DEFAULT, 1, CATEGORIES_MAX)
    page = int_arg(arguments, 'page', 1, 1, 100_000)
    params = {'facets': ['cat']}
    if account is not None:
        params['f.acct'] = [str(account.id)]
    body, status = facets_search(SearchState.from_params(params))
    if status != 200:
        raise ToolUnavailable(body['error'])
    if body['declined']:
        raise ToolUnavailable(f'The categories were not counted: {body["declined_reason"]}. Try again in a minute.')
    found = [(name, n) for name, n in body['facets'].get('cat', {}).items() if contains.lower() in name.lower()]
    found.sort(key=lambda row: (row[0].lower(), row[0]))
    rows, more = _page_of(found, page, limit)
    return {'total': len(found), 'page': page, 'count': len(rows), 'has_more': more,
            'categories': [{'name': name, 'channels': n} for name, n in rows]}


def _preview_channel_search(arguments: dict) -> dict:
    from .channel_search import STANDING_BY_KEY
    from .routes.channel_search import whole_search
    limit = int_arg(arguments, 'limit', NAMES_DEFAULT, 1, NAMES_MAX)
    page = int_arg(arguments, 'page', 1, 1, 100_000)
    state, text = _search_from(arguments)
    # What the words take away is only worth listing against a filter: with none it would be
    # every other channel there is.
    wider = replace(state, q='') if state.q and state.filters else None
    body, status = whole_search(state, wider)
    if status == 400:
        raise ToolArgumentError(body['error'])
    if status != 200:
        raise ToolUnavailable(body['error'])

    def names(rows):
        return sorted((r.name or '' for r in rows), key=str.lower)
    found = names(body['rows']) + sorted(f'{name} (merged channel)' for _id, name in body['groups'])
    shown, more = _page_of(found, page, limit)
    out = {'total': len(found), 'page': page, 'count': len(shown), 'has_more': more, 'channels': shown}
    if wider is not None:
        kept = {r.id for r in body['rows']}
        gone = names(r for r in body['wider'] if r.id not in kept)
        cut, more_gone = _page_of(gone, page, limit)
        out['removed_by_the_words'] = {'total': len(gone), 'count': len(cut), 'has_more': more_gone, 'channels': cut}
    out['not_offered'] = {STANDING_BY_KEY[k].noun: n for k, n in body['hidden'].items() if n}
    if body['unlisted']:
        out['not_offered']['no longer listed by the IPTV provider'] = body['unlisted']
    link = _link('channels.channel_browser')
    if link:
        out['open_in_channelbin'] = f'{link}?{text}'
    return out


def _channel_collections(arguments: dict) -> dict:
    from .config import load_config
    if arguments.get('collection_id') is not None:
        return _one_collection(arguments)
    if any(arguments.get(k) is not None for k in ('status', 'contains', 'limit', 'page')):
        raise ToolArgumentError('status, contains, limit and page list one collection\'s channels, so they need '
                                'collection_id')
    from .database import ChannelCollection
    accounts = _account_names()
    searches = dict(ChannelCollection.query.with_entities(ChannelCollection.id, ChannelCollection.search_params).all())
    rows = list_context(load_config())['rows']
    return {'count': len(rows), 'collections': [
        {'collection_id': r['id'], 'name': r['name'], 'channels': r['n'],
         'passed_latest_check': r['passed'], 'failed_latest_check': r['failed'], 'never_checked': r['unchecked'],
         'search': _describe_search(searches.get(r['id']), accounts),
         'iptv_output_category': r['category']['name'] if r['category'] else None} for r in rows]}


def _one_collection(arguments: dict) -> dict:
    from .config import load_config
    collection_id = id_arg(arguments, 'collection_id')
    status = str_arg(arguments, 'status', 'in') or 'in'
    if status not in _STATUS_ARGS:
        raise ToolArgumentError(f'status must be one of: {", ".join(_STATUS_ARGS)}')
    contains = str_arg(arguments, 'contains').lower()
    limit = int_arg(arguments, 'limit', CHANNELS_DEFAULT, 1, CHANNELS_MAX)
    page = int_arg(arguments, 'page', 1, 1, 100_000)
    coll = _get(collection_id)
    params_text = coll.search_params
    ctx = detail_context(collection_id, load_config())
    if ctx is None:
        raise ToolArgumentError('That channel collection no longer exists.')
    items = [it for it in ctx['boot']['items'] if it['status'] == _STATUS_ARGS[status] and contains in it['hay']]
    shown, more = _page_of(items, page, limit)
    fills, counts = ctx['fills'], ctx['counts']
    out = {
        'collection_id': collection_id, 'name': ctx['collection']['name'],
        'search': _describe_search(params_text, _account_names()),
        'in_it': counts['held'], 'left_out': counts['left_out'], 'no_longer_matches': counts['no_match'],
        'added_by_hand': counts['by_hand'],
        'iptv_output_category': ctx['used']['name'] if ctx['used'] else None,
        'problems': [t for t in (fills['error'], fills['missing'],
                                 f'Its refresh is waiting: {fills["waiting"]}' if fills['waiting'] else '') if t],
        'status': status, 'total': len(items), 'page': page, 'count': len(shown), 'has_more': more,
        'channels': [{
            # A merged channel has no id these tools take.
            'channel_id': None if it['is_group'] else it['channel'], 'name': it['name'],
            'merged_channel': it['is_group'], 'account': it['account']['name'] if it['account'] else None,
            'added_by_hand': it['by_hand'], 'why': it['why'],
            'latest_check_passed': it['checked_ok'] if it['checked'] else None} for it in shown]}
    link = _link('channel_collections.collection_page', collection_id=collection_id)
    if link:
        out['open_in_channelbin'] = link
    return out


# ── Writes ─────────────────────────────────────────────────────────────────────────────────

def _run(fn, *args, **kwargs):
    """One of the engine's writes; what it refuses goes back to the AI app in its own words."""
    try:
        return fn(*args, **kwargs)
    except Refused as exc:
        raise ToolArgumentError(exc.message) from None


def _held(collection_id: int) -> set:
    """The members a collection holds now. A refresh's own counts are of what the IPTV output is
    sent, so what joined and left is told from this, before and after."""
    from . import db
    from .database import OutputDynamicMember
    return {mid for (mid,) in db.session.query(OutputDynamicMember.id).filter(
        OutputDynamicMember.collection_id == collection_id, cc.held_filter())}


def _refuse_unknown_channels(ids: list) -> None:
    from . import db
    from .database import Channel
    known = {cid for (cid,) in db.session.query(Channel.id).filter(Channel.id.in_(ids))}
    if missing := [str(i) for i in ids if i not in known]:
        raise ToolArgumentError(f'no channel has the id {join_labels(missing)}; search_guide gives each one\'s '
                                'channel_id')


def _outcome(refresh, collection_id: int, before: set) -> tuple:
    """(the fields saying what a collection holds after a change, the sentence for them)."""
    from . import db
    from .database import ChannelCollection
    held = _held(collection_id)
    error = db.session.query(ChannelCollection.refresh_error).filter_by(id=collection_id).scalar()
    refresh = refresh or {}
    out = {'channels': len(held), 'joined': len(held - before), 'left': len(before - held)}
    said = f'It holds {counted(len(held), "channel")}'
    if refresh.get('failed'):
        out['problem'] = ('The change is saved, but working out its channels failed. ChannelBin tries again '
                          'within the hour, and the log says why.')
        said += f'. {out["problem"]}'
    if refresh.get('queued'):
        out['waiting_for'] = refresh.get('waiting_for')
        said += f', not updated yet: it waits for {refresh.get("waiting_for")} and then updates by itself'
    if error:
        out['problem'] = error
        said += f'. {error}'
    link = _link('channel_collections.collection_page', collection_id=collection_id)
    if link:
        out['open_in_channelbin'] = link
    return out, said.rstrip('.') + '.'


def _done(summary: str, changed: bool = True, **fields) -> dict:
    return {'changed': changed, 'summary': summary, **fields}


def _create_collection(arguments: dict) -> dict:
    name = str_arg(arguments, 'name')
    ids = id_list_arg(arguments, 'channel_ids', IDS_MAX)
    text = _search_from(arguments)[1] if _names_a_search(arguments) else None
    if text is None and not ids:
        raise ToolArgumentError('give a search (query, categories or accounts), channel_ids, or both')
    _refuse_unknown_channels(ids)
    made = _run(cc.make_collection, name, text, ids, daily=bool_arg(arguments, 'daily_check', True), by=cc.BY_AI_APP)
    out, said = _outcome(made['refresh'], made['id'], set())
    note = _not_added(ids, made['added']) if ids else ''
    return _done(f'Made the channel collection "{made["name"]}".{note} {said}', collection_id=made['id'],
                 name=made['name'], search=_describe_search(text, _account_names()), **out)


def _change_search(arguments: dict) -> dict:
    collection_id = id_arg(arguments, 'collection_id')
    if not _sends_a_search(arguments):
        raise ToolArgumentError(f'send at least one of {", ".join(_SEARCH_ARGS)}')
    stored = _get(collection_id).search_params
    _state, text = _search_from(arguments, stored or '')
    accounts = _account_names()
    if text == stored:
        return _done('That is the search it already has, so nothing was changed.', changed=False,
                     search=_describe_search(stored, accounts))
    before, held = _describe_search(stored, accounts), _held(collection_id)
    done = _run(cc.set_collection_search, collection_id, text, by=cc.BY_AI_APP)
    out, said = _outcome(done['refresh'], collection_id, held)
    was = f' It was: {before.get("in_words") or before.get("problem")}.' if before else ''
    return _done(f'Changed the search of "{done["name"]}": {counted(out["joined"], "channel")} joined and '
                 f'{out["left"]:,} left. {said}{was}', name=done['name'], search=_describe_search(text, accounts),
                 search_before=before, **out)


def _rename(arguments: dict) -> dict:
    collection_id = id_arg(arguments, 'collection_id')
    was = _get(collection_id).name
    done = _run(cc.rename_collection, collection_id, str_arg(arguments, 'name'))
    if done['name'] == was:
        return _done('It already has that name, so nothing was changed.', changed=False, name=was)
    return _done(f'Renamed the channel collection "{was}" to "{done["name"]}".', name=done['name'], name_before=was)


def _not_added(ids: list, done: dict) -> str:
    """What add_channels() (`done`) did with the ids that added nothing, in words."""
    note = f' {done["already"]:,} already there.' if done['already'] else ''
    if done['skipped']:
        note += (f' {counted(done["skipped"], "channel")} could not be added yet: ChannelBin has not finished '
                 'reading them in. Try again after the next sync.')
    same = len(ids) - done['added'] - done['already'] - done['skipped']
    if same > 0:
        note += f' {counted(same, "id")} named another account\'s row of a channel already counted.'
    return note


def _add_channels(arguments: dict) -> dict:
    collection_id = id_arg(arguments, 'collection_id')
    ids = id_list_arg(arguments, 'channel_ids', IDS_MAX)
    _get(collection_id)
    _refuse_unknown_channels(ids)
    held = _held(collection_id)
    done = _run(cc.add_channels, cc.of_collection(collection_id), ids, by=cc.BY_AI_APP)
    out, said = _outcome(done.get('refresh'), collection_id, held)
    note = _not_added(ids, done)
    return _done(f'Added {counted(done["added"], "channel")} to "{done["name"]}" by hand.{note} {said}',
                 changed=done['added'] > 0, added=done['added'], already_there=done['already'], **out)


def _leave_out(arguments: dict) -> dict:
    collection_id = id_arg(arguments, 'collection_id')
    ids = id_list_arg(arguments, 'channel_ids', IDS_MAX)
    put_back = bool_arg(arguments, 'put_back')
    held = _held(collection_id)
    done = _run(cc.leave_out_channels, cc.of_collection(collection_id), ids, not put_back, by=cc.BY_AI_APP)
    out, said = _outcome(done.get('refresh'), collection_id, held)
    what = (f'Put {counted(done["moved"], "channel")} back in "{done["name"]}".' if put_back
            else f'Left {counted(done["moved"], "channel")} out of "{done["name"]}".')
    settled = 'problem' not in out and 'waiting_for' not in out
    if put_back and settled and out['joined'] < done['moved']:
        what += (f' {done["moved"] - out["joined"]:,} of them are still not in it, because its search does not '
                 'find them; add_to_channel_collection keeps one there anyway.')
    if done['not_in_it']:
        what += f' {counted(len(done["not_in_it"]), "id")} named no channel of it.'
    return _done(f'{what} {said}', changed=done['moved'] > 0, moved=done['moved'], not_in_it=done['not_in_it'], **out)


def _delete(arguments: dict) -> dict:
    from .config import load_config
    from .scheduler import schedule_group_deletes
    collection_id = id_arg(arguments, 'collection_id')
    name = _get(collection_id).name
    row = next((r for r in list_context(load_config())['rows'] if r['id'] == collection_id), None)
    if row is None:
        raise ToolArgumentError('That channel collection no longer exists.')
    output = [row['category']['name']] if row['category'] else []
    if row['own']:
        output.append(row['own']['names'])
    if not bool_arg(arguments, 'confirm'):
        goes = f'"{name}", its history and its health check'
        said = f'Nothing was deleted. Deleting removes {goes}. Its {counted(row["n"], "channel")} stay in ChannelBin.'
        if output:
            said += (f' It is on the IPTV output in {join_labels(output)}, and its channels go from there too, '
                     'which also needs off_iptv_output.')
        return _done(said, changed=False, name=name, channels=row['n'], on_iptv_output_in=output,
                     next='Tell the user this, and call again with confirm true only once they have said yes.')
    done = _run(cc.delete_collection, collection_id, bool_arg(arguments, 'off_iptv_output'))
    schedule_group_deletes()
    gone = f' Its channels are gone from {join_labels(output)} on the IPTV output too.' if output else ''
    return _done(f'Deleted the channel collection "{done["name"]}", which held '
                 f'{counted(row["n"], "channel")}, with its history and health check.{gone}', name=done['name'])


# ── The registry's entries ─────────────────────────────────────────────────────────────────

def _schema(properties: dict, required=()) -> dict:
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


def _paging(default: int, most: int) -> dict:
    return {'limit': {'type': 'integer', 'minimum': 1, 'maximum': most, 'default': default,
                      'description': 'Rows per page.'},
            'page': {'type': 'integer', 'minimum': 1, 'default': 1}}


def collection_tools() -> list:
    ids = {'type': 'array', 'items': {'type': 'integer'}, 'maxItems': IDS_MAX}
    return [
        Tool(
            name='channel_categories',
            title='List the provider categories',
            summary='The categories your IPTV providers put their channels in, with how many channels each has.',
            description=(
                'Lists the categories the user\'s IPTV providers sort their channels into, each with how many '
                'channels it has. Providers name one kind of channel differently, so look here first for '
                '"all my NBC channels" and use the exact names it gives, odd characters included, as the '
                'categories of preview_channel_search and the channel collection tools.'),
            input_schema=_schema({
                'contains': {'type': 'string', 'description': 'Only categories with this text in their name, '
                                                              'ignoring case.'},
                'account': {'type': 'string', 'description': 'Only this IPTV provider account\'s, by name.'},
                **_paging(CATEGORIES_DEFAULT, CATEGORIES_MAX)}),
            read_only=True, run=_channel_categories),
        Tool(
            name='preview_channel_search',
            title='Try a channel search',
            summary='What a channel search finds and what its words leave out, before it is saved.',
            description=(
                'Runs a channel search exactly as a channel collection would and returns the names it finds, '
                'and in removed_by_the_words the names in the same categories and accounts that its words '
                'left out. Use it before saving a search, and read both lists: the first for channels that do '
                'not belong, the second for good ones removed by accident. Channels a user hid are never '
                'found; not_offered counts them and any others ChannelBin\'s own settings keep out of a search.'),
            input_schema=_schema({**_SEARCH_PROPERTIES, **_paging(NAMES_DEFAULT, NAMES_MAX)}),
            read_only=True, run=_preview_channel_search),
        Tool(
            name='channel_collections',
            title='List the channel collections',
            summary='Your channel collections, the search that fills each, and the channels in one.',
            description=(
                'A channel collection is a named set of channels that a saved search keeps filled, the user '
                'fills by hand, or both. With no arguments it lists them all, each with its search as the '
                'arguments that would make it. With collection_id it gives that one\'s channels, their ids '
                'and why each is there.'),
            input_schema=_schema({
                'collection_id': {**_COLLECTION_ID, 'description': 'One collection, to list its channels.'},
                'status': {'type': 'string', 'enum': list(_STATUS_ARGS), 'default': 'in',
                           'description': 'The channels in it, the ones left out by hand, or the ones its '
                                          'search used to find.'},
                'contains': {'type': 'string', 'description': 'Only channels with this text in their name.'},
                **_paging(CHANNELS_DEFAULT, CHANNELS_MAX)}),
            read_only=True, run=_channel_collections),
        Tool(
            name='create_channel_collection',
            title='Make a channel collection',
            summary='Makes a new channel collection filled by a search, by channels it names, or both.',
            description=(
                'Makes a channel collection. Given a search, ChannelBin keeps it filled by itself: channels '
                'join and leave as the user\'s IPTV providers change. Prefer a search with - words over a list '
                'of channel_ids, which never updates. Try the search with preview_channel_search first. It '
                'also gets a health check that tests its channels every day in the maintenance window, unless '
                'daily_check is false; say so to the user when it holds hundreds. It is not put on the IPTV output or in the TV Guide.'),
            input_schema=_schema({
                'name': {'type': 'string', 'description': 'A name no other channel collection has.'},
                **_SEARCH_PROPERTIES,
                'channel_ids': {**ids, 'description': 'Channels to add by hand, which stay whatever the search '
                                                      'finds.'},
                'daily_check': {'type': 'boolean', 'default': True,
                                'description': 'Test its channels every day. False keeps the check for running '
                                               'by hand.'}}, ['name']),
            read_only=False, run=_create_collection),
        Tool(
            name='change_channel_collection_search',
            title='Change a channel collection\'s search',
            summary='Changes the search that fills a channel collection. Channels join and leave to match.',
            description=(
                'Changes the search that fills a channel collection, or gives one to a collection filled by '
                'hand. Only the arguments sent change; an empty list or empty query clears that part. query '
                'replaces the whole query, so send the words to keep too. Channels the user added or left out '
                'by hand stay that way. If the collection is on the IPTV output, what IPTV players are sent '
                'changes with it. The answer gives the search it had before, to put back.'),
            input_schema=_schema({'collection_id': _COLLECTION_ID, **_SEARCH_PROPERTIES}, ['collection_id']),
            read_only=False, destructive=True, run=_change_search),
        Tool(
            name='rename_channel_collection',
            title='Rename a channel collection',
            summary='Gives a channel collection another name.',
            description=(
                'Renames a channel collection. Its health check follows, and so does its category on the IPTV '
                'output when that category takes the collection\'s name.'),
            input_schema=_schema({'collection_id': _COLLECTION_ID,
                                  'name': {'type': 'string', 'description': 'The new name.'}},
                                 ['collection_id', 'name']),
            read_only=False, run=_rename),
        Tool(
            name='add_to_channel_collection',
            title='Add channels to a channel collection',
            summary='Adds channels to a channel collection by hand. They stay whatever its search finds.',
            description=(
                'Adds channels to a channel collection by hand, by the channel_id search_guide gives. They stay '
                'whatever its search finds, and one that was left out by hand is put back.'),
            input_schema=_schema({'collection_id': _COLLECTION_ID,
                                  'channel_ids': {**ids, 'minItems': 1, 'description': 'The channels to add.'}},
                                 ['collection_id', 'channel_ids']),
            read_only=False, run=_add_channels),
        Tool(
            name='leave_out_of_channel_collection',
            title='Leave channels out of a channel collection',
            summary='Keeps channels out of a channel collection even though its search finds them, or puts them back.',
            description=(
                'Keeps single channels out of a channel collection even though its search finds them, or puts '
                'them back with put_back. For a whole kind of channel change the search instead, which also '
                'catches ones that appear later.'),
            input_schema=_schema({'collection_id': _COLLECTION_ID,
                                  'channel_ids': {**ids, 'minItems': 1,
                                                  'description': 'The channel_id of each, from channel_collections.'},
                                  'put_back': {'type': 'boolean', 'default': False,
                                               'description': 'Put them back rather than leaving them out.'}},
                                 ['collection_id', 'channel_ids']),
            read_only=False, destructive=True, run=_leave_out),
        Tool(
            name='delete_channel_collection',
            title='Delete a channel collection',
            summary='Deletes a channel collection with its history and health check. Its channels stay in ChannelBin.',
            description=(
                'Deletes a channel collection, its history and its health check. The channels themselves stay '
                'in ChannelBin. Without confirm it deletes nothing and says what would go; tell the user that '
                'and ask before calling again with confirm.'),
            input_schema=_schema({'collection_id': _COLLECTION_ID,
                                  'confirm': {'type': 'boolean', 'default': False,
                                              'description': 'The user was told what goes and said yes.'},
                                  'off_iptv_output': {'type': 'boolean', 'default': False,
                                                      'description': 'The user also agreed to its channels going '
                                                                     'from the IPTV output, when it is on there.'}},
                                 ['collection_id']),
            read_only=False, destructive=True, run=_delete),
    ]
