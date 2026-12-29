"""Generic account sync orchestration - shared by M3U and Xtream accounts.

Handles channel/EPG sync dispatch, M3U playlist parsing, XMLTV import,
URL normalization, and filename templating. Code specific to the Xtream API
(the HTTP client, dump/debug tooling) lives in app/xtream_client.py and is
imported here lazily to avoid a circular import.
"""
import bisect
import functools
import gzip
import hashlib
import json
import math
import os
import re
import logging
import threading
import time
import traceback
import zlib
import defusedxml.ElementTree as ET
from defusedxml.common import DefusedXmlException
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from typing import NamedTuple

import requests
# Bound at import: a test that replaces this module's `requests` must not also replace the
# class a failure is recognized by.
from requests.exceptions import RequestException
from sqlalchemy import delete as sa_delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from .config import load_config, config_default
from . import admission, db, duplicate_streams
from .catchup import of_stream as catchup_of_stream
from .account_links import (clear_rolled_alert_after_sync, host_list, list_playlist_rows,
                            note_playlist_changes, playlist_facts, render_host,
                            rerender_stream_urls)
from .database import (
    Account, Alert, Channel, ChannelEvent, EPGEntry, AccountSyncLog,
    EpgAlternateEntry, EpgSource, EpgSourceRefresh, EPG_SOURCE_PROVIDER, EPG_SOURCE_URL,
    ProviderChannel,
    EPG_STATUS_FAILED, EPG_STATUS_OK, EPG_STATUS_REFUSED, EPG_STATUS_TRUNCATED,
    Recording,
    CHANNEL_URL_CHANGED,
    REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED,
    ACCOUNT_STATUS_SYNCING, ACCOUNT_STATUS_OK, ACCOUNT_STATUS_ERROR, ACCOUNT_STATUS_UNSYNCED,
    SYNC_LOG_IN_PROGRESS, SYNC_LOG_SUCCESS, SYNC_LOG_PARTIAL, SYNC_LOG_ERROR,
    SYNC_LOG_CANCELLED, SYNC_LOG_SKIPPED, SYNC_LOG_IMPORTED,
)
from .db_utils import chunked, current_wal_size_bytes, retry_on_locked
from .epg_sources import (
    channel_offsets,
    DISTINCT_TITLE_CAP, EXPIRY_PASSED, EXPIRY_SOON, UPCOMING_TITLES, Coverage, DirectoryRow,
    key_answers,
    IgnoredId, account_pc_ids, lineup_only_pc_ids, apply_winners, lead_row_ids, case_sensitive_matching, demote_others, ignores,
    load_units, settle_owed_guides, unit_candidates, unit_key,
    directory_coverage, drop_alternates, expiry_state, owner_label,
    ensure_provider_source, file_id_for, held_coverage, holding_rows, make_room_rows, start_guides_now,
    norm_key, of_source, pick_listed_id, place_stretches, promote,
    retire_expired_listings,
    provider_xmltv_url, prune_refresh_history, refresh_source_counts, resolve_row,
    sources_refreshed_by_sync,
    subscriber_ids, subscriptions_for, sources_without_directory, take_write_lock,
    unrefreshed_sources_in_use, write_directory,
)
from .fmt_utils import fmt_bytes, plural
from .tz_utils import (format_local, full_date_label, get_display_tz, is_24h, parse_epoch_utc,
                       to_local, to_naive_utc)
from .url_utils import mask_account_urls_in_text, mask_creds, mask_creds_in_text, mask_url_path

log = logging.getLogger(__name__)

_sync_locks: dict[int, threading.Lock] = {}
_sync_threads: dict[int, threading.Thread] = {}
_sync_stop_events: dict[int, threading.Event] = {}
# Why a cancel was requested, set by cancel_sync and consumed by _mark_sync_cancelled.
# The cancelling caller and the thread that writes the cancelled state are different
# threads, so the reason has to travel out-of-band or the stored message lies about
# who cancelled (a recording preempting a sync is not "cancelled by user").
_sync_cancel_reasons: dict[int, str] = {}
# Live progress for an in-flight sync - {'phase': 'channels'|'epg', 'done': int,
# 'total': int|None}. 'total' is None for the EPG phase: the XMLTV parse is a streaming
# iterparse with no upfront count. Read by dashboard.py's nav-status chip (Product
# Principle 1 - a sync that's hung looks identical to one that's healthy without this).
_sync_progress: dict[int, dict] = {}
_sync_locks_mutex = threading.Lock()
# One refresh of a source at a time, whichever path started it: its owner's sync, its own
# job, or Refresh now. Admission keeps two syncs apart, but a manual Sync now is forced past
# admission, so it can meet a source refresh that started first (dev/changelog/1104).
_source_locks: dict[int, threading.Lock] = {}

_DEFAULT_CANCEL_REASON = 'Cancelled by user'


class SyncCancelled(Exception):
    """A sync phase saw its stop event and stopped where it stood.

    Raised rather than returned so a cancel can unwind out of the middle of a phase
    without every layer between it and _do_sync having to carry a sentinel back up.
    Safe inside a retry_on_locked closure: that decorator only catches OperationalError,
    so this propagates untouched and the closure's own uncommitted work is discarded by
    the rollback _mark_sync_cancelled does first.

    The message is the phase's own account of what it left behind, which _do_sync appends
    to the stored cancellation reason. It differs per phase and the difference matters to
    the user: stopping a channel upsert saves nothing at all, stopping the EPG import
    before its delete keeps the previous guide, and stopping it after that delete does not.
    """


# What a stopped phase left behind, appended to the stored cancellation reason. Named
# constants because both channel-sync branches of _do_sync would otherwise spell the same
# sentence twice, and because the wording is the user-facing half of the cancel.
_CANCEL_LEFT_NOTHING = 'no changes were saved.'
_CANCEL_KEPT_EPG = ('the channel list was updated; the EPG import stopped before it changed '
                    'anything, so the previous guide data was kept.')
# How many <programme> elements the collapse guard's count pass reads between cancel polls.
# It matches the import loop's own 500-entry checkpoint so both phases answer a cancel with
# the same responsiveness, and it is a count of elements read rather than of entries matched
# so a feed whose channels mostly do not match still polls.
_CANCEL_POLL_PROGRAMS = 500


def _raise_if_cancelled(stop_event: threading.Event | None, detail: str = '') -> None:
    """Stop this sync here if it has been cancelled. `detail` describes what was left behind.

    Event.is_set() is a plain attribute read with no lock and no I/O, which is what makes
    it safe to call from inside the per-row loops (CLAUDE.md "no hidden I/O in per-row
    loops") - though every caller in this module still throttles it to a checkpoint that
    already exists rather than paying it 80,000 times.
    """
    if stop_event is not None and stop_event.is_set():
        raise SyncCancelled(detail)


def _get_source_lock(source_id: int) -> threading.Lock:
    with _sync_locks_mutex:
        return _source_locks.setdefault(source_id, threading.Lock())


def _get_sync_lock(account_id: int) -> threading.Lock:
    with _sync_locks_mutex:
        if account_id not in _sync_locks:
            _sync_locks[account_id] = threading.Lock()
        return _sync_locks[account_id]


def syncing_here(account_id: int) -> bool:
    """Whether this process is syncing the account, whatever its stored status says."""
    return _get_sync_lock(account_id).locked()


def refreshing_here(source_id: int) -> bool:
    """Whether this process is refreshing the EPG source, whatever its stored stamp says."""
    return _get_source_lock(source_id).locked()


def _set_sync_progress(account_id: int, phase: str, done: int, total: int | None) -> None:
    with _sync_locks_mutex:
        _sync_progress[account_id] = {'phase': phase, 'done': done, 'total': total}


def get_sync_progress(account_id: int) -> dict | None:
    """Live progress for account_id's in-flight sync, or None if there's nothing tracked
    yet (not syncing, or too early in the sync to have reached a checkpoint)."""
    with _sync_locks_mutex:
        return _sync_progress.get(account_id)


def sync_signature() -> str:
    """A short string that changes whenever any account's sync starts, finishes, fails or is
    cancelled. /api/nav-status carries it and /accounts renders the one its rows were read
    at, so the list page can tell it has gone stale without polling a page of its own
    (dev/changelog/921).

    Both halves are needed. The syncing set moves when a sync starts or ends; the newest
    sync-log id moves when one starts, which is the only trace left by a sync that starts
    and fails inside a single poll interval - the syncing set is the same at both polls.

    A third part follows the stream checks (app/stream_check.py): the newest one's id and
    status, and the running one's id and tested count, so the account page shows a check
    being asked for, moving channel by channel and ending without waiting for its minute
    re-render (dev/changelog/1665).

    A fourth part follows the host-check line (app/host_checks.py): it moves when a check
    starts, finishes or the line changes length, so both pages show the checks going by
    (dev/changelog/1674).

    A fifth follows the sync queue's line (app/sync_queue.py), so an account put in line or
    taken out shows on its row (dev/changelog/2243)."""
    from .database import AccountStreamCheck, STREAM_CHECK_RUNNING
    syncing = (db.session.query(Account.id)
               .filter(Account.status == ACCOUNT_STATUS_SYNCING)
               .order_by(Account.id).all())
    latest_log_id = db.session.query(func.max(AccountSyncLog.id)).scalar() or 0
    newest = (db.session.query(AccountStreamCheck.id, AccountStreamCheck.status)
              .order_by(AccountStreamCheck.id.desc()).first())
    running = (db.session.query(AccountStreamCheck.id, AccountStreamCheck.tested_count)
               .filter(AccountStreamCheck.status == STREAM_CHECK_RUNNING).first())
    check_part = ':'.join(str(v) for v in (*(newest or ()), *(running or ())))
    from .host_checks import signature as host_check_signature
    from .sync_queue import signature as queue_signature
    return (f"{','.join(str(account_id) for (account_id,) in syncing)}|{latest_log_id}"
            f"|{check_part}|{host_check_signature()}|{queue_signature()}")


def _request_headers(cfg: dict | None = None) -> dict:
    if cfg is None:
        cfg = load_config()
    ua = cfg.get('http', {}).get('user_agent', 'VLC/3.0.18 LibVLC/3.0.18')
    return {'User-Agent': ua}


# ── M3U parser (also used as a fallback for non-standard Xtream servers) ─────

def _parse_m3u_as_streams(content: str) -> list:
    """Parse an M3U playlist into stream dicts, excluding unambiguous VOD.

    The only filtering done here is the conservative, NEGATIVE-ONLY VOD-path exclusion
    (DESIGN-live-vod.md §5): a /movie/ or /series/ path segment is VOD, host-independent.
    There is deliberately no positive "this is live" rule - requiring /live/ silently wipes
    the live channels of any provider serving rootless or HLS URLs, and one real account
    (Account 2) mixes /live/ and rootless shapes in a single playlist.

    Authoritative live-vs-VOD classification does NOT happen here: for Xtream accounts it is
    the provider's own get_live_streams response, applied by
    xtream_client.classify_live_streams(). This parser is only the playlist reader.

    Each entry carries `_attrs`, every attribute on its line as written, and records
    `_id_source` ('cuid' | 'url' | 'hash') describing how stream_id was derived. The
    classifier needs it: a synthesized hash id must never be accepted as a match against a
    real live stream_id.
    """
    from urllib.parse import urlparse

    streams = []
    skipped_vod = 0
    lines = content.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith('#EXTINF:'):
            attrs = {}
            for m in re.finditer(r'([\w-]+)="([^"]*)"', line):
                attrs[m.group(1)] = m.group(2)
            display_name = line.rsplit(',', 1)[-1].strip() if ',' in line else ''

            # Advance to the next non-empty, non-comment line (the URL)
            i += 1
            while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith('#')):
                i += 1

            if i < len(lines):
                url = lines[i].strip()
                if url:
                    url_path = urlparse(url).path.lower()

                    if '/movie/' in url_path or '/series/' in url_path:
                        skipped_vod += 1
                        i += 1
                        continue

                    # CUID attribute (present on some providers) maps to the JSON API stream_id.
                    # Prefer it so stream_ids stay consistent across M3U and JSON API syncs.
                    # This precedence is load-bearing for classification, not cosmetic: one
                    # real account's URL numeric tails do NOT equal its stream_ids, so
                    # checking the URL first drops all but 157 of its 13,106 channels
                    # (DESIGN-live-vod.md §3.1). Do not reorder.
                    cuid = attrs.get('CUID', '')
                    if cuid.isdecimal():
                        stream_id, id_source = int(cuid), 'cuid'
                    else:
                        sid_match = re.search(r'/(\d+)(?:\.ts|\.m3u8)?(?:\?.*)?$', url)
                        if sid_match:
                            stream_id, id_source = int(sid_match.group(1)), 'url'
                        else:
                            stream_id = int(hashlib.md5(url.encode()).hexdigest()[:8], 16)
                            id_source = 'hash'

                    streams.append({
                        'stream_id': stream_id,
                        'name': attrs.get('tvg-name', display_name) or display_name,
                        'stream_icon': attrs.get('tvg-logo', ''),
                        'epg_channel_id': attrs.get('tvg-id', ''),
                        'category_name': attrs.get('group-title', ''),
                        'category_id': '',
                        '_stream_url': url,
                        '_id_source': id_source,
                        # Every attribute on the line, raw: a lineup stores the ones no
                        # column holds (provider_lineups.parse_lines()).
                        '_attrs': attrs,
                    })
        i += 1

    if skipped_vod:
        log.info('M3U parse: excluded %d entry(s) on an unambiguous /movie/ or /series/ path',
                 skipped_vod)
    return streams


# ── XMLTV datetime parsing ────────────────────────────────────────────────────

@functools.lru_cache(maxsize=65536)
def _parse_xmltv_dt(s: str) -> datetime:
    """Parse XMLTV datetime like '20250621143000 -0500' to naive UTC datetime.

    Memoized: a feed repeats the same few thousand grid timestamps across every channel,
    and strptime was over a third of an import's wall clock - 1.15M calls for 498,666
    programs, since the scan pass and the import loop each parse every listing
    (dev/changelog/1101). A pure function of an immutable string, returning an immutable
    value, so the cache cannot change an answer."""
    m = re.match(r'(\d{14})\s*([+-]\d{4})', s)
    if not m:
        # Try without timezone offset - treat as UTC
        m2 = re.match(r'(\d{14})', s)
        if m2:
            return datetime.strptime(m2.group(1), '%Y%m%d%H%M%S')
        raise ValueError(f'Cannot parse XMLTV datetime: {s!r}')
    naive = datetime.strptime(m.group(1), '%Y%m%d%H%M%S')
    sign = 1 if m.group(2)[0] == '+' else -1
    h = int(m.group(2)[1:3])
    mi = int(m.group(2)[3:5])
    offset = timezone(timedelta(hours=sign * h, minutes=sign * mi))
    aware = naive.replace(tzinfo=offset)
    return to_naive_utc(aware)


# ── URL normalization ─────────────────────────────────────────────────────────

def normalize_url_loose(url: str) -> str:
    """Strip the /live/ path prefix and .ts/.m3u8 extension. Unconditional - used for
    loose recording↔channel URL MATCHING regardless of per-account normalization.

    Deliberately left as the old blind regex: it produces a comparison *key*, never a URL
    that gets stored or played, and both sides of every comparison go through it. Do not
    "fix" it to use parse_stream_url_parts - a key only has to be consistent, and changing
    it would fail to match recordings whose url was stored under the old behavior."""
    url = re.sub(r'/live/', '/', url)
    url = re.sub(r'\.(ts|m3u8)$', '', url)
    return url


# ── URL normalization modes (spec: changelog/258 "Spec") ─────────────────────

NORM_DISABLED = 'disabled'
NORM_MPEGTS = 'mpegts'            # http://host/AAA/BBB/1        (recommended - see below)
NORM_MPEGTS_LIVE = 'mpegts_live'  # http://host/live/AAA/BBB/1.ts
NORM_HLS = 'hls'                  # http://host/live/AAA/BBB/1.m3u8

# Label shown in the UI; the example is rendered live under the dropdown.
NORM_MODES = [
    (NORM_DISABLED,    'Disabled',              ''),
    (NORM_MPEGTS,      'MPEG-TS without live',  'http://example.com/AAA/BBB/1'),
    (NORM_MPEGTS_LIVE, 'MPEG-TS with live',     'http://example.com/live/AAA/BBB/1.ts'),
    (NORM_HLS,         'HLS',                   'http://example.com/live/AAA/BBB/1.m3u8'),
]
_VALID_MODES = {m for m, _l, _e in NORM_MODES}


def norm_mode_label(mode: str) -> str:
    """Human label for a mode, for UI text and alert bodies. Unknown/empty returns '' so
    callers can treat "no mode selected" as a blank rather than special-casing it."""
    return next((label for value, label, _e in NORM_MODES if value == mode and mode), '')


def norm_mode_example(mode: str) -> str:
    """Example URL for a mode. Same contract as norm_mode_label - NORM_MODES stays the
    single source for both, so adding a mode never needs a second table edited."""
    return next((ex for value, _l, ex in NORM_MODES if value == mode and mode), '')

# [/live/]<user>/<pass>/<numeric id>[.ts|.m3u8] - the shape shared by all three spellings.
# The stream id is always numeric (confirmed against real accounts: never seen otherwise), and that is
# what makes the match safe: a path ending in a non-numeric segment is some other kind of
# stream URL entirely and must not be touched.
_STREAM_URL_RE = re.compile(
    r'^/(?:live/)?(?P<user>[^/]+)/(?P<password>[^/]+)/(?P<sid>\d+)(?:\.(?:ts|m3u8))?$'
)


# A legacy boolean survives a round-trip through the (now String) url_normalization column
# as 0/1 or '0'/'1' - SQLite's dynamic typing stores whatever it is handed. Mapping only the
# Python bools would give one value two meanings depending on whether it had been to the DB
# yet: `False` in memory reads as "disabled", the same row re-read reads as 0 -> "defer to
# the global default", which is a different mode entirely (CLAUDE.md "one flag, one meaning").
_LEGACY_TRUE = {'true', '1'}
_LEGACY_FALSE = {'false', '0'}


def coerce_normalization_mode(value) -> str | None:
    """Accept a mode string, or a legacy boolean from a pre-dropdown config/DB row.

    True was the old "enabled", whose only behavior was today's MPEG-TS-without-live form,
    so it maps there and an existing install keeps the exact URLs it already has."""
    if value is None or value == '':
        return None
    # str() first, deliberately: every legacy spelling is compared in one place. A bool that
    # has been to the DB and back comes out as 0/1, not True/False, so matching only the
    # Python bools would give one stored value two meanings.
    value = str(value).strip().lower()
    if value in _VALID_MODES:
        return value
    if value in _LEGACY_TRUE:
        return NORM_MPEGTS
    if value in _LEGACY_FALSE:
        return NORM_DISABLED
    return None


def parse_stream_url_parts(url: str) -> tuple[str, str, str, str] | None:
    """(origin, user, password, stream_id) for a URL in any of the three known spellings,
    or None when it carries no user/pass/id triplet to rebuild from.

    Returning None is the whole safety mechanism. Roughly 1% of real channels are
    third-party streams the provider aggregated into its lineup (Pluto TV, CloudFront,
    standalone radio) which have no triplet at all - there is literally nothing to rebuild
    them from, so they must be handed back untouched rather than mangled. The pre-dropdown
    normalizer had no such check and broke 9 real channels by stripping a meaningful
    .m3u8/.ts from them."""
    if not url or '://' not in url:
        return None
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return None
    m = _STREAM_URL_RE.match(parts.path)
    if not m:
        return None
    return (f'{parts.scheme}://{parts.netloc}',
            m.group('user'), m.group('password'), m.group('sid'))


def build_stream_url(parts: tuple[str, str, str, str], mode: str) -> str:
    """Render parsed parts in the requested spelling.

    NOTE: when `parts` came from parse_stream_url_parts, it carries the origin and
    credentials the PROVIDER put in the stream URL, and they are reproduced verbatim.
    Never rebuild those from Account.base_url / username / password - on two of four real
    test accounts ZERO stream URLs sit on the account's configured host (account 2's base
    is one domain while its streams are served from a CDN on another; account 1 is an M3U
    account with no base_url at all), so substituting account credentials would break every
    channel on them.

    The one sanctioned exception is construct_stream_url() below, which builds from account
    settings precisely because the provider supplied no URL to preserve."""
    origin, user, password, sid = parts
    if mode == NORM_MPEGTS:
        return f'{origin}/{user}/{password}/{sid}'
    if mode == NORM_MPEGTS_LIVE:
        return f'{origin}/live/{user}/{password}/{sid}.ts'
    if mode == NORM_HLS:
        return f'{origin}/live/{user}/{password}/{sid}.m3u8'
    raise ValueError(f'unknown normalization mode: {mode!r}')


def resolve_normalization_mode(account: Account, cfg: dict = None) -> str:
    """The effective mode for an account: its own setting, else the global default.

    Pass a pre-loaded `cfg` at any call site inside a per-row loop - otherwise this
    reads+parses config.yaml from disk on every call when the account defers to the
    global default, reintroducing O(rows) disk I/O (dev/docs/BUGS.md 2026-07-15 10:34, originally
    via render_filename_template on the same routes)."""
    mode = coerce_normalization_mode(getattr(account, 'url_normalization', None))
    if mode is None:
        mode = global_normalization_mode(load_config() if cfg is None else cfg)
    return mode


def global_normalization_mode(cfg: dict) -> str:
    """The mode an account that sets none of its own follows: sync.url_normalization."""
    return coerce_normalization_mode(
        cfg.get('sync', {}).get('url_normalization')) or NORM_DISABLED


class StreamUrlConstructionBlocked(Exception):
    """The provider supplied no stream URLs and no normalization mode is set to build one in.

    There is no safe default to fall back on. The three spellings are NOT interchangeable
    across providers - a trailing `.ts` is frequently blocked by Cloudflare - so guessing
    would hand back an entire account's worth of channels that look imported but cannot
    record. The sync stops and says so instead (DESIGN-live-vod.md §4.3)."""


def stream_origin_from_server_info(auth_payload: dict) -> str | None:
    """Where the provider says its STREAMS live, from the auth response's `server_info`.

    **This is not the API base and must never be used as one.** An Xtream account has two
    independent endpoints, and they routinely differ:

      * `Account.base_url` - where the API/playlist/EPG are fetched from (`player_api.php`,
        `get.php`, `xmltv.php`). Whatever the user typed when adding the account.
      * `server_info.{url,port,https_port,server_protocol}` - where to tune in the channels.

    Real example: account 2's API is served over **https** while every one of its 12,696
    stream URLs is plain **http**. Neither is wrong; they are different services. Feeding
    `server_info` back into the API base would downgrade that account's credential-bearing
    API calls from TLS to cleartext, which is why this returns a stream origin only.

    Returns None when the provider declares nothing usable (one real dump carries no
    `server_info` key at all), leaving the caller to fall back.

    The port is reproduced verbatim, including a default one: when we are generating URLs
    rather than being given them, the provider's own statement of where to connect is the
    only evidence there is, so it is copied rather than second-guessed."""
    server_info = (auth_payload or {}).get('server_info') or {}
    host = str(server_info.get('url') or '').strip().rstrip('/')
    if not host:
        return None
    if '://' in host:
        host = host.split('://', 1)[1]
    protocol = str(server_info.get('server_protocol') or 'http').strip().lower()
    if protocol not in ('http', 'https'):
        # Panels have been seen echoing junk here; an unusable scheme means fall back
        # rather than emit a URL nothing can open.
        return None
    port = server_info.get('https_port' if protocol == 'https' else 'port')
    port = str(port or '').strip()
    if port and ':' not in host:
        host = f'{host}:{port}'
    return f'{protocol}://{host}'


def _parse_bool_flag(value) -> bool | None:
    """Xtream sends is_trial as the string "1"/"0" (occasionally a real bool). None if
    absent or unrecognized - never guess a value the provider didn't actually send."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    s = str(value).strip()
    if s in ('1', 'true', 'True'):
        return True
    if s in ('0', 'false', 'False'):
        return False
    return None


def _parse_int_flag(value) -> int | None:
    """Xtream sends max_connections/active_cons as numeric strings ("1", "0"), not native
    ints. None if absent/unparseable."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_provider_account_info(auth_payload: dict) -> dict:
    """The account-level facts in the auth response's `user_info` block that this app used
    to read and discard (dev/changelog/534) - subscription status, expiry, trial flag,
    connection entitlement, and allowed output formats. `.get()` throughout: providers
    disagree on which fields they send, and the M3U-for-auth path synthesizes a bare
    `{'user_info': {'auth': 1}}` with nothing else in it.

    Returns a dict of `provider_*` Account column values (minus the prefix), all None
    where the provider didn't say. `allowed_output_formats` is informational only - it is
    never a rule for building stream URLs (DESIGN-live-vod.md §4.3)."""
    user_info = (auth_payload or {}).get('user_info') or {}
    status = user_info.get('status')
    formats = user_info.get('allowed_output_formats')
    return {
        'status': str(status) if status is not None else None,
        'exp_date': parse_epoch_utc(user_info.get('exp_date')),
        'is_trial': _parse_bool_flag(user_info.get('is_trial')),
        'max_connections': _parse_int_flag(user_info.get('max_connections')),
        'active_connections': _parse_int_flag(user_info.get('active_cons')),
        'allowed_output_formats': ','.join(formats) if isinstance(formats, list) else None,
    }


#: The provider statuses that mean the account cannot be used: the subscription is over or the
#: login is barred. The account page marks them red, and a sync stops on them rather than
#: importing whatever a refused login is answered with (dev/docs/BUGS.md 2026-10-17).
PROVIDER_INACTIVE_STATUSES = ('banned', 'disabled', 'expired')


class ProviderAccountInactive(ValueError):
    """The provider's own auth answer says the account cannot be used.

    Carries that answer, so the caller can still record what the provider said (its status,
    its expiry date) on the account before the sync stops."""

    def __init__(self, message: str, auth_payload: dict):
        super().__init__(message)
        self.auth_payload = auth_payload


def check_xtream_auth(data) -> dict:
    """The auth answer, if it lets the account be used; otherwise the reason, raised.

    A refused login (`user_info.auth` 0) and an accepted one whose status is Expired, Banned
    or Disabled both stop here. The second used to go on: every data request after it was
    refused, and the sync ended PARTIAL with no channels and three alerts that never said
    why - or, on a first sync, SUCCESS with no channels (dev/docs/BUGS.md 2026-10-17)."""
    user_info = (data.get('user_info') if isinstance(data, dict) else None) or {}
    status = str(user_info.get('status') or '')
    inactive = status.lower() in PROVIDER_INACTIVE_STATUSES
    if not user_info.get('auth'):
        if inactive:
            raise ProviderAccountInactive(
                f'The provider refused the login and says this account is {status}.', data)
        raise ValueError('Authentication failed - check username and password')
    if inactive:
        exp = parse_epoch_utc(user_info.get('exp_date'))
        when = f' (expiry date {format_local(exp, "date")})' if exp else ''
        raise ProviderAccountInactive(f'The provider says this account is {status}{when}.',
                                      data)
    return data


def construct_stream_url(account: Account, stream_id, mode: str,
                         origin: str | None = None) -> str:
    """Build a stream URL from scratch for a provider that supplied none.

    This is the ONLY sanctioned use of the account's own host and credentials inside a
    stream URL (DESIGN-live-vod.md §4.3). It applies when the provider's playlist
    endpoint is unavailable so only its catalog could be read, leaving no provider-supplied
    URL to preserve. Never call it to "fix up" a URL the provider did supply.

    `origin` is the provider's own declaration of where its streams live
    (stream_origin_from_server_info). It is preferred over `base_url` because base_url is
    the API endpoint, which is a different service and may legitimately use a different
    scheme, host, or port. base_url is the fallback for a provider that declares nothing -
    it is a guess, and the sync says so.

    A base_url fallback is passed to the builder verbatim (minus a trailing slash): some
    panels are hosted under a path, and that path is part of where the stream lives."""
    if mode == NORM_DISABLED:
        raise StreamUrlConstructionBlocked(
            'This provider supplied no stream URLs, so ChannelBin has to build them, but '
            'URL Normalization is set to Disabled - there is no form to build them in. Set '
            'URL Normalization on this account (or as the global default) and sync again. '
            'Choose "MPEG-TS without live" if you are unsure.'
        )
    origin = (origin or account.base_url or '').rstrip('/')
    return build_stream_url(
        (origin, account.username, account.password, str(stream_id)), mode)


def normalize_url_with_mode(url: str, mode: str) -> str:
    """normalize_url's inner half, for callers that already resolved the mode.

    A row loop MUST use this and resolve the mode once outside the loop - resolving it per
    row falls through to load_config() on every account that defers to the global default
    (CLAUDE.md "no hidden I/O in per-row loops")."""
    if mode == NORM_DISABLED:
        return url
    parts = parse_stream_url_parts(url)
    if parts is None:
        return url
    return build_stream_url(parts, mode)


def normalize_url(url: str, account: Account, cfg: dict = None) -> str:
    """Rewrite a stream URL into the account's chosen spelling.

    Only the SHAPE changes. A URL with no user/pass/id triplet is returned untouched in
    every mode - see parse_stream_url_parts."""
    return normalize_url_with_mode(url, resolve_normalization_mode(account, cfg))


def url_is_normalizable(url: str) -> bool:
    """Whether normalization can act on this URL at all. Pure - no I/O, safe in a row loop.

    Drives the "couldn't be normalized" badge: a channel whose account has a mode selected
    but whose URL has no triplet is silently left alone, and the user should be able to see
    that rather than wonder why it kept its old form.

    A shipped migration step calls this to backfill channels.url_normalizable, so editing it
    changes what a not-yet-migrated database gets stamped - deliberate, since the column is
    defined as this function's answer, but see migrations.py's module docstring before
    assuming an edit here stays inside this module (dev/changelog/688)."""
    return parse_stream_url_parts(url) is not None


def url_provider_stream_id(url: str) -> str | None:
    """The provider's stream id in this URL - the <numeric id> of its user/pass/id triplet,
    as text - or None when it carries no triplet. Pure, safe in a row loop.

    The strict triplet, not "any trailing number": measured on the live database, the looser
    pattern also keyed provider .mp3 radio streams and a third-party /static/1.ts that two
    unrelated accounts both carry, and those are exactly the rows the provider fold must
    leave on their URL (dev/changelog/1171).

    A shipped migration step backfills channels.provider_stream_id through this, under the
    same rule as url_is_normalizable() above."""
    parts = parse_stream_url_parts(url)
    return parts[3] if parts else None


# ── Filename template ─────────────────────────────────────────────────────────

TEMPLATE_VARIABLES = [
    ('{date}',        'Recording date (YYYY-MM-DD)'),
    ('{title}',       'Program title'),
    ('{sub_title}',   'Program sub-title / episode title'),
    ('{description}', 'Program description (truncated to 80 chars)'),
    ('{channel}',     'Channel name'),
    ('{category}',    'Channel or program category'),
    ('{start_time}',  'Program start time (HHMM, 24-hour)'),
    ('{end_time}',    'Program end time (HHMM, 24-hour)'),
]


def tag_template_variables() -> list[tuple[str, str]]:
    """Per-tag chip for the template editor: {tag:name} for every Tag row."""
    from .database import Tag
    return [
        (
            '{tag:' + tag.name + '}',
            f'Insert "{tag.name}" if the "{tag.name}" tag matched, else nothing',
        )
        for tag in Tag.query.order_by(Tag.name).all()
    ]


_TAG_TOKEN_RE = re.compile(r'\{tag:([\w-]+)\}')

# The facts a recording's TheSportsDB event carries, as {sports:<field>} template fields. They
# are filled in when the file is written, never when the recording is scheduled: an auto-record
# rule schedules a game about 30 seconds after a guide import and the matcher links it at about
# 60, so a schedule-time value would be empty for nearly every rule-made game. The recording
# carries the half-rendered template in Recording.sports_name_template until then
# (dev/changelog/1498). Values come from sports_data.template_values().
SPORTS_TEMPLATE_FIELDS = [
    ('league',     "TheSportsDB's name for the league"),
    ('event',      "The event's name, such as a matchup or a race"),
    ('home',       'Home team, empty for a race'),
    ('away',       'Away team, empty for a race'),
    ('season',     'Season, such as 2026 or 2026-2027'),
    ('round',      'Round or week number, empty for preseason and playoff rounds'),
    ('venue',      'Venue'),
    ('city',       'City'),
    ('date',       "The event's date (YYYY-MM-DD)"),
    ('start_time', "The event's start time (HHMM, 24-hour), empty when TheSportsDB has no time"),
]

_SPORTS_TOKEN_RE = re.compile(r'\{sports:([a-z_]+)\}')


def has_sports_fields(template: str) -> bool:
    return bool(template) and _SPORTS_TOKEN_RE.search(template) is not None


def _safe_template_value(val) -> str:
    return re.sub(r'[\\/:*?"<>|]', '_', str(val)).strip()


def _collapse_separators(result: str) -> str:
    # Collapse repeated " - "-style separators left behind by empty substitutions
    # (e.g. a non-matching {tag:x} producing "Show -  - Channel") and trim stray
    # leading/trailing separators.
    result = re.sub(r'(?:\s*-\s*){2,}', ' - ', result)
    result = re.sub(r'^\s*-\s*|\s*-\s*$', '', result)
    return result.strip()


def fill_sports_fields(text: str, values: dict | None) -> str:
    """`text` with each {sports:field} replaced from `values` ({field: str}), and the
    separators an empty one leaves collapsed the way render_filename_template() collapses an
    empty {sub_title}. None or {} renders every field empty - the name of a recording with no
    event. A field `values` does not hold, a misspelled one included, renders empty too: the
    designer names it as unknown, and a literal `{sports:x}` in a file name helps nobody."""
    values = values or {}
    filled = _SPORTS_TOKEN_RE.sub(
        lambda m: _safe_template_value(values.get(m.group(1)) or ''), text)
    return _collapse_separators(filled)


def _names_a_program(template: str) -> bool:
    """Whether a template has a field from the program or channel ({title}, {date} and the rest),
    as opposed to only {sports:...} fields, {tag:...} fields and literal text."""
    rest = _TAG_TOKEN_RE.sub('', _SPORTS_TOKEN_RE.sub('', template or ''))
    return re.search(r'\{[a-z_]+\}', rest) is not None


def unmatched_sports_name(template: str, empty_name: str, title: str) -> str:
    """The name a template with {sports:...} fields gives a recording no game is matched to,
    from `empty_name`, its rendering with those fields empty. A template that names no program,
    such as the designer's `{sports:league} {sports:date} {sports:event}` or
    `{sports:home} vs {sports:away}`, would leave nothing or a stray `vs`, so the program's
    `title` is used instead; so is an empty rendering (dev/changelog/1498)."""
    title = (title or '').strip()
    if title and (not empty_name or not _names_a_program(template)):
        return title
    return empty_name


def split_sports_name(template: str, rendered: str, title: str) -> tuple:
    """(name, sports_name_template) for `rendered`, render_filename_template(template,
    keep_sports=True)'s output: the name a recording is created with, and the half-rendered text
    to keep on it for the join, or None when the template has no TheSportsDB field and there is
    nothing to finish. `title` is the program's title, for unmatched_sports_name()."""
    if not has_sports_fields(rendered):
        return rendered, None
    return unmatched_sports_name(template, fill_sports_fields(rendered, None), title), rendered


def sports_name_matches(name: str, pending: str, title: str = '') -> bool:
    """Whether `name` is still the name split_sports_name() gave for `pending` - the check that
    keeps a typed name from being filled in. The raw template is gone by then, so the program's
    `title` is accepted whenever there is one, since unmatched_sports_name() may have used it: a
    person who typed exactly the program's title is taken to have kept the suggestion."""
    title = (title or '').strip()
    return name == fill_sports_fields(pending, None) or bool(title and name == title)


def tags_matching(tags, *texts) -> list:
    """The tags whose pattern(s) appear (case-insensitive substring) across `texts`.

    One definition, because a tag has to mean the same thing wherever it is shown: the TV
    Guide's program cells, the EPG deep search and the channel search's airing rows all badge
    programs with it. `app/channel_search.py::_tag_predicate` is the SQL form of the same
    question for the CHANNEL grain ("does this channel air anything carrying the tag") and is
    deliberately separate - it answers about a channel, this answers about one program.
    """
    combined = ' '.join(t for t in texts if t).lower()
    if not combined:
        return []
    return [{'id': tag.id, 'name': tag.name, 'color': tag.color} for tag in tags
            if any(p.pattern.lower() in combined for p in tag.patterns if p.pattern)]


def filename_tag_cleanup(cfg) -> list:
    """The (tag_name, mode) cleanup list for `render_filename_template`, from config.

    `render_filename_template(tag_cleanup=None)` does this lookup itself via `load_config()`,
    which is a per-call config read - so every caller that renders more than one name computes
    it ONCE and passes it in. Up to 1,000 program rows in a single guide or search response
    made that the difference between a cheap lookup and an O(programs) cost.
    """
    rec_cfg = cfg.get('recording', {})
    return ([(name, 'remove') for name in rec_cfg.get('filename_tags_remove', [])]
            + [(name, 'replace') for name in rec_cfg.get('filename_tags_replace', [])])


def default_profile_for(channel, group=None):
    """The recording profile the record modal pre-selects for a showing on `channel`: the
    group's default when the showing is on a group's row and the group sets one, else the
    channel's own default, else None (dev/changelog/1117)."""
    profile = getattr(group, 'default_profile', None) if group is not None else None
    return profile if profile is not None else getattr(channel, 'default_profile', None)


def _tag_name_list(raw) -> list:
    """A profile's stored cleanup column as a list of names. NULL is empty, and so is a
    value that is not a JSON list of strings - the column is only ever written by the
    profile API, so anything else is damage, and naming the file with no cleanup is the
    recoverable reading of it."""
    if not raw:
        return []
    try:
        names = json.loads(raw)
    except ValueError:
        log.warning('Unreadable filename tag list on a recording profile: %r', raw)
        return []
    if not isinstance(names, list):
        return []
    return [n for n in names if isinstance(n, str) and n]


def profile_tag_cleanup(profile) -> list:
    """The (tag_name, mode) cleanup list stored on a profile, in filename_tag_cleanup()'s
    shape. A name in both lists counts as remove, as the save path already guarantees."""
    remove = _tag_name_list(profile.filename_tags_remove)
    replace = [n for n in _tag_name_list(profile.filename_tags_replace) if n not in remove]
    return [(n, 'remove') for n in remove] + [(n, 'replace') for n in replace]


def filename_naming_for(cfg, profile) -> tuple:
    """(template, tag_cleanup) a recording made with `profile` is named with.

    The template and its cleanup lists are one unit and always come from the same place: a
    profile that sets a template brings its own lists, and one that does not (or no profile
    at all) takes the global template and the global lists together. Returning them as a
    pair is what keeps a caller from ever pairing one profile's template with another
    source's cleanup (dev/changelog/1161)."""
    if profile is not None and profile.filename_template:
        return profile.filename_template, profile_tag_cleanup(profile)
    global_template = cfg.get('recording', {}).get(
        'filename_template', config_default('recording.filename_template'))
    return global_template, filename_tag_cleanup(cfg)


def effective_filename_naming(cfg, channel, group=None) -> tuple:
    """(template, tag_cleanup) for a recording of this channel under the profile the
    record modal pre-selects (default_profile_for())."""
    return filename_naming_for(cfg, default_profile_for(channel, group))


def backfill_profile_filename_cleanup(cfg):
    """Copy the global tag-cleanup lists onto every profile that set its own template before
    profiles had lists of their own, so none of their filenames change on upgrade.

    Gated on migration 83's ledger obligation, never on whether the columns look empty
    (dev/changelog/686). Only rows whose lists are both still NULL are written, so a replay
    after a crash between the work and the stamp repeats the same answer. The work and the
    stamp land in one commit."""
    from .database import RecordingProfile
    from .migrations import (_BF_PROFILE_FILENAME_CLEANUP, finish_obligation,
                             obligation_pending)

    if not obligation_pending(_BF_PROFILE_FILENAME_CLEANUP):
        return
    rec = cfg.get('recording', {})
    remove = json.dumps(sorted({str(n) for n in rec.get('filename_tags_remove', []) or [] if n}))
    replace = json.dumps(sorted({str(n) for n in rec.get('filename_tags_replace', []) or []
                                 if n} - set(json.loads(remove))))

    @retry_on_locked()
    def _copy_and_commit():
        rows = (RecordingProfile.query
                .filter(RecordingProfile.filename_template.isnot(None),
                        RecordingProfile.filename_template != '',
                        RecordingProfile.filename_tags_remove.is_(None),
                        RecordingProfile.filename_tags_replace.is_(None))
                .all())
        for p in rows:
            p.filename_tags_remove = remove
            p.filename_tags_replace = replace
        finish_obligation(_BF_PROFILE_FILENAME_CLEANUP)
        db.session.commit()
        return [p.name for p in rows]

    names = _copy_and_commit()
    if names:
        log.info('Recording profiles %s keep the global filename tag cleanup they were named '
                 'with, now stored on each profile (dev/changelog/1161)',
                 ', '.join(f'"{n}"' for n in names))


def render_filename_template(template: str, program: dict, tag_cleanup: list = None,
                             tags_by_name: dict = None, tz=None, sports: dict = None,
                             keep_sports: bool = False) -> str:
    """Substitute EPG program data into a filename template string.

    {sports:field} placeholders (SPORTS_TEMPLATE_FIELDS) render from `sports`, a
    sports_data.template_values() dict, or empty when it is None. With keep_sports=True they
    are left in the result as written, for split_sports_name() and the join to finish
    (dev/changelog/1498). Either way the tag cleanup pass never sees them or their values: it
    is about the guide's text, and a tag pattern must not be able to rewrite a field's name.

    program dict keys: title, description, channel_name, category,
                       start_time (datetime UTC naive), stop_time (datetime UTC naive)

    {tag:name} placeholders are also supported, resolved against Tag/TagPattern rows by
    name: conditional insert - renders as the tag's plain name if any of its patterns is
    found in title/sub_title/description, else empty string.

    tag_cleanup: optional list of (tag_name, mode) pairs, mode is 'remove' or 'replace',
    applied as a final pass over the fully-rendered result (catching the tag's pattern
    anywhere in the output, not just in title/sub_title/description). If omitted, falls
    back to the persisted recording.filename_tags_remove / filename_tags_replace config.

    tags_by_name: MANDATORY at any call site inside a per-row loop. Both the {tag:...}
    resolution and the cleanup pass otherwise run their own Tag query per call, so
    rendering a page of 100 showings issues up to 200 of them - the no-hidden-I/O rule in
    CLAUDE.md, and not hypothetical: /api/channels/search's scaling test goes red the
    moment a cleanup list is non-empty, which the filename designer makes a one-modal
    change (dev/changelog/441). Pass the already-loaded {name: Tag} map and this function
    issues no queries at all.

    tz: the zoneinfo `{date}`/`{start_time}`/`{end_time}` are rendered in. MANDATORY at any
    call site inside a per-row loop, for the same reason as tags_by_name - omitting it
    calls tz_utils.get_display_tz() (a load_config()) on every call. If omitted, falls back
    to the display timezone (dev/docs/BUGS.md 2026-08-05).
    """
    def _tags(names):
        if tags_by_name is not None:
            return {n: tags_by_name[n] for n in names if n in tags_by_name}
        from .database import Tag
        return {t.name: t for t in Tag.query.filter(Tag.name.in_(names)).all()}

    from .tz_utils import UTC, get_display_tz
    if tz is None:
        tz = get_display_tz()

    def _local(dt):
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(tz)

    start = _local(program.get('start_time'))
    stop = _local(program.get('stop_time'))
    title = program.get('title', '') or ''
    sub_title = program.get('sub_title', '') or ''
    description = program.get('description', '') or ''

    # Each {sports:...} token is held out as a placeholder no substitution, cleanup pattern or
    # separator collapse can match, and put back at the end.
    held = []

    def _hold(m):
        held.append(m.group(0))
        # A private-use character, not a digit: a tag pattern could be a digit.
        return f'\x00{chr(0xE000 + len(held) - 1)}\x00'

    template = _SPORTS_TOKEN_RE.sub(_hold, template)

    tag_names: set[str] = {m.group(1) for m in _TAG_TOKEN_RE.finditer(template)}

    tag_subs: dict[str, str] = {}
    if tag_names:
        token_tags = _tags(tag_names)
        for name in tag_names:
            tag = token_tags.get(name)
            patterns = [p.pattern for p in tag.patterns] if tag else []
            matched = any(p in title or p in sub_title or p in description for p in patterns)
            tag_subs['{tag:' + name + '}'] = tag.name if (tag and matched) else ''

    subs = {
        'date': start.strftime('%Y-%m-%d') if start else '',
        'title': title,
        'sub_title': sub_title,
        'description': description[:80],
        'channel': program.get('channel_name', ''),
        'category': program.get('category', ''),
        'start_time': start.strftime('%H%M') if start else '',
        'end_time': stop.strftime('%H%M') if stop else '',
    }
    result = template
    for key, val in subs.items():
        result = result.replace('{' + key + '}', _safe_template_value(val).replace('\x00', ''))
    for token, val in tag_subs.items():
        result = result.replace(token, val)

    if tag_cleanup is None:
        cfg = load_config().get('recording', {})
        tag_cleanup = (
            [(name, 'remove') for name in cfg.get('filename_tags_remove', [])] +
            [(name, 'replace') for name in cfg.get('filename_tags_replace', [])]
        )
    if tag_cleanup:
        cleanup_tags_by_name = _tags({name for name, _ in tag_cleanup})
        # ONE alternation pass over every pattern, never a str.replace loop per tag. A
        # sequential loop rescans what it just wrote, so a tag whose NAME contains one of
        # its own PATTERNS rewrites its own output: `UHD 4K` with patterns 2160p/UHD/4K
        # turned "Show 2160p" into "Show UHD UHD 4K UHD 4K". Longest pattern first, so an
        # overlapping shorter pattern cannot win the alternation and leave a tail behind.
        # `remove` mode was never affected - replacing with '' cannot re-match.
        # dev/docs/BUGS.md 2026-08-03; dev/changelog/441.
        replacements: dict[str, str] = {}
        for name, mode in tag_cleanup:
            tag = cleanup_tags_by_name.get(name)
            if not tag:
                continue
            for p in tag.patterns:
                if p.pattern:
                    replacements[p.pattern] = '' if mode == 'remove' else tag.name
            # In `replace` mode the tag's own NAME maps to itself. One alternation pass
            # alone stops the cascade from growing without bound, but text that ALREADY
            # reads as the tag name still gets torn apart by the patterns inside it -
            # "Show UHD 4K" becoming "Show UHD 4K UHD 4K", which is the same defect
            # arriving from the other direction. Registering the name means the longest
            # alternative matches it first and consumes it, so `2160p` still normalizes to
            # `UHD 4K` and an already-normalized name is left alone.
            if mode != 'remove' and tag.name:
                replacements.setdefault(tag.name, tag.name)
        if replacements:
            alternation = '|'.join(
                re.escape(p) for p in sorted(replacements, key=len, reverse=True))
            result = re.sub(alternation, lambda m: replacements[m.group(0)], result)

    result = _collapse_separators(result)
    if not held:
        return result
    result = re.sub('\x00(.)\x00', lambda m: held[ord(m.group(1)) - 0xE000], result)
    if keep_sports:
        return result
    return fill_sports_fields(result, sports)


# ── Account sync ──────────────────────────────────────────────────────────────

#: The ledger name of an account delete that has begun taking channels:
#: `account_delete.<account id>` (routes/accounts.py registers and clears it).
DELETE_OBLIGATION = 'account_delete.'


def sync_account(app, account_id: int, use_dump: bool = False, force_epg_resync: bool = False,
                 force_admission: bool = False, admission_ignoring: tuple = ()):
    """Sync channels and EPG data for one account (M3U or Xtream).

    Safe to call from a background thread or APScheduler job.
    Uses a per-account lock so concurrent sync calls don't overlap.
    Pass use_dump=True to read from dump files instead of the live API (Xtream debug only).
    Pass force_epg_resync=True to bypass the EPG collapse guard for this one sync
    (DESIGN-sync-resilience.md §4 "Force EPG Resync" override) - manual-action only, the
    scheduled sync job never sets it.

    **Admission** (app/admission.py, dev/changelog/679). The decision to start lives here
    rather than in the caller, because it has to be made in the same locked breath as the
    registration - a caller that asks "is anything running?" and then calls this has rebuilt
    the check-then-act race the registry exists to close. A sync yields to an active test
    run (the polarity settled in DESIGN-concurrency.md §5.2) and to another in-flight sync.

    Returns an `admission.Refusal` when the sync did not run because something else holds
    the axis - the caller decides the surface (the scheduled job defers and retries) -
    and None otherwise, including when the per-account lock was already held.
    `force_admission=True` registers without asking: manual sync is a present user's call
    after the warn-and-override flow (§5.4), and it still registers so everything that
    yields to a sync can see it. `admission_ignoring` is admission's `ignoring`.
    """
    lock = _get_sync_lock(account_id)
    if not lock.acquire(blocking=False):
        log.info('Sync for account %d already in progress, skipping', account_id)
        return None

    ticket = None
    ran = False
    try:
        ticket = admission.try_start(admission.KIND_SYNC, f'account {account_id}',
                                     force=force_admission, ignoring=admission_ignoring)
        if not ticket.granted:
            return ticket
        # Known as running before the two questions below are asked: a delete registers itself
        # and then stops the thread it finds here, so one of the two always sees the other.
        stop_event = threading.Event()
        with _sync_locks_mutex:
            _sync_threads[account_id] = threading.current_thread()
            _sync_stop_events[account_id] = stop_event
        try:
            # Asked with the ticket held, which a conversion holds too, so neither can begin under
            # the other (app/lineup_conversion.py).
            with app.app_context():
                from .lineup_conversion import open_for
                converting = open_for(account_id)
                if converting is not None:
                    log.info('Sync for account %d skipped: "%s" is being turned into a lineup',
                             account_id, converting.account_name)
                    return None
                # A delete takes an account's channels a chunk to a commit, for minutes, after it
                # stopped the sync once (routes/accounts.py). A sync started in that time, from the
                # queue or from Sync now, would write channels for an account about to be gone.
                if account_being_deleted(account_id):
                    log.info('Sync for account %d skipped: the account is being deleted', account_id)
                    return None
            ran = True
            with app.app_context():
                _do_sync(account_id, stop_event, use_dump=use_dump,
                         force_epg_resync=force_epg_resync)
                # A sync changes what a category arrives as, which the output's arrangement
                # stamps, and never moves anything (DESIGN-output-feed.md 16.4).
                from .output_arrangement import reconcile_guarded
                reconcile_guarded(f'the sync of account {account_id}')
                # And what each channel collection's search finds, whatever the sync's guide
                # import did: the channel list is what the search reads (17.6).
                from .database import DYNAMIC_TRIGGER_SYNC
                from .channel_collections import queue_refresh_guarded
                queue_refresh_guarded(DYNAMIC_TRIGGER_SYNC, f'the sync of account {account_id}')
        finally:
            with _sync_locks_mutex:
                _sync_threads.pop(account_id, None)
                _sync_stop_events.pop(account_id, None)
                # A cancel signalled after the sync's last stop-check leaves a reason behind;
                # drop it so it can't outlive the run it described.
                _sync_cancel_reasons.pop(account_id, None)
                _sync_progress.pop(account_id, None)
        return None
    finally:
        admission.release(ticket)
        lock.release()
        # After the sync has let go of everything: a stream check owed after the account's
        # first good sync starts here, as a tester run of its own (app/stream_check.py).
        if ran:
            from .stream_check import after_sync
            after_sync(app, account_id)


def manual_sync_restarts_schedule(cfg: dict) -> bool:
    """Whether a manual sync that did not say otherwise stands in for the next scheduled
    one - the `sync.manual_sync_restarts_schedule` default (dev/changelog/1134)."""
    return bool(cfg.get('sync', {}).get(
        'manual_sync_restarts_schedule', config_default('sync.manual_sync_restarts_schedule')))


def run_manual_sync(app, account_id: int, *, force_epg_resync: bool = False,
                    restart_schedule: bool = False, force_admission: bool = True,
                    admission_ignoring: tuple = ()):
    """The body of every manual sync. `restart_schedule` lets the run stand in for the
    account's next scheduled sync; the schedule moves after the sync has run, and only if it
    succeeded (scheduler.restart_schedule_after_manual_sync, dev/changelog/1134). Returns what
    sync_account() returned: an `admission.Refusal` when it did not run.

    force_admission: a manual sync is a present user's call, already past the sync_conflicts
    warn-and-override flow (DESIGN-concurrency.md §5.4). It still registers, so everything
    that yields to a sync can see it. The sync queue turns it off, because the one thing it
    must never do is overlap another sync (app/sync_queue.py)."""
    from .scheduler import restart_schedule_after_manual_sync

    ran_at = datetime.utcnow()
    outcome = sync_account(app, account_id, force_epg_resync=force_epg_resync,
                           force_admission=force_admission,
                           admission_ignoring=admission_ignoring)
    if restart_schedule:
        with app.app_context():
            restart_schedule_after_manual_sync(account_id, ran_at)
    return outcome


def sync_conflicts(account_id: int | None, *, other_syncs: bool = True) -> list[str]:
    """Reasons a manual sync for this account is a bad idea right now, as user-facing prose.

    Empty list = no conflict. This is the ONE implementation of the check shared by both
    manual entry points (routes/accounts.py::sync_account_now and routes/jobs.py::run_job_now)
    per DESIGN-concurrency.md 5.4 - manual sync warns and lets the user override, where the
    scheduled job (scheduler.py::_account_sync_job) hard-skips the same three conditions
    because nobody is present to decide. Both honor the same config toggles, so turning a
    guard off does not leave manual stricter than scheduled.

    Each string names the conflict AND its consequence: the user is being asked to decide,
    so "a recording is in progress" alone does not tell them what they are risking.

    `other_syncs=False` leaves out another account's sync: the sync queue waits its turn
    behind one, so to the queue it is not a clash anyone has to decide about.
    """
    # Re-imported locally, not taken from the module-top binding, so tests can patch
    # app.config.load_config and have it reach this function (CLAUDE.md Testing).
    from .config import load_config
    from . import channel_tester

    sync_cfg = load_config().get('sync', {})
    conflicts = []

    if sync_cfg.get('skip_sync_if_recording_active', True):
        active = Recording.query.filter_by(status=REC_STATUS_IN_PROGRESS).first()
        if active:
            conflicts.append(
                f'A recording is in progress ("{active.name}") - syncing now may count '
                "against this account's connection limit."
            )

    within_minutes = sync_cfg.get('skip_sync_if_recording_within_minutes', 5)
    if within_minutes and within_minutes > 0:
        cutoff = datetime.utcnow() + timedelta(minutes=within_minutes)
        upcoming = Recording.query.filter(
            Recording.status == REC_STATUS_SCHEDULED,
            Recording.start_time <= cutoff,
        ).order_by(Recording.start_time).first()
        if upcoming:
            conflicts.append(
                f'A recording starts within {within_minutes} minutes ("{upcoming.name}") - '
                'a sync running into its start may count against the connection limit.'
            )

    if channel_tester.is_running():
        conflicts.append(
            'A channel test run is in progress - both open provider connections, and '
            'syncing now may cause tests to fail.'
        )

    # Advisory only, which is what active_kinds() is for - the manual sync goes ahead
    # regardless once the user confirms, so there is no decision here to race.
    if other_syncs and admission.KIND_SYNC in admission.active_kinds():
        conflicts.append(
            'Another account is already syncing - two syncs write the same database at '
            'once, so both will be slower.'
        )

    return conflicts


def cancel_sync(account_id: int, reason: str = _DEFAULT_CANCEL_REASON) -> str:
    """Signal a running sync to stop, or report orphaned state for the caller to reset.

    `reason` is what the account row and the sync log will show; it must describe who
    actually cancelled (see _sync_cancel_reasons).

    Returns 'cancelled' if a live thread was signalled, 'reset' if state was orphaned.
    """
    with _sync_locks_mutex:
        stop_event = _sync_stop_events.get(account_id)
        thread = _sync_threads.get(account_id)

    if stop_event is not None and thread is not None and thread.is_alive():
        with _sync_locks_mutex:
            _sync_cancel_reasons[account_id] = reason
        stop_event.set()
        log.info('Cancel signal sent to sync thread for account %d', account_id)
        return 'cancelled'

    log.info('No live sync thread for account %d - orphaned SYNCING state', account_id)
    return 'reset'


def stop_sync_and_wait(account_id: int, reason: str, timeout: float) -> bool:
    """Signal any running sync for this account to stop, then wait for its thread to exit.

    True when no sync thread is running afterward - either none was, or it stopped inside
    `timeout` seconds. False means one is still alive, and a caller about to delete this
    account's rows must not proceed: the thread holds no reference to the row it writes
    and SQLite foreign keys are off, so it would go on inserting channels for an account
    that no longer exists.

    A False is not a failure to escalate past. A sync honors its stop event inside the
    channel-upsert and EPG-import loops as well as between phases (dev/changelog/720), and
    measured on a simulated 60,000-channel account a cancel inside either loop lands in
    under 0.2 s (dev/changelog/1478). What a cancel cannot interrupt is a provider download
    and the work on what it returned before the next loop begins - 8 to 50 s on that
    account, longer on a slow provider - and the caller is holding a delete that must not
    race a live writer. Refusing and letting the caller retry stays the answer, not a wait
    long enough to cover a download.
    """
    with _sync_locks_mutex:
        thread = _sync_threads.get(account_id)

    # No live thread means nothing to stop. Checked here rather than leaving it to
    # cancel_sync so a routine call doesn't log its 'orphaned SYNCING state' line.
    if thread is None or not thread.is_alive():
        return True

    cancel_sync(account_id, reason)
    thread.join(timeout)
    return not thread.is_alive()


def record_skipped_sync(account_id: int, reason: str) -> None:
    """Record that a scheduled sync for this account did not run, and why.

    A skipped occurrence is part of an account's sync history, so it lands where the rest of
    that history already lives rather than in a surface of its own: the account page's
    Activity renders AccountSyncLog rows directly, so writing one here IS the surface
    (dev/changelog/928). Without it a sync that yields to a recording or to database
    contention leaves no trace on the account at all.

    `completed_at` is set at insert, so this row can never be mistaken for the open
    IN_PROGRESS row finalize_sync_state() closes, and the status is outside the
    SUCCESS/PARTIAL pair every "a sync that actually ran" aggregate filters on - so a skip
    moves no count, no duration estimate and no first-sync-era decision.
    """
    @retry_on_locked()
    def _add_and_commit():
        now = datetime.utcnow()
        db.session.add(AccountSyncLog(
            account_id=account_id,
            started_at=now,
            completed_at=now,
            status=SYNC_LOG_SKIPPED,
            channels_synced=0,
            epg_entries_synced=0,
            error_message=reason,
        ))
        db.session.commit()

    _add_and_commit()


def finalize_sync_state(account_id: int, account_status: str, log_status: str,
                         account_message: str, log_message: str,
                         sync_log_id: int | None = None) -> None:
    """Set an account's terminal sync status and close its open AccountSyncLog.

    Mutates only - the caller owns its own retry_on_locked/rollback/commit, since the
    four call sites differ on whether a rollback is needed first and whether several
    accounts share one commit (the startup reset loop).

    account_message and log_message are intentionally separate params, not one shared
    `message`: three of the four call sites store different text on the account than on
    the log (e.g. the account gets "Sync interrupted by service restart", the log gets
    "Interrupted by service restart").

    sync_log_id targets the log row this sync itself opened, when the caller has one.
    Left None for the startup/reset paths, which have no log object of their own - the
    most recently-opened IN_PROGRESS log for the account is closed instead.
    """
    account = db.session.get(Account, account_id)
    if account:
        account.status = account_status
        account.last_error = account_message

    if sync_log_id is not None:
        log_row = db.session.get(AccountSyncLog, sync_log_id)
    else:
        log_row = (
            AccountSyncLog.query
            .filter_by(account_id=account_id, status=SYNC_LOG_IN_PROGRESS)
            .order_by(AccountSyncLog.started_at.desc())
            .first()
        )
    if log_row:
        log_row.status = log_status
        log_row.completed_at = datetime.utcnow()
        log_row.error_message = log_message


def _mark_sync_cancelled(account_id: int, sync_log, detail: str | None = None) -> None:
    """Persist the cancelled terminal state, naming what the stopped phase left behind.

    `detail` is the phase's own sentence, carried up by SyncCancelled. Without it a cancel
    reads the same whether it saved nothing, kept the previous EPG, or left a guide holding
    only part of an import - three outcomes the user cannot tell apart from the outside,
    which is exactly what Product Principle 1 rules out.
    """
    with _sync_locks_mutex:
        reason = _sync_cancel_reasons.pop(account_id, _DEFAULT_CANCEL_REASON)
    if detail:
        reason = f'{reason} - {detail}'

    @retry_on_locked()
    def _do():
        db.session.rollback()
        finalize_sync_state(
            account_id, ACCOUNT_STATUS_UNSYNCED, SYNC_LOG_CANCELLED,
            # Slicing, not [0], so an empty reason can't IndexError inside a commit closure.
            account_message=f'Sync {reason[:1].lower()}{reason[1:]}',
            log_message=reason,
            sync_log_id=getattr(sync_log, 'id', None),
        )
        db.session.commit()

    try:
        _do()
    except Exception:
        log.exception('Failed to persist cancelled state for account %d', account_id)


def _publish_channel_count(account_id: int) -> None:
    """Write `Account.channel_count` as soon as the upsert has committed, ahead of the hide
    pass that writes `hidden_channel_count` beside it.

    Left to the success commit alone, a first sync read "0 channels, 3 hidden" for as long as
    its guide import ran, the hidden count being the only one of the pair already written
    (dev/docs/BUGS.md 2026-10-26 08:57:26 AM). The success commit still writes it again; a count of the
    table is what it is either way, so a sync that fails or is cancelled after this point
    leaves the right number behind."""
    @retry_on_locked()
    def _count_and_commit():
        account = db.session.get(Account, account_id)
        account.channel_count = Channel.query.filter_by(account_id=account_id).count()
        db.session.commit()

    _count_and_commit()


def _apply_hide_rules_after_upsert(account_id: int, account_name: str) -> None:
    """Re-apply the channel hide rules to this account, between the channel upsert and the
    EPG import.

    The ordering is load-bearing rather than incidental: a channel that arrived in THIS sync
    has to be matched against the rules before anything downstream reads the hidden set, or
    the saving it buys arrives a whole sync late. It runs after the upsert has committed, so
    the rows it is matching are on disk.

    `force=True` on admission - this is the tail of an already-admitted sync, not a
    competitor for the database axis, and being refused by its own sync's ticket would leave
    the account permanently one sync behind.

    Never fatal. A sync that fetched a playlist successfully has done the irreplaceable half
    of its job; failing it here would throw that away over a cache that the next rule edit or
    the next sync recomputes anyway.
    """
    from . import channel_hiding
    try:
        # The pass also recounts every rule's matches, which follow the channel table and
        # this is the door that fills it: two scans over the whole table, 0.66s on the
        # 136,940-row database (DESIGN-channel-hiding.md §10), once per sync
        # (dev/changelog/1291).
        channel_hiding.materialize(f'sync of {account_name}', account_id=account_id,
                                   force=True)
    except SQLAlchemyError:
        log.warning('Could not apply hide rules for account %d after sync; the next pass '
                    'will pick it up', account_id, exc_info=True)
        db.session.rollback()


_INACTIVE_SYNC_STOPPED = (' The sync stopped there, so no channels or listings were changed. '
                          'Renew or reactivate the account with the provider, then sync again.')


def _record_provider_facts(account_id: int, info: dict) -> None:
    """Store what a refusing auth answer said about the account. Only what it said: a
    refusal often names the status and nothing else, and the expiry and connection counts
    the last good sync recorded are still the best known values."""
    @retry_on_locked()
    def _store_and_commit():
        account = db.session.get(Account, account_id)
        if account is None:
            return
        for name, value in info.items():
            if value is not None:
                setattr(account, f'provider_{name}', value)
        db.session.commit()

    _store_and_commit()


def _update_expiry_alerts(account_id: int) -> None:
    """account_expiry.update_alerts() after a sync read the provider's answer. A failure is
    logged and left to the hourly check: it must not turn a finished sync into a failed one."""
    from .account_expiry import update_alerts
    try:
        update_alerts(account_id)
    except Exception:
        # A commit still locked after its retries re-raises with the session needing a
        # rollback, and the sync's next write would fail on it.
        db.session.rollback()
        log.exception('Account %d: the subscription expiry alert could not be updated',
                      account_id)


def _logins_to_ask(account_id: int) -> list:
    """The logins a sync of `account_id` asks the provider about: typed by hand (no
    playlist's own), turned on here, at home on this account so a shared one is asked once,
    and no Xtream account's own login, which that account's sync already reads."""
    from .database import AccountLogin, Login
    rows = (db.session.query(Login)
            .join(AccountLogin, AccountLogin.login_id == Login.id)
            .filter(AccountLogin.account_id == account_id, AccountLogin.enabled.is_(True),
                    Login.playlist_account_id.is_(None), Login.home_account_id == account_id)
            .order_by(AccountLogin.position, Login.id).all())
    if not rows:
        return []
    own = {(u, p) for u, p in db.session.query(Account.username, Account.password).filter(
        Account.account_type == 'xtream', Account.username.isnot(None), Account.username != '')}
    return [lg for lg in rows if (lg.username, lg.password) not in own]


def _login_api_base(account, login_id: int) -> str | None:
    """Where a login's own subscription facts are asked for, the first that applies and
    never a second: the login's own active host (another reseller's panel, on the scheme
    the account's streams use); an Xtream account's API address, which is where account
    data is fetched (CLAUDE.md, the API endpoint and the stream endpoint); else the origin
    the account's streams are on, the only address an M3U account has. That last one is a
    guess: a stream host need not answer player_api.php, and a failed read says so."""
    from urllib.parse import urlsplit
    from .account_links import host_list, login_hosts_for_logins
    sample = (db.session.query(Channel.stream_url)
              .filter(Channel.account_id == account.id, Channel.stream_url.like('http%'))
              .first())
    parts = urlsplit(sample[0]) if sample else None
    scheme = parts.scheme if parts else 'http'
    own = login_hosts_for_logins([login_id])[login_id]
    active = next((h.host for h in own if h.is_active), None) or (own[0].host if own else None)
    if active:
        return f'{scheme}://{active}'
    if account.account_type == 'xtream' and account.base_url:
        return account.base_url
    _hosts, account_host = host_list(account.id)
    host = account_host or (parts.netloc if parts else None)
    return f'{scheme}://{host}' if host else None


def _read_login_subscription(account, login_id: int, name: str, username: str,
                             password: str, cfg: dict) -> int:
    """read_login_subscriptions() for one login: ask once and store the answer or why
    there was none. Returns 1 when the provider was asked, 0 when there was nowhere to ask."""
    from urllib.parse import urlsplit
    from .database import Login
    from .url_utils import fetch_failure_sentence
    from .xtream_client import XtreamClient
    base = _login_api_base(account, login_id)
    facts, error, asked = {}, None, 0
    if base is None:
        error = 'This account has no address to ask the provider at.'
    else:
        asked = 1
        host = urlsplit(base).hostname or 'The server'
        try:
            facts = parse_provider_account_info(
                XtreamClient(base, username, password, cfg=cfg).check_auth())
            if facts['status'] is None and facts['exp_date'] is None:
                # A server that answers the auth request with a playlist, or with nothing
                # about the subscription, has not said "no end date".
                facts, error = {}, (f'{host} answered, but said nothing about this '
                                    'login\'s subscription.')
        except ProviderAccountInactive as exc:
            # An answer, not a failure: the provider named the status, and often the date.
            facts = {k: v for k, v in parse_provider_account_info(exc.auth_payload).items()
                     if v is not None}
        except RequestException as exc:
            error = fetch_failure_sentence(exc, url=base)
        except ValueError as exc:
            error = ('The provider refused this username and password.'
                     if 'Authentication failed' in str(exc) else
                     f'{host} did not answer like an Xtream server, so nothing could be '
                     f'read.')
        if error:
            error = mask_creds_in_text(mask_account_urls_in_text(error, base))
            log.warning('Account %d: login %d ("%s") could not be asked about its '
                        'subscription: %s', account.id, login_id, name, error)

    @retry_on_locked()
    def _store_and_commit():
        row = db.session.get(Login, login_id)
        if row is None:
            return
        row.provider_read_at = datetime.utcnow()
        row.provider_read_error = error[:255] if error else None
        if not error:
            if 'status' in facts:
                row.provider_status = facts['status']
            if 'exp_date' in facts:
                row.provider_exp_date = facts['exp_date']
        db.session.commit()

    _store_and_commit()
    return asked


def read_login_subscriptions(account_id: int, cfg: dict) -> int:
    """Ask the provider about each login typed by hand on this account: one auth request
    apiece, once per sync, and never a retry (dev/changelog/2241). What it said goes on the
    login (`provider_status`, `provider_exp_date`); an ask that gave no answer stores why
    in `provider_read_error` and keeps the last date, so a refusal or a dead host is never
    read as "no end date". Returns how many were asked. Never raises: the sync has finished."""
    from .account_expiry import update_login_alerts
    account = db.session.get(Account, account_id)
    asked = 0
    for login_id, name, username, password in [(lg.id, lg.name, lg.username, lg.password)
                                               for lg in _logins_to_ask(account_id)]:
        try:
            asked += _read_login_subscription(account, login_id, name, username, password, cfg)
            update_login_alerts(login_id)
        except Exception:
            # One login's failure leaves the others to be asked, and never touches the sync.
            db.session.rollback()
            log.exception('Account %d: login %d could not be asked about its subscription',
                          account_id, login_id)
    return asked


def _download_failure_words(exc, urls) -> str:
    """Why a sync or a guide refresh failed, as what is stored and shown: one plain
    sentence naming the host for a failed download (url_utils.fetch_failure_sentence()),
    and the message as it is for everything else, which is already ChannelBin's own words
    (a provider's refusal, a parse error). Account URLs are masked in full either way; the
    exception's own text goes to the log (dev/changelog/2244)."""
    from .url_utils import fetch_failure_sentence
    urls = [u for u in urls if u]
    if isinstance(exc, RequestException):
        return mask_account_urls_in_text(fetch_failure_sentence(exc, urls[0] if urls else None),
                                         *urls)
    return mask_account_urls_in_text(str(exc), *urls)


def _do_sync(account_id: int, stop_event: threading.Event, use_dump: bool = False,
             force_epg_resync: bool = False) -> None:
    cfg = load_config()
    sync_cfg = cfg.get('sync', {})
    timeout = sync_cfg.get('request_timeout_seconds', 30)
    epg_days = sync_cfg.get('epg_days_ahead', 3)

    account = db.session.get(Account, account_id)
    if account is None:
        log.error('sync_account: account %d not found', account_id)
        return

    # Captured before this sync's own writes overwrite them - the channel-lifecycle
    # alerts (DESIGN-sync-resilience.md §5) need the PRIOR sync's baseline to detect a
    # shrink/missing transition, same pattern as the EPG collapse guard's baseline read.
    # sync_time anchors "seen by this sync" - it must predate _upsert_channels' own
    # stamping, never a fresh datetime.utcnow() read after the fact (see
    # _raise_channel_lifecycle_alerts's docstring).
    sync_time = datetime.utcnow()
    previous_last_sync_at = account.last_sync_at
    channel_count_baseline = account.channel_count or 0
    # Read before the sync-log prune below, which can delete the very row it names: an
    # account that last synced longer ago than sync_log_keep_days loses that row at the start
    # of this sync, and its per-sync diffs would then have no lower bound.
    previous_sync_started_at = _previous_sync_started_at(account_id, previous_last_sync_at)

    # Read here, not in the except block below: a failed flush leaves the session needing
    # a rollback, so touching `account` down there could raise instead of masking. These
    # are the account-owned URLs a requests exception will have stringified in full
    # (DESIGN-secrets.md §4.2).
    account_urls = (account.m3u_url, account.epg_url, account.base_url,
                    *(u for (u,) in db.session.query(EpgSource.url).filter(
                        EpgSource.owner_account_id == account_id, EpgSource.url.isnot(None))))
    # Same reason: the failure-path alert below titles itself with the account name, and by
    # then the session has been rolled back and this instance expired.
    account_name = account.name

    # Mark syncing and create log entry
    @retry_on_locked()
    def _mark_syncing_and_commit():
        account.status = ACCOUNT_STATUS_SYNCING
        account.last_error = None
        log_entry = AccountSyncLog(
            account_id=account_id,
            started_at=datetime.utcnow(),
            status=SYNC_LOG_IN_PROGRESS,
        )
        db.session.add(log_entry)
        db.session.commit()
        return log_entry

    sync_log = _mark_syncing_and_commit()

    if stop_event.is_set():
        _mark_sync_cancelled(account_id, sync_log, detail=_CANCEL_LEFT_NOTHING)
        return

    # Clean up old sync logs. Own closure+commit: previously this delete had no commit
    # of its own and rode on the next closure's commit - a lock-retry rollback there would
    # silently drop the delete without re-running it.
    sync_log_keep_days = sync_cfg.get('sync_log_keep_days', 30)
    if sync_log_keep_days and sync_log_keep_days > 0:
        @retry_on_locked()
        def _prune_old_sync_logs_and_commit():
            cutoff = datetime.utcnow() - timedelta(days=sync_log_keep_days)
            AccountSyncLog.query.filter(
                AccountSyncLog.account_id == account_id,
                AccountSyncLog.started_at < cutoff,
            ).delete(synchronize_session=False)
            db.session.commit()

        _prune_old_sync_logs_and_commit()

    # Drives the search-index rebuild in the `finally` below. Set once the channel upserts
    # have COMMITTED, which happens early on purpose (see the m3u branch's comment) - from
    # that moment the indexes describe data that no longer exists, whether or not the rest of
    # this sync succeeds, so the rebuild cannot live only on the success path.
    rebuild_needed = False
    try:
        account_type = (account.account_type or 'm3u')
        drifted: list[tuple] = []   # set by whichever channel-sync branch runs; read after both
        # None = EPG fetch/import was healthy (or skipped); a string means the sync should
        # finish PARTIAL (DESIGN-sync-resilience.md §2) - set by whichever EPG branch runs.
        epg_degradation_reason: str | None = None
        # Live-vs-VOD classification outcome (DESIGN-live-vod.md §4). Only the Xtream branch
        # can classify authoritatively; a plain M3U account has no provider catalog to
        # consult, so it stays None and raises no alert - that is normal operation for the
        # account type, not a degradation (§4.2).
        classify_outcome: str | None = None
        # The sentence naming what the provider sent when classification did not apply, for
        # the sync log and the alert (dev/changelog/1359). None while it applied.
        classify_note: str | None = None
        # How many channels ended up with a stream URL we constructed rather than one the
        # provider supplied (DESIGN-live-vod.md §4.3). M3U accounts always get real URLs
        # from their playlist, so this stays 0 for them.
        constructed_urls: int = 0
        # Where constructed URLs were built on: the provider's own declared stream location
        # (server_info) or, when it declares none, this account's base_url as a fallback.
        # base_url is the API endpoint, so using it for streams is a guess the alert names.
        stream_origin_used: str | None = None
        # The provider account facts from the auth response's user_info block (see
        # parse_provider_account_info). Stays all-None for M3U accounts, which never
        # authenticate this way.
        provider_info: dict = {}

        # The categories the previous sync saw, read before the upsert below overwrites a
        # moved channel's category_name - after it, the old name is gone. A first sync has
        # nothing before it ({}), and a previous sync with no identifiable start leaves the
        # diff untracked (None) rather than reporting every category as new.
        if previous_last_sync_at is None:
            categories_before: dict | None = {}
        elif previous_sync_started_at is None:
            categories_before = None
        else:
            categories_before = _category_tallies(account_id, previous_sync_started_at)

        if account_type == 'm3u':
            # Fetched OUTSIDE the closure below: retry_on_locked re-runs its whole body, so
            # a playlist download in there is re-issued on every lock retry against a
            # provider that allows one connection at a time (dev/changelog/683).
            m3u_streams = _fetch_m3u_streams(account, timeout, cfg)
            # The download above is one uninterruptible blocking call, so a cancel issued
            # during it is honored the moment it returns rather than after the upsert.
            _raise_if_cancelled(stop_event, _CANCEL_LEFT_NOTHING)

            @retry_on_locked()
            def _upsert_m3u_channels_and_commit():
                n = _upsert_channels(account, m3u_streams, cfg, stop_event=stop_event)
                db.session.commit()
                return n

            # Commit channel upserts now (rather than leaving them pending through
            # the EPG fetch+import below) so the write lock is only held for this
            # batch, not for the whole sync - see dev/docs/BUGS.md for the incident this fixes.
            (channels_synced, skipped_malformed, skipped_duplicate, drifted,
             new_channel_ids) = _upsert_m3u_channels_and_commit()
            rebuild_needed = True
            _publish_channel_count(account_id)
            _apply_hide_rules_after_upsert(account_id, account.name)
            _raise_if_cancelled(stop_event, _CANCEL_KEPT_EPG)
        else:
            # Xtream path
            from .xtream_client import (XtreamClient, FileXtreamClient, _get_latest_dump_dir,
                                        _fetch_and_classify_xtream_streams)

            if use_dump:
                dump_dir = _get_latest_dump_dir(cfg, account_id)
                log.info('Sync from dump: using %s', dump_dir)
                client = FileXtreamClient(
                    dump_dir, account.base_url, account.username, account.password
                )
            else:
                client = XtreamClient(account.base_url, account.username, account.password,
                                      timeout=timeout, cfg=cfg)
            # Kept, not discarded: server_info carries the provider's own statement of
            # where its streams live, which any constructed URL is built on. Re-fetching
            # auth later to get it would be a second provider connection for data we
            # already hold, and these accounts run at max_connections: 1.
            try:
                auth_data = client.check_auth()
            except ProviderAccountInactive as exc:
                # Recorded before the sync stops, so the account page shows the status and
                # expiry the provider gave as the reason.
                _record_provider_facts(account_id, parse_provider_account_info(exc.auth_payload))
                _update_expiry_alerts(account_id)
                raise
            log.info('Xtream auth OK for account %d (%s)', account_id, account.name)

            stream_origin_used = stream_origin_from_server_info(auth_data)
            provider_info = parse_provider_account_info(auth_data)

            # Fetched and classified OUTSIDE the closure below - three provider API calls
            # that must not be re-issued on a lock retry; see the m3u branch above.
            xtream_streams, classify_outcome, constructed_urls, classify_note = (
                _fetch_and_classify_xtream_streams(account, client, cfg, stream_origin_used))
            _raise_if_cancelled(stop_event, _CANCEL_LEFT_NOTHING)   # see the m3u branch

            @retry_on_locked()
            def _upsert_xtream_channels_and_commit():
                n = _upsert_channels(account, xtream_streams, cfg, stream_origin_used,
                                     stop_event=stop_event)
                db.session.commit()
                return n

            # Commit now - see the m3u branch above for why.
            (channels_synced, skipped_malformed, skipped_duplicate, drifted,
             new_channel_ids) = _upsert_xtream_channels_and_commit()
            rebuild_needed = True
            _publish_channel_count(account_id)
            _apply_hide_rules_after_upsert(account_id, account.name)
            _raise_if_cancelled(stop_event, _CANCEL_KEPT_EPG)

            # Every Xtream account has exactly one provider source (DESIGN-epg-sources.md
            # §3). Created here as well as at account creation so an account whose type was
            # changed to Xtream, or that predates sources, is never left without one.
            @retry_on_locked()
            def _ensure_provider_source_and_commit():
                ensure_provider_source(db.session.get(Account, account_id))
                db.session.commit()

            _ensure_provider_source_and_commit()

        # A row this sync inserted has no provider channel until the fold's recompute gives
        # it one, and a guide is its provider channel's: without this a new account's first
        # sync would import no listings, and a new channel none until the sync after
        # (dev/changelog/2039). The recompute further down still runs, since the playlist's
        # host rows can re-render URLs after this.
        duplicate_streams.recompute_and_commit()
        _raise_if_cancelled(stop_event, _CANCEL_KEPT_EPG)

        # One refresh per source this sync carries (DESIGN-epg-sources.md §8.1). Each writes
        # its own status and alerts; the sync finishes PARTIAL naming every source that
        # degraded (§9.1), so the sync log keeps the meaning DESIGN-sync-resilience.md §2
        # gave it.
        epg_synced = 0
        degraded: list[str] = []
        # A source skipped because another thread was already refreshing it: named in the
        # sync log so the 0 it contributed has a reason, but not a degradation - nothing
        # about the guide is wrong, so the sync does not finish PARTIAL over it.
        skipped: list[str] = []
        # Channels a source's import left with no guide. Named here on every sync, since
        # only a loss past sync.epg_coverage_lost_alert_percent raises the alert; not a
        # degradation either way, as the import itself worked.
        coverage_notes: list[str] = []
        for source in sources_refreshed_by_sync(account_id):
            if use_dump and source.kind == EPG_SOURCE_PROVIDER:
                xmltv_path = os.path.join(dump_dir, 'xmltv.xml')
                if not os.path.exists(xmltv_path):
                    log.warning('No xmltv.xml in dump dir, skipping EPG source %d', source.id)
                    continue
                case_sensitive = case_sensitive_matching(cfg)
                with open(xmltv_path, 'rb') as f:
                    synced, reason = import_source(
                        source, f.read(), epg_days, case_sensitive, cfg, force_epg_resync,
                        stop_event=stop_event, notes=coverage_notes)
            else:
                synced, reason = refresh_source(
                    source, timeout, epg_days, cfg, force_epg_resync=force_epg_resync,
                    stop_event=stop_event, notes=coverage_notes)
            epg_synced += synced
            if reason and reason.startswith(REFRESH_SKIPPED):
                skipped.append(f'EPG source "{source.name}": {reason}')
            elif reason:
                degraded.append(f'EPG source "{source.name}": {reason}')
        epg_degradation_reason = ' '.join(degraded) or None
        epg_log_notes = ' '.join(degraded + skipped + coverage_notes) or None
        # Event channels are matched by their names, which change here and not at a guide import,
        # and a sync can import no guide at all (design 6.8). Queued after the import's own request
        # on purpose: the job's fixed id makes the two one run.
        from .sports_match import run_needed
        if run_needed():
            from .scheduler import queue_sports_match
            queue_sports_match(reason=f'account #{account_id} synced its channels')
        # Which categories are event channels by their guide is a share of each one's channels.
        from .scheduler import queue_event_categories
        queue_event_categories(reason=f'account #{account_id} synced its channels')

        # "Removed this sync" = the immediate per-sync diff (channels the previous sync
        # touched that this one didn't) - not _raise_channel_lifecycle_alerts's delayed
        # channel_missing_after_days threshold, confirmed deliberately. A first sync has
        # no previous sync to diff against, so that's a true zero; a previous sync whose
        # start cannot be identified leaves the count untracked (None), never a false 0.
        if previous_last_sync_at is None:
            channels_removed_count = 0
        elif previous_sync_started_at is None:
            channels_removed_count = None
        else:
            channels_removed_count = Channel.query.filter_by(account_id=account_id).filter(
                Channel.last_seen_at < sync_time,
                Channel.last_seen_at >= previous_sync_started_at,
            ).count()

        if categories_before is None:
            categories_added_json = categories_removed_json = None
        else:
            categories_added_json, categories_removed_json = _category_diff_json(
                categories_before, _category_tallies(account_id, sync_time))

        # Both counts and the duplicate recompute run OUTSIDE the success closure below, and
        # must stay out of it. The closure's first assignment dirties the account row, so the
        # first query after it autoflushes and takes the single write lock - which the EPG
        # count and the recompute would then hold for the rest of the read pass while the
        # recorder and watchdog writers can only wait on busy_timeout. They are also reads of
        # work that committed long before (the channel upserts above, the EPG batches inside
        # import_source), so nothing here depends on the closure's own writes and hoisting
        # them changes no value. See dev/changelog/685.
        channel_count_total = Channel.query.filter_by(account_id=account_id).count()
        # Deliberately unfiltered by `hidden`, and it needs no filter: hidden channels are
        # excluded from the import and their entries are deleted when they are hidden, so
        # this count IS the visible one. Adding a hidden filter here would hide leftover rows
        # from a purge that failed, which is exactly the discrepancy worth being able to see
        # (dev/changelog/781).
        epg_entry_count_total = account_listing_count(account_id)
        # The playlist's own host and login as rows on the account, re-rendering the URLs when
        # the host list changed - its own commit, ahead of the success closure for the reason
        # above. One pass over the channels answers both and the stamp (dev/changelog/1670).
        facts = playlist_facts(account_id)
        try:
            playlist_changes = list_playlist_rows(account_id, facts['host'], facts['pair'])
        except IntegrityError:
            # A manual add listed the same account's playlist login in the moment between
            # this sync's read and its write (uq_logins_playlist_account). The row is there;
            # the next sync compares against it. The channels this sync wrote stand.
            db.session.rollback()
            log.warning('Account %d: the playlist\'s rows were listed by another writer during '
                        'the sync; leaving them to the next sync', account_id)
            playlist_changes = []
        note_playlist_changes(account_id, account.name, playlist_changes)
        listed_hosts, active_host = host_list(account_id)
        stream_host = (active_host if active_host and facts['stream_host'] in listed_hosts
                       else facts['stream_host'])

        duplicate_streams.recompute_and_commit()

        @retry_on_locked()
        def _mark_success_and_commit():
            now = datetime.utcnow()
            interval_hours = account.sync_interval_hours or sync_cfg.get('sync_interval_hours', config_default('sync.sync_interval_hours'))
            account.status = ACCOUNT_STATUS_OK
            account.last_sync_at = now
            account.next_sync_at = now + timedelta(hours=interval_hours)
            account.channel_count = channel_count_total
            account.epg_entry_count = epg_entry_count_total
            account.stream_host = stream_host
            account.constructed_stream_url_count = constructed_urls
            account.provider_status = provider_info.get('status')
            account.provider_exp_date = provider_info.get('exp_date')
            account.provider_is_trial = provider_info.get('is_trial')
            account.provider_max_connections = provider_info.get('max_connections')
            account.provider_active_connections = provider_info.get('active_connections')
            account.provider_allowed_output_formats = provider_info.get('allowed_output_formats')
            account.provider_stream_origin = stream_origin_used

            # PARTIAL (not plain SUCCESS) whenever the EPG fetch/import degraded - a sync
            # that "succeeded" with a silently-empty EPG must be distinguishable from a
            # fully-healthy one (DESIGN-sync-resilience.md §2) - and whenever the live
            # channel filter could not run, which raises its own WARN alert: a sync row
            # reading plain Success beside that alert left nothing on the account page to
            # explain it (dev/changelog/1359). account.status stays OK: it's a control value
            # the scheduler/route guards key off, not a display concern.
            degraded_sync = bool(epg_degradation_reason or classify_note)
            sync_log.status = SYNC_LOG_PARTIAL if degraded_sync else SYNC_LOG_SUCCESS
            sync_log.completed_at = now
            sync_log.channels_synced = channels_synced
            sync_log.epg_entries_synced = epg_synced
            sync_log.channels_added = len(new_channel_ids)
            sync_log.channels_removed = channels_removed_count
            sync_log.categories_added = categories_added_json
            sync_log.categories_removed = categories_removed_json
            sync_log.skipped_malformed_urls = skipped_malformed
            sync_log.skipped_duplicate_stream_ids = skipped_duplicate
            # On a SUCCESS this carries only the refresh-skipped and lost-guide notes, which
            # the account page's log line shows beside the counts. The channel-side note goes first, in
            # the order the sync ran.
            sync_log.error_message = ' '.join(n for n in (classify_note, epg_log_notes) if n) or None
            db.session.commit()

        _mark_success_and_commit()

        # A row this sync did not list is "unlisted" only now that the sync is stamped, and
        # the fold keeps a listed copy over an unlisted one (duplicate_streams.unlisted_expr()).
        # Re-ranked here, so a stream the provider re-listed under a new row shows as that
        # row at once, for a channel group's member first (dev/changelog/2032).
        @retry_on_locked()
        def _rerank_unlisted_and_commit():
            bound = last_sync_bounds([account_id]).get(account_id)
            if bound is None:
                return 0
            ids = [cid for (cid,) in db.session.query(Channel.id).filter(
                Channel.account_id == account_id, Channel.is_duplicate_stream,
                Channel.last_seen_at < bound)]
            moved = sum(duplicate_streams.rerank(chunk) for chunk in chunked(ids, 900))
            db.session.commit()
            return moved

        _rerank_unlisted_and_commit()

        # The WAL size rides along because a sync is the other operation that can plausibly
        # grow dvr.db-wal by gigabytes - one mass DELETE of this account's future EPG rows
        # followed by ~200 insert batches, and any reader holding a snapshot across that run
        # stops every checkpoint from rewinding the file. The daily maintenance reading says
        # which DAY the WAL grew; this says whether it was a sync. See dev/changelog/424.
        log.info(
            'Sync complete for account %d: %d channels, %d EPG entries - WAL now %s',
            account_id, channels_synced, epg_synced,
            fmt_bytes(current_wal_size_bytes()),
        )

        # The two skip counts are not alerted: they are written to this sync's own
        # AccountSyncLog row and shown on the account page, which is where a fact about what
        # one sync imported belongs (dev/changelog/926, 928).
        _alert_url_drift(account, drifted, sync_cfg)
        _write_channel_url_drift_events(drifted)
        # EPG alerts are raised per source, inside each refresh (DESIGN-epg-sources.md §9.1).

        # Live-vs-VOD classification degradations (DESIGN-live-vod.md §4). Both are
        # evaluated every sync so a standing one auto-resolves once the provider recovers.
        # An M3U account leaves classify_outcome None, which resolves both and alerts on
        # neither - it has no catalog to consult and that is not a fault (§4.2).
        from .xtream_client import CLASSIFY_REFUSED, CLASSIFY_UNAVAILABLE
        unavailable = classify_outcome == CLASSIFY_UNAVAILABLE
        refused = classify_outcome == CLASSIFY_REFUSED
        _raise_or_resolve_standing_alert(
            'SYNC_LIVE_CLASSIFY_UNAVAILABLE',
            source=f'account:{account_id}:live-classify',
            active=unavailable,
            title=f'{account.name}: could not tell live channels from VOD',
            body=_classify_alert_body(
                classify_note, len(new_channel_ids),
                'ChannelBin asks the provider for its list of live channels on every sync and '
                'keeps only the playlist entries on it, which is how movies and series are '
                'left out. Entries on a movie or series path were still left out, and no '
                'channels were removed.',
                'If it keeps coming back, the provider is not answering that request, and '
                'it is on their side: check that their own app still lists live channels, '
                'and contact them if it does not.') if unavailable else '',
        )
        _raise_or_resolve_standing_alert(
            'SYNC_LIVE_CLASSIFY_REFUSED',
            source=f'account:{account_id}:live-classify-collapse',
            active=refused,
            title=f'{account.name}: live-channel filtering refused (collapse guard)',
            body=_classify_alert_body(
                classify_note, len(new_channel_ids),
                'Filtering by that list would have cut this account to a small fraction of '
                'its channels, which usually means the list came back cut short rather than '
                'that the channels are gone. No channels were removed.',
                'If it keeps coming back, the provider\'s live channel list is coming back '
                'short on every sync: check that their own app lists all your live channels, '
                'and contact them if it does not.') if refused else '',
        )

        # Constructed stream URLs are not alerted: the count is on the account row
        # (`constructed_stream_url_count`), and the account page carries the full
        # explanation as a standing banner for exactly as long as it is true
        # (templates/account_detail.html, dev/changelog/928).

        # This sync got far enough to import channels, so whatever blocked a previous one
        # is fixed - clear the standing alert. A sync that had to build its own URLs is
        # still SUCCESS, not PARTIAL, by design: for a provider whose playlist endpoint
        # is permanently disabled that is the normal steady state, and a status that is
        # always degraded stops carrying information. The alert above is the surface.
        _raise_or_resolve_standing_alert(
            'SYNC_URL_CONSTRUCTION_BLOCKED',
            source=f'account:{account_id}:url-construction-blocked',
            active=False,
        )

        # This sync reached the end, so a SYNC_FAILED standing from an earlier attempt is
        # describing a state that no longer exists. PARTIAL counts as finished here: the
        # sync itself completed, and its EPG degradation has its own standing alert above.
        _raise_or_resolve_standing_alert(
            'SYNC_FAILED',
            source=f'account:{account_id}:sync-failed',
            active=False,
        )

        # The account just synced, so it is by definition no longer overdue. This is the
        # self-clearing half the overdue alert promises (dev/changelog/923 decision 8) and it
        # belongs on the success path rather than on a sweep: nothing else knows the account
        # caught up.
        update_overdue_alert(account_id, sync_cfg)

        # A sync that reached the end on the rolled host is the proof the roll worked - the
        # self-clearing half of ACCOUNT_HOST_ROLLED (app/account_links.py).
        clear_rolled_alert_after_sync(account_id)

        # The provider's end date may have moved (a renewal) or come within the week.
        _update_expiry_alerts(account_id)
        if not use_dump:
            try:
                read_login_subscriptions(account_id, cfg)
            except Exception:
                # The sync itself has finished and stands; the next one asks again.
                db.session.rollback()
                log.exception('Account %d: its typed logins could not be asked about their '
                              'subscriptions', account_id)

        _raise_channel_lifecycle_alerts(account, cfg, sync_time, previous_last_sync_at,
                                        channel_count_baseline, new_channel_ids)

    except SyncCancelled as exc:
        # Ahead of the broad handler below on purpose: a cancel reaching that one would be
        # persisted as ERROR, which is the opposite of what happened.
        log.info('Sync cancelled for account %d: %s', account_id, str(exc) or 'no detail')
        # Cancel means stop now: a rebuild here would answer a cancellation with ~12s of
        # held write lock. The staleness is safe - the watermark check in
        # search_index_readiness() sends search back to LIKE until a sync finishes.
        rebuild_needed = False
        _mark_sync_cancelled(account_id, sync_log, detail=str(exc) or None)

    except Exception as exc:
        # Captured into a plain local because Python deletes `exc` when the except
        # block exits - a closure reading `exc` directly only works while still
        # inside the block, which is too fragile to rely on.
        # Masked because requests exceptions stringify with the full credentialed URL, and
        # this string is persisted, rendered in the UI, and can be pushed off-box as an alert.
        # The account's own URLs lose their whole path (they may BE the credential); anything
        # else in the message still gets the generic heuristics.
        # Built here, above the log line, because the SYNC_FAILED alert raised below carries
        # this same string as its body - masking the one message twice is two chances for the
        # log and the alert to disagree about what was redacted.
        raw_error = mask_account_urls_in_text(str(exc), *account_urls)
        error_message = _download_failure_words(exc, account_urls)
        if isinstance(exc, ProviderAccountInactive):
            error_message += _INACTIVE_SYNC_STOPPED
        # log.error with a pre-rendered traceback, not log.exception: the handler-level
        # CredentialMaskingFilter masks a traceback with the generic heuristics only, and
        # a path-token account URL matches none of them. Marked already_alerted because
        # SYNC_FAILED below is this condition's own typed alert (dev/changelog/930).
        log.error('Sync failed for account %d: %s%s\n%s', account_id, error_message,
                  '' if raw_error == error_message else f' ({raw_error})',
                  mask_account_urls_in_text(traceback.format_exc(), *account_urls),
                  extra={'already_alerted': True})

        # Rollback is required before touching the session again - a failed flush
        # leaves the transaction in a "needs rollback" state; any subsequent commit
        # without rollback raises InvalidRequestError and the error status never saves.
        @retry_on_locked()
        def _mark_error_and_commit():
            db.session.rollback()
            finalize_sync_state(
                account_id, ACCOUNT_STATUS_ERROR, SYNC_LOG_ERROR,
                account_message=error_message,
                log_message=error_message,
                sync_log_id=getattr(sync_log, 'id', None),
            )
            db.session.commit()

        try:
            _mark_error_and_commit()
        except Exception:
            log.exception('Failed to persist error state for account %d', account_id)

        # Raised only AFTER the rollback above, for the reason spelled out on the blocked-
        # construction alert below: create_alert commits, and until _mark_error_and_commit
        # has run the session can be in a needs-rollback state. Standing rather than one row
        # per attempt, and resolved by the next sync that finishes, because a failure that
        # has since recovered must not go on standing - "Sync failed for account 2" sat open
        # through eight days of successful syncs (dev/changelog/930).
        _raise_or_resolve_standing_alert(
            'SYNC_FAILED',
            source=f'account:{account_id}:sync-failed',
            active=True,
            title=f'{account_name}: sync failed',
            body=error_message,
        )

        # Raised only AFTER the rollback above: the blocked construction aborts the upsert
        # loop mid-flight, so the session is in a needs-rollback state until then and any
        # write here (create_alert commits) would fail with InvalidRequestError.
        if isinstance(exc, StreamUrlConstructionBlocked):
            _raise_or_resolve_standing_alert(
                'SYNC_URL_CONSTRUCTION_BLOCKED',
                source=f'account:{account_id}:url-construction-blocked',
                active=True,
                title=f'{account_name}: no URL format set, so no channels could be imported',
                body=(
                    'This provider does not supply stream URLs - only its channel catalog '
                    'could be read - so ChannelBin has to build the URLs itself. It cannot, '
                    'because URL Normalization is set to Disabled, which leaves no format to '
                    'build them in. No channels were imported and nothing was changed.\n\n'
                    'Set URL Normalization on this account, or as the global default in '
                    'Settings, and sync again. If you are unsure which to pick, choose '
                    f'"{norm_mode_label(NORM_MPEGTS)}" ({norm_mode_example(NORM_MPEGTS)}) - '
                    'it is the most widely accepted form, and the trailing ".ts" of the '
                    'other MPEG-TS spelling is often blocked by Cloudflare.'
                ),
            )

    finally:
        # Both search indexes are derived from what this sync rewrote, so they are stale the
        # moment the channel upserts commit. In a `finally` rather than on the success path
        # because the upserts commit BEFORE the EPG fetch, and a provider timeout there is the
        # single most common way a sync fails - leaving committed channels the index has never
        # seen, and renamed channels still matching their old names.
        #
        # Deliberately outside every decorated closure above: this is a bulk rebuild, not part
        # of any of their read-modify-write units, and a lock retry on one of them must never
        # drag a multi-second rebuild along with it. It never raises - a failed rebuild alerts
        # and leaves search on its LIKE fallback rather than failing a sync whose own work is
        # already committed and correct, and raising from a `finally` would replace the real
        # exception the except block above just handled.
        if rebuild_needed:
            from .search_index import rebuild_search_indexes
            rebuild_search_indexes(f'account {account_id} sync', only_changes=True)


# How far into a playlist to look for the #EXTM3U header before giving up. Real providers
# put licence text or a branding line above it - m3upt.com opens with a "# M3UPT.com - IPTV
# playlist ... Public and official streams only." comment - and rejecting those cost the
# entire sync, all channels, on a playlist every other player reads fine. Bounded rather
# than unlimited so the check keeps doing its actual job: an HTML error page or a login
# redirect served in place of a playlist still has no #EXTM3U anywhere near the top and is
# still refused (dev/docs/BUGS.md 2026-08-09, dev/changelog/523).
_M3U_HEADER_SCAN_LINES = 10


def _looks_like_m3u(text: str) -> bool:
    """True if #EXTM3U appears within the first few non-blank lines. A byte order mark is
    read past: it is not whitespace to str.strip(), so a text decoded without utf-8-sig
    still carries it. The one test of "is this a playlist" for every fetch that asks it,
    the Xtream client's included (dev/docs/BUGS.md 2026-10-17)."""
    seen = 0
    for line in text.lstrip('\ufeff').splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith('#EXTM3U'):
            return True
        seen += 1
        if seen >= _M3U_HEADER_SCAN_LINES:
            break
    return False


def _fetch_m3u_streams(account: Account, timeout: int, cfg: dict | None = None) -> list:
    """Fetch account.m3u_url and parse it into a list of stream dicts.

    Deliberately does no database work. The caller upserts these streams inside its own
    retry_on_locked closure, so a lock retry re-runs the write and never re-downloads the
    playlist - a multi-MB fetch against a provider that allows one connection at a time,
    possibly while a recording is live on that same account (dev/changelog/683).
    """
    log.info('Fetching M3U for account %d from %s', account.id, mask_url_path(account.m3u_url))
    resp = requests.get(account.m3u_url, timeout=timeout, headers=_request_headers(cfg))
    resp.raise_for_status()
    text = resp.content.decode('utf-8-sig', errors='replace').strip()
    if not _looks_like_m3u(text):
        # Masked here, not just at the log site: this message is persisted verbatim into
        # account.last_error / AccountSyncLog.error_message and rendered in the UI.
        raise ValueError(
            f'Expected M3U playlist from {mask_url_path(account.m3u_url)!r}, got: {text[:200]!r}')
    # Empty server_base_url skips the /live/-only filter - all channels are kept
    streams = _parse_m3u_as_streams(text)
    log.info('Parsed %d streams from M3U for account %d', len(streams), account.id)
    return streams


def _alert_url_drift(account: Account, drifted: list, sync_cfg: dict) -> None:
    """Raise/refresh the informational mass-URL-rewrite alert (DESIGN-url-drift.md 3/3).

    Purely observational: the sync has already succeeded by the time this runs and this
    must never block or fail it (a sync-blocking confirm gate was explicitly rejected).
    """
    threshold = sync_cfg.get('url_drift_alert_min_channels', 50)
    if not threshold or threshold <= 0 or len(drifted) < threshold:
        return

    source = f'account:{account.id}:url-drift'
    title = f'{account.name}: provider stream URLs changed on {len(drifted)} channel(s)'
    _old, _new = drifted[0][1], drifted[0][2]
    body = (
        f'The last sync of account "{account.name}" rewrote the stream URL of '
        f'{len(drifted)} existing channel(s) - typically the provider moving its stream '
        'domain or rotating the credentials embedded in every URL. Channel identity, guide '
        'placement, merged channels and history are unaffected (channels are matched by stream id, '
        'not URL), and scheduled recordings re-resolve their URL at record start. No action '
        f'is normally needed. Example: {mask_creds(_old)} -> {mask_creds(_new)}'
    )

    # Refresh the standing alert for this account rather than stacking one per sync while
    # the provider keeps drifting; read_at is cleared because a fresh mass rewrite is new
    # news even if the previous one was already read.
    @retry_on_locked()
    def _refresh_existing():
        existing = Alert.query.filter(
            Alert.alert_type == 'PROVIDER_URLS_CHANGED',
            Alert.source == source,
            Alert.dismissed_at.is_(None),
        ).all()
        if not existing:
            return False
        for a in existing:
            a.title = title[:255]
            a.body = body
            a.created_at = datetime.utcnow()
            a.read_at = None
        db.session.commit()
        return True

    if _refresh_existing():
        return

    from .alerts import create_alert
    create_alert('PROVIDER_URLS_CHANGED', title=title, body=body, source=source)


def _write_channel_url_drift_events(drifted: list) -> None:
    """Write a CHANNEL_URL_CHANGED ChannelEvent for every channel in `drifted`
    (DESIGN-url-drift.md 4/3), so the drift surfaces on that channel's own Activity
    Timeline - not just the account-level PROVIDER_URLS_CHANGED alert above, which only
    fires once the drift count crosses a threshold. Written for every drifted channel
    regardless of that threshold, by design (a mass rewrite is still a real, if repeated,
    fact about each individual channel's own history).

    One retry_on_locked closure batch-inserts every row and commits once - a mass domain
    move can drift thousands of channels in one sync, so this must never be one
    add()+commit per row (CLAUDE.md commit rule).
    """
    if not drifted:
        return

    @retry_on_locked()
    def _write_events_and_commit():
        for channel_id, old_url, new_url in drifted:
            db.session.add(ChannelEvent(
                channel_id=channel_id, event_type=CHANNEL_URL_CHANGED,
                detail=f'Provider stream URL changed: {mask_creds(old_url)} -> {mask_creds(new_url)}'))
        db.session.commit()

    _write_events_and_commit()


# Every degradation reason refresh_source / import_source can return starts with one of
# these prefixes, and each maps to exactly one alert type. A map rather than a chain of
# startswith() branches because the chain's trailing else silently absorbed any prefix
# added later - CLAUDE.md "a trailing else must never be the rendering of a real state".
# The prefixes are literals this module owns at both write sites; nothing outside parses
# them (they are also the user-facing text of AccountSyncLog.error_message).
#: refresh_source()'s reason when another thread already held the source's lock. Not a
#: degradation: the other refresh is importing the same file, so this maps to no alert and
#: never marks a sync PARTIAL - it is named in the sync log so the 0 it contributed has a
#: reason (dev/changelog/1298).
REFRESH_SKIPPED = 'refresh skipped:'

EPG_DEGRADATION_ALERT_TYPES = {
    'fetch failed:': 'EPG_SOURCE_FETCH_FAILED',
    'import refused:': 'EPG_SOURCE_COLLAPSE_REFUSED',
    'import truncated:': 'EPG_SOURCE_IMPORT_TRUNCATED',
    REFRESH_SKIPPED: None,
}


def _epg_degradation_alert_type(reason: str | None) -> str | None:
    """Which alert type a degradation reason belongs to, or None when the EPG was healthy.

    An unrecognized prefix is a defect in whoever added a reason without registering it,
    so it is logged and routed to the generic fetch-failure type - never dropped, which
    would leave a degraded sync with no surface at all.
    """
    if not reason:
        return None
    for prefix, alert_type in EPG_DEGRADATION_ALERT_TYPES.items():
        if reason.startswith(prefix):
            return alert_type
    log.error('EPG degradation reason has no registered prefix, routing it to the generic '
              'fetch-failure alert: %r', reason)
    return 'EPG_SOURCE_FETCH_FAILED'


def _classify_alert_body(note: str | None, added: int, why_it_matters: str,
                         if_it_repeats: str) -> str:
    """The body of a live-classification alert: what the provider sent, why that matters,
    what came in because of it, and what to try (dev/changelog/1359). The first sentence is
    the sync log's own note, so the alert and the account page's sync row say the same."""
    if added:
        came_in = (f'This sync added {added:,} new {plural(added, "channel")}. If '
                   'any of them are movies or series, this is why; the account page\'s '
                   'Activity line links them.')
    else:
        came_in = 'This sync added no new channels, so nothing extra came in.'
    # Paragraphs, not one run of sentences: the details dialog and the Alerts page both
    # keep the line breaks (white-space: pre-wrap).
    return '\n\n'.join([
        note or 'The provider\'s live channel list could not be used this sync.',
        f'{why_it_matters} {came_in}',
        'What to try: run Sync now on the account page. This alert clears itself on the '
        f'first sync that can use the list. {if_it_repeats}'])


def _raise_or_resolve_standing_alert(alert_type: str, source: str, active: bool,
                                     title: str = '', body: str = '', *,
                                     resurface: bool = True) -> None:
    """The shared shape behind every SYNC_* degradation alert (DESIGN-sync-resilience.md
    §3): while `active`, raise or refresh a WARN alert for (alert_type, source) rather than
    stacking one per sync; once the condition clears, auto-dismiss the standing one. Mirrors
    the GROUP_FORMAT_MISMATCH auto-resolve precedent (app/channel_groups.py:405-417) and
    generalizes `_alert_url_drift`'s refresh-only pattern above with a dismiss branch.

    Canonical home for this pattern - the EPG_SOURCE_* alerts and SYNC_FEED_SHRUNK need the
    identical shape; reuse this instead of another copy.

    `resurface=False` is for a caller that re-asks on a clock rather than on a new
    observation (the hourly expiry check): a standing row keeps its time and read state and
    only takes the new wording, or it would come back unread every hour.
    """
    from .alerts import create_alert, mark_cleared

    @retry_on_locked()
    def _refresh_or_dismiss_existing():
        existing = Alert.query.filter(
            Alert.alert_type == alert_type,
            Alert.source == source,
            Alert.dismissed_at.is_(None),
        ).all()
        if not existing:
            return False
        if active:
            for a in existing:
                a.title = title[:255]
                a.body = body
                if resurface:
                    a.created_at = datetime.utcnow()
                    a.read_at = None
        else:
            mark_cleared(existing)
        db.session.commit()
        return True

    if _refresh_or_dismiss_existing() or not active:
        return

    create_alert(alert_type, title=title, body=body, source=source)


#: How far past due an account has to fall before the overdue alert fires, in multiples of its
#: own sync interval. A sync is due at last_sync_at + interval, so 2 means "a whole interval has
#: gone by since it should have run" - the threshold decided in dev/changelog/923 (decision 8).
#: One interval would fire on every ordinary deferral, which is exactly the noise that decision
#: was written to avoid; an individual deferred sync is shown on the account, not alerted.
OVERDUE_INTERVAL_MULTIPLE = 2


def update_overdue_alert(account_id: int, sync_cfg: dict) -> None:
    """Raise or clear this account's standing "sync is overdue" alert.

    Called from both ends of the condition: scheduler.py when a sync is deferred past a
    recording (the only path that can let an account fall behind) and from the success path
    above (the only path that can bring it back). Nothing polls - a condition alert that has to
    be swept for is a condition alert that can go stale.

    An account with automatic sync switched off is never overdue: there is nothing it is late
    for. Neither is one that has never synced - that is UNSYNCED, a different state with its own
    surfaces, and calling a brand-new account "overdue" would be wrong on its first day.
    """
    account = db.session.get(Account, account_id)
    if account is None:
        return

    interval_hours = account.sync_interval_hours or sync_cfg.get('sync_interval_hours', config_default('sync.sync_interval_hours'))
    overdue_by = timedelta(hours=interval_hours * OVERDUE_INTERVAL_MULTIPLE)
    active = bool(
        account.sync_enabled
        and account.last_sync_at is not None
        and datetime.utcnow() - account.last_sync_at >= overdue_by
    )

    body = ''
    if active:
        body = (
            f'This account syncs every {interval_hours}h, but its last successful sync '
            f'finished {format_local(account.last_sync_at)} - more than '
            f'{interval_hours * OVERDUE_INTERVAL_MULTIPLE}h ago. Scheduled syncs are being '
            'deferred past recordings and have not yet found a gap long enough to run in, so '
            'this account\'s channel list and guide data are getting stale. Sync it by hand '
            'from the account page, or widen the gap by turning off "Skip sync during '
            'recording" in Settings. This alert clears itself on the next successful sync.'
        )

    _raise_or_resolve_standing_alert(
        'SYNC_ACCOUNT_OVERDUE',
        source=f'account:{account_id}:overdue',
        active=active,
        title=f'{account.name}: sync is overdue',
        body=body,
    )


def next_sync_map(accounts) -> dict:
    """{account_id: the next sync attempt, naive UTC or None} for a batch of accounts.

    The answer comes from the scheduler, because that is what decides it: the earliest of the
    account's interval job and any deferred-retry one-shot. `Account.next_sync_at` is only the
    fallback for an app with no scheduler running, and it is deliberately not preferred - it is
    written just when a sync succeeds and when the interval job is re-registered, so an account
    whose sync was deferred past a recording kept showing a time that had already gone by. Every
    "next sync" on the dashboard, the accounts list, the account page and the channel page read
    "overdue" while the real attempt was hours away (dev/changelog/941).

    Batched deliberately: one jobstore read serves a whole page, and the returned dict is what a
    per-row template loop indexes into. Never ask per row.
    """
    from .scheduler import next_sync_attempts

    scheduled = next_sync_attempts()
    return {
        account.id: (scheduled.get(account.id, account.next_sync_at)
                     if account.sync_enabled else None)
        for account in accounts
    }


def channel_lifecycle_state(channel: Channel, account: Account, cfg: dict,
                            completed_sync_count: int, earliest_sync_at) -> tuple[str | None, object]:
    """('missing' | 'new' | None, since_datetime) - the derived display state from
    DESIGN-sync-resilience.md §5, never stored. Pure function of its inputs: the caller
    MUST precompute completed_sync_count and earliest_sync_at once per account (a
    per-channel-row loop calling this must never trigger a query - CLAUDE.md "no hidden
    I/O in per-row loops").

    completed_sync_count: this account's AccountSyncLog rows with status SUCCESS/PARTIAL.
    earliest_sync_at: this account's earliest AccountSyncLog.started_at, or None.
    """
    sync_cfg = cfg.get('sync', {})
    missing_days = sync_cfg.get('channel_missing_after_days', 7)
    new_days = sync_cfg.get('channel_new_within_days', 3)
    now = datetime.utcnow()

    if (missing_days > 0 and channel.last_seen_at is not None
            and account.last_sync_at is not None
            and channel.last_seen_at < now - timedelta(days=missing_days)
            and account.last_sync_at > channel.last_seen_at):
        return 'missing', channel.last_seen_at

    if new_days > 0 and channel.first_seen_at is not None \
            and channel.first_seen_at > now - timedelta(days=new_days):
        first_sync_marker = earliest_sync_at or account.created_at
        in_first_sync_era = (
            completed_sync_count < 2
            or (first_sync_marker is not None
                and first_sync_marker > now - timedelta(days=new_days))
        )
        if not in_first_sync_era:
            return 'new', channel.first_seen_at

    return None, None


def get_sync_duration_estimates(account_ids) -> dict:
    """{account_id: (avg_seconds, run_count)} over each account's most recent completed
    syncs, capped at database.JOB_RUN_HISTORY_LIMIT rows - the account-sync half of the
    "estimated job runtime" feature (dev/changelog/592). Keyed per account, never averaged
    across accounts: a 34,012-channel sync and an 8,804-channel one are not the same job
    with the same average.

    Reuses AccountSyncLog rather than the generic JobRun table in database.py - this data
    already exists here, so a second copy would be exactly the duplication CLAUDE.md's
    "search before you write" rule forbids. PARTIAL counts as completed (a degraded-but-
    finished sync still took real wall-clock time); IN_PROGRESS/ERROR/CANCELLED don't -
    an aborted run's elapsed time isn't a useful estimate of how long the job takes to
    actually finish. An account with no completed sync yet is absent.
    """
    from .database import recent_duration_averages
    return recent_duration_averages(
        AccountSyncLog.account_id, AccountSyncLog.id, AccountSyncLog.started_at,
        AccountSyncLog.completed_at, account_ids,
        AccountSyncLog.status.in_(SYNC_LOG_IMPORTED), AccountSyncLog.completed_at.isnot(None))


def get_sync_duration_estimate(account_id: int):
    """get_sync_duration_estimates() for one account: (avg_seconds, run_count), or (None, 0)."""
    return get_sync_duration_estimates([account_id]).get(account_id, (None, 0))


def get_sync_last_runs(account_ids) -> dict:
    """{account_id: (started_at, completed_at, status, error_message)} - each account's
    newest finished sync row, in every status but IN_PROGRESS: an ERROR, a CANCELLED or a
    SKIPPED row is exactly what the Scheduled Jobs page's "last run" line is for, where the
    duration estimate above deliberately reads only the imported ones."""
    from .database import latest_run_per_key
    return latest_run_per_key(
        AccountSyncLog.account_id, AccountSyncLog.id, AccountSyncLog.started_at,
        AccountSyncLog.completed_at, AccountSyncLog.status, AccountSyncLog.error_message,
        account_ids, AccountSyncLog.status != SYNC_LOG_IN_PROGRESS)


def lifecycle_states_for_channels(channels, cfg, accounts_by_id=None) -> dict:
    """{channel.id: (state, since)} - channel_lifecycle_state() for a batch of channels,
    with the two per-account aggregates it needs fetched ONCE for the whole batch.

    Lives here, beside the function it batches, because more than one surface renders these
    states now (the Channels hub, the channel detail page, the channel search's row payload)
    and each of them would otherwise re-derive the batching - and getting it wrong means a
    per-row query, which is the defect class CLAUDE.md names.

    `accounts_by_id` lets a caller that has already loaded its accounts hand them over; when
    it is omitted the channels' own `account` relationship is used, which is a per-row lookup
    unless the accounts are already in the session's identity map.
    """
    if not channels:
        return {}

    account_ids = {ch.account_id for ch in channels}
    completed_counts = dict(
        db.session.query(AccountSyncLog.account_id, func.count(AccountSyncLog.id))
        .filter(AccountSyncLog.account_id.in_(account_ids),
                AccountSyncLog.status.in_(SYNC_LOG_IMPORTED))
        .group_by(AccountSyncLog.account_id)
        .all()
    )
    earliest_by_account = dict(
        db.session.query(AccountSyncLog.account_id, func.min(AccountSyncLog.started_at))
        # A SKIPPED row is an occurrence that never ran, so it is not this account's first
        # sync however early it sits - counting one would move the first-sync era off a
        # date nothing was ever imported on (dev/changelog/928).
        .filter(AccountSyncLog.account_id.in_(account_ids),
                db.or_(AccountSyncLog.status.is_(None),
                       AccountSyncLog.status != SYNC_LOG_SKIPPED))
        .group_by(AccountSyncLog.account_id)
        .all()
    )

    out = {}
    for ch in channels:
        account = (accounts_by_id or {}).get(ch.account_id) if accounts_by_id else ch.account
        if account is None:
            continue
        out[ch.id] = channel_lifecycle_state(
            ch, account, cfg,
            completed_counts.get(ch.account_id, 0),
            earliest_by_account.get(ch.account_id),
        )
    return out


def transfer_keeper_problem(source, keeper, *, member_ids=None, where: str = '',
                            same_stream=None):
    """Why `keeper` may not take `source`'s state in a Remove Duplicate Channels request,
    or None when it may. The one validation behind every dedup surface (the TV Guide's,
    a health check's, a group's), so what makes a keeper valid cannot drift between them:
    the keeper has to exist, be another channel, be inside the surface's own set when it
    has one (`member_ids`), and be the same stream - one stream_url unless the caller
    passes its own `same_stream(source, keeper)` (the group page also accepts one stored
    duplicate cluster, dev/changelog/1175). `where` finishes the first sentence
    (' in this group'). The server re-validates from database ids and never trusts the
    client's pairing, same as the repoint route."""
    if keeper is None or keeper.id == source.id or (
            member_ids is not None and keeper.id not in member_ids):
        return f'No valid channel to keep{where}'
    same = (same_stream(source, keeper) if same_stream is not None
            else keeper.stream_url == source.stream_url)
    if not same:
        return 'Kept channel is no longer the same stream'
    return None


def missing_channel_expr(cfg, joined: bool = False):
    """The 'missing' branch of channel_lifecycle_state() as one SQL predicate on Channel -
    the spelling every query that needs "has the provider stopped listing this" composes
    in (the channel search's `Deleted by provider` value, the bulk-delete query, the
    duplicate fold's feed rung). Kept deliberately parallel to channel_lifecycle_state's
    missing condition - if that condition changes, this must change with it.

    By default an EXISTS, so it drops into a WHERE or an ORDER BY without changing the
    shape of the query around it. De-correlating it into one OR branch per account was
    measured twice as slow (62.9ms vs 32.2ms, 2026-07-30), because the OR chain costs the
    account index; do not "optimize" it back. `joined=True` is for a query that already
    joins Account on Channel.account_id and reads its columns directly.
    """
    missing_days = (cfg or {}).get('sync', {}).get('channel_missing_after_days', 7)
    if missing_days <= 0:
        return db.false()
    cutoff = datetime.utcnow() - timedelta(days=missing_days)
    unseen = db.and_(Channel.last_seen_at.isnot(None), Channel.last_seen_at < cutoff)
    synced_since = db.and_(Account.last_sync_at.isnot(None),
                           Account.last_sync_at > Channel.last_seen_at)
    if joined:
        return db.and_(unseen, synced_since)
    return db.and_(unseen, select(Account.id).where(
        Account.id == Channel.account_id, synced_since).correlate(Channel).exists())


def missing_channels_query(account_id, cfg, channel_ids=None):
    """Channel.query filtered to exactly the 'missing' branch of channel_lifecycle_state()
    above - re-expressed as SQL (joined against Account) so a bulk operation over
    thousands of rows (see the Channels hub bulk-delete action) never has to hydrate every
    channel and call the Python function per row. The 'new' branch isn't needed here since
    it depends on per-account aggregates that don't apply to "missing" at all.

    `channel_ids` scopes to an explicit set of channels (a group/health check's own
    members) instead of - or in addition to - an account. The condition itself is
    missing_channel_expr()'s.
    """
    q = (Channel.query.join(Account, Channel.account_id == Account.id)
         .filter(missing_channel_expr(cfg, joined=True)))
    if account_id:
        q = q.filter(Channel.account_id == account_id)
    if channel_ids is not None:
        q = q.filter(Channel.id.in_(channel_ids))
    return q


def _previous_sync_started_at(account_id: int, previous_last_sync_at) -> datetime | None:
    """started_at of the sync that stamped account.last_sync_at, the lower bound of every
    per-sync diff ("seen by the previous sync" = last_seen_at at or after it). None when
    there is no previous sync, or its log row no longer exists.

    The bound must be that sync's own started_at, NOT previous_last_sync_at: last_sync_at is
    stamped by _mark_success_and_commit's "now", AFTER that sync's upsert stamped last_seen_at
    on every channel it touched, so ">= previous_last_sync_at" matches none of them (measured -
    the naive query always returned 0, dev/changelog/480). The log row is found by exact
    match: its completed_at and the account's last_sync_at are the same `now`, assigned
    together in that run's _mark_success_and_commit closure."""
    if previous_last_sync_at is None:
        return None
    previous_log = AccountSyncLog.query.filter_by(
        account_id=account_id, completed_at=previous_last_sync_at).first()
    return previous_log.started_at if previous_log else None


def last_sync_bounds(account_ids=None) -> dict:
    """{account_id: started_at of the sync that stamped Account.last_sync_at}, the bound a
    channel is "unlisted" against (dev/docs/DESIGN-channel-successors.md section 3). The same
    bound _previous_sync_started_at() reads, for every account in one query. An account that
    has never synced, or whose log row for that sync has been pruned, is left out: its
    channels are "not known", and channel_unlisted() / unlisted_channel_expr() read that as
    listed, so nothing is proposed from a guess.

    Keyed on account id by the GROUP BY. Two log rows cannot honestly share an account's
    completed_at, but MAX() makes the answer one value per account whatever the table holds."""
    q = (db.session.query(Account.id, func.max(AccountSyncLog.started_at))
         .join(AccountSyncLog, db.and_(AccountSyncLog.account_id == Account.id,
                                       AccountSyncLog.completed_at == Account.last_sync_at))
         .filter(Account.last_sync_at.isnot(None)))
    if account_ids is not None:
        ids = list(account_ids)
        if not ids:
            return {}
        q = q.filter(Account.id.in_(ids))
    return {aid: started for aid, started in q.group_by(Account.id).all() if started is not None}


def channel_unlisted(channel: Channel, bounds: dict) -> bool:
    """Whether the account's last imported sync did not list `channel`
    (dev/docs/DESIGN-channel-successors.md section 3). A separate fact from missing, which
    needs channel_missing_after_days to pass: a missing channel is always unlisted, and an
    unlisted one becomes missing a week later. `bounds` is last_sync_bounds(), read once per
    request. Kept parallel to unlisted_channel_expr() below - if one changes, so must the
    other."""
    bound = bounds.get(channel.account_id)
    return bound is not None and channel.last_seen_at is not None and channel.last_seen_at < bound


def unlisted_channel_expr(bounds: dict):
    """channel_unlisted() as one SQL predicate on Channel, over the same precomputed bounds.
    One branch per account that has a known last sync, which is a handful: each seeks the
    last_seen_at index inside its account. A NULL last_seen_at compares as unknown in SQL and
    as not unlisted in Python, so the two agree on it."""
    if not bounds:
        return db.false()
    return db.or_(*[db.and_(Channel.account_id == aid, Channel.last_seen_at < bound)
                    for aid, bound in sorted(bounds.items())])


def _category_tallies(account_id: int, seen_since: datetime) -> dict[str, int]:
    """{category_name: channel count} over the account's channels last seen at or after
    `seen_since`. Keys are unique by the GROUP BY. A blank category is "no category", not a
    category of its own, so it is left out."""
    return dict(
        db.session.query(Channel.category_name, func.count(Channel.id))
        .filter(Channel.account_id == account_id,
                Channel.last_seen_at >= seen_since,
                Channel.category_name.isnot(None),
                Channel.category_name != '')
        .group_by(Channel.category_name).all())


def _category_diff_json(before: dict[str, int], after: dict[str, int]) -> tuple[str, str]:
    """The categories new and gone between two _category_tallies() readings, as the JSON the
    AccountSyncLog.categories_added/_removed columns hold (dev/changelog/1211). A new
    category carries its channel count now; a gone one, the count it had the sync before.
    Largest first, so a page that shows only the first few shows the ones that matter."""
    def encode(tallies, names):
        rows = sorted(((n, tallies[n]) for n in names), key=lambda r: (-r[1], r[0]))
        return json.dumps([{'name': n, 'channels': c} for n, c in rows])
    return (encode(after, after.keys() - before.keys()),
            encode(before, before.keys() - after.keys()))


def _raise_channel_lifecycle_alerts(account: Account, cfg: dict, sync_time: datetime,
                                    previous_last_sync_at, channel_count_baseline: int,
                                    new_channel_ids: list) -> None:
    """Feed-shrink (WARN, standing) + missing/new digest alerts (INFO, per-transition) -
    DESIGN-sync-resilience.md §5. Called after _mark_success_and_commit, so
    account.channel_count already reflects THIS sync; sync_time, channel_count_baseline,
    and previous_last_sync_at must all be captured by the CALLER before that commit (same
    before/after-the-overwrite pattern as the EPG collapse guard's baseline read).

    sync_time MUST be captured before _upsert_channels ran, not a fresh datetime.utcnow()
    taken here - every channel's last_seen_at is "in the past" relative to a timestamp
    taken after the sync already stamped it, so comparing against a freshly-captured
    "now" here would misclassify every touched channel as unseen too.

    Never deletes or disables a channel - display/alert only, per §5.
    """
    sync_cfg = cfg.get('sync', {})
    now = sync_time

    # Channels _upsert_channels did NOT just stamp this sync (it always stamps
    # last_seen_at to a moment at or after sync_time).
    not_seen = db.session.query(Channel.name, Channel.last_seen_at).filter_by(
        account_id=account.id).filter(Channel.last_seen_at < now).all()

    shrink_pct = sync_cfg.get('feed_shrink_percent', 50)
    shrunk = (shrink_pct > 0 and channel_count_baseline > 0
             and len(not_seen) >= channel_count_baseline * shrink_pct / 100)
    _raise_or_resolve_standing_alert(
        'SYNC_FEED_SHRUNK',
        source=f'account:{account.id}:feed-shrunk',
        active=shrunk,
        title=f'{account.name}: provider feed shrunk',
        body=(
            f'{len(not_seen)} of {channel_count_baseline} channels were absent from this '
            f'sync ({shrink_pct}% threshold) - channels are never deleted or disabled, but '
            'this may indicate a provider outage.' if shrunk else ''
        ),
    )

    # Neither the newly-missing nor the newly-new set is announced. Both are derived
    # display state (channel_lifecycle_state), so each channel carries its own new/missing
    # badge wherever it is listed, the account page links straight to the filtered lists,
    # and channel search filters on them - which answers "what changed" far better than a
    # once-a-day digest naming five of them could (dev/changelog/928).


#: The channel columns ch_fts actually indexes (app/search_index.py::SEARCH_INDEX_DDL). A
#: change to one of these is the only thing that can leave the channels search index matching
#: text the row no longer has, so they are tracked apart from the rest of the field set below:
#: they alone stamp search_text_updated_at, the index's staleness watermark. Keep in step with
#: the ch_fts column list; adding a column there without adding it here means renames of that
#: column are silently missing from search until something else happens to stale the index.
_SEARCH_TEXT_COLUMNS = frozenset({'name', 'stream_url', 'epg_channel_id', 'category_name'})


def _provider_position(stream: dict, index: int) -> int:
    """Where the provider lists a stream: an Xtream catalog's own `num` when it sends a usable
    one, else its place in the list as fetched (a playlist's line order), counted from 1."""
    num = stream.get('num')
    if isinstance(num, bool):
        num = None
    try:
        num = int(num)
    except (TypeError, ValueError):
        num = None
    return num if num is not None and num > 0 else index + 1


def _another_channel_now(ch, stream: dict, provider_sid: str | None) -> bool:
    """Whether an M3U account's playlist gave this row's number to a different channel. Only
    one whose numbers are its own (CUID) can: the file is an editor's, and another editor's file
    at the same address starts numbering from the same place. Both the stream id in the URL
    and the name have to differ. A new URL under the same name is the editor pointing its
    channel somewhere else, and a new name on the same stream is a rename, or an event
    channel's next event. A URL with no stream id in it says nothing either way, so its row
    is kept (dev/changelog/2381)."""
    if stream.get('_id_source') != 'cuid' or not provider_sid or not ch.provider_stream_id:
        return False
    name = stream.get('name') or ''
    return (ch.provider_stream_id != provider_sid and bool(name)
            and ' '.join(name.split()).casefold() != ' '.join((ch.name or '').split()).casefold())


def _upsert_channels(account: Account, streams: list, cfg: dict | None = None,
                     stream_origin: str | None = None,
                     stop_event: threading.Event | None = None) -> tuple[int, int, int, list, list]:
    """Insert or update Channel rows from a list of stream dicts.

    Returns (synced_count, skipped_malformed_count, skipped_duplicate_count, drifted,
    new_channel_ids).

    skipped_duplicate_count is stream_ids repeated within this one playlist/catalog - a
    collision that can be innocuous (the URL-derived id takes the last numeric path segment,
    so /u/p/123.ts and /u/p/123.m3u8 variants collide) or a genuine loss (the synthesized
    hash id is only 32 bits, which across a large playlist has a real chance of colliding two
    unrelated URLs). Either way the second occurrence is dropped, so this is logged and
    alerted rather than silently discarded (dev/docs/BUGS.md 2026-08-30).

    `stop_event` makes this loop cancellable. On the largest real account it is minutes of
    work, and before it was polled here a cancel issued during it was silently ignored until
    the phase ended (dev/changelog/720). Stopping mid-loop loses nothing: every write this
    function makes is pending in one transaction that the caller commits only on return, so
    an abort leaves the rollback in _mark_sync_cancelled with nothing of consequence to undo.
    drifted is a list of (channel_id, old_raw_url, new_raw_url) for existing channels
    whose provider URL changed in this sync - provider stream-URL drift
    (DESIGN-url-drift.md 3/3). It is a list rather than a bare count on purpose: the
    per-channel CHANNEL_URL_CHANGED event (URL drift 4/3, still in the backlog) needs the
    same rows and must not walk this loop a second time to get them.
    new_channel_ids is the ids of channels created (not updated) this sync - feeds the
    SYNC_CHANNELS_NEW digest alert (DESIGN-sync-resilience.md §5); populated after flush
    since a new row has no id until then.

    One `sync_time`, captured once here (not per row), stamps every touched channel's
    last_seen_at (existing and newly-created alike) and, for new channels only,
    first_seen_at - the raw data behind the channel-lifecycle tracking in §5.

    A matched channel is UPDATEd only when a provider field actually moved. The unchanged
    majority - normally the entire account, since a provider feed rarely differs between
    two syncs four hours apart - gets its last_seen_at advanced by a chunked bulk UPDATE
    instead, and its updated_at left alone. See _stamp_last_seen for why that matters and
    why the statement is shaped the way it is (dev/changelog/673).

    Of those changed rows, only the ones where a column the channels search index actually
    contains moved (_SEARCH_TEXT_COLUMNS) also stamp search_text_updated_at, which is that
    index's staleness watermark - so a sync that only shuffled logos costs no rebuild
    (dev/changelog/674).
    """
    # Columns only, and only the ones compared or carried below: hydrating full ORM
    # objects here costs 57k instances plus the LEFT JOIN that Channel.default_profile's
    # lazy='joined' drags in, for a lookup dict that never reads a profile and never
    # mutates an object. Measured on this account: 2.40s -> 0.54s (dev/changelog/673).
    existing = {
        row.stream_id: row
        for row in db.session.query(
            Channel.id, Channel.stream_id, Channel.name, Channel.logo_url,
            Channel.category_name, Channel.category_id, Channel.stream_url,
            Channel.raw_stream_url, Channel.url_normalizable, Channel.provider_stream_id,
            Channel.epg_channel_id, Channel.provider_position, Channel.updated_at,
            Channel.catchup, Channel.catchup_days,
        ).filter(Channel.account_id == account.id).all()
    }

    # Resolved once, never per row: resolve_normalization_mode() falls through to
    # load_config() whenever the account defers to the global default, which is the
    # default state of every account, and this loop runs once per channel - tens of
    # thousands of times on a real provider (CLAUDE.md "no hidden I/O in per-row loops").
    norm_mode = resolve_normalization_mode(account, cfg)
    # The account's host list, once per sync. The provider keeps sending URLs on whatever
    # host its playlist names - often the one that just died - so the active host has to be
    # re-applied on every sync or the next sync undoes a roll (app/account_links.py). An
    # account with no list gets (frozenset(), None) and render_host() hands every URL back
    # unchanged.
    listed_hosts, active_host = host_list(account.id)

    sync_time = datetime.utcnow()
    synced = 0
    skipped_malformed = 0
    skipped_duplicate = 0
    # Bounded regardless of how many duplicates a bad feed produces - the log line and the
    # alert body both want a few real stream_ids, not a multi-thousand-entry dump.
    duplicate_sample: list = []
    _DUPLICATE_SAMPLE_CAP = 5
    drifted: list[tuple] = []
    new_channels: list = []
    # Rows whose playlist number names another channel now (_another_channel_now()).
    displaced: list = []
    # An Xtream panel's CUID is the provider's own stream id, never a number an editor gave.
    own_numbers = account.account_type == 'm3u'
    # Matched existing rows, split by whether the provider actually changed anything.
    changed: list[dict] = []      # -> one UPDATE each, updated_at moves
    unchanged_ids: list[int] = []  # -> bulk last_seen_at stamp, updated_at untouched
    # Rows whose only change is where the provider lists them: one channel added near the top
    # moves every one after it, and that is no change to the channel, so neither updated_at nor
    # the search index's watermark moves for it (DESIGN-output-feed.md 16.10, dev/changelog/1866).
    repositioned: list[dict] = []
    seen_ids: set[int] = set()  # guard against duplicate stream_ids within one M3U
    total_streams = len(streams)
    for i, stream in enumerate(streams):
        # Throttled and unconditional (ahead of every `continue` below), not per-row: an
        # in-memory dict write under a lock is cheap, but no reason to pay it 80,000 times
        # on the largest real account, and a run of skipped rows must not silently widen
        # the gap between checkpoints.
        if i % 250 == 0 or i == total_streams - 1:
            _set_sync_progress(account.id, 'channels', i + 1, total_streams)
            # Polled on the checkpoint that already exists rather than per row - the cancel
            # lands within 250 rows either way, and this loop runs 80,000 times on the
            # largest real account.
            _raise_if_cancelled(stop_event, _CANCEL_LEFT_NOTHING)

        sid = stream.get('stream_id')
        if not sid:
            continue
        # Some providers list placeholder/template catalog entries (e.g. per-team "NFL
        # Sunday Ticket" or per-state "Local Affiliates" rows) whose URL line is the literal
        # string "http" - not a parsing defect on our side, confirmed against the raw feed.
        # They are not usable channels, so they are skipped rather than imported as dead
        # rows. Checked ahead of the duplicate test, because such a line carries no id of
        # its own: in a playlist without CUID every one hashes to the same id, and eight
        # placeholder rows were counted as one malformed URL and seven duplicate stream ids
        # (dev/docs/BUGS.md 2026-10-17).
        raw_url = stream.get('_stream_url')
        if raw_url and '://' not in raw_url:
            skipped_malformed += 1
            continue
        if sid in seen_ids:
            skipped_duplicate += 1
            if len(duplicate_sample) < _DUPLICATE_SAMPLE_CAP:
                duplicate_sample.append(sid)
            continue
        seen_ids.add(sid)

        # M3U-sourced entries carry _stream_url; Xtream catalog entries have none, so the
        # URL is built from this account's own settings in the form the user selected.
        # It is deliberately NOT hardcoded: the shape a provider accepts varies, and the
        # form this used to hardcode (/live/<user>/<pass>/<id>.ts) is the one most often
        # blocked by Cloudflare (DESIGN-live-vod.md §4.3).
        if not raw_url:
            raw_url = construct_stream_url(account, sid, norm_mode, stream_origin)
        if '://' not in raw_url:
            # Built on a base URL with no scheme, so no more usable than a placeholder row.
            skipped_malformed += 1
            continue
        stream_url = render_host(normalize_url_with_mode(raw_url, norm_mode),
                                 listed_hosts, active_host)
        # Stamped here, next to the URL it describes, so the stored flag can never disagree
        # with the raw_stream_url in the same row. Deliberately a property of the URL alone
        # and not of the account's mode: a channel whose account defers normalization is
        # still "has a triplet" or "has none", and the mode is applied by whoever reads it.
        # The provider's stream id comes out of the same parse, so the two can never
        # disagree (url_is_normalizable() is exactly "the parse found a triplet").
        provider_sid = url_provider_stream_id(raw_url)
        normalizable = provider_sid is not None
        epg_id = stream.get('epg_channel_id') or ''
        cat_id = str(stream.get('category_id', ''))
        cat_name = stream.get('category_name') or ''
        position = _provider_position(stream, i)
        # No fallback to the stored value: like epg_channel_id, a feed that stops saying it
        # clears it, since the column is what the last sync said (app/catchup.py).
        catchup, catchup_days = catchup_of_stream(stream)

        ch = existing.get(sid)
        if ch is not None and own_numbers and _another_channel_now(ch, stream, provider_sid):
            displaced.append((ch, stream['name']))
            ch = None
        if ch is not None:
            # Captured before the comparison below - this is the only moment both the old
            # and new provider URL exist.
            if ch.raw_stream_url and ch.raw_stream_url != raw_url:
                drifted.append((ch.id, ch.raw_stream_url, raw_url))
            # Resolve the effective new value first, THEN compare - the four fallbacks
            # below are load-bearing and carried over unchanged from when these were
            # direct assignments. name/logo_url/category_name/category_id keep the stored
            # value when the provider omits or empties them, so "the provider said
            # nothing" must not read as a change. The other five have no fallback and
            # never did: an omitted epg_channel_id genuinely clears the stored one, and
            # the four URL columns are recomputed from this sync's own feed every time.
            fields = {
                'name': stream.get('name', ch.name),
                'logo_url': stream.get('stream_icon') or ch.logo_url,
                'category_name': cat_name or ch.category_name,
                'category_id': cat_id or ch.category_id,
                'stream_url': stream_url,
                'raw_stream_url': raw_url,
                'url_normalizable': normalizable,
                'provider_stream_id': provider_sid,
                'epg_channel_id': epg_id,
                'catchup': catchup,
                'catchup_days': catchup_days,
            }
            moved = [col for col, val in fields.items() if getattr(ch, col) != val]
            if ch.provider_position != position:
                if moved:
                    fields['provider_position'] = position
                else:
                    # updated_at named with its own value, or the column's onupdate moves it
                    # (the same suppression _stamp_last_seen() relies on).
                    repositioned.append({'id': ch.id, 'provider_position': position,
                                         'updated_at': ch.updated_at})
            if moved:
                # updated_at is stamped explicitly rather than left to the column's
                # onupdate, so it is one value for the whole sync instead of a fresh
                # utcnow() per row - "when did this sync change this channel", not a
                # 57k-way tiebreak.
                row = {'id': ch.id, 'updated_at': sync_time,
                       'last_seen_at': sync_time, **fields}
                if not _SEARCH_TEXT_COLUMNS.isdisjoint(moved):
                    # Only a column ch_fts contains stales the channels search index. A
                    # provider that moved a logo or a category id changed this row, but
                    # changed nothing the index matches on, and must not cost a rebuild.
                    row['search_text_updated_at'] = sync_time
                changed.append(row)
            else:
                unchanged_ids.append(ch.id)
        else:
            ch = Channel(
                account_id=account.id,
                stream_id=sid,
                name=stream.get('name', f'Stream {sid}'),
                logo_url=stream.get('stream_icon'),
                category_name=cat_name,
                category_id=cat_id,
                stream_url=stream_url,
                raw_stream_url=raw_url,
                url_normalizable=normalizable,
                provider_stream_id=provider_sid,
                epg_channel_id=epg_id,
                provider_position=position,
                catchup=catchup,
                catchup_days=catchup_days,
                in_guide=False,
                guide_sort_order=0,
                first_seen_at=sync_time,
                last_seen_at=sync_time,
                # MAX(id) already moves the watermark for an insert, so this is belt and
                # braces - but a row whose indexed text has never been stamped is exactly
                # the shape the stamp is supposed to rule out, so stamp it.
                search_text_updated_at=sync_time,
            )
            new_channels.append(ch)
        synced += 1

    if skipped_duplicate:
        log.info(
            'Account %d sync: skipped %d channel(s) with a stream_id already seen this '
            'sync (sample: %s)', account.id, skipped_duplicate,
            ', '.join(str(s) for s in duplicate_sample))

    if displaced:
        # The old row keeps its URL, its merged channels and its history, and gives up the
        # number: minus its own id, which no playlist can list. It is not in this feed, so it
        # reads as missing, and the fold joins it to the stream's new row when the file lists
        # the stream under another number. Before the inserts, which take the numbers.
        db.session.bulk_update_mappings(Channel, [
            {'id': ch.id, 'stream_id': -ch.id, 'updated_at': sync_time} for ch, _name in displaced])
        log.warning('Account %d (%s) sync: the playlist gave the number of %d channel(s) to a '
                    'different channel, so each is a new channel and the old one is no longer '
                    'listed (%s)', account.id, account.name, len(displaced),
                    ', '.join(f'"{ch.name}" to "{name}"' for ch, name in displaced[:5]))
    db.session.add_all(new_channels)
    if changed:
        db.session.bulk_update_mappings(Channel, changed)
    if repositioned:
        db.session.bulk_update_mappings(Channel, repositioned)
    _stamp_last_seen(unchanged_ids, sync_time)
    db.session.flush()
    # The host list was read once before the loop, and a roll can commit while the loop
    # runs: every row written after it would then carry the host that just died, and this
    # sync's success would dismiss the roll's alert. Read it again now, in the same
    # transaction as the rows, and move them onto the host that is active NOW
    # (dev/changelog/1243). Costs one small query per sync; the rewrite runs only when the
    # active host moved.
    listed_now, active_now = host_list(account.id)
    if active_now and active_now != active_host:
        moved = rerender_stream_urls(account.id, listed_now, active_now, sync_time)
        log.warning('Account %d (%s): the active host moved from %s to %s during the sync; '
                    '%d stream URLs re-rendered onto %s', account.id, account.name,
                    active_host or 'none', active_now, moved, active_now)
    return synced, skipped_malformed, skipped_duplicate, drifted, [ch.id for ch in new_channels]


# One UPDATE per this many ids. Well inside SQLite's bind-parameter ceiling, and measured
# flat across plausible sizes - 64 statements for the largest real account cost 0.60s
# against a 0.48s floor for a single unconditional whole-account UPDATE, so there is no
# reason to carry a second "the feed covered everything" code path for the last 0.12s.
_LAST_SEEN_CHUNK = 900


def _stamp_last_seen(channel_ids: list[int], sync_time: datetime) -> None:
    """Advance last_seen_at on channels this sync matched but did not change.

    Two details here are measured on this machine, not assumed, and both are silent
    corruption if reversed (dev/changelog/673):

    `updated_at=Channel.updated_at` is a deliberate self-assignment. A Core UPDATE fires
    the column's own `onupdate=datetime.utcnow`, which would move updated_at on every row
    and put back the exact lie this function exists to remove - naming the column in the
    SET clause is what suppresses that default. It is not redundant; deleting it is the
    bug.

    This is a Core UPDATE rather than raw text() SQL because text() bypasses SQLAlchemy's
    DateTime type and stores whatever the driver's adapter produces, which drops
    microseconds ('22:55:35' for '22:55:35.650439'). last_seen_at is compared with `<`
    against the sync's own timestamp in _raise_channel_lifecycle_alerts, so a truncated
    stamp can sort BELOW the sync that just wrote it and report every channel in the
    account as absent from its own feed - a spurious SYNC_FEED_SHRUNK alert.

    synchronize_session=False is safe because the rows are addressed by id and nothing
    reads them back from this session: _upsert_channels holds plain column tuples, not
    ORM instances, and both callers commit immediately (which expires the identity map
    anyway).
    """
    for batch in chunked(channel_ids, _LAST_SEEN_CHUNK):
        db.session.execute(
            update(Channel)
            .where(Channel.id.in_(batch))
            .values(last_seen_at=sync_time, updated_at=Channel.updated_at),
            execution_options={'synchronize_session': False},
        )


def duplicate_groups_within(channels) -> list[list]:
    """Group an already-fetched list of Channel objects by the stream they are: one URL, or
    one provider stream on several accounts (duplicate_streams.stream_sets(), the rule the
    group page's duplicate sets use; dev/docs/DESIGN-provider-streams.md section 10). Returns
    only groups with 2+ members, each sorted by id ascending (oldest first). No query."""
    return [sorted(group, key=lambda c: c.id)
            for group in duplicate_streams.stream_sets(channels)]


def duplicates_within(channels) -> dict[int, str]:
    """For any channel in this list that is the same stream as another channel in the
    same list, map its id to a tooltip string naming the other(s). Channels with no
    in-list duplicate are omitted."""
    titles: dict[int, str] = {}
    for group in duplicate_groups_within(channels):
        for ch in group:
            others = [c for c in group if c.id != ch.id]
            names = ', '.join(f'{c.name} ({c.account.name})' for c in others)
            titles[ch.id] = f'Duplicate of: {names}'
    return titles


def _cancel_kept_source(source_name: str) -> str:
    return (f'the channel list was updated; the import of EPG source "{source_name}" stopped '
            'before it changed anything, so its previous listings were kept.')


def _source_fetch_url(source: EpgSource) -> str:
    if source.kind == EPG_SOURCE_PROVIDER:
        return provider_xmltv_url(source.owner)
    if source.kind == EPG_SOURCE_URL:
        return source.url or ''
    raise ValueError(f'EPG source {source.id} has unknown kind {source.kind!r}')


def refresh_source(source: EpgSource, timeout: int, epg_days: int, cfg: dict | None = None,
                   force_epg_resync: bool = False,
                   stop_event: threading.Event | None = None,
                   track_progress: bool = True,
                   notes: list | None = None) -> tuple[int, str | None]:
    """Refresh one source, one at a time per source, with `refresh_started_at` set for as
    long as it runs so the restart guard can see it. A source already being refreshed by
    another path is skipped, not queued behind it: that refresh is fetching the same file.
    See _refresh_source for the return value and import_source for `notes`."""
    source_id = source.id
    lock = _get_source_lock(source_id)
    if not lock.acquire(blocking=False):
        # A reason, not (0, None): inside a sync that pair reads as a healthy import of
        # nothing, so the sync log said this source contributed 0 entries and the toast
        # had already said "Refreshing X now" for a refresh that never ran
        # (dev/changelog/1298). The prefix maps to no alert - someone IS refreshing it.
        log.warning('EPG source %d (%s) is already being refreshed - skipped', source_id,
                    source.name)
        return 0, (f'{REFRESH_SKIPPED} another refresh of it was already running, so this '
                   'one did nothing; its listings are whatever that refresh imports.')
    try:
        _set_refreshing(source_id, True)
        try:
            # Asked again once the refresh is on record: a delete notes itself and then looks for
            # one, so one of the two always sees the other.
            if account_being_deleted(source.owner_account_id):
                return 0, f'{REFRESH_SKIPPED} its account is being deleted.'
            return _refresh_source(source, timeout, epg_days, cfg, force_epg_resync,
                                   stop_event, track_progress, notes)
        finally:
            _set_refreshing(source_id, False)
    finally:
        lock.release()


def _set_refreshing(source_id: int, on: bool) -> None:
    @retry_on_locked()
    def _stamp_and_commit():
        src = db.session.get(EpgSource, source_id)
        if src is not None:
            src.refresh_started_at = datetime.utcnow() if on else None
            if not on:
                src.cut_off_in_row = 0
            db.session.commit()

    _stamp_and_commit()


#: Every standing alert a source can hold, by the key suffix it is raised under.
_SOURCE_ALERTS = (('EPG_SOURCE_FETCH_FAILED', 'fetch'), ('EPG_SOURCE_COLLAPSE_REFUSED', 'collapse'),
                  ('EPG_SOURCE_IMPORT_TRUNCATED', 'truncated'), ('EPG_SOURCE_STALE', 'stale'),
                  ('EPG_SOURCE_EXPIRING', 'expiring'), ('EPG_SOURCE_EXPIRED', 'expired'))


def account_being_deleted(account_id: int | None) -> bool:
    """Whether the account has a delete begun and not finished; False for None (nobody's).
    The delete stops the sync and refuses over a refreshing source once, then takes the
    channels for minutes (routes/accounts.py), so whatever writes for an account by itself,
    its sync, its EPG sources' refreshes and its lineups', asks this before it starts."""
    if account_id is None:
        return False
    from .migrations import obligation_pending
    return obligation_pending(f'{DELETE_OBLIGATION}{account_id}')


def start_source_refresh(app, source_id: int, force: bool = False) -> tuple[bool, str]:
    """Refresh one source now, in the background, outside any account sync - Refresh now,
    and the refresh a new or re-pointed source gets at once (its directory is empty until
    then, so it covers nothing). Returns (started, message for the user).

    Admission is asked here, in the request, so a refusal can be answered: it takes the
    sync ticket (DESIGN-epg-sources.md §8.1), so it never overlaps an account sync or
    another source's refresh. A refusal queues a retry rather than dropping the refresh,
    and the message names what it is waiting behind.

    `force` is Force EPG resync for this one source: the collapse guard is bypassed and the
    file imported however much smaller it is. A forced refresh is never deferred - the
    queued retry is an ordinary refresh, and a person who asked to force one would get a
    refused import back from it - so a refusal says to try again (dev/changelog/1822).
    """
    source = db.session.get(EpgSource, source_id)
    if source is None:
        return False, 'That EPG source no longer exists.'
    name = source.name
    if account_being_deleted(source.owner_account_id):
        return False, f'"{name}" was not refreshed. Its account is being deleted.'
    ticket = admission.try_start(admission.KIND_SYNC, f'EPG source {name}')
    if not ticket.granted and force:
        return False, (f'{ticket.reason[0].upper()}{ticket.reason[1:]}, so the forced refresh '
                       f'of "{name}" did not start. Try again once that has finished.')
    if not ticket.granted:
        from .scheduler import defer_source_refresh
        when = defer_source_refresh(source_id, ticket.reason)
        later = (f'It will start at {format_local(when)}.' if when
                 else 'Use Refresh now again once that has finished.')
        return False, f'{ticket.reason[0].upper()}{ticket.reason[1:]}, so the refresh of "{name}" waits. {later}'
    threading.Thread(target=refresh_source_standalone, args=(app, source_id),
                     kwargs={'ticket': ticket, 'force_epg_resync': force}, daemon=True,
                     name=f'epg-source-refresh-{source_id}').start()
    if force:
        return True, (f'Refreshing "{name}" now, keeping what it sends however much smaller '
                      'it is.')
    return True, f'Refreshing "{name}" now.'


def refresh_source_standalone(app, source_id: int, ticket=None, force_epg_resync: bool = False):
    """One source's refresh on its own - its interval job, Refresh now, or a deferred
    retry. Returns the admission Refusal when it could not start (the caller decides where
    that goes), else None. A `ticket` already granted is used and released here."""
    if ticket is None:
        with app.app_context():
            source = db.session.get(EpgSource, source_id)
            if source is None:
                return None
            label = f'EPG source {source.name}'
        ticket = admission.try_start(admission.KIND_SYNC, label)
        if not ticket.granted:
            return ticket
    try:
        with app.app_context():
            source = db.session.get(EpgSource, source_id)
            if source is None:
                return None
            if account_being_deleted(source.owner_account_id):
                log.info('Refresh of EPG source %d skipped: its account is being deleted', source_id)
                return None
            cfg = load_config()
            sync_cfg = cfg.get('sync', {})
            try:
                refresh_source(source, sync_cfg.get('request_timeout_seconds', 30),
                               sync_cfg.get('epg_days_ahead', 3), cfg,
                               force_epg_resync=force_epg_resync, track_progress=False)
            finally:
                update_source_stale_alert(source_id)
    finally:
        admission.release(ticket)
    return None


def update_source_stale_alert(source_id: int) -> None:
    """Raise or clear EPG_SOURCE_STALE: a source on its own interval with no good refresh in
    OVERDUE_INTERVAL_MULTIPLE intervals. Called at each end of the condition - after every
    refresh attempt, when a refresh is deferred, and when the source is edited - so nothing
    has to poll, the same rule update_overdue_alert follows. A never-refreshed source is
    measured from when it was added: one that has never worked is the stalest of all."""
    source = db.session.get(EpgSource, source_id)
    if source is None:
        return
    since = source.last_success_at or source.created_at
    interval = source.refresh_interval_hours
    active = bool(source.enabled and interval and since
                  and datetime.utcnow() - since >= timedelta(hours=interval * OVERDUE_INTERVAL_MULTIPLE))
    body = ''
    if active:
        last = (f'its last good refresh was {format_local(source.last_success_at)}'
                if source.last_success_at else 'it has not had a good refresh since it was added')
        body = (f'EPG source "{source.name}" refreshes every {interval}h, but {last} - more '
                f'than {interval * OVERDUE_INTERVAL_MULTIPLE}h ago. Its listings are still the '
                'ones from its last good refresh. The source\'s row on its account page (for a '
                'provider\'s source, on the Accounts page) says why the refreshes since have '
                'not worked.')
    _raise_or_resolve_standing_alert(
        'EPG_SOURCE_STALE', source=f'epg-source:{source_id}:stale', active=active,
        title=f'EPG source "{source.name}" is stale', body=body)


def update_source_expiry_alerts(source_id: int, today: date | None = None, *, tz=None,
                                h24: bool | None = None) -> None:
    """Raise or clear EPG_SOURCE_EXPIRING and EPG_SOURCE_EXPIRED for one source against its
    expiration date (epg_sources.expiry_state()). At most one of the two stands; a source
    turned off holds neither, since turning it off is the answer to the date. Called after
    a save and by the hourly check_source_expiries(); a deleted source's are cleared by
    resolve_source_alerts(). `today`, `tz` and `h24` are read once by a caller doing many."""
    source = db.session.get(EpgSource, source_id)
    if source is None:
        return
    if tz is None:
        tz, h24 = get_display_tz(), is_24h()
    if today is None:
        today = to_local(datetime.utcnow(), tz).date()
    state = expiry_state(source.expires_on, today) if source.enabled else None
    name, key = source.name, f'epg-source:{source_id}'
    source_row_date = source.expires_on.isoformat() if source.expires_on else ''
    when = full_date_label(source.expires_on) if source.expires_on else ''
    owner = owner_label(source)
    where = f'"{name}" ({owner})' if owner else f'"{name}"'
    soon_body = expired_body = ''
    if state == EXPIRY_SOON:
        soon_body = (f'EPG source {where} expires on {when}, the date you gave it. Once it is '
                     "renewed, move the date on in the source's Edit dialog. This alert "
                     'clears itself then, or if the source is turned off or deleted.')
    elif state == EXPIRY_PASSED:
        last = (f'Its last good refresh was {format_local(source.last_success_at, tz=tz, h24=h24)}.'
                if source.last_success_at else 'It has not had a good refresh yet.')
        expired_body = (f'EPG source {where} expired on {when}, the date you gave it. It is '
                        'still in use: ChannelBin goes on refreshing it and keeps the listings '
                        f'it already has, and a refresh may now fail. {last} Once it is renewed, '
                        "move the date on in the source's Edit dialog; to stop using it, turn it "
                        'off or delete it. This alert clears itself when you do.')
    # Keyed on the date, so a person's Dismiss holds for it and a moved date asks again
    # (dev/docs/BUGS.md 2026-12-23 09:34, dev/changelog/2242).
    from .alerts import settle_dated_alert
    want, source, title, body = None, None, '', ''
    if state == EXPIRY_SOON:
        want, title, body = 'EPG_SOURCE_EXPIRING', f'EPG source "{name}" expires {when}', soon_body
        source = f'{key}:expiring:{source_row_date}'
    elif state == EXPIRY_PASSED:
        want, title, body = 'EPG_SOURCE_EXPIRED', f'EPG source "{name}" expired {when}', expired_body
        source = f'{key}:expired:{source_row_date}'
    settle_dated_alert(('EPG_SOURCE_EXPIRING', 'EPG_SOURCE_EXPIRED'), f'{key}:', want, source,
                       title, body)


#: The two alerts a source's expiration date raises; their source key ends in the date.
_SOURCE_EXPIRY_ALERTS = ('EPG_SOURCE_EXPIRING', 'EPG_SOURCE_EXPIRED')


def check_source_expiries() -> int:
    """The hourly pass over every source with an expiration date, and every one still
    holding an expiry alert (a date taken off by something other than a save). Returns how
    many sources it looked at. A handful of rows and no bulk work, so it takes no admission
    ticket."""
    held = {int(src.split(':')[1]) for (src,) in db.session.query(Alert.source).filter(
        Alert.alert_type.in_(_SOURCE_EXPIRY_ALERTS),
        Alert.dismissed_at.is_(None), Alert.source.like('epg-source:%'))}
    dated = {sid for (sid,) in db.session.query(EpgSource.id).filter(
        EpgSource.expires_on.isnot(None))}
    existing = dated | {sid for (sid,) in db.session.query(EpgSource.id).filter(
        EpgSource.id.in_(list(held) or [-1]))}
    tz, h24 = get_display_tz(), is_24h()
    today = to_local(datetime.utcnow(), tz).date()
    ids = sorted(dated | held)
    for sid in ids:
        if sid in existing:
            update_source_expiry_alerts(sid, today, tz=tz, h24=h24)
        else:
            resolve_source_alerts(sid)
    return len(ids)


def resolve_source_alerts(source_id: int) -> None:
    """Clear every standing alert a deleted source held - nothing will ever refresh it to
    clear them itself."""
    for alert_type, suffix in _SOURCE_ALERTS:
        _raise_or_resolve_standing_alert(alert_type, source=f'epg-source:{source_id}:{suffix}',
                                         active=False)
    from .alerts import settle_dated_alert
    settle_dated_alert(('EPG_SOURCE_EXPIRING', 'EPG_SOURCE_EXPIRED'),
                       f'epg-source:{source_id}:', None, None)


def report_source_removed(source_id: int, source_name: str, cause: str, readers,
                          guided: dict[int, int], outcome: dict[int, int | None]) -> None:
    """Raise EPG_SOURCE_REMOVED for a deleted source that other accounts read (§9.5):
    which accounts, how many of their channels took their guide from it, and what became
    of them. `guided` is {channel_id: source_id} collected before the delete
    (foreign_guided_channels); `outcome` is reresolve_channels()' {channel_id: new winner}.
    Nothing to say when no other account read it."""
    readers = [r for r in readers if r.source_id == source_id]
    if not readers:
        return
    mine = [cid for cid, sid in guided.items() if sid == source_id]
    lost = [cid for cid in mine if not outcome.get(cid)]
    who = ', '.join(f'"{r.account_name}" ({r.guided:,} channel(s) took their guide from it)'
                    for r in readers)
    body = f'EPG source "{source_name}" was deleted {cause}. Accounts reading it: {who}.'
    if mine:
        body += f' {len(mine) - len(lost):,} of those channel(s) now take their guide from another source'
        if lost:
            body += (f'; {len(lost):,} have no guide from any source now: '
                     f'{_named_sample(lead_row_ids(lost).values(), len(lost))}')
        body += '.'
    from .alerts import create_alert
    create_alert('EPG_SOURCE_REMOVED', f'EPG source "{source_name}" was removed', body,
                 source=f'epg-source:{source_id}:removed')


def _refresh_source(source: EpgSource, timeout: int, epg_days: int, cfg: dict | None,
                    force_epg_resync: bool, stop_event: threading.Event | None,
                    track_progress: bool, notes: list | None = None) -> tuple[int, str | None]:
    """Fetch one EPG source's XMLTV and import it (DESIGN-epg-sources.md §8).

    Returns (entries_imported, degradation_reason). `degradation_reason` is None on a
    healthy refresh; a fetch exception is a value the caller must handle, finishing the sync
    PARTIAL instead of plain SUCCESS with a silently-stale guide (DESIGN-sync-resilience.md
    §2). 'import refused:' means the collapse guard (§4) refused the import -
    force_epg_resync bypasses that guard for this one call - and 'import truncated:' means
    the payload stopped parsing partway and what came before the break was imported. Every prefix this returns
    must have an entry in EPG_DEGRADATION_ALERT_TYPES. The source's own alerts and status
    are written before this returns.
    """
    source_id, source_name = source.id, source.name
    url = _source_fetch_url(source)
    log.info('Fetching XMLTV for EPG source %d (%s) from %s', source_id, source_name,
             mask_url_path(url))
    reason = None
    try:
        resp = requests.get(url, timeout=timeout, stream=True, headers=_request_headers(cfg))
        resp.raise_for_status()
        xml_bytes = resp.content
    except Exception as exc:
        # Masked: this reason is persisted into AccountSyncLog.error_message and rendered
        # in the UI, and requests exceptions stringify with the full URL that was fetched.
        # Account-owned, so the whole path goes, not just the heuristic shapes.
        reason = f'fetch failed: {_download_failure_words(exc, [url])}'
        raw = mask_account_urls_in_text(str(exc), url)
        if raw not in reason:
            log.warning('XMLTV fetch for EPG source %d (%s) raised: %s', source_id,
                        source_name, raw)
    else:
        # raise_for_status() only covers 4xx and 5xx. These providers answer their playlist
        # endpoint with a made-up HTTP 884 and an empty body, which it lets through.
        if not 200 <= resp.status_code < 300:
            reason = (f'fetch failed: the provider answered HTTP {resp.status_code} '
                      f'({fmt_bytes(len(xml_bytes))}), not a success status')
    if reason:
        log.warning('XMLTV fetch failed for EPG source %d (%s): %s - listings kept',
                    source_id, source_name, reason)
        note = _report_source_outcome(source_id, reason, None, cfg=cfg)
        if note and notes is not None:
            notes.append(note)
        return 0, reason
    # The download is one blocking call, so this is the first moment a cancel issued during
    # it can land - and it lands before the import deletes anything.
    _raise_if_cancelled(stop_event, _cancel_kept_source(source_name))
    case_sensitive = case_sensitive_matching(cfg)
    return import_source(source, xml_bytes, epg_days, case_sensitive, cfg, force_epg_resync,
                         stop_event=stop_event, track_progress=track_progress, notes=notes)


def _program_window(elem, window_start: datetime, window_end: datetime):
    """(start_dt, stop_dt) of a <programme> element inside the import window, or None if
    its timestamps do not parse or it falls outside. The one in-window test for the scan
    pass (_count_projected_epg_entries) and the import loop (_match_program), so the
    projected count and the rows written can never disagree about what is in scope."""
    try:
        start_dt = _parse_xmltv_dt(elem.get('start', ''))
        stop_dt = _parse_xmltv_dt(elem.get('stop', ''))
    except ValueError:
        return None
    if stop_dt < window_start or start_dt > window_end:
        return None
    return start_dt, stop_dt


def _program_fields(elem):
    """(title, description, sub_title, category, rating, is_live, is_new) of a <programme>
    element, as a listing stores them. The one reading of these elements, for the import loop
    and the scan pass's detail counts alike, so a count of "described" programs and the
    described listings stored can never disagree (dev/changelog/1717).

    One pass over the children, keeping the first of each as find() would: seven find()
    calls cost the scan pass more than this on a guide carrying every element."""
    title = desc = sub = cat = None
    rated = live = new = False
    for child in elem:
        tag = child.tag
        if tag == 'title':
            if title is None:
                title = (child.text or '').strip()
        elif tag == 'desc':
            if desc is None:
                desc = (child.text or '').strip()
        elif tag == 'sub-title':
            if sub is None:
                sub = (child.text or '').strip()
        elif tag == 'category':
            if cat is None:
                cat = (child.text or '').strip()
        elif tag == 'rating':
            rated = True
        elif tag == 'live':
            live = True   # an empty element: being there is the whole statement
        elif tag == 'new':
            new = True
    rating = None
    if rated:
        value = elem.find('rating/value')
        rating = (value.text or '').strip() if value is not None else None
    return title or '', desc, sub, cat, rating, live, new


class _DetailCounts:
    """Per file id, how many in-window programs carry each kind of detail, and how many start
    at a moment already listed. `watched` is the folded ids some visible channel reads:
    starts are remembered only for those, since remembering every start of a 44,000-channel
    file would hold over a million of them for ids no channel uses (their `doubled` stays
    None, "not counted"). Written for the scan pass's inner loop: one dict lookup per
    program for the counts, and the watched test made once per id."""
    __slots__ = ('counts', 'starts', 'doubled', 'watched', 'case_sensitive')

    def __init__(self, watched: set, case_sensitive: bool):
        self.counts: dict[str, list] = {}    # [described, subtitled, categorized, rated, flagged]
        self.starts: dict[str, set | None] = {}   # None = an id no channel reads
        self.doubled: dict[str, int] = {}
        self.watched = watched
        self.case_sensitive = case_sensitive

    def add(self, xml_id: str, fields, start_dt: datetime) -> None:
        _title, description, sub_title, category, rating, is_live, is_new = fields
        c = self.counts.get(xml_id)
        if c is None:
            c = self.counts[xml_id] = [0, 0, 0, 0, 0]
            watched = norm_key(xml_id, self.case_sensitive) in self.watched
            self.starts[xml_id] = set() if watched else None
            if watched:
                self.doubled[xml_id] = 0
        if description:
            c[0] += 1
        if sub_title:
            c[1] += 1
        if category:
            c[2] += 1
        if rating:
            c[3] += 1
        if is_live or is_new:
            c[4] += 1
        seen = self.starts[xml_id]
        if seen is not None:
            if start_dt in seen:
                self.doubled[xml_id] += 1
            else:
                seen.add(start_dt)

    def of(self, xml_id: str) -> dict:
        """The directory row's columns for one id; an id with no in-window programs has zero
        of each, not "not counted"."""
        c = self.counts.get(xml_id)
        if c is None:
            return dict(described=0, subtitled=0, categorized=0, rated=0, flagged=0,
                        doubled=0)
        return dict(described=c[0], subtitled=c[1], categorized=c[2], rated=c[3],
                    flagged=c[4], doubled=self.doubled.get(xml_id))


def _match_program(elem, feed_map: dict, window_start: datetime, window_end: datetime):
    """(channel_ids, start_dt, stop_dt) this <programme> element imports into, or None if
    out of scope (an id no channel reads, unparseable timestamps, or outside the window).
    `feed_map` is the scan pass's `ProjectedEpgCount.feed_map`, keyed on the file's exact
    ids: case folding was already applied there, one id per channel (dev/changelog/1139)."""
    channel_ids = feed_map.get(elem.get('channel', ''))
    if not channel_ids:
        return None
    window = _program_window(elem, window_start, window_end)
    if window is None:
        return None
    return channel_ids, *window


def _feed_map(channel_map: dict, counts: dict, case_sensitive: bool) -> dict[str, list[int]]:
    """{file id: [channel ids]} - for each channel key in `channel_map` ({key as the channel
    spells it: [channel ids]}), the one id of the file it reads (file_id_for()) among the
    ids folding to it that have in-window programs (`counts`). A file listing a channel
    under ids differing only in case gives each its own schedule; reading all of them gave
    the channel every program twice (dev/changelog/1139)."""
    variants: dict[str, dict[str, int]] = {}
    for xml_id, n in counts.items():
        if xml_id:
            variants.setdefault(norm_key(xml_id, case_sensitive), {})[xml_id] = n
    out: dict[str, list[int]] = {}
    for key, ids in channel_map.items():
        fid = file_id_for(key, variants.get(norm_key(key, case_sensitive), {}))
        if fid is not None:
            out.setdefault(fid, []).extend(ids)
    return out


class ProjectedEpgCount(NamedTuple):
    """What the scan pass saw. `programs_seen` and `channels_seen` count every <programme> /
    <channel> element in the feed, matched or not, which is what lets a refusal tell "the
    feed had no listings" from "it had listings for other channels" (dev/changelog/1100).
    `directory` is the source directory the pass built (DESIGN-epg-sources.md §7.4), and
    `feed_map` the {file id: [channel ids]} the import loop matches against (_feed_map())."""
    projected: int
    parse_error: str | None
    programs_seen: int
    channels_seen: int
    directory: list | None = None
    feed_map: dict | None = None


def _one_id_per_channel(feed_map: dict, counts: dict, prefer: dict,
                        case_sensitive: bool, titles: dict | None = None) -> dict[str, list[int]]:
    """`feed_map` with each provider channel under ONE of the file's ids. A provider channel
    carried by several accounts can be keyed on any of their guide ids for a source
    (epg_sources.unit_candidates()), so the channel map lists it under each; reading them
    all would give it two schedules. It keeps the one epg_sources.pick_listed_id() takes
    from its ids in `prefer`'s order ({pc_id: [ids as its carriers spell them]}), asked of
    the file's own counts (`titles` is {file id: its distinct titles}) - the rule
    epg_sources.unit_key() applies to the directory this import is about to write, so every
    later resolve picks the same id (dev/changelog/2039)."""
    titles = titles or {}
    where: dict[int, dict[str, str]] = {}
    for fid, ids in feed_map.items():
        nk = norm_key(fid, case_sensitive)
        for pid in ids:
            where.setdefault(pid, {})[nk] = fid
    out: dict[str, list[int]] = {}
    for pid, by_key in where.items():
        def listed(k, by_key=by_key):
            fid = by_key.get(norm_key(k, case_sensitive))
            n = counts.get(fid, 0) if fid is not None else 0
            return Coverage(n, len(titles.get(fid, ()))) if n > 0 else None
        picked = pick_listed_id(prefer.get(pid, ()), listed)
        fid = by_key[norm_key(picked, case_sensitive)] if picked is not None else None
        if fid is None:
            fid = sorted(by_key.values())[0]
        out.setdefault(fid, []).append(pid)
    return out


def _count_projected_epg_entries(xml_bytes: bytes, channel_map: dict, case_sensitive: bool,
                                  window_start: datetime, window_end: datetime,
                                  stop_event: threading.Event | None = None,
                                  cancel_detail: str = _CANCEL_KEPT_EPG,
                                  prefer: dict | None = None
                                  ) -> ProjectedEpgCount:
    """One pass over the feed that counts the entries the real import would create - the
    collapse guard's projected count (DESIGN-sync-resilience.md §4) - and builds the source
    directory: every <channel>'s display names and, per channel id, its in-window program
    count, distinct titles (capped) and horizon (DESIGN-epg-sources.md §7.4). CPU only, over
    bytes already in memory, and no ORM objects.

    Runs on every import, not only when the guard is armed: the directory is what decides
    which source wins a channel, and that has to be known before any row is written.

    `channel_map` is {key as the channel spells it: [provider channel ids]}; `prefer`
    ({pc_id: [its ids, first choice first]}) is given when a channel may be listed under
    several keys, and leaves it under one (_one_id_per_channel()). Which of the file's ids
    each key reads is decided here, from the per-id counts, and handed back as `feed_map`;
    the projected count is taken over that same map, so it is exactly what the import loop
    will write (dev/changelog/1139).

    `stop_event` makes this pass cancellable: it is a full extra walk of the payload, which
    on a large feed is long enough that ignoring a cancel through it is exactly the wait
    dev/changelog/720 removed. Stopping here is free - nothing has been written.

    A malformed or truncated payload is reported as a value rather than raised. Letting it
    propagate failed the whole sync as ERROR - misattributing an EPG-only fault to a channel
    sync that had already committed successfully (dev/changelog/719). The counts returned
    alongside the error are what parsed before the break, and are not comparable against a
    threshold: the caller refuses on the error itself.
    """
    seen = 0
    channels = 0
    names: dict[str, list] = {}
    counts: dict[str, int] = {}
    titles: dict[str, set] = {}
    horizon: dict[str, datetime] = {}
    # Per channel, the UPCOMING_TITLES programs starting soonest among those not over yet.
    # Kept as a small sorted list rather than every program, so memory stays per channel.
    upcoming: dict[str, list] = {}
    detail = _DetailCounts({norm_key(k, case_sensitive) for k in channel_map}, case_sensitive)
    now = datetime.utcnow()
    error = None
    try:
        # Only the two top-level elements are cleared. Clearing every element on its end
        # event would empty <title> and <display-name> before their parent's end event
        # reads them.
        for _event, elem in ET.iterparse(BytesIO(xml_bytes), events=('end',)):
            if elem.tag == 'programme':
                seen += 1
                if seen % _CANCEL_POLL_PROGRAMS == 0:
                    _raise_if_cancelled(stop_event, cancel_detail)
                xml_id = elem.get('channel', '')
                window = _program_window(elem, window_start, window_end)
                if window is not None:
                    start_dt, stop_dt = window
                    counts[xml_id] = counts.get(xml_id, 0) + 1
                    fields = _program_fields(elem)
                    title = fields[0]
                    detail.add(xml_id, fields, start_dt)
                    seen_titles = titles.setdefault(xml_id, set())
                    if len(seen_titles) < DISTINCT_TITLE_CAP:
                        seen_titles.add(title)
                    if stop_dt > now:
                        soon = upcoming.setdefault(xml_id, [])
                        if len(soon) < UPCOMING_TITLES or start_dt < soon[-1][0]:
                            bisect.insort(soon, (start_dt, title))
                            del soon[UPCOMING_TITLES:]
                    if xml_id not in horizon or stop_dt > horizon[xml_id]:
                        horizon[xml_id] = stop_dt
                elem.clear()
            elif elem.tag == 'channel':
                channels += 1
                xml_id = elem.get('id', '')
                if xml_id:
                    names[xml_id] = [d.text.strip() for d in elem.findall('display-name')
                                     if d.text and d.text.strip()]
                elem.clear()
    except (ET.ParseError, DefusedXmlException) as exc:
        # Unknown provenance - this text comes from the provider's payload, not from an
        # account-owned URL, so the generic masker is the right one (DESIGN-secrets.md §4.2).
        error = mask_creds_in_text(str(exc))
    directory = []
    for xml_id in sorted(set(names) | set(counts)):
        if not xml_id:
            continue
        t = titles.get(xml_id, set())
        directory.append(DirectoryRow(
            xml_id=xml_id, display_names=names.get(xml_id, []),
            entry_count=counts.get(xml_id, 0), distinct_titles=len(t),
            sole_title=next(iter(t)) if len(t) == 1 else None,
            horizon_until=horizon.get(xml_id),
            upcoming=tuple(upcoming.get(xml_id, ())),
            **detail.of(xml_id)))
    feed_map = _feed_map(channel_map, counts, case_sensitive)
    if prefer:
        feed_map = _one_id_per_channel(feed_map, counts, prefer, case_sensitive, titles)
    total = sum(counts[fid] * len(ids) for fid, ids in feed_map.items())
    return ProjectedEpgCount(total, error, seen, channels, directory, feed_map)


def _empty_feed_reason(xml_bytes: bytes, channels_seen: int | None, baseline: int) -> str:
    """The refusal for a well-formed feed with no <programme> elements at all. Worded apart
    from a threshold refusal because the cause is the provider's, not a matching problem:
    the channel list can arrive intact with every listing missing, which is what account 3
    received on 2026-09-23 (dev/changelog/1100). `channels_seen` is None when no count pass
    ran."""
    shape = f'{fmt_bytes(len(xml_bytes))}'
    if channels_seen is not None:
        shape += f', {channels_seen} channel entries'
    kept = (f'previous sync had {baseline}. Old EPG data was kept'
            if baseline else 'there was no previous EPG to keep')
    return (f'import refused: the provider\'s XMLTV feed contained no program listings at '
            f'all ({shape}, 0 programs) - {kept}; use "Force EPG Resync" to import it anyway.')


def _threshold_reason(what: str, baseline: int, threshold_pct, required: int) -> str:
    """The refusal for a feed far smaller than the last good one. Its own function so the
    one reader of its numbers, refused_counts(), is tested against what it really writes."""
    return (f'import refused: {what}; previous sync had {baseline} - below the '
            f'{threshold_pct}% collapse threshold (at least {required} required). '
            'Old EPG data was kept; use "Force EPG Resync" to override.')


_REFUSED_BASELINE = re.compile(r'previous sync had (\d+)')
_REFUSED_MATCHED = re.compile(r'returned (\d+) matching EPG entries')


def refused_counts(message: str | None) -> tuple[int | None, int] | None:
    """(listings the refused refresh would have kept, listings the last good one had) read
    back from a collapse-guard refusal this module wrote - its threshold and empty-feed
    sentences, the only producers of the wording - or None for any other message. The
    first is None where the sentence names no count (dev/changelog/1822)."""
    if not message:
        return None
    had = _REFUSED_BASELINE.search(message)
    if had is None:
        return None
    got = _REFUSED_MATCHED.search(message)
    if got is not None:
        return int(got.group(1)), int(had.group(1))
    if 'no program listings' in message or 'none matched' in message:
        return 0, int(had.group(1))
    return None, int(had.group(1))


# gzip's magic number. A provider that serves its XMLTV as a .xml.gz FILE sends it with a
# file content type (application/octet-stream or application/gzip) and no Content-Encoding
# header, so requests hands back the compressed bytes untouched - unlike a response merely
# transfer-compressed with Content-Encoding: gzip, which requests decodes for us. Sniffing
# the bytes covers both without having to trust any header.
_GZIP_MAGIC = b'\x1f\x8b'


def _maybe_gunzip(xml_bytes: bytes) -> tuple[bytes, str | None]:
    """(xml_bytes, degradation_reason) - decompress a gzipped XMLTV payload, or pass
    plain bytes through untouched.

    A great many public and provider EPG endpoints are .xml.gz. Before this existed the
    compressed bytes went straight to the parser, which found no <programme> elements and
    reported a healthy import of 0 entries - a silent, permanently-empty guide with nothing
    anywhere naming the cause (dev/docs/BUGS.md 2026-08-09, dev/changelog/523).
    """
    if not xml_bytes.startswith(_GZIP_MAGIC):
        return xml_bytes, None
    try:
        plain = gzip.decompress(xml_bytes)
    except (OSError, EOFError, zlib.error) as exc:
        # Named rather than swallowed: the payload announced itself as gzip and then failed
        # to decompress, which is a truncated or corrupt download, not an empty guide.
        log.warning('XMLTV payload has gzip magic bytes but would not decompress: %s', exc)
        return xml_bytes, f'fetch failed: XMLTV looked gzipped but would not decompress: {exc}'
    log.info('XMLTV payload was gzipped: %s -> %s', fmt_bytes(len(xml_bytes)),
             fmt_bytes(len(plain)))
    return plain, None


# Enough of the head for _looks_like_m3u's line scan; the rest of a 42 KB playlist is never
# decoded.
_PLAYLIST_SNIFF_BYTES = 8192


def _playlist_in_place_of_guide(xml_bytes: bytes) -> str | None:
    """The refusal for a guide URL that answered with an M3U playlist, or None.

    Without it the playlist went to the XMLTV parser and was refused as a malformed or
    empty feed, which sends the user looking for a truncated download rather than at the
    guide URL itself - account 2's xmltv.php served a 42 KB `#EXTM3U` playlist of another
    provider's public streams on 2026-09-26 (dev/changelog/1139, dev/changelog/1397)."""
    head = xml_bytes[:_PLAYLIST_SNIFF_BYTES].decode('utf-8', errors='replace')
    if not _looks_like_m3u(head):
        return None
    return (f'fetch failed: the guide URL answered with an M3U playlist '
            f'({fmt_bytes(len(xml_bytes))}, starting #EXTM3U), not an XMLTV guide - the '
            f'provider is serving a channel list where its guide should be')


def account_listing_count(account_id: int) -> int:
    """The guide listings of the provider channels one account carries: what
    `Account.epg_entry_count` stores. A listing is its provider channel's, so one a second
    account also carries counts for both, and the accounts' numbers can add up to more than
    the guide holds (dev/changelog/2039)."""
    carried = select(Channel.provider_channel_id).where(
        Channel.account_id == account_id, Channel.provider_channel_id.isnot(None))
    return db.session.query(func.count(EPGEntry.id)).filter(
        EPGEntry.provider_channel_id.in_(carried)).scalar() or 0


def _visible_source_baseline(source_id: int) -> int:
    """The collapse guard's baseline for one source: the rows it holds, in both tables, on
    provider channels with a visible row (DESIGN-epg-sources.md §8.2).

    Per source, not per account: an account-wide count would read a second, smaller feed
    imported after the first as a 90% collapse and refuse it forever.

    Counted live rather than read from a cached total, because hiding moves the
    comparison's other side. `projected` counts only what the import would create, and since
    dev/changelog/781 that excludes hidden channels - so a total taken before a large hide
    reads a legitimate drop as a provider returning garbage and freezes the guide. A live
    count is right whatever route did the hiding, and excludes rows sitting on a hidden
    channel even if the purge in `channel_hiding.recompute()` never ran.

    `baseline == 0` still means "no prior successful import to compare against" and leaves
    the guard unarmed (DESIGN-sync-resilience.md §4).
    """
    total = 0
    for model in (EPGEntry, EpgAlternateEntry):
        visible = select(Channel.id).where(
            Channel.provider_channel_id == model.provider_channel_id,
            Channel.hidden.is_(False)).exists()
        total += db.session.query(func.count(model.id)).filter(
            model.source_id == source_id, visible).scalar() or 0
    return total


class _ImportResult(NamedTuple):
    synced: int
    reason: str | None
    # None = the import never reached resolution (refused, undecodable), so coverage was
    # not re-evaluated and a standing coverage alert must be left as it is.
    lost_channel_ids: list | None
    # Visible channels the import resolved that had a guide from any source before it: the
    # denominator of the coverage-loss share the alert threshold is measured against.
    guided_before: int = 0


class _ListingSwap:
    """Writes one import's listings a group of channels at a time: a channel's new listings
    go in and its old ones in the window go out in one transaction, so a guide read while
    the import runs shows the old schedule or the new one, never none and never both
    (dev/changelog/2284). The import used to delete the source's whole window first, which left
    a large guide's channels empty for minutes.

    Programs are held until every one the scan pass counted for their file id has been
    read, which in a file grouped by channel (every one on prod) is one id's at a time. A
    file sorted by time would hold all of it, so past SWAP_MAX_HELD_PROGRAMS the longest
    held ids are written with what they have and the rest of their programs are added as
    they come: those channels are short while the import runs, never doubled.

    A channel whose guide moves to this source (`arriving`) moves in the transaction that
    writes its listings, never before: moved first, it had nothing until the file reached it,
    and for good after a cancel.

    New rows are inserted before anything is deleted: a deleted top id would be given out
    again, and the search index tells whether it is current by the highest id."""

    def __init__(self, source_id: int, window_start: datetime, winners: dict, new_ends: dict,
                 feed_map: dict, expected: dict, window_end: datetime, offsets: dict,
                 arriving: dict | None = None, names: dict | None = None,
                 reasons: dict | None = None):
        # {channel id: (its first source until now, this one)}; one goes as it is moved.
        self.arriving = dict(arriving or {})
        self.names, self.reasons = names or {}, reasons or {}
        self.window_end = window_end
        # {channel id: how much later a person moved this source's listings for it}. An id
        # such a channel reads is read past both ends of the window by the furthest move, and
        # each channel's own times are what decide (_rows_of()).
        self.offsets = {cid: timedelta(minutes=m) for cid, m in offsets.items()}
        self.moved_fids = {fid for fid, ids in feed_map.items()
                           if any(cid in self.offsets for cid in ids)}
        self.reach_back = max([timedelta(0), *self.offsets.values()])
        self.reach_on = max([timedelta(0), *(-d for d in self.offsets.values())])
        self.source_id, self.window_start = source_id, window_start
        self.winners, self.new_ends = winners, new_ends
        self.feed_map, self.expected = feed_map, expected
        self.synced = 0       # rows written to epg_entries
        self.moved_ids = 0    # channels whose ended listings were another id's
        self._held: dict[str, list] = {}
        self._held_programs = 0
        self._read: dict[str, int] = {}
        self._begun: set[str] = set()     # ids whose channels' old listings are gone
        self._ready: list = []            # [(channel id, programs, first write)]
        self._ready_rows = 0

    def _targets(self, fid: str) -> list[int]:
        return [cid for cid in self.feed_map.get(fid, ()) if self.winners.get(cid) is not None]

    def clear_unlisted(self) -> None:
        """Delete the source's window for every channel the file gives nothing to: one it no
        longer lists, a hidden one, one with no source left."""
        written = {cid for fid in self.feed_map if self.expected.get(fid)
                   for cid in self._targets(fid)}
        for model in (EPGEntry, EpgAlternateEntry):
            gone = sorted({cid for (cid,) in db.session.query(model.provider_channel_id).filter(
                model.source_id == self.source_id,
                model.stop_time >= self.window_start).distinct()} - written)
            ids = sorted(row_id for chunk in chunked(gone, SWAP_CLEAR_CHANNELS)
                         for (row_id,) in db.session.query(model.id).filter(
                             of_source(model, self.source_id),
                             model.provider_channel_id.in_(chunk),
                             model.stop_time >= self.window_start))
            db.session.rollback()     # no read transaction held open across the deletes
            for run in _id_runs(ids):
                self._clear_run_and_commit(model, run)

    @retry_on_locked()
    def _clear_run_and_commit(self, model, ids) -> None:
        db.session.execute(sa_delete(model).where(
            model.id.in_(ids), (model.source_id + 0) == self.source_id,
            model.stop_time >= self.window_start).execution_options(synchronize_session=False))
        db.session.commit()

    def add(self, fid: str, program: dict) -> None:
        self._held.setdefault(fid, []).append(program)
        self._held_programs += 1
        self._read[fid] = self._read.get(fid, 0) + 1
        # The scan pass counted the plain window, so an id read past it is held to the end.
        if fid not in self.moved_fids and self._read[fid] >= self.expected.get(fid, 0):
            self._release(fid)
            if self._ready_rows >= SWAP_ROWS:
                self._write_ready()
        elif self._held_programs > SWAP_MAX_HELD_PROGRAMS:
            for other in sorted(self._held, key=lambda f: -len(self._held[f])):
                self._release(other)
                if self._held_programs <= SWAP_MAX_HELD_PROGRAMS // 2:
                    break
            self._write_ready()

    def finish(self) -> None:
        """Write what is still held, then move the channels that were to come to this source
        and that the file gave nothing."""
        for fid in list(self._held):
            self._release(fid)
        self._write_ready()
        for ids in chunked(list(self.arriving), SWAP_CLEAR_CHANNELS):
            self._move_and_commit(ids)
            for cid in ids:
                del self.arriving[cid]

    @retry_on_locked()
    def _move_and_commit(self, ids) -> None:
        start_guides_now({cid: self.arriving[cid] for cid in ids}, self.source_id, self.names,
                         self.reasons)
        db.session.commit()

    def _release(self, fid: str) -> None:
        programs = self._held.pop(fid)
        self._held_programs -= len(programs)
        first = fid not in self._begun
        self._begun.add(fid)
        for cid in self._targets(fid):
            self._ready.append((cid, programs, first))
            self._ready_rows += len(programs)

    def _write_ready(self) -> None:
        ready, self._ready, self._ready_rows = self._ready, [], 0
        group, rows = [], 0
        for item in ready:
            group.append(item)
            rows += len(item[1])
            if rows >= SWAP_ROWS:
                self._write_group(group)
                group, rows = [], 0
        if group:
            self._write_group(group)

    def window_of(self, fid: str) -> tuple[datetime, datetime]:
        """The hours of the file read for one id."""
        if fid not in self.moved_fids:
            return self.window_start, self.window_end
        return self.window_start - self.reach_back, self.window_end + self.reach_on

    def _rows_of(self, cid: int, programs) -> list:
        """One channel's programs at the times it lists them, inside the window."""
        by = self.offsets.get(cid, timedelta(0))
        return [{'provider_channel_id': cid, 'source_id': self.source_id, **p,
                 'start_time': p['start_time'] + by, 'stop_time': p['stop_time'] + by}
                for p in programs if p['stop_time'] + by >= self.window_start
                and p['start_time'] + by <= self.window_end]

    def _write_group(self, group) -> None:
        moved, synced = self._swap_and_commit(group)
        self.moved_ids += moved
        self.synced += synced
        for cid, _programs, _first in group:
            self.arriving.pop(cid, None)

    @retry_on_locked()
    def _swap_and_commit(self, group) -> tuple[int, int]:
        """One group's new listings in, its old ones out. Returns (the channels found reading
        another schedule than before, the listings written to the guide)."""
        group = [(cid, self._rows_of(cid, programs), is_first)
                 for cid, programs, is_first in group]
        synced = 0
        take_write_lock()
        first = [cid for cid, _programs, is_first in group if is_first]
        old = {model: self._old_window(model, first) for model in (EPGEntry, EpgAlternateEntry)}
        for model, wanted in ((EPGEntry, True), (EpgAlternateEntry, False)):
            rows = [row for cid, its_rows, _first in group
                    if (self.winners[cid] == self.source_id) is wanted for row in its_rows]
            if rows:
                db.session.bulk_insert_mappings(model, rows)
            synced += len(rows) if wanted else 0
        moved = [cid for cid, its_rows, is_first in group if is_first and reads_another_schedule(
            [(start, title) for held in old.values() for _id, start, title in held.get(cid, ())],
            [(row['start_time'], row['title']) for row in its_rows])]
        for model, held in old.items():
            for ids in chunked([row[0] for rows in held.values() for row in rows], 500):
                db.session.execute(sa_delete(model).where(model.id.in_(ids))
                                   .execution_options(synchronize_session=False))
            if moved:
                db.session.execute(sa_delete(model).where(
                    of_source(model, self.source_id), model.provider_channel_id.in_(moved),
                    model.stop_time < self.window_start)
                    .execution_options(synchronize_session=False))
        coming = {cid: self.arriving[cid] for cid in first if cid in self.arriving}
        if coming:
            start_guides_now(coming, self.source_id, self.names, self.reasons)
        # A moved channel is read past the end the scan pass measured, so its rows say too.
        make_room_rows(self.source_id, {
            cid: max([self.new_ends[cid], *(row['stop_time'] for row in its_rows)])
            for cid, its_rows, _first in group if cid in self.new_ends and cid not in coming})
        db.session.commit()
        return len(moved), synced

    def _old_window(self, model, channel_ids) -> dict[int, list]:
        """{channel id: [(row id, start, title)]} the source holds in the window now."""
        out: dict[int, list] = {}
        for chunk in chunked(channel_ids, 500):
            for row_id, cid, start, title in db.session.query(
                    model.id, model.provider_channel_id, model.start_time, model.title).filter(
                    of_source(model, self.source_id), model.provider_channel_id.in_(chunk),
                    model.stop_time >= self.window_start):
                out.setdefault(cid, []).append((row_id, start, title))
        return out


#: Fewer listings than this in the hours two refreshes share say nothing about whether a
#: channel still reads the same schedule.
SAME_SCHEDULE_MIN_JUDGED = 4
#: The share of them that must be listed again, same start and title. Between two saves of
#: prod's guide 94 to 98% of channels keep nine tenths or more and 0.5 to 3.3% keep under one
#: tenth, those reading another id of the file (dev/changelog/2285).
SAME_SCHEDULE_MIN_SHARE = 0.25


def _id_runs(ids: list) -> list[list]:
    """Sorted row ids in pieces to delete one transaction each: no more than
    EPG_IMPORT_DELETE_ID_SPAN rows, and near one another unless they are few, since what a
    delete costs is the table pages it touches."""
    runs, run = [], []
    for row_id in ids:
        if run and (len(run) >= EPG_IMPORT_DELETE_ID_SPAN
                    or (row_id - run[0] >= EPG_IMPORT_DELETE_ID_SPAN
                        and len(run) >= SWAP_SCATTERED_ROWS)):
            runs.append(run)
            run = []
        run.append(row_id)
    return runs + ([run] if run else [])


def reads_another_schedule(old, new) -> bool:
    """Whether a channel's listings from one source changed to another channel's schedule
    between two refreshes, `old` and `new` being [(start, title)] in the window. A provider
    channel can be keyed on several ids of a file, and when the one it reads changes, its
    ended listings are the other id's: BBC's evening stayed on ABC News
    (dev/changelog/2285). Judged by the listings, since no table says which id wrote a
    row. Pure."""
    if not old or not new:
        return False
    lo = max(min(old)[0], min(new)[0])
    hi = min(max(s for s, _t in old), max(s for s, _t in new))
    judged = {x for x in old if lo <= x[0] <= hi}
    if len(judged) < SAME_SCHEDULE_MIN_JUDGED:
        return False
    need = SAME_SCHEDULE_MIN_SHARE * len(judged)
    if len(judged & set(new)) >= need:
        return False
    # The same programs all moved by one amount is a source that corrected its clock.
    at: dict[str, list] = {}
    for start, title in set(new):
        at.setdefault(title, []).append(start)
    gaps = Counter(there - start for start, title in judged for there in at.get(title, ()))
    return max(gaps.values(), default=0) < need


def import_source(source: EpgSource, xml_bytes: bytes, epg_days: int,
                  case_sensitive: bool = False, cfg: dict | None = None,
                  force_epg_resync: bool = False,
                  stop_event: threading.Event | None = None,
                  track_progress: bool = True,
                  notes: list | None = None) -> tuple[int, str | None]:
    """Import one EPG source's XMLTV payload for every account subscribed to it
    (DESIGN-epg-sources.md §8.2), write the source's status and raise or clear its alerts.

    Returns (entries_imported, degradation_reason), None = healthy. A reason starting
    'import refused:' means the collapse guard (DESIGN-sync-resilience.md §4) skipped the
    import entirely, keeping the source's listings in both tables untouched;
    force_epg_resync bypasses the guard. One starting 'import truncated:' means the
    payload stopped parsing partway, so the source holds only what came before the break. The two need opposite wording in front of the user (dev/changelog/719).

    Accepts gzipped XMLTV, decompressed here so the Xtream dump path gets it too and the
    scan pass reads the same bytes the import loop does.

    `notes`, when given, receives the sentence saying how many channels this import left
    with no guide, so a sync can put it on its log row whether or not it was big enough to
    alert on.
    """
    began_at = datetime.utcnow()
    source_id = source.id
    result = _import_source(source, xml_bytes, epg_days, case_sensitive, cfg,
                            force_epg_resync, stop_event, track_progress)
    note = _report_source_outcome(source_id, result.reason, result.lost_channel_ids, began_at,
                                  guided_before=result.guided_before, cfg=cfg,
                                  entries=result.synced)
    if note and notes is not None:
        notes.append(note)
    # Every import that wrote to the guide asks the auto-record rules to look again
    # (DESIGN-autoschedule.md §4.1). `lost_channel_ids` is set exactly when the import
    # reached resolution - a refused, undecodable or channel-less import wrote nothing.
    if result.lost_channel_ids is not None:
        from .auto_rules import queue_evaluation
        queue_evaluation(f'EPG source #{source_id} imported')
        # A category's search can filter on listings, so it is run again too
        # (DESIGN-output-feed.md 17.6).
        from .database import DYNAMIC_TRIGGER_EPG
        from .channel_collections import queue_refresh_guarded
        queue_refresh_guarded(DYNAMIC_TRIGGER_EPG, f'the guide import of EPG source #{source_id}')
        # And TheSportsDB's events are matched to it again, when anything is followed (design 6.6).
        from .sports_match import run_needed
        if run_needed():
            from .scheduler import queue_sports_match
            queue_sports_match(reason=f'EPG source #{source_id} imported')
        # And the scorecard's agreement of the sources is compared again (dev/changelog/1717).
        from .scheduler import queue_epg_check
        queue_epg_check(reason=f'EPG source #{source_id} imported')
        # And which categories are event channels by their guide (DESIGN-sports-data.md 20.2).
        from .scheduler import queue_event_categories
        queue_event_categories(reason=f'EPG source #{source_id} imported')
    return result.synced, result.reason


def _import_source(source: EpgSource, xml_bytes: bytes, epg_days: int, case_sensitive: bool,
                   cfg: dict | None, force_epg_resync: bool,
                   stop_event: threading.Event | None,
                   track_progress: bool = True) -> _ImportResult:
    source_id, source_name = source.id, source.name
    # A standalone refresh has no sync progress entry to write, and one written here would
    # outlive it: only sync_account's own teardown clears them.
    progress_id = source.owner_account_id if track_progress else None
    kept_detail = _cancel_kept_source(source_name)

    xml_bytes, gzip_reason = _maybe_gunzip(xml_bytes)
    if gzip_reason:
        return _ImportResult(0, gzip_reason, None)
    playlist_reason = _playlist_in_place_of_guide(xml_bytes)
    if playlist_reason:
        log.warning('EPG source %d (%s): %s - listings kept', source_id, source_name,
                    playlist_reason)
        return _ImportResult(0, playlist_reason, None)

    now = datetime.utcnow()
    window_start = now - timedelta(hours=1)
    window_end = now + timedelta(days=epg_days)

    # Every provider channel this import can say anything about: the ones its subscribers
    # carry, plus any still starting its guide with this source (its accounts unsubscribed
    # since). A guide is the provider channel's, so one row is written per provider channel
    # however many accounts carry it (dev/changelog/2039).
    settle_owed_guides(case_sensitive)
    subscribers = subscriber_ids(source_id)
    # A row no recompute has reached names no provider channel and would import nothing.
    # A sync stamps its rows before its own imports; this covers a refresh on its own
    # interval that lands between another sync's insert and its recompute.
    if subscribers and db.session.query(Channel.id).filter(
            Channel.account_id.in_(subscribers),
            Channel.provider_channel_id.is_(None)).first() is not None:
        duplicate_streams.recompute_and_commit()
    # And the channels a lineup of the subscribers' providers names that no account has a
    # row for: each has a guide too, keyed by its lineup's id (dev/changelog/2048).
    channels = load_units(set(account_pc_ids(subscribers))
                          | set(lineup_only_pc_ids(subscribers)) | {
        pid for (pid,) in db.session.query(ProviderChannel.id).filter(
            ProviderChannel.epg_source_id == source_id)})
    order = subscriptions_for({aid for c in channels for aid in c.account_ids})
    candidate_sources = {sid for sids in order.values() for sid in sids}
    candidate_sources |= {c.epg_source_override_id for c in channels
                          if c.epg_source_override_id}
    candidate_sources.add(source_id)
    user_keys = key_answers(candidate_sources)

    # {key as a carrier spells it: [provider channel ids]} over every id each channel could
    # be keyed on in this source (§7.1, unit_candidates()); `prefer` keeps the order, and
    # the scan pass leaves each channel under the one id the file lists (`feed_map`). Not
    # normalized here: the scan pass folds it and picks one of the file's ids per key, and
    # the spelling is what picks between ids differing only in case.
    # CHANNELS WITH NO VISIBLE ROW ARE EXCLUDED, and this is the whole EPG saving of
    # dev/changelog/781: the map decides which <programme> elements become rows. The
    # guard's count and the import loop both read the scan pass's `feed_map`, so they
    # cannot drift on what counts as a match.
    subscribed = set(subscribers)
    channel_map: dict[str, list[int]] = {}
    prefer: dict[int, list[str]] = {}
    for c in channels:
        if c.hidden or not subscribed.intersection(c.account_ids):
            continue
        answer = user_keys.get((c.id, source_id))
        if answer and not isinstance(answer, IgnoredId):
            ids = [answer]
        else:
            ids = [eid for eid, _aid in unit_candidates(c, source_id, order)
                   if not ignores(eid, answer)]
        for k in ids:
            channel_map.setdefault(k, []).append(c.id)
        if len(ids) > 1:
            prefer[c.id] = ids

    if not channel_map:
        # No visible channel has a key into this source, so the file matches nothing and
        # the import writes no listing. Everything else still happens below: the directory
        # is written (the name-match review page proposes from it, and an account whose
        # channels carry no ids at all is exactly the one that needs it, DESIGN-epg-sources.md
        # §7.5), the channels still pointing here are resolved away from this source, and
        # its in-window rows in both tables are deleted. Returning here instead left the
        # one channel whose key was just cleared showing this source's old schedule forever,
        # with the pointer, the counts and an OK badge all saying otherwise
        # (dev/docs/BUGS.md 2026-10-26, dev/changelog/1298). The collapse guard's threshold
        # branches are skipped: a 0-entry import is the expected outcome, not a collapse.
        log.info('No visible channels with an EPG key for EPG source %d (%s): importing '
                 'nothing and clearing what it held', source_id, source_name)

    threshold_pct = (cfg or {}).get('sync', {}).get('epg_collapse_threshold_percent', 20)
    baseline = _visible_source_baseline(source_id)
    count = _count_projected_epg_entries(
        xml_bytes, channel_map, case_sensitive, window_start, window_end,
        stop_event=stop_event, cancel_detail=kept_detail, prefer=prefer)
    projected = count.projected
    reason = None
    if (threshold_pct > 0 and baseline == 0 and channel_map
            and b'<programme' not in xml_bytes):
        # Unarmed guard, empty feed. Nothing would be lost by importing it, but it would be
        # a SUCCESS with 0 entries and no word on any surface - the state a source lands in
        # one refresh after a real empty-feed refusal, once pruning has emptied its baseline.
        # A byte search rather than the scan's count: a malformed payload's count stops at
        # the break, and a feed lacking the literal tag cannot hold an element the import
        # would read.
        reason = _empty_feed_reason(xml_bytes, count.channels_seen, baseline)
    elif threshold_pct > 0 and baseline > 0:
        min_required = baseline * threshold_pct / 100
        if count.parse_error:
            # A payload that will not parse all the way through is refused on that fact
            # alone, never on the threshold: `projected` is only what parsed before the
            # break. Refusing keeps the old listings - the only half where nothing is lost.
            # Unarmed (no baseline), the import goes ahead and reports itself truncated.
            reason = (f'import refused: the XMLTV feed is truncated or malformed - parsing '
                      f'stopped after {projected} projected entries ({count.parse_error}). '
                      'Old EPG data was kept; use "Force EPG Resync" to import whatever '
                      'does parse.')
        elif not channel_map:
            pass
        elif count.programs_seen == 0:
            reason = _empty_feed_reason(xml_bytes, count.channels_seen, baseline)
        elif projected < min_required:
            # Rounded up: `projected` is a whole number, so "below 0.2" is "below 1".
            required = math.ceil(min_required)
            if projected == 0:
                what = (f'the feed had {count.programs_seen} programs, but none matched the '
                        'EPG id of a visible channel reading this source inside the import '
                        'window')
            else:
                what = f'provider returned {projected} matching EPG entries'
            reason = _threshold_reason(what, baseline, threshold_pct, required)
    if reason:
        if force_epg_resync:
            log.info('EPG collapse guard bypassed for EPG source %d (Force EPG Resync): %s',
                     source_id, reason)
        else:
            log.warning('EPG collapse guard refused import for EPG source %d (%s): %s',
                        source_id, source_name, reason)
            return _ImportResult(0, reason, None)

    # The last point at which stopping costs the user nothing: the directory rewrite and
    # the row moves below change what the guide shows.
    _raise_if_cancelled(stop_event, kept_detail)

    write_directory(source_id, count.directory or [])
    feed_map = count.feed_map or {}

    # Who wins each channel (DESIGN-epg-sources.md §5), decided before a row is written so
    # every row lands in the table it belongs in.
    coverage = directory_coverage(candidate_sources, case_sensitive)
    # Another source with no directory yet covers what it holds rows for - read as "covers
    # nothing", this import would take its channels from it (dev/changelog/1107).
    unrefreshed = sources_without_directory(candidate_sources - {source_id})
    held = (held_coverage(unrefreshed, [c.id for c in channels if not c.hidden])
            if unrefreshed else {})
    changes: dict[int, tuple] = {}
    reasons: dict[int, str] = {}
    winners: dict[int, int | None] = {}
    covered_here = 0
    here = coverage.get(source_id, {})
    for c in channels:
        new, why = resolve_row(c, order, user_keys, coverage, case_sensitive, held)
        if not c.hidden and subscribed.intersection(c.account_ids):
            k = unit_key(c, source_id, order, user_keys, here, case_sensitive)
            if k and norm_key(k, case_sensitive) in here:
                covered_here += 1
        winners[c.id] = new
        if new != c.epg_source_id:
            changes[c.id] = (c.epg_source_id, new)
            reasons[c.id] = why
    # A winner other than this source must already hold the channel's rows - the guard
    # reresolve_channels() and set_source_override() apply, and the import lacked
    # (dev/docs/BUGS.md 2026-10-26). The directory can say a source covers a channel before
    # its listings are here (a key saved as "waits", a borrowed channel with no donor), and
    # pointing the channel there empties its guide until that source's own refresh while
    # the channel page names the new source as active with nothing in it. Until then the
    # channel keeps its stored winner, which is also where this source's rows land for it.
    # Never for this source: its rows are about to be written.
    held_rows = holding_rows({new for _old, new in changes.values()
                               if new not in (source_id, None)}, list(changes))
    for ch_id, (old, new) in list(changes.items()):
        if new not in (source_id, None) and (new, ch_id) not in held_rows:
            del changes[ch_id]
            del reasons[ch_id]
            winners[ch_id] = old
    # Named by the row each provider channel shows as, which is what the alert lists.
    lost = [c.lead_channel_id for c in channels if not c.hidden and c.id in changes
            and changes[c.id] == (c.epg_source_id, None) and c.epg_source_id is not None
            and c.lead_channel_id is not None]
    guided_before = sum(1 for c in channels if not c.hidden and c.epg_source_id is not None)

    # A change of winner is a move between the two tables, never a re-fetch (§5.4). One to
    # another source is made before the new listings are written, so a cancel partway leaves
    # no channel with two sources' listings in epg_entries at once. A channel that lost its
    # last source keeps what it has: this source's in-window rows go in clear_unlisted().
    touched_sources = {source_id}
    by_new: dict[int, list[int]] = {}
    for ch_id, (old, new) in changes.items():
        if new is None:
            continue
        if old is not None:
            touched_sources.add(old)
        # One that comes to this source is moved as its listings are written (_ListingSwap).
        if new != source_id:
            by_new.setdefault(new, []).append(ch_id)
    # Out before in: the old first source's rows and those of the sources that continued
    # its guide (§14) leave epg_entries before the new first source's arrive, so a restart
    # between the two leaves a short guide, never two sources' programs side by side.
    for sid, ids in by_new.items():
        demote_others(ids, sid)
        promote(ids, sid)
        touched_sources.add(sid)
    names = dict(db.session.query(EpgSource.id, EpgSource.name).filter(
        EpgSource.id.in_({s for pair in changes.values() for s in pair if s}))) if changes else {}
    arriving = {cid: pair for cid, pair in changes.items() if pair[1] == source_id}
    leaving = {cid: pair for cid, pair in changes.items() if cid not in arriving}
    if leaving:
        apply_winners(leaving, names, reasons)

    # Where the new file ends for each channel this source starts the guide of: another
    # source continuing that guide (§14) gives up the hours before it, in the same
    # transaction as the channel's new listings.
    offsets = {cid: m for (cid, _sid), m in channel_offsets([source_id]).items()}
    new_ends = {}
    per_id = {r.xml_id: r for r in (count.directory or [])}
    for fid, ids in feed_map.items():
        if fid in per_id and per_id[fid].horizon_until is not None:
            new_ends.update(
                (cid, per_id[fid].horizon_until + timedelta(minutes=offsets.get(cid, 0)))
                for cid in ids if winners.get(cid) == source_id)
    placeable = [c.id for c in channels if not c.hidden]

    writer = _ListingSwap(source_id, window_start, winners, new_ends, feed_map,
                          {fid: per_id[fid].entry_count for fid in feed_map if fid in per_id},
                          window_end, offsets, arriving, names, reasons)

    handled = 0
    last_checkpoint = 0
    truncated_reason: str | None = None

    try:
        # start+end events so a <programme>'s children are not cleared before its own end
        # event reads them.
        context = ET.iterparse(BytesIO(xml_bytes), events=('start', 'end'))
        in_program = False
        for event, elem in context:
            if event == 'start':
                if elem.tag == 'programme':
                    in_program = True
                continue
            if elem.tag != 'programme':
                if not in_program:
                    elem.clear()  # safe to clear top-level non-program elements
                continue
            in_program = False

            match = _match_program(elem, feed_map,
                                   *writer.window_of(elem.get('channel', '')))
            if match is None:
                elem.clear()
                continue
            channel_ids, start_dt, stop_dt = match
            title, description, sub_title, category, rating, is_live, is_new = \
                _program_fields(elem)

            handled += len(channel_ids)
            writer.add(elem.get('channel', ''), {
                'title': title, 'description': description, 'sub_title': sub_title,
                'start_time': start_dt, 'stop_time': stop_dt, 'category': category,
                'rating': rating, 'is_live': is_live, 'is_new': is_new})
            elem.clear()

            if handled - last_checkpoint >= 500:
                time.sleep(0)  # yield GIL so Flask request threads can run
                if progress_id is not None:
                    # Read, not written: a small file is all held until its end.
                    _set_sync_progress(progress_id, 'epg', handled, None)
                last_checkpoint = handled
                if stop_event is not None and stop_event.is_set():
                    # A channel whose programs had not all been read keeps the listings it
                    # had. What did land is placed, so a cancel leaves one timeline (§14.4).
                    place_stretches(placeable, case_sensitive)
                    raise SyncCancelled(
                        f'the import of EPG source "{source_name}" had written '
                        f'{writer.synced} new entries before the cancel. Channels it had not '
                        'reached keep the listings they had, until its next successful '
                        'refresh.')

        writer.finish()

    except (ET.ParseError, DefusedXmlException) as exc:
        writer.finish()
        detail = mask_creds_in_text(str(exc))
        log.warning('XMLTV parse error for EPG source %d (%s): %s - partial EPG imported',
                    source_id, source_name, detail)
        # Not None, and deliberately not silent: the scan pass broke at the same place, so
        # a channel past the break is in no directory and its old listings were cleared
        # (dev/changelog/719).
        truncated_reason = (f'import truncated: the XMLTV feed stopped parsing after {writer.synced} '
                            f'entries were imported ({detail}). The source\'s old EPG data '
                            'had already been cleared, so the guide holds only those entries '
                            'until the next successful sync.')

    # After the new listings, for the same reason a channel's old rows go after its new ones:
    # row ids must only grow.
    writer.clear_unlisted()

    # Alternates are kept only for channels with an active source (§4).
    orphaned = [ch for ch, (old, new) in changes.items() if new is None and old is not None]
    if orphaned:
        drop_alternates(orphaned)

    # Every row is in the table its channel's first source says. Now each later source's
    # listings past the end of the stretch before it join the guide (§14), and the ones a
    # longer first source has overtaken leave it.
    placed = place_stretches(placeable, case_sensitive)
    if placed.channels:
        log.info('EPG source %d (%s): %d channel(s) placed, %d listing(s) into the guide '
                 'from a later source and %d out', source_id, source_name, placed.channels,
                 placed.moved_in, placed.moved_out)

    @retry_on_locked()
    def _refresh_counts_and_commit():
        for sid in touched_sources:
            refresh_source_counts(sid, covered_here if sid == source_id else None)
        db.session.commit()

    _refresh_counts_and_commit()

    if progress_id is not None:
        _set_sync_progress(progress_id, 'epg', handled, None)
    log.info('Imported %d EPG entries from EPG source %d (%s)', writer.synced, source_id,
             source_name)
    if writer.moved_ids:
        log.info('EPG source %d (%s): %d channel(s) now read a different schedule in it, so '
                 'the ended listings of the old one were dropped', source_id, source_name,
                 writer.moved_ids)
    return _ImportResult(writer.synced, truncated_reason, lost, guided_before)


def report_refresh_interrupted(source_id: int) -> None:
    """The outcome a refresh never got to write because the service restarted under it,
    written by the startup clear of `refresh_started_at` (scheduler). The import may have
    replaced some channels' listings and not others', so the source may
    hold part of its new file - the same state the parse-error path reports, under the same
    status and alert, worded for what is known: it MAY be short, since a restart during the
    fetch lost nothing (dev/docs/BUGS.md 2026-10-26). The next successful refresh clears
    both, as it clears any truncation."""
    _report_source_outcome(
        source_id,
        'import truncated: the service restarted while this source was being refreshed, so '
        'its listings may be incomplete until its next successful refresh.', None)


def _report_source_outcome(source_id: int, reason: str | None,
                           lost_channel_ids: list | None,
                           began_at: datetime | None = None, guided_before: int = 0,
                           cfg: dict | None = None, entries: int = 0) -> str | None:
    """Write one refresh's outcome onto the source, and into its refresh history (the
    scorecard's reliability, dev/changelog/1717), and raise or clear its alerts
    (DESIGN-epg-sources.md §9.1). The three refresh types are evaluated on every refresh, so
    whichever one is not this refresh's reason is auto-resolved if it was standing from an
    earlier one. A loss inside an import is evaluated only when the import got as far as
    resolving winners (`lost_channel_ids` is not None). A refused or failed refresh kept the
    previous listings instead, and `_report_ran_out()` answers for the ones that have since
    passed.

    Returns the sentence naming the channels left with no guide, or None when there were
    none. Every loss gets the sentence; only a loss of at least
    `sync.epg_coverage_lost_alert_percent` of `guided_before` raises the alert, because a
    few channels dropping out of a provider's guide is routine churn - 2-3% per sync is
    what prod's providers do (dev/changelog/1360)."""
    alert_type = _epg_degradation_alert_type(reason)
    now = datetime.utcnow()

    @retry_on_locked()
    def _record_status_and_commit():
        source = db.session.get(EpgSource, source_id)
        if source is None:
            return None
        source.last_refresh_at = max(filter(None, (source.last_refresh_at, now)))
        source.last_status = _EPG_STATUS_BY_ALERT.get(alert_type, EPG_STATUS_OK)
        source.last_error = reason
        if alert_type is None:
            # When the import STARTED, i.e. read the users' keys: a key saved while it ran
            # was not in its channel map, and the channel page's "waiting for the next
            # refresh" compares against this (epg_sources._pending_keys).
            source.last_success_at = began_at or now
        db.session.add(EpgSourceRefresh(source_id=source_id, started_at=began_at or now,
                                        finished_at=now, status=source.last_status,
                                        entries=entries))
        db.session.commit()
        return source.name

    name = _record_status_and_commit()
    if name is None:
        return None
    prune_refresh_history(source_id)

    fetch_failed = alert_type == 'EPG_SOURCE_FETCH_FAILED'
    refused = alert_type == 'EPG_SOURCE_COLLAPSE_REFUSED'
    truncated = alert_type == 'EPG_SOURCE_IMPORT_TRUNCATED'
    _raise_or_resolve_standing_alert(
        'EPG_SOURCE_FETCH_FAILED', source=f'epg-source:{source_id}:fetch',
        active=fetch_failed, title=f'EPG source "{name}": fetch failed',
        body=(f'{reason} - the source\'s previous listings were kept.' if fetch_failed else ''))
    _raise_or_resolve_standing_alert(
        'EPG_SOURCE_COLLAPSE_REFUSED', source=f'epg-source:{source_id}:collapse',
        active=refused, title=f'EPG source "{name}": import refused',
        body=reason if refused else '')
    # Deliberately not folded into the fetch-failure alert: its body promises the previous
    # listings were kept, and on this path they were already deleted.
    _raise_or_resolve_standing_alert(
        'EPG_SOURCE_IMPORT_TRUNCATED', source=f'epg-source:{source_id}:truncated',
        active=truncated, title=f'EPG source "{name}": import was cut short',
        body=reason if truncated else '')

    if lost_channel_ids is None:
        # The previous listings were kept, and kept listings run out.
        return _report_ran_out(source_id, name, cfg)
    n_lost = len(lost_channel_ids)
    alert_pct, alerting = _coverage_loss_alerts(n_lost, guided_before, cfg)
    note = None
    if n_lost:
        share = f'{n_lost * 100 / guided_before:.1f}%' if guided_before else 'all'
        note = (f'EPG source "{name}": {n_lost:,} channel(s) lost their guide ({share} of the '
                f'{guided_before:,} that had one): {_named_sample(lost_channel_ids)}.')
        log.log(logging.WARNING if alerting else logging.INFO, '%s', note)
    if alerting:
        from .alerts import create_alert
        threshold = (f'at or above the {alert_pct}% alert threshold' if alert_pct > 0
                     else 'and the alert threshold is 0, so every loss alerts')
        # A new row per lossy import rather than one refreshed in place: a second loss
        # rewriting the first's channel list would erase a loss nobody had read yet.
        create_alert(
            'EPG_SOURCE_COVERAGE_LOST',
            title=f'EPG source "{name}": {n_lost:,} channel(s) lost their guide',
            body=(f'{n_lost:,} channel(s) that had a guide from EPG source "{name}" have '
                  f'none from any source now, {share} of the {guided_before:,} that had '
                  f'one - {threshold}: {_named_sample(lost_channel_ids)}.'),
            source=f'epg-source:{source_id}:coverage')
    return note


def _coverage_loss_alerts(n_lost: int, guided_before: int, cfg: dict | None) -> tuple[int, bool]:
    """(sync.epg_coverage_lost_alert_percent, whether a loss of `n_lost` of `guided_before`
    channels raises EPG_SOURCE_COVERAGE_LOST). One rule for both of its paths."""
    alert_pct = (cfg or {}).get('sync', {}).get(
        'epg_coverage_lost_alert_percent', config_default('sync.epg_coverage_lost_alert_percent'))
    return alert_pct, bool(n_lost) and (alert_pct <= 0
                                        or n_lost * 100 >= alert_pct * guided_before)


def _report_ran_out(source_id: int, name: str, cfg: dict | None) -> str | None:
    """After a refresh that kept a source's previous listings: retire what has run out
    (epg_sources.retire_expired_listings()) and say what became of the channels that took
    their guide from it. Returns the sentence, or None when nothing ran out.

    A failed refresh used to say only that the listings were kept. Once they had all
    passed, the channels on the source showed an empty guide with no alert, and a source
    still holding listings for them was never tried (dev/docs/BUGS.md 2026-11-05 @ 07:25 PM). The
    alert follows the same threshold as a loss inside an import, judged on every channel
    the source has left with no guide since its last good refresh and not on this call's
    alone: a file whose channels run out a few per failed refresh would otherwise stay
    under it all the way to empty. A channel that moved to another source is in the
    sentence and on its own page, and raises nothing."""
    if cfg is None:
        cfg = load_config()
    ran_out = retire_expired_listings(source_id, case_sensitive_matching(cfg))
    if not ran_out.channel_ids:
        return None
    moved = [cid for cid in ran_out.channel_ids if ran_out.outcome.get(cid)]
    lost = [cid for cid in ran_out.channel_ids if not ran_out.outcome.get(cid)]
    what = []
    if moved:
        what.append(f'{len(moved):,} now take their guide from another source')
    if lost:
        what.append(f'{len(lost):,} have no guide from any source now: '
                    f'{_named_sample(lead_row_ids(lost).values(), len(lost))}')
    note = (f'EPG source "{name}" has not refreshed, and the listings it kept have all '
            f'passed for {len(ran_out.channel_ids):,} channel(s) that took their guide from '
            f'it. {"; ".join(what)}.')
    if lost:
        note += (f' In all {ran_out.dark_total:,} of the {ran_out.guided:,} channel(s) it was '
                 'the guide for have none now.')
    _pct, over = _coverage_loss_alerts(ran_out.dark_total, ran_out.guided, cfg)
    alerting = bool(lost) and over
    log.log(logging.WARNING if alerting else logging.INFO, '%s', note)
    if alerting:
        from .alerts import create_alert
        create_alert(
            'EPG_SOURCE_COVERAGE_LOST',
            title=f'EPG source "{name}": its kept listings ran out for {len(lost):,} channel(s)',
            body=(f'{note} The source keeps the listings from its last good refresh while a '
                  'refresh fails, and those have now passed. The channels with no guide get '
                  'one back when this source refreshes, or when another source the account '
                  'reads lists them.'),
            source=f'epg-source:{source_id}:coverage')
    if moved:
        from .auto_rules import queue_evaluation
        queue_evaluation(f'EPG source #{source_id} ran out of listings')
    return note


#: How many channel names EPG_SOURCE_COVERAGE_LOST spells out before "and N more".
_LOST_CHANNELS_NAMED = 10


def _named_sample(channel_ids, total: int | None = None) -> str:
    """'Alpha, Beta, Gamma, and 4 more' - the first _LOST_CHANNELS_NAMED channels by name,
    then how many were left unnamed. One spelling for both coverage-lost bodies.
    `channel_ids` are channel ROWS, the row each provider channel shows as
    (epg_sources.lead_row_ids()); `total` is the count the sample is of, when some of the
    provider channels have no row to name."""
    ids = sorted(channel_ids)
    sample = [n for (n,) in db.session.query(Channel.name).filter(
        Channel.id.in_(ids[:_LOST_CHANNELS_NAMED])).order_by(Channel.name)]
    more = (len(ids) if total is None else total) - len(sample)
    return ', '.join(sample) + (f', and {more:,} more' if more > 0 else '')
_EPG_STATUS_BY_ALERT = {
    'EPG_SOURCE_FETCH_FAILED': EPG_STATUS_FAILED,
    'EPG_SOURCE_COLLAPSE_REFUSED': EPG_STATUS_REFUSED,
    'EPG_SOURCE_IMPORT_TRUNCATED': EPG_STATUS_TRUNCATED,
}


#: Ended listings the daily cleanup deletes per transaction. One transaction for the lot held
#: the write lock for 56-74 s on prod every night, long enough to outlast retry_on_locked's
#: five 10 s waits; prod's write probe logged "database is locked" inside that window on 19
#: nights (dev/docs/BUGS.md 2026-11-05 @ 08:14 PM). Measured on a copy of that database, cold, on
#: the slower dev box, 823,000 rows: 67.8 s held in one transaction; 10,000 per chunk held
#: 5.99 s at worst and took 130 s in all; 2,500 held 1.97 s at worst and took 157 s.
EPG_CLEANUP_CHUNK_ROWS = 2_500


def _delete_ended_listings(model, cutoff: datetime) -> int:
    """Delete `model`'s rows that ended before `cutoff`, EPG_CLEANUP_CHUNK_ROWS per
    transaction, so no other writer waits behind the whole delete. Returns how many went.
    Re-runnable: each chunk is whatever still matches."""
    total = 0
    while True:
        @retry_on_locked()
        def _delete_chunk_and_commit():
            ended = (select(model.id).where(model.stop_time < cutoff)
                     .limit(EPG_CLEANUP_CHUNK_ROWS))
            n = db.session.execute(
                sa_delete(model).where(model.id.in_(ended))
                .execution_options(synchronize_session=False)).rowcount
            db.session.commit()
            return n

        n = _delete_chunk_and_commit()
        total += n
        if n < EPG_CLEANUP_CHUNK_ROWS:
            return total


#: Ids one transaction covers when a source's listings are deleted: all of them
#: (_delete_source_window()), or those of the channels a file dropped (_id_runs()). One transaction for a whole source
#: held the write lock long enough on prod to outlast retry_on_locked's five 10 s waits and
#: fail a scheduler pass (dev/docs/BUGS.md 2026-11-20 @ 06:44 PM). Measured on a copy of that
#: database on the dev box, 917,034 rows of one source: 38.2 s held in one transaction;
#: 5,000 ids per transaction held 1.24 s at worst and took 79 s in all. Walking the
#: cleanup's way instead, LIMIT 2,500 in index order, held 2.84 s at worst and took 172 s,
#: because index order scatters each chunk across table pages that the next chunk rewrites.
#: A source's window is close to one contiguous id run, since each import writes it anew.
EPG_IMPORT_DELETE_ID_SPAN = 5_000

# How an import writes (_ListingSwap): listings per transaction, channels per statement and
# scattered rows per transaction when clearing the ones the file dropped, and the programs
# held in memory for a file not grouped by channel.
SWAP_ROWS = 2_000
SWAP_CLEAR_CHANNELS = 500
SWAP_SCATTERED_ROWS = 500
SWAP_MAX_HELD_PROGRAMS = 100_000


def _delete_source_window(model, source_id: int, window_start: datetime) -> int:
    """Delete `model`'s rows of `source_id` that end at or after `window_start`, walking the
    ids EPG_IMPORT_DELETE_ID_SPAN at a time, one transaction each, so no transaction can
    delete more rows than the span however large the source grows. Returns how many went.
    Re-runnable: each span deletes whatever still matches inside it."""
    lo, hi = db.session.query(func.min(model.id), func.max(model.id)).filter(
        model.source_id == source_id, model.stop_time >= window_start).one()
    if lo is None:
        return 0
    total = 0
    for start in range(lo, hi + 1, EPG_IMPORT_DELETE_ID_SPAN):
        @retry_on_locked()
        def _delete_span_and_commit():
            # `source_id + 0` keeps SQLite on the id range. Given a plain source_id it picks
            # the source's index and walks every row the source holds once per span.
            n = db.session.execute(
                sa_delete(model)
                .where(model.id >= start, model.id < start + EPG_IMPORT_DELETE_ID_SPAN,
                       (model.source_id + 0) == source_id, model.stop_time >= window_start)
                .execution_options(synchronize_session=False)).rowcount
            db.session.commit()
            return n

        total += _delete_span_and_commit()
    return total


def cleanup_old_epg_entries(app):
    """Delete EPG entries, active and alternate, older than sync.epg_keep_days (0 = keep
    forever), then bring the program index up to date and compact it."""
    with app.app_context():
        cfg = load_config()
        keep_days = cfg.get('sync', {}).get('epg_keep_days', 1)
        if keep_days > 0:
            cutoff = datetime.utcnow() - timedelta(days=keep_days)
            deleted = _delete_ended_listings(EPGEntry, cutoff)
            # Same cutoff for the alternates (DESIGN-epg-sources.md §4), so the comparison
            # view never shows a source's past that the guide itself has already dropped.
            deleted_alt = _delete_ended_listings(EpgAlternateEntry, cutoff)

            @retry_on_locked()
            def _recount_and_commit():
                # The delete is global, so any stored count may now be stale. A recompute,
                # so a run that died before reaching it is put right by the next day's.
                # Counted before anything is assigned and with autoflush off, so the write
                # lock is taken at the commit and not held across the counting.
                per_account = dict(
                    db.session.query(Channel.account_id, func.count(func.distinct(EPGEntry.id)))
                    .join(EPGEntry, EPGEntry.provider_channel_id == Channel.provider_channel_id)
                    .group_by(Channel.account_id))
                with db.session.no_autoflush:
                    for account in Account.query.all():
                        account.epg_entry_count = per_account.get(account.id, 0)
                    for (source_id,) in db.session.query(EpgSource.id).all():
                        refresh_source_counts(source_id)
                db.session.commit()

            if deleted or deleted_alt:
                _recount_and_commit()
        # A source that has never refreshed has no failed refresh to notice that its
        # listings ran out, and may never get one with syncing off (dev/changelog/2286).
        for source_id in unrefreshed_sources_in_use():
            name = db.session.query(EpgSource.name).filter_by(id=source_id).scalar()
            _report_ran_out(source_id, name, cfg)
        if keep_days > 0:
            if deleted:
                log.info('EPG cleanup: deleted %d entries older than %d day(s)', deleted,
                         keep_days)
        # Every day, whatever was deleted and whatever epg_keep_days says: the listings that
        # ended leave the program index as a difference, the way a sync's changes do, and then
        # FTS5's incremental merge compacts the segments those passes leave behind
        # (dev/changelog/1416, 1460). Not a full rebuild: emptying the whole index is the one
        # step no documented FTS5 command does in bounded pieces. An index that is not known
        # whole still gets the full rebuild, which only_changes falls back to by itself. Only
        # the program index - a channel rebuild is several seconds of held write lock for
        # nothing.
        from .search_index import rebuild_search_indexes, SEARCH_INDEX_PROGRAMS
        rebuild_search_indexes('EPG cleanup', names=(SEARCH_INDEX_PROGRAMS,),
                               only_changes=True, compact=True)
