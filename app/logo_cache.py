"""Channel logos. A page always loads a logo through ChannelBin's own route, which answers from
this cache or fetches the provider's for the request (resolve_logo_url(), serve_logo(),
dev/changelog/1901); the cache keeps them on disk so the provider is not asked again
(dev/changelog/601).

Design decisions:
- Off by default (`recording.logo_cache.enabled`) - an install that doesn't turn this on
  gets no background job and no cache directory.
- Only channels in the TV Guide (`Channel.in_guide`) or a member of any channel group are
  eligible - never the whole catalog, which can be 100k+ channels on a real account.
- Change detection is "the provider's logo_url string changed since we last cached it" -
  no ETag/conditional-GET polling, so a re-sync's channels that keep the same logo_url
  never generate extra provider traffic.
- The actual download runs from a scheduled background job (app/scheduler.py), never
  inline in the per-channel sync loop (`_upsert_channels` already runs at 100k+ row scale,
  and CLAUDE.md forbids hidden I/O in a per-row loop) and never hammers the provider (a
  small batch per run, one request at a time).
"""
import logging
import os
import zlib

import requests

from . import db
from .config import load_config
from .database import Channel, ChannelGroupMember, ProviderChannel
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

    `lineup_logo` is the logo a lineup gives the row's channel (ProviderChannel.logo_url),
    handed in by a caller that has it: the route serves that one first, so the address
    changes with it and a channel whose own account gives it no logo still has one."""
    source = lineup_logo or channel.logo_url or channel.logo_cache_path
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


def serve_logo(channel: Channel, cfg: dict, who: str):
    """One channel's logo as a response: the cached file while it is still the copy of the
    channel's current logo_url, else the provider's logo fetched for this request through
    download_logo(), keeping nothing. The one place both logo routes (the web UI's and the IPTV
    output's) answer from. Returns a Response, or NO_LOGO / NOT_FETCHED for the caller to answer
    as a 404.

    Ends the request's database transaction before a fetch, so the connection is back in the
    pool while the provider's logo host answers (up to _FETCH_TIMEOUT_SECONDS): a page asks for
    every logo it shows at once, and each held connection is one the page's own requests wait
    for (dev/changelog/1901). The caller must not have pending writes."""
    from flask import Response, send_from_directory

    channel_id, logo_url = channel.id, channel.logo_url
    cache_path, cached_from = channel.logo_cache_path, channel.logo_cache_source_url
    # The logo a lineup gives the channel is the channel's logo wherever it is drawn
    # (DESIGN-provider-lineups.md 7.1). It is fetched for the request and not kept: the
    # cache holds one file per channel row, the account's own. When it cannot be fetched
    # the account's own logo answers, below.
    if channel.provider_channel_id is not None:
        got = serve_lineup_logo(channel.provider_channel_id, cfg,
                                f'{who} (lineup logo for channel {channel_id})')
        if not isinstance(got, str):
            return got
    # A sync that changed logo_url leaves the old file until the cache job runs; serving it
    # under the new address would show the old logo for LOGO_MAX_AGE.
    if cache_path and (not logo_url or cached_from == logo_url):
        cache_dir = get_logo_cache_dir(cfg)
        if os.path.isfile(os.path.join(cache_dir, cache_path)):
            resp = send_from_directory(cache_dir, cache_path, max_age=LOGO_MAX_AGE)
            resp.headers['X-Content-Type-Options'] = 'nosniff'
            return resp
    if not logo_url:
        return NO_LOGO
    db.session.rollback()
    got = download_logo(logo_url, cfg, f'{who} (logo for channel {channel_id})')
    if got is None:
        return NOT_FETCHED
    body, content_type = got
    return Response(body, mimetype=content_type,
                    headers={'Cache-Control': f'max-age={LOGO_MAX_AGE}',
                             'X-Content-Type-Options': 'nosniff'})


def serve_lineup_logo(provider_channel_id: int, cfg: dict, who: str):
    """The logo a lineup gives a provider channel, fetched for this request and not kept, as
    a response; NO_LOGO when the lineups give it none and NOT_FETCHED when the fetch failed.
    Ends the request's database transaction before the fetch, as serve_logo() does."""
    from flask import Response

    lineup_logo = db.session.query(ProviderChannel.logo_url).filter(
        ProviderChannel.id == provider_channel_id).scalar()
    if not lineup_logo:
        return NO_LOGO
    db.session.rollback()
    got = download_logo(lineup_logo, cfg, who)
    if got is None:
        return NOT_FETCHED
    body, content_type = got
    return Response(body, mimetype=content_type,
                    headers={'Cache-Control': f'max-age={LOGO_MAX_AGE}',
                             'X-Content-Type-Options': 'nosniff'})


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
    cfg = load_config()
    lc_cfg = cfg.get('recording', {}).get('logo_cache', {})
    if not lc_cfg.get('enabled', False):
        return 0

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
