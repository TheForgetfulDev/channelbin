"""
Core recording management.

Module-level _active: dict[int, RecordingState] holds live state for each
in-progress recording. All mutations are protected by _lock.
"""
import glob
import json
import logging
import os
import subprocess
import threading
import time
import uuid
from collections import namedtuple
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import NamedTuple, Optional

from sqlalchemy.exc import SQLAlchemyError

from . import db
from .config import load_config
from .version import __version__
from .database import (
    RECORDING_JOB_ERROR,
    Channel, ProviderChannel, Recording, RecordingSegment, RecordingEvent, add_recording_event,
    SEGMENT_STARTED, SEGMENT_ENDED, RECORDING_HANDOFF, DIAGNOSTICS, RESTART_ATTEMPTED,
    GROUP_MEMBER_SELECTED, GROUP_FAILOVER, RECORDING_FORMAT_OVERRIDE,
    RECORDING_MOVED_FOR_CONNECTION, RECORDING_MOVED_TO_COPY,
    RECORDING_URL_RERESOLVED, RECORDING_RESUME_REFUSED,
    RECORDING_FAILED, RECORDING_START_DEFERRED, RECORDING_ABORTED, RECORDING_PAUSED,
    REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
    REC_STATUS_FAILED, REC_STATUS_ABORTED, WINDOW_OPEN_STATUSES, REC_ENDED_STATUSES,
    FAILURE_CONVERSION_COLLISION, FAILURE_CONNECTION_SLOT_TIMEOUT, FAILURE_DVR_DIR_UNUSABLE,
    FAILURE_LAUNCH_FAILED, FAILURE_ACCOUNT_BLOCKED, FAILURE_NOT_CARRIED, FAILURE_SWITCHED_OFF,
    CANCEL_DURING_CAPTURE,
)
from . import audio_language, event_channels
from .channel_groups import (effective_score, score_words, gives_way, is_last_resort, is_member, is_streaking, pick_best_member,
                             recording_members,
                             format_eligible_members, format_key, format_label, format_override_words,
                             segment_pin_format_key, DEFAULT_FAILING_STREAK_THRESHOLD)
from .db_utils import retry_on_locked
from .fmt_utils import SECONDS_LIST_SHOWN, counted, seconds_list
from .fs_utils import PATH_OK, describe_dir_problem, probe_dir
from .hole_repair import HOLE_REMUX_SUFFIX
from .join_layout import LAYOUT_REMUX_SUFFIX
from .proc_utils import (SCRATCH_PREFIXES, build_capture_cmd, count_stderr_matches,
                         is_hls_url, pick_hls_variant, read_reconnect_jumps, read_stderr_tail,
                         REPEAT_CLOSURES_STUCK, scratch_file_paths, terminate_or_kill)
from .provider_channels import NOT_CARRIED_WORDS
from .url_utils import mask_creds, mask_creds_in_text
from . import events as ev

log = logging.getLogger(__name__)

_lock = threading.Lock()

# How long a recording waiting for a free connection slot sleeps between attempts.
# Deliberately shorter than the conversion-collision defer in start_recording: a slot
# frees the instant another recording ends, and every second spent waiting is content
# this recording will never capture. Not a config key - it is a retry cadence, not a
# policy the user has any basis to tune.
SLOT_WAIT_POLL_SECONDS = 10

# What _launch_segment did, for the one caller that has to tell them apart. Named states
# rather than a bool because they carry different obligations, and collapsing any two of
# them is what the defect was: LAUNCH_FAILED means _handle_launch_failure has ALREADY
# counted the failure and now owns either the give-up or the relaunch, so a caller that
# re-counts it charges one hiccup twice (dev/changelog/984). LAUNCH_ABANDONED means a child
# was spawned and a concurrent teardown immediately claimed it - nothing is running, but
# nothing needs accounting either. LAUNCH_REFUSED means no child was spawned at all because
# the recording is no longer IN_PROGRESS: deliberately not folded into LAUNCH_ABANDONED,
# whose whole meaning is that a process existed and was reclaimed (dev/changelog/987). A
# caller that only needs "is a capture running now" tests against LAUNCH_SPAWNED, so a
# state added later cannot land in a trailing else.
LAUNCH_SPAWNED = 'SPAWNED'
LAUNCH_FAILED = 'LAUNCH_FAILED'
LAUNCH_ABANDONED = 'ABANDONED'
LAUNCH_REFUSED = 'REFUSED'


@dataclass
class RecordingState:
    process: Optional[subprocess.Popen] = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    watchdog: Optional[threading.Thread] = None
    current_segment_num: int = 0
    # Open spool file (and its path) receiving the current segment's ffmpeg stderr, so
    # every terminal path can read the tail and unlink it. Held here rather than passed
    # around because the paths that end a segment - watchdog stall, manual stop, failover,
    # give-up - reach the process the same way. Both are None between segments and
    # whenever spooling could not be set up (dev/changelog/430).
    stderr_fh: Optional[object] = None
    stderr_path: Optional[str] = None
    # Whether this recording has had a picture, kept by its watchdog: a play reading its file
    # has seen one too (output_feed._check).
    seen_video: bool = False
    # Pending relaunch after a Popen that failed below the give-up threshold. Held here so
    # the thread is reachable from tracked state; it waits on stop_event, so every teardown
    # path cancels it (dev/changelog/644).
    launch_retry: Optional[threading.Thread] = None
    # Group failover (group-backed recordings only): members whose feed already died
    # during THIS recording - excluded when picking the next member. In-memory by
    # design: a service restart forgets the set, worst case costing one wasted retry
    # cycle per previously-failed member.
    failed_member_ids: set = field(default_factory=set)
    # ffmpeg's stderr for the segment that last closed, as collect_segment_diagnostics()
    # returned it: the collect consumes the spool, and a move off the feed still has to say
    # whose fact the failure was (departure_stderr(), dev/changelog/1883). Cleared when the
    # next segment's spool opens, so it is never read as a later segment's.
    last_stderr_tail: str = ''
    # Members this recording moved off because they stalled repeatedly while every
    # restart succeeded (dev/changelog/889). Deliberately NOT failed_member_ids, which is
    # permanent for the run: nothing here died, so a demoted member merely ranks below the
    # ones not yet demoted and stays selectable. A three-member group therefore cycles
    # A -> B -> C -> A rather than running out of candidates, and a member whose feed
    # settles down is reachable again without any un-demotion machinery.
    demoted_member_ids: set = field(default_factory=set)
    # How many stall-driven moves this recording has made. Reported, never enforced - a
    # cap was designed and dropped once the cost was measured at zero: a stall closes the
    # current segment and opens the next one whether or not the member changes, so the
    # move rides a segment boundary that was happening anyway (and skips the restart
    # delay, making it ~30s cheaper than staying put).
    stall_moves: int = 0
    # The quality each master playlist's first read chose, by URL, so a restart stays on it: a
    # read that failed at the restart would otherwise drop the rest of the run to the first
    # one listed, and a recording does not change format mid-run (dev/changelog/1408).
    hls_variants: dict = field(default_factory=dict)
    # Whether the segment now running was launched with -re, so the watchdog can tell a
    # paced capture that still misbehaved (pacing is not the fix) from an unpaced one.
    current_segment_paced: bool = False
    # A user's request to move this recording, left here by a route and carried out by the
    # recording's own watchdog at the top of its next poll (app/watchdog.py::
    # _check_move_request). The request thread records intent; the one thread that drives
    # the capture is the only one that stops an ffmpeg or launches the next segment, so a
    # switch cannot race the watchdog's own failover or block check (dev/changelog/1254).
    move_request: Optional['MoveRequest'] = None
    # The login whose own host list the running segment was launched on, or None for the
    # account's hosts (account_links.render_held_login()). The watchdog's roll reads it, so a
    # resolution failure rolls the list the failed launch used (DESIGN-account-providers.md
    # §14.6).
    host_login_id: Optional[int] = None
    # A recording and the other accounts' copies of the stream it is on, for a single
    # channel and for a group's member alike (DESIGN-provider-streams.md 7.2, 8.1,
    # dev/changelog/1885, 1891). Unlike failed_member_ids these
    # three outlive this object: a dead-stream retry drops the state and resumes on a new
    # one, and a recording that forgot which stream it found dead would ask another account
    # about it again on every retry. _adopt_copy_memory() hands the same three objects to
    # each state of one recording. A service restart does forget them, which costs one more
    # try of a copy.
    #
    # The departures this run could not place: {stream key: [(account id, the id of the
    # ChannelEvent that scored it)]}. A second one for the same stream on another account
    # says the stream is dead; a copy that plays says the earlier ones were their accounts'.
    unconfirmed_left: dict = field(default_factory=dict)
    # Streams this run found dead for a reason that is the stream's: no copy of one is tried,
    # and a game's next channel is never one.
    dead_stream_keys: set = field(default_factory=set)
    # Accounts a copy move left this run because the stream failed there, so a later move
    # never goes back to one. An account left for a block is not among them.
    copy_left_accounts: set = field(default_factory=set)


@dataclass
class MoveRequest:
    """What a user asked of a running group recording, for its watchdog to carry out.

    `target_channel_id` names the member to switch to; None asks for the account-block
    check to run now rather than at its next 15 s cadence - a block the user just set from
    the recording's own page. The watchdog sets `done` once it has acted, with `moved`
    saying whether the recording changed member; the route that asked reads the recording's
    newest event for what happened, so the user is told in the same words the recording
    keeps."""
    target_channel_id: Optional[int] = None
    done: threading.Event = field(default_factory=threading.Event)
    moved: bool = False


# Where a segment's real-time pacing decision came from. Every value is named, and the
# segment-start event says which one applied (dev/changelog/997).
PACING_BOUNDED = 'bounded'           # a segment length is set, so -re is mandatory
PACING_CHANNEL_ON = 'channel_on'     # Channel.pace_realtime is True
PACING_CHANNEL_OFF = 'channel_off'   # Channel.pace_realtime is False
PACING_DEFAULT_ON = 'default_on'     # the channel follows ffmpeg.pace_realtime, which is on
PACING_DEFAULT_OFF = 'default_off'   # the channel follows ffmpeg.pace_realtime, which is off

_PACING_NOTES = {
    PACING_BOUNDED: 'required by the configured segment length',
    PACING_CHANNEL_ON: "this channel's setting",
    PACING_DEFAULT_ON: 'the default in Settings',
}


def resolve_capture_pacing(cfg: dict, channel_pace, segment_duration):
    """(pace, source) for one recording segment's -re flag.

    Order matters. A bounded segment is always paced, because -t without -re is satisfied
    from a provider's backlog in seconds (dev/changelog/437). An explicit per-channel answer
    beats the default. Nothing turns it on by itself: on a feed that keeps dropping it costs
    video (dev/changelog/1423).
    """
    if segment_duration:
        return True, PACING_BOUNDED
    if channel_pace is True:
        return True, PACING_CHANNEL_ON
    if channel_pace is False:
        return False, PACING_CHANNEL_OFF
    if cfg.get('ffmpeg', {}).get('pace_realtime', False):
        return True, PACING_DEFAULT_ON
    return False, PACING_DEFAULT_OFF


# recording_id → RecordingState
_active: dict = {}

# recording_id → (unconfirmed_left, dead_stream_keys, copy_left_accounts): what a recording has
# learned about its stream's copies, kept across the RecordingStates of one recording
# (_adopt_copy_memory). Entries of recordings that have ended go at the next adoption.
_copy_memory: dict = {}


def recording_disk_paths(recording_id: int, cfg: dict = None) -> list:
    """Every on-disk file a recording owns, for teardown: every file its output stem can
    occupy, its metadata sidecar and poster, all segment files, the conversion scratch
    files, the partly-encoded parts a resumable conversion checkpoints into, and its images
    (recording_image_paths()).
    Paths only - no deletion. Requires an active app context. Missing/None paths are
    omitted; the thumbnail and scratch paths are always included (delete_files() guards on
    existence).

    The stem is expanded through the WHOLE output-extension family rather than the one
    sibling of whatever `output_path` currently names, and the direction that matters is
    .ts -> .<fmt>: `output_path` is only repointed at the converted file on success, so a
    recording whose conversion gave up still names its .ts while a multi-GB partial .mp4
    sits beside it. Enumerating only the row's own extension deleted the .ts and the
    segments and stranded that partial forever, with no row left pointing at it
    (dev/changelog/888). The family comes from output_extension_family(), the same answer
    reserve_concat_output_path() uses to stake the stem - so every path listed here is one
    that reservation already proved belongs to this recording and not to a _2-suffixed
    neighbour.

    A move on completion repoints `output_path` at the destination, so the stem the file
    was moved FROM is expanded the same way: a .ts kept by post_process.delete_source off
    (or one whose unlink failed) and any conversion scratch stay behind in that folder, and
    the FILE_MOVED event's from_path is the only record of it (dev/changelog/1041). Moves
    made before that event carried from_path are not covered.

    Its one blind spot is deliberate: the family is read from the CURRENT config, so a
    partial left by an attempt that ran under a different post_process.format is not
    listed. Nothing records the format an attempt actually used, and globbing the stem
    would delete on a guess."""
    from .database import FILE_MOVED
    from .metadata_sidecar import sidecar_paths
    from .postprocessor import all_part_paths_on_disk, output_extension_family

    paths = []
    if cfg is None:
        cfg = load_config()
    family = output_extension_family(cfg)
    rec = db.session.get(Recording, recording_id)
    stems = []
    if rec is not None and rec.output_path:
        paths.append(rec.output_path)
        stems.append(os.path.splitext(rec.output_path)[0])
    for ev_row in (RecordingEvent.query
                   .filter_by(recording_id=recording_id, event_type=FILE_MOVED).all()):
        try:
            from_path = json.loads(ev_row.extra_data).get('from_path') if ev_row.extra_data else None
        except (ValueError, TypeError, AttributeError) as exc:
            log.warning('Recording %d: unreadable FILE_MOVED extra_data: %s', recording_id, exc)
            from_path = None
        if from_path:
            stems.append(os.path.splitext(from_path)[0])
    scratch_dirs = set()
    for stem in dict.fromkeys(stems):
        for ext in family:
            sibling = stem + ext
            if sibling not in paths:
                paths.append(sibling)
        # The .nfo and poster that describe this recording to a media server. Enumerated
        # here and NOT in recording_image_paths(), which is what a keep-the-files delete
        # removes: these describe the video the user is choosing to keep, and a library
        # left holding the video without them would silently lose its title and synopsis
        # (dev/changelog/1057). They are stem siblings but not members of the extension
        # family, because that family also decides which stems a concat may claim.
        for sidecar in sidecar_paths(stem + family[0]):
            if sidecar not in paths:
                paths.append(sidecar)
        # Supervised-run scratch (progress + stderr tail) is written alongside the output
        # file and unlinked in proc_utils.supervise_ffmpeg's finally, so these only survive
        # a shutdown that skipped it - after which a delete is the last thing that will ever
        # look at them. The prefixes and the filename shapes are proc_utils' own
        # (SCRATCH_PREFIXES, scratch_file_paths), so a new supervised caller is reaped here
        # the moment it exists.
        scratch_dir = os.path.dirname(stem) or '.'
        scratch_dirs.add(scratch_dir)
        for prefix in SCRATCH_PREFIXES:
            paths.extend(scratch_file_paths(scratch_dir, prefix, recording_id))
        # The partly-encoded parts a resumable conversion checkpoints into
        # (dev/changelog/955). Enumerated off the SAME extension family as the stem above,
        # for the same reason: a killed re-encode leaves the row naming its .ts with parts
        # beside it under the converted extension, and they are multi-gigabyte. They are
        # found on disk rather than read from conversion_parts_done, because the count is
        # what a crash between ffmpeg and the commit gets wrong - and a part no row knows
        # about is precisely the file nothing else will ever delete.
        for ext in family:
            paths.extend(all_part_paths_on_disk(stem + ext))
    for seg in RecordingSegment.query.filter_by(recording_id=recording_id).all():
        if seg.file_path:
            paths.append(seg.file_path)
            # A rewrite for the join that a killed process left behind: every other exit from
            # the join deletes its own (concatenator._remux_for_join, hole_repair).
            paths.append(f'{seg.file_path}{LAYOUT_REMUX_SUFFIX}')
            paths.append(f'{seg.file_path}{HOLE_REMUX_SUFFIX}')
            # A join killed before it committed an output has no stem above, and its scratch
            # (the join's own, a layout rewrite's, a hole repair's) sits beside the segments.
            scratch_dir = os.path.dirname(seg.file_path) or '.'
            if scratch_dir not in scratch_dirs:
                scratch_dirs.add(scratch_dir)
                for prefix in SCRATCH_PREFIXES:
                    paths.extend(scratch_file_paths(scratch_dir, prefix, recording_id))
    paths.extend(recording_image_paths(recording_id, cfg))
    return list(dict.fromkeys(paths))


def recording_image_paths(recording_id: int, cfg: dict = None) -> list:
    """The images ChannelBin itself holds for a recording: the thumbnail and the poster
    frame, plus any temp capture a failed or interrupted grab left beside either, and the
    TheSportsDB images no other recording shares.

    Removed on EVERY delete, including one that keeps the recording's files: the thumbnail and
    poster frame are named by the row's id, the TheSportsDB images are listed only when no other
    recording names them, and only the row's pages ever show them, so once the row is gone nothing
    will display or delete them again - and the keep-files dialog promises that only what
    ChannelBin holds is removed (dev/changelog/1041). The COPY of the poster written beside
    the video is a different file and deliberately not here: it describes the video the user
    is choosing to keep, and recording_disk_paths() is what enumerates it.

    The temp glob is anchored on f'{id}.' so recording 6 never matches recording 64's
    files."""
    from .storage_dirs import POSTER_FRAMES, THUMBNAILS, image_dir

    cfg = cfg if cfg is not None else load_config()
    paths = []
    for kind in (THUMBNAILS, POSTER_FRAMES):
        folder = image_dir(cfg, kind)
        paths.append(os.path.join(folder, f'{recording_id}.jpg'))
        paths.extend(glob.glob(os.path.join(folder, f'{recording_id}.*.tmp.jpg')))
    # The images downloaded from TheSportsDB for its event, when no other recording names them
    # (app/sports_images.py, dev/changelog/1465). Read while its link row still exists.
    from .sports_images import owned_paths
    paths.extend(owned_paths(recording_id, cfg))
    return paths


#: Which segment the poster frame ended up coming from, in the words the log uses. The
#: three are real states and each is named, rather than one of them being the trailing
#: else: "the moment we asked for" and "the nearest content we had" are different answers
#: and a cover that silently came from the wrong place is not explicable later.
POSTER_FRAME_AT_TARGET = 'at_target'
POSTER_FRAME_AFTER_TARGET = 'after_target'
POSTER_FRAME_PAST_END = 'past_end'

#: The two images a finished recording can show, and the only two values
#: recording.live_thumbnail.finished_image accepts. Spelled here rather than in the route
#: that validates it, so the reader and the gate cannot drift apart.
FINISHED_IMAGE_POSTER = 'poster'
FINISHED_IMAGE_LAST_FRAME = 'last_frame'
FINISHED_IMAGE_CHOICES = (FINISHED_IMAGE_POSTER, FINISHED_IMAGE_LAST_FRAME)

#: Where the offset was measured from. The program's own start time is the point of the
#: feature; a manual URL-only recording carries none, exactly as it carries no
#: program_title, and falls back to the start of its own first segment.
POSTER_ANCHOR_PROGRAM = 'program start'
POSTER_ANCHOR_CAPTURE = 'the start of the capture'

#: How many frames one recording's poster will look at, the first included. It has to have a
#: limit because every try happens inside the join: 5 tries bound the wait at about 3m50s on a
#: wedged disk (three 12 s grabs and a 10 s check per try), and a normal try takes well under
#: a second.
POSTER_FRAME_TRIES = 5
POSTER_FRAME_RETRY_STEP_SECONDS = 60.0

#: extra_data['kind'] of the DIAGNOSTICS event written when a poster frame was skipped.
DIAGNOSTIC_KIND_POSTER_FRAME = 'poster_frame'
#: extra_data['kind'] of the DIAGNOSTICS event written when a group recording of a game starts on
#: a member whose guide shows something else, since none showed the game (game_members()).
DIAGNOSTIC_KIND_OTHER_PROGRAM = 'other_program_override'
#: What a recording learned about its stream from another account's copy, or why it did
#: not use one (dev/changelog/1885).
DIAGNOSTIC_KIND_STREAM_COPY = 'stream_copy'

#: What is known about the final-frame thumbnail when every poster try was black. Each is
#: named because each changes what the recording's cover turns out to be.
FINAL_FRAME_PICTURE = 'picture'
FINAL_FRAME_BLACK = 'black'
FINAL_FRAME_MISSING = 'missing'
FINAL_FRAME_UNCHECKED = 'unchecked'


def poster_frame_path(recording_id: int, cfg: dict = None) -> str:
    """Where this recording's poster frame lives. The one spelling of that name, so the
    writer, the teardown and the two readers cannot disagree about it."""
    from .storage_dirs import POSTER_FRAMES, image_dir

    return os.path.join(image_dir(cfg if cfg is not None else load_config(), POSTER_FRAMES),
                        f'{recording_id}.jpg')


def final_frame_path(recording_id: int, cfg: dict) -> str:
    """Where this recording's final-frame thumbnail lives."""
    from .storage_dirs import THUMBNAILS, image_dir

    return os.path.join(image_dir(cfg, THUMBNAILS), f'{recording_id}.jpg')


def _segment_span_end(seg):
    """The wall-clock moment this segment stopped covering, or None when it cannot be told.

    content_duration_seconds is the fallback rather than the first choice because it
    measures CONTENT, and a provider that replays its buffer on reconnect delivers more
    content than wall clock (see the column's own comment). ended_at is the wall clock and
    is what a target instant has to be compared against.
    """
    if seg.ended_at:
        return seg.ended_at
    if seg.content_duration_seconds:
        return seg.started_at + timedelta(seconds=seg.content_duration_seconds)
    return None


def poster_frame_seek(candidates, target):
    """Which captured segment holds `target`, and how far into it to seek.

    Returns `(segment, seconds, how)`, or `(None, 0.0, None)` when there is nothing to
    grab. `candidates` is concatenator.joinable_segments() output, in capture order - this
    function is pure so the rule can be tested without a file or an ffmpeg, and it is the
    part of this feature most likely to be wrong.

    A recording is many segments with gaps between them, so the moment asked for may not be
    inside any of them. One rule covers every shape: the first segment whose captured span
    reaches past `target`, seeking to the distance from that segment's own start.

    - The target sits inside a segment: seek to it. POSTER_FRAME_AT_TARGET.
    - The target sits in a gap between two segments, or before the capture joined the feed
      at all: the next segment starts after it, so the earliest content that exists after
      the moment asked for is the top of that segment. POSTER_FRAME_AFTER_TARGET.
    - The target is past everything captured, which is what a program that aired later than
      its listing said looks like: the last segment, POSTER_FRAME_PAST_END. Reaching for
      the newest content rather than giving up, because a frame from the wrong minute is
      still a frame from this recording.

    A segment whose end cannot be told is treated as covering nothing beyond its own start,
    so an unknown falls through to the next segment rather than swallowing every target
    after it.
    """
    for seg in candidates:
        if target < seg.started_at:
            return seg, 0.0, POSTER_FRAME_AFTER_TARGET
        end = _segment_span_end(seg)
        if end is not None and target < end:
            return seg, max(0.0, (target - seg.started_at).total_seconds()), POSTER_FRAME_AT_TARGET
    if candidates:
        return candidates[-1], 0.0, POSTER_FRAME_PAST_END
    return None, 0.0, None


def _poster_retry_step(thumb_cfg: dict, recording_id: int) -> float:
    """The configured retry step in seconds. A step of zero would grab the same frame on every
    try, so anything that is not a positive number takes the default."""
    step = thumb_cfg.get('poster_frame_retry_step_seconds', POSTER_FRAME_RETRY_STEP_SECONDS)
    try:
        step = float(step)
    except (TypeError, ValueError):
        step = 0.0
    if step <= 0:
        log.warning('Recording %d: poster_frame_retry_step_seconds is not a positive number '
                    '(%r) - using %.0f', recording_id,
                    thumb_cfg.get('poster_frame_retry_step_seconds'),
                    POSTER_FRAME_RETRY_STEP_SECONDS)
        return POSTER_FRAME_RETRY_STEP_SECONDS
    return step


def _find_poster_frame(recording_id, candidates, target, step, tmp_path, ffmpeg_path, timeout):
    """Grab frames until one is not black. Returns `(found, skipped)`.

    `found` is `(segment, seek, how, moment)` with the frame sitting at `tmp_path`, or None
    when no try produced a usable frame. `skipped` names every black frame passed over.

    Each new target is one step after the moment actually looked at, not after the moment
    asked for: a target in a gap lands on the top of the next segment, and stepping from the
    target would land there again until the gap ran out.
    """
    from .screenshot import capture_screenshot, frame_bright_percent, is_black_frame

    skipped = []
    for _try in range(POSTER_FRAME_TRIES):
        seg, seek, how = poster_frame_seek(candidates, target)
        # The past-end answer is the top of the last segment, which is earlier than the frame
        # that was just rejected. A retry exists to look later, and earlier could be front
        # padding or the previous show.
        if skipped and how == POSTER_FRAME_PAST_END:
            log.info('Recording %d: the next poster frame try would be past everything '
                     'captured, so it stops at %s', recording_id,
                     counted(len(skipped), 'black frame'))
            return None, skipped
        if not capture_screenshot(seg.file_path, tmp_path, ffmpeg_path,
                                  seek_args=['-ss', f'{seek:.2f}'], timeout=timeout):
            log.info('Recording %d: poster frame capture failed (segment %d at %.2fs) - it '
                     'falls back to the final-frame thumbnail',
                     recording_id, seg.segment_number, seek)
            return None, skipped
        bright = frame_bright_percent(tmp_path, ffmpeg_path)
        if bright is None:
            log.warning('Recording %d: the poster frame (segment %d at %.2fs) could not be '
                        'checked for black, so it is kept unchecked',
                        recording_id, seg.segment_number, seek)
        if not is_black_frame(bright):
            return (seg, seek, how, target), skipped
        where = f'segment {seg.segment_number} at {seek:.2f}s'
        skipped.append(where)
        log.info('Recording %d: skipped a black poster frame, %s (%.2f%% of its pixels are '
                 'above black)', recording_id, where, bright)
        looked_at = seg.started_at if how == POSTER_FRAME_AFTER_TARGET else target
        target = looked_at + timedelta(seconds=step)
    return None, skipped


def _final_frame_state(recording_id, cfg, ffmpeg_path):
    """Is the final-frame thumbnail, which a recording with no poster frame falls back to, any
    better? It is grabbed first, so it is already on disk when this asks."""
    from .screenshot import frame_bright_percent, is_black_frame

    path = final_frame_path(recording_id, cfg)
    if not os.path.exists(path):
        return FINAL_FRAME_MISSING
    bright = frame_bright_percent(path, ffmpeg_path)
    if bright is None:
        return FINAL_FRAME_UNCHECKED
    return FINAL_FRAME_BLACK if is_black_frame(bright) else FINAL_FRAME_PICTURE


def _note_skipped_poster_frames(recording_id, skipped, used, final_frame):
    """Say on the recording itself why its cover is not the frame the settings describe.

    `used` names the frame kept, or is None when there is no poster frame, and `final_frame`
    is a FINAL_FRAME_* state in that case. Runs after every ffmpeg, in its own retry closure,
    and a database failure here is only a log line: the join is what matters at this point.
    """
    black = f'{counted(len(skipped), "black frame")} ({", ".join(skipped)})'
    extra = {'kind': DIAGNOSTIC_KIND_POSTER_FRAME, 'black_frames': skipped}
    if used is not None:
        extra['frame_used'] = used
        detail = f'Poster frame: skipped {black} and used {used}'
    else:
        extra['final_frame'] = final_frame
        detail = f'No poster frame: found {black} and no usable frame, '
        if final_frame == FINAL_FRAME_PICTURE:
            detail += 'so the cover is the final frame'
        elif final_frame == FINAL_FRAME_BLACK:
            detail += 'and the final frame is black too, so the cover is black'
        elif final_frame == FINAL_FRAME_MISSING:
            detail += 'and there is no final frame either, so there is no cover'
        elif final_frame == FINAL_FRAME_UNCHECKED:
            detail += 'so the cover is the final frame, which could not be checked for black'
        else:
            log.error('Recording %d: unknown final frame state %r', recording_id, final_frame)
            detail += f'and the final frame is {final_frame}'
    if final_frame in (FINAL_FRAME_BLACK, FINAL_FRAME_MISSING, FINAL_FRAME_UNCHECKED):
        log.warning('Recording %d: %s', recording_id, detail)
    else:
        log.info('Recording %d: %s', recording_id, detail)

    @retry_on_locked()
    def _note_and_commit():
        add_recording_event(recording_id, DIAGNOSTICS, detail=detail, extra=extra)
        db.session.commit()

    try:
        _note_and_commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        log.warning('Recording %d: could not record the skipped poster frames: %s',
                    recording_id, exc)


def persist_poster_frame(recording_id: int):
    """Capture the recording's poster: a frame from inside the program itself.

    Called from the concatenator in the same moment as persist_final_thumbnail(), and for
    the same reason - a successful join deletes the segment files, so this is the last
    point at which the frame can be taken from a file already on disk. It must never come
    from a second pull on the stream URL: that spends a provider connection against a live
    capture, which is what a diagnostic is forbidden from doing to the thing it describes.

    Deliberately NOT the same image as the final-frame thumbnail. That one is grabbed from
    the END of the last segment with data, which is an honest "what did this end on" and a
    poor cover - a ball game ends on a postgame graphic, a commercial or the provider's
    slate.

    A black frame is not used: the target moves forward by the retry step and it grabs again,
    up to POSTER_FRAME_TRIES (dev/changelog/1433).

    Best-effort: a failure only means the recording falls back to its thumbnail. Spawns
    ffmpeg, so callers must keep it OUTSIDE any retry_on_locked closure. Requires an app
    context.
    """
    from .concatenator import joinable_segments
    from .config import resolve_ffmpeg_path

    cfg = load_config()
    thumb_cfg = cfg.get('recording', {}).get('live_thumbnail', {})
    if not thumb_cfg.get('enabled', True):
        return
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return

    segments = (RecordingSegment.query.filter_by(recording_id=recording_id)
                .order_by(RecordingSegment.segment_number).all())
    candidates = joinable_segments(segments)
    if not candidates:
        log.info('Recording %d: no poster frame - nothing was captured to take one from',
                 recording_id)
        return

    # Four different times are in play here and only one of them is the right anchor:
    # the recording's scheduled start, its actual start, the program's start and the
    # program's end. It is program_start_time, the creation snapshot of the air time (moved
    # only by auto-record retrack, along with the program and the window - dev/changelog/1188),
    # so no new state is needed to compute the offset.
    if rec.program_start_time:
        anchor, anchor_kind = rec.program_start_time, POSTER_ANCHOR_PROGRAM
    else:
        anchor, anchor_kind = candidates[0].started_at, POSTER_ANCHOR_CAPTURE
    offset = thumb_cfg.get('poster_frame_offset_seconds', 60)
    try:
        offset = max(0.0, float(offset))
    except (TypeError, ValueError):
        log.warning('Recording %d: poster_frame_offset_seconds is not a number (%r) - '
                    'taking the frame at the program start instead', recording_id, offset)
        offset = 0.0
    target = anchor + timedelta(seconds=offset)

    poster_path = poster_frame_path(recording_id, cfg)
    poster_dir = os.path.dirname(poster_path)
    try:
        os.makedirs(poster_dir, exist_ok=True)
    except OSError as exc:
        log.warning('Recording %d: cannot create poster frame dir %s: %s',
                    recording_id, poster_dir, exc)
        return
    tmp_path = os.path.join(poster_dir, f'{recording_id}.{uuid.uuid4().hex}.tmp.jpg')
    ffmpeg_path = resolve_ffmpeg_path(cfg.get('ffmpeg', {}).get('path', 'ffmpeg'))
    try:
        found, skipped = _find_poster_frame(
            recording_id, candidates, target, _poster_retry_step(thumb_cfg, recording_id),
            tmp_path, ffmpeg_path, thumb_cfg.get('capture_timeout_seconds', 12))
        if found is None:
            if skipped:
                _note_skipped_poster_frames(recording_id, skipped, None,
                                            _final_frame_state(recording_id, cfg, ffmpeg_path))
            return
        try:
            os.replace(tmp_path, poster_path)
        except OSError as exc:
            log.warning('Recording %d: poster frame replace failed: %s', recording_id, exc)
            return
    finally:
        # A rejected frame is still sitting here, and so is a grab whose replace failed.
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning('Recording %d: could not remove %s: %s', recording_id, tmp_path, exc)

    seg, seek, how, moment = found
    after_anchor = (moment - anchor).total_seconds()
    if how == POSTER_FRAME_AT_TARGET:
        log.info('Recording %d: poster frame taken %.0fs after %s, %.2fs into segment %d',
                 recording_id, after_anchor, anchor_kind, seek, seg.segment_number)
    elif how == POSTER_FRAME_AFTER_TARGET:
        log.info('Recording %d: nothing was captured %.0fs after %s, so the poster frame '
                 'is the first content after it, at the top of segment %d',
                 recording_id, after_anchor, anchor_kind, seg.segment_number)
    else:
        log.warning('Recording %d: %.0fs after %s is past everything this recording '
                    'captured, so the poster frame is the top of its last segment (%d)',
                    recording_id, after_anchor, anchor_kind, seg.segment_number)
    if skipped:
        _note_skipped_poster_frames(recording_id, skipped,
                                    f'segment {seg.segment_number} at {seek:.2f}s', None)


def finished_image_path(recording_id: int, cfg: dict = None) -> str:
    """The image a FINISHED recording shows, honoring recording.live_thumbnail
    .finished_image, or None when it has neither.

    The one place that preference is resolved, so the list page, the detail page and the
    route that serves the bytes cannot disagree about which file a row is showing.

    The unchosen image is the fallback rather than a hard miss, in both directions: every
    recording made before the poster frame existed has only a thumbnail, and a recording
    whose poster capture failed has one too. A row showing a placeholder because the
    preferred image happens to be absent would be a regression dressed up as a setting.
    """
    cfg = cfg if cfg is not None else load_config()
    for path in finished_image_candidates(recording_id, cfg):
        if os.path.exists(path):
            return path
    return None


def finished_image_candidates(recording_id: int, cfg: dict) -> list:
    """Both images a finished recording could show, preferred one first."""
    thumb = final_frame_path(recording_id, cfg)
    poster = poster_frame_path(recording_id, cfg)
    prefers_poster = (cfg.get('recording', {}).get('live_thumbnail', {})
                      .get('finished_image', FINISHED_IMAGE_POSTER) != FINISHED_IMAGE_LAST_FRAME)
    return [poster, thumb] if prefers_poster else [thumb, poster]


def finished_image_dirs(cfg: dict) -> list:
    """The folders finished_image_path() reads, for a page that needs the ids of every
    recording that HAS an image - one directory listing each, never a stat per row."""
    from .storage_dirs import POSTER_FRAMES, THUMBNAILS, image_dir

    return [image_dir(cfg, THUMBNAILS), image_dir(cfg, POSTER_FRAMES)]


def persist_final_thumbnail(recording_id: int):
    """Refresh the recording's thumbnail from the last segment that has data, so a
    finished recording keeps a final-frame screenshot at the live-thumbnail path
    (DESIGN.md: list-row thumbs + detail hero for completed/failed rows).

    Best-effort - failure only means the row shows a placeholder. Requires an app
    context. Spawns ffmpeg, so callers must keep it OUTSIDE any retry_on_locked
    closure."""
    from .config import resolve_ffmpeg_path
    from .screenshot import capture_screenshot

    cfg = load_config()
    thumb_cfg = cfg.get('recording', {}).get('live_thumbnail', {})
    if not thumb_cfg.get('enabled', True):
        return
    seg = None
    for cand in RecordingSegment.query.filter_by(recording_id=recording_id)\
            .order_by(RecordingSegment.segment_number.desc()).all():
        if cand.file_path and os.path.exists(cand.file_path) and os.path.getsize(cand.file_path) > 0:
            seg = cand
            break
    if seg is None:
        return
    from .storage_dirs import THUMBNAILS, image_dir
    thumb_dir = image_dir(cfg, THUMBNAILS)
    try:
        os.makedirs(thumb_dir, exist_ok=True)
    except OSError as exc:
        log.warning('Recording %d: cannot create thumbnail dir %s: %s', recording_id, thumb_dir, exc)
        return
    thumb_path = os.path.join(thumb_dir, f'{recording_id}.jpg')
    tmp_path = os.path.join(thumb_dir, f'{recording_id}.{uuid.uuid4().hex}.tmp.jpg')
    ffmpeg_path = resolve_ffmpeg_path(cfg.get('ffmpeg', {}).get('path', 'ffmpeg'))
    ok = capture_screenshot(
        seg.file_path, tmp_path, ffmpeg_path,
        seek_args=['-sseof', '-3'],
        timeout=thumb_cfg.get('capture_timeout_seconds', 12),
    )
    if ok:
        try:
            os.replace(tmp_path, thumb_path)
        except OSError as exc:
            log.warning('Recording %d: final thumbnail replace failed: %s', recording_id, exc)
    else:
        log.info('Recording %d: final thumbnail capture failed (seg %d)',
                 recording_id, seg.segment_number)


def delete_files(paths) -> int:
    """Unlink each existing path, best-effort. A failure on one path is logged and
    skipped (never aborts the rest). Returns the number of files actually removed.
    Callers must run this OUTSIDE any retry_on_locked closure - it's a non-idempotent
    side effect that must fire only after the DB delete has durably committed."""
    removed = 0
    for path in paths:
        try:
            if path and os.path.exists(path):
                os.remove(path)
                removed += 1
        except OSError as exc:
            log.warning('Could not delete file %s: %s', path, exc)
    return removed


def kill_all_active():
    """Terminate every ffmpeg process this process currently owns.

    Called from the shutdown signal handler so a killed/restarted run.py
    process never leaves an orphaned ffmpeg child writing to a segment file
    the next process doesn't know about. Deliberately does no DB work (unsafe
    from a signal handler) - the next process's resume_recording() already
    closes out any segment row left with ended_at IS NULL.

    stop_event is set first, before any kill: it is the app-wide "this death was
    deliberate" flag, and the watchdog now treats an exited capture process as a
    dead feed within one poll (app/watchdog.py). Without it, shutting down would
    look like a stall and the watchdog would spawn a replacement ffmpeg on the way
    out - precisely the orphan this function exists to prevent. Setting an Event
    takes no DB and no app context, so it is as signal-handler-safe as the _lock
    this function already takes.
    """
    with _lock:
        states = list(_active.values())
    for state in states:
        state.stop_event.set()
    for state in states:
        proc = state.process
        if proc and proc.poll() is None:
            log.info('Shutdown: terminating ffmpeg pid=%d', proc.pid)
            proc.terminate()
    for state in states:
        proc = state.process
        if proc and proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.warning('Shutdown: ffmpeg pid=%d did not exit, killing', proc.pid)
                proc.kill()


def get_state(recording_id: int) -> Optional[RecordingState]:
    with _lock:
        return _active.get(recording_id)


def _claim_live_state(recording_id: int, state: RecordingState) -> bool:
    """Register `state` as this recording's one live state, or refuse because another
    caller already registered one. Decides and registers under a single lock.

    The in-memory half of "a start has exactly one owner" (dev/changelog/987). A plain
    assignment here is a silent overwrite: when two callers start the same recording, the
    second one's entry displaced the first, leaving the first caller's ffmpeg and watchdog
    reachable from nothing at all - no teardown path, no kill at shutdown, and the
    connection slot held for the life of the process.
    """
    with _lock:
        if recording_id in _active:
            return False
        _active[recording_id] = state
        return True


def _adopt_copy_memory(recording_id: int, state: RecordingState) -> None:
    """Give `state` what earlier states of this recording learned about its stream's copies
    (RecordingState.unconfirmed_left and its neighbours), and keep what it learns for the
    next one. Called once a start or a resume owns the live state. Requires an app context:
    the memory of recordings that have ended is dropped here, one query for all of them."""
    with _lock:
        kept = _copy_memory.get(recording_id)
        if kept is not None:
            state.unconfirmed_left, state.dead_stream_keys, state.copy_left_accounts = kept
        else:
            _copy_memory[recording_id] = (state.unconfirmed_left, state.dead_stream_keys,
                                          state.copy_left_accounts)
        others = [rid for rid in _copy_memory if rid != recording_id and rid not in _active]
    if not others:
        return
    try:
        open_ids = {rid for (rid,) in db.session.query(Recording.id).filter(
            Recording.id.in_(others),
            Recording.status.in_(WINDOW_OPEN_STATUSES + (REC_STATUS_SCHEDULED,)))}
    except SQLAlchemyError:
        log.warning('Recording %d: could not read which recordings have ended', recording_id,
                    exc_info=True, extra={'recording_id': recording_id})
        db.session.rollback()
        return
    with _lock:
        for rid in others:
            if rid not in open_ids and rid not in _active:
                _copy_memory.pop(rid, None)


def has_live_state(recording_id: int) -> bool:
    """Whether a start or resume has registered this recording's live state."""
    with _lock:
        return recording_id in _active


def _release_live_state(recording_id: int, state: RecordingState) -> None:
    """Drop `state` from _active, but only while it is still the registered one.

    The identity test is what makes this safe on a loser's unwind path: popping by id alone
    would delete whichever state the WINNER registered, which is the exact damage
    _claim_live_state exists to prevent.
    """
    with _lock:
        if _active.get(recording_id) is state:
            del _active[recording_id]


def _claim_status_row(recording_id: int, from_statuses, to_status: str) -> bool:
    """Compare-and-swap Recording.status: move the row to `to_status` only if it is still
    one of `from_statuses`, and report whether this caller is the one that moved it.

    A conditional UPDATE rather than a read-then-write, because a read-then-write is not a
    claim: two sessions can both read SCHEDULED and both write IN_PROGRESS, and neither
    learns it lost. SQLite serializes the writes, so the second UPDATE here sees the first
    one's committed status and matches zero rows.

    Must be called from inside a retry_on_locked closure that owns the commit - this
    function deliberately does not commit, so the claim and everything the caller writes
    alongside it land in one transaction.
    """
    claimed = Recording.query.filter(
        Recording.id == recording_id,
        Recording.status.in_(tuple(from_statuses)),
    ).update({Recording.status: to_status}, synchronize_session='fetch')
    return bool(claimed)


def get_live_segment_path(recording_id: int) -> Optional[str]:
    """Return the file path of the currently-open segment for an active recording.

    Returns None if the recording isn't in _active (not IN_PROGRESS - e.g. also
    None while PAUSED, since pause_recording() pops it from _active), or if the
    current segment's DB row doesn't exist yet (e.g. the instant after a fresh
    ffmpeg launch, before RecordingSegment is committed).
    """
    state = get_state(recording_id)
    if state is None:
        return None
    seg = (RecordingSegment.query
           .filter_by(recording_id=recording_id, segment_number=state.current_segment_num)
           .first())
    if seg is None or not seg.file_path:
        return None
    return seg.file_path


def _busy_channel_ids(exclude_recording_id: int) -> set:
    """Channel ids that another IN_PROGRESS recording is currently using - the
    busy-member skip rule (2026-07-20): group member selection prefers a
    free member over one that would preempt/handoff a live recording, but will
    knowingly take a busy member when no alternative active member exists."""
    rows = (db.session.query(Recording.channel_id)
            .filter(Recording.status == REC_STATUS_IN_PROGRESS,
                    Recording.id != exclude_recording_id,
                    Recording.channel_id.isnot(None)).all())
    return {r[0] for r in rows}


def _busy_account_channel_ids(members, exclude_recording_id: int) -> tuple:
    """(the channel ids of `members` whose account has no connection slot a recording could
    take right now, the ones whose account has one only by cutting off an IPTV player on the
    output feed) - connection_limits.seat_standing(), the answer the output's own pick reads.

    The account-level sibling of the busy-channel rule above, and the same shape: prefer
    a member the recording can start on immediately, fall back to one it cannot when
    nothing else survives. Since the connection limit became a hard ceiling
    (dev/changelog/854) a member on a full account no longer risks the provider account -
    it costs capture time, because the start waits for a slot instead of connecting. So a
    group spanning several accounts rolls over to an idle one rather than queueing behind
    a busy one, and waiting is what is left when every eligible member is on a full
    account (dev/changelog/855). An account an IPTV player holds sits between the two: the
    recording connects at once there, but cuts the player off, so an empty account is taken
    first (dev/changelog/1642).

    The recording's own slot is discounted: at failover it already holds one on its
    current account, and a same-account swap keeps that slot rather than competing for it.
    """
    from . import connection_limits as connlim
    standing = connlim.seat_standing({ch.account_id for ch in members}, 'recording',
                                     exclude_holder=('recording', exclude_recording_id))
    full = {ch.id for ch in members if standing.get(ch.account_id) == connlim.SEAT_NONE}
    watched = {ch.id for ch in members
               if standing.get(ch.account_id) == connlim.SEAT_BY_CUTTING_VIEWER}
    paused = {ch.id for ch in members
              if standing.get(ch.account_id) == connlim.SEAT_BY_PAUSING_PICTURE}
    return full, ViewerAccounts(watched | paused, watched)


class ViewerAccounts(frozenset):
    """The channels a recording reaches only by taking a connection the IPTV output holds.
    `watched` are the ones where that cuts off a play or a picture-in-picture channel's big
    picture; on the rest it only pauses a picture no TV has as its big one, so those are
    taken first (dev/docs/DESIGN-pip-channels.md 8.2). A plain set handed where one of these
    is read counts as all watched."""

    def __new__(cls, ids=(), watched=()):
        self = super().__new__(cls, ids)
        self.watched = frozenset(watched)
        return self


def _watched(viewer_account) -> frozenset:
    return getattr(viewer_account, 'watched', frozenset(viewer_account))


def _viewer_account_note(best, took: bool, skipped, viewer_account=frozenset()) -> str:
    """The member-selection event's clause about IPTV players on the output feed: the
    connection it takes from one, or the members it passed over so as not to, or ''."""
    if took and best.id not in _watched(viewer_account):
        return (f' - no channel on an account with a connection nobody is using, so it takes '
                f'one a picture-in-picture channel can spare on "{best.account.name}": a TV '
                f'watching it keeps its big picture')
    if took:
        return (f' - no channel on an account with a connection nobody is using, so it takes '
                f'the one an IPTV player is watching on "{best.account.name}"')
    if skipped:
        return (' - passed over member(s) on an account an IPTV player is watching on, so '
                'as not to cut it off: ' + ', '.join(f'"{ch.name}"' for ch in skipped))
    return ''


#: Said on a recording that uses a row a "this copy only" answer keeps off its game, because
#: nothing else could carry it: a kept-off row is a last resort, never a refusal
#: (recording_copies.kept_off_for(), dev/changelog/2045).
NOTE_KEPT_OFF_LAST_RESORT = ('you kept this copy off this game, and nothing else could carry '
                             'the recording, so it is used rather than not recording')


#: Said when a recording uses a channel like one a person marked for its game, because nothing else
#: could carry it (app/channel_likeness.py).
NOTE_LIKE_LAST_RESORT = ('it is like a channel you marked for this game, and nothing else could carry the '
                         'recording, so it is used rather than not recording')


def _like_note(rows) -> str:
    """The clause a member-selection or failover event adds for members passed over for being like
    a channel a person marked for the recording's game."""
    if not rows:
        return ''
    return (' - passed over for being like a channel you marked for this game: '
            + ', '.join(f'"{ch.name}"' for ch in rows[:3])
            + (f' and {len(rows) - 3} more' if len(rows) > 3 else ''))


def _kept_off_note(rows) -> str:
    """The clause a member-selection or failover event adds for rows passed over because a
    "this copy only" answer keeps them off the recording's game."""
    if not rows:
        return ''
    return (' - passed over copy(ies) you kept off this game: '
            + ', '.join(f'"{ch.name}" ({ch.account.name if ch.account else ch.account_id})'
                        for ch in rows))


#: Why a channel no health score put first was taken (event_channels.passed_before_start()).
NOTE_PASSED_BEFORE_START = 'it goes first because it passed the health check just before this recording started'


@dataclass
class GroupStartPick:
    """_pick_group_start()'s answer: the row a group recording would start on (`best`, None
    when the group has nobody to record from), the candidates it was chosen from, and what
    the choice passed over, for the start's event to say."""
    best: object
    members: list
    latest: dict
    selection: object
    by_game: 'GameMemberFilter'
    game_override: bool
    skipped_blocked: list
    blocked_ids: set
    busy: set
    busy_account: set
    viewer_account: frozenset
    streams: object
    blocked_all: set = field(default_factory=set)
    streak_threshold: int = DEFAULT_FAILING_STREAK_THRESHOLD
    # Member rows a "this copy only" answer keeps off the recording's game, left out of the
    # pick; `kept_off_last_resort` when nothing else was left and the pick is one of them.
    kept_off_rows: list = field(default_factory=list)
    kept_off_last_resort: bool = False
    # The same for members like a channel marked for the game (app/channel_likeness.py).
    like_rows: list = field(default_factory=list)
    like_last_resort: bool = False

    def starts_now(self) -> bool:
        """Whether the pick is a row the start can open right away: not one another
        recording is on, and not on an account that is full or blocked, where the start
        waits or hands a live recording off."""
        best = self.best
        return (best is not None and best.id not in self.busy
                and best.id not in self.busy_account
                and best.account_id not in self.blocked_all)

    def copy_note(self) -> str:
        """The clause a member-selection event adds when the row picked is another
        account's copy of a member, with what kept the member itself from being used; ''
        otherwise."""
        from .channel_groups import stands_in_for
        best = self.best
        own = stands_in_for(self.streams, best)
        if own is not None:
            account = own.account.name if own.account else f'account {own.account_id}'
            if own.account_id in self.blocked_all or own.id in self.busy_account:
                why = _cannot_carry_reason(own.account_id)
            elif own.id in self.busy:
                why = f'another recording is using "{own.name}"'
            elif is_streaking(own, self.streak_threshold):
                why = f'"{own.name}" is failing its health checks on account "{account}"'
            elif own.id in self.viewer_account:
                why = (f'an IPTV player is using account "{account}", and this leaves it '
                       f'alone')
            else:
                why = f'"{own.name}" could not be used on account "{account}"'
            return (f' - "{best.name}" is not in the merged channel: it is the same provider stream as '
                    f'its channel "{own.name}" through account "{best.account.name}", used '
                    f'because {why}')
        return ''


def _pick_group_start(rec, recording_id: int, cfg: dict, at=None) -> GroupStartPick:
    """The row a group recording starts on right now (_group_start_pick()), with the rows a
    "this copy only" answer keeps off its game left out (recording_copies.kept_off_for()).
    When that leaves nothing to start on, the pick is made again with them: a kept-off row
    is a last resort, never a refusal, and the start's event says so."""
    from . import recording_copies
    kept_off = recording_copies.kept_off_for(rec)
    like = recording_copies.like_marked_for(rec, recording_members(rec.group.memberships), cfg)
    pick = _group_start_pick(rec, recording_id, cfg, at, kept_off | like)
    if like:
        passed = [ch for ch in pick.kept_off_rows if ch.id in like and ch.id not in kept_off]
        pick.kept_off_rows = [ch for ch in pick.kept_off_rows if ch.id in kept_off]
        if passed and not pick.starts_now():
            # The same last resort, tried before the rows the person kept off themselves.
            again = _group_start_pick(rec, recording_id, cfg, at, kept_off)
            if again.best is not None and again.best.id in like and (pick.best is None or again.starts_now()):
                again.like_last_resort = True
                return again
        pick.like_rows = passed
    if not kept_off or not pick.kept_off_rows or pick.starts_now():
        return pick
    # Nothing, or only a row the start would wait on (busy, its account full or blocked):
    # a kept-off row that could start now records rather than waiting.
    again = _group_start_pick(rec, recording_id, cfg, at, frozenset())
    if again.best is not None and again.best.id in kept_off and (pick.best is None
                                                                 or again.starts_now()):
        again.kept_off_last_resort = True
        return again
    return pick


def _group_start_pick(rec, recording_id: int, cfg: dict, at=None,
                      kept_off=frozenset()) -> GroupStartPick:
    """The row a group recording starts on right now: the one pick record start and the
    check before it share (channel_tester._group_check_target), so a check never passes on
    one row for a recording about to start on another. `at` is when the start happens, for
    a block that begins or ends before then; seats are read as they stand now. Requires an
    app context. Writes nothing.

    `kept_off` are rows left out like a member that already failed, before the block drop
    and both format filters; a member row among them still brings its stream's rows on
    other accounts.

    In the order the rules are applied (.claude/rules/channel-groups.md): the members with
    Recording on; for a recording of one game, only those that may carry it
    (dev/changelog/1690), and when none can, all of them, said on the recording as the
    format lock's zero-survivors override is; members on a blocked account dropped, before
    the format lock, like a member that already failed (dev/changelog/1151); each
    member's copies on other accounts brought in (channel_groups.stream_candidates(),
    DESIGN-provider-streams.md 8.1), a blocked member's included; the format lock, over
    members and copies alike; then the busy cascade, relaxed one step at a time and applied
    after the format filter so it cannot empty the list ahead of the lock's override
    (dev/changelog/754). Health score ranks inside every step, by stream: copies of one
    stream are one member (rank_members())."""
    from .account_blocks import blocked_account_ids, split_blocked
    from .channel_groups import stream_candidates
    from .test_lookup import latest_tests_by_channel
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    members = recording_members(rec.group.memberships)
    by_game = game_members(rec, members)
    game_override = bool(members) and not by_game.members
    if not game_override:
        members = by_game.members
    kept_rows = [ch for ch in members if ch.id in kept_off]
    members = [ch for ch in members if ch.id not in kept_off]
    blocked_all = blocked_account_ids(None, at=at)
    blocked_ids = {ch.account_id for ch in members} & blocked_all
    unblocked, skipped_blocked = split_blocked(members, blocked_ids)
    # When every member is blocked they all stay, and the slot acquire refuses and defers:
    # the recording waits for a block to end, unless a copy one of them brings can take it.
    all_blocked = not unblocked
    if all_blocked:
        skipped_blocked = []
    else:
        members = unblocked
    if not game_override:
        members = by_game.preferred(members)
    # A blocked member still brings its copies. For a game, only one whose guide shows it
    # when any member's does: a station with no guide may be showing the other game.
    lend_pool = [ch for ch in skipped_blocked + kept_rows
                 if game_override or not by_game.carry or ch.id in by_game.carry]
    latest_by_channel = latest_tests_by_channel(
        [ch.id for ch in members] + [ch.id for ch in lend_pool])
    streams = stream_candidates(rec.group, [] if all_blocked else members, latest_by_channel,
                                cfg, streak_threshold,
                                lend=(members + lend_pool) if all_blocked else lend_pool,
                                blocked=blocked_all, exclude_ids=frozenset(kept_off),
                                ahead=event_channels.passed_before_start(rec))
    # A member whose measured format differs from the lock is skipped HERE, where the
    # member is chosen - never by unticking its Recording switch, which is user intent and
    # is written by a human alone (DESIGN-channel-groups-model.md 4.1, 5). A copy is judged
    # as its member would be, so one that matches is a survivor though its member is blocked.
    selection = format_eligible_members(rec.group, streams.channels or members,
                                        latest_by_channel)
    members = selection.members
    busy = _busy_channel_ids(recording_id)
    busy_account, viewer_account = _busy_account_channel_ids(members, recording_id)

    def _best(exclude):
        return pick_best_member(members, latest_by_channel, exclude_ids=exclude,
                                streak_threshold=streak_threshold, streams=streams)

    best = _best(busy | busy_account | viewer_account)
    if best is not None and viewer_account and gives_way(best, members, streak_threshold, latest_by_channel,
                                                         busy | busy_account):
        # Sparing an IPTV player never sends a recording to a feed the health checks say
        # is down, one in another language, or one a person set to be tried last: the recording always wins (DESIGN-output-feed.md 4.4).
        best = None
    if best is None and viewer_account:
        # Nothing on an empty account. A picture-in-picture channel's small picture gives
        # way before anything a TV would lose its picture without
        # (DESIGN-pip-channels.md 8.2), and never for a feed on a failing streak.
        best = _best(busy | busy_account | _watched(viewer_account))
        if best is not None and gives_way(best, members, streak_threshold, latest_by_channel, busy | busy_account):
            best = None
    if best is None:
        # Cut off an IPTV player before waiting: the recording is what the app is for
        # (DESIGN-output-feed.md 4.4).
        best = _best(busy | busy_account)
    if best is None:
        # Nothing on an account with a free slot. Take a free *channel* on a full account
        # and wait for the slot rather than handing off a live recording.
        best = _best(busy)
    if best is None:
        # No free active member - knowingly take the busy one (the handoff check in
        # start_recording gracefully stops the recording occupying it).
        best = _best(frozenset())
    return GroupStartPick(best, members, latest_by_channel, selection, by_game, game_override,
                          skipped_blocked, blocked_ids, busy, busy_account, viewer_account,
                          streams, blocked_all, streak_threshold, kept_off_rows=kept_rows)


def start_recording(app, recording_id: int):
    """Transition a SCHEDULED recording to IN_PROGRESS and launch ffmpeg."""
    with app.app_context():
        rec = db.session.get(Recording, recording_id)
        if rec is None:
            log.error('start_recording: recording %d not found', recording_id)
            return
        if rec.status not in (REC_STATUS_SCHEDULED,):
            log.warning('start_recording: recording %d already %s, skipping', recording_id, rec.status)
            return
        if rec.made_by_login_id is not None:
            # Made from a ChannelBin TV: its login's live plays make room once it is capturing
            # (output_feed.recording_starting(), a note in memory). Nothing here waits on a play.
            from . import output_feed
            output_feed.recording_starting(rec.made_by_login_id, rec.id, rec.program_title or rec.name)

        # mp4 conversion collision avoidance, 'wait' policy only (recording.post_process.
        # collision_policy). 'cancel' needs no check here - a live conversion yields to
        # this recording on its own (app/postprocessor.py's own poll loop) without ever
        # delaying the start; DESIGN-concurrency.md's "recordings always win" doctrine
        # predates conversion as an actor, so this extends it rather than reopening it.
        # Checked before any of the group-member-resolution work below, so a defer/fail
        # doesn't waste it - a retry re-enters this function and redoes it fresh.
        collision_policy = load_config()['recording']['post_process'].get('collision_policy', 'cancel')
        if collision_policy == 'wait':
            from . import postprocessor
            if postprocessor.has_active_conversion():
                now = datetime.utcnow()
                if rec.stop_time <= now:
                    log.error('Recording "%s" (#%d): stop time already passed while waiting '
                              'for a live mp4 conversion to finish - giving up', rec.name, recording_id,
                              extra={'recording_id': recording_id, 'already_alerted': True})

                    @retry_on_locked()
                    def _fail_conversion_collision_and_commit():
                        r = db.session.get(Recording, recording_id)
                        r.status = REC_STATUS_FAILED
                        r.completed_at = now
                        r.failure_reason = FAILURE_CONVERSION_COLLISION
                        add_recording_event(
                            recording_id, RECORDING_FAILED,
                            detail="Never started: waited for a live mp4 conversion to finish "
                                   "(recording.post_process.collision_policy: wait), but the "
                                   "recording's own stop time passed first")
                        db.session.commit()

                    _fail_conversion_collision_and_commit()
                    from .health_score import dismiss_recording_failing_alerts
                    dismiss_recording_failing_alerts(recording_id)
                    end_capture_wait(recording_id)
                    from .alerts import create_alert
                    create_alert(
                        'RECORDING_FAILED_CONVERSION_COLLISION',
                        f'Recording failed: {rec.name}',
                        body="Waited for a live mp4 conversion to finish (collision_policy: "
                             "wait), but the recording's own window ended first.",
                        source='recorder', recording_id=recording_id,
                    )
                    return

                if not RecordingEvent.query.filter_by(
                        recording_id=recording_id, event_type=RECORDING_START_DEFERRED).first():
                    @retry_on_locked()
                    def _mark_deferred_and_commit():
                        add_recording_event(
                            recording_id, RECORDING_START_DEFERRED,
                            detail="Start deferred: a live mp4 conversion is using local "
                                   "resources (recording.post_process.collision_policy: "
                                   "wait) - will retry once it's clear.")
                        db.session.commit()

                    _mark_deferred_and_commit()

                converting = [db.session.get(Recording, cid)
                              for cid in postprocessor.active_conversion_ids()]
                converting = [c for c in converting if c is not None]
                _note_start_deferred(
                    recording_id,
                    f'the mp4 conversion of "{converting[0].name}" to finish' if converting
                    else 'a live mp4 conversion to finish')

                log.info('Recording %d: deferring start - a live mp4 conversion is running '
                         '(collision_policy: wait)', recording_id)
                from .scheduler import reschedule_recording_start
                reschedule_recording_start(recording_id, now + timedelta(seconds=30))
                return

        # Group-backed recording: re-resolve the best member NOW (scores may have
        # shifted since creation) and point channel_id/url at it before anything
        # else reads them (handoff check, slot acquisition, ffmpeg launch).
        if rec.group_id is not None and rec.group is not None:
            cfg = load_config()
            pick = _pick_group_start(rec, recording_id, cfg)
            best, members, latest_by_channel = pick.best, pick.members, pick.latest
            selection, by_game, game_override = pick.selection, pick.by_game, pick.game_override
            skipped_blocked, blocked_ids = pick.skipped_blocked, pick.blocked_ids
            busy, busy_account, viewer_account = pick.busy, pick.busy_account, pick.viewer_account
            # Derived from what was actually picked, not from which branch ran: one fact,
            # read the same way by the note and by the event's extra_data.
            took_busy = best is not None and best.id in busy
            took_busy_account = best is not None and best.id in busy_account
            took_viewer_account = best is not None and best.id in viewer_account
            if best is not None:
                from .accounts import normalize_url
                skipped_busy = [ch for ch in members if ch.id in busy and ch.id != best.id]
                skipped_busy_account = [ch for ch in members if ch.id in busy_account
                                        and ch.id not in busy and ch.id != best.id]
                skipped_viewer_account = [] if took_busy_account else [
                    ch for ch in members if ch.id in viewer_account
                    and ch.id not in busy and ch.id != best.id]
                if took_busy:
                    busy_note = (' - channel is busy with another recording but no free '
                                 'active channel exists; taking it (same-channel handoff)')
                elif skipped_busy:
                    busy_note = (' - skipped busy channel(s): '
                                 + ', '.join(f'"{ch.name}"' for ch in skipped_busy))
                else:
                    busy_note = ''
                if took_busy_account:
                    busy_note += (f' - no channel on an account with a free connection slot, '
                                  f'so the start waits for one on "{best.account.name}"')
                elif skipped_busy_account:
                    busy_note += (' - rolled over to a free account, past: '
                                  + ', '.join(f'"{ch.name}"' for ch in skipped_busy_account))
                busy_note += _viewer_account_note(best, took_viewer_account,
                                                  skipped_viewer_account, viewer_account)
                if not game_override:
                    busy_note += _skipped_game_note(by_game.skipped, by_game.game)
                    busy_note += by_game.picture_note()
                if skipped_blocked:
                    busy_note += (' - skipped member(s) on a blocked account: '
                                  + ', '.join(f'"{ch.name}" ({ch.account.name})'
                                              for ch in skipped_blocked))
                elif best.account_id in blocked_ids:
                    busy_note += (f' - every channel is on a blocked account, so the start '
                                  f'waits for the block on "{best.account.name}" to end')
                busy_note += pick.copy_note()
                from .duplicate_streams import row_key
                if row_key(best) in pick.streams.ahead:
                    busy_note += f' - {NOTE_PASSED_BEFORE_START}'
                busy_note += _kept_off_note(pick.kept_off_rows)
                if pick.kept_off_last_resort:
                    busy_note += f' - {NOTE_KEPT_OFF_LAST_RESORT}'
                busy_note += _like_note(pick.like_rows)
                if pick.like_last_resort:
                    busy_note += f' - {NOTE_LIKE_LAST_RESORT}'
                from .channel_groups import stands_in_for
                copy_of = stands_in_for(pick.streams, best)

                # The group's lock left nothing eligible and we are recording anyway
                # (DESIGN-channel-groups-model.md 15.2). Principle 2 says complete the
                # recording; principle 1 says never hide the damage - so the fact rides
                # on the recording itself, not only on an alert the user may never open.
                override_detail = None
                if selection.override:
                    got = format_label(format_key(latest_by_channel.get(best.id)))
                    override_detail = (
                        f'Recorded from "{best.name}" at {got}. This merged channel is locked to '
                        f'{format_label(selection.reference)} and no channel matched'
                        f'{format_override_words(selection, latest_by_channel)}.')

                game_detail = None
                if game_override:
                    shows = dict((ch.id, what) for ch, what in by_game.skipped).get(best.id, 'something else')
                    game_detail = (f'Recording from "{best.name}", whose guide shows {shows} at this time, not '
                                   f'{by_game.game}. No channel in merged channel "{rec.group.name}" with Recording on '
                                   f'shows {by_game.game} then, so the recording starts on the best of them '
                                   'rather than not at all.')

                selected_detail = (f'Merged channel "{rec.group.name}": recording from "{best.name}" '
                                   f'({best.account.name}, {score_words(best)})'
                                   f'{busy_note}')
                # A start that is waiting re-enters here on every retry. The member it names
                # is re-decided each time and written to the row, but the event is written
                # only when what it says has changed - otherwise a two-hour wait on a
                # blocked account buries the recording's history under identical rows.
                last_selected = (RecordingEvent.query
                                 .filter_by(recording_id=recording_id,
                                            event_type=GROUP_MEMBER_SELECTED)
                                 .order_by(RecordingEvent.id.desc()).first())
                repeat_selection = (last_selected is not None
                                    and last_selected.detail == selected_detail)

                @retry_on_locked()
                def _select_group_member_and_commit():
                    rec.channel_id = best.id
                    rec.url = normalize_url(best.stream_url, best.account)
                    if not repeat_selection:
                        add_recording_event(recording_id, GROUP_MEMBER_SELECTED,
                            detail=selected_detail,
                            extra={'group_id': rec.group_id, 'channel_id': best.id,
                                   'effective_score': effective_score(best),
                                   'took_busy': took_busy,
                                   'skipped_busy_channel_ids': [ch.id for ch in skipped_busy],
                                   'took_busy_account': took_busy_account,
                                   'skipped_busy_account_channel_ids': [
                                       ch.id for ch in skipped_busy_account],
                                   'took_viewer_account': took_viewer_account,
                                   'skipped_viewer_account_channel_ids': [
                                       ch.id for ch in skipped_viewer_account],
                                   'skipped_blocked_channel_ids': [
                                       ch.id for ch in skipped_blocked],
                                   # The member this row stands in for when it is another
                                   # account's copy of one and not itself a member.
                                   'stream_copy_of_channel_id': (
                                       copy_of.id if copy_of is not None else None)})
                    if override_detail and not repeat_selection:
                        add_recording_event(recording_id, RECORDING_FORMAT_OVERRIDE,
                            detail=override_detail,
                            extra={'group_id': rec.group_id, 'channel_id': best.id,
                                   'locked_format': list(selection.reference),
                                   'recorded_format': list(
                                       format_key(latest_by_channel.get(best.id)) or [])})
                    if game_detail and not repeat_selection:
                        add_recording_event(recording_id, DIAGNOSTICS, detail=game_detail,
                            extra={'kind': DIAGNOSTIC_KIND_OTHER_PROGRAM, 'group_id': rec.group_id,
                                   'channel_id': best.id,
                                   'skipped_channel_ids': [ch.id for ch, _ in by_game.skipped]})
                    db.session.commit()

                if game_detail and not repeat_selection:
                    log.warning('Recording %d: %s', recording_id, game_detail,
                                extra={'recording_id': recording_id})
                _select_group_member_and_commit()

        # Case 2: if a recording on this same channel - or the same channel group
        # (two group recordings may have resolved to different members) - is already
        # running, this is a planned handoff, not a conflict - gracefully stop it.
        handoff_from_id = None
        if rec.channel_id is not None or rec.group_id is not None:
            same_source = []
            if rec.channel_id is not None:
                same_source.append(Recording.channel_id == rec.channel_id)
            if rec.group_id is not None:
                same_source.append(Recording.group_id == rec.group_id)
            old = Recording.query.filter(
                db.or_(*same_source),
                Recording.status == REC_STATUS_IN_PROGRESS,
                Recording.id != recording_id,
            ).first()
            if old is not None:
                log.info('Recording %d: same-channel handoff from recording %d', recording_id, old.id)
                _handoff_stop_old_recording(app, old.id, recording_id)
                handoff_from_id = old.id

        cfg = load_config()
        dvr_dir = cfg['recording']['dvr_output_dir']
        # Not os.path.isdir(): it answers False for a stale mount too, so a dead NAS
        # used to fail the recording with "does not exist" and send the operator off to
        # mkdir a directory that was already there (dev/changelog/723).
        dvr_probe = probe_dir(dvr_dir)
        if dvr_probe.outcome != PATH_OK:
            dvr_reason = describe_dir_problem(dvr_dir, dvr_probe)
            log.error('Cannot start recording "%s" (#%d): DVR output directory %s', rec.name, recording_id, dvr_reason,
                      extra={'recording_id': recording_id})

            @retry_on_locked()
            def _mark_missing_dvr_dir_and_commit():
                rec.status = REC_STATUS_FAILED
                rec.completed_at = datetime.utcnow()
                rec.failure_reason = FAILURE_DVR_DIR_UNUSABLE
                add_recording_event(recording_id, RECORDING_FAILED,
                                    detail=f'DVR output directory {dvr_reason}')
                db.session.commit()

            _mark_missing_dvr_dir_and_commit()
            from .health_score import dismiss_recording_failing_alerts
            dismiss_recording_failing_alerts(recording_id)
            end_capture_wait(recording_id)
            return

        if rec.group_id is None and rec.channel is None:
            # Its row was deleted: another account's row of the same provider channel, when
            # one exists now (dev/changelog/2033).
            _recover_carrier(recording_id)
            db.session.refresh(rec)
        if _not_carried(rec):
            # Nothing opens a channel none of the subscriptions lists
            # (DESIGN-provider-lineups.md 4.2): it waits for a sync to list it and records
            # what is left, and says why either way. A group's recording gets here only when
            # the group had no row to start on and the row it was scheduled on is such a one.
            _defer_start_not_carried(rec, datetime.utcnow())
            return
        account_id = rec.channel.account_id if (rec.channel_id and rec.channel) else None
        seated = False
        kept_off, kept_own_id = frozenset(), None
        if account_id is not None and rec.group_id is None:
            from . import recording_copies
            kept_off = recording_copies.kept_off_for(rec)
            # The carrier is chosen when the stream is opened: another account's row that
            # is strictly better takes the place of the one the recording was scheduled on.
            move = _start_on_better_carrier(app, recording_id, account_id, kept_off)
            if move.lost:
                return
            if move.account_id is not None:
                account_id, seated = move.account_id, True
            elif rec.channel_id in kept_off:
                # A "this copy only" answer keeps this row off the recording's game: any
                # other account's row with a seat nobody gives up, and this one when none
                # has. Keeping a copy off a game is never worth a seat somebody holds.
                kept_own_id = rec.channel_id
                move = _move_to_stream_copy(app, recording_id, account_id, kept_off=kept_off,
                                            free_only=True)
                if move.lost:
                    return
                if move.account_id is not None:
                    account_id, seated = move.account_id, True
        if account_id is not None:
            if not seated and not _try_acquire_slot_with_preemption(app, recording_id, account_id,
                                                                    channel_id=rec.channel_id):
                # Another account's copy of the same stream first, then another channel
                # showing the same program (DESIGN-provider-streams.md 7.1).
                move = _move_to_stream_copy(app, recording_id, account_id, kept_off=kept_off,
                                            last_resort=True)
                if move.lost:
                    return
                if move.account_id is None:
                    copy_note = move.note
                    move = _move_off_full_account(app, recording_id, account_id)
                    if move.lost:
                        return
                    if move.account_id is None:
                        note = ' '.join(n for n in (copy_note, move.note) if n) or None
                        _defer_start_for_slot(app, recording_id, account_id, move_note=note)
                        return
                account_id = move.account_id
            elif not seated and kept_own_id is not None:
                # The seat on its own account is held and nothing better could take it.
                _note_kept_off_start(recording_id, kept_own_id)
            # Fairness, checked only now that a slot is actually held: yielding on the
            # mere existence of an earlier waiter would defer this recording even when
            # the account has slots to spare. at_limit() is advisory and racy by its own
            # docstring, which is exactly what it is used for here - it orders two
            # waiters, it never decides whether this recording may connect. The acquire
            # above already decided that.
            #
            # A handoff is exempt: its predecessor released this very slot moments ago at
            # :404, and yielding it to a third recording would leave the gap the handoff
            # exists to avoid.
            if handoff_from_id is None:
                from . import connection_limits as connlim
                ahead = _earlier_waiter_for_slot(recording_id, account_id, rec.start_time)
                if ahead is not None and connlim.at_limit(account_id):
                    if _yield_start_seat(recording_id, account_id):
                        _defer_start_for_slot(app, recording_id, account_id, waiting_on=ahead)
                    return

        # Registration comes BEFORE the status claim, and abort_recording commits ABORTED
        # before ITS teardown. The two orderings interlock, and that pairing is what closes
        # the window rather than either edit on its own: either the abort's status write
        # lands first, in which case the claim below refuses and nothing spawns, or the
        # claim wins, in which case this registration is already visible to the teardown
        # that necessarily follows the abort's write (dev/changelog/987).
        #
        # Nothing is released on this refusal: the caller holding the live state holds the
        # slot too, under the same (recording, id) key this one just re-acquired. The seat
        # is only put back on that caller's account, when this one's acquire was on another
        # (a row the owner moved after this start read it).
        state = RecordingState()
        if not _claim_live_state(recording_id, state):
            log.warning('start_recording: recording %d already has live state - another '
                        'caller owns this capture, so this start does nothing', recording_id)
            if account_id is not None:
                _settle_shared_seat(recording_id, account_id, scheduled_counts=True)
            return
        _adopt_copy_memory(recording_id, state)

        @retry_on_locked()
        def _claim_in_progress_and_commit():
            """Claim the row SCHEDULED -> IN_PROGRESS, and return whether this caller won.

            The status check at the top of this function is not the claim: everything
            between it and here - group member resolution, the handoff query, the DVR probe,
            the slot acquire - runs while the row is still SCHEDULED, so a second caller
            passes that same check and arrives here too. Measured, not theorized: an overdue
            start_<id> job dispatched by APScheduler's first pass after a restart and the
            startup sweep's own case 2b both reached a launch on every run
            (dev/changelog/987).
            """
            if not _claim_status_row(recording_id, (REC_STATUS_SCHEDULED,),
                                     REC_STATUS_IN_PROGRESS):
                db.session.rollback()
                return False
            r = db.session.get(Recording, recording_id)
            now = datetime.utcnow()
            r.started_at = now
            if r.start_time < now and (now - r.start_time).total_seconds() > 60:
                late_secs = (now - r.start_time).total_seconds()
                log.warning('Recording %d: starting %.0fs after scheduled start (system delay); adjusting start_time',
                            recording_id, late_secs)
                from .database import RECORDING_STARTED_LATE
                add_recording_event(recording_id, RECORDING_STARTED_LATE,
                                    detail=f'Started {late_secs/60:.1f} min after scheduled time due to system delay; start_time adjusted to actual start')
                r.start_time = now
            if handoff_from_id is not None:
                add_recording_event(recording_id, RECORDING_HANDOFF,
                                    detail=f'Started via handoff from recording #{handoff_from_id} on the same channel')
            _snapshot_channel_health(r)
            db.session.commit()
            return True

        try:
            claimed = _claim_in_progress_and_commit()
        except Exception:
            # A claim that raised (the database, usually) decided nothing, and nothing has
            # been spawned. Leaving the live state registered would make the scheduler's
            # next try of this start stop at "already has live state" and return as if it
            # had worked, with the row still SCHEDULED and the account's seat held
            # (dev/changelog/1590). This caller registered the state, so no other caller
            # owns the capture or the seat: both are this one's to give back.
            _release_live_state(recording_id, state)
            if account_id is not None:
                from . import connection_limits as connlim
                connlim.release(account_id, 'recording', recording_id)
            raise
        if not claimed:
            _abandon_unclaimed_start(recording_id, state, account_id)
            return
        if account_id is not None:
            _hold_seat_after_claim(recording_id, account_id)

        # From here the row is claimed, so a raise can no longer be answered by the
        # scheduler trying the start again: start_recording() refuses a row that is not
        # SCHEDULED. Whatever raises below is unwound here and the capture brought back
        # through the resume path (_recover_claimed_launch, dev/changelog/1601).
        try:
            _start_claimed_capture(app, recording_id)
        except Exception as exc:
            _recover_claimed_launch(app, recording_id, state, account_id, exc, 'start')


def _start_claimed_capture(app, recording_id: int):
    """The rest of start_recording() once its claim is won: clear what the wait left
    standing, refresh the program details, launch segment 1."""
    # Neither is worth a minute of the recording: a standing alert or wait note is
    # cleared again by the next thing that ends them.
    try:
        from .health_score import dismiss_recording_failing_alerts
        dismiss_recording_failing_alerts(recording_id)
        end_capture_wait(recording_id)
    except SQLAlchemyError:
        log.warning('Recording %d: could not clear its waiting alert or wait note at '
                    'record start - starting the capture anyway', recording_id,
                    exc_info=True)
        db.session.rollback()

    # Re-read the program's synopsis/genre/rating from the guide now that the channel
    # is settled: a recording scheduled days ago may be describing a program the
    # provider has since revised (dev/changelog/1055). Its own DB unit, deliberately
    # kept out of everything around it - and it never raises into the start path,
    # because a description is a convenience and Product Principle 2 does not let one
    # cost a capture.
    try:
        from .recording_metadata import refresh_from_guide
        refresh_from_guide(recording_id)
    except SQLAlchemyError:
        log.warning('Recording %d: could not refresh the program details at record '
                    'start - keeping what was captured when it was scheduled',
                    recording_id, exc_info=True)
        # The launch below shares this session, so a half-failed unit has to be put
        # back rather than carried into it.
        db.session.rollback()

    # 1-based segment numbering for new recordings (DESIGN.md section 5 -
    # display matches filenames); pre-existing recordings keep 0-based files.
    _launch_segment(app, recording_id, seg_num=1)


# How long after a start or a resume raised, with the recording already claimed, its capture
# is tried again. The scheduler's own pace for a start that raised before its claim
# (scheduler.JOB_ERROR_RETRY_SECONDS).
CLAIMED_LAUNCH_RETRY_SECONDS = 60


def _recover_claimed_launch(app, recording_id: int, state: RecordingState, account_id,
                            exc: Exception, what: str) -> str:
    """Unwind a start or resume (`what`) that raised after it registered its live state,
    and arm resume_<id> to bring the capture back while the window is open. Returns the
    error as it was written down.

    Without it the row sits IN_PROGRESS (or PAUSED / RETRYING) with live state and a seat
    held and nothing capturing: every later resume stops at "already has live state", and
    the stop job fails the recording for having no segments (dev/docs/BUGS.md 2026-11-16).
    The same state after a crash is what startup recovery hands to resume_recording(), so
    that is the path taken here too, a minute later.

    Everything the launch may have acquired is given back first: an ffmpeg already attached
    to the state, its open segment row and spool, the live state, the seat. An ffmpeg
    spawned but not yet attached is killed by _launch_segment itself before it raises.
    Never raises: the database is the likeliest cause of the raise, so each step is tried
    on its own and a step that fails is logged and passed over."""
    error = mask_creds_in_text(f'{type(exc).__name__}: {exc}')[:300]

    def _step(name, fn):
        try:
            return fn()
        except Exception:
            log.warning('Recording %d: after its %s raised, could not %s', recording_id, what,
                        name, exc_info=True)
            return None

    _step('roll the session back', db.session.rollback)
    # The full teardown only when a process was attached, since that is when this launch
    # has an open segment of its own to close. With none attached, an open row is one a
    # crash left, and the next resume owes it its real end time and SERVICE_RESTART.
    if state.process is not None and get_state(recording_id) is state:
        if _step('finish the teardown', lambda: _teardown_active_ffmpeg(
                app, recording_id, exit_reason='ERROR', hard_kill=True)) is None:
            _step('roll the session back', db.session.rollback)
    # Whatever the teardown did not reach. Each is a no-op when it did.
    state.stop_event.set()
    proc = state.process
    if proc is not None and proc.poll() is None:
        _step('stop its ffmpeg', lambda: terminate_or_kill(proc, hard=True))
    if state.stderr_fh is not None or state.stderr_path:
        _discard_stderr_spool(state.stderr_path, state.stderr_fh)
        state.stderr_fh, state.stderr_path = None, None
    _release_live_state(recording_id, state)
    if account_id is not None:
        from . import connection_limits as connlim
        _step('give its seat back',
              lambda: connlim.release(account_id, 'recording', recording_id))

    retry_at = datetime.utcnow() + timedelta(seconds=CLAIMED_LAUNCH_RETRY_SECONDS)
    TRY_AGAIN, WINDOW_ENDS, MOVED_ON = 'again', 'window', 'moved_on'

    @retry_on_locked()
    def _note_and_commit():
        rec = db.session.get(Recording, recording_id)
        if rec is None or rec.status not in WINDOW_OPEN_STATUSES:
            # Aborted, failed or deleted while the launch was raising: its own event says
            # how it ended, and there is nothing to bring back.
            return MOVED_ON, False
        outcome = TRY_AGAIN if rec.stop_time > retry_at else WINDOW_ENDS
        detail = (f'The {what} hit an error inside ChannelBin after the recording was claimed '
                  f'({error}). Nothing is left capturing from that try. '
                  + (f'The capture is started again every {CLAIMED_LAUNCH_RETRY_SECONDS} '
                     f'seconds until it works or the stop time passes.'
                     if outcome == TRY_AGAIN else
                     'Its window ends before another try, so whatever was already captured '
                     'is finalized by its stop job.'))
        last = (RecordingEvent.query
                .filter_by(recording_id=recording_id, event_type=RECORDING_JOB_ERROR)
                .order_by(RecordingEvent.id.desc()).first())
        try:
            told = json.loads(last.extra_data or '{}') if last is not None else {}
        except ValueError:
            told = {}
        # One event per distinct error, not one a minute for as long as the cause lasts.
        # A segment started since then means that run of tries ended: the same error
        # later is a new failure and is said again.
        same = (isinstance(told, dict) and told.get('after_claim') is True
                and told.get('error') == error and outcome == TRY_AGAIN
                and RecordingEvent.query.filter(
                    RecordingEvent.recording_id == recording_id,
                    RecordingEvent.event_type == SEGMENT_STARTED,
                    RecordingEvent.id > last.id).first() is None)
        if not same:
            add_recording_event(recording_id, RECORDING_JOB_ERROR, detail=detail,
                                extra={'job': what, 'error': error, 'after_claim': True})
            db.session.commit()
        return outcome, same

    try:
        outcome, repeat = _note_and_commit()
    except Exception:
        log.warning('Recording %d: could not write the event for its %s error; trying the '
                    'capture again anyway', recording_id, what, exc_info=True)
        _step('roll the session back', db.session.rollback)
        # The row could not be read, so whether it is still open is unknown. One more try:
        # resume_recording() does nothing for a row that has ended.
        outcome, repeat = TRY_AGAIN, False
    if outcome == MOVED_ON:
        log.warning('Recording %d: its %s raised (%s), and the recording has ended or gone '
                    'since - nothing to bring back', recording_id, what, error)
        return error
    log.log(logging.WARNING if repeat else logging.ERROR,
            'Recording %d: its %s raised after the recording was claimed (%s); %s',
            recording_id, what, error,
            f'trying the capture again in {CLAIMED_LAUNCH_RETRY_SECONDS}s'
            if outcome == TRY_AGAIN else 'its window ends before another try',
            exc_info=None if repeat else exc, extra={'recording_id': recording_id})
    if outcome == TRY_AGAIN:
        from .scheduler import reschedule_recording_resume
        _step('arm the next try', lambda: reschedule_recording_resume(recording_id, retry_at))
    return error


def _abandon_unclaimed_start(recording_id: int, state: RecordingState, account_id):
    """Unwind a start (or resume) that lost its status claim: drop the live state this
    caller registered and, when nothing else is running the recording, give the connection
    slot back.

    The slot release is conditional on purpose. connection_limits.try_acquire is idempotent
    on (holder_kind, holder_id), so two callers starting ONE recording share a single slot
    entry - a loser releasing unconditionally would strip the WINNER's slot while the
    winner's ffmpeg is still connected, and the account would then oversubscribe. So the
    states are told apart rather than lumped: IN_PROGRESS means another caller owns both the
    capture and the slot and this one touches neither; anything else - ABORTED by a cancel
    that raced this start, FAILED, or a row deleted underneath it - means no other teardown
    will ever run and the slot is this caller's to release. When the winner records on
    another account than this caller acquired on, the seat is put back there
    (_settle_shared_seat).
    """
    _release_live_state(recording_id, state)
    status, _ = _start_row_now(recording_id)
    log.warning('Recording %d: the start claim was lost (row is %s) - abandoning this '
                'start without launching', recording_id, status or 'gone')
    if account_id is not None:
        _settle_shared_seat(recording_id, account_id, scheduled_counts=False)


def _start_row_now(recording_id: int) -> tuple:
    """(status, account id) of the recording as the database has it now, (None, None) when
    the row is gone. For a start deciding whose a seat is: two starts of one recording share
    one ('recording', id) seat, so what the other has written since is the whole question."""
    r = db.session.get(Recording, recording_id, populate_existing=True)
    if r is None:
        return None, None
    return r.status, (r.channel.account_id if (r.channel_id and r.channel) else None)


def _settle_shared_seat(recording_id: int, took_account_id: int, scheduled_counts: bool):
    """This start took (or re-took) the recording's seat on `took_account_id` and is now
    stopping because the recording is not its own: another start moved or claimed it, or a
    cancel or an edit landed. Leave the one seat where the recording is, and give it back
    only when nothing will record.

    Every start of one recording holds the same ('recording', id) seat, so a plain release
    here strips the seat the winner captures on (dev/docs/BUGS.md 2026-11-26). And an acquire
    on another account than the winner's carries the seat there (connection_limits.try_acquire
    moves a holder, it never seats one twice), so it is put back on the row's account.

    `scheduled_counts` says whether a row still SCHEDULED has an owner: yes for a start that
    lost to another start which has not claimed yet, no for one that lost the claim itself.
    A row an edit repointed keeps the seat until its start or a cancel, which both find it.
    PAUSED and RETRYING hold no seat, so only IN_PROGRESS counts as recording."""
    from . import connection_limits as connlim
    status, row_account_id = _start_row_now(recording_id)
    owned = status == REC_STATUS_IN_PROGRESS or (scheduled_counts
                                                 and status == REC_STATUS_SCHEDULED)
    if not owned or row_account_id is None:
        connlim.release(took_account_id, 'recording', recording_id)
        return
    if row_account_id == took_account_id:
        return
    if not connlim.try_acquire(row_account_id, 'recording', recording_id):
        # Never left counted on an account the recording is not on: that would keep a
        # free connection from everything else for as long as it records.
        connlim.release(took_account_id, 'recording', recording_id)
        log.warning('Recording %d: another start has it on account %d while this one held '
                    'its seat on account %d, and account %d has no seat free to put it back '
                    'on - it is recording with no seat counted', recording_id, row_account_id,
                    took_account_id, row_account_id, extra={'recording_id': recording_id})


def _yield_start_seat(recording_id: int, account_id: int) -> bool:
    """Give this start's seat to a recording ahead of it in the queue. True when the seat
    was given up and the start should wait; False when the start must simply stop because
    the recording is no longer this caller's to hold.

    The seat is shared with any other start of the same recording, which may claim the row
    at any moment (dev/changelog/987). So the row is read before the release and again after
    it: a start that claimed in between gets the seat straight back, and the claimer asserts
    its seat once more after its claim (_hold_seat_after_claim), which covers a claim that
    lands after the second read."""
    from . import connection_limits as connlim
    status, _ = _start_row_now(recording_id)
    if status != REC_STATUS_SCHEDULED:
        log.info('Recording %d: not waiting behind an earlier recording - the row is %s now, '
                 'so this start stops', recording_id, status or 'gone',
                 extra={'recording_id': recording_id})
        _settle_shared_seat(recording_id, account_id, scheduled_counts=False)
        return False
    connlim.release(account_id, 'recording', recording_id)
    status, row_account_id = _start_row_now(recording_id)
    if status == REC_STATUS_IN_PROGRESS:
        if row_account_id is None or not connlim.try_acquire(row_account_id, 'recording',
                                                             recording_id):
            log.warning('Recording %d: another start claimed it while this one was giving '
                        'its seat to an earlier recording, and the seat could not be taken '
                        'back - it is recording with no seat counted', recording_id,
                        extra={'recording_id': recording_id})
        return False
    return status == REC_STATUS_SCHEDULED


def _hold_seat_after_claim(recording_id: int, account_id: int):
    """Assert the claimed recording's seat once more. A no-op when it is held, as it is
    unless another start of the same recording gave the shared seat away between this
    start's acquire and its claim (_yield_start_seat). Never preempts and never stops the
    capture: a seat that cannot be retaken is said in the log."""
    from . import connection_limits as connlim
    try:
        held = connlim.try_acquire(account_id, 'recording', recording_id)
    except Exception:
        # Broad on purpose: the row is claimed and nothing is capturing yet, so a raise
        # from here would leave it IN_PROGRESS with nothing armed to bring it back.
        log.warning('Recording %d: could not confirm its connection seat after the claim',
                    recording_id, exc_info=True, extra={'recording_id': recording_id})
        db.session.rollback()
        return
    if not held:
        log.warning('Recording %d: its seat on account %d was given away by another start '
                    'before the claim and the account is full now - recording with no seat '
                    'counted', recording_id, account_id, extra={'recording_id': recording_id})


def _segment_file_is_growing(path: str, wait_seconds: float = 2.0) -> bool:
    """Read-only liveness probe: True if `path` grew between two size samples taken
    wait_seconds apart. Pure stat() reads - never opens or touches the file - so it
    cannot interfere with whatever process might be writing it (CLAUDE.md: a diagnostic
    must never be able to harm the capture it is diagnosing). False (not growing) for a
    missing path or a file that can't be stat'd, which keeps this a no-op for the
    ordinary post-crash case where nothing is writing any more."""
    if not path:
        return False
    try:
        before = os.path.getsize(path)
    except OSError:
        return False
    time.sleep(wait_seconds)
    try:
        after = os.path.getsize(path)
    except OSError:
        return False
    return after > before


def _find_open_segment(recording_id: int):
    """The highest-numbered segment row still left open (ended_at IS NULL), or None.

    An open row means the process that owned the capture never got to close it - either
    it is still running right now, or it died without a graceful shutdown. Only the
    caller's own liveness probe can tell those apart (_segment_file_is_growing)."""
    return RecordingSegment.query.filter_by(
        recording_id=recording_id, ended_at=None
    ).order_by(RecordingSegment.segment_number.desc()).first()


def _capture_stopped_at(seg) -> datetime:
    """Best evidence for when this segment's capture actually stopped.

    The file's mtime is ffmpeg's own last write; utcnow() is only when *we* noticed. The
    two agree when the app was restarted promptly, and they can be an hour apart when the
    host itself went down and nothing came back up until well after the recording's stop
    time (dev/docs/BUGS.md 2026-08-17). Writing "when we noticed" into ended_at inflates
    the segment's rendered duration by exactly the length of the outage, which is the
    "number the user cannot explain" case Product Principle 1 exists to prevent.

    Clamped to [started_at, now]: an mtime outside that window is describing something
    other than this capture (a restored file, a clock that moved), so fall back to now."""
    now = datetime.utcnow()
    if not seg.file_path:
        return now
    try:
        mtime = datetime.utcfromtimestamp(os.path.getmtime(seg.file_path))
    except OSError:
        return now
    if seg.started_at and mtime < seg.started_at:
        return now
    return min(mtime, now)


def _refuse_open_segment_still_growing(recording_id: int, open_seg, action: str):
    """Shared refusal for "another live process is still writing this segment".

    Two independent create_app() calls against the same DB (e.g. an ad-hoc diagnostic
    script run against production - dev/docs/BUGS.md 2026-08-14) each start with an empty
    in-process _active dict, so nothing in memory can tell that another process owns this
    recording. The file's own growth is the only signal visible across processes.

    `action` names what was refused ('resume', 'concatenate'). The condition and the
    remedy are identical either way: touching these rows or these files while another
    process is mid-capture corrupts what it is doing, so nothing is changed here."""
    log.error(
        'Recording %d: segment %d is still growing on disk - refusing to %s (another '
        'process is almost certainly already recording it). No state was changed.',
        recording_id, open_seg.segment_number, action,
        extra={'recording_id': recording_id, 'already_alerted': True})
    from .alerts import create_alert
    create_alert(
        'RECORDING_RESUME_REFUSED',
        title=f'Resume refused - recording #{recording_id} looks already active',
        body=(f'Startup recovery wanted to {action} recording #{recording_id}, but its '
              f'open segment ({open_seg.segment_number}) is still growing on disk, so '
              'another process is almost certainly already recording it. Refused to '
              'close the segment or launch a second capture; no state was changed. '
              'This usually means two app instances are running against the same '
              'database.'),
        source=f'recording:{recording_id}:resume-refused',
        recording_id=recording_id,
    )

    seg_num = open_seg.segment_number

    @retry_on_locked()
    def _log_resume_refused_and_commit():
        add_recording_event(
            recording_id, RECORDING_RESUME_REFUSED,
            detail=f'Segment {seg_num} is still growing on disk - '
                   f'refused to {action} (likely a second live process)',
            segment_number=seg_num)
        db.session.commit()

    _log_resume_refused_and_commit()


def _close_open_segment(recording_id: int, seg_id: int, seg_num: int, detail: str) -> datetime:
    """Finalize a segment row the crash left open, and return its ended_at.

    Caller must already have proven the file is not still growing."""
    @retry_on_locked()
    def _close_open_segment_and_commit():
        seg = db.session.get(RecordingSegment, seg_id)
        seg.ended_at = _capture_stopped_at(seg)
        seg.exit_reason = 'SERVICE_RESTART'
        if seg.file_path and os.path.exists(seg.file_path):
            seg.bytes_recorded = os.path.getsize(seg.file_path)
        add_recording_event(recording_id, SEGMENT_ENDED, detail=detail,
                            segment_number=seg_num)
        db.session.commit()
        return seg.ended_at

    return _close_open_segment_and_commit()


def _abandon_raced_segment(recording_id: int, seg_id: int, seg_num: int, seg_path: str):
    """Release a segment row created after its recording was already torn down.

    Only _launch_segment's torn-down branches reach this: the row was committed a moment
    after a concurrent abort/stop had already closed every open segment, or while one was
    closing them, so no other path knows it exists. Left alone it keeps ended_at NULL forever
    and the detail page's `(seg.ended_at or now)` fallback renders an ever-growing duration
    for a segment that never captured anything, next to a partial .ts the abort's own delete
    pass had already walked past.

    A row the teardown did reach - closed by its _close_active_segment because the commit
    landed before that pass - is left as the teardown wrote it, file included: the join that
    follows a stop takes every closed segment with bytes, and deleting one from under it
    would be a second teardown disagreeing with the first.

    The caller has already killed ffmpeg, so the file is not still being written when it goes.
    """
    @retry_on_locked()
    def _close_raced_segment_and_commit():
        seg = db.session.get(RecordingSegment, seg_id)
        if seg is None or seg.ended_at is not None:
            return False
        seg.ended_at = datetime.utcnow()
        seg.exit_reason = 'TEARDOWN_RACE'
        add_recording_event(
            recording_id, SEGMENT_ENDED,
            detail=(f'Segment {seg_num} was discarded - the recording was torn down while this '
                    f'segment was launching, so it captured nothing and its file was deleted'),
            segment_number=seg_num)
        db.session.commit()
        return True

    if not _close_raced_segment_and_commit():
        return

    try:
        os.unlink(seg_path)
    except FileNotFoundError:
        pass  # ffmpeg may never have created it - nothing to release
    except OSError as exc:
        log.warning('Recording %d seg %d: could not delete the raced segment file %s: %s',
                    recording_id, seg_num, seg_path, exc)


# Outcome of close_open_segment_after_unclean_stop(). `outcome` is one of the three
# states below and is never inferred from the other fields being None.
OpenSegmentClose = namedtuple('OpenSegmentClose', 'outcome segment_number stopped_at')
OPEN_SEG_NOTHING_OPEN = 'nothing_open'   # no row left open; nothing to do
OPEN_SEG_CLOSED = 'closed'               # row finalized; stopped_at is when capture ended
OPEN_SEG_REFUSED = 'refused'             # file still growing; nothing was changed


def close_open_segment_after_unclean_stop(recording_id: int) -> OpenSegmentClose:
    """Close a segment row left open because the app died mid-capture, without resuming.

    The recovery half of resume_recording() for callers that are NOT going to record any
    more (app/scheduler.py's past-stop-time branch, which goes straight to concatenation).
    Same liveness probe, same exit_reason, same SEGMENT_ENDED event - a segment left open
    by an unclean stop must not stay open just because the recording's window has already
    closed (dev/docs/BUGS.md 2026-08-17).

    Requires an app context. A `refused` outcome means another process owns this
    recording and the caller must not finalize it either."""
    open_seg = _find_open_segment(recording_id)
    if open_seg is None:
        return OpenSegmentClose(OPEN_SEG_NOTHING_OPEN, None, None)

    seg_id, seg_num = open_seg.id, open_seg.segment_number
    if _segment_file_is_growing(open_seg.file_path):
        _refuse_open_segment_still_growing(recording_id, open_seg, 'concatenate')
        return OpenSegmentClose(OPEN_SEG_REFUSED, seg_num, None)

    stopped_at = _close_open_segment(
        recording_id, seg_id, seg_num,
        detail=f'Segment {seg_num} closed at service restart (capture had already stopped)')
    return OpenSegmentClose(OPEN_SEG_CLOSED, seg_num, stopped_at)


def close_segments_left_open_on_ended_recordings() -> list:
    """Close every segment row left open on a recording whose capture is over, at startup.

    Every terminal path closes its segment, in a commit after the one that ends the
    recording; this is the net for a process that died between the two, or a path that
    someday forgets: nothing else would ever close it, the detail page would count it up as
    still capturing, and the usage ledger would be held behind it for an hour. The file is not
    read - a finished recording's storage may be asleep, and its segments are usually gone
    after the join - so when capture stopped is unknown: the row is closed at its own start,
    credits no capture time, and its event and the WARNING say so (dev/changelog/1374).
    Returns the (recording id, segment number) pairs it closed. Requires an app context."""
    @retry_on_locked()
    def _close_and_commit():
        rows = (RecordingSegment.query
                .join(Recording, Recording.id == RecordingSegment.recording_id)
                .filter(RecordingSegment.ended_at.is_(None),
                        Recording.status.in_(REC_ENDED_STATUSES))
                .order_by(RecordingSegment.id).all())
        for seg in rows:
            seg.ended_at = seg.started_at
            seg.exit_reason = 'LEFT_OPEN'
            add_recording_event(
                seg.recording_id, SEGMENT_ENDED, segment_number=seg.segment_number,
                detail=(f'Segment {seg.segment_number} was still marked as capturing after the '
                        f'recording had ended, so it was closed at service restart. When it '
                        f'really stopped is unknown, so it shows no duration and adds no '
                        f'recorded time'))
        closed = [(seg.recording_id, seg.segment_number) for seg in rows]
        if rows:
            db.session.commit()
        return closed

    closed = _close_and_commit()
    for recording_id, seg_num in closed:
        log.warning('Recording %d: segment %d was left open after the recording ended - '
                    'closed at startup with no duration', recording_id, seg_num,
                    extra={'recording_id': recording_id})
    return closed


def resume_recording(app, recording_id: int):
    """Resume an IN_PROGRESS, PAUSED, or RETRYING recording. Returns None, or the error as
    text when the resume raised with the live state held and was unwound and armed again
    (_recover_claimed_launch), so a caller a person is waiting on can say so."""
    with app.app_context():
        rec = db.session.get(Recording, recording_id)
        if rec is None:
            return
        # Before anything is acquired. The resume_<id> job that reaches here is re-armed
        # by _defer_resume_for_slot and survives a restart, so it can fire on a row the
        # stop job has since joined or failed; a resume that took a seat and registered
        # live state first, and only then found _launch_segment refusing the status, held
        # both for the life of the process (dev/changelog/1242).
        if rec.status not in WINDOW_OPEN_STATUSES:
            log.warning('resume_recording: recording %d is %s - nothing to resume',
                        recording_id, rec.status)
            return

        # Look for a segment left "open" (no ended_at) BEFORE touching status or launching
        # anything, and probe it read-only before assuming this is a genuine post-crash
        # resume - see _refuse_open_segment_still_growing() for why growth is the only
        # signal available here.
        open_seg = _find_open_segment(recording_id)
        if open_seg and _segment_file_is_growing(open_seg.file_path):
            _refuse_open_segment_still_growing(recording_id, open_seg, 'resume')
            return

        # The slot is taken BEFORE any status write, not after it as this did until
        # dev/changelog/854. A refusal now has nothing to unwind: the recording stays
        # PAUSED / RETRYING / IN_PROGRESS-awaiting-resume exactly as it was, and the
        # re-armed resume job re-enters here. Acquiring after the flip would leave a
        # recording marked IN_PROGRESS with no slot and no ffmpeg.
        account_id = rec.channel.account_id if (rec.channel_id and rec.channel) else None
        if account_id is not None:
            if not _try_acquire_slot_with_preemption(app, recording_id, account_id,
                                                     channel_id=rec.channel_id):
                # A retry, an unpause or a crash recovery may come back on whichever
                # account's copy of the stream is usable now (DESIGN-provider-streams.md 7.2).
                from . import recording_copies
                move = _move_to_stream_copy(app, recording_id, account_id,
                                            statuses=WINDOW_OPEN_STATUSES,
                                            kept_off=recording_copies.kept_off_for(rec),
                                            last_resort=True)
                if move.lost:
                    return
                if move.account_id is None:
                    _defer_resume_for_slot(app, recording_id, account_id, move_note=move.note)
                    return
                account_id = move.account_id
                rec = db.session.get(Recording, recording_id, populate_existing=True)

        # Same ownership pairing as start_recording: the live state is registered BEFORE any
        # status write, so an abort - which commits ABORTED before its own teardown - either
        # loses the claim below or finds this state and stops it (dev/changelog/987). The
        # segment number is filled in further down, once the recording's own segment rows
        # have been read; nothing reads it before _launch_segment sets it for real.
        #
        # Nothing is released on this refusal: the caller holding the live state holds the
        # slot too, under the same idempotent (recording, id) key this one just re-acquired.
        state = RecordingState()
        if not _claim_live_state(recording_id, state):
            log.warning('resume_recording: recording %d already has live state - another '
                        'caller owns this capture, so this resume does nothing', recording_id)
            return
        _adopt_copy_memory(recording_id, state)

        # Live state and the seat are held from here, so a raise below is unwound and the
        # resume armed again rather than left to hold both with nothing capturing
        # (_recover_claimed_launch, dev/changelog/1601).
        try:
            _resume_claimed_capture(app, recording_id, rec, state, account_id, open_seg)
        except Exception as exc:
            return _recover_claimed_launch(app, recording_id, state, account_id, exc, 'resume')
        return None


def _resume_claimed_capture(app, recording_id: int, rec, state: RecordingState, account_id,
                            open_seg):
    """The rest of resume_recording() once it holds the live state: claim the status where
    one is owed, close the segment a crash left open, launch the next one."""
    if rec.status == REC_STATUS_PAUSED:
        @retry_on_locked()
        def _claim_resumed_and_commit():
            from .database import RECORDING_RESUMED
            if not _claim_status_row(recording_id, (REC_STATUS_PAUSED,),
                                     REC_STATUS_IN_PROGRESS):
                db.session.rollback()
                return False
            add_recording_event(recording_id, RECORDING_RESUMED, detail='Recording manually resumed from pause')
            db.session.commit()
            return True

        if not _claim_resumed_and_commit():
            _abandon_unclaimed_start(recording_id, state, account_id)
            return
    elif rec.status == REC_STATUS_RETRYING:
        @retry_on_locked()
        def _claim_retry_resumed_and_commit():
            from .database import RECORDING_RESUMED
            from .watchdog import close_retry_wait
            r = db.session.get(Recording, recording_id)
            close_retry_wait(r, datetime.utcnow())
            if not _claim_status_row(recording_id, (REC_STATUS_RETRYING,),
                                     REC_STATUS_IN_PROGRESS):
                db.session.rollback()
                return False
            # A wait ends one burst of failures and the next starts its own count. Carried
            # over, the count gave up on prod recording 88 at its tenth failure with seven of
            # its retries unused and two hours of its window left (dev/changelog/1793). The
            # peak keeps the worst burst.
            r.consecutive_failures = 0
            add_recording_event(recording_id, RECORDING_RESUMED,
                                detail=f'Retry attempt {r.dead_stream_retry_count} - reconnecting')
            db.session.commit()
            return True

        if not _claim_retry_resumed_and_commit():
            _abandon_unclaimed_start(recording_id, state, account_id)
            return

    end_capture_wait(recording_id)

    # Next segment number comes from this recording's OWN segment rows. Deriving it
    # from a directory listing of `{safe_name}_seg_*` instead - as this did until
    # dev/changelog/643 - counted a same-named sibling recording's segment files into
    # this recording's numbering, because Recording.name is not unique and nothing at
    # create time makes it so.
    highest = db.session.query(db.func.max(RecordingSegment.segment_number)).filter(
        RecordingSegment.recording_id == recording_id).scalar()
    next_seg = (highest or 0) + 1

    # Close out the segment found open above, if any (left that way by the crash).
    if open_seg:
        _close_open_segment(
            recording_id, open_seg.id, open_seg.segment_number,
            detail=f'Segment {open_seg.segment_number} closed at service restart')

    state.current_segment_num = next_seg
    _launch_segment(app, recording_id, seg_num=next_seg)


def fire_dead_stream_retry(app, recording_id: int):
    """Target of the retry_<id> APScheduler job (app/scheduler.py::schedule_dead_stream_retry) -
    fires after a dead-stream backoff wait. No-ops if the recording moved on in the meantime
    (aborted/deleted, or somehow already resumed by another path) - status is re-checked fresh
    rather than assumed from when the job was scheduled, since a wait can be up to an hour.

    Does not relaunch if the recording's own scheduled window ended during the wait - the retry
    budget having attempts left does not mean there is still anything left to record. That case
    goes through stop_recording(), the same place the stop job lands, so what was captured
    before the stream died is joined rather than failed. Otherwise reuses resume_recording(), the same "bring a non-running recording back to
    IN_PROGRESS" path already used for a PAUSED resume and for crash recovery.
    """
    with app.app_context():
        rec = db.session.get(Recording, recording_id)
        if rec is None or rec.status != REC_STATUS_RETRYING:
            return
        if rec.stop_time <= datetime.utcnow():
            stop_recording(app, recording_id)
            return
        resume_recording(app, recording_id)


def _reresolve_channel_url(recording_id: int, cfg: dict) -> None:
    """Repoint a channel-backed recording's frozen url at its channel's current stream_url.

    Providers rewrite their stream domain and/or the creds embedded in every stream URL with
    no notice. Sync repairs the Channel row in place (identity is matched on stream_id, not
    URL), but Recording.url is snapshotted at creation, so without this a SCHEDULED recording
    made before the drift records from the dead old URL and stall-loops to FAILED.

    Called from _launch_segment because that is the ONLY consumer of rec.url - which makes
    this one call site cover record start, service-restart resume, and every watchdog segment
    relaunch (so a sync landing mid-recording rescues a stalling one). A group-backed
    recording is covered too: rec.channel is its serving member, and what selection and
    failover write into rec.url is exactly normalize_url(member.stream_url, member.account),
    so re-reading it here changes nothing unless the member's Channel row moved under the
    run - a host roll, a sync that found the provider's URLs drifted - which is the case
    that used to reconnect every relaunch to the dead host until the member was burned
    (dev/changelog/1243). Manual URL-only recordings (channel_id None) have no channel to
    resolve against and are left alone.
    """
    rec = db.session.get(Recording, recording_id)
    if rec is None or rec.channel_id is None:
        return
    channel = rec.channel
    if channel is None or not channel.stream_url:
        return

    from .accounts import normalize_url
    fresh = normalize_url(channel.stream_url, channel.account, cfg)
    if fresh == rec.url:
        return

    stale = rec.url

    @retry_on_locked()
    def _apply_resolved_url_and_commit():
        r = db.session.get(Recording, recording_id)
        r.url = fresh
        add_recording_event(recording_id, RECORDING_URL_RERESOLVED,
            detail=(f'Stream URL for channel "{channel.name}" changed since it was last '
                    f'written to this recording; recording from the channel\'s current URL '
                    f'({mask_creds(stale)} -> {mask_creds(fresh)})'),
            extra={'channel_id': channel.id,
                   'old_url': mask_creds(stale),
                   'new_url': mask_creds(fresh)})
        db.session.commit()

    _apply_resolved_url_and_commit()
    log.info('Recording %d: re-resolved stale stream URL %s -> %s',
             recording_id, mask_creds(stale), mask_creds(fresh))


#: Filename shape of a capture's stderr spool. Spelled once, here, because two different
#: reapers match it and a pattern that drifts between them either misses live spools or
#: deletes files in a directory the user also keeps their own things in.
STDERR_SPOOL_PREFIX = '.cap-stderr-'


def _stderr_spool_glob(log_dir: str, recording_id=None) -> str:
    """Glob matching this recording's stderr spools, or every recording's when given None."""
    who = f'{recording_id}-' if recording_id is not None else ''
    return os.path.join(log_dir, f'{STDERR_SPOOL_PREFIX}{who}*.log')


def sweep_stale_stderr_spools(app):
    """Delete every capture stderr spool left behind by a process that is gone.

    Called from init_scheduler(), and ONLY from there: it deletes by directory listing, so
    it cannot tell a dead process's leftover from a live process's open spool, and the
    pidfile claim just above its call site is what establishes that no other process owns
    any of them. It lived in create_app() until dev/changelog/967, where "no capture can be
    running yet" was true for the serving process and false for every other caller - a
    second app build against the real config (an ad-hoc read-only check while the service
    is up) deleted a live recording's spool with no error anywhere, and cost that segment
    its capture-ended diagnostics for good.

    Without it they accumulate forever for any recording that never resumes: kill_all_active
    runs in a signal handler and deliberately does no cleanup.

    Never raises. Losing the sweep costs disk, not a recording.
    """
    log_dir = app.config.get('CAPTURE_LOG_DIR')
    if not log_dir:
        return
    for stale in glob.glob(_stderr_spool_glob(log_dir)):
        try:
            os.unlink(stale)
        except OSError:
            pass  # best-effort; a stale spool is inert, and per-attempt tokens make it unreadable as a live one


def _open_segment_stderr_spool(app, recording_id: int, seg_num: int):
    """Open the file this segment's ffmpeg stderr is spooled to; (path, handle) or (None, None).

    The directory comes from app.config, resolved once in create_app() where config_overrides
    are honored - never from a runtime load_config(), which reads the real config.yaml and
    would spool a test's capture stderr into the production directory (BUGS.md 2026-07-18).

    The filename carries a per-attempt token and stale files for this recording are reaped
    first, both copied from postprocessor.py's conversion spool: on a fixed filename a
    shutdown that skips the unlink leaves a file the NEXT attempt reads as its own
    (BUGS.md 2026-07-23). The reap is what covers kill_all_active, which deliberately does no
    cleanup because it runs in a signal handler.

    Never raises. Returning (None, None) costs the diagnostic, not the recording.
    """
    log_dir = app.config.get('CAPTURE_LOG_DIR')
    if not log_dir:
        return None, None
    try:
        # Listed per id, not as a bare f'{recording_id}*' glob - that would let id 6 reap
        # id 64's live spool.
        for stale in glob.glob(_stderr_spool_glob(log_dir, recording_id)):
            try:
                os.unlink(stale)
            except OSError:
                pass  # best-effort reap; the token below is what actually guarantees safety
        path = os.path.join(
            log_dir,
            f'{STDERR_SPOOL_PREFIX}{recording_id}-{seg_num}-{uuid.uuid4().hex[:8]}.log')
        return path, open(path, 'wb')
    except OSError as exc:
        log.warning('Recording %d seg %d: could not open stderr spool in %s: %s - '
                    'capture continues without diagnostics', recording_id, seg_num, log_dir, exc)
        return None, None


def _discard_stderr_spool(path, fh):
    """Close and delete a spool whose contents will never be read. Never raises."""
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass  # nothing further to do; the unlink below is what matters
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass  # best-effort; the glob reap in _open_segment_stderr_spool collects strays


def collect_segment_diagnostics(recording_id: int):
    """(ffmpeg_exit_code, stderr_tail, reconnects, spool_missing, jumps) for the segment that
    just ended; releases its spool.

    Call AFTER terminating the process. poll() is read rather than wait()ed, so a child that
    is somehow still alive yields None - honest, since we genuinely do not know how it ended.
    A negative code is the signal that killed it (-15 = our own SIGTERM), a positive one is
    ffmpeg's own error status; that distinction is the whole point, because it separates
    "we gave up on it" from "it died on us".

    `reconnects` is (count, complete) for the times ffmpeg dropped the connection and opened
    a new one WITHOUT the segment ending - the repair that ffmpeg.read_timeout_seconds exists
    to make possible (dev/changelog/958). It is counted over the whole spool rather than the
    tail because a capture's last 20 stderr lines are almost always 20 progress lines, so a
    segment that reconnected eight times would otherwise be indistinguishable from a clean
    one - which is the opposite of what an in-process repair should cost the user in
    visibility.

    `jumps` is what those reconnects did to the file, a `proc_utils.ReconnectJumps` read from
    the same spool, or None when there was no reconnect: the seconds the provider sent again
    after each one, which the file holds twice, and any hole ffmpeg's repair left
    (dev/changelog/1237).

    `spool_missing` says the spool this segment was writing to had been deleted by the time
    we came to read it - not that ffmpeg said nothing. The distinction is load-bearing: an
    empty tail reads identically either way, which is how recording 18's segment 1 came to
    have no capture-ended event at all and no trace of why (dev/changelog/967). It is
    deliberately NOT set when no spool was ever opened - that path already logs its own
    warning from _open_segment_stderr_spool and would otherwise raise one event per segment
    for as long as capture_log_dir stays unwritable.

    Idempotent: the spool is forgotten here, so a second call returns ('' for the tail).
    The tail is credential-masked - ffmpeg echoes its input URL on error and those URLs
    carry the provider username and password in the path.

    Never raises. A diagnostic that can break a teardown path is worse than no diagnostic
    (CLAUDE.md Product Principle 2).
    """
    state = get_state(recording_id)
    if state is None:
        return None, '', (0, True), False, None
    exit_code = state.process.poll() if state.process is not None else None
    path, fh = state.stderr_path, state.stderr_fh
    state.stderr_path, state.stderr_fh = None, None
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass  # the tail read below still tries; a partial spool is better than none
    tail, reconnects, spool_missing, jumps = '', (0, True), False, None
    if path and not os.path.exists(path):
        # Tested before the read rather than inferred from an empty tail, because
        # read_stderr_tail returns '' for both. Nothing in this process deletes a spool
        # between opening it and here, so this is always another process reaching into
        # capture_log_dir.
        spool_missing = True
        log.warning('Recording %d: stderr spool %s was gone before the segment ended - '
                    'another process deleted it, and this segment has no record of what '
                    'ffmpeg said', recording_id, path)
    elif path:
        tail = mask_creds_in_text(read_stderr_tail(path))
        # Before the unlink, and before the relaunch: the process is already dead, so this
        # cannot touch the capture it is describing, and count_stderr_matches is bounded so
        # it cannot delay the restart.
        reconnects = count_stderr_matches(path)
        # Read whether or not it reconnected: a closed gap or a clock reset is logged with
        # no reconnect behind it (dev/changelog/1415).
        jumps = read_reconnect_jumps(path)
        if not any(jumps[:2] + jumps[3:]):
            jumps = None
        try:
            os.unlink(path)
        except OSError:
            pass  # best-effort; the glob reap in _open_segment_stderr_spool collects strays
    if path:
        # Only a collect that had a spool: a give-up runs a second one over a segment the
        # stall handling already closed, and that one must not blank what departure_stderr()
        # reads the failure's scope from.
        state.last_stderr_tail = tail
    return exit_code, tail, reconnects, spool_missing, jumps


def departure_stderr(state) -> str:
    """ffmpeg's stderr for the read a recording is giving up on, for
    stream_outcome.departure_scope(): the spool of the segment still open, read without
    consuming it (a restart that produced no data is left before its segment is closed), else
    what the last collect returned for the segment that just closed. '' when there is neither,
    which reads as a failure nobody can yet place. Never raises."""
    if state is None:
        return ''
    path = getattr(state, 'stderr_path', None)
    if path:
        return read_stderr_tail(path)
    return getattr(state, 'last_stderr_tail', '') or ''


def record_segment_diagnostics(recording_id: int, seg, exit_code, tail, reconnects=(0, True),
                               spool_missing=False, jumps=None, placeholder=False):
    """Write exit_code onto seg and, when there is something to say, add a DIAGNOSTICS event.

    Inserts only - the CALLER commits. This joins the caller's existing retry_on_locked unit
    rather than opening a second one: two commits inside one decorated closure can duplicate
    rows when the first succeeds and the second retries (CLAUDE.md § Agent Behavior).

    The exit code goes in the column and in the event's detail string, NEVER in extra_data -
    a stat with a column does not also live there (CLAUDE.md § Measurements). extra_data
    carries only the stderr tail, which has no column because nothing sorts on a blob. The
    reconnect count goes in the segment's own column too (the Stats card and the list row
    sum it) and in the detail string where a human reads it. What the reconnects did to the file (`jumps`, a
    `proc_utils.ReconnectJumps`) rides the detail string too, and extra_data carries the
    per-reconnect seconds, which have no column either (dev/changelog/1237): a file that
    plays 86 s for a 60 s window, 142% of its expected frames, is a number nobody can
    explain unless the event says the provider's buffer was captured again after each drop.

    Stays quiet when the exit is uninformative: a negative code is a signal we sent, which
    seg.exit_reason already names, so with no stderr to show there is nothing an event would
    add that the segment row does not already say. A segment that reconnected in-process is
    NOT uninformative, however it ended - that is the whole reason the count is collected.

    A LOST spool (spool_missing) is never uninformative either, whatever the exit code: the
    absence of an event is what made recording 18's segment 1 unexplainable, because nothing
    on any surface distinguished "ffmpeg had nothing to say" from "its output was destroyed"
    (dev/changelog/967). Saying so is Product Principle 1 applied to the diagnostic itself.
    """
    reconnect_count, reconnects_complete = reconnects
    if seg is not None:
        seg.ffmpeg_exit_code = exit_code
        # Written before the quiet-exit return below: a segment that reconnected zero
        # times is a measured 0, not an unknown, and the columns are what the Stats card
        # and the list row read (dev/changelog/1306).
        seg.reconnect_count = reconnect_count
        seg.reconnects_truncated = not reconnects_complete
    if (not tail and not reconnect_count and not spool_missing and jumps is None
            and not (exit_code is not None and exit_code > 0)):
        return
    seg_num = seg.segment_number if seg is not None else None
    if exit_code is None:
        code_str = 'ffmpeg exit code unknown'
    elif exit_code < 0:
        code_str = f'ffmpeg killed by signal {-exit_code}'
    elif (exit_code == 255 and seg is not None and seg.exit_reason
          and seg.exit_reason != 'PROCESS_EXITED'):
        # ffmpeg 7.1's code for the SIGTERM ChannelBin stops it with, so beside a stop of
        # ChannelBin's own it is not a failure - the Segments table reads it the same way
        # (dev/changelog/1287, 1293).
        code_str = 'ffmpeg stopped when ChannelBin told it to (exit code 255)'
    else:
        code_str = f'ffmpeg exited {exit_code}'
    detail = f'Segment {seg_num} capture ended: {code_str}' if seg_num is not None \
        else f'Capture ended: {code_str}'
    if reconnect_count:
        # "at least" only when the scan was truncated, so the ordinary case reads as the
        # fact it is rather than hedging about a bound nobody hit.
        howmany = f'at least {reconnect_count}' if not reconnects_complete else f'{reconnect_count}'
        times = 'time' if reconnect_count == 1 and reconnects_complete else 'times'
        if placeholder:
            # ffmpeg reads a finite clip's end at open, for its duration, and again when the
            # clip runs out; both log a reconnect at the clip's last byte that finds nothing.
            # None of them is a drop, and "the stream dropped" beside the discard said there
            # was a live stream to drop (dev/docs/BUGS.md 2026-10-21 10:45 PM).
            word = 'reconnect' if times == 'time' else 'reconnects'
            detail += (f'; ffmpeg logged {howmany} {word} '
                       f'at the end of the placeholder clip, which found nothing more - '
                       f'the clip is a file with an end, not a live stream that dropped')
        else:
            detail += (f'; the stream dropped and ffmpeg reconnected {howmany} {times} during '
                       f'the segment, without restarting the capture')
    extra = {'kind': 'capture_stderr'}
    if reconnect_count and jumps is not None and jumps.replays:
        # The provider answers each new connection from its buffer, so the content comes
        # back from before the drop and ffmpeg closes the backward jump: the file holds
        # those seconds twice on one continuous timeline, which is where a file longer than
        # its window comes from. A jump closed once per stream leaves a hole as long again
        # in the timeline, with the content on both sides of it intact (dev/changelog/1237).
        detail += (f'; each reconnect was answered from the provider\'s buffer again, so the '
                   f'file holds the seconds before each drop twice: '
                   f'{seconds_list(jumps.replays, limit=SECONDS_LIST_SHOWN)}, '
                   f'{sum(jumps.replays):.1f} s in all')
        if jumps.repeats >= REPEAT_CLOSURES_STUCK:
            # The replay figures above are then the streams' distance as much as any replay,
            # and a hole sentence would promise a repair that cannot match one stream's jump.
            detail += (f'; ffmpeg then corrected the video and audio against each other '
                       f'{jumps.repeats:,} times without settling, which means the picture and '
                       f'sound were about {jumps.repeat_seconds:.0f} s apart in this segment by '
                       f'its end')
            extra['timestamp_repeat_closures'] = jumps.repeats
            extra['streams_apart_seconds'] = jumps.repeat_seconds
        elif jumps.holes:
            n = len(jumps.holes)
            detail += (f'; at {n} of them ffmpeg closed the timestamp jump once per stream, '
                       f'which leaves a hole of about '
                       f'{seconds_list(jumps.holes, limit=SECONDS_LIST_SHOWN)} in the '
                       f'file\'s timeline, which the join tries to close')
        extra['reconnect_replay_seconds'] = list(jumps.replays)
        extra['reconnect_hole_seconds'] = list(jumps.holes)
    if jumps is not None and jumps.closed_gaps:
        # A forward jump past what the capture keeps as a gap (TIMELINE_GAP_KEEP_SECONDS):
        # the stretch is not in the file, and its timeline runs on as if it never was.
        n = len(jumps.closed_gaps)
        detail += (f'; ffmpeg closed up {counted(n, "forward timestamp jump")} of '
                   f'{seconds_list(jumps.closed_gaps[:5])}'
                   f'{" and more" if n > 5 else ""} - content the provider never sent, or '
                   f'its clock moving ahead - so the file\'s timeline runs on as if that '
                   f'stretch were not there')
        extra['closed_gap_seconds'] = list(jumps.closed_gaps)
    if jumps is not None and jumps.resets:
        n = len(jumps.resets)
        detail += (f'; ffmpeg closed {counted(n, "backward timestamp jump")} of '
                   f'{seconds_list(jumps.resets[:5])}{" and more" if n > 5 else ""} with no '
                   f'reconnect behind it - the provider\'s clock went back - so the file\'s '
                   f'timeline runs on from where it was')
        extra['reset_seconds'] = list(jumps.resets)
        if jumps.reset_holes:
            # The same once-per-stream closure as a reconnect's hole, and closed by the
            # same repair at the join, which reads the holes in file order (dev/changelog/1604).
            if jumps.repeats < REPEAT_CLOSURES_STUCK:
                n = len(jumps.reset_holes)
                detail += (f'; at {n} of them ffmpeg closed the jump once per stream, which '
                           f'leaves a hole of about '
                           f'{seconds_list(jumps.reset_holes, limit=SECONDS_LIST_SHOWN)} in '
                           f'the file\'s timeline, which the join tries to close')
            extra['reset_hole_seconds'] = list(jumps.reset_holes)
            extra['timeline_hole_seconds'] = list(jumps.timeline_holes)
    if spool_missing:
        detail += ('; ffmpeg\'s output was not captured for this segment - another process '
                   'deleted the file it was being written to, so there is no record of what '
                   'it reported')
    if tail:
        extra['stderr_tail'] = tail
    add_recording_event(recording_id, DIAGNOSTICS, detail=detail, segment_number=seg_num,
                        extra=extra)


def _has_recorded_bytes(recording_id) -> bool:
    """Whether a segment of this recording already holds content the file will keep (a
    discarded placeholder is not the channel's picture). Requires an app context."""
    if recording_id is None:
        return False
    return db.session.query(
        RecordingSegment.query.filter(RecordingSegment.recording_id == recording_id,
                                      RecordingSegment.bytes_recorded > 0,
                                      RecordingSegment.excluded_reason.is_(None))
        .exists()).scalar()


def _hls_variant_for(state, url: str, cfg: dict, recording_id=None):
    """The HlsVariant a segment of `url` should map, or None for a stream with no choice to
    make. A URL with a provider login in it never gets the playlist read (pick_hls_variant).

    The first answer stands for the run, a failed read's first-quality-listed included once
    a segment recorded with it: a later read that worked would map the best quality and
    change the picture size mid-recording (dev/docs/BUGS.md 2026-11-16). While nothing has
    been recorded there is no format to keep, so a failed read is asked again."""
    if not is_hls_url(url):
        return None
    from .accounts import parse_stream_url_parts
    if parse_stream_url_parts(url) is not None:
        return None
    known = state.hls_variants.get(url) if state is not None else None
    if known is not None and (known.offered or _has_recorded_bytes(recording_id)):
        return known
    variant = pick_hls_variant(cfg, url)
    if state is not None and variant is not None:
        state.hls_variants[url] = variant
    return variant


def _launch_segment(app, recording_id: int, seg_num: int) -> str:
    """Spawn a new ffmpeg process for segment seg_num and start the watchdog.

    Returns LAUNCH_SPAWNED, LAUNCH_FAILED, LAUNCH_ABANDONED or LAUNCH_REFUSED - see those
    constants for what each obliges the caller to do. Most callers relaunch and immediately
    hand control back to a loop, so they can ignore it; the watchdog's restart branch
    cannot, because it goes on to judge the launch it just asked for.
    """
    with app.app_context():
        cfg = load_config()
        _reresolve_channel_url(recording_id, cfg)
        rec = db.session.get(Recording, recording_id)
        # IN_PROGRESS is the only status under which a capture may exist, so it is re-read
        # here rather than inherited from whatever the caller saw. A cancel that lands after
        # a start has claimed the row but before this point used to spawn ffmpeg anyway,
        # leaving a watchdog supervising an ABORTED recording with no stop job and no
        # teardown that would ever run (dev/changelog/987). The retry thread in
        # _schedule_launch_retry has always re-read it for the same reason.
        if rec is None or rec.status != REC_STATUS_IN_PROGRESS:
            log.warning('Recording %d: refusing to launch segment %d - the recording is %s, '
                        'not IN_PROGRESS', recording_id, seg_num,
                        rec.status if rec is not None else 'gone')
            return LAUNCH_REFUSED
        dvr_dir = cfg['recording']['dvr_output_dir']
        safe_name = _safe_name(rec.name)
        # The recording id is in the filename because Recording.name is not unique: two
        # same-named recordings capturing at once would otherwise be handed the identical
        # segment path and run two ffmpegs writing the same file (dev/changelog/643). It is
        # safe to expose here in a way it is not for the final output - segments are
        # internal, and a successful concat deletes them.
        seg_path = os.path.join(dvr_dir, f'{safe_name}_{recording_id}_seg_{seg_num:03d}.ts')

        # -re is mandatory when segment_duration_seconds bounds this segment (-t is a
        # content-time limit, dev/changelog/437); otherwise it is the channel's setting, the
        # Settings default - see resolve_capture_pacing.
        segment_duration = cfg['recording']['segment_duration_seconds']
        channel = rec.channel if rec.channel_id else None
        pace, pace_source = resolve_capture_pacing(
            cfg, channel.pace_realtime if channel is not None else None, segment_duration)
        # The recording's seat may be on one of the account's listed logins: if the server
        # refused that login since the last segment, or the user turned it off, the seat
        # moves to another login with a free one, and either way this segment is launched
        # with the seated login's credentials rendered into the URL (app/account_links.py).
        # Recording.url keeps the channel's URL; the substitution lives on the command
        # only. An account with no login list pays nothing here: the holder is in its own
        # pool and the URL passes through untouched.
        launch_url = rec.url
        host_login_id = None
        # Who carries this segment (DESIGN-provider-lineups.md 6.1), written on its row
        # below from what the render already read. Left empty for a recording with no
        # channel: nothing says whose stream a bare URL is.
        carrier = {}
        if channel is not None:
            from . import connection_limits as connlim
            from .account_links import render_held_login
            connlim.reseat_before_relaunch(channel.account_id, 'recording', recording_id)
            held = render_held_login(rec.url, channel.account_id, 'recording', recording_id)
            launch_url, host_login_id = held.url, held.host_login_id
            carrier = held.carrier.columns()
        # Said on the segment's start event when the launch went out on a login's own host,
        # so the recording's page answers "which host was this on" (§14.4).
        launched_on = None
        if host_login_id is not None:
            from .account_links import host_of
            if host_of(launch_url) != host_of(rec.url):
                from .database import Login
                lg = db.session.get(Login, host_login_id)
                launched_on = (host_of(launch_url), lg.name if lg is not None else str(host_login_id))
        # Whose host list this segment went out on, for the watchdog's roll (§14.6): kept
        # beside the segment it launched, never re-derived from the seat afterward.
        live = get_state(recording_id)
        if live is not None:
            live.host_login_id = host_login_id
        hls_variant = _hls_variant_for(get_state(recording_id), launch_url, cfg, recording_id)
        cmd = build_capture_cmd(cfg, launch_url, seg_path, segment_duration,
                                pace_realtime=pace, keep_video_track=True,
                                hls_program=hls_variant.program if hls_variant else 0)
        log.info('Recording %d seg %d: %s', recording_id, seg_num,
                 mask_creds_in_text(' '.join(cmd)))

        stderr_path, stderr_fh = _open_segment_stderr_spool(app, recording_id, seg_num)

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                # Never a pipe: an undrained 64KB pipe buffer deadlocked every recording in
                # this app at ~7.8 minutes (CLAUDE.md subprocess discipline). A plain file
                # needs no reader thread and cannot block the child. DEVNULL when the spool
                # could not be opened - capture always outranks its own diagnostics.
                stderr=(stderr_fh or subprocess.DEVNULL),
            )
        except Exception as exc:
            log.error('Recording "%s" (#%d): failed to launch ffmpeg: %s', rec.name, recording_id, exc,
                      extra={'recording_id': recording_id})
            # No child was spawned, so nothing will ever be written to the spool and no
            # terminal path below will run to clean it up - release it here.
            _discard_stderr_spool(stderr_path, stderr_fh)
            # Same thresholds the watchdog resolves for its own restarts, so a recording
            # profile's overrides apply to a failed spawn exactly as they do to a stall.
            from .watchdog import _resolve_watchdog_thresholds
            thresholds = _resolve_watchdog_thresholds(cfg, recording_id)
            restart_delay = thresholds.restart_delay
            max_failures = thresholds.max_failures
            if _handle_launch_failure(app, recording_id, seg_num, str(exc),
                                      max_failures, restart_delay):
                # A give-up here is terminal, so it owes the same releases every other
                # terminal path performs. Outside _handle_launch_failure's retried
                # closure, mirroring how _fail_recording releases after
                # _mark_recording_failed commits (dev/changelog/731).
                if rec.channel_id and rec.channel:
                    from . import connection_limits as connlim
                    connlim.release(rec.channel.account_id, 'recording', recording_id)
                from .health_score import apply_recording_health_observation
                apply_recording_health_observation(app, recording_id, 'failed')
                from .alerts import clear_recording_retrying_alert
                clear_recording_retrying_alert(recording_id)
            else:
                # Non-idempotent side effects, so they follow the commit rather than
                # sitting inside _handle_launch_failure's retried closure.
                ev.publish(recording_id, RESTART_ATTEMPTED, {
                    'delay': restart_delay,
                    'segment_number': seg_num,
                })
                _schedule_launch_retry(app, recording_id, seg_num, restart_delay)
            return LAUNCH_FAILED

        # Create segment row. Only this DB tail is wrapped in retry_on_locked - proc
        # is already spawned above, so retrying must never re-run Popen (that would
        # launch a second ffmpeg for the same segment).
        @retry_on_locked()
        def _record_segment_started_and_commit():
            seg = RecordingSegment(
                recording_id=recording_id,
                channel_id=rec.channel_id,
                segment_number=seg_num,
                file_path=seg_path,
                started_at=datetime.utcnow(),
                stall_count=0,
                **carrier,
            )
            db.session.add(seg)
            detail = f'Segment {seg_num} started, pid={proc.pid}'
            if pace:
                detail += (f', reading the stream at real-time speed '
                           f'({_PACING_NOTES[pace_source]})')
            if hls_variant and hls_variant.offered > 1:
                detail += (f', recording {hls_variant.label or "the best"} of the '
                           f'{hls_variant.offered} qualities its playlist offers')
            elif hls_variant and not hls_variant.offered:
                detail += (', recording the first quality its playlist lists, since the '
                           'playlist could not be read to choose one')
            if launched_on is not None:
                detail += f', on host {launched_on[0]}, login "{launched_on[1]}"\'s own'
            # The version that captured it, which a support bundle built after an upgrade
            # cannot tell from its own. Segment 1 only: every extra_data renders as a
            # disclosure in the event log, and one per reconnect is clutter
            # (dev/changelog/1193).
            add_recording_event(recording_id, SEGMENT_STARTED, detail=detail,
                                segment_number=seg_num,
                                extra={'app_version': __version__} if seg_num == 1 else None)
            db.session.commit()
            return seg.id

        try:
            seg_id = _record_segment_started_and_commit()
        except Exception:
            # ffmpeg is running and nothing can reach it: no segment row names its file and
            # the live state does not hold the process yet. It is this launch's to end
            # before the error leaves here (dev/docs/BUGS.md 2026-11-16).
            # A warning: the raise goes on to the caller, which reports it.
            log.warning('Recording %d seg %d: could not record that the segment started; '
                        'stopping the ffmpeg just launched (pid=%d)', recording_id, seg_num,
                        proc.pid)
            terminate_or_kill(proc, hard=True)
            _discard_stderr_spool(stderr_path, stderr_fh)
            try:
                os.unlink(seg_path)
            except OSError:
                pass  # ffmpeg had written nothing yet, or the folder is the problem
            raise

        state = get_state(recording_id)
        if state is None or state.stop_event.is_set():
            # A teardown ran concurrently. Either it has finished - it closed every open
            # segment and popped _active BEFORE the row above was committed - or it has
            # begun: stop_event is the first thing every teardown sets, and a launch that
            # passes this point after it would hand the teardown's kill a process it has
            # already looked at and leave this one reachable from nothing, holding a
            # connection whose seat is about to be released (dev/changelog/1242). Either
            # way nothing else will ever close this row or kill this child. Releasing them
            # here is the create path's own teardown obligation - the kill and the unlink
            # stay outside the retried closure, since neither is idempotent.
            terminate_or_kill(proc, hard=True)
            _discard_stderr_spool(stderr_path, stderr_fh)
            _abandon_raced_segment(recording_id, seg_id, seg_num, seg_path)
            return LAUNCH_ABANDONED

        state.process = proc
        if state.stop_event.is_set():
            # The teardown set the event between the check above and the assignment. Its
            # kill read state.process before this write, so it reaped the old child or
            # nothing; this one is ours to end, and the teardown's own close of the open
            # row is honored rather than repeated (_abandon_raced_segment).
            terminate_or_kill(proc, hard=True)
            _discard_stderr_spool(stderr_path, stderr_fh)
            _abandon_raced_segment(recording_id, seg_id, seg_num, seg_path)
            return LAUNCH_ABANDONED
        state.current_segment_num = seg_num
        state.current_segment_paced = pace
        # The previous segment's spool is closed and unlinked by whichever terminal path
        # ended it, which always runs before the next _launch_segment. Overwriting a
        # non-None value here would therefore leak a file - assert the invariant loudly
        # rather than silently dropping the handle.
        if state.stderr_fh is not None or state.stderr_path:
            log.warning('Recording %d seg %d: previous stderr spool was not released (%s) - '
                        'discarding it now', recording_id, seg_num, state.stderr_path)
            _discard_stderr_spool(state.stderr_path, state.stderr_fh)
        state.stderr_fh = stderr_fh
        state.stderr_path = stderr_path
        state.last_stderr_tail = ''

        ev.publish(recording_id, SEGMENT_STARTED, {
            'segment_number': seg_num,
            'file_path': seg_path,
            'pid': proc.pid,
        })

        # Start (or restart) watchdog
        if state.watchdog is None or not state.watchdog.is_alive():
            from .watchdog import WatchdogThread
            state.watchdog = WatchdogThread(recording_id, state, app)
            state.watchdog.daemon = True
            state.watchdog.start()

        return LAUNCH_SPAWNED


def _teardown_active_ffmpeg(app, recording_id: int, exit_reason: str, hard_kill: bool = False) -> bool:
    """Terminate ffmpeg (if running; hard_kill skips straight to SIGKILL), close the
    active segment, pop from _active, and release any held connection-limit slot.
    Does NOT touch Recording.status and does NOT start concatenation - callers do
    both afterward. Returns True if there was live state to tear down, False if
    _active had no entry."""
    state = get_state(recording_id)
    if state is None:
        return False
    state.stop_event.set()

    proc = state.process
    if proc and proc.poll() is None:
        log.info('Recording %d: stopping ffmpeg (pid=%d) reason=%s', recording_id, proc.pid, exit_reason)
        terminate_or_kill(proc, hard=hard_kill)

    # Finalise the active segment
    _close_active_segment(app, recording_id, exit_reason=exit_reason)

    with _lock:
        _active.pop(recording_id, None)

    rec = db.session.get(Recording, recording_id)
    if rec is not None and rec.channel_id and rec.channel:
        from . import connection_limits as connlim
        connlim.release(rec.channel.account_id, 'recording', recording_id)

    return True


def _handoff_stop_old_recording(app, old_recording_id: int, new_recording_id: int):
    """Case 2: gracefully stop an old same-channel recording so a new one can
    start immediately. Reuses the synchronous teardown from stop_recording();
    concatenation continues in the background exactly as a normal clean stop -
    old_rec.status flows through CONCATENATING -> COMPLETED, never FAILED/ABORTED.
    """
    _teardown_active_ffmpeg(app, old_recording_id, exit_reason='RECORDING_HANDOFF')

    @retry_on_locked()
    def _log_old_handoff_and_commit():
        add_recording_event(old_recording_id, RECORDING_HANDOFF,
                            detail=f'Handed off to new recording #{new_recording_id} on the same channel')
        db.session.commit()

    _log_old_handoff_and_commit()

    from .concatenator import do_concatenation
    threading.Thread(
        target=do_concatenation, args=(app, old_recording_id), daemon=True,
        kwargs={'reason': f'Handed off to recording #{new_recording_id}; beginning the join'},
    ).start()
    ev.publish(old_recording_id, RECORDING_HANDOFF, {'handed_off_to': new_recording_id})


def recording_format_pin_segment(recording_id: int):
    """The segment the recording's format pin is read from - the EARLIEST one that
    carries a capture-time probe and was not discarded - or None. The watchdog asks this
    to know which segment to re-read once it has run a while (dev/changelog/1308)."""
    return (RecordingSegment.query
            .filter(RecordingSegment.recording_id == recording_id,
                    RecordingSegment.probe_resolution.isnot(None),
                    RecordingSegment.probe_fps.isnot(None),
                    RecordingSegment.excluded_reason.is_(None))
            .order_by(RecordingSegment.segment_number.asc())
            .first())


def recording_format_pin(recording_id: int):
    """The format this recording is committed to for the rest of its run - the
    format_key of the EARLIEST segment that carries a capture-time probe
    (DESIGN-channel-groups-model.md 5.1, DECIDED 12). None when no segment has been
    probed yet, which reads as "not pinned": unknown is never treated as different.

    Derived, never stored. The segment rows are the record, so the pin costs no column
    and survives a service restart - a restart mid-recording that forgot the pin would
    silently drop the constraint on exactly the long recording that needs it most.

    Earliest *probed*, not literally segment 1: a segment that never carried enough data
    to probe also carries no data into the concatenated file, so what the output actually
    opens as is the first segment that did. A discarded segment is excluded for the same
    reason and it is not a fine point - a provider placeholder is 1080p30, so letting one
    set the pin locks a 59.94 fps recording to 30 fps and filters out every real member for
    the rest of the run (dev/changelog/957).

    That segment's SETTLED reading wins over its opening one when the watchdog has taken
    it (segment_pin_format_key): the opening probe sees the first two megabytes, and a
    provider in trouble can open on a minute of a lower format inside hours of its usual
    one (dev/changelog/1201), which would steer every failover to the lower format for
    the whole run (dev/changelog/1308). Requires an app context."""
    return segment_pin_format_key(recording_format_pin_segment(recording_id))


def _pin_eligible_members(members, pin, latest_by_channel):
    """Filter failover candidates down to the recording's format pin, returning
    (members, pin_override). Composes with format_eligible_members() rather than
    replacing it: the lock is the group's standing rule, the pin is this run's, and a
    recording can be constrained by the pin while its group manages no format at all.

    Same three rules as the lock filter, for the same reasons (channel_groups.py::
    format_eligible_members): no pin filters nothing, an untested candidate is never
    filtered out, and zero survivors is an override rather than a skip. That last one is
    measured rather than assumed - a mid-file format change concatenates and converts
    without error on this machine (dev/changelog/754), so refusing a failover over it
    would trade a complete recording for an incomplete one to avoid damage ffmpeg
    absorbs. Principle 2 wins; principle 1 is served by naming the change, which
    app/watchdog.py does off the next segment's own probe."""
    if pin is None:
        return list(members), False
    keep = []
    for ch in members:
        key = format_key(latest_by_channel.get(ch.id))
        if key is None or key == pin:
            keep.append(ch)
    if not keep and members:
        return list(members), True
    return keep, False


@dataclass
class GameMemberFilter:
    """game_members()' answer: `members` to choose from, `skipped` the ones left out because
    their own guide shows something else then, as [(channel, what it shows)], `carry` the ids of
    those whose guide shows the game, and `game` the game's name, or '' when the recording is of
    no game this can tell."""
    members: list
    skipped: list
    carry: frozenset = frozenset()
    game: str = ''
    no_picture: tuple = ()      # the names left out because their latest check found no picture

    def picture_note(self) -> str:
        """The clause for a member-selection event about those, '' when there is none."""
        return (f' - skipped {counted(len(self.no_picture), "channel")} whose latest health check found '
                f'no picture: ' + ', '.join(f'"{n}"' for n in self.no_picture[:3])
                + (f' and {len(self.no_picture) - 3} more' if len(self.no_picture) > 3 else '')
                if self.no_picture else '')

    def preferred(self, members) -> list:
        """`members` narrowed to those whose guide shows the game, when any is among them: a
        station with no guide may be showing the other game, so it is used only when no
        carrier can be (sports_match.members_for_game())."""
        carriers = [ch for ch in members if ch.id in self.carry]
        return carriers or list(members)


def game_members(rec, members) -> GameMemberFilter:
    """Narrow a group recording's candidate `members` to those that may carry the game its
    listing is of (sports_match.recording_game(), members_for_game()). A group of local stations
    shows each city's own game in a regional window, and a recording of one game must not be made
    from a station showing another (dev/changelog/1690). Anything not tied to one game - no source
    listing, no match there, a listing of two games - leaves `members` as they are. Applied where
    a member is chosen, before both format filters, like a member that already failed, so neither
    filter's zero-survivors override counts a member showing another game. A member that sends sound
    and no picture is left out the same way, unless no channel of its
    group for the game has one; one on a blocked account counts as having one, so the recording waits
    for that account and is not made of sound alone. Seven queries at most,
    none for a recording with no source listing."""
    from .program_titles import title_key
    from .sports_data import event_game_name
    from .sports_match import members_for_game, recording_game
    from .test_lookup import no_picture_ids
    event = recording_game(rec)
    if event is None or not members:
        return GameMemberFilter(list(members), [])
    found = members_for_game([ch.id for ch in members], event.id, rec.program_start_time,
                             title_key(rec.program_title))
    keep = [ch for ch in members if ch.id in found.keep]
    # Sound with no picture is not the game, while any of them has one (dev/docs/BUGS.md 2026-12-27).
    # Asked of every channel of the group that may carry it, the ones already left out for having
    # failed too: with those gone, a radio channel is what is left and still not the game.
    group = getattr(rec, 'group', None)
    ids = {ch.id for ch in keep}
    others = ({ch.id for ch in recording_members(group.memberships)} - {ch.id for ch in members}
              if group is not None else set())
    if others:
        ids |= members_for_game(others, event.id, rec.program_start_time, title_key(rec.program_title)).keep
    without = no_picture_ids(ids)
    return GameMemberFilter([ch for ch in keep if ch.id not in without],
                            [(ch, found.other[ch.id]) for ch in members if ch.id in found.other],
                            found.carry, event_game_name(event),
                            tuple(ch.name for ch in keep if ch.id in without))


def _skipped_game_note(skipped, game) -> str:
    """The clause a member-selection event adds for members left out by game_members(): how many,
    and the first few by name with what each shows instead."""
    if not skipped:
        return ''
    shown = ', '.join(f'"{ch.name}" ({what})' for ch, what in skipped[:3])
    more = f' and {len(skipped) - 3} more' if len(skipped) > 3 else ''
    return (f' - skipped {counted(len(skipped), "channel")} whose guide shows something other than '
            f'{game} at that time: {shown}{more}')


@dataclass
class GameChannels:
    """game_failover_channels()' answer: the game a recording is of (None when it is of no game
    played as it airs), its name, and the channels it may move to, in the order to try them.
    `group_ids` are the channels that stand for a channel group's showing, which a league's quality
    choice leaves to the group (app/game_quality.py); `group_passed` maps a channel its group's own
    format setting passes over to (group name, the group's format key). `why` is {channel id: why
    it is on the list and in its place}, a sentence for its row (_why_listed())."""
    event: object = None
    game: str = ''
    channels: list = field(default_factory=list)
    group_ids: frozenset = frozenset()
    group_passed: dict = field(default_factory=dict)
    why: dict = field(default_factory=dict)
    #: The ones like a channel a person marked for the game (app/channel_likeness.py).
    like: frozenset = frozenset()
    #: The ones that passed the recording's own check just before its start
    #: (event_channels.passed_before_start()), ahead of the others for this recording alone.
    ahead: frozenset = frozenset()


def game_failover_channels(rec, exclude_ids=frozenset(), now=None, cfg=None) -> GameChannels:
    """The channels a recording of a game may move to when its feed dies: the game's channels in
    the order Record, a rule and a sports channel's play take them (auto_rules.game_sources(),
    dev/changelog/1793), a group's showing standing for its members with Recording on whose guide
    may carry the game, those whose guide shows it first and then by health, as the group picks
    them. Channels act as a channel group for the game while it is on, with nothing stored.

    Only the game as it is played (sports_match.recording_live_game()) and only live listings:
    every channel here shows the same thing at the same moment, which is what makes it a copy.
    The game's other listings count, not only the one the recording was made from - prod
    recording 88 sat on the one channel of its listing while 95 others carried the race on a
    wider one. A listing must still be on and start no later than GAME_LISTING_LOOK_AHEAD past
    the recording's program start or now, whichever is later: one starting later shows
    something else first. `exclude_ids` are left out. A PPV, event or team channel that passed the
    recording's own check just before its start goes first. One search plus a few queries."""
    from .sports_match import recording_live_game
    event = recording_live_game(rec)
    if event is None:
        return GameChannels()
    return event_failover_channels(event, rec.program_start_time or rec.start_time, rec.stop_time,
                                   exclude_ids, now, cfg, ahead=event_channels.passed_before_start(rec))


def event_failover_channels(event, start=None, stop=None, exclude_ids=frozenset(), now=None,
                            cfg=None, ended=False, ahead=frozenset()) -> GameChannels:
    """game_failover_channels()' answer for a game, with or without a recording of it: `start` is
    when the recording's program starts (None: the game's channels as of now), `stop` when the
    recording stops (None: no end). The game's channel list and the check of a game nobody records
    read this, so a list, a check and a recording's failover walk one order (dev/changelog/1806).
    With no `start`, the game's own start stands in for it (the guide's, else TheSportsDB's), or
    the start of the listing game_sources() picks when that is later, so the pick is never cut.
    `ended` reads the listings as of a `now` in the past (game_sources()' `ended`). `ahead` are the
    streams (row_key()) that go before the rest: not before one near the start when their own listing is
    not, and one to try last, in another language or like a marked one keeps its place.

    A group's channels come in its own order: the ones its format setting keeps first, by whether
    their guide shows the game and then health, as the group picks them, then the ones it passes over
    (channel_groups.format_eligible_members(), dev/changelog/1807). Its format setting is applied
    where the group chooses, so a list that put a passed-over channel first named a start the group
    would never make, and the check before a game walked it (dev/docs/BUGS.md 2026-11-29 @ 12:05:58 AM)."""
    from .auto_rules import PICK_EVENT, PICK_LIVE, game_sources
    from .auto_rules_sports import near_start
    from .channel_avoids import tried_last
    from .channel_groups import format_eligible_members, member_eager_options
    from .channel_likeness import like_for
    from .database import ChannelGroup
    from .duplicate_streams import row_key
    from .seat_moves import PLACE_FAILED, PLACE_LANGUAGE, PLACE_LAST, PLACE_USUAL
    from .test_lookup import latest_tests_by_channel
    from .sports_data import event_game_name
    game = event_game_name(event)
    now = now or datetime.utcnow()
    found = game_sources(event.id, now, cfg, ended=ended)
    if found is None or found.pick.kind not in (PICK_LIVE, PICK_EVENT):
        return GameChannels(event, game)
    if start is None:
        # No recording: the game's start, the guide's when it lists the game, but never earlier
        # than the listing the pick takes. The guide's start can come from an earlier, wider block
        # of weak matches the pick passed over, and measured from it every listing of the game
        # started too late to count (dev/docs/BUGS.md 2026-11-30 @ 09:58:37 PM).
        lead = found.pick.showing if found.pick.kind == PICK_LIVE else found.pick.event
        start = max(filter(None, (event.guide_start or event.start_at, lead.start)))
    horizon = max(now, start or now) + GAME_LISTING_LOOK_AHEAD
    showings = [s for s in found.sources
                if s.start <= horizon and s.stop > now and (stop is None or s.start < stop)]
    group_ids = sorted({s.group_id for s in showings if s.group_id is not None})
    groups = ({g.id: g for g in ChannelGroup.query.options(*member_eager_options())
               .filter(ChannelGroup.id.in_(group_ids))} if group_ids else {})
    single_ids = sorted({s.channel_id for s in showings if s.group_id is None})
    singles = ({c.id: c for c in Channel.query.filter(Channel.id.in_(single_ids))}
               if single_ids else {})
    latest = (latest_tests_by_channel(sorted({m.channel_id for g in groups.values() for m in g.memberships
                                             if m.channel is not None}))
              if groups else {})
    out, seen, from_group, group_passed, shown_by = [], set(exclude_ids), set(), {}, {}
    for s in showings:
        if s.group_id is None:
            picks = [singles.get(s.channel_id)]
        elif s.group_id in groups:
            group = groups[s.group_id]
            carry = s.carriers or frozenset()
            # A channel already left out (one that failed this run) is dropped before the lock
            # judges zero survivors, as the group's own failover drops it.
            ranked = sorted((ch for ch in recording_members(group.memberships)
                             if (s.members is None or ch.id in s.members) and ch.id not in exclude_ids),
                            key=lambda ch: (ch.id not in carry, -effective_score(ch)))
            sel = format_eligible_members(group, ranked, latest)
            for ch in sel.filtered:
                group_passed.setdefault(ch.id, (group.name, sel.reference))
            picks = list(sel.members) + list(sel.filtered)
            from_group.update(ch.id for ch in picks)
        else:
            continue
        for ch in picks:
            if ch is not None and ch.id not in seen:
                seen.add(ch.id)
                out.append(ch)
                shown_by[ch.id] = s
    like = like_for(event.id, [ch.id for ch in out], cfg)
    # A channel to try last, or in another language, that a merged channel brings goes after the
    # game's other channels too, over the listings near its start, as game_sources() places a single one.
    near = [ch for ch in out if near_start(event, shown_by[ch.id].start)]
    far, other, live = [], frozenset(), bool(near) and found.pick.kind == PICK_LIVE
    if live:
        far = [ch for ch in out if not near_start(event, shown_by[ch.id].start)]
    else:
        near = out
    if live or ahead:
        other = audio_language.other_ids([ch.id for ch in near], cfg=cfg)

    def place(ch):
        return max(shown_by[ch.id].place, PLACE_LAST if tried_last(ch) or ch.id in like
                   else PLACE_LANGUAGE if ch.id in other else PLACE_USUAL)
    if live:
        near = sorted(near, key=place)
    # One the recording's own last check found working goes first, whatever an earlier check found.
    first = frozenset(ch.id for ch in near if row_key(ch) in ahead and place(ch) in (PLACE_USUAL, PLACE_FAILED))
    out = sorted(near, key=lambda ch: ch.id not in first) + far
    why = _why_listed(out, shown_by, found.pick, groups, group_passed, like, first)
    return GameChannels(event, game, out, frozenset(from_group), group_passed, why, like, first)


def _why_listed(channels, shown_by, pick, groups, group_passed, like=frozenset(), ahead=frozenset()) -> dict:
    """{channel id: why it is on a game's list and in its place} (dev/changelog/2187): the route
    that brought it in (its own guide's listing, the one Record picks or another, its name, or a
    channel group and whether its own guide lists the game or only says nothing against it), then
    what placed it (the league's recording quality, its group's format setting, or a health score
    tied with the channel after it in the same health check tier, app/seat_moves.py). Read from
    the order event_failover_channels() built, never a ranking of its own. One query."""
    from .auto_rules import PICK_EVENT
    from .channel_groups import effective_score, format_label
    from .channel_avoids import tried_last
    from .seat_moves import (PLACE_FAILED, TIER_FAILED, TIER_LANGUAGE, TIER_NO_PICTURE, TIER_PASSED, TIER_UNTESTED,
                             health_tiers)
    from .test_lookup import latest_tests_by_channel
    both = {TIER_PASSED: 'the latest health check of each passed', TIER_UNTESTED: 'neither has a health check that counts yet',
            TIER_LANGUAGE: 'the latest health check of each passed',
            TIER_FAILED: 'the latest health check of each failed',
            TIER_NO_PICTURE: 'the latest health check of each found no picture'}
    latest = latest_tests_by_channel([ch.id for ch in channels], counted_only=True) if channels else {}
    tiers = health_tiers(ch.id for ch in channels)
    a_picture = any(t != TIER_NO_PICTURE for t in tiers.values())
    program = getattr(pick, 'program', None)
    picked = {id(s) for s in program.showings} if program is not None else set()
    passed = getattr(program, 'passed', frozenset())
    out = {}
    for i, ch in enumerate(channels):
        s = shown_by[ch.id]
        if s.group_id is not None:
            group = groups.get(s.group_id)
            name = group.name if group is not None else 'a merged channel'
            if s.carriers is not None and ch.id in s.carriers:
                words = f'In the merged channel "{name}", and its own guide lists it.'
            else:
                words = (f'In the merged channel "{name}", which lists it on another of its channels. Its own guide '
                         'shows nothing else at that time, so it may be carrying it too.')
            if ch.id in group_passed:
                words += (f" The merged channel's format setting ({format_label(group_passed[ch.id][1])}) passes it over, "
                          "so it comes after the merged channel's other channels.")
        elif pick.kind == PICK_EVENT:
            words = 'Its name mentions it, and your guide has no listing of it.'
        else:
            words = ('Its own guide lists it, on the listing Record picks.' if id(s) in picked
                     else 'Its own guide lists it, on another listing of it.')
            if ch.id in passed:
                words += (f" It measured another format than {program.quality}, the league's recording quality, "
                          'so it comes after the channels in that format.')
            if s.place == PLACE_FAILED and ch.id not in ahead:
                words += ' Its latest health check failed, so it comes after the channels that did not fail theirs.'
            nxt = channels[i + 1] if i + 1 < len(channels) else None
            if (nxt is not None and shown_by[nxt.id].group_id is None and id(shown_by[nxt.id]) in picked
                    and id(s) in picked and tried_last(ch) == tried_last(nxt) and (ch.id in passed) == (nxt.id in passed)
                    and tiers.get(ch.id) == tiers.get(nxt.id)
                    and round(effective_score(ch)) == round(effective_score(nxt))):
                same = 'has the same health score' if ch.health_score is not None and nxt.health_score is not None else 'ranks the same'
                words += (f' It {same} ({round(effective_score(ch))}) as the channel after it, '
                          f'and {both[tiers[ch.id]]}, so the one your guide listed first goes first.')
        if ch.id in ahead:
            words += ' It passed the health check just before this recording\'s start, so it goes first.'
        if tiers[ch.id] == TIER_LANGUAGE:
            t = latest.get(ch.id) or latest_tests_by_channel([ch.id])[ch.id]
            heard = audio_language.canonical(t.audio_language)
            words += (f' Its latest health check measured {audio_language.name_of(heard)} audio, not '
                      f'{audio_language.name_of(audio_language.wanted())}, the language chosen in Settings, so it comes after the working '
                      'channels that did not.')
        if tiers[ch.id] == TIER_NO_PICTURE:
            words += (' Its latest health check found no picture, only sound, so it is not used while another '
                      'channel has one.' if a_picture else ' Its latest health check found no picture, only sound.')
        if ch.id in like and not tried_last(ch):
            words += ' It is like a channel you marked for this game, so it comes after the others.'
        if tried_last(ch):
            words += (' You set it to be tried last, so it comes after the others.'
                      if any(not tried_last(c) for c in channels[:i]) else ' You set it to be tried last.')
        out[ch.id] = words
    return out


#: How far past a recording's program start, or now when that is later, a listing of its game may
#: start and still be one to move to (game_failover_channels()). Two guides can list one game a
#: few minutes apart, the same allowance a group member's guide gets (sports_match.MEMBER_LOOK_AHEAD).
GAME_LISTING_LOOK_AHEAD = timedelta(minutes=15)


def _members_near(channel, members) -> tuple:
    """(avoid, same_login): the members that share a backend with `channel`. `avoid` is the
    id sets a feed-death failover keeps away from, widest first: everything on its account's
    provider or one of its logins, then only what is on one of its logins (its own account
    among them), an empty or repeated set left out. `same_login` is that second set whether
    or not it is in `avoid`, for saying which of the two a member shares. Two queries.

    One provider is one backend, so what killed a feed there may have killed its copies; one
    login is one seat pool as well (DESIGN-account-providers.md 9-10)."""
    from .account_links import login_siblings
    from .database import Account
    if channel is None or channel.account_id is None:
        return (), frozenset()
    own = channel.account_id
    logins = {own} | set(login_siblings([own]).get(own, {}))
    provider_of = dict(db.session.query(Account.id, Account.provider_id).filter(
        Account.id.in_({ch.account_id for ch in members} | {own})))
    provider = provider_of.get(own)
    same_login = frozenset(ch.id for ch in members if ch.account_id in logins)
    same_provider = same_login | frozenset(
        ch.id for ch in members
        if provider is not None and provider_of.get(ch.account_id) == provider)
    out = []
    for ids in (same_provider, same_login):
        if ids and (not out or ids != out[-1]):
            out.append(ids)
    return tuple(out), same_login


def _pick_by_tiers(members, latest_by_channel, stay_put, busy, busy_account, demoted,
                   streak_threshold, near=(), viewer_account=frozenset(), streams=None):
    """The failover's preference tiers, best-first; the first that yields a member wins.
    The inner ones are the long-standing busy cascade - prefer a member whose account has
    a slot nobody is using, then one whose slot a picture-in-picture channel's small picture
    holds, then one whose slot an IPTV player on the output feed is watching through
    (`viewer_account` and its `watched` part, which the move cuts off - dev/changelog/1642,
    dev/docs/DESIGN-pip-channels.md 8.2), then any free member,
    then knowingly take the best busy one rather than abort (busy-member skip rule; no
    handoff fires mid-recording, so both recordings share the feed's provider connection). The
    tiers that spare a player never yield a member on a failing streak, in another language than
    the wanted one, or set to be tried last.

    A demote pass wraps a second round outside them: every tier is tried against the
    not-yet-demoted members first, and only then re-tried with the demoted ones allowed
    back in. That second round is what keeps a small group cycling instead of running dry
    - a three-member group goes A -> B -> C -> A - and it ranks by health score, which each
    demotion has just made more honest about this run.

    `near` (_members_near) is the innermost preference and only a feed death passes it:
    inside each busy tier, a member off the dead feed's provider is tried first, then one off
    its login, then anyone. A free connection still comes first, since a member that cannot
    take the seat is no move at all, and health score ranks inside each step. A member on a
    failing streak is never preferred for where it sits: distance from a dead backend does
    not outrank a feed the health checks say is down (dev/changelog/1603).

    `streams` (channel_groups.stream_candidates()) is passed through to the ranking, which
    places the copies a group brought in beside their member."""
    best = None
    for preferred in ([demoted, frozenset()] if demoted else [frozenset()]):
        base = set(stay_put) | set(preferred)
        watched = _watched(viewer_account)
        tiers = [(base | busy | busy_account | viewer_account, bool(viewer_account)),
                 (base | busy | busy_account | watched, bool(watched)),
                 (base | busy | busy_account, False), (base | busy, False), (base, False)]
        seen = []
        for tier, spares_viewer in tiers:
            # A tier that spares an IPTV player never prefers a feed on a failing streak, as
            # the backend preference never does: the recording always wins.
            if tier in seen:
                continue
            seen.append(tier)
            for avoid in (*near, frozenset()):
                best = pick_best_member(members, latest_by_channel, exclude_ids=tier | avoid,
                                        streak_threshold=streak_threshold, streams=streams)
                if (best is not None and (avoid or spares_viewer)
                        and gives_way(best, members, streak_threshold, latest_by_channel,
                                      base | busy | busy_account)):
                    best = None
                if best is not None:
                    break
            if best is not None:
                break
        if best is not None:
            break
    return best


def _select_group_move(rec, state, recording_id: int, pool, lend, latest_by_channel, cfg,
                       streak_threshold, blocked_all, old_channel, demote: bool = False,
                       block_move: bool = False, kept_off=frozenset()):
    """The best of `pool` for a running group recording to move to, with everything the
    move's event says about the choice. `lend` are members on a blocked account, which
    still bring their copies on other accounts. One selection for the move and for the
    block preview, so the dialog cannot name a row the move would not take. `kept_off`
    are rows no copy is brought from (recording_copies.kept_off_for())."""
    from types import SimpleNamespace
    from .channel_groups import stream_candidates
    # Never onto a member showing another game: that would splice it into the file
    # (dev/changelog/1690). Unlike record start, no override - the recording keeps what it
    # has and ends as every other one with no member left does.
    by_game = game_members(rec, pool)
    if by_game.skipped or by_game.no_picture:
        log.info('Recording %d: failover to another channel of the merged channel%s%s', recording_id,
                 _skipped_game_note(by_game.skipped, by_game.game), by_game.picture_note())
    pool = by_game.preferred(by_game.members)
    if lend:
        # A blocked member's copy stands where the member did, so the member is held to
        # the same line: when any member's guide shows the game, only one whose guide does
        # lends its copies. A station with no guide may be showing the other game.
        lend_game = game_members(rec, lend)
        carry = by_game.carry | lend_game.carry
        lend = [ch for ch in lend_game.members if not carry or ch.id in carry]
    feed_died = not (demote or block_move)
    skip_accounts = set(state.copy_left_accounts)
    if feed_died and old_channel is not None:
        skip_accounts.add(old_channel.account_id)
    # Each member brings its copies on other accounts, before both format filters, which
    # then judge them like any candidate.
    found = stream_candidates(
        rec.group, pool, latest_by_channel, cfg, streak_threshold, lend=lend,
        blocked=blocked_all, skip_accounts=skip_accounts, dead_keys=state.dead_stream_keys,
        exclude_ids=frozenset(state.failed_member_ids) | frozenset(kept_off),
        ahead=event_channels.passed_before_start(rec))
    # Same filter as record start, so a failover cannot land on a format the group would
    # have refused to start on. When the lock leaves nothing, it hands back the unfiltered
    # list rather than an empty one - a live capture is never abandoned to a format rule
    # (15.2, principle 2).
    sel = format_eligible_members(rec.group, found.channels, latest_by_channel)
    # Then this run's own constraint: a recording does not change format mid-run
    # (DECIDED 12). Independent of the lock - it holds even when the group manages no
    # format - and applied after it, so the lock's survivors are what the pin ranks over
    # rather than the other way round.
    pin = recording_format_pin(recording_id)
    pool, pin_override = _pin_eligible_members(sel.members, pin, latest_by_channel)
    busy = _busy_channel_ids(recording_id)
    # Prefer a member whose account can actually take the swap. The cross-account branch
    # of the move refuses rather than exceeding the target's limit (dev/changelog/854), so
    # without this the ranking sends the failover straight into that refusal while an idle
    # account sits a row lower (dev/changelog/855). Applied after both format filters, so
    # it cannot pre-empt their own zero-survivors overrides.
    busy_account, viewer_account = _busy_account_channel_ids(pool, recording_id)
    demoted = state.demoted_member_ids if demote else frozenset()
    # Excluded from every tier on the demote path: moving to the member we are already on
    # is not a move. Nothing needs this off the demote path, where the current member is in
    # failed_member_ids and the pool already dropped it.
    #
    # Excluded HERE and not before the format filters, which is the deliberate difference
    # from the burn path: a stalling member is still a survivor of the lock and of the pin,
    # so leaving it in is what stops it from being the sole survivor that a zero-survivors
    # override would otherwise fire on. Staying put is the right answer to "only the member
    # you are on matches the locked format" - the override exists to keep a dying recording
    # alive, and this one is not dying.
    stay_put = ({rec.channel_id} if ((demote or block_move) and rec.channel_id is not None)
                else frozenset())
    if block_move and old_channel is not None:
        # A partial block leaves the account some slots, so its other members survive the
        # blocked-account drop - but moving to one of them keeps the very connection the
        # block asked back.
        stay_put = set(stay_put) | {ch.id for ch in pool
                                    if ch.account_id == old_channel.account_id}
    # Only a feed that died says anything about its backend. A stall move and a block move
    # leave a working feed, so they rank as they always have.
    near, near_login = (((), frozenset()) if not feed_died
                        else _members_near(old_channel, pool))
    best = _pick_by_tiers(pool, latest_by_channel, stay_put, busy, busy_account, demoted,
                          streak_threshold, near=near, viewer_account=viewer_account,
                          streams=found)
    # The member health score alone would have picked, when the dead feed's backend moved
    # the choice off it, and what it shares with that feed.
    passed_near, passed_shares = None, ''
    if near and best is not None:
        plain = _pick_by_tiers(pool, latest_by_channel, stay_put, busy, busy_account, demoted,
                               streak_threshold, viewer_account=viewer_account, streams=found)
        if plain is not None and plain.id != best.id:
            passed_near = plain
            passed_shares = ('its account' if plain.account_id == old_channel.account_id
                             else 'its login' if plain.id in near_login else 'its provider')
    return SimpleNamespace(
        best=best, selection=sel, pin=pin, pin_override=pin_override, members=pool, busy=busy,
        busy_account=busy_account, viewer_account=viewer_account, demoted=demoted,
        stay_put=stay_put, passed_near=passed_near, passed_shares=passed_shares, streams=found)


def _choose_group_move(rec, state, recording_id: int, cfg, old_channel, demote: bool = False,
                       block_move: bool = False, pending=None):
    """Where a running group recording would move to right now: _select_group_move()'s
    answer over the members it may still use, plus `skipped_blocked`, `dead_rows`,
    `took_dead_stream` and the test map `latest`. `pending` ({account_id: slots}) is a block
    being considered and not yet saved, for the preview. Requires an app context.

    Members whose feed already died this run are dropped BEFORE either format filter, not
    merely excluded from the ranking afterwards. Both filters treat "zero survivors" as the
    override that keeps the recording alive (15.2), and a survivor that has already failed
    is not one - counting it suppresses the override and aborts a recording that had a
    working member left (dev/docs/BUGS.md 2026-08-19, dev/changelog/754). Members on a
    blocked account go the same way.

    So do the rows of a stream this recording found down (state.dead_stream_keys, which
    outlives a retry-ladder pass where failed_member_ids does not): they are no candidate
    while another member is left. When nothing else is, one of them is tried rather than
    nothing, as the members cycled before streams were known - but never a row of the
    stream the recording is on now, which would be walking a dead stream across its
    accounts. The row the recording is on stays in the list on a stall or a block move, so
    it remains the lock's survivor and the answer is to stay put.

    Rows a "this copy only" answer keeps off the recording's game
    (recording_copies.kept_off_for()) go the same way as a dead stream's: no candidate
    while another is left, still lending their stream's rows on other accounts, and one of
    them tried rather than nothing (`kept_off_rows`, `took_kept_off`)."""
    from . import recording_copies
    from .account_blocks import blocked_account_ids, split_blocked
    from .duplicate_streams import row_key
    from .test_lookup import latest_tests_by_channel
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    blocked_all = blocked_account_ids(None, pending=pending)
    members = [ch for ch in recording_members(rec.group.memberships)
               if ch.id not in state.failed_member_ids]
    dead_rows = [ch for ch in members
                 if row_key(ch) in state.dead_stream_keys and ch.id != rec.channel_id]
    if dead_rows:
        dead_ids = {ch.id for ch in dead_rows}
        members = [ch for ch in members if ch.id not in dead_ids]
    members, skipped_blocked = split_blocked(members, blocked_all)
    kept_off = recording_copies.kept_off_for(rec)
    kept_rows = [ch for ch in members if ch.id in kept_off and ch.id != rec.channel_id]
    if kept_rows:
        kept_ids = {ch.id for ch in kept_rows}
        members = [ch for ch in members if ch.id not in kept_ids]
    # And the ones like a channel marked for the game, ahead of those (app/channel_likeness.py).
    like = recording_copies.like_marked_for(rec, members + skipped_blocked, cfg)
    like_rows = [ch for ch in members if ch.id in like and ch.id != rec.channel_id]
    if like_rows:
        like_ids = {ch.id for ch in like_rows}
        members = [ch for ch in members if ch.id not in like_ids]
    lend = [ch for ch in skipped_blocked if ch.id not in like] + kept_rows
    latest = latest_tests_by_channel(
        [ch.id for ch in members + skipped_blocked + dead_rows + kept_rows + like_rows])
    chosen = _select_group_move(rec, state, recording_id, members, lend,
                                latest, cfg, streak_threshold, blocked_all, old_channel, demote,
                                block_move, kept_off=kept_off | like)
    # Before a stream found dead: these are only thought to have the same trouble.
    took_like = False
    if chosen.best is None and like:
        here = [ch for ch in members if ch.id == rec.channel_id]
        retry = _select_group_move(rec, state, recording_id, here + like_rows, skipped_blocked, latest, cfg,
                                   streak_threshold, blocked_all, old_channel, demote,
                                   block_move, kept_off=kept_off)
        if retry.best is not None:
            chosen, took_like = retry, True
    took_dead_stream = False
    if chosen.best is None and dead_rows:
        on_now = row_key(old_channel) if old_channel is not None else None
        again = [ch for ch in split_blocked(dead_rows, blocked_all)[0] if row_key(ch) != on_now]
        if again:
            here = [ch for ch in members if ch.id == rec.channel_id]
            retry = _select_group_move(rec, state, recording_id, here + again, [], latest, cfg,
                                       streak_threshold, blocked_all, old_channel, demote,
                                       block_move)
            if retry.best is not None:
                chosen, took_dead_stream = retry, True
    chosen.like_rows, chosen.took_like = like_rows, took_like
    took_kept_off = False
    if chosen.best is None and kept_rows and not (demote or block_move):
        # Only a feed that died is worth a copy the person kept off: a stall move and a
        # block move leave a working feed, and staying put is their answer.
        here = [ch for ch in members if ch.id == rec.channel_id]
        retry = _select_group_move(rec, state, recording_id, here + kept_rows, [], latest, cfg,
                                   streak_threshold, blocked_all, old_channel, demote,
                                   block_move)
        if retry.best is not None:
            chosen, took_kept_off = retry, True
            chosen.like_rows, chosen.took_like = like_rows, False
    chosen.skipped_blocked, chosen.dead_rows = skipped_blocked, dead_rows
    chosen.took_dead_stream, chosen.latest = took_dead_stream, latest
    chosen.kept_off_rows, chosen.took_kept_off = kept_rows, took_kept_off
    return chosen


SwitchChoice = namedtuple('SwitchChoice', 'channel ok why warn')


def switch_choices(recording_id: int) -> list:
    """Every channel the Switch channel dialog offers for a running group recording, with
    whether it can be picked right now and why, in the order the manual move reads them
    (failover_group_member with a target): the one on screen, a feed that died this run,
    a blocked account, an account at its limit, then the format against this recording's.
    One reading for the dialog and the route, so they cannot disagree (dev/changelog/1254).

    A member whose Recording switch is off is not offered at all (dev/changelog/1254): the
    switch is the user's own answer to "would I record from this feed", and a dialog on the
    recording page is not where that answer changes. A format that differs from the recording's is
    offered and marked `warn` - the lock filters, it never refuses. Requires an app context;
    [] for anything that is not a group recording running in this process."""
    from .account_blocks import blocked_account_ids
    from .test_lookup import latest_tests_by_channel
    from . import connection_limits as connlim
    rec = db.session.get(Recording, recording_id)
    state = get_state(recording_id)
    if rec is None or rec.group is None or state is None:
        return []
    members = _switchable_rows(rec.group, load_config())
    account_ids = {ch.account_id for ch in members}
    blocked = blocked_account_ids(account_ids)
    standing = connlim.seat_standing(account_ids, 'recording',
                                     exclude_holder=('recording', recording_id))
    full = {a for a, s in standing.items() if s == connlim.SEAT_NONE}
    from .account_links import describe_unusable, unusable_reasons
    switched_off = unusable_reasons(account_ids)
    latest = latest_tests_by_channel([ch.id for ch in members])
    pin = recording_format_pin(recording_id)
    by_game = game_members(rec, members)
    shows_other = dict((ch.id, what) for ch, what in by_game.skipped)
    current = rec.channel
    from .duplicate_streams import row_key
    # The rows this recording itself captured from, to tell a feed that died from one
    # skipped because its stream did (failover_group_member).
    recorded_from = {cid for (cid,) in db.session.query(RecordingSegment.channel_id).filter(
        RecordingSegment.recording_id == recording_id).distinct()}
    out = []
    for ch in members:
        key = format_key(latest.get(ch.id))
        warn = False
        if ch.id == rec.channel_id:
            ok, why = False, 'Recording from it now.'
        elif ch.id not in recorded_from and row_key(ch) in state.dead_stream_keys:
            ok, why = False, ('The same stream failed on another account earlier in this '
                              'recording - not offered again this run.')
        elif ch.id in state.failed_member_ids:
            ok, why = False, ('Its feed died earlier in this recording - not offered again '
                              'this run.')
        elif ch.account_id in blocked:
            ok, why = False, f'"{ch.account.name}" is blocked for the rest of this recording.'
        elif ch.account_id in switched_off and (current is None
                                                or ch.account_id != current.account_id):
            ok, why = False, describe_unusable(ch.account.name, switched_off[ch.account_id],
                                               capital=True) + '.'
        elif ch.account_id in full and (current is None or ch.account_id != current.account_id):
            ok, why = False, (f'"{ch.account.name}" is at its connection limit - every slot '
                              f'is held by another recording.')
        elif ch.id in shows_other:
            # Offered, as a format that differs is: the pick is the user's (dev/changelog/1690).
            ok, why, warn = True, (f'Its guide shows {shows_other[ch.id]} at this time, not '
                                   f'{by_game.game}.'), True
        elif key is None:
            ok, why = True, ('Never tested - its format is unknown, so it is not filtered '
                             'on format.')
        elif pin is not None and key != pin:
            ok, why, warn = True, (f'Records at {format_label(key)}; this recording is at '
                                   f'{format_label(pin)}, so the file changes format where '
                                   f'you switch.'), True
        elif pin is not None:
            ok, why = True, f'Same format as this recording ({format_label(key)}).'
        else:
            ok, why = True, f'Records at {format_label(key)}.'
        if ok and ch.id in state.demoted_member_ids:
            why += ' Moved off earlier in this recording for stalling.'
        seat = standing.get(ch.account_id)
        other_account = current is None or ch.account_id != current.account_id
        if ok and other_account and seat == connlim.SEAT_BY_CUTTING_VIEWER:
            why += (f' An IPTV player is watching on "{ch.account.name}"; switching cuts it off '
                    f'unless it can move to another channel.')
        elif ok and other_account and seat == connlim.SEAT_BY_PAUSING_PICTURE:
            why += (f' A picture-in-picture channel is using "{ch.account.name}"; switching pauses '
                    f'one of its pictures, and a TV watching it keeps its big picture.')
        out.append(SwitchChoice(ch, ok, why, warn))
    return out


def _switchable_rows(group, cfg) -> list:
    """Every row a person may switch a running recording of `group` to: the row each
    recording channel starts from, then its rows on the other accounts the group may use
    (channel_groups.stream_candidates(), so an account turned off for a channel is not
    offered). The Switch channel dialog and the manual move read this one list."""
    from .channel_groups import stream_candidates
    return list(stream_candidates(group, recording_members(group.memberships), {}, cfg).channels)


def block_move_preview(recording_id: int, pending: dict):
    """What blocking `pending` ({account_id: slots}) would do to a running group recording,
    answered before the block is saved rather than discovered by the watchdog 15 s later
    (dev/changelog/1254). None when the blocks leave the account the recording is on with
    a usable slot; otherwise {'to': Channel or None, 'held': bool} - the member the block
    move would land on, read with the move's own filters and tiers, and whether that member
    sits on an account at its connection limit, where the seat move is refused and the
    recording stays put. Advisory: a partial block that still leaves the account a slot
    reads as no move here even where the watchdog's own seat count would say otherwise."""
    from .account_blocks import blocked_account_ids
    rec = db.session.get(Recording, recording_id)
    state = get_state(recording_id)
    if rec is None or rec.group is None or state is None or rec.channel is None:
        return None
    current = rec.channel
    if current.account_id not in blocked_account_ids(None, pending=pending):
        return None
    chosen = _choose_group_move(rec, state, recording_id, load_config(), current,
                                block_move=True, pending=pending)
    best = chosen.best
    return {'to': best, 'held': best is not None and best.id in chosen.busy_account}


def failover_group_member(app, recording_id: int, reason: str, demote: bool = False,
                          score_departure: bool = True, block_move: bool = False,
                          target_channel_id: Optional[int] = None) -> bool:
    """Switch a group-backed recording to its next-best untried member after its
    active feed died (failed restart / dead-stream trip / max consecutive
    failures - the watchdog's three give-up points). Returns True if switched -
    the caller relaunches a segment and keeps going - or False when the recording
    isn't group-backed or every member has already failed, in which case the
    caller falls through to its normal abort path.

    `demote=True` is the fourth caller, the watchdog's stall-rate trip-wire
    (dev/changelog/889), and it is a VOLUNTARY move off a member that is still
    delivering content - nothing died. Three things change and nothing else does, so the
    format lock, the recording's format pin, the busy-member handling and the
    connection-slot swap are shared rather than reimplemented in a second selection path:

      1. the departing member is demoted (state.demoted_member_ids) instead of burned
         (state.failed_member_ids), so it stays selectable and merely ranks last;
      2. the current member is excluded outright - a voluntary move to yourself is not a
         move, and returning False for it is what makes a one-member group a no-op rather
         than an abort;
      3. the departing member is scored on its own measured share rather than the
         recording fail floor, which would be a lie about a feed that was delivering.

    A False from this function is never an abort on the demote path: the caller stays put
    and takes its normal restart, exactly as it would have without the trip-wire.

    `score_departure=False` says the caller has ALREADY written a more specific health
    observation on the departing member, so this function must not add a second one for the
    same departure. The placeholder discard is the one caller that does
    (app/watchdog.py, dev/changelog/957): it scores the member at the fail floor because the
    feed served no content at all, and the demotion's own scoring - which reads the member's
    measured share - would otherwise blend a near-perfect score in beside it for a member
    that delivered five seconds of black. Two observations for one departure is the defect;
    which of the two is right is not in question.

    `block_move=True` is the watchdog moving a recording off an account the user has just
    blocked (dev/changelog/1151). Voluntary like a demotion - the current member is excluded
    and a False means stay put - but the departing member is neither demoted nor burned and
    is never scored: nothing about the feed was wrong, and a block must not count against
    anything. Its account being blocked is what keeps it from being chosen again.

    `target_channel_id` is the user's own pick - the recording page's Switch channel
    (dev/changelog/1254). Like a block move the departing member is neither burned, demoted
    nor scored; unlike every other path there is no ranking, because the choice was made.
    The format filters are not applied either: a pick that differs from the recording's
    format is the user overriding the lock on purpose, and the event says so rather than
    refusing (the lock filters, it never refuses - dev/changelog/754). A target that is no
    longer available by the time the watchdog acts - its feed died, its account was blocked
    - is written on the recording as a DIAGNOSTICS event and the recording stays put. The
    connection seat moves exactly as for every other cross-account move.

    Members on a blocked account are dropped on every path, before either format filter, the
    same way a member that already failed is. Unlike record start there is no fall back to
    them: a live recording with nowhere unblocked to go keeps the member it has.

    Only rewrites channel_id/url and swaps connection slots; the caller owns
    killing/launching ffmpeg (this keeps every non-idempotent side effect out of
    the retry-wrapped DB closure below).

    Never raises for a move that failed partway: it runs on the watchdog's thread, where a
    raise ends the supervision of a live capture. The seat moves before the row is written,
    so a write that fails (the database locked past its retries) puts the seat back on the
    account the row still names and answers False, which is each caller's ordinary wait or
    stay. The answer follows the row: one that was written before something later failed did
    move, and the caller has to relaunch on it.
    """
    from . import connection_limits as connlim
    with app.app_context():
        def _channel_now():
            return db.session.query(Recording.channel_id).filter(
                Recording.id == recording_id).scalar()

        seat = connlim.seat_of('recording', recording_id)
        before = _channel_now()
        db.session.rollback()
        try:
            return _fail_over(app, recording_id, reason, demote=demote,
                              score_departure=score_departure, block_move=block_move,
                              target_channel_id=target_channel_id)
        except Exception:
            now = _channel_now()
            moved = now is not None and now != before
            if moved:
                log.exception('Recording %d: it moved to channel %s, and a step after the '
                              'move failed (%s)', recording_id, now, reason,
                              extra={'recording_id': recording_id})
            else:
                connlim.put_seat_back('recording', recording_id, seat)
                log.exception('Recording %d: moving it to another channel failed (%s). It '
                              'stays where it was, with its connection seat',
                              recording_id, reason, extra={'recording_id': recording_id})
            return moved


def _fail_over(app, recording_id: int, reason: str, *, demote: bool, score_departure: bool,
               block_move: bool, target_channel_id: Optional[int]) -> bool:
    """failover_group_member()'s move itself, in a session of its own."""
    with app.app_context():
        rec = db.session.get(Recording, recording_id)
        if rec is None:
            return False
        state = get_state(recording_id)
        if state is None:
            return False

        manual = target_channel_id is not None
        old_channel = rec.channel
        if rec.group_id is None or rec.group is None:
            # No group: a recording of a game still has the game's other channels
            # (dev/changelog/1793). Only a dead feed moves it; the voluntary moves stay a
            # group's.
            #
            # Before either, another account's copy of the same stream, by whose fact the
            # failure was (_plain_feed_died). A block moves it to a copy too. The two
            # voluntary moves a dead feed does not make stay a group's: Switch channel, and
            # the demotions, which for a single channel are the offline clip and fast
            # delivery - facts about the stream, which no copy would answer differently.
            if manual or demote:
                return False
            if block_move:
                return _move_live_to_stream_copy(app, rec, state, reason, old_channel,
                                                 load_config(), block_move=True)
            return _plain_feed_died(app, rec, state, reason, old_channel, load_config(),
                                    score_departure)
        if rec.channel_id is not None and not block_move and not manual:
            if demote:
                state.demoted_member_ids.add(rec.channel_id)
            else:
                state.failed_member_ids.add(rec.channel_id)

        cfg = load_config()
        from .duplicate_streams import row_key
        # Only a feed that died asks whose fact it was. A stall move, a block move and the
        # user's own pick leave a working feed.
        feed_died = not (manual or demote or block_move)
        stream_scope = None
        if feed_died and old_channel is not None:
            # The same stream through another account before a different member: copies of
            # one stream are one member (DESIGN-provider-streams.md 8.1, 8.2). For the
            # account's own trouble a copy, and again from there; for a failure nobody can
            # place, one copy; for the stream's, none (_judge_departure).
            scope, stream_scope = _judge_departure(rec, state, old_channel, reason, cfg)
            old_key = row_key(old_channel)
            if old_key not in state.dead_stream_keys and _move_live_to_stream_copy(
                    app, rec, state, reason, old_channel, cfg, scope=scope,
                    score_departure=score_departure):
                return True
            if old_key in state.dead_stream_keys:
                # The stream is down, so this group's other rows of it are skipped with it
                # for the rest of this pass, never tried one account at a time.
                state.failed_member_ids |= {
                    ch.id for ch in recording_members(rec.group.memberships)
                    if row_key(ch) == old_key}
        from .account_blocks import blocked_account_ids, split_blocked
        from .test_lookup import latest_tests_by_channel
        pin_mismatch = False
        target_key = None
        streams = None
        took_dead_stream = False
        dead_rows = []
        # The member health score alone would have picked, when the dead feed's backend
        # moved the choice off it, and what it shares with that feed.
        passed_near, passed_shares = None, ''
        kept_off_rows, took_kept_off = [], False
        like_rows, took_like = [], False
        if manual:
            # The user's pick. No ranking and no format filter - but the busy sets are
            # still read, so the event can say what the pick cost, and the pin is read so
            # a format change is named rather than discovered in the file. A feed that
            # already died this run and a blocked account are still refused.
            members = [ch for ch in _switchable_rows(rec.group, cfg)
                       if ch.id not in state.failed_member_ids
                       and row_key(ch) not in state.dead_stream_keys]
            members, skipped_blocked = split_blocked(members, blocked_account_ids(None))
            latest_by_channel = latest_tests_by_channel([ch.id for ch in members])
            best = next((ch for ch in members if ch.id == target_channel_id), None)
            selection = None
            pin = recording_format_pin(recording_id)
            pin_override = False
            demoted = frozenset()
            busy = _busy_channel_ids(recording_id)
            busy_account, viewer_account = _busy_account_channel_ids(members, recording_id)
            if best is None:
                target = db.session.get(Channel, target_channel_id)
                target_name = target.name if target is not None else f'channel {target_channel_id}'
                why = ('the same stream already failed on another account during this '
                       'recording'
                       if (target is not None and row_key(target) in state.dead_stream_keys
                           and target_channel_id != (old_channel.id if old_channel else None))
                       else 'its feed already died during this recording'
                       if target_channel_id in state.failed_member_ids else
                       'its account is blocked for this recording'
                       if target is not None and any(ch.account_id == target.account_id
                                                     for ch in skipped_blocked) else
                       'it is no longer a channel this merged channel records from')
                log.warning('Recording %d: not switching to "%s" - %s', recording_id,
                            target_name, why)

                @retry_on_locked()
                def _log_switch_refused_and_commit():
                    add_recording_event(
                        recording_id, DIAGNOSTICS,
                        detail=(f'Not switched to "{target_name}": {why}. The recording stays '
                                f'on "{old_channel.name if old_channel else "?"}".'),
                        extra={'kind': 'switch_refused', 'group_id': rec.group_id,
                               'to_channel_id': target_channel_id})
                    db.session.commit()

                _log_switch_refused_and_commit()
                return False
            target_key = format_key(latest_by_channel.get(best.id))
            pin_mismatch = pin is not None and target_key is not None and target_key != pin
        else:
            chosen = _choose_group_move(rec, state, recording_id, cfg, old_channel,
                                        demote=demote, block_move=block_move)
            best, selection, pin = chosen.best, chosen.selection, chosen.pin
            pin_override, members, streams = chosen.pin_override, chosen.members, chosen.streams
            busy, busy_account = chosen.busy, chosen.busy_account
            viewer_account, demoted, stay_put = (chosen.viewer_account, chosen.demoted,
                                                 chosen.stay_put)
            passed_near, passed_shares = chosen.passed_near, chosen.passed_shares
            skipped_blocked, dead_rows = chosen.skipped_blocked, chosen.dead_rows
            took_dead_stream, latest_by_channel = chosen.took_dead_stream, chosen.latest
            kept_off_rows, took_kept_off = chosen.kept_off_rows, chosen.took_kept_off
            like_rows, took_like = chosen.like_rows, chosen.took_like
            from .channel_avoids import tried_last
            held = ('' if best is None else BEFORE_LIKE if took_like else BEFORE_LAST if tried_last(best)
                    else BEFORE_LANGUAGE if best.id in audio_language.other_ids([best.id], latest_by_channel, cfg) else '')
            if (feed_died and held
                    and _fail_over_to_game_channel(app, rec, state, reason, old_channel, cfg, score_departure,
                                                   scope=stream_scope, before_last=held)):
                # The merged channel is down to one that goes after every other, and the game
                # is on another channel.
                return True
        took_busy = best is not None and best.id in busy
        took_busy_account = best is not None and best.id in busy_account
        took_viewer_account = best is not None and best.id in viewer_account
        took_demoted = best is not None and best.id in demoted
        if best is None:
            # Never reached on a manual move: its pick was resolved above.
            if block_move:
                log.info('Recording %d: merged channel "%s" has no channel off a blocked account (%s) - '
                         'staying on the current channel', recording_id, rec.group.name, reason)
                return False
            if demote:
                # Not an abort and not a failure: a one-member group, or a group whose
                # every other member is unavailable, simply stays where it is. The caller
                # takes its normal restart from here.
                log.info('Recording %d: merged channel "%s" has nowhere better to move (%s) - '
                         'staying on the current channel',
                         recording_id, rec.group.name, reason)
                return False
            log.warning('Recording %d: merged channel "%s" has no untried channels left (%s)',
                        recording_id, rec.group.name, reason)
            # A group recording of a game goes on to the game's channels outside the group
            # (dev/changelog/1793).
            if _fail_over_to_game_channel(app, rec, state, reason, old_channel, cfg,
                                          score_departure, scope=stream_scope):
                return True
            # Nothing else is left: the copies of its own stream that were passed by for the
            # channels that go ahead of them.
            return (feed_died and old_channel is not None and row_key(old_channel) not in state.dead_stream_keys
                    and _move_live_to_stream_copy(app, rec, state, reason, old_channel, cfg, scope=scope,
                                                  score_departure=score_departure, held_back=True))
        # `members` already excludes the failed ones (see above), so this is only the
        # busy-and-not-chosen filter.
        skipped_busy = [ch for ch in members if ch.id in busy and ch.id != best.id]
        skipped_busy_account = [ch for ch in members if ch.id in busy_account
                                and ch.id not in busy and ch.id != best.id]
        # A same-account move keeps the seat the recording holds and cuts nobody off.
        cross = old_channel is None or best.account_id != old_channel.account_id
        took_viewer_account = took_viewer_account and cross
        skipped_viewer_account = [] if (manual or took_busy_account) else [
            ch for ch in members if ch.id in viewer_account and ch.id not in busy
            and ch.id != best.id and ch.id not in stay_put]

        # Cross-account switch: move the connection seat. The acquire can refuse rather
        # than exceed the target account's limit (dev/changelog/854), and the move is one
        # step - the old seat is given up only once the new one is taken - so a refusal
        # changes nothing. A release followed by a re-acquire on the old account used to be
        # how this was done, and the re-acquire was assumed unable to fail; it fails
        # whenever the old account is the one the user just blocked, whose usable limit
        # is 0, which is exactly when a block move asks (dev/changelog/1242).
        #
        # Refusing the swap is the whole answer here, and deliberately not a wait: this
        # runs on the watchdog thread with the capture already dead, and blocking it would
        # stall the recording's own supervision. Returning False drops the caller into its
        # existing dead-stream retry/abort path, which is itself a wait-and-retry loop and
        # re-enters this function with the accounts re-read; a block move is re-asked on
        # the watchdog's stay recheck, and the seat it still holds is what keeps that
        # recheck asking.
        old_account_id = old_channel.account_id if old_channel else None
        if old_account_id is not None and best.account_id != old_account_id:
            from . import connection_limits as connlim
            target_account_id = best.account_id

            def _move_seat():
                return connlim.move_seat('recording', recording_id, old_account_id,
                                         target_account_id)

            if not _try_acquire_slot_with_preemption(app, recording_id, target_account_id,
                                                     acquire=_move_seat, channel_id=best.id):
                from .account_links import unusable_reason
                off = unusable_reason(target_account_id, best.account.name)
                held_why = (f'{off}, so nothing on it can stream' if off else
                            f'account "{best.account.name}" is at its connection limit and '
                            f'every slot is held by another recording')
                log.warning('Recording %d: cannot fail over to "%s" - %s; not moving (%s)',
                            recording_id, best.name, held_why, reason)

                @retry_on_locked()
                def _log_failover_blocked_and_commit():
                    add_recording_event(
                        recording_id, DIAGNOSTICS,
                        detail=(f'Failover to "{best.name}" was held back: {held_why}. The '
                                f'recording was not moved'
                                + ('.' if off else ' rather than opening a connection over '
                                   'the limit.')),
                        extra={'kind': ('failover_blocked_by_switched_off' if off else
                                        'failover_blocked_by_connection_limit'),
                               'group_id': rec.group_id, 'to_channel_id': best.id,
                               'to_account_id': best.account_id})
                    db.session.commit()

                _log_failover_blocked_and_commit()
                return False

        from .accounts import normalize_url
        old_name = old_channel.name if old_channel else '?'
        if took_busy:
            busy_note = (' - channel is busy with another recording but no free '
                         'untried channel exists; taking it anyway')
        elif skipped_busy:
            busy_note = (' - skipped busy channel(s): '
                         + ', '.join(f'"{ch.name}"' for ch in skipped_busy))
        else:
            busy_note = ''
        if took_busy_account:
            busy_note += (' - no untried channel sits on an account with a free '
                          'connection slot')
        elif skipped_busy_account:
            busy_note += (' - rolled over to a free account, past: '
                          + ', '.join(f'"{ch.name}"' for ch in skipped_busy_account))
        busy_note += _viewer_account_note(best, took_viewer_account, skipped_viewer_account,
                                          viewer_account)
        override_note = ''
        if selection is not None and selection.override:
            override_note = (f' - no channel matches the locked format '
                             f'{format_label(selection.reference)}'
                             f'{format_override_words(selection, latest_by_channel)}, so the lock was '
                             f'overridden to keep the recording going')
        if pin_override:
            override_note += (f' - no channel is still recording at {format_label(pin)}, '
                              f'so this recording changes format part-way through rather '
                              f'than stopping here')
        if took_demoted:
            override_note += (' - every other channel has already been moved off during '
                              'this recording, so this is the best of them')
        if passed_near is not None:
            override_note += (f' - "{passed_near.name}" ({passed_near.account.name}, '
                              f'{score_words(passed_near)}) ranks higher but shares '
                              f'{passed_shares} with the feed that died, so a channel that '
                              f'does not was tried first')
        if skipped_blocked and not block_move and not manual:
            override_note += (' - skipped member(s) on a blocked account: '
                              + ', '.join(f'"{ch.name}" ({ch.account.name})'
                                          for ch in skipped_blocked))
        from .channel_groups import stands_in_for
        copy_of = stands_in_for(streams, best)
        if copy_of is not None:
            override_note += (f' - "{best.name}" is not in the merged channel: it is the same provider '
                              f'stream as its channel "{copy_of.name}", through account '
                              f'"{best.account.name}"')
        if took_dead_stream:
            override_note += (' - this recording found its stream down earlier, and no '
                              'other channel is left to try')
        elif dead_rows:
            override_note += (f' - passed over {counted(len(dead_rows), "channel")} of a '
                              f'stream this recording found down')
        if took_kept_off:
            override_note += f' - {NOTE_KEPT_OFF_LAST_RESORT}'
        else:
            override_note += _kept_off_note(kept_off_rows)
        override_note += f' - {NOTE_LIKE_LAST_RESORT}' if took_like else _like_note(like_rows)
        if manual:
            if pin_mismatch:
                override_note += (f' - "{best.name}" records at {format_label(target_key)} and '
                                  f'this recording is at {format_label(pin)}, so the file '
                                  f'changes format here rather than refusing your pick')
            elif target_key is None:
                override_note += (f' - "{best.name}" has never been tested, so its format is '
                                  f'unknown until this segment is probed')
            detail = (f'Merged channel "{rec.group.name}": you asked to move from "{old_name}" to '
                      f'"{best.name}" ({best.account.name}, {score_words(best)}). '
                      f'Nothing was wrong with "{old_name}"; it is not scored for the move'
                      f'{busy_note}{override_note}')
        elif block_move:
            detail = (f'Merged channel "{rec.group.name}": {reason} - moving from "{old_name}" to '
                      f'"{best.name}" ({best.account.name}, {score_words(best)}). '
                      f'Nothing was wrong with "{old_name}"; it is not scored for the move'
                      f'{busy_note}{override_note}')
        elif demote:
            # "Died" would be false here and the distinction is the whole point of this
            # path: the feed is still delivering, it is just costing too much to keep.
            detail = (f'Merged channel "{rec.group.name}": feed "{old_name}" kept stalling '
                      f'({reason}) - moving to "{best.name}" ({best.account.name}, '
                      f'{score_words(best)}). "{old_name}" is demoted for the '
                      f'rest of this recording, not dropped - it is still selectable if '
                      f'the alternatives turn out worse'
                      f'{busy_note}{override_note}')
        else:
            detail = (f'Merged channel "{rec.group.name}": feed "{old_name}" died ({reason}) - '
                      f'failing over to "{best.name}" ({best.account.name}, '
                      f'{score_words(best)}){busy_note}{override_note}')
        log.warning('Recording %d: %s', recording_id, detail)

        @retry_on_locked()
        def _switch_member_and_commit():
            rec.channel_id = best.id
            rec.url = normalize_url(best.stream_url, best.account)
            rec.consecutive_failures = 0
            add_recording_event(recording_id, GROUP_FAILOVER, detail=detail,
                extra={'group_id': rec.group_id, 'reason': reason,
                       'from_channel_id': old_channel.id if old_channel else None,
                       'to_channel_id': best.id,
                       'to_effective_score': effective_score(best),
                       'took_busy': took_busy,
                       'skipped_busy_channel_ids': [ch.id for ch in skipped_busy],
                       'took_busy_account': took_busy_account,
                       'skipped_busy_account_channel_ids': [
                           ch.id for ch in skipped_busy_account],
                       'took_viewer_account': took_viewer_account,
                       'skipped_viewer_account_channel_ids': [
                           ch.id for ch in skipped_viewer_account],
                       'format_pin': list(pin) if pin else None,
                       'pin_override': pin_override,
                       # True = a voluntary stall-rate move, so from_channel_id was
                       # demoted rather than burned and can be selected again this run.
                       'demoted': demote,
                       'took_demoted': took_demoted,
                       'passed_near_channel_id': passed_near.id if passed_near else None,
                       'block_move': block_move,
                       # True = the user picked this member (Switch channel); from_channel_id
                       # is neither burned nor demoted, and the format filters were the
                       # user's to override - format_mismatch says whether they were.
                       'manual': manual,
                       'format_mismatch': pin_mismatch,
                       'skipped_blocked_channel_ids': [ch.id for ch in skipped_blocked],
                       # The member this row stands in for when it is another account's
                       # copy of one, brought in by the group and not itself a member.
                       'stream_copy_of_channel_id': copy_of.id if copy_of is not None else None,
                       'took_dead_stream': took_dead_stream,
                       'skipped_dead_stream_channel_ids': (
                           [] if took_dead_stream else [ch.id for ch in dead_rows]),
                       # Cumulative counters through the just-abandoned member - lets the
                       # terminal observation score the final member from only its own share
                       # (health_score.py::apply_recording_health_observation). Snapshotted
                       # before the consecutive_failures reset below.
                       'counters_at_failover': {
                           'total_stall_count': rec.total_stall_count or 0,
                           'total_restart_count': rec.total_restart_count or 0,
                           'consecutive_failures_peak': rec.consecutive_failures_peak or 0,
                           'total_downtime_seconds': rec.total_downtime_seconds or 0,
                       }})
            db.session.commit()

        _switch_member_and_commit()

        # The abandoned feed demonstrably died mid-recording - real quality signal
        # for that member, independent of the recording's own terminal observation.
        # A demoted member did NOT die, so it is scored on what it actually measured
        # instead of the fail floor (see apply_stall_demotion_health_observation).
        if old_channel is not None and score_departure and not block_move and not manual:
            if demote:
                from .health_score import apply_stall_demotion_health_observation
                apply_stall_demotion_health_observation(
                    app, old_channel.id, recording_id, reason=reason)
            else:
                from .database import SCOPE_UNCONFIRMED
                from .health_score import apply_failover_health_observation
                scored = apply_failover_health_observation(
                    app, old_channel.id, recording_id, reason=reason,
                    stderr_tail=departure_stderr(state), scope=stream_scope)
                if scored is not None and scored.scope == SCOPE_UNCONFIRMED:
                    # A later member may be this stream on another account, and what
                    # happens there answers this departure too (_judge_departure).
                    state.unconfirmed_left.setdefault(row_key(old_channel), []).append(
                        (old_channel.account_id, scored.event_id))

        ev.publish(recording_id, GROUP_FAILOVER, {
            'group_id': rec.group_id,
            'from_channel': old_name,
            'to_channel': best.name,
            'reason': reason,
            'demoted': demote,
            'manual': manual,
        })
        return True


def mark_stream_dead(recording_id: int, channel_id) -> None:
    """Note that this run found `channel_id`'s stream down for a reason that is the stream's
    (the provider's offline clip, a feed racing ahead): no other account's copy of it is
    tried, and a game's next channel is never one. Requires an app context. Never raises: it
    is called from the capture's own thread beside the observation that scores the feed."""
    state = get_state(recording_id)
    if state is None or channel_id is None:
        return
    try:
        from .duplicate_streams import stream_keys
        key = stream_keys([channel_id]).get(channel_id)
    except SQLAlchemyError:
        log.warning('Recording %d: could not read the stream of channel %s', recording_id,
                    channel_id, exc_info=True, extra={'recording_id': recording_id})
        db.session.rollback()
        return
    if key is not None:
        state.dead_stream_keys.add(key)
        state.unconfirmed_left.pop(key, None)


def _note_stream_copy(recording_id: int, detail: str, extra: dict, raise_ids=(), scope=None,
                      cfg=None) -> None:
    """Write what a recording learned from another account's copy of its stream, and settle
    the earlier departures it answers: each ChannelEvent in `raise_ids` is raised from
    unconfirmed to `scope` (health_recompute.raise_scope) in the same commit. Best-effort:
    a failure here is logged and never reaches the capture."""
    from .health_recompute import SOURCE_FAILOVER, raise_scope

    @retry_on_locked()
    def _note_and_commit():
        for event_id in raise_ids:
            try:
                raise_scope(SOURCE_FAILOVER, event_id, scope, cfg)
            except ValueError as exc:
                # Already settled, by a replay or a second watcher: nothing left to raise.
                log.info('Recording %d: observation %s not raised - %s', recording_id,
                         event_id, exc, extra={'recording_id': recording_id})
        add_recording_event(recording_id, DIAGNOSTICS, detail=detail,
                            extra=dict(extra, kind=DIAGNOSTIC_KIND_STREAM_COPY))
        db.session.commit()

    try:
        _note_and_commit()
    except SQLAlchemyError:
        log.warning('Recording %d: could not write its stream-copy note', recording_id,
                    exc_info=True, extra={'recording_id': recording_id})
        db.session.rollback()
    log.warning('Recording %d: %s', recording_id, detail, extra={'recording_id': recording_id})


def note_stream_played(app, recording_id: int) -> None:
    """The feed this recording is on has been delivering past the dead-stream window, so its
    stream is not dead, whatever this run concluded earlier: the stream leaves
    dead_stream_keys. And when the recording got here by leaving the same stream on another
    account for a reason nobody could place, that failure was the other account's: its
    observation is raised from unconfirmed to the account's and the recording says so
    (DESIGN-provider-streams.md 4.3). A no-op for a recording with nothing waiting on an
    answer, which is every recording but a handful."""
    state = get_state(recording_id)
    if state is None or not (state.unconfirmed_left or state.dead_stream_keys):
        return
    from .database import SCOPE_ACCOUNT
    from .duplicate_streams import row_key
    from .stream_outcome import stream_played
    with app.app_context():
        rec = db.session.get(Recording, recording_id, populate_existing=True)
        channel = rec.channel if rec is not None and rec.channel_id else None
        if channel is None:
            return
        earlier = stream_played(state.dead_stream_keys, state.unconfirmed_left,
                                row_key(channel), channel.account_id)
        if not earlier:
            return
        accounts = ', '.join(f'"{_account_label(a)}"'
                             for a in dict.fromkeys(a for a, _ in earlier))
        here = channel.account.name if channel.account else f'account {channel.account_id}'
        _note_stream_copy(
            recording_id,
            f'The same stream is playing through account "{here}", so the failure on '
            f'account {accounts} was that account\'s trouble and not the stream\'s.',
            {'channel_id': channel.id, 'answer': SCOPE_ACCOUNT,
             'account_ids': [a for a, _ in earlier]},
            raise_ids=[e for _, e in earlier if e is not None], scope=SCOPE_ACCOUNT,
            cfg=load_config())


def _judge_departure(rec, state, old_channel, reason: str, cfg) -> tuple:
    """Whose fact the death of the feed on `old_channel` was, and what this run now knows
    about its stream: (scope, stream_scope). `scope` is ffmpeg's own stderr for the read
    (stream_outcome.departure_scope); `stream_scope` is SCOPE_STREAM when the departure is
    to be scored as the stream's whatever the read said, else None. The one judge a
    single-channel recording and a group's share (DESIGN-provider-streams.md 7.2, 8.1); the
    decision itself is stream_outcome.judge_departure(), which an IPTV output play's
    failover asks too. Every scope is named:

      - the stream's: the stream joins state.dead_stream_keys. A dead stream is the same on
        every account, and asking each one is the hammering principle 2 rules out;
      - unconfirmed, and the same stream already left this run on another account for a
        reason nobody could place: the stream is dead. The earlier departure is raised to a
        fact about the stream and the recording says so;
      - unconfirmed otherwise, and the account's: nothing is concluded here. The caller
        may ask a copy on another account.

    A stream this run found dead stays dead, across the retry ladder too, until the
    watchdog sees it playing again (note_stream_played): a later failure nobody can place
    is one more of the stream's, and one that is the account's own keeps its own scope."""
    from .database import SCOPE_STREAM
    from .duplicate_streams import row_key
    from .stream_outcome import departure_scope, judge_departure
    scope = departure_scope(departure_stderr(state))
    judged = judge_departure(state.dead_stream_keys, state.unconfirmed_left,
                             row_key(old_channel), old_channel.account_id, scope)
    earlier = judged.confirmed
    if earlier:
        here = old_channel.account.name if old_channel.account else '?'
        accounts = ', '.join(f'"{_account_label(a)}"'
                             for a in dict.fromkeys(a for a, _ in earlier))
        _note_stream_copy(
            rec.id,
            f'"{old_channel.name}" failed on account "{here}" the way the same stream '
            f'did on account {accounts} ({reason}), so the stream itself is down and '
            f'not either account. No other account\'s copy of it is tried.',
            {'channel_id': old_channel.id, 'answer': SCOPE_STREAM,
             'account_ids': [a for a, _ in earlier]},
            raise_ids=[e for _, e in earlier if e is not None], scope=SCOPE_STREAM,
            cfg=cfg)
    return scope, judged.stream_scope


def _plain_feed_died(app, rec, state, reason: str, old_channel, cfg,
                     score_departure: bool = True) -> bool:
    """A single-channel recording's feed died. Try another account's copy of the same stream
    when the reason leaves that worth trying, then the game's other channels
    (DESIGN-provider-streams.md 7.2). True when it moved; the caller relaunches.

    Whose fact the failure was is _judge_departure()'s: for the account's, a copy on
    another account, and again from there while the reasons stay the account's; for an
    unconfirmed one, one copy, on an account that shares the least with this one; for the
    stream's, or a stream this run already found dead, no copy."""
    from .duplicate_streams import row_key
    game_scope = None
    if old_channel is not None:
        scope, game_scope = _judge_departure(rec, state, old_channel, reason, cfg)
        if row_key(old_channel) not in state.dead_stream_keys and _move_live_to_stream_copy(
                app, rec, state, reason, old_channel, cfg, scope=scope,
                score_departure=score_departure):
            return True
    if rec.channel_id is not None:
        state.failed_member_ids.add(rec.channel_id)
    if _fail_over_to_game_channel(app, rec, state, reason, old_channel, cfg,
                                  score_departure, scope=game_scope):
        return True
    # Nothing else is left: a copy the person kept off this game is tried before the
    # recording is left with nowhere to go.
    return (old_channel is not None and row_key(old_channel) not in state.dead_stream_keys
            and _move_live_to_stream_copy(app, rec, state, reason, old_channel, cfg,
                                          scope=scope, score_departure=score_departure,
                                          last_resort=True))


def _move_live_to_stream_copy(app, rec, state, reason: str, old_channel, cfg, scope=None,
                              score_departure: bool = True, block_move: bool = False,
                              last_resort: bool = False, held_back: bool = False) -> bool:
    """Move a capturing recording to another account's copy of the stream it is on
    (recording_copies.after_failure). True when it moved; the caller owns stopping the old
    ffmpeg and launching the next segment, as for every failover.

    For a group recording the copy is another row of the same stream the group may record
    from (recording_copies.group_allows): a member with Recording on, or a row that is not
    a member at all, never a member whose Recording switch is off
    (DESIGN-provider-streams.md 8.1, 8.2).

    `scope` is whose fact the failure was, SCOPE_ACCOUNT or SCOPE_UNCONFIRMED; `block_move`
    is the watchdog moving it off an account the user just blocked, where nothing failed and
    nothing is scored. The copy is the same stream, so the recording's format pin is not
    asked: a copy that probes differently is evidence the two are not one stream, and the
    watchdog's own format check says so. The seat moves in one step, as a group's does.

    A row a "this copy only" answer keeps off the recording's game
    (recording_copies.kept_off_for()) is left out like one that already failed. With
    `last_resort`, asked once everything else has been tried, only those rows are asked,
    and the move's event says why one is used after all. For a group, a copy that goes after its
    other channels (failing, in another language, set to be tried last) is passed by, and asked
    with `held_back` once neither the group nor the game has another."""
    from . import connection_limits as connlim
    from . import recording_copies
    from .accounts import normalize_url
    from .database import SCOPE_ACCOUNT, SCOPE_UNCONFIRMED
    from .duplicate_streams import row_key
    from .stream_outcome import OUTCOME_WORDS, failure_outcome
    recording_id = rec.id
    if old_channel is None:
        return False
    old_name = old_channel.name
    old_account_id = old_channel.account_id
    old_account = (old_channel.account.name if old_channel.account
                   else f'account {old_account_id}')
    group = rec.group if rec.group_id is not None else None
    allows = recording_copies.group_allows(group)
    left = set(state.copy_left_accounts) | {old_account_id}
    streak = cfg.get('channel_testing', {}).get('failing_streak_threshold',
                                                DEFAULT_FAILING_STREAK_THRESHOLD)
    kept_off = recording_copies.kept_off_for(rec)
    if last_resort and not kept_off:
        return False
    tried = frozenset(state.failed_member_ids) | (frozenset() if last_resort else kept_off)
    best = None
    copies = recording_copies.after_failure(old_channel, recording_id, cfg, left_accounts=left,
                                            tried_ids=tried)
    # A copy is the same stream, so in the same language: a group's other channels go first.
    other_language = audio_language.other_ids([ch.id for ch in copies], cfg=cfg) if group is not None else ()
    for ch in copies:
        if not allows(ch) or (last_resort and ch.id not in kept_off):
            continue
        if group is not None and held_back != (is_last_resort(ch, streak) or ch.id in other_language):
            # A group has other members to go to, and a row failing its health checks
            # never rides its stream's place ahead of them (rank_members()). It is asked
            # again with `held_back` when none of them is left. A single channel has nowhere
            # else, so it tries the copy whatever its checks say.
            continue
        target = ch.account_id

        def _move_seat(target=target):
            return connlim.move_seat('recording', recording_id, old_account_id, target)

        if _try_acquire_slot_with_preemption(app, recording_id, target, acquire=_move_seat,
                                             channel_id=ch.id):
            best = ch
            break
    if best is None:
        log.info('Recording %d: no other account\'s copy of "%s" could take it (%s)',
                 recording_id, old_name, reason, extra={'recording_id': recording_id})
        return False
    new_account = best.account.name if best.account else f'account {best.account_id}'
    where = (f'recording the same stream through account "{new_account}" ("{best.name}", '
             f'{score_words(best)})')
    to_member = group is not None and is_member(group, best)
    if group is not None and not to_member:
        where += ', which is not in the merged channel but is the same provider stream'
    if last_resort:
        where += f' - {NOTE_KEPT_OFF_LAST_RESORT}'
    lead = f'Merged channel "{group.name}": ' if group is not None else ''
    if block_move:
        detail = f'{lead}{reason} - {where}'
    else:
        words = OUTCOME_WORDS[failure_outcome(departure_stderr(state))]
        head = (f'{lead}{"feed" if lead else "Feed"} "{old_name}" on account "{old_account}" '
                f'stopped ({reason}: {words})')
        if scope == SCOPE_ACCOUNT:
            detail = f'{head}. That is the account\'s trouble, not the stream\'s - {where}'
        elif scope == SCOPE_UNCONFIRMED:
            detail = (f'{head}. That could be the stream or the account, so the stream is '
                      f'tried once more on another account - {where}. If it fails there the '
                      f'same way, the stream itself is down and no further account is tried.')
        else:
            raise ValueError(f'a recording does not move to a copy for scope {scope!r}')
    log.warning('Recording %d: %s', recording_id, detail, extra={'recording_id': recording_id})
    pin = recording_format_pin(recording_id)

    @retry_on_locked()
    def _switch_to_copy_and_commit():
        r = db.session.get(Recording, recording_id)
        snapshot = {'total_stall_count': r.total_stall_count or 0,
                    'total_restart_count': r.total_restart_count or 0,
                    'consecutive_failures_peak': r.consecutive_failures_peak or 0,
                    'total_downtime_seconds': r.total_downtime_seconds or 0}
        r.channel_id = best.id
        r.url = normalize_url(best.stream_url, best.account)
        r.consecutive_failures = 0
        add_recording_event(recording_id, GROUP_FAILOVER, detail=detail,
                            extra={'group_id': r.group_id, 'reason': reason,
                                   # Another account's copy of the same provider stream, not
                                   # another channel: what is recorded did not change.
                                   'stream_copy': True, 'scope': scope,
                                   'kept_off_last_resort': last_resort,
                                   # False = a row the group brought in for one of its
                                   # members; None for a recording outside a group.
                                   'to_member': to_member if group is not None else None,
                                   'from_channel_id': old_channel.id,
                                   'from_account_id': old_account_id,
                                   'to_channel_id': best.id,
                                   'to_account_id': best.account_id,
                                   'to_effective_score': effective_score(best),
                                   'format_pin': list(pin) if pin else None,
                                   'pin_override': False,
                                   'demoted': False, 'block_move': block_move,
                                   'manual': False,
                                   'counters_at_failover': snapshot})
        db.session.commit()

    _switch_to_copy_and_commit()
    if not block_move:
        # Not for a block: nothing failed there, and while the block stands the account is
        # left out by the block itself (recording_copies.usable_copies()), so the recording
        # can come back once it has ended.
        state.copy_left_accounts.add(old_account_id)
        state.failed_member_ids.add(old_channel.id)
        event_id = None
        if score_departure:
            from .health_score import apply_failover_health_observation
            scored = apply_failover_health_observation(
                app, old_channel.id, recording_id, reason=reason,
                stderr_tail=departure_stderr(state),
                moved_to='another account\'s copy of the same stream')
            event_id = scored.event_id if scored is not None else None
        if scope == SCOPE_UNCONFIRMED:
            state.unconfirmed_left.setdefault(row_key(old_channel), []).append(
                (old_account_id, event_id))
    ev.publish(recording_id, GROUP_FAILOVER, {
        'group_id': rec.group_id,
        'from_channel': old_name,
        'to_channel': best.name,
        'reason': reason,
        'demoted': False,
        'manual': False,
        'stream_copy': True,
    })
    return True


#: What a merged channel is down to when its game's other channels are asked first
#: (_fail_over_to_game_channel()'s `before_last`), and how the move says it.
BEFORE_LAST = 'last'            # one a person set to be tried last
BEFORE_LIKE = 'like'            # one like a channel marked for the game (app/channel_likeness.py)
BEFORE_LANGUAGE = 'language'    # one in another language than the wanted one
BEFORE_WORDS = {BEFORE_LAST: 'you set to be tried last', BEFORE_LIKE: 'like one you marked for this game',
                BEFORE_LANGUAGE: 'in another language'}


def _fail_over_to_game_channel(app, rec, state, reason: str, old_channel, cfg,
                               score_departure: bool = True, scope=None,
                               kept_off_too: bool = False, before_last: str = '') -> bool:
    """Move a recording of a game whose feed died onto the next channel carrying the game
    (game_failover_channels(), dev/changelog/1793): a recording outside a group, or a group
    recording whose members are used up. True when it moved; the caller relaunches. False when
    there is no game or nowhere left, and the caller takes its wait or its give-up.

    The order is the game's own, with no ranking of its own beyond the seat a move costs: a free
    connection first, then one that pauses a picture-in-picture picture, then one that cuts an
    IPTV player off, as a group's failover prefers. Left out: a channel whose feed already died
    this run, one on a blocked or switched-off account, and one whose account has no connection
    this recording could take. A channel failing its health checks is taken only when nothing
    else is left, and the recording's format pin filters as it does for a group,
    overridden when nothing matches. No group membership, participation or format lock is
    read or written: the game's channels are no group. The channel moved off is scored as a
    group member that died is (apply_failover_health_observation), and the move is a
    GROUP_FAILOVER event carrying the game, so everything that reads a recording's moves -
    the health score's per-channel share among them - reads this one too.

    A channel that is a copy of a stream this run found dead (state.dead_stream_keys) is
    never the next pick: it is the same dead feed through another account
    (DESIGN-provider-streams.md 7.2). `scope` overrides whose fact the departure is scored
    as, for a caller that has already learned it is the stream's.

    `before_last` is a group recording whose group has only a channel set to be tried last to
    offer: one set that way is no answer here either, and False leaves the group's own pick."""
    from . import connection_limits as connlim
    from .account_blocks import blocked_account_ids, split_blocked
    from .account_links import unusable_reasons
    from .accounts import normalize_url
    from .channel_avoids import tried_last
    from .test_lookup import latest_tests_by_channel, no_picture_ids
    recording_id = rec.id
    streak = cfg.get('channel_testing', {}).get('failing_streak_threshold',
                                                DEFAULT_FAILING_STREAK_THRESHOLD)
    tried = set(state.failed_member_ids)
    if rec.channel_id is not None:
        tried.add(rec.channel_id)
    if rec.group is not None:
        # Its own members were the group's to choose, and it chose none of them.
        tried |= {m.channel_id for m in rec.group.memberships if m.channel is not None}
    from . import recording_copies
    # A row kept off this game by a "this copy only" answer is no channel to move to while
    # another is left. `kept_off_too` is the second asking, when none was.
    kept_off = recording_copies.kept_off_for(rec)
    if not kept_off_too:
        tried |= kept_off
    found = game_failover_channels(rec, frozenset(tried), cfg=cfg)
    if found.event is None:
        return False
    from .duplicate_streams import row_key
    like = found.like
    if before_last:
        # Only one that goes ahead of what the merged channel has left.
        found.channels = [ch for ch in found.channels if not tried_last(ch) and ch.id not in like]
        if before_last == BEFORE_LANGUAGE:
            from .seat_moves import TIER_FAILED, health_tiers
            checks = latest_tests_by_channel([ch.id for ch in found.channels])
            other = audio_language.other_ids(checks, checks, cfg)
            tiers = health_tiers(checks)
            found.channels = [ch for ch in found.channels if ch.id not in other and not is_streaking(ch, streak)
                              and (ch.id in found.ahead or tiers.get(ch.id, 0) < TIER_FAILED)]
    # Nor one that sends sound and no picture, unless the one it leaves is one too.
    without = no_picture_ids([ch.id for ch in found.channels] + [rec.channel_id])
    no_picture = [ch for ch in found.channels if ch.id in without]
    found.channels = [ch for ch in found.channels if ch.id not in without]
    dead_copies = [ch for ch in found.channels if row_key(ch) in state.dead_stream_keys]
    members = [ch for ch in found.channels if row_key(ch) not in state.dead_stream_keys]
    account_ids = {ch.account_id for ch in members}
    members, skipped_blocked = split_blocked(members, blocked_account_ids(account_ids))
    switched_off = unusable_reasons(account_ids)
    standing = connlim.seat_standing(account_ids, 'recording',
                                     exclude_holder=('recording', recording_id))
    old_account_id = old_channel.account_id if old_channel is not None else None

    def _can_seat(ch):
        return ch.account_id == old_account_id or (
            ch.account_id not in switched_off
            and standing.get(ch.account_id) != connlim.SEAT_NONE)

    no_seat = [ch for ch in members if not _can_seat(ch)]
    members = [ch for ch in members if _can_seat(ch)]
    latest = latest_tests_by_channel([ch.id for ch in members])
    pin = recording_format_pin(recording_id)
    # The league's recording quality chooses the format only until something is captured: after
    # that the recording keeps the format it started in (its pin). It judges every channel here,
    # a group's channels too since no group is choosing, and passes over one its group's own format
    # setting would never pick (app/game_quality.py, dev/changelog/1807).
    from .game_quality import SIDE_RECORD, Verdict, choice_for, judge, load_window
    choice = choice_for(found.event, SIDE_RECORD, cfg)
    quality = (Verdict(choice) if pin is not None else
               judge(choice, members, latest, frozenset(), load_window([ch.id for ch in members], choice, cfg),
                     also_passed=frozenset(found.group_passed), held=like))
    members = [ch for ch in members if not quality.passes(ch.id)]
    any_format = members
    members, pin_override = _pin_eligible_members(members, pin, latest)
    # Inside the game's order, a channel whose account has a connection free goes first, then
    # one that pauses a picture-in-picture picture, then one that cuts an IPTV player off - the
    # group failover's preference (_pick_by_tiers) - and a failing streak only when nothing
    # else is left, after one in another language. One a person set to be tried last goes after even
    # those. The recording's own account keeps its seat, so it costs nobody anything.
    other_language = audio_language.other_ids(latest, latest, cfg)
    from .seat_moves import TIER_FAILED, health_tiers
    failed = ({cid for cid, tier in health_tiers([ch.id for ch in members]).items() if tier >= TIER_FAILED} - found.ahead
              if other_language else frozenset())
    seat_rank = {connlim.SEAT_FREE: 0, connlim.SEAT_BY_PAUSING_PICTURE: 1,
                 connlim.SEAT_BY_CUTTING_VIEWER: 2}

    def _rank(ch):
        seat = (0 if ch.account_id == old_account_id
                else seat_rank.get(standing.get(ch.account_id), len(seat_rank)))
        # Only with one in another language to place do the ones whose latest check failed need a
        # place of their own after it; otherwise a free connection still counts for more.
        turn = 1 if ch.id in other_language else 2 if ch.id in failed else 0
        return (tried_last(ch) or ch.id in like, is_streaking(ch, streak), turn, seat)

    order = sorted(members, key=_rank)
    best = None
    for ch in order:
        if old_account_id is not None and ch.account_id != old_account_id:
            target = ch.account_id

            def _move_seat(target=target):
                return connlim.move_seat('recording', recording_id, old_account_id, target)

            if not _try_acquire_slot_with_preemption(app, recording_id, target,
                                                     acquire=_move_seat, channel_id=ch.id):
                no_seat.append(ch)
                continue
        best = ch
        break
    old_name = old_channel.name if old_channel is not None else '?'
    if best is None:
        why = (f'{counted(len(no_seat), "channel")} carrying it had no connection free'
               if no_seat else 'the rest are on blocked accounts' if skipped_blocked
               else 'the rest are the same stream that just failed, on other accounts'
               if dead_copies else 'the rest sent no picture at their latest health check'
               if no_picture else 'every channel carrying it was already tried')
        if kept_off and not kept_off_too and not before_last:
            return _fail_over_to_game_channel(app, rec, state, reason, old_channel, cfg,
                                              score_departure, scope=scope, kept_off_too=True)
        log.warning('Recording %d: no other channel carrying %s to move to from "%s" - %s (%s)',
                    recording_id, found.game, old_name, why, reason)
        return False
    took_streaking = is_streaking(best, streak)
    head = (f'Merged channel "{rec.group.name}" has only a channel {BEFORE_WORDS[before_last]} left to move to. '
            if before_last else
            f'Merged channel "{rec.group.name}" has no channel left to move to. ' if rec.group is not None
            else '')
    detail = (f'{head}Feed "{old_name}" died ({reason}) - moving to "{best.name}" '
              f'({best.account.name}, {score_words(best)}), another channel carrying '
              f'{found.game}')
    if best.id in other_language:
        detail += (' - its latest health check measured another language than the one chosen in Settings, and no '
                   'working channel in it could be used')
    if best.id in found.ahead:
        detail += f' - {NOTE_PASSED_BEFORE_START}'
    if took_streaking:
        detail += (' - it is failing its health checks, but no other channel carrying the game '
                   'is left')
    if tried_last(best):
        kept = {ch.id for ch in members}
        detail += (f' - you set it to be tried last, and no other channel still recording at {format_label(pin)}, '
                   'the format this recording started in, could be used'
                   if any(ch.id not in kept and not tried_last(ch) for ch in any_format) else
                   ' - you set it to be tried last, and no other channel carrying the game could be used')
    if best.id in like:
        detail += f' - {NOTE_LIKE_LAST_RESORT}'
    if best.id in kept_off:
        detail += f' - {NOTE_KEPT_OFF_LAST_RESORT}'
    if quality.passed:
        detail += (f' - passed over {counted(len(quality.passed), "channel")} measured in another format '
                   f"than {quality.format_words()}, the league's recording quality ({choice.label})")
    elif quality.override:
        detail += (f" - no channel left is in {quality.format_words()}, the league's recording quality "
                   f'({choice.label}), so it takes the best of them')
    if pin_override:
        detail += (f' - no channel carrying the game is still recording at {format_label(pin)}, '
                   f'so this recording changes format part-way through rather than stopping here')
    if no_seat:
        detail += (' - passed over for no free connection: '
                   + ', '.join(f'"{ch.name}" ({ch.account.name})' for ch in no_seat[:3])
                   + (f' and {len(no_seat) - 3} more' if len(no_seat) > 3 else ''))
    if skipped_blocked:
        detail += (' - skipped on a blocked account: '
                   + ', '.join(f'"{ch.name}" ({ch.account.name})'
                               for ch in skipped_blocked[:3])
                   + (f' and {len(skipped_blocked) - 3} more' if len(skipped_blocked) > 3 else ''))
    if no_picture:
        detail += (f' - passed over {counted(len(no_picture), "channel")} whose latest health check found '
                   'no picture')
    if dead_copies:
        detail += (f' - passed over {counted(len(dead_copies), "channel")} that '
                   f'{"is" if len(dead_copies) == 1 else "are"} the stream that just failed, '
                   f'on another account')
    log.warning('Recording %d: %s', recording_id, detail)

    @retry_on_locked()
    def _switch_to_game_channel_and_commit():
        r = db.session.get(Recording, recording_id)
        snapshot = {'total_stall_count': r.total_stall_count or 0,
                    'total_restart_count': r.total_restart_count or 0,
                    'consecutive_failures_peak': r.consecutive_failures_peak or 0,
                    'total_downtime_seconds': r.total_downtime_seconds or 0}
        r.channel_id = best.id
        r.url = normalize_url(best.stream_url, best.account)
        r.consecutive_failures = 0
        add_recording_event(recording_id, GROUP_FAILOVER, detail=detail,
                            extra={'group_id': r.group_id, 'reason': reason,
                                   'game_event_id': found.event.id,
                                   'game_tsdb_id': found.event.tsdb_id,
                                   'from_channel_id': old_channel.id if old_channel else None,
                                   'to_channel_id': best.id,
                                   'to_effective_score': effective_score(best),
                                   'took_streaking': took_streaking,
                                   'format_pin': list(pin) if pin else None,
                                   'pin_override': pin_override,
                                   'quality': quality.extra(),
                                   'demoted': False, 'block_move': False, 'manual': False,
                                   'skipped_no_seat_channel_ids': [ch.id for ch in no_seat],
                                   'skipped_blocked_channel_ids': [
                                       ch.id for ch in skipped_blocked],
                                   'skipped_dead_stream_channel_ids': [
                                       ch.id for ch in dead_copies],
                                   # Through the channel just left, before the reset above, so
                                   # the terminal observation scores the last channel on its own
                                   # share (health_score._final_member_success_quality).
                                   'counters_at_failover': snapshot})
        db.session.commit()

    _switch_to_game_channel_and_commit()
    if old_channel is not None and score_departure:
        from .database import SCOPE_UNCONFIRMED
        from .health_score import apply_failover_health_observation
        scored = apply_failover_health_observation(app, old_channel.id, recording_id,
                                                   reason=reason,
                                                   stderr_tail=departure_stderr(state),
                                                   scope=scope)
        if rec.group_id is None and scored is not None and scored.scope == SCOPE_UNCONFIRMED:
            # The game's next channel may be this stream on another account, and what
            # happens there answers this departure too.
            state.unconfirmed_left.setdefault(row_key(old_channel), []).append(
                (old_channel.account_id, scored.event_id))
    ev.publish(recording_id, GROUP_FAILOVER, {
        'group_id': rec.group_id,
        'from_channel': old_name,
        'to_channel': best.name,
        'reason': reason,
        'demoted': False,
        'manual': False,
        'game': found.game,
    })
    return True


def _preempt_sync_for_recording(recording_id: int, account_id: int):
    """Cancel an in-flight sync on this account (DESIGN-concurrency.md 5.3, gap G11).

    A sync's HTTP fetch can count against the account's provider connection limit, and
    recordings always win. Deliberately unconditional rather than gated on the slot
    acquire failing: sync holds no connection slot, so a successful acquire proves
    nothing about a sync being in flight.

    Never waits on the sync thread - the stop event makes it abandon promptly, and a
    recording must not block on anything. The cancelled sync self-heals at its next
    interval fire.
    """
    from .database import Account, ACCOUNT_STATUS_SYNCING
    account = db.session.get(Account, account_id)
    if account is None or account.status != ACCOUNT_STATUS_SYNCING:
        return

    from .accounts import cancel_sync
    result = cancel_sync(account_id, reason='Cancelled - a recording needed this account')
    if result == 'cancelled':
        log.warning('Recording %d: cancelled in-flight sync on account %d (%s) - recordings win',
                    recording_id, account_id, account.name)
    else:
        # 'reset': SYNCING status with no live thread, i.e. stale state from a crash.
        # Nothing to preempt; the next sync clears it.
        log.info('Recording %d: account %d (%s) was marked SYNCING with no live sync thread',
                 recording_id, account_id, account.name)


def _try_acquire_slot_with_preemption(app, recording_id: int, account_id: int,
                                      acquire=None, channel_id: Optional[int] = None) -> bool:
    """Acquire a connection slot on account_id for this recording, or return False.

    `acquire` is the one call that registers the seat, tried once before any preemption
    and once after each; the default is a plain try_acquire on `account_id`. A failover
    passes connection_limits.move_seat so the seat it already holds on the old account is
    given up in the same step the new one is taken (dev/changelog/1242).

    Recordings still always win over the actors that do not hold a stream open on the
    user's behalf: an in-flight sync on this account is canceled, and an IPTV player on
    the output feed, then a live preview, then a running channel test are preempted so
    the recording can take the slot, in that order. What this will NOT do
    is exceed the account's limit. When every slot is held by another *recording*, it
    returns False and the caller waits for one to free
    (dev/docs/DESIGN-concurrency.md 1 doctrine 1, amended - dev/changelog/854).

    The limit is a provider-side ceiling, so crossing it risks the whole account rather
    than this one recording: a provider that throttles or bans over concurrent-connection
    abuse takes down every channel on it, including the recording already running
    legitimately. That is the clause CLAUDE.md principle 2 already carried - complete the
    recording, "never by hammering a provider hard enough to risk the account".

    An IPTV player it cuts off that can play from another channel (a group, a sports channel)
    is moved there rather than ended - but only once this returns, whatever it returns: the
    recording takes the seat first and never waits on the move, and a move can never take back a
    seat being freed for the recording (output_feed.move_preempted, dev/changelog/1642).

    `channel_id` is the provider channel row the recording is about to capture on that seat.
    The IPTV players watching that very row are neither ended nor moved: their connection's
    ffmpeg stops, and they carry on from the recording's file once it is being written
    (output_feed.preempt_for_account, dev/docs/DESIGN-shared-connection.md 9). That too happens
    after this returns, on the relay's own thread, and nothing here waits for it.
    """
    movers = []
    try:
        return _acquire_with_preemption(app, recording_id, account_id, acquire, movers, channel_id)
    finally:
        if movers:
            from . import output_feed
            output_feed.move_preempted(app, movers, recording_id)


#: The most viewers one acquire takes a seat from before it moves on to previews and tests.
_MAX_VIEWER_CUTS = 32


def _acquire_with_preemption(app, recording_id: int, account_id: int, acquire, movers: list,
                             channel_id: Optional[int] = None) -> bool:
    _preempt_sync_for_recording(recording_id, account_id)

    from . import connection_limits as connlim
    if acquire is None:
        def acquire():
            return connlim.try_acquire(account_id, 'recording', recording_id)
    if acquire():
        return True
    # Every host or login on the account turned off: its usable limit is 0, so cutting off what
    # it still has running would free nothing - and a stream already running keeps going when
    # a switch goes off (dev/changelog/1670).
    from .account_links import unusable_reasons
    if account_id in unusable_reasons([account_id]):
        return False
    # An IPTV player on the output feed yields first of all: it is entertainment that resumes
    # on its own, below the operator's own look and the measurement feeding the health
    # score (DESIGN-output-feed.md 4.4). The viewer is told why - the session ends by name
    # and an alert names this recording.
    #
    # One at a time, the readiest to give way first (a picture-in-picture channel's small
    # picture before a play a TV would lose its picture without), and no more once the
    # recording is seated: a recording that needs one connection cuts one viewer
    # (DESIGN-pip-channels.md 8.2). The bound is for a player that keeps retaking a seat.
    from . import output_feed
    for _ in range(_MAX_VIEWER_CUTS):
        viewers = connlim.preempt_viewers_for_slot(account_id, at_most=1)
        if not viewers:
            break
        for holder_account_id in dict.fromkeys(a for _, a in viewers):
            output_feed.preempt_for_account(app, holder_account_id, recording_id, movers=movers,
                                            channel_id=channel_id)
            log.warning('Recording %d: preempted an IPTV player on account %d%s',
                        recording_id, holder_account_id,
                        '' if holder_account_id == account_id
                        else f' (sharing a login with account {account_id})')
        if acquire():
            return True
    # A live preview yields next: someone looking at a channel is worth less than a
    # measurement feeding its health score, and far less than the recording itself.
    # Both strips follow the POOL, not the account: a login shared across accounts is one
    # seat set, so the preview or test holding its seat may have come through the sibling
    # account, and the kill is routed to the account it came through (dev/changelog/1243).
    previews = connlim.preempt_previews_for_slot(account_id)
    if previews:
        from . import preview
        for holder_account_id in dict.fromkeys(a for _, a in previews):
            preview.preempt_for_account(holder_account_id)
            log.warning('Recording %d: preempted a live preview on account %d%s',
                        recording_id, holder_account_id,
                        '' if holder_account_id == account_id
                        else f' (sharing a login with account {account_id})')
        if acquire():
            return True
    for _channel_id, holder_account_id in connlim.preempt_tests_for_slot(account_id):
        from . import channel_tester
        channel_tester.kill_active_test_for_account(app, holder_account_id)
        log.warning('Recording %d: preempted a running channel test on account %d%s',
                    recording_id, holder_account_id,
                    '' if holder_account_id == account_id
                    else f' (sharing a login with account {account_id})')
    return acquire()


def _earlier_waiter_for_slot(recording_id: int, account_id: int, start_time: datetime):
    """The recording that has been waiting longer than this one for a slot on account_id.

    Fairness for the wait loop: without an ordering rule, whichever waiter happens to
    poll first when a slot frees takes it, and the recording that has been waiting
    longest can be starved indefinitely by later arrivals. A waiter is a SCHEDULED
    recording on this account whose own start time has passed and whose window is still
    open - i.e. its start job has fired at least once and deferred. Ordered on
    (start_time, id) so two recordings scheduled for the same instant still have a total
    order rather than each yielding to the other forever.

    Bounded by construction: the recording ahead can only hold this one back until its
    own stop_time passes, at which point it stops matching.
    """
    now = datetime.utcnow()
    return (Recording.query
            .join(Channel, Recording.channel_id == Channel.id)
            .filter(Channel.account_id == account_id,
                    Recording.status == REC_STATUS_SCHEDULED,
                    Recording.id != recording_id,
                    Recording.start_time <= now,
                    Recording.stop_time > now,
                    db.or_(Recording.start_time < start_time,
                           db.and_(Recording.start_time == start_time,
                                   Recording.id < recording_id)))
            .order_by(Recording.start_time, Recording.id)
            .first())


def _account_label(account_id: int) -> str:
    from .database import Account
    account = db.session.get(Account, account_id)
    return account.name if account else f'#{account_id}'


def _slot_wait_for(account_id: int, waiting_on=None) -> str:
    """The short form of _slot_wait_reason below, completing "waiting for ..." on a list
    row, where the full sentence has no room. The event and the alert keep the long one."""
    phrase = f'a connection slot on "{_account_label(account_id)}"'
    if waiting_on is not None:
        phrase += f', behind "{waiting_on.name}"'
    return phrase


def _slot_wait_reason(account_id: int, waiting_on=None) -> str:
    """Plain-language why-this-recording-is-waiting, shared by every surface that says so.

    Written once here rather than at each site so the event, the alert and the log line
    cannot drift into describing the wait three different ways.
    """
    account_name = _account_label(account_id)
    if waiting_on is not None:
        return (f'recording "{waiting_on.name}" (#{waiting_on.id}) has been waiting longer '
                f'for a connection slot on account "{account_name}"')
    # Connections the IPTV output keeps for players are never a recording's, so a wait they
    # cause says so rather than blaming another recording (DESIGN-output-feed.md 5.3, 5.5).
    from .output_feed import held_seats_now
    held = held_seats_now([account_id]).get(account_id, 0)
    if held:
        return (f'every connection on account "{account_name}" that recordings may use is taken: '
                f'{counted(held, "connection")} {"is" if held == 1 else "are"} left alone for IPTV '
                f'players ("Recordings leave alone" on the IPTV Output page)')
    return (f'every connection slot on account "{account_name}" is in use by another '
            f'recording')


def _note_slot_wait_once(recording_id: int, account_id: int, why: str, waiting_on=None,
                         move_note=None):
    """Write the deferral event and its alert the FIRST time this recording waits.

    The wait re-enters every SLOT_WAIT_POLL_SECONDS, so writing these per attempt would
    bury the recording's real history under identical rows. Keyed on the reason rather
    than the event type alone: a recording can legitimately defer once for a conversion
    collision and once for a connection slot, and both facts are worth having.
    """
    already = [e for e in RecordingEvent.query.filter_by(
        recording_id=recording_id, event_type=RECORDING_START_DEFERRED).all()
        if 'connection_limit' in (e.extra_data or '')]
    if already:
        return

    @retry_on_locked()
    def _mark_slot_deferred_and_commit():
        add_recording_event(
            recording_id, RECORDING_START_DEFERRED,
            detail=(f'Start deferred: {why}. Waiting for a slot rather than exceeding the '
                    f'account\'s connection limit - will start as soon as one frees, if '
                    f'this recording\'s window is still open.'
                    + (f' {move_note}' if move_note else '')),
            extra={'kind': 'connection_limit', 'account_id': account_id,
                   'waiting_on_recording_id': waiting_on.id if waiting_on else None,
                   'move_note': move_note})
        db.session.commit()

    _mark_slot_deferred_and_commit()
    rec = db.session.get(Recording, recording_id)
    rec_name = rec.name if rec else f'#{recording_id}'
    from .alerts import create_alert
    create_alert(
        'RECORDING_WAITING_FOR_CONNECTION_SLOT',
        f'Recording waiting for a connection slot: {rec_name}',
        body=(f'Recording "{rec_name}" (#{recording_id}) has not started because {why}. It '
              f'will start as soon as a slot frees, provided its own scheduled window has '
              f'not ended by then. Nothing is being recorded in the meantime.'),
        source=f'account:{account_id}:slot-wait',
        recording_id=recording_id,
    )


def _note_start_deferred(recording_id: int, waiting_for: str) -> None:
    """Record on the row that this SCHEDULED recording's start is being held, and for what.

    The one writer that sets Recording.start_deferred_since/_for; end_capture_wait() below
    is the one that clears them. `since` is stamped on the first deferral of a wait and
    never moved, so the row can say how long it has really been waiting; `waiting_for` is
    rewritten when the reason changes mid-wait (a slot waiter that then meets a live
    conversion). Commits only when something changes - the wait re-enters every poll, and
    a commit per poll would be a write per recording every 30 seconds for nothing.

    Written only while the row is still SCHEDULED, checked inside the retried unit: a
    cancel that committed first has already ended the wait, and stamping the row after it
    would leave a cancelled recording claiming to wait (dev/changelog/1141).
    """
    @retry_on_locked()
    def _stamp_and_commit():
        r = db.session.get(Recording, recording_id)
        if r is None or r.status != REC_STATUS_SCHEDULED:
            return
        if r.start_deferred_since is not None and r.start_deferred_for == waiting_for:
            return
        if r.start_deferred_since is None:
            r.start_deferred_since = datetime.utcnow()
        r.start_deferred_for = waiting_for
        db.session.commit()

    _stamp_and_commit()


def end_capture_wait(recording_id: int):
    """Everything that says this recording is waiting to capture comes down with the wait.

    Two facts, one exit. The standing RECORDING_WAITING_FOR_CONNECTION_SLOT alert (the
    other half of _note_slot_wait_once above) describes a condition that is still true
    while the row stands, so the Alerts page lists it under "Active alerts" and offers no
    Dismiss (dev/changelog/933); and the row's start_deferred_since/_for pair is what the
    Recordings list and the Dashboard read to say what a late start is waiting for
    (dev/changelog/1141). Both are promises that only hold if EVERY way out of the wait
    clears them, not just the one where the recording starts - which is why they share
    this one function rather than each keeping its own list of call sites.

    The alert is keyed on the recording id rather than the (type, source) pair: the source
    names the account, and a second recording still queued on that same account has to
    keep its own row. A no-op when nothing stands, so it is safe on the paths that never
    waited at all - which is most of them, and is why it sits beside
    dismiss_recording_failing_alerts at each site rather than behind a "did this one wait"
    test of its own. Call it after the caller's own commit, never inside it.
    """
    @retry_on_locked()
    def _clear_deferral_and_commit():
        r = db.session.get(Recording, recording_id)
        if r is None or (r.start_deferred_since is None and r.start_deferred_for is None):
            return
        r.start_deferred_since = None
        r.start_deferred_for = None
        db.session.commit()

    _clear_deferral_and_commit()
    from .alerts import dismiss_open_alerts_for_recording
    dismiss_open_alerts_for_recording(
        recording_id, 'RECORDING_WAITING_FOR_CONNECTION_SLOT')


#: How many channels with the same program a start tries to take a seat on before it waits.
MAX_START_MOVE_TRIES = 6


class StartMove(NamedTuple):
    """What _move_off_full_account() did. `account_id` is the account the recording now holds
    a seat on, when it moved. `note` is why it did not. `lost` means another start of the same
    recording (or a cancel or an edit) changed the row first: this start stops, and neither
    waits nor writes anything on a recording that is no longer its own."""
    account_id: Optional[int] = None
    note: Optional[str] = None
    lost: bool = False


def _move_off_full_account(app, recording_id: int, account_id: int) -> StartMove:
    """Move a SCHEDULED single-channel recording whose account has no connection free (full or
    blocked) to another channel with the same program, holding a seat there. Returns the
    account it moved to, or why it did not move - the start then waits as before and its
    deferral event says why (app/seat_moves.py, dev/changelog/1611). A group recording returns
    an empty StartMove: its member choice above already looked for a free account.

    Asked again on every retry of a waiting start, so a seat that frees on another account later
    is taken then. The seat is taken BEFORE the row is rewritten - taking it is the in-memory
    side effect retry_on_locked must never repeat - and given back if the write fails, so a
    seat is never held for a recording still pointing at the full account. The write happens
    only while the row is still SCHEDULED on the channel the move was decided from: two starts
    of one recording can run at once (an overdue job beside the startup sweep, dev/changelog/987),
    and the one that loses must not repoint a row the other is already capturing. The loser
    does not release either: the seat is the one the winner holds (_settle_shared_seat)."""
    from . import seat_moves
    from .accounts import normalize_url
    rec = db.session.get(Recording, recording_id)
    if rec is None or rec.group_id is not None or rec.channel is None:
        return StartMove()
    cfg = load_config()
    level, allowed = seat_moves.move_source(cfg, rec.profile, rec)
    if not allowed:
        return StartMove(note=seat_moves.note_turned_off(level))
    if not seat_moves.has_program(rec):
        return StartMove(note=seat_moves.NOTE_NO_LISTING)
    old = rec.channel
    old_id, old_name = old.id, old.name
    old_account = old.account.name if old.account else f'account {account_id}'
    for ch, tier in seat_moves.start_candidates(rec, account_id, cfg)[:MAX_START_MOVE_TRIES]:
        if not _try_acquire_slot_with_preemption(app, recording_id, ch.account_id, channel_id=ch.id):
            continue
        new_id, new_name, new_account_id = ch.id, ch.name, ch.account_id
        new_account = ch.account.name if ch.account else f'account {new_account_id}'
        new_url = normalize_url(ch.stream_url, ch.account, cfg)
        setting = {seat_moves.LEVEL_RECORDING: 'this recording is set to move',
                   seat_moves.LEVEL_PROFILE: 'its profile is set to move',
                   seat_moves.LEVEL_GLOBAL: 'the global setting is to move'}[level]
        detail = (f'Moved from "{old_name}" ({old_account}) to "{new_name}" ({new_account}): '
                  f'{old_account} had no connection free when the recording started, and '
                  f'"{new_name}" shows the same program on an account with one free. Chosen '
                  f'because {seat_moves.TIER_WORDS[tier]}; {setting} when the account is full.')

        return _write_start_move(
            recording_id, old_id, ch, new_url, RECORDING_MOVED_FOR_CONNECTION, detail,
            {'from_channel_id': old_id, 'from_account_id': account_id,
             'to_channel_id': new_id, 'to_account_id': new_account_id,
             'health_tier': tier, 'setting_level': level})
    return StartMove(note=seat_moves.NOTE_NONE_FREE)


def _write_start_move(recording_id: int, old_id: int, ch, new_url: str, event_type: str,
                      detail: str, extra: dict, statuses=(REC_STATUS_SCHEDULED,)) -> StartMove:
    """Repoint a recording that is not capturing from channel `old_id` to `ch`, whose
    account's seat the caller already holds for it, and write the event that says so. The
    write tail of every move made before a capture is launched.

    A conditional UPDATE, as _claim_status_row is and for its reason: two starts that both
    read the row on the old channel would both write, each to the channel it picked, and
    neither would learn it lost. `statuses` are the ones the row may be in: SCHEDULED for a
    start, the window-open ones for a resume. A write that raises decided nothing, so the seat
    goes where the row is (_settle_shared_seat) and the error is raised on."""
    new_account_id, new_id, new_name = ch.account_id, ch.id, ch.name

    @retry_on_locked()
    def _move_and_commit():
        moved_rows = Recording.query.filter(
            Recording.id == recording_id,
            Recording.status.in_(statuses),
            Recording.channel_id == old_id,
        ).update({Recording.channel_id: new_id, Recording.url: new_url,
                  # provider-channel-write-ok: the recording's pointer follows its row
                  Recording.provider_channel_id: ch.provider_channel_id},
                 synchronize_session='fetch')
        if not moved_rows:
            db.session.rollback()
            return False
        add_recording_event(recording_id, event_type, detail=detail, extra=extra)
        db.session.commit()
        return True

    try:
        moved = _move_and_commit()
    except Exception:
        # A settle that cannot read the row leaves the seat rather than strip one a winner
        # may hold; the scheduler's retry of this start finds it.
        try:
            db.session.rollback()
            _settle_shared_seat(recording_id, new_account_id, scheduled_counts=True)
        except SQLAlchemyError:
            log.warning('Recording %d: could not settle its seat after a move that '
                        'raised', recording_id, exc_info=True,
                        extra={'recording_id': recording_id})
            db.session.rollback()
        raise
    if not moved:
        _settle_shared_seat(recording_id, new_account_id, scheduled_counts=True)
        log.info('Recording %d: not moved to "%s" - another start already moved or claimed '
                 'it, so this start stops', recording_id, new_name,
                 extra={'recording_id': recording_id})
        return StartMove(lost=True)
    log.info('Recording %d: %s', recording_id, detail, extra={'recording_id': recording_id})
    return StartMove(account_id=new_account_id)


def _recover_carrier(recording_id: int) -> None:
    """Give a scheduled single-channel recording whose channel row is gone a row again: the
    best-scored row of its provider channel that a provider still lists
    (recording_copies.target_of()). With none, the recording is left as it is, its timeline
    says no account lists the channel, once, and the start waits (_defer_start_not_carried()). Takes no seat and asks about none: the
    start's own acquire follows, and an account that cannot carry the row is the copy
    move's to answer, as for any recording."""
    from . import recording_copies
    from .accounts import normalize_url
    from sqlalchemy import select
    from .duplicate_streams import effective_health, missing_expr
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return
    stream = recording_copies.target_of(rec)
    if stream is None:
        return
    cfg = load_config()
    row = db.session.execute(
        select(Channel).where(Channel.provider_channel_id == stream, ~missing_expr(cfg))
        .order_by(effective_health().desc(), Channel.id.asc()).limit(1)).scalar()
    new_id = row.id if row is not None else None
    new_url = normalize_url(row.stream_url, row.account, cfg) if row is not None else None
    if row is not None:
        account = row.account.name if row.account else f'account {row.account_id}'
        detail = (f'The channel row this recording was scheduled on was deleted. It is '
                  f'recording the same stream through account "{account}" ("{row.name}").')
        extra = {'to_channel_id': row.id, 'to_account_id': row.account_id,
                 'reason': 'row_deleted'}
    else:
        detail = ('None of your accounts lists this channel right now, so no account\'s row of it '
                  'is left and there is nothing to open.')
        extra = {'kind': 'no_carrier', 'provider_channel_id': stream}

    @retry_on_locked()
    def _write_and_commit():
        if new_id is not None:
            moved = Recording.query.filter(
                Recording.id == recording_id, Recording.status == REC_STATUS_SCHEDULED,
            ).update({Recording.channel_id: new_id, Recording.url: new_url,
                      # provider-channel-write-ok: the recording's pointer follows its row
                      Recording.provider_channel_id: stream},
                     synchronize_session='fetch')
            if not moved:
                db.session.rollback()
                return
        elif RecordingEvent.query.filter_by(recording_id=recording_id, event_type=DIAGNOSTICS,
                                            detail=detail).first():
            # Said once: a start that waits for a seat comes back here every time.
            db.session.rollback()
            return
        add_recording_event(recording_id,
                            RECORDING_MOVED_TO_COPY if new_id is not None else DIAGNOSTICS,
                            detail=detail, extra=extra)
        db.session.commit()

    _write_and_commit()
    log.info('Recording %d: %s', recording_id, detail, extra={'recording_id': recording_id})


def _start_on_better_carrier(app, recording_id: int, account_id: int,
                             kept_off=frozenset()) -> StartMove:
    """Start a single-channel recording on another account's row of its stream when that row
    is strictly better than the one it is on and has a seat nobody gives up, asked only
    while its own account could carry it (recording_copies.start_target(), the answer the
    pre-record check reads; an account that cannot is the copy move's, which says why). Returns the account whose seat it now holds, or an empty StartMove:
    the start then goes on with its own row, and every fallback it has stays as it was. The
    seat is taken before the row is rewritten and settled if the write loses
    (_write_start_move)."""
    from . import recording_copies
    from .accounts import normalize_url
    rec = db.session.get(Recording, recording_id)
    if rec is None or rec.channel is None:
        return StartMove()
    cfg = load_config()
    old = rec.channel
    from . import connection_limits as connlim
    # `kept_off` (recording_copies.kept_off_for()) is never the better carrier.
    target = recording_copies.start_target(old, recording_id, cfg, kept_off=kept_off)
    better = target.channel
    # A plain acquire: a better score is never worth a seat somebody else holds, so a seat
    # taken since start_target() read it leaves the recording on its own row.
    if not target.better or not connlim.try_acquire(better.account_id, 'recording',
                                                    recording_id):
        return StartMove()
    old_account = old.account.name if old.account else f'account {account_id}'
    new_account = better.account.name if better.account else f'account {better.account_id}'
    detail = (f'Recording through account "{new_account}" ("{better.name}") instead of '
              f'"{old.name}" on "{old_account}": its health score there is higher. Both are '
              f'the same provider stream, so what is recorded does not change.')
    return _write_start_move(
        recording_id, old.id, better, normalize_url(better.stream_url, better.account, cfg),
        RECORDING_MOVED_TO_COPY, detail,
        {'from_channel_id': old.id, 'from_account_id': account_id,
         'to_channel_id': better.id, 'to_account_id': better.account_id,
         'reason': 'better_carrier'})


def _cannot_carry_reason(account_id: int) -> str:
    """Why a recording cannot have a connection on `account_id` right now, in the words its
    wait would use: a block, every host or login turned off, or no connection free."""
    from .account_blocks import describe, free_at
    from .account_links import unusable_reason
    label = _account_label(account_id)
    block_until = free_at(account_id, datetime.utcnow())
    if block_until is not None:
        return describe(label, block_until)
    return unusable_reason(account_id, label) or _slot_wait_reason(account_id)


#: Said in a start's wait when its stream has copies and none could take it.
NOTE_NO_COPY_FREE = ('No other account that carries the same stream could take it '
                     'either.')


def _note_kept_off_start(recording_id: int, channel_id: int) -> None:
    """Say, once, that a recording starts on `channel_id`, a row a "this copy only" answer
    keeps off its game, because no other account's row could take it. Called with the seat
    on that row's account held. A start that waits re-enters, so the event is written only
    when the recording does not already carry it."""
    rec = db.session.get(Recording, recording_id)
    if rec is None or rec.channel is None or rec.channel_id != channel_id:
        return
    ch = rec.channel
    account = ch.account.name if ch.account else f'account {ch.account_id}'
    detail = (f'Recording from "{ch.name}" on account "{account}": {NOTE_KEPT_OFF_LAST_RESORT}. '
              f'No other account that carries the same stream could take it.')
    if RecordingEvent.query.filter_by(recording_id=recording_id, event_type=DIAGNOSTICS,
                                      detail=detail).first() is not None:
        return

    @retry_on_locked()
    def _write_and_commit():
        add_recording_event(recording_id, DIAGNOSTICS, detail=detail,
                            extra={'kind': 'kept_off_last_resort', 'channel_id': ch.id,
                                   'account_id': ch.account_id})
        db.session.commit()

    _write_and_commit()
    log.warning('Recording %d: %s', recording_id, detail, extra={'recording_id': recording_id})


def _move_to_stream_copy(app, recording_id: int, account_id: int,
                         statuses=(REC_STATUS_SCHEDULED,), kept_off=frozenset(),
                         free_only: bool = False, last_resort: bool = False) -> StartMove:
    """Move a recording that is not capturing, and whose account cannot carry
    it (full, blocked, switched off, its logins refused), to another account's copy of the
    same provider stream, holding a seat there (app/recording_copies.py,
    DESIGN-provider-streams.md 7.1). Returns the account it moved to, or why it did not.

    A group recording that is starting returns an empty StartMove: its start has just
    chosen among its members and their copies (_pick_group_start), and re-enters to choose
    again. One that is resuming (a retry, an unpause) may come back on another row of the
    stream it is on that its group may record from (recording_copies.group_allows).

    Asked before the move to another channel with the same program (_move_off_full_account):
    a copy is the same stream, where a same-program channel is another feed the guide says
    carries the same thing. Not gated by `move_when_account_full`, which is about ending up
    on a different channel. The seat is taken before the row is rewritten and given back if
    the write fails, exactly as that move does (_write_start_move).

    `kept_off` (recording_copies.kept_off_for()) are rows a "this copy only" answer keeps
    off the recording's game: passed over, and the reason given when the row moved off is
    one of them. `free_only` takes only a seat nobody gives up, for a recording whose own
    account could carry it. `last_resort` is for one whose account cannot: when no other
    row could take it, a kept-off row is tried before the recording waits, and the event
    says so."""
    from . import recording_copies
    from .accounts import normalize_url
    rec = db.session.get(Recording, recording_id)
    if rec is None or rec.channel is None:
        return StartMove()
    group = rec.group if rec.group_id is not None else None
    if group is not None and REC_STATUS_SCHEDULED in statuses:
        return StartMove()
    cfg = load_config()
    old = rec.channel
    from .duplicate_streams import playable_copies, row_key
    elsewhere = any(c.account_id != old.account_id for c in playable_copies(old, cfg))
    if not elsewhere:
        return StartMove()
    allows = recording_copies.group_allows(group)
    seated = recording_copies.for_start(old, recording_id, cfg, kept_off=kept_off)
    copies = [c for c in seated if allows(c)]
    # Tried after every other row, and only for a recording with nowhere else to start.
    spare = ([c for c in recording_copies.for_start(old, recording_id, cfg)
              if c.id in kept_off and allows(c)] if last_resort and kept_off else [])
    if seated and not copies and not spare:
        # Rows exist and none is this group's to use: the person's own switches, which
        # need no saying.
        return StartMove()
    old_id, old_name = old.id, old.name
    old_account = old.account.name if old.account else f'account {account_id}'
    why = (recording_copies.kept_off_why(old) if old_id in kept_off
           else _cannot_carry_reason(account_id))
    from . import connection_limits as connlim
    for ch in (copies + spare)[:MAX_START_MOVE_TRIES]:
        if free_only:
            if not connlim.try_acquire(ch.account_id, 'recording', recording_id):
                continue
        elif not _try_acquire_slot_with_preemption(app, recording_id, ch.account_id, channel_id=ch.id):
            continue
        new_account = ch.account.name if ch.account else f'account {ch.account_id}'
        detail = (f'Recording the same stream through account "{new_account}" ("{ch.name}") '
                  f'instead of "{old_name}" on "{old_account}": {why}. Both are the same '
                  f'provider stream, so what is recorded does not change.')
        if ch.id in kept_off:
            detail += f' About "{ch.name}": {NOTE_KEPT_OFF_LAST_RESORT}.'
        to_member = is_member(group, ch) if group is not None else None
        if to_member is False:
            detail += f' "{ch.name}" is not in the merged channel "{group.name}".'
        return _write_start_move(
            recording_id, old_id, ch, normalize_url(ch.stream_url, ch.account, cfg),
            RECORDING_MOVED_TO_COPY, detail,
            {'from_channel_id': old_id, 'from_account_id': account_id,
             'to_channel_id': ch.id, 'to_account_id': ch.account_id,
             'stream_key': row_key(old), 'why': why,
             'kept_off_last_resort': ch.id in kept_off,
             # False = a row of no member of the group; None for a recording outside one.
             'to_member': to_member},
            statuses=statuses)
    return StartMove(note=NOTE_NO_COPY_FREE)


def _fail_never_started(recording_id: int, now, failure_reason: str, detail: str) -> bool:
    """End a SCHEDULED recording that waited out its whole window: FAILED with
    `failure_reason`, one RECORDING_FAILED event saying `detail`, its failing-health alerts
    dismissed and its wait ended. False, with nothing written, when another start or a cancel
    changed the row first. The caller logs why and raises any alert of its own."""
    @retry_on_locked()
    def _fail_and_commit():
        r = db.session.get(Recording, recording_id, populate_existing=True)
        if r is None or r.status != REC_STATUS_SCHEDULED:
            db.session.rollback()
            return False
        r.status = REC_STATUS_FAILED
        r.completed_at = now
        r.failure_reason = failure_reason
        add_recording_event(recording_id, RECORDING_FAILED, detail=detail)
        db.session.commit()
        return True

    if not _fail_and_commit():
        log.info('Recording %d: not failed for its wait - another start or a cancel '
                 'changed it first', recording_id, extra={'recording_id': recording_id})
        return False
    from .health_score import dismiss_recording_failing_alerts
    dismiss_recording_failing_alerts(recording_id)
    # The wait is over, badly: leaving "waiting for a slot" standing beside the failure would
    # claim a recording is still queued when it has already given up.
    end_capture_wait(recording_id)
    return True


def _defer_start_for_slot(app, recording_id: int, account_id: int, waiting_on=None,
                          move_note=None):
    """Hold a SCHEDULED recording that cannot have a connection slot yet, or fail it loudly.

    Same shape as the mp4-conversion collision defer in start_recording, and for the same
    reason: re-arming the start job costs no thread and no new status, and each retry
    re-enters start_recording from the top so the group member, the handoff check and the
    slot acquire are all re-decided against current state rather than replayed.

    `waiting_on` is the recording ahead of this one in the queue, when the wait is the
    fairness yield rather than a full account. `move_note` is why the start did not move to
    another channel (_move_off_full_account), said in the first deferral event.
    """
    now = datetime.utcnow()
    rec = db.session.get(Recording, recording_id, populate_existing=True)
    if rec is None:
        return
    if rec.status != REC_STATUS_SCHEDULED:
        # Another start of this recording claimed it, or a cancel landed: a wait note, a
        # waiting alert or a re-armed start on such a row would describe a recording that is
        # running or over.
        log.info('Recording %d: not deferring its start - the row is %s now', recording_id,
                 rec.status, extra={'recording_id': recording_id})
        return
    if waiting_on is None:
        from .account_blocks import free_at
        block_until = free_at(account_id, now)
        if block_until is not None:
            _defer_start_for_block(rec, account_id, block_until, now, move_note)
            return
        from .account_links import unusable_reason
        off = unusable_reason(account_id, _account_label(account_id))
        if off is not None:
            _defer_start_switched_off(rec, account_id, off, now, move_note)
            return
    why = _slot_wait_reason(account_id, waiting_on)

    if rec.stop_time <= now:
        log.error('Recording "%s" (#%d): %s, and this recording\'s own stop time passed '
                  'while it waited - giving up', rec.name, recording_id, why,
                  extra={'recording_id': recording_id, 'already_alerted': True})

        if not _fail_never_started(
            recording_id, now, FAILURE_CONNECTION_SLOT_TIMEOUT,
            f'Never started: {why}, so starting would have exceeded the '
            f'account\'s connection limit. Waited for a free slot instead, and '
            f'this recording\'s own window ended first'):
            return
        from .alerts import create_alert
        create_alert(
            'RECORDING_FAILED_CONNECTION_LIMIT',
            f'Recording failed: {rec.name}',
            body=(f'Recording "{rec.name}" (#{recording_id}) never started: {why}. It waited '
                  f'for a slot rather than opening a connection the account is not entitled '
                  f'to, and its own scheduled window ended first.'),
            source='recorder', recording_id=recording_id,
        )
        return

    _note_slot_wait_once(recording_id, account_id, why, waiting_on, move_note)
    _note_start_deferred(recording_id, _slot_wait_for(account_id, waiting_on))
    log.info('Recording %d: deferring start - %s', recording_id, why)
    from .scheduler import reschedule_recording_start
    reschedule_recording_start(
        recording_id, now + timedelta(seconds=SLOT_WAIT_POLL_SECONDS))


#: The longest a start waiting on a block sleeps before it re-asks. A block normally ends on
#: its own clock and the retry is armed for that moment, but a block set on a recording ends
#: early when that recording stops early, and nothing else re-arms the waiters then.
BLOCK_WAIT_MAX_POLL_SECONDS = 300


def _note_block_wait_once(recording_id: int, account_id: int, why: str, move_note=None):
    """The deferral event for a wait on a block, written once per account. No alert: the
    user set the block, so the recording waiting on it is a state they chose, shown on the
    recording, not a problem to raise (dev/changelog/1151)."""
    already = [e for e in RecordingEvent.query.filter_by(
        recording_id=recording_id, event_type=RECORDING_START_DEFERRED).all()
        if (e.extra_data or '') and json.loads(e.extra_data).get('kind') == 'account_block'
        and json.loads(e.extra_data).get('account_id') == account_id]
    if already:
        return

    @retry_on_locked()
    def _mark_block_deferred_and_commit():
        add_recording_event(
            recording_id, RECORDING_START_DEFERRED,
            detail=(f'Start deferred: {why}, and every account this recording could use is '
                    f'blocked. It starts as soon as a block ends and records what is left of '
                    f'its window.' + (f' {move_note}' if move_note else '')),
            extra={'kind': 'account_block', 'account_id': account_id, 'move_note': move_note})
        db.session.commit()

    _mark_block_deferred_and_commit()


def _defer_start_for_block(rec, account_id: int, block_until: datetime, now: datetime,
                           move_note=None):
    """The block-shaped half of _defer_start_for_slot: every account this SCHEDULED recording
    could start on is blocked by the user. It waits and records what is left once a block
    ends - labeled partial by the late start, like any other late start - or, when the block
    outlasts its window, it ends FAILED with its own reason naming the block."""
    from .account_blocks import describe
    recording_id = rec.id
    account_name = _account_label(account_id)
    why = describe(account_name, block_until)

    if rec.stop_time <= now:
        log.warning('Recording "%s" (#%d): never started - %s for the rest of its window',
                    rec.name, recording_id, why, extra={'recording_id': recording_id})

        _fail_never_started(
            recording_id, now, FAILURE_ACCOUNT_BLOCKED,
            f'Never started: {why}, and every account this recording could use '
            f'stayed blocked until its window ended. Nothing was captured.')
        return

    _note_block_wait_once(recording_id, account_id, why, move_note)
    _note_start_deferred(recording_id, f'the block on "{account_name}" to end')
    log.info('Recording %d: deferring start - %s', recording_id, why)
    retry_at = min(block_until, rec.stop_time,
                   now + timedelta(seconds=BLOCK_WAIT_MAX_POLL_SECONDS))
    retry_at = max(retry_at, now + timedelta(seconds=SLOT_WAIT_POLL_SECONDS))
    from .scheduler import reschedule_recording_start
    reschedule_recording_start(recording_id, retry_at)


def _note_switched_off_once(recording_id: int, account_id: int, why: str, move_note=None):
    """The deferral event for a wait on a switch, written once per account. No alert, as for a
    block: the user turned every host or login on the account off, so the recording waiting
    is a state they chose, shown on the recording (dev/changelog/1670)."""
    already = [e for e in RecordingEvent.query.filter_by(
        recording_id=recording_id, event_type=RECORDING_START_DEFERRED).all()
        if (e.extra_data or '') and json.loads(e.extra_data).get('kind') == 'switched_off'
        and json.loads(e.extra_data).get('account_id') == account_id]
    if already:
        return

    @retry_on_locked()
    def _mark_switched_off_and_commit():
        add_recording_event(
            recording_id, RECORDING_START_DEFERRED,
            detail=(f'Waiting: {why}, so nothing on it can stream. It starts as soon as one '
                    f'is turned on and records what is left of its window.'
                    + (f' {move_note}' if move_note else '')),
            extra={'kind': 'switched_off', 'account_id': account_id, 'move_note': move_note})
        db.session.commit()

    _mark_switched_off_and_commit()


def _not_carried(rec) -> bool:
    """Whether the channel a recording is about to start on is on none of the subscriptions:
    its row holds the stored answer (Channel.stream_carried), and a recording whose row is
    gone asks its provider channel, which is carried by nobody when it is gone too. A
    recording of no provider channel (made on a typed address, or before channels were
    stored) is not judged. At most one query."""
    if rec.channel_id and rec.channel is not None:
        return rec.channel.stream_carried is False
    from . import recording_copies
    stream = recording_copies.target_of(rec)
    if stream is None:
        return False
    carried = db.session.query(ProviderChannel.carried).filter(
        ProviderChannel.id == stream).scalar()
    return carried is not True


def _defer_start_not_carried(rec, now: datetime) -> None:
    """A scheduled recording whose channel none of the subscriptions lists. It waits,
    re-asking every poll, and records what is left of its window from the first sync that
    lists the stream again; when none does before its window ends it ends FAILED with its
    own reason. The stream is never opened meanwhile: a login is taken to play what its
    account's sync lists, and a refusal of anything else can read as a refused login
    (DESIGN-provider-lineups.md 4.2, dev/changelog/2047). No alert: the wait is on the
    recording, and the channel says the same wherever it is listed."""
    recording_id = rec.id
    if rec.stop_time <= now:
        log.warning('Recording "%s" (#%d): never started - %s, for the whole of its window',
                    rec.name, recording_id, NOT_CARRIED_WORDS,
                    extra={'recording_id': recording_id})

        _fail_never_started(
            recording_id, now, FAILURE_NOT_CARRIED,
            f'Never started: {NOT_CARRIED_WORDS}, and none listed it before the '
            f'recording\'s window ended. A stream none of your accounts lists is '
            f'never opened. Nothing was captured.')
        return

    already = any((e.extra_data or '') and json.loads(e.extra_data).get('kind') == 'not_carried'
                  for e in RecordingEvent.query.filter_by(
                      recording_id=recording_id, event_type=RECORDING_START_DEFERRED).all())
    if not already:
        @retry_on_locked()
        def _mark_not_carried_and_commit():
            add_recording_event(
                recording_id, RECORDING_START_DEFERRED,
                detail=(f'Waiting: {NOT_CARRIED_WORDS}, so there is nothing to open. It '
                        f'starts as soon as a sync lists the channel again and records '
                        f'what is left of its window.'),
                extra={'kind': 'not_carried'})
            db.session.commit()

        _mark_not_carried_and_commit()
    _note_start_deferred(recording_id, 'one of your accounts to list its channel')
    log.info('Recording %d: deferring start - %s', recording_id, NOT_CARRIED_WORDS)
    from .scheduler import reschedule_recording_start
    reschedule_recording_start(recording_id, now + timedelta(seconds=SLOT_WAIT_POLL_SECONDS))


def _defer_start_switched_off(rec, account_id: int, why: str, now: datetime, move_note=None):
    """The switch-shaped half of _defer_start_for_slot: every host or every login on the account
    is turned off. It waits, re-asking every poll, and records what is left once one is turned
    on - or, when nothing is turned on before its window ends, it ends FAILED with its own
    reason naming the switch, never the connection limit (dev/changelog/1670)."""
    recording_id = rec.id
    if rec.stop_time <= now:
        log.warning('Recording "%s" (#%d): never started - %s for the rest of its window',
                    rec.name, recording_id, why, extra={'recording_id': recording_id})

        _fail_never_started(
            recording_id, now, FAILURE_SWITCHED_OFF,
            f'Never started: {why}, and none was turned on before its window '
            f'ended. Nothing was captured.')
        return

    _note_switched_off_once(recording_id, account_id, why, move_note)
    _note_start_deferred(recording_id, f'a host or login on "{_account_label(account_id)}" '
                                       f'to be turned on')
    log.info('Recording %d: deferring start - %s', recording_id, why)
    from .scheduler import reschedule_recording_start
    reschedule_recording_start(recording_id, now + timedelta(seconds=SLOT_WAIT_POLL_SECONDS))


def _defer_resume_for_slot(app, recording_id: int, account_id: int, move_note=None) -> None:
    """Hold a recording that is resuming (crash recovery, unpause, dead-stream retry) but
    cannot have a connection slot yet.

    Unlike the SCHEDULED path this writes no terminal state when the window has passed:
    the recording's own stop_<id> job fires at stop_time independently and concatenates
    whatever was already captured, which is the right answer for a recording that has
    segments on disk (principle 2 - salvage what exists). All this owes the user is to
    stop re-arming and say why. `move_note` is why the resume did not use another account's
    copy of the stream (_move_to_stream_copy), said in the first deferral event.
    """
    now = datetime.utcnow()
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return
    from .account_blocks import describe, free_at
    block_until = free_at(account_id, now)
    if block_until is not None:
        # Blocked by the user: the same wait, noted without an alert (see
        # _note_block_wait_once), and re-armed for when the block ends.
        why = describe(_account_label(account_id), block_until)
        _note_block_wait_once(recording_id, account_id, why, move_note)
        if rec.stop_time <= now:
            log.warning('Recording "%s" (#%d): %s and its window ended - not resuming; '
                        'whatever was already captured is finalized by its stop job',
                        rec.name, recording_id, why, extra={'recording_id': recording_id})
            end_capture_wait(recording_id)
            return
        log.info('Recording %d: deferring resume - %s', recording_id, why)
        from .scheduler import reschedule_recording_resume
        retry_at = min(block_until, rec.stop_time,
                       now + timedelta(seconds=BLOCK_WAIT_MAX_POLL_SECONDS))
        reschedule_recording_resume(
            recording_id, max(retry_at, now + timedelta(seconds=SLOT_WAIT_POLL_SECONDS)))
        return
    from .account_links import unusable_reason
    off = unusable_reason(account_id, _account_label(account_id))
    if off is not None:
        # Every host or login turned off: the same wait as a block's, noted without an alert;
        # whatever was already captured is the stop job's to finalize (dev/changelog/1670).
        _note_switched_off_once(recording_id, account_id, off, move_note)
        if rec.stop_time <= now:
            log.warning('Recording "%s" (#%d): %s and its window ended - not resuming; '
                        'whatever was already captured is finalized by its stop job',
                        rec.name, recording_id, off, extra={'recording_id': recording_id})
            end_capture_wait(recording_id)
            return
        log.info('Recording %d: deferring resume - %s', recording_id, off)
        from .scheduler import reschedule_recording_resume
        reschedule_recording_resume(recording_id, now + timedelta(seconds=SLOT_WAIT_POLL_SECONDS))
        return
    why = _slot_wait_reason(account_id)

    if rec.stop_time <= now:
        log.error('Recording "%s" (#%d): %s, and its window ended before a slot freed - '
                  'not resuming; whatever was already captured is finalized by its stop job',
                  rec.name, recording_id, why, extra={'recording_id': recording_id})
        _note_slot_wait_once(recording_id, account_id, why, move_note=move_note)
        # Noted, then cleared: the deferral event is the durable record of why the resume
        # never happened, and it stays on the recording. The alert says the recording is
        # waiting, which stopped being true the moment its window closed.
        end_capture_wait(recording_id)
        return

    _note_slot_wait_once(recording_id, account_id, why, move_note=move_note)
    log.info('Recording %d: deferring resume - %s', recording_id, why)
    from .scheduler import reschedule_recording_resume
    reschedule_recording_resume(
        recording_id, now + timedelta(seconds=SLOT_WAIT_POLL_SECONDS))


@retry_on_locked()
def _log_manual_stop_and_commit(recording_id: int):
    """MANUAL_STOP bookkeeping: pull stop_time back to now when stopping early, and
    log the manual-stop event. Re-fetches the row inside the retry unit."""
    from .database import RECORDING_MANUALLY_STOPPED, RECORDING_STOPPED_EARLY
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        return
    now = datetime.utcnow()
    if rec.stop_time > now and (rec.stop_time - now).total_seconds() > 60:
        early_secs = (rec.stop_time - now).total_seconds()
        log.info('Recording %d: stopped %.0fs before scheduled end; adjusting stop_time',
                 recording_id, early_secs)
        add_recording_event(recording_id, RECORDING_STOPPED_EARLY,
                            detail=f'Stopped {early_secs/60:.1f} min before scheduled end; stop_time updated to actual stop')
        rec.stop_time = now
    add_recording_event(recording_id, RECORDING_MANUALLY_STOPPED,
                        detail='Recording manually stopped by user')
    db.session.commit()


def _capture_produced_data(recording_id: int) -> bool:
    """Whether any of this recording's segments ever held data.

    Wider than concatenator.joinable_segments on purpose: a placeholder-only capture or one
    whose files went missing still produced something, and the join is the path that names
    each of those precisely. Only a capture that never pulled a byte is a plain dead stream.
    """
    for seg in RecordingSegment.query.filter_by(recording_id=recording_id).all():
        if (seg.bytes_recorded or 0) > 0:
            return True
        if seg.file_path and os.path.exists(seg.file_path) and os.path.getsize(seg.file_path) > 0:
            return True
    return False


def stop_recording(app, recording_id: int, reason: str = 'STOP_TIME_REACHED',
                   join_reason: str = None):
    """Signal the watchdog to stop and kill the current ffmpeg process. `join_reason` is
    the CAPTURE_COMPLETE text when the join starts for something other than the stop
    time."""
    with app.app_context():
        had_state = _teardown_active_ffmpeg(app, recording_id, exit_reason=reason)
        # Whatever happens next, nothing more will be retried.
        from .alerts import clear_recording_retrying_alert
        clear_recording_retrying_alert(recording_id)
        # The capture is over whichever branch below finishes it, so a resume or retry
        # still armed for it - a RETRYING recording's backoff, a resume deferred for a
        # seat - must not fire on the finished row (dev/changelog/1242). abort_recording
        # removes every per-recording job itself.
        from .scheduler import unschedule_recording_resumes
        unschedule_recording_resumes(recording_id)

        if not had_state:
            # May already be done, paused, or waiting on a dead-stream retry; concat only
            # applies while the recording is still alive in one of those senses. RETRYING has
            # no active ffmpeg either (same as PAUSED), so it reaches this branch too.
            rec = db.session.get(Recording, recording_id)
            if not (rec and rec.status in WINDOW_OPEN_STATUSES):
                return

            # A RETRYING window that ended is reached by two persisted jobs - stop_<id> and
            # retry_<id> both misfire at startup, and at runtime the retry can land after
            # stop_time but before the stop job's join flips the status. Both come through
            # here, so both reach the same answer in either order: join what was captured,
            # and give up as a dead stream only when there is nothing to join. Deciding it in
            # two places made the outcome whichever job committed first (dev/changelog/988).
            if (rec.status == REC_STATUS_RETRYING and reason == 'STOP_TIME_REACHED'
                    and not _capture_produced_data(recording_id)):
                from .watchdog import finalize_dead_stream_retry_exhausted
                finalize_dead_stream_retry_exhausted(
                    app, recording_id, cause='scheduled window ended during the retry wait')
                return

            if rec.status == REC_STATUS_RETRYING:
                from .watchdog import close_retry_wait

                @retry_on_locked()
                def _close_retry_wait_and_commit():
                    r = db.session.get(Recording, recording_id)
                    close_retry_wait(r, datetime.utcnow())
                    db.session.commit()

                _close_retry_wait_and_commit()

        if reason == 'MANUAL_STOP':
            _log_manual_stop_and_commit(recording_id)
            # do_concatenation's default names the stop time, which a Stop never reached.
            join_reason = join_reason or 'Stopped by the user; beginning the join'

        from .concatenator import do_concatenation
        threading.Thread(
            target=do_concatenation, args=(app, recording_id), daemon=True,
            kwargs={'reason': join_reason} if join_reason else {},
        ).start()


def abort_recording(app, recording_id: int) -> bool:
    """Cancel an in-progress or scheduled recording. True when it was cancelled; False when
    its capture was already over (or the row is gone), and then its status is left as it is
    and the caller deletes nothing: what it captured is being joined.

    Whether it may still be cancelled is decided by the UPDATE that takes the write lock, so
    a join starting beside it either lands first and refuses this, or finds ABORTED and does
    not run (concatenator._run_concatenation()).

    The ABORTED commit comes FIRST and the teardown follows it. That order is load-bearing,
    not cosmetic: start_recording registers its live state before claiming the row, so
    writing the status first means either this write lands before that claim - which then
    refuses, and no ffmpeg is ever spawned - or the claim got there first, in which case its
    registration already happened and the teardown below is guaranteed to find it. Tearing
    down first, as this did until dev/changelog/987, lost that pairing: a cancel in the first
    second of a recording found no state to stop, marked the row ABORTED, removed the stop
    job, and then watched start_recording spawn ffmpeg onto it anyway - a capture with no
    stop job, no teardown path that would ever run, and the account's connection slot held
    for the life of the process.
    """
    with app.app_context():
        rec = db.session.get(Recording, recording_id)
        if rec:
            @retry_on_locked()
            def _mark_aborted_and_commit():
                from .watchdog import close_retry_wait
                now = datetime.utcnow()
                if not Recording.query.filter(
                        Recording.id == recording_id,
                        Recording.status.in_((REC_STATUS_SCHEDULED, *WINDOW_OPEN_STATUSES))
                        ).update({'completed_at': now}, synchronize_session=False):
                    db.session.rollback()
                    return False
                r = db.session.get(Recording, recording_id)
                db.session.refresh(r)
                add_recording_event(recording_id, RECORDING_ABORTED, detail='Recording manually cancelled')
                close_retry_wait(r, now)
                r.status = REC_STATUS_ABORTED
                r.cancel_reason = CANCEL_DURING_CAPTURE
                r.stop_time = now
                r.completed_at = now
                db.session.commit()
                return True

            if not _mark_aborted_and_commit():
                log.info('Recording %d was not cancelled: its capture was already over',
                         recording_id, extra={'recording_id': recording_id})
                return False

        _teardown_active_ffmpeg(app, recording_id, exit_reason='MANUAL_CANCEL', hard_kill=True)

        if rec:
            from .scheduler import unschedule_recording
            unschedule_recording(recording_id)
            from .health_score import dismiss_recording_failing_alerts
            dismiss_recording_failing_alerts(recording_id)
            from .alerts import clear_recording_retrying_alert
            clear_recording_retrying_alert(recording_id)
            end_capture_wait(recording_id)

        ev.publish(recording_id, RECORDING_ABORTED, {'status': REC_STATUS_ABORTED})
        return rec is not None


def pause_recording(app, recording_id: int):
    """Pause an in-progress recording: stop ffmpeg, keep files, no concatenation."""
    with app.app_context():
        _teardown_active_ffmpeg(app, recording_id, exit_reason='MANUAL_PAUSE')

        rec = db.session.get(Recording, recording_id)
        if rec:
            @retry_on_locked()
            def _mark_paused_and_commit():
                add_recording_event(recording_id, RECORDING_PAUSED, detail='Recording manually paused')
                rec.status = REC_STATUS_PAUSED
                db.session.commit()

            _mark_paused_and_commit()
            # A resume armed for later (a wait for a seat, a launch that raised) would
            # otherwise undo the pause when it fires: PAUSED is a status it resumes.
            from .scheduler import remove_job_if_exists
            remove_job_if_exists(f'resume_{recording_id}')

        ev.publish(recording_id, RECORDING_PAUSED, {'status': REC_STATUS_PAUSED})


@retry_on_locked()
def _handle_launch_failure(app, recording_id, seg_num, error_msg, max_failures, restart_delay):
    """Called when Popen itself fails (ffmpeg not found, etc.).

    Returns True if this call caused a terminal FAILED status, so the caller can decide
    whether to feed a health-score observation (never done inside this closure itself -
    that's a second commit and would duplicate the RESTART_FAILED/RECORDING_FAILED events
    on a retry, see CLAUDE.md's commit-discipline rule).

    Both outcomes are named in the same commit - the give-up, and the retry the caller is
    about to schedule. A recording left IN_PROGRESS with no process and no event saying a
    relaunch is coming is the unexplainable state Product Principle 1 exists to prevent.
    """
    from .database import RESTART_FAILED
    with app.app_context():
        rec = db.session.get(Recording, recording_id)
        if rec is None:
            return False
        rec.consecutive_failures += 1
        if rec.consecutive_failures > rec.consecutive_failures_peak:
            rec.consecutive_failures_peak = rec.consecutive_failures
        add_recording_event(recording_id, RESTART_FAILED,
                            detail=f'Launch failed: {error_msg}', segment_number=seg_num)
        failed = rec.consecutive_failures >= max_failures
        if failed:
            rec.status = REC_STATUS_FAILED
            rec.completed_at = datetime.utcnow()
            rec.failure_reason = FAILURE_LAUNCH_FAILED
            add_recording_event(recording_id, RECORDING_FAILED,
                                detail=(f'Max consecutive failures reached ({rec.consecutive_failures}) - '
                                        f'the last attempt could not start ffmpeg: {error_msg}'))
            with _lock:
                dead_state = _active.pop(recording_id, None)
            if dead_state is not None:
                # Cancels a launch-retry still waiting out its delay and winds down a
                # watchdog that reached here through its own restart branch - both hold
                # this state object directly, so popping _active alone does not reach
                # them. Idempotent, so it is safe inside this retried closure.
                dead_state.stop_event.set()
        else:
            add_recording_event(recording_id, RESTART_ATTEMPTED,
                                detail=(f'Waiting {restart_delay}s before retrying the launch '
                                        f'of segment {seg_num} '
                                        f'(attempt {rec.consecutive_failures} of {max_failures})'),
                                segment_number=seg_num)
        db.session.commit()
        return failed


def _schedule_launch_retry(app, recording_id: int, seg_num: int, delay):
    """Relaunch seg_num after `delay` seconds when Popen itself failed.

    A launch failure below the give-up threshold leaves no process and no segment row, so
    the watchdog cannot own the retry the way it owns a stall: its loop keys off
    state.current_segment_num, which _launch_segment only advances after a successful
    spawn, so it either waits forever for a row that will never appear or re-reads the
    previous, already-ended segment. On the very first launch there is no watchdog at all.
    Without this the recording sits IN_PROGRESS with nothing capturing until its stop-time
    job fires and concatenation runs over zero segments (dev/changelog/644).

    Distinct from the dead-stream retry in app/watchdog.py: that one answers "the stream
    itself is gone", parks the recording in RETRYING for minutes and releases its
    connection slot. This is a spawn that failed while the recording is still live and
    holding everything it acquired, so it stays IN_PROGRESS and retries on the watchdog's
    own restart cadence.

    The thread waits on stop_event rather than sleeping, so every teardown path cancels it
    (_teardown_active_ffmpeg and kill_all_active both set it before anything else).
    """
    state = get_state(recording_id)
    if state is None or state.stop_event.is_set():
        return

    def _retry():
        if state.stop_event.wait(timeout=delay):
            return  # torn down while waiting - deliberate, not a failure to report
        # A recording that ended and was resumed under us has a different state object;
        # relaunching against the old one would attach the process where nothing reads it.
        if get_state(recording_id) is not state:
            return
        with app.app_context():
            rec = db.session.get(Recording, recording_id)
            if rec is None or rec.status != REC_STATUS_IN_PROGRESS:
                return
        _launch_segment(app, recording_id, seg_num)

    thread = threading.Thread(target=_retry, name=f'launch-retry-{recording_id}-{seg_num}',
                              daemon=True)
    state.launch_retry = thread
    thread.start()


def _close_active_segment(app, recording_id: int, exit_reason: str) -> str:
    """Close the newest open segment row with `exit_reason`, recording what ffmpeg said on
    the way out. Returns that stderr tail - the spool is consumed here, so a caller that
    goes on to fail the recording passes the cause through rather than reading it again."""
    # Read outside the retried closure: it consumes the spool (closes and unlinks it), so a
    # lock-retry of the closure would find it already gone and record an empty tail. Reading
    # first makes the values plain locals the retry can safely reuse.
    exit_code, tail, reconnects, spool_missing, jumps = collect_segment_diagnostics(recording_id)

    @retry_on_locked()
    def _close_and_commit():
        with app.app_context():
            seg = RecordingSegment.query.filter_by(
                recording_id=recording_id, ended_at=None
            ).order_by(RecordingSegment.segment_number.desc()).first()
            if seg:
                seg.ended_at = datetime.utcnow()
                seg.exit_reason = exit_reason
                if os.path.exists(seg.file_path):
                    seg.bytes_recorded = os.path.getsize(seg.file_path)
                add_recording_event(recording_id, SEGMENT_ENDED,
                                    detail=f'Segment {seg.segment_number} ended: {exit_reason}',
                                    segment_number=seg.segment_number)
                record_segment_diagnostics(recording_id, seg, exit_code, tail,
                                           reconnects, spool_missing, jumps)
                db.session.commit()

    _close_and_commit()
    return tail


def _snapshot_channel_health(rec):
    """Store the most recent ChannelTest for rec.channel_id as a JSON snapshot.

    Called right before db.session.commit() in start_recording, so the caller
    handles the commit.
    """
    import json
    if not rec.channel_id:
        return
    try:
        from .database import ChannelTest
        latest = (
            ChannelTest.query
            .filter_by(channel_id=rec.channel_id, job_id=None)
            .order_by(ChannelTest.id.desc())
            .first()
        )
        if latest is None:
            return
        from .tz_utils import UTC
        rec.channel_health_snapshot = json.dumps({
            'resolution':      latest.resolution,
            'fps':             latest.fps,
            'bitrate_kbps':    latest.bitrate_kbps,
            'frame_pct':       latest.frame_pct,
            'drop_count':      latest.drop_count,
            'audio_codec':     latest.audio_codec,
            'audio_channels':  latest.audio_channels,
            'connected':       latest.connected,
            'test_started_at': (
                latest.test_started_at.replace(tzinfo=UTC).isoformat()
                if latest.test_started_at else None
            ),
        })
    except Exception as exc:
        log.warning('Could not snapshot channel health for recording %d: %s', rec.id, exc)


def _safe_name(name: str) -> str:
    """Sanitize a recording name for use as a filename component."""
    import re
    safe = re.sub(r'[^\w\-.]', '_', name)
    return safe.strip('._') or 'recording'
