"""The Readiness check: one place that answers "is this install set up correctly", and says
what it tested and what it found for every part of that answer.

The app already knew almost all of this - the toolchain card, the storage alert, each
account's status, the guide-group invariant, the search-index state, the notification
services - but it was scattered across Maintenance, Alerts and the Dashboard, so the person
who had to piece it together was the user. This is product principle 1 applied to setup:
bring forward what is normally hidden, and name the reason. Design record:
`dev/mockups/40-readiness.html`, `dev/changelog/945`, `948`, `950`.

**The registry is the design.** A check is one CHECKS entry - what area it belongs to, what
it claims, the noun it reads as inside a sentence, what it costs to run, what breaks without
it, how it is fixed, and whether the user is allowed to silence it. Adding a check is one
entry; nothing else in the app changes. CAPABILITIES is a second, tiny registry naming which
checks stand behind each thing a person might want to do, so one broken check surfaces in
every place it actually matters rather than as a line item nobody can price.

**Three rules this module exists to keep:**

* **Nothing expensive happens because someone looked at the page.** The ON_DEMAND checks
  spawn a process, log in to a provider or send a real message, and no page render, poll
  or nav summary ever runs one. They run when asked - and the two GPU-related lines also
  when something a person did makes the answer due: a settings save that turns the GPU
  encoder on or moves its device, a startup with it on, and every conversion's own GPU
  trial (`refresh_gpu_checks`, `record_gpu_trial`, dev/changelog/1127). An on-demand check
  nobody has run reports NOT_RUN and never borrows the verdict it would have had.
* **A check that could not answer is never rendered as a pass.** UNKNOWN outranks READY and
  drags its capability down with it; NOT_RUN deliberately does not, or the whole card would
  be grey on every load, which is the opposite of the rule above.
* **No hidden I/O.** Every check is a pure function of a Context built once per evaluation
  with a fixed number of queries, so the payload costs the same on an install with four
  channels and one with 136,130 (`tests/test_scaling_pages.py`).

**Silencing.** A check the user has told the app not to care about stops counting toward the
verdict and the nav counts, and is drawn dimmed - never hidden, and never with its real state
replaced. Which checks may be silenced is a registry flag rather than a blanket right,
because "I do not want notifications" is a preference and "ffmpeg is missing" is not: a page
that lets you silence the second one is a page that lies. An ignore persists until it is
removed; it does not self-clear when the check starts passing (both deliberate,
`dev/changelog/950`).

Storing it in `UserPref` rather than localStorage is the same rule every other piece of UI
config follows (`DESIGN.md` 3.11): the answer is the user's, so it follows them across
browsers.
"""
import logging
import os
import threading
from collections import namedtuple
from datetime import datetime, timedelta

from .fmt_utils import counted, fmt_bytes, plural
from .toolchain import CONSEQUENCE
from .tz_utils import ago as _ago

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# The states
# ─────────────────────────────────────────────────────────────────────────────
#: Checked, and it is fine.
READY = 'ready'
#: It works for now, but needs fixing.
ATTENTION = 'attention'
#: Something is broken right now.
PROBLEM = 'problem'
#: The check itself could not run. Never a pass - see the module docstring.
UNKNOWN = 'unknown'
#: There is nothing on this install for this check to look at.
NOTHING = 'nothing'
#: Costs real work, and nobody has asked for it yet.
NOT_RUN = 'not_run'

#: Every state, in the order a verdict takes its color from. Callers branch over this
#: explicitly; a trailing `else` here is what lets the next state added render as something
#: it is not (CLAUDE.md's status-enum rule). `checking` is deliberately absent - it is a
#: client-side transient while a run is in flight and is never stored or returned.
STATUSES = (READY, ATTENTION, PROBLEM, UNKNOWN, NOTHING, NOT_RUN)

#: How each state is written in the report. duplicated from static/js/readiness.js::STATUS -
#: the card needs its labels client-side for the `checking` transient the server never sends;
#: tests/test_readiness.py::ReportTests fails when the two disagree.
STATUS_LABELS = {
    READY: 'Ready',
    UNKNOWN: 'Could not check',
    ATTENTION: 'Attention',
    PROBLEM: 'Problem',
    NOTHING: 'Nothing to check',
    NOT_RUN: 'Not run yet',
}

#: What a check costs to answer. CHEAP runs on every evaluation; ON_DEMAND waits to be asked.
CHEAP = 'cheap'
ON_DEMAND = 'ondemand'

# ─────────────────────────────────────────────────────────────────────────────
# A capability's own state
# ─────────────────────────────────────────────────────────────────────────────
CAN = 'can'              # every check behind it is ready
CANNOT = 'cannot'        # at least one is a problem
DEGRADED = 'degraded'    # at least one needs attention
CAP_UNKNOWN = 'unknown'  # at least one could not be checked
NOT_SET_UP = 'none'      # at least one has nothing to look at yet

#: A capability's answer as the report writes it.
CAP_REPORT_WORD = {CAN: 'YES', CANNOT: 'NO', DEGRADED: 'PARTLY', CAP_UNKNOWN: 'UNKNOWN',
                   NOT_SET_UP: 'NOT SET UP'}

#: The mark drawn in the capability row's icon tile (a registry meaning, app/icons.py); the
#: tile's color comes from the state in static/js/readiness.js.
CAP_MARK = {CAN: 'ok', CANNOT: 'failed', DEGRADED: 'warning', CAP_UNKNOWN: 'unknown',
            NOT_SET_UP: 'not-set-up'}

#: Areas exist as the registry's own organization and as the grouping in the copied report.
#: The page itself does not draw them - the capability list replaced that framing.
AREAS = (
    ('machine', 'This machine'),
    ('provider', 'Your provider'),
    ('content', 'What you will record'),
    ('told', 'Being told'),
)

#: The UserPref key holding the silenced check ids, as a JSON list.
IGNORED_PREF_KEY = 'readiness_ignored'

# ─────────────────────────────────────────────────────────────────────────────
# Registry shapes
# ─────────────────────────────────────────────────────────────────────────────
#: One check. `run` takes a Context and returns a Result.
#:
#: `short` is the check read as a noun ("the recording folder"), used only inside the
#: capability's reason sentence - a `label` is the check's own claim ("The recording folder
#: works"), which is right beside a state pill and wrong in the middle of a sentence.
#: `without` is what stops working, and it is what the verdict's second line quotes.
#:
#: `advisory` means shown but never counted toward the headline or the Readiness nav badge:
#: its row and its capability row still carry the real state, and a green verdict names it in
#: its second line. For a check that is a nudge rather than a claim about whether the install
#: works - an unread error is on the Alerts page already, with its own nav badge, so a second
#: badge for it is one alarm counted twice (dev/changelog/1039).
#:
#: `setup` is how to set the thing up, for a check that can find NOTHING because the user has
#: not set it up yet rather than because the install has nothing of the kind. A NOTHING row
#: that carries one also offers its link; one without stays a plain statement
#: (dev/changelog/1271).
Check = namedtuple('Check',
                   'id area label short cost without link ignorable run note advisory setup')
Check.__new__.__defaults__ = (None, False, None, None, False, None)

#: Where a check is fixed when it cannot be fixed in place. `endpoint` is resolved through
#: url_for at evaluation time, so a renamed view function fails the test suite rather than
#: shipping a dead button (the Jinja-hazard rule, applied to a JSON payload). `q` is the
#: Settings search the link opens with, so it lands on the setting the check is about rather
#: than the top of the page (dev/changelog/1367); `tests/test_setup_steps.py` holds every one
#: to finding a row there.
Link = namedtuple('Link', 'label endpoint q')
Link.__new__.__defaults__ = (None,)

#: What one check found. `action` is the one-click fix, present only when there genuinely is
#: one. Act in place where it is one click, and send the user to the page that owns it
#: otherwise - never both on the same row (dev/changelog/950).
Result = namedtuple('Result', 'status tested found action detail')
Result.__new__.__defaults__ = (None, None)

#: A one-click fix: a label and the URLs to POST, in order. `accounts` ({id, name} each) makes
#: it a sync queue start, which the page confirms first and posts those ids with: several
#: accounts are one request, because a sync refuses to overlap another (app/sync_queue.py).
Action = namedtuple('Action', 'label urls accounts', defaults=(None,))


def _cap(*ids):
    return tuple(ids)


# ─────────────────────────────────────────────────────────────────────────────
# The context: every fact the checks read, gathered once
# ─────────────────────────────────────────────────────────────────────────────
#: How long the guide's entry count is kept when no write to the guide has made it old.
EPG_TOTAL_KEPT_SECONDS = 600


class Context:
    """Everything the checks need, fetched once with a fixed number of queries.

    Built per evaluation rather than per check, which is the whole reason the payload does
    not scale with row count: a check is arithmetic over attributes of this object and
    reaches neither the disk nor the database on its own.
    """

    def __init__(self, pseudonymize=False):
        from flask import current_app
        from sqlalchemy import func
        from . import db
        from .channel_groups import guide_groups_missing_recording_member
        from .config import load_config
        from .database import (Account, Alert, Channel, ChannelGroup, ChannelTest,
                               ChannelGroupMember, EPGEntry)
        from .fs_utils import (filesystem_type, is_network_filesystem, probe_dir,
                               probe_writable_dir)
        from .search_index import readiness_map, SEARCH_INDEX_CHANNELS, SEARCH_INDEX_NAMES
        from .storage_dirs import IMAGE_ROLES, configured_write_dirs
        from .toolchain import describe_tools
        from .tz_utils import get_display_tz_name
        # _disk_bytes lives in the route module because the sidebar meter and the
        # Maintenance card were its only readers. Imported here rather than at module
        # scope so app/ does not import app/routes/ at import time; it is the canonical
        # owner of this statvfs and of the standing storage alert that rides on it, and a
        # second spelling here would be a second answer to "is the DVR folder usable".
        from .routes.system import _disk_bytes, DVR_DIR_ROLE

        self.pseudonymize = pseudonymize
        self.now = datetime.utcnow()
        self.cfg = load_config()
        rec_cfg = self.cfg['recording']
        sync_cfg = self.cfg.get('sync', {})

        self.tools = describe_tools()
        self.dvr_dir = rec_cfg['dvr_output_dir']
        self.dvr_probe = probe_dir(self.dvr_dir)
        self.dvr_write_probe = probe_writable_dir(self.dvr_dir)
        # Probed here and never reported: the standing alerts belong to the disk readout and
        # the storage_dirs_check job, and a page load moving an alert would be a third
        # writer. A fixed handful of stat() calls, however many rows the install has.
        # Split in two so each folder is probed once and answers for one check: the image
        # folders stand behind screenshots, and a broken backup folder must not block those
        # (dev/changelog/1366).
        probed = [(path, role, probe_writable_dir(path))
                  for path, role in configured_write_dirs(
                      self.cfg, current_app.config.get('CAPTURE_LOG_DIR'))
                  if path != self.dvr_dir]
        self.image_dirs = [row for row in probed if row[1] in IMAGE_ROLES]
        self.write_dirs = [row for row in probed if row[1] not in IMAGE_ROLES]
        self.disk_total, self.disk_free = _disk_bytes(self.dvr_dir, DVR_DIR_ROLE)

        self.db_path = self.cfg['database']['path']
        self.db_fs = filesystem_type(self.db_path)
        self.db_on_network = is_network_filesystem(self.db_fs)
        self.db_writable, self.db_write_error = _probe_db_write()

        self.tz_name = get_display_tz_name()
        self.secret_key_set = bool(current_app.config.get('SECRET_KEY'))
        # A fixed number of queries when the feed is on, none when it is off.
        from .output_feed import readiness_facts
        self.feed = readiness_facts(self.cfg)
        # One query while "Let ChannelBin TV apps connect" is on, none while it is off.
        from . import player_api
        self.player = player_api.facts(self.cfg)
        # The public port and which services answer on it: config and memory, no query.
        from . import public_listener
        self.public = {'port': public_listener.public_port(self.cfg),
                       'url': public_listener.public_url(self.cfg),
                       'listener': public_listener.status(),
                       'services': public_listener.public_services(self.cfg),
                       'services_on': {
                           public_listener.SERVICE_OUTPUT_FEED: bool(self.feed['enabled']),
                           public_listener.SERVICE_MCP: bool(
                               ((self.cfg.get('integrations') or {}).get('mcp') or {})
                               .get('enabled')),
                           public_listener.SERVICE_PLAYER_API: bool(
                               self.feed['enabled'] and
                               ((self.cfg.get('integrations') or {}).get('player_api') or {})
                               .get('enabled'))}}
        self.auth_cfg = current_app.config.get('AUTH') or {}
        # The policy this process runs and what each port has heard: memory only.
        from . import proxy_trust
        self.proxy_policy = proxy_trust.wired(current_app)
        self.proxy_seen = {port: proxy_trust.seen(port) for port in proxy_trust.PORTS}
        self.docker = bool(os.environ.get('CHANNELBIN_DOCKER'))

        self.scheduler_jobs = None
        from .scheduler import get_scheduler, scheduler_is_live
        scheduler = get_scheduler()
        # Two facts, because they can disagree: `running` is a flag only a clean shutdown
        # clears, so it stays True after the loop thread has died (dev/changelog/1114).
        self.scheduler_running = bool(scheduler and scheduler.running)
        self.scheduler_thread_alive = scheduler_is_live()
        if self.scheduler_running:
            try:
                self.scheduler_jobs = len(scheduler.get_jobs())
            except Exception as exc:                      # pragma: no cover - defensive
                log.warning('readiness: could not list scheduler jobs: %s', exc)

        self.accounts = Account.query.order_by(Account.name).all()
        from .sync_queue import status as sync_queue_status
        self.sync_queue = sync_queue_status()
        self.default_sync_interval = sync_cfg.get('sync_interval_hours', 12)

        # Counting 1.8 million entries is a walk of a whole index, and the guide only changes
        # at an import (app/kept_facts.py). The horizon is one index lookup, read every time.
        from . import kept_facts
        self.epg_total = kept_facts.kept(
            'epg_total', lambda: db.session.query(func.count(EPGEntry.id)).scalar() or 0,
            reads=('epg_entries',), max_age=EPG_TOTAL_KEPT_SECONDS)
        self.epg_horizon = db.session.query(func.max(EPGEntry.stop_time)).scalar()

        # One per provider channel that is its own guide row; group rows are counted beside it.
        from .channel_groups import own_guide_row_expr
        self.guide_channels = (db.session.query(func.count(Channel.id))
                               .filter(own_guide_row_expr()).scalar() or 0)
        self.broken_guide_groups, self.guide_groups = guide_groups_missing_recording_member()

        member_ids = [row[0] for row in
                      db.session.query(ChannelGroupMember.channel_id)
                      .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
                      .filter(ChannelGroup.in_guide.is_(True),
                              ChannelGroupMember.recording_enabled.is_(True))
                      .distinct().all()]
        self.recording_members = len(member_ids)
        self.tested_members = 0
        if member_ids:
            self.tested_members = (db.session.query(
                func.count(func.distinct(ChannelTest.channel_id)))
                .filter(ChannelTest.channel_id.in_(member_ids)).scalar() or 0)

        readiness = readiness_map()
        self.index_channels = readiness[(SEARCH_INDEX_CHANNELS,)]
        self.index_programs = readiness[SEARCH_INDEX_NAMES]

        notif = self.cfg.get('notifications', {})
        services = notif.get('services', {}) or {}
        self.notify_enabled = sorted(name for name, svc in services.items()
                                     if isinstance(svc, dict) and svc.get('enabled'))

        # The same filter as the Alerts page's unread count and the Alerts nav badge: an
        # alert the user has already read is not one they can still miss, and counting it
        # turned this card red while the Alerts page said nothing was waiting
        # (dev/docs/BUGS.md 2026-09-19 @ 12:43:36 AM).
        rows = (db.session.query(Alert.severity, func.count(Alert.id))
                .filter(Alert.read_at.is_(None), Alert.dismissed_at.is_(None))
                .group_by(Alert.severity).all())
        self.unread_alerts = {sev: n for sev, n in rows}


def _account_name(ctx, account):
    """How a finding names an account. Every name a user chose goes through one of these
    two, never `.name` directly: the support bundle evaluates with pseudonymize=True, and a
    name written straight into a finding would ship verbatim (dev/changelog/1010)."""
    return f'account {account.id}' if ctx.pseudonymize else account.name


def _group_name(ctx, group):
    return f'merged channel {group.id}' if ctx.pseudonymize else group.name


#: A user_prefs key nothing else uses; the probe's INSERT is always rolled back.
_DB_WRITE_PROBE_KEY = '_readiness_write_probe'


def _probe_db_write():
    """(writable, why not) for the live database, without writing anything that lasts.

    An INSERT into a real table inside a SAVEPOINT that is rolled back: it takes the same
    write path a real commit does - the journal, the lock, the read-only check - and leaves
    nothing behind. It must write the MAIN schema: a TEMP table lives in SQLite's separate
    temp database and succeeds against a read-only dvr.db (dev/docs/BUGS.md 2026-09-18 @
    06:23:39 PM). `PRAGMA quick_check` would answer a different question (is the file
    corrupt) and a bare SELECT answers none at all, since a read-only mount and a full disk
    both read perfectly.

    The rollback is the whole transaction, not just the savepoint - rolling back only the
    savepoint would hold SQLite's write lock until the request ends. That is safe because
    Context runs this before it loads any row.
    """
    from . import db
    try:
        db.session.begin_nested()
        db.session.execute(db.text('INSERT INTO user_prefs (key, value) VALUES (:k, :v)'),
                           {'k': _DB_WRITE_PROBE_KEY, 'v': ''})
        db.session.rollback()
        return True, None
    except Exception as exc:                              # noqa: BLE001 - reported, not swallowed
        log.warning('readiness: database write probe failed: %s', exc)
        try:
            db.session.rollback()
        except Exception:                                 # pragma: no cover - defensive
            log.warning('readiness: rollback after a failed write probe also failed')
        return False, str(exc).strip().splitlines()[0] if str(exc).strip() else 'refused'


# ─────────────────────────────────────────────────────────────────────────────
# Formatting helpers - plain text only
# ─────────────────────────────────────────────────────────────────────────────
# _ago is tz_utils.ago, the past-tense, single-unit, rounded register ("3 hours ago") for a
# sentence read once, where exact combined units would be noise (dev/changelog/971; shared
# with the Rules pages since dev/changelog/1189). _ahead is its future half.
def _ahead(when, now):
    if when is None:
        return 'nothing'
    hours = (when - now).total_seconds() / 3600
    if hours < 0:
        return f'already ended {_ago(when, now)}'
    if hours < 48:
        return f'{int(round(hours))} more hours'
    return f'{int(round(hours / 24))} more days'


# ─────────────────────────────────────────────────────────────────────────────
# The checks
# ─────────────────────────────────────────────────────────────────────────────
def _tool_result(info, name):
    tested = f"Ran {info.get('path') or name} -version"
    if not info.get('found'):
        return Result(PROBLEM, tested,
                      f"It could not be run at {info.get('path') or info.get('configured') or name}")
    # The provenance words are the payload's own (toolchain.source_label), the same string
    # Maintenance's External tools card prints.
    source = info.get('source_label') or 'resolved'
    return Result(READY, tested, f"Version {info.get('version') or 'unknown'}, {source}")


def _check_ffmpeg(ctx):
    return _tool_result(ctx.tools['ffmpeg'], 'ffmpeg')


def _check_ffprobe(ctx):
    return _tool_result(ctx.tools['ffprobe'], 'ffprobe')


def _check_ffmpeg_build(ctx):
    """On-demand: what this ffmpeg build actually carries, component by component."""
    from .toolchain import CAPABILITIES, describe_capabilities
    tested = ("Listed this build's filters and codecs and looked for the "
              f'{len(CAPABILITIES)} components ChannelBin invokes')
    if not ctx.tools['ffmpeg'].get('found'):
        return Result(NOTHING, tested, 'There is no ffmpeg to describe')
    described = describe_capabilities(ctx.tools['ffmpeg'])
    if described is None:
        return Result(UNKNOWN, tested, 'This build could not be listed at all')
    missing = [c['label'] for c in described if c['available'] is False]
    unsure = [c['label'] for c in described if c['available'] is None]
    detail = [{'label': c['label'], 'available': c['available'],
               'used_for': c['used_for'], 'without': c['without']} for c in described]
    if missing:
        return Result(ATTENTION, tested, 'Missing: ' + ', '.join(missing), None, detail)
    if unsure:
        return Result(UNKNOWN, tested, 'Could not tell about: ' + ', '.join(unsure), None, detail)
    return Result(READY, tested, f'All {len(described)} present', None, detail)


def _check_gpu_encoder(ctx):
    """On-demand: with the GPU encoder selected, does the configured device really encode?

    READY, never NOTHING, while the setting is software: conversion is complete and working
    on the CPU, and a NOTHING here would turn the whole "convert" capability to "not set
    up" for every install that never asked for a GPU (see _capability_state). ATTENTION
    rather than PROBLEM on a failure, because a re-encode still completes on the CPU. The
    trial's own stderr tells a build without the encoder ("Unknown encoder 'h264_vaapi'")
    from a device that will not open, so it is quoted rather than re-diagnosed here
    (dev/changelog/1125).
    """
    from .postprocessor import VIDEO_ENCODER_VAAPI
    from .toolchain import check_gpu_encoder
    pp = ctx.cfg['recording'].get('post_process', {})
    device = str(pp.get('vaapi_device') or '/dev/dri/renderD128')
    if pp.get('video_encoder', 'software') != VIDEO_ENCODER_VAAPI:
        return Result(READY, 'Read recording.post_process.video_encoder',
                      'Not in use - video is re-encoded in software (libx264)')
    codec = pp.get('video_codec', 'h264') or 'h264'
    if not ctx.tools['ffmpeg'].get('found'):
        return Result(NOTHING, _gpu_tested(device, codec), 'There is no ffmpeg to test with')
    return _gpu_trial_result(device, check_gpu_encoder(ctx.tools['ffmpeg']['path'], device,
                                                       codec))


def _gpu_tested(device, codec='h264'):
    from .toolchain import VAAPI_ENCODERS
    return (f'Encoded a one-second test clip through {device} with '
            f'{VAAPI_ENCODERS.get(codec, "h264_vaapi")}')


def _gpu_trial_result(device, trial):
    """The gpu_encoder answer for one trial, whoever ran it."""
    codec = getattr(trial, 'codec', 'h264')
    tested = _gpu_tested(device, codec)
    if trial.ok:
        return Result(READY, tested, f'{device} encoded the test clip'
                      + (' (remembered from an earlier pass)' if trial.cached else ''))
    fallback = ('every re-encode is H.264 instead - on the GPU if it can encode that, '
                'otherwise on the CPU (libx264)' if codec == 'hevc'
                else 'every re-encode runs on the CPU (libx264)')
    return Result(ATTENTION, tested,
                  f'The test encode failed, so {fallback}. '
                  f'ffmpeg reported: {trial.error}. In Docker, pass /dev/dri as a device; '
                  f'if the node is named differently here, set '
                  f'recording.post_process.vaapi_device.')


def _gpu_overlay_result(device, trial):
    """The gpu_overlay answer for one trial, whoever ran it."""
    tested = f'Laid one test picture over another through {device} with overlay_vaapi'
    if trial.ok:
        return Result(READY, tested, f'{device} combined the two test pictures'
                      + (' (remembered from an earlier pass)' if trial.cached else ''))
    return Result(ATTENTION, tested,
                  'The test failed, so a picture-in-picture channel plays its big picture alone. '
                  f'ffmpeg reported: {trial.error}. In Docker, pass /dev/dri as a device; if the '
                  'node is named differently here, set recording.post_process.vaapi_device.')


def _check_gpu_overlay(ctx):
    """On-demand: can the GPU lay one picture over another, which a picture-in-picture channel
    on the IPTV output needs? READY and no spawn while no such channel exists, for the reason
    _check_gpu_encoder is READY on software. ATTENTION on a failure: the channel still plays,
    its big picture alone (dev/docs/DESIGN-pip-channels.md 7.1, 7.3)."""
    from .database import PipChannel
    from .toolchain import check_gpu_overlay
    if PipChannel.query.first() is None:
        return Result(READY, 'Looked for a picture-in-picture channel on the IPTV output',
                      'Not in use - there is no picture-in-picture channel')
    device = str(ctx.cfg['recording'].get('post_process', {}).get('vaapi_device') or '').strip()
    tested = f'Looked for the GPU device{f" at {device}" if device else ""}'
    if not device or not os.path.exists(device):
        return Result(ATTENTION, tested,
                      'There is no GPU device, so a picture-in-picture channel plays its big picture '
                      'alone. In Docker, pass /dev/dri as a device; if the node is named differently '
                      'here, set recording.post_process.vaapi_device.')
    if not ctx.tools['ffmpeg'].get('found'):
        return Result(NOTHING, tested, 'There is no ffmpeg to test with')
    return _gpu_overlay_result(device, check_gpu_overlay(ctx.tools['ffmpeg']['path'], device))


def _check_storage_dvr(ctx):
    from .fs_utils import PATH_OK, describe_dir_problem
    tested = f'Probed the recording folder at {ctx.dvr_dir}'
    if ctx.dvr_probe.outcome != PATH_OK:
        return Result(PROBLEM, tested, describe_dir_problem(ctx.dvr_dir, ctx.dvr_probe))
    if ctx.dvr_write_probe.outcome != PATH_OK:
        return Result(PROBLEM, tested, describe_dir_problem(ctx.dvr_dir, ctx.dvr_write_probe))
    return Result(READY, tested, f'{ctx.dvr_dir} is there and writable')


def _probed_dirs_result(tested, dirs, none_found):
    """storage_images and storage_dirs, which differ only in which folders they were handed:
    every unusable folder named with its role and why, never a bare count."""
    from .fs_utils import PATH_OK, describe_dir_problem
    if not dirs:
        return Result(NOTHING, tested, none_found)
    bad = [(path, role, probe) for path, role, probe in dirs if probe.outcome != PATH_OK]
    if bad:
        return Result(ATTENTION, tested,
                      f'{len(bad)} of {len(dirs)} unusable: '
                      + '; '.join(f'{role.what}: {describe_dir_problem(path, probe)}'
                                  for path, role, probe in bad))
    return Result(READY, tested, 'All writable: ' + ', '.join(role.what for _p, role, _pr in dirs))


def _check_storage_images(ctx):
    n = len(ctx.image_dirs)
    return _probed_dirs_result(
        f'Probed the {n} {plural(n, "folder")} thumbnails and screenshots are saved in for '
        'write access', ctx.image_dirs, 'Thumbnails and health check screenshots are both off')


def _check_storage_dirs(ctx):
    n = len(ctx.write_dirs)
    return _probed_dirs_result(
        f'Probed the {n} other {plural(n, "folder")} ChannelBin writes to for write access',
        ctx.write_dirs, 'Nothing else is configured to be written')


def _check_storage_space(ctx):
    tested = f'Asked the filesystem holding {ctx.dvr_dir} how much is left'
    if ctx.disk_total is None:
        return Result(UNKNOWN, tested,
                      'The filesystem that holds it did not respond')
    from .routes.system import disk_level, disk_limits, disk_used_pct
    used_pct = disk_used_pct(ctx.disk_total, ctx.disk_free)
    found = f'{fmt_bytes(ctx.disk_free)} free, {used_pct}% used'
    # The same two thresholds the dashboard tile and the Maintenance meter color by.
    level = disk_level(used_pct, disk_limits(ctx.cfg))
    if level == 'bad':
        return Result(PROBLEM, tested, found)
    if level == 'warn':
        return Result(ATTENTION, tested, found)
    return Result(READY, tested, found)


def _check_db_local(ctx):
    tested = f'Looked up the filesystem under {ctx.db_path} in /proc/mounts'
    if ctx.db_fs is None:
        return Result(UNKNOWN, tested, 'Nothing in the mount table covers that path')
    if ctx.db_on_network:
        return Result(PROBLEM, tested, f'{ctx.db_fs}, which is a network filesystem')
    return Result(READY, tested, f'{ctx.db_fs}, which is local')


def _check_db_write(ctx):
    tested = 'Opened a write transaction against the live database and rolled it back'
    if not ctx.db_writable:
        return Result(PROBLEM, tested, f'Refused: {ctx.db_write_error}')
    return Result(READY, tested, 'It accepted the write')


def _check_scheduler(ctx):
    tested = ('Asked APScheduler whether it was started, checked that its loop thread is '
              'still alive, and read what it has registered')
    if not ctx.scheduler_running:
        return Result(PROBLEM, tested, 'The scheduler is not running in this process')
    if not ctx.scheduler_thread_alive:
        return Result(PROBLEM, tested,
                      'The scheduler was started but its thread has died. Nothing scheduled '
                      'will fire until ChannelBin restarts; the error is in the log')
    if ctx.scheduler_jobs is None:
        return Result(UNKNOWN, tested, 'It is running, but its job list could not be read')
    return Result(READY, tested,
                  f'Running, with {ctx.scheduler_jobs} {plural(ctx.scheduler_jobs, "job")} registered')


def _check_timezone(ctx):
    tested = 'Resolved the configured display zone against the system zone database'
    if not ctx.tz_name:
        return Result(PROBLEM, tested, 'No display timezone resolved, so every time reads as UTC')
    return Result(READY, tested, ctx.tz_name)


def _check_secret_key(ctx):
    # Never names the key or any part of it: flask.secret_key is a sensitive config leaf
    # (CLAUDE.md Config secrets), so this reports a boolean and nothing else.
    tested = 'Checked that a session signing key is stored'
    if not ctx.secret_key_set:
        return Result(PROBLEM, tested, 'No key is set')
    return Result(READY, tested, 'A key is set')


def _check_auth_gate(ctx):
    from .auth import gate_active, gate_enabled_without_password
    tested = 'Compared the login switch against whether a password is actually stored'
    if gate_enabled_without_password(ctx.auth_cfg):
        return Result(PROBLEM, tested, 'Login is on but no password is stored')
    if gate_active(ctx.auth_cfg):
        return Result(READY, tested, 'Login is on and a password is set')
    return Result(READY, tested, 'Login is off')


def _check_output_feed(ctx):
    """Evaluated only while the feed is on: a login is on, the ring holds the reserve,
    something is served, and every held-seats account still exists. The detail
    carries the URL to type into the IPTV player (DESIGN-output-feed.md section 8). The public
    port's own state is _check_public_port's; this one says only what the output adds there."""
    from .public_listener import STATE_SERVING
    from .output_feed import MODE_MIXED, MODE_PROXY, MODE_REDIRECT, max_reserve_seconds
    feed = ctx.feed
    tested = 'Read the IPTV output settings and counted what the TV Guide would serve'
    if not feed['enabled']:
        return Result(NOTHING, tested, 'The IPTV output is off')
    fcfg = (ctx.cfg.get('integrations') or {}).get('output_feed') or {}
    from .config import public_url
    url = public_url(ctx.cfg)
    detail = (f'In an IPTV player, add an Xtream Codes account with the server set to '
              f'{url or "this ChannelBin address"} and the login set on the IPTV Output page.')
    if not feed['logins_on']:
        return Result(PROBLEM, tested,
                      'The IPTV output is on but no login is turned on, so every request is '
                      'refused. Add or turn on a login on the IPTV Output page', detail=detail)
    listener = ctx.public['listener']
    outside = feed['public'] and listener['state'] == STATE_SERVING
    if not feed['reserve_fits']:
        return Result(PROBLEM, tested,
                      f'The buffer ({fcfg.get("buffer_mb")} MB) cannot hold the reserve '
                      f'({fcfg.get("reserve_seconds")} s) - at most '
                      f'{max_reserve_seconds(fcfg.get("buffer_mb"))} s fits, so every play '
                      f'would be cut as too slow', detail=detail)
    if feed['missing_held_accounts']:
        ids = ', '.join(str(a) for a in feed['missing_held_accounts'])
        return Result(ATTENTION, tested,
                      f'Seats are held for accounts that no longer exist ({ids})',
                      detail=detail)
    if not feed['served']:
        return Result(ATTENTION, tested,
                      'The TV Guide is empty, so the IPTV player sees no channels', detail=detail)
    short = feed['short_passwords']
    if outside and short:
        # The open port puts a short password within reach of guessing from anywhere
        # (dev/changelog/1781). A login's name is who it is for; the bundle does not carry it.
        if ctx.pseudonymize:
            short = [f'{len(short)} {plural(len(short), "login")}']
        from .fmt_utils import join_labels
        from .output_feed import STRONG_PASSWORD_LENGTH
        return Result(ATTENTION, tested,
                      f'The IPTV output answers on the public port {listener["port"]}, and the '
                      f'password of {join_labels(short)} is shorter than '
                      f'{STRONG_PASSWORD_LENGTH} characters, so it is easier to guess from '
                      f'anywhere. Change it to a longer one with Change in its row on the IPTV '
                      f'Output page', detail=detail)
    # Only a login set to play straight from the provider is ever sent there (dev/changelog/1781).
    direct = feed['direct_logins']
    if feed['mode'] == MODE_PROXY:
        mode = 'relayed through ChannelBin'
    elif feed['mode'] in (MODE_MIXED, MODE_REDIRECT) and not direct:
        mode = ('relayed through ChannelBin, since no login that is on is set to play straight '
                'from the provider')
    elif feed['mode'] == MODE_MIXED:
        mode = (f'merged channels and sports channels relayed through ChannelBin, the rest played straight '
                f'from the provider on {counted(direct, "login")} set to, and relayed on every other')
    elif feed['mode'] == MODE_REDIRECT:
        mode = (f'played straight from the provider on {counted(direct, "login")} set to, and '
                f'relayed on every other')
    else:
        raise ValueError(f'Unknown feed mode "{feed["mode"]}"')
    summary = f'{feed["served"]} {plural(feed["served"], "channel")} served, {mode}'
    if outside:
        summary += (f'; it answers on the public port {listener["port"]} too, and every play '
                    f'there is relayed')
        if ctx.public['url']:
            detail += (f' People outside your network use {ctx.public["url"]} as the server, '
                       f'with their own login.')
    return Result(READY, tested, summary, detail=detail)


def _check_player_api(ctx):
    """The player API, ChannelBin TV's way in (app/player_api.py, DESIGN-output-feed.md 12):
    switched on while the IPTV output it plays through is off, or a paired TV on a build too
    old to update itself. READY while its switch is off, never NOTHING: the capability it
    stands behind is an IPTV player's too, and a NOTHING here would turn that to "not set up"
    for everyone who has no TV app (_check_gpu's reason, dev/changelog/2364)."""
    tested = 'Read whether ChannelBin TV apps may connect and which builds the paired TVs run'
    player = ctx.player
    if not player['switched_on']:
        return Result(READY, tested, 'ChannelBin TV apps are not let connect, so there is nothing '
                                     'of theirs to go wrong')
    if not player['output_on']:
        return Result(PROBLEM, tested,
                      '"Let ChannelBin TV apps connect" is on and the IPTV output is off, so '
                      'every TV is refused. Turn the IPTV output on, on the IPTV Output page')
    paired = player['tvs_paired']
    if player['by_hand']:
        n = player['by_hand']
        return Result(ATTENTION, tested,
                      f'{counted(n, "paired TV")} {"runs" if n == 1 else "run"} a ChannelBin TV '
                      f'build too old to update itself. Install {player["held_build"]} on '
                      f'{"it" if n == 1 else "each"} by hand once; the TVs card on the IPTV '
                      f'Output page says which')
    found = f'{counted(paired, "TV")} paired, {player["tvs_on_now"]} on now'
    if player['behind']:
        n = player['behind']
        found += (f'; {n} {"is" if n == 1 else "are"} on an older build and will offer '
                  f'{player["held_build"]} by {"itself" if n == 1 else "themselves"}')
    return Result(READY, tested, found)


def _check_public_port(ctx):
    """The public port (app/public_listener.py, dev/changelog/1761): whether it opened, whether
    it believes its reverse proxy, whether its outside address is set and which services answer
    on it. Opening it makes nothing public by itself, so an open port with no service switched
    public is said, not hidden."""
    from .public_listener import (SERVICE_NAMES, SERVICE_PLAYER_API, STATE_FAILED, STATE_OFF,
                                  STATE_SERVING, names)
    tested = ('Read the public port\'s settings, asked whether it is open and which services '
              'answer on it')
    public = ctx.public
    want = public['port']
    listener = public['listener']
    state = listener['state']
    services = public['services']
    where = 'Settings, Integrations, Public port'
    reach = names(services) if services else 'anything on ChannelBin'
    if state == STATE_FAILED:
        return Result(PROBLEM, tested,
                      f'The public port {listener["host"]}:{listener["port"]} could not be opened '
                      f'({listener["error"]}), so nothing outside your network can reach '
                      f'{reach}. Free the port or pick another, then restart ChannelBin')
    if state == STATE_SERVING and listener['port'] != want:
        now = f'set to {want}' if want else 'turned off'
        return Result(ATTENTION, tested,
                      f'The public port is {now}, but port {listener["port"]} stays open until '
                      f'ChannelBin is restarted')
    if state == STATE_OFF and want:
        return Result(ATTENTION, tested,
                      f'The public port is set to {want} but is not open yet. Restart ChannelBin '
                      f'to open it')
    if state == STATE_OFF:
        return Result(NOTHING, tested, 'The public port is off')
    if state != STATE_SERVING:
        raise ValueError(f'Unknown public port state "{state}"')
    if not services:
        return Result(ATTENTION, tested,
                      f'The public port {want} is open, but no service is switched to answer on '
                      f'it, so it answers every request with "not found". Switch a service on '
                      f'for it in {where}, or set the port to 0')
    if not ctx.proxy_policy.public:
        return Result(PROBLEM, tested,
                      f'The public port {want} is open but "The public port is behind a reverse '
                      f'proxy" is off (or waits for a restart), so ChannelBin sees the proxy in '
                      f'place of every visitor: a few wrong passwords or keys from anyone lock '
                      f'everyone out, and everything is listed under the proxy\'s address. Turn '
                      f'it on in {where}, and restart. The switch for the web UI\'s port does not '
                      f'cover this one')
    if not public['url']:
        return Result(ATTENTION, tested,
                      f'The public port {want} is open, but the address people outside your '
                      f'network use is not set, so the IPTV Output and AI MCP pages cannot hand '
                      f'it out and name this one instead. Set it in {where}')
    if SERVICE_PLAYER_API in services and not public['url'].lower().startswith('https://'):
        return Result(ATTENTION, tested,
                      f'ChannelBin TV is switched to answer on the public port {want}, where it '
                      f'works over https only, but the address people outside your network use '
                      f'is {public["url"]}, which is not https. A TV in another house is refused '
                      f'until your reverse proxy answers on https and that address says so. Set '
                      f'it in {where}')
    if SERVICE_PLAYER_API in services and not ctx.proxy_policy.networks:
        return Result(ATTENTION, tested,
                      f'ChannelBin TV answers on the public port {want}, and "Reverse proxy '
                      f'addresses" is empty, so the port believes any caller that says it is a '
                      f'reverse proxy. Anything that reaches the port without going through '
                      f'your proxy can then claim any address and say it came over https: it '
                      f'could get another address locked out, or keep a TV outside from '
                      f'pairing. Put your proxy\'s address there (Settings, System), restart, '
                      f'and forward only the proxy\'s port on your router')
    idle = [SERVICE_NAMES[s] for s in services if not public['services_on'][s]]
    found = (f'The public port {want} is open and answers {reach}, which people outside your '
             f'network reach at {public["url"]}')
    if idle:
        from .fmt_utils import join_labels
        one = len(idle) == 1
        found += (f'. {_sentence(join_labels(idle))} {"is" if one else "are"} switched public '
                  f'but turned off, so {"it answers" if one else "they answer"} nothing there yet')
    return Result(READY, tested, found)


def _peer_name(ctx, peer: str) -> str:
    """`peer` as a readiness line names it. An address off the home network is not spelled in
    the support bundle's evaluation: there it may be a stranger's or a friend's."""
    from .proxy_trust import parse_address
    ip = parse_address(peer)
    if ctx.pseudonymize and (ip is None or not (ip.is_private or ip.is_loopback)):
        return 'an address outside your network'
    return peer


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


_PROXY_GUESSING = ('can send a different made-up address with every wrong password, so the '
                   'wrong-login lockout never stops them and they can go on guessing passwords '
                   'for as long as they like')


def _check_proxy_trust(ctx):
    """Whose word each port takes for a visitor's address (app/proxy_trust.py,
    dev/changelog/1769): a proxy's headers ignored because it is not on the list, a port that
    believes any caller and has been reached without the proxy, and a list left empty."""
    from .proxy_trust import PORT_NAMES, PORT_PUBLIC, PORT_WEB, PORTS
    from .public_listener import STATE_SERVING
    tested = ('Read which ports believe a reverse proxy, and looked at who has connected to '
              'them since ChannelBin started')
    policy = ctx.proxy_policy
    open_ports = {PORT_WEB: True,
                  PORT_PUBLIC: ctx.public['listener']['state'] == STATE_SERVING}
    ports = [port for port in PORTS if policy.switched(port) and open_ports[port]]
    if not ports:
        return Result(NOTHING, tested, 'No port is set to believe a reverse proxy')
    for port in ports:
        seen = ctx.proxy_seen[port]
        if seen['ignored_recent']:
            peer = _peer_name(ctx, seen['ignored_recent'])
            return Result(ATTENTION, tested,
                          f'{_sentence(PORT_NAMES[port])} got requests from {peer} carrying a '
                          f'reverse proxy\'s headers, but {peer} is not in "Reverse proxy '
                          f'addresses", so the headers were ignored. If that is your proxy, '
                          f'everyone who comes through it looks like one visitor: one person\'s '
                          f'wrong passwords lock all of them out, and every IPTV player is listed '
                          f'under the proxy\'s address. Add it to the list in Settings and '
                          f'restart. If it is not your proxy, nothing is wrong: it was not '
                          f'believed, and this goes away an hour after its last request')
    names = ' and '.join(PORT_NAMES[port] for port in ports)
    if policy.networks:
        n = len(policy.networks)
        return Result(READY, tested,
                      f'A reverse proxy is believed on {names}, and only from what is in '
                      f'"Reverse proxy addresses" ({n} {plural(n, "entry", "entries")})')
    web_off = (' If no proxy is in front of the web UI, turn "The web UI is behind a reverse '
               'proxy" off instead')
    for port in ports:
        seen = ctx.proxy_seen[port]
        if seen['direct_peer']:
            peer = _peer_name(ctx, seen['direct_peer'])
            return Result(PROBLEM if port == PORT_PUBLIC else ATTENTION, tested,
                          f'{_sentence(PORT_NAMES[port])} was reached straight from {peer}, '
                          f'with no reverse proxy in between, and it believes any caller that '
                          f'says it is one. Anyone who can reach the port that way '
                          f'{_PROXY_GUESSING}. Put the address your proxy connects from in '
                          f'"Reverse proxy addresses" in Settings and restart, and ChannelBin '
                          f'believes only the proxy.' + (web_off if port == PORT_WEB else ''))
    believed = [ctx.proxy_seen[port]['believed_peer'] for port in ports
                if ctx.proxy_seen[port]['believed_peer']]
    # Never "your proxy": with no list, any caller that sent the headers was believed.
    detail = (f'The last caller that sent a reverse proxy\'s headers connected from '
              f'{_peer_name(ctx, believed[0])}. List that address only if you know it is where '
              f'your proxy connects from; the Test under the switch in Settings, opened through '
              f'your proxy, says which address that is.' if believed else
              'Nothing has come through a proxy since ChannelBin started. The Test under the '
              'switch in Settings, opened through your proxy, says which address it connects from.')
    verb = 'believes' if len(ports) == 1 else 'believe'
    return Result(ATTENTION, tested,
                  f'"Reverse proxy addresses" is empty, so {names} {verb} any caller that says '
                  f'it is a reverse proxy. If the port can be reached without going through '
                  f'your proxy, from another device on your network or by a router forwarding '
                  f'straight to it, that caller {_PROXY_GUESSING}. List the address your proxy '
                  f'connects from, in Settings, and restart.'
                  + (web_off if PORT_WEB in ports else ''), detail=detail)


def _check_accounts_any(ctx):
    tested = 'Counted the provider accounts that are set up'
    if not ctx.accounts:
        return Result(PROBLEM, tested, 'No accounts are set up')
    channels = sum(a.channel_count or 0 for a in ctx.accounts)
    return Result(READY, tested,
                  f'{len(ctx.accounts)} {plural(len(ctx.accounts), "account")}, '
                  f'{channels:,} channels between them')


def _check_account_login(ctx):
    """On-demand: log in to each provider account once, with its stored credentials.

    Deliberately not gated on whether a recording is running. This is a `player_api.php`
    call to the account's API endpoint, which is a different service from the stream
    endpoint the capture is on (CLAUDE.md) - it takes no stream connection and cannot
    starve a recording of one. One call per account, only when asked, is also nowhere near
    enough traffic to put the account at risk.
    """
    from .url_utils import mask_account_urls_in_text
    from .xtream_client import XtreamClient
    tested = 'Logged in to each account once, with the credentials stored for it'
    if not ctx.accounts:
        return Result(NOTHING, tested, 'There are no accounts to log in to')
    xtream = [a for a in ctx.accounts if a.account_type == 'xtream']
    if not xtream:
        return Result(NOTHING, 'Looked for an account with a login endpoint to test',
                      'Every account is an M3U/XMLTV pair, which has no login step. Its URLs '
                      'are checked by each sync instead')
    timeout = ctx.cfg.get('sync', {}).get('request_timeout_seconds', 30)
    failures = []
    for account in xtream:
        try:
            XtreamClient(account.base_url, account.username, account.password,
                         timeout=timeout, cfg=ctx.cfg).check_auth()
        except Exception as exc:                          # noqa: BLE001 - reported, not swallowed
            # requests errors stringify with the credentialed player_api.php URL, and this
            # text reaches the copied report, which exists to leave the box.
            said = mask_account_urls_in_text(str(exc), account.base_url, account.m3u_url,
                                             account.epg_url)
            failures.append(f'{_account_name(ctx, account)}: '
                            f'{said.strip().splitlines()[0]}')
    skipped = len(ctx.accounts) - len(xtream)
    tail = f' ({skipped} M3U {plural(skipped, "account")} have no login step)' if skipped else ''
    if failures:
        return Result(PROBLEM, tested,
                      f'{len(failures)} of {len(xtream)} refused: ' + '; '.join(failures) + tail)
    return Result(READY, tested,
                  f'All {len(xtream)} answered and authenticated{tail}')


def _sync_queue_sentence(ctx, queue):
    """Where a running sync queue stands. Its waiting reason can name a recording, a name the
    user chose, so the support bundle's pseudonymized evaluation leaves it out."""
    from .sync_queue import describe
    names = {a.id: _account_name(ctx, a) for a in ctx.accounts}
    return describe(queue, lambda account_id: names.get(account_id, f'account {account_id}'),
                    show_waiting=not ctx.pseudonymize)


def _check_account_sync(ctx):
    result = _account_sync_finding(ctx)
    queue = ctx.sync_queue
    if queue is None:
        return result
    return result._replace(
        found=f'{result.found}. {_sync_queue_sentence(ctx, queue)}',
        action=Action('Stop syncing the rest', [_url('accounts.sync_queue_stop_api')]))


def _account_sync_finding(ctx):
    from .database import ACCOUNT_STATUS_ERROR
    tested = "Compared each account's last successful sync against its own interval"
    if not ctx.accounts:
        return Result(NOTHING, tested, 'There are no accounts to sync')
    bad = [a for a in ctx.accounts if a.status == ACCOUNT_STATUS_ERROR]
    never = [a for a in ctx.accounts
             if a.last_sync_at is None and a.status != ACCOUNT_STATUS_ERROR]
    overdue = []
    worst_ratio = 0.0
    for account in ctx.accounts:
        if account.last_sync_at is None:
            continue
        interval = account.sync_interval_hours or ctx.default_sync_interval
        age = (ctx.now - account.last_sync_at).total_seconds() / 3600
        ratio = age / interval if interval else 0
        worst_ratio = max(worst_ratio, ratio)
        if ratio > 1:
            overdue.append((account, age, interval))
    action = None
    stale = [a for a, _age, _iv in overdue] + never
    if stale:
        action = Action(f'Sync {len(stale)} {plural(len(stale), "account")} now',
                        [_url('accounts.sync_queue_api')],
                        [{'id': a.id, 'name': _account_name(ctx, a)} for a in stale])
    if bad:
        return Result(PROBLEM, tested,
                      f'{len(bad)} of {len(ctx.accounts)} last failed to sync: '
                      + ', '.join(_account_name(ctx, a) for a in bad), action)
    if never:
        return Result(PROBLEM, tested,
                      f'{len(never)} of {len(ctx.accounts)} {plural(len(never), "has", "have")} '
                      'never synced: ' + ', '.join(_account_name(ctx, a) for a in never),
                      action)
    if worst_ratio > 2:
        return Result(PROBLEM, tested,
                      f'{len(overdue)} of {len(ctx.accounts)} {plural(len(overdue), "is", "are")} '
                      'more than two intervals overdue', action)
    if overdue:
        account, age, interval = max(overdue, key=lambda row: row[1] / row[2])
        return Result(ATTENTION, tested,
                      f'{_account_name(ctx, account)} last synced {int(round(age))} hours ago, '
                      f'on a {interval} hour interval', action)
    oldest = min(a.last_sync_at for a in ctx.accounts)
    return Result(READY, tested, f'Every account is current, the oldest {_ago(oldest, ctx.now)}')


def _check_epg_loaded(ctx):
    tested = 'Counted the stored program entries and looked at how far ahead they run'
    if not ctx.epg_total:
        return Result(PROBLEM, tested, 'No guide data has been imported')
    horizon = ctx.epg_horizon
    found = f'{ctx.epg_total:,} entries, running {_ahead(horizon, ctx.now)}'
    if horizon is None or horizon <= ctx.now:
        return Result(PROBLEM, tested, f'{ctx.epg_total:,} entries, but all of them have ended')
    if horizon - ctx.now < timedelta(hours=12):
        return Result(ATTENTION, tested, found)
    return Result(READY, tested, found)


def _check_guide_content(ctx):
    tested = 'Counted the channels and merged channels that feed a TV Guide row'
    total = ctx.guide_channels + ctx.guide_groups
    if not total:
        return Result(ATTENTION, tested, 'Nothing is in the guide yet')
    return Result(READY, tested,
                  f'{ctx.guide_groups} {plural(ctx.guide_groups, "merged channel")} and '
                  f'{ctx.guide_channels} individual {plural(ctx.guide_channels, "channel")}')


def _check_guide_groups(ctx):
    tested = 'Checked each merged channel in the guide for at least one channel with Recording on'
    if not ctx.guide_groups:
        # Not "none of your channel groups": the guide's own health check is a group too,
        # and read as one this sentence denied (dev/changelog/1289).
        return Result(NOTHING, tested, 'No merged channel of yours is a guide row yet. You '
                      'only need one to fail over between copies of a channel')
    broken = ctx.broken_guide_groups
    if broken:
        return Result(PROBLEM, tested,
                      f'{len(broken)} of {ctx.guide_groups} {plural(len(broken), "has", "have")} '
                      'nobody switched on: ' + ', '.join(_group_name(ctx, g) for g in broken))
    return Result(READY, tested,
                  f'All {ctx.guide_groups} have at least one, '
                  f'{ctx.recording_members} {plural(ctx.recording_members, "channel")} with '
                  'Recording on in total')


def _check_channels_tested(ctx):
    # No one-click fix on purpose: starting a health check run means choosing which
    # channels and which profile, so there is no single URL to POST - and the rule is act
    # in place only where it is one click (dev/changelog/950).
    tested = 'Looked for a health check result on every channel with Recording on in a merged channel in the guide'
    if not ctx.recording_members:
        return Result(NOTHING, tested, 'No merged channel in the guide has a channel with Recording on yet')
    found = (f'{ctx.tested_members} of {ctx.recording_members} have been checked at least once')
    if ctx.tested_members < ctx.recording_members:
        return Result(ATTENTION, tested, found)
    return Result(READY, tested, found)


def _check_search_index(ctx):
    tested = "Read each index's state and checked that it is ready to query"
    reasons = [reason for _ready, reason in (ctx.index_channels, ctx.index_programs) if reason]
    action = Action('Rebuild now', [_url('settings.api_search_index_rebuild')])
    if reasons:
        return Result(ATTENTION, tested, '; '.join(reasons).capitalize(), action)
    return Result(READY, tested, 'Both the channel and the program index are ready')


#: The one sentence for "nothing will be sent", whatever config.yaml holds: every install
#: carries a stanza for each service on offer, so a stanza is not a sign anyone set one up
#: (dev/docs/BUGS.md 2026-10-31 @ 05:31:19 PM).
NO_NOTIFY_ENABLED = 'No notification services are enabled.'


def _check_notify_any(ctx):
    tested = 'Counted the notification services that are enabled'
    if not ctx.notify_enabled:
        return Result(ATTENTION, tested, NO_NOTIFY_ENABLED)
    return Result(READY, tested,
                  f'{len(ctx.notify_enabled)} enabled: ' + ', '.join(ctx.notify_enabled))


def _check_notify_delivers(ctx):
    """On-demand: send one real message through every enabled service."""
    from .notifications import send_test
    tested = 'Sent one real test message through each enabled service'
    if not ctx.notify_enabled:
        return Result(NOTHING, tested, NO_NOTIFY_ENABLED)
    failures = []
    for name in ctx.notify_enabled:
        ok, err = send_test(name)
        if not ok:
            failures.append(f'{name}: {err or "refused the message"}')
    action = Action('Send another test',
                    [_url('settings.api_notifications_service_test', name=n)
                     for n in ctx.notify_enabled])
    if failures:
        return Result(PROBLEM, tested, '; '.join(failures), action)
    return Result(READY, tested,
                  'Every service accepted the message: ' + ', '.join(ctx.notify_enabled), action)


def _check_alerts_unread(ctx):
    from .routes.alerts import _RED_SEVERITIES
    tested = 'Counted the unread errors on the Alerts page'
    errors = sum(ctx.unread_alerts.get(sev, 0) for sev in _RED_SEVERITIES)
    warnings = ctx.unread_alerts.get('WARN', 0)
    if errors:
        return Result(PROBLEM, tested,
                      f'{errors} unread {plural(errors, "error")} '
                      f'{plural(errors, "is", "are")} waiting on the Alerts page')
    if warnings:
        return Result(READY, tested,
                      f'No unread errors ({warnings} unread '
                      f'{plural(warnings, "warning")}, not counted here)')
    return Result(READY, tested, 'No unread errors')


def _url(endpoint, **values):
    """The path for a view function, from inside a request or outside one.

    `url_for()` refuses to build outside a request context unless SERVER_NAME is set, and
    this module is evaluated from the nav poll's cache warm-up as well as from its own
    route. Binding the app's own url_map performs the same resolution, and it still raises
    on an endpoint that does not exist - which is the point: a renamed view function fails
    in the test suite rather than shipping a dead button.
    """
    from flask import current_app, has_request_context, url_for
    if has_request_context():
        return url_for(endpoint, **values)
    return current_app.url_map.bind('localhost').build(endpoint, values)


# ─────────────────────────────────────────────────────────────────────────────
# THE CHECK REGISTRY
# ─────────────────────────────────────────────────────────────────────────────
CHECKS = (
    # ── This machine ──────────────────────────────────────────────────────
    # The two `without` sentences are the missing-tool alert's own (toolchain.CONSEQUENCE),
    # so the alert and this row cannot drift on what a missing binary costs.
    Check('ffmpeg', 'machine', 'ffmpeg is installed', 'ffmpeg', CHEAP,
          CONSEQUENCE['ffmpeg'],
          Link('Settings', 'settings.settings', 'ffmpeg.path'), False, _check_ffmpeg),
    Check('ffprobe', 'machine', 'ffprobe is installed', 'ffprobe', CHEAP,
          CONSEQUENCE['ffprobe'],
          Link('Settings', 'settings.settings', 'ffmpeg.ffprobe_path'), False, _check_ffprobe),
    Check('ffmpeg_build', 'machine', 'This ffmpeg has the parts ChannelBin uses',
          'this ffmpeg build', ON_DEMAND,
          'A missing component fails only when it is needed, which is usually the '
          'conversion at the end of a long recording.',
          Link('Maintenance', 'system.maintenance'), True, _check_ffmpeg_build,
          'Starts two ffmpeg processes to list the filters and codecs in this build. Runs '
          'only when you ask.'),
    Check('gpu_encoder', 'machine', 'The GPU encoder works', 'the GPU encoder', ON_DEMAND,
          'Video re-encodes run on the CPU instead. The file comes out the same, but the '
          'conversion uses most of the CPU while it runs.',
          Link('Settings', 'settings.settings', 'recording.post_process.video_encoder'), True,
          _check_gpu_encoder,
          'Encodes a one-second test clip on the GPU. Runs when you ask, when you turn the '
          'GPU encoder on in Settings, when the app starts with it on, and before each '
          'conversion that uses it. With the encoder set to Software it answers at once.'),
    Check('gpu_overlay', 'machine', 'The GPU can combine two pictures', 'combining two pictures on the GPU',
          ON_DEMAND,
          'A picture-in-picture channel on the IPTV output plays its big picture alone, with no '
          'small picture.',
          Link('IPTV Output', 'iptv_output.page'), True,
          _check_gpu_overlay,
          'Lays one one-second test picture over another on the GPU. Runs when you ask and when '
          'a picture-in-picture channel is tuned in. With no such channel it answers at once.'),
    Check('storage_dvr', 'machine', 'The recording folder works', 'the recording folder', CHEAP,
          "Any recording that starts now fails immediately because it can't write.",
          Link('Settings', 'settings.settings', 'recording.dvr_output_dir'), False, _check_storage_dvr),
    Check('storage_images', 'machine', 'The thumbnail and screenshot folders work',
          'the image folders', CHEAP,
          'Recordings still capture, but the thumbnails, poster frames or health check '
          'screenshots that folder holds stop being saved, depending on which one.',
          Link('Settings', 'settings.settings', 'recording.images_dir'), False, _check_storage_images),
    Check('storage_dirs', 'machine', 'Every other folder ChannelBin writes to works',
          'the other storage folders', CHEAP,
          'Whatever that folder holds stops working - capture diagnostics, health check '
          'clips, live previews, cached logos, profile posters, backups or moved '
          'recordings, depending on which one. Recording itself carries on.',
          Link('Settings', 'settings.settings', 'directory'), False, _check_storage_dirs),
    Check('storage_space', 'machine', 'There is room to record', 'free disk space', CHEAP,
          'A recording that runs out of disk stops mid-capture, and what was written up to '
          'that point is all you get.',
          Link('Recordings', 'recordings.index'), True, _check_storage_space),
    Check('db_local', 'machine', 'The database is on local disk', 'where the database lives',
          CHEAP,
          'SQLite on a network filesystem can lose writes and lock up, and that can '
          'corrupt the database.',
          Link('Settings', 'settings.settings', 'database.path'), False, _check_db_local),
    Check('db_write', 'machine', 'The database accepts writes', 'writing to the database', CHEAP,
          'Nothing can be scheduled, recorded or synced. The app loads and then fails at the '
          'first action.',
          Link('Maintenance', 'system.maintenance'), False, _check_db_write),
    Check('scheduler', 'machine', 'The scheduler is running', 'the scheduler', CHEAP,
          'Scheduled recordings do not start.',
          Link('Jobs', 'jobs.jobs_page'), False, _check_scheduler),
    Check('timezone', 'machine', 'A display timezone is set', 'the display timezone', CHEAP,
          'Times on every page and every recording window are in UTC, so shows appear at '
          'the wrong hour.',
          Link('Settings', 'settings.settings', 'display.timezone'), False, _check_timezone),
    Check('secret_key', 'machine', 'The session signing key is set', 'the session signing key',
          CHEAP,
          'Sessions cannot be signed, so nobody stays logged in and the login gate can be '
          'bypassed.',
          Link('Settings', 'settings.settings', 'flask.secret_key'), False, _check_secret_key),
    Check('auth_gate', 'machine', 'The login gate does what you asked', 'the login gate', CHEAP,
          'Login is on but no password is stored, so every page is open to anyone.',
          Link('Settings', 'settings.settings', 'auth.enabled'), False, _check_auth_gate),
    Check('proxy_trust', 'machine', 'ChannelBin knows who each visitor is', 'the reverse proxy settings',
          CHEAP,
          'Someone can get around the wrong-login lockout by making up an address for every '
          'guess, or everyone who comes through your reverse proxy is locked out together.',
          Link('Settings', 'settings.settings', 'flask.trusted_proxies'), True,
          _check_proxy_trust),
    Check('output_feed', 'machine', 'The IPTV output can serve an IPTV player', 'the IPTV output',
          CHEAP,
          'An IPTV player that added ChannelBin as an account sees no channels, or is refused on '
          'every request.',
          Link('IPTV Output', 'iptv_output.page'), True,
          _check_output_feed,
          setup=('On the IPTV Output page, set the login an IPTV player uses and turn the '
                 'output on, then add ChannelBin to the player as an Xtream Codes account with '
                 'the details that page shows. The player then lists the TV Guide\'s channels '
                 'and merged channels, with the guide\'s listings, and a merged channel plays as one channel '
                 'with failover.')),
    Check('player_api', 'machine', 'ChannelBin TV apps can connect', 'ChannelBin TV', CHEAP,
          'A TV running the ChannelBin TV app is refused, or stays on a build that cannot '
          'update itself.',
          Link('IPTV Output', 'iptv_output.page'), True,
          _check_player_api,
          # A nudge, not a claim about the install: the TVs card already says which TV is
          # behind, and a TV paired once and left in a drawer must not hold the Readiness
          # badge up for good (dev/changelog/2364).
          advisory=True),
    Check('public_port', 'machine', 'The public port is ready for your reverse proxy',
          'the public port', CHEAP,
          'An IPTV player or AI app outside your home network cannot reach ChannelBin, or '
          'everyone coming through your reverse proxy is locked out together after a few '
          'wrong passwords.',
          Link('Settings', 'settings.settings', 'public.port'), True,
          _check_public_port,
          setup=('Set a public port in Settings, Integrations, Public port, point your reverse '
                 'proxy at it and switch on the services that should answer there: the IPTV '
                 'output, the MCP server, or both. Nothing answers on it until you do, and '
                 'ChannelBin\'s pages never do.')),

    # ── Your provider ─────────────────────────────────────────────────────
    Check('accounts_any', 'provider', 'You have at least one account', 'your provider accounts',
          CHEAP,
          'There are no channels, no guide and nothing to record until you add one.',
          Link('Accounts', 'accounts.accounts_list'), False, _check_accounts_any),
    Check('account_login', 'provider', 'Every account still logs in', 'the provider logins',
          ON_DEMAND,
          'An account whose credentials have lapsed keeps its old channel list, so nothing '
          'looks wrong until a recording tries to open a stream and the provider refuses.',
          Link('Accounts', 'accounts.accounts_list'), True, _check_account_login,
          'Logs in to each provider. Runs only when you ask.'),
    Check('account_sync', 'provider', 'Every account synced recently', 'the account syncs', CHEAP,
          'Channels the provider has moved or dropped go on looking fine in your guide until '
          'the moment you try to record one.',
          Link('Accounts', 'accounts.accounts_list'), True, _check_account_sync),
    Check('epg_loaded', 'provider', 'Guide data is loaded and runs ahead', 'the guide data', CHEAP,
          'The TV Guide is empty or has run out, so scheduling from it records the wrong '
          'thing or nothing at all.',
          Link('Accounts', 'accounts.accounts_list'), True, _check_epg_loaded),

    # ── What you will record ──────────────────────────────────────────────
    Check('guide_content', 'content', 'The TV Guide has something in it',
          'what is in the TV Guide', CHEAP,
          'The guide is empty, so there is nothing to browse and nothing to schedule from.',
          Link('Search', 'channels.channel_browser'), False, _check_guide_content),
    Check('guide_groups', 'content', 'Every merged channel in the guide can record', 'the guide merged channels',
          CHEAP,
          'The guide row looks normal, but recording from it produces no file.',
          Link('Merged channels', 'channel_groups.groups_page'), False, _check_guide_groups,
          setup=('A recording already reconnects to its own channel when the feed drops, '
                 'without any of this. To have it move to another copy of the channel '
                 'instead, put the same channel from more than one source into a merged '
                 'channel, switch Recording on for them, and add it to the guide. The '
                 'TV Guide health check, which ChannelBin keeps by itself, records nothing, '
                 'so it is not counted here.')),
    Check('channels_tested', 'content', 'The channels your merged channels switch between have been checked',
          'the health checks on merged channels', CHEAP,
          'An untested feed has no measured format, so a merged channel cannot rank it or fail over to '
          'it with any confidence.',
          Link('Merged channels', 'channel_groups.groups_page'), True, _check_channels_tested),
    Check('search_index', 'content', 'Channel and program search are indexed',
          'the search indexes', CHEAP,
          'Search still works, but it scans every row instead of using the index, which can '
          'take several seconds on a large channel list.',
          Link('Maintenance', 'system.maintenance'), True, _check_search_index),

    # ── Being told ────────────────────────────────────────────────────────
    Check('notify_any', 'told', 'Something is set up to tell you',
          'your notification services', CHEAP,
          "You can see in ChannelBin if there's an error, but no external notifications "
          'are enabled.',
          Link('Notifications', 'settings.notifications_settings'), True, _check_notify_any),
    Check('notify_delivers', 'told', 'Each enabled service can actually deliver',
          'notification delivery', ON_DEMAND,
          'A service that is set up but failing sends nothing, and the app thinks you were '
          'told.',
          Link('Notifications', 'settings.notifications_settings'), True, _check_notify_delivers,
          'Sends a real message through each service. Runs only when you ask.'),
    Check('alerts_unread', 'told', 'No unread errors', 'unread errors', CHEAP,
          'These are errors you have not seen yet. The Alerts badge already counts them, so '
          'they do not add to the count beside Readiness in the menu.',
          Link('Alerts', 'alerts.alert_center'), True, _check_alerts_unread, None, True),
)

CHECKS_BY_ID = {c.id: c for c in CHECKS}

# ─────────────────────────────────────────────────────────────────────────────
# THE CAPABILITY REGISTRY
# ─────────────────────────────────────────────────────────────────────────────
#: The same checks read as things a person might want to do. Order is fixed and Record is
#: first: the verdict sentence already names the worst thing, and a list that reorders
#: itself between visits is one nobody can learn (`dev/changelog/950`).
#:
#: Every check stands behind at least one capability. The capability list is the only view
#: of them the page draws, so a check behind none of them is a check nobody can see, and
#: `tests/test_readiness_registry.py` fails on one.
Capability = namedtuple('Capability', 'id label needs')

CAPABILITIES = (
    Capability('record', 'Record a program',
               _cap('ffmpeg', 'storage_dvr', 'storage_space', 'db_write', 'accounts_any',
                    'account_login', 'guide_content')),
    Capability('schedule', 'Start scheduled recordings on time',
               _cap('scheduler', 'db_write', 'timezone', 'account_sync')),
    Capability('guide', 'See what is on',
               _cap('epg_loaded', 'guide_content', 'account_sync', 'accounts_any')),
    # Not "survive a feed dropping": every recording reconnects to its own channel, set up
    # or not, and a first-time user read "nothing is set up" minutes after a recording had
    # done exactly that (dev/changelog/1271). What a group adds is a second feed to move to.
    Capability('failover', 'Move to a backup channel if a feed dies mid-recording',
               _cap('guide_groups', 'ffprobe', 'channels_tested')),
    Capability('convert', 'Convert a finished recording to MP4',
               _cap('ffmpeg', 'ffmpeg_build', 'gpu_encoder')),
    Capability('measure', 'Measure how good a recording was', _cap('ffprobe')),
    # Answers for its own folders, and only those: storage_dirs would also block it over a
    # broken backup folder (dev/changelog/1366).
    Capability('shots', 'Take screenshots and live thumbnails',
               _cap('ffmpeg', 'ffmpeg_build', 'storage_images')),
    Capability('search', 'Search your channels and programs quickly', _cap('search_index')),
    Capability('notify', 'Be told when something breaks',
               _cap('notify_any', 'notify_delivers')),
    Capability('files', 'Save thumbnails, screenshots, backups and diagnostics',
               _cap('storage_images', 'storage_dirs')),
    Capability('safe', 'Keep the database safe and the login working',
               _cap('db_local', 'db_write', 'secret_key', 'auth_gate', 'proxy_trust')),
    Capability('clear', 'See every error', _cap('alerts_unread')),
    Capability('tv', 'Watch your channels and merged channels from a third-party IPTV player',
               _cap('output_feed', 'gpu_overlay', 'player_api')),
    Capability('outside', 'Reach the IPTV output, the MCP server or ChannelBin TV from outside '
               'your home network',
               _cap('public_port')),
)

# ─────────────────────────────────────────────────────────────────────────────
# On-demand results, and the nav summary cache
# ─────────────────────────────────────────────────────────────────────────────
_lock = threading.Lock()
#: {check id: {'status','tested','found','action','detail','at'}} for the ON_DEMAND checks.
#: Process-wide and deliberately not persisted: it answers "what happened when you last
#: asked", and a restart has genuinely un-asked the question.
_ondemand: dict = {}
#: The nav counts, cached so a 15-second poll in three open tabs does not re-evaluate nine
#: times a minute. Never holds an on-demand result it forced - it reads whatever _ondemand
#: already has.
_nav_cache: dict = {}
NAV_CACHE_SECONDS = 30


def reset_for_tests():
    """Drop every process-global answer. Called by tests/support/app.py."""
    with _lock:
        _ondemand.clear()
        _nav_cache.clear()


# ─────────────────────────────────────────────────────────────────────────────
# Silencing
# ─────────────────────────────────────────────────────────────────────────────
def ignored_check_ids() -> set:
    """The checks the user has told this install not to count. Unknown ids are dropped."""
    import json
    from . import db
    from .database import UserPref
    pref = db.session.get(UserPref, IGNORED_PREF_KEY)
    if not pref or not pref.value:
        return set()
    try:
        stored = json.loads(pref.value)
    except ValueError:
        log.warning('readiness: %s is not valid JSON; treating it as empty', IGNORED_PREF_KEY)
        return set()
    if not isinstance(stored, list):
        return set()
    return {cid for cid in stored if cid in CHECKS_BY_ID}


def set_check_ignored(check_id: str, ignored: bool) -> set:
    """Silence or un-silence one check. Returns the new set.

    Refuses a check whose registry entry says it may not be silenced - the enforcement has
    to be here rather than in the template, because a button the UI does not draw is still
    a route somebody can POST to (CLAUDE.md's server-side enforcement rule).
    """
    import json
    from . import db
    from .database import UserPref
    from .db_utils import retry_on_locked
    check = CHECKS_BY_ID.get(check_id)
    if check is None:
        raise KeyError(check_id)
    if not check.ignorable:
        raise ValueError(f'{check_id} cannot be silenced')

    @retry_on_locked()
    def _save_and_commit():
        pref = db.session.get(UserPref, IGNORED_PREF_KEY)
        if pref is None:
            pref = UserPref(key=IGNORED_PREF_KEY)
            db.session.add(pref)
        try:
            current = set(json.loads(pref.value)) if pref.value else set()
        except ValueError:
            current = set()
        current = {cid for cid in current if cid in CHECKS_BY_ID}
        if ignored:
            current.add(check_id)
        else:
            current.discard(check_id)
        pref.value = json.dumps(sorted(current))
        db.session.commit()
        return current

    with _lock:
        _nav_cache.clear()
    return _save_and_commit()


# ─────────────────────────────────────────────────────────────────────────────
# Evaluation
# ─────────────────────────────────────────────────────────────────────────────
def _resolve(check, ctx, stored):
    """One check's state, given what has been run. NOT_RUN is decided here and nowhere else.

    An ON_DEMAND check that nobody has asked for has no verdict and must never borrow the
    one it would have had, which is why this never calls `check.run` for it.
    """
    if check.cost == ON_DEMAND:
        answer = stored.get(check.id)
        if answer is None:
            return Result(NOT_RUN, 'Not run yet',
                          'No answer yet'), None
        return Result(answer['status'], answer['tested'], answer['found'],
                      answer.get('action'), answer.get('detail')), answer.get('at')
    try:
        return check.run(ctx), None
    except Exception as exc:                              # noqa: BLE001 - reported, not swallowed
        # A check that raises is the one thing that must never read as a pass. UNKNOWN is
        # exactly that state, and the exception reaches the user rather than only the log.
        log.exception('readiness: check %s raised', check.id)
        return Result(UNKNOWN, 'The check itself failed to run',
                      f'{type(exc).__name__}: {exc}'), None


def _capability_state(cap, by_id, headline=False):
    """A capability's own state, over the checks that still count.

    Two calls the module docstring argues for, both applied here: an ignored check is not
    consulted at all, and NOT_RUN does not drag the capability down while UNKNOWN does.
    `headline=True` also leaves out advisory checks, for the verdict and the nav counts; a
    capability standing only on advisory checks then reads as CAN there.
    """
    rows = [by_id[cid] for cid in cap.needs if cid in by_id]
    counted = [r for r in rows if not r['ignored'] and not (headline and r['advisory'])]
    blockers = [r for r in counted if r['status'] == PROBLEM]
    soft = [r for r in counted if r['status'] == ATTENTION]
    unsure = [r for r in counted if r['status'] == UNKNOWN]
    nothing = [r for r in counted if r['status'] == NOTHING]
    not_run = [r for r in counted if r['status'] == NOT_RUN]
    if blockers:
        state = CANNOT
    elif soft:
        state = DEGRADED
    elif unsure:
        state = CAP_UNKNOWN
    elif nothing:
        # Anything with nothing to look at means the capability is not set up, not that it
        # works. A fresh install has no groups, so "survive a feed dropping" is neither a
        # yes nor a failure - claiming Yes because the other two checks passed would be the
        # page's worst possible lie.
        state = NOT_SET_UP
    else:
        state = CAN
    return {
        'id': cap.id,
        'label': cap.label,
        'state': state,
        'mark': CAP_MARK[state],
        'needs': [r['id'] for r in rows],
        'blockers': [r['id'] for r in blockers],
        'degraded': [r['id'] for r in soft],
        'unknown': [r['id'] for r in unsure],
        'nothing': [r['id'] for r in nothing],
        'not_run': [r['id'] for r in not_run],
        'ignored': [r['id'] for r in rows if r['ignored']],
    }


def _verdict(caps, rows, counts):
    """The sentence, which is the whole point of the page.

    Written server-side rather than in the browser because it is the headline this feature
    exists to produce, and a headline is worth asserting on in a test. `caps` and `counts`
    are the headline ones, advisory checks left out; a green verdict names what an advisory
    check found instead, so a nudge the headline does not count is still said.
    """
    verdict = _headline(caps, rows, counts)
    if verdict['level'] == 'ok':
        nudges = [r['found'] for r in rows
                  if r['advisory'] and not r['ignored'] and r['status'] in (PROBLEM, ATTENTION)]
        if nudges:
            verdict['sub'] += ' Also: ' + '; '.join(nudges) + '.'
    return verdict


def _headline(caps, rows, counts):
    blocked = [c for c in caps if c['state'] == CANNOT]
    degraded = [c for c in caps if c['state'] == DEGRADED]
    unsure = [c for c in caps if c['state'] == CAP_UNKNOWN]
    by_id = {r['id']: r for r in rows}
    if blocked:
        first = blocked[0]
        rest = len(blocked) - 1
        lower = first['label'][0].lower() + first['label'][1:]
        tail = (f', and {rest} other {plural(rest, "thing")} '
                f'{plural(rest, "is", "are")} blocked too') if rest else ''
        return {'level': 'bad', 'mark': 'failed',
                'head': f'Not ready: you cannot {lower}{tail}',
                'sub': by_id[first['blockers'][0]]['without']}
    if degraded:
        # The check's own `without`, with nothing in front of it. A `without` says what stops
        # working, so a sentence about what still works cannot precede it without
        # contradicting it (dev/docs/BUGS.md 2026-10-31 @ 05:31:19 PM).
        first = degraded[0]
        return {'level': 'warn', 'mark': 'warning',
                'head': (f'Ready to record, but {len(degraded)} '
                         f'{plural(len(degraded), "thing needs", "things need")} attention'),
                'sub': by_id[first['degraded'][0]]['without']}
    if unsure:
        n = len(unsure)
        return {'level': 'warn', 'mark': 'unknown',
                'head': f'{n} {plural(n, "thing")} could not be checked',
                'sub': ('Nothing is known to be broken, but these checks did not get an '
                        'answer, so it is not known whether this install is ready.')}
    if counts[NOT_RUN]:
        n = counts[NOT_RUN]
        return {'level': 'ok', 'mark': 'ok',
                'head': 'Ready to record',
                'sub': (f'Everything checked so far is fine. {n} {plural(n, "check")} '
                        f'{plural(n, "waits", "wait")} until you run {plural(n, "it", "them")}, '
                        'because each one starts a process, logs in to a provider or sends '
                        'a message.')}
    return {'level': 'ok', 'mark': 'ok',
            'head': 'Ready: everything you would want to do works',
            'sub': (f'All {counts["counted"]} checks passed: ffmpeg, storage, the database, '
                    'your accounts, the guide and notifications.')}


def evaluate(ctx=None, ignored=None, pseudonymize=False) -> dict:
    """The whole payload: every check, every capability, the verdict and the nav counts.

    `pseudonymize` names accounts and groups by id rather than by the name the user chose,
    for the support bundle. It reaches cheap checks only: an on-demand answer was written
    when it ran, and the bundle's own account-name sweep is what covers it.
    """
    if ignored is None:
        ignored = ignored_check_ids()
    if ctx is None:
        ctx = Context(pseudonymize=pseudonymize)
    with _lock:
        stored = dict(_ondemand)

    rows = []
    for check in CHECKS:
        result, ran_at = _resolve(check, ctx, stored)
        action = result.action
        rows.append({
            'id': check.id,
            'advisory': check.advisory,
            'area': check.area,
            'label': check.label,
            'short': check.short,
            'cost': check.cost,
            'status': result.status,
            'tested': result.tested,
            'found': result.found,
            'without': check.without,
            'note': check.note,
            'setup': check.setup,
            'detail': result.detail,
            'ignorable': check.ignorable,
            'ignored': check.id in ignored,
            'last_run': ran_at,
            # One click here, or a link to the page that owns it - never both on one row.
            'action': ({'label': action.label, 'urls': list(action.urls),
                        'accounts': action.accounts}
                       if action is not None else None),
            'link': ({'label': check.link.label,
                      'url': _url(check.link.endpoint, **({'q': check.link.q} if check.link.q
                                                          else {}))}
                     if action is None and check.link else None),
        })

    by_id = {r['id']: r for r in rows}
    caps = [_capability_state(cap, by_id) for cap in CAPABILITIES]
    headline_caps = [_capability_state(cap, by_id, headline=True) for cap in CAPABILITIES]
    counted = [r for r in rows if not r['ignored']]
    counts = _status_counts(counted)
    counts['ignored'] = len(rows) - len(counted)
    nav = nav_counts(headline_caps)
    with _lock:
        _nav_cache.update({'at': datetime.utcnow(), 'value': nav})
    payload = {
        'checks': rows,
        'capabilities': caps,
        # What the nav counts were taken over, so a page that explains those numbers names
        # the same capabilities they count (app/setup_steps.py::page).
        'headline_capabilities': headline_caps,
        'verdict': _verdict(headline_caps, rows,
                            _status_counts([r for r in counted if not r['advisory']])),
        'counts': counts,
        'nav': nav,
        'areas': [{'id': aid, 'label': label} for aid, label in AREAS],
        'generated_at': datetime.utcnow().isoformat(),
        # The page re-reads itself while this is on, so the row follows the queue.
        'sync_queue_active': ctx.sync_queue is not None,
    }
    payload['report'] = report_text(payload)
    return payload


def _status_counts(rows):
    counts = {status: sum(1 for r in rows if r['status'] == status) for status in STATUSES}
    counts['counted'] = len(rows)
    return counts


def report_text(payload) -> str:
    """The plain-text report: what the card's Copy report button copies and what the
    support bundle ships as readiness.txt.

    Built here, from the same payload the card draws, so it is the one rendering of it -
    a check, capability or wording change reaches both copies with no edit to either
    (dev/changelog/1010).
    """
    lines = ['ChannelBin readiness check', f"Generated {payload['generated_at']}", '',
             payload['verdict']['head'], payload['verdict']['sub'], '',
             '## What this install can and cannot do']
    for cap in payload['capabilities']:
        lines.append(f"  [{CAP_REPORT_WORD[cap['state']]}] {cap['label']}")
    lines.append('')
    for area in payload['areas']:
        lines.append(f"## {area['label']}")
        for row in payload['checks']:
            if row['area'] != area['id']:
                continue
            tag = STATUS_LABELS[row['status']] + (', ignored' if row['ignored'] else '')
            lines.append(f"  [{tag}] {row['label']}")
            lines.append(f"      checked: {row['tested']}")
            lines.append(f"      found:   {row['found']}")
            if row['status'] not in (READY, NOTHING):
                lines.append(f"      cost:    {row['without']}")
            if row['status'] == NOTHING and row['setup']:
                lines.append(f"      set up:  {row['setup']}")
        lines.append('')
    return '\n'.join(lines)


def nav_counts(caps) -> dict:
    """{'blocked': n, 'degraded': n, ...} - what the Readiness nav link counts.

    Capabilities, not checks: one broken binary blocks four capabilities, and a tally of
    checks would read as four alarms for one problem. An ignored check has already been
    left out of every capability's state, so it cannot reach this. The labels ride along
    so the badge can say which capabilities it is counting: a count that rose during a
    first sync with nothing beside it to say why is the defect dev/changelog/1292 fixed.
    """
    blocked = [c['label'] for c in caps if c['state'] == CANNOT]
    degraded = [c['label'] for c in caps if c['state'] == DEGRADED]
    return {
        'blocked': len(blocked),
        'degraded': len(degraded),
        'blocked_labels': blocked,
        'degraded_labels': degraded,
    }


def cached_nav():
    """The nav counts if a fresh answer is cached, otherwise None. Never evaluates: the
    context processor that renders the menu at first paint runs after a page has loaded its
    rows, and the evaluation's write probe would roll every one of them back."""
    with _lock:
        cached = dict(_nav_cache)
    if cached.get('at') and (datetime.utcnow() - cached['at']).total_seconds() < NAV_CACHE_SECONDS:
        return cached['value']
    return None


def nav_summary() -> dict:
    """The nav counts for the /api/nav-status poll, cached for NAV_CACHE_SECONDS.

    Cached because every open browser tab asks every 15 seconds and the answer costs a
    statvfs, a mount-table read and a handful of counts. Never runs an on-demand check -
    it reads whatever has already been asked for, so a poll can never spawn a process or
    open a provider connection.
    """
    cached = cached_nav()
    if cached is not None:
        return cached
    try:
        return evaluate()['nav']
    except Exception as exc:                              # noqa: BLE001 - never break the poll
        log.warning('readiness: nav summary failed: %s', exc)
        return {'blocked': 0, 'degraded': 0, 'blocked_labels': [], 'degraded_labels': []}


def _store_ondemand(check_id, result):
    """The one write into _ondemand."""
    with _lock:
        _ondemand[check_id] = {
            'status': result.status,
            'tested': result.tested,
            'found': result.found,
            'detail': result.detail,
            'action': result.action,
            'at': datetime.utcnow().isoformat(),
        }
        _nav_cache.clear()


def _run_and_store(check_id, ctx):
    check = CHECKS_BY_ID[check_id]
    result, _ = _resolve(check._replace(cost=CHEAP), ctx, {})
    _store_ondemand(check_id, result)
    return result


def run_check(check_id: str) -> dict:
    """Run one ON_DEMAND check now and store its answer. Returns the fresh payload."""
    check = CHECKS_BY_ID.get(check_id)
    if check is None:
        raise KeyError(check_id)
    if check.cost != ON_DEMAND:
        raise ValueError(f'{check_id} runs on every evaluation and is not asked for')
    ctx = Context()
    _run_and_store(check_id, ctx)
    return evaluate(ctx=ctx)


def record_gpu_overlay(device, trial):
    """Store an overlay trial's answer as the gpu_overlay line (toolchain.check_gpu_overlay)."""
    _store_ondemand('gpu_overlay', _gpu_overlay_result(device, trial))


def record_gpu_trial(device, trial):
    """Store a GPU trial's answer as the gpu_encoder line. Called by
    toolchain.check_gpu_encoder() on every trial, so a conversion's pre-flight, a settings
    save, the startup trial and the button all land in the same place (dev/changelog/1127)."""
    _store_ondemand('gpu_encoder', _gpu_trial_result(device, trial))


#: The config keys that move the gpu_encoder answer. A save touching one re-answers it at
#: once rather than leaving the line describing a setting that is no longer in force.
GPU_CONFIG_KEYS = ('recording.post_process.video_encoder',
                   'recording.post_process.video_codec',
                   'recording.post_process.vaapi_device', 'ffmpeg.path')


def refresh_gpu_checks(cfg=None):
    """Re-answer the GPU lines now, from a settings save or from startup.

    With the GPU encoder on, that is the build listing and the trial encode - both
    processes, and both allowed here because saving a setting or starting the app is
    something a person did, not a page someone looked at. With it off, the gpu_encoder
    line re-answers "not in use" without spawning anything. Needs only the config and the
    toolchain, so it builds that much rather than a whole Context (which probes every
    folder and writes to the database).

    Returns the gpu_encoder Result, or None when the encoder is software.
    """
    from types import SimpleNamespace
    from .config import load_config
    from .postprocessor import VIDEO_ENCODER_VAAPI
    from .toolchain import describe_tools
    if cfg is None:
        cfg = load_config()
    ctx = SimpleNamespace(cfg=cfg, tools=describe_tools(
        cfg['ffmpeg'].get('path', 'ffmpeg'), cfg['ffmpeg'].get('ffprobe_path', '')))
    on = (cfg['recording'].get('post_process', {}).get('video_encoder', 'software')
          == VIDEO_ENCODER_VAAPI)
    if on:
        _run_and_store('ffmpeg_build', ctx)
    result = _run_and_store('gpu_encoder', ctx)
    return result if on else None


def start_gpu_trial_at_startup(app, cfg):
    """With the GPU encoder on, answer the GPU lines once per boot, on a background thread.

    _ondemand is process memory, so without this every restart - every image update - put
    "Not run yet" back on a GPU install until somebody pressed the button or a conversion
    happened to run. A thread, so a slow or hanging device never delays startup. Returns
    the thread, or None when the encoder is software. create_app() calls it only alongside
    the live scheduler, so a test app never spawns it (dev/changelog/1127).
    """
    from .postprocessor import VIDEO_ENCODER_VAAPI
    if (cfg['recording'].get('post_process', {}).get('video_encoder', 'software')
            != VIDEO_ENCODER_VAAPI):
        return None

    def _run():
        with app.app_context():
            try:
                refresh_gpu_checks(cfg)
            except Exception:                         # noqa: BLE001 - a daemon thread's last word
                log.exception('readiness: the startup GPU trial raised')

    thread = threading.Thread(target=_run, name='gpu-trial-startup', daemon=True)
    thread.start()
    return thread


def pending_ondemand_ids() -> list:
    """The ON_DEMAND checks nobody has asked for yet, in registry order."""
    with _lock:
        stored = set(_ondemand)
    return [c.id for c in CHECKS if c.cost == ON_DEMAND and c.id not in stored]
