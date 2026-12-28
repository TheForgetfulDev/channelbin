"""Live channel preview: watch or listen to a channel's stream in the browser.

A verification tool, not a viewer - the question it answers is "is this the right channel,
and does it play right now?" before a scheduled recording relies on it. One ffmpeg
stream-copies the channel into a rolling HLS window on local disk (proc_utils.
build_preview_cmd), the routes in app/routes/preview.py serve the playlist and segments,
and the browser plays them (hls.js, or Safari natively). The stream URL and its
credentials never reach the browser: it only ever sees this app's own URLs.

Rules this module enforces, each of which a test in tests/test_preview.py guards:

* A preview holds a provider connection slot ('preview' kind, app/connection_limits.py)
  and yields it to a recording the moment one needs it - before a channel test does,
  because a look is worth less than a measurement (recorder._try_acquire_slot_with_
  preemption). It never exceeds the account's limit: at the limit it is refused, naming
  what holds the slots.
* One preview at a time, app-wide. Starting a second stops the first (REASON_REPLACED).
  A single-user app does not need two, and one live session is state anyone can read.
* Every way a preview can end releases the slot, stops ffmpeg and removes the segment
  directory, and every one has a name the modal shows: the user's Stop, the tab closing
  (a beacon, then the idle reaper as the backstop), the idle timeout, the hard cap, ffmpeg
  exiting on its own, connect timeout, preemption, replacement, app shutdown.
* Nothing here feeds the health score or writes a database row. A preview is not an
  observation.
* Video is a stream copy unless the viewer asks for a re-encode after the browser could not
  decode the copy (dev/changelog/1461). A re-encode runs on the GPU only, never as a CPU
  encode; it is refused, with the reason, when no GPU encodes here or while a recording is
  being converted, and a re-encoding session is stopped by name the moment a conversion
  starts, because the conversion comes first. Every other rule above applies to it unchanged.
  It decodes on the GPU too, deinterlacing there only a source known to be interlaced; when
  ffmpeg dies of the GPU path, the session restarts once decoding on the CPU and says so
  (decode_note), so the picture keeps playing and the viewer knows why (dev/changelog/1688).
  recording.post_process.vaapi_decode is the conversions' switch and does not reach here: the
  one-time restart is the guard.
* "Capture screenshot" on the channel page is a preview too (capture_frame): it reads a
  frame out of the live preview of that channel when one is playing, and otherwise opens a
  short capture session through the same start path - same slot, same refusals, same
  preemption, same teardown - and ends it as soon as one segment exists. A capture session
  never replaces the preview someone is watching; the one-at-a-time rule is about watched
  sessions (dev/changelog/1160).

* A session's source is a channel or a recording's finished file (start_file_playback,
  dev/changelog/1314). A file session holds no provider connection, so nothing about slots,
  preemption or account blocks applies to it; it is still the one watched session, it ends
  on its own at the end of the file, and it has no hard cap - the cap bounds a provider
  connection, and the idle reaper still catches a closed tab. Seeking is starting a new
  session at the new offset, which replaces the old one before its ffmpeg starts.
* A file session over a recording still capturing may follow the segment the recorder is
  writing (CapturePlace, dev/changelog/1316). The recorder never learns it is there: the
  reaper reads its live state and ends the follower, by name, when that segment is left or
  the capture stops, and the player starts the next session itself.
* A feed session (start_feed_preview, dev/changelog/1645) plays one of ChannelBin's own channels
  on the IPTV output - a group, a sports channel, an Up next channel - as an IPTV player gets
  it, waiting screen included: it starts a real output play (output_feed.start_session with
  preview=True) and a pump thread feeds that play's bytes into the HLS segmenter. The play, not
  the session, holds the provider seat, and only while it carries a game, so the waiting screen
  and Up next use no connection; a recording preempts or moves it as it would a player's. The
  segmenter is restarted at every output_feed.SOURCE_MARK - a new round - because one ffmpeg
  does not follow a codec change inside its input, and the player re-attaches to each round.
  Every end stops the round's ffmpeg and the play; a play that ends on its own ends the session
  as REASON_PLAY_ENDED with the play's own reason.

Session state is process-local (like recorder._active): a restart kills the ffmpeg this
process owned, so there is nothing to recover. Full reasoning: dev/changelog/1018.
"""
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from flask import current_app

from . import capture_readers
from . import connection_limits as connlim
from .account_links import (is_credential_refusal, is_resolution_failure,
                            note_refusal_for_holder, render_held_login,
                            roll_host_for_channel)
from .config import resolve_ffmpeg_path
from .proc_utils import (FEED_PREVIEW_SEGMENT_RE, PREVIEW_PLAYLIST, PREVIEW_SEGMENT_RE,
                         build_feed_preview_cmd, build_file_playback_cmd, build_preview_cmd,
                         feed_preview_names, iter_stderr_error_lines, read_stderr_tail,
                         stderr_cause, strip_level_tag, terminate_or_kill)
from .recording_story import http_answer, plain_cause
from .session_reaper import SessionReaper
from .url_utils import mask_creds_in_text

log = logging.getLogger(__name__)

STATE_STARTING = 'STARTING'   # ffmpeg launched, no playable playlist yet
STATE_READY = 'READY'         # the playlist lists at least one segment
STATE_STOPPED = 'STOPPED'     # ended; `reason` says why
STATES = (STATE_STARTING, STATE_READY, STATE_STOPPED)

# Why a session stopped. Every terminal path names one of these, and REASON_TEXT is what
# the modal shows for it - a preview that ends says why, or it is a number nobody can
# explain (CLAUDE.md principle 1).
REASON_USER = 'user'
REASON_IDLE = 'idle'
REASON_MAX_DURATION = 'max_duration'
REASON_CONNECT_TIMEOUT = 'connect_timeout'
REASON_PREEMPTED = 'preempted'
REASON_FFMPEG_EXITED = 'ffmpeg_exited'
REASON_REPLACED = 'replaced'
REASON_SHUTDOWN = 'shutdown'
REASON_LAUNCH_FAILED = 'launch_failed'
REASON_CAPTURED = 'captured'
# File sessions only.
REASON_FILE_END = 'file_end'
REASON_PAST_END = 'past_end'
REASON_READ_FAILED = 'read_failed'
# Sessions following a segment the recorder is writing (dev/changelog/1316).
REASON_SEGMENT_CHANGED = 'segment_changed'
REASON_CAPTURE_STOPPED = 'capture_stopped'
# A follower giving way to the recording it reads (app/capture_readers.py, dev/changelog/2321):
# off a segment that stalled, or off the recording for good after a second stall.
REASON_GAVE_WAY = 'gave_way'
REASON_RECORDING_FIRST = 'recording_first'
# Re-encoding sessions only (dev/changelog/1461).
REASON_CONVERSION_STARTED = 'conversion_started'
# Feed sessions only (dev/changelog/1645): the IPTV output's play ended on its own.
REASON_PLAY_ENDED = 'play_ended'

REASON_TEXT = {
    REASON_USER: 'Stopped.',
    REASON_IDLE: 'Stopped - nothing has played this preview for a while.',
    REASON_MAX_DURATION: 'Stopped - a preview runs for a limited time. Start it again to keep watching.',
    REASON_CONNECT_TIMEOUT: 'Could not connect - the stream sent nothing playable in time.',
    REASON_PREEMPTED: 'Stopped - a recording needed this connection.',
    REASON_FFMPEG_EXITED: 'The stream ended or dropped.',
    REASON_REPLACED: 'Stopped - another preview was started.',
    REASON_SHUTDOWN: 'Stopped - the app is restarting.',
    REASON_LAUNCH_FAILED: 'Could not start ffmpeg.',
    REASON_CAPTURED: 'Stopped - the screenshot was taken.',
    REASON_FILE_END: 'Reached the end of the recording.',
    REASON_PAST_END: 'Nothing to play from there - it is past the end of the file.',
    REASON_READ_FAILED: 'ffmpeg stopped reading the recording\'s file.',
    REASON_SEGMENT_CHANGED: 'The recording moved on to a new segment file.',
    REASON_CAPTURE_STOPPED: 'The recording stopped capturing.',
    REASON_GAVE_WAY: capture_readers.DROPPED_TEXT,
    REASON_RECORDING_FIRST: capture_readers.ENDED_TEXT,
    REASON_CONVERSION_STARTED: ('Stopped - a recording started converting, and a conversion comes '
                                'before a re-encoded picture. Try again once it has finished.'),
    REASON_PLAY_ENDED: 'The IPTV output stopped playing it.',
}

# Where a channel's wording does not fit a feed session.
FEED_REASON_TEXT = {
    REASON_CONNECT_TIMEOUT: 'Stopped - the IPTV output sent nothing playable in time.',
    REASON_FFMPEG_EXITED: 'The preview\'s ffmpeg stopped reading the IPTV output.',
}

# Where a channel's wording does not fit a recording's file.
FILE_REASON_TEXT = {
    REASON_IDLE: 'Stopped - nothing has played this recording for a while.',
    REASON_CONNECT_TIMEOUT: 'Stopped - ffmpeg read nothing playable from the file in time.',
    REASON_REPLACED: 'Stopped - a channel preview or another playback was started.',
}

# Where a follower's wording differs from a finished file's.
FOLLOW_REASON_TEXT = {
    REASON_CONNECT_TIMEOUT: 'Stopped - the capture wrote nothing ffmpeg could play to its '
                            'segment file in time.',
}

# How long a follower may take to its first playable segment. A capture's ffmpeg writes its
# file in 256 KiB blocks, so a low-bitrate channel grows in steps several seconds apart and
# the follower needs a few of them before it can cut its first segment: measured 0.4-6 s at
# 1.5-8 Mbps and 17-21 s at 270 kbps (dev/changelog/1316). An audio-only channel is slower
# still, so the channel preview's connect timeout would end a follower that is working.
FOLLOW_START_SECONDS = 60.0

SOURCE_CHANNEL = 'channel'
SOURCE_FILE = 'file'
SOURCE_FEED = 'feed'

# How long a feed session's round may go without a playable segment: from the play starting or
# a source mark to the first segment of the next round. Longer than a channel's connect timeout,
# because the play itself may spend that long failing over between channels before it sends
# anything (output_feed.CONNECT_TIMEOUT_SECONDS per channel).
FEED_ROUND_START_SECONDS = 60.0


@dataclass(frozen=True)
class CapturePlace:
    """Where a file session over a recording that is still capturing sits on the recording's
    timeline (app/playback.py::capture_timeline). `base` is the position the segment file
    starts at; `span_end` where it ends, None while it is being written. `follow_state` is the
    recorder's live state when the file is the one being written: the session then follows it
    and ends when that state stops being the recording's, or moves to another segment - read
    from the recorder's in-memory state, which the recorder never learns is being read.
    `live` says the session was started at the live edge rather than at a position."""
    segment_number: int
    base: float
    span_end: Optional[float] = None
    follow_state: Optional[object] = None
    live: bool = False

# A file session's window spans at least this long, so a pause shorter than it resumes from
# the segments still on disk. recording-player.js stops a session paused for longer than
# PAUSE_HOLD_S (30 s) and restarts it where it was.
FILE_WINDOW_SECONDS = 60

# What a session is for. A WATCH session is the modal's player; a CAPTURE session exists
# only until capture_frame() has one segment to take a frame from.
PURPOSE_WATCH = 'watch'
PURPOSE_CAPTURE = 'capture'

# How long capture_frame() waits beyond the connect timeout for the reaper to settle a
# capture session one way or the other. The reaper enforces the connect timeout itself;
# this is only the backstop against waiting forever if it never gets to.
_CAPTURE_WAIT_MARGIN = 5.0

# Audio a browser decodes as delivered. Anything else known (ac3, eac3, mp2, dts...) is
# re-encoded to AAC by build_preview_cmd; an UNKNOWN codec (never tested) is copied, because
# 99% of this install's tested channels are AAC and a needless re-encode costs more than a
# rare failed first try that the modal names.
BROWSER_AUDIO_CODECS = frozenset({'aac', 'mp3'})


def audio_needs_transcode(codec) -> bool:
    if not codec:
        return False
    return str(codec).strip().lower() not in BROWSER_AUDIO_CODECS


CONVERSION_FIRST = ('A recording is being converted right now, and a conversion comes before a '
                    're-encoded picture. Try again once it has finished.')


def deinterlace_for(interlaced) -> bool:
    """Whether a GPU-decoding re-encode deinterlaces, from a stored measurement
    (ChannelTest.interlaced, Recording.recorded_interlaced, RecordingSegment.probe_interlaced).
    Only a source known to be interlaced is: deinterlace_vaapi at field rate doubles every
    frame of a progressive one (60 to 120, measured, dev/changelog/1687), so unknown plays as it
    is, as progressive does."""
    if interlaced is True:
        return True
    if interlaced is False:
        return False
    return False   # None: never measured, and not deinterlaced either


def gpu_decode_failure(stderr_path: str) -> str:
    """The first error line of a GPU-decoding ffmpeg's stderr that blames the GPU path, or ''.
    The conversion's own judgment (postprocessor.names_gpu_failure) over error-level lines only,
    so a stream that dropped or a provider that refused is never mistaken for one."""
    from .postprocessor import names_gpu_failure
    for line in iter_stderr_error_lines(stderr_path):
        if names_gpu_failure(line):
            return line
    return ''


def _latest_test(channel_id):
    """The channel's latest ChannelTest, or None: its own or, for a row a health check
    covered through another account's copy, that copy's (app/test_lookup.py) - the codec
    and scan type it reads are the stream's."""
    from .test_lookup import latest_tests_by_channel
    return latest_tests_by_channel([channel_id]).get(channel_id)


def _latest_interlaced(channel_id):
    """The channel's latest test's interlaced answer: True, False or None (no test, or the
    test could not tell)."""
    latest = _latest_test(channel_id)
    return latest.interlaced if latest else None


def reencode_device(cfg: dict) -> tuple:
    """May a re-encode start right now: (device, '') when it may, ('', why not) when it may not.

    Asked in this order so the answer is the true one and the GPU is never touched while a
    conversion runs: the configured render node must exist, no conversion may be running
    (a conversion comes first, on the GPU or the CPU), and the node must pass the trial encode
    the conversion itself runs (toolchain.check_gpu_encoder, cached once it passes). There is
    no CPU encode to fall back to: one measured 347% of the dev box's CPU at 1080p60
    (dev/changelog/1018). The trial never reports to the GPU alert or Readiness: both are kept
    per device for the codec conversions use, so an H.264 pass here would clear an alert that
    HEVC fails (the defect report=False exists for, dev/changelog/1184), and a box that chose
    the CPU would be told its conversions fell back to it. The refusal says what failed."""
    from .postprocessor import has_active_conversion
    from .toolchain import check_gpu_encoder

    pp = (cfg.get('recording') or {}).get('post_process') or {}
    device = str(pp.get('vaapi_device') or '').strip()
    if not device or not os.path.exists(device):
        where = f' at {device}' if device else ''
        return '', ('ChannelBin re-encodes only on a GPU, and there is no GPU device'
                    f'{where} (recording.post_process.vaapi_device).')
    if has_active_conversion():
        return '', CONVERSION_FIRST
    trial = check_gpu_encoder(resolve_ffmpeg_path(cfg['ffmpeg']['path']), device, 'h264',
                              report=False)
    if not trial.ok:
        return '', (f'ChannelBin re-encodes only on a GPU, and a test encode through {device} '
                    f'failed: {trial.error}')
    return device, ''


class PreviewRefused(Exception):
    """A preview could not start; `message` is user-facing prose, `status` the HTTP code."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class PreviewSession:
    id: str
    channel_id: int
    channel_name: str
    account_id: int
    dir: str
    stderr_path: str
    transcode_audio: bool
    idle_timeout: float
    # None: no hard cap (a file session).
    max_seconds: Optional[float]
    connect_timeout: float
    proc: Optional[subprocess.Popen] = None
    state: str = STATE_STARTING
    reason: Optional[str] = None
    detail: str = ''
    started_mono: float = 0.0
    ready_mono: Optional[float] = None
    last_seen_mono: Optional[float] = None
    # Set by preempt_for_account() while proc is still None - the acquire-to-Popen window.
    # start_preview() re-reads it after Popen and kills its own ffmpeg rather than run it
    # on a slot a recording already took (the tester's G1 fix, DESIGN-concurrency.md 5.1).
    preempted: bool = False
    playlist_fetches: int = 0
    purpose: str = PURPOSE_WATCH
    # The Flask app this session was started under. _check() runs on the reaper thread
    # with no context of its own; the one thing it needs one for is the host roll after a
    # start failure, which reads and writes the database.
    app: Optional[object] = field(default=None, repr=False)
    # The login the session's seat was on at launch (None: the account's own pool). Kept
    # here because the seat is released before the start failure's stderr is read, and a
    # credential refusal has to be stamped on the login that was actually sent.
    login_id: Optional[int] = None
    # The login whose own host list the launch was rendered from (None: the account's), which
    # a resolution failure rolls (DESIGN-account-providers.md §14.6).
    host_login_id: Optional[int] = None
    source: str = SOURCE_CHANNEL
    # Whose player a watched session is for: '' is the website's, anything else one ChannelBin
    # TV's (tv_owner()). A watched session replaces only its own owner's, so a TV playing a
    # recording never ends the website's preview or another TV's (dev/changelog/2321).
    owner: str = ''
    # File sessions: the recording, the file (never sent to the browser) and where in it this
    # session was started. source_done records that ffmpeg reached the end of the file and
    # exited cleanly; the session stays up until the player has fetched what is left.
    recording_id: Optional[int] = None
    recording_name: str = ''
    file_path: str = field(default='', repr=False)
    offset: float = 0.0
    source_done: bool = False
    # Set when the session is over a recording still capturing; `following` when its ffmpeg
    # reads a segment file the recorder is still writing, and so never reaches an end.
    capture: Optional[CapturePlace] = field(default=None, repr=False)
    following: bool = False
    # The video is re-encoded on the GPU (dev/changelog/1461); the session yields to a
    # conversion.
    reencode: bool = False
    # The re-encode's decoding: on the GPU until it dies of it, then once on the CPU
    # (dev/changelog/1688). `decode_note` is what the session says about that restart;
    # `cpu_command` builds the CPU-decoding command from the segment number the window has
    # reached. `restarted_mono` restarts the connect clock for the relaunched ffmpeg.
    gpu_decode: bool = False
    deinterlace: bool = False
    decode_note: str = ''
    cpu_command: Optional[object] = field(default=None, repr=False)
    restarted_mono: Optional[float] = None
    # Feed sessions: the round that died decoding on the GPU was taken off (`restarted_from`, so
    # the pump and the reaper, which both notice a dead round, agree it was); the pump starts the
    # next one, on the CPU, with the next bytes.
    restart_round: bool = False
    restarted_from: Optional[object] = field(default=None, repr=False)
    # Feed sessions: the feed id, the output's play (output_feed.RelaySession), the round its
    # segmenter is on and when that round began, what the play is playing as the round began,
    # the render node each round re-encodes on, and the config each round is built from.
    feed_id: Optional[int] = None
    relay: Optional[object] = field(default=None, repr=False)
    round_no: int = 0
    round_started_mono: float = 0.0
    now_playing: str = ''
    reencode_device: str = field(default='', repr=False)
    cfg: Optional[dict] = field(default=None, repr=False)
    # _finish() claims a session under _lock and tears it down under _teardown_lock, so a
    # second finisher blocks until the first is done rather than returning early.
    _finishing: bool = False
    _teardown_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def live(self) -> bool:
        return self.state != STATE_STOPPED

    @property
    def playlist_path(self) -> str:
        if self.source == SOURCE_FEED:
            return os.path.join(self.dir, feed_preview_names(self.round_no)[0])
        return os.path.join(self.dir, PREVIEW_PLAYLIST)

    @property
    def label(self) -> str:
        if self.source == SOURCE_FEED:
            return f'IPTV output feed {self.feed_id} ({self.channel_name})'
        if self.source == SOURCE_FILE and self.capture is not None:
            where = 'following' if self.following else f'from {self.offset:.0f}s of'
            return (f'recording {self.recording_id} ({self.recording_name}), {where} segment '
                    f'{self.capture.segment_number}')
        if self.source == SOURCE_FILE:
            return f'recording {self.recording_id} ({self.recording_name}) from {self.offset:.0f}s'
        return f'channel {self.channel_id} ({self.channel_name})'

    def reason_text(self) -> str:
        if not self.reason:
            return ''
        if self.following and self.reason in FOLLOW_REASON_TEXT:
            return FOLLOW_REASON_TEXT[self.reason]
        if self.source == SOURCE_FEED and self.reason in FEED_REASON_TEXT:
            return FEED_REASON_TEXT[self.reason]
        if self.source == SOURCE_FILE and self.reason in FILE_REASON_TEXT:
            return FILE_REASON_TEXT[self.reason]
        return REASON_TEXT.get(self.reason, '')

    def to_dict(self) -> dict:
        now = time.monotonic()
        return {
            'session_id': self.id,
            'owner': self.owner,
            'source': self.source,
            'channel_id': self.channel_id,
            'channel_name': self.channel_name,
            'recording_id': self.recording_id,
            'offset': self.offset,
            'source_done': self.source_done,
            'following': self.following,
            'capture': ({'segment_number': self.capture.segment_number,
                         'base': self.capture.base, 'span_end': self.capture.span_end,
                         'live': self.capture.live} if self.capture else None),
            'state': self.state,
            'reason': self.reason,
            'reason_text': self.reason_text(),
            'detail': self.detail,
            'transcode_audio': self.transcode_audio,
            'reencode': self.reencode,
            'gpu_decode': self.gpu_decode,
            'decode_note': self.decode_note,
            'feed_id': self.feed_id,
            'round': self.round_no,
            'now_playing': self.now_playing,
            'elapsed_seconds': round(now - self.started_mono, 1) if self.started_mono else 0,
            'max_seconds': self.max_seconds,
        }


_lock = threading.Lock()
#: One recording playback starts at a time for an owner ({owner: lock}, made under _lock). Between
#: "end the session being watched" and "the new one is registered with its ffmpeg" a second start
#: for the same owner would find nothing to end, and each of any number sent together would keep
#: an ffmpeg of its own; a TV's token reaches this from the public port. One lock per owner, so
#: one TV's seek (which waits for its old ffmpeg to end) holds up no other TV's start. Never
#: taken with _lock held.
_file_start_locks: dict = {}
# session id -> PreviewSession. At most one is live; ended ones are kept (bounded) so the
# browser can still ask WHY the session it was playing stopped after the playlist is gone.
_sessions: dict = {}
_KEEP_ENDED = 5
_REAP_INTERVAL = 0.5


def tv_owner(device_id: int) -> str:
    """PreviewSession.owner for the ChannelBin TV `device_id`."""
    return f'tv:{device_id}'


def _live_locked(purpose: Optional[str] = PURPOSE_WATCH, owner: Optional[str] = '') -> Optional[PreviewSession]:
    """The live session of `purpose` (None: of any purpose) that is `owner`'s (None: anyone's).
    There is at most one WATCH session per owner, the website's being owner ''; capture
    sessions sit beside it for the few seconds they run."""
    for s in _sessions.values():
        if s.live and (purpose is None or s.purpose == purpose) and (owner is None or s.owner == owner):
            return s
    return None


def live_session(purpose: Optional[str] = PURPOSE_WATCH, owner: Optional[str] = '') -> Optional[PreviewSession]:
    with _lock:
        return _live_locked(purpose, owner)


def all_sessions() -> list:
    """Every session still kept, live or ended."""
    with _lock:
        return list(_sessions.values())


def owner_sessions(owner: str) -> list:
    """Every session of `owner` still kept, live or ended, oldest first."""
    with _lock:
        return [s for s in _sessions.values() if s.owner == owner]


def stop_owner(owner: str, reason: str = REASON_USER, forget: bool = False) -> int:
    """End every live session of `owner`. How many it ended. `forget` also drops its ended
    sessions, for an owner that is gone and will never ask why one stopped."""
    with _lock:
        live = [s for s in _sessions.values() if s.live and s.owner == owner]
    ended = sum(1 for s in live if _finish(s, reason))
    if forget:
        with _lock:
            for s in [s for s in _sessions.values() if s.owner == owner and not s.live]:
                _sessions.pop(s.id, None)
    return ended


def get_session(session_id: str) -> Optional[PreviewSession]:
    with _lock:
        return _sessions.get(session_id)


def _prune_ended_locked():
    # Kept per owner, so a TV skipping about in a recording never pushes out the ended session
    # the website's player is about to ask after.
    by_owner: dict = {}
    for s in _sessions.values():
        if not s.live:
            by_owner.setdefault(s.owner, []).append(s)
    for ended in by_owner.values():
        for s in ended[:-_KEEP_ENDED] if len(ended) > _KEEP_ENDED else []:
            _sessions.pop(s.id, None)


def start_preview(channel_id: int, reencode: bool = False) -> PreviewSession:
    """Start previewing `channel_id`, stopping any preview already being watched. Raises
    PreviewRefused with a user-facing message (404 unknown channel, 409 account at its
    connection limit or a re-encode that may not start, 500 the directory or ffmpeg could not
    be created). Requires an app context; the returned session is already registered and
    reaped. `reencode` re-encodes the video on the GPU (reencode_device())."""
    return _launch(channel_id, PURPOSE_WATCH, reencode=reencode)


def _launch(channel_id: int, purpose: str, reencode: bool = False) -> PreviewSession:
    """The one start path for both purposes: slot, refusal prose, ffmpeg, the
    acquire-to-Popen preemption window and the reaper are identical for a capture."""
    from . import db
    from .config import load_config
    from .database import Channel
    from .recorder import resolve_capture_pacing

    cfg = load_config()
    pcfg = cfg.get('preview', {}) or {}
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        raise PreviewRefused('Channel not found', 404)
    if channel.stream_carried is False:
        # Nothing opens a channel none of the subscriptions lists
        # (DESIGN-provider-lineups.md 4.2); a screenshot is a preview and is refused too.
        from .provider_channels import NOT_CARRIED_WORDS
        raise PreviewRefused(f'Not opened: {NOT_CARRIED_WORDS}. It can be played again as '
                             f'soon as a sync lists it.', 409)
    account = channel.account
    device = ''
    if reencode:
        # Asked before the watched session is replaced, so a refusal leaves it playing.
        device, why = reencode_device(cfg)
        if not device:
            raise PreviewRefused(why, 409)
    interlaced = None
    if purpose == PURPOSE_WATCH:
        latest = _latest_test(channel_id)
        transcode_audio = audio_needs_transcode(latest.audio_codec if latest else None)
        interlaced = latest.interlaced if latest else None
    else:
        # Nobody hears a capture, so its audio is copied whatever the codec.
        transcode_audio = False
    # The channel's own pacing answer, then the Settings default - the same resolution a
    # recording's unbounded segment gets, so a channel that needs -re to play gets it here too.
    pace, _source = resolve_capture_pacing(cfg, channel.pace_realtime, 0)

    if purpose == PURPOSE_WATCH:
        watched = live_session(PURPOSE_WATCH)
        if watched is not None:
            _finish(watched, REASON_REPLACED)

    session = PreviewSession(
        id=secrets.token_urlsafe(12),
        channel_id=channel.id,
        channel_name=channel.name,
        account_id=channel.account_id,
        dir='',
        stderr_path='',
        transcode_audio=transcode_audio,
        idle_timeout=float(pcfg.get('idle_timeout_seconds', 15)),
        max_seconds=float(pcfg.get('max_seconds', 600)),
        connect_timeout=float(pcfg.get('connect_timeout_seconds', 20)),
        started_mono=time.monotonic(),
        purpose=purpose,
        app=current_app._get_current_object(),
        reencode=bool(device),
        gpu_decode=bool(device),
        deinterlace=deinterlace_for(interlaced),
    )
    # Registered BEFORE the slot is taken, so a recording preempting in the window between
    # acquire and Popen finds something to flag rather than nothing (see `preempted`).
    with _lock:
        _sessions[session.id] = session
        _prune_ended_locked()

    verb = 'preview' if purpose == PURPOSE_WATCH else 'capture a screenshot'
    if not connlim.try_acquire(channel.account_id, 'preview', session.id):
        from .account_blocks import blocked_reason
        from .account_links import unusable_reason
        off = unusable_reason(channel.account_id, account.name, capital=True)
        if off:
            _finish(session, REASON_LAUNCH_FAILED, detail='every host or login turned off')
            raise PreviewRefused(f'{off}. Turn one on on its account page to {verb} here.', 409)
        blocked = blocked_reason(channel.account_id, account.name, capital=True)
        if blocked:
            _finish(session, REASON_LAUNCH_FAILED, detail='account blocked')
            raise PreviewRefused(f'{blocked}. Unblock it on its '
                                 f'account page to {verb} here.', 409)
        who = connlim.describe_holders(channel.account_id)
        _finish(session, REASON_LAUNCH_FAILED, detail='account at its connection limit')
        raise PreviewRefused(
            f'{account.name} is at its connection limit right now'
            + (f' ({who} is using it)' if who else '') + '. Stop or wait for it to finish.', 409)

    try:
        session.dir = tempfile.mkdtemp(prefix='channelbin-preview-', dir=pcfg.get('dir') or None)
    except OSError as exc:
        _finish(session, REASON_LAUNCH_FAILED, detail=str(exc))
        raise PreviewRefused(f'Could not create the preview directory: {exc}', 500)
    session.stderr_path = os.path.join(session.dir, 'ffmpeg.stderr')

    # The seat just taken may be on one of the account's listed logins: the capture is
    # launched with that login's credentials, never the URL's own, so the seat and the
    # credentials the provider sees are the same login (app/account_links.py).
    launch_url, session.login_id, session.host_login_id, _carrier = render_held_login(
        channel.stream_url, channel.account_id, 'preview', session.id)

    def command(gpu_decode, start_number=0):
        return build_preview_cmd(cfg, launch_url, session.dir,
                                 segment_seconds=int(pcfg.get('segment_seconds', 2)),
                                 transcode_audio=transcode_audio, pace_realtime=pace,
                                 reencode_device=device or None, gpu_decode=gpu_decode,
                                 deinterlace=session.deinterlace, start_number=start_number)
    if session.gpu_decode:
        session.cpu_command = lambda start_number: command(False, start_number)
    cmd = command(session.gpu_decode)
    log.info('Preview %s (%s): channel %d (%s)%s - %s', session.id, purpose, channel.id,
             channel.name, _encoding_note(session), mask_creds_in_text(' '.join(cmd)))
    try:
        # stderr to a file, never a pipe: an undrained pipe once deadlocked every recording
        # in this app (dev/changelog/430), and the tail is what the modal shows on exit.
        with open(session.stderr_path, 'wb') as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=err)
    except OSError as exc:
        detail = mask_creds_in_text(str(exc))
        log.error('Preview %s: could not start ffmpeg: %s', session.id, detail)
        _finish(session, REASON_LAUNCH_FAILED, detail=detail)
        raise PreviewRefused(f'Could not start ffmpeg: {detail}', 500)

    with _lock:
        session.proc = proc
        preempted = session.preempted
    if preempted:
        # A recording took the slot while ffmpeg was launching. Never run slotless.
        _finish(session, REASON_PREEMPTED)
        raise PreviewRefused(REASON_TEXT[REASON_PREEMPTED], 409)
    _ensure_reaper()
    return session


def _encoding_note(session: PreviewSession) -> str:
    if session.reencode:
        decoded = 'GPU' if session.gpu_decode else 'CPU'
        deint = ', deinterlaced' if session.gpu_decode and session.deinterlace else ''
        return f' re-encoded on the GPU (decoded on the {decoded}{deint})'
    return ' with audio re-encoded to AAC' if session.transcode_audio else ''


def start_file_playback(recording_id: int, recording_name: str, path: str, offset: float,
                        transcode_audio: bool,
                        capture: Optional[CapturePlace] = None,
                        reencode: bool = False, interlaced=None, owner: str = '') -> PreviewSession:
    """Play a recording's finished file from `offset` seconds, replacing whatever session is
    being watched - a channel preview, or this recording's own session at its old offset,
    which is what a seek is. The caller has already decided the file may be played and
    resolved `path` from the recording's row (app/playback.py); nothing here reads a path
    from a request.

    Takes no connection slot: no provider is involved, so nothing can preempt it and it can
    preempt nothing. Raises PreviewRefused (500) when the directory or ffmpeg cannot be
    created. The old session is torn down - its ffmpeg dead - before the new one launches,
    so two readers never share the file.

    `capture` places a session over a recording that is still capturing; with a
    `follow_state` the file is the segment being written and ffmpeg follows it from `offset`.
    `reencode` re-encodes the video on the GPU (reencode_device()); a refusal is a
    PreviewRefused (409) raised before the session being watched is touched. `interlaced` is
    the file's stored answer (True, False or None), which decides whether a GPU-decoding
    re-encode deinterlaces (deinterlace_for()).

    `owner` is whose player it is for (PreviewSession.owner): the session it replaces is that
    owner's own and nobody else's. A follower takes its place among the recording's readers
    first (capture_readers.join()); refused there, it is a PreviewRefused (409) raised before
    the session being watched is touched."""
    from .config import load_config

    cfg = load_config()
    pcfg = cfg.get('preview', {}) or {}
    segment_seconds = int(pcfg.get('segment_seconds', 2))
    device = ''
    if reencode:
        device, why = reencode_device(cfg)
        if not device:
            raise PreviewRefused(why, 409)
    with _lock:
        turn = _file_start_locks.setdefault(owner, threading.Lock())
    with turn:
        return _start_file_playback(cfg, pcfg, segment_seconds, device, recording_id, recording_name,
                                    path, offset, transcode_audio, capture, interlaced, owner)


def _start_file_playback(cfg, pcfg, segment_seconds, device, recording_id, recording_name, path,
                         offset, transcode_audio, capture, interlaced, owner) -> PreviewSession:
    """start_file_playback() past its refusals, one caller at a time for an owner."""
    session_id = secrets.token_urlsafe(12)
    following = bool(capture and capture.follow_state is not None)
    if following:
        refused = capture_readers.join(recording_id, session_id, capture.segment_number)
        if refused:
            raise PreviewRefused(refused, 409)
    try:
        watched = live_session(PURPOSE_WATCH, owner)
        if watched is not None:
            _finish(watched, REASON_REPLACED)
    except BaseException:
        # No session exists yet to give the place back when it ends, and a reader nobody is
        # would count every stall of the recording as watched (capture_readers.recorder_stalled).
        if following:
            capture_readers.leave(recording_id, session_id)
        raise

    session = PreviewSession(
        id=session_id,
        owner=owner,
        channel_id=None,
        channel_name='',
        account_id=None,
        dir='',
        stderr_path='',
        transcode_audio=transcode_audio,
        idle_timeout=float(pcfg.get('idle_timeout_seconds', 15)),
        max_seconds=None,
        connect_timeout=float(pcfg.get('connect_timeout_seconds', 20)),
        started_mono=time.monotonic(),
        source=SOURCE_FILE,
        recording_id=recording_id,
        recording_name=recording_name,
        file_path=path,
        offset=float(offset),
        capture=capture,
        following=following,
        reencode=bool(device),
        gpu_decode=bool(device),
        deinterlace=deinterlace_for(interlaced),
    )
    if session.following:
        session.connect_timeout = max(session.connect_timeout, FOLLOW_START_SECONDS)
    with _lock:
        _sessions[session.id] = session
        _prune_ended_locked()

    try:
        session.dir = tempfile.mkdtemp(prefix='channelbin-preview-', dir=pcfg.get('dir') or None)
    except OSError as exc:
        _finish(session, REASON_LAUNCH_FAILED, detail=str(exc))
        raise PreviewRefused(f'Could not create the playback directory: {exc}', 500)
    session.stderr_path = os.path.join(session.dir, 'ffmpeg.stderr')

    list_size = max(6, -(-FILE_WINDOW_SECONDS // max(segment_seconds, 1)))

    def command(gpu_decode, start_number=0):
        # A restart picks up where the window got to: a re-encode cuts a segment every
        # segment_seconds (reencode_keyframes), so that is within one segment of it.
        return build_file_playback_cmd(cfg, path, session.dir,
                                       offset=session.offset + start_number * segment_seconds,
                                       segment_seconds=segment_seconds, list_size=list_size,
                                       transcode_audio=transcode_audio, follow=session.following,
                                       reencode_device=device or None, gpu_decode=gpu_decode,
                                       deinterlace=session.deinterlace,
                                       start_number=start_number)
    if session.gpu_decode:
        session.cpu_command = lambda start_number: command(False, start_number)
    cmd = command(session.gpu_decode)
    log.info('Playback %s: %s%s - %s', session.id, session.label, _encoding_note(session),
             ' '.join(cmd))
    try:
        # stderr to a file, never a pipe (dev/changelog/430); its tail names a read failure.
        with open(session.stderr_path, 'wb') as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=err)
    except OSError as exc:
        log.error('Playback %s: could not start ffmpeg: %s', session.id, exc)
        _finish(session, REASON_LAUNCH_FAILED, detail=str(exc))
        raise PreviewRefused(f'Could not start ffmpeg: {exc}', 500)
    with _lock:
        ended = not session.live or session._finishing
        if not ended:
            session.proc = proc
    if ended:
        # Stopped while its ffmpeg was starting (a TV removed, the API switched off): the
        # teardown saw no process, so this one is nobody's to stop but ours.
        terminate_or_kill(proc, hard=True)
        with session._teardown_lock:
            pass                # a teardown still running has finished with the directory
        if session.dir:
            shutil.rmtree(session.dir, ignore_errors=True)
        raise PreviewRefused(session.reason_text() or 'The playback was stopped as it started.', 409)
    _ensure_reaper()
    return session


def start_feed_preview(feed_id: int, reencode: bool = False) -> PreviewSession:
    """Preview `feed_id` - a group, a sports channel or an Up next channel on the IPTV output - as an
    IPTV player gets it, replacing whatever session is being watched. Raises PreviewRefused with a
    user-facing message: the play's own refusal (404 for a feed id the output does not serve, 409
    when nothing can play, 503 at "IPTV players at once"), 409 for a re-encode that may not start,
    500 when the directory cannot be made. Requires an app context; the returned session is
    registered and reaped, and its pump is running.

    The session holds no seat: the play is a real one and takes its own, only while it carries a
    game (output_feed.start_session(preview=True)). The watched session is replaced before the play
    starts, so a preview already holding the one play "IPTV players at once" allows gives its place
    to this one."""
    from . import output_feed
    from .config import load_config

    cfg = load_config()
    pcfg = cfg.get('preview', {}) or {}
    device = ''
    if reencode:
        device, why = reencode_device(cfg)
        if not device:
            raise PreviewRefused(why, 409)
    watched = live_session(PURPOSE_WATCH)
    if watched is not None:
        _finish(watched, REASON_REPLACED)

    session = PreviewSession(
        id=secrets.token_urlsafe(12),
        channel_id=None,
        channel_name='',
        account_id=None,
        dir='',
        stderr_path='',
        transcode_audio=True,
        idle_timeout=float(pcfg.get('idle_timeout_seconds', 15)),
        max_seconds=float(pcfg.get('max_seconds', 600)),
        connect_timeout=max(float(pcfg.get('connect_timeout_seconds', 20)), FEED_ROUND_START_SECONDS),
        started_mono=time.monotonic(),
        source=SOURCE_FEED,
        feed_id=feed_id,
        reencode=bool(device),
        reencode_device=device,
        gpu_decode=bool(device),
        cfg=cfg,
    )
    session.round_started_mono = session.started_mono
    with _lock:
        _sessions[session.id] = session
        _prune_ended_locked()
    try:
        session.dir = tempfile.mkdtemp(prefix='channelbin-preview-', dir=pcfg.get('dir') or None)
    except OSError as exc:
        _finish(session, REASON_LAUNCH_FAILED, detail=str(exc))
        raise PreviewRefused(f'Could not create the preview directory: {exc}', 500)

    try:
        relay = output_feed.start_session(feed_id, output_feed.PREVIEW_CLIENT, cfg, preview=True)
    except output_feed.FeedRefused as exc:
        _finish(session, REASON_LAUNCH_FAILED, detail=exc.message)
        raise PreviewRefused(exc.message, exc.status)
    # Handed over under the lock _finish() claims under: a stop that claimed first finds no play
    # and the play is stopped here; one that claims after finds it on the session.
    with _lock:
        ending = not session.live or session._finishing
        if not ending:
            session.relay = relay
            session.channel_name = relay.label
            session.now_playing = _feed_now_playing(relay)
    if ending:
        output_feed.stop_session(relay.id, output_feed.REASON_CLIENT_GONE,
                                 detail='The preview in ChannelBin ended as the play started.')
        raise PreviewRefused(session.reason_text() or REASON_TEXT[REASON_REPLACED], 409)
    log.info('Preview %s: %s through play %s, now on %s%s', session.id, session.label, relay.id,
             session.now_playing, _encoding_note(session))
    threading.Thread(target=_pump, args=(session,), daemon=True,
                     name=f'preview-pump-{session.id}').start()
    _ensure_reaper()
    return session


def _feed_now_playing(relay) -> str:
    """What the output's play is on right now, in the words the preview shows."""
    if relay.own_picture:
        return relay.own_picture_name
    return f'"{relay.channel_name}"' if relay.channel_name else 'the stream'


def _pump(session: PreviewSession) -> None:
    """Feed the output's play into the session's segmenter until either ends: a new round at the
    first bytes after each source mark, a write into the round's ffmpeg for everything else. The
    play's own reader drains the provider whatever happens here, so a slow segmenter can only fill
    the play's ring (output_feed.Ring), never stall a provider read. When the play ends on its own
    the session ends REASON_PLAY_ENDED with the play's reason; a round's ffmpeg that stops taking
    input ends it REASON_FFMPEG_EXITED with its exit code and stderr; when the session ends first,
    its _finish() stops the play with the preview's reason before the body here is closed, so the
    play's record names why. Never joined: it ends by itself within a second of either side
    stopping (output_feed.stream's take timeout), and _finish() can run on it."""
    from . import output_feed
    relay = session.relay
    body = output_feed.stream(relay, marks=True)
    pending = True       # the next bytes start a round
    exhausted = False    # the play ended on its own
    try:
        for chunk in body:
            if not session.live or session._finishing:
                break
            if chunk is output_feed.SOURCE_MARK:
                if not pending:
                    _end_round(session)
                    pending = True
                continue
            proc = _round_for(session, pending)
            pending = False
            if proc is None:
                break
            try:
                proc.stdin.write(chunk)
            except (OSError, ValueError):
                # Killed by a stop (a closed pipe), or it exited on its own: _segmenter_died()
                # tells the two apart, restarts one that died decoding on the GPU and names any
                # other. The chunk that found it dead is dropped; the next starts the new round.
                if _segmenter_died(session, proc):
                    continue
                break
        else:
            exhausted = True
    finally:
        with _lock:
            finishing = session._finishing
        if finishing:
            # The finisher stops the play with the preview's reason; closing the body first would
            # end it as a player gone, with nothing said.
            with session._teardown_lock:
                pass
        body.close()
    with _lock:
        ended_first = exhausted and session.live and not session._finishing and not relay.live
    if ended_first:
        said = relay.reason_text() or relay.reason or ''
        _finish(session, REASON_PLAY_ENDED, detail=' '.join(t for t in (said, relay.detail) if t))


def _round_for(session: PreviewSession, pending: bool):
    """The round's ffmpeg the pump writes the next chunk into, starting one first when the pump is
    `pending` (a source mark, or the play's first bytes) or a round that died decoding on the GPU
    was taken off (_restart_round_on_cpu, which the reaper may do between any two lines here: the
    flag and the process are read under one lock). None when the session is ending or a round
    could not start, which ends the pump."""
    for _ in range(2):   # a restart happens once, so a second pass is the most there can be
        with _lock:
            if session.restart_round:
                session.restart_round = False
                pending = True
        if pending:
            if not _start_round(session):
                return None
            pending = False
        with _lock:
            proc = session.proc
            again = proc is None and session.restart_round
        if not again:
            return proc
    return None


def _segmenter_died(session: PreviewSession, proc) -> bool:
    """The pump could not write into `proc`. Unless a stop or a source mark took it off the session
    (both clear session.proc first), it stopped taking input on its own: a round that died decoding
    on the GPU is restarted on the CPU (True: the pump carries on into the next round); any other
    ends the session by name with its exit code and stderr, before the play is let go, so the
    play's record says the preview ended and why. One that is still running but not reading is
    killed here."""
    with _lock:
        ours = session.proc is proc and session.live and not session._finishing
        restarted = session.restarted_from is proc   # the reaper took it off for a restart
    if restarted:
        return True
    if not ours:
        return False
    try:
        rc = proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        rc = None
    if rc and _restart_round_on_cpu(session, proc):
        return True
    tail = read_stderr_tail(session.stderr_path) if session.stderr_path else ''
    said = f'ffmpeg exited with code {rc}' if rc is not None else 'ffmpeg stopped reading the IPTV output'
    _finish(session, REASON_FFMPEG_EXITED, detail=said + (f': {tail}' if tail else ''))
    return False


def _start_round(session: PreviewSession) -> bool:
    """Start the next round's segmenter, reading stdin. False when the session is ending, or when
    ffmpeg could not start, which ends it by name."""
    with _lock:
        if not session.live or session._finishing:
            return False
        session.round_no += 1
        round_no = session.round_no
        session.state = STATE_STARTING
        session.round_started_mono = time.monotonic()
        session.ready_mono = None
        session.now_playing = _feed_now_playing(session.relay)
    pcfg = session.cfg.get('preview', {}) or {}
    stderr_path = os.path.join(session.dir, f'ffmpeg-r{round_no:03d}.stderr')
    with _lock:
        gpu_decode = session.gpu_decode
    deinterlace = _round_deinterlace(session) if gpu_decode else False
    cmd = build_feed_preview_cmd(session.cfg, session.dir, round_no,
                                 segment_seconds=int(pcfg.get('segment_seconds', 2)),
                                 reencode_device=session.reencode_device or None,
                                 gpu_decode=gpu_decode, deinterlace=deinterlace)
    try:
        # stderr to a file, never a pipe (dev/changelog/430); stdin is the pump's to write.
        with open(stderr_path, 'wb') as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
    except OSError as exc:
        log.error('Preview %s: could not start round %d: %s', session.id, round_no, exc)
        _finish(session, REASON_LAUNCH_FAILED, detail=str(exc))
        return False
    with _lock:
        adopt = session.live and not session._finishing
        if adopt:
            session.proc = proc
            session.stderr_path = stderr_path
    if not adopt:
        _kill_round(proc)
        return False
    log.info('Preview %s: round %d, %s - %s', session.id, round_no, session.now_playing, ' '.join(cmd))
    return True


def _round_deinterlace(session: PreviewSession) -> bool:
    """Whether this round's GPU decode deinterlaces: from the latest test of the channel the
    play is on as the round starts. ChannelBin's own pictures (a waiting screen, an Up next
    picture, a picture-in-picture card) are progressive. A failed read is unknown, which is not deinterlaced, and is logged."""
    relay = session.relay
    if relay is None or relay.own_picture or relay.app is None:
        return False
    from sqlalchemy.exc import SQLAlchemyError
    try:
        with relay.app.app_context():
            return deinterlace_for(_latest_interlaced(relay.channel_id))
    except SQLAlchemyError as exc:
        log.warning('Preview %s: could not read whether channel %s is interlaced, so this round is '
                    'not deinterlaced: %s', session.id, relay.channel_id, exc)
        return False


def _kill_round(proc) -> None:
    """Stop one round's segmenter. Killed outright, and killed BEFORE its stdin is closed: a pump
    blocked writing into a segmenter that stopped reading holds the pipe's lock, so a close first
    would wait on that write forever, and the kill is what ends the write."""
    if proc is None:
        return
    terminate_or_kill(proc, hard=True)
    try:
        proc.stdin.close()
    except (OSError, ValueError):
        pass   # already closed by a write that failed, or by the other finisher


def _end_round(session: PreviewSession) -> None:
    """A source mark: stop this round's segmenter and delete its files. The session goes back to
    STARTING, so the player lets go of the round and waits for the next one."""
    with _lock:
        proc, round_no = session.proc, session.round_no
        session.proc = None
        if session.live and not session._finishing:
            session.state = STATE_STARTING
            session.round_started_mono = time.monotonic()
    _kill_round(proc)
    _drop_round_files(session, round_no)
    log.info('Preview %s: round %d ended - the IPTV output moved to another source', session.id, round_no)


def _drop_round_files(session: PreviewSession, round_no: int) -> None:
    """Delete one finished round's playlist and segments."""
    prefix = feed_preview_names(round_no)[0].rsplit('.', 1)[0]
    try:
        names = os.listdir(session.dir)
    except OSError:
        names = []   # the directory went with a stop; nothing left to delete
    for name in names:
        if name.startswith(prefix):
            try:
                os.unlink(os.path.join(session.dir, name))
            except OSError:
                pass   # already gone


#: What a session restarted on the CPU says, then ffmpeg's own line.
GPU_DECODE_RESTART_NOTE = ('The GPU could not decode this {what}, so ChannelBin restarted it '
                           'decoding on the CPU. ffmpeg said: {line}')


def _restart_note(session: PreviewSession, line: str) -> str:
    what = {SOURCE_FILE: 'recording', SOURCE_FEED: 'stream'}.get(session.source, 'channel')
    return GPU_DECODE_RESTART_NOTE.format(what=what, line=strip_level_tag(line))


def _next_segment_number(session: PreviewSession) -> int:
    """The number after the last segment the window's playlist lists; 0 when it lists none."""
    names = _listed_segments(session.playlist_path)
    if not names:
        return 0
    return int(re.search(r'(\d+)', names[-1]).group(1)) + 1


def _restart_on_cpu(session: PreviewSession, proc) -> bool:
    """A channel or file session's ffmpeg, decoding on the GPU, exited: when its error lines
    blame the GPU path, relaunch it once decoding on the CPU into the same window and seat, and
    put why on the session. True when this took the session over - relaunched it, or ended it
    by name when the relaunch could not start; False leaves the exit to the caller's own rules.
    The dead ffmpeg is already reaped (the caller's poll() returned its code); the new one is
    on the session before anything can stop it, or killed here when a stop got there first."""
    if not session.gpu_decode or session.cpu_command is None:
        return False
    line = gpu_decode_failure(session.stderr_path)
    if not line:
        return False
    with _lock:
        ours = (session.proc is proc and session.live and not session._finishing
                and session.gpu_decode)
        if ours:
            session.gpu_decode = False
    if not ours:
        return False
    line = mask_creds_in_text(line)
    note = _restart_note(session, line)
    start_number = _next_segment_number(session)
    stderr_path = os.path.join(session.dir, 'ffmpeg-cpu.stderr')
    cmd = session.cpu_command(start_number)
    log.warning('Preview %s: %s - the GPU decode died (%s); restarting it decoding on the CPU '
                'from segment %d - %s', session.id, session.label, line, start_number,
                mask_creds_in_text(' '.join(cmd)))
    try:
        # stderr to a file, never a pipe (dev/changelog/430).
        with open(stderr_path, 'wb') as err:
            new = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=err)
    except OSError as exc:
        _finish(session, REASON_LAUNCH_FAILED,
                detail=f'{note}\nThe restart could not start ffmpeg: {mask_creds_in_text(str(exc))}')
        return True
    with _lock:
        adopt = session.live and not session._finishing
        if adopt:
            session.proc = new
            session.stderr_path = stderr_path
            session.decode_note = note
            session.restarted_mono = time.monotonic()
    if not adopt:
        terminate_or_kill(new, hard=True)
    return True


def _restart_round_on_cpu(session: PreviewSession, proc) -> bool:
    """A feed session's round, decoding on the GPU, died: when its error lines blame the GPU
    path, take the round off and have the pump start the next one decoding on the CPU, with the
    next bytes the play sends; the player re-attaches to it as to any new round. True when it
    did, or when the other thread (the pump or the reaper, whichever saw it second) already
    had: both notice a dead round, and the second must not end the session the first restarted.
    One round only: every round after it decodes on the CPU."""
    with _lock:
        if session.restarted_from is proc:
            return True
    if not session.gpu_decode:
        return False
    line = gpu_decode_failure(session.stderr_path)
    if not line:
        return False
    note = _restart_note(session, line)
    with _lock:
        ours = (session.proc is proc and session.live and not session._finishing
                and session.gpu_decode)
        if ours:
            session.gpu_decode = False
            session.decode_note = note
            session.proc = None
            session.restarted_from = proc
            session.restart_round = True
            session.state = STATE_STARTING
            session.round_started_mono = time.monotonic()
            round_no = session.round_no
    if not ours:
        return False
    _kill_round(proc)
    _drop_round_files(session, round_no)
    log.warning('Preview %s: %s - round %d died decoding on the GPU (%s); the next round decodes '
                'on the CPU', session.id, session.label, round_no, line)
    return True


# Ends that are no failure: logged at INFO, and a restart's decode_note stays off their detail.
_ROUTINE_ENDS = (REASON_USER, REASON_REPLACED, REASON_CAPTURED, REASON_FILE_END,
                 REASON_SEGMENT_CHANGED, REASON_CAPTURE_STOPPED, REASON_CONVERSION_STARTED,
                 REASON_PLAY_ENDED)


def _finish(session: PreviewSession, reason: str, detail: str = '') -> bool:
    """Tear down everything `session` acquired - ffmpeg, the connection slot, the segment
    directory - and only THEN mark it STOPPED with `reason`. The order is the contract:
    anything that reads STOPPED (the modal's poll, a Preview click that replaces this
    session and needs its slot back) can rely on the slot already being free. Idempotent:
    the first caller does the work and the rest block until it is done and return False,
    so the reaper, a Stop click and a preempting recording cannot fight over one session.
    Deliberately takes no database and no app context: run.py calls it from the shutdown
    signal handler."""
    with _lock:
        claimed = session.live and not session._finishing
        if claimed:
            session._finishing = True
            # Taken under _lock so no later caller can slip in ahead of the claimant.
            session._teardown_lock.acquire()
        proc = session.proc
        relay = session.relay
    if not claimed:
        with session._teardown_lock:
            return False
    quiet = reason in _ROUTINE_ENDS
    try:
        try:
            if session.source == SOURCE_FEED:
                # The play first, with the preview's reason, then the round: the pump closes the play's
                # body when the round's pipe breaks, and a play ended by that close says nothing.
                try:
                    if relay is not None:
                        _stop_play(relay, reason)
                finally:
                    _kill_round(proc)
            else:
                # A follower waiting at the end of a growing file does not act on the one SIGTERM
                # terminate_or_kill sends, so it would sit out the whole grace before the SIGKILL
                # (measured, dev/changelog/1316). Its output is a throwaway window with no
                # trailer to finish, and a seek waits on this teardown.
                terminate_or_kill(proc, hard=session.following)
        finally:
            try:
                if session.source == SOURCE_CHANNEL:
                    connlim.release(session.account_id, 'preview', session.id)
            finally:
                if session.following:
                    capture_readers.leave(session.recording_id, session.id)
                if session.dir:
                    shutil.rmtree(session.dir, ignore_errors=True)
        if session.decode_note and not quiet:
            # A failure after a restart on the CPU: the GPU death that caused the restart (and the
            # reconnect it took) is part of why, so it stays in what the viewer reads.
            detail = '\n'.join(t for t in (session.decode_note, detail) if t)
        with _lock:
            session.state = STATE_STOPPED
            session.reason = reason
            session.detail = detail
    finally:
        session._teardown_lock.release()
    level = logging.INFO if quiet else logging.WARNING
    log.log(level, 'Preview %s: %s stopped - %s%s', session.id, session.label, reason,
            f' ({detail})' if detail else '')
    return True


def _stop_play(relay, reason: str) -> None:
    """End a feed session's play and its seat, saying the preview ended and why. A play that has
    already ended (why this session is ending) is left as it is."""
    from . import output_feed
    why = REASON_TEXT.get(reason, reason)
    output_feed.stop_session(relay.id, output_feed.REASON_CLIENT_GONE,
                             detail=f'The preview in ChannelBin ended: {why}')


def stop_preview(session_id: str, reason: str = REASON_USER) -> bool:
    """Stop one session. False if it does not exist or had already stopped."""
    session = get_session(session_id)
    if session is None:
        return False
    return _finish(session, reason)


def stop_all(reason: str = REASON_SHUTDOWN) -> int:
    """Stop every live session, watched and capture alike. Returns how many were live."""
    with _lock:
        live = [s for s in _sessions.values() if s.live]
    for s in live:
        _finish(s, reason)
    return len(live)


def kill_all_previews():
    """Shutdown hook (run.py): stop the live preview so a restarted process never leaves an
    orphaned ffmpeg pulling a provider stream nobody is watching. No DB, signal-handler safe."""
    stop_all(REASON_SHUTDOWN)


def preempt_for_account(account_id: int) -> bool:
    """A recording on `account_id` needs the slot: stop every live session on that account,
    watched or capturing. Called by recorder._try_acquire_slot_with_preemption after
    connection_limits.preempt_previews_for_slot() stripped the slots. Flags a session even
    when its ffmpeg is not registered yet, for the same reason
    channel_tester.kill_active_test_for_account does: a match with proc=None means the
    session is inside its acquire-to-Popen window and must not launch on a stripped slot."""
    with _lock:
        matched = [s for s in _sessions.values() if s.live and s.account_id == account_id]
        for s in matched:
            s.preempted = True
        launched = [s for s in matched if s.proc is not None]
    for s in launched:
        _finish(s, REASON_PREEMPTED)
    return bool(matched)


def touch_playlist(session_id: str, round_no: Optional[int] = None) -> Optional[str]:
    """Path of the session's playlist for the route to serve, or None. A fetch is the
    player's heartbeat: it moves the idle clock, which is what lets a closed tab be
    noticed without the browser ever saying goodbye. A feed session serves only the round it
    is on (`round_no`), so a player still on the last one is told it is gone."""
    session = get_session(session_id)
    if session is None or not session.live:
        return None
    if session.source == SOURCE_FEED and round_no != session.round_no:
        return None
    path = session.playlist_path
    if not os.path.exists(path):
        return None
    with _lock:
        session.last_seen_mono = time.monotonic()
        session.playlist_fetches += 1
    return path


def segment_path(session_id: str, name: str) -> Optional[str]:
    """Path of one segment file, or None. `name` must match exactly what ffmpeg names its
    segments - anything else (a traversal, the stderr spool, the playlist) is None."""
    session = get_session(session_id)
    if session is None or not session.live:
        return None
    if session.source == SOURCE_FEED:
        m = FEED_PREVIEW_SEGMENT_RE.match(name or '')
        if m is None or int(m.group(1)) != session.round_no:
            return None
    elif not PREVIEW_SEGMENT_RE.match(name or ''):
        return None
    path = os.path.join(session.dir, name)
    if not os.path.isfile(path):
        return None
    with _lock:
        session.last_seen_mono = time.monotonic()
    return path


def _listed_segments(playlist_path: str) -> list:
    """The segment names the playlist lists, oldest first. A listed segment is complete:
    ffmpeg adds it only once it has closed the file."""
    try:
        with open(playlist_path, 'r', encoding='utf-8', errors='replace') as fh:
            return [ln.strip() for ln in fh if PREVIEW_SEGMENT_RE.match(ln.strip())]
    except OSError:
        return []


def _copy_listed_segment(session: PreviewSession, newest: bool, dest_dir: str) -> Optional[str]:
    """Copy one listed segment out of the session's window into `dest_dir` and return the
    copy's path, or None. Copied rather than read in place: the window deletes old segments
    as it rolls, and a preemption removes the whole directory."""
    names = _listed_segments(session.playlist_path)
    if not names:
        return None
    name = names[-1] if newest else names[0]
    dest = os.path.join(dest_dir, name)
    try:
        shutil.copyfile(os.path.join(session.dir, name), dest)
    except OSError as exc:
        log.warning('Preview %s: could not copy segment %s for a screenshot: %s',
                    session.id, name, exc)
        return None
    return dest


def capture_frame(channel_id: int, output_path: str, ffmpeg_path: str) -> str:
    """Save one frame of `channel_id`'s live stream to `output_path` as a JPEG, and return
    where it came from: 'preview' when a preview of this channel was already playing (no
    new connection), 'capture' when a capture session was opened for it.

    Raises PreviewRefused with a user-facing message on every way it can fail - the same
    refusals start_preview() gives, plus a session that ends before it has a segment, and
    a segment no frame can be read from. `output_path` is only replaced on success, so a
    failed capture never loses the previous one. Requires an app context. Writes nothing to
    the database and feeds nothing into the health score: the caller records the capture.
    """
    from .probe import parse_ffprobe
    from .screenshot import capture_screenshot, seek_args_for_clip

    scratch = tempfile.mkdtemp(prefix='channelbin-shot-')
    try:
        source = 'preview'
        watched = live_session(PURPOSE_WATCH)
        seg = None
        if (watched is not None and watched.channel_id == channel_id
                and watched.state == STATE_READY):
            seg = _copy_listed_segment(watched, newest=True, dest_dir=scratch)
        if seg is None:
            source = 'capture'
            with _lock:
                busy = any(s.live and s.purpose == PURPOSE_CAPTURE and s.channel_id == channel_id
                           for s in _sessions.values())
            if busy:
                raise PreviewRefused('A screenshot of this channel is already being taken.', 409)
            session = _launch(channel_id, PURPOSE_CAPTURE)
            try:
                deadline = time.monotonic() + session.connect_timeout + _CAPTURE_WAIT_MARGIN
                while (session.live and session.state != STATE_READY
                       and time.monotonic() < deadline):
                    time.sleep(_REAP_INTERVAL / 2)
                if session.state == STATE_READY and session.live:
                    # The first segment, not the newest: it opens on the keyframe the
                    # window was cut at, and it is the one furthest from being rolled off.
                    seg = _copy_listed_segment(session, newest=False, dest_dir=scratch)
            finally:
                # Released before the frame is decoded: the connection is done with once a
                # segment is on local disk.
                _finish(session, REASON_CAPTURED)
            if seg is None:
                if session.reason and session.reason != REASON_CAPTURED:
                    detail = f' {session.detail}' if session.detail else ''
                    raise PreviewRefused(f'{REASON_TEXT[session.reason]}{detail}', 502)
                raise PreviewRefused('The stream started, but its first segment could not be '
                                     'read.', 502)

        probe = parse_ffprobe(seg, count_packets=False, timeout=30)
        if probe and not probe.get('resolution'):
            raise PreviewRefused('This channel has no video to take a screenshot of.', 422)
        staged = os.path.join(scratch, 'frame.jpg')
        if not capture_screenshot(seg, staged, ffmpeg_path, probe=probe,
                                  seek_args=seek_args_for_clip(probe.get('duration'))):
            raise PreviewRefused('The stream played, but no frame could be read from it.', 502)
        tmp_out = f'{output_path}.part'
        try:
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            # Staged in scratch and copied beside the target first, so the final step is an
            # os.replace within one filesystem - a reader never sees half a JPEG.
            shutil.copyfile(staged, tmp_out)
            os.replace(tmp_out, output_path)
        except OSError as exc:
            try:
                os.unlink(tmp_out)
            except OSError:
                pass   # never written, or already gone - nothing to clean up
            raise PreviewRefused(f'Could not save the screenshot: {exc}', 500)
        log.info('Screenshot of channel %d saved to %s (from %s)', channel_id, output_path,
                 'the playing preview' if source == 'preview' else 'a capture session')
        return source
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


_EXTINF_RE = re.compile(r'^#EXTINF:(\d+(?:\.\d+)?)', re.M)


def stream_stop_detail(tail: str, exit_note: str = '') -> str:
    """A channel preview's stop detail: the recognizable cause in plain words first, then
    ffmpeg's own words behind it, so a provider's refusal is not left for the user to find
    in the log. The cause comes from the readers a recording's story uses
    (recording_story.plain_cause and http_answer) and the login-refusal classifier the
    capture uses, never a matcher of this module's own. `tail` is already masked."""
    tail = tail or ''
    first = stderr_cause(tail)
    cause = plain_cause(first)
    if is_credential_refusal(tail):
        answer = http_answer([first]) if first else None
        lead = 'The provider refused the login' + (f' ({answer}).' if answer else '.')
    elif cause:
        lead = cause[0].upper() + cause[1:] + '.'
    else:
        lead = ''
    log_part = exit_note + (f': {tail}' if exit_note and tail else tail)
    return '\n'.join(p for p in (lead, log_part) if p)


def _playlist_is_playable(path: str) -> bool:
    """The playlist lists a segment with something in it. A seek past the end of a file
    makes ffmpeg exit 0 having written one segment of 0.000 s (measured, dev/changelog/1314),
    which is a playlist with nothing to play."""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            text = fh.read()
    except OSError:
        return False
    return any(float(d) > 0 for d in _EXTINF_RE.findall(text))


def _yielded_to_conversion(session: PreviewSession) -> bool:
    """End a re-encoding session the moment a conversion starts; True if it did. A conversion
    never waits for a preview, so the preview gives way."""
    if not session.reencode:
        return False
    from .postprocessor import active_conversion_ids
    ids = active_conversion_ids()
    if not ids:
        return False
    _finish(session, REASON_CONVERSION_STARTED,
            detail=f'Recording {ids[0]} is being converted.')
    return True


def _check(session: PreviewSession):
    if _yielded_to_conversion(session):
        return
    if session.source == SOURCE_FILE:
        _check_file(session)
        return
    if session.source == SOURCE_FEED:
        _check_feed(session)
        return
    now = time.monotonic()
    proc = session.proc
    rc = proc.poll() if proc is not None else None
    if rc is not None:
        if rc != 0 and _restart_on_cpu(session, proc):
            return
        tail = mask_creds_in_text(read_stderr_tail(session.stderr_path))
        _finish(session, REASON_FFMPEG_EXITED,
                detail=stream_stop_detail(tail, f'ffmpeg exited with code {rc}'))
        _roll_if_unresolved(session, tail)
        return
    if session.state == STATE_STARTING:
        if _playlist_is_playable(session.playlist_path):
            _mark_ready(session, now)
        elif now - _connect_clock(session) > session.connect_timeout:
            tail = mask_creds_in_text(read_stderr_tail(session.stderr_path))
            _finish(session, REASON_CONNECT_TIMEOUT, detail=stream_stop_detail(tail))
            _roll_if_unresolved(session, tail)
            return
    if session.state == STATE_READY and session.last_seen_mono is not None:
        if now - session.last_seen_mono > session.idle_timeout:
            _finish(session, REASON_IDLE)
            return
    if now - session.started_mono > session.max_seconds:
        _finish(session, REASON_MAX_DURATION)


def _check_feed(session: PreviewSession):
    """The reaper's rules for a feed session. The play's own end is the pump's to name; here are
    the round's ffmpeg exiting by itself, a round that gives nothing playable in time, the idle
    timeout and the hard cap. Between rounds (no ffmpeg) only the time limits apply."""
    now = time.monotonic()
    with _lock:
        proc = session.proc
    rc = proc.poll() if proc is not None else None
    if rc is not None:
        with _lock:
            still = session.proc is proc
        if still and rc != 0 and _restart_round_on_cpu(session, proc):
            return
        if still:
            # Not a round the pump ended at a mark: _end_round() takes proc off before the kill.
            tail = read_stderr_tail(session.stderr_path) if session.stderr_path else ''
            _finish(session, REASON_FFMPEG_EXITED,
                    detail=f'ffmpeg exited with code {rc}' + (f': {tail}' if tail else ''))
            return
    if session.state == STATE_STARTING:
        if proc is not None and _playlist_is_playable(session.playlist_path):
            _mark_ready(session, now)
        elif now - session.round_started_mono > session.connect_timeout:
            _finish(session, REASON_CONNECT_TIMEOUT,
                    detail=f'Nothing playable for {session.connect_timeout:.0f}s; it was on '
                           f'{session.now_playing}.')
            return
    if session.state == STATE_READY and session.last_seen_mono is not None:
        if now - session.last_seen_mono > session.idle_timeout:
            _finish(session, REASON_IDLE)
            return
    if now - session.started_mono > session.max_seconds:
        _finish(session, REASON_MAX_DURATION)


def _connect_clock(session: PreviewSession) -> float:
    """When the connect timeout started counting: the launch, or the CPU restart after a GPU
    decode died, which gets a whole timeout of its own."""
    return session.restarted_mono or session.started_mono


def _mark_ready(session: PreviewSession, now: float) -> None:
    with _lock:
        if session.live:
            session.state = STATE_READY
            session.ready_mono = now
            session.last_seen_mono = now
    log.info('Preview %s: playable after %.1fs', session.id, now - session.started_mono)


def _check_file(session: PreviewSession):
    """The reaper's rules for a file session. ffmpeg exiting 0 is the end of the file, not
    the end of the session: the player still has the last segments to fetch, so the session
    stays up until it stops fetching and then ends as REASON_FILE_END. No hard cap.

    A following session never reaches an end, so it ends when the recorder does: when the
    recording's live state is no longer the one it was started on (stopped, paused, retrying,
    failed, resumed into a new state) or has moved to another segment file."""
    if session.following and _capture_moved_on(session):
        return
    now = time.monotonic()
    proc = session.proc
    rc = proc.poll() if proc is not None else None
    if rc is not None and not session.source_done:
        if rc != 0 and _restart_on_cpu(session, proc):
            return
        if rc != 0:
            _finish(session, REASON_READ_FAILED,
                    detail=f'ffmpeg exited with code {rc}: '
                           + (read_stderr_tail(session.stderr_path) or 'it wrote no error.'))
            return
        if session.state == STATE_STARTING and not _playlist_is_playable(session.playlist_path):
            _finish(session, REASON_PAST_END)
            return
        if session.state == STATE_STARTING:
            _mark_ready(session, now)
        with _lock:
            session.source_done = True
        log.info('Preview %s: %s - ffmpeg reached the end of the file', session.id,
                 session.label)
    if session.state == STATE_STARTING:
        if _playlist_is_playable(session.playlist_path):
            _mark_ready(session, now)
        elif now - _connect_clock(session) > session.connect_timeout:
            _finish(session, REASON_CONNECT_TIMEOUT,
                    detail=read_stderr_tail(session.stderr_path))
            return
    if session.state == STATE_READY and session.last_seen_mono is not None:
        if now - session.last_seen_mono > session.idle_timeout:
            _finish(session, REASON_FILE_END if session.source_done else REASON_IDLE)


def _capture_moved_on(session: PreviewSession) -> bool:
    """End a following session whose segment the recorder has left, or that gives way to the
    recording (app/capture_readers.py, which holds both answers); True if it did. Reads memory
    only - no database, nothing the recorder waits on. A branch here names every answer."""
    gives_way = capture_readers.verdict(session.recording_id, session.id)
    if gives_way == capture_readers.DROPPED:
        _finish(session, REASON_GAVE_WAY)
        return True
    if gives_way == capture_readers.ENDED:
        _finish(session, REASON_RECORDING_FIRST)
        return True
    if gives_way is not None:
        raise ValueError(f'unknown give-way verdict {gives_way!r}')
    moved = capture_readers.moved_on(session.recording_id, session.capture.follow_state,
                                     session.capture.segment_number)
    if moved is None:
        return False
    what, now_writing = moved
    if what == capture_readers.CAPTURE_STOPPED:
        _finish(session, REASON_CAPTURE_STOPPED)
    elif what == capture_readers.SEGMENT_CHANGED:
        _finish(session, REASON_SEGMENT_CHANGED,
                detail=f'Segment {session.capture.segment_number} ended; the recording is now '
                       f'writing segment {now_writing}.')
    else:
        raise ValueError(f'unknown capture move {what!r}')
    return True


def _roll_if_unresolved(session: PreviewSession, tail: str) -> None:
    """After a start failure: if ffmpeg said the stream host did not resolve, roll the
    account's host list; if it said the server refused the credentials, stamp the login
    the preview was launched with (app/account_links.py). The session is already torn
    down, so the slot is free and this touches nothing the preview holds; under the
    session's own app because the reaper thread carries no context."""
    if session.app is None:
        return
    unresolved = is_resolution_failure(tail)
    refused = session.login_id is not None and is_credential_refusal(tail)
    if not unresolved and not refused:
        return
    with session.app.app_context():
        if unresolved:
            roll_host_for_channel(session.channel_id,
                                  trigger=f'Preview of {session.channel_name}',
                                  host_login_id=session.host_login_id)
        if refused:
            note_refusal_for_holder('preview', session.id,
                                    trigger=f'Preview of {session.channel_name}',
                                    stderr_tail=tail, login_id=session.login_id)


# What this module shares with the IPTV output's relay, and what is each one's own on purpose,
# is written once, above app/output_feed.py's `_reaper_work_locked` (dev/changelog/2365). In
# short: the reaper thread is shared (app/session_reaper.py); `_launch`, `_check`, `_finish`,
# `stop_all`, `preempt_for_account`, `_prune_ended_locked` and `get_session` are this module's
# own, because a preview is a rolling HLS window for a browser and a play is one stream for an
# IPTV player.

def _reaper_work_locked() -> Optional[list]:
    """The live sessions, or None when there is none (session_reaper.SessionReaper)."""
    return [s for s in _sessions.values() if s.live] or None


#: The preview's reaper: session_reaper's one loop over this module's sessions and `_check`.
_reaper = SessionReaper('preview-reaper', _lock, lambda: _REAP_INTERVAL, _reaper_work_locked,
                        lambda session: _check(session), noun='Preview')


def _ensure_reaper():
    _reaper.ensure()


def wait_for_reaper(timeout: float = 5.0) -> bool:
    """Block until the reaper thread has exited (no live session). True if it has."""
    return _reaper.wait(timeout)


def reset_for_tests():
    """Stop everything and forget every session. tests/support/app.py only."""
    stop_all(REASON_SHUTDOWN)
    wait_for_reaper()
    capture_readers.reset_for_tests()
    with _lock:
        _sessions.clear()
        _file_start_locks.clear()
