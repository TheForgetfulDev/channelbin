"""Every directory ChannelBin writes into, what stops working without each one, and the
standing alert that says so.

The canonical list of configured write directories. Before this existed, the DVR output
directory and the move-on-complete destination were the only paths anything watched, and
only for reachability: a live-thumbnail folder the process could not create logged one
WARNING at startup and was otherwise silent for as long as it stayed broken, and the only
writability check at all was a line on the container's stdout that fired even for an
install that records somewhere else (dev/changelog/1009).

Product principle 1: a directory the user configured and the app cannot write to is a
stopped feature, so it reaches the Readiness check and the Alert Center, not only a log.
"""
import logging
import os
from collections import namedtuple

from .fs_utils import log_dir_outcome_change, probe_writable_dir

log = logging.getLogger(__name__)

#: A configured directory's role: what it is called, and what stops working while it is
#: unusable. The path alone says neither.
StorageRole = namedtuple('StorageRole', 'what consequence')

DVR_DIR_ROLE = StorageRole(
    'DVR output directory',
    'Recordings cannot be written while it is unusable, so any recording that starts '
    'now will fail immediately.')

MOVE_DEST_ROLE = StorageRole(
    'Move-on-complete destination',
    'Finished recordings cannot be filed there while it is unusable; they stay in the '
    'DVR output directory instead.')

LIVE_THUMBNAIL_ROLE = StorageRole(
    'Live thumbnail directory',
    'Recordings still capture, but no live or final-frame thumbnail can be saved, so '
    'their rows show a placeholder.')

POSTER_FRAME_ROLE = StorageRole(
    'Poster frame directory',
    'Recordings still capture, but no poster frame can be taken from inside the program, '
    'so their rows fall back to the final-frame thumbnail and a metadata file written for '
    'a media server carries that instead.')

SCREENSHOT_ROLE = StorageRole(
    'Health check screenshot directory',
    'Health checks still run, but none of their screenshots can be saved.')

CAPTURE_LOG_ROLE = StorageRole(
    'Capture log directory',
    "Recordings still capture, but ffmpeg's own error output is thrown away, so a "
    'segment that dies cannot say why.')

SCRATCH_ROLE = StorageRole(
    'Health check scratch directory',
    'Health checks cannot write their temporary capture clip, so they fail.')

PREVIEW_ROLE = StorageRole(
    'Live preview directory',
    'Channel previews cannot write their rolling segment window, so Preview fails to start.')

REWIND_ROLE = StorageRole(
    'Pause and rewind folder',
    'A ChannelBin TV cannot pause or rewind live TV, since the channel cannot be kept there. Channels still play.')

LOGO_CACHE_ROLE = StorageRole(
    'Logo cache directory',
    'Channel logos cannot be cached, so they keep loading from the provider.')

DB_BACKUP_ROLE = StorageRole(
    'Database backup directory',
    'No database snapshot can be written there, including the one taken before a schema '
    'upgrade.')

CONFIG_BACKUP_ROLE = StorageRole(
    'Config backup directory',
    'The daily config.yaml backup cannot be written there.')

PROFILE_POSTER_ROLE = StorageRole(
    'Profile poster directory',
    'A poster or background image cannot be uploaded to a recording profile, and recordings '
    'made under a profile that has one get a captured frame in its place instead.')

SPORTS_IMAGE_ROLE = StorageRole(
    'TheSportsDB image directory',
    'Posters, backgrounds and team badges cannot be downloaded from TheSportsDB, so a recording '
    'matched to one of its events gets a frame from the program as its poster instead, and a '
    "sports channel's waiting screen shows each team's short code in place of its badge.")

SPORTS_SCREEN_ROLE = StorageRole(
    'Sports waiting screen directory',
    "A sports channel's waiting screen cannot be made, so an IPTV player tuning in to a sports "
    'channel with no game on is turned away instead of shown what is next.')

PLAYER_APP_ROLE = StorageRole(
    'ChannelBin TV app directory',
    'A new version of the ChannelBin TV app cannot be uploaded, so TVs keep the version they have.')

#: The folders the Readiness check's "Take screenshots and live thumbnails" answers for: the
#: frames ChannelBin captures itself. Uploaded profile posters and cached logos are not
#: captures, so they stay with the other folders (dev/changelog/1366).
IMAGE_ROLES = (LIVE_THUMBNAIL_ROLE, POSTER_FRAME_ROLE, SCREENSHOT_ROLE)


#: The subfolders of recording.images_dir, one per kind of image (dev/changelog/1012). Each
#: kind is its own folder so a directory listing of one never has to skip the others - the
#: recordings list reads its thumbnail folder that way.
THUMBNAILS = 'thumbnails'
SCREENSHOTS = 'screenshots'
LOGOS = 'logos'
#: The poster images uploaded to recording profiles (app/profile_posters.py).
POSTERS = 'posters'
#: The frame taken from inside the program itself, a fixed offset after the program's own
#: start time (recorder.persist_poster_frame, dev/changelog/1060). Its own folder rather
#: than a second name inside THUMBNAILS, because the recordings list reads that folder as a
#: plain listing of "<recording id>.jpg" to decide which rows have an image.
POSTER_FRAMES = 'poster-frames'
#: The posters and backgrounds downloaded from TheSportsDB for recordings matched to one of its
#: events (app/sports_images.py, dev/changelog/1465). One file per image, shared by every
#: recording of that event.
SPORTS_IMAGES = 'sports-images'
#: The clips a sports channel plays while it has no game on, its waiting screen
#: (app/sports_screen.py, dev/changelog/1533): made once per thing they show and looped.
SPORTS_SCREENS = 'sports-screens'


def images_root(cfg: dict) -> str:
    """recording.images_dir, absolutized - the one reader of that key. Pass the config the
    caller already loaded."""
    from .config import config_default, resolve_app_path
    return resolve_app_path(cfg.get('recording', {}).get('images_dir')
                            or config_default('recording.images_dir'))


def image_dir(cfg: dict, kind: str) -> str:
    """The folder one kind of image is saved in: `kind` is one of the subfolder names above."""
    return os.path.join(images_root(cfg), kind)


def manual_screenshot_path(cfg: dict, channel_id: int) -> str:
    """Where the channel page's "Capture screenshot" keeps its frame: one file per channel in
    the SCREENSHOTS folder, replaced by each new capture. Health check retention never
    touches it - that prunes the files ChannelTest rows name, and no row names this one - so
    it goes only when its channel is deleted (dev/changelog/1160)."""
    return os.path.join(image_dir(cfg, SCREENSHOTS), f'manual-ch{int(channel_id)}.jpg')


def manual_screenshot_paths(cfg: dict, channel_ids) -> list:
    """manual_screenshot_path() of each of `channel_ids` that has one, for a delete to unlink
    once it has committed. Read before the channel rows go - the column is what says a file
    exists. One query for the whole list."""
    from .database import Channel
    ids = list(channel_ids)
    if not ids:
        return []
    rows = (Channel.query.with_entities(Channel.id)
            .filter(Channel.id.in_(ids), Channel.screenshot_captured_at.isnot(None)).all())
    return [manual_screenshot_path(cfg, cid) for (cid,) in rows]


def configured_write_dirs(cfg: dict, capture_log_dir: str = None) -> list:
    """[(path, role)] for every directory this install will write into, in a fixed order.

    A directory belonging to a feature that is switched off is left out: an unwritable
    folder nobody will use is not a problem, and reporting one is the false alarm the
    container's old startup check raised. When two roles share one path the first wins,
    because the standing alert is keyed on the path.

    `capture_log_dir` is the caller's resolved app.config['CAPTURE_LOG_DIR'] - the one
    value here create_app() resolves rather than a config read - and is skipped when None.
    """
    from .config import db_backup_dir, resolve_app_path
    from .config_backup import get_backup_dir

    rec = cfg.get('recording', {})
    ct = cfg.get('channel_testing', {})
    candidates = [(rec.get('dvr_output_dir'), DVR_DIR_ROLE)]
    mc = rec.get('move_on_complete', {}) or {}
    if mc.get('enabled') and mc.get('destination'):
        candidates.append((mc['destination'], MOVE_DEST_ROLE))
    thumb = rec.get('live_thumbnail', {}) or {}
    if thumb.get('enabled', True):
        candidates.append((image_dir(cfg, THUMBNAILS), LIVE_THUMBNAIL_ROLE))
        # Same switch, because the poster frame is the other half of "keep an image of a
        # recording" and is captured in the same moment, from the same segment files.
        candidates.append((image_dir(cfg, POSTER_FRAMES), POSTER_FRAME_ROLE))
    if ct.get('screenshots_enabled', True):
        candidates.append((image_dir(cfg, SCREENSHOTS), SCREENSHOT_ROLE))
    if ct.get('capture_scratch_dir'):
        candidates.append((ct['capture_scratch_dir'], SCRATCH_ROLE))
    if (cfg.get('preview', {}) or {}).get('dir'):
        candidates.append((cfg['preview']['dir'], PREVIEW_ROLE))
    feed = (cfg.get('integrations', {}) or {}).get('output_feed', {}) or {}
    if feed.get('enabled') and feed.get('rewind') and feed.get('rewind_dir'):
        candidates.append((resolve_app_path(str(feed['rewind_dir'])), REWIND_ROLE))
    if capture_log_dir:
        candidates.append((capture_log_dir, CAPTURE_LOG_ROLE))
    if (rec.get('logo_cache', {}) or {}).get('enabled'):
        candidates.append((image_dir(cfg, LOGOS), LOGO_CACHE_ROLE))
    # Gated on the global sidecar switch: the poster only ever reaches a library through
    # the sidecar, and a profile can turn that on by itself, but the standing alert is for
    # an install that has opted in rather than one that never asked for the feature.
    sidecar_on = bool((rec.get('metadata_sidecar', {}) or {}).get('enabled'))
    if sidecar_on:
        candidates.append((image_dir(cfg, POSTERS), PROFILE_POSTER_ROLE))
    # The download switch, and a use for what it downloads: a recording's poster reaches a library
    # only through the sidecar, and a team's badge only the output feed's waiting screen.
    from .output_feed import feed_config, is_enabled
    feed_on = is_enabled(feed_config(cfg))
    if (sidecar_on or feed_on) and (cfg.get('sports_data', {}) or {}).get('download_images', True):
        candidates.append((image_dir(cfg, SPORTS_IMAGES), SPORTS_IMAGE_ROLE))
    if feed_on:
        candidates.append((image_dir(cfg, SPORTS_SCREENS), SPORTS_SCREEN_ROLE))
    from .player_api import is_enabled as player_api_enabled
    if player_api_enabled(cfg):
        from .player_app import dir_for
        candidates.append((dir_for(cfg), PLAYER_APP_ROLE))
    candidates.append((db_backup_dir(cfg), DB_BACKUP_ROLE))
    candidates.append((get_backup_dir(cfg), CONFIG_BACKUP_ROLE))

    seen = set()
    out = []
    for path, role in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        out.append((path, role))
    return out


def report_storage_path(path, probe, role):
    """Log the transition on `path` and move its standing alert along with it.

    Gated on log_dir_outcome_change's own transition memory, which is what keeps this
    free on the hot path: the sidebar's disk readout runs every 15s per open browser tab,
    and the alert must be one standing row per path rather than one row per poll.
    `role` None means an arbitrary path somebody asked about, which is logged only.
    """
    from .alerts import update_storage_path_alert
    what = role.what if role else 'Disk usage for'
    if log_dir_outcome_change(path, probe, what) and role is not None:
        update_storage_path_alert(path, probe, role.what, role.consequence)


def sweep_write_dirs(cfg: dict, capture_log_dir: str = None) -> list:
    """Probe every configured write directory and report each one. [(path, role, probe)].

    Every path gets the same writability probe the disk readout reports for the DVR
    directory, so the two reporters can never disagree about one path and flap its alert.
    """
    results = []
    for path, role in configured_write_dirs(cfg, capture_log_dir):
        probe = probe_writable_dir(path)
        report_storage_path(path, probe, role)
        results.append((path, role, probe))
    clear_unconfigured_path_alerts(cfg, capture_log_dir)
    return results


def clear_unconfigured_path_alerts(cfg: dict, capture_log_dir: str = None) -> list:
    """Take down the standing alert of every path that is no longer a configured write
    directory, and return those paths.

    A path's alert clears when a probe of that path answers, and nothing probes a path once
    the settings have moved off it or switched its feature off - so its alert stood in
    Active alerts forever, promising to clear itself over a folder the app no longer uses
    (dev/changelog/1361). No stat() here, only config against the open rows, so a settings
    save can call it inline. Never raises: a save that already landed must not fail on it.
    """
    from flask import has_app_context
    from . import db
    from .alerts import STORAGE_PATH_UNUSABLE, mark_cleared
    from .database import Alert
    from .db_utils import retry_on_locked
    from .fs_utils import forget_dir_outcome

    if not has_app_context():
        return []
    configured = {path for path, _role in configured_write_dirs(cfg, capture_log_dir)}

    @retry_on_locked()
    def _clear_and_commit():
        rows = [a for a in Alert.query.filter_by(alert_type=STORAGE_PATH_UNUSABLE,
                                                 dismissed_at=None)
                if a.source not in configured]
        paths = [a.source for a in rows]
        if mark_cleared(rows):
            db.session.commit()
        return paths

    try:
        cleared = _clear_and_commit()
    except Exception:
        log.exception('Could not clear storage-path alerts for unconfigured folders')
        return []
    for path in cleared:
        forget_dir_outcome(path)
        log.info('Storage-path alert for %s cleared: it is no longer a configured folder', path)
    return cleared
