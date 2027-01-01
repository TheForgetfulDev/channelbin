"""The player API's endpoints: what a ChannelBin TV app asks ChannelBin for, under
`/api/player/v1/` (app/player_api.py, dev/docs/DESIGN-own-player.md, dev/changelog/2292).

Registered always and gated per request: while `integrations.player_api.enabled` or the IPTV
output is off every route answers 404, so turning it on needs no restart and nothing shows it
is there while it is off. With it on, three routes are open, the ones a TV needs before it has
a token (`hello` and the two pairing calls); every other route needs the TV's token as a bearer
header, and "no token", "wrong token" and "its login is off" all answer the same 401. A wrong
token counts toward the IPTV output's own lockout (output_feed.login_failures), and a
locked-out address answers 429, apart from the 401: the app reads a 401 as "this TV was
removed" and forgets its token, and a lockout is caused by whoever shares the TV's address (a
neighbour behind one carrier address, an IPTV player in the house with an old password), so
it must never un-pair a TV. Telling the two apart gives a guesser nothing: a token is 256
random bits (dev/changelog/2307).
app/auth.py::SELF_GATED_BLUEPRINTS names this blueprint, so the web UI's password gate does not
also ask a TV for a browser login, and it is exempt from the CSRF check for the MCP route's
reason: its only credential is a header another site's page cannot attach, and it never reads
the session cookie.

It is a service of the public port (app/public_listener.py, `integrations.player_api.public`,
dev/changelog/2307), off until switched on, for a TV in another house. A request that came in
there is held to more than one at home is:

* **https only.** A device token is all a TV has, and a pairing hands one out, so nothing of
  this API answers on the public port unless a reverse proxy ChannelBin believes says the
  request reached it over https. Everything else, `hello` included, is a 403 that says so.
* **Never the reason written for the owner.** `full_refusals` counts at home only, as it does
  for an IPTV player (routes/output_feed.py): a refused play, an ended play's detail, a
  refused move and which account a play is on are the owner's to read.
* **A wrong token counts on the open routes too**, so `hello` cannot be asked about tokens
  without end.
* **Its pairing codes wait apart from the home network's** (player_api.start_pairing()), and
  it is handed no page to scan: the page that takes a code is not on that port.

The gate is gate() below, installed app-wide in app/__init__.py ahead of the JSON body check,
so a request with no token is refused for that and for nothing else.
"""
import logging
import re

from flask import Blueprint, Response, current_app, g, jsonify, request, send_file

from ..json_numbers import whole_number
from .. import channel_avoids, db, output_feed, play_moves, player_api, player_app, player_facts
from .. import player_games, player_messages, player_recordings, player_settings, playback, preview
from .. import proxy_trust
from .. import public_listener
from ..config import load_config
from ..version import INSTANCE_ID, __version__
from .output_feed import wrong_login, logo_response, sports_logo_response

log = logging.getLogger(__name__)

player_api_bp = Blueprint('player_api', __name__, url_prefix=player_api.ROUTE_PREFIX)

#: What a TV may ask before it has a token.
_OPEN = frozenset({'player_api.hello', 'player_api.pair_start', 'player_api.pair_poll'})
#: The one route whose POST can change what the output's kept answers were built from (a kept
#: "stop using this channel" answer): routes/output_feed.py::_forget_kept_answers skips the rest.
WRITES_ANSWERS = frozenset({'player_api.play_move'})

AUTH_FAILED = 'Invalid or missing device token'
LOCKED_OUT = ('Too many wrong logins or tokens came from this address, so ChannelBin is refusing '
              'it for a while. This TV is still paired: try again later.')
#: What a TV is told on the public port when its request did not come over https, as far as
#: ChannelBin can tell. Shown on the TV's address screen as it stands.
NEEDS_HTTPS = ('From outside the home network, ChannelBin TV needs an address that starts with '
               'https. If this one already does, whoever runs this ChannelBin has to turn on '
               '"The public port is behind a reverse proxy" in its Settings.')
LOGIN_CHANGED = 'This TV\'s login was changed as the play was starting. Try again.'
#: The plain-http refusal is logged at most this often: a scanner must not fill the log.
_PLAIN_LOG_SECONDS = 600.0
_plain_logged = {'at': None}
#: `commercials` on a stream request, as the relay names it.
_COMMERCIALS = {'1': output_feed.COMMERCIALS_TOLD, 'everything': output_feed.COMMERCIALS_EVERYTHING}
_PLAY_ID = re.compile(r'[A-Za-z0-9_-]{1,%d}' % player_api.PLAY_ID_MAX)


# duplicated from app/routes/ai_mcp.py::_bearer_token - the two blueprints with a credential
# in a header share no module, and neither answers for the other's credential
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
    # Before anything reads the body, the open routes' included.
    request.max_content_length = player_api.MAX_BODY_BYTES
    address = request.remote_addr or 'unknown'
    public = public_listener.is_public(request)
    if public and not request.is_secure:
        _note_plain_http(address)
        return jsonify({'error': NEEDS_HTTPS}), 403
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
        if public and g.player_token and g.device is None and not locked:
            # From outside, a token sent to an open route is counted like any other: `hello`
            # says whether one is paired, and would otherwise say so without end.
            wrong_login(address, _TOKEN_USER)
        return None
    if locked:
        resp = jsonify({'error': LOCKED_OUT})
        resp.status_code = 429
        return resp
    if g.device is None:
        # Counted on the IPTV output's own tracker, with its lockout and alarm lines.
        wrong_login(address, _TOKEN_USER)
        return _refused()
    # The owner's own words (a refusal's whole sentence, an end's detail, which account a play
    # is on) go to a login told whole reasons, and never out through the public port.
    g.player_whole = bool(g.device.login.full_refusals) and not public
    player_api.note_seen(g.device.id, address, request.headers.get('X-App-Version') or '')
    return None


def _note_plain_http(address: str) -> None:
    import time
    now = time.monotonic()
    last = _plain_logged['at']
    if last is not None and now - last < _PLAIN_LOG_SECONDS:
        return
    _plain_logged['at'] = now
    trusted = proxy_trust.is_trusted(request)
    log.warning('Player API: refused a request on the public port from %s because it did not '
                'come over https. %s ChannelBin TV is answered there over https only, so a '
                'TV\'s token never crosses the internet in the clear. (Said at most every %d '
                'minutes.)', address,
                'Its reverse proxy was believed and said plain http: give the TV the https '
                'address.' if trusted else
                'No reverse proxy was believed for it, so ChannelBin cannot tell: turn on "The '
                'public port is behind a reverse proxy", list the proxy under "Reverse proxy '
                'addresses" if that list holds anything, and restart.',
                _PLAIN_LOG_SECONDS // 60)


def _device_view(device) -> dict:
    return {'id': device.id, 'name': device.name}


@player_api_bp.route('/hello', methods=['GET', 'POST'])
def hello():
    """What this server is and can do, for a TV on its pairing screen checking the address a
    person typed, and for an app newer than its server. ChannelBin's own version is told only to
    a paired TV, and so is what its login lets it do with recordings (`may`). A paired TV may
    POST what it can decode (`decoders`), which is kept on its row: what a recording is judged
    against when the TV asks to play one."""
    out = {'name': 'ChannelBin', 'api': player_api.API_VERSION,
           'capabilities': list(player_api.CAPABILITIES), 'paired': g.device is not None}
    if g.device is not None:
        out['version'] = __version__
        # Another one after a restart: how a TV tells ChannelBin being back from it not having gone yet.
        out['instance'] = INSTANCE_ID
        out['device'] = _device_view(g.device)
        out['may'] = player_recordings.capabilities_of(g.device.login)
        if request.method == 'POST':
            said = _body().get('decoders')
            if said is not None:
                decoders, problem = player_recordings.clean_decoders(said)
                if decoders is None:
                    return jsonify({'error': problem}), 400
                player_api.note_decoders(g.device.id, decoders)
                out['decoders'] = decoders
    return jsonify(out)


@player_api_bp.route('/pair', methods=['POST'])
def pair_start():
    data = request.get_json(silent=True) or {}
    return jsonify(player_api.start_pairing(
        request.remote_addr or '', data.get('app_version') or request.headers.get('X-App-Version') or '',
        outside=public_listener.is_public(request)))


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
    version the TV holds: when it is still the version, the list itself is left out and `on` and
    `events` are sent all the same."""
    login = g.device.login
    output_feed.note_list_fetch(login)
    built = player_api.catalog_answer(g.cfg, login)
    out = {'version': built['version'], 'changed': request.args.get('have') != built['version'],
           'guide_version': player_api.guide_version(), 'on': player_api.on_now(g.cfg, login),
           'events': player_api.channel_events(g.cfg, login)}
    if out['changed']:
        out['categories'] = built['categories']
    return jsonify(out)


@player_api_bp.route('/guide')
def guide():
    """Programs for the channels and hours a TV is about to draw: `feeds` (feed ids, commas
    between), `from` and `to` (UTC)."""
    try:
        feed_ids = [whole_number(x) for x in (request.args.get('feeds') or '').split(',') if x.strip()]
    except ValueError:
        return jsonify({'error': '"feeds" must be feed ids with commas between them.'}), 400
    if not feed_ids or len(feed_ids) > player_api.GUIDE_MAX_FEEDS:
        return jsonify({'error': f'Ask for 1 to {player_api.GUIDE_MAX_FEEDS} channels at a time.'}), 400
    start, end = player_api.parse_utc(request.args.get('from')), player_api.parse_utc(request.args.get('to'))
    if start is None or end is None or end <= start:
        return jsonify({'error': '"from" and "to" must be UTC times like 2026-12-24T13:00:00Z, '
                                 'with "to" after "from".'}), 400
    return jsonify(player_api.guide_answer(g.cfg, g.device.login, feed_ids, start, end,
                                           whole=g.player_whole))


@player_api_bp.route('/facts')
def facts():
    """What ChannelBin knows of each of the login's channels (app/player_facts.py): health, the last
    check, what the picture measured, a free connection and what is being recorded."""
    return jsonify(player_facts.answer(g.cfg, g.device.login, g.player_whole))


@player_api_bp.route('/coming')
def coming():
    """The coming games of the login's Up next channels, for their rows in the guide. Apart from
    /catalog, which every TV waits for before it can draw anything: working the games out took
    about a quarter of a second on the dev box (dev/changelog/2375)."""
    return jsonify({'channels': player_games.coming(g.cfg, g.device.login)})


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
    the id the TV made up for this play (a UUID), which every later request about it names.
    `commercials` asks to be told which of it is commercials, and with `everything` to have them
    looked for whatever is on. `asks=1` says its app can put "Are you still watching?" on screen, and `idle` how many
    seconds ago the viewer last did something, when the app opened the channel again by itself."""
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
    try:
        session = output_feed.start_session(
            feed_id, client, g.cfg, login=login,
            public=public_listener.is_public(request),
            device=output_feed.PlayDevice(device.id, device.name, play_id))
    except output_feed.FeedRefused as exc:
        status = exc.status
        if status == 401:
            # Its login was changed while the play was starting (a new password ends the
            # login's plays). The TV's token does not hang on the password: a 401 would tell
            # the app it was removed, so only a TV that really is gone gets one.
            db.session.rollback()
            if player_api.device_for(load_config(), g.player_token) is None:
                return _refused()
            return jsonify({'error': LOGIN_CHANGED, 'play': play_id}), 409
        body = {'error': exc.message if g.player_whole else exc.short_message, 'play': play_id}
        # A login that is recording from its TV is told which recording, so the app can offer
        # it in place of the channel it could not have (DESIGN-own-player.md 14.4). Its own
        # recording, so told whatever the login is told of the owner's reasons.
        own = player_recordings.own_recording_for(login, feed_id, g.cfg)
        if own is not None:
            body['recording'] = own
        return jsonify(body), status
    # The play was listed before it carried its TV, so a TV removed, a login turned off or the
    # API switched off while it was starting did not end it (player_api.remove(), turned_off()).
    db.session.rollback()
    now = load_config()
    device = player_api.device_for(now, g.player_token)
    if device is None:
        output_feed.stop_session(session.id, output_feed.REASON_STOPPED,
                                 'Its TV was removed or turned away while the play was starting.')
        return _refused()
    if session.public and not public_listener.service_public(now, public_listener.SERVICE_PLAYER_API):
        # Switched off the public port while it was starting: turned_private() had already
        # looked.
        output_feed.stop_session(session.id, output_feed.REASON_NOT_PUBLIC)
        return jsonify({'error': 'Not found'}), 404
    if request.args.get('asks') == '1':
        idle = request.args.get('idle') or ''
        output_feed.watch_over(session, device.login.ask_after_minutes,
                               idle=int(idle) if idle.isdecimal() and len(idle) <= _ID_DIGITS else 0)
    if request.args.get('rewind') == '1':
        output_feed.offer_rewind(session, now, device.login.can_rewind)
    session.commercials = _COMMERCIALS.get(request.args.get('commercials'), '')
    # The body runs after this request has ended, outside any request or app context, as an
    # IPTV player's does: everything it needs is on the session.
    return Response(output_feed.stream(session), mimetype='video/mp2t',
                    headers={'Cache-Control': 'no-cache'}, direct_passthrough=True)


@player_api_bp.route('/events')
def events():
    """The TV's event stream, held open while its app runs (player_api.events())."""
    return Response(player_api.events(current_app._get_current_object(), g.device, g.player_token,
                                      g.player_whole),
                    mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@player_api_bp.route('/messages')
def messages():
    """What the owner sent this TV and nobody at it has answered yet, oldest first."""
    listed = player_messages.unread(g.device.id)
    return jsonify({'messages': [{'id': i, 'text': text, 'sent': player_api.utc_text(sent)}
                                 for i, text, sent in listed]})


@player_api_bp.route('/messages/<int:message_id>/read', methods=['POST'])
def message_read(message_id):
    """Someone at this TV pressed OK on a message, which is not shown on it again. On this TV
    alone: every other TV it was sent to still shows it."""
    if not player_messages.mark_read(g.device.id, message_id):
        return jsonify({'error': 'That message is no longer here.'}), 404
    return messages()


@player_api_bp.route('/settings', methods=['GET', 'POST'])
def settings():
    """What this TV is set to show, as ChannelBin keeps it (app/player_settings.py). A POST sends what
    changed at the TV (`values`, null for as it comes) and the settings its app has (`offers`)."""
    if request.method == 'GET':
        return jsonify(player_settings.for_tv(g.device.id))
    data = _body()
    try:
        kept = player_settings.save_from_tv(g.device.id, data.get('values'), data.get('offers'))
    except player_settings.SettingsRefused as exc:
        return jsonify({'error': exc.message}), exc.status
    # Removed between the gate and the write.
    return _refused() if kept is None else jsonify(kept)


def _play(play_id: str):
    """The device's own play it calls `play_id`, or None: a TV reads and moves only its own."""
    found = output_feed.device_plays(g.device.id, play_id)
    return found[-1] if found else None


_NO_PLAY = 'No such play on this TV.'


def _play_view(session) -> dict:
    login = g.device.login
    return player_api.play_view(session, g.player_whole, login.can_watch_recordings,
                                play_moves.may_move(play_moves.move_rule(login)))


@player_api_bp.route('/plays/<play_id>')
def play_state(play_id):
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    commercials, _told = output_feed.commercials_view(session)
    return jsonify({**_play_view(session), **({'commercials': commercials} if commercials is not None else {})})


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
    body, status = play_moves.options(session, play_moves.move_rule(g.device.login))
    if status == 200 and not g.player_whole:
        # Which account a play is on and where its copies are is the owner's to see, as a
        # refusal's whole sentence is. The channel's id names neither, and move needs it.
        body = {key: body[key] for key in ('game', 'reasons', 'keeps', 'keep_default', 'keep_fixed',
                                         'channel_id', 'channel')}
    return jsonify(body), status


@player_api_bp.route('/plays/<play_id>/move', methods=['POST'])
def play_move(play_id):
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    rule = play_moves.move_rule(g.device.login)
    if play_moves.may_move(rule):
        # Someone is there, wherever the move ends up. First, since a move can take long enough
        # for the time to answer to run out under it.
        output_feed.still_watching(session)
    data = request.get_json(silent=True) or {}
    reopen = data.get('reopen') is True
    body, status = play_moves.move(session, data, f'the TV "{g.device.name}"', channel_avoids.SOURCE_TV,
                                   whole=g.player_whole, rule=rule, reopen=reopen)
    if reopen and session.live and session.ring.holding:
        # On a refusal too: a play left on its card changed what it plays as well.
        body['reopen'] = True
    return jsonify(body), status


@player_api_bp.route('/plays/<play_id>/stream.ts')
def play_stream(play_id):
    """The play on a new response, from the first byte of what it moved to: for a TV whose `move`
    said `reopen`, so it lets go of what it still holds of the old channel."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    if request.method == 'HEAD':
        return Response(b'', mimetype='video/mp2t', headers={'Cache-Control': 'no-cache'})
    reader = session.ring.take_up() if session.live else None
    if reader is None:
        return jsonify({'error': 'That play has already ended.' if not session.live else
                        'That play has not moved, so there is nothing to open again.'}), 409
    return Response(output_feed.stream(session, reader=reader), mimetype='video/mp2t',
                    headers={'Cache-Control': 'no-cache'}, direct_passthrough=True)


@player_api_bp.route('/plays/<play_id>/pause', methods=['POST'])
def play_pause(play_id):
    """The TV paused its live play: ChannelBin holds its place, and Play carries on from there
    on the response it has (dev/docs/DESIGN-own-player.md 16). 409 with the sentence when this
    play cannot be paused; the app then has nothing to hold the picture for. `auto` says the TV
    paused by itself, to let ChannelBin find the commercials before it shows them."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    body = _body()
    why, behind = output_feed.rewind_pause(session, g.player_whole, _seconds(body.get('position')),
                                           pressed=body.get('auto') is not True)
    if why:
        return jsonify({'error': why}), 409
    return jsonify({**_play_view(session), 'behind': behind})


@player_api_bp.route('/plays/<play_id>/play', methods=['POST'])
def play_play(play_id):
    """The TV plays again after a pause. `auto` says it played on by itself, at the end of
    what is kept."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    if not output_feed.rewind_play(session, pressed=_body().get('auto') is not True):
        return jsonify({'error': 'That play has already ended.'}), 409
    return jsonify(_play_view(session))


@player_api_bp.route('/plays/<play_id>/seek', methods=['POST'])
def play_seek(play_id):
    """Start the live play again somewhere else: `by` seconds from the picture, with `position`
    (how many seconds into the response it is reading the picture is), or `behind` seconds
    behind live, or at `"live"`. The answer says how far behind live it landed (a skip lands
    on a keyframe) and, with `reopen`, that the TV opens `/plays/<play>/stream.ts` for it."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    body = _body()
    behind, by, position = body.get('behind'), _seconds(body.get('by'), signed=True), _seconds(body.get('position'))
    if by is not None and position is not None:
        behind = None
    elif behind == 'live':
        behind = by = None
    else:
        behind, by = _seconds(behind), None
        if behind is None:
            return jsonify({'error': 'Send "by" and "position" in seconds, or "behind": how many seconds '
                                     'behind live, or "live".'}), 400
    done = output_feed.rewind_seek(session, behind, g.player_whole, position=position, by=by)
    if 'error' in done:
        return jsonify(done), 409
    return jsonify({**_play_view(session), 'reopen': done['reopen'], 'behind': done['behind']})


@player_api_bp.route('/plays/<play_id>/ad-sound', methods=['POST'])
def play_ad_sound(play_id):
    """Somebody at the TV turned the `sound` back on (true) during what it was muting, or off again
    (false), with the picture `position` seconds into the response. The TV does it by itself; this
    keeps the press beside the detector's answers."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    body = _body()
    if not isinstance(body.get('sound'), bool):
        return jsonify({'error': 'Send "sound", true or false.'}), 400
    return jsonify({'kept': output_feed.note_ad_sound(session, body['sound'], _seconds(body.get('position')))})


@player_api_bp.route('/plays/<play_id>/still-watching', methods=['POST'])
def play_still_watching(play_id):
    """The answer to "Are you still watching?": the wait starts again. 409 once the play has
    ended or its time to answer has run out."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    if not output_feed.still_watching(session):
        return jsonify({'error': 'That play has already ended.'}), 409
    return jsonify(_play_view(session))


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
    return jsonify(_play_view(session))


# ── Recording from the TV, and watching recordings on it (app/player_recordings.py) ─────────

def _refusal(exc: player_recordings.Refused):
    """A sentence written for the owner goes to a TV that is told whole reasons, at home, and
    to no other (g.player_whole): everyone else is told what kind of refusal it is."""
    said = exc.plain if exc.owners and not g.player_whole else exc.message
    return jsonify({'error': said, **exc.extra}), exc.status


def _file_refusal(message: str, status: int):
    return _refusal(player_recordings.Refused(message, status, owners=True))


def _body() -> dict:
    """The request's JSON object, {} for anything else: a list or a bare value is no body."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


#: The longest run of digits read as an id from a query string: more is no id of anything.
_ID_DIGITS = 12


def _seconds(value, signed: bool = False):
    """A number of seconds a TV sent, or None for anything else: up to a week, and not
    negative unless `signed`."""
    week = 7 * 86400
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value) if (-week if signed else 0) <= value <= week else None


def _feed_id_arg():
    raw = request.args.get('feed_id') or ''
    return int(raw) if raw.isdecimal() and len(raw) <= _ID_DIGITS else None


def _whole_arg(name: str):
    """(the id in the query as `name`, or None for none; whether what was sent is an id)."""
    raw = request.args.get(name)
    if raw is None or raw == '':
        return None, True
    return (int(raw), True) if raw.isdecimal() and len(raw) <= _ID_DIGITS else (None, False)


@player_api_bp.route('/record-options')
def record_options():
    """What Record offers for one of the login's channels: `feed_id`, and `program` (a
    listing's id from the guide) for a program other than the one on now, or `game` (an id from
    `coming`) for a game of an Up next channel."""
    feed_id = _feed_id_arg()
    (program_id, good), (game_id, game_good) = _whole_arg('program'), _whole_arg('game')
    if feed_id is None or not good or not game_good:
        return jsonify({'error': 'Send "feed_id", and "program" or "game" as an id when given.'}), 400
    try:
        return jsonify(player_recordings.record_options(g.cfg, g.device, feed_id, g.player_whole,
                                                        program_id=program_id, game_id=game_id))
    except player_recordings.Refused as exc:
        return _refusal(exc)


@player_api_bp.route('/watch-game')
def watch_game():
    """Which of this TV's channels plays a game of an Up next channel: `feed_id`, the Up next
    channel, and `game`, an id from its `coming`."""
    feed_id, (game_id, good) = _feed_id_arg(), _whole_arg('game')
    if feed_id is None or game_id is None or not good:
        return jsonify({'error': 'Send "feed_id" and "game".'}), 400
    found = player_games.watch(g.cfg, g.device.login, feed_id, game_id)
    if found is None:
        return jsonify({'error': player_games.NOT_COMING}), 404
    return jsonify(found)


@player_api_bp.route('/plays/<play_id>/record-options')
def play_record_options(play_id):
    """What Record offers for what this TV's own play is showing."""
    session = _play(play_id)
    if session is None:
        return jsonify({'error': _NO_PLAY}), 404
    try:
        return jsonify(player_recordings.record_options(g.cfg, g.device, session.feed_id, g.player_whole,
                                                        play=session))
    except player_recordings.Refused as exc:
        return _refusal(exc)


@player_api_bp.route('/record', methods=['POST'])
def record():
    """Record one option of record-options: `id`, the `feed_id` it was offered for, `accept`
    (the verdicts the viewer read and pressed Record over) and `play` when it was asked from
    this TV's own play."""
    data = _body()
    play_id = data.get('play')
    session = _play(play_id) if isinstance(play_id, str) and _PLAY_ID.fullmatch(play_id) else None
    try:
        return jsonify(player_recordings.record(g.cfg, g.device, data, g.player_whole, play=session))
    except player_recordings.Refused as exc:
        return _refusal(exc)


@player_api_bp.route('/recordings')
def recordings():
    """The recordings a TV lists: capturing now, finished and scheduled. `before` (a recording
    id) and `limit` page the finished ones. Built from rows only: no file is touched."""
    before, limit = request.args.get('before'), request.args.get('limit')
    if any(v is not None and not (v.isdecimal() and len(v) <= _ID_DIGITS) for v in (before, limit)):
        return jsonify({'error': '"before" and "limit" must be whole numbers.'}), 400
    try:
        return jsonify(player_recordings.recordings(
            g.device.login, finished_limit=int(limit) if limit else player_recordings.FINISHED_PAGE,
            before_id=int(before) if before else None))
    except player_recordings.Refused as exc:
        return _refusal(exc)


@player_api_bp.route('/recordings/<int:recording_id>/play', methods=['POST'])
def recording_play(recording_id):
    """Play a recording on this TV, sent on the viewer's OK and never before: it wakes the
    storage (which can take ten seconds or more), proves the file is there and answers how to
    play it. `offset` is seconds, or "live" for one still recording."""
    try:
        return jsonify(player_recordings.play(g.cfg, g.device, recording_id, _body()))
    except player_recordings.Refused as exc:
        return _refusal(exc)


@player_api_bp.route('/recordings/<int:recording_id>/file')
def recording_file(recording_id):
    """A finished recording's own file, by id, with Range requests answered so the TV's player
    seeks in it. Behind the TV's token, its login's switch, and a press: it answers only for a
    recording this TV was handed as a file by `play` (player_recordings.file_granted()), so
    nothing wakes a recording's storage by knowing its id."""
    from ..database import Recording
    try:
        player_recordings.may_watch(g.device.login)
    except player_recordings.Refused as exc:
        return _refusal(exc)
    if not player_recordings.file_granted(g.device.id, recording_id):
        return jsonify({'error': 'Ask to play this recording first.'}), 409
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return jsonify({'error': player_recordings.NO_RECORDING}), 404
    try:
        path = playback.resolve_file(rec, g.cfg, kept_source_on_disk=False)
    except playback.PlaybackRefused as exc:
        return _file_refusal(exc.message, exc.status)
    try:
        resp = send_file(path, mimetype=playback.mimetype_for(path), conditional=True)
    except FileNotFoundError as exc:
        refusal = playback.missing_file_refusal(recording_id, path, exc)
        return _file_refusal(refusal.message, refusal.status)
    except OSError as exc:
        log.warning('Recording %d: storage error serving %s to a TV: %s', recording_id, path, exc)
        refusal = playback.storage_refusal(path, exc)
        return _file_refusal(refusal.message, refusal.status)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


_NO_SESSION = 'That play of the recording is not this TV\'s, or is over.'


@player_api_bp.route('/recordings/<int:recording_id>/hls/<session_id>/index.m3u8')
def recording_playlist(recording_id, session_id):
    """The playlist of this TV's own pipeline play (player_recordings.play()). Each fetch is
    the play's heartbeat, as the website's is."""
    if player_recordings.session_of(g.device, recording_id, session_id) is None:
        return jsonify({'error': _NO_SESSION}), 404
    path = preview.touch_playlist(session_id)
    if path is None:
        return jsonify({'error': 'Nothing to play yet, or the play is over.'}), 404
    try:
        return send_file(path, mimetype='application/vnd.apple.mpegurl', max_age=0)
    except FileNotFoundError:
        return jsonify({'error': 'The play is over.'}), 404   # torn down between the two lines


@player_api_bp.route('/recordings/<int:recording_id>/hls/<session_id>/state')
def recording_session_state(recording_id, session_id):
    """Whether this TV's pipeline play is still going and, when it is not, why."""
    session = player_recordings.session_of(g.device, recording_id, session_id)
    if session is None:
        return jsonify({'error': _NO_SESSION}), 404
    return jsonify(player_recordings.session_state(session))


@player_api_bp.route('/recordings/<int:recording_id>/hls/<session_id>/stop', methods=['POST'])
def recording_session_stop(recording_id, session_id):
    """The viewer left the recording: its pipeline play ends now, not at its idle timeout."""
    session = player_recordings.session_of(g.device, recording_id, session_id)
    if session is None:
        return jsonify({'error': _NO_SESSION}), 404
    preview.stop_preview(session_id)
    return jsonify(player_recordings.session_state(session))


@player_api_bp.route('/recordings/<int:recording_id>/hls/<session_id>/<segment>')
def recording_segment(recording_id, session_id, segment):
    if player_recordings.session_of(g.device, recording_id, session_id) is None:
        return jsonify({'error': _NO_SESSION}), 404
    path = preview.segment_path(session_id, segment)
    if path is None:
        return jsonify({'error': 'No such segment.'}), 404
    try:
        return send_file(path, mimetype='video/mp2t', max_age=0)
    except FileNotFoundError:
        return jsonify({'error': 'No such segment.'}), 404    # rolled out of the window


_CHANGED_SINCE = 'It has changed since you were asked. Look at it again.'


@player_api_bp.route('/recordings/<int:recording_id>/cancel', methods=['POST'])
def recording_cancel(recording_id):
    """Take back a recording this TV's login made from a TV, and no other: one that has not
    started is taken off the schedule; one that is capturing is stopped, keeping what was
    recorded (`keep` true, the website's Stop) or deleting it (`keep` false, its Cancel).
    `expect` is the state the prompt was shown for: a recording that moved on since is refused,
    so a prompt that said "take it off the schedule" never deletes one that has started."""
    from ..database import Recording
    from ..recorder import stop_recording
    from .recordings import _abort_and_delete_files, _delete_if_still_scheduled
    login = g.device.login
    try:
        # Taking back is part of recording: a login that may not record may not cancel.
        player_recordings.may_record(login)
    except player_recordings.Refused as exc:
        return _refusal(exc)
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return jsonify({'error': player_recordings.NO_RECORDING}), 404
    kind = player_recordings.cancel_kind(rec, login)
    data = _body()
    if kind == player_recordings.CANCEL_NONE:
        mine = rec.made_by_login_id is not None and rec.made_by_login_id == login.feed_login_id
        return jsonify({'error': 'It is past the point where a TV can take it back.' if mine
                        else player_recordings.NOT_YOURS}), 409 if mine else 403
    if data.get('expect') not in (None, kind):
        return jsonify({'error': _CHANGED_SINCE,
                        'cancel': kind}), 409
    name = rec.name

    def _moved_on():
        db.session.expire_all()
        now = db.session.get(Recording, recording_id)
        if now is None:
            return jsonify({'error': player_recordings.NO_RECORDING}), 404
        return jsonify({'error': _CHANGED_SINCE,
                        'cancel': player_recordings.cancel_kind(now, login)}), 409

    if kind == player_recordings.CANCEL_SCHEDULED:
        if not _delete_if_still_scheduled(recording_id):
            return _moved_on()
        text = f'"{name}" was taken off the schedule.'
    elif kind == player_recordings.CANCEL_RUNNING:
        keep = data.get('keep')
        if not isinstance(keep, bool):
            return jsonify({'error': 'Send "keep": true to keep what was recorded, or false to '
                                     'delete it.'}), 400
        if keep:
            stop_recording(current_app._get_current_object(), recording_id, reason='MANUAL_STOP')
            text = f'"{name}" was stopped. What was recorded is kept.'
        else:
            if not _abort_and_delete_files(recording_id):
                return _moved_on()
            text = f'"{name}" was stopped and what was recorded was deleted.'
    else:
        raise ValueError(f'unknown cancel kind {kind!r}')
    log.info('Player API: the TV "%s" (login %s) took back recording %d "%s" (%s%s)', g.device.name,
             login.username, recording_id, name, kind,
             '' if kind == player_recordings.CANCEL_SCHEDULED else
             ', kept' if data.get('keep') else ', deleted')
    player_recordings.changed()
    return jsonify({'text': text, 'cancel': kind})
