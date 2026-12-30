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

from ..json_numbers import is_whole, whole_number
from .. import channel_avoids, db, output_feed, output_feed_view, pip_channels, play_moves, player_api, player_app, player_messages, player_settings, proxy_trust
from ..auth import lockout_key
from ..config import config_write_lock, load_config, load_for_edit, save_config, set_nested
from ..database import GUEST_MOVES, Account, OutputFeedLogin
from ..db_utils import retry_on_locked
from ..fmt_utils import counted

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
    login_id = request.args.get('login', type=whole_number)
    cfg = load_config()
    ctx = arrange_context(cfg, login_id)
    return render_template('iptv_output_arrange.html', **ctx,
                           **output_feed_view.head_context(cfg, ctx['sent_everyone']))


#: Where a category page keeps its Columns choice (static/js/column-picker.js): one for the
#: categories whose channels are arranged, one for the owner's own and one for those built on a
#: channel collection, whose columns differ.
CATEGORY_COLUMNS_PREF = 'iptv_output_category_columns'
DYNAMIC_COLUMNS_PREF = 'iptv_output_dynamic_columns'
OWN_COLUMNS_PREF = 'iptv_output_own_columns'


@iptv_output_bp.route('/iptv-output/arrange/<int:category_id>')
def arrange_category_page(category_id):
    """One category's channels, where each is turned on or off, previewed, renamed and moved
    (16.10, dev/changelog/1867); `?login=<id>` as on the list. A category that is gone is a 404."""
    from ..output_arrangement_view import category_context
    from .recordings import read_section_pref
    cfg = load_config()
    ctx = category_context(cfg, category_id, request.args.get('login', type=whole_number))
    if ctx is None:
        abort(404)
    pref = (DYNAMIC_COLUMNS_PREF if ctx['category']['dynamic'] else OWN_COLUMNS_PREF if ctx['own']
            else CATEGORY_COLUMNS_PREF)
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
    """A 409 for a change that is everyone's alone (deleting or hiding a category,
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
    """Set or clear the name an IPTV player is sent for a category, for everyone or one login.
    With `follows` true, a category built on a channel collection takes its collection's name
    again and follows a rename of it (DESIGN-collections.md D12); a name typed for everyone is
    its own from then on. Following is everyone's alone."""
    from ..output_arrangement import Refused, rename_category
    data = request.get_json(silent=True) or {}
    if data.get('follows') is True:
        from .. import dynamic_categories
        bad = _everyone_only(data)
        if bad:
            return bad
        return _arranged(dynamic_categories.set_name_follows, category_id,
                         what=f'category {category_id} takes its channel collection\'s name, ' + '"{name}"')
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


def _picked(data):
    """What a body puts in a category: its `channels`, `merged` and `collections`, each a list of
    ids and empty when absent. Anything else is a 400 the caller answers with."""
    picked = [data.get(key, []) for key in ('channels', 'merged', 'collections')]
    if any(not isinstance(ids, list) or not all(is_whole(i) for i in ids) for ids in picked):
        return None, (jsonify({'error': 'Send channels, merged and collections as lists of ids'}), 400)
    return picked, None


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


@iptv_output_bp.route('/api/iptv-output/arrange/categories')
def arrange_category_takers():
    """Every category things can be put in, by name, for Search's + Category
    (output_listings.takers()): the ones a POST to `<id>/add` takes."""
    from flask import url_for
    from .. import output_listings
    return jsonify({'success': True, 'categories': [
        {'id': cat_id, 'name': name, 'hidden': hidden,
         'url': url_for('iptv_output.arrange_category_page', category_id=cat_id)}
        for cat_id, name, hidden in output_listings.takers()]})


@iptv_output_bp.route('/api/iptv-output/arrange/categories', methods=['POST'])
def arrange_category_make():
    """New category (DESIGN-collections.md D23, D24): an empty one of the owner's own, by name and
    place, answered with its page (`url`). With any of arrange_category_add()'s three lists it is
    made with those in it, in one write (output_listings.make_with()). A channel
    collection becomes a category by itself on the collection's own page
    (routes/channel_collections.py)."""
    from flask import url_for
    from .. import output_listings
    from ..output_arrangement import Refused, make_category
    data = request.get_json(silent=True) or {}
    name, bad = _typed_name(data)
    if bad:
        return bad
    place, after, bad = _where(data)
    if bad:
        return bad
    picked, bad = _picked(data)
    if bad:
        return bad
    try:
        done = (output_listings.make_with(name, *picked, place, after) if any(picked)
                else make_category(name, place, after))
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    log.info('IPTV output: made the category "%s"', done['name'])
    return jsonify({'success': True, **done,
                    'url': url_for('iptv_output.arrange_category_page', category_id=done['id'])})


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/addable')
def arrange_category_addable(category_id):
    """What can be put in a category of the owner's own, by name (app/output_add_view.py): `q` the
    words, `kind` one of merged, collection and channel (all three when absent), `page` from 1."""
    from .. import output_add_view
    from ..output_arrangement import Refused
    kind = request.args.get('kind') or ''
    if kind and kind not in output_add_view.KINDS:
        return jsonify({'error': f'Say which kind: one of {", ".join(output_add_view.KINDS)}'}), 400
    page = request.args.get('page', 1, type=whole_number)
    if page is None or page < 1:
        return jsonify({'error': 'Say which page: page is a number from 1'}), 400
    try:
        done = output_add_view.addable(category_id, request.args.get('q', ''), kind, page)
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    return jsonify({'success': True, **done})


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/add', methods=['POST'])
def arrange_category_add(category_id):
    """Put any mix of `channels` (channel ids), `merged` (merged channel ids) and `collections` in a
    category of the owner's own (output_listings.add()). Nothing is moved from anywhere else.
    Everyone's alone."""
    from .. import output_listings
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    picked, bad = _picked(data)
    if bad:
        return bad
    return _arranged(output_listings.add, category_id, *picked,
                     what='{added} thing(s) added to the category "{category}"')


@iptv_output_bp.route('/api/iptv-output/arrange/entries/<int:entry_id>/take-out', methods=['POST'])
def arrange_entry_take_out(entry_id):
    """Take a channel, a merged channel or a channel collection back out of the category it was put
    in (output_listings.take_out()). `kept` in the answer: a collection there still brings the
    channel. Everyone's alone, and it cuts nobody: a play goes on until its player reloads."""
    from .. import output_listings
    bad = _everyone_only(request.get_json(silent=True) or {})
    if bad:
        return bad
    return _arranged(output_listings.take_out, entry_id,
                     what=f'took entry {entry_id} out of category ' + '{category_id}')


@iptv_output_bp.route('/api/iptv-output/arrange/listings/<int:listing_id>/on-output', methods=['POST'])
def arrange_listing_on_output(listing_id):
    """Turn a channel off for IPTV players in one category of the owner's own, or back on: `on`
    true or false. Anywhere else it is keeps its own switch (DESIGN-collections.md D24). Everyone's
    alone. Its plays are ended by name after the write, never inside it."""
    from .. import output_listings
    from ..output_arrangement import Refused
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    if not isinstance(data.get('on'), bool):
        return jsonify({'error': 'Say whether IPTV players get the channel: on is true or false'}), 400
    try:
        done = output_listings.set_off(listing_id, not data['on'])
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    cut = (output_feed.stop_feed_id(done['feed_id'], output_feed.REASON_TAKEN_OFF)
           if done['moved'] and not data['on'] else 0)
    if done['moved']:
        log.info('IPTV output: feed id %d is turned %s for players in category %d%s', done['feed_id'],
                 'on' if data['on'] else 'off', done['category_id'], f', {counted(cut, "play")} cut' if cut else '')
    return jsonify({'success': True, 'on': data['on'], 'moved': done['moved'], 'cut': cut})


@iptv_output_bp.route('/api/iptv-output/arrange/listings/<int:listing_id>/name', methods=['POST'])
def arrange_listing_name(listing_id):
    """Set or clear the name players are sent for a channel in one category of the owner's own
    (output_listings.rename()), for one a collection brings, which has no item to name. Everyone's
    alone."""
    from .. import output_listings
    data = request.get_json(silent=True) or {}
    name, bad = _typed_name(data)
    bad = bad or _everyone_only(data)
    if bad:
        return bad
    return _arranged(output_listings.rename, listing_id, name, what='{real} is sent as "{name}" in one category')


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
    the category it arrived in, or a category id. Deleting one built on a channel collection
    takes the collection off the output and keeps the collection and its health check
    (DESIGN-collections.md 6). Everyone's alone."""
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
    built on a channel collection has its own sort and no order by hand (17.3)."""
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


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/bar', methods=['POST'])
def arrange_category_bar(category_id):
    """Set the bar a channel must clear to be sent from a category built on a channel
    collection, or one a collection brings to a category of the owner's own (DESIGN-collections.md
    D25), and judge its channels against it now (DESIGN-output-feed.md 17.7): `alive` true or false, `min_score` 0
    to 100 or null, `min_height` 720, 1080, 2160 or null. Everyone's alone. A play is never cut
    by a channel leaving (17.6)."""
    from .. import dynamic_categories, output_listings
    from ..database import OUTPUT_CATEGORY_DYNAMIC, OutputCategory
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
    cat = db.session.get(OutputCategory, category_id)
    owner = dynamic_categories if cat is not None and cat.origin == OUTPUT_CATEGORY_DYNAMIC else output_listings
    return _arranged(owner.set_bar, category_id, data['alive'], data.get('min_score'),
                     data.get('min_height'), what='the category "{name}" has a new bar')


@iptv_output_bp.route('/api/iptv-output/arrange/members/<int:member_id>/on-output', methods=['POST'])
def arrange_member_on_output(member_id):
    """Turn one channel of a category built on a channel collection off for IPTV players, or
    back on (DESIGN-collections.md D20): `on` true or false. It stays in the collection and the
    collection's check still tests it. Everyone's alone. Its plays are ended by name after the
    write, never inside it, as taking a channel off the output does."""
    from .. import dynamic_categories
    from ..output_arrangement import Refused
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    if not isinstance(data.get('on'), bool):
        return jsonify({'error': 'Say whether IPTV players get the channel: on is true or false'}), 400
    try:
        done = dynamic_categories.set_output_off(member_id, not data['on'])
    except Refused as exc:
        return jsonify({'error': exc.message}), exc.status
    cut = 0
    if done['moved'] and not data['on']:
        cut = sum(output_feed.stop_feed_id(output_feed.feed_id_for_dynamic(member_id, group=group),
                                           output_feed.REASON_TAKEN_OFF) for group in (False, True))
    if done['moved']:
        log.info('IPTV output: member %d of channel collection %d is turned %s for players%s', member_id,
                 done['collection_id'], 'on' if data['on'] else 'off', f', {counted(cut, "play")} cut' if cut else '')
    return jsonify({'success': True, 'on': data['on'], 'moved': done['moved'], 'cut': cut})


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


@iptv_output_bp.route('/api/iptv-output/arrange/categories/<int:category_id>/channelbin-tv', methods=['POST'])
def arrange_category_tv(category_id):
    """What ChannelBin TV does with the category (output_arrangement.set_tv()): any of `hide` and
    `hours`, for its channels with nothing on, `sort`, by event start, `name_games`, a row after its
    game, and `one_row`, one for each game. Everyone's alone."""
    from ..output_arrangement import set_tv
    data = request.get_json(silent=True) or {}
    bad = _everyone_only(data)
    if bad:
        return bad
    hide, hours, sort = data.get('hide'), data.get('hours'), data.get('sort')
    name_games, one_row = data.get('name_games'), data.get('one_row')
    if all(x is None for x in (hide, hours, sort, name_games, one_row)):
        return jsonify({'error': 'Say whether to hide them, how many hours before an event, whether to sort them, '
                                 'or how to show their games'}), 400
    if any(x is not None and not isinstance(x, bool) for x in (name_games, one_row)):
        return jsonify({'error': 'Say whether to show their games so'}), 400
    if sort is not None and not isinstance(sort, bool):
        return jsonify({'error': 'Say whether to sort them'}), 400
    if hide is not None and not isinstance(hide, bool):
        return jsonify({'error': 'Say whether to hide them'}), 400
    if hours is not None and not is_whole(hours):
        return jsonify({'error': 'The hours before an event must be a whole number'}), 400
    return _arranged(set_tv, category_id, hide, hours, sort, name_games, one_row,
                     what='ChannelBin TV in "{name}": hides channels with nothing on: {hide}, {hours} h before an '
                          'event; sorts by event start: {sort}; names rows after games: {name_games}; one row per '
                          'game: {one_row}')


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
        return jsonify({'error': 'Its category\'s channels come from a channel collection. Turn it off on '
                                 'the category\'s page instead'}), 400
    if kind in output_feed.LISTED_KINDS:
        return jsonify({'error': 'This place of it is in a category you made, and has its own switch on the '
                                 'category\'s page'}), 400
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
    return jsonify({'success': True, 'count': len(rows),
                    'html': str(draw(output_feed_view.connection_groups(rows)))})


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


def _answered(reply):
    """A play_moves reply as this page's JSON: the success envelope around what it found."""
    body, status = reply
    if 'error' in body:
        return jsonify(body), status
    return jsonify({'success': True, **body}), status


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/move-options')
def move_play_options(session_id):
    """What the stop-using dialog needs to move a play (static/js/avoid-channel.js,
    dev/changelog/1889): play_moves.options(), which a paired TV's Move panel asks too."""
    session = output_feed.get_session(session_id)
    body, status = play_moves.options(session)
    if status == 200:
        body['others'] = play_moves.others_along(session)
        body['recording'] = output_feed.ride_of(session) is not None
    return _answered((body, status))


@iptv_output_bp.route('/api/iptv-output/plays/<session_id>/move', methods=['POST'])
def move_play(session_id):
    """Watching now's "Problem with this channel?", on the dashboard and this page: play_moves.move(),
    which a paired TV's Move panel asks too, so the page and the TV cannot answer differently."""
    from .. import channel_avoids
    return _answered(play_moves.move(output_feed.get_session(session_id), request.get_json(silent=True) or {},
                                     'Watching now', channel_avoids.SOURCE_MOVE, name_others=True))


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
    from .. import channel_avoids, channel_likeness
    from ..database import Channel, SportsEvent
    channel_id = request.args.get('channel_id', type=whole_number)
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
    game = channel_avoids.game_context(event) if event is not None else None
    return jsonify({'success': True, 'game': game,
                    'game_note': note, 'streams': streams,
                    'play_account': {'id': channel.account_id, 'name': account.name if account else ''},
                    'keeps': channel_avoids.keep_options(channel_avoids.MODE_PAST, game),
                    'like_offered': channel_likeness.offered(event.id if event is not None else None, [channel_id]),
                    'reasons': channel_avoids.reason_options(event is not None)})


@iptv_output_bp.route('/api/iptv-output/history/<int:play_id>/stop', methods=['POST'])
def past_play_stop(play_id):
    """Keep a channel a finished play was on off what the stop-using dialog says (dev/changelog/
    2018): `channel_id`, `keep` (any of channel_avoids.KEEPS but Just this play: nothing is
    playing), `reach`, `reason`, `note` and `like`. Nothing moves; the answer is kept in one unit."""
    from .. import channel_avoids
    data = request.get_json(silent=True) or {}
    channel_id = play_moves.requested_channel(data, None)
    _play, leg, failed = _past_play(play_id, channel_id)
    if failed:
        return failed
    kept, failed = play_moves.keep_answer(data.get('keep'), channel_id, data, channel_avoids.SOURCE_HISTORY,
                                          leg.event_id if leg is not None else None,
                                          'a past play on IPTV Output')
    if failed:
        return jsonify(failed[0]), failed[1]
    log.info('IPTV output: channel %d kept off from past play %d (%s, %s, %s)', channel_id, play_id,
             data.get('keep'), data.get('reach'), data.get('reason'))
    return jsonify({'success': True, 'kept': kept.outcome, 'message': play_moves.kept_said(kept)})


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
            held = whole_number(data['held'])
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


#: A year: past any wait someone means, and well inside what the column holds.
ASK_AFTER_MAX_MINUTES = 366 * 24 * 60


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
    for key in ('enabled', 'provider_direct', 'full_refusals', 'can_record', 'can_watch_recordings', 'can_rewind'):
        if key in data:
            if not isinstance(data.get(key), bool):
                return None, 'The switch takes true or false.'
            out[key] = data[key]
    if 'is_guest' in data:
        if not isinstance(data.get('is_guest'), bool):
            return None, 'The switch takes true or false.'
        out['is_guest'] = data['is_guest']
    if 'ask_after_minutes' in data:
        minutes = data.get('ask_after_minutes')
        if not is_whole(minutes) or not 0 <= minutes <= ASK_AFTER_MAX_MINUTES:
            return None, 'Enter how many hours before a TV asks "Are you still watching?", or 0 for never.'
        out['ask_after_minutes'] = minutes
    for key, allowed in (('guest_move', GUEST_MOVES), ('guest_move_keep', channel_avoids.KEEPS)):
        if key in data:
            if data.get(key) not in allowed:
                return None, 'That is not something a guest\'s TVs can be set to.'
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
    (dev/changelog/1781), and it is a guest's unless the body says otherwise or it is the first
    one, which is the owner's (dev/changelog/2322). The first login never turns the output on: a switch left on from before
    there was a login (a hand-edited config, the last login deleted) is turned off, so the output
    does not start serving the moment a login exists."""
    data = request.get_json(silent=True) or {}
    if not str(data.get('password') or ''):
        data['password'] = output_feed.generated_password()
    for key in ('name', 'username'):
        data.setdefault(key, '')
    data.setdefault('max_streams', 1)
    first = not output_feed.has_login()
    data.setdefault('is_guest', not first)
    fields, error = _login_fields(data)
    if error:
        return jsonify({'error': error}), 400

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


def _tv_rights(row) -> tuple:
    """What a TV on this login may do, as its event stream and `hello` told it."""
    return (row.is_guest, row.guest_move, row.guest_move_keep,
            bool(row.can_record), bool(row.can_watch_recordings))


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
        rights_before = _tv_rights(row)
        for key, value in fields.items():
            setattr(row, key, value)
        db.session.commit()
        after = (output_feed.lineup_of(row), output_feed.excluded_of(row))
        accounts_after = output_feed.accounts_of(row)
        return (cut, (after if after != before else _UNCHANGED),
                (accounts_after if accounts_after != accounts_before else _UNCHANGED), row.username,
                _tv_rights(row) != rights_before)

    try:
        done = _edit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': _TAKEN}), 409
    if done is None:
        return jsonify({'error': 'That login no longer exists'}), 404
    cut, lineup, accounts, username, rights = done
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
    if rights:
        player_api.rights_changed(login_id)
    if 'ask_after_minutes' in fields:
        output_feed.set_login_ask_after(login_id, fields['ask_after_minutes'])
    if 'can_rewind' in fields:
        output_feed.rewind_refresh()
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
    it had of its own in the arrangement goes in the same commit (DESIGN-output-feed.md 16.6),
    and so do the TVs paired on it (player_api.forget_login())."""
    from ..output_arrangement import forget_login

    @retry_on_locked()
    def _delete():
        row = db.session.get(OutputFeedLogin, login_id)
        if row is None:
            return None
        username = row.username
        forget_login(row.id)
        tvs = player_api.forget_login(row.id)
        db.session.delete(row)
        db.session.commit()
        return username, tvs

    done = _delete()
    if done is None:
        return jsonify({'error': 'That login no longer exists'}), 404
    username, tvs = done
    ended = output_feed.stop_login(login_id)
    output_feed.forget_login_state(login_id)
    player_api.login_forgotten(tvs)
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


# ---- TVs paired through the player API (app/player_api.py, dev/changelog/2292) ----------------

_TV_GONE = 'That TV is no longer paired'


@iptv_output_bp.route('/api/iptv-output/tvs', methods=['POST'])
def pair_tv():
    """Add a TV: the code it is showing, a name for it and the login it belongs to. The TV is
    handed its token the next time it asks, a few seconds later."""
    data = request.get_json(silent=True) or {}
    if not player_api.switched_on(load_config()):
        return jsonify({'error': 'Turn on "Let ChannelBin TV apps connect" first.'}), 409
    login_id = data.get('login_id')
    if not is_whole(login_id):
        return jsonify({'error': 'Pick the login the TV belongs to.'}), 400
    settings_from = data.get('settings_from')
    if settings_from is not None and not is_whole(settings_from):
        return jsonify({'error': 'Pick the TV to copy settings from.'}), 400
    try:
        made = player_api.claim(data.get('code'), data.get('name'), login_id, settings_from)
    except player_api.PairRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    return jsonify({'success': True, **made})


@iptv_output_bp.route('/api/iptv-output/tvs/<int:device_id>', methods=['POST'])
def rename_tv(device_id):
    data = request.get_json(silent=True) or {}
    try:
        name = player_api.rename(device_id, data.get('name'))
    except player_api.PairRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    if name is None:
        return jsonify({'error': _TV_GONE}), 404
    return jsonify({'success': True, 'name': name})


@iptv_output_bp.route('/api/iptv-output/tvs/<int:device_id>/settings', methods=['GET', 'POST'])
def tv_settings(device_id):
    """What a TV is set to show: every setting its app has, or a change of some (`values`), which
    an open TV shows within seconds (app/player_settings.py)."""
    try:
        if request.method == 'GET':
            found = player_settings.for_page(device_id)
        else:
            name = player_settings.save_from_page(device_id, (request.get_json(silent=True) or {}).get('values'))
            found = None if name is None else {'name': name, 'on_now': device_id in player_api.tvs_on_now()}
    except player_settings.SettingsRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    if found is None:
        return jsonify({'error': _TV_GONE}), 404
    if request.method == 'POST':
        player_api.settings_changed(device_id)
    return jsonify({'success': True, **found})


@iptv_output_bp.route('/api/iptv-output/tvs/<int:device_id>', methods=['DELETE'])
def remove_tv(device_id):
    """Remove a TV: its token stops working, its plays end and its event stream closes."""
    done = player_api.remove(device_id)
    if done is None:
        return jsonify({'error': _TV_GONE}), 404
    name, ended = done
    return jsonify({'success': True, 'name': name, 'ended': ended})


@iptv_output_bp.route('/api/iptv-output/messages')
def messages_sent():
    """Every message sent to a ChannelBin TV, newest first, and which TVs have read each."""
    return jsonify({'success': True, 'messages': output_feed_view.messages_view()})


@iptv_output_bp.route('/api/iptv-output/messages', methods=['POST'])
def send_message():
    """Send a message to the TVs of some logins (`login_ids`), or of every login (null). `keep` is
    how long it waits for a TV that has not read it (player_messages.KEEPS)."""
    data = request.get_json(silent=True) or {}
    if not player_api.is_enabled(load_config()):
        return jsonify({'error': 'Turn the IPTV output and "Let ChannelBin TV apps connect" on first.'}), 409
    login_ids = data.get('login_ids')
    if login_ids is not None and not (isinstance(login_ids, list) and all(is_whole(i) for i in login_ids)):
        return jsonify({'error': 'Pick the logins to send it to.'}), 400
    try:
        sent = player_messages.send(data.get('text'), login_ids, data.get('keep'), player_api.tvs_on_now())
    except player_messages.MessageRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    player_api.messages_changed(sent['device_ids'])
    return jsonify({'success': True, 'id': sent['id'], 'tvs': len(sent['device_ids']),
                    'too_old': sent['too_old']})


@iptv_output_bp.route('/api/iptv-output/messages/<int:message_id>', methods=['DELETE'])
def delete_message(message_id):
    """Delete a message. A TV still showing it takes it down."""
    waiting = player_messages.delete(message_id)
    if waiting is None:
        return jsonify({'error': 'That message is already deleted.'}), 404
    player_api.messages_changed(waiting)
    return jsonify({'success': True, 'taken_off': len(waiting)})


@iptv_output_bp.route('/api/iptv-output/tv-app', methods=['POST'])
def upload_tv_app():
    """Keep a new build of the ChannelBin TV app for paired TVs to update to. Multipart, the APK
    in a field named `app`. The only route with a request cap above the app-wide one
    (app/__init__.py::_larger_upload_cap)."""
    upload = request.files.get('app')
    if upload is None or not upload.filename:
        return jsonify({'error': 'Choose the ChannelBin TV app to upload, a file ending in .apk.'}), 400
    data = upload.stream.read(player_app.MAX_BYTES + 1)
    if len(data) > player_app.MAX_BYTES:
        return jsonify({'error': f'The app is larger than {player_app.MAX_BYTES // (1024 * 1024)} MB.'}), 413
    try:
        build = player_app.store(data)
    except player_app.NotTheApp as exc:
        return jsonify({'error': str(exc)}), 400
    except OSError as exc:
        log.warning('Could not save the ChannelBin TV app under %s: %s', player_app.app_dir(), exc)
        return jsonify({'error': f'Could not save the app to {player_app.app_dir()}: '
                                 f'{exc.strerror or exc}'}), 500
    return jsonify({'success': True, 'version': build.version, 'version_code': build.version_code,
                    'sha256': build.sha256})


@iptv_output_bp.route('/api/iptv-output/tv-app', methods=['DELETE'])
def remove_tv_app():
    try:
        removed = player_app.discard()
    except OSError as exc:
        log.warning('Could not remove %s: %s', player_app.app_path(), exc)
        return jsonify({'error': f'Could not remove the app: {exc.strerror or exc}'}), 500
    if not removed:
        return jsonify({'error': 'There is no app to remove.'}), 404
    return jsonify({'success': True})
