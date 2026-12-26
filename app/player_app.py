"""The ChannelBin TV app itself, held here for paired TVs to update from (dev/changelog/2304).

One APK at a time: the newest build, uploaded on the IPTV Output page's TVs card or by the app
repo's own script, handed to a paired TV by routes/player_api.py. The file is the whole record.
Its version is read out of it and its SHA-256 worked out from it, both kept in memory until the
file changes, so no row or second file can disagree with it.

- **What is accepted** is a zip holding VERSION_ENTRY, the small JSON every ChannelBin TV build
  carries, naming ChannelBin TV's own package. Android's binary manifest is not read. This says
  the file is the right app, not that it is safe: that is the signature's job, and Android checks
  it on the TV, which refuses an update signed with any key but the installed app's.
- **It sits beside the database**, not under images_dir: a TV asks as its app opens, and the
  recordings share can take seconds to wake.
- **The name on disk is fixed** and a new file replaces it whole (os.replace), so a TV part way
  through the old one finishes it, and nothing of an upload's own name is used.
"""
import hashlib
import io
import json
import logging
import os
import threading
import zipfile
import zlib
from datetime import datetime
from typing import NamedTuple, Optional

from flask import current_app

from .config import config_default, ensure_private_dir, resolve_app_path
from .profile_posters import write_image_file
from .json_numbers import is_whole

log = logging.getLogger(__name__)

PACKAGE = 'io.github.theforgetfuldev.channelbintv'
VERSION_ENTRY = 'assets/channelbin-tv.json'
FILENAME = 'channelbin-tv.apk'
MIMETYPE = 'application/vnd.android.package-archive'

#: The app is 11 MB. Room for it to grow, and still a bound on what an upload can write.
MAX_BYTES = 64 * 1024 * 1024
#: The request around it: the file and its multipart framing.
MAX_REQUEST_BYTES = MAX_BYTES + 64 * 1024
#: VERSION_ENTRY is three short values; a larger one is not ours, and is not unpacked.
_VERSION_ENTRY_MAX = 4096
_VERSION_NAME_MAX = 40


class AppBuild(NamedTuple):
    version: str          # '0.4.0'
    version_code: int     # what Android orders builds by
    sha256: str
    size: int
    uploaded_at: datetime  # naive UTC, the file's own time


class NotTheApp(ValueError):
    """An upload that is not a ChannelBin TV build. Its text is for the person who sent it."""


def dir_for(cfg: dict) -> str:
    """The folder an install on `cfg` keeps the app in. create_app() resolves it once from its own
    config; everything that touches the file asks app_dir()."""
    db_path = resolve_app_path((cfg.get('database') or {}).get('path')
                               or config_default('database.path'))
    return os.path.join(os.path.dirname(db_path), 'instance', 'player-app')


def app_dir() -> str:
    return current_app.config['PLAYER_APP_DIR']


def app_path() -> str:
    return os.path.join(app_dir(), FILENAME)


def read_version(source) -> tuple:
    """(version, version_code) of the APK in `source`, a path or a binary file. Raises NotTheApp."""
    try:
        with zipfile.ZipFile(source) as apk:
            if apk.getinfo(VERSION_ENTRY).file_size > _VERSION_ENTRY_MAX:
                raise NotTheApp('That file is not a ChannelBin TV app.')
            said = json.loads(apk.read(VERSION_ENTRY))
    except KeyError:
        raise NotTheApp('That file is not a ChannelBin TV app, or is a version '
                        f'older than {FIRST_SELF_UPDATING}, which cannot update itself.') from None
    except (zipfile.BadZipFile, zlib.error, ValueError, RuntimeError, NotImplementedError,
            EOFError) as exc:
        if isinstance(exc, NotTheApp):
            raise
        raise NotTheApp('That file is not an Android app, or did not arrive whole.') from None
    version = said.get('version') if isinstance(said, dict) else None
    code = said.get('version_code') if isinstance(said, dict) else None
    if (not isinstance(said, dict) or said.get('package') != PACKAGE
            or not isinstance(version, str) or not 0 < len(version) <= _VERSION_NAME_MAX
            or not is_whole(code) or code < 1):
        raise NotTheApp('That file is not a ChannelBin TV app.')
    return version, code


_known_lock = threading.Lock()
_known: dict = {}     # path -> ((mtime_ns, size, inode), AppBuild or None)


def current() -> Optional[AppBuild]:
    """The build held here, or None. A stat() once the file has been read."""
    path = app_path()
    try:
        with open(path, 'rb') as fh:
            st = os.fstat(fh.fileno())
            mark = (st.st_mtime_ns, st.st_size, st.st_ino)
            with _known_lock:
                known = _known.get(path)
            if known is not None and known[0] == mark:
                return known[1]
            try:
                version, code = read_version(fh)
                fh.seek(0)
                build = AppBuild(version, code, hashlib.file_digest(fh, 'sha256').hexdigest(),
                                 st.st_size, datetime.utcfromtimestamp(st.st_mtime))
            except NotTheApp as exc:
                log.warning('The ChannelBin TV app at %s cannot be read, so no TV is offered it: %s',
                            path, exc)
                build = None
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning('Could not read the ChannelBin TV app at %s: %s', path, exc)
        return None
    with _known_lock:
        _known[path] = (mark, build)
    return build


def store(data: bytes) -> AppBuild:
    """Keep `data` as the build TVs update to, in place of any held before. Raises NotTheApp,
    or OSError when the folder cannot be written."""
    read_version(io.BytesIO(data))
    ensure_private_dir(app_dir())
    write_image_file(app_path(), data)
    build = current()
    if build is None:
        raise OSError('the file could not be read back')
    log.info('ChannelBin TV %s (%d) is held for TVs to update to', build.version, build.version_code)
    return build


def discard() -> bool:
    """Stop offering an app. False when there was none. Raises OSError."""
    try:
        os.remove(app_path())
    except FileNotFoundError:
        return False
    log.info('The ChannelBin TV app held for TVs to update to was removed')
    return True


def _order(version: str) -> Optional[tuple]:
    try:
        return tuple(int(part) for part in version.split('.'))
    except ValueError:
        return None


#: The first version that installs what is held here. One before it needs an install by hand.
FIRST_SELF_UPDATING = '0.4.0'


def is_older(version: str, build: Optional[AppBuild]) -> bool:
    """Whether a TV on `version`, as it names itself, is behind `build`. A version that is not
    numbers and dots says nothing, so is not called old."""
    if build is None:
        return False
    theirs, ours = _order(version or ''), _order(build.version)
    return theirs is not None and ours is not None and theirs < ours


def needs_hand_install(version: str, build: Optional[AppBuild]) -> bool:
    """Whether a TV on `version` is behind `build` and too old to install it by itself."""
    return is_older(version, build) and _order(version) < _order(FIRST_SELF_UPDATING)


def behind_words(version: str, build: Optional[AppBuild]) -> str:
    """What the TVs card says of a TV's version beside `build`: '' when it is not behind."""
    if not is_older(version, build):
        return ''
    if needs_hand_install(version, build):
        return f'too old to update itself: install {build.version} on it by hand once'
    return 'older'
