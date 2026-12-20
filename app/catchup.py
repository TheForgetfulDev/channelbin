"""What a provider says about a channel's catch-up (its archive of past programs).

The one place a feed's catch-up fields are read. Two spellings reach a sync:

* An Xtream live catalog (`player_api.php?action=get_live_streams`) carries `tv_archive`
  (1 = the channel keeps an archive) and `tv_archive_duration` (how many days back it goes)
  on every stream. It is the provider's own answer, so for an Xtream account it wins over the
  playlist's attributes.
* A playlist line may carry `catchup="<mode>"` with `catchup-days="N"`, or the older
  `timeshift="N"` or `tvg-rec="N"`, each N a number of days.

The answer is stored on the channel row the sync writes (`Channel.catchup`,
`Channel.catchup_days`) and means exactly what the account's last sync said, three states
named: True (it has catch-up), False (the feed said it has none), None (the feed said
nothing either way). Nothing here opens a stream or asks the provider anything
(dev/changelog/2121).
"""

# A playlist attribute that names a catch-up mode. 'vod' is a mode some lists use for a
# channel whose past programs are VOD entries, which is not an archive of this stream.
_PLAYLIST_DAY_ATTRS = ('catchup-days', 'timeshift', 'tvg-rec')
_NO_ARCHIVE_MODES = frozenset({'', 'vod', 'none', 'disabled', '0'})


def _int_or_none(value):
    """A whole number from a feed field that may be an int, a numeric string or junk."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def from_catalog(row: dict) -> tuple:
    """(catchup, days) from one Xtream live catalog row; (None, None) when it names neither."""
    if 'tv_archive' not in row and 'tv_archive_duration' not in row:
        return None, None
    flag = _int_or_none(row.get('tv_archive'))
    days = _int_or_none(row.get('tv_archive_duration'))
    if flag is None:
        # An archive length with no usable flag says nothing about whether it is on.
        return None, None
    if flag <= 0:
        return False, None
    return True, days if days and days > 0 else None


def from_playlist(attrs: dict) -> tuple:
    """(catchup, days) from one playlist line's attributes; (None, None) when it names neither."""
    mode = attrs.get('catchup', attrs.get('catchup-type'))
    days = None
    named = mode is not None
    for key in _PLAYLIST_DAY_ATTRS:
        if key in attrs:
            named = True
            n = _int_or_none(attrs.get(key))
            if n and n > 0:
                days = n
                break
    if not named:
        return None, None
    if mode is not None and mode.strip().lower() in _NO_ARCHIVE_MODES:
        return False, None
    if mode is not None:
        return True, days
    # No mode, only a day count: the older spellings mean "has an archive" when it is above 0.
    return (True, days) if days else (False, None)


def of_stream(stream: dict) -> tuple:
    """(catchup, days) for a stream dict as the sync hands it to _upsert_channels: the
    catalog's answer when the stream carries one, else the playlist's."""
    catchup, days = from_catalog(stream)
    if catchup is not None:
        return catchup, days
    return from_playlist(stream.get('_attrs') or {})


def take_from_catalog(streams: list, catalog_rows) -> int:
    """Copy each catalog row's catch-up fields onto the playlist entry for the same stream,
    matched the way live classification matches them (xtream_client._entry_is_live): by the
    provider's stream id when the entry's id came from the provider, else by its exact
    direct_source URL. Entries that came from the catalog itself already carry them.

    Returns how many entries were given the catalog's answer. A catalog that is not a list
    (none was fetched) changes nothing."""
    if not isinstance(catalog_rows, list) or not catalog_rows:
        return 0
    by_id = {}
    by_url = {}
    for row in catalog_rows:
        if not isinstance(row, dict) or ('tv_archive' not in row
                                         and 'tv_archive_duration' not in row):
            continue
        sid = row.get('stream_id')
        if sid is not None and str(sid):
            by_id.setdefault(str(sid), row)
        url = row.get('direct_source')
        if url:
            by_url.setdefault(url, row)
    given = 0
    for entry in streams:
        if entry.get('_id_source') == 'api':
            continue
        row = None
        if entry.get('_id_source') in ('cuid', 'url'):
            row = by_id.get(str(entry.get('stream_id')))
        if row is None and entry.get('_stream_url'):
            row = by_url.get(entry['_stream_url'])
        if row is None:
            continue
        entry['tv_archive'] = row.get('tv_archive')
        entry['tv_archive_duration'] = row.get('tv_archive_duration')
        given += 1
    return given
