"""Channel logos. A page always loads a logo through ChannelBin's own route, which answers from
this cache or fetches the provider's for the request (resolve_logo_url(), serve_logo(),
dev/changelog/1901); the cache keeps them on disk so the provider is not asked again
(dev/changelog/601).

Design decisions:
- Off by default (`recording.logo_cache.enabled`) - an install that doesn't turn this on
  gets no background job and no cache directory.
- The job fetches ahead only for channels in the TV Guide (`Channel.in_guide`) or a member
  of any channel group - never the whole catalog, which can be 100k+ channels on a real
  account. It keeps one file per channel row.
- While the cache is on, a logo a route fetches for a page or an IPTV player is kept too,
  whichever channel it is: one file per ADDRESS (`LogoFile`, `_serve_address()`), which is
  what a lineup's logo is kept as, since one address serves every account's row of a
  channel and often many channels. A failed fetch is remembered for a day, and an address
  no channel or lineup gives any more goes with the daily sweep (`forget_unused()`,
  dev/changelog/2232).
- Change detection is "the provider's logo_url string changed since we last cached it" -
  no ETag/conditional-GET polling, so a re-sync's channels that keep the same logo_url
  never generate extra provider traffic.
- The actual download runs from a scheduled background job (app/scheduler.py), never
  inline in the per-channel sync loop (`_upsert_channels` already runs at 100k+ row scale,
  and CLAUDE.md forbids hidden I/O in a per-row loop) and never hammers the provider (a
  small batch per run, one request at a time).
"""
import hashlib
import logging
import os
import threading
import time
import zlib
from datetime import datetime, timedelta

import requests
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from . import db
from .config import load_config
from .database import Channel, ChannelGroupMember, LogoFile, ProviderChannel
from .db_utils import retry_on_locked
from .storage_dirs import LOGOS, image_dir
from .url_utils import mask_creds

log = logging.getLogger(__name__)

# Sanity cap on a single logo download - a provider serving something enormous at a
# stream_icon URL is not a logo, and streaming an unbounded response into memory would be
# a self-inflicted resource problem.
_MAX_LOGO_BYTES = 5 * 1024 * 1024
_FETCH_TIMEOUT_SECONDS = 15

# Raster-only allowlist, not a bare `image/*` check: `channel_logo` serves cached files
# with a Content-Type derived from this extension, so accepting image/svg+xml let a
# provider-supplied SVG containing <script> execute on the app's own origin.
_ALLOWED_LOGO_CONTENT_TYPES = {
    'image/png': '.png',
    'image/jpeg': '.jpg',
    'image/gif': '.gif',
    'image/webp': '.webp',
}


def get_logo_cache_dir(cfg: dict | None = None) -> str:
    """The logo subfolder of recording.images_dir, absolutized. Pass `cfg` when the caller
    already has a loaded config - a bare load_config() call would re-read the real
    config.yaml and escape a test's sandboxed override (CLAUDE.md config-read rule)."""
    if cfg is None:
        cfg = load_config()
    return image_dir(cfg, LOGOS)


def resolve_logo_url(channel: Channel, lineup_logo: str | None = None) -> str:
    """The URL a page should put in an <img src> for this channel: always ChannelBin's own
    logo route, which serves the cached copy or fetches the provider's for the request
    (serve_logo()), never the provider's address. Most providers' logos are plain http, which an
    https page reports as mixed content, and some logo hosts send headers of their own the
    browser complains about (dev/changelog/1901). The `v` parameter changes with the logo's
    address, so a browser keeping the route's answer for a day never shows a replaced logo.
    Pure function of already-loaded columns - no I/O - so it is safe to call from a per-row loop
    building a search/guide/group row.

    The logo a lineup gives the row's channel comes first: the route serves that one first,
    so the address changes with it and a channel whose own account gives it no logo still
    has one. It is read from the row's own copy (Channel.lineup_logo_url,
    dev/changelog/2231); `lineup_logo` is for a caller that holds a fresher answer than the
    row (ProviderChannel.logo_url, read in the same request)."""
    source = (lineup_logo or channel.lineup_logo_url or channel.logo_url
              or channel.logo_cache_path)
    if not source:
        return ''
    return f'/api/channels/{channel.id}/logo?v={zlib.crc32(source.encode()):08x}'


def provider_channel_logo_url(provider_channel_id: int, lineup_logo: str | None) -> str:
    """resolve_logo_url() for a channel no account has a row for: the logo its lineup gives
    it, served by the provider channel's own logo route (serve_lineup_logo()). '' when the
    lineup gives none."""
    if not lineup_logo:
        return ''
    return (f'/api/channels/provider/{provider_channel_id}/logo'
            f'?v={zlib.crc32(lineup_logo.encode()):08x}')


#: How long a browser or an IPTV player may keep a logo before asking again. A channel's logo
#: seldom changes, and every ask of an uncached one is a fetch from the provider's logo host.
LOGO_MAX_AGE = 24 * 3600
NO_LOGO = 'The channel has no logo'
NOT_FETCHED = 'The channel\'s logo could not be fetched'


#: What a kept logo's file name starts with: the job's own files are named for a channel
#: row's id, and a sweep of this kind must never take one of those.
KEPT_PREFIX = 'a-'
#: How long a failed fetch of an address is remembered before a view asks its host again.
RETRY_FAILED_AFTER = timedelta(hours=24)
#: How often the job looks for kept logos nothing gives any more.
SWEEP_EVERY_SECONDS = 24 * 3600
#: time.monotonic() of the next sweep; None until the job's first run, which sweeps.
_next_sweep_at = None
#: How soon the sweep is tried again after one that failed.
SWEEP_RETRY_SECONDS = 3600
#: A half-written file older than this belongs to a fetch that died; the sweep removes it.
PART_FILE_MAX_AGE_SECONDS = 3600
#: One fetch of an address at a time: {address: [lock, how many requests hold or wait]}.
#: A page asks for every logo it shows at once and many channels share an address, so
#: without this each of those requests would download the same file.
_fetching = {}
_fetching_guard = threading.Lock()


def keeps_logos(cfg: dict) -> bool:
    """Is the logo cache on: the one switch for the job and for keeping what a route
    fetches. Off, nothing is written and no cache folder is made."""
    return bool(cfg.get('recording', {}).get('logo_cache', {}).get('enabled', False))


def _send_file(cache_dir: str, file_name: str):
    from flask import send_from_directory
    resp = send_from_directory(cache_dir, file_name, max_age=LOGO_MAX_AGE)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


def _send_body(body: bytes, content_type: str):
    from flask import Response
    return Response(body, mimetype=content_type,
                    headers={'Cache-Control': f'max-age={LOGO_MAX_AGE}',
                             'X-Content-Type-Options': 'nosniff'})


def _serve_address(url: str, cfg: dict, who: str):
    """The logo at `url` as a response, or NOT_FETCHED. While the logo cache is on it is
    answered from the kept file, fetched and kept when there is none, and not asked for
    again within RETRY_FAILED_AFTER of a fetch that failed; with the cache off it is
    fetched for the request and nothing is kept, on disk or in the database.

    Ends the request's database transaction before a fetch (see serve_logo()). The row is
    written in its own retried unit after the download, never around it."""
    if not keeps_logos(cfg):
        db.session.rollback()
        got = download_logo(url, cfg, who)
        return NOT_FETCHED if got is None else _send_body(*got)
    cache_dir = get_logo_cache_dir(cfg)
    answer = _kept_answer(url, cache_dir)
    if answer is not None:
        return answer
    db.session.rollback()
    with _one_fetch(url):
        # Another request may have fetched it while this one waited its turn.
        answer = _kept_answer(url, cache_dir)
        db.session.rollback()
        if answer is not None:
            return answer
        got = download_logo(url, cfg, who)
        if got is None:
            _record_kept(url, None)
            return NOT_FETCHED
        file_name = _write_kept(cache_dir, url, *got)
        # A folder that cannot be written is not a failed fetch: the logo is served and
        # nothing is remembered, so the next view asks again.
        if file_name is not None:
            _record_kept(url, file_name)
    return _send_body(*got)


def _kept_answer(url: str, cache_dir: str):
    """What the kept row of an address answers with no fetch: its file as a response,
    NOT_FETCHED within RETRY_FAILED_AFTER of a failed fetch, or None when it has to be
    fetched."""
    kept = db.session.query(LogoFile.file_name, LogoFile.tried_at).filter(
        LogoFile.url == url).first()
    if kept is None:
        return None
    if kept.file_name:
        # The folder can be emptied under the app; a file that is gone is fetched again.
        if os.path.isfile(os.path.join(cache_dir, kept.file_name)):
            return _send_file(cache_dir, kept.file_name)
        return None
    if datetime.utcnow() - kept.tried_at < RETRY_FAILED_AFTER:
        return NOT_FETCHED
    return None


class _one_fetch:
    """Hold an address's turn to fetch; the requests behind it wait and then find its file."""

    def __init__(self, url: str):
        self.url = url

    def __enter__(self):
        with _fetching_guard:
            entry = _fetching.setdefault(self.url, [threading.Lock(), 0])
            entry[1] += 1
        entry[0].acquire()
        return self

    def __exit__(self, *exc):
        with _fetching_guard:
            entry = _fetching[self.url]
            entry[1] -= 1
            if not entry[1]:
                del _fetching[self.url]
        entry[0].release()
        return False


def _write_kept(cache_dir: str, url: str, body: bytes, content_type: str) -> str | None:
    """Write one fetched logo under its address's name; the name, or None when the folder
    cannot be written (logged). Written beside its name and moved into place, so a request
    reading the file never sees half of it."""
    name = (KEPT_PREFIX + hashlib.sha1(url.encode()).hexdigest()[:20]
            + _ALLOWED_LOGO_CONTENT_TYPES[content_type])
    path = os.path.join(cache_dir, name)
    part = f'{path}.{os.getpid()}.{time.monotonic_ns()}.part'
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(part, 'wb') as f:
            f.write(body)
        os.replace(part, path)
    except OSError as exc:
        log.warning('Logo cache: could not keep a fetched logo (%s): %s', mask_creds(url), exc)
        try:
            os.remove(part)
        except OSError:
            pass  # nothing was written, or the folder is gone
        return None
    return name


@retry_on_locked()
def _record_kept(url: str, file_name: str | None) -> None:
    """Stamp one fetch of an address: the file it is kept as, or None for a fetch that
    failed, which is what holds the next one off for a day. One statement that inserts or
    updates, so two processes stamping the same address cannot collide on its unique row."""
    now = datetime.utcnow()
    db.session.execute(
        sqlite_insert(LogoFile).values(url=url, file_name=file_name, tried_at=now)
        .on_conflict_do_update(index_elements=['url'],
                               set_={'file_name': file_name, 'tried_at': now}))
    db.session.commit()


def serve_logo(channel: Channel, cfg: dict, who: str):
    """One channel's logo as a response: the logo its lineup gives it, else the job's cached
    file while it is still the copy of the channel's current logo_url, else the channel's
    own logo (`_serve_address()`, which keeps what it fetches while the logo cache is on).
    The one place both logo routes (the web UI's and the IPTV output's) answer from.
    Returns a Response, or NO_LOGO / NOT_FETCHED for the caller to answer as a 404.

    Ends the request's database transaction before a fetch, so the connection is back in the
    pool while the provider's logo host answers (up to _FETCH_TIMEOUT_SECONDS): a page asks for
    every logo it shows at once, and each held connection is one the page's own requests wait
    for (dev/changelog/1901). The caller must not have pending writes."""
    channel_id, logo_url = channel.id, channel.logo_url
    cache_path, cached_from = channel.logo_cache_path, channel.logo_cache_source_url
    # The logo a lineup gives the channel is the channel's logo wherever it is drawn
    # (DESIGN-provider-lineups.md 7.1), read from the row's own copy of it. When it cannot
    # be fetched the account's own logo answers, below.
    lineup_logo = channel.lineup_logo_url
    if lineup_logo:
        got = _serve_address(lineup_logo, cfg,
                             f'{who} (lineup logo for channel {channel_id})')
        if not isinstance(got, str):
            return got
    # A sync that changed logo_url leaves the old file until the cache job runs; serving it
    # under the new address would show the old logo for LOGO_MAX_AGE.
    if cache_path and (not logo_url or cached_from == logo_url):
        cache_dir = get_logo_cache_dir(cfg)
        if os.path.isfile(os.path.join(cache_dir, cache_path)):
            return _send_file(cache_dir, cache_path)
    if not logo_url:
        return NO_LOGO
    return _serve_address(logo_url, cfg, f'{who} (logo for channel {channel_id})')


def serve_lineup_logo(provider_channel_id: int, cfg: dict, who: str):
    """The logo a lineup gives a provider channel no account has a row for, as a response
    (`_serve_address()`); NO_LOGO when the lineups give it none and NOT_FETCHED when the
    fetch failed. Ends the request's database transaction before a fetch, as serve_logo()
    does."""
    lineup_logo = db.session.query(ProviderChannel.logo_url).filter(
        ProviderChannel.id == provider_channel_id).scalar()
    if not lineup_logo:
        return NO_LOGO
    return _serve_address(lineup_logo, cfg, who)


def forget_unused(cfg: dict) -> int:
    """Take away the kept logos nothing gives any more: a `LogoFile` whose address is no
    channel's logo and no lineup's, with its file, and any kept file no row names (a fetch
    that died between its write and its row). How many addresses went. The job's own
    per-channel files are not this function's: they go with their channel."""
    used = (db.session.query(Channel.logo_url).filter(Channel.logo_url.isnot(None))
            .union(db.session.query(ProviderChannel.logo_url)
                   .filter(ProviderChannel.logo_url.isnot(None))))
    gone = [(row.id, row.file_name) for row in db.session.query(LogoFile.id, LogoFile.file_name)
            .filter(LogoFile.url.notin_(used))]
    if gone:
        _delete_kept([row_id for row_id, _name in gone])
    cache_dir = get_logo_cache_dir(cfg)
    named = {name for (name,) in db.session.query(LogoFile.file_name)
             .filter(LogoFile.file_name.isnot(None))}
    try:
        on_disk = [n for n in os.listdir(cache_dir) if n.startswith(KEPT_PREFIX)]
    except OSError:
        on_disk = []  # no folder yet: nothing was ever kept
    for name in on_disk:
        if name.endswith('.part'):
            # A file still being written is a moment old; an old one is a fetch that died.
            try:
                age = time.time() - os.path.getmtime(os.path.join(cache_dir, name))
            except OSError:
                continue  # moved into place since the listing
            if age < PART_FILE_MAX_AGE_SECONDS:
                continue
        if name not in named:
            try:
                os.remove(os.path.join(cache_dir, name))
            except OSError as exc:
                log.warning('Logo cache: could not remove the unused logo file %s: %s',
                            name, exc)
    if gone:
        log.info('Logo cache: forgot %d kept logo(s) no channel or lineup gives any more',
                 len(gone))
    return len(gone)


@retry_on_locked()
def _delete_kept(row_ids: list) -> None:
    for start in range(0, len(row_ids), 900):
        LogoFile.query.filter(LogoFile.id.in_(row_ids[start:start + 900])).delete(
            synchronize_session=False)
    db.session.commit()


def _eligible_channel_ids_query():
    """Channels that qualify for logo caching: in the TV Guide, or a member of any
    channel group."""
    # Every account's row of a member's stream: a group may play any of them.
    member_streams = db.session.query(ChannelGroupMember.provider_channel_id).filter(
        ChannelGroupMember.provider_channel_id.isnot(None)).distinct()
    return Channel.query.filter(
        db.or_(Channel.in_guide.is_(True), Channel.provider_channel_id.in_(member_streams)))  # guide-flag-read-ok: own row OR any membership, wider than guide scope on purpose


def _channels_needing_fetch(limit: int):
    """Up to `limit` eligible channels whose logo_url is set and has never been attempted,
    or has changed since the last attempt. Deliberately keyed on logo_cache_source_url
    alone, not logo_cache_path: a channel whose last fetch failed (cache_path left NULL,
    source_url stamped with the URL that failed) must NOT be retried every run against
    the same known-bad URL - that would hammer the provider forever on a dead logo link.
    It only becomes eligible again once the provider serves a different logo_url."""
    return (
        _eligible_channel_ids_query()
        .filter(Channel.logo_url.isnot(None), Channel.logo_url != '')
        .filter(db.or_(
            Channel.logo_cache_source_url.is_(None),
            Channel.logo_cache_source_url != Channel.logo_url,
        ))
        .order_by(Channel.id)
        .limit(limit)
        .all()
    )


def download_logo(url: str, cfg: dict, who: str):
    """One channel logo from `url`: (body, content type), or None with the reason logged
    under `who` ("Logo cache", "IPTV output"). The one downloader, so the raster allowlist,
    the size cap and the closed response hold for the cache job and the IPTV output's logo
    route alike. Never raises."""
    from .accounts import _request_headers

    try:
        with requests.get(url, timeout=_FETCH_TIMEOUT_SECONDS, stream=True,
                          headers=_request_headers(cfg)) as resp:
            resp.raise_for_status()
            content_type = resp.headers.get('Content-Type', '').split(';')[0].strip().lower()
            if content_type not in _ALLOWED_LOGO_CONTENT_TYPES:
                log.warning('%s: logo did not come back as an allowed image type '
                            '(Content-Type %r) - %s', who, content_type, mask_creds(url))
                return None
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > _MAX_LOGO_BYTES:
                    log.warning('%s: logo exceeded %d bytes, skipping - %s', who,
                                _MAX_LOGO_BYTES, mask_creds(url))
                    return None
                chunks.append(chunk)
    except Exception as exc:
        log.warning('%s: logo fetch failed: %s', who, mask_creds(str(exc)))
        return None
    return b''.join(chunks), content_type


def _fetch_one_logo(channel: Channel, cache_dir: str, cfg: dict) -> None:
    """Download channel.logo_url and update its cache columns - both outcomes (cached, or
    tried-and-not-an-image) record logo_cache_source_url so this exact URL is not retried
    every run; only a URL change makes it eligible again. Never raises - a bad logo for
    one channel must not abort the batch."""
    raw_url = channel.logo_url
    got = download_logo(raw_url, cfg, f'Logo cache (channel {channel.id})')
    if got is None:
        _record_logo_attempt(channel.id, raw_url, None)
        return
    body, content_type = got
    ext = _ALLOWED_LOGO_CONTENT_TYPES[content_type]

    old_path = channel.logo_cache_path
    filename = f'{channel.id}{ext}'
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, filename), 'wb') as f:
            f.write(body)
    except OSError as exc:
        log.warning('Logo cache: could not write cache file for channel %d: %s',
                    channel.id, exc)
        _record_logo_attempt(channel.id, raw_url, None)
        return

    _record_logo_attempt(channel.id, raw_url, filename)
    if old_path and old_path != filename:
        try:
            os.remove(os.path.join(cache_dir, old_path))
        except OSError:
            pass  # stale filename from a changed content-type; not worth failing the run over


@retry_on_locked()
def _record_logo_attempt(channel_id: int, source_url: str, cache_path: str | None) -> None:
    """Stamp the outcome of one fetch attempt. cache_path=None means "tried this exact
    URL and it wasn't usable" - logo_cache_source_url is still set, so it isn't retried
    again until the provider gives a different logo_url."""
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return
    channel.logo_cache_source_url = source_url
    channel.logo_cache_path = cache_path
    db.session.commit()


def run_logo_cache_batch(limit: int = 15) -> int:
    """Fetch up to `limit` pending/stale channel logos. Returns the number attempted.
    Must run inside an app context; caller (the scheduler job) owns that.

    Re-checks the enabled flag rather than trusting its caller: the scheduled job is
    registered and removed as the setting moves (app/scheduler.py::
    apply_logo_cache_schedule), and this is the backstop for a tick already in flight
    when it moved."""
    global _next_sweep_at
    cfg = load_config()
    if not keeps_logos(cfg):
        return 0

    if _next_sweep_at is None or time.monotonic() >= _next_sweep_at:
        _next_sweep_at = time.monotonic() + SWEEP_EVERY_SECONDS
        try:
            forget_unused(cfg)
        except Exception:  # noqa: BLE001 - a sweep that failed must not stop the fetches
            db.session.rollback()
            _next_sweep_at = time.monotonic() + SWEEP_RETRY_SECONDS
            log.exception('Logo cache: the sweep for unused kept logos failed; trying again '
                          'in an hour')
    cache_dir = get_logo_cache_dir(cfg)
    channels = _channels_needing_fetch(limit)
    for channel in channels:
        _fetch_one_logo(channel, cache_dir, cfg)
    return len(channels)


def delete_cached_logos(cache_paths) -> None:
    """Best-effort delete of each named on-disk cache file. Takes plain filenames
    (Channel.logo_cache_path values), not Channel rows, because callers need this after
    the rows themselves are already gone - see account teardown in
    routes/accounts.py::_delete_account_and_jobs, which must capture the paths before
    its delete-orphan cascade removes the Channel rows they came from. CLAUDE.md's
    "teardown releases everything the create path acquired": a deleted account must not
    leave orphaned image files behind."""
    cache_dir = get_logo_cache_dir()
    for path in cache_paths:
        if not path:
            continue
        try:
            os.remove(os.path.join(cache_dir, path))
        except OSError:
            pass
