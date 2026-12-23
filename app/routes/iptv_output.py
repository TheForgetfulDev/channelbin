"""The IPTV Output page and its actions (app/output_feed_view.py, mockup 53,
dev/changelog/1526).

A logged-in blueprint, unlike app/routes/output_feed.py: that one answers an IPTV player on
the player's own login, this one is ChannelBin's own page about it. The output's switch and
its settings rows save through `/api/settings/field`, the one validator of those keys; what
is here are the actions that route has no shape for.
"""
import json
import logging
import time

from flask import (Blueprint, abort, current_app, get_template_attribute, jsonify, render_template, request,
                   send_file)
from sqlalchemy.exc import IntegrityError

from .. import db, output_feed, output_feed_view, pip_channels, proxy_trust
from ..auth import lockout_key
from ..config import config_write_lock, load_config, load_for_edit, save_config, set_nested
from ..database import Account, OutputFeedLogin
from ..db_utils import retry_on_locked
from ..fmt_utils import counted, join_labels, lower_first

log = logging.getLogger(__name__)

iptv_output_bp = Blueprint('iptv_output', __name__)

@iptv_output_bp.route('/iptv-output')
def page():
    from ..database import UserPref
    from ..sports_view import layout_columns
    from .recordings import read_section_pref
    cfg = load_config()
    proxy = output_feed_view.proxy_state(cfg, request.headers,
                                         proxy_trust.wired(current_app).web,
                                         proxy_trust.is_trusted(request))
    key = output_feed_view.LAYOUT_PREF_KEY
    view = db.session.get(UserPref, output_feed_view.SETTINGS_VIEW_PREF)
    return render_template('iptv_output.html',
                           layout=list(output_feed_view.LAYOUT_COLS),
                           layout_cols=output_feed_view.LAYOUT_COLS,
                           layout_names=output_feed_view.LAYOUT_NAMES,
                           layout_pref=(layout_pref := read_section_pref(key)),
                           layout_at=layout_columns(layout_pref, output_feed_view.LAYOUT_COLS),
                           layout_pref_phone=read_section_pref(key + '_phone'), layout_pref_key=key,
                           settings_view='advanced' if view and view.value == '"advanced"' else 'basic',
                           settings_view_pref=output_feed_view.SETTINGS_VIEW_PREF,
                           **output_feed_view.page_context(cfg, request.host_url,
                                                           request.args, proxy))


@iptv_output_bp.route('/iptv-output/arrange')
def arrange_page():
    """Channels on the IPTV output: every category in the order a player gets them
    (DESIGN-output-feed.md 16.10, dev/changelog/1800, 1867); `?login=<id>` is one login's version
    (16.6, dev/changelog/1804). A login that is gone shows everyone's, and the page says so."""
    from ..output_arrangement_view import arrange_context
    login_id = request.args.get('login', type=int)
    cfg = load_config()
    ctx = arrange_context(cfg, login_id)
    return render_template('iptv_output_arrange.html', **ctx,
                           **output_feed_view.head_context(cfg, ctx['sent_everyone']))


#: Where a category page keeps its Columns choice (static/js/column-picker.js): one for the
#: categories whose channels are arranged, one for those a search fills, whose columns differ.
CATEGORY_COLUMNS_PREF = 'iptv_output_category_columns'
DYNAMIC_COLUMNS_PREF = 'iptv_output_dynamic_columns'


@iptv_output_bp.route('/iptv-output/arrange/<int:category_id>')
def arrange_category_page(category_id):
    """One category's channels, where each is turned on or off, previewed, renamed and moved
    (16.10, dev/changelog/1867); `?login=<id>` as on the list. A category that is gone is a 404."""
    from ..output_arrangement_view import category_context
    from .recordings import read_section_pref
    cfg = load_config()
    ctx = category_context(cfg, category_id, request.args.get('login', type=int))
    if ctx is None:
        abort(404)
    pref = DYNAMIC_COLUMNS_PREF if ctx['category']['dynamic'] else CATEGORY_COLUMNS_PREF
    ctx['boot']['columns'] = read_section_pref(pref)
    ctx['boot']['columns_pref'] = pref
    return render_template('iptv_output_category.html', **ctx,
                           **output_feed_view.head_context(cfg, ctx['sent_everyone']))


def _login_of(data):
    """The `login` of an arrangement write's body: absent or null for everyone, else a login id.
    Anything else is a 400 the caller answers with."""
    login_id = data.get('login') if isinstance(data, dict) else None
    if login_id is not None and (not isinstance(login_id, int) or isinstance(login_id, bool)):
        return None, (jsonify({'error': 'Say which login: login is an id, or null for everyone'}), 400)
    return login_id, None


def _everyone_only(data):
    """A 409 for a change that is everyone's alone (deleting, forgetting or hiding a category,
    either sort, putting a channel back where it arrived) when the body names a login, so a page
    that offered it for a login cannot make it happen for everyone by mistake."""
    login_id, bad = _login_of(data)
    if bad:
        return bad
    if login_id is not None:
        return jsonify({'error': 'This changes it for every login. Arrange for Everyone to do it.'}), 409
    return None


@iptv_output_bp.route('/api/iptv-output/arrange/record', methods=['POST'])
def arrange_record():
    """Record the place of whatever the output lists that has none (output_arrangement.reconcile()):
    Channels on the IPTV output's button for the bug path where a write missed it (16.4)."""
    from ..output_arrangement import reconcile
    return jsonify({'success': True, 'written': reconcile()})


def _typed_name(data):
    """The `name` of a rename's body: a string, or None to go back to the real one. Anything else
    is a 400 the caller answers with."""
    if not isinstance(data, dict) or 'name' not in data:
        return None, (jsonify({'error': 'Send a name, or null to clear it'}), 400)
    name = data['name']
    if name is not None and not isinstance(name, str):
        return None, (jsonify({'error': 'Send the name as text, or null to clear it'}), 400)
    return name, None


@iptv_output_bp.route('/api/iptv-output/arrange/items/<int:item_id>/name', methods=['POST'])
def arrange_item_name(item_id):
    """Set or clear the name an IPTV player is sent for a channel or group, for everyone or with
    `login` for that login alone. Nothing else in ChannelBin reads it (16.7); the after-request
    hook drops the kept answers."""
    from ..output_arrangement import Refused, rename_item
    data = request.get_json(silent=True) or {}
    name, bad = _typed_name(data)
    login_id, bad = (None, bad) if bad else _login_of(data)
    if bad:
        return bad
    try:
        done = rename_item(item_id, name, login_id)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    log.info('IPTV output: %s is sent as "%s"%s', done['real'], done['name'],
             f' to login {login_id}' if login_id is not None else '')
    return jsonify({'success': True, **done})


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/name', methods=['POST'])
def arrange_category_name(category_id):
    """Set or clear the name an IPTV player is sent for a category, for everyone or one login."""
    from ..output_arrangement import Refused, rename_category
    data = request.get_json(silent=True) or {}
    name, bad = _typed_name(data)
    login_id, bad = (None, bad) if bad else _login_of(data)
    if bad:
        return bad
    try:
        done = rename_category(category_id, name, login_id)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    log.info('IPTV output: category %d is sent as "%s"%s', category_id, done['name'],
             f' to login {login_id}' if login_id is not None else '')
    return jsonify({'success': True, **done})


def _where(data):
    """(place, after) from a move's body: `place` one of output_arrangement.PLACES, and with
    "after" the id it goes after. Anything else is a 400 the caller answers with."""
    from ..output_arrangement import PLACE_AFTER, PLACES
    place = data.get('place')
    if place not in PLACES:
        return None, None, (jsonify({'error': f'Say where to put it: place is one of {", ".join(PLACES)}'}), 400)
    after = data.get('after')
    if place == PLACE_AFTER and (not isinstance(after, int) or isinstance(after, bool)):
        return None, None, (jsonify({'error': 'Say which one it goes after: after is an id'}), 400)
    return place, after if place == PLACE_AFTER else None, None


def _arranged(fn, *args, what=''):
    """Run one of output_arrangement's moves and answer in the envelope: a Refused is the
    route's answer with its status. The after-request hook drops the kept answers."""
    from ..output_arrangement import Refused
    try:
        done = fn(*args)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    if what:
        log.info('IPTV output: %s', what.format(**(done if isinstance(done, dict) else {})))
    return jsonify({'success': True, **done})


@iptv_output_bp.route('/api/iptv-output/arrange/categories', methods=['POST'])
def arrange_category_make():
    """Make a category of the owner's own (DESIGN-output-feed.md 16.2). With `search`, a
    channel search's parameters, it is one that search fills (17.3): made at the end of the
    list, filled in this request, and answered with its page's address."""
    from ..output_arrangement import make_category
    data = request.get_json(silent=True) or {}
    name, bad = _typed_name(data)
    if bad:
        return bad
    if 'search' in data:
        from flask import url_for
        from .. import dynamic_categories
        from ..output_arrangement import Refused
        if not isinstance(data['search'], str) or not isinstance(name, str):
            return jsonify({'error': 'Send the name and the search as text'}), 400
        try:
            done = dynamic_categories.make(name, data['search'])
        except Refused as exc:
            return jsonify({'error': exc.message}), exc.status
        log.info('IPTV output: made the category "%s", filled by a search', done['name'])
        return jsonify({'success': True, **done,
                        'url': url_for('iptv_output.arrange_category_page', category_id=done['id'])})
    place, after, bad = _where(data)
    if bad:
        return bad
    return _arranged(make_category, name, place, after, what='made the category "{name}"')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/move', methods=['POST'])
def arrange_category_move(category_id):
    """Put a category first, last or after another in the list everyone gets, or with `login` in
    that login's own order (16.6)."""
    from ..output_arrangement import move_category
    data = request.get_json(silent=True) or {}
    place, after, bad = _where(data)
    login_id, bad = (None, bad) if bad else _login_of(data)
    if bad:
        return bad
    return _arranged(move_category, category_id, place, after, login_id,
                     what='moved the category "{name}"' + (f' for login {login_id}' if login_id is not None else ''))


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/delete', methods=['POST'])
def arrange_category_delete(category_id):
    """Delete a category the owner made; `to` is where what is in it goes: "home", each back to
    the category it arrived in, or a category id. Everyone's alone."""
    from ..output_arrangement import TO_HOME, delete_category
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    to = data.get('to', TO_HOME)
    if to != TO_HOME and (not isinstance(to, int) or isinstance(to, bool)):
        return jsonify({'error': 'Say where what is in it goes: "home" or a category id'}), 400
    return _arranged(delete_category, category_id, to,
                     what=f'deleted category {category_id}, moving ' + '{moved} item(s) out of it')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/forget', methods=['POST'])
def arrange_category_forget(category_id):
    """Forget an arrived category nothing arrives in or is in any more (16.2). Everyone's alone."""
    from ..output_arrangement import forget_category
    bad = _everyone_only(request.get_json(silent=True) or {})
    if bad:
        return bad
    return _arranged(forget_category, category_id, what='forgot the category "{source}"')


@iptv_output_bp.route('/api/iptv-output/arrange/items/<int:item_id>/move', methods=['POST'])
def arrange_item_move(item_id):
    """Put a channel, group or league's channels in a category, at a place in it, for everyone or
    with `login` for that login alone (16.6)."""
    from ..output_arrangement import move_item
    data = request.get_json(silent=True) or {}
    category_id = data.get('category')
    if not isinstance(category_id, int) or isinstance(category_id, bool):
        return jsonify({'error': 'Say which category: category is an id'}), 400
    place, after, bad = _where(data)
    login_id, bad = (None, bad) if bad else _login_of(data)
    if bad:
        return bad
    return _arranged(move_item, item_id, category_id, place, after, login_id,
                     what=f'moved item {item_id} to ' + '"{category}"'
                     + (f' for login {login_id}' if login_id is not None else ''))


def _sort_of(data):
    """(sort, dir) from a sort's body: `sort` a word, `dir` 1 or -1 (1 when absent). Anything else
    is a 400 the caller answers with; which words a list takes is output_arrangement's to say."""
    sort = data.get('sort')
    direction = data.get('dir', 1)
    if not isinstance(sort, str):
        return None, None, (jsonify({'error': 'Say how to sort: sort is a word'}), 400)
    if direction not in (1, -1) or isinstance(direction, bool):
        return None, None, (jsonify({'error': 'Say which way: dir is 1 or -1'}), 400)
    return sort, direction, None


@iptv_output_bp.route('/api/iptv-output/arrange/sort', methods=['POST'])
def arrange_category_sort():
    """How the categories are ordered for everyone (DESIGN-output-feed.md 16.10). Everyone's
    alone: a login's arrows give it an order of its own instead."""
    from ..output_arrangement import set_category_sort
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    sort, direction, bad = _sort_of(data)
    if bad:
        return bad
    return _arranged(set_category_sort, sort, direction, what='the categories are sorted by {sort}')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/sort', methods=['POST'])
def arrange_item_sort(category_id):
    """How a category's channels are ordered for everyone (16.10). Everyone's alone. A category
    a search fills has its own sort and no order by hand (17.3)."""
    from ..database import OUTPUT_CATEGORY_DYNAMIC, OutputCategory
    from ..output_arrangement import set_item_sort
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    sort, direction, bad = _sort_of(data)
    if bad:
        return bad
    cat = db.session.get(OutputCategory, category_id)
    if cat is not None and cat.origin == OUTPUT_CATEGORY_DYNAMIC:
        from .. import dynamic_categories
        return _arranged(dynamic_categories.set_sort, category_id, sort, direction,
                         what='the channels in "{name}" are sorted by {sort}')
    return _arranged(set_item_sort, category_id, sort, direction,
                     what='the channels in "{name}" are sorted by {sort}')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/search', methods=['POST'])
def arrange_category_search(category_id):
    """Replace the search that fills a category and run it (DESIGN-output-feed.md 17.6).
    Everyone's alone."""
    from .. import dynamic_categories
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    if not isinstance(data.get('search'), str):
        return jsonify({'error': 'Send the search as text'}), 400
    return _arranged(dynamic_categories.set_search, category_id, data['search'],
                     what='the category "{name}" has a new search')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/bar', methods=['POST'])
def arrange_category_bar(category_id):
    """Set the bar a channel must clear to be in a category a search fills, and judge its
    channels against it now (DESIGN-output-feed.md 17.7): `alive` true or false, `min_score` 0
    to 100 or null, `min_height` 720, 1080, 2160 or null. Everyone's alone. A play is never cut
    by a channel leaving (17.6)."""
    from .. import dynamic_categories
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    if not isinstance(data.get('alive'), bool):
        return jsonify({'error': 'Say whether a channel must have passed its last health check'}), 400
    for key in ('min_score', 'min_height'):
        value = data.get(key)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
            return jsonify({'error': 'Send the score and the picture as whole numbers, or leave them out'}), 400
    return _arranged(dynamic_categories.set_bar, category_id, data['alive'], data.get('min_score'),
                     data.get('min_height'), what='the category "{name}" has a new bar')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/refresh', methods=['POST'])
def arrange_category_refresh(category_id):
    """Run a category's search again now (17.6). When other work holds it back, the answer says
    what it waits for and a run is queued. Everyone's alone: the search is run for every login
    at once."""
    from .. import channel_collections, dynamic_categories
    from ..output_arrangement import Refused
    bad = _everyone_only(request.get_json(silent=True) or {})
    if bad:
        return bad
    try:
        dynamic_categories.settings(category_id)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    return jsonify({'success': True, **channel_collections.refresh_now(channel_collections.of_category(category_id), 'asked for by you')})


@iptv_output_bp.route('/api/iptv-output/arrange/changes/<int:change_id>')
def arrange_change_rows(change_id):
    """The channels one line of a dynamic category's history names, with each one's reason
    (17.11): what the line shows when it is opened."""
    from .. import channel_collections
    found = channel_collections.change_rows(change_id)
    if found is None or channel_collections.owner_of(found[0]).kind != channel_collections.OF_CATEGORY:
        return jsonify({'error': 'That line of the history is no longer kept'}), 404
    _line, rows, total = found
    return jsonify({'success': True, 'total': total,
                    'rows': [{'name': r.name, 'kind': r.kind, 'reason': r.reason or '',
                              'group': r.group_id is not None,
                              'label': channel_collections.CHANGE_WORDS.get(r.kind, r.kind)} for r in rows]})


@iptv_output_bp.route('/api/iptv-output/arrange/members/<int:member_id>/left-out', methods=['POST'])
def arrange_member_left_out(member_id):
    """Leave one channel out of the category a search fills, or put it back (17.2). Everyone's
    alone: leaving a channel out for one login is Choose channels on the IPTV Output page. A play
    of it is never cut (17.6)."""
    from .. import channel_collections
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    if not isinstance(data.get('left_out'), bool):
        return jsonify({'error': 'Say whether the channel is left out'}), 400
    return _arranged(channel_collections.set_left_out, member_id, data['left_out'], channel_collections.OF_CATEGORY,
                     what=f'member {member_id} of category ' + '{category_id}: left out is {left_out}')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/groups', methods=['POST'])
def arrange_category_add_group(category_id):
    """Put a channel group in a category a search fills, by hand (DESIGN-output-feed.md 17.13):
    it plays as one channel with failover, and stays whatever the search finds until it is taken
    out. Everyone's alone."""
    from .. import channel_collections
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    group_id = data.get('group_id')
    if not isinstance(group_id, int) or isinstance(group_id, bool):
        return jsonify({'error': 'Say which channel group to add'}), 400
    return _arranged(channel_collections.add_group, channel_collections.of_category(category_id), group_id,
                     what='the channel group "{group}" was added to the category "{name}"')


@iptv_output_bp.route('/api/iptv-output/arrange/members/<int:member_id>/taken-out', methods=['POST'])
def arrange_member_taken_out(member_id):
    """Take a channel group the owner added by hand out of its category (17.13). It stays when
    the category's search finds it too, which the answer says (`stays`). Everyone's alone. A
    play of it is never cut (17.6)."""
    from .. import channel_collections
    bad = _everyone_only(request.get_json(silent=True) or {})
    if bad:
        return bad
    return _arranged(channel_collections.remove_group, member_id, channel_collections.OF_CATEGORY,
                     what='the channel group "{group}" was taken out of category {category_id}')


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/hidden', methods=['POST'])
def arrange_category_hidden(category_id):
    """Hide a category from every IPTV player, or show it again (16.10). Everyone's alone. The
    plays of its channels are ended by name after the write, never inside it, as taking one
    channel off the output does."""
    from ..output_arrangement import Refused, set_hidden
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    if not isinstance(data.get('hidden'), bool):
        return jsonify({'error': 'Say whether the category is hidden'}), 400
    hidden = data['hidden']
    try:
        done = set_hidden(category_id, hidden)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    cut = output_feed.stop_category(category_id, load_config()) if hidden and done['moved'] else 0
    if done['moved']:
        log.info('IPTV output: the category "%s" is %s%s', done['name'],
                 'hidden from IPTV players' if hidden else 'shown to IPTV players again',
                 f', {counted(cut, "play")} cut' if cut else '')
    return jsonify({'success': True, **done, 'cut': cut})


@iptv_output_bp.route('/api/iptv-output/arrange/logins/<int:login_id>/back', methods=['POST'])
def arrange_login_back(login_id):
    """Put one of a login's differences back to everyone's, or all of them (16.6): `what` is one
    of output_arrangement.BACKS and `id` the item or category it is about."""
    from ..output_arrangement import BACK_ALL, BACK_CATEGORIES, put_back
    data = request.get_json(silent=True) or {}
    what = data.get('what')
    target = data.get('id')
    if what not in (BACK_ALL, BACK_CATEGORIES) and (not isinstance(target, int) or isinstance(target, bool)):
        return jsonify({'error': 'Say which channel or category: id is an id'}), 400
    return _arranged(put_back, login_id, what, target,
                     what=f'put back {what} {target or ""} for login {login_id}')


@iptv_output_bp.route('/api/iptv-output/rows/<int:feed_id>', methods=['POST'])
def set_row(feed_id):
    """Take one channel or group off the output, or put it back. A play of a row that went
    off is ended by name, after the write and never inside it."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('on'), bool):
        return jsonify({'error': 'Say whether the channel is on the output'}), 400
    on = data['on']
    kind, row_id = output_feed.decode_feed_id(feed_id)
    if kind == output_feed.KIND_UP_NEXT:
        from .. import sports_up_next
        league_id = sports_up_next.league_of(row_id)
        try:
            done = sports_up_next.switch(league_id, on) if league_id is not None else None
        except sports_up_next.NotFollowed as exc:
            return jsonify({'error': str(exc)}), 409
        if done is None:
            return jsonify({'error': 'That Up next channel no longer exists'}), 404
        return jsonify({'success': True, 'name': done['name'], 'on': on, 'cut': done['cut']})
    if kind == output_feed.KIND_SPORTS:
        return jsonify({'error': 'A sports channel is turned on and off on its league\'s page '
                                 'in Sports'}), 400
    if kind in output_feed.DYNAMIC_KINDS:
        return jsonify({'error': 'A search fills its category. Leave it out on the category\'s page '
                                 'instead'}), 400
    if kind == output_feed.KIND_PIP and output_feed.pip_swapped(feed_id):
        return jsonify({'error': 'A swapped copy follows its channel. Turn it off with Swapped copy, under '
                                 'Picture-in-picture channels'}), 400

    @retry_on_locked()
    def _switch_and_commit():
        row, moved = output_feed.set_on_output(kind, row_id, on)
        if row is None:
            return None, False
        db.session.commit()
        return row.name, moved

    name, moved = _switch_and_commit()
    if name is None:
        return jsonify({'error': 'That channel no longer exists' if kind == output_feed.KIND_PIP
                        else 'That channel is not in the TV Guide any more'}), 404
    if on:
        cut = 0
    elif kind == output_feed.KIND_PIP:
        cut = output_feed.stop_pip(row_id)      # its swapped copy goes with it
    else:
        cut = output_feed.stop_feed_id(feed_id, output_feed.REASON_TAKEN_OFF)
    if moved:
        log.info('IPTV output: %s %s (feed id %d)%s', name,
                 'put back on' if on else 'taken off', feed_id,
                 f', {counted(cut, "play")} cut' if cut else '')
    return jsonify({'success': True, 'name': name, 'on': on, 'cut': cut})


def _pip_numbers(row_id: int) -> dict:
    """The channel numbers a picture-in-picture channel and its swapped copy have right now, 0
    for one that is not on the output."""
    nums = {r.feed_id: r.num for r in output_feed.catalog(load_config())}
    return {'num': nums.get(output_feed.feed_id_for_pip(row_id), 0),
            'swapped_num': nums.get(output_feed.feed_id_for_pip(row_id, True), 0)}


def _pip_gone():
    return jsonify({'error': 'That picture-in-picture channel no longer exists'}), 404


@iptv_output_bp.route('/api/iptv-output/pip/pickers')
def pip_pickers():
    """What the setup dialog's pickers list: the coming games and the TV Guide's rows."""
    return jsonify({'success': True, **pip_channels.picker_data(load_config())})


@iptv_output_bp.route('/api/iptv-output/pip/would-play', methods=['POST'])
def pip_would_play():
    """What the two pictures of the draft in the setup dialog would start from right now, and
    the connections that takes. A read: nothing is saved and no connection is taken."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    main, inset = (pip_channels.clean_draft_source(data.get(k)) for k in ('main', 'inset'))
    return jsonify({'success': True, **pip_channels.would_play(main, inset, load_config())})


@iptv_output_bp.route('/api/iptv-output/pip', methods=['POST'])
def pip_create():
    """Create a picture-in-picture channel. Nothing is on the output until this."""
    cfg = load_config()
    try:
        spec = pip_channels.clean(request.get_json(silent=True) or {})
        pip_channels.check_sources(spec, cfg)
    except pip_channels.PipRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    row = pip_channels.create(spec)
    return jsonify({'success': True, 'id': row.id, 'name': row.name, **_pip_numbers(row.id)})


@iptv_output_bp.route('/api/iptv-output/pip/<int:row_id>', methods=['POST'])
def pip_change(row_id):
    """Save a picture-in-picture channel's name, pictures and layout. A play on its card asks
    again at once; one on its two pictures changes in place (`changing`); one on its big
    picture alone keeps it until it tunes in again (`kept`)."""
    cfg = load_config()
    try:
        spec = pip_channels.clean(request.get_json(silent=True) or {})
        pip_channels.check_sources(spec, cfg)
    except pip_channels.PipRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    row = pip_channels.change(row_id, spec)
    if row is None:
        return _pip_gone()
    cut = 0 if row.swapped_copy else output_feed.stop_pip(row_id, swapped_only=True)
    _asked, kept, changing = output_feed.refresh_pip(row_id)
    return jsonify({'success': True, 'id': row.id, 'name': row.name, 'kept': kept, 'changing': changing,
                    'cut': cut, **_pip_numbers(row.id)})


@iptv_output_bp.route('/api/iptv-output/pip/<int:row_id>/swap', methods=['POST'])
def pip_swap(row_id):
    try:
        row = pip_channels.swap(row_id)
    except pip_channels.PipRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    if row is None:
        return _pip_gone()
    _asked, kept, changing = output_feed.refresh_pip(row_id)
    return jsonify({'success': True, 'name': row.name, 'kept': kept, 'changing': changing})


@iptv_output_bp.route('/api/iptv-output/pip/<int:row_id>/clear', methods=['POST'])
def pip_clear(row_id):
    """Take both pictures off. Its swapped copy leaves the output, so a play of that ends by
    name; a play of the channel itself goes to the card saying nothing is set up."""
    row = pip_channels.clear(row_id)
    if row is None:
        return _pip_gone()
    cut = output_feed.stop_pip(row_id, swapped_only=True)
    moved = output_feed.clear_pip(row_id)
    return jsonify({'success': True, 'name': row.name, 'cut': cut, 'moved': moved})


@iptv_output_bp.route('/api/iptv-output/pip/<int:row_id>/swapped-copy', methods=['POST'])
def pip_swapped_copy(row_id):
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('on'), bool):
        return jsonify({'error': 'Say whether the swapped copy is offered'}), 400
    try:
        row = pip_channels.set_swapped_copy(row_id, data['on'])
    except pip_channels.PipRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    if row is None:
        return _pip_gone()
    cut = 0 if data['on'] else output_feed.stop_pip(row_id, swapped_only=True)
    return jsonify({'success': True, 'name': row.name, 'on': data['on'], 'cut': cut, **_pip_numbers(row.id)})


@iptv_output_bp.route('/api/iptv-output/pip/<int:row_id>', methods=['DELETE'])
def pip_remove(row_id):
    """Remove a picture-in-picture channel from the output: the row is deleted and its plays
    end by name, after the write and never inside it."""
    name = pip_channels.remove(row_id)
    if name is None:
        return _pip_gone()
    cut = output_feed.stop_pip(row_id)
    return jsonify({'success': True, 'name': name, 'cut': cut})


@iptv_output_bp.route('/api/iptv-output/lockouts/clear', methods=['POST'])
def clear_lockout():
    """Let one address locked out of the IPTV output after wrong logins try again now, and
    forget how many times it has been locked out. One address a call, never every one
    (output_feed.login_failures, dev/changelog/1774)."""
    address = (request.get_json(silent=True) or {}).get('address')
    if not isinstance(address, str) or not address.strip():
        return jsonify({'error': 'Say which address to let back in'}), 400
    address = address.strip()
    cleared = output_feed.login_failures.clear(address)
    if cleared:
        log.info('IPTV output: the wrong-login lockout of %s was cleared from the IPTV Output '
                 'page, with its count of past lockouts', lockout_key(address))
    return jsonify({'success': True, 'cleared': cleared})


@iptv_output_bp.route('/api/iptv-output/watching')
def watching_list():
    """The top bar's IPTV output list: Watching now's own rows (output_feed_view.watching_rows()),
    drawn by _iptv_output_parts.html::watching_pop_rows, so the list and the card never say
    different things. Asked only when the chip is opened: building the rows reads the catalog and
    the listings, which the nav poll of every open tab must not."""
    rows = output_feed_view.watching_rows(load_config())
    draw = get_template_attribute('_iptv_output_parts.html', 'watching_pop_rows')
    return jsonify({'success': True, 'count': len(rows), 'html': str(draw(rows))})


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/stop', methods=['POST'])
def stop_play(session_id):
    if not output_feed.stop_session(session_id):
        return jsonify({'error': 'That play has already ended'}), 404
    return jsonify({'success': True})


def plays_answer(cfg: dict) -> dict:
    """The live plays with what each is receiving (output_feed.live_play_facts()), and each
    account's seats: its limit, what holds them now, and whether a block keeps ChannelBin off it.
    Shared by /api/iptv-output/plays and the MCP server's iptv_output_plays."""
    from .. import account_blocks, connection_limits as connlim
    accounts = Account.query.order_by(Account.id).all()
    limits = connlim.limits_for_accounts(
        accounts, cfg.get('accounts', {}).get('default_max_connections', 1))
    blocked = account_blocks.blocked_account_ids([a.id for a in accounts])
    names = {a.id: a.name for a in accounts}
    plays = output_feed.live_play_facts()
    for play in plays:
        play['account_name'] = names.get(play['account_id'])
    return {
        'plays': plays,
        'accounts': [{'id': a.id, 'name': a.name, 'limit': limits.get(a.id),
                      'held_by': sorted(kind for kind, _ in connlim.account_holders(a.id)),
                      'blocked': a.id in blocked} for a in accounts]}


@iptv_output_bp.route('/api/iptv-output/plays')
def plays_now():
    """Every live play and what it is receiving right now, for a play that looks wrong on the
    TV (dev/changelog/2094). Masked like the play's own log lines: no stream address."""
    return jsonify({'success': True, **plays_answer(load_config())})


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/sample', methods=['POST'])
def start_play_sample(session_id):
    body = request.get_json(silent=True) or {}
    low, high = output_feed.SAMPLE_SECONDS_BOUNDS
    try:
        seconds = float(body.get('seconds', 60))
    except (TypeError, ValueError):
        return jsonify({'error': 'seconds must be a number'}), 400
    if not low <= seconds <= high:
        return jsonify({'error': f'seconds must be from {low} to {high}'}), 400
    try:
        sample = output_feed.start_sample(session_id, seconds)
    except output_feed.SampleRefused as exc:
        return jsonify({'error': f'No sample: {exc}.'}), 409
    if sample is None:
        return jsonify({'error': 'That play has already ended'}), 404
    return jsonify({'success': True, 'sample': sample.view(time.monotonic())})


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/sample')
def play_sample(session_id):
    sample = output_feed.sample_of(session_id)
    if sample is None:
        return jsonify({'error': 'That play has no sample'}), 404
    return jsonify({'success': True, 'sample': sample.view(time.monotonic())})


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/sample.ts')
def play_sample_file(session_id):
    sample = output_feed.sample_of(session_id)
    if sample is None:
        return jsonify({'error': 'That play has no sample'}), 404
    if sample.state == output_feed.SAMPLE_RUNNING:
        return jsonify({'error': 'The sample is still being taken'}), 409
    try:
        fh = open(sample.path, 'rb')
    except OSError:
        # Deleted or swept between the lookup and here.
        return jsonify({'error': 'That play has no sample'}), 404
    return send_file(fh, mimetype='video/mp2t', as_attachment=True,
                     download_name=f'play-{session_id}-sample.ts')


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/sample', methods=['DELETE'])
def delete_play_sample(session_id):
    if not output_feed.drop_sample(session_id):
        return jsonify({'error': 'That play has no sample'}), 404
    return jsonify({'success': True})


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/move-options')
def move_play_options(session_id):
    """What the stop-using dialog needs to move a play (static/js/avoid-channel.js,
    dev/changelog/1889): the play's game, if it plays one, the channel it is on as a provider
    stream with every account's copy, the play's account, and the reasons it offers."""
    from .. import channel_avoids
    from ..database import SportsEvent
    session = output_feed.get_session(session_id)
    if session is None or not session.live:
        return jsonify({'error': 'That play has already ended.'}), 404
    offer = output_feed.move_offer(session)
    if offer != output_feed.MOVE_OFFERED:
        return jsonify({'error': session.to_dict().get('move_why') or 'That play cannot be moved.'}), 409
    event = db.session.get(SportsEvent, session.event_id) if session.event_id is not None else None
    account = db.session.get(Account, session.account_id) if session.account_id is not None else None
    streams = channel_avoids.streams_of([session.channel_id]) if session.channel_id is not None else []
    if not streams:
        return jsonify({'error': 'The channel it plays is no longer stored.'}), 404
    return jsonify({'success': True, 'game': channel_avoids.game_context(event) if event is not None else None,
                    'streams': streams,
                    'play_account': {'id': session.account_id, 'name': account.name if account else ''},
                    'reasons': channel_avoids.reason_options(event is not None)})


def _kept_said(kept) -> str:
    """The sentence the stop-using dialog's toast says for what channel_avoids.keep_off_channel()
    kept: the live Move's and a finished play's alike (dev/changelog/2018)."""
    from .. import channel_avoids
    name = f'"{kept.name}"'
    copies = ''
    if kept.copies_marked:
        copies = (f' {counted(kept.copies_marked, "other copy", "other copies")} of its stream '
                  f'{"was" if kept.copies_marked == 1 else "were"} given the same.')
    if kept.outcome == channel_avoids.KEPT_OFF:
        # A game's name keeps its casing; "Every NHL game" drops only its first letter.
        off = kept.kept_off if kept.choice == channel_avoids.AVOID_GAME else lower_first(kept.kept_off)
        return f'{name} is kept off {off}.'
    if kept.outcome == channel_avoids.KEPT_ADJUSTED:
        return (f'{name} now has a score adjustment of {channel_avoids.LAST_ADJUSTMENT}, so a channel '
                f'group, a game or a recording tries it last, until you set it back on its channel '
                f'page.{copies}')
    if kept.outcome == channel_avoids.KEPT_ALREADY:
        return f'{name} already had a score adjustment of {channel_avoids.LAST_ADJUSTMENT}.'
    if kept.outcome == channel_avoids.KEPT_HIDDEN:
        said = f'{name} is hidden, and listed with your hidden channels.{copies}'
        if kept.deferred:
            names = join_labels([f'"{n}"' for n in kept.deferred])
            said += (f' {names} {"stays" if len(kept.deferred) == 1 else "stay"} visible while in the TV '
                     f'Guide or a channel group.')
        return said
    raise ValueError(f'Unknown kept outcome "{kept.outcome}"')


def _keep_answer(choice, channel_id, data, source, event_id, where):
    """Keep the dialog's answer in its own unit (channel_avoids.keep_off_channel()). Returns
    (Kept, None), or (None, a JSON error response) when nothing could be kept: the dialog stays
    open with the error in it, and nothing else is asked."""
    from sqlalchemy.exc import SQLAlchemyError
    from .. import channel_avoids
    try:
        return channel_avoids.keep_off_channel(choice, channel_id, data.get('reach'), data.get('reason'),
                                               data.get('note'), source, event_id=event_id, where=where), None
    except channel_avoids.AvoidRefused as exc:
        return None, (jsonify({'error': exc.message}), exc.status)
    except SQLAlchemyError:
        db.session.rollback()
        log.exception('Channel %d: a stop-using answer could not be written', channel_id)
        return None, (jsonify({'error': 'What you chose could not be saved, so nothing changed. Try again '
                                        'in a moment.'}), 503)


def _requested_channel(data, default):
    """The `channel_id` the dialog was opened on, or `default` when none was sent; None when the
    value is not a whole number."""
    raw = data.get('channel_id', default)
    if isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/move', methods=['POST'])
def move_play(session_id):
    """Watching now's "Move to another channel", on the dashboard and this page
    (output_feed.move_by_hand, dev/changelog/1675), with the stop-using dialog's answer
    (dev/changelog/1889): `keep` (channel_avoids.KEEPS), `reach`, `reason`, `note`, and
    `channel_id`, the channel the dialog was opened on.

    The answer is kept FIRST, in its own unit, and only then is the play asked to move
    (dev/changelog/2018), so a move that is refused, ends the play or finds the play already
    gone never loses it. An answer that cannot be kept is an error and nothing moves: the dialog
    stays open with it. Once it is kept the reply is a success whatever came of the move, with
    `moved` and a `message` saying both; Just this play keeps nothing, so a refused move is an
    error as it always was."""
    from .. import channel_avoids
    data = request.get_json(silent=True) or {}
    session = output_feed.get_session(session_id)
    if session is None:
        if data.get('keep') in (None, channel_avoids.KEEP_PLAY):
            return jsonify({'error': 'That play has already ended.'}), 404
        return jsonify({'error': 'That play has already ended and is no longer held here, so nothing was '
                                 'saved. Stop using the channel from the play\'s line under Recent plays.'}), 404
    offer = output_feed.move_offer(session) if session.live else output_feed.MOVE_NO_CHANNEL
    if offer in (output_feed.MOVE_NOWHERE, output_feed.MOVE_TWO_PICTURES):
        # Never offered the dialog: nothing it could have asked is kept.
        return jsonify({'error': session.to_dict().get('move_why') or 'That play cannot be moved.'}), 409
    channel_id = _requested_channel(data, session.channel_id)
    if channel_id is None and 'channel_id' not in data:
        return jsonify({'error': 'That play is not on a channel right now.'}), 409
    played = output_feed.played_channels(session)
    if channel_id is None or channel_id not in played:
        return jsonify({'error': 'That play was not on that channel.'}), 409
    # The game that channel played: a sports play that moved on to the next game by itself keeps
    # a channel it left off the game it carried, never the one playing now.
    event_id = played[channel_id]
    choice = data.get('keep')
    answer = output_feed.MoveAnswer(choice, data.get('reach'), data.get('reason'), data.get('note'))
    try:
        answer.note = channel_avoids.check(choice, answer.reach, answer.reason, answer.note,
                                           channel_avoids.SOURCE_MOVE, event_id is not None)
    except channel_avoids.AvoidRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    kept = None
    if choice != channel_avoids.KEEP_PLAY:
        kept, failed = _keep_answer(choice, channel_id, data, channel_avoids.SOURCE_MOVE, event_id,
                                    'Watching now')
        if failed:
            return failed
    saved = _kept_said(kept) if kept else ''

    def kept_but(why):
        log.info('IPTV output: play %s kept channel %d off (%s, %s, %s) but did not move: %s',
                 session_id, channel_id, choice, answer.reach, answer.reason, why)
        return jsonify({'success': True, 'moved': False, 'kept': kept.outcome, 'warning': True,
                        'message': f'{saved} {why}'})

    if channel_id != session.channel_id:
        # Judged on a channel the play has since left by itself: nothing to move off.
        why = output_feed.moved_off_text(session.channel_name)
        if kept is None:
            return jsonify({'error': why}), 409
        return kept_but(why)
    try:
        done = output_feed.move_by_hand(session_id, answer, expect_channel=channel_id)
    except output_feed.FeedRefused as exc:
        if kept is None:
            return jsonify({'error': exc.message}), exc.status
        return kept_but(f'It could not move: {exc.message}')
    if done.outcome in (output_feed.MOVE_ENDED, output_feed.MOVE_TO_CARD):
        if done.outcome == output_feed.MOVE_ENDED:
            why = ' '.join(x for x in (session.reason_text(), session.detail) if x)
            said = f'Nothing else would start, so the play ended. {why}'.strip()
        else:
            said = 'Nothing else would start, so it is showing its card. It tries again by itself.'
        if kept is None:
            return jsonify({'error': said}), 409
        return kept_but(said)
    if done.outcome != output_feed.MOVE_MOVED:
        raise ValueError(f'Unknown move outcome "{done.outcome}"')
    left = f'"{done.from_name}"'
    said = saved or f'Nothing else changes: {left} is still used everywhere else.'
    log.info('IPTV output: play %s moved by hand from %s to "%s" (%s, %s, %s; %d other copies marked)',
             session_id, left, done.to_name, choice, answer.reach, answer.reason,
             kept.copies_marked if kept else 0)
    return jsonify({'success': True, 'moved': True, 'moved_to': done.to_name, 'left': done.from_name,
                    'left_channel_id': done.from_id, 'kept': kept.outcome if kept else None,
                    'warning': False, 'message': f'Moved to "{done.to_name}". {said}'})


def _past_play(play_id: int, channel_id):
    """A finished play in the history and the channel the dialog is about (dev/changelog/2018):
    (play, the channel's last stretch or None, None), or (None, None, a JSON error) when the play
    is no longer kept or the channel is not one it names. A channel's delete clears its id from
    the play and its stretches (detach_channel_references), so a deleted channel reads as no
    longer stored, the way the live path answers."""
    from ..database import OutputFeedPlay, OutputFeedPlayStretch
    if channel_id is None:
        return None, None, (jsonify({'error': 'Say which channel the play was on.'}), 400)
    play = db.session.get(OutputFeedPlay, play_id)
    if play is None:
        return None, None, (jsonify({'error': 'That play is no longer kept.'}), 404)
    legs = (OutputFeedPlayStretch.query.filter_by(play_id=play.id)
            .order_by(OutputFeedPlayStretch.position).all())
    named = {leg.channel_id for leg in legs} | {play.channel_id}
    named.discard(None)
    if channel_id not in named:
        return None, None, (jsonify({'error': 'The channel it played is no longer stored.'}), 404)
    on = [leg for leg in legs if leg.channel_id == channel_id]
    return play, (on[-1] if on else None), None


@iptv_output_bp.route('/api/iptv-output/history/<int:play_id>/stop-options')
def past_play_options(play_id):
    """What the stop-using dialog needs for a channel a finished play was on (Recent plays and
    the Activity tab, dev/changelog/2018): the channel as a provider stream with every account's
    copy, its account, the reasons, and the game the play was on that channel when it stored one.
    A game pruned since offers only the answers that need no game, and `game_note` says so."""
    from .. import channel_avoids
    from ..database import Channel, SportsEvent
    channel_id = request.args.get('channel_id', type=int)
    _play, leg, failed = _past_play(play_id, channel_id)
    if failed:
        return failed
    streams = channel_avoids.streams_of([channel_id])
    channel = db.session.get(Channel, channel_id)
    if not streams or channel is None:
        return jsonify({'error': 'The channel it played is no longer stored.'}), 404
    event_id = leg.event_id if leg is not None else None
    event = db.session.get(SportsEvent, event_id) if event_id is not None else None
    note = ('The game it played is no longer stored, so only the answers that need no game are offered.'
            if event_id is not None and event is None else '')
    account = db.session.get(Account, channel.account_id)
    return jsonify({'success': True, 'game': channel_avoids.game_context(event) if event is not None else None,
                    'game_note': note, 'streams': streams,
                    'play_account': {'id': channel.account_id, 'name': account.name if account else ''},
                    'reasons': channel_avoids.reason_options(event is not None)})


@iptv_output_bp.route('/api/iptv-output/history/<int:play_id>/stop', methods=['POST'])
def past_play_stop(play_id):
    """Keep a channel a finished play was on off what the stop-using dialog says (dev/changelog/
    2018): `channel_id`, `keep` (any of channel_avoids.KEEPS but Just this play: nothing is
    playing), `reach`, `reason` and `note`. Nothing moves; the answer is kept in one unit."""
    from .. import channel_avoids
    data = request.get_json(silent=True) or {}
    channel_id = _requested_channel(data, None)
    _play, leg, failed = _past_play(play_id, channel_id)
    if failed:
        return failed
    kept, failed = _keep_answer(data.get('keep'), channel_id, data, channel_avoids.SOURCE_HISTORY,
                                leg.event_id if leg is not None else None, 'a past play on IPTV Output')
    if failed:
        return failed
    log.info('IPTV output: channel %d kept off from past play %d (%s, %s, %s)', channel_id, play_id,
             data.get('keep'), data.get('reach'), data.get('reason'))
    return jsonify({'success': True, 'kept': kept.outcome, 'message': _kept_said(kept)})


@iptv_output_bp.route('/api/iptv-output/accounts/<int:account_id>', methods=['POST'])
def set_account(account_id):
    """Whether the output may play from one account (`allow`), or how many of its
    connections recordings leave alone (`held`). Both are config keys the Settings page
    holds too, written under the same lock."""
    data = request.get_json(silent=True) or {}
    # Read before the config lock, so the lock is held no longer than the save needs.
    accounts = {a.id: a.name for a in Account.query.all()}
    if account_id not in accounts:
        return jsonify({'error': 'There is no such account'}), 404
    name = accounts[account_id]

    if 'allow' in data:
        if not isinstance(data['allow'], bool):
            return jsonify({'error': 'Say whether the account is allowed'}), 400
        allow = data['allow']
        with config_write_lock:
            cfg, file_cfg = load_for_edit()
            stored = output_feed.allowed_account_ids(output_feed.feed_config(cfg))
            # An empty list means every account, including one added later.
            allowed = set(accounts) if stored is None else set(stored) & set(accounts)
            if allow:
                allowed.add(account_id)
            else:
                allowed.discard(account_id)
            if not allowed:
                return jsonify({'error': 'The IPTV output needs at least one account to play '
                                         'from. To stop it altogether, turn the output off.'}), 400
            value = [] if allowed == set(accounts) else sorted(allowed)
            set_nested(file_cfg, 'integrations.output_feed.accounts', value)
            save_config(file_cfg)
        cut = 0 if allow else output_feed.stop_account(account_id)
        log.info('IPTV output: account %d (%s) %s%s', account_id, name,
                 'allowed' if allow else 'switched off',
                 f', {counted(cut, "play")} cut' if cut else '')
        return jsonify({'success': True, 'name': name, 'allow': allow, 'cut': cut})

    if 'held' in data:
        try:
            held = int(data['held'])
        except (TypeError, ValueError):
            return jsonify({'error': 'The number of connections must be a whole number'}), 400
        if held < 0:
            return jsonify({'error': 'The number of connections cannot be below zero'}), 400
        with config_write_lock:
            cfg, file_cfg = load_for_edit()
            seats = {str(a): n for a, n in
                     output_feed.held_seats_map(output_feed.feed_config(cfg)).items()}
            seats.pop(str(account_id), None)
            if held:
                seats[str(account_id)] = held
            problem = output_feed.held_seats_problem(seats, cfg)
            if problem:
                return jsonify({'error': problem}), 400
            set_nested(file_cfg, 'integrations.output_feed.held_seats', seats)
            save_config(file_cfg)
        return jsonify({'success': True, 'name': name, 'held': held})

    return jsonify({'error': 'Nothing to change'}), 400


# ── Logins (dev/changelog/1760, 1781) ────────────────────────────────────────────────────────

#: A username another save took between this one's check and its commit (the column is unique).
_TAKEN = 'That username was just taken by another IPTV output login. Pick another one.'
#: The longest name a login may carry: who it is for, shown only on this page.
LOGIN_NAME_MAX = 100


def _login_fields(data: dict, login_id=None) -> tuple:
    """(fields to write, error) from a create or edit body. Only the keys present are read,
    so an edit changes what it names and nothing else."""
    out = {}
    if 'name' in data:
        name = str(data.get('name') or '').strip()
        if not name:
            return None, 'Give the login a name, so you can tell who it is for.'
        if len(name) > LOGIN_NAME_MAX:
            return None, f'The name can be at most {LOGIN_NAME_MAX} characters.'
        out['name'] = name
    if 'username' in data:
        username = str(data.get('username') or '').strip()
        if not username:
            return None, 'A username is needed.'
        problem = output_feed.login_problem('username', username)
        if problem:
            return None, problem
        if output_feed.login_taken(username, except_login_id=login_id):
            return None, f'"{username}" is already in use by another IPTV output login. Pick another one.'
        out['username'] = username
    if 'password' in data:
        password = str(data.get('password') or '')
        if not password:
            return None, 'A password is needed.'
        problem = output_feed.login_problem('password', password)
        if problem:
            return None, problem
        out['password'] = password
    if 'max_streams' in data:
        problem = output_feed.max_streams_problem(data.get('max_streams'))
        if problem:
            return None, problem
        out['max_streams'] = int(data.get('max_streams'))
    for key in ('enabled', 'provider_direct', 'full_refusals'):
        if key in data:
            if not isinstance(data.get(key), bool):
                return None, 'The switch takes true or false.'
            out[key] = data[key]
    if 'lineup' in data or 'lineup_except' in data:
        # Both columns are written together, so a save in one mode clears the other
        # (dev/changelog/1787).
        ids, problem = output_feed.lineup_problem(data.get('lineup'))
        if problem:
            return None, problem
        left_out, problem = output_feed.lineup_problem(data.get('lineup_except'), leaving_out=True)
        if problem:
            return None, problem
        if ids is not None and left_out is not None:
            return None, 'A login gets either only the channels picked or all but those picked, not both.'
        out['lineup'] = None if ids is None else json.dumps(ids)
        out['lineup_except'] = None if left_out is None else json.dumps(left_out)
    if 'accounts' in data:
        existing = {a.id for a in Account.query.with_entities(Account.id)}
        ids, problem = output_feed.accounts_problem(data.get('accounts'), existing)
        if problem:
            return None, problem
        out['accounts'] = None if ids is None else json.dumps(ids)
    return out, ''


@iptv_output_bp.route('/api/iptv-output/logins', methods=['POST'])
def create_login():
    """A new login. A blank password is generated. Both of its home-only switches start off
    (dev/changelog/1781). The first login never turns the output on: a switch left on from before
    there was a login (a hand-edited config, the last login deleted) is turned off, so the output
    does not start serving the moment a login exists."""
    data = request.get_json(silent=True) or {}
    if not str(data.get('password') or ''):
        data['password'] = output_feed.generated_password()
    for key in ('name', 'username'):
        data.setdefault(key, '')
    data.setdefault('max_streams', 1)
    fields, error = _login_fields(data)
    if error:
        return jsonify({'error': error}), 400
    first = not output_feed.has_login()

    @retry_on_locked()
    def _create():
        row = OutputFeedLogin(**fields)
        db.session.add(row)
        db.session.commit()
        return row.id

    try:
        login_id = _create()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': _TAKEN}), 409
    log.info('IPTV output: login %s added', fields['username'])
    if first:
        with config_write_lock:
            cfg, file_cfg = load_for_edit()
            if output_feed.is_enabled(output_feed.feed_config(cfg)):
                set_nested(file_cfg, 'integrations.output_feed.enabled', False)
                save_config(file_cfg)
                log.info('IPTV output: turned off, so the first login does not start it serving')
    return jsonify({'success': True, 'id': login_id, 'first': first})


@iptv_output_bp.route('/api/iptv-output/logins/<int:login_id>', methods=['POST'])
def edit_login(login_id):
    """Change a login. Turning it off or changing its username or password ends the plays on
    it, after the commit: an IPTV player holding the old pair is not that login any more. A new
    channel list ends its plays of the channels the list leaves out, and new accounts its plays
    from outside them, after the commit too."""
    data = request.get_json(silent=True) or {}
    fields, error = _login_fields(data, login_id=login_id)
    if error:
        return jsonify({'error': error}), 400
    if not fields:
        return jsonify({'error': 'Nothing to change'}), 400

    @retry_on_locked()
    def _edit():
        row = db.session.get(OutputFeedLogin, login_id)
        if row is None:
            return None
        cut = ((fields.get('enabled') is False and row.enabled)
               or ('username' in fields and fields['username'] != row.username)
               or ('password' in fields and fields['password'] != row.password))
        before = (output_feed.lineup_of(row), output_feed.excluded_of(row))
        accounts_before = output_feed.accounts_of(row)
        for key, value in fields.items():
            setattr(row, key, value)
        db.session.commit()
        after = (output_feed.lineup_of(row), output_feed.excluded_of(row))
        accounts_after = output_feed.accounts_of(row)
        return (cut, (after if after != before else _UNCHANGED),
                (accounts_after if accounts_after != accounts_before else _UNCHANGED), row.username)

    try:
        done = _edit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': _TAKEN}), 409
    if done is None:
        return jsonify({'error': 'That login no longer exists'}), 404
    cut, lineup, accounts, username = done
    ended = output_feed.stop_login(login_id) if cut else 0
    if lineup is not _UNCHANGED:
        # After the commit: the plays its new channels leave out end by name (dev/changelog/1764).
        only, excluded = lineup
        ended += output_feed.set_login_lineup(login_id, only, excluded)
        # A league picked whole is in a list both as its pick and as its numbers
        # (output_feed.lineup_of(), dev/changelog/1842); only the numbers are channels.
        if only is not None:
            gets = counted(sum(1 for k in only if k > 0), 'channel')
        elif excluded:
            gets = f'every channel on the output except {counted(sum(1 for k in excluded if k > 0), "channel")}'
        else:
            gets = 'every channel on the output'
        log.info('IPTV output: login %s now gets %s', username, gets)
    if accounts is not _UNCHANGED:
        # After the commit: its plays take the new accounts, and those outside them end by name
        # (dev/changelog/1765).
        ended += output_feed.set_login_accounts(login_id, accounts)
        log.info('IPTV output: login %s now plays from %s', username,
                 "the IPTV output's accounts" if accounts is None
                 else f'its own {counted(len(accounts), "account")} ({", ".join(map(str, sorted(accounts)))})')
    log.info('IPTV output: login %d changed (%s)%s', login_id, ', '.join(sorted(fields)),
             f', {counted(ended, "play")} ended' if ended else '')
    return jsonify({'success': True, 'ended': ended})


#: What _edit() hands back for a lineup (the pair of lineup_of() and excluded_of()) or accounts
#: the save left as they were, since None means the output's list (the accounts).
_UNCHANGED = object()


@iptv_output_bp.route('/api/iptv-output/logins/<int:login_id>/channels')
def login_channels(login_id):
    """What the Choose channels dialog lists for one login: every row the output has, whether
    or not it is offered right now (a pick outlives a channel taken off for a while), with a
    picture-in-picture channel's swapped copy folded into its channel, and the login's picks
    (dev/changelog/1764). One catalog."""
    row = db.session.get(OutputFeedLogin, login_id)
    if row is None:
        return jsonify({'error': 'That login no longer exists'}), 404
    return jsonify({'success': True, 'name': row.name,
                    **output_feed_view.lineup_choices(load_config(), output_feed.lineup_of(row),
                                                      output_feed.accounts_of(row),
                                                      output_feed.excluded_of(row))})


@iptv_output_bp.route('/api/iptv-output/logins/<int:login_id>/accounts')
def login_accounts(login_id):
    """What the Choose accounts dialog lists for one login: every account, whether the output's
    own list has it, and the login's own picks, or none when it plays from the output's list
    (dev/changelog/1765)."""
    row = db.session.get(OutputFeedLogin, login_id)
    if row is None:
        return jsonify({'error': 'That login no longer exists'}), 404
    return jsonify({'success': True, 'name': row.name,
                    **output_feed_view.account_choices(load_config(), output_feed.accounts_of(row))})


@iptv_output_bp.route('/api/iptv-output/logins/<int:login_id>', methods=['DELETE'])
def delete_login(login_id):
    """Delete a login and end its plays. Its lines in Recent plays keep its username. Deleting
    the last one turns the output off, as adding the first one does: an output that is on with no
    login lets nobody in, and its page has no switch to turn it off (dev/changelog/1781). What
    it had of its own in the arrangement goes in the same commit (DESIGN-output-feed.md 16.6)."""
    from ..output_arrangement import forget_login

    @retry_on_locked()
    def _delete():
        row = db.session.get(OutputFeedLogin, login_id)
        if row is None:
            return None
        username = row.username
        forget_login(row.id)
        db.session.delete(row)
        db.session.commit()
        return username

    username = _delete()
    if username is None:
        return jsonify({'error': 'That login no longer exists'}), 404
    ended = output_feed.stop_login(login_id)
    output_feed.forget_login_state(login_id)
    log.info('IPTV output: login %s deleted%s', username,
             f', {counted(ended, "play")} ended' if ended else '')
    turned_off = False
    if not output_feed.has_login():
        with config_write_lock:
            cfg, file_cfg = load_for_edit()
            if output_feed.is_enabled(output_feed.feed_config(cfg)):
                set_nested(file_cfg, 'integrations.output_feed.enabled', False)
                save_config(file_cfg)
                turned_off = True
        if turned_off:
            log.info('IPTV output: turned off, since its last login was deleted')
    return jsonify({'success': True, 'ended': ended, 'last': not output_feed.has_login(),
                    'turned_off': turned_off})


@iptv_output_bp.route('/api/iptv-output/logins/<int:login_id>/password')
def reveal_login_password(login_id):
    """The password of one login, for the page's eye and Copy buttons: the page's source never
    holds it."""
    row = db.session.get(OutputFeedLogin, login_id)
    if row is None:
        return jsonify({'error': 'That login no longer exists'}), 404
    return jsonify({'success': True, 'password': row.password})
