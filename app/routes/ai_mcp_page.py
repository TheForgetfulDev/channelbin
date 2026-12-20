"""The AI MCP page under Setup (templates/ai_mcp.html, mockup 70, dev/changelog/1815): turn the
MCP server on and off, generate its key, the details each AI app needs, the History, and what an
AI app can read.

An ordinary page on the browser session, CSRF-protected like every other one, and never part of
the self-gated route the AI apps use (app/routes/ai_mcp.py). The switch and the key are checked
here, not only on the page; every write goes through save_config() under config_write_lock, and
its History line is written after the save, by app/mcp_history.py.
"""
import logging
import sys

from flask import Blueprint, jsonify, render_template, request, url_for

from .. import database as dbm
from .. import history_filter, mcp_history, mcp_tools, output_feed_view, public_listener
from ..auth import new_api_key
from ..config import config_write_lock, load_config, load_for_edit, save_config, set_nested
from .ai_mcp import KEY_MAX_FAILURES, MCP_PATH, mcp_config

log = logging.getLogger(__name__)

ai_mcp_page_bp = Blueprint('ai_mcp_page', __name__)

#: Where a snippet puts the key while ChannelBin cannot: it keeps only the hash, so the key is
#: filled in only on the page that generated it (static/js/ai-mcp.js).
KEY_PLACEHOLDER = 'PASTE-YOUR-KEY'

#: The page's tabs, each its own address (?tab=); the first is the one a bare address opens.
TABS = ('connect', 'history', 'reads', 'settings')


#: What the Connect card says about reaching the MCP server from outside the home network
#: (outside()), one per case, each drawn by its own branch in templates/ai_mcp.html.
OUTSIDE_OFF = 'off'             # not switched to answer on the public port
OUTSIDE_NO_PORT = 'no-port'     # switched, but no public port is set
OUTSIDE_WAITING = 'waiting'     # switched, port set, opens at the next restart
OUTSIDE_FAILED = 'failed'       # switched, but the port could not be opened
OUTSIDE_NO_URL = 'no-url'       # answering there, but the outside address is not set
OUTSIDE_OPEN = 'open'           # answering there, at the outside address
OUTSIDE_STATES = (OUTSIDE_OFF, OUTSIDE_NO_PORT, OUTSIDE_WAITING, OUTSIDE_FAILED, OUTSIDE_NO_URL,
                  OUTSIDE_OPEN)


def outside(cfg: dict) -> dict:
    """The public port as the MCP server sees it (app/public_listener.py): `say` is one of
    OUTSIDE_STATES. Config and memory, no query."""
    listener = public_listener.status()
    state = listener['state']
    port = public_listener.public_port(cfg)
    url = public_listener.public_url(cfg)
    if not public_listener.service_public(cfg, public_listener.SERVICE_MCP):
        say = OUTSIDE_OFF
    elif state == public_listener.STATE_SERVING:
        say = OUTSIDE_OPEN if url else OUTSIDE_NO_URL
    elif state == public_listener.STATE_FAILED:
        say = OUTSIDE_FAILED
    elif state == public_listener.STATE_OFF:
        say = OUTSIDE_WAITING if port else OUTSIDE_NO_PORT
    else:
        raise ValueError(f'Unknown public port state "{state}"')
    return {'say': say, 'states': dict(zip((s.replace('-', '_') for s in OUTSIDE_STATES),
                                           OUTSIDE_STATES)),
            'port': listener['port'] or port, 'error': listener['error'],
            'url': f'{url}{MCP_PATH}' if url else '', 'tries': KEY_MAX_FAILURES}


def _untried(app):
    return f'Written from {app}\'s own instructions. Not yet tried with ChannelBin.'


def clients(url: str) -> list:
    """One tab per AI app DESIGN-ai-mcp.md 4 says reaches a home-network address. `snippet` is a
    file or command to paste; `rows` are fields to type. Only Claude Code has been run against
    ChannelBin (dev/changelog/1811); every other tab says it has not."""
    key = KEY_PLACEHOLDER
    header_json = '{ "Authorization": "Bearer ' + key + '" }'
    return [
        {'id': 'claude-code', 'name': 'Claude Code',
         'note': 'Run this in a terminal on the computer you use Claude Code on. Add --scope user '
                 'to have ChannelBin in every project, not just this folder. Then type /mcp in '
                 'Claude Code to see that it connected.',
         'snippet': f'claude mcp add --transport http channelbin {url} --header "Authorization: Bearer {key}"',
         'tried': 'Tried with Claude Code 2.1.'},
        {'id': 'claude-desktop', 'name': 'Claude Desktop',
         'note': 'Claude Desktop reaches an address on your home network through a small helper, '
                 'mcp-remote, which needs Node.js on the same computer. In Claude Desktop open '
                 'Settings, Developer, Edit Config, add this to the file, save it and restart '
                 'Claude Desktop.',
         'snippet': ('{\n  "mcpServers": {\n    "channelbin": {\n      "command": "npx",\n'
                     f'      "args": ["mcp-remote", "{url}", "--allow-http",\n'
                     '               "--header", "Authorization:${CHANNELBIN_AUTH}"],\n'
                     f'      "env": {{ "CHANNELBIN_AUTH": "Bearer {key}" }}\n    }}\n  }}\n}}'),
         'tried': _untried('mcp-remote')},
        {'id': 'gemini', 'name': 'Gemini CLI',
         'note': 'Add this to ~/.gemini/settings.json, or to .gemini/settings.json in one '
                 'project\'s folder for that project only.',
         'snippet': ('{\n  "mcpServers": {\n    "channelbin": {\n'
                     f'      "httpUrl": "{url}",\n      "headers": {header_json}\n    }}\n  }}\n}}'),
         'tried': _untried('Gemini CLI')},
        {'id': 'lmstudio', 'name': 'LM Studio',
         'note': 'Needs LM Studio 0.3.17 or later. Open the Program tab, then Install, Edit '
                 'mcp.json, and add this.',
         'snippet': ('{\n  "mcpServers": {\n    "channelbin": {\n'
                     f'      "url": "{url}",\n      "headers": {header_json}\n    }}\n  }}\n}}'),
         'tried': _untried('LM Studio')},
        {'id': 'openwebui', 'name': 'Open WebUI',
         'note': 'Needs Open WebUI 0.6.31 or later. Open the Admin Panel, then Settings, External '
                 'Tools, and add a connection with these. Open WebUI\'s own server makes the '
                 'connection, so the address has to work from the computer Open WebUI runs on.',
         'rows': [('Type', 'MCP (Streamable HTTP)'), ('URL', url), ('Auth', 'Bearer'), ('Key', key)],
         'tried': _untried('Open WebUI')},
        {'id': 'other', 'name': 'Other apps',
         'note': 'Any AI app that connects to MCP servers over HTTP ("Streamable HTTP") and lets '
                 'you add a header.',
         'rows': [('Address', url), ('Header', f'Authorization: Bearer {key}')],
         'tried': ''},
    ]


def _state(mcp_cfg: dict) -> dict:
    has_key = bool((mcp_cfg.get('api_key_hash') or '').strip())
    return {'has_key': has_key, 'on': has_key and bool(mcp_cfg.get('enabled'))}


@ai_mcp_page_bp.route('/ai-mcp')
def page():
    cfg = load_config()
    mcp_cfg = mcp_config(cfg)
    state = _state(mcp_cfg)
    where = output_feed_view.address(cfg, request.host_url)
    hist = history_filter.pick(request.args.get('hist'), mcp_history.FILTERS)

    def _url(key, shown=None):
        return url_for('ai_mcp_page.page', hist=(key if key != history_filter.ALL else None),
                       shown=shown, tab='history')
    every = mcp_history.lines()
    chips, kept = history_filter.apply(every, mcp_history.bucket_of,
                                       mcp_history.FILTERS, hist, _url)
    page_size = mcp_history.PAGE
    shown = max(page_size, min(request.args.get('shown', page_size, type=int) or page_size,
                               len(kept) or page_size))
    scope = mcp_cfg.get('api_key_scope')
    last = mcp_history.last_request()
    loaded = 'app.mcp_handler' in sys.modules
    load = mcp_history.last_load() if state['on'] and not loaded else None
    # A history link or its Show more opens History; a bare address opens Connect an app.
    tab = request.args.get('tab')
    if tab not in TABS:
        tab = 'history' if request.args.get('hist') or request.args.get('shown') else 'connect'
    return render_template(
        'ai_mcp.html', **state, tab=tab, summary=mcp_history.summary(), history_all=mcp_history.total(),
        # The package is imported by the first request after the switch went on, and stays
        # until the process ends: that is what the off banner's memory line is about.
        loaded=loaded,
        # Two ways it is on and still answers nothing; each says so above the On bar.
        bad_scope=scope if state['on'] and scope not in mcp_tools.SCOPES else None,
        load_failed=load if load is not None and load.kind == dbm.MCP_LOAD_FAILED else None,
        memory_mb=mcp_history.LOADED_MEMORY_MB,
        address=where, address_states={'set': output_feed_view.ADDRESS_SET,
                                       'localhost': output_feed_view.ADDRESS_LOCALHOST},
        clients=clients(where['base'] + MCP_PATH), placeholder=KEY_PLACEHOLDER,
        outside=outside(cfg),
        last=last, last_words=_last_words(last),
        refusals=mcp_history.recent_key_refusals() if state['on'] else None,
        chips=chips, history=kept[:shown], history_total=len(kept),
        history_more=max(0, len(kept) - shown), history_page=page_size,
        history_more_url=_url(hist, shown + page_size), keep_days=mcp_history.KEEP_DAYS,
        history_unreached=max(0, mcp_history.total() - mcp_history.MAX_ROWS),
        history_max=mcp_history.MAX_ROWS,
        tools=mcp_tools.tools_for(scope if scope in mcp_tools.SCOPES else mcp_tools.SCOPE_READ))


def _last_words(row) -> str:
    """The On bar's account of the newest request, after "Last request <when>, from <address>"."""
    if row is None:
        return ''
    if row.kind == dbm.MCP_READ:
        return f'it read {mcp_history.describe(row)["what"][len("Read "):]}.'
    if row.kind == dbm.MCP_CONNECTED:
        return 'it connected.'
    if row.kind == dbm.MCP_TOOL_FAILED:
        return f'{mcp_history.describe(row)["what"]}.'
    if row.kind == dbm.MCP_REFUSED_KEY:
        return f'it was refused: {(row.detail or "wrong key").lower()}.'
    if row.kind == dbm.MCP_REFUSED_ORIGIN:
        return 'it was refused: sent from another website.'
    if row.kind == dbm.MCP_LOAD_FAILED:
        return 'it was refused: the MCP code could not load.'
    log.warning('MCP: last request %s has kind %r, which the On bar does not describe', row.id, row.kind)
    return ''


def _save(enabled=None, key_hash=None):
    """Write the switch and/or the key hash, under the lock across the whole read-modify-write.
    Returns the section as it was before."""
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        before = dict(mcp_config(cfg))
        if key_hash is not None:
            set_nested(file_cfg, 'integrations.mcp.api_key_hash', key_hash)
        if enabled is not None:
            set_nested(file_cfg, 'integrations.mcp.enabled', enabled)
        save_config(file_cfg)
    return before


@ai_mcp_page_bp.route('/api/ai-mcp/key', methods=['POST'])
def generate_key():
    """Generate the key, or a new one in place of the last. The key is in this answer and
    nowhere else, ever: only its hash is saved."""
    key, key_hash = new_api_key()
    before = _save(key_hash=key_hash)
    replaced = bool((before.get('api_key_hash') or '').strip())
    log.info('AI MCP: a %s was generated', 'new key' if replaced else 'key')
    mcp_history.record(dbm.MCP_KEY_REPLACED if replaced else dbm.MCP_KEY_GENERATED,
                       address=request.remote_addr)
    return jsonify({'success': True, 'key': key, 'replaced': replaced})


@ai_mcp_page_bp.route('/api/ai-mcp/key', methods=['DELETE'])
def delete_key():
    """Delete the key and turn the server off in the same save: with no key nothing could get
    in anyway, and a later key must not find it already on."""
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        before = dict(mcp_config(cfg))
        if not (before.get('api_key_hash') or '').strip():
            return jsonify({'error': 'There is no key to delete.'}), 409
        set_nested(file_cfg, 'integrations.mcp.api_key_hash', '')
        set_nested(file_cfg, 'integrations.mcp.enabled', False)
        save_config(file_cfg)
    log.info('AI MCP: the key was deleted and the server turned off')
    if before.get('enabled'):
        mcp_history.record(dbm.MCP_TURNED_OFF, address=request.remote_addr)
    mcp_history.record(dbm.MCP_KEY_DELETED, address=request.remote_addr)
    return jsonify({'success': True})


@ai_mcp_page_bp.route('/api/ai-mcp/power', methods=['POST'])
def power():
    on = bool((request.get_json(silent=True) or {}).get('on'))
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        before = dict(mcp_config(cfg))
        if on and not (before.get('api_key_hash') or '').strip():
            return jsonify({'error': 'Generate a key before turning AI MCP on.'}), 400
        if bool(before.get('enabled')) != on:
            set_nested(file_cfg, 'integrations.mcp.enabled', on)
            save_config(file_cfg)
    if bool(before.get('enabled')) != on:
        log.info('AI MCP: turned %s', 'on' if on else 'off')
        mcp_history.record(dbm.MCP_TURNED_ON if on else dbm.MCP_TURNED_OFF,
                           address=request.remote_addr)
    return jsonify({'success': True, 'on': on})
