"""Manual channel grouping: member ranking + the suggest-duplicates helper.

A ChannelGroup (app/database.py) is a user-defined set of duplicate feeds of one
logical channel. The group appears in the TV Guide as a single row; recordings
created from it resolve to the highest-scored member at record start
(app/recorder.py) and fail over to the next-best member when the active feed dies
(app/watchdog.py). Routes live in app/routes/channel_groups.py.
"""
import collections
import json
import logging
import math
import re
import statistics
from datetime import datetime, timezone

from .fmt_utils import counted, iso_or_none, join_labels, plural

log = logging.getLogger(__name__)

# Ranking-only neutral score for members that have never been observed. Display
# code deliberately shows "untested" instead (e.g. routes/channels.py channel
# detail) - do not reuse this constant for display. 80 is where such a channel belongs on
# prod's scores, not the middle of the scale (dev/changelog/2372): a pass scores about 100 and
# a failure about 10, so 86% of scored ordinary channels sit at 90 or more, and 90% of them
# passed their first check. Unscored ranks above one that keeps failing now and then, and below
# one known to work. A PPV, event or team channel ranks by its category's record instead once
# there is one (event_channels.record_of(), dev/changelog/2447).
UNSCORED_NEUTRAL = 80

# Ranking-only fallback for the consecutive-FAILED-test streak that demotes a member
# to last-resort (dev/changelog/478) - mirrors channel_testing.failing_streak_threshold's
# own default (app/config.py _DEFAULTS). Callers that already have cfg loaded pass the
# live configured value explicitly; this is the fallback for the few that don't.
DEFAULT_FAILING_STREAK_THRESHOLD = 3
# How far back a channel's own health checks feed its bitrate for a format ranking
# (`channel_testing.bitrate_window_days`). One check is a noisy snapshot - the same feed
# measured 5659 kbps one night and 3234 the next - and members on different test
# schedules were compared one snapshot each, taken weeks apart (dev/changelog/1487).
DEFAULT_BITRATE_WINDOW_DAYS = 14

# Suggest-candidates ranking order, shared with app/routes/channel_groups.py::suggest -
# lower is better/stronger. A candidate matched by both epg_id and name outranks an
# epg_id-only or name-only match; a format-confirmed candidate outranks unverified,
# which outranks a known-different (incompatible) one.
MATCH_REASON_STRENGTH = {'epg_id+name': 0, 'epg_id': 1, 'name': 2}
FORMAT_STATUS_STRENGTH = {'confirmed': 0, 'unverified': 1, 'different': 2}

# The TV Guide check's name and the one sentence every page that names it uses, so no page
# explains it as a group of identical feeds or as the TV Guide itself (dev/changelog/1289).
# The stored job carries the name; migration 100 renamed the old "TV Guide Channels" ones.
SYSTEM_CHECK_NAME = 'TV Guide health check'
SYSTEM_CHECK_SENTENCE = ('Automatic health check: it tests all channels that you have added '
                         'to your TV Guide.')


# How many channels a group's (or a game's) channel list draws at once, and the one stored answer
# every such page shares: a size picked on one group is the size on every group.
ROW_PAGE_SIZES = (50, 100, 250, 500, 'all')
DEFAULT_ROW_PAGE_SIZE = 100
ROW_PAGE_SIZE_PREF = 'group_detail_page_size'


def read_row_page_size():
    """The size the person last picked for a channel list, or the default when none is stored or
    the stored value is not on the menu (a hand-edited row). The /api/user-prefs route stores
    whatever it is sent, so the value is checked here, where it is read."""
    from . import db
    from .database import UserPref
    pref = db.session.get(UserPref, ROW_PAGE_SIZE_PREF)
    try:
        value = json.loads(pref.value) if pref and pref.value else None
    except ValueError:
        log.warning('Stored %s is not valid JSON - using %s.', ROW_PAGE_SIZE_PREF, DEFAULT_ROW_PAGE_SIZE)
        return DEFAULT_ROW_PAGE_SIZE
    return value if value in ROW_PAGE_SIZES else DEFAULT_ROW_PAGE_SIZE


#: What effective_score() goes by for a channel (ranked_by()).
RANKED_BY_SCORE = 'score'          # its own lifetime health score
RANKED_BY_RECORD = 'record'        # none of its own: its category's record on its provider
RANKED_BY_NEUTRAL = 'neutral'      # none of its own and no record: UNSCORED_NEUTRAL


def _unscored_record(channel):
    from .event_channels import record_of
    return record_of(channel.account_id, channel.category_name)


def ranked_by(channel) -> str:
    """Which RANKED_BY_* number effective_score() starts from, for words that name it."""
    if channel.health_score is not None:
        return RANKED_BY_SCORE
    return RANKED_BY_NEUTRAL if _unscored_record(channel) is None else RANKED_BY_RECORD


def effective_score(channel) -> int:
    """0-100 ranking score: lifetime health score plus the manual adjustment, clamped. A channel
    never observed starts from its category's record where that ranks it (a PPV, event or team
    category, event_channels.record_of()), else from UNSCORED_NEUTRAL. A row read by columns
    needs account_id and category_name beside the two score columns."""
    base = channel.health_score
    if base is None:
        record = _unscored_record(channel)
        base = UNSCORED_NEUTRAL if record is None else record.rank
    return int(round(max(0, min(100, base + (channel.manual_health_adjustment or 0)))))


def score_words(channel) -> str:
    """effective_score() as a message names it, never calling it a score of its own when the
    channel has none."""
    number = effective_score(channel)
    return f'score {number}' if channel.health_score is not None else f'no health score yet, ranks as {number}'


def is_streaking(channel, streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD) -> bool:
    """True when `channel` has failed its last `streak_threshold`-or-more health
    checks in a row (Channel.consecutive_test_failures, maintained by
    app/health_score.py::apply_test_health_observation). `streak_threshold <= 0`
    disables the concept entirely - a distinct signal from effective_score, kept
    separate per CLAUDE.md 'one flag, one meaning' (see channel_failing_reason)."""
    return streak_threshold > 0 and (channel.consecutive_test_failures or 0) >= streak_threshold


def resolution_pixels(resolution) -> int:
    """width * height off a "1920x1080" string, 0 when it cannot be parsed. One spelling
    of the parse, shared by the member ranking and the bucket ranking so the two cannot
    disagree about which of two formats is the larger picture."""
    try:
        w_str, h_str = resolution.split('x', 1)
        return int(w_str) * int(h_str)
    except (ValueError, AttributeError):
        return 0


# The tiers of rank_members(), best first. A row's tier comes before its score, and a row never
# rides its stream's place into a better one.
RANK_USUAL = 0
RANK_LANGUAGE = 1       # measured in another language than the wanted one (audio_language)
RANK_STREAKING = 2      # on a failing streak (is_streaking())
RANK_TRIED_LAST = 3     # a person set it to be tried last (channel_avoids.tried_last())


def rank_tier(ch, streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD, test=None, want='') -> int:
    """Which RANK_* tier `ch` is in. One a person set to be tried last goes after one on a
    failing streak, as it does for a game (seat_moves.PLACE_*): the mark says it is used only
    when nothing else will start. `test` is its latest check and `want` audio_language.wanted(),
    read once by the caller: without them no channel is in RANK_LANGUAGE."""
    from .audio_language import in_another
    from .channel_avoids import tried_last
    if tried_last(ch):
        return RANK_TRIED_LAST
    if is_streaking(ch, streak_threshold):
        return RANK_STREAKING
    return RANK_LANGUAGE if in_another(test, want) else RANK_USUAL


def is_last_resort(ch, streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD, latest_by_channel=None) -> bool:
    """Whether `ch` is one no preference about connections or backends may put ahead of an
    ordinary channel: in another language than the wanted one (by its test in
    `latest_by_channel`), on a failing streak, or set to be tried last."""
    from .audio_language import wanted
    test = (latest_by_channel or {}).get(ch.id)
    return rank_tier(ch, streak_threshold, test, wanted() if test is not None else '') > RANK_USUAL


def gives_way(ch, members, streak_threshold, latest_by_channel, taken=frozenset()) -> bool:
    """Whether a preference about connections or backends that lands on `ch` is dropped for the plain
    order: it is on a failing streak, or a member in a better tier could be had without it (`taken`
    are the ones that could not). With every one held back alike there is nothing better to go to,
    and the preference stands."""
    from .audio_language import wanted
    if not is_last_resort(ch, streak_threshold, latest_by_channel):
        return False
    if is_streaking(ch, streak_threshold):
        return True
    latest = latest_by_channel or {}
    want = wanted()

    def tier(m):
        return rank_tier(m, streak_threshold, latest.get(m.id), want)
    return any(tier(m) < tier(ch) for m in members if m.id not in taken)


def _held_back(ch, latest_by_channel, want) -> int:
    """0 for a channel with a say in a format, else how far back what holds it puts it: in another
    language than `want`, then set to be tried last. A format is never decided by, or kept for,
    one of these while a channel held back less is there (filter_by_format())."""
    tier = rank_tier(ch, 0, latest_by_channel.get(ch.id), want)
    return 0 if tier == RANK_USUAL else tier


def _own_rank_key(ch, latest_by_channel, streak_threshold, want='') -> tuple:
    """One row's own place in rank_members()' order, lower first: its tier (rank_tier()),
    then effective score, then the three quality signals, then id."""
    test = latest_by_channel.get(ch.id)
    if test is None:
        bitrate, pixels, fps = -1, 0, -1
    else:
        bitrate = getattr(test, 'bitrate_kbps', None)
        fps = getattr(test, 'fps', None)
        bitrate = -1 if bitrate is None else bitrate
        pixels = resolution_pixels(getattr(test, 'resolution', None))
        fps = -1 if fps is None else fps
    return (rank_tier(ch, streak_threshold, test, want), -effective_score(ch),
            -bitrate, -pixels, -fps, ch.id)


def member_stream_key(ch):
    """Which provider stream a member row is: duplicate_streams.row_key()."""
    from .duplicate_streams import row_key
    return row_key(ch)


def stream_count(channels) -> int:
    """How many channels these loaded member rows are: a provider stream is one channel
    however many accounts' rows of it a group holds (DESIGN-provider-streams.md 8.2)."""
    return len({member_stream_key(ch) for ch in channels if ch is not None})


# How many channels a group holds, and how many of them it records from.
ChannelCount = collections.namedtuple('ChannelCount', 'channels recording')


def channel_counts(group_ids) -> dict:
    """{group id: ChannelCount} for stored groups, every id asked about answered: the one
    count of a group's channels every page prints (the groups list, the guide's badge, a
    search's group row, the pickers). A member is a provider channel, so this counts member
    rows (dev/changelog/2032). One query per 500 groups, never a relationship load per
    group."""
    from . import db
    from .database import ChannelGroupMember
    from .db_utils import chunked
    ids = sorted({g for g in group_ids if g is not None})
    counts = {gid: [0, 0] for gid in ids}
    for chunk in chunked(ids, 500):
        rows = db.session.query(
            ChannelGroupMember.group_id, ChannelGroupMember.recording_enabled,
        ).filter(ChannelGroupMember.group_id.in_(chunk),
                 ChannelGroupMember.provider_channel_id.isnot(None))
        for gid, recording in rows:
            counts[gid][0] += 1
            if recording:
                counts[gid][1] += 1
    return {gid: ChannelCount(held, recorded) for gid, (held, recorded) in counts.items()}


def rank_members(members, latest_by_channel=None, exclude_ids=frozenset(),
                  streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD, streams=None):
    """Members sorted best-first: non-streaking members by effective score, then by the
    quality signals in _format_sort_key's own order - measured bitrate, then picture
    size, then frame rate - and only then id ascending; then streaking members the same
    way, then the ones a person set to be tried last (rank_tier()). With a language wanted, the
    ones measured in another go between the first two (app/audio_language.py), a stated exception
    to health score ranking. A streaking member ranks last-resort, never excluded outright, so a group where
    every member is streaking still hands back its best-scoring one rather than nothing
    (CLAUDE.md Product Principle 2: complete the recording at almost all costs).

    **Health score strictly dominates; the quality signals only break its exact ties.**
    That is the difference between this and the blended quality score CLAUDE.md's "Format
    lock filters, health score ranks" rule forbids - ranking on bitrate would pick a dead
    8 Mb/s feed over a live 3 Mb/s one, which is the failure this app exists to prevent.
    Two members that score identically have already passed that test equally, and there
    the goal is the higher-quality recording, so every signal that indicates quality is
    consulted before falling back to insertion order (dev/changelog/890).

    Unmeasured sorts last in each of the three, matching _format_sort_key's -1
    convention: an untested member must never sort as if it had the highest bitrate.

    **Rows that are one provider stream are one member** (member_stream_key(),
    DESIGN-provider-streams.md 8.2): a stream takes the place of its best-placed row and
    its other rows follow it directly, in their own order, taking no place of their own.
    So when the best row cannot be used (its account is busy, blocked or excluded here),
    the next pick is the same stream through another account, before a different stream.
    A row on a failing streak, in another language, or set to be tried last, never rides its stream's place: it
    stays in its own tier. `streams` (stream_candidates()) adds the copies a group brings in from other
    accounts, which follow their stream's member rows, and the place of a stream whose
    best row is not in `members` at all. Its `ahead` streams go first inside their tier: PPV, event and
    team channels that passed this recording's check just before it starts, which no score holds
    (DESIGN-sports-data.md 20.3).

    `latest_by_channel` is an optional channel_id -> ChannelTest map (e.g. from
    latest_tests_by_channel) supplying those tie-breaks; omit it (or pass None) to fall
    straight through to the id tie-break, as before this param existed."""
    from .audio_language import wanted
    latest_by_channel = latest_by_channel or {}
    want = wanted() if latest_by_channel else ''
    brought = streams.brought if streams is not None else {}
    lead = dict(streams.lead_keys) if streams is not None else {}
    ahead = streams.ahead if streams is not None else frozenset()
    own = {}
    for ch in members:
        own[ch.id] = key = _own_rank_key(ch, latest_by_channel, streak_threshold, want)
        if ch.id in brought:
            continue
        stream = member_stream_key(ch)
        if stream not in lead or key < lead[stream]:
            lead[stream] = key

    def _key(ch):
        mine = own[ch.id]
        stream = member_stream_key(ch)
        place, later = lead.get(stream, mine), stream not in ahead
        if ch.id in brought:
            return (mine[0], later, place, 1, (brought[ch.id][0],))
        return (mine[0], later, place, 0, mine)

    return sorted((ch for ch in members if ch.id not in exclude_ids), key=_key)


def pick_best_member(members, latest_by_channel=None, exclude_ids=frozenset(),
                      streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD, streams=None):
    """Highest-ranked member not excluded, or None - see rank_members for ordering."""
    ranked = rank_members(members, latest_by_channel, exclude_ids, streak_threshold, streams)
    return ranked[0] if ranked else None


# A group's candidates with the copies its members bring in (stream_candidates()).
# `channels` is the members handed in followed by the copies; `brought` maps each copy's id
# to (its order among the copies, the member row it stands in for); `lead_keys` is the
# place of each stream by its best-placed row, rows that only lend their place included; `ahead`
# is the streams a recording's own last check found working (event_channels.passed_before_start()).
StreamCandidates = collections.namedtuple('StreamCandidates', 'channels brought lead_keys ahead',
                                          defaults=(frozenset(),))


def stream_candidates(group, members, latest_by_channel, cfg,
                      streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD, lend=(), blocked=None,
                      allowed=None, skip_accounts=frozenset(), dead_keys=frozenset(),
                      exclude_ids=frozenset(), ahead=frozenset()) -> StreamCandidates:
    """`members` (the ones `group` may record from right now, before its format lock) with
    the copies they bring: for each member's provider stream, its row on every other account
    that could be used now (DESIGN-provider-streams.md 8.1). The ONE place a group's copies
    are gathered, for record start, failover, the block preview, the pre-record check and
    the IPTV output's live pick, so none of them brings a copy the others would not.

    Called BEFORE the format lock and the recording's format pin, whose filters then judge
    the copies like any candidate: a copy is its member's stream, so it carries its member's
    measured format (`latest_by_channel` gains each copy's entry, its member's), and a copy
    that matches the lock is a real survivor where its blocked member is not.

    A copy is never brought from an account the person turned off for that channel in
    `group` (ChannelGroupMember.account_offs, set_account_off()), nor from the account of
    a row already in `members` or `lend` for the stream: another row of that account is
    the same request twice. Nor from one in `skip_accounts`, nor a row in `exclude_ids`
    (one that already failed this run), nor for a stream in `dead_keys`. The rest are
    narrowed as every use of a copy is (duplicate_streams.narrow_copies: blocked, outside
    `allowed`, switched off), one copy an account.

    `lend` are member rows that are not candidates now but whose trouble is their
    account's (a block): they still bring their copies, and their stream keeps the place
    they earned it. `ahead` is handed on to the ranking (rank_members()).

    One query for the streams' rows and narrow_copies()' fixed handful; none for members
    in no cluster."""
    from .audio_language import wanted
    from .duplicate_streams import narrow_copies, playable_rows_by_stream
    members = list(members)
    want = wanted(cfg)
    holders = members + [ch for ch in lend if ch is not None]
    lead_keys, lead_row = {}, {}
    for ch in holders:
        key = _own_rank_key(ch, latest_by_channel, streak_threshold, want)
        stream = member_stream_key(ch)
        if stream not in lead_keys or key < lead_keys[stream]:
            lead_keys[stream], lead_row[stream] = key, ch
    member_ids = {ch.id for ch in holders}
    # The accounts no copy of each stream is brought from: the ones its rows here are
    # already on, and the ones the person turned off for it in this group.
    held = {}
    for ch in holders:
        held.setdefault(member_stream_key(ch), set()).add(ch.account_id)
    if group is not None:
        for m in group.memberships:
            if m.account_offs:
                held.setdefault(m.provider_channel_id, set()).update(m.off_account_ids)
    copies = []
    for stream, rows in playable_rows_by_stream(holders, cfg).items():
        if stream in dead_keys:
            continue
        taken = held.get(stream, set()) | set(skip_accounts)
        for row in rows:
            if row.id in member_ids or row.id in exclude_ids or row.account_id in taken:
                continue
            taken.add(row.account_id)
            copies.append(row)
    if copies:
        if blocked is None:
            blocked = blocked_account_ids_now()
        copies = narrow_copies(copies, blocked, allowed)
    brought = {}
    for order, row in enumerate(copies):
        member = lead_row[member_stream_key(row)]
        brought[row.id] = (order, member)
        if latest_by_channel.get(member.id) is not None:
            latest_by_channel.setdefault(row.id, latest_by_channel[member.id])
    return StreamCandidates(members + copies, brought, lead_keys, frozenset(ahead))


def stands_in_for(streams, channel):
    """The member row `channel` was brought in for (stream_candidates()), or None when it
    is a member itself."""
    if streams is None or channel is None:
        return None
    entry = streams.brought.get(channel.id)
    return entry[1] if entry is not None else None


# Decoration tokens providers append to duplicate feeds of the same channel
# (quality/codec/region variants). Removed before name comparison so
# "US: FS1 FHD" and "FS1 HD [4K]" normalize to the same key. EAST/WEST are
# included deliberately: they're strong duplicate *candidates* worth suggesting
# even though time-shifted feeds may not belong in one group - the user decides.
_DECORATION_TOKENS = {
    'hd', 'fhd', 'uhd', 'sd', '4k', '8k', 'hevc', 'h264', 'h265',
    '50fps', '60fps', 'raw', 'vip', 'backup',
    'us', 'usa', 'uk', 'ca', 'east', 'west',
}

_PREFIX_RE = re.compile(r'^[a-z]{2,3}\s*[:|\-]\s*', re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r'[^a-z0-9 ]+')


def normalize_channel_name(name: str) -> str:
    """Collapse a channel name to a comparison key: lowercase, leading country
    prefix ("US:", "USA |") dropped, punctuation dropped, decoration tokens
    dropped, whitespace collapsed. Returns '' if nothing meaningful remains."""
    s = _PREFIX_RE.sub('', (name or '').lower())
    s = _NON_ALNUM_RE.sub(' ', s)
    words = [w for w in s.split() if w not in _DECORATION_TOKENS]
    return ' '.join(words)


def format_key(test):
    """The (resolution, fps-rounded) identity used to decide whether two feeds are
    the *same video format* for grouping. Returns None when the format is unknown
    (no test, a test that did not complete, or one missing resolution or fps).

    - Resolution: the exact ffprobe string ("1920x1080") - both sides come from
      ffprobe so exact-string equality is correct.
    - FPS: rounded to the nearest integer, so broadcast fractional rates compare
      equal to their nominal (29.97≈30, 59.94≈60, 23.976≈24). Never compare raw floats.
    - Bitrate is deliberately NOT part of the key: same-format feeds routinely differ
      in bitrate and that must never block grouping.
    - **Only a COMPLETED test measures a format.** A failed or cancelled check may have
      probed the provider's offline placeholder rather than the feed, and that clip has
      its own resolution and frame rate - so honoring it lets a momentary outage restate
      what the channel *is* and filter the member out of every recording until some later
      check happens to succeed. The same run's damage is already priced in by the health
      score, which is the half of the model allowed to judge a bad check (CLAUDE.md
      "format lock filters, health score ranks"); reading it a second time here is the
      lock doing health score's job. Erring toward not-filtering is the cheaper error:
      a member wrongly blocked costs a recording source, while a member wrongly kept
      costs a mixed-format concat, measured harmless on this machine (dev/changelog/754).
      The asymmetry this removes was live - of two failed checks on the same placeholder,
      the one ffprobe got numbers out of blocked its member and the one it did not left
      the member eligible (dev/docs/BUGS.md 2026-09-14).
    """
    from .database import TEST_STATUS_COMPLETED
    if test is None or getattr(test, 'status', None) != TEST_STATUS_COMPLETED:
        return None
    return format_key_from(getattr(test, 'resolution', None), getattr(test, 'fps', None))


def format_key_from(resolution, fps):
    """format_key() over a loose (resolution, fps) pair, for a source that spells the
    two fields differently. One rounding rule, in one place: a second copy of
    `round(fps)` elsewhere would let two callers disagree about whether 59.94 and 60
    are the same format, which is the whole question the key exists to answer."""
    res = (resolution or '').strip()
    if not res or not fps:
        return None
    return (res, round(fps))


def segment_format_key(seg):
    """The format_key of a RecordingSegment, from the capture-time ffprobe the watchdog
    ran against the segment file (`probe_resolution`/`probe_fps`).

    This is what was actually captured, not what a health check once measured off the
    same channel - which is why the recording's format pin is sourced from it
    (DESIGN-channel-groups-model.md 5.1, dev/changelog/754). None when the segment was
    never probed, which reads as "unknown", never as "different"."""
    if seg is None:
        return None
    return format_key_from(getattr(seg, 'probe_resolution', None),
                           getattr(seg, 'probe_fps', None))


def segment_pin_format_key(seg):
    """The format_key a RecordingSegment contributes to its recording's PIN: the later,
    settled reading of its tail when the watchdog took one (`probe_settled_resolution` /
    `probe_settled_fps`), else what it opened at. segment_format_key() keeps answering
    "what did it open at" for the format-change events and the Segments table; only the
    pin prefers the settled reading, because the pin's job is to match the file as it is
    going to be, not as its first two megabytes were (dev/changelog/1308)."""
    if seg is None:
        return None
    settled = format_key_from(getattr(seg, 'probe_settled_resolution', None),
                              getattr(seg, 'probe_settled_fps', None))
    return settled if settled is not None else segment_format_key(seg)


def recording_formats(segments):
    """The distinct segment_format_keys a recording's file holds, in the order they first
    appear, over segments already loaded in segment order. More than one means the finished
    file changes format part-way through while its header describes only the first.

    Pure - reads no DB, so a per-row caller pays nothing for it. The first key is the one
    recorder.recording_format_pin() picks, for the same reasons: an unprobed segment is
    unknown, not different, and an excluded segment was never joined into the file
    (dev/changelog/957)."""
    keys = []
    for seg in segments:
        if getattr(seg, 'excluded_reason', None) is not None:
            continue
        key = segment_format_key(seg)
        if key is not None and key not in keys:
            keys.append(key)
    return keys


def file_format_stretches(survey):
    """What a whole-file format survey says about the file's formats, keyed the way the
    segments are: {'first': key, 'main': key, 'others': [(key, seconds, [(start, end),
    ...]), ...]}, or None when the survey recorded no stretches (it failed, or predates
    dev/changelog/1201).

    `main` is the format the file holds longest and `first` the one its header describes;
    `others` is every other format in order of first appearance, empty for a file that held
    one format throughout. Adjacent stretches that key the same are one stretch: 59.94 and
    60 are one format here exactly as they are for the pin.

    Pure - the survey dict is already in hand wherever this is asked. This is the answer
    to "does the file change format, where, and for how long"; recording_formats() answers
    only what each segment OPENED at, which a short stretch after a restart can misstate in
    both directions (dev/changelog/1201)."""
    runs = (survey or {}).get('format_runs')
    if not runs:
        return None
    totals = {}
    for w, h, rate, seconds in survey.get('format_seconds') or ():
        key = format_key_from(f'{w}x{h}', rate)
        if key is not None:
            totals[key] = totals.get(key, 0.0) + float(seconds)
    stretches = {}
    order = []
    prev_key = None
    for start, end, w, h, rate in runs:
        key = format_key_from(f'{w}x{h}', rate)
        if key is None:
            continue
        if key not in stretches:
            stretches[key] = []
            order.append(key)
        if key == prev_key and stretches[key]:
            stretches[key][-1] = (stretches[key][-1][0], end)
        else:
            stretches[key].append((start, end))
        prev_key = key
    # A format first seen past the listed stretches is still in the totals.
    for key in totals:
        if key not in stretches:
            stretches[key] = []
            order.append(key)
    if not order:
        return None
    for key in order:
        totals.setdefault(key, sum(e - s for s, e in stretches[key]))
    main = max(order, key=lambda k: totals[k])
    return {'first': order[0], 'main': main,
            'others': [(k, totals[k], stretches[k]) for k in order if k != main]}


def format_label(key) -> str:
    """Human-readable label for a format_key tuple, e.g. "1920x1080 @ 60"."""
    if not key:
        return 'unknown'
    res, fps = key
    return f'{res} @ {fps}'


def classify_group_formats(channels, latest_by_channel):
    """Partition would-be group members by video format for the grouping guard.

    `latest_by_channel` maps channel_id -> latest ChannelTest (or omits untested
    channels). Returns a dict:
      {
        'buckets': {format_key: [channel, ...], ...},   # only KNOWN formats
        'untested': [channel, ...],                     # unknown format (no usable test)
        'distinct_known': int,                          # len(buckets)
      }
    A hard mismatch exists when distinct_known >= 2. Pure/DB-free so it stays
    unit-testable - the caller supplies the test map.
    """
    buckets = {}
    untested = []
    for ch in channels:
        key = format_key(latest_by_channel.get(ch.id))
        if key is None:
            untested.append(ch)
        else:
            buckets.setdefault(key, []).append(ch)
    return {'buckets': buckets, 'untested': untested, 'distinct_known': len(buckets)}


# The four named auto-select-format strategies (dev/changelog/494, planned
# 2026-08-06). Deliberately not a single blended "quality score" - CLAUDE.md Product
# Principle 1, a number the user cannot explain is worse than no number.
FORMAT_STRATEGIES = ('highest_bitrate', 'highest_resolution', 'most_channels', 'balanced')
# duplicated from static/js/format-plan.js FORMAT_STRATEGY_LABELS - the dropdown's labels
# are built client-side and a server-side prose string (the GROUP_FORMAT_STRATEGY_APPLIED
# event) has to name the same strategy the user picked with the same words. Parity with
# FORMAT_STRATEGIES and with the JS list is asserted in tests.
FORMAT_STRATEGY_LABELS = {
    'highest_bitrate': 'Highest bitrate',
    'highest_resolution': 'Highest resolution',
    'most_channels': 'Most channels',
    'balanced': 'Balanced',
}
BALANCED_COVERAGE_FLOOR = 0.60
# A WARN feed played, it just didn't play cleanly - it counts as healthy for format
# selection. FAIL, CANCELLED and never-tested channels are excluded from both the tally
# and the kept set. Mirrors app/routes/channel_tests.py::_test_status_label's own values.
HEALTHY_TEST_LABELS = frozenset({'PASS', 'WARN'})


def healthy_channels(channels, latest_by_channel) -> list:
    """`channels` whose latest test is healthy enough to count toward a format decision -
    see HEALTHY_TEST_LABELS. Pure/DB-free; late-imports _test_status_label (the single
    PASS/WARN/FAIL/CANCELLED/WAITING derivation) to keep this module free of an
    import-time dependency on a routes module, matching this file's existing late-import
    convention (see evaluate_and_reconcile_group)."""
    from .routes.channel_tests import _test_status_label
    return [ch for ch in channels
            if _test_status_label(latest_by_channel.get(ch.id)) in HEALTHY_TEST_LABELS]


def _channel_measurement(channel_id, test, window_by_channel):
    """One channel's bitrate and bits-per-pixel for a format ranking, with the times of
    the health checks they came from: `(bitrate_kbps, bpp, [test_started_at...], n)`.

    The median of the channel's own healthy checks inside the recency window that measured
    the SAME format as its latest check, its latest check alone when it has none - nothing
    is ever dropped to None for being old. One check is a noisy snapshot (a 43% swing on
    one feed a day apart), and the window is what stops a bucket measured on a bad night
    losing to one measured on a good night three weeks earlier (dev/changelog/1487).

    Same format only, because bitrate scales with the picture: a channel now at 720p30
    whose window holds last week's 1080p60 readings would carry a 720p bucket's median up
    on 1080p numbers, which is the non-comparable figure the window exists to remove.
    Healthy only (PASS or WARN), because a FAILED check stores the bitrate of whatever it
    captured before the verdict - a provider's offline clip, a stalled capture."""
    from .routes.channel_tests import _test_status_label
    key = format_key(test)
    window = [t for t in (window_by_channel or {}).get(channel_id) or []
              if format_key(t) == key and _test_status_label(t) in HEALTHY_TEST_LABELS]
    rates = [t.bitrate_kbps for t in window if t.bitrate_kbps is not None]
    if rates:
        bpps = [t.bits_per_pixel_frame for t in window if t.bits_per_pixel_frame is not None]
        times = [t.test_started_at for t in window
                 if getattr(t, 'test_started_at', None) is not None]
        return (statistics.median(rates),
                statistics.median(bpps) if bpps else test.bits_per_pixel_frame,
                times, len(rates))
    started = getattr(test, 'test_started_at', None)
    return (test.bitrate_kbps, test.bits_per_pixel_frame,
            [started] if started is not None else [],
            1 if test.bitrate_kbps is not None else 0)


def format_buckets(channels, latest_by_channel, rank_ids=None, window_by_channel=None) -> list:
    """Healthy channels grouped by video format (format_key) - one bucket per distinct
    (resolution, fps). A channel with an unknown format is dropped; a bucket needs a
    known format to be selectable. Each bucket:
      {'key', 'label', 'resolution', 'fps', 'pixels', 'channel_ids', 'count',
       'pass_count', 'warn_count', 'median_bitrate_kbps', 'median_bpp',
       'rank_count', 'rank_median_bitrate_kbps', 'rank_median_bpp',
       'rank_measurement_count', 'rank_measured_from', 'rank_measured_to',
       'rank_measured_span_days'}
    'pixels' = width * height parsed off the resolution string (so each strategy's sort
    key doesn't re-parse it). Medians are statistics.median over non-None values, None
    when the bucket has none - never silently substitute a number. Pure/DB-free.

    **The format is the latest check's; the bitrate is the window's.** `latest_by_channel`
    decides which bucket a channel sits in and whether it is healthy - what the feed
    measures NOW. `window_by_channel` (channel_id -> that channel's checks inside
    `channel_testing.bitrate_window_days`, any job) feeds each channel's bitrate and
    bits-per-pixel as a median over its own recent checks, through _channel_measurement();
    None ranks every channel on its latest check alone, as before the window existed. The
    `rank_measured_*` fields say what the ranking rested on - how many checks, and how far
    apart the oldest and newest were - so a lock that moved on measurements weeks apart
    says so rather than reading as a change in the feeds (dev/changelog/1487).

    **The bucket answers two different questions and keeps them apart.** `count`,
    `channel_ids` and `median_*` describe every channel handed in: that is the MEMBERSHIP
    question ("who matches this format"), which the create-group and clone previews
    show per member, so narrowing it would describe members nobody asked about.
    `rank_count` and `rank_median_*` describe only `rank_ids` - the members the lock will
    actually filter, i.e. the recording-enabled ones - and are what the strategies rank
    on. `rank_ids=None` ranks over everyone, which is the right answer for a group with
    nothing recording-enabled yet (a clone starts that way) and reproduces the behavior
    that predates the split.

    `pass_count`/`warn_count` split the healthy set by test label. A WARN still counts as
    healthy - see HEALTHY_TEST_LABELS - so a bucket can win on channels that are every
    one of them warning, and the surfaces that show a bucket owe the user that number
    rather than the word "healthy" on its own (dev/changelog/890)."""
    from .routes.channel_tests import _test_status_label
    by_key = {}
    for ch in channels:
        test = latest_by_channel.get(ch.id)
        label = _test_status_label(test)
        if label not in HEALTHY_TEST_LABELS:
            continue
        key = format_key(test)
        if key is None:
            continue
        bitrate, bpp, times, n = _channel_measurement(ch.id, test, window_by_channel)
        by_key.setdefault(key, []).append((ch, label, bitrate, bpp, times, n))

    def _median(values):
        return statistics.median(values) if values else None

    buckets = []
    for key, rows in by_key.items():
        res, fps = key
        ranked = rows if rank_ids is None else [r for r in rows if r[0].id in rank_ids]
        rank_times = [t for row in ranked for t in row[4]]
        measured_from = min(rank_times) if rank_times else None
        measured_to = max(rank_times) if rank_times else None
        buckets.append({
            'key': key,
            'label': format_label(key),
            'resolution': res,
            'fps': fps,
            'pixels': resolution_pixels(res),
            'channel_ids': [row[0].id for row in rows],
            'count': len(rows),
            'pass_count': sum(1 for row in rows if row[1] == 'PASS'),
            'warn_count': sum(1 for row in rows if row[1] != 'PASS'),
            'median_bitrate_kbps': _median([row[2] for row in rows if row[2] is not None]),
            'median_bpp': _median([row[3] for row in rows if row[3] is not None]),
            'rank_count': len(ranked),
            'rank_median_bitrate_kbps': _median(
                [row[2] for row in ranked if row[2] is not None]),
            'rank_median_bpp': _median([row[3] for row in ranked if row[3] is not None]),
            'rank_measurement_count': sum(row[5] for row in ranked),
            'rank_measured_from': iso_or_none(measured_from),
            'rank_measured_to': iso_or_none(measured_to),
            'rank_measured_span_days': (round((measured_to - measured_from).total_seconds()
                                              / 86400) if rank_times else None),
        })
    return buckets


def _format_sort_key(strategy, bucket):
    """Ascending sort key tuple for `strategy` - the winner is min(buckets, key=this).
    A None median substitutes -1 so an unmeasured bucket can never silently sort as if
    it had the highest bitrate; never leave a tie resolving to insertion order.

    Reads the `rank_*` statistics, never `count`/`median_bitrate_kbps`: a lock exists to
    filter recording candidates, so it is ranked over the members it will actually filter
    (format_buckets' `rank_ids`). The membership figures stay on the bucket for the
    surfaces that report who matches."""
    bitrate = bucket['rank_median_bitrate_kbps']
    bitrate = -1 if bitrate is None else bitrate
    if strategy == 'highest_bitrate':
        return (-bitrate, -bucket['pixels'], -bucket['fps'], bucket['resolution'])
    if strategy == 'highest_resolution':
        return (-bucket['pixels'], -bucket['fps'], -bitrate, bucket['resolution'])
    if strategy == 'most_channels':
        return (-bucket['rank_count'], -bitrate, -bucket['pixels'], -bucket['fps'],
                bucket['resolution'])
    raise ValueError(f'unknown format strategy: {strategy}')


def _rankable_buckets(buckets):
    """The buckets a strategy may pick from: those holding at least one of the members
    the lock will filter (`rank_count`).

    A bucket with none of them cannot be a correct answer to the question a lock exists
    to answer - it would filter out every member the group could record from, so every
    recording would fall through the zero-survivor override from the moment the lock was
    written rather than as the stale-lock exception that override was built for
    (dev/changelog/890). With `rank_ids=None` every bucket has rank_count == count and
    nothing is excluded."""
    return [b for b in buckets if b['rank_count'] > 0]


def _pick_format_bucket(strategy, buckets):
    """The winning bucket for `strategy`, or None when no bucket qualifies (no healthy
    formats at all, none holding a member the lock would filter, or - balanced only - no
    bucket clears the coverage floor)."""
    buckets = _rankable_buckets(buckets)
    if not buckets:
        return None
    if strategy == 'balanced':
        max_count = max(b['rank_count'] for b in buckets)
        floor = math.ceil(BALANCED_COVERAGE_FLOOR * max_count)
        eligible = [b for b in buckets if b['rank_count'] >= floor]
        if not eligible:
            return None
        return min(eligible, key=lambda b: _format_sort_key('highest_bitrate', b))
    return min(buckets, key=lambda b: _format_sort_key(strategy, b))


def _no_winner_rationale(strategy, buckets):
    """Why `strategy` picked nothing, naming the specific reason rather than one sentence
    covering three different situations - the three are fixed by three different actions,
    so a user told only "no eligible format" cannot act on it (CLAUDE.md: failure paths
    must be observable)."""
    if not buckets:
        return 'No format has enough healthy channels to build a merged channel on.'
    if not _rankable_buckets(buckets):
        return ('No measured format holds a channel this merged channel is set to record from. '
                'Turn Recording on for a channel, or pin a format by hand.')
    return (f'No format holds at least {int(BALANCED_COVERAGE_FLOOR * 100)}% as many '
            f'recordable channels as the largest one, so Balanced has nothing broad '
            f'enough to settle on.')


def _format_strategy_entry(strategy, buckets):
    """One FORMAT_STRATEGIES entry: the winning bucket restated as
    {'key', 'label', 'resolution', 'fps', 'channel_ids', 'count', 'rank_count',
    'pass_count', 'warn_count', 'rationale'}, or the no-winner shape with a plain-English
    reason.

    `count`/`channel_ids` are the MEMBERSHIP figures (every member measuring this format);
    `rank_count` is how many of those the group would actually record from, and is what
    the strategy ranked on. Both are reported because they answer different questions and
    one standing in for the other is how a bucket holding nothing recordable came to win
    a lock in the first place."""
    winner = _pick_format_bucket(strategy, buckets)
    if winner is None:
        return {'key': None, 'label': None, 'resolution': None, 'fps': None,
                'channel_ids': [], 'count': 0, 'rank_count': 0,
                'pass_count': 0, 'warn_count': 0,
                'rationale': _no_winner_rationale(strategy, buckets)}
    candidates = len(_rankable_buckets(buckets))
    bitrate = winner['rank_median_bitrate_kbps']
    bitrate_txt = (f'a median {bitrate / 1000:.2f} Mb/s' if bitrate is not None
                   else 'an unmeasured bitrate')
    # "channels" here is always the ranked population - the number that decided it. Saying
    # "healthy" and stopping there is what let a bucket whose every channel is warning read
    # as a clean win (dev/changelog/890).
    n = winner['rank_count']
    channels_txt = f'{n} {plural(n, "recordable channel")}'
    if winner['pass_count'] == 0:
        channels_txt += ' (every one of them warning)'
    if strategy == 'highest_bitrate':
        rationale = (f'{channels_txt} at {bitrate_txt}, the highest of '
                     f'{candidates} candidate formats')
    elif strategy == 'highest_resolution':
        rationale = (f"{channels_txt} at {winner['label']}, the largest picture of "
                     f'{candidates} candidate formats')
    elif strategy == 'most_channels':
        rationale = (f'{channels_txt}, the most of {candidates} candidate formats - '
                     f'a tie is broken by median bitrate, then picture size, then frame rate')
    else:
        rationale = (f'{channels_txt} at {bitrate_txt}, the highest bitrate among formats '
                     f'holding at least {int(BALANCED_COVERAGE_FLOOR * 100)}% as many '
                     f'recordable channels as the largest')
    # The two strategies that rank on bitrate say what the bitrate rested on. A bucket
    # measured on one bad night and a bucket measured on a good night three weeks earlier
    # are not comparable, and a lock that moved on that difference reads as the feeds
    # changing unless the sentence names the spread (dev/changelog/1487).
    from .database import GROUP_FORMAT_HIGHEST_BITRATE, GROUP_FORMAT_BALANCED
    if strategy in (GROUP_FORMAT_HIGHEST_BITRATE, GROUP_FORMAT_BALANCED) and bitrate is not None:
        rationale += '; ' + _measurement_clause(winner)
    return {'key': winner['key'], 'label': winner['label'], 'resolution': winner['resolution'],
            'fps': winner['fps'], 'channel_ids': winner['channel_ids'],
            'count': winner['count'], 'rank_count': winner['rank_count'],
            'pass_count': winner['pass_count'], 'warn_count': winner['warn_count'],
            'measurement_count': winner['rank_measurement_count'],
            'measured_from': winner['rank_measured_from'],
            'measured_to': winner['rank_measured_to'],
            'measured_span_days': winner['rank_measured_span_days'],
            'rationale': rationale}


def _measurement_clause(bucket) -> str:
    """The age spread of what a bitrate ranking rested on - "the bitrate is the median of
    61 health checks spanning 21 days" - relative rather than dated so it needs no timezone
    and reads the same in an event written months ago."""
    n = bucket['rank_measurement_count']
    checks = f'{n} {plural(n, "health check")}'
    span = bucket['rank_measured_span_days']
    if span is None:
        return f'the bitrate is the median of {checks}'
    if span < 1:
        return f'the bitrate is the median of {checks}, all within one day'
    return f'the bitrate is the median of {checks} spanning {span} {plural(span, "day")}'


def plan_format_selection(channels, latest_by_channel, rank_ids=None,
                          window_by_channel=None) -> dict:
    """The auto-select-format engine: for each of FORMAT_STRATEGIES, which format wins
    and why. Returns {'buckets', 'eligible_count', 'excluded_count', 'total',
    'rank_total', 'strategies': {strategy: entry, ...}}. Pure/DB-free - the caller
    supplies the test map (channel_id -> latest ChannelTest) and the recency window's
    tests (`window_by_channel`, see format_buckets). See format_buckets for what
    counts as healthy, how buckets are built and what `rank_ids` narrows, and
    _format_sort_key for the deterministic tie-break per strategy.

    `total` counts every channel handed in; `rank_total` counts the ones the lock would
    actually filter. The two differ on a group whose members are not all set to record,
    and a surface that shows one as if it were the other is describing a group the user
    does not have."""
    total = len(channels)
    buckets = format_buckets(channels, latest_by_channel, rank_ids=rank_ids,
                             window_by_channel=window_by_channel)
    eligible_count = sum(b['count'] for b in buckets)
    return {
        'buckets': buckets,
        'eligible_count': eligible_count,
        'excluded_count': total - eligible_count,
        'total': total,
        'rank_total': total if rank_ids is None else sum(1 for ch in channels
                                                         if ch.id in rank_ids),
        # How many of the ranking population have a measured format at all. The consequence
        # line needs it to tell "measures a different format, so it is skipped" apart from
        # "never tested, so it is still eligible" - the two behave differently and one
        # number covering both is wrong in the direction that matters. Counted here rather
        # than client-side because the page's own rows are scoped to one health check and
        # would answer a different question (dev/changelog/890).
        'rank_measured': sum(1 for ch in channels
                             if (rank_ids is None or ch.id in rank_ids)
                             and format_key(latest_by_channel.get(ch.id)) is not None),
        'strategies': {s: _format_strategy_entry(s, buckets) for s in FORMAT_STRATEGIES},
    }


_UNSET = object()


def group_name_conflict(name, exclude_group_id=None) -> bool:
    """Case-insensitive name collision check. The TV Guide's own health check keeps its name to
    itself, so no group is called what that check is. `exclude_group_id` lets a rename keep its own
    current name (any case)."""
    from . import db
    from .database import ChannelGroup
    if name.lower() == SYSTEM_CHECK_NAME.lower():
        return True
    q = ChannelGroup.query.filter(db.func.lower(ChannelGroup.name) == name.lower())
    if exclude_group_id is not None:
        q = q.filter(ChannelGroup.id != exclude_group_id)
    return q.first() is not None


def name_taken_text(name) -> str:
    """What every refusal over group_name_conflict() says. It names no group: the name may be the
    TV Guide's own check's, and no group is called that."""
    return f'The name "{name}" is already taken. Pick another'


def taken_group_names() -> list:
    """Every name group_name_conflict() refuses, for a dialog that says so before it asks. One
    query, names only."""
    from . import db
    from .database import ChannelGroup
    return [n for (n,) in db.session.query(ChannelGroup.name)] + [SYSTEM_CHECK_NAME]


def build_group_with_members(name, channel_ids, strategy=None, profile_id=None, **group_kw):
    """Create a ChannelGroup holding `channel_ids`, WITHOUT committing. Returns the
    flushed group, with its one health check reachable as `group.check`.

    The one way a group is brought into existence with members, so every path that makes
    one produces the same thing. The health-check create route used to assemble its own
    group out of bare ChannelGroup/ChannelGroupMember rows and got a second-class one -
    no CHANNEL_GROUPED events, so the members' own timelines never recorded that they had
    been grouped, and no hiding recompute either (dev/changelog/831).

    **The check is minted here and nowhere else.** A group carries exactly one
    OnDemandTestJob - QUEUED, named `<group> - health check`, no schedule until the user
    gives it one, `profile_id` if the caller has one - and it dies with the group. Nothing
    creates a second one (uq_on_demand_test_jobs_group refuses it) and nothing deletes it
    on its own (dev/changelog/1077, DESIGN-channel-groups-model.md 6).

    Mutates and adds without committing - the same convention as set_participation() and
    database.py::add_recording_event() - so the caller owns the commit and can keep the
    whole read-modify-write inside one retry_on_locked unit. Callers that also need a
    name-conflict check ask group_name_conflict() first; this does not, because it has no
    way to return an error the user can act on.

    `channel_ids` order becomes membership position order; two rows of one stream are one
    member (new_members()). The two participation columns
    take their model defaults - Recording off, Health check on - which is the whole of
    DESIGN-channel-groups-model.md 14's "created as a health check"; the group is never
    put in the guide, however many of its members already are (dev/changelog/751).
    `group_kw` is any other ChannelGroup column the caller sets at birth (a clone's
    provenance note, a pinned format)."""
    from . import channel_hiding, db
    from .database import (ChannelEvent, ChannelGroup, CHANNEL_GROUPED,
                           GROUP_FORMAT_HIGHEST_SCORE, OnDemandTestJob, OD_JOB_STATUS_QUEUED)
    group = ChannelGroup(name=name,
                         format_strategy=strategy or GROUP_FORMAT_HIGHEST_SCORE,
                         **group_kw)
    db.session.add(group)
    db.session.flush()  # need group.id/name for the member FKs and the events
    db.session.add(OnDemandTestJob(name=f'{group.name} - health check',
                                   status=OD_JOB_STATUS_QUEUED,
                                   group_id=group.id, profile_id=profile_id))
    added, _already = new_members(group, channel_ids)
    ids = [cid for cid, _member in added]
    if ids:
        for cid in ids:
            db.session.add(ChannelEvent(
                channel_id=cid, event_type=CHANNEL_GROUPED,
                detail=f'Added to merged channel "{group.name}"'))
        # A group membership keeps a channel visible even when a source says hide it, so
        # every membership gained rewrites the answer for the channels involved. After the
        # membership rows are in the session, never before: the recompute reads protection
        # in SQL, so it has to run once the rows it is judging are settled.
        channel_hiding.recompute(ids)
    return group


def member_channels(memberships):
    """The rows the group's members show as, in membership position order: each member's
    lead carrier. A member no account carries has no row and is left out
    (uncarried_members() names those)."""
    return [m.channel for m in memberships if m.channel is not None]


def uncarried_members(memberships) -> list:
    """The members no account carries right now: their provider channel has no row left.
    Kept, since the stream can come back; nothing opens one (DESIGN-provider-lineups.md
    4.2).

    A member showing no row is asked about again (select_carried()): the row it showed as
    may have been deleted a moment ago with another account's row still there, before the
    provider channel was given its next lead. No query while every member shows a row."""
    bare = [m for m in memberships if m.channel is None]
    if not bare:
        return []
    carried = select_carried({m.provider_channel_id for m in bare
                              if m.provider_channel_id is not None})
    return [m for m in bare if m.provider_channel_id not in carried]


def recording_rows(memberships) -> dict:
    """{membership: the row a recording of it starts from}, for the recording-enabled
    members, in membership order: the member's lead carrier, or, when the person turned
    that carrier's account off for this channel (set_account_off()), its best other
    carrier. A member with no usable carrier, or one none of the subscriptions lists right
    now, is left out. The other accounts' rows of each
    are brought where a member is CHOSEN (stream_candidates()).

    No query unless a member's lead carrier is on an account turned off for it."""
    from . import db
    from .database import Channel
    from .db_utils import chunked
    from .duplicate_streams import effective_health
    out, off_lead = {}, []
    for m in memberships:
        # Nothing opens a channel none of the subscriptions lists (Channel.stream_carried,
        # DESIGN-provider-lineups.md 4.2): the member is kept and is not a row to start on.
        if not m.recording_enabled or m.channel is None or m.channel.stream_carried is False:
            continue
        out[m] = m.channel
        offs = getattr(m, 'off_account_ids', None)
        if offs and m.channel.account_id in offs:
            off_lead.append(m)
    if off_lead:
        rows = {}
        for chunk in chunked(sorted({m.provider_channel_id for m in off_lead}), 500):
            for row in db.session.query(Channel).filter(
                    Channel.provider_channel_id.in_(chunk)).order_by(
                    effective_health().desc(), Channel.id.asc()):
                rows.setdefault(row.provider_channel_id, []).append(row)
        for m in off_lead:
            offs = m.off_account_ids
            best = next((row for row in rows.get(m.provider_channel_id, ())
                         if row.account_id not in offs), None)
            if best is None:
                del out[m]
            else:
                out[m] = best
    return out


def recording_members(memberships):
    """The rows of the recording-enabled memberships - the set record resolution and
    failover choose from, before the format lock filters it further: recording_rows()'
    values.

    Membership in this set is user intent and nothing else: a member whose format does
    not match the group's lock is filtered out where members are CHOSEN, not here, and
    is never unticked in the database (DESIGN-channel-groups-model.md 4.1)."""
    return list(recording_rows(memberships).values())


def shown_as(memberships):
    """A function from any account's row of a member's stream to the row that member shows
    as (its lead carrier), the row itself for one that is no member's: how a page that
    draws one row per member names the row a recording would start on when that is another
    account's (recording_rows())."""
    by_stream = {m.provider_channel_id: m.channel for m in memberships if m.channel is not None}

    def _shown(channel):
        if channel is None:
            return None
        return by_stream.get(getattr(channel, 'provider_channel_id', None), channel)
    return _shown


def member_of(group, channel):
    """The membership of `group` that `channel` is a row of, or None: a member is a
    provider channel, so every account's row of the stream answers with the same member.
    THE membership test; never compare a row's id with a member's `channel_id`, which
    names only the lead carrier."""
    if group is None or channel is None:
        return None
    stream = getattr(channel, 'provider_channel_id', None)
    if stream is None:
        return None
    return next((m for m in group.memberships if m.provider_channel_id == stream), None)


def memberships_of_channels_q(*columns):
    """A query of (Channel.id, *columns) over every membership of each channel row's
    provider channel: how "which groups is this row in" is asked, for any account's row of
    a member's stream. The caller filters on Channel.id and joins ChannelGroup as it
    needs."""
    from . import db
    from .database import Channel, ChannelGroupMember
    return (db.session.query(Channel.id, *columns).select_from(ChannelGroupMember)
            .join(Channel, Channel.provider_channel_id == ChannelGroupMember.provider_channel_id))


def is_member(group, channel) -> bool:
    """Whether `channel` is a row of one of `group`'s members (member_of())."""
    return member_of(group, channel) is not None


def members_by_channel_id(group, channel_ids) -> dict:
    """{channel id: membership} for the ids that are a row of one of `group`'s members:
    how a route turns the row ids a page sent into members. One query."""
    from . import db
    from .database import Channel
    from .db_utils import chunked
    by_stream = {m.provider_channel_id: m for m in group.memberships
                 if m.provider_channel_id is not None}
    out = {}
    ids = sorted({int(c) for c in channel_ids if c is not None})
    for chunk in chunked(ids, 900):
        for cid, stream in db.session.query(Channel.id, Channel.provider_channel_id).filter(
                Channel.id.in_(chunk)):
            if stream in by_stream:
                out[cid] = by_stream[stream]
    return out


def lock_ranking_ids(memberships, latest_by_channel):
    """The channel ids a format lock is DECIDED over: the recording-enabled members when
    the group has any, else every member.

    A lock's only job is to filter recording candidates (format_eligible_members), so a
    format holding none of them cannot be a correct answer to it - group 5 was locked to a
    720p30 bucket of 40 healthy channels holding zero recording-enabled ones, which
    filtered out all 29 members the group could record from and sent every recording
    through the zero-survivor override from the moment it was written (dev/changelog/890).

    The fallback is not a nicety: a clone's members are all Recording-off by model default
    (DESIGN-channel-groups-model.md 14), so a group with nothing enabled has no recording
    population to rank over yet and ranking over everyone is the only answer that
    describes it. Read-only - deciding a lock never writes a participation switch (4.1).

    Handed to format_buckets/plan_format_selection as `rank_ids`; the membership figures
    those return still cover every member, which is what the per-member previews
    read. A channel a person set to be tried last, or measured in another language than the wanted
    one, has no say while another is left, as in a game's format (game_quality.judge())."""
    from .audio_language import wanted
    carried = [m for m in memberships if m.channel is not None]
    pool = [m for m in carried if m.recording_enabled] or carried
    want = wanted()
    held = {m.channel_id: _held_back(m.channel, latest_by_channel, want) for m in pool}
    return {cid for cid, back in held.items() if back == min(held.values())}


def format_override_words(selection, latest_by_channel) -> str:
    """What follows "no channel matches the locked format" when one does and is held back, by its
    language or a person's try it last, else ''."""
    from .audio_language import wanted
    want = wanted()
    held = [_held_back(ch, latest_by_channel, want) for ch in selection.members
            if format_key(latest_by_channel.get(ch.id)) == selection.reference] if selection.override else []
    if not held:
        return ''
    return ' except one in another language' if min(held) == RANK_LANGUAGE else ' except one set to be tried last'


def test_member_ids(memberships):
    """Channel ids of the memberships included in this group's health check runs.

    Membership-scoped only. A run also honors Channel.test_enabled, the channel-wide off
    switch, which wins - see check_run_channels()."""
    return {m.channel_id for m in memberships if m.test_enabled and m.channel is not None}


def participation_is_recording(group, memberships=None) -> bool:
    """Which of the two participation switches answers "is this member taking part in
    what this group is FOR" - True for Recording, False for Testing.

    True exactly when at least one member has Recording on: that is the ONE definition
    of "this group is a recording source", and it is a fact about the members rather
    than a stored setting the members could contradict (DESIGN-channel-groups-model.md
    4.4, dev/changelog/1077). A group nobody has switched on for recording is a health
    check, and reading it through a Recording switch nobody has turned on would report
    every member of every new group as sitting out - so it reads through Testing until
    someone records from it.

    Every display surface that dims, counts or labels a member as "disabled" asks this
    - there is exactly one definition of it (dev/changelog/743).

    `memberships`: a list view passes its batched rows for this group, so the answer
    costs no query per row (CLAUDE.md no-hidden-I/O-in-per-row-loops); a single-group
    caller may leave it None and the relationship is read."""
    if group is None:
        return False
    rows = group.memberships if memberships is None else memberships
    return any(m.recording_enabled for m in rows)


def recording_group_ids() -> set:
    """The ids of the groups that are a recording source: those with a member set to
    Recording, participation_is_recording()'s answer asked of every group in one query."""
    from . import db
    from .database import ChannelGroupMember
    return {gid for (gid,) in db.session.query(ChannelGroupMember.group_id).filter(
        ChannelGroupMember.recording_enabled.is_(True)).distinct()}


def participating_member_ids(group, memberships):
    """Channel ids of the members currently taking part in what `group` is for, read
    through whichever switch participation_is_recording() names."""
    if participation_is_recording(group, memberships):
        return {m.channel_id for m in memberships
                if m.recording_enabled and m.channel is not None}
    return test_member_ids(memberships)


# ── A member is a provider channel (dev/changelog/2032) ───────────────────────

def _streams_of(channel_ids) -> dict:
    """{channel id: provider channel id} for the rows that exist. A row the fold's
    recompute has not reached yet names none, so the recompute is run first for it: the
    one writer of a provider channel (app/provider_channels.py)."""
    from . import db
    from .database import Channel
    from .db_utils import chunked
    ids = sorted({int(c) for c in channel_ids if c is not None})

    def _read():
        out = {}
        for chunk in chunked(ids, 900):
            out.update(db.session.query(Channel.id, Channel.provider_channel_id).filter(
                Channel.id.in_(chunk)).all())
        return out

    streams = _read()
    if any(stream is None for stream in streams.values()):
        from . import duplicate_streams
        from .config import load_config
        duplicate_streams.recompute(load_config())
        streams = _read()
    return {cid: stream for cid, stream in streams.items() if stream is not None}


def new_members(group, channel_ids, position=0) -> tuple:
    """Add the provider channels these rows carry to `group`, in order from `position`,
    WITHOUT committing: ([(channel id, membership)], [channel ids already covered]). A row
    whose stream is already a member, or was named earlier in the same call through another
    account's row, adds nothing and is reported back, so the caller can say so. THE one
    place a ChannelGroupMember is made. The switches take the model's defaults."""
    from . import db
    from .database import ChannelGroupMember
    ids = [int(c) for c in channel_ids]
    streams = _streams_of(ids)
    have = {m.provider_channel_id for m in group.memberships}
    added, already = [], []
    for cid in ids:
        stream = streams.get(cid)
        if stream is None:
            continue
        if stream in have:
            already.append(cid)
            continue
        have.add(stream)
        # provider-channel-write-ok: a group member's pointer, not a channel row's
        # hidden-recompute-ok: each caller recomputes the rows it added, in its own unit
        member = ChannelGroupMember(group_id=group.id, provider_channel_id=stream,
                                    position=position + len(added))
        db.session.add(member)
        added.append((cid, member))
    if added:
        db.session.flush()
        db.session.expire(group, ['memberships'])
    return added, already


def set_account_off(membership, account, off, surface='group_page') -> bool:
    """Turn one account off, or back on, for one channel of a group, and log it: off means
    this group never reaches the channel through that account, as a fallback included.

    THE only writer of ChannelGroupMemberAccountOff, reached only from the person's own
    action (the participation-switch rule). It never moves the member's switches. Mutates
    and adds the ChannelGroupEvent without committing; True when the answer moved."""
    from . import db
    from .database import (ChannelGroupEvent, ChannelGroupMemberAccountOff,
                           GROUP_MEMBER_ACCOUNT_SWITCH)
    off = bool(off)
    row = next((o for o in membership.account_offs if o.account_id == account.id), None)
    if off == (row is not None):
        return False
    if off:
        membership.account_offs.append(ChannelGroupMemberAccountOff(account_id=account.id))
    else:
        membership.account_offs.remove(row)
    touch_group(membership.group)
    where = PARTICIPATION_SURFACES[surface]
    name = membership.channel.name if membership.channel is not None else 'this channel'
    detail = (f'Account "{account.name}" turned {"off" if off else "back on"} for "{name}" '
              'by hand' + (f' {where}' if where else ''))
    db.session.add(ChannelGroupEvent(
        group_id=membership.group_id, channel_id=membership.channel_id,
        event_type=GROUP_MEMBER_ACCOUNT_SWITCH, detail=detail,
        extra_data=json.dumps({'account_id': account.id, 'off': off, 'source': 'user',
                               'surface': surface})))
    return True


def forget_account(account_id) -> int:
    """Delete every "not through this account" answer naming an account that is being
    deleted. No commit; the account delete's own unit calls it."""
    from .database import ChannelGroupMemberAccountOff
    # hidden-recompute-ok: an account answer on a member, which protects no channel
    return ChannelGroupMemberAccountOff.query.filter_by(account_id=account_id).delete(
        synchronize_session=False)


def merge_members(keep, others, detail, extra=None, off_account_ids=(), channel_id=None):
    """Fold `others` into `keep`, memberships of one group that are one provider channel,
    and say so on the group's timeline. Nothing a person set is lost in silence
    (DESIGN-provider-lineups.md 12): a switch that was on for any of them stays on,
    written through set_participation() so it is logged as carried; the earliest position
    and date are kept; every "not through this account" answer is kept, with
    `off_account_ids` added. Deletes `others`. `channel_id` is the row the event names
    when `keep` was loaded before it had a provider channel. No commit."""
    from . import db
    from .database import ChannelGroupEvent, GROUP_MEMBERS_MERGED
    for field in PARTICIPATION_FIELDS:
        if any(getattr(m, field) for m in others):
            set_participation(keep, field, True, surface='merged')
    keep.position = min([keep.position] + [m.position for m in others])
    dates = [m.created_at for m in [keep] + list(others) if m.created_at is not None]
    if dates:
        keep.created_at = min(dates)
    carry_account_offs(keep, others, off_account_ids)
    for m in others:
        db.session.delete(m)  # hidden-recompute-ok: `keep` still holds the same channel in the group
    db.session.add(ChannelGroupEvent(
        group_id=keep.group_id, channel_id=channel_id or keep.channel_id,
        event_type=GROUP_MEMBERS_MERGED, detail=detail,
        extra_data=json.dumps(extra or {})))


def carry_account_offs(keep, others, off_account_ids=()) -> None:
    """Give `keep` every "not through this account" answer `others` hold, with
    `off_account_ids` added: what a member about to be deleted in favor of `keep` leaves
    behind. A person's answers, carried and never invented; no event of its own, the
    caller's says what happened. No commit."""
    from .database import ChannelGroupMemberAccountOff
    offs = set(off_account_ids)
    for m in others:
        offs |= set(m.off_account_ids)
    for account_id in sorted(offs - set(keep.off_account_ids)):
        keep.account_offs.append(ChannelGroupMemberAccountOff(account_id=account_id))


def repoint_merged_members() -> int:
    """Move every member whose provider channel was merged into another onto the channel
    it became, folding it into the member its group already holds for that channel
    (merge_members()). Called by the fold's recompute when it merged channels, in the same
    transaction, so no reader meets a member naming a merged channel. A group's TV Guide
    listings pin on a merged channel moves with it. No commit; returns how many members
    moved."""
    from . import db, provider_channels
    from .database import ChannelGroupMember, ProviderChannel
    stale = (ChannelGroupMember.query
             .join(ProviderChannel, ProviderChannel.id == ChannelGroupMember.provider_channel_id)
             .filter(ProviderChannel.merged_into_id.isnot(None))
             .order_by(ChannelGroupMember.id).all())
    moved = 0
    targets = set()
    for member in stale:
        target = provider_channels.resolve(member.provider_channel_id)
        if target is None or target == member.provider_channel_id:
            continue
        targets.add(target)
        held = ChannelGroupMember.query.filter(
            ChannelGroupMember.group_id == member.group_id,
            ChannelGroupMember.provider_channel_id == target).first()
        if held is None:
            member.provider_channel_id = target  # provider-channel-write-ok: a group member's pointer, not a channel row's
        else:
            name = held.channel.name if held.channel is not None else 'a channel'
            merge_members(
                held, [member],
                f'Two channels of this merged channel turned out to be one stream ("{name}") and '
                'are one channel here now. A switch that was on for either is on. If one of '
                'them was a copy you kept Recording off for, turn its account off on the '
                'channel\'s row.',
                extra={'reason': 'provider_merge', 'provider_channel_id': target,
                       'merged_provider_channel_id': member.provider_channel_id})
        moved += 1
        db.session.flush()
    # A group's listings pin names a provider channel too, and follows it the same way:
    # left behind it would name a channel that is no member and read as a stale pin, and
    # the person's choice would be lost to a merge they never saw.
    from .database import ChannelGroup
    pinned = (ChannelGroup.query
              .join(ProviderChannel,
                    ProviderChannel.id == ChannelGroup.guide_listings_provider_channel_id)
              .filter(ProviderChannel.merged_into_id.isnot(None))
              .order_by(ChannelGroup.id).all())
    for group in pinned:
        was = group.guide_listings_provider_channel_id
        target = provider_channels.resolve(was)
        if target is None or target == was:
            continue
        # guide-listings-write-ok: the pinned channel under the id a merge gave it; the person's choice is unchanged
        group.guide_listings_provider_channel_id = target
        log.info('Merged channel #%d: its TV Guide listings pin followed provider channel '
                 '#%d into #%d, the channel it was merged into', group.id, was, target)
    if pinned:
        db.session.flush()
    if moved:
        log.info('Merged channels: %d member(s) followed a provider channel that was merged '
                 'into another', moved)
        # Every row of the channel a member moved onto is now protected from hiding.
        from . import channel_hiding
        from .database import Channel
        channel_hiding.recompute([cid for (cid,) in db.session.query(Channel.id).filter(
            Channel.provider_channel_id.in_(sorted(targets)))])
    return moved


def drop_members_without_carrier(provider_channel_ids, cause) -> dict:
    """Remove the members whose provider channel is one of `provider_channel_ids` and has
    no row left: what a delete a person asked for (missing channels, an account) does to
    the groups that held only the rows it deleted. A channel another account still carries
    keeps its member. Called AFTER the rows are deleted and flushed, inside the delete's own
    unit; no commit. Returns {group id: how many members went}, each logged with `cause`."""
    from . import db
    from .database import ChannelGroupMember
    from .db_utils import chunked
    gone = {}
    ids = sorted({int(p) for p in provider_channel_ids if p is not None})
    for chunk in chunked(ids, 900):
        carried = select_carried(chunk)
        for member in ChannelGroupMember.query.filter(
                ChannelGroupMember.provider_channel_id.in_(set(chunk) - carried)).all():
            gone[member.group_id] = gone.get(member.group_id, 0) + 1
            db.session.delete(member)  # hidden-recompute-ok: its channel has no row left to hide or show
    for gid, count in sorted(gone.items()):
        log.info('Merged channel #%d: %s left it (%s)', gid, counted(count, 'channel'), cause)
    return gone


def member_fate(going_streams, still_carried) -> tuple:
    """(gone, kept): how many group channels a delete would remove, and how many it would
    leave because another row still carries them. `going_streams` is the provider channel
    ids of the rows about to be deleted; `still_carried` a callable that says which of a
    chunk of them have a row that is NOT being deleted. What a delete's confirm counts,
    from the rule drop_members_without_carrier() applies. A fixed handful of queries."""
    from . import db
    from .database import ChannelGroupMember
    from .db_utils import chunked
    held = {}
    ids = sorted({int(p) for p in going_streams if p is not None})
    for chunk in chunked(ids, 900):
        for stream, n in db.session.query(
                ChannelGroupMember.provider_channel_id, db.func.count(ChannelGroupMember.id)
        ).filter(ChannelGroupMember.provider_channel_id.in_(chunk)).group_by(
                ChannelGroupMember.provider_channel_id):
            held[stream] = n
    stay = set()
    for chunk in chunked(sorted(held), 900):
        stay |= set(still_carried(chunk))
    gone = sum(n for stream, n in held.items() if stream not in stay)
    return gone, sum(held.values()) - gone


def select_carried(provider_channel_ids) -> set:
    """Which of these provider channels still have a row, as the session holds it."""
    from . import db
    from .database import Channel
    return {p for (p,) in db.session.query(Channel.provider_channel_id).filter(
        Channel.provider_channel_id.in_(list(provider_channel_ids))).distinct()}


def remove_uncarried_members(group) -> int:
    """Remove `group`'s members that no account carries, at the person's request. No
    commit; returns how many went."""
    from . import db
    gone = uncarried_members(group.memberships)
    for member in gone:
        db.session.delete(member)  # hidden-recompute-ok: its channel has no row left to hide or show
    if gone:
        touch_group(group)
    return len(gone)


def _pointed_provider_channels():
    from sqlalchemy import select
    from .database import ChannelGroupMember
    return select(ChannelGroupMember.provider_channel_id)


def backfill_member_channels() -> None:
    """Discharge migration 177's obligation: give every member its provider channel from
    the row it named before, and fold the members of one group that turn out to be one
    stream (merge_members()). Where a folded copy had Recording off while another had it
    on, its account is kept off for the channel (set_account_off()'s table), so the group
    goes on recording from exactly the accounts it did. A member whose row is gone names
    nothing and is removed. Run from create_app() after provider_channels.backfill().

    Reads the table migration 177 kept aside and drops it in the commit that holds the
    work and the ledger's stamp, so a retry starts from the same rows."""
    from sqlalchemy import text
    from . import channel_hiding, db
    from .database import Channel, ChannelGroupMember
    from .db_utils import retry_on_locked
    from .migrations import (GROUP_MEMBERS_BEFORE_177, _BF_GROUP_MEMBER_CHANNELS,
                             finish_obligation, obligation_pending)
    if not obligation_pending(_BF_GROUP_MEMBER_CHANNELS):
        return

    @retry_on_locked()
    def _move_and_commit():
        kept = db.session.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"),
            {'n': GROUP_MEMBERS_BEFORE_177}).fetchone()
        before = db.session.execute(text(
            'SELECT o.id, o.group_id, o.channel_id, o.recording_enabled, o.test_enabled, '
            'c.provider_channel_id, c.account_id, c.name, a.name '
            f'FROM {GROUP_MEMBERS_BEFORE_177} o '
            'LEFT JOIN channels c ON c.id = o.channel_id '
            'LEFT JOIN accounts a ON a.id = c.account_id ORDER BY o.id')).all() if kept else []
        members = {m.id: m for m in ChannelGroupMember.query.all()}
        streams, lost = {}, 0
        for row in before:
            member = members.get(row[0])
            if member is None:
                continue
            if row[5] is None:
                db.session.delete(member)  # hidden-recompute-ok: its row is gone
                lost += 1
                continue
            streams.setdefault((row[1], row[5]), []).append((member, row))
        folded = offs = 0
        for (_gid, stream), parts in streams.items():
            keep = parts[0][0]
            keep.provider_channel_id = stream  # provider-channel-write-ok: a group member's pointer, not a channel row's
            if len(parts) == 1:
                continue
            recorded = any(row[3] for _m, row in parts)
            on_accounts = {row[6] for _m, row in parts if row[3]}
            off_accounts = ({row[6] for _m, row in parts if not row[3]} - on_accounts
                            if recorded else set())
            said = ', '.join(
                f'"{row[7]}" on {row[8] or "an account"} '
                f'(Recording {"on" if row[3] else "off"}, Health check {"on" if row[4] else "off"})'
                for _m, row in parts)
            if not off_accounts and len({(row[3], row[4]) for _m, row in parts}) == 1:
                outcome = 'Their switches agreed, so nothing else changed.'
            else:
                outcome = 'A switch that was on for any of them is on.'
                if off_accounts:
                    names = join_labels(sorted(
                        {row[8] or 'an account' for _m, row in parts if row[6] in off_accounts}))
                    outcome += (f' {names} had Recording off, so this merged channel still does not '
                                'record this channel through it.')
            merge_members(
                keep, [m for m, _row in parts[1:]],
                f'{len(parts)} copies of one channel are one channel here now: {said}. '
                + outcome,
                extra={'reason': 'upgrade', 'provider_channel_id': stream,
                       'channel_ids': [row[2] for _m, row in parts]},
                off_account_ids=off_accounts, channel_id=parts[0][1][2])
            folded += len(parts) - 1
            offs += len(off_accounts)
        db.session.flush()
        if kept:
            db.session.execute(text(f'DROP TABLE {GROUP_MEMBERS_BEFORE_177}'))
        finish_obligation(_BF_GROUP_MEMBER_CHANNELS)
        db.session.commit()
        return len(before), folded, offs, lost

    total, folded, offs, lost = _move_and_commit()
    log.info('Backfill: %d merged channel member(s) now name a provider channel; %d were a '
             'second copy of a channel their merged channel already held and were folded into it '
             '(each is on its merged channel\'s Activity), %d account(s) kept off for a channel, %d '
             'removed because their channel row no longer exists', total, folded, offs, lost)

    # Membership now protects every account's row of a member's stream from hiding.
    @retry_on_locked()
    def _rehide_and_commit():
        ids = [cid for (cid,) in db.session.query(Channel.id).filter(
            Channel.provider_channel_id.in_(_pointed_provider_channels()))]
        if ids:
            channel_hiding.recompute(ids)
        db.session.commit()

    _rehide_and_commit()


def touch_group(group):
    """Move a group's `updated_at` to now, without committing.

    ChannelGroup.updated_at carries SQLAlchemy's `onupdate`, which fires only when a
    column on the group row itself is written. That covers the settings stored there -
    the name, the guide flag, the format lock and strategy, the muted warnings - and
    nothing else, so a change that lives on a *different* row left the group detail
    page's "Updated" date sitting in the past while the page around it showed the new
    state. Three kinds of change are in that gap and all three call this: membership
    added or removed (channel_group_members), a member's participation switch moved
    (set_participation, below), and the attached health check's own settings - its
    profile and its schedule - which live on the OnDemandTestJob row
    (dev/changelog/1047).

    What is deliberately NOT here is the check running: a run writes the job's status
    and completion time, which is activity rather than an edit, and it already has its
    own "Last run" line on the page. Moving "Updated" for it would make the date mean
    two things and leave the user unable to tell "I changed this" from "this ran".

    Mutates without committing - the same convention as set_participation() and
    database.py::add_recording_event() - so the call folds into whichever
    retry_on_locked unit is already writing the change it describes, rather than
    adding a second commit. Accepts None so a caller holding a job with no group need
    not guard.

    Forward only, per CLAUDE.md's timestamp-anchor rule: observations can arrive out of
    order, and a date that can go backwards is worse than one that is merely coarse.
    """
    from datetime import datetime
    if group is None:
        return
    now = datetime.utcnow()
    if group.updated_at is None or group.updated_at < now:
        group.updated_at = now


# The two participation switches, by column name, with the label their event log entry
# uses. A field outside this map is refused server-side - enforcement never lives in
# whichever control happened to post it (DESIGN-channel-groups-model.md 4.2).
PARTICIPATION_FIELDS = {
    'recording_enabled': 'Recording',
    'test_enabled': 'Health check',
}

# Where the human was standing when they moved the switch. Recorded because two
# different pages write these columns and "who or what changed it, and why" is half of
# what 4.5 asks the event to carry.
PARTICIPATION_SURFACES = {
    'group_page': None,
    'check_channel_list': "from the health check's channel list",
    'recording_page': "from a running recording's Switch channel dialog",
    # Carried from the member a replacement merged away (app/channel_successors.py): the
    # person accepting the replacement asked for it, and the switch only ever turns on.
    'replace': 'carried over from the channel it replaced',
    # Carried from a member that turned out to be the same provider channel
    # (merge_members()): a switch that was on for any copy stays on, and only ever turns on.
    'merged': 'carried over from another copy of the same channel',
}


def set_participation(membership, field, enabled, surface='group_page') -> bool:
    """Move one membership's Recording or Health check switch and log the move.

    THE only writer of either column, and reached only from a human action: no engine
    may set them (DESIGN-channel-groups-model.md 4.1). A member whose format does not
    match the group lock is filtered where members are chosen, not unticked here, which
    is what lets it become eligible again on its own.

    Mutates and adds the ChannelGroupEvent without committing - same convention as
    database.py::add_recording_event() - so the caller owns the commit and can keep the
    whole read-modify-write inside one retry_on_locked unit. Returns True when the
    switch moved, False for a no-op: a switch that did not move is not something that
    happened, and logging it would fill the Activity Timeline with lines saying nothing
    changed.

    A second writer that skipped this path let a member's health-check participation
    flip with no trace anywhere (dev/changelog/748); tests/test_static_invariants.py
    ::ParticipationWriteBypassTests is what keeps there being one."""
    from . import db
    from .database import ChannelGroupEvent, GROUP_MEMBER_PARTICIPATION
    if field not in PARTICIPATION_FIELDS:
        raise ValueError(f'Unknown participation field "{field}"')
    enabled = bool(enabled)
    if getattr(membership, field) == enabled:
        return False
    setattr(membership, field, enabled)  # participation-write-ok: the canonical writer
    # After the no-op return above, so the group's date moves only for a switch that
    # actually moved - the same reason this function logs nothing for a no-op.
    touch_group(membership.group)
    where = PARTICIPATION_SURFACES[surface]
    detail = (f"{PARTICIPATION_FIELDS[field]} turned {'on' if enabled else 'off'} by hand"
              + (f' {where}' if where else ''))
    db.session.add(ChannelGroupEvent(
        group_id=membership.group_id, channel_id=membership.channel_id,
        event_type=GROUP_MEMBER_PARTICIPATION, detail=detail,
        extra_data=json.dumps({'field': field, 'enabled': enabled,
                               'source': 'user', 'surface': surface})))
    return True


# ── A group's delete date (dev/changelog/1839) ─────────────────────────────────

#: What stands between a group whose delete date has come and its delete (delete_hold()). Every
#: branch over these names each one.
DELETE_CLEAR = 'clear'              # nothing: it goes now
DELETE_WAIT_CHECK = 'check'         # its health check is running: wait for it to finish
DELETE_WAIT_RECORDING = 'recording'  # a capture from it is under way: wait for that to end
DELETE_HELD = 'scheduled'           # a recording from it is scheduled: kept for the person to decide


def delete_alert_source(group_id: int) -> str:
    return f'group:{group_id}'


def parse_delete_at(raw, now):
    """(naive UTC datetime or None, error or '') for a delete date a person sent: an ISO instant
    (the browser's toISOString()), or nothing to clear it. A time already past is refused, since
    a date that is due the moment it is set is a delete with no chance to look at it."""
    if raw is None or raw == '':
        return None, ''
    if not isinstance(raw, str):
        return None, 'delete_at must be a date and time.'
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return None, 'delete_at must be a date and time.'
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    if when <= now:
        return None, 'That time has already passed. Pick a later one.'
    return when.replace(microsecond=0), ''


def set_delete_at(group, when) -> bool:
    """Set, move or clear `group`'s delete date and log it. THE only writer of
    ChannelGroup.delete_at, reached only from a person's action: a delete date is a person's
    answer, and nothing moves it after. Mutates and adds without committing, like set_participation(), so
    the caller keeps the read-modify-write in one retry_on_locked unit; False for a no-op."""
    from . import db
    from .database import ChannelGroupEvent, GROUP_DELETE_AT_SET
    from .tz_utils import format_local
    before = group.delete_at
    if before == when:
        return False
    group.delete_at = when
    touch_group(group)
    if when is None:
        detail = f'Delete date cleared (it was {format_local(before)}): the merged channel stays until you delete it'
    else:
        detail = (f'Set to be deleted {format_local(when)}, with its health check'
                  + (f' (it was {format_local(before)})' if before else ''))
    db.session.add(ChannelGroupEvent(
        group_id=group.id, event_type=GROUP_DELETE_AT_SET,
        detail=f'{detail} on its page',
        extra_data=json.dumps({'delete_at': iso_or_none(when), 'before': iso_or_none(before)})))
    return True


def kept_event(group):
    """The GROUP_DELETE_KEPT event for the group's current delete date, or None. Once the sweep
    keeps a group for a scheduled recording, it stays kept until a person deletes it or moves or
    clears the date: what the recording does after is not an answer from that person."""
    from .database import ChannelGroupEvent, GROUP_DELETE_KEPT
    if group.delete_at is None:
        return None
    return (ChannelGroupEvent.query
            .filter(ChannelGroupEvent.group_id == group.id, ChannelGroupEvent.event_type == GROUP_DELETE_KEPT,
                    ChannelGroupEvent.timestamp >= group.delete_at)
            .order_by(ChannelGroupEvent.id.desc()).first())


def delete_hold(group) -> tuple:
    """(DELETE_* state, what holds it) for a group whose delete date has come: the kept event or
    the scheduled recordings that keep it, the running check, or the captures under way. A path
    with nobody present must not do what a person would be asked first
    (DESIGN-channel-groups-model.md 15.3), so it waits for what is running and keeps a group a
    scheduled recording needs, until a person decides."""
    from .database import OD_JOB_STATUS_RUNNING
    kept = kept_event(group)
    if kept is not None:
        return DELETE_HELD, [kept]
    job = group.check
    if job is not None and job.status == OD_JOB_STATUS_RUNNING:
        return DELETE_WAIT_CHECK, [job]
    live = group_live_recordings(group)
    if live:
        return DELETE_WAIT_RECORDING, live
    scheduled = group_scheduled_recordings(group)
    if scheduled:
        return DELETE_HELD, scheduled
    return DELETE_CLEAR, []


def _kept_recording(holds, tz=None, h24=None) -> dict:
    """{name, start, more} for what keeps a held group: the recordings scheduled now, or, once
    the group is kept, the one its GROUP_DELETE_KEPT event names."""
    from .database import ChannelGroupEvent
    from .tz_utils import format_local
    first = holds[0]
    if isinstance(first, ChannelGroupEvent):
        extra = json.loads(first.extra_data or '{}')
        return {'name': extra.get('name') or 'a recording', 'start': extra.get('start') or '', 'more': extra.get('more', 0)}
    return {'name': first.name, 'start': format_local(first.start_time, 'day_datetime', tz=tz, h24=h24),
            'more': len(holds) - 1}


def delete_status(group, now, tz=None, h24=None):
    """What the group page and the Groups list say about a delete date: None with none set,
    else {state, at, due} and, held or waiting on a capture, the recording. `state` is 'set'
    while the date is ahead, else the DELETE_* that holds it (DELETE_CLEAR once due: the next
    sweep takes it)."""
    from .tz_utils import format_local
    if group.delete_at is None:
        return None
    at = format_local(group.delete_at, 'day_datetime', tz=tz, h24=h24)
    if group.delete_at > now:
        return {'state': 'set', 'at': at, 'due': False}
    state, holds = delete_hold(group)
    out = {'state': state, 'at': at, 'due': True}
    if state == DELETE_HELD:
        out['recording'] = _kept_recording(holds, tz, h24)
    elif state == DELETE_WAIT_RECORDING:
        out['recording'] = {'id': holds[0].id, 'name': holds[0].name}
    return out


def _held_alert_words(group, rec) -> tuple:
    from .tz_utils import format_local
    title = f'Merged channel "{group.name}" was kept: a recording from it is scheduled'
    body = (f'Its delete date, {format_local(group.delete_at)}, has passed. Deleting it would cancel '
            f'"{rec["name"]}" ({rec["start"]})'
            + (f' and {counted(rec["more"], "other scheduled recording")}' if rec['more'] else '')
            + ', so ChannelBin kept the merged channel, and keeps it until you decide. Delete it yourself, which '
              "cancels the recording, or clear its delete date on the merged channel's page.")
    return title, body


def _keep(group, holds) -> None:
    """Keep a due group for a scheduled recording: its GROUP_DELETE_KEPT event, written once per
    delete date, and the one GROUP_DELETE_HELD alert. The event is what marks the group kept, so
    a person dismissing the alert is never answered with another, and an alert routed to push
    alone does not push again on every pass."""
    from . import db
    from .alerts import GROUP_DELETE_HELD, create_alert
    from .database import ChannelGroupEvent, GROUP_DELETE_KEPT
    from .db_utils import retry_on_locked
    rec = _kept_recording(holds)
    title, body = _held_alert_words(group, rec)
    group_id = group.id

    @retry_on_locked()
    def _note():
        db.session.add(ChannelGroupEvent(
            group_id=group_id, event_type=GROUP_DELETE_KEPT,
            detail=f'Kept past its delete date: "{rec["name"]}" is scheduled from it, and deleting the merged channel '
                   'would cancel it. It stays until you delete it or change the date',
            extra_data=json.dumps(rec)))
        db.session.commit()
    _note()
    create_alert(GROUP_DELETE_HELD, title, body, source=delete_alert_source(group_id))
    log.warning('%s - %s', title, body)


def _delete_failed(group, exc) -> None:
    """A due group the sweep could not delete: one GROUP_DELETE_FAILED alert per delete date, so a
    group that fails on every pass says so once, and the groups after it are still taken."""
    from .alerts import GROUP_DELETE_FAILED, create_alert
    from .database import Alert
    source = delete_alert_source(group.id)
    log.exception('Merged channel "%s" (id %s) could not be deleted on its delete date', group.name, group.id)
    said = (Alert.query.filter(Alert.alert_type == GROUP_DELETE_FAILED, Alert.source == source,
                               Alert.created_at >= group.delete_at).first() is not None)
    if not said:
        create_alert(GROUP_DELETE_FAILED, f'Merged channel "{group.name}" could not be deleted on its delete date',
                     f'Its delete date came, and deleting it failed: {type(exc).__name__}: {exc}. ChannelBin tries '
                     "again every few minutes. Delete it from its page, or clear its delete date there.",
                     source=source)


def delete_due_groups(now) -> dict:
    """The delete sweep (scheduler.schedule_group_deletes()): every group whose delete date has
    come is deleted through the one delete path, unless delete_hold() says to wait or keep it. A
    group kept for a scheduled recording gets its event and one alert, and stays kept until a
    person acts. A delete that fails is said in an alert and does not stop the groups after it.
    Returns {DELETE_* state: [group ids]}, with 'failed' for those. A delete here asks the same
    two questions delete_group asks first, and cancels nothing, since a group with a scheduled
    recording is kept."""
    from .database import ChannelGroup
    from .routes.channel_groups import dissolve_group
    out = {DELETE_CLEAR: [], DELETE_WAIT_CHECK: [], DELETE_WAIT_RECORDING: [], DELETE_HELD: [], 'failed': []}
    due = (ChannelGroup.query.filter(ChannelGroup.delete_at.isnot(None), ChannelGroup.delete_at <= now)
           .order_by(ChannelGroup.delete_at, ChannelGroup.id).all())
    for group in due:
        state, holds = delete_hold(group)
        out[state].append(group.id)
        if state == DELETE_HELD:
            if kept_event(group) is None:
                _keep(group, holds)
            continue
        if state in (DELETE_WAIT_CHECK, DELETE_WAIT_RECORDING):
            log.debug('Merged channel %s is due to be deleted and waits on its %s', group.id, state)
            continue
        if state == DELETE_CLEAR:
            name, gid, at = group.name, group.id, group.delete_at
            try:
                dissolve_group(gid, ungrouped='Merged channel "{group_name}" deleted on its delete date')
            except Exception as exc:  # one group's failure must not stop the rest; it is alerted
                from . import db
                db.session.rollback()
                out[DELETE_CLEAR].remove(gid)
                out['failed'].append(gid)
                _delete_failed(db.session.get(ChannelGroup, gid), exc)
                continue
            log.info('Merged channel "%s" (id %s) and its health check were deleted: its delete date, %s UTC, '
                     'had come', name, gid, at)
            continue
        raise ValueError(f'unknown delete state {state!r}')
    return out


def group_live_recordings(group):
    """Recordings capturing, concatenating or converting on this group right now.

    RESTART_BLOCKING_STATUSES is reused rather than re-typed: it is already this app's
    answer to "is a capture under way", it is what ./restart.sh refuses on, and a second
    hand-written tuple would drift the first time a status is added."""
    from .database import Recording, RESTART_BLOCKING_STATUSES
    return (Recording.query
            .filter(Recording.group_id == group.id,
                    Recording.status.in_(RESTART_BLOCKING_STATUSES))
            .order_by(Recording.stop_time.asc()).all())


def group_scheduled_recordings(group):
    """Recordings scheduled on this group that have not started yet.

    Separate from group_live_recordings() on purpose - the two are not the same thing
    (DESIGN-channel-groups-model.md 15.1). Nothing has been captured for these, so
    cancelling one costs the user nothing but a future file; a live one is a capture in
    progress and aborting it is its own deliberate verb."""
    from .database import Recording, REC_STATUS_SCHEDULED
    return (Recording.query
            .filter(Recording.group_id == group.id,
                    Recording.status == REC_STATUS_SCHEDULED)
            .order_by(Recording.start_time.asc()).all())


def guide_invariant_check(group, losing_channel_ids=frozenset()):
    """Would this action leave `group` with nothing switched on for recording, and what
    does the user need to be told before it goes ahead?

    THE one answer to DESIGN-channel-groups-model.md 15's question, asked by every path
    that can breach the invariant: the single participation switch, the bulk switch, the
    member removal and the guide button. A guard a bulk action can walk around is not a
    guard, so all four ask this rather than each counting members its own way.

    `losing_channel_ids` is what the action is about to take away - a row of each
    membership whose Recording switch is going off, or of each one being removed. Pass an
    empty set to ask about the group as it stands, which is what the guide button does.

    Returns a dict, never a bool: the caller needs the reason AND the facts to name in
    its confirm, and re-deriving them at each call site is how two surfaces end up
    describing the same action differently. Keys:

      breaches      - True when the action empties the recording-enabled set
      losing        - the member Channels actually being taken away (already-off members
                      the caller included are not something that happens)
      remaining     - how many recording-enabled members would survive
      in_guide      - whether the group currently holds a guide row
      live          - Recordings under way right now; non-empty means 15.1 REFUSES the
                      action outright rather than confirming it
      scheduled     - Recordings that would be cancelled if this goes ahead
    """
    going = {m.id for m in members_by_channel_id(group, losing_channel_ids or ()).values()}
    # The members a recording can start from: a switch that is on for a channel whose
    # every carrier's account was turned off for it records nothing (recording_rows()).
    enabled = list(recording_rows(group.memberships))
    losing = [m for m in enabled if m.id in going]
    remaining = len(enabled) - len(losing)
    breaches = bool(enabled) and remaining <= 0
    live = group_live_recordings(group) if breaches else []
    return {
        'breaches': breaches,
        'losing': [m.channel for m in losing if m.channel is not None],
        'remaining': remaining,
        'in_guide': bool(group.in_guide),
        'live': live,
        'scheduled': group_scheduled_recordings(group) if breaches and group.in_guide else [],
    }


def cancel_scheduled_recordings(scheduled, detail):
    """Abort `scheduled` recordings, naming `detail` as the reason on each one.

    Mutates and writes one RECORDING_ABORTED event per recording WITHOUT committing and
    WITHOUT touching the scheduler - same convention as set_participation() above.
    Returns the recording ids the caller must deregister after its commit lands.

    `detail` names the specific group change in prose for the activity log; CANCEL_GROUP_CHANGE
    is the enumerated half the CANCELLED strip branches on, and is what stops these rows
    reading as "cancelled manually" on a page nobody cancelled anything from
    (dev/changelog/1054).

    Two paths cancel a group's schedule and they must say it the same way: the guide
    demotion below, and dissolving the group outright (dev/changelog/763). A second
    hand-written copy of this loop is how one of them ends up leaving a SCHEDULED row
    that fires against a group that no longer exists."""
    from datetime import datetime
    from .database import (REC_STATUS_ABORTED, RECORDING_ABORTED, CANCEL_GROUP_CHANGE,
                           add_recording_event)
    ids = []
    for rec in scheduled:
        add_recording_event(rec.id, RECORDING_ABORTED, detail=detail)
        rec.status = REC_STATUS_ABORTED
        rec.cancel_reason = CANCEL_GROUP_CHANGE
        rec.completed_at = datetime.utcnow()
        ids.append(rec.id)
    return ids


def deregister_cancelled_recordings(recording_ids):
    """Drop the APScheduler jobs for recordings cancel_scheduled_recordings() just aborted.

    The pair of that function, and deliberately a separate call: unscheduling is a
    non-idempotent side effect and must run AFTER the caller's commit, never inside the
    retried closure (CLAUDE.md Agent Behavior). The surviving race is the harmless
    direction - a job that fires before this runs finds an ABORTED row and does nothing,
    where deregistering first and then failing to commit would leave a live SCHEDULED
    recording whose job no longer exists: a recording that silently never runs.

    One home rather than one per blueprint. Every path that cancels a group's schedule
    owes this call, and the ordering above is the whole content of it - a second copy is
    a second chance to put the two in the wrong order (dev/changelog/869)."""
    if not recording_ids:
        return
    from .recorder import end_capture_wait
    from .scheduler import unschedule_recording
    for rid in recording_ids:
        unschedule_recording(rid)
        # A cancelled recording is not waiting for anything any more. One of these may
        # have been queued behind a connection slot, and its standing slot-wait alert
        # would otherwise sit under "Active alerts" describing a recording that was
        # aborted (dev/changelog/933). Clearing it here rather than at each caller for
        # the same reason the unschedule lives here: every path that cancels a group's
        # schedule owes both, and a second copy is a second chance to forget one.
        end_capture_wait(rid)


def log_guide_change(group, in_guide, detail, extra=None):
    """Record that the group's TV Guide row appeared or vanished, and why.

    The one writer of GROUP_GUIDE_ADDED / GROUP_GUIDE_REMOVED, for the same reason
    set_participation() is the one writer of a participation switch: a guide row is the
    group's most visible state, and every path that moves it - the hand toggle, the
    promotion walkthrough's last step, the invariant's confirmed demotion - has to leave
    the same trace on the Activity Timeline (DESIGN-channel-groups-model.md 4.5,
    dev/changelog/764). `detail` names the cause; the type names the direction.

    Adds the event WITHOUT committing and WITHOUT writing `in_guide` itself - the caller
    owns both, so the flag and its event land in one retry_on_locked unit and a row cannot
    move with nothing said about it."""
    from . import db
    from .database import ChannelGroupEvent, GROUP_GUIDE_ADDED, GROUP_GUIDE_REMOVED
    db.session.add(ChannelGroupEvent(
        group_id=group.id,
        event_type=GROUP_GUIDE_ADDED if in_guide else GROUP_GUIDE_REMOVED,
        detail=detail,
        extra_data=json.dumps(extra) if extra else None))


def demote_group_from_guide(group, scheduled, detail):
    """Take `group` out of the TV Guide and cancel the scheduled recordings that were
    counting on it, because its last recording-enabled member is going away.

    Mutates and adds events WITHOUT committing, and WITHOUT touching the scheduler -
    same convention as set_participation() above, and for the same reason: the caller
    owns the commit, so the participation write and this demotion stay inside one
    retry_on_locked unit and cannot half-happen. Deregistering the APScheduler jobs is a
    non-idempotent side effect and is the caller's job AFTER that commit has durably
    succeeded (CLAUDE.md Agent Behavior); until then the job firing on an ABORTED row is
    the harmless half of the race, where a deregistered job with a live SCHEDULED row
    would be a recording that silently never runs.

    Returns the recording ids the caller must now deregister."""
    # hidden-recompute-ok: ChannelGroup.in_guide, not a channel's. A group's own guide row
    # is not what protects its members from being hidden - the membership rows are, and
    # those are untouched here.
    group.in_guide = False
    ids = cancel_scheduled_recordings(scheduled, detail)
    log_guide_change(group, False, detail, extra={'cancelled_recording_ids': ids})
    return ids


def guide_row_alert_source(group_id):
    """The `source` key GROUP_GUIDE_NO_RECORDING_MEMBER is raised and cleared under.

    Written once because the raise and the clear have to agree exactly: dismiss_open_alerts
    matches on the (type, source) pair, so a source built separately at either end would
    leave rows standing that the app believes it took down. Carries the group id for two
    reasons - one group's broken row must not clear another's, and `group:<id>:...` is the
    shape routes/alerts.py::_resolve_alert_link turns into a deep link to the group, which
    this alert had none of while its source was a bare module name (dev/changelog/933).
    """
    return f'group:{group_id}:guide-no-recording-member'


def report_broken_guide_row(group, detail):
    """The no-human-present half of DESIGN-channel-groups-model.md 15's breach path 3.

    The group STAYS in the guide - quietly pulling a row out overnight is exactly the
    silent behavior 15 refuses, and the user may well want to fix it by re-enabling a
    member rather than by losing the row. What happens instead is that the state gets
    said out loud, three ways: this event on the group's Activity Timeline, an ERROR
    alert, and the non-mutable banner the group page renders while the state is true.

    Adds the event without committing, like every other writer in this module. The alert
    is raised here rather than by the caller because create_alert() opens its own app
    context and commits on its own - it is not part of the caller's unit and must not be
    retried with it."""
    from . import db
    from .alerts import create_alert
    from .database import ChannelGroupEvent, GROUP_GUIDE_BROKEN
    db.session.add(ChannelGroupEvent(
        group_id=group.id, event_type=GROUP_GUIDE_BROKEN, detail=detail))
    create_alert(
        'GROUP_GUIDE_NO_RECORDING_MEMBER',
        f'"{group.name}" is in the TV Guide with nothing to record from',
        body=(f'{detail} The merged channel is still in the TV Guide, so its row and its listings '
              'are unchanged - but a recording started from it now has no channel to use. '
              'Turn Recording on for at least one channel, or take the merged channel out of the '
              'guide.'),
        source=guide_row_alert_source(group.id))


def resolve_broken_guide_row(group_id):
    """Take down the broken-guide-row alert once that state is over. Returns whether it
    cleared.

    The clearing half of report_broken_guide_row() above, and the reason that alert may
    sit under "Active alerts", where the page deliberately offers no Dismiss: a row there
    promises the problem is still happening, so something has to notice when it stops
    (dev/changelog/933).

    Re-asks the invariant rather than trusting the caller to know which way it moved. The
    state ends three different ways - a member gets Recording back, the group leaves the
    guide, the group is deleted outright - and a caller that inferred "I turned a switch
    on, so it must be fixed" would be wrong whenever a second path had already changed
    something. A missing group is the delete case and clears: the alert names a row that
    no longer exists.

    Commits through dismiss_open_alerts(), so it belongs outside the caller's
    retry_on_locked closure, after that commit has landed - the same placement rule
    deregister_cancelled_recordings() follows.
    """
    from . import db
    from .alerts import dismiss_open_alerts
    from .database import ChannelGroup
    group = db.session.get(ChannelGroup, group_id)
    if (group is not None and group.in_guide
            and not any(m.recording_enabled for m in group.memberships)):
        return False
    dismiss_open_alerts('GROUP_GUIDE_NO_RECORDING_MEMBER',
                        guide_row_alert_source(group_id))
    return True


def guide_groups_missing_recording_member():
    """The guide groups that currently have nobody switched on for recording.

    The read-only spelling of the invariant the alert half above enforces, for surfaces
    that only want to say so - the Readiness check is the first (dev/changelog/950). Kept
    here rather than re-derived at the call site because two answers to "which guide rows
    cannot produce a file" is a disagreement the user sees, which is the same reason
    guide_scope_channel_ids() is not inlined anywhere.

    One query with the memberships batched in: the caller is a page, and walking
    `group.memberships` per row is the N+1 CLAUDE.md's no-hidden-I/O rule names.

    Returns (broken, total) - the ChannelGroup rows with nothing enabled, and how many
    guide groups were examined, since "0 of 6" and "0 of 0" are different answers.
    """
    from sqlalchemy.orm import selectinload
    from .database import ChannelGroup, ChannelGroupMember
    groups = (ChannelGroup.query
              .options(selectinload(ChannelGroup.memberships)
                       .selectinload(ChannelGroupMember.account_offs))
              .filter(ChannelGroup.in_guide.is_(True))
              .order_by(ChannelGroup.name).all())
    # One recording_rows() over every group's members: it reads other carriers only for
    # the members whose shown row is on an account turned off for them.
    usable = {m.group_id for m in recording_rows(
        [m for g in groups for m in g.memberships])}
    broken = [g for g in groups if g.id not in usable]
    return broken, len(groups)


def report_orphaned_guide_groups(group_ids, cause='A channel it could record from was removed.'):
    """Say so about any of `group_ids` now sitting in the TV Guide with nothing switched
    on for recording, and commit those reports.

    The sweep half of 15's breach path 3, for the paths that destroy memberships in bulk
    across groups the user is not looking at: the dedup transfer, and the delete of
    channels the provider dropped. Neither can prompt about a group that is not on the
    screen, so neither is allowed to act on one - it reports and leaves the row alone.

    Deliberately silent about a group that is already broken and already said so: the
    check is for a GROUP_GUIDE_BROKEN newer than the group's last event of its own, so a
    repeated bulk delete does not re-alert for a state nobody has fixed yet. Commits its
    own writes, because its callers have already committed theirs and this is a report
    about what happened rather than part of it."""
    from . import db
    from .database import ChannelGroup, ChannelGroupEvent, GROUP_GUIDE_BROKEN
    from .db_utils import retry_on_locked
    ids = [gid for gid in set(group_ids or ()) if gid]
    if not ids:
        return []
    reported = []
    for gid in ids:
        group = db.session.get(ChannelGroup, gid)
        if group is None or not group.in_guide:
            continue
        if recording_rows(group.memberships):
            continue
        already = (ChannelGroupEvent.query
                   .filter_by(group_id=gid, event_type=GROUP_GUIDE_BROKEN)
                   .order_by(ChannelGroupEvent.timestamp.desc()).first())
        newer = (ChannelGroupEvent.query
                 .filter(ChannelGroupEvent.group_id == gid,
                         ChannelGroupEvent.event_type != GROUP_GUIDE_BROKEN)
                 .order_by(ChannelGroupEvent.timestamp.desc()).first())
        if already is not None and (newer is None or newer.timestamp <= already.timestamp):
            continue
        report_broken_guide_row(group, cause)
        reported.append(gid)

    if reported:
        @retry_on_locked()
        def _commit():
            db.session.commit()
        _commit()
    return reported


def warning_labels():
    """The warning banners a user may hide, by kind, with the label their event log entry
    uses. Keyed on database.GROUP_WARNING_KINDS - a kind outside that tuple is refused in
    the route, for the same reason a participation field is.

    A function rather than a module constant only because this module imports from
    .database lazily throughout, to keep the import graph acyclic."""
    from .database import (GROUP_WARNING_COLLECTION, GROUP_WARNING_EPG, GROUP_WARNING_FORMAT, GROUP_WARNING_OVERRIDE,
                           GROUP_WARNING_UNMONITORED)
    return {
        GROUP_WARNING_FORMAT: 'mixed video formats',
        GROUP_WARNING_EPG: 'mismatched EPG data',
        GROUP_WARNING_OVERRIDE: 'no channel matching the merged channel format',
        GROUP_WARNING_UNMONITORED: 'channels no health check covers',
        GROUP_WARNING_COLLECTION: 'moving channels to a collection',
    }


def set_warning_muted(group, kind, muted) -> bool:
    """Hide or re-arm one of a group's warning banners, and log the move.

    THE only writer of ChannelGroup.muted_warnings, and reached only from a human action:
    the banners describe a setup the user chose, so only the user decides whether to keep
    being told about it. Nothing derives a mute from measured state - a banner that
    silences itself is one the user can never learn the reason for
    (DESIGN-channel-groups-model.md 16.2).

    Same convention as set_participation() above: mutates and adds the ChannelGroupEvent
    without committing, so the caller owns the commit and the whole read-modify-write
    stays inside one retry_on_locked unit. Returns True when the mute actually moved.

    Hiding a warning changes nothing about what the app DOES - the alerts still fire, the
    events are still written, and a recording made under an override still says so on its
    own detail page. It hides one banner on one page, which is the only thing it should be
    able to do."""
    from . import db
    from .database import ChannelGroupEvent, GROUP_WARNING_MUTED
    labels = warning_labels()
    if kind not in labels:
        raise ValueError(f'Unknown warning kind "{kind}"')
    muted = bool(muted)
    current = group.muted_warning_set()
    if (kind in current) == muted:
        return False
    group.set_muted_warnings(current | {kind} if muted else current - {kind})
    label = labels[kind]
    detail = (f'Warning about {label} {"hidden" if muted else "turned back on"} for this '
              'merged channel by hand')
    db.session.add(ChannelGroupEvent(
        group_id=group.id, event_type=GROUP_WARNING_MUTED, detail=detail,
        extra_data=json.dumps({'kind': kind, 'muted': muted, 'source': 'user'})))
    return True


# Why a group's guide-listings pin moved, as GROUP_GUIDE_LISTINGS_SET's extra_data carries
# it. `removed` is the pinned channel leaving the group through the member-removal route;
# `channel_deleted` is the pinned channel itself being deleted (dev/changelog/1375).
GUIDE_LISTINGS_REASONS = {
    'user': 'by hand',
    'removed': 'because {previous} was removed from the merged channel',
    'channel_deleted': 'because {previous} was deleted',
    'replaced': 'because {previous} was replaced by it',
}


def set_guide_listings_member(group, channel, reason='user'):
    """Pin the member whose listings fill `group`'s guide row, or set it back to
    automatic with `channel=None`.

    THE only writer of ChannelGroup.guide_listings_provider_channel_id. Which feed's guide
    data a person trusts is their judgment call, so nothing derives or moves it on their
    behalf (the participation-switch rule, CLAUDE.md); the non-user reasons are the pinned
    channel being removed from the group or deleted outright, each a person's action too,
    and each says so in the event. Enforced by
    tests/test_static_invariants.py::GuideListingsWriteBypassTests.

    A member is a provider channel and so is its guide (dev/changelog/2039), so the pin
    names the provider channel: `channel` is any account's row of the member, and the pin
    is the same whichever row it was given through. It must be a current member - the
    caller validates, and a non-member is a ValueError rather than a stored pin that would
    silently do nothing. Same convention as set_participation(): mutates and adds the
    ChannelGroupEvent without committing, and returns True only when the pin actually
    moved."""
    from . import db
    from .database import ChannelGroupEvent, GROUP_GUIDE_LISTINGS_SET
    from .provider_channels import lead_rows
    if reason not in GUIDE_LISTINGS_REASONS:
        raise ValueError(f'Unknown reason "{reason}"')
    if channel is not None and not is_member(group, channel):
        raise ValueError('That channel is not a channel of this merged channel')
    new_id = channel.provider_channel_id if channel is not None else None
    previous_id = group.guide_listings_provider_channel_id
    if previous_id == new_id:
        return False
    group.guide_listings_provider_channel_id = new_id
    touch_group(group)
    previous = lead_rows([previous_id]).get(previous_id) if previous_id is not None else None
    why = GUIDE_LISTINGS_REASONS[reason].format(
        previous=f'"{previous.name}"' if previous is not None else 'the pinned channel')
    detail = (f'TV Guide listings pinned to "{channel.name}" {why}' if channel is not None
              else f'TV Guide listings set back to automatic {why}')
    db.session.add(ChannelGroupEvent(
        group_id=group.id, channel_id=channel.id if channel is not None else None,
        event_type=GROUP_GUIDE_LISTINGS_SET, detail=detail,
        extra_data=json.dumps({'provider_channel_id': new_id, 'previous': previous_id,
                               'reason': reason})))
    return True


# Why a group's default recording profile moved, as GROUP_DEFAULT_PROFILE_SET's extra_data
# carries it. `profile_deleted` is the profile itself being deleted from the Recording
# Profiles page, which unlinks it everywhere it is referenced.
DEFAULT_PROFILE_REASONS = {
    'user': 'by hand',
    'profile_deleted': 'because the profile {previous} was deleted',
}


def set_default_profile(group, profile, reason='user'):
    """Set `group`'s default recording profile, or clear it with `profile=None`.

    THE only writer of ChannelGroup.default_profile_id. Which profile a group records with
    by default is the user's call, so nothing derives or moves it on their behalf (the
    participation-switch rule, CLAUDE.md); the one non-user reason is the profile being
    deleted, which says so in the event. Enforced by
    tests/test_static_invariants.py::GroupDefaultProfileWriteBypassTests.

    Same convention as set_guide_listings_member(): mutates and adds the
    ChannelGroupEvent without committing, and returns True only when the value moved."""
    from . import db
    from .database import ChannelGroupEvent, RecordingProfile, GROUP_DEFAULT_PROFILE_SET
    if reason not in DEFAULT_PROFILE_REASONS:
        raise ValueError(f'Unknown reason "{reason}"')
    new_id = profile.id if profile is not None else None
    previous_id = group.default_profile_id
    if previous_id == new_id:
        return False
    group.default_profile_id = new_id
    touch_group(group)
    previous = db.session.get(RecordingProfile, previous_id) if previous_id is not None else None
    why = DEFAULT_PROFILE_REASONS[reason].format(
        previous=f'"{previous.name}"' if previous is not None else '')
    detail = (f'Default recording profile set to "{profile.name}" {why}' if profile is not None
              else f'Default recording profile cleared {why}')
    db.session.add(ChannelGroupEvent(
        group_id=group.id, event_type=GROUP_DEFAULT_PROFILE_SET, detail=detail,
        extra_data=json.dumps({'profile_id': new_id, 'previous': previous_id,
                               'reason': reason})))
    return True


def clear_guide_listings_pins_on(channel_ids, going=None):
    """Set every group pinned to a channel these rows are the last of back to automatic,
    ahead of the rows being deleted. The pin names a provider channel, so deleting one
    account's row of a channel another account still carries moves nothing; only a channel
    losing its last row (provider_channels.losing_last_carrier(), `going` being every id
    the delete takes when it works in pieces) stops being a member, and its pin goes with
    it, with an event, while its name can still be read (dev/changelog/1375, 2039). Returns
    how many pins it cleared; no commit."""
    from .database import ChannelGroup
    from .db_utils import chunked
    from .provider_channels import losing_last_carrier
    groups = []
    for chunk in chunked(sorted(losing_last_carrier(channel_ids, going)), 500):
        groups.extend(ChannelGroup.query.filter(
            ChannelGroup.guide_listings_provider_channel_id.in_(chunk)).all())
    return sum(1 for g in groups if set_guide_listings_member(g, None, reason='channel_deleted'))


def guide_listings_member(group):
    """The member `group`'s guide row takes its listings from first, as the channel row it
    shows as (its lead carrier), or None for automatic. A pin whose provider channel is no
    longer a member reads as None: a bulk delete or a merge can take the membership away
    without passing through set_guide_listings_member(), and a pin on a feed outside the
    group is not something the row may act on. So does a pinned member no account carries:
    there is no row to show it as. `guide_listings_pin_is_stale()` is what lets a page say
    so."""
    pinned = group.guide_listings_provider_channel_id
    if pinned is None:
        return None
    return next((m.channel for m in group.memberships if m.provider_channel_id == pinned), None)


def guide_listings_pin_is_stale(group):
    """True when a pin is stored but its channel has left the group, so it is ignored."""
    return (group.guide_listings_provider_channel_id is not None
            and guide_listings_member(group) is None)


def fill_listings(chain, entries_by_channel):
    """A group row's listings: the first channel in `chain` supplies everything it has,
    and each channel after it fills only the time nothing earlier covers.

    Feeds of one channel carry EPG from different providers and sources, and one that
    stops at 24 hours used to hold a three-day row to 24 hours: the old fallback asked
    whether the lead had ANY listing in the window, and one was enough (dev/docs/BUGS.md
    2026-09-24). This fills every gap - a short tail, a missing hour, a late start.

    A later channel's program is taken only when it overlaps nothing already placed.
    Trimming one to fit would invent a start or stop time that no guide ever listed, and a
    recording scheduled from the cell would capture those invented times; a short blank
    beside a boundary is the honest cost. `entries_by_channel` maps a provider channel id
    (a guide is the provider channel's, dev/changelog/2039) to entries sorted by start_time;
    `chain` is provider channel ids and should not repeat one. Returns entries sorted by
    start_time."""
    import bisect
    if not chain:
        return []
    # The first channel's listings go in whole, overlaps and all, exactly as a channel's
    # own row would paint them - only what comes after it is fitted around them.
    placed = list(entries_by_channel.get(chain[0], ()))
    starts = [e.start_time for e in placed]
    for channel_id in chain[1:]:
        for entry in entries_by_channel.get(channel_id, ()):
            i = bisect.bisect_left(starts, entry.start_time)
            if i > 0 and placed[i - 1].stop_time > entry.start_time:
                continue
            if i < len(placed) and placed[i].start_time < entry.stop_time:
                continue
            placed.insert(i, entry)
            starts.insert(i, entry.start_time)
    return placed


class Schedule(collections.namedtuple(
        'Schedule', 'source_id file_id channels spellings split')):
    """One distinct EPG schedule among a set of channels (dev/changelog/1324).

    source_id   the channels' active source, or None for channels that have none
    file_id     the id of that source's file they read (epg_sources.keys_read()), or their
                key as spelled when the directory names no file id for it
    channels    the Channels on it, in the order they were given
    spellings   their keys as they spell them, the most common first
    split       True when channels reading this one id hold different listings, so this is
                one part of them. The import maps every channel reading a file id onto the
                same programs, so this should never happen; it is checked, not assumed."""


def member_schedules(channels, reads, entries_by_channel, case_sensitive):
    """The distinct schedules `channels` carry: one per (active source, file id read),
    `reads` being epg_sources.keys_read() over them. A channel with no key carries no
    schedule and is left out - unknown is not mismatched.

    Keyed on the id READ, never on the key folded for case: a file listing `FoxSports2.us`
    and `foxsports2.us` gives each its own schedule, and prod has exactly that
    (dev/changelog/1139, 1324). Pure: `entries_by_channel` is the caller's one windowed
    query, and it is what the identical-listings check compares."""
    def listing_sig(ch):
        return tuple((e.title, e.sub_title, e.description, e.start_time, e.stop_time)
                     for e in entries_by_channel.get(ch.id, ()))

    return collapse_schedules(channels, lambda ch: reads.get(ch.id), listing_sig,
                              case_sensitive)


def collapse_schedules(units, read_of, sig_of, case_sensitive):
    """The collapse member_schedules() is built on, over any units: one Schedule per
    (active source, file id read) among `units`, `read_of(unit)` being its KeyRead (None or
    keyless units carry no schedule and are left out) and `sig_of(unit)` a value equal for
    two units exactly when their listings are - the tuple of rows for the card, a hash of
    them for the guide-wide similarity scan, which collapses (channel, source) pairs so an
    alternate source's rows and an active one's land on the same schedule. Units reading
    one id whose signatures differ become parts of their own, marked `split`. Pure."""
    from .epg_sources import norm_key
    buckets: dict = {}
    for unit in units:
        r = read_of(unit)
        if r is None or not r.key:
            continue
        ident = r.file_id if r.file_id is not None else norm_key(r.key, case_sensitive)
        buckets.setdefault((r.source_id, ident), []).append(unit)

    out = []
    for (source_id, _ident), members in buckets.items():
        parts: dict = {}
        for unit in members:
            parts.setdefault(sig_of(unit), []).append(unit)
        split = len(parts) > 1
        for part in sorted(parts.values(), key=len, reverse=True):
            counts = collections.Counter(read_of(unit).key for unit in part)
            spellings = sorted(counts, key=lambda k: (-counts[k], k))
            file_id = read_of(part[0]).file_id
            out.append(Schedule(source_id, file_id if file_id is not None else spellings[0],
                                part, spellings, split))
    return out


def guide_scope_channel_ids():
    """Subquery of the channel ids whose listings can reach the TV Guide: every in-guide
    channel, plus every member of an in-guide group.

    **This, not `Channel.in_guide`, is still the answer to "is it in the guide"**, but for
    one reason only: a group member with its own flag off has its listings on screen through
    the group's row. The column itself is now honest - it means "this channel is its own
    guide row" and nothing else, because group membership no longer suppresses anything
    (dev/changelog/751, DESIGN-channel-groups-model.md DECIDED 5). Before that it also meant
    "restore this as a guide row if its group dissolves", and reading it got the question
    wrong in both directions at once: measured on the live database, the flag was true on 6
    channels while 19 actually fed the guide's 8 rows.

    Spelled as a set of channel ROW ids rather than a predicate over joined `Channel`
    columns: an id set is what let SQLite drive an EPG query off the listings' channel index
    instead of joining every row to its channel and discarding it - measured at 2048ms versus
    26ms when the retired guide search hit it (dev/changelog/366). A listing is its provider
    channel's since dev/changelog/2039, so a reader narrows the Channel side with this and
    reaches the listings through `Channel.provider_channel_id`; every account's row of a
    stream in scope is in the set.

    Two things this deliberately does NOT do, both because they need per-member health state
    that is not a SQL predicate: it does not narrow a group to the single member whose
    listings currently fill the row (which member wins is decided per program at render time,
    and `grpdedup` collapses them with the same rule the recorder uses), and it does not drop
    a group whose every member is recording-disabled. Those members are kept for the reason
    `channel_search._group_collapse_losers` documents - excluding them hides the whole
    schedule of a group that has nothing else.
    """
    from . import db
    from .database import Channel
    individual = db.session.query(Channel.id).filter(Channel.in_guide.is_(True))
    return individual.union(_guide_scope_group_members_q()).scalar_subquery()


def own_guide_row_expr():
    """A channel row that a guide row of its own is DRAWN as, as a WHERE over `Channel`:
    the lead carrier of a provider channel that is its own guide row, one row per channel.

    "Its own guide row" is the provider channel's answer and every account's row of the
    stream holds a copy of it (app/channel_answers.py, dev/changelog/2043), so a bare
    `Channel.in_guide` is true of every one of them. That is the right read for "is this
    row's channel a guide row" (the hide pass, a badge, a count per account) and the wrong
    one for anything that lists or counts guide rows, which reads this. The lead is the copy
    the fold keeps; a row the fold has not reached yet is its own lead."""
    from sqlalchemy import and_
    from .database import Channel
    return and_(Channel.in_guide.is_(True), Channel.is_duplicate_loser.is_(False))


def _guide_scope_group_members_q():
    """The grouped half of guide scope, as a query rather than a subquery.

    Split out so `guide_scope_channel_ids()` and `guide_scope_group_member_ids()` are one
    definition read two ways instead of two spellings that can disagree - the channel
    search offers the halves as separate filters that must OR back to the whole
    (`channel_search.OTHER_GUIDE_VIA_GROUP`, dev/changelog/791).
    """
    from . import db
    from .database import ChannelGroup, ChannelGroupMember
    # Every account's row of a member's stream (dev/changelog/2032): the same set the
    # channel search folds into the group's row, so the two halves still OR to the whole.
    from .database import Channel
    # Driven from the memberships, each member's carriers found by the channels'
    # provider_channel_id index: `+ 0` leaves SQLite no index on the member side, which it
    # otherwise prefers, scanning every channel to probe for a membership (60 ms on 298k
    # channels against 0.2 ms, dev/changelog/2055).
    return (db.session.query(Channel.id)
            .join(ChannelGroupMember,
                  ChannelGroupMember.provider_channel_id + 0 == Channel.provider_channel_id)
            .join(ChannelGroup, ChannelGroupMember.group_id == ChannelGroup.id)
            .filter(ChannelGroup.in_guide.is_(True)))


def guide_scope_group_member_ids():
    """Subquery of the channel ids that reach the guide through a group's row.

    The grouped half of `guide_scope_channel_ids()`, which is the union of this and the
    channels flagged `in_guide`. Deliberately NOT "in scope but holding no row of its own":
    a channel can honestly be both, and subtracting would break the union.
    """
    return _guide_scope_group_members_q().scalar_subquery()


def member_eager_options(with_accounts=False):
    """Eager-load options for a query that will rank a whole set of groups' members.

    Both helpers below walk every group and read `g.memberships` and each membership's
    `.channel`, and both relationships are lazy - so without these the walk is two queries
    per group and the Groups page's cost scales with how many groups exist
    (tests/test_scaling_pages.py is what caught it). selectinload makes it two constant
    statements however many groups there are. `with_accounts` adds each channel's account,
    for a caller that names or reads it per member."""
    from sqlalchemy.orm import selectinload
    from .database import Channel, ChannelGroup, ChannelGroupMember
    chain = selectinload(ChannelGroup.memberships).selectinload(ChannelGroupMember.channel)
    if with_accounts:
        chain = chain.selectinload(Channel.account)
    return (chain,)


# Who a group would record from right now, as one value. `member` is the channel a
# recording started this instant would capture from (None when nothing is eligible);
# `selection` is the FormatSelection behind it, so a caller that has to disclose the
# lock's zero-survivors override already holds it rather than re-filtering to find out.
ServingChoice = collections.namedtuple('ServingChoice', 'member selection')


def serving_member(group, latest_by_channel=None,
                   streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD,
                   blocked_account_ids=frozenset(), members=None,
                   exclude_ids=frozenset(), seat_standing=None, copies=None) -> ServingChoice:
    """The member `group` would record from right now - format lock filters, health score
    ranks (DESIGN-channel-groups-model.md 5, dev/changelog/753).

    The ONE spelling of that two-step for display surfaces. The TV Guide row, the channel
    search page's group row and the scheduling modal's group disclosure
    (dev/changelog/904) all ask it, so none of them can name a member the others would not
    have picked - a row that says one feed while Record starts another is a disagreement
    the user sees directly.

    `app/recorder.py::start_recording` deliberately does NOT call this. It layers a
    busy-channel exclusion between the filter and the ranking, which no display surface has
    and which can only be resolved against a live recording set. Its busy-account step reads
    the same answer `seat_standing` carries here (connection_limits.seat_standing()), so the
    output feed's live pick, which passes it, prefers the account a recording would
    (dev/changelog/1642). A display surface passes none: it names the member a recording would
    start from with every account free, and a row that changed whenever an IPTV player tuned in
    would be a row nobody could explain.

    `seat_standing` ({account_id: connection_limits.SEAT_*}) makes the ranking prefer a member
    on an account with a connection free, then one only an IPTV player is using, before the
    rest - relaxed one step at a time, never left empty. Applied after the format lock, so it
    cannot empty the list ahead of the lock's zero-survivors override.

    `latest_by_channel` is load bearing rather than a tie-break: a member's format is read
    from its latest health check, so omitting the map leaves every format unknown and the
    lock filters nothing. Callers batch it over the whole page - asking per row is the
    per-row-I/O defect class. Must be called inside an app context.

    `blocked_account_ids` - the accounts the user has blocked right now
    (app/account_blocks.py) - is dropped before the format lock, as record start drops it,
    and for the same reason it is passed in rather than read here. When every member is
    blocked they all stay: the row still names the member a recording would wait on.

    `members` narrows the choice to a subset of the recording-enabled members (the output
    feed's accounts allowlist, DESIGN-output-feed.md 5.3), and `exclude_ids` drops members
    that already failed this play (its failover, 4.5) - both are handed in so the feed asks
    this one function rather than re-deriving the filter.

    `copies` is a callable a live pick hands in to bring the members' copies on other
    accounts (stream_candidates(), DESIGN-provider-streams.md 8.1): given the members
    before the lock, the ones dropped for a block and the test map, it returns the
    StreamCandidates, which the lock then filters like any candidates. A display surface passes none, for the reason it
    passes no `seat_standing`: its row names a member. With copies in play `seat_standing`
    may be a callable instead of a map, asked once with the candidates' account ids, since
    only this function knows which accounts the copies are on."""
    if members is None:
        members = recording_members(group.memberships) if group is not None else []
    else:
        members = list(members)
    latest_by_channel = latest_by_channel if latest_by_channel is not None else {}
    dropped = []
    if blocked_account_ids:
        unblocked = [ch for ch in members if ch.account_id not in blocked_account_ids]
        if unblocked:
            dropped = [ch for ch in members if ch.account_id in blocked_account_ids]
            members = unblocked
        elif copies is not None:
            # Every member is on a blocked account: a copy one of them brings is played
            # before the row names a member a recording would wait on.
            streams = copies([], members, latest_by_channel)
            selection = format_eligible_members(group, streams.channels, latest_by_channel)
            best = pick_by_seat_standing(selection.members, latest_by_channel,
                                         exclude_ids=exclude_ids,
                                         streak_threshold=streak_threshold,
                                         seat_standing=seat_standing, streams=streams)
            if best is not None:
                return ServingChoice(best, selection)
    streams = copies(members, dropped, latest_by_channel) if copies is not None else None
    selection = format_eligible_members(
        group, streams.channels if streams is not None else members, latest_by_channel)
    return ServingChoice(
        pick_by_seat_standing(selection.members, latest_by_channel, exclude_ids=exclude_ids,
                              streak_threshold=streak_threshold, seat_standing=seat_standing,
                              streams=streams),
        selection)


def pick_by_seat_standing(members, latest_by_channel=None, exclude_ids=frozenset(),
                          streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD, seat_standing=None,
                          streams=None):
    """pick_best_member() preferring, in connection_limits.SEAT_STANDINGS order, a member whose
    account answers better in `seat_standing` - the best member on an account with a connection
    free, else the best one only an IPTV player is using, else the best of all. An account the
    map does not name is not held against its members. A member set to be tried last, or in
    another language than the wanted one, is taken only when no other is on an account that could
    give a connection."""
    from .audio_language import wanted
    if callable(seat_standing):
        seat_standing = seat_standing({ch.account_id for ch in members})
    if seat_standing:
        from .connection_limits import SEAT_STANDINGS
        last, latest = None, latest_by_channel or {}
        want = wanted() if latest else ''
        for i in range(1, len(SEAT_STANDINGS)):
            worse = set(SEAT_STANDINGS[i:])
            # An IPTV output play's standing also knows the channels it can join for nothing
            # (connection_limits.SeatStanding).
            of = getattr(seat_standing, 'of', None) or (lambda ch: seat_standing.get(ch.account_id))
            off = {ch.id for ch in members if of(ch) in worse}
            if not off:
                last = None     # every account could give one, so the plain ranking answers
                break
            best = pick_best_member(members, latest_by_channel, exclude_ids=set(exclude_ids) | off,
                                    streak_threshold=streak_threshold, streams=streams)
            if best is None:
                continue
            back = _held_back(best, latest, want)
            if not back:
                return best
            if last is None or back < _held_back(last, latest, want):
                last = best
        if last is not None:
            return last
    return pick_best_member(members, latest_by_channel, exclude_ids=exclude_ids,
                            streak_threshold=streak_threshold, streams=streams)


def blocked_account_ids_now() -> set:
    """Every account fully blocked right now - the one read a display surface makes before
    its row loop and hands to serving_member(), which must not query per row."""
    from .account_blocks import blocked_account_ids
    return blocked_account_ids(None)


def guide_row_targets(streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD,
                      latest_by_channel=None):
    """Ordered guide rows: every in_guide channel, interleaved with every in_guide group
    by their shared guide_sort_order space. Returns
    [('channel', Channel, None) | ('group', ChannelGroup, serving_member)]; a group with
    no recording-enabled member is skipped, because it paints no row.

    A channel that belongs to a group is NOT excluded. It gets a row when its own flag
    says so, alongside its group's row if the group has one - being in a group stopped
    suppressing anything (dev/changelog/751).

    One row per provider channel: the guide row is the provider channel's, like its
    listings (dev/changelog/2039, dev/changelog/2043), drawn as its lead carrier
    (own_guide_row_expr()), which is also the row the IPTV output lists it as.

    The ONE definition of "what the guide paints, and which member serves each row". The
    guide renders from it and the automatic health check probes it (dev/changelog/752), so
    the two cannot disagree about which feed a row is actually showing - the same reason
    guide_scope_channel_ids() is never re-derived inline.

    `latest_by_channel` is **load bearing, not just a tie-break**, since the format lock
    began filtering who serves (dev/changelog/753): a member's format is read from its
    latest test, so omitting the map makes every format unknown and filters nothing.
    Both callers batch it; a new one that does not would paint a row naming a member the
    recorder would not have picked. Must be called inside an app context."""
    from .database import Channel, ChannelGroup
    entries = [(guide_row_sort_key(ch), ('channel', ch, None))
               for ch in Channel.query.filter(own_guide_row_expr()).all()]
    blocked = blocked_account_ids_now()
    for g in ChannelGroup.query.filter_by(in_guide=True).options(*member_eager_options()).all():
        # The row must name the member a recording would actually start from, or clicking
        # Record on it records a feed the guide never showed (5, dev/changelog/753). The
        # override case still yields a member: the filter hands back the unfiltered list
        # rather than emptying it.
        serving = serving_member(g, latest_by_channel, streak_threshold=streak_threshold,
                                 blocked_account_ids=blocked).member
        if serving is None:
            continue
        entries.append((guide_row_sort_key(g), ('group', g, serving)))
    entries.sort(key=lambda e: e[0])
    return [e[1] for e in entries]


def guide_row_sort_key(row):
    """Where a channel or a group sits in the guide's one ordering space: its
    guide_sort_order, then its name. The one spelling, read by the guide's rows above and
    by the output feed's channel numbers, so an IPTV player lists the channels in the guide's order."""
    return (row.guide_sort_order or 0, row.name.lower())


def schedule_is_live(job):
    """True when a health check will still fire on its own - SCHEDULED or RUNNING,
    recurrence not paused. Covers a one-off too, which `active_recurring_jobs()` below
    deliberately does not: it runs once and that once is real coverage.

    OnDemandTestJob.status carries two meanings at once - the run state and the schedule
    state - and a run flips a scheduled job to RUNNING for its whole duration
    (channel_tester.run_on_demand_test_job restores SCHEDULED in its finally). Reading
    SCHEDULED alone therefore reported every member of a recurring check as unmonitored
    for exactly as long as it was being tested (dev/changelog/1077). A RUNNING one-off
    counts the same way: its run is the coverage it promised.

    The ONE answer to "is anything still going to test these channels", and every surface
    that CLAIMS coverage reads it, so none of them can promise a check that will never
    fire. That matters most for the system TV Guide check, whose schedule the user may
    remove like any other since dev/changelog/1068 - three surfaces advertise its
    incidental coverage of a group, and an unscheduled check covers nothing."""
    from .database import OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_RUNNING

    return (job.status in (OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_RUNNING)
            and not job.recur_paused)


def active_recurring_jobs():
    """The health-check jobs that constitute ongoing monitoring, newest-id last.

    "Active recurring" is `recurring AND status IN (SCHEDULED, RUNNING) AND NOT
    recur_paused`: a one-shot job is not ongoing monitoring, and a paused recurring one
    has no live APScheduler trigger behind it. RUNNING is in the set for the reason
    schedule_is_live() gives - a scheduled check that is mid-run is still monitoring,
    and this is the second of the two readers of the status column's schedule meaning;
    do not add a third. The ONE definition - channel_tester's monitored_channel_ids() and
    groups_with_own_schedule_ids() below both read it, and two answers to "is this
    monitored on a schedule" is a disagreement the user sees.

    Must be called inside an app context."""
    from .database import OnDemandTestJob, OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_RUNNING
    q = (OnDemandTestJob.query
         .filter(OnDemandTestJob.status.in_([OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_RUNNING]))
         .filter_by(recurring=True, recur_paused=False))
    return q.order_by(OnDemandTestJob.id).all()


def groups_with_own_schedule_ids():
    """Ids of the groups that carry an active recurring health-check schedule of their own.

    The TV Guide's own check and a category's have no group, so neither is any group's schedule.

    Must be called inside an app context."""
    return {job.group_id for job in active_recurring_jobs()
            if job.group_id is not None}


def _fallback_serving_member(group, streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD,
                             latest_by_channel=None):
    """The one member the automatic check probes on behalf of a group that has no
    schedule of its own, or None when the group has nobody taking part.

    Read through participation_is_recording() rather than recording_enabled directly:
    the recording members when the group has any - the feed a guide row would actually
    record from is the one worth probing - else the tested members, so a group nobody
    records from is still covered rather than skipped (DESIGN-channel-groups-model.md
    14)."""
    if participation_is_recording(group):
        candidates = recording_members(group.memberships)
    else:
        tested = test_member_ids(group.memberships)
        candidates = [m.channel for m in group.memberships if m.channel_id in tested]
    return pick_best_member(candidates, latest_by_channel, streak_threshold=streak_threshold)


def system_check_targets(streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """The ordered channel list the automatic "TV Guide health check" probes.

    **One probe per guide row, plus one per scheduleless group** - deliberate, and the
    reason health checks exist at all (DESIGN-channel-groups-model.md 6):

      "I think it should only check the standalone channels + the current active channel
      of a group. It should not check every channel in every group."

    Three sources, deduplicated, guide rows first:

    1. Every standalone in-guide channel.
    2. The serving member of every in-guide group - the member guide_row_targets() says is
       filling that row right now, so the probe measures the feed the user would actually
       record.
    3. The serving member of every other group with no active recurring schedule of its
       own. Without this a user with 40 groups and no schedules gets zero monitoring, which
       fails the founding thesis; bounding it at one member per group is what keeps a sweep
       group - legal at 50,000 members (6 7) - from turning a nightly job into 83 hours.

    What it deliberately does NOT cover: a group's non-serving members. They go stale
    unless that group carries a schedule of its own - a deliberate division of labor
    between the automatic check and a group's own.

    Must be called inside an app context."""
    from .database import ChannelGroup
    from .test_lookup import latest_tests_by_channel

    groups = (ChannelGroup.query
              .options(*member_eager_options())
              .order_by(ChannelGroup.name).all())
    # One batched fetch spanning every candidate member, never a query per group in the
    # loops below. It is also what makes this agree with the guide: rank_members' bitrate
    # tie-break is only applied when it is handed a map, so a check that ranked without
    # one could probe a different member than the guide is painting.
    latest = latest_tests_by_channel([m.channel_id for g in groups for m in g.memberships])

    channels, seen = [], set()

    def _add(ch):
        if ch is not None and ch.id not in seen:
            seen.add(ch.id)
            channels.append(ch)

    covered_group_ids = set()
    for kind, obj, serving in guide_row_targets(streak_threshold=streak_threshold,
                                                latest_by_channel=latest):
        if kind == 'channel':
            _add(obj)
        else:
            covered_group_ids.add(obj.id)
            _add(serving)

    scheduled_ids = groups_with_own_schedule_ids()
    for g in groups:
        if g.id in covered_group_ids or g.id in scheduled_ids:
            continue
        _add(_fallback_serving_member(g, streak_threshold=streak_threshold,
                                      latest_by_channel=latest))
    return channels


def guide_check_targets():
    """(ordered channel list, excluded-id set) for the TV Guide's own health check:
    system_check_targets() - one probe per guide row plus one per scheduleless group, NOT
    every in-guide channel and never every member of every group (dev/changelog/752).
    Excluded means Channel.test_enabled=False; all are listed so an excluded one stays
    visible and can be switched back on, as a group lists its own.

    Asked through check_owner.target_lists(). Must be called inside an app context."""
    channels = system_check_targets()
    return channels, {ch.id for ch in channels if not ch.test_enabled}


def check_target_channels(group):
    """(ordered channel list, excluded-id set) for `group`'s own health check: memberships in
    position order; excluded means the membership's test_enabled is off, OR the channel-wide
    Channel.test_enabled is - the latter is an off switch and wins
    (DESIGN-channel-groups-model.md 4.2).

    Must be called inside an app context."""
    memberships = group.memberships
    tested = test_member_ids(memberships)
    channels = member_channels(memberships)
    return channels, {ch.id for ch in channels
                      if ch.id not in tested or not ch.test_enabled}


def group_channel_ids(group):
    """This group's channel ids. Used to scope the missing-channel delete preview/action to
    one group's own channels."""
    return [ch.id for ch in member_channels(list(group.memberships))]


def teardown_test_job(job):
    """Release what creating an OnDemandTestJob acquired: its APScheduler entry, its run
    history (JobRun rows under its `od_job_<id>` scheduler id - SQLite can hand a deleted
    job's id to the next one, which would then inherit its runtime estimate) and its
    ChannelTest rows (lazy='dynamic' means the relationship needs an explicit bulk
    delete, not just deleting the job row). Caller still deletes the job row itself
    (and the group, where that's appropriate) afterward. Shared by the single-job
    delete route and the group-cascade delete - CLAUDE.md's teardown-releases-
    everything rule applies to both call sites identically.

    Returns the screenshot_path values the deleted ChannelTest rows carried. Both
    callers run this from inside their own retry_on_locked() closure, so it must not
    unlink anything itself - the caller unlinks the returned paths with
    app.recorder.delete_files() only after that closure's commit has durably
    succeeded (tests/test_static_invariants.py::RetryOnLockedSideEffectTests)."""
    from .channel_tester import delete_tests_collecting_screenshots
    from .check_line import forget_job
    from .database import ChannelTest, JobRun
    from .scheduler import cancel_on_demand_job_schedule
    cancel_on_demand_job_schedule(job)
    # A run waiting for the tester (dev/changelog/1900) would otherwise start a deleted check.
    forget_job(job.id)
    JobRun.query.filter_by(job_id=f'od_job_{job.id}').delete(synchronize_session=False)
    return delete_tests_collecting_screenshots(ChannelTest.query.filter_by(job_id=job.id))


def check_run_channels(group):
    """The channels a check run over `group` actually tests, in order.

    A member is tested when BOTH switches are on - the membership's test_enabled and the
    channel-wide Channel.test_enabled, which is an off switch and wins
    (DESIGN-channel-groups-model.md 4.2). check_target_channels() already resolves both
    into its excluded-id set. Must be called inside an app context."""
    channels, excluded_ids = check_target_channels(group)
    return [ch for ch in channels if ch.id not in excluded_ids]


def group_manages_format(group) -> bool:
    """Whether `group`'s format lock is allowed to filter who serves and records.

    False for unmanaged only, whose whole meaning is that mixed formats are permitted -
    16.2's own copy promises the group "records from whichever member ranks best,
    whatever its format". highest_score writes no lock, so it never filters by
    construction rather than by this gate. Whether the group records at all is a
    separate question (participation_is_recording) and is not folded in here: a lock
    on a group nobody records from filters nothing, because nothing is chosen from it
    (dev/changelog/1077)."""
    from .database import GROUP_FORMAT_UNMANAGED
    return group is not None and group.format_strategy != GROUP_FORMAT_UNMANAGED


# What the format lock did to a candidate list, as one value so every selection site
# reports the same thing. `members` is what to rank (already the unfiltered list when the
# override applies), `filtered` the channels the lock excluded, `override` True when the
# lock would have left nothing, `reference` the locked key the filter used (None = no
# filtering happened at all).
FormatSelection = collections.namedtuple('FormatSelection',
                                         'members filtered override reference')


def format_eligible_members(group, members, latest_by_channel) -> FormatSelection:
    """Filter `members` (already recording-enabled) down to the group's locked format -
    layer 2 of the three-layer story: **the format lock filters, health score ranks**
    (DESIGN-channel-groups-model.md 5, dev/changelog/753).

    This is a READ. It never writes a participation column: a member off the lock is
    skipped where members are chosen and stays exactly as the user left it, so one that
    starts matching again is eligible again on its own with no re-enable machinery (4.1).

    Three rules, each of which changes the answer:

    - **No lock, or a group that manages no format, filters nothing** - see
      group_manages_format(). The result is `members` unchanged with reference None.
    - **An untested member is never filtered out.** Its format is unknown, not
      proven-different - the same call group_format_outliers() already makes, and the
      opposite call would make a never-tested member permanently unselectable in a locked
      group that has no health check to prove it either way.
    - **Zero survivors is an override, never a skip** (15.2), specified as: "if there are
      no channels available because of filtering and not because the user chose to disable
      all channels, then that should force the recording to happen but be loud about it."
      The caller gets the unfiltered list back with override=True and owes the user the
      three voices 15.2 names - it must never turn this into an empty list and give up.

    Pure/DB-free apart from the constant import; the caller supplies the test map."""
    reference = group.locked_format_key if group is not None else None
    if reference is None or not group_manages_format(group):
        return FormatSelection(list(members), [], False, None)
    return filter_by_format(members, reference, latest_by_channel)


def filter_by_format(members, reference, latest_by_channel) -> FormatSelection:
    """format_eligible_members()' filter for any `reference` format key, a group's lock or a
    league's quality choice for a game (app/game_quality.py): `members` measured at another
    format are dropped, an untested one is never dropped, and zero survivors is the override
    (the unfiltered list back, override=True). A channel a person set to be tried last, or
    measured in another language than the wanted one, is not a survivor while one held back less
    is dropped for it (_held_back()): the ranking then puts it after them. None filters nothing.
    DB-free."""
    from .audio_language import wanted
    if reference is None:
        return FormatSelection(list(members), [], False, None)
    keep, dropped = [], []
    for ch in members:
        key = format_key(latest_by_channel.get(ch.id))
        (dropped if (key is not None and key != reference) else keep).append(ch)
    if members and not keep:
        return FormatSelection(list(members), [], True, reference)
    if dropped:
        want = wanted()
        if (min(_held_back(ch, latest_by_channel, want) for ch in keep)
                > min(_held_back(ch, latest_by_channel, want) for ch in dropped)):
            # The only ones left are ones that go after a channel dropped for them.
            return FormatSelection(list(members), [], True, reference)
    return FormatSelection(keep, dropped, False, reference)


def pinned_format_offenders(group, members, latest_by_channel):
    """The members `group`'s format warnings are about: of `members` (already
    recording-enabled), the ones whose measured format differs from a format the user
    pinned by hand. Empty under every other strategy.

    This is the whole condition for a group format warning of any kind - the groups list's
    `Mixed format` badge and the group page's format banners both ask it
    (dev/changelog/925). Under an automatic strategy or `unmanaged`, members spanning
    formats is expected and moving between them is the point, so nothing there is a
    warning; which member is *chosen* is still format_eligible_members()'s answer, and this
    function changes nothing about it. An untested member never counts, for the same
    reason it is never filtered: unknown is not proven-different.

    Pure/DB-free apart from the constant import; the caller supplies the test map."""
    from .database import GROUP_FORMAT_MANUAL
    if group is None or group.format_strategy != GROUP_FORMAT_MANUAL:
        return []
    reference = group.locked_format_key
    if reference is None:
        return []
    return [ch for ch in members
            if (k := format_key(latest_by_channel.get(ch.id))) is not None and k != reference]


def group_reference_key(group, memberships, latest_by_channel,
                        streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """The group's effective format reference key.

    - If the group's format is locked (both format_resolution and format_fps set),
      returns that locked (resolution, fps) - a member's provider-side drift can no
      longer move the reference.
    - Otherwise auto-derived: the format_key of the highest-ranked RECORDING-ENABLED
      member (rank_members order - non-streaking preferred, then effective_score,
      id-ascending tie-break) that has a known format. Returns None when no such
      candidate has a known format.

    Candidates are the recording-enabled members and only those, because the reference
    exists to describe what this group would record as. A group with nothing enabled has
    no reference, which is the right answer rather than a gap: it is not a recording
    source, and the format warnings that consume this are gated off for it anyway
    (DESIGN-channel-groups-model.md 16).

    Lock-aware - the one place callers should source "the group format" from. A caller
    that needs the format the data alone points at, with any lock ignored, wants
    derived_reference_key() instead: this function answering both questions is how the
    settings picker came to label "Healthiest member's format" with the group's existing
    lock (dev/changelog/890)."""
    locked = group.locked_format_key if group is not None else None
    if locked is not None:
        return locked
    return derived_reference_key(memberships, latest_by_channel, streak_threshold)


def derived_reference_key(memberships, latest_by_channel,
                          streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """The format the group's own data points at, with any lock ignored: the format_key
    of the highest-ranked RECORDING-ENABLED member (rank_members order) that has a known
    format, or None when no such candidate has one.

    This is what the `highest_score` strategy actually follows - it pins nothing and lets
    whichever member is healthiest serve the group - so it is what a surface offering that
    strategy must name. group_reference_key() returns the LOCK when one is set, which is
    correct for its own callers and wrong for this question: on a group locked to
    3840x2160 @ 50 the picker offered "Healthiest member's format - 3840x2160 @ 50" while
    its healthiest member measured 1920x1080 @ 50, and no member of the named format
    scored above 92 (dev/changelog/890). One value cannot answer both questions - CLAUDE.md
    'one flag, one meaning'."""
    for ch in rank_members(recording_members(memberships), latest_by_channel,
                           streak_threshold=streak_threshold):
        key = format_key(latest_by_channel.get(ch.id))
        if key is not None:
            return key
    return None


def group_format_outliers(members, latest_by_channel, reference_key=_UNSET,
                          streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """Which already-committed members clash with the group's established format.

    `reference_key`:
      - `_UNSET` (default): derive the reference the legacy way - the known format of
        the best-ranked member (rank_members order) among all members. Kept for callers
        that predate the lock/disable model.
      - an explicit key (or None): use it directly (None ⇒ no reference ⇒ no outliers),
        so lock-aware callers pass `group_reference_key(...)`.

    Any *tested* member whose format differs from the reference is an outlier - untested
    members are never outliers (unknown, not proven-different). Returns
    (reference_key, [outlier_channel, ...]); reference_key is None (list empty) when
    there is no reference.

    Drives the group-detail mismatch banner and the post-health-test re-check -
    same definition in both places."""
    if reference_key is _UNSET:
        ref = None
        for ch in rank_members(members, latest_by_channel, streak_threshold=streak_threshold):
            key = format_key(latest_by_channel.get(ch.id))
            if key is not None:
                ref = key
                break
    else:
        ref = reference_key
    if ref is None:
        return None, []
    outliers = [ch for ch in members
                if (k := format_key(latest_by_channel.get(ch.id))) is not None and k != ref]
    return ref, outliers


def plan_reconcile(group, memberships, latest_by_channel,
                   streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """Detect which members' formats disagree with the group's reference, without
    touching the DB. Unit-testable with supplied membership rows + test map.

    **Detection only - nothing acts on this by changing a member.** The engine used to
    auto-disable outliers and auto-re-enable them on recovery; that write half is gone
    (DESIGN-channel-groups-model.md 4.1). A participation checkbox is written by a human
    and by nothing else, and the format lock instead filters members where they are
    chosen, so a member that starts matching again is eligible again immediately with no
    re-enable machinery. What survives is this diff, which _log_and_alert_reconcile()
    turns into the CHANNEL_GROUP_FORMAT_* event log and its alert - the surfaces that make
    a mismatch visible.
    """
    members = member_channels(memberships)
    reference = group_reference_key(group, memberships, latest_by_channel, streak_threshold)
    locked = (group.locked_format_key is not None) if group is not None else False
    _, outlier_channels = group_format_outliers(members, latest_by_channel,
                                                reference_key=reference,
                                                streak_threshold=streak_threshold)
    outlier_ids = {ch.id for ch in outlier_channels}

    # Would the lock leave anything for selection to choose from? False is the loud "no
    # eligible member matches the group format" state - a locked format no live member
    # conforms to. It never suppresses a recording; zero eligible members at record time
    # is an override, not a skip (15.2), and this flag is what fires the first of that
    # section's three voices.
    #
    # Asked through format_eligible_members() rather than re-derived here, because
    # selection asks the same question at record start and two answers to it is a
    # disagreement the user sees: an untested member survives the filter (unknown, not
    # proven-different), so a group holding one is NOT in the zero-eligible state.
    selection = format_eligible_members(group, recording_members(memberships),
                                        latest_by_channel)
    eligible_member_matches_reference = bool(selection.members) and not selection.override

    return {
        'reference': reference,
        'locked': locked,
        'outliers': sorted(outlier_ids),
        'eligible_member_matches_reference': eligible_member_matches_reference,
        # True only for 15.2's case: members ARE enabled for recording and the lock
        # excluded every one of them. Distinct from "the user disabled them all", which
        # is a choice rather than a state to alert about, and which the flag above cannot
        # tell apart on its own.
        'format_override': selection.override,
    }


def reconcile_group(group, memberships, latest_by_channel,
                    streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """The group's format reconciliation diff. Detection only - see plan_reconcile.

    Kept as a named entry point because callers pair it with _log_and_alert_reconcile();
    it writes nothing itself."""
    return plan_reconcile(group, memberships, latest_by_channel, streak_threshold)


def _dismiss_format_mismatch_alerts(group, channel_ids=None):
    """Dismiss this group's open GROUP_FORMAT_MISMATCH alerts - the ones for
    `channel_ids`, or every one the group holds when that is None.

    The source key is `group:<gid>:ch:<cid>`, so the whole-group case matches on that
    prefix rather than on current membership: an alert raised for a member that has since
    been removed is exactly the one nothing else would ever clear. The `%` cannot
    over-match a longer group id - `group:2:ch:%` requires the literal `group:2:ch:`
    prefix, which `group:20:ch:5` does not have."""
    from . import db
    from .alerts import mark_cleared
    from .database import Alert
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _dismiss():
        q = Alert.query.filter(Alert.alert_type == 'GROUP_FORMAT_MISMATCH',
                               Alert.dismissed_at.is_(None))
        if channel_ids is None:
            q = q.filter(Alert.source.like(f'group:{group.id}:ch:%'))
        else:
            q = q.filter(Alert.source.in_(
                [f'group:{group.id}:ch:{cid}' for cid in channel_ids]))
        mark_cleared(q.all())
        db.session.commit()
    _dismiss()


def _log_and_alert_reconcile(group, members, latest_by_channel, diff):
    """Part E: turn a reconcile diff into a group Activity-Timeline log entry AND a
    system notification, in both directions and idempotently.

    The durable state is the CHANNEL_GROUP_FORMAT_* **ChannelGroupEvent** log for THIS
    group: a member is *newly* mismatched when it's currently a format outlier but the
    last format event this group logged for it was not a mismatch, and *newly* resolved
    when it's no longer an outlier but the last one was a mismatch. That state-transition
    test is what fires log+alert, and it naturally covers the reference itself shifting (a
    member that was conforming becomes an outlier, or vice-versa, when the best member's
    format changes or the lock moves).

    **The state is per-membership, so it cannot live on ChannelEvent** - that table is
    keyed on channel_id with no group_id, and a channel here belongs to several groups. A
    member that is an outlier in one group and conforming in another shared one state
    slot, so the two groups took turns overwriting it: every reconcile pass logged
    MISMATCH from one and RESOLVED from the other, ~110ms apart, forever, and the alert
    dismissal below never matched because its source is correctly group-scoped while the
    state driving it was not (dev/changelog/789).

    Gated on group_manages_format() AND participation_is_recording(): a group nobody
    records from has no format to be wrong about, which is DESIGN-channel-groups-model.md
    16's condition for every other format warning. Its open mismatch alerts are dismissed
    on the way out, so a group whose last recording member is switched off clears rather
    than stranding them.

    Best-effort: never raises into the caller (a health-test run, the startup sweep) - a
    logging failure must not break reconciliation."""
    from . import db
    from .database import (Channel, ChannelGroupEvent,
                           CHANNEL_GROUP_FORMAT_MISMATCH, CHANNEL_GROUP_FORMAT_RESOLVED)
    from .db_utils import retry_on_locked

    try:
        if group is None:
            return
        if not (group_manages_format(group) and participation_is_recording(group)):
            _dismiss_format_mismatch_alerts(group)
            return

        reference = diff.get('reference')
        outlier_ids = set(diff.get('outliers') or [])
        member_ids = [ch.id for ch in members]
        if not member_ids:
            return

        # Last format-event state per member *of this group* (one query): 'mismatch' if
        # the newest CHANNEL_GROUP_FORMAT_* event is a MISMATCH, else 'resolved'/absent.
        # id breaks a timestamp tie - a pass writes its rows within one microsecond-
        # resolution instant, and an arbitrary winner there is an arbitrary state.
        last_state = {}
        for e in (ChannelGroupEvent.query
                  .filter(ChannelGroupEvent.group_id == group.id)
                  .filter(ChannelGroupEvent.channel_id.in_(member_ids))
                  .filter(ChannelGroupEvent.event_type.in_(
                      [CHANNEL_GROUP_FORMAT_MISMATCH, CHANNEL_GROUP_FORMAT_RESOLVED]))
                  .order_by(ChannelGroupEvent.timestamp.asc(),
                            ChannelGroupEvent.id.asc()).all()):
            last_state[e.channel_id] = (
                'mismatch' if e.event_type == CHANNEL_GROUP_FORMAT_MISMATCH else 'resolved')

        newly_mismatched, newly_resolved = [], []
        for cid in member_ids:
            is_outlier = cid in outlier_ids
            prev = last_state.get(cid)
            if is_outlier and prev != 'mismatch':
                newly_mismatched.append(cid)
            elif not is_outlier and prev == 'mismatch':
                newly_resolved.append(cid)
        if not newly_mismatched and not newly_resolved:
            return

        ref_label = format_label(reference)
        lock_note = ' (locked)' if diff.get('locked') else ''

        # Write the ChannelGroupEvents in one retry_on_locked closure (re-fetch inside).
        group_id = group.id
        @retry_on_locked()
        def _write_events():
            for cid in newly_mismatched:
                ch = db.session.get(Channel, cid)
                if ch is None:
                    continue
                fmt = format_label(format_key(latest_by_channel.get(cid)))
                db.session.add(ChannelGroupEvent(
                    group_id=group_id, channel_id=cid,
                    event_type=CHANNEL_GROUP_FORMAT_MISMATCH,
                    detail=f'{fmt} differs from merged channel format {ref_label}{lock_note}'))
            for cid in newly_resolved:
                ch = db.session.get(Channel, cid)
                if ch is None:
                    continue
                fmt = format_label(format_key(latest_by_channel.get(cid)))
                db.session.add(ChannelGroupEvent(
                    group_id=group_id, channel_id=cid,
                    event_type=CHANNEL_GROUP_FORMAT_RESOLVED,
                    detail=f'{fmt} now matches merged channel format {ref_label}{lock_note}'))
            db.session.commit()
        _write_events()

        # Clear any standing mismatch alert a build before dev/changelog/928 left behind.
        # Nothing raises them any more: a member differing from the group format is shown
        # on the group itself - the page's format banner, the member's own amber pill and
        # the events written just above - which is where the question is actually asked.
        if newly_resolved:
            _dismiss_format_mismatch_alerts(group, newly_resolved)
    except Exception:
        log.exception('merged channel format log/alert failed for merged channel %s',
                      getattr(group, 'id', '?'))


def apply_lock_and_log(group, strategy, entry):
    """Move `group`'s format lock to the winning bucket of `entry` and record it as a
    GROUP_FORMAT_STRATEGY_APPLIED ChannelGroupEvent (DESIGN-channel-groups-model.md 4.5):
    the old format, the new one, the strategy that chose it and the numbers behind it.

    The explanation is `_format_strategy_entry()`'s own `rationale` - the same sentence
    the Settings modal shows under the strategy, never a second wording of the same
    decision. channel_id stays NULL: the lock is a fact about the whole group.

    Adds the event and mutates the group; **the caller commits**, so the lock and its
    explanation land in one transaction and neither can exist without the other. The
    standing strategy (apply_format_strategy) is the only caller and checks for itself
    that the lock actually moved before calling this, because a nightly re-evaluation
    that reaffirms the same format forever is noise, not disclosure (dev/changelog/753).
    The "Pick best format" modal that used to apply a strategy by hand - and could remove
    the members that did not match - was retired in dev/changelog/1077; the Settings
    modal and the promotion walkthrough are the two format writers."""
    from . import db
    from .database import ChannelGroupEvent, GROUP_FORMAT_STRATEGY_APPLIED
    old_key = group.locked_format_key
    resolution, fps = entry['resolution'], entry['fps']
    group.set_locked_format(resolution, fps)
    new_key = group.locked_format_key
    label = FORMAT_STRATEGY_LABELS.get(strategy, strategy)
    if old_key == new_key:
        moved = f'Format lock reaffirmed at {format_label(new_key)}'
    elif old_key:
        moved = f'Format lock moved from {format_label(old_key)} to {format_label(new_key)}'
    else:
        moved = f'Format locked to {format_label(new_key)}'
    db.session.add(ChannelGroupEvent(
        group_id=group.id, channel_id=None,
        event_type=GROUP_FORMAT_STRATEGY_APPLIED,
        detail=f'{moved} by the {label} strategy - {entry["rationale"]}',
        extra_data=json.dumps({
            'strategy': strategy,
            'from': list(old_key) if old_key else None,
            'to': list(new_key) if new_key else None,
            'matched': entry['count'],
            # What the bitrate rested on: how many health checks, oldest and newest
            # (naive UTC isoformat), so a move on stale-versus-fresh data can be told
            # apart from a feed that changed (dev/changelog/1487).
            'measurements': entry.get('measurement_count'),
            'measured_from': entry.get('measured_from'),
            'measured_to': entry.get('measured_to'),
        })))


def strategy_lock_plan(group, members, latest_by_channel, rank_ids=None,
                       window_by_channel=None) -> dict:
    """What `group`'s standing format strategy would do to its lock right now - layer 1
    of the three-layer story (DESIGN-channel-groups-model.md 4.4, 5).

    Returns {'strategy', 'manages_lock', 'entry'}:
      - `manages_lock` False for the three values that never write a lock
        (highest_score, manual, unmanaged), and `entry` is then None.
        Those are not special cases in the engine - only the four bucket-ranking
        strategies live in FORMAT_STRATEGIES, and the rest have always sat outside it.
      - otherwise `entry` is _format_strategy_entry()'s shape, whose 'key' is None when
        no bucket won. That is the case that matters right after a database wipe, when no
        group has any test history: it carries the plain-English rationale rather than
        leaving the caller with a silent nothing.

    `rank_ids` narrows which members the ranking is decided over - see lock_ranking_ids();
    every caller that is describing a real group's lock passes it, so the answer here and
    the answer apply_format_strategy() writes cannot differ.

    Pure/DB-free - the caller supplies the test map, as plan_format_selection() does."""
    strategy = group.format_strategy
    if strategy not in FORMAT_STRATEGIES:
        return {'strategy': strategy, 'manages_lock': False, 'entry': None}
    buckets = format_buckets(members, latest_by_channel, rank_ids=rank_ids,
                             window_by_channel=window_by_channel)
    return {'strategy': strategy, 'manages_lock': True,
            'entry': _format_strategy_entry(strategy, buckets)}


def bitrate_window_days(cfg=None) -> int:
    """`channel_testing.bitrate_window_days`, from `cfg` or one load_config() call. A loop
    over groups resolves it once and hands it down (no hidden I/O in per-row loops). A
    value that is not a whole number falls back to the default and says so, rather than
    500ing the group page over one bad config line."""
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    raw = cfg.get('channel_testing', {}).get('bitrate_window_days', DEFAULT_BITRATE_WINDOW_DAYS)
    try:
        return int(raw)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning(
            'channel_testing.bitrate_window_days is %r, not a number of days; using %d',
            raw, DEFAULT_BITRATE_WINDOW_DAYS)
        return DEFAULT_BITRATE_WINDOW_DAYS


def apply_format_strategy(group, streak_threshold=None, window_days=None):
    """Re-evaluate `group`'s standing format strategy and move its format lock to match -
    the standing half of DECIDED 9, which is what makes "today's recording might be 720p @
    30fps, and tomorrow's might be 1080p @ 60fps, not because I changed anything" true
    (dev/changelog/753).

    Called after a health check run over the group's members and when the user changes the
    setting. Returns the strategy_lock_plan() dict with an added 'moved' bool, or None for
    a missing group. `window_days` is `channel_testing.bitrate_window_days`; a
    caller looping over groups passes it (and `streak_threshold`) so the config is read
    once, and a single-group caller leaves both None.

    **Silent when nothing moved.** An event is written only when the lock actually
    changes, or on the transition INTO the no-winner state - a nightly re-evaluation that
    logged its own agreement with yesterday would bury the times it disagreed.

    The lock and its explanation are written in one retry_on_locked closure, so neither
    can exist without the other, and the reconcile pass runs afterward so a moved lock's
    new mismatches are logged and alerted the same way a hand-set one's are."""
    if group is None:
        return None
    from . import db
    from .database import (ChannelGroup, ChannelGroupEvent, GROUP_FORMAT_MANUAL,
                           GROUP_FORMAT_STRATEGY_APPLIED, GROUP_FORMAT_STRATEGY_BLOCKED)
    from .db_utils import retry_on_locked
    from .test_lookup import latest_tests_by_channel, recent_tests_by_channel

    group_id = group.id
    memberships = list(group.memberships)
    members = member_channels(memberships)
    member_ids = [m.channel_id for m in memberships]
    latest_by_channel = latest_tests_by_channel(member_ids)
    window_by_channel = None
    if group.format_strategy in FORMAT_STRATEGIES:
        if window_days is None:
            window_days = bitrate_window_days()
        window_by_channel = recent_tests_by_channel(member_ids, window_days)
    plan = strategy_lock_plan(group, members, latest_by_channel,
                              rank_ids=lock_ranking_ids(memberships, latest_by_channel),
                              window_by_channel=window_by_channel)
    plan['moved'] = False
    if not plan['manages_lock']:
        # A pin found under a strategy that owns none is cleared here, which is the
        # recovery half of 16.2's rule (dev/changelog/762). The write paths refuse to
        # create the state now, but a group already carrying one would otherwise keep it
        # forever: nothing else re-evaluates a lock for a strategy that does not manage
        # one, so under highest_score a stale pin went on filtering members while the
        # settings card named a rule that follows the data. `manual` is the exception the
        # rule is built around - its pin is the user's and is never touched.
        if (plan['strategy'] != GROUP_FORMAT_MANUAL
                and group.locked_format_key is not None):
            stale = group.locked_format_key
            label = FORMAT_STRATEGY_LABELS.get(plan['strategy'], plan['strategy'])

            @retry_on_locked()
            def _clear_disowned_lock():
                g = db.session.get(ChannelGroup, group_id)
                if g is None:
                    return None
                g.set_locked_format(None, None)
                db.session.add(ChannelGroupEvent(
                    group_id=group_id, channel_id=None,
                    event_type=GROUP_FORMAT_STRATEGY_APPLIED,
                    detail=(f'Format lock cleared from {format_label(stale)} - the {label} '
                            f'strategy does not pin a format, so the merged channel had been '
                            f'filtering channels on one nothing had chosen'),
                    extra_data=json.dumps({'strategy': plan['strategy'],
                                           'from': list(stale), 'to': None,
                                           'cleared_as_disowned': True})))
                db.session.commit()
                return g
            cleared_group = _clear_disowned_lock()
            if cleared_group is not None:
                plan['moved'] = True
                evaluate_and_reconcile_group(cleared_group, streak_threshold)
        return plan

    entry = plan['entry']
    if entry['key'] is None:
        # No bucket won. Logged once, on the way into the state - the last strategy event
        # is the durable record of which state we were already in, the same
        # state-transition test _log_and_alert_reconcile() uses rather than re-firing
        # every night.
        last = (ChannelGroupEvent.query
                .filter(ChannelGroupEvent.group_id == group_id)
                .filter(ChannelGroupEvent.event_type.in_(
                    [GROUP_FORMAT_STRATEGY_APPLIED, GROUP_FORMAT_STRATEGY_BLOCKED]))
                .order_by(ChannelGroupEvent.timestamp.desc(),
                          ChannelGroupEvent.id.desc()).first())
        if last is not None and last.event_type == GROUP_FORMAT_STRATEGY_BLOCKED:
            return plan
        label = FORMAT_STRATEGY_LABELS.get(plan['strategy'], plan['strategy'])

        @retry_on_locked()
        def _log_blocked():
            db.session.add(ChannelGroupEvent(
                group_id=group_id, channel_id=None,
                event_type=GROUP_FORMAT_STRATEGY_BLOCKED,
                detail=f'The {label} strategy left the format lock unchanged - '
                       f'{entry["rationale"]}',
                extra_data=json.dumps({'strategy': plan['strategy']})))
            db.session.commit()
        _log_blocked()
        return plan

    if group.locked_format_key == (entry['resolution'], int(entry['fps'])):
        return plan

    @retry_on_locked()
    def _move_lock():
        g = db.session.get(ChannelGroup, group_id)
        if g is None:
            return None
        apply_lock_and_log(g, plan['strategy'], entry)
        db.session.commit()
        return g
    moved_group = _move_lock()
    if moved_group is None:
        return plan
    plan['moved'] = True

    evaluate_and_reconcile_group(moved_group, streak_threshold)
    return plan


def evaluate_and_reconcile_group(group, streak_threshold=None):
    """The single entry point for format mismatch detection plus its log+notify layer.

    Every trigger - create_group / add_members, a grouped channel's health test, the
    startup sweep, and the format-lock saves - calls this. It loads the group's
    memberships + their latest tests, runs reconcile_group (detection only - it writes
    nothing), then hangs ChannelGroupEvent log entries + GROUP_FORMAT_MISMATCH alerts off
    the diff in both directions, and returns the structured diff. Returns None for a
    missing group.

    `streak_threshold`: pass the live `channel_testing.failing_streak_threshold`
    explicitly when calling this in a loop over multiple groups (e.g. sweep_all_groups)
    to avoid a load_config() per group; every single-group caller (routes) can leave
    this None and it resolves the config value itself - one call, not a per-row one."""
    if group is None:
        return None
    if streak_threshold is None:
        from .config import load_config
        streak_threshold = load_config().get('channel_testing', {}).get(
            'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    from .test_lookup import latest_tests_by_channel
    memberships = list(group.memberships)
    latest_by_channel = latest_tests_by_channel([m.channel_id for m in memberships])
    diff = reconcile_group(group, memberships, latest_by_channel, streak_threshold)
    _log_and_alert_reconcile(group, member_channels(memberships), latest_by_channel, diff)
    return diff


def sweep_all_groups(app):
    """Re-evaluate every group's format state once, at startup, so a mismatch that
    developed while the app was down is logged and alerted rather than waiting for the
    group's next trigger. Best-effort: a failure on one group must not abort startup or
    block the others."""
    with app.app_context():
        from .config import load_config
        from .database import ChannelGroup
        # Hoisted once for the whole sweep (CLAUDE.md no-hidden-I/O-in-per-row-loops) -
        # never call load_config() per group below.
        streak_threshold = load_config().get('channel_testing', {}).get(
            'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
        for group in ChannelGroup.query.all():
            try:
                evaluate_and_reconcile_group(group, streak_threshold)
            except Exception:
                log.exception('merged channel format sweep failed for merged channel %s',
                              getattr(group, 'id', '?'))


def suggest_candidates(seed_channel, all_channels, latest_by_channel, reference_key=_UNSET,
                       epg_id_not_identity=frozenset()):
    """The suggest-duplicates helper: channels likely to be the same logical
    channel as seed_channel, ranked strongest-match first.

    Match signals (common name + EPG ID match; dev/changelog/157):
      - epg_id: same non-empty epg_channel_id - strong
      - name:   same normalized name - weaker

    `epg_id_not_identity` is the channel ids whose guide id does not say which channel it
    is (epg_sources.provider_ids_not_identity(): an id the provider put on unrelated
    channels, or one the user stopped using). Neither side of an epg_id match may be one;
    such a pair can still match by name (dev/changelog/1937).

    Each match is also classified by video-format confidence relative to a reference
    format (using the shared format_key over `latest_by_channel`, a channel_id -> latest
    ChannelTest map that omits untested channels):
      - 'confirmed'  : the candidate is tested and its resolution+FPS match the reference -
                       the recommended picks, usable by the group without any further move.
      - 'unverified' : the reference OR the candidate has no known format, so it can't be
                       confirmed either way - still suggested, but with a caution.
      - 'different'  : the candidate is tested and its format differs from the reference.
                       Suggested with a warning, never withheld: adding it is allowed and
                       the format lock skips it where members are chosen
                       (dev/changelog/762).

    `reference_key` selects what the candidate format is compared against:
      - `_UNSET` (default): the seed channel's own format (legacy single-seed behavior;
        keeps the Browse-tab single-channel caller working).
      - an explicit key (or None): compare against it directly, so group callers can pass
        the group's lock-aware reference (group_reference_key). None ⇒ nothing to compare
        against ⇒ every candidate is 'unverified'.

    Returns [(channel, reason, format_status)] with reason in
    ('epg_id+name', 'epg_id', 'name'). Pure/DB-free - the caller supplies the test map.
    Grouped channels are NOT excluded - a channel may belong to any number of groups
    (the route filters out the seed group's own members and surfaces current
    memberships so the UI can show "in N groups")."""
    seed_epg = (seed_channel.epg_channel_id or '').strip()
    seed_name = normalize_channel_name(seed_channel.name)
    ref_fmt = (format_key(latest_by_channel.get(seed_channel.id))
               if reference_key is _UNSET else reference_key)

    matches = []
    for ch in all_channels:
        if ch.id == seed_channel.id:
            continue
        epg_match = (bool(seed_epg) and (ch.epg_channel_id or '').strip() == seed_epg
                     and seed_channel.id not in epg_id_not_identity
                     and ch.id not in epg_id_not_identity)
        name_match = bool(seed_name) and normalize_channel_name(ch.name) == seed_name
        if epg_match and name_match:
            reason = 'epg_id+name'
        elif epg_match:
            reason = 'epg_id'
        elif name_match:
            reason = 'name'
        else:
            continue

        cand_fmt = format_key(latest_by_channel.get(ch.id))
        if ref_fmt is None or cand_fmt is None:
            status = 'unverified'
        elif cand_fmt == ref_fmt:
            status = 'confirmed'
        else:
            status = 'different'
        matches.append((ch, reason, status))

    matches.sort(key=lambda m: (FORMAT_STATUS_STRENGTH[m[2]], MATCH_REASON_STRENGTH[m[1]],
                                -effective_score(m[0]), m[0].id))
    return matches


def _register_pointer():
    """A provider channel a member names is kept while no account carries it
    (provider_channels.register_pointer())."""
    from . import provider_channels
    provider_channels.register_pointer(_pointed_provider_channels)


_register_pointer()
