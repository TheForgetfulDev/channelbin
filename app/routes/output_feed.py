"""The output feed's endpoints: what an Xtream client asks a panel for, answered from the TV
Guide (app/output_feed.py, dev/docs/DESIGN-output-feed.md).

Gated per request on `integrations.output_feed.enabled` and the credential pair the client
sends on every call - in the query for the three `.php` endpoints, in the path for a stream.
The pair names one login on the IPTV Output page (output_feed.feed_login_for,
dev/changelog/1760, 1781), and every URL an answer carries is built from that login's own pair.
"Disabled", "no such login" and "wrong credential" all answer the same 401 body, the
precedent app/routes/ha.py sets; app/auth.py::SELF_GATED_BLUEPRINTS names this blueprint so
the interactive login gate does not also demand a browser login from an IPTV player. Registered
always, so turning the feed on needs no restart.

The answers are bare Xtream shapes, not the app's `{'success': True}` envelope, for the same
reason ha.py's are: the consumer is an IPTV player that reads the Xtream protocol, not this app's
own JavaScript. The measured client (TiviMate 5.3.3, dev/docs/evidence/) issues the bare auth
call and six catalog actions at add time, accepts `[]` for the VOD and series ones, never
calls get.php, and builds `/live/<user>/<pass>/<id>.ts` against the address it was given.
"""
import logging

from flask import Blueprint, Response, current_app, g, jsonify, redirect, request, send_from_directory

from .. import output_feed, proxy_trust, public_listener
from ..auth import lockout_key, lockout_words
from ..config import load_config
from ..fmt_utils import counted
from ..json_numbers import MAX_MAGNITUDE
from ..logo_cache import LOGO_MAX_AGE, serve_logo

log = logging.getLogger(__name__)

output_feed_bp = Blueprint('output_feed', __name__)

#: Live catalog actions, by what the feed answers them with.
_ACTION_CATEGORIES = 'get_live_categories'
_ACTION_STREAMS = 'get_live_streams'
#: Actions the measured client issues that this feed has nothing for - answered `[]`
#: (section 11 is where a VOD catalog would arrive later).
_EMPTY_ACTIONS = frozenset({'get_vod_categories', 'get_vod_streams', 'get_series_categories',
                            'get_series', 'get_vod_info', 'get_series_info',
                            'get_short_epg', 'get_simple_data_table'})


#: The largest id a stream or logo address may name: SQLite's own largest integer. A longer
#: number is no channel, and binding it to a query raises instead of finding nothing. These
#: routes take a number of any length (`any_length=True`) and refuse it below, after the
#: login check and in the feed's JSON; every other route's `int` stops at the same number in
#: the address converter (app/url_numbers.py).
_MAX_ID = MAX_MAGNITUDE


def wrong_login(address: str, username):
    """Count a wrong login against `address`, and log the lockout or the alarm it trips."""
    port = (proxy_trust.PORT_PUBLIC if public_listener.is_public(request)
            else proxy_trust.PORT_WEB)
    if output_feed.login_failures.record_failure(address):
        whose = ('the player\'s own address' if proxy_trust.is_trusted(request) else
                 'the address that connected to ChannelBin, which is a reverse proxy\'s if one '
                 'is in front and has not been declared in Settings')
        found = output_feed.login_failures.lockout(address)
        log.warning('IPTV output: %s is locked out for %s after %d wrong logins (user %r, on '
                    '%s). Each lockout of one address is longer than its last. That is %s.',
                    lockout_key(address),
                    lockout_words(found) if found else 'a moment',
                    output_feed.LOGIN_MAX_FAILURES, str(username or '')[:output_feed.LOGIN_MAX],
                    proxy_trust.PORT_NAMES[port], whose)
    alarm = output_feed.login_failures.take_alarm_notice()
    if alarm is not None:
        log.warning('IPTV output: %d wrong logins in the last minute from %s. Someone is guessing '
                    'logins. Nobody is refused for this alone: each address is still locked out '
                    'after %d wrong logins, and a right login still works. The IPTV Output page '
                    'shows it while it lasts.', alarm['count'],
                    counted(alarm['addresses'], 'address', 'addresses'),
                    output_feed.LOGIN_MAX_FAILURES)


@output_feed_bp.before_request
def _require_credentials():
    cfg = load_config()
    fcfg = output_feed.feed_config(cfg)
    args = request.view_args or {}
    username = args.get('username', request.args.get('username'))
    password = args.get('password', request.args.get('password'))
    address = request.remote_addr or 'unknown'
    # One body for every cause, so nothing outside can tell the feed is off from a wrong
    # password, a login turned off or an address locked out (section 6.1). A locked-out address
    # is refused before its password is looked at, so a right one is refused too until the
    # lockout ends (dev/changelog/1761).
    refused = jsonify({'error': output_feed.AUTH_FAILED_MESSAGE}), 401
    if output_feed.login_failures.check_lockout(address) is not None:
        return refused
    login = output_feed.feed_login_for(fcfg, username, password)
    if login is None:
        if output_feed.is_enabled(fcfg):
            wrong_login(address, username)
        return refused
    # A right login never clears the address's count, as the web login's does: there one
    # password opens the door, here many logins share it, and knowing your own says nothing
    # about anyone else's. The count only ages out.
    if max(args.get('feed_id', 0), args.get('channel_id', 0)) > _MAX_ID:
        return jsonify({'error': 'No such channel on the IPTV output'}), 404
    g.cfg = cfg
    g.feed_cfg = fcfg
    g.feed_login = login
    return None


@output_feed_bp.after_app_request
def _forget_kept_answers(response):
    """Whatever the owner changes in the web UI - a switch, a login, the output's accounts, a
    sports or picture-in-picture channel, a group, the guide - reaches the next ask of the
    channel list or guide at once rather than up to a minute later (output_feed.kept_answer).
    After the request, so after its commit. An IPTV player only ever GETs.

    The same write may have added something the output can list - a channel or group put in the
    guide, a league followed, a picture-in-picture channel made - so the arrangement records its
    place first (output_arrangement.reconcile(), DESIGN-output-feed.md 16.4). Every write rather
    than a list of routes, so a new route cannot be missed.

    An MCP call is a POST whatever it does, and most of them only read: one counts as a write
    only when a tool that changes something ran (`g.mcp_wrote`, app/mcp_handler.py). Every read
    an AI app made used to run the reconcile and throw away the IPTV output's kept answers
    (dev/docs/BUGS.md 2026-11-29 @ 01:21 PM)."""
    from .ai_mcp import mcp_bp
    from .player_api import WRITES_ANSWERS, player_api_bp
    if request.blueprint == mcp_bp.name and not g.get('mcp_wrote'):
        return response
    # A TV's readings, its "stopped" and its pairing polls arrive every few seconds and change
    # nothing a channel list is built from (dev/changelog/2292).
    if request.blueprint == player_api_bp.name and request.endpoint not in WRITES_ANSWERS:
        return response
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and response.status_code < 400:
        from ..output_arrangement import reconcile_guarded
        reconcile_guarded(f'{request.method} {request.path}')
        output_feed.forget_answers()
    return response


def _base_url() -> str:
    """The origin the request arrived on, which is the origin every served URL names.
    With the request's reverse proxy believed (app/proxy_trust.py) this is the externally
    reachable one (section 3.5)."""
    return request.host_url.rstrip('/')


@output_feed_bp.route('/player_api.php')
def player_api():
    action = request.args.get('action') or ''
    if not action:
        host, _, port = request.host.partition(':')
        port = port or ('443' if request.scheme == 'https' else '80')
        return jsonify(output_feed.auth_payload(g.feed_cfg, g.feed_login, host, port, request.scheme))
    login = g.feed_login
    if action == _ACTION_CATEGORIES:
        return jsonify(output_feed.kept_answer(
            ('categories',) + output_feed.login_key(login),
            lambda: output_feed.category_payload(output_feed.catalog(g.cfg, login=login))))
    if action == _ACTION_STREAMS:
        base = _base_url()
        output_feed.note_list_fetch(login)
        return jsonify(output_feed.kept_answer(
            ('streams', base, login.username, login.password) + output_feed.login_key(login),
            lambda: output_feed.live_streams_payload(output_feed.catalog(g.cfg, login=login),
                                                     base, login)))
    if action in _EMPTY_ACTIONS:
        return jsonify([])
    log.info('Output feed: unknown player_api action %r from %s answered empty', action,
             request.remote_addr)
    return jsonify([])


@output_feed_bp.route('/get.php')
def get_php():
    login, base = g.feed_login, _base_url()
    output_feed.note_list_fetch(login)
    text = output_feed.kept_answer(
        ('m3u', base, login.username, login.password) + output_feed.login_key(login),
        lambda: output_feed.m3u_text(output_feed.catalog(g.cfg, login=login), base, login))
    return Response(text, mimetype='audio/x-mpegurl',
                    headers={'Content-Disposition': 'attachment; filename="channelbin.m3u"'})


@output_feed_bp.route('/xmltv.php')
def xmltv():
    login = g.feed_login

    def build():
        # Built whole inside the request: the generator reads the database, and a body
        # streamed after the request ends has no session to read it with.
        rows = output_feed.catalog(g.cfg, login=login)
        return ''.join(output_feed.xmltv_lines(rows, g.cfg, accounts=login.accounts))

    # No URL in it, so every login with the same lineup and accounts shares one.
    body = output_feed.kept_answer(('xmltv',) + output_feed.login_key(login), build)
    return Response(body, mimetype='application/xml')


def logo_response(login, cfg, channel_id: int):
    """One channel's logo for a player on `login`: the logo cache's copy when there is one, else
    the provider's logo fetched for this request through the same downloader the cache uses, so
    it works with the logo cache off (its default) and with the password gate on. The provider's
    URL never reaches the player (dev/changelog/1618). Shared with the player API's logo route."""
    channel = output_feed.logo_channel(channel_id)
    # A channel outside the login's lineup answers as one the output does not have
    # (dev/changelog/1764).
    if channel is None or not output_feed.logo_in_lineup(login, channel_id):
        return jsonify({'error': 'No such channel on the IPTV output'}), 404
    got = serve_logo(channel, cfg, 'IPTV output')
    if isinstance(got, str):
        return jsonify({'error': got}), 404
    return got


def sports_logo_response(cfg, name: str):
    """A sports channel's icon for a player (output_feed.logo_url): a team's or league's
    badge, downloaded from TheSportsDB by the image worker, by its stored name. Nothing is fetched
    here. The name is a hash of the badge's address, so the bytes behind one name never change
    and a player may keep them; a badge whose file has gone gets ChannelBin's own icon, kept by
    nobody, until the worker downloads it again (dev/changelog/1857). Any login may have any
    badge: they are TheSportsDB's public pictures and already on disk, and only a badge, never a
    recording's poster, is served. Shared with the player API's logo route."""
    from ..sports_images import badge_file
    from ..storage_dirs import SPORTS_IMAGES, image_dir
    path = badge_file(cfg, name)
    if path is None:
        return jsonify({'error': 'No such icon on the IPTV output'}), 404
    if path:
        resp = send_from_directory(image_dir(cfg, SPORTS_IMAGES), name, max_age=LOGO_MAX_AGE)
    else:
        resp = send_from_directory(current_app.static_folder, output_feed.OWN_LOGO_FILE, max_age=0)
        resp.headers['Cache-Control'] = 'no-store'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


@output_feed_bp.route('/logo/<username>/<password>/<int(any_length=True):channel_id>')
def logo(username, password, channel_id):
    return logo_response(g.feed_login, g.cfg, channel_id)


@output_feed_bp.route('/logo/<username>/<password>/sports/<name>')
def sports_logo(username, password, name):
    return sports_logo_response(g.cfg, name)


@output_feed_bp.route('/live/<username>/<password>/<int(any_length=True):feed_id>.ts')
@output_feed_bp.route('/live/<username>/<password>/<int(any_length=True):feed_id>')
def live(username, password, feed_id):
    """Play one feed id: a relayed MPEG-TS body when the mode relays it (proxy mode, and a
    group or sports channel in mixed mode) and for every play on the public port or on a login
    not sent straight to the provider, a 302 to the member's provider URL otherwise, and a sports
    channel's waiting screen in every mode when it has nothing to play. A refusal's body names its
    whole reason to a login with full_refusals at home, and its kind only to everyone else.
    A HEAD is answered without starting a play (output_feed.head_status). A replaced channel's
    old id is answered as the channel that took its guide row, first, so the login's channel
    list, the play and Recent plays all read the new one (output_feed.successor_feed_id)."""
    feed_id = output_feed.successor_feed_id(feed_id)
    if request.method == 'HEAD':
        status = output_feed.head_status(feed_id, g.cfg, g.feed_login)
        if status != 200:
            return jsonify({'error': output_feed.SHORT_REFUSALS[status]}), status
        return Response(b'', mimetype='video/mp2t', headers={'Cache-Control': 'no-cache'})
    client = request.remote_addr or ''
    # The address names one player only when this request's reverse proxy was believed and
    # put the player's own there: otherwise a proxy in front gives every player its address
    # (dev/changelog/1744, 1769).
    player = client if proxy_trust.is_trusted(request) else ''
    public = public_listener.is_public(request)
    try:
        if output_feed.relays_for(g.feed_cfg, feed_id, g.feed_login, public=public):
            session = output_feed.start_session(feed_id, client, g.cfg, player=player,
                                                login=g.feed_login, public=public)
        else:
            # A sports channel with nothing on is streamed its waiting screen in this mode too.
            target, session = output_feed.redirect_play(feed_id, client, g.cfg, login=g.feed_login,
                                                        player=player)
            if target is not None:
                return redirect(target, code=302)
    except output_feed.FeedRefused as exc:
        # The full sentence is written for the owner and names their pages, settings and
        # folders: only a login the owner turned full_refusals on for is told it, and never on
        # the public port. The whole reason is in Recent plays and the log either way
        # (dev/changelog/1770, 1781).
        whole = g.feed_login.full_refusals and not public
        return jsonify({'error': exc.message if whole else exc.short_message}), exc.status
    if public and not public_listener.service_public(load_config(), public_listener.SERVICE_OUTPUT_FEED):
        # Switched off the public port while it was starting: turned_private() had already looked.
        output_feed.stop_session(session.id, output_feed.REASON_NOT_PUBLIC)
        return jsonify({'error': 'Not found'}), 404
    # The body runs after this request has ended, outside any request or app context, so
    # the stream holds no database session and no pool connection for as long as the IPTV player
    # watches. Everything it needs is on the session object.
    return Response(output_feed.stream(session), mimetype='video/mp2t',
                    headers={'Cache-Control': 'no-cache'}, direct_passthrough=True)
