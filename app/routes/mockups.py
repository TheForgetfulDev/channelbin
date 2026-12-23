"""Dev-only static serving of dev/mockups/.

Gated by flask.serve_mockups (default False) - this blueprint is only registered when
that flag is on (see app/__init__.py), so a clean/proxied deploy never exposes it. The
folder is tracked in git (not gitignored - dev/changelog/449) and holds standalone UI
mockups iterated on during design work; serving it here means reviewing them in the browser
instead of downloading each file. GET-only, read-only:
no CSRF surface, no DB writes.

dev/mockups/wip/<name>/ (gitignored) holds links to mockups still being built in another
checkout of this repository, one folder per checkout, so one can be reviewed here before it is
committed. They are listed in a section of their own; a link whose target is gone is skipped.
"""
import logging
import os
import re
import socket
from datetime import datetime

from flask import Blueprint, Response, abort, render_template_string, request, send_from_directory

from ..config import resolve_app_path

log = logging.getLogger(__name__)

mockups_bp = Blueprint('mockups', __name__)

# Anchored to the app root, never the process CWD (see resolve_app_path).
MOCKUPS_DIR = resolve_app_path('dev/mockups')

# A mockup's own viewable file is "<number>-<slug>.html" (DESIGN.md §11.5) whose <title>
# names it a mockup - everything else alongside it (*.part.html, *.json, *.css, *.js,
# build*.py, mock*.js, and a numbered page a build reads, such as 89-shell.html, the dev
# instance's own rendered page) is a support file, listed under All files only.
_PRIMARY_RE = re.compile(r'^(\d+)-.*\.html$')
_TITLE_RE = re.compile(r'<title[^>]*>(.*?)</title>', re.I | re.S)
_MOCKUP_WORD_RE = re.compile(r'\bmockup', re.I)
# Every mockup's <title> already names its purpose (e.g. "Mockup 27 - Settings x3,
# desktop (round 2)") - strip the boilerplate half so the listing shows just the
# description, since the number and filename are already shown alongside it.
_DESC_STRIP_RES = (
    re.compile(r'^channelbin\s*-\s*', re.I),
    re.compile(r'^mockup\s*\d*\s*[-—]\s*', re.I),
)


# The not-yet-committed mockups (see the module docstring).
_IN_PROGRESS = 'wip'


def _is_primary_mockup(name):
    return bool(_PRIMARY_RE.match(name)) and not name.endswith('.part.html')


def _mockup_title(path):
    """The page's <title>, whitespace folded; None when it has none or cannot be read."""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            head = f.read(8192)
    except OSError:
        return None
    m = _TITLE_RE.search(head)
    return ' '.join(m.group(1).split()) if m else None


def _listed_mockup(name, path):
    """The listing's entry for a page a reader opens, or None for a support file."""
    if not _is_primary_mockup(name):
        return None
    title = _mockup_title(path)
    if not title or not _MOCKUP_WORD_RE.search(title):
        return None
    desc = title
    for pattern in _DESC_STRIP_RES:
        desc = pattern.sub('', desc)
    return {
        'name': name,
        'num': int(_PRIMARY_RE.match(name).group(1)),
        'desc': desc,
        'date': datetime.fromtimestamp(os.stat(path).st_mtime).strftime('%Y-%m-%d'),
    }


_LISTING = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mockups</title>
<style>
  body { font: 16px/1.5 system-ui, sans-serif; max-width: 720px; margin: 2rem auto;
         padding: 0 1rem; color: #e6e6e6; background: #16181d; }
  h1 { font-size: 1.25rem; }
  h2 { font-size: .95rem; color: #9aa0a6; margin-top: 2.5rem; text-transform: uppercase;
       letter-spacing: .04em; }
  ul { list-style: none; padding: 0; }
  li { margin: .35rem 0; }
  a { color: #6db3f2; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .empty { color: #9aa0a6; }
  .order { color: #767c84; font-size: .82rem; margin: 0; }
  .mockups { display: flex; flex-direction: column; gap: 0; }
  .mockup { border-bottom: 1px solid #262a31; padding: .6rem 0; }
  .mockup a { font-weight: 600; font-size: 1.02rem; }
  .mockup .desc { color: #c2c6cc; margin-top: .2rem; }
  .mockup .date { color: #767c84; font-size: .82rem; margin-top: .2rem; }
  .mockup .where { color: #c9a227; font-size: .82rem; margin-left: .4rem; }
</style>
</head>
<body>
  <h1>dev/mockups/</h1>
  {% if in_progress %}
  <h2>In progress, not committed yet</h2>
  <ul class="mockups">
    {% for m in in_progress %}
    <li class="mockup">
      <a href="{{ m.href }}">{{ m.name }}</a> <span class="where">{{ m.where }}</span>
      {% if m.desc %}<div class="desc">{{ m.desc }}</div>{% endif %}
      <div class="date">{{ m.date }}</div>
    </li>
    {% endfor %}
  </ul>
  <h2>Committed</h2>
  {% endif %}
  <p class="order">Newest first.</p>
  {% if mockups %}
  <ul class="mockups">
    {% for m in mockups %}
    <li class="mockup">
      <a href="{{ m.name }}">{{ m.name }}</a>
      {% if m.desc %}<div class="desc">{{ m.desc }}</div>{% endif %}
      <div class="date">{{ m.date }}</div>
    </li>
    {% endfor %}
  </ul>
  {% else %}
  <p class="empty">No mockups found.</p>
  {% endif %}

  <h2>All files</h2>
  {% if files %}
  <ul>
    {% for name in files %}<li><a href="{{ name }}">{{ name }}</a></li>{% endfor %}
  </ul>
  {% else %}
  <p class="empty">No files in dev/mockups/.</p>
  {% endif %}
  {% if has_devnav %}<script src="devnav.js"></script>{% endif %}
</body>
</html>"""

# The dev-page nav strip (Mockups / Worklog / Test Bench) is a dev-only file in the folder
# itself; the listing loads it only when it is there, so a checkout without it is unchanged.
_DEVNAV = 'devnav.js'


@mockups_bp.route('/mockups/')
def index():
    if not os.path.isdir(MOCKUPS_DIR):
        abort(404)
    try:
        entries = [
            entry for entry in os.scandir(MOCKUPS_DIR)
            if entry.is_file(follow_symlinks=False)
        ]
    except OSError:
        abort(404)

    files = sorted(entry.name for entry in entries)

    mockups = [m for m in (_listed_mockup(e.name, e.path) for e in entries) if m]
    # Newest first: the mockup being worked on is the one at the top.
    mockups.sort(key=lambda m: m['num'], reverse=True)

    return render_template_string(_LISTING, mockups=mockups, files=files,
                                  in_progress=_in_progress(), has_devnav=_DEVNAV in files)


def _in_progress():
    root = os.path.join(MOCKUPS_DIR, _IN_PROGRESS)
    found = []
    try:
        folders = [e for e in os.scandir(root) if e.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return found
    for folder in folders:
        try:
            entries = list(os.scandir(folder.path))
        except OSError as exc:
            log.warning('Mockups: could not list %s: %s', folder.path, exc)
            continue
        for entry in entries:
            # is_file() follows the link, so one whose target is gone is left out.
            if not entry.is_file():
                continue
            m = _listed_mockup(entry.name, entry.path)
            if m:
                m.update(href=f'{_IN_PROGRESS}/{folder.name}/{entry.name}', where=folder.name)
                found.append(m)
    found.sort(key=lambda m: (-m['num'], m['where']))
    return found


# The nav strip's empty LAN_HOST, filled in with this box's own address when it is served.
_LAN_HOST_LINE = "const LAN_HOST = '';"


def _own_lan_address():
    """This box's address on the network the request came from: the source address of the
    route back to the requester (a datagram connect() sends nothing). None for a request from
    this box itself, or when there is no such route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((request.remote_addr, 9))
            address = sock.getsockname()[0]
    except (OSError, TypeError, ValueError) as exc:
        log.warning('Mockups: no address of this box for the nav strip (%s): %s', request.remote_addr, exc)
        return None
    return None if address.startswith('127.') else address


@mockups_bp.route('/mockups/<path:filename>')
def file(filename):
    if filename == _DEVNAV:
        try:
            with open(os.path.join(MOCKUPS_DIR, _DEVNAV), encoding='utf-8') as fh:
                text = fh.read()
        except FileNotFoundError:
            abort(404)
        address = _own_lan_address()
        if address:
            text = text.replace(_LAN_HOST_LINE, f"const LAN_HOST = '{address}';")
        return Response(text, mimetype='text/javascript', headers={'Cache-Control': 'no-cache'})
    # send_from_directory rejects path traversal, so the <path:> converter is safe and
    # still resolves the relative assets the mockups reference (logo png, mock*.js).
    return send_from_directory(MOCKUPS_DIR, filename)
