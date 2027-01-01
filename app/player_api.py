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
  (output_feed.note_player_reading()). They are shown and nothing acts on one; every one is
  written with the play's line to be measured (PlayerStretchReadings, dev/changelog/2468).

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

from . import output_feed, play_moves, player_messages, player_recordings, player_settings
from .db_utils import retry_on_locked
from .fmt_utils import counted
from .tz_utils import to_naive_utc

log = logging.getLogger(__name__)

#: The API's own version: `/api/player/v1/`. It only ever gains things; a change that would
#: break an installed app is a `/v2` beside it.
API_VERSION = 1
#: What this server can do, by name, so an app newer than its server hides what it lacks.
CAPABILITIES = ('pairing', 'catalog', 'guide', 'stream', 'events', 'readings', 'move', 'stopped',
                'app_update', 'facts', 'record', 'recordings', 'still_watching',
                'messages', 'reopen', 'channel_events', 'coming', 'hides', 'event_sort', 'game_rows',
                'settings', 'instance', 'rewind', 'commercials')

PAIR_CODE_SECONDS = 600
PAIR_CODE_LENGTH = 6
#: No 0, O, 1 or I: the code is read off a TV across a room and typed on a phone.
PAIR_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
#: The most codes nobody has typed yet waiting at once, counted apart for the home network and
#: for the public port (app/public_listener.py). A bound on memory, not a pace: a code costs
#: nothing until a person types it, and one past the bound replaces the oldest on its own side. Apart, so that nobody
#: on the internet can ask for codes until the one a TV at home is showing is pushed out.
MAX_PENDING_PAIRS = 50
#: The most codes one address may have waiting through the public port, an IPv6 address
#: counted by its /64 as a lockout counts it (auth.lockout_key()). A TV shows one code at a
#: time, so one more than this replaces that address's own oldest and nobody else's: pushing
#: out a stranger's code takes a share of MAX_PENDING_PAIRS addresses, not one.
PAIR_CODES_PER_OUTSIDE_ADDRESS = 3

NAME_MAX = 100
VERSION_MAX = 40
PLAY_ID_MAX = 64

#: How often a TV's event stream looks at its plays.
EVENT_TICK_SECONDS = 0.5
#: How often a TV is told how far the answers about commercials have come while they say nothing
#: new. A commercial beginning or ending is said at the next look.
COMMERCIALS_SECONDS = 2.0
#: A comment line this often keeps a proxy from closing the stream, and is when the stream
#: asks again whether its TV may still listen (its login turned off, the TV removed).
EVENT_KEEPALIVE_SECONDS = 15.0
#: How long after a change the versions are read again: a save that writes several things
#: reaches the TV as one event. With no change announced they are read at each keepalive, for
#: what nothing announces (a finished guide import).
EVENT_SETTLE_SECONDS = 2.0
EVENT_QUEUE_MAX = 50
#: The most event streams one TV holds open. Each is a thread held for as long as it is open,
#: and an app holds one, or two for the moment a reconnect overlaps the stream it replaces. One
#: more closes that TV's oldest, so a token cannot be used to hold threads without end and a
#: TV whose old connection died without a word is never the one refused (dev/changelog/2307).
MAX_EVENT_STREAMS_PER_DEVICE = 4
#: The largest body a request to the player API may carry: a reading or a move's answer is a
#: few hundred bytes, and the open routes are asked by anyone who can reach the port.
MAX_BODY_BYTES = 64 * 1024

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
    output_feed.KIND_LISTED: 'channel', output_feed.KIND_LISTED_GROUP: 'merged',
    output_feed.KIND_SPORTS: 'sports', output_feed.KIND_UP_NEXT: 'up_next',
    output_feed.KIND_PIP: 'pip',
}

ROUTE_PREFIX = '/api/player/v1'

#: A category's `sort` in the catalog: its sports channels are listed by when their games start.
SORT_EVENT_START = 'event_start'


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
    try:
        return to_naive_utc(when)
    except OverflowError:
        # Year 1 or 9999 with an offset that carries it past either end.
        return None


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
    # Asked for through the public port, and the key its address is counted under there.
    outside: bool = False
    address_key: str = ''
    token: str = ''
    device: Optional[dict] = None


_pair_lock = threading.Lock()
_pending: dict = {}     # code -> _Pending


def _prune_pending_locked(now: float) -> None:
    for code in [c for c, p in _pending.items() if now - p.made_mono >= PAIR_CODE_SECONDS]:
        del _pending[code]


def clean_version(value) -> str:
    return value.strip()[:VERSION_MAX] if isinstance(value, str) else ''


def start_pairing(address: str, app_version: str = '', outside: bool = False) -> dict:
    """A new code for a TV to show: {'code', 'poll', 'expires_in', 'pair_path', 'outside'}.
    `poll` is the secret the TV asks again with (poll_pairing()), so knowing a code off
    someone's screen is not enough to take its token. `pair_path` is the page that takes the
    code, for the TV's QR code, built onto the address the person typed into the TV.

    `outside` is a request that came in on the public port. That port serves no page, so its
    `pair_path` is empty and the TV shows no QR code: the code is read out to whoever runs
    ChannelBin. Its codes are bounded apart from the home network's and per address
    (MAX_PENDING_PAIRS, PAIR_CODES_PER_OUTSIDE_ADDRESS)."""
    secret = secrets.token_urlsafe(24)
    now = time.monotonic()
    key = ''
    if outside:
        from .auth import lockout_key
        key = lockout_key(address)
    with _pair_lock:
        _prune_pending_locked(now)

        def oldest(pool):
            return min(pool, key=lambda p: p.made_mono)

        # Only a code nobody has typed yet counts and can be pushed out. One a person has
        # typed holds its TV's token for the seconds until the TV's next ask, and only the
        # owner can make one.
        side = [p for p in _pending.values() if p.outside == outside and not p.token]
        if outside:
            own = [p for p in side if p.address_key == key]
            while len(own) >= PAIR_CODES_PER_OUTSIDE_ADDRESS:
                gone = oldest(own)
                own.remove(gone)
                side.remove(gone)
                del _pending[gone.code]
        pushed = 0
        while len(side) >= MAX_PENDING_PAIRS:
            gone = oldest(side)
            side.remove(gone)
            del _pending[gone.code]
            pushed += 1
        say = bool(pushed and outside and _pushed_out_is_news(now))
        code = ''.join(secrets.choice(PAIR_ALPHABET) for _ in range(PAIR_CODE_LENGTH))
        while code in _pending:
            code = ''.join(secrets.choice(PAIR_ALPHABET) for _ in range(PAIR_CODE_LENGTH))
        _pending[code] = _Pending(code, token_hash(secret), now, address, clean_version(app_version),
                                  outside=outside, address_key=key)
    if say:
        log.warning('Player API: %d pairing codes are waiting from outside the home network, so '
                    'the oldest was dropped to make room for one asked for from %s. A TV shows '
                    'one code at a time, so this many means something is asking for codes over '
                    'and over, and a real TV outside may find its code gone before it is typed. '
                    'No code is worth anything until you type it. (Said at most every %d '
                    'minutes.)', MAX_PENDING_PAIRS, address or 'an unknown address',
                    PUSHED_OUT_LOG_SECONDS // 60)
    return {'code': code, 'poll': secret, 'expires_in': PAIR_CODE_SECONDS,
            'pair_path': '' if outside else f'/iptv-output?pair={code}', 'outside': outside}


#: A code pushed out on the public port's side is logged at most this often.
PUSHED_OUT_LOG_SECONDS = 600
_pushed_logged = {'at': None}


def _pushed_out_is_news(now: float) -> bool:
    """Whether to log a pushed-out outside code now. Caller holds _pair_lock."""
    last = _pushed_logged['at']
    if last is not None and now - last < PUSHED_OUT_LOG_SECONDS:
        return False
    _pushed_logged['at'] = now
    return True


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


def claim(code, name, login_id, settings_from=None) -> dict:
    """A person typed `code` on the IPTV Output page: make the TV's row on `login_id` and leave
    its token for the TV's next poll. Returns the device as device_view() draws it. Raises
    PairRefused, with nothing written, for a code that is not waiting, a name that will not do
    or a login that is gone. `settings_from` is a TV of that login whose settings the new one
    starts with (app/player_settings.py), None for its own."""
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
        address, app_version, outside = found.address, found.app_version, found.outside
    token = secrets.token_urlsafe(32)

    @retry_on_locked()
    def _create_and_commit():
        login = db.session.get(OutputFeedLogin, login_id) if isinstance(login_id, int) else None
        if login is None:
            return None
        copied = None
        if settings_from is not None:
            copied = player_settings.to_copy(settings_from, login.id)
            if copied is None:
                raise PairRefused('The TV to copy settings from is no longer on that login. Pick another.', 409)
        row = PlayerDevice(name=name, token_hash=token_hash(token), login_id=login.id,
                           paired_at=datetime.utcnow(), last_address=address[:64] or None,
                           app_version=app_version or None, app_settings=copied)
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
    log.info('Player API: the TV "%s" (device %d) was paired on login %s, from %s%s', made['name'],
             made['id'], made['login'], address or 'an unknown address',
             ', through the public port' if outside else '')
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


def note_decoders(device_id: int, decoders: dict) -> None:
    """Keep what a TV said it can decode (player_recordings.clean_decoders() checked it), on
    its row. Written only when it differs from what is held: an app says it at every start."""
    from . import db
    from .database import PlayerDevice
    text = json.dumps(decoders, sort_keys=True)

    @retry_on_locked()
    def _store_and_commit():
        row = db.session.get(PlayerDevice, device_id)
        if row is None or row.decoders == text:
            return
        row.decoders = text
        db.session.commit()

    _store_and_commit()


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
        player_recordings.device_gone(device_id)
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
        player_messages.forget_devices([device_id])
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
    player_messages.forget_devices([row.id for row in rows])
    for row in rows:
        db.session.delete(row)
    return [row.id for row in rows]


def login_forgotten(device_ids) -> None:
    """After the commit that deleted a login and its TVs (forget_login()): close their streams.
    Their plays ended with the login's (output_feed.stop_login())."""
    _after_removed(device_ids)
    if device_ids:
        log.info('Player API: %s went with their login', counted(len(device_ids), 'TV'))


def rights_changed(login_id: int) -> None:
    """After the commit that changed what a login's TVs may do (whether it is a guest's, what a
    guest's may do, its two recording switches): close their event streams, which hold the answer they opened with. Each TV opens its own again
    within seconds and asks what it may do and for its play's state, as after any reconnect. No play ends."""
    from .database import PlayerDevice
    for (device_id,) in PlayerDevice.query.filter_by(login_id=login_id).with_entities(PlayerDevice.id):
        close_streams(device_id)


def turned_off() -> int:
    """The player API was switched off: every TV's play ends and every event stream closes.
    Returns how many plays ended. The TVs stay paired."""
    ended = 0
    for session in output_feed.live_sessions():
        if session.device_id is not None:
            ended += output_feed.stop_device(session.device_id, output_feed.REASON_DISABLED,
                                             'The player API was turned off.')
    player_recordings.every_device_gone()
    close_streams()
    return ended


def turned_private() -> int:
    """ChannelBin TV was switched off the public port: every play that came in there on a TV
    ends and every event stream closes, so nothing asked for from outside outlives the switch.
    A TV at home asks for its stream again within seconds. Returns how many plays ended."""
    ended = 0
    for session in output_feed.live_sessions():
        if session.device_id is not None and session.public:
            if output_feed.stop_session(session.id, output_feed.REASON_NOT_PUBLIC):
                ended += 1
    # A recording's play does not keep which port it came in on, so every TV's ends: one at
    # home asks again, as it does for its event stream.
    player_recordings.every_device_gone()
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
    # A TV watching a recording holds no provider connection and is no play of the relay's.
    on_recording = {w['device_id']: w['recording'] for w in player_recordings.watching()}
    out = []
    for row in rows:
        login = logins.get(row.login_id)
        out.append({
            'id': row.id, 'name': row.name, 'initials': initials(row.name),
            'login_id': row.login_id, 'has_settings': row.app_settings is not None,
            'login': login_words(login.name, login.username) if login is not None else '',
            'login_on': bool(login is not None and login.enabled),
            'playing': playing.get(row.id, 0), 'listening': row.id in listening,
            'recording': on_recording.get(row.id, ''),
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
    if row.kind in output_feed.SINGLE_KINDS + output_feed.MERGED_KINDS:
        return f'{ROUTE_PREFIX}/logo/{row.logo_channel_id}' if row.logo_channel_id is not None else ''
    raise ValueError(f'unknown feed row kind {row.kind!r}')


def _catalog_built(cfg, login) -> dict:
    """The login's channel list and its version: the output's own catalog, arranged and
    numbered as an IPTV player on this login gets it. The version is a hash of everything in
    it, so it moves when and only when the list a TV would draw does."""
    from .output_arrangement import tv_games, tv_hiding, tv_sorting
    rows = output_feed.catalog(cfg, login=login)
    hiding, sorting, games = tv_hiding(), tv_sorting(), tv_games()
    by_category: dict = {}
    for cid, name in output_feed.categories(rows):
        hours = hiding.get(int(cid))
        by_category[cid] = {'id': int(cid), 'name': name, 'channels': [],
                            'hides': {'hours_before': hours} if hours is not None else None,
                            'sort': SORT_EVENT_START if int(cid) in sorting else None,
                            'games': games.get(int(cid))}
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
            'category': program.category, 'rating': program.rating, 'live': program.live,
            'new': program.new,
            # The listing's own id, which Record names (GET /record-options?program=); None
            # for a program of ChannelBin's own channels, which has no listing.
            'id': program.entry_id}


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


def _event_view(event) -> dict:
    game = event.game
    return {'start': utc_text(event.start), 'stop': utc_text(event.stop),
            'day': event.day.isoformat() if event.day is not None else None,
            'title': event.title, 'from': event.source,
            'game': {'id': game.id, 'name': game.name, 'league': game.league, 'short': game.short} if game is not None else None}


def _channel_events_built(cfg, login, now: datetime) -> list:
    from .channel_events import events_on
    from .output_arrangement import tv_games, tv_hiding, tv_sorting
    rows = output_feed.catalog(cfg, login=login)
    hiding, by_event = tv_hiding(), tv_sorting() | set(tv_games())
    found = events_on(rows, cfg, login.accounts, now)
    return [(row.feed_id, found[row.feed_id], hiding.get(row.category_id),
             row.kind == output_feed.KIND_SPORTS and row.category_id in by_event,
             {'state': found[row.feed_id].state, 'guide': found[row.feed_id].guide,
              'events': [_event_view(e) for e in found[row.feed_id].events if e.stop is None or e.stop > now]})
            for row in rows]


def watched_feeds() -> set:
    """The feed ids someone is watching now, on a TV or any other IPTV player."""
    return {session.feed_id for session in output_feed.live_sessions()}


def channel_events(cfg, login, now: Optional[datetime] = None) -> dict:
    """{feed id as text: {state, guide, events}} for every channel of the login: what is really on
    it and when, with its guide's filler left out (app/channel_events.py). Kept for a minute beside
    the catalog, and never part of its version, which would then move with every event.

    In a category that hides its channels with nothing on, each channel that can be hidden also has
    `shown`, the times it is up, and `over`, an event just over that may be running long. A sports
    channel in a category sorted by event start, or whose rows go by their games, has `over` too,
    which keeps its place and its name there. Those two are worked out at each ask, since who is watching what is not kept."""
    from .channel_events import WATCHED_FOR, GRACE, last_over, shown_times
    from .tz_utils import get_display_tz
    now = now or datetime.utcnow()
    kept = output_feed.kept_answer(('player-events',) + output_feed.login_key(login),
                                   lambda: _channel_events_built(cfg, login, now))
    watched, tz, out = watched_feeds(), get_display_tz(), {}
    for feed_id, one, hours, by_event, view in kept:
        times = shown_times(one, hours, now, tz, feed_id in watched) if hours is not None else None
        if times is not None:
            view = {**view, 'shown': [{'from': utc_text(start), 'until': utc_text(until)} for start, until in times]}
        if times is not None or by_event:
            view = {**view, 'over': None}
            # Asked again here: one can end in the minute the rest is kept for.
            over = last_over([*one.events, *([one.over] if one.over is not None else [])], now)
            until = over.stop + GRACE if over is not None else now
            if over is not None and feed_id in watched:
                until = max(until, now + WATCHED_FOR)
            until = min([until, *(e.start for e in one.events if e.start is not None and e.start > now)])
            if until > now:
                view['over'] = {**_event_view(over), 'until': utc_text(until)}
        out[str(feed_id)] = view
    return out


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


@dataclass(frozen=True)
class _GuideRow:
    """What output_feed.guide_programs() reads of an ordinary channel's feed row, and nothing of
    the database's: a kept answer outlives the request that built it."""
    feed_id: int
    kind: str
    listings_provider_channel_id: Optional[int]


def _guide_rows_built(cfg, login) -> tuple:
    """({feed id: _GuideRow} for the login's ordinary channels, the feed ids of ChannelBin's own)."""
    listed, own = {}, set()
    for row in output_feed.catalog(cfg, login=login):
        if row.kind in output_feed.OWN_GUIDE_KINDS:
            own.add(row.feed_id)
        else:
            listed[row.feed_id] = _GuideRow(row.feed_id, row.kind, row.listings_provider_channel_id)
    return listed, frozenset(own)


def _own_programs_built(cfg, login) -> dict:
    """{feed id: [GuideProgram]} of ChannelBin's own channels over the whole guide the output sends."""
    rows = [row for row in output_feed.catalog(cfg, login=login) if row.kind in output_feed.OWN_GUIDE_KINDS]
    programs: dict = {}
    for program in output_feed.guide_programs(rows, cfg, datetime.utcnow(), login.accounts):
        programs.setdefault(program.feed_id, []).append(program)
    return programs


def guide_answer(cfg, login, feed_ids, start: datetime, end: datetime, whole: bool = False) -> dict:
    """The programs of `feed_ids` that overlap start..end, for the channels among them that are
    the login's: {'programs': {feed id as text: [program]}}, each with the owner's tags it carries
    (accounts.tags_matching(), as the TV Guide's dots do) for a login told whole reasons: a tag's
    name is the owner's own.

    A TV asks for its guide in many small pieces at once, so the two costly parts, the channel
    list and the programs of ChannelBin's own channels, are kept for a minute and built once for
    every piece that arrives together (output_feed.kept_answer). Built per piece, sixteen asks
    took all 16 database connections and held up every page (dev/changelog/2478). What is left per
    piece is one listings query, over the channels it names, and the tags'."""
    from sqlalchemy.orm import selectinload
    from .accounts import tags_matching
    from .database import Tag
    tags = Tag.query.options(selectinload(Tag.patterns)).all() if whole else []
    # The guide's version is in the key, so the ask a finished import brings is answered from it.
    version = guide_version()
    key = output_feed.login_key(login) + (version,)
    listed, own = output_feed.kept_answer(('player-guide-rows',) + key, lambda: _guide_rows_built(cfg, login))
    wanted = set(feed_ids)
    programs: dict = {str(f): [] for f in wanted if f in listed or f in own}
    found = list(output_feed.guide_programs([listed[f] for f in wanted if f in listed], cfg, datetime.utcnow(),
                                            login.accounts, window=(start, end)))
    if wanted & own:
        ours = output_feed.kept_answer(('player-own-guide',) + key, lambda: _own_programs_built(cfg, login))
        # What is over by now is left out, as guide_programs() leaves it out of the listings.
        first = max(start, datetime.utcnow())
        found += [p for f in wanted & own for p in ours.get(f, ()) if p.stop > first and p.start < end]
    for program in found:
        tagged = tags_matching(tags, program.title, program.sub_title, program.description)
        programs[str(program.feed_id)].append(
            {**program_view(program), 'tags': [{'name': t['name'], 'color': t['color']} for t in tagged]})
    for each in programs.values():
        each.sort(key=lambda p: p['start'])
    return {'version': version, 'programs': programs}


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

def _waiting_words(session, whole: bool) -> str:
    """What a play on the waiting screen is waiting for. Why a game is held is Watching now's
    sentence, which can name a setting and how the accounts stand, so only a TV told whole
    reasons is sent it."""
    from .output_feed_view import _waiting_text
    if whole:
        return _waiting_text(session)
    if not session.waiting_for:
        return 'Nothing scheduled'
    if session.screen_held is None:
        return f'Waiting for {session.waiting_for}'
    return f'Waiting for {session.waiting_for}. It is on now, and starts here as soon as it can.'


def play_view(session, whole: bool, recordings: bool = False, may_move: bool = True) -> dict:
    """One play's state, from memory: what GET /plays/<play> answers and what the events carry.
    `whole` is the login's full_refusals at home and never on the public port: an end's
    `detail` is written for the owner (it can name pages, settings and folders), so a TV on a
    login without it, or outside the home network, gets the reason and its plain sentence only,
    as an IPTV player there does. `may_move` is whether its login may move a play at all
    (play_moves.may_move()): one that may not is offered no move and told so, and never when the
    play had nowhere to go anyway."""
    state = session.state
    offered = output_feed.move_offer(session) == output_feed.MOVE_OFFERED
    view = {'play': session.play_id, 'feed_id': session.feed_id, 'state': state.lower(),
            'channel': session.channel_name, 'moves': len(session.failovers),
            'move_offered': offered and may_move,
            'move_why': play_moves.NOT_ALLOWED_TEXT if offered and not may_move else output_feed.move_why(session),
            'text': '', 'ending': None,
            # The channel it moved to waits to be opened (output_feed.Ring.hold_for_reader()), for
            # an app that never heard the answer to its `move`.
            'reopen': session.live and session.ring.holding}
    rewind = output_feed.rewind_view(session, whole=whole)
    if rewind is not None:
        view['rewind'] = rewind
    left = output_feed.seconds_to_answer(session)
    if left is not None:
        view['ending'] = {'why': output_feed.REASON_NOT_WATCHING, 'seconds': left,
                          'text': 'Are you still watching?'}
    if state in (output_feed.STATE_STARTING, output_feed.STATE_STREAMING):
        pass
    elif state == output_feed.STATE_WAITING:
        view['text'] = _waiting_words(session, whole)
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
        if recordings and session.own_recording is not None:
            # It ended for a recording its own login made from a TV: the recording to offer in
            # its place, to a login that may watch recordings (`recordings`). The login's own,
            # so told whether or not it is told whole reasons.
            view['recording'] = {'id': session.own_recording[0], 'title': session.own_recording[1]}
    else:
        raise ValueError(f'Unknown play state "{state}"')
    return view


class _PlayWatch:
    """What one event stream last saw of its TV's plays, and the events a new look makes of the
    difference. Held by the stream's thread alone."""

    def __init__(self, device_id: int, whole: bool, recordings: bool = False, may_move: bool = True):
        self.device_id, self.whole, self.recordings = device_id, whole, recordings
        self.may_move = may_move
        # play id -> (state, how many moves it had made, whether "Are you still watching?" is up,
        # how many times ChannelBin put it back at live)
        self.seen: dict = {}
        # play id -> (what commercials_view() counts on from, what its last one said, when)
        self.commercials: dict = {}
        self.look(first=True)

    def look(self, first: bool = False) -> list:
        """The events since the last look, oldest first. The first look only remembers: after a
        reconnect a TV asks for its play's state and never for what it missed."""
        events = []
        plays = output_feed.device_plays(self.device_id)
        for session in plays:
            if not first:
                events += self._commercials(session)
            view = play_view(session, self.whole, self.recordings, self.may_move)
            state = view['state'].upper()
            asked = view['ending'] is not None
            moves = list(session.failovers)
            turns = session.rewind_turns
            before = self.seen.get(session.play_id)
            self.seen[session.play_id] = (state, len(moves), asked, turns)
            if first or before == (state, len(moves), asked, turns):
                continue
            was_state, was_moves, was_asked, was_turns = before if before is not None else (None, 0, False, 0)
            if turns != was_turns and state != output_feed.STATE_STOPPED:
                # ChannelBin put a play that was behind back at live: the TV says why.
                events.append(('play-live', view))
            for move in moves[was_moves:]:
                from_name, to_name, reason = move[:3]
                events.append(('play-moved', {**view, 'from': from_name, 'to': to_name, 'reason': reason,
                                              'text': output_feed.move_text(*move, whole=self.whole)}))
            if asked and not was_asked:
                events.append(('play-ending', view))
            elif was_asked and not asked and state != output_feed.STATE_STOPPED:
                events.append(('play-kept', view))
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
            self.commercials.pop(play_id, None)
        return events

    def _commercials(self, session) -> list:
        """What is new of the commercials on one play: everything at the stream's first look and after
        a new response, then what came since, every COMMERCIALS_SECONDS or as soon as one begins or
        ends."""
        told, was, at = self.commercials.get(session.play_id, (None, None, float('-inf')))
        view, now_told = output_feed.commercials_view(session, told)
        if view is None:
            return []
        says = (now_told[:3], *(view[k] for k in ('on', 'why', 'mute', 'sport')))
        now = time.monotonic()
        if says == was and len(view['spans']) < 2 and (now_told == told or now - at < COMMERCIALS_SECONDS):
            return []
        self.commercials[session.play_id] = (now_told, says, now)
        return [('play-commercials', {'play': session.play_id, 'feed_id': session.feed_id, 'commercials': view})]


# ── The event stream ───────────────────────────────────────────────────────────────────────

_events_lock = threading.Lock()
_listeners: dict = {}       # device id -> [queue.Queue]
_NUDGE = 'nudge'            # something an owner changed may have changed the channel list
_CLOSE = 'close'            # the TV may no longer listen


def _subscribe(device_id: int) -> queue.Queue:
    q = queue.Queue(maxsize=EVENT_QUEUE_MAX)
    with _events_lock:
        queues = _listeners.setdefault(device_id, [])
        queues.append(q)
        extra = queues[:-MAX_EVENT_STREAMS_PER_DEVICE]
        del queues[:-MAX_EVENT_STREAMS_PER_DEVICE]
    for old in extra:
        # Off the list already, so it is told here and by nobody else. A queue too full to
        # take the word belongs to a stream that is not reading: make room and say it.
        while True:
            try:
                old.put_nowait(_CLOSE)
                break
            except queue.Full:
                try:
                    old.get_nowait()
                except queue.Empty:
                    pass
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


def facts(cfg=None) -> dict:
    """What the readiness check and the support bundle read of the player API, gathered once
    (app/readiness.py, app/support_bundle.py; DESIGN-output-feed.md 12, "Self-contained in
    visibility"). Counts and version strings only, never a TV's name or address. One query
    while the switch is on, none while it is off."""
    from .database import PlayerDevice
    from .player_app import current, is_older, needs_hand_install
    from . import public_listener
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    out = {'switched_on': switched_on(cfg),
           'output_on': output_feed.is_enabled(output_feed.feed_config(cfg)),
           'public': public_listener.service_public(cfg, public_listener.SERVICE_PLAYER_API),
           'tvs_paired': 0, 'tvs_on_now': 0, 'event_streams_open': 0, 'plays_now': 0,
           'watching_recordings': 0, 'held_build': '', 'app_versions': {},
           'behind': 0, 'by_hand': 0}
    if not out['switched_on']:
        return out
    newest = current()
    out['held_build'] = newest.version if newest is not None else ''
    for (version,) in PlayerDevice.query.with_entities(PlayerDevice.app_version):
        out['tvs_paired'] += 1
        version = version or ''
        out['app_versions'][version or 'not said'] = out['app_versions'].get(version or 'not said', 0) + 1
        if is_older(version, newest):
            out['behind'] += 1
            out['by_hand'] += needs_hand_install(version, newest)
    out['tvs_on_now'] = len(tvs_on_now())
    out['event_streams_open'] = listening_count()
    out['plays_now'] = sum(1 for s in output_feed.live_sessions() if s.device_id is not None)
    out['watching_recordings'] = len(player_recordings.watching())
    return out


def catalog_may_have_changed() -> None:
    """An owner changed something (output_feed.forget_answers()): every open stream reads its
    versions again shortly. A put_nowait per stream and nothing else; nothing with no TV on."""
    _tell(None, _NUDGE)


def messages_changed(device_ids) -> None:
    """A message was sent to these TVs, or taken off them (app/player_messages.py): their open
    streams read their versions again within EVENT_SETTLE_SECONDS."""
    for device_id in device_ids:
        _tell(device_id, _NUDGE)


def settings_changed(device_id: int) -> None:
    """The website changed a TV's settings (app/player_settings.py): its open stream reads its
    versions again within EVENT_SETTLE_SECONDS."""
    _tell(device_id, _NUDGE)


def tvs_on_now() -> set:
    """The ids of the TVs with ChannelBin TV open: listening, playing, or watching a recording."""
    with _events_lock:
        on = {device_id for device_id, queues in _listeners.items() if queues}
    on.update(s.device_id for s in output_feed.live_sessions() if s.device_id is not None)
    on.update(w['device_id'] for w in player_recordings.watching())
    return on


def close_streams(device_id: Optional[int] = None) -> None:
    """End one TV's event streams, or every TV's."""
    _tell(device_id, _CLOSE)


def listening_count() -> int:
    with _events_lock:
        return sum(len(queues) for queues in _listeners.values())


def sse(event: str, data: dict) -> str:
    return f'event: {event}\ndata: {json.dumps(data)}\n\n'


def _versions(app, token: str) -> Optional[tuple]:
    """(catalog version, guide version, recordings version, messages version, settings version)
    for the TV holding `token` as things stand, or None when it may no longer listen. The recordings version is ''
    for a login that may not watch recordings, so nothing about them reaches its TV. In an app
    context of its own, so the stream holds no database session between looks."""
    from .config import load_config
    with app.app_context():
        cfg = load_config()
        device = device_for(cfg, token)
        if device is None:
            return None
        recordings = player_recordings.version() if device.login.can_watch_recordings else ''
        return (catalog_answer(cfg, device.login)['version'], guide_version(), recordings,
                player_messages.version(device.id), player_settings.version(device.id))


def _device_again(app, token: str, device: Device) -> Optional[Device]:
    """device_for() in an app context of its own, None when the TV may no longer listen; `device`,
    as the gate read it, when the database cannot be asked."""
    from .config import load_config
    try:
        with app.app_context():
            return device_for(load_config(), token)
    except SQLAlchemyError as exc:
        log.warning('Player API: the event stream of device %d could not read its login as it opened, '
                    'and uses the one its request came in with: %s', device.id, exc)
        return device


def events(app, device: Device, token: str, whole: bool):
    """The body of GET /events: server-sent events for one TV until it hangs up, is removed or
    its login is turned off. `whole` is play_view()'s: whether this TV is told the owner's own
    words. Runs after its request has ended; everything a look at its plays needs is in memory,
    and the versions are read in an app context of their own."""
    q = _subscribe(device.id)
    try:
        # Its login as it stands now that a change can reach this stream (rights_changed()): one
        # saved between the gate's read and _subscribe() closed no stream.
        device = _device_again(app, token, device)
        if device is None:
            return
        # What its plays and its versions are as the stream opens, before the first line goes
        # out: anything that differs after that line is an event.
        watch = _PlayWatch(device.id, whole, device.login.can_watch_recordings,
                           play_moves.may_move(play_moves.move_rule(device.login)))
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
                    if found[2] != versions[2]:
                        yield sse('recordings-changed', {'version': found[2]})
                    if found[3] != versions[3]:
                        yield sse('messages-changed', {'version': found[3]})
                    if found[4] != versions[4]:
                        yield sse('settings-changed', {'version': found[4]})
                versions = found
            if alive_due:
                last_alive = now
                yield ': keepalive\n\n'
    finally:
        _unsubscribe(device.id, q)


def reset_for_tests() -> None:
    with _pair_lock:
        _pending.clear()
        _pushed_logged['at'] = None
    with _events_lock:
        _listeners.clear()
    with _seen_lock:
        _seen_written.clear()
