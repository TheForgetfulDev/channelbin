import json
import logging
from datetime import datetime

from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.types import TypeDecorator

from . import db
from .ui_constants import DEFAULT_COLOR

log = logging.getLogger(__name__)

# ── Event type constants ──────────────────────────────────────────────────────

SEGMENT_STARTED        = 'SEGMENT_STARTED'
SEGMENT_ENDED          = 'SEGMENT_ENDED'
STALL_DETECTED         = 'STALL_DETECTED'
RESTART_ATTEMPTED      = 'RESTART_ATTEMPTED'
RESTART_SUCCEEDED      = 'RESTART_SUCCEEDED'
RESTART_FAILED         = 'RESTART_FAILED'
# Fires when the capture phase ends (stop time / graceful stop) and concatenation is
# about to begin - NOT when the recording is fully done (that's CONCATENATION_DONE).
# Renamed from RECORDING_COMPLETE 2026-07-16; existing rows migrated in _migrate_db().
CAPTURE_COMPLETE       = 'CAPTURE_COMPLETE'
CONCATENATION_STARTED  = 'CONCATENATION_STARTED'
# The outcome is carried in the type, never in a prefix of the detail: DONE is a joined file
# and nothing else, FAILED is a join that gave up (no valid segments, no disk space, an ffmpeg
# error). DONE used to cover both, so a failure rendered in the success color
# (dev/changelog/1140).
CONCATENATION_DONE     = 'CONCATENATION_DONE'
CONCATENATION_FAILED   = 'CONCATENATION_FAILED'
RECORDING_FAILED                    = 'RECORDING_FAILED'
RECORDING_FAILED_DEAD_STREAM        = 'RECORDING_FAILED_DEAD_STREAM'
# Dead-stream fast-fail or the consecutive-failure limit tripped with the recording's window
# still open - status -> RETRYING instead of an immediate failure, until the window is over
# (dev/changelog/1793). See app/watchdog.py's dead-stream give-up branch and
# Product Principle 2 ("complete the recording at almost all costs").
RECORDING_RETRY_SCHEDULED           = 'RECORDING_RETRY_SCHEDULED'
# The capture ran out of things to try before its stop time, holding data, so it ended there and
# what it holds is joined (Recording.gave_up_reason, dev/changelog/1404). A capture that holds
# nothing is still RECORDING_FAILED / RECORDING_FAILED_DEAD_STREAM.
CAPTURE_GAVE_UP                     = 'CAPTURE_GAVE_UP'
RECORDING_RESUMED                   = 'RECORDING_RESUMED'
# resume_recording() found an "open" (ended_at=None) segment whose file was still growing
# on disk - a live process almost certainly already owns this recording. Refused to close
# the segment or launch a second capture; no state was changed. See dev/docs/BUGS.md
# 2026-08-14 and app/recorder.py::_segment_file_is_growing().
RECORDING_RESUME_REFUSED            = 'RECORDING_RESUME_REFUSED'
# The service was not running when this recording's stop time passed - proven, not
# guessed: had the app been up, the stop job would have fired and closed the recording
# normally. So capture ended when the app died and the rest of the scheduled window was
# never recorded. Distinct from RECORDING_RESUMED, which is the routine "picked this back
# up after a restart" marker and reads as normal operation on its own. See
# app/scheduler.py::_report_capture_lost_to_outage() and dev/docs/BUGS.md 2026-08-17.
CAPTURE_LOST_TO_OUTAGE              = 'CAPTURE_LOST_TO_OUTAGE'
# start_recording() deferred (recording.post_process.collision_policy == 'wait') because a
# live mp4 conversion was using local resources when this recording's start_time arrived. It
# retries on a short timer and either starts once the conversion clears, or is marked
# RECORDING_FAILED if its own stop_time passes first. See app/recorder.py::start_recording()
# and app/scheduler.py::reschedule_recording_start().
RECORDING_START_DEFERRED            = 'RECORDING_START_DEFERRED'
# The start or stop job of a recording raised (app/scheduler.py::_start_job / _stop_job).
# extra_data: job ('start' | 'stop'), error, tries. Written on the first raise and again
# whenever the error changes, never once per try: the job is retried every minute and one
# cause repeats for as long as it lasts (dev/changelog/1590).
RECORDING_JOB_ERROR                 = 'RECORDING_JOB_ERROR'
RECORDING_ABORTED                   = 'RECORDING_ABORTED'
RECORDING_PAUSED                    = 'RECORDING_PAUSED'
RECORDING_MANUALLY_STOPPED          = 'RECORDING_MANUALLY_STOPPED'
RECORDING_CREATED_AFTER_EVENT_START = 'RECORDING_CREATED_AFTER_EVENT_START'
# Written with every recording a person made, in the commit that creates it, so a recording
# nobody remembers making says where it came from. extra_data['source'] is a key of
# RECORDING_SOURCES. An auto-record rule's recording carries RECORDING_RULE_SCHEDULED instead
# (dev/changelog/1593).
RECORDING_CREATED                   = 'RECORDING_CREATED'
RECORDING_STARTED_LATE              = 'RECORDING_STARTED_LATE'
RECORDING_STOPPED_EARLY             = 'RECORDING_STOPPED_EARLY'
RECORDING_EDITED                    = 'RECORDING_EDITED'
RECORDING_STOP_TIME_ADJUSTED        = 'RECORDING_STOP_TIME_ADJUSTED'
RECORDING_HANDOFF                   = 'RECORDING_HANDOFF'
# Group-backed recordings (Recording.group_id set): which member feed was chosen at record
# start, and mid-recording switches to another member after the active feed died.
GROUP_MEMBER_SELECTED               = 'GROUP_MEMBER_SELECTED'
GROUP_FAILOVER                      = 'GROUP_FAILOVER'
# The group's format lock left no eligible member and the recording went ahead anyway,
# from the best-ranked recording-enabled member whatever its format
# (DESIGN-channel-groups-model.md 15.2). The third of that section's three voices, and the
# only one that survives onto the artifact: without it there is a file six weeks later
# whose format nobody can explain.
RECORDING_FORMAT_OVERRIDE           = 'RECORDING_FORMAT_OVERRIDE'
# A segment was captured at a different resolution/fps than the one this recording opened
# with, so the finished file changes format part-way through (DECIDED 12,
# DESIGN-channel-groups-model.md 5.1). Written off the segment's own capture-time probe
# rather than off the failover decision, because the same member's feed can drift under us
# without any failover at all - measured, not assumed: the concat and the mp4 conversion
# both absorb the change without an error, and the mp4 then declares one resolution for a
# file that has two (dev/changelog/754). Silence here is exactly the defect this app exists
# to refuse, so the fact rides on the artifact. Two writers, told apart by extra['basis']:
# 'segment_open' is the watchdog, live, from a segment's first seconds only; 'format_survey'
# is the post-capture survey, which measures every stretch of the whole file - including a
# change inside one segment, which the watchdog never sees (dev/changelog/1201).
RECORDING_FORMAT_CHANGED            = 'RECORDING_FORMAT_CHANGED'
# Channel-backed (non-group) recording whose frozen Recording.url no longer matched the
# channel's current stream_url - the provider rewrote its stream domain and/or embedded
# creds and sync repointed the Channel row. Logged only when the URL actually changed.
RECORDING_URL_RERESOLVED            = 'RECORDING_URL_RERESOLVED'
# This recording's capture failed because the account's active host stopped resolving, and
# that failure rolled the account onto its next listed host (app/account_links.py). Logged
# on the recording that triggered the roll, naming both hosts; its next segment launches
# on the new URL through the re-resolve above. A stall, a timeout or a refused connection
# never rolls, so this event is always paired with a resolver error in the stderr tail.
RECORDING_HOST_ROLLED               = 'RECORDING_HOST_ROLLED'
RECORDING_LOGIN_REFUSED             = 'RECORDING_LOGIN_REFUSED'
# Recordings on two or more accounts of one provider stalled within a few minutes of each
# other, so the stall this recording just logged is most likely the provider's, not the
# channel's or the account's (app/provider_stalls.py, dev/changelog/1476). Written on every
# recording in the window once the second account joins it; the PROVIDER_STALLS_CORRELATED
# alert is raised once per provider per window.
PROVIDER_STALLS_CORRELATED          = 'PROVIDER_STALLS_CORRELATED'
# Logged on the NEW recording when it was created via "Find Another Airing" replace mode
# (the SCHEDULED recording it replaced is deleted in the same request).
RECORDING_REPLACED_OTHER            = 'RECORDING_REPLACED_OTHER'
# An auto-record rule made this recording (app/auto_rules.py, DESIGN-autoschedule.md §6).
# Written in the same commit as the recording and the rule's ledger row, so it names the
# rule even after the rule is deleted and Recording.rule_id goes back to NULL. Carries the
# matched program, the channels it was chosen over and the warnings it was scheduled with.
RECORDING_RULE_SCHEDULED            = 'RECORDING_RULE_SCHEDULED'
# The recording's start and stop jobs could not be registered after it was created - twice,
# since the creating path retries once. The row exists and is SCHEDULED with nothing to start
# it until the periodic check arms it again (scheduler._unarmed_start_job, within half an hour
# of its start) or a restart re-registers every future SCHEDULED recording. Its own type: a
# recording with nothing armed to start it is a different fact from any of the creation
# events beside it.
RECORDING_START_NOT_ARMED           = 'RECORDING_START_NOT_ARMED'
# The periodic check, or a pass that follows this recording, found it SCHEDULED with no start
# job (an earlier re-arm failed twice, RECORDING_START_NOT_ARMED) and armed it again at its
# own times. Its own type:
# the answer to "will it start on its own" changed back, and the note above stays true of then.
RECORDING_START_REARMED             = 'RECORDING_START_REARMED'
# The guide moved the program an auto-record rule scheduled this recording for, and the rule
# moved the recording with it (DESIGN-autoschedule.md §5): the old and new air times and the
# old and new windows. The only record of where the program was before the move, since the
# move rewrites program_start_time/program_stop_time.
RECORDING_RULE_RETRACKED            = 'RECORDING_RULE_RETRACKED'
# The guide moved this recording's program and the rule did NOT move the recording: the user
# had edited its times (the rule stops tracking it), it had already started, finished or been
# cancelled, or another recording already records the program at its new time.
# Names where the program went and why the recording stayed - a recording capturing a slot
# its program left must say so on its own page. A different fact from the move above, so a
# different type.
RECORDING_RULE_PROGRAM_MOVED        = 'RECORDING_RULE_PROGRAM_MOVED'
# The rule that scheduled this recording had its search changed so that it no longer matches
# the recording's program, and the person chose to keep it: it stays SCHEDULED as an ordinary
# recording, with rule_id cleared, so it no longer counts toward the rule's cap or follows its
# program (DESIGN-autoschedule.md §8, dev/changelog/1203). Without it, the "Scheduled by rule"
# line on the recording's page disappears with no reason given.
RECORDING_RULE_RELEASED             = 'RECORDING_RULE_RELEASED'
# A SCHEDULED recording's channel_id/url were rewritten by the duplicate-repoint helper
# (DESIGN-sync-resilience.md §6) - the channel it targeted was missing from the provider
# feed and the same stream survives on another channel row.
RECORDING_REPOINTED                 = 'RECORDING_REPOINTED'
# A SCHEDULED single-channel recording found its account with no connection free at start and
# moved to another channel carrying the same program, on an account with one free
# (app/seat_moves.py, dev/changelog/1611). extra_data names both channels and accounts and the
# health tier the new one was taken from.
RECORDING_MOVED_FOR_CONNECTION      = 'RECORDING_MOVED_FOR_CONNECTION'
# A single-channel recording that had not started, or any recording that was resuming, moved
# to another account's copy of the same provider stream, because its own account could not
# carry it (app/recording_copies.py, dev/changelog/1885, 1891). extra_data names both rows and
# both accounts, and for a group recording whether the row is a member.
# A move while it is capturing is a GROUP_FAILOVER carrying extra_data['stream_copy'].
RECORDING_MOVED_TO_COPY             = 'RECORDING_MOVED_TO_COPY'
# A SCHEDULED single-channel recording of a game moved before it started: its own channel failed
# the game check and another channel carrying the game passed (app/game_check.py,
# dev/changelog/1805). extra_data names both channels and accounts and the passing test.
RECORDING_MOVED_AFTER_CHECK         = 'RECORDING_MOVED_AFTER_CHECK'
# The record-start refresh of Recording.metadata_description/_category/_rating found the
# program's listing again and at least one value had moved since the recording was
# scheduled - the provider revised the synopsis, re-genred it, or re-rated it. Logged only
# when something actually changed, and it names both values: a recording whose description
# does not match what the guide showed when it was set up is otherwise unexplainable.
RECORDING_METADATA_REFRESHED        = 'RECORDING_METADATA_REFRESHED'
# The same refresh declined to run because Recording.metadata_locked is set. The user's
# correction standing while a provider revision is ignored is a decision the app made on
# their behalf, so it says so rather than leaving them to infer it from a description that
# quietly stopped tracking the guide.
RECORDING_METADATA_REFRESH_SKIPPED  = 'RECORDING_METADATA_REFRESH_SKIPPED'
# A user corrected what this recording says about itself: any of the written title, the
# synopsis, the genre or the rating, the lock that suppresses the record-start refresh, or
# the per-recording switch for whether a sidecar is written at all. Names every value that
# moved and both sides of each one, because a recording whose description no longer matches
# the guide has to be explicable a month later - and because the lock and the switch each
# store the user's answer to a judgment call, which CLAUDE.md's participation-switch rule
# says may never move without a surface saying so.
RECORDING_METADATA_EDITED           = 'RECORDING_METADATA_EDITED'
# The .nfo file and poster that describe a finished recording to a media server were
# written beside it (app/metadata_sidecar.py). Logged so a library showing the wrong
# summary, or nothing at all, can be traced to what this app actually wrote and when.
METADATA_SIDECAR_WRITTEN            = 'METADATA_SIDECAR_WRITTEN'
# The same write failed - the folder went read-only, the mount dropped, the disk filled.
# The recording is complete and untouched either way: a file that only describes the
# artifact may never be allowed to damage it.
METADATA_SIDECAR_FAILED             = 'METADATA_SIDECAR_FAILED'
# The recording was matched to a TheSportsDB event through its guide listing, or moved to a
# different one, or a person put back a match they had removed (app/sports_data.py,
# dev/changelog/1464). Names the event and why it matched.
RECORDING_SPORTS_LINKED             = 'RECORDING_SPORTS_LINKED'
# A person said the recording is not the event it was matched to.
RECORDING_SPORTS_REMOVED            = 'RECORDING_SPORTS_REMOVED'
# An auto-record rule recorded this game from an event channel, and what it read then changed:
# the channel no longer names the game, or the start it can stand behind moved. The recording
# keeps its slot (DESIGN-sports-data.md 10, dev/changelog/1491); one made on TheSportsDB's own time
# moves with it instead and says RECORDING_SPORTS_RETIMED (dev/changelog/1660).
# `extra['reason']` is `renamed` or `start`.
RECORDING_RULE_GAME_CHANGED         = 'RECORDING_RULE_GAME_CHANGED'
# ChannelBin moved an automated recording of a game (a rule's, or one a league page's Record made)
# to the window the league's answer to which time a game goes by gives it, or back to the
# listing's when the two times agree again (app/sports_follow.py, dev/changelog/1631). Holds both
# windows and both starts.
RECORDING_SPORTS_RETIMED            = 'RECORDING_SPORTS_RETIMED'
# The game's time moved, and this automated recording was left where it is: a person set its
# times, so it is theirs, or one of the other reasons app/sports_follow.py names in `extra['reason']`.
RECORDING_SPORTS_TIME_KEPT          = 'RECORDING_SPORTS_TIME_KEPT'
# Cover both with the two starts too far apart for one recording: ChannelBin scheduled, moved or
# removed the second recording, the one in case the other time is right (Recording.sports_cover_for_id).
# On both recordings; `extra['kind']` is `added`, `moved` or `removed`.
RECORDING_SPORTS_SECOND             = 'RECORDING_SPORTS_SECOND'
# Timeline damage found in the concatenated .ts (gaps/missing frames that break player
# seeking) - logged when post_process.reencode_mode='damaged' decides to re-encode.
SEEK_DAMAGE_DETECTED   = 'SEEK_DAMAGE_DETECTED'
# The capture's frame rate changed partway through (a stall restart landing on a different
# variant of the same feed) and post_process.reencode_mode='damaged' chose to re-encode to
# normalize it to one constant rate. Deliberately NOT SEEK_DAMAGE_DETECTED: the timeline is
# intact, and reporting a rate change as missing video is the exact defect this pair of
# events replaced (dev/changelog/866). One flag, one meaning.
MIXED_FRAME_RATE_DETECTED = 'MIXED_FRAME_RATE_DETECTED'
# The recording is not one consistent format - its picture size changed partway through, or
# it is bigger than recording.post_process.max_height - and post_process.reencode_mode=
# 'damaged' chose to re-encode it to its own biggest format. One event per reason, the reason
# in extra_data['kind'] (normalize.REASON_*). Like MIXED_FRAME_RATE_DETECTED, never damage
# (dev/changelog/1184).
FORMAT_NORMALIZE_NEEDED = 'FORMAT_NORMALIZE_NEEDED'
# A captured segment was thrown away instead of being joined into the final file, because
# what came back was the provider's "channel offline" placeholder clip rather than the
# channel. Detected by ratio, never by byte count: a finite clip drained at 250-500x real
# time delivers ten minutes of content in five seconds of wall clock and then ends on a
# clean EOF, which no live feed does (dev/changelog/957). An action the app took, so it is
# its own type rather than a DIAGNOSTICS measurement - and a loud one, because the
# alternative is 60 minutes of black in the middle of a race that nothing on any surface
# explains.
SEGMENT_DISCARDED      = 'SEGMENT_DISCARDED'
# A capture was killed because its feed kept delivering content faster than real time for a
# sustained window - the signature of a provider re-serving the same few seconds over and
# over (dev/changelog/964). Named for what was MEASURED and not for what it is believed to
# mean: the ratio proves the delivery rate, it does not prove the picture is frozen, and an
# event asserting a diagnosis this app cannot make would be the unexplainable number
# Product Principle 1 forbids, pointed the other way. Its own type rather than a
# DIAGNOSTICS measurement for the same reason SEGMENT_DISCARDED is - the app acted.
FAST_DELIVERY_DETECTED = 'FAST_DELIVERY_DETECTED'
# The watchdog turned on real-time pacing (-re) for one channel for the rest of a recording,
# because a segment on it was stopped for fast delivery AND ffmpeg had reconnected inside
# that segment. Some providers answer a reconnect by re-sending their whole back-buffer, so
# an unpaced read that keeps timing out at the live edge replays the same stretch over and
# over; pacing keeps the read behind the live edge the way a player does (dev/changelog/997).
# Its own type because the app acted - and it never writes Channel.pace_realtime, which is
# the user's answer and not the engine's.
# Written until dev/changelog/1423 and still on older recordings' event logs.
CAPTURE_PACING_ENABLED = 'CAPTURE_PACING_ENABLED'
# ffmpeg's video frame count stopped moving while the segment file kept growing - the feed's
# video stopped and something else, most likely its audio, is still being recorded. A
# measurement, but its own type rather than a DIAGNOSTICS kind for the reason
# RECORDING_FORMAT_CHANGED is one: it describes a stretch of the finished file the user
# needs to see. The event says what the watchdog did about it - a restart, a move to another
# member, or staying on the audio - since the segment row only says VIDEO_STOPPED. RESUMED
# is the other end of the same stretch, on the same segment or on the restart that brought
# the picture back (dev/changelog/1209, 1210).
CAPTURE_VIDEO_STOPPED  = 'CAPTURE_VIDEO_STOPPED'
CAPTURE_VIDEO_RESUMED  = 'CAPTURE_VIDEO_RESUMED'
# Generic carrier for "here is something the app measured", emitted on both good and bad
# verdicts so a healthy recording still says what was checked (dev/changelog/330). The
# specific measurement is named in extra_data['kind'] ('timeline_scan', 'capture_health',
# ...), NOT by adding a new event type per stat - a future diagnostic costs no schema, no
# ev_cls entry and no catalog churn. Never overload SEEK_DAMAGE_DETECTED for this: that
# name asserts damage, and one flag must mean one thing.
DIAGNOSTICS            = 'DIAGNOSTICS'
# The concat's output is committed and post-processing has started reading it back
# (REC_STATUS_ANALYZING). Distinct from CONCATENATION_DONE, which is the concat's own
# closing fact: this one says the NEXT phase has begun, and it is what stops the event log
# reading as though a finished concat had restarted (dev/changelog/867).
POSTCAPTURE_ANALYSIS_STARTED = 'POSTCAPTURE_ANALYSIS_STARTED'
# The same phase was reached again - a service restart, a crash resume, a Retry - and skipped
# because Recording.analysis_completed_at says it already finished. Its own type rather than a
# differently-worded POSTCAPTURE_ANALYSIS_STARTED: one flag, one meaning, and the timeline has
# to be able to say "this file was not re-read" rather than implying it was
# (dev/changelog/951).
POSTCAPTURE_ANALYSIS_SKIPPED = 'POSTCAPTURE_ANALYSIS_SKIPPED'
CONVERSION_STARTED     = 'CONVERSION_STARTED'
# A supervised conversion attempt died or stalled and auto-restart re-spawned ffmpeg
# (post_process.auto_restart) - a stream copy from scratch, a re-encode from its
# conversion_parts_* checkpoint (dev/changelog/955). Distinct from CONVERSION_STARTED so the
# event log reads honestly when a conversion loops - one flag, one meaning.
CONVERSION_RESTARTED   = 'CONVERSION_RESTARTED'
# A conversion yielded local resources to a recording (recording.post_process.
# collision_policy) - either parked before it started, or suspended mid-encode, because a
# recording is IN_PROGRESS, imminent, or doing its own post-capture work. Distinct from
# CONVERSION_RESTARTED: this is never a failure and never counts against
# max_restart_attempts.
CONVERSION_YIELDED     = 'CONVERSION_YIELDED'
# The wait a CONVERSION_YIELDED opened is over and the conversion is working again. Its own
# type rather than a second CONVERSION_YIELDED with different wording: a yield with no
# resume after it means the app is still waiting, and that has to be readable off the
# timeline rather than inferred from what follows (dev/changelog/952).
CONVERSION_RESUMED     = 'CONVERSION_RESUMED'
# Three outcomes, three types, for the same reason as CONCATENATION_DONE/_FAILED above:
# DONE is a finished file, FAILED is a give-up, CANCELLED is the user calling it off (the
# source .ts is kept either way). CONVERSION_DONE used to cover all three (dev/changelog/1140).
CONVERSION_DONE        = 'CONVERSION_DONE'
CONVERSION_FAILED      = 'CONVERSION_FAILED'
CONVERSION_CANCELLED   = 'CONVERSION_CANCELLED'
# The finished conversion is missing video its source has - a hole the converter made, found
# by scanning the output before the source could be deleted. Each gap is named with its
# times. The recording still completes (the file plays) and the source is kept, so a Retry
# can convert it again (dev/changelog/1200).
CONVERTED_FILE_GAPS    = 'CONVERTED_FILE_GAPS'
# What happened to the joined .ts once a conversion finished: deleted under
# post_process.delete_source, or kept and why. The deletion was silent before
# dev/changelog/1200, so a recording whose source was gone could only be inferred.
SOURCE_DELETED         = 'SOURCE_DELETED'
SOURCE_KEPT            = 'SOURCE_KEPT'
# Two outcomes, two types, as for the join and the conversion above: MOVED is the file at
# its move_on_complete destination (or already there), MOVE_FAILED is a move that left it
# where it was. FILE_MOVED used to carry both with the outcome only in a `Move FAILED`
# prefix of the detail, so a failed move rendered in the event log's success color
# (migration 97 retyped the old rows).
FILE_MOVED            = 'FILE_MOVED'
FILE_MOVE_FAILED       = 'FILE_MOVE_FAILED'
SCRIPT_EXECUTED        = 'SCRIPT_EXECUTED'
# Pre-recording health check (DESIGN-prerecord-checks.md §3-4): a channel_tester run fired
# a lead time before this recording's start_time, testing the channel (or would-be group
# member) that will actually record. Logged on the recording being protected. A recording of
# a game gets the game check instead (app/game_check.py, dev/changelog/1805): one event per
# pass over the game's channels, extra_data['kind'] == 'game' and a turn per channel.
PRE_CHECK_PASSED       = 'PRE_CHECK_PASSED'
PRE_CHECK_FAILED       = 'PRE_CHECK_FAILED'
PRE_CHECK_SKIPPED      = 'PRE_CHECK_SKIPPED'

# ── Channel event type constants ──────────────────────────────────────────────

CHANNEL_ADDED_TO_GUIDE          = 'CHANNEL_ADDED_TO_GUIDE'
CHANNEL_REMOVED_FROM_GUIDE      = 'CHANNEL_REMOVED_FROM_GUIDE'
CHANNEL_HEALTH_OVERRIDE_CHANGED = 'CHANNEL_HEALTH_OVERRIDE_CHANGED'
CHANNEL_GROUPED                 = 'CHANNEL_GROUPED'
CHANNEL_UNGROUPED               = 'CHANNEL_UNGROUPED'
# Written by apply_failover_health_observation (app/health_score.py) on the *abandoned*
# member when a group-backed recording fails over mid-flight - the score hit that member
# takes is otherwise invisible on its own Activity Timeline (dev/docs/BUGS.md 2026-08-10).
CHANNEL_FAILOVER_HEALTH_OBSERVATION = 'CHANNEL_FAILOVER_HEALTH_OBSERVATION'
# The sibling of the above for a member a recording moved off VOLUNTARILY because it kept
# stalling (dev/changelog/889). A separate type because the two carry different scores and
# mean different things: that one is the recording fail floor on a feed that died, this one
# is the member's own measured share on a feed that was still delivering.
CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION = 'CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION'
# The third of that family, for a member that answered a recording with the provider's
# "channel offline" placeholder clip instead of the channel (app/health_score.py::
# apply_placeholder_health_observation, dev/changelog/957). Its own type for the same reason
# the two above are separate: this one carries the flat recording fail floor on a feed that
# demonstrably served no content, which is a different fact from either a feed that died or
# a feed that was still delivering while stalling.
CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION = 'CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION'
# The fourth, for a member whose feed delivered content faster than real time for a
# sustained window during a recording (app/health_score.py::
# apply_fast_delivery_health_observation, dev/changelog/964). Separate from the placeholder
# type beside it although both carry the same flat fail floor: one member served a finite
# offline clip and the other served a live-looking stream that was worthless, and a channel
# page that could not tell those apart would send its reader looking for the wrong problem.
CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION = 'CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION'
# The IPTV output's counterpart of the four above, written by apply_play_health_observation
# (app/health_score.py) on a channel a play left because its feed went bad: the same fail floor
# and weight the recording's observation for the same verdict carries. One type for every
# verdict, its REASON_* in extra_data['reason'], since a play has one move where a recording
# has four (dev/changelog/1799's parity rule).
CHANNEL_PLAY_HEALTH_OBSERVATION = 'CHANNEL_PLAY_HEALTH_OBSERVATION'
# Its other half, written by apply_clean_play_health_observation (app/health_score.py) on a
# channel a play watched for at least output_feed.PLAY_CREDIT_MIN_SECONDS and left for a reason
# that says nothing against its feed: the formula and weight a finished recording's own
# observation carries, with no file to look at in either. Its own type rather than a second
# meaning of CHANNEL_PLAY_HEALTH_OBSERVATION, every row of which is the fail floor
# (dev/changelog/1841).
CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION = 'CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION'
# Written by _write_channel_url_drift_events (app/accounts.py) for every channel a sync
# rewrote Channel.stream_url on (DESIGN-url-drift.md 4/3) - the per-channel counterpart to
# the account-level PROVIDER_URLS_CHANGED alert, which only fires above a channel-count
# threshold. Written for every drifted channel regardless of that threshold, by design.
CHANNEL_URL_CHANGED = 'CHANNEL_URL_CHANGED'
# The human's hide/show answer for this channel moved - Channel.hidden_override, written
# only by channel_hiding.set_hidden_override(). Deliberately the ONLY hide-related event:
# Channel.hidden is a derived cache recomputed in bulk over the whole table, so logging its
# effective moves would write tens of thousands of events saying nothing a rule change does
# not already explain (dev/changelog/775).
CHANNEL_HIDE_OVERRIDE_CHANGED = 'CHANNEL_HIDE_OVERRIDE_CHANGED'
# The user rolled this channel's health score back by hand - a full reset, or one
# step-back-one-observation click (app/health_recompute.py, dev/changelog/895). ONE type for
# both: they are the same mechanism at two sizes, and extra_data['action'] says which. The
# score moving without an observation behind it is exactly the number a user cannot
# otherwise explain, so this event carries what was unwound and the before/after value.
CHANNEL_HEALTH_ROLLBACK = 'CHANNEL_HEALTH_ROLLBACK'
# The stored score was rewritten from this channel's observation ledger with nothing newly
# excluded, because the stored number had stopped matching what the ledger replays to
# (app/health_recompute.py::recompute_in_place). Deliberately NOT CHANNEL_HEALTH_ROLLBACK:
# that type asserts the user unwound an observation by hand, and nothing was unwound here.
# The score moving with no observation behind it is the number a user cannot otherwise
# explain, so this event carries the before/after value and the reason (dev/changelog/951).
CHANNEL_HEALTH_RECOMPUTED = 'CHANNEL_HEALTH_RECOMPUTED'
# The user deleted one health check from this channel's Test History
# (app/health_recompute.py::apply_test_deletion, dev/changelog/1149). Deliberately NOT
# CHANNEL_HEALTH_ROLLBACK: that type means an observation stopped counting and is still on
# record, and this one is gone. Written whether or not the test counted, since a row leaving
# the history is itself worth accounting for; extra_data['counted'] says whether the score
# moved, with the before/after value.
CHANNEL_TEST_DELETED = 'CHANNEL_TEST_DELETED'
# Rows of one stream on different accounts held different answers from a person (notes, the
# default profile, pacing, the health check switch) when they became one channel, at the upgrade or when two provider channels
# merged. Written only by app/channel_answers.py, on the channel's lead row, naming each
# row's value and the one kept, so nothing is overwritten in silence (dev/changelog/2042).
CHANNEL_ANSWERS_MERGED = 'CHANNEL_ANSWERS_MERGED'
# The EPG source a channel's guide comes from moved from one source to another
# (app/epg_sources.py, DESIGN-epg-sources.md §5.4). Written only for a move between two
# sources: a channel gaining its first guide or losing its last is counted on the source
# and, for a loss, named on the sync log and, past its threshold, in EPG_SOURCE_COVERAGE_LOST -
# one event per channel per provider hiccup would bury the timeline (dev/changelog/1101, 1360).
CHANNEL_EPG_SOURCE_CHANGED = 'CHANNEL_EPG_SOURCE_CHANGED'
# The user set or cleared this channel's EPG key for one source (EpgChannelKey, written only
# by app/epg_sources.py::set_channel_key). extra_data carries source_id, the key and what
# saving it did to the listings ('outcome', epg_sources.KEY_*): the channel page reads the
# latest one per source to say a key is waiting for that source's next refresh
# (dev/changelog/1102).
CHANNEL_EPG_KEY_CHANGED = 'CHANNEL_EPG_KEY_CHANGED'
# The user moved one source's listings for this channel earlier or later, or stopped
# (EpgChannelOffset, written only by app/epg_sources.py::set_channel_offset). extra_data
# carries source_id, minutes and previous (dev/changelog/2289).
CHANNEL_EPG_OFFSET_CHANGED = 'CHANNEL_EPG_OFFSET_CHANGED'
# The user set or cleared this channel's EPG source override
# (ProviderChannel.epg_source_override_id, written only by app/epg_sources.py::set_source_override). extra_data carries source_id and
# previous; detail says where the guide comes from after it (dev/changelog/1107).
CHANNEL_EPG_SOURCE_OVERRIDE_CHANGED = 'CHANNEL_EPG_SOURCE_OVERRIDE_CHANGED'
# Which sources continue this channel's guide past the end of its first one changed
# (epg_sources.place_stretches(), dev/changelog/1722). The first source changing is
# CHANNEL_EPG_SOURCE_CHANGED; a seam that only moved with a refresh writes nothing.
CHANNEL_EPG_FILL_CHANGED = 'CHANNEL_EPG_FILL_CHANGED'
# A replacement was accepted (app/channel_successors.py, dev/docs/DESIGN-channel-successors.md):
# written on both rows, the old channel and the new one, and extra_data['role'] says which
# side this row is. extra_data also names the other channel, the link row and what each piece
# of carried state did ('carried', 'kept_own', 'not_asked'). Replacing back, the undo, writes
# it again with extra_data['undo'] set.
CHANNEL_REPLACED = 'CHANNEL_REPLACED'
# The new channel's score started or stopped counting the old channel's history: the link's
# health switch (ChannelReplacement.health_carried) moved, at the accept or later on the
# channel page. Carries the score before and after, since the score moves with no
# observation behind it (dev/docs/DESIGN-channel-successors.md section 6).
CHANNEL_HEALTH_HISTORY_CARRIED = 'CHANNEL_HEALTH_HISTORY_CARRIED'
# A recording moved between two accounts' rows of what is stored as one provider stream, and
# the two probed at different formats. One stream has one format, so this is evidence the two
# rows are not the same stream; written on both, naming the recording and both formats
# (app/watchdog.py::_check_format_pin, dev/changelog/1885).
CHANNEL_COPY_FORMAT_DIFFERS = 'CHANNEL_COPY_FORMAT_DIFFERS'
# A person kept this channel off games (a ChannelAvoid row set on it), or took that answer back:
# Remove on a game's listings or "Problem with this channel?" on a play (app/channel_avoids.py, dev/changelog/1889).
# extra_data['action'] is 'set', 'undone' or 'moved' (an every-copy answer moved here from a copy
# that was deleted, with from_channel_id), with the answer's id, scope, reach, reason, note, source
# and target. One type for all three: the same answer at its ends and in between.
CHANNEL_AVOID_CHANGED = 'CHANNEL_AVOID_CHANGED'

# ── Channel group event type constants ────────────────────────────────────────
#
# ChannelGroupEvent carries facts about a GROUP that ChannelEvent structurally cannot:
# channel_events is keyed on channel_id with no group_id, so it cannot answer a
# per-membership question, and channels here belong to more than one group. A
# channel-scoped fact still belongs on ChannelEvent - member add/remove stays
# CHANNEL_GROUPED/CHANNEL_UNGROUPED and must not be duplicated here.

# A participation checkbox changed on one membership: which one, which direction, and
# who changed it. Always carries channel_id.
GROUP_MEMBER_PARTICIPATION      = 'GROUP_MEMBER_PARTICIPATION'
# One member's known video format was found to differ from (mismatch) / to have returned
# to (resolved) THIS group's effective format reference. Written by the reconcile engine
# (app/channel_groups.py::_log_and_alert_reconcile), which also uses this log as its own
# durable state for "was this member mismatched last pass". Always carries channel_id.
#
# Per-membership, not per-channel, and that is load bearing rather than tidy: the same
# member is an outlier in one group and conforming in another, so while these lived on
# ChannelEvent (no group_id) two groups shared one state slot and took turns overwriting
# it - logging MISMATCH then RESOLVED on every pass, forever, and never dismissing the
# alert (dev/changelog/789). Pairs with the GROUP_FORMAT_MISMATCH alert, whose source key
# was already group-scoped.
CHANNEL_GROUP_FORMAT_MISMATCH   = 'CHANNEL_GROUP_FORMAT_MISMATCH'
CHANNEL_GROUP_FORMAT_RESOLVED   = 'CHANNEL_GROUP_FORMAT_RESOLVED'
# The group's format strategy moved the format lock: the old format, the new one, the
# strategy that chose it, and the numbers behind it. Group-wide, so channel_id is NULL.
GROUP_FORMAT_STRATEGY_APPLIED   = 'GROUP_FORMAT_STRATEGY_APPLIED'
# The standing strategy ran and no format won - no bucket has enough healthy members to
# build on, which is every group's state until its members have been tested. A distinct
# type from APPLIED rather than an outcome flag on it: nothing was applied, and one type
# meaning two things is what the states-are-enumerated rule refuses. Written once, on the
# way into the state, never on every run (dev/changelog/753).
GROUP_FORMAT_STRATEGY_BLOCKED   = 'GROUP_FORMAT_STRATEGY_BLOCKED'
# What a health check is going to test changed for a reason that was not a membership
# edit - today only the one-time retarget of the pinned TV Guide check (dev/changelog/752).
# Carries the old and new probe counts. Group-wide, so channel_id is NULL.
GROUP_CHECK_TARGETS_CHANGED     = 'GROUP_CHECK_TARGETS_CHANGED'
# A warning banner was hidden or re-armed for this group by hand. Carries the banner kind
# and the direction. Group-wide, so channel_id is NULL. Hiding a warning is a judgment
# call a human made about their own setup, so it leaves a trace like every other one
# (DESIGN-channel-groups-model.md 16.2, dev/changelog/756).
GROUP_WARNING_MUTED             = 'GROUP_WARNING_MUTED'
# The group joined the TV Guide: by hand, or as the last step of the promotion
# walkthrough (DESIGN-channel-groups-model.md 14.1). Group-wide, so channel_id is NULL.
GROUP_GUIDE_ADDED               = 'GROUP_GUIDE_ADDED'
# The group left the TV Guide, with `detail` naming why - by hand, or because its last
# recording-enabled member was switched off or removed and the user confirmed it
# (DESIGN-channel-groups-model.md 15, breach paths 2 and 3), in which case it also carries
# how many scheduled recordings were cancelled with it. One type for one visible state
# change with the cause in the detail, the same shape GROUP_MEMBER_PARTICIPATION uses for
# a switch moving in either direction; the DIRECTION is what earns its own type above,
# because a row appearing and a row vanishing are two states, not one (dev/changelog/764).
# Group-wide, so channel_id is NULL - the row is about the group's guide status, not about
# whichever membership happened to be last, and that membership already logged its own move.
GROUP_GUIDE_REMOVED             = 'GROUP_GUIDE_REMOVED'
# The group is in the TV Guide with nothing switched on for recording, reached down a
# path with no human present to confirm it (a bulk delete of channels the provider
# dropped). The group deliberately STAYS in the guide - pulling a row overnight is the
# silent behavior 15 refuses - so this records the broken state for the Activity Timeline
# while the alert and the group page's banner carry it to the user. Group-wide.
GROUP_GUIDE_BROKEN              = 'GROUP_GUIDE_BROKEN'
# Which member's listings fill this group's guide row was pinned, moved or set back to
# automatic (ChannelGroup.guide_listings_provider_channel_id, written only by
# app/channel_groups.py::set_guide_listings_member). Carries the pinned channel_id when there
# is one; extra_data names the previous pin and why it moved (dev/changelog/1116).
GROUP_GUIDE_LISTINGS_SET        = 'GROUP_GUIDE_LISTINGS_SET'
# A member's channel was replaced by the channel that took its place
# (app/channel_successors.py::replace). Carries the NEW channel's id; extra_data names both
# channels and says whether the two were merged (the new channel was already a member, so the
# old membership went and its switches were carried by set_participation). Position and both
# switches are the member row's and do not move on a swap, so nothing else is written for them.
GROUP_MEMBER_REPLACED           = 'GROUP_MEMBER_REPLACED'
# Two or more of a group's members became one because they are one provider channel: the
# rows of one stream a group held before a member was the stream itself, or two channels a
# provider join made one (app/channel_groups.py::merge_members, dev/changelog/2032).
# extra_data names the rows that met, the switches each held and what the member holds now.
GROUP_MEMBERS_MERGED            = 'GROUP_MEMBERS_MERGED'
# A person turned one account off, or back on, for one channel of the group
# (ChannelGroupMemberAccountOff, written only by app/channel_groups.py::set_account_off).
# extra_data names the account and the new state.
GROUP_MEMBER_ACCOUNT_SWITCH     = 'GROUP_MEMBER_ACCOUNT_SWITCH'
# The group's default recording profile was set, changed or cleared
# (ChannelGroup.default_profile_id, written only by
# app/channel_groups.py::set_default_profile). extra_data names the new and previous
# profile ids and why it moved - by hand, or because the profile was deleted.
GROUP_DEFAULT_PROFILE_SET       = 'GROUP_DEFAULT_PROFILE_SET'
# This example group stopped being one and stayed: ChannelGroup.is_example was cleared,
# either by Delete the examples because a channel of the user's own had been added to it
# (dev/changelog/1281) or by Keep the examples (dev/changelog/1288). The detail says
# which. Written only by app/examples.py. Group-wide, so channel_id is NULL.
GROUP_EXAMPLE_KEPT              = 'GROUP_EXAMPLE_KEPT'
# A person took this channel (ChannelEvent) or this group (ChannelGroupEvent, channel_id NULL)
# off the IPTV output, or put it back: the `on_output` switch. Written only by
# app/output_feed.py::set_on_output, with the column, and the detail says which way and how
# many plays it cut (dev/changelog/1525). The same word on both tables on purpose: it is
# one switch on two kinds of guide row.
OUTPUT_FEED_SWITCHED            = 'OUTPUT_FEED_SWITCHED'
# An IPTV player watching this group through the output feed was moved to another member because
# the one it was on died (app/output_feed.py, dev/docs/DESIGN-output-feed.md section 4.5).
# A fact about the group, not a recording: no Recording row exists for a viewer. The
# detail names the member that failed and the one that took over; channel_id is the new
# member.
GROUP_VIEWER_FAILOVER           = 'GROUP_VIEWER_FAILOVER'
# A person set, moved or cleared this group's delete date (ChannelGroup.delete_at). Written
# only by app/channel_groups.py::set_delete_at, with the column; the detail names the new date
# or says it was cleared, and what the date was before (dev/changelog/1839).
GROUP_DELETE_AT_SET             = 'GROUP_DELETE_AT_SET'
# This group's delete date came while a recording was scheduled from it, so the delete sweep
# kept it for a person to decide. Written once per delete date by
# app/channel_groups.py::delete_due_groups; while one stands for the group's current
# delete_at the group stays kept, whatever its recordings do after (dev/changelog/1839).
# extra_data names the recording that kept it.
GROUP_DELETE_KEPT               = 'GROUP_DELETE_KEPT'
# Channels carrying a sports game were put in this group from the game: the group made from
# them, or added to it. The detail names the game, its league and how many channels; the sports
# event's id is in extra_data (dev/changelog/1839). Nothing
# writes it since a game's channels go in a channel collection (dev/changelog/2266); rows that have
# it keep their line.
GROUP_GAME_CHANNELS             = 'GROUP_GAME_CHANNELS'
# A person moved the channels with Recording off to a new channel collection
# (app/group_moves.py::split_group, dev/changelog/2266). extra_data names the collection and how
# many channels went.
GROUP_MEMBERS_MOVED             = 'GROUP_MEMBERS_MOVED'

# ── What a person calls each event type ───────────────────────────────────────
#
# The one display name for every recording, channel and group event type. A label, never a
# rename: the type itself is what Logs, support bundles and every query key on, so the event
# log shows it beside the label (dev/changelog/1293). Every self-named constant above has an
# entry - tests/test_event_labels.py fails a new type that arrives without one - and
# event_label() still has a fallback for a stored type no constant names any more.
EVENT_LABELS = {
    # Recording events
    SEGMENT_STARTED: 'Segment started',
    SEGMENT_ENDED: 'Segment ended',
    STALL_DETECTED: 'Stream stalled',
    RESTART_ATTEMPTED: 'Restarting the capture',
    RESTART_SUCCEEDED: 'Capture restarted',
    RESTART_FAILED: 'Restart got no data',
    CAPTURE_COMPLETE: 'Capture finished',
    CONCATENATION_STARTED: 'Putting the segments into one file',
    CONCATENATION_DONE: 'Segments put into one file',
    CONCATENATION_FAILED: 'Could not put the segments into one file',
    RECORDING_FAILED: 'Recording failed',
    RECORDING_FAILED_DEAD_STREAM: 'Failed: the stream sent nothing',
    RECORDING_RETRY_SCHEDULED: 'Will try the stream again',
    CAPTURE_GAVE_UP: 'Stopped trying the stream, keeping what was captured',
    RECORDING_RESUMED: 'Picked back up',
    RECORDING_RESUME_REFUSED: 'Not picked back up: a capture is already running',
    CAPTURE_LOST_TO_OUTAGE: 'Capture lost while ChannelBin was down',
    RECORDING_START_DEFERRED: 'Start delayed',
    RECORDING_JOB_ERROR: 'Hit an error starting or stopping',
    RECORDING_ABORTED: 'Cancelled',
    RECORDING_PAUSED: 'Paused',
    RECORDING_MANUALLY_STOPPED: 'Stopped by hand',
    RECORDING_CREATED: 'Scheduled by hand',
    RECORDING_CREATED_AFTER_EVENT_START: 'Created after the program started',
    RECORDING_STARTED_LATE: 'Started late',
    RECORDING_STOPPED_EARLY: 'Stopped before its stop time',
    RECORDING_EDITED: 'Times edited',
    RECORDING_STOP_TIME_ADJUSTED: 'Stop time changed',
    RECORDING_HANDOFF: 'Handed the channel to the next recording',
    GROUP_MEMBER_SELECTED: 'Channel chosen from the merged channel',
    GROUP_FAILOVER: 'Switched to another channel or account',
    RECORDING_FORMAT_OVERRIDE: 'Recorded outside the merged channel\'s format',
    RECORDING_FORMAT_CHANGED: 'Picture format changed',
    RECORDING_URL_RERESOLVED: 'Stream address updated',
    RECORDING_HOST_ROLLED: 'Moved to the account\'s next server',
    RECORDING_LOGIN_REFUSED: 'Login refused',
    PROVIDER_STALLS_CORRELATED: 'Other accounts on the provider stalled too',
    RECORDING_REPLACED_OTHER: 'Replaced another recording',
    RECORDING_RULE_SCHEDULED: 'Scheduled by an auto-record rule',
    RECORDING_START_NOT_ARMED: 'Start could not be armed',
    RECORDING_START_REARMED: 'Armed to start again',
    RECORDING_RULE_RETRACKED: 'Moved with its program',
    RECORDING_RULE_PROGRAM_MOVED: 'Program moved, recording stayed',
    RECORDING_RULE_RELEASED: 'No longer follows its rule',
    RECORDING_REPOINTED: 'Moved to another copy of the channel',
    RECORDING_MOVED_FOR_CONNECTION: 'Moved to a channel with a free connection',
    RECORDING_MOVED_TO_COPY: 'Moved to another account\'s copy of the stream',
    RECORDING_MOVED_AFTER_CHECK: 'Moved to a channel that passed its check',
    RECORDING_METADATA_REFRESHED: 'Description updated from the guide',
    RECORDING_METADATA_REFRESH_SKIPPED: 'Description kept as you set it',
    RECORDING_METADATA_EDITED: 'Description edited',
    METADATA_SIDECAR_WRITTEN: 'Media server files written',
    METADATA_SIDECAR_FAILED: 'Could not write the media server files',
    RECORDING_SPORTS_LINKED: 'Matched to a TheSportsDB event',
    RECORDING_SPORTS_REMOVED: 'TheSportsDB match removed',
    RECORDING_RULE_GAME_CHANGED: 'Event channel changed, recording stayed',
    RECORDING_SPORTS_RETIMED: "Moved to the game's time",
    RECORDING_SPORTS_TIME_KEPT: 'Game moved, recording stayed',
    RECORDING_SPORTS_SECOND: 'Second recording of the game',
    SEEK_DAMAGE_DETECTED: 'Gaps found in the file',
    MIXED_FRAME_RATE_DETECTED: 'Frame rate changed',
    FORMAT_NORMALIZE_NEEDED: 'Format needs evening out',
    SEGMENT_DISCARDED: 'Segment thrown away',
    FAST_DELIVERY_DETECTED: 'Stream came faster than live',
    CAPTURE_PACING_ENABLED: 'Reading the stream at live speed',
    CAPTURE_VIDEO_STOPPED: 'Video stopped',
    CAPTURE_VIDEO_RESUMED: 'Video back',
    DIAGNOSTICS: 'Technical detail',
    POSTCAPTURE_ANALYSIS_STARTED: 'Checking the file',
    POSTCAPTURE_ANALYSIS_SKIPPED: 'File check already done',
    CONVERSION_STARTED: 'Converting',
    CONVERSION_RESTARTED: 'Conversion restarted',
    CONVERSION_YIELDED: 'Conversion waiting for a recording',
    CONVERSION_RESUMED: 'Conversion resumed',
    CONVERSION_DONE: 'Converted',
    CONVERSION_FAILED: 'Conversion failed',
    CONVERSION_CANCELLED: 'Conversion cancelled',
    CONVERTED_FILE_GAPS: 'Converted file has gaps',
    SOURCE_DELETED: 'Original .ts deleted',
    SOURCE_KEPT: 'Original .ts kept',
    FILE_MOVED: 'File moved',
    FILE_MOVE_FAILED: 'Could not move the file',
    SCRIPT_EXECUTED: 'Script ran',
    PRE_CHECK_PASSED: 'Pre-recording check passed',
    PRE_CHECK_FAILED: 'Pre-recording check failed',
    PRE_CHECK_SKIPPED: 'Pre-recording check skipped',
    # Channel events
    CHANNEL_ADDED_TO_GUIDE: 'Added to the TV Guide',
    CHANNEL_REMOVED_FROM_GUIDE: 'Removed from the TV Guide',
    CHANNEL_HEALTH_OVERRIDE_CHANGED: 'Health offset changed',
    CHANNEL_GROUPED: 'Added to a merged channel',
    CHANNEL_UNGROUPED: 'Removed from a merged channel',
    CHANNEL_FAILOVER_HEALTH_OBSERVATION: 'A recording left it after it died',
    CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION: 'A recording left it for stalling',
    CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION: 'Sent the provider\'s offline clip',
    CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION: 'Sent the stream faster than live',
    CHANNEL_PLAY_HEALTH_OBSERVATION: 'An IPTV player left it after its stream went bad',
    CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION: 'An IPTV player watched it',
    CHANNEL_URL_CHANGED: 'Stream address changed',
    CHANNEL_HIDE_OVERRIDE_CHANGED: 'Hidden or shown by hand',
    CHANNEL_HEALTH_ROLLBACK: 'Health score rolled back',
    CHANNEL_HEALTH_RECOMPUTED: 'Health score recalculated',
    CHANNEL_TEST_DELETED: 'Health test deleted',
    CHANNEL_ANSWERS_MERGED: 'Settings from two accounts\' rows became one',
    CHANNEL_EPG_SOURCE_CHANGED: 'Guide source changed',
    CHANNEL_EPG_KEY_CHANGED: 'Guide id changed',
    CHANNEL_EPG_SOURCE_OVERRIDE_CHANGED: 'Guide source chosen by hand',
    CHANNEL_EPG_OFFSET_CHANGED: 'Guide times moved by hand',
    CHANNEL_EPG_FILL_CHANGED: 'Guide continued from another source',
    CHANNEL_REPLACED: 'One channel took another\'s place',
    CHANNEL_HEALTH_HISTORY_CARRIED: 'Health history carried over',
    CHANNEL_COPY_FORMAT_DIFFERS: 'Another account\'s copy recorded in a different format',
    CHANNEL_AVOID_CHANGED: 'Kept off games, or put back',
    # Group events
    GROUP_MEMBER_PARTICIPATION: 'Participation changed',
    CHANNEL_GROUP_FORMAT_MISMATCH: 'Format mismatch',
    CHANNEL_GROUP_FORMAT_RESOLVED: 'Format resolved',
    GROUP_FORMAT_STRATEGY_APPLIED: 'Format strategy applied',
    GROUP_FORMAT_STRATEGY_BLOCKED: 'Format strategy found nothing',
    GROUP_CHECK_TARGETS_CHANGED: 'Check targets changed',
    GROUP_WARNING_MUTED: 'Warning banner changed',
    GROUP_GUIDE_ADDED: 'Added to the TV Guide',
    GROUP_GUIDE_REMOVED: 'Removed from the TV Guide',
    GROUP_GUIDE_BROKEN: 'In the guide with nothing to record',
    GROUP_GUIDE_LISTINGS_SET: 'Guide listings changed',
    GROUP_MEMBER_REPLACED: 'Channel replaced',
    GROUP_MEMBERS_MERGED: 'Copies became one channel',
    GROUP_MEMBER_ACCOUNT_SWITCH: 'Account switched for a channel',
    GROUP_DEFAULT_PROFILE_SET: 'Default profile changed',
    GROUP_EXAMPLE_KEPT: 'No longer an example',
    OUTPUT_FEED_SWITCHED: 'IPTV output switch changed',
    GROUP_VIEWER_FAILOVER: 'An IPTV player was moved to another channel',
    GROUP_DELETE_AT_SET: 'Delete date changed',
    GROUP_DELETE_KEPT: 'Kept past its delete date',
    GROUP_GAME_CHANNELS: 'Channels from a game',
    GROUP_MEMBERS_MOVED: 'Channels moved to a collection',
}


def event_label(event_type):
    """What a person calls an event type. A type with no entry - a stored row whose constant
    was retired - reads as its own words in sentence case rather than as nothing."""
    if not event_type:
        return ''
    return EVENT_LABELS.get(event_type) or event_type.replace('_', ' ').capitalize()


# ── Models ────────────────────────────────────────────────────────────────────
#
# A column that some migration adds with a SQL DEFAULT must also declare an equal
# server_default here, or the two vintages of this schema disagree: create_all() emits no
# DEFAULT for a Python-side default=, so the column carries one on every upgraded database
# and none on every fresh one. The ORM hides that (it always supplies a value), but a raw
# INSERT that omits the column then succeeds on one vintage and dies on NOT NULL on the
# other - which aborts startup when the writer is a migration step (dev/changelog/687, and
# dev/changelog/690 for the sweep that closed the remaining 22). server_default takes
# db.text() rather than a bare string so the rendered DDL is `DEFAULT 0`, matching what the
# migration wrote, instead of `DEFAULT '0'`. Enforced by
# tests/test_static_invariants.py::MigrationServerDefaultParityTests.

class RecordingProfile(db.Model):
    """Named preset of recording settings, selectable per-recording or as a
    channel's default. Each overridable field is nullable: None = fall back to
    the corresponding global config.yaml value (same convention as
    Account.max_connections / Account.url_normalization)."""
    __tablename__ = 'recording_profiles'

    id                        = db.Column(db.Integer, primary_key=True)
    name                      = db.Column(db.String(255), nullable=False)
    # None = use global recording.filename_template
    filename_template         = db.Column(db.String(512))
    # The profile's own tag-cleanup lists, JSON arrays of tag names. They travel WITH the
    # template rather than inheriting on their own: a profile that sets a template is
    # named by its template and these lists (NULL reads as empty), and one that does not
    # inherits the global template and the global lists together, exactly as the Settings
    # designer saves all three as one unit (accounts.filename_naming_for,
    # dev/changelog/1161).
    filename_tags_remove      = db.Column(db.Text)
    filename_tags_replace     = db.Column(db.Text)
    pre_padding_minutes       = db.Column(db.Integer, nullable=False, default=0,
                                          server_default=db.text('0'))
    post_padding_minutes      = db.Column(db.Integer, nullable=False, default=0,
                                          server_default=db.text('0'))
    # None = use global watchdog.stall_timeout_seconds / restart_delay_seconds / max_consecutive_failures
    stall_timeout_seconds     = db.Column(db.Integer)
    restart_delay_seconds     = db.Column(db.Integer)
    max_consecutive_failures  = db.Column(db.Integer)
    # None = use global watchdog.stall_move_count / stall_move_window_minutes. The
    # stall-rate demotion trigger (dev/changelog/889); 0 on the count disables it for
    # this profile even when a global trigger is set.
    stall_move_count          = db.Column(db.Integer)
    stall_move_window_minutes = db.Column(db.Integer)
    # None = use global recording.retention_days; 0 = never auto-delete (overrides a
    # nonzero global back to "keep forever" for this profile's recordings)
    retention_days            = db.Column(db.Integer)
    # None = use global channel_testing.pre_check.enabled; tri-state override
    pre_check_enabled         = db.Column(db.Boolean)
    # None = use global recording.metadata_sidecar.enabled; tri-state override. Whether a
    # finished recording gets the .nfo and poster that describe it to a media server
    # (app/metadata_sidecar.py, dev/changelog/1057).
    metadata_sidecar_enabled  = db.Column(db.Boolean)
    # None = use global recording.move_when_account_full; tri-state override. Whether a
    # single-channel recording made with this profile may move to another channel with the
    # same program when its account has no connection free (app/seat_moves.py,
    # dev/changelog/1611).
    move_when_account_full    = db.Column(db.Boolean)
    # A poster image pinned to this profile, used as the sidecar's artwork for every
    # recording made under it instead of a frame captured from the recording. The file's
    # name inside images_dir's posters subfolder - chosen by the server as
    # `profile-<id>-<token>.<ext>`, never the uploaded name - plus its pixel size, stored
    # because the profiles page shows the size and reading it off the file per row would
    # be per-row disk I/O. None = no pinned poster (app/profile_posters.py,
    # dev/changelog/1059).
    poster_file               = db.Column(db.String(255))
    poster_width              = db.Column(db.Integer)
    poster_height             = db.Column(db.Integer)
    # A landscape background pinned the same way, in the same folder under the same name
    # shape, for the `-fanart` a media server shows in its widescreen spots. None = none
    # pinned (dev/changelog/1508).
    background_file           = db.Column(db.String(255))
    background_width          = db.Column(db.Integer)
    background_height         = db.Column(db.Integer)
    # True = TheSportsDB's images for a recording's event go ahead of the pinned ones: its
    # portrait poster ahead of the pinned poster, its landscape thumb ahead of the pinned
    # background. The thumb never stands in for a pinned POSTER (app/metadata_sidecar.py,
    # dev/changelog/1505, 1508). No global to inherit: pinned images exist only on a profile.
    prefer_sports_art         = db.Column(db.Boolean, nullable=False, default=False,
                                          server_default=db.text('0'))
    created_at                = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at                = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SkipChecked(TypeDecorator):
    """app/check_skip.py's answer in one text column: None, a whole number of hours, or 'ever'."""
    impl = db.String(16)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else str(value)

    def process_result_value(self, value, dialect):
        return int(value) if value is not None and value.isdecimal() else value


class HealthCheckProfile(db.Model):
    """Named preset of channel-test execution settings, selectable when creating
    an on-demand test job. Each field is nullable: None = fall back to the
    corresponding channel_testing.* config.yaml value (same convention as
    RecordingProfile)."""
    __tablename__ = 'health_check_profiles'

    id                             = db.Column(db.Integer, primary_key=True)
    name                           = db.Column(db.String(255), nullable=False)
    test_duration_seconds          = db.Column(db.Integer)
    wait_between_channels_seconds  = db.Column(db.Integer)
    screenshots_enabled            = db.Column(db.Boolean)   # tri-state: None/True/False
    connect_retries                = db.Column(db.Integer)
    connect_timeout_seconds        = db.Column(db.Integer)
    connect_retry_delay_seconds    = db.Column(db.Integer)
    # Which already checked channels a check over a list leaves out (app/check_skip.py): None
    # skips nothing, and nothing in channel_testing.* stands behind it.
    skip_checked                   = db.Column(SkipChecked)
    created_at                     = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at                     = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# Recording.status vocabulary. Named so status comparisons never re-type the string literal -
# see CLAUDE.md's "one flag, one meaning; states are enumerated" defect-class rule.
REC_STATUS_SCHEDULED     = 'SCHEDULED'
REC_STATUS_IN_PROGRESS   = 'IN_PROGRESS'
REC_STATUS_PAUSED        = 'PAUSED'
REC_STATUS_RETRYING      = 'RETRYING'
REC_STATUS_CONCATENATING = 'CONCATENATING'
# The post-capture analysis phase: the concat has committed its output and the app is
# reading that finished file back (health probe, timeline damage scan, picture-and-sound gap
# read, near-empty segment detection). Whole-file reads that scale with size - ~124s each on a 17.9 GB capture - so
# this is not a moment, it is a window that reaches hours. It exists because CONCATENATING
# used to stand for it, and a row saying "concatenating" while the concat has been finished
# the whole time is the founding-thesis defect: an activity log that read "concat complete",
# then "resuming concatenation", then "concat failed" for a recording sitting whole on disk
# (dev/changelog/867).
REC_STATUS_ANALYZING     = 'ANALYZING'
REC_STATUS_CONVERTING    = 'CONVERTING'
REC_STATUS_COMPLETED     = 'COMPLETED'
REC_STATUS_FAILED        = 'FAILED'
REC_STATUS_ABORTED       = 'ABORTED'

# Recording.failure_reason vocabulary - why a row is FAILED. Every writer of
# REC_STATUS_FAILED sets exactly one of these in the same commit, and nothing else writes the
# column; a Retry that takes the row out of FAILED clears it. The detail page's FAILED strip
# has one branch per value (tests/test_failure_reason_disclosure.py checks that), so a new
# value cannot land in the strip's fallback sentence unnoticed. NULL on a FAILED row means
# the row predates the vocabulary (dev/changelog/990).
#
# The capture ran and gave up.
FAILURE_MAX_CONSECUTIVE_FAILURES = 'MAX_CONSECUTIVE_FAILURES'
FAILURE_DEAD_STREAM_DETECTED     = 'DEAD_STREAM_DETECTED'
FAILURE_FAST_DELIVERY_DETECTED   = 'FAST_DELIVERY_DETECTED'
# The failure budget ran out on an attempt where ffmpeg itself could not be started (Popen
# raised), so the last thing that happened was local, not a stream fault.
FAILURE_LAUNCH_FAILED            = 'LAUNCH_FAILED'
# Never started.
FAILURE_CONVERSION_COLLISION     = 'CONVERSION_COLLISION'
FAILURE_CONNECTION_SLOT_TIMEOUT  = 'CONNECTION_SLOT_TIMEOUT'
FAILURE_DVR_DIR_UNUSABLE         = 'DVR_DIR_UNUSABLE'
FAILURE_MISSED_AT_STARTUP        = 'MISSED_AT_STARTUP'
# Every try to start it raised an error inside ChannelBin, and its window ended before one
# worked. The RECORDING_JOB_ERROR events name the error (dev/changelog/1590).
FAILURE_START_ERROR              = 'START_ERROR'
# Every account it could record from was blocked by the user (app/account_blocks.py) for the
# rest of its window. A state the user chose, so it raises no alert (dev/changelog/1151).
FAILURE_ACCOUNT_BLOCKED          = 'ACCOUNT_BLOCKED'
# Every host or every login on its account was turned off by the user for the rest of its
# window (app/account_links.py). A state the user chose, so it raises no alert, like a block
# (dev/changelog/1670).
FAILURE_SWITCHED_OFF             = 'SWITCHED_OFF'
# None of the person's IPTV subscriptions listed its channel for the whole of its window, so
# there was nothing to open: a stream no account's sync lists is never tried
# (DESIGN-provider-lineups.md 4.2, dev/changelog/2047). It raises no alert of its own.
FAILURE_NOT_CARRIED              = 'NOT_CARRIED'
# The join. ALL_SEGMENTS_PLACEHOLDER leaves its files on disk, and a Retry join would refuse
# them again for the same reason, so it offers no recovery.
FAILURE_ALL_SEGMENTS_PLACEHOLDER = 'ALL_SEGMENTS_PLACEHOLDER'
FAILURE_SEGMENT_FILES_MISSING    = 'SEGMENT_FILES_MISSING'
FAILURE_NO_VALID_SEGMENTS        = 'NO_VALID_SEGMENTS'
FAILURE_PAUSED_NOTHING_CAPTURED  = 'PAUSED_NOTHING_CAPTURED'
FAILURE_INSUFFICIENT_DISK_SPACE  = 'INSUFFICIENT_DISK_SPACE'
FAILURE_CONCAT_ERROR             = 'CONCAT_ERROR'
# After the join.
FAILURE_SOURCE_MISSING           = 'SOURCE_MISSING'
FAILURE_CONVERSION_FAILED        = 'CONVERSION_FAILED'

# How far apart a recording's video and audio may end before it is called out of step. Twelve
# recordings on prod's disk: eleven at 0.03 to 0.24 s, and recording 32 at 112 s, sound ahead of
# picture from 8 minutes in (dev/changelog/1422, 1424).
TRACK_END_GAP_OUT_OF_STEP_SECONDS = 2.0

# RecordingSegment.exit_reason for a capture restarted because its video stopped while the
# sound kept arriving. Named because app/track_ends.py reads it back: that segment's sound
# runs on past its picture by construction.
SEGMENT_EXIT_VIDEO_STOPPED = 'VIDEO_STOPPED'
# RecordingSegment.exit_reason for a capture killed because the feed slowed to a trickle:
# proc_utils.SlowDeliveryCheck's verdict, the one an IPTV output play reaches as
# output_feed.REASON_TOO_SLOW. Counted as a stall - too little of the program was arriving
# to record - but named apart, since the file never stopped growing (dev/changelog/1799).
SEGMENT_EXIT_SLOW_DELIVERY = 'SLOW_DELIVERY_KILLED'
# RecordingSegment.exit_reason for a capture killed because its feed kept sending the same
# video again on every reconnect: the same check's other verdict, taken net of the replays
# (output_feed.REASON_REPLAYING on a play). Counted as a stall too - almost nothing new was
# arriving to record - though the file grew at full rate (dev/changelog/1825).
SEGMENT_EXIT_REPLAY_LOOP = 'REPLAY_LOOP_KILLED'

# Recording.gave_up_reason vocabulary: the three give-ups above, on a capture that held data
# when it happened. A different column from failure_reason because the row is not FAILED: its
# capture ended before the stop time and what it holds is joined (dev/changelog/1404).
GAVE_UP_REASONS = (FAILURE_MAX_CONSECUTIVE_FAILURES, FAILURE_DEAD_STREAM_DETECTED,
                   FAILURE_FAST_DELIVERY_DETECTED)

FAILURE_REASONS = (
    FAILURE_MAX_CONSECUTIVE_FAILURES, FAILURE_DEAD_STREAM_DETECTED,
    FAILURE_FAST_DELIVERY_DETECTED, FAILURE_LAUNCH_FAILED,
    FAILURE_CONVERSION_COLLISION, FAILURE_CONNECTION_SLOT_TIMEOUT, FAILURE_DVR_DIR_UNUSABLE,
    FAILURE_MISSED_AT_STARTUP, FAILURE_START_ERROR, FAILURE_ACCOUNT_BLOCKED, FAILURE_SWITCHED_OFF,
    FAILURE_NOT_CARRIED, FAILURE_ALL_SEGMENTS_PLACEHOLDER, FAILURE_SEGMENT_FILES_MISSING, FAILURE_NO_VALID_SEGMENTS,
    FAILURE_PAUSED_NOTHING_CAPTURED, FAILURE_INSUFFICIENT_DISK_SPACE, FAILURE_CONCAT_ERROR,
    FAILURE_SOURCE_MISSING, FAILURE_CONVERSION_FAILED,
)

# Recording.cancel_reason vocabulary - why a row is ABORTED. Same contract as
# failure_reason above: every writer of REC_STATUS_ABORTED sets exactly one of these in the
# same commit, a Retry that takes the row out of ABORTED clears it, and the detail page's
# CANCELLED strip has one branch per value (tests/test_cancel_reason_disclosure.py checks
# that). NULL on an ABORTED row means the row predates the vocabulary, and the strip's
# NULL branch says only what it can still stat off the disk.
#
# The distinction the column exists to make is what a cancel left behind, which is not the
# same at every phase: the strip claimed a discard on all five, while two of them keep the
# joined .ts on purpose and offer Retry conversion over it (dev/changelog/1054).
#
# Never started, nothing captured.
CANCEL_BEFORE_START     = 'BEFORE_START'
CANCEL_GROUP_CHANGE     = 'GROUP_CHANGE'
# The capture was running; its segments are deleted with it.
CANCEL_DURING_CAPTURE   = 'DURING_CAPTURE'
# After the join. Both keep the joined .ts so Retry conversion can finish the job.
CANCEL_DURING_ANALYSIS  = 'DURING_ANALYSIS'
CANCEL_DURING_CONVERSION = 'DURING_CONVERSION'

CANCEL_REASONS = (
    CANCEL_BEFORE_START, CANCEL_GROUP_CHANGE, CANCEL_DURING_CAPTURE,
    CANCEL_DURING_ANALYSIS, CANCEL_DURING_CONVERSION,
)

# RuleMatch.action_taken vocabulary - what an auto-record rule decided about one showing
# (DESIGN-autoschedule.md §2). Every branch over the column names all seven.
RULE_MATCH_SCHEDULED        = 'scheduled'
RULE_MATCH_SKIPPED_EXISTING = 'skipped_existing'
RULE_MATCH_SKIPPED_REPEAT   = 'skipped_repeat'
RULE_MATCH_SKIPPED_CAP      = 'skipped_cap'
RULE_MATCH_SKIPPED_LIMIT    = 'skipped_limit'
RULE_MATCH_USER_MODIFIED    = 'user_modified'
# A listing TheSportsDB's matches call a replay of a game whose first airing is already
# recorded or scheduled, on a rule with Skip game replays on (dev/changelog/1490).
RULE_MATCH_SKIPPED_REPLAY   = 'skipped_replay'

RULE_MATCH_ACTIONS = (
    RULE_MATCH_SCHEDULED, RULE_MATCH_SKIPPED_EXISTING, RULE_MATCH_SKIPPED_REPEAT,
    RULE_MATCH_SKIPPED_CAP, RULE_MATCH_SKIPPED_LIMIT, RULE_MATCH_USER_MODIFIED,
    RULE_MATCH_SKIPPED_REPLAY,
)
# The skip verdicts, every one of which is judged again at the next evaluation: the
# condition behind each can stop being true (a cancelled winner, a failed original, a freed
# cap or limit slot). `scheduled` and `user_modified` are not re-judged - see the table in
# DESIGN-autoschedule.md §2 for the one `scheduled` exception.
RULE_MATCH_SKIPS = (
    RULE_MATCH_SKIPPED_EXISTING, RULE_MATCH_SKIPPED_REPEAT,
    RULE_MATCH_SKIPPED_CAP, RULE_MATCH_SKIPPED_LIMIT, RULE_MATCH_SKIPPED_REPLAY,
)

# ChannelTest.status vocabulary. Shares string values with REC_STATUS_* above and with
# OD_JOB_STATUS_* below - kept as distinct names because all three are different
# enumerations that happen to spell some members the same way.
TEST_STATUS_COMPLETED = 'COMPLETED'
TEST_STATUS_FAILED    = 'FAILED'
TEST_STATUS_CANCELLED = 'CANCELLED'

# OnDemandTestJob.status vocabulary - a health check's own run/schedule state, not the
# per-channel result state TEST_STATUS_* above carries.
#
# The column answers two questions at once: whether a run is happening right now (RUNNING)
# and, when one is not, what the check's schedule left behind. That overload is why the
# terminal states below are read together as often as singly.
OD_JOB_STATUS_QUEUED    = 'QUEUED'      # exists, no schedule; runs only when started by hand
OD_JOB_STATUS_SCHEDULED = 'SCHEDULED'   # a trigger is armed (recurring cron, or a one-off)
OD_JOB_STATUS_RUNNING   = 'RUNNING'
OD_JOB_STATUS_COMPLETED = 'COMPLETED'
OD_JOB_STATUS_CANCELLED = 'CANCELLED'

# Every value the column may hold. A reader that branches per status checks its chain
# against this, so a state nobody enumerated is a visible unknown rather than whatever the
# trailing branch happened to render (dev/changelog/1076).
OD_JOB_STATUSES = (
    OD_JOB_STATUS_QUEUED, OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_RUNNING,
    OD_JOB_STATUS_COMPLETED, OD_JOB_STATUS_CANCELLED,
)

# Every status except RUNNING - i.e. no test loop is in flight, so the check is free to be
# started or rescheduled. Written as the complement it is rather than as two hand-kept lists:
# a run route and a schedule route that each enumerated their own subset is what let a
# recurring SCHEDULED check belong to neither (dev/changelog/1076).
OD_JOB_IDLE_STATUSES = tuple(s for s in OD_JOB_STATUSES if s != OD_JOB_STATUS_RUNNING)

# Account.status vocabulary - the account's SYNC state, which the scheduler and the sync
# routes key off (a SYNCING account refuses a second sync, a restart resets one left SYNCING).
# Not the provider's own word for the account; that is Account.provider_status.
ACCOUNT_STATUS_UNSYNCED = 'UNSYNCED'   # added, never fetched: no channels yet
ACCOUNT_STATUS_SYNCING  = 'SYNCING'
ACCOUNT_STATUS_OK       = 'OK'         # the last sync finished
ACCOUNT_STATUS_ERROR    = 'ERROR'      # the last sync failed; the previous import still stands
ACCOUNT_STATUSES = (
    ACCOUNT_STATUS_UNSYNCED, ACCOUNT_STATUS_SYNCING, ACCOUNT_STATUS_OK, ACCOUNT_STATUS_ERROR,
)

# AccountSyncLog.status vocabulary - how one sync run ended. PARTIAL is a run that finished
# with its EPG degraded (DESIGN-sync-resilience.md 2); SKIPPED is a run that never started
# because another sync held the account. Shares spellings with the families above and is
# its own enumeration for the reason TEST_STATUS_* gives.
SYNC_LOG_IN_PROGRESS = 'IN_PROGRESS'
SYNC_LOG_SUCCESS     = 'SUCCESS'
SYNC_LOG_PARTIAL     = 'PARTIAL'
SYNC_LOG_ERROR       = 'ERROR'
SYNC_LOG_CANCELLED   = 'CANCELLED'
SYNC_LOG_SKIPPED     = 'SKIPPED'
SYNC_LOG_STATUSES = (
    SYNC_LOG_IN_PROGRESS, SYNC_LOG_SUCCESS, SYNC_LOG_PARTIAL, SYNC_LOG_ERROR,
    SYNC_LOG_CANCELLED, SYNC_LOG_SKIPPED,
)
# The runs that imported something: what "last good sync" and the per-day ledger count.
SYNC_LOG_IMPORTED = (SYNC_LOG_SUCCESS, SYNC_LOG_PARTIAL)

# AccountStreamCheck.status vocabulary - where one stream check of an account is
# (app/stream_check.py, dev/changelog/1665). PENDING_SYNC is a check owed after the account's
# first sync; WAITING has a retry queued at retry_at for the reason in wait_reason.
STREAM_CHECK_PENDING_SYNC = 'PENDING_SYNC'
STREAM_CHECK_WAITING      = 'WAITING'
STREAM_CHECK_RUNNING      = 'RUNNING'
STREAM_CHECK_DONE         = 'DONE'
STREAM_CHECK_STATUSES = (
    STREAM_CHECK_PENDING_SYNC, STREAM_CHECK_WAITING, STREAM_CHECK_RUNNING, STREAM_CHECK_DONE,
)
# The ones still to finish: at most one per account (stream_check.request_check).
STREAM_CHECK_OPEN = (STREAM_CHECK_PENDING_SYNC, STREAM_CHECK_WAITING, STREAM_CHECK_RUNNING)

# The scope of a health observation: whose fact it is (dev/docs/DESIGN-provider-streams.md
# section 4, dev/changelog/1883). STREAM would be the same on every account that carries the
# stream, so every copy's score reads it; ACCOUNT is about one account, its login or its host;
# UNCONFIRMED is a failure that could be either. The last two move only the row they happened
# on. An observation stored with no scope predates the vocabulary and is its own row's. A
# branch that reads a scope names all three (app/stream_outcome.py::scope_of is the one
# classifier).
SCOPE_STREAM      = 'stream'
SCOPE_ACCOUNT     = 'account'
SCOPE_UNCONFIRMED = 'unconfirmed'
SCOPE_STATUSES = (SCOPE_STREAM, SCOPE_ACCOUNT, SCOPE_UNCONFIRMED)

# ChannelTest.not_counted: why a finished test was kept out of the health score from the start,
# decided when it finished and stored, and decided again only when its category starts or stops
# being an event one (app/event_categories.py). NULL is a test
# that counts as any other. OUTSIDE_GAME is a check of an event or team channel, passed or
# failed, outside the time its listed game is on (app/event_channels.py, dev/changelog/2372;
# stored as 'before_game' until migration 211). A different thing from a person's rollback, which is
# a ChannelHealthExclusion row.
TEST_NOT_COUNTED_OUTSIDE_GAME = 'outside_game'
TEST_NOT_COUNTED_REASONS = (TEST_NOT_COUNTED_OUTSIDE_GAME,)

# What one check of a listed host found (app/host_checks.py, dev/changelog/1674). A full check
# looks the name up, connects to the stream port and sends one plain request with no login in
# it; a lookup-only check (the scheduled default) does the first step only. RESOLVES is a
# lookup's success; IN_USE is a full check that was skipped because a stream was using the host
# (no verdict at all - the previous one stands, dev/changelog/1730); every other value is
# a full check's verdict except UNRESOLVED, which both can give. Only ANSWERS counts as up.
HOST_CHECK_ANSWERS      = 'ANSWERS'
HOST_CHECK_SERVER_ERROR = 'SERVER_ERROR'
HOST_CHECK_REFUSED      = 'REFUSED'
HOST_CHECK_NO_ANSWER    = 'NO_ANSWER'
HOST_CHECK_UNRESOLVED   = 'UNRESOLVED'
HOST_CHECK_RESOLVES     = 'RESOLVES'
HOST_CHECK_IN_USE       = 'IN_USE'
HOST_CHECK_STATUSES = (
    HOST_CHECK_ANSWERS, HOST_CHECK_SERVER_ERROR, HOST_CHECK_REFUSED, HOST_CHECK_NO_ANSWER,
    HOST_CHECK_UNRESOLVED, HOST_CHECK_RESOLVES, HOST_CHECK_IN_USE,
)
# HostCheck.kind. Not HOST_CHECK_-prefixed, so the status family above stays statuses only.
HOST_PROBE_LOOKUP = 'lookup'
HOST_PROBE_FULL   = 'full'


def status_vocabularies():
    """Every status family above, keyed by its prefix: {'REC_STATUS': {'FAILED': 'FAILED',
    ...}, 'ACCOUNT_STATUS': {...}, ...}. Read by create_app() into a Jinja global per
    family (`{% if st == ACCOUNT_STATUS.OK %}`) and into base.html's status-vocab meta tag
    for util.js::statusVocab(), so a template or a script compares against the one declared
    spelling and never re-types it. Derived from the module's own constants, so a new member
    is on every surface the moment it is declared."""
    families = ('REC_STATUS', 'TEST_STATUS', 'OD_JOB_STATUS', 'ACCOUNT_STATUS', 'SYNC_LOG',
                'EPG_STATUS', 'EPG_SCAN', 'JOB_RUN', 'STREAM_CHECK', 'HOST_CHECK', 'SCOPE')
    out = {family: {} for family in families}
    for name, value in globals().items():
        if not isinstance(value, str):
            continue
        for family in families:
            if name.startswith(family + '_') and name != family + '_STATUSES':
                out[family][name[len(family) + 1:]] = value
    return out

# Statuses that own a live ffmpeg child or an in-flight background thread, so restarting
# the app (or deleting the row) would strand work. SCHEDULED is deliberately absent - a
# scheduled recording is re-armed at startup by resume_in_progress_recordings(). RETRYING owns
# no live process (it's a scheduled retry_<id> job waiting to fire) - the persistent APScheduler
# jobstore would in principle survive a restart on its own, but blocking here is the safe
# default rather than betting the first version of dead-stream retry on that path.
RESTART_BLOCKING_STATUSES = (
    REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
    REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
)

# A scheduled recording that starts while ChannelBin is down starts late, so one starting
# this soon blocks a restart too. A restart takes seconds; an image update downloads first
# and asks for longer (/api/settings/restart-check). The grace keeps a row at its start
# time, whose job is firing, in the answer, and an old row nothing will ever start out of it.
RESTART_STARTING_SOON_MINUTES = 2
RESTART_STARTING_GRACE_MINUTES = 5


def starting_soon_phrase(start_time, now):
    """When a scheduled recording starts, for the restart surfaces (tools/check_busy.py and
    the restart button). Both arguments naive UTC."""
    minutes = int((start_time - now).total_seconds() // 60)
    return f'starts recording in {minutes} min' if minutes >= 1 else 'is about to start recording'


def parked_restart_phrase(status, waiting_on_name, progress_pct):
    """What a restart means for a recording in a blocking status that is parked
    (``postprocess_waiting_since`` set): it does not block, and this says what it waits on
    and what a restart costs it. A parked conversion holds a suspended encode that a restart
    throws away; one parked before converting has no ffmpeg anywhere (dev/changelog/952).

    The one wording for both restart surfaces - tools/check_busy.py and the Maintenance
    restart button - so they print the same sentence (dev/changelog/1026). A pure function
    of its inputs: the CLI calls it with raw sqlite3 columns and no app context.
    """
    waiting_on = f'"{waiting_on_name}"' if waiting_on_name else 'another recording'
    cost = (f'restarting discards the {progress_pct:.0f}% encoded so far'
            if status == REC_STATUS_CONVERTING and progress_pct
            else 'nothing is running for it yet')
    return f'parked waiting on {waiting_on}, not blocking ({cost})'

# Statuses whose scheduled window is open: started, not finished, whether or not a capture
# is running inside it right now. PAUSED and RETRYING are reachable only from IN_PROGRESS,
# so no row in this set can carry a future start_time - a query that pairs these with
# SCHEDULED under a `start_time > now` clause matches them zero times, forever, without
# erroring (dev/changelog/663).
WINDOW_OPEN_STATUSES = (REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING)

# Statuses whose capture is over for good: nothing will close a segment such a row left open.
REC_ENDED_STATUSES = (REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED)


class Recording(db.Model):
    __tablename__ = 'recordings'
    # AUTOINCREMENT, so a deleted recording's id is never handed to the next one. Without it
    # SQLite issues max(id)+1, which means deleting the newest recording and creating another
    # silently gives the new one the old one's number - and anything still holding that number
    # re-attaches to it rather than dangling. Two alerts did exactly that (dev/changelog/929).
    # detach_recording_references() stays regardless; the two are belt and braces, and only
    # this half protects a consumer nobody has written yet (dev/changelog/937).
    __table_args__ = {'sqlite_autoincrement': True}

    id                        = db.Column(db.Integer, primary_key=True)
    name                      = db.Column(db.String(255), nullable=False)
    url                       = db.Column(db.String(2048), nullable=False)
    start_time                = db.Column(db.DateTime, nullable=False)   # naive UTC
    stop_time                 = db.Column(db.DateTime, nullable=False)   # naive UTC
    output_path               = db.Column(db.String(1024))
    # SCHEDULED | IN_PROGRESS | PAUSED | RETRYING | CONCATENATING | ANALYZING | CONVERTING |
    # COMPLETED | FAILED | ABORTED - see REC_STATUS_* above
    status                    = db.Column(db.String(32), nullable=False, default=REC_STATUS_SCHEDULED)

    total_stall_count         = db.Column(db.Integer, default=0)
    total_restart_count       = db.Column(db.Integer, default=0)
    consecutive_failures      = db.Column(db.Integer, default=0)
    consecutive_failures_peak = db.Column(db.Integer, default=0)
    # Wall-clock seconds with no data being written: per stall, the window between the
    # last byte and the stall being declared, plus the restart delay and the reconnect
    # wait that follow it (app/watchdog.py). Rows written before 2026-08-01 carry the old
    # meaning - the sum of restart delays alone - and are not comparable
    # (dev/changelog/432). Recording.capture_gap_seconds is the post-capture twin, and is
    # a strict subset: it sees only the time no segment was running at all, never the
    # no-growth window inside a segment that had stopped delivering but was not yet killed.
    total_downtime_seconds    = db.Column(db.Float, default=0.0)
    final_file_size           = db.Column(db.Integer)
    # One of FAILURE_REASONS - set by every writer of REC_STATUS_FAILED, cleared when a Retry
    # takes the row out of FAILED (dev/changelog/990)
    failure_reason           = db.Column(db.String(64))
    # One of GAVE_UP_REASONS when the watchdog ended this capture before its stop time with
    # nothing left to try and joined what it held; NULL otherwise. Never cleared: a Retry join
    # does not change how the capture ended. Scores the capture 'failed' and keeps a later
    # airing from reading as a repeat (health_score.apply_capture_phase_health_observation,
    # rule_status below).
    gave_up_reason           = db.Column(db.String(64))
    # One of CANCEL_REASONS - set by every writer of REC_STATUS_ABORTED, cleared when a Retry
    # takes the row out of ABORTED (dev/changelog/1054)
    cancel_reason            = db.Column(db.String(64))
    # Dead-stream retry count: attempts scheduled, not just fired - incremented when status ->
    # RETRYING, never reset, so the ladder's waits keep growing across a mid-window recovery
    # that later dies again. There is no cap: retries run until the window is over
    # (dev/changelog/1793). next_retry_at is not the
    # timer (the retry_<id> APScheduler job is); it is shown on the page, and clearing it is
    # the record that the wait was charged to downtime (watchdog.close_retry_wait).
    dead_stream_retry_count   = db.Column(db.Integer, nullable=False, default=0,
                                          server_default=db.text('0'))
    next_retry_at             = db.Column(db.DateTime)

    created_at           = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at           = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    started_at           = db.Column(db.DateTime)
    completed_at         = db.Column(db.DateTime)
    # naive UTC; the window the app committed to capture. Preserved when the RUNTIME
    # adjusts start_time/stop_time (started late, stopped early, aborted) - that drift is
    # exactly what these record. Re-baselined by a user edit of a still-SCHEDULED
    # recording, which is a new plan rather than drift; the RECORDING_EDITED event holds
    # the previous times (dev/changelog/471). Auto-record retrack re-baselines them the same
    # way when it moves a still-SCHEDULED rule recording with its program, and its
    # RECORDING_RULE_RETRACKED event holds the previous times (dev/changelog/1188). The sports
    # follower moves scheduled_stop_time with stop_time when it moves a running automated
    # recording's end later for a game that runs late, and RECORDING_SPORTS_RETIMED holds the old
    # end (dev/changelog/1632).
    scheduled_start_time = db.Column(db.DateTime)
    scheduled_stop_time  = db.Column(db.DateTime)
    # naive UTC; the EPG program's own air time, snapshotted at creation (None for manual
    # recordings). Immutable with ONE exception: auto-record retrack moves both when the guide
    # moves the program a still-SCHEDULED rule recording was made for, because the listing
    # lookup, the poster anchor and the sidecar's air date all key on them and would otherwise
    # point at the slot the program left. RECORDING_RULE_RETRACKED keeps the old pair
    # (DESIGN-autoschedule.md §5, dev/changelog/1188).
    program_start_time   = db.Column(db.DateTime)
    program_stop_time    = db.Column(db.DateTime)
    program_title        = db.Column(db.String(512))  # immutable EPG program title snapshot at creation (None for manual recordings)
    program_sub_title    = db.Column(db.String(512))  # immutable EPG program sub-title snapshot at creation (None for manual recordings)
    # The name as its filename template rendered it with the {sports:...} fields still in it,
    # waiting for the join to fill them from the recording's TheSportsDB event
    # (sports_data.recording_file_name(), dev/changelog/1498). Set at create only when the name
    # came from a template that has such a field: a name a person typed leaves it NULL, an edit
    # that changes the name clears it, and the join clears it once the file is written. It is
    # the recorded fact that the name is the template's, so a typed name is never rewritten.
    sports_name_template = db.Column(db.Text)
    # TheSportsDB's event id when a league page's Record made this recording, set by
    # record_plan.py::game_mark() only after sports_view.record_mark() or event_record_check() says
    # the listing or event pick is that game's (app/sports_times.py, dev/changelog/1630). Set
    # whether or not the person edited the times: it records where the recording came from, not
    # whose times it holds. NULL for every other recording.
    sports_record_tsdb_id = db.Column(db.Integer)
    # The IPTV output login whose ChannelBin TV made this recording, and that TV's name as it
    # was then; NULL for a recording made on the website or by a rule, which is no login's. No
    # foreign key: a login's id is never reused (AUTOINCREMENT), and a recording outlives its
    # login. Read by the login's stream limit, which counts it while it captures, and by the
    # player API, which lets only that login take it back (app/player_recordings.py,
    # dev/changelog/2321). Written at creation and never after.
    made_by_login_id = db.Column(db.Integer, index=True)
    made_by_device   = db.Column(db.String(100))
    # The window ChannelBin gave a recording a league page's Record made, when the person saved the
    # times Record worked out for it: the recording follows the game's time only while its window
    # is still this one, so a window a person set is never moved (app/sports_follow.py,
    # dev/changelog/1631). NULL when the person changed the times, and for every other recording;
    # a rule's recording keeps the same fact in RuleMatch.rec_start_time/rec_stop_time.
    sports_window_start = db.Column(db.DateTime)
    sports_window_stop = db.Column(db.DateTime)
    # Where the start came from when a league page's Record made this recording from an event
    # channel's name, with no guide listing (auto_rules_sports.START_FROM_*): one on TheSportsDB's
    # time moves with it while its window is still ChannelBin's (app/sports_follow.py,
    # dev/changelog/1660). NULL for every other recording; a rule's recording keeps the same fact
    # in RuleMatch.sports_start_from.
    sports_start_from = db.Column(db.String(8))
    # The recording this one is the second of: Cover both with the two starts too far apart for one
    # recording, so ChannelBin records the other start too, in case it is the right one. Written only
    # by app/sports_follow.py, which removes this recording when it is no longer needed.
    sports_cover_for_id = db.Column(db.Integer, index=True)
    # The provider channel whose guide listing this recording was made from, beside
    # program_start_time: for a group recording it is the member the listing came from, not the
    # member it records from (channel_id), which is how the recorder knows which game a group of
    # local stations is recording when the stations show different ones (recorder.game_members(),
    # dev/changelog/1690). A listing is its provider channel's and that id is never reused, so
    # this survives every row of the stream (dev/changelog/2044). Written by the create path and
    # moved by retrack with program_*; NULL for a recording made without a listing and for every
    # one made before migration 144.
    source_provider_channel_id = db.Column(db.Integer)
    # The row it named until migration 183: read by that migration's backfill and nothing else.
    legacy_source_channel_id = db.Column('source_channel_id', db.Integer)

    # ── Describing the recording to something outside this app ────────────────
    # The program's synopsis, genre and content rating, copied off its epg_entries row.
    # They live here because epg_entries is not a durable store: epg.epg_keep_days deletes
    # a program's row within a day of it airing and a sync replaces rows wholesale, so
    # reading them back at post-process time is unreliable by construction. This is the
    # irreversible half - a recording whose listing has been pruned can never be described
    # again (dev/changelog/1055).
    #
    # DELIBERATELY NOT program_*, which is one meaning and keeps it: a snapshot of what we
    # planned to record (moved only by retrack, with the program). These are "as of record
    # start, falling back to creation" - written when the recording is scheduled and
    # refreshed again in recorder.start_recording(), because a recording set up days ahead
    # may be describing a program the provider has since revised. The two questions stay
    # separately answerable.
    metadata_description = db.Column(db.Text)
    metadata_category    = db.Column(db.String(255))
    metadata_rating      = db.Column(db.String(64))
    # What the sidecar calls this item, when the user has said. None means "derive it",
    # which is what every recording carries until someone edits one: program_title joined
    # with program_sub_title, falling back to the recording's own name
    # (metadata_sidecar._display_title). A separate column rather than an edit to
    # program_title for the reason the block above gives - that pair answers "what did we
    # plan to record" and editing it would quietly give it a second meaning
    # (dev/changelog/1058).
    metadata_title       = db.Column(db.String(512))
    # None = inherit RecordingProfile.metadata_sidecar_enabled, which in turn inherits the
    # global recording.metadata_sidecar.enabled. The innermost of the feature's three-level
    # gate, so one recording can be held out of (or pulled into) sidecar writing without
    # touching its profile or the global setting. Tri-state, tested with `is not None`:
    # False here is an answer, not an absence.
    metadata_sidecar_enabled = db.Column(db.Boolean)
    # None = inherit RecordingProfile.move_when_account_full, which in turn inherits the global
    # recording.move_when_account_full. The innermost of the three-level gate on moving a
    # single-channel recording to another channel with the same program when its account has
    # no connection free (app/seat_moves.py, dev/changelog/1611). Tri-state, tested with
    # `is not None`; written only by the record dialog's create and edit.
    move_when_account_full = db.Column(db.Boolean)
    # The user's answer to "leave my wording alone": when set, the record-start refresh
    # FILTERS on it and writes RECORDING_METADATA_REFRESH_SKIPPED. It never clears it, and
    # no background job, sweep or reconcile pass may write it - CLAUDE.md's
    # participation-switch rule governs this column directly, and
    # tests/test_static_invariants.py::MetadataLockWriteBypassTests is the guard.
    metadata_locked      = db.Column(db.Boolean, nullable=False, default=False,
                                     server_default=db.text('0'))

    # ── Channel link & health ─────────────────────────────────────────────────
    channel_id               = db.Column(db.Integer, db.ForeignKey('channels.id'), nullable=True)
    # What the recording is of: the provider channel of the row above, which is only the
    # account's row it is on or will start on. Stamped whenever channel_id is written
    # (recording_copies.stamp_targets()) and kept when that row is deleted, so the recording
    # can be put on another account's row of the same stream (dev/changelog/2033).
    provider_channel_id      = db.Column(db.Integer, index=True)
    # Set when the recording was created from a channel-group guide row: channel_id/url
    # are re-resolved to the group's best member at record start and may be rewritten
    # mid-recording by group failover (app/watchdog.py).
    group_id                 = db.Column(db.Integer, db.ForeignKey('channel_groups.id'), nullable=True)
    # None = no profile; recording uses global config defaults throughout
    profile_id                = db.Column(db.Integer, db.ForeignKey('recording_profiles.id'), nullable=True)
    # The auto-record rule that made this recording, or None for one a person made. Set to
    # None on every surviving recording when its rule is deleted; the recording's
    # RECORDING_RULE_SCHEDULED event still names the rule (DESIGN-autoschedule.md §2).
    rule_id                   = db.Column(db.Integer, db.ForeignKey('auto_rules.id'),
                                          nullable=True, index=True)
    channel_health_snapshot  = db.Column(db.Text)           # JSON snapshot of ChannelTest at record-start
    recorded_resolution      = db.Column(db.String(32))     # ffprobe: e.g. "1920x1080"
    recorded_fps             = db.Column(db.Float)          # ffprobe: frames per second
    recorded_frame_count     = db.Column(db.Integer)        # ffprobe: nb_read_packets
    recorded_duration_seconds = db.Column(db.Float)         # ffprobe: format duration
    recorded_frame_pct       = db.Column(db.Float)          # actual_frames / (fps * scheduled_secs) * 100
    recorded_bitrate_kbps    = db.Column(db.Float)          # ffprobe: format bit_rate / 1000
    recorded_audio_codec     = db.Column(db.String(64))
    recorded_audio_channels  = db.Column(db.Integer)
    recorded_audio_sample_rate  = db.Column(db.Integer)     # ffprobe: Hz
    recorded_audio_bitrate_kbps = db.Column(db.Float)
    recorded_audio_language     = db.Column(db.String(32))  # stream tag, e.g. "eng"

    # ── Seek-scan timeline stats (app/probe.py::scan_video_timeline) ──────────
    # Measured on the concatenated .ts during post-process; names deliberately mirror
    # ChannelTest.timeline_* so both sides of the same scanner match and can be joined
    # without a translation layer (dev/changelog/330). Gaps are measured on the DECODE
    # timeline (dts_time), never PTS - B-frame reordering makes PTS useless here.
    # span_seconds / packet_count / fps are deliberately NOT columns: they duplicate
    # recorded_duration_seconds / recorded_frame_count / recorded_fps on this same row.
    timeline_gap_count       = db.Column(db.Integer)
    timeline_gap_seconds     = db.Column(db.Float)
    timeline_max_gap_seconds = db.Column(db.Float)
    timeline_deficit_seconds = db.Column(db.Float)
    # The assess_seek_damage() verdict AS EVALUATED AT SCAN TIME, against the thresholds in
    # force then. If DAMAGE_MIN_MISSING_SECONDS / DAMAGE_MIN_MISSING_FRACTION are ever
    # retuned, stored verdicts will not agree with a fresh evaluation. That is correct for
    # an audit trail - this column records what the app decided and acted on - but it must
    # never be treated as recomputable.
    timeline_damaged         = db.Column(db.Boolean)
    # Seconds of video missing from the CONVERTED file beyond what the source was missing,
    # measured by the same scanner on the output before the source can be deleted
    # (dev/changelog/1200). NULL = not checked (no conversion, or the scan could not read the
    # output); 0 = checked and the converter lost nothing; above 0 = the converter made holes,
    # the source was kept, and the Recordings list badges the row. A column because that
    # badge displays it per row.
    converted_gap_seconds    = db.Column(db.Float)
    # The worst distance between where the video and the audio end, across the segments and
    # the final file (app/track_ends.py). NULL = not measured. Keeps the worst seen: a clean
    # reading of a later stage does not undo a segment that was out of step. A segment whose
    # picture is known to have stopped under its sound is left out: that distance is a
    # stretch with no picture, not the tracks out of step (dev/changelog/1599). NULL too
    # when every reading taken was one of those.
    track_end_gap_seconds    = db.Column(db.Float)

    # ── Near-empty/slate segment detection (app/postprocessor.py::_detect_near_empty_segments) ──
    # A segment can be timeline-clean (frames present, evenly spaced) and still be a
    # blank/slate screen - bytes-per-second far below the recording's own average, per
    # segment. Rollup of RecordingSegment.near_empty below.
    near_empty_segment_count = db.Column(db.Integer)
    near_empty_seconds       = db.Column(db.Float)

    # ── Discarded segments (app/watchdog.py, rolled up by app/concatenator.py) ──
    # How many segments were kept out of the final file and how many seconds of content they
    # held between them - the provider's placeholder clip, today. Columns rather than a scan
    # of RecordingSegment.excluded_reason because both are displayed on the detail page and
    # the count belongs in a list row's tooltip, and CLAUDE.md promotes a stat to a column
    # the moment it would be sorted, filtered or displayed. NULL means the recording never
    # reached the rollup (still capturing, or captured before this existed); 0 means it did
    # and discarded nothing, which is a real answer and not the same thing.
    discarded_segment_count  = db.Column(db.Integer)
    discarded_seconds        = db.Column(db.Float)

    # ── Segments whose video arrived faster than the clock (app/concatenator.py) ──
    # How many joined segments hold more content than the seconds they ran for, by more than
    # watchdog.fast_delivery_surplus_seconds, and how much content those segments put into
    # the finished file. Kept, not discarded: under the live thresholds the content is
    # unexplained rather than proven bad, so the recording is flagged and the file is left
    # intact for a human to judge (dev/changelog/966).
    #
    # The seconds are the reason this is not just a count: they answer "how much of what I am
    # about to watch is suspect", which is the question a flag on a week-old recording exists
    # to answer. Same NULL/0 split as the discard rollup above.
    fast_delivery_segment_count = db.Column(db.Integer)
    fast_delivery_seconds       = db.Column(db.Float)

    # ── The whole-file format survey's verdict (app/postprocessor.py::_survey_recording) ──
    # What the joined file holds, read off every keyframe before the conversion: the format
    # it holds longest, the one its header describes (its first stretch), and how many
    # seconds are in any other format. Columns because the Recordings list shows the
    # verdict on every row and cannot read a survey event per row (CLAUDE.md, no hidden I/O
    # in per-row loops); the survey's stretches themselves stay on its DIAGNOSTICS event,
    # which the recording page reads once. NULL main = never surveyed (captured before the
    # survey existed, or not converted), and the list falls back on what each segment
    # opened at; 0.0 other seconds = surveyed and one format throughout, which is a real
    # answer that silences the segment-probe clause (dev/changelog/1307).
    format_survey_main          = db.Column(db.String(32))   # format_label(), e.g. "1920x1080 @ 60"
    format_survey_first         = db.Column(db.String(32))
    format_survey_other_seconds = db.Column(db.Float)

    # ── Stream format profile of the FINAL/CONVERTED output file ──────────────
    # Mirrors the ChannelTest quality-profile columns (DESIGN-stream-quality-profile.md)
    # but takes this model's recorded_ prefix, which is what keeps "of the output file"
    # honest: a re-encode changes codec and pixel format, so this is not necessarily what
    # the provider sent. RecordingSegment.probe_* holds the ORIGINAL capture; routes read
    # the segment first and label a recorded_* fallback 'output' (dev/changelog/330).
    # Informational only - NEVER blend any of this into health_score or failover ranking.
    recorded_video_codec          = db.Column(db.String(32))  # ffprobe codec_name, e.g. "h264", "hevc"
    recorded_pix_fmt              = db.Column(db.String(32))  # raw ffprobe value, e.g. "yuv420p10le"
    recorded_bit_depth            = db.Column(db.Integer)     # parsed from pix_fmt (8/10/12)
    recorded_chroma_subsampling   = db.Column(db.String(8))   # "420" | "422" | "444", parsed from pix_fmt
    recorded_interlaced           = db.Column(db.Boolean)     # field_order != progressive; NULL = unknown
    recorded_coded_resolution     = db.Column(db.String(32))  # coded_width x coded_height, only when != resolution
    recorded_is_vfr               = db.Column(db.Boolean)     # r_frame_rate vs avg_frame_rate mismatch; NULL = undetermined
    recorded_bits_per_pixel_frame = db.Column(db.Float)       # bitrate_bps / (w*h*fps) - efficiency stat, not a verdict
    health_gathered_at       = db.Column(db.DateTime)       # when ffprobe ran
    health_quality_score     = db.Column(db.Integer)        # this recording's own 0-100 health-score contribution
    health_quality_breakdown = db.Column(db.Text)           # JSON: per-penalty math behind health_quality_score
    health_blend_breakdown   = db.Column(db.Text)           # JSON: decay/blend math for this observation
    capture_quality_breakdown = db.Column(db.Text)          # JSON: per-penalty math behind the postprocess damage/near-empty correction (app/health_score.py::apply_capture_quality_correction)

    # The post-capture analysis phase finished for this recording. A RECORDED fact, and the
    # only thing do_postprocess() reads to decide whether to run that phase again - status is
    # not that fact and must never be read as one, exactly as concatenator.py::
    # committed_concat_output() says of the concat one phase earlier. Written in the same
    # commit as the phase's last and only non-idempotent step, the capture-quality blend, so
    # no crash can leave the blend applied with the phase still looking unfinished: a resume
    # that inferred "not analyzed yet" re-probed the whole file and blended a SECOND
    # observation into the channel's health score every time the service restarted, leaving a
    # stored score observation_ledger() could not reproduce (dev/changelog/951).
    #
    # Never cleared, including by a fresh concat: a second concat is only reachable while the
    # segments still exist, which means the first one never committed an output, which means
    # this phase never ran.
    analysis_completed_at    = db.Column(db.DateTime)

    # Supervised-conversion monitor state (app/postprocessor.py). All nullable; see
    # migration _m016. conversion_attempts counts every death (crash/stall/restart-kill)
    # except a GPU death that steps the conversion back to the CPU (dev/changelog/1198),
    # and is reset to 0 by a manual Retry. The progress snapshot lets the detail strip and
    # dashboard render live progress from the row with no extra plumbing.
    # restarts so far this recording
    conversion_attempts      = db.Column(db.Integer, default=0, server_default=db.text('0'))
    conversion_progress_pct  = db.Column(db.Float)          # last computed 0-100 (null when duration unknown)
    conversion_out_size      = db.Column(db.Integer)        # last observed output file bytes
    conversion_eta_seconds   = db.Column(db.Integer)        # last smoothed ETA in seconds
    conversion_started_at    = db.Column(db.DateTime)       # wall-clock start of the current attempt
    conversion_updated_at    = db.Column(db.DateTime)       # when the progress snapshot above was written

    # When this recording's post-processing parked itself to let another recording have the
    # local CPU and disk (recording.post_process.collision_policy), NULL whenever it is
    # working. One meaning: "doing no work right now, waiting on another recording, and it
    # will pick itself back up". Both yield sites write it - the one before conversion has
    # started, where the chain simply polls and no ffmpeg exists, and the one mid-conversion,
    # where the ffmpeg is SIGSTOPped and continued (dev/changelog/952).
    #
    # It is a ROW rather than in-memory state because the restart guard is what needs to read
    # it: tools/check_busy.py is a separate CLI process with no view into this one, and a
    # parked recording must not refuse a restart it would cost nothing to allow - a process
    # that is paused is not, technically, running. Cleared on every exit from the wait, and
    # by the startup sweep, so a row can never be left claiming to be waiting for something
    # that is long over.
    #
    # It has a second reader for the same reason (dev/changelog/953): the collision check
    # counts a CONCATENATING or ANALYZING recording as a conflict, and a parked row holds
    # both of those statuses while consuming nothing. Two parked rows that each counted the
    # other would wait on each other forever, which is precisely the state recordings 17 and
    # 19 were in on 2026-09-13.
    postprocess_waiting_since = db.Column(db.DateTime)

    # WHO the park above is waiting on, snapshotted when it parked: the blocking recording's
    # name, and what that recording was doing in the words _conflict_phrase() already uses
    # ('is in progress', 'is joining its segments', ...). The three columns are ONE fact and
    # move together through set_postprocess_wait() (postprocessor.py) - never assign any of
    # them directly.
    #
    # They exist as columns rather than being read back out of the CONVERSION_YIELDED event
    # because the recordings list renders them per row, and parsing prose out of the event
    # log to display a list is the row-scaling defect CLAUDE.md's "promote a stat to a column
    # when you would display it" rule names. Snapshots rather than a foreign key for the same
    # reason: the list page would otherwise load the blocking row per parked row, and the
    # answer wanted is what was true when this recording stepped aside (dev/changelog/954).
    postprocess_waiting_on_name  = db.Column(db.String(500))
    postprocess_waiting_on_state = db.Column(db.String(200))

    # A SCHEDULED recording whose start is being held: since when, and what for, as a phrase
    # that completes "waiting for ..." ('a connection slot on "X"', 'a live mp4 conversion to
    # finish'). ONE fact that moves as a pair: recorder._note_start_deferred() is the only
    # writer that sets it and recorder.end_capture_wait() the one that clears it, on every
    # way out of the wait. `since` is set once per wait and never moved, so a reason that
    # changes mid-wait updates `for` alone.
    #
    # Deliberately NOT the postprocess_waiting_* columns above with a second meaning: the
    # startup sweep, tools/check_busy.py and the settings split all branch on those, and a
    # held start is not a parked conversion. Columns rather than the RECORDING_START_DEFERRED
    # event because the recordings list and the Dashboard render them per row
    # (dev/changelog/1141).
    start_deferred_since = db.Column(db.DateTime)
    start_deferred_for   = db.Column(db.String(500))

    # A re-encode's checkpoint: how much of the source is already encoded into part files on
    # disk, so a killed attempt costs one stretch of encoding instead of the whole job
    # (dev/changelog/955). The four columns are ONE fact and move together through
    # postprocessor.set_conversion_parts() - never assign any of them directly.
    #
    # They are a RECORDED fact, never inferred from the part files themselves: a part on disk
    # that no commit describes is verified from scratch (re-muxed and probed) before it is
    # adopted, and a crash between ffmpeg writing a part and this being committed degrades to
    # today's behavior - re-encode that stretch - rather than to a wrong splice point
    # (CLAUDE.md "Already done is a fact you recorded").
    #
    #  _parts_done      how many finished parts exist; their paths are DERIVED from the output
    #                   stem and the index, so nothing here can disagree with the filesystem.
    #  _source_covered  how far into the source those parts reach, measured from the last
    #                   decodable frame of each - never a container's declared duration, which
    #                   silently overshot by exactly 1.0s when it was measured.
    #  _source_complete the encode reached the end of the source. Its own fact rather than
    #                   "covered >= duration", so a restart during the final join redoes only
    #                   the join and never re-encodes a sliver off the end.
    #  _signature       a fingerprint of the encode-relevant ffmpeg arguments. Parts made under
    #                   different settings must never be joined: the audio-copy fallback
    #                   changes the audio codec config mid-file, and a changed crf leaves a
    #                   quality seam no one can see. A mismatch discards the parts and says so.
    conversion_parts_done             = db.Column(db.Integer, default=0, server_default=db.text('0'))
    conversion_source_covered_seconds = db.Column(db.Float)
    conversion_source_complete        = db.Column(db.Boolean, default=False,
                                                  server_default=db.text('0'))
    conversion_parts_signature        = db.Column(db.String(64))

    channel  = db.relationship('Channel', foreign_keys=[channel_id], lazy='joined')
    group    = db.relationship('ChannelGroup', foreign_keys=[group_id], lazy='joined')
    profile  = db.relationship('RecordingProfile', foreign_keys=[profile_id], lazy='joined')
    events   = db.relationship(
        'RecordingEvent', backref='recording', lazy=True,
        order_by='RecordingEvent.timestamp',
        cascade='all, delete-orphan',
    )
    segments = db.relationship(
        'RecordingSegment', backref='recording', lazy=True,
        order_by='RecordingSegment.segment_number',
        cascade='all, delete-orphan',
    )

    @property
    def picture_sound_apart_seconds(self):
        """The measured distance when it is past what a healthy recording shows, else None."""
        gap = self.track_end_gap_seconds
        return gap if gap is not None and gap >= TRACK_END_GAP_OUT_OF_STEP_SECONDS else None

    @property
    def duration_seconds(self):
        return (self.stop_time - self.start_time).total_seconds()

    @property
    def scheduled_duration_seconds(self):
        s = self.scheduled_start_time or self.start_time
        e = self.scheduled_stop_time  or self.stop_time
        return (e - s).total_seconds()

    @property
    def program_duration_seconds(self):
        if not (self.program_start_time and self.program_stop_time):
            return None
        return (self.program_stop_time - self.program_start_time).total_seconds()

    @property
    def captured_duration_seconds(self):
        """How much was actually captured, summed from data-bearing segments.

        Wall-clock span (ended_at - started_at) of every segment that wrote data,
        so it's I/O-free and matches how the detail-page timeline measures capture.
        It's a slight over-count of true content length (a stalled segment includes
        the up-to-stall_timeout tail before the kill), so it's used only as the
        'actual length' signal when there is no ffprobed final file - i.e. for
        FAILED/ABORTED recordings, which never concatenate. None if nothing captured.

        A discarded segment contributes nothing: it is not in the file this number is
        standing in for, so counting its span would claim length the artifact does not have.
        """
        total = 0.0
        for s in self.segments:
            if s.excluded:
                continue
            if s.bytes_recorded and s.started_at and s.ended_at:
                total += (s.ended_at - s.started_at).total_seconds()
        return total or None

    @property
    def actual_duration_seconds(self):
        """The real recorded length to show once a recording is terminal, else None.

        Prefers recorded_duration_seconds (ffprobe of the concatenated final file -
        the gold standard). FAILED/ABORTED never produce that file, so they fall back
        to the captured-segment span. Never the scheduled window (duration_seconds),
        which is what the UI used to conflate this with.
        """
        if self.recorded_duration_seconds:
            return self.recorded_duration_seconds
        if self.status in (REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED):
            return self.captured_duration_seconds
        return None

    @property
    def reconnect_count(self):
        """How many times ffmpeg dropped the connection and opened a new one WITHOUT the
        segment ending, over every segment - the repair ffmpeg.read_timeout_seconds exists
        to make possible. Summed from RecordingSegment.reconnect_count, which the segment's
        close writes, over segments the caller has already loaded: a list row iterates them
        anyway, so this costs no query (dev/changelog/1306). Segments closed before the
        column existed are NULL there and count nothing here."""
        return sum(s.reconnect_count or 0 for s in self.segments)

    @property
    def reconnects_truncated(self) -> bool:
        """Whether any segment's reconnect count is a floor rather than a fact, because its
        stderr scan hit its byte limit - every surface then says "at least"."""
        return any(s.reconnects_truncated for s in self.segments)

    @property
    def covered_capture_seconds(self):
        """Wall-clock seconds inside the recording window during which some segment was
        actually capturing - the union of the segment spans, clipped to the window.

        A union rather than a sum: overlapping spans would otherwise be counted twice and
        push the covered time past the window itself. Clipped to the window because a
        segment can end a second or two after stop_time (stop_time is stamped when the app
        decides to stop, ffmpeg finishes writing just after), and time outside the window
        is not time the window was covered.

        The adjusted window (stop_time - start_time) is the basis throughout, not the
        scheduled one: both ends are rewritten to the real times on an abort or an early
        manual stop, so this is the window the app was actually trying to fill. Same basis
        postprocessor._gather_recording_health uses for recorded_frame_pct.

        A discarded segment covers nothing, so its wall clock falls into capture_gap_seconds
        instead. That is the point rather than a side effect: a placeholder segment used to
        "cover" its five seconds like any other, which is why recording 19's 61s capture gap
        read as honest while twelve placeholder windows sat inside it (dev/changelog/957).

        A segment that recorded zero bytes covers nothing either - an attempt the stream
        refused at open, or that timed out waiting for its first byte, was not capturing
        for the seconds it sat there. With a 20s read timeout each such attempt used to hide
        20s of a gap (the capture tier's dead-stream scenario measured it, dev/changelog/1223).
        Only a KNOWN zero is excluded: a NULL byte count means the segment's close never
        measured its file, and treating unknown as empty would invent gaps.
        """
        start, stop = self.start_time, self.stop_time
        if not start or not stop or stop <= start:
            return 0.0
        spans = []
        for s in self.segments:
            if s.excluded or s.bytes_recorded == 0:
                continue
            if not s.started_at or not s.ended_at:
                continue
            a = max(s.started_at, start)
            b = min(s.ended_at, stop)
            if b > a:
                spans.append((a, b))
        spans.sort()
        covered = 0.0
        cur_a = cur_b = None
        for a, b in spans:
            if cur_b is not None and a <= cur_b:
                cur_b = max(cur_b, b)
            else:
                if cur_b is not None:
                    covered += (cur_b - cur_a).total_seconds()
                cur_a, cur_b = a, b
        if cur_b is not None:
            covered += (cur_b - cur_a).total_seconds()
        return covered

    @property
    def capture_gap_seconds(self):
        """Wall-clock seconds inside the recording window when NO segment was capturing at
        all, or None until the recording is over. A fact about the clock, not a claim about
        content: what the feed would have carried during a gap is unknowable from here.

        Distinct from total_downtime_seconds, and mostly inside it - downtime also counts
        the no-growth window inside a segment that had stopped delivering but had not yet
        been killed, which this cannot see because that segment was still running. Only two
        things are here and not in downtime: time spent paused (the user's choice, not a
        loss) and the seconds before the first segment opened. A segment that wrote nothing
        is in both: its whole span is a gap here, and the watchdog charges downtime for its
        whole life rather than from its growth clock, which starts a poll late
        (dev/changelog/1303).

        Deliberately NOT a column, like the two properties around it - every input already
        has one, and deriving it keeps a single source of truth (CLAUDE.md §Measurements)
        while staying correct for every recording already in the database.

        A FAILED or ABORTED recording that captured nothing usable has no actual duration,
        and is the one whose gap is the whole window - so "over" is the status, not the
        presence of a length. Gating on the length hid the stat exactly when it was largest:
        prod recording 26 read 8m 17s of downtime and no gap for a three-hour window spent on
        the provider's placeholder clip (dev/docs/BUGS.md 2026-10-21 10:46 PM).
        """
        if (self.actual_duration_seconds is None
                and self.status not in (REC_STATUS_FAILED, REC_STATUS_ABORTED)):
            return None
        return max(0.0, self.duration_seconds - self.covered_capture_seconds)

    @property
    def content_vs_capture_seconds(self):
        """Signed: how much more (+) or less (-) content came back than the wall clock the
        capture actually ran for. None until the recording is over.

        Positive means content arrived faster than real time. The measured cause on this
        app's providers is a buffer replayed at reconnect - every one of recording 14's 28
        segments delivered more content than its own wall clock, by a roughly constant
        13-29s regardless of whether the segment ran 16 seconds or 27 minutes, which is the
        signature of a fixed back-buffer prepended at each connect (dev/changelog/942).
        Negative means the feed stayed connected and delivered less than real time.

        Deliberately NOT called overlap or duplication. That the surplus is duplicate video
        was proven for one recording with framemd5 and is very often true, but nothing here
        compares a single frame, so this property must not assert it. Whether the replay
        happens to cover what a gap lost is likewise unknowable without frame-level
        matching - which is why capture_gap_seconds and this are reported side by side and
        never netted against each other. Netting them is the defect this replaced: the old
        content_shortfall_seconds was max(0, window - content), so a surplus silently
        cancelled real gap time and recording 14 reported "missing 0s (0%)" against 135.7s
        of measured gaps.
        """
        actual = self.actual_duration_seconds
        if actual is None:
            return None
        return actual - self.covered_capture_seconds

    @property
    def actual_duration_source(self):
        """Where actual_duration_seconds came from: 'file' (ffprobe of the final
        file) | 'segments' (captured-segment span) | None. Lets the UI label the
        number honestly instead of implying it's an ffprobed file length."""
        if self.recorded_duration_seconds:
            return 'file'
        if self.status in (REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED) and self.captured_duration_seconds:
            return 'segments'
        return None

    @property
    def active_segment(self):
        return next(
            (s for s in reversed(self.segments) if s.ended_at is None),
            None
        )


class RecordingEvent(db.Model):
    __tablename__ = 'recording_events'

    id             = db.Column(db.Integer, primary_key=True)
    recording_id   = db.Column(db.Integer, db.ForeignKey('recordings.id'), nullable=False, index=True)
    timestamp      = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    event_type     = db.Column(db.String(64), nullable=False)
    detail         = db.Column(db.Text)
    segment_number = db.Column(db.Integer)
    extra_data     = db.Column(db.Text)   # JSON blob


def rule_status(status, gave_up_reason):
    """The status an auto-record rule reads a recording by. A capture that gave up is a failed
    pick whatever its join became: the file is kept, but a later airing is not a repeat of a
    program it holds only part of, and the rule's limit still counts it. A person's cancel
    keeps its own answer."""
    if gave_up_reason and status != REC_STATUS_ABORTED:
        return REC_STATUS_FAILED
    return status


# Where a recording made by hand was made: the word a page sends (the record dialog's
# GUIDE_CONFIG.recordSource, templates/_macros.html::record_dialog_config) or a route sets
# itself, and how the creation event says it. A request that names no page, or one this
# table does not hold, is RECORDING_SOURCE_UNKNOWN: it is recorded as that, never refused,
# because the word only describes the recording.
RECORDING_SOURCE_UNKNOWN = 'unknown'
RECORDING_SOURCE_BULK = 'bulk'
RECORDING_SOURCE_TV = 'tv'
RECORDING_SOURCES = {
    'guide': 'the TV Guide',
    'recordings': 'the Recordings page',
    'search': 'Search',
    'channel': "a channel's page",
    'group': "a merged channel's page",
    'recording': "another recording's page",
    'league': "a league's page in Sports",
    'sports': 'the Sports page',
    'url': 'Record from URL, with a typed stream address',
    RECORDING_SOURCE_TV: 'a ChannelBin TV',
    RECORDING_SOURCE_BULK: "Search, with several showings scheduled at once",
    RECORDING_SOURCE_UNKNOWN: 'a request that named no page of ChannelBin',
}


def recording_source(raw) -> str:
    """The RECORDING_SOURCES key for what a request sent as its source."""
    key = (raw or '').strip().lower() if isinstance(raw, str) else ''
    return key if key in RECORDING_SOURCES else RECORDING_SOURCE_UNKNOWN


def add_recording_event(recording_id, event_type, detail=None, segment_number=None, extra=None):
    """Insert a RecordingEvent into the session without committing - caller owns the commit.

    extra: optional dict, stored JSON-encoded in extra_data.
    """
    event = RecordingEvent(
        recording_id=recording_id,
        event_type=event_type,
        detail=detail,
        segment_number=segment_number,
        extra_data=json.dumps(extra) if extra else None,
    )
    db.session.add(event)
    return event


def preserve_cancelled_status(rec, detail):
    """Terminal-status guard for post-capture background work (dev/changelog/667).

    A user cancel can land while the concat/conversion chain is still running: the
    conversion registry drops its process handle in run_conversion_supervised's finally
    block, before the restart loop consumes the cancel flag, so a cancel arriving in that
    window finds nothing live, takes the stranded-row path, and marks the row ABORTED
    under a thread that is still working. When that thread reaches its own terminal write
    it must not resurrect the row into COMPLETED/FAILED/CONVERTING - a recording the user
    cancelled that later reports COMPLETED is exactly the unexplainable state the app
    exists to prevent.

    Returns True when the row is already ABORTED, so the caller skips its status write,
    after inserting an event naming what finished after the cancel. Insert-only: the
    caller's retry_on_locked closure owns the commit.
    """
    if rec is None or rec.status != REC_STATUS_ABORTED:
        return False
    add_recording_event(rec.id, RECORDING_ABORTED, detail=detail)
    return True


def detach_recording_references(recording_id: int):
    """Unlink every row that names a recordings.id but is not cascaded away with it.

    Insert-only in the same sense as add_recording_event above: mutates without
    committing, because the delete paths call this inside the same retry_on_locked
    closure that deletes the Recording row. A separate commit would leave a window where
    the row is gone and the rows naming it still point at its id.

    Still required even though recordings.id now carries AUTOINCREMENT (dev/changelog/937),
    and the two are belt and braces rather than alternatives. Before that, SQLite handed a
    deleted row's number straight to the next recording created, so anything still holding
    it did not merely dangle - it silently re-attached to an unrelated recording, and two
    alerts about deleted test recordings deep-linked to the recordings that inherited their
    numbers (dev/changelog/929). AUTOINCREMENT closes that for ids retired from here on; it
    cannot speak for an id already re-issued before the rebuild ran, or for one deleted from
    the top of the table beforehand, and it does nothing about a row naming a recording that
    simply no longer exists.

    RecordingEvent and RecordingSegment need nothing here: both relationships declare
    cascade='all, delete-orphan', so the ORM deletes them along with the row.

    Health-score exclusions of the recording's own observations are deleted, not unlinked:
    they mean nothing without the row. Only the kinds keyed on a recording id - the failover,
    stall, placeholder and fast-delivery kinds name a channel event, whose row outlives the
    recording, and matching them by this id would delete an unrelated exclusion
    (dev/changelog/1129).
    """
    from .alerts import detach_recording_alerts
    from .health_recompute import RECORDING_SOURCE_KINDS
    detach_recording_alerts(recording_id)
    # A rule's pick keeps what became of it: the ledger reads its fate from here once the
    # recording is gone, to tell a cancelled pick (a repeat, never recreated) from a failed
    # one (re-judged) - DESIGN-autoschedule.md §2, §3.4.
    rec = db.session.get(Recording, recording_id)
    RuleMatch.query.filter_by(recording_id=recording_id).update(
        {'recording_id': None,
         'removed_status': (rule_status(rec.status, rec.gave_up_reason)
                            if rec is not None else None),
         'removed_cancel_reason': rec.cancel_reason if rec is not None else None},
        synchronize_session=False)
    ChannelTest.query.filter_by(pre_check_recording_id=recording_id).update(
        {'pre_check_recording_id': None}, synchronize_session=False)
    ChannelHealthExclusion.query.filter(
        ChannelHealthExclusion.source_kind.in_(RECORDING_SOURCE_KINDS),
        ChannelHealthExclusion.source_id == recording_id,
    ).delete(synchronize_session=False)
    # A block set on a recording takes its window from the row, so it means nothing without it.
    AccountBlock.query.filter_by(recording_id=recording_id).delete(synchronize_session=False)
    # Its downloaded images go with it when no other recording names them; the files are in
    # recorder.recording_image_paths(), read before this row went.
    if RecordingSports.query.filter_by(recording_id=recording_id).delete(synchronize_session=False):
        from .sports_images import forget_unreferenced
        forget_unreferenced()


#: A recording in one of these still needs its channel row: it has yet to capture, is capturing,
#: or is being joined and read back. The missing-channel delete refuses a channel one of them
#: names, and detach_channel_references() leaves their link alone.
CHANNEL_NEEDING_STATUSES = (REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED,
                            REC_STATUS_RETRYING, REC_STATUS_CONCATENATING,
                            REC_STATUS_ANALYZING)


def delete_recording_row(recording_id: int, only_status: str = None) -> bool:
    """Delete one recording and unlink everything that names it, as one committed unit: the
    row and detach_recording_references() land in the same commit, so no reader sees the row
    gone and its id still held. A row already gone still has its references unlinked. The
    caller unschedules its jobs first and removes its files after.

    With `only_status` the delete is a claim, as recorder._claim_status_row() is: it takes
    the write lock by matching the row on that status, so a recording that left it in the
    instant before keeps its row and everything naming it. Returns whether the delete was
    made, which is always True without `only_status`."""
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _delete_and_commit():
        if only_status is not None and not Recording.query.filter_by(
                id=recording_id, status=only_status).update(
                {Recording.status: only_status}, synchronize_session=False):
            db.session.rollback()
            return False
        r = db.session.get(Recording, recording_id)
        detach_recording_references(recording_id)
        if r is not None:
            db.session.delete(r)
        db.session.commit()
        return True

    return _delete_and_commit()


def detach_channel_references(channel_ids, pip_rows: set = None, going=None) -> int:
    """Unlink the history rows that name a channels.id and outlive the channel: a recording
    whose capture is over, that recording's segments, a group's event, an auto-record rule's
    ledger row and a Recent plays line. The EPG similarity
    scan's per-channel rows are deleted, having nothing of their own to keep. Returns how many
    recordings were unlinked.

    Mutates without committing, like detach_recording_references above: both channel delete
    paths call it inside the closure that deletes the rows. `channel_ids` is one chunk, sized
    by the caller. `going` is every channel id the caller's delete takes, when it calls this a
    chunk at a time before any row has gone: what is held for a provider channel is taken down
    when no row of it OUTSIDE the delete is left, which one chunk cannot see for a stream
    whose rows fall in two (dev/changelog/2036).

    channels.id is not AUTOINCREMENT, so SQLite hands the id of a row deleted from the top of
    the table to the next channel a sync creates. A row still holding that id then reads as
    the new channel's: a finished recording links to it, a segment is attributed to its
    account, and a group's member history inherits the gone member's participation events
    (dev/docs/BUGS.md 2026-11-15, dev/changelog/1569). Each row keeps its own text, which is
    what names the channel once the link is gone.

    The three added by dev/changelog/1594, and what each is read for:
    rule_matches.channel_id is one of a rule's reach inputs (auto_rules._reach_inputs), so a
    re-issued id would add a stranger's guide source to the rule; with it NULL the row counts
    through its group, or not at all, which is what a gone channel already did. The row's
    anchor is channel-free, so a cancellation still sticks. output_feed_plays.channel_id is
    only the link on a line that keeps its own channel_name; this is the one write to that
    table outside the feed's log writer. epg_scan_schedule_channels has no text of its own
    and the page already drops a gone channel by inner join, so its rows go.

    A recording in CHANNEL_NEEDING_STATUSES, its segments and its ledger row are left as
    they are. A NULL
    channel_id on a scheduled or running recording means "recorded from a typed URL" to the
    conflict check and the recorder, which a deleted channel is not. An account's delete
    refuses over one that has started and leaves a scheduled one with no other row naming
    the gone row: its provider channel still says what it is of (dev/changelog/2147).

    A picture-in-picture channel's picture of one of these channels is unlinked by
    pip_channels.detach_refs(), that table's one writer; the rows it touched are added to
    `pip_rows` when given, for the caller's pip_channels.refresh_detached() after its commit."""
    ids = list(channel_ids)
    if not ids:
        return 0
    # The channel's place on the IPTV output and its id in any login's channel list go too, for
    # the same reason (output_arrangement.forget_items(), dev/changelog/1797).
    # Each is held for the provider channel, so it goes only when these are the last rows of
    # its stream; one another account still carries keeps its place (dev/changelog/2036).
    from .provider_channels import losing_last_carrier
    from .output_arrangement import forget_items
    from .output_feed import feed_id_for_channel
    last_rows_of = losing_last_carrier(ids, going)
    forget_items(feed_ids=[feed_id_for_channel(pc) for pc in sorted(last_rows_of)])
    # And its row in every dynamic category, whose id is a feed id of its own
    # (channel_collections.forget_channels(), DESIGN-output-feed.md 17.12).
    from .channel_collections import forget_channels
    forget_channels(ids, last_rows_of=last_rows_of)
    # A sports match is of the provider channel too: a game keeps its matches while another
    # account carries the stream (dev/changelog/2044).
    from .sports_match import forget_provider_channels as forget_matches
    forget_matches(last_rows_of)
    from .pip_channels import detach_refs
    touched = detach_refs(PIP_SOURCE_CHANNEL, sorted(last_rows_of))
    if pip_rows is not None:
        pip_rows.update(touched)
    # A recording still to capture is of a provider channel, so it goes to another account's
    # row of the same stream when one is left (recording_copies.repoint_from_deleted()).
    from .recording_copies import repoint_from_deleted
    repoint_from_deleted(ids, going=going)
    live = db.session.query(Recording.id).filter(
        Recording.status.in_(CHANNEL_NEEDING_STATUSES))
    unlinked = Recording.query.filter(
        Recording.channel_id.in_(ids),
        Recording.status.notin_(CHANNEL_NEEDING_STATUSES),
    ).update({'channel_id': None}, synchronize_session=False)
    RecordingSegment.query.filter(
        RecordingSegment.channel_id.in_(ids), RecordingSegment.recording_id.notin_(live),
    ).update({'channel_id': None}, synchronize_session=False)
    ChannelGroupEvent.query.filter(ChannelGroupEvent.channel_id.in_(ids)).update(
        {'channel_id': None}, synchronize_session=False)
    RuleMatch.query.filter(
        RuleMatch.channel_id.in_(ids),
        db.or_(RuleMatch.recording_id.is_(None), RuleMatch.recording_id.notin_(live)),
    ).update({'channel_id': None}, synchronize_session=False)
    OutputFeedPlay.query.filter(OutputFeedPlay.channel_id.in_(ids)).update(
        {'channel_id': None}, synchronize_session=False)
    OutputFeedPlayStretch.query.filter(OutputFeedPlayStretch.channel_id.in_(ids)).update(
        {'channel_id': None}, synchronize_session=False)
    CommercialCheck.query.filter(CommercialCheck.channel_id.in_(ids)).update(
        {'channel_id': None}, synchronize_session=False)
    EpgScanScheduleChannel.query.filter(EpgScanScheduleChannel.channel_id.in_(ids)).delete(
        synchronize_session=False)
    return unlinked


def group_event_channel_links(events) -> dict:
    """{event.id: [{'role': 'selected'|'to'|'from', 'channel': Channel, 'account': Account}]}
    for every GROUP_MEMBER_SELECTED/GROUP_FAILOVER event in `events` - lets a rendered event
    turn prose like 'recording from "FS1 (1080p)" (Provider A, ...)' into actual links to
    the channel/account named, using the channel id(s) the event's extra_data already carries.
    Shared by the recording detail page's own Event log and the group/channel Activity
    Timeline (routes/recordings.py, routes/channel_groups.py). Channels (with their account
    eager-loaded) are batch-fetched once for every event passed in, never per-row.
    """
    from sqlalchemy.orm import joinedload

    wanted = [e for e in events if e.event_type in (GROUP_MEMBER_SELECTED, GROUP_FAILOVER)]
    if not wanted:
        return {}

    parsed = {}
    channel_ids = set()
    for e in wanted:
        try:
            extra = json.loads(e.extra_data) if e.extra_data else {}
        except (ValueError, TypeError):
            extra = {}
        parsed[e.id] = extra
        for key in ('channel_id', 'to_channel_id', 'from_channel_id'):
            if extra.get(key) is not None:
                channel_ids.add(extra[key])

    if not channel_ids:
        return {}
    channels = {c.id: c for c in (Channel.query
                                   .options(joinedload(Channel.account))
                                   .filter(Channel.id.in_(channel_ids)).all())}

    links = {}
    for e in wanted:
        extra = parsed[e.id]
        rows = []
        if e.event_type == GROUP_MEMBER_SELECTED:
            ch = channels.get(extra.get('channel_id'))
            if ch:
                rows.append({'role': 'selected', 'channel': ch, 'account': ch.account})
        else:  # GROUP_FAILOVER
            from_ch = channels.get(extra.get('from_channel_id'))
            to_ch = channels.get(extra.get('to_channel_id'))
            if from_ch:
                rows.append({'role': 'from', 'channel': from_ch, 'account': from_ch.account})
            if to_ch:
                rows.append({'role': 'to', 'channel': to_ch, 'account': to_ch.account})
        if rows:
            links[e.id] = rows
    return links


class UserPref(db.Model):
    """Server-side per-user UI preferences (DESIGN.md 3.11: column setup and
    similar UI config persist server-side, never localStorage). Single-user
    app, so the key alone identifies a pref; value is a JSON blob."""
    __tablename__ = 'user_prefs'

    key   = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)


#: RecordingSegment.excluded_reason - what came back was the provider's finite "channel
#: offline" placeholder clip, not the channel (app/proc_utils.py::classify_placeholder_segment).
SEGMENT_EXCLUDED_PLACEHOLDER = 'PROVIDER_PLACEHOLDER'


class RecordingSegment(db.Model):
    __tablename__ = 'recording_segments'

    id               = db.Column(db.Integer, primary_key=True)
    recording_id     = db.Column(db.Integer, db.ForeignKey('recordings.id'), nullable=False, index=True)
    # Which member channel actually captured this segment. Recording.channel_id only ever
    # holds whichever member is CURRENT, which changes mid-recording under group failover -
    # this is what lets the segments table show each one's own channel. Null on segments
    # from before this column existed and never backfilled to a channel (dev/changelog/536-
    # adjacent work); always set going forward by _launch_segment.
    channel_id       = db.Column(db.Integer, db.ForeignKey('channels.id'))
    segment_number   = db.Column(db.Integer, nullable=False)
    file_path        = db.Column(db.String(1024), nullable=False)
    started_at       = db.Column(db.DateTime, nullable=False)
    ended_at         = db.Column(db.DateTime)
    # STOP_TIME_REACHED | STALL_KILLED | PROCESS_EXITED | SEGMENT_DURATION_EXPIRED | ERROR
    # | MANUAL_CANCEL | MANUAL_PAUSE | MANUAL_STOP | SERVICE_RESTART | RECORDING_HANDOFF
    # | ACCOUNT_BLOCKED (the user blocked its account, dev/changelog/1151)
    # | CHANNEL_SWITCHED (the user picked another member, dev/changelog/1254)
    # | VIDEO_STOPPED | SLOW_DELIVERY_KILLED | REPLAY_LOOP_KILLED
    # STALL_KILLED and PROCESS_EXITED are both "the feed died, we restarted", kept apart
    # because only the first one is us doing the killing (dev/changelog/431). VIDEO_STOPPED
    # is a restart of a feed that had NOT died - its audio was still arriving - and is never
    # counted as a stall (dev/changelog/1210).
    exit_reason      = db.Column(db.String(64))
    bytes_recorded   = db.Column(db.Integer)
    stall_count      = db.Column(db.Integer, default=0)
    ffmpeg_exit_code = db.Column(db.Integer)
    # Who carried it (DESIGN-provider-lineups.md 6.1, dev/changelog/2028): the subscription the
    # stream was opened through (its login's home account, else the channel row's account), the
    # login its seat was on, and that login's name and the `name[:port]` it went out on as they
    # were at the time, never a username, a password or a URL. NULL on a row from before the
    # stamp and on one whose stamp could not be read. `counted_on_lineup_id` is written only by
    # the conversion of a curated-list account into a lineup, on rows with no carrier.
    carrier_account_id   = db.Column(db.Integer)
    login_id             = db.Column(db.Integer)
    login_name           = db.Column(db.String(100))
    host                 = db.Column(db.String(255))
    counted_on_lineup_id = db.Column(db.Integer)
    # Capture-time stream format (light ffprobe run by the watchdog once the
    # segment has data) - describes the ORIGINAL capture, never the converted
    # output (DESIGN.md section 5). Null on pre-existing rows and on segments
    # that never produced enough data to probe.
    probe_resolution     = db.Column(db.String(32))   # e.g. "1920x1080"
    probe_fps            = db.Column(db.Float)
    probe_audio_codec    = db.Column(db.String(64))   # e.g. "aac"
    probe_audio_channels = db.Column(db.Integer)
    # Format profile of the same single ffprobe call above, so this costs no extra probe
    # (dev/changelog/330). Mirrors the ChannelTest quality-profile columns; informational
    # only, NEVER blended into health_score or failover ranking. These describe the
    # ORIGINAL capture, which is why they are worth keeping even when the recording is
    # later re-encoded to something else (Recording.recorded_* holds that output profile).
    # NULL means "we could not tell", and must stay distinguishable from a real value -
    # the watchdog probes a segment that is still GROWING, so a field absent from a partial
    # .ts header is left NULL rather than guessed. No bits-per-pixel-frame here for the
    # same reason: it needs a bitrate, and format-level bit_rate is unreliable mid-capture.
    probe_video_codec        = db.Column(db.String(32))  # ffprobe codec_name, e.g. "h264", "hevc"
    probe_pix_fmt            = db.Column(db.String(32))  # raw ffprobe value, e.g. "yuv420p10le"
    probe_bit_depth          = db.Column(db.Integer)     # parsed from pix_fmt (8/10/12)
    probe_chroma_subsampling = db.Column(db.String(8))   # "420" | "422" | "444", parsed from pix_fmt
    probe_interlaced         = db.Column(db.Boolean)     # field_order != progressive; NULL = unknown
    probe_coded_resolution   = db.Column(db.String(32))  # coded_width x coded_height, only when != resolution
    probe_is_vfr             = db.Column(db.Boolean)     # r_frame_rate vs avg_frame_rate mismatch; NULL = undetermined
    probed_at            = db.Column(db.DateTime)
    # A second, later reading of the same two fields off the segment's TAIL, taken once
    # the segment that sets the recording's format pin has run a while (app/watchdog.py).
    # The opening probe reads the first two megabytes, and a provider in trouble can
    # serve a minute of a lower format before settling (dev/changelog/1201); a pin taken
    # from that minute would steer every failover to the lower format for the whole run.
    # The opening columns above keep answering "what did this segment open at" - the
    # RECORDING_FORMAT_CHANGED events and the Segments table read them - and these answer
    # "what did it settle at", which is what recorder.recording_format_pin() prefers
    # (dev/changelog/1308). NULL = not re-read (the segment ended first, or it is not the
    # pin's segment), never "the same".
    probe_settled_resolution = db.Column(db.String(32))
    probe_settled_fps        = db.Column(db.Float)
    probe_settled_at         = db.Column(db.DateTime)
    # How many seconds of content this segment's finished file actually holds, ffprobed
    # once at concat time (app/concatenator.py) rather than by the watchdog: the watchdog
    # sees a file that is still growing, so its duration would be whatever had arrived by
    # then. Compare it against the segment's own wall clock (ended_at - started_at) to see
    # a feed that delivered faster or slower than real time - a provider that replays its
    # buffer on reconnect opens every replacement segment with content the previous one
    # already had, so content exceeds wall clock (dev/changelog/942).
    # NULL means unknown and never zero: segments captured before this column existed are
    # not backfilled, because the only other source is a regex over a truncated stderr tail
    # and one column holding two measurement methods of differing precision is two answers
    # to one question.
    content_duration_seconds = db.Column(db.Float)
    # bytes_recorded/span far below the recording's own average bitrate - a timeline-clean
    # segment (frames present, evenly spaced) that is nonetheless a blank/slate screen.
    # app/postprocessor.py::_detect_near_empty_segments. NULL = not evaluated (predates this
    # detector, or gather_health_data was off), never a false "not near-empty".
    near_empty           = db.Column(db.Boolean)
    # Why this segment was kept out of the final file, or NULL for the normal case of a
    # segment that was joined. Deliberately NOT folded into exit_reason, which answers a
    # different question and stays true alongside it: a discarded placeholder really did end
    # with PROCESS_EXITED (one flag, one meaning). The row survives with its file path,
    # bytes and diagnostics intact - excluding beats deleting, because the discard has to be
    # explainable six weeks later from the recording's own detail page.
    excluded_reason      = db.Column(db.String(64))
    # How many times ffmpeg dropped the connection and opened a new one inside this segment,
    # without the segment ending - counted over its whole stderr spool when it closes
    # (recorder.record_segment_diagnostics). A column because the recording page's Stats
    # card and the Recordings list's health tooltip show the recording's total, and a count
    # that lived only in a DIAGNOSTICS detail string left the list calling a segment that
    # reconnected eight times a clean capture (dev/changelog/1306). NULL = closed before
    # this was recorded; 0 = closed and never reconnected. reconnects_truncated says the
    # count is a floor: the scan stopped at its byte limit (proc_utils.STDERR_SCAN_MAX_BYTES).
    reconnect_count      = db.Column(db.Integer)
    reconnects_truncated = db.Column(db.Boolean)

    channel = db.relationship('Channel')

    @property
    def excluded(self) -> bool:
        """Was this segment kept out of the final file? The one spelling of that test, so a
        consumer never re-derives it from the reason string."""
        return self.excluded_reason is not None


# ── Account Models ────────────────────────────────────────────────────────────

# Account columns that carry provider credentials, enumerated once so the support bundle
# (app/support_bundle.py) and any future export iterate this constant rather than a
# hand-typed field list (DESIGN-secrets.md §4.3) - a new secret field on Account must be
# added here in the same change that introduces it.
SECRET_ACCOUNT_FIELDS = ('username', 'password', 'base_url', 'm3u_url', 'epg_url')


class Account(db.Model):
    """Base account: an IPTV provider connection, synced for channels + EPG.

    Single-table inheritance - M3uAccount and XtreamAccount add type-specific
    fields on top of this table, discriminated by account_type.
    """
    __tablename__ = 'accounts'
    # A deleted account's id is never re-issued (migration 107, dev/changelog/1373).
    __table_args__ = {'sqlite_autoincrement': True}

    id                = db.Column(db.Integer, primary_key=True)
    name              = db.Column(db.String(255), nullable=False)
    # account_type: 'm3u' (default) | 'xtream'
    account_type      = db.Column(db.String(32), nullable=False, default='m3u',
                                 server_default=db.text("'m3u'"))
    # M3U account fields
    m3u_url           = db.Column(db.String(2048))
    epg_url           = db.Column(db.String(2048))
    # Xtream account fields
    base_url          = db.Column(db.String(2048), nullable=False, default='')
    username          = db.Column(db.String(255), nullable=False, default='')
    password          = db.Column(db.String(255), nullable=False, default='')
    # UNSYNCED | SYNCING | OK | ERROR
    status            = db.Column(db.String(32), nullable=False, default=ACCOUNT_STATUS_UNSYNCED)
    last_sync_at      = db.Column(db.DateTime)   # naive UTC
    next_sync_at      = db.Column(db.DateTime)   # naive UTC
    last_error        = db.Column(db.Text)
    channel_count     = db.Column(db.Integer, default=0)
    epg_entry_count   = db.Column(db.Integer, default=0)
    # How many of channel_count are currently hidden (app/channel_hiding.py). Refreshed
    # only by channel_hiding.refresh_hidden_channel_counts() - called from recompute()
    # itself, so it moves in the same unit as Channel.hidden - plus the missing-channel
    # sweep, which deletes hidden rows without going through recompute() at all.
    hidden_channel_count = db.Column(db.Integer, default=0, server_default=db.text('0'))
    # How many of channel_count's stream URLs were built by ChannelBin rather than
    # supplied by the provider (DESIGN-live-vod.md §4.3). 0 for M3U accounts, which
    # always get real URLs from their playlist. Backs the /accounts "Constructed URLs"
    # badge; refreshed every sync alongside channel_count/epg_entry_count.
    constructed_stream_url_count = db.Column(db.Integer, default=0, server_default=db.text('0'))
    color             = db.Column(db.String(32), nullable=False, default=DEFAULT_COLOR)
    # None = use the global sync.url_normalization default; otherwise one of
    # accounts.NORM_* ('disabled' / 'mpegts' / 'mpegts_live' / 'hls').
    # Was a Boolean before _m014; legacy True/False rows are coerced by
    # accounts.coerce_normalization_mode, so read it through resolve_normalization_mode()
    # rather than testing it directly.
    url_normalization   = db.Column(db.String(16))
    # None = use global sync.sync_interval_hours; integer = per-account override
    sync_interval_hours = db.Column(db.Integer, nullable=True)
    # False = never auto-sync this account
    sync_enabled        = db.Column(db.Boolean, nullable=False, default=True,
                                    server_default=db.text('1'))
    # None = use global accounts.default_max_connections; integer = per-account override.
    # Shared cap on concurrent outbound connections to this provider across both
    # recordings and channel tests (see app/connection_limits.py). Account sync does
    # NOT count against this - it uses its own separate lock (app/accounts.py _sync_locks).
    max_connections      = db.Column(db.Integer, nullable=True)
    # The rest of this block is captured from the Xtream auth response's `user_info`/
    # `server_info` blocks (dev/changelog/534) - always None for M3U accounts, which have
    # no such response. Populated going forward only, refreshed every successful sync;
    # never backfilled for syncs that ran before this existed.
    provider_status       = db.Column(db.String(32))    # user_info.status, e.g. "Active"
    provider_exp_date     = db.Column(db.DateTime)       # user_info.exp_date, epoch -> naive UTC
    #: The person's: the day this IPTV subscription ends, in the display timezone, used in
    #: place of the provider's date while set (a reseller that reports a wrong date or none,
    #: an M3U account, which reports nothing). Never written by a sync (participation-switch
    #: rule); read only through account_expiry.account_end() (dev/changelog/2240).
    exp_date_override     = db.Column(db.Date)
    provider_is_trial     = db.Column(db.Boolean)        # user_info.is_trial
    provider_max_connections     = db.Column(db.Integer)  # user_info.max_connections
    # A snapshot of user_info.active_cons as of the last sync - not live.
    provider_active_connections  = db.Column(db.Integer)
    provider_allowed_output_formats = db.Column(db.String(255))  # comma-joined; display only,
    # never a rule for building stream URLs (DESIGN-live-vod.md §4.3).
    provider_stream_origin = db.Column(db.String(255))   # stream_origin_from_server_info() result
    # The host most of this account's stream URLs are on, as account_links.current_host()
    # counts it: stamped by every successful sync and moved by a host swap. The Hosts card
    # reads it instead of counting every URL per page view (dev/changelog/1176). It is
    # where the STREAMS are, which is often not base_url's host. None = no channels yet.
    stream_host = db.Column(db.String(255))
    # False = use the global debug.xtream_debug_mode flag only; True = the Fetch & Dump /
    # Sync from dump troubleshooting tools are also enabled for THIS account regardless of
    # the global flag (dev/changelog/547). Meaningless for M3U accounts (no such tooling
    # exists for them) but not type-restricted at the column level.
    xtream_debug_override = db.Column(db.Boolean, nullable=False, default=False,
                                      server_default=db.text('0'))
    #: The provider the user put this account on (DESIGN-account-providers.md §6,
    #: dev/changelog/1170): "these accounts reach the same backend". NULL = on none, which is
    #: every account until the user says otherwise. Written only by app/account_links.py.
    provider_id       = db.Column(db.Integer, db.ForeignKey('providers.id'))
    #: On a provider, whether this account's EPG source order is the provider's (EPG_ORDER_FOLLOW)
    #: or its own (EPG_ORDER_OWN); NULL while it is on none (DESIGN-epg-sources.md §15.3). The
    #: user's answer: written only by epg_sources.set_epg_order_mode(), and once set no sync,
    #: sweep or migration moves it (dev/changelog/1721).
    epg_order_mode    = db.Column(db.String(8))
    #: For an account on no provider that owns a lineup: Provider.show_outside_lineups for
    #: its own channels. One writer, provider_lineups.set_switch() (dev/changelog/2046).
    show_outside_lineups = db.Column(db.Boolean, nullable=False, default=False,
                                     server_default=db.text('0'))
    #: Created by "Try it with example channels" (app/examples.py, dev/changelog/1281) and
    #: nothing else: Delete the examples deletes exactly the accounts carrying it. Never set
    #: on an account the user added, and never derived from the name or the URL.
    is_example        = db.Column(db.Boolean, nullable=False, default=False,
                                  server_default=db.text('0'))
    created_at        = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at        = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    channels  = db.relationship('Channel', backref='account', lazy=True,
                                cascade='all, delete-orphan')
    sync_logs = db.relationship('AccountSyncLog', backref='account', lazy=True,
                                cascade='all, delete-orphan')

    __mapper_args__ = {
        'polymorphic_on': account_type,
        'polymorphic_identity': 'account',
    }


# Looks unused, but the polymorphic mapper requires a mapped subclass for every
# account_type discriminator value - removing it breaks loading of m3u rows.
class M3uAccount(Account):
    __mapper_args__ = {'polymorphic_identity': 'm3u'}


class XtreamAccount(Account):
    __mapper_args__ = {'polymorphic_identity': 'xtream'}


class AccountBlock(db.Model):
    """A stretch of time during which ChannelBin keeps off an account - so a TV can watch
    live on it while ChannelBin records from the others (app/account_blocks.py,
    dev/changelog/1151).

    Two shapes, and exactly one of them per row. A block set on a recording carries
    `recording_id` and NO times of its own: its window is that recording's, read live, so
    moving, extending, stopping or cancelling the recording carries the block with it and
    there is no copy to drift. A block set on the account carries `start_time`/`stop_time`
    and no recording; a NULL `stop_time` there means no end - the block holds until the
    user unblocks it (dev/changelog/1667).

    A user's answer to a judgment call, written only by the explicit user action
    (CLAUDE.md, participation-switch rule): nothing derives it and nothing clears it early
    on the user's behalf. It simply stops mattering once its window has passed.
    """
    __tablename__ = 'account_blocks'

    id           = db.Column(db.Integer, primary_key=True)
    account_id   = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False, index=True)
    recording_id = db.Column(db.Integer, db.ForeignKey('recordings.id'), nullable=True, index=True)
    start_time   = db.Column(db.DateTime)   # naive UTC; set only when recording_id is NULL
    stop_time    = db.Column(db.DateTime)   # naive UTC; NULL with no recording = no end
    #: How many of the account's connection slots the block takes. NULL = every slot.
    slots        = db.Column(db.Integer)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class LoginBlock(db.Model):
    """A stretch of time during which ChannelBin keeps off one login, so a TV can watch on it
    while ChannelBin streams through the account's other logins (app/account_blocks.py,
    dev/changelog/1672).

    Keyed by the login, not by an account: a login shared by two accounts on a provider is
    one seat pool, so a block on it reaches every account holding it. `stop_time` NULL means
    no end - the block holds until the user unblocks it, as an account block's may
    (dev/changelog/1667). A user's answer to a judgment call, written only by the explicit
    user action (CLAUDE.md, participation-switch rule); it goes with its login when the
    login is deleted.
    """
    __tablename__ = 'login_blocks'

    id         = db.Column(db.Integer, primary_key=True)
    login_id   = db.Column(db.Integer, db.ForeignKey('logins.id'), nullable=False, index=True)
    start_time = db.Column(db.DateTime, nullable=False)   # naive UTC
    stop_time  = db.Column(db.DateTime)                    # naive UTC; NULL = no end
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class Provider(db.Model):
    """The user's label for a backend that several accounts reach (DESIGN-account-providers.md
    §6, dev/changelog/1170): the same stream id is the same channel on every account on it,
    and two accounts on it may share a login row. The app never creates one, never puts an
    account on one and never removes an account from one - only app/account_links.py, from
    the explicit user action (CLAUDE.md, participation-switch rule)."""
    __tablename__ = 'providers'

    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(100), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                           onupdate=datetime.utcnow)
    # A person's two answers about what its lists hold once it has a lineup
    # (DESIGN-provider-lineups.md 5.3, 4.2). One writer, provider_lineups.set_switch(), which
    # logs each change; no sync, sweep or migration moves either.
    show_outside_lineups = db.Column(db.Boolean, nullable=False, default=False,
                                     server_default=db.text('0'))
    show_uncarried       = db.Column(db.Boolean, nullable=False, default=False,
                                     server_default=db.text('0'))


class ProviderChannel(db.Model):
    """One stream, stored with an id that never changes (DESIGN-provider-lineups.md 3.2,
    dev/changelog/2029). It is the duplicate fold given a stable name: the channel rows that
    share a fold key are its carriers and name it in `Channel.provider_channel_id`.

    A derived table with one writer, app/provider_channels.py, run inside
    duplicate_streams.recompute(). Never written by a route, a sync or a person.

    * `key_kind` 'id': an account on a provider and an id in the URL. The stream IS
      (`provider_id`, `stream_key`), which the partial unique index holds to one row.
    * `key_kind` 'url': everything else. `provider_id` and `stream_key` are NULL and the
      stream is known by the rows that name it, since a host roll rewrites the URL itself.
    * `merged_into_id`: this channel became part of another (a provider join, or two URLs
      that became one). Kept only while something points at it; every reader of an id
      follows the link through provider_channels.resolve().
    * `lead_channel_id`: the carrier the fold keeps (`is_duplicate_loser` false), NULL with
      no carrier. `carried`: some carrier is still in its account's feed.
    * `last_carried_at`: when `carried` last changed, or the row's creation.
    * `on_output`: a person's switch, the one column here that is not derived. False keeps
      the channel's own guide row off the IPTV output while it stays in the TV Guide.
      Written only by app/output_feed.py::set_on_output(), never by the fold, and never
      derived from or read as `Channel.in_guide` (dev/changelog/2036).
    * `epg_source_id`: DERIVED, the source this channel's guide starts with, the one whose
      listings are in epg_entries for it; NULL = no source covers it. Written only by
      app/epg_sources.py and rewritten by any import (DESIGN-epg-sources.md 5,
      dev/changelog/2039).
    * `epg_source_override_id`: a person's answer, the source they chose for this channel
      (DESIGN-epg-sources.md 6.2). One writer, epg_sources.set_source_override(); it counts
      only while an account that carries the channel reads that source and is never cleared
      for not counting.
    * `guide_resolve_owed`: a merge folded another channel's guide into this one and its
      first source has not been re-decided since. Set inside the fold's recompute and
      cleared by epg_sources.settle_owed_guides() once the re-resolve has committed, so a
      run that stops in between still owes it (dev/changelog/2039).
    * `guide_resolve_asks`: how many times that has been asked for, ever. Raised with every
      set of `guide_resolve_owed`, so the clear can leave a mark that was set again while
      the re-resolve it is clearing for was running (dev/changelog/2335).
    """
    __tablename__ = 'provider_channels'
    __table_args__ = (
        # Partial, so it holds no NULL: a URL-keyed stream has no key to be unique on.
        db.Index('uq_provider_channels_key', 'provider_id', 'stream_key', unique=True,
                 sqlite_where=db.text("key_kind = 'id'")),
        db.Index('ix_provider_channels_lead', 'lead_channel_id'),
        db.Index('ix_provider_channels_merged', 'merged_into_id',
                 sqlite_where=db.text('merged_into_id IS NOT NULL')),
        # Every import and re-resolve counts channels per source on it.
        db.Index('ix_provider_channels_epg_source', 'epg_source_id'),
        # AUTOINCREMENT: an id is never issued to a second stream, whatever was deleted.
        {'sqlite_autoincrement': True},
    )

    id              = db.Column(db.Integer, primary_key=True)
    provider_id     = db.Column(db.Integer)
    key_kind        = db.Column(db.String(8), nullable=False)
    stream_key      = db.Column(db.Text)
    merged_into_id  = db.Column(db.Integer)
    lead_channel_id = db.Column(db.Integer)
    carried         = db.Column(db.Boolean, nullable=False, default=False,
                                server_default=db.text('0'))
    first_seen_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_carried_at = db.Column(db.DateTime)
    on_output       = db.Column(db.Boolean, nullable=False, default=True,
                                server_default=db.text('1'))
    epg_source_id   = db.Column(db.Integer)
    # epg-override-write-ok: the column definition
    epg_source_override_id = db.Column(db.Integer)
    guide_resolve_owed = db.Column(db.Boolean, nullable=False, default=False,
                                   server_default=db.text('0'))
    guide_resolve_asks = db.Column(db.Integer, nullable=False, default=0,
                                   server_default=db.text('0'))
    # ── A person's answers about the channel (app/channel_answers.py, dev/changelog/2042) ──
    #
    # The authority for each: one answer per stream, whichever account's row it was given
    # on. Written only by channel_answers.store() and the fold's hook beside it, which also
    # keep the copy every carrier row holds in the column of the same name (CHANNEL_ANSWERS).
    #
    # The manual health adjustment and the hide override are NOT here: both can be given for
    # one account's copy alone (the stop-using dialog's "Only on <account>"), so they are
    # answers about a carrier row and stay on it.
    notes            = db.Column(db.Text)
    default_profile_id = db.Column(db.Integer)
    pace_realtime    = db.Column(db.Boolean)
    test_enabled     = db.Column(db.Boolean, nullable=False, default=True,
                                 server_default=db.text('1'))
    # "This channel is its own guide row", and where the row sits in the ordering space
    # channels and groups share (dev/changelog/2043). The row is drawn as the lead carrier;
    # guide_sort_order means something only while in_guide is set.
    in_guide         = db.Column(db.Boolean, nullable=False, default=False,
                                 server_default=db.text('0'))
    guide_sort_order = db.Column(db.Integer, nullable=False, default=0,
                                 server_default=db.text('0'))
    # ── The stream's score (app/health_score.py, dev/changelog/2042) ───────────────
    #
    # Blended from the SCOPE_STREAM observations made on any carrier and from nothing else:
    # what is known about the stream whichever account reads it. A carrier row's own
    # Channel.health_score counts these and that account's own observations, and is what
    # ranks one account's row against another's. Written only by
    # health_score.blend_observation() and health_recompute's replay.
    health_score               = db.Column(db.Float)
    health_score_sample_count  = db.Column(db.Integer, nullable=False, default=0,
                                           server_default=db.text('0'))
    health_score_updated_at    = db.Column(db.DateTime)
    # ── What the lineups say (app/provider_lineups.py::place(), dev/changelog/2046) ──
    #
    # DERIVED, written only by the placement. `listed`: some enabled lineup of the channel's
    # owner has an entry for it, hidden or not. `name` / `logo_url` / `named_by_lineup_id`:
    # from the first enabled lineup in the listing order with an entry for it that is not
    # hidden, its earliest in the file; all NULL when no lineup names it, and a reader then
    # shows the lead carrier's own.
    name               = db.Column(db.String(512))
    logo_url           = db.Column(db.String(2048))
    named_by_lineup_id = db.Column(db.Integer)
    listed             = db.Column(db.Boolean, nullable=False, default=False,
                                   server_default=db.text('0'))


# Channel.lineup_place: where the enabled lineups of a channel's owner put it. A branch on
# it names all three.
LINEUP_PLACE_NONE   = 0   # no enabled lineup lists it: "outside the lineups" where one exists
LINEUP_PLACE_NAMED  = 1   # a lineup lists it with an entry that is not hidden, and names it
LINEUP_PLACE_HIDDEN = 2   # lineups list it only through entries a hide rule or a person hid

LINEUP_REFRESH_OK      = 'OK'
LINEUP_REFRESH_FAILED  = 'FAILED'    # the fetch or the parse raised; old entries kept
LINEUP_REFRESH_REFUSED = 'REFUSED'   # empty, or under half of what it held; old entries kept

LISTING_ORDER_LINEUP    = 'lineup'
LISTING_ORDER_OWN_LISTS = 'own_lists'   # the slot the subscriptions' own lists fill


class ProviderLineup(db.Model):
    """A curated channel list, owned by a provider or by one account that is on none
    (DESIGN-provider-lineups.md 3.3, dev/changelog/2046). It names, orders and categorizes
    its owner's channels and is never something a stream is opened on: the host and login in
    its file are not stored. Read the owner through provider_lineups.owner_of(), never one
    column alone. Written only by app/provider_lineups.py.

    The four counts are DERIVED by the placement: `entry_count` lines held, `carried_count`
    streams some subscription lists now, `uncarried_count` streams none does, `no_id_count`
    lines whose URL carries no stream id."""
    __tablename__ = 'provider_lineups'
    __table_args__ = (
        db.CheckConstraint('(owner_account_id IS NULL) != (owner_provider_id IS NULL)',
                           name='ck_provider_lineups_one_owner'),
        {'sqlite_autoincrement': True},
    )

    id                = db.Column(db.Integer, primary_key=True)
    name              = db.Column(db.String(255), nullable=False)
    owner_provider_id = db.Column(db.Integer, index=True)
    owner_account_id  = db.Column(db.Integer, index=True)
    # Secret in full, like Account.m3u_url: render through mask_url_path().
    url               = db.Column(db.String(2048), nullable=False)
    # The guide that goes with this list: an entry's guide id is its channel's key in this
    # one source (epg_sources.unit_candidates()). NULL = it came with none.
    epg_source_id     = db.Column(db.Integer)
    refresh_interval_hours = db.Column(db.Integer, nullable=False, default=24,
                                       server_default=db.text('24'))
    # A person's switch; one writer, provider_lineups.set_enabled().
    enabled           = db.Column(db.Boolean, nullable=False, default=True,
                                  server_default=db.text('1'))
    last_refresh_at   = db.Column(db.DateTime)   # naive UTC, moved forward only
    last_success_at   = db.Column(db.DateTime)
    last_status       = db.Column(db.String(16))  # LINEUP_REFRESH_*, NULL = never refreshed
    # The two an EPG source has, for the same reason (EpgSource.refresh_started_at).
    refresh_started_at = db.Column(db.DateTime)
    cut_off_in_row    = db.Column(db.Integer, nullable=False, default=0,
                                  server_default=db.text('0'))
    last_error        = db.Column(db.Text)        # masked
    entry_count       = db.Column(db.Integer, nullable=False, default=0,
                                  server_default=db.text('0'))
    carried_count     = db.Column(db.Integer, nullable=False, default=0,
                                  server_default=db.text('0'))
    uncarried_count   = db.Column(db.Integer, nullable=False, default=0,
                                  server_default=db.text('0'))
    no_id_count       = db.Column(db.Integer, nullable=False, default=0,
                                  server_default=db.text('0'))
    created_at        = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at        = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                                  onupdate=datetime.utcnow)


#: LineupConversion.phase: what the conversion does NEXT, in order. A phase is written in the
#: same commit as the work of the one before it, so it is the record of what is left to do and
#: nothing infers it from what the database looks like.
LINEUP_CONVERSION_WAITING  = 'waiting'    # registered; nothing has changed yet
LINEUP_CONVERSION_USAGE    = 'usage'      # the lineup and its entries are made
LINEUP_CONVERSION_GUIDE    = 'guide'      # its past usage is the lineup's
LINEUP_CONVERSION_DELETE   = 'delete'     # its guide is the provider's
LINEUP_CONVERSION_REPORT   = 'report'     # the account and its rows are gone
LINEUP_CONVERSION_DONE     = 'done'
LINEUP_CONVERSION_OFF      = 'called_off'  # it stopped being a list before anything changed
#: In the order they run.
LINEUP_CONVERSION_PHASES = (LINEUP_CONVERSION_WAITING, LINEUP_CONVERSION_USAGE,
                            LINEUP_CONVERSION_GUIDE, LINEUP_CONVERSION_DELETE,
                            LINEUP_CONVERSION_REPORT)
LINEUP_CONVERSION_ENDED = (LINEUP_CONVERSION_DONE, LINEUP_CONVERSION_OFF)

LINEUP_CONVERSION_BY_UPGRADE = 'upgrade'
LINEUP_CONVERSION_BY_PERSON  = 'person'


class LogoFile(db.Model):
    """One logo address ChannelBin fetched for a page or an IPTV player and kept
    (dev/changelog/2232): a lineup's logo for a channel, or a channel's own that the logo
    cache job does not keep. One row and one file per address, however many channels share
    it. Written only by app/logo_cache.py, and only while `recording.logo_cache.enabled`.

    `file_name` is the file in the logos folder, NULL when the last fetch failed: the
    address is then not asked again until `tried_at` is a day old, so a dead logo host is
    not asked on every view. A row goes when no channel and no lineup gives the address
    any more (logo_cache.forget_unused())."""
    __tablename__ = 'logo_files'

    id        = db.Column(db.Integer, primary_key=True)
    url       = db.Column(db.String(2048), nullable=False, unique=True)
    file_name = db.Column(db.String(64))
    tried_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class LineupConversion(db.Model):
    """An account that is really a curated list becoming a lineup (DESIGN-provider-lineups.md
    9, dev/changelog/2053): the obligation, the phase reached and the report. Written only by
    app/lineup_conversion.py. The row outlives the account it names, and goes with the lineup.

    `account_id` has no foreign key and is unique: an account id is never issued twice, so a
    finished row goes on saying which lineup that account became, which is what lets the usage
    ledger be rebuilt and give the same answer."""
    __tablename__ = 'lineup_conversions'
    __table_args__ = ({'sqlite_autoincrement': True},)

    id           = db.Column(db.Integer, primary_key=True)
    account_id   = db.Column(db.Integer, nullable=False, unique=True)
    account_name = db.Column(db.String(255), nullable=False)
    provider_id  = db.Column(db.Integer, nullable=False)
    lineup_id    = db.Column(db.Integer, index=True)    # NULL until the lineup is made
    started_by   = db.Column(db.String(16), nullable=False)   # LINEUP_CONVERSION_BY_*
    phase        = db.Column(db.String(16), nullable=False)   # LINEUP_CONVERSION_*
    waiting_on   = db.Column(db.Text)    # what it is waiting for right now, in words
    last_error   = db.Column(db.Text)    # why the last attempt stopped
    # JSON: {'before': what the report compares with, 'lines': [{'text', 'names'}, ...]}
    report       = db.Column(db.Text)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at   = db.Column(db.DateTime)
    finished_at  = db.Column(db.DateTime)


class ProviderLineupEntry(db.Model):
    """One line of a lineup's file (DESIGN-provider-lineups.md 3.3). Written by the
    lineup's refresh and the placement and by nothing else; the one answer a person gives
    about an entry is `hidden_override` (provider_lineups.set_entry_hidden_override()).

    * `file_id`: the file's own id for the line (CUID) when it has one; with it an entry
      keeps its identity across refreshes, and without it the identity is the stream, the
      category and the name.
    * `stream_key`: the stream id from the line's URL, NULL when the URL has none. The rest
      of the URL is dropped at the refresh.
    * `provider_channel_id`, `carried`: DERIVED by the placement. The channel the entry
      names inside its lineup's owner, NULL while nothing can be keyed on it; and whether a
      subscription listed that stream at the last placement (NULL = not placed yet).
    * `from_channel_id`: the `channels` row an entry was made from when an account was
      turned into a lineup; NULL for an entry read from a file.
    * `tags`: JSON, every attribute on the line this table has no column for, raw."""
    __tablename__ = 'provider_lineup_entries'
    __table_args__ = (
        db.Index('ix_provider_lineup_entries_lineup', 'lineup_id', 'position'),
        db.Index('ix_provider_lineup_entries_channel', 'provider_channel_id'),
        {'sqlite_autoincrement': True},
    )

    id              = db.Column(db.Integer, primary_key=True)
    lineup_id       = db.Column(db.Integer, nullable=False)
    file_id         = db.Column(db.Text)
    from_channel_id = db.Column(db.Integer)
    position        = db.Column(db.Integer, nullable=False)
    stream_key      = db.Column(db.Text)
    provider_channel_id = db.Column(db.Integer)
    carried         = db.Column(db.Boolean)
    name            = db.Column(db.String(512), nullable=False)
    category        = db.Column(db.String(255))
    logo_url        = db.Column(db.String(2048))
    guide_id        = db.Column(db.String(255))
    tags            = db.Column(db.Text)
    hidden          = db.Column(db.Boolean, nullable=False, default=False,
                                server_default=db.text('0'))
    hidden_reason   = db.Column(db.String(32))   # channel_hiding.HIDE_REASONS
    hidden_override = db.Column(db.Boolean)
    first_seen_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_seen_at    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class ProviderListingOrder(db.Model):
    """The order in which an owner's lineups name its channels, with one slot,
    LISTING_ORDER_OWN_LISTS, for what its subscriptions list themselves
    (DESIGN-provider-lineups.md 5.1). A person's answer: written only by
    app/provider_lineups.py, from an add, a delete or a move."""
    __tablename__ = 'provider_listing_order'
    __table_args__ = (
        db.CheckConstraint('(account_id IS NULL) != (provider_id IS NULL)',
                           name='ck_provider_listing_order_one_owner'),
        db.Index('uq_provider_listing_order_lineup', 'lineup_id', unique=True,
                 sqlite_where=db.text('lineup_id IS NOT NULL')),
        db.Index('ix_provider_listing_order_provider', 'provider_id', 'position'),
        db.Index('ix_provider_listing_order_account', 'account_id', 'position'),
    )

    id          = db.Column(db.Integer, primary_key=True)
    provider_id = db.Column(db.Integer)
    account_id  = db.Column(db.Integer)
    position    = db.Column(db.Integer, nullable=False)
    entry       = db.Column(db.String(16), nullable=False)    # LISTING_ORDER_*
    lineup_id   = db.Column(db.Integer)                        # NULL for the slot


class ProviderLineupEvent(db.Model):
    """What happened to a lineup, its owner's listing order or its switches: the activity
    a lineup's page shows (DESIGN-provider-lineups.md 3.3, 4.2). `kind` is one of
    provider_lineups.EVENT_KINDS; `extra_data` is JSON for what `detail` does not say. A
    lineup's rows go when the lineup is deleted, since they are only ever read by its id;
    the rest of an owner's go when the owner is deleted."""
    __tablename__ = 'provider_lineup_events'
    __table_args__ = (
        db.Index('ix_provider_lineup_events_lineup', 'lineup_id', 'created_at'),
    )

    id          = db.Column(db.Integer, primary_key=True)
    lineup_id   = db.Column(db.Integer)
    provider_id = db.Column(db.Integer)
    account_id  = db.Column(db.Integer)
    kind        = db.Column(db.String(32), nullable=False)
    detail      = db.Column(db.Text, nullable=False)
    extra_data  = db.Column(db.Text)
    created_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


#: The answers a person gives about a channel that are stored on its provider channel and
#: copied onto every carrier row, under one column name on both (app/channel_answers.py).
CHANNEL_ANSWERS = ('notes', 'default_profile_id', 'pace_realtime', 'test_enabled',
                   'in_guide', 'guide_sort_order')


class AccountHost(db.Model):
    """One of the host names an account's reseller handed out for the same server, listed
    by the user on the account page (app/account_links.py). Exactly one is active while the
    list is non-empty, and every stream URL on the account whose host is in the list carries
    the active one. An account with no rows behaves exactly as it did before this table
    existed: its URLs are left as the provider sent them.

    The list is the user's judgment and only `app/account_links.py` adds to or removes from
    it (CLAUDE.md, participation-switch rule). `is_active` and `activated_at` are state the
    app writes: which of the user's own declared equivalents is dialed right now, moved by a
    roll when the active host stops resolving, and never a choice the app makes about which
    hosts belong on the list. `last_resolved_at` / `last_resolve_error` are the DNS probe's
    stamps, display only.
    """
    __tablename__ = 'account_hosts'
    __table_args__ = (db.UniqueConstraint('account_id', 'host', name='uq_account_hosts_account_host'),)

    id                 = db.Column(db.Integer, primary_key=True)
    # No index of its own: the UNIQUE (account_id, host) index leads on account_id and
    # serves every lookup here.
    account_id         = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    #: `name[:port]` - the netloc of a stream URL, scheme-less, port kept when the URLs carry one.
    host               = db.Column(db.String(255), nullable=False)
    # server_default beside the Python default: migration 84's CREATE TABLE carries DEFAULT
    # 0, and a fresh build has to read the same (MigrationCreateTableParityTests).
    position           = db.Column(db.Integer, nullable=False, default=0,
                                   server_default=db.text('0'))
    is_active          = db.Column(db.Boolean, nullable=False, default=False,
                                   server_default=db.text('0'))
    #: When this host last became the active one through a roll or Make active; NULL on the
    #: host the list was seeded from, which has been active all along. Display only.
    activated_at       = db.Column(db.DateTime)   # naive UTC
    #: The DNS probe's last verdict: when it last resolved, and the resolver's error if the
    #: last attempt failed (NULL = resolved, or never checked).
    last_resolved_at   = db.Column(db.DateTime)   # naive UTC
    last_resolve_error = db.Column(db.String(255))
    created_at         = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    #: The user's switch (dev/changelog/1670): a host that is off is never the active one and
    #: no stream goes out on it. URLs on it are still rewritten onto the active host, which is
    #: what turning the playlist's own host off is for. Written only by
    #: account_links.set_host_enabled().
    enabled            = db.Column(db.Boolean, nullable=False, default=True,
                                   server_default=db.text('1'))
    #: True on the one row a sync listed because the playlist's stream URLs are on it - a fact
    #: the sync reads, never the user's judgment. The switch beside it stays the user's.
    from_playlist      = db.Column(db.Boolean, nullable=False, default=False,
                                   server_default=db.text('0'))
    #: When the user last moved `enabled` (dev/changelog/1671); NULL for a switch nobody has
    #: moved. Display only: the row's "Off since" and the account's Activity card.
    switched_at        = db.Column(db.DateTime)   # naive UTC



class HostCheck(db.Model):
    """One check of one listed host name (app/host_checks.py, dev/changelog/1674): what the
    lookup, the connect and the plain request found, and how long each took.

    Keyed by the host NAME, not by an `account_hosts` row: a name listed on two accounts is one
    server, checked once per run, and the two rows share its history. So there is no foreign
    key and nothing to tear down when a host is removed - the daily maintenance drops rows past
    `host_checks.KEEP_DAYS`. Written only by app/host_checks.py; the account pages read the
    newest row per name, and "answered N of M" counts the full checks.
    """
    __tablename__ = 'host_checks'
    __table_args__ = (db.Index('ix_host_checks_host_checked_at', 'host', 'checked_at'),)

    id          = db.Column(db.Integer, primary_key=True)
    #: `name[:port]`, exactly as AccountHost.host spells it.
    host        = db.Column(db.String(255), nullable=False)
    checked_at  = db.Column(db.DateTime, nullable=False)   # naive UTC, when the check finished
    kind        = db.Column(db.String(16), nullable=False)  # HOST_PROBE_LOOKUP | HOST_PROBE_FULL
    status      = db.Column(db.String(16), nullable=False)  # a HOST_CHECK_* value
    #: Milliseconds for each step that ran; NULL for a step that did not (an unresolved name
    #: has no connect, a refused port no answer).
    lookup_ms   = db.Column(db.Integer)
    connect_ms  = db.Column(db.Integer)
    answer_ms   = db.Column(db.Integer)
    http_status = db.Column(db.Integer)
    port        = db.Column(db.Integer)
    #: What went wrong, in the resolver's or the socket's words; NULL when it answered.
    error       = db.Column(db.String(255))
    #: A recording or other stream was using this host when its turn came, so it was not
    #: touched (principle 2: a check never risks a working capture). Such a row is no verdict:
    #: the reads skip it and the previous check stands. Rows before dev/changelog/1730
    #: carry status ANSWERS with this set; later ones carry HOST_CHECK_IN_USE.
    in_use      = db.Column(db.Boolean, nullable=False, default=False,
                            server_default=db.text('0'))
    #: Who asked: 'scheduled', or 'manual' for Check now / Check all / Check all hosts.
    trigger     = db.Column(db.String(16), nullable=False)


class Login(db.Model):
    """A username/password the backend accepts for an account, with its own seat count,
    listed by the user on the account page (app/account_links.py, dev/changelog/1169). A
    capture takes a seat on one login and is launched with that login's credentials in the
    stream URL; the account's own `username`/`password` stay what the sync talks to. An
    account with no login rows behaves exactly as it did before this table existed: one
    seat pool sized by `Account.max_connections`, URLs untouched.

    A row rather than a column because one account may hold two (a second credential from
    the reseller) and, later, two accounts on one provider may hold the same one. The list
    is the user's judgment and only `app/account_links.py` adds, edits or removes a row
    (CLAUDE.md, participation-switch rule). `last_refused_at` / `last_refused_detail` are
    state the app writes: the capture path's last credential refusal, read to skip the login
    for a while when another has a free seat.
    """
    __tablename__ = 'logins'
    # AUTOINCREMENT: a segment, a check and a play stretch keep the id of the login that
    # carried them, so a deleted login's id is never issued to a later one
    # (dev/changelog/2028).
    __table_args__ = (db.Index('uq_logins_playlist_account', 'playlist_account_id', unique=True),
                      {'sqlite_autoincrement': True})

    id                  = db.Column(db.Integer, primary_key=True)
    #: The user's label for the login ("main", "spare"); what alerts and the card call it. A
    #: login the sync listed from a playlist carries its username here.
    name                = db.Column(db.String(100), nullable=False)
    username            = db.Column(db.String(255), nullable=False)
    password            = db.Column(db.String(255), nullable=False)
    #: Seats on this login. NULL only on a login listed from a playlist
    #: (`playlist_account_id` set): its seats are that account's own Max connections, or the
    #: global default, read at the time - so the account form's field keeps its meaning and an
    #: account behaves exactly as it did before its playlist's login was listed
    #: (dev/changelog/1670). Resolved by account_links.login_seats_for_accounts() only.
    max_connections     = db.Column(db.Integer)
    last_refused_at     = db.Column(db.DateTime)   # naive UTC
    last_refused_detail = db.Column(db.String(255))
    #: The person's end date for this login, as Account.exp_date_override; set in the
    #: login's Edit dialog and written only by account_links.update_login().
    exp_date_override   = db.Column(db.Date)
    #: What the provider said about a login typed by hand, asked once per sync of its home
    #: account (accounts.read_login_subscriptions(), dev/changelog/2241). `provider_read_at`
    #: is the last time it was asked, `provider_read_error` why the last ask gave no answer
    #: (cleared by one that did); the date and status keep what the last good answer said.
    #: A login that is an Xtream account's own is never asked: that account's sync reads it.
    provider_exp_date   = db.Column(db.DateTime)   # naive UTC
    provider_status     = db.Column(db.String(32))
    provider_read_at    = db.Column(db.DateTime)   # naive UTC
    provider_read_error = db.Column(db.String(255))
    created_at          = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at          = db.Column(db.DateTime, nullable=False, default=datetime.utcnow,
                                    onupdate=datetime.utcnow)
    #: The account whose playlist's stream URLs carry this login's username and password,
    #: written by that account's sync (dev/changelog/1670). At most one per account. A fact the
    #: sync reads; the account's switch for it is `AccountLogin.enabled`.
    playlist_account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'))
    #: The subscription this login's usage is counted on (DESIGN-provider-lineups.md 6.1): the
    #: account it was first added to, since several may hold it. Set when the row is made and
    #: moved only when that account is deleted or gives the login up while another still
    #: holds it. Written only by app/account_links.py.
    home_account_id     = db.Column(db.Integer, db.ForeignKey('accounts.id'))


class AccountLogin(db.Model):
    """Which logins an account holds, in order. The order is the order seats are taken in
    (app/connection_limits.py walks it) and the order the Logins card shows."""
    __tablename__ = 'account_logins'

    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), primary_key=True)
    login_id   = db.Column(db.Integer, db.ForeignKey('logins.id'), primary_key=True)
    # server_default for the same reason AccountHost.position carries one (migration 85).
    position   = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    #: The user's switch for this login ON THIS ACCOUNT (dev/changelog/1670), so a shared login
    #: can be off on one holder only. A login that is off takes no new seat on the account.
    #: Written only by account_links.set_login_enabled() and the sync's first listing of a
    #: playlist's login (account_links.list_playlist_rows()).
    enabled    = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    #: When the user last moved `enabled` on this account (dev/changelog/1671); NULL for a
    #: switch nobody has moved. Display only, like AccountHost.switched_at.
    switched_at = db.Column(db.DateTime)   # naive UTC


class LoginHost(db.Model):
    """A host name of the reseller who sold one login (DESIGN-account-providers.md §14). A
    stream seated on a login that lists any is launched on that login's active host, on
    every account holding the login; a login with none uses the account's hosts, exactly as
    before this table existed. A table of its own rather than a `login_id` on
    `account_hosts`: `AccountHost.is_active` means "the host this account's stored URLs
    carry", and a login's host is never stored on a URL.

    The list is the user's and only `app/account_links.py` adds, removes or switches a row
    (CLAUDE.md, participation-switch rule); no migration writes one, and a sync does one
    thing: when the playlist's host changes, a row naming the old playlist host is renamed to
    the new one, or hands it the active role (`_follow_playlist_host()`, dev/changelog/2237).
    It never adds, removes or switches a row. `enabled` is per login, not per account holding
    it. `is_active` / `activated_at` are state the app
    writes (the roll, Make active, a switch handing the role on), at most one active per
    login, always one that is on unless every host on the login is off.
    """
    __tablename__ = 'login_hosts'
    __table_args__ = (db.UniqueConstraint('login_id', 'host', name='uq_login_hosts_login_host'),)

    id                 = db.Column(db.Integer, primary_key=True)
    # No index of its own: the UNIQUE (login_id, host) index leads on login_id.
    login_id           = db.Column(db.Integer, db.ForeignKey('logins.id'), nullable=False)
    #: `name[:port]`, spelled as AccountHost.host.
    host               = db.Column(db.String(255), nullable=False)
    position           = db.Column(db.Integer, nullable=False, default=0,
                                   server_default=db.text('0'))
    is_active          = db.Column(db.Boolean, nullable=False, default=False,
                                   server_default=db.text('0'))
    activated_at       = db.Column(db.DateTime)   # naive UTC, display only
    enabled            = db.Column(db.Boolean, nullable=False, default=True,
                                   server_default=db.text('1'))
    switched_at        = db.Column(db.DateTime)   # naive UTC, display only
    last_resolved_at   = db.Column(db.DateTime)   # naive UTC
    last_resolve_error = db.Column(db.String(255))
    created_at         = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


# ── Channel group format strategy ─────────────────────────────────────────────
#
# ChannelGroup.format_strategy - one standing setting deciding which format the group
# should be, NOT NULL so every reader is spared an `is None` branch
# (DESIGN-channel-groups-model.md 4.4). It writes the format lock; the lock then filters
# members at selection time and never mutates a stored participation choice.
#
# Only the four bucket-ranking strategies live in channel_groups.FORMAT_STRATEGIES - the
# other three are handled outside that engine.
#
# There is no "health check only" value. Whether a group is a recording source is a fact
# about its members - at least one has Recording on - and never a stored strategy that the
# switches could contradict (dev/changelog/1077, DESIGN-channel-groups-model.md 4.4). The
# strategy answers only "which format, once it records"; a group nobody has switched on
# for recording carries highest_score and records nothing.
GROUP_FORMAT_HIGHEST_SCORE     = 'highest_score'      # default; reference follows the healthiest member
GROUP_FORMAT_HIGHEST_BITRATE   = 'highest_bitrate'
GROUP_FORMAT_HIGHEST_RESOLUTION = 'highest_resolution'
GROUP_FORMAT_MOST_CHANNELS     = 'most_channels'
GROUP_FORMAT_BALANCED          = 'balanced'
GROUP_FORMAT_MANUAL            = 'manual'             # the lock is whatever the user pinned
GROUP_FORMAT_UNMANAGED         = 'unmanaged'          # no format management at all

GROUP_FORMAT_STRATEGIES = (
    GROUP_FORMAT_HIGHEST_SCORE,
    GROUP_FORMAT_HIGHEST_BITRATE,
    GROUP_FORMAT_HIGHEST_RESOLUTION,
    GROUP_FORMAT_MOST_CHANNELS,
    GROUP_FORMAT_BALANCED,
    GROUP_FORMAT_MANUAL,
    GROUP_FORMAT_UNMANAGED,
)

# ChannelGroup.muted_warnings - which of the group's warning banners the user has hidden
# (DESIGN-channel-groups-model.md 16.2). A banner is mutable when it describes a setup the
# user may have chosen deliberately, which includes leaving members off every recurring
# health check (dev/changelog/1048). The two that stay non-mutable describe a state nobody
# chose and no setting asked for - the strategy could not pick a format, and a guide row has
# nothing left to record from - so hiding either would hide the reason the group is not
# doing what it looks like it does.
# 'format' was the mixed-formats banner, retired in dev/changelog/2199: a stored mute of it is
# dropped on read like any kind outside the tuple, and its label stays for old timeline lines.
GROUP_WARNING_FORMAT     = 'format'
GROUP_WARNING_EPG        = 'epg'          # members carry different EPG ids (section 8)
GROUP_WARNING_OVERRIDE   = 'override'     # no member matches the lock, so it is bypassed (15.2)
GROUP_WARNING_UNMONITORED = 'unmonitored'  # no recurring health check covers these members

# Not a warning but the offer to move a set kept only to be tested to a channel collection
# (app/group_moves.py::offer, dev/changelog/2266), hidden by "Keep it here". Kept with these
# because it is the same answer: a person who does not want to be told this again on this page.
GROUP_WARNING_COLLECTION = 'collection'

GROUP_WARNING_KINDS = (GROUP_WARNING_EPG, GROUP_WARNING_OVERRIDE, GROUP_WARNING_UNMONITORED,
                       GROUP_WARNING_COLLECTION)


class ChannelGroup(db.Model):
    """User-defined group of channels (see app/channel_groups.py): duplicate feeds of one
    logical channel, appearing in the TV Guide as a single row. Recordings created from it
    resolve to the highest-scored recording-enabled member at record start and can fail
    over to other members mid-recording (app/watchdog.py).

    There is one kind of group (the TV Guide's own health check has none,
    app/check_owner.py). A group used only for health checking is one whose
    members are all recording-disabled - a configuration, not a separate type, and not
    a stored value either (DESIGN-channel-groups-model.md DECIDED 2, 4.4). Every
    group carries exactly one OnDemandTestJob (`check`), minted with it and deleted with
    it (dev/changelog/1077)."""
    __tablename__ = 'channel_groups'

    id               = db.Column(db.Integer, primary_key=True)
    name             = db.Column(db.String(255), nullable=False)
    #: Created by "Try it with example channels" (app/examples.py, dev/changelog/1281).
    #: A group holding a channel the user added is theirs by then: Delete the examples
    #: keeps it, clears this and says so on the group's timeline.
    is_example       = db.Column(db.Boolean, nullable=False, default=False,
                                 server_default=db.text('0'))
    in_guide         = db.Column(db.Boolean, nullable=False, default=False)
    # A person's switch: False keeps this guide row off the IPTV output while it stays in the
    # TV Guide. Nothing but app/output_feed.py::set_on_output writes it, and it is never
    # derived from in_guide or read as it (dev/changelog/1525). The feed id does not move.
    on_output        = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    # Shares the same numeric ordering space as Channel.guide_sort_order
    guide_sort_order = db.Column(db.Integer, default=0)
    created_at       = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at       = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # When this group and its health check are to be deleted, naive UTC; NULL is never. A
    # person's answer, set once and never moved by anything but a person: written only by
    # app/channel_groups.py::set_delete_at, and a group made from a game takes the game's end
    # as it stood then, not as the game later moves. The delete itself is
    # channel_groups.delete_due_groups(), which waits for a check or capture under way and
    # keeps a group a scheduled recording needs (dev/changelog/1839).
    delete_at        = db.Column(db.DateTime)

    # Group-as-a-whole lifetime health: total-churn quality of every group-backed recording
    # (all members combined), blended the same way as Channel.health_score - see
    # app/health_score.py::apply_recording_health_observation. Informational only; member
    # selection/failover still rank members by their individual effective_score.
    health_score               = db.Column(db.Float)     # None = not yet observed
    health_score_sample_count  = db.Column(db.Integer, nullable=False, default=0,
                                           server_default=db.text('0'))
    health_score_updated_at    = db.Column(db.DateTime)

    # Locked group format (Part C). Both NULL ⇒ reference is auto-derived from the best
    # member (today's behavior); both set ⇒ the group's format is pinned to this
    # resolution+fps. A partial pair (one set, one NULL) is treated as unlocked - always
    # set/clear the pair together; use locked_format_key/set_locked_format() below.
    format_resolution = db.Column(db.String(32))    # e.g. "1920x1080"
    format_fps        = db.Column(db.Integer)       # rounded int, e.g. 60
    # Which format this group should be, and therefore what writes the lock above. One of
    # GROUP_FORMAT_STRATEGIES; validate against that tuple server-side, never trust a
    # posted value. The lock filters members where they are chosen (guide row fill, record
    # start, failover) - it never writes ChannelGroupMember.recording_enabled, which is
    # user intent and is written only by a human (DESIGN-channel-groups-model.md 4.1).
    format_strategy   = db.Column(db.String(32), nullable=False,
                                  default=GROUP_FORMAT_HIGHEST_SCORE,
                                  server_default=db.text("'%s'" % GROUP_FORMAT_HIGHEST_SCORE))
    # Which warning banners the user has hidden for this group: a JSON list of
    # GROUP_WARNING_KINDS values, read and written through muted_warning_set /
    # set_muted_warnings below rather than directly.
    #
    # It lives on the group rather than in UserPref deliberately. The mute is a fact about
    # this group's setup, and a column dies with the row it belongs to - a UserPref keyed
    # on group id has to be deleted by hand in delete_group and in every other path that
    # can destroy a group, which is the teardown defect class CLAUDE.md already names.
    muted_warnings    = db.Column(db.Text)

    # The member whose listings fill this group's guide row, whatever member it records
    # from - a user's pin for a lead feed whose guide data is short or wrong. NULL means
    # automatic (the serving member). Display only: it never moves who records, fails over
    # or gets health-checked. Ignored while the channel is not a member, since a cascade can
    # take the membership away without asking. One writer,
    # app/channel_groups.py::set_guide_listings_member() (dev/changelog/1116). A member is a
    # provider channel, so the pin names one (dev/changelog/2039).
    # guide-listings-write-ok: the column definition
    guide_listings_provider_channel_id = db.Column(db.Integer)
    # Left in the table, read only by the upgrade's backfill: the pin as a channel row,
    # before migration 180.
    legacy_guide_listings_channel_id = db.Column('guide_listings_channel_id', db.Integer,
                                                 db.ForeignKey('channels.id'))

    # The recording profile the record modal pre-selects for a showing on this group's row,
    # over the serving member's own Channel.default_profile_id. NULL = no group default,
    # so the serving member's default (if any) still applies. A pre-selection only: the
    # modal can change it per recording. One writer,
    # app/channel_groups.py::set_default_profile() (dev/changelog/1117).
    # group-default-profile-write-ok: the column definition
    default_profile_id = db.Column(db.Integer, db.ForeignKey('recording_profiles.id'))

    # Provenance note only (dev/changelog/501), stamped once by
    # clone_group() and never updated afterward - deliberately NOT a live pairing
    # (see `paired`/`attached_checks` above for that). cloned_from_name is a snapshot
    # taken at clone time so the note still reads correctly if the source is later
    # renamed or deleted; cloned_from_group_id links to it only while it still exists
    # (the source has no back-reference and can be freely deleted, converted or
    # re-cloned itself).
    cloned_from_group_id = db.Column(db.Integer, db.ForeignKey('channel_groups.id'), nullable=True)
    cloned_from_name      = db.Column(db.String(255), nullable=True)

    # The one membership store (channel_group_members join table). Each row's
    # .channel eager-loads (joined) so iterating a group's memberships is one query,
    # not one-per-member (CLAUDE.md no-N+1 rule).
    memberships = db.relationship('ChannelGroupMember',
                                  backref=db.backref('group', lazy='joined'),
                                  lazy=True, order_by='ChannelGroupMember.position',
                                  cascade='all, delete-orphan')
    default_profile = db.relationship('RecordingProfile', foreign_keys=[default_profile_id],
                                      lazy='joined')
    # Deleting a group takes its events with it, per the teardown rule - they are
    # group-scoped and have nowhere else to belong.
    events      = db.relationship('ChannelGroupEvent', backref='group', lazy=True,
                                  order_by='ChannelGroupEvent.timestamp',
                                  cascade='all, delete-orphan')

    @property
    def locked_format_key(self):
        """The (resolution, fps) tuple when the group format is locked (both columns
        set), else None. A partial pair is treated as unlocked - matches format_key()'s
        tuple shape so it compares directly against member format keys."""
        if self.format_resolution and self.format_fps:
            return (self.format_resolution, int(self.format_fps))
        return None

    def set_locked_format(self, resolution, fps):
        """Lock the group format to (resolution, fps), or clear the lock when either is
        None/empty. Rejects a partial pair by clearing both - the lock is all-or-nothing."""
        if resolution and fps:
            self.format_resolution = resolution
            self.format_fps = int(fps)
        else:
            self.format_resolution = None
            self.format_fps = None

    def muted_warning_set(self):
        """The banner kinds hidden for this group, as a set of GROUP_WARNING_KINDS.

        Tolerant of a NULL, an empty string and anything that no longer parses: a warning
        surface that raises because a stored blob went bad would take the whole page with
        it, and the safe direction is showing a warning the user hid rather than hiding
        one they need. Unknown values are dropped rather than kept, so a kind that is
        later retired cannot resurrect itself."""
        if not self.muted_warnings:
            return set()
        try:
            stored = json.loads(self.muted_warnings)
        except (ValueError, TypeError):
            return set()
        if not isinstance(stored, list):
            return set()
        return {k for k in stored if k in GROUP_WARNING_KINDS}

    def set_muted_warnings(self, kinds):
        """Replace the hidden-banner set. Validates against GROUP_WARNING_KINDS and stores
        in a stable order, so an unchanged set never rewrites the column with a different
        string."""
        kept = [k for k in GROUP_WARNING_KINDS if k in set(kinds)]
        self.muted_warnings = json.dumps(kept) if kept else None


class Channel(db.Model):
    __tablename__ = 'channels'

    id               = db.Column(db.Integer, primary_key=True)
    # No index=True: uq_channel_account_stream below is (account_id, stream_id), and SQLite
    # seeks that index on account_id alone exactly as well - see RedundantPrefixIndexTests.
    account_id       = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    stream_id        = db.Column(db.Integer, nullable=False)
    name             = db.Column(db.String(512), nullable=False)
    logo_url         = db.Column(db.String(2048))
    # Local logo cache (app/logo_cache.py). logo_cache_path is the cached file's name
    # in the logos subfolder of recording.images_dir, NULL until fetched (or if the fetch
    # failed/wasn't an image). logo_cache_source_url is the logo_url the cache was last built/attempted
    # from - comparing it to the current logo_url is the only change-detection check, so
    # a provider that never changes its logo URL never gets re-fetched.
    logo_cache_path        = db.Column(db.String(255))
    logo_cache_source_url  = db.Column(db.String(2048))
    category_name    = db.Column(db.String(255))
    category_id      = db.Column(db.String(64))
    stream_url       = db.Column(db.String(2048), nullable=False)   # normalized recording URL
    raw_stream_url   = db.Column(db.String(2048))                   # original URL from M3U/API
    epg_channel_id   = db.Column(db.String(255), index=True)
    in_guide         = db.Column(db.Boolean, nullable=False, default=False)
    # No longer read or written: a channel's On the output switch is its provider channel's
    # (ProviderChannel.on_output, dev/changelog/2036), which the upgrade filled from this.
    # Kept because dropping it would rebuild the whole table for nothing.
    on_output        = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    guide_sort_order = db.Column(db.Integer, default=0)
    test_enabled     = db.Column(db.Boolean, nullable=False, default=True,
                                 server_default=db.text('1'))
    # ── The duplicate fold (app/duplicate_streams.py, dev/changelog/1172) ────
    #
    # Both are a derived cache written only by duplicate_streams, never by a route or a
    # human. duplicate_cluster_id is the lowest channel id among the channels that are the
    # same stream as this one (same provider + stream id for an account on a provider, same
    # stream_url otherwise), NULL when there is no other. is_duplicate_loser is True on
    # every member of a cluster except the copy the keep rule kept: the provider channel's
    # lead row, the one a search result and a showing stand on.
    duplicate_cluster_id = db.Column(db.Integer)
    is_duplicate_loser   = db.Column(db.Boolean, nullable=False, default=False,
                                     server_default=db.text('0'))
    # Which provider channel this row carries (ProviderChannel). Written only by
    # app/provider_channels.py in the fold's recompute; NULL only on a row a sync inserted
    # and the recompute has not reached yet (dev/changelog/2029).
    provider_channel_id  = db.Column(db.Integer)
    # Two facts about the row's provider channel, copied here so a list can leave rows out
    # on them without reading provider_channels per row (dev/changelog/2047). The provider
    # channel's own column is the authority; every row of a stream holds the same copy.
    # `lineup_place` is a LINEUP_PLACE_* word for what the placement wrote on the channel
    # (`listed`, and whether a lineup names it), written only by provider_lineups.place().
    # `stream_carried` is ProviderChannel.carried, written only by
    # provider_channels._write_facts(). Neither is Channel.hidden and neither is read as it.
    lineup_place         = db.Column(db.Integer, nullable=False, default=0,
                                     server_default=db.text('0'))
    stream_carried       = db.Column(db.Boolean, nullable=False, default=True,
                                     server_default=db.text('1'))
    # The name and first category a lineup shows the row's channel under, copied here so a
    # list can sort on what it draws without reading provider_channels per row
    # (dev/changelog/2228). Both NULL unless `lineup_place` is LINEUP_PLACE_NAMED and the
    # lineup's name is not empty; `lineup_category` is then '' for a channel its listings
    # put in no category. Written only by provider_lineups.place(). The name a list sorts
    # and draws is coalesce(lineup_name, name), spelled once in
    # channel_search.shown_name_expr() and, for a loaded row, in `shown_name` below.
    lineup_name          = db.Column(db.String(512))
    lineup_category      = db.Column(db.String(255))
    # The logo the lineup gives the channel (ProviderChannel.logo_url), copied the same way
    # so logo_cache.resolve_logo_url() gives any page the lineup's logo from the row it
    # already holds (dev/changelog/2231). NULL unless a lineup names the channel and gives
    # it a logo. Written only by provider_lineups.place().
    lineup_logo_url      = db.Column(db.String(2048))

    @property
    def shown_name(self) -> str:
        """The name a page draws this row under: its lineup's when one names its channel,
        else its own account's. A pure function of loaded columns, so a per-row loop may
        read it (dev/changelog/2231)."""
        return self.lineup_name or self.name

    @property
    def shown_category(self) -> str:
        """The category a page draws beside `shown_name`: the first its lineup lists it in
        when a lineup names it ('' when its listings give none), else its own account's.
        The loaded row's reading of channel_search.shown_category_expr()."""
        return (self.category_name if self.lineup_category is None
                else self.lineup_category) or ''

    @hybrid_property
    def is_duplicate_stream(self):
        """Is this channel the same stream as another one. The cluster column read as a
        yes/no - deliberately not a stored column of its own, so the two cannot disagree."""
        return self.duplicate_cluster_id is not None

    @is_duplicate_stream.expression
    def is_duplicate_stream(cls):
        return cls.duplicate_cluster_id.isnot(None)

    # Whether this channel's provider URL carries a <user>/<pass>/<numeric id> triplet for
    # URL normalization to rebuild from - app/accounts.py::url_is_normalizable() of
    # raw_stream_url, stamped in _upsert_channels alongside the URL it describes. Stored
    # rather than derived because the check is a Python regex over a 2KB string and the
    # channel search filters on it: deriving it needed a full-table fetch plus 136k regex
    # matches (~1.3s measured) per request, which is exactly the hidden-I/O shape CLAUDE.md
    # forbids. False means normalization deliberately left the URL untouched (usually an
    # Icecast radio mount or a placeholder, ~850 of 136k channels here).
    url_normalizable = db.Column(db.Boolean, nullable=False, default=True,
                                 server_default=db.text('1'))
    # The provider's stream id: the <numeric id> of that same triplet, from the same parse
    # in the same row write, so it is NULL exactly when url_normalizable is False. Text,
    # never cast, and never compared to stream_id, which is something else on M3U accounts
    # (DESIGN-account-providers.md §2, §7). The duplicate fold keys on it for accounts on a
    # provider (dev/changelog/1171).
    provider_stream_id = db.Column(db.Text)
    # Where the provider lists the stream: Xtream's `num`, else its place in the playlist.
    # Written by the sync's row loop and read only as the IPTV output's "In provider's order"
    # (DESIGN-output-feed.md 16.10, dev/changelog/1866). NULL until a sync has seen it.
    provider_position = db.Column(db.Integer)
    # Catch-up, as this account's last sync stated it (app/catchup.py, dev/changelog/2121):
    # True = the provider keeps an archive of past programs, False = the feed said it keeps
    # none, NULL = the feed said nothing either way. catchup_days is how many days back the
    # archive goes, NULL when the feed did not say. Written only by the sync's row loop.
    catchup      = db.Column(db.Boolean)
    catchup_days = db.Column(db.Integer)
    # ── Hiding (app/channel_hiding.py, dev/changelog/775) ─────────────────────
    #
    # hidden is the MATERIALIZED EFFECTIVE ANSWER and means exactly "do not offer this
    # channel", nothing else. It is the only one of these four any read site touches, it is
    # written only by channel_hiding.recompute(), and it must never come to also mean "the
    # user hid this" - that is hidden_override. Conflating the two is the shape of the
    # in_guide defect this file documents at length.
    #
    # Hiding decides where a channel is OFFERED and nothing more: it never stops a
    # recording, never removes a guide row, never touches group membership, and never
    # affects which member a group records from.
    #
    # Deliberately NOT indexed (migration 45 dropped the one migration 43 added). Every SQL
    # predicate here asks for the COMMON value - hidden = 0, "the channels you are offered" -
    # which no index can answer usefully, and filtering hidden rows was measured free without
    # one. An index costs a write on all 137,144 rows per upsert and per materialize, and on
    # simpler query shapes the planner will prefer it over ix_channels_lower_shown_name and lose
    # the ORDER BY (dev/changelog/781).
    hidden           = db.Column(db.Boolean, nullable=False, default=False,
                                 server_default=db.text('0'))
    # The human's own answer, and the only column here a person writes: NULL = follow the
    # rules, True = force-hidden whatever they say, False = force-shown whatever they say.
    # A user's answer to a judgment call, so the participation-switch rule applies - no
    # background job, sweep or reconcile pass may write it, and the one writer is
    # channel_hiding.set_hidden_override().
    hidden_override  = db.Column(db.Boolean)
    # Which source produced the current answer, for display - one of
    # channel_hiding.HIDE_REASONS. NULL when the channel is not hidden and nothing wanted
    # it hidden.
    hidden_reason    = db.Column(db.String(32))
    # A source said hide, but the channel is in the TV Guide or in a channel group and is
    # being kept visible until that clears. Guide/group membership DEFERS a hide, it never
    # refuses one: the intent is recorded and honored the moment the blocker goes away.
    hidden_deferred  = db.Column(db.Boolean, nullable=False, default=False,
                                 server_default=db.text('0'))
    notes            = db.Column(db.Text)
    # Whether recordings of this channel read the stream at real-time speed (ffmpeg -re):
    # NULL = follow ffmpeg.pace_realtime in Settings, True/False = this channel's own answer.
    # A user's answer to a judgment call, so the participation-switch rule applies. Nothing
    # else turns pacing on (dev/changelog/1423).
    pace_realtime    = db.Column(db.Boolean)
    # When the channel page's "Capture screenshot" last saved a frame (naive UTC). The file
    # is storage_dirs.manual_screenshot_path(); NULL means none has been taken. Not a health
    # observation and never read by the score (dev/changelog/1160).
    screenshot_captured_at = db.Column(db.DateTime)
    # Channel lifecycle tracking (DESIGN-sync-resilience.md §5): first_seen_at is set once
    # at row creation; last_seen_at is updated on every sync whose feed includes the
    # channel (both stamped in app/accounts.py::_upsert_channels, the one shared M3U/
    # Xtream choke point). Feeds the "missing from provider" / "new" derived display
    # states (never stored) - see app/accounts.py::channel_lifecycle_state().
    first_seen_at    = db.Column(db.DateTime)
    last_seen_at     = db.Column(db.DateTime, index=True)
    # ── Lifetime health score (decay-weighted, fed by both channel tests and
    # recordings - see app/health_score.py) ────────────────────────────────
    health_score               = db.Column(db.Float)     # None = not yet observed
    health_score_sample_count  = db.Column(db.Integer, nullable=False, default=0,
                                           server_default=db.text('0'))
    health_score_updated_at    = db.Column(db.DateTime)  # timestamp of the observation that produced the current score
    manual_health_adjustment   = db.Column(db.Integer, nullable=False, default=0,
                                           server_default=db.text('0'))  # bounded -100..+100
    manual_health_note         = db.Column(db.Text)
    # True while this row's score reads at least one SCOPE_STREAM observation, its own or a
    # copy's (app/health_score.py::blend_observation sets it on every copy as it blends one,
    # health_recompute._rewrite_from_ledger re-derives it). Its one reader is
    # duplicate_streams.recompute(), which asks "did a stream somebody has observed gain or
    # lose a copy" without scanning three tables of JSON for scopes (dev/changelog/1883).
    stream_observed = db.Column(db.Boolean, nullable=False, default=False,
                                server_default=db.text('0'))
    # Trailing count of consecutive FAILED ChannelTest rows (CANCELLED skipped, neither
    # extending nor resetting it - not the channel's fault, mirrors score_test_quality's
    # own CANCELLED exclusion), maintained by health_score.py::apply_test_health_observation.
    # A distinct signal from health_score on purpose (dev/changelog/478): the decay-weighted
    # blend can leave a channel with a good history above the failing band through
    # weeks of hard failures. Earns its own column per CLAUDE.md (sorted on in
    # channel_groups.rank_members, displayed via channel_failing_reason).
    consecutive_test_failures = db.Column(db.Integer, nullable=False, default=0,
                                          server_default=db.text('0'))
    # None = no default profile; guide record modal falls back to "None" selection for this channel
    default_profile_id = db.Column(db.Integer, db.ForeignKey('recording_profiles.id'), nullable=True)
    created_at       = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at       = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Moves only when a column the channels search index actually contains changes - ch_fts
    # covers name, stream_url, epg_channel_id and category_name, nothing else. The index's
    # staleness watermark reads MAX() of this (app/search_index.py::_SOURCE_WATERMARK_SQL),
    # so a write touching any OTHER column of this row must leave it alone.
    #
    # That is the entire reason it exists rather than reusing updated_at, which moves for a
    # health score from a channel test, an in_guide toggle, a default-profile change. None of
    # those change a token in ch_fts, but keying the watermark off updated_at would call the
    # index stale for every one of them - and nothing repairs staleness except a sync's own
    # rebuild, so a 3am channel test would degrade every search until the next sync hours
    # later (dev/changelog/674).
    #
    # NULL is a valid value and needs no backfill: it reads as "nothing the index covers has
    # changed since this column existed", and a watermark only ever has to match itself.
    #
    # **Any new writer of those four columns must stamp this.** Today that is
    # accounts.py::_upsert_channels and routes/accounts.py::_renormalize_chunk.
    search_text_updated_at = db.Column(db.DateTime, index=True)
    # Left in the table and read by nothing but the upgrade's backfill: a channel's first
    # source and a person's override are its provider channel's since migration 180
    # (ProviderChannel.epg_source_id / .epg_source_override_id, dev/changelog/2039). Named
    # apart from those so nothing reads a row's by habit; dropping them would rebuild
    # `channels`.
    legacy_epg_source_id = db.Column('epg_source_id', db.Integer,
                                     db.ForeignKey('epg_sources.id'), index=True)
    legacy_epg_source_override_id = db.Column('epg_source_override_id', db.Integer,
                                              db.ForeignKey('epg_sources.id'))

    default_profile =db.relationship('RecordingProfile', foreign_keys=[default_profile_id], lazy='joined')
    # The memberships of this row's provider channel, read-only: a member is the stream, so
    # every carrier of it answers with the same rows (dev/changelog/2032). Membership has no
    # bearing on this channel's own guide row: in_guide means "this channel is a guide row"
    # and nothing else (dev/changelog/751). The membership row's .group eager-loads (joined)
    # so iterating a channel's memberships is one query. Deleting a row deletes no member:
    # channel_groups.drop_members_without_carrier() is the delete paths' own step.
    group_memberships = db.relationship(
        'ChannelGroupMember',
        primaryjoin='Channel.provider_channel_id == foreign(ChannelGroupMember.provider_channel_id)',
        viewonly=True, lazy=True)
    tests       = db.relationship('ChannelTest', backref='channel', lazy=True,
                                  order_by='ChannelTest.test_started_at',
                                  cascade='all, delete-orphan')
    events      = db.relationship('ChannelEvent', backref='channel', lazy=True,
                                  order_by='ChannelEvent.timestamp',
                                  cascade='all, delete-orphan')
    # Cascaded like the two above rather than left to the database: foreign keys are OFF in
    # this app's SQLite, so a deleted channel leaves anything not cascaded here behind
    # (CLAUDE.md teardown rule). The cascade reaches only an ORM delete of the Channel (the
    # account delete). A query-level bulk delete skips it and deletes this table itself, as
    # routes/channels.py::missing_delete does; a deleted source row takes its exclusions
    # with it in detach_recording_references() and delete_tests_collecting_screenshots()
    # (dev/changelog/1129).
    health_exclusions = db.relationship('ChannelHealthExclusion', backref='channel',
                                        lazy=True, cascade='all, delete-orphan')
    # No relationship to the guide tables: listings, keys, stretches and agreements are the
    # provider channel's (dev/changelog/2039), so deleting one account's row deletes none of
    # them. They go with the last row of the stream, in epg_sources.forget_provider_channels(),
    # which every path that deletes rows calls.

    # Declared here as well as in migration 24, because a FRESH database never runs
    # migrations - run_migrations() stamps it at CURRENT_SCHEMA_VERSION and returns - so an
    # index that exists only in a migration is an index new installs silently do without
    # (the same gap EPGEntry.__table_args__ above documents, missed here until it was found
    # dev/changelog/695). Names/columns must match _m024_channel_search_support exactly, or
    # CREATE INDEX IF NOT EXISTS on a migrated DB silently no-ops against the wrong definition.
    __table_args__ = (
        db.UniqueConstraint('account_id', 'stream_id', name='uq_channel_account_stream'),
        db.Index('ix_channels_category_name', 'category_name'),
        # Two boolean-led indexes, kept because their queries seek the RARE value - which is
        # the whole distinction BooleanLeadingIndexTests exists to make. Measured on the
        # production database: in_guide=1 is 0.0 ms here against 171.4 ms without,
        # a duplicate flag=1 was 1.0 ms against 40.5 ms (that flag is now
        # ix_channels_duplicate_cluster_id below, sought on IS NOT NULL). Seeking the COMMON value of
        # either would cost ~139 ms against 0.2 ms, and no query does. That is what
        # ix_channels_hidden and ix_channels_test_enabled could not say for themselves, which
        # is why migration 45 dropped them (dev/changelog/781).
        db.Index('ix_channels_in_guide', 'in_guide'),
        db.Index('ix_channels_duplicate_cluster_id', 'duplicate_cluster_id'),
        # A provider channel's rows, and its lead among them (is_duplicate_loser false): the
        # Programs search shows a showing on its stream's lead row and asks whether any row
        # of the stream passes a filter, so both lookups start here. The two trailing columns
        # cover the lead and hidden tests; without them the landing count was 573 ms on a
        # copy of prod's channels against 274 ms (dev/changelog/2039).
        db.Index('ix_channels_provider_channel_lead', 'provider_channel_id',
                 'is_duplicate_loser', 'hidden'),
        # Partial, over the rare value of each: what the writers of the two copies read to
        # find a row whose copy is stale (dev/changelog/2047).
        db.Index('ix_channels_lineup_place', 'id', sqlite_where=db.text('lineup_place != 0')),
        db.Index('ix_channels_stream_not_carried', 'id',
                 sqlite_where=db.text('stream_carried = 0')),
        # Partial, over the rare value only: the few hundred rows of streams somebody has
        # observed, which duplicate_streams.recompute() reads around its whole-table write.
        db.Index('ix_channels_stream_observed', 'id', sqlite_where=db.text('stream_observed')),
        # The standing breakdown's covering index, and the one boolean-led index here that is
        # never SOUGHT - it is SCANNED end to end, which is a third case the rare-vs-common
        # rule above does not cover. `_standing_breakdown_compute()` buckets every channel
        # through one ordered CASE, so it reads a handful of narrow columns off all 137,283
        # rows of a 63 MB table and the scan, not the predicates, is the cost. Holding those
        # columns in a 1.8 MB index lets SQLite answer the whole statement without touching
        # the table: measured on a copy of the production database, 181.9 ms -> 99.7 ms on
        # the query alone and 219.5 ms -> 120.7 ms end to end over HTTP, with
        # `channels no-q rows` (which runs the same breakdown) 268.8 ms -> 168.8 ms - and no
        # decoy plan anywhere, since the default sort's own query got FASTER, not slower
        # (dev/changelog/834).
        #
        # The column list is not free-form: it must hold every `channels` column the
        # channel-side predicates in `channel_search.py::_standing_reject()` read, or the
        # index silently stops covering and the scan returns. StandingIndexCoverageTests
        # checks that rather than trusting this comment.
        #
        # The last three are what the lineup options and "hidden" read once an owner has a
        # lineup. Without them every Channels search with a lineup scanned the table: 127 ms
        # against 76 ms for `channels counts no-q` on a copy of prod's data with two
        # lineups, 139 against 85 for `channels no-q rows`. They cost a write that flips
        # one of them about 55 ms more per 58,000 rows (dev/changelog/2056).
        db.Index('ix_channels_standing', 'hidden', 'in_guide', 'url_normalizable',
                 'account_id', 'health_score', 'is_duplicate_loser', 'lineup_place',
                 'stream_carried', 'provider_channel_id'),
        # health_score, manual_health_adjustment together: the health band shown in the UI
        # is the *effective* score (health_score + manual_health_adjustment), so an index on
        # health_score alone would not cover the aggregate and SQLite would fall back to the
        # table (migration 24's own comment).
        db.Index('ix_channels_health', 'health_score', 'manual_health_adjustment'),
        # The Accounts list's "With EPG" count (account_stats.epg_match_counts) splits every
        # channel of every account by whether it has an EPG id. Without this that is a read
        # of every channel row; with it the count is answered from the index. Measured on a
        # copy of the production database (139k channels): 162 ms -> 23 ms, and the list
        # re-renders it every minute (dev/changelog/1029). A sync touches it only on the
        # rows it already rewrites, whose SET list includes epg_channel_id anyway.
        db.Index('ix_channels_account_epg', 'account_id', 'epg_channel_id'),
        # A replacement's candidates are every listed channel sharing an unlisted one's
        # provider stream id (channel_successors.proposals(), one IN query over a few hundred
        # ids); without this that is a read of every channel row per review
        # (dev/docs/DESIGN-channel-successors.md section 4).
        db.Index('ix_channels_provider_stream_id', 'provider_stream_id'),
        # The channel grain's DEFAULT sort key, so the landing page can walk this index and
        # stop at LIMIT 100 instead of pouring every surviving row into a temp B-tree:
        # measured 105.5ms -> 9.0ms on 138k channels (dev/changelog/699). The name sorted on
        # is the one a row is drawn under, its lineup's when one names it
        # (dev/changelog/2228). The expression must stay spelled as
        # channel_search.shown_name_expr() spells it - SQLite matches an expression index by
        # the expression, and `name COLLATE NOCASE` would silently not match at all.
        #
        # The write side is why this is affordable: `last_seen_at`, the one column every sync
        # stamps on every row, is not in it, so a steady-state re-sync does no index
        # maintenance here (0.63s vs 0.64s over 57,173 rows).
        db.Index('ix_channels_lower_shown_name',
                 db.func.lower(db.func.coalesce(lineup_name, name)), 'id'),
        # A key's donor lookup (epg_sources._key_donor()) finds the channels a provider gave
        # an id, case-folded: 23 ms a lookup over 137,000 channels without this, 0.1 ms with
        # it, which made accepting thousands of name matches take minutes rather than
        # seconds (dev/changelog/1718).
        db.Index('ix_channels_lower_epg_id', db.func.lower(epg_channel_id)),
    )


class ChannelGroupMember(db.Model):
    """Group membership (DESIGN-groups-unification.md): a provider channel may belong to
    any number of groups, no cap. Per-member state lives here, not on the channel - one
    stream can record in group A and not in group B.

    **A member is a provider channel, not one account's row of it** (`provider_channel_id`,
    DESIGN-provider-lineups.md 3.2, dev/changelog/2032). Every account's row of the stream
    is a way to reach it, chosen where a member is CHOSEN
    (channel_groups.stream_candidates()). `channel` is the row the member shows as: its
    provider channel's lead carrier, None while no account carries the stream. It is read
    only; nothing may test membership with it (channel_groups.is_member() does that).

    `channel_id` is that row's id, a read-only SQL expression (below the class).

    `provider_channel_id` is NULL only between migration 177 and its backfill
    (channel_groups.backfill_member_channels()); such a row is a member of nothing yet."""
    __tablename__ = 'channel_group_members'

    id         = db.Column(db.Integer, primary_key=True)
    # No index=True: uq_group_member below is (group_id, provider_channel_id), which
    # answers a group_id seek itself - see RedundantPrefixIndexTests.
    group_id   = db.Column(db.Integer, db.ForeignKey('channel_groups.id'), nullable=False)
    provider_channel_id = db.Column(db.Integer, index=True)
    # Order within the group. Ranking for selection is by effective score, not by this.
    position   = db.Column(db.Integer, nullable=False, default=0)
    # ── The two participation columns (DESIGN-channel-groups-model.md 4.2) ──
    #
    # Both are written by a human and by nothing else. No engine may set them: the
    # format lock filters at selection time instead, so a member that starts matching
    # again is eligible again with no re-enable machinery (4.1). A change to either
    # writes a GROUP_MEMBER_PARTICIPATION ChannelGroupEvent, which is why the one writer
    # is channel_groups.py::set_participation() - a route that assigned the column
    # itself moved a switch with no trace anywhere (dev/changelog/748).
    #
    # recording_enabled: eligible to serve the group's guide row, to be picked at record
    # start, and to be failed over to. Defaults False - a group is created as a health
    # check and promoted deliberately (14), so nothing records until a human says so.
    recording_enabled = db.Column(db.Boolean, nullable=False, default=False,
                                  server_default=db.text('0'))
    # test_enabled: included in this group's health check runs. Defaults True, the other
    # half of that same default.
    #
    # The name collision with Channel.test_enabled is deliberate and the two compose
    # rather than compete: the channel-wide switch is an off switch and it wins, this one
    # scopes participation to one group, and a run tests a member when BOTH are on. Code
    # reading either must be explicit about which object it is on.
    test_enabled      = db.Column(db.Boolean, nullable=False, default=True,
                                  server_default=db.text('1'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('group_id', 'provider_channel_id', name='uq_group_member'),
    )

    # Selectin, so iterating a group's memberships is one query more, not one per member.
    # Never 'joined': through the secondary table that is a nested LEFT JOIN
    # (provider_channels JOIN channels), which SQLite materializes by scanning every
    # provider channel - 450 ms on 183k of them for a 200-member load (dev/changelog/2055).
    channel = db.relationship(
        'Channel', secondary=ProviderChannel.__table__,
        primaryjoin=lambda: ChannelGroupMember.provider_channel_id == ProviderChannel.id,
        secondaryjoin=lambda: ProviderChannel.lead_channel_id == Channel.id,
        viewonly=True, uselist=False, lazy='selectin')
    # The accounts this group does not reach the channel through, a person's answers.
    account_offs = db.relationship(
        'ChannelGroupMemberAccountOff', backref='member', lazy='selectin',
        primaryjoin='ChannelGroupMember.id == foreign(ChannelGroupMemberAccountOff.member_id)',
        cascade='all, delete-orphan')

    def __init__(self, **kw):
        # `channel_id` and `channel` are read-only views of the provider channel's lead
        # carrier; SQLAlchemy would accept either here and store nothing.
        for name in ('channel_id', 'channel'):
            if name in kw:
                raise TypeError(f'ChannelGroupMember takes provider_channel_id, not {name}: '
                                'channel_groups.new_members() resolves a channel row')
        super().__init__(**kw)

    @property
    def off_account_ids(self) -> frozenset:
        return frozenset(o.account_id for o in self.account_offs)


# The id of the row a member shows as (`channel`): its provider channel's lead carrier, NULL
# while no account carries the stream. A read-only SQL expression, so a query may select it
# or join a member to that row through it. It is NOT how membership is asked: "is this row
# in a group" compares `provider_channel_id`, which is indexed and true of every carrier
# (channel_groups.is_member(), duplicate_streams.in_any_group_expr()).
ChannelGroupMember.channel_id = db.column_property(
    db.select(ProviderChannel.lead_channel_id)
    .where(ProviderChannel.id == ChannelGroupMember.provider_channel_id)
    .correlate_except(ProviderChannel).scalar_subquery())


class ChannelGroupMemberAccountOff(db.Model):
    """A person's answer that a group does not reach one of its channels through one
    account: the Recording switch of that account's line on the group page, turned off
    (dev/changelog/2032). Read where a member is CHOSEN
    (recording_copies.group_allows(), channel_groups.stream_candidates()); it never moves
    the member's own switches.

    Written only by channel_groups.set_account_off(), from the explicit user action
    (participation-switch rule). Deleted with its member, and with its account
    (channel_groups.forget_account())."""
    __tablename__ = 'channel_group_member_account_offs'

    id         = db.Column(db.Integer, primary_key=True)
    # No index=True: uq_group_member_account_off leads with it. No foreign key: migration
    # 177 renames the members table aside, and SQLite would repoint the key at the old one.
    member_id  = db.Column(db.Integer, nullable=False)
    account_id = db.Column(db.Integer, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('member_id', 'account_id', name='uq_group_member_account_off'),
    )


class ChannelGroupEvent(db.Model):
    """Group-scoped activity, merged into the group's Activity Timeline
    (DESIGN-channel-groups-model.md 4.5).

    channel_id is nullable because some facts are about the group as a whole (the lock
    moved) and some are about one membership (a checkbox changed); when set, the timeline
    renders it as the entry's source. See the GROUP_* event type constants above for what
    belongs here rather than on ChannelEvent."""
    __tablename__ = 'channel_group_events'

    id         = db.Column(db.Integer, primary_key=True)
    # No index=True on group_id: ix_channel_group_events_group_ts below leads with it,
    # and this table is only ever read newest-first per group - see
    # RedundantPrefixIndexTests.
    group_id   = db.Column(db.Integer, db.ForeignKey('channel_groups.id'), nullable=False)
    channel_id = db.Column(db.Integer, db.ForeignKey('channels.id'), nullable=True)
    timestamp  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    event_type = db.Column(db.String(64), nullable=False)
    detail     = db.Column(db.Text)
    extra_data = db.Column(db.Text)   # JSON blob

    __table_args__ = (
        db.Index('ix_channel_group_events_group_ts', 'group_id', 'timestamp'),
    )


class ChannelTest(db.Model):
    __tablename__ = 'channel_tests'

    id              = db.Column(db.Integer, primary_key=True)
    # No index=True: ix_channel_tests_channel_started below leads with channel_id, and every
    # read of this column wants the newest test first anyway - see RedundantPrefixIndexTests.
    channel_id      = db.Column(db.Integer, db.ForeignKey('channels.id'), nullable=False)
    job_id          = db.Column(db.Integer, db.ForeignKey('on_demand_test_jobs.id'),
                                nullable=True, index=True)   # NULL = guide test; set = on-demand
    # Set when this test was a pre-recording health check (DESIGN-prerecord-checks.md §3),
    # not a reuse of job_id (that means "belongs to an OnDemandTestJob").
    pre_check_recording_id = db.Column(db.Integer, db.ForeignKey('recordings.id'),
                                nullable=True, index=True)
    # The game whose health check ran this test (app/game_check.py, dev/changelog/1888): a
    # person's check of it, the automatic one, or a recording's own check of its game. No
    # foreign key: a game can be deleted before its tests, which stay the channel's history and
    # are then named "a game's health check". NULL for every other test, and for any before it.
    game_check_event_id = db.Column(db.Integer, nullable=True, index=True)
    # channel_tester.RunState.run_kind while it ran, which tells apart the tests that name no
    # check, game or recording (app/test_sources.py). NULL on a test from before it was kept.
    run_kind        = db.Column(db.String(16))
    test_started_at = db.Column(db.DateTime, nullable=False)   # naive UTC
    test_ended_at   = db.Column(db.DateTime)                   # naive UTC; null while in progress
    # COMPLETED | FAILED | CANCELLED - see TEST_STATUS_* above
    status          = db.Column(db.String(32), nullable=False, default=TEST_STATUS_FAILED)
    connected       = db.Column(db.Boolean)
    resolution      = db.Column(db.String(32))      # e.g. "1280x720"
    fps             = db.Column(db.Float)
    bitrate_kbps    = db.Column(db.Float)
    drop_count       = db.Column(db.Integer, default=0)
    duration_seconds = db.Column(db.Float)       # actual recorded clip length from ffprobe
    frame_count      = db.Column(db.Integer)     # actual frames captured (ffprobe -count_packets)
    frame_pct        = db.Column(db.Float)       # frame_count / (fps * duration_seconds) * 100
    connect_attempts = db.Column(db.Integer, default=1, server_default=db.text('1'))
    screenshot_path  = db.Column(db.String(1024))
    screenshot_pruned = db.Column(db.Boolean, nullable=False, default=False,
                                  server_default=db.text('0'))  # file deleted by retention policy
    audio_codec        = db.Column(db.String(64))
    audio_channels     = db.Column(db.Integer)
    audio_sample_rate  = db.Column(db.Integer)
    audio_bitrate_kbps = db.Column(db.Float)
    audio_language     = db.Column(db.String(32))
    # ── Stream quality profile (DESIGN-stream-quality-profile.md) ─────────────
    # v1 = informational only; NEVER blended into health_score or failover ranking.
    video_codec          = db.Column(db.String(32))   # ffprobe codec_name, e.g. "h264", "hevc"
    pix_fmt              = db.Column(db.String(32))    # raw ffprobe value, e.g. "yuv420p10le"
    bit_depth            = db.Column(db.Integer)       # parsed from pix_fmt (8/10/12)
    chroma_subsampling   = db.Column(db.String(8))     # "420" | "422" | "444", parsed from pix_fmt
    interlaced           = db.Column(db.Boolean)       # field_order != progressive; NULL = unknown
    coded_resolution     = db.Column(db.String(32))    # coded_width x coded_height, only when != resolution
    is_vfr               = db.Column(db.Boolean)       # r_frame_rate vs avg_frame_rate mismatch; NULL = undetermined
    bits_per_pixel_frame = db.Column(db.Float)         # bitrate_bps / (w*h*fps) - efficiency stat, not a verdict
    timeline_gap_count   = db.Column(db.Integer)       # from scan_video_timeline on the test clip
    timeline_gap_seconds = db.Column(db.Float)
    error_detail     = db.Column(db.Text)
    # Whose fact this test's result is, a SCOPE_* value written with quality_score
    # (app/stream_outcome.py::scope_of over the test's outcome). SCOPE_STREAM is read by every
    # copy's score; NULL is a test scored before scopes existed and is its own row's
    # (dev/docs/DESIGN-provider-streams.md 5.4: nothing is backfilled).
    scope                = db.Column(db.String(16))
    # The earlier test this one was run to settle: a health check's one more test, on another
    # account's copy, after a failure that could not be called the stream's
    # (app/stream_tests.py, dev/docs/DESIGN-provider-streams.md 4.3). NULL for any other test.
    # No foreign key: the test it names can be pruned first, and the pair is history then.
    confirms_test_id     = db.Column(db.Integer)
    # Who carried the test's stream, as RecordingSegment's five columns say it
    # (DESIGN-provider-lineups.md 6.1, dev/changelog/2028).
    carrier_account_id   = db.Column(db.Integer)
    login_id             = db.Column(db.Integer)
    login_name           = db.Column(db.String(100))
    host                 = db.Column(db.String(255))
    counted_on_lineup_id = db.Column(db.Integer)
    # A TEST_NOT_COUNTED_* reason when the test was kept out of the score, and for
    # OUTSIDE_GAME the game it was outside of (a sports_events id, no foreign key: the game is
    # pruned before the test). Read by health_recompute's ledger and streak, so a replay keeps
    # it out too (dev/changelog/2203, 2372). The game stays on a test that counts again because its
    # category stopped being an event one (event_channels.count_again()), so ask not_counted, never
    # this, whether a test counts.
    not_counted          = db.Column(db.String(16))
    not_counted_event_id = db.Column(db.Integer)
    quality_score        = db.Column(db.Integer)  # this test's own 0-100 health-score contribution, frozen at computation time
    lifetime_score_after = db.Column(db.Integer)  # snapshot of Channel.health_score immediately after this test was folded in
    quality_breakdown    = db.Column(db.Text)      # JSON: per-penalty math behind quality_score
    blend_breakdown      = db.Column(db.Text)      # JSON: decay/blend math behind lifetime_score_after
    # ── Multi-track detection (dev/changelog/565) ──────────────────────────────
    # video_codec/audio_codec above always describe track 0; these cover tracks beyond
    # that. Counts are columns (sortable/filterable); extra_tracks is JSON since a
    # per-track list can't be flattened into scalar columns - same shape as
    # quality_breakdown/blend_breakdown above.
    video_track_count    = db.Column(db.Integer)   # total video streams ffprobe found
    audio_track_count    = db.Column(db.Integer)   # total audio streams ffprobe found
    extra_tracks         = db.Column(db.Text)      # JSON: [{type, codec, language, ...}] for every track beyond the first of its type

    # AUTOINCREMENT: a health-score exclusion names a test by id, so a re-issued id would
    # hand a new test an old one's exclusion (dev/changelog/1129, migration 77).
    __table_args__ = (
        db.Index('ix_channel_tests_channel_started', 'channel_id', 'test_started_at'),
        {'sqlite_autoincrement': True},
    )


class ChannelEvent(db.Model):
    __tablename__ = 'channel_events'

    id         = db.Column(db.Integer, primary_key=True)
    # No index=True: ix_channel_events_channel_ts below leads with channel_id, and this
    # table is only ever read newest-first per channel - see RedundantPrefixIndexTests.
    channel_id = db.Column(db.Integer, db.ForeignKey('channels.id'), nullable=False)
    timestamp  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    event_type = db.Column(db.String(64), nullable=False)
    detail     = db.Column(db.Text)
    extra_data = db.Column(db.Text)   # JSON blob, e.g. {'old_adjustment': -10, 'new_adjustment': 20}
    # The subscription and login carrying the recording a failover left this channel on
    # (dev/changelog/2028), which the usage ledger counts the failover on. Written only on
    # account_stats.FAILOVER_EVENT_TYPES rows, from health_score.departure_carrier(); NULL on every
    # other event and on a failover from before the stamp.
    carrier_account_id = db.Column(db.Integer)
    login_id           = db.Column(db.Integer)
    # As on recording_segments: a failover with no carrier that was counted on a curated-list
    # account, which has since become this lineup (app/lineup_conversion.py).
    counted_on_lineup_id = db.Column(db.Integer)

    # AUTOINCREMENT for the same reason as ChannelTest: event-sourced health-score
    # exclusions name an event by id (dev/changelog/1129, migration 78).
    __table_args__ = (
        db.Index('ix_channel_events_channel_ts', 'channel_id', 'timestamp'),
        {'sqlite_autoincrement': True},
    )


class HealthRescorePending(db.Model):
    """A channel whose health score must be replayed because its stream gained or lost a copy
    that somebody has observed (dev/changelog/1883).

    The row IS the obligation: duplicate_streams.recompute() writes it in the same transaction
    that moves the cluster columns, and health_recompute.settle_stream_changes() deletes it in
    the commit that rewrites the score. A crash between the two leaves the row, and the next
    start replays it. No foreign key: a channel deleted in the gap is simply skipped."""
    __tablename__ = 'health_rescore_pending'

    channel_id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    queued_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class ChannelHealthExclusion(db.Model):
    """One observation the user has taken out of a channel's health score.

    `Channel.health_score` is a lossy exponential average, so an observation cannot be
    subtracted back out - undoing one is a replay of the rest (app/health_recompute.py).
    This table is what a replay reads to know which ones to skip.

    Exclusion rather than deletion is deliberate (dev/changelog/895): an observation may be
    a Recording, and destroying a recording to unwind its effect on a score would be a far
    larger act than the one the user asked for. Every excluded observation stays on the
    Activity Timeline, marked as not counted.

    (source_kind, source_id) addresses the row it came from - see health_recompute.py's
    SOURCE_* constants. The kind is part of the key because one Recording contributes two
    separately-excludable observations (its capture, and the post-process correction).
    """
    __tablename__ = 'channel_health_exclusions'

    id          = db.Column(db.Integer, primary_key=True)
    channel_id  = db.Column(db.Integer, db.ForeignKey('channels.id'), nullable=False)
    source_kind = db.Column(db.String(32), nullable=False)
    source_id   = db.Column(db.Integer, nullable=False)
    excluded_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    #: 'reset' or 'step_back' - which action excluded it, for the timeline's benefit - or
    #: 'past_cutoff': a recording's post-process check that landed after a replacement's accept,
    #: when the recording moved onto the new channel at the old one's delete
    #: (channel_successors.EXCLUDED_PAST_CUTOFF, dev/changelog/1794).
    action      = db.Column(db.String(16), nullable=False)

    __table_args__ = (
        # UNIQUE, not merely an index: excluding the same observation twice would make the
        # step-back count disagree with the replay, and every writer already checks first.
        db.UniqueConstraint('channel_id', 'source_kind', 'source_id',
                            name='uq_health_exclusion'),
    )


#: `ChannelReplacement.match_kind` - why the new channel was proposed for the old one
#: (dev/docs/DESIGN-channel-successors.md section 4). `picked` means nothing but the user
#: says the two are the same stream.
REPLACE_MATCH_STREAM_ID = 'stream_id'
REPLACE_MATCH_URL       = 'url'
REPLACE_MATCH_PICKED    = 'picked'
REPLACE_MATCH_KINDS = (REPLACE_MATCH_STREAM_ID, REPLACE_MATCH_URL, REPLACE_MATCH_PICKED)


class ChannelReplacement(db.Model):
    """One accepted replacement: the new channel took the old one's place
    (dev/docs/DESIGN-channel-successors.md section 5). Written only by
    app/channel_successors.py.

    "Replaced" is this one fact: a channel is replaced when it is the old_channel_id of a row
    here. It is not a lifecycle state, not a meaning of missing, and not is_duplicate_loser.
    The row outlives the old channel: a delete of the old row sets old_channel_id to NULL
    (channel_successors.before_channel_delete(), which also moves the history the new channel
    was counting), and old_name / old_account_name keep naming it. Channel ids are re-issued,
    so no path may delete a channel without that step.

    health_carried is the user's answer and stays live: the new channel's ledger reads the old
    one's observations up to accepted_at only while it is on (health_recompute.py)."""
    __tablename__ = 'channel_replacements'

    id               = db.Column(db.Integer, primary_key=True)
    # UNIQUE: one live replacement per old channel. SQLite lets any number of rows hold NULL,
    # which is every row whose old channel has been deleted.
    old_channel_id   = db.Column(db.Integer, db.ForeignKey('channels.id'), unique=True)
    new_channel_id   = db.Column(db.Integer, db.ForeignKey('channels.id'), nullable=False,
                                 index=True)
    accepted_at      = db.Column(db.DateTime, nullable=False)   # naive UTC
    match_kind       = db.Column(db.String(16), nullable=False)  # REPLACE_MATCH_*
    health_carried   = db.Column(db.Boolean, nullable=False, default=True)
    # JSON {piece: state}: channel_successors.CARRY_PIECES, each 'carried', 'kept_own' or
    # 'not_asked'. What both channel pages and the events read back.
    carried          = db.Column(db.Text)
    old_name         = db.Column(db.String(512), nullable=False)
    old_account_name = db.Column(db.String(255))


#: `ChannelHideRule.target` - what the pattern is matched against, and how.
HIDE_TARGET_CATEGORY_GLOB  = 'category_glob'
HIDE_TARGET_CATEGORY_EXACT = 'category_exact'
HIDE_TARGET_NAME_GLOB      = 'name_glob'
#: Not a pattern over a channel: `pattern` is a whole number, and the rule hides the lines of a
#: lineup whose stream that lineup lists under more different names than that
#: (app/lineup_headings.py). There is at most one, and it is for every lineup.
HIDE_TARGET_LINEUP_REPEAT  = 'lineup_repeat'

HIDE_TARGETS = (HIDE_TARGET_CATEGORY_GLOB, HIDE_TARGET_CATEGORY_EXACT, HIDE_TARGET_NAME_GLOB,
                HIDE_TARGET_LINEUP_REPEAT)


class ChannelHideRule(db.Model):
    """One blanket rule that takes channels out of the way - sources 1, 2 and 3 of the four
    that stack into `Channel.hidden` (app/channel_hiding.py, dev/docs/DESIGN-channel-hiding.md).

    Rules are DATA, not configuration: they carry per-row statistics and timestamps and are
    edited from the UI one at a time, which is the wrong shape for config.yaml's
    whole-file atomic replace. Nothing about them reaches `app/config.py`.

    `account_id` NULL means the rule is global - it applies to every account's channels.
    One nullable column rather than two lists, because "global" and "account 3 only" are the
    same question asked at different scopes, and most rules land per account: three of the
    four accounts here prefix their categories differently (`DE: `, `RO| `, `UK| `).

    Category rules match `Channel.category_name`, never `category_id`. Measured across four
    real accounts: `category_id` is populated on exactly one of them and empty on two of the
    three Xtream accounts, so the name is the only identifier present everywhere. The cost is
    that a provider renaming a category silently un-matches an exact pick.

    `match_count` / `deferred_count` / `counted_at` are a display cache refreshed by
    `channel_hiding.refresh_rule_stats()`, never the authority for what is hidden - that is
    `Channel.hidden`, and only `channel_hiding.recompute()` writes it. A NULL `counted_at`
    means the rule has never been counted, which is different from a count of zero.

    A `HIDE_TARGET_LINEUP_REPEAT` rule is none of those three sources: its `pattern` is a whole
    number, it hides lines of a lineup (`ProviderLineupEntry.hidden`) and never a channel, and
    the counts here stay NULL for it (app/lineup_headings.py, dev/changelog/2471).

    `account_counts` is the same cache split by account, as JSON text
    `{"<account id>": [matched, deferred]}` with an account it matches nothing on left out,
    so the Hide Channels page can say what a rule hides on the accounts a person picked
    (dev/changelog/1678). Written in the same pass as `match_count`, which is its sum; read
    it through `account_count_map()`. NULL means not counted by account yet.
    """
    __tablename__ = 'channel_hide_rules'

    id         = db.Column(db.Integer, primary_key=True)
    # No index=True: uq_hide_rule_scoped below leads with account_id, so a scoped lookup
    # seeks it (see RedundantPrefixIndexTests). The one shape it cannot answer - the global
    # list, WHERE account_id IS NULL - is a table this app measures in dozens of rows, so a
    # standalone index would cost a write on every rule edit to save nothing.
    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'))
    target     = db.Column(db.String(32), nullable=False)
    pattern    = db.Column(db.String(512), nullable=False)
    enabled    = db.Column(db.Boolean, nullable=False, default=True,
                           server_default=db.text('1'))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime)
    # Display cache - see the class docstring.
    match_count    = db.Column(db.Integer)
    deferred_count = db.Column(db.Integer)
    counted_at     = db.Column(db.DateTime)
    account_counts = db.Column(db.Text)

    def account_count_map(self):
        """`account_counts` parsed: {account id: (matched, deferred)}, or None when the rule
        has not been counted by account yet - which is not the same as matching nothing."""
        if self.account_counts is None:
            return None
        try:
            raw = json.loads(self.account_counts)
            return {int(k): (int(v[0]), int(v[1])) for k, v in raw.items()}
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            log.warning('Hide rule %s has unreadable account_counts %r', self.id,
                        self.account_counts)
            return None

    __table_args__ = (
        # Two PARTIAL indexes rather than one plain UNIQUE, because SQLite treats NULLs as
        # distinct: a single UNIQUE (account_id, target, pattern) would let two identical
        # GLOBAL rules coexist, since their account_id is NULL both times. Splitting on
        # account_id IS NULL gives both scopes a real uniqueness argument, which is what the
        # keyed-lookup rule asks for before anything builds a dict off the pair.
        db.Index('uq_hide_rule_scoped', 'account_id', 'target', 'pattern',
                 unique=True, sqlite_where=db.text('account_id IS NOT NULL')),
        db.Index('uq_hide_rule_global', 'target', 'pattern',
                 unique=True, sqlite_where=db.text('account_id IS NULL')),
    )


class OnDemandTestJob(db.Model):
    __tablename__ = 'on_demand_test_jobs'

    id                   = db.Column(db.Integer, primary_key=True)
    name                 = db.Column(db.String(512), nullable=False)
    # True on one job, the TV Guide's own health check, which belongs to the guide and to no
    # group or category (check_owner.OWNER_GUIDE). Its channels are worked out at run/display
    # time - one per guide row plus one per group with no schedule of its own, minus any
    # whose channel-wide test_enabled is off (channel_groups.guide_check_targets,
    # dev/changelog/752). It is never deleted and its channels are never managed directly.
    is_system            = db.Column(db.Boolean, nullable=False, default=False,
                                     server_default=db.text('0'))
    # See OD_JOB_STATUS_* above - compare against those, never a retyped literal.
    status               = db.Column(db.String(32), nullable=False,
                                     default=OD_JOB_STATUS_QUEUED)
    created_at           = db.Column(db.DateTime, default=datetime.utcnow)
    scheduled_start_time = db.Column(db.DateTime)   # naive UTC; next run when SCHEDULED (recurring or not)
    completed_at         = db.Column(db.DateTime)   # last-run time when recurring; terminal-run time otherwise
    recurring            = db.Column(db.Boolean, nullable=False, default=False,
                                     server_default=db.text('0'))
    recur_day            = db.Column(db.Integer)  # 0=every day, 1=Sun...7=Sat - same encoding as channel_testing.test_days
    recur_hour           = db.Column(db.Integer)  # 0-23
    recur_minute         = db.Column(db.Integer)  # 0-59
    recur_paused         = db.Column(db.Boolean, nullable=False, default=False,
                                     # recurring settings kept, but no active APScheduler job
                                     server_default=db.text('0'))
    status_before_schedule = db.Column(db.String(32))  # status to restore to on Remove schedule (QUEUED/COMPLETED/CANCELLED)
    # Maintenance window (app/check_window.py): dispatcher-owned instead of an exact
    # recur_hour:recur_minute CronTrigger. recur_hour/recur_minute stay populated when
    # this is True (not nulled) so toggling window mode off restores the previous time.
    recur_use_window    = db.Column(db.Boolean, nullable=False, default=False,
                                    server_default=db.text('0'))
    # Set only when a run finishes untruncated (never on a hard-stop). The due_jobs()
    # ordering key - a hard-stopped check keeps its stale value and floats to the front
    # of the next window instead of losing its turn twice.
    last_full_run_at    = db.Column(db.DateTime)
    # "Skip next run" for a window job, which has no APScheduler job to modify_job.
    window_skip_until   = db.Column(db.DateTime)
    # What the last run left out and why (channel_tester.skip_note()), None when it tested
    # everything it was asked to. Cleared when a run starts.
    last_run_note       = db.Column(db.Text)
    # What the run going now set out to test and when it began, as JSON, so a restart carries on
    # with the channels it had left (app/restart_resume.py, the only writer besides
    # scheduler.finalize_on_demand_job_status(), which clears it). NULL while nothing runs.
    run_state           = db.Column(db.Text)
    # Groups unification 3/4: the job's channel list IS its group's membership
    # (channel_group_members, ordered by position). NULL on the TV Guide's own check and on
    # a channel collection's. Exactly ONE job per
    # group, enforced by uq_on_demand_test_jobs_group below: a group's health check is a
    # schedule the group carries, never an object of its own, so it is minted with the
    # group (channel_groups.build_group_with_members) and dies with it (dev/changelog/1077).
    group_id             = db.Column(db.Integer, db.ForeignKey('channel_groups.id'))
    # The channel collection this check belongs to, in place of a group
    # (DESIGN-collections.md 8, dev/changelog/2260): at most one of group_id and collection_id
    # is set (neither on the TV Guide's own check), and one job per collection, enforced by
    # uq_on_demand_test_jobs_collection below, minted and deleted with the collection by
    # app/channel_collections.py. A category on the IPTV output has no check of its own: the
    # check is its collection's (dev/changelog/2262). No reader branches on the owner columns
    # itself: app/check_owner.py answers whose a job is and what it tests.
    collection_id        = db.Column(db.Integer, db.ForeignKey('channel_collections.id'))
    scheduler_job_id     = db.Column(db.String(255))            # APScheduler job ID if SCHEDULED
    profile_id           = db.Column(db.Integer, db.ForeignKey('health_check_profiles.id'))  # None = channel_testing.default_profile_id, else its numbers

    tests = db.relationship('ChannelTest', backref='job', lazy='dynamic',
                            foreign_keys='ChannelTest.job_id')
    profile = db.relationship('HealthCheckProfile', lazy='joined')
    # `group.check` is the one job; uselist=False is what the unique index above lets the
    # ORM promise (CLAUDE.md "keyed lookups need a uniqueness argument").
    group = db.relationship('ChannelGroup', lazy='joined',
                            backref=db.backref('check', uselist=False, lazy=True))

    # Declared here as well as in migration 71, because a fresh database never runs
    # migrations (see EPGEntry.__table_args__ for the same reasoning).
    __table_args__ = (
        db.Index('uq_on_demand_test_jobs_group', 'group_id', unique=True),
        db.Index('uq_on_demand_test_jobs_collection', 'collection_id', unique=True),
    )


class EPGEntry(db.Model):
    __tablename__ = 'epg_entries'

    id          = db.Column(db.Integer, primary_key=True)
    # The provider channel whose guide this listing is part of (dev/changelog/2039): one
    # guide per stream, whichever account's row plays it. A row reads it through
    # Channel.provider_channel_id.
    #
    # Its index is a strict prefix of ix_epg_entries_provider_channel_stop, and KEPT ANYWAY
    # - the one measured exception to RedundantPrefixIndexTests, which carries it in
    # _MEASURED_PREFIX_EXEMPTIONS rather than inferring it. Dropping it does not make SQLite
    # fall through to the wider index: the airing grain's group-dedup subquery needs
    # title/start_time/stop_time as well as the channel, so with only the wider index
    # available the planner builds an AUTOMATIC PARTIAL COVERING INDEX over epg_entries on
    # every query instead. The default airings page goes 0.098s to 2.914s on the production
    # database (dev/changelog/692, measured when the column was a channel row's id).
    provider_channel_id = db.Column(db.Integer, nullable=False, index=True)
    title       = db.Column(db.String(512), nullable=False)
    sub_title   = db.Column(db.String(512))
    description = db.Column(db.Text)
    # No index=True: ix_epg_entries_start_stop below is (start_time, stop_time). A standalone
    # start_time index is not merely redundant here, it is a decoy - see that index's comment.
    start_time  = db.Column(db.DateTime, nullable=False)               # naive UTC
    stop_time   = db.Column(db.DateTime, nullable=False, index=True)
    category    = db.Column(db.String(255))
    rating      = db.Column(db.String(64))
    # The XMLTV <live/> and <new/> elements, as the source's file marked this showing. NULL
    # on a row imported before the columns existed (dev/changelog/1454); an import always
    # writes one or the other. Separate from the raised "Live"/"New" marks some providers
    # put in the title text, which the tags find.
    is_live     = db.Column(db.Boolean)
    is_new      = db.Column(db.Boolean)
    # VIRTUAL generated column, not app-written - SQLite computes it from start_time/stop_time
    # on every read, so it can never disagree with them and the EPG sync path never touches it.
    # Backs the EPG Deep Search program-length filter (migration 36, dev/changelog/594).
    duration_minutes = db.Column(db.Integer, db.Computed(
        'CAST((julianday(stop_time) - julianday(start_time)) * 1440 AS INTEGER)',
        persisted=False))

    # Declared here as well as in their migrations, because a FRESH database never runs
    # migrations - run_migrations() stamps it at CURRENT_SCHEMA_VERSION and returns - so an
    # index that exists only in a migration is an index new installs silently do without.
    # ix_epg_entries_channel_stop was in exactly that state until 2026-07-31 (migration 17).
    __table_args__ = (
        # The account page's per-account EPG-match diagnostic
        # (accounts.py::_epg_match_counts, migration 17).
        db.Index('ix_epg_entries_provider_channel_stop', 'provider_channel_id', 'stop_time'),
        # The airing grain's first page: `stop_time > now ORDER BY start_time LIMIT n`. Both
        # columns in one index let SQLite skip the already-ended prefix off the index instead
        # of reading a table row per candidate - 1,716ms to 127ms on the production database
        # (migration 25, dev/changelog/414).
        #
        # This index is only reliably CHOSEN because migration 39 deleted the standalone
        # ix_epg_entries_start_time that used to sit beside it. While both existed, the
        # planner could be tipped onto the narrow one by an edit with no semantic content at
        # all - removing a duplicated ORDER BY term was enough - and the narrow index cannot
        # answer `stop_time` from the index, so every one of the ~1.16M already-ended
        # showings cost a table row fetch: 0.091s to 1.222s for 100 rows. Do not reintroduce
        # a standalone start_time index (dev/changelog/692).
        db.Index('ix_epg_entries_start_stop', 'start_time', 'stop_time'),
        # The program-length filter's index. Unindexed, a duration BETWEEN scan is a full
        # table scan (11.26s measured on 714,553 rows); indexed, SQLite plans it as a normal
        # b-tree range search (0.02s, 562x) - migration 36, dev/changelog/594.
        db.Index('ix_epg_entries_duration', 'duration_minutes'),
        # A refresh's delete scope and the per-source counts (DESIGN-epg-sources.md §4, §8.2).
        db.Index('ix_epg_entries_source', 'source_id', 'stop_time'),
    )

    # The source this row was imported from (app/epg_sources.py). Displayed and used as a
    # refresh's delete scope; never a filter a guide or search reader applies - a row is in
    # this table only because its source starts or continues the channel's guide
    # (DESIGN-epg-sources.md §4, §14). NULL only on rows imported before migration 72 on an
    # account that had no source.
    source_id   = db.Column(db.Integer, db.ForeignKey('epg_sources.id'))


# ── EPG sources (app/epg_sources.py, DESIGN-epg-sources.md) ──────────────────────────────
EPG_SOURCE_PROVIDER = 'provider'   # an Xtream account's xmltv.php, URL built at fetch time
EPG_SOURCE_URL      = 'url'        # any XMLTV URL, stored on the row
EPG_SOURCE_KINDS = (EPG_SOURCE_PROVIDER, EPG_SOURCE_URL)

EPG_STATUS_OK        = 'OK'
EPG_STATUS_FAILED    = 'FAILED'      # the fetch raised; old rows kept
EPG_STATUS_REFUSED   = 'REFUSED'     # the collapse guard refused; old rows kept
EPG_STATUS_TRUNCATED = 'TRUNCATED'   # the parse stopped partway; the rest is missing

EPG_KEY_ORIGIN_MANUAL     = 'manual'
EPG_KEY_ORIGIN_NAME_MATCH = 'name_match'
EPG_KEY_ACCEPTED = 'accepted'
EPG_KEY_REJECTED = 'rejected'
# Not the provider's id: `key` holds the provider id the user stopped using for this channel
# in this source, and while the provider still gives the channel that id it matches nothing
# there. Once the provider's id changes, the row stops counting (dev/changelog/1716).
EPG_KEY_IGNORED = 'ignored'

# Account.epg_order_mode (DESIGN-epg-sources.md §15.3).
EPG_ORDER_FOLLOW = 'follow'   # the provider's list first, the account's own sources after
EPG_ORDER_OWN    = 'own'      # the account's subscriptions are the user's, as on no provider
EPG_ORDER_MODES = (EPG_ORDER_FOLLOW, EPG_ORDER_OWN)

# ProviderEpgOrder.entry.
PROVIDER_ORDER_OWN_GUIDE = 'own_guide'   # the slot: each account's own guide fills it
PROVIDER_ORDER_SOURCE    = 'source'      # one of the provider's own url sources


class EpgSource(db.Model):
    """One XMLTV feed, owned by exactly one account or one provider and read by every account
    subscribed to it (DESIGN-epg-sources.md §3, §15.2). An account-owned source is refreshed
    with that account and deleted with it; a provider-owned one is a url source on an interval
    of its own that survives any one account. Read the owner through
    epg_sources.owner_label() / owned_by_account(), never one column alone."""
    __tablename__ = 'epg_sources'
    __table_args__ = (
        db.CheckConstraint('(owner_account_id IS NULL) != (owner_provider_id IS NULL)',
                           name='ck_epg_sources_one_owner'),
    )

    id               = db.Column(db.Integer, primary_key=True)
    kind             = db.Column(db.String(16), nullable=False)          # EPG_SOURCE_KINDS
    name             = db.Column(db.String(255), nullable=False)
    owner_account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), index=True)
    # EPG_SOURCE_URL only. Account-owned and secret in full: render through mask_url_path().
    url              = db.Column(db.String(2048))
    # NULL = refreshes inside the owner account's sync (DESIGN-epg-sources.md §8.1).
    refresh_interval_hours = db.Column(db.Integer)
    enabled          = db.Column(db.Boolean, nullable=False, default=True,
                                 server_default=db.text('1'))
    last_refresh_at  = db.Column(db.DateTime)   # naive UTC, moved forward only
    last_success_at  = db.Column(db.DateTime)
    # Set while a refresh of this source runs, cleared when it ends and at startup. Read by
    # a process that cannot see this one (tools/check_busy.py), like postprocess_waiting_since.
    refresh_started_at = db.Column(db.DateTime)
    last_status      = db.Column(db.String(16))  # EPG_STATUS_*, NULL = never refreshed
    last_error       = db.Column(db.Text)        # masked
    entry_count      = db.Column(db.Integer, nullable=False, default=0,
                                 server_default=db.text('0'))   # rows held, both tables
    channel_count    = db.Column(db.Integer, nullable=False, default=0,
                                 server_default=db.text('0'))   # subscriber channels covered
    active_channel_count = db.Column(db.Integer, nullable=False, default=0,
                                     server_default=db.text('0'))
    created_at       = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at       = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # Set instead of owner_account_id for a source the provider owns (§15.2). url kind only.
    owner_provider_id = db.Column(db.Integer, db.ForeignKey('providers.id'), index=True)
    # An M3U account's own guide: the url source that fills its provider's "Provider's EPG"
    # slot, at most one per account (§15.3). The user's to move between the account's url
    # sources; an Xtream account's own guide is its provider-kind source and needs no mark.
    is_account_guide = db.Column(db.Boolean, nullable=False, default=False,
                                 server_default=db.text('0'))
    # The user's: the day a paid guide's subscription ends, in the display timezone. url kind
    # only; an Xtream account's own guide ends with Account.provider_exp_date. Read through
    # epg_sources.expiry_state(); nothing stops using a source when it passes
    # (dev/changelog/1724).
    expires_on = db.Column(db.Date)
    # Refreshes in a row a restart cut off; 0 once one ends. Past restart_resume.MAX_CUT_OFF the
    # source waits for its regular time instead of being tried again early.
    cut_off_in_row   = db.Column(db.Integer, nullable=False, default=0,
                                 server_default=db.text('0'))

    owner = db.relationship('Account', foreign_keys=[owner_account_id], lazy='joined')
    owner_provider = db.relationship('Provider', foreign_keys=[owner_provider_id], lazy='joined')


class ProviderEpgOrder(db.Model):
    """A provider's ordered EPG list (DESIGN-epg-sources.md §15.3): its own url sources and
    one slot, PROVIDER_ORDER_OWN_GUIDE, that each account's own guide fills. A following
    account's subscriptions are written from it by epg_sources.apply_provider_order(); no
    resolver reads it. Written only by app/epg_sources.py (dev/changelog/1721)."""
    __tablename__ = 'provider_epg_order'
    __table_args__ = (
        db.UniqueConstraint('provider_id', 'position', name='uq_provider_epg_order_position'),
        db.UniqueConstraint('source_id', name='uq_provider_epg_order_source'),
        db.Index('uq_provider_epg_order_own_guide', 'provider_id', unique=True,
                 sqlite_where=db.text("entry = 'own_guide'")),
    )

    id          = db.Column(db.Integer, primary_key=True)
    provider_id = db.Column(db.Integer, db.ForeignKey('providers.id'), nullable=False)
    position    = db.Column(db.Integer, nullable=False)
    entry       = db.Column(db.String(16), nullable=False)    # PROVIDER_ORDER_*
    source_id   = db.Column(db.Integer, db.ForeignKey('epg_sources.id'))   # NULL for the slot


class EpgSourceSubscription(db.Model):
    """An account reading a source, at a priority (1 = first) that is total within the
    account (DESIGN-epg-sources.md §3)."""
    __tablename__ = 'epg_source_subscriptions'

    id         = db.Column(db.Integer, primary_key=True)
    source_id  = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    priority   = db.Column(db.Integer, nullable=False)

    source = db.relationship('EpgSource', lazy='joined')

    __table_args__ = (
        db.UniqueConstraint('source_id', 'account_id', name='uq_epg_sub_source_account'),
        db.UniqueConstraint('account_id', 'priority', name='uq_epg_sub_account_priority'),
    )


class EpgSourceChannel(db.Model):
    """The source directory: one row per <channel> in the source's file, rewritten in full
    on every import (DESIGN-epg-sources.md §7.4). Coverage questions are answered here,
    never by counting epg_entries."""
    __tablename__ = 'epg_source_channels'

    id              = db.Column(db.Integer, primary_key=True)
    source_id       = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    xml_id          = db.Column(db.String(255), nullable=False)
    display_names   = db.Column(db.Text)       # JSON list, in file order
    entry_count     = db.Column(db.Integer, nullable=False, default=0)   # in-window programs
    distinct_titles = db.Column(db.Integer, nullable=False, default=0)   # capped, >= 3 = real
    # The one title, when distinct_titles == 1: the channel page shows it rather than
    # calling the channel filler (DESIGN-epg-sources.md §5.3).
    sole_title      = db.Column(db.String(512))
    horizon_until   = db.Column(db.DateTime)   # max stop_time in the window
    # JSON [[start (naive UTC ISO), title], ...]: the first programs not yet over at the
    # import, so the name-match review page can show which channel a proposal is (§7.5).
    upcoming_titles = db.Column(db.Text)
    # How much the in-window programs carry, for the scorecard (dev/changelog/1717): how many
    # have a description, a subtitle, a category, a rating, a <new/> or <live/> mark, and how
    # many start at a moment already listed for this id. NULL = not counted: a row written
    # before the columns, or (doubled only) an id no visible channel read at the import.
    described       = db.Column(db.Integer)
    subtitled       = db.Column(db.Integer)
    categorized     = db.Column(db.Integer)
    rated           = db.Column(db.Integer)
    flagged         = db.Column(db.Integer)
    doubled         = db.Column(db.Integer)

    __table_args__ = (
        db.UniqueConstraint('source_id', 'xml_id', name='uq_epg_source_channel'),
        db.Index('ix_epg_source_channels_count', 'source_id', 'entry_count'),
        # Setting a key looks its id up case-folded (folded_variants(), _channel_directory()),
        # which ix_epg_source_channels_count cannot answer: 35 ms a lookup over a 44,000-row
        # file, 0.1 ms with this. Covering entry_count so the planner takes it over the
        # count index. Spelled `lower(xml_id)` to match func.lower() character for character
        # (dev/changelog/1718).
        db.Index('ix_epg_source_channels_lower_id', 'source_id', db.func.lower(xml_id),
                 'entry_count'),
    )


class EpgAlternateEntry(db.Model):
    """Listings that are not part of a channel's guide (DESIGN-epg-sources.md §4, §14): a
    source that neither starts nor continues it, and the listings of one that continues it
    from before its seam. Same columns as EPGEntry by design, so a move is an INSERT ...
    SELECT; no search index, no chan_prog, no guide reader. Read by the source/channel
    pages, the comparison view and the checks that judge one source against another."""
    __tablename__ = 'epg_alternate_entries'

    id          = db.Column(db.Integer, primary_key=True)
    source_id   = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    provider_channel_id = db.Column(db.Integer, nullable=False)
    title       = db.Column(db.String(512), nullable=False)
    sub_title   = db.Column(db.String(512))
    description = db.Column(db.Text)
    start_time  = db.Column(db.DateTime, nullable=False)
    stop_time   = db.Column(db.DateTime, nullable=False)
    category    = db.Column(db.String(255))
    rating      = db.Column(db.String(64))
    is_live     = db.Column(db.Boolean)    # as EPGEntry: a move carries them across
    is_new      = db.Column(db.Boolean)

    __table_args__ = (
        db.Index('ix_epg_alt_source_provider_channel', 'source_id', 'provider_channel_id'),
        # By channel alone, for the statements that name no source (a stream losing its
        # last row, the hide purge). Without it each is a scan of the whole table: 11.6 ms
        # per channel at 200,000 rows, 0.023 ms with it (migration 102, dev/changelog/1298).
        db.Index('ix_epg_alt_provider_channel', 'provider_channel_id'),
    )


class EpgChannelKey(db.Model):
    """The user's per-channel, per-source XMLTV id (DESIGN-epg-sources.md §6.1). A user's
    answer to a judgment call: no sync or refresh writes it, and the one writer is
    epg_sources.set_channel_key(). The channel is a provider channel: the answer is about
    the stream, whichever account's row it was given from (dev/changelog/2039)."""
    __tablename__ = 'epg_channel_keys'

    id         = db.Column(db.Integer, primary_key=True)
    provider_channel_id = db.Column(db.Integer, nullable=False)
    source_id  = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    key        = db.Column(db.String(255))           # NULL with status rejected; the refused provider id with ignored
    origin     = db.Column(db.String(16), nullable=False)   # EPG_KEY_ORIGIN_*
    status     = db.Column(db.String(16), nullable=False)   # EPG_KEY_ACCEPTED / _REJECTED / _IGNORED
    # The display name an accepted match matched on; on a rejected or ignored row, the one
    # a person rejected, so the pair is not proposed again.
    matched_on = db.Column(db.String(512))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('provider_channel_id', 'source_id', name='uq_epg_channel_key'),
        # A key's donor lookup (epg_sources._key_donor()) matches keys case-folded
        # (dev/changelog/1718).
        db.Index('ix_epg_channel_keys_lower_key', 'source_id', db.func.lower(key)),
    )


class EpgChannelOffset(db.Model):
    """How many minutes later one source's listings for one channel are moved, below zero for
    earlier (dev/changelog/2289): the user's answer to a source whose times are wrong for it.
    No sync or refresh writes it, and the one writer is epg_sources.set_channel_offset(). The
    stored listings are already moved, by the import and by that writer, so no reader ever
    adds it. A row is there only while the offset is not zero."""
    __tablename__ = 'epg_channel_offsets'

    id         = db.Column(db.Integer, primary_key=True)
    provider_channel_id = db.Column(db.Integer, nullable=False)
    source_id  = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    minutes    = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('provider_channel_id', 'source_id', name='uq_epg_channel_offset'),
    )


#: Refreshes kept per source for the scorecard's reliability numbers.
EPG_REFRESH_HISTORY_LIMIT = 50


class EpgSourceRefresh(db.Model):
    """One refresh of an EPG source and how it ended (dev/changelog/1717): the scorecard's "how
    reliably it refreshes", which EpgSource.last_status alone cannot answer. Written beside
    that status by accounts._report_source_outcome() and nothing else; the last
    EPG_REFRESH_HISTORY_LIMIT per source are kept, and a deleted source takes its rows."""
    __tablename__ = 'epg_source_refreshes'

    id          = db.Column(db.Integer, primary_key=True)
    source_id   = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    started_at  = db.Column(db.DateTime, nullable=False)
    finished_at = db.Column(db.DateTime, nullable=False)
    status      = db.Column(db.String(16), nullable=False)   # EPG_STATUS_*
    entries     = db.Column(db.Integer, nullable=False, default=0)   # listings imported

    __table_args__ = (
        db.Index('ix_epg_source_refreshes_source', 'source_id', 'finished_at'),
    )


class EpgSourceAgreement(db.Model):
    """Whether two sources an account reads list the same schedule for one channel
    (dev/changelog/1717): compare_listings()'s verdict, with `source_id` the earlier of the two
    in the account's order as its active side, the direction the channel page compares in.
    Derived and rewritten whole by epg_scorecard.run_check(), never the user's. A deleted
    channel or source takes its rows."""
    __tablename__ = 'epg_source_agreements'

    id              = db.Column(db.Integer, primary_key=True)
    provider_channel_id = db.Column(db.Integer, nullable=False)
    source_id       = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    other_source_id = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    verdict         = db.Column(db.String(16), nullable=False)   # epg_sources.CMP_* or epg_scorecard.AGREE_OFFSET
    compared        = db.Column(db.Integer, nullable=False, default=0)
    paired          = db.Column(db.Integer, nullable=False, default=0)
    checked_at      = db.Column(db.DateTime, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('provider_channel_id', 'source_id', 'other_source_id',
                            name='uq_epg_source_agreement'),
    )


# What the resolver decided for a source after a channel's first one (DESIGN-epg-sources.md
# §14.5, dev/changelog/1722). Every branch over an outcome names all eight.
EPG_STRETCH_FILLS            = 'fills'             # continues the guide past the stretch before it
EPG_STRETCH_NOTHING_PAST_END = 'nothing_past_end'  # lists nothing starting after the guide ends
EPG_STRETCH_UNRELATED        = 'unrelated'         # its listings are not the earlier source's schedule
EPG_STRETCH_OFFSET           = 'offset'            # the earlier source's schedule, all of it earlier or later
EPG_STRETCH_NO_OVERLAP       = 'no_overlap'        # too little listed by both to judge
EPG_STRETCH_NO_SCHEDULE      = 'no_schedule'       # one program all day, behind a real schedule
EPG_STRETCH_WAITING          = 'waiting'           # covers the channel; its listings are not here yet
EPG_STRETCH_SHARED_ID        = 'shared_id'         # the channel reads an id unrelated channels share
EPG_STRETCH_OUTCOMES = (EPG_STRETCH_FILLS, EPG_STRETCH_NOTHING_PAST_END, EPG_STRETCH_UNRELATED,
                        EPG_STRETCH_NO_OVERLAP, EPG_STRETCH_NO_SCHEDULE, EPG_STRETCH_WAITING,
                        EPG_STRETCH_SHARED_ID, EPG_STRETCH_OFFSET)


class EpgChannelStretch(db.Model):
    """What the resolver decided for each source after a channel's first one that covers the
    channel (DESIGN-epg-sources.md §14.5): whether it continues the guide, or why not. The
    first source is ProviderChannel.epg_source_id and has no row. Derived, written only by
    epg_sources.place_stretches(), never the user's. Where a seam falls is not stored: it is
    read from the listings held each time. A deleted channel or source, a stopped
    subscription and a hidden channel take their rows."""
    __tablename__ = 'epg_channel_stretches'

    id         = db.Column(db.Integer, primary_key=True)
    provider_channel_id = db.Column(db.Integer, nullable=False)
    source_id  = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    position   = db.Column(db.Integer, nullable=False)      # 1 = the first source after the first
    # The source of the stretch it was judged against: the one it continues, or would have.
    after_source_id = db.Column(db.Integer, db.ForeignKey('epg_sources.id'))
    outcome    = db.Column(db.String(20), nullable=False)   # EPG_STRETCH_*
    updated_at = db.Column(db.DateTime, nullable=False)     # when the outcome last changed

    __table_args__ = (
        db.UniqueConstraint('provider_channel_id', 'source_id', name='uq_epg_channel_stretch'),
        db.Index('ix_epg_channel_stretches_source', 'source_id', 'outcome'),
    )


# What the EPG findings check found an account could improve (dev/changelog/1718). Every
# branch over a kind names all four.
EPG_FINDING_NAME_MATCHES  = 'name_matches'    # channels with no guide a name here would guide
EPG_FINDING_SHARED_ID     = 'shared_id'       # one id here gives unrelated channels its schedule
EPG_FINDING_ADDS_NOTHING  = 'adds_nothing'    # nothing here is not served as well by another
EPG_FINDING_BETTER_SOURCE = 'better_source'   # serves channels better than where theirs comes from
EPG_FINDING_KINDS = (EPG_FINDING_NAME_MATCHES, EPG_FINDING_SHARED_ID, EPG_FINDING_ADDS_NOTHING,
                     EPG_FINDING_BETTER_SOURCE)


class EpgFinding(db.Model):
    """One thing an account could improve about its guide, found by the EPG check
    (epg_scorecard.run_check(), dev/changelog/1718) from what the database holds. Derived and
    rewritten whole per account by that check, never the user's, and never an alert: a page
    shows it and a person acts on it through the writer the page names. `count` is the
    number a page shows; `detail` (JSON) holds only the breakdown a tooltip spells out. A
    deleted account or source, or an account that stops reading a source, takes its rows."""
    __tablename__ = 'epg_findings'

    id         = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    source_id  = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    kind       = db.Column(db.String(16), nullable=False)    # EPG_FINDING_*
    subject    = db.Column(db.String(255))     # the shared id, for EPG_FINDING_SHARED_ID
    count      = db.Column(db.Integer, nullable=False)
    detail     = db.Column(db.Text)
    found_at   = db.Column(db.DateTime, nullable=False)

    __table_args__ = (
        db.Index('ix_epg_findings_account', 'account_id'),
    )


class EpgSourceGames(db.Model):
    """Which followed sports games one source an account reads would match on its own
    (dev/changelog/1726): the sports matcher's own judge run over that source's listings for
    the account's channels, as a dry run that writes no match (sports_match.source_games()).
    Derived and rewritten whole per account by epg_scorecard.run_check(), only for an account
    reading two or more sources, never the user's. A deleted account or source, or an account
    that stops reading a source, takes its rows."""
    __tablename__ = 'epg_source_games'

    id           = db.Column(db.Integer, primary_key=True)
    account_id   = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    source_id    = db.Column(db.Integer, db.ForeignKey('epg_sources.id'), nullable=False)
    # The last local day the source typically reaches (epg_sources.source_reach()), which
    # `followed` and `listed` are counted through. NULL = it reaches nothing ahead, and
    # every followed game still to come is counted.
    through_day  = db.Column(db.Date)
    followed     = db.Column(db.Integer, nullable=False)   # followed games through that day
    listed       = db.Column(db.Integer, nullable=False)   # ... that it lists
    listed_later = db.Column(db.Integer, nullable=False)   # games it lists after that day
    live         = db.Column(db.Integer, nullable=False)   # listed games with a live airing
    channels     = db.Column(db.Integer, nullable=False)   # channels it lists them on
    only_here    = db.Column(db.Integer, nullable=False)   # listed games no other source lists
    event_ids    = db.Column(db.Text, nullable=False)      # JSON: every listed sports_events.id
    counted_at   = db.Column(db.DateTime, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('account_id', 'source_id', name='uq_epg_source_games'),
    )


# ── The EPG similarity scan (app/epg_similarity.py, dev/changelog/1325) ─────────
# One scan at a time holds rows: the run that finishes replaces the last one's rows in
# the commit that marks it SUCCESS, so the pages always read one whole result.

EPG_SCAN_RUNNING = 'RUNNING'
EPG_SCAN_SUCCESS = 'SUCCESS'
EPG_SCAN_FAILED  = 'FAILED'


class EpgScan(db.Model):
    """One run of the similarity scan: when it read the listings, what it found, and why
    it stopped if it did not finish. A RUNNING row left by a process that died is marked
    FAILED at the next startup (epg_similarity.reconcile_interrupted_scans())."""
    __tablename__ = 'epg_scans'

    id             = db.Column(db.Integer, primary_key=True)
    started_at     = db.Column(db.DateTime, nullable=False)
    finished_at    = db.Column(db.DateTime)
    status         = db.Column(db.String(16), nullable=False)   # EPG_SCAN_*
    listings_as_of = db.Column(db.DateTime)   # "from now on" as the scan read it
    listings       = db.Column(db.Integer)    # listings read, both tables
    schedules      = db.Column(db.Integer)    # distinct (source, file id) schedules
    clusters       = db.Column(db.Integer)    # same-programs clusters of two or more
    identical      = db.Column(db.Integer)    # clusters identical in every way
    links          = db.Column(db.Integer)    # related pairs across clusters
    elapsed_ms     = db.Column(db.Integer)
    error          = db.Column(db.Text)


class EpgScanSchedule(db.Model):
    """One distinct schedule the scan read: a (source, file id) pair and the numbers that
    say how good a copy it is. `cluster` groups schedules whose programs and times are the
    same over everything held (equal `h_programs`); the other hashes say which facets of
    two schedules in a cluster differ - every column a page would sort or filter on is a
    column, the facet hashes included, so the page never re-reads the listings."""
    __tablename__ = 'epg_scan_schedules'

    id             = db.Column(db.Integer, primary_key=True)
    scan_id        = db.Column(db.Integer, db.ForeignKey('epg_scans.id'), nullable=False)
    source_id      = db.Column(db.Integer, db.ForeignKey('epg_sources.id'))
    epg_id         = db.Column(db.String(255), nullable=False)
    spellings      = db.Column(db.Text)      # JSON list of the keys as channels spell them
    cluster        = db.Column(db.Integer, nullable=False)   # per scan; equal h_programs
    active         = db.Column(db.Boolean, nullable=False, default=False)  # some channel's guide
    channel_count  = db.Column(db.Integer, nullable=False, default=0)
    listings       = db.Column(db.Integer, nullable=False, default=0)
    until          = db.Column(db.DateTime)  # the last stop it lists
    described      = db.Column(db.Integer, nullable=False, default=0)   # listings with a description
    desc_chars     = db.Column(db.Integer, nullable=False, default=0)   # description characters, total
    subtitled      = db.Column(db.Integer, nullable=False, default=0)
    marked         = db.Column(db.Integer, nullable=False, default=0)   # titles carrying provider marks
    h_programs     = db.Column(db.String(32), nullable=False)   # comparison titles + starts
    h_titles       = db.Column(db.String(32), nullable=False)   # titles as spelled + starts
    h_stops        = db.Column(db.String(32), nullable=False)   # starts + stops
    h_subtitles    = db.Column(db.String(32), nullable=False)
    h_descriptions = db.Column(db.String(32), nullable=False)
    h_extra        = db.Column(db.String(32), nullable=False)   # category + rating
    h_exact        = db.Column(db.String(32), nullable=False)   # every field

    __table_args__ = (
        db.Index('ix_epg_scan_schedules_scan_cluster', 'scan_id', 'cluster'),
        db.Index('ix_epg_scan_schedules_scan_source_id', 'scan_id', 'source_id', 'epg_id'),
    )


class EpgScanScheduleChannel(db.Model):
    """Which channels read a scanned schedule - a row per channel, so a page can filter
    schedules by channel name or by group membership in SQL."""
    __tablename__ = 'epg_scan_schedule_channels'

    id          = db.Column(db.Integer, primary_key=True)
    scan_id     = db.Column(db.Integer, db.ForeignKey('epg_scans.id'), nullable=False)
    schedule_id = db.Column(db.Integer, db.ForeignKey('epg_scan_schedules.id'), nullable=False)
    channel_id  = db.Column(db.Integer, db.ForeignKey('channels.id'), nullable=False)

    __table_args__ = (
        db.Index('ix_epg_scan_schedule_channels_schedule', 'schedule_id'),
        db.Index('ix_epg_scan_schedule_channels_scan_channel', 'scan_id', 'channel_id'),
    )


class EpgScanLink(db.Model):
    """Two schedules in different clusters that epg_sources.compare_listings() judged
    related over the stretch both list - its verdict and counts, as the compare-sources
    page shows them. `a_id` < `b_id`; unrelated and no-overlap pairs are not stored."""
    __tablename__ = 'epg_scan_links'

    id               = db.Column(db.Integer, primary_key=True)
    scan_id          = db.Column(db.Integer, db.ForeignKey('epg_scans.id'), nullable=False)
    a_id             = db.Column(db.Integer, db.ForeignKey('epg_scan_schedules.id'), nullable=False)
    b_id             = db.Column(db.Integer, db.ForeignKey('epg_scan_schedules.id'), nullable=False)
    verdict          = db.Column(db.String(16), nullable=False)   # epg_sources.CMP_*
    compared         = db.Column(db.Integer, nullable=False, default=0)
    same             = db.Column(db.Integer, nullable=False, default=0)
    moved            = db.Column(db.Integer, nullable=False, default=0)
    different        = db.Column(db.Integer, nullable=False, default=0)
    only_a           = db.Column(db.Integer, nullable=False, default=0)
    only_b           = db.Column(db.Integer, nullable=False, default=0)
    description_gaps = db.Column(db.Integer, nullable=False, default=0)
    largest_move_min = db.Column(db.Integer)

    __table_args__ = (
        db.Index('ix_epg_scan_links_a', 'scan_id', 'a_id'),
        db.Index('ix_epg_scan_links_b', 'scan_id', 'b_id'),
    )


# What one call to TheSportsDB came back with (dev/docs/DESIGN-sports-data.md 4.4). A refusal or a
# smaller answer is never read as "no games", which is why each has its own word.
SPORTS_FETCH_OK = 'ok'
SPORTS_FETCH_EMPTY = 'empty'
SPORTS_FETCH_RATE_LIMITED = 'rate_limited'
SPORTS_FETCH_REFUSED = 'refused'
SPORTS_FETCH_SHRUNK = 'shrunk'
# A round answer as long as the free key ever sends (50 rows): the round may hold more games, and a
# game left out of it is not evidence of anything (dev/changelog/1549).
SPORTS_FETCH_CAPPED = 'capped'
# A cut round answer whose every game had already started: the round runs on past the cut with no
# end anyone can see, as the NBA's season-long round 0 does, so every game the guide lists from then
# on is looked up by name (dev/changelog/1550).
SPORTS_FETCH_CAPPED_PAST = 'capped_past'

# What a row in the queue asks for. Every one is one call.
SPORTS_KIND_LEAGUE = 'league'
SPORTS_KIND_NEXT = 'next'
SPORTS_KIND_ROUND = 'round'
SPORTS_KIND_TEAM = 'team'
# One stored game re-read by its number, after a cut round answer left it out (lookupevent).
SPORTS_KIND_EVENT = 'event'
# How a series' last race was found (app/sports_results.py). Never a queue row's kind.
SPORTS_KIND_PAST = 'past'
# One game the guide names, looked up by name and day where a round answer was cut (searchevents).
SPORTS_KIND_SEARCH = 'search'
# One team's next game, home or away, where a round answer was cut (eventsnext, dev/changelog/1553).
SPORTS_KIND_TEAM_NEXT = 'team_next'
# One game ESPN lists that no TheSportsDB game is tied to, looked up by its two teams and its day
# (searchevents, DESIGN-sports-data.md 19.13, dev/changelog/2082).
SPORTS_KIND_ESPN_SEARCH = 'espn_search'


class SportsLeague(db.Model):
    """A league someone added (app/sports_data.py, DESIGN-sports-data.md 9). Kept after its last
    follow goes, because it holds what the user typed; only removing the league deletes it."""
    __tablename__ = 'sports_leagues'
    id             = db.Column(db.Integer, primary_key=True)
    tsdb_id        = db.Column(db.Integer, nullable=False, unique=True)
    name           = db.Column(db.String(255), nullable=False)
    sport          = db.Column(db.String(64))
    current_season = db.Column(db.String(32))
    # The words in guide text that mean this league, a JSON list (5.1). Seeded when it is added.
    match_terms    = db.Column(db.Text, nullable=False, default='[]', server_default=db.text("'[]'"))
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    # Whether its start times can be believed (7): of the last `trust_sample` events the guide
    # identified, `trust_agreed` started within 5 minutes of TheSportsDB's time. Both NULL until
    # the matcher has measured anything; app/sports_match.py::league_trusted() is the one reader.
    trust_sample      = db.Column(db.Integer)
    trust_agreed      = db.Column(db.Integer)
    trust_measured_at = db.Column(db.DateTime)
    # A person's switch: serve this league's games as numbered channels on the output feed
    # (app/sports_feed.py, dev/changelog/1518). Read only while the league is followed whole.
    feed_league_channels = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    # strBadge from lookupleague, NULL when TheSportsDB has none: the icon a league's numbered
    # channels carry on the output feed (output_feed.logo_url, dev/changelog/1857). The download is
    # the sports_images row for this address, as a team's badge's is.
    badge_url = db.Column(db.Text)
    # A person's switch: ask ESPN about this league (app/sports_espn.py, DESIGN-sports-data.md 19,
    # dev/changelog/2066). On by default; read only where the league has an ESPN path and ESPN is on
    # for the whole install (`sports_data.espn_enabled`). Off, its ESPN calls stop and its ESPN facts
    # are not used or shown. Written only by sports_espn.set_league_enabled().
    espn_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    # The top of a soccer league's table, JSON (sports_results.read_table()), NULL when TheSportsDB has
    # none, and when it, or a racing series' last race, is next asked for. Read and written only for the
    # Up next channels, while they show results.
    standings     = db.Column(db.Text)
    facts_next_at = db.Column(db.DateTime)


class SportsLeagueCategory(db.Model):
    """A provider category a person tied to a league (5.2). Stored by name, not per account, the way
    the search treats a category; one category may be tied to several leagues. Kept while a
    provider has removed it, since the same name often comes back."""
    __tablename__ = 'sports_league_categories'
    __table_args__ = (db.UniqueConstraint('league_id', 'category_name',
                                          name='uq_sports_league_category'),)
    id            = db.Column(db.Integer, primary_key=True)
    league_id     = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False)
    category_name = db.Column(db.String(255), nullable=False)
    # Everything in it is a replay, such as `US| NHL REPLAY`.
    is_replay     = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)


class SportsFollow(db.Model):
    """What is followed in a league. Neither id column is nullable, because SQLite treats NULLs
    as distinct and the UNIQUE would stop meaning anything: team 0 is the whole league, and rule 0
    is a person's own follow."""
    __tablename__ = 'sports_follows'
    __table_args__ = (db.UniqueConstraint('league_id', 'team_tsdb_id', 'rule_id',
                                          name='uq_sports_follow'),)
    id           = db.Column(db.Integer, primary_key=True)
    league_id    = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False)
    team_tsdb_id = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    rule_id      = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)


class SportsFeedChannel(db.Model):
    """One of ChannelBin's own sports channels on the output feed (app/sports_feed.py,
    dev/changelog/1517): a team's channel (`team_tsdb_id` set, `number` 0) or one of a league's
    numbered channels (`team_tsdb_id` 0, `number` 1 and up). Its id is its feed id, less
    output_feed.SPORTS_FEED_BASE, so a row is kept when its switch goes off and its id is never
    issued again: an IPTV player holds the id in a cached catalog. Deleted only with its league.

    `enabled` is a person's switch for a team's channel and is written by nothing else. A numbered
    channel follows SportsLeague.feed_league_channels and never reads it."""
    __tablename__ = 'sports_feed_channels'
    __table_args__ = (db.UniqueConstraint('league_id', 'team_tsdb_id', 'number',
                                          name='uq_sports_feed_channel'),
                      {'sqlite_autoincrement': True})
    id           = db.Column(db.Integer, primary_key=True)
    league_id    = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False)
    team_tsdb_id = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    number       = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    enabled      = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)


#: What a picture-in-picture channel's picture is (PipChannel.main_kind / inset_kind).
PIP_SOURCE_GAME    = 'game'
PIP_SOURCE_CHANNEL = 'channel'
PIP_SOURCE_GROUP   = 'group'
PIP_SOURCE_SEARCH  = 'search'
PIP_SOURCE_KINDS = (PIP_SOURCE_GAME, PIP_SOURCE_CHANNEL, PIP_SOURCE_GROUP, PIP_SOURCE_SEARCH)


class PipChannel(db.Model):
    """A picture-in-picture channel on the output feed (app/pip_channels.py,
    dev/docs/DESIGN-pip-channels.md 4.1): two pictures, the big one ("main") and the small one
    ("inset"), as a person set them up. Its id gives its feed id and its swapped copy's
    (output_feed.feed_id_for_pip), which an IPTV player caches, so AUTOINCREMENT keeps a removed
    row's id from being issued again.

    A picture is a kind (PIP_SOURCE_*) with a `ref` (a game's TheSportsDB event id, never a
    sports_events row id, which goes with its league; a channel's provider channel id, never
    one account's row of it (dev/changelog/2036); a group's id) or a search's words in `query`. Both kinds NULL is a channel with nothing set up, which is still
    listed. Written only by app/pip_channels.py; `on_output` only by
    output_feed.set_on_output()."""
    __tablename__ = 'pip_channels'
    __table_args__ = ({'sqlite_autoincrement': True},)
    id           = db.Column(db.Integer, primary_key=True)
    name         = db.Column(db.String(40), nullable=False)
    main_kind    = db.Column(db.String(16))
    main_ref     = db.Column(db.Integer)
    main_query   = db.Column(db.String(80))
    inset_kind   = db.Column(db.String(16))
    inset_ref    = db.Column(db.Integer)
    inset_query  = db.Column(db.String(80))
    layout       = db.Column(db.String(16), nullable=False, default='corner', server_default=db.text("'corner'"))
    corner       = db.Column(db.String(2), nullable=False, default='br', server_default=db.text("'br'"))
    size         = db.Column(db.String(1), nullable=False, default='m', server_default=db.text("'m'"))
    swapped_copy = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    on_output    = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at   = db.Column(db.DateTime, default=datetime.utcnow)


class SportsUpNextChannel(db.Model):
    """An Up next channel on the output feed: ChannelBin's own picture of the coming games, a page
    every 10 s (app/sports_up_next.py, dev/changelog/1614). `league_id` 0 is the one for everything
    followed, so the UNIQUE holds it to one row (a NULL would not: SQLite treats NULLs as distinct),
    and for that reason the column carries no foreign key. A league's row is deleted only with its
    league; its id, less output_feed.UP_NEXT_FEED_BASE, is its feed id, which an IPTV player caches,
    so AUTOINCREMENT keeps a deleted row's id from being issued again. The everything row's feed id
    is UP_NEXT_FEED_BASE itself, whatever its row id, so it has one before the row exists.

    `enabled` is a person's switch, written only by sports_up_next.set_up_next()."""
    __tablename__ = 'sports_up_next_channels'
    __table_args__ = (db.UniqueConstraint('league_id', name='uq_sports_up_next_league'),
                      {'sqlite_autoincrement': True})
    id         = db.Column(db.Integer, primary_key=True)
    league_id  = db.Column(db.Integer, nullable=False)
    enabled    = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# What one row of the AI MCP page's History is (McpEvent.kind). Requests an AI app made:
MCP_CONNECTED      = 'connected'       # an AI app opened a connection; `client` is the name it gave
MCP_READ           = 'read'            # a tool answered; `tool` names it, `detail` what was asked
MCP_CHANGED        = 'changed'         # a tool changed something; `detail` says what, `client` is its User-Agent
MCP_TOOL_FAILED    = 'tool_failed'     # a tool could not answer; `detail` is what the AI app was told
MCP_LOADED         = 'loaded'          # the first request after the switch went on loaded the mcp package
MCP_LOAD_FAILED    = 'load_failed'     # ... and could not; `detail` says why
MCP_REFUSED_KEY    = 'refused_key'     # no key or a wrong one; one row per address per run, counted
MCP_REFUSED_ORIGIN = 'refused_origin'  # sent by a page on another site; `detail` is its Origin
# Changes made on the page:
MCP_TURNED_ON      = 'turned_on'
MCP_TURNED_OFF     = 'turned_off'
MCP_KEY_GENERATED  = 'key_generated'   # the first key, or one after the last was deleted
MCP_KEY_REPLACED   = 'key_replaced'    # a new key in place of one that worked until then
MCP_KEY_DELETED    = 'key_deleted'
MCP_CHANGES_ON     = 'changes_on'      # AI apps may make changes, switched on the page
MCP_CHANGES_OFF    = 'changes_off'
MCP_TOOL_ON        = 'tool_on'         # one change allowed again; `tool` names it
MCP_TOOL_OFF       = 'tool_off'
MCP_EVENT_KINDS = (MCP_CONNECTED, MCP_READ, MCP_CHANGED, MCP_TOOL_FAILED, MCP_LOADED, MCP_LOAD_FAILED,
                   MCP_REFUSED_KEY, MCP_REFUSED_ORIGIN, MCP_TURNED_ON, MCP_TURNED_OFF,
                   MCP_KEY_GENERATED, MCP_KEY_REPLACED, MCP_KEY_DELETED, MCP_CHANGES_ON,
                   MCP_CHANGES_OFF, MCP_TOOL_ON, MCP_TOOL_OFF)


class McpEvent(db.Model):
    """One line of the AI MCP page's History (app/mcp_history.py, the only writer): a request an
    AI app made, a refusal, or a change made on the page. Pruned by age. A run of refusals from
    one address for one reason is one row, `count` of them from `first_at` to `at`, so a stranger
    guessing keys cannot fill the table. Never holds a key."""
    __tablename__ = 'mcp_events'
    __table_args__ = (db.Index('ix_mcp_events_at', 'at'),)
    id       = db.Column(db.Integer, primary_key=True)
    kind     = db.Column(db.String(16), nullable=False)
    at       = db.Column(db.DateTime, nullable=False)
    first_at = db.Column(db.DateTime, nullable=False)
    address  = db.Column(db.String(64), nullable=False, default='', server_default=db.text("''"))
    client   = db.Column(db.String(100), nullable=False, default='', server_default=db.text("''"))
    tool     = db.Column(db.String(64), nullable=False, default='', server_default=db.text("''"))
    detail   = db.Column(db.Text, nullable=False, default='', server_default=db.text("''"))
    count    = db.Column(db.Integer, nullable=False, default=1, server_default=db.text('1'))


# What one row of the IPTV output's play log is (OutputFeedPlay.kind).
FEED_PLAY_ENDED      = 'ended'        # a relayed play that ran and stopped; `reason` says why
FEED_PLAY_REFUSED    = 'refused'      # a play that never started; `message` says why
FEED_PLAY_REDIRECTED = 'redirected'   # redirect and mixed modes: the player was sent to the provider
FEED_PLAY_PICTURE    = 'picture'      # a picture-in-picture play's small picture stopped, came back or was on its card
FEED_PLAY_KINDS = (FEED_PLAY_ENDED, FEED_PLAY_REFUSED, FEED_PLAY_REDIRECTED, FEED_PLAY_PICTURE)
# Which one a FEED_PLAY_PICTURE line is, in its `reason`.
FEED_PICTURE_STOPPED = 'picture_stopped'
FEED_PICTURE_BACK    = 'picture_back'
FEED_PICTURE_CARD    = 'picture_card'   # its window was on a card for a while with a channel to show (dev/changelog/1824)
FEED_PICTURE_REASONS = (FEED_PICTURE_STOPPED, FEED_PICTURE_BACK, FEED_PICTURE_CARD)


class OutputFeedPlay(db.Model):
    """One line of the IPTV output's Recent plays (app/output_feed.py, dev/changelog/1525): a
    play that ended, one that was refused, or a redirect-mode tune-in. Written by the feed's
    one log writer, pruned by age, and touched by one thing more: a channel's delete clears
    its id from the lines that link to it (detach_channel_references). Not an observation: nothing here
    feeds a health score.

    An IPTV player asks again for a refused play about every half minute, so a run of the same
    refusal (feed id and message, with no gap longer than output_feed.REFUSAL_RUN_GAP) is one
    row, counted in `count` with `at` the last time and `first_at` the first. `label`, `channel_name` and `message` are text as it was shown at
    the time, kept so the line still reads after the channel or group is renamed or deleted;
    the ids are for linking and carry no foreign key for the same reason."""
    __tablename__ = 'output_feed_plays'
    __table_args__ = (db.Index('ix_output_feed_plays_at', 'at'),)
    id           = db.Column(db.Integer, primary_key=True)
    kind         = db.Column(db.String(16), nullable=False)
    at           = db.Column(db.DateTime, nullable=False)
    first_at     = db.Column(db.DateTime, nullable=False)
    feed_id      = db.Column(db.Integer, nullable=False)
    label        = db.Column(db.String(255), nullable=False, default='', server_default=db.text("''"))
    client       = db.Column(db.String(64), nullable=False, default='', server_default=db.text("''"))
    channel_id   = db.Column(db.Integer)
    channel_name = db.Column(db.String(255))
    account_id   = db.Column(db.Integer)
    reason       = db.Column(db.String(32))
    message      = db.Column(db.Text, nullable=False, default='', server_default=db.text("''"))
    seconds      = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    bytes_sent   = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    moves        = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    count        = db.Column(db.Integer, nullable=False, default=1, server_default=db.text('1'))
    # An ended play's provider time split by account, as JSON {"<account id>": seconds}: how long
    # each account's ffmpeg ran for it, so a play that moved credits each account its own part
    # and a waiting screen credits none. '{}' is a play that streamed nothing from a provider;
    # NULL is a refused or redirected play, or one written before the split was kept
    # (dev/changelog/1676). Read by account_stats._fold_plays().
    account_seconds = db.Column(db.Text)
    # Which IPTV output login the play came in on: the OutputFeedLogin username as it was at
    # the time, kept after the login is renamed or deleted. NULL is a play with no login (a
    # preview), or one from before dev/changelog/1781 on the main login, which lived in Settings
    # (dev/changelog/1760).
    feed_login   = db.Column(db.String(60))
    # Who an ended play shared a provider connection with, as a JSON list, longest first:
    # [{"login", "who" (the TV's name or the player's address), "seconds" (how long both were on
    # it)}], text as it was then. NULL for a play that had its connections to itself. For the
    # owner's pages only: no login is told who else was watching.
    shared_with  = db.Column(db.Text)


class OutputFeedPlayStretch(db.Model):
    """One stretch of an ended play on one channel (app/output_feed.py, dev/changelog/2017): from
    when that channel's ffmpeg was adopted to when it stopped, the same split
    OutputFeedPlay.account_seconds credits. A play that moved has one per channel, in `position`
    order; a play that only showed ChannelBin's own picture, a refused play and a redirect-mode
    tune-in have none. Written with its play line by the feed's one log writer, pruned with it,
    and touched by one thing more: a channel's delete clears `channel_id`
    (detach_channel_references). Text is as it was at the time, so the chain still reads after a
    rename or a delete.

    `login_name` is the provider login's Login.name (never its username or password) and `host`
    the `name[:port]` the stream was launched on (account_links.host_of()), never a URL: an
    account-owned URL is secret in full (DESIGN-secrets.md 4.2). `account_id` is the channel
    row's account and `carrier_account_id` the subscription the stretch was opened through (its
    login's home account, else the same account), with the login's id beside its name
    (DESIGN-provider-lineups.md 6.1, dev/changelog/2028); both NULL on a stretch from before
    they were kept. `counted_on_lineup_id` is written only by the conversion of a curated-list
    account into a lineup. `skipped` is a JSON list of what the
    move into this stretch passed over, each {"name", "why"} as a sentence; NULL for none."""
    __tablename__ = 'output_feed_play_stretches'
    __table_args__ = (
        db.Index('ix_output_feed_play_stretches_play', 'play_id'),
        db.Index('ix_output_feed_play_stretches_channel', 'channel_id'),
    )
    id            = db.Column(db.Integer, primary_key=True)
    play_id       = db.Column(db.Integer, nullable=False)
    position      = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    channel_id    = db.Column(db.Integer)
    channel_name  = db.Column(db.String(255), nullable=False, default='', server_default=db.text("''"))
    account_id    = db.Column(db.Integer)
    login_name    = db.Column(db.String(100))
    host          = db.Column(db.String(255))
    carrier_account_id   = db.Column(db.Integer)
    login_id             = db.Column(db.Integer)
    counted_on_lineup_id = db.Column(db.Integer)
    started_at    = db.Column(db.DateTime, nullable=False)
    ended_at      = db.Column(db.DateTime, nullable=False)
    seconds       = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # What of `seconds` counts on the account: plays sharing one connection count its time once
    # between them (output_feed._count_time_locked()). NULL is a stretch from before that was
    # kept, which counts all of it.
    account_seconds = db.Column(db.Integer)
    # Why the play left the channel (output_feed.REASON_*); NULL when the play ended on it some
    # way nobody claimed (a crash in teardown).
    left_reason   = db.Column(db.String(32))
    # What the channel's own guide listed when the play arrived, else the game a sports play was.
    program       = db.Column(db.Text)
    program_start = db.Column(db.DateTime)
    program_stop  = db.Column(db.DateTime)
    # The game a sports channel's play was on during the stretch (SportsEvent.id), else NULL.
    event_id      = db.Column(db.Integer)
    skipped       = db.Column(db.Text)
    # The recording whose file the stretch was read from in place of a provider connection
    # (output_feed's rider, DESIGN-shared-connection.md 8); NULL for any other stretch. Such a
    # stretch is time watched and no time on the account: account_stats credits it nowhere,
    # since the recording's own segment already is that connection's time. A plain id, kept
    # after the recording is deleted.
    rode_recording_id = db.Column(db.Integer)


class PlayerStretchReadings(db.Model):
    """Everything a ChannelBin TV said it was drawing during one stretch of an ended play, beside
    what the relay measured at the same moments (dev/changelog/2468). Kept to be measured, by
    dev/tools/tv_readings_report.py; nothing in the app reads a row and nothing acts on one.
    A row of its own and never a column of the stretch, which pages load whole: a three-hour
    game is about a thousand readings.

    `play_id` + `position` name the OutputFeedPlayStretch, which has the channel, the account
    and why the play left. Written with it by the feed's one log writer and pruned with it
    (output_feed._write_plays(), _prune_plays()). `device_id` is the PlayerDevice as a plain id,
    kept after the TV is removed. `facts` is JSON of what holds for the whole stretch (decoders,
    picture size, seconds to the first picture, the TV's name then, readings left out past the cap); `readings` is
    JSON {"keys": [...], "rows": [[...], ...]}, one row a reading, oldest first
    (output_feed.TV_READING_KEYS)."""
    __tablename__ = 'player_stretch_readings'
    __table_args__ = (db.Index('ix_player_stretch_readings_play', 'play_id'),)
    id        = db.Column(db.Integer, primary_key=True)
    play_id   = db.Column(db.Integer, nullable=False)
    position  = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    device_id = db.Column(db.Integer)
    facts     = db.Column(db.Text, nullable=False, default='{}', server_default=db.text("'{}'"))
    readings  = db.Column(db.Text, nullable=False)


class CommercialCheck(db.Model):
    """One look for commercials on one source of a channel a ChannelBin TV was watching: what the
    detector said of each second, and when it said it (app/commercials/live.py, dev/changelog/2476).
    A TV may turn its sound off by these answers. Kept 30 days to be measured by
    dev/tools/commercials_live_report.py and dev/tools/ad_check_live.py. Written about once a minute while it runs (`saved_at`) and once more at its end.

    `why` is what made it a sport, `recording_id` the recording whose file it was read from (a plain
    id, kept after the recording is deleted), `ended_why` a sentence. Seconds are counted from the
    first one checked. `keyframe_seconds` is the usual time between the pictures it can read and
    `keyframe_longest` the longest. The three JSON columns:

    - `programs`: [[second, title, start, stop, SportsEvent id]], each from the second it was seen at.
    - `answers`: {"is": one letter a second (s show, a commercial, b commercial beside the show), "sure":
      [the likeliest one's percent], "took": [seconds from when it had arrived to its answer]}.
    - `measures`: {"clock": [[second, seconds after started_at it had arrived]], every 10, "jumps": [[second,
      seconds the stream's own timestamps skipped there]], "pictures":
      what each TV said it was showing (live.PICTURE_KEYS), "presses": the sound turned back on or off and
      the pauses a TV made by itself (live.PRESS_KEYS), "load": the detector's whole process
      (live.LOAD_KEYS)}."""
    __tablename__ = 'commercial_checks'
    __table_args__ = (
        db.Index('ix_commercial_checks_started', 'started_at'),
        db.Index('ix_commercial_checks_channel', 'channel_id'),
    )
    id           = db.Column(db.Integer, primary_key=True)
    channel_id   = db.Column(db.Integer)
    channel_name = db.Column(db.String(255), nullable=False, default='', server_default=db.text("''"))
    account_id   = db.Column(db.Integer)
    recording_id = db.Column(db.Integer)
    why          = db.Column(db.String(60), nullable=False, default='', server_default=db.text("''"))
    started_at   = db.Column(db.DateTime, nullable=False)
    saved_at     = db.Column(db.DateTime, nullable=False)
    ended_at     = db.Column(db.DateTime)
    ended_why    = db.Column(db.Text)
    detector     = db.Column(db.String(60))
    seconds      = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    ad_seconds   = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    keyframe_seconds = db.Column(db.Float)
    keyframe_longest = db.Column(db.Float)
    programs     = db.Column(db.Text, nullable=False, default='[]', server_default=db.text("'[]'"))
    answers      = db.Column(db.Text, nullable=False)
    measures     = db.Column(db.Text, nullable=False)


# What the TVs of a guest's login may do about a channel with something wrong with it
# (OutputFeedLogin.guest_move, dev/changelog/2322).
GUEST_MOVE_OFF = 'off'          # not offered, and refused
GUEST_MOVE_SET = 'set'          # it moves with the owner's answer (guest_move_keep), whatever the TV sends
GUEST_MOVE_CHOOSE = 'choose'    # it moves with the answer picked on the TV, as the owner's TVs do
GUEST_MOVES = (GUEST_MOVE_OFF, GUEST_MOVE_SET, GUEST_MOVE_CHOOSE)


class OutputFeedLogin(db.Model):
    """One login to the IPTV output (app/output_feed.py, dev/changelog/1760). Every login is a
    row here, the owner's own included (dev/changelog/1781). This row says who may log in,
    whether they may right now, how many streams they may hold at once, which of the output's
    channels they get (`lineup`) or are kept from (`lineup_except`), which IPTV accounts their
    plays come from (`accounts`), and two
    things its player gets only on the web UI's port: being sent straight to the IPTV provider
    (`provider_direct`) and a refusal's whole reason (`full_refusals`).

    The password is plaintext for the reason dev/docs/DESIGN-output-feed.md 6.2 measured: an
    IPTV player sends it on every request, and a person types it into a TV with a remote, so it
    has to be readable back. It never reaches a page's source; the IPTV Output page reads it
    through its own reveal route. A username is unique."""
    __tablename__ = 'output_feed_logins'
    # AUTOINCREMENT: an id is never reused, so a play or a count kept in memory for a deleted
    # login can never be read as a later login's (output_feed._login_changes).
    __table_args__ = ({'sqlite_autoincrement': True},)
    id          = db.Column(db.Integer, primary_key=True)
    name        = db.Column(db.String(100), nullable=False, default='', server_default=db.text("''"))
    username    = db.Column(db.String(60), nullable=False, unique=True)
    password    = db.Column(db.String(60), nullable=False)
    enabled     = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    max_streams = db.Column(db.Integer, nullable=False, default=1, server_default=db.text('1'))
    created_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # The channels this login gets, as a JSON list of feed ids; NULL is everything the output
    # offers, a row added later included (output_feed.lineup_of(), dev/changelog/1764). A
    # picture-in-picture channel is stored as its own feed id and brings its swapped copy.
    lineup      = db.Column(db.Text)
    # The channels this login does not get, as a JSON list of feed ids; NULL is none. A row added
    # to the output later is included. Never a second meaning of `lineup`: a login gets a row
    # when `lineup` has it (or is NULL) and this does not; a save writes only one of the two
    # (output_feed.excluded_of(), dev/changelog/1787).
    lineup_except = db.Column(db.Text)
    # The IPTV accounts its plays come from, as a JSON list of account ids, in place of the
    # output's own `accounts` list; NULL is the output's list, whatever it is then
    # (output_feed.accounts_of(), dev/changelog/1765). Never written into the output's config.
    accounts    = db.Column(db.Text)
    # Whether its player may be sent straight to the IPTV provider's stream in redirect or mixed
    # mode, which hands that player the provider login. Never on the public port
    # (output_feed.relays_for, dev/changelog/1781).
    provider_direct = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    # Whether its player is told a refusal's whole sentence rather than only its kind. Never on
    # the public port (routes/output_feed.py::live, dev/changelog/1770, 1781).
    full_refusals   = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    # Whether a ChannelBin TV on this login may record (the player API's record routes) and
    # whether it may watch recordings (its recordings routes). Two flags with one meaning each,
    # off until the owner turns one on, and neither is read from `full_refusals`
    # (app/player_recordings.py, dev/changelog/2321).
    can_record           = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    can_watch_recordings = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    # Whether this login is someone else's rather than the owner's: one fact, never worked out
    # from what a guest may do, nor from `full_refusals` (dev/changelog/2322). What a guest's TVs
    # may do is a column per function, read only while `is_guest` is on: for a move, one of
    # GUEST_MOVES, and the answer given for them with GUEST_MOVE_SET, one of channel_avoids.KEEPS
    # (play_moves.move_rule()).
    is_guest        = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    guest_move      = db.Column(db.String(10), nullable=False, default=GUEST_MOVE_SET,
                                server_default=db.text("'set'"))
    guest_move_keep = db.Column(db.String(10), nullable=False, default='game',
                                server_default=db.text("'game'"))
    # How long after the viewer last picked something a ChannelBin TV on this login is asked "Are
    # you still watching?", in minutes; 0 never asks (output_feed.watch_over(), dev/changelog/2323).
    ask_after_minutes = db.Column(db.Integer, nullable=False, default=240, server_default=db.text('240'))
    # Whether a ChannelBin TV on this login may pause and rewind live TV, while that is switched
    # on for everyone (integrations.output_feed.rewind, dev/changelog/2453).
    can_rewind = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    # Its own order of the output's categories, as a JSON list of OutputCategory ids; NULL follows
    # everyone's (DESIGN-output-feed.md 16.6, dev/changelog/1804). Written only by
    # app/output_arrangement.py.
    category_order  = db.Column(db.Text)
    # How long its plays through ChannelBin have run, added to when each ends, and the last
    # moment it watched (a play's end, or a redirected tune-in, which adds no time): written only
    # by output_feed._write_plays(), in the commit that writes the play's line in Recent plays,
    # so they outlive that log's PLAY_LOG_DAYS. Keyed on the row, so a renamed login keeps them.
    # `watched_since` is when the count starts: the row's creation, or for a login made before
    # m165 the oldest line Recent plays still held then (dev/changelog/1858). Always written; it
    # is nullable only because SQLite cannot add a NOT NULL datetime column to a table in place.
    watched_seconds = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    last_watched_at = db.Column(db.DateTime)
    watched_since   = db.Column(db.DateTime, default=datetime.utcnow)


#: How an output category came to exist (OutputCategory.origin).
OUTPUT_CATEGORY_ARRIVED = 'arrived'   # a provider's category, a league's name, or one built in
OUTPUT_CATEGORY_MADE = 'made'         # the owner made it
OUTPUT_CATEGORY_DYNAMIC = 'dynamic'   # built on a channel collection (17, dev/changelog/2262)
#: The two built-in categories (OutputCategory.builtin), compared by this mark, never by name.
OUTPUT_BUILTIN_UNCATEGORIZED = 'uncategorized'
OUTPUT_BUILTIN_CHANNELBIN = 'channelbin'
#: What an arranged item's key names (OutputItem.item_kind).
OUTPUT_ITEM_FEED = 'feed'       # one feed row: item_id is its lineup key (output_feed.lineup_key)
OUTPUT_ITEM_LEAGUE = 'league'   # a league's numbered sports channels: item_id is the league's id
OUTPUT_ITEM_DYNAMIC = 'dynamic' # every channel of a dynamic category: item_id is the category's id
OUTPUT_ITEM_ENTRY = 'entry'     # one thing put in a category of the owner's own: item_id is its OutputEntry's id
#: How a list on the output is ordered (DESIGN-output-feed.md 16.10, dev/changelog/1866): the
#: categories (OutputArrangementState.category_sort) and a category's channels
#: (OutputCategory.item_sort). Manual is the stored positions.
OUTPUT_SORT_MANUAL = 'manual'
OUTPUT_SORT_PROVIDER = 'provider'   # the place the provider lists the stream at (channels only)
OUTPUT_SORT_NAME = 'name'
OUTPUT_SORT_ADDED = 'added'
OUTPUT_SORT_CHANGED = 'changed'     # categories only
OUTPUT_SORT_SCORE = 'score'         # channels only
OUTPUT_CATEGORY_SORTS = (OUTPUT_SORT_MANUAL, OUTPUT_SORT_NAME, OUTPUT_SORT_ADDED, OUTPUT_SORT_CHANGED)
OUTPUT_ITEM_SORTS = (OUTPUT_SORT_PROVIDER, OUTPUT_SORT_MANUAL, OUTPUT_SORT_NAME, OUTPUT_SORT_ADDED,
                     OUTPUT_SORT_SCORE)


class OutputCategory(db.Model):
    """One category on the IPTV output (app/output_arrangement.py, DESIGN-output-feed.md 16.2).
    Its id is the `category_id` an IPTV player is sent and caches, so AUTOINCREMENT keeps it from
    ever naming another category. An arrived category is identified by `source_key`, the name it
    arrives with normalized once (output_arrangement.source_key()). Written only by
    app/output_arrangement.py."""
    __tablename__ = 'output_categories'
    __table_args__ = ({'sqlite_autoincrement': True},)
    id           = db.Column(db.Integer, primary_key=True)
    origin       = db.Column(db.String(16), nullable=False)
    builtin      = db.Column(db.String(16))
    source_key   = db.Column(db.String(255), unique=True)
    source_name  = db.Column(db.String(255))
    # The owner's name for it; NULL sends source_name.
    name         = db.Column(db.String(100))
    position     = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # The last time reconcile() found something arriving under its name, to the hour.
    last_sent_at = db.Column(db.DateTime)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # Hidden from every IPTV player by the owner (16.10): nothing in it is sent, and its
    # channels' own switches are left alone. Its own meaning, never read as `on_output`.
    hidden       = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    # When it was renamed for everyone, or something arrived in it, left it or was moved in or
    # out: the categories' "Date changed" sort. Nullable only because SQLite cannot add a NOT
    # NULL datetime in place; migration 166 fills it.
    changed_at   = db.Column(db.DateTime, default=datetime.utcnow)
    # How its channels are ordered for everyone (OUTPUT_ITEM_SORTS); NULL for a category that has
    # no such setting (a league's, ChannelBin's own), whose channels keep their positions.
    item_sort     = db.Column(db.String(16))
    item_sort_dir = db.Column(db.Integer, nullable=False, default=1, server_default=db.text('1'))
    # Whether ChannelBin TV hides its channels that have nothing on, and how many hours before an
    # event one comes up (output_arrangement.tv_hides(), tv_hours()). NULL is nobody has chosen, so
    # a later rename of the category still decides. No other IPTV player reads either, and neither
    # is `hidden`.
    tv_hide_quiet   = db.Column(db.Boolean)
    tv_hours_before = db.Column(db.Integer)
    # Whether ChannelBin TV lists its sports channels by when their games start, on until the owner
    # turns it off. It is on for every category and means something only for the ones
    # output_arrangement.tv_sortable() names, so read it through tv_sorting().
    tv_sort_events  = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    # Whether ChannelBin TV names a sports channel's row after the game on it, and whether the ones
    # with the same game are one row. As tv_sort_events: read them through tv_games().
    tv_name_games   = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    tv_one_row      = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))


class OutputItem(db.Model):
    """One arranged item on the IPTV output: a feed row, or a league's numbered sports channels
    as one (DESIGN-output-feed.md 16.1). Its category is fixed when it is placed and only the
    owner moves it afterward. Deleted with the row it names (output_arrangement.forget_items()),
    since channel, group and league ids are reused. Written only by app/output_arrangement.py."""
    __tablename__ = 'output_items'
    __table_args__ = (db.UniqueConstraint('item_kind', 'item_id', name='uq_output_item'),
                      {'sqlite_autoincrement': True})
    id               = db.Column(db.Integer, primary_key=True)
    item_kind        = db.Column(db.String(16), nullable=False)
    item_id          = db.Column(db.Integer, nullable=False)
    category_id      = db.Column(db.Integer, db.ForeignKey('output_categories.id'), nullable=False)
    # Where it was first placed, for "put back where it arrived".
    home_category_id = db.Column(db.Integer, db.ForeignKey('output_categories.id'), nullable=False)
    position         = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # The owner's name for it (channels and groups only); NULL sends the real one.
    name             = db.Column(db.String(100))
    created_at       = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class OutputArrangementState(db.Model):
    """The one row of the output's arrangement that belongs to no category: how the categories
    are ordered for everyone (OUTPUT_CATEGORY_SORTS, DESIGN-output-feed.md 16.10). No row reads
    as Manual. Written only by app/output_arrangement.py."""
    __tablename__ = 'output_arrangement_state'
    id                = db.Column(db.Integer, primary_key=True)
    category_sort     = db.Column(db.String(16), nullable=False, default=OUTPUT_SORT_MANUAL,
                                  server_default=db.text("'manual'"))
    category_sort_dir = db.Column(db.Integer, nullable=False, default=1, server_default=db.text('1'))


class PlayerDevice(db.Model):
    """One TV paired with ChannelBin through the player API (app/player_api.py,
    dev/changelog/2292): a ChannelBin TV app that proved itself with a pairing code. It belongs
    to an IPTV output login, which holds everything it may watch; this row adds only who it is.
    The token itself is handed to the TV once and never stored: `token_hash` is its SHA-256.
    Written only by app/player_api.py, but for its two settings columns."""
    __tablename__ = 'player_devices'
    # AUTOINCREMENT: an id is never reused, so a play kept in memory for a removed TV can never
    # be read as a later TV's (RelaySession.device_id).
    __table_args__ = ({'sqlite_autoincrement': True},)
    id           = db.Column(db.Integer, primary_key=True)
    name         = db.Column(db.String(100), nullable=False)
    token_hash   = db.Column(db.String(64), nullable=False, unique=True)
    login_id     = db.Column(db.Integer, db.ForeignKey('output_feed_logins.id'), nullable=False, index=True)
    paired_at    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # When it last asked for anything, written at most once a minute (player_api.note_seen()),
    # the address it asked from and the app version it said it is.
    last_seen_at = db.Column(db.DateTime)
    last_address = db.Column(db.String(64))
    app_version  = db.Column(db.String(40))
    # The codecs this TV said it has decoders for, as JSON {"video": [...], "audio": [...]} in
    # ffprobe's names; NULL until it says (player_api.note_decoders()). What playback.offer()
    # judges a recording against in place of a browser's.
    decoders     = db.Column(db.Text)
    # What the TV is set to show, and which settings its app has, both as JSON and both written
    # only by app/player_settings.py (dev/changelog/2380). app_settings NULL: it never said.
    app_settings       = db.Column(db.Text)
    app_settings_offer = db.Column(db.Text)


class PlayerMessage(db.Model):
    """One message the owner sent to people watching on ChannelBin TV (app/player_messages.py, its
    only writer, dev/changelog/2325). `expires_at` NULL: shown until it is read."""
    __tablename__ = 'player_messages'
    # AUTOINCREMENT: a TV may still be showing a deleted message, and its answer must never
    # mark a later one read.
    __table_args__ = ({'sqlite_autoincrement': True},)
    id         = db.Column(db.Integer, primary_key=True)
    text       = db.Column(db.Text, nullable=False)
    sent_at    = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime)
    # ChannelBin's own word that it is about to restart, deleted by the start that follows
    # (player_messages.clear_restart_notices(), dev/changelog/2398).
    restart_notice = db.Column(db.Boolean, nullable=False, default=False, server_default='0')


class PlayerMessageTv(db.Model):
    """A TV a message was sent to, and when someone there answered it (NULL until then). Goes with
    its message and with its TV. Written only by app/player_messages.py."""
    __tablename__ = 'player_message_tvs'
    message_id = db.Column(db.Integer, db.ForeignKey('player_messages.id'), primary_key=True)
    device_id  = db.Column(db.Integer, db.ForeignKey('player_devices.id'), primary_key=True, index=True)
    read_at    = db.Column(db.DateTime)


class OutputLoginCategory(db.Model):
    """What one IPTV output login has of its own for one category (DESIGN-output-feed.md 16.6):
    its name, and its whole order inside the category as a JSON list of OutputItem ids. NULL
    follows everyone's; a row whose every field is NULL is deleted by the write that emptied it.
    Written only by app/output_arrangement.py."""
    __tablename__ = 'output_login_categories'
    __table_args__ = (db.UniqueConstraint('login_id', 'category_id', name='uq_output_login_category'),)
    id          = db.Column(db.Integer, primary_key=True)
    login_id    = db.Column(db.Integer, db.ForeignKey('output_feed_logins.id'), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('output_categories.id'), nullable=False)
    name        = db.Column(db.String(100))
    item_order  = db.Column(db.Text)


class OutputLoginItem(db.Model):
    """What one IPTV output login has of its own for one arranged item (16.6): its name (a
    channel's or group's only) and the category it is in. NULL follows everyone's; a row whose
    every field is NULL is deleted by the write that emptied it. Written only by
    app/output_arrangement.py."""
    __tablename__ = 'output_login_items'
    __table_args__ = (db.UniqueConstraint('login_id', 'item_id', name='uq_output_login_item'),)
    id          = db.Column(db.Integer, primary_key=True)
    login_id    = db.Column(db.Integer, db.ForeignKey('output_feed_logins.id'), nullable=False)
    item_id     = db.Column(db.Integer, db.ForeignKey('output_items.id'), nullable=False)
    name        = db.Column(db.String(100))
    category_id = db.Column(db.Integer, db.ForeignKey('output_categories.id'))


#: Where a channel a collection's search has matched stands (OutputDynamicMember.state,
#: DESIGN-output-feed.md 17.2). Written only by channel_collections.refresh(); a branch that reads
#: it names all four.
DYNAMIC_IN = 'in'                  # matches the search and clears the bar
DYNAMIC_UNDER_BAR = 'under_bar'    # matches, and its latest measurement is under the bar
DYNAMIC_WAITING = 'waiting'        # matches, and has never been measured
DYNAMIC_NO_MATCH = 'no_match'      # the search no longer finds it, or its provider stopped listing it
DYNAMIC_STATES = (DYNAMIC_IN, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, DYNAMIC_NO_MATCH)
#: How a dynamic category's channels are ordered for a player (OutputDynamicCategory.sort): never
#: by hand, since a channel that joins tomorrow has nobody to place it (17.3).
DYNAMIC_SORTS = (OUTPUT_SORT_NAME, OUTPUT_SORT_ADDED, OUTPUT_SORT_SCORE)
#: What ran a refresh (OutputCategoryChange.trigger, OutputDynamicCategory.refresh_trigger).
DYNAMIC_TRIGGER_SYNC = 'sync'
DYNAMIC_TRIGGER_EPG = 'epg'
DYNAMIC_TRIGGER_CHECK = 'check'
DYNAMIC_TRIGGER_HOURLY = 'hourly'
DYNAMIC_TRIGGER_EDIT = 'edit'
DYNAMIC_TRIGGER_DELETED = 'deleted'
DYNAMIC_TRIGGERS = (DYNAMIC_TRIGGER_SYNC, DYNAMIC_TRIGGER_EPG, DYNAMIC_TRIGGER_CHECK,
                    DYNAMIC_TRIGGER_HOURLY, DYNAMIC_TRIGGER_EDIT, DYNAMIC_TRIGGER_DELETED)
#: What happened to one channel in one history line (OutputCategoryChangeRow.kind, 17.11).
#: Joined and left are a channel coming into the collection and going out of it. Held and unheld
#: are one that stayed in it and that the bar of the category it is on the output as stopped
#: sending to players, or let through again (lines written before they existed say left and
#: joined for those). The others are a state a channel moved to while not sent.
DYNAMIC_CHANGE_JOINED = 'joined'
DYNAMIC_CHANGE_LEFT = 'left'
DYNAMIC_CHANGE_HELD = 'held'
DYNAMIC_CHANGE_UNHELD = 'unheld'
DYNAMIC_CHANGE_UNDER = 'under'
DYNAMIC_CHANGE_WAITING = 'waiting'
DYNAMIC_CHANGE_NO_MATCH = 'no_match'
DYNAMIC_CHANGE_KINDS = (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_HELD,
                        DYNAMIC_CHANGE_UNHELD, DYNAMIC_CHANGE_UNDER, DYNAMIC_CHANGE_WAITING,
                        DYNAMIC_CHANGE_NO_MATCH)


class ChannelCollection(db.Model):
    """A channel collection: a named set of channels a person keeps, filled by a saved channel
    search, by channels and channel groups added by hand, or both, with one health check of its
    own (DESIGN-collections.md 5, dev/changelog/2260). Its members are output_dynamic_members rows
    with `collection_id` set. It is never a guide row, has no format and no failover, and
    nothing records from it. Written only by app/channel_collections.py."""
    __tablename__ = 'channel_collections'
    __table_args__ = ({'sqlite_autoincrement': True},)
    id              = db.Column(db.Integer, primary_key=True)
    name            = db.Column(db.String(255), nullable=False)
    # SearchState.to_params(explicit=True) at the channel grain, as a dynamic category stores
    # its own; NULL for a collection filled only by hand.
    search_params   = db.Column(db.Text)
    refreshed_at    = db.Column(db.DateTime)
    refresh_trigger = db.Column(db.String(16))
    # Why the last refresh asked for is waiting (admission's words); NULL when none is.
    refresh_waiting = db.Column(db.String(255))
    # Why the stored search could not be run at the last refresh; NULL when it ran.
    refresh_error   = db.Column(db.String(255))
    created_at      = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # When the channels it holds last changed.
    changed_at      = db.Column(db.DateTime)
    # When the collection and its health check are to be deleted, naive UTC; NULL is never. A
    # person's answer, as ChannelGroup.delete_at is: written only by
    # channel_collections.set_delete_at().
    delete_at       = db.Column(db.DateTime)


class OutputDynamicCategory(db.Model):
    """What the IPTV output keeps for a category that is a channel collection put on the output
    (DESIGN-collections.md D5, 6, dev/changelog/2262), beside its output_categories row: which
    collection, how the category is named, the bar a channel must clear to be sent, and the
    order a player gets its channels in. The search, the members, the history and the health
    check are the collection's. One collection is on the output as at most one category.
    Written only by app/dynamic_categories.py."""
    __tablename__ = 'output_dynamic_categories'
    __table_args__ = (db.Index('uq_output_dynamic_categories_collection', 'collection_id', unique=True),)
    id              = db.Column(db.Integer, primary_key=True)
    category_id     = db.Column(db.Integer, db.ForeignKey('output_categories.id'), nullable=False,
                                unique=True)
    # Always set. Nullable only because SQLite cannot add a NOT NULL column in place;
    # migration 201 fills it.
    collection_id   = db.Column(db.Integer, db.ForeignKey('channel_collections.id'))
    # Whether the category takes its collection's name and follows a rename of it (D12). Off,
    # the name is the category's own and a rename of the collection leaves it alone. A
    # person's answer.
    name_follows    = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('1'))
    # The bar's three parts (17.7); none set is no bar, and every channel is sent.
    bar_alive       = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    bar_min_score   = db.Column(db.Integer)
    bar_min_height  = db.Column(db.Integer)
    sort            = db.Column(db.String(16), nullable=False, default=OUTPUT_SORT_NAME,
                                server_default=db.text("'name'"))
    sort_dir        = db.Column(db.Integer, nullable=False, default=1, server_default=db.text('1'))


class OutputDynamicMember(db.Model):
    """One channel (or channel group) a channel collection holds or has held
    (DESIGN-output-feed.md 17.2, DESIGN-collections.md 5.1). Its id, plus
    output_feed.DYNAMIC_FEED_BASE, is the feed id an IPTV player caches when the collection is
    on the IPTV output as a category, so AUTOINCREMENT
    keeps it from ever naming another channel and the row stays when the channel stops matching.
    Exactly one of provider_channel_id and group_id is set. A channel member is a provider
    channel, not one account's row of it (DESIGN-provider-lineups.md 3.2, dev/changelog/2036):
    `channel_id` is the row it shows as, its provider channel's lead carrier, a read-only SQL
    expression (below the class) that is NULL while no account carries the stream. "Is this a
    channel member" is asked of `provider_channel_id`, never of `channel_id`. `state`,
    `reason`, `state_since` and the two matched times are written only by
    channel_collections.refresh(); `left_out_at`, `added_at`, `check_off_at` and
    `output_off_at` are the owner's answers and the refresh never writes them. The row is
    deleted only with the last row of its channel, its group or its collection. The table
    keeps the name it had when a dynamic category owned its members."""
    __tablename__ = 'output_dynamic_members'
    __table_args__ = (db.UniqueConstraint('collection_id', 'provider_channel_id',
                                          name='uq_collection_member_provider_channel'),
                      db.UniqueConstraint('collection_id', 'group_id', name='uq_collection_member_group'),
                      db.Index('ix_output_dynamic_members_provider_channel', 'provider_channel_id'),
                      {'sqlite_autoincrement': True})
    id               = db.Column(db.Integer, primary_key=True)
    # The channel collection it is a member of. A category on the IPTV output that the
    # collection was put on reads these rows through it (output_dynamic_categories.collection_id,
    # dev/changelog/2262); the row never names a category. Always set: nullable only because
    # the column was added beside the category's own, which migration 201 then removed.
    collection_id    = db.Column(db.Integer, db.ForeignKey('channel_collections.id'))
    provider_channel_id = db.Column(db.Integer)
    group_id         = db.Column(db.Integer)
    state            = db.Column(db.String(16), nullable=False)
    reason           = db.Column(db.String(255))
    state_since      = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    first_matched_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_matched_at  = db.Column(db.DateTime)
    # When the owner left it out of the collection by hand; NULL when they did not.
    left_out_at      = db.Column(db.DateTime)
    # Whether the last refresh counted it as in: what the history has accounted for, so a
    # joined or left line is written once however the change came about. Never read to decide
    # what a player gets, which is `state`, `left_out_at` and `output_off_at`.
    sent             = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    # When the owner added this channel or group by hand; NULL for one the search matched.
    added_at         = db.Column(db.DateTime)
    # When the owner switched this member's health check off in its collection; NULL while it
    # is on. The collection's check lists it and skips it, and it stays a member
    # (DESIGN-collections.md D11). The owner's answer: the refresh never writes it.
    check_off_at     = db.Column(db.DateTime)
    # When the owner turned this channel off for IPTV players on the category its collection is
    # on the output as; NULL while it is on (DESIGN-collections.md D20). The category's answer
    # about players: it is never read as whether the channel is in the collection, the
    # collection's check never skips a channel because of it, and no refresh, sweep or upgrade
    # writes it. Written by dynamic_categories.set_output_off(), and carried to the kept row when
    # two members turn out to be one channel (channel_collections._carry_answers()).
    output_off_at    = db.Column(db.DateTime)

    def __init__(self, **kw):
        # `channel_id` is a read-only view of the provider channel's lead carrier; SQLAlchemy
        # would accept it here and store nothing.
        if 'channel_id' in kw:
            raise TypeError('OutputDynamicMember takes provider_channel_id, not channel_id')
        super().__init__(**kw)


# The id of the row a channel member shows as: its provider channel's lead carrier, NULL for
# a group member and while no account carries the stream. Read-only, so a query may select it
# or join a member to that row through it.
OutputDynamicMember.channel_id = db.column_property(
    db.select(ProviderChannel.lead_channel_id)
    .where(ProviderChannel.id == OutputDynamicMember.provider_channel_id)
    .correlate_except(ProviderChannel).scalar_subquery())


class OutputEntry(db.Model):
    """One thing a person put in a category of their own on the IPTV output
    (DESIGN-collections.md D23, app/output_listings.py, its only writer): a single channel (its
    provider channel), a merged channel or a channel collection. Exactly one of the three is set.
    It is a person's answer, so no refresh or sweep writes one; it is deleted by the person, or with
    what it names or its category. Its place in the category is its output_items row's, of kind
    `entry`."""
    __tablename__ = 'output_entries'
    __table_args__ = (db.UniqueConstraint('category_id', 'provider_channel_id', name='uq_output_entry_provider_channel'),
                      db.UniqueConstraint('category_id', 'group_id', name='uq_output_entry_group'),
                      db.UniqueConstraint('category_id', 'collection_id', name='uq_output_entry_collection'),
                      {'sqlite_autoincrement': True})
    id                  = db.Column(db.Integer, primary_key=True)
    category_id         = db.Column(db.Integer, db.ForeignKey('output_categories.id'), nullable=False)
    provider_channel_id = db.Column(db.Integer)
    group_id            = db.Column(db.Integer)
    collection_id       = db.Column(db.Integer, db.ForeignKey('channel_collections.id'))
    added_at            = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class OutputListing(db.Model):
    """One channel or merged channel a category of the owner's own lists, or has listed
    (DESIGN-collections.md D24, app/output_listings.py, its only writer). Its id, plus
    output_feed.LISTED_FEED_BASE or LISTED_GROUP_FEED_BASE, is the feed id an IPTV player caches for
    the channel in this category, so AUTOINCREMENT keeps it from ever naming another channel and the
    row stays when the channel leaves. Exactly one of provider_channel_id and group_id is set."""
    __tablename__ = 'output_listings'
    __table_args__ = (db.UniqueConstraint('category_id', 'provider_channel_id',
                                          name='uq_output_listing_provider_channel'),
                      db.UniqueConstraint('category_id', 'group_id', name='uq_output_listing_group'),
                      db.Index('ix_output_listings_provider_channel', 'provider_channel_id'),
                      {'sqlite_autoincrement': True})
    id                  = db.Column(db.Integer, primary_key=True)
    category_id         = db.Column(db.Integer, db.ForeignKey('output_categories.id'), nullable=False)
    provider_channel_id = db.Column(db.Integer)
    group_id            = db.Column(db.Integer)
    # The entry that brings it, NULL once nothing does: whether the category lists it now.
    # Worked out by output_listings.sync(), with when it left and why.
    entry_id            = db.Column(db.Integer, db.ForeignKey('output_entries.id'))
    left_at             = db.Column(db.DateTime)
    reason              = db.Column(db.String(255))
    # The owner's answers for this place alone: its name to an IPTV player (NULL sends the real
    # one), and when it was turned off for players (NULL while it is on). sync() never writes them.
    name                = db.Column(db.String(100))
    off_at              = db.Column(db.DateTime)
    # Whether the category's bar holds it back, for one a collection brings (D25): DYNAMIC_UNDER_BAR
    # or DYNAMIC_WAITING, NULL while it does not, with why and since when. Worked out by sync(). Its
    # own meaning: never the switch above, and never whether the category lists it.
    held_state          = db.Column(db.String(16))
    held_reason         = db.Column(db.String(255))
    held_since          = db.Column(db.DateTime)
    created_at          = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class OutputCategoryBar(db.Model):
    """The bar of a category of the owner's own (DESIGN-collections.md D25): what a channel one of its
    collections brings must clear to be sent. No row is no bar. A category built on a collection
    keeps its bar on its own settings row (OutputDynamicCategory), read by the same
    dynamic_categories.bar_of(). Written only by app/output_listings.py."""
    __tablename__ = 'output_category_bars'
    category_id    = db.Column(db.Integer, db.ForeignKey('output_categories.id'), primary_key=True)
    bar_alive      = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    bar_min_score  = db.Column(db.Integer)
    bar_min_height = db.Column(db.Integer)


class OutputCategoryChange(db.Model):
    """One line of a channel collection's history: a refresh that changed what it holds
    (DESIGN-output-feed.md 17.11, DESIGN-collections.md D16). The counts are what happened
    then; the rows name each channel. The table keeps the name it had when a category owned
    its history. Written only by app/channel_collections.py."""
    __tablename__ = 'output_category_changes'
    __table_args__ = (db.Index('ix_output_category_changes_collection_at', 'collection_id', 'at'),)
    id              = db.Column(db.Integer, primary_key=True)
    # The channel collection whose history line this is. Always set, nullable as a member's is.
    collection_id   = db.Column(db.Integer, db.ForeignKey('channel_collections.id'))
    at              = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    trigger         = db.Column(db.String(16), nullable=False)
    trigger_label   = db.Column(db.String(255))
    joined          = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    left            = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # Every channel the line names as waiting for a check: a new match, and one already matched
    # that moved to waiting while a player was not sent it (dev/changelog/1871).
    new_waiting     = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    no_longer_match = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))


class OutputCategoryChangeRow(db.Model):
    """One channel or channel group in one history line (17.11). It keeps the channel's id and
    its name as it was, never the member row, so it outlives the member and the channel it
    describes. `group_id` marks a row that was a channel group (17.13) and is kept after the
    group is deleted: it is never joined to a group, whose id can be issued again."""
    __tablename__ = 'output_category_change_rows'
    __table_args__ = (db.Index('ix_output_category_change_rows_change', 'change_id', 'kind'),)
    id         = db.Column(db.Integer, primary_key=True)
    change_id  = db.Column(db.Integer, db.ForeignKey('output_category_changes.id'), nullable=False)
    channel_id = db.Column(db.Integer)
    group_id   = db.Column(db.Integer)
    name       = db.Column(db.String(255), nullable=False)
    kind       = db.Column(db.String(16), nullable=False)
    reason     = db.Column(db.String(255))


class SportsTeam(db.Model):
    """A team's names, read again about once a week (6.2). No league column: a team can be in more
    than one competition, and which league it plays in is read from its events."""
    __tablename__ = 'sports_teams'
    id             = db.Column(db.Integer, primary_key=True)
    tsdb_id        = db.Column(db.Integer, nullable=False, unique=True)
    full_name      = db.Column(db.String(255), nullable=False)
    names          = db.Column(db.Text, nullable=False, default='[]', server_default=db.text("'[]'"))
    # Names a person added on the league page, as a JSON list. Kept apart from `names`, which every
    # lookup rewrites from TheSportsDB, and written only by sports_match.set_team_names().
    own_names      = db.Column(db.Text, nullable=False, default='[]', server_default=db.text("'[]'"))
    city           = db.Column(db.String(255))
    last_looked_up = db.Column(db.DateTime)
    # strColour1-3 as lowercase `#rrggbb`, each NULL when TheSportsDB has none ('' as measured) or
    # sends something that is not a color. Drawn by app/sports_screen.py::side_colors().
    color1         = db.Column(db.String(7))
    color2         = db.Column(db.String(7))
    color3         = db.Column(db.String(7))
    # strTeamShort, NULL when '' (measured 2026-11-13: Forfar Athletic has none).
    short_name     = db.Column(db.String(32))
    # strBadge. The download is the sports_images row for this address, as a recording's poster's is.
    badge_url      = db.Column(db.Text)


class SportsFetch(db.Model):
    """One thing the worker fetches, which is the queue itself (4). A first fill is a set of these
    written before the first call, so what is left to do is recorded rather than inferred and a
    restart resumes it. NULL last_at means it has never run; NULL next_due_at means nothing is left
    to ask, such as a round whose games have all been played."""
    __tablename__ = 'sports_fetches'
    id             = db.Column(db.Integer, primary_key=True)
    target         = db.Column(db.String(64), nullable=False, unique=True)
    kind           = db.Column(db.String(16), nullable=False)
    league_id      = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False, index=True)
    next_due_at    = db.Column(db.DateTime, index=True)
    last_at        = db.Column(db.DateTime)
    outcome        = db.Column(db.String(16))
    reason         = db.Column(db.Text)
    row_count      = db.Column(db.Integer)
    prev_row_count = db.Column(db.Integer)
    # Rows the last answer carried that failed validation at import, named on the league's page.
    dropped_count  = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # When this row started failing; NULL when its last answer was good. It is what lets a page say
    # "since Nov 3" instead of only "just now".
    failing_since  = db.Column(db.DateTime)


class SportsState(db.Model):
    """The worker's one row: stored so that a restart cannot burst."""
    __tablename__ = 'sports_state'
    id                   = db.Column(db.Integer, primary_key=True)
    next_call_at         = db.Column(db.DateTime)
    last_call_at         = db.Column(db.DateTime)
    # Seconds between calls while backing off a 429; 0 when not backing off.
    backoff_seconds      = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    clean_calls          = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # This install's own time of day for its daily round, so installs do not all call at once.
    daily_offset_seconds = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    last_pruned_at       = db.Column(db.DateTime)
    # The matcher's last run, and a sentence on what it did or what it is waiting for (6.6).
    last_match_at        = db.Column(db.DateTime)
    match_note           = db.Column(db.Text)


# An outside source's copy of a game, beside TheSportsDB's (DESIGN-sports-data.md 19, dev/changelog/2066).
# ESPN is the only source built; every table below is keyed by `source` so a third needs no schema change.
SPORTS_SOURCE_ESPN = 'espn'
# One more outcome beside TheSportsDB's (19.8): JSON whose shape no longer reads as a schedule.
SPORTS_FETCH_CHANGED = 'changed'
# What a source fetch asks for: one US Eastern day of a league, or a racing series' season.
SOURCE_FETCH_DAY = 'day'
SOURCE_FETCH_SEASON = 'season'
# What ESPN says about a game right now (19.6), ChannelBin's own words, every branch naming each.
SOURCE_GAME_SCHEDULED = 'scheduled'
SOURCE_GAME_IN_PROGRESS = 'in_progress'
SOURCE_GAME_FINAL = 'final'
SOURCE_GAME_POSTPONED = 'postponed'
SOURCE_GAME_CANCELED = 'canceled'
SOURCE_GAME_DELAYED = 'delayed'
SOURCE_GAME_UNKNOWN = 'unknown'
# How a source game is tied to a TheSportsDB game (19.3), best first.
SOURCE_TIE_TEAMS = 'teams'
SOURCE_TIE_ONE_TEAM = 'one_team'
SOURCE_TIE_SESSION = 'session'
# Which kind of call a source call was, for its daily count (sports_source_call_days): a day or
# season of the schedule, or one asked early because a game something acts on was near its end
# (DESIGN-sports-data.md 19.12, dev/changelog/2081).
SOURCE_CALL_SCHEDULE = 'schedule'
SOURCE_CALL_LIVE = 'live'


class SportsSourceGame(db.Model):
    """One game as an outside source lists it, tied to at most one TheSportsDB game by its event id
    (never the local sports_events.id, which is reissued). Written only by app/sports_espn.py. The
    parser keeps a list of what it reads, so no score ever reaches a column (19.7)."""
    __tablename__ = 'sports_source_games'
    __table_args__ = (
        db.UniqueConstraint('source', 'source_id', 'session', name='uq_sports_source_games_id'),
        db.Index('ix_sports_source_games_tie', 'source', 'tsdb_event_id', unique=True,
                 sqlite_where=db.text('tsdb_event_id IS NOT NULL')),
        db.Index('ix_sports_source_games_league_start', 'league_id', 'start_at'),
    )
    id              = db.Column(db.Integer, primary_key=True)
    source          = db.Column(db.String(16), nullable=False)
    source_id       = db.Column(db.String(32), nullable=False)
    league_id       = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False)
    # '' for a matchup; a racing session's kind and number ('practice 1', 'qualifying', 'race'), one
    # row per session (sports_match.SESSION_* words).
    session         = db.Column(db.String(32), nullable=False, default='', server_default=db.text("''"))
    start_at        = db.Column(db.DateTime, nullable=False)
    name            = db.Column(db.String(255), nullable=False)
    home_team_id    = db.Column(db.String(32))
    away_team_id    = db.Column(db.String(32))
    home_name       = db.Column(db.String(255))
    away_name       = db.Column(db.String(255))
    venue           = db.Column(db.String(255))
    city            = db.Column(db.String(255))
    state           = db.Column(db.String(16), nullable=False)
    state_seen_at   = db.Column(db.DateTime, nullable=False)
    # The source's own status name, kept only when it could not be read (state unknown).
    raw_status      = db.Column(db.String(64))
    # JSON [{name, kind, market}], kind TV / Streaming / Radio, market National / Home / Away.
    networks        = db.Column(db.Text, nullable=False, default='[]', server_default=db.text("'[]'"))
    season_kind     = db.Column(db.String(16))
    # A bowl game's bowl, as the source names it (`Union Home Mortgage Gasparilla Bowl`): the one
    # thing read out of the source's note, and only when the note is a bowl's name and nothing
    # more (sports_espn.bowl_name(), DESIGN-sports-data.md 19.7).
    bowl            = db.Column(db.String(255))
    first_seen      = db.Column(db.DateTime, nullable=False)
    last_seen       = db.Column(db.DateTime, nullable=False)
    # The queue row (its target) whose answer last listed this game. Only that row's next good
    # answer can mark it missing, so a game ESPN files under another day than its start's is never
    # read as gone by the day its start falls in.
    listed_by       = db.Column(db.String(64))
    # Missing from a good answer of the row that listed it: kept MISSING_KEEP_DAYS, since a game that
    # moved days would otherwise lose its tie.
    missing_since   = db.Column(db.DateTime)
    tsdb_event_id   = db.Column(db.Integer)
    tie_kind        = db.Column(db.String(16))
    # The tie, or why there is none, as a sentence a person reads.
    tie_reason      = db.Column(db.Text)
    # The first and the last answer that said the game was under way (in progress or delayed),
    # for its outcome row (19.12).
    on_first_seen   = db.Column(db.DateTime)
    on_last_seen    = db.Column(db.DateTime)


class SportsSourceOutcome(db.Model):
    """What happened to one source game, written once when an answer first says it is over, postponed
    or canceled, and never changed after: the starts each source and the guide gave it, when it was
    last seen under way and first seen over, how far it was held on, and whether a recording or a
    sports channel was acting on it. Kept OUTCOME_KEEP_DAYS, past the games themselves, so a month
    of it can be read back (DESIGN-sports-data.md 19.12, dev/changelog/2081). Written only by
    app/sports_espn.py."""
    __tablename__ = 'sports_source_outcomes'
    __table_args__ = (db.UniqueConstraint('source', 'source_id', 'session', 'outcome',
                                          name='uq_sports_source_outcomes_game'),)
    id              = db.Column(db.Integer, primary_key=True)
    source          = db.Column(db.String(16), nullable=False)
    source_id       = db.Column(db.String(32), nullable=False)
    session         = db.Column(db.String(32), nullable=False, default='', server_default=db.text("''"))
    league_id       = db.Column(db.Integer, nullable=False)
    # SOURCE_GAME_FINAL, _POSTPONED or _CANCELED.
    outcome         = db.Column(db.String(16), nullable=False)
    written_at      = db.Column(db.DateTime, nullable=False)
    tsdb_event_id   = db.Column(db.Integer)
    source_start    = db.Column(db.DateTime, nullable=False)
    tsdb_start      = db.Column(db.DateTime)
    guide_start     = db.Column(db.DateTime)
    # The latest end among the game's own guide listings (no replays), as listed.
    listing_end     = db.Column(db.DateTime)
    on_first_seen   = db.Column(db.DateTime)
    on_last_seen    = db.Column(db.DateTime)
    # The answer before the one that said it was over: the real end lies between the two.
    seen_before     = db.Column(db.DateTime)
    over_seen       = db.Column(db.DateTime, nullable=False)
    # sports_events.espn_on_until when it was over: how far it was held on.
    on_until        = db.Column(db.DateTime)
    recorded        = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    carried         = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))


class SportsSourceCallDay(db.Model):
    """How many calls a source was sent on one US Eastern day, by kind (SOURCE_CALL_*), counted as
    each call is stored. Add-only, kept OUTCOME_KEEP_DAYS (19.12, dev/changelog/2081)."""
    __tablename__ = 'sports_source_call_days'
    __table_args__ = (db.UniqueConstraint('source', 'day', 'kind', name='uq_sports_source_call_days'),)
    id     = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(16), nullable=False)
    day    = db.Column(db.Date, nullable=False)
    kind   = db.Column(db.String(16), nullable=False)
    calls  = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))


class SportsSourceTeam(db.Model):
    """A team as a source names it, and the TheSportsDB team it was learned to be (19.3 step 2). The
    names come with every game, so this table costs no calls."""
    __tablename__ = 'sports_source_teams'
    __table_args__ = (db.UniqueConstraint('source', 'league_id', 'source_team_id', name='uq_sports_source_teams_id'),)
    id             = db.Column(db.Integer, primary_key=True)
    source         = db.Column(db.String(16), nullable=False)
    league_id      = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False)
    source_team_id = db.Column(db.String(32), nullable=False)
    names          = db.Column(db.Text, nullable=False, default='[]', server_default=db.text("'[]'"))
    tsdb_team_id   = db.Column(db.Integer)
    # The game the TheSportsDB team was learned from, as a sentence.
    learned_from   = db.Column(db.Text)


class SportsSourceFetch(db.Model):
    """One thing a source is asked, its own queue beside sports_fetches (which is TheSportsDB's alone,
    and read as such by every page). Same columns and meaning: NULL last_at never run, NULL next_due_at
    nothing left to ask. Written only by app/sports_espn.py."""
    __tablename__ = 'sports_source_fetches'
    id             = db.Column(db.Integer, primary_key=True)
    source         = db.Column(db.String(16), nullable=False)
    # `espn:<league id>:<YYYYMMDD>` for a day, `espn:<league id>:<YYYY>` for a season.
    target         = db.Column(db.String(64), nullable=False, unique=True)
    kind           = db.Column(db.String(16), nullable=False)
    league_id      = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False, index=True)
    next_due_at    = db.Column(db.DateTime, index=True)
    last_at        = db.Column(db.DateTime)
    outcome        = db.Column(db.String(16))
    reason         = db.Column(db.Text)
    row_count      = db.Column(db.Integer)
    dropped_count  = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    failing_since  = db.Column(db.DateTime)
    # Brought forward because a game something acts on is near its end (19.12): the call counts as
    # live, and the hourly plan leaves the row due even when its day is past.
    live_due       = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))


class SportsSourceState(db.Model):
    """A source's own pace, one row per source (19.5): TheSportsDB's is sports_state. Stored so a
    restart cannot burst, and so a refused source never slows the other."""
    __tablename__ = 'sports_source_state'
    id               = db.Column(db.Integer, primary_key=True)
    source           = db.Column(db.String(16), nullable=False, unique=True)
    next_call_at     = db.Column(db.DateTime)
    last_call_at     = db.Column(db.DateTime)
    backoff_seconds  = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    clean_calls      = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # Refusals in a row; five pause the source (19.8).
    refusals         = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # While paused, one call at the end of each pause sees whether it answers again.
    paused_until     = db.Column(db.DateTime)
    pause_seconds    = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # The last refusal's words, and when the refusals began, for the banner.
    refused_since    = db.Column(db.DateTime)
    refused_reason   = db.Column(db.Text)
    # The last answer whose shape changed, and what went dark (19.8), shown for a day.
    changed_at       = db.Column(db.DateTime)
    changed_note     = db.Column(db.Text)
    # When the days asked were last brought up to date with today and the guide's reach.
    planned_at       = db.Column(db.DateTime)


class SportsEvent(db.Model):
    """A real event as TheSportsDB lists it. `start_at` is stored as given, naive UTC and NULL when
    absent, and judged when read (DESIGN-sports-data.md 7): 00:00 is a real 7pm ET in one league and
    a placeholder in another. It is a fourth time, never written into a Recording's own."""
    __tablename__ = 'sports_events'
    __table_args__ = (db.Index('ix_sports_events_league_start', 'league_id', 'start_at'),)
    id               = db.Column(db.Integer, primary_key=True)
    tsdb_id          = db.Column(db.Integer, nullable=False, unique=True)
    league_id        = db.Column(db.Integer, db.ForeignKey('sports_leagues.id'), nullable=False)
    season           = db.Column(db.String(32))
    round            = db.Column(db.Integer)
    name             = db.Column(db.String(255), nullable=False)
    # 0 on both is a field event such as a race: no teams at all (6.1).
    home_team_id     = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    away_team_id     = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    home_name        = db.Column(db.String(255))
    away_name        = db.Column(db.String(255))
    venue            = db.Column(db.String(255))
    city             = db.Column(db.String(255))
    start_at         = db.Column(db.DateTime)
    local_date       = db.Column(db.Date)
    status           = db.Column(db.String(16))
    postponed        = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    poster_url       = db.Column(db.Text)
    thumb_url        = db.Column(db.Text)
    first_seen       = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen        = db.Column(db.DateTime, default=datetime.utcnow)
    # A stored event missing from a good answer: kept 7 days, since it may have moved rounds.
    missing_since    = db.Column(db.DateTime)
    previous_start   = db.Column(db.DateTime)
    start_changed_at = db.Column(db.DateTime)
    # The start the matcher gives the game from the guide (7): for a matchup the listed start that
    # sports_match._guide_start() ranks first, for a field event its earliest race row, and
    # TheSportsDB's own start while guide_behind_start is set. NULL until the matcher has found the
    # event in the guide. Shown beside start_at when the two disagree, and never written into it.
    guide_start      = db.Column(db.DateTime)
    guide_channels   = db.Column(db.Integer)
    # The start the guide still lists after TheSportsDB moved the game and the guide did not follow:
    # its listings sit at TheSportsDB's previous start and none at the new one. guide_start is then
    # TheSportsDB's start, which wins, and a sports channel plays those listings moved by
    # guide_start - guide_behind_start (dev/changelog/1623). NULL otherwise. Written only by
    # app/sports_match.py, in the same commit as guide_start.
    guide_behind_start = db.Column(db.DateTime)
    # Which of the league's numbered feed channels carries this event, NULL until it is placed.
    # Written only by app/sports_feed.py::place_league_events(), one game per number per day
    # (dev/changelog/1684). It moves a game inside the guide the output sends only off a collision:
    # TheSportsDB moving it onto another game's time on the same number by more than
    # sports_feed.COLLISION (dev/changelog/1529); one past the guide, which no IPTV player has
    # cached, also when it does not fit its number's day.
    feed_number      = db.Column(db.Integer)
    # The collision move place_league_events() makes, kept so the league page can say it
    # (dev/changelog/1587): when the game was placed again, the number it left, and the id of the
    # game whose time it had come to share. All NULL for a game that never moved; a later move
    # keeps the first number left and overwrites the other two. Written only there.
    feed_moved_at    = db.Column(db.DateTime)
    feed_moved_from  = db.Column(db.Integer)
    feed_moved_by    = db.Column(db.Integer)
    # Start broadcast, first named Go live now (app/sports_feed.py::set_live_now(), dev/changelog/1530,
    # 1644): a person said this game is on early, so every sports channel carrying it plays it ahead
    # of its window until `live_now_until`, fixed when the button is pressed so a game moved to next
    # week cannot bring it back. Written by that person's button and nothing else; the schedule update never touches it.
    live_now_at      = db.Column(db.DateTime)
    live_now_until   = db.Column(db.DateTime)
    # The last check of the game's channels (app/game_check.py, dev/changelog/1806): when it
    # ended, and what it found in words, JSON {summary, recording_id, manual}. Written only by
    # game_check.note_event_pass(); the automatic check of a game nobody records reads the time
    # so it checks a game once, and the game's channel list shows both.
    channel_check_at = db.Column(db.DateTime)
    channel_check    = db.Column(db.Text)
    # What ESPN's tied game says, copied here so every reader of a game's window reads it without a
    # join (DESIGN-sports-data.md 19.12, dev/changelog/2081). Written only by app/sports_espn.py,
    # cleared when ESPN is turned off for the league or the install. `espn_on_until` is when the
    # game is held on until, 30 minutes past the last answer that said it was under way, and only
    # ever moves later; sports_times.kept_on() is its one reader. `espn_called_off` is
    # SOURCE_GAME_POSTPONED or _CANCELED from an answer that never saw the game under way, cleared by
    # a later answer and a day after it was seen; sports_times.called_off() is its one reader.
    espn_on_seen_at    = db.Column(db.DateTime)
    espn_on_until      = db.Column(db.DateTime)
    espn_called_off    = db.Column(db.String(16))
    espn_called_off_at = db.Column(db.DateTime)
    # How the game was first found: the SPORTS_KIND_* of the call whose answer first stored it, and
    # that call's queue target, which for SPORTS_KIND_ESPN_SEARCH names ESPN's game. Set once, when the
    # row is made, and never changed (DESIGN-sports-data.md 19.13, dev/changelog/2082). NULL for a game
    # stored before this was recorded: that is not known, and never guessed.
    found_by           = db.Column(db.String(16))
    found_via          = db.Column(db.String(96))
    # The result, from an answer that says the event is over: a game's score, or a race's finishing
    # order as JSON (sports_results.read_race()). Shown on the Up next channels while their switch is
    # on and nowhere else. `result_tries` and `result_next_at` are the asks made for one still missing.
    home_score         = db.Column(db.Integer)
    away_score         = db.Column(db.Integer)
    race_result        = db.Column(db.Text)
    result_tries       = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    result_next_at     = db.Column(db.DateTime)


# A match's strength, kind and airing (DESIGN-sports-data.md 6, 9).
SPORTS_MATCH_STRONG = 'strong'
SPORTS_MATCH_WEAK = 'weak'
SPORTS_MATCH_KIND_GUIDE = 'guide'
SPORTS_MATCH_KIND_CHANNEL_NAME = 'channel_name'
# A channel named for one of a game's teams, which says nothing about which game it has: always
# weak, and a kind of its own so that nothing that takes a game from a channel's name reads it.
SPORTS_MATCH_KIND_TEAM_CHANNEL = 'team_channel'
SPORTS_AIRING_FIRST = 'first'
SPORTS_AIRING_REPLAY = 'replay'
# Doubt. Never skipped by anything (6.5).
SPORTS_AIRING_UNKNOWN = 'unknown'


class SportsMatch(db.Model):
    """One guide listing, or one channel's name, that the provider's text says is this event
    (app/sports_match.py, DESIGN-sports-data.md 9). What the text claims, not what the stream carries.

    A match is of a provider channel, never of one account's row of it (`provider_channel_id`,
    DESIGN-provider-lineups.md 3.2, dev/changelog/2044): one game on one stream is one match
    however many accounts carry it, and a provider channel's id is never reused, so a match
    outlives any one row and goes only with the last row of its stream
    (sports_match.forget_provider_channels()). `channel_id` and `channel` are read-only views of
    the provider channel's lead carrier, for a page that names the channel; a reader that needs the
    rows carrying a game asks sports_match.on_carriers().

    Never anchored on an EPGEntry id, since an import deletes and rewrites listings: a guide match is
    the event, the provider channel, the program's start and its title_key; a channel-name match is
    the event and the provider channel, since a name changes on every sync, read from whichever of
    the stream's rows names the game best, and a team channel's is the same pair. Each is a partial
    unique index (migrations 183 and 223). A row
    the matcher stops finding is marked gone, not deleted; a person's rejection stays until the
    event is pruned."""
    __tablename__ = 'sports_matches'
    __table_args__ = (
        db.Index('uq_sports_matches_guide', 'event_id', 'provider_channel_id', 'program_start_time', 'title_key',
                 unique=True, sqlite_where=db.text("kind = 'guide'")),
        db.Index('uq_sports_matches_channel', 'event_id', 'provider_channel_id',
                 unique=True, sqlite_where=db.text("kind = 'channel_name'")),
        db.Index('uq_sports_matches_team', 'event_id', 'provider_channel_id',
                 unique=True, sqlite_where=db.text("kind = 'team_channel'")),
        db.Index('ix_sports_matches_provider_channel', 'provider_channel_id'),
        db.Index('ix_sports_matches_avoid', 'avoid_id', sqlite_where=db.text('avoid_id IS NOT NULL')),
    )
    id                 = db.Column(db.Integer, primary_key=True)
    event_id           = db.Column(db.Integer, db.ForeignKey('sports_events.id'), nullable=False)
    provider_channel_id = db.Column(db.Integer, nullable=False)
    kind               = db.Column(db.String(16), nullable=False)
    program_start_time = db.Column(db.DateTime)
    program_stop_time  = db.Column(db.DateTime)
    title_key          = db.Column(db.String(512))
    episode_key        = db.Column(db.String(512), nullable=False, default='', server_default=db.text("''"))
    program_title      = db.Column(db.String(512))
    program_sub_title  = db.Column(db.String(512))
    strength           = db.Column(db.String(8), nullable=False)
    airing             = db.Column(db.String(8), nullable=False)
    # Why, as a sentence a person reads.
    reason             = db.Column(db.Text, nullable=False)
    first_seen         = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen          = db.Column(db.DateTime, default=datetime.utcnow)
    gone_since         = db.Column(db.DateTime)
    rejected_at        = db.Column(db.DateTime)
    # The ChannelAvoid that wrote rejected_at, so its Undo takes back its own rows and no others.
    # NULL on a rejection made with Wrong match before answers were kept. Written by
    # app/channel_avoids.py and by the matcher applying a standing answer
    # (sports_match._apply_answer, dev/changelog/1889).
    avoid_id           = db.Column(db.Integer)

    def __init__(self, **kwargs):
        # `channel_id` is a read-only view of the provider channel's lead carrier; SQLAlchemy
        # would accept it here and store nothing.
        if 'channel_id' in kwargs:
            raise TypeError('SportsMatch takes provider_channel_id: a match is of a provider '
                            'channel, not of one account\'s row of it')
        super().__init__(**kwargs)


# The id of the row a match's provider channel shows as: its lead carrier, NULL while no account
# carries the stream. A read-only SQL expression for a page that names the channel. It is NOT how
# "which rows carry this game" is asked: that is sports_match.on_carriers(), which compares
# `provider_channel_id` and is true of every account's row.
SportsMatch.channel_id = db.column_property(
    db.select(ProviderChannel.lead_channel_id)
    .where(ProviderChannel.id == SportsMatch.provider_channel_id)
    .correlate_except(ProviderChannel).scalar_subquery())


class ChannelAvoid(db.Model):
    """A person's answer that a channel stays off games: Remove on a game's listings, or "Problem
    with this channel?" on a play, live or in the IPTV output's history (dev/changelog/2018),
    with why (app/channel_avoids.py, dev/changelog/1889). The one writer is channel_avoids.py.

    `reach` says which rows it covers: REACH_STREAM is every copy of the channel's provider
    stream, read live from the stored fold whenever it is applied, never a stored list of copies,
    so a copy that joins the stream later is covered too; REACH_ONE is this row alone. `scope`
    says which games: one game (`event_id`), a league (`league_id`), a sport (`sport`, the
    league's SportsLeague.sport) or every game. The matcher applies a standing answer to every
    listing it covers by writing that listing's SportsMatch.rejected_at and avoid_id, so every
    reader of a match honors it with no change. Deleted with its channel, with its game when the
    game is pruned and with its league; a sport or every-game answer outlives every league.
    AUTOINCREMENT because SportsMatch.avoid_id names a row by id."""
    __tablename__ = 'channel_avoids'
    __table_args__ = (
        db.Index('ix_channel_avoids_channel', 'channel_id'),
        db.Index('ix_channel_avoids_event', 'event_id'),
        {'sqlite_autoincrement': True},
    )
    id         = db.Column(db.Integer, primary_key=True)
    channel_id = db.Column(db.Integer, nullable=False)
    reach      = db.Column(db.String(8), nullable=False)
    scope      = db.Column(db.String(8), nullable=False)
    event_id   = db.Column(db.Integer)
    league_id  = db.Column(db.Integer)
    sport      = db.Column(db.String(64))
    reason     = db.Column(db.String(16), nullable=False)
    note       = db.Column(db.Text)
    source     = db.Column(db.String(8), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class EventCategory(db.Model):
    """A category whose PPV, event and team answer is not only its name's (app/event_categories.py,
    its one writer, DESIGN-sports-data.md 20.2). By name, not per account, the way the name test reads
    one, and kept while no account has the category, since the same name often comes back. Read
    through event_channels.is_event_category(), never from here."""
    __tablename__ = 'event_categories'
    __table_args__ = (db.UniqueConstraint('category_name', name='uq_event_category'),)
    id            = db.Column(db.Integer, primary_key=True)
    category_name = db.Column(db.String(255), nullable=False)
    # What a person said, either way. NULL is nobody has: the name decides, then the guide. Only a
    # person's own Add, Remove or Put back writes it.
    answer        = db.Column(db.Boolean)
    # More than half its channels' guides carried an event marker when last counted. Only ever set for
    # a category the name test misses.
    by_guide      = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    # How many times the answer in force has changed, and that count as it was when the checks on
    # record last followed it. Where the two differ the re-marking is owed, and a restart finds that
    # here. A count and not the answer itself, so an answer given and taken back is owed too: a check
    # that finished in between was marked by it.
    changes         = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    settled_changes = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    created_at    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class GameChannelMark(db.Model):
    """A provider stream a person said is wrong for one game, whose like go after the game's other
    channels (app/channel_likeness.py, its one writer, dev/changelog/2425). Written beside whatever
    else the answer keeps, and only while the setting and the dialog's switch are on. `channel_keys`
    is a JSON list of what says which channel it was (channel_likeness.keys()) when it was marked, so
    the row outlives the channel's own. `avoid_id` is the ChannelAvoid the same press kept, if it
    kept one, and goes with it: each answer on a stream has its own row, so undoing one leaves what
    another said. Deleted with its game."""
    __tablename__ = 'game_channel_marks'
    __table_args__ = (db.Index('ix_game_channel_marks_event', 'event_id'),
                      db.Index('ix_game_channel_marks_avoid', 'avoid_id'))
    id                  = db.Column(db.Integer, primary_key=True)
    event_id            = db.Column(db.Integer, nullable=False)
    provider_channel_id = db.Column(db.Integer, nullable=False)
    channel_keys        = db.Column(db.Text, nullable=False)
    avoid_id            = db.Column(db.Integer)
    created_at          = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


# CheckLineEntry.kind vocabulary: what a waiting run starts.
CHECK_LINE_JOB  = 'job'    # an OnDemandTestJob's run: a group's, a category's or the TV Guide check
CHECK_LINE_GAME = 'game'   # a game's health check (channel_tester.start_game_check())
CHECK_LINE_KINDS = (CHECK_LINE_JOB, CHECK_LINE_GAME)


class CheckLineEntry(db.Model):
    """A health check waiting for the tester, which runs one thing at a time (app/check_line.py,
    dev/changelog/1900). The one writer is check_line.py. Started first in, first out when the
    tester is free; one entry per check (`job_id`) and one per game (`event_id`), so asking again
    merges into the waiting one. Not OD_JOB_STATUS_QUEUED, which means "no schedule" and is
    never a place in this line.

    `request` is what was asked, as JSON: for a job `channel_ids` (null for its whole list) and
    `keep_schedule`; for a game the body its check route takes, re-read when it starts so a
    choice that stopped being usable is refused then, with its reason. Deleted with its check
    (channel_groups.teardown_test_job()) and with its game. AUTOINCREMENT because a page's Cancel
    names a row by id, and a reused id could cancel someone else's."""
    __tablename__ = 'check_line'
    __table_args__ = ({'sqlite_autoincrement': True},)
    id        = db.Column(db.Integer, primary_key=True)
    kind      = db.Column(db.String(8), nullable=False)
    job_id    = db.Column(db.Integer, unique=True)
    event_id  = db.Column(db.Integer, unique=True)
    request   = db.Column(db.Text, nullable=False, default='{}')
    queued_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # Naive UTC; it does not start before this. Set on a check a restart cut off, so there is
    # time to cancel it. NULL = as soon as the tester is free.
    not_before = db.Column(db.DateTime)


class RecordingSports(db.Model):
    """The TheSportsDB event a recording is, as a snapshot (DESIGN-sports-data.md 9). Written only
    by app/sports_data.py::link_recording(). A snapshot rather than a reference because events are
    pruned days after they air and the .nfo is written when a capture ends: neither may depend on
    TheSportsDB, or on its rows still being here.

    Keyed on TheSportsDB's own event id, never sports_events.id: that table has no AUTOINCREMENT,
    so a pruned event's id can be handed to the next one and a link by it would silently re-point
    (the dev/changelog/929 class). Deleted with its recording in detach_recording_references()."""
    __tablename__ = 'recording_sports'
    recording_id  = db.Column(db.Integer, primary_key=True, autoincrement=False)
    tsdb_event_id = db.Column(db.Integer, nullable=False)
    league_name   = db.Column(db.String(255), nullable=False)
    event_name    = db.Column(db.String(255), nullable=False)
    # Both empty on a field event such as a race (6.1).
    home_name     = db.Column(db.String(255))
    away_name     = db.Column(db.String(255))
    season        = db.Column(db.String(32))
    round         = db.Column(db.Integer)
    venue         = db.Column(db.String(255))
    city          = db.Column(db.String(255))
    # TheSportsDB's start, as given: a fourth time beside the recording's scheduled, live and
    # program times, and never written into any of them (9).
    event_start   = db.Column(db.DateTime)
    local_date    = db.Column(db.Date)
    strength      = db.Column(db.String(8), nullable=False)
    airing        = db.Column(db.String(8), nullable=False)
    reason        = db.Column(db.Text, nullable=False)
    linked_at     = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at    = db.Column(db.DateTime, default=datetime.utcnow)
    # A person said this is not the event. The row stays so no later pass links it again; only
    # the person's undo clears it.
    removed_at    = db.Column(db.DateTime)
    # Where TheSportsDB's portrait poster and landscape thumb are, as the event gave them. The
    # downloaded file and why it is not there yet are on SportsImage, keyed by the address, since
    # every recording of one event shares the one file (dev/changelog/1465).
    poster_url    = db.Column(db.Text)
    thumb_url     = db.Column(db.Text)


class SportsImage(db.Model):
    """One image downloaded from TheSportsDB, by address: a recording's poster or background
    (dev/changelog/1465), a team's badge for a sports channel's waiting screen or its icon, or a
    league's badge for its numbered channels' icon (app/sports_images.py, dev/changelog/1857).
    Written only by that module's worker step, and deleted once no recording_sports row, no
    sports_teams row and no sports_leagues row names its address."""
    __tablename__ = 'sports_images'
    id          = db.Column(db.Integer, primary_key=True)
    url         = db.Column(db.Text, nullable=False, unique=True)
    # The stored name, chosen by the app; NULL until a download succeeds.
    file_name   = db.Column(db.String(64))
    fetched_at  = db.Column(db.DateTime)
    tried_at    = db.Column(db.DateTime)
    tries       = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # When to try again. NULL with no file means it is never tried again: the address was refused
    # before any call.
    next_try_at = db.Column(db.DateTime)
    # Why the last try did not give a file, as a sentence. NULL once one is stored.
    reason      = db.Column(db.Text)


class AutoRule(db.Model):
    """A standing intent to record whatever a saved Programs search finds
    (app/auto_rules.py, DESIGN-autoschedule.md §2).

    The criteria ARE the search: `search_params` is the query string
    SearchState.to_params(explicit=True) writes - fields and standing set spelled out, so a
    changed default cannot change a rule (dev/changelog/1394) - re-parsed through SearchState.from_params() at every evaluation and never
    string-edited, so the search page is an exact preview of what the rule matches."""
    __tablename__ = 'auto_rules'
    # AUTOINCREMENT for the reason Recording carries it: alert sources name a rule by id
    # (auto-rule:<id>:...), so a deleted rule's number must never be handed to the next one.
    __table_args__ = {'sqlite_autoincrement': True}

    id                 = db.Column(db.Integer, primary_key=True)
    name               = db.Column(db.String(255), nullable=False)
    # A paused rule is not evaluated; what it already scheduled is untouched.
    enabled            = db.Column(db.Boolean, nullable=False, default=True)
    search_params      = db.Column(db.Text, nullable=False)
    # None = each showing's own default profile, as its Record button picks it.
    profile_id         = db.Column(db.Integer, db.ForeignKey('recording_profiles.id'))
    skip_repeats       = db.Column(db.Boolean, nullable=False, default=True)
    # "At most limit_count within limit_window_hours" - both or neither; None = no limit.
    limit_count        = db.Column(db.Integer)
    limit_window_hours = db.Column(db.Integer)
    # Safety cap override; None = auto_scheduling.default_max_upcoming, 0 = uncapped.
    max_upcoming       = db.Column(db.Integer)
    # Bumped by every edit, pause and resume in the same commit. Every write an evaluation
    # makes for this rule re-reads it and writes nothing if it moved (§4.3). A rename of a
    # tag or group the search names does NOT bump it - that is the user's own rename
    # following through, not a change to the rule (§3.2).
    revision           = db.Column(db.Integer, nullable=False, default=1)
    created_at         = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at         = db.Column(db.DateTime, default=datetime.utcnow)
    last_evaluated_at  = db.Column(db.DateTime)
    # How far ahead the guide reached for this rule at its last evaluation (§4.5). None
    # with last_evaluated_at set means the reach it depends on was empty.
    last_guide_reach   = db.Column(db.DateTime)
    # Why the last evaluation could not run this rule at all (its search is broken or too
    # broad, or the check raised); None when it ran. A rule with this set is not running.
    last_error         = db.Column(db.Text)
    # The showings the last evaluation that DID run could not schedule or arm, one sentence
    # each; None when it placed everything. Kept apart from last_error because the two mean
    # opposite things - the Rules page calls one rule "Not running" and the other a rule
    # that is running with a problem (dev/changelog/1189).
    last_problems      = db.Column(db.Text)
    # What the rule is about, from Sports (DESIGN-sports-data.md 10, dev/changelog/1490):
    # a league, and optionally one team in it. Naming one makes a follow owned by the rule, written
    # with it by app/sports_data.py::set_rule_follow(). Not part of search_params - the search is
    # still the rule - and every change bumps `revision` like any other edit. sports_leagues.id,
    # with no foreign key for the reason none is declared on this table: they are off, and
    # delete_league() refuses while a rule names the league instead.
    sports_league_id      = db.Column(db.Integer)
    sports_team_tsdb_id   = db.Column(db.Integer)
    # Leave out a listing matched as a replay of a game whose first airing the rule already has.
    sports_skip_replays   = db.Column(db.Boolean, nullable=False, default=False,
                                      server_default=db.text('0'))
    # Record a game from an event channel when the guide has no listing of it.
    sports_event_channels = db.Column(db.Boolean, nullable=False, default=False,
                                      server_default=db.text('0'))
    # Practice, qualifying and shootouts are its games too; a sprint is a race (dev/changelog/1633).
    sports_sessions       = db.Column(db.Boolean, nullable=False, default=False,
                                      server_default=db.text('0'))


class RuleMatch(db.Model):
    """The ledger: one row per showing an auto-record rule judged, and what it decided
    (DESIGN-autoschedule.md §2). It is what makes evaluation idempotent, makes a
    cancellation stick, and is the rule's visible history.

    The anchor is the rule plus "the same program" (§3.3) - title_key, episode_key and the
    program's start - deliberately channel-free, so one row covers a simulcast. Never an
    EPGEntry id: an import deletes and rewrites listings."""
    __tablename__ = 'rule_matches'

    id                    = db.Column(db.Integer, primary_key=True)
    # Deleted explicitly with its rule - foreign keys are off. Indexed by the anchor's
    # UNIQUE constraint below, which leads with it; a separate index would be its prefix.
    rule_id               = db.Column(db.Integer, db.ForeignKey('auto_rules.id'),
                                      nullable=False)
    channel_id            = db.Column(db.Integer)
    # The provider channel of channel_id, stamped with it (recording_copies.stamp_targets())
    # and kept when the row is deleted (dev/changelog/2033).
    provider_channel_id   = db.Column(db.Integer, index=True)
    group_id              = db.Column(db.Integer)
    title_key             = db.Column(db.String(512), nullable=False)
    # '' when the listing has none, or when the slot's episode could not be told (§3.3).
    episode_key           = db.Column(db.String(512), nullable=False, default='')
    program_title         = db.Column(db.String(512))
    program_sub_title     = db.Column(db.String(512))
    program_start_time    = db.Column(db.DateTime, nullable=False)   # naive UTC
    program_stop_time     = db.Column(db.DateTime, nullable=False)   # naive UTC
    action_taken          = db.Column(db.String(32), nullable=False)  # RULE_MATCH_*
    # NULLed by detach_recording_references() when the recording is deleted, which stamps
    # removed_status/removed_cancel_reason in the same commit: what happened to a pick is a
    # recorded fact, never inferred from a missing row.
    recording_id          = db.Column(db.Integer, db.ForeignKey('recordings.id'), index=True)
    removed_status        = db.Column(db.String(32))
    removed_cancel_reason = db.Column(db.String(64))
    # The recording window this rule last wrote. Retrack compares the recording against it:
    # scheduled_start_time cannot serve, since a user edit re-baselines it (dev/changelog/471).
    rec_start_time        = db.Column(db.DateTime)
    rec_stop_time         = db.Column(db.DateTime)
    # The name this rule last gave the recording. The default name carries the air date, so
    # retrack renders it again when it moves a recording - but only while the recording still
    # carries this name: a name the user changed is theirs, whatever happened to the times
    # (dev/changelog/1188). None on a row written before the column: never renamed.
    rec_name              = db.Column(db.String(255))
    # Why, in a sentence: the skip reason, the warnings a recording was scheduled with, or
    # what retrack did.
    detail                = db.Column(db.Text)
    created_at            = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at            = db.Column(db.DateTime, default=datetime.utcnow)
    # A game recorded from an event channel, with no listing to anchor on (DESIGN-sports-data.md
    # 10, dev/changelog/1491): TheSportsDB's own event id, never sports_events.id, which a prune can
    # hand to another game. A start or a channel name can change, and an anchor built on either would
    # bring back a cancelled pick, so the row is found by the game. NULL on every listing's row.
    sports_event_tsdb_id  = db.Column(db.Integer)
    # Where that game's start came from (auto_rules_sports.START_FROM_*), stored because the page
    # shows it and a sentence is not a fact to read back. NULL on every listing's row.
    sports_start_from     = db.Column(db.String(8))

    __table_args__ = (
        db.UniqueConstraint('rule_id', 'title_key', 'episode_key', 'program_start_time',
                            name='uq_rule_matches_anchor'),
        db.Index('uq_rule_matches_event', 'rule_id', 'sports_event_tsdb_id', unique=True,
                 sqlite_where=db.text('sports_event_tsdb_id IS NOT NULL')),
    )


class Tag(db.Model):
    """A named, colored, reusable text classifier - e.g. detecting stylized 'Live'/'New'
    markers in EPG data. A Tag itself carries no baked-in purpose: how it's used (insert its
    name, clean matched text out of a filename, highlight/filter in the TV Guide) is decided
    at the point of use, not on this record."""
    __tablename__ = 'tags'

    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(255), nullable=False, unique=True)
    color      = db.Column(db.String(32), nullable=False, default=DEFAULT_COLOR)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    patterns = db.relationship('TagPattern', backref='tag', lazy=True,
                               cascade='all, delete-orphan')


#: The 4k tag's patterns: the superscript UHD and HDR markers providers put in titles.
FOUR_K_TAG_PATTERNS = ('ᵁᴴᴰ', 'ᴴᴰᴿ')


class TagPattern(db.Model):
    """One literal match string for a Tag. A tag matches if ANY of its patterns is found
    (case-insensitive substring) in the checked text - multiple patterns per tag support
    providers that stylize the same marker differently."""
    __tablename__ = 'tag_patterns'

    id      = db.Column(db.Integer, primary_key=True)
    tag_id  = db.Column(db.Integer, db.ForeignKey('tags.id'), nullable=False, index=True)
    pattern = db.Column(db.String(255), nullable=False)


class SavedSearch(db.Model):
    """A user-saved TV Guide search term - shared between the instant filter bar and the
    extended search modal. Case is preserved as typed; dedupe is a case-insensitive check
    done in the route, not a DB constraint (unlike Tag.name, saved searches aren't forced
    to lowercase). Column is named query_text, not query - `query` is reserved by
    Flask-SQLAlchemy's Model.query."""
    __tablename__ = 'saved_searches'

    id         = db.Column(db.Integer, primary_key=True)
    query_text = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Alert(db.Model):
    __tablename__ = 'alerts'

    id           = db.Column(db.Integer, primary_key=True)
    alert_type   = db.Column(db.String(64), nullable=False, index=True)
    severity     = db.Column(db.String(16), nullable=False)   # ERROR, CRIT, WARN, INFO
    title        = db.Column(db.String(255), nullable=False)
    body         = db.Column(db.Text)
    source       = db.Column(db.String(255))   # logger name for log-based alerts
    recording_id = db.Column(db.Integer, db.ForeignKey('recordings.id'), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    read_at      = db.Column(db.DateTime)       # null = unread
    dismissed_at = db.Column(db.DateTime)       # null = active
    # True when the app set dismissed_at because the condition ended, never when a person
    # dismissed it - the one way to tell "it went away" from "someone hid it". Written only by
    # app/alerts.py::mark_cleared() (dev/changelog/1293).
    cleared_by_app = db.Column(db.Boolean, nullable=False, default=False,
                               server_default=db.text('0'))


class IgnoredAlertPattern(db.Model):
    """A user-created suppression rule: 'stop surfacing alerts like this one.'

    alert_type + title_pattern (the title with digit runs collapsed to '#') is the match key
    create_alert() checks before writing a new Alert row - see
    app/alerts.py::normalize_alert_title / _record_if_ignored. Exists so a routinely-firing
    alert whose title carries a live count (e.g. "skipped 250 malformed channel URL(s)") can
    be acknowledged once instead of re-dismissed every time the count changes.
    """
    __tablename__ = 'ignored_alert_patterns'
    __table_args__ = (
        db.UniqueConstraint('alert_type', 'title_pattern', name='uq_ignored_alert_pattern'),
    )

    id              = db.Column(db.Integer, primary_key=True)
    # No index=True: uq_ignored_alert_pattern above is (alert_type, title_pattern) - see
    # RedundantPrefixIndexTests.
    alert_type      = db.Column(db.String(64), nullable=False)
    title_pattern   = db.Column(db.String(255), nullable=False)
    example_title   = db.Column(db.String(255))
    created_at      = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    match_count     = db.Column(db.Integer, nullable=False, default=0)
    last_matched_at = db.Column(db.DateTime)


class SchemaMigration(db.Model):
    """Audit log of applied schema migrations (see app/migrations.py). The authoritative
    schema version stamp is PRAGMA user_version, not this table - these rows exist so a
    user's DB records when each step ran and under which app version."""
    __tablename__ = 'schema_migrations'

    id          = db.Column(db.Integer, primary_key=True)
    version     = db.Column(db.Integer, nullable=False, unique=True)
    description = db.Column(db.String(255), nullable=False)
    app_version = db.Column(db.String(32), nullable=False)
    applied_at  = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    duration_ms = db.Column(db.Integer)


class SearchIndexState(db.Model):
    """One row per FTS5 search index, recording whether it is safe to query.

    The indexes themselves are raw SQLite virtual tables with no ORM presence (see
    app/search_index.py); this is the only part of them SQLAlchemy owns. It exists so a
    search can tell "the index is current" from "the last rebuild blew up" - without it,
    a failed rebuild would leave an empty index that silently answers every query with
    zero rows, which is exactly the failure this project's founding principle forbids.
    Consumers ask search_index.search_index_readiness() and fall back to LIKE when it is
    False. dev/changelog/364, dev/changelog/365.
    """
    __tablename__ = 'search_index_state'

    id          = db.Column(db.Integer, primary_key=True)
    # 'channels' | 'programs' - the SEARCH_INDEXES keys in app/search_index.py
    name        = db.Column(db.String(64), nullable=False, unique=True)
    # OK = rebuilt cleanly and safe to query; FAILED = do not query, fall back to LIKE;
    # BUILDING = a chunked rebuild is in flight, so the index is incomplete right now and
    # readers must fall back too (search_index.STATUS_BUILDING has the full reasoning).
    status      = db.Column(db.String(32), nullable=False, default='FAILED')
    rebuilt_at  = db.Column(db.DateTime)
    duration_ms = db.Column(db.Integer)
    row_count   = db.Column(db.Integer)
    error       = db.Column(db.Text)
    # What the source table looked like when this index was built, as text (see
    # search_index._SOURCE_WATERMARK_SQL). Compared against a fresh read on every readiness
    # check, so a rebuild that never ran degrades search to LIKE instead of leaving it
    # matching the previous sync's text. Status alone cannot detect that: it still says OK.
    # dev/changelog/365.
    source_watermark = db.Column(db.Text)


class AccountStreamCheck(db.Model):
    """One stream check of an account: a few of its channels test-played to show its stream
    URLs play at all (app/stream_check.py, dev/changelog/1665).

    The row is the obligation as well as the result. A check asked for at Add account is
    written PENDING_SYNC in the same commit as the account, so "a check is owed" is a recorded
    fact the first good sync reads, never something inferred from the account having no
    syncs. `results` is the per-channel list the account page shows for this one check;
    `tested_count`/`played_count` are what it shows for every check, so they are columns.

    Not in the ORM cascade: the account delete removes these rows and their retry jobs itself.
    """
    __tablename__ = 'account_stream_checks'

    id           = db.Column(db.Integer, primary_key=True)
    account_id   = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False, index=True)
    trigger      = db.Column(db.String(16), nullable=False)    # stream_check.TRIGGER_*
    status       = db.Column(db.String(16), nullable=False)    # STREAM_CHECK_*
    verdict      = db.Column(db.String(24))                    # stream_check.VERDICT_*, when DONE
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at   = db.Column(db.DateTime)    # naive UTC; the latest attempt's start
    finished_at  = db.Column(db.DateTime)    # naive UTC; set with DONE
    retry_at     = db.Column(db.DateTime)    # naive UTC; set with WAITING
    wait_reason  = db.Column(db.Text)        # why it is WAITING, in words for the page
    tested_count = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    played_count = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    # Whether the account's stream URLs were built by ChannelBin when the check ran.
    constructed  = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text('0'))
    results      = db.Column(db.Text)        # JSON list, stream_check.result_entry()

    def result_list(self) -> list:
        try:
            return json.loads(self.results) if self.results else []
        except ValueError:
            return []


class AccountSyncLog(db.Model):
    __tablename__ = 'account_sync_logs'

    id                 = db.Column(db.Integer, primary_key=True)
    account_id         = db.Column(db.Integer, db.ForeignKey('accounts.id'),
                                   nullable=False, index=True)
    started_at         = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    completed_at       = db.Column(db.DateTime)
    # SUCCESS | ERROR | PARTIAL
    status             = db.Column(db.String(32))
    channels_synced    = db.Column(db.Integer, default=0)
    epg_entries_synced = db.Column(db.Integer, default=0)
    error_message      = db.Column(db.Text)
    # NULL on syncs from before dev/changelog/480 - "not tracked", never a false zero
    # (Product Principle 1).
    channels_added     = db.Column(db.Integer)
    channels_removed   = db.Column(db.Integer)
    # Entries the channel upsert skipped: a stream URL with no "://", and a stream_id already
    # seen earlier in the same sync (dev/changelog/926). NULL = not tracked - a sync from
    # before the columns with no alert to recover the count from - never a false zero.
    skipped_malformed_urls       = db.Column(db.Integer)
    skipped_duplicate_stream_ids = db.Column(db.Integer)
    # The provider categories (Channel.category_name) this sync found new / gone since the
    # sync before it, as a JSON list of {"name", "channels"} - read through
    # category_changes(). The count shown is the list's length, so no count column sits
    # beside it. NULL = not tracked: a sync from before dev/changelog/1211, or one whose
    # previous sync could not be identified - never a false "nothing changed".
    categories_added   = db.Column(db.Text)
    categories_removed = db.Column(db.Text)

    def category_changes(self):
        """{'added': [...], 'removed': [...]} with each entry {'name', 'channels'}, or None
        when this sync's category diff was not tracked. A blob that no longer parses reads
        as not tracked rather than raising, so one bad row cannot take the page down."""
        if self.categories_added is None or self.categories_removed is None:
            return None
        try:
            added = json.loads(self.categories_added)
            removed = json.loads(self.categories_removed)
        except (ValueError, TypeError):
            return None
        if not isinstance(added, list) or not isinstance(removed, list):
            return None
        return {'added': added, 'removed': removed}


class AccountStatDay(db.Model):
    """One account's tallies for one local day - the ledger behind every windowed number on
    the Accounts pages (app/account_stats.py, dev/changelog/1028).

    Only ever ADDED to, by `account_stats.refresh_ledger()`, in the same commit that moves
    the watermarks on `AccountStatState` past the rows it folded. It is deliberately not a
    view over the source tables: channel tests are pruned and segments go with their
    recording, so a count recomputed from them would shrink as history is deleted - a number
    nobody could explain. A deleted source row's contribution stays here, the same way
    health_recompute.py leaves it baked into a stored score.
    """
    __tablename__ = 'account_stat_days'

    id              = db.Column(db.Integer, primary_key=True)
    # Exactly one owner: an account, or the lineup a curated-list account became
    # (app/lineup_conversion.py), whose days from before carriers were stored can be split
    # between no subscriptions. account_stats is the only writer of either.
    account_id      = db.Column(db.Integer, db.ForeignKey('accounts.id'))
    lineup_id       = db.Column(db.Integer)
    # YYYY-MM-DD in the display timezone recorded on AccountStatState.tz_name, so a window
    # is a string comparison with no timezone math at read time.
    day             = db.Column(db.String(10), nullable=False)
    # Wall clock of capture (segment ended_at - started_at), never content duration - the
    # two differ on a feed that delivers faster than real time (dev/changelog/942).
    # Excluded (placeholder) segments add nothing here.
    capture_seconds = db.Column(db.Float, nullable=False, default=0.0)
    segments        = db.Column(db.Integer, nullable=False, default=0)
    # Recordings whose first joined segment on this account started on this day.
    recordings      = db.Column(db.Integer, nullable=False, default=0)
    stalls          = db.Column(db.Integer, nullable=False, default=0)
    checks_passed   = db.Column(db.Integer, nullable=False, default=0)
    checks_failed   = db.Column(db.Integer, nullable=False, default=0)
    failovers_away  = db.Column(db.Integer, nullable=False, default=0)
    # Time this account's ffmpeg ran for plays of the IPTV output that STARTED on this day
    # (OutputFeedPlay.account_seconds, dev/changelog/1676).
    output_seconds  = db.Column(db.Float, nullable=False, default=0.0,
                                server_default=db.text('0'))

    __table_args__ = (
        # Leads with account_id, so it also serves every "these accounts, since that day" read.
        db.UniqueConstraint('account_id', 'day', name='uq_account_stat_day'),
        db.UniqueConstraint('lineup_id', 'day', name='uq_account_stat_lineup_day'),
        db.CheckConstraint('(account_id IS NULL) != (lineup_id IS NULL)',
                           name='ck_account_stat_days_one_owner'),
    )


class AccountStatLoginDay(db.Model):
    """One login's part of one account's day in `account_stat_days`
    (DESIGN-provider-lineups.md 6.2, dev/changelog/2028): what the account's streams did on
    that login, for the account page's per-login numbers. Written by the same fold in the same
    commit as the account's day, from the rows that carry a login stamp, so a login's numbers
    sum to no more than its account's and a day from before the stamp has no row here. Add-only
    like the ledger it sits beside. `login_id` has no foreign key: a login can be deleted and
    its days stay, named by `login_name` as it was when last folded."""
    __tablename__ = 'account_stat_login_days'

    id              = db.Column(db.Integer, primary_key=True)
    account_id      = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    login_id        = db.Column(db.Integer, nullable=False)
    day             = db.Column(db.String(10), nullable=False)
    login_name      = db.Column(db.String(100), nullable=False, default='',
                                server_default=db.text("''"))
    capture_seconds = db.Column(db.Float, nullable=False, default=0.0, server_default=db.text('0'))
    segments        = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    recordings      = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    stalls          = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    checks_passed   = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    checks_failed   = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    failovers_away  = db.Column(db.Integer, nullable=False, default=0, server_default=db.text('0'))
    output_seconds  = db.Column(db.Float, nullable=False, default=0.0, server_default=db.text('0'))

    __table_args__ = (
        db.UniqueConstraint('account_id', 'login_id', 'day', name='uq_account_stat_login_day'),
    )


class AccountStatState(db.Model):
    """The single row recording how far `account_stat_days` has read each source table.

    A watermark is the highest source id folded in, and it is the only record of progress:
    nothing ever infers it from the ledger's contents (CLAUDE.md, "already done is a fact
    you recorded"). `rebuild_started_at` set with `rebuilt_at` older than it means a rebuild
    was interrupted and is being resumed.
    """
    __tablename__ = 'account_stat_state'

    id                 = db.Column(db.Integer, primary_key=True)
    segment_watermark  = db.Column(db.Integer, nullable=False, default=0)
    test_watermark     = db.Column(db.Integer, nullable=False, default=0)
    event_watermark    = db.Column(db.Integer, nullable=False, default=0)
    play_watermark     = db.Column(db.Integer, nullable=False, default=0,
                                   server_default=db.text('0'))
    # The display timezone the days were bucketed in. A different one now means every day
    # boundary moved, and the ledger is rebuilt.
    tz_name            = db.Column(db.String(64))
    refreshed_at       = db.Column(db.DateTime)
    rebuild_started_at = db.Column(db.DateTime)
    rebuilt_at         = db.Column(db.DateTime)
    # The local day of the first row folded that says who carried it (YYYY-MM-DD, in tz_name).
    # Days before it counted a shared login's streams on the channel row's account, which the
    # usage section says while its window reaches back that far. Only ever moved earlier, and
    # kept through a rebuild: it is when the stamp began, not a fact about the ledger's rows.
    # So after a display timezone change it can read a day early, which only keeps the
    # notice up a day longer.
    carrier_since      = db.Column(db.String(10))


# ── Scheduled-job run history (dev/changelog/592) ─────────────────────────────
# Account syncs already have their own per-run log (AccountSyncLog above) - this table is
# for the system jobs that don't: config backup, recording retention, DB maintenance.
# jobs.py::_build_job_list reads both sources to build a job's estimated runtime.

JOB_RUN_SUCCESS = 'SUCCESS'
JOB_RUN_FAILED  = 'FAILED'

# How many of a job's most recent runs to keep and average over. A rolling window, not a
# lifetime average, so a job that got slower/faster recently reflects that quickly.
JOB_RUN_HISTORY_LIMIT = 50


class JobRun(db.Model):
    __tablename__ = 'job_runs'

    id          = db.Column(db.Integer, primary_key=True)
    job_id      = db.Column(db.String(64), nullable=False, index=True)
    started_at  = db.Column(db.DateTime, nullable=False)
    finished_at = db.Column(db.DateTime, nullable=False)
    outcome     = db.Column(db.String(16), nullable=False)  # JOB_RUN_SUCCESS | JOB_RUN_FAILED


def record_job_run(job_id: str, started_at: datetime, finished_at: datetime, outcome: str) -> None:
    """Insert one completed run and prune job_id's history back down to
    JOB_RUN_HISTORY_LIMIT rows. Two separate retry_on_locked closures (CLAUDE.md commit
    rule) - each is independently safe to re-run in full, so a lock-retry on the prune can
    never silently skip re-inserting the run.
    """
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _insert():
        db.session.add(JobRun(job_id=job_id, started_at=started_at,
                               finished_at=finished_at, outcome=outcome))
        db.session.commit()

    _insert()

    @retry_on_locked()
    def _prune():
        stale_ids = [
            row.id for row in
            JobRun.query.filter_by(job_id=job_id)
            .order_by(JobRun.started_at.desc(), JobRun.id.desc())
            .offset(JOB_RUN_HISTORY_LIMIT).all()
        ]
        if stale_ids:
            JobRun.query.filter(JobRun.id.in_(stale_ids)).delete(synchronize_session=False)
            db.session.commit()

    _prune()


def recent_duration_averages(key_col, id_col, start_col, end_col, keys, *criteria) -> dict:
    """{key: (avg_seconds, run_count)} over each key's JOB_RUN_HISTORY_LIMIT most recent rows
    matching `criteria`, newest by (start_col, id_col). One query for any number of keys, so
    a page listing every job asks once rather than once per row (CLAUDE.md no-hidden-I/O).
    A key with no matching row is absent; callers read it as (None, 0)."""
    keys = {k for k in keys if k is not None}
    if not keys:
        return {}
    rank = db.func.row_number().over(partition_by=key_col,
                                     order_by=(start_col.desc(), id_col.desc())).label('rank')
    ranked = (db.session.query(key_col.label('key'), start_col.label('started'),
                               end_col.label('finished'), rank)
              .filter(key_col.in_(keys), *criteria).subquery())
    totals = {}
    for key, started, finished in (db.session.query(ranked.c.key, ranked.c.started,
                                                    ranked.c.finished)
                                   .filter(ranked.c.rank <= JOB_RUN_HISTORY_LIMIT)):
        total, runs = totals.get(key, (0.0, 0))
        totals[key] = (total + (finished - started).total_seconds(), runs + 1)
    return {key: (total / runs, runs) for key, (total, runs) in totals.items()}


def get_job_duration_estimates(job_ids) -> dict:
    """{job_id: (avg_seconds, run_count)} over each job's stored history (successful runs
    only - a FAILED run's wall-clock time isn't a useful estimate of how long the job takes
    to actually do its work). A job with no completed run is absent - the caller must render
    that as an explicit "unknown", never fall back to another job's number (CLAUDE.md
    Product Principle 1 / the approved dev/mockups/29 contract)."""
    return recent_duration_averages(JobRun.job_id, JobRun.id, JobRun.started_at,
                                    JobRun.finished_at, job_ids,
                                    JobRun.outcome == JOB_RUN_SUCCESS)


def get_job_duration_estimate(job_id: str):
    """get_job_duration_estimates() for one job: (avg_seconds, run_count), or (None, 0)."""
    return get_job_duration_estimates([job_id]).get(job_id, (None, 0))


def latest_run_per_key(key_col, id_col, start_col, end_col, outcome_col, detail_col, keys,
                       *criteria) -> dict:
    """{key: (started, finished, outcome, detail)} - each key's newest row by (start_col,
    id_col) among those matching `criteria`. One query for any number of keys, the shape
    recent_duration_averages() uses for the average, so the Scheduled Jobs page's "last
    run" line costs one query per history table rather than one per row (CLAUDE.md
    no-hidden-I/O). `detail_col` may be None. A key with no matching row is absent."""
    from sqlalchemy import null
    keys = {k for k in keys if k is not None}
    if not keys:
        return {}
    detail = detail_col if detail_col is not None else null()
    rank = db.func.row_number().over(partition_by=key_col,
                                     order_by=(start_col.desc(), id_col.desc())).label('rank')
    ranked = (db.session.query(key_col.label('key'), start_col.label('started'),
                               end_col.label('finished'), outcome_col.label('outcome'),
                               detail.label('detail'), rank)
              .filter(key_col.in_(keys), *criteria).subquery())
    return {key: (started, finished, outcome, detail_text)
            for key, started, finished, outcome, detail_text in
            db.session.query(ranked.c.key, ranked.c.started, ranked.c.finished,
                             ranked.c.outcome, ranked.c.detail)
            .filter(ranked.c.rank == 1)}


def get_job_last_runs(job_ids) -> dict:
    """{job_id: (started_at, finished_at, outcome, None)} - the newest recorded run of each
    job, whatever its outcome: a job that keeps failing is the case this exists to show."""
    return latest_run_per_key(JobRun.job_id, JobRun.id, JobRun.started_at, JobRun.finished_at,
                              JobRun.outcome, None, job_ids)
