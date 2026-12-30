"""The MCP server's route: an AI app the user already runs connects here (DESIGN-ai-mcp.md).

Always registered, and imports nothing from the mcp package: the switch is read on every
request, a request while it is off is the same 404 as any unknown URL, and the protocol half
(app/mcp_handler.py, which imports the SDK) is imported on the first request after the switch
goes on. So turning it on needs no restart, turning it off stops it answering at once, and a
ChannelBin that never turns it on never loads the package (DESIGN-ai-mcp.md 8).

Checked in the blueprint's before_request, server-side, on every request and in this order:
the switch, the Origin, a lockout (the public port only), the key and its scope. The key is what protects the route: a bearer
token in the Authorization header checked against integrations.mcp.api_key_hash. The session
cookie is never read, which is why the blueprint is exempt from CSRF (app/__init__.py) and from
the browser password gate (app/auth.py::SELF_GATED_BLUEPRINTS). A page on another site cannot
attach that header without a CORS preflight, and this route never answers one with permission.

On the public port (app/public_listener.py, only while integrations.mcp.public is on) an address
that sends KEY_MAX_FAILURES wrong keys inside the window is locked out, each lockout longer than
its last, with the IPTV output's numbers. It hears the same 401 as a wrong key while it lasts.
At home there is no lockout: an AI app still holding an old key would otherwise stay shut out
after it was given the new one.

Bodies here are JSON-RPC, the protocol's own shape, not the app's {'success': ...} envelope -
deliberate, the consumer is an MCP client.
"""
import json
import logging
import sys
from datetime import timedelta

from flask import Blueprint, Response, abort, g, request

from .. import database as dbm
from .. import mcp_history
from ..auth import FailureTracker, api_key_ok, lockout_key, lockout_words
from ..config import load_config
from ..mcp_tools import SCOPES, tools_off
from ..public_listener import is_public

log = logging.getLogger(__name__)

mcp_bp = Blueprint('mcp', __name__)

MCP_PATH = '/api/mcp'

#: How long a client waits before opening its event stream again. Each one is a key check
#: (about 165 ms of scrypt on the dev box), so a connected client costs one every 5 minutes.
STREAM_RETRY_MS = 300_000

#: JSON-RPC's "server error" range; the protocol defines no code for these refusals.
_REFUSED = -32001

#: Wrong keys from one address on the public port that lock it out, inside the window. The
#: IPTV output's numbers (output_feed.LOGIN_MAX_FAILURES, LOGIN_LOCKOUT_WINDOW), written here
#: so neither optional module imports the other; tests/test_public_port.py holds them equal.
KEY_MAX_FAILURES = 10
KEY_LOCKOUT_WINDOW = timedelta(minutes=15)
key_failures = FailureTracker(KEY_MAX_FAILURES, KEY_LOCKOUT_WINDOW)

#: The History's `detail` for a request refused because its address is locked out.
LOCKED_OUT = 'Locked out'


def error_response(status: int, message: str) -> Response:
    return Response(json.dumps({'jsonrpc': '2.0', 'id': None,
                                'error': {'code': _REFUSED, 'message': message}}),
                    status=status, mimetype='application/json')


def mcp_config(cfg: dict) -> dict:
    return (cfg.get('integrations') or {}).get('mcp') or {}


def _same_origin(origin: str) -> bool:
    """An Origin header, when sent, must name this server as the request reached it. An AI app
    sends none; a browser page on another site sends its own and is refused. Not a defense
    against DNS rebinding, where the attacker's name is in both Origin and Host - the key is
    what stops that, so no mode of this route may ever go without one."""
    return origin.rstrip('/').lower() == f'{request.scheme}://{request.host}'.lower()


def _bearer_token() -> str:
    kind, _, token = (request.headers.get('Authorization') or '').partition(' ')
    return token.strip() if kind.lower() == 'bearer' else ''


@mcp_bp.before_request
def _gate():
    """Deny by default for every route on this blueprint, present or added later -
    SELF_GATED_BLUEPRINTS trusts this gate completely."""
    cfg = mcp_config(load_config())
    if not cfg.get('enabled'):
        abort(404)
    origin = request.headers.get('Origin')
    if origin is not None and not _same_origin(origin):
        log.warning('MCP: refused a request from origin %r', origin)
        mcp_history.record(dbm.MCP_REFUSED_ORIGIN, address=request.remote_addr,
                           detail=origin[:200])
        return error_response(403, 'Requests from another site are not accepted.')
    public = is_public(request)
    address = request.remote_addr or 'unknown'
    # Before the key is looked at, so a right key is refused too until the lockout ends, and
    # a locked-out address costs no scrypt.
    if public and key_failures.check_lockout(address) is not None:
        mcp_history.record(dbm.MCP_REFUSED_KEY, address=request.remote_addr, detail=LOCKED_OUT)
        return _refused_key()
    token = _bearer_token()
    if not api_key_ok(cfg, token):
        # The History tells the two apart: an AI app sending none is set up wrong, one sending
        # a wrong one has an old key. The AI app hears one answer for both.
        mcp_history.record(dbm.MCP_REFUSED_KEY, address=request.remote_addr,
                           detail='Wrong key' if token else 'No key sent')
        if public:
            _wrong_key(address)
        return _refused_key()
    scope = cfg.get('api_key_scope')
    if scope not in SCOPES:
        log.error('MCP: integrations.mcp.api_key_scope is %r, which is none of %s; every '
                  'request is refused until it is one of them', scope, ', '.join(SCOPES))
        return error_response(403, 'The API key\'s scope is not set correctly in ChannelBin.')
    g.mcp_key_scope = scope
    g.mcp_tools_off = tools_off(cfg)
    g.mcp_wrote = False    # app/mcp_handler.py sets it when a tool changes something
    return None


def _refused_key() -> Response:
    """One answer for a missing key, a wrong one, no key stored and a locked-out address - the
    login gate's precedent (app/routes/auth.py)."""
    resp = error_response(401, 'Invalid or missing API key.')
    resp.headers['WWW-Authenticate'] = 'Bearer realm="ChannelBin"'
    return resp


def _wrong_key(address: str):
    """Count a wrong key on the public port against `address`, and log the lockout it trips."""
    if key_failures.record_failure(address):
        found = key_failures.lockout(address)
        log.warning('MCP: %s is locked out of the public port for %s after %d wrong keys. Each '
                    'lockout of one address is longer than its last; a restart ends them all.',
                    lockout_key(address), lockout_words(found) if found else 'a moment',
                    KEY_MAX_FAILURES)


@mcp_bp.route(MCP_PATH, methods=['GET', 'POST', 'DELETE'])
def endpoint():
    if request.method == 'GET':
        # The stream a client opens for messages the server starts. This server never starts
        # one, so it answers with an empty stream that asks the client to come back in
        # STREAM_RETRY_MS. Not a 405, though the spec allows one: Claude Code 2.1.214 never
        # lists the tools after a 405 (3 runs of 3), and goes on every time after this
        # (dev/changelog/1811). Never handed to the SDK, whose stateless GET waits for good.
        return Response(f'retry: {STREAM_RETRY_MS}\n\n', status=200, mimetype='text/event-stream',
                        headers={'Cache-Control': 'no-store'})
    if request.method != 'POST':
        # Stateless: there is no session for a DELETE to end.
        resp = error_response(405, 'This MCP server has no session to end.')
        resp.headers['Allow'] = 'GET, POST'
        return resp
    first_load = 'app.mcp_handler' not in sys.modules
    try:
        from .. import mcp_handler
    except ImportError as exc:
        # Only a missing package is "not installed". Anything else - a module the SDK moved in
        # a later 2.x, a broken import of our own - is logged with its traceback and named as a
        # failure to load, never mistaken for a missing install.
        if isinstance(exc, ModuleNotFoundError) and exc.name == 'mcp':
            log.error('MCP: the server is on, but the mcp package is not installed. Install '
                      'requirements.txt and restart ChannelBin.')
            mcp_history.record(dbm.MCP_LOAD_FAILED, address=request.remote_addr,
                               detail='The mcp package is not installed. Install '
                                      'requirements.txt and restart ChannelBin.')
            return error_response(503, 'ChannelBin\'s MCP support is not installed.')
        log.exception('MCP: the server is on, but its code could not be loaded')
        mcp_history.record(dbm.MCP_LOAD_FAILED, address=request.remote_addr,
                           detail=f'{exc}. The details are in ChannelBin\'s log.')
        return error_response(503, f'ChannelBin\'s MCP support could not be loaded: {exc}. '
                                   'The details are in its log.')
    if first_load:
        mcp_history.record(dbm.MCP_LOADED, address=request.remote_addr)
    resp = mcp_handler.respond(g.mcp_key_scope, g.mcp_tools_off)
    _note_connect(resp)
    return resp


def _note_connect(resp):
    """An `initialize` the SDK answered is an AI app opening a connection and naming itself
    (clientInfo), which the History shows; nothing after it in the protocol carries the name.
    Read from the body the SDK was handed, and never trusted for anything but the line."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get('method') != 'initialize':
        return
    answer = resp.get_json(silent=True) if resp.status_code == 200 else None
    if not isinstance(answer, dict) or 'result' not in answer:
        return
    info = (body.get('params') or {}).get('clientInfo') or {}
    name = ' '.join(str(info.get(k) or '').strip() for k in ('name', 'version')).strip()
    mcp_history.record(dbm.MCP_CONNECTED, address=request.remote_addr, client=name[:100])
