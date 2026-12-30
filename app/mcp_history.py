"""The AI MCP page's History: what AI apps asked the MCP server for, what it refused and why,
and what was changed on the page (templates/ai_mcp.html, dev/changelog/1815).

record() is the only writer of mcp_events. It never raises into its caller: a History that
cannot be written must not refuse an AI app's request or a change on the page, so a failed
write is a WARNING in the log and nothing more. A run of refusals from one address for one
reason is one row with a count, so a stranger guessing keys adds one row per REFUSAL_RUN_GAP,
not one per guess. Every write also drops rows older than KEEP_DAYS, one indexed DELETE that
usually removes nothing.

The rest turns rows into what the page shows, with no query per row.
"""
import logging
from datetime import datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from . import db
from . import database as dbm
from . import history_filter
from .db_utils import retry_on_locked

log = logging.getLogger(__name__)

KEEP_DAYS = 30
REFUSAL_RUN_GAP = timedelta(minutes=10)
#: The newest rows the page reads; the History shows PAGE of them, then more on request, and
#: says when older ones are kept that it does not reach.
MAX_ROWS = 1000
PAGE = 12
#: What the mcp package added to ChannelBin's memory once loaded, measured (dev/changelog/1811).
LOADED_MEMORY_MB = 40

ARGUMENTS_MAX = 300
ARGUMENT_VALUE_MAX = 60

REQUESTS = 'requests'
PROBLEMS = 'problems'
CHANGES = 'changes'
FILTERS = (
    (history_filter.ALL, 'All'),
    (PROBLEMS, 'Problems'),
    (REQUESTS, 'Requests'),
    (CHANGES, 'Changes'),
)
BUCKETS = {
    dbm.MCP_CONNECTED: REQUESTS, dbm.MCP_READ: REQUESTS, dbm.MCP_LOADED: REQUESTS,
    dbm.MCP_TOOL_FAILED: PROBLEMS, dbm.MCP_LOAD_FAILED: PROBLEMS,
    dbm.MCP_REFUSED_KEY: PROBLEMS, dbm.MCP_REFUSED_ORIGIN: PROBLEMS,
    dbm.MCP_TURNED_ON: CHANGES, dbm.MCP_TURNED_OFF: CHANGES, dbm.MCP_KEY_GENERATED: CHANGES,
    dbm.MCP_KEY_REPLACED: CHANGES, dbm.MCP_KEY_DELETED: CHANGES, dbm.MCP_CHANGED: CHANGES,
    dbm.MCP_CHANGES_ON: CHANGES, dbm.MCP_CHANGES_OFF: CHANGES,
    dbm.MCP_TOOL_ON: CHANGES, dbm.MCP_TOOL_OFF: CHANGES,
}
#: What an AI app sent, for the On bar's "last request".
REQUEST_KINDS = (dbm.MCP_CONNECTED, dbm.MCP_READ, dbm.MCP_CHANGED, dbm.MCP_TOOL_FAILED, dbm.MCP_REFUSED_KEY,
                 dbm.MCP_REFUSED_ORIGIN, dbm.MCP_LOAD_FAILED)
#: Counted into one row per run, keyed on the address and `detail`. A refused Origin is keyed on
#: the address alone, since the sender picks the Origin and could otherwise add a row a request.
_COUNTED = (dbm.MCP_REFUSED_KEY, dbm.MCP_REFUSED_ORIGIN, dbm.MCP_LOAD_FAILED)


def record(kind: str, *, address: str = '', client: str = '', tool: str = '',
           detail: str = '') -> None:
    if kind not in dbm.MCP_EVENT_KINDS:
        raise ValueError(f'not an MCP event kind: {kind!r}')
    address = (address or '')[:64]

    @retry_on_locked()
    def _write():
        now = datetime.utcnow()
        last = None
        if kind in _COUNTED:
            # Re-read inside the retried unit: a rolled-back session forgets the bump.
            q = dbm.McpEvent.query.filter_by(kind=kind, address=address)
            if kind != dbm.MCP_REFUSED_ORIGIN:
                q = q.filter_by(detail=detail)
            last = (q.filter(dbm.McpEvent.at >= now - REFUSAL_RUN_GAP)
                    .order_by(dbm.McpEvent.at.desc()).first())
        if last is not None:
            last.at = max(last.at, now)
            last.count += 1
            last.detail = detail or last.detail
        else:
            db.session.add(dbm.McpEvent(kind=kind, at=now, first_at=now, address=address,
                                        client=(client or '')[:100], tool=(tool or '')[:64],
                                        detail=detail or '', count=1))
        dbm.McpEvent.query.filter(
            dbm.McpEvent.at < now - timedelta(days=KEEP_DAYS)).delete(synchronize_session=False)
        db.session.commit()

    try:
        _write()
    except SQLAlchemyError as exc:
        db.session.rollback()
        log.warning('MCP: could not write a %s line to the AI MCP page\'s History: %s', kind, exc)


def describe_arguments(arguments: dict, scrub) -> str:
    """What a tool was asked, short: `name: value` pairs as the AI app sent them."""
    parts = []
    for name, value in (arguments or {}).items():
        text = value if isinstance(value, str) else repr(value)
        if len(text) > ARGUMENT_VALUE_MAX:
            text = text[:ARGUMENT_VALUE_MAX - 3] + '...'
        parts.append(f'{name}: {text}')
    out = scrub(', '.join(parts))
    return out if len(out) <= ARGUMENTS_MAX else out[:ARGUMENTS_MAX - 3] + '...'


# --- the page ----------------------------------------------------------------------------

def _tool_title(name: str) -> str:
    from .mcp_tools import TOOLS
    tool = TOOLS.get(name)
    return tool.title if tool else name


#: What to do about each kind of key refusal (`detail` as the route records it).
KEY_REFUSAL_HELP = {
    'No key sent': ('It sent no key. Its MCP settings need the Authorization header with your '
                    'key, as the details on this page show.'),
    # app/routes/ai_mcp.py::LOCKED_OUT, the public port's lockout after wrong keys.
    'Locked out': ('Its address sent too many wrong keys on the public port, so every request '
                   'from it is refused for a while, even with the right key. Each lockout of one '
                   'address is longer than its last, and restarting ChannelBin ends them all.'),
}


def _times(n: int) -> str:
    return '' if n <= 1 else f', {n} times'


def describe(row) -> dict:
    """One History line: its sentence, the line under it, where it came from, and a badge for a
    problem. Every kind is named; an unknown one says so rather than passing for another."""
    from .mcp_tools import TOOLS
    page_from = f'This page, {row.address}' if row.address else 'This page'
    badge = None
    detail = row.detail
    source = row.address
    if row.kind == dbm.MCP_CONNECTED:
        what = f'{row.client} connected' if row.client else 'An AI app connected'
    elif row.kind == dbm.MCP_READ:
        tool = TOOLS.get(row.tool)
        # A tool that makes changes, asked in a way that changed nothing (a delete it had yet to confirm).
        what = (f'Read {_tool_title(row.tool)}' if tool is None or tool.read_only
                else f'{tool.title}: asked, and nothing was changed')
    elif row.kind == dbm.MCP_CHANGED:
        what = _tool_title(row.tool)
        source = f'{row.client}, {row.address}' if row.client else row.address
    elif row.kind == dbm.MCP_TOOL_FAILED:
        what = f'{_tool_title(row.tool)} did not answer'
        badge = ('Error', 'b-warn')
    elif row.kind == dbm.MCP_LOADED:
        what = 'The MCP code loaded'
        detail = (f'About {LOADED_MEMORY_MB} MB of memory, held until ChannelBin restarts. '
                  'This happens once, on the first request after it is turned on.')
        source = 'ChannelBin'
    elif row.kind == dbm.MCP_LOAD_FAILED:
        what = 'The MCP code could not load' + _times(row.count)
        badge = ('Error', 'b-warn')
    elif row.kind == dbm.MCP_REFUSED_KEY:
        what = (row.detail or 'Wrong key') + _times(row.count)
        detail = (KEY_REFUSAL_HELP.get(row.detail)
                  or 'Its key is not the current one. An AI app with an old key does this '
                     'until it is given the new one.')
        badge = ('Refused', 'b-fail')
    elif row.kind == dbm.MCP_REFUSED_ORIGIN:
        what = 'Sent from another website' + _times(row.count)
        detail = (f'Origin {row.detail}. A web page tried to reach ChannelBin; an AI app '
                  'sends no Origin.')
        badge = ('Refused', 'b-fail')
    elif row.kind == dbm.MCP_TURNED_ON:
        what, source = 'Turned on', page_from
    elif row.kind == dbm.MCP_TURNED_OFF:
        what, source = 'Turned off', page_from
    elif row.kind == dbm.MCP_KEY_GENERATED:
        what, source = 'Key generated', page_from
    elif row.kind == dbm.MCP_KEY_REPLACED:
        what, source = 'New key generated', page_from
        detail = 'The old key stopped working.'
    elif row.kind == dbm.MCP_KEY_DELETED:
        what, source = 'Key deleted', page_from
    elif row.kind == dbm.MCP_CHANGES_ON:
        what, source = 'AI apps may make changes', page_from
    elif row.kind == dbm.MCP_CHANGES_OFF:
        what, source = 'AI apps may no longer make changes', page_from
    elif row.kind == dbm.MCP_TOOL_ON:
        what, source = f'Allowed: {_tool_title(row.tool)}', page_from
    elif row.kind == dbm.MCP_TOOL_OFF:
        what, source = f'No longer allowed: {_tool_title(row.tool)}', page_from
    else:
        log.warning('MCP: History line %s has an unknown kind %r', row.id, row.kind)
        what = f'Unknown entry ({row.kind})'
    return {'at': row.at, 'first_at': row.first_at, 'count': row.count, 'what': what,
            'detail': detail, 'source': source, 'badge': badge, 'kind': row.kind,
            'bucket': BUCKETS.get(row.kind)}


def bucket_of(line: dict):
    return BUCKETS.get(line['kind'])


def lines() -> list:
    rows = (dbm.McpEvent.query.order_by(dbm.McpEvent.at.desc(), dbm.McpEvent.id.desc())
            .limit(MAX_ROWS).all())
    return [describe(r) for r in rows]


def summary(now=None) -> dict:
    """The big numbers over the whole kept History, not the page's newest MAX_ROWS lines:
    requests an AI app made (a load of the MCP code is not one), requests refused or that
    could not load, and when the key was last generated (None when its line has aged out)."""
    now = now or datetime.utcnow()
    since = now - timedelta(days=KEEP_DAYS)

    def _sum(kinds):
        return (db.session.query(db.func.coalesce(db.func.sum(dbm.McpEvent.count), 0))
                .filter(dbm.McpEvent.kind.in_(kinds), dbm.McpEvent.at >= since).scalar())
    made = (db.session.query(db.func.max(dbm.McpEvent.at))
            .filter(dbm.McpEvent.kind.in_((dbm.MCP_KEY_GENERATED, dbm.MCP_KEY_REPLACED))).scalar())
    return {'requests': _sum((dbm.MCP_CONNECTED, dbm.MCP_READ, dbm.MCP_CHANGED, dbm.MCP_TOOL_FAILED)),
            'refused': _sum(_COUNTED), 'key_made': made}


def total() -> int:
    return dbm.McpEvent.query.count()


def last_load():
    """The newest load of the mcp package, worked or not, or None."""
    return (dbm.McpEvent.query.filter(dbm.McpEvent.kind.in_((dbm.MCP_LOADED, dbm.MCP_LOAD_FAILED)))
            .order_by(dbm.McpEvent.at.desc(), dbm.McpEvent.id.desc()).first())


def last_request():
    """The newest thing an AI app sent, refused or not, or None."""
    return (dbm.McpEvent.query.filter(dbm.McpEvent.kind.in_(REQUEST_KINDS))
            .order_by(dbm.McpEvent.at.desc(), dbm.McpEvent.id.desc()).first())


def recent_key_refusals(now=None) -> dict | None:
    """Wrong or missing keys in the last hour: how many, and the newest's time and address."""
    now = now or datetime.utcnow()
    rows = (dbm.McpEvent.query.filter(dbm.McpEvent.kind == dbm.MCP_REFUSED_KEY,
                                      dbm.McpEvent.at >= now - timedelta(hours=1))
            .order_by(dbm.McpEvent.at.desc()).all())
    if not rows:
        return None
    return {'count': sum(r.count for r in rows), 'at': rows[0].at, 'address': rows[0].address}
