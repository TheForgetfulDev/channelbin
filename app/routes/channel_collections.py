"""Channel collections: the list, a collection's page and every change a person makes to one
(DESIGN-collections.md 5, D10, D11, D17, D18, dev/changelog/2260). The work is
app/channel_collections.py's; a route here checks what it was sent and answers in the envelope."""
import logging
from datetime import datetime

from flask import Blueprint, abort, jsonify, render_template, request, url_for

from .. import channel_collections as cc
from ..config import load_config
from ..output_arrangement import Refused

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
    if not isinstance(value, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in value):
        return None
    return value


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
    """Every collection by name with how many channels it holds, for Search's Add to a channel
    collection. Two queries."""
    from .. import db
    from ..database import ChannelCollection, OutputDynamicMember
    held = dict(db.session.query(OutputDynamicMember.collection_id, db.func.count(OutputDynamicMember.id))
                .filter(OutputDynamicMember.collection_id.isnot(None), OutputDynamicMember.sent.is_(True))
                .group_by(OutputDynamicMember.collection_id).all())
    rows = ChannelCollection.query.order_by(db.func.lower(ChannelCollection.name), ChannelCollection.id).all()
    return jsonify({'success': True, 'collections': [
        {'id': c.id, 'name': c.name, 'channels': held.get(c.id, 0), 'by_search': bool(c.search_params),
         'url': url_for('channel_collections.collection_page', collection_id=c.id)}
        for c in rows]})


@channel_collections_bp.route('/api/channel-collections', methods=['POST'])
def collection_make():
    """Make a collection: empty, filled by `search` (a channel search's parameters), by the
    channel rows in `channel_ids` added by hand, or both. Answered with its page's address."""
    data = request.get_json(silent=True) or {}
    search, channel_ids = data.get('search'), data.get('channel_ids')
    if not isinstance(data.get('name'), str):
        return jsonify({'error': 'Send the name as text'}), 400
    if search is not None and not isinstance(search, str):
        return jsonify({'error': 'Send the search as text'}), 400
    if channel_ids is not None and _ids(channel_ids) is None:
        return jsonify({'error': 'Send channel_ids as a list of channel ids'}), 400
    try:
        made = cc.make_collection(data['name'], search or None, channel_ids or ())
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    log.info('Channel collections: "%s" was made (id %s)', made['name'], made['id'])
    return jsonify({'success': True, **made,
                    'url': url_for('channel_collections.collection_page', collection_id=made['id']),
                    'fill_url': url_for('channels.channel_browser', coll=made['id'])})


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>', methods=['POST', 'DELETE'])
def collection_api(collection_id):
    """POST renames a collection (`name`) or sets, moves or clears its delete date
    (`delete_at`, an ISO instant or null); DELETE deletes it with its health check."""
    if request.method == 'DELETE':
        from ..scheduler import schedule_group_deletes
        answer = _answer(cc.delete_collection, collection_id, said='"{name}" was deleted')
        schedule_group_deletes()
        return answer
    data = request.get_json(silent=True) or {}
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
    """Add the channel rows in `channel_ids` to a collection by hand."""
    data = request.get_json(silent=True) or {}
    ids = _ids(data.get('channel_ids'))
    if not ids:
        return jsonify({'error': 'Send channel_ids as a list of channel ids'}), 400
    return _answer(cc.add_channels, cc.of_collection(collection_id), ids,
                   said='{added} channels were added by hand to "{name}"')


@channel_collections_bp.route('/api/channel-collections/<int:collection_id>/groups', methods=['POST'])
def collection_add_group(collection_id):
    """Put a channel group in a collection by hand."""
    data = request.get_json(silent=True) or {}
    group_id = data.get('group_id')
    if not isinstance(group_id, int) or isinstance(group_id, bool):
        return jsonify({'error': 'Send group_id as a number'}), 400
    return _answer(cc.add_group, cc.of_collection(collection_id), group_id,
                   said='the channel group "{group}" was added to "{name}"')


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
