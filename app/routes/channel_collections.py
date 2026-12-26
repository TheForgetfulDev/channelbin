"""Channel collections: the list, a collection's page and every change a person makes to one
(DESIGN-collections.md 5, D10, D11, D17, D18, dev/changelog/2260). The work is
app/channel_collections.py's; a route here checks what it was sent and answers in the envelope."""
import logging
from datetime import datetime

from flask import Blueprint, abort, jsonify, render_template, request, url_for

from .. import channel_collections as cc
from ..config import load_config
from ..output_arrangement import Refused
from ..json_numbers import is_whole

log = logging.getLogger(__name__)

channel_collections_bp = Blueprint('channel_collections', __name__)


def _answer(fn, *args, said: str = ''):
    """Run one of the engine's writes and answer in the envelope: a Refused is the route's
    answer with its status."""
    try:
        done = fn(*args)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    if said:
        log.info('Channel collections: %s', said.format(**done))
    return jsonify({'success': True, **done})


def _ids(value):
    """A list of whole numbers from a request, or None when it is anything else."""
    if not isinstance(value, list) or not all(is_whole(i) for i in value):
        return None
    return value


def _carrying(event_id) -> str:
    """The name of the game a request's channels were picked for (its `event_id`), or '' for none
    sent. Raises Refused for one that is no longer stored."""
    if event_id is None:
        return ''
    if not isinstance(event_id, int) or isinstance(event_id, bool):
        raise Refused('event_id must be a number.', 400)
    from .. import db
    from ..database import SportsEvent
    from ..sports_data import event_game_name
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        raise Refused('That game is no longer stored.', 404)
    return event_game_name(event)


@channel_collections_bp.route('/channel-collections')
def collections_page():
    from ..channel_collections_view import list_context
    return render_template('channels/collections.html', **list_context(load_config()))


@channel_collections_bp.route('/channel-collections/<int:collection_id>')
def collection_page(collection_id):
    """One collection: its channels, its history and its settings. One that is gone is a 404."""
    from ..channel_collections_view import COLUMNS_PREF, detail_context
    from .recordings import read_section_pref
    ctx = detail_context(collection_id, load_config())
    if ctx is None:
        abort(404)
    ctx['boot']['columns'] = read_section_pref(COLUMNS_PREF)
    return render_template('channels/collection.html', **ctx)


@channel_collections_bp.route('/api/channel-collections', methods=['GET'])
def collections_list_api():
    """Every collection by name with how many channels it holds and the category it is on the
    IPTV output as, for Search's Add to a channel collection and the output's New category.
    `job_id` is its health check, for a caller that runs it after adding. Four queries."""
    from .. import db
    from ..database import ChannelCollection, OnDemandTestJob, OutputDynamicMember
    from ..dynamic_categories import categories_by_collection
    on_output = categories_by_collection()
    held = dict(db.session.query(OutputDynamicMember.collection_id, db.func.count(OutputDynamicMember.id))
                .filter(OutputDynamicMember.collection_id.isnot(None), cc.held_filter())
                .group_by(OutputDynamicMember.collection_id).all())
    checks = dict(db.session.query(OnDemandTestJob.collection_id, OnDemandTestJob.id)
                  .filter(OnDemandTestJob.collection_id.isnot(None)).all())
    rows = ChannelCollection.query.order_by(db.func.lower(ChannelCollection.name), ChannelCollection.id).all()
    return jsonify({'success': True, 'collections': [
        {'id': c.id, 'name': c.name, 'channels': held.get(c.id, 0), 'by_search': bool(c.search_params),
         'url': url_for('channel_collections.collection_page', collection_id=c.id),
         'job_id': checks.get(c.id), 'delete_at': f'{c.delete_at.isoformat()}Z' if c.delete_at else None,
         'category': on_output[c.id][1] if c.id in on_output else None}
        for c in rows]})


@channel_collections_bp.route('/api/channel-collections', methods=['POST'])
def collection_make():
    """Make a collection: empty, filled by `search` (a channel search's parameters), by the
    channel rows in `channel_ids` added by hand, or both. With `on_output` true it is also put
    on the IPTV output as a category that takes its name (Search's tick box): a name a category
    already has is refused before anything is made, and if the second step is refused the
    collection stays and the answer says why (`output_error`). `event_id` is the game the
    channels were picked for, named in the history, and `delete_at` its delete date, both
    refused before anything is made. Answered with its page's address."""
    data = request.get_json(silent=True) or {}
    search, channel_ids = data.get('search'), data.get('channel_ids')
    if not isinstance(data.get('name'), str):
        return jsonify({'error': 'Send the name as text'}), 400
    if search is not None and not isinstance(search, str):
        return jsonify({'error': 'Send the search as text'}), 400
    if channel_ids is not None and _ids(channel_ids) is None:
        return jsonify({'error': 'Send channel_ids as a list of channel ids'}), 400
    on_output = data.get('on_output') is True
    from ..channel_groups import parse_delete_at
    when, problem = parse_delete_at(data.get('delete_at'), datetime.utcnow())
    if problem:
        return jsonify({'error': problem}), 400
    try:
        carrying = _carrying(data.get('event_id'))
        if on_output:
            from .. import dynamic_categories
            dynamic_categories.check_name_free(data['name'])
        made = cc.make_collection(data['name'], search or None, channel_ids or (), delete_at=when,
                                  carrying=carrying)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    log.info('Channel collections: "%s" was made (id %s)', made['name'], made['id'])
    if on_output:
        try:
            on = dynamic_categories.put_on_output(made['id'])
            made['category'] = {'id': on['id'], 'name': on['name'],
                                'url': url_for('iptv_output.arrange_category_page', category_id=on['id'])}
            log.info('Channel collections: "%s" is on the IPTV output as a category', made['name'])
        except Refused as exc:
            made['output_error'] = exc.message
    return jsonify({'success': True, **made,
                    'url': url_for('channel_collections.collection_page', collection_id=made['id']),
                    'fill_url': url_for('channels.channel_browser', coll=made['id'])})


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>', methods=['POST', 'DELETE'])
def collection_api(collection_id):
    """POST renames a collection (`name`) or sets, moves or clears its delete date
    (`delete_at`, an ISO instant or null); DELETE deletes it with its health check."""
    if request.method == 'DELETE':
        from ..scheduler import schedule_group_deletes
        # `off_output` is the page's word that the person was told which category goes too.
        off_output = (request.get_json(silent=True) or {}).get('off_output') is True
        answer = _answer(cc.delete_collection, collection_id, off_output, said='"{name}" was deleted')
        schedule_group_deletes()
        return answer
    data = request.get_json(silent=True) or {}
    if 'name' in data and 'delete_at' in data:
        # Each is its own save with its own refusals, so a body with both would report one
        # and drop the other (dev/changelog/2345).
        return jsonify({'error': 'Send a name or a delete_at, one at a time'}), 400
    if 'name' in data:
        if not isinstance(data['name'], str):
            return jsonify({'error': 'Send the name as text'}), 400
        return _answer(cc.rename_collection, collection_id, data['name'], said='collection {id} is now "{name}"')
    if 'delete_at' in data:
        from ..channel_groups import parse_delete_at
        from ..scheduler import schedule_group_deletes
        when, problem = parse_delete_at(data['delete_at'], datetime.utcnow())
        if problem:
            return jsonify({'error': problem}), 400
        answer = _answer(cc.set_delete_at, collection_id, when)
        schedule_group_deletes()
        return answer
    return jsonify({'error': 'Send a name or a delete_at'}), 400


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>/output', methods=['POST'])
def collection_output(collection_id):
    """Put a collection on the IPTV output as a category (`on` true; `name` for a name of the
    category's own, absent to take the collection's), or take it off (`on` false), which
    removes the category and keeps the collection and its health check (DESIGN-collections.md
    6)."""
    from .. import dynamic_categories
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('on'), bool):
        return jsonify({'error': 'Say whether it is on the IPTV output: on is true or false'}), 400
    if not data['on']:
        return _answer(dynamic_categories.take_off_output, collection_id,
                       said=f'collection {collection_id} was taken off the IPTV output (category ' + '"{category}")')
    name = data.get('name')
    if name is not None and not isinstance(name, str):
        return jsonify({'error': 'Send the name as text, or leave it out to take the collection\'s'}), 400
    try:
        done = dynamic_categories.put_on_output(collection_id, name)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    log.info('Channel collections: collection %d is on the IPTV output as the category "%s"',
             collection_id, done['name'])
    return jsonify({'success': True, **done,
                    'url': url_for('iptv_output.arrange_category_page', category_id=done['id'])})


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>/search', methods=['POST'])
def collection_search(collection_id):
    """Give a collection a search, replace the one it has, or take it away (`search` null)."""
    data = request.get_json(silent=True) or {}
    if 'search' not in data or not (data['search'] is None or isinstance(data['search'], str)):
        return jsonify({'error': 'Send the search as text, or null to take it away'}), 400
    return _answer(cc.set_collection_search, collection_id, data['search'], said='"{name}" has a new search')


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>/refresh', methods=['POST'])
def collection_refresh(collection_id):
    """Run a collection's search again now."""
    try:
        cc.get_collection(collection_id)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    return jsonify({'success': True, **cc.refresh_now(cc.of_collection(collection_id), 'asked for by you')})


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>/channels', methods=['POST'])
def collection_add_channels(collection_id):
    """Add the channel rows in `channel_ids` to a collection by hand. `event_id` is the game
    they were picked for, named in the history."""
    data = request.get_json(silent=True) or {}
    ids = _ids(data.get('channel_ids'))
    if not ids:
        return jsonify({'error': 'Send channel_ids as a list of channel ids'}), 400
    try:
        carrying = _carrying(data.get('event_id'))
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    return _answer(cc.add_channels, cc.of_collection(collection_id), ids, carrying,
                   said='{added} channels were added by hand to "{name}"')


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>/groups', methods=['POST'])
def collection_add_group(collection_id):
    """Put a channel group in a collection by hand."""
    data = request.get_json(silent=True) or {}
    group_id = data.get('group_id')
    if not isinstance(group_id, int) or isinstance(group_id, bool):
        return jsonify({'error': 'Send group_id as a number'}), 400
    return _answer(cc.add_group, cc.of_collection(collection_id), group_id,
                   said='the merged channel "{group}" was added to "{name}"')


@channel_collections_bp.route('/api/channel-collections/members/<int:member_id>/left-out', methods=['POST'])
def member_left_out(member_id):
    """Leave one channel out of its collection, or put it back."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('left_out'), bool):
        return jsonify({'error': 'Send left_out as true or false'}), 400
    return _answer(cc.set_left_out, member_id, data['left_out'], cc.OF_COLLECTION)


@channel_collections_bp.route('/api/channel-collections/members/<int:member_id>/health-check', methods=['POST'])
def member_health_check(member_id):
    """Switch one channel's health check on or off in its collection (D11)."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('on'), bool):
        return jsonify({'error': 'Send on as true or false'}), 400
    return _answer(cc.set_check_off, member_id, not data['on'])


@channel_collections_bp.route('/api/channel-collections/members/<int:member_id>/taken-out', methods=['POST'])
def member_taken_out(member_id):
    """Take out a channel group the owner put in by hand."""
    return _answer(cc.remove_group, member_id, cc.OF_COLLECTION)


@channel_collections_bp.route('/api/channel-collections/changes/<int:change_id>')
def change_rows(change_id):
    """The channels one history line of a collection names, with the reason for each."""
    found = cc.change_rows(change_id)
    if found is None or cc.owner_of(found[0]).kind != cc.OF_COLLECTION:
        return jsonify({'error': 'That line of the history is gone.'}), 404
    _line, rows, total = found
    return jsonify({'success': True, 'total': total,
                    'rows': [{'name': r.name, 'kind': r.kind, 'reason': r.reason or '', 'group': r.group_id is not None,
                              'label': cc.CHANGE_WORDS.get(r.kind, r.kind)} for r in rows]})
