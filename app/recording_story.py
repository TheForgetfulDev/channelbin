"""What went wrong with a recording, in plain words - the one place that says it.

Three surfaces tell the same story and used to word it three ways, or not at all: the
Recordings list's health tooltip, the RECORDING_RETRYING alert, and the recording page,
whose only plain account was that hover tooltip on another page (dev/changelog/1270). The
clauses here are shared so a fact reads the same wherever it is shown.

Pure functions over a loaded Recording and the events and stderr tails its page already
holds - no query, no disk. A caller inside a row loop hands in what it has.

Fault is named only where the app actually knows it. A provider's placeholder clip, an HTTP
refusal and a refused login are the provider's doing; a connection that could not be made
is the network or the provider's server and nothing here can tell which; a stream that
simply stopped sending says nothing about who stopped it, and the account says so rather
than guessing (CLAUDE.md principle 1).
"""
import json
import re

from . import database as _db, fmt_utils
from .database import (
    FAILURE_DEAD_STREAM_DETECTED, FAILURE_FAST_DELIVERY_DETECTED, FAILURE_MAX_CONSECUTIVE_FAILURES,
    GROUP_FAILOVER, REC_STATUS_ABORTED, REC_STATUS_COMPLETED, REC_STATUS_FAILED,
    RECORDING_LOGIN_REFUSED,
    RECORDING_RETRY_SCHEDULED, RECORDING_STOPPED_EARLY,
)
from .proc_utils import stderr_cause

#: Below this share of its window a finished recording is partial. Every clean capture is a
#: few seconds off its window (ffmpeg start latency, a connect-time buffer), so the floor is
#: what keeps "partial" off every row; the list's duration cell and the guide's mark share it.
PARTIAL_SHARE = 0.98

# ffmpeg names the specific HTTP answer before the generic one that ends the run ("HTTP
# error 405 Method Not Allowed" before "Server returned 4XX Client Error, but not one of
# 40{0,1,3,4}"), so the specific spellings are tried first and the generic one is only
# reduced to its class.
_HTTP_SPECIFIC = re.compile(r'(?:HTTP error|Server returned) (\d{3})((?: [A-Za-z][A-Za-z\' -]*)?)')
_HTTP_GENERIC = re.compile(r'Server returned (\d)XX', re.IGNORECASE)
_UNREACHABLE = re.compile(
    r'Connection refused|Connection timed out|Connection reset by peer|No route to host'
    r'|Network is unreachable|Name or service not known|Temporary failure in name resolution'
    r'|Failed to resolve hostname[^\r\n]*', re.IGNORECASE)


def short_capture(rec):
    """(captured, scheduled) seconds when a finished recording holds less than
    PARTIAL_SHARE of its scheduled window, else None."""
    captured = rec.actual_duration_seconds
    scheduled = rec.scheduled_duration_seconds
    if captured and scheduled and captured < scheduled * PARTIAL_SHARE:
        return captured, scheduled
    return None


def gap_clause(rec):
    """The capture-gap sentence when the gap clears PARTIAL_SHARE's floor, else ''.

    Downtime is said with it when it is the larger: the two are shown side by side on the
    recording page, and "2m 3s ... nothing capturing at all" beside a Downtime of 2m 19s read
    as one number disagreeing with itself (dev/changelog/1287). Capture gaps is mostly inside
    Downtime, so "of that" holds whenever Downtime is the larger; when it is not (time spent
    paused counts as a gap only), the gap is said alone."""
    window = rec.duration_seconds
    gap = rec.capture_gap_seconds
    if gap and window and gap >= window * (1 - PARTIAL_SHARE):
        gap_str = fmt_utils.fmt_duration(gap, with_seconds=True)
        down = int(rec.total_downtime_seconds or 0)
        if down > int(gap):
            return (f'Nothing reached the file for '
                    f'{fmt_utils.fmt_duration(down, with_seconds=True)}, and for {gap_str} of '
                    f'that no capture was running at all.')
        return f'{gap_str} of the recording window with nothing capturing at all.'
    return ''


def _trouble_clauses(rec):
    """(sentence, lost) pairs for trouble_clauses(). `lost` is False for the two that say the
    file holds MORE than real time: those are worth saying, but nothing went missing, so they
    are not a reason to ask who was at fault (dev/changelog/1287)."""
    out = []
    gap = gap_clause(rec)
    if gap:
        out.append((gap, True))
    window = rec.duration_seconds
    vs_capture = rec.content_vs_capture_seconds
    if vs_capture and window and abs(vs_capture) >= window * (1 - PARTIAL_SHARE):
        amount = fmt_utils.fmt_duration(abs(vs_capture), with_seconds=True)
        # "Holds more content than the time the capture ran" was a sentence no first-time
        # user could explain. The cause is said only as far as the length shows it: video
        # ahead of the clock is video the provider already had, and nothing here compares a
        # frame, so a repeat is a possibility, never a claim (Recording.content_vs_capture_seconds).
        if vs_capture > 0:
            out.append((f'The file is {amount} longer than the time ChannelBin spent '
                        f'capturing. The provider sent that video faster than real time, so it '
                        f'already had it - usually video it replays each time ChannelBin '
                        f'connects - and some of it may repeat.', False))
        else:
            out.append((f'The file is {amount} shorter than the time ChannelBin spent '
                        f'capturing: the stream stayed connected but sent less than real time.',
                        True))
    # Unconditional, unlike the two figures above: a discard is an action the app took, not a
    # measurement that is a few seconds off on every clean capture, so there is no noise floor
    # to clear and nothing to gate it on.
    if rec.discarded_segment_count:
        out.append((
            f'{rec.discarded_segment_count} '
            f'{fmt_utils.plural(rec.discarded_segment_count, "segment")} discarded '
            f'({fmt_utils.fmt_duration(rec.discarded_seconds or 0, with_seconds=True)} of '
            f'provider placeholder video), not joined into the file.', True))
    # Unconditional for the same reason as the discard above: the threshold behind this is
    # already three times clear of the worst honest surplus ever measured here, so there is
    # no noise floor left for a percentage gate to clear.
    if rec.fast_delivery_segment_count:
        fast_secs = fmt_utils.fmt_duration(rec.fast_delivery_seconds or 0, with_seconds=True)
        out.append((
            f'{rec.fast_delivery_segment_count} '
            f'{fmt_utils.plural(rec.fast_delivery_segment_count, "segment")} delivered video faster '
            f'than real time ({fast_secs} of the file) - kept, but worth checking before '
            f'you watch.', False))
    return out


def trouble_clauses(rec):
    """The sentences about what the file is missing or holds that it should not: the gap,
    the content-versus-capture difference, discarded placeholder segments, segments that
    arrived faster than real time. [] for a clean recording."""
    return [text for text, _ in _trouble_clauses(rec)]


def gave_up_clause(rec):
    """Why ChannelBin ended this capture before its stop time, or '' when it did not. The one
    wording, on the Recordings list, the recording page and the guide's recorded mark."""
    reason = rec.gave_up_reason
    if not reason:
        return ''
    if reason == FAILURE_DEAD_STREAM_DETECTED:
        retries = rec.dead_stream_retry_count or 0
        why = ('The stream kept failing right after each reconnect, and '
               + (f'{fmt_utils.counted(retries, "retry", "retries")} did not bring it back' if retries
                  else 'there was no retry left to try'))
    elif reason == FAILURE_MAX_CONSECUTIVE_FAILURES:
        why = (f'{fmt_utils.counted(rec.consecutive_failures_peak or 0, "restart")} in a row got '
               f'no data')
    elif reason == FAILURE_FAST_DELIVERY_DETECTED:
        why = ('The feed kept delivering video faster than real time, which means it was not '
               'showing live content, and there was no other channel to record from')
    else:
        raise ValueError(f'unknown gave_up_reason {reason!r}')
    # A FAILED row is one whose join then failed or found only placeholder clips, so nothing
    # was kept into a file, and its own strip says what is left.
    if rec.status == REC_STATUS_FAILED:
        return f'{why}, so ChannelBin stopped trying before the stop time.'
    return (f'{why}, so ChannelBin stopped trying before the stop time and kept what it had '
            f'captured.')


def stopped_early_note(rec):
    """'You stopped it after 2m 35s of 8m scheduled.' when the user's own Stop is the whole
    reason a COMPLETED recording is short of its schedule, else None.

    A recording started late and stopped on purpose read as "Partial" in amber and "Finished
    with trouble", and the user went looking for a fault that was not there (dev/changelog/1287).
    The gap is still said, as the user's: measured against the window it actually ran, which
    the Stop pulled back, the capture must clear PARTIAL_SHARE with no capture gap, or
    partial_note() says what else went missing. Reads the segments only, which every caller
    of partial_note() already loads - the last one's exit reason is the Stop."""
    if rec.status != REC_STATUS_COMPLETED or not short_capture(rec):
        return None
    if not any(s.exit_reason == 'MANUAL_STOP' for s in rec.segments):
        return None
    actual = rec.actual_duration_seconds
    if gap_clause(rec) or actual < rec.duration_seconds * PARTIAL_SHARE:
        return None
    return (f'You stopped it after {fmt_utils.fmt_duration(actual, with_seconds=True)} of '
            f'{fmt_utils.fmt_duration(rec.scheduled_duration_seconds)} scheduled.')


def partial_note(rec):
    """Why a COMPLETED recording is not the whole program, in one or two sentences, or None
    when it is - or when the user's own Stop is the only reason, which stopped_early_note()
    says instead. The guide's recorded mark reads this; anything else that has to tell a
    partial file from a whole one should too."""
    if rec.status != REC_STATUS_COMPLETED or stopped_early_note(rec):
        return None
    parts = [gave_up_clause(rec)] if rec.gave_up_reason else []
    short = short_capture(rec)
    if short:
        parts.append(f'{fmt_utils.fmt_duration(short[0])} captured of '
                     f'{fmt_utils.fmt_duration(short[1])} scheduled.')
    gap = gap_clause(rec)
    if gap:
        parts.append(gap)
    return ' '.join(parts) or None


def http_answer(causes):
    """'HTTP 405 Method Not Allowed' / 'an HTTP 4xx error' from ffmpeg's error lines, or None."""
    http = next((m for m in (_HTTP_SPECIFIC.search(c) for c in causes) if m), None)
    if http:
        return f'HTTP {http.group(1)}{http.group(2).rstrip()}'
    generic = next((m for m in (_HTTP_GENERIC.search(c) for c in causes) if m), None)
    return f'an HTTP {generic.group(1)}xx error' if generic else None


def _unreachable(causes):
    """ffmpeg's own words for a connection it could not make ('Connection refused'), or None."""
    for cause in causes:
        m = _UNREACHABLE.search(cause)
        if m:
            return m.group(0).strip()
    return None


def plain_cause(cause):
    """One ffmpeg error line in plain words, or None when it is not one the app can word.

    The plain account never quotes ffmpeg itself: "[in#0/mpegts @ 0x599c26402080] Error
    during demuxing: ..." inside a sentence was code words to every reader
    (dev/changelog/1287). ffmpeg's own text stays where it is shown as ffmpeg's - the
    Segments table's "why" and the event log."""
    if not cause:
        return None
    from .watchdog import PLACEHOLDER_CAUSE
    if cause == PLACEHOLDER_CAUSE:
        return cause
    answer = http_answer([cause])
    if answer:
        return f'the provider\'s server answered {answer}'
    unreachable = _unreachable([cause])
    if unreachable:
        return f'ChannelBin could not reach the provider\'s server: {unreachable}'
    if re.search(r'end of file', cause, re.IGNORECASE):
        return 'the provider closed the stream'
    return None


def dead_stream_clause(streak, cause=None, channel_name=None):
    """'the channel "X" failed on 3 connections in a row (cause)' - the one wording of a
    dead-stream trip, shared by the RECORDING_RETRYING alert and the recording page. The
    cause is plain_cause()'s, and left out when it has none."""
    channel = f' "{channel_name}"' if channel_name else ''
    plain = plain_cause(cause)
    return (f'the channel{channel} failed on {streak} connections in a row'
            + (f' ({plain})' if plain else ''))


def _extra(evt):
    if not evt.extra_data:
        return {}
    try:
        data = json.loads(evt.extra_data)
    except (ValueError, TypeError):  # a malformed blob costs the detail, never the page
        return {}
    return data if isinstance(data, dict) else {}


def fault_sentence(causes, placeholder=False, login_refused=False):
    """Who was at fault, said only as far as the evidence goes. `causes` are ffmpeg's own
    error lines (proc_utils.stderr_cause) from the segments and retries that failed."""
    if placeholder:
        return ('For part of the recording the provider served its "channel offline" clip in '
                'place of the channel, so the channel was down at the provider\'s end.')
    if login_refused:
        return 'The provider refused the account\'s login.'
    answer = http_answer(causes)
    if answer:
        return (f'Where ChannelBin could see a reason, the provider\'s server answered the '
                f'stream request with {answer}.')
    unreachable = _unreachable(causes)
    if unreachable:
        return (f'Where ChannelBin could see a reason, it could not reach the provider\'s '
                f'server ({unreachable}). That is either the network between here '
                f'and the provider or the provider\'s server itself, and ChannelBin cannot '
                f'tell which from here.')
    return ('Nothing ChannelBin saw says whether the provider, the network or the channel '
            'was at fault.')


def retry_got_stream_back(rec, open_segment_bytes=0):
    """Did the last dead-stream retry get the stream back - a segment started after it that
    captured data, or the open one with bytes on disk (`open_segment_bytes`, which its row
    does not carry until it ends)."""
    retries = [e for e in rec.events if e.event_type == RECORDING_RETRY_SCHEDULED]
    if not retries:
        return False
    since = retries[-1].timestamp
    return any(s.started_at and s.started_at >= since and not s.excluded
               and (s.bytes_recorded or (s.ended_at is None and open_segment_bytes))
               for s in rec.segments)


def what_happened(rec, restart_attempts=0, stderr_tails=None, open_segment_bytes=0,
                  retry_alert_clears_after=None):
    """The recording page's plain account: a list of sentences saying what went wrong, what
    ChannelBin did about it and what is left, or [] when nothing went wrong.

    `restart_attempts` is the RESTART_ATTEMPTED count the page's Restarts row shows, so the
    two say the same number; `stderr_tails` is {segment_number: tail}, the Segments table's
    "why" text, read here only for ffmpeg's error lines. `open_segment_bytes` is the open
    segment's size on disk; `retry_alert_clears_after` is set, to the seconds the stream has
    to keep coming, while a "Recording not capturing" alert still stands on a live recording.
    """
    lines = []
    trouble = False

    if rec.started_at and rec.program_start_time:
        late = (rec.started_at - rec.program_start_time).total_seconds()
        if late > 60:
            lines.append(f'It started {fmt_utils.fmt_duration(late)} after the program began, '
                         f'so the start of the program is not in the file.')

    stalls = rec.total_stall_count or 0
    if stalls:
        trouble = True
        line = f'The stream stopped delivering video {fmt_utils.counted(stalls, "time")}.'
        if restart_attempts:
            back = rec.total_restart_count or 0
            # The noun follows the count it sits beside: "0 of those restart" keyed its
            # plural on the attempts (dev/changelog/1287).
            if restart_attempts == 1:
                line += (' ChannelBin restarted the capture once, and it '
                         + ('got the stream back.' if back else 'did not get the stream back.'))
            else:
                line += (f' ChannelBin restarted the capture {restart_attempts} times, and '
                         + (f'{back} of those restarts' if back else 'none of those restarts')
                         + ' got the stream back.')
        lines.append(line)

    causes = [c for c in (stderr_cause(t) for t in (stderr_tails or {}).values()) if c]
    retries = [e for e in rec.events if e.event_type == RECORDING_RETRY_SCHEDULED]
    if retries:
        trouble = True
        first = _extra(retries[0])
        streak = first.get('streak')
        if first.get('cause'):
            causes.insert(0, first['cause'])
        what = (dead_stream_clause(streak, first.get('cause')) if streak
                else 'the channel kept failing right after each reconnect')
        waits = len(retries)
        lines.append(f'{what[0].upper()}{what[1:]}, so ChannelBin waited before trying again'
                     + (f' ({waits} waits).' if waits > 1 else '.'))
        # The account stopped at the wait, so a stream that came back read as one still
        # down beside a strip saying Recording (dev/changelog/1285).
        if retry_got_stream_back(rec, open_segment_bytes):
            back = 'Trying again got the stream back.'
            if retry_alert_clears_after:
                back += (f' The "Recording not capturing" alert clears by itself once it has '
                         f'kept coming for {retry_alert_clears_after} s.')
            lines.append(back)

    failovers = sum(1 for e in rec.events if e.event_type == GROUP_FAILOVER)
    if failovers:
        trouble = True
        # A group's member, or another channel carrying the recording's game
        # (dev/changelog/1793): the activity log names each.
        lines.append(f'It moved to another channel {fmt_utils.counted(failovers, "time")}.')

    # Only a clause that lost something asks who was at fault: a file a few seconds longer
    # than its capture, with nothing else wrong, drew "Nothing ChannelBin saw says whether
    # the provider, the network or the channel was at fault" (dev/changelog/1287).
    for text, lost in _trouble_clauses(rec):
        lines.append(text)
        trouble = trouble or lost

    if rec.gave_up_reason:
        trouble = True
        lines.append(gave_up_clause(rec))

    # The early stop pulls stop_time back to the moment of the stop, and scheduled_stop_time
    # keeps what was asked for, so the difference is how early.
    if any(e.event_type == RECORDING_STOPPED_EARLY for e in rec.events):
        early = ((rec.scheduled_stop_time - rec.stop_time).total_seconds()
                 if rec.scheduled_stop_time and rec.stop_time else 0)
        lines.append(f'You stopped it {fmt_utils.fmt_duration(early)} before its scheduled end.'
                     if early > 60 else 'You stopped it before its scheduled end.')

    if trouble:
        from .watchdog import PLACEHOLDER_CAUSE
        lines.append(fault_sentence(
            causes,
            placeholder=bool(rec.discarded_segment_count) or PLACEHOLDER_CAUSE in causes,
            login_refused=any(e.event_type == RECORDING_LOGIN_REFUSED for e in rec.events)))

    # First, not last: it is the answer to the question a reader opens this card with, and as
    # the last line it sat below the fold on a phone (dev/changelog/1285).
    if lines and rec.status == REC_STATUS_COMPLETED and rec.actual_duration_seconds:
        size = (f', {fmt_utils.fmt_bytes(rec.final_file_size)}'
                if rec.final_file_size else '')
        lines.insert(0, f'You still have a file: '
                        f'{fmt_utils.fmt_duration(rec.actual_duration_seconds, with_seconds=True)} '
                        f'of video{size}.')
    return lines



# How it went on a recording's page when nothing went wrong, by status: every status named, so a
# failed or cancelled recording whose stream gave no trouble never reads as a clean one
# (mockup 102, dev/changelog/2093). COMPLETED is said from the file below.
_QUIET = {
    _db.REC_STATUS_IN_PROGRESS: 'No trouble so far: no stalls, nothing unwritten.',
    _db.REC_STATUS_PAUSED: 'No trouble before it was paused: no stalls, nothing unwritten.',
    _db.REC_STATUS_RETRYING: 'The stream dropped; the banner says when ChannelBin tries again.',
    _db.REC_STATUS_CONCATENATING: 'The capture had no stalls and nothing unwritten.',
    _db.REC_STATUS_ANALYZING: 'The capture had no stalls and nothing unwritten.',
    _db.REC_STATUS_CONVERTING: 'The capture had no stalls and nothing unwritten.',
    REC_STATUS_FAILED: 'The stream gave no trouble ChannelBin could see while it ran; the '
                       'banner says why it failed.',
    REC_STATUS_ABORTED: 'The stream gave no trouble while it ran; the banner says why it ended '
                        'early.',
}
# The same two, for a recording that never captured anything.
_NOTHING_RAN = {
    REC_STATUS_FAILED: 'It never captured anything; the banner says why.',
    REC_STATUS_ABORTED: 'It was called off before it captured anything.',
}


def join_line(joined, total, left_out):
    """The finished join in a sentence: how many segments went into the file and why any were
    left out (`left_out`, the route's {'empty', 'unmeasured', 'discarded'} counts). '' when
    nothing was joined."""
    if not joined:
        return ''
    which = (f'{joined} of its {total} segments' if total > joined
             else 'its one segment' if joined == 1 else f'its {joined} segments')
    out = []
    if left_out.get('empty'):
        n = left_out['empty']
        out.append(f'{n} that held no data')
    if left_out.get('unmeasured'):
        n = left_out['unmeasured']
        out.append(f'{n} that ended on an error with no size recorded')
    if left_out.get('discarded'):
        n = left_out['discarded']
        out.append(f"{n} that {'was' if n == 1 else 'were'} the provider's placeholder")
    tail = f', leaving out {fmt_utils.join_labels(out)}' if out else ''
    return f'ChannelBin joined {which} into the file{tail}.'


def how_it_went(rec, story, *, starts_at='', join='', gaps_retry=False):
    """(lines, trouble) for the How it went card, which is always there (dev/changelog/2093).

    `story` is what_happened()'s list. Before the recording runs it says so (`starts_at` is
    the start time in words); after trouble it is that list; with none it says how it went in a
    line or two. A finished recording ends on `join`, join_line()'s sentence. `trouble` is
    whether there is anything the Event log would explain: the story, a short or failed or
    cancelled run, a converted file missing video, a wait to try again."""
    status = rec.status
    if status == _db.REC_STATUS_SCHEDULED:
        return ([f'Nothing yet: it starts at {starts_at}. Once it runs, this says in a few short '
                 f'lines how it went, and what went wrong if anything did.'], False)
    lines = list(story)
    gap = rec.converted_gap_seconds or 0
    trouble = bool(lines) or gap > 0 or status in (REC_STATUS_FAILED, REC_STATUS_ABORTED,
                                                   _db.REC_STATUS_RETRYING)
    if not lines:
        if status == REC_STATUS_COMPLETED:
            short = short_capture(rec)
            if short:
                trouble = True
                lines.append(f'It recorded {fmt_utils.fmt_duration(short[0], with_seconds=True)} '
                             f'of its {fmt_utils.fmt_duration(short[1])} window, with no stalls.')
            elif rec.actual_duration_seconds:
                lines.append(f'It recorded the whole window with no stalls: '
                             f'{fmt_utils.fmt_duration(rec.actual_duration_seconds, with_seconds=True)} '
                             f'of video.')
            else:
                lines.append('It recorded the whole window with no stalls.')
        elif status in _NOTHING_RAN and not rec.segments:
            lines.append(_NOTHING_RAN[status])
        else:
            lines.append(_QUIET.get(status, f'A status this page does not know ({status}); the '
                                            f'Event log says what happened.'))
        reconnects = rec.reconnect_count or 0
        if reconnects and rec.segments:
            times = 'once' if reconnects == 1 else f'{reconnects} times'
            lines.append(f'The stream dropped {times} and ffmpeg got it back without restarting '
                         f'the capture. Details has the numbers.')
    if gap > 0 and status == REC_STATUS_COMPLETED:
        lines.append(f'The converted file is missing {fmt_utils.fmt_duration(gap, with_seconds=True)} '
                     f'of video the recording has.'
                     + (' The .ts was kept, so Retry conversion can convert it again.'
                        if gaps_retry else ''))
    if status == REC_STATUS_COMPLETED and join:
        lines.append(join)
    return lines, trouble

# One short sentence per FAILED and ABORTED reason, for the line under a recording's name on
# the Recordings list (design/standard.md 4.9, dev/changelog/1966). The recording page's strip
# says the long form; this is what fits under a name. Every value of both vocabularies has
# one (tests/test_recordings_page_conformance.py), so a new reason never reaches the list as
# a bare "Failed".
FAILURE_LIST_WORDS = {
    _db.FAILURE_MAX_CONSECUTIVE_FAILURES: 'Gave up: the feed failed too many times in a row.',
    _db.FAILURE_DEAD_STREAM_DETECTED: 'Gave up: the stream kept dying as soon as it reconnected.',
    _db.FAILURE_FAST_DELIVERY_DETECTED: 'The feed raced ahead of real time, so it was not the live program.',
    _db.FAILURE_LAUNCH_FAILED: 'ffmpeg could not be started on this machine.',
    _db.FAILURE_CONVERSION_COLLISION: 'Never started: it waited for a conversion and its window ended.',
    _db.FAILURE_CONNECTION_SLOT_TIMEOUT: 'Never started: no free connection on its account in time.',
    _db.FAILURE_DVR_DIR_UNUSABLE: 'Never started: the recordings folder could not be used.',
    _db.FAILURE_MISSED_AT_STARTUP: 'Never started: ChannelBin was not running during its window.',
    _db.FAILURE_START_ERROR: 'Never started: every try to start it hit an error.',
    _db.FAILURE_ACCOUNT_BLOCKED: 'Never started: every account it could use was blocked.',
    _db.FAILURE_SWITCHED_OFF: "Never started: its account's hosts or logins were turned off.",
    _db.FAILURE_NOT_CARRIED: 'Never started: its channel was not on any of your accounts.',
    _db.FAILURE_ALL_SEGMENTS_PLACEHOLDER: "Every part was the provider's offline clip, not the program.",
    _db.FAILURE_SEGMENT_FILES_MISSING: 'Its recorded parts went missing before they could be joined.',
    _db.FAILURE_NO_VALID_SEGMENTS: 'The stream never sent any data.',
    _db.FAILURE_PAUSED_NOTHING_CAPTURED: 'Paused before anything was recorded, and its window ended.',
    _db.FAILURE_INSUFFICIENT_DISK_SPACE: 'Not enough free disk space to join its parts.',
    _db.FAILURE_CONCAT_ERROR: 'Joining its recorded parts failed.',
    _db.FAILURE_SOURCE_MISSING: 'Its joined file was gone, so the conversion could not resume.',
    _db.FAILURE_CONVERSION_FAILED: 'Recorded and joined, but the conversion gave up.',
}

CANCEL_LIST_WORDS = {
    _db.CANCEL_BEFORE_START: 'Cancelled before it started.',
    _db.CANCEL_GROUP_CHANGE: 'Cancelled by a change to its merged channel, before it started.',
    _db.CANCEL_DURING_CAPTURE: 'Stopped while recording, and what it recorded was discarded.',
    _db.CANCEL_DURING_ANALYSIS: 'Cancelled while checking the file. The recorded file was kept.',
    _db.CANCEL_DURING_CONVERSION: 'Cancelled while converting. The source file was kept.',
}


def list_reason(rec):
    """(sentence, tone) for the line under a FAILED or ABORTED recording's name on the list,
    or None for any other status. A row from before the vocabularies says only that much."""
    if rec.status == REC_STATUS_FAILED:
        return (FAILURE_LIST_WORDS.get(rec.failure_reason, 'Failed. Its page says what happened.'),
                'bad')
    if rec.status == REC_STATUS_ABORTED:
        return CANCEL_LIST_WORDS.get(rec.cancel_reason, 'Cancelled.'), 'warn'
    return None


# The long form: why a FAILED recording failed and what was happening when an ABORTED one was
# cancelled, as the recording page's banner says it and as the MCP tools return it
# (dev/changelog/2271). One sentence per value of each vocabulary
# (tests/test_failure_reason_disclosure.py, tests/test_cancel_reason_disclosure.py); each
# continues "Failed at 9:14 PM" or "Cancelled at 9:14 PM", so it starts in lower case.
# `**words**` is what the page draws bold; failure_words() and cancel_words() hand a reader
# of plain text the sentence without the marks. `{peak}` is the row's
# consecutive_failures_peak.
FAILURE_PAGE_WORDS = {
    _db.FAILURE_FAST_DELIVERY_DETECTED: (
        'the feed kept delivering video faster than real time, which means it was not showing '
        'live content, and there was no other channel to record from instead'),
    _db.FAILURE_DEAD_STREAM_DETECTED: (
        'the stream reconnected but immediately died each time, and it was still dead when '
        'the window ended'),
    _db.FAILURE_MAX_CONSECUTIVE_FAILURES: (
        '**{peak} consecutive restart attempts** produced no data (max consecutive failures '
        'reached)'),
    _db.FAILURE_LAUNCH_FAILED: (
        'the failure budget ran out on an attempt where **ffmpeg itself could not be '
        'started**, which is a problem on this machine rather than with the stream'),
    _db.FAILURE_CONVERSION_COLLISION: (
        'it **never started**: it waited for a running mp4 conversion to finish (collision '
        'policy: wait), and its own window ended first'),
    _db.FAILURE_CONNECTION_SLOT_TIMEOUT: (
        'it **never started**: the account had no free connection slot, and its own window '
        'ended while it waited for one'),
    _db.FAILURE_DVR_DIR_UNUSABLE: (
        'it **never started**: the DVR output directory could not be used, and the event log '
        'names the problem'),
    _db.FAILURE_MISSED_AT_STARTUP: (
        'it **never started**: the service was not running during its window, and its stop '
        'time had already passed when the service came back'),
    _db.FAILURE_START_ERROR: (
        'it **never started**: every try to start it hit an error inside ChannelBin, and its '
        'window ended before one worked - the event log names the error'),
    _db.FAILURE_ACCOUNT_BLOCKED: (
        'it **never started**: every account it could record from was **blocked** for the '
        'rest of its window, as you asked'),
    _db.FAILURE_SWITCHED_OFF: (
        'it **never started**: every host or every login on its account was **turned off** '
        'for the rest of its window, as you set it on the account page'),
    _db.FAILURE_NOT_CARRIED: (
        'it **never started**: its channel was **not on any of your accounts** for the whole '
        'of its window, and a channel none of your accounts lists is never opened'),
    _db.FAILURE_ALL_SEGMENTS_PLACEHOLDER: (
        "every captured segment was the **provider's placeholder clip** rather than the "
        'channel, so there was nothing to join - the channel was down for the whole window'),
    _db.FAILURE_SEGMENT_FILES_MISSING: (
        'the capture recorded data, but its segment files **went missing** before they could '
        'be joined, which is not a stream fault'),
    _db.FAILURE_NO_VALID_SEGMENTS: 'the capture ran but the stream **never delivered any data**',
    _db.FAILURE_PAUSED_NOTHING_CAPTURED: (
        'it was **paused** before the capture recorded any data, and its window ended while '
        'it was still paused'),
    _db.FAILURE_INSUFFICIENT_DISK_SPACE: (
        'there was **not enough free disk space** to join its segments'),
    _db.FAILURE_CONCAT_ERROR: (
        'the capture finished, but **joining its segments failed** - the event log names the '
        'ffmpeg error'),
    _db.FAILURE_SOURCE_MISSING: (
        'the joined **.ts was gone** when the service restarted, so its conversion could not '
        'be resumed'),
    _db.FAILURE_CONVERSION_FAILED: (
        'the capture finished and its segments were joined, but **the conversion gave up**'),
}

CANCEL_PAGE_WORDS = {
    _db.CANCEL_BEFORE_START: 'you called it off **before it started**, so nothing was captured',
    _db.CANCEL_GROUP_CHANGE: (
        'a change to its **merged channel** called it off before it started - the event log '
        'names the change'),
    _db.CANCEL_DURING_CAPTURE: 'you stopped the capture and **discarded** what it had recorded',
    _db.CANCEL_DURING_ANALYSIS: (
        'you stopped post-capture analysis - the recorded **.ts file was kept**'),
    _db.CANCEL_DURING_CONVERSION: (
        'you stopped the conversion - the source **.ts file was kept** and the partial output '
        'was deleted'),
}

_EMPHASIS_RE = re.compile(r'\*\*(.+?)\*\*')


def _marked_failure_words(rec, ts_source_available, segment_files_on_disk):
    words = FAILURE_PAGE_WORDS.get(rec.failure_reason)
    if words is None:
        # No reason: a row from before every FAILED writer named one. Only what is still
        # measurable is said; the stream is never blamed on a guess (it used to read "the
        # stream could not be reached", dev/docs/BUGS.md 2026-08-24, dev/changelog/990).
        if (rec.consecutive_failures_peak or 0) > 0:
            words = FAILURE_PAGE_WORDS[_db.FAILURE_MAX_CONSECUTIVE_FAILURES]
        elif ts_source_available:
            words = ('the capture finished and its segments were joined, but post-processing '
                     'did not complete')
        elif segment_files_on_disk:
            words = 'the capture recorded data, but it was never joined into a finished file'
        else:
            words = ('no failure reason was recorded for this recording - the event log says '
                     'what happened')
    return words.replace('{peak}', str(rec.consecutive_failures_peak or 0))


def _marked_cancel_words(rec):
    # No reason: a row from before the vocabulary. Nothing is guessed about who cancelled
    # it or why, and the disk is not read here - the banner's second half reports it.
    return CANCEL_PAGE_WORDS.get(
        rec.cancel_reason, 'the reason was not recorded, and the event log is what says why')


def _emphasized(marked):
    """The sentence as the page draws it: escaped, with each `**marked**` run in <b>."""
    from markupsafe import Markup, escape
    return Markup(_EMPHASIS_RE.sub(r'<b>\1</b>', str(escape(marked))))


def failure_words(rec, ts_source_available=False, segment_files_on_disk=False, html=False):
    """Why a FAILED recording failed, in the recording page's words, or None for any other
    status. `ts_source_available` / `segment_files_on_disk` are what the caller already
    found on disk, read only for a row with no reason; a caller that must not touch the
    file (the MCP tools) leaves them out, and such a row says no reason was recorded.
    html=True is the page's form, with its bold."""
    if rec.status != REC_STATUS_FAILED:
        return None
    marked = _marked_failure_words(rec, ts_source_available, segment_files_on_disk)
    return _emphasized(marked) if html else marked.replace('**', '')


def cancel_words(rec, html=False):
    """What was happening when an ABORTED recording was cancelled, in the recording page's
    words, or None for any other status. html=True is the page's form, with its bold."""
    if rec.status != REC_STATUS_ABORTED:
        return None
    marked = _marked_cancel_words(rec)
    return _emphasized(marked) if html else marked.replace('**', '')
