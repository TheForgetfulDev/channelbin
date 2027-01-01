"""The output feed: ChannelBin as an Xtream/M3U/XMLTV source an IPTV player adds as an account.

What the IPTV player sees is the TV Guide - every in-guide channel, and every in-guide group as ONE
channel - with the guide's own listings, and nothing else (dev/docs/DESIGN-output-feed.md).
This module is the model: the served set and its feed ids, the catalog the Xtream actions
answer with, the XMLTV writer, and the relay session that plays a channel through
ChannelBin in `proxy` mode. The blueprint is app/routes/output_feed.py.

The first optional module (design doc section 12): off by default, one switch, nothing
here runs, holds or writes while it is off. Rules this module enforces, each guarded in
tests/test_output_feed.py:

* The served set is the guide scope and the feed ids are ChannelBin's own: `2 * Channel.id`
  for a channel, `2 * ChannelGroup.id + 1` for a group - stable, decodable, never a
  provider's id. A group's member is chosen at play time by channel_groups.serving_member,
  the same ranking the recorder uses; the accounts allowlist and a blocked account are
  dropped before the format lock, exactly as a recording drops them.
* A provider's channel is received once, by a shared connection: an internal session that
  holds the ffmpeg and the seat and gives its bytes to every play of that channel, a play
  with nobody else on it included (the block headed "Shared connections",
  dev/docs/DESIGN-shared-connection.md, dev/changelog/2389). Each play keeps its own ring,
  reserve, limits and failover list.
* A channel a recording is capturing is already being received: a play of it is on a
  connection that reads the recording's segment file as it is written, in place of an ffmpeg
  (the block headed "Riding a recording", dev/changelog/2394). It holds no seat, runs no live
  check (the recorder judges that stream) and can do nothing to the capture.
* A connection holds a provider seat under the 'viewer' holder kind, lowest in the
  recorder's preemption order, and yields it to a recording by name. A group's or sports
  channel's play moves to another of its channels with a connection free, once the recording
  holds its seat; one with nowhere to go, and any other play, ends REASON_PREEMPTED with a
  VIEWER_PREEMPTED alert naming the recording. Either way the recording's own timeline gets a
  diagnostics event saying what it displaced (section 4.4, dev/changelog/1642).
* The relay is one ffmpeg a channel, stream-copying into a fixed-size in-memory ring for each
  play of it, the same bytes in each - no disk, memory a function of config and never of
  watch time. The reader thread
  is the one drain of ffmpeg's stdout, so a slow IPTV player can never stall the process; an IPTV player that
  falls behind by more than the ring is cut REASON_CLIENT_TOO_SLOW (section 4.2).
* The viewer plays `reserve_seconds` behind live: each chunk is released that long after it
  arrived, so a stall or a failover shorter than the reserve plays through. What the
  provider never sent is still missing - the picture skips, it does not freeze.
* A member that dies is replaced inside the same response (section 4.5, decided by the
  capture of 2026-10-31: TiviMate played through a resolution-and-frame-rate switch with
  nothing visible), the event is named on the group's timeline, and a group with nothing
  left ends REASON_NO_MEMBER; a sports channel goes back to its waiting screen and tries its
  game's channels again on the recorder's dead-stream ladder (dev/changelog/1831).
* Every end has a name (section 4.6) and every one is torn down the same way: ffmpeg
  killed, seat released, ring freed, stderr spool removed. Session state is process-local,
  like app/preview.py's: a restart kills what this process owned and there is nothing to
  recover. kill_all_viewers runs on shutdown beside preview.kill_all_previews.
* In `redirect` mode nothing flows through ChannelBin: a play is a 302 to the member's
  provider URL, re-picked on every tune-in, and ChannelBin never learns the play ended. The
  seats `held_seats` names are subtracted from the recorder's limit where a connection is
  taken (connection_limits._pool_taken_now), so it never plans on a seat the IPTV player may hold.
* `mixed` mode relays what needs ChannelBin during a play - a group (failover) and a sports
  channel (its waiting screen handing over) - and redirects a plain channel; relays() is the
  one answer. A relayed play sits on one of its account's held seats before the recorder
  loses another (dev/changelog/1536).

* A third kind of feed channel is ChannelBin's own: a followed team, or one of a followed
  league's numbered channels (app/sports_feed.py, dev/changelog/1517). It is not in the TV
  Guide, its guide is TheSportsDB's schedule, and it plays whichever channel's guide lists
  the game within the sports window of now (sports_window(), dev/changelog/1529), ranked like
  a group's members, or, for a game no guide lists, the channel whose name mentions it that
  Record would take (dev/changelog/1643). Its ids start at SPORTS_FEED_BASE.
  A play with no game on, or a game nothing lists, is shown the channel's waiting screen
  (start_waiting(), dev/changelog/1534): ChannelBin's own looped clip of what is next, with no
  provider seat and not counted against max_viewers. A relayed play (proxy mode, and mixed
  mode for a sports channel) has the game put on in its place when it comes on; a game that is on with no slot or seat free waits on the screen too.
  A screen that cannot be made is refused by name, with no alert: neither is a fault.

* A fourth kind is an Up next channel (app/sports_up_next.py, dev/changelog/1614): ChannelBin's
  own picture of the coming games (and, when switched on, results) and nothing else, so it is streamed through ChannelBin in every
  mode, takes no provider seat and is not counted against max_viewers (STATE_SHOWING). Its clip
  is made on tune-in, as a waiting screen's is, and a play swaps in the new one when what it
  shows changes. Its ids start at
  UP_NEXT_FEED_BASE; the one for everything followed is that number itself.

* A fifth kind is a picture-in-picture channel (app/pip_channels.py,
  dev/docs/DESIGN-pip-channels.md): two pictures a person chose, each a game, a channel, a
  group or a search, resolved as the matching plain play would be. Its ids start at
  PIP_FEED_BASE, two to a row: the channel and its swapped copy. It is streamed through
  ChannelBin in every mode. A tune-in plays its two pictures combined into one
  (app/pip_engine.py, _start_combined): the play's own ffmpeg is the combiner, and each
  picture is a session of its own in `_internal`, seated, reaped, failed over and preempted
  as a play is, listed and counted nowhere, belonging to the channel's row so two plays of
  it share them. On a box whose GPU cannot combine two it plays its big picture alone
  (section 7.3, `combine_off` says why), and with neither picture able to play, the
  channel's card (STATE_CARD): ChannelBin's own clip saying why, no provider seat, not
  counted, asked again every SCREEN_RECHECK_SECONDS and replaced by the pictures when one
  comes on.

* A channel or a group a person took off the output (`on_output`, written only by
  set_on_output with its event) is in the TV Guide and not in the feed: gone from every
  catalog answer, the numbers after it one lower, its feed id unchanged, and a play of it
  refused by name (dev/changelog/1525).
* Every play that ended, was refused or was redirected is a line in output_feed_plays, the
  page's Recent plays. The line is queued in memory and written by one thread of this
  module's own, never inline: a play ends on threads that may sit inside another writer's
  transaction, and in the shutdown signal handler, where a database write has no place. A
  play cut by a restart is therefore in the app log and not in the table.

A channel a play leaves on a verdict about its feed takes the hit to its health score a
recording's departure for the same verdict does (FEED_VERDICTS, health_score.
apply_play_health_observation, dev/changelog/1832). A channel a play watched for at least
PLAY_CREDIT_MIN_SECONDS and left for a reason that says nothing against its feed
(CREDITED_ENDS) earns what a finished recording's own observation does (health_score.
apply_clean_play_health_observation, dev/changelog/1841). Every reason is in exactly one of
FEED_VERDICTS, CREDITED_ENDS and UNCREDITED_ENDS.
"""
import contextvars
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import NamedTuple, Optional
from xml.sax.saxutils import escape as xml_escape

from . import capture_readers
from . import rewind
from .commercials import live as commercials_live
from . import connection_limits as connlim
from .auth import FailureTracker
from .database import FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, FEED_PLAY_REFUSED, GUEST_MOVE_SET
from .fmt_utils import counted, fmt_bytes, fmt_duration, iso_or_none
from .proc_utils import (ArrivalMeter, DELIVERY_REPLAYING, DELIVERY_TRICKLE, FastDeliveryCheck, OutputClock,
                         SlowDeliveryCheck, VideoArrivalMonitor, build_relay_cmd,
                         build_screen_play_cmd, classify_placeholder_segment,
                         count_stderr_matches, fast_delivery_detail, fast_delivery_settings, fast_replay_reader,
                         read_capture_messages, read_capture_progress_line,
                         read_capture_stream_lines, placeholder_detail, read_capture_content_position,
                         read_capture_frame_count, read_reconnect_jumps, read_stderr_tail,
                         replay_reader, slow_delivery_detail, slow_delivery_settings,
                         first_timestamp, no_picture_detail, shift_timestamps, terminate_or_kill,
                         ts_join_points, video_frames_arrived, video_stopped_detail, MPEGTS_FIRST_TS_SECONDS, TS_PACKET)
from .session_reaper import SessionReaper
from .url_utils import mask_creds_in_text
from .json_numbers import is_whole

log = logging.getLogger(__name__)

MODE_PROXY = 'proxy'
#: Groups and sports channels through ChannelBin, plain channels redirected (dev/changelog/1536).
MODE_MIXED = 'mixed'
MODE_REDIRECT = 'redirect'
MODES = (MODE_PROXY, MODE_MIXED, MODE_REDIRECT)

STATE_STARTING = 'STARTING'     # ffmpeg launched, nothing relayed yet
STATE_STREAMING = 'STREAMING'   # bytes have reached the ring
STATE_STOPPED = 'STOPPED'       # ended; `reason` says why
#: On a sports channel's waiting screen, ChannelBin's own looped clip: no game to play yet,
#: no provider seat, and not counted against max_viewers (dev/changelog/1534).
STATE_WAITING = 'WAITING'
#: On an Up next channel: ChannelBin's own looped picture of the coming games, which is all the
#: channel ever plays. No provider seat, not counted against max_viewers (dev/changelog/1614).
STATE_SHOWING = 'SHOWING'
#: A picture-in-picture channel's card: its big picture has nothing to play right now, and the
#: card says why. Never a second meaning of STATE_WAITING or STATE_SHOWING.
STATE_CARD = 'CARD'
STATES = (STATE_STARTING, STATE_STREAMING, STATE_WAITING, STATE_SHOWING, STATE_CARD, STATE_STOPPED)
#: The states in which a play is on ChannelBin's own clip and holds no provider connection.
OWN_PICTURE_STATES = (STATE_WAITING, STATE_SHOWING, STATE_CARD)

# Why a session ended. Every terminal path names one, and REASON_TEXT is what the dashboard
# shows for it - a stream that stops says why, or it is a number nobody can explain
# (CLAUDE.md principle 1). FAILED_OVER, MOVED_FOR_RECORDING and MOVED_BY_* are the non-terminal
# entries: each is recorded in the session's history (its moves) while the session goes on.
REASON_CLIENT_GONE = 'client_gone'
REASON_CLIENT_TOO_SLOW = 'client_too_slow'
REASON_BUFFER_TOO_SMALL = 'buffer_too_small'
REASON_IDLE = 'idle'
REASON_MAX_DURATION = 'max_duration'
REASON_PREEMPTED = 'preempted'
REASON_FFMPEG_EXITED = 'ffmpeg_exited'
REASON_CONNECT_TIMEOUT = 'connect_timeout'
# The two ways a channel that was playing stops delivering without ffmpeg exiting: nothing at
# all for watchdog.stall_timeout_seconds, or too little program for its time across
# watchdog.slow_delivery_window_seconds - the same two a recording's watchdog judges, through
# the same proc_utils.SlowDeliveryCheck (dev/changelog/1799).
REASON_NO_DATA = 'no_data'
REASON_TOO_SLOW = 'too_slow'
# A provider sending the same stretch again on every reconnect: bytes and content time keep
# coming, but almost none of it is new (proc_utils.SlowDeliveryCheck, dev/changelog/1825).
REASON_REPLAYING = 'replaying'
# The rest of the recorder's live checks, through the same proc_utils implementations and
# watchdog settings: program arriving faster than real time for a whole window (a provider
# re-serving its own buffer, FastDeliveryCheck), the video frame count standing still while the
# rest of the stream keeps coming (VideoArrivalMonitor), and the provider's finite "channel
# offline" clip drained in seconds and closed cleanly (classify_placeholder_segment). A play
# leaves the channel at the first verdict, where a recording restarts its segment first.
REASON_TOO_FAST = 'too_fast'
REASON_VIDEO_STOPPED = 'video_stopped'
# The same check on a stream that has sent no video frame at all. It is a verdict only for a play
# that wants a picture (_wants_picture): a radio channel sends sound and nothing else.
REASON_NO_PICTURE = 'no_picture'
REASON_PLACEHOLDER = 'placeholder'
REASON_LAUNCH_FAILED = 'launch_failed'
REASON_FAILED_OVER = 'failed_over'
REASON_MOVED_FOR_RECORDING = 'moved_for_recording'
# How a stretch on a connection of the play's own ends when the play carries on from a
# recording's file in its place (the hand-over, dev/docs/DESIGN-shared-connection.md 9). Never
# how a play ends, and no verdict on the channel, which was playing.
REASON_HANDED_TO_RECORDING = 'handed_to_recording'
REASON_MOVED_BY_HAND = 'moved_by_hand'
REASON_MOVED_BY_TV = 'moved_by_tv'
REASON_MOVED_ALONG = 'moved_along'
#: A person asked for the move, on Watching now or from the paired TV the play is on
#: (dev/changelog/2302): one thing to every branch but the words.
#: The third is another play on the connection that a move took along: its words name neither who
#: asked nor from where, since they reach that play's own TV, which did not ask
#: (dev/changelog/2397).
MOVED_BY_PERSON = (REASON_MOVED_BY_HAND, REASON_MOVED_BY_TV, REASON_MOVED_ALONG)
REASON_NO_MEMBER = 'no_member'
REASON_SHUTDOWN = 'shutdown'
REASON_DISABLED = 'disabled'
REASON_NOT_PUBLIC = 'not_public'    # its service was switched off the public port it came in on
REASON_TAKEN_OFF = 'taken_off'
REASON_STOPPED = 'stopped'
REASON_ACCOUNT_OFF = 'account_off'
REASON_SCREEN_FAILED = 'screen_failed'
REASON_SCREEN_GONE = 'screen_gone'
REASON_WINDOW_OPENED = 'window_opened'
REASON_PICTURE_FAILED = 'picture_failed'
REASON_CARD_FAILED = 'card_failed'
REASON_REPLACED = 'replaced'
REASON_LOGIN_OFF = 'login_off'
REASON_LINEUP = 'lineup'
REASON_ACCOUNTS = 'login_accounts'
REASON_CATEGORY_HIDDEN = 'category_hidden'
# A recording the play's own login made from its ChannelBin TV started, and the login may not
# hold both at once: a recording is never held back by a login's stream limit, so the live
# play gives way (DESIGN-own-player.md 14.6, dev/changelog/2321).
REASON_OWN_RECORDING = 'own_recording'
# Nobody answered "Are you still watching?" on a ChannelBin TV (_check_watching).
REASON_NOT_WATCHING = 'not_watching'
# What ends a play that was reading a recording's file (a rider, _Ride,
# dev/docs/DESIGN-shared-connection.md 8). None is a verdict on the channel's feed: the recorder
# judges that stream and scores it, and the relay only watches its own reader.
REASON_RECORDING_DONE = 'recording_done'        # it finished, and the play carried on (a stretch only)
REASON_RECORDING_ENDED = 'recording_ended'      # it finished, and no connection was free to go on with
REASON_RECORDING_LEFT = 'recording_left'        # it moved to another channel (a group's failover)
REASON_RECORDING_FIRST = 'recording_first'      # its stream stalled twice while it was being read
REASON_RECORDING_QUIET = 'recording_quiet'      # it stopped receiving the channel for too long
#: The four, for whoever asks whether a play left a channel because of the recording it rode.
RIDE_ENDS = (REASON_RECORDING_ENDED, REASON_RECORDING_LEFT, REASON_RECORDING_FIRST,
             REASON_RECORDING_QUIET)

#: What two of the reasons read as on a sports channel, which has no group.
SPORTS_REASON_TEXT = {
    REASON_FAILED_OVER: 'Moved to another channel carrying the game.',
    REASON_NO_MEMBER: 'Nothing left to play - every channel carrying the game failed or is unavailable.',
}

#: A plain channel's play that moves between copies of its stream (RelaySession.copies).
COPY_REASON_TEXT = {
    REASON_FAILED_OVER: 'Moved to another copy of the same provider stream.',
    REASON_NO_MEMBER: ('Nothing left to play - its stream is down, or no other account\'s copy of it '
                       'could be used.'),
}

REASON_TEXT = {
    REASON_CLIENT_GONE: 'The IPTV player stopped watching.',
    REASON_CLIENT_TOO_SLOW: 'Cut - the IPTV player fell further behind than the buffer holds.',
    REASON_BUFFER_TOO_SMALL: ('Cut - more of the stream arrived at once than the buffer holds. Raise '
                              '"Memory held for each player" in the IPTV output\'s settings.'),
    REASON_IDLE: 'Cut - the IPTV player read nothing for a while.',
    REASON_MAX_DURATION: 'Cut - a session runs for a limited time. The IPTV player can tune in again.',
    REASON_PREEMPTED: 'Cut - a recording needed this connection.',
    REASON_FFMPEG_EXITED: 'The stream ended or dropped.',
    REASON_CONNECT_TIMEOUT: 'Could not connect - the stream sent nothing in time.',
    REASON_NO_DATA: 'The stream stopped sending.',
    REASON_TOO_SLOW: 'The stream slowed to a trickle - too little of the program was arriving to play.',
    REASON_REPLAYING: ('The stream kept dropping and sending the same video again - almost none of '
                       'what arrived was new.'),
    REASON_TOO_FAST: 'The stream ran faster than real time, which a live channel cannot do.',
    REASON_VIDEO_STOPPED: 'The picture stopped while the sound kept playing.',
    REASON_NO_PICTURE: 'The channel sent sound and no picture.',
    REASON_PLACEHOLDER: 'The provider sent its "channel offline" clip instead of the channel.',
    REASON_LAUNCH_FAILED: 'Could not start.',
    REASON_FAILED_OVER: 'Moved to another channel in the merged channel.',
    REASON_MOVED_FOR_RECORDING: 'Moved to another channel - a recording needed the connection.',
    REASON_HANDED_TO_RECORDING: 'Carried on from a recording of this channel, and gave up its own connection.',
    REASON_MOVED_BY_HAND: 'Moved to another channel by hand, from Watching now.',
    REASON_MOVED_BY_TV: 'Moved to another channel by hand, from the TV.',
    REASON_MOVED_ALONG: 'Moved to another channel by hand, along with everyone watching it.',
    REASON_NO_MEMBER: 'Nothing left to play - every channel in the merged channel failed or is unavailable.',
    REASON_SHUTDOWN: 'Cut - the app is restarting.',
    REASON_DISABLED: 'Cut - the IPTV output was turned off.',
    REASON_NOT_PUBLIC: 'Cut - watching from outside the home network was turned off.',
    REASON_TAKEN_OFF: 'Cut - the channel was taken off the IPTV output.',
    REASON_STOPPED: 'Stopped from the IPTV Output page.',
    REASON_ACCOUNT_OFF: 'Cut - its account was switched off for the IPTV output.',
    REASON_SCREEN_FAILED: 'Cut - the waiting screen stopped playing.',
    REASON_PICTURE_FAILED: 'Cut - the Up next picture stopped playing.',
    REASON_CARD_FAILED: 'Cut - the picture-in-picture card stopped playing.',
    REASON_REPLACED: 'Ended - the same IPTV player tuned in again, to another channel or this one.',
    REASON_LOGIN_OFF: 'Cut - its IPTV output login was turned off, changed or deleted.',
    REASON_LINEUP: 'Cut - the channel was taken out of its IPTV output login\'s channels.',
    REASON_ACCOUNTS: ('Cut - its IPTV output login\'s accounts were changed, and the account it was '
                      'playing from is not one of them.'),
    REASON_SCREEN_GONE: 'Cut - the sports channel is no longer on the IPTV output.',
    REASON_CATEGORY_HIDDEN: 'Cut - its category was hidden from IPTV players.',
    REASON_OWN_RECORDING: ('Ended - a recording made from a TV on this login started, and the login '
                           'may not play this many streams at once. The recording can be watched.'),
    REASON_NOT_WATCHING: 'Stopped - nobody answered "Are you still watching?" on the TV.',
    REASON_RECORDING_DONE: 'The recording this was playing from finished, and it carried on without it.',
    REASON_RECORDING_ENDED: ('Ended - the recording this was playing from finished, and no connection '
                             'was free to carry on with.'),
    REASON_RECORDING_LEFT: 'The recording this was playing from moved to another channel.',
    REASON_RECORDING_FIRST: capture_readers.ENDED_TEXT,
    REASON_RECORDING_QUIET: 'The recording this was playing from stopped receiving the channel.',
    REASON_WINDOW_OPENED: ('Ended - the game came on. In redirect mode ChannelBin cannot tune a player in, '
                           'so the waiting screen stops and the next tune-in gets the game.'),
}

#: Reads from ffmpeg's stdout are this big; the ring holds whole chunks.
READ_CHUNK = 64 * 1024


class _SourceMark(bytes):
    """The zero-length chunk Ring.mark() puts where one ffmpeg's bytes end and the next one's
    begin (a failover, a move, the waiting screen handing over to the game, a new clip). A player
    never sees it: stream() drops it. The browser preview asks for it (stream(marks=True)) because
    its HLS segmenter cannot follow a change of codec inside one input - measured with ffmpeg 7.1,
    an AAC track followed by an AC3 one was decoded as AAC and came out as garbage, so the preview
    starts a new segmenter at each mark (app/preview.py, dev/changelog/1645)."""


SOURCE_MARK = _SourceMark()
#: The client a browser preview's play is listed under (app/preview.py::start_feed_preview).
PREVIEW_CLIENT = 'ChannelBin preview'
#: How long a session may take to its first byte before it ends REASON_CONNECT_TIMEOUT -
#: the same window the preview gives a channel (preview.connect_timeout_seconds' default).
CONNECT_TIMEOUT_SECONDS = 20.0
#: How often the reaper reads a playing channel's content position for the slow-delivery check.
SLOW_SAMPLE_SECONDS = 2.0
#: The looks a play keeps for play_readings(), one per SLOW_SAMPLE_SECONDS: ten minutes' worth.
READINGS_KEPT = 300
#: The stretch play_readings() calls "now".
READINGS_RECENT_SECONDS = 30.0
#: How long "Are you still watching?" stays up on a TV before its play stops.
ASK_ANSWER_SECONDS = 300.0
#: A paired TV's own readings kept per play: one every 10 seconds, so the same ten minutes.
PLAYER_READINGS_KEPT = 60
#: What one kept reading of a stretch is, in order (PlayStretch.tv_rows, written as
#: PlayerStretchReadings.readings): seconds into the stretch; the TV's own numbers and state
#: (player_api.READING_NUMBERS); whether its TV had said it paused and whether it was behind
#: live; then the relay's side at that moment - how old its newest look at the channel was, that
#: look's seconds of program, video frames and bytes in, the bytes sent to this TV, and whether
#: the channel's last check found sound and no picture. None for what was not known.
TV_READING_KEYS = ('t', 'fps', 'dropped_frames', 'buffered_seconds', 'stalls', 'stall_seconds',
                   'speed', 'position_seconds', 'state', 'paused', 'behind',
                   'relay_look_age', 'relay_program', 'relay_frames', 'relay_bytes_in',
                   'bytes_sent', 'relay_no_picture')
_TV_READING_FROM_TV = TV_READING_KEYS[1:9]
#: What a reading says of the whole stretch: the newest value of each is kept, once.
TV_READING_FACTS = ('decoder', 'audio_decoder', 'video', 'audio', 'width', 'height',
                    'first_picture_seconds')
#: The most readings kept of one stretch: 24 hours of one every 10 seconds, so an app sending
#: them in a loop cannot fill memory. The ones past it are counted (facts['left_out']).
TV_READINGS_PER_STRETCH = 8640
_TV_KEY = 'tv'


PLAY_ID_REUSED = 'That play id was already used. Make a new one for each play.'


class ReaderGone(Exception):
    """Ring.take(): the response asking has no more of this play to read. A TV that asked for a
    move takes the play up again on a new response (Ring.hold_for_reader())."""


class PlayDevice(NamedTuple):
    """The paired TV a tune-in is for (start_session(device=...)): its player_devices row id,
    its name, and the play id its app made up."""
    id: int
    name: str
    play_id: str


#: What a paired TV's RelaySession.player starts with. No address starts this way.
_TV_PLAYER = 'tv:'


def tv_player(device_id: int) -> str:
    """RelaySession.player for a paired TV: the TV itself, by its player_devices row id."""
    return f'{_TV_PLAYER}{device_id}'


#: A sample of what a play sends its player (start_sample()): how long it may run, how many
#: bytes it may hold, and how long a finished one is kept for its download. Bounded because it
#: is a file in the temp folder, written by the play's own reader.
SAMPLE_SECONDS_BOUNDS = (5, 180)
SAMPLE_MAX_BYTES = 200 * 1024 * 1024
SAMPLE_KEEP_SECONDS = 30 * 60
#: Samples held at once, running or kept, across every play; and the free space a new one
#: needs in the temp folder, which the relay's stderr spools share (a full folder blinds the
#: live checks).
SAMPLES_AT_ONCE = 2
SAMPLE_FREE_BYTES = 2 * SAMPLE_MAX_BYTES
#: Why a sample stopped taking bytes.
SAMPLE_RUNNING = 'running'
SAMPLE_FULL_TIME = 'took its seconds'
SAMPLE_FULL_BYTES = 'reached its size limit'
SAMPLE_PLAY_ENDED = 'stopped with the play'
SAMPLE_WRITE_FAILED = 'could not be written'
SAMPLE_REPLACED = 'was replaced by a new sample'
SAMPLE_DELETED = 'was deleted'
#: How long a provider is given to let go of a connection that just closed before a failover
#: opens another on the same full account. On prod, the three opens one play made on a
#: single-connection account in the 1.7 s after its stream ended were refused ("Invalid data"
#: twice, a 4XX once) and the next, 3.3 s after, played (2026-11-29); an open the moment
#: another play's stream ended was refused the same way (2026-11-21). A recording's restart
#: already waits watchdog.restart_delay_seconds.
SETTLE_SECONDS = 4.0
#: How often a play that wants a picture, on a channel sending only sound, asks whether another
#: channel can take it by now. Each ask works out the play's whole list again.
NO_PICTURE_RECHECK_SECONDS = 60.0
#: A sports play back on a game channel this long has its dead-stream ladder start over.
LADDER_RESET_SECONDS = 120.0
#: Bytes per second of reserve the settings validation assumes, a typical HD stream at
#: 8 Mbps (design doc section 4.3). The ring must hold the reserve with room to spare.
RESERVE_BYTES_PER_SECOND = 1_000_000
#: How much of the ring the reserve may fill before the validation refuses it, and how full
#: the ring gets before a chunk is released ahead of its reserve (Ring.take).
RESERVE_RING_SHARE = 0.75
#: How often a response waiting on a held source looks again when nothing wakes it.
HOLD_POLL_SECONDS = 0.25
#: How long a tune-in at the viewer cap, or at a seat another play of the output holds, waits
#: for that play to end before it is refused. An IPTV player changing channel asks for the new
#: channel before ChannelBin has seen the old connection close: prod measured the old play
#: ending 2.0 to 3.1 s after the first request for the new one, and every change of channel
#: was refused three or four times first (dev/docs/BUGS.md 2026-11-12). A play that is really
#: still being watched is still there after the wait, and the refusal is the same one, this
#: much later. Waited for, never cut: two players behind one address look like one player
#: changing channel, and each would end the other's play in turn.
SWITCH_GRACE_SECONDS = 5.0
_SWITCH_POLL = 0.05
#: How many ended sessions and redirects are kept for the support bundle.
_KEEP_ENDED = 20
#: The key of a queued play line that names its login's row id, for the login's watch totals
#: (_add_watched). Not a column of OutputFeedPlay, which keeps the username as it was.
_LOGIN_ID_KEY = 'feed_login_id'
#: An ended play's line also carries its stretches (PlayStretch.entry()), written beside it as
#: OutputFeedPlayStretch rows and never a column of OutputFeedPlay.
_STRETCHES_KEY = 'stretches'
#: How long a line of Recent plays is kept, and how often the writer looks for older ones.
PLAY_LOG_DAYS = 30
_PRUNE_EVERY_SECONDS = 3600.0
_LOG_INTERVAL = 0.5
#: A refusal asked again within this long of the last time is the same line, counted.
REFUSAL_RUN_GAP = timedelta(hours=1)
_REAP_INTERVAL = 0.5
#: How often a play on a sports channel's waiting screen asks again whether its game is on,
#: and whether what the screen says has changed. Start broadcast asks at once (recheck_waiting).
SCREEN_RECHECK_SECONDS = 30.0
#: What a play's history calls the waiting screen, as the channel it moved from.
SCREEN_NAME = 'the waiting screen'
#: What a play's line in Recent plays names as what an Up next channel played.
PICTURE_NAME = 'the Up next picture'
#: And what a play on a picture-in-picture channel's card is on.
CARD_NAME = 'the picture-in-picture card'

#: The one-line body every refused credential gets, whatever the cause (section 6.1).
AUTH_FAILED_MESSAGE = 'Invalid or missing credentials'
UNCATEGORIZED = 'Uncategorized'


# ── Config ─────────────────────────────────────────────────────────────────────────────────

def feed_config(cfg=None) -> dict:
    """The `integrations.output_feed` block, merged over the defaults."""
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    return (cfg.get('integrations') or {}).get('output_feed') or {}


def is_enabled(fcfg: dict) -> bool:
    return bool(fcfg.get('enabled'))


def sports_logos_on(fcfg: dict) -> bool:
    """`sports_logos`: a sports channel's icon is its team's or league's badge rather than
    ChannelBin's own (logo_url, dev/changelog/1857). On unless set to false."""
    return fcfg.get('sports_logos', True) is not False


#: A stream address is built by the player as /live/<username>/<password>/<id>.ts, so neither
#: half of the login may hold what ends or splits a path.
LOGIN_BREAKERS = '/?#%\\'
LOGIN_MAX = 60


def login_problem(label: str, value: str) -> str:
    """Why `value` cannot be the feed's username or password (`label` says which), or ''.
    The one check, for every route that saves either half."""
    if len(value) > LOGIN_MAX:
        return f'The {label} can be at most {LOGIN_MAX} characters.'
    if any(c.isspace() for c in value) or any(c in LOGIN_BREAKERS for c in value):
        return (f'The {label} cannot hold a space or any of {" ".join(LOGIN_BREAKERS)} - an IPTV '
                f'player puts it inside the address of every stream it plays.')
    return ''


# ── Logins ─────────────────────────────────────────────────────────────────────────────────

#: The most streams one login may hold at once, and the fewest.
MAX_STREAMS_BOUNDS = (1, 20)
#: Characters a generated password is made of: no LOGIN_BREAKERS, and none that read alike on
#: a TV keyboard (0/O, 1/l/I).
_PASSWORD_ALPHABET = 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'
GENERATED_PASSWORD_LENGTH = 12
#: A login's password shorter than this is called out by readiness while the public port is open:
#: a generated one is this long, and a typed one may be anything (dev/changelog/1781).
STRONG_PASSWORD_LENGTH = GENERATED_PASSWORD_LENGTH


@dataclass(frozen=True)
class FeedLogin:
    """Who an IPTV player logged in as: one OutputFeedLogin row (dev/changelog/1760, 1781).
    Every URL the output serves this player is built from these credentials, never another
    login's."""
    username: str
    password: str
    feed_login_id: int
    name: str = ''
    # How many plays it may have at once, inside the output's own "IPTV players at once".
    max_streams: int = 1
    # How many times stop_login() had run for this login when the gate read it: a play started
    # on an older count is refused when it registers (_LoginRoom.still_good_locked).
    generation: int = 0
    # The feed ids it gets (lineup_of()), None for everything the output offers: a login nobody
    # narrowed (dev/changelog/1764).
    lineup: Optional[frozenset] = None
    # The feed ids it does not get (excluded_of()), empty for none: every other row, a row added
    # later included (dev/changelog/1787).
    excluded: frozenset = frozenset()
    # And how many times set_login_lineup() had run for it, as `generation` is for stop_login().
    lineup_generation: int = 0
    # The IPTV accounts its plays come from (accounts_of()), None for the output's own list: a
    # login nobody tied to accounts (dev/changelog/1765).
    accounts: Optional['LoginAccounts'] = None
    # And how many times set_login_accounts() had run for it, as `generation` is for stop_login().
    accounts_generation: int = 0
    # OutputFeedLogin.provider_direct and full_refusals: each holds on the web UI's port only
    # (relays_for, routes/output_feed.py::live, dev/changelog/1781).
    provider_direct: bool = False
    full_refusals: bool = False
    # OutputFeedLogin.can_record and can_watch_recordings: what a ChannelBin TV on this login
    # may do with recordings (app/player_recordings.py). One meaning each.
    can_record: bool = False
    can_watch_recordings: bool = False
    # OutputFeedLogin.is_guest, guest_move and guest_move_keep: whether the login is a guest's,
    # and what its TVs may do about a bad channel (play_moves.move_rule()).
    is_guest: bool = False
    guest_move: str = GUEST_MOVE_SET
    guest_move_keep: str = 'game'
    # OutputFeedLogin.ask_after_minutes, 0 for never.
    ask_after_minutes: int = 0
    # OutputFeedLogin.can_rewind: its TVs may pause and rewind live TV.
    can_rewind: bool = True
    # Whether it has anything of its own in the output's arrangement
    # (output_arrangement.login_has_own(), DESIGN-output-feed.md 16.8, dev/changelog/1804): only
    # then are its catalog answers arranged for it and kept apart from everyone's.
    arranged: bool = False

    def offers(self, feed_id: int) -> bool:
        """Whether `feed_id` is one of this login's channels."""
        return lineup_offers(self.lineup, feed_id, self.excluded)

    @property
    def narrowed(self) -> bool:
        """Whether its channels are anything less than everything the output offers."""
        return self.lineup is not None or bool(self.excluded)

    @property
    def log_name(self) -> str:
        """What a line of Recent plays stores in its `feed_login`: the username. A line written
        before dev/changelog/1781 by the main login, which lived in config.yaml, holds None."""
        return self.username


def _feed_login_of(row, counts: tuple) -> FeedLogin:
    """`row`'s FeedLogin, with `counts` (_login_generation()) as they were before it was read."""
    from .output_arrangement import login_has_own
    generation, lineup_generation, accounts_generation = counts
    return FeedLogin(row.username, row.password, feed_login_id=row.id, name=row.name or '',
                     max_streams=max(1, int(row.max_streams or 1)),
                     generation=generation.get(row.id, 0), lineup=lineup_of(row),
                     excluded=excluded_of(row),
                     lineup_generation=lineup_generation.get(row.id, 0), accounts=accounts_of(row),
                     accounts_generation=accounts_generation.get(row.id, 0),
                     provider_direct=bool(row.provider_direct),
                     full_refusals=bool(row.full_refusals), can_record=bool(row.can_record),
                     can_watch_recordings=bool(row.can_watch_recordings),
                     is_guest=bool(row.is_guest), guest_move=row.guest_move,
                     guest_move_keep=row.guest_move_keep,
                     ask_after_minutes=row.ask_after_minutes,
                     can_rewind=bool(row.can_rewind),
                     arranged=login_has_own(row))


def _login_generation() -> tuple:
    """(stop_login() counts, set_login_lineup() counts, set_login_accounts() counts), each by
    login id, read together."""
    with _lock:
        return dict(_login_changes), dict(_lineup_changes), dict(_accounts_changes)


#: The most feed ids one login's lineup may hold: far past any TV Guide, and a bound on what a
#: save is asked to store.
LINEUP_MAX = 20_000


def lineup_key(feed_id: int) -> int:
    """The feed id a lineup stores for `feed_id`: a picture-in-picture channel's own, for its
    swapped copy too, since the two share their pictures and are offered as one."""
    if feed_id >= PIP_FEED_BASE and pip_swapped(feed_id):
        return feed_id - 1
    return feed_id


def lineup_offers(lineup: Optional[frozenset], feed_id: int, excluded: frozenset = frozenset()) -> bool:
    """Whether a login with `lineup` (None for no narrowing) and `excluded` gets `feed_id`.
    Both are as lineup_of() and excluded_of() read them, a league's pick already standing for
    each of its numbered channels."""
    key = lineup_key(feed_id)
    return (lineup is None or key in lineup) and key not in excluded


def league_pick(league_id: int) -> int:
    """What a lineup stores for every numbered sports channel of league `league_id`, however
    many it has now or later (dev/changelog/1842): the league's id made negative, which no feed
    id is. A numbered channel is a slot for whatever game lands on it that day, so a person picks
    the league, never a number. A team's channel and an Up next channel are picked as
    themselves. Never the key the arrangement places a row by (output_arrangement.item_key)."""
    return -int(league_id)


#: Where the picks of a whole dynamic category start, below every league pick: a league's id
#: never reaches it, and no feed id is negative (DESIGN-output-feed.md 17.10).
CATEGORY_PICK_BASE = 1_000_000_000


def category_pick(category_id: int) -> int:
    """What a lineup stores for every channel of category `category_id`, one built on a collection
    or of the owner's own, the ones it
    holds now and any that join later (dev/changelog/1870): a login with a narrowed list would
    otherwise never get a channel that joins tomorrow, since its feed id is new. Never the key
    the arrangement places a row by."""
    return -(CATEGORY_PICK_BASE + int(category_id))


def picked_league(key: int) -> Optional[int]:
    """The league a stored lineup key picks whole (league_pick()), None for a feed row's key
    and for a dynamic category's pick."""
    return -key if -CATEGORY_PICK_BASE < key < 0 else None


def picked_category(key: int) -> Optional[int]:
    """The dynamic category a stored lineup key picks whole (category_pick()), else None."""
    return -key - CATEGORY_PICK_BASE if key < -CATEGORY_PICK_BASE else None


def members_by_category(category_ids) -> dict:
    """{category id: [feed ids of every channel its search has matched]} for the categories built on
    a collection, and of every channel one of the owner's own lists or has listed, sent or not,
    for `category_ids` (every one for None). Every row and not only the ones sent: what a
    player is sent is the catalog's to say, and a channel that left stays one of the login's so
    its tune-in is answered by the rule for a channel that left (_left_category), not as a
    channel outside its list. One query."""
    from . import db
    from .database import OutputDynamicCategory, OutputDynamicMember, OutputListing
    # A member row is its collection's; the category is the one that collection is on the
    # output as (dev/changelog/2262).
    q = (db.session.query(OutputDynamicCategory.category_id, OutputDynamicMember.id, OutputDynamicMember.group_id)
         .join(OutputDynamicCategory, OutputDynamicCategory.collection_id == OutputDynamicMember.collection_id))
    own = db.session.query(OutputListing.category_id, OutputListing.id, OutputListing.group_id)
    if category_ids is not None:
        ids = sorted(set(category_ids))
        if not ids:
            return {}
        q = q.filter(OutputDynamicCategory.category_id.in_(ids))
        own = own.filter(OutputListing.category_id.in_(ids))
    out = {}
    for category_id, member_id, group_id in q:
        out.setdefault(category_id, []).append(feed_id_for_dynamic(member_id, group=group_id is not None))
    for category_id, listing_id, group_id in own:
        out.setdefault(category_id, []).append(feed_id_for_listing(listing_id, group=group_id is not None))
    return out


def numbered_by_league(league_ids) -> dict:
    """{league id: [feed ids of its numbered sports channels]}, served or not, for `league_ids`
    (every league for None). One query."""
    from . import db
    from .database import SportsFeedChannel
    q = db.session.query(SportsFeedChannel.league_id, SportsFeedChannel.id).filter(
        SportsFeedChannel.team_tsdb_id == 0)
    if league_ids is not None:
        ids = sorted(set(league_ids))
        if not ids:
            return {}
        q = q.filter(SportsFeedChannel.league_id.in_(ids))
    out = {}
    for league_id, row_id in q:
        out.setdefault(league_id, []).append(feed_id_for_sports(row_id))
    return out


def _with_leagues(keys: frozenset, numbered: Optional[dict] = None, members: Optional[dict] = None) -> frozenset:
    """`keys` with each league pick's numbered channels added (numbered_by_league(), asked here
    when `numbered` is None and only when a league is picked), and each dynamic category pick's
    channels (members_by_category(), the same way with `members`). The pick itself stays in, so
    the Choose channels dialog still reads it."""
    leagues = {picked_league(k) for k in keys if k < 0} - {None}
    categories = {picked_category(k) for k in keys if k < 0} - {None}
    if not leagues and not categories:
        return keys
    out = set(keys)
    if leagues:
        if numbered is None:
            numbered = numbered_by_league(leagues)
        out.update(f for league_id in leagues for f in numbered.get(league_id, ()))
    if categories:
        if members is None:
            members = members_by_category(categories)
        out.update(f for category_id in categories for f in members.get(category_id, ()))
    return frozenset(out)


#: What the Choose channels dialog says a login gets (output_feed_view.lineup_choices): every
#: channel, only the ones picked (`lineup`), or every one but those picked (`lineup_except`).
LINEUP_ALL = 'all'
LINEUP_ONLY = 'only'
LINEUP_EXCEPT = 'except'


def _stored_ids(raw) -> frozenset:
    """A stored list of feed ids as lineup keys. ValueError or TypeError when it is not one."""
    ids = json.loads(raw)
    if not isinstance(ids, list):
        raise ValueError('not a list')
    return frozenset(lineup_key(int(i)) for i in ids)


def lineup_of(row, numbered: Optional[dict] = None, members: Optional[dict] = None) -> Optional[frozenset]:
    """An OutputFeedLogin's lineup: its stored feed ids, or None for everything, with a league
    picked whole standing for each numbered channel it has now (_with_leagues(); `numbered` is
    numbered_by_league() when a caller reads many logins). A value that does not read as a list
    of ids, in `lineup` or in `lineup_except`, is logged and read as nothing rather than
    everything, so a damaged row never widens what a login gets."""
    raw = getattr(row, 'lineup', None)
    try:
        if getattr(row, 'lineup_except', None) is not None:
            _stored_ids(row.lineup_except)
        return None if raw is None else _with_leagues(_stored_ids(raw), numbered, members)
    except (TypeError, ValueError) as exc:
        log.warning('IPTV output: login %s has a channel list that cannot be read (%s), so it '
                    'gets no channels until its channels are chosen again', row.username, exc)
        return frozenset()


def excluded_of(row, numbered: Optional[dict] = None, members: Optional[dict] = None) -> frozenset:
    """An OutputFeedLogin's channels left out (`lineup_except`) as lineup keys, empty for none,
    a league left out whole standing for each numbered channel it has now, as in lineup_of(). A
    value that cannot be read is empty here and narrows the login to nothing in lineup_of(),
    which logs it."""
    raw = getattr(row, 'lineup_except', None)
    if raw is None:
        return frozenset()
    try:
        return _with_leagues(_stored_ids(raw), numbered, members)
    except (TypeError, ValueError):
        return frozenset()


def forget_lineup_ids(feed_ids) -> int:
    """Take `feed_ids` (lineup keys of rows being deleted) out of every login's `lineup` and
    `lineup_except`, so a later channel, group or league handed a reused id is not given to or
    kept from a login by its predecessor's place in the list (DESIGN-output-feed.md 16.1). A
    `lineup_except` left empty becomes NULL, "none left out"; a `lineup` left empty stays an
    empty list, "no channels", which is what it gave. A list that cannot be read is left as it
    is (lineup_of() logs it). Mutates without committing: called inside the delete's own unit.
    How many lists changed."""
    from .database import OutputFeedLogin
    gone = {lineup_key(f) for f in feed_ids}
    if not gone:
        return 0
    changed = 0
    for row in OutputFeedLogin.query.filter((OutputFeedLogin.lineup.isnot(None))
                                            | (OutputFeedLogin.lineup_except.isnot(None))).all():
        for column in ('lineup', 'lineup_except'):
            raw = getattr(row, column)
            if raw is None:
                continue
            try:
                ids = _stored_ids(raw)
            except (TypeError, ValueError):
                continue
            if not ids & gone:
                continue
            kept = sorted(ids - gone)
            setattr(row, column, None if column == 'lineup_except' and not kept else json.dumps(kept))
            changed += 1
    return changed


def swap_lineup_id(old_feed_id: int, new_feed_id: int) -> list:
    """Put `new_feed_id` in place of `old_feed_id` in every login's `lineup` and
    `lineup_except`: a channel's guide row moved to the channel that replaced it, so a login
    that got the old one gets the new one, and one that left it out leaves the new one out
    (DESIGN-channel-successors.md 8.3). A list that already names the new id just loses the
    old one. A list that cannot be read is left as it is (lineup_of() logs it). Mutates without
    committing: called inside the replacement's own unit. Returns the ids of the logins whose
    lists changed, for set_login_lineup() after the commit."""
    from .database import OutputFeedLogin
    old_key, new_key = lineup_key(old_feed_id), lineup_key(new_feed_id)
    changed = []
    for row in OutputFeedLogin.query.filter((OutputFeedLogin.lineup.isnot(None))
                                            | (OutputFeedLogin.lineup_except.isnot(None))).all():
        moved = False
        for column in ('lineup', 'lineup_except'):
            raw = getattr(row, column)
            if raw is None:
                continue
            try:
                ids = _stored_ids(raw)
            except (TypeError, ValueError):
                continue
            if old_key not in ids:
                continue
            setattr(row, column, json.dumps(sorted((ids - {old_key}) | {new_key})))
            moved = True
        if moved:
            changed.append(row.id)
    return changed


def rekey_lineups(new_key: dict) -> tuple:
    """Rewrite every login's `lineup` and `lineup_except` for plain channels whose feed id
    changed: each stored key that is a plain channel's becomes `new_key[key]`, and one with no
    entry is dropped, since the row it named is gone and the number would come to name another
    channel. Every other key (a group, a league or category picked whole, ChannelBin's own
    channels) is kept. A list that cannot be read is left as it is. Mutates without
    committing. Returns (login ids whose lists changed, how many keys were dropped)."""
    from .database import OutputFeedLogin
    changed, dropped = [], 0
    for row in OutputFeedLogin.query.filter((OutputFeedLogin.lineup.isnot(None))
                                            | (OutputFeedLogin.lineup_except.isnot(None))).all():
        moved = False
        for column in ('lineup', 'lineup_except'):
            raw = getattr(row, column)
            if raw is None:
                continue
            try:
                ids = _stored_ids(raw)
            except (TypeError, ValueError):
                continue
            kept = set()
            for key in ids:
                if key < 0 or decode_feed_id(key)[0] != KIND_CHANNEL:
                    kept.add(key)
                elif key in new_key:
                    kept.add(new_key[key])
                else:
                    dropped += 1
            if kept != set(ids):
                setattr(row, column, None if column == 'lineup_except' and not kept
                        else json.dumps(sorted(kept)))
                moved = True
        if moved:
            changed.append(row.id)
    return changed, dropped


def stored_channel_keys() -> set:
    """Every plain channel's feed id some login's `lineup` or `lineup_except` stores. A list
    that cannot be read names none."""
    from .database import OutputFeedLogin
    out = set()
    for row in OutputFeedLogin.query.filter((OutputFeedLogin.lineup.isnot(None))
                                            | (OutputFeedLogin.lineup_except.isnot(None))).all():
        for raw in (row.lineup, row.lineup_except):
            if raw is None:
                continue
            try:
                out.update(k for k in _stored_ids(raw) if k >= 0 and decode_feed_id(k)[0] == KIND_CHANNEL)
            except (TypeError, ValueError):
                continue
    return out


def forget_provider_channels(provider_channel_ids) -> set:
    """Provider channels have no row left, or are gone: take down what the output holds for
    each. Its arranged item and its id in every login's channel list
    (output_arrangement.forget_items()), its row in every dynamic category
    (channel_collections.forget_provider_channels()) and every picture-in-picture picture of it
    (pip_channels.detach_refs()). Mutates without committing, inside the caller's unit.
    Returns the picture-in-picture rows it unlinked, for pip_channels.refresh_detached() after
    the caller's commit."""
    ids = sorted({int(p) for p in provider_channel_ids if p is not None})
    if not ids:
        return set()
    from .database import PIP_SOURCE_CHANNEL
    from .channel_collections import forget_provider_channels as forget_members
    from .output_arrangement import forget_items
    from .pip_channels import detach_refs
    forget_items(feed_ids=[feed_id_for_channel(i) for i in ids])
    forget_members(ids)
    touched = detach_refs(PIP_SOURCE_CHANNEL, ids)
    forget_answers()
    return touched


def pointed_provider_channels() -> set:
    """Every provider channel id the output stores something for: an arranged item, an entry
    of a login's channel list, a dynamic category's member, something in a category of the
    owner's own or a picture-in-picture picture. Six queries, whatever the size of the tables behind them."""
    from . import db
    from .database import OutputDynamicMember
    from .output_arrangement import stored_channel_keys as item_keys
    from .output_listings import pointed_provider_channels as own_pointed
    from .pip_channels import channel_refs
    out = {key // 2 for key in item_keys() | stored_channel_keys()}
    out.update(pc for (pc,) in db.session.query(OutputDynamicMember.provider_channel_id).filter(
        OutputDynamicMember.provider_channel_id.isnot(None)).distinct())
    out.update(channel_refs())
    out.update(own_pointed())
    return out


def provider_channels_changed(merges: dict, removed) -> None:
    """The fold's recompute merged provider channels (`merges`, {merged id: the id it became})
    or removed some (`removed`): the output's pointers follow. A merged channel's arranged
    item, its place in every login's list, its dynamic members and its pictures move to the
    channel it became, by the rules a replaced channel's do (carry_item(), swap_lineup_id(),
    channel_collections.carry_member(), pip_channels.repoint_refs()); the switch of the channel
    that absorbed it stands. A removed channel's are taken down
    (forget_provider_channels()), the net behind the delete paths' own call. Called by
    duplicate_streams.recompute() in its transaction; no commit. A play that is running is
    not touched: it holds its own row.

    A provider join can merge thousands of channels at once, so what the output points at is
    read first, in a fixed handful of queries (pointed_provider_channels()), and only a merged
    or removed channel among those costs anything."""
    from .channel_collections import repoint_merged
    from .output_arrangement import carry_item
    from .output_listings import carry as carry_listings
    from .pip_channels import repoint_refs
    if not merges and not removed:
        return
    from .migrations import _BF_OUTPUT_PROVIDER_CHANNELS, obligation_pending
    if obligation_pending(_BF_OUTPUT_PROVIDER_CHANNELS):
        # Until backfill_provider_channels() has run, what the output stores still names
        # channel rows, and reading those numbers as provider channel ids would move or drop
        # the wrong ones. The backfill re-keys from the rows as they then are.
        return
    pointed = pointed_provider_channels()
    merges = {old: new for old, new in merges.items() if old in pointed}
    removed = set(removed) & pointed
    if not merges and not removed:
        return
    for old, new in sorted(merges.items()):
        carry_item(feed_id_for_channel(old), feed_id_for_channel(new))
        swap_lineup_id(feed_id_for_channel(old), feed_id_for_channel(new))
        repoint_refs(old, new)
    if merges:
        repoint_merged(merges)
        carry_listings(merges)
        log.info('IPTV output: %d provider channel(s) were merged into another; their places on '
                 'the output moved with them', len(merges))
    forget_provider_channels(set(removed) - set(merges))
    if merges:
        forget_answers()


def backfill_provider_channels() -> None:
    """Discharge migration 179's obligation: everything the IPTV output stores about a plain
    channel moves from one account's row to its provider channel (dev/changelog/2036). Run
    from create_app() after provider_channels.backfill() and before
    channel_answers.backfill(), which copies a guide row onto every row of its stream: this
    reads which row was a guide row, and that row's own switch.

    * The On the output switch: a provider channel is off when every one of its rows in the
      TV Guide was off, so a switch that was on for any copy stays on. Each stream whose rows
      disagreed is named in the log.
    * Arranged items, every login's channel list and the lines of Recent plays are re-keyed
      to the new feed ids (output_arrangement.rekey_channel_items(), rekey_lineups()).
    * Dynamic category members and picture-in-picture sources name the provider channel
      (dynamic_categories.backfill_member_channels(), pip_channels.backfill_refs()).

    One unit with the ledger's stamp, since a re-key run twice would map ids that are already
    new; a retry after a crash starts from the rows as they were."""
    from . import db
    from .database import Channel, ProviderChannel
    from .db_utils import chunked, retry_on_locked
    from .migrations import _BF_OUTPUT_PROVIDER_CHANNELS, finish_obligation, obligation_pending
    if not obligation_pending(_BF_OUTPUT_PROVIDER_CHANNELS):
        return

    @retry_on_locked()
    def _move_and_commit():
        from . import dynamic_categories, output_arrangement, pip_channels
        report = {'off': 0, 'disagreed': []}
        by_pc = {}
        for pc, on, name in db.session.query(Channel.provider_channel_id, Channel.on_output, Channel.name).filter(
                Channel.in_guide.is_(True),  # guide-flag-read-ok: the switch belonged to a channel's own guide row
                Channel.provider_channel_id.isnot(None)):
            by_pc.setdefault(pc, []).append((bool(on), name))
        off = sorted(pc for pc, rows in by_pc.items() if not any(on for on, _n in rows))
        for chunk in chunked(off, 900):
            for row in ProviderChannel.query.filter(ProviderChannel.id.in_(chunk)):
                row.on_output = False
        report['off'] = len(off)
        report['disagreed'] = sorted(rows[0][1] or f'provider channel {pc}' for pc, rows in by_pc.items()
                                     if len({on for on, _n in rows}) > 1)
        # The old feed ids the output stores, and the provider channel each one's row names.
        from .database import OutputFeedPlay
        played = [p for p in OutputFeedPlay.query.filter(
            OutputFeedPlay.feed_id >= 0, OutputFeedPlay.feed_id < SPORTS_FEED_BASE,
            OutputFeedPlay.feed_id % 2 == 0)]
        old_keys = (output_arrangement.stored_channel_keys() | stored_channel_keys()
                    | {p.feed_id for p in played})
        rows = {}
        for chunk in chunked(sorted(k // 2 for k in old_keys), 900):
            for cid, pc, in_guide, loser in db.session.query(
                    Channel.id, Channel.provider_channel_id, Channel.in_guide,  # guide-flag-read-ok: which copy's place is kept
                    Channel.is_duplicate_loser).filter(Channel.id.in_(chunk)):
                if pc is not None:
                    rows[2 * cid] = (feed_id_for_channel(pc), (not in_guide, bool(loser)))
        new_key = {old: new for old, (new, _rank) in rows.items()}
        report['items'] = output_arrangement.rekey_channel_items(
            new_key, {old: rank for old, (_new, rank) in rows.items()})
        report['logins'], report['list_keys_dropped'] = rekey_lineups(new_key)
        # A past play keeps its own label and channel name; its feed id is only what the page
        # looks the row up by, so one whose row is gone is given 0, which names nothing, in
        # place of a number another channel now has.
        for play in played:
            play.feed_id = new_key.get(play.feed_id, 0)
        report['members'] = dynamic_categories.backfill_member_channels()
        report['pictures'] = pip_channels.backfill_refs()
        finish_obligation(_BF_OUTPUT_PROVIDER_CHANNELS)
        db.session.commit()
        return report

    report = _move_and_commit()
    forget_answers()
    items, members, pictures = report['items'], report['members'], report['pictures']
    log.info('Backfill: the IPTV output points at provider channels. %d plain channel(s) kept '
             'off the output; %d arranged item(s) re-keyed, %d folded into another copy\'s and '
             '%d removed with a row that is gone; %d login list(s) rewritten, %d entry(ies) '
             'dropped with a row that is gone; %d dynamic member(s) named, %d folded, %d removed '
             'with a row that is gone; %d picture(s) named, %d unlinked from a row that is gone',
             report['off'], items['moved'], items['folded'], items['gone'], len(report['logins']),
             report['list_keys_dropped'], members['named'], members['folded'], members['gone'],
             pictures['named'], pictures['gone'])
    if report['disagreed']:
        log.warning('Backfill: %d channel(s) had the On the output switch on for one account\'s '
                    'copy and off for another\'s. Each is ON now, since a switch that was on for '
                    'any copy stays on: %s', len(report['disagreed']),
                    ', '.join(f'"{n}"' for n in report['disagreed'][:50]))
    if items['folded'] or members['folded']:
        log.warning('Backfill: a plain channel\'s feed id changed once with this upgrade, and '
                    'copies of one stream are one channel on the IPTV output now. Reload the '
                    'channel list in each IPTV player.')


def relineup_logins(login_ids) -> int:
    """set_login_lineup() for each of `login_ids`, with the lists as now committed: after a
    write that changed them without the Logins dialog (swap_lineup_id()). How many plays it
    ended. Requires an app context."""
    from . import db
    from .database import OutputFeedLogin
    ended = 0
    for login_id in sorted(set(login_ids)):
        row = db.session.get(OutputFeedLogin, login_id)
        if row is not None:
            ended += set_login_lineup(login_id, lineup_of(row), excluded_of(row))
    return ended


def lineup_problem(value, leaving_out: bool = False) -> tuple:
    """(feed ids to store, error) for a lineup a save sends: None for everything, else a
    non-empty list of feed ids, each one stored as lineup_key() names it, and leagues picked
    whole (league_pick()), each one a league there now. `leaving_out` words
    the errors for a list of channels the login does not get (`lineup_except`)."""
    if value is None:
        return None, ''
    if not isinstance(value, list):
        return None, 'The channels must be a list, or nothing for everything.'
    if not value:
        if leaving_out:
            return None, 'Pick at least one channel to leave out, or choose Everything on the output.'
        return None, 'Pick at least one channel, or turn the login off.'
    if len(value) > LINEUP_MAX:
        return None, (f'A login can have at most {LINEUP_MAX} channels '
                      f'{"left out" if leaving_out else "picked"}.')
    ids = set()
    for v in value:
        if not is_whole(v) or v == 0:
            return None, 'Every channel must be a feed id, or a league or a searched category picked whole.'
        ids.add(lineup_key(v))
    categories = {picked_category(k) for k in ids if k < 0} - {None}
    if categories:
        from . import db
        from .database import OutputDynamicCategory
        there = {i for (i,) in db.session.query(OutputDynamicCategory.category_id).filter(
            OutputDynamicCategory.category_id.in_(sorted(categories)))}
        if categories - there:
            return None, 'One of the categories picked no longer exists. Open the list again and save.'
    leagues = {picked_league(k) for k in ids if k < 0} - {None}
    if leagues:
        # A league's id is reused after it is deleted (dev/changelog/1797), so a pick of one
        # that is not there now would hand the next league its place in the list.
        from . import db
        from .database import SportsLeague
        there = {i for (i,) in db.session.query(SportsLeague.id).filter(SportsLeague.id.in_(sorted(leagues)))}
        if leagues - there:
            return None, 'One of the leagues picked no longer exists. Open the list again and save.'
    return sorted(ids), ''


class LoginAccounts(frozenset):
    """A login's own account list (accounts_of()): the set a play's walk is
    handed in place of the output's (allowed_account_ids()). Its type is what tells a refusal to
    name the login's accounts rather than the output's (_drop_allowed), so the walk's own
    signatures stay one `allowed` set (dev/changelog/1765)."""
    __slots__ = ()


def accounts_of(row) -> Optional[LoginAccounts]:
    """An OutputFeedLogin's own accounts, or None for the output's list. A value that does not
    read as a list of ids is logged and read as no accounts rather than the output's list, so a
    damaged row never widens what a login plays from."""
    raw = getattr(row, 'accounts', None)
    if raw is None:
        return None
    try:
        ids = json.loads(raw)
        if not isinstance(ids, list):
            raise ValueError('not a list')
        return LoginAccounts(int(i) for i in ids)
    except (TypeError, ValueError) as exc:
        log.warning('IPTV output: login %s has an account list that cannot be read (%s), so it '
                    'plays from no account until its accounts are chosen again', row.username, exc)
        return LoginAccounts()


def accounts_problem(value, existing) -> tuple:
    """(account ids to store, error) for a login's accounts a save sends: None for the output's
    list, else a non-empty list of ids, each one of `existing` (the account ids there are)."""
    if value is None:
        return None, ''
    if not isinstance(value, list):
        return None, 'The accounts must be a list, or nothing for the IPTV output\'s accounts.'
    if not value:
        return None, 'Pick at least one account, or use the IPTV output\'s accounts.'
    ids = set()
    for v in value:
        if not is_whole(v):
            return None, 'Every account must be an account id.'
        if v not in existing:
            return None, f'There is no account with id {v}.'
        ids.add(v)
    return sorted(ids), ''


def play_accounts(fcfg: dict, accounts: Optional[frozenset]) -> Optional[frozenset]:
    """The accounts a play may come from: `accounts`, its login's own list, when it has one, else
    the output's (allowed_account_ids(), None for all). The one answer for every walk a play's
    login can reach (dev/changelog/1765)."""
    return accounts if accounts is not None else allowed_account_ids(fcfg)


#: Wrong logins from one address, inside the window, before it is refused. Its own counter,
#: never the web login's (app/auth.py::web_login), so a lockout here never locks anyone out of
#: ChannelBin's own pages. Higher than the web login's 5 because an IPTV player holding an old
#: password asks for the guide, the channel list and a logo per channel in one burst
#: (dev/changelog/1761). How long a lockout lasts is auth.LOCKOUT_STEPS, longer each time
#: (dev/changelog/1774).
LOGIN_MAX_FAILURES = 10
LOGIN_LOCKOUT_WINDOW = timedelta(minutes=15)
#: Wrong logins a minute, from every address together, at which the output says someone is
#: guessing. An alarm only: nobody is refused by it (FailureTracker). One player holding an old
#: password stops at LOGIN_MAX_FAILURES, so this many takes several addresses at once
#: (dev/changelog/1769).
LOGIN_ALARM_PER_MINUTE = 30
login_failures = FailureTracker(LOGIN_MAX_FAILURES, LOGIN_LOCKOUT_WINDOW,
                                alarm_max=LOGIN_ALARM_PER_MINUTE)


def feed_login_for(fcfg: dict, username, password) -> Optional[FeedLogin]:
    """The login an IPTV player's credentials name, or None. None for every cause - the output
    off, an unknown username, a login turned off, a wrong password - so the caller answers them
    all alike (section 6.1). Every path compares a password in constant time; an unknown
    username still costs the same database lookup a known one does."""
    if not is_enabled(fcfg):
        return None
    if not isinstance(username, str) or not isinstance(password, str):
        return None
    from .database import OutputFeedLogin
    # Read BEFORE the row: a change committed after the row was read moves the count after
    # this read too, so a play this login starts is refused when it registers (_LoginRoom).
    counts = _login_generation()
    row = OutputFeedLogin.query.filter_by(username=username).first()
    stored = row.password if row is not None and row.enabled else ''
    if not hmac.compare_digest(stored.encode(), password.encode()) or not stored:
        return None
    return _feed_login_of(row, counts)


def feed_login_by_id(fcfg: dict, login_id) -> Optional[FeedLogin]:
    """The login a paired TV belongs to (app/player_api.py), or None for every cause
    feed_login_for() answers None for: the output off, no such login, a login turned off. The TV
    proved who it is with its own token, so no password is compared here."""
    if not is_enabled(fcfg) or login_id is None:
        return None
    from . import db
    from .database import OutputFeedLogin
    counts = _login_generation()   # before the row, as feed_login_for() reads it
    row = db.session.get(OutputFeedLogin, login_id)
    if row is None or not row.enabled:
        return None
    return _feed_login_of(row, counts)


def has_login() -> bool:
    """Whether there is any login at all, on or off: the output cannot be turned on with none,
    and its page is "not set up yet" until there is one (dev/changelog/1781)."""
    from .database import OutputFeedLogin
    return OutputFeedLogin.query.first() is not None


def login_taken(username: str, except_login_id: Optional[int] = None) -> bool:
    """Whether `username` is already another login's. Two logins with one username could not be
    told apart by the gate."""
    from .database import OutputFeedLogin
    q = OutputFeedLogin.query.filter_by(username=username)
    if except_login_id is not None:
        q = q.filter(OutputFeedLogin.id != except_login_id)
    return q.first() is not None


def generated_password() -> str:
    return ''.join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(GENERATED_PASSWORD_LENGTH))


def max_streams_problem(value) -> str:
    """Why `value` cannot be a login's stream limit, or ''."""
    low, high = MAX_STREAMS_BOUNDS
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 'The number of streams at once must be a whole number.'
    if n < low or n > high:
        return f'The number of streams at once must be between {low} and {high}.'
    return ''


#: The login the tune-in on this thread came in on, for the lines a refusal or a redirect
#: writes to Recent plays: every one of those is written inside the tune-in's own call
#: (_begin, redirect_play), which sets this for its duration.
_tuning_login: contextvars.ContextVar = contextvars.ContextVar('output_feed_tuning_login',
                                                              default=None)


#: And whether it came in on the public port (app/public_listener.py), set by _begin
#: for the same duration.
_tuning_public: contextvars.ContextVar = contextvars.ContextVar('output_feed_tuning_public',
                                                               default=False)


#: And the TV it is for, when a ChannelBin TV app asked (PlayDevice), set by _begin for
#: the same duration.
_tuning_device: contextvars.ContextVar = contextvars.ContextVar('output_feed_tuning_device',
                                                               default=None)


def _tuning_log_name() -> Optional[str]:
    login = _tuning_login.get()
    return login.log_name if login is not None else None


def _tuning_login_id() -> Optional[int]:
    """The tune-in's login's row id (FeedLogin.feed_login_id), for the watch totals a redirect
    moves (_write_plays); None for a play with no login."""
    login = _tuning_login.get()
    return login.feed_login_id if login is not None else None


def _tuning_accounts() -> Optional[frozenset]:
    """The tune-in's login's own accounts (FeedLogin.accounts), for a play built without the
    login in hand - a waiting screen, an Up next picture, a card - so the first thing it asks
    again is already held to them. None for the output's list."""
    login = _tuning_login.get()
    return login.accounts if login is not None else None


def _on_login(name: Optional[str]) -> str:
    """The fragment every Viewer log line puts after the player's address to say who it was:
    ' on login <username>', or '' for a play with no login (a preview, a picture of its own)."""
    return f' on login {name}' if name else ''


def _tuning_always_relayed() -> bool:
    """Whether the tune-in on this thread is relayed in every mode: one on the public port, one
    on a login not sent straight to the provider (relays_for), or a paired TV's (PlayDevice)."""
    login = _tuning_login.get()
    return (_tuning_public.get() or _tuning_device.get() is not None
            or (login is not None and not login.provider_direct))


#: The lowest and highest value each numeric setting takes. A number outside is moved to the
#: nearest end by the save, and the page's fields carry the same pair.
SETTING_BOUNDS = {
    'xmltv_days': (1, 14),
    'max_viewers': (1, 99),
    'reserve_seconds': (0, 120),
    'idle_seconds': (1, 3600),
    'max_session_hours': (1, 168),
    'buffer_mb': (1, 1024),
    'sports_before_minutes': (0, 720),
    'sports_after_minutes': (0, 720),
}


def guide_days(fcfg: dict) -> int:
    """How many days of guide the output sends (xmltv_days, 3 when unset), held to SETTING_BOUNDS.
    A numbered sports channel with no game inside them is left out of the channel list too
    (dev/changelog/1621)."""
    low, high = SETTING_BOUNDS['xmltv_days']
    try:
        days = int(fcfg.get('xmltv_days') or 3)
    except (TypeError, ValueError):
        log.warning('integrations.output_feed.xmltv_days is not a whole number (%r); using 3', fcfg.get('xmltv_days'))
        days = 3
    return min(high, max(low, days))


def guide_horizon(cfg=None) -> timedelta:
    """How far past now the guide the output sends reaches: a game starting past it is in no IPTV
    player's cached guide, so a league's layout may still move it (sports_feed.place_league_events,
    dev/changelog/1684)."""
    return timedelta(days=guide_days(feed_config(cfg)))


def sports_window(fcfg: dict) -> tuple:
    """(before, after): how far ahead of a game's listing and past its end a sports channel plays
    the channel that lists it (sports_feed.playing_now, dev/changelog/1529). A missing key is 0,
    which is the listing's own time; a hand-edited value is held to SETTING_BOUNDS."""
    out = []
    for key in ('sports_before_minutes', 'sports_after_minutes'):
        low, high = SETTING_BOUNDS[key]
        try:
            minutes = int(fcfg.get(key) or 0)
        except (TypeError, ValueError):
            log.warning('integrations.output_feed.%s is not a whole number (%r); using 0', key, fcfg.get(key))
            minutes = 0
        out.append(timedelta(minutes=min(high, max(low, minutes))))
    return tuple(out)


def mode_of(fcfg: dict) -> str:
    mode = fcfg.get('mode') or MODE_PROXY
    return mode if mode in MODES else MODE_PROXY


def relays(fcfg: dict, feed_id: int) -> bool:
    """Whether a play of `feed_id` goes through ChannelBin (a relay session) rather than a 302
    to the provider. Decided by the feed id's kind alone, so it costs no query: in mixed mode
    a group and a sports channel are relayed, because failover and a waiting screen handing
    over happen during a play, where a redirected TV is out of ChannelBin's reach."""
    mode = mode_of(fcfg)
    if decode_feed_id(feed_id)[0] in (KIND_UP_NEXT, KIND_PIP):
        # ChannelBin's own picture is the only thing an Up next channel plays, and a
        # picture-in-picture channel has no one provider stream to send a player to.
        return True
    if mode == MODE_PROXY:
        return True
    if mode == MODE_REDIRECT:
        return False
    if mode == MODE_MIXED:
        # A channel in a category is a plain channel under another id (17.9, 18.3); a group in
        # one fails over like any group, so it is relayed. Every kind is named.
        kind = decode_feed_id(feed_id)[0]
        if kind in SINGLE_KINDS:
            return False
        if kind in (*MERGED_KINDS, KIND_SPORTS):
            return True
        raise ValueError(f'Unknown feed id kind "{kind}"')
    raise ValueError(f'Unknown feed mode "{mode}"')


def relays_for(fcfg: dict, feed_id: int, login: FeedLogin, public: bool = False) -> bool:
    """relays() for one login's tune-in. A login is always relayed, whatever the mode, unless its
    owner turned on `provider_direct` for it, and any tune-in on the public port
    (`public`, app/public_listener.py) is relayed whatever the login says: a redirect sends the
    player to the provider's own stream URL, which carries the owner's provider username and
    password, and puts the provider account on that player's address (dev/changelog/1760, 1761,
    1781)."""
    return public or not login.provider_direct or relays(fcfg, feed_id)


def seen_in_mode(session: 'RelaySession', mode: str) -> bool:
    """Whether Watching now lists `session` in `mode`. In redirect mode ChannelBin's own
    pictures, the plays of every login not sent straight to the provider and every play on the
    public port are relayed all the same; anything else live then is from before a change of
    mode."""
    if mode in (MODE_PROXY, MODE_MIXED):
        return True
    if mode == MODE_REDIRECT:
        return session.own_picture or session.always_relayed
    raise ValueError(f'Unknown feed mode "{mode}"')


def relays_some(fcfg: dict) -> bool:
    """Whether any play goes through ChannelBin in this mode (proxy, mixed)."""
    return mode_of(fcfg) != MODE_REDIRECT


def redirects_some(fcfg: dict) -> bool:
    """Whether any play is sent straight to the provider in this mode (redirect, mixed)."""
    return mode_of(fcfg) != MODE_PROXY


def allowed_account_ids(fcfg: dict) -> Optional[frozenset]:
    """The accounts the feed may serve from, or None for all (section 5.3)."""
    ids = fcfg.get('accounts') or []
    out = set()
    for raw in ids:
        try:
            out.add(int(raw))
        except (TypeError, ValueError):
            continue
    return frozenset(out) or None


def held_seats_map(fcfg: dict) -> dict:
    """{account_id: seats} from the config's `held_seats`, tolerant of the string keys a
    YAML or JSON round trip leaves behind."""
    out = {}
    for raw_id, raw_n in (fcfg.get('held_seats') or {}).items():
        try:
            account_id, n = int(raw_id), int(raw_n)
        except (TypeError, ValueError):
            continue
        if n > 0:
            out[account_id] = n
    return out


def held_seats_now(account_ids, cfg=None) -> dict:
    """{account_id: seats the IPTV player may be using} for `account_ids` (None: every account),
    non-empty only while the feed is on in a mode that redirects (redirect, mixed) - the one
    reader connection_limits subtracts from, which nets out the seats relayed plays already
    hold. `cfg` is the caller's already-loaded config; a caller in a loop hands it in."""
    fcfg = feed_config(cfg)
    if not is_enabled(fcfg) or not redirects_some(fcfg):
        return {}
    held = held_seats_map(fcfg)
    if account_ids is None:
        return held
    wanted = {a for a in account_ids if a is not None}
    return {a: n for a, n in held.items() if a in wanted}


def held_seats_problem(held: dict, cfg: dict) -> str:
    """Why `held` ({account id: connections recordings leave alone}) cannot be saved, or ''.
    A number above what the account allows would leave recordings nothing and still not
    give the IPTV player more than the provider does; an id that names no account is a typo.
    The one check, for the Settings page and the IPTV Output page alike."""
    from .database import Account
    wanted = {}
    for raw_id, raw_n in (held or {}).items():
        account_id, n = int(raw_id), int(raw_n)
        if n > 0:
            wanted[account_id] = n
    if not wanted:
        return ''
    accounts = Account.query.filter(Account.id.in_(list(wanted))).all()
    limits = connlim.limits_for_accounts(
        accounts, (cfg.get('accounts') or {}).get('default_max_connections', 1))
    names = {a.id: a.name for a in accounts}
    for account_id, n in sorted(wanted.items()):
        if account_id not in names:
            return f'There is no account with id {account_id}.'
        if n > limits[account_id]:
            return (f'{names[account_id]} allows {counted(limits[account_id], "connection")} at once, '
                    f'so recordings cannot leave {n} alone.')
    return ''


def reserve_fits(fcfg: dict) -> bool:
    """Whether `buffer_mb` can hold `reserve_seconds` at RESERVE_BYTES_PER_SECOND with
    RESERVE_RING_SHARE to spare - the settings validation and the readiness check."""
    try:
        buffer_mb = float(fcfg.get('buffer_mb') or 0)
        reserve = float(fcfg.get('reserve_seconds') or 0)
    except (TypeError, ValueError):
        return False
    if buffer_mb <= 0:
        return False
    return reserve * RESERVE_BYTES_PER_SECOND <= buffer_mb * 1024 * 1024 * RESERVE_RING_SHARE


def max_reserve_seconds(buffer_mb) -> int:
    """The largest `reserve_seconds` `buffer_mb` holds, for the validation's message."""
    try:
        return int(float(buffer_mb) * 1024 * 1024 * RESERVE_RING_SHARE // RESERVE_BYTES_PER_SECOND)
    except (TypeError, ValueError):
        return 0


# ── Feed ids ───────────────────────────────────────────────────────────────────────────────

KIND_CHANNEL = 'channel'
KIND_GROUP = 'group'
KIND_SPORTS = 'sports'
KIND_UP_NEXT = 'up_next'
KIND_PIP = 'pip'
KIND_DYNAMIC = 'dynamic'
#: A channel group in a dynamic category (17.13): one channel on the TV that plays the group's
#: best member and fails over, under the member row's own feed id.
KIND_DYNAMIC_GROUP = 'dynamic_group'
#: Both kinds of row a dynamic category holds.
DYNAMIC_KINDS = (KIND_DYNAMIC, KIND_DYNAMIC_GROUP)
#: A single channel, and a merged channel, in a category of the owner's own (18): what a person
#: put there or a collection they put there brings, under that place's own feed id.
KIND_LISTED = 'listed'
KIND_LISTED_GROUP = 'listed_group'
LISTED_KINDS = (KIND_LISTED, KIND_LISTED_GROUP)
#: Every kind that is one of the provider's channels, and every kind that is a merged channel,
#: whichever place it is listed from. A branch about what plays asks these; one about the place
#: names the kinds.
SINGLE_KINDS = (KIND_CHANNEL, KIND_DYNAMIC, KIND_LISTED)

#: ChannelBin's own channels, whose programs guide_programs() works out instead of reading listings.
OWN_GUIDE_KINDS = (KIND_SPORTS, KIND_UP_NEXT, KIND_PIP)
MERGED_KINDS = (KIND_GROUP, KIND_DYNAMIC_GROUP, KIND_LISTED_GROUP)

#: Where sports channels' feed ids start. Channels and groups between them use every integer
#: from 0 up and may never be renumbered (an IPTV player caches them), so the third kind takes a
#: range they cannot reach in practice: the first channel id that would land here is
#: 500,000,000. Below 2**31, since an Xtream client reads a stream id as a 32-bit integer.
SPORTS_FEED_BASE = 1_000_000_000
#: Where the feed ids of the channels in the owner's own categories start (18.3): this plus the
#: output_listings row id, and the merged channels' the same way in a range of their own, so the
#: id alone says how it plays. Both are cut from the top half of the sports range, whose ids are
#: sports_feed_channels row ids and use the first few hundred.
LISTED_FEED_BASE = 1_250_000_000
LISTED_GROUP_FEED_BASE = 1_375_000_000
#: Where Up next channels' feed ids start (dev/changelog/1614): the one for everything followed
#: is this number, a league's is this plus its row id. Leaves sports channels 500,000,000 ids,
#: has 250,000,000 of its own up to DYNAMIC_FEED_BASE, and stays below 2**31.
UP_NEXT_FEED_BASE = 1_500_000_000
#: Where the feed ids of a dynamic category's channels start (DESIGN-output-feed.md 17.4): this
#: plus the output_dynamic_members row id, the top half of what was the Up next range, whose ids
#: are a league's row id and use the first few hundred. A channel that is also a guide row has
#: both ids, one per place it is listed.
DYNAMIC_FEED_BASE = 1_750_000_000
#: Where the feed ids of a channel group in a dynamic category start (17.13): this plus the
#: output_dynamic_members row id. The same table's ids in a range of their own, so the id alone
#: says the row plays as a group (mixed mode relays it, with no query). Leaves channel members
#: 125,000,000 ids and group members as many.
DYNAMIC_GROUP_FEED_BASE = 1_875_000_000
#: Where picture-in-picture channels' feed ids start (dev/docs/DESIGN-pip-channels.md 4.2): a
#: row's channel is this plus twice its id, its swapped copy one more. Leaves Up next channels
#: 500,000,000 ids, and stays below 2**31 for 73 million rows.
PIP_FEED_BASE = 2_000_000_000


def feed_id_for_channel(provider_channel_id: int) -> int:
    """A plain channel's feed id: twice its PROVIDER channel's id, never an account's row's
    (DESIGN-provider-lineups.md 9.4, dev/changelog/2036). A provider channel's id is never
    issued again, so the id a player caches survives any one account's row being deleted."""
    return 2 * provider_channel_id


def feed_id_of(channel) -> Optional[int]:
    """feed_id_for_channel() for a loaded channel row, None for one that names no provider
    channel yet (a row a sync inserted a moment before the fold stamps it)."""
    pc = getattr(channel, 'provider_channel_id', None)
    return feed_id_for_channel(pc) if pc is not None else None


def guide_row_of(provider_channel_id):
    """The Channel a provider channel's own guide row shows as, its lead carrier
    (channel_groups.own_guide_row_expr()), None when the channel is not its own guide row or
    the id names nothing. An id that was merged into another channel is answered as that
    channel (provider_channels.resolve()). One query for a channel that was never merged and
    has a guide row."""
    from .channel_groups import own_guide_row_expr
    from .database import Channel
    if provider_channel_id is None:
        return None
    row = Channel.query.filter(Channel.provider_channel_id == provider_channel_id,
                               own_guide_row_expr()).first()
    if row is None:
        from .provider_channels import resolve
        now = resolve(provider_channel_id)
        if now is None or now == provider_channel_id:
            return None
        row = Channel.query.filter(Channel.provider_channel_id == now,
                                   own_guide_row_expr()).first()
    return row


def carrier_accounts(provider_channel_ids, cfg=None) -> dict:
    """{provider channel id: frozenset of the accounts that carry it}, counting only rows the
    provider still lists (duplicate_streams.missing_expr()): the accounts a play of it could
    come from, which is what an account list is asked about. `provider_channel_ids` is a
    SELECT of ids, so this is one query however many channels it names."""
    from . import db
    from .database import Channel
    from .duplicate_streams import missing_expr
    out = {}
    for pc, account_id in (db.session.query(Channel.provider_channel_id, Channel.account_id)
                           .filter(Channel.provider_channel_id.in_(provider_channel_ids),
                                   ~missing_expr(cfg)).distinct()):
        out.setdefault(pc, set()).add(account_id)
    return {pc: frozenset(ids) for pc, ids in out.items()}


def _left_out_by_accounts(accounts: frozenset, allowed) -> str:
    """Why a plain channel carried by `accounts` is not offered under `allowed` (None for no
    list), '' when it is: no account that carries it is one the list has."""
    if allowed is None or accounts & allowed:
        return ''
    return LEFT_OUT_LOGIN_ACCOUNT if isinstance(allowed, LoginAccounts) else LEFT_OUT_ACCOUNT


def feed_id_for_group(group_id: int) -> int:
    return 2 * group_id + 1


def feed_id_for_sports(row_id: int) -> int:
    return SPORTS_FEED_BASE + row_id


def feed_id_for_up_next(number: int) -> int:
    """`number` is sports_up_next.UpNext.number: 0 for everything followed, else a row id."""
    return UP_NEXT_FEED_BASE + number


def feed_id_for_dynamic(member_id: int, group: bool = False) -> int:
    """The feed id of a dynamic category's member row: `group` for one that names a channel
    group (output_dynamic_members.group_id)."""
    return (DYNAMIC_GROUP_FEED_BASE if group else DYNAMIC_FEED_BASE) + member_id


def feed_id_for_listing(listing_id: int, group: bool = False) -> int:
    """The feed id of a channel in a category of the owner's own (output_listings): `group` for a
    merged channel."""
    return (LISTED_GROUP_FEED_BASE if group else LISTED_FEED_BASE) + listing_id


def feed_id_for_pip(row_id: int, swapped: bool = False) -> int:
    return PIP_FEED_BASE + 2 * row_id + (1 if swapped else 0)


def pip_swapped(feed_id: int) -> bool:
    """Whether a picture-in-picture feed id is the row's swapped copy."""
    return feed_id >= PIP_FEED_BASE and bool((feed_id - PIP_FEED_BASE) % 2)


def decode_feed_id(feed_id: int):
    """(kind, row id) for a feed id - no table needed, which is the point (section 3.3). A
    plain channel's row id is its provider channel's (feed_id_for_channel()). An Up
    next channel's "row id" is its number: 0 for everything followed. A picture-in-picture
    channel and its swapped copy decode to the same row; pip_swapped() says which it is. A
    dynamic category's channel decodes to its output_dynamic_members row, which names the
    channel, and a channel group in one to the row that names the group. A channel in a category
    of the owner's own decodes to its output_listings row the same way."""
    if feed_id >= PIP_FEED_BASE:
        return KIND_PIP, (feed_id - PIP_FEED_BASE) // 2
    if feed_id >= DYNAMIC_GROUP_FEED_BASE:
        return KIND_DYNAMIC_GROUP, feed_id - DYNAMIC_GROUP_FEED_BASE
    if feed_id >= DYNAMIC_FEED_BASE:
        return KIND_DYNAMIC, feed_id - DYNAMIC_FEED_BASE
    if feed_id >= UP_NEXT_FEED_BASE:
        return KIND_UP_NEXT, feed_id - UP_NEXT_FEED_BASE
    if feed_id >= LISTED_GROUP_FEED_BASE:
        return KIND_LISTED_GROUP, feed_id - LISTED_GROUP_FEED_BASE
    if feed_id >= LISTED_FEED_BASE:
        return KIND_LISTED, feed_id - LISTED_FEED_BASE
    if feed_id >= SPORTS_FEED_BASE:
        return KIND_SPORTS, feed_id - SPORTS_FEED_BASE
    if feed_id % 2:
        return KIND_GROUP, (feed_id - 1) // 2
    return KIND_CHANNEL, feed_id // 2


#: The longest chain of replacements successor_feed_id() follows (A by B, then B by C, ...).
SUCCESSOR_HOPS = 8


def successor_feed_id(feed_id: int) -> int:
    """The feed id a play of `feed_id` is answered on: `feed_id` itself, unless it names a
    channel that gave its own guide row to the channel that replaced it, when it is that
    channel's, followed through a chain (DESIGN-channel-successors.md 8.3). A player's
    favorites are keyed on the id, so a replaced channel keeps playing for a player that has
    not reloaded its list; the catalog lists only the new id. The answer ends when the old row
    is deleted (its link no longer names it, and the id may be re-issued) or the replacement is
    undone (the link is gone). A channel with its own guide row returns at the first read, which
    resolve_play() then finds in the session, so a normal play pays nothing. Requires an app
    context."""
    kind, row_id = decode_feed_id(feed_id)
    if kind != KIND_CHANNEL:
        return feed_id
    from .channel_successors import guide_successor_id
    from .database import Channel
    from . import db
    seen, current = {row_id}, row_id
    for _ in range(SUCCESSOR_HOPS):
        if guide_row_of(current) is not None:
            break
        # No row of it is a guide row: the first of its rows that gave its guide row to a
        # replacement says where it went.
        nxt = None
        for (cid,) in db.session.query(Channel.id).filter(Channel.provider_channel_id == current).order_by(Channel.id):
            new_row = guide_successor_id(cid)
            new = db.session.get(Channel, new_row) if new_row is not None else None
            if new is not None and new.provider_channel_id is not None:
                nxt = new.provider_channel_id
                break
        if nxt is None or nxt in seen:
            break
        seen.add(nxt)
        current = nxt
    if current == row_id:
        return feed_id
    new_id = feed_id_for_channel(current)
    log.info('IPTV output: feed id %d is provider channel %d, whose guide row was given to the '
             'channel that replaced it - answered with provider channel %d (feed id %d)',
             feed_id, row_id, current, new_id)
    return new_id


# ── The catalog ────────────────────────────────────────────────────────────────────────────

@dataclass
class FeedRow:
    """One channel as the IPTV player sees it. `row` is the Channel, ChannelGroup or
    sports_feed.Served behind it, `listings_provider_channel_id` the provider channel whose
    guide fills it (None for a sports channel, whose guide is its schedule; a guide is the
    provider channel's, dev/changelog/2039), `logo_channel_id` the channel
    whose logo it shows (None when it has none, and for ChannelBin's own channels, which
    show ChannelBin's) - see logo_url()."""
    feed_id: int
    kind: str
    num: int
    name: str
    category: str
    logo_channel_id: Optional[int]
    row: object = field(repr=False)
    listings_provider_channel_id: Optional[int]
    members: list = field(default_factory=list, repr=False)
    # False when a person took the row off the output (set_on_output).
    on_output: bool = True
    # Why the row is not offered at all though its switch is on, '' when it is: its account
    # is one the output may not play from.
    left_out: str = ''
    # Why a play of it would be refused right now, '' when one would start.
    why_none: str = ''
    # The channel a play would start from right now, for the page's view only (`everything`):
    # the channel itself, or the member a group would pick. None when nothing would play.
    plays: object = field(default=None, repr=False)
    # The output category it is in (output_arrangement.arrange()): the `category_id` a player is
    # sent and caches. 0 until arranged.
    category_id: int = 0
    # The name an IPTV player is sent (output_arrangement.arrange()): the owner's output name
    # for the channel or group, else `name`. The answers a player gets send it, and the owner's
    # pages show it beside `name`; `name` stays the real one, which everything else reads
    # (DESIGN-output-feed.md 16.7).
    sent_name: str = ''
    # The output_items row it is placed by, 0 when none is recorded.
    item_id: int = 0
    # The category name it arrives with now (output_arrangement.arrange()), which `category`
    # replaced with the one it is placed in: Channels on the IPTV output says when the two differ.
    arrives_in: str = ''
    # A sports channel's icon: the stored name of its team's or league's downloaded badge, '' for
    # ChannelBin's own (_set_sports_logos, dev/changelog/1857).
    logo_file: str = ''
    # Whether the category it is placed in is hidden from every player
    # (output_arrangement.arrange(), DESIGN-output-feed.md 16.10). Its own meaning: never
    # `on_output`, which is the row's own switch, and never `left_out`, which a login's own
    # accounts overwrite.
    category_hidden: bool = False
    # The output category that holds this place of it, for a channel in a category built on a
    # collection (DYNAMIC_KINDS, whose one item is keyed on it) or in one of the owner's own
    # (LISTED_KINDS): what a login picks whole (category_pick()). 0 for every other row.
    dynamic_category: int = 0
    # For LISTED_KINDS: the entry that brings it (output_entries, its item's key), the
    # collection's name when that entry is one, and the name the owner gave it in this category.
    entry_id: int = 0
    entry_name: str = ''
    given_name: str = ''
    # For LISTED_KINDS: the state and the reason the category's bar holds it back with, '' while
    # it does not (output_listings.held_state). Its own meaning, never `left_out`, which a login's
    # own accounts overwrite.
    held_state: str = ''
    held_back: str = ''
    # For a plain channel (SINGLE_KINDS): the accounts that carry its stream
    # (carrier_accounts()), which is what an account list is asked about. Empty for every
    # other kind.
    accounts: frozenset = frozenset()

    def __post_init__(self):
        if not self.sent_name:
            self.sent_name = self.name

    @property
    def offered(self) -> bool:
        return self.on_output and not self.left_out and not self.category_hidden and not self.held_state


#: Why a channel whose switch is on is still not offered (FeedRow.left_out).
LEFT_OUT_ACCOUNT = 'no account that carries it is one the IPTV output is allowed to play from'
#: Why a play of a row a person took off the output is refused (Play.why_none).
WHY_TAKEN_OFF = 'it was taken off the IPTV output'
#: Why a channel is not on the list of a login with its own accounts (FeedRow.left_out), and why
#: its play is refused (Play.why_none) (dev/changelog/1765).
LEFT_OUT_LOGIN_ACCOUNT = "no account that carries it is one of this IPTV output login's own accounts"
WHY_LOGIN_ACCOUNT = LEFT_OUT_LOGIN_ACCOUNT
#: Why a picture-in-picture channel is not on the list of a login with its own accounts, and why
#: its play is refused: its pictures are shared by everyone watching it, from the output's list.
LEFT_OUT_PIP_OWN_ACCOUNTS = ("its pictures are shared by everyone watching it and come from the IPTV "
                             "output's accounts, and this IPTV output login plays only from its own")
WHY_PIP_OWN_ACCOUNTS = LEFT_OUT_PIP_OWN_ACCOUNTS
#: Why a channel a category of the owner's own lists is not sent from there: the TV Guide's row of
#: the same channel was moved into that category, and inside one category it is sent once.
LEFT_OUT_TWICE = 'the same channel was moved into this category from the TV Guide, and is sent from there'
#: The two reasons a login's own accounts leave a row out (left_out_for_login).
LOGIN_LEFT_OUT = (LEFT_OUT_LOGIN_ACCOUNT, LEFT_OUT_PIP_OWN_ACCOUNTS)


#: Why a candidate was passed over, for the sentence a play with none left gives (_sports_member).
_DROP_RECORDING = 'recording'   # a group with no member that has Recording on
_DROP_BLOCKED = 'blocked'       # on an account blocked right now
_DROP_ALLOWED = 'allowed'       # on an account the output may not serve from
_DROP_LOGIN = 'login_accounts'  # on an account outside the play's login's own (LoginAccounts)
_DROP_FAILED = 'failed'         # already failed this play
_DROP_NO_PICTURE = 'no_picture' # its latest check got sound and no picture
_DROP_GONE = 'gone'             # its channel or group was removed while the play was worked out
_DROP_OTHER_GAME = 'other_game' # a group whose members with Recording on all show something else
_DROP_KEPT_OFF = 'kept_off'     # a copy a "this copy only" answer keeps off the game
#: Said on a play that takes a row a "this copy only" answer keeps off its game, because
#: nothing else could be used: a last resort, never a refusal, as a recording's is
#: (recorder.NOTE_KEPT_OFF_LAST_RESORT, dev/changelog/2045).
PICKED_KEPT_OFF = ('You kept this copy off this game, and no other channel carrying it could be '
                   'used, so it plays rather than nothing.')

#: Said on a play that takes a channel a person set to be tried last (channel_avoids.tried_last()).
PICKED_LAST = ('You set this channel to be tried last, and no other channel carrying the game at its start '
               'could be used, so it plays rather than nothing.')

#: Said on a play that takes a channel like one a person marked for its game (channel_likeness).
PICKED_LIKE = ('This channel is like one you marked for this game, and no other channel carrying the game could be '
               'used, so it plays rather than nothing.')

_GROUP_WHY = {
    _DROP_RECORDING: 'no channel in the merged channel has Recording on',
    _DROP_BLOCKED: 'every channel in the merged channel is on a blocked account',
    _DROP_ALLOWED: 'every channel in the merged channel is on an account the IPTV output is not allowed to serve from',
    _DROP_LOGIN: "every channel in the merged channel is on an account outside this IPTV output login's own accounts",
}


def _group_why(group, why: str) -> str:
    """_GROUP_WHY's words for a group with nothing to play. A group whose channels with
    Recording on are all on none of the subscriptions says that, since "no channel has
    Recording on" would send a person to a switch that is already on
    (DESIGN-provider-lineups.md 4.2)."""
    if why == _DROP_RECORDING and any(
            m.recording_enabled and m.channel is not None and m.channel.stream_carried is False
            for m in group.memberships):
        return ('none of your accounts lists a channel in the merged channel that has '
                'Recording on right now')
    return _GROUP_WHY[why]


#: While a walk re-asks what a play can move to (_resolve_again, move_by_hand): the channel rows
#: the resolvers left out before any ranking, for the next stretch to name with the ones the
#: walk tried (_note_left_out, dev/changelog/2362). None outside a walk, where nothing is kept.
_left_out_rows: contextvars.ContextVar = contextvars.ContextVar('output_feed_left_out_rows',
                                                                default=None)


def _leave_out(rows, why: str) -> None:
    """A resolver's filter point: `rows` (channel rows) are out of this pick for `why`, a
    _DROP_BLOCKED or _DROP_LOGIN. Memory only, and nothing at all outside a walk."""
    kept = _left_out_rows.get()
    if kept is None:
        return
    for row in rows:
        kept.setdefault(row.id, (row, why))


def _drop_allowed(allowed) -> str:
    """The _DROP_* for a channel the account list `allowed` leaves out: the login's own when it
    is one (LoginAccounts), so the refusal names whose list it was, else the output's."""
    return _DROP_LOGIN if isinstance(allowed, LoginAccounts) else _DROP_ALLOWED


def _members_for_feed(group, blocked, allowed, game=None):
    """A group's members the feed may play, in the order a recording drops them: blocked
    accounts first (account_blocks.split_blocked), then the allowlist. `game` is, for a
    sports play, the members that may carry its game (auto_rules._Showing.members), and the
    rest go before anything else is asked (dev/changelog/1690). Returns (members, why none) -
    `why` is a _DROP_* naming the reason when the list is empty, else ''."""
    from .account_blocks import split_blocked
    from .channel_groups import recording_members
    members = recording_members(group.memberships)
    if not members:
        return [], _DROP_RECORDING
    if game is not None:
        members = [m for m in members if m.id in game]
        if not members:
            return [], _DROP_OTHER_GAME
    kept, skipped = split_blocked(members, blocked)
    _leave_out(skipped, _DROP_BLOCKED)
    if not kept:
        return [], _DROP_BLOCKED
    if allowed is not None:
        if isinstance(allowed, LoginAccounts):
            _leave_out([m for m in kept if m.account_id not in allowed], _DROP_LOGIN)
        kept = [m for m in kept if m.account_id in allowed]
        if not kept:
            return [], _drop_allowed(allowed)
    return kept, ''


def _logo_channel_id(channel, lineup_logo=None) -> Optional[int]:
    """The channel row whose logo route a feed row lists, None for one with no logo. A logo
    a lineup gives the row's channel (`lineup_logo`) is a logo: the route serves it first
    (logo_cache.serve_logo())."""
    if channel is None or not (lineup_logo or channel.logo_url or channel.logo_cache_path):
        return None
    return channel.id


#: The picture ChannelBin's own channels carry: Up next and picture-in-picture always, a sports
#: channel whose badge is off or not downloaded yet. A static file, so an IPTV player fetches it
#: with no login whether or not the password gate is on.
OWN_LOGO_FILE = 'img/logo/channelbin-favicon/android-chrome-512x512.png'
OWN_LOGO_PATH = '/static/' + OWN_LOGO_FILE


def logo_url(row: 'FeedRow', base_url: str, login: FeedLogin) -> str:
    """The logo a row lists: ChannelBin's own for its own channels, else the feed's logo route
    for the row's channel (routes/output_feed.py::logo), which serves the cached copy or fetches
    the provider's for it. Never the provider's URL itself, which may carry credentials, and
    never /api/channels/<id>/logo, which the password gate keeps from an IPTV player
    (dev/changelog/1618). The route's address carries `login`'s own credentials (dev/changelog/1760).

    A sports channel with a downloaded badge (`logo_file`) lists the sports logo route for it
    (routes/output_feed.py::sports_logo, dev/changelog/1857). The address names the picture, not
    the channel, so a player that keeps an icon by its address never shows an old one."""
    if row.kind == KIND_SPORTS and row.logo_file:
        return f'{base_url}/logo/{login.username}/{login.password}/sports/{row.logo_file}'
    if row.kind in (KIND_UP_NEXT, KIND_SPORTS, KIND_PIP):
        return f'{base_url}{OWN_LOGO_PATH}'
    if row.kind in SINGLE_KINDS + MERGED_KINDS:
        if row.logo_channel_id is None:
            return ''
        return f'{base_url}/logo/{login.username}/{login.password}/{row.logo_channel_id}'
    raise ValueError(f'unknown feed row kind {row.kind!r}')


def logo_channel(channel_id: int):
    """The Channel whose logo the feed's logo route may serve: one some feed row could carry,
    a channel in the TV Guide, a member of a group that is, or a channel a dynamic category
    or one of the owner's own has. None otherwise, so the route is never a way to make ChannelBin fetch any logo in a
    100k-channel catalog."""
    from . import db
    from .database import Channel, ChannelGroup, ChannelGroupMember, OutputDynamicMember, OutputListing
    from .dynamic_categories import on_output
    from .output_listings import listed_filter
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return None
    if channel.in_guide:  # guide-flag-read-ok: the same own-row test catalog() makes
        return channel
    if channel.provider_channel_id is not None and db.session.query(OutputDynamicMember.id).filter(
            on_output(),
            OutputDynamicMember.provider_channel_id == channel.provider_channel_id).first() is not None:
        return channel
    if channel.provider_channel_id is not None and db.session.query(OutputListing.id).filter(
            listed_filter(), OutputListing.provider_channel_id == channel.provider_channel_id).first() is not None:
        return channel
    # A member of a group that is in the guide, or that a dynamic category holds (17.13).
    in_category = (db.session.query(OutputDynamicMember.id)
                   .filter(on_output(), OutputDynamicMember.group_id == ChannelGroupMember.group_id).exists())
    in_own = (db.session.query(OutputListing.id)
              .filter(listed_filter(), OutputListing.group_id == ChannelGroupMember.group_id).exists())
    in_served_group = (db.session.query(ChannelGroupMember.id)
                       .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
                       .filter(ChannelGroupMember.provider_channel_id == channel.provider_channel_id,
                               ChannelGroupMember.provider_channel_id.isnot(None),
                               db.or_(ChannelGroup.in_guide.is_(True), in_category, in_own))
                       .first())
    return channel if in_served_group is not None else None


def logo_in_lineup(login: FeedLogin, channel_id: int) -> bool:
    """Whether the feed's logo route may serve channel `channel_id`'s logo to `login`: always
    for a login with every channel, else when the channel's own row or a group it is in is one
    of its channels - the only rows whose logo is that channel's (catalog()). All three are
    asked of the channel's provider channel. Five queries at most."""
    if not login.narrowed:
        return True
    from . import db
    from .database import Channel, ChannelGroupMember, OutputDynamicMember, OutputListing
    from .dynamic_categories import on_output
    from .output_listings import listed_filter
    pc = db.session.query(Channel.provider_channel_id).filter(Channel.id == channel_id).scalar()
    if pc is None:
        return False
    if login.offers(feed_id_for_channel(pc)):
        return True
    if any(login.offers(feed_id_for_dynamic(mid)) for (mid,) in
           OutputDynamicMember.query.with_entities(OutputDynamicMember.id).filter(
               on_output(), OutputDynamicMember.provider_channel_id == pc)):
        return True
    if any(login.offers(feed_id_for_listing(lid)) for (lid,) in
           OutputListing.query.with_entities(OutputListing.id).filter(
               listed_filter(), OutputListing.provider_channel_id == pc)):
        return True
    group_ids = [gid for (gid,) in ChannelGroupMember.query.with_entities(ChannelGroupMember.group_id)
                 .filter(ChannelGroupMember.provider_channel_id == pc)]
    if any(login.offers(feed_id_for_group(gid)) for gid in group_ids):
        return True
    if not group_ids:
        return False
    if any(login.offers(feed_id_for_dynamic(mid, group=True)) for (mid,) in
           OutputDynamicMember.query.with_entities(OutputDynamicMember.id)
           .filter(on_output(), OutputDynamicMember.group_id.in_(group_ids))):
        return True
    return any(login.offers(feed_id_for_listing(lid, group=True)) for (lid,) in
               OutputListing.query.with_entities(OutputListing.id)
               .filter(listed_filter(), OutputListing.group_id.in_(group_ids)))


def _group_lead(group, members, latest_by_channel, blocked):
    """The member whose category and logo a group's feed row carries: the pinned listings
    member, else the member the group would play now, else its first member."""
    from .channel_groups import guide_listings_member, serving_member
    pinned = guide_listings_member(group)
    if pinned is not None:
        return pinned
    if members:
        serving = serving_member(group, latest_by_channel, blocked_account_ids=blocked,
                                 members=members).member
        if serving is not None:
            return serving
    return next((m.channel for m in group.memberships if m.channel is not None), None)


def catalog(cfg=None, everything: bool = False, login: Optional[FeedLogin] = None,
            arrange_for: Optional[int] = None, arrangement=None) -> list:
    """Every feed row in the output's arrangement (output_arrangement.arrange(),
    DESIGN-output-feed.md 16): categories in their order, each one's channels in theirs, every
    row carrying its category's fixed id. The rows are built in the guide's order - the in-guide
    channels and groups by their shared guide_sort_order (channel_groups.guide_row_sort_key),
    then ChannelBin's own channels (_own_rows) - which is what something not yet arranged keeps.
    A fixed number of queries whatever the guide holds: the channels, the groups with their
    members and accounts, the members' latest health checks, the blocked accounts, the Up next
    channels, the sports channels, the dynamic categories' settings and their channels
    (_dynamic_rows), what the owner's own categories list (listed_rows), and the arrangement's
    two tables.

    A channel on an account the allowlist excludes is not served; a group is served even
    when nothing in it is playable right now - the play is what refuses, by name
    (FEED_NO_MEMBER), so the IPTV player's list does not silently shrink. A group's members are
    never listed individually: they are its failover set. A row a person took off the output
    is not served either, and takes no number, so the rows after it move up.

    `everything` is the IPTV Output page's view: the rows that are not offered come back too,
    with `num` 0 and the reason on the row (`on_output`, `left_out`), from the same queries.

    `login` narrows the answer to that login's lineup (FeedLogin.lineup, dev/changelog/1764)
    and the rows it leaves out (FeedLogin.excluded, dev/changelog/1787) before the numbering, so each login's channels are numbered 1 to n with no gaps; a feed id
    is the row's whatever the login. It also leaves out what the login's own accounts would
    (FeedLogin.accounts, left_out_for_login(), dev/changelog/1765). Ignored with `everything`,
    which is the owner's view. A login with anything of its own in the arrangement
    (FeedLogin.arranged) gets its own version, arranged before the narrowing and the numbering
    (DESIGN-output-feed.md 16.5, 16.6).

    `arrange_for`, a login id, is the Arrange page's view of one login: every row, as with
    `everything`, in that login's arrangement. `arrangement` is the page's own
    output_arrangement.Arrangement of the same login, handed to arrange() so the two agree on a
    sorted category's order."""
    from .output_arrangement import arrange
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    fcfg = feed_config(cfg)
    accounts = None if everything or login is None else login.accounts
    if arrange_for is None and login is not None and not everything and login.arranged:
        arrange_for = login.feed_login_id
    rows = arrange(guide_rows(fcfg, plays=everything, accounts=accounts) + _own_rows(everything, fcfg)
                   + _dynamic_rows(fcfg, accounts, plays=everything)
                   + listed_rows(cfg, accounts, plays=everything), arrange_for, arrangement)
    _set_sports_logos(rows, cfg, fcfg)
    if accounts is not None:
        for row in rows:
            row.left_out = left_out_for_login(row, accounts)
    narrow = login if login is not None and not everything else None
    offered = _once_each([row for row in rows if row.offered and (narrow is None or narrow.offers(row.feed_id))])
    for n, row in enumerate(offered, start=1):
        row.num = n
    return rows if everything else offered


def unarranged_rows(cfg=None) -> list:
    """Every feed row, offered or not, in the guide's order and with the category each arrives
    in, before any arrangement: what migration 159's backfill records as the first arrangement
    (output_arrangement.backfill())."""
    fcfg = feed_config(cfg)
    return guide_rows(fcfg) + _own_rows(True, fcfg)


def _dynamic_rows(fcfg: dict, accounts: Optional[frozenset] = None, plays: bool = False) -> list:
    """The channels the dynamic categories send (DESIGN-output-feed.md 17.3): every member that
    is in and not left out, each category's in its own sort, as KIND_DYNAMIC rows under the
    member's feed id, and a channel group among them as one KIND_DYNAMIC_GROUP row (17.13).
    arrange() groups them by their category's one item and keeps this order inside it. A
    channel member is a plain channel, shown as its provider channel's lead carrier, so the
    accounts allowlist and a login's own accounts leave it out as they would its guide row
    (17.10): when no account that carries it is on the list. A group is narrowed to its
    members on those accounts, as its guide row is. Its listings are the lead carrier's, a
    group's those of the member its guide row would show. `plays` fills each group's `plays`.
    Three queries with no group among the members and six with one, one with no dynamic
    category."""
    from . import db
    from .database import (Channel, OutputCategory, OutputDynamicCategory, OutputDynamicMember,
                           ProviderChannel)
    from .dynamic_categories import in_order, sent_filter
    from .output_arrangement import category_name
    settings = (db.session.query(OutputDynamicCategory, OutputCategory)
                .join(OutputCategory, OutputCategory.id == OutputDynamicCategory.category_id).all())
    if not settings:
        return []
    found = (db.session.query(OutputDynamicMember, Channel)
             .join(ProviderChannel, ProviderChannel.id == OutputDynamicMember.provider_channel_id)
             .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
             .filter(sent_filter()).all())
    group_members = OutputDynamicMember.query.filter(OutputDynamicMember.group_id.isnot(None), sent_filter()).all()
    make = _RowsInCategories(fcfg, accounts, plays, [ch for _m, ch in found],
                             db.session.query(OutputDynamicMember.provider_channel_id).filter(sent_filter()),
                             {m.group_id for m in group_members})
    # A member row is its collection's; its category is the one the collection is on the
    # output as.
    cat_of = {dyn.collection_id: cat.id for dyn, cat in settings}
    by_cat = {}
    for member, ch in found:
        by_cat.setdefault(cat_of.get(member.collection_id), []).append((member, ch))
    for member in group_members:
        # A member row whose group is gone is the teardown's to take (sweep_gone()).
        if member.group_id in make.groups:
            by_cat.setdefault(cat_of.get(member.collection_id), []).append((member, make.groups[member.group_id]))
    out = []
    for dyn, cat in sorted(settings, key=lambda pair: pair[1].id):
        name = category_name(cat)
        for member, held in in_order(by_cat.get(cat.id, []), dyn, lambda one: make.name_of(one[1])):
            is_group = member.group_id is not None
            out.append(make.row(held, feed_id_for_dynamic(member.id, group=is_group),
                                KIND_DYNAMIC_GROUP if is_group else KIND_DYNAMIC, name, dynamic_category=cat.id))
    return out


class _RowsInCategories:
    """Builds the feed rows of channels that are listed because a category holds them, and not
    because of a row in the TV Guide: the one place such a row is made, for a category built on a
    collection (_dynamic_rows) and one of the owner's own (listed_rows). Reads what every row needs
    once: for the channels two queries, for the merged channels three more, none for neither."""

    def __init__(self, fcfg: dict, accounts, plays: bool, channels: list, pcs_query, group_ids):
        from . import provider_lineups
        from .database import ChannelGroup
        self.allowed, self.plays = play_accounts(fcfg, accounts), plays
        self.carried_by = carrier_accounts(pcs_query) if channels else {}
        # A channel is listed, and sorted, under the name a lineup gives it.
        self.lineup_names = provider_lineups.named(ch.provider_channel_id for ch in channels)
        self.groups, self.latest, self.blocked = {}, {}, frozenset()
        if group_ids:
            from .channel_groups import blocked_account_ids_now, member_eager_options
            from .test_lookup import latest_tests_by_channel
            self.groups = {g.id: g for g in ChannelGroup.query.filter(ChannelGroup.id.in_(sorted(group_ids)))
                           .options(*member_eager_options(with_accounts=True))}
            self.blocked = blocked_account_ids_now()
            member_ids = {m.channel_id for g in self.groups.values() for m in g.memberships}
            self.latest = latest_tests_by_channel(list(member_ids)) if member_ids else {}

    def name_of(self, held) -> str:
        """The name a Channel or a ChannelGroup is listed under, before any the owner gave it."""
        from .database import Channel
        from .provider_lineups import shown_name
        return shown_name(self.lineup_names, held) if isinstance(held, Channel) else held.name

    def row(self, held, feed_id: int, kind: str, category: str, **more) -> 'FeedRow':
        """The row of `held`, a Channel for one of SINGLE_KINDS or a ChannelGroup for one of
        MERGED_KINDS. `more` is what the place adds."""
        if kind in MERGED_KINDS:
            from .channel_groups import guide_listings_member, serving_member
            members, why = _members_for_feed(held, self.blocked, self.allowed)
            lead = _group_lead(held, members, self.latest, self.blocked)
            listings = guide_listings_member(held) or lead
            playing = None
            if self.plays and members:
                playing = serving_member(held, self.latest, blocked_account_ids=self.blocked, members=members).member
            return FeedRow(feed_id=feed_id, kind=kind, num=0, name=held.name, category=category,
                           logo_channel_id=_logo_channel_id(lead), row=held,
                           listings_provider_channel_id=listings.provider_channel_id if listings else None,
                           members=members, why_none=_group_why(held, why) if why else '', plays=playing, **more)
        if kind not in SINGLE_KINDS:
            raise ValueError(f'unknown feed row kind {kind!r}')
        carriers = self.carried_by.get(held.provider_channel_id, frozenset()) | {held.account_id}
        left_out = _left_out_by_accounts(carriers, self.allowed)
        _name, lineup_logo = self.lineup_names.get(held.provider_channel_id) or (None, None)
        return FeedRow(feed_id=feed_id, kind=kind, num=0, name=self.name_of(held), category=category,
                       logo_channel_id=_logo_channel_id(held, lineup_logo), row=held,
                       listings_provider_channel_id=held.provider_channel_id, left_out=left_out,
                       plays=None if left_out else held, accounts=carriers, **more)


def listed_rows(cfg=None, accounts: Optional[frozenset] = None, plays: bool = False) -> list:
    """What the owner's own categories list (DESIGN-output-feed.md 18): each channel and merged
    channel in one now, its switch on or off, under that place's own feed id. arrange() places
    them by the entry that brings each, so a collection's stay together, here in name order. The
    same channel in two categories is two rows. Accounts narrow them as they do a dynamic
    category's (_dynamic_rows). One query when no category has anything put in it."""
    from . import db
    from .database import Channel, ChannelCollection, OutputCategory, OutputEntry, OutputListing, ProviderChannel
    from .output_arrangement import category_name, name_key
    from .output_listings import listed_filter
    listings = OutputListing.query.filter(listed_filter()).all()
    if not listings:
        return []
    channels = {ch.provider_channel_id: ch for ch in Channel.query
                .join(ProviderChannel, ProviderChannel.lead_channel_id == Channel.id)
                .join(OutputListing, OutputListing.provider_channel_id == ProviderChannel.id)
                .filter(listed_filter())}
    make = _RowsInCategories(feed_config(cfg), accounts, plays, list(channels.values()),
                             db.session.query(OutputListing.provider_channel_id).filter(
                                 listed_filter(), OutputListing.provider_channel_id.isnot(None)),
                             {r.group_id for r in listings if r.group_id is not None})
    names = {c.id: category_name(c) for c in OutputCategory.query.join(
        OutputListing, OutputListing.category_id == OutputCategory.id)}
    brought = dict(db.session.query(OutputEntry.id, ChannelCollection.name)
                   .join(ChannelCollection, ChannelCollection.id == OutputEntry.collection_id))
    found = []
    for one in listings:
        is_group = one.group_id is not None
        held = make.groups.get(one.group_id) if is_group else channels.get(one.provider_channel_id)
        if held is None or one.category_id not in names:
            continue    # gone under this read, or with no account carrying it: its teardown's
        row = make.row(held, feed_id_for_listing(one.id, group=is_group),
                       KIND_LISTED_GROUP if is_group else KIND_LISTED, names[one.category_id],
                       dynamic_category=one.category_id, entry_id=one.entry_id,
                       entry_name=brought.get(one.entry_id) or '', given_name=one.name or '',
                       on_output=one.off_at is None, held_state=one.held_state or '',
                       held_back=one.held_reason or '')
        found.append(((one.category_id, one.entry_id, name_key(one.name or row.name), one.id), row))
    found.sort(key=lambda pair: pair[0])
    return [row for _key, row in found]


def _once_each(offered: list) -> list:
    """`offered` without a channel that one category would send twice: listed there and also moved
    there as its TV Guide row, which is the one sent (D24: once, where it was put by hand). The
    other is marked with why. Asked of what this login is sent, so a guide row that is switched
    off, or not among a login's channels, never hides the listing."""
    moved_in = {(row.category_id, row.kind in MERGED_KINDS, row.row.id if row.kind == KIND_GROUP
                 else row.row.provider_channel_id) for row in offered if row.kind in (KIND_CHANNEL, KIND_GROUP)}
    out = []
    for row in offered:
        if row.kind in LISTED_KINDS and (row.category_id, row.kind in MERGED_KINDS, row.row.id if row.kind
                                         == KIND_LISTED_GROUP else row.row.provider_channel_id) in moved_in:
            row.left_out = LEFT_OUT_TWICE
            continue
        out.append(row)
    return out


def left_out_for_login(row: 'FeedRow', accounts: Optional[frozenset]) -> str:
    """Why `row` is not on the channel list of a login whose own accounts are `accounts` (None
    for the output's list, which leaves the row's own `left_out`): a channel none of them
    carries, and every picture-in-picture channel, whose pictures come from the output's
    list (WHY_PIP_OWN_ACCOUNTS). Reads only the row, so the IPTV Output page asks it per login
    over the one catalog it loads (dev/changelog/1765)."""
    if accounts is None:
        return row.left_out
    if row.kind in SINGLE_KINDS:
        return '' if row.accounts & accounts else LEFT_OUT_LOGIN_ACCOUNT
    if row.kind == KIND_PIP:
        return LEFT_OUT_PIP_OWN_ACCOUNTS
    if row.kind in (*MERGED_KINDS, KIND_SPORTS, KIND_UP_NEXT):
        return row.left_out
    raise ValueError(f'Unknown feed row kind "{row.kind}"')


def guide_rows(fcfg: dict, plays: bool = False, accounts: Optional[frozenset] = None) -> list:
    """The TV Guide's own feed rows, in its order, unnumbered and whether or not each is on the
    output: catalog()'s first half, and what a picture-in-picture channel's search is matched
    against (app/pip_channels.py), so the page and a tune-in cannot disagree about which
    channel a search names. `plays` fills each group's `plays`. `accounts` is a login's own
    account list, in place of the output's (play_accounts).

    A plain channel is a provider channel: one row per stream that has a row in the TV Guide,
    shown as its lead carrier (channel_groups.own_guide_row_expr()), under its provider channel's feed id and switch,
    and offered while any account that carries it is on the list (dev/changelog/2036). Six
    queries."""
    from .channel_groups import (blocked_account_ids_now, guide_listings_member,
                                 guide_row_sort_key, member_eager_options, serving_member)
    from . import db
    from .database import Channel, ChannelGroup, ProviderChannel
    from .test_lookup import latest_tests_by_channel

    allowed = play_accounts(fcfg, accounts)
    blocked = blocked_account_ids_now()
    everything = plays
    # The feed's own-row half, one row per provider channel; the grouped half is the groups
    # below. A row that names no provider channel yet has no feed id and is left out.
    from .channel_groups import own_guide_row_expr
    in_guide = db.and_(own_guide_row_expr(), Channel.provider_channel_id.isnot(None))
    channels = {ch.provider_channel_id: ch for ch in Channel.query.filter(in_guide).all()}
    own_pcs = db.session.query(Channel.provider_channel_id).filter(in_guide)
    carried_by = carrier_accounts(own_pcs) if channels else {}
    switched_off = ({pc for (pc,) in db.session.query(ProviderChannel.id).filter(
        ProviderChannel.id.in_(own_pcs), ProviderChannel.on_output.is_(False))} if channels else set())
    groups = (ChannelGroup.query.filter(ChannelGroup.in_guide.is_(True))
              .options(*member_eager_options(with_accounts=True)).all())
    member_ids = {m.channel_id for g in groups for m in g.memberships}
    latest = latest_tests_by_channel(list(member_ids)) if member_ids else {}

    entries = []
    # A channel a lineup names is listed under the lineup's name, logo and first category
    # (DESIGN-provider-lineups.md 7.1); the output's own arrangement renames over that.
    from . import provider_lineups
    listed = provider_lineups.shown(channels) if channels else {}
    for pc, ch in channels.items():
        carriers = carried_by.get(pc, frozenset()) | {ch.account_id}
        left_out = _left_out_by_accounts(carriers, allowed)
        place = listed.get(pc) or {}
        named = bool(place.get('name'))
        category = (next((item['category'] for item in place.get('listings', ())
                          if item['category']), '') if named else ch.category_name)
        entries.append((guide_row_sort_key(ch), FeedRow(
            feed_id=feed_id_for_channel(pc), kind=KIND_CHANNEL, num=0,
            name=place.get('name') or ch.name,
            category=(category or '').strip() or UNCATEGORIZED,
            logo_channel_id=_logo_channel_id(ch, place.get('logo_url')), row=ch, listings_provider_channel_id=ch.provider_channel_id,
            on_output=pc not in switched_off, left_out=left_out,
            plays=None if left_out else ch, accounts=carriers)))
    for g in groups:
        members, why = _members_for_feed(g, blocked, allowed)
        lead = _group_lead(g, members, latest, blocked)
        listings = guide_listings_member(g) or lead
        plays = None
        if everything and members:
            plays = serving_member(g, latest, blocked_account_ids=blocked, members=members).member
        entries.append((guide_row_sort_key(g), FeedRow(
            feed_id=feed_id_for_group(g.id), kind=KIND_GROUP, num=0, name=g.name,
            category=((lead.category_name or '').strip() if lead else '') or UNCATEGORIZED,
            logo_channel_id=_logo_channel_id(lead), row=g,
            listings_provider_channel_id=listings.provider_channel_id if listings else None, members=members,
            on_output=bool(g.on_output), why_none=_group_why(g, why) if why else '', plays=plays)))
    entries.sort(key=lambda e: e[0])
    return [e[1] for e in entries]


#: The category an IPTV player files the Up next channel for everything followed under.
UP_NEXT_CATEGORY = 'ChannelBin'


#: Why a league's numbered sports channel is not in the channel list right now (FeedRow.left_out).
LEFT_OUT_NO_GAME = 'it has no {one} in the {days} of guide the output sends'


def _own_rows(everything: bool, fcfg: dict) -> list:
    """ChannelBin's own channels, after the guide's: the Up next channel for everything followed,
    then each league's Up next channel ahead of its sports channels (dev/changelog/1614), leagues
    by name. With `everything`, the Up next channels whose switch is off come too, not offered.
    A league's numbered channel with no game in the days of guide the output sends is left out
    (dev/changelog/1621): it is a slot for a busy day, and an IPTV player listing 31 of them with
    nothing in their guide is a list to scroll past. Its feed id stays, so it comes back as the
    same channel; a team's channel is always listed."""
    from . import sports_feed, sports_up_next
    up_next = sports_up_next.channels(everything=everything)
    served = sports_feed.served_channels()
    days = guide_days(fcfg)
    with_games = sports_feed.numbered_with_games(served, datetime.utcnow(), days, sports_window(fcfg)[1])
    out = []
    for ch in up_next:
        if ch.everything:
            out.append(FeedRow(
                feed_id=feed_id_for_up_next(ch.number), kind=KIND_UP_NEXT, num=0, name=ch.name,
                category=UP_NEXT_CATEGORY, logo_channel_id=None, row=ch, listings_provider_channel_id=None,
                on_output=ch.enabled))
    by_league = {}
    for ch in up_next:
        if not ch.everything:
            by_league.setdefault(ch.league.id, (ch.league, []))[1].append(FeedRow(
                feed_id=feed_id_for_up_next(ch.number), kind=KIND_UP_NEXT, num=0, name=ch.name,
                category=ch.league.name, logo_channel_id=None, row=ch, listings_provider_channel_id=None,
                on_output=ch.enabled, left_out=ch.left_out))
    for one in served:
        left_out = ('' if one.is_team or one.row.id in with_games
                    else LEFT_OUT_NO_GAME.format(one=sports_feed.event_word(one.league), days=counted(days, 'day')))
        by_league.setdefault(one.league.id, (one.league, []))[1].append(FeedRow(
            feed_id=feed_id_for_sports(one.row.id), kind=KIND_SPORTS, num=0, name=one.name,
            category=one.league.name, logo_channel_id=None, row=one, listings_provider_channel_id=None,
            left_out=left_out))
    for _key, (_league, league_rows) in sorted(by_league.items(),
                                               key=lambda kv: (kv[1][0].name.lower(), kv[0])):
        out += league_rows
    # Picture-in-picture channels last, in the order they were made, each followed by its
    # swapped copy (dev/docs/DESIGN-pip-channels.md 4.3). One with nothing set up is listed
    # too: a player keeps the list it was given.
    from . import pip_channels
    for one in pip_channels.served():
        out.append(FeedRow(
            feed_id=feed_id_for_pip(one.row.id, one.swapped), kind=KIND_PIP, num=0, name=one.name,
            category=UP_NEXT_CATEGORY, logo_channel_id=None, row=one, listings_provider_channel_id=None,
            on_output=bool(one.row.on_output)))
    return out


def _set_sports_logos(rows, cfg: dict, fcfg: dict):
    """Give each sports row its badge as its icon (FeedRow.logo_file) while sports_logos_on: a team
    channel its team's, a league's numbered channel the league's. Up next and picture-in-picture
    channels keep ChannelBin's (dev/changelog/1857). A badge is listed once its download is
    recorded, read from the rows and never the folder, so building the list stats no file; a
    file gone since is the route's to answer. Two queries, none with no sports row."""
    sports = [r for r in rows if r.kind == KIND_SPORTS]
    if not sports or not sports_logos_on(fcfg):
        return
    from .database import SportsTeam
    from .sports_images import downloaded_names
    team_ids = {r.row.row.team_tsdb_id for r in sports if r.row.is_team}
    team_badges = dict(SportsTeam.query.with_entities(SportsTeam.tsdb_id, SportsTeam.badge_url)
                       .filter(SportsTeam.tsdb_id.in_(team_ids))) if team_ids else {}
    pairs = [(r, team_badges.get(r.row.row.team_tsdb_id) if r.row.is_team else r.row.league.badge_url)
             for r in sports]
    names = downloaded_names(cfg, [url for _r, url in pairs])
    for r, url in pairs:
        r.logo_file = names.get(url, '') if url else ''


def categories(rows) -> list:
    """[(category_id, name)] over arranged `rows`, one per category in the order its rows come,
    which is the arrangement's category order. The id is the category's stored row id
    (output_arrangement), the same for every login and after any reorder, never its position in
    this answer; a category with nothing in `rows` is not listed."""
    out, seen = [], set()
    for row in rows:
        if row.category_id not in seen:
            seen.add(row.category_id)
            out.append((str(row.category_id), row.category))
    return out


def category_payload(rows) -> list:
    return [{'category_id': cid, 'category_name': name, 'parent_id': 0}
            for cid, name in categories(rows)]


def live_streams_payload(rows, base_url: str, login: FeedLogin) -> list:
    """get_live_streams: what ChannelBin's own XtreamClient reads plus what the measured
    client needs (section 3.4). `direct_source` is empty: the capture showed the client
    ignores it. `epg_channel_id` is the feed id's string, which is what xmltv.php names."""
    out = []
    for row in rows:
        out.append({
            'num': row.num, 'name': row.sent_name, 'stream_type': 'live', 'stream_id': row.feed_id,
            'stream_icon': logo_url(row, base_url, login),
            'epg_channel_id': str(row.feed_id), 'added': '0', 'is_adult': '0',
            'category_id': str(row.category_id), 'category_ids': [row.category_id],
            'custom_sid': '', 'tv_archive': 0, 'direct_source': '', 'tv_archive_duration': 0,
        })
    return out


def auth_payload(fcfg: dict, login: FeedLogin, host: str, port: str, scheme: str) -> dict:
    """The bare player_api.php answer: what accounts.check_xtream_auth() needs (`auth`,
    `status`, `exp_date`) and a server_info naming the host the request arrived on. Never
    an account's base_url - the feed's stream endpoint is ChannelBin itself (section 3.5).
    The login and its connection counts are `login`'s own limit and plays (dev/changelog/1760,
    1781)."""
    now = datetime.utcnow()
    active, most = len(login_plays(login.feed_login_id)), login.max_streams
    return {
        'user_info': {
            'username': login.username, 'password': login.password,
            'message': 'ChannelBin IPTV output', 'auth': 1, 'status': 'Active',
            'exp_date': str(int((now + timedelta(days=3650)).timestamp())),
            'is_trial': '0', 'active_cons': str(active),
            'created_at': '0', 'max_connections': str(most),
            'allowed_output_formats': ['ts'],
        },
        'server_info': {
            'url': host, 'port': port, 'https_port': port if scheme == 'https' else '443',
            'server_protocol': scheme, 'rtmp_port': '', 'timezone': 'UTC',
            'timestamp_now': int(now.timestamp()), 'time_now': now.strftime('%Y-%m-%d %H:%M:%S'),
            'process': True,
        },
    }


def stream_url(base_url: str, login: FeedLogin, feed_id: int) -> str:
    return f'{base_url}/live/{login.username}/{login.password}/{feed_id}.ts'


def m3u_text(rows, base_url: str, login: FeedLogin) -> str:
    """get.php as m3u_plus: tvg-id is the feed id string, the URL is the feed's own stream
    URL in every mode - a redirect happens on play, so no provider URL is ever listed."""
    lines = ['#EXTM3U']
    for row in rows:
        logo = logo_url(row, base_url, login)
        name = row.sent_name.replace('\n', ' ').replace('"', "'")
        category = row.category.replace('\n', ' ').replace('"', "'")
        lines.append(f'#EXTINF:-1 tvg-id="{row.feed_id}" tvg-name="{name}" tvg-logo="{logo}" '
                     f'group-title="{category}",{name}')
        lines.append(stream_url(base_url, login, row.feed_id))
    return '\n'.join(lines) + '\n'


def _xmltv_time(dt: datetime) -> str:
    # Storage is naive UTC; the wire carries the offset so no client guesses a timezone.
    return dt.strftime('%Y%m%d%H%M%S') + ' +0000'


class GuideProgram(NamedTuple):
    """One program on one feed row, as the output's guide says it (guide_programs())."""
    feed_id: int
    start: datetime
    stop: datetime
    title: str
    sub_title: str = ''
    description: str = ''
    category: str = ''
    rating: str = ''
    # The source's own <live/> and <new/> marks (EPGEntry.is_live, is_new).
    live: bool = False
    new: bool = False
    # The listing's own id (EPGEntry.id), None for a program of ChannelBin's own channels: what
    # a ChannelBin TV names to record it (app/player_recordings.py).
    entry_id: Optional[int] = None


def guide_programs(rows, cfg=None, now: Optional[datetime] = None, accounts: Optional[frozenset] = None,
                   window: Optional[tuple] = None):
    """Every program the output's guide holds for `rows`, as GuideProgram: the ONE answer
    xmltv.php and the player API's guide and now-and-next are written from
    (app/player_api.py, dev/changelog/2292). The rows' listings come from one query over
    EPGEntry in the configured window; a channel that fills several feed rows (itself and a
    group) has its programs under each feed id. Then ChannelBin's own channels: a sports
    channel's games and the fillers between them, an Up next channel's blocks, a
    picture-in-picture channel's. `accounts` is the asking login's own account list
    (FeedLogin.accounts), which a sports channel's games are told from in place of the output's.
    `window` is (start, end) inside the configured window: only programs that overlap it."""
    from . import db
    from .database import EPGEntry

    fcfg = feed_config(cfg)
    now = now or datetime.utcnow()
    days = guide_days(fcfg)
    first, last = now, now + timedelta(days=days)
    if window is not None:
        first, last = max(first, window[0]), min(last, window[1])
        if first >= last:
            return

    def inside(start, stop) -> bool:
        return window is None or (stop > first and start < last)

    feed_ids_by_channel: dict = {}
    for row in rows:
        if row.listings_provider_channel_id is not None:
            feed_ids_by_channel.setdefault(row.listings_provider_channel_id, []).append(row.feed_id)
    if feed_ids_by_channel:
        q = (db.session.query(EPGEntry.provider_channel_id, EPGEntry.title, EPGEntry.sub_title,
                              EPGEntry.description, EPGEntry.category, EPGEntry.rating,
                              EPGEntry.start_time, EPGEntry.stop_time, EPGEntry.is_live, EPGEntry.is_new,
                              EPGEntry.id)
             .filter(EPGEntry.provider_channel_id.in_(list(feed_ids_by_channel)),
                     EPGEntry.stop_time > first,
                     EPGEntry.start_time < last)
             .order_by(EPGEntry.provider_channel_id, EPGEntry.start_time))
        for (channel_id, title, sub_title, description, category, rating,
             start, stop, live, new, entry_id) in q.yield_per(500):
            for feed_id in feed_ids_by_channel[channel_id]:
                yield GuideProgram(feed_id, start, stop, title or '', sub_title or '',
                                   description or '', category or '', rating or '',
                                   bool(live), bool(new), entry_id)
    sports = [row.row for row in rows if row.kind == KIND_SPORTS]
    if sports:
        from . import sports_feed
        from .channel_groups import blocked_account_ids_now
        from .tz_utils import get_display_tz, is_24h
        programs = sports_feed.guide_programs(sports, now, days, blocked=blocked_account_ids_now(),
                                              allowed=play_accounts(fcfg, accounts))
        for program in programs:
            if inside(program.start, program.stop):
                yield GuideProgram(feed_id_for_sports(program.row_id), program.start, program.stop,
                                   program.title, '', program.description, program.category)
        # Between games the guide names the next one instead of leaving the player to show
        # "No information" (dev/changelog/1621). No category: it is not a game.
        for filler in sports_feed.guide_fillers(sports, programs, now, days, get_display_tz(), is_24h()):
            if inside(filler.start, filler.stop):
                yield GuideProgram(feed_id_for_sports(filler.row_id), filler.start, filler.stop,
                                   filler.title, '', filler.description)
    from .sports_results import results_on as shows_results
    results_on = shows_results({'integrations': {'output_feed': fcfg}})
    for row in rows:
        if row.kind == KIND_UP_NEXT:
            for program in _up_next_programs(row, now, days, results_on):
                if inside(program.start, program.stop):
                    yield program
    pips = [row for row in rows if row.kind == KIND_PIP]
    if pips:
        from . import pip_channels
        described = pip_channels.describe([row.row.row for row in pips], now)
        for row in pips:
            for start, stop, title, desc in pip_channels.guide_blocks(row.row, described, now, days,
                                                                      UP_NEXT_BLOCK):
                if inside(start, stop):
                    yield GuideProgram(row.feed_id, start, stop, title, '', desc)


def xmltv_lines(rows, cfg=None, now: Optional[datetime] = None, accounts: Optional[frozenset] = None):
    """xmltv.php, streamed as it is built: the served rows as <channel> elements and their
    programs (guide_programs()) as <programme> elements. The element is spelled `programme`
    because it is the wire format's identifier; everything ChannelBin names is `program`."""
    yield '<?xml version="1.0" encoding="UTF-8"?>\n'
    yield '<!DOCTYPE tv SYSTEM "xmltv.dtd">\n'
    yield '<tv generator-info-name="ChannelBin">\n'
    for row in rows:
        yield (f'  <channel id="{row.feed_id}"><display-name>{xml_escape(row.sent_name)}'
               f'</display-name></channel>\n')
    for program in guide_programs(rows, cfg, now, accounts):
        body = f'<title>{xml_escape(program.title)}</title>'
        if program.sub_title:
            body += f'<sub-title>{xml_escape(program.sub_title)}</sub-title>'
        if program.description:
            body += f'<desc>{xml_escape(program.description)}</desc>'
        if program.category:
            body += f'<category>{xml_escape(program.category)}</category>'
        if program.rating:
            body += f'<rating><value>{xml_escape(program.rating)}</value></rating>'
        yield (f'  <programme start="{_xmltv_time(program.start)}" stop="{_xmltv_time(program.stop)}" '
               f'channel="{program.feed_id}">{body}</programme>\n')
    yield '</tv>\n'


#: An Up next channel's guide is one program after another of this length, saying what it is.
UP_NEXT_BLOCK = timedelta(hours=2)


def _up_next_programs(row, now: datetime, days: int, results_on: bool):
    """An Up next channel's programs: blocks of UP_NEXT_BLOCK on the clock's even hours across
    the window, each naming what the channel shows. No query."""
    ch = row.row
    what = ('the coming games in every league you follow' if ch.everything
            else f'the coming {ch.league.name} games')
    desc = (f'ChannelBin\'s own picture of {what}, with when and where each is on'
            + (', then the latest results' if results_on else '') + ': a new page every 10 seconds. '
            + ('Schedule and results' if results_on else 'Schedule') + ' from TheSportsDB.')
    start = now.replace(minute=0, second=0, microsecond=0)
    start -= timedelta(hours=start.hour % 2)
    end = now + timedelta(days=days)
    while start < end:
        stop = start + UP_NEXT_BLOCK
        yield GuideProgram(row.feed_id, start, stop, row.name, '', desc, 'Sports')
        start = stop


# ── Answers kept for a minute ──────────────────────────────────────────────────────────────

#: How long a catalog or guide answer is handed out again before it is built anew. xmltv.php
#: on prod's 7-day guide took 1.3 s of the app's own CPU per ask, and eight at once took over
#: 30 s each and slowed every page (dev/changelog/1772); a player fetches it every few hours, so
#: an answer up to a minute old costs it nothing.
ANSWER_KEEP_SECONDS = 60.0

#: The most answers kept at once, the oldest dropped first. A key carries the address asked on,
#: which a caller chooses, so without it a loop that changes the address would keep one more
#: answer each ask for a minute.
MAX_KEPT_ANSWERS = 64

_answers_lock = threading.Lock()
#: key -> (time.monotonic() it was built, the answer)
_answers: dict = {}
#: key -> the lock its one build at a time holds, so asks that arrive together wait for one
#: build instead of each making their own.
_answer_builds: dict = {}
#: How many times forget_answers() has run: a build that started before the last one read the
#: database as it was before the change, and is handed to its own ask but not kept.
_answers_generation = 0
#: The flag a kept_answer() build in progress on this thread clears to say its answer must not be
#: kept (answer_not_kept()); None outside a build.
_keep_this_answer = contextvars.ContextVar('output_feed_keep_this_answer', default=None)


def answer_not_kept() -> None:
    """Called inside a kept_answer() build: hand this answer to its ask but do not keep it, so
    the next ask builds again. For an answer built around something that should have been
    recorded and was not (output_arrangement.arrange()). Does nothing outside a build."""
    flag = _keep_this_answer.get()
    if flag is not None:
        flag[0] = False


def kept_answer(key: tuple, build):
    """`build()`'s answer for `key`, built at most once a ANSWER_KEEP_SECONDS. `key` must name
    everything the answer depends on that differs between asks - the login's lineup and
    accounts, and for an answer carrying URLs the address and the login's own pair - so two
    asks share an answer only when it would come out the same. What every login shares is
    dropped by forget_answers() when the owner changes something, and is otherwise at most
    ANSWER_KEEP_SECONDS old (a guide import). An answer that raised is not kept, nor one whose
    build called answer_not_kept()."""
    with _answers_lock:
        hit = _answers.get(key)
        if hit is not None and time.monotonic() - hit[0] < ANSWER_KEEP_SECONDS:
            return hit[1]
        gate = _answer_builds.setdefault(key, threading.Lock())
    with gate:
        with _answers_lock:
            hit = _answers.get(key)
            if hit is not None and time.monotonic() - hit[0] < ANSWER_KEEP_SECONDS:
                return hit[1]
            generation = _answers_generation
        keep = [True]
        token = _keep_this_answer.set(keep)
        try:
            value = build()
        finally:
            _keep_this_answer.reset(token)
        now = time.monotonic()
        with _answers_lock:
            for old in [k for k, (built, _) in _answers.items() if now - built >= ANSWER_KEEP_SECONDS]:
                del _answers[old]
            if generation == _answers_generation and keep[0]:
                _answers[key] = (now, value)
            for old in sorted(_answers, key=lambda k: _answers[k][0])[:max(0, len(_answers) - MAX_KEPT_ANSWERS)]:
                del _answers[old]
            # A gate nobody holds whose answer is gone; one taken by an ask that has not locked
            # it yet costs at worst a second build of the same answer.
            for old in [k for k, lock in _answer_builds.items()
                        if k not in _answers and k != key and not lock.locked()]:
                del _answer_builds[old]
        return value


def forget_answers() -> None:
    """Drop every kept answer, so the next ask of each is built from the database as it is, and
    keep none whose build was already under way."""
    global _answers_generation
    with _answers_lock:
        _answers.clear()
        _answers_generation += 1
    # A paired TV with its event stream open reads its channel list's version again
    # (dev/changelog/2292): a put_nowait per stream, and nothing with no TV on.
    from . import player_api
    player_api.catalog_may_have_changed()


def login_key(login: FeedLogin) -> tuple:
    """What a catalog answer depends on about the login that asked: its lineup, the rows it
    leaves out, its accounts, and its own arrangement (None for one with nothing of its own, else
    its id; DESIGN-output-feed.md 16.8). Every login nobody narrowed or arranged shares one key."""
    return (login.lineup, login.excluded, login.accounts,
            login.feed_login_id if login.arranged else None)


# ── Picking what a feed id plays ───────────────────────────────────────────────────────────

#: What a refused play tells a player by HTTP status: every play on the public port, and one on a
#: login without `full_refusals` on the web UI's port. `FeedRefused.message` is written for the
#: owner (page and setting names, how the guide matched a game, a folder path), so it stays in
#: Recent plays, the alert and the log, and only a login its owner turned `full_refusals` on for
#: is sent it, at home (dev/changelog/1770, 1781).
SHORT_REFUSALS = {
    401: AUTH_FAILED_MESSAGE,
    404: 'No such channel on the IPTV output',
    409: 'Nothing can play this channel right now. Try again later.',
    500: 'This channel could not be started. Try again in a moment.',
    503: 'No room for another play right now. Try again later.',
}
#: For a status SHORT_REFUSALS does not name: still says nothing about the owner's setup.
SHORT_REFUSAL_OTHER = 'The IPTV output could not play this channel.'


class FeedRefused(Exception):
    """A play could not start; `message` is user-facing prose written for the owner, `status`
    the HTTP code, and `short_message` what a player outside the owner's own home is told."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message = message
        self.status = status

    @property
    def short_message(self) -> str:
        return SHORT_REFUSALS.get(self.status, SHORT_REFUSAL_OTHER)


class LeftAlready(FeedRefused):
    """A move by hand found the play already taken off the connection it was to leave: something
    else is moving it (_connection_died()), and the channels ruled out and the failover flag are
    that move's now, never this one's to put back."""


class SeatRefused(FeedRefused):
    """_launch() could not take a seat on the channel's account: it was full or blocked. Nothing
    is wrong with the channel, so a failover passes it over for that one walk and never counts it
    as failed (RelaySession.failed_ids): once the account frees up, a later failover or a move by
    hand may come back to it (dev/changelog/2017)."""


@dataclass
class PlayStretch:
    """One stretch of a play on one channel, from when its ffmpeg was adopted to when it stopped
    (_adopt, _close_phase_locked): the same split RelaySession.account_seconds credits. Kept on the
    session for Watching now's chain and written with the play's line as an OutputFeedPlayStretch
    (dev/changelog/2017). `host` is `name[:port]` only, `login_name` the Login.name, never its
    credentials. `skipped` is what the move into it passed over, [{'name', 'why'}]."""
    channel_id: Optional[int]
    channel_name: str
    account_id: Optional[int]
    host: str = ''
    login_id: Optional[int] = None
    login_name: str = ''
    # The subscription the stretch was opened through (RelaySession.carrier_account_id).
    carrier_account_id: Optional[int] = None
    event_id: Optional[int] = None
    started_at: Optional[datetime] = None
    started_mono: float = 0.0
    ended_at: Optional[datetime] = None
    seconds: float = 0.0
    # What of `seconds` counts on the account: 0 for the part another play on the same shared
    # connection already counted (_count_time_locked). None is all of it.
    account_seconds: Optional[float] = None
    left_reason: Optional[str] = None
    program: str = ''
    program_start: Optional[datetime] = None
    program_stop: Optional[datetime] = None
    skipped: list = field(default_factory=list)
    # The recording whose file the stretch was read from (a rider, _Ride): it used no provider
    # connection, so it is time watched and no time on the account. None for any other.
    rode_recording_id: Optional[int] = None
    # What the play's paired TV said it was drawing while on the stretch, each a row in
    # TV_READING_KEYS order, and what it said of the whole stretch (note_player_reading()).
    tv_rows: list = field(default_factory=list, repr=False)
    tv_facts: dict = field(default_factory=dict, repr=False)
    tv_device_id: Optional[int] = None

    def entry(self) -> dict:
        """The stretch as the play log's line carries it: plain JSON, so a line filed at shutdown
        (spool_shutdown_plays) keeps it as it is."""
        def iso(dt):
            return dt.isoformat() if dt is not None else None
        return {'channel_id': self.channel_id, 'channel_name': self.channel_name or '',
                'account_id': self.account_id, 'login_name': self.login_name or None,
                'carrier_account_id': self.carrier_account_id, 'login_id': self.login_id,
                'host': self.host or None, 'started_at': iso(self.started_at),
                'ended_at': iso(self.ended_at or self.started_at), 'seconds': int(round(self.seconds)),
                'account_seconds': (None if self.account_seconds is None
                                    else int(round(self.account_seconds))),
                'left_reason': self.left_reason, 'program': self.program or None,
                'program_start': iso(self.program_start), 'program_stop': iso(self.program_stop),
                'event_id': self.event_id, 'skipped': list(self.skipped) or None,
                'rode_recording_id': self.rode_recording_id,
                _TV_KEY: ({'device_id': self.tv_device_id, 'facts': dict(self.tv_facts),
                           'rows': list(self.tv_rows)} if self.tv_rows else None)}


@dataclass
class Play:
    """What one feed id resolves to right now: the member to play, and the group it came
    from when it is one. `why_none` names the reason when `member` is None. A sports
    channel's play carries the game it is (`event_id`), and `fault` is False when having
    nothing to play is an ordinary state - no game on, or one no guide lists - that is
    refused by name and raises no alert."""
    feed_id: int
    label: str
    member: object = field(default=None, repr=False)
    group: object = field(default=None, repr=False)
    why_none: str = ''
    sports: bool = False
    # Why a sports play took its game from this channel (auto_rules.PickReason), for its log line.
    picked: str = ''
    event_id: Optional[int] = None
    fault: bool = True
    #: A sports play taken from outside its listing's own time says so here (sports window,
    #: dev/changelog/1529). Kept off `label`, which a proxy session keeps for its whole life.
    note: str = ''
    #: A sports play's channel (sports_feed.Served) and what it has on (sports_feed.NowPlaying),
    #: which its waiting screen is drawn from.
    served: object = field(default=None, repr=False)
    found: object = field(default=None, repr=False)
    #: An Up next channel's play: its sports_up_next.UpNext. It plays ChannelBin's picture and
    #: nothing else, so `member` stays None and the play is never refused for it.
    up_next: object = field(default=None, repr=False)
    #: Resolved for a browser preview (resolve_play(preview=True)): a group plays whether or not
    #: the output offers it, and an Up next channel whether or not it is switched on.
    preview: bool = False
    #: A picture-in-picture channel's play: its pip_channels.Tuned, the row and what its big
    #: picture is right now. With `member` None the play is on the channel's card.
    pip: object = field(default=None, repr=False)
    #: `why_none` is that the play's login's own accounts leave out everything it could play
    #: (dev/changelog/1765): refused by name with no alert, since nothing is broken.
    own_accounts: bool = False
    #: A plain channel's play: other rows of its provider stream could play in its place
    #: (_channel_play), so the play moves to one when its channel dies or loses its seat.
    copies: bool = False
    #: Why a plain channel's play starts on a copy and not the channel itself, as a sentence
    #: for the play's notes; '' when it starts on the channel.
    copy_why: str = ''
    #: The group `member` was chosen from, whose switches say which other rows of its stream a
    #: failover may move to (RelaySession.copy_group_id): a group's own, or the group showing a
    #: sports channel's walk took it from; None for a channel that is no group's pick.
    copy_group_id: Optional[int] = None


def _resolve_sports_play(feed_id: int, row_id: int, allowed, exclude_ids, event_id, now,
                         window: tuple, cfg=None, viewer_id=None) -> Optional[Play]:
    """A sports channel's play: the game on now, and the channel a recording of it would be
    taken from (auto_rules.game_sources(), the one answer for Record, a rule and this play,
    dev/changelog/1637), over the listings the play holds. Down that order, a group plays its
    member as the group's own row would (_members_for_feed, then channel_groups.serving_member),
    preferring one on an account with a connection free as a recording's start does, and a
    channel is passed over when its account is blocked, is one the output may not serve from, or
    it already failed this play."""
    from . import sports_feed

    served = sports_feed.served_channels(row_id)
    if not served:
        return None
    play = Play(feed_id, f'sports channel {row_id} ({served[0].name})', sports=True)
    before, after = window
    now = now or datetime.utcnow()
    # resolve_play()'s event_id is only ever a play already on that game (its docstring).
    found = sports_feed.playing_now(served[0], now, event_id=event_id, before=before, after=after,
                                    held=event_id is not None)
    play.served, play.found = served[0], found
    return _play_found(play, found, allowed, exclude_ids, now, cfg, viewer_id)


def _play_found(play: Play, found, allowed, exclude_ids, now, cfg, viewer_id) -> Play:
    """Fill `play` from `found` (sports_feed.NowPlaying): the game, and the channel a recording
    of it would be taken from. The one walk for a sports channel's play and for a
    picture-in-picture channel's picture that is a game (resolve_game_play)."""
    from .auto_rules import PICK_EVENT, game_sources
    from .channel_groups import blocked_account_ids_now
    from .fmt_utils import counted
    from .sports_data import event_game_name
    play.found = found
    if not found.channels:
        play.why_none = found.why_none
        play.fault = False
        return play
    game = event_game_name(found.event)
    play.event_id = found.event.id
    play.note = found.note
    if found.named is not None:
        # No guide lists it: the channels naming it, in the order Record takes them, never a copy
        # of that order (dev/changelog/1643).
        play.label = f"{play.label}: {game}, from a channel's name"
        picked = game_sources(found.event.id, now, cfg)
        sources = picked.play_sources if picked is not None and picked.pick.kind == PICK_EVENT else []
        if not sources:
            play.why_none = (f"a channel's name mentions {game}, but Record would no longer take it from one: "
                             'a guide may have listed it since, or its time is over')
            return play
    else:
        play.label = f'{play.label}: {game}'
        picked = game_sources(found.event.id, now, cfg, listings=found.listings)
        sources = picked.play_sources if picked is not None else []
        if not sources and not found.ended:
            play.why_none = (f'your guide lists {game} on {counted(len(found.channels), "channel")} now, but '
                             f'none of those listings is one Record would pick for it')
            return play
    blocked = blocked_account_ids_now()
    from .game_quality import choice_for
    from .sports_times import SIDE_OUTPUT
    quality, report = choice_for(found.event, SIDE_OUTPUT, cfg), {}
    play.member, why, source = (_sports_member(sources, blocked, allowed, exclude_ids,
                                               live=True, viewer_id=viewer_id, quality=quality, report=report,
                                               cfg=cfg, event_id=found.event.id)
                                if sources else (None, None, None))
    if play.member is None and found.ended:
        # Every channel listing the game now failed or cannot be used: a channel whose listing of
        # it ended inside the window may still carry it running long, in Record's order over
        # those listings (dev/changelog/1745).
        later = game_sources(found.event.id, now, cfg, listings=found.ended)
        if later is not None and later.play_sources:
            later_report = {}
            member, later_why, later_source = _sports_member(later.play_sources, blocked, allowed, exclude_ids,
                                                             live=True, viewer_id=viewer_id, quality=quality,
                                                             report=later_report, cfg=cfg,
                                                             event_id=found.event.id)
            if member is not None:
                play.member = member
                play.copy_group_id = later_source.group_id if later_source is not None else None
                play.picked = (f'No channel whose guide lists {game} now could be used, so this is one '
                               f'whose listing of it has ended: the game may be running long.')
                if later_report.get('kept_off'):
                    play.picked += f' {PICKED_KEPT_OFF}'
                return play
            if not sources:
                why = later_why
        elif not sources:
            play.why_none = (f'your guide lists {game} on {counted(len(found.channels), "channel")} now, but '
                             f'none of those listings, or of the ones that ended a little earlier, is one '
                             f'Record would pick for it')
            return play
    if play.member is not None:
        play.copy_group_id = source.group_id if source is not None else None
    if play.member is None:
        play.why_none = sports_drop_words(why, game, named=found.named is not None)
        play.own_accounts = why == _DROP_LOGIN
    elif report.get('kept_off'):
        play.picked = PICKED_KEPT_OFF
    elif report.get('last'):
        play.picked = PICKED_LAST
    elif report.get('like'):
        play.picked = PICKED_LIKE
    elif report.get('override') or report.get('skipped'):
        play.picked = quality_words(report)
    elif picked.why is not None:
        # The reason is the first choice's; a play that walked past it says that instead.
        play.picked = (picked.why.text if source is sources[0]
                       else 'Not the first choice: an earlier channel in the order could not be used.')
    return play


def quality_words(report: dict) -> str:
    """What the league's IPTV output quality did to a play's pick (_sports_member()'s `report`), or
    '' when it did nothing."""
    from .fmt_utils import counted
    verdict = report.get('verdict')
    if verdict is None:
        return ''
    if report.get('override') and report.get('waiting'):
        return (f"The channels in {verdict.format_words()}, the league's IPTV output quality "
                f'({verdict.choice.label}), that could still be used failed their latest health check or are ones '
                f'you set to be tried last, so this plays the best of the others.')
    if report.get('override'):
        return (f"No channel that could be used is in {verdict.format_words()}, the league's IPTV output "
                f'quality ({verdict.choice.label}), so this plays the best of them anyway.')
    skipped = report.get('skipped') or []
    if skipped:
        return (f'Not the first choice: {counted(len(skipped), "earlier channel")} measured in another format '
                f"than {verdict.format_words()}, the league's IPTV output quality ({verdict.choice.label}).")
    return ''


def resolve_game_play(event, league, feed_id: int, label: str, cfg: dict, exclude_ids=frozenset(),
                      held: bool = False, now: Optional[datetime] = None, viewer_id=None) -> Play:
    """What one game plays right now as a picture-in-picture channel's picture: what a sports
    channel carrying it would (dev/docs/DESIGN-pip-channels.md 5), over the same window, the
    same order between channels and the same walk inside a group. `held` is a play already on
    the game, which the clock never ends (dev/changelog/1685). `member` None with `found.channels`
    empty is a game not on here now; the caller says which side of its window that is."""
    from . import sports_feed
    fcfg = feed_config(cfg)
    before, after = sports_window(fcfg)
    now = now or datetime.utcnow()
    play = Play(feed_id, label, sports=True)
    found = sports_feed.playing_now(sports_feed.OneGame(league, event.id), now, event_id=event.id,
                                    before=before, after=after, held=held)
    return _play_found(play, found, allowed_account_ids(fcfg), exclude_ids, now, cfg, viewer_id)


def _viewer_standing(account_ids, viewer_id=None, carriers=None) -> dict:
    """connection_limits.seat_standing() for a play: which of `account_ids` it could take a seat
    on right now, its own seat (`viewer_id`, when it holds one) not counted against it.
    `carriers` is the accounts the play may come from (play_accounts()), so an account whose
    only free logins belong to an account outside them reads as having no seat.

    A play's seat is its shared connection's while it is alone on it, so that is the seat not
    counted against it; and a channel some connection is already receiving is free to join,
    which the answer carries as `received` (connection_limits.SeatStanding.of())."""
    with _lock:
        asking = _sessions.get(viewer_id) if viewer_id else None
        received = frozenset(i for i, conn in _connections.items() if _open_locked(conn))
    # A channel a recording is capturing is being received too: a play reads its file.
    received |= recorded_rows()
    holder = _seat_id(asking) if asking is not None else viewer_id
    standing = connlim.SeatStanding(connlim.seat_standing(
        account_ids, 'viewer', exclude_holder=('viewer', holder) if holder else None,
        carriers=carriers))
    standing.received = received
    return standing


def _carriers(session: 'RelaySession', cfg=None) -> Optional[frozenset]:
    """The accounts `session`'s play may be carried by: its login's own list, else the
    output's (play_accounts()). What every seat it takes or moves is asked with."""
    return play_accounts(feed_config(cfg), session.login_accounts)


def sports_drop_words(why: str, game: str, named: bool = False) -> str:
    """Why a sports play has no channel to take `game` from, for each _DROP_* _sports_member()
    answers. A clause, not a sentence: the play's refusal and "Channel it would use" each wrap it.
    `named` is a game no guide lists, played from the channels whose names mention it."""
    which = f'whose name mentions {game}' if named else f'whose guide lists {game}'
    return {
        _DROP_FAILED: f'every channel {which} already failed this play',
        _DROP_ALLOWED: (f'every channel {which} is on an account the IPTV '
                        f'output is not allowed to serve from'),
        _DROP_LOGIN: f"every channel {which} is on an account outside this IPTV output login's own accounts",
        _DROP_BLOCKED: f'every channel {which} is on a blocked account',
        _DROP_RECORDING: f'every merged channel {which} has no channel with Recording on',
        _DROP_OTHER_GAME: (f'every merged channel {which} has its channels with Recording on showing '
                           f'something else at that time'),
        _DROP_NO_PICTURE: f'every channel {which} sent sound and no picture at its latest check',
        _DROP_GONE: f'every channel or merged channel {which} was removed while it was being worked out',
        _DROP_KEPT_OFF: f'every channel {which} is a copy you kept off it',
    }[why]


def sports_member_now(sources, blocked, allowed, quality=None, report=None, cfg=None,
                      event_id=None, as_group=False) -> tuple:
    """(the channel a sports channel's play would take right now from `sources` - game_sources()'
    order - or None, the _DROP_* that says why none, and the showing it came from - a group's when
    the channel is a group's member). The tune-in's own walk with nothing yet
    failed, so a page can ask "what would play" without a play (dev/changelog/1639). `allowed` None
    leaves the IPTV output's account allowlist out, which is the member a recording of a group
    would start on. `quality`, `report`, `event_id` and `as_group` are _sports_member()'s. Reads only."""
    return _sports_member(sources, blocked, allowed, frozenset(), quality=quality, report=report, cfg=cfg,
                          event_id=event_id, as_group=as_group)


def _play_marks(play_id, event_id) -> tuple:
    """The channels marked for this play alone, on the game `event_id` (RelaySession.like_marks)."""
    session = get_session(play_id) if play_id is not None and event_id is not None else None
    if session is None:
        return ()
    with _lock:
        return tuple(session.like_marks.get(event_id, ()))


def _sports_member(sources, blocked, allowed, exclude_ids, live: bool = False,
                   viewer_id=None, quality=None, report=None, cfg=None, event_id=None, as_group=False) -> tuple:
    """(the first channel down `sources` - auto_rules._Showing in game_sources()' order - that
    this play may use, or None; the _DROP_* that says why none could, else ''; and the showing it
    came from, or None). A group counts once, at its first showing. A fixed handful of queries,
    whatever the length.

    `live` is a play's own pick: inside a group it prefers a member on an account with a
    connection free for the play (_viewer_standing), as a recording's start does. Off, a page
    asking what would play is told the member a recording would start on with every account
    free. The order between sources is game_sources()' either way - the order Record takes.

    `quality` is the league's IPTV output quality (game_quality.Choice, dev/changelog/1807): a
    single channel measured in another format than the one it lands on over these channels is
    passed over, a channel group choosing by its own format setting. When nothing usable is left
    the walk goes again without it, so the game is still on. `report`, a dict when handed one, is
    filled with 'verdict' (game_quality.Verdict or None), 'skipped' (the channels passed over
    before the answer) and 'override' (the answer came from that second walk).

    Channels game_sources() set back (_Showing.place: a failed latest check, then a person's try
    it last) are walked only once everything before them is used up, whatever its format
    (_sports_places(), dev/changelog/2388). A channel to try last that a group or a stream's copies
    would bring earlier waits for the end too. `report` says so ('last'), and 'waiting' that an
    override left a channel in the league's quality for later. `as_group` leaves that waiting out,
    for the channel a recording of one merged channel starts on, which that merged channel picks.

    A channel brings the other accounts' copies of its stream, as a recording of the game would
    use them (DESIGN-provider-streams.md 9, dev/changelog/1894): a single channel whose own
    account is blocked or outside `allowed` plays from a copy, and a play's own pick takes a
    copy on an account with a connection free over the channel on a full one, as a plain
    channel's play does (_channel_play); a group brings its members' copies through
    channel_groups.stream_candidates(), as its own row's play does (_group_play). Never a copy
    of a channel that already failed this play, which is its failover's to try under the
    one-copy cap (_copy_after_failure).

    `event_id` is the game: a row a "this copy only" answer keeps off it
    (channel_avoids.kept_off_rows()) is passed over, its stream's rows on other accounts
    standing in for it, as a recording of the game leaves it out
    (recording_copies.kept_off_for()). A last resort, never a refusal: when the walk finds
    nothing else it goes again with those rows, and `report` says so ('kept_off')."""
    from .audio_language import other_rows
    from .channel_avoids import kept_off_rows, tried_last
    from .channel_groups import member_eager_options
    from .database import Channel, ChannelGroup
    from .duplicate_streams import narrow_copies, playable_rows_by_stream, row_key
    from .test_lookup import latest_tests_by_channel, no_picture_rows
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    group_ids = sorted({s.group_id for s in sources if s.group_id is not None})
    groups = ({g.id: g for g in ChannelGroup.query.options(*member_eager_options())
               .filter(ChannelGroup.id.in_(group_ids))} if group_ids else {})
    single_ids = sorted({s.channel_id for s in sources if s.group_id is None})
    singles = {c.id: c for c in Channel.query.filter(Channel.id.in_(single_ids))} if single_ids else {}
    latest = latest_tests_by_channel(sorted(set(singles) | {m.channel_id for g in groups.values()
                                                             for m in g.memberships}))
    # A game is never played from a channel that sends sound and no picture, by whichever row of
    # its stream, while any channel of the game has one (dev/docs/BUGS.md 2026-12-27).
    exclude_ids = frozenset(exclude_ids)
    no_picture = frozenset(no_picture_rows(
        set(singles) | {m.channel_id for g in groups.values() for m in g.memberships
                        if m.channel is not None}, latest)) - exclude_ids
    by_stream = playable_rows_by_stream(list(singles.values()), cfg)
    usable = {c.id for c in narrow_copies(
        list({r.id: r for rows in by_stream.values() for r in rows if r.id not in singles}.values()),
        blocked, allowed)}
    copies_of = {ch.id: [r for r in by_stream.get(row_key(ch), ()) if r.id in usable]
                 for ch in singles.values() if ch.is_duplicate_stream}
    single_standing = (_viewer_standing({c.account_id for c in singles.values()}
                                        | {c.account_id for rows in copies_of.values() for c in rows},
                                        viewer_id, allowed)
                       if live and copies_of else None)
    # Asked once by each group's pick with the accounts its members and their copies are on.
    standing = (lambda ids: _viewer_standing(ids, viewer_id, allowed)) if live and groups else None
    from .channel_likeness import like_for
    from .seat_moves import PLACE_LAST
    like = (like_for(event_id, set(singles) | {m.channel_id for g in groups.values() for m in g.memberships
                                               if m.channel is not None}, cfg,
                     play_marks=_play_marks(viewer_id, event_id), copies=True) if not as_group else frozenset())
    verdict = None
    if quality is not None and quality.filters:
        from .game_quality import judge, load_window
        members_of = [m.channel for g in groups.values() for m in g.memberships if m.channel is not None]
        everyone = list(singles.values()) + members_of
        verdict = judge(quality, everyone, latest, frozenset(c.id for c in members_of),
                        load_window([c.id for c in everyone], quality, cfg), held=like)
    kept_off = frozenset(kept_off_rows(event_id))
    last_ids = frozenset(c.id for c in (
        *singles.values(), *(r for rows in by_stream.values() for r in rows),
        *(m.channel for g in groups.values() for m in g.memberships if m.channel is not None))
        if tried_last(c)) if not as_group else frozenset()
    if like:
        # After everything else the game is on, wherever its listing put them.
        last_ids |= like
        sources = ([s for s in sources if s.group_id is not None or s.channel_id not in like]
                   + [replace(s, place=max(getattr(s, 'place', PLACE_LAST), PLACE_LAST)) for s in sources
                      if s.group_id is None and s.channel_id in like])
    other_language = other_rows(latest, latest, cfg) if not as_group else frozenset()
    passed = verdict.passed_ids if verdict is not None else frozenset()
    found = None
    for kept in ((kept_off, frozenset()) if kept_off else (frozenset(),)):
        walk = _SportsWalk(groups, singles, latest, blocked, allowed, exclude_ids, standing,
                           copies_of, single_standing, cfg, kept, no_picture=no_picture)
        found, said = _sports_places(sources, walk, passed, last_ids, other_language)
        if report is not None:
            report.update(said, verdict=verdict, kept_off=bool(kept_off) and not kept,
                          last=found[0] is not None and tried_last(found[0]),
                          like=found[0] is not None and found[0].id in like)
        if found[0] is not None:
            break
    if report is not None and found[0] is None:
        report['kept_off'] = False
    return found[:3]


class _SportsWalk(NamedTuple):
    """What _sports_member() read once for its walks: the groups and single channels by id, the
    latest tests, the blocked accounts, the account list, the channels already failed, the
    groups' seat callable (None off a play's own pick), each single channel's usable copies
    {channel id: [rows]}, the singles' seat standing, the settings, and the rows a "this copy
    only" answer keeps off the game."""
    groups: dict
    singles: dict
    latest: dict
    blocked: object
    allowed: object
    exclude_ids: frozenset
    standing: object
    copies_of: dict
    single_standing: Optional[dict]
    cfg: dict
    kept_off: frozenset = frozenset()
    waits: frozenset = frozenset()   # channels to try last, passed by until their turn
    no_picture: frozenset = frozenset()     # sound and no picture at the latest check, never played


def _sports_places(sources, walk: _SportsWalk, passed, last_ids, other_language=frozenset()) -> tuple:
    """(_sports_walk()'s answer, {'skipped', 'override', 'waiting'}) over `sources` one stretch of
    one place at a time (_Showing.place, seat_moves.PLACE_*): in each, the channels in the
    league's quality, then the ones `passed` over for it. `last_ids` are the channels a person set
    to be tried last. They wait for the stretch they are in, or for a walk of everything at the
    end when a group or a copy is what brings them, which is also what says why nothing could be
    used. `other_language` are the ones measured in another language than the wanted one: one a
    group brings waits for the place after the working channels (_language_turn())."""
    from itertools import groupby
    from .seat_moves import PLACE_LAST, PLACE_NO_PICTURE, PLACE_USUAL
    stretches = [(place, list(run)) for place, run in
                 groupby(sources, key=lambda s: getattr(s, 'place', PLACE_USUAL))]
    if other_language:
        stretches = _language_turn(stretches)
    waiting = walk._replace(waits=last_ids)
    in_mine = walk._replace(waits=last_ids | other_language)
    skipped = {}
    for i, (place, run) in enumerate(stretches):
        this = walk if place in (PLACE_LAST, PLACE_NO_PICTURE) else in_mine if place == PLACE_USUAL else waiting
        found = _sports_walk(run, this, passed)
        skipped.update((c.id, c) for c in found[3])
        override = False
        if found[0] is None and found[3]:
            found = _sports_walk(run, this, frozenset())
            override = found[0] is not None
        if found[0] is not None:
            later = any(s.group_id is None and s.channel_id not in passed
                        for _place, rest in stretches[i + 1:] for s in rest)
            return found, {'skipped': list(skipped.values()), 'override': override,
                           'waiting': override and later}
    if last_ids or other_language or len(stretches) != 1:
        found = _sports_walk(sources, walk, frozenset())
    return found, {'skipped': list(skipped.values()), 'override': False, 'waiting': False}


def _language_turn(stretches) -> list:
    """`stretches` ([(place, showings)]) with the groups of each usual one tried again in
    PLACE_LANGUAGE, where the channels they passed by for their language have their turn."""
    from .seat_moves import PLACE_LANGUAGE, PLACE_USUAL
    out, groups = [], []
    for place, run in stretches:
        if groups and place != PLACE_LANGUAGE:
            out.append((PLACE_LANGUAGE, groups))
            groups = []
        out.append((place, groups + run))
        groups = [s for s in run if s.group_id is not None] if place == PLACE_USUAL else []
    if groups:
        out.append((PLACE_LANGUAGE, groups))
    return out


def _sports_walk(sources, walk: _SportsWalk, passed) -> tuple:
    """_sports_member()'s walk down `sources` once: (member or None, the _DROP_* why, its showing,
    the single channels in `passed` it went past)."""
    from .channel_groups import recording_members, serving_member, stream_candidates
    blocked, allowed = walk.blocked, walk.allowed
    # A group passes over a kept-off row as it does one that failed this play; the row still
    # brings its stream's rows on other accounts. A single channel's own copies stand in for it.
    # A channel to try last that is not up yet is passed over the same way.
    failed_ids = walk.exclude_ids
    exclude_ids = frozenset(walk.exclude_ids) | walk.kept_off | walk.waits | walk.no_picture
    drops, seen, skipped = set(), set(), []
    for s in sources:
        key = ('group', s.group_id) if s.group_id is not None else ('channel', s.channel_id)
        if key in seen:
            continue
        seen.add(key)
        if s.group_id is not None:
            group = walk.groups.get(s.group_id)
            if group is None:
                drops.add(_DROP_GONE)
                continue
            game, carry = getattr(s, 'members', None), getattr(s, 'carriers', None)
            members, why = _members_for_feed(group, blocked, allowed, game=game)
            # A member on a blocked account is not played, and still brings its copies.
            lent = [m for m in recording_members(group.memberships)
                    if m.account_id in blocked and (allowed is None or m.account_id in allowed)
                    and (game is None or m.id in game)]

            def _copies(kept, dropped, latest_by_channel, group=group, lent=lent):
                return stream_candidates(group, kept, latest_by_channel, walk.cfg,
                                         lend=list(dropped) or lent, blocked=blocked,
                                         allowed=allowed, exclude_ids=exclude_ids)

            if not members:
                member = None
                if why == _DROP_BLOCKED and lent:
                    # Every member of the game is on a blocked account: only a copy one of them
                    # brings can play.
                    member = serving_member(group, walk.latest, blocked_account_ids=blocked,
                                            members=lent, exclude_ids=exclude_ids,
                                            seat_standing=walk.standing, copies=_copies).member
                    if member is not None and member.account_id in blocked:
                        member = None
                if member is not None:
                    return member, '', s, skipped
                drops.add(why)
                continue
            # The members whose guide shows the game go first, then those that cannot be told
            # apart (sports_match.members_for_game(), dev/changelog/1690).
            carriers = [m for m in members if carry is not None and m.id in carry]
            member = None
            for tier in ([carriers, members] if carriers and len(carriers) < len(members) else [members]):
                member = serving_member(group, walk.latest, blocked_account_ids=blocked, members=tier,
                                        exclude_ids=exclude_ids, seat_standing=walk.standing,
                                        copies=_copies).member
                if member is not None:
                    break
            if member is not None:
                return member, '', s, skipped
            # Failed when one of its channels did, or nothing says otherwise.
            drops.add(_DROP_NO_PICTURE if any(m.id in walk.no_picture for m in members)
                      and not any(m.id in failed_ids for m in members) else _DROP_FAILED)
            continue
        ch = walk.singles.get(s.channel_id)
        if ch is None:
            drops.add(_DROP_GONE)
            continue
        own_why = (_DROP_BLOCKED if ch.account_id in blocked
                   else _drop_allowed(allowed) if allowed is not None and ch.account_id not in allowed
                   else _DROP_FAILED if ch.id in failed_ids
                   else _DROP_NO_PICTURE if ch.id in walk.no_picture
                   else _DROP_KEPT_OFF if ch.id in walk.kept_off
                   else '')
        if own_why in (_DROP_FAILED, _DROP_NO_PICTURE):
            drops.add(own_why)
            continue
        if own_why in (_DROP_BLOCKED, _DROP_LOGIN):
            _leave_out([ch], own_why)
        copies = [c for c in walk.copies_of.get(ch.id, ()) if c.id not in exclude_ids]
        candidates = ([] if own_why else [ch]) + copies
        if not candidates:
            drops.add(own_why)
        elif ch.id in passed:
            # Usable, but in another format than the league's IPTV output quality: the walk
            # comes back to it only when nothing in that format can be used.
            skipped.append(candidates[0])
        else:
            free = ([c for c in candidates if walk.single_standing.of(c) == connlim.SEAT_FREE]
                    if walk.single_standing is not None else [])
            return (free[0] if free else candidates[0]), '', s, skipped
    if skipped:
        return None, '', None, skipped
    for why in (_DROP_FAILED, _DROP_LOGIN, _DROP_ALLOWED, _DROP_BLOCKED, _DROP_OTHER_GAME, _DROP_RECORDING,
                _DROP_NO_PICTURE, _DROP_GONE, _DROP_KEPT_OFF):
        if why in drops:
            return None, why, None, skipped
    raise ValueError('_sports_member was handed no sources')


def resolve_play(feed_id: int, cfg=None, exclude_ids=frozenset(), event_id: int = None,
                 now: Optional[datetime] = None, viewer_id=None, preview: bool = False,
                 any_switch: bool = False, accounts: Optional[frozenset] = None,
                 leaving_id=None) -> Optional[Play]:
    """The member `feed_id` plays right now, or None when the id names nothing served.
    A group is re-asked here on every tune-in and every failover (`exclude_ids` drops the
    members that already failed this play), so the IPTV player always gets the member a recording
    would start from (channel_groups.serving_member, the one spelling) - and, like a recording's
    start, one on an account with a connection free over one on a full account
    (connection_limits.seat_standing(), dev/changelog/1642). `viewer_id` is the play asking,
    whose own seat is not somebody else's. `event_id` holds a sports channel's failover to the
    game its play started on, which the clock never ends (dev/changelog/1685). `preview` resolves for a browser preview (Play.preview): a group the
    output does not offer - not in the TV Guide, or taken off the output - plays as its row would,
    so a group can be watched before it is offered, and an Up next channel plays switched off. A
    channel and a sports channel are asked exactly as for a player. `any_switch` plays a channel
    or a group in the TV Guide whether or not its On the output switch is on: a
    picture-in-picture channel's picture may be a guide row kept off the player's list
    (dev/docs/DESIGN-pip-channels.md 5). It never plays a row that left the guide. `accounts` is
    the play's login's own account list (RelaySession.login_accounts), which takes the place of
    the output's list everywhere below (play_accounts); with one, a picture-in-picture channel is
    refused by name, since its pictures are shared by everyone watching and come from the
    output's list (dev/changelog/1765). `leaving_id` is the play the same IPTV player is changing
    channel from (_leaving_play_of): a channel, a group and a sports channel do not read that
    play's seat as its account being full, since the tune-in ends it to take the seat
    (_take_over). A picture-in-picture channel's pictures are plays of their own and are not
    told."""
    from .database import Channel, ChannelGroup, OutputListing
    from .dynamic_categories import output_member
    from . import db

    if cfg is None:
        from .config import load_config
        cfg = load_config()
    fcfg = feed_config(cfg)
    allowed = play_accounts(fcfg, accounts)
    kind, row_id = decode_feed_id(feed_id)
    if kind == KIND_DYNAMIC:
        # A dynamic category's channel plays as the plain channel it is, whether or not it is
        # in the guide and whatever its guide row's switch says: its place in the category is
        # its own (17.10). Whether the category still sends it is asked at the tune-in
        # (_left_category), never here, so a play that is running or failing over is not cut by
        # a leave (17.6).
        member = output_member(row_id)
        # Its provider channel's lead carrier; None while no account carries the stream.
        ch = db.session.get(Channel, member.channel_id) if member is not None and member.channel_id else None
        if ch is None:
            return None
        return _channel_play(Play(feed_id, f'channel {ch.id} ({ch.name})', preview=preview),
                             ch, allowed, exclude_ids, viewer_id or leaving_id, cfg)
    if kind == KIND_LISTED:
        # In a category of the owner's own: as in a dynamic one, whichever way it came to be
        # there. Whether the category still sends it is the tune-in's to ask (_left_category).
        from .output_listings import lead_channel
        listing = db.session.get(OutputListing, row_id)
        ch = lead_channel(listing.provider_channel_id) if listing is not None else None
        if ch is None:
            return None
        return _channel_play(Play(feed_id, f'channel {ch.id} ({ch.name})', preview=preview),
                             ch, allowed, exclude_ids, viewer_id or leaving_id, cfg)
    if kind == KIND_LISTED_GROUP:
        listing = db.session.get(OutputListing, row_id)
        group = db.session.get(ChannelGroup, listing.group_id) if listing is not None and listing.group_id else None
        if group is None:
            return None
        return _group_play(Play(feed_id, f'merged channel {group.id} ({group.name})', group=group, preview=preview),
                           group, allowed, exclude_ids, viewer_id or leaving_id, cfg)
    if kind == KIND_DYNAMIC_GROUP:
        # A channel group in a dynamic category plays as the group does, from the member
        # serving_member() picks, and fails over through this same call (17.13). The group's
        # own place in the TV Guide and its On the output switch belong to its guide row and
        # are not asked: its place in the category is its own (17.10).
        member = output_member(row_id)
        group = db.session.get(ChannelGroup, member.group_id) if member is not None and member.group_id else None
        if group is None:
            return None
        return _group_play(Play(feed_id, f'merged channel {group.id} ({group.name})', group=group, preview=preview),
                           group, allowed, exclude_ids, viewer_id or leaving_id, cfg)
    if kind == KIND_PIP:
        from . import pip_channels
        return pip_channels.resolve_feed(feed_id, cfg, exclude_ids=exclude_ids, event_id=event_id,
                                         now=now, viewer_id=viewer_id, preview=preview,
                                         own_accounts=accounts is not None)
    if kind == KIND_UP_NEXT:
        from .sports_up_next import channels
        found = channels(everything=preview, number=row_id)
        if not found:
            return None
        return Play(feed_id, f'{found[0].name} (Up next channel {row_id})', fault=False, up_next=found[0],
                    preview=preview)
    if kind == KIND_SPORTS:
        play = _resolve_sports_play(feed_id, row_id, allowed, exclude_ids, event_id, now,
                                    sports_window(fcfg), cfg, viewer_id or leaving_id)
        if play is not None:
            play.preview = preview
        return play
    if kind == KIND_CHANNEL:
        # A plain channel's feed id names its provider channel, played as the row its place
        # in the TV Guide shows as; which account carries the play is _channel_play()'s.
        ch = guide_row_of(row_id)
        if ch is None:
            return None
        play = Play(feed_id, f'channel {ch.id} ({ch.name})', preview=preview)
        if not channel_on_output(ch.provider_channel_id) and not any_switch:
            play.why_none, play.fault = WHY_TAKEN_OFF, False
            return play
        return _channel_play(play, ch, allowed, exclude_ids, viewer_id or leaving_id, cfg)
    group = db.session.get(ChannelGroup, row_id)
    if group is None or (not group.in_guide and not preview):
        return None
    play = Play(feed_id, f'merged channel {group.id} ({group.name})', group=group, preview=preview)
    if not group.on_output and not preview and not any_switch:
        play.why_none, play.fault = WHY_TAKEN_OFF, False
        return play
    return _group_play(play, group, allowed, exclude_ids, viewer_id or leaving_id, cfg)


def _channel_play(play: 'Play', ch, allowed, exclude_ids, viewer_id, cfg) -> 'Play':
    """`play` given what plain channel `ch` plays now, or why it has nothing: the one pick a
    channel's guide row and a channel in a dynamic category both make (resolve_play()).

    `ch` is the row the channel shows as, and the channel is its provider channel: every
    account that carries the stream is a way to play it (dev/changelog/2036). `ch` itself
    while its account is one `allowed` has and can take the play. Otherwise the best other
    row of the same provider stream (duplicate_streams.playable_copies) on an account with a
    connection free; with none free, `ch` again when its account is allowed, so the refusal
    names its own account. The copies are narrowed before a seat is asked about
    (duplicate_streams.narrow_copies): a blocked account, one outside `allowed`, one whose
    logins or hosts are all switched off and one in `exclude_ids` are never chosen. A channel
    no account in `allowed` carries is refused as it is left off the list. A channel in no
    cluster costs no query here (dev/changelog/1876)."""
    from .channel_groups import blocked_account_ids_now
    from .duplicate_streams import narrow_copies, playable_copies
    if ch.stream_carried is False:
        # Nothing opens a channel none of the subscriptions lists (DESIGN-provider-lineups.md
        # 4.2). Not a fault of the play's: the channel says the same wherever it is listed.
        from .provider_channels import NOT_CARRIED_WORDS
        play.why_none, play.fault = NOT_CARRIED_WORDS, False
        return play
    own_allowed = allowed is None or ch.account_id in allowed
    copies = playable_copies(ch, cfg)
    if not own_allowed and not any(c.account_id in allowed for c in copies):
        if isinstance(allowed, LoginAccounts):
            play.why_none, play.own_accounts = WHY_LOGIN_ACCOUNT, True
        else:
            play.why_none = 'no account that carries it is one the IPTV output is allowed to serve from'
        return play
    if not copies:
        if ch.id in exclude_ids:
            play.why_none = 'it already failed this play'
            return play
        play.member = ch
        return play
    blocked = blocked_account_ids_now()
    if not own_allowed and isinstance(allowed, LoginAccounts):
        _leave_out([ch], _DROP_LOGIN)
    _leave_out([c for c in copies if c.account_id in blocked], _DROP_BLOCKED)
    if isinstance(allowed, LoginAccounts):
        _leave_out([c for c in copies if c.account_id not in allowed], _DROP_LOGIN)
    copies = narrow_copies(copies, blocked, allowed)
    play.copies = bool(copies)
    left = [c for c in ([ch] if own_allowed else []) + copies if c.id not in exclude_ids]
    if not left:
        if not own_allowed and not copies:
            play.why_none = ('the accounts that carry it and that this play may come from are '
                             'blocked or switched off right now')
        else:
            play.why_none = ('it and every other copy of its stream already failed this play'
                             if copies else 'it already failed this play')
        return play
    standing = _viewer_standing({c.account_id for c in left}, viewer_id, allowed)
    free = [c for c in left
            if c.account_id not in blocked and standing.of(c) == connlim.SEAT_FREE]
    play.member = free[0] if free else left[0]
    if play.member is not ch and (left[0] is ch or not own_allowed):
        own = ch.account.name if ch.account else f'account {ch.account_id}'
        other = play.member.account.name if play.member.account else f'account {play.member.account_id}'
        why = ((f'{own} is not one of this IPTV output login\'s own accounts.'
                if isinstance(allowed, LoginAccounts)
                else f'{own} is not one the IPTV output is allowed to play from.')
               if not own_allowed
               else f'{own} is blocked right now.' if ch.account_id in blocked
               else f'{own} had no connection free.')
        play.copy_why = f'Started on the copy of "{ch.name}" on {other}: {why}'
        if own_allowed and ch.account_id in blocked:
            # Passed over for a copy because of the block: only now, since a blocked channel
            # with no usable copy is still the pick, so its refusal names its own account.
            _leave_out([ch], _DROP_BLOCKED)
    return play


def _group_play(play: 'Play', group, allowed, exclude_ids, viewer_id, cfg=None) -> 'Play':
    """`play` given the member of `group` it plays now, or why it has none: the one pick a
    group's guide row and a group in a dynamic category both make (resolve_play()).

    A member brings its copies on other accounts (channel_groups.stream_candidates(),
    DESIGN-provider-streams.md 8.1), so a member whose account is blocked or has no
    connection free plays through another account before the group moves to a different
    stream, and the play says so. Never a copy outside `allowed`."""
    from .channel_groups import (blocked_account_ids_now, recording_members, serving_member,
                                 stands_in_for, stream_candidates)
    from .test_lookup import latest_tests_by_channel
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    blocked = blocked_account_ids_now()
    members, why = _members_for_feed(group, blocked, allowed)
    all_blocked = not members and why == _DROP_BLOCKED
    if all_blocked:
        # Every member is on a blocked account: only a copy one of them brings can play.
        members = [m for m in recording_members(group.memberships)
                   if allowed is None or m.account_id in allowed]
    if not members:
        play.why_none, play.own_accounts = _group_why(group, why), why == _DROP_LOGIN
        return play
    # A member on a blocked account is not played, and still brings its copies, which the
    # group's lock then judges like any candidate.
    lent = ([] if all_blocked else
            [m for m in recording_members(group.memberships)
             if m.account_id in blocked and (allowed is None or m.account_id in allowed)])
    latest = latest_tests_by_channel([m.id for m in members + lent])
    found = {}

    def _copies(kept, dropped, latest_by_channel):
        found['streams'] = stream_candidates(group, kept, latest_by_channel, cfg,
                                             lend=list(dropped) or lent, blocked=blocked,
                                             allowed=allowed)
        return found['streams']

    from .channel_groups import is_streaking
    choice = serving_member(group, latest, blocked_account_ids=blocked, members=members,
                            exclude_ids=exclude_ids, copies=_copies,
                            seat_standing=lambda ids: _viewer_standing(ids, viewer_id, allowed))
    member = choice.member
    if all_blocked and (member is None or member.account_id in blocked):
        play.why_none = _GROUP_WHY[_DROP_BLOCKED]
        return play
    if member is None:
        play.why_none = 'every channel in the merged channel already failed this play'
        return play
    play.member = member
    play.copy_group_id = group.id
    own = stands_in_for(found.get('streams'), member)
    if own is not None:
        own_account = own.account.name if own.account else f'account {own.account_id}'
        other = member.account.name if member.account else f'account {member.account_id}'
        why = (f'{own_account} is blocked right now.' if own.account_id in blocked
               else 'it already failed this play.' if own.id in exclude_ids
               else f'it is failing its health checks on {own_account}.'
               if is_streaking(own)
               else f'{own_account} had no connection free.')
        play.copy_why = f'Started on the copy of "{own.name}" on {other}: {why}'
    return play


# ── The relay ──────────────────────────────────────────────────────────────────────────────

class Ring:
    """A fixed-size queue of arrival-stamped chunks between the reader thread and the
    HTTP response that has the play (one at a time, take_up()). The reader appends; when the total passes `capacity` the oldest chunks
    are dropped and `dropped` counts the bytes, which is how an IPTV player that stopped reading is
    noticed (REASON_CLIENT_TOO_SLOW) rather than queued for. `take()` hands the consumer
    the oldest chunk once it has aged `reserve` seconds, so the viewer plays that far behind
    live and a gap shorter than it plays through (section 4.3).

    The reserve gives way to the ring, never the other way round: once the ring is fuller
    than `pressure`, the oldest chunk is released whatever its age, and `released_early`
    counts those bytes. A provider opens a connection with 13 to 29 seconds of the channel at
    once (dev/changelog/942, 997), and holding all of that for the reserve in a ring it does
    not fit lost the head of the stream before the viewer could be given any of it - every
    play of an HD channel ended at nothing sent (dev/docs/BUGS.md 2026-11-12). A viewer on
    less reserve than was asked for is still watching.

    `dropped_unripe` is the part of `dropped` that was evicted before it had aged the
    reserve: more arrived inside the reserve than the ring holds, faster than the viewer took
    what the pressure released (REASON_BUFFER_TOO_SMALL). The rest of `dropped` had been the
    viewer's to take for a while (REASON_CLIENT_TOO_SLOW).

    A source can be held (hold_source()), whole or from a moment on: nothing of that is released,
    ripe or not, while its bytes are arriving the way the provider's offline clip does, until the
    relay knows which it is (_judge_arrival(), dev/docs/BUGS.md 2026-12-26, 2026-12-27). The hold gives way to the ring as
    the reserve does: past `pressure` the oldest chunk goes out whatever is held. Each chunk
    carries the number of the source it came from (counted up at mark()) and the stream's
    latest timestamp when it arrived, so clear() can say how far the player was really sent."""

    def __init__(self, capacity: int, reserve: float):
        self.capacity = max(int(capacity), READ_CHUNK)
        self.reserve = max(float(reserve), 0.0)
        self.pressure = int(self.capacity * RESERVE_RING_SHARE)
        self._chunks: deque = deque()
        self.size = 0
        self.dropped = 0
        self.dropped_unripe = 0
        self.released_early = 0
        self.total_in = 0
        # Which response may read, counted up each time a TV takes its play up again, and
        # whether the next SOURCE_MARK is kept for that (hold_for_reader()).
        self.reader = 0
        self.holding = False
        # The source appending now, the first source held (None: none is) and when the first of
        # its held bytes arrived, and the source and timestamp of the last chunk taken.
        self.source = 0
        self.held: Optional[int] = None
        self.held_from = float('-inf')
        # When a hold last ended: what it held was the player's to take only from then.
        self._let_go_at = float('-inf')
        # The stream's timestamp of the first bytes the response reading now was handed: a
        # player counts its place in a response from there (rewind_pause(), rewind_seek()).
        self.response_at: Optional[float] = None
        # When the player last took anything, or took its play up again (untaken_age()).
        self._took_at = float('-inf')
        self._taken: tuple = (0, None)
        self._cv = threading.Condition()

    def append(self, data: bytes, now: Optional[float] = None, at: Optional[float] = None) -> None:
        """`at` is the latest timestamp in the stream once `data` is counted (OutputClock.end)."""
        now = time.monotonic() if now is None else now
        with self._cv:
            self._append_locked(data, now, at)

    def _append_locked(self, data: bytes, now: float, at: Optional[float]) -> None:
        self._chunks.append((now, data, self.source, at))
        self.size += len(data)
        self.total_in += len(data)
        while self.size > self.capacity and len(self._chunks) > 1:
            arrived, old, _source, _at = self._chunks.popleft()
            self.size -= len(old)
            self.dropped += len(old)
            if arrived + self.reserve > now:
                self.dropped_unripe += len(old)
        self._cv.notify_all()

    def take(self, timeout: float, now: Optional[float] = None,
             reader: Optional[int] = None) -> Optional[bytes]:
        """The oldest chunk once it is `reserve` old, or sooner while the ring is fuller
        than `pressure`; None after `timeout` with nothing releasable. `reader` is the response
        asking: ReaderGone once a later one has the play, or once what comes next is the new
        source a TV is coming back for."""
        deadline = (time.monotonic() if now is None else now) + timeout
        with self._cv:
            while True:
                if reader is not None and reader != self.reader:
                    raise ReaderGone
                now = time.monotonic()
                if self._chunks:
                    arrived, data, source, at = self._chunks[0]
                    if reader is not None and self.holding and data is SOURCE_MARK:
                        raise ReaderGone
                    ripe = arrived + self.reserve <= now
                    held = self._held_locked(source, data, arrived)
                    if (ripe and not held) or self.size > self.pressure:
                        self._chunks.popleft()
                        self.size -= len(data)
                        self._took_at = now
                        if not ripe or held:
                            self.released_early += len(data)
                        if data is not SOURCE_MARK:
                            self._taken = (source, at)
                            if self.response_at is None:
                                self.response_at = at
                        return data
                    # A held chunk waits for hold_source(False), drop_held() or clear(), which
                    # notify, or for the next mark(), whose append does.
                    wait = min(arrived + self.reserve - now if not ripe else HOLD_POLL_SECONDS,
                               deadline - now)
                else:
                    wait = deadline - now
                if wait <= 0:
                    return None
                self._cv.wait(wait)

    def touch(self) -> None:
        """The player is about to take again after a wait it said it was making (a TV that was
        paused, or is opening its play at another place): untaken_age() counts from now."""
        with self._cv:
            self._took_at = time.monotonic()

    def taken_source(self) -> int:
        """The number of the source the last chunk taken came from. Only the response reading
        asks, right after its take()."""
        return self._taken[0]

    def untaken_age(self, now: Optional[float] = None) -> float:
        """How long the player has taken nothing while there was something for it to take - the one
        measure of an IPTV player that has stopped reading. Zero while nothing is releasable, so a
        provider that stopped sending never reads as an idle IPTV player. How much is waiting says
        nothing here: each channel a play moves to opens with a burst, so one that moved a few
        times has half a minute queued and plays through it at its own pace. A player that falls
        further and further behind is what `dropped` finds."""
        now = time.monotonic() if now is None else now
        with self._cv:
            if not self._chunks:
                return 0.0
            arrived, data, source, _at = self._chunks[0]
            if self._held_locked(source, data, arrived):
                return 0.0      # the relay is keeping it back, not the player leaving it
            return max(0.0, now - max(arrived + self.reserve, self._let_go_at, self._took_at))

    def _held_locked(self, source: int, data, arrived: float) -> bool:
        if self.held is None or data is SOURCE_MARK or source < self.held:
            return False
        return source > self.held or arrived >= self.held_from

    def hold_source(self, on: bool, since: Optional[float] = None) -> None:
        """Keep back what the source appending now has sent from `since` on (None: all of it), or
        let it go again."""
        with self._cv:
            self._hold_locked(on, since)
            self._cv.notify_all()

    def _hold_locked(self, on: bool, since: Optional[float]) -> None:
        if self.held is not None and not on:
            self._let_go_at = time.monotonic()
        self.held = self.source if on else None
        self.held_from = since if on and since is not None else float('-inf')

    @property
    def holding_source(self) -> bool:
        return self.held is not None

    def drop_held(self) -> tuple:
        """Drop what is held and end the hold; what came before it stays. (bytes dropped, the
        latest timestamp the player has been sent of that source or still will be, None when
        there is none, for OutputClock.rewind()). (0, None) with no hold."""
        with self._cv:
            if self.held is None:
                return 0, None
            kept = deque(c for c in self._chunks if not self._held_locked(c[2], c[1], c[0]))
            dropped = self.size - sum(len(c[1]) for c in kept)
            self._chunks, self.size, held = kept, self.size - dropped, self.held
            self.held = None
            self._cv.notify_all()
            for _arrived, data, source, at in reversed(kept):
                if source >= held and data is not SOURCE_MARK and at is not None:
                    return dropped, at
            source, at = self._taken
            return dropped, (at if source >= held else None)

    def wake(self) -> None:
        with self._cv:
            self._cv.notify_all()

    def mark(self) -> None:
        """Put SOURCE_MARK in the queue: the bytes after it come from another ffmpeg. It is
        zero-length, so it changes no count and is released in order with the bytes around it.
        A hold on the source before it ends here: what is left of that one goes out."""
        with self._cv:
            self.source += 1
            self._hold_locked(False, None)
        self.append(SOURCE_MARK)

    def hold_for_reader(self) -> None:
        """Keep what the next source sends for a new response: the one reading now ends at that
        source's SOURCE_MARK. A provider opens with up to half a minute of the channel at once,
        from a keyframe, and the old response would have taken it."""
        with self._cv:
            self.holding = True
            self._cv.notify_all()

    def take_up(self) -> Optional[int]:
        """The number of the response that reads from here on, from the first byte of the source
        playing now; what is left of the ones before it is dropped. None when nothing is held."""
        with self._cv:
            if not self.holding:
                return None
            starts = [i for i, chunk in enumerate(self._chunks) if chunk[1] is SOURCE_MARK]
            for _ in range(starts[-1] + 1 if starts else 0):
                self.size -= len(self._chunks.popleft()[1])
            self.holding = False
            self.reader += 1
            self.response_at = None
            self._took_at = time.monotonic()
            self._cv.notify_all()
            return self.reader

    def ends_with(self, reader: int) -> bool:
        """Whether the play ends when response `reader` closes: not while a new one is awaited or
        has taken over. A TV that never comes back leaves the held bytes unread, which
        untaken_age() reads as an idle player."""
        with self._cv:
            return reader == self.reader and not self.holding

    def set_reserve(self, reserve: float) -> None:
        """A new reserve from the next chunk on: a waiting screen plays on none, and the game
        it moves to on the configured one."""
        with self._cv:
            self.reserve = max(float(reserve), 0.0)
            self._cv.notify_all()

    def clear(self) -> Optional[float]:
        """Drop everything queued and any hold. The stream's latest timestamp that was taken
        from the source appending now, None when nothing of it was (OutputClock.rewind())."""
        with self._cv:
            self._chunks.clear()
            self.size = 0
            self.held = None
            self._cv.notify_all()
            source, at = self._taken
            return at if source == self.source else None


#: How much of a channel a shared connection keeps behind its newest byte, past the reserve,
#: for a play that joins late to start on a keyframe (dev/docs/DESIGN-shared-connection.md 5).
#: Room for the ten seconds between keyframes some providers send.
JOIN_WINDOW_SECONDS = 15.0
#: And the most of its buffer that stretch may take.
JOIN_WINDOW_SHARE = 0.5


class _FanRing(Ring):
    """A shared connection's ring (dev/docs/DESIGN-shared-connection.md 3, 5): what its
    ffmpeg sends goes straight to the Ring of every play on the connection, the same bytes
    object to each, and into the stretch a late joiner starts from. Nothing reads from it, so
    nothing a player does reaches the append, and a play's reserve, its idle and too-slow
    checks and a TV's take-up stay its own Ring's.

    It queues only while a source is held (_judge_arrival): what is held reaches no play, goes
    out in order when the hold ends, and oldest first once the queue is fuller than `pressure`,
    as a Ring's hold gives way. It never drops. What arrived since the held burst began had gone
    to each play's own Ring before the burst was long enough to be told apart, so a hold here
    holds that there as well (dev/docs/BUGS.md 2026-12-27).

    It hands on whole 188-byte packets, so a joiner can start on one and a play's timestamps
    can be moved (proc_utils.shift_timestamps()). `_viewers` is [(play, seconds added to its
    timestamps)], guarded by the ring's own lock; the order is who came first. Lock order:
    _lock, then this ring's, then a play's ring's. The emit takes neither of the first two
    again."""

    def __init__(self, capacity: int, reserve: float):
        super().__init__(capacity, 0.0)
        from .pip_engine import PictureBuffer
        self.join_age = max(float(reserve), 0.0)
        self.window = PictureBuffer(keep_seconds=self.join_age + JOIN_WINDOW_SECONDS,
                                    max_bytes=max(int(self.capacity * JOIN_WINDOW_SHARE), READ_CHUNK))
        self._viewers: list = []
        self._carry = b''
        # Where its ffmpeg's timestamps start: the resume point of the play that opened it.
        self.origin = 0.0
        self.held_released = 0
        # While a source every play will start again from is being put in (restart_viewers()):
        # what arrives goes to the late joiner's stretch and to no play.
        self._paused = False
        # The minutes kept for the TVs on it that can pause and rewind (app/rewind.py,
        # dev/docs/DESIGN-own-player.md 16): None while no such TV is on it. A play that is
        # behind live is sent from it by a follower of its own (`RelaySession._behind`) and is
        # handed nothing here.
        self.stretch: Optional[rewind.Stretch] = None
        # The commercial detector's look at the source appending now (app/commercials/live.py),
        # None while nothing asked for one. One that ended by itself stays, so its keeper sees
        # that this source had its turn.
        self.check: Optional[commercials_live.LiveCheck] = None

    def _append_locked(self, data: bytes, now: float, at: Optional[float]) -> None:
        if data is SOURCE_MARK:
            self._flush_locked()
            self._carry = b''
            self.window.mark()
            if self.stretch is not None:
                self.stretch.mark()
            self._end_check_locked(commercials_live.ENDED_SOURCE)
            return
        if self._carry:
            data = self._carry + data
        odd = len(data) % TS_PACKET
        self._carry = data[len(data) - odd:] if odd else b''
        if odd:
            data = data[:len(data) - odd]
        if not data:
            return
        self.total_in += len(data)
        if self.held is None and not self._chunks:
            self._emit_locked(data, now, at)
            return
        self._chunks.append((now, data, self.source, at))
        self.size += len(data)
        # With what each play's own Ring already holds of the burst: letting go puts both in that one
        # Ring at once, and past its size a real feed's bytes would be lost.
        while self._chunks and self.size + max((v.ring.size for v, _s in self._viewers), default=0) > self.pressure:
            self.held_released += self._pop_emit_locked()
        if self.held is None:
            self._flush_locked()
        self._cv.notify_all()

    def _pop_emit_locked(self) -> int:
        now, data, _source, at = self._chunks.popleft()
        self.size -= len(data)
        self._emit_locked(data, now, at)
        return len(data)

    def _flush_locked(self) -> None:
        while self._chunks:
            self._pop_emit_locked()

    def _emit_locked(self, data: bytes, now: float, at: Optional[float]) -> None:
        points = ts_join_points(data)
        self.window.append(data, now, at, points)
        if self.stretch is not None:
            self.stretch.append(data, now, at, points)
        if self.check is not None:
            self.check.append(data, now, at)
        self._taken = (self.source, at)
        if self._paused:
            return
        for viewer, shift in self._viewers:
            if viewer._behind is not None:
                continue
            moved = None if at is None else at + shift
            viewer.ring.append(data, now, at=moved)
            viewer.clock.note(moved, self)

    def hold_source(self, on: bool, since: Optional[float] = None) -> None:
        with self._cv:
            self._hold_locked(on, since)
            if not on:
                self._flush_locked()
            for viewer, _shift in self._viewers:
                viewer.ring.hold_source(on, since)
            self._cv.notify_all()

    def mark(self) -> None:
        with self._cv:
            if self.held is not None:
                self.hold_source(False)
            super().mark()

    def clear(self) -> Optional[float]:
        """As a Ring's, and the stretch kept for late joiners goes with it: a connection is
        cleared when it ends, and an ended play still names this ring as its clock's last
        source for as long as Recent plays keeps the play, so what the ring held would stay in
        memory with it (dev/docs/BUGS.md 2026-12-27)."""
        from .pip_engine import PictureBuffer
        with self._cv:
            self.window = PictureBuffer(keep_seconds=self.window._keep_seconds,
                                        max_bytes=self.window._max_bytes)
            self._carry = b''
            for viewer, _shift in self._viewers:
                self._unfollow_locked(viewer)
            self._end_stretch_locked()
            self._end_check_locked(commercials_live.ENDED_CHANNEL)
        return super().clear()

    def join(self, viewer: 'RelaySession', resume_at: float) -> float:
        """Put `viewer` on the connection: it is given the stretch a late joiner starts from,
        each chunk with the time it arrived, so what is older than its reserve goes out at
        once, and every chunk after. `resume_at` is where its own timestamps carry on from
        (OutputClock.resume_at()), 0 for a response that has been sent nothing: that one is
        sent the connection's timestamps as they are. Returns the seconds added to them. The
        caller has marked the play's ring and named this ring to its clock, and holds _lock."""
        with self._cv:
            chunks, start_at = self.window.joiner_chunks(self.join_age)
            shift = 0.0
            if resume_at > 0:
                shift = resume_at - (start_at if chunks and start_at is not None else self.origin)
            if abs(shift) < 0.001:
                shift = 0.0
            viewer._joined_at = resume_at
            if shift:
                viewer._shifts[viewer.ring.source] = shift
            for arrived, data, at in chunks:
                moved = None if at is None else at + shift
                viewer.ring.append(data, arrived, at=moved)
                viewer.clock.note(moved, self)
            if self.held is not None:
                viewer.ring.hold_source(True, self.held_from)
            self._viewers.append((viewer, shift))
            self._keep_for_locked(viewer)
            return shift

    # ── Finding commercials (app/commercials/live.py) ──────────────────────────────────────

    def _tv_on_it_locked(self) -> bool:
        return any(v.device_id is not None for v, _shift in self._viewers)

    def _end_check_locked(self, why: str) -> None:
        check, self.check = self.check, None
        if check is not None:
            check.close(why)

    def start_check(self, check: 'commercials_live.LiveCheck', source: int) -> bool:
        """Give `check` what is held of the source playing now, then every chunk after. False, with
        nothing given, when source number `source` is no longer the one playing, it has a check
        already, or no ChannelBin TV is on the connection any more."""
        with self._cv:
            if self.source != source or self.check is not None or not self._tv_on_it_locked():
                return False
            held, starts_at = self.window.joiner_chunks(float('inf'))
            # Never so much that the check has fallen behind before it began: a big buffer setting
            # holds more than may wait for the detector.
            size, held = sum(len(data) for _arrived, data, _at in held), deque(held)
            while size > commercials_live.START_MAX_BYTES:
                _arrived, data, starts_at = held.popleft()
                size -= len(data)
            check.begin(starts_at)
            for arrived, data, at in held:
                check.append(data, arrived, at)
            self.check = check
            return True

    def end_check(self, why: str) -> None:
        with self._cv:
            self._end_check_locked(why)

    # ── Pause and rewind (dev/docs/DESIGN-own-player.md 16) ────────────────────────────────

    def _keep_for_locked(self, viewer: 'RelaySession') -> None:
        """Start keeping the stream when `viewer` is a play that may pause and nothing is kept
        yet. One that failed stays as it is, so its sentence can be told, until the settings
        change or the connection ends."""
        if self.stretch is None and viewer.rewind_on:
            self.stretch = rewind.Stretch(viewer.rewind_root, viewer.rewind_keep,
                                          label=f'"{viewer.channel_name}"')

    def _end_stretch_locked(self) -> None:
        stretch, self.stretch = self.stretch, None
        if stretch is not None:
            stretch.close()

    def _end_unused_stretch_locked(self) -> None:
        """Kept only while a TV that can use it is watching."""
        if not any(v.rewind_on for v, _shift in self._viewers):
            self._end_stretch_locked()

    def _unfollow_locked(self, viewer: 'RelaySession', note: str = '') -> None:
        """Stop `viewer`'s follower and end its pause. With `note`, a play that was behind is
        also told why it is at live now (`play-live`): for a play taken off what it was behind
        on by something other than its own TV. A pause that ends here is not counted against
        the play as time it read nothing."""
        follower, viewer._behind = viewer._behind, None
        if viewer.paused:
            viewer.paused = False
            viewer.ring.touch()
        if follower is not None:
            follower.stop()
            if note:
                viewer.rewind_note, viewer.rewind_detail = note, ''
                viewer.rewind_turns += 1

    def _follow_locked(self, viewer: 'RelaySession', seq: int, offset: int, shift: float) -> None:
        ring, clock = viewer.ring, viewer.clock

        def emit(data: bytes, arrived: float, at: Optional[float]) -> None:
            moved = None if at is None else at + shift
            ring.append(data, arrived, at=moved)
            clock.note(moved, self)

        viewer._behind = rewind.Follower(
            self.stretch, seq, offset, room=lambda: ring.size < rewind.FEED_LOW_WATER_BYTES,
            emit=emit, lost=lambda follower: _rewind_lost(viewer, follower)).start()

    def go_behind(self, viewer: 'RelaySession') -> bool:
        """From the next chunk on, `viewer` is sent from what is kept, as fast as it takes it:
        for a TV that paused. Nothing is skipped or sent twice, and its response carries on.
        False when nothing can be kept for it. The caller holds _lock."""
        with self._cv:
            if viewer._behind is not None:
                return True
            shift = next((s for v, s in self._viewers if v is viewer), None)
            if shift is None:
                return False
            self._keep_for_locked(viewer)
            if self.stretch is None or not self.stretch.usable:
                return False
            self._follow_locked(viewer, self.stretch.next_seq, 0, shift)
            return True

    def newest_at(self) -> Optional[float]:
        """The connection's latest timestamp handed on: where live is."""
        with self._cv:
            return self._taken[1]

    def shift_of(self, viewer: 'RelaySession') -> Optional[float]:
        """The seconds added to `viewer`'s timestamps now; None when it is not on here."""
        with self._cv:
            return next((s for v, s in self._viewers if v is viewer), None)

    def seek(self, viewer: 'RelaySession', target_at: float) -> Optional[float]:
        """Start `viewer` again at the connection's timestamp `target_at`, on the keyframe at
        or before it, for a new response (Ring.hold_for_reader()), its own timestamps carried
        on. The connection's timestamp where it landed, or None when nothing is kept to start
        from. The caller holds _lock."""
        with self._cv:
            if self.stretch is None or not any(v is viewer for v, _s in self._viewers):
                return None
            point = self.stretch.start_point(target_at)
            if point is None:
                return None
            seq, offset, at = point
            landed = at
            paused = viewer.paused
            self._unfollow_locked(viewer)
            viewer.paused = paused
            viewer.ring.hold_for_reader()
            viewer.ring.mark()
            viewer.clock.new_source(self)
            resume_at = viewer.clock.resume_at()
            shift = resume_at - (at if at is not None else self.origin) if resume_at > 0 else 0.0
            if abs(shift) < 0.001:
                shift = 0.0
            viewer._joined_at = resume_at
            if shift:
                viewer._shifts[viewer.ring.source] = shift
            self._viewers = [(v, shift if v is viewer else s) for v, s in self._viewers]
            self._follow_locked(viewer, seq, offset, shift)
            return landed

    def to_live(self, viewer: 'RelaySession', reopen: bool) -> bool:
        """Put a play that is behind back at live, as a play joining late starts. With `reopen`
        for a new response; without, in the middle of the one it has. False when it is not on
        this connection. The caller holds _lock."""
        with self._cv:
            if not any(v is viewer for v, _s in self._viewers):
                return False
            self._unfollow_locked(viewer)
            self._viewers = [(v, s) for v, s in self._viewers if v is not viewer]
            if reopen:
                viewer.ring.hold_for_reader()
            viewer.ring.mark()
            viewer.clock.new_source(self)
            self.join(viewer, viewer.clock.resume_at())
            return True

    def drop_stretch(self) -> list:
        """Let go of what is kept; every play that was behind is at live again, in the
        response it has. Returns those plays. The caller holds _lock."""
        with self._cv:
            behind = [v for v, _s in self._viewers if v._behind is not None]
            for viewer in behind:
                self.to_live(viewer, reopen=False)
            self._end_stretch_locked()
            return behind

    def pause(self, on: bool = True) -> None:
        """Stop handing what arrives to the plays (the late joiner's stretch still takes it),
        or hand it on again. For a source the plays are to start again from, while it is put
        in: restart_viewers() ends the pause."""
        with self._cv:
            self._paused = on

    def restart_viewers(self) -> list:
        """Start every play on the connection again from the source appending now, as a play
        joining late starts: on a keyframe, with its own timestamps carried on from what it was
        last sent, and what its reserve allows sent at once. For a connection whose bytes now
        come from somewhere else in the middle of its plays' responses (a recording's file in
        place of its ffmpeg). Ends a pause. Returns the plays. The caller holds _lock."""
        with self._cv:
            viewers, self._viewers = [v for v, _shift in self._viewers], []
            self._paused = False
            for viewer in viewers:
                self._unfollow_locked(viewer, REWIND_SWITCHED)
                viewer.ring.mark()
                viewer.clock.new_source(self)
                self.join(viewer, viewer.clock.resume_at())
            return viewers

    def leave(self, viewer: 'RelaySession') -> int:
        """Take `viewer` off. How many plays are left on the connection."""
        with self._cv:
            self._unfollow_locked(viewer, REWIND_SWITCHED)
            self._viewers = [(v, shift) for v, shift in self._viewers if v is not viewer]
            self._end_unused_stretch_locked()
            if not self._tv_on_it_locked():
                self._end_check_locked(commercials_live.ENDED_LEFT)
            return len(self._viewers)

    def viewers(self) -> list:
        with self._cv:
            return [v for v, _shift in self._viewers]

    def viewers_shifted(self) -> list:
        """[(play, the seconds added to its timestamps)]."""
        with self._cv:
            return list(self._viewers)

    def leave_all(self) -> list:
        with self._cv:
            gone, self._viewers = [v for v, _shift in self._viewers], []
            for viewer in gone:
                self._unfollow_locked(viewer, REWIND_SWITCHED)
            self._end_stretch_locked()
            self._end_check_locked(commercials_live.ENDED_CHANNEL)
            return gone


@dataclass
class RelaySession:
    id: str
    feed_id: int
    label: str                       # what the IPTV player asked for: 'channel 5 (CNN)' or 'group 2 (...)'
    client: str                      # the IPTV player's address
    group_id: Optional[int]
    channel_id: int
    channel_name: str
    account_id: int
    ring: Ring = field(repr=False)
    idle_timeout: float = 30.0
    # The latest timestamp sent, which the next source starts from (proc_utils.OutputClock).
    # Fed by the play's reader; read at a launch, after the last reader was joined or, past the
    # 5 s a swap waits for it, given up on (the clock takes nothing more from that one).
    clock: OutputClock = field(default_factory=OutputClock, repr=False)
    max_seconds: float = 12 * 3600
    stall_timeout: float = 30.0
    # watchdog.slow_delivery_*; each adopted ffmpeg gets a fresh SlowDeliveryCheck from them, so
    # a new connection's window always refills from scratch (_adopt).
    slow_ratio: float = 0.0
    slow_window: float = 60.0
    slow_delivery: Optional[SlowDeliveryCheck] = field(default=None, repr=False)
    slow_read_mono: float = 0.0
    # watchdog.fast_delivery_* and watchdog.placeholder_content_ratio, the recorder's own
    # settings; each adopted ffmpeg gets a fresh FastDeliveryCheck and VideoArrivalMonitor, as a
    # recording's segment does (_adopt).
    fast_ratio: float = 0.0
    fast_window: float = 120.0
    placeholder_ratio: float = 0.0
    # The hold on what arrives like the offline clip (_judge_arrival): the source being judged
    # (a provider's channel or a recording's file, else None), how it is arriving, since when it
    # has been held, and how many bytes held that way this play was never sent.
    _judged_proc: Optional[object] = field(default=None, repr=False)
    _arrival: ArrivalMeter = field(default_factory=ArrivalMeter, repr=False)
    _held_since: Optional[float] = field(default=None, repr=False)
    # The ffmpeg whose remaining bytes are thrown away: one the offline-clip verdict has
    # left, whose reader may still be draining its pipe.
    _discard_proc: Optional[object] = field(default=None, repr=False)
    clip_bytes_kept_back: int = 0
    fast_delivery: Optional[FastDeliveryCheck] = field(default=None, repr=False)
    video: Optional[VideoArrivalMonitor] = field(default=None, repr=False)
    # Whether this play has been sent a video frame at all, on any channel: until it has, a
    # frame count standing at 0 is a radio mount or a stream that never sends its declared
    # video, never a picture that stopped (the recorder's own gate, dev/changelog/1209).
    seen_video: bool = False
    # On a shared connection: what its channel measured when it sent sound and no picture ('' while
    # it has not), and, once the channel has been scored for it, what holds that observation's id
    # (_Departure.holder): one score, however many plays it cost, and every play's answer settles it.
    no_picture: str = ''
    _no_picture_held: Optional[list] = field(default=None, repr=False)
    # On a play: when it next asks for a channel with a picture, and the channels it left for
    # having none, which it goes back to rather than end (_sound_again).
    _picture_ask_mono: float = 0.0
    sound_only: set = field(default_factory=set)
    # Bytes read from the current ffmpeg's stdout, the stream's own side of the ring: what
    # VideoArrivalMonitor sees growing while the frame count stands. Never bytes_sent, which is
    # the IPTV player's side.
    bytes_in: int = 0
    # Each look _live_verdict took at the channel, oldest first, for play_readings():
    # (monotonic, launched_mono, content seconds or None, video frames or None, bytes_in).
    readings: deque = field(default_factory=lambda: deque(maxlen=READINGS_KEPT), repr=False)
    # A sample of what this play sends its player, while one is being taken (start_sample()).
    sample: Optional['PlaySample'] = field(default=None, repr=False)
    pace_realtime: bool = False
    proc: Optional[subprocess.Popen] = field(default=None, repr=False)
    stderr_path: str = ''
    stderr_channel: str = ''         # the channel the spool at stderr_path is the ffmpeg of
    # The provider ffmpeg being timed for the clean-play credit, (channel id, adopted mono), set
    # in _adopt beside launched_mono and bytes_in; and how it is ending, (REASON_*, seconds the
    # stream had been quiet), claimed under _lock by whoever stops it first (_claim_stretch_end).
    _stretch: Optional[tuple] = field(default=None, repr=False)
    _stretch_end: Optional[tuple] = field(default=None, repr=False)
    reader: Optional[threading.Thread] = field(default=None, repr=False)
    state: str = STATE_STARTING
    reason: Optional[str] = None
    detail: str = ''
    started_mono: float = 0.0
    started_at: datetime = field(default_factory=datetime.utcnow)
    ended_at: Optional[datetime] = None
    ended_mono: float = 0.0          # set with ended_at, so an ended play's length stops counting
    launched_mono: float = 0.0       # when the current member's ffmpeg was started
    last_data_mono: Optional[float] = None
    last_read_mono: Optional[float] = None
    bytes_sent: int = 0
    # {account_id: seconds} each account's ffmpeg ran for this play, and the one running now as
    # (proc, account_id, started_mono). Closed per ffmpeg, so a play that moved credits each
    # account its own part; a waiting screen or Up next picture opens none (_close_phase_locked).
    # On a shared connection the time is counted on the account once, by one of the plays on it
    # (_count_time_locked), and the others name the account with 0.
    account_seconds: dict = field(default_factory=dict)
    _phase: Optional[tuple] = field(default=None, repr=False)
    # Who the play shared a connection with, {their play's id: {'login', 'who', 'seconds'}}: the
    # time both were on it, added up as either leaves (_count_time_locked).
    shared_with: dict = field(default_factory=dict)
    # Members that died this play, so a failover never returns to one (section 4.5). Never one
    # that was only refused a seat (SeatRefused): that one is out of a single walk and no more.
    failed_ids: set = field(default_factory=set)
    # {game: the channels a person marked for this play alone ("Just this play")}: the ones like them go
    # after the game's others for the rest of it (app/channel_likeness.py).
    like_marks: dict = field(default_factory=dict)
    # The other rows of the provider streams a feed died on this play (duplicate_streams.
    # same_stream_ids): out of every walk a failover makes, so a copy of a stream it left is
    # reached only through _copy_after_failure(), under the one-copy cap (dev/changelog/1894).
    same_stream_ids: set = field(default_factory=set)
    # What the play has learned about the streams it left, as a recording keeps it
    # (RecordingState's three, stream_outcome.judge_departure()): the departures it could not
    # place, {stream key: [(account id, the score's holder, account name)]}; the streams it
    # found dead; the accounts a move to a copy already left. And every row of each stream it
    # left, {stream key: ids}, so a dead stream's rows stay out of a move by hand too.
    unconfirmed_left: dict = field(default_factory=dict)
    dead_stream_keys: set = field(default_factory=set)
    copy_left_accounts: set = field(default_factory=set)
    stream_rows: dict = field(default_factory=dict)
    # The streams it left for a failure nobody could place whose one copy on another account
    # is still to be asked, once nothing else plays: {stream key: _Owed}, newest last.
    copy_owed: dict = field(default_factory=dict)
    # The streams found down that a last resort has already taken one row of (_last_resort).
    last_resort_keys: set = field(default_factory=set)
    # The stream (duplicate_streams.row_key()) and the account name of the channel playing now,
    # set with channel_id at each launch, so the reaper can judge a departure with no query.
    stream_key: Optional[int] = None
    account_name: str = ''
    # The group whose switches say which rows of a stream this play may move to
    # (recording_copies.group_allows()): a group's play's own group, or the group a sports
    # channel's walk took its channel from; None for a plain channel.
    copy_group_id: Optional[int] = None
    # The game the memory above was gathered on (_forget_streams_locked).
    streams_event_id: Optional[int] = None
    # watchdog.early_fail_window_seconds: a channel streaming this long after its launch has
    # proved its stream plays (_stream_played), as a recording's segment does.
    early_fail_window: float = 60.0
    _played_checked: bool = field(default=False, repr=False)
    # (account id, when its connection closed) for the channel a failover just left: an open on the
    # same account waits out SETTLE_SECONDS from then when the account was at its limit.
    _left: Optional[tuple] = field(default=None, repr=False)
    # How many times in a row every channel carrying a sports play's game failed it, sending it
    # back to its waiting screen: the rung of the recorder's dead-stream ladder its next try waits.
    failed_rounds: int = 0
    # How long its waiting screen waits before asking again (_recheck_interval).
    recheck_seconds: float = SCREEN_RECHECK_SECONDS
    # Whether it went back to its waiting screen after playing a game (_put_on_screen), for its
    # line in Recent plays.
    returned_to_screen: bool = False
    failovers: list = field(default_factory=list)    # [FeedMove]
    # Each channel the play was on, oldest first (PlayStretch), and the one whose ffmpeg is being
    # timed now, closed with the phase (_close_phase_locked). `_skips` is what the walk under way
    # passed over, handed to the next stretch that opens (_note_skip).
    stretches: list = field(default_factory=list)
    _leg: Optional[PlayStretch] = field(default=None, repr=False)
    _skips: list = field(default_factory=list, repr=False)
    # Things that went less than right on this play and did not end it, each said once, as
    # sentences: Watching now and the play's line in Recent plays show them (_note_once).
    notes: list = field(default_factory=list)
    # Set by preempt_for_account() in the acquire-to-Popen window; the launch re-reads it
    # after Popen and never runs on a seat a recording already took.
    preempted: bool = False
    preempted_by: Optional[int] = None
    # What a recording took from it while it was between channels, until it is known what became
    # of the play (_SeatCut, _tell_cut).
    _cut: Optional['_SeatCut'] = field(default=None, repr=False)
    login_id: Optional[int] = None
    # The subscription carrying the stream now: the seat's login's home account, which differs
    # from `account_id` when the channel's account streams through another account's login
    # (account_links.Carrier). None until a launch has rendered its URL. stop_account() and a
    # login's own account list are asked of both (DESIGN-provider-lineups.md 6.2).
    carrier_account_id: Optional[int] = None
    # The login whose own host list the launch was rendered from (None: the account's), which
    # a resolution failure rolls (DESIGN-account-providers.md §14.6).
    host_login_id: Optional[int] = None
    # The game a sports channel's play is, which a failover is held to; None for anything else.
    event_id: Optional[int] = None
    # Whether another channel can take over when the one playing dies: a group, a sports channel.
    fails_over: bool = False
    # A plain channel's play that fails over between the rows of its one provider stream
    # (_channel_play): it words its moves and its end for copies, never for a group.
    copies: bool = False
    app: Optional[object] = field(default=None, repr=False)
    # A sports channel's waiting screen (dev/changelog/1534). The row it is drawn for, the clip
    # playing and its cache key, whether that clip is the quick still, what it shows
    # (sports_screen.STATE_*, and HELD_* when a game that is on cannot start), the game it waits
    # for, and when the play went to the game.
    sports_row_id: Optional[int] = None
    reserve_seconds: float = 0.0
    screen_path: str = ''
    screen_key: str = ''
    screen_still: bool = False
    screen_state: str = ''
    screen_held: Optional[str] = None
    waiting_for: str = ''
    left_screen_at: Optional[datetime] = None
    # The clip_key() of the picture being made to take over from the one playing (_redraw_later()).
    redraw_key: str = ''
    # The Up next picture playing shows a result (sports_screen.Rotation.spoils).
    screen_spoils: bool = False
    screen_seconds: float = 0.0
    # An Up next channel's number (sports_up_next.UpNext.number) on a play of one: its clips'
    # owner. None for anything else.
    up_next_number: Optional[int] = None
    # A picture-in-picture channel's row id on a play of one, whichever of its two feed ids it
    # asked for; None for anything else. `card_state` is the pip_channels.PANE_* its card shows
    # while it is on one (STATE_CARD) and `card_text` what Watching now says of it.
    pip_row_id: Optional[int] = None
    card_state: str = ''
    card_text: str = ''
    # Counted against max_viewers while the play takes a slot to leave the screen for the game.
    slot_claimed: bool = False
    # Ask again now, not at the next SCREEN_RECHECK_SECONDS (recheck_waiting, Start broadcast).
    recheck_due: bool = False
    # A browser preview's play (app/preview.py): a real play, counted and seated as any is, that
    # resolves with resolve_play(preview=True), relays in every mode because it cannot tune in
    # again, and raises no alert when refused - the preview names the refusal itself.
    preview: bool = False
    # Which player the play is on, only ever compared with another play's, to tell the play a
    # player is changing channel from (_take_over). A paired TV's is its own (tv_player()),
    # wherever it is. An IPTV player's is its address when that names one player - the request's
    # reverse proxy was believed (app/proxy_trust.py), so the address is the player's and not a
    # proxy's - else ''.
    player: str = ''
    # The feed id of the play this one ended when it took over from its player's last one
    # (_take_over), None if it never did.
    replaced_feed_id: Optional[int] = None
    # The IPTV output login the play came in on (FeedLogin.feed_login_id): None for a browser
    # preview, and for a waiting screen, card or Up next picture until _begin() puts it on.
    # Never read as the player's address - two users behind one address are two logins - and never the seat holder id
    # some functions call `viewer_id` (dev/changelog/1760).
    feed_login_id: Optional[int] = None
    # That login's username as it was, for Watching now and Recent plays; '' with no login.
    feed_login: str = ''
    # That login's FeedLogin.provider_direct as it was: a play on a login that may be sent
    # straight to the provider is not relayed in every mode (always_relayed).
    provider_direct: bool = False
    # Tuned in on the public port (app/public_listener.py), which is always relayed. Never read
    # as which login it is or where the player is.
    public: bool = False
    # Its login's own accounts (FeedLogin.accounts), which every walk this play asks again takes
    # in place of the output's list (play_accounts); None is the output's list, read afresh at
    # each ask. Set when the play is built, and moved only by set_login_accounts().
    login_accounts: Optional['LoginAccounts'] = None
    # The paired TV the play is on (app/player_api.py, dev/changelog/2292): its player_devices
    # row id, its name as it was, and the id the TV's app made up for this play, which every
    # request the TV makes about the play names. None and '' for any other play. Never read as
    # the login (two TVs may share one).
    device_id: Optional[int] = None
    device_name: str = ''
    play_id: str = ''
    # What the TV said it is drawing, newest last: (monotonic it arrived, the reading as the TV
    # sent it, checked by player_api.clean_reading()). Shown, and nothing acts on one; each is
    # also kept on its stretch to be measured (note_player_reading()).
    player_readings: deque = field(default_factory=lambda: deque(maxlen=PLAYER_READINGS_KEPT), repr=False)
    # "Are you still watching?" (watch_over(), dev/changelog/2323). `asks` is whether the TV's app
    # said it can put the question: one that cannot is never asked, and never stopped for not
    # answering. `ask_after` is its login's wait in seconds, 0 for never. `chose_mono` is when the
    # viewer last picked something (the channel, a move, the answer), which nothing ChannelBin
    # does by itself moves. `asked_mono` is when the question went up, None while it is not.
    # `ask_expired` is that the time to answer ran out: an answer after it is too late.
    asks: bool = False
    ask_after: float = 0.0
    chose_mono: float = 0.0
    asked_mono: Optional[float] = None
    ask_expired: bool = False
    # (recording id, its title) when the play ended for a recording its own login made from a TV:
    # stamped as it ends (REASON_OWN_RECORDING, or REASON_PREEMPTED while that recording was
    # taking its seat), so the TV can offer the recording in its place.
    own_recording: Optional[tuple] = None
    last_recheck_mono: float = 0.0
    _reserve_short_logged: bool = False
    _finishing: bool = False
    _teardown_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _failing_over: bool = False
    # Between channels after a recording took its seat (preempt_for_account): no ffmpeg and no
    # seat anywhere until the move names its new account. Never a second meaning of _failing_over,
    # whose play still holds its seat.
    _moving: bool = False
    # Leaving a picture for its card because its picture-in-picture channel was cleared
    # (_to_card_now): no ffmpeg until the card's clip starts. Never a second meaning of
    # _failing_over, whose play is on its way to another channel.
    _carding: bool = False
    # One of a picture-in-picture row's two pictures (app/pip_engine.py): a session kept in
    # _internal and listed nowhere, never counted, whose `ring` is the picture's buffer and
    # whose `picture` is the pip_engine.Picture it plays for. Its seat, launch, stall
    # detection, failover and move for a recording are a plain play's.
    internal: bool = False
    picture: Optional[object] = field(default=None, repr=False)
    # A play of a picture-in-picture channel on its two pictures combined: the
    # pip_engine.Combined beside it. Its own ffmpeg is the combiner; it holds no seat and has
    # no channel or account of its own, its pictures hold those.
    combined: Optional[object] = field(default=None, repr=False)
    # Why a play of a set-up picture-in-picture channel plays its big picture alone, a
    # sentence; '' while it does not.
    combine_off: str = ''
    # Held by whatever swaps what the play is playing: one swap at a time.
    _swap_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # The shared connection a play of a provider's channel is on (another RelaySession,
    # `internal`, whose `ring` is a _FanRing and which holds the ffmpeg and the seat); None on
    # ChannelBin's own picture, between channels, and for the connection itself. `_joining` is
    # the connection a play has asked to join and is not on yet: it is kept open for the play
    # until the play is on it or gives the place up (_let_go). `_shifts` is the seconds added
    # to its timestamps on the way out, by the number of its ring's source, for the sources it
    # joined in the middle of its response (dev/docs/DESIGN-shared-connection.md 3, 5).
    conn: Optional['RelaySession'] = field(default=None, repr=False)
    _joining: Optional['RelaySession'] = field(default=None, repr=False)
    _shifts: dict = field(default_factory=dict, repr=False)
    # Pause and rewind (dev/docs/DESIGN-own-player.md 16), on a play. `rewind_app`: its TV's
    # app can do it. `rewind_on`: it may right now (the switch for everyone and its login's
    # own), with the sentence when it may not, the length kept and the folder, as they stood
    # when last looked at (offer_rewind(), rewind_refresh()). `_behind` is its place in what
    # its connection keeps (a rewind.Follower) while it is behind live, None at live.
    # `paused`: its TV said it paused, so reading nothing is not an idle player. `rewind_note`
    # is a sentence for the TV when ChannelBin put it back at live, and `rewind_turns` counts
    # those. All guarded by _lock; `_behind` and `paused` are set under its connection's ring
    # lock as well.
    rewind_app: bool = False
    rewind_on: bool = False
    rewind_why: str = ''
    rewind_keep: float = 0.0
    rewind_root: str = ''
    _behind: Optional[object] = field(default=None, repr=False)
    paused: bool = False
    rewind_note: str = ''
    # More of the same sentence, for a login that is told whole reasons: it can name the folder.
    rewind_detail: str = ''
    rewind_turns: int = 0
    # Commercials (commercials_view()), on a play: what its TV's app asked to be told
    # (COMMERCIALS_TOLD, COMMERCIALS_EVERYTHING; '' for nothing), and where in its own timestamps
    # what it is being sent now begins, 0 for the start of its first response.
    commercials: str = ''
    _joined_at: float = field(default=0.0, repr=False)
    # On a shared connection: the ids of the plays asking to join it (guarded by _lock).
    _pending: set = field(default_factory=set, repr=False)
    # On a shared connection: the plays whose time on it is running, {play id: (play, since)},
    # who came first leading, and up to when its time has been counted on the account
    # (_count_time_locked). Guarded by _lock.
    _aboard: dict = field(default_factory=dict, repr=False)
    # The plays taken off it as it ended, for what is only read once its ffmpeg has stopped
    # (_note_reconnects).
    _last_on: list = field(default_factory=list, repr=False)
    # An ended play's line of Recent plays, for what is learned while it waits to be written.
    _line: Optional[dict] = field(default=None, repr=False)
    _counted_to: float = field(default=0.0, repr=False)
    # On a shared connection: a play that is no browser preview has been on it. A preview
    # feeds no score, so a connection only previews watched earns no clean-play credit.
    _watched: bool = False
    # A shared connection nobody is on or coming to, claimed for its end: nothing joins it.
    _closing: bool = False
    # Everyone on it is being moved off by one request (_park_along), whose next channel counts
    # on this connection's seat: nobody new joins it while the last one leaves.
    _emptying: bool = False
    # On a shared connection: set once its ffmpeg has started or its start has failed. A play
    # that asked to join while it was starting waits for this before it goes on.
    _started: threading.Event = field(default_factory=threading.Event, repr=False)
    # Between channels, the play took a seat under its own id or was handed its connection's:
    # one a recording strips is a seat the play lost (preempt_for_account), where a play that
    # was sharing a connection and has asked for nothing yet never had one.
    _handed_seat: bool = False
    # A first play waiting for a seat it has not had yet (_take_seat).
    _seatless: bool = False
    # On a shared connection that reads a recording's file in place of an ffmpeg of its own
    # (_Ride, dev/docs/DESIGN-shared-connection.md 8): it holds no seat and runs no live
    # checks, since the recorder already judges that stream. None on every other session, and
    # on the connection again once it has an ffmpeg of its own (_ride_over).
    ride: Optional['_Ride'] = field(default=None, repr=False)
    # On a shared connection whose ffmpeg was stopped so its plays can carry on from a
    # recording's file (_HandOver, section 9): until the file is being read, or the hand-over
    # is given up, nothing feeds it and nothing else may end, move or cut it for a seat.
    _handing: Optional['_HandOver'] = field(default=None, repr=False)
    # On a play: the (recording id, segment number) whose file could not be read for it, so
    # a walk that keeps asking for the channel does not keep opening the same file.
    _no_ride: Optional[tuple] = field(default=None, repr=False)
    _rechecking: bool = False
    # When a play that left a picture for its card went onto it (monotonic), 0.0 otherwise: a
    # play that started on its card or a waiting screen counts from `started_mono`.
    _screen_since: float = 0.0

    @property
    def live(self) -> bool:
        return self.state != STATE_STOPPED

    @property
    def fan(self) -> Optional['_FanRing']:
        """A shared connection's ring; None for a play and for a picture-in-picture picture."""
        return self.ring if isinstance(self.ring, _FanRing) else None

    @property
    def on_channel(self) -> bool:
        """Something is feeding the play: an ffmpeg of its own or a shared connection. False
        inside its launch window and between channels."""
        return self.proc is not None or self.conn is not None

    @property
    def waiting(self) -> bool:
        return self.state == STATE_WAITING

    @property
    def showing(self) -> bool:
        return self.state == STATE_SHOWING

    @property
    def on_card(self) -> bool:
        return self.state == STATE_CARD

    @property
    def always_relayed(self) -> bool:
        """On the public port, on a login not sent straight to the provider, or on a paired TV
        (whose app could not follow a redirect and be told about its play): relayed in every
        mode, so never handled as a redirected play (relays_for, dev/changelog/1760, 1761,
        1781, 2292)."""
        return (self.public or self.device_id is not None
                or (self.feed_login_id is not None and not self.provider_direct))

    @property
    def own_picture(self) -> bool:
        """Playing ChannelBin's own clip, a waiting screen, an Up next channel or a
        picture-in-picture channel's card: no provider bytes, so a play ChannelBin streams in
        every mode."""
        return self.state in OWN_PICTURE_STATES

    @property
    def own_picture_name(self) -> str:
        """What ChannelBin's own clip is called on this play: a sports channel's waiting screen,
        an Up next picture or a picture-in-picture card. Read from what kind of play it is,
        which never changes, and not from its state, which another thread may move between a
        caller's check and its read. '' for a play that has no clip of ChannelBin's own."""
        if self.up_next_number is not None:
            return PICTURE_NAME
        if self.pip_row_id is not None:
            return CARD_NAME
        if self.sports_row_id is not None:
            return SCREEN_NAME
        return ''

    @property
    def counted(self) -> bool:
        """Whether the play counts against max_viewers: every live one but a play of ChannelBin's
        own picture, unless it is taking a slot to leave a waiting screen for its game."""
        return self.live and not self.internal and (not self.own_picture or self.slot_claimed)

    def reason_text(self) -> str:
        if not self.reason:
            return ''
        if self.event_id is not None and self.reason in SPORTS_REASON_TEXT:
            return SPORTS_REASON_TEXT[self.reason]
        if self.copies and self.reason in COPY_REASON_TEXT:
            return COPY_REASON_TEXT[self.reason]
        return REASON_TEXT.get(self.reason, '')

    def to_dict(self) -> dict:
        now = time.monotonic()
        return {
            'session_id': self.id, 'feed_id': self.feed_id, 'label': self.label,
            'client': self.client, 'feed_login': self.feed_login,
            'device_id': self.device_id, 'device_name': self.device_name, 'play_id': self.play_id,
            'group_id': self.group_id, 'channel_id': self.channel_id,
            'event_id': self.event_id,
            'channel_name': self.channel_name, 'account_id': self.account_id,
            'state': self.state, 'reason': self.reason, 'reason_text': self.reason_text(),
            'detail': self.detail, 'bytes_sent': self.bytes_sent,
            'elapsed_seconds': round(self.elapsed_seconds(now), 1),
            'started_at': self.started_at, 'ended_at': self.ended_at,
            'failovers': list(self.failovers),
            'waiting': self.waiting, 'waiting_for': self.waiting_for, 'showing': self.showing,
            'on_card': self.on_card, 'card_state': self.card_state, 'card_text': self.card_text,
            'screen_state': self.screen_state, 'screen_held': self.screen_held,
            'left_screen_at': self.left_screen_at,
            'screen_seconds': round(self._screen_seconds(now), 1),
            'move_offered': move_offer(self) == MOVE_OFFERED,
            'move_why': move_why(self),
        }

    def elapsed_seconds(self, now: float) -> float:
        """How long the play has run: to `now` while it is live, to its end once it has
        ended, so an ended play's length is not the time since it started."""
        if not self.started_mono:
            return 0.0
        return max(0.0, (self.ended_mono or now) - self.started_mono)

    def _screen_seconds(self, now: float) -> float:
        """How long the play has been on the waiting screen, or on its card over every time it
        went onto it, up to `now`."""
        if self.state == STATE_CARD and self._screen_since:
            return self.screen_seconds + max(0.0, now - self._screen_since)
        if self.state == STATE_WAITING and self._screen_since:
            # Back on it after its game's channels all failed (_put_on_screen).
            return self.screen_seconds + max(0.0, now - self._screen_since)
        if self.state == STATE_WAITING and self.started_mono:
            return max(0.0, now - self.started_mono)
        return self.screen_seconds


# What Watching now and a TV offer a play for "Problem with this channel?" (move_by_hand, dev/changelog/1675).
MOVE_OFFERED = 'offered'          # a group or a sports channel playing a channel: there is somewhere to go
MOVE_NOWHERE = 'nowhere'          # a single channel: nothing else plays it, and the menu says so
MOVE_NO_CHANNEL = 'no_channel'    # ChannelBin's own picture, or ended: no channel to move off
MOVE_TWO_PICTURES = 'two_pictures'    # two pictures combined: moving one by hand is not offered
MOVE_NOWHERE_TEXT = 'This is a single channel, so there is no other one to switch to'
MOVE_TWO_PICTURES_TEXT = 'It plays two pictures, and each moves to another channel by itself when it drops'


def move_offer(session: 'RelaySession') -> str:
    """One of the MOVE_* answers for `session` as it stands. Whether a move can start this
    instant (another swap in flight) is move_by_hand()'s to say."""
    # Read once: another thread ends the play or puts it on a picture of ChannelBin's own
    # between two looks, and the second look must not find a state the first ruled out.
    state = session.state
    if state == STATE_STOPPED or state in OWN_PICTURE_STATES:
        return MOVE_NO_CHANNEL
    if session.combined is not None:
        # Its own ffmpeg is the combiner, not a channel's: a move would take that
        # (dev/docs/DESIGN-pip-channels.md 15).
        return MOVE_TWO_PICTURES
    if state not in (STATE_STARTING, STATE_STREAMING):
        raise ValueError(f'Unknown play state "{state}"')
    return MOVE_OFFERED if session.fails_over else MOVE_NOWHERE


def move_why(session: 'RelaySession') -> str:
    """Why a play on a channel is offered no move, said where the offer would be; '' when it is
    offered one, or is on no channel to move off."""
    offer = move_offer(session)
    if offer == MOVE_NOWHERE:
        return MOVE_NOWHERE_TEXT
    if offer == MOVE_TWO_PICTURES:
        return MOVE_TWO_PICTURES_TEXT
    if offer in (MOVE_OFFERED, MOVE_NO_CHANNEL):
        return ''
    raise ValueError(f'Unknown move offer "{offer}"')


_lock = threading.Lock()
_sessions: dict = {}          # session id -> RelaySession, live ones and the last few ended
#: The picture-in-picture pictures' sessions (RelaySession.internal), live ones only: seated,
#: reaped, preempted and stopped as plays are, listed and counted nowhere.
_internal: dict = {}
#: Provider channel row id -> the shared connection receiving it (also in `_internal`), live
#: ones only. A channel is received once however many plays want it
#: (dev/docs/DESIGN-shared-connection.md 3, 4). Guarded by _lock.
_connections: dict = {}
_redirects: list = []         # the last _KEEP_ENDED redirect-mode plays, oldest first
_refused: dict = {}           # (feed id, message, login) -> the last _KEEP_ENDED refused plays
#: Login id -> its tune-ins between their stream-limit check and their play's registration
#: (_LoginRoom), counted with its live plays so two at once cannot both pass the check.
_login_starting: dict = {}
#: Login id -> how many times stop_login() has run for it (FeedLogin.generation).
_login_changes: dict = {}
#: login id -> when its player was last sent its channel list (note_list_fetch()).
_list_fetched: dict = {}
#: Login id -> how many times set_login_lineup() has run for it (FeedLogin.lineup_generation),
#: and the (lineup, excluded) it last set, which a play let in on an older one is checked against.
_lineup_changes: dict = {}
_lineup_now: dict = {}
#: Login id -> how many times set_login_accounts() has run for it (FeedLogin.accounts_generation),
#: and the accounts it last set (None for the output's list), which a play let in on older ones
#: takes when it registers.
_accounts_changes: dict = {}
_accounts_now: dict = {}
_play_queue: list = []        # lines of Recent plays waiting for the writer thread
#: (app, line) of each play ended REASON_SHUTDOWN, until spool_shutdown_plays() files them.
_shutdown_lines: list = []
_writer_app = None            # the app the play log's writer was last started with
_log_writer: Optional[threading.Thread] = None
_log_kick = threading.Event()   # ends the writer's wait early (discard_play_log)
_last_prune_mono: Optional[float] = None


def live_sessions() -> list:
    with _lock:
        return [s for s in _sessions.values() if s.live]


def recent_ended() -> list:
    with _lock:
        ended = [s for s in _sessions.values() if not s.live]
    return sorted(ended, key=lambda s: s.ended_at or s.started_at, reverse=True)


def recent_redirects() -> list:
    with _lock:
        return list(reversed(_redirects))


def recent_refused() -> list:
    """The refused plays, newest first: what was asked for, why it was refused, when it last
    was and how many times. An IPTV player retries a refused play every half minute, so a
    standing reason is one row that counts, not a row per try."""
    with _lock:
        return sorted(_refused.values(), key=lambda r: r['at'], reverse=True)


def _note_refused(feed_id: int, label: str, client: str, message: str) -> None:
    login = _tuning_log_name()
    with _lock:
        row = _refused.get((feed_id, message, login))
        if row is None:
            row = _refused[(feed_id, message, login)] = {
                'feed_id': feed_id, 'label': label, 'message': message, 'count': 0,
                'feed_login': login or '', 'first_at': datetime.utcnow()}
        row.update(at=datetime.utcnow(), client=client, count=row['count'] + 1)
        for key in sorted(_refused, key=lambda k: _refused[k]['at'])[:-_KEEP_ENDED]:
            del _refused[key]
    _queue_play(None, {'kind': FEED_PLAY_REFUSED, 'at': datetime.utcnow(), 'feed_id': feed_id,
                       'label': label, 'client': client, 'message': message, 'feed_login': login})


def _refuse_nothing_on(play: Play, client: str):
    """Refuse a play that has nothing to start and is not a fault - a sports channel between
    games, a row a person took off the output: named in the refused plays and the log, and
    no alert."""
    message = f'Nothing to play for {said_name(play.label)}: {play.why_none}.'
    _note_refused(play.feed_id, play.label, client, message)
    log.info('Viewer from %s%s refused: %s', client, _on_login(_tuning_log_name()), message)
    raise FeedRefused(message, 409)


def get_session(session_id: str) -> Optional[RelaySession]:
    with _lock:
        return _sessions.get(session_id)


def device_plays(device_id: int, play_id: Optional[str] = None) -> list:
    """The plays a paired TV started that are still known here, live ones and the last few
    ended, oldest first; only the one its app calls `play_id` when given. From memory, under
    the lock: the TV's event stream asks twice a second (app/player_api.py)."""
    with _lock:
        found = [s for s in _sessions.values() if s.device_id == device_id
                 and (play_id is None or s.play_id == play_id)]
    return sorted(found, key=lambda s: s.started_mono)


# ── Pause and rewind of live TV (dev/docs/DESIGN-own-player.md 16, dev/changelog/2453) ──────

REWIND_OFF = 'Pause and rewind of live TV is switched off.'
REWIND_LOGIN_OFF = 'This login cannot pause or rewind live TV.'
REWIND_NOT_HERE = 'There is no channel playing to pause.'
REWIND_NOTHING_KEPT = 'Nothing is kept to go back to yet.'
REWIND_PAST = 'Back to live: the pause ran past what is kept.'
REWIND_SWITCHED = 'Back to live: the channel was switched.'
REWIND_CHANGED = 'Back to live: its settings were changed.'
REWIND_STOPPED = 'Pause and rewind stopped: ChannelBin could not keep the channel.'
REWIND_MINUTES_DEFAULT = 5
_rewind_swept = False


def rewind_settings(fcfg: dict) -> tuple:
    """(on for everyone, seconds kept, the folder) from the IPTV output's settings."""
    try:
        minutes = float(fcfg.get('rewind_minutes') or 0)
    except (TypeError, ValueError):
        minutes = 0.0
    if minutes <= 0:
        minutes = REWIND_MINUTES_DEFAULT
    return bool(fcfg.get('rewind')), minutes * 60.0, str(fcfg.get('rewind_dir') or '')


def sweep_rewind(cfg=None) -> None:
    """Remove what a ChannelBin that crashed left in the folder, once, at the start. Whether or
    not the feature is on now: it may have been on when ChannelBin went down."""
    global _rewind_swept
    _on, _keep, root = rewind_settings(feed_config(cfg))
    if _rewind_swept:
        return
    _rewind_swept = True
    removed = rewind.sweep(root)
    if removed:
        log.info('Pause and rewind: removed %s left in %s by a ChannelBin that is gone',
                 counted(removed, 'folder'), rewind.root_folder(root))


def _rewind_fan_locked(session: RelaySession) -> Optional['_FanRing']:
    conn = session.conn
    return conn.fan if conn is not None and conn.live and not conn._finishing else None


def _set_rewind_locked(session: RelaySession, fcfg: dict, allowed: bool) -> None:
    on, keep, root = rewind_settings(fcfg)
    session.rewind_on = on and allowed
    session.rewind_why = '' if session.rewind_on else REWIND_LOGIN_OFF if on else REWIND_OFF
    session.rewind_keep, session.rewind_root = keep, root


def offer_rewind(session: RelaySession, cfg, allowed: bool) -> None:
    """The play's TV can pause and rewind live TV (`rewind=1` on its stream request), and
    `allowed` is its login's own switch. From here its connection keeps the stream for it."""
    with _lock:
        session.rewind_app = True
        _set_rewind_locked(session, feed_config(cfg), allowed)
        fan = _rewind_fan_locked(session)
        if fan is not None and session.rewind_on:
            with fan._cv:
                if any(v is session for v, _s in fan._viewers):
                    fan._keep_for_locked(session)


def _rewind_refusal_locked(session: RelaySession) -> tuple:
    """(the connection's ring, '') when the play can pause or skip now, else (None, why)."""
    if not session.live or session._finishing:
        return None, 'That play has already ended.'
    if not session.rewind_on:
        return None, session.rewind_why or REWIND_OFF
    fan = _rewind_fan_locked(session)
    if fan is None:
        return None, REWIND_NOT_HERE
    return fan, ''


def _rewind_stopped_text(stretch, whole: bool) -> str:
    """Why a stretch that failed did, for a TV. What failed names the folder and its room, so
    it is for a login that is told whole reasons (the player API's `whole`)."""
    return f'{REWIND_STOPPED} {stretch.failed}' if whole else REWIND_STOPPED


def _picture_at_locked(session: RelaySession, fan: '_FanRing', position: Optional[float]) -> Optional[float]:
    """The connection's timestamp of the picture on the play's TV, which says it is `position`
    seconds into the response it is reading. None when that cannot be told: the app did not
    say, or the response has been handed nothing with a timestamp yet.

    This is what "behind live" is measured from, never the time anything arrived: a provider
    opens with up to half a minute of the channel at once and a player loads most of a minute
    ahead, so the picture is that much older than the newest bytes for as long as it plays."""
    started, shift = session.ring.response_at, fan.shift_of(session)
    if position is None or started is None or shift is None:
        return None
    return started + position - shift


def _behind_locked(fan: '_FanRing', at: Optional[float]) -> float:
    newest = fan.newest_at()
    return max(0.0, newest - at) if newest is not None and at is not None else 0.0


def rewind_pause(session: RelaySession, whole: bool = False, position: Optional[float] = None,
                 pressed: bool = True) -> tuple:
    """The play's TV paused, `position` seconds into the response it is reading. ('', how far
    behind live its picture is) when ChannelBin holds its place from here; else (why not, in a
    sentence, 0.0). A press of the remote, so "Are you still watching?" waits again; `pressed` is
    False when the TV paused by itself, to let the commercials be found before it shows them."""
    with _lock:
        fan, why = _rewind_refusal_locked(session)
        if fan is None:
            return why, 0.0
        if not fan.go_behind(session):
            stretch = fan.stretch
            return (_rewind_stopped_text(stretch, whole) if stretch is not None and stretch.failed
                    else REWIND_NOT_HERE), 0.0
        session.paused = True
        session.rewind_note = session.rewind_detail = ''
        at = _picture_at_locked(session, fan, position)
        behind = _behind_locked(fan, at)
        if not pressed and fan.check is not None:
            fan.check.note_press(session.device_id, PRESS_PAUSED, at)
    if pressed:
        still_watching(session)
    return '', round(behind, 1)


def rewind_play(session: RelaySession, pressed: bool = True) -> bool:
    """The play's TV plays again after a pause. False once the play has ended. `pressed` is
    False when it played on by itself at the end of what is kept: nobody is known to be
    there, so "Are you still watching?" does not wait again."""
    with _lock:
        if not session.live or session._finishing:
            return False
        session.paused = False
        session.ring.touch()
    if pressed:
        still_watching(session)
    return True


def rewind_seek(session: RelaySession, behind: Optional[float], whole: bool = False,
                position: Optional[float] = None, by: Optional[float] = None) -> dict:
    """Start the play again somewhere else in what is kept: `by` seconds from the picture on
    its TV, which is `position` seconds into the response it is reading (back is negative), or
    `behind` seconds behind live, or at live with neither. {'reopen': whether its TV opens the
    play's stream again, 'behind': how far behind live it landed} or {'error': a sentence}."""
    with _lock:
        fan, why = _rewind_refusal_locked(session)
        if fan is None:
            return {'error': why}
        newest = fan.newest_at()
        target = None
        if newest is None and (by is not None or behind is not None):
            return {'error': REWIND_NOTHING_KEPT}
        if by is not None:
            # With no place to count from, from live: the picture is at most a player's load behind it.
            picture = _picture_at_locked(session, fan, position)
            target = (picture if picture is not None else newest) + by
        elif behind is not None and newest is not None:
            target = newest - behind
        if target is None or newest is None or newest - target < rewind.LIVE_WITHIN_SECONDS:
            reopen = (session._behind is not None or by is not None) and fan.to_live(session, reopen=True)
            landed = 0.0
        else:
            with fan._cv:
                fan._keep_for_locked(session)
            stretch = fan.stretch
            if stretch is not None and stretch.failed:
                return {'error': _rewind_stopped_text(stretch, whole)}
            landed_at = fan.seek(session, target)
            if landed_at is None:
                return {'error': REWIND_NOTHING_KEPT}
            landed = _behind_locked(fan, landed_at)
            reopen = True
        session.paused = False
        session.rewind_note = session.rewind_detail = ''
        session.ring.touch()
    still_watching(session)
    return {'reopen': reopen, 'behind': round(landed, 1)}


def rewind_view(session: RelaySession, now: Optional[float] = None, whole: bool = False) -> Optional[dict]:
    """What a TV is told about pausing its play; None for a play whose app cannot. `whole` is
    the player API's: only then does a sentence name what failed in the folder."""
    if not session.rewind_app:
        return None
    with _lock:
        on, why = session.rewind_on and session.live, session.rewind_why
        fan = _rewind_fan_locked(session)
        stretch = fan.stretch if fan is not None else None
        if on and fan is None:
            on, why = False, REWIND_NOT_HERE
        elif on and stretch is not None and stretch.failed:
            on, why = False, _rewind_stopped_text(stretch, whole)
        follower = session._behind
        note = session.rewind_note
        if whole and note and session.rewind_detail:
            note = f'{note} {session.rewind_detail}'
        return {'on': on, 'why': why, 'kept': int(session.rewind_keep),
                'back': int(stretch.back_seconds()) if on and stretch is not None else 0,
                'live': follower is None,
                # Where ChannelBin is sending from, which is ahead of the picture by what the
                # player has loaded.
                'behind': round(_behind_locked(fan, follower.at()), 1) if follower is not None else 0.0,
                'paused': session.paused, 'note': note, 'turn': session.rewind_turns}


def _rewind_lost(viewer: RelaySession, follower) -> None:
    """`viewer`'s place in what is kept is gone: the pause outlasted it, the channel was
    switched, or the folder failed. It plays on from live in the response it has, and is told
    why. Called by the follower's own thread with nothing held."""
    with _lock:
        fan = _rewind_fan_locked(viewer)
        if viewer._behind is not follower or fan is None or not viewer.live or viewer._finishing:
            return
        stretch = fan.stretch
        detail = ''
        if stretch is not None and stretch.failed:
            note, detail = REWIND_STOPPED, stretch.failed
        elif stretch is None or follower.source_no != stretch.source_no:
            note = REWIND_SWITCHED
        else:
            note = REWIND_PAST
        if fan.to_live(viewer, reopen=False):
            viewer.rewind_note, viewer.rewind_detail = note, detail
            viewer.rewind_turns += 1


def rewind_refresh(cfg=None) -> None:
    """The switch, the length, the folder or a login's own switch may have changed: every
    play is handed what holds now. What was kept under other settings is let go, and a play
    that was behind is at live again. Needs an app context (it reads the logins)."""
    from .database import OutputFeedLogin
    fcfg = feed_config(cfg)
    on, keep, root = rewind_settings(fcfg)
    with _lock:
        login_ids = {s.feed_login_id for s in _sessions.values() if s.live and s.rewind_app}
    allowed = {}
    if login_ids:
        allowed = {row.id: bool(row.can_rewind)
                   for row in OutputFeedLogin.query.filter(OutputFeedLogin.id.in_(login_ids))}
    with _lock:
        plays = [s for s in _sessions.values() if s.live and s.rewind_app]
        for session in plays:
            _set_rewind_locked(session, fcfg, allowed.get(session.feed_login_id, False))
        for conn in list(_connections.values()):
            fan = conn.fan
            if fan is None:
                continue
            with fan._cv:
                stretch = fan.stretch
                stale = stretch is not None and (
                    not on or stretch.failed or stretch.keep != keep
                    or stretch.root != rewind.root_folder(root))
                turned = fan.drop_stretch() if stale else []
                for viewer in fan.viewers():
                    if viewer._behind is not None and not viewer.rewind_on:
                        fan.to_live(viewer, reopen=False)
                        turned.append(viewer)
                    fan._keep_for_locked(viewer)
                fan._end_unused_stretch_locked()
            for viewer in turned:
                viewer.rewind_note, viewer.rewind_detail = REWIND_CHANGED, ''
                viewer.rewind_turns += 1


# ── Finding commercials on what a ChannelBin TV watches (app/commercials/live.py) ───────────

class WatchedSource(NamedTuple):
    """One shared connection a ChannelBin TV is on, as commercials_live asks about it."""
    fan: '_FanRing'
    source: int                     # which of the connection's sources is playing (Ring.source)
    channel_id: int
    channel_name: str
    account_id: int
    event_id: Optional[int]         # the game a sports channel's play is on
    recording_id: Optional[int]     # the recording whose file it reads, None for a provider's stream
    check: Optional['commercials_live.LiveCheck']
    everything: bool = False        # a TV on it is set to mute every kind of show


def tv_sources() -> list:
    """A WatchedSource for each shared connection a ChannelBin TV is on and that has sent something.
    A picture-in-picture channel's pictures are never among them: no play is on theirs."""
    out = []
    with _lock:
        for conn in _connections.values():
            fan = conn.fan
            if fan is None or not conn.live or conn._finishing:
                continue
            with fan._cv:
                tvs = [v for v, _shift in fan._viewers if v.device_id is not None]
                if tvs and fan.total_in:
                    out.append(WatchedSource(
                        fan, fan.source, conn.channel_id, conn.channel_name, conn.account_id,
                        next((v.event_id for v in tvs if v.event_id is not None), None),
                        conn.ride.recording_id if conn.ride is not None else None, fan.check,
                        any(v.commercials == COMMERCIALS_EVERYTHING for v in tvs)))
    return out


#: What a TV may ask of its play (RelaySession.commercials): what is found on a channel that is
#: checked anyway, or this one checked whatever is on.
COMMERCIALS_TOLD, COMMERCIALS_EVERYTHING = 'told', 'everything'
#: What a TV or a person at it did about what was found (LiveCheck.note_press()).
PRESS_SOUND_ON, PRESS_SOUND_OFF, PRESS_PAUSED = 'sound_on', 'sound_off', 'paused'


def commercials_view(session: RelaySession, told: Optional[tuple] = None) -> tuple:
    """(what the play's TV is told of the commercials on it, what it has been told once it has that).
    (None, `told`) for a play whose app did not ask, and between two responses.

    Times are seconds into the response the TV is reading, as its player counts them:
    _picture_at_locked() the other way. A new response is a new `response` and starts from nothing.
    Within one, a source that took over midway is placed by its own shift, so nothing is said of
    what was sent before that (`_joined_at`), which the TV holds a minute of and was told already.

    `told` is the second value of the call before: with it, `spans` are only what came or grew
    since, from `from` on, and the app puts them in place of what it holds from there."""
    if not session.commercials:
        return None, told
    with _lock:
        ring = session.ring
        with ring._cv:
            started, reader, holding = ring.response_at, ring.reader, ring.holding
        if holding or started is None or not session.live:
            return None, told
        view = {'response': reader, 'on': False, 'why': '', 'mute': commercials_live.may_mute(), 'sport': False,
                'answered': None, 'learning_until': None, 'from': None, 'spans': []}
        fan = _rewind_fan_locked(session)
        check, shift = None, None
        if fan is not None:
            with fan._cv:
                check, shift = fan.check, fan.shift_of(session)
        if check is None or check.over or shift is None:
            view['why'] = (commercials_live.NOT_ON if not commercials_live.switched_on()
                           else check.ended_why if check is not None and check.over else commercials_live.NOT_HERE)
            return view, (reader, None, None, 0)
        joined = session._joined_at
        same = told is not None and told[:3] == (reader, check.serial, joined)
        said = check.told(told[3] if same else 0)
        if said is None:  # looked at, and nothing of it has come yet
            view.update(on=True, sport=check.sport)
            return view, (reader, None, None, 0)
        begins = max(0.0, joined - started)

        def place(at: float) -> float:
            return round(max(begins, at + shift - started), 2)
        view.update(on=True, sport=check.sport, answered=place(said.answered), learning_until=place(said.learned))
        view['spans'] = [{'from': place(a), 'to': place(b), 'is': state, 'unsure': unsure}
                         for a, b, state, unsure in said.spans if place(b) > begins]
        view['from'] = view['spans'][0]['from'] if view['spans'] else view['answered']
        return view, (reader, check.serial, joined, said.seconds)


def note_ad_sound(session: RelaySession, on: bool, position: Optional[float]) -> bool:
    """A person at the play's TV turned the sound back on during what was called a commercial, or off
    again: kept beside the answers, as a word on whether they were right. Whether it was kept. A
    press of the remote, so "Are you still watching?" waits again."""
    with _lock:
        fan = _rewind_fan_locked(session)
        check = fan.check if fan is not None else None
        if check is not None and check.over:
            check = None  # its row is saved: a press added now would be kept nowhere
        if check is not None:
            check.note_press(session.device_id, PRESS_SOUND_ON if on else PRESS_SOUND_OFF,
                             _picture_at_locked(session, fan, position))
    still_watching(session)
    return check is not None


def _tend_commercials() -> None:
    """The reaper's turn: have the keeper look when a ChannelBin TV is watching and the switch is on."""
    if not commercials_live.switched_on():
        return
    with _lock:
        app = next((v.app for conn in _connections.values() if conn.fan is not None and conn.live
                    for v in conn.fan.viewers() if v.device_id is not None), None)
    if app is not None:
        commercials_live.ensure_keeper(app)


def stop_device(device_id: int, reason: str = REASON_STOPPED, detail: str = '') -> int:
    """End every live play of one paired TV: it was removed, or the player API was turned off."""
    return sum(1 for s in device_plays(device_id) if s.live and _finish(s, reason, detail))


def watch_over(session: RelaySession, minutes: int, idle: int = 0) -> None:
    """Start the "Are you still watching?" clock of a play whose TV can put the question. A
    tune-in from a TV is a press of its remote, so the clock starts with the play - except one
    the app made by itself after its picture failed, which carries on from `idle` seconds ago,
    when the viewer last did something (dev/changelog/2370)."""
    with _lock:
        session.asks, session.ask_after = True, minutes * 60.0
        session.chose_mono = time.monotonic() - idle


def still_watching(session: RelaySession) -> bool:
    """The viewer did something only a person does: they answered the question, or asked for a
    move. The wait starts again from now, and a question that is up comes down. False when it is
    too late: the play has ended, or its time to answer has run out."""
    with _lock:
        if not session.live or session._finishing or session.ask_expired:
            return False
        session.chose_mono = time.monotonic()
        session.asked_mono = None
        return True


def seconds_to_answer(session: RelaySession, now: Optional[float] = None) -> Optional[int]:
    """How long "Are you still watching?" has left on a live play, or None while it is not up."""
    asked = session.asked_mono
    if asked is None or not session.live:
        return None
    left = ASK_ANSWER_SECONDS - ((time.monotonic() if now is None else now) - asked)
    return max(0, round(left))


def set_login_ask_after(login_id: int, minutes: int) -> None:
    """Hand login `login_id`'s live plays the wait just committed for it. A question already up
    that the new wait would not have asked yet comes down."""
    now = time.monotonic()
    with _lock:
        for s in _login_plays_locked(login_id):
            s.ask_after = minutes * 60.0
            if not s.ask_after or now - s.chose_mono < s.ask_after:
                s.asked_mono = None


def _check_watching(session: RelaySession, now: float) -> bool:
    """Put "Are you still watching?" up when its time has come, and end the play when nobody
    answered. Whether it ended it. The deadline is claimed under the lock still_watching() takes,
    so an answer is either in time or told it was not."""
    with _lock:
        if not session.asks or not session.ask_after:
            return False
        if session.asked_mono is None:
            if now - session.chose_mono >= session.ask_after:
                session.asked_mono = now
                log.info('Viewer %s: asking "%s" whether anyone is still watching %s',
                         session.id, session.device_name, session.label)
            return False
        if now - session.asked_mono < ASK_ANSWER_SECONDS:
            return False
        session.ask_expired = True
    return _finish(session, REASON_NOT_WATCHING)


def note_player_reading(session: RelaySession, reading: dict) -> None:
    """Keep one reading a paired TV sent about its play: among the newest few the pages show
    (RelaySession.player_readings), and on the stretch it is on with the relay's own numbers of
    that moment, for the play's line to write (PlayerStretchReadings, dev/changelog/2468). One
    that arrives between channels belongs to no stretch and is only shown."""
    now = time.monotonic()
    with _lock:
        session.player_readings.append((now, reading))
        fan = _rewind_fan_locked(session)
        check = fan.check if fan is not None else None
        if check is not None:
            check.note_picture(session.device_id, _picture_at_locked(session, fan, reading.get('position_seconds')),
                               reading.get('buffered_seconds'), session.paused, now)
        leg = session._leg
        if leg is None:
            return
        leg.tv_device_id = session.device_id
        if session.device_name:
            leg.tv_facts['device'] = session.device_name
        for key in TV_READING_FACTS:
            if reading.get(key) is not None:
                leg.tv_facts[key] = reading[key]
        if len(leg.tv_rows) >= TV_READINGS_PER_STRETCH:
            leg.tv_facts['left_out'] = leg.tv_facts.get('left_out', 0) + 1
            return
        # The channel's ffmpeg and the looks at it are its shared connection's.
        source = session.conn if session.conn is not None else session
        look = next((x for x in reversed(source.readings) if x[1] == source.launched_mono), None)
        leg.tv_rows.append([
            round(max(0.0, now - leg.started_mono), 1) if leg.started_mono else None,
            *(reading.get(key) for key in _TV_READING_FROM_TV),
            int(session.paused), int(session._behind is not None),
            round(now - look[0], 1) if look else None,
            *(look[2:5] if look else (None, None, None)),
            session.bytes_sent, int(bool(source.no_picture))])


def seat_sessions(holder_ids) -> dict:
    """{'viewer' seat holder id: its play} for the ones still known, a picture-in-picture
    picture's own session included, which get_session() never lists: the account page names
    who holds each login's seats (dev/changelog/2020). From memory, under the lock."""
    with _lock:
        found = {i: _sessions.get(i) or _internal.get(i) for i in holder_ids}
    return {i: s for i, s in found.items() if s is not None}


def _prune_ended_locked():
    ended = [s for s in _sessions.values() if not s.live]
    if len(ended) > _KEEP_ENDED:
        ended.sort(key=lambda s: s.ended_at or s.started_at)
        for s in ended[:-_KEEP_ENDED]:
            _sessions.pop(s.id, None)


def _refuse(feed_id: int, label: str, message: str, status: int, source_tail: str,
            client: str = '', alert: bool = True):
    """Raise FeedRefused after an INFO alert, once per standing condition: the measured
    client reconnects every 27 s, so one open alert per feed id and cause, not one per try.
    The refusal is also kept in the refused plays. A browser preview passes `alert=False`: it
    shows the refusal to the person who asked, so an alert would say it a second time."""
    from .alerts import create_alert, has_open_alert
    _note_refused(feed_id, label, client, message)
    if not alert:
        raise FeedRefused(message, status)
    source = f'feed:{feed_id}:{source_tail}'
    alert_type = 'FEED_NO_MEMBER' if source_tail == 'no-member' else 'VIEWER_REFUSED'
    if not has_open_alert(alert_type, source):
        title = (f'IPTV output: nothing to play for {said_name(label)}' if alert_type == 'FEED_NO_MEMBER'
                 else f'IPTV output: an IPTV player was refused {said_name(label)}')
        create_alert(alert_type, title, body=message, source=source)
    raise FeedRefused(message, status)


def start_session(feed_id: int, client: str, cfg=None, preview: bool = False,
                  player: str = '', login: Optional[FeedLogin] = None,
                  public: bool = False, device: Optional[PlayDevice] = None) -> RelaySession:
    """Start relaying `feed_id` to one IPTV player. Raises FeedRefused with a user-facing message:
    404 for an id the feed does not serve, 503 at the viewer cap or the login's own stream
    limit, 409 when nothing is playable (a blocked account, the allowlist, the connection
    limit) and 500 when ffmpeg could not start. Requires an app context; the returned session
    is registered and reaped. `preview` is a browser preview's play (RelaySession.preview), in
    every mode. `player` is RelaySession.player for an IPTV player: the address when it names
    one, else ''. A paired TV is told by `device` and never by its address. `login` is the login the player came in on, None for a browser preview. `public`
    is RelaySession.public. `device` is the paired TV the play is for (PlayDevice), which is
    relayed in every mode.
    """
    if device is not None:
        # Two TVs in one house, or behind one proxy, are one address and may share a login.
        player = tv_player(device.id)
    return _begin(feed_id, cfg, lambda room: _start_session(feed_id, client, cfg, preview, player, login, room),
                  player=player, login=login, public=public, device=device)


def _begin(feed_id: int, cfg, build, *, player: str = '', login: Optional[FeedLogin] = None,
           public: bool = False, device: Optional[PlayDevice] = None) -> RelaySession:
    """The one way a tune-in's play comes to be on its login: `build(room)` makes and registers it,
    and here it takes its player, its login and its TV under the lock, or is ended by name when
    the login was turned off or changed while it was starting. `room` (None with no login) is the
    login's stream limit, which `build` claims once it knows the play may start.
    start_session()'s, and redirect_play()'s waiting screen."""
    room = _LoginRoom(login) if login is not None else None
    token = _tuning_login.set(login)
    public_token = _tuning_public.set(public)
    device_token = _tuning_device.set(device)
    try:
        session = build(room)
        gone = rechosen = outside = reused = False
        # The output's list as it is now, read before the lock, for a login whose accounts were
        # set back to it while this play was starting (_LoginRoom.accounts_moved_locked).
        allowed = allowed_account_ids(feed_config(cfg)) if room is not None else None
        with _lock:
            if player and not session.player:
                # A waiting screen, card or Up next picture: built without it, and the play a
                # later channel change from this player leaves all the same.
                session.player = player
            if public:
                session.public = True
            if device is not None:
                # Under the lock that stamps it, so two tune-ins naming one play id in the same
                # instant cannot both keep it.
                reused = any(s.device_id == device.id and s.play_id == device.play_id
                             for s in _sessions.values() if s is not session)
                session.device_id, session.device_name = device.id, device.name
                session.play_id = '' if reused else device.play_id
            if room is not None:
                if session.feed_login_id is None:
                    session.feed_login_id, session.feed_login = login.feed_login_id, login.username
                # Every play on a login, whoever built it (dev/changelog/1781).
                session.provider_direct = login.provider_direct
                if session.replaced_feed_id is None:
                    session.replaced_feed_id = room.replaced_feed_id
                gone = not room.still_good_locked()
                rechosen = not gone and not room.lineup_still_offers_locked(feed_id)
                outside = not gone and not rechosen and room.accounts_moved_locked(session, allowed)
        if reused:
            _finish(session, REASON_STOPPED, 'Its TV named a play id it had already used.')
            raise FeedRefused(PLAY_ID_REUSED, 409)
        if gone:
            # The login was turned off, changed or deleted while this play was starting.
            _finish(session, REASON_LOGIN_OFF)
            raise FeedRefused(AUTH_FAILED_MESSAGE, 401)
        if rechosen:
            # Taken out of the login's channels while this play was starting: it ends as a
            # play of a channel taken out does, one line in Recent plays.
            _finish(session, REASON_LINEUP)
            raise FeedRefused(REASON_TEXT[REASON_LINEUP], 404)
        if outside:
            # The login's accounts were changed while this play was starting, and its account is
            # no longer one of them: it ends as a play already on it does.
            _finish(session, REASON_ACCOUNTS)
            raise FeedRefused(REASON_TEXT[REASON_ACCOUNTS], 409)
        if room is not None and room.over_after_all(session):
            # Let in as watching its login's own recording, which adds no stream, and it is
            # not reading that recording after all: refused as the limit refuses any tune-in.
            _finish(session, REASON_LAUNCH_FAILED,
                    detail='its login was already playing as many streams as it may, its recording included')
            room.refuse_for(room.watched, feed_id, session.label, session.client)
    finally:
        # After the play carries its login, so its count never dips between the two.
        if room is not None:
            room.release()
        _tuning_login.reset(token)
        _tuning_public.reset(public_token)
        _tuning_device.reset(device_token)
    return session


class _LoginRoom:
    """One tune-in's place under its login's stream limit (FeedLogin.max_streams), taken under
    the one lock with the count of the login's live plays and given back once the play is
    registered or refused - the check-then-act shape .claude/rules/background-jobs.md names,
    closed the way _claim_slot closes it for the output's own cap."""

    def __init__(self, login: FeedLogin):
        self.login = login
        self.held = False
        # The play being started, once it is registered under the login (_claim_slot): from then
        # it is counted as a live play, and this place no longer stands for one.
        self.play: Optional[RelaySession] = None
        # The login's own recording the tune-in was let in as watching, which added nothing to
        # its streams (claim()); None for any other. over_after_all() holds the play to it.
        self.watched: Optional[LoginRecording] = None
        # The feed id of the play this tune-in ended to take its place, for the new play's
        # replaced_feed_id: the guard _leaving_play_of reads against two players behind one
        # address cutting each other on every retry (dev/changelog/1744).
        self.replaced_feed_id: Optional[int] = None

    def still_good_locked(self) -> bool:
        """Whether the login is still what the gate read: no stop_login() has run for it since.
        Under _lock, at the moment the play takes the login's name, which is the moment
        stop_login() could start finding it."""
        return _login_changes.get(self.login.feed_login_id, 0) == self.login.generation

    def lineup_still_offers_locked(self, feed_id: int) -> bool:
        """Whether `feed_id` is still one of the login's channels: no set_login_lineup() has
        run for it since the gate read the list, or the list it last set still has the channel
        (dev/changelog/1764)."""
        login_id = self.login.feed_login_id
        if _lineup_changes.get(login_id, 0) == self.login.lineup_generation:
            return True
        lineup, excluded = _lineup_now.get(login_id, (None, frozenset()))
        return lineup_offers(lineup, feed_id, excluded)

    def accounts_moved_locked(self, session: RelaySession, output_allowed) -> bool:
        """Whether set_login_accounts() ran for the login since the gate read it and left
        `session`'s account out (`output_allowed` is the output's list, for accounts set back to
        it). The play takes the accounts that call set either way, so what it asks next is
        held to them (dev/changelog/1765)."""
        login_id = self.login.feed_login_id
        if _accounts_changes.get(login_id, 0) == self.login.accounts_generation:
            return False
        session.login_accounts = _accounts_now.get(login_id)
        return _outside_accounts(session, session.login_accounts,
                                 session.login_accounts if session.login_accounts is not None
                                 else output_allowed)

    def claim(self, play: 'Play', client: str, player: str, alert: bool) -> None:
        """Take the place, or raise FeedRefused (503) naming the login's limit. A full limit
        is asked again until SWITCH_GRACE_SECONDS, after ending the play this player is
        changing channel from when it can be told (_leaving_play_of), as the output's own cap
        is: an IPTV player asks for the new channel before it closes the old one."""
        login_id, most = self.login.feed_login_id, self.login.max_streams
        deadline = time.monotonic() + SWITCH_GRACE_SECONDS
        asked = False
        while True:
            # Read at every look, outside the lock: a recording the login made from a TV is one
            # of its streams while it captures (login_recordings()), and one may start during
            # the wait. One that starts after this play is let in ends it (recording_starting()).
            recording = login_recordings(login_id)
            # Tuning in to the channel one of them is capturing is watching that recording,
            # which adds nothing to the login's streams (DESIGN-shared-connection.md 7); nor
            # does a play already doing so. Only while the play would read the recording's
            # file: beside one that is paused or takes no readers it would be a second stream.
            own = {rec.id: rec for rec in recording}
            watched = None
            if own and play.member is not None:
                captured = _capturing([play.member.id]).get(play.member.id)
                watched = own.get(captured.recording_id) if captured is not None else None
            watching = watched is not None
            with _lock:
                others = [s for s in _login_plays_locked(login_id) if not _rides_one_of(s, own)]
                starting = [r for r in _login_starting.get(login_id, ())
                            if r.play is None or _sessions.get(r.play.id) is not r.play]
                if len(others) + len(starting) + len(recording) < most + (1 if watching else 0):
                    _login_starting.setdefault(login_id, []).append(self)
                    self.held = True
                    self.watched = watched
                    return
            if time.monotonic() >= deadline:
                break
            if not asked:
                asked = True
                # Every live play counts against the limit, a waiting screen's included, so any
                # of them is the one a player can be leaving.
                old = _leaving_play_of(player, login_id, play.feed_id, counted_only=False)
                if old is not None and _finish(old, REASON_REPLACED):
                    self.replaced_feed_id = old.feed_id
                    log.info('Viewer from %s: %s ended %s, the play the same IPTV player on login '
                             '%s is changing channel from', client, play.label, old.id,
                             self.login.username)
                    continue
            time.sleep(_SWITCH_POLL)
        if recording:
            self.refuse_for(recording[0], play.feed_id, play.label, client)
        _refuse(play.feed_id, play.label,
                f'The IPTV output login "{self.login.username}" is already playing as many streams '
                f'as it may at once ({counted(most, "stream")}). Stop one on that login\'s IPTV player, '
                f'or raise its limit under Logins on the IPTV Output page.',
                503, f'login-{login_id}', client, alert=alert)

    def refuse_for(self, rec: 'LoginRecording', feed_id: int, label: str, client: str) -> None:
        """Raise the refusal that names the login's recording as the stream it is playing."""
        from .tz_utils import format_local
        login_id, most = self.login.feed_login_id, self.login.max_streams
        _refuse(feed_id, label,
                f'The IPTV output login "{self.login.username}" plays {counted(most, "stream")} at '
                f'a time, and it is recording "{rec.title}" until '
                f'{format_local(rec.stop_time, "time")}. A recording made from a TV on a login '
                f'counts as one of its streams while it records.',
                503, f'login-{login_id}', client, alert=False)

    def over_after_all(self, session: RelaySession) -> bool:
        """Whether a play let in as watching the login's own recording turned out to be a
        stream of its own that the limit has no room for: it started on another channel, or
        the recording's file could not be read and it took a connection. Asked once the play
        is on its channel."""
        if self.watched is None or _rides_one_of(session, {self.watched.id}):
            return False
        login_id = self.login.feed_login_id
        recording = login_recordings(login_id)
        own = {rec.id for rec in recording}
        with _lock:
            others = [s for s in _login_plays_locked(login_id)
                      if s is not session and not _rides_one_of(s, own)]
        return len(others) + len(recording) + 1 > self.login.max_streams

    def release(self) -> None:
        if not self.held:
            return
        with _lock:
            rooms = _login_starting.get(self.login.feed_login_id, [])
            if self in rooms:
                rooms.remove(self)
            if not rooms:
                _login_starting.pop(self.login.feed_login_id, None)
        self.held = False


def _rides_one_of(session: RelaySession, recording_ids) -> bool:
    """Whether `session` is playing from the file of one of `recording_ids`."""
    conn = session.conn
    ride = conn.ride if conn is not None else None
    return ride is not None and ride.recording_id in recording_ids


def _login_plays_locked(login_id: int) -> list:
    return [s for s in _sessions.values()
            if s.live and not s.internal and not s.preview and s.feed_login_id == login_id]


class LoginRecording(NamedTuple):
    """One recording a login made from a ChannelBin TV that is capturing now."""
    id: int
    title: str
    stop_time: datetime
    provider_channel_id: Optional[int]
    group_id: Optional[int]


def login_recordings(login_id: int) -> list:
    """The recordings login `login_id` made from a ChannelBin TV that are capturing now
    (running, paused or retrying), oldest first, as LoginRecording: each is one of the login's
    streams beside its live plays (DESIGN-own-player.md 14.6). One indexed query; a recording
    made on the website or by a rule is no login's and is never here. Needs an app context."""
    from .database import WINDOW_OPEN_STATUSES, Recording
    rows = (Recording.query
            .with_entities(Recording.id, Recording.program_title, Recording.name, Recording.stop_time,
                           Recording.provider_channel_id, Recording.group_id)
            .filter(Recording.made_by_login_id == login_id,
                    Recording.status.in_(WINDOW_OPEN_STATUSES))
            .order_by(Recording.id).all())
    return [LoginRecording(rec_id, title or name, *rest) for rec_id, title, name, *rest in rows]


# ── A login's own recording starting beside its live plays ─────────────────────────────────
#
# The recorder says a recording made from a TV is about to take its seat (recording_starting(),
# a dict write under a lock nothing slow is ever done under), and nothing more: a recording is
# never held back by a login's stream limit, and never waits on a play. The relay's own reaper
# does the rest (_give_way_to_recordings()): once the recording is capturing, the login's
# newest live plays end until its streams fit its limit again.

OWN_RECORDING_SECONDS = 60.0
#: How long a play on the channel its login's own recording is opening waits for the
#: recording's file before the stream limit ends it: the relay's own time for a channel to open.
OWN_CAPTURE_WAIT_SECONDS = 30.0
_own_lock = threading.Lock()
_own_starting: dict = {}    # recording id -> [login id, its name, monotonic it was noted, settled]


def recording_starting(login_id: Optional[int], recording_id: int, name: str) -> None:
    """A recording login `login_id` made from a TV is taking its seat now. Called by the
    recorder before it does; holds nothing and waits on nothing."""
    if login_id is None:
        return
    with _own_lock:
        _own_starting[recording_id] = [login_id, name or '', time.monotonic(), False]


def _own_recording_of(login_id: Optional[int]) -> Optional[tuple]:
    """(recording id, title) of the recording login `login_id` made that started within
    OWN_RECORDING_SECONDS, or None."""
    if login_id is None:
        return None
    now = time.monotonic()
    with _own_lock:
        fresh = [(note[2], recording_id, note[1]) for recording_id, note in _own_starting.items()
                 if note[0] == login_id and now - note[2] <= OWN_RECORDING_SECONDS]
    if not fresh:
        return None
    _at, recording_id, name = max(fresh)
    return recording_id, name


def _give_way_to_recordings() -> None:
    """The reaper's turn for recording_starting(): for each login noted and not yet settled,
    once its recording is capturing, end its newest live plays until plays and recordings fit
    the login's stream limit. A play on the channel the recording captures does not end: it
    carries on from the recording's file, which adds no stream (_onto_own_recordings). A note
    older than OWN_RECORDING_SECONDS is dropped: a recording that has not started capturing by
    then did not start."""
    now = time.monotonic()
    with _own_lock:
        for recording_id in [k for k, note in _own_starting.items() if now - note[2] > OWN_RECORDING_SECONDS]:
            del _own_starting[recording_id]
        waiting = [(note[0], recording_id, note[1], note[2])
                   for recording_id, note in _own_starting.items() if not note[3]]
    for login_id, recording_id, name, noted in waiting:
        plays = login_plays(login_id)
        app = next((s.app for s in plays if s.app is not None), None)
        if app is None:
            # Nothing of the login's is playing, so nothing gives way.
            _settle_own(login_id, recording_id)
            continue
        from sqlalchemy.exc import SQLAlchemyError
        from .database import OutputFeedLogin, REC_STATUS_SCHEDULED, WINDOW_OPEN_STATUSES, Recording
        try:
            with app.app_context():
                from . import db
                status, row_id = (db.session.query(Recording.status, Recording.channel_id)
                                  .filter(Recording.id == recording_id).first() or (None, None))
                most = (db.session.query(OutputFeedLogin.max_streams)
                        .filter(OutputFeedLogin.id == login_id).scalar())
                own = ({rec.id for rec in login_recordings(login_id)}
                       if status in WINDOW_OPEN_STATUSES else set())
                recording = len(own)
                # One of the login's plays is on the very channel the recording is opening:
                # it can carry on from the recording's file once there is one, so it is given
                # the time a channel takes to open before anything ends. And one whose
                # connection is being handed to a recording right now (the recording took its
                # seat, _hand_over) is left to that thread, which puts it on the file or ends it.
                waits = status in WINDOW_OPEN_STATUSES and now - noted < OWN_CAPTURE_WAIT_SECONDS
                opening = waits and (
                    any(s.conn is not None and s.conn._handing is not None for s in plays)
                    or (row_id is not None
                        and any(s.conn is not None and s.conn.channel_id == row_id
                                and s.conn.ride is None for s in plays)
                        and row_id not in _capturing([row_id])))
        except SQLAlchemyError as exc:
            log.warning('IPTV output: could not read whether recording %d has started, to make room '
                        'for it on its login; asked again in a moment: %s', recording_id, exc)
            continue
        if status == REC_STATUS_SCHEDULED or opening:
            continue        # its seat is not taken yet, or its file not begun: asked again at the next turn
        _settle_own(login_id, recording_id)
        if status not in WINDOW_OPEN_STATUSES:
            continue        # it did not start, or is already over
        most = max(1, int(most or 1))
        # A play watching one of the login's recordings from its file is no stream of its own.
        plays = [s for s in plays if not _rides_one_of(s, own)]
        newest_first = sorted(plays, key=lambda s: s.started_mono, reverse=True)
        over = len(plays) + recording - most
        if over > 0:
            # A play on the channel the recording is capturing is watching that recording: it
            # moves onto the recording's file, which adds no stream, in place of ending
            # (dev/docs/DESIGN-shared-connection.md 9).
            _onto_own_recordings(app, newest_first, own, over, most)
            plays = [s for s in plays if s.live and not _rides_one_of(s, own)]
            newest_first = sorted(plays, key=lambda s: s.started_mono, reverse=True)
            over = len(plays) + recording - most
        for session in newest_first[:max(0, over)]:
            if _finish(session, REASON_OWN_RECORDING,
                       f'Recording "{name}", made from a TV on this login, started. The login plays '
                       f'{counted(most, "stream")} at a time and a recording is never held back, so '
                       f'this play gave way.', own_recording=(recording_id, name)):
                log.info('Viewer %s: %s ended - recording %d, made from a TV on its login, started and '
                         'the login plays %s at a time', session.id, session.label, recording_id,
                         counted(most, 'stream'))


def _onto_own_recordings(app, newest_first: list, own: set, over: int, most: int) -> None:
    """Put the connections of a login's plays that are on a channel one of its own recordings
    (`own`, ids) is capturing onto that recording's file, newest play first, until the login is
    `over` its limit by nothing. Everybody on such a connection goes with it: a channel row has
    one connection, and they see the same short break and lose nothing. A failure here ends
    nobody by itself: the caller ends what is still over the limit, as it always did."""
    seen = []
    for play in newest_first:
        conn = play.conn
        if conn is not None and conn not in seen and conn.ride is None and conn.proc is not None:
            seen.append(conn)
    if not seen:
        return
    try:
        with app.app_context():
            captured = _capturing([conn.channel_id for conn in seen])
            for conn in seen:
                capture = captured.get(conn.channel_id)
                if over <= 0 or capture is None or capture.recording_id not in own:
                    continue
                mine = [p for p in plays_on(conn) if p in newest_first]
                sentence = (f'The recording "{capture.name}", made from a TV on this login, started '
                            f'on "{conn.channel_name}". The login plays {counted(most, "stream")} at '
                            f'a time, so this carried on from the recording, which adds none, and '
                            f'gave up its own connection.')
                if _switch_to_recording(conn, capture, sentence):
                    over -= len(mine)
    except Exception:                                   # noqa: BLE001 - the caller ends what is over
        log.exception('IPTV output: moving a login\'s plays onto its own recording failed')


def _settle_own(login_id: int, recording_id: int) -> None:
    with _own_lock:
        note = _own_starting.get(recording_id)
        if note is not None and note[0] == login_id:
            note[3] = True


def login_plays(login_id: int) -> list:
    """The live plays that came in on login `login_id`: what its stream limit counts and what
    player_api.php reports as its active connections."""
    with _lock:
        return _login_plays_locked(login_id)


def stop_login(login_id: int, reason: str = REASON_LOGIN_OFF) -> int:
    """End every live play that came in on login `login_id`, by name. How many it ended.
    Called after the commit that turned the login off, changed it or deleted it, never
    inside it. The count it moves, in the same lock as the list it takes, refuses a play the
    gate let in before the commit and that registers after this list (_LoginRoom)."""
    with _lock:
        _login_changes[login_id] = _login_changes.get(login_id, 0) + 1
        live = _login_plays_locked(login_id)
    return sum(1 for s in live if _finish(s, reason))


def forget_login_state(login_id: int) -> None:
    """Drop what is kept in memory for a deleted login: its lineup and account lists and when
    its player last fetched its channel list. Called after stop_login(), once the delete is
    committed. Its stop_login() count stays: a tune-in the gate let in before the delete
    registers after it and is refused on that count, and a dropped count reads as the 0 a
    login that was never stopped carries (_LoginRoom). Login ids are never issued again, so
    what stays is one number per deleted login."""
    with _lock:
        for kept in (_list_fetched, _lineup_changes, _lineup_now, _accounts_changes, _accounts_now):
            kept.pop(login_id, None)


def set_login_lineup(login_id: int, lineup: Optional[frozenset],
                     excluded: frozenset = frozenset()) -> int:
    """End every live play on login `login_id` whose channel `lineup` (the one just committed,
    None for everything) or `excluded` (the rows it leaves out) leaves out, by name. How many it ended. Called after the commit, never
    inside it. The count it moves, in the same lock as the list it takes, catches a play the
    gate let in on the old list that registers after this list, which is ended too when `lineup`
    leaves its channel out (start_session)."""
    with _lock:
        _lineup_changes[login_id] = _lineup_changes.get(login_id, 0) + 1
        _lineup_now[login_id] = (lineup, excluded)
        live = [s for s in _login_plays_locked(login_id)
                if not lineup_offers(lineup, s.feed_id, excluded)]
    return sum(1 for s in live if _finish(s, REASON_LINEUP))


def _outside_accounts(session: RelaySession, accounts: Optional[frozenset], allowed) -> bool:
    """Whether `session` plays from outside its login's accounts: `accounts` is the login's own
    list (None for the output's), `allowed` the set that comes to (play_accounts). A
    picture-in-picture play is outside any list of the login's own, since its pictures are
    shared; a play on ChannelBin's own picture holds no account and is asked again on the new
    set when it next looks."""
    if session.pip_row_id is not None:
        return accounts is not None
    if allowed is None:
        return False
    # Asked of the channel's account and of the subscription carrying it.
    return any(a is not None and a not in allowed
               for a in (session.account_id, session.carrier_account_id))


def _outside_own_accounts_locked(session: RelaySession, account_id: int) -> bool:
    """Whether `account_id` is outside the play's login's own accounts (False on the output's
    list, which stop_account() answers for). Under _lock, where _launch() names the account a
    play moves to, which every failover, move and game put on reaches."""
    return session.login_accounts is not None and account_id not in session.login_accounts


def set_login_accounts(login_id: int, accounts: Optional['LoginAccounts'], cfg=None) -> int:
    """Hand login `login_id`'s live plays the accounts just committed for it (`accounts`, None
    for the output's list), and end by name every one playing from outside them. How many it
    ended. Called after the commit, never inside it. The count it moves, in the same lock as the
    list it takes, hands the new accounts to a play the gate let in on the old ones that
    registers after this list, which is ended too when it is outside them (start_session)."""
    if accounts is not None and not isinstance(accounts, LoginAccounts):
        # The type is what names the login's list in a refusal (_drop_allowed).
        accounts = LoginAccounts(accounts)
    allowed = play_accounts(feed_config(cfg), accounts)
    with _lock:
        _accounts_changes[login_id] = _accounts_changes.get(login_id, 0) + 1
        _accounts_now[login_id] = accounts
        mine = _login_plays_locked(login_id)
        for s in mine:
            s.login_accounts = accounts
        cut = [s for s in mine if _outside_accounts(s, accounts, allowed)]
    return sum(1 for s in cut if _finish(s, REASON_ACCOUNTS))


def _not_in_lineup(play: 'Play', login: FeedLogin, client: str):
    """Refuse a tune-in to a channel outside its login's lineup: a player holding a list from
    before its channels were chosen again, or an id typed by hand. Named in the refused plays
    and the log, and no alert: nothing is broken."""
    message = (f'{said_name(play.label)} is not one of the channels of IPTV output login "{login.username}". '
               f'Its channels are chosen under Logins on the IPTV Output page.')
    _note_refused(play.feed_id, play.label, client, message)
    log.info('Viewer from %s%s refused: %s', client, _on_login(login.log_name), message)
    raise FeedRefused(message, 404)


def _outside_login_accounts(play: 'Play', login: FeedLogin, client: str):
    """Refuse a tune-in whose login's own accounts leave out everything it could play: a
    channel on another account, a group with no channel on them, a game none of them carries, or
    a picture-in-picture channel. Named in the refused plays and the log with the login, and no
    alert: nothing is broken, and its player asks again every half minute (dev/changelog/1765)."""
    message = (f'Nothing to play for {said_name(play.label)} on IPTV output login "{login.username}": '
               f'{play.why_none}. Its accounts are chosen under Logins on the IPTV '
               f'Output page.')
    _note_refused(play.feed_id, play.label, client, message)
    log.info('Viewer from %s%s refused: %s', client, _on_login(login.log_name), message)
    raise FeedRefused(message, 409)


#: Why a tune-in to a channel in a hidden category is refused (DESIGN-output-feed.md 16.10).
WHY_CATEGORY_HIDDEN = 'its category "{name}" is hidden from IPTV players'


def _hidden_category(feed_id: int, login: Optional[FeedLogin]) -> str:
    """The name of the hidden category `feed_id` sits in for `login`, '' when none: a player
    holding a list from before the category was hidden. Asked after resolve_play(), since a
    hidden category moves no row's own answer."""
    from .output_arrangement import hidden_category_of
    return hidden_category_of(feed_id, login.feed_login_id if login is not None else None)


def note_list_fetch(login: Optional[FeedLogin]) -> None:
    """Remember that `login`'s player was just sent its channel list: what decides whether a
    channel that left a dynamic category still plays for it (_left_category). Kept in memory and
    never written, since a GET writes nothing (16.4); a restart forgets it."""
    if login is None:
        return
    with _lock:
        _list_fetched[login.feed_login_id] = datetime.utcnow()


def _left_category(feed_id: int, login: Optional[FeedLogin]) -> str:
    """Why a tune-in to a channel in a category built on a collection, or in one of the owner's
    own, is refused, '' when it plays or `feed_id` is not one: the channel left its category and this login's player has had a list without
    it, or no list fetch of it is known (dynamic_categories.why_not_sent(),
    DESIGN-output-feed.md 17.10)."""
    kind, row_id = decode_feed_id(feed_id)
    if kind in DYNAMIC_KINDS:
        from .dynamic_categories import why_not_sent
    elif kind in LISTED_KINDS:
        from .output_listings import why_not_sent
    else:
        return ''
    with _lock:
        fetched = _list_fetched.get(login.feed_login_id) if login is not None else None
    return why_not_sent(row_id, fetched)


def _refuse_left_category(play: 'Play', why: str, client: str):
    """Refuse a tune-in to a channel that left its dynamic category: named in the refused plays
    and the log, and no alert, as one taken off the output is."""
    play.why_none, play.fault = why, False
    _refuse_nothing_on(play, client)


def _refuse_hidden_category(play: 'Play', name: str, client: str):
    """Refuse a tune-in to a channel whose category is hidden: named in the refused plays and
    the log, and no alert, as one taken off the output is."""
    play.why_none, play.fault = WHY_CATEGORY_HIDDEN.format(name=name), False
    _refuse_nothing_on(play, client)


def _start_session(feed_id: int, client: str, cfg, preview: bool, player: str,
                   login: Optional[FeedLogin] = None, room: Optional[_LoginRoom] = None) -> RelaySession:
    from flask import current_app
    from .config import load_config

    cfg = cfg or load_config()
    fcfg = feed_config(cfg)
    accounts = login.accounts if login is not None else None
    # An IPTV player asks for the new channel before it closes the old one, so the seat its
    # old play holds is about to be this one's and must not send a channel to a copy.
    leaving = (None if preview else
               _leaving_play_of(player, login.feed_login_id if login is not None else None, feed_id))
    play = resolve_play(feed_id, cfg, preview=preview, accounts=accounts,
                        leaving_id=leaving.id if leaving is not None else None)
    if play is None:
        raise FeedRefused('No such channel on the IPTV output', 404)
    if login is not None and not login.offers(feed_id):
        _not_in_lineup(play, login, client)
    if not preview:
        hidden = _hidden_category(feed_id, login)
        if hidden:
            _refuse_hidden_category(play, hidden, client)
        left = _left_category(feed_id, login)
        if left:
            _refuse_left_category(play, left, client)
    if play.member is None and play.own_accounts and login is not None:
        _outside_login_accounts(play, login, client)
    if room is not None:
        room.claim(play, client, player, alert=not preview)
    login_id = login.feed_login_id if login is not None else None
    login_name = login.username if login is not None else ''
    if play.up_next is not None:
        return start_showing(play, client, cfg)
    combine_off = ''
    if play.pip is not None and play.pip.set_up:
        device, combine_off = _pip_engine().gpu_state(cfg)
        if device:
            session = _start_combined(play, client, cfg, device, player, login_id, login_name, room)
            if session is not None:
                return session
            # Neither picture can play right now, or no slot is free: the card says which.
            held = None
            if play.member is not None:
                with _lock:
                    full = sum(1 for s in _sessions.values() if s.counted) >= int(fcfg.get('max_viewers') or 1)
                held = _screen_mod().HELD_NO_SLOT if full else _screen_mod().HELD_NO_CONNECTION
            return start_card(play, client, cfg, held=held)
    if play.pip is not None and play.member is None:
        return start_card(play, client, cfg)
    if play.sports and play.member is None and not play.fault:
        return start_waiting(play, client, cfg)
    if play.member is None and not play.fault:
        _refuse_nothing_on(play, client)
    if play.member is None:
        _refuse(feed_id, play.label, f'Nothing to play for {said_name(play.label)}: {play.why_none}.',
                409, 'no-member', client, alert=not preview)

    member = play.member
    cap = int(fcfg.get('max_viewers') or 1)
    session = RelaySession(
        id=secrets.token_urlsafe(12), feed_id=feed_id, label=play.label, client=client,
        group_id=play.group.id if play.group is not None else None,
        channel_id=member.id, channel_name=member.name, account_id=member.account_id,
        ring=Ring(int(fcfg.get('buffer_mb') or 64) * 1024 * 1024,
                  float(fcfg.get('reserve_seconds') or 0)),
        **_session_limits(cfg, fcfg),
        started_mono=time.monotonic(),
        event_id=play.event_id, streams_event_id=play.event_id, copy_group_id=play.copy_group_id,
        fails_over=play.group is not None or play.sports or play.pip is not None or play.copies,
        copies=play.copies and play.group is None and not play.sports and play.pip is None,
        app=current_app._get_current_object(), preview=preview,
        pip_row_id=play.pip.row_id if play.pip is not None else None,
        # A set-up picture-in-picture channel reaching here plays its big picture alone, a
        # plain stream copy on one connection: nothing can combine the two (section 7.3).
        combine_off=combine_off, player=player, feed_login_id=login_id, feed_login=login_name,
        login_accounts=accounts,
    )
    if room is not None:
        room.play = session
    deadline = time.monotonic() + SWITCH_GRACE_SECONDS
    if not _claim_slot(session, cap, deadline):
        if play.sports:
            # A game that is on and cannot start here yet waits on the screen, which says
            # why and starts the game by itself when a slot is free.
            return start_waiting(play, client, cfg, held=_screen_mod().HELD_NO_SLOT)
        if play.pip is not None:
            # As a sports channel does: the card says why, and the picture comes on when a
            # slot frees.
            return start_card(play, client, cfg, held=_screen_mod().HELD_NO_SLOT)
        _refuse(feed_id, play.label,
                f'The IPTV output is already playing to as many IPTV players as it allows at once '
                f'({cap}). Stop one, or raise "IPTV players at once" in the IPTV output\'s settings.',
                503, 'cap', client, alert=not preview)
    try:
        _launch(session, member, cfg, first=True, seat_deadline=deadline,
                hold=play.sports or play.pip is not None)
    except _SeatHeld:
        with _lock:
            _sessions.pop(session.id, None)
        _tell_cut(session)
        if play.pip is not None:
            # Every account its picture plays from is busy: the card says so, and the picture
            # comes on by itself (dev/docs/DESIGN-pip-channels.md 8.2).
            return start_card(play, client, cfg, held=_screen_mod().HELD_NO_CONNECTION)
        return start_waiting(play, client, cfg, held=_screen_mod().HELD_NO_CONNECTION)
    except FeedRefused:
        raise       # _launch() ended the play itself
    except Exception:                                   # noqa: BLE001 - one play, never left stranded
        # Anything else raised between the slot and the ffmpeg (a database error while the
        # seat is taken, a stream address Popen will not take) leaves a play that is live
        # with no ffmpeg: the reaper skips one, and no player is reading it, so it would
        # hold its slot and its seat until a restart. It ends by name, as a move by hand's
        # and a failover's do.
        if session.live and not session.on_channel:
            log.exception('Viewer %s: %s could not start', session.id, session.label)
            _finish(session, REASON_LAUNCH_FAILED,
                    detail='ChannelBin hit an error of its own while starting it. The log has it.')
            # _finish() lets go of the seat on the account the play names. A launch that had
            # walked on to another account's channel may have taken one there first.
            connlim.release_holder('viewer', session.id)
        raise
    _ensure_reaper()
    if play.copy_why and session.channel_id == member.id:
        _note_once(session, play.copy_why)
    log.info('Viewer %s from %s%s: %s playing channel %d (%s) on account %d%s%s', session.id,
             client, _on_login(session.feed_login), session.label, session.channel_id, session.channel_name, session.account_id,
             f' ({play.note})' if play.note else '',
             f' Why this channel: {play.picked or play.copy_why}' if play.picked or play.copy_why else '')
    return session


def _claim_slot(session: RelaySession, cap: int, deadline: float) -> bool:
    """Register `session` under the viewer cap. True once it is registered; False, with nothing
    registered, when the cap is still full at `deadline`.

    The cap is counted and the session registered under the ONE lock, so two tune-ins in the
    same instant cannot both pass the count (the check-then-act shape
    .claude/rules/background-jobs.md names). Registered BEFORE the seat is taken, so a
    recording preempting in the window between acquire and Popen finds something to flag. A
    play on a waiting screen is not counted: it holds no seat and plays ChannelBin's own clip
    (dev/changelog/1534). A full cap is asked again until `deadline` (SWITCH_GRACE_SECONDS),
    after the play this player is changing channel from is ended, when it can be told
    (_take_over)."""
    asked = False
    while True:
        with _lock:
            live = sum(1 for s in _sessions.values() if s.counted)
            if live < cap:
                _sessions[session.id] = session
                _prune_ended_locked()
                return True
        if time.monotonic() >= deadline:
            return False
        if not asked:
            asked = True
            if _take_over(session):
                continue
        time.sleep(_SWITCH_POLL)


def _leaving_play(session: RelaySession) -> Optional[RelaySession]:
    """The play `session`'s IPTV player is changing channel from: its one other live play on
    the output. None when the player cannot be told from others (RelaySession.player is ''), it
    has no other play, or more than one (a multi-view TV, and which it is leaving cannot be
    told), when that play is not counted against the cap, or when `session` asks for the very
    channel that play took over from. That last is what a second player behind one address
    does when it tunes back in to the channel it was cut from, and ending the play that cut it
    would start the two cutting each other on every retry; a person flipping back to the last
    channel waits as any tune-in did before (dev/changelog/1744). A paired TV is known by its own
    id (tv_player()), so no second player can be taken for it and it flips back at once. Only a play on the same login
    is the same player's: two users behind one address are two logins (dev/changelog/1760)."""
    if session.preview or session.internal:
        return None
    return _leaving_play_of(session.player, session.feed_login_id, session.feed_id, exclude=session)


def _leaving_play_of(player: str, login_id: Optional[int], feed_id: int,
                     exclude: Optional[RelaySession] = None,
                     counted_only: bool = True) -> Optional[RelaySession]:
    """_leaving_play for a tune-in that may not have a session yet: the one other live play of
    `player` on login `login_id`, under the same conditions. `counted_only` False also hands
    over a play the output's cap does not count (a waiting screen, a card, an Up next
    picture), for a login's own limit, which counts every play."""
    if not player:
        return None
    with _lock:
        mine = [s for s in _sessions.values()
                if s is not exclude and s.live and not s.internal and not s.preview
                and s.player == player and s.feed_login_id == login_id]
    if len(mine) != 1 or (counted_only and not mine[0].counted):
        return None
    old = mine[0]
    if (old.replaced_feed_id is not None and old.replaced_feed_id == feed_id
            and not player.startswith(_TV_PLAYER)):
        return None
    return old


def _take_over(session: RelaySession, account_id: Optional[int] = None) -> bool:
    """End the play `session`'s IPTV player is changing channel from (_leaving_play) so the new
    one can start now: an IPTV player asks for the new channel before it closes the old one,
    and prod measured the old one going 2 to 27 s later (dev/docs/BUGS.md 2026-11-12,
    dev/changelog/1744). With `account_id`, only when the old play's seat is the one that
    account needs. True when it ended one."""
    old = _leaving_play(session)
    if old is None:
        return False
    if account_id is not None:
        standing = connlim.seat_standing([account_id], 'viewer', exclude_holder=('viewer', _seat_id(old)))
        if standing.get(account_id) != connlim.SEAT_FREE:
            return False
    if not _finish(old, REASON_REPLACED):
        return False
    with _lock:
        session.replaced_feed_id = old.feed_id
    log.info('Viewer %s from %s: %s ended %s, the play the same IPTV player is changing channel from',
             session.id, session.client, session.label, old.id)
    return True


def _start_combined(play: Play, client: str, cfg: dict, device: str, player: str = '',
                    login_id: Optional[int] = None, login: str = '',
                    room: Optional[_LoginRoom] = None) -> Optional[RelaySession]:
    """Start `play`, a set-up picture-in-picture channel's, on its two pictures combined
    (app/pip_engine.py). The session holds no seat and names no channel: its pictures do. None,
    with nothing registered or held, when no slot is free or neither picture can play right
    now; the caller starts the channel's card. Requires an app context."""
    from flask import current_app
    fcfg = feed_config(cfg)
    tuned = play.pip
    session = RelaySession(
        id=secrets.token_urlsafe(12), feed_id=play.feed_id,
        label=f'picture-in-picture channel {tuned.row_id} ({tuned.name})', client=client,
        group_id=None, channel_id=None, channel_name='', account_id=None,
        ring=Ring(int(fcfg.get('buffer_mb') or 64) * 1024 * 1024, float(fcfg.get('reserve_seconds') or 0)),
        **_session_limits(cfg, fcfg), started_mono=time.monotonic(), fails_over=True,
        app=current_app._get_current_object(), preview=play.preview, pip_row_id=tuned.row_id,
        player=player, feed_login_id=login_id, feed_login=login)
    if room is not None:
        room.play = session
    cap = int(fcfg.get('max_viewers') or 1)
    if not _claim_slot(session, cap, time.monotonic() + SWITCH_GRACE_SECONDS):
        return None
    try:
        began = _pip_engine().begin(session, tuned, cfg, device)
    except Exception:
        with _lock:
            _sessions.pop(session.id, None)
        raise
    if not began:
        with _lock:
            _sessions.pop(session.id, None)
        return None
    log.info('Viewer %s from %s%s: %s playing its two pictures combined', session.id, client,
             _on_login(session.feed_login), session.label)
    return session


def play_alone(session: RelaySession) -> None:
    """Put a picture-in-picture play whose two pictures cannot be combined on its big picture
    alone, in place, as a plain stream copy on one connection, or on its card when that has no
    connection either (dev/docs/DESIGN-pip-channels.md 7.3). The caller has stopped its ffmpeg
    and let go of its pictures, and holds `_swap_lock`. Requires an app context."""
    from .config import load_config
    cfg = load_config()
    play = resolve_play(session.feed_id, cfg, viewer_id=session.id, preview=session.preview,
                        accounts=session.login_accounts)
    if play is None or play.pip is None:
        _finish(session, REASON_TAKEN_OFF)
        return
    _start_walk(session)
    member = _seat_for(session, play.member, play.event_id, cfg) if play.member is not None else None
    if member is None or not _own_seat(session, member):
        if session.live:
            _put_on_card(session, play, cfg,
                         held=_screen_mod().HELD_NO_CONNECTION if play.member is not None else None)
        return
    came_from = session.left_screen_at, session.screen_seconds
    if not _put_on_game(session, play, member, cfg):
        _put_on_card(session, play, cfg, held=_screen_mod().HELD_NO_CONNECTION)
        return
    with _lock:
        # It left no card: _put_on_game's "came from its card" does not apply.
        session.left_screen_at, session.screen_seconds = came_from


def _session_limits(cfg: dict, fcfg: dict) -> dict:
    """The RelaySession fields every play takes from the settings."""
    return {'idle_timeout': float(fcfg.get('idle_seconds') or 30),
            'max_seconds': float(fcfg.get('max_session_hours') or 12) * 3600,
            'stall_timeout': float((cfg.get('watchdog') or {}).get('stall_timeout_seconds') or 30),
            'slow_ratio': slow_delivery_settings(cfg)[0],
            'slow_window': slow_delivery_settings(cfg)[1],
            'fast_ratio': fast_delivery_settings(cfg)[0],
            'fast_window': fast_delivery_settings(cfg)[1],
            'placeholder_ratio': float((cfg.get('watchdog') or {}).get('placeholder_content_ratio') or 0),
            'early_fail_window': float((cfg.get('watchdog') or {}).get('early_fail_window_seconds') or 60),
            'reserve_seconds': float(fcfg.get('reserve_seconds') or 0)}


class _SeatHeld(Exception):
    """A sports play's first seat was refused: the play waits on the screen instead of being
    refused. Raised by _launch(hold=True) with nothing to tear down."""


# ── Shared connections (dev/docs/DESIGN-shared-connection.md) ─────────────────────────────
#
# A provider's channel is received once: by a connection, an internal session that holds the
# ffmpeg and the seat, runs the live checks and gives its bytes to every play on it. A play
# takes seats under its own id as it always has; the seat becomes the connection's when the
# play opens one (connection_limits.hand_seat_to) and a play that joins one needs none.

def _open_locked(conn: RelaySession) -> bool:
    """Whether a connection can still be joined. Caller holds _lock."""
    return conn.live and not conn._finishing and not conn._closing and not conn.preempted


def _joinable_locked(member) -> Optional[RelaySession]:
    """The connection receiving `member` that a play can join, or None. Caller holds _lock."""
    conn = _connections.get(member.id)
    return conn if conn is not None and _open_locked(conn) and not conn._emptying else None


def receiving(channel_ids) -> frozenset:
    """Which of `channel_ids` (provider channel rows) a connection is receiving right now:
    joining one costs no seat, so a pick reads its account as having one free."""
    channel_ids = list(channel_ids)
    with _lock:
        running = frozenset(i for i in channel_ids
                            if i in _connections and _open_locked(_connections[i])
                            and not _connections[i]._emptying)
    # And a channel a recording is capturing: its file is read in place of a connection.
    return running | frozenset(_capturing(channel_ids))


def plays_on(conn: RelaySession) -> list:
    """The plays on shared connection `conn`, who came first leading. From memory."""
    fan = conn.fan
    return fan.viewers() if fan is not None else []


def _claim_close_locked(conn: Optional[RelaySession]) -> bool:
    """Claim `conn` for its end when no play is on it or coming to it. Caller holds _lock and
    ends it outside the lock when True (_close_connection)."""
    if conn is None or not _open_locked(conn) or conn._pending or conn.ring.viewers():
        return False
    conn._closing = True
    return True


def _close_connection(conn: Optional[RelaySession], reason: str = REASON_CLIENT_GONE) -> None:
    """End a connection claimed by _claim_close_locked(): nobody is watching it any more, and
    a provider connection held for nobody is what sharing exists to stop. `reason` is the
    shutdown's when its last play left for one (_finish may be the signal handler then)."""
    if conn is not None:
        _finish(conn, REASON_SHUTDOWN if reason == REASON_SHUTDOWN else REASON_CLIENT_GONE)


def _reserve_join(session: RelaySession, member) -> bool:
    """Ask for `session`'s place on the connection already receiving `member`. True when it
    has one: the connection then stays open for the play until the play is on it or gives the
    place up (_let_go), and a seat the play held is let go, since it needs none. False when
    nothing is receiving the channel, or the connection is carried by an account the play may
    not come from. A connection, and a picture-in-picture picture, never joins."""
    if session.internal:
        return False
    carriers = _carriers(session)
    with _lock:
        running = _joinable_locked(member) is not None
    # Nothing is receiving it for a play, but a recording may be: its file is read in place
    # of a second connection (section 8). The place on it is asked for below, as on any.
    rode = None if running else _open_ride(session, member, carriers)
    left = stray = None
    with _lock:
        conn = _joinable_locked(member)
        joined = conn is not None and session.live and not session._finishing
        if joined and (carriers is not None and conn.carrier_account_id is not None
                       and conn.carrier_account_id not in carriers):
            joined = False
        if joined:
            old = session._joining
            if old is not conn:
                if old is not None:
                    old._pending.discard(session.id)
                conn._pending.add(session.id)
                session._joining = conn
            # A flag a recording left on the play was about a seat, and it now needs none.
            session.preempted, session.preempted_by = False, None
            session._handed_seat = False
            left = old if old is not conn and _claim_close_locked(old) else None
        elif rode is not None and session._joining is rode:
            # Opened on a recording a moment ago for a play that will not take it after all:
            # its place is given back, and the connection closes unless another play asked
            # to join meanwhile.
            session._joining = None
            rode._pending.discard(session.id)
            stray = rode if _claim_close_locked(rode) else None
    if not joined:
        _close_connection(stray)
        return False
    connlim.release_holder('viewer', session.id)
    _close_connection(left)
    return True


def _drop_reservation(session: RelaySession) -> None:
    """Give up the place `session` asked for on a connection it never got onto."""
    with _lock:
        conn, session._joining = session._joining, None
        if conn is not None:
            conn._pending.discard(session.id)
        closing = _claim_close_locked(conn)
    if closing:
        _close_connection(conn)


def _let_go(session: RelaySession, account_id) -> None:
    """Let go of what `session` took on its way to a channel it will not play after all: its
    seat on `account_id`, or its place on a connection."""
    connlim.release(account_id, 'viewer', session.id)
    _drop_reservation(session)


def _seated_locked(session: RelaySession) -> bool:
    """Whether `session` still has what it needs to start a channel: a seat of its own, or a
    place on a connection. Caller holds _lock."""
    return session._joining is not None or session.id in connlim.seated_holder_ids('viewer')


def _seat_id(session: RelaySession) -> str:
    """The holder id of the seat that is `session`'s to give up or move: its connection's
    while it is the only play on it, else its own (which holds one only between channels)."""
    with _lock:
        conn = session.conn
        if conn is not None and conn.ring.viewers() == [session] and not conn._pending:
            return conn.id
    return session.id


def _detach_locked(session: RelaySession, keep_seat: bool = False) -> Optional[RelaySession]:
    """Take `session` off its connection. Returns the connection when that left it with nobody
    on it or coming, claimed for its end: the caller ends it outside the lock
    (_close_connection). With `keep_seat` the seat of a connection that is closing becomes the
    play's own, in one step, for a play on its way to another channel. Caller holds _lock."""
    conn, session.conn = session.conn, None
    if conn is None:
        return None
    _close_phase_locked(session)
    conn.ring.leave(session)
    # Before the next connection reads where this play's timestamps stand (_new_connection_locked).
    _drop_held_locked(session)
    if not _claim_close_locked(conn):
        return None
    conn._last_on = [session]
    if keep_seat:
        session._handed_seat = connlim.hand_seat_to('viewer', conn.id, session.id)
    return conn


def _new_connection_locked(session: RelaySession, member, cfg: dict) -> RelaySession:
    """A connection for `member`, registered and with `session` coming to it, its ffmpeg not
    started yet. Its timestamps carry on from what `session` was last sent, so the play that
    opens a connection is sent what a play of its own would have been. Caller holds _lock."""
    fcfg = feed_config(cfg)
    limits = _session_limits(cfg, fcfg)
    limits['max_seconds'] = float('inf')     # a play's own length is checked on the play
    conn = RelaySession(
        id=secrets.token_urlsafe(12), feed_id=session.feed_id,
        label=f'the connection for "{member.name}"', client='',
        group_id=None, channel_id=member.id, channel_name=member.name, account_id=member.account_id,
        ring=_FanRing(int(fcfg.get('buffer_mb') or 64) * 1024 * 1024, limits['reserve_seconds']),
        **limits, started_mono=time.monotonic(), app=session.app, internal=True)
    conn.clock.start_at(session.clock.end)
    conn.ring.origin = conn.clock.resume_at()
    conn._pending.add(session.id)
    session._joining = conn
    _internal[conn.id] = conn
    _connections[member.id] = conn
    return conn


def _join_or_open(session: RelaySession, member, cfg, first: bool, hold: bool = False) -> None:
    """Put `session`, named for `member` and holding a seat or a place, on the connection
    receiving `member`: the one it asked to join, one that came up meanwhile, or a new one that
    takes the play's seat and starts the ffmpeg. A play that finds another one starting the
    connection waits for that launch: it joins what came up, or, when the launch was refused,
    asks for a seat and tries by itself. Raises FeedRefused as _launch() does, a first play
    finished first, and _SeatHeld for a first play with `hold` that is left with no seat."""
    from .config import load_config
    cfg = cfg or load_config()

    def refuse(reason: str, detail: str, exc: FeedRefused):
        if first and session.live:
            _finish(session, reason, detail=detail)
        raise exc

    made = None
    for _turn in range(4):
        with _lock:
            conn = session._joining
            if conn is not None and not _open_locked(conn):
                conn._pending.discard(session.id)
                session._joining = conn = None
            if conn is None:
                conn = _joinable_locked(member)
                if conn is not None:
                    conn._pending.add(session.id)
                    session._joining = conn
            if conn is None and session.id in connlim.seated_holder_ids('viewer'):
                made = conn = _new_connection_locked(session, member, cfg)
        if made is not None:
            break
        if conn is not None:
            # Another play is starting it: wait for that launch, which gives this play the
            # connection or the refusal (section 4), and look again.
            if not conn._started.wait(CONNECT_TIMEOUT_SECONDS):
                _drop_reservation(session)
                detail = f'"{member.name}" was still being opened by another play'
                refuse(REASON_LAUNCH_FAILED, detail, FeedRefused(detail, 409))
            with _lock:
                usable = _open_locked(conn)
                carrier = conn.carrier_account_id
            if not usable:
                continue
            carriers = _carriers(session, cfg)
            if carriers is not None and carrier is not None and carrier not in carriers:
                # Carried by an account this play may not come from: one channel has one
                # connection, so the play is refused the channel as it is a full account.
                _drop_reservation(session)
                detail = (f'"{member.name}" is being received through an account this play is '
                          f'not allowed to play from.')
                refuse(REASON_LAUNCH_FAILED, detail, SeatRefused(detail, 409))
            break
        # The connection it was to join ended as it came: it needs a seat after all.
        if not connlim.try_acquire(member.account_id, 'viewer', session.id, _carriers(session, cfg)):
            if first and hold:
                raise _SeatHeld()
            detail = _seat_refusal(member, _carriers(session, cfg))
            refuse(REASON_LAUNCH_FAILED, detail, SeatRefused(detail, 409))
    else:
        _let_go(session, member.account_id)
        detail = f'"{member.name}" kept ending as the play came to it'
        refuse(REASON_LAUNCH_FAILED, detail, FeedRefused(detail, 409))
    if made is None:
        connlim.release_holder('viewer', session.id)
        session._handed_seat = False
    else:
        try:
            if not connlim.hand_seat_to('viewer', session.id, made.id):
                raise FeedRefused(REASON_TEXT[REASON_PREEMPTED], 409)
            session._handed_seat = False
            _launch(made, member, cfg, first=False)
        except Exception as exc:
            # Whatever stopped the connection's start, nothing of it is left: no registered
            # connection, and its seat is the play's again, where the play still wants one.
            refused = isinstance(exc, FeedRefused)
            taken = (made.preempted or made.reason == REASON_PREEMPTED
                     or (refused and exc.message == REASON_TEXT[REASON_PREEMPTED]))
            with _lock:
                made._pending.discard(session.id)
                session._joining = None
                # A recording that took the seat of a connection still starting took it from the
                # play that was opening it.
                session._cut, made._cut = session._cut or made._cut, None
                wanted = not taken and session.live and not session._finishing
            back = wanted and connlim.hand_seat_to('viewer', made.id, session.id)
            _finish(made, REASON_PREEMPTED if taken else REASON_LAUNCH_FAILED,
                    detail=exc.message if refused else 'its ffmpeg could not be started')
            if not back:
                connlim.release_holder('viewer', made.id)
            if not refused:
                raise
            if taken and session.live:
                _finish(session, REASON_PREEMPTED,
                        detail=f'a recording took the connection as the play was moving to "{member.name}"')
            refuse(REASON_LAUNCH_FAILED, exc.message, exc)
        finally:
            made._started.set()
    try:
        _attach(session, conn, member, opened=made is not None)
    except FeedRefused as exc:
        # The connection ended between the look above and the play coming on to it (its
        # ffmpeg died, or a recording took its seat). A first play has nothing else: left
        # live it has no ffmpeg and no connection, the reaper skips one, and it would hold
        # its place in "IPTV players at once" until someone stopped it.
        refuse(REASON_PREEMPTED if session._cut is not None else REASON_LAUNCH_FAILED, exc.message, exc)


def _attach(session: RelaySession, conn: RelaySession, member, opened: bool) -> None:
    """Put `session` on `conn`, which it holds a place on: it is given the stretch a late
    joiner starts from and everything after, with its own stretch and time on the account
    opened. `opened` is that this play started the connection, whose timestamps are then the
    play's own already. Raises FeedRefused when the play ended or the connection did."""
    now = time.monotonic()
    leg = ride = None
    with _lock:
        conn._pending.discard(session.id)
        session._joining = None
        ok = (session.live and not session._finishing and not session.preempted
              and _open_locked(conn))
        if ok:
            session.conn = conn
            session.carrier_account_id = conn.carrier_account_id
            session.login_id, session.host_login_id = conn.login_id, conn.host_login_id
            session.pace_realtime = conn.pace_realtime
            session.launched_mono = now
            # What the connection it leaves still held back never goes out ahead of this one.
            _drop_held_locked(session)
            session._judged_proc = session._held_since = None
            _close_phase_locked(session)
            source = conn._leg
            ride = conn.ride
            # No provider connection is open while a recording's file is read, nor while the
            # connection waits for one to take its place (_HandOver).
            unopened = ride is not None or conn._handing is not None
            leg = PlayStretch(member.id, member.name, member.account_id,
                              host=source.host if source is not None and not unopened else '',
                              login_id=conn.login_id, carrier_account_id=conn.carrier_account_id,
                              event_id=session.event_id,
                              rode_recording_id=ride.recording_id if ride is not None else None)
            leg.started_at, leg.started_mono = datetime.utcnow(), now
            leg.skipped, session._skips = session._skips, []
            # Then the play is on no connection of its own: time watched, and no time on the
            # account (section 7).
            session._phase = (conn, None if unopened else member.account_id, now)
            if not conn._aboard:
                conn._counted_to = now
            conn._aboard[session.id] = (session, now)
            conn._watched = conn._watched or not session.preview
            session._leg = leg
            session.stretches.append(leg)
            # The clean-play credit is the connection's ffmpeg's, earned once.
            session._stretch = session._stretch_end = None
            resume_at = 0.0 if opened else session.clock.resume_at()
            session.ring.mark()
            session.clock.new_source(conn.ring)
            conn.ring.join(session, resume_at)
        elif opened:
            session._cut, conn._cut = session._cut or conn._cut, None
        closing = not ok and _claim_close_locked(conn)
    if closing:
        _close_connection(conn)
    if not ok:
        if session.preempted and session.live:
            _finish(session, REASON_PREEMPTED)
            raise FeedRefused(REASON_TEXT[REASON_PREEMPTED], 409)
        raise FeedRefused(session.reason_text() or f'"{member.name}" ended as the play came to it', 409)
    if ride is not None:
        _note_once(session, f'Played "{member.name}" from the recording "{ride.name}", which was '
                            f'already receiving it, and used no connection of its own.')
    _tell_cut(session, moved=True)
    _describe_leg(leg)


# ── Riding a recording (dev/docs/DESIGN-shared-connection.md 7, 8) ────────────────────────
#
# A channel a recording is capturing is already being received, so a play of it reads the
# recording's segment file as it is written: a shared connection whose bytes come from a
# plain read in a thread of the relay's, with no ffmpeg, no seat and no live checks of its
# own. The capture cannot wait on it: the file is opened read-only, there is no pipe between
# the two, and the recorder's process is never asked anything (its `returncode` is read,
# never poll()). The one thing of the recorder's this touches is its registry of live
# states, through capture_readers.writing(): a dictionary lookup under a lock the recorder
# only ever holds for a dictionary operation. What the recorder's side knows (which segment
# it is writing, the stall marks, when readers give way) is app/capture_readers.py's, shared
# with the website's follower; this side only asks.

#: How long the file reader waits at the end of what is written before it looks again.
RIDE_POLL_SECONDS = 0.05
#: How much it reads at once: the capture writes in blocks of this size.
RIDE_READ = 256 * 1024
#: How much of a later segment's start it will hold while it looks for the first timestamp.
_RIDE_PROBE_MAX = 4 * 1024 * 1024


class _Capture(NamedTuple):
    """A recording capturing a provider channel row right now, whose file a play may read."""
    recording_id: int
    name: str
    state: object
    segment_number: int
    path: str
    carrier_account_id: Optional[int]
    login_id: Optional[int]
    # The IPTV output login that made it from a TV, None for any other recording.
    made_by_login_id: Optional[int]


@dataclass(eq=False)
class _Ride:
    """One segment file a riding connection is reading: the recording, the recorder's live
    state and the segment number the reader joined on (capture_readers.moved_on() compares
    both), and the reader's thread. A new segment gets a new _Ride, so a reader that outlived
    its segment is told apart from the next one's (_take_chunk)."""
    recording_id: int
    name: str
    state: object = field(repr=False)
    segment_number: int = 0
    path: str = ''
    # What capture_readers knows the reader as: its connection's id.
    key: str = ''
    # The IPTV output login that made the recording from a TV, None for any other: a play of
    # that login on this connection is watching its own recording (_LoginRoom.claim).
    made_by_login_id: Optional[int] = None
    # How long its plays wait for the recording's next segment after the first stall.
    patience: float = 60.0
    stop: threading.Event = field(default_factory=threading.Event, repr=False)
    # Set when the recorder has left the segment: the reader reads to its end and stops.
    drain: threading.Event = field(default_factory=threading.Event, repr=False)
    thread: Optional[threading.Thread] = field(default=None, repr=False)
    # Listed in capture_readers as reading `segment_number`.
    reading: bool = False
    # The first stall took the reader off this segment; it picks up on the next.
    dropped: bool = False
    # Since when the recording has not been writing what this reads, None while it is.
    waiting_since: Optional[float] = None
    error: str = ''


def _capturing(channel_ids=None) -> dict:
    """{provider channel row id: _Capture} for the rows a recording is capturing right now and
    a play may read: IN_PROGRESS with its ffmpeg running, the segment the recorder says it is
    writing open on that same row, and taking readers on that segment by the give-way rule. A
    paused or retrying recording is not here: a play that tunes in then goes the ordinary way.

    The one answer to "is a recording receiving this channel", for the picks (receiving(),
    _viewer_standing()), the login's stream count and the connection that reads the file
    (_open_ride()). One small query and memory. {} outside an app context, and when the
    database cannot be read: a play then asks for a connection of its own, as it would have."""
    from flask import has_app_context
    if not has_app_context():
        return {}
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .database import REC_STATUS_IN_PROGRESS, Recording, RecordingSegment
    query = (db.session.query(Recording.id, Recording.channel_id, Recording.program_title,
                              Recording.name, Recording.made_by_login_id,
                              RecordingSegment.segment_number, RecordingSegment.file_path,
                              RecordingSegment.carrier_account_id, RecordingSegment.login_id)
             .join(RecordingSegment, RecordingSegment.recording_id == Recording.id)
             .filter(Recording.status == REC_STATUS_IN_PROGRESS, Recording.channel_id.isnot(None),
                     RecordingSegment.ended_at.is_(None),
                     RecordingSegment.channel_id == Recording.channel_id))
    if channel_ids is not None:
        query = query.filter(Recording.channel_id.in_(list(channel_ids)))
    try:
        rows = query.order_by(Recording.id).all()
    except SQLAlchemyError as exc:
        db.session.rollback()
        log.warning('IPTV output: could not read which channels are being recorded, so no play '
                    'reads a recording\'s file this time: %s', mask_creds_in_text(str(exc)))
        return {}
    out = {}
    for (recording_id, channel_id, title, name, made_by, segment_number, path, carrier_account_id,
         login_id) in rows:
        if channel_id in out or not path:
            continue        # two recordings of one channel: the older one is read
        writing = capture_readers.writing(recording_id)
        if writing is None or writing[1] != segment_number:
            continue
        state = writing[0]
        if not capture_readers.open_to_readers(recording_id, segment_number):
            continue
        proc = state.process
        # returncode, never poll(): the recorder's own watchdog is the one that asks the
        # process, and this reads what it found.
        if proc is None or proc.returncode is not None:
            continue
        out[channel_id] = _Capture(recording_id, title or name or f'#{recording_id}', state,
                                   segment_number, path, carrier_account_id, login_id, made_by)
    return out


def recorded_rows() -> frozenset:
    """The provider channel rows a play could read from a recording right now."""
    return frozenset(_capturing())


def _open_ride(session: RelaySession, member, carriers) -> Optional[RelaySession]:
    """Open a connection that reads the recording capturing `member`, with `session` holding a
    place on it: registered, its reader started and what a late joiner starts from already in
    its buffer. None when no recording is capturing the channel, the play may not come from
    the account carrying it, another connection came up meanwhile, or the file could not be
    read: the caller then goes on as if there were no recording, and the same file is not
    tried again for this play."""
    from flask import has_app_context
    from .config import load_config
    app = session.app
    if has_app_context():
        capture = _capturing([member.id]).get(member.id)
    elif app is not None:
        with app.app_context():
            capture = _capturing([member.id]).get(member.id)
    else:
        return None
    if capture is None or session._no_ride == (capture.recording_id, capture.segment_number):
        return None
    if (carriers is not None and capture.carrier_account_id is not None
            and capture.carrier_account_id not in carriers):
        return None
    cfg = load_config()
    with _lock:
        if _joinable_locked(member) is not None or not session.live or session._finishing:
            return None
        conn = _new_ride_locked(session, member, capture, cfg)
        # The place is the opener's from the start, as on a connection it opens with a seat:
        # another play that asked to join and left again cannot close it under its start.
        old, session._joining = session._joining, conn
        if old is not None:
            old._pending.discard(session.id)
        conn._pending.add(session.id)
        left = old if _claim_close_locked(old) else None
    _close_connection(left)
    ok = False
    try:
        ok = _start_ride(conn)
    finally:
        if not ok:
            session._no_ride = (capture.recording_id, capture.segment_number)
            log.warning('Viewer %s: recording %d is capturing "%s" but its file could not be '
                        'read (%s), so the play asks for a connection of its own', session.id,
                        capture.recording_id, member.name, conn.ride.error or 'the read failed')
            with _lock:
                conn._pending.discard(session.id)
                if session._joining is conn:
                    session._joining = None
            _finish(conn, REASON_LAUNCH_FAILED, detail=conn.ride.error)
        conn._started.set()
    return conn if ok else None


def _new_ride_locked(session: RelaySession, member, capture: _Capture, cfg: dict) -> RelaySession:
    """A connection for `member` that reads `capture`'s file, registered, its reader not
    started yet. Its timestamps are the file's own: every play that joins it, the one opening
    it included, has its own carried on (_FanRing.join). Caller holds _lock."""
    fcfg = feed_config(cfg)
    limits = _session_limits(cfg, fcfg)
    limits['max_seconds'] = float('inf')     # a play's own length is checked on the play
    conn = RelaySession(
        id=secrets.token_urlsafe(12), feed_id=session.feed_id,
        label=f'the connection for "{member.name}", read from the recording "{capture.name}"',
        client='', group_id=None, channel_id=member.id, channel_name=member.name,
        account_id=member.account_id,
        ring=_FanRing(int(fcfg.get('buffer_mb') or 64) * 1024 * 1024, limits['reserve_seconds']),
        **limits, started_mono=time.monotonic(), app=session.app, internal=True)
    watchdog = cfg.get('watchdog') or {}
    conn.ride = _Ride(capture.recording_id, capture.name, capture.state, capture.segment_number,
                      capture.path, key=conn.id, made_by_login_id=capture.made_by_login_id,
                      patience=float(watchdog.get('restart_delay_seconds') or 0) + conn.stall_timeout)
    conn.carrier_account_id = capture.carrier_account_id or member.account_id
    conn.login_id = capture.login_id
    conn.account_name = member.account.name if member.account else f'account {member.account_id}'
    _internal[conn.id] = conn
    _connections[member.id] = conn
    return conn


def _start_ride(conn: RelaySession, ride: Optional[_Ride] = None) -> bool:
    """Join the recording's readers, put the end of what is written into the connection's
    buffer and start the reader. False, with `ride.error` saying why, when the give-way rule
    refuses a reader or the file cannot be read: nothing of the start is left (no reader
    listed, no file open) and the caller ends the connection.

    `ride` is for a connection that had an ffmpeg of its own until now (_take_up): it becomes
    the connection's only once its reader has started, so the reaper never follows a ride
    that did not start.

    The stretch read first is what a late joiner starts from (_FanRing.join): each piece is
    given the time it would have arrived had the connection been reading all along, worked
    out from the stream's own timestamps, so the first play starts on a keyframe its reserve
    behind the end of the file and is sent the rest at the pace it was captured."""
    ride = ride or conn.ride
    refused = capture_readers.join(ride.recording_id, ride.key, ride.segment_number)
    if refused:
        ride.error = refused
        return False
    fh, started = None, False
    try:
        conn.clock.new_source(ride)
        fh = open(ride.path, 'rb', buffering=0)
        size = os.fstat(fh.fileno()).st_size
        start = max(0, size - conn.ring.window.capacity)
        start -= start % TS_PACKET
        fh.seek(start)
        pieces, left = [], size - start
        while left > 0:
            chunk = fh.read(min(READ_CHUNK, left))
            if not chunk:
                break
            left -= len(chunk)
            conn.clock.feed(chunk, ride)
            pieces.append((chunk, conn.clock.end))
        if start and conn.clock.source_seconds() is None:
            # From the middle of a file that holds no timestamp this can read: not a stream
            # a joiner's own timestamps could be carried on from.
            ride.error = 'no timestamps could be read from the end of the recording\'s file'
            return False
        now = time.monotonic()
        end = conn.clock.end
        conn.ring.origin = next((at for _chunk, at in pieces if at), MPEGTS_FIRST_TS_SECONDS)
        for chunk, at in pieces:
            conn.ring.append(chunk, now - max(0.0, end - at) if at else now, at=at)
        read = sum(len(chunk) for chunk, _at in pieces)
        thread = threading.Thread(target=_ride_loop, args=(conn, ride, fh, None), daemon=True,
                                  name=f'relay-ride-{conn.id}')
        with _lock:
            started = _open_locked(conn)
            if started:
                # Started under the lock, as _adopt() starts an ffmpeg's reader: a reader
                # _finish() can read is one it can join. Named first, since the reader drops
                # what it reads for a connection that is on another source (_take_chunk).
                was = conn.ride
                conn.ride = ride
                _judge_ride_locked(conn, ride)
                ride.reading = True
                try:
                    thread.start()
                except RuntimeError:
                    conn.ride, conn._judged_proc, ride.reading = was, None, False
                    raise
                ride.thread = conn.reader = thread
                conn.launched_mono = conn.last_data_mono = now
                conn.bytes_in = read
                if read:
                    conn.state = STATE_STREAMING
        if not started:
            ride.error = 'the connection ended as it was starting'
            return False
    except (OSError, RuntimeError) as exc:      # RuntimeError: no thread could be started
        started = False
        ride.error = mask_creds_in_text(str(exc))
        return False
    finally:
        if not started:
            # What was read of the file was sent to nobody, so the clock goes back to what was:
            # the next source carries on from there, and this file's timestamps are its own.
            conn.clock.rewind()
            # Whatever stopped it: the reader's place among the recording's readers is given
            # back here, since the connection's own end never knew it had one.
            capture_readers.leave(ride.recording_id, ride.key)
            if fh is not None:
                fh.close()
    log.info('Viewer %s: reading "%s" from recording %d\'s segment %d as it is written (%s of it '
             'to start from); no provider connection is opened', conn.id, conn.channel_name,
             ride.recording_id, ride.segment_number, fmt_bytes(read))
    return True


def _ride_loop(conn: RelaySession, ride: _Ride, fh, carry_on_from: Optional[float]) -> None:
    """Read a recording's segment file into `conn`'s buffer as the recorder writes it, until
    told to stop, or to its end once the recorder has left it (`ride.drain`). A plain read of
    a file opened read-only: nothing here can make the capture wait.

    `carry_on_from` is where the connection's timestamps stood when this segment took over
    (None for the first file a connection reads): a segment starts its own timestamps again,
    so each chunk has them moved to carry on, by the same rewrite a play joining late gets
    (proc_utils.shift_timestamps())."""
    shift = 0.0 if carry_on_from is None else None
    held = b''
    try:
        while not ride.stop.is_set():
            try:
                chunk = fh.read(RIDE_READ)
            except (OSError, ValueError) as exc:
                ride.error = mask_creds_in_text(str(exc))
                return
            if not chunk:
                if ride.drain.is_set():
                    return
                ride.stop.wait(RIDE_POLL_SECONDS)
                continue
            if shift == 0.0:
                _take_chunk(conn, ride, chunk, time.monotonic())
                continue
            # Whole packets only from here: the rewrite needs them.
            data = held + chunk
            whole = len(data) - len(data) % TS_PACKET
            data, held = data[:whole], data[whole:]
            if shift is None:
                first = first_timestamp(data)
                if first is None and len(data) < _RIDE_PROBE_MAX:
                    held = data + held
                    continue
                # A file with no timestamp to read goes out as it is, as a stream the relay
                # cannot read always has.
                shift = carry_on_from - first if first is not None else 0.0
                if abs(shift) < 0.001:
                    shift = 0.0
            if data:
                _take_chunk(conn, ride, shift_timestamps(data, shift) if shift else data,
                            time.monotonic())
    except Exception:                            # noqa: BLE001 - said, or its plays wait on nothing
        # A reader that ended without a word leaves its plays on a file nobody reads: the
        # recording is fine, so nothing else would say so. _check_ride() moves them on.
        log.exception('Viewer %s: reading recording %d\'s file failed', conn.id, ride.recording_id)
        ride.error = 'ChannelBin hit an error of its own reading it. The log has it'
    finally:
        try:
            fh.close()
        except OSError:
            pass    # nothing of the relay's depends on the close


def _judge_ride_locked(conn: RelaySession, ride: _Ride) -> None:
    """Watch what is read of `ride`'s file for the offline clip, as an ffmpeg's bytes are watched
    (_judge_arrival()). It only holds: the recorder's own verdict is what ends the segment, and
    _next_segment() or the end of the ride then drops what was held. The reaper does not let a quiet
    one go by the clock, as it does an ffmpeg's: a clip is quiet once it is read, and the recorder
    can take longer than a hold lasts to start its next segment. Caller holds _lock."""
    conn._judged_proc = ride if conn.placeholder_ratio > 0 else None
    conn._arrival, conn._held_since = ArrivalMeter(), None


def _stop_ride_reader(ride: _Ride, drain: bool = False) -> None:
    """Stop `ride`'s reader and wait for it: at once, or with `drain` once it has read the
    file to its end, for a segment the recorder has finished writing."""
    (ride.drain if drain else ride.stop).set()
    thread = ride.thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    ride.stop.set()
    if ride.reading:
        ride.reading = False
        capture_readers.leave(ride.recording_id, ride.key)


#: _recording_status()'s answer when the read failed: neither over nor capturing, asked again.
REC_STATUS_UNREAD = 'unread'


def _recording_status(app, recording_id: int) -> Optional[str]:
    """A recording's status, or None when its row is gone or could not be read."""
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .database import Recording
    try:
        with app.app_context():
            return db.session.query(Recording.status).filter(Recording.id == recording_id).scalar()
    except SQLAlchemyError as exc:
        log.warning('Recording %d: its status could not be read for the play reading its file; '
                    'asked again in a moment: %s', recording_id, exc)
        return REC_STATUS_UNREAD



def _check_ride(conn: RelaySession, now: float) -> None:
    """The reaper's turn for a connection that reads a recording (section 8.2). It runs none
    of the live checks: the recorder judges that stream, and this only follows what the
    recorder did. The recording started another segment: the reader goes with it. It moved to
    another channel, or ended: the connection has lost its bytes and its plays go on by
    themselves (_ride_lost, _ride_over). Its stream stalled: the reader is dropped until the
    next segment, and a second stall within ten minutes ends every reader (capture_readers).
    It is paused, retrying or between segments: the plays wait as long as a stalled channel is
    waited for, then walk on. A branch here names every answer."""
    from .database import (REC_STATUS_ABORTED, REC_STATUS_ANALYZING, REC_STATUS_COMPLETED,
                           REC_STATUS_CONCATENATING, REC_STATUS_CONVERTING, REC_STATUS_FAILED,
                           REC_STATUS_SCHEDULED, WINDOW_OPEN_STATUSES)
    ride = conn.ride
    if ride is None or not conn._started.is_set():
        return
    with _lock:
        if not conn.live or conn._finishing or conn._closing:
            return
    recording_id, name = ride.recording_id, ride.name
    said = capture_readers.verdict(recording_id, conn.id) if ride.reading else None
    if said == capture_readers.ENDED:
        _ride_lost(conn, REASON_RECORDING_FIRST,
                   f'The stream of the recording "{name}" stalled twice within '
                   f'{capture_readers.SECOND_STALL_SECONDS / 60:.0f} minutes while it was being watched.')
        return
    if said == capture_readers.DROPPED:
        _stop_ride_reader(ride)
        ride.dropped = True
        ride.waiting_since = ride.waiting_since or now
        log.warning('Viewer %s: the stream of recording %d stalled while "%s" was being played '
                    'from its file, so the play stopped reading it until the recording\'s next '
                    'segment', conn.id, recording_id, conn.channel_name)
    elif said is not None:
        raise ValueError(f'unknown give-way verdict {said!r}')
    if ride.error:
        _ride_lost(conn, REASON_RECORDING_QUIET,
                   f'The file of the recording "{name}" could not be read: {ride.error}')
        return
    moved = capture_readers.moved_on(recording_id, ride.state, ride.segment_number)
    if moved is None:
        proc = ride.state.process
        if proc is not None and proc.returncode is None and not ride.dropped:
            ride.waiting_since = None
        elif ride.waiting_since is None:
            ride.waiting_since = now
    else:
        what, segment_number = moved
        state = ride.state
        if what == capture_readers.CAPTURE_STOPPED:
            writing = capture_readers.writing(recording_id)
            if writing is not None:
                # The recorder has a new live state for it: read on from what that one writes.
                state, segment_number = writing
            else:
                status = _recording_status(conn.app, recording_id)
                if status in WINDOW_OPEN_STATUSES or status == REC_STATUS_UNREAD:
                    # Still its window, with nothing being written: paused, retrying, between
                    # two live states, or not known this turn. Its plays wait.
                    if ride.waiting_since is None:
                        ride.waiting_since = now
                    segment_number = None
                elif status is None or status in (
                        REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
                        REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED,
                        # Put back on the schedule (a Retry): this capture is over all the same.
                        REC_STATUS_SCHEDULED):
                    # Its capture is over, or its row is gone.
                    _ride_over(conn, ride)
                    return
                else:
                    raise ValueError(f'unknown recording status {status!r}')
        elif what != capture_readers.SEGMENT_CHANGED:
            raise ValueError(f'unknown capture move {what!r}')
        if segment_number is not None and _next_segment(conn, ride, state, segment_number, now):
            return
    waited = now - ride.waiting_since if ride.waiting_since is not None else 0.0
    if waited > (ride.patience if ride.dropped else conn.stall_timeout):
        _ride_lost(conn, REASON_RECORDING_QUIET,
                   f'The recording "{name}" had not been receiving "{conn.channel_name}" for '
                   f'{waited:.0f}s.')


def _next_segment(conn: RelaySession, ride: _Ride, state, segment_number: int, now: float) -> bool:
    """The recording is writing `segment_number` now: finish the file being read and read on
    from the new one, its timestamps carried on. True when that is settled, either way: the
    reader is on the new segment, or the connection ended because the recording is on another
    channel now or takes no readers. False to ask again at the next turn (the new file is not
    there yet, on this channel or the one it moved to), with the plays waiting meanwhile."""
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .database import RecordingSegment
    _stop_ride_reader(ride, drain=not ride.dropped)
    if ride.waiting_since is None:
        ride.waiting_since = now
    try:
        with conn.app.app_context():
            row = (db.session.query(RecordingSegment.file_path, RecordingSegment.channel_id)
                   .filter(RecordingSegment.recording_id == ride.recording_id,
                           RecordingSegment.segment_number == segment_number).first())
            # On another channel now: its plays may want to follow it there, and can only once
            # that file is being written. The recorder moves its segment on before it starts
            # the ffmpeg, and a play that walks in between finds the new channel's connection
            # taken by the recording and nothing to read.
            capture = (_capturing([row.channel_id]).get(row.channel_id)
                       if row is not None and row.channel_id != conn.channel_id else None)
    except SQLAlchemyError as exc:
        log.warning('Viewer %s: could not read segment %d of recording %d to read on from it; '
                    'asked again in a moment: %s', conn.id, segment_number, ride.recording_id, exc)
        return False
    if row is None:
        return False
    path, channel_id = row
    if channel_id != conn.channel_id:
        if capture is None or not os.path.exists(capture.path):
            return False        # asked again next turn, for the stall timeout at most
        _ride_lost(conn, REASON_RECORDING_LEFT,
                   f'The recording "{ride.name}" moved to another channel.')
        return True
    refused = capture_readers.join(ride.recording_id, conn.id, segment_number)
    if refused:
        if capture_readers.closed(ride.recording_id):
            _ride_lost(conn, REASON_RECORDING_FIRST,
                       f'The stream of the recording "{ride.name}" stalled twice within '
                       f'{capture_readers.SECOND_STALL_SECONDS / 60:.0f} minutes while it was being watched.')
            return True
        return False        # this segment has stalled already: wait for the one after
    try:
        fh = open(path, 'rb', buffering=0)
    except OSError:
        capture_readers.leave(ride.recording_id, conn.id)
        return False
    new = _Ride(ride.recording_id, ride.name, state, segment_number, path, key=ride.key,
                made_by_login_id=ride.made_by_login_id, patience=ride.patience, reading=True)
    with _lock:
        ok = _open_locked(conn) and conn.ride is ride
        if ok:
            # The file ended while its tail was arriving as the offline clip does.
            _drop_held_locked(conn)
            carry_on_from = conn.clock.resume_at()
            conn.ride = new
            _judge_ride_locked(conn, new)
            # Between the two files, so a play joining from here starts on the new one.
            conn.ring.mark()
            conn.clock.new_source(new)
            conn.ring.origin = carry_on_from
            new.thread = conn.reader = threading.Thread(
                target=_ride_loop, args=(conn, new, fh, carry_on_from), daemon=True,
                name=f'relay-ride-{conn.id}')
            new.thread.start()
    if not ok:
        fh.close()
        capture_readers.leave(ride.recording_id, conn.id)
        return True
    log.info('Viewer %s: recording %d started segment %d; "%s" is read on from it', conn.id,
             ride.recording_id, segment_number, conn.channel_name)
    return True


def _ride_lost(conn: RelaySession, reason: str, detail: str) -> None:
    """The recording no longer gives `conn` its channel: the connection ends and each play on
    it goes where its own play would go, as when a channel dies (_connection_died), with a
    reason that names the recording and scores nothing: the recorder has judged the stream.
    A play that was watching its own login's recording, and would be one stream too many for
    the login once it is a play of its own, ends here instead of moving (_end_riders_over)."""
    if reason not in RIDE_ENDS:
        raise ValueError(f'{reason!r} is not how a play leaves a recording it was reading')
    ride = conn.ride
    if ride is not None:
        _end_riders_over(conn, ride, reason, detail)
    _connection_died(conn, reason, detail)


def _end_riders_over(conn: RelaySession, ride: _Ride, reason: str, detail: str) -> None:
    """End the plays on `conn` that their login's stream limit has no room for once they stop
    reading its recording. A play of the login that made the recording added nothing to the
    login's streams while it read the file (section 7); as a play of its own, on another
    channel or on a connection of its own, it is a stream, beside the recording for as long as
    that is still in its window. The newest give way first, as when a recording starts
    (_give_way_to_recordings). A count that cannot be read ends nobody."""
    from sqlalchemy.exc import SQLAlchemyError
    login_id = ride.made_by_login_id
    if login_id is None or conn.app is None:
        return
    mine = sorted((p for p in plays_on(conn) if p.feed_login_id == login_id and not p.preview),
                  key=lambda p: p.started_mono)
    if not mine:
        return
    from . import db
    from .database import OutputFeedLogin
    try:
        with conn.app.app_context():
            recording = login_recordings(login_id)
            most = (db.session.query(OutputFeedLogin.max_streams)
                    .filter(OutputFeedLogin.id == login_id).scalar())
    except SQLAlchemyError as exc:
        log.warning('IPTV output: could not read login %d\'s streams as its recording %d stopped '
                    'giving its plays their channel, so none is ended for the limit: %s', login_id,
                    ride.recording_id, mask_creds_in_text(str(exc)))
        return
    most = max(1, int(most or 1))
    own = {rec.id for rec in recording}
    with _lock:
        others = [s for s in _login_plays_locked(login_id)
                  if s not in mine and not _rides_one_of(s, own)]
    room = max(0, most - len(recording) - len(others))
    for play in mine[room:]:
        _finish(play, reason, detail=(
            f'{detail} Its login plays {counted(most, "stream")} at a time'
            + (', and its recording is one of them' if ride.recording_id in own else '')
            + ', so this play ended.'))


def _ride_over(conn: RelaySession, ride: _Ride) -> None:
    """The recording `conn` was reading has finished. The connection carries on with an
    ffmpeg of its own when a connection is free on the channel's account, the one the
    recording just gave up included: the plays on it stay where they are and see a break like
    any change of source. With none free, each walks on by itself (_ride_lost). On the reaper's
    thread, which waits out SETTLE_SECONDS first where the account is at its limit, as a
    failover does (_settle): the provider may still be counting the recording's connection.

    Whatever goes wrong, the connection is not left live with nothing feeding it: its plays
    would never be reaped (the guard every other way off a channel keeps)."""
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .config import load_config
    from .database import Channel
    _stop_ride_reader(ride, drain=True)
    capture_readers.recording_ended(ride.recording_id)
    name, account_id = ride.name, conn.account_id
    ended = f'The recording "{name}" finished'
    if _ride_on_next(conn, ride):
        return
    # The recording is no stream of its login's any more, so each play that was watching it
    # is one now: any the login has no room for end here.
    _end_riders_over(conn, ride, REASON_RECORDING_ENDED, f'{ended}.')
    plays = plays_on(conn)
    if not plays:
        # Nobody is on it. It closes here unless a play is on its way to it, which then gets
        # the connection opened below.
        with _lock:
            closing = _claim_close_locked(conn)
        if closing:
            _close_connection(conn)
    if not conn.live or conn._finishing or conn._closing:
        return
    allowed = None
    for play in plays:
        own = _carriers(play)
        if own is not None:
            allowed = own if allowed is None else allowed & own
    why, member, opened, seated = 'no connection was free for a play of its own', None, False, False
    try:
        with conn.app.app_context():
            cfg = load_config()
            member = db.session.get(Channel, conn.channel_id)
            if member is None:
                why = 'the channel is gone'
            elif connlim.try_acquire(account_id, 'viewer', conn.id, allowed):
                seated = True
                conn._left = (_login_pool(account_id), time.monotonic())
                _settle(conn, member)
                with _lock:
                    if conn.ride is ride:
                        conn.ride = None
                        conn.label = f'the connection for "{member.name}"'
                _launch(conn, member, cfg, first=False)
                opened = True
                _own_connection_now(conn, member, name)
    except FeedRefused as exc:
        why = f'its own connection could not start: {exc.message}'
    except SQLAlchemyError as exc:
        why = f'the channel could not be read: {mask_creds_in_text(str(exc))}'
    except Exception:                                   # noqa: BLE001 - never a connection left unfed
        log.exception('Viewer %s: giving "%s" a connection of its own after recording %d finished '
                      'failed', conn.id, conn.channel_name, ride.recording_id)
        why = 'ChannelBin hit an error of its own starting one. The log has it'
    if opened:
        return
    if seated:
        # Whatever stopped the start, the seat taken for it is given back.
        connlim.release(account_id, 'viewer', conn.id)
    with _lock:
        if conn.ride is None and conn.live and not conn._finishing:
            # Back as it was for its end: a reader that has stopped, and plays to move on.
            conn.ride = ride
    _ride_lost(conn, REASON_RECORDING_ENDED, f'{ended}, and {why}.')


def _ride_on_next(conn: RelaySession, ride: _Ride) -> bool:
    """The recording `conn` was reading finished: read on from another recording that is
    capturing the same channel, when there is one (two back to back, section 9). Asked before
    a seat is: it needs none. True when the plays are on that recording's file; False, with
    the connection as it was, when there is no such recording, a play on the connection may
    not come from its account, or its file could not be read."""
    if conn.app is None or not plays_on(conn):
        return False
    taken = False
    try:
        with conn.app.app_context():
            capture = _capturing([conn.channel_id]).get(conn.channel_id)
            if (capture is None or capture.recording_id == ride.recording_id
                    or _barred_from(conn, capture)):
                return False
            # Marked as being handed over for as long as it has neither file nor ffmpeg: a
            # recording that takes a seat on the account meanwhile finds nothing of its to
            # cut (preempt_for_account), as it found nothing while the connection read a file.
            handing = _HandOver(capture.recording_id, conn.account_id, time.monotonic(), awaited=False)
            with _lock:
                if conn.ride is not ride or not _open_locked(conn):
                    return False
                conn.ride = None
                conn._handing = handing
            try:
                taken = _take_up(
                    conn, capture,
                    f'The recording "{ride.name}" finished and the recording "{capture.name}" was '
                    f'receiving "{conn.channel_name}" too, so this carried on from that one.',
                    left=REASON_RECORDING_DONE)
            finally:
                with _lock:
                    if conn._handing is handing:
                        conn._handing = None
                    if not taken and conn.ride is None and conn.live and not conn._finishing:
                        conn.ride = ride
    except Exception:                                   # noqa: BLE001 - the seat is asked next
        log.exception('Viewer %s: reading "%s" on from another recording after recording %d '
                      'finished failed', conn.id, conn.channel_name, ride.recording_id)
        return False
    return taken


def _own_connection_now(conn: RelaySession, member, recording_name: str) -> None:
    """`conn` has just gone from a recording's file to an ffmpeg of its own: each play on it
    closes the stretch it rode and opens one on the connection, which is time on the account
    from here, and says so once."""
    now = time.monotonic()
    legs = []
    with _lock:
        source = conn._leg
        # The ffmpeg starting now earns its own credit, by who is on it from here.
        conn._watched = False
        for session in conn.ring.viewers():
            if session.conn is not conn or not session.live or session._finishing:
                continue
            conn._watched = conn._watched or not session.preview
            _claim_stretch_end(session, REASON_RECORDING_DONE)
            _close_phase_locked(session)
            session.carrier_account_id = conn.carrier_account_id
            session.login_id, session.host_login_id = conn.login_id, conn.host_login_id
            session.pace_realtime = conn.pace_realtime
            leg = PlayStretch(member.id, member.name, member.account_id,
                              host=source.host if source is not None else '',
                              login_id=conn.login_id, carrier_account_id=conn.carrier_account_id,
                              event_id=session.event_id)
            leg.started_at, leg.started_mono = datetime.utcnow(), now
            session._phase = (conn, member.account_id, now)
            if not conn._aboard:
                conn._counted_to = now
            conn._aboard[session.id] = (session, now)
            session._leg = leg
            session.stretches.append(leg)
            legs.append((session, leg))
    sentence = (f'The recording "{recording_name}" finished, so "{member.name}" carried on with a '
                f'connection of its own.')
    for session, leg in legs:
        _note_once(session, sentence)
        _describe_leg(leg)
    log.info('Viewer %s: recording "%s" finished; "%s" carries on with a connection of its own '
             'for the %s on it', conn.id, recording_name, member.name, counted(len(legs), 'play'))


def _carried_elsewhere(session: RelaySession, member, carriers) -> str:
    """Why `session` cannot play `member` now although its account may have a connection free, as
    a sentence, or '': the channel is being received already, through an account the play may not
    play from (`carriers`), and one channel has one connection. A walk passes it over like a full
    account and goes on to the next."""
    if session.internal or carriers is None:
        return ''
    with _lock:
        conn = _joinable_locked(member)
        carrier = conn.carrier_account_id if conn is not None else None
    if carrier is None or carrier in carriers:
        return ''
    return f'"{member.name}" is being received through an account this play is not allowed to play from.'


def _take_seat(session: RelaySession, member, first: bool, deadline: float = 0.0) -> bool:
    """A seat for `member`'s account: a fresh one on the first play, the seat already held
    on a failover within the account, or that seat moved across accounts in one step
    (connection_limits.move_seat - never release-then-acquire, which can leave the session
    holding nothing). A first play refused the seat asks again until `deadline` while another
    play of the output is live: that is the channel an IPTV player is changing from, about
    to let its seat go (SWITCH_GRACE_SECONDS), and first ends it when it is this player's own
    and holds the seat needed (_take_over). With no other play the refusal is at once.

    A channel a shared connection is already receiving needs no seat: the play takes a place on
    that connection (_reserve_join), first play or not."""
    carriers = _carriers(session)
    if first:
        # A picture's own plays are not a channel being left: they are who it plays for.
        mine = session.picture.pair.plays if session.picture is not None else ()
        asked = False
        while True:
            # A channel already being received is joined, and needs no seat.
            if _reserve_join(session, member):
                return True
            elsewhere = _carried_elsewhere(session, member, carriers)
            if not elsewhere and connlim.try_acquire(member.account_id, 'viewer', session.id, carriers):
                return True
            # A picture-in-picture picture no play is on any more gives its seat up the moment
            # anything asks (dev/docs/DESIGN-pip-channels.md 9).
            if not elsewhere and _pip_engine().drop_lingering() and connlim.try_acquire(
                    member.account_id, 'viewer', session.id, carriers):
                return True
            if not asked:
                asked = True
                if _take_over(session, member.account_id):
                    continue
            # Any other play, not only one on this account: two accounts can be one login
            # and so one seat (app/account_links.py).
            with _lock:
                leaving = any(s.counted and s is not session and s.id not in mine
                              for s in _sessions.values())
            if not leaving or time.monotonic() >= deadline:
                return False
            # A recording that takes the account meanwhile takes nothing from this play. Off
            # again before the next ask, which may get a seat.
            session._seatless = True
            time.sleep(_SWITCH_POLL)
            session._seatless = False
    if _reserve_join(session, member):
        return True
    if not session.internal and connlim.seat_of('viewer', session.id) is None:
        # A play that was on a connection with others holds no seat to keep or move.
        session._handed_seat = connlim.try_acquire(member.account_id, 'viewer', session.id, carriers)
        return session._handed_seat
    if member.account_id == session.account_id:
        return True
    return connlim.move_seat('viewer', session.id, session.account_id, member.account_id, carriers)


def _launch(session: RelaySession, member, cfg, first: bool = True,
            seat_deadline: float = 0.0, hold: bool = False) -> None:
    """Take the seat and start ffmpeg on `member`, wiring its stdout to the ring through a
    reader thread. Raises FeedRefused; on the first play the session is finished first and
    the refusal alert raised, on a failover the caller decides what the refusal means. With
    `hold`, a first play refused its seat raises _SeatHeld and touches nothing.

    A first play refused its seat on `member` asks every other channel that could play it, in
    rank order, before it is refused or held (dev/changelog/1585): the next one down may be on
    an account with a connection free. Only what this play starts on changes; a recording's
    pick is channel_groups' and is not asked here."""
    from .account_links import host_of, render_held_login
    from .config import load_config
    from .recorder import resolve_capture_pacing

    walked = False
    if first:
        _start_walk(session)
    got = _take_seat(session, member, first, seat_deadline)
    if not got and first:
        _note_skip(session, member.name, _seat_refusal(member, _carriers(session, cfg), session))
    if not got:
        other = _seat_for(session, member, session.event_id, cfg, refused=(member,)) if first else None
        if other is not None:
            busy = member.account.name if member.account else f'account {member.account_id}'
            # The same account can answer yes a moment later, so the account is blamed only
            # when the play really starts on another one.
            why = (f'{busy}, which "{member.name}" is on, had no connection free'
                   if other.account_id != member.account_id
                   else f'no connection was free for "{member.name}" when it was asked')
            _note_once(session, f'Started on "{other.name}": {why}.')
            log.info('Viewer %s: no connection free on account %d for "%s", so %s starts on "%s" '
                     'on account %d', session.id, member.account_id, member.name, session.label,
                     other.name, other.account_id)
            member, walked, got = other, True, True
    if not got:
        if first and hold:
            raise _SeatHeld()
        detail = _seat_refusal(member, _carriers(session, cfg), session)
        if first:
            _finish(session, REASON_LAUNCH_FAILED, detail=detail)
            _refuse(session.feed_id, session.label, detail, 409, 'seat', session.client,
                    alert=not session.preview)
        raise SeatRefused(detail, 409)

    # The account is named and the seat confirmed in one hold of the lock: a recording finds
    # the plays it preempts by account (preempt_for_account), so a seat it stripped before the
    # account was named here would otherwise go unnoticed and the play would relay on a
    # connection it does not hold (dev/docs/BUGS.md 2026-11-15 01:36 PM). A first play is
    # registered under its account before its seat is asked for and needs no second look.
    from .duplicate_streams import row_key
    account_name = member.account.name if member.account else f'account {member.account_id}'
    stream_key = row_key(member)
    # Read ahead of the lock: which accounts share the one the play goes on to.
    pool = _login_pool(member.account_id) if not first and session.fan is None else frozenset()
    with _lock:
        session.channel_id = member.id
        session.channel_name = member.name
        session.account_id = member.account_id
        # Unknown until this member's URL is rendered below; never the last member's.
        session.carrier_account_id = None
        session.stream_key = stream_key
        session.account_name = account_name
        session._played_checked = False
        seated = (first and not walked) or _seated_locked(session)
        # A play that ended before its seat was asked for: its teardown released what it held
        # THEN, so the seat taken or moved above (a first play's, a walk's, a failover's) is
        # one no later stop will release (dev/docs/BUGS.md 2026-12-07).
        ending = not session.live or session._finishing
        # Asked in the hold set_login_accounts() hands a play its new list in: a failover, a
        # move or a game put on that was resolved on the old list ends here, and one named
        # after this hold is the account that call checks (dev/changelog/1765).
        outside = not ending and _outside_own_accounts_locked(session, member.account_id)
        if walked and seated and not ending:
            # A recording that started on the account the play was registered under flagged
            # it while it held no seat there (preempt_for_account matches by account). The
            # seat it holds now is on another account, where nothing has asked for it.
            session.preempted, session.preempted_by = False, None
        cut = session._cut
        if pool and seated and not ending and cut is not None and cut.account_id not in pool:
            # The same for a play that was between channels, on its way to an account nothing
            # has asked for. On the account the recording needs (or one sharing its login) the
            # flag stays: it is what keeps the play from taking the connection back first.
            session.preempted, session.preempted_by = False, None
    if ending:
        # Stopped while its seat was being asked for (shutdown, its row taken off, the player
        # left mid-failover): the stop released what was held before this seat was taken, and
        # the play is neither held nor preempted.
        _let_go(session, member.account_id)
        raise FeedRefused(session.reason_text() or REASON_TEXT[REASON_STOPPED], 409)
    if outside:
        _finish(session, REASON_ACCOUNTS,
                detail=f'its login\'s accounts were changed as the play was moving to "{member.name}"')
        raise FeedRefused(REASON_TEXT[REASON_ACCOUNTS], 409)
    if not seated and first and hold:
        # A recording took the seat the walk found before the play was named on its account:
        # nothing is held, and a sports play waits on the screen as it does for any seat.
        raise _SeatHeld()
    if not seated:
        _finish(session, REASON_PREEMPTED,
                detail=f'a recording took the connection as the play was moving to "{member.name}"')
        raise FeedRefused(REASON_TEXT[REASON_PREEMPTED], 409)
    if not session.internal:
        # A play's channel comes from a shared connection, a play with nobody else on it
        # included: one path (dev/docs/DESIGN-shared-connection.md 3). What follows starts an
        # ffmpeg, for the connection itself and for a picture-in-picture picture.
        _join_or_open(session, member, cfg, first, hold)
        return
    launch_url, session.login_id, session.host_login_id, carrier = render_held_login(
        member.stream_url, member.account_id, 'viewer', session.id)
    with _lock:
        session.carrier_account_id = carrier.account_id
    cfg = cfg or load_config()
    # Asked of the member being launched, never carried over from the play's first one: a
    # failover and a game put on from the waiting screen get that channel's own answer.
    session.pace_realtime, _source = resolve_capture_pacing(cfg, member.pace_realtime, 0)
    with _lock:
        # What the last source still held goes before its timestamps are read: this one carries on
        # from what was sent. A connection leaves a finished recording's file here (_ride_over).
        _drop_held_locked(session)
    cmd = build_relay_cmd(cfg, launch_url, pace_realtime=session.pace_realtime,
                          resume_at=session.clock.resume_at())
    log.info('Viewer %s: launching %s', session.id, mask_creds_in_text(' '.join(cmd)))
    try:
        fd, session.stderr_path = tempfile.mkstemp(prefix='channelbin-relay-', suffix='.stderr')
        os.close(fd)
        session.stderr_channel = member.name
        # stderr to a file, never a pipe (dev/changelog/430); stdout IS a pipe, and the
        # reader thread below is its one continuous drain.
        with open(session.stderr_path, 'wb') as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=err)
    except OSError as exc:
        detail = mask_creds_in_text(str(exc))
        log.error('Viewer %s: could not start ffmpeg: %s', session.id, detail)
        _remove_stderr(session)
        if first:
            _finish(session, REASON_LAUNCH_FAILED, detail=detail)
        raise FeedRefused(f'Could not start ffmpeg: {detail}', 500)

    leg = PlayStretch(member.id, member.name, member.account_id, host=host_of(launch_url) or '',
                      login_id=session.login_id, carrier_account_id=carrier.account_id,
                      event_id=session.event_id)
    reader = _adopt(session, proc, account_id=member.account_id, leg=leg)
    if reader is None:
        # The seat taken above is this play's whatever _finish() released before it.
        connlim.release(member.account_id, 'viewer', session.id)
        if session.preempted:
            _finish(session, REASON_PREEMPTED)
            raise FeedRefused(REASON_TEXT[REASON_PREEMPTED], 409)
        raise FeedRefused(REASON_TEXT[REASON_CLIENT_GONE], 409)
    if session.fan is None:
        _tell_cut(session, moved=True)
    _describe_leg(leg)


def _seat_refusal(member, carriers=None, session: Optional[RelaySession] = None) -> str:
    """Why `member`'s account gave no seat, as a sentence: blocked or unusable, every login it
    streams through belonging to an account outside `carriers` (the accounts the play may come
    from), the channel already received through one of those (_carried_elsewhere, asked for
    `session`), else at its connection limit and what is using it. A refused first play's detail,
    and what a walk that passed the channel over says of it (_note_skip)."""
    from .account_blocks import blocked_reason
    from .account_links import logins_for_account, unusable_reason
    account_name = member.account.name if member.account else f'account {member.account_id}'
    blocked = (unusable_reason(member.account_id, account_name, capital=True)
               or blocked_reason(member.account_id, account_name, capital=True))
    if blocked:
        return f'{blocked}.'
    if carriers is not None:
        # connection_limits._carried()'s rule, so the words and the refusal agree: a login with
        # no home recorded is usable, and then the account was simply full.
        homes = [lg.home_account_id for lg in logins_for_account(member.account_id)]
        if homes and all(home is not None and home not in carriers for home in homes):
            return (f'{account_name} streams through the logins of accounts this play is not '
                    f'allowed to play from.')
    elsewhere = _carried_elsewhere(session, member, carriers) if session is not None else ''
    if elsewhere:
        return elsewhere
    who = connlim.describe_holders(member.account_id)
    return f'{account_name} is at its connection limit' + (f' ({who} is using it)' if who else '') + '.'


def _start_walk(session: RelaySession) -> None:
    """Forget what an earlier walk passed over and never reached a channel with: the stretch the
    walk starting now opens says only what this one passed over."""
    with _lock:
        session._skips = []


def _note_skip(session: RelaySession, name: str, why: str) -> None:
    """Keep that the walk under way passed channel `name` over and why, for the next stretch to
    open (PlayStretch.skipped). Once per channel per walk. `why` is masked on the way in: it is
    stored and shown, and a refusal's words may one day carry a stream address."""
    why = mask_creds_in_text(why)
    with _lock:
        if not any(s['name'] == name for s in session._skips):
            session._skips.append({'name': name, 'why': why})


def _describe_leg(leg: PlayStretch) -> None:
    """Fill in what a stretch just opened needs the database for: its login's name and what its
    channel's guide lists now, else the game a sports play is on. After the ffmpeg was adopted, so
    neither read delays the picture; a read that fails leaves the stretch without them."""
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .database import Channel, EPGEntry, Login
    try:
        login = db.session.get(Login, leg.login_id) if leg.login_id is not None else None
        now = datetime.utcnow()
        # The guide of the stream the stretch plays, whichever account's row carries it.
        stream = (db.session.query(Channel.provider_channel_id)
                  .filter(Channel.id == leg.channel_id).scalar_subquery())
        hit = (db.session.query(EPGEntry.title, EPGEntry.start_time, EPGEntry.stop_time)
               .filter(EPGEntry.provider_channel_id == stream, EPGEntry.start_time <= now,
                       EPGEntry.stop_time > now)
               .order_by(EPGEntry.start_time.desc()).first())
        game = ''
        if hit is None and leg.event_id is not None:
            from .database import SportsEvent
            from .sports_data import event_game_name
            event = db.session.get(SportsEvent, leg.event_id)
            game = event_game_name(event) if event is not None else ''
    except SQLAlchemyError as exc:
        db.session.rollback()
        log.warning('Output feed: what "%s" was showing could not be read: %s', leg.channel_name, exc)
        return
    with _lock:
        leg.login_name = login.name if login is not None else ''
        if hit is not None:
            leg.program, leg.program_start, leg.program_stop = hit[0] or '', hit[1], hit[2]
        else:
            leg.program = game


def _close_phase_locked(session: RelaySession, proc: Optional[subprocess.Popen] = None) -> None:
    """Credit the provider ffmpeg the play is timing to its account, and stop timing it. With
    `proc`, only when that is the ffmpeg being timed: a swapped-out ffmpeg's reader can drain
    after the next one was adopted, and must not close the new one's time. The stretch it opened
    closes with it, on the same seconds. Caller holds _lock."""
    phase = session._phase
    if phase is None or (proc is not None and phase[0] is not proc):
        return
    session._phase = None
    source, account_id, started = phase
    now = time.monotonic()
    seconds = counted = max(0.0, now - started)
    if isinstance(source, RelaySession):
        counted = _count_time_locked(session, source, now)
    if account_id is None:
        # A play reading a recording's file: the recording holds that connection, so the
        # time is watched and none of it counts on the account.
        counted = 0.0
    else:
        session.account_seconds[account_id] = session.account_seconds.get(account_id, 0.0) + counted
    leg, session._leg = session._leg, None
    if leg is not None:
        leg.ended_at = datetime.utcnow()
        leg.seconds = seconds
        leg.account_seconds = counted


def _count_time_locked(session: RelaySession, conn: RelaySession, now: float) -> float:
    """Take `session` off the time running on shared connection `conn`: the seconds it counts on
    the account, and a note on it and on each play still there of how long they shared it.

    A connection's time is counted once however many watched it. The play that has been on it
    longest counts what is not counted yet when it leaves; any other leaving counts nothing, and
    the one left longest after it carries on from there. So what the plays on a connection count
    adds up to the time it had somebody on it. Caller holds _lock."""
    first = next(iter(conn._aboard), None)
    mine = conn._aboard.pop(session.id, None)
    if mine is None:
        return 0.0
    for other, since in conn._aboard.values():
        together = max(0.0, now - max(since, mine[1]))
        for one, two in ((session, other), (other, session)):
            told = one.shared_with.setdefault(
                two.id, {'login': two.feed_login, 'who': two.device_name or two.client, 'seconds': 0.0})
            told['seconds'] += together
    if first != session.id:
        return 0.0
    counted, conn._counted_to = max(0.0, now - conn._counted_to), now
    return counted


#: Plays that were on one connection for less than this are not said to have shared it: a channel
#: change passing through a channel somebody is watching is not watching it together.
SHARED_MIN_SECONDS = 10.0


def _shared_entry(session: RelaySession) -> Optional[str]:
    """OutputFeedPlay.shared_with for an ended play: who it shared a connection with and for how
    many seconds, longest first, or None for a play that had each of its connections to itself. A
    person who left and came back is one, though each time was a play of its own."""
    people = {}
    with _lock:
        for x in session.shared_with.values():
            who = (x['login'], x['who'])
            people[who] = people.get(who, 0.0) + x['seconds']
    told = [{'login': login, 'who': who, 'seconds': int(round(seconds))}
            for (login, who), seconds in people.items() if seconds >= SHARED_MIN_SECONDS]
    return json.dumps(sorted(told, key=lambda x: -x['seconds'])) if told else None


def _adopt(session: RelaySession, proc: subprocess.Popen,
           account_id: Optional[int] = None, leg: Optional[PlayStretch] = None) -> Optional[threading.Thread]:
    """Make a just-started ffmpeg the session's and start its reader, or kill it and return
    None. The session may have ended while ffmpeg was launching: a recording took the seat, or
    the IPTV player closed the response and _finish() is tearing down or has torn down. A
    session _finish() has claimed is still live until its teardown is done, so the claim is
    what is tested: an ffmpeg adopted after _finish() read the session's process would be one
    nothing ever kills (dev/docs/BUGS.md 2026-11-13).

    `account_id` is the account a provider ffmpeg plays from, and its run is timed against it;
    ChannelBin's own clip passes None and is timed against nothing."""
    reader = threading.Thread(target=_read_loop, args=(session, proc), daemon=True,
                              name=f'relay-{session.id}')
    with _lock:
        adopt = session.live and not session._finishing and not session.preempted
        if adopt:
            session.proc = proc
            session.reader = reader
            session.launched_mono = time.monotonic()
            session.slow_delivery = SlowDeliveryCheck(session.slow_ratio, session.slow_window)
            session.fast_delivery = FastDeliveryCheck(session.fast_ratio, session.fast_window)
            session.video = VideoArrivalMonitor(session.stall_timeout)
            session.no_picture, session._no_picture_held = '', None
            session.bytes_in = 0
            session.slow_read_mono = 0.0
            # A provider's channel is watched for the offline clip from its first byte to its
            # last; ChannelBin's own pictures and a combined picture are not a provider's feed, and
            # a picture-in-picture picture's bytes go to a decoder through its own buffer
            # (pip_engine.PictureBuffer), which has no hold: its clip is still left at the
            # exit, and shows as that picture's pane until then.
            judged = (account_id is not None and session.combined is None
                      and session.placeholder_ratio > 0 and isinstance(session.ring, Ring))
            # A source still held when the play leaves it never got the clean exit that makes
            # it the clip, and is not sent on either: whatever it was, the play has moved off
            # it, and its bytes would reach the player ahead of the next channel.
            _drop_held_locked(session)
            session._judged_proc = proc if judged else None
            session._arrival, session._held_since = ArrivalMeter(), None
            _close_phase_locked(session)
            if account_id is not None:
                session._phase = (proc, account_id, session.launched_mono)
                if leg is not None:
                    leg.started_at, leg.started_mono = datetime.utcnow(), session.launched_mono
                    leg.skipped, session._skips = session._skips, []
                    session._leg = leg
                    session.stretches.append(leg)
            session._stretch = ((session.channel_id, session.launched_mono)
                                if account_id is not None else None)
            session._stretch_end = None
            # Before the reader starts, and after the last one was joined (every swap stops and
            # drains the old ffmpeg first), so the mark sits exactly between the two sources.
            session.ring.mark()
            session.clock.new_source(proc)
            # Started before the lock goes: a reader _finish() or a swap can read is one it
            # can join. Joining one not yet started raises, and a _finish() that raised left
            # the play live and unstoppable (dev/docs/BUGS.md 2026-11-17).
            reader.start()
    if not adopt:
        terminate_or_kill(proc, hard=True)
        _remove_stderr(session)
        return None
    return reader


def _read_loop(session: RelaySession, proc: subprocess.Popen) -> None:
    """Drain ffmpeg's stdout into the ring until it ends. The drain is unconditional: the
    IPTV player's speed never reaches this loop, so a frozen client cannot stall ffmpeg."""
    out = proc.stdout
    try:
        while True:
            try:
                chunk = out.read1(READ_CHUNK)
            except (ValueError, OSError):
                return
            if not chunk:
                return
            _take_chunk(session, proc, chunk, time.monotonic())
    finally:
        # The pipe's end is the ffmpeg's end: killed at a swap or a stop, or the feed ran out.
        with _lock:
            _close_phase_locked(session, proc)
        try:
            out.close()
        except OSError:
            pass   # the pipe is already gone with the process


def _take_chunk(session: RelaySession, source, chunk: bytes, now: float) -> None:
    """Queue one chunk `source` sent for `session`, and count it: the one body for a reader of
    an ffmpeg's stdout (_read_loop) and a reader of a recording's file (_ride_loop). `source`
    is the ffmpeg, or the _Ride the file reader belongs to."""
    # The clock first, so the chunk carries the timestamp it brought the stream to and the
    # hold is decided before a response can take it.
    if session._discard_proc is source:
        return      # the tail of a source the clip verdict left: drained, never queued
    if isinstance(source, _Ride) and (session.ride is not source or source.stop.is_set()):
        return      # a file reader that outlived its segment or its connection: nothing more of it
    before = session.clock.end
    program = session.clock.feed(chunk, source)
    if session._judged_proc is source:
        if not _append_judged(session, source, chunk, now, program, before):
            return
    else:
        session.ring.append(chunk, now, at=session.clock.end)
    sample = session.sample
    if sample is not None:
        _sample_take(session, sample, chunk, now)
    fan = session.fan
    on_it = fan.viewers() if fan is not None else ()
    for viewer in on_it:
        # As the connection's source sent it: a play that joined in the middle of its
        # response is sent these bytes with its timestamps moved (stream()).
        sample = viewer.sample
        if sample is not None:
            _sample_take(viewer, sample, chunk, now)
    with _lock:
        session.last_data_mono = now
        if session.proc is source or session.ride is source:
            session.bytes_in += len(chunk)
        if session.state == STATE_STARTING and session.live:
            session.state = STATE_STREAMING
        for viewer in on_it:
            if viewer.conn is session:
                viewer.last_data_mono = now
                viewer.bytes_in += len(chunk)
                if viewer.state == STATE_STARTING and viewer.live:
                    viewer.state = STATE_STREAMING


#: The longest a hold lasts. A 600 s clip at watchdog.placeholder_content_ratio's 10 times real
#: time takes 60 s to arrive; a source still held and still running after that is let go, since
#: a player sent nothing for longer gives up on the play.
HOLD_MAX_SECONDS = 60.0


def _drop_held_locked(session: RelaySession, leaving: bool = True) -> int:
    """Drop what the ring still holds back of the source playing now, put the clock back to
    what the player was sent of it, and count the bytes. 0 with no hold. On a shared connection
    each play's own ring and clock too. `leaving` is off for the clip verdict, which says its own
    line. Caller holds _lock."""
    ring = session.ring
    if not isinstance(ring, Ring) or not ring.holding_source:
        return 0
    dropped, sent_to = ring.drop_held()
    if session.fan is not None:
        # What the connection passed on before it could tell is dropped at each play, so its own
        # clock goes back to where the burst began, not to the last byte it passed on.
        sent_to = session._arrival.before
        for viewer, shift in ring.viewers_shifted():
            unsent, at = viewer.ring.drop_held()
            viewer.clock.rewind(at)
            # The plays may stay on this connection, so their clocks read on from what they were sent.
            viewer.clock.new_source(ring)
            viewer.clip_bytes_kept_back += unsent + dropped
            if at is not None:
                # Never back past what a play was already sent, on a reserve shorter than the burst
                # took to be told apart.
                sent_to = at - shift if sent_to is None else max(sent_to, at - shift)
    session.clock.rewind(sent_to)
    session.clip_bytes_kept_back += dropped
    session._judged_proc = session._held_since = None
    if not leaving:
        return dropped
    log.warning('Viewer %s: %s of the channel it is leaving arrived the way a provider\'s '
                'offline clip does and was still held back, so the player was never sent it',
                session.id, fmt_bytes(dropped))
    return dropped


def _append_judged(session: RelaySession, proc, chunk: bytes, now: float, program: float,
                   before: float) -> bool:
    """The reader's append for a channel that is judged: judge, then queue, under _lock, so a
    verdict or a change of source cannot fall between the two. `program` is the seconds of it
    `chunk` brought and `before` the stream's latest timestamp ahead of it. False when the chunk
    was not queued because the play has left this source."""
    with _lock:
        if session._discard_proc is proc:
            return False
        said = _judge_arrival_locked(session, proc, now, program, before)
        session.ring.append(chunk, now, at=session.clock.end)
    if said:
        log.info(*said)
    return True


def _judge_arrival(session: RelaySession, proc, now: float) -> None:
    """The reaper's turn at a hold: a feed that went quiet is let go by the clock alone."""
    with _lock:
        said = _judge_arrival_locked(session, proc, now)
    if said:
        log.info(*said)


def _judge_arrival_locked(session: RelaySession, proc, now: float, program: float = 0.0,
                          before: Optional[float] = None) -> Optional[tuple]:
    """Hold the playing channel's bytes back while they arrive the way the provider's offline
    clip does, and let them go when they no longer do (proc_utils.arriving_like_placeholder(),
    Ring.hold_source()). Program is counted from the stream's own timestamps as the bytes
    arrive, so nothing waits on ffmpeg's progress line. Returns a log line's arguments when
    the hold changed, for the caller to say outside the lock.

    The clip is 600 s of black sent in about 6 s; the relay knows it for the clip only when
    its ffmpeg exits, and by then a ring releasing on a 1 s reserve had sent all of it to the
    TV, which played ten minutes of black before the next channel (dev/docs/BUGS.md
    2026-12-26). Held, none of it goes: a clean exit is the verdict and drops it (_check), and so
    does any other way off the channel (_drop_held_locked). A real feed that sent more than the
    allowance at once is held for the few seconds it takes real time to catch up, and then plays
    whole.

    Judged for as long as the source plays, one burst at a time (proc_utils.ArrivalMeter): ffmpeg
    reconnects by itself when a feed drops, and a provider can answer that with the clip two hours
    in (dev/docs/BUGS.md 2026-12-27). The hold starts where the burst did, so what was sent before
    it still plays, and a step in the stream's timestamps is no program and holds nothing. A hold
    older than HOLD_MAX_SECONDS is let go, and that burst is not held again. Caller holds
    _lock, which _adopt() holds to change the source, so the ring's source, the clock's and
    `_judged_proc` are read as one."""
    if session._judged_proc is not proc:
        return None
    arrival, ring = session._arrival, session.ring
    suspect = arrival.add(program, now, session.placeholder_ratio, before=before)
    holding = ring.holding_source
    if holding and now - (session._held_since or now) > HOLD_MAX_SECONDS:
        arrival.give_up()
        ring.hold_source(False)
        session._held_since = None
        return ('Viewer %s: "%s" has been held back for %.0fs without ending as the offline '
                'clip does; what was held is going to the player', session.id,
                session.channel_name, HOLD_MAX_SECONDS)
    if suspect == holding:
        return None
    ring.hold_source(suspect, arrival.since)
    session._held_since = now if suspect else None
    if suspect:
        return ('Viewer %s: "%s" sent %.0fs of program in %.1fs, which is how a '
                'provider\'s offline clip arrives; holding it back from the player until it '
                'is known which it is', session.id, session.channel_name, arrival.content,
                now - arrival.since)
    return ('Viewer %s: "%s" has slowed to a live feed\'s pace and is not the offline clip; '
            'what was held is going to the player', session.id, session.channel_name)


# ── What a play is receiving ───────────────────────────────────────────────────────────────
#
# A play that looks wrong on the TV (choppy, running fast) is judged by the live checks only
# after a whole window, and its ffmpeg's own words go with its stderr spool when the play
# ends. play_readings() says what the play is getting right now, and a sample keeps what it
# sent its player, byte for byte with when each piece arrived, so the picture on the TV can be
# taken apart afterwards (dev/changelog/2094). Both only read: neither can move, slow or end
# the play, and a sample that cannot be written stops itself.

@dataclass
class PlaySample:
    """What one play sent its player for a stretch, from start_sample()."""
    session_id: str
    path: str
    seconds: float
    started_mono: float
    started_at: datetime
    fd: Optional[int] = None
    size: int = 0
    # (byte offset, seconds since the sample started) of each chunk as the reader took it.
    arrivals: list = field(default_factory=list)
    # (seconds since the sample started, channel name, account id) at each ffmpeg it sampled.
    channels: list = field(default_factory=list)
    launched_mono: float = -1.0
    state: str = SAMPLE_RUNNING
    ended_mono: float = 0.0
    # Guards `fd` and `state`: the reader writes under it and every closer takes it, so the fd
    # is never closed between the reader reading it and writing to it (a closed fd's number is
    # reused by the next file anyone opens). Never held with _lock.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def view(self, now: float) -> dict:
        """The sample's facts, without its bytes."""
        running = self.state == SAMPLE_RUNNING
        return {
            'session_id': self.session_id, 'state': self.state, 'running': running,
            'started_at': iso_or_none(self.started_at), 'seconds_asked': self.seconds,
            'seconds_taken': round((now if running else self.ended_mono) - self.started_mono, 1),
            'bytes': self.size, 'channels': [{'at_seconds': at, 'channel_name': name,
                                              'account_id': account_id}
                                             for at, name, account_id in self.channels],
            'arrivals': [[offset, at] for offset, at in self.arrivals]}


_samples: dict = {}           # session id -> PlaySample, taking bytes or kept for its download
_SAMPLE_PREFIX = 'channelbin-sample-'


def _arrival(looks: list, cutoff: Optional[float]) -> Optional[dict]:
    """How a channel arrived between the first and last of `looks` (from the newest one at or
    before `cutoff` when there is one, as DeliveryRateMonitor anchors its window): seconds of
    program per second, video frames per second of wall clock and per second of program (the
    rate the stream is stamped at), and megabits per second. None with under two usable looks."""
    usable = [look for look in looks if look[2] is not None]
    if cutoff is not None:
        older = [look for look in usable if look[0] < cutoff]
        usable = older[-1:] + [look for look in usable if look[0] >= cutoff]
    if len(usable) < 2:
        return None
    (t0, _, p0, f0, b0), (t1, _, p1, f1, b1) = usable[0], usable[-1]
    wall, program = t1 - t0, p1 - p0
    if wall <= 0:
        return None
    out = {'seconds': round(wall, 1), 'program_seconds_per_second': round(program / wall, 2),
           'megabits_per_second': round((b1 - b0) * 8 / wall / 1e6, 2) if b1 >= b0 else None,
           'video_frames_per_second': None, 'video_frames_per_program_second': None}
    framed = [look for look in usable if look[3] is not None]
    if len(framed) >= 2:
        (t0, _, p0, f0, _), (t1, _, p1, f1, _) = framed[0], framed[-1]
        if t1 > t0 and f1 >= f0:
            out['video_frames_per_second'] = round((f1 - f0) / (t1 - t0), 1)
            if p1 > p0:
                out['video_frames_per_program_second'] = round((f1 - f0) / (p1 - p0), 1)
    return out


def play_readings(session: RelaySession, now: Optional[float] = None) -> dict:
    """What `session` is receiving on its current channel: the last READINGS_RECENT_SECONDS
    and the whole of what is kept, ten minutes or since the channel started (_arrival()), what its ffmpeg said about the streams when it
    opened them and its latest progress line, and its buffer. A program-per-second near 2 with
    frames per program second at the stream's declared rate is old video sent too fast; with
    frames per program second at half of it, video stamped at the wrong speed. Its ffmpeg's
    messages say whether it reconnected, which sends the provider's buffer again
    (read_capture_messages())."""
    now = time.monotonic() if now is None else now
    with _lock:
        # The channel's ffmpeg and its looks are its shared connection's; the buffer and what
        # was sent are the play's own.
        source = session.conn if session.conn is not None else session
        looks = [look for look in source.readings if look[1] == source.launched_mono]
        path = source.stderr_path
        ring = session.ring
        buffer = {'bytes_held': ring.size, 'bytes_dropped': ring.dropped,
                  'bytes_released_early': ring.released_early, 'reserve_seconds': ring.reserve,
                  'holding_opening': isinstance(source.ring, Ring) and source.ring.holding_source,
                  'clip_bytes_kept_back': session.clip_bytes_kept_back}
        bytes_in, bytes_sent = session.bytes_in, session.bytes_sent
    return {
        'player': player_readings(session, now),
        'recent': _arrival(looks, now - READINGS_RECENT_SECONDS),
        'last_10_minutes': _arrival(looks, None),
        'ffmpeg_streams': [mask_creds_in_text(line) for line in read_capture_stream_lines(path)],
        'ffmpeg_progress': mask_creds_in_text(read_capture_progress_line(path)),
        'ffmpeg_messages': read_capture_messages(path),
        'bytes_in': bytes_in, 'bytes_sent': bytes_sent, 'buffer': buffer}


def player_readings(session: RelaySession, now: Optional[float] = None) -> list:
    """What `session`'s paired TV says it is drawing, oldest first, each with how long ago it
    arrived; [] for a play on any other player (dev/changelog/2292). From memory alone, so a
    list of plays may ask it per row."""
    now = time.monotonic() if now is None else now
    with _lock:
        from_tv = list(session.player_readings)
    return [{'seconds_ago': round(max(0.0, now - at), 1), **reading} for at, reading in from_tv]


def live_play_facts(now: Optional[float] = None) -> list:
    """Every live play a player is watching (never a picture-in-picture picture), oldest
    first, with its play_readings() and its sample: what /api/iptv-output/plays and the MCP
    server's iptv_output_plays answer."""
    now = time.monotonic() if now is None else now
    with _lock:
        plays = sorted((s for s in _sessions.values() if s.live and not s.internal),
                       key=lambda s: s.started_mono)
        samples = {s.id: _samples.get(s.id) for s in plays}
    out = []
    for s in plays:
        sample = samples[s.id]
        out.append({
            'session_id': s.id, 'login': s.feed_login or None, 'client': s.client,
            'device_id': s.device_id, 'device': s.device_name or None,
            'label': s.label, 'feed_id': s.feed_id, 'state': s.state,
            'channel_id': s.channel_id, 'channel_name': s.channel_name,
            'account_id': s.account_id, 'started_at': iso_or_none(s.started_at),
            'seconds': int(s.elapsed_seconds(now)),
            'seconds_on_channel': round(now - s.launched_mono, 1) if s.launched_mono else None,
            'moves': len(s.failovers), 'pace_realtime': s.pace_realtime,
            'readings': play_readings(s, now),
            'sample': sample.view(now) if sample is not None else None})
    return out


def _close_sample_fd(sample: PlaySample) -> None:
    """Close the sample's file. The caller holds sample.lock."""
    fd, sample.fd = sample.fd, None
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass   # already closed with the process's descriptors


def _stop_sample(session: Optional[RelaySession], sample: PlaySample, state: str) -> None:
    with sample.lock:
        if sample.state != SAMPLE_RUNNING:
            return
        sample.state = state
        sample.ended_mono = time.monotonic()
        _close_sample_fd(sample)
    if session is not None:
        with _lock:
            if session.sample is sample:
                session.sample = None
    log.info('Viewer %s: the sample of what it sends its player %s, after %s',
             sample.session_id, state, fmt_bytes(sample.size))


def _sample_take(session: RelaySession, sample: PlaySample, chunk: bytes, now: float) -> None:
    """The play's reader, keeping `chunk` in its sample. A local file write: a sample that
    cannot be written stops, and the play goes on as if none had been asked for."""
    at = now - sample.started_mono
    stop = None
    with sample.lock:
        if sample.state != SAMPLE_RUNNING:
            return
        if at >= sample.seconds:
            stop = SAMPLE_FULL_TIME
        elif sample.size + len(chunk) > SAMPLE_MAX_BYTES:
            stop = SAMPLE_FULL_BYTES
        else:
            if session.launched_mono != sample.launched_mono:
                sample.launched_mono = session.launched_mono
                sample.channels.append((round(at, 3), session.channel_name, session.account_id))
            try:
                view = memoryview(chunk)
                while view:
                    view = view[os.write(sample.fd, view):]
            except (OSError, TypeError) as exc:
                log.warning('Viewer %s: its sample could not be written (%s)', session.id, exc)
                stop = SAMPLE_WRITE_FAILED
            else:
                sample.arrivals.append((sample.size, round(at, 4)))
                sample.size += len(chunk)
    if stop is not None:
        _stop_sample(session, sample, stop)


def _forget_sample(sample: PlaySample) -> None:
    with sample.lock:
        _close_sample_fd(sample)
    try:
        os.remove(sample.path)
    except OSError:
        pass   # already gone


#: When _tend_samples() last looked through the temp folder for samples nobody holds.
_samples_folder_swept = 0.0
_SAMPLE_FOLDER_SWEEP_SECONDS = 600.0


def _tend_samples(now: Optional[float] = None, folder: bool = False) -> None:
    """Stop a running sample whose seconds are up though no chunk came to stop it (a stalled
    play), delete the ones kept past SAMPLE_KEEP_SECONDS, and with `folder` also a sample file
    no play of this process holds that is as old (a process that ended before deleting its own).
    The reaper calls it while any sample is held; the sample routes and a new play too."""
    global _samples_folder_swept
    now = time.monotonic() if now is None else now
    with _lock:
        held = list(_samples.values())
        sessions = {s.session_id: _sessions.get(s.session_id) for s in held}
    for sample in held:
        if sample.state == SAMPLE_RUNNING and now - sample.started_mono >= sample.seconds:
            _stop_sample(sessions[sample.session_id], sample, SAMPLE_FULL_TIME)
    with _lock:
        old = [s for s in _samples.values()
               if s.state != SAMPLE_RUNNING and now - s.ended_mono > SAMPLE_KEEP_SECONDS]
        for s in old:
            _samples.pop(s.session_id, None)
        known = {s.path for s in _samples.values()}
    for s in old:
        _forget_sample(s)
    if not folder or now - _samples_folder_swept < _SAMPLE_FOLDER_SWEEP_SECONDS:
        return
    _samples_folder_swept = now
    tmp = tempfile.gettempdir()
    try:
        names = [n for n in os.listdir(tmp) if n.startswith(_SAMPLE_PREFIX)]
    except OSError:
        return
    for name in names:
        path = os.path.join(tmp, name)
        try:
            if path not in known and time.time() - os.path.getmtime(path) > SAMPLE_KEEP_SECONDS:
                os.remove(path)
        except OSError:
            pass   # taken by another sweep, or not ours to remove


class SampleRefused(Exception):
    """Why a sample was not started, in words for the route to answer with."""


def start_sample(session_id: str, seconds: float) -> Optional[PlaySample]:
    """Keep the next `seconds` of what play `session_id` sends its player, with when each piece
    arrived, replacing a sample it already has. None when no such play is live; SampleRefused
    when SAMPLES_AT_ONCE are already held or the temp folder is short of room."""
    low, high = SAMPLE_SECONDS_BOUNDS
    seconds = min(max(float(seconds), low), high)
    _tend_samples(folder=True)
    with _lock:
        session = _sessions.get(session_id)
        if session is None or not session.live or session.internal:
            return None
        others = [s for sid, s in _samples.items() if sid != session_id]
    if len(others) >= SAMPLES_AT_ONCE:
        raise SampleRefused(f'{len(others)} samples are already kept; delete one first')
    try:
        free = shutil.disk_usage(tempfile.gettempdir()).free
        if free < SAMPLE_FREE_BYTES:
            raise SampleRefused(f'the temp folder has only {fmt_bytes(free)} free')
        fd, path = tempfile.mkstemp(prefix=_SAMPLE_PREFIX, suffix='.ts')
    except OSError as exc:
        raise SampleRefused(f'the sample file could not be made ({exc})') from exc
    sample = PlaySample(session_id, path, seconds, time.monotonic(), datetime.utcnow(), fd=fd)
    with _lock:
        live = session.live
        old = _samples.pop(session_id, None) if live else None
        if live:
            _samples[session_id] = sample
            session.sample = sample
    if old is not None:
        _stop_sample(None, old, SAMPLE_REPLACED)
        _forget_sample(old)
    if not live:
        _forget_sample(sample)
        return None
    log.info('Viewer %s: keeping the next %.0fs of what it sends its player, on "%s"',
             session_id, seconds, session.channel_name)
    return sample


def sample_of(session_id: str) -> Optional[PlaySample]:
    _tend_samples()
    with _lock:
        return _samples.get(session_id)


def drop_sample(session_id: str) -> bool:
    """Stop and delete play `session_id`'s sample. Whether it had one."""
    with _lock:
        sample = _samples.pop(session_id, None)
        session = _sessions.get(session_id)
    if sample is None:
        return False
    _stop_sample(session, sample, SAMPLE_DELETED)
    _forget_sample(sample)
    return True


def _drop_all_samples() -> None:
    with _lock:
        samples = list(_samples.values())
        _samples.clear()
    for sample in samples:
        _forget_sample(sample)


def stream(session: RelaySession, marks: bool = False, reader: int = 0):
    """The HTTP body: chunks from the ring on the reserve's pacing until the session ends.
    Runs outside any request or app context - everything it needs is on the session - and
    its close (the IPTV player disconnected, changed channel, was turned off) ends the session
    REASON_CLIENT_GONE. A session the reaper ended stops the body on its next turn. `marks`
    also yields SOURCE_MARK where one source's bytes give way to the next (the browser preview);
    a player is never sent one. `reader` is Ring.take_up()'s number for a play taken up again:
    a response that gave way to a later one closes without ending the play."""
    try:
        while session.live:
            try:
                chunk = session.ring.take(timeout=1.0, reader=reader)
            except ReaderGone:
                return
            if chunk is None:
                continue
            if chunk is SOURCE_MARK:
                if marks:
                    yield chunk
                continue
            if session._shifts:
                shift = session._shifts.get(session.ring.taken_source())
                if shift:
                    chunk = shift_timestamps(chunk, shift)
            with _lock:
                session.last_read_mono = time.monotonic()
                session.bytes_sent += len(chunk)
            yield chunk
    finally:
        if session.ring.ends_with(reader):
            _finish(session, REASON_CLIENT_GONE)


def _finish(session: RelaySession, reason: str, detail: str = '', own_recording: Optional[tuple] = None) -> bool:
    """Tear down everything the session acquired - ffmpeg, the seat, the stderr spool, the
    ring - and only THEN mark it STOPPED with `reason`. Idempotent and serialized, as
    preview._finish is: the first caller does the work, later ones wait and return False.
    No database and no app context, so the shutdown signal handler can call it."""
    with _lock:
        claimed = session.live and not session._finishing
        if claimed:
            session._finishing = True
            session._teardown_lock.acquire()
            _claim_leaving_end(session, reason)
            # Stamped only by the caller that really ends it (RelaySession.own_recording): the
            # recording it gave way to, or the one that took its seat when that may be its own
            # login's, made from a TV.
            if own_recording is not None:
                session.own_recording = own_recording
            elif reason == REASON_PREEMPTED:
                session.own_recording = _own_recording_of(session.feed_login_id)
        proc, reader = session.proc, session.reader
        ride = session.ride
        # On a waiting screen or a card: no seat to free for anyone, and time on it to close.
        on_screen = session.state in (STATE_WAITING, STATE_CARD)
        left = asked = None
        if claimed:
            if session.fan is not None:
                # No play joins a connection that is ending.
                if _connections.get(session.channel_id) is session:
                    del _connections[session.channel_id]
                _internal.pop(session.id, None)
                session._started.set()
            # The connection it is on, or was coming to, closes with its last play.
            left = _detach_locked(session)
            asked, session._joining = session._joining, None
            if asked is not None:
                asked._pending.discard(session.id)
                if not _claim_close_locked(asked):
                    asked = None
    pictures = ''
    if not claimed:
        with session._teardown_lock:
            return False
    try:
        try:
            for conn in (left, asked):
                _close_connection(conn, reason)
            if proc is not None:
                # Killed outright, here and wherever a relay's ffmpeg is stopped: it writes
                # to a pipe, so there is no trailer or file a graceful stop would finish,
                # and the wait for one is time the next channel cannot start in at the
                # viewer cap (measured 0.52 s graceful, 0.01 s killed - dev/changelog/1527).
                terminate_or_kill(proc, hard=True)
            if ride is not None:
                # A connection reading a recording's file: its reader is told to stop, and it
                # is no longer one of the recording's readers. The recording is not touched.
                ride.stop.set()
                if ride.reading:
                    ride.reading = False
                    capture_readers.leave(ride.recording_id, ride.key)
            # The reader ends on the pipe's EOF, which the kill produces; joined before the
            # ring is cleared so ffmpeg's drained tail cannot land in a cleared ring.
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=5.0)
        finally:
            try:
                connlim.release(session.account_id, 'viewer', session.id)
            finally:
                try:
                    if session.combined is not None:
                        # The combiner is dead: its decoder, pacer and writers go, its pictures
                        # are let go of, and the provider time they ran up is this play's.
                        pictures = session.combined.title()
                        for account_id, secs in _pip_engine().detach(session, reason).items():
                            session.account_seconds[account_id] = (
                                session.account_seconds.get(account_id, 0.0) + secs)
                finally:
                    # Not on shutdown: this may be the signal handler, and the process is going.
                    _remove_stderr(session, note=reason != REASON_SHUTDOWN, ended=reason)
                    session.ring.clear()
        if session.fan is not None:
            # Nobody is left on a connection that has ended: a play still on it (its feed's
            # death takes them off first, _connection_died) ends as the connection did.
            with _lock:
                stranded = session.ring.leave_all()
                for viewer in stranded:
                    if viewer.conn is session:
                        viewer.conn = None
                        _close_phase_locked(viewer)
            for viewer in stranded:
                _finish(viewer, reason, detail=detail)
        with _lock:
            end_mono = time.monotonic()
            if on_screen:
                session.screen_seconds = session._screen_seconds(end_mono)
            session.state = STATE_STOPPED
            session.slot_claimed = False
            session.reason = reason
            session.detail = detail
            session.ended_at = datetime.utcnow()
            session.ended_mono = end_mono
            # Its reader may still be draining past the join's timeout, or be this thread.
            _close_phase_locked(session)
    finally:
        session._teardown_lock.release()
    sample = session.sample
    if sample is not None:
        # Kept for its download: what the player was sent up to the end is the evidence.
        _stop_sample(session, sample, SAMPLE_PLAY_ENDED)
    if not on_screen and reason != REASON_SHUTDOWN:
        # A slot or a seat may have come free for a game waiting on the screen for one.
        recheck_waiting(held_only=True)
    if session.fan is None and reason != REASON_SHUTDOWN:
        _tell_cut(session)
    level = logging.INFO if reason in (REASON_CLIENT_GONE, REASON_SHUTDOWN, REASON_REPLACED,
                                      REASON_NOT_WATCHING) else logging.WARNING
    sent = fmt_bytes(session.bytes_sent)
    if session.fan is not None:
        if reason in (REASON_CLIENT_GONE, REASON_SHUTDOWN):
            level = logging.INFO
        sent = f'{fmt_bytes(session.ring.total_in)} received'
    elif session.internal:
        level = logging.INFO   # the engine says what became of the picture (pip_engine.Picture.ended)
        # A picture sends nothing to a TV: what it took in is its buffer's (dev/changelog/1824).
        sent = session.ring.arrival_words()
    log.log(level, 'Viewer %s: %s stopped after %s - %s%s', session.id, session.label,
            sent, reason, f' ({detail})' if detail else '')
    if not session.internal:
        entry = {
            'kind': FEED_PLAY_ENDED, 'at': session.ended_at, 'first_at': session.started_at,
            'feed_id': session.feed_id, 'label': session.label, 'client': session.client,
            'feed_login': session.feed_login or None, _LOGIN_ID_KEY: session.feed_login_id,
            # A play that only ever watched a sports channel's waiting screen played that, and
            # an Up next channel's play only ever plays its picture.
            'channel_id': session.channel_id, 'channel_name': pictures or session.channel_name or (
                SCREEN_NAME if session.sports_row_id else PICTURE_NAME
                if session.up_next_number is not None else CARD_NAME
                if session.pip_row_id is not None else ''),
            'account_id': session.account_id, 'reason': reason,
            'message': ' '.join(x for x in (session.reason_text(), detail, _screen_note(session),
                                            _moves_note(session), play_notes(session),
                                            reserve_short_note(session.ring)) if x),
            'seconds': int(session.elapsed_seconds(time.monotonic())),
            'bytes_sent': session.bytes_sent, 'moves': len(session.failovers),
            'account_seconds': json.dumps({str(aid): round(secs, 1) for aid, secs
                                           in sorted(session.account_seconds.items())}),
            'shared_with': _shared_entry(session)}
        with _lock:
            stretches = [leg.entry() for leg in session.stretches]
        if stretches:
            entry[_STRETCHES_KEY] = stretches
        if reason == REASON_SHUTDOWN:
            # This runs in the signal handler then, where starting a thread that writes the
            # database has no place: the line waits for spool_shutdown_plays().
            with _lock:
                _shutdown_lines.append((session.app, entry))
        else:
            _queue_play(session.app, entry, line_of=session)
    return True


def _screen_note(session: RelaySession) -> str:
    """What a play's line in Recent plays says about the waiting screen, or '' for a play
    that never saw it."""
    if session.pip_row_id is not None:
        if not session.screen_seconds:
            return ''
        waited = fmt_duration(session.screen_seconds)
        # No account was ever timed: the play never left its card for a picture.
        return (f'Showed only its card, for {waited}.' if not session.account_seconds
                else f'Was on its card for {waited} of that.')
    if not session.sports_row_id:
        return ''
    waited = fmt_duration(session.screen_seconds)
    if session.returned_to_screen:
        return (f'Was on the waiting screen for {waited}, some of it after the channels carrying '
                f'the game stopped working.')
    if session.left_screen_at is None:
        what = f', waiting for {session.waiting_for}' if session.waiting_for else ''
        return f'Watched only the waiting screen, for {waited}{what}.'
    return f'Was on the waiting screen for {waited} before it came on.'


def reserve_short_note(ring: Ring) -> str:
    """What Watching now and a play's line in Recent plays say when the ring gave part of the
    stream out ahead of its reserve, or ''."""
    if not ring.released_early:
        return ''
    return (f'{fmt_bytes(ring.released_early)} went out sooner than {ring.reserve:g}s behind live, '
            f'because the {fmt_bytes(ring.capacity)} buffer was nearly full.')


def _remove_stderr(session: RelaySession, note: bool = True,
                   ended: Optional[str] = None) -> Optional[threading.Thread]:
    """Delete the session's stderr spool. A channel's spool (`stderr_channel`) is first read
    for what its reconnects were sent again, when `note` - on a thread of its own, which
    deletes it after: this runs between a play's channels, and on a recording's way to the
    seat it preempts, and reading a long play's spool must delay neither (dev/changelog/1825).
    Returns that thread, or None.

    The spool is taken under _lock, with the stretch it records and how that stretch ended, so a
    stop and a move racing to the same channel credit it once and by the first to claim it.
    `ended` is the REASON_* this caller is stopping it for, used when nobody claimed it sooner;
    None (a spool whose ffmpeg never became the play's, ChannelBin's own clip) earns nothing."""
    with _lock:
        path, channel = session.stderr_path, session.stderr_channel
        session.stderr_path, session.stderr_channel = '', ''
        credit = why = None
        if channel:
            if ended is not None:
                _claim_stretch_end(session, ended)
            credit, why = _stretch_credit(session)
            session._stretch = session._stretch_end = None
        # Who to tell what its reconnects were sent again: the plays on it to the end. One that
        # left earlier, with others still watching, has its line written already.
        told = [session] if session.fan is None else (session.fan.viewers() or session._last_on)
        session._last_on = []
    if why:
        log.info('Viewer %s: "%s" does not raise its health score: %s', session.id, channel, why)
    if not path:
        return None
    if note and channel:
        worker = threading.Thread(target=_note_reconnects, args=(session, path, channel, credit, told),
                                  daemon=True, name=f'relay-spool-{session.id}')
        worker.start()
        return worker
    _unlink_spool(path)
    return None


def _claim_stretch_end(session: RelaySession, reason: str) -> None:
    """Record why the provider ffmpeg the play is timing is ending, and how long its stream had
    been quiet, unless someone claimed it first. Called with _lock held, in the same hold that
    takes the ffmpeg off the session (a failover, a move, a stop), so the reason that wins is the
    one that really ended it, never a player's leaving that lands while a verdict's failover is
    still tearing down.

    The newest PlayStretch takes the same reason, first claim winning there too: a feed that ran
    out closes its stretch before the failover that names why (_close_phase_locked), so it is the
    newest one, open or closed, that a claim names."""
    if session.stretches and session.stretches[-1].left_reason is None:
        session.stretches[-1].left_reason = reason
    if session._stretch is None or session._stretch_end is not None:
        return
    started = session._stretch[1]
    last = session.last_data_mono
    quiet = time.monotonic() - (last if last is not None and last >= started else started)
    session._stretch_end = (reason, quiet)


def _claim_leaving_end(session: RelaySession, reason: str) -> None:
    """_claim_stretch_end() for a play that is leaving its channel for `reason`, in the hold
    that takes it off (caller holds _lock, the play still on its connection). When it is the
    last play on a shared connection the connection ends with it, and the clean-play credit is
    the connection's ffmpeg's: the reason that ends that ffmpeg is this play's. Without this
    the connection closes as "the player left", and a play moved off a channel by hand raised
    the score of the channel it was moved off."""
    _claim_stretch_end(session, reason)
    conn = session.conn
    aboard = conn.ring.viewers() if conn is not None and conn is not session else []
    if len(aboard) == 1 and aboard[0] is session and not conn._pending:
        _claim_stretch_end(conn, reason)


def _stretch_credit(session: RelaySession) -> tuple:
    """(credit, why) for the stretch whose spool is being removed: the clean-play credit,
    {channel_id, seconds_on_channel}, or None and, when the stretch did play, the sentence
    saying why it earns nothing. Caller holds _lock. Earned only on a CREDITED_ENDS reason, by
    a play's own ffmpeg that delivered something and was still delivering when it ended, never
    by a browser preview (which feeds no score, app/preview.py), and only past
    PLAY_CREDIT_MIN_SECONDS, so a flip through the channels earns nothing."""
    if session._stretch is None or session._stretch_end is None or session.app is None:
        return None, None
    channel_id, started = session._stretch
    reason, quiet = session._stretch_end
    if reason not in CREDITED_ENDS or session.preview or not session.bytes_in:
        return None, None
    if session.fan is not None and not session._watched:
        return None, None       # a shared connection only browser previews were on
    if session._no_picture_held is not None:
        return None, 'it sent sound and no picture'
    seconds = max(0.0, time.monotonic() - started)
    if seconds < PLAY_CREDIT_MIN_SECONDS:
        return None, f'it played {seconds:.0f}s, under the {PLAY_CREDIT_MIN_SECONDS}s a play needs'
    if quiet > PLAY_CREDIT_MAX_QUIET_SECONDS:
        # A player that gave up on a frozen picture before the stall check ruled: neither a
        # verdict nor a clean play, so it scores nothing either way.
        return None, (f'its stream had sent nothing for {quiet:.0f}s when the play left it, '
                      f'so the play may have left a frozen picture')
    return {'channel_id': channel_id, 'seconds_on_channel': seconds}, None


def _unlink_spool(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass   # already gone, or never created


def _note_reconnects(session: RelaySession, path: str, channel: str,
                     credit: Optional[dict] = None, told: Optional[list] = None) -> None:
    """Say how often the provider answered the channel's ffmpeg reconnecting on its own by
    sending video it had already sent, then delete the spool that records it. The relay
    judges none of it as a failure, so this is the only trace: a play that repeated the same
    ~20 s about ten times left nothing behind that could say so (dev/changelog/1825). One
    bounded read, as the recorder's segment diagnostics are; never raises. `told` are the plays
    whose lines say so: the ones a shared connection was feeding, or None for `session` alone.

    With `credit` (_stretch_credit), the reconnects are also counted, with the recorder's own
    counter, and the stretch's clean-play observation is queued (dev/changelog/1841)."""
    try:
        try:
            replays = read_reconnect_jumps(path).replays
            if replays:
                times = 'once' if len(replays) == 1 else f'{len(replays)} times'
                sentence = (f'The provider sent "{channel}" again {times} after ffmpeg reconnected '
                            f'to it on its own: {fmt_duration(sum(replays), with_seconds=True)} of '
                            f'video it had already sent.')
                log.info('Viewer %s: %s', session.id, sentence)
                for play in [session] if told is None else told:
                    _note_once(play, sentence)
        finally:
            if credit is not None:
                reconnects, complete = count_stderr_matches(path)
                _queue_play(session.app, {_CREDIT_KEY: {
                    **credit, 'reconnects': reconnects, 'reconnects_complete': complete}})
    finally:
        _unlink_spool(path)


def stop_all(reason: str = REASON_SHUTDOWN) -> int:
    """End every live play by name, and stop any waiting-screen clip being made for one: a
    make outlives the play that asked for it otherwise. No database, signal-handler safe."""
    with _lock:
        live = [s for s in _sessions.values() if s.live]
    for s in live:
        _finish(s, reason)
    _drop_all_samples()
    # After the plays: a pair's pictures close with no play left on them to rebuild for.
    _pip_engine().close_all(reason)
    _screen_mod().stop_makes()
    return len(live)


def stop_feed_id(feed_id: int, reason: str) -> int:
    """End every live play of `feed_id`, by name. How many it ended."""
    with _lock:
        live = [s for s in _sessions.values() if s.live and s.feed_id == feed_id]
    return sum(1 for s in live if _finish(s, reason))


def stop_category(category_id: int, cfg=None, reason: str = REASON_CATEGORY_HIDDEN) -> int:
    """End every live play of the channels everyone has in output category `category_id`, by
    name: a picture-in-picture channel's with its pictures (stop_pip). How many it ended. Called
    after the commit that hid the category, never inside it (DESIGN-output-feed.md 16.10). One
    catalog build. Read from everyone's arrangement, so it misses a login's own moves both ways:
    a login that has one of these channels in a category of its own loses its play and its next
    tune-in plays, and one that moved a channel into this category from elsewhere keeps its play
    and has its next tune-in refused (hidden_category_of() reads the login's). Both are rare,
    and neither leaves a play running that a player would not get again."""
    ended, pips = 0, set()
    for row in catalog(cfg, everything=True):
        if row.category_id != category_id:
            continue
        kind, row_id = decode_feed_id(row.feed_id)
        if kind == KIND_PIP:
            if row_id not in pips:
                pips.add(row_id)
                ended += stop_pip(row_id, reason)
        else:
            ended += stop_feed_id(row.feed_id, reason)
    return ended


def stop_account(account_id: int, reason: str = REASON_ACCOUNT_OFF) -> int:
    """End every live play coming from `account_id`, by name, and every picture-in-picture
    picture on it, whose window then says why, when the output's list stops naming the account.
    A play comes from the account its channel is on and from the one carrying it, the seat's
    login's home account, so a curated list's channel streaming on this account's login ends
    too (DESIGN-provider-lineups.md 6.2).
    How many it ended. A play whose login has accounts of its own (RelaySession.login_accounts)
    does not play from the output's list and is left alone (dev/changelog/1765)."""
    with _lock:
        # A shared connection ends with its last play: one whose plays have accounts of
        # their own stays for them.
        live = [s for s in _all_live_locked() if s.fan is None
                and account_id in (s.account_id, s.carrier_account_id) and s.login_accounts is None]
    # A picture is not a play: it is ended here and counted nowhere.
    return sum(1 for s in live if _finish(s, reason) and not s.internal)


def _live_pip_plays(row_id: int) -> list:
    with _lock:
        return [s for s in _sessions.values() if s.live and s.pip_row_id == row_id]


def stop_pip(row_id: int, reason: str = REASON_TAKEN_OFF, swapped_only: bool = False) -> int:
    """End every live play of picture-in-picture channel `row_id`, by name: of both its feed
    ids, or of its swapped copy alone when that is what stopped being offered. How many it
    ended. Called after the commit that took it off, never inside it."""
    ended = sum(1 for s in _live_pip_plays(row_id)
                if (not swapped_only or pip_swapped(s.feed_id)) and _finish(s, reason))
    if not swapped_only:
        # Its pictures do not linger for a channel that is no longer offered.
        _pip_engine().close_row(row_id, reason)
    return ended


def refresh_pip(row_id: int) -> tuple:
    """A picture-in-picture channel's pictures or layout were changed. (plays on its card that
    were asked again, plays left on a picture, plays that change in place). A play on its card
    asks again within _REAP_INTERVAL. One on its two pictures combined changes in place: a
    picture whose source changed is replaced, one that did not keeps its connection, and a new
    layout is the next combiner's (pip_engine.row_changed). One on its big picture alone
    keeps it until it tunes in again. Requires an app context; called after the commit."""
    asked = kept = 0
    changing = _pip_engine().row_changed(row_id)
    for s in _live_pip_plays(row_id):
        with _lock:
            on_card = s.on_card
            alone = not on_card and s.combined is None
            if on_card:
                s.recheck_due = True
        asked, kept = asked + on_card, kept + alone
    return asked, kept, changing


def clear_pip(row_id: int) -> int:
    """Move every live play of a picture-in-picture channel that was just cleared onto the card
    saying it has nothing on it, giving its connection back. How many were on a picture.
    Requires an app context; each move runs on a thread of its own, since it stops an ffmpeg and
    makes a clip."""
    moved = 0
    for s in _live_pip_plays(row_id):
        with _lock:
            on_card = s.on_card
            if on_card:
                s.recheck_due = True
        if on_card:
            continue
        moved += 1
        threading.Thread(target=_to_card_now, args=(s,), daemon=True,
                         name=f'relay-card-{s.id}').start()
    return moved


def _live_sports_plays() -> list:
    """The live plays of a sports channel or an Up next channel: the two kinds whether a follow
    serves."""
    with _lock:
        return [s for s in _sessions.values()
                if s.live and decode_feed_id(s.feed_id)[0] in (KIND_SPORTS, KIND_UP_NEXT)]


def _sports_served_ids() -> frozenset:
    from . import sports_feed, sports_up_next
    return frozenset([feed_id_for_sports(c.row.id) for c in sports_feed.served_channels()]
                     + [feed_id_for_up_next(c.number) for c in sports_up_next.channels()])


def sports_served_now() -> Optional[frozenset]:
    """The feed ids of the sports channels and Up next channels served right now, for
    stop_unserved_sports(): read before a person's act that may stop one being served. None, and
    no query, when neither kind is being played. Requires an app context."""
    if not _live_sports_plays():
        return None
    return _sports_served_ids()


def stop_unserved_sports(before: Optional[frozenset], reason: str = REASON_TAKEN_OFF) -> int:
    """End every live play of a sports channel or an Up next channel that was served `before`
    (sports_served_now(), read before the act) and is not now, on a game, on the waiting screen or
    on its picture, by name. How many it ended. The one place a person's act that stops a sports channel being served cuts its plays:
    its switch going off, a follow a person changed or removed, its league deleted
    (dev/changelog/1586). Called after that act's commit, never inside it.

    Only what THIS act stopped being served is cut. A rule's follow ending is not a person
    turning the channel off and does not come here, and a game still playing after one is not in
    `before`, so a later act about something else leaves it alone: it plays out, and a play on
    the waiting screen ends REASON_SCREEN_GONE at its next re-check. One read of what is served
    whatever the number of plays; requires an app context."""
    if not before:
        return 0
    live = [s for s in _live_sports_plays() if s.feed_id in before]
    if not live:
        return 0
    served = _sports_served_ids()
    cut = sum(1 for s in live if s.feed_id not in served and _finish(s, reason))
    if cut:
        log.info('IPTV output: %s of a sports or Up next channel that is no longer served cut',
                 counted(cut, 'play'))
    return cut


def stop_session(session_id: str, reason: str = REASON_STOPPED, detail: str = '') -> bool:
    """End one live play. False when it is unknown or already over. No database and no app
    context, so the browser preview's teardown can call it."""
    session = get_session(session_id)
    return bool(session is not None and session.live and _finish(session, reason, detail=detail))


def turned_private() -> int:
    """The IPTV output was switched off the public port: every IPTV player's play that came in
    there ends, so nothing asked for from outside outlives the switch. A ChannelBin TV's play is
    its own service's, with a switch of its own (player_api.turned_private()). Returns how many
    plays ended."""
    return sum(1 for s in live_sessions()
               if s.public and s.device_id is None
               and stop_session(s.id, REASON_NOT_PUBLIC))


def live_count_for(feed_id: int) -> int:
    with _lock:
        return sum(1 for s in _sessions.values() if s.live and s.feed_id == feed_id)


# ── The switch ─────────────────────────────────────────────────────────────────────────────

def channel_on_output(provider_channel_id) -> bool:
    """Whether a plain channel's On the output switch is on: its provider channel's
    (ProviderChannel.on_output). True for an id that names nothing, as the column's default
    is. One primary-key read."""
    from . import db
    from .database import ProviderChannel
    if provider_channel_id is None:
        return True
    row = db.session.get(ProviderChannel, provider_channel_id)
    return True if row is None else bool(row.on_output)


def set_on_output(kind: str, row_id: int, on: bool, why: str = None):
    """Take a channel, a group or a picture-in-picture channel off the IPTV output, or put it back: THE only writer of
    `on_output`, column and event together (the shape of channel_groups.set_participation).
    Mutates and adds the event without committing, so the caller owns the commit and keeps
    the read-modify-write in one retry_on_locked unit; ending the plays of a row that went
    off is the caller's too, after the commit (stop_feed_id), never inside it.

    Returns (row, moved), or (None, False) for an id that is not a guide row of that kind. A
    plain channel's `row_id` is its provider channel's id (the one its feed id carries), the
    switch is that provider channel's (ProviderChannel.on_output, dev/changelog/2036) and
    the row returned is the channel its guide row shows as, whose timeline takes the event.
    A switch that did not move logs nothing. The feed id is the row's own and does not move,
    so an IPTV player that cached it finds the same channel when it comes back. A sports
    channel has its own switch (app/sports_feed.py) and is not handled here; a
    picture-in-picture channel's is its row's, with no event (it has no timeline). `why` replaces
    "by hand" in the event when the switch moved as part of another act, such as a replacement
    carrying it from the channel it replaced (app/channel_successors.py)."""
    from . import db
    from .database import (ChannelEvent, ChannelGroup, ChannelGroupEvent,
                           OUTPUT_FEED_SWITCHED, PipChannel, ProviderChannel)
    if kind == KIND_PIP:
        # ChannelBin's own channel, in no TV Guide and with no timeline to carry an event: the
        # route that asked logs the move. Its swapped copy follows it and has no switch.
        row = db.session.get(PipChannel, row_id)
        if row is None:
            return None, False
        on = bool(on)
        if bool(row.on_output) == on:
            return row, False
        row.on_output = on
        forget_answers()
        return row, True
    if kind == KIND_CHANNEL:
        row = guide_row_of(row_id)
        switch = db.session.get(ProviderChannel, row.provider_channel_id) if row is not None else None
        if switch is None:
            return None, False
    elif kind == KIND_GROUP:
        row = switch = db.session.get(ChannelGroup, row_id)
        if row is None or not row.in_guide:  # guide-flag-read-ok: only a guide row is on the feed, so only one has the switch
            return None, False
    else:
        raise ValueError(f'No output switch for a row of kind "{kind}"')
    on = bool(on)
    if bool(switch.on_output) == on:
        return row, False
    switch.on_output = on
    # A player that refreshes to check the switch sees it at once. The route's commit is
    # followed by a second forget (routes/output_feed.py::_forget_kept_answers), so an ask
    # built between here and the commit is not kept either.
    forget_answers()
    how = f'- {why}' if why else 'by hand'
    detail = (f'Put back on the IPTV output {how}' if on
              else f'Taken off the IPTV output {how}. It stays in the TV Guide')
    extra = json.dumps({'on_output': on, 'source': 'user'})
    if kind == KIND_CHANNEL:
        db.session.add(ChannelEvent(channel_id=row.id, event_type=OUTPUT_FEED_SWITCHED,
                                    detail=detail, extra_data=extra))
    else:
        db.session.add(ChannelGroupEvent(group_id=row.id, event_type=OUTPUT_FEED_SWITCHED,
                                         detail=detail, extra_data=extra))
    return row, True


# ── The play log ───────────────────────────────────────────────────────────────────────────

#: A queued entry carrying this key is a health observation for health_score.
#: apply_play_health_observation(), not a line of Recent plays: the one writer thread writes
#: both, so a score never lands from a thread that may sit inside another writer's transaction.
_SCORE_KEY = 'health_observation'
#: And this one the clean-play credit for health_score.apply_clean_play_health_observation().
_CREDIT_KEY = 'clean_play_observation'
#: And this one an answer about earlier departures from another account's copy of their stream:
#: {'holders': [lists], 'scope': SCOPE_STREAM or SCOPE_ACCOUNT}. Each holder is the list a
#: departure's score entry carried under _HOLDER_KEY, which the writer filled with that
#: observation's ChannelEvent id; the entries are written in queue order, so the observation is
#: written before the answer that raises it (health_recompute.raise_scope).
_SETTLE_KEY = 'scope_answer'
#: How many times an answer whose observation is not written yet is queued again.
_SETTLE_TRIES = 3
_HOLDER_KEY = '_holder'
#: And this one what became of a play a recording took the seat of while it was between channels:
#: the fields of _write_cut(). Queued like the rest because it is known on whatever thread the
#: play carries on or ends on, a recording's own included, which must not wait on a write.
_CUT_KEY = 'seat_cut'

def _queue_play(app, entry: dict, line_of: Optional[RelaySession] = None) -> None:
    """Hand one line of Recent plays to the writer thread. `app` is the Flask app when the
    caller has one in hand (a session carries its own); None means the caller is inside a
    request, and with neither the line is dropped with a log line saying so. `line_of` is the play
    whose own line it is: a note put on it since the line was worded goes in, and one that comes
    later finds the line here (_note_once)."""
    global _log_writer, _writer_app
    if app is None:
        from flask import current_app, has_app_context
        if not has_app_context():
            log.warning('Output feed: a %s play of feed id %s was not written to Recent plays '
                        '(no app to write it with)', entry.get('kind'), entry.get('feed_id'))
            return
        app = current_app._get_current_object()
    with _lock:
        if line_of is not None:
            line_of._line = entry
            entry['message'] = ' '.join([entry['message'], *(
                note for note in line_of.notes if note not in entry['message'])]).strip()
        _play_queue.append(entry)
        _writer_app = app
        if _log_writer is None:
            # A kick meant for a writer that had already exited would end this one's first
            # wait at once, writing the line before a caller's own flush_play_log() can.
            _log_kick.clear()
            _log_writer = threading.Thread(target=_log_loop, args=(app,), name='relay-play-log',
                                           daemon=True)
            _log_writer.start()


def _log_loop(app) -> None:
    global _log_writer
    while True:
        _log_kick.wait(_LOG_INTERVAL)
        _log_kick.clear()
        with _lock:
            batch = list(_play_queue)
            _play_queue.clear()
            if not batch:
                _log_writer = None
                return
        try:
            with app.app_context():
                _write_plays(batch)
        except Exception:                               # noqa: BLE001 - the log must never take the feed down
            log.exception('Output feed: %d line(s) of Recent plays could not be written and '
                          'are lost', len(batch))


def flush_play_log() -> int:
    """Write what is queued now, in the caller's app context. For a caller that needs the
    lines in the table before it reads them (the page after its own action, the tests)."""
    with _lock:
        batch = list(_play_queue)
        _play_queue.clear()
    if batch:
        _write_plays(batch)
    return len(batch)


#: Beside the pidfile: local disk, private to one install, and kept by the container's volume.
SHUTDOWN_SPOOL_NAME = 'output-plays-at-shutdown.json'
_SPOOL_TIMES = ('at', 'first_at')
_OBSERVED_KEYS = (_SCORE_KEY, _CREDIT_KEY, _SETTLE_KEY, _CUT_KEY)


def _spool_path(app) -> Optional[str]:
    pidfile = app.config.get('PIDFILE_PATH') if app is not None else None
    return os.path.join(os.path.dirname(pidfile), SHUTDOWN_SPOOL_NAME) if pidfile else None


def spool_shutdown_plays() -> int:
    """File the lines of Recent plays this process can no longer write: each play ended
    REASON_SHUTDOWN, and any line still waiting for the writer thread. One small file beside
    the pidfile, which recover_shutdown_plays() writes to the table at the next start
    (dev/changelog/1915). No database, so the shutdown signal handler can call it. A health
    observation still queued is not filed: it carries live objects, and is lost as before.
    How many lines it filed."""
    with _lock:
        held = list(_shutdown_lines)
        del _shutdown_lines[:]
        queued = [e for e in _play_queue if not any(k in e for k in _OBSERVED_KEYS)]
        _play_queue[:] = [e for e in _play_queue if any(k in e for k in _OBSERVED_KEYS)]
        app = held[0][0] if held else _writer_app
    lines = queued + [entry for _app, entry in held]
    if not lines:
        return 0
    path = _spool_path(app)
    if path is None:
        log.error('Output feed: %s of Recent plays could not be kept across the restart (no '
                  'folder to keep them in) and are lost', counted(len(lines), 'line'))
        return 0
    out = [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in entry.items()}
           for entry in lines]
    try:
        try:
            with open(path, encoding='utf-8') as f:
                out = json.load(f) + out    # an earlier stop's lines no start has written yet
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            # TypeError: a file that parses and is not a list of lines.
            log.warning('Output feed: the plays kept from an earlier stop could not be read '
                        '(%s) and are replaced', exc)
        tmp = f'{path}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(out, f)
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError) as exc:
        # Every kind a write or an encode can raise: this runs in the shutdown handler, which
        # still has the public port to stop and the pidfile to release.
        log.error('Output feed: %s of Recent plays could not be kept across the restart (%s) '
                  'and are lost', counted(len(lines), 'line'), exc)
        return 0
    log.info('Output feed: %s of Recent plays kept for the next start to write',
             counted(len(lines), 'line'))
    return len(lines)


def recover_shutdown_plays(app) -> int:
    """Write the lines spool_shutdown_plays() filed when the last process stopped, then remove
    the file. Startup, inside an app context. The rows are written before the file goes, so a
    write that fails keeps them for the next start. How many lines it wrote."""
    path = _spool_path(app)
    if path is None or not os.path.exists(path):
        return 0
    try:
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
        batch = [{k: (datetime.fromisoformat(v) if k in _SPOOL_TIMES and v else v)
                  for k, v in entry.items()} for entry in raw]
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log.error('Output feed: the plays kept from the last stop could not be read (%s) and '
                  'are lost; the file is left at %s', exc, path)
        return 0
    try:
        _write_plays(batch)
    except Exception:                                   # noqa: BLE001 - a start never fails on the play log
        from . import db
        db.session.rollback()
        log.exception('Output feed: %s of Recent plays kept from the last stop could not be '
                      'written; they stay filed for the next start', counted(len(batch), 'line'))
        return 0
    try:
        os.remove(path)
    except OSError as exc:
        log.warning('Output feed: the plays kept from the last stop were written, but their '
                    'file could not be removed (%s), so the next start writes them again', exc)
    log.info('Output feed: %s of Recent plays from before the restart written',
             counted(len(batch), 'line'))
    return len(batch)


def discard_play_log(timeout: float = 5.0) -> bool:
    """Forget what is queued and wait for the writer thread to exit. tests/support/app.py:
    a writer left running would write one test's lines into the next test's database."""
    with _lock:
        del _play_queue[:]
        thread = _log_writer
    if thread is None:
        return True
    _log_kick.set()
    thread.join(timeout)
    return not thread.is_alive()


def _write_plays(batch: list) -> None:
    from . import db
    from .database import OutputFeedPlay
    from .db_utils import retry_on_locked
    from .health_score import apply_clean_play_health_observation, apply_play_health_observation

    # In the order they were queued: a score is a blend of what came before it, and an answer
    # raises an observation written ahead of it.
    scores = [(apply_play_health_observation, entry[_SCORE_KEY]) if _SCORE_KEY in entry
              else (apply_clean_play_health_observation, entry[_CREDIT_KEY]) if _CREDIT_KEY in entry
              else (_write_cut, entry[_CUT_KEY]) if _CUT_KEY in entry
              else (_settle_scopes, entry[_SETTLE_KEY])
              for entry in batch if any(k in entry for k in _OBSERVED_KEYS)]
    batch = [entry for entry in batch if not any(k in entry for k in _OBSERVED_KEYS)]

    @retry_on_locked()
    def _write():
        for entry in batch:
            at = entry['at'] or datetime.utcnow()
            if entry['kind'] == FEED_PLAY_REFUSED:
                # Re-read inside the retried unit: a rolled-back session forgets the bump.
                last = (OutputFeedPlay.query
                        .filter_by(kind=FEED_PLAY_REFUSED, feed_id=entry['feed_id'],
                                   message=entry['message'], feed_login=entry.get('feed_login'))
                        .filter(OutputFeedPlay.at >= at - REFUSAL_RUN_GAP)
                        .order_by(OutputFeedPlay.at.desc()).first())
                if last is not None:
                    last.at = max(last.at, at)
                    last.count += 1
                    last.client = entry.get('client') or last.client
                    db.session.flush()
                    continue
            # Never popped: a retry runs this again over the same entries.
            fields = {k: v for k, v in entry.items()
                      if v is not None and k not in (_LOGIN_ID_KEY, _STRETCHES_KEY)}
            fields.setdefault('first_at', at)
            fields['at'] = at
            play = OutputFeedPlay(**fields)
            db.session.add(play)
            _add_watched(entry, at)
            db.session.flush()
            for position, leg in enumerate(entry.get(_STRETCHES_KEY) or ()):
                db.session.add(_stretch_row(play.id, position, leg))
                if leg.get(_TV_KEY):
                    db.session.add(_stretch_readings_row(play.id, position, leg[_TV_KEY]))
            db.session.flush()
        db.session.commit()

    if scores:
        from .config import load_config
        cfg = load_config()
    for write, score in scores:
        # Each its own retried commit: a channel's score is a blend of what came before, so one
        # channel's write never rides another's retry, and one that fails costs neither the
        # others nor the lines of Recent plays.
        score = dict(score)
        holder = score.pop(_HOLDER_KEY, None)
        try:
            written = write(cfg=cfg, **score)
        except Exception:                               # noqa: BLE001 - one observation, never the log
            db.session.rollback()
            if write is _settle_scopes:
                log.exception('Output feed: another account\'s answer about %d earlier play '
                              'observation(s) could not be written, so they stay unconfirmed',
                              len(score['holders']))
            elif write is _write_cut:
                log.exception('Output feed: what recording %d took from an IPTV player could not be '
                              'written', score['cut'].recording_id)
            else:
                log.exception('Output feed: the health observation for channel %s (%s) could not be '
                              'written and is lost', score.get('channel_id'),
                              score.get('reason') or 'watched with nothing against its stream')
            continue
        if holder is not None and written is not None:
            holder.append(written)
    if batch:
        _write()
        try:
            _prune_plays()
        except Exception:                               # noqa: BLE001 - the lines above are written
            # Never raised to a caller, which would read it as the lines not being written and
            # write them again (recover_shutdown_plays).
            db.session.rollback()
            log.exception('Output feed: old lines of Recent plays could not be removed')


def _stretch_row(play_id: int, position: int, leg: dict):
    """The OutputFeedPlayStretch for one of a line's stretches (PlayStretch.entry())."""
    from .database import OutputFeedPlayStretch

    def when(value):
        return datetime.fromisoformat(value) if value else None
    started = when(leg.get('started_at')) or datetime.utcnow()
    return OutputFeedPlayStretch(
        play_id=play_id, position=position, channel_id=leg.get('channel_id'),
        channel_name=leg.get('channel_name') or '', account_id=leg.get('account_id'),
        login_name=leg.get('login_name'), host=leg.get('host'),
        carrier_account_id=leg.get('carrier_account_id'), login_id=leg.get('login_id'),
        started_at=started,
        ended_at=when(leg.get('ended_at')) or started, seconds=int(leg.get('seconds') or 0),
        account_seconds=leg.get('account_seconds'), left_reason=leg.get('left_reason'), program=leg.get('program'),
        program_start=when(leg.get('program_start')), program_stop=when(leg.get('program_stop')),
        event_id=leg.get('event_id'), rode_recording_id=leg.get('rode_recording_id'),
        skipped=json.dumps(leg['skipped']) if leg.get('skipped') else None)


def _stretch_readings_row(play_id: int, position: int, tv: dict):
    """The PlayerStretchReadings for what a TV said during one stretch (PlayStretch.entry())."""
    from .database import PlayerStretchReadings
    return PlayerStretchReadings(
        play_id=play_id, position=position, device_id=tv.get('device_id'),
        facts=json.dumps(tv.get('facts') or {}, sort_keys=True),
        readings=json.dumps({'keys': TV_READING_KEYS, 'rows': tv['rows']}, separators=(',', ':')))


def _settle_scopes(holders: list, scope: str, cfg: Optional[dict] = None, tries: int = 0) -> None:
    """Raise the play observations in `holders` (each filled by the play log with one
    ChannelEvent id, or left empty when that write was lost) from unconfirmed to `scope`, in
    one retried commit: what another account's copy of their stream answered
    (_confirm_stream_down, _stream_played). One already settled is left as it is."""
    from . import db
    from .db_utils import retry_on_locked
    from .health_recompute import SOURCE_PLAY, raise_scope
    waiting = [h for h in holders if not h]
    if waiting:
        if tries < _SETTLE_TRIES:
            # Its observation may sit in a batch written beside this one (flush_play_log()).
            _queue_play(None, {_SETTLE_KEY: {'holders': waiting, 'scope': scope, 'tries': tries + 1}})
        else:
            log.warning('Output feed: %d play observation(s) were never written, so another '
                        'account\'s answer (%s) about them is lost and they stay unconfirmed',
                        len(waiting), scope)
    ids = [h[0] for h in holders if h]
    if not ids:
        return

    @retry_on_locked()
    def _raise_and_commit():
        for event_id in ids:
            try:
                raise_scope(SOURCE_PLAY, event_id, scope, cfg)
            except ValueError as exc:
                log.info('Output feed: play observation %s not raised - %s', event_id, exc)
        db.session.commit()

    _raise_and_commit()


def _add_watched(entry: dict, at: datetime) -> None:
    """Move the watch totals of the login a play line came in on (OutputFeedLogin
    .watched_seconds, .last_watched_at, dev/changelog/1858) inside _write_plays' unit: an ended
    play adds its seconds, an ended play or a redirected tune-in moves the last time forward and
    never back. A refused play, a picture's line and a play with no login move nothing; nor does
    one whose login has been deleted since."""
    from . import db
    from .database import OutputFeedLogin
    login_id = entry.get(_LOGIN_ID_KEY)
    if login_id is None or entry['kind'] not in (FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED):
        return
    row = db.session.get(OutputFeedLogin, login_id)
    if row is None:
        return
    if entry['kind'] == FEED_PLAY_ENDED:
        row.watched_seconds = (row.watched_seconds or 0) + max(0, int(entry.get('seconds') or 0))
    row.last_watched_at = at if row.last_watched_at is None else max(row.last_watched_at, at)


def _prune_plays() -> None:
    """Drop lines older than PLAY_LOG_DAYS, at most once an hour and only on the back of a
    write, so an output nobody uses runs nothing."""
    global _last_prune_mono
    from . import db
    from .database import OutputFeedPlay, OutputFeedPlayStretch, PlayerStretchReadings
    from .db_utils import retry_on_locked
    now = time.monotonic()
    if _last_prune_mono is not None and now - _last_prune_mono < _PRUNE_EVERY_SECONDS:
        return
    _last_prune_mono = now

    @retry_on_locked()
    def _prune():
        # Never the highest id: SQLite hands the next row max(id) + 1 (no AUTOINCREMENT), so
        # deleting it would re-issue an id account_stats' play watermark has already passed,
        # and that play would never be counted (dev/changelog/1676).
        newest = db.session.query(db.func.max(OutputFeedPlay.id)).scalar_subquery()
        old = (OutputFeedPlay.at < datetime.utcnow() - timedelta(days=PLAY_LOG_DAYS),
               OutputFeedPlay.id < newest)
        # A play's stretches go with it, in the same commit, and what its TV said during them.
        for model in (OutputFeedPlayStretch, PlayerStretchReadings):
            model.query.filter(model.play_id.in_(
                db.session.query(OutputFeedPlay.id).filter(*old))).delete(synchronize_session=False)
        gone = OutputFeedPlay.query.filter(*old).delete(synchronize_session=False)
        db.session.commit()
        return gone

    gone = _prune()
    if gone:
        log.info('Output feed: %d line(s) of Recent plays older than %d days removed', gone,
                 PLAY_LOG_DAYS)


def kill_all_viewers():
    """Shutdown hook (run.py): end every relay so a restarted process never leaves an
    orphaned ffmpeg pulling a provider stream for an IPTV player it cannot serve. No DB, signal-handler
    safe. The plays it ends are filed for the next start to write to Recent plays."""
    stop_all(REASON_SHUTDOWN)
    spool_shutdown_plays()


def preempt_for_account(app, account_id: int, recording_id: int, movers: Optional[list] = None,
                        channel_id: Optional[int] = None) -> bool:
    """A recording on `account_id` needs the seat: end every live session on that account
    that no longer holds one REASON_PREEMPTED, and tell the user twice - a VIEWER_PREEMPTED
    alert naming the recording, and a diagnostics event on the recording's own timeline
    saying what it displaced (section 4.4). Called by
    recorder._try_acquire_slot_with_preemption after connection_limits.preempt_viewers_for_slot
    stripped the seats; a play it left seated (one on a held seat, dev/changelog/1536) plays on.
    A session with nothing feeding it is inside its launch window or between channels and is
    flagged so it never runs on the stripped seat; whether it ends or carries on on another
    account is not known yet, so what is said of it waits for that (_SeatCut). One on
    ChannelBin's own picture that was about to be put on its game stays on the picture. A shared connection that lost its seat ends here, before the
    recording opens its own, and each play on it is moved or ended as a play of its own would
    be, with one alert for them all (dev/docs/DESIGN-shared-connection.md 6).

    With `movers`, a play that can move to another channel (a group, a sports channel, a
    channel with a copy of its stream) is not
    ended: its ffmpeg is stopped here, so the provider connection is closed before the
    recording opens its own, and the play is appended to `movers` as (session, account_id) for
    move_preempted() to move once the recording holds its seat (dev/changelog/1642). Until the
    move names its new account the play is `_moving`: it holds no seat anywhere, so the reaper,
    a failover and another recording's preemption all leave it alone.

    `channel_id` is the provider channel row the recording is about to capture. With `movers`,
    a connection on that row, or on a row another recording is already capturing, is handed
    over instead (section 9): its ffmpeg is stopped here like any other, its plays stay on
    it, and it is appended to `movers` for move_preempted() to put on the recording's file."""
    seated = connlim.seated_holder_ids('viewer')
    moving, detached, handed = [], [], []
    duplicating = _duplicating
    with _lock:
        # A play on a shared connection, or coming to one, holds no seat of its own: it
        # follows its connection. One between channels that was sharing its connection never
        # had a seat; one that was handed its connection's seat and no longer holds it lost it
        # to this recording, and is flagged like any play.
        lost = [s for s in _all_live_locked()
                if not s._moving and s.account_id == account_id and s.id not in seated
                and s.conn is None and s._joining is None and not s._seatless
                # Nor has a connection that reads a recording's file: the recording holds
                # that seat, and its plays are not this recording's to cut.
                and s.ride is None
                # Nor one already being handed to a recording: it gave its seat up then.
                and s._handing is None
                and not (s._failing_over and not s.on_channel and not s._handed_seat)]
        for s in lost:
            if s.state in (STATE_WAITING, STATE_CARD) and s.proc is not None:
                # Its game was about to come on (_own_seat): it goes on waiting on the screen it
                # is still showing, and _put_on_game() finds it without a seat.
                s.account_id = s.carrier_account_id = None
        lost = [s for s in lost if s.account_id is not None]
        conns = [s for s in lost if s.fan is not None]
        matched = [s for s in lost if s.fan is None]
        can_move, first_cut = set(), set()
        for conn in list(conns):
            if movers is not None and _hands_over_locked(conn, channel_id, duplicating):
                # Its plays carry on from the recording: the ffmpeg stops here, before the
                # recording opens its own, and nobody is ended, moved or told.
                handing = _HandOver(recording_id, account_id, time.monotonic(),
                                    awaited=conn.channel_id == channel_id)
                detached.append(_begin_hand_over_locked(conn, handing))
                conns.remove(conn)
                handed.append(conn)
                movers.append((conn, account_id))
                continue
            # The connection ends here, before the recording opens its own; each play on it
            # moves if it can and is ended and told if it cannot, with one alert for them all.
            conn.preempted, conn.preempted_by, conn._closing = True, recording_id, True
            if conn.proc is None or not conn.ring.viewers():
                # Nobody is on it yet: the play that is opening it says so (_join_or_open).
                conn._cut = _SeatCut(recording_id, account_id, conn.channel_id, conn.channel_name)
            plays, movable, first = _cut_plays_locked(conn, movers is not None)
            matched += plays
            can_move |= movable
            first_cut |= first
        from_conn = {s.id for s in matched} - {s.id for s in lost}
        for s in matched:
            if movers is not None and (_can_move(s) or s.id in can_move):
                s._moving = True
                _claim_stretch_end(s, REASON_MOVED_FOR_RECORDING)
                detached.append((s.proc, s.reader))
                s.proc = s.reader = None
                moving.append(s)
                # Handed over here, under the lock that set the flag: whatever raises below,
                # the caller's move_preempted() still sees the play and ends or moves it.
                movers.append((s, account_id))
                continue
            s.preempted = True
            s.preempted_by = recording_id
        launched = ([s for s in conns if s.proc is not None]
                    + [s for s in matched if (s.proc is not None or s.id in from_conn) and s not in moving])
        for s in matched:
            if s not in moving and s not in launched:
                s._cut = _SeatCut(recording_id, account_id, s.channel_id, s.channel_name)
    for conn, (proc, reader) in zip(handed, detached):
        _stop_detached(conn, proc, reader, REASON_HANDED_TO_RECORDING)
        # A play that tunes in before the recording's file is there starts on the file with the
        # others: the old connection's last seconds, and then the file from a keyframe behind
        # them, would show it the same thing twice.
        conn.ring.mark()
        log.warning('Viewer %s: recording %d took the connection on account %d - the plays of "%s" '
                    'carry on from %s', conn.id, recording_id, account_id, conn.channel_name,
                    'its file once it is being written' if conn._handing is not None
                    and conn._handing.awaited else 'the recording that is already receiving it')
    for s, (proc, reader) in zip(moving, detached[len(handed):]):
        _stop_detached(s, proc, reader, REASON_MOVED_FOR_RECORDING)
        log.warning('Viewer %s: recording %d took the connection on account %d - %s moves to '
                    'another channel if one is free', s.id, recording_id, account_id, s.label)
    for s in launched:
        _finish(s, REASON_PREEMPTED, detail=f'recording {recording_id} took the connection')
    cut = [s for s in matched if s in launched]
    if cut:
        # A picture-in-picture picture a recording cut raises no alert: the TV kept its other
        # picture, and the window says why (dev/docs/DESIGN-pip-channels.md 8.2).
        _announce_quietly(app, [(s, s.channel_name, s.channel_id, None,
                                 not s.internal and (s.id not in from_conn or s.id in first_cut))
                                for s in cut],
                          recording_id, account_id)
    return bool(matched or conns or handed)


def _cut_plays_locked(conn: RelaySession, movable: bool, only=None) -> tuple:
    """Take the live plays off `conn`, whose seat a recording took (`only`: just those plays):
    (the plays, the ids of those that can move to another channel, the id of the first that
    cannot, which is the one the alert for them all names). The caller holds _lock, and moves
    or ends each."""
    plays, can_move, first_cut = [], set(), set()
    for viewer in conn.ring.viewers():
        if viewer.conn is not conn or not viewer.live or viewer._finishing:
            continue
        if only is not None and viewer not in only:
            continue
        if movable and _can_move(viewer):
            can_move.add(viewer.id)
        elif not first_cut:
            first_cut.add(viewer.id)
        conn.ring.leave(viewer)
        viewer.conn = None
        _close_phase_locked(viewer)
        plays.append(viewer)
    conn._last_on = list(plays)
    return plays, can_move, first_cut


def _can_move(session: RelaySession) -> bool:
    """Whether a play a recording is preempting can move to another channel instead of ending:
    one that fails over (a group, a sports channel, a channel with a copy of its stream on
    another account), relaying a channel now, and not already
    between channels or ending. The caller holds _lock."""
    return (session.fails_over and session.app is not None and session.on_channel
            and not session._failing_over and not session._carding and not session._finishing
            and session.state in (STATE_STARTING, STATE_STREAMING))


def _stop_detached(session: RelaySession, proc, reader, ended: str) -> None:
    """Stop the ffmpeg and reader a move or a failover took off `session`, and remove its stderr
    spool. The old reader drains the old channel's tail before the new one starts, so the two
    channels' bytes never interleave in the ring at the switch. `ended` is the REASON_* the
    channel is being left for (_remove_stderr)."""
    if proc is not None:
        terminate_or_kill(proc, hard=True)
    if reader is not None and reader is not threading.current_thread():
        reader.join(timeout=5.0)
    _remove_stderr(session, ended=ended)


def move_preempted(app, movers: list, recording_id: int) -> None:
    """Move each play preempt_for_account() stopped for `recording_id` to another channel on an
    account with a connection free, on a thread of their own. Called once the recording's acquire
    is done, so a move can never take back the seat the recording was freeing, and the recording's
    start never waits on one. One after the other, as _connection_died() does it: plays that
    shared a connection pick the same next channel, and the second can join the first one's
    connection there only once it is open. Side by side, the second found the account's one seat
    taken and nothing to join, and was cut (dev/changelog/2393). Never raises: it runs in the
    recorder's acquire path, and a play whose move cannot even start is ended by name instead."""
    if not movers:
        return
    plays = [m for m in movers if m[0].fan is None]
    # A connection being handed to a recording waits for the recording's file on a thread of
    # its own: the wait is the time a channel takes to open, and the moves do not stand behind it.
    for conn, _account_id in [m for m in movers if m[0].fan is not None]:
        try:
            threading.Thread(target=_hand_over, args=(app, conn), daemon=True,
                             name=f'relay-hand-over-{conn.id}').start()
        except RuntimeError:
            log.exception('Could not start handing the plays of "%s" to recording %d',
                          conn.channel_name, recording_id)
            try:
                # No moves from here: this is the recorder's own thread.
                _hand_over_failed(app, conn, conn._handing, 'ChannelBin could not start the hand-over',
                                  move=False)
            except Exception:                           # noqa: BLE001 - never the recording's start
                log.exception('Could not end the plays of "%s" either', conn.channel_name)
    if not plays:
        return

    def _move_each():
        for session, account_id in plays:
            _move_for_recording(app, session, recording_id, account_id)

    try:
        threading.Thread(target=_move_each, daemon=True, name=f'relay-move-{recording_id}').start()
    except RuntimeError:
        # can't start new thread: the plays hold no seat and have no ffmpeg, so they end here.
        log.exception('Could not start the move of %d play(s) off the connection recording %d took',
                      len(plays), recording_id)
        for session, _account_id in plays:
            with _lock:
                session._moving = False
            _finish(session, REASON_PREEMPTED, detail=f'recording {recording_id} took the connection')


def _move_for_recording(app, session: RelaySession, recording_id: int, account_id: int) -> None:
    from_name, from_id = session.channel_name, session.channel_id
    moved, why = None, ''
    try:
        with app.app_context():
            moved, why = _move_play(session, recording_id)
            if moved is None and session.live:
                _finish(session, REASON_PREEMPTED,
                        detail=f'recording {recording_id} took the connection, and {why}')
            # The recording's timeline says what it took whatever became of the play - a player
            # that gave up mid-move was still cut by it; only a play this cut raises the alert.
            _announce_quietly(app, [(session, from_name, from_id, moved,
                                     moved is None and session.reason == REASON_PREEMPTED
                                     and not session.internal)],
                              recording_id, account_id)
    except Exception:                                   # noqa: BLE001 - one play, never the reaper
        # A play left live with no ffmpeg and no seat would never be reaped (_check skips a
        # moving play), so whatever went wrong ends it by name.
        log.exception('Viewer %s: moving %s off the connection recording %d took failed',
                      session.id, session.label, recording_id)
        _finish(session, REASON_PREEMPTED, detail=f'recording {recording_id} took the connection')
    finally:
        with _lock:
            session._moving = False


def _move_play(session: RelaySession, recording_id: int) -> tuple:
    """Put `session` on the best channel that can play what it asked for whose account has a
    connection free, with the seat taken, in place - the TV sees an MPEG-TS discontinuity, as at
    a failover. (the channel, '') or (None, why not as a clause); None leaves the caller to end
    the play. A channel that will not start is passed over for the next, as at a failover."""
    from .config import load_config
    cfg = load_config()
    from_name, from_account = session.channel_name, session.account_name
    why = f'no other channel that can play {said_name(session.label)} has a connection free'
    refused = []
    _start_walk(session)
    while True:
        if not session.live or session._finishing:
            return None, why
        play = _resolve_again(session, cfg, frozenset(session.failed_ids), session.event_id)
        if play is None or play.member is None:
            return None, why
        member = _seat_for(session, play.member, session.event_id, cfg, refused=tuple(refused))
        if member is None:
            return None, why
        with _lock:
            ending = not session.live or session._finishing
            seated = not ending and _seated_locked(session)
            if seated:
                # Named with the seat confirmed in one hold of the lock, and no longer moving: a
                # recording that starts on the new account from here on finds the play and ends
                # it (preempt_for_account matches on the account).
                session.account_id = member.account_id
                # The account it left no longer carries it; _launch names the new carrier.
                session.carrier_account_id = None
                session.copy_group_id = play.copy_group_id
                session.preempted, session.preempted_by = False, None
                session._moving = False
        if ending:
            _let_go(session, member.account_id)
            return None, why
        if not seated:
            return None, f'a recording took the connection on "{member.name}" as the play was moving to it'
        try:
            _launch(session, member, cfg, first=False)
        except FeedRefused as exc:
            log.warning('Viewer %s: cannot move to "%s": %s', session.id, member.name, exc.message)
            _let_go(session, member.account_id)
            why = f'"{member.name}" could not start: {exc.message}'
            _note_skip(session, member.name, exc.message)
            refused.append(member)
            with _lock:
                session._moving = True
            continue
        break
    with _lock:
        if not session.live:
            return None, why
        session.state = STATE_STARTING
        session.last_data_mono = None
        session.failovers.append(FeedMove(from_name, member.name, REASON_MOVED_FOR_RECORDING,
                                          from_account, session.account_name))
    log.warning('Viewer %s: recording %d took the connection - %s moved from "%s" to "%s" on '
                'account %d', session.id, recording_id, session.label, from_name, member.name,
                member.account_id)
    if session.group_id is not None:
        route, left = _move_route(from_name, member.name, from_account, session.account_name)
        _log_viewer_move(session.group_id, member.id,
                         f'An IPTV player watching through the IPTV output was moved {route}: recording '
                         f'{recording_id} needed the connection {left} was using.')
    return member, ''


def _log_viewer_move(group_id: int, channel_id: int, detail: str) -> None:
    """A GROUP_VIEWER_FAILOVER event on the group's timeline. Needs an app context. A write that
    fails is logged and never ends the play it describes: the move has already happened."""
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .database import ChannelGroupEvent, GROUP_VIEWER_FAILOVER
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _log_group_event_and_commit():
        db.session.add(ChannelGroupEvent(group_id=group_id, channel_id=channel_id,
                                         event_type=GROUP_VIEWER_FAILOVER, detail=detail))
        db.session.commit()

    try:
        _log_group_event_and_commit()
    except SQLAlchemyError:
        db.session.rollback()
        log.exception('Merged channel %d: could not write the IPTV player move to its timeline: %s',
                      group_id, detail)


class _SeatCut(NamedTuple):
    """A seat a recording took from a play that was between channels: what it was taken from.
    Kept on the play (`_cut`) until it is on a channel, on its screen or ended (_tell_cut)."""
    recording_id: int
    account_id: int
    channel_id: Optional[int]
    channel_name: str


def _tell_cut(session: RelaySession, moved: bool = False) -> None:
    """Say what a recording took from `session` while it was between channels, now that it is
    known what became of it: `moved` for a play that is on a channel again. The alert is only
    for a play the recording ended, one whose walk found nothing else while the flag still stood
    included; the recording's timeline has a note either way."""
    with _lock:
        cut, session._cut = session._cut, None
        ended_by_it = (session.reason == REASON_PREEMPTED
                       or (session.preempted and session.reason in (REASON_NO_MEMBER, REASON_LAUNCH_FAILED)))
    if cut is None:
        return
    onto = None
    if moved:
        onto = SimpleNamespace(id=session.channel_id, name=session.channel_name,
                               account_id=session.account_id,
                               account=SimpleNamespace(name=session.account_name))
    alert = not moved and ended_by_it and not session.internal
    _queue_play(session.app, {_CUT_KEY: {'session': session, 'cut': cut, 'moved': onto, 'alert': alert}})


def _write_cut(session: RelaySession, cut: _SeatCut, moved, alert: bool, cfg: Optional[dict] = None) -> None:
    """The play log's writer for a _tell_cut()."""
    from flask import current_app
    _announce_preemption(current_app._get_current_object(),
                         [(session, cut.channel_name, cut.channel_id, moved, alert)],
                         cut.recording_id, cut.account_id)


def _announce_quietly(app, plays, recording_id: int, account_id: int) -> None:
    try:
        _announce_preemption(app, plays, recording_id, account_id)
    except Exception:                               # noqa: BLE001 - a note, never the recording
        # This runs inside the recorder's own acquire path: a viewer's note that cannot be
        # written must never cost the recording its start (CLAUDE.md principle 2).
        log.exception('Viewer preemption by recording %d: could not write the alert or '
                      'the recording event', recording_id)


def _announce_preemption(app, plays, recording_id: int, account_id: int) -> None:
    """`plays` are (session, the name and id of the channel it was on, the channel it moved to or
    None, whether to raise the alert). A play the recording cut raises the VIEWER_PREEMPTED alert;
    one that moved raises none - it kept playing - and its move is in its own history and its
    group's timeline. Either way the recording's timeline says what it took the connection from,
    and what became of the play."""
    from . import db
    from .alerts import create_alert
    from .database import DIAGNOSTICS, Account, Recording, add_recording_event
    from .db_utils import retry_on_locked

    with app.app_context():
        rec = db.session.get(Recording, recording_id)
        account = db.session.get(Account, account_id)
        rec_name = rec.name if rec else f'#{recording_id}'
        account_name = account.name if account else f'account {account_id}'
        for s, was_on, _was_id, _moved, alert in plays:
            if not alert:
                continue
            create_alert(
                'VIEWER_PREEMPTED',
                f'IPTV player cut for recording "{rec_name}"',
                body=(f'An IPTV player watching {said_name(s.label)} on the IPTV output (channel '
                      f'"{was_on}" on {account_name}) was cut because recording '
                      f'"{rec_name}" needed the connection. A recording always wins; the '
                      f'IPTV player reconnects on its own if another connection is free.'),
                source=f'feed:{s.feed_id}:preempted', recording_id=recording_id)

        @retry_on_locked()
        def _note_on_recording_and_commit():
            if db.session.get(Recording, recording_id) is None:
                return
            for s, was_on, was_id, moved, _alert in plays:
                then = (f' The play moved to "{moved.name}" on '
                        f'{moved.account.name if moved.account else f"account {moved.account_id}"}.'
                        if moved is not None else '')
                add_recording_event(
                    recording_id, DIAGNOSTICS,
                    detail=(f'Took the connection from an IPTV player watching {said_name(s.label)} '
                            f'(channel "{was_on}") on {account_name}.{then}'),
                    extra={'kind': 'viewer_preempted', 'feed_id': s.feed_id,
                           'channel_id': was_id,
                           'account_id': account_id, 'client': s.client,
                           'moved_to_channel_id': moved.id if moved is not None else None})
            db.session.commit()

        _note_on_recording_and_commit()


# ── The hand-over to a recording (dev/docs/DESIGN-shared-connection.md 9) ──────────────────
#
# A recording that needs the seat a viewers' connection holds, to capture the very channel
# they are watching, does not cut or move them: the connection's ffmpeg is stopped in the
# recorder's acquire (preempt_for_account), the recording takes the seat and starts, and the
# connection then reads the recording's file, with every play still on it and in the same
# response. The same is done for a connection whose channel another recording is already
# capturing, when its seat is the one taken, and for a login at its stream limit whose own
# recording starts on the channel it is watching (_give_way_to_recordings).
#
# The recorder's part is what it always was: strip the seat, stop the ffmpeg, go on. All the
# rest runs on the relay's own threads after the recording holds its seat, takes no seat
# itself (a connection that reads a file needs none), and so can neither delay the recording
# nor take back what was freed for it.

#: How often a connection being handed over looks for the recording's file.
HAND_OVER_POLL_SECONDS = 0.2
#: How often the reaper looks for viewers' connections a recording is receiving as well.
DUPLICATE_LOOK_SECONDS = 5.0
# {connection id: recording id} for the connections with an ffmpeg of their own whose channel
# a recording is capturing too. Replaced whole by the reaper (_note_duplicates), never changed
# in place, so it is read without a lock: by the recorder's acquire, which must not query.
_duplicating: dict = {}
_duplicates_looked = 0.0


@dataclass(eq=False)
class _HandOver:
    """A connection whose ffmpeg was stopped so its plays carry on from a recording's file:
    the recording that took its seat and the account it took it on, when, and whether that
    recording is the one about to capture the channel (`awaited`: its first segment is waited
    for) or another one was capturing it already."""
    recording_id: int
    account_id: int
    since: float
    awaited: bool


def _note_duplicates() -> None:
    """The reaper's look, every DUPLICATE_LOOK_SECONDS, for viewers' connections whose channel
    a recording is capturing as well: a recording that started with a connection to spare
    left them alone (section 9), and they are the first to give their seat up when one is
    needed (viewer_give_way). One small query, and none while no connection has an ffmpeg."""
    global _duplicating, _duplicates_looked
    now = time.monotonic()
    if now - _duplicates_looked < DUPLICATE_LOOK_SECONDS:
        return
    _duplicates_looked = now
    with _lock:
        own = [c for c in _connections.values()
               if _open_locked(c) and c.ride is None and c.proc is not None and c.app is not None]
    found = {}
    if own:
        with own[0].app.app_context():
            captured = _capturing([c.channel_id for c in own])
        found = {c.id: captured[c.channel_id].recording_id for c in own if c.channel_id in captured}
    _duplicating = found


def _hands_over_locked(conn: RelaySession, channel_id: Optional[int], duplicating: dict) -> bool:
    """Whether `conn`, which lost its seat to a recording, is handed to a recording instead of
    ended: it is receiving the row the recording is about to capture (`channel_id`) or one a
    recording is capturing already, with an ffmpeg running and somebody on it. One still
    starting has nobody on it yet and ends as it always did. Caller holds _lock."""
    return (conn.proc is not None and conn.app is not None and conn.ride is None
            and not conn._closing and not conn._finishing and conn.live
            and (conn.channel_id == channel_id or conn.id in duplicating)
            and any(v.conn is conn and v.live and not v._finishing for v in conn.ring.viewers()))


def _begin_hand_over_locked(conn: RelaySession, handing: _HandOver) -> tuple:
    """Take `conn`'s ffmpeg off it for a hand-over: (the ffmpeg, its reader) for the caller to
    stop outside the lock. The plays stay on the connection, with their time on the account
    closed here, where the provider connection ends. Caller holds _lock."""
    conn._handing = handing
    proc, reader = conn.proc, conn.reader
    conn.proc = conn.reader = None
    _claim_stretch_end(conn, REASON_HANDED_TO_RECORDING)
    # What the ffmpeg still held back is not sent ahead of the recording's file.
    _drop_held_locked(conn)
    conn._judged_proc = conn._held_since = None
    conn.last_data_mono = None
    for viewer in conn.ring.viewers():
        if viewer.conn is conn:
            # Its stretch closes on these seconds; why is said when it is known how this
            # ended (_take_up, or the move or end of a hand-over that failed).
            _close_phase_locked(viewer)
    return proc, reader


def _barred_from(conn: RelaySession, capture: _Capture) -> list:
    """The plays on `conn` that may not come from the account carrying `capture`'s recording."""
    if capture.carrier_account_id is None:
        return []
    out = []
    for play in plays_on(conn):
        own = _carriers(play)
        if own is not None and capture.carrier_account_id not in own:
            out.append(play)
    return out


def _take_up(conn: RelaySession, capture: _Capture, sentence: str,
             left: str = REASON_HANDED_TO_RECORDING) -> bool:
    """`conn` has plays on it and nothing feeding it: read `capture`'s file from here on. Every
    play starts again from the file as a play joining late does (_FanRing.restart_viewers), in
    its own response, closes the stretch it was on by `left` and opens one read from the
    recording, with `sentence` as its note. False, with nothing changed, when the file cannot
    be read or the give-way rule takes no reader now. Needs an app context."""
    from .config import load_config
    watchdog = load_config().get('watchdog') or {}
    ride = _Ride(capture.recording_id, capture.name, capture.state, capture.segment_number,
                 capture.path, key=conn.id, made_by_login_id=capture.made_by_login_id,
                 patience=float(watchdog.get('restart_delay_seconds') or 0) + conn.stall_timeout)
    with _lock:
        if not _open_locked(conn) or conn.ride is not None or conn.proc is not None:
            return False
        # What is read of the file first reaches no play: each starts again from it below.
        conn.ring.pause()
    started = False
    try:
        # Between the two sources, so a late joiner's stretch starts on the file.
        conn.ring.mark()
        started = _start_ride(conn, ride)
    finally:
        if not started:
            conn.ring.pause(False)
    if not started:
        log.info('Viewer %s: the file of recording %d could not be read for the plays of "%s" '
                 'yet: %s', conn.id, capture.recording_id, conn.channel_name,
                 ride.error or 'the read failed')
        return False
    now = time.monotonic()
    legs = []
    with _lock:
        conn._handing = None
        conn.label = (f'the connection for "{conn.channel_name}", read from the recording '
                      f'"{capture.name}"')
        conn.carrier_account_id = capture.carrier_account_id or conn.account_id
        conn.login_id = capture.login_id
        for session in conn.ring.restart_viewers():
            if session.conn is not conn or not session.live or session._finishing:
                continue
            _claim_stretch_end(session, left)
            _close_phase_locked(session)
            session.carrier_account_id = conn.carrier_account_id
            session.login_id, session.host_login_id = conn.login_id, conn.host_login_id
            leg = PlayStretch(conn.channel_id, conn.channel_name, conn.account_id, host='',
                              login_id=conn.login_id, carrier_account_id=conn.carrier_account_id,
                              event_id=session.event_id, rode_recording_id=capture.recording_id)
            leg.started_at, leg.started_mono = datetime.utcnow(), now
            # Read from the recording's file: time watched, and none on the account.
            session._phase = (conn, None, now)
            if not conn._aboard:
                conn._counted_to = now
            conn._aboard[session.id] = (session, now)
            session._leg = leg
            session.stretches.append(leg)
            legs.append((session, leg))
    for session, leg in legs:
        _note_once(session, sentence)
        _describe_leg(leg)
    log.info('Viewer %s: "%s" is read from recording %d\'s file from here on, for the %s on it; '
             'no provider connection is held for them', conn.id, conn.channel_name,
             capture.recording_id, counted(len(legs), 'play'))
    return True


def _recording_gone(app, recording_id: int) -> bool:
    """Whether recording `recording_id` is neither about to capture nor capturing."""
    from .database import REC_STATUS_SCHEDULED, WINDOW_OPEN_STATUSES
    status = _recording_status(app, recording_id)
    return status not in WINDOW_OPEN_STATUSES and status not in (REC_STATUS_SCHEDULED, REC_STATUS_UNREAD)


def _hand_over(app, conn: RelaySession) -> None:
    """Put the plays of `conn`, whose ffmpeg preempt_for_account() stopped, on the file of the
    recording capturing their channel. On a thread of the relay's, after the recording holds
    its seat. The recording that took the seat may still be opening the channel: its file is
    waited for as long as a stalled channel is (the connection's stall timeout), and with no
    file by then, or a recording that did not start, the plays are moved or ended as a
    recording taking their connection always did (_hand_over_failed). Whatever goes wrong,
    the connection is not left live with nothing feeding it."""
    handing = conn._handing
    if handing is None:
        return
    why = 'the recording was not receiving the channel in time to carry on from it'
    try:
        deadline = handing.since + (conn.stall_timeout if handing.awaited else 0.0)
        while True:
            with _lock:
                if conn._handing is not handing or not conn.live or conn._finishing or conn._closing:
                    return
            with app.app_context():
                capture = _capturing([conn.channel_id]).get(conn.channel_id)
                if capture is not None:
                    barred = _barred_from(conn, capture)
                    if barred:
                        # Not allowed the account the recording comes through: these are moved
                        # or ended as they always were, and the rest carry on.
                        _hand_over_failed(app, conn, handing, 'its login may not play from the '
                                          'account the recording is on', only=barred)
                    if capture.recording_id == handing.recording_id:
                        sentence = (f'The recording "{capture.name}" started on "{conn.channel_name}" '
                                    f'and took its connection, so this carried on from the '
                                    f'recording and used no connection of its own.')
                    else:
                        sentence = (f'A recording needed the connection "{conn.channel_name}" was '
                                    f'playing on. The recording "{capture.name}" was receiving it '
                                    f'too, so this carried on from that recording and used no '
                                    f'connection of its own.')
                    if _take_up(conn, capture, sentence):
                        _announce_hand_over(app, conn, handing, capture)
                        return
                elif handing.awaited and _recording_gone(app, handing.recording_id):
                    why = 'the recording did not start'
                    break
            if time.monotonic() >= deadline:
                break
            time.sleep(HAND_OVER_POLL_SECONDS)
    except Exception:                                   # noqa: BLE001 - never a connection left unfed
        log.exception('Viewer %s: handing the plays of "%s" to recording %d failed', conn.id,
                      conn.channel_name, handing.recording_id)
        why = 'ChannelBin hit an error of its own handing the play to it. The log has it'
    _hand_over_failed(app, conn, handing, why)


def _hand_over_failed(app, conn: RelaySession, handing: Optional[_HandOver], why: str,
                      only=None, move: bool = True) -> None:
    """The plays of `conn` cannot carry on from a recording after all (`only`: just those
    plays, the connection and the rest staying as they are): each is moved to another channel
    if it can be and ended REASON_PREEMPTED if not, with the alert and the note on the
    recording's timeline a cut always had (preempt_for_account). `move` off ends them all."""
    if handing is None:
        return
    recording_id, account_id = handing.recording_id, handing.account_id
    moving, cut = [], []
    with _lock:
        if conn._handing is not handing or not conn.live or conn._finishing:
            return
        if only is None:
            conn._handing = None
            conn.preempted, conn.preempted_by, conn._closing = True, recording_id, True
        plays, can_move, first_cut = _cut_plays_locked(conn, move, only)
        for s in plays:
            if s.id in can_move:
                s._moving = True
                _claim_stretch_end(s, REASON_MOVED_FOR_RECORDING)
                moving.append(s)
            else:
                s.preempted, s.preempted_by = True, recording_id
                cut.append(s)
        # With `only`, a connection left with nobody on it or coming closes like any other.
        emptied = only is not None and _claim_close_locked(conn)
    if emptied:
        _close_connection(conn)
    detail = f'recording {recording_id} took the connection, and {why}'
    log.warning('Viewer %s: the %s of "%s" could not carry on from a recording (%s): %d moved to '
                'another channel if one is free, %d ended', conn.id, counted(len(plays), 'play'),
                conn.channel_name, why, len(moving), len(cut))
    if only is None:
        _finish(conn, REASON_PREEMPTED, detail=detail)
    for s in cut:
        _finish(s, REASON_PREEMPTED, detail=detail)
    if cut:
        _announce_quietly(app, [(s, s.channel_name, s.channel_id, None,
                                 not s.internal and s.id in first_cut) for s in cut],
                          recording_id, account_id)
    for s in moving:
        _move_for_recording(app, s, recording_id, account_id)


def _announce_hand_over(app, conn: RelaySession, handing: _HandOver, capture: _Capture) -> None:
    """Say on the timeline of the recording that took the seat what became of the plays it
    took it from. No alert: nobody was cut. A note that cannot be written is logged."""
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .database import DIAGNOSTICS, Account, Recording, add_recording_event
    from .db_utils import retry_on_locked
    recording_id = handing.recording_id
    watching = counted(len(plays_on(conn)), 'IPTV player')
    onto = ('this recording' if capture.recording_id == recording_id
            else f'the recording "{capture.name}", which was receiving it too')

    @retry_on_locked()
    def _note_hand_over_and_commit():
        if db.session.get(Recording, recording_id) is None:
            return
        account = db.session.get(Account, handing.account_id)
        account_name = account.name if account else f'account {handing.account_id}'
        add_recording_event(
            recording_id, DIAGNOSTICS,
            detail=(f'Took the connection {watching} had on "{conn.channel_name}" on '
                    f'{account_name}. They carried on from {onto}, and nobody was cut.'),
            extra={'kind': 'viewer_handed_over', 'channel_id': conn.channel_id,
                   'account_id': handing.account_id, 'rode_recording_id': capture.recording_id})
        db.session.commit()

    try:
        _note_hand_over_and_commit()
    except SQLAlchemyError:
        db.session.rollback()
        log.exception('Recording %d: could not write to its timeline that the IPTV players on '
                      '"%s" carried on from a recording', recording_id, conn.channel_name)


def _switch_to_recording(conn: RelaySession, capture: _Capture, sentence: str) -> bool:
    """Put `conn`, which has an ffmpeg and a seat of its own, on `capture`'s file, and give
    the seat up: for a login at its stream limit whose own recording started on the channel
    it is watching, where the play would otherwise end (_give_way_to_recordings). Everybody
    on the connection goes with it. False, with the connection untouched, when a play on it
    may not come from the recording's account. A file that cannot be read after the ffmpeg
    was stopped leaves the connection nothing to play: its plays then walk on, each by itself,
    as when a ride loses its recording. Needs an app context."""
    if _barred_from(conn, capture):
        return False
    with _lock:
        if (not _open_locked(conn) or conn.proc is None or conn.ride is not None
                or conn._handing is not None):
            return False
        handing = _HandOver(capture.recording_id, conn.account_id, time.monotonic(), awaited=False)
        proc, reader = _begin_hand_over_locked(conn, handing)
    _stop_detached(conn, proc, reader, REASON_HANDED_TO_RECORDING)
    taken = False
    try:
        taken = _take_up(conn, capture, sentence)
    finally:
        with _lock:
            if conn._handing is handing:
                conn._handing = None
        if taken:
            connlim.release(conn.account_id, 'viewer', conn.id)
        else:
            # The seat goes to the first play that can move (_connection_died).
            _connection_died(conn, REASON_RECORDING_QUIET,
                             f'The file of the recording "{capture.name}" could not be read.')
    return taken


# ── Failover and the reaper ────────────────────────────────────────────────────────────────

def _check(session: RelaySession) -> None:
    now = time.monotonic()
    with _lock:
        proc = session.proc
        conn = session.conn
        preempted = session.preempted
        state = session.state
        failing_over = session._failing_over or session._moving or session._carding
    if preempted and proc is not None:
        _finish(session, REASON_PREEMPTED,
                detail=f'recording {session.preempted_by} took the connection')
        return
    if conn is not None and not failing_over and not conn.live:
        # Nobody stays on a connection that has ended (_finish takes its plays with it).
        _finish(session, conn.reason or REASON_LAUNCH_FAILED, detail=conn.detail)
        return
    if session.ride is not None:
        # A connection reading a recording's file has no ffmpeg to judge and runs no live
        # checks: the recorder's verdict on that stream acts (section 8.2).
        _check_ride(session, now)
        return
    if (proc is None and conn is None) or failing_over:
        # No process to judge: the session is inside its launch window (start_session()
        # registers it before _launch() adopts the ffmpeg, so a reaper another viewer keeps
        # running sees it with launched_mono still 0.0), between members on a failover, or
        # moving off a connection a recording took. The launch or the move ends it itself
        # when the seat or the spawn fails.
        return
    if session.ring.dropped_unripe:
        _finish(session, REASON_BUFFER_TOO_SMALL,
                detail=f'{fmt_bytes(session.ring.dropped_unripe)} of the stream was lost: more '
                       f'than the {fmt_bytes(session.ring.capacity)} buffer holds arrived '
                       f'inside {session.ring.reserve:g}s.')
        return
    if session.ring.released_early and not session._reserve_short_logged:
        session._reserve_short_logged = True
        log.warning('Viewer %s: %s is playing on less than its %gs reserve - the %s buffer '
                    'filled, so the stream is going out early instead of being lost',
                    session.id, session.label, session.ring.reserve,
                    fmt_bytes(session.ring.capacity))
    if session.ring.dropped:
        _finish(session, REASON_CLIENT_TOO_SLOW,
                detail=f'{fmt_bytes(session.ring.dropped)} dropped unread')
        return
    # Idle is a fact about the IPTV player, so it is measured on the IPTV player's side of the ring: a chunk
    # the IPTV player could have taken and has not. A provider that stopped sending leaves nothing
    # releasable and is the stall branch's business below, never this one.
    untaken = session.ring.untaken_age(now)
    # A TV that said it paused is not an idle player. Its place in what is kept running out
    # is what ends the pause (_rewind_lost), and from then this counts again.
    if untaken > session.idle_timeout and not session.paused:
        _finish(session, REASON_IDLE, detail=f'nothing read for {untaken:.0f}s')
        return
    if now - session.started_mono > session.max_seconds:
        _finish(session, REASON_MAX_DURATION)
        return
    if _check_watching(session, now):
        return
    if conn is not None:
        # The channel's own checks are its connection's, made once for everyone on it. What
        # is left here is what the play itself has learned about the streams it left.
        since = now - session.launched_mono
        if session.failed_rounds and state == STATE_STREAMING and since > LADDER_RESET_SECONDS:
            session.failed_rounds = 0
        quiet = now - conn.last_data_mono if conn.last_data_mono is not None else None
        if (not session._played_checked and state == STATE_STREAMING
                and since > session.early_fail_window and not conn.ring.holding_source
                and quiet is not None and quiet <= conn.stall_timeout):
            session._played_checked = True
            if session.unconfirmed_left or session.dead_stream_keys:
                _stream_played(session)
        ride = conn.ride
        if conn.seen_video or (ride is not None and ride.state.seen_video):
            session.seen_video = True
        # A recording's file is the recorder's to judge, and it moves the recording itself.
        if (conn.no_picture and ride is None and conn._handing is None and _wants_picture(session)
                and now >= session._picture_ask_mono and not conn.ring.holding_source):
            _leave_for_a_picture(session, conn, now)
        return
    if state in OWN_PICTURE_STATES:
        _check_waiting(session, proc, now)
        return
    if session.combined is not None:
        _pip_engine().check(session, proc, now, state)
        return
    rc = proc.poll() if proc is not None else None
    if rc is not None:
        placeholder = _placeholder_verdict(session, rc, now)
        if placeholder:
            # What is held is the clip, none of it sent (_judge_arrival), and what came before it
            # still plays. With no hold, everything still in the ring is. The clock goes back
            # to what was sent, so the next channel does not start ten minutes of timestamps ahead
            # of the player.
            with _lock:
                # Its reader may still be draining the pipe: nothing more of it is queued.
                session._discard_proc = proc
                held = isinstance(session.ring, Ring) and session.ring.holding_source
                if held:
                    kept = _drop_held_locked(session, leaving=False)
                else:
                    kept = session.ring.size
                    sent_to = session.ring.clear()
                    if isinstance(session.ring, Ring):
                        session.clock.rewind(sent_to)
                        session.clip_bytes_kept_back += kept
                session._judged_proc = session._held_since = None
            if isinstance(session.ring, Ring):
                log.info('Viewer %s: %s of the offline clip on "%s" was kept back from the '
                         'player', session.id, fmt_bytes(kept), session.channel_name)
            if session.fan is not None and not held:
                # And what each play on the connection has not been sent of it yet.
                with _lock:
                    for viewer in session.ring.viewers():
                        unsent = viewer.ring.size
                        viewer.clock.rewind(viewer.ring.clear())
                        viewer.clip_bytes_kept_back += unsent
            _member_died(session, REASON_PLACEHOLDER, placeholder)
            return
        tail = mask_creds_in_text(read_stderr_tail(session.stderr_path))
        _roll_if_unresolved(session, tail)
        _member_died(session, REASON_FFMPEG_EXITED,
                     f'ffmpeg exited with code {rc}' + (f': {tail}' if tail else ''))
        return
    if state == STATE_STARTING:
        if now - session.launched_mono > CONNECT_TIMEOUT_SECONDS:
            tail = mask_creds_in_text(read_stderr_tail(session.stderr_path))
            _roll_if_unresolved(session, tail)
            _member_died(session, REASON_CONNECT_TIMEOUT, tail)
        return
    if session._judged_proc is proc and session.ring.holding_source:
        _judge_arrival(session, proc, now)
    if session.last_data_mono is not None and now - session.last_data_mono > session.stall_timeout:
        _member_died(session, REASON_NO_DATA, f'no data for {session.stall_timeout:.0f}s')
        return
    if (session.failed_rounds and state == STATE_STREAMING
            and now - session.launched_mono > LADDER_RESET_SECONDS):
        session.failed_rounds = 0
    if (not session._played_checked and state == STATE_STREAMING
            and now - session.launched_mono > session.early_fail_window):
        # Still delivering past the dead-stream window: the stream plays (the stall check above
        # has ruled out a feed gone quiet). Asked once per channel opened.
        session._played_checked = True
        if session.unconfirmed_left or session.dead_stream_keys:
            _stream_played(session)
    found = _live_verdict(session, now)
    if found is not None:
        _member_died(session, *found)
    elif (session.fan is None and session.no_picture and _wants_picture(session)
            and now >= session._picture_ask_mono):
        _leave_for_a_picture(session, None, now)    # a picture-in-picture picture's own ffmpeg


def _live_verdict(session: RelaySession, now: float) -> Optional[tuple]:
    """(REASON_*, detail) when a playing channel's stream reads wrong by one of the recorder's
    live checks, else None: too little new program across the slow window (a trickle, or the
    same video sent again after reconnects), program faster than real time across the fast
    window, or the video frame count standing while the rest keeps coming. Reads the play's
    stderr spool at most every SLOW_SAMPLE_SECONDS: the reaper serves every play every
    _REAP_INTERVAL, and a bounded tail read per play per tick buys nothing a sample every few
    seconds does not. A spool that cannot be read is a gap in the record, never a verdict."""
    if now - session.slow_read_mono < SLOW_SAMPLE_SECONDS:
        return None
    session.slow_read_mono = now
    slow, fast, video = session.slow_delivery, session.fast_delivery, session.video
    want_slow = slow is not None and slow.enabled
    want_fast = fast is not None and fast.enabled
    # Read whether or not a check wants them: play_readings() shows them while it plays.
    position = read_capture_content_position(session.stderr_path)
    frames = read_capture_frame_count(session.stderr_path)
    with _lock:
        session.readings.append((now, session.launched_mono, position, frames, session.bytes_in))
    if want_slow:
        verdict = slow.update(position, now, replayed_since=replay_reader(session.stderr_path))
        if verdict is not None:
            detail = slow_delivery_detail(verdict, slow.window_seconds)
            if verdict.kind == DELIVERY_REPLAYING:
                return REASON_REPLAYING, detail
            if verdict.kind != DELIVERY_TRICKLE:
                # Left as a trickle rather than raised, as the watchdog does: a raise here would
                # keep the play on the feed the check just gave up on.
                log.error('Viewer %s: a slow-delivery verdict of unknown kind "%s", left as a '
                          'trickle', session.id, verdict.kind)
            return REASON_TOO_SLOW, detail
    if want_fast:
        verdict = fast.update(position, now,
                              replayed_since=fast_replay_reader(session.stderr_path), frames=frames)
        if verdict is not None and isinstance(session.ring, Ring) and session.ring.holding_source:
            # Held as arriving like the offline clip, which ends by itself in seconds and is then
            # named for what it is. None of it is reaching the player meanwhile.
            verdict = None
        if verdict is not None:
            # Said here, while the spool exists: it goes when the play leaves this channel, and
            # ffmpeg's own line is what tells video read too fast from video stamped at the
            # wrong speed afterwards (dev/changelog/1916).
            log.warning('Viewer %s: fast delivery on "%s": %s. ffmpeg last said: %s', session.id,
                        session.channel_name, fast_delivery_detail(verdict),
                        read_capture_progress_line(session.stderr_path) or 'nothing')
            return REASON_TOO_FAST, fast_delivery_detail(verdict)
    if video is not None:
        arrived = video_frames_arrived(frames, session.stderr_path)
        if arrived:
            session.seen_video, session.no_picture = True, ''
        if video.update(arrived, session.bytes_in) == 'stopped':
            if arrived:
                return REASON_VIDEO_STOPPED, video_stopped_detail(video.stopped_seconds)
            # What that means is each play's own (_check): nothing, on a radio channel.
            session.no_picture = no_picture_detail(video.stopped_seconds)
    return None


def _wants_picture(session: RelaySession) -> bool:
    """Whether sound with no picture is a failure for this play: it has had a picture on some
    channel, or it is playing a game. Otherwise the channel may be a radio station, which plays."""
    return session.seen_video or session.event_id is not None


def _leave_for_a_picture(session: RelaySession, conn: Optional[RelaySession], now: float) -> None:
    """Move `session` off a channel that sends it sound and no picture (REASON_NO_PICTURE), when
    another channel can take it right now. When none can it stays: sound is better than nothing,
    and it asks again every NO_PICTURE_RECHECK_SECONDS. The channel is scored either way, once.

    Everyone on the connection goes together when all of them want a picture and have somewhere
    to go, which is what frees a one-connection account's seat for the next channel; a play that
    is content with the sound keeps the connection, and the others then leave one at a time. `conn`
    is None for a picture-in-picture picture, which shares its ffmpeg with nobody."""
    from .config import load_config
    session._picture_ask_mono = now + NO_PICTURE_RECHECK_SECONDS
    if session.app is None:
        return
    detail = (conn or session).no_picture
    with session.app.app_context():
        with _lock:
            aboard = [v for v in conn.ring.viewers() if v.live] if conn is not None else []
            others = [v for v in aboard if v is not session]
            together = (session in aboard and not conn._pending
                        and all(_wants_picture(v) and v.fails_over for v in aboard))
        if together and _all_can_leave(session, conn, others):
            with _lock:
                # Nobody joins from here on, and anybody who did meanwhile was not asked.
                together = (_open_locked(conn) and not conn._pending
                            and conn.ride is None and conn._handing is None
                            and {v.id for v in conn.ring.viewers()} == {v.id for v in aboard})
                conn._emptying = conn._emptying or together
            if together:
                _member_died(conn, REASON_NO_PICTURE, detail)
                return
        if session.fails_over:
            cfg = load_config()
            carriers = _carriers(session, cfg)
            found, _full = _find_next(session, cfg, lambda member: _viewer_standing(
                {member.account_id}, session.id, carriers).of(member) == connlim.SEAT_FREE)
            if found is not None:
                _member_died(session, REASON_NO_PICTURE, detail, leaving=conn)
                return
        score = _departure_score(session, REASON_NO_PICTURE, detail)
        if score:
            _queue_play(session.app, score)
    said = (f'"{session.channel_name}" sent sound and no picture, and no other channel could take '
            f'it, so it stayed on the sound.')
    if said not in session.notes:
        log.warning('Viewer %s: %s', session.id, said)
    _note_once(session, said)


def _sound_again(session: RelaySession, cfg: dict, refused: set) -> Optional[Play]:
    """A play of one of the channels `session` left for sending sound and no picture, for a walk
    that found nothing else, or None. One whose sound failed it too is not among them."""
    sound = session.sound_only - refused
    if not sound:
        return None
    again = _resolve_again(session, cfg, frozenset(
        (session.failed_ids | refused | session.same_stream_ids) - sound), session.event_id)
    return again if again is not None and again.member is not None and again.member.id in sound else None


def _placeholder_verdict(session: RelaySession, rc: int, now: float) -> str:
    """What a channel whose ffmpeg just exited sent, in words, when it was the provider's
    "channel offline" clip rather than the channel - far more program than the seconds it ran,
    then a clean exit, the recorder's rule (classify_placeholder_segment) - else ''. The
    content is the spool's last progress line, the run the time since this ffmpeg was adopted.
    An unreadable spool is "not evaluated", never the clip."""
    if not session.placeholder_ratio or rc != 0:
        return ''
    if session._judged_proc is not None and session.ring.holding_source:
        # Held as arriving like the clip, and now a clean exit: that is the clip. The burst's own
        # program and time say so, whatever came before it: over the whole run a clip that ended
        # two hours of the channel is nothing, and a slow connect hides one that opened it.
        arrival = session._arrival
        if arrival.content:
            return placeholder_detail(arrival.content, max(now - arrival.since, 0.1))
    content = read_capture_content_position(session.stderr_path)
    wall = now - session.launched_mono
    if not classify_placeholder_segment(content, wall, rc, True, session.placeholder_ratio):
        return ''
    return placeholder_detail(content, wall)


def _roll_if_unresolved(session: RelaySession, tail: Optional[str]) -> None:
    """The relay's ffmpeg died and its stderr says the stream host did not resolve: roll the
    list the launch was rendered from - the login's own, or the account's - as the recorder,
    the channel test and the preview do (DESIGN-account-providers.md §14.6). On a thread of
    its own, because the roll looks host names up and the reaper serves every play. Never
    raises: a diagnostic must not harm the stream it diagnoses."""
    from .account_links import is_resolution_failure, roll_host_for_channel
    if session.app is None or session.channel_id is None or not is_resolution_failure(tail):
        return
    app, channel_id, host_login_id = session.app, session.channel_id, session.host_login_id
    trigger = f'IPTV output play of {session.channel_name}'

    def _roll():
        with app.app_context():
            roll_host_for_channel(channel_id, trigger=trigger, host_login_id=host_login_id)

    threading.Thread(target=_roll, name=f'relay-roll-{session.id}', daemon=True).start()


#: The reasons a play leaves a channel that are a verdict on its feed, and so score the channel
#: it leaves (health_score.apply_play_health_observation), as a recording's departure for the
#: same verdict does. Every other end - the player leaving or idling, a recording taking the
#: seat, a move by hand (the person's answer, channel_avoids.act()), a shutdown - says nothing about the feed.
FEED_VERDICTS = (REASON_NO_DATA, REASON_TOO_SLOW, REASON_REPLAYING, REASON_TOO_FAST,
                 REASON_VIDEO_STOPPED, REASON_NO_PICTURE, REASON_PLACEHOLDER, REASON_FFMPEG_EXITED,
                 REASON_CONNECT_TIMEOUT)
#: The two the recorder weighs 1.0 whatever their length: categorical, and short by nature.
FLAT_VERDICTS = (REASON_PLACEHOLDER, REASON_TOO_FAST)
#: The ends that say nothing against the feed of the channel the play was on, and so credit it
#: for the time it played (health_score.apply_clean_play_health_observation): the player left,
#: idled or fell behind, a recording took the seat, a person turned the play, its channel, its
#: account or its login off, or the play ran its length (dev/changelog/1841).
CREDITED_ENDS = (REASON_CLIENT_GONE, REASON_CLIENT_TOO_SLOW, REASON_IDLE, REASON_MAX_DURATION, REASON_PREEMPTED, REASON_OWN_RECORDING, REASON_MOVED_FOR_RECORDING,
                 REASON_HANDED_TO_RECORDING, REASON_RECORDING_DONE, REASON_NOT_WATCHING,
                 REASON_DISABLED, REASON_NOT_PUBLIC, REASON_TAKEN_OFF, REASON_STOPPED, REASON_ACCOUNT_OFF,
                 REASON_REPLACED, REASON_LOGIN_OFF, REASON_LINEUP, REASON_ACCOUNTS, REASON_CATEGORY_HIDDEN)
#: The ends that credit nothing and are no verdict either: a move by hand (a person judged the
#: channel, and the stop-using dialog keeps what they said), a shutdown (no database write in the signal
#: handler), a play that never got going, the move or end that follows a verdict already scored,
#: the ends of ChannelBin's own pictures, which are no channel's stream, and a burst bigger than
#: the buffer, which cut the stream and is a cousin of the too-fast verdict.
UNCREDITED_ENDS = (REASON_BUFFER_TOO_SMALL, *MOVED_BY_PERSON, REASON_SHUTDOWN, REASON_LAUNCH_FAILED, REASON_FAILED_OVER,
                   REASON_NO_MEMBER, REASON_SCREEN_FAILED, REASON_SCREEN_GONE, REASON_WINDOW_OPENED,
                   REASON_PICTURE_FAILED, REASON_CARD_FAILED,
                   # A rider's connection was a recording's: the recorder credits and scores it.
                   *RIDE_ENDS)
#: How long a play must stay on a channel for the stretch to raise its score: a flip through the
#: channels earns nothing. Prod's first 113 plays had a median of 37 s and 89 under this
#: (dev/changelog/1841).
PLAY_CREDIT_MIN_SECONDS = 300
#: How long a stream may have sent nothing when the play leaves it and still earn the credit. A
#: viewer gives up on a frozen picture well before the stall check's 30 s, so a longer silence is
#: neither a verdict nor a clean play. Room above a live HLS feed's 6-10 s segment bursts.
PLAY_CREDIT_MAX_QUIET_SECONDS = 15


def _member_died(session: RelaySession, reason: str, detail: str,
                 leaving: Optional[RelaySession] = None) -> None:
    """The member being relayed stopped delivering: fail over inside the same response when
    the play is a group, a sports channel or a channel with a copy of its stream, with somebody
    left, else end the session by the
    member's reason. Either way a verdict on the feed scores the channel left - only once
    this call owns the end or the move: the reaper may judge an ffmpeg a stop by the player, a
    take-over or a preemption has just killed, and that channel did nothing wrong. `leaving` is the
    connection the verdict was on, for one a play reached by itself: off it by now, it stays put."""
    if session.fan is not None:
        _connection_died(session, reason, detail)
        return
    if not session.fails_over or session.app is None:
        score = _departure_score(session, reason, detail)
        if _finish(session, reason, detail=detail) and score:
            _queue_play(session.app, score)
        return
    with _lock:
        # The reaper judged an ffmpeg it read a moment ago. A play that has since gone to
        # ChannelBin's own clip, or is on its way to its card, has no channel left to fail over
        # from, and a failover beside that move would start a second clip nothing stops. One
        # being torn down was ended by someone else, and one a recording is moving off its
        # connection was killed by that move (preempt_for_account).
        if (session._failing_over or session._moving or session._carding or session.own_picture
                or not session.live or session._finishing
                or (leaving is not None and session.conn is not leaving)):
            return
        session._failing_over = True
        _claim_stretch_end(session, reason)
    try:
        departure = _judge_departure(session, reason, detail)
        held = (session.conn or session)._no_picture_held
        if reason == REASON_NO_PICTURE and departure is not None and held is not None:
            departure = departure._replace(holder=held)
        score = _departure_score(session, reason, detail, departure)
        if score:
            _queue_play(session.app, score)
        if departure is not None and departure.confirmed:
            _confirm_stream_down(session, departure)
        _failover(session, reason, detail, departure)
    except Exception as exc:                            # noqa: BLE001 - one play, never left half-moved
        with _lock:
            stranded = session.live and not session.on_channel and not session._finishing
        if not stranded:
            raise
        # _failover() had already stopped the channel: a play left live with no ffmpeg is
        # skipped by the reaper and would hold its seat for good, so it ends by name
        # (move_by_hand's guard).
        log.exception('Viewer %s: moving %s off a channel that %s failed', session.id,
                      session.label, _died_phrase(reason))
        _finish(session, REASON_LAUNCH_FAILED,
                detail=f'moving it to another channel failed: {mask_creds_in_text(str(exc))}')
    finally:
        with _lock:
            session._failing_over = False


def _connection_died(conn: RelaySession, reason: str, detail: str) -> None:
    """A shared connection's channel stopped delivering (dev/docs/DESIGN-shared-connection.md
    6): one failure, scored once, and then each play that was on it goes where its own play
    would go, a failover down its own list or its end by the channel's reason. Every play
    judges the departure against what it has learned itself, and they share the one score's
    holder. The seat goes straight to the first play that can move, in one step, so nothing
    else takes it between the connection's end and that play's next channel."""
    with _lock:
        if not conn.live or conn._finishing:
            return
        conn._closing = True
        viewers = []
        for viewer in conn.ring.leave_all():
            if viewer.conn is not conn or not viewer.live or viewer._finishing:
                continue
            viewer.conn = None
            viewer._failing_over = True
            _drop_held_locked(viewer)       # as _detach_locked()
            _claim_stretch_end(viewer, reason)
            _close_phase_locked(viewer)
            viewers.append(viewer)
        conn._last_on = list(viewers)
        _claim_stretch_end(conn, reason)
        launched = conn.launched_mono
    departures, holder = {}, conn._no_picture_held if reason == REASON_NO_PICTURE else None
    scored = holder is not None
    try:
        for viewer in viewers:
            departure = _judge_departure(viewer, reason, detail)
            if departure is not None:
                holder = departure.holder if holder is None else holder
                departure = departure._replace(holder=holder)
            departures[viewer.id] = departure
        scorer = next((v for v in viewers if not v.preview and v.app is not None), None)
        if scorer is not None and not scored:
            score = _departure_score(scorer, reason, detail, departures[scorer.id], launched=launched)
            if score:
                _queue_play(scorer.app, score)
        heir = next((v for v in viewers if v.fails_over and v.app is not None), None)
        if heir is not None:
            heir._handed_seat = connlim.hand_seat_to('viewer', conn.id, heir.id)
        _finish(conn, reason, detail=detail)
    except Exception:
        with _lock:
            for viewer in viewers:
                viewer._failing_over = False
        for viewer in viewers:
            _finish(viewer, REASON_LAUNCH_FAILED,
                    detail='ChannelBin hit an error of its own as its channel dropped. The log has it.')
        # Claimed for its end above, so nothing else would ever end it, and it would hold its seat.
        _finish(conn, REASON_LAUNCH_FAILED, detail='ChannelBin hit an error of its own as it dropped')
        raise
    for viewer in viewers:
        try:
            if not viewer.fails_over or viewer.app is None:
                _finish(viewer, reason, detail=detail)
                continue
            departure = departures[viewer.id]
            if departure is not None and departure.confirmed:
                _confirm_stream_down(viewer, departure)
            had_failed = conn.channel_id in viewer.failed_ids
            _failover(viewer, reason, detail, departure)
            if reason == REASON_RECORDING_ENDED and not had_failed:
                # The recording finished and no connection was free: the channel is fine and
                # only the seat was missing. It is passed over for this walk and no longer, so
                # a later move of the play may come back to it.
                viewer.failed_ids.discard(conn.channel_id)
        except Exception as exc:                        # noqa: BLE001 - one play, never the rest
            # As _member_died(): a play left live with nothing feeding it would never be
            # reaped, so it ends by name, and the others still get their turn.
            log.exception('Viewer %s: moving %s off a channel that %s failed', viewer.id,
                          viewer.label, _died_phrase(reason))
            if viewer.live and not viewer.on_channel:
                _finish(viewer, REASON_LAUNCH_FAILED,
                        detail=f'moving it to another channel failed: {mask_creds_in_text(str(exc))}')
        finally:
            with _lock:
                viewer._failing_over = False


class _Departure(NamedTuple):
    """What a play leaving a channel for a feed verdict knows about its stream
    (_judge_departure). `scope` is whose fact the departure's own read says it is, `stored`
    the scope its health observation is written with (the stream's once the stream is known
    dead), `holder` the list the play log puts that observation's ChannelEvent id in, for a
    later answer to raise; `confirmed` the earlier departures it proves were the stream's."""
    key: Optional[int]
    scope: str
    stored: str
    holder: list
    confirmed: list
    dead: bool


def _judge_departure(session: RelaySession, reason: str, detail: str) -> Optional[_Departure]:
    """Whose fact the death of the feed `session` is leaving was, and what the play now knows
    about its stream, through the judge a recording asks (stream_outcome.judge_departure(),
    DESIGN-provider-streams.md 4.3, 9); None for a reason that is no verdict on a feed. A
    refusal the account gave while it still held the connection a failover had just closed is
    the account's (_opened_too_soon). Updates the play's own memory; reads nothing."""
    from .database import SCOPE_ACCOUNT
    from .duplicate_streams import own_key
    from .stream_outcome import judge_departure
    if reason not in FEED_VERDICTS or session.channel_id is None:
        return None
    scope = SCOPE_ACCOUNT if _opened_too_soon(session, reason) else _departure_scope(reason, detail)
    key = (session.stream_key if session.stream_key is not None
           else own_key(session.channel_id))
    judged = judge_departure(session.dead_stream_keys, session.unconfirmed_left, key,
                             session.account_id, scope)
    return _Departure(key, scope, judged.stream_scope or scope, [], judged.confirmed,
                      key in session.dead_stream_keys)


def _confirm_stream_down(session: RelaySession, departure: _Departure) -> None:
    """The feed just left failed the way the same stream did on another account this play,
    so the stream itself is down: the earlier departures become facts about the stream
    (health_recompute.raise_scope, through the play log, after their own observations), and
    the play says so once."""
    from .database import SCOPE_STREAM
    holders = [d[1] for d in departure.confirmed if d[1] is not None]
    if holders and session.app is not None and not session.preview:
        _queue_play(session.app, {_SETTLE_KEY: {'holders': holders, 'scope': SCOPE_STREAM}})
    accounts = ', '.join(dict.fromkeys(d[2] for d in departure.confirmed))
    _note_once(session, f'"{session.channel_name}" failed on {session.account_name} the way the same '
                        f'stream did on {accounts}, so the stream itself is down and not either '
                        f'account. No other account\'s copy of it was tried.')
    log.warning('Viewer %s: "%s" failed on %s the way the same stream did on %s - the stream is '
                'down, and no other account\'s copy is tried', session.id, session.channel_name,
                session.account_name, accounts)


def _stream_played(session: RelaySession) -> None:
    """The channel `session` is on has been streaming past watchdog.early_fail_window_seconds
    since it was opened, the proof a recording's segment gives (note_stream_played): its
    stream is not dead, and a failure the play left on another account's copy of it for a
    reason nobody could place was that account's. Raised to the account's through the play
    log, and said once. Reads nothing: the reaper calls it."""
    from .database import SCOPE_ACCOUNT
    from .stream_outcome import stream_played
    if session.stream_key is None:
        return
    earlier = stream_played(session.dead_stream_keys, session.unconfirmed_left,
                            session.stream_key, session.account_id)
    if not earlier:
        return
    holders = [d[1] for d in earlier if d[1] is not None]
    if holders and session.app is not None and not session.preview:
        _queue_play(session.app, {_SETTLE_KEY: {'holders': holders, 'scope': SCOPE_ACCOUNT}})
    accounts = ', '.join(dict.fromkeys(d[2] for d in earlier))
    _note_once(session, f'The same stream is playing through {session.account_name}, so the failure '
                        f'on {accounts} was that account\'s trouble and not the stream\'s.')
    log.info('Viewer %s: the same stream plays through %s, so the failure on %s was that '
             'account\'s', session.id, session.account_name, accounts)


def _opened_too_soon(session: RelaySession, reason: str) -> bool:
    """Whether the channel being left failed to open on an account a failover had just closed a
    connection on (or one sharing a login with it), inside SETTLE_SECONDS of it: a refusal the
    provider gives while it still holds the old connection, which is the account's, not the
    channel's."""
    left = session._left
    return (reason in (REASON_FFMPEG_EXITED, REASON_CONNECT_TIMEOUT)
            and session.last_data_mono is None and left is not None
            and session.account_id in left[0]
            and session.launched_mono - left[1] < SETTLE_SECONDS)


def _departure_score(session: RelaySession, reason: str, detail: str,
                     departure: Optional[_Departure] = None, launched: Optional[float] = None) -> Optional[dict]:
    """The play-log entry carrying the health observation for the channel `session` is leaving
    when `reason` is a verdict on its feed, else None. Read before the move or the end clears the
    channel. Never for a browser preview, which feeds no score (app/preview.py), nor for a
    refusal an account gave while still letting go of its last connection. `departure` is what
    _judge_departure() concluded for a play that fails over: the observation is written with its
    scope, and its id lands in `departure.holder` for a later answer to raise."""
    if (reason not in FEED_VERDICTS or session.channel_id is None or session.app is None
            or session.preview):
        return None
    held = departure.holder if departure is not None else None
    if reason == REASON_NO_PICTURE:
        # Each play on the connection leaves for it, or stays, on its own; the channel did it once.
        with _lock:
            source = session.conn or session
            if source._no_picture_held is not None:
                return None
            held = source._no_picture_held = held if held is not None else []
    # `launched` is when a shared connection's ffmpeg started, for a play that joined it later.
    seconds = max(0.0, time.monotonic() - (session.launched_mono if launched is None else launched))
    if _opened_too_soon(session, reason):
        log.warning('Viewer %s: "%s" was refused %.1fs after a connection on account %s closed; '
                    'the account was still letting go of it, so the channel is not scored',
                    session.id, session.channel_name, seconds, session.account_id)
        return None
    score = {
        'channel_id': session.channel_id, 'reason': reason, 'words': _died_phrase(reason),
        'detail': detail, 'seconds_on_channel': seconds, 'flat': reason in FLAT_VERDICTS,
        'scope': departure.stored if departure is not None else _departure_scope(reason, detail)}
    if held is not None:
        score[_HOLDER_KEY] = held
    return {_SCORE_KEY: score}


def _departure_scope(reason: str, detail: str) -> str:
    """Whose fact a play's departure for a feed verdict is, through the classifier a
    recording's departure and a health test read (app/stream_outcome.py, dev/changelog/1883).
    The offline clip and a feed racing ahead are the stream's, the same on every account. An
    ffmpeg that exited or never connected is read from its own stderr, which `detail` carries:
    a refused login or a host that cannot be reached is the account's. Every other verdict has
    been seen from a dead stream and from one bad host, and is unconfirmed. Every member of
    FEED_VERDICTS is named; another reason is an error, never a default."""
    from .database import SCOPE_STREAM, SCOPE_UNCONFIRMED
    from .stream_outcome import departure_scope
    if reason in FLAT_VERDICTS:
        return SCOPE_STREAM
    if reason in (REASON_FFMPEG_EXITED, REASON_CONNECT_TIMEOUT):
        return departure_scope(detail)
    if reason in (REASON_NO_DATA, REASON_TOO_SLOW, REASON_REPLAYING, REASON_VIDEO_STOPPED,
                  REASON_NO_PICTURE):
        return SCOPE_UNCONFIRMED
    raise ValueError(f'{reason!r} is not a verdict on a feed')


def _login_pool(account_id: Optional[int]) -> frozenset:
    """`account_id` and every account sharing one of its logins: one provider-side connection
    pool (account_links.login_siblings). Needs an app context."""
    if account_id is None:
        return frozenset()
    from .account_links import login_siblings
    return frozenset({account_id} | set(login_siblings([account_id]).get(account_id, {})))


def _settle(session: RelaySession, member) -> None:
    """Wait out SETTLE_SECONDS from when the failover closed its last connection before opening
    `member`, when it is on that same account (or one sharing a login with it) and that account
    is at its limit: a provider still holding the closed connection refuses the new one, and the
    channel would be ruled out for the account's sake (2026-11-29 on prod). Nothing to wait for
    on another account, on one with a connection free, or for a channel a shared connection is
    already receiving, which the play joins and opens nothing for. Sleeps on the thread that moves the
    play, the reaper's for a feed death, as the launch after it already blocks there."""
    left = session._left
    if left is None or member.account_id not in left[0]:
        return
    wait = left[1] + SETTLE_SECONDS - time.monotonic()
    if wait <= 0 or not connlim.at_limit(member.account_id):
        return
    with _lock:
        # A connection about to open its own ffmpeg (one that read a recording's file until
        # the recording finished, _ride_over) is itself what is registered for the channel:
        # that is nothing to join, and it waits like any other open.
        own = _connections.get(member.id) is session
    if not own and receiving([member.id]):
        return
    log.info('Viewer %s: waiting %.1fs before opening "%s" - account %d is at its limit and '
             'closed a connection a moment ago', session.id, wait, member.name, member.account_id)
    time.sleep(wait)


def _failover(session: RelaySession, reason: str, detail: str,
              departure: Optional[_Departure] = None, leaving: Optional[RelaySession] = None,
              reopen: bool = False):
    """Take `session` off the channel it is on and onto the best one left, in place. The channel
    it lands on, or None when nothing would start: the play then ended REASON_NO_MEMBER; for a
    picture-in-picture channel went to its card, and for a sports channel to its waiting screen,
    both still live (`session.on_card`, `session.waiting`) and trying again by themselves. A
    plain channel whose copies could only not be seated ends on `reason` itself, with no alert.

    The other rows of the stream it left (duplicate_streams.same_stream_ids) are out of every
    walk. For a feed verdict, `departure` (_judge_departure) says whether one of them is tried,
    and when: the account's trouble moves to the same stream on another account before anything
    else, and again from there while the reasons stay the account's; a failure nobody can place
    tries other channels first (a copy of a stream that just died is most likely dead too,
    dev/docs/BUGS.md 2026-11-30 @ 04:21:29 PM) and then ONE copy, on an account that shares the
    least with this one; the stream's own trouble, or a stream this play found dead, tries none
    (DESIGN-provider-streams.md 4.3, 9, dev/changelog/1894). A move by hand (`departure` None)
    tries the stream's other rows last, every one, as the person asked only to leave a channel;
    never a row of a stream found dead. A channel on the account the failover just closed a
    connection on opens only once that account has had SETTLE_SECONDS to let go of it
    (_settle).

    `leaving` is the shared connection a move by hand asked to leave, compared in the same hold
    of the lock that takes the play off it: when it dropped first, _connection_died() is moving
    the play on the reaper's thread, and this raises LeftAlready with nothing changed. Two walks
    on one play put it on two connections, one of them held for nobody. `reopen` is
    move_by_hand()'s, applied in that hold so a refused move never leaves the ring held."""
    from .config import load_config
    from .database import SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED
    from .duplicate_streams import same_stream_ids

    from .alerts import create_alert, has_open_alert

    failed_id, failed_name = session.channel_id, session.channel_name
    failed_account, failed_account_name = session.account_id, session.account_name
    # Whether a copy of the stream left may still be tried, and when (every scope named).
    # Decided before the channel is stopped, so a scope nobody declared raises with the play
    # still on it.
    copy_first = False
    if departure is None:
        pass
    elif departure.dead:
        session.copy_owed.pop(departure.key, None)
    elif departure.scope == SCOPE_ACCOUNT:
        copy_first = True
    elif departure.scope == SCOPE_UNCONFIRMED:
        # Owed one copy, asked once nothing else plays: at this failover or a later one.
        session.copy_owed[departure.key] = _Owed(failed_id, failed_name, failed_account,
                                                 failed_account_name, departure.holder,
                                                 session.event_id)
    elif departure.scope == SCOPE_STREAM:
        raise ValueError('a departure the stream owns is a dead stream')
    else:
        raise ValueError(f'unknown observation scope {departure.scope!r}')
    with _lock:
        if leaving is not None and session.conn is not leaving:
            raise LeftAlready(moved_off_text(session.channel_name if session.conn is not None else ''), 409)
        session.failed_ids.add(failed_id)
        if reason == REASON_NO_PICTURE:
            session.sound_only.add(failed_id)
        else:
            session.sound_only.discard(failed_id)
        session._skips = []         # as _start_walk(): this walk's are its own
        if reopen:
            session.ring.hold_for_reader()
        old_proc, old_reader = session.proc, session.reader
        session.proc = session.reader = None
        _claim_leaving_end(session, reason)
        # The others on its connection stay; alone on it, the play takes the seat with it.
        left = _detach_locked(session, keep_seat=True)
    # At once, before anything that can raise: a connection claimed for its end and left
    # running would be one nothing ever closes.
    _close_connection(left)
    with session.app.app_context():
        cfg = load_config()
        _stop_detached(session, old_proc, old_reader, reason)
        session._left = (_login_pool(failed_account), time.monotonic())
        siblings = same_stream_ids(failed_id)
        session.same_stream_ids |= siblings
        if departure is not None:
            session.stream_rows[departure.key] = frozenset(siblings | {failed_id})
        dead_ids = frozenset().union(*(session.stream_rows.get(k, frozenset())
                                       for k in session.dead_stream_keys))
        # Channels this failover could not start: out of the walk. `busy` are the ones only
        # refused a seat (SeatRefused), which are out of this walk and no more: never failed_ids.
        refused, busy = set(), set()
        member, copy_note, moved_from = None, '', None
        if copy_first:
            member = _copy_after_failure(session, cfg, failed_id, refused, busy)
            if member is not None:
                moved_from = _Owed(failed_id, failed_name, failed_account, failed_account_name, None,
                                   session.event_id)
                copy_note = (f'"{failed_name}" {_died_phrase(reason)} on {failed_account_name}, '
                             f'which is that account\'s trouble and not the stream\'s, so it moved '
                             f'to the same stream on {_account_words(member)}.')
        play = None
        asked_owed = asked_last = asked_held = False
        while member is None:
            tried = frozenset(session.failed_ids | refused)
            play = _resolve_again(session, cfg, tried | session.same_stream_ids, session.event_id)
            nothing = play is None or play.member is None
            if nothing and departure is not None and session.copy_owed and not asked_owed:
                asked_owed = True
                member, moved_from = _owed_copy(session, cfg, refused, busy)
                if member is not None:
                    copy_note = (f'Nothing but another copy of the provider stream "{moved_from.name}" '
                                 f'was on could play {said_name(session.label)}, so it moved to that copy, on '
                                 f'{_account_words(member)}. That tries the stream once on '
                                 f'another account: if it fails there the same way, the stream '
                                 f'itself is down and no other account is tried.')
                    break
                continue
            if nothing and copy_first and not asked_held:
                # The copies passed by for the merged channel's other channels, before a dead stream.
                asked_held = True
                member = _copy_after_failure(session, cfg, failed_id, refused, busy, held_back=True)
                if member is not None:
                    moved_from = _Owed(failed_id, failed_name, failed_account, failed_account_name, None,
                                       session.event_id)
                    copy_note = (f'"{failed_name}" {_died_phrase(reason)} on {failed_account_name}, and nothing '
                                 f'else could play {said_name(session.label)}, so it moved to the same stream on '
                                 f'{_account_words(member)}.')
                    break
                continue
            if nothing and departure is not None and not asked_last:
                asked_last = True
                again, last_note = _last_resort(session, cfg, tried, departure.key)
                if again is not None:
                    play, copy_note = again, last_note
            elif nothing and departure is None and session.same_stream_ids - tried - dead_ids:
                # A move by hand that nothing else can take: another row of the stream it left
                # plays the same thing on a fresh connection.
                again = _resolve_again(session, cfg, tried | dead_ids, session.event_id)
                if again is not None and again.member is not None:
                    play = again
                    if again.member.id in session.same_stream_ids:
                        copy_note = (f'Nothing but another copy of the provider stream "{failed_name}" '
                                     f'was on could play {said_name(session.label)}, so it moved to that copy, '
                                     f'on {_account_words(again.member)}.')
            sound = (_sound_again(session, cfg, refused)
                     if play is None or play.member is None else None)
            if sound is not None:
                play, copy_note = sound, ''
            if play is not None and play.pip is not None and play.member is None:
                # Zero channels left is a card, never the end of the play
                # (dev/docs/DESIGN-pip-channels.md 8.3): it tries again by itself.
                log.warning('Viewer %s: "%s" %s and nothing else can play %s right now, so it shows '
                            'its card', session.id, failed_name, _died_phrase(reason), session.label)
                _note_once(session, f'"{failed_name}" {_died_phrase(reason)} and nothing else could '
                                    f'play, so it showed its card.')
                _put_on_card(session, play, cfg)
                return None
            # A sports channel's own play only: a picture-in-picture picture playing a game has
            # no screen of its own (its play goes to its card above), and a game a picture
            # resolves carries no sports channel to draw one for. A move by hand that finds
            # nothing is the person's to see as such (move_by_hand), never a trip to the screen.
            held = (_held_for(session, cfg, busy)
                    if (play is not None and play.member is None and play.sports
                        and play.served is not None and play.event_id is not None
                        and session.picture is None and reason not in MOVED_BY_PERSON)
                    else None)
            if held is not None and _put_on_screen(session, play, cfg, failed_name, reason, held):
                return None
            if (play is not None and play.member is None and play.copies and busy
                    and session.copies and reason not in MOVED_BY_PERSON):
                # A plain channel whose copies were passed over for want of a seat, not because
                # they died: the play ends as the channel alone would have, with no alert, and
                # says the copies had no connection free.
                rest = session.failed_ids - {failed_id}
                _finish(session, reason, detail=(
                    f'{detail + "; " if detail else ""}no other copy of its stream was on an account '
                    f'with a connection free' + (', and the rest had already failed' if rest else '')))
                return None
            if play is None or play.member is None:
                gone = 'the merged channel' if session.group_id is not None else 'the channel'
                why = play.why_none if play is not None else f'{gone} is no longer served'
                if play is not None and session.copies and departure is not None:
                    why = _copies_why(session, departure, why)
                detail = f'"{failed_name}" {_died_phrase(reason)}; {why}'
                if _finish(session, REASON_NO_MEMBER, detail=detail) and (play is None or play.fault):
                    source = f'feed:{session.feed_id}:no-member'
                    if not has_open_alert('FEED_NO_MEMBER', source):
                        create_alert('FEED_NO_MEMBER',
                                     f'IPTV output: nothing left to play for {said_name(session.label)}',
                                     body=f'An IPTV player watching {said_name(session.label)} was cut: {detail}.',
                                     source=source)
                return None
            member = play.member
            _settle(session, member)
            if not session.live:
                return None
            try:
                _launch(session, member, cfg, first=False)
            except FeedRefused as exc:
                log.warning('Viewer %s: cannot fail over to "%s": %s', session.id, member.name,
                            exc.message)
                if not session.live:
                    return None
                _launch_refused(session, member, exc, refused, busy)
                member, copy_note = None, ''
                continue
            session.copy_group_id = play.copy_group_id
        if member.id in session.sound_only:
            _note_once(session, f'Nothing with a picture could play it, so it went back to "{member.name}", '
                                f'which sends only sound.')
        same_stream = bool(copy_note)
        if moved_from is not None:
            session.copy_left_accounts.add(moved_from.account_id)
            if moved_from.holder is not None:
                # A move for a failure nobody could place: the copy's answer settles it.
                session.unconfirmed_left.setdefault(_stream_of(member), []).append(
                    (moved_from.account_id, moved_from.holder, moved_from.account_name))
        with _lock:
            if not session.live:
                return None
            session.state = STATE_STARTING
            session.last_data_mono = None
            if same_stream and copy_note not in session.notes:
                session.notes.append(copy_note)
            session.failovers.append(FeedMove(failed_name, member.name, reason,
                                              failed_account_name, session.account_name))
        why = _died_phrase(reason) + (f' ({detail})' if detail else '')
        log.warning('Viewer %s: "%s" %s - moved to "%s"%s', session.id, failed_name, why,
                    member.name, ', another copy of the same provider stream' if same_stream else '')

        if session.group_id is not None:
            # A sports channel has no group whose timeline could carry this. The move is in
            # the session's own history, which the dashboard shows, and in the log above.
            route, left = _move_route(failed_name, member.name, failed_account_name, session.account_name)
            _log_viewer_move(session.group_id, member.id,
                             f'An IPTV player watching through the IPTV output was moved {route}: {left} {why}.')
        return member


class _Owed(NamedTuple):
    """A copy move owed to, or made for, a stream a play left: the row whose feed died there,
    its name, its account and that account's name, the holder of the departure's score (None
    for the account's own trouble, which waits on no answer), and the game the play was on,
    since a copy owed to one game's channel is no answer for the next game."""
    channel_id: int
    name: str
    account_id: int
    account_name: str
    holder: Optional[list]
    event_id: Optional[int]


def _stream_of(channel):
    """duplicate_streams.row_key() for a loaded row."""
    from .duplicate_streams import row_key
    return row_key(channel)


def _forget_streams_locked(session: RelaySession) -> None:
    """A sports play going on to another game starts what it knows about streams over: which
    rows it keeps out of its walks, what it found down, which accounts it left, which copies it
    owes. A channel's trouble in one game says nothing about which channel carries the next.
    What still waits on an answer is kept, as a recording keeps it. Caller holds _lock."""
    session.same_stream_ids.clear()
    session.dead_stream_keys.clear()
    session.copy_left_accounts.clear()
    session.copy_owed.clear()
    session.last_resort_keys.clear()


def _owed_copy(session: RelaySession, cfg: dict, refused: set, busy: set) -> tuple:
    """(the copy opened, the _Owed it settles) for the newest stream this play left for a
    failure nobody could place and has not yet asked another account about, or (None, None)
    when no such copy would start. Each stream's debt is paid once, whether a copy started or
    none could: DESIGN-provider-streams.md 4.3's one more attempt, never a walk."""
    while session.copy_owed:
        key, owed = session.copy_owed.popitem()
        if key in session.dead_stream_keys or owed.event_id != session.event_id:
            continue
        member = (_copy_after_failure(session, cfg, owed.channel_id, refused, busy)
                  or _copy_after_failure(session, cfg, owed.channel_id, refused, busy, held_back=True))
        if member is not None:
            return member, owed
    return None, None


def _last_resort(session: RelaySession, cfg: dict, tried: frozenset, left_key) -> tuple:
    """(the play that takes one row of a stream this play found down earlier, the sentence
    saying so) when nothing else plays, or (None, ''). A verdict from earlier is a last resort,
    never a refusal, as for a group recording (.claude/rules/channel-groups.md): one row of each
    such stream, never each account in turn (RelaySession.last_resort_keys), and never of the
    stream the play is leaving now (`left_key`). A row that already failed this play stays out."""
    allow_keys = {k for k in session.dead_stream_keys
                  if k != left_key and k not in session.last_resort_keys}
    allow_ids = frozenset().union(*(session.stream_rows.get(k, frozenset()) for k in allow_keys))
    if not allow_ids - tried:
        return None, ''
    again = _resolve_again(session, cfg, tried | (session.same_stream_ids - allow_ids),
                           session.event_id)
    if again is None or again.member is None or again.member.id not in allow_ids:
        return None, ''
    session.last_resort_keys.add(_stream_of(again.member))
    return again, (f'Nothing else could play {said_name(session.label)}, so it tried "{again.member.name}" on '
                   f'{_account_words(again.member)} again, though its stream was found down earlier '
                   f'in this play: that is a last resort, never a refusal.')


def _account_words(channel) -> str:
    """How a play's notes name the account `channel` is on."""
    return channel.account.name if channel.account else f'account {channel.account_id}'


def _copies_why(session: RelaySession, departure: _Departure, why: str) -> str:
    """Why a plain channel's play has nothing left after its feed died, in the words of what
    the one-copy cap decided (DESIGN-provider-streams.md 4.3), in place of `why`, the walk's
    own answer, which cannot tell a copy left untried from one that failed."""
    from .database import SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED
    if departure.confirmed:
        return ('the same stream failed the same way on another account, so the stream itself is '
                'down and no other account\'s copy of it is tried')
    if departure.dead and departure.scope == SCOPE_STREAM:
        return ('that is the stream\'s own trouble, the same on every account, so no other '
                'account\'s copy of it is tried')
    if departure.dead:
        return ('the same stream was already found down on another account during this play, so '
                'no other account\'s copy of it is tried')
    if departure.scope in (SCOPE_ACCOUNT, SCOPE_UNCONFIRMED):
        return ('no other copy of its stream was left on an account it had not already tried, and '
                'none that is not reached through the same login and server')
    # The play is already off its channel here, so a scope nobody declared is logged, never
    # raised: the walk's own answer stands in.
    log.error('Viewer %s: no words for a departure of scope %r', session.id, departure.scope)
    return why


def _copy_after_failure(session: RelaySession, cfg: dict, failed_id: int, refused: set, busy: set,
                        held_back: bool = False):
    """Open another account's copy of the stream whose feed just died on `failed_id`, and
    return it, or None when none would start. The copies are recording_copies'
    copies_after_failure(), the list a recording's move draws from: usable now and inside the
    play's account list, never on an account this play already left by a copy move or a row it
    already tried, never one sharing both the login and the stream server, and for a group's
    pick only the rows its group may use (recording_copies.group_allows(), never a row failing
    its health checks, which a group has better members than), and for a play of a game never
    a row a "this copy only" answer keeps off it (channel_avoids.kept_off_rows(), as a
    recording's move leaves it out) while another would start; those rows are asked last
    (_copy_after_failure_pass()). The one sharing least goes
    first, then one on an account with a connection free, then the better score. One that
    will not start joins `refused` (and `busy`, when only its seat was refused) and the next is
    asked; the first that starts is the play's one move. `held_back` asks a group's copies that go
    after its other channels, once none of those is left. Needs an app context."""
    from . import db
    from .database import Channel, ChannelGroup
    from .channel_avoids import kept_off_rows
    from .recording_copies import group_allows
    failed = db.session.get(Channel, failed_id)
    if failed is None:
        return None
    group = (db.session.get(ChannelGroup, session.copy_group_id)
             if session.copy_group_id is not None else None)
    allows = group_allows(group)
    kept_off = frozenset(kept_off_rows(session.event_id))
    passes = (False, True) if kept_off else (False,)
    for kept_only in passes:
        copy = _copy_after_failure_pass(session, cfg, failed, allows, group, refused, busy,
                                        kept_off, kept_only, held_back)
        if copy is not None or not session.live:
            return copy
    return None


def _copy_after_failure_pass(session: RelaySession, cfg: dict, failed, allows, group, refused: set,
                             busy: set, kept_off: frozenset, kept_only: bool, held_back: bool = False):
    """One asking of _copy_after_failure(): over the rows no answer keeps off the game, or,
    with `kept_only`, over the kept-off rows alone, which are tried when nothing else would
    start (a last resort, as a recording's move has, recorder._move_live_to_stream_copy())."""
    from .audio_language import other_ids
    from .channel_groups import blocked_account_ids_now, is_last_resort
    from .recording_copies import copies_after_failure
    pairs = [(shared, c) for shared, c in copies_after_failure(
        failed, cfg, left_accounts=session.copy_left_accounts | {failed.account_id},
        tried_ids=frozenset(session.failed_ids | refused) | (frozenset() if kept_only else kept_off),
        blocked=blocked_account_ids_now(),
        allowed=play_accounts(feed_config(cfg), session.login_accounts))
        if allows(c) and (not kept_only or c.id in kept_off)]
    if group is not None:
        # A copy is the same stream, so in the same language: the group's other channels go first.
        other_language = other_ids([c.id for _shared, c in pairs], cfg=cfg)
        pairs = [(shared, c) for shared, c in pairs
                 if held_back == (is_last_resort(c) or c.id in other_language)]
    if not pairs:
        return None
    standing = _viewer_standing({c.account_id for _shared, c in pairs}, session.id,
                                _carriers(session, cfg))
    ranked = sorted(enumerate(pairs), key=lambda r: (
        r[1][0], standing.of(r[1][1]) != connlim.SEAT_FREE, r[0]))
    for _order, (_shared, copy) in ranked:
        _settle(session, copy)
        if not session.live:
            return None
        try:
            _launch(session, copy, cfg, first=False)
        except FeedRefused as exc:
            log.warning('Viewer %s: cannot move to the copy "%s" on account %d: %s', session.id,
                        copy.name, copy.account_id, exc.message)
            if not session.live:
                return None
            _launch_refused(session, copy, exc, refused, busy)
            continue
        return copy
    return None


def _launch_refused(session: RelaySession, member, exc: FeedRefused, refused: set, busy: set) -> None:
    """A walk's launch of `member` was refused and the play is still live: out of this walk
    (`refused`), and kept for the stretch the walk opens next (_note_skip). Refused only a seat
    (SeatRefused), it joins `busy` and nothing more, so a later walk may come back to it once the
    account frees up; any other refusal is a channel that would not start, which never plays
    again this play (failed_ids, dev/changelog/2017)."""
    refused.add(member.id)
    if isinstance(exc, SeatRefused):
        busy.add(member.id)
        _note_skip(session, member.name, exc.message)
    else:
        session.failed_ids.add(member.id)
        _note_skip(session, member.name, exc.message)


def _held_for(session: RelaySession, cfg: dict, busy: set) -> Optional[str]:
    """Why a sports play whose walk found nothing should wait on its screen, or None when it
    should end as before. Asked again with nothing ruled out: a channel that would play is one
    this play failed on (HELD_CHANNELS_FAILED) or could not take a seat for (HELD_NO_CONNECTION);
    nothing at all means the game is gone, blocked or left out, which ends the play by name."""
    ss = _screen_mod()
    found = _resolve_again(session, cfg, frozenset(), session.event_id)
    if found is None or found.member is None:
        return None
    return ss.HELD_NO_CONNECTION if found.member.id in busy else ss.HELD_CHANNELS_FAILED


def _put_on_screen(session: RelaySession, play: Play, cfg: dict, failed_name: str, reason: str,
                   held: str) -> bool:
    """Put `session`, a sports play with nothing left to play, back on its waiting screen in
    place, as a picture-in-picture play goes to its card: the TV sees an MPEG-TS discontinuity,
    and the screen says why (`held`). The caller has stopped its ffmpeg; its seat is given back
    here. Held HELD_CHANNELS_FAILED it asks again on the recorder's dead-stream ladder
    (_recheck_interval), as a recording of the game does (dev/changelog/1793), and says so in a
    FEED_NO_MEMBER alert; held HELD_NO_CONNECTION it is asked again when a seat frees, and the
    channels it could not seat are in that walk, never having counted as failed (SeatRefused). False, with nothing changed, when the screen
    cannot be made or drawn: the caller ends the play as before."""
    from .alerts import create_alert, has_open_alert
    ss = _screen_mod()
    row_id = play.served.row.id
    try:
        screen = _screen_of(play, cfg, held, always_relayed=session.always_relayed)
        path, still = _clip_for(cfg, row_id, screen)
    except Exception as exc:                            # noqa: BLE001 - the play then ends by name instead
        # ClipFailed, or a held screen asked of a play redirect mode now delivers (words_for
        # raises ValueError): either way the old end, never a live play with no ffmpeg.
        log.warning('Viewer %s: the waiting screen for %s could not be made, so the play ends: %s',
                    session.id, play.label, exc, exc_info=not isinstance(exc, _screen_mod().ClipFailed))
        return False
    failed = held == ss.HELD_CHANNELS_FAILED
    now = time.monotonic()
    with _lock:
        if not session.live or session._finishing:
            return True
        account_id = session.account_id
        _close_phase_locked(session)
        session.state = STATE_WAITING
        session.account_id = session.channel_id = session.group_id = session.event_id = None
        session.carrier_account_id = None
        session.channel_name = ''
        session.label = play.label
        session.sports_row_id = row_id
        session.preempted, session.preempted_by = False, None
        session.last_data_mono = None
        session._screen_since = session.last_recheck_mono = now
        session.returned_to_screen = True
        if failed:
            session.failed_rounds += 1
    _let_go(session, account_id)
    _tell_cut(session)
    session.ring.set_reserve(0.0)
    _set_screen(session, screen, path, still, held)
    session.recheck_seconds = _recheck_interval(session, cfg)
    if failed:
        log.warning('Viewer %s: "%s" %s and every other channel carrying %s has failed this play, '
                    'so it is back on the waiting screen and tries them again in %s', session.id,
                    failed_name, _died_phrase(reason), session.label,
                    fmt_duration(session.recheck_seconds))
        _note_once(session, 'Every channel carrying the game stopped working, so it went back to the '
                            'waiting screen and tried them again from there.')
        source = f'feed:{session.feed_id}:no-member'
        if not has_open_alert('FEED_NO_MEMBER', source):
            create_alert('FEED_NO_MEMBER', f'IPTV output: every channel carrying {said_name(play.label)} failed',
                         body=(f'An IPTV player watching {said_name(play.label)} is back on its waiting screen: '
                               f'"{failed_name}" {_died_phrase(reason)} and every other channel '
                               f'carrying the game had already failed. It tries them again on its '
                               f'own, every few minutes.'),
                         source=source)
    else:
        log.warning('Viewer %s: "%s" %s and every other channel carrying %s is on an account with no '
                    'connection free, so it is back on the waiting screen until one frees up',
                    session.id, failed_name, _died_phrase(reason), session.label)
        _note_once(session, 'Every other channel carrying the game was on an account with no '
                            'connection free, so it went back to the waiting screen until one freed up.')
    try:
        _launch_clip(session, path, cfg)
    except FeedRefused as exc:
        if session.live:
            _finish(session, REASON_SCREEN_FAILED, detail=exc.message)
        # _finish() announces no seat for a play that ended on its waiting screen.
        recheck_waiting(held_only=True)
        return True
    if still:
        _make_moving_later(session, cfg, screen, held)
    # The seat it held is free for a play waiting on one.
    recheck_waiting(held_only=True)
    return True


def _recheck_interval(session: RelaySession, cfg: dict) -> float:
    """How long a play on its waiting screen waits before asking again: SCREEN_RECHECK_SECONDS,
    or, while every channel carrying its game has failed it, the rung of the recorder's
    dead-stream ladder its run of failed rounds has reached (watchdog's, capped by
    watchdog.dead_stream_retry_max_delay_minutes), so a dead game is never hammered."""
    if session.screen_held != _screen_mod().HELD_CHANNELS_FAILED or not session.failed_rounds:
        return SCREEN_RECHECK_SECONDS
    from .watchdog import _dead_stream_retry_delay_minutes
    cap = (cfg.get('watchdog') or {}).get('dead_stream_retry_max_delay_minutes')
    return 60.0 * _dead_stream_retry_delay_minutes(session.failed_rounds, cap)


def _died_phrase(reason: str) -> str:
    """Why a play left a channel, as the words after the channel's name."""
    if reason == REASON_CONNECT_TIMEOUT:
        return 'sent nothing in time'
    if reason == REASON_FFMPEG_EXITED:
        return 'stopped delivering'
    if reason == REASON_NO_DATA:
        return 'stopped sending'
    if reason == REASON_TOO_SLOW:
        return 'slowed to a trickle'
    if reason == REASON_REPLAYING:
        return 'kept sending the same video again'
    if reason == REASON_TOO_FAST:
        return 'ran faster than real time'
    if reason == REASON_VIDEO_STOPPED:
        return 'lost its picture while the sound kept playing'
    if reason == REASON_NO_PICTURE:
        return 'sent sound and no picture'
    if reason == REASON_PLACEHOLDER:
        return 'sent the provider\'s "channel offline" clip'
    if reason == REASON_MOVED_BY_HAND:
        return 'was left by hand, from Watching now'
    if reason == REASON_MOVED_BY_TV:
        return 'was left by hand, from the TV'
    if reason == REASON_MOVED_ALONG:
        return 'was left by hand'
    if reason == REASON_RECORDING_ENDED:
        return 'was playing from a recording that finished'
    if reason == REASON_RECORDING_LEFT:
        return 'was playing from a recording that moved to another channel'
    if reason == REASON_RECORDING_FIRST:
        return 'was playing from a recording whose stream stalled twice'
    if reason == REASON_RECORDING_QUIET:
        return 'was playing from a recording that stopped receiving it'
    raise ValueError(f'No words for why a play left a channel: "{reason}"')


class FeedMove(NamedTuple):
    """One of a play's moves (RelaySession.failovers): the channels' names, why (a REASON_*) and
    the accounts' names as they were."""
    from_name: str
    to_name: str
    reason: str
    from_account: str = ''
    to_account: str = ''


def _move_route(from_name: str, to_name: str, from_account: str, to_account: str, whole: bool = True) -> tuple:
    """(the words after "moved", what to call the channel left) for one move: move_text()'s, and
    the merged channel's timeline's."""
    if from_name != to_name:
        return f'from "{from_name}" to "{to_name}"', f'"{from_name}"'
    if whole and from_account and to_account and from_account != to_account:
        return f'from "{from_name}" on {from_account} to "{to_name}" on {to_account}', 'the copy it left'
    return f'to another copy of "{to_name}"', 'the copy it left'


def move_text(from_name: str, to_name: str, reason: str, from_account: str = '', to_account: str = '',
              whole: bool = True) -> str:
    """One of a play's moves (a FeedMove's fields) as a sentence. The reason is a REASON_* code,
    which is never shown as it is (dev/docs/BUGS.md 2026-11-15 @ 03:51:40 PM). Two copies with one
    name are told apart by their accounts, which are the owner's to see: `whole` False (a TV on a
    login without full_refusals) is told "another copy" (dev/changelog/2302)."""
    route, left = _move_route(from_name, to_name, from_account, to_account, whole)
    lead = f'Moved {route}'
    if reason == REASON_MOVED_FOR_RECORDING:
        return f'{lead}: a recording needed the connection {left} was using.'
    if reason == REASON_MOVED_BY_HAND:
        return f'{lead} by hand, from Watching now.'
    if reason == REASON_MOVED_BY_TV:
        return f'{lead} by hand, from the TV.'
    if reason == REASON_MOVED_ALONG:
        return f'{lead} by hand.'
    return f'{lead}: {left} {_died_phrase(reason)}.'


# What a move by hand did with the play (MoveResult.outcome). What the stop-using dialog's answer
# kept is a separate fact, written before the move asks anything (channel_avoids.keep_off_channel,
# dev/changelog/2018).
MOVE_MOVED = 'moved'              # the play is on another channel
MOVE_ENDED = 'ended'              # nothing else would start, so the play ended
MOVE_TO_CARD = 'to_card'          # nothing else would start, so a picture-in-picture play shows its card
MOVE_STAYED = 'stayed'            # one of the others on the connection: nowhere to go, so it is where it was


class MoveAnswer:
    """The stop-using dialog's answer for a move: one of channel_avoids.KEEPS, which copies
    (channel_avoids.REACHES), why and the reminder. `like` also puts the channels like it after its
    game's others (app/channel_likeness.py): for Just this play, on the plays that move."""

    def __init__(self, choice: str, reach: str, reason: str, note: str = '', like: bool = False):
        self.choice, self.reach, self.reason, self.note, self.like = choice, reach, reason, note, like


class MoveResult:
    """What move_by_hand() did: the channel the play left, the name of the one it is on now ('' for
    MOVE_ENDED), one of the MOVE_* outcomes above, and the two channels' accounts' names. `others`
    is what became of each other play that was on the same connection and was to move too."""

    def __init__(self, from_id: int, from_name: str, to_name: str, outcome: str,
                 from_account: str = '', to_account: str = ''):
        self.from_id, self.from_name, self.to_name = from_id, from_name, to_name
        self.outcome = outcome
        self.from_account, self.to_account = from_account, to_account
        self.others: list[OtherMove] = []


class OtherMove(NamedTuple):
    """What a move did with one of the others on the connection: who it is (viewer_words()), one of
    the MOVE_* outcomes, the channel it is on now, and for MOVE_STAYED why it could not move."""
    who: str
    outcome: str
    to_name: str = ''
    why: str = ''


def viewer_words(session: 'RelaySession') -> str:
    """Who a play is, for the owner's pages: the TV's name or the player's address, and its login.
    Never said to a TV: no login is told who else is watching (DESIGN-shared-connection.md 12)."""
    who = session.device_name or session.client or 'A player'
    return f'{who} ({session.feed_login})' if session.feed_login else who


def connection_of(session: 'RelaySession') -> str:
    """The id of the shared connection a play is on or on its way to, '' for one that is on none
    (ChannelBin's own picture, two pictures combined, between channels). From memory."""
    with _lock:
        conn = session.conn or session._joining
        return conn.id if conn is not None else ''


def ride_of(session: 'RelaySession') -> Optional[dict]:
    """The recording whose file a play is read from, {'id', 'name', 'waiting'}, or None for a
    play on a provider connection or on none. `waiting` is a play whose connection a recording
    took and whose file is not being read yet: `name` is '' then, since a hand-over knows only
    the recording's id. From memory."""
    with _lock:
        conn = session.conn or session._joining
        if conn is None:
            return None
        if conn.ride is not None:
            return {'id': conn.ride.recording_id, 'name': conn.ride.name, 'waiting': False}
        if conn._handing is not None:
            return {'id': conn._handing.recording_id, 'name': '', 'waiting': True}
        return None


def uses_no_seat(session: 'RelaySession') -> bool:
    """Whether the shared connection a play is on holds no provider connection: it reads a
    recording's file, or gave its own up to a recording and waits for that file. False for a play
    on none. From memory."""
    return ride_of(session) is not None


def recording_viewers() -> dict:
    """{recording id: the live plays read from its file, who came first leading}, for the
    recording's page, its row on Home and the account's page. Plays of the IPTV output only: the
    website's player and a TV playing a recording are preview sessions. From memory."""
    with _lock:
        riding = [(c.ride.recording_id, c) for c in _connections.values() if c.live and c.ride is not None]
    out = {}
    for recording_id, conn in riding:
        plays = [s for s in plays_on(conn) if s.live]
        if plays:
            out.setdefault(recording_id, []).extend(plays)
    return out


def others_on(session: 'RelaySession') -> list:
    """The other plays on `session`'s shared connection, who came first leading. From memory."""
    conn = session.conn
    return [s for s in plays_on(conn) if s is not session and s.live] if conn is not None else []


def played_channels(session: 'RelaySession') -> dict:
    """{channel id: the game it played, or None} for every channel `session` has been on: each
    stretch's (dev/changelog/2017), its last stretch's game, and the one it is on now with the
    play's game. The stop-using dialog's answer is kept only for one of these, against the game
    that channel played (dev/changelog/2018)."""
    with _lock:
        out = {leg.channel_id: leg.event_id for leg in session.stretches}
        if session.channel_id is not None:
            out[session.channel_id] = session.event_id
    out.pop(None, None)
    return out


#: RelaySession.label and Play.label, which name a play in the log by its row.
_LABEL_RE = re.compile(r'(?:(?:merged |sports |picture-in-picture )?channel \d+ \((.*?)\)(: .*)?'
                       r'|(.*) \(Up next channel \d+\))', re.DOTALL)


def said_name(label: str) -> str:
    """A play's label as a person is told it: "Game feeds" for "merged channel 12 (Game feeds)",
    "NHL 1: Bruins at Sabres" for a sports channel's. The row number in it is the log's."""
    found = _LABEL_RE.fullmatch(label)
    if found is None:
        return label
    name, game, up_next = found.groups()
    return up_next if name is None else f'{name}{game or ""}'


def moved_off_text(now_on: str) -> str:
    """Why a move by hand off a channel the play has already left by itself does nothing."""
    return f'It had already moved to "{now_on}" by itself.' if now_on else 'It had already moved off it by itself.'


def move_by_hand(session_id: str, answer: Optional[MoveAnswer] = None,
                 expect_channel: Optional[int] = None,
                 reason: str = REASON_MOVED_BY_HAND, reopen: bool = False,
                 others: bool = False) -> MoveResult:
    """Take a live play off the channel it is playing and onto the next best one that plays what
    it asked for, as a failover does, at a person's word from Watching now (dev/changelog/1675).
    The channel it leaves is never returned to for the rest of the play (failed_ids); an answer
    kept for every copy of its stream keeps the play off those copies too (_copies_avoided). The
    answer itself is kept by the caller BEFORE it asks for the move
    (channel_avoids.keep_off_channel, dev/changelog/2018): nothing here writes it. None is Just
    this play. An answer that could not be kept is refused before anything moves. Needs an app
    context.

    `expect_channel` is the channel the person asked to leave: a play that has moved off it by
    itself since is refused, never moved again off a channel nobody judged. `reason` is which of
    MOVED_BY_PERSON asked. `reopen` says the player will ask for the play again to get the new
    channel (Ring.hold_for_reader()): one that will not is left with a stream that ends.

    Raises FeedRefused, with the play left exactly as it was, when there is nowhere to go: a
    single channel, ChannelBin's own picture, a play already changing what it plays, or no
    other channel that could take it right now. Only once another channel is found is the
    current one stopped - the provider allows one connection, so the two cannot overlap.

    `others` takes the other plays on its shared connection along (the owner's move,
    DESIGN-shared-connection.md 6): each goes to what its own play picks, with the same channels
    left out for the rest of it, and one with nowhere to go stays where it is
    (MoveResult.others). When every one of them can go, the connection closes and its seat goes
    with the play asked about (_all_can_leave); when one stays, the others need a seat elsewhere."""
    session = get_session(session_id)
    if session is None or not session.live:
        raise FeedRefused('That play has already ended.', 404)
    offer = move_offer(session)
    if offer == MOVE_NO_CHANNEL:
        raise FeedRefused('That play is showing ChannelBin\'s own picture, not a channel.', 409)
    if offer == MOVE_NOWHERE:
        raise FeedRefused(f'{said_name(session.label)} is a single channel, so there is no other one to switch to.', 409)
    if offer == MOVE_TWO_PICTURES:
        raise FeedRefused(f'{said_name(session.label)} plays two pictures, and each moves to another channel by '
                          f'itself when it drops.', 409)
    if offer != MOVE_OFFERED:
        raise ValueError(f'Unknown move offer "{offer}"')
    if answer is not None:
        from .channel_avoids import AvoidRefused, SOURCE_MOVE, check
        try:
            answer.note = check(answer.choice, answer.reach, answer.reason, answer.note, SOURCE_MOVE,
                                session.event_id is not None)
        except AvoidRefused as exc:
            raise FeedRefused(exc.message, exc.status) from exc
    # An answer kept for every copy of the stream says the stream itself is not wanted, so no play
    # it moves goes to another account's copy of it either (dev/changelog/1889).
    from_id = session.channel_id if expect_channel is None else expect_channel
    avoided = _copies_avoided(from_id, answer)
    along = others_on(session) if others else []
    asked_by = viewer_words(session)
    rode = ride_of(session) is not None
    parked, taken = [], set()
    marked = _mark_plays([session] + along, from_id, answer)
    try:
        done = _move_one(session, avoided, from_id, reason, reopen, along, parked)
    except FeedRefused:
        # Left as it was, the mark too.
        _unmark_plays(marked, from_id)
        raise
    finally:
        # Whatever became of the play asked about, one taken off its connection for it is owed
        # its own move: nothing else would ever start it again.
        taken = {s.id for s, _added in parked}
        for viewer, _added in parked:
            _note_once(viewer, _along_note(from_id, viewer, asked_by, rode))
        told = {s.id: _move_parked(s) for s, _added in parked}
    for viewer in along:
        if viewer.id in taken:
            if told[viewer.id] is not None:
                done.others.append(told[viewer.id])
            continue
        if not viewer.live or viewer.channel_id != from_id:
            continue    # it left by itself meanwhile
        if move_offer(viewer) != MOVE_OFFERED:
            done.others.append(OtherMove(viewer_words(viewer), MOVE_STAYED, viewer.channel_name,
                                         f'{move_why(viewer)}.'))
            continue
        try:
            went = _move_one(viewer, avoided, from_id, REASON_MOVED_ALONG, False)
        except FeedRefused as exc:
            if not viewer.live or viewer.channel_id != from_id:
                continue
            done.others.append(OtherMove(viewer_words(viewer), MOVE_STAYED, viewer.channel_name, exc.message))
            continue
        _note_once(viewer, _along_note(from_id, viewer, asked_by, rode))
        if not _went_away(viewer):
            done.others.append(OtherMove(viewer_words(viewer), went.outcome, went.to_name))
    return done


def _mark_plays(plays, from_id: int, answer: Optional[MoveAnswer]) -> list:
    """Keep on each of `plays` that `from_id` is marked for its game, for a Just this play answer
    that asks for the channels like it too: [(play, game)] newly marked. Any other answer's mark is
    kept with the game (channel_avoids.act())."""
    from .channel_avoids import KEEP_PLAY
    if answer is None or answer.choice != KEEP_PLAY or not answer.like:
        return []
    out = []
    with _lock:
        for play in plays:
            if play.event_id is not None and from_id not in play.like_marks.get(play.event_id, ()):
                play.like_marks.setdefault(play.event_id, set()).add(from_id)
                out.append((play, play.event_id))
    return out


def _unmark_plays(marked: list, from_id: int) -> None:
    with _lock:
        for play, event_id in marked:
            play.like_marks.get(event_id, set()).discard(from_id)


def _went_away(viewer: RelaySession) -> bool:
    """Whether a play ended because its player left, which is not the move's doing."""
    return not viewer.live and viewer.reason == REASON_CLIENT_GONE


def _along_note(from_id: int, viewer: RelaySession, asked_by: str, rode: bool) -> str:
    """What Watching now and Recent plays say on a play the owner moved along with another.
    `rode`: the two were watching from a recording, not on a provider connection."""
    with _lock:
        left = next((leg.channel_name for leg in reversed(viewer.stretches) if leg.channel_id == from_id), '')
    return f'Moved off "{left}" along with {asked_by}, who was ' \
           f'{"watching from the same recording" if rode else "on the same connection"}.'


def _move_one(session: RelaySession, avoided: set, expect_channel: Optional[int], reason: str,
              reopen: bool, along: Optional[list] = None, parked: Optional[list] = None) -> MoveResult:
    """Move one live play off `expect_channel`, as move_by_hand() words it. `avoided` are the
    copies it is kept off too. With `along` (the others that are to move as well), the ones that
    can all leave with it are taken off the connection first and put in `parked` as (play, the
    channels it was newly kept off): the caller owes each its own move (_move_parked)."""
    busy = FeedRefused('That play is changing channel right now. Try again in a moment.', 409)
    if session.app is None or not session._swap_lock.acquire(blocking=False):
        raise busy
    try:
        with _lock:
            gone_from = expect_channel is not None and session.channel_id != expect_channel
            now_on = session.channel_name
            free = (not gone_from and session.live and not session._failing_over and not session._moving
                    and not session._carding and not session._finishing and session.on_channel
                    and session.state in (STATE_STARTING, STATE_STREAMING))
            if free:
                # The failover guard: the reaper and a dying member leave the play alone while
                # it changes channel, as they do for any failover.
                session._failing_over = True
            conn, own = session.conn, True
        if gone_from:
            raise FeedRefused(moved_off_text(now_on), 409)
        if not free:
            raise busy
        from_id, from_name, from_account = session.channel_id, session.channel_name, session.account_name
        # The copies join the channels it never returns to, and leave again if the move is refused.
        with _lock:
            added = avoided - session.failed_ids
            session.failed_ids |= added
        try:
            if not (along and _park_along(session, along, avoided, parked)):
                try:
                    _next_channel_or_refuse(session)
                finally:
                    # The connection can end by itself while that reads: _connection_died() then
                    # moves the play, the flag and the channels ruled out are its own, and the
                    # channel it lands on is not the one anybody asked to leave.
                    with _lock:
                        own = conn is None or session.conn is conn
                        now_on = session.channel_name if session.conn and session.channel_id != from_id else ''
                    if not own:
                        raise LeftAlready(moved_off_text(now_on), 409)
            # The channel _failover() returns belongs to a session it has closed: the play's
            # own fields carry the name.
            moved = _failover(session, reason, '', leaving=conn, reopen=reopen) is not None
        except FeedRefused as exc:
            own = own and not isinstance(exc, LeftAlready)
            if own:
                with _lock:
                    session.failed_ids -= added
            raise
        except Exception as exc:                        # noqa: BLE001 - one play, never left half-moved
            if session.on_channel:
                raise
            # _failover() had already stopped the channel: a play left live with no ffmpeg
            # is skipped by the reaper and would hold its seat forever, so it ends by name.
            log.exception('Viewer %s: moving %s off "%s" by hand failed', session.id,
                          session.label, from_name)
            _finish(session, REASON_LAUNCH_FAILED,
                    detail=f'moving it off "{from_name}" failed: {mask_creds_in_text(str(exc))}')
            moved = False
        finally:
            if own:
                with _lock:
                    session._failing_over = False
    finally:
        session._swap_lock.release()
    if not moved:
        return MoveResult(from_id, from_name, '', MOVE_TO_CARD if session.live and session.on_card else MOVE_ENDED)
    return MoveResult(from_id, from_name, session.channel_name, MOVE_MOVED, from_account, session.account_name)


def _park_along(session: RelaySession, along: list, avoided: set, parked: list) -> bool:
    """Take every play in `along` off `session`'s connection, so `session` is alone on it and its
    move closes it and takes its seat. False, with nothing changed, unless all of them and
    `session` have a channel to go to with that seat freed: on accounts of one connection each,
    the usual case, the next channel is only free once everyone has left this one. The plays are
    added to `parked` between channels, as a dying connection leaves them (_connection_died)."""
    claimed = []
    conn = session.conn
    try:
        for viewer in along:
            if (move_offer(viewer) != MOVE_OFFERED or viewer.app is None
                    or not viewer._swap_lock.acquire(blocking=False)):
                return False
            with _lock:
                free = (viewer.conn is conn and viewer.live and not viewer._failing_over
                        and not viewer._moving and not viewer._carding and not viewer._finishing)
                if free:
                    viewer._failing_over = True
                    added = avoided - viewer.failed_ids
                    viewer.failed_ids |= added
                    claimed.append((viewer, added))
            if not free:
                viewer._swap_lock.release()
                return False
        if conn is None or not _all_can_leave(session, conn, [v for v, _added in claimed]):
            return False
        with _lock:
            # Someone who tuned in meanwhile keeps the connection open, and its seat with it.
            on_it = {s.id for s in conn.ring.viewers()}
            if (not _open_locked(conn) or conn._pending
                    or on_it != {session.id} | {v.id for v, _added in claimed}):
                return False
            for viewer, _added in claimed:
                _claim_leaving_end(viewer, REASON_MOVED_ALONG)
                _detach_locked(viewer)
            conn._emptying = True
            parked.extend(claimed)
        return True
    finally:
        if not parked:
            with _lock:
                for viewer, added in claimed:
                    # One no longer on it is being moved by _connection_died(), whose flag it is.
                    if viewer.conn is conn:
                        viewer.failed_ids -= added
                        viewer._failing_over = False
            for viewer, _added in claimed:
                viewer._swap_lock.release()


def _all_can_leave(session: RelaySession, conn: RelaySession, others: list) -> bool:
    """Whether `session` and each of `others` could be on another channel once `conn` is closed
    and its seat is free: each by its own list, a channel one of them goes to being free for the
    rest to join. It counts one seat an account, so it says no rather than guess when two of them
    would need two seats on one. Reads only."""
    from .config import load_config
    cfg = load_config()
    joined, used = set(), set()

    def can_take(viewer, member) -> bool:
        if member.id in joined:
            return True
        if (member.account_id in used
                or _viewer_standing({member.account_id}, conn.id, _carriers(viewer, cfg)).of(member)
                != connlim.SEAT_FREE):
            return False
        joined.add(member.id)
        used.update(_login_pool(member.account_id))
        return True

    return all(_find_next(viewer, cfg, lambda member, v=viewer: can_take(v, member))[0] is not None
               for viewer in (session, *others))


def _move_parked(viewer: RelaySession) -> Optional[OtherMove]:
    """Move a play _park_along() took off its connection, and end it by name if that fails: a
    play left live with nothing feeding it would never be reaped. None for one whose player left
    meanwhile. Never raises."""
    try:
        onto = _failover(viewer, REASON_MOVED_ALONG, '')
        moved = onto is not None
    except Exception as exc:                            # noqa: BLE001 - one play, never the rest
        log.exception('Viewer %s: moving %s along with another play failed', viewer.id, viewer.label)
        moved = viewer.live and viewer.on_channel
        if viewer.live and not viewer.on_channel:
            _finish(viewer, REASON_LAUNCH_FAILED,
                    detail=f'moving it to another channel failed: {mask_creds_in_text(str(exc))}')
    finally:
        with _lock:
            viewer._failing_over = False
        viewer._swap_lock.release()
    if moved:
        return OtherMove(viewer_words(viewer), MOVE_MOVED, viewer.channel_name)
    if _went_away(viewer):
        return None
    return OtherMove(viewer_words(viewer), MOVE_TO_CARD if viewer.live and viewer.on_card else MOVE_ENDED)


def _copies_avoided(from_id: int, answer: Optional[MoveAnswer]) -> set:
    """The other rows of the stream a move leaves that its answer covers: every copy for an answer
    kept for every copy (anything but Just this play), none otherwise."""
    from .channel_avoids import KEEP_PLAY, REACH_STREAM
    if answer is None or answer.choice == KEEP_PLAY or answer.reach != REACH_STREAM:
        return set()
    from .duplicate_streams import same_stream_ids
    return set(same_stream_ids(from_id))


def _next_channel_or_refuse(session: RelaySession) -> None:
    """Raise FeedRefused unless another channel could take the play right now: one that plays
    what it asked for, on the play's own account or one with a connection free. Asked before
    anything is stopped, so a refusal leaves the play on the channel it is on.

    A channel on a full account is passed over and the next one asked, down the whole ranking,
    as _failover() itself does when a seat is refused and as a tune-in does (_seat_for). The
    top of resolve_play()'s answer is not enough: a sports channel's walk prefers a free
    account only among one channel's copies, never across channels, so a better-ranked channel
    on a full account came first while channels on free accounts sat further down
    (dev/docs/BUGS.md 2026-12-13 @ 03:20:25 PM)."""
    from .config import load_config
    cfg = load_config()

    def can_take(member) -> bool:
        # Its own seat goes with it inside the account; a play sharing its connection has
        # none to take, and is asked like any channel on another account.
        if (member.account_id == session.account_id
                and (_seat_id(session) != session.id or connlim.seat_of('viewer', session.id) is not None)):
            return True
        return (_viewer_standing({member.account_id}, session.id, _carriers(session, cfg)).of(member)
                == connlim.SEAT_FREE)

    found, full = _find_next(session, cfg, can_take)
    if found is not None:
        return
    stays = f'It stays on "{session.channel_name}".'
    if not full:
        raise FeedRefused(f'No other channel can play {said_name(session.label)} right now. {stays}', 409)
    first = full[0]
    account = first.account.name if first.account else f'account {first.account_id}'
    if len(full) == 1:
        raise FeedRefused(f'The only other channel that could play it now, "{first.name}", is on '
                          f'{account}, which has no connection free. {stays}', 409)
    accounts = {m.account_id for m in full}
    if len(accounts) == 1:
        raise FeedRefused(f'The {len(full)} other channels that could play it now are all on {account}, '
                          f'which has no connection free. {stays}', 409)
    raise FeedRefused(f'The {len(full)} other channels that could play it now are on {len(accounts)} '
                      f'accounts, none with a connection free; the first is "{first.name}" on '
                      f'{account}. {stays}', 409)


def _find_next(session: RelaySession, cfg: dict, can_take) -> tuple:
    """(the first channel down `session`'s own list that `can_take(channel)` says it could play
    now, or None; the ones passed over for want of a connection). Reads only."""
    # Rows of a stream this play found dead are no next channel: _failover() never moves a
    # play by hand onto one, so counting one here would stop the channel and end the play.
    with _lock:
        dead_ids = frozenset().union(*(session.stream_rows.get(k, frozenset())
                                       for k in session.dead_stream_keys))
    exclude = set(session.failed_ids | dead_ids | {session.channel_id})
    full = []
    while True:
        with _noting_left_out(session):
            play = _resolve_again(session, cfg, frozenset(exclude), session.event_id)
        # A member already excluded would loop here forever; it is no next channel either.
        if play is None or play.member is None or play.member.id in exclude:
            return None, full
        if can_take(play.member):
            return play.member, full
        full.append(play.member)
        exclude.add(play.member.id)


def stretches_now(session: 'RelaySession') -> list:
    """Copies of the play's stretches as they stand, the open one timed to now, for Watching now
    (dev/changelog/2017). Copies, so a page reads them with no lock held."""
    now = time.monotonic()
    with _lock:
        legs = list(session.stretches)
        out = [replace(leg, skipped=list(leg.skipped)) for leg in legs]
        open_leg = session._leg
    for copy, leg in zip(out, legs):
        if leg is open_leg and copy.started_mono:
            copy.seconds = max(0.0, now - copy.started_mono)
    return out


def stretch_left_text(reason: Optional[str]) -> str:
    """Why a play left one of its channels, as a sentence: the play's own end words for the
    reason, which every REASON_* has. '' for a stretch nobody claimed an end for (still playing,
    or a teardown that crashed); an unknown code, from a row written by another version, is
    logged and says nothing rather than show a code (dev/docs/BUGS.md 2026-11-15 @ 03:51:40 PM)."""
    if reason is None:
        return ''
    if reason in REASON_TEXT:
        return REASON_TEXT[reason]
    log.warning('Output feed: no words for why a play left a channel: "%s"', reason)
    return ''


def _moves_note(session: 'RelaySession') -> str:
    """What a play's line in Recent plays says about its moves, or ''. A sports channel has no
    group timeline to keep them in, so the line is where each move's reason outlives the play."""
    return ' '.join(move_text(*move) for move in session.failovers)


def _note_once(session: 'RelaySession', sentence: str) -> None:
    """Keep `sentence` on the play, once however often its cause repeats (a waiting screen is
    redrawn at every re-check)."""
    with _lock:
        if sentence in session.notes:
            return
        session.notes.append(sentence)
        # Its line was made without this. Until the writer takes it, it can still say it.
        if session._line is not None and any(entry is session._line for entry in _play_queue):
            session._line['message'] = f'{session._line["message"]} {sentence}'


def play_notes(session: 'RelaySession') -> str:
    with _lock:
        return ' '.join(session.notes)


# ── This module and app/preview.py ─────────────────────────────────────────────────────────
#
# Both hold sessions that own an ffmpeg and a provider connection, and both name the same
# functions for it. Read side by side on 2026-12-26 (dev/changelog/2365):
#
# * ONE mechanism, shared: the reaper thread (app/session_reaper.py). What each asks of a
#   provider is shared below both already: proc_utils.input_args() for the connect, and
#   connection_limits for the seat.
# * Each module's own, ON PURPOSE - do not merge these:
#   - `_launch`: the relay stream-copies to a pipe for one member of a walk, takes a viewer
#     seat through the play's carriers and can be asked again for the next member; the preview
#     writes a rolling HLS window to a folder for one watched session per owner. Two products.
#   - `_check`: the relay judges a ring, an IPTV player's reading and the recorder's live
#     checks (tests/test_stream_check_parity.py holds those to the recorder's); the preview
#     judges a playlist appearing and a browser's polling.
#   - `_finish`, `stop_all`: each tears down what only it holds (the ring, samples, the
#     picture-in-picture engine and the screen clips here; the HLS folder there).
#   - `preempt_for_account`: a play may move to another channel and tells the person twice; a
#     preview just ends.
#   - `_prune_ended_locked`: the newest ended plays here, the newest per owner there.
#   - `get_session`: one line over each module's own dict.
# * NOT the same and not on purpose: `_roll_if_unresolved`. The preview's also stamps a login
#   whose credentials the server refused (account_links.note_refusal_for_holder()), as the
#   recorder's watchdog and the channel test do. The relay's does not. It is in the backlog
#   with what has to be measured first.

def _reaper_work_locked() -> Optional[list]:
    """Every live session, the plays and the picture-in-picture pictures, for the reaper's
    turn; None when there is none and the engine holds no pair either, which ends the thread
    (session_reaper.SessionReaper). A pair with no session left is still the engine's to
    close after its linger, so it keeps the thread on an empty list."""
    live = _all_live_locked()
    if not live and _pip_engine().idle_locked():
        return None
    return live


def _reap_turn() -> None:
    """What the reaper tends after the sessions, each turn: the picture-in-picture engine,
    plays that give way to a login's own recording, and the samples being taken. One failing
    does not stop the next."""
    try:
        _pip_engine().tick()
    except Exception:                               # noqa: BLE001 - the turn must outlive the engine's failure
        log.exception('Picture in picture: the engine\'s turn failed')
    try:
        _note_duplicates()
    except Exception:                               # noqa: BLE001 - the turn must outlive one part's failure
        log.exception('IPTV output: looking for connections a recording is receiving too failed')
    if _own_starting:
        try:
            _give_way_to_recordings()
        except Exception:                           # noqa: BLE001 - the turn must outlive one part's failure
            log.exception('IPTV output: making room for a login\'s own recording failed')
    try:
        _tend_commercials()
    except Exception:                               # noqa: BLE001 - the turn must outlive one part's failure
        log.exception('IPTV output: looking for channels to check for commercials failed')
    if _samples:
        try:
            _tend_samples(folder=True)
        except OSError as exc:
            log.warning('A play\'s sample could not be tended: %s', exc)


#: The relay's reaper: session_reaper's one loop over this module's sessions, `_check` and
#: `_reap_turn` (dev/changelog/2365). The preview has its own instance over its own.
_reaper = SessionReaper('relay-reaper', _lock, lambda: _REAP_INTERVAL, _reaper_work_locked,
                        lambda session: _check(session), turn=lambda: _reap_turn(), noun='Viewer')


def _ensure_reaper():
    # A sample kept after the last play ended waits for the next play's reaper to go.
    if _samples:
        _tend_samples()
    _reaper.ensure()


def wait_for_reaper(timeout: float = 5.0) -> bool:
    return _reaper.wait(timeout)


# ── The waiting screen ─────────────────────────────────────────────────────────────────────
#
# A sports channel with no game to play shows its waiting screen instead of refusing the play
# (dev/changelog/1534, the picture app/sports_screen.py): ChannelBin's own clip, looped by an
# ffmpeg that writes into the same ring through the same reader, so idle, max duration, the
# IPTV player leaving and every other end work as they do for a relay. It takes no provider
# seat and is not counted against max_viewers (the play still shows on Watching now). Every
# SCREEN_RECHECK_SECONDS it asks again: in proxy mode a game that has come on takes a slot and a
# seat and is put on in place of the clip, as a failover puts on a member; a game that cannot
# get one, or words that changed, swap the clip in place. One swap at a time per play
# (`_swap_lock`), never under `_lock`, never inside a database unit.

def _screen_mod():
    from . import sports_screen
    return sports_screen


def _screen_of(play: Play, cfg: dict, held: str = None, always_relayed: bool = False):
    """The waiting screen `play` shows now. A few queries (sports_screen.screen_for).
    `always_relayed` is a play relayed in every mode (relays_for)."""
    fcfg = feed_config(cfg)
    before, _after = sports_window(fcfg)
    # The screen's words follow how this play is delivered, so mixed mode's sports channel,
    # which is relayed, says the game starts by itself.
    mode = (MODE_PROXY if play.preview or always_relayed or relays(fcfg, play.feed_id)
            else MODE_REDIRECT)
    return _screen_mod().screen_for(play.served, play.found, datetime.utcnow(), cfg, mode=mode,
                                    before_minutes=int(before.total_seconds() // 60), held=held,
                                    slots=int(fcfg.get('max_viewers') or 1))


def _playing_clips() -> set:
    with _lock:
        return {s.screen_path for s in _sessions.values() if s.live and s.screen_path}


def _prune_clips(cfg: dict) -> None:
    """Prune the clip folder before a make, the one thing that adds to it, keeping every clip a
    live play is on. So the folder needs no job of its own."""
    try:
        _screen_mod().prune_clips(cfg, keep=_playing_clips())
    except OSError as exc:
        log.warning('Could not prune the waiting-screen clips: %s', exc)


def _clip_for(cfg: dict, row_id: int, screen) -> tuple:
    """(path, still) for `screen`: its moving clip when it is made, else the quick still, made
    now (under a second, dev/changelog/1533) for the play to start on while the moving one is
    made behind it. Raises sports_screen.ClipFailed."""
    ss = _screen_mod()
    path = ss.ready_clip(cfg, row_id, screen)
    if path:
        return path, False
    _prune_clips(cfg)
    return ss.make_clip(cfg, row_id, screen, still=True), True


def _set_screen(session: RelaySession, screen, path: str, still: bool, held: str = None) -> None:
    ss = _screen_mod()
    key = ss.clip_key(screen)
    with _lock:
        session.screen_path, session.screen_key, session.screen_still = path, key, still
        if isinstance(screen, ss.Rotation):
            session.screen_spoils = screen.spoils
            return
        session.screen_state, session.screen_held = screen.state, held
        session.waiting_for = screen.game.name if screen.game is not None else ''


def _note_badges(session: RelaySession, screen) -> None:
    """Say on the play, once, each badge its screen draws as the team's code (the draw warns in
    the log at every clip made, dev/changelog/1587). Called only once the clip is playing, and
    nothing it raises leaves here: it decodes a downloaded file, and a diagnostic must never be
    able to cost the play its screen."""
    try:
        unread = _screen_mod().unread_badges(screen)
    except Exception as exc:                            # noqa: BLE001 - a note, never the play
        log.warning('Viewer %s: could not ask whether the badges of %s can be read: %s', session.id,
                    session.label, exc)
        return
    what = (session.own_picture_name or 'the picture').removeprefix('the ')
    for name, code in unread:
        _note_once(session, f'The badge for {name} could not be read as a picture, so the {what} '
                            f'shows "{code}" in its place.')


def start_waiting(play: Play, client: str, cfg: dict, held: str = None) -> RelaySession:
    """Start `play`, a sports play, on its channel's waiting screen. `held` (a
    sports_screen.HELD_* reason) is a game that is on and cannot start here yet. Requires an app
    context. Raises FeedRefused, naming why, when the screen cannot be made or played: the play
    is then refused as it was before the screen existed (storage_dirs.SPORTS_SCREEN_ROLE)."""
    from flask import current_app
    ss = _screen_mod()
    fcfg = feed_config(cfg)
    row_id = play.served.row.id
    try:
        screen = _screen_of(play, cfg, held, always_relayed=_tuning_always_relayed())
        path, still = _clip_for(cfg, row_id, screen)
    except ss.ClipFailed as exc:
        from .sports_feed import event_word
        why = play.why_none or f'the {event_word(play.served.league)} cannot start here yet'
        message = f'Nothing to play for {said_name(play.label)}: {why}. Its waiting screen could not be shown: {exc}.'
        _note_refused(play.feed_id, play.label, client, message)
        log.warning('Viewer from %s%s refused: %s', client, _on_login(_tuning_log_name()), message)
        raise FeedRefused(message, 409)
    session = RelaySession(
        id=secrets.token_urlsafe(12), feed_id=play.feed_id, label=play.label, client=client,
        group_id=None, channel_id=None, channel_name='', account_id=None,
        ring=Ring(int(fcfg.get('buffer_mb') or 64) * 1024 * 1024, 0.0),
        **_session_limits(cfg, fcfg), started_mono=time.monotonic(), state=STATE_WAITING,
        fails_over=True, app=current_app._get_current_object(), sports_row_id=row_id,
        preview=play.preview, login_accounts=_tuning_accounts())
    session.last_recheck_mono = session.started_mono
    _set_screen(session, screen, path, still, held)
    with _lock:
        _sessions[session.id] = session
        _prune_ended_locked()
    try:
        _launch_clip(session, path, cfg)
    except FeedRefused as exc:
        _finish(session, REASON_LAUNCH_FAILED, detail=exc.message)
        raise
    _note_badges(session, screen)
    if still:
        _make_moving_later(session, cfg, screen, held)
    _ensure_reaper()
    log.info('Viewer %s from %s%s: %s on the waiting screen (%s%s)%s', session.id, client,
             _on_login(_tuning_log_name()), session.label,
             screen.state, f', {held}' if held else '', f', waiting for {session.waiting_for}'
             if session.waiting_for else '')
    return session


def _launch_clip(session: RelaySession, path: str, cfg: dict) -> None:
    """Start the ffmpeg that loops `path` into the session's ring. Raises FeedRefused."""
    cmd = build_screen_play_cmd(cfg, path, resume_at=session.clock.resume_at())
    try:
        fd, session.stderr_path = tempfile.mkstemp(prefix='channelbin-relay-', suffix='.stderr')
        os.close(fd)
        # ChannelBin's own clip: a spool no channel's stretch or credit reads.
        session.stderr_channel = ''
        # stderr to a file, never a pipe (dev/changelog/430).
        with open(session.stderr_path, 'wb') as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
    except OSError as exc:
        _remove_stderr(session)
        what = session.own_picture_name or 'the picture'
        log.error('Viewer %s: could not start %s: %s', session.id, what, exc)
        raise FeedRefused(f'Could not start {what}: {exc}', 500)
    if _adopt(session, proc) is None:
        raise FeedRefused(REASON_TEXT[REASON_CLIENT_GONE], 409)


def _stop_current(session: RelaySession, seated_on: Optional[int] = None) -> bool:
    """Kill what the session is playing and drain its tail into the ring, so two sources' bytes
    never interleave at a swap (the failover's order). With `seated_on`, an account, only while
    the play still holds what it needs to start a channel there, looked at in the hold that takes
    the old source off: False, with nothing touched, when a recording has taken it."""
    with _lock:
        if (seated_on is not None and session.live and not session._finishing
                and (session.account_id != seated_on or not _seated_locked(session))):
            return False
        old_proc, old_reader = session.proc, session.reader
        session.proc = session.reader = None
        session.last_data_mono = None
        left = _detach_locked(session)
    _close_connection(left)
    if old_proc is not None:
        terminate_or_kill(old_proc, hard=True)
    if old_reader is not None and old_reader is not threading.current_thread():
        old_reader.join(timeout=5.0)
    _remove_stderr(session)
    return True


def _discard_unplayed(path: str) -> None:
    """Delete a clip the play just left because something newer replaced it, unless another live
    play is on it. A clip that is still a channel's current screen is never passed here."""
    if not path:
        return
    with _lock:
        playing = any(s.live and s.screen_path == path for s in _sessions.values())
    if not playing:
        _screen_mod().discard_clip(path)


def _swap_clip(session: RelaySession, screen, path: str, still: bool, cfg: dict, held: str = None) -> bool:
    """Put `path` on in place of the clip playing. The caller holds `_swap_lock`. False when the
    play ended instead."""
    old = session.screen_path
    _stop_current(session)
    _set_screen(session, screen, path, still, held)
    try:
        _launch_clip(session, path, cfg)
    except FeedRefused as exc:
        if session.live:
            _finish(session, _clip_failed_reason(session), detail=exc.message)
        return False
    if old != path:
        _discard_unplayed(old)
    _note_badges(session, screen)
    if session.showing:
        log.info('Viewer %s: %s now shows its new picture%s', session.id, session.label,
                 ', the quick still' if still else '')
    elif session.on_card:
        log.info('Viewer %s: the card for %s now says "%s"%s', session.id, session.label,
                 screen.words.headline, ', the quick still' if still else '')
    elif session.waiting:
        log.info('Viewer %s: the waiting screen for %s now shows %s%s%s', session.id, session.label,
                 screen.state, f' ({held})' if held else '', ', the quick still' if still else '')
    return True


def _make_moving_later(session: RelaySession, cfg: dict, screen, held: str = None) -> None:
    """Make the moving clip of `screen` behind the quick still the play is on, at a low priority,
    and swap it in when it is made, if the play still shows that screen. The maker's ffmpeg is
    sports_screen's to stop (stop_makes(), from stop_all())."""
    def _make():
        ss = _screen_mod()
        what = (session.own_picture_name or 'the picture').removeprefix('the ')
        try:
            path = ss.make_clip(cfg, _clip_owner(session), screen, background=True)
        except ss.ClipFailed as exc:
            log.warning('Viewer %s: the moving %s for %s could not be made, so the still one stays on: '
                        '%s', session.id, what, session.label, exc)
            _note_once(session, f'The moving {what} could not be made, so the still one stayed on ({exc}).')
            return
        key = ss.clip_key(screen)
        with session._swap_lock:
            with _lock:
                # A play with a newer picture on its way (redraw_key) waits for that one.
                current = (session.own_picture and session.screen_still and session.screen_key == key
                           and not session.redraw_key)
            if current:
                _swap_clip(session, screen, path, False, cfg, held)
    threading.Thread(target=_make, daemon=True, name=f'relay-screen-{session.id}').start()


def _clip_owner(session: RelaySession):
    """Whose clips a play of ChannelBin's own picture plays: its Up next channel's, its
    picture-in-picture channel's, or its sports channel's row."""
    if session.up_next_number is not None:
        return _screen_mod().up_next_owner(session.up_next_number)
    if session.pip_row_id is not None:
        return _screen_mod().pip_owner(session.pip_row_id)
    return session.sports_row_id


# ── An Up next channel ─────────────────────────────────────────────────────────────────────
#
# Always ChannelBin's own picture (app/sports_up_next.py, dev/changelog/1614), looped by the
# same ffmpeg shape and reader as a waiting screen, so every end works as it does for a relay.
# Its clip is made on tune-in, never ahead (dev/changelog/1615): the play starts on the quick
# still of its first page while the moving clip is made behind it. Every SCREEN_RECHECK_SECONDS the play asks again,
# and swaps in the new picture when what it shows has changed, once it is made: the one playing stays
# on until then, so a change never sends a viewer back to a still first page (dev/changelog/2369).

def _rotation_of(play_or_ch, cfg: dict):
    from .sports_up_next import rotations
    ch = play_or_ch.up_next if isinstance(play_or_ch, Play) else play_or_ch
    return rotations([ch], datetime.utcnow(), cfg)[ch.number]


def start_showing(play: Play, client: str, cfg: dict) -> RelaySession:
    """Start `play`, an Up next channel's, on its picture. Requires an app context. Raises
    FeedRefused, naming why, when the picture cannot be made or played."""
    from flask import current_app
    ss = _screen_mod()
    fcfg = feed_config(cfg)
    number = play.up_next.number
    owner = ss.up_next_owner(number)
    try:
        rotation = _rotation_of(play, cfg)
        path, still = _clip_for(cfg, owner, rotation)
    except ss.ClipFailed as exc:
        message = f'{play.up_next.name} could not be shown: {exc}.'
        _note_refused(play.feed_id, play.label, client, message)
        log.warning('Viewer from %s%s refused: %s', client, _on_login(_tuning_log_name()), message)
        raise FeedRefused(message, 409)
    session = RelaySession(
        id=secrets.token_urlsafe(12), feed_id=play.feed_id, label=play.label, client=client,
        group_id=None, channel_id=None, channel_name='', account_id=None,
        ring=Ring(int(fcfg.get('buffer_mb') or 64) * 1024 * 1024, 0.0),
        **_session_limits(cfg, fcfg), started_mono=time.monotonic(), state=STATE_SHOWING,
        app=current_app._get_current_object(), up_next_number=number, preview=play.preview,
        login_accounts=_tuning_accounts())
    session.last_recheck_mono = session.started_mono
    _set_screen(session, rotation, path, still)
    with _lock:
        _sessions[session.id] = session
        _prune_ended_locked()
    try:
        _launch_clip(session, path, cfg)
    except FeedRefused as exc:
        _finish(session, REASON_LAUNCH_FAILED, detail=exc.message)
        raise
    _note_badges(session, rotation)
    if still:
        _make_moving_later(session, cfg, rotation)
    _ensure_reaper()
    log.info('Viewer %s from %s%s: %s on its picture (%s)%s', session.id, client,
             _on_login(_tuning_log_name()), session.label,
             counted(len(rotation.pages), 'page'), ', the quick still while the moving one is made' if still else '')
    return session


def _recheck_showing(session: RelaySession) -> None:
    """An Up next play's turn to ask again: ended by name when the channel is no longer served,
    else the new picture made and swapped in when what it shows has changed."""
    from .config import load_config
    ss = _screen_mod()
    cfg = load_config()
    play = resolve_play(session.feed_id, cfg, preview=session.preview, accounts=session.login_accounts)
    if play is None or play.up_next is None:
        _finish(session, REASON_TAKEN_OFF)
        return
    rotation = _rotation_of(play, cfg)
    key = ss.clip_key(rotation)
    if session.screen_spoils and not rotation.spoils:
        # Results were turned off, or the last one aged out: off the screen now, not once the new
        # picture is made.
        _take_results_off(session, cfg, rotation)
        return
    with _lock:
        if key in (session.screen_key, session.redraw_key):
            if key == session.screen_key:
                session.redraw_key = ''     # it changed back: the one on the way is not wanted
            return
        session.redraw_key = key
    _prune_clips(cfg)
    _redraw_later(session, cfg, rotation, key)


def _take_results_off(session: RelaySession, cfg: dict, rotation) -> None:
    """Swap an Up next play's scores for the quick still of `rotation`, which has none, and the moving
    clip when it is made. The play ends when even that cannot be made: a score is never left on."""
    with _lock:
        session.redraw_key = ''
    try:
        path, still = _clip_for(cfg, _screen_mod().up_next_owner(session.up_next_number), rotation)
    except _screen_mod().ClipFailed as exc:
        _finish(session, REASON_PICTURE_FAILED, detail=str(exc))
        return
    if _swap_clip(session, rotation, path, still, cfg) and still:
        _make_moving_later(session, cfg, rotation)


def _redraw_later(session: RelaySession, cfg: dict, rotation, key: str) -> None:
    """Make an Up next play's new picture on a thread of its own, at a low priority, and swap it in
    when it is made, unless what the play should show has changed again since."""
    def _make():
        try:
            _made()
        except Exception as exc:                        # noqa: BLE001 - one play's picture, never the feed
            log.exception('Viewer %s: %s could not be redrawn', session.id, session.label)
            with _lock:
                if session.redraw_key == key:
                    session.redraw_key = ''
            _note_once(session, f'The Up next picture could not be redrawn ({type(exc).__name__}).')
            _end_if_stranded(session, exc)

    def _made():
        ss = _screen_mod()
        try:
            path = ss.make_clip(cfg, ss.up_next_owner(session.up_next_number), rotation, background=True)
        except ss.ClipFailed as exc:
            with _lock:
                if session.redraw_key == key:
                    session.redraw_key = ''     # the next re-check tries again
            log.warning('Viewer %s: %s keeps its picture, its new one could not be made: %s', session.id,
                        session.label, exc)
            _note_once(session, f'The Up next picture could not be redrawn, so it kept what it showed ({exc}).')
            return
        with session._swap_lock:
            with _lock:
                wanted = session.live and session.redraw_key == key
                if wanted:
                    session.redraw_key = ''
            if wanted:
                _swap_clip(session, rotation, path, False, cfg)
    threading.Thread(target=_make, daemon=True, name=f'relay-redraw-{session.id}').start()


def recheck_waiting(held_only: bool = False) -> int:
    """Ask every play on a waiting screen or a picture-in-picture card again now rather than at its next turn: Start broadcast
    opened a game (app/routes/sports.py), or a play that held a slot ended (`held_only`, the
    plays whose game is on and waiting for one). No database; the reaper asks within
    _REAP_INTERVAL. How many plays were asked."""
    with _lock:
        # A play held because every channel of its game failed waits out its own ladder: a
        # freed seat changes nothing for it (sports_screen.HELD_FOR_A_SEAT).
        waiting = [s for s in _sessions.values() if s.live and (s.waiting or s.on_card)
                   and (s.screen_held in _screen_mod().HELD_FOR_A_SEAT or not held_only)]
        for s in waiting:
            s.recheck_due = True
    _pip_engine().ask_all()
    return len(waiting)


def _clip_failed_reason(session: RelaySession) -> str:
    """The end a play of ChannelBin's own clip gets when the clip stops playing, by the kind
    of play it is (own_picture_name's reason: its state may move under the caller)."""
    if session.up_next_number is not None:
        return REASON_PICTURE_FAILED
    if session.pip_row_id is not None:
        return REASON_CARD_FAILED
    return REASON_SCREEN_FAILED


def _check_waiting(session: RelaySession, proc: subprocess.Popen, now: float) -> None:
    """The reaper's turn for a play of ChannelBin's own clip, a waiting screen or an Up next
    channel: the clip's ffmpeg is alive and sending, and every SCREEN_RECHECK_SECONDS (or when
    asked) the play asks again on a thread of its own, so a clip made on the way never holds up
    the reaper."""
    failed = _clip_failed_reason(session)
    with _lock:
        # A swap (_stop_current) takes the clip down between the reaper's snapshot and here;
        # its exit and its cleared clock are the swap's doing, never a failed clip.
        if session.proc is not proc:
            return
        last_data, launched = session.last_data_mono, session.launched_mono
        rc = proc.poll()
    if rc is not None:
        tail = read_stderr_tail(session.stderr_path)
        _finish(session, failed, detail=f'ffmpeg exited with code {rc}' + (f': {tail}' if tail else ''))
        return
    if last_data is None:
        if now - launched > CONNECT_TIMEOUT_SECONDS:
            _finish(session, failed, detail='the clip sent nothing in time')
            return
    elif now - last_data > session.stall_timeout:
        _finish(session, failed, detail=f'no data for {session.stall_timeout:.0f}s')
        return
    if session.app is None:
        return
    with _lock:
        due = session.recheck_due or now - session.last_recheck_mono >= session.recheck_seconds
        if not due or session._rechecking or not session.live:
            return
        session._rechecking = True
        session.recheck_due = False
        session.last_recheck_mono = now
    threading.Thread(target=_recheck, args=(session,), daemon=True,
                     name=f'relay-recheck-{session.id}').start()


def _recheck(session: RelaySession) -> None:
    try:
        with session.app.app_context():
            with session._swap_lock:
                if session.waiting:
                    _recheck_locked(session)
                elif session.showing:
                    _recheck_showing(session)
                elif session.on_card:
                    _recheck_card(session)
    except Exception as exc:                            # noqa: BLE001 - one play's re-check, never the feed
        log.exception('Viewer %s: %s could not ask again what it shows', session.id,
                      session.own_picture_name or session.label)
        _end_if_stranded(session, exc)
    finally:
        with _lock:
            session._rechecking = False


def _end_if_stranded(session: RelaySession, exc: Exception) -> None:
    """After `exc` broke a swap: end the play when the swap had stopped its clip. Never a live play
    with no ffmpeg, which the reaper would skip for good."""
    with _lock:
        stranded = (session.live and session.proc is None and not session._finishing
                    and not (session._failing_over or session._moving or session._carding))
        own = session.state in OWN_PICTURE_STATES
    if stranded:
        _finish(session, _clip_failed_reason(session) if own else REASON_LAUNCH_FAILED,
                detail=f'{type(exc).__name__}: {exc}')


def _recheck_locked(session: RelaySession) -> None:
    from .alerts import create_alert, has_open_alert
    from .config import load_config
    ss = _screen_mod()
    cfg = load_config()
    fcfg = feed_config(cfg)
    if session.screen_held == ss.HELD_CHANNELS_FAILED:
        # Its turn on the ladder: every channel of the game is tried again, the failures being
        # at least a rung old, and the next ask is the ordinary one unless they fail again. So
        # is every stream it found down and every account a copy move left, as a recording's
        # retry tries its stream again; the departures still waiting on an answer are kept, as
        # a recording keeps them (stream_outcome.judge_departure()).
        session.failed_ids.clear()
        session.sound_only.clear()
        session.same_stream_ids.clear()
        session.dead_stream_keys.clear()
        session.copy_left_accounts.clear()
        session.copy_owed.clear()
        session.last_resort_keys.clear()
        session.recheck_seconds = SCREEN_RECHECK_SECONDS
    play = resolve_play(session.feed_id, cfg, preview=session.preview, accounts=session.login_accounts)
    if play is None or not play.sports:
        _finish(session, REASON_SCREEN_GONE)
        return
    held = None
    if (play.member is not None and not session.preview and not session.always_relayed
            and not relays(fcfg, session.feed_id)):
        # A redirected play cannot put the game on in place: ChannelBin never sends a provider
        # stream through itself for it. The stream ends, and the player's next tune-in is the
        # 302 to the game (section 5.1).
        _finish(session, REASON_WINDOW_OPENED, detail=play.note)
        return
    if play.member is not None:
        held = _to_game(session, play, cfg, fcfg)
        if held is None:
            return
    elif play.fault:
        # The game is on, and listed only where the feed may not play from: what a tune-in
        # is refused for with FEED_NO_MEMBER, so the play ends the same way. As there, no
        # alert for a login whose own accounts leave the game out, nor for a preview.
        detail = f'{play.why_none}'
        if (_finish(session, REASON_NO_MEMBER, detail=detail)
                and not play.own_accounts and not session.preview):
            source = f'feed:{session.feed_id}:no-member'
            if not has_open_alert('FEED_NO_MEMBER', source):
                create_alert('FEED_NO_MEMBER', f'IPTV output: nothing to play for {said_name(play.label)}',
                             body=f'An IPTV player on the waiting screen of {said_name(play.label)} was cut: {detail}.',
                             source=source)
        return
    screen = _screen_of(play, cfg, held, always_relayed=session.always_relayed)
    if ss.clip_key(screen) == session.screen_key:
        return
    try:
        path, still = _clip_for(cfg, play.served.row.id, screen)
    except ss.ClipFailed as exc:
        log.warning('Viewer %s: the waiting screen for %s stays as it is, its new one could not be '
                    'made: %s', session.id, session.label, exc)
        _note_once(session, f'The waiting screen could not be redrawn, so it kept what it showed '
                            f'({exc}).')
        return
    if _swap_clip(session, screen, path, still, cfg, held) and still:
        _make_moving_later(session, cfg, screen, held)


def _to_game(session: RelaySession, play: Play, cfg: dict, fcfg: dict) -> Optional[str]:
    """The game is on: take a slot under the one lock (start_session()'s count), then a seat,
    then put the game on in place of the clip. None when the play moved to the game, or ended on
    the way; else the sports_screen.HELD_* reason it stays on the screen for."""
    ss = _screen_mod()
    cap = int(fcfg.get('max_viewers') or 1)
    with _lock:
        if not session.live:
            return None
        if sum(1 for s in _sessions.values() if s.counted and s is not session) >= cap:
            return ss.HELD_NO_SLOT
        session.slot_claimed = True
    _start_walk(session)
    try:
        member = _seat_for(session, play.member, play.event_id, cfg)
        if member is None:
            return ss.HELD_NO_CONNECTION
        if not _own_seat(session, member):
            return ss.HELD_NO_CONNECTION if session.live else None
        return None if _put_on_game(session, play, member, cfg) else ss.HELD_NO_CONNECTION
    finally:
        with _lock:
            session.slot_claimed = False


def _own_seat(session: RelaySession, member) -> bool:
    """Name the account on a waiting play if the seat _seat_for() took is still its, in one hold
    of the lock. A play on the screen has no account, so a recording that takes the seat between
    the acquire and here finds no play to end (preempt_for_account() matches on the account) and
    the play would go on to start the game on a connection the recording holds, counted nowhere
    (dev/docs/BUGS.md 2026-11-15 01:36 PM). Named and seated together, a recording from here on
    finds the play; a seat already gone leaves the play unnamed, on its screen. Nothing in
    connection_limits calls back into this module under its own lock, so taking its lock inside
    this one cannot deadlock."""
    with _lock:
        ending = not session.live or session._finishing
        seated = not ending and _seated_locked(session)
        if seated:
            session.account_id = member.account_id
            session.carrier_account_id = None   # as above: the next launch names it
    if ending:
        _let_go(session, member.account_id)
    elif not seated:
        log.warning('Viewer %s: a recording took the connection on account %d as %s was coming on, so '
                    'the play stays on the waiting screen', session.id, member.account_id, session.label)
    return seated


def _pip_engine():
    from . import pip_engine
    return pip_engine


def viewer_give_way() -> dict:
    """{a 'viewer' seat holder's id: connection_limits.VIEWER_*} for the holders that give a
    recording their seat before a watched play does: a picture-in-picture channel's pictures
    no TV has as its big one (pip_engine.give_way, dev/docs/DESIGN-pip-channels.md 8.2), and a
    connection whose channel a recording is receiving as well: its viewers carry on from the
    recording and lose nothing (_note_duplicates, dev/docs/DESIGN-shared-connection.md 9)."""
    ranks = {conn_id: connlim.VIEWER_DUPLICATE for conn_id in _duplicating}
    ranks.update(_pip_engine().give_way())
    return ranks


def _resolve_again(session: RelaySession, cfg: dict, exclude_ids, event_id=None) -> Optional[Play]:
    """What `session` plays now with `exclude_ids` left out: the one re-ask of a seat walk, a
    failover and a move. A plain play asks its feed id; a picture-in-picture picture asks its
    own source (pip_engine.Picture.resolve), which a feed id does not name."""
    if session.picture is not None:
        return session.picture.resolve(cfg, exclude_ids, event_id, session.id)
    with _noting_left_out(session):
        return resolve_play(session.feed_id, cfg, exclude_ids=exclude_ids, event_id=event_id,
                            viewer_id=session.id, preview=session.preview,
                            accounts=session.login_accounts)


class _noting_left_out:
    """Around one re-ask of what `session` can move to: what the resolvers left out for a
    blocked account or for the login's own account list is kept for the next stretch, beside
    the channels the walk tried (_note_skip), so "why did it skip that one?" has an answer when
    the reason was a block (dev/changelog/2362). The channel the play is on is never named:
    it is not being passed over, it is being left."""

    def __init__(self, session: RelaySession):
        self.session = session

    def __enter__(self):
        self.rows = {}
        self.token = _left_out_rows.set(self.rows)
        return self

    def __exit__(self, exc_type, exc, tb):
        _left_out_rows.reset(self.token)
        if exc_type is None and self.rows:
            _note_left_out(self.session, list(self.rows.values()))
        return False


def _note_left_out(session: RelaySession, left_out: list) -> None:
    """_note_skip() for each (channel row, _DROP_BLOCKED or _DROP_LOGIN) a resolver left out,
    in the words a refusal uses for the same thing (account_blocks.blocked_reason(), and
    _channel_play()'s sentence for a login's list). One read of the blocks per account, not
    per channel. Requires an app context."""
    from .account_blocks import blocked_reason
    sentences: dict = {}
    by_name: dict = {}
    for row, why in left_out:
        if row.id == session.channel_id:
            continue
        key = (row.account_id, why)
        if key not in sentences:
            account = row.account.name if row.account else f'account {row.account_id}'
            if why == _DROP_BLOCKED:
                said = blocked_reason(row.account_id, account, capital=True)
                sentences[key] = f'{said}.' if said else f'{account} is blocked right now.'
            elif why == _DROP_LOGIN:
                sentences[key] = f"{account} is not one of this IPTV output login's own accounts."
            else:
                raise ValueError(f'unknown left-out reason {why!r}')
        said = by_name.setdefault(row.name, [])
        if sentences[key] not in said:
            said.append(sentences[key])
    # One note a name: a stream's copies on several accounts share their name, and
    # _note_skip() keeps one entry for each.
    for name, said in by_name.items():
        _note_skip(session, name, ' '.join(said))


def _all_live_locked() -> list:
    """Every live session, the plays and the picture-in-picture pictures. Caller holds _lock."""
    return [s for s in list(_sessions.values()) + list(_internal.values()) if s.live]


def _seat_for(session: RelaySession, member, event_id, cfg: dict, refused=()):
    """The best channel that can play what the session asked for whose account has a seat free,
    with the seat taken, starting at `member` and going down the ranking; None when every one is
    out of connections. `refused` are the ones already refused a seat, which are not asked again.
    Each one passed over is kept for the stretch the walk opens (_note_skip)."""
    tried = {m.id for m in refused}
    carriers = _carriers(session, cfg)
    while member is not None:
        if member.id not in tried and (_reserve_join(session, member) or (
                not _carried_elsewhere(session, member, carriers) and connlim.try_acquire(
                    member.account_id, 'viewer', session.id, carriers))):
            return member
        if member.id not in tried:
            _note_skip(session, member.name, _seat_refusal(member, carriers, session))
        tried.add(member.id)
        more = _resolve_again(session, cfg, frozenset(tried | session.failed_ids), event_id)
        member = more.member if more is not None else None
    return None


def _put_on_game(session: RelaySession, play: Play, member, cfg: dict) -> bool:
    """Swap the clip for `member`, whose seat is already taken, in place - the TV sees an MPEG-TS
    discontinuity, as at a failover (section 4.5). False, with the clip still playing, when a
    recording took that seat first."""
    old = session.screen_path
    if not _stop_current(session, seated_on=member.account_id):
        log.warning('Viewer %s: a recording took the connection on account %d as %s was coming on, so '
                    'the play stays where it was', session.id, member.account_id, session.label)
        return False
    now = time.monotonic()
    with _lock:
        if not session.live or session._finishing:
            alive = False
        else:
            alive = True
            session.screen_seconds = session._screen_seconds(now)
            session._screen_since = 0.0
            session.card_state = session.card_text = ''
            session.state = STATE_STARTING
            session.slot_claimed = False
            session.left_screen_at = datetime.utcnow()
            session.account_id = member.account_id   # the seat is held: _launch keeps it
            if play.event_id != session.streams_event_id:
                _forget_streams_locked(session)
                session.streams_event_id = play.event_id
            session.event_id = play.event_id
            session.group_id = play.group.id if play.group is not None else None
            session.copy_group_id = play.copy_group_id
            session.label = play.label
            session.screen_path = ''
    if not alive:
        _let_go(session, member.account_id)
        return True
    session.ring.set_reserve(session.reserve_seconds)
    try:
        _launch(session, member, cfg, first=False)
    except FeedRefused as exc:
        if session.live:
            _finish(session, REASON_LAUNCH_FAILED, detail=exc.message)
        return True
    _discard_unplayed(old)
    log.info('Viewer %s: %s came on - moved from %s to channel %d (%s) on account '
             '%d after %s%s', session.id, session.label,
             CARD_NAME if session.pip_row_id is not None else SCREEN_NAME, member.id, member.name,
             member.account_id,
             fmt_duration(session.screen_seconds), f' ({play.note})' if play.note else '')
    return True


# ── A picture-in-picture channel's card ────────────────────────────────────────────────────
#
# What a play of a picture-in-picture channel is on while its big picture has nothing to play
# (app/pip_channels.py, dev/docs/DESIGN-pip-channels.md 6.4, 8.1): nothing set up, a game not on
# yet or over, a search with no match, every account busy. The waiting screen's machinery, in a
# state of its own (STATE_CARD): a looped clip, no seat, not counted. Every
# SCREEN_RECHECK_SECONDS, and the moment a seat or a slot frees, the play asks again and puts
# the picture on in the card's place.

def _pip_mod():
    from . import pip_channels
    return pip_channels


def _card_of(play: Play, cfg: dict, held: str = None):
    """The pip_channels.Card `play` shows now. `held` (a sports_screen.HELD_* reason) is a
    picture that could play and cannot start here yet."""
    return _pip_mod().card_for(play.pip, cfg, held=held,
                               slots=int(feed_config(cfg).get('max_viewers') or 1))


def _set_card(session: RelaySession, card, path: str, still: bool, held: str = None) -> None:
    _set_screen(session, card.screen, path, still, held)
    with _lock:
        session.card_state, session.card_text = card.state, card.text


def start_card(play: Play, client: str, cfg: dict, held: str = None) -> RelaySession:
    """Start `play`, a picture-in-picture channel's, on its card. Requires an app context.
    Raises FeedRefused, naming why, when the card cannot be made or played."""
    from flask import current_app
    ss = _screen_mod()
    fcfg = feed_config(cfg)
    card = _card_of(play, cfg, held)
    try:
        path, still = _clip_for(cfg, ss.pip_owner(play.pip.row_id), card.screen)
    except ss.ClipFailed as exc:
        message = f'Nothing to play for {said_name(play.label)}: {card.text}. Its card could not be shown: {exc}.'
        _note_refused(play.feed_id, play.label, client, message)
        log.warning('Viewer from %s%s refused: %s', client, _on_login(_tuning_log_name()), message)
        raise FeedRefused(message, 409)
    session = RelaySession(
        id=secrets.token_urlsafe(12), feed_id=play.feed_id, label=play.label, client=client,
        group_id=None, channel_id=None, channel_name='', account_id=None,
        ring=Ring(int(fcfg.get('buffer_mb') or 64) * 1024 * 1024, 0.0),
        **_session_limits(cfg, fcfg), started_mono=time.monotonic(), state=STATE_CARD,
        fails_over=True, app=current_app._get_current_object(), pip_row_id=play.pip.row_id,
        preview=play.preview, login_accounts=_tuning_accounts())
    session.last_recheck_mono = session._screen_since = session.started_mono
    _set_card(session, card, path, still, held)
    with _lock:
        _sessions[session.id] = session
        _prune_ended_locked()
    try:
        _launch_clip(session, path, cfg)
    except FeedRefused as exc:
        _finish(session, REASON_LAUNCH_FAILED, detail=exc.message)
        raise
    if still:
        _make_moving_later(session, cfg, card.screen, held)
    _ensure_reaper()
    log.info('Viewer %s from %s%s: %s on its card (%s: %s)', session.id, client,
             _on_login(_tuning_log_name()), session.label, card.state, card.text)
    return session


def _recheck_card(session: RelaySession) -> None:
    """A card play's turn to ask again: ended by name when its channel is no longer served, the
    picture put on in the card's place when it can play now, else the card redrawn when what it
    says has changed. The caller holds `_swap_lock`."""
    from .config import load_config
    ss = _screen_mod()
    cfg = load_config()
    fcfg = feed_config(cfg)
    # A card that followed every channel failing tries them all again: the failures are at
    # least a turn old, and nothing else would ever bring the picture back.
    session.failed_ids.clear()
    session.sound_only.clear()
    play = resolve_play(session.feed_id, cfg, viewer_id=session.id, preview=session.preview,
                        accounts=session.login_accounts)
    if play is None or play.pip is None:
        _finish(session, REASON_TAKEN_OFF)
        return
    held = None
    device = ''
    if play.pip.set_up and not session.combine_off:
        device, why = _pip_engine().gpu_state(cfg)
        if not device:
            with _lock:
                session.combine_off = why
    if device:
        moved, held = _to_combined(session, play, cfg, fcfg, device)
        if moved:
            return
    elif play.member is not None:
        held = _to_game(session, play, cfg, fcfg)
        if held is None:
            return
    card = _card_of(play, cfg, held)
    if ss.clip_key(card.screen) == session.screen_key:
        with _lock:
            session.card_state, session.card_text = card.state, card.text
        return
    try:
        path, still = _clip_for(cfg, ss.pip_owner(session.pip_row_id), card.screen)
    except ss.ClipFailed as exc:
        log.warning('Viewer %s: the card for %s stays as it is, its new one could not be made: %s',
                    session.id, session.label, exc)
        _note_once(session, f'Its card could not be redrawn, so it kept what it showed ({exc}).')
        return
    if _swap_clip(session, card.screen, path, still, cfg, held):
        with _lock:
            session.card_state, session.card_text = card.state, card.text
        if still:
            _make_moving_later(session, cfg, card.screen, held)


def _to_combined(session: RelaySession, play: Play, cfg: dict, fcfg: dict, device: str) -> tuple:
    """A play on its card asks to play its two pictures combined: a slot under the one lock
    (start_session()'s count), then the pictures. (True, None) when it left the card, or ended
    on the way; (False, the sports_screen.HELD_* reason it stays for, None when neither picture
    has anything to play). The caller holds `_swap_lock`."""
    ss = _screen_mod()
    cap = int(fcfg.get('max_viewers') or 1)
    with _lock:
        if not session.live:
            return True, None
        if sum(1 for s in _sessions.values() if s.counted and s is not session) >= cap:
            return False, ss.HELD_NO_SLOT if play.member is not None else None
        session.slot_claimed = True
    try:
        if not _pip_engine().begin(session, play.pip, cfg, device, wait=False):
            return False, ss.HELD_NO_CONNECTION if play.member is not None else None
        old = session.screen_path
        _stop_current(session)
        now = time.monotonic()
        with _lock:
            alive = session.live and not session._finishing
            if alive:
                session.screen_seconds = session._screen_seconds(now)
                session._screen_since = 0.0
                session.card_state = session.card_text = ''
                session.screen_held = None
                session.state = STATE_STARTING
                session.left_screen_at = datetime.utcnow()
                session.label = f'picture-in-picture channel {play.pip.row_id} ({play.pip.name})'
                session.screen_path = ''
        if alive:
            session.ring.set_reserve(session.reserve_seconds)
            _discard_unplayed(old)
            log.info('Viewer %s: %s left its card for its two pictures combined after %s', session.id,
                     session.label, fmt_duration(session.screen_seconds))
        return True, None
    finally:
        with _lock:
            session.slot_claimed = False


def _put_on_card(session: RelaySession, play: Play, cfg: dict, held: str = None) -> bool:
    """Put `session`, a picture-in-picture play whose picture has nothing left to play, on its
    card in place: the TV sees an MPEG-TS discontinuity, as at a failover. The caller has
    stopped its ffmpeg; its seat is given back here. False when the play ended instead."""
    ss = _screen_mod()
    # A play that was on its two pictures combined leaves them: a card is one clip, and its
    # pictures' connections go back (dev/docs/DESIGN-pip-channels.md 10).
    _pip_engine().leave(session)
    card = _card_of(play, cfg, held)
    try:
        path, still = _clip_for(cfg, ss.pip_owner(session.pip_row_id), card.screen)
    except ss.ClipFailed as exc:
        _finish(session, REASON_NO_MEMBER, detail=f'{card.text}, and its card could not be shown: {exc}')
        return False
    now = time.monotonic()
    with _lock:
        if not session.live or session._finishing:
            return False
        account_id = session.account_id
        _close_phase_locked(session)
        session.state = STATE_CARD
        session.account_id = session.channel_id = session.group_id = session.event_id = None
        session.carrier_account_id = None
        session.channel_name = ''
        session.label = play.label
        session.preempted, session.preempted_by = False, None
        session.last_data_mono = None
        session._screen_since = session.last_recheck_mono = now
    _let_go(session, account_id)
    _tell_cut(session)
    # A card plays on no reserve, as a waiting screen does; the picture gets it back.
    session.ring.set_reserve(0.0)
    _set_card(session, card, path, still, held)
    try:
        _launch_clip(session, path, cfg)
    except FeedRefused as exc:
        if session.live:
            _finish(session, REASON_CARD_FAILED, detail=exc.message)
        # _finish() announces no seat for a play that ended on its card.
        recheck_waiting(held_only=True)
        return False
    if still:
        _make_moving_later(session, cfg, card.screen, held)
    # The seat it held is free for a play waiting on one.
    recheck_waiting(held_only=True)
    log.info('Viewer %s: %s now shows its card (%s: %s)', session.id, session.label, card.state, card.text)
    return True


def _to_card_now(session: RelaySession) -> None:
    """Take a play off the picture it is on and onto its channel's card: the channel was
    cleared while it was watched (clear_pip). On a thread of its own."""
    from .config import load_config
    try:
        # A play inside its launch window, or between channels, has no ffmpeg to take yet: it is
        # asked again until it has one, so it never goes on playing a picture that was cleared.
        deadline = time.monotonic() + CONNECT_TIMEOUT_SECONDS
        while True:
            with _lock:
                over = not session.live or session._finishing or session.own_picture
                free = (not over and not session._failing_over and not session._moving
                        and session.on_channel)
            if over or free or time.monotonic() >= deadline:
                break
            time.sleep(_SWITCH_POLL)
        if over:
            # Ended, or already on its card: a card asks the channel again by itself.
            with _lock:
                session.recheck_due = True
            return
        with session.app.app_context(), session._swap_lock:
            with _lock:
                free = (session.live and not session.own_picture and not session._failing_over
                        and not session._moving and not session._finishing and session.on_channel)
                left = None
                if free:
                    session._carding = True
                    _claim_leaving_end(session, REASON_TAKEN_OFF)
                    proc, reader = session.proc, session.reader
                    session.proc = session.reader = None
                    left = _detach_locked(session)
            _close_connection(left)
            if not free:
                log.warning('Viewer %s: %s was cleared and could not be moved to its card: it is still '
                            'changing what it plays', session.id, session.label)
                return
            try:
                # The channel was cleared from its row by a person: nothing against its feed.
                _stop_detached(session, proc, reader, REASON_TAKEN_OFF)
                cfg = load_config()
                play = resolve_play(session.feed_id, cfg, preview=session.preview, accounts=session.login_accounts)
                if play is None or play.pip is None:
                    _finish(session, REASON_TAKEN_OFF)
                elif not _put_on_card(session, play, cfg) and session.live:
                    _finish(session, REASON_CARD_FAILED)
            finally:
                with _lock:
                    session._carding = False
    except Exception as exc:                            # noqa: BLE001 - one play, never left with no ffmpeg
        log.exception('Viewer %s: %s could not be moved to its card', session.id, session.label)
        _finish(session, REASON_CARD_FAILED, detail=mask_creds_in_text(str(exc)))


# ── Redirect mode ──────────────────────────────────────────────────────────────────────────

def head_status(feed_id: int, cfg, login: FeedLogin) -> int:
    """What a HEAD on a stream address answers: the status a GET would begin with as far as it
    can be told without starting anything - 404 for an id `login` does not get, 409 when nothing
    could start (a row taken off the output, a channel outside the login's own accounts, a group
    or game with nothing playable), else 200. It starts nothing - no ffmpeg, no seat, no viewer
    slot, no line in Recent plays - because a HEAD reads no body: answered as a GET, a play held a
    provider connection for the idle timeout with nobody reading (dev/changelog/1772). A GET
    the HEAD answered 200 may still be refused (a full slot, a busy account): that is only known
    by starting it. Follows _start_session()'s order of refusals. Requires an app context."""
    play = resolve_play(feed_id, cfg, accounts=login.accounts)
    if play is None or not login.offers(feed_id):
        return 404
    if _hidden_category(feed_id, login) or _left_category(feed_id, login):
        return 409
    if play.member is None and play.own_accounts:
        return 409
    if (play.member is not None or play.up_next is not None or play.pip is not None
            or (play.sports and not play.fault)):
        return 200
    return 409


def redirect_play(feed_id: int, client: str, cfg=None, login: Optional[FeedLogin] = None,
                  player: str = '') -> tuple:
    """Redirect mode's answer to a tune-in: (provider URL, None) to send the player to, or
    (None, session) for a channel a shared connection is already receiving in mixed mode, which
    is relayed, and for a sports channel with nothing to play, whose waiting screen is
    ChannelBin's own bytes and so is streamed in this mode too: it never takes a seat and never
    sends a provider login to the player (dev/changelog/1534). It ends when its game's window
    opens (REASON_WINDOW_OPENED), and the next tune-in is the 302. Requires an app context.
    Raises FeedRefused as redirect_target() does. Only a login with `provider_direct` is ever
    redirected, and never on the public port (relays_for); `login` names it on the lines this
    writes, and a waiting screen is one of its plays like any other (_begin): counted against its
    stream limit, ended when it is turned off or changed. `player` is RelaySession.player."""
    from .config import load_config
    cfg = cfg or load_config()
    token = _tuning_login.set(login)
    try:
        # A redirected login may have a lineup and accounts of its own: a channel outside its
        # list is refused, and a play outside its accounts is never chosen.
        play = resolve_play(feed_id, cfg, accounts=login.accounts if login is not None else None)
        if play is not None and login is not None and not login.offers(feed_id):
            _not_in_lineup(play, login, client)
        if play is not None:
            hidden = _hidden_category(feed_id, login)
            if hidden:
                _refuse_hidden_category(play, hidden, client)
            left = _left_category(feed_id, login)
            if left:
                _refuse_left_category(play, left, client)
        if play is not None and play.member is None and play.own_accounts and login is not None:
            _outside_login_accounts(play, login, client)
        if play is not None and play.sports and play.member is None and not play.fault:
            def waiting(room):
                if room is not None:
                    room.claim(play, client, player, alert=True)
                return start_waiting(play, client, cfg)
            return None, _begin(feed_id, cfg, waiting, player=player, login=login)
        if (play is not None and play.member is not None and mode_of(feed_config(cfg)) == MODE_MIXED
                and receiving([play.member.id])):
            # ChannelBin is already receiving this channel for somebody: in mixed mode the play
            # is relayed and joins that connection, in place of a second one straight from the
            # provider (dev/docs/DESIGN-shared-connection.md 10). Redirect mode still redirects.
            return None, start_session(feed_id, client, cfg, player=player, login=login)
        return redirect_target(feed_id, client, cfg, play=play), None
    finally:
        _tuning_login.reset(token)


def redirect_target(feed_id: int, client: str, cfg=None, play: Play = None) -> str:
    """The provider URL an IPTV player is sent to for `feed_id` right now (section 5.1), recorded as
    a redirect for the dashboard. Raises FeedRefused on an id the feed does not serve (404)
    or a group with nothing playable (409, with the FEED_NO_MEMBER alert). `play` is the
    caller's resolve_play() answer when it already has one."""
    play = play or resolve_play(feed_id, cfg)
    if play is None:
        raise FeedRefused('No such channel on the IPTV output', 404)
    if play.member is None and not play.fault:
        _refuse_nothing_on(play, client)
    if play.member is None:
        _refuse(feed_id, play.label, f'Nothing to play for {said_name(play.label)}: {play.why_none}.',
                409, 'no-member', client)
    member = play.member
    # A redirect is one moment, so its record may say where that moment fell (play.note).
    label = f'{play.label} ({play.note})' if play.note else play.label
    login = _tuning_log_name()
    with _lock:
        _redirects.append({'at': datetime.utcnow(), 'feed_id': feed_id, 'label': label,
                           'client': client, 'feed_login': login or '', 'channel_id': member.id,
                           'channel_name': member.name, 'account_id': member.account_id,
                           'message': play.copy_why})
        del _redirects[:-_KEEP_ENDED]
    _queue_play(None, {'kind': FEED_PLAY_REDIRECTED, 'at': datetime.utcnow(), 'feed_id': feed_id,
                       'label': label, 'client': client, 'feed_login': login, 'channel_id': member.id,
                       'channel_name': member.name, 'account_id': member.account_id,
                       # The line is all a redirect leaves, so it says why the player was sent
                       # to a copy and not the channel itself.
                       'message': play.copy_why or None,
                       _LOGIN_ID_KEY: _tuning_login_id()})
    log.info('Viewer from %s: %s redirected to channel %d (%s) on account %d%s', client,
             label, member.id, member.name, member.account_id,
             f' ({play.copy_why})' if play.copy_why else '')
    # What the channel page's Copy hands out: the host and credentials the next stream on the
    # account would be launched with, never the stored URL's playlist host and login when the
    # user turned them off (DESIGN-account-providers.md §14.4). The stored URL, byte for byte,
    # for an account that lists no host and no login (next_stream() answers None).
    from .account_links import next_stream, next_stream_url
    if member.account is None:
        return member.stream_url
    return next_stream_url(member.stream_url, member.account_id,
                           next_stream(member.account, cfg)) or member.stream_url


# ── Surfaces ───────────────────────────────────────────────────────────────────────────────

def readiness_facts(cfg=None) -> dict:
    """What the readiness check reads, gathered once (app/readiness.py)."""
    from .database import Account
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    fcfg = feed_config(cfg)
    from . import public_listener
    from .database import OutputFeedLogin
    facts = {'enabled': is_enabled(fcfg), 'mode': mode_of(fcfg), 'reserve_fits': reserve_fits(fcfg),
             'served': 0, 'missing_held_accounts': [], 'logins_on': 0, 'short_passwords': [],
             'direct_logins': 0,
             'public': public_listener.service_public(cfg, public_listener.SERVICE_OUTPUT_FEED)}
    if not facts['enabled']:
        return facts
    on = OutputFeedLogin.query.filter_by(enabled=True).order_by(OutputFeedLogin.id).all()
    facts['logins_on'] = len(on)
    facts['direct_logins'] = sum(1 for r in on if r.provider_direct)
    # Names only, never a password: readiness says which login to change (dev/changelog/1781).
    facts['short_passwords'] = [r.name or r.username for r in on
                                if len(r.password or '') < STRONG_PASSWORD_LENGTH]
    facts['served'] = len(catalog(cfg))
    held = held_seats_map(fcfg)
    if held and redirects_some(fcfg):
        present = {a.id for a in Account.query.filter(Account.id.in_(list(held))).all()}
        facts['missing_held_accounts'] = sorted(a for a in held if a not in present)
    return facts


def bundle_facts(cfg=None) -> dict:
    """The support bundle's view: config, the live count and the last ended sessions by reason.
    Ids only, never a name - the sanitizer never sees this module's labels. The logins are rows,
    not config (dev/changelog/1781); a username or password left in the block by hand is still
    never copied."""
    fcfg = feed_config(cfg)
    out = {k: v for k, v in fcfg.items() if k not in ('username', 'password')}
    out['viewers_now'] = len(live_sessions())
    out['recent_ended'] = [{
        'feed_id': s.feed_id, 'group_id': s.group_id, 'channel_id': s.channel_id,
        'account_id': s.account_id, 'reason': s.reason, 'bytes_sent': s.bytes_sent,
        'failovers': len(s.failovers),
        'started_at': iso_or_none(s.started_at), 'ended_at': iso_or_none(s.ended_at),
    } for s in recent_ended()]
    out['recent_refused'] = [{
        'feed_id': r['feed_id'], 'count': r['count'], 'at': iso_or_none(r['at'])}
        for r in recent_refused()]
    out['recent_redirects'] = [{
        'feed_id': r['feed_id'], 'channel_id': r['channel_id'], 'account_id': r['account_id'],
        'at': iso_or_none(r['at'])} for r in recent_redirects()]
    return out


def reset_for_tests():
    """Stop everything and forget every session. tests/support/app.py only."""
    global _last_prune_mono, _writer_app, _samples_folder_swept, _duplicating, _duplicates_looked
    global _rewind_swept
    stop_all(REASON_SHUTDOWN)   # which deletes every sample, so _samples is empty after it
    with _own_lock:
        _own_starting.clear()
    _pip_engine().reset_for_tests()
    wait_for_reaper()
    with _lock:
        _sessions.clear()
        _internal.clear()
        _connections.clear()
        _refused.clear()
        _duplicating = {}
        _duplicates_looked = 0.0
        _login_starting.clear()
        _login_changes.clear()
        _list_fetched.clear()
        _lineup_changes.clear()
        _lineup_now.clear()
        _accounts_changes.clear()
        _accounts_now.clear()
        del _redirects[:]
    discard_play_log()
    with _lock:
        del _shutdown_lines[:]
        _writer_app = None
    _last_prune_mono = None
    _samples_folder_swept = 0.0
    _rewind_swept = False
    login_failures.reset()
    forget_answers()
    with _answers_lock:
        _answer_builds.clear()
