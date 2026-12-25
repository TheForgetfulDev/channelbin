import logging
import os
import threading
import time

from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from ..config import config_default, load_config
from ..config_backup import get_backup_dir
from ..db_utils import wal_size_bytes
from ..fs_utils import (DirProbe, PATH_MISSING, PATH_OK, PATH_UNREACHABLE,
                        classify_oserror, probe_dir, probe_writable_dir)
# Re-exported: the dashboard, the HA API and Readiness import the roles from here.
from ..storage_dirs import (DVR_DIR_ROLE, MOVE_DEST_ROLE, images_root,  # noqa: F401
                            report_storage_path)
from ..json_numbers import is_whole

system_bp = Blueprint('system', __name__)
log = logging.getLogger(__name__)


def _dir_size(path):
    """Return total bytes used by all files directly in `path` (non-recursive for speed)."""
    if not path or not os.path.isdir(path):
        return None
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        return None
    return total


def _dir_size_recursive(path):
    """Return total bytes used by all files under `path` (recursive)."""
    if not path or not os.path.isdir(path):
        return None
    total = 0
    try:
        for dirpath, _dirnames, filenames in os.walk(path):
            for fname in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, fname))
                except OSError:
                    pass
    except OSError:
        return None
    return total


def disk_limits(cfg=None):
    """(amber, red): the percent used at which every disk readout turns amber, then red.

    One pair for every surface that colors a disk: Home's Disk free tile, the Maintenance
    meter, the readiness row and the top bar's chip and System numbers (dev/changelog/1244,
    2257). A person sets them under Settings > Display; the route refuses a pair that is not
    1-99 with amber under red, and a hand-edited config.yaml that breaks that gets the
    defaults rather than a readout that is never or always red."""
    if cfg is None:
        cfg = load_config()
    shown = cfg.get('display') or {}
    amber, red = shown.get('disk_amber_percent'), shown.get('disk_red_percent')
    if amber is None and red is None:
        amber, red = config_default('display.disk_amber_percent'), config_default('display.disk_red_percent')
    elif not _limits_ok(amber, red):
        log.warning('Disk color thresholds %r / %r are not usable; using the defaults', amber, red)
        amber, red = config_default('display.disk_amber_percent'), config_default('display.disk_red_percent')
    return amber, red


def _limits_ok(amber, red):
    return (all(is_whole(v) and 1 <= v <= 99 for v in (amber, red))
            and amber < red)


def disk_limits_problem(amber, red):
    """The sentence a settings save refuses a pair with, or None when the pair is usable."""
    for v in (amber, red):
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 99:
            return 'Each disk threshold is a whole percent from 1 to 99'
    if amber >= red:
        return f'Amber ({amber}%) must come before red ({red}%)'
    return None


def disk_limits_text(limits):
    """The words every disk tooltip says its colors in."""
    amber, red = limits
    return f'Amber at {amber}% used, red at {red}%.'


def disk_used_pct(total, free):
    """Whole-number percent used, or None when the filesystem gave no answer."""
    if not total or free is None:
        return None
    return round((total - free) / total * 100)


def disk_level(used_pct, limits=None):
    """'ok' / 'warn' / 'bad' for a percent used, None for no answer. The one judgment every
    disk readout colors by; `limits` is disk_limits(), read once per request by the caller."""
    if used_pct is None:
        return None
    amber, red = limits if limits is not None else disk_limits()
    if used_pct >= red:
        return 'bad'
    if used_pct >= amber:
        return 'warn'
    return 'ok'


def _disk_bytes(path, role=None):
    """(total, free) bytes for the filesystem holding `path`, or (None, None).

    The one statvfs in this file. Both the sidebar's rounded-GB readout and the
    Maintenance page's meter read it, so a mount that reports oddly reports the
    same way on both surfaces rather than in two spellings.

    (None, None) means "no honest answer available" - the surfaces draw no meter
    rather than a wrong one. It never means zero, and it is never another
    filesystem's numbers wearing this path's label.

    `role` is one of the app/storage_dirs.py StorageRole constants when `path` is a directory the
    user configured for storage, which is what earns it a standing alert on top of the
    log line. Omitted, this answers about an arbitrary path and stays a log line only.
    """
    if not path:
        return None, None
    # Walk up to the nearest existing ancestor (handles uncreated subdirs), but ONLY
    # past components that are genuinely absent - an uncreated subdir sits on the same
    # filesystem as its parent, so the parent's numbers answer the question. An
    # UNREACHABLE component does not: a mount point's parent is by definition a
    # different filesystem. A stale /dvr used to answer False to os.path.exists(), so
    # the walk climbed to / and reported the ROOT filesystem's numbers under the /dvr
    # label - a confidently wrong figure, which principle 1 ranks below no figure at
    # all (dev/changelog/723).
    candidate = path
    while True:
        probe = probe_dir(candidate)
        if probe.outcome == PATH_UNREACHABLE:
            report_storage_path(path, probe, role)
            return None, None
        if probe.outcome != PATH_MISSING:
            # OK, or present-but-not-a-directory/not-readable: statvfs answers about the
            # filesystem either way, and the try below catches it when it does not.
            break
        parent = os.path.dirname(candidate)
        if parent == candidate:
            return None, None
        candidate = parent
    try:
        usage = os.statvfs(candidate)
    except OSError as exc:
        report_storage_path(path, classify_oserror(exc), role)
        return None, None
    # A configured directory is judged on whether it can be written to, not only on whether
    # it answers: that is the probe storage_dirs.sweep_write_dirs() reports for the same
    # path, and two reporters with different answers would flap one alert every poll.
    report_storage_path(path, probe_writable_dir(path) if role is not None
                        else DirProbe(PATH_OK, None, None), role)
    return usage.f_blocks * usage.f_frsize, usage.f_bavail * usage.f_frsize


def _disk_info(path, role, limits):
    total, free = _disk_bytes(path, role)
    if total is None:
        return None
    used = total - free
    return {
        'path': path,
        'free_gb': round(free / 1073741824, 1),
        'used_gb': round(used / 1073741824, 1),
        'total_gb': round(total / 1073741824, 1),
        'percent_used': round(used / total * 100, 1) if total else 0,
        # Judged here, so the top bar colors by the one pair and carries no numbers of its own.
        'level': disk_level(disk_used_pct(total, free), limits),
    }


def _system_stats_dict():
    try:
        import psutil
        cpu = psutil.cpu_percent(interval=0.1)
        mem = psutil.virtual_memory()
        mem_info = {
            'percent': round(mem.percent, 1),
            'used_gb': round(mem.used / 1073741824, 1),
            'total_gb': round(mem.total / 1073741824, 1),
        }
    except ImportError:
        cpu = None
        mem_info = None

    cfg = load_config()
    dvr_dir = cfg['recording']['dvr_output_dir']
    mc = cfg['recording'].get('move_on_complete', {})

    limits = disk_limits(cfg)
    disk_dvr = _disk_info(dvr_dir, DVR_DIR_ROLE, limits)

    disk_complete = None
    same_drive = True
    move_dest = mc.get('destination') if mc.get('enabled') else None
    if move_dest:
        dest = mc['destination']
        # Probed unconditionally rather than behind os.path.exists(dest), which is the
        # error-swallowing predicate app/fs_utils.py exists to replace: a stale mount
        # answers False there, so the destination used to be skipped entirely - no
        # meter, no log line and no alert for the one storage path most likely to be a
        # NAS (dev/changelog/868). _disk_bytes() already walks up past a merely
        # uncreated destination to the filesystem it will be created on.
        disk_complete = _disk_info(dest, MOVE_DEST_ROLE, limits)
        if disk_dvr and disk_complete:
            try:
                same_drive = os.stat(dvr_dir).st_dev == os.stat(dest).st_dev
            except OSError:
                same_drive = True

    stats = {
        'cpu_percent': cpu,
        'memory': mem_info,
        'disk_dvr': disk_dvr,
        'disk_complete': disk_complete if not same_drive else None,
        'same_drive': same_drive,
        'disk_limits_text': disk_limits_text(limits),
        # A folder that could not be read, named, so a reader can say so instead of keeping
        # the last numbers or taking a missing second disk for "the same drive".
        'disk_dvr_unread': dvr_dir if disk_dvr is None else None,
        'disk_complete_unread': move_dest if move_dest and disk_complete is None else None,
    }
    with _last_stats_lock:
        _last_stats.update(at=time.monotonic(), value=stats)
    return stats


#: The last stats any poll measured, so a page's first paint can show them instead of
#: dashes until its own first poll answers (dev/changelog/1292). Measuring them in the
#: context processor would cost every page the 0.1 s CPU sample.
_last_stats: dict = {}
_last_stats_lock = threading.Lock()
#: How old a measurement may be and still be drawn: two of the default 15 s polls.
LAST_STATS_MAX_AGE = 30


def cached_system_stats():
    """The last measured stats if they are fresh, otherwise None. Never measures."""
    with _last_stats_lock:
        cached = dict(_last_stats)
    if cached.get('at') is not None and time.monotonic() - cached['at'] < LAST_STATS_MAX_AGE:
        return cached['value']
    return None


@system_bp.route('/maintenance')
def maintenance():
    """The operational panels that used to sit at the bottom of Settings.

    DESIGN.md 7 ruled them off that page and DESIGN.md 16 settles the page they
    landed on: named Maintenance, second to last in the nav, cards ordered
    Storage, Index, Backup, Service. Rollout: dev/changelog/444.

    Everything the page displays arrives by fetch; the only server-rendered data
    is the backup schedule, which is config rather than measurement.
    """
    cfg = load_config()
    backup_cfg = cfg.get('config_backup', {})
    return render_template(
        'maintenance.html',
        backup_hour=backup_cfg.get('backup_hour_et', 1),
        backup_enabled=backup_cfg.get('enabled', True),
        is_docker=bool(os.environ.get('CHANNELBIN_DOCKER')),
    )


@system_bp.route('/system')
def system_page():
    """The System page opens on its first tab. Each tab keeps the address it had as a page of
    its own (templates/_system_tabs.html, dev/changelog/1965)."""
    return redirect(url_for('system.readiness_page'))


@system_bp.route('/readiness')
def readiness_page():
    """The Readiness check, on a page of its own: "can this install record?" is not
    maintenance, and a new user looking for it would not look there (dev/changelog/1366).

    Renders nothing but the shell. The checks, the verdict and the capability rows all
    arrive from /api/readiness, whose three expensive checks wait to be asked.
    """
    return render_template('readiness.html')


@system_bp.route('/api/system/stats')
def system_stats():
    return jsonify(**_system_stats_dict())


@system_bp.route('/api/system/tools')
def system_tools():
    """The resolved ffmpeg/ffprobe and what that ffmpeg build includes, for the Maintenance
    page's External tools card.

    Deliberately its own endpoint rather than a few more keys on /api/system/stats above:
    that one is polled every 15 seconds by every open browser tab, and answering this
    question costs four process spawns. app/toolchain.py caches them process-wide, so this
    route is a dict read after the first call - but hanging it off a poll would still be
    writing down "spawn ffmpeg on a timer" as the design.
    """
    from ..toolchain import describe_capabilities, describe_tools, missing_tools
    tools = describe_tools()
    return jsonify(tools=tools, missing=missing_tools(tools),
                   capabilities=describe_capabilities(tools['ffmpeg']))


@system_bp.route('/api/system/storage-details')
def storage_details():
    cfg = load_config()
    db_path = cfg['database']['path']
    dvr_dir = cfg['recording']['dvr_output_dir']
    images_dir = images_root(cfg)
    backup_dir = get_backup_dir()

    # The whole database is dvr.db plus its -wal: on a new install nearly everything is still
    # in the write-ahead log, and dvr.db alone read "4.0 KB" beside 1,844 programs
    # (dev/docs/BUGS.md 2026-10-26 09:35:01 AM). The -wal share is sent on its own so the
    # row can say it.
    db_bytes = None
    db_wal_bytes = None
    if db_path and os.path.isfile(db_path):
        try:
            main_bytes = os.path.getsize(db_path)
        except OSError:
            main_bytes = None
        if main_bytes is not None:
            db_wal_bytes = wal_size_bytes(db_path)
            db_bytes = main_bytes + db_wal_bytes

    dvr_bytes = None
    dvr_file_count = None
    if dvr_dir and os.path.isdir(dvr_dir):
        total = 0
        count = 0
        try:
            with os.scandir(dvr_dir) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat().st_size
                            count += 1
                    except OSError:
                        pass
        except OSError:
            pass
        dvr_bytes = total
        dvr_file_count = count

    images_bytes = _dir_size_recursive(images_dir)
    backup_bytes = _dir_size(backup_dir)

    # What the directory totals above cannot say: how much room is left. Sent in
    # bytes rather than the sidebar's rounded GB so the meter and the "free of
    # total" line are the same number the rest of this payload is measured in.
    # Both are null when the path has no existing ancestor (an unmounted /dvr),
    # and the page draws no meter rather than a meter reading zero.
    disk_total, disk_free = _disk_bytes(dvr_dir, DVR_DIR_ROLE)
    used_pct = disk_used_pct(disk_total, disk_free)

    return jsonify(
        db_bytes=db_bytes,
        db_wal_bytes=db_wal_bytes,
        db_path=db_path,
        dvr_dir=dvr_dir,
        dvr_bytes=dvr_bytes,
        dvr_file_count=dvr_file_count,
        images_dir=images_dir,
        images_bytes=images_bytes,
        backup_dir=backup_dir,
        backup_bytes=backup_bytes,
        disk_total=disk_total,
        disk_free=disk_free,
        # Judged here, so the meter colors by the same thresholds as the dashboard tile and
        # the readiness row rather than carrying a third copy of the numbers.
        disk_used_pct=used_pct,
        disk_level=disk_level(used_pct, disk_limits(cfg)),
    )


@system_bp.route('/api/readiness')
def readiness_report():
    """Every readiness check, the capabilities behind them and the verdict.

    A GET that evaluates only the cheap checks: the three that cost a process, a provider
    connection or a real message report "not run yet" until somebody asks for them through
    the route below. That is the rule the whole feature is built on - nothing expensive
    happens because a page was opened (`dev/changelog/950`).
    """
    from ..readiness import evaluate
    return jsonify(success=True, **evaluate())


@system_bp.route('/api/readiness/run', methods=['POST'])
def readiness_run():
    """Run one on-demand check now, or every one that has not been asked for yet."""
    from ..readiness import CHECKS_BY_ID, ON_DEMAND, evaluate, pending_ondemand_ids, run_check
    data = request.get_json(silent=True) or {}
    check_id = data.get('check')
    if check_id is None:
        payload = None
        for pending in pending_ondemand_ids():
            payload = run_check(pending)
        return jsonify(success=True, **(payload or evaluate()))
    # A list or dict body value is unhashable; it is an unknown check, not a 500.
    check = CHECKS_BY_ID.get(check_id) if isinstance(check_id, str) else None
    if check is None:
        return jsonify({'error': f'Unknown check "{check_id}"'}), 404
    if check.cost != ON_DEMAND:
        return jsonify({'error': f'"{check.label}" runs on every load and is not asked for'}), 400
    return jsonify(success=True, **run_check(check_id))


@system_bp.route('/api/readiness/ignore', methods=['POST'])
def readiness_ignore():
    """Silence or un-silence one check.

    Checked here rather than in the template: a check the page draws no Ignore button for
    is still a route somebody can POST to, and CLAUDE.md puts enforcement server-side.
    """
    from ..readiness import evaluate, set_check_ignored
    data = request.get_json(silent=True) or {}
    check_id = data.get('check')
    ignored = bool(data.get('ignored'))
    if not isinstance(check_id, str):
        return jsonify({'error': f'Unknown check "{check_id}"'}), 404
    try:
        set_check_ignored(check_id, ignored)
    except KeyError:
        return jsonify({'error': f'Unknown check "{check_id}"'}), 404
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(success=True, **evaluate())
