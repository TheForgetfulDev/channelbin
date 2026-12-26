"""
Logs viewer page and API.

GET  /logs                    - HTML page
GET  /api/logs/history?tail=N - last N parsed log lines as JSON (default 1000)
GET  /api/logs/stream         - SSE stream of new log lines (file-tail approach)
"""
import json
import os
import re
import time

from flask import Blueprint, render_template, Response, stream_with_context, jsonify, request

from ..json_numbers import whole_number
from ..config import load_config

logs_bp = Blueprint('logs', __name__)

LOG_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) \[(\w+)\] ([^:]+): (.*)$'
)
ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


def _log_file_path():
    return load_config().get('logging', {}).get('file')


def _strip_ansi(text):
    return ANSI_RE.sub('', text)


def _parse_line(line):
    m = LOG_RE.match(line.rstrip())
    if not m:
        return None
    return {
        'ts': m.group(1),
        'level': m.group(2),
        'source': m.group(3).strip(),
        'message': _strip_ansi(m.group(4)),
    }


def _tail_lines(path, n):
    """Return last n lines of a file without reading the whole thing."""
    with open(path, 'rb') as f:
        f.seek(0, 2)
        size = f.tell()
        if size == 0:
            return []
        buf = b''
        pos = size
        while pos > 0 and buf.count(b'\n') < n + 1:
            chunk = min(65536, pos)
            pos -= chunk
            f.seek(pos)
            buf = f.read(chunk) + buf
    lines = buf.decode('utf-8', errors='replace').splitlines()
    return lines[-n:] if len(lines) > n else lines


def _parse_lines(lines):
    """Parse a list of raw log lines, accumulating multi-line entries."""
    records = []
    pending = None
    for line in lines:
        r = _parse_line(line)
        if r:
            if pending:
                records.append(pending)
            pending = r
        elif pending and line.strip():
            pending['message'] += '\n' + _strip_ansi(line)
    if pending:
        records.append(pending)
    return records


@logs_bp.route('/logs')
def logs_page():
    # The page says which file it is tailing. Without it a reader who sees "No log
    # history available." has no way to tell an empty log from a misconfigured path,
    # which is the silence principle 1 exists to forbid.
    return render_template('logs.html', log_path=_log_file_path())


@logs_bp.route('/api/logs/history')
def logs_history():
    path = _log_file_path()
    if not path or not os.path.isfile(path):
        return jsonify([])
    tail = min(request.args.get('tail', 1000, type=whole_number), 5000)
    lines = _tail_lines(path, tail)
    return jsonify(_parse_lines(lines))


def _follow_log(path, sleep=time.sleep, keepalive_every=15):
    """The SSE frames for what is appended to `path` from now on, one frame per log entry.

    An entry is its header line and every line after it that is not a header (a traceback), as
    `_parse_lines` reads the history, so a record is held until the next header arrives or the
    file has nothing more to read: the logger writes an entry in one piece, which makes "nothing
    more" the end of it. A line read without its newline is still being written and waits for
    the rest. When the file at `path` is no longer the one open (a rollover renamed it and began
    another, or it was cut shorter), the new file is followed from its start
    (dev/changelog/2179)."""
    # EventSource reports a stream open only once its first byte arrives, so say so at
    # once rather than at the first log line or keepalive (dev/docs/BUGS.md 2026-06-30
    # @ 09:00:55 AM, the dashboard's copy of this defect).
    yield ': connected\n\n'
    if not path or not os.path.isfile(path):
        yield ': no log file configured\n\n'
        return
    # Bytes, decoded a whole line at a time: a character split across two writes would
    # otherwise be read as two replacement marks.
    f = open(path, 'rb')
    try:
        f.seek(0, 2)
        last_keepalive = time.time()
        pending = None
        sent = None   # the last entry sent, which a line arriving after it still belongs to
        unfinished = b''
        while True:
            line = f.readline()
            if line:
                line = unfinished + line
                unfinished = b''
                if not line.endswith(b'\n'):
                    unfinished = line
                    continue
                text = line.decode('utf-8', errors='replace')
                record = _parse_line(text)
                if record:
                    if pending:
                        yield f'data: {json.dumps(pending)}\n\n'
                        sent = pending
                    pending = record
                elif text.strip():
                    if pending is None and sent is not None:
                        # The rest of an entry that was sent before it all arrived: its own
                        # frame under the same header rather than a line lost.
                        pending = dict(sent, message='')
                        sent = None
                    if pending is not None:
                        pending['message'] += ('\n' if pending['message'] else '') + _strip_ansi(text.rstrip('\r\n'))
                continue
            if pending:
                yield f'data: {json.dumps(pending)}\n\n'
                sent, pending = pending, None
            try:
                now_on_disk = os.stat(path)
            except OSError:
                now_on_disk = None   # between a rollover's rename and the new file
            if now_on_disk is not None:
                here = os.fstat(f.fileno())
                if (now_on_disk.st_ino, now_on_disk.st_dev) != (here.st_ino, here.st_dev) \
                        or now_on_disk.st_size < f.tell():
                    f.close()
                    f = open(path, 'rb')
                    unfinished, sent = b'', None
                    continue
            now = time.time()
            if now - last_keepalive > keepalive_every:
                yield ': keepalive\n\n'
                last_keepalive = now
            sleep(0.3)
    except GeneratorExit:
        pass
    finally:
        f.close()


@logs_bp.route('/api/logs/stream')
def logs_stream():
    return Response(
        stream_with_context(_follow_log(_log_file_path())),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )
