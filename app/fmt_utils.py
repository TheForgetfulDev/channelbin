"""Human-readable formatting helpers shared across backend modules - canonical home
for Python-side display formatting (the JS equivalents live in static/js/util.js).
Keep fmt_bytes' output in sync with util.js fmtBytes where they surface side by side."""

from .database import (
    REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
    REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
    REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED,
)


# ── Recording status vocabulary (dev/changelog/961) ─────────────────────────
# Every Recording.status, explicitly (no fallthrough rendering - an unknown status still
# renders visibly via rec_status_display's default, never lands in a real state's branch):
# (section, badge class, badge label, pulse).
#
# The LABEL is the half that makes this shared rather than a recordings-list detail. A
# status is stored under one name and shown under another - CONCATENATING is shown as
# "Joining", ABORTED as "Cancelled" - so a surface that renders the stored value prints a word
# no other page uses for that state. That was live on the Dashboard and the channel page
# for as long as the rename existed (dev/changelog/867 relabeled the badge but reached only
# two of four surfaces), and it is the reason this table is here and not in a route module.
#
# Labels are sentence case, as every chip in the redesign is (design/standard.md 4.20,
# dev/changelog/1966); the stored statuses stay in capitals.
#
# Three post-capture phases, each naming its own. CONCATENATING used to read "PROCESSING",
# which was tolerable while it was the only one; next to a second phase that is also
# processing it says nothing (dev/changelog/867).
REC_STATUS_DISPLAY = {
    REC_STATUS_SCHEDULED:     ('sched', 'b-sched',  'Scheduled',     False),
    REC_STATUS_IN_PROGRESS:   ('live',  'b-live',   'Recording',     True),
    REC_STATUS_PAUSED:        ('live',  'b-paused', 'Paused',        False),
    REC_STATUS_RETRYING:      ('live',  'b-retry',  'Retrying',      False),
    REC_STATUS_CONCATENATING: ('live',  'b-concat', 'Joining',       True),
    REC_STATUS_ANALYZING:     ('live',  'b-concat', 'Analyzing',     True),
    REC_STATUS_CONVERTING:    ('live',  'b-concat', 'Converting',    True),
    REC_STATUS_COMPLETED:     ('done',  'b-done',   'Completed',     False),
    REC_STATUS_FAILED:        ('done',  'b-fail',   'Failed',        False),
    REC_STATUS_ABORTED:       ('done',  'b-abort',  'Cancelled',     False),
}

# Just the words, for the surfaces that need the vocabulary without the classes - the
# browser, chiefly. base.html serves this to every page and static/js/util.js reads it, the
# same arrangement the health bands use, so a badge drawn by JS and one rendered by Jinja
# cannot name one status two ways. Derived here rather than re-typed per consumer: the
# Dashboard built its own copy of this comprehension and the TV Guide hand-wrote a rival
# table that called two post-capture phases "Recorded" (dev/changelog/1083).
REC_STATUS_LABELS = {status: row[2] for status, row in REC_STATUS_DISPLAY.items()}

# The badge class per status, for the same browser consumers: a JS-built badge takes its
# color from this table rather than gluing the raw status onto a class prefix, which is
# what pulled a new legacy `.badge-*` rule into style.css for every status added
# (dev/changelog/1212).
REC_STATUS_BADGES = {status: row[1] for status, row in REC_STATUS_DISPLAY.items()}

# The two statuses in which a recording can be parked waiting for another one to give up
# the machine. Narrower than "any post-capture phase" on purpose: a join is never parked.
_WAITABLE_STATUSES = (REC_STATUS_ANALYZING, REC_STATUS_CONVERTING)

REC_WAITING_LABEL = 'Waiting'


def rec_is_waiting(status, waiting):
    """True when a parked stamp actually changes how this status is shown."""
    return bool(waiting) and status in _WAITABLE_STATUSES


def rec_status_display(status, waiting=False):
    """(section, badge class, badge label, pulse) for one Recording.status.

    Pure - a dict lookup and a comparison, so it is safe inside a per-row loop and inside a
    Jinja `{% for %}` (CLAUDE.md, no hidden I/O).

    `waiting` is `Recording.postprocess_waiting_since` made boolean. A parked post-processing
    chain badges as WAITING and stops pulsing. That is a display derivation from two stored
    facts, NOT a status: Recording.status stays ANALYZING or CONVERTING because the startup
    sweep, the collision query and the cancel route all branch on it, and a row that fell out
    of those would be stranded by the next restart rather than resumed (dev/changelog/954).
    It lives here so the Recordings list, the Dashboard row and the Dashboard's own
    background-task chip cannot name the same parked row three different ways.
    """
    row = REC_STATUS_DISPLAY.get(status)
    if row is None:
        return ('done', 'b-abort', status, False)
    if rec_is_waiting(status, waiting):
        section, badge_class, _label, _pulse = row
        return (section, badge_class, REC_WAITING_LABEL, False)
    return row


def initials(name):
    """A channel's or group's initials for a logo tile with no logo (design/standard.md 4.22):
    its first three letters or digits, upper case, or "?"."""
    letters = ''.join(c for c in (name or '') if c.isalnum())
    return (letters[:3] or '?').upper()


def rec_status_label(status, waiting=False):
    """Just the badge label - what a human calls this status. Unknown in, unknown out, so an
    unrecognized value is shown rather than swallowed.

    `waiting` is the row's postprocess_waiting_since, as for rec_status_display: a surface
    that holds the row passes it, so a parked recording reads WAITING there too and not
    ANALYZING or CONVERTING on one page alone (dev/changelog/1247)."""
    return rec_status_display(status, waiting=waiting)[2]


# ── Stream quality profile vocabulary (dev/changelog/351) ───────────────────
# Three surfaces render the same seven measurements: the recording detail page
# (app/routes/recordings.py), the channel detail page (app/routes/channels.py),
# and the group page's per-row drawer (static/js/group-detail.js). The wording is
# the product here - a reader who learns "4:2:2 keeps more color detail" on one
# page must not meet different prose for the same column on another - so the
# strings live here once and the two Python surfaces import them.
#
# The placeholder is '-', not an em dash, per CLAUDE.md's em-dash ban.
# A health check's result in words: the one derivation's labels (routes/channel_tests.py::
# _test_status_label, PASS/WARN/FAIL/CANCELLED/WAITING) are keys, and these are what a person
# reads, in sentence case like the recording words above (dev/changelog/1968). The JS half is
# util.js::testStatusWord().
TEST_RESULT_WORDS = {
    'PASS': 'Pass',
    'WARN': 'Warn',
    'FAIL': 'Fail',
    'CANCELLED': 'Cancelled',
    'WAITING': 'Waiting',
}


def test_result_word(label):
    """The word for a test result label, the label itself for one the table does not name."""
    return TEST_RESULT_WORDS.get(label, label)


PROFILE_NONE = '-'

CHROMA_TIP = ('Chroma subsampling. 4:2:2 keeps more color detail than the usual 4:2:0; '
              'some players and remuxers handle it differently.')
INTERLACED_TIP = ('Interlaced source. Some players deinterlace it, some do not - the '
                  'recording may show combing.')
PROGRESSIVE_TIP = 'Progressive - one full frame at a time.'
SCAN_UNKNOWN_TIP = 'ffprobe reported no field order for this stream.'
VFR_TIP = ('Variable frame rate: the declared and average frame rates disagree. Can '
           'drift audio sync in a long recording.')
VFR_UNKNOWN_TIP = 'Constant-vs-variable frame rate was not determined for this stream.'
CFR_TIP = 'Constant frame rate: the declared and average frame rates agree.'
# Named for what the number is: "Efficiency 0.1428" meant nothing to a first-time user
# (dev/changelog/1289).
EFFICIENCY_LABEL = 'Bits per pixel'
EFFICIENCY_TIP = ('Bits per pixel per frame = bitrate / (width x height x fps): how much data '
                  'the encoder spends on each pixel. A standard compression stat, not a '
                  'better/worse verdict.')
TIMELINE_GAP_TIP = ('Presentation-time gaps found in the test clip - the source dropped or '
                    'paused mid-stream.')
CODED_TIP = "The encoder's padded frame size, which differs from the displayed resolution."
TRACKS_TIP = ('This test found more than one video or audio track. Only one track of each '
              'type is used for recording or health scoring - the rest are listed here for '
              'reference.')


def fmt_chroma(v):
    """'422' -> '4:2:2'; falsy -> None. The column stores the digits only."""
    return ':'.join(str(v)) if v else None


def profile_summary(video_codec, bit_depth, chroma_subsampling, interlaced, is_vfr,
                    resolution=None):
    """One compact line for a table cell: 'h264 - 10-bit - 4:2:2 - 1080i - VFR'.

    Returns None when the row carries no profile at all (a test predating capture),
    so the caller renders its own placeholder rather than an empty separator run.
    Pure - no I/O, safe inside a per-row loop (CLAUDE.md, no hidden I/O).

    The interlaced flag prefers the scan-height form ('1080i') when a resolution is
    known, because that is how a reader already recognizes an interlaced broadcast
    feed; it falls back to the bare word when it is not.
    """
    parts = [p for p in (
        video_codec,
        f'{bit_depth}-bit' if bit_depth else None,
        fmt_chroma(chroma_subsampling),
    ) if p]
    if interlaced:
        height = None
        if resolution and 'x' in str(resolution):
            tail = str(resolution).split('x')[-1].strip()
            if tail.isdecimal():
                height = tail
        parts.append(f'{height}i' if height else 'Interlaced')
    if is_vfr:
        parts.append('VFR')
    return ' - '.join(parts) if parts else None


def fmt_bytes(n):
    """1234567 -> '1.2 MB'; None -> '?'."""
    if n is None:
        return '?'
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024:
            return f'{n:.1f} {unit}'
        n /= 1024
    return f'{n:.1f} PB'


def fmt_duration(seconds, with_seconds=False):
    """Canonical duration text (DESIGN.md 9.1): 'Xh Ym' / 'Xh' / 'Xm', never colon-style
    ('3:01' reads as a clock time). with_seconds=True keeps seconds where they carry
    meaning (segment durations, live elapsed/remaining/downtime tickers, an offset into
    a recording). None in, None out - the caller renders its own placeholder.

    Under a minute it is seconds either way: "0m" for 24 seconds of capture read as nothing
    captured (dev/docs/BUGS.md 2026-10-22 08:13:57 PM). Keep in step with util.js::fmtDur."""
    if seconds is None:
        return None
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if with_seconds:
        if h:
            return f'{h}h {m}m {sec}s'
        if m:
            return f'{m}m {sec}s'
        return f'{sec}s'
    if h and m:
        return f'{h}h {m}m'
    if h:
        return f'{h}h'
    if not m and sec:
        return f'{sec}s'
    return f'{m}m'


def fmt_duration_hm(seconds):
    """Exact 'Nh Mm' for a length that is itself exact (a configured window's
    start-to-end span), e.g. 14400 -> '4h 0m'. Both parts always shown, unlike
    fmt_duration_phrase's rounded/omitted form below."""
    total_min = int(round(seconds / 60))
    h, m = divmod(total_min, 60)
    return f'{h}h {m}m'


def fmt_duration_phrase(seconds):
    """1234 -> 'about 21 minutes' - a rounded, human phrase for an estimate (a health
    check's expected run time, a day's total booked time), as opposed to fmt_duration_hm's
    exact form for a window's own configured length.

    duplicated from static/js/check-modal.js::ccDurationPhrase - the modal needs the same
    phrasing client-side without a round trip to the server."""
    if seconds < 60:
        return 'under a minute'
    mins = round(seconds / 60)

    def unit(v, word):
        return f'{v} {word}' if v == 1 else f'{v} {word}s'

    if mins < 90:
        return f'about {unit(mins, "minute")}'
    h, m = divmod(mins, 60)
    return f'about {unit(h, "hour")} {unit(m, "minute")}' if m else f'about {unit(h, "hour")}'


def fmt_gap_words(minutes) -> str:
    """60 -> '1 hour', -90 -> '1 hour 30 minutes', 12 -> '12 minutes': the size of a guide's
    time offset in words, never rounded, its direction the caller's ("earlier" / "later")."""
    h, m = divmod(abs(int(minutes)), 60)
    parts = [f'{n} {plural(n, word)}' for n, word in ((h, 'hour'), (m, 'minute')) if n]
    return ' '.join(parts) or '0 minutes'


def fmt_job_duration_line(avg_seconds, runs: int) -> str:
    """The Scheduled Jobs page's estimated-runtime line for one job, from
    (avg_seconds, runs) as returned by database.get_job_duration_estimate() /
    accounts.get_sync_duration_estimate(). The "Usually takes" wording is the approved
    dev/mockups/29 dashboard-rail mockup's jobDurationLine() (dev/changelog/592); the
    no-run-yet line was reworded in dev/changelog/1277, because a first-time user read
    "never completed a run" on built-in jobs as a failure. avg_seconds is None
    (never 0 - a job that has never completed a run must never borrow another job's
    number) when the job has no completed run yet."""
    if avg_seconds is None:
        return 'How long it takes is not known yet - it has not finished a run here.'
    basis = f'average of the last {runs} {plural(runs, "run")}'
    return f'Usually takes {fmt_duration_phrase(avg_seconds)} ({basis}).'


def fmt_job_last_run_line(when_et: str, phrase: str) -> str:
    """The Scheduled Jobs page's last-run line for one job, under its estimate: when the
    newest recorded run ended and how it went ('finished in about 2 minutes', 'failed:
    <reason>'). The phrase is the caller's, built from the job's own outcome vocabulary;
    this only fixes the sentence shape so every history table words it once."""
    return f'Last run {when_et}: {phrase}.'


def join_labels(labels) -> str:
    """'a', 'a and b', 'a, b and c' - the one list sentence (dev/changelog/1244). Repeats
    are dropped, order kept; empty in, empty string out."""
    labels = list(dict.fromkeys(labels))
    if not labels:
        return ''
    if len(labels) == 1:
        return labels[0]
    return ', '.join(labels[:-1]) + ' and ' + labels[-1]


# How many durations an event's sentence names before the rest becomes a count.
SECONDS_LIST_SHOWN = 12


def seconds_list(values, limit=None) -> str:
    """'4.0, 5.1 and 5.8 s' - a few durations, read in one breath. Unlike join_labels, a
    repeated value stays: three 12.0 s gaps are three gaps. Past `limit` the rest is a
    count: '4.0, 5.1 and 12 more s'."""
    parts = [f'{v:.1f}' for v in values]
    if limit is not None and len(parts) > limit:
        return f'{", ".join(parts[:limit])} and {len(parts) - limit} more s'
    if len(parts) <= 1:
        return f'{parts[0] if parts else ""} s'
    return f'{", ".join(parts[:-1])} and {parts[-1]} s'


def plural(n, one, many=None) -> str:
    """The word alone: plural(1, 'folder') -> 'folder', plural(2, 'folder') -> 'folders',
    plural(2, 'is', 'are') -> 'are'. counted() is the form that carries the number."""
    return one if n == 1 else (many or one + 's')


def counted(n, one, many=None) -> str:
    """'1 program' / '1,234 programs' - the number and its noun together."""
    return f'{n:,} {plural(n, one, many)}'


def length_words(length) -> str:
    """'1 hour 30 minutes', '45 minutes', 'no time at all': an exact length (a timedelta) in a
    sentence, whole minutes, where fmt_duration_phrase() rounds an estimate."""
    hours, rest = divmod(int(length.total_seconds()) // 60, 60)
    parts = ([counted(hours, 'hour')] if hours else []) + ([counted(rest, 'minute')] if rest else [])
    return ' '.join(parts) or 'no time at all'


def iso_or_none(value):
    """`value.isoformat()`, or None for a None value - the JSON payload spelling of an
    optional datetime. iso_seconds_or_none() below is the second-precision form;
    app/health_score.py keeps its own str() fallback for a breakdown that may hold a
    non-datetime, and says so at the definition."""
    return value.isoformat() if value else None


def iso_seconds_or_none(value):
    """iso_or_none() with the microseconds dropped - for a payload where the same instant
    must read the same whether it came from the importer or from a stored row (the search
    row payload, a rule's retrack event, a schedule comparison). None for None."""
    return value.strftime('%Y-%m-%dT%H:%M:%S') if value else None


def first_line(text, limit, fallback='no reason given'):
    """The first line of a stored error, cut to `limit` characters with an ellipsis, or
    `fallback` for empty text - what a one-line status says about a failure."""
    lines = (text or '').strip().splitlines()
    line = lines[0] if lines else fallback
    return line if len(line) <= limit else line[:limit - 3].rstrip() + '...'


def lower_first(text):
    """A label lowered for use mid-sentence: 'Channel name' -> 'channel name'."""
    return text[:1].lower() + text[1:]
