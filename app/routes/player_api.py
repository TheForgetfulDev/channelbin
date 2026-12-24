"""The player API's endpoints: what a ChannelBin TV app asks ChannelBin for, under
`/api/player/v1/` (app/player_api.py, dev/docs/DESIGN-own-player.md, dev/changelog/2292).

Registered always and gated per request: while `integrations.player_api.enabled` or the IPTV
output is off every route answers 404, so turning it on needs no restart and nothing shows it
is there while it is off. With it on, three routes are open, the ones a TV needs before it has
a token (`hello` and the two pairing calls); every other route needs the TV's token as a bearer
header, and "no token", "wrong token", "its login is off" and "locked out" all answer the same
401. A wrong token counts toward the IPTV output's own lockout (output_feed.login_failures).
app/auth.py::SELF_GATED_BLUEPRINTS names this blueprint, so the web UI's password gate does not
also ask a TV for a browser login, and it is exempt from the CSRF check for the MCP route's
reason: its only credential is a header another site's page cannot attach, and it never reads
the session cookie. It is not a service of the public port (app/public_listener.py), so it
answers on the home network only.

The gate is gate() below, installed app-wide in app/__init__.py ahead of the JSON body check,
so a request with no token is refused for that and for nothing else.
"""
import logging
import re

from flask import Blueprint, Response, current_app, g, jsonify, request, send_file

from .. import channel_avoids, db, output_feed, play_moves, player_api, player_app, proxy_trust
from ..config import load_config
from ..version import __version__
from .output_feed import wrong_login, logo_response, sports_logo_response

log = logging.getLogger(__name__)

player_api_bp = Blueprint('player_api', __name__, url_prefix=player_api.ROUTE_PREFIX)

#: What a TV may ask before it has a token.
_OPEN = frozenset({'player_api.hello', 'player_api.pair_start', 'player_api.pair_poll'})
#: The one route whose POST can change what the output's kept answers were built from (a kept
#: "stop using this channel" answer): routes/output_feed.py::_forget_kept_answers skips the rest.
WRITES_ANSWERS = frozenset({'player_api.play_move'})

AUTH_FAILED = 'Invalid or missing device token'
_PLAY_ID = re.compile(r'[A-Za-z0-9_-]{1,%d}' % player_api.PLAY_ID_MAX)


def _bearer_token() -> str:
    kind, _, token = (request.headers.get('Authorization') or '').partition(' ')
    return token.strip() if kind.lower() == 'bearer' else ''


def _refused():
    resp = jsonify({'error': AUTH_FAILED})
    resp.status_code = 401
    resp.headers['WWW-Authenticate'] = 'Bearer realm="ChannelBin"'
    return resp


#: What the lockout's log line names in place of a username: a TV has none.
_TOKEN_USER = "a TV's device token"


def gate():
    """Deny by default for every route on this blueprint, present or added later. Does nothing
    for any other blueprint's request."""
    if request.blueprint != player_api_bp.name:
        return None
    cfg = load_config()
    if not player_api.is_enabled(cfg):
        return jsonify({'error': 'Not found'}), 404
    address = request.remote_addr or 'unknown'
    locked = output_feed.login_failures.check_lockout(address) is not None
    g.cfg = cfg
    g.player_token = _bearer_token()
    # A locked-out address is refused before its token is looked at, so a right one is refused
    # too until the lockout ends.
    g.device = None if locked else player_api.device_for(cfg, g.player_token)
    if request.endpoint in _OPEN:
        # Even to a locked-out address: a TV that was removed and kept asking with its old
        # token locks its address out, and pairing again is the way back. Pairing needs a
        # person's yes on the page, so nothing is guessed through it.
        return None
    if g.device is None:
        # Counted on the IPTV output's own tracker, with its lockout and alarm lines; an
        # address already locked out counts for nothing more there.
        wrong_login(address, _TOKEN_USER)
        return _refused()
    player_api.note_seen(g.device.id, address, request.headers.get('X-App-Version') or '')
    return None


def _device_view(device) -> dict:
    return {'id': device.id, 'name': device.name}


@player_api_bp.route('/hello')
def hello():
    """What this server is and can do, for a TV on its pairing screen checking the address a
    person typed, and for an app newer than its server. ChannelBin's own version is told only to
    a paired TV."""
    out = {'name': 'ChannelBin', 'api': player_api.API_VERSION,
           'capabilities': list(player_api.CAPABILITIES), 'paired': g.device is not None}
    if g.device is not None:
        out['version'] = __version__
        out['device'] = _device_view(g.device)
    return jsonify(out)


@player_api_bp.route('/pair', methods=['POST'])
def pair_start():
    data = request.get_json(silent=True) or {}
    return jsonify(player_api.start_pairing(request.remote_addr or '',
                                            data.get('app_version') or request.headers.get('X-App-Version') or ''))


@player_api_bp.route('/pair/poll', methods=['POST'])
def pair_poll():
    data = request.get_json(silent=True) or {}
    status, found = player_api.poll_pairing(data.get('code'), data.get('poll'))
    if status == player_api.PAIR_GONE:
        return jsonify({'error': 'That code is no longer waiting. Ask for a new one.',
                        'status': status}), 404
    if status == player_api.PAIR_WAITING:
        return jsonify({'status': status})
    if status == player_api.PAIR_DONE:
        return jsonify({'status': status, **found})
    raise ValueError(f'Unknown pairing status "{status}"')


_NO_APP = 'ChannelBin has no version of the app to update to.'


@player_api_bp.route('/app')
def app_newest():
    """The ChannelBin TV build held here (app/player_app.py), for the app to compare with itself."""
    build = player_app.current()
    if build is None:
        return jsonify({'error': _NO_APP}), 404
    return jsonify({'version': build.version, 'version_code': build.version_code,
                    'sha256': build.sha256, 'size': build.size})


@player_api_bp.route('/app/download')
def app_download():
    if player_app.current() is None:
        return jsonify({'error': _NO_APP}), 404
    try:
        return send_file(player_app.app_path(), mimetype=player_app.MIMETYPE)
    except FileNotFoundError:
        return jsonify({'error': _NO_APP}), 404   # removed between the two lines


@player_api_bp.route('/catalog')
def catalog():
    """The login's categories and channels, and what is on each now and next. `have` is the
    version the TV holds: when it is still the version, the list itself is left out and only
    `on` is sent."""
    login = g.device.login
    output_feed.note_list_fetch(login)
    built = player_api.catalog_answer(g.cfg, login)
    out = {'version': built['version'], 'changed': request.args.get('have') != built['version'],
           'guide_version': player_api.guide_version(), 'on': player_api.on_now(g.cfg, login)}
    if out['changed']:
        out['categories'] = built['categories']
    return jsonify(out)


@player_api_bp.route('/guide')
def guide():
    """Programs for the channels and hours a TV is about to draw: `feeds` (feed ids, commas
    between), `from` and `to` (UTC)."""
    try:
        feed_ids = [int(x) for x in (request.args.get('feeds') or '').split(',') if x.strip()]
    except ValueError:
        return jsonify({'error': '"feeds" must be feed ids with commas between them.'}), 400
    if not feed_ids or len(feed_ids) > player_api.GUIDE_MAX_FEEDS:
        return jsonify({'error': f'Ask for 1 to {player_api.GUIDE_MAX_FEEDS} channels at a time.'}), 400
    start, end = player_api.parse_utc(request.args.get('from')), player_api.parse_utc(request.args.get('to'))
    if start is None or end is None or end <= start:
        return jsonify({'error': '"from" and "to" must be UTC times like 2026-12-24T13:00:00Z, '
                                 'with "to" after "from".'}), 400
    return jsonify(player_api.guide_answer(g.cfg, g.device.login, feed_ids, start, end))


@player_api_bp.route('/logo/<int:channel_id>')
def logo(channel_id):
    return logo_response(g.device.login, g.cfg, channel_id)


@player_api_bp.route('/logo/sports/<name>')
def sports_logo(name):
    return sports_logo_response(g.cfg, name)


@player_api_bp.route('/stream/<int:feed_id>.ts')
def stream(feed_id):
    """Play one feed id: the relay's own never-ending MPEG-TS, started through the same
    output_feed.start_session() an IPTV player's play starts through, in every mode. `play` is
    the id the TV made up for this play (a UUID), which every later request about it names."""
    device, login = g.device, g.device.login
    play_id = request.args.get('play') or request.headers.get('X-Play-Id') or ''
    if not _PLAY_ID.fullmatch(play_id):
        return jsonify({'error': 'Send a play id of your own as "play": letters, digits, "-" and '
                                 f'"_", up to {player_api.PLAY_ID_MAX}.'}), 400
    feed_id = output_feed.successor_feed_id(feed_id)
    if request.method == 'HEAD':
        status = output_feed.head_status(feed_id, g.cfg, login)
        if status != 200:
            return jsonify({'error': output_feed.SHORT_REFUSALS[status]}), status
        return Response(b'', mimetype='video/mp2t', headers={'Cache-Control': 'no-cache'})
    if output_feed.device_plays(device.id, play_id):
        return jsonify({'error': output_feed.PLAY_ID_REUSED}), 409
    client = request.remote_addr or ''
    player = client if proxy_trust.is_trusted(request) else ''
    try:
        session = output_feed.start_session(
            feed_id, client, g.cfg, player=player, login=login,
            device=output_feed.PlayDevice(device.id, device.name, play_id))
    except output_feed.FeedRefused as exc:
        return jsonify({'error': exc.message if login.full_refusals else exc.short_message,
                        'play': play_id}), exc.status
    # The play was listed before it carried its TV, so a TV removed, a login turned off or the
    # API switched off while it was starting did not end it (player_api.remove(), turned_off()).
    db.session.rollback()
    if player_api.device_for(load_config(), g.player_token) is None:
        output_feed.stop_session(session.id, output_feed.REASON_STOPPED,
                                 'Its TV was removed or turned away while the play was starting.')
        return _refused()
    # The body runs after this request has ended, outside any request or app context, as an
    # IPTV player's does: everything it needs is on the session.
    return Response(output_feed.stream(session), mimetype='video/mp2t',
                    headers={'Cache-Control': 'no-cache'}, direct_passthrough=True)


@player_api_bp.route('/events')
def events():
    """The TV's event stream, held open while its app runs (player_api.events())."""
    return Response(player_api.events(current_app._get_current_object(), g.device, g.player_token),
                    mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


def _play(play_id: str):
    """The device's own play it calls `play_id`, or None: a TV reads and moves only its own."""
    found = output_feed.device_plays(g.device.id, play_id)
    return found[-1] if found else None


_NO_PLAY = 'No such play on this TV.'


@player_api_bp.route('/plays/<play_id>')
def play_state(play_id):
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    return jsonify(player_api.play_view(session, g.device.login.full_refusals))


@player_api_bp.route('/plays/<play_id>/readings', methods=['POST'])
def play_readings(play_id):
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    if not session.live:
        return jsonify({'error': 'That play has already ended.'}), 409
    reading, problem = player_api.clean_reading(request.get_json(silent=True) or {})
    if reading is None:
        return jsonify({'error': problem}), 400
    output_feed.note_player_reading(session, reading)
    return jsonify({'kept': sorted(reading)})


@player_api_bp.route('/plays/<play_id>/move-options')
def play_move_options(play_id):
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    body, status = play_moves.options(session)
    if status == 200 and not g.device.login.full_refusals:
        # Which account a play is on and where its copies are is the owner's to see, as a
        # refusal's whole sentence is. The channel's id names neither, and move needs it.
        body = {key: body[key] for key in ('game', 'reasons', 'keeps', 'keep_default', 'channel_id', 'channel')}
    return jsonify(body), status


@player_api_bp.route('/plays/<play_id>/move', methods=['POST'])
def play_move(play_id):
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    body, status = play_moves.move(session, request.get_json(silent=True) or {},
                                   f'the TV "{g.device.name}"', channel_avoids.SOURCE_TV,
                                   whole=g.device.login.full_refusals)
    return jsonify(body), status


@player_api_bp.route('/plays/<play_id>/stopped', methods=['POST'])
def play_stopped(play_id):
    """The viewer left the play, and why. It ends as a play whose player hung up does, with the
    TV's reason in its line of Recent plays."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    why = (request.get_json(silent=True) or {}).get('why')
    said = player_api.STOPPED_WHY.get(why, player_api.STOPPED_OTHER) if isinstance(why, str) \
        else player_api.STOPPED_OTHER
    output_feed.stop_session(session.id, output_feed.REASON_CLIENT_GONE, detail=said)
    # The play as it stands: one that had already ended keeps the reason it ended for.
    return jsonify(player_api.play_view(session, g.device.login.full_refusals))
