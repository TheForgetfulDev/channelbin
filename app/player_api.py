"""The player API's model: the TVs paired with ChannelBin and what a ChannelBin TV app is told
(dev/docs/DESIGN-own-player.md, dev/changelog/2292). The routes are app/routes/player_api.py.

A TV is a row of player_devices that belongs to an IPTV output login. The login holds everything
the TV may watch (its channels, its accounts, its stream limit, its arrangement), read by the
code that already reads them for an IPTV player; the device adds only who it is. Its plays are
the relay's own (output_feed.start_session(device=...)), and nothing here decides what a play
is fed from.

Three things live here and nowhere else:

* **Pairing.** A TV asks for a short code and shows it; a person types the code on the IPTV
  Output page and the TV, which has been asking, is handed its token once. A code waits in
  memory only, for PAIR_CODE_SECONDS, and works once: nothing is written until a person has
  said yes, and a restart forgets every code a TV is showing (it asks for a new one).
* **The event stream.** One held-open request per TV. A play's moves, waits and ends are found
  by the stream's own thread, which looks at its TV's plays every EVENT_TICK_SECONDS and says
  what differs from its last look (_PlayWatch). The relay's threads publish nothing and never
  wait on a TV, and a new way for a play to change cannot be left out. A change of the channel
  list reaches the thread through its queue (catalog_may_have_changed(), a put_nowait).
* **Readings.** What the TV says it is drawing, checked by clean_reading() and kept on the play
  (output_feed.note_player_reading()). They are shown; nothing acts on one.

Every answer is a bare JSON object with an `error` string on a failure, not the web UI's
`{'success': True}` envelope: the reader is an outside program, as the Home Assistant API's is.
"""
import hashlib
import hmac
import json
import logging
import math
import queue
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.exc import SQLAlchemyError

from . import output_feed
from .db_utils import retry_on_locked
from .fmt_utils import counted
from .tz_utils import to_naive_utc

log = logging.getLogger(__name__)

#: The API's own version: `/api/player/v1/`. It only ever gains things; a change that would
#: break an installed app is a `/v2` beside it.
API_VERSION = 1
#: What this server can do, by name, so an app newer than its server hides what it lacks.
CAPABILITIES = ('pairing', 'catalog', 'guide', 'stream', 'events', 'readings', 'move', 'stopped',
                'app_update')

PAIR_CODE_SECONDS = 600
PAIR_CODE_LENGTH = 6
#: No 0, O, 1 or I: the code is read off a TV across a room and typed on a phone.
PAIR_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
#: The most codes waiting at once. A bound on memory, not a pace: a code costs nothing until a
#: person types it, and one past the bound replaces the oldest.
MAX_PENDING_PAIRS = 50

NAME_MAX = 100
VERSION_MAX = 40
PLAY_ID_MAX = 64

#: How often a TV's event stream looks at its plays.
EVENT_TICK_SECONDS = 0.5
#: A comment line this often keeps a proxy from closing the stream, and is when the stream
#: asks again whether its TV may still listen (its login turned off, the TV removed).
EVENT_KEEPALIVE_SECONDS = 15.0
#: How long after a change the versions are read again: a save that writes several things
#: reaches the TV as one event. With no change announced they are read at each keepalive, for
#: what nothing announces (a finished guide import).
EVENT_SETTLE_SECONDS = 2.0
EVENT_QUEUE_MAX = 50

#: last_seen_at is written at most this often per TV.
SEEN_WRITE_SECONDS = 60.0

#: What a TV may say it stopped a play for (POST /plays/<play>/stopped), and how the play's
#: line in Recent plays says it.
STOPPED_WHY = {
    'changed_channel': 'The TV changed channel.',
    'closed': 'The app on the TV was closed.',
    'gave_up': 'The viewer gave up waiting.',
    'back': 'The viewer went back to the channel list.',
}
STOPPED_OTHER = 'The TV stopped the play.'

#: A reading's numbers, by key: (lowest, highest). A key not here is left out, so an app newer
#: than this server can send more.
READING_NUMBERS = {
    'fps': (0, 1000), 'dropped_frames': (0, 10 ** 9), 'buffered_seconds': (0, 86400),
    'stalls': (0, 10 ** 6), 'stall_seconds': (0, 86400), 'first_picture_seconds': (0, 3600),
    'width': (0, 16384), 'height': (0, 16384), 'speed': (0, 16), 'position_seconds': (0, 10 ** 7),
}
#: And its words, by key: the longest each may be.
READING_WORDS = {'decoder': 80, 'audio_decoder': 80, 'state': 20, 'video': 40, 'audio': 40}

#: A feed row's kind as the API names it.
_KIND_NAMES = {
    output_feed.KIND_CHANNEL: 'channel', output_feed.KIND_DYNAMIC: 'channel',
    output_feed.KIND_GROUP: 'merged', output_feed.KIND_DYNAMIC_GROUP: 'merged',
    output_feed.KIND_SPORTS: 'sports', output_feed.KIND_UP_NEXT: 'up_next',
    output_feed.KIND_PIP: 'pip',
}

ROUTE_PREFIX = '/api/player/v1'


def player_config(cfg=None) -> dict:
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    return (cfg.get('integrations') or {}).get('player_api') or {}


def switched_on(cfg=None) -> bool:
    """Whether the player API's own switch is on, whatever the IPTV output's is."""
    return bool(player_config(cfg).get('enabled'))


def is_enabled(cfg=None) -> bool:
    """Whether the player API answers: its own switch and the IPTV output's, since every play
    is the output's and every channel list its catalog."""
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    return switched_on(cfg) and output_feed.is_enabled(output_feed.feed_config(cfg))


def utc_text(when: Optional[datetime]) -> Optional[str]:
    """A stored (naive UTC) time as the API sends it: `2026-12-24T13:00:00Z`."""
    return when.strftime('%Y-%m-%dT%H:%M:%SZ') if when is not None else None


def parse_utc(text) -> Optional[datetime]:
    """An API time back to naive UTC, or None when it is not one. A time with no zone is UTC."""
    if not isinstance(text, str) or not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return to_naive_utc(when)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── Pairing ────────────────────────────────────────────────────────────────────────────────

class PairRefused(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


@dataclass
class _Pending:
    """One code a TV is showing. `token` is set by claim() and handed to the TV's next poll,
    which forgets the whole entry: the token is in memory for the seconds between the two."""
    code: str
    secret_hash: str
    made_mono: float
    address: str
    app_version: str
    token: str = ''
    device: Optional[dict] = None


_pair_lock = threading.Lock()
_pending: dict = {}     # code -> _Pending


def _prune_pending_locked(now: float) -> None:
    for code in [c for c, p in _pending.items() if now - p.made_mono >= PAIR_CODE_SECONDS]:
        del _pending[code]


def clean_version(value) -> str:
    return value.strip()[:VERSION_MAX] if isinstance(value, str) else ''


def start_pairing(address: str, app_version: str = '') -> dict:
    """A new code for a TV to show: {'code', 'poll', 'expires_in', 'pair_path'}. `poll` is the
    secret the TV asks again with (poll_pairing()), so knowing a code off someone's screen is
    not enough to take its token. `pair_path` is the page that takes the code, for the TV's QR
    code, built onto the address the person typed into the TV."""
    secret = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _pair_lock:
        _prune_pending_locked(now)
        while len(_pending) >= MAX_PENDING_PAIRS:
            del _pending[min(_pending, key=lambda c: _pending[c].made_mono)]
        code = ''.join(secrets.choice(PAIR_ALPHABET) for _ in range(PAIR_CODE_LENGTH))
        while code in _pending:
            code = ''.join(secrets.choice(PAIR_ALPHABET) for _ in range(PAIR_CODE_LENGTH))
        _pending[code] = _Pending(code, token_hash(secret), now, address, clean_version(app_version))
    return {'code': code, 'poll': secret, 'expires_in': PAIR_CODE_SECONDS,
            'pair_path': f'/iptv-output?pair={code}'}


def clean_code(value) -> str:
    """A typed code as it is stored: upper case, with the spaces and dashes a person adds gone."""
    if not isinstance(value, str):
        return ''
    return ''.join(ch for ch in value.upper() if ch.isalnum())


PAIR_WAITING = 'waiting'
PAIR_DONE = 'paired'
PAIR_GONE = 'gone'


def poll_pairing(code, secret) -> tuple:
    """(PAIR_WAITING, None) while nobody has typed the code, (PAIR_DONE, {'token', 'device'})
    once, to the first poll after it, and (PAIR_GONE, None) for a code that ran out, was never
    made, was already collected, or is asked about with the wrong secret."""
    if not isinstance(secret, str):
        return PAIR_GONE, None
    now = time.monotonic()
    with _pair_lock:
        _prune_pending_locked(now)
        found = _pending.get(clean_code(code))
        if found is None or not hmac.compare_digest(found.secret_hash, token_hash(secret)):
            return PAIR_GONE, None
        if not found.token:
            return PAIR_WAITING, None
        del _pending[found.code]
        return PAIR_DONE, {'token': found.token, 'device': found.device}


def name_problem(name) -> str:
    if not isinstance(name, str) or not name.strip():
        return 'Give the TV a name, like "Living room".'
    if len(name.strip()) > NAME_MAX:
        return f'Keep the name under {NAME_MAX} characters.'
    return ''


def claim(code, name, login_id) -> dict:
    """A person typed `code` on the IPTV Output page: make the TV's row on `login_id` and leave
    its token for the TV's next poll. Returns the device as device_view() draws it. Raises
    PairRefused, with nothing written, for a code that is not waiting, a name that will not do
    or a login that is gone."""
    from . import db
    from .database import OutputFeedLogin, PlayerDevice
    problem = name_problem(name)
    if problem:
        raise PairRefused(problem)
    name = name.strip()
    code = clean_code(code)
    now = time.monotonic()
    with _pair_lock:
        _prune_pending_locked(now)
        found = _pending.get(code)
        if found is None or found.token:
            raise PairRefused('No TV is showing that code right now. A code lasts '
                              f'{PAIR_CODE_SECONDS // 60} minutes and works once: check it against '
                              'the TV, or ask the TV for a new one.', 404)
        address, app_version = found.address, found.app_version
    token = secrets.token_urlsafe(32)

    @retry_on_locked()
    def _create_and_commit():
        login = db.session.get(OutputFeedLogin, login_id) if isinstance(login_id, int) else None
        if login is None:
            return None
        row = PlayerDevice(name=name, token_hash=token_hash(token), login_id=login.id,
                           paired_at=datetime.utcnow(), last_address=address[:64] or None,
                           app_version=app_version or None)
        db.session.add(row)
        db.session.commit()
        return {'id': row.id, 'name': row.name, 'login': login.name or login.username}

    made = _create_and_commit()
    if made is None:
        raise PairRefused('That login no longer exists. Pick another.', 404)
    gone = False
    with _pair_lock:
        found = _pending.get(code)
        if found is None or found.token:
            # It ran out, or a second person used it, between the look above and the commit.
            gone = True
        else:
            found.token, found.device = token, {'id': made['id'], 'name': made['name']}
    if gone:
        remove(made['id'])
        raise PairRefused('That code ran out while it was being used. Ask the TV for a new one.', 409)
    log.info('Player API: the TV "%s" (device %d) was paired on login %s, from %s', made['name'],
             made['id'], made['login'], address or 'an unknown address')
    return made


# ── Devices ────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Device:
    """The TV a request came from, and the login it belongs to as the output's gate reads one."""
    id: int
    name: str
    login: output_feed.FeedLogin


def device_for(cfg, token) -> Optional[Device]:
    """The TV `token` is the token of, or None for every cause: the API or the output off, no
    such token, its login turned off or gone. One answer for all of them, so nothing outside can
    tell which. The token is 256 random bits looked up by its SHA-256, so the lookup says
    nothing a wrong guess could use."""
    if not is_enabled(cfg) or not isinstance(token, str) or not token:
        return None
    from .database import PlayerDevice
    row = PlayerDevice.query.filter_by(token_hash=token_hash(token)).first()
    if row is None:
        return None
    login = output_feed.feed_login_by_id(output_feed.feed_config(cfg), row.login_id)
    if login is None:
        return None
    return Device(row.id, row.name, login)


_seen_lock = threading.Lock()
_seen_written: dict = {}    # device id -> monotonic of its last last_seen_at write


def note_seen(device_id: int, address: str, app_version: str = '') -> None:
    """Stamp a TV's last_seen_at, address and app version, at most once every
    SEEN_WRITE_SECONDS: a TV asks for something every few seconds, and none of this is worth a
    write each time. A write that fails is logged and tried again at the TV's next ask."""
    from . import db
    from .database import PlayerDevice
    now = time.monotonic()
    with _seen_lock:
        last = _seen_written.get(device_id)
        if last is not None and now - last < SEEN_WRITE_SECONDS:
            return
        _seen_written[device_id] = now

    @retry_on_locked()
    def _stamp_and_commit():
        row = db.session.get(PlayerDevice, device_id)
        if row is None:
            return
        row.last_seen_at = datetime.utcnow()
        row.last_address = (address or '')[:64] or row.last_address
        version = clean_version(app_version)
        if version:
            row.app_version = version
        db.session.commit()

    try:
        _stamp_and_commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        with _seen_lock:
            _seen_written.pop(device_id, None)
        log.warning('Player API: could not note that device %d was seen: %s', device_id, exc)


def rename(device_id: int, name) -> Optional[str]:
    """Give a TV a new name. Returns it, or None when the TV is gone. Raises PairRefused for a
    name that will not do. A play already running keeps the name it started under."""
    from . import db
    from .database import PlayerDevice
    problem = name_problem(name)
    if problem:
        raise PairRefused(problem)

    @retry_on_locked()
    def _rename_and_commit():
        device = db.session.get(PlayerDevice, device_id)
        if device is None:
            return None
        device.name = name.strip()
        db.session.commit()
        return device.name

    return _rename_and_commit()


def _after_removed(device_ids) -> int:
    """What a removed TV still held, let go once its row is gone: its plays, its event stream
    and its last-seen stamp. Returns how many plays ended."""
    ended = 0
    for device_id in device_ids:
        ended += output_feed.stop_device(device_id, output_feed.REASON_STOPPED,
                                         'Its TV was removed from ChannelBin.')
        close_streams(device_id)
        with _seen_lock:
            _seen_written.pop(device_id, None)
    return ended


def remove(device_id: int) -> Optional[tuple]:
    """Remove a TV: its token stops working at once, its plays end and its event stream closes.
    Returns (its name, how many plays ended), or None when it was already gone."""
    from . import db
    from .database import PlayerDevice

    @retry_on_locked()
    def _delete_and_commit():
        row = db.session.get(PlayerDevice, device_id)
        if row is None:
            return None
        name = row.name
        db.session.delete(row)
        db.session.commit()
        return name

    name = _delete_and_commit()
    if name is None:
        return None
    ended = _after_removed([device_id])
    log.info('Player API: the TV "%s" (device %d) was removed%s', name, device_id,
             f', {counted(ended, "play")} ended' if ended else '')
    return name, ended


def forget_login(login_id: int) -> list:
    """Delete every TV of a login that is being deleted, in the caller's own transaction (no
    commit here). Returns their ids for login_forgotten(), which the caller runs after its
    commit."""
    from . import db
    from .database import PlayerDevice
    rows = PlayerDevice.query.filter_by(login_id=login_id).all()
    for row in rows:
        db.session.delete(row)
    return [row.id for row in rows]


def login_forgotten(device_ids) -> None:
    """After the commit that deleted a login and its TVs (forget_login()): close their streams.
    Their plays ended with the login's (output_feed.stop_login())."""
    _after_removed(device_ids)
    if device_ids:
        log.info('Player API: %s went with their login', counted(len(device_ids), 'TV'))


def turned_off() -> int:
    """The player API was switched off: every TV's play ends and every event stream closes.
    Returns how many plays ended. The TVs stay paired."""
    ended = 0
    for session in output_feed.live_sessions():
        if session.device_id is not None:
            ended += output_feed.stop_device(session.device_id, output_feed.REASON_DISABLED,
                                             'The player API was turned off.')
    close_streams()
    return ended


def login_words(name: str, username: str) -> str:
    """A login as the TVs card names it: who it is for and its username, since two logins may
    share a name."""
    return f'{name} ({username})' if name and name != username else username


def devices_view(sessions, now: datetime, tz, h24: bool, newest=None) -> list:
    """The IPTV Output page's TVs, by name: each with its login, when it paired, when it was
    last seen, its app version, how that stands beside `newest` (the player_app.AppBuild held
    here), and how many plays it has now. Two queries whatever the count."""
    from .database import OutputFeedLogin, PlayerDevice
    from .fmt_utils import initials
    from .player_app import behind_words
    from .tz_utils import ago, format_local
    rows = PlayerDevice.query.order_by(PlayerDevice.name, PlayerDevice.id).all()
    if not rows:
        return []
    logins = {row.id: row for row in OutputFeedLogin.query.filter(
        OutputFeedLogin.id.in_({r.login_id for r in rows})).all()}
    playing: dict = {}
    for s in sessions:
        if s.device_id is not None:
            playing[s.device_id] = playing.get(s.device_id, 0) + 1
    with _events_lock:
        listening = {device_id for device_id, queues in _listeners.items() if queues}
    out = []
    for row in rows:
        login = logins.get(row.login_id)
        out.append({
            'id': row.id, 'name': row.name, 'initials': initials(row.name),
            'login_id': row.login_id,
            'login': login_words(login.name, login.username) if login is not None else '',
            'login_on': bool(login is not None and login.enabled),
            'playing': playing.get(row.id, 0), 'listening': row.id in listening,
            'app_version': row.app_version or '', 'app_behind': behind_words(row.app_version, newest),
            'address': row.last_address or '',
            'paired': format_local(row.paired_at, 'date', tz=tz, h24=h24),
            'seen': ('on now' if row.id in listening else
                     f'last seen {ago(row.last_seen_at, now)}' if row.last_seen_at else 'not seen yet'),
        })
    return out


# ── The channel list and the guide ─────────────────────────────────────────────────────────

def logo_path(row) -> str:
    """Where a TV fetches a feed row's logo, as a path on this server ('' for none). Never the
    IPTV output's own logo address, which carries its login's password."""
    if row.kind == output_feed.KIND_SPORTS and row.logo_file:
        return f'{ROUTE_PREFIX}/logo/sports/{row.logo_file}'
    if row.kind in (output_feed.KIND_UP_NEXT, output_feed.KIND_SPORTS, output_feed.KIND_PIP):
        return output_feed.OWN_LOGO_PATH
    if row.kind in (output_feed.KIND_CHANNEL, output_feed.KIND_GROUP, *output_feed.DYNAMIC_KINDS):
        return f'{ROUTE_PREFIX}/logo/{row.logo_channel_id}' if row.logo_channel_id is not None else ''
    raise ValueError(f'unknown feed row kind {row.kind!r}')


def _catalog_built(cfg, login) -> dict:
    """The login's channel list and its version: the output's own catalog, arranged and
    numbered as an IPTV player on this login gets it. The version is a hash of everything in
    it, so it moves when and only when the list a TV would draw does."""
    rows = output_feed.catalog(cfg, login=login)
    by_category: dict = {}
    for cid, name in output_feed.categories(rows):
        by_category[cid] = {'id': int(cid), 'name': name, 'channels': []}
    for row in rows:
        by_category[str(row.category_id)]['channels'].append({
            'feed_id': row.feed_id, 'name': row.sent_name, 'number': row.num,
            'kind': _KIND_NAMES[row.kind], 'logo': logo_path(row)})
    categories = list(by_category.values())
    version = hashlib.sha256(json.dumps(categories, sort_keys=True).encode()).hexdigest()[:16]
    return {'version': version, 'categories': categories}


def catalog_answer(cfg, login) -> dict:
    """_catalog_built(), kept as the output's own answers are (output_feed.kept_answer): every
    TV on logins that get the same channels shares one, and an owner's change drops it."""
    return output_feed.kept_answer(('player-catalog',) + output_feed.login_key(login),
                                   lambda: _catalog_built(cfg, login))


def program_view(program) -> dict:
    return {'start': utc_text(program.start), 'stop': utc_text(program.stop), 'title': program.title,
            'sub_title': program.sub_title, 'description': program.description,
            'category': program.category}


#: How far ahead now and next looks for a channel's next program.
ON_NOW_HOURS = 24


def _on_now_built(cfg, login, now: datetime) -> dict:
    rows = output_feed.catalog(cfg, login=login)
    on: dict = {}
    window = (now, now + timedelta(hours=ON_NOW_HOURS))
    for program in output_feed.guide_programs(rows, cfg, now, login.accounts, window=window):
        slot = on.setdefault(str(program.feed_id), {'now': None, 'next': None})
        if program.start <= now < program.stop:
            # The latest start wins an overlap, as Watching now reads it.
            if slot['now'] is None or program.start >= parse_utc(slot['now']['start']):
                slot['now'] = program_view(program)
        elif program.start > now and (slot['next'] is None
                                      or program.start < parse_utc(slot['next']['start'])):
            slot['next'] = program_view(program)
    return on


def on_now(cfg, login, now: Optional[datetime] = None) -> dict:
    """{feed id as text: {'now': program or None, 'next': program or None}} for every channel of
    the login that has a guide, kept for a minute beside the catalog."""
    now = now or datetime.utcnow()
    return output_feed.kept_answer(('player-on',) + output_feed.login_key(login),
                                   lambda: _on_now_built(cfg, login, now))


def guide_version() -> str:
    """A value that moves when a guide import finishes: the latest time any EPG source last
    refreshed well. Never one that moves while an import is still writing, which would tell a
    TV to ask again every few seconds for minutes. A TV holding another value asks again for
    what it is showing. One indexed-size read (a row per source)."""
    from . import db
    from .database import EpgSource
    latest = db.session.query(db.func.max(EpgSource.last_success_at)).scalar()
    return utc_text(latest) or ''


GUIDE_MAX_FEEDS = 200


def guide_answer(cfg, login, feed_ids, start: datetime, end: datetime) -> dict:
    """The programs of `feed_ids` that overlap start..end, for the channels among them that are
    the login's: {'programs': {feed id as text: [program]}}. One listings query."""
    wanted = set(feed_ids)
    rows = [row for row in output_feed.catalog(cfg, login=login) if row.feed_id in wanted]
    programs: dict = {str(row.feed_id): [] for row in rows}
    for program in output_feed.guide_programs(rows, cfg, datetime.utcnow(), login.accounts,
                                              window=(start, end)):
        programs[str(program.feed_id)].append(program_view(program))
    for listed in programs.values():
        listed.sort(key=lambda p: p['start'])
    return {'version': guide_version(), 'programs': programs}


# ── Readings ───────────────────────────────────────────────────────────────────────────────

def clean_reading(data: dict) -> tuple:
    """(the reading to keep, '') or (None, why not). Only the keys READING_NUMBERS and
    READING_WORDS name are kept; a known key with a value that is not a finite number in its
    range, or not text, refuses the whole reading, so a broken app is seen and not half kept."""
    out = {}
    for key, (low, high) in READING_NUMBERS.items():
        if key not in data or data[key] is None:
            continue
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return None, f'"{key}" must be a number.'
        if not low <= value <= high:
            return None, f'"{key}" must be from {low} to {high}.'
        out[key] = round(value, 3) if isinstance(value, float) else value
    for key, longest in READING_WORDS.items():
        if key not in data or data[key] is None:
            continue
        if not isinstance(data[key], str):
            return None, f'"{key}" must be text.'
        out[key] = data[key].strip()[:longest]
    if not out:
        return None, 'The reading names nothing this server keeps.'
    return out, ''


def readings_line(session) -> str:
    """What Watching now says of a play's newest reading from its TV, or '' for none: the
    numbers a person can check against the picture, in that order."""
    with_reading = output_feed.player_readings(session)
    if not with_reading:
        return ''
    r = with_reading[-1]
    parts = []
    if 'fps' in r:
        parts.append(f'{r["fps"]:g} frames a second')
    if r.get('dropped_frames'):
        parts.append(f'{r["dropped_frames"]} dropped')
    if 'buffered_seconds' in r:
        parts.append(f'{r["buffered_seconds"]:g} s buffered')
    if r.get('stalls'):
        parts.append(counted(r['stalls'], 'stall'))
    if r.get('width') and r.get('height'):
        parts.append(f'{r["width"]}x{r["height"]}')
    if r.get('decoder'):
        parts.append(r['decoder'])
    if 'speed' in r and r['speed'] != 1:
        parts.append(f'{r["speed"]:g}x speed')
    if not parts:
        return ''
    return f'The TV says: {", ".join(parts)} ({r["seconds_ago"]:.0f} s ago)'


# ── A play as the TV is told about it ──────────────────────────────────────────────────────

def _waiting_words(session) -> str:
    from .output_feed_view import _waiting_text
    return _waiting_text(session)


def play_view(session, whole: bool) -> dict:
    """One play's state, from memory: what GET /plays/<play> answers and what the events carry.
    `whole` is the login's full_refusals: an end's `detail` is written for the owner (it can
    name pages, settings and folders), so a TV on a login without it gets the reason and its
    plain sentence only, as an IPTV player on that login does."""
    state = session.state
    view = {'play': session.play_id, 'feed_id': session.feed_id, 'state': state.lower(),
            'channel': session.channel_name, 'moves': len(session.failovers),
            'move_offered': output_feed.move_offer(session) == output_feed.MOVE_OFFERED,
            'move_why': output_feed.move_why(session),
            'text': ''}
    if state in (output_feed.STATE_STARTING, output_feed.STATE_STREAMING):
        pass
    elif state == output_feed.STATE_WAITING:
        view['text'] = _waiting_words(session)
    elif state == output_feed.STATE_SHOWING:
        view['text'] = 'Showing the Up next picture.'
    elif state == output_feed.STATE_CARD:
        view['text'] = (f'{session.card_text[:1].upper()}{session.card_text[1:]}' if session.card_text
                        else 'Showing its card.')
    elif state == output_feed.STATE_STOPPED:
        view['reason'] = session.reason
        view['text'] = session.reason_text()
        if whole and session.detail:
            view['detail'] = session.detail
    else:
        raise ValueError(f'Unknown play state "{state}"')
    return view


class _PlayWatch:
    """What one event stream last saw of its TV's plays, and the events a new look makes of the
    difference. Held by the stream's thread alone."""

    def __init__(self, device_id: int, whole: bool):
        self.device_id, self.whole = device_id, whole
        # play id -> (state, how many moves it had made)
        self.seen: dict = {}
        self.look(first=True)

    def look(self, first: bool = False) -> list:
        """The events since the last look, oldest first. The first look only remembers: after a
        reconnect a TV asks for its play's state and never for what it missed."""
        events = []
        plays = output_feed.device_plays(self.device_id)
        for session in plays:
            view = play_view(session, self.whole)
            state = session.state
            moves = list(session.failovers)
            before = self.seen.get(session.play_id)
            self.seen[session.play_id] = (state, len(moves))
            if first or (before is not None and before == (state, len(moves))):
                continue
            was_state, was_moves = before if before is not None else (None, 0)
            for move in moves[was_moves:]:
                from_name, to_name, reason = move[:3]
                events.append(('play-moved', {**view, 'from': from_name, 'to': to_name, 'reason': reason,
                                              'text': output_feed.move_text(*move, whole=self.whole)}))
            if state == was_state:
                continue
            on_channel = (output_feed.STATE_STARTING, output_feed.STATE_STREAMING)
            if state in on_channel:
                # Starting and streaming are one thing to a TV: a channel is coming. Said once,
                # when the play first has one or comes back to one from a picture of ChannelBin's.
                if was_state not in on_channel:
                    events.append(('play-started', view))
            elif state in (output_feed.STATE_WAITING, output_feed.STATE_CARD):
                events.append(('play-waiting', view))
            elif state == output_feed.STATE_SHOWING:
                events.append(('play-showing', view))
            elif state == output_feed.STATE_STOPPED:
                events.append(('play-ended', view))
            else:
                raise ValueError(f'Unknown play state "{state}"')
        known = {s.play_id for s in plays}
        for play_id in [p for p in self.seen if p not in known]:
            del self.seen[play_id]
        return events


# ── The event stream ───────────────────────────────────────────────────────────────────────

_events_lock = threading.Lock()
_listeners: dict = {}       # device id -> [queue.Queue]
_NUDGE = 'nudge'            # something an owner changed may have changed the channel list
_CLOSE = 'close'            # the TV may no longer listen


def _subscribe(device_id: int) -> queue.Queue:
    q = queue.Queue(maxsize=EVENT_QUEUE_MAX)
    with _events_lock:
        _listeners.setdefault(device_id, []).append(q)
    return q


def _unsubscribe(device_id: int, q: queue.Queue) -> None:
    with _events_lock:
        queues = _listeners.get(device_id, [])
        if q in queues:
            queues.remove(q)
        if not queues:
            _listeners.pop(device_id, None)


def _tell(device_id: Optional[int], word: str) -> None:
    with _events_lock:
        targets = [q for did, queues in _listeners.items() if device_id in (None, did) for q in queues]
    for q in targets:
        try:
            q.put_nowait(word)
        except queue.Full:
            # A stream that is not reading: its next version check or keepalive finds out.
            pass


def catalog_may_have_changed() -> None:
    """An owner changed something (output_feed.forget_answers()): every open stream reads its
    versions again shortly. A put_nowait per stream and nothing else; nothing with no TV on."""
    _tell(None, _NUDGE)


def close_streams(device_id: Optional[int] = None) -> None:
    """End one TV's event streams, or every TV's."""
    _tell(device_id, _CLOSE)


def listening_count() -> int:
    with _events_lock:
        return sum(len(queues) for queues in _listeners.values())


def sse(event: str, data: dict) -> str:
    return f'event: {event}\ndata: {json.dumps(data)}\n\n'


def _versions(app, token: str) -> Optional[tuple]:
    """(catalog version, guide version) for the TV holding `token` as things stand, or None when
    it may no longer listen. In an app context of its own, so the stream holds no database
    session between looks."""
    from .config import load_config
    with app.app_context():
        cfg = load_config()
        device = device_for(cfg, token)
        if device is None:
            return None
        return catalog_answer(cfg, device.login)['version'], guide_version()


def events(app, device: Device, token: str):
    """The body of GET /events: server-sent events for one TV until it hangs up, is removed or
    its login is turned off. Runs after its request has ended; everything a look at its plays
    needs is in memory, and the versions are read in an app context of their own."""
    q = _subscribe(device.id)
    try:
        # What its plays and its versions are as the stream opens, before the first line goes
        # out: anything that differs after that line is an event.
        watch = _PlayWatch(device.id, device.login.full_refusals)
        last_alive = time.monotonic()
        check_at = None         # when a change that was announced is looked for; None: none was
        try:
            versions = _versions(app, token)
        except SQLAlchemyError as exc:
            log.warning('Player API: the event stream of device %d could not read its versions '
                        'as it opened, and tries again: %s', device.id, exc)
            versions = None
        else:
            if versions is None:
                return
        # The first yield is inside the try: a TV that leaves before it closes the generator
        # here, and only the finally lets go of its queue.
        yield 'retry: 3000\n\n: connected\n\n'
        while True:
            try:
                word = q.get(timeout=EVENT_TICK_SECONDS)
            except queue.Empty:
                word = None
            now = time.monotonic()
            if word == _CLOSE:
                return
            if word == _NUDGE and check_at is None:
                check_at = now + EVENT_SETTLE_SECONDS
            for name, data in watch.look():
                yield sse(name, data)
            alive_due = now - last_alive >= EVENT_KEEPALIVE_SECONDS
            if alive_due or (check_at is not None and now >= check_at):
                check_at = None
                try:
                    found = _versions(app, token)
                except SQLAlchemyError as exc:
                    # Its next keepalive reads them again.
                    log.warning('Player API: the event stream of device %d could not read its '
                                'versions, and tries again: %s', device.id, exc)
                    found = versions
                else:
                    if found is None:
                        return
                if versions is not None and found is not None:
                    if found[0] != versions[0]:
                        yield sse('catalog-changed', {'version': found[0]})
                    if found[1] != versions[1]:
                        yield sse('guide-changed', {'version': found[1]})
                versions = found
            if alive_due:
                last_alive = now
                yield ': keepalive\n\n'
    finally:
        _unsubscribe(device.id, q)


def reset_for_tests() -> None:
    with _pair_lock:
        _pending.clear()
    with _events_lock:
        _listeners.clear()
    with _seen_lock:
        _seen_written.clear()
