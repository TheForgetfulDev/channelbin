"""What can be put in a category of the owner's own on the IPTV output, for the Add channels dialog
(static/js/output-add.js; DESIGN-collections.md D23, D24, dev/changelog/2466): merged channels,
channel collections and single channels by name, each with where a player finds it now and whether
the category has it already.

Merged channels and collections are read here, every one of them by name. Channels are the channel
search's own rows (routes/channel_search.row_search()), so what it leaves out, such as a hidden
channel, is left out here too, and a big list is searched the way the search page searches it. Its
rows are never counted: a full count costs more than the page of rows does."""

from . import db, output_feed
from .database import Channel, ChannelCollection, ChannelGroup, OutputDynamicMember
from .fmt_utils import counted, join_labels
from .output_arrangement import name_key

KIND_MERGED = 'merged'
KIND_COLLECTION = 'collection'
KIND_CHANNEL = 'channel'
#: In the order the dialog lists them.
KINDS = (KIND_MERGED, KIND_COLLECTION, KIND_CHANNEL)
#: Rows of one kind an answer carries; Show more asks for the next page.
PAGE = 25
#: Pages of the channel search one answer may read past when none of a page's rows is a channel:
#: the search lists a merged channel as a row of its own among them.
_SEARCH_PAGES = 5


def _places() -> dict:
    """output_listings.places_of() what everyone is sent, kept as the player's answers are."""
    from .config import load_config
    from .output_listings import places_of
    return output_feed.kept_answer(('places',), lambda: places_of(output_feed.catalog(load_config())))


def _named(model, words: list, page: int) -> tuple:
    """(the ids and names of one page of a table's rows whose name has every word, in name order,
    how many there are)."""
    found = [(i, name or '') for i, name in db.session.query(model.id, model.name)
             if all(w in (name or '').lower() for w in words)]
    found.sort(key=lambda one: (name_key(one[1]), one[0]))
    return found[(page - 1) * PAGE:page * PAGE], len(found)


def _merged(words: list, page: int) -> tuple:
    from .channel_groups import channel_counts, effective_score, member_eager_options
    cut, total = _named(ChannelGroup, words, page)
    ids = [i for i, _name in cut]
    counts = channel_counts(ids)
    groups = {g.id: g for g in ChannelGroup.query.filter(ChannelGroup.id.in_(ids)).options(*member_eager_options())}
    rows = []
    for i, name in cut:
        scores = [effective_score(m.channel) for m in groups[i].memberships
                  if m.channel is not None and m.channel.health_score is not None] if i in groups else []
        rows.append({'id': i, 'name': name, 'what': f"Merged channel, {counted(counts[i].channels, 'channel')} in it",
                     'score': max(scores) if scores else None, 'target': (None, i)})
    return rows, total


def _collections(words: list, page: int) -> tuple:
    from .channel_collections import held_filter
    from .dynamic_categories import categories_by_collection
    cut, total = _named(ChannelCollection, words, page)
    ids = [i for i, _name in cut]
    held = dict(db.session.query(OutputDynamicMember.collection_id, db.func.count(OutputDynamicMember.id))
                .filter(OutputDynamicMember.collection_id.in_(ids), held_filter())
                .group_by(OutputDynamicMember.collection_id))
    searched = {i for (i,) in db.session.query(ChannelCollection.id).filter(
        ChannelCollection.id.in_(ids), ChannelCollection.search_params.isnot(None), ChannelCollection.search_params != '')}
    own = categories_by_collection(ids)
    return [{'id': i, 'name': name, 'score': None, 'target': ('collection', i),
             'what': f"Channel collection, {counted(held.get(i, 0), 'channel')}, "
                     f"{'filled by a search' if i in searched else 'added by hand'}",
             'own': own[i][1] if i in own else ''} for i, name in cut], total


def _channels(q: str, page: int) -> dict:
    """One page of channels as a section: its rows, the next page to ask for (0 for none), and
    why there are none when the search could not answer."""
    from .channel_search import SearchState, SearchStateError
    from .routes.channel_search import row_search
    rows = []
    for ahead in range(_SEARCH_PAGES):
        try:
            state = SearchState.from_params({'q': q, 'in': ['name'], 'per_page': str(PAGE), 'page': str(page + ahead)})
        except SearchStateError as exc:
            return {'rows': [], 'next': 0, 'error': str(exc)}
        body, status = row_search(state, want_counts=False)
        if status != 200:
            return {'rows': [], 'next': 0, 'error': body.get('error') or 'The search could not answer. Try again.'}
        rows = [r for r in body['rows'] if r['kind'] == 'channel']
        more = len(body['rows']) >= PAGE
        if rows or not more:
            break
    pcs = dict(db.session.query(Channel.id, Channel.provider_channel_id).filter(
        Channel.id.in_([r['id'] for r in rows])).all()) if rows else {}
    out = []
    for r in rows:
        carriers = [c['account']['name'] for c in r['stream']['carriers'] if c.get('account')]
        names = carriers or ([r['account']['name']] if r.get('account') else [])
        out.append({'id': r['id'], 'name': r['name'], 'what': join_labels(sorted(set(names), key=str.lower)),
                    'score': None if r['health'] is None else round(r['health']), 'target': (pcs.get(r['id']), None)})
    return {'rows': out, 'next': page + ahead + 1 if more else 0, 'error': ''}


def addable(category_id: int, q: str, kind: str = '', page: int = 1) -> dict:
    """{'sections': one per kind asked for, each {kind, rows, total (None for channels), next,
    error}}. A row says `what` it is, the categories a player finds it `in` now, the category a
    collection is by itself (`own`), and `here`, None unless this category has it: then '' or the
    collection that brings it. Raises Refused for a category nothing is added to."""
    from .output_listings import in_category
    here = in_category(category_id)
    q = ' '.join((q or '').split())
    words = q.lower().split()
    sections = []
    for one in ([kind] if kind else KINDS):
        if one == KIND_CHANNEL:
            section = dict(_channels(q, page), total=None)
        else:
            rows, total = (_merged if one == KIND_MERGED else _collections)(words, page)
            section = {'rows': rows, 'total': total, 'next': page + 1 if total > page * PAGE else 0, 'error': ''}
        sections.append(dict(section, kind=one))
    places = _places()
    for section in sections:
        for row in section['rows']:
            target = row.pop('target')
            # A channel with no provider channel yet is in nothing.
            known = target != (None, None)
            row['here'] = here.get(target) if known else None
            row['in'] = sorted(places.get(target, {}).values(), key=str.lower) if known else []
            row.setdefault('own', '')
    return {'sections': sections}
