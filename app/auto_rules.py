"""Auto-record rules: a saved Programs search that schedules whatever it finds.

The spec is dev/docs/DESIGN-autoschedule.md, and the section numbers below are its. In one
paragraph (§1): a rule is a Programs search plus recording settings. Each evaluation re-runs
the search through channel_search.search(), judges every upcoming showing it returns against
the rule's ledger (RuleMatch), and schedules the ones that pass as ordinary recordings - planned
by the bulk scheduler's planner and created through the one create path, so failover, pre-record
checks and connection waits all work unchanged. Every showing judged gets a ledger row naming
what was decided and why, which is what makes evaluation idempotent, makes a cancellation stick
and skips replays.

Three things to keep in mind when changing this module:

* **Judging is batched; scheduling is not** (§4.3). Config, the search context, the ledger and
  the library reads happen once per run, and judging a showing does no query - the `/guide`
  11-second lesson. Planning and creating cost queries per scheduled showing by construction,
  bounded by the rule's cap. Everything read once is snapshotted into plain values first:
  every commit expires the session's objects, and touching an expired one is a query.
* **Every write re-checks the rule** (§4.3). A rule can be edited, paused or deleted while a
  run evaluates it, and those paths commit outside admission. Each write unit re-reads the rule
  inside its own closure and writes nothing if it moved; the run then abandons that rule.
* **Nothing here decides a recording is "already done" by inference** (CLAUDE.md). The ledger
  row is written in the same commit as the recording it names, and a deleted pick's fate is
  stamped onto its row by detach_recording_references().
"""
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import func, or_, update
from sqlalchemy.orm.exc import ObjectDeletedError
from werkzeug.datastructures import MultiDict

from . import admission, db, sports_words
from .database import (
    AutoRule, CANCEL_BEFORE_START, CANCEL_DURING_ANALYSIS, CANCEL_DURING_CAPTURE,
    CANCEL_DURING_CONVERSION, CANCEL_GROUP_CHANGE, Channel, ChannelGroup, EPGEntry,
    ProviderChannel, ProviderLineupEntry,
    REC_STATUS_ABORTED, REC_STATUS_FAILED, REC_STATUS_SCHEDULED, RECORDING_RULE_PROGRAM_MOVED,
    rule_status,
    RECORDING_RULE_GAME_CHANGED, RECORDING_RULE_RELEASED, RECORDING_RULE_RETRACKED,
    RECORDING_RULE_SCHEDULED,
    RECORDING_START_NOT_ARMED, Recording,
    RecordingProfile, RULE_MATCH_SCHEDULED,
    RULE_MATCH_SKIPPED_CAP, RULE_MATCH_SKIPPED_EXISTING, RULE_MATCH_SKIPPED_LIMIT,
    RULE_MATCH_SKIPPED_REPEAT, RULE_MATCH_SKIPPED_REPLAY, RULE_MATCH_SKIPS,
    RULE_MATCH_USER_MODIFIED, RuleMatch, SPORTS_AIRING_REPLAY, SPORTS_AIRING_UNKNOWN,
    add_recording_event,
    detach_recording_references,
)
from .channel_groups import RANKED_BY_SCORE
from .db_utils import chunked, in_ids, retry_on_locked
from .epg_sources import filling_source_ids, filling_sources, latest_listing_start
from .fmt_utils import counted, iso_seconds_or_none, plural
from .program_titles import title_key
from .provider_channels import lead_rows, of_rows
from .provider_lineups import (hidden_listings as _hidden_lineup_listings,
                               listings as _lineup_listings)

log = logging.getLogger(__name__)

#: The engine reads at most this many upcoming showings per rule, soonest first. A rule matching
#: more runs on those and says so in last_problems (§4.3 step 2). A whole sport on every channel
#: is about 15,000 listings; the ceiling bounds the memory and time one rule can take.
MAX_SHOWINGS = 50_000
#: Listings per read of a rule's search. Each read sorts the whole result again, so the cost
#: grows with the number of reads: 15,000 listings take 7.4 s by 500 and 2.2 s by 5,000.
_READ_AT_ONCE = 5_000
#: Skipped showings written per commit, so a broad rule never holds the write lock for long.
_VERDICTS_PER_COMMIT = 1_000
#: Skipped showings that have aired, kept per rule. A broad rule skips thousands a day, and every
#: check and its page read them all.
MAX_AIRED_SKIPS = 5_000
#: Under this, the guide (or a source a rule depends on) is too short to be trusted (§4.5).
#: A constant, not a setting, by decision (§9).
GUIDE_REACH_MIN = timedelta(hours=24)

#: Search parameters that describe a page rather than a result set (§3.1). A stored rule never
#: carries them; the engine sets its own sort and paging.
_PAGE_ONLY = ('sort', 'page', 'per_page', 'facets', 'add_to_group', 'replace_rec', 'rule', 'coll')

#: A rule recording "spoken for" exactly as the search page's Record button reads it.
_ABORTED_BY_A_PERSON = (CANCEL_BEFORE_START, CANCEL_DURING_CAPTURE,
                        CANCEL_DURING_ANALYSIS, CANCEL_DURING_CONVERSION)
#: An ABORTED pick that never started frees its limit slot (§3.5).
_NEVER_STARTED = (CANCEL_BEFORE_START, CANCEL_GROUP_CHANGE)

TRIGGER_IMPORT = 'guide import'
TRIGGER_SAVE = 'rule saved'
TRIGGER_CHECK = 'check now'
TRIGGER_SWEEP = 'periodic sweep'
TRIGGER_QUEUED = 'queued'


class RuleError(ValueError):
    """A rule the user tried to save that cannot be a rule, with the sentence saying why."""


def describe_error(exc) -> str:
    """An exception as a sentence fit to store on a rule and show a person. A database error's
    own text carries the whole statement and its parameters - a recording's stream URL among
    them, with the account's login in its path - so only the driver's message is kept, and
    whatever is left goes through the credential masker. Kept short: it lands in a table
    cell and a toast."""
    from .url_utils import mask_creds_in_text
    text = str(getattr(exc, 'orig', None) or exc).strip() or type(exc).__name__
    text = mask_creds_in_text(f'{type(exc).__name__}: {text}')
    return text if len(text) <= 300 else text[:297] + '...'


def _spoken_for():
    from .channel_search_rows import REC_DONE, REC_LIVE
    return (REC_STATUS_SCHEDULED,) + tuple(REC_LIVE) + tuple(REC_DONE)


# ---------------------------------------------------------------------------
# The stored search (§3.1)
# ---------------------------------------------------------------------------

def parse_search(params_text: str):
    """The rule's stored spelling as a SearchState, or SearchStateError. Never trusted as text:
    the URL contract has one speller, and this is its reader."""
    from .channel_search import SearchState
    return SearchState.from_params(MultiDict(parse_qsl(params_text or '', keep_blank_values=True)))


def clean_search(raw_params: str):
    """(state, params_text) for a search a person is saving as a rule, or RuleError.

    The page-only parts are dropped and the result re-serialized through to_params(), so what
    is stored is the canonical spelling - explicit, so the rule's fields and standing options
    are its own and not whatever the defaults are when it runs. The four refusals of §3.1 come with a sentence each,
    and so does a When, Day of week, Time of day, Guide mark or Program length value that does not parse
    - it would match nothing or stop the rule, which is the one outcome a rule running with
    nobody watching must never be allowed."""
    from .channel_search import (
        DEFAULT_PAGE_SIZE, DEFAULT_SORT_BY_GRAIN, DOW_LABELS, DUR_PREFIX, GRAIN_AIRINGS, DimensionFilter,
        MARK_LABELS,
        SearchStateError, TOD_PREFIX, WHEN_CUSTOM_PREFIX, WHEN_NEXT_PREFIX, WHEN_NOW,
        WHEN_STATIC_VALUES, parse_duration, parse_time_of_day, parse_when_custom,
        parse_when_next, standing_applied)
    from .tz_utils import get_display_tz
    try:
        state = parse_search(raw_params)
    except SearchStateError as exc:
        raise RuleError(f'That search cannot be read: {exc}.') from exc
    if state.grain != GRAIN_AIRINGS:
        raise RuleError('A rule records showings, so it needs a Programs search - '
                        'a channel has no start time.')
    if (state.filter_for('event') or DimensionFilter('event')).values:
        raise RuleError('A rule cannot be about one game - it would end with it. Use Record on the '
                        'league\'s page in Sports to record one game, or make the rule about '
                        'the league or a team.')
    when = state.filter_for('when')
    if when is not None and WHEN_NOW in when.values:
        raise RuleError('A rule cannot use "On now" - it never joins a program that has '
                        'already started. Pick a window that looks ahead instead.')
    if standing_applied(state.standing, 'firstonly'):
        raise RuleError('A rule cannot use "One row per channel" - it hides later showings '
                        'on the same channel, which is exactly where next week\'s would be.')
    if not standing_applied(state.standing, 'showpast'):
        raise RuleError('A rule cannot use "Show airings that have ended" - it only ever '
                        'acts on the future.')
    tz = get_display_tz()
    if when is not None:
        for value in when.values + when.ex:
            if value in WHEN_STATIC_VALUES:
                continue
            ok = ((value.startswith(WHEN_NEXT_PREFIX) and parse_when_next(value) is not None)
                  or (value.startswith(WHEN_CUSTOM_PREFIX)
                      and parse_when_custom(value, tz) is not None))
            if not ok:
                raise RuleError(f'The When value "{value}" is not a complete window, so the '
                                'rule would match nothing. Fill it in or remove it.')
    duration = state.filter_for('duration')
    if duration is not None:
        for value in duration.values + duration.ex:
            if not value.startswith(DUR_PREFIX) or parse_duration(value) is None:
                raise RuleError(f'The Program length value "{value}" is not complete, so the '
                                'rule would match nothing. Fill it in or remove it.')
    days = state.filter_for('dow')
    if days is not None:
        for value in days.values + days.ex:
            if value not in DOW_LABELS:
                raise RuleError(f'"{value}" is not a day of the week, so the rule cannot '
                                'run. Pick the day again or remove it.')
    marks = state.filter_for('mark')
    if marks is not None:
        for value in marks.values + marks.ex:
            if value not in MARK_LABELS:
                raise RuleError(f'"{value}" is not a guide mark, so the rule cannot run. '
                                'Pick Live or New again or remove it.')
    clock = state.filter_for('tod')
    if clock is not None:
        for value in clock.values + clock.ex:
            if not value.startswith(TOD_PREFIX) or parse_time_of_day(value) is None:
                raise RuleError(f'The Time of day value "{value}" is not a complete time '
                                'range, so the rule would match nothing. Fill it in or '
                                'remove it.')
    state = replace(state, sort=DEFAULT_SORT_BY_GRAIN[GRAIN_AIRINGS], sort_desc=False, page=1,
                    page_size=DEFAULT_PAGE_SIZE, facets=None, add_to_group=None,
                    replace_rec=None, rule=None, coll=None)
    return state, urlencode(state.to_params(explicit=True))


# ---------------------------------------------------------------------------
# Names the search depends on (§3.2)
# ---------------------------------------------------------------------------

def _named(state) -> dict:
    """{'tag'|'group'|'cat': set of names, 'chan'|'acct': set of raw values} the search names,
    included or excluded alike - an excluded value that is gone changes the answer too."""
    from .channel_search import GROUP_ANY
    out = {'tag': set(), 'group': set(), 'cat': set(), 'chan': set(), 'acct': set()}
    for f in state.filters:
        if f.key in out:
            out[f.key].update(f.values)
            out[f.key].update(f.ex)
    out['group'].discard(GROUP_ANY)
    return out


@dataclass
class _Known:
    """What exists, read once per run for every rule at once (§3.2)."""
    tags: set
    groups: set
    channels: set
    accounts: set
    categories: set


def known_names(states, ctx=None) -> _Known:
    """What exists among everything `states` name. With `ctx`, its tags and accounts - the
    run-wide read; without, a fresh read of the database, for confirming a name really is
    gone before a rule is called broken (a rename that commits mid-run moves the rule's
    spelling without moving its revision, so the run-wide read can be behind it)."""
    wanted_chan, wanted_cat = set(), set()
    for state in states:
        named = _named(state)
        wanted_chan |= {int(v) for v in named['chan'] if str(v).isdecimal()}
        wanted_cat |= named['cat']
    channels = set()
    if wanted_chan:
        channels = {cid for (cid,) in db.session.query(Channel.id).filter(
            Channel.id.in_(sorted(wanted_chan)))}
    categories = set()
    if wanted_cat:
        categories = {c for (c,) in db.session.query(Channel.category_name).filter(
            Channel.category_name.in_(sorted(wanted_cat))).distinct()}
        # A lineup's own categories are ones the search finds too. A category whose lines are
        # all hidden is still there, as one whose channels are all hidden is.
        for source in (_lineup_listings, _hidden_lineup_listings):
            left = wanted_cat - categories
            if left:
                categories |= set(db.session.execute(source(ProviderLineupEntry.category).where(
                    ProviderLineupEntry.category.in_(sorted(left))).distinct()).scalars())
    groups = {n for (n,) in db.session.query(ChannelGroup.name)}
    if ctx is not None:
        tags, accounts = set(ctx.tags_by_name), set(ctx.accounts_by_id)
    else:
        from .database import Account, Tag
        tags = {n for (n,) in db.session.query(Tag.name)}
        accounts = {i for (i,) in db.session.query(Account.id)}
    return _Known(tags=tags, groups=groups, channels=channels, accounts=accounts,
                  categories=categories)


def gone_values(state, known: _Known) -> dict:
    """{dimension key: set of values} the search names that no longer exist - the one
    spelling of "gone", read by missing_names() for the sentence and by the rule page to mark
    each value where it is listed."""
    named = _named(state)
    return {
        'tag': {n for n in named['tag'] if n not in known.tags},
        'group': {n for n in named['group'] if n not in known.groups},
        'cat': {n for n in named['cat'] if n not in known.categories},
        'chan': {v for v in named['chan']
                 if not str(v).isdecimal() or int(v) not in known.channels},
        'acct': {v for v in named['acct']
                 if not str(v).isdecimal() or int(v) not in known.accounts},
    }


def missing_names(state, known: _Known) -> str:
    """'' when everything the search names still exists, else the sentence saying what is
    gone. A name that is gone matches nothing on the search page; in a rule that would be a
    rule quietly doing nothing, so it is reported instead (§3.2)."""
    gv = gone_values(state, known)
    gone = []
    gone += [f'the tag "{n}"' for n in sorted(gv['tag'])]
    gone += [f'the merged channel "{n}"' for n in sorted(gv['group'])]
    gone += [f'the category "{n}"' for n in sorted(gv['cat'])]
    gone += [f'channel #{v}' for v in sorted(gv['chan'])]
    gone += [f'account #{v}' for v in sorted(gv['acct'])]
    if not gone:
        return ''
    return f'Its search names {", ".join(gone)}, which no longer {plural(len(gone), "exists", "exist")}.'


def rules_naming(dimension: str) -> list:
    """[(rule name, {values})] for every rule whose search names something in `dimension`
    ('tag' or 'group'), included or excluded - what a delete confirm lists. One query; a rule
    whose spelling no longer parses names nothing it can be held to."""
    from .channel_search import SearchStateError
    out = []
    for name, params in db.session.query(AutoRule.name, AutoRule.search_params).order_by(
            AutoRule.name):
        try:
            values = _named(parse_search(params)).get(dimension, set())
        except SearchStateError:
            continue
        if values:
            out.append((name, values))
    return out


def rename_in_rules(dimension: str, old: str, new: str) -> int:
    """Rewrite every rule whose search names `old` in `dimension` ('tag' or 'group') to name
    `new`. Mutates without committing: the caller is the rename itself, and the rewrite lands
    in the rename's own commit (§3.2). Parsed and re-serialized, never string-replaced, and
    the rule's revision is NOT bumped - this is the user's own rename following through.

    Returns how many rules were rewritten."""
    from .channel_search import DimensionFilter, SearchStateError
    if old == new:
        return 0
    # The write lock before the read, for delete_rule()'s reason: rules read outside the
    # rename's transaction would be written back over an edit that committed in between (and
    # a rule deleted in between would fail the whole rename). A no-op UPDATE takes the lock;
    # what is read after it cannot change before this commit.
    db.session.execute(update(AutoRule).values(revision=AutoRule.revision)
                       .execution_options(synchronize_session=False))
    rewritten = 0
    for rule in AutoRule.query.populate_existing().all():
        try:
            state = parse_search(rule.search_params)
        except SearchStateError:
            continue   # already broken, and reported as such by every evaluation
        changed = False
        filters = []
        for f in state.filters:
            if f.key == dimension and (old in f.values or old in f.ex):
                f = DimensionFilter(f.key,
                                    tuple(new if v == old else v for v in f.values),
                                    tuple(new if v == old else v for v in f.ex))
                changed = True
            filters.append(f)
        if changed:
            rule.search_params = urlencode(
                replace(state, filters=tuple(filters)).to_params(explicit=True))
            rewritten += 1
    return rewritten


# ---------------------------------------------------------------------------
# Snapshots - plain values read once per run (see the module docstring)
# ---------------------------------------------------------------------------

@dataclass
class _Lib:
    """One recording in the library, as the existing and repeat checks read it."""
    id: int
    name: str
    status: str
    cancel_reason: str | None
    title_key: str
    episode_raw: str
    program_start: datetime | None
    program_stop: datetime | None
    channel_id: int | None
    group_id: int | None
    start: datetime
    stop: datetime
    rule_id: int | None
    title: str = ''


@dataclass
class _Row:
    """One ledger row of the rule being evaluated."""
    id: int | None
    title_key: str
    episode_key: str
    start: datetime
    stop: datetime
    action: str
    recording_id: int | None
    removed_status: str | None
    removed_cancel_reason: str | None
    channel_id: int | None
    group_id: int | None
    program_title: str | None
    detail: str | None = None
    # TheSportsDB's id of a game recorded from an event channel; None on a listing's row.
    sports_event_tsdb_id: int | None = None
    # Where that pick's start came from (auto_rules_sports.START_FROM_*).
    sports_start_from: str | None = None


@dataclass
class _Showing:
    """One row the rule's search returned, snapshotted before anything commits."""
    entry_id: int
    channel_id: int
    channel_name: str
    group_id: int | None
    group_name: str | None
    title: str
    sub_title: str
    title_key: str
    episode_raw: str
    start: datetime
    stop: datetime
    score: int
    # What `score` goes by (channel_groups.ranked_by()).
    ranked_by: str = RANKED_BY_SCORE
    # A group's showing of one game (game_sources()): the members that may carry it, those of
    # them whose guide shows it, and how many were left out because their own guide shows
    # something else then (sports_match.members_for_game(), dev/changelog/1690). None on every
    # other showing.
    members: frozenset | None = None
    carriers: frozenset | None = None
    other_members: int = 0
    # `channel_id` is another account's row of the listing's provider channel than the one
    # its listings stand on (_stand_off_kept_rows()), which the planner is told.
    stand_in: bool = False
    # A person set the channel to be tried last (channel_avoids.tried_last()); for a group, every
    # channel of it a recording could take. `place` is where that and its latest check put it
    # among a game's channels (_place_showings()), PLACE_USUAL on any other program's.
    last: bool = False
    place: int = 0
    # Its latest check measured another language than the wanted one (audio_language); for a
    # group, every channel of it a recording could take did.
    language: bool = False
    # `last` because it is like a channel a person marked for this game (app/channel_likeness.py),
    # not because it was set to be tried last.
    like: bool = False
    # A person kept this channel off the game its listing is of (_mark_kept_off()): after every
    # other channel, and used when there is no other.
    kept_off: bool = False
    # And another channel the rule's search found lists that game over this one's time: its name.
    game_elsewhere: str = ''


@dataclass
class _Program:
    """Every showing of one program at one moment (§3.3, §3.7). `showings[0]` is the one a
    recording is made from; the rest are the channels it was chosen over. For a game,
    `passed` is the single channels its league's recording quality passes over, which go
    after every other showing, `quality` that format in words and `measured` what each of them
    measured (_record_quality_first()). A recording never leaves its listing, so a listing whose
    every channel is passed over keeps them in their own order."""
    identity: tuple
    showings: list
    passed: frozenset = frozenset()
    quality: str = ''
    measured: dict = field(default_factory=dict)

    @property
    def lead(self):
        return self.showings[0]


@dataclass
class _Verdict:
    identity: tuple
    row_id: int | None
    action: str
    detail: str
    lead: _Showing
    sports_event_tsdb_id: int | None = None
    sports_start_from: str | None = None


@dataclass
class RuleOutcome:
    """What one evaluation did to one rule - the save route's summary (§4.1).

    Two kinds of trouble, kept apart because they mean opposite things to the person who
    saved the rule: `stopped` is a check that did not run at all (the rule is broken, or the
    check raised), `problems` names showings a check that DID run could not place or arm -
    alongside the ones it scheduled. `already` counts the programs an earlier check of this
    rule scheduled whose recordings will still happen, so a re-check of a rule whose matches
    are all spoken for does not read as "nothing matches". `retracked` counts the
    recordings this check moved to follow their program (§5)."""
    rule_id: int
    scheduled: int = 0
    skipped: dict = field(default_factory=dict)
    already: int = 0
    capped: int = 0
    retracked: int = 0
    problems: str = ''
    stopped: str = ''
    abandoned: bool = False
    guide_reach: datetime | None = None

    def payload(self):
        return {'rule_id': self.rule_id, 'scheduled': self.scheduled,
                'skipped': dict(self.skipped), 'already_scheduled': self.already,
                'retracked': self.retracked,
                'error': self.stopped or None, 'problems': self.problems or None,
                'abandoned': self.abandoned,
                'guide_reach': (self.guide_reach.strftime('%Y-%m-%dT%H:%M:%S')
                                if self.guide_reach else None)}


def _library(extra_ids) -> list:
    """Every recording that is spoken for, plus the ones the ledger names whatever their
    status - one query, columns only, never an ORM object (Recording joins three tables)."""
    clause = Recording.status.in_(_spoken_for())
    if extra_ids:
        clause = or_(clause, Recording.id.in_(sorted(extra_ids)))
    rows = db.session.query(
        Recording.id, Recording.name, Recording.status, Recording.cancel_reason,
        Recording.program_title, Recording.program_sub_title, Recording.program_start_time,
        Recording.program_stop_time, Recording.channel_id, Recording.group_id,
        Recording.start_time, Recording.stop_time, Recording.rule_id,
        Recording.gave_up_reason).filter(clause).all()
    return [_Lib(id=r.id, name=r.name, status=rule_status(r.status, r.gave_up_reason),
                 cancel_reason=r.cancel_reason,
                 title_key=title_key(r.program_title) if r.program_title else '',
                 episode_raw=title_key(r.program_sub_title),
                 program_start=r.program_start_time, program_stop=r.program_stop_time,
                 channel_id=r.channel_id, group_id=r.group_id, start=r.start_time,
                 stop=r.stop_time, rule_id=r.rule_id, title=r.program_title or '') for r in rows]


def _row_snapshot(m: RuleMatch) -> _Row:
    return _Row(id=m.id, title_key=m.title_key, episode_key=m.episode_key or '',
                start=m.program_start_time, stop=m.program_stop_time, action=m.action_taken,
                recording_id=m.recording_id, removed_status=m.removed_status,
                removed_cancel_reason=m.removed_cancel_reason, channel_id=m.channel_id,
                group_id=m.group_id, program_title=m.program_title, detail=m.detail,
                sports_event_tsdb_id=m.sports_event_tsdb_id, sports_start_from=m.sports_start_from)


# ---------------------------------------------------------------------------
# "The same program" (§3.3)
# ---------------------------------------------------------------------------

class _Slots:
    """{(title_key, start): non-empty episode keys} over this run's showings, the rule's
    ledger and the library. An empty episode is the same program as a non-empty one only
    when that one is the ONLY distinct episode at its title and start: six games under one
    series title at one moment are six programs, and an episode-less listing among them is a
    seventh rather than absorbing one of the six."""

    def __init__(self):
        self._eps = {}

    def add(self, tkey, start, episode):
        if tkey and start is not None and episode:
            self._eps.setdefault((tkey, start), set()).add(episode)

    def only_episode(self, tkey, start) -> str:
        eps = self._eps.get((tkey, start), ())
        return next(iter(eps)) if len(eps) == 1 else ''

    def identity(self, tkey, start, episode) -> tuple:
        return (tkey, episode or self.only_episode(tkey, start), start)


def _fate(row: _Row, lib_by_id) -> tuple:
    """(status, cancel_reason) of the recording a `scheduled` row made - read from the
    recording while it exists and from what detach_recording_references() stamped once it
    was deleted. (None, None) when neither is known."""
    if row.recording_id is not None:
        rec = lib_by_id.get(row.recording_id)
        return (rec.status, rec.cancel_reason) if rec is not None else (None, None)
    return row.removed_status, row.removed_cancel_reason


def _pick_is_spoken_for(row: _Row, lib_by_id) -> bool:
    """Does this pick make later airings of its program repeats (§3.4)? Yes while it is
    scheduled, recording or recorded, and when a person called it off - a cancellation sticks
    (R6). No when it FAILED, when a group change aborted it, or when its fate is unknown:
    every "no" here re-opens a replay, and an extra replay is the cheap failure."""
    status, reason = _fate(row, lib_by_id)
    if status is None:
        return False
    if status == REC_STATUS_ABORTED:
        return reason in _ABORTED_BY_A_PERSON
    if status == REC_STATUS_FAILED:
        return False
    if status in _spoken_for():
        return True
    log.error('Auto-record: ledger row %s names a recording in unknown status %r; not '
              'counted as a repeat', row.id, status)
    return False


def _pick_counts_for_limit(row: _Row, lib_by_id) -> bool:
    """Is this pick one of the rule's "at most X within Y" (§3.5)? A pick that never started -
    deleted while SCHEDULED, or ABORTED before it began - frees its slot. A FAILED one keeps
    counting: the limit must never become a retry. An unknown fate does not count."""
    status, reason = _fate(row, lib_by_id)
    if status is None:
        return False
    if status == REC_STATUS_SCHEDULED:
        # Still scheduled counts; deleted while SCHEDULED is a pick that never started.
        return row.recording_id is not None
    if status == REC_STATUS_ABORTED:
        return reason not in _NEVER_STARTED
    if status == REC_STATUS_FAILED or status in _spoken_for():
        return True
    log.error('Auto-record: ledger row %s names a recording in unknown status %r; not '
              'counted toward the limit', row.id, status)
    return False


def _state_phrase(status: str) -> str:
    """How a skip's detail names a spoken-for recording's state - the only statuses the
    existing and repeat checks index."""
    from .channel_search_rows import REC_DONE, REC_LIVE
    if status == REC_STATUS_SCHEDULED:
        return 'scheduled'
    if status in REC_LIVE:
        return 'being recorded'
    if status in REC_DONE:
        return 'recorded'
    log.error('Auto-record: a skip names a recording in unexpected status %r', status)
    return status.lower()


def _aborted_by_group_change(row: _Row, lib_by_id) -> bool:
    status, reason = _fate(row, lib_by_id)
    return status == REC_STATUS_ABORTED and reason == CANCEL_GROUP_CHANGE


# ---------------------------------------------------------------------------
# Guide reach (§4.5)
# ---------------------------------------------------------------------------

@dataclass
class _Reach:
    # {source id starting or continuing a channel's guide: latest listing start or None}
    by_source: dict
    guide_wide: datetime | None


def _guide_reach() -> _Reach:
    """The latest listing start per EPG source that wins at least one channel, and across the
    whole guide - the latest single listing, because the question is how far a rule can
    schedule. Two index reads per source (epg_sources.latest_listing_start()). The pages'
    "guide reaches" asks where most channels end instead (epg_sources.source_reach())."""
    winning = [sid for (sid,) in db.session.query(ProviderChannel.epg_source_id).filter(
        ProviderChannel.epg_source_id.isnot(None)).distinct()]
    # And per source that continues one past its first source's end
    # (epg_sources.place_stretches()): a match is seen through its own channel's sources
    # (_reach_inputs()), so a short first source is short for every channel nothing continues.
    by_source = {sid: latest_listing_start(sid) for sid in set(winning) | filling_source_ids()}
    guide_wide = db.session.query(func.max(EPGEntry.start_time)).scalar()
    return _Reach(by_source=by_source, guide_wide=guide_wide)


def _rule_sources(rows, member_channels, channel_source) -> list:
    """[[source ids]] - one entry per ledger match, the sources that match can be seen
    through: a channel match its channel's sources (the one its guide starts with and the
    ones that continue it), a group match any of its members'."""
    out = []
    for row in rows:
        if row.group_id is not None and member_channels.get(row.group_id):
            sids = {s for c in member_channels[row.group_id] for s in channel_source.get(c, ())}
        else:
            sids = set(channel_source.get(row.channel_id, ()))
        sids.discard(None)
        if sids:
            out.append(sorted(sids))
    return out


def _reach_for(sources, reach: _Reach):
    """(reach, empty) for one rule: the shortest reach among its matches, a group match
    reaching as far as its longest-reaching member. A rule with no matches yet uses the
    guide-wide figure. `empty` is True when something it depends on holds nothing."""
    if not sources:
        return reach.guide_wide, reach.guide_wide is None
    shortest, empty = None, False
    for sids in sources:
        values = [reach.by_source.get(s) for s in sids]
        known = [v for v in values if v is not None]
        best = max(known) if known else None
        if best is None:
            empty = True
            continue
        shortest = best if shortest is None else min(shortest, best)
    return shortest, empty


def _reach_inputs(rule_ids):
    """Everything the per-rule reach needs, read once: each distinct channel and group the
    rules' ledgers name, every such group's members and every channel's source.

    The whole retained ledger, not a recent window: a source a rule has drawn from keeps
    counting until a refresh makes it fresh again, however long ago the rule last matched
    on it. A window would let a drained source age out of the alert while it is still
    drained - exactly when a weekly rule needs it."""
    rows = db.session.query(RuleMatch.rule_id, RuleMatch.channel_id, RuleMatch.group_id).filter(
        RuleMatch.rule_id.in_(sorted(rule_ids))).distinct().all() if rule_ids else []
    by_rule = {}
    for r in rows:
        by_rule.setdefault(r.rule_id, []).append(r)
    group_ids = {r.group_id for r in rows if r.group_id is not None}
    member_channels = {}
    if group_ids:
        from .database import ChannelGroupMember
        for gid, cid in db.session.query(ChannelGroupMember.group_id,
                                         ChannelGroupMember.channel_id).filter(
                ChannelGroupMember.group_id.in_(sorted(group_ids)),
                ChannelGroupMember.channel_id.isnot(None)):
            member_channels.setdefault(gid, []).append(cid)
    channel_ids = {r.channel_id for r in rows if r.channel_id is not None}
    for cids in member_channels.values():
        channel_ids.update(cids)
    channel_source = {}
    if channel_ids:
        # A guide is its provider channel's (dev/changelog/2039): each row answers with the
        # sources of the channel it carries.
        stream_of = of_rows(channel_ids)
        streams = sorted(set(stream_of.values()))
        filled = filling_sources(streams)
        first_of = {}
        for chunk in chunked(streams, 900):
            first_of.update(db.session.query(ProviderChannel.id, ProviderChannel.epg_source_id)
                            .filter(ProviderChannel.id.in_(chunk)))
        channel_source = {cid: [first_of.get(pc_id)] + filled.get(pc_id, [])
                          for cid, pc_id in stream_of.items()}
    return by_rule, member_channels, channel_source


def refresh_guide_alert(now=None, reach=None):
    """Raise or clear AUTO_RULES_GUIDE_SHORT across every enabled rule (§6). Run by every
    evaluation, including one that finds no enabled rule, and by pause and delete. `reach`
    is the run's own reading when it has one."""
    from .alerts import AUTO_RULES_GUIDE_SHORT, dismiss_open_alerts
    from .tz_utils import format_local
    now = now or datetime.utcnow()
    enabled = [rid for (rid,) in db.session.query(AutoRule.id).filter(AutoRule.enabled.is_(True))]
    source = 'auto-rules:guide-reach'
    if not enabled:
        dismiss_open_alerts(AUTO_RULES_GUIDE_SHORT, source)
        return None
    reach = reach or _guide_reach()
    by_rule, member_channels, channel_source = _reach_inputs(enabled)
    short = []
    if reach.guide_wide is None:
        short.append('The guide holds no listings at all.')
    elif reach.guide_wide - now < GUIDE_REACH_MIN:
        short.append(f'The guide only reaches {format_local(reach.guide_wide)}.')
    names = {}
    if reach.by_source:
        from .database import EpgSource
        names = dict(db.session.query(EpgSource.id, EpgSource.name).filter(
            EpgSource.id.in_(sorted(reach.by_source))))
    # Judged per match, exactly as a rule's own reach is (_reach_for): a group match sees as
    # far as its longest-reaching member, since the group row has listings while any member
    # does. Checking every member's source on its own would raise this alert for a rule
    # whose page says the guide reaches days ahead.
    empty, short_reach = set(), {}
    for rid in enabled:
        for sids in _rule_sources(by_rule.get(rid, []), member_channels, channel_source):
            known = [(reach.by_source[s], s) for s in sids if reach.by_source.get(s)]
            if not known:
                empty.update(sids)
                continue
            value, sid = max(known)
            if value - now < GUIDE_REACH_MIN:
                short_reach[sid] = value
    for sid in sorted(empty):
        short.append(f'EPG source "{names.get(sid, f"#{sid}")}" holds no listings.')
    for sid, value in sorted(short_reach.items()):
        short.append(f'EPG source "{names.get(sid, f"#{sid}")}" only reaches '
                     f'{format_local(value)}.')
    if not short:
        dismiss_open_alerts(AUTO_RULES_GUIDE_SHORT, source)
        return None
    _raise_standing(AUTO_RULES_GUIDE_SHORT, source,
                    'The guide is too short for auto-record rules',
                    ' '.join(short) + ' Rules can only schedule what the guide lists, so they '
                    'will miss anything past that until the guide is refreshed. This clears '
                    'itself once every source a rule uses reaches a day ahead.')
    return None


def _raise_standing(alert_type, source, title, body):
    """Raise a standing alert once, keeping its body current while it stands. Unlike the
    sync alerts' helper (accounts._raise_or_resolve_standing_alert) this never re-dates or
    re-marks it unread: it is re-evaluated every hour, and a condition that has not changed
    must not resurface as news each time."""
    from .alerts import create_alert
    from .database import Alert

    @retry_on_locked()
    def _refresh():
        rows = Alert.query.filter_by(alert_type=alert_type, source=source,
                                     dismissed_at=None).all()
        for row in rows:
            if row.body != body:
                row.body = body
        db.session.commit()
        return bool(rows)

    if not _refresh():
        create_alert(alert_type, title=title, body=body, source=source)


def _clear_rule_alerts(rule_id):
    from .alerts import AUTO_RULE_BROKEN, AUTO_RULE_CAPPED, AUTO_RULE_GAME_UNLISTED, dismiss_open_alerts
    dismiss_open_alerts(AUTO_RULE_CAPPED, f'auto-rule:{rule_id}:cap')
    dismiss_open_alerts(AUTO_RULE_BROKEN, f'auto-rule:{rule_id}:broken')
    dismiss_open_alerts(AUTO_RULE_GAME_UNLISTED, f'auto-rule:{rule_id}:game')


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

@dataclass
class _Run:
    """What one run reads once and shares across its rules."""
    cfg: dict
    ctx: object
    known: _Known
    library: list
    lib_by_id: dict
    user_modified_recs: set
    default_cap: int
    tz: object
    h24: bool
    reach: '_Reach'
    # The games of the leagues the run's rules name (app/auto_rules_sports.py), or None when no
    # rule in the run names one - then nothing below reads TheSportsDB at all.
    games: object = None


def run_evaluation(trigger: str, rule_ids=None):
    """Evaluate the enabled rules (or just `rule_ids`), under an admission ticket (§4.2).

    Returns {rule id: RuleOutcome}, or the admission Refusal when something it yields to is
    running - the caller decides whether to queue (a queued or periodic run always does; a
    save says what it waits behind and queues). Must run inside an app context."""
    label = trigger if rule_ids is None else f'{trigger}: rule {", ".join(map(str, rule_ids))}'
    ticket = admission.try_start(admission.KIND_RULES, label)
    if not ticket.granted:
        return ticket
    try:
        return run_admitted(trigger, rule_ids)
    finally:
        admission.release(ticket)


def waiting_phrase(refusal) -> str:
    """'waiting for an account sync to finish' - what a held-back check is queued behind,
    named by the blocker's kind. Not the refusal's own sentence, which is a whole clause with
    an age in it that would be frozen into wherever this is shown."""
    return f'waiting for {admission.KIND_LABELS.get(refusal.blocked_by, "other work")} to finish'


def run_admitted(trigger, rule_ids=None):
    """run_evaluation() for a caller that already holds the KIND_RULES ticket - Run now on
    /jobs takes it in the request, so a refusal reaches the person who clicked."""
    return _run(trigger, rule_ids)


def _run(trigger, rule_ids):
    from .channel_search import SearchContext
    from .config import load_config
    from .tz_utils import get_display_tz, is_24h

    cfg = load_config()
    settings = cfg.get('auto_scheduling') or {}
    now = datetime.utcnow()
    if trigger == TRIGGER_SWEEP:
        keep = _setting_int(settings, 'history_keep_days', 0)
        pruned = prune_history(keep, now)
        if pruned:
            log.info('Auto-record: pruned %d history rows (older than %d days, or past the newest '
                     '%d skips of a rule)', pruned, keep, MAX_AIRED_SKIPS)
    reach = _guide_reach()
    query = db.session.query(AutoRule.id).filter(AutoRule.enabled.is_(True))
    if rule_ids is not None:
        query = query.filter(AutoRule.id.in_(list(rule_ids)))
    ids = [rid for (rid,) in query.order_by(AutoRule.id)]
    outcomes = {}
    if ids:
        # A rule records, so it folds only the groups that record (dev/changelog/2185).
        ctx = SearchContext.build(cfg).for_recording()
        states = []
        for (params,) in db.session.query(AutoRule.search_params).filter(
                AutoRule.id.in_(ids)):
            try:
                states.append(parse_search(params))
            except ValueError:
                continue
        ledger_rec_ids = {rid for (rid,) in db.session.query(RuleMatch.recording_id).filter(
            RuleMatch.rule_id.in_(ids), RuleMatch.recording_id.isnot(None))}
        library = _library(ledger_rec_ids)
        run = _Run(
            cfg=cfg, ctx=ctx, known=known_names(states, ctx), library=library,
            lib_by_id={rec.id: rec for rec in library},
            user_modified_recs={rid for (rid,) in db.session.query(RuleMatch.recording_id).filter(
                RuleMatch.action_taken == RULE_MATCH_USER_MODIFIED,
                RuleMatch.recording_id.isnot(None))},
            default_cap=default_cap(cfg),
            tz=get_display_tz(), h24=is_24h(), reach=reach,
            games=_load_games(ids, now))
        # Two passes, so every rule's retrack (§5) lands before any rule judges a showing as
        # new: a rule judged first would otherwise find a moved program unclaimed - the rule
        # that owns its recording has not followed it yet - and schedule it a second time.
        prepared = {}
        for rid in ids:
            revision = db.session.query(AutoRule.revision).filter(
                AutoRule.id == rid).scalar()
            prepared[rid] = _guarded(rid, revision, _prepare_rule, rid, run)
        for rid in ids:
            p = prepared[rid]
            outcomes[rid] = (_guarded(rid, p.revision, _judge_rule, p, run)
                             if isinstance(p, _Prepared) else p)
        # A rule schedules a game at its listing's times; its window then follows the time the
        # league goes by, in the same run (dev/changelog/1631).
        from .sports_follow import follow_guarded
        follow_guarded()
    refresh_guide_alert(now, reach)
    log.info('Auto-record rules evaluated (%s): %s', trigger,
             ', '.join(f'#{o.rule_id} scheduled {o.scheduled}'
                       + (f', moved {o.retracked}' if o.retracked else '')
                       for o in outcomes.values())
             or 'no enabled rule')
    return outcomes


def _load_games(rule_ids, now):
    """The GameIndex for the leagues these rules name, or None when none names one."""
    leagues = {lid for (lid,) in db.session.query(AutoRule.sports_league_id).filter(
        AutoRule.id.in_(list(rule_ids)), AutoRule.sports_league_id.isnot(None))}
    if not leagues:
        return None
    from sqlalchemy.exc import SQLAlchemyError
    from .auto_rules_sports import GameIndex
    try:
        return GameIndex.load(leagues, now)
    except SQLAlchemyError:
        # A rule naming a league then judges on the guide alone, as when TheSportsDB is down
        # (DESIGN-sports-data.md 10), rather than this read stopping every rule in the run.
        db.session.rollback()
        log.warning('Auto-record: TheSportsDB games could not be read; rules naming a league are '
                    'judged on the guide alone this run', exc_info=True)
        return None


def default_cap(cfg) -> int:
    """The cap a rule with no cap of its own runs under (§3.6) - read here and nowhere else,
    so a page that shows it can never show a different number from the one the engine uses."""
    return _setting_int(cfg.get('auto_scheduling') or {}, 'default_max_upcoming', 10)


def _setting_int(settings, key, fallback) -> int:
    """A whole-number auto_scheduling setting, or `fallback` (said in the log) when a
    hand-edited config.yaml holds something else."""
    raw = settings.get(key, fallback)
    try:
        return max(0, int(raw if raw is not None else fallback))
    except (TypeError, ValueError):
        log.warning('auto_scheduling.%s is %r, not a whole number - using %d', key, raw,
                    fallback)
        return fallback


def _refresh_context(run):
    """Read the run-wide search context and names again - for when a rename or a delete
    committed since the run read them. Rare by construction, so its cost is never per rule."""
    from .channel_search import SearchContext
    run.ctx = SearchContext.build(run.cfg).for_recording()
    states = []
    for (params,) in db.session.query(AutoRule.search_params).filter(
            AutoRule.enabled.is_(True)):
        try:
            states.append(parse_search(params))
        except ValueError:
            continue
    run.known = known_names(states, run.ctx)


def _guarded(rule_id, revision, step, *args):
    """One pass over one rule, under its own catch: an exception rolls back, is logged naming
    the rule (which the log-error alert surfaces), lands in the rule's last_error, and the
    run moves on to the next rule (§4.3). `revision` is the one the rule had when its check
    began, so a failure is never stamped on a rule that changed since."""
    try:
        return step(*args)
    except Exception as exc:
        db.session.rollback()
        log.exception('Auto-record rule #%d could not be evaluated', rule_id)
        message = f'The last check stopped on an error: {describe_error(exc)}'

        # Claimed like every other write: a rule paused or edited while this check ran
        # must not wear the old revision's failure until it is next checked.
        @retry_on_locked()
        def _note_error():
            if not _claim_rule(rule_id, revision):
                db.session.rollback()
                return
            rule = db.session.get(AutoRule, rule_id)
            rule.last_evaluated_at = datetime.utcnow()
            rule.last_error = message
            rule.last_problems = None
            db.session.commit()

        try:
            _note_error()
        except Exception:
            db.session.rollback()
            log.exception('Auto-record rule #%d: could not record its error', rule_id)
        return RuleOutcome(rule_id=rule_id, stopped=message)


def _claim_rule(rule_id, revision) -> bool:
    """The re-check every write unit makes inside its own closure (§4.3), and the reason it
    is a write: a conditional no-op UPDATE of the rule's own row.

    A plain SELECT would not do. pysqlite runs SELECTs in autocommit, outside the write's
    transaction, so an edit, pause or delete committing between the check and the commit
    would go unseen and the stale write would land anyway. The UPDATE opens the write
    transaction and takes SQLite's write lock in the same statement, so nothing can commit
    under it until this unit does - and it never answers from the identity map the way
    session.get() does. False (the rule is gone, paused, or at another revision) leaves the
    caller to roll back and write nothing."""
    result = db.session.execute(
        update(AutoRule)
        .where(AutoRule.id == rule_id, AutoRule.revision == revision,
               AutoRule.enabled.is_(True))
        .values(revision=AutoRule.revision)
        .execution_options(synchronize_session=False))
    return result.rowcount == 1


def _abandon(rule_id, why) -> RuleOutcome:
    log.info('Auto-record rule #%d: abandoned this run - %s; the evaluation the change '
             'queued judges it afresh', rule_id, why)
    return RuleOutcome(rule_id=rule_id, abandoned=True)


def _mark_broken(rule_id, revision, message, now) -> RuleOutcome:
    from .alerts import AUTO_RULE_BROKEN, AUTO_RULE_CAPPED, dismiss_open_alerts

    @retry_on_locked()
    def _write():
        if not _claim_rule(rule_id, revision):
            db.session.rollback()
            return None
        rule = db.session.get(AutoRule, rule_id)
        rule.last_evaluated_at = now
        rule.last_error = message
        rule.last_problems = None
        name = rule.name
        db.session.commit()
        return name

    name = _write()
    if name is None:
        return _abandon(rule_id, 'it changed while it was being checked')
    log.warning('Auto-record rule #%d ("%s") cannot run: %s', rule_id, name, message)
    _raise_standing(AUTO_RULE_BROKEN, f'auto-rule:{rule_id}:broken',
                    f'Auto-record rule "{name}" cannot run',
                    f'{message} Nothing is scheduled by this rule until that is fixed. This '
                    'clears itself once the rule runs again, or when it is paused, edited or '
                    'deleted.')
    # A rule that cannot run is not judging showings, so it is not holding any at its cap.
    dismiss_open_alerts(AUTO_RULE_CAPPED, f'auto-rule:{rule_id}:cap')
    _unless_rule_moved(rule_id, revision)
    return RuleOutcome(rule_id=rule_id, stopped=message)


def _search_rule(state, run, capped=True):
    """(entries, group wins, read_to) for the rule's search, start order. `read_to` is None when
    every showing was read; when it matches more than MAX_SHOWINGS it is the start from which
    showings may be missing, and no entry starts at or after it unless all of them start then. `capped` False reads every page.
    Readiness is re-read before and after: a search that ran while an index it used stopped being
    ready is run again unindexed and never acted on (§4.2, R13)."""
    from .channel_search import search
    from .search_index import readiness_map

    cap = MAX_SHOWINGS if capped else None
    size = _READ_AT_ONCE if cap is None else min(_READ_AT_ONCE, cap)
    pages = None if cap is None else cap // size
    base = replace(state, sort='when', sort_desc=False, page_size=size, page=1,
                   facets=())
    while True:
        before = readiness_map()
        run.ctx.readiness = before
        entries, wins = [], {}
        page = 0
        while pages is None or page < pages:
            page += 1
            result = search(replace(base, page=page), run.ctx, want_counts=False,
                            want_facets=False)
            # One read per page for the rows the showings are shown on (dev/changelog/2039).
            shown_on = lead_rows({e.provider_channel_id for e in result.rows})
            entries += [_EntrySnap.of(e, shown_on[e.provider_channel_id].id)
                        for e in result.rows if e.provider_channel_id in shown_on]
            wins.update(result.airing_group_ids)
            if len(result.rows) < size:
                break
        read_to = None
        if cap is not None and len(result.rows) == size:
            probe = search(replace(base, page=pages * size + 1, page_size=1), run.ctx,
                           want_counts=False, want_facets=False)
            if probe.rows:
                # The last start read may be cut between two channels showing one program, which
                # would then be judged without the rest of its channels.
                read_to = result.rows[-1].start_time
                entries = [e for e in entries if e.start is None or e.start < read_to] or entries
        after = readiness_map()
        degraded = [k for k, (ready, _reason) in before.items()
                    if ready and not after.get(k, (False, ''))[0]]
        if degraded:
            log.info('Auto-record: a search index stopped being ready mid-search (%s); '
                     'searching again without it', ', '.join('+'.join(k) for k in degraded))
            continue
        return entries, wins, read_to


def channels_found(search_params: str, ctx) -> set:
    """The provider channels a rule's stored search finds a showing on now, whatever its
    settings would then pick: what a change that moves channels compares before and after
    (app/lineup_conversion.py). Raises SearchStateError for one that cannot be run."""
    run = SimpleNamespace(ctx=ctx)
    entries, _wins, _read_to = _search_rule(parse_search(search_params), run, capped=False)
    rows = {e.channel_id for e in entries}
    out = set()
    for chunk in chunked(sorted(rows), 900):
        out.update(pc for (pc,) in db.session.query(Channel.provider_channel_id).filter(
            Channel.id.in_(chunk)))
    return out


@dataclass
class _EntrySnap:
    id: int
    #: The channel ROW the showing is shown on, its provider channel's lead carrier: what a
    #: recording of it is scheduled on. The listing itself is the provider channel's.
    channel_id: int
    title: str
    sub_title: str
    start: datetime
    stop: datetime

    @classmethod
    def of(cls, e, channel_id):
        return cls(id=e.id, channel_id=channel_id, title=e.title or '',
                   sub_title=e.sub_title or '', start=e.start_time, stop=e.stop_time)


@dataclass
class _Prepared:
    """One rule after its first pass - searched, its episodes filled in and retracked - and
    waiting for the second pass to judge what it found (§4.3 steps 4-5)."""
    rule_id: int
    revision: int
    settings: '_RuleSettings'
    now: datetime
    rows: list
    showings: list
    slots: '_Slots'
    outcome: RuleOutcome
    problems: list
    moved: set
    state: object = None


def _prepare_rule(rule_id, run):
    """§4.3 steps 1-3 for one rule: a _Prepared, or the RuleOutcome of a rule that stops here
    (paused, broken, or changed under a write)."""
    from .channel_search import SearchStateError

    now = datetime.utcnow()
    # 1. Prepare (§4.3). populate_existing: get() would otherwise answer from the identity
    # map, and a rule edited since this session last read it would be judged as it was.
    rule = db.session.get(AutoRule, rule_id, populate_existing=True)
    if rule is None or not rule.enabled:
        return _abandon(rule_id, 'it was paused or deleted')
    revision = rule.revision
    settings = _RuleSettings.of(rule, run)
    try:
        state = parse_search(rule.search_params)
    except SearchStateError as exc:
        return _mark_broken(rule_id, revision, f'Its search can no longer be read: {exc}.', now)
    gone = missing_names(state, run.known)
    if gone:
        gone = missing_names(state, known_names([state]))
        if not gone:
            # A tag or group renamed since the run read them: the rule follows the rename,
            # so the run's own context is what is behind. Read it again.
            _refresh_context(run)
    if gone:
        return _mark_broken(rule_id, revision, gone, now)

    # 2. Search.
    try:
        try:
            entries, wins, read_to = _search_rule(state, run)
        except ObjectDeletedError:
            # A tag the run read was deleted under it (its own commits expire what it read,
            # and the next touch finds the row gone). Read again and judge the rule afresh -
            # a search naming the deleted tag is then broken in the ordinary way (§3.2).
            _refresh_context(run)
            gone = missing_names(state, run.known)
            if gone:
                return _mark_broken(rule_id, revision, gone, now)
            entries, wins, read_to = _search_rule(state, run)
    except SearchStateError as exc:
        return _mark_broken(rule_id, revision, f'Its search can no longer be run: {exc}.', now)
    showings = _showings([e for e in entries if e.start is not None and e.start > now], wins)
    kept = _mark_kept_off(showings)

    rows = [_row_snapshot(m) for m in
            RuleMatch.query.filter_by(rule_id=rule_id).populate_existing()]

    slots = _Slots()
    for s in showings:
        slots.add(s.title_key, s.start, s.episode_raw)
    for r in rows:
        slots.add(r.title_key, r.start, r.episode_key)
    for rec in run.library:
        slots.add(rec.title_key, rec.program_start, rec.episode_raw)

    fills = _episode_fills(rows, slots)
    if fills and not _fill_episodes(rule_id, revision, fills):
        return _abandon(rule_id, 'it changed while it was being checked')

    ledger = {(r.title_key, r.episode_key, r.start): r for r in rows}
    programs = _programs(showings, slots)
    outcome = RuleOutcome(rule_id=rule_id)

    # 3. Retrack (§5), before anything is judged as new, so a moved program's new start
    # already belongs to its row. The judge of the second pass is built from what it left.
    moved = set()
    problems = _retrack(rule_id, revision, rows, programs, ledger, slots, run, now, outcome,
                        moved)
    if problems is _CHANGED:
        return _abandon(rule_id, 'it changed while it was being checked')
    if read_to is not None:
        problems.insert(0, f'Its search matches more than {MAX_SHOWINGS:,} upcoming showings, so '
                           f'this check read only the soonest ones, up to {_local(read_to, run)}. '
                           'Later ones are read as they come closer.')
    # After the moves, which follow a recording already made wherever its channel's guide goes.
    from .auto_rules_sports import scope_of
    if scope_of(rule) is not None:
        showings = _without_left_off(programs, showings, ledger)
    # After that, since only a listing this rule may record stands in for one kept off its game.
    if any(s.kept_off for s in showings):
        _find_elsewhere(showings + _on_air_held(entries, wins, run, now), kept)
    return _Prepared(rule_id=rule_id, revision=revision, settings=settings, now=now, rows=rows,
                     showings=showings, slots=slots, outcome=outcome, problems=problems,
                     moved=moved, state=state)


def _showings(entries, wins) -> list:
    """The search's entries as _Showings: each on its channel, or on the group the search
    collapsed it into, with the channel's effective score. Two queries."""
    from .channel_avoids import tried_last
    from .channel_groups import effective_score, member_eager_options, ranked_by
    from .audio_language import other_ids
    from .channel_groups import recording_members
    from .channel_search_rows import label_group_id
    won_ids = sorted({gid for e in entries for gid in wins.get(e.id, ())})
    groups = ({g.id: g for g in ChannelGroup.query.options(*member_eager_options())
               .filter(ChannelGroup.id.in_(won_ids))} if won_ids else {})
    group_names = {gid: g.name for gid, g in groups.items()}
    group_last = {gid: _group_last(g) for gid, g in groups.items()}
    channel_rows = {c.id: c for c in db.session.query(
        Channel.id, Channel.name, Channel.account_id, Channel.category_name, Channel.health_score,
        Channel.manual_health_adjustment
    ).filter(in_ids(Channel.id, {e.channel_id for e in entries}))} if entries else {}
    could = {gid: [c.id for c in recording_members(g.memberships)] for gid, g in groups.items()}
    other = other_ids(set(channel_rows).union(*could.values()))
    group_other = {gid for gid, ids in could.items() if ids and other.issuperset(ids)}
    showings = []
    for e in entries:
        ch = channel_rows.get(e.channel_id)
        if ch is None:
            continue
        gid = label_group_id(wins[e.id], groups) if wins.get(e.id) else None
        showings.append(_Showing(
            entry_id=e.id, channel_id=e.channel_id, channel_name=ch.name, group_id=gid,
            group_name=group_names.get(gid), title=e.title, sub_title=e.sub_title,
            title_key=title_key(e.title), episode_raw=title_key(e.sub_title),
            start=e.start, stop=e.stop, score=effective_score(ch), ranked_by=ranked_by(ch),
            last=group_last.get(gid, False) if gid is not None else tried_last(ch),
            language=gid in group_other if gid is not None else ch.id in other))
    return showings


def _mark_kept_off(showings) -> dict:
    """Set `kept_off` on the showings whose listing a person's answer keeps off its game
    (channel_avoids.kept_off_listings()). A rule's search finds listings by their words, so
    without this it takes a channel Record and the output leave out. A merged channel's showing
    stands on one listing, which may be the kept-off channel's: it moves to another of its
    channels' listing of the same program, whose start is then told which game this is
    (recorder._pick_group_start()), and is kept off only when it has none. Returns the kept-off
    listings, for _find_elsewhere(). One query when no listing here is kept off, a fixed
    handful otherwise."""
    from .channel_avoids import kept_off_listings
    if not showings:
        return {}
    kept = kept_off_listings(min(s.start for s in showings), max(s.start for s in showings))
    if not kept:
        return kept
    stream_of = of_rows({s.channel_id for s in showings})
    marked = [s for s in showings if (stream_of.get(s.channel_id), s.start) in kept]
    for s in marked:
        s.kept_off = True
    grouped = [s for s in marked if s.group_id is not None]
    if grouped:
        _off_kept_member(grouped, kept)
    return kept


def _on_air_held(entries, wins, run, now) -> list:
    """The search's showings already on that a recording has: a game being recorded from its
    pregame listing is not recorded again from a kept-off channel's later one."""
    spoken = _spoken_for()
    held = {(r.title_key, r.program_start) for r in run.library if r.status in spoken}
    return _showings([e for e in entries if e.start is not None and e.start <= now
                      and (title_key(e.title), e.start) in held], wins)


def _find_elsewhere(showings, kept) -> None:
    """Fill `game_elsewhere` on the showings kept off their game: another showing here that is the
    same game under another title, which is a program of its own (_Judge._kept_off_elsewhere())."""
    from .sports_match import listing_games
    marked = [s for s in showings if s.kept_off]
    stream_of = of_rows({s.channel_id for s in showings})
    others = [s for s in showings if not s.kept_off and any(s.start < k.stop and s.stop > k.start for k in marked)]
    if not others:
        return
    games = listing_games({stream_of.get(s.channel_id) for s in others} - {None}, [s.start for s in others])
    for k in marked:
        mine = kept[(stream_of.get(k.channel_id), k.start)]
        k.game_elsewhere = next((s.group_name or s.channel_name for s in others if s.start < k.stop and s.stop > k.start
                                 and games.get((stream_of.get(s.channel_id), s.start)) in mine), '')


def _off_kept_member(grouped, kept) -> None:
    """Move each merged channel's showing off a kept-off channel's listing (_mark_kept_off())."""
    members = _group_member_ids(grouped, recording_only=True)
    ids = sorted({cid for found in members.values() for cid in found})
    rows, listed = {}, {}
    for chunk in chunked(ids, 500):
        rows.update({c.id: c for c in db.session.query(Channel.id, Channel.name, Channel.provider_channel_id)
                     .filter(Channel.id.in_(chunk))})
    for chunk in chunked(sorted({c.provider_channel_id for c in rows.values()} - {None}), 500):
        for e in EPGEntry.query.filter(EPGEntry.provider_channel_id.in_(chunk),
                                       EPGEntry.start_time >= min(s.start for s in grouped),
                                       EPGEntry.start_time <= max(s.start for s in grouped)).order_by(EPGEntry.id):
            listed.setdefault((e.provider_channel_id, e.start_time), []).append(e)
    for s in grouped:
        for cid in sorted(members.get(s.group_id, ())):
            key = (rows[cid].provider_channel_id, s.start) if cid in rows else None
            entry = next((e for e in listed.get(key, ()) if key not in kept and title_key(e.title) == s.title_key
                          and title_key(e.sub_title) == s.episode_raw), None)
            if entry is not None:
                s.entry_id, s.channel_id, s.channel_name = entry.id, cid, rows[cid].name
                s.title, s.sub_title, s.stop = entry.title or '', entry.sub_title or '', entry.stop_time
                s.kept_off = False
                break


def _stand_off_one_copies(showings) -> None:
    """_stand_off_kept_rows() for a rule that names no league, whose showings' games are not
    known yet: they are read for the rows a one-copy answer is about and no others. One query
    when there is none here."""
    from .channel_avoids import one_copy_channel_ids
    from .sports_match import listing_games
    asked = one_copy_channel_ids()
    mine = [s for s in showings if s.group_id is None and s.channel_id in asked]
    if not mine:
        return
    stream_of = of_rows({s.channel_id for s in mine})
    games = listing_games(set(stream_of.values()), [s.start for s in mine])
    _stand_off_kept_rows([(s, games.get((stream_of.get(s.channel_id), s.start))) for s in mine])


def _group_last(group, only=None) -> bool:
    """Whether every channel a recording could take from `group` (of those in `only`, when given)
    is set to be tried last. False for a group with none to take."""
    from .channel_avoids import tried_last
    from .channel_groups import recording_members
    rows = [c for c in recording_members(group.memberships) if only is None or c.id in only]
    return bool(rows) and all(tried_last(c) for c in rows)


def _without_left_off(programs, showings, ledger) -> list:
    """`showings` without those the switch leaves out, for a rule that names a league. A pick
    already scheduled keeps its showings: turning the switch off changes what is chosen from now
    on and never a recording already made (dev/changelog/2372)."""
    from .sports_match import left_off_channel_ids
    left = left_off_channel_ids({s.channel_id for s in showings})
    if not left:
        return showings
    kept = {id(s) for p in programs for s in p.showings
            if (row := ledger.get(p.identity)) is not None and row.action == RULE_MATCH_SCHEDULED}
    return [s for s in showings if id(s) in kept or s.channel_id not in left]


def _episode_fills(rows, slots) -> list:
    """The episode fill-in (§3.3): [(row id, episode)] for each empty-episode row whose slot
    now holds exactly one episode, unless another row of the rule already holds it there.
    The rows are updated in memory; the caller writes the list."""
    held = {(r.title_key, r.episode_key, r.start) for r in rows}
    fills = []
    for r in rows:
        if r.episode_key or r.sports_event_tsdb_id:
            continue
        only = slots.only_episode(r.title_key, r.start)
        if only and (r.title_key, only, r.start) not in held:
            fills.append((r.id, only))
            held.add((r.title_key, only, r.start))
            r.episode_key = only
    return fills


def _judge_rule(p, run) -> RuleOutcome:
    """§4.3 steps 4-5 for one prepared rule, after every rule in the run has retracked."""
    rule_id, revision, settings, now = p.rule_id, p.revision, p.settings, p.now
    outcome, placement_errors = p.outcome, p.problems

    # Since this rule's first pass, the run's other rules have made and moved recordings,
    # and an episode they carry can change which showings are the same program (§3.3). Read
    # them into the slots, fill in and group again, so this rule is judged exactly as it
    # would be had it run after them in one pass.
    for rec in run.library:
        p.slots.add(rec.title_key, rec.program_start, rec.episode_raw)
    fills = _episode_fills(p.rows, p.slots)
    if fills and not _fill_episodes(rule_id, revision, fills):
        return _abandon(rule_id, 'it changed while it was being checked')
    ledger = {(r.title_key, r.episode_key, r.start): r for r in p.rows}
    programs = _programs(p.showings, p.slots)
    judge = _Judge(rule_id, settings, p.rows, run, p.slots, now)
    programs = judge.games_first(programs)
    verdicts = []
    # Games recorded from event channels join the listings in start order (§4.3), so tonight's
    # game is not capped behind next week's listings (dev/changelog/1491).
    items = _merge_events(programs, judge.followers,
                          _event_candidates(p, run, judge, ledger, outcome, placement_errors))

    # 4. Judge, plan and create, one program at a time in start order.
    for program, pick, event_row in items:
        row = event_row if pick is not None else ledger.get(program.identity)
        if row is not None:
            if row.action == RULE_MATCH_SCHEDULED:
                if not _aborted_by_group_change(row, run.lib_by_id):
                    # Counted only while its recording will still happen: a pick the user
                    # cancelled stays decided (R6) but is not "already scheduled". One this
                    # check just moved is counted as moved instead, never as both.
                    if (row.recording_id is not None and row.id not in p.moved
                            and _fate(row, run.lib_by_id)[0] in _spoken_for()):
                        outcome.already += 1
                    continue
            elif row.action == RULE_MATCH_USER_MODIFIED:
                continue
            elif row.action in RULE_MATCH_SKIPS:
                pass
            else:
                log.error('Auto-record rule #%d: ledger row %s has unknown action %r; left '
                          'alone', rule_id, row.id, row.action)
                continue
        action, detail = judge.verdict(program)
        if action is not None:
            outcome.skipped[action] = outcome.skipped.get(action, 0) + 1
            if action == RULE_MATCH_SKIPPED_CAP:
                outcome.capped += 1
            # A verdict that stands but whose reason changed is rewritten too: a covered listing
            # must not keep naming a recording that was since cancelled (dev/changelog/1490).
            if row is None or row.action != action or row.detail != detail:
                verdicts.append(_Verdict(program.identity, row.id if row else None,
                                         action, detail, program.lead,
                                         sports_event_tsdb_id=pick.game.tsdb_id if pick else None,
                                         sports_start_from=pick.source if pick else None))
            continue
        result = _schedule(rule_id, revision, program, row, settings, run, judge, event=pick)
        if result is _CHANGED:
            return _abandon(rule_id, 'it changed while it was being checked')
        made, problem = result
        if problem:
            placement_errors.append(problem)
        if made is not None:
            outcome.scheduled += 1
            ledger[program.identity] = made

    if verdicts and not _write_verdicts(rule_id, revision, verdicts):
        return _abandon(rule_id, 'it changed while it was being checked')

    # 5. Record.
    reach = _guide_reach_for_rule(rule_id, now, run.reach)
    outcome.guide_reach = reach
    outcome.problems = ' '.join(placement_errors)
    if not _finish(rule_id, revision, now, reach, outcome.problems or None):
        return _abandon(rule_id, 'it changed while it was being checked')
    _rule_alerts_after_run(rule_id, revision, outcome, settings)
    _game_alert_after_run(rule_id, revision, settings, judge, now, p.state)
    return outcome


@dataclass
class _RuleSettings:
    name: str
    skip_repeats: bool
    limit_count: int | None
    limit_window: timedelta | None
    cap: int
    profile_id: int | None
    # What the rule is about from Sports (auto_rules_sports.Scope), or None.
    scope: object = None

    @classmethod
    def of(cls, rule, run):
        limit = None
        if rule.limit_count and rule.limit_window_hours:
            limit = timedelta(hours=rule.limit_window_hours)
        cap = rule.max_upcoming if rule.max_upcoming is not None else run.default_cap
        from .auto_rules_sports import scope_of
        return cls(name=rule.name, skip_repeats=bool(rule.skip_repeats),
                   limit_count=rule.limit_count if limit else None, limit_window=limit,
                   cap=max(0, int(cap or 0)), profile_id=rule.profile_id,
                   scope=scope_of(rule) if run.games is not None else None)

    def profile_choice(self, rule_id):
        """What the planner is handed: 'default' (each showing's own) or the profile, read
        at the moment of planning. Never a run-wide object: every commit expires it, and a
        profile deleted since would raise on the next touch. A profile that is gone means
        what a deleted profile means everywhere (§8) - each showing's default; its unlink is
        what is committing."""
        if self.profile_id is None:
            return 'default'
        profile = db.session.get(RecordingProfile, self.profile_id)
        if profile is None:
            log.info('Auto-record rule #%d: its recording profile #%d is gone; each showing\'s '
                     'default profile is used', rule_id, self.profile_id)
            return 'default'
        return profile


def _local(dt, run) -> str:
    """A moment as every sentence this engine writes names it, in the display timezone read
    once for the run."""
    from .tz_utils import format_local
    return format_local(dt, 'day_datetime', tz=run.tz, h24=run.h24)


def _programs(showings, slots) -> list:
    """Showings grouped into programs, in start order. Within one program the order is §3.7's
    simulcast order - a group row before a single channel, then the healthier channel, one in
    another language than the wanted one after those, one a person set to be tried last after them
    and one a person kept off the game after them all - so the first is the one a recording is made from and the rest end at its ledger row."""
    by_identity = {}
    for s in showings:
        by_identity.setdefault(slots.identity(s.title_key, s.start, s.episode_raw), []).append(s)
    programs = []
    for identity, group in by_identity.items():
        group.sort(key=lambda s: (s.kept_off, s.last, s.language, 0 if s.group_id is not None else 1, -s.score, s.entry_id))
        programs.append(_Program(identity=identity, showings=group))
    programs.sort(key=lambda p: (p.lead.start, p.identity[0], p.identity[1], p.lead.entry_id))
    return programs


class _LibIndex:
    """The library's spoken-for recordings, indexed the ways the existing and repeat checks
    read them. One definition for step 4's judge and for retrack's "is this target already
    recorded" (§5), so the two can never disagree about what counts as recorded."""

    def __init__(self, slots, recs=()):
        self.slots = slots
        self.spoken = set(_spoken_for())
        self.by_identity = {}
        self.by_title_episode = {}
        self.by_channel = {}
        self.by_group = {}
        for rec in recs:
            self.add(rec)

    def add(self, rec) -> bool:
        """Index `rec` if it is spoken for; True when it was."""
        if rec.status not in self.spoken:
            return False
        if rec.title_key and rec.program_start is not None:
            ident = self.slots.identity(rec.title_key, rec.program_start, rec.episode_raw)
            self.by_identity.setdefault(ident, []).append(rec)
            if ident[1]:
                self.by_title_episode.setdefault(ident[:2], []).append((ident[2], rec))
        if rec.channel_id is not None:
            self.by_channel.setdefault(rec.channel_id, []).append(rec)
        if rec.group_id is not None:
            self.by_group.setdefault(rec.group_id, []).append(rec)
        return True

    def same_program(self, identity):
        return self.by_identity.get(identity, ())

    def covering_on(self, channel_id, group_id, start, stop):
        """Recordings on this channel, or on this group, whose window covers start-stop."""
        near = list(self.by_channel.get(channel_id, ()))
        if group_id is not None:
            near += self.by_group.get(group_id, ())
        for rec in near:
            if rec.start <= start and rec.stop >= stop:
                yield rec

    def covering(self, program):
        """(recording, showing) for every showing of `program` some recording on that
        showing's channel or group already covers whole."""
        for s in program.showings:
            for rec in self.covering_on(s.channel_id, s.group_id, s.start, s.stop):
                yield rec, s


class _Judge:
    """The checks of §4.3 step 4, over in-memory state extended by every recording this
    run commits - so each count includes what the run has already made, and no check queries."""

    def __init__(self, rule_id, settings, rows, run, slots, now):
        self.rule_id = rule_id
        self.settings = settings
        self.run = run
        self.slots = slots
        self.now = now
        self.index = _LibIndex(slots)
        self.scheduled_count = 0
        for rec in run.library:
            self._index(rec)
        # This rule's picks, for the repeat check's ledger half and for the limit.
        self.picks = [r for r in rows if r.action == RULE_MATCH_SCHEDULED]
        # {program identity: (Game, airing)} for a rule that names a league (games_first()).
        self.scope = settings.scope
        self.games = run.games if settings.scope is not None else None
        self.game_of = {}
        self.followers = set()
        # {game id: its listings, best first} (auto_rules_sports.ranked_programs()), for the
        # scheduled recording to say why its listing and channel (pick_reason()).
        self.ranked = {}

    def games_first(self, programs):
        """For a rule that names a league: each game's keeper - of its listings that are not a
        known replay, the one near the game's believed start, then the one most channels carry
        (auto_rules_sports.keepers()) - is judged before the game's other listings,
        so they find it scheduled and are covered by it (auto_rules_sports, dev/changelog/1490).
        Everything else keeps its start order, and so does a rule that names nothing."""
        if self.games is None:
            _stand_off_one_copies([s for p in programs for s in p.showings])
            return programs
        from .auto_rules_sports import ranked_programs
        for p in programs:
            self.game_of[p.identity] = self.games.program_game(p, self.scope)
        # Once each showing's game is known, and before anything is judged or planned on it.
        _stand_off_kept_rows([(s, self.game_of[p.identity][0].id) for p in programs
                              if self.game_of[p.identity][0] is not None for s in p.showings])
        _narrow_marked_groups([(s, self.game_of[p.identity][0].id) for p in programs
                               if self.game_of[p.identity][0] is not None for s in p.showings])
        _hold_like_marked([(s, self.game_of[p.identity][0].id) for p in programs
                           if self.game_of[p.identity][0] is not None for s in p.showings], self.run.cfg)
        _place_showings([p for p in programs if self.game_of[p.identity][0] is not None])
        self.ranked = ranked_programs(programs, self.game_of)
        # Each game's recording quality, applied where its channel is chosen, as Record does.
        league_of = {gid: g.league_id for p in programs
                     for g in (self.game_of[p.identity][0],) if g is not None for gid in (g.id,)}
        _record_quality_first([(league_of.get(gid), ranked) for gid, ranked in self.ranked.items()],
                              self.run.cfg)
        # keepers(): the first of each game's ranked listings.
        keep = {ranked[0].identity for ranked in self.ranked.values()}
        followers = {p.identity for p in programs
                     if p.identity not in keep and self.game_of[p.identity][0] is not None
                     and any(self.game_of.get(k, (None,))[0] is self.game_of[p.identity][0]
                             for k in keep)}
        self.followers = followers
        return ([p for p in programs if p.identity not in followers]
                + [p for p in programs if p.identity in followers])

    def why_picked(self, program, used, event=None):
        """The PickReason for a recording of a game this rule is about, or None for a listing of
        no game. A game's other listing, recorded as well as its keeper, says only why its channel."""
        if self.games is None:
            return None
        if event is not None:
            from .auto_rules_sports import named_order
            # From the one it is recorded from: the rule's Account filter left out any before it.
            named = named_order(self.games, event.game)
            named = named[next((i for i, n in enumerate(named) if n.channel_id == event.named.channel_id), 0):]
            return name_reason(named) if named else None
        game, _airing = self.game_of.get(program.identity, (None, None))
        if game is None:
            return None
        ranked = self.ranked.get(game.id) or []
        if ranked and ranked[0] is program:
            return pick_reason(game, program, ranked, used)
        channel, text, score, tied = channel_reason(program, used)
        return PickReason(channel_text=text, channel=channel, listing_channels=len(program.showings), score=score,
                          tied=tied)

    def note_created(self, program, holder, lead):
        """A recording this run made of a game is one the game's other listings, and its
        replays, are judged against - in this rule and in the rules the run judges after it."""
        if self.games is None:
            return
        from .auto_rules_sports import Held
        game, airing = self.game_of.get(program.identity, (None, None))
        if game is not None:
            self.games.held.setdefault(game.id, []).append(Held(
                recording_id=holder['recording_id'], airing=airing,
                where=lead.group_name or lead.channel_name, title=lead.title))

    def _index(self, rec):
        if (self.index.add(rec) and rec.rule_id == self.rule_id
                and rec.status == REC_STATUS_SCHEDULED):
            self.scheduled_count += 1

    def add_created(self, rec: _Lib, row: _Row):
        self.run.library.append(rec)
        self.run.lib_by_id[rec.id] = rec
        self._index(rec)
        self.picks.append(row)

    def _when(self, dt):
        return _local(dt, self.run)

    def verdict(self, program):
        """(action, detail) for a skip, or (None, None) when the program should be
        scheduled. Order matters: a repeat is judged before the limit, so the limit's one
        slot goes to the race rather than the replay (§3.5)."""
        for check in (self._kept_off_elsewhere, self._existing, self._same_game, self._replay, self._repeat, self._limit,
                      self._cap):
            found = check(program)
            if found is not None:
                return found
        return None, None

    def _kept_off_elsewhere(self, program):
        """A channel a person kept off a game is recorded only when nothing else has it."""
        lead = program.lead     # a kept-off showing leads only when every one is (_programs())
        if not lead.kept_off or not lead.game_elsewhere:
            return None
        return (RULE_MATCH_SKIPPED_EXISTING,
                f'You kept "{lead.group_name or lead.channel_name}" off this game, and "{lead.game_elsewhere}" '
                'lists it at the same time.')

    def _same_game(self, program):
        """One recording per game, for a rule that names a league (DESIGN-autoschedule.md §3.3's
        stated exception): a listing of a game a recording already covers - scheduled, recording,
        recorded, or this rule's pick a person cancelled (R6) - is not recorded again. Only while
        that recording's window covers this listing, at its own times or at the times its league's
        answer to which time a game goes by gives it (dev/changelog/1630): a time nobody chose never
        costs a recording."""
        if self.games is None:
            return None
        from .auto_rules_sports import PREGAME_SLACK, covers
        game, _airing = self.game_of.get(program.identity, (None, None))
        if game is None:
            return None
        lead = program.lead
        # The listing at its own times, and at the times the league's answer gives it: a league
        # page's Record goes by that answer, so its recording of the game may start at TheSportsDB's
        # time rather than this listing's (dev/changelog/1630).
        from .auto_rules_sports import game_windows
        rule = self.games.rules.get(game.league_id)
        spans = [(lead.start, lead.stop)]
        if rule is not None and self.games.now is not None:
            spans += game_windows(game, lead.start, lead.stop, rule, self.games.now)
        for h in self.games.held.get(game.id, ()):
            rec = self.run.lib_by_id.get(h.recording_id)
            if rec is None or rec.status not in self.index.spoken:
                continue
            if any(covers(rec.start, rec.stop, a, b) for a, b in spans):
                where = f' on {h.where}' if h.where else ''
                return (RULE_MATCH_SKIPPED_EXISTING,
                        f'Same {self.games.one(game)}, covered by the recording of "{h.title or rec.name}"{where}, '
                        f'{self._when(rec.program_start or rec.start)}.')
        for row in self.picks:
            if row.recording_id is not None or not _pick_is_spoken_for(row, self.run.lib_by_id):
                continue
            picked, _a = self.games.row_game(row, self.scope)
            # The same airing, not a containing window: an event pick is given more time than a
            # listing, and a cancellation of either is of the game at that time. A pick 12 hours
            # off is another airing and cancels nothing here.
            if picked is game and abs(row.start - lead.start) <= PREGAME_SLACK:
                return (RULE_MATCH_SKIPPED_EXISTING,
                        f'Same {self.games.one(game)}: you cancelled this rule\'s recording of '
                        f'"{row.program_title or game.title}", {self._when(row.start)}, so it is not '
                        'recorded from another listing either.')
        return None

    def _replay(self, program):
        """Skip game replays: a listing TheSportsDB's matches call a replay is left out only while
        a first airing of the game is actually scheduled, recording or recorded. A failed first
        airing frees it, and an airing in doubt is never skipped (DESIGN-sports-data.md 10)."""
        if self.games is None or not self.scope.skip_replays:
            return None
        from .auto_rules_sports import first_airing_held
        game, airing = self.game_of.get(program.identity, (None, None))
        if game is None or airing != SPORTS_AIRING_REPLAY:
            return None
        h = first_airing_held(self.games.held.get(game.id, ()), self.index.spoken,
                              self.run.lib_by_id)
        if h is None:
            return None
        rec = self.run.lib_by_id[h.recording_id]
        return (RULE_MATCH_SKIPPED_REPLAY,
                f'The first airing, {self._when(rec.program_start or rec.start)}, is '
                f'{_state_phrase(rec.status)}.')

    def _existing(self, program):
        for rec in self.index.same_program(program.identity):
            return (RULE_MATCH_SKIPPED_EXISTING,
                    f'Already {_state_phrase(rec.status)} as "{rec.name}" '
                    f'(recording #{rec.id}).')
        for rec, s in self.index.covering(program):
            return (RULE_MATCH_SKIPPED_EXISTING,
                    f'Recording "{rec.name}" (#{rec.id}) on the same '
                    f'{"merged channel" if rec.group_id == s.group_id and s.group_id else "channel"}'
                    ' already covers its whole air time.')
        return None

    def _repeat(self, program):
        tkey, episode, start = program.identity
        if not self.settings.skip_repeats or not episode:
            return None
        for aired, rec in self.index.by_title_episode.get((tkey, episode), ()):
            if aired >= start or rec.id in self.run.user_modified_recs:
                continue
            return (RULE_MATCH_SKIPPED_REPEAT,
                    f'A repeat: the airing on {self._when(aired)} is already '
                    f'{_state_phrase(rec.status)} as "{rec.name}".')
        for row in self.picks:
            if (row.title_key == tkey and row.episode_key == episode and row.start < start
                    and _pick_is_spoken_for(row, self.run.lib_by_id)):
                return (RULE_MATCH_SKIPPED_REPEAT,
                        f'A repeat: this rule already picked the airing on '
                        f'{self._when(row.start)}.')
        return None

    def _limit(self, program):
        count, window = self.settings.limit_count, self.settings.limit_window
        if not count or window is None:
            return None
        t = program.identity[2]
        picks = [r.start for r in self.picks if _pick_counts_for_limit(r, self.run.lib_by_id)]
        for s in [p for p in picks if t - window < p <= t] + [t]:
            inside = sum(1 for p in picks if s <= p < s + window)
            if inside + 1 > count:
                hours = int(window.total_seconds() // 3600)
                return (RULE_MATCH_SKIPPED_LIMIT,
                        f'Over the rule\'s limit of {count} within {hours} hours: it already '
                        f'has {inside} {plural(inside, "pick")} in that window.')
        return None

    def _cap(self, program):
        cap = self.settings.cap
        if cap and self.scheduled_count >= cap:
            return (RULE_MATCH_SKIPPED_CAP,
                    f'The rule already has {self.scheduled_count} scheduled recordings, its '
                    f'cap. This is scheduled once one of them is over.')
        return None


_CHANGED = object()
#: How many of a simulcast's other channels a scheduled row's detail names before it counts.
_CHOSEN_OVER_NAMED = 5


def _schedule(rule_id, revision, program, row, settings, run, judge, event=None):
    """Plan and create one program's recording (§4.3 step 4.8-4.9, §4.4). Returns (the new
    ledger row's snapshot or None, a sentence for last_problems or ''), or _CHANGED when the
    rule moved underneath it. `event` is an auto_rules_sports.EventPick for a game read from an
    event channel's name, which has no listing to plan from (DESIGN-sports-data.md 10)."""
    from . import record_plan
    lead = program.lead
    when = judge._when(lead.start)
    # `used` is the showing the recording is made from: the lead, unless its account has no
    # connection in the window and another channel with the same listing does (seat_choice).
    used, choice = lead, None
    if event is not None:
        plan = record_plan._plan_event_schedule(lead.channel_id, lead.title, lead.start, lead.stop,
                                                settings.profile_choice(rule_id), run.cfg)
    else:
        choice = seat_choice(program, settings.profile_choice(rule_id), run.cfg)
        used, plan = choice.showing, choice.plan
    args = plan.get('_create')
    if plan['verdict'] == record_plan.BULK_SKIP or args is None:
        message = f'"{lead.title}" on {when} could not be placed: {plan.get("reason")}'
        log.warning('Auto-record rule #%d: %s - judged again next run', rule_id, message)
        return None, message
    # The planner reads the listing by id, and an EPG import that ran since the search (a sync
    # never yields to a rule check) deletes and re-inserts a source's listings - SQLite can
    # hand a deleted id to a different program. Recording whatever holds the id now while the
    # ledger names the judged program would mark the race done and record something else.
    if event is None and not _listing_is(args.get('entry'), used):
        message = (f'"{lead.title}" on {when} could not be placed: the guide changed while '
                   'it was being checked.')
        log.warning('Auto-record rule #%d: %s - judged again next run', rule_id, message)
        return None, message

    warnings = [w['message'] for w in plan.get('warnings', {}).values()
                if isinstance(w, dict) and w.get('message')]
    passed = [s for s, _why in choice.refused] if choice is not None else []
    # "Chosen over" is the simulcast order's word. Once that order was set aside for a
    # connection, the sentence about what was passed over is the whole account of it.
    chosen_over = ([] if passed else list(dict.fromkeys(
        s.group_name or s.channel_name for s in program.showings if s is not used)))
    where = (f'{used.group_name} (via {plan.get("member_name") or used.channel_name})'
             if args.get('group_id') else plan.get('channel_name') or used.channel_name)
    detail = (_event_detail(event, when, judge.games.one(event.game)) if event is not None
              else f'Scheduled on {where}.')
    picked = judge.why_picked(program, used, event)
    if picked is not None and picked.text:
        detail += ' ' + picked.text
    if choice is not None and (choice.refused or choice.kept is not None):
        detail += ' ' + choice.sentence()
    if used.kept_off:
        detail += (f' You kept "{used.group_name or used.channel_name}" off this game: it is used because nothing '
                   "else this rule's search found could carry it.")
    if chosen_over:
        # A simulcast on a big provider can be twenty feeds; name a few and count the rest.
        shown = ', '.join(chosen_over[:_CHOSEN_OVER_NAMED])
        rest = len(chosen_over) - _CHOSEN_OVER_NAMED
        detail += f' Chosen over {shown}{f" and {rest} more" if rest > 0 else ""}.'
    if warnings:
        detail += ' Scheduled with a warning: ' + ' '.join(warnings)
    holder = {}

    def link(rec):
        # The create path rolls back when this answers False.
        if not _claim_rule(rule_id, revision):
            return False
        rule = db.session.get(AutoRule, rule_id)
        rec.rule_id = rule_id
        add_recording_event(
            rec.id, RECORDING_RULE_SCHEDULED,
            detail=(f'Scheduled by auto-record rule "{rule.name}" for '
                    f'"{lead.title}{" - " + lead.sub_title if lead.sub_title else ""}" '
                    f'({when}). {detail}'),
            extra={'rule_id': rule_id, 'rule_name': rule.name,
                   'program_start': lead.start.strftime('%Y-%m-%dT%H:%M:%S'),
                   'chosen_over_channel_ids': [s.channel_id for s in program.showings
                                               if s is not used],
                   **({'moved_from_channel_id': lead.channel_id} if used is not lead else {}),
                   **({'passed_over_channel_ids': [s.channel_id for s in passed]} if passed else {}),
                   'warnings': sorted(plan.get('warnings', {})),
                   **({'sports_event_tsdb_id': event.game.tsdb_id, 'start_from': event.source}
                      if event is not None else {}),
                   **(picked.extra() if picked is not None else {})})
        m = db.session.get(RuleMatch, row.id) if row is not None and row.id else None
        if m is None:
            m = RuleMatch(rule_id=rule_id, title_key=program.identity[0],
                          episode_key=program.identity[1],
                          program_start_time=program.identity[2], created_at=datetime.utcnow())
            db.session.add(m)
        if event is not None:
            m.sports_event_tsdb_id = event.game.tsdb_id
            m.sports_start_from = event.source
            m.title_key, m.program_start_time = program.identity[0], program.identity[2]
        m.channel_id = rec.channel_id
        m.group_id = rec.group_id
        m.program_title = used.title
        m.program_sub_title = used.sub_title or None
        m.program_stop_time = used.stop
        m.action_taken = RULE_MATCH_SCHEDULED
        m.recording_id = rec.id
        m.removed_status = None
        m.removed_cancel_reason = None
        m.rec_start_time = rec.start_time
        m.rec_stop_time = rec.stop_time
        m.rec_name = rec.name
        m.detail = detail
        m.updated_at = datetime.utcnow()
        db.session.flush()
        holder.update(recording_id=rec.id, row_id=m.id, start=rec.start_time,
                      stop=rec.stop_time, name=rec.name, channel_id=rec.channel_id,
                      group_id=rec.group_id)
        return True

    try:
        rec = record_plan._create_scheduled_recording(run.cfg, **args, link=link)
    except Exception as exc:
        db.session.rollback()
        committed = holder.get('recording_id') is not None and db.session.query(
            Recording.id).filter(Recording.id == holder['recording_id'],
                                 Recording.rule_id == rule_id).scalar() is not None
        if not committed:
            log.exception('Auto-record rule #%d: could not create "%s" (%s)', rule_id,
                          lead.title, when)
            return None, f'"{lead.title}" on {when} could not be scheduled: {describe_error(exc)}'
        log.exception('Auto-record rule #%d: recording #%d was created but a step after its '
                      'commit failed; re-arming its start', rule_id, holder['recording_id'])
        judge.note_created(program, holder, used)
        return _snapshot_created(holder, program, used, judge), _rearm(rule_id, holder)
    if rec is None:
        return _CHANGED
    judge.note_created(program, holder, used)
    return _snapshot_created(holder, program, used, judge), ''


#: The plan warnings that say the planned channel's account has no connection for the
#: recording's window: every seat committed to another recording, or the account blocked.
NO_SEAT_WARNINGS = ('connection_limit_warning', 'account_block_warning')
#: How many channels of one listing are planned, the first choice among them, before the
#: recording stays on the first choice. Each is one planner pass.
MAX_SEAT_TRIES = 6


def _no_seat(plan):
    """The sentence saying this plan's channel has no connection in its window, or None."""
    warnings = plan.get('warnings') or {}
    for key in NO_SEAT_WARNINGS:
        if warnings.get(key):
            return warnings[key].get('message') or key
    return None


@dataclass
class SeatChoice:
    """Which showing of a program a recording is planned on. `refused` is every showing that
    was planned and not taken, the first choice first, each with why (no connection in the
    window, failing its health checks, or its listing gone); empty when the first choice had
    a connection. `untried` counts the candidates past MAX_SEAT_TRIES. `kept` is the first
    choice's no-connection sentence when the recording's profile, or the global setting, says
    not to move (app/seat_moves.py); `tier` is the health tier a moved-to channel came from."""
    showing: '_Showing'
    plan: dict
    lead: '_Showing'
    refused: list = field(default_factory=list)
    untried: int = 0
    kept: str | None = None
    tier: int | None = None

    @property
    def moved(self) -> bool:
        return self.showing is not self.lead

    def sentence(self) -> str:
        """What was passed over and why, for the ledger row and the recording's event."""
        from .fmt_utils import counted, join_labels
        from .seat_moves import TIER_WORDS
        if self.kept is not None:
            return ('Moving to another channel with this listing when the account is full is '
                    'turned off, so it stays on the first choice and waits for a connection.')
        by_why = {}
        for s, why in self.refused:
            by_why.setdefault(why, []).append(f'"{s.group_name or s.channel_name}"')
        said = ' '.join(f'{join_labels(names)}: {why}' for why, names in by_why.items())
        if self.moved:
            why = f' Chosen because {TIER_WORDS[self.tier]}.' if self.tier is not None else ''
            return ('Moved to the same listing on an account with a connection free in this '
                    f'window.{why} Passed over {said}')
        more = (f' {counted(self.untried, "more channel")} with this listing '
                f'{"was" if self.untried == 1 else "were"} not tried.' if self.untried else '')
        return ('No other channel with this listing could take it, so it stays on the first '
                f'choice and waits for a connection. Tried {said}{more}')


def seat_order(program, tiers=None) -> list:
    """`program`'s showings in the order they are tried: the lead, then one showing per channel
    group not yet named, a group sorting with the passed health tier since it picks its own
    member by health, then single channels by health tier (app/seat_moves.py: latest check
    passed, never checked, latest check failed), the simulcast order (3.7) within each. A channel a person
    set to be tried last goes after them all, and in a game so does everything _place_showings()
    set back. The one
    order for a recording moving off a full account (seat_choice()) and for a sports channel's
    play walking past a channel it cannot use (game_sources()). `tiers`, when handed a dict, is
    filled with the single channels' tiers. One query, and none for a program of one showing."""
    from .seat_moves import (PLACE_KEPT_OFF, PLACE_LANGUAGE, PLACE_LAST, PLACE_NO_PICTURE, PLACE_USUAL,
                             TIER_PASSED, health_tiers, place_of)
    lead, out, groups = program.lead, [], {program.lead.group_id} - {None}
    for s in program.showings[1:]:
        if s.group_id is not None:
            if s.group_id in groups:
                continue
            groups.add(s.group_id)
        out.append(s)
    found = health_tiers([s.channel_id for s in out if s.group_id is None]) if out else {}
    if tiers is not None:
        tiers.update(found)
    # Stable, so the simulcast order holds inside each tier. A channel the league's recording
    # quality passes over stays after the rest (_record_quality_first()).
    passed = getattr(program, 'passed', frozenset())

    def place(s):
        if s.kept_off:
            return PLACE_KEPT_OFF
        if s.group_id is not None:
            return (PLACE_NO_PICTURE if s.place == PLACE_NO_PICTURE else PLACE_LAST if s.last
                    else PLACE_LANGUAGE if s.language else PLACE_USUAL)
        return place_of(s.last, found[s.channel_id])

    out.sort(key=lambda s: (place(s), s.group_id is None and s.channel_id in passed,
                            TIER_PASSED if s.group_id is not None else found[s.channel_id]))
    return [lead] + out


def seat_choice(program, profile_choice, cfg) -> SeatChoice:
    """The showing of `program` to record from, with its plan. The lead, unless its plan says
    its account has no connection in the window (NO_SEAT_WARNINGS); then the program's other
    showings - the same listing by the program's identity, never another listing of the same
    game - are planned in turn, a channel group first, then single channels by health tier
    (app/seat_moves.py: latest check passed, never checked, latest check failed), the simulcast
    order (3.7) within each, and the first with a connection is taken. When every one tried is
    refused the lead stands, as a start that waits for a connection. When the lead's profile,
    or the global setting, says not to move off a full account, the lead stands and `kept`
    says so (dev/changelog/1611).

    Three kinds of showing are never taken. A single channel on the refused account itself:
    its plan reads clean only on the channel the overlapping recording is on, where the limit
    check sees a handoff, and taking it would cut that recording short. A channel on a
    failing streak: a connection does not outrank a feed the health checks say is down. And a
    second showing of a group already planned, which is the same resolver answer.

    One planner pass for a lead with a seat. The planner reads only (dev/changelog/1157)."""
    from .channel_groups import DEFAULT_FAILING_STREAK_THRESHOLD
    from . import record_plan
    from .seat_moves import PLACE_NO_PICTURE, move_allowed

    def plan_of(s):
        return record_plan._plan_bulk_schedule(
            [(s.entry_id, s.group_id)], profile_choice, cfg, skip_overlapped=False,
            rows={s.entry_id: s.channel_id} if s.stand_in else None)[0]

    lead = program.lead
    plan = plan_of(lead)
    why = _no_seat(plan) if plan.get('_create') is not None else None
    others = program.showings[1:]
    if why is None or not others:
        return SeatChoice(lead, plan, lead)
    profile_id = plan['_create'].get('profile_id')
    profile = db.session.get(RecordingProfile, profile_id) if profile_id is not None else None
    if not move_allowed(cfg, profile):
        return SeatChoice(lead, plan, lead, kept=why)
    planned_on = plan['_create']['channel_id']
    rows = {cid: (account_id, failures or 0) for cid, account_id, failures in db.session.query(
        Channel.id, Channel.account_id, Channel.consecutive_test_failures).filter(
        Channel.id.in_({s.channel_id for s in others} | {planned_on}))}
    full = rows.get(planned_on, (None, 0))[0]
    streak = cfg.get('channel_testing', {}).get('failing_streak_threshold',
                                                DEFAULT_FAILING_STREAK_THRESHOLD)
    tiers = {}
    candidates = [s for s in seat_order(program, tiers)[1:]
                  if s.group_id is not None or rows.get(s.channel_id, (None, 0))[0] != full]
    refused = [(lead, why)]
    # A game's own first choice is one only when no channel of it has a picture (_place_showings()).
    no_picture = lead.place != PLACE_NO_PICTURE
    for s in candidates[:MAX_SEAT_TRIES - 1]:
        alt = plan_of(s)
        args = alt.get('_create')
        if alt['verdict'] == record_plan.BULK_SKIP or args is None:
            refused.append((s, alt.get('reason') or 'It could not be planned.'))
        elif not _listing_is(args.get('entry'), s):
            refused.append((s, 'The guide changed while it was being checked.'))
        elif _no_seat(alt) is not None:
            refused.append((s, _no_seat(alt)))
        elif no_picture and s.place == PLACE_NO_PICTURE:
            refused.append((s, 'Its latest health check found no picture.'))
        elif (s.group_id is None and streak > 0
              and rows.get(s.channel_id, (None, 0))[1] >= streak):
            refused.append((s, 'It is failing its health checks.'))
        else:
            return SeatChoice(s, alt, lead, refused,
                              tier=None if s.group_id is not None else tiers[s.channel_id])
    return SeatChoice(lead, plan, lead, refused,
                      max(0, len(candidates) - (MAX_SEAT_TRIES - 1)))


def _event_detail(event, when, one) -> str:
    """Why an event-channel recording exists and what its start rests on, said on its ledger row
    and its RECORDING_RULE_SCHEDULED event (DESIGN-sports-data.md 10)."""
    from .auto_rules_sports import START_FROM_NAME, START_FROM_TSDB
    head = (f'Read from the channel name "{event.named.said_by}", not a guide listing: the guide '
            f'has no listing of this {one}.')
    if event.named.source_name:
        head += (f' Recorded from "{event.named.channel_name}", which is the same channel under another '
                 f'name that does not name the {one}.')
    if event.source == START_FROM_NAME:
        return f'{head} Start: {when}, the time its name gives.'
    if event.source == START_FROM_TSDB:
        return (f'{head} Start not confirmed: the name gives no time zone, so this is TheSportsDB\'s '
                f'time, {when}, which has matched your guide for this league. If TheSportsDB moves the {one} '
                f'before it starts, this recording moves with it. When the guide lists the {one}, a listing this '
                'recording does not cover is scheduled too.')
    raise ValueError(f'unknown event start source {event.source!r}')


def _event_program(pick):
    """An event pick as the judge reads a program: one showing, on the event channel, at the start
    the rule stands behind. Its identity is the game's title at that start, with no episode, so the
    repeat check never reads it and retrack never follows it."""
    return _Program(identity=(title_key(pick.game.title), '', pick.start), showings=[_event_showing(pick, pick.named)])


def _event_showing(pick, named):
    """One channel naming an event pick's game, as a showing at the pick's start and end."""
    from .seat_moves import TIER_LANGUAGE, TIER_NO_PICTURE, TIER_UNTESTED, place_of
    tier = (TIER_NO_PICTURE if named.no_picture else TIER_LANGUAGE if named.language else TIER_UNTESTED)
    return _Showing(entry_id=0, channel_id=named.channel_id, channel_name=named.channel_name,
                    group_id=None, group_name=None, title=pick.game.title, sub_title='',
                    title_key=title_key(pick.game.title), episode_raw='', start=pick.start, stop=pick.stop,
                    score=named.score, ranked_by=named.ranked_by, last=named.last, language=named.language, like=named.like,
                    place=place_of(named.last, tier))


def recordable_pick(games, game, state, ctx):
    """The event pick a rule would record `game` from, or None: one exists (auto_rules_sports.
    event_pick), and its channel and start pass the search's account, when, day and time filters.
    The channel is the first of those the Account filter keeps, so a better-placed one on another
    account never costs the rule the game.
    One question for the engine, the alert and the rule's page."""
    from .auto_rules_sports import event_pick
    from .channel_search import account_passes, start_passes
    pick, _why = event_pick(games, game, lambda n: account_passes(state, n.account_id))
    if pick is None or not start_passes(state, pick.start, ctx):
        return None
    return pick


# ---------------------------------------------------------------------------
# A league page's Record (DESIGN-sports-data.md 11, dev/changelog/1539)
# ---------------------------------------------------------------------------

#: What Record on a league page records for one game. Every value is named where it is read.
PICK_LIVE = 'live'          # the live listing a rule for the league would pick
PICK_REPLAY = 'replay'      # no live listing left, so the replay in the same order
PICK_EVENT = 'event'        # no listing at all: the event channel a rule would record from
PICK_NONE = 'none'          # nothing to record; `why` says which of the WHY_* it is

WHY_ENDED = 'ended'         # every listing has ended
WHY_UNSURE = 'unsure'       # listings ahead, none a strong enough match to pick for a person
WHY_NO_START = 'no_start'   # only an event channel names it, with no start to stand behind
WHY_LEFT_OFF = 'left_off'   # only channels "Use PPV, event and team channels" leaves out, and it is off
WHY_UNLISTED = 'unlisted'   # nothing in the guide or any channel's name
WHY_UNKNOWN = 'unknown'     # the game is not in the window a pick reads


@dataclass
class GamePick:
    """What a league page's Record records for one game: a showing (live or replay), an event
    channel's pick, or nothing and why. `channels` is how many showings the picked listing has,
    the number its order ranked on. `wider` is a listing on more channels that was passed over
    because it starts away from the game's believed start (auto_rules_sports.near_start()), or
    is near it with every channel set back (_place_showings()), for
    the dialog to say why it lost; None when the pick has the most channels."""
    kind: str
    game: object = None
    showing: '_Showing' = None
    program: '_Program' = None
    channels: int = 0
    airing: str = ''
    event: object = None
    why: str = ''
    wider: '_Program' = None
    # For WHY_NO_START, event_pick()'s own sentence: which start is missing and why.
    said: str = ''


#: A league page keeps a game all its day (sports_view), so its pick reads back that far.
PICK_LOOKBACK = timedelta(days=1)


def game_pick(event_id, now=None, cfg=None):
    """The GamePick for one stored event, or None when it is not stored: game_sources()'s pick."""
    found = game_sources(event_id, now, cfg)
    return None if found is None else found.pick



def _record_quality_first(games, cfg) -> None:
    """Apply each game's recording quality where its channel is chosen (dev/changelog/2186):
    `games` is [(league id, [the game's programs])]. Over every channel the game's programs
    carry - its single channels and its groups' members, as a play judges them
    (output_feed._sports_member()) - the league's recording quality lands on a format
    (game_quality.judge(), the judge the play uses), and the single channels measured in another
    are moved after every other showing of their program that stands where they do
    (_place_showings()), in place, so its lead is where a recording starts. A group keeps choosing by its own format setting; a channel never checked is
    never passed over; when every channel measured another format nothing is (the override).
    A fixed handful of queries, none when no league filters."""
    from .database import SportsLeague
    from .game_quality import Choice, judge, load_window
    from .sports_times import SIDE_RECORD, Rules
    from .test_lookup import latest_tests_by_channel
    games = [(lid, programs) for lid, programs in games
             if lid is not None and sum(len(p.showings) for p in programs) > 1]
    if not games:
        return
    rules = Rules(cfg)
    tsdb = dict(db.session.query(SportsLeague.id, SportsLeague.tsdb_id).filter(
        SportsLeague.id.in_(sorted({lid for lid, _p in games}))))
    choices = {}
    for lid, _programs in games:
        rule = rules.of(tsdb.get(lid))
        choices[lid] = Choice(SIDE_RECORD, rule.quality(SIDE_RECORD), rule.quality_format(SIDE_RECORD))
    games = [(lid, programs) for lid, programs in games if choices[lid].filters]
    if not games:
        return
    # A group is judged over the members a recording could take for the game: Recording on, and
    # carrying it where _mark_game_members() said which do. The game's list judges that same set
    # (game_check._list_verdicts()), so its passed-over words follow this order.
    members = _group_member_ids([s for _lid, programs in games for p in programs for s in p.showings],
                                recording_only=True)

    def of(s):
        found = members.get(s.group_id, set())
        return found & set(s.members) if s.members is not None else found

    ids = ({s.channel_id for _lid, programs in games for p in programs for s in p.showings
            if s.group_id is None} | {cid for found in members.values() for cid in found})
    channels = {}
    for chunk in chunked(sorted(ids), 500):
        channels.update({c.id: c for c in Channel.query.filter(Channel.id.in_(chunk))})
    latest = latest_tests_by_channel(sorted(channels))
    windows = {}
    for lid, programs in games:
        choice = choices[lid]
        if choice.quality not in windows:
            windows[choice.quality] = load_window(sorted(channels), choice, cfg)
        single_ids = [s.channel_id for p in programs for s in p.showings if s.group_id is None]
        member_ids = {cid for p in programs for s in p.showings if s.group_id is not None for cid in of(s)}
        everyone = [channels[cid] for cid in dict.fromkeys(single_ids + sorted(member_ids)) if cid in channels]
        verdict = judge(choice, everyone, latest, frozenset(member_ids), windows[choice.quality],
                        held=frozenset(s.channel_id for p in programs for s in p.showings
                                       if s.group_id is None and s.like))
        passed = verdict.passed_ids - member_ids
        if not passed:
            continue
        for p in programs:
            p.showings = sorted(p.showings, key=lambda s: (s.place, s.group_id is None and s.channel_id in passed))
            p.passed = frozenset(passed)
            p.quality = verdict.format_words()
            p.measured = {cid: verdict.measured_of.get(cid) for cid in passed}


def _narrow_marked_groups(showings) -> None:
    """_mark_game_members() for a rule's showings, [(showing, its game's id)], on the groups holding
    a channel a person set to be tried last: whether such a group goes last is asked of the
    channels carrying the game, as Record asks it. One query when no group holds one."""
    from .channel_avoids import LAST_ADJUSTMENT
    from .database import ChannelGroupMember
    grouped = [(s, gid) for s, gid in showings if s.group_id is not None]
    if not grouped:
        return
    marked = {gid for (gid,) in db.session.query(ChannelGroupMember.group_id).join(
        Channel, Channel.id == ChannelGroupMember.channel_id).filter(
        Channel.manual_health_adjustment == LAST_ADJUSTMENT).distinct()}
    by_game = {}
    for s, event_id in grouped:
        if s.group_id in marked:
            by_game.setdefault(event_id, []).append(s)
    for event_id, mine in by_game.items():
        _mark_game_members(mine, event_id, _group_member_ids(mine))


def _hold_like_marked(showings, cfg) -> None:
    """Set `last` on the showings of a game, `showings` being [(showing, its game's id)], whose
    channel is like one a person marked for that game (app/channel_likeness.py); a group's when every
    channel it could take is that or one to try last. One query while no game here has a mark."""
    from .channel_avoids import tried_last
    from .channel_likeness import like_marked
    members = _group_member_ids([s for s, _e in showings], recording_only=True)

    def could(s):
        found = members.get(s.group_id, set())
        return found if s.members is None else found & set(s.members)

    by_game = {}
    for s, event_id in showings:
        by_game.setdefault(event_id, set()).update({s.channel_id} if s.group_id is None else could(s))
    like = like_marked(by_game, cfg)
    if not like:
        return
    grouped = sorted({c for s, e in showings if e in like and s.group_id is not None for c in could(s)})
    last = {c.id for chunk in chunked(grouped, 500)
            for c in Channel.query.filter(Channel.id.in_(chunk)) if tried_last(c)}
    for s, event_id in showings:
        mine = like.get(event_id, frozenset())
        if s.group_id is None:
            held = s.channel_id in mine
        else:
            ids = could(s)
            held = bool(ids & mine) and ids <= mine | last
        if held:
            s.like, s.last = not s.last, True


def _place_showings(programs) -> None:
    """Set each showing of a game's `programs` its place (seat_moves.PLACE_*) and put each
    program's showings in that order, the order within a place kept: a channel whose latest check
    failed after the rest, one in another language than the wanted one between the two, one a person
    set to be tried last after those (dev/changelog/2388), one that sent no picture after those and one a person kept off the game after everything. A group picks its own channel by health, so it is set back only when every
    channel it could take is one to try last, or in another language, or none of them has a picture. The league's quality is applied inside a place
    (_record_quality_first()). One read of the latest checks."""
    from .seat_moves import (PLACE_KEPT_OFF, PLACE_LANGUAGE, PLACE_LAST, PLACE_NO_PICTURE, PLACE_USUAL,
                             TIER_LANGUAGE, TIER_NO_PICTURE, health_tiers, place_of)
    showings = [s for p in programs for s in p.showings]
    members = _group_member_ids(showings, recording_only=True)
    tiers = health_tiers({s.channel_id for s in showings if s.group_id is None}
                         | {cid for found in members.values() for cid in found})

    def group_place(s):
        could = [c for c in members.get(s.group_id, ()) if s.members is None or c in s.members]
        if could and all(tiers[c] == TIER_NO_PICTURE for c in could):
            return PLACE_NO_PICTURE
        s.language = bool(could) and all(tiers[c] == TIER_LANGUAGE for c in could)
        return PLACE_LAST if s.last else PLACE_LANGUAGE if s.language else PLACE_USUAL

    for s in showings:
        s.place = group_place(s) if s.group_id is not None else place_of(s.last, tiers[s.channel_id])
        if s.kept_off:
            s.place = PLACE_KEPT_OFF
    for p in programs:
        p.showings.sort(key=lambda s: s.place)


def _across_listings(game, ranked, replays=False) -> list:
    """Every showing of `game`'s `ranked` listings in the order to try them: each listing's own
    order (seat_order()), and over the listings near the game's believed start together, the
    channels set back by _place_showings() after the others. A listing away from that start
    trades places with none: its time is what is in doubt (dev/changelog/1625)."""
    from .auto_rules_sports import near_start
    near, far = [], []
    for p in ranked:
        (near if not replays and near_start(game, p.lead.start) else far).extend(seat_order(p))
    return sorted(near, key=lambda s: s.place) + far


def _group_member_ids(showings, recording_only=False) -> dict:
    """{group id: {member channel id}} for the groups among `showings`, only the members with
    Recording on when `recording_only`. One query per 500 groups, and none with no group."""
    from .database import ChannelGroupMember
    group_ids = sorted({s.group_id for s in showings if s.group_id is not None})
    members = {}
    for chunk in chunked(group_ids, 500):
        q = db.session.query(ChannelGroupMember.group_id, ChannelGroupMember.channel_id).filter(
            ChannelGroupMember.group_id.in_(chunk), ChannelGroupMember.channel_id.isnot(None))
        if recording_only:
            q = q.filter(ChannelGroupMember.recording_enabled.is_(True))
        for gid, cid in q:
            members.setdefault(gid, set()).add(cid)
    return members


def _held(showings, listings, members) -> list:
    """The showings that are one of `listings`, (channel id, guide start) pairs a play holds. A
    group's showing is the one member listing the search kept for it (the `grpdedup` collapse),
    which may be a member whose match is weak where another member's is strong, so a group counts
    when any member of it is one. `members` is _group_member_ids()."""
    return [s for s in showings if (s.channel_id, s.start) in listings
            or any((cid, s.start) in listings for cid in members.get(s.group_id, ()))]


def _stand_off_kept_rows(showings) -> None:
    """Stand each single-channel showing of a game, `showings` being [(showing, its game's
    id)], on a row a recording of it may be made from. A showing stands on its stream's lead row, and a "this copy only" answer may
    keep exactly that row off the game: another account's row of the same stream then takes
    its place (channel_avoids.stand_ins(), dev/changelog/2045), so Record, a rule and a sports
    channel's play all start from a row the person did not remove, and the seat is planned on
    the account that will carry it. With no other row the showing stays where it is. Called
    once the showings' game is known: a showing is matched to its game by its lead row. A
    group's showing is its group's to pick from (recorder._pick_group_start()). One read of
    the answers for all of them."""
    from .channel_avoids import stand_ins, tried_last
    from .channel_groups import effective_score, ranked_by
    singles = [(s, event_id) for s, event_id in showings if s.group_id is None]
    swaps = stand_ins((event_id, s.channel_id) for s, event_id in singles) if singles else {}
    for s, event_id in singles:
        row = swaps.get((event_id, s.channel_id))
        if row is not None:
            s.channel_id, s.channel_name, s.score = row.id, row.name, effective_score(row)
            s.stand_in, s.last, s.ranked_by = True, tried_last(row), ranked_by(row)


def _mark_game_members(showings, event_id, members):
    """Give each group showing of the game `event_id` the members that may carry it
    (sports_match.members_for_game()). A group of local stations shows each city's own game in a
    regional window, and the search's group collapse keeps the group because one member lists
    this game, so without this a play took the group's healthiest member whatever it showed
    (dev/changelog/1690). `members` is _group_member_ids(). Two queries, and the members' own."""
    from .channel_groups import member_eager_options
    from .sports_match import members_for_game
    recording = _group_member_ids(showings, recording_only=True)
    for s in showings:
        if s.group_id is None:
            continue
        # Judged over the members with Recording on, the ones a recording or a play could take
        # (dev/changelog/2187).
        found = members_for_game(members.get(s.group_id, ()), event_id, s.start, s.title_key,
                                 judged_ids=recording.get(s.group_id, ()))
        s.members, s.carriers, s.other_members = found.keep, found.carry, len(found.other)
    # A group is one to try last when every channel of it that could carry this game is.
    narrowed = [s for s in showings if s.group_id is not None and s.other_members]
    if narrowed:
        groups = {g.id: g for g in ChannelGroup.query.options(*member_eager_options()).filter(
            ChannelGroup.id.in_(sorted({s.group_id for s in narrowed})))}
        for s in narrowed:
            if s.group_id in groups:
                s.last = _group_last(groups[s.group_id], s.members)


@dataclass
class GameSources:
    """A game's pick and every showing it may be taken from, in the order to try them: the
    picked listing's showings first, in the order seat_choice() tries them (seat_order()), then
    the game's other listings in keepers' order, each the same way, with the channels that failed
    their latest check, then the ones a person set to be tried last, after the others over every
    listing near the game's start (_across_listings()). A recording never leaves its
    listing; a sports channel's play walks on past it when every showing of it fails. `why` is
    the PickReason for the first of them.

    `sources` carries the league's recording quality (_record_quality_first()): Record, a rule,
    the game's channel list, its check and a recording's failover read it. `play_sources` is the
    same walk before that, for a sports channel's play, which applies the league's IPTV output
    quality itself (output_feed._sports_member()); the two are one order when no channel is
    passed over, and `sources` when none is given."""
    pick: GamePick
    sources: list = field(default_factory=list)
    why: 'PickReason' = None
    play_sources: list = None

    def __post_init__(self):
        if self.play_sources is None:
            self.play_sources = self.sources


#: PickReason.listing: why this listing of the game, every value named in listing_reason().
LISTING_ONLY = 'only'        # the guide has one listing of it
LISTING_WIDEST = 'widest'    # the one most channels carry
LISTING_NEAR = 'near'        # at the game's believed start, with a wider one too far from it
LISTING_WORKS = 'works'      # at the start, with every channel of a wider one there set back
#: PickReason.channel: why this channel of the listing, every value named in channel_reason().
CHANNEL_ONLY = 'only'        # one channel has the listing
CHANNEL_GROUP = 'group'      # a channel group goes ahead of single channels
CHANNEL_HEALTH = 'health'    # the best health score, alone
CHANNEL_TIE = 'tie'          # several share the best score: the first read
CHANNEL_MOVED = 'moved'      # not the first choice: seat_choice() moved it, and says why itself
CHANNEL_NAME = 'name'        # no listing: a channel whose name names the game


@dataclass(frozen=True)
class PickReason:
    """Why a game is taken from one channel among those that carry it: a sentence for the
    recording's create event, and the same facts for its `extra` (dev/changelog/1661). Built from
    the order that made the pick (ranked_programs(), _programs(), named_order()), never a second
    ranking."""
    listing_text: str = ''
    channel_text: str = ''
    listing: str = ''
    channel: str = ''
    listing_channels: int = 0
    game_channels: int = 0
    score: int | None = None
    tied: int = 0

    @property
    def text(self) -> str:
        return f'{self.listing_text} {self.channel_text}'.strip()

    def moved(self) -> 'PickReason':
        """This reason for a recording seat_choice() moved off the first channel."""
        return replace(self, channel_text='', channel=CHANNEL_MOVED, score=None, tied=0)

    def extra(self) -> dict:
        out = {'listing': self.listing, 'channel': self.channel, 'listing_channels': self.listing_channels,
               'game_channels': self.game_channels, 'tied': self.tied}
        out = {k: v for k, v in out.items() if v}
        if self.score is not None:
            out['score'] = self.score
        return {'picked': out}


def listing_reason(game, program, same) -> tuple:
    """(LISTING_*, sentence) for `program`, the first of `same` - the game's listings it was ranked
    among, in ranked_programs()' order."""
    from .auto_rules_sports import near_start
    n, total = len(program.showings), sum(len(p.showings) for p in same)
    if len(same) == 1:
        return LISTING_ONLY, f'It is the only listing of it in your guide, on {counted(n, "channel")}.'
    widest = max(len(p.showings) for p in same)
    if n == widest:
        return LISTING_WIDEST, (f'Its listing is the one most channels carry: {n} of the {total} that list it, '
                                f'across {counted(len(same), "listing")}.')
    if near_start(game, program.lead.start):
        if any(len(p.showings) > n and near_start(game, p.lead.start) for p in same):
            return LISTING_WORKS, (f'Its listing is on {n} of the {total} channels that list it. Every channel of a '
                                   'listing on more of them failed its latest health check, is in another language, is '
                                   'one to be tried last or was kept off this game.')
        return LISTING_NEAR, (f'Its listing starts when ChannelBin believes it starts, on {n} of the {total} channels '
                              f'that list it. A listing on {widest} channels starts too far from that time.')
    raise ValueError('a picked listing that is neither the widest nor at the start')


def _unscored_words(used, level=()) -> str:
    """Where the number `used` was picked on comes from, when it is not a health score of its own,
    or when it ties with one that is not. `level` is every showing tied with it, itself included."""
    from .channel_groups import RANKED_BY_NEUTRAL, RANKED_BY_RECORD, UNSCORED_NEUTRAL
    if used.ranked_by == RANKED_BY_RECORD:
        return (' It has no health score of its own yet, so that number comes from how health checks of its '
                'category went on this provider.')
    if len(level) > 1 and used.score == UNSCORED_NEUTRAL and any(s.ranked_by == RANKED_BY_NEUTRAL for s in level):
        return (f' {UNSCORED_NEUTRAL} is what a channel with no health score yet counts as, so a health check would '
                'tell them apart.')
    return ''


def channel_reason(program, used) -> tuple:
    """(CHANNEL_*, sentence, score, tied) for `used`, the showing of `program` a recording is made
    from. The lead's reason is _programs()' order, inside the place _place_showings() gave it: a
    group, then health, then the first read."""
    n = len(program.showings)
    if n == 1:
        return CHANNEL_ONLY, 'It is the only channel with that listing.', None, 0
    if used is not program.lead:
        return CHANNEL_MOVED, '', None, 0
    if used.group_id is not None:
        # A group of local stations can show another game in some cities (dev/changelog/1690).
        one = used.other_members == 1
        left_out = (f' {used.other_members} of its channels {"shows" if one else "show"} something else at that '
                    f'time and {"is" if one else "are"} left out.' if used.other_members else '')
        return CHANNEL_GROUP, (f'Of the {n} channels with that listing, your merged channel "{used.group_name}" goes '
                               f'first, since a merged channel can switch channels if one fails.{left_out}'), None, 0
    from .seat_moves import PLACE_NO_PICTURE
    # Compared only with the channels standing where it does: the rest go after it whatever they score.
    level = [s for s in program.showings if s.place == used.place]
    back = n - len(level)
    no_picture = (', or sent no picture' if any(s.place == PLACE_NO_PICTURE for s in program.showings)
                  else '')
    language = (f"{' is' if back == 1 else ' are'} in another language,"
                if any(s.language and s.place > used.place for s in program.showings) else '')
    kept = (f"{' was' if back == 1 else ' were'} kept off this game by you,"
            if any(s.kept_off for s in program.showings) and not used.kept_off else '')
    alike = (f"{' is' if back == 1 else ' are'} like one you marked for this game,"
             if any(s.like and s.place > used.place for s in program.showings) else '')
    set_back = (f" {counted(back, 'other channel')}{language}{alike}{kept} failed the latest health check or "
                f"{'is' if back == 1 else 'are'} set to be tried last{no_picture}, and {'goes' if back == 1 else 'go'} after it."
                if back else '')
    if len(level) == 1:
        return CHANNEL_HEALTH, f'Of the {n} channels with that listing, this one goes first.{set_back}', used.score, 1
    # The league's recording quality goes before health (_record_quality_first()).
    passed = getattr(program, 'passed', frozenset())
    if used.channel_id in passed:
        # Every channel of the listing measured another format: they keep health order among
        # themselves, and the quality says nothing about this one's place.
        passed = frozenset()
    quality, among = '', f'Of the {len(level)} channels with that listing{" that go first" if back else ""}'
    if passed:
        k = sum(1 for s in level if s.group_id is None and s.channel_id in passed)
        among = (f"Of the {len(level) - k} channels with that listing not measured in another format than "
                 f"{program.quality}, the league's recording quality")
        quality = (f" {counted(k, 'other channel')} measured another format and "
                   f"{'goes' if k == 1 else 'go'} after it.")
    quality += set_back
    even = [s for s in level if s.group_id is None and s.score == used.score and s.channel_id not in passed]
    tied = len(even)
    if tied == 1:
        return CHANNEL_HEALTH, (f'{among}, this one has the best health score ({used.score}).'
                                f'{_unscored_words(used)}{quality}'
                                ), used.score, 1
    return CHANNEL_TIE, (f'{among}, {tied} share the best health score ({used.score}) and nothing else tells them '
                         f'apart, so this is the first of them ChannelBin read.{_unscored_words(used, even)}{quality}'
                         ), used.score, tied


def pick_reason(game, program, same, used=None) -> PickReason:
    """The PickReason for a recording of `game` made from `used` (the lead when None), a showing of
    `program`, which was ranked first among `same`."""
    used = used or program.lead
    listing, l_text = listing_reason(game, program, same)
    channel, c_text, score, tied = channel_reason(program, used)
    return PickReason(listing_text=l_text, channel_text=c_text, listing=listing, channel=channel,
                      listing_channels=len(program.showings), game_channels=sum(len(p.showings) for p in same),
                      score=score, tied=tied)


def name_reason(named: list) -> PickReason:
    """The PickReason for an event pick: `named` is named_order(), whose first is the pick's."""
    n, best = len(named), named[0]
    if n == 1:
        text = 'It is the only channel whose name mentions it.'
    else:
        zone = ('a name that gives a time zone goes first, then ' if best.start is not None
                and any(x.start is None for x in named) else '')
        back = sum(1 for x in named if x.last and not x.like and not x.no_picture)
        alike = sum(1 for x in named if x.like and not x.no_picture)
        other = sum(1 for x in named if x.language and not x.last and not x.no_picture)
        silent = sum(1 for x in named if x.no_picture)
        last = ''
        if best.like and alike < n:
            last = ' It is like one you marked for this game, but only its name gives a start for it.'
        elif best.last and back < n:
            last = ' You set it to be tried last, but only its name gives a start for it.'
        elif back and not best.last:
            last = (f" {counted(back, 'channel')} you set to be tried last {'goes' if back == 1 else 'go'} after "
                    f"the rest.")
        if alike and not best.last:
            last += (f" {counted(alike, 'channel')} like one you marked for this game {'goes' if alike == 1 else 'go'} "
                     'after the rest.')
        if other and not best.language and not best.last:
            last += (f" {counted(other, 'channel')} measured in another language {'goes' if other == 1 else 'go'} "
                     'after the ones in yours.')
        if silent and not best.no_picture:
            last += (f" {counted(silent, 'channel')} sent no picture at the latest health check and "
                     f"{'is' if silent == 1 else 'are'} not used.")
        text = (f'Of the {n} channels whose names mention it, this one is first: {zone}the best health score '
                f'({best.score}).{_unscored_words(best)}{last}')
    return PickReason(channel_text=text, channel=CHANNEL_NAME, game_channels=n, score=best.score)


def game_sources(event_id, now=None, cfg=None, listings=None, ended=False):
    """The one answer to "which channel does ChannelBin take this game from", for Record, for a
    rule's order and for a sports channel on the IPTV output (dev/changelog/1637), or None when
    the event is not stored. The same order a rule for its league would use, over the same
    search: the Programs search narrowed to the event (`f.event`), grouped into programs, and of
    the game's listings the keeper (auto_rules_sports.keepers()) - the live airing near the
    game's believed start, then the one most channels carry, then the earliest - and within it a
    channel group before a single channel, then health (_programs()). A channel whose latest check
    failed goes after the others, and one a person set to be tried last after those, within a
    listing and across the ones near that start (_place_showings(), dev/changelog/2388).

    Which listings count: those not yet over, else `listings`, a set of (channel id, listing
    start) a sports channel's play holds (sports_feed.NowPlaying.listings), ended ones
    included, since a game running long keeps its listing. With no live listing left, Record
    takes the same order over its replays, which a rule never records and a play never plays;
    with no listing at all, auto_rules_sports.name_pick(): Record takes its channel, and a sports
    channel's play walks every channel naming the game in the same order (dev/changelog/1643).

    `ended` asks as of a `now` in the past: the search then includes airings that have ended
    since, so "not yet over" is read at that moment. A health check of a game that is over
    reads its channels as of the game's start this way (game_check.event_walk()).

    Reads only: no seat, no admission ticket, no row, so a page can ask it for "now". The
    route that records re-asks this, never the page."""
    from .auto_rules_sports import GameIndex, Scope, event_pick, name_pick, named_order, ranked_programs
    from .channel_search import GRAIN_AIRINGS, DimensionFilter, SearchContext, SearchState, default_standing_for
    from .config import load_config
    from .database import SportsEvent
    from .sports_match import left_off_channel_ids
    now = now or datetime.utcnow()
    cfg = cfg or load_config()
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return None
    games = GameIndex.load([event.league_id], now, lookback=PICK_LOOKBACK)
    game = games.games.get(event.id)
    if game is None:
        return GameSources(GamePick(PICK_NONE, why=WHY_UNKNOWN))
    state = SearchState(grain=GRAIN_AIRINGS,
                        filters=(DimensionFilter('event', (str(event.tsdb_id),)),))
    if listings is not None or ended:
        state = replace(state, standing=default_standing_for(GRAIN_AIRINGS) | {'showpast'})
    # Uncapped: the event filter already narrows the search to one game's matched listings, so
    # its size is how many channels carry the game, never a search to be cut short.
    # A network game is on every local station (1,722 listings of one Sunday night game,
    # dev/changelog/1691).
    ctx = SearchContext.build(cfg).for_recording()
    entries, wins, _read_to = _search_rule(state, SimpleNamespace(ctx=ctx), capped=False)
    if listings is None:
        entries = [e for e in entries if e.stop is not None and e.stop > now]
    else:
        starts = {start for _channel, start in listings}
        entries = [e for e in entries if e.start in starts]
    showings = _showings(entries, wins)
    left = left_off_channel_ids({s.channel_id for s in showings})
    showings = [s for s in showings if s.channel_id not in left]
    members = _group_member_ids(showings)
    if listings is not None:
        showings = _held(showings, listings, members)
    _mark_game_members(showings, event.id, members)
    slots = _Slots()
    for s in showings:
        slots.add(s.title_key, s.start, s.episode_raw)
    # The person picked this event, a session or not (dev/changelog/1633).
    scope = Scope(league_id=event.league_id, sessions=True)
    games_of, mine = {}, []
    for p in _programs(showings, slots):
        found = games.program_game(p, scope)
        if found[0] is not None and found[0].id == game.id:
            games_of[p.identity] = found
            mine.append(p)
    _stand_off_kept_rows([(s, event.id) for p in mine for s in p.showings])
    _hold_like_marked([(s, event.id) for p in mine for s in p.showings], cfg)
    _place_showings(mine)
    for kind, replays in ((PICK_LIVE, False), (PICK_REPLAY, True)):
        if replays and listings is not None:
            break
        ranked = ranked_programs(mine, games_of, replays=replays).get(game.id)
        if ranked:
            play_sources = _across_listings(game, ranked, replays)
            _record_quality_first([(event.league_id, ranked)], cfg)
            program = ranked[0]
            same = [p for p in mine if (games_of[p.identity][1] == SPORTS_AIRING_REPLAY) == replays]
            widest = max(same, key=lambda p: (len(p.showings), -p.lead.start.timestamp()))
            pick = GamePick(kind, game=game, showing=program.lead, program=program,
                            channels=len(program.showings),
                            airing=games_of[program.identity][1],
                            wider=widest if len(widest.showings) > len(program.showings) else None)
            return GameSources(pick, _across_listings(game, ranked, replays),
                               why=pick_reason(game, program, ranked), play_sources=play_sources)
    if listings is not None:
        return GameSources(GamePick(PICK_NONE, game=game, why=WHY_UNSURE if game.id in games.listed
                                    else WHY_LEFT_OFF if games.only_left_off(game.id) else WHY_UNLISTED))
    if game.id in games.listed:
        return GameSources(GamePick(PICK_NONE, game=game, why=WHY_UNSURE if showings else WHY_ENDED))
    pick = name_pick(games, game)
    if pick is not None:
        if pick.stop <= now:
            return GameSources(GamePick(PICK_NONE, game=game, why=WHY_ENDED))
        # Record takes the pick's channel; a play walks on down every channel naming the game
        # (dev/changelog/1643).
        named = named_order(games, game)
        return GameSources(GamePick(PICK_EVENT, game=game, event=pick),
                           [_event_showing(pick, n) for n in named], why=name_reason(named),
                           # A play needs no start of the channel's own, so one to try last waits
                           # its turn even where Record has to start from it.
                           play_sources=[_event_showing(pick, n) for n in sorted(named, key=lambda n: (n.last, n.language))])
    if games.named_by.get(game.id):
        return GameSources(GamePick(PICK_NONE, game=game, why=WHY_NO_START, said=event_pick(games, game)[1]))
    return GameSources(GamePick(PICK_NONE, game=game, why=WHY_LEFT_OFF if games.only_left_off(game.id) else WHY_UNLISTED))


#: How far an event pick's start may now read from where its recording sits before the rule says
#: so: nothing here moves one (design 10). A recording made on TheSportsDB's time is moved by
#: sports_follow instead, after the check.
_EVENT_DRIFT = timedelta(minutes=5)


def _event_candidates(p, run, judge, ledger, outcome, problems) -> list:
    """Record from event channels (DESIGN-sports-data.md 10, dev/changelog/1491): [(program, pick,
    its ledger row or None)] for each game in the rule's own scope that the guide has no listing of
    at all, with a channel the rule would record it from (recordable_pick). A game the guide lists
    is the search's to decide, even when the search leaves it out. A game whose pick is still
    SCHEDULED is checked for a change instead; one a person edited is left alone."""
    if judge.scope is None or not judge.scope.event_channels:
        return []
    games, scope = judge.games, judge.scope
    rows = {r.sports_event_tsdb_id: r for r in p.rows if r.sports_event_tsdb_id}
    out = []
    for game in games.in_scope(scope):
        row = rows.get(game.tsdb_id)
        if row is not None:
            if row.action == RULE_MATCH_SCHEDULED:
                if _fate(row, judge.run.lib_by_id)[0] in _spoken_for():
                    outcome.already += 1
                note = _event_drift(row, game, games, judge, p.revision)
                if note:
                    problems.append(note)
                continue
            if row.action == RULE_MATCH_USER_MODIFIED:
                continue
            if row.action not in RULE_MATCH_SKIPS:
                log.error('Auto-record rule #%d: ledger row %s has unknown action %r; left alone',
                          p.rule_id, row.id, row.action)
                continue
        if game.id in games.listed:
            continue
        pick = recordable_pick(games, game, p.state, run.ctx)
        if pick is None or pick.stop <= p.now:
            continue
        program = _event_program(pick)
        held = ledger.get(program.identity)
        if held is not None and held.sports_event_tsdb_id != game.tsdb_id:
            # A listing of this game's title at this very start was judged before and decides it;
            # a second row on that anchor is one the ledger refuses (uq_rule_matches_anchor).
            continue
        judge.game_of[program.identity] = (game, SPORTS_AIRING_UNKNOWN)
        out.append((program, pick, row))
    return out


def _merge_events(programs, followers, events) -> list:
    """[(program, pick or None, event row or None)]: the listings in the judge's order with the event
    candidates placed by start among them. A game's followers stay last (games_first)."""
    lead = [p for p in programs if p.identity not in followers]
    tail = [p for p in programs if p.identity in followers]
    merged, events = [], sorted(events, key=lambda e: (e[0].lead.start, e[1].game.tsdb_id))
    for prog in lead:
        while events and events[0][0].lead.start < prog.lead.start:
            merged.append(events.pop(0))
        merged.append((prog, None, None))
    merged += events
    return merged + [(prog, None, None) for prog in tail]


def _event_drift(row, game, games, judge, revision) -> str:
    """A sentence when an event-channel pick still SCHEDULED may be missed: its channel no longer
    names the game, or the start it can now stand behind reads differently. The recording keeps its
    slot; the rule's last_problems says so every check, and the recording's own event says so once.
    '' when nothing changed, and for a start that differs on a pick made on TheSportsDB's time and
    still on it: that recording moves with TheSportsDB (sports_follow, dev/changelog/1660), and says
    so itself when it moves or when a person's times keep it."""
    from .auto_rules_sports import START_FROM_TSDB, event_pick
    if _fate(row, judge.run.lib_by_id)[0] != REC_STATUS_SCHEDULED:
        return ''
    title = row.program_title or game.title
    # A row standing in for a kept-off lead row names the game for both.
    names = ({n.channel_id for n in games.named_by.get(game.id, ())}
             | {n.stands_in_for for n in games.named_by.get(game.id, ())
                if n.stands_in_for is not None})
    # A channel the switch leaves out still names it, whichever account's row is recorded.
    off = games.named_left_off.get(game.id, ())
    if row.channel_id not in names and not (off and of_rows([row.channel_id]).get(row.channel_id) in off):
        reason = 'renamed'
        sentence = (f'"{title}", {judge._when(row.start)}: its event channel no longer names the {games.one(game)}, so '
                    'the recording may catch whatever the channel shows next. It keeps its slot; check '
                    'the channel, or record the game from another one.')
    else:
        pick, _why = event_pick(games, game)
        if pick is None or abs(pick.start - row.start) <= _EVENT_DRIFT:
            return ''
        if row.sports_start_from == START_FROM_TSDB and pick.source == START_FROM_TSDB:
            return ''
        reason = 'start'
        sentence = (f'"{title}": its start now reads {judge._when(pick.start)}, not '
                    f'{judge._when(row.start)}, where the recording sits. It keeps its slot; move it if '
                    f'the {games.one(game)} moved.')
    if sentence not in (row.detail or ''):
        _note_event_drift(row, sentence, reason, judge, revision)
    return sentence


def _note_event_drift(row, sentence, reason, judge, revision):
    @retry_on_locked()
    def _write():
        if not _claim_rule(judge.rule_id, revision):
            db.session.rollback()
            return
        m = db.session.get(RuleMatch, row.id)
        if m is None or m.recording_id is None:
            db.session.rollback()
            return
        m.detail = _append(m.detail or '', sentence)
        add_recording_event(m.recording_id, RECORDING_RULE_GAME_CHANGED, detail=sentence,
                            extra={'rule_id': judge.rule_id, 'reason': reason,
                                   'sports_event_tsdb_id': row.sports_event_tsdb_id})
        db.session.commit()
    _write()
    row.detail = _append(row.detail or '', sentence)


def _listing_is(entry, showing) -> bool:
    """Does the listing row read now still hold the program this showing judged? An import
    that ran since the search (a sync never yields to a rule check) deletes and re-inserts a
    source's listings, and SQLite can hand a deleted id to a different program."""
    return (entry is not None
            and entry.provider_channel_id == of_rows([showing.channel_id]).get(showing.channel_id)
            and entry.start_time == showing.start
            and title_key(entry.title) == showing.title_key
            and title_key(entry.sub_title) == showing.episode_raw)


def _rearm(rule_id, holder) -> str:
    """After a create committed and a later step raised: arm its start once more (it replaces
    any job already there). '' when that worked; otherwise the sentence the recording's event,
    the row's detail and last_problems all carry (§4.3)."""
    from flask import current_app
    from . import record_plan
    rid = holder['recording_id']
    try:
        record_plan.schedule_recording(current_app._get_current_object(), rid,
                                       holder['start'], holder['stop'])
        return ''
    except Exception:
        log.exception('Auto-record rule #%d: recording #%d start could not be armed', rule_id, rid)
    sentence = (f'Recording #{rid} ("{holder["name"]}") was scheduled but its start could not '
                'be armed, so it will not start on its own yet. ChannelBin tries again before it is due '
                'to start.')

    @retry_on_locked()
    def _note():
        add_recording_event(rid, RECORDING_START_NOT_ARMED, detail=sentence)
        m = db.session.get(RuleMatch, holder['row_id'])
        if m is not None:
            m.detail = f'{m.detail or ""} {sentence}'.strip()
        db.session.commit()

    _note()
    return sentence


def _snapshot_created(holder, program, lead, judge):
    rec = _Lib(id=holder['recording_id'], name=holder['name'], status=REC_STATUS_SCHEDULED,
               cancel_reason=None, title_key=program.identity[0],
               episode_raw=program.identity[1], program_start=lead.start,
               program_stop=lead.stop, channel_id=holder['channel_id'],
               group_id=holder['group_id'], start=holder['start'], stop=holder['stop'],
               rule_id=judge.rule_id, title=lead.title)
    row = _Row(id=holder['row_id'], title_key=program.identity[0],
               episode_key=program.identity[1], start=program.identity[2], stop=lead.stop,
               action=RULE_MATCH_SCHEDULED, recording_id=rec.id, removed_status=None,
               removed_cancel_reason=None, channel_id=rec.channel_id, group_id=rec.group_id,
               program_title=lead.title)
    judge.add_created(rec, row)
    return row


# ---------------------------------------------------------------------------
# Retrack (§5) - a program the guide moved
# ---------------------------------------------------------------------------

_FOLLOW_MOVED = 'moved'
_FOLLOW_LET_GO = 'let go'
_FOLLOW_ANCHOR = 'anchor'


def _retrack(rule_id, revision, rows, programs, ledger, slots, run, now, outcome, moved):
    """Follow each of this rule's picks whose program the guide moved (§5). Returns the
    sentences for last_problems - a moved recording whose start could not be armed - or
    _CHANGED when the rule moved underneath a write. The ids of the rows whose recording it
    moved are added to `moved`.

    A pick is followed only when all of this holds, and otherwise nothing is touched:
    - its program has not started, and it has a non-empty episode - under a bare series
      title a moved race cannot be told from next week's race or a replay;
    - its program is listed nowhere at its own time - not among this rule's matches, and not
      anywhere else in the guide either: a rule narrowed by an edit no longer matches a race
      that is still listed, and that is not a move. When in doubt, nothing moves;
    - its recording did not FAIL. A failed pick is left where it is, so the program's new
      time is judged afresh and normally recorded, as a failed race's replay is (R8);
    - an unambiguous target exists: the same title and episode on the same channel or group,
      at a different time, with no row of this rule of its own. The nearest wins;
    - and, for a recording that would actually move, no other recording already records the
      target (_holder) - moving there would make the second recording of one program that
      retrack exists to prevent. A held target is said on the recording and the row and not
      taken; a farther target is never tried instead, since it would only be a replay.

    In-memory state is updated to match each write - the ledger dict, the row snapshot, the
    run's library and its user_modified set - so the judge built after this sees exactly
    what was committed, and the moved program's new start finds its row."""
    listed = {p.identity for p in programs}
    by_program = {}
    for p in programs:
        by_program.setdefault(p.identity[:2], []).append(p)

    gone = []
    for row in sorted(rows, key=lambda r: (r.start, r.id)):
        if (row.action != RULE_MATCH_SCHEDULED or row.start <= now or not row.episode_key
                or (row.title_key, row.episode_key, row.start) in listed):
            continue
        if _fate(row, run.lib_by_id)[0] == REC_STATUS_FAILED:
            continue
        if any(p.identity[2] != row.start and p.identity not in ledger
               for p in by_program.get((row.title_key, row.episode_key), ())):
            gone.append(row)
    if gone:
        still = _still_listed(gone)
        gone = [r for r in gone if r.id not in still]
    if not gone:
        return []

    members = _group_members({r.group_id for r in gone if r.group_id is not None})
    # A pick may sit on another account's row than the one its channel's listings stand on
    # (a stand-in for a kept-off row, a row moved off a deleted one): the showing to look
    # for is on that channel's lead row either way.
    from .provider_channels import lead_rows, of_rows
    stream_of = of_rows([r.channel_id for r in gone])
    shown_on = lead_rows(stream_of.values())
    leads = {cid: shown_on[pc].id for cid, pc in stream_of.items() if pc in shown_on}
    problems, taken, index = [], set(), None
    for row in gone:
        found = _retrack_target(row, by_program.get((row.title_key, row.episode_key), ()),
                                ledger, taken, members, leads)
        if found is None:
            continue
        program, showing = found
        taken.add(program.identity)
        if _fate(row, run.lib_by_id)[0] == REC_STATUS_SCHEDULED:
            if index is None:
                index = _LibIndex(slots, run.library)
            holder = _holder(program, showing, row, index, run)
            if holder is not None:
                if _note_held(rule_id, revision, row, showing, holder, run) is _CHANGED:
                    return _CHANGED
                continue
        done = _follow(rule_id, revision, row, showing, run)
        if done is _CHANGED:
            return _CHANGED
        if done is None:
            continue
        kind = done['kind']
        if kind == _FOLLOW_MOVED:
            _move_row(row, showing, ledger)
            lib = run.lib_by_id.get(done['recording_id'])
            if lib is not None:
                lib.program_start, lib.program_stop = showing.start, showing.stop
                lib.start, lib.stop, lib.name = done['start'], done['stop'], done['name']
            outcome.retracked += 1
            moved.add(row.id)
            index = None   # the library moved; the next row reads it as it now stands
            problem = _rearm_moved(rule_id, done)
            if problem:
                problems.append(problem)
        elif kind == _FOLLOW_LET_GO:
            row.action = RULE_MATCH_USER_MODIFIED
            run.user_modified_recs.add(done['recording_id'])
        elif kind == _FOLLOW_ANCHOR:
            _move_row(row, showing, ledger)
        else:
            log.error('Auto-record rule #%d: retrack reported an unknown outcome %r', rule_id,
                      kind)
    return problems


def _still_listed(rows) -> set:
    """Ids of the rows whose program the guide still lists at its own time, on any channel.
    Read only when a move is about to be made."""
    exact, titled = _guide_keys({r.start for r in rows})
    return {r.id for r in rows
            if _is_listed(exact, titled, r.title_key, r.episode_key, r.start)}


def _guide_keys(starts):
    """({(title key, episode key, start)}, {(title key, start)}) for every listing in the
    guide starting at one of `starts`. One indexed read (ix_epg_entries_start_stop leads
    with start_time)."""
    exact, titled = set(), set()
    for start, t, s in db.session.query(EPGEntry.start_time, EPGEntry.title,
                                        EPGEntry.sub_title).filter(
            EPGEntry.start_time.in_(sorted(starts))):
        exact.add((title_key(t), title_key(s), start))
        titled.add((title_key(t), start))
    return exact, titled


def _is_listed(exact, titled, tkey, episode, start) -> bool:
    """Does the guide list this program at this moment? An episode-less listing of the
    title counts as it - it may be the same program, and doubt never moves a recording."""
    if episode:
        return (tkey, episode, start) in exact or (tkey, '', start) in exact
    return (tkey, start) in titled


def _group_members(group_ids) -> dict:
    """{group id: member channel ids} - one read for every group a moved pick was made on."""
    if not group_ids:
        return {}
    from .database import ChannelGroupMember
    out = {}
    for gid, cid in db.session.query(ChannelGroupMember.group_id,
                                     ChannelGroupMember.channel_id).filter(
            ChannelGroupMember.group_id.in_(sorted(group_ids)),
            ChannelGroupMember.channel_id.isnot(None)):
        out.setdefault(gid, set()).add(cid)
    return out


def _retrack_target(row, programs, ledger, taken, members, leads=None):
    """(program, the showing of it on the pick's own channel or group) for the nearest
    target, or None (§5). `programs` already share the row's title and episode."""
    best = None
    for p in programs:
        start = p.identity[2]
        if start == row.start or p.identity in ledger or p.identity in taken:
            continue
        showing = next((s for s in p.showings if _on_rows_channel(s, row, members, leads)), None)
        if showing is None:
            continue
        key = (abs(start - row.start), start)
        if best is None or key < best[0]:
            best = (key, p, showing)
    return None if best is None else best[1:]


def _holder(program, showing, row, index, run):
    """The recording that already records the target, or None (§5). What step 4's existing
    check would find there (the same program, or a recording covering one of its showings on
    that showing's channel or group), and also a recording covering it on the channel or
    group this pick's recording would land on - two recordings there hand off, and the one
    cut short would be the other one.

    A rule recording that is itself displaced does not hold anything: still SCHEDULED, not
    edited, with an episode, and its own program no longer listed at its time. It is about to
    follow its program away (this pass or a later rule's), so counting it would leave a whole
    evening that slid an hour, or two episodes that swapped slots, stuck where they were."""
    own = row.recording_id
    lib = run.lib_by_id.get(own) if own is not None else None
    channel_id = lib.channel_id if lib is not None else row.channel_id
    group_id = lib.group_id if lib is not None else row.group_id
    found = {}
    for rec in index.same_program(program.identity):
        found.setdefault(rec.id, rec)
    for rec, _s in index.covering(program):
        found.setdefault(rec.id, rec)
    for rec in index.covering_on(channel_id, group_id, showing.start, showing.stop):
        found.setdefault(rec.id, rec)
    found.pop(own, None)
    if not found:
        return None
    movable = [rec for rec in found.values()
               if rec.rule_id is not None and rec.status == REC_STATUS_SCHEDULED
               and rec.id not in run.user_modified_recs and rec.episode_raw
               and rec.title_key and rec.program_start is not None]
    displaced = set()
    if movable:
        exact, titled = _guide_keys({rec.program_start for rec in movable})
        displaced = {rec.id for rec in movable if not _is_listed(
            exact, titled, rec.title_key, rec.episode_raw, rec.program_start)}
    for rid in sorted(found):
        if rid not in displaced:
            return found[rid]
    return None


def _note_held(rule_id, revision, row, showing, holder, run):
    """A target another recording already records: this pick is not moved, and its row and
    its recording say where the program went and what records it there. Said once - the new
    time then holds a row of this rule (step 4 judges it as covered), so it is no longer a
    target. Returns None or _CHANGED."""
    @retry_on_locked()
    def _write():
        if not _claim_rule(rule_id, revision):
            db.session.rollback()
            return _CHANGED
        m = db.session.get(RuleMatch, row.id, populate_existing=True)
        if (m is None or m.action_taken != RULE_MATCH_SCHEDULED
                or m.program_start_time != row.start):
            db.session.rollback()
            return None
        rec = (db.session.get(Recording, m.recording_id, populate_existing=True)
               if m.recording_id is not None else None)
        rule_name = db.session.get(AutoRule, rule_id).name
        old = _local(m.program_start_time, run)
        new = _local(showing.start, run)
        where = f'recording #{holder.id} ("{holder.name}") already records it there'
        m.detail = _append(m.detail, f'The guide moved the program to {new}, but {where}, so '
                                     'this pick was not moved.')
        m.updated_at = datetime.utcnow()
        if rec is not None:
            extra = _moved_extra(m, rule_name, 'covered', m.program_start_time,
                                 m.program_stop_time, showing)
            extra['covered_by'] = holder.id
            add_recording_event(
                rec.id, RECORDING_RULE_PROGRAM_MOVED,
                detail=(f'The guide moved "{showing.title}" from {old} to {new}, but {where}. '
                        f'Auto-record rule "{rule_name}" left this recording as it is rather '
                        'than record the program twice.'),
                extra=extra)
        db.session.commit()
        return None

    return _write()


def _on_rows_channel(showing, row, members, leads=None) -> bool:
    """Is this showing on the channel or the group the pick was made on? A group pick's
    channel_id is the member it was planned on, and any member of its group is the group.
    `leads` ({row id: the row its channel's listings stand on}) answers for a pick on
    another account's row of the channel than the one a showing stands on."""
    if row.channel_id is not None and showing.channel_id in (
            row.channel_id, (leads or {}).get(row.channel_id)):
        return True
    if row.group_id is None:
        return False
    return (showing.group_id == row.group_id
            or showing.channel_id in members.get(row.group_id, ()))


def _move_row(row, showing, ledger):
    ledger.pop((row.title_key, row.episode_key, row.start), None)
    row.start, row.stop, row.program_title = showing.start, showing.stop, showing.title
    ledger[(row.title_key, row.episode_key, row.start)] = row


def _append(detail, sentence) -> str:
    return f'{detail or ""} {sentence}'.strip()


def _follow(rule_id, revision, row, showing, run):
    """One write unit for one pick whose program moved to `showing` (§5). Decides from what
    it reads inside the unit, not from the run's snapshot: a person can edit, cancel or start
    the recording between the two. Returns {'kind': ...} with what it did, None when there
    was nothing to follow after all, or _CHANGED."""
    @retry_on_locked()
    def _write():
        if not _claim_rule(rule_id, revision):
            db.session.rollback()
            return _CHANGED
        m = db.session.get(RuleMatch, row.id, populate_existing=True)
        if (m is None or m.action_taken != RULE_MATCH_SCHEDULED
                or m.program_start_time != row.start):
            db.session.rollback()
            return None
        rec = (db.session.get(Recording, m.recording_id, populate_existing=True)
               if m.recording_id is not None else None)
        status = (rule_status(rec.status, rec.gave_up_reason) if rec is not None
                  else m.removed_status)
        if status == REC_STATUS_FAILED:
            db.session.rollback()
            return None
        rule_name = db.session.get(AutoRule, rule_id).name
        now = datetime.utcnow()
        if rec is not None and rec.status == REC_STATUS_SCHEDULED:
            unedited = (m.rec_start_time is not None and m.rec_stop_time is not None
                        and rec.start_time == m.rec_start_time
                        and rec.stop_time == m.rec_stop_time)
            if unedited:
                done = _move_recording(m, rec, showing, rule_name, run, now)
            else:
                done = _let_go(m, rec, showing, rule_name, run)
        else:
            done = _move_anchor(m, rec, showing, rule_name, run)
        m.updated_at = now
        db.session.commit()
        return done

    return _write()


def _move_recording(m, rec, showing, rule_name, run, now) -> dict:
    """The recording still holds the window this rule wrote: it moves with its program. The
    new window is the new air time plus the recording's profile's padding; scheduled_* are
    re-baselined as a user edit does (dev/changelog/471); program_* move - the one exception
    to their immutability - and the event keeps the old values."""
    profile = (db.session.get(RecordingProfile, rec.profile_id)
               if rec.profile_id is not None else None)
    old_air = (m.program_start_time, m.program_stop_time)
    if profile is not None:
        pre = timedelta(minutes=profile.pre_padding_minutes or 0)
        post = timedelta(minutes=profile.post_padding_minutes or 0)
    else:
        # No profile - none was chosen, or it was deleted since, which unlinks it: keep the
        # padding the recording was scheduled with rather than dropping it to none.
        pre = max(timedelta(0), (rec.program_start_time or old_air[0]) - rec.start_time)
        post = max(timedelta(0), rec.stop_time - (rec.program_stop_time or old_air[1]))
    # A start whose padding has already begun is now, as the create path makes it.
    start = max(showing.start - pre, now)
    stop = showing.stop + post
    old_start, old_stop, old_name = rec.start_time, rec.stop_time, rec.name
    rec.start_time = rec.scheduled_start_time = start
    rec.stop_time = rec.scheduled_stop_time = stop
    rec.program_start_time, rec.program_stop_time = showing.start, showing.stop
    from .provider_channels import of_rows
    rec.source_provider_channel_id = of_rows([showing.channel_id]).get(showing.channel_id)

    renamed = ''
    if m.rec_name is not None and rec.name == m.rec_name:
        naming = _rendered_name(showing, profile, run)
        name, sports_template = naming if naming else (None, None)
        if name and name != rec.name:
            rec.name = m.rec_name = name
            renamed = f' Its name follows the program: "{old_name}" is now "{name}".'
        if name:
            # The rule's own name, so its TheSportsDB fields stay the template's to fill
            # (dev/changelog/1498).
            rec.sports_name_template = sports_template

    m.program_start_time, m.program_stop_time = showing.start, showing.stop
    m.program_title, m.program_sub_title = showing.title, showing.sub_title or None
    m.rec_start_time, m.rec_stop_time = start, stop
    m.detail = _append(m.detail, f'Moved with the program from {_local(old_air[0], run)} to '
                                 f'{_local(showing.start, run)}.')
    add_recording_event(
        rec.id, RECORDING_RULE_RETRACKED,
        detail=(f'Auto-record rule "{rule_name}" moved this recording with its program: the '
                f'guide moved "{showing.title}" from {_local(old_air[0], run)} to '
                f'{_local(showing.start, run)}. Window {_local(old_start, run)} to '
                f'{_local(old_stop, run)} is now {_local(start, run)} to '
                f'{_local(stop, run)}.{renamed}'),
        extra={'rule_id': m.rule_id, 'rule_name': rule_name,
               'old_program_start': iso_seconds_or_none(old_air[0]), 'old_program_stop': iso_seconds_or_none(old_air[1]),
               'new_program_start': iso_seconds_or_none(showing.start), 'new_program_stop': iso_seconds_or_none(showing.stop),
               'old_start': iso_seconds_or_none(old_start), 'old_stop': iso_seconds_or_none(old_stop),
               'new_start': iso_seconds_or_none(start), 'new_stop': iso_seconds_or_none(stop),
               'old_name': old_name if renamed else None,
               'new_name': rec.name if renamed else None})
    return {'kind': _FOLLOW_MOVED, 'recording_id': rec.id, 'row_id': m.id, 'start': start,
            'stop': stop, 'name': rec.name, 'start_moved': start != old_start}


def _let_go(m, rec, showing, rule_name, run) -> dict:
    """The user edited the recording's times: it is theirs now. The row becomes
    user_modified and keeps its anchor, the recording is never touched again, and the new
    time is judged as a showing of its own (§5, R5)."""
    old = _local(m.program_start_time, run)
    new = _local(showing.start, run)
    m.action_taken = RULE_MATCH_USER_MODIFIED
    m.detail = _append(m.detail, f'The guide moved the program to {new}, but recording '
                                 f'#{rec.id} had been edited, so the rule left it as it is '
                                 'and stopped tracking it. The new time is judged as a '
                                 'showing of its own.')
    add_recording_event(
        rec.id, RECORDING_RULE_PROGRAM_MOVED,
        detail=(f'The guide moved "{showing.title}" from {old} to {new}. This recording\'s '
                f'times had been edited, so auto-record rule "{rule_name}" left it as it is '
                'and no longer tracks it; the rule judges the new time as a showing of its '
                'own.'),
        extra=_moved_extra(m, rule_name, 'edited', m.program_start_time, m.program_stop_time,
                           showing))
    return {'kind': _FOLLOW_LET_GO, 'recording_id': rec.id}


def _move_anchor(m, rec, showing, rule_name, run) -> dict:
    """The recording is gone, has started, or has finished, so it is never touched - only
    the row's anchor follows the program, so the decision it records (a cancellation, a
    recording already under way) holds at the new time too rather than the new time reading
    as a program nobody judged (§5)."""
    from .channel_search_rows import REC_DONE, REC_LIVE
    old_air = (m.program_start_time, m.program_stop_time)
    old = _local(old_air[0], run)
    new = _local(showing.start, run)
    status = rec.status if rec is not None else m.removed_status
    reason = rec.cancel_reason if rec is not None else m.removed_cancel_reason
    which = f'Recording #{rec.id}' if rec is not None else 'Its recording'
    if status == REC_STATUS_ABORTED and reason == CANCEL_GROUP_CHANGE:
        kind = 'group_change'
        why = (f'{which} was called off by a merged channel change, so the rule judges the '
               'new time afresh.')
    elif rec is None:
        kind = 'removed'
        why = ('Its recording was removed, and the rule keeps that decision at the new time: '
               'nothing is scheduled there either.')
    elif status == REC_STATUS_ABORTED:
        kind = 'cancelled'
        why = (f'{which} was cancelled, and the rule keeps that decision at the new time: '
               'nothing is scheduled there either.')
    elif status in REC_LIVE:
        kind = 'started'
        why = (f'{which} had already started, so it keeps its window, and this rule does '
               'not record the new time.')
    elif status in REC_DONE:
        kind = 'finished'
        why = f'{which} has finished, so it keeps its window.'
    else:
        log.error('Auto-record: retrack found recording #%s in unexpected status %r; only '
                  'its rule row follows the program', getattr(rec, 'id', None), status)
        kind = 'unknown'
        why = f'{which} is {str(status).lower()}, so it keeps its window.'
    m.program_start_time, m.program_stop_time = showing.start, showing.stop
    m.program_title, m.program_sub_title = showing.title, showing.sub_title or None
    m.detail = _append(m.detail, f'The guide moved the program to {new}. {why}')
    if rec is not None:
        add_recording_event(
            rec.id, RECORDING_RULE_PROGRAM_MOVED,
            detail=(f'The guide moved "{showing.title}" from {old} to {new}. {why} '
                    f'(Auto-record rule "{rule_name}".)'),
            extra=_moved_extra(m, rule_name, kind, *old_air, showing))
    return {'kind': _FOLLOW_ANCHOR}


def _moved_extra(m, rule_name, reason, old_start, old_stop, showing) -> dict:
    """RECORDING_RULE_PROGRAM_MOVED's extra: why the recording stayed, and both air times."""
    return {'rule_id': m.rule_id, 'rule_name': rule_name, 'reason': reason,
            'old_program_start': iso_seconds_or_none(old_start), 'old_program_stop': iso_seconds_or_none(old_stop),
            'new_program_start': iso_seconds_or_none(showing.start), 'new_program_stop': iso_seconds_or_none(showing.stop)}


def _rendered_name(showing, profile, run):
    """(name, sports_name_template) the planner would give this showing under `profile` - the
    same template, cleanup, tags and timezone a new recording of it gets - or None when its
    listing no longer reads as the program judged (an import replaced it mid-run), in which case
    the name is left alone."""
    from .accounts import filename_naming_for
    from .channel_search_rows import _suggested_naming
    from .database import Tag
    entry = db.session.get(EPGEntry, showing.entry_id)
    if not _listing_is(entry, showing):
        return None
    ch = db.session.get(Channel, showing.channel_id)
    if ch is None:
        return None
    tags = {t.name: t for t in Tag.query.all()}
    return _suggested_naming(ch, entry, filename_naming_for(run.cfg, profile), tags, run.tz)


def _rearm_moved(rule_id, done) -> str:
    """After a move committed: the re-plan tail a user edit runs too
    (record_plan._rearm_replanned) - the old window's jobs come off, the new ones
    go on, and a capture wait from the old plan ends (dev/changelog/1141). '' when that
    worked, else the sentence for last_problems. The old jobs come off FIRST, so a re-arm that
    fails leaves nothing armed at the slot the program left - which is what the "could not
    be armed" sentence says."""
    from .recorder import end_capture_wait
    from . import record_plan
    rid = done['recording_id']
    try:
        record_plan._rearm_replanned(rid, done['start'], done['stop'], done['start_moved'])
        return ''
    except Exception:
        log.exception('Auto-record rule #%d: recording #%d moved, but its jobs could not be '
                      're-armed; trying once more', rule_id, rid)
    problem = _rearm(rule_id, {'recording_id': rid, 'start': done['start'],
                               'stop': done['stop'], 'name': done['name'],
                               'row_id': done['row_id']})
    if done['start_moved']:
        end_capture_wait(rid)
    return problem


def _fill_episodes(rule_id, revision, fills) -> bool:
    @retry_on_locked()
    def _write():
        if not _claim_rule(rule_id, revision):
            db.session.rollback()
            return False
        for row_id, episode in fills:
            m = db.session.get(RuleMatch, row_id)
            if m is not None:
                m.episode_key = episode
                m.updated_at = datetime.utcnow()
        db.session.commit()
        return True
    return _write()


def _write_verdicts(rule_id, revision, verdicts) -> bool:
    """Every skip this rule's run reached, written after its last create (§4.4),
    _VERDICTS_PER_COMMIT to a commit. Only changed verdicts arrive here: a re-judged row that
    reaches the same verdict is not rewritten. False when the rule changed part way; what was
    already written is judged again by the next check."""
    return all(_write_some_verdicts(rule_id, revision, some)
               for some in chunked(verdicts, _VERDICTS_PER_COMMIT))


def _write_some_verdicts(rule_id, revision, verdicts) -> bool:
    @retry_on_locked()
    def _write():
        if not _claim_rule(rule_id, revision):
            db.session.rollback()
            return False
        now = datetime.utcnow()
        for v in verdicts:
            m = db.session.get(RuleMatch, v.row_id) if v.row_id else None
            if m is None:
                m = RuleMatch(rule_id=rule_id, title_key=v.identity[0],
                              episode_key=v.identity[1], program_start_time=v.identity[2],
                              created_at=now)
                db.session.add(m)
            if v.sports_event_tsdb_id is not None:
                # Found by its game, so the start used and the game's name follow it.
                m.sports_event_tsdb_id = v.sports_event_tsdb_id
                m.sports_start_from = v.sports_start_from
                m.title_key, m.program_start_time = v.identity[0], v.identity[2]
            m.channel_id = v.lead.channel_id
            m.group_id = v.lead.group_id
            m.program_title = v.lead.title
            m.program_sub_title = v.lead.sub_title or None
            m.program_stop_time = v.lead.stop
            m.action_taken = v.action
            m.detail = v.detail
            m.updated_at = now
        db.session.commit()
        return True
    return _write()


def _guide_reach_for_rule(rule_id, now, reach):
    by_rule, member_channels, channel_source = _reach_inputs([rule_id])
    value, empty = _reach_for(
        _rule_sources(by_rule.get(rule_id, []), member_channels, channel_source), reach)
    return None if empty else value


def _finish(rule_id, revision, now, reach, problems) -> bool:
    """Step 5's write for a check that ran: it clears last_error - the rule is running - and
    records what it could not place in last_problems, which never means "not running"."""
    @retry_on_locked()
    def _write():
        if not _claim_rule(rule_id, revision):
            db.session.rollback()
            return False
        rule = db.session.get(AutoRule, rule_id)
        rule.last_evaluated_at = now
        rule.last_guide_reach = reach
        rule.last_error = None
        rule.last_problems = problems
        db.session.commit()
        return True
    return _write()


def _rule_alerts_after_run(rule_id, revision, outcome, settings):
    """A rule that ran is not broken; it is capped while this run left a showing at its cap."""
    from .alerts import AUTO_RULE_BROKEN, AUTO_RULE_CAPPED, dismiss_open_alerts
    dismiss_open_alerts(AUTO_RULE_BROKEN, f'auto-rule:{rule_id}:broken')
    source = f'auto-rule:{rule_id}:cap'
    if not outcome.capped:
        dismiss_open_alerts(AUTO_RULE_CAPPED, source)
        return
    n = outcome.capped
    _raise_standing(AUTO_RULE_CAPPED, source,
                    f'Auto-record rule "{settings.name}" is at its cap',
                    f'{n} upcoming {plural(n, "showing")} this rule matches '
                    f'{plural(n, "is", "are")} not scheduled, because it already has '
                    f'{settings.cap} scheduled recordings. They are scheduled as earlier ones '
                    'finish; if it should hold more, raise its cap with Edit settings on the '
                    'rule\'s page. This clears itself when nothing is held back.')
    _unless_rule_moved(rule_id, revision)


def unrecordable_games(games, scope, now, is_held, recordable=None) -> list:
    """The rule's games that start within ALERT_AHEAD with nothing this rule can record them from: no
    guide listing on a channel you are offered, no event channel it would actually record from
    (`recordable(game)`, recordable_pick() over the rule's search, when the rule records from event
    channels), and no recording of them held (`is_held(Held)`). One reader for the alert and the
    rule's page. A weak name, a copy of a stream, a name with no start to stand behind or one the
    search's filters leave out holds nothing back."""
    from .auto_rules_sports import ALERT_AHEAD
    out = []
    for g in games.in_scope(scope):
        if g.start is None or not (now <= g.start <= now + ALERT_AHEAD):
            continue
        if g.id in games.listed or (scope.event_channels and recordable is not None and recordable(g)):
            continue
        if any(is_held(h) for h in games.held.get(g.id, ())):
            continue
        out.append(g)
    return out


def unrecordable_reason(missing, scope, games) -> str:
    """Why the rule cannot record these games, as the start of a sentence ending in a comma."""
    it = 'it' if len(missing) == 1 else 'them'
    if any(g.id in games.left_off or (scope.event_channels and g.id in games.named_left_off) for g in missing):
        from .event_channels import SWITCH_NAME
        return (f'Only PPV, event or team channels carry {it if len(missing) == 1 else "some of them"}, and '
                f'using those channels is switched off ({SWITCH_NAME}, under Settings on the Sports page),')
    if not any(g.id in games.named or g.id in games.named_left_off for g in missing):
        return f'No guide listing and no event channel names {it},'
    if scope.event_channels:
        return (f'No guide listing names {it}, and no event channel naming {it} is one this rule can '
                'record from (a strong match, with a start it can stand behind, inside its search\'s '
                'account, day and time filters),')
    return (f'No guide listing names {it}, and this rule does not record from the event channel '
            f'that does,')


def _game_alert_after_run(rule_id, revision, settings, judge, now, state):
    """One standing WARNING per rule while a game it is about starts within hours with nothing to
    record it from (dev/changelog/1490). A game days ahead with no listing yet is normal and is only
    shown on the rule's page (dev/changelog/923)."""
    from .alerts import AUTO_RULE_GAME_UNLISTED, dismiss_open_alerts
    if judge.games is None:
        # Names nothing. A rule that stopped naming a league had its alerts cleared by the edit.
        return
    source = f'auto-rule:{rule_id}:game'
    lib = judge.run.lib_by_id
    missing = unrecordable_games(
        judge.games, judge.scope, now,
        lambda h: h.recording_id in lib and lib[h.recording_id].status in judge.index.spoken,
        lambda g: recordable_pick(judge.games, g, state, judge.run.ctx) is not None)
    if not missing:
        dismiss_open_alerts(AUTO_RULE_GAME_UNLISTED, source)
        return
    games = '; '.join(f'{g.title}, {_local(g.start, judge.run)}' for g in missing)
    _raise_standing(AUTO_RULE_GAME_UNLISTED, source,
                    f'Auto-record rule "{settings.name}" has {sports_words.a(judge.games.one(missing[0]))} with nothing '
                    'to record it from',
                    f'{games}. {unrecordable_reason(missing, judge.scope, judge.games)} so this rule '
                    f'cannot record {"it" if len(missing) == 1 else "them"}. If a channel you know of carries '
                    f'{"it" if len(missing) == 1 else "one"}, record that channel by hand. This '
                    'clears itself when a channel it can use appears, or it starts.')
    _unless_rule_moved(rule_id, revision)


def _unless_rule_moved(rule_id, revision):
    """Take a rule's alerts back down if it was paused, edited or deleted after the write that
    raised them committed. That pause or delete cleared the rule's alerts already - possibly
    before this run raised one - and nothing will ever evaluate a paused or deleted rule to
    clear it again."""
    row = db.session.query(AutoRule.enabled, AutoRule.revision).filter(
        AutoRule.id == rule_id).first()
    if row is None or not row.enabled or row.revision != revision:
        _clear_rule_alerts(rule_id)


# ---------------------------------------------------------------------------
# Triggers (§4.1)
# ---------------------------------------------------------------------------

def queue_evaluation(reason: str = '', delay_seconds: int = 30) -> bool:
    """Ask for one evaluation of every enabled rule soon. Several asks inside the delay
    become one run (a fixed job id, replace_existing). Does nothing when no scheduler is
    running - a test app, a stopped one."""
    from .scheduler import queue_auto_rule_evaluation
    return queue_auto_rule_evaluation(delay_seconds=delay_seconds, reason=reason)


def evaluate_now(rule_id: int, trigger: str = TRIGGER_SAVE) -> dict:
    """The save, resume and Check now path: evaluate one rule in the request (§4.1). When
    admission refuses, queue it and say what it waits behind. `trigger` names which of the
    three asked, for the admission label and the log line."""
    outcome = run_evaluation(trigger, [rule_id])
    if isinstance(outcome, admission.Refusal):
        queue_evaluation(f'rule #{rule_id} saved, {waiting_phrase(outcome)}')
        return {'queued': True, 'waiting_for': outcome.reason}
    result = outcome.get(rule_id)
    return {'queued': False, **(result.payload() if result else {'rule_id': rule_id})}


def prune_history(keep_days: int, now=None) -> int:
    """Delete ledger rows whose program started more than `keep_days` ago (0 = keep them), and
    each rule's aired skips past its newest MAX_AIRED_SKIPS, whatever `keep_days` says."""
    now = now or datetime.utcnow()
    return _prune_aged(keep_days, now) + _prune_aired_skips(now)


def _prune_aired_skips(now) -> int:
    aired = (RuleMatch.action_taken.in_(RULE_MATCH_SKIPS), RuleMatch.program_start_time < now)
    over = [rid for (rid,) in db.session.query(RuleMatch.rule_id).filter(*aired)
            .group_by(RuleMatch.rule_id).having(func.count(RuleMatch.id) > MAX_AIRED_SKIPS)]
    gone = 0
    for rule_id in over:
        while n := _prune_some_skips(rule_id, aired):
            gone += n
    return gone


@retry_on_locked()
def _prune_some_skips(rule_id, aired) -> int:
    """One commit's worth of a rule's aired skips past the newest MAX_AIRED_SKIPS."""
    ids = [i for (i,) in db.session.query(RuleMatch.id).filter(RuleMatch.rule_id == rule_id, *aired)
           .order_by(RuleMatch.program_start_time.desc(), RuleMatch.id.desc())
           .offset(MAX_AIRED_SKIPS).limit(_VERDICTS_PER_COMMIT)]
    if not ids:
        return 0
    n = RuleMatch.query.filter(in_ids(RuleMatch.id, ids)).delete(synchronize_session=False)
    db.session.commit()
    return n


def _prune_aged(keep_days, now) -> int:
    if not keep_days or keep_days <= 0:
        return 0
    cutoff = now - timedelta(days=keep_days)

    @retry_on_locked()
    def _prune():
        n = RuleMatch.query.filter(RuleMatch.program_start_time < cutoff).delete(
            synchronize_session=False)
        db.session.commit()
        return n
    return _prune()


# ---------------------------------------------------------------------------
# Lifecycle (§8) - what the routes call
# ---------------------------------------------------------------------------

@dataclass
class RuleValues:
    name: str
    search_params: str
    profile_id: int | None
    skip_repeats: bool
    limit_count: int | None
    limit_window_hours: int | None
    max_upcoming: int | None
    # What it is about from Sports (DESIGN-sports-data.md 10): both None for nothing,
    # and the two options are False whenever nothing is named.
    sports_league_id: int | None = None
    sports_team_tsdb_id: int | None = None
    sports_skip_replays: bool = False
    sports_event_channels: bool = False
    sports_sessions: bool = False


def _flag(raw) -> bool:
    if isinstance(raw, str):
        return raw.strip().lower() in ('1', 'true', 'on', 'yes')
    return bool(raw)


def _read_sports(data: dict, existing) -> tuple:
    """(league id, team id, skip replays, event channels, sessions) from a create or edit body. A body that
    says nothing about them keeps what the rule has - the Programs search's Save to rule sends only
    the search. A league must be on Sports; a team must play in it, as its stored games
    say, since that is the only team list the free key gives (DESIGN-sports-data.md 2)."""
    from .database import SportsEvent, SportsLeague

    def keep(key, fallback):
        return data[key] if key in data else (getattr(existing, key) if existing else fallback)

    def whole(raw, label):
        if raw in (None, '', 0, '0'):
            return None
        if isinstance(raw, bool):
            raise RuleError(f'{label} must be chosen from the list.')
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise RuleError(f'{label} must be chosen from the list.') from None

    league_id = whole(keep('sports_league_id', None), 'The league')
    team_id = whole(keep('sports_team_tsdb_id', None), 'The team')
    if league_id is None:
        return None, None, False, False, False
    if db.session.get(SportsLeague, league_id) is None:
        raise RuleError('That league is no longer on the Sports page.')
    # Only a team being chosen now is checked against the stored games: off-season, retention
    # prunes a team's games, and a rule naming it must still save a rename or a new search.
    unchanged = (existing is not None and team_id == existing.sports_team_tsdb_id
                 and league_id == existing.sports_league_id)
    if team_id is not None and not unchanged and db.session.query(SportsEvent.id).filter(
            SportsEvent.league_id == league_id,
            or_(SportsEvent.home_team_id == team_id, SportsEvent.away_team_id == team_id)).first() is None:
        raise RuleError('That team has no games stored for this league. Pick it again from the list.')
    return (league_id, team_id, _flag(keep('sports_skip_replays', False)),
            _flag(keep('sports_event_channels', False)), _flag(keep('sports_sessions', False)))


def read_rule_values(data: dict, existing: AutoRule | None = None) -> RuleValues:
    """Validate a create or edit body into RuleValues, or RuleError with the sentence."""
    def opt_int(key, label, minimum):
        raw = data.get(key, getattr(existing, key, None) if existing else None)
        if raw in (None, ''):
            return None
        if isinstance(raw, bool):
            raise RuleError(f'{label} must be a whole number.')
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise RuleError(f'{label} must be a whole number.') from None
        if value < minimum:
            raise RuleError(f'{label} must be at least {minimum}.')
        return value

    if 'search' in data or existing is None:
        _state, params = clean_search(str(data.get('search') or ''))
    else:
        params = existing.search_params
    name = str(data.get('name', existing.name if existing else '') or '').strip()
    if not name:
        raise RuleError('Give the rule a name.')
    if len(name) > 255:
        raise RuleError('The name is longer than 255 characters.')
    profile_id = opt_int('profile_id', 'Profile', 1)
    if profile_id is not None and db.session.get(RecordingProfile, profile_id) is None:
        raise RuleError('That recording profile no longer exists.')
    skip = data.get('skip_repeats', existing.skip_repeats if existing else True)
    if isinstance(skip, str):
        skip = skip.strip().lower() in ('1', 'true', 'on', 'yes')
    limit_count = opt_int('limit_count', 'The limit', 1)
    limit_window = opt_int('limit_window_hours', 'The limit\'s window', 1)
    if (limit_count is None) != (limit_window is None):
        raise RuleError('Set both halves of "at most X within Y hours", or neither.')
    league_id, team_id, skip_replays, event_channels, sessions = _read_sports(data, existing)
    return RuleValues(name=name, search_params=params, profile_id=profile_id,
                      skip_repeats=bool(skip), limit_count=limit_count,
                      limit_window_hours=limit_window,
                      max_upcoming=opt_int('max_upcoming', 'The cap', 0),
                      sports_league_id=league_id, sports_team_tsdb_id=team_id,
                      sports_skip_replays=skip_replays, sports_event_channels=event_channels,
                      sports_sessions=sessions)


def _apply_sports(rule, values, now) -> bool:
    """The rule's sports columns and the follow it owns, in the caller's write unit. True when a
    league became followed, so the caller starts the worker after its commit."""
    from .sports_data import set_rule_follow
    rule.sports_league_id = values.sports_league_id
    rule.sports_team_tsdb_id = values.sports_team_tsdb_id
    rule.sports_skip_replays = values.sports_skip_replays
    rule.sports_event_channels = values.sports_event_channels
    rule.sports_sessions = values.sports_sessions
    db.session.flush()
    return set_rule_follow(rule.id, values.sports_league_id, values.sports_team_tsdb_id, now)


def _start_sports_worker(needed: bool):
    """After a save's commit: a league newly followed has queue rows the worker must pick up."""
    if needed:
        from .sports_data import ensure_worker
        ensure_worker()


def create_rule(values: RuleValues) -> int:
    @retry_on_locked()
    def _create():
        now = datetime.utcnow()
        rule = AutoRule(name=values.name, search_params=values.search_params,
                        profile_id=values.profile_id, skip_repeats=values.skip_repeats,
                        limit_count=values.limit_count,
                        limit_window_hours=values.limit_window_hours,
                        max_upcoming=values.max_upcoming, enabled=True, revision=1,
                        created_at=now, updated_at=now)
        db.session.add(rule)
        db.session.flush()
        followed = _apply_sports(rule, values, now)
        db.session.commit()
        return rule.id, followed
    rule_id, followed = _create()
    _start_sports_worker(followed)
    return rule_id


UNMATCHED_CANCEL = 'cancel'
UNMATCHED_KEEP = 'keep'
UNMATCHED_ACTIONS = (UNMATCHED_CANCEL, UNMATCHED_KEEP)


@dataclass
class Unmatched:
    """The rule's upcoming SCHEDULED recordings a new search would leave behind (§8).
    `determined` False means the new search could not be compared at all, `reason` says why
    in a sentence,
    and `recordings` is then every upcoming SCHEDULED recording of the rule - the person is
    asked about all of them rather than none."""
    recordings: list
    determined: bool = True
    reason: str = ''

    @property
    def ids(self) -> set:
        return {r['id'] for r in self.recordings}

    def payload(self):
        return {'unmatched': self.recordings, 'determined': self.determined,
                'reason': self.reason or None}


def unmatched_by_search(rule_id: int, search_params: str) -> Unmatched:
    """Which of the rule's upcoming SCHEDULED picks `search_params` no longer matches (§8).

    Runs the new search once, as the engine would, and keeps a pick only when the search has
    no showing of its program at its time - "the same program" read leniently, as retrack's
    still-present check reads it, so an episode-less listing of the title counts as a match
    and doubt never offers a recording for cancelling. A pick whose program the guide no
    longer lists at its time is left out too: the program moved or vanished, which is
    retrack's business (§5), not the edit's. Recordings the person edited (`user_modified`)
    are theirs and are never offered. Reads only; the caller decides."""
    from .channel_search import SearchContext, SearchStateError
    from .config import load_config
    from .tz_utils import format_local, get_display_tz, is_24h

    now = datetime.utcnow()
    picks = db.session.query(
        Recording.id, Recording.name, Recording.start_time, RuleMatch.title_key,
        RuleMatch.episode_key, RuleMatch.program_start_time, RuleMatch.sports_event_tsdb_id,
        Channel.account_id,
    ).join(RuleMatch, RuleMatch.recording_id == Recording.id).outerjoin(
        Channel, Channel.id == Recording.channel_id).filter(
        RuleMatch.rule_id == rule_id, RuleMatch.action_taken == RULE_MATCH_SCHEDULED,
        Recording.rule_id == rule_id, Recording.status == REC_STATUS_SCHEDULED,
        RuleMatch.program_start_time > now,
    ).order_by(Recording.start_time, Recording.id).all()
    if not picks:
        return Unmatched([])
    tz, h24 = get_display_tz(), is_24h()

    def described(rows):
        return [{'id': r.id, 'name': r.name,
                 'when': format_local(r.start_time, 'day_datetime', tz=tz, h24=h24)}
                for r in rows]

    def undetermined(reason):
        return Unmatched(described(picks), determined=False, reason=reason)

    try:
        state = parse_search(search_params)
    except SearchStateError as exc:
        return undetermined(f'The new search cannot be read: {exc}.')
    gone = missing_names(state, known_names([state]))
    if gone:
        return undetermined(gone)
    # _search_rule reads only the run's search context.
    run = SimpleNamespace(ctx=SearchContext.build(load_config()).for_recording())
    try:
        entries, _wins, read_to = _search_rule(state, run)
    except SearchStateError as exc:
        return undetermined(f'The new search cannot be run: {exc}.')
    if read_to is not None and any(r.program_start_time >= read_to for r in picks
                                   if not r.sports_event_tsdb_id):
        return undetermined(f'The new search matches more than {MAX_SHOWINGS:,} upcoming '
                            'showings, and some of these start later than a rule reads.')
    exact, titled = set(), set()
    for e in entries:
        exact.add((title_key(e.title), title_key(e.sub_title), e.start))
        titled.add((title_key(e.title), e.start))
    listed_picks = [r for r in picks if not r.sports_event_tsdb_id]
    left = [r for r in listed_picks if not _is_listed(exact, titled, r.title_key,
                                                      r.episode_key or '', r.program_start_time)]
    if left:
        exact, titled = _guide_keys({r.program_start_time for r in left})
        left = [r for r in left if _is_listed(exact, titled, r.title_key,
                                              r.episode_key or '', r.program_start_time)]
    # A game recorded from an event channel is not found by the search at all; only its account,
    # day and time filters apply to it (DESIGN-sports-data.md 10, dev/changelog/1491).
    from .channel_search import start_passes
    from .channel_search import account_passes
    left += [r for r in picks if r.sports_event_tsdb_id and not (
        account_passes(state, r.account_id) and start_passes(state, r.program_start_time, run.ctx))]
    left.sort(key=lambda r: (r.start_time, r.id))
    return Unmatched(described(left))


def unmatched_events(rule, values: RuleValues) -> Unmatched:
    """The rule's upcoming SCHEDULED event-channel picks that `values` would no longer make
    (DESIGN-sports-data.md 10, dev/changelog/1491): every one when recording from event channels is
    turned off or the league changes, and a game the newly named team does not play in when the team
    changes. Turning sessions off leaves none: no session is ever an event-channel pick, since no
    channel's name is read for one (dev/changelog/1633). Asked about exactly as a changed search's are (§8, dev/changelog/1203); never dropped
    unasked. Reads only."""
    from .database import SportsEvent
    from .tz_utils import format_local, get_display_tz, is_24h
    now = datetime.utcnow()
    picks = db.session.query(
        Recording.id, Recording.name, Recording.start_time, RuleMatch.sports_event_tsdb_id,
    ).join(RuleMatch, RuleMatch.recording_id == Recording.id).filter(
        RuleMatch.rule_id == rule.id, RuleMatch.sports_event_tsdb_id.isnot(None),
        RuleMatch.action_taken == RULE_MATCH_SCHEDULED, Recording.rule_id == rule.id,
        Recording.status == REC_STATUS_SCHEDULED, RuleMatch.program_start_time > now,
    ).order_by(Recording.start_time, Recording.id).all()
    if not picks:
        return Unmatched([])
    if not values.sports_event_channels or values.sports_league_id != rule.sports_league_id:
        left = picks
    elif values.sports_team_tsdb_id and values.sports_team_tsdb_id != rule.sports_team_tsdb_id:
        team = values.sports_team_tsdb_id
        plays = {t for (t,) in db.session.query(SportsEvent.tsdb_id).filter(
            SportsEvent.tsdb_id.in_([p.sports_event_tsdb_id for p in picks]),
            or_(SportsEvent.home_team_id == team, SportsEvent.away_team_id == team))}
        left = [p for p in picks if p.sports_event_tsdb_id not in plays]
    else:
        left = []
    tz, h24 = get_display_tz(), is_24h()
    return Unmatched([{'id': r.id, 'name': r.name,
                       'when': format_local(r.start_time, 'day_datetime', tz=tz, h24=h24)} for r in left])


def _cancel_scheduled(rec):
    """Call off one SCHEDULED recording inside the caller's write unit: deleted, since nothing
    was captured to keep (dev/changelog/814). The caller unschedules its jobs after the
    commit."""
    detach_recording_references(rec.id)
    db.session.delete(rec)  # hidden-recompute-ok: a Recording, not a group or membership


def _settle_unmatched(rule, action, ids) -> tuple:
    """The person's answer for the picks an edited search left behind (§8), inside the edit's
    own write unit: ([cancelled recording ids], kept count). Only a recording that is still
    SCHEDULED and still this rule's is touched - one that started since the question was asked
    is left alone. Either way its ledger row goes: the rule no longer matches that program, so
    the row must not keep deciding it - a cancelled pick's row would otherwise make the
    program's later airings repeats (§3.4) of a recording the person never turned down."""
    cancelled, kept = [], 0
    if not ids:
        return cancelled, kept
    for rec in Recording.query.filter(Recording.id.in_(sorted(ids))).all():
        if rec.rule_id != rule.id or rec.status != REC_STATUS_SCHEDULED:
            continue
        row_ids = [rid for (rid,) in db.session.query(RuleMatch.id).filter(
            RuleMatch.rule_id == rule.id, RuleMatch.recording_id == rec.id)]
        if action == UNMATCHED_CANCEL:
            _cancel_scheduled(rec)
            cancelled.append(rec.id)
        elif action == UNMATCHED_KEEP:
            rec.rule_id = None
            add_recording_event(
                rec.id, RECORDING_RULE_RELEASED,
                detail=(f'Auto-record rule "{rule.name}" was changed and no longer '
                        'records this. Kept as an ordinary recording: it still records '
                        'as scheduled, but no longer counts toward the rule\'s cap.'),
                extra={'rule_id': rule.id, 'rule_name': rule.name})
            kept += 1
        else:
            raise ValueError(f'unknown answer for unmatched recordings: {action!r}')
        if row_ids:
            RuleMatch.query.filter(RuleMatch.id.in_(row_ids)).delete(
                synchronize_session=False)
    return cancelled, kept


def update_rule(rule_id: int, values: RuleValues, unmatched=None):
    """Edit a rule (§8): bump its revision and, in the same commit, delete its ledger rows for
    future showings it did not schedule, so the edited rule judges them afresh.

    Recordings it already scheduled are kept unless `unmatched` = (action, recording ids)
    says otherwise: the person's answer, after unmatched_by_search() named the picks a changed
    search no longer matches - nothing is dropped without being named first. Returns None
    when the rule does not exist, else ([cancelled recording ids], kept count)."""
    from .scheduler import unschedule_recording

    @retry_on_locked()
    def _update():
        rule = db.session.get(AutoRule, rule_id)
        if rule is None:
            return None
        rule.name = values.name
        rule.search_params = values.search_params
        rule.profile_id = values.profile_id
        rule.skip_repeats = values.skip_repeats
        rule.limit_count = values.limit_count
        rule.limit_window_hours = values.limit_window_hours
        rule.max_upcoming = values.max_upcoming
        followed = _apply_sports(rule, values, datetime.utcnow())
        # A SQL expression, not the loaded value plus one: the loaded value was read outside
        # this write, and an engine claim between the two would be overwritten as unchanged.
        rule.revision = AutoRule.revision + 1
        rule.updated_at = datetime.utcnow()
        RuleMatch.query.filter(
            RuleMatch.rule_id == rule_id,
            RuleMatch.action_taken.in_(RULE_MATCH_SKIPS),
            RuleMatch.program_start_time > datetime.utcnow(),
        ).delete(synchronize_session=False)
        # Read after the revision is flushed (the statements here autoflush it), so the write
        # lock is held and no evaluation can commit a change to these recordings meanwhile.
        settled = _settle_unmatched(rule, *unmatched) if unmatched else ([], 0)
        db.session.commit()
        return settled, followed

    result = _update()
    if result is None:
        return None
    result, followed = result
    _start_sports_worker(followed)
    for rid in result[0]:
        unschedule_recording(rid)
        # Cover both's second recording goes with its first (dev/changelog/1631).
        from .sports_follow import drop_seconds_of
        drop_seconds_of(rid)
    _clear_rule_alerts(rule_id)
    return result


def set_rule_enabled(rule_id: int, enabled: bool) -> bool:
    """Pause or resume (§8). Either bumps the revision. A paused rule's scheduled recordings
    are untouched and its own alerts clear; the guide-reach alert is re-checked. The caller
    evaluates a resumed rule at once, as a save does."""
    @retry_on_locked()
    def _set():
        rule = db.session.get(AutoRule, rule_id)
        if rule is None:
            return False
        if rule.enabled != enabled:
            rule.enabled = enabled
            rule.revision = AutoRule.revision + 1   # see update_rule()
            rule.updated_at = datetime.utcnow()
            db.session.commit()
        return True

    if not _set():
        return False
    if not enabled:
        _clear_rule_alerts(rule_id)
        _guide_alert_after_a_rule_left()
    return True


def _guide_alert_after_a_rule_left():
    """Re-check the guide-reach alert once a rule stops counting (paused or deleted), §6.

    With no enabled rule left the alert simply clears - nothing to read. Otherwise reading
    the guide is an evaluation's job and takes its ticket: a sync mid-import has deleted a
    source's listings and not yet written the new ones, and a reach read then would raise
    the alert against a source a minute from full. Refused, the re-check is queued and runs
    under admission when the sync is done."""
    if db.session.query(AutoRule.id).filter(AutoRule.enabled.is_(True)).first() is None:
        refresh_guide_alert()
        return
    ticket = admission.try_start(admission.KIND_RULES, 'guide-reach re-check')
    if not ticket.granted:
        queue_evaluation(waiting_phrase(ticket))
        return
    try:
        refresh_guide_alert()
    finally:
        admission.release(ticket)


def delete_rule(rule_id: int, cancel_scheduled: bool):
    """Delete a rule as one unit (§8), or None when it does not exist.

    With `cancel_scheduled`, every SCHEDULED recording the rule made is cancelled - deleted,
    since a recording that never started has nothing to keep (dev/changelog/814). Under
    either choice every surviving recording of the rule loses its rule_id, and IN_PROGRESS
    or finished ones are never touched. The ledger rows and the rule go in the same commit,
    explicitly, because foreign keys are off. Jobs and alerts are dealt with after the
    commit. Returns (cancelled recording ids, kept recording count)."""
    from .scheduler import unschedule_recording

    @retry_on_locked()
    def _delete():
        # The write lock first, then the list. An evaluation inside its create unit holds
        # the lock with a recording not yet committed; listing the rule's recordings before
        # waiting for it would miss that one and leave it SCHEDULED, uncancelled, naming a
        # rule that no longer exists. Moving the revision also fails every claim the run
        # makes after this commits (_claim_rule).
        moved = db.session.execute(
            update(AutoRule).where(AutoRule.id == rule_id)
            .values(revision=AutoRule.revision + 1)
            .execution_options(synchronize_session=False)).rowcount
        if not moved:
            db.session.rollback()
            return None
        rule = db.session.get(AutoRule, rule_id, populate_existing=True)
        cancelled, kept = [], 0
        for rec in Recording.query.filter_by(rule_id=rule_id).all():
            if cancel_scheduled and rec.status == REC_STATUS_SCHEDULED:
                _cancel_scheduled(rec)
                cancelled.append(rec.id)
            else:
                rec.rule_id = None
                kept += 1
        RuleMatch.query.filter_by(rule_id=rule_id).delete(synchronize_session=False)
        # The follow the rule owned goes with it, and a league nothing else follows stops being
        # fetched (DESIGN-sports-data.md 3).
        from .sports_data import set_rule_follow
        set_rule_follow(rule_id, None, None, datetime.utcnow())
        db.session.delete(rule)  # hidden-recompute-ok: an auto-record rule, not a group
        db.session.commit()
        return cancelled, kept

    result = _delete()
    if result is None:
        return None
    for rid in result[0]:
        unschedule_recording(rid)
        # Cover both's second recording goes with its first (dev/changelog/1631).
        from .sports_follow import drop_seconds_of
        drop_seconds_of(rid)
    _clear_rule_alerts(rule_id)
    _guide_alert_after_a_rule_left()
    return result


def unlink_profile(profile_id: int) -> None:
    """A deleted profile's rules fall back to each showing's default (§8). Mutates without
    committing - the profile delete's own unlink commit owns it. Not an edit of the rule, so
    the revision does not move."""
    AutoRule.query.filter_by(profile_id=profile_id).update(
        {'profile_id': None}, synchronize_session=False)


def scheduled_counts(rule_ids) -> dict:
    """{rule id: SCHEDULED recordings it made} in one grouped query - what "scheduled" means
    on every Rules surface and in the delete dialog, which offers to cancel exactly these."""
    if not rule_ids:
        return {}
    return dict(db.session.query(Recording.rule_id, func.count(Recording.id)).filter(
        Recording.rule_id.in_(sorted(rule_ids)), Recording.status == REC_STATUS_SCHEDULED
    ).group_by(Recording.rule_id))


def rule_list(rule_ids=None) -> list:
    """Every rule (or the ones in `rule_ids`) as the API answers it - a fixed number of
    queries however many rules there are."""
    from .tz_utils import format_local, get_display_tz, is_24h
    tz, h24 = get_display_tz(), is_24h()
    query = AutoRule.query
    if rule_ids is not None:
        query = query.filter(AutoRule.id.in_(sorted(rule_ids)))
    rules = query.order_by(func.lower(AutoRule.name), AutoRule.id).all()
    ids = [r.id for r in rules]
    scheduled = scheduled_counts(ids)
    counts = {}
    if ids:
        for rid, action, n in db.session.query(
                RuleMatch.rule_id, RuleMatch.action_taken, func.count(RuleMatch.id)).filter(
                RuleMatch.rule_id.in_(ids)).group_by(RuleMatch.rule_id, RuleMatch.action_taken):
            counts.setdefault(rid, {})[action] = n
    profiles = dict(db.session.query(RecordingProfile.id, RecordingProfile.name))
    out = []
    for r in rules:
        out.append({
            'id': r.id, 'name': r.name, 'enabled': bool(r.enabled),
            'search_params': r.search_params,
            'profile_id': r.profile_id, 'profile_name': profiles.get(r.profile_id),
            'skip_repeats': bool(r.skip_repeats), 'limit_count': r.limit_count,
            'limit_window_hours': r.limit_window_hours, 'max_upcoming': r.max_upcoming,
            'scheduled_count': scheduled.get(r.id, 0),
            'history': counts.get(r.id, {}),
            'last_evaluated': format_local(r.last_evaluated_at, 'day_datetime', none_value=None,
                                           tz=tz, h24=h24),
            'last_evaluated_at': (r.last_evaluated_at.strftime('%Y-%m-%dT%H:%M:%S')
                                  if r.last_evaluated_at else None),
            'guide_reach': format_local(r.last_guide_reach, 'day_datetime', none_value=None,
                                        tz=tz, h24=h24),
            'last_error': r.last_error,
            'last_problems': r.last_problems,
        })
    return out
