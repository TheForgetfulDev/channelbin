"""The MCP server's protocol half: the only module that imports the mcp package.

Imported by app/routes/ai_mcp.py on the first request after the feature is turned on, never at
startup (DESIGN-ai-mcp.md 8, "off means not loaded"). The route has already checked the switch,
the method, the Origin and the key before anything here runs.

Built the way Home Assistant's mcp_server is (DESIGN-ai-mcp.md 5.2 option 4): the SDK's
low-level Server with list-tools and call-tool callbacks, and our own HTTP route on the app's
own port. Each request gets a fresh Server and the SDK's stateless Streamable HTTP handler in
JSON mode, run to completion with asyncio.run() in the Werkzeug request thread. The SDK's
handler answers both protocol eras: the 2025 revisions' initialize handshake, which Claude
Code 2.1.214 still sends, and the 2026-07-28 revision's self-contained requests
(dev/changelog/1811). A notification gets the SDK's 202.

asyncio.run() copies the thread's context into its task, so the tools see Flask's app and
request contexts and db.session as any route does.
"""
import asyncio
import json
import logging

from flask import Response, g, request

import mcp.types as types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from . import mcp_history, mcp_tools
from .database import MCP_CHANGED, MCP_READ, MCP_TOOL_FAILED
from .routes.ai_mcp import error_response
from .version import __version__

log = logging.getLogger(__name__)

#: The longest one exchange may take before the thread is handed back. Every tool is work on the
#: database alone; this is the backstop against anything in the SDK waiting on a stream that
#: never comes, which would otherwise hold a Werkzeug thread for good.
EXCHANGE_TIMEOUT_SECONDS = 60

# Headers of the SDK's answer that Flask sets itself or that mean nothing on a one-shot answer.
_DROP_HEADERS = {'content-length', 'transfer-encoding', 'connection'}


def _text_result(payload: dict) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type='text', text=json.dumps(payload, default=str))],
        structured_content=payload)


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type='text', text=message)],
                                is_error=True)


def build_server(key_scope: str, tools_off=()) -> Server:
    """A fresh Server for one request, listing and calling only what `key_scope` allows and the
    user has not switched off (`tools_off`)."""
    tools = mcp_tools.tools_for(key_scope, tools_off)

    async def list_tools(_ctx, _params):
        return types.ListToolsResult(tools=[
            types.Tool(
                name=tool.name,
                title=tool.title,
                description=tool.description,
                input_schema=tool.input_schema,
                annotations=types.ToolAnnotations(
                    title=tool.title,
                    read_only_hint=tool.read_only,
                    destructive_hint=tool.destructive,
                    idempotent_hint=True if tool.read_only else None,
                    open_world_hint=False),
            )
            for tool in tools])

    async def call_tool(_ctx, params):
        tool = mcp_tools.TOOLS.get(params.name)
        # One answer for "no such tool" and "not allowed": the key never learns what it
        # cannot call.
        if tool is None or not mcp_tools.allowed(tool, key_scope, tools_off):
            log.warning('MCP: refused a call to %r with a %s key', params.name, key_scope)
            told = f'No tool named {params.name!r} is available.'
            mcp_history.record(MCP_TOOL_FAILED, address=request.remote_addr,
                               tool=str(params.name)[:64], detail=told)
            return _error_result(told)
        arguments = dict(params.arguments or {})
        asked = mcp_history.describe_arguments(arguments, mcp_tools.scrubber())
        if not tool.read_only:
            # Set before it runs, so a tool that fails or refuses after a commit still counts as a
            # write. A refusal that wrote nothing costs one spare reconcile
            # (app/routes/output_feed.py::_forget_kept_answers).
            g.mcp_wrote = True
        try:
            payload = tool.run(arguments)
            result = _text_result(payload)
        except (mcp_tools.ToolArgumentError, mcp_tools.ToolUnavailable) as exc:
            told = str(exc)
        except Exception as exc:  # noqa: BLE001 - one tool's defect must reach the log and the client, not the transport
            log.exception('MCP: the %s tool failed', tool.name)
            told = (f'ChannelBin could not answer: {type(exc).__name__}: '
                    f'{mcp_tools.scrubber()(str(exc))}. The details are in its log.')
            if not tool.read_only:
                told += ' It may have made the change before it failed, so look before trying again.'
        else:
            if not tool.read_only and payload['changed']:
                # The protocol names the AI app only when it connects; its User-Agent is what
                # comes with every request.
                log.info('MCP: %s', payload['summary'])
                mcp_history.record(MCP_CHANGED, address=request.remote_addr, tool=tool.name,
                                   client=request.headers.get('User-Agent', ''),
                                   detail=mcp_tools.scrubber()(payload['summary']))
                return result
            if not tool.read_only:
                g.mcp_wrote = False
            mcp_history.record(MCP_READ, address=request.remote_addr, tool=tool.name, detail=asked)
            return result
        mcp_history.record(MCP_TOOL_FAILED, address=request.remote_addr, tool=tool.name,
                           detail=f'{told} Asked: {asked}' if asked else told)
        return _error_result(told)

    return Server('channelbin', version=__version__, title='ChannelBin',
                  instructions=mcp_tools.instructions(tools),
                  on_list_tools=list_tools, on_call_tool=call_tool)


def _asgi_scope() -> dict:
    """The current Flask request as the ASGI scope the SDK's handler reads."""
    headers = [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in request.headers.items()]
    path = request.path
    host, _, port = request.host.partition(':')
    return {
        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
        'method': request.method, 'scheme': request.scheme,
        'path': path, 'raw_path': path.encode('latin-1'), 'query_string': b'', 'root_path': '',
        'headers': headers,
        'server': (host, int(port) if port.isdecimal() else (443 if request.scheme == 'https' else 80)),
        'client': (request.remote_addr or '', 0),
    }


async def _exchange(server: Server, scope: dict, body: bytes) -> list:
    """One request through the SDK's stateless handler; returns the ASGI messages it sent."""
    manager = StreamableHTTPSessionManager(app=server, stateless=True, json_response=True)
    sent = []
    pending = [{'type': 'http.request', 'body': body, 'more_body': False}]

    async def receive():
        if pending:
            return pending.pop()
        # The body is all there is; a stream the handler waits on afterwards never comes,
        # and the timeout around the exchange hands the thread back.
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    async with manager.run():
        await manager.handle_request(scope, receive, send)
    return sent


def respond(key_scope: str, tools_off=()) -> Response:
    """Answer the current request (a POST that passed the route's checks)."""
    body = request.get_data()
    try:
        sent = asyncio.run(asyncio.wait_for(_exchange(build_server(key_scope, tools_off), _asgi_scope(), body),
                                            EXCHANGE_TIMEOUT_SECONDS))
    except TimeoutError:
        log.warning('MCP: an exchange took longer than %s s and was dropped', EXCHANGE_TIMEOUT_SECONDS)
        maybe = (' It may have made the change all the same, so look before trying again.'
                 if g.get('mcp_wrote') else '')
        return error_response(504, f'ChannelBin did not finish answering within '
                                   f'{EXCHANGE_TIMEOUT_SECONDS} seconds.{maybe}')
    start = next((m for m in sent if m['type'] == 'http.response.start'), None)
    if start is None:
        log.error('MCP: the SDK finished an exchange without starting an answer')
        return error_response(500, 'ChannelBin could not answer this request.')
    out = b''.join(m.get('body', b'') for m in sent if m['type'] == 'http.response.body')
    resp = Response(out, status=start['status'])
    for key, value in start.get('headers', []):
        name = key.decode('latin-1')
        if name.lower() not in _DROP_HEADERS:
            resp.headers[name] = value.decode('latin-1')
    return resp

