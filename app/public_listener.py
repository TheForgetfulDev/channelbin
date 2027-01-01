"""ChannelBin's public port: a second listener in this process that answers only the services
the user has switched public, for a reverse proxy to put on the internet while the web UI stays
on the home network (dev/changelog/1761, one port for every service since dev/changelog/1816;
dev/docs/DESIGN-output-feed.md section 6.5).

The same process, not a second one, because a play has to share the recorder's connection
seats and preemption (app/connection_limits.py), which live here. A second port rather than
one port and a path allowlist in the proxy, because then one mistake in the proxy puts the
whole web UI on the internet. The allowlist is here, server-side: a request is answered only
when its path matches a route of a service whose own switch is on (SERVICES), or is ChannelBin's
own logo while the IPTV output or the player API is public, and everything else - the pages, the API, every other
static file, a redirect to a tidier path, a service left off - is a bare 404 that never reaches
the app. Opening the port makes nothing public by itself: every service starts off.

The port's settings are the `public` section of config.yaml, and this module is their one
reader (public_port(), public_host(), public_url(), behind_proxy()). A service's switch is read
on every request, so turning one on or off needs no restart; the port itself opens at startup.

A request that passes is marked in its environ (PUBLIC_ENVIRON_KEY): the output never sends a
play from here a 302 to the provider, whose stream URL carries the provider login
(output_feed.relays_for), the MCP route locks out an address after wrong keys, and the player
API answers a ChannelBin TV app only over https and never with a reason written for the owner
(app/routes/player_api.py, dev/changelog/2307).
"""
import logging
import threading
from typing import Optional

from werkzeug.exceptions import HTTPException
from werkzeug.routing import RequestRedirect

log = logging.getLogger(__name__)

PUBLIC_ENVIRON_KEY = 'channelbin.public_port'

#: The services the public port can answer, each under its own switch
#: (`integrations.<service>.public`), and the routes each one owns. Named one by one, so a route
#: added to a blueprint is not public until it is added here (tests/test_public_listener.py
#: holds the output's list equal to its blueprint, tests/test_player_api_public.py the player
#: API's).
SERVICE_OUTPUT_FEED = 'output_feed'
SERVICE_MCP = 'mcp'
SERVICE_PLAYER_API = 'player_api'
SERVICES = {
    SERVICE_OUTPUT_FEED: frozenset({
        'output_feed.player_api', 'output_feed.get_php', 'output_feed.xmltv',
        'output_feed.logo', 'output_feed.sports_logo', 'output_feed.live',
    }),
    SERVICE_MCP: frozenset({'mcp.endpoint'}),
    # What a ChannelBin TV app in another house asks for (app/routes/player_api.py): every
    # route of the player API, the app's own updates included.
    SERVICE_PLAYER_API: frozenset({
        'player_api.hello', 'player_api.pair_start', 'player_api.pair_poll',
        'player_api.app_newest', 'player_api.app_download', 'player_api.catalog',
        'player_api.facts', 'player_api.coming', 'player_api.watch_game',
        'player_api.guide', 'player_api.logo', 'player_api.sports_logo', 'player_api.stream',
        'player_api.events', 'player_api.play_state', 'player_api.play_readings',
        'player_api.play_move_options', 'player_api.play_move', 'player_api.play_stopped',
        'player_api.play_still_watching',
        'player_api.play_pause', 'player_api.play_play', 'player_api.play_seek',
        'player_api.play_ad_sound',
        'player_api.play_stream',
        'player_api.messages', 'player_api.message_read', 'player_api.settings',
        'player_api.record_options', 'player_api.play_record_options', 'player_api.record',
        'player_api.recordings', 'player_api.recording_play', 'player_api.recording_file',
        'player_api.recording_playlist', 'player_api.recording_session_state',
        'player_api.recording_session_stop', 'player_api.recording_segment',
        'player_api.recording_cancel',
    }),
}
#: What each service is called where a person reads it.
SERVICE_NAMES = {SERVICE_OUTPUT_FEED: 'the IPTV output', SERVICE_MCP: 'the MCP server',
                 SERVICE_PLAYER_API: 'ChannelBin TV'}
#: The services whose channel lists name ChannelBin's own logo (output_feed.OWN_LOGO_PATH), a
#: static file and so no route of either blueprint.
_OWN_LOGO_SERVICES = (SERVICE_OUTPUT_FEED, SERVICE_PLAYER_API)

#: The public port the docs, the Dockerfile's EXPOSE and the Settings help suggest. Far from the
#: ports scanners try first (80, 443, 8080, 8000, 8888, and 25461, the Xtream panels' own), so a
#: port opened by mistake straight to the internet is not found in the first sweep. Never a
#: default: 0 (off) is (dev/changelog/1761).
SUGGESTED_PUBLIC_PORT = 38517
#: The lowest public port the save takes: below 1024 needs root on Linux.
PUBLIC_PORT_MIN = 1024

_NOT_FOUND = b'Not found\n'

#: What the listener is doing (status()['state']): not open (no port set, or set since the
#: process started), open, or could not be opened (with the reason in 'error').
STATE_OFF = 'off'
STATE_SERVING = 'serving'
STATE_FAILED = 'failed'
STATES = (STATE_OFF, STATE_SERVING, STATE_FAILED)

# Reentrant: a SIGTERM landing while start() holds it runs run.py's shutdown, and stop(), on
# the same thread.
_lock = threading.RLock()
# Read by the readiness check and the IPTV Output page.
_status = {'state': STATE_OFF, 'host': '', 'port': 0, 'error': ''}
_server = None
_thread: Optional[threading.Thread] = None


def is_public(request) -> bool:
    """Whether `request` came in on the public port."""
    return bool(request.environ.get(PUBLIC_ENVIRON_KEY))


def listener_config(cfg: dict) -> dict:
    """The `public` block of config.yaml."""
    block = cfg.get('public')
    return block if isinstance(block, dict) else {}


def public_port(cfg: dict) -> int:
    """`public.port` as a whole number, 0 (off) when unset or unreadable."""
    raw = listener_config(cfg).get('port')
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        log.warning('public.port is not a whole number (%r); the public port is off', raw)
        return 0


def public_host(cfg: dict) -> str:
    return str(listener_config(cfg).get('host') or '0.0.0.0').strip() or '0.0.0.0'


def public_url(cfg: dict) -> str:
    """The address people outside the home network reach the public port at (`public.url`, the
    reverse proxy's), with no trailing slash, or ''. Only handed out, never where anything
    listens."""
    return str(listener_config(cfg).get('url') or '').strip().rstrip('/')


def behind_proxy(cfg: dict) -> bool:
    """`public.behind_proxy`: the public port believes its reverse proxy (app/proxy_trust.py)."""
    return bool(listener_config(cfg).get('behind_proxy'))


def service_public(cfg: dict, service: str) -> bool:
    """Whether `service` (one of SERVICES) answers on the public port: its own switch,
    `integrations.<service>.public`. Says nothing about whether the service itself is on. Only
    a real `true` counts: config.yaml is read as YAML 1.2, where `public: no` is the string
    'no', and a string must never put a service on the internet."""
    if service not in SERVICES:
        raise ValueError(f'Unknown public service "{service}"')
    block = (cfg.get('integrations') or {}).get(service)
    return isinstance(block, dict) and block.get('public') is True


def public_services(cfg: dict) -> tuple:
    """The services switched public, in SERVICES order."""
    return tuple(s for s in SERVICES if service_public(cfg, s))


def names(services) -> str:
    """`services` as a sentence names them: "the IPTV output, the MCP server and ChannelBin TV"."""
    from .fmt_utils import join_labels
    return join_labels([SERVICE_NAMES[s] for s in services])


#: How one service stands on the public port (reach()), for the page that owns the service to
#: say in its own words.
REACH_OFF = 'off'             # not switched to answer on the public port
REACH_NO_PORT = 'no-port'     # switched, but no public port is set
REACH_WAITING = 'waiting'     # switched, port set, opens at the next restart
REACH_FAILED = 'failed'       # switched, but the port could not be opened
REACH_NO_URL = 'no-url'       # answering there, but the outside address is not set
REACH_OPEN = 'open'           # answering there, at the outside address
REACH_STATES = (REACH_OFF, REACH_NO_PORT, REACH_WAITING, REACH_FAILED, REACH_NO_URL, REACH_OPEN)


def reach(cfg: dict, service: str) -> dict:
    """{'say': one of REACH_STATES, 'port', 'error', 'url'} for `service`. Config and memory,
    no query."""
    listener = status()
    state = listener['state']
    port = public_port(cfg)
    url = public_url(cfg)
    if not service_public(cfg, service):
        say = REACH_OFF
    elif state == STATE_SERVING:
        say = REACH_OPEN if url else REACH_NO_URL
    elif state == STATE_FAILED:
        say = REACH_FAILED
    elif state == STATE_OFF:
        say = REACH_WAITING if port else REACH_NO_PORT
    else:
        raise ValueError(f'Unknown public port state "{state}"')
    return {'say': say, 'port': listener['port'] or port, 'error': listener['error'], 'url': url}


def port_problem(value, cfg: dict) -> tuple:
    """(why `value` cannot be `public.port` or '', the value as a whole number)."""
    try:
        port = int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 'The public port must be a whole number, or 0 to turn it off.', value
    if port == 0:
        return '', 0
    if port < PUBLIC_PORT_MIN or port > 65535:
        return (f'The public port must be between {PUBLIC_PORT_MIN} and 65535, or 0 to turn it '
                f'off.'), port
    if port == _web_port(cfg):
        return (f'Port {port} is the web UI\'s own. The public port has to be a different one, '
                f'like {SUGGESTED_PUBLIC_PORT}.'), port
    return '', port


class PublicOnly:
    """The WSGI app the public port serves: `flask_app` behind the allowlist. It calls the
    Flask app itself, so `app.wsgi_app` and the proxy decision around it (app/proxy_trust.py,
    which reads PUBLIC_ENVIRON_KEY) still apply."""

    def __init__(self, flask_app):
        self.flask_app = flask_app
        from .output_feed import OWN_LOGO_PATH
        self.own_logo = OWN_LOGO_PATH

    def allowed(self, environ) -> bool:
        from .config import load_config
        # The mtime-cached config: a repeat call is one stat(). Read per request, so a
        # service switched off stops answering here at once.
        services = public_services(load_config())
        if not services:
            return False
        path = environ.get('PATH_INFO') or ''
        if path == self.own_logo:
            return (any(s in services for s in _OWN_LOGO_SERVICES)
                    and environ.get('REQUEST_METHOD', 'GET') in ('GET', 'HEAD'))
        try:
            endpoint, _args = self.flask_app.url_map.bind_to_environ(environ).match()
        except (HTTPException, RequestRedirect):
            # No route, a method the route does not take, or a redirect to a tidier path,
            # which the caller would then follow to somewhere this port does not answer.
            return False
        return any(endpoint in SERVICES[s] for s in services)

    def __call__(self, environ, start_response):
        if not self.allowed(environ):
            start_response('404 NOT FOUND', [('Content-Type', 'text/plain; charset=utf-8'),
                                             ('Content-Length', str(len(_NOT_FOUND)))])
            return [_NOT_FOUND]
        environ[PUBLIC_ENVIRON_KEY] = True
        return self.flask_app(environ, start_response)


def _bind(host: str, port: int):
    """A listening socket on host:port. Bound here rather than by make_server, which prints
    to stderr and exits the whole process when the port is in use."""
    import socket
    from werkzeug.serving import get_sockaddr, select_address_family
    family = select_address_family(host, port)
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(get_sockaddr(host, port, family))
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    return sock


def _web_port(cfg: dict) -> int:
    try:
        return int((cfg.get('flask') or {}).get('port') or 0)
    except (TypeError, ValueError):
        return 0


def _failed(host: str, port: int, why: str) -> dict:
    """Record and log a public port that could not be opened. Caller holds _lock."""
    _status.update(state=STATE_FAILED, host=host, port=port, error=why)
    log.error('The public port %s:%s could not be opened (%s). The web UI is unaffected; '
              'nothing answers on the public port until this is fixed and ChannelBin is '
              'restarted.', host, port, why)
    return dict(_status)


def start(flask_app, cfg: dict) -> dict:
    """Start the public port when one is set. Never raises: a port that cannot be bound is an
    ERROR in the log and a 'failed' status the readiness check reports, and the web UI starts
    regardless. Returns the status."""
    global _server, _thread
    from werkzeug.serving import make_server
    port = public_port(cfg)
    host = public_host(cfg)
    with _lock:
        if _server is not None:
            return dict(_status)
        if not port:
            _status.update(state=STATE_OFF, host='', port=0, error='')
            return dict(_status)
        if port == _web_port(cfg):
            # Bound first, it would leave the web UI unable to open its own port.
            return _failed(host, port, 'it is the web UI\'s own port')
        try:
            sock = _bind(host, port)
        except OSError as exc:
            return _failed(host, port, exc.strerror or str(exc))
        try:
            server = make_server(host, port, PublicOnly(flask_app), threaded=True,
                                 fd=sock.fileno())
        finally:
            # make_server keeps a duplicate of the descriptor.
            sock.close()
        _server = server
        _thread = threading.Thread(target=server.serve_forever, name='public-port',
                                   daemon=True)
        _thread.start()
        _status.update(state=STATE_SERVING, host=host, port=port, error='')
    services = public_services(cfg)
    log.info('Public port listening on %s:%s. It answers %s and nothing else; each service is '
             'switched public on its own, in Settings, Integrations, Public port', host, port,
             names(services) if services else 'no service yet (none is switched public)')
    return dict(_status)


def stop():
    """Stop the public port, if it is serving. Called on shutdown (run.py)."""
    global _server, _thread
    with _lock:
        server, thread = _server, _thread
        _server = _thread = None
        if server is not None:
            _status.update(state=STATE_OFF, error='')
    if server is None:
        return
    server.shutdown()
    server.server_close()
    if thread is not None:
        thread.join(timeout=5)


def status() -> dict:
    """{'state': one of STATES, 'host', 'port', 'error'}."""
    with _lock:
        return dict(_status)


def reset_for_tests():
    stop()
    with _lock:
        _status.update(state=STATE_OFF, host='', port=0, error='')
