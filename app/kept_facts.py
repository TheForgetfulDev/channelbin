"""An answer about the whole library, kept until a write changes what it was read from.

Some numbers a page shows are counts over every channel or every guide entry: how many of
each account's channels have guide data, how many entries the guide holds. Counting them
again for every page load made Home and the Accounts list wait on a scan of 298,000 channel
rows each time, although the answer only changes when a sync, an import or a delete writes
those tables (dev/changelog/2097).

    counts = kept_facts.kept('epg_match_counts', read, reads=('epg_entries', 'channels.epg_channel_id'),
                             max_age=300, key=tuple(account_ids))

`reads` names what `read()` looks at. `'table'` is every row and column of it: any INSERT,
DELETE or UPDATE there makes the answer old. `'table.column'` is the table's rows and that
one column: an INSERT or a DELETE makes the answer old, and so does an UPDATE that sets the
column, while an UPDATE of its other columns does not (a health check writes a channel's
score all night and changes nothing a guide count reads).

How a write is seen: every statement SQLAlchemy sends is looked at as it runs
(`watch(engine)`, on both pools), so no writer has to remember to say it wrote, and a new
one is covered the day it is added. A write made on a raw DBAPI connection is not seen;
none in `app/` touches a table a kept answer reads, and one that came to would call
`changed()`.

Three rules a future editor must keep:

* **An answer is only kept as of the moment its reader's transaction began.** A reader that
  began before a commit does not see it, and would otherwise store the old answer after
  the write was counted. `_BEGAN` is the tick at the connection's begin, and an answer is
  good only while nothing it reads has a later tick.
* **A write counts twice: when its statement runs and when its transaction is known to
  have ended** (the connection begins again, rolls back or goes back to its pool). The
  first makes a request that has flushed and not committed read its own rows; the second
  drops an answer some other reader took between the statement and the commit.
* **`max_age` is not optional.** It is the limit on a miss of everything above, and it is
  what moves an answer that depends on the clock.

What `read()` returns must be plain data (numbers, strings, dicts and lists of them), never
an ORM row: it outlives the session that read it. Each caller gets its own copy.
"""
import copy
import logging
import re
import threading
import time

from sqlalchemy import event as sa_event

log = logging.getLogger(__name__)

_lock = threading.Lock()
_tick = 0
#: {'table' or 'table.column' or 'table.*': the tick of the last write to it}
_written = {}
#: {(database file, name, key): (value, as_of tick, stored at (monotonic))}
_answers = {}

_BEGAN = 'kept_facts_began'
_OPEN = 'kept_facts_open'

#: Named by a write whose table could not be read from its text: every answer goes old.
_EVERYTHING = '*'

_NAME = r'(?:["`\[]?\w+["`\]]?\.)?["`\[]?(\w+)["`\]]?'
_INSERT = re.compile(r'(?:INSERT(?:\s+OR\s+\w+)?|REPLACE)\s+INTO\s+' + _NAME, re.I)
_DELETE = re.compile(r'DELETE\s+FROM\s+' + _NAME, re.I)
_UPDATE = re.compile(r'UPDATE(?:\s+OR\s+\w+)?\s+' + _NAME + r'(?:\s+AS\s+\w+)?\s+SET\s+(.*)', re.I | re.S)
_ASSIGNED = re.compile(r'["`\[]?(\w+)["`\]]?\s*=')
_TUPLE_ASSIGNED = re.compile(r'\)\s*=')
_FIRST_WORD = re.compile(r'\s*(\w+)')


def _writes_of(statement: str) -> list:
    """The `_written` keys a statement moves, [] for one that writes no rows. An INSERT or a
    DELETE names its table. An UPDATE names its table's `.*` and every name before an `=`
    from its SET to its end: the WHERE's names come too, which costs an answer read again
    and never one kept too long; a `(a, b) = (...)` assignment names the whole table. A
    statement that opens with WITH is searched whole, and a write whose table cannot be read
    names everything."""
    first = _FIRST_WORD.match(statement)
    word = first.group(1).upper() if first else ''
    if word in ('INSERT', 'REPLACE'):
        m = _INSERT.match(statement, first.start(1))
        return [m.group(1)] if m else [_EVERYTHING]
    if word == 'DELETE':
        m = _DELETE.match(statement, first.start(1))
        return [m.group(1)] if m else [_EVERYTHING]
    if word == 'UPDATE':
        m = _UPDATE.match(statement, first.start(1))
        if not m:
            return [_EVERYTHING]
        table, rest = m.group(1), m.group(2)
        columns = _ASSIGNED.findall(rest)
        if not columns or _TUPLE_ASSIGNED.search(rest):
            return [table]
        return [f'{table}.*'] + [f'{table}.{c}' for c in dict.fromkeys(columns)]
    if word == 'WITH':
        out = []
        for pattern in (_INSERT, _DELETE):
            out += [m.group(1) for m in pattern.finditer(statement)]
        # A table one of these updates is named whole: which SET is its is not worked out.
        out += [m.group(1) for m in _UPDATE.finditer(statement)]
        return out
    return []


def _mark(keys):
    global _tick
    with _lock:
        _tick += 1
        for key in keys:
            _written[key] = _tick


def changed(*tables):
    """Say these tables were written by a path `watch()` cannot see."""
    _mark(tables)


def watch(engine):
    """Look at every statement `engine` sends. Called once for each engine when the app is
    built; answers kept for an earlier app's database are dropped."""
    with _lock:
        _answers.clear()
    # Marked on the engine itself: a set of engines here would keep every app's alive.
    if getattr(engine, '_kept_facts_watched', False):
        return
    engine._kept_facts_watched = True

    @sa_event.listens_for(engine, 'begin')
    def _begin(conn):
        _ended(conn.info)
        conn.info[_BEGAN] = _tick

    @sa_event.listens_for(engine, 'before_cursor_execute')
    def _statement(conn, cursor, statement, parameters, context, executemany):
        keys = _writes_of(statement)
        if keys:
            conn.info.setdefault(_OPEN, set()).update(keys)
            _mark(keys)

    @sa_event.listens_for(engine, 'rollback')
    def _rollback(conn):
        _ended(conn.info)

    @sa_event.listens_for(engine, 'checkin')
    def _checkin(dbapi_connection, record):
        _ended(record.info)
        record.info.pop(_BEGAN, None)


def _ended(info):
    keys = info.pop(_OPEN, None)
    if keys:
        _mark(keys)


def _depends_on(reads) -> list:
    keys = []
    for name in reads:
        table, _dot, column = name.partition('.')
        keys += [table, f'{table}.{column}' if column else f'{table}.*']
    return keys + [_EVERYTHING]


def kept(name: str, read, reads, max_age: float, key=()):
    """`read()`'s answer, from the last time it was read while nothing in `reads` has been
    written since and it is under `max_age` seconds old; else read now and kept."""
    from . import db
    # The session's connection, opened if this is the request's first read: its begin is
    # the moment the answer is good as of.
    conn = db.session.connection()
    began = conn.info.get(_BEGAN)
    depends = _depends_on(reads)
    # The database file is part of the slot: two apps in one process (a test builds many)
    # never read each other's answers.
    slot = (conn.engine.url.database, name, key)
    with _lock:
        last_write = max((_written.get(k, 0) for k in depends), default=0)
        found = _answers.get(slot)
    if (found is not None and found[1] >= last_write
            and time.monotonic() - found[2] < max_age):
        return copy.deepcopy(found[0])
    value = read()
    if began is not None:
        with _lock:
            _answers[slot] = (copy.deepcopy(value), began, time.monotonic())
    return value


def reset_for_tests():
    """Drop what is kept. The tick is never set back: a connection still holds the tick of
    its begin, and an answer stored under a tick from before a rewind would outlast every
    write made after it."""
    with _lock:
        _answers.clear()
