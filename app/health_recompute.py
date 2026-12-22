"""Replaying a channel's health score from the observations it is still allowed to count.

`Channel.health_score` is a lossy exponential average (app/health_score.py::
blend_health_score), so nothing can be subtracted back out of it. Undoing an observation is
therefore always a full recompute from the ones that remain, in observation order - never an
increment (CLAUDE.md, "already done is a fact you recorded").

Two user actions are built on that, and they are the same mechanism twice:

  * **Reset** excludes every observation, leaving the channel with no score at all.
  * **Step back** excludes the single newest one that still counts, and can be clicked again.

Excluding, not deleting, is the deliberate call for those two (dev/changelog/895). An
observation is not only a ChannelTest row - a terminal recording, a post-process damage
correction, a group failover and a stall demotion each move the score too - and deleting a
Recording to unwind its contribution would destroy the recording itself. So a
`ChannelHealthExclusion` row marks an observation as not-counted and every surface keeps
showing it, marked.

A third action, **deleting one health check**, really does delete (apply_test_deletion,
dev/changelog/1149). That reasoning does not reach a test: being an observation is all a
ChannelTest is for, retention already deletes old ones routinely, and a test the user has
judged wrong has nothing left worth keeping. The replay is the same one, and the channel's
Activity Timeline names the test that went and the score it left behind.

**The ledger reads back the weights that were actually used.** Every blending path persists
its own `blend_breakdown` alongside the quality it produced, and that JSON carries the
`source_weight` the blend ran with, so a replay with nothing excluded reproduces the stored
score rather than re-deriving weights from durations that may since have been re-measured.
The `observation_weight()` fallback covers only the rows that predate those columns and the
capture-quality correction, which never stored its blend.

**It places each observation at the instant it was blended, not at a column that happens to
be nearby.** A recording's primary observation runs at the capture/concat boundary, hours
before `completed_at` exists when a re-encode follows, and its capture-quality correction
runs later still, at analysis time. Both blends store the instant they ran with, and the
ledger reads it back; a health check that ran between them therefore replays between them,
as it was blended (dev/changelog/992).

**A copy of a stream reads the stream's facts from every other copy.** An observation whose
scope is SCOPE_STREAM (app/database.py, app/stream_outcome.py) is stored once, on the row it
was observed on, and enters the ledger of every row sharing that row's stream
(duplicate_streams.stream_key): a test that played on one account's copy is part of the history
of the same stream on every other account. An account-scoped or unconfirmed observation, and
one stored before scopes existed, is in its own row's ledger only. So anything that changes a
stream-scoped observation - excluding it, deleting it, raising an unconfirmed one to the
stream's - replays every copy (recompute_copies), and a row whose stream gained or lost a copy
is replayed after the fold moves (settle_stream_changes). dev/docs/DESIGN-provider-streams.md
section 5, dev/changelog/1883.

Two places a replay legitimately differs from the number history produced, both surfaced
rather than absorbed:

  1. **An observation that arrived out of order.** `blend_health_score` gives a stale
     observation zero weight, and a replay in timestamp order never sees one. That makes
     the replay the more honest of the two numbers.
  2. **An observation whose row has since been pruned.** Test retention deletes old
     `ChannelTest` rows, and a deleted row's contribution stays baked into the stored score
     with nothing left to replay it from. `rollback_preview()` reports the shortfall as
     `unledgered` and the confirm dialog says so, because a step-back that silently drops
     those observations' residual would otherwise move the score by an amount nothing on
     screen accounts for. It is small by construction - anything old enough to have been
     pruned is many half-lives back - and a full reset is unaffected, since it reaches "no
     observations count" either way.
"""
import json
import logging
from datetime import datetime
from typing import List

from sqlalchemy import or_

from .fmt_utils import iso_or_none
from .health_score import blend_health_score, observation_weight, set_manual_adjustment

log = logging.getLogger(__name__)

#: `ChannelHealthExclusion.source_kind` - which table (and which column of it) an
#: observation came from. A recording contributes up to TWO observations, so
#: SOURCE_RECORDING and SOURCE_CAPTURE_CORRECTION are separate kinds over the same id.
SOURCE_TEST = 'test'
SOURCE_RECORDING = 'recording'
SOURCE_CAPTURE_CORRECTION = 'capture_correction'
SOURCE_FAILOVER = 'failover'
SOURCE_STALL_DEMOTION = 'stall_demotion'
SOURCE_PLACEHOLDER = 'placeholder'
SOURCE_FAST_DELIVERY = 'fast_delivery'
SOURCE_PLAY = 'play'
SOURCE_PLAY_CLEAN = 'play_clean'

SOURCE_KINDS = (SOURCE_TEST, SOURCE_RECORDING, SOURCE_CAPTURE_CORRECTION,
                SOURCE_FAILOVER, SOURCE_STALL_DEMOTION, SOURCE_PLACEHOLDER,
                SOURCE_FAST_DELIVERY, SOURCE_PLAY, SOURCE_PLAY_CLEAN)

#: The kinds whose source_id is a `recordings.id`. Every other event-sourced kind names a
#: `channel_events.id`, and SOURCE_TEST a `channel_tests.id` - three id spaces, so a
#: teardown matching exclusions by id must name the kinds of the one it is tearing down.
RECORDING_SOURCE_KINDS = (SOURCE_RECORDING, SOURCE_CAPTURE_CORRECTION)


class Observation:
    """One thing that moved (or would move) a channel's health score.

    `excluded` is the stored user decision; `quality` and `weight` are what the replay
    feeds blend_health_score. `label` is UI copy - it is what the confirm dialog and the
    ChannelEvent name, so it has to identify the observation to a human on its own.
    `channel_id` is the channel the row belongs to, which is another channel for an
    observation read through a replacement link; `label` then names it.
    """

    __slots__ = ('kind', 'source_id', 'observed_at', 'quality', 'weight', 'label', 'excluded',
                 'channel_id', 'scope', 'from_copy')

    def __init__(self, kind, source_id, observed_at, quality, weight, label, excluded=False,
                 channel_id=None, scope=None):
        self.kind = kind
        self.source_id = source_id
        self.observed_at = observed_at
        self.quality = quality
        self.weight = weight
        self.label = label
        self.excluded = excluded
        self.channel_id = channel_id
        #: A SCOPE_* value, or None for an observation stored before scopes existed.
        self.scope = scope
        #: True in a ledger that holds this observation because it is a fact about the stream
        #: made on another copy of it; `channel_id` is then that copy.
        self.from_copy = False

    @property
    def key(self):
        return (self.kind, self.source_id)


class _ScoreCarrier:
    """The three columns blend_health_score reads, without a Channel row behind them.

    blend_health_score is pure and takes the channel only to read its current score, so the
    replay hands it a running accumulator instead of mutating the real row mid-loop.
    """

    def __init__(self):
        self.health_score = None
        self.health_score_sample_count = 0
        self.health_score_updated_at = None


def _loads(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw) or {}
    except (ValueError, TypeError):
        return {}


def _stored_instant(breakdown, fallback):
    """The observed_at a blend actually ran with, or `fallback` for a row that stored none."""
    raw = breakdown.get('observed_at')
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            log.warning('Unparseable stored observed_at %r - using the row column instead', raw)
    return fallback


#: Tie-break between observations at the same instant. A recording's capture-quality
#: correction is blended after its own primary observation by construction, so on a tie it
#: must replay after it too - the kind names sort the other way round alphabetically.
_KIND_RANK = {SOURCE_CAPTURE_CORRECTION: 1}


def _ledger_order(o):
    """The order observations are replayed in: by instant, a recording's correction after
    its own primary observation, then a stable tie-break."""
    return (o.observed_at, _KIND_RANK.get(o.kind, 0), o.kind, o.source_id)


def _stored_weight(breakdown, fallback):
    """The source_weight a blend actually ran with, or `fallback` for a row that stored none."""
    weight = breakdown.get('source_weight')
    if isinstance(weight, (int, float)) and weight > 0:
        return float(weight)
    return fallback


def _test_label(test, clock=None):
    """How a ChannelTest is named to a human - in the ledger, a confirm dialog and an event.
    `clock` formats the time; a per-row caller passes one built once (_clock())."""
    label = f'Health check on {(clock or _clock())(test.test_started_at)}'
    if test.quality_score is not None:
        label += f' (scored {test.quality_score}/100)'
    return label


def _clock():
    """format_local with the display timezone and clock format read once, for a loop over
    rows: unbound, each call reads the config twice (dev/changelog/1943 measured 5,517 reads in
    one account delete's score replays)."""
    from .tz_utils import format_local, get_display_tz, is_24h
    tz, h24 = get_display_tz(), is_24h()
    return lambda dt: format_local(dt, tz=tz, h24=h24)


def _chain(channel_id, through_links):
    """[(old channel id, cutoff, old name)] whose observations this channel's score counts
    through a replacement link (app/channel_successors.py::carried_chain), or [] when asked
    for the channel's own observations only."""
    if not through_links:
        return []
    from .channel_successors import carried_chain
    return carried_chain(channel_id)


def copy_labels(channel_id) -> dict:
    """{channel id: label} for the other rows of this channel's stream, the label naming the
    copy and its account for a person ('"TSN 2" on Account B'). Empty for a channel in no
    cluster. Two queries."""
    from . import db
    from .database import Account, Channel
    from .duplicate_streams import same_stream_ids
    ids = same_stream_ids(channel_id)
    if not ids:
        return {}
    rows = (db.session.query(Channel.id, Channel.name, Account.name)
            .outerjoin(Account, Account.id == Channel.account_id)
            .filter(Channel.id.in_(sorted(ids))).all())
    return {cid: f'"{name}"' + (f' on {account}' if account else '') for cid, name, account in rows}


def excluded_keys(channel_id, chain=None, copies=None):
    """{(kind, source_id)} the user has taken out of this channel's score - its own exclusion
    rows, those of every channel its score reads through a replacement link, and those of the
    other copies of its stream. Source ids are table ids that do not repeat across channels,
    so an old channel's exclusions apply as they are (dev/docs/DESIGN-channel-successors.md
    section 6), and a stream's fact excluded on one copy is excluded on all of them: every
    copy reads the one stored observation (dev/docs/DESIGN-provider-streams.md 5.3). A copy's
    exclusion of its own account's observation names a row this channel's ledger never holds."""
    from .database import ChannelHealthExclusion
    if chain is None:
        chain = _chain(channel_id, True)
    if copies is None:
        copies = copy_labels(channel_id)
    ids = [channel_id] + [c[0] for c in chain] + list(copies)
    rows = ChannelHealthExclusion.query.filter(ChannelHealthExclusion.channel_id.in_(ids)).all()
    return {(r.source_kind, r.source_id) for r in rows}


def _event_kinds() -> dict:
    """{ChannelEvent type: (its source kind, how a person reads it)} for every event that is
    a health observation. The one list of them."""
    from .database import (CHANNEL_FAILOVER_HEALTH_OBSERVATION,
                           CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION,
                           CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION,
                           CHANNEL_PLAY_HEALTH_OBSERVATION,
                           CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION,
                           CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION)
    return {
        CHANNEL_FAILOVER_HEALTH_OBSERVATION: (SOURCE_FAILOVER, 'Failed over away from this channel'),
        CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION: (SOURCE_STALL_DEMOTION,
                                                    'Moved off this channel for stalling'),
        CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION: (SOURCE_PLACEHOLDER,
                                                 'Served a provider placeholder clip'),
        CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION: (SOURCE_FAST_DELIVERY,
                                                   'Delivered faster than real time'),
        CHANNEL_PLAY_HEALTH_OBSERVATION: (SOURCE_PLAY,
                                          'An IPTV player left this channel after its stream went bad'),
        CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION: (SOURCE_PLAY_CLEAN,
                                                'An IPTV player watched this channel'),
    }


def observation_ledger(channel_id, cfg, *, through_links=True) -> List[Observation]:
    """Every observation that has ever been blended into this channel's score, oldest first.

    With `through_links` (the default, and what every score replay reads), a channel that
    replaced another with its health history carried also counts that channel's observations
    up to the accept, and so on down the chain (dev/docs/DESIGN-channel-successors.md
    section 6). Off, it is the channel's own rows only, which is what moving them at a delete
    reads.

    It also holds every SCOPE_STREAM observation made on another copy of this channel's
    stream, labeled with the copy it was made on. A copy's own replacement chain is not read:
    what a copy's predecessor saw was never observed on this stream's current rows.

    Fixed query count regardless of how many observations a channel has - three queries over
    the chain's and the copies' ids, plus one per hop to find the chain and two to find the
    copies, none of them per row (CLAUDE.md, no hidden I/O in per-row loops).
    """
    from .database import ChannelEvent, ChannelTest, Recording
    from .stream_outcome import reaches_copies
    format_local = _clock()

    chain = _chain(channel_id, through_links)
    own_ids = [channel_id] + [c[0] for c in chain]
    cutoffs = {c[0]: c[1] for c in chain}
    names = {c[0]: c[2] for c in chain}
    # A channel's own rows only (through_links off) are just that: no chain and no copies.
    copies = copy_labels(channel_id) if through_links else {}
    for cid in own_ids:
        copies.pop(cid, None)       # a predecessor that is also a copy is read as the chain's
    ids = own_ids + list(copies)
    excluded = excluded_keys(channel_id, chain, copies)
    obs: List[Observation] = []

    # A test that was never blended (CANCELLED, or still running) carries no quality_score,
    # which is exactly the "this one never counted" marker - see score_test_quality. A test
    # kept out from the start (not_counted, dev/changelog/2203) is no observation either: one
    # from before that rule still carries the quality it was blended with.
    tests = (ChannelTest.query
             .filter(ChannelTest.channel_id.in_(ids),
                     ChannelTest.quality_score.isnot(None),
                     ChannelTest.not_counted.is_(None))
             .all())
    for t in tests:
        breakdown = _loads(t.blend_breakdown)
        weight = _stored_weight(breakdown, observation_weight(t.duration_seconds, cfg))
        obs.append(Observation(
            SOURCE_TEST, t.id, t.test_started_at, t.quality_score, weight,
            _test_label(t, format_local), (SOURCE_TEST, t.id) in excluded, t.channel_id,
            t.scope))

    # Either column alone is enough: the correction can exist on a row whose primary
    # observation was never written (its channel had already been re-observed by the time
    # postprocessing finished), and the primary exists long before the correction does.
    recordings = (Recording.query
                  .filter(Recording.channel_id.in_(ids))
                  .filter(or_(Recording.health_quality_score.isnot(None),
                              Recording.capture_quality_breakdown.isnot(None)))
                  .all())
    for r in recordings:
        # The column fallback serves only rows that stored no instant of their own; for them
        # it is the best guess on record, never the blend's real time.
        column_instant = r.completed_at or r.start_time
        if r.health_quality_score is not None:
            breakdown = _loads(r.health_blend_breakdown)
            observed_at = _stored_instant(breakdown, column_instant)
            quality_breakdown = _loads(r.health_quality_breakdown)
            share = quality_breakdown.get('member_share')
            duration = r.duration_seconds
            if isinstance(share, dict) and 'duration_seconds' in share:
                duration = share['duration_seconds']
            weight = _stored_weight(breakdown, observation_weight(duration, cfg))
            obs.append(Observation(
                SOURCE_RECORDING, r.id, observed_at, r.health_quality_score, weight,
                f'Recording "{r.name}" on {format_local(observed_at)} '
                f'(scored {r.health_quality_score}/100)',
                (SOURCE_RECORDING, r.id) in excluded, r.channel_id, breakdown.get('scope')))
        correction = _loads(r.capture_quality_breakdown)
        if correction.get('final') is not None:
            # The correction stores no blend_breakdown; its weight is in its own breakdown, or
            # for a row that predates that, the config constant it was read from. Its instant
            # is stored there too; an older row falls back to analysis_completed_at, taken just
            # before the blend ran.
            rs_cfg = cfg.get('channel_testing', {}).get('recording_score', {})
            correction_at = _stored_instant(
                correction, r.analysis_completed_at or column_instant)
            obs.append(Observation(
                SOURCE_CAPTURE_CORRECTION, r.id, correction_at,
                correction['final'],
                _stored_weight(correction, float(rs_cfg.get('capture_quality_source_weight', 1.0))),
                f'Post-process check of recording "{r.name}" on {format_local(correction_at)} '
                f'(scored {correction["final"]}/100)',
                (SOURCE_CAPTURE_CORRECTION, r.id) in excluded, r.channel_id,
                correction.get('scope')))

    event_kinds = _event_kinds()
    events = (ChannelEvent.query
              .filter(ChannelEvent.channel_id.in_(ids),
                      ChannelEvent.event_type.in_(list(event_kinds)))
              .all())
    for e in events:
        kind, prose = event_kinds[e.event_type]
        extra = _loads(e.extra_data)
        quality = extra.get('quality')
        if quality is None:
            continue
        breakdown = extra.get('blend_breakdown') or {}
        weight = _stored_weight(breakdown, 1.0)
        obs.append(Observation(
            kind, e.id, e.timestamp, quality, weight,
            f'{prose} on {format_local(e.timestamp)} (scored {quality}/100)',
            (kind, e.id) in excluded, e.channel_id, extra.get('scope')))

    # A NULL timestamp cannot be ordered against a real one and would crash the sort; such a
    # row also cannot be placed in the replay, so it is dropped rather than guessed at.
    obs = [o for o in obs if o.observed_at is not None]
    # Another copy's observation counts here only when it is a fact about the stream.
    obs = [o for o in obs if o.channel_id not in copies or reaches_copies(o.scope)]
    # An old channel's observations count up to the accept and no further: a recording that
    # was already running when it was replaced finishes onto the old channel's own score.
    obs = [o for o in obs
           if o.channel_id not in cutoffs or o.observed_at <= cutoffs[o.channel_id]]
    for o in obs:
        if o.channel_id in names:
            o.label = f'{o.label} - on "{names[o.channel_id]}", which this channel replaced'
        elif o.channel_id in copies:
            o.label = f'{o.label} - on {copies[o.channel_id]}, a copy of the same stream'
            o.from_copy = True
    obs.sort(key=_ledger_order)
    return obs


def replay(ledger, cfg):
    """(score, sample_count, updated_at) from the observations in `ledger` that count.

    Returns (None, 0, None) when nothing counts - which is the whole point of a reset: a
    channel with no observations has no score, exactly as one that has never been tested.
    """
    carrier = _ScoreCarrier()
    counted = 0
    for o in ledger:
        if o.excluded:
            continue
        score, count, updated_at, _ = blend_health_score(
            carrier, o.quality, o.observed_at, o.weight, cfg)
        carrier.health_score = score
        carrier.health_score_sample_count = count
        carrier.health_score_updated_at = updated_at
        counted += 1
    if not counted:
        return None, 0, None
    return (carrier.health_score, carrier.health_score_sample_count,
            carrier.health_score_updated_at)


def recompute_failure_streak(channel_id, excluded=None):
    """`Channel.consecutive_test_failures` from the tests that still count.

    Recomputed rather than left alone, because it is a second score-adjacent signal
    (health_score.py::channel_failing_reason rule 2): a channel whose score was reset but
    whose streak still reads 3 is still reported as failing, which is the number-nobody-can-
    explain this feature exists to remove. Mirrors apply_test_health_observation's own rule -
    CANCELLED tests neither extend nor break a streak, so they are skipped entirely.
    """
    from .database import ChannelTest, TEST_STATUS_CANCELLED, TEST_STATUS_FAILED
    from .stream_outcome import reaches_copies
    # Over the same replacement chain and cutoffs as the score, since it is replayed beside it
    # (dev/docs/DESIGN-channel-successors.md section 6), and over the stream's facts from the
    # other copies, as the score is: the streak follows the scope.
    chain = _chain(channel_id, True)
    cutoffs = {c[0]: c[1] for c in chain}
    copies = set(copy_labels(channel_id)) - {channel_id} - set(cutoffs)
    if excluded is None:
        excluded = excluded_keys(channel_id, chain)
    tests = (ChannelTest.query
             .filter(ChannelTest.channel_id.in_([channel_id] + list(cutoffs) + sorted(copies)),
                     ChannelTest.quality_score.isnot(None),
                     ChannelTest.not_counted.is_(None))
             .order_by(ChannelTest.test_started_at.desc(), ChannelTest.id.desc())
             .all())
    streak = 0
    for t in tests:
        if t.channel_id in cutoffs and t.test_started_at > cutoffs[t.channel_id]:
            continue
        if t.channel_id in copies and not reaches_copies(t.scope):
            continue
        if t.status == TEST_STATUS_CANCELLED:
            continue
        if (SOURCE_TEST, t.id) in excluded:
            continue
        if t.status == TEST_STATUS_FAILED:
            streak += 1
        else:
            break
    return streak


def _rewrite_from_ledger(channel, ledger, cfg):
    """Replay `ledger` onto `channel`'s score columns and failure streak.

    Returns (score_before, score_after, observations_counted). The one place a replay
    result is written to the row, so the three writers below cannot drift on which columns
    a recompute owns.
    """
    from .stream_outcome import reaches_copies
    score, count, updated_at = replay(ledger, cfg)
    before = channel.health_score
    channel.health_score = score
    channel.health_score_sample_count = count
    channel.health_score_updated_at = updated_at
    channel.stream_observed = any(reaches_copies(o.scope) and not o.excluded for o in ledger)
    channel.consecutive_test_failures = recompute_failure_streak(
        channel.id, excluded={o.key for o in ledger if o.excluded})
    _rewrite_stream_score(channel, cfg)
    return before, score, count


def stream_ledger(provider_channel_id, cfg) -> List[Observation]:
    """Every observation that is a fact about this provider channel's stream, oldest first:
    the SCOPE_STREAM ones made on each row that carries it, with a person's exclusions from
    any of those rows applied. What the stream's own score counts.

    Built from the carriers' own rows and never from one carrier's score ledger, which also
    reads its replacement chain: a row that replaced another row of the same stream would
    otherwise give a different list than the stream's other rows do. A handful of queries
    per carrier."""
    from . import db
    from .database import Channel, ChannelHealthExclusion
    from .stream_outcome import reaches_copies
    carriers = [cid for (cid,) in db.session.query(Channel.id).filter(
        Channel.provider_channel_id == provider_channel_id).order_by(Channel.id)]
    if not carriers:
        return []
    excluded = {(r.source_kind, r.source_id) for r in ChannelHealthExclusion.query.filter(
        ChannelHealthExclusion.channel_id.in_(carriers))}
    obs = []
    for cid in carriers:
        for o in observation_ledger(cid, cfg, through_links=False):
            if reaches_copies(o.scope):
                o.excluded = o.key in excluded
                obs.append(o)
    obs.sort(key=_ledger_order)
    return obs


def _rewrite_stream_score(channel, cfg) -> None:
    """Replay the stream's score onto `channel`'s provider channel. Beside every rewrite of
    a row's score, so a change that moves one is never left out of the other; rewriting it
    once per carrier of one stream writes the same number each time."""
    from . import db
    from .database import ProviderChannel
    if channel.provider_channel_id is None:
        return
    stream = db.session.get(ProviderChannel, channel.provider_channel_id)
    if stream is None:
        return
    db.session.flush()
    score, count, updated_at = replay(stream_ledger(stream.id, cfg), cfg)
    stream.health_score = score
    stream.health_score_sample_count = count
    stream.health_score_updated_at = updated_at


def keep_stream_history(channel_ids=None, account_id=None, going=None) -> int:
    """Before channel rows are deleted, move what they observed about their STREAM onto a
    row of the same provider channel that is staying: the SCOPE_STREAM health checks, the
    stream-scoped observation events, and a person's exclusions of either. A fact about the
    stream is the channel's, and it used to go with whichever account's row it happened to
    be made on (dev/changelog/2042). Each keeps its carrier stamp, so it still says which
    account read the stream.

    `channel_ids` names the rows going, or `account_id` every row of an account that is;
    `going` is every id the whole delete takes when `channel_ids` is one chunk of it. A row
    whose stream no other account carries keeps nothing, and neither does an observation
    that is its account's own or unconfirmed. A recording's observation stays with the
    recording. Call it in the delete's unit, before the rows go and before
    duplicate_streams.queue_rescores_for_deleted(), whose replay of the rows that stay then
    reads what moved. Does not commit. Returns how many observations moved."""
    from . import db
    from .database import (Channel, ChannelEvent, ChannelHealthExclusion, ChannelTest,
                           SCOPE_STREAM)
    from .db_utils import chunked
    from .stream_outcome import reaches_copies
    observed = db.session.query(Channel.id, Channel.provider_channel_id).filter(
        Channel.stream_observed, Channel.provider_channel_id.isnot(None))
    if account_id is not None:
        leaving = dict(observed.filter(Channel.account_id == account_id).all())
        gone = None
    else:
        ids = {int(c) for c in channel_ids or () if c is not None}
        leaving = {cid: pc for cid, pc in observed.all() if cid in ids}
        gone = ids | {int(c) for c in going or () if c is not None}
    if not leaving:
        return 0
    # The row each stream's history goes to: the copy the fold keeps among those staying,
    # else the lowest id.
    target = {}
    for chunk in chunked(sorted(set(leaving.values())), 900):
        staying = db.session.query(Channel.provider_channel_id, Channel.id,
                                   Channel.is_duplicate_loser).filter(
            Channel.provider_channel_id.in_(chunk))
        if account_id is not None:
            staying = staying.filter(Channel.account_id != account_id)
        for pc_id, cid, loser in staying.order_by(Channel.is_duplicate_loser.desc(),
                                                  Channel.id.desc()):
            if gone is None or cid not in gone:
                target[pc_id] = cid         # the last one wins: kept copy, lowest id
    moves = {cid: target[pc] for cid, pc in leaving.items() if pc in target}
    if not moves:
        return 0

    def _move(model, rows):
        by_target = {}
        for row_id, channel_id in rows:
            by_target.setdefault(moves[channel_id], []).append(row_id)
        for to, row_ids in by_target.items():
            for piece in chunked(sorted(row_ids), 900):
                db.session.query(model).filter(model.id.in_(piece)).update(
                    {model.channel_id: to}, synchronize_session=False)
        return sum(len(v) for v in by_target.values())

    event_kinds = _event_kinds()
    moved_keys, tests, events = set(), [], []
    for chunk in chunked(sorted(moves), 900):
        for test_id, channel_id in db.session.query(ChannelTest.id, ChannelTest.channel_id).filter(
                ChannelTest.channel_id.in_(chunk), ChannelTest.scope == SCOPE_STREAM):
            tests.append((test_id, channel_id))
            moved_keys.add((SOURCE_TEST, test_id))
        for event_id, channel_id, event_type, extra in db.session.query(
                ChannelEvent.id, ChannelEvent.channel_id, ChannelEvent.event_type,
                ChannelEvent.extra_data).filter(
                ChannelEvent.channel_id.in_(chunk),
                ChannelEvent.event_type.in_(list(event_kinds))):
            if reaches_copies(_loads(extra).get('scope')):
                events.append((event_id, channel_id))
                moved_keys.add((event_kinds[event_type][0], event_id))
    exclusions = []
    for chunk in chunked(sorted(moves), 900):
        for row_id, channel_id, kind, source_id in db.session.query(
                ChannelHealthExclusion.id, ChannelHealthExclusion.channel_id,
                ChannelHealthExclusion.source_kind, ChannelHealthExclusion.source_id).filter(
                ChannelHealthExclusion.channel_id.in_(chunk)):
            if (kind, source_id) in moved_keys:
                exclusions.append((row_id, channel_id))
    count = _move(ChannelTest, tests) + _move(ChannelEvent, events)
    _move(ChannelHealthExclusion, exclusions)
    if count:
        log.info('Health history: %d observation(s) about a stream were kept on another '
                 'account\'s row of it as %d row(s) were deleted', count, len(moves))
    return count


def rehome_rows(channel_ids) -> dict:
    """Move what these channel rows hold of their channels' past to the row that stays for
    each channel, before they are deleted: every check, every timeline event but a change of
    the row's own address, the exclusions that go with them, finished recordings and their
    segments, plays, a group's events, rule picks and accepted replacements.

    For a curated-list account becoming a lineup (app/lineup_conversion.py). Its rows could
    open nothing of their own, so what they observed was observed through a subscription and
    is the channel's history; keep_stream_history(), which an ordinary delete calls, moves
    only what is known to be about the stream. An observation that names its carrier goes to
    that account's row of the channel, anything else to the row the fold would keep among
    those staying. A row that was itself replaced is left to
    channel_successors.before_channel_delete(), which carries its history down its own link.

    Nothing is moved for a channel with no other row. Queues the replay of every score that
    gained history. Does not commit. Returns {'moves': {row: row it went to}, 'checks',
    'checks_left', 'replacements', 'replacements_left'}."""
    from . import db, duplicate_streams
    from .database import (CHANNEL_NEEDING_STATUSES, CHANNEL_URL_CHANGED, Channel, ChannelEvent,
                           ChannelGroupEvent, ChannelHealthExclusion, ChannelReplacement,
                           ChannelTest, OutputFeedPlay, OutputFeedPlayStretch, Recording,
                           RecordingSegment, RuleMatch)
    from .db_utils import chunked
    going = {int(c) for c in channel_ids}
    stream = {}
    for chunk in chunked(sorted(going), 900):
        stream.update(db.session.query(Channel.id, Channel.provider_channel_id).filter(
            Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None)).all())
    first, on_account = {}, {}
    for chunk in chunked(sorted(set(stream.values())), 900):
        for pc_id, cid, account_id in db.session.query(
                Channel.provider_channel_id, Channel.id, Channel.account_id).filter(
                Channel.provider_channel_id.in_(chunk)).order_by(
                Channel.hidden, duplicate_streams.unlisted_expr(),
                Channel.health_score.desc(), Channel.id):
            if cid not in going:
                first.setdefault(pc_id, cid)
                on_account.setdefault((pc_id, account_id), cid)
    replaced = {cid for (cid,) in db.session.query(ChannelReplacement.old_channel_id).filter(
        ChannelReplacement.old_channel_id.isnot(None)) if cid in going}
    moves = {cid: first[pc] for cid, pc in stream.items() if pc in first and cid not in replaced}
    out = {'moves': moves, 'checks': 0, 'checks_left': 0, 'replacements': 0,
           'replacements_left': 0}

    def _repoint(model, pairs):
        table = model.__table__
        for piece in chunked(pairs, 5000):
            db.session.execute(
                table.update().where(table.c.id == db.bindparam('b_id'))
                .values(channel_id=db.bindparam('b_to')),
                [{'b_id': row_id, 'b_to': to} for row_id, to in piece])

    def _target(channel_id, carrier):
        return on_account.get((stream[channel_id], carrier), moves[channel_id])

    event_kinds = _event_kinds()
    gained, moved_keys = set(), {}
    tests, events, others = [], [], {}
    mine = sorted(moves)
    live = db.select(Recording.id).where(Recording.status.in_(CHANNEL_NEEDING_STATUSES))
    for chunk in chunked(mine, 900):
        for row_id, cid, carrier in db.session.query(
                ChannelTest.id, ChannelTest.channel_id, ChannelTest.carrier_account_id).filter(
                ChannelTest.channel_id.in_(chunk)):
            to = _target(cid, carrier)
            tests.append((row_id, to))
            moved_keys[(SOURCE_TEST, row_id)] = to
        for row_id, cid, carrier, event_type in db.session.query(
                ChannelEvent.id, ChannelEvent.channel_id, ChannelEvent.carrier_account_id,
                ChannelEvent.event_type).filter(
                ChannelEvent.channel_id.in_(chunk),
                ChannelEvent.event_type != CHANNEL_URL_CHANGED):
            to = _target(cid, carrier)
            events.append((row_id, to))
            if event_type in event_kinds:
                moved_keys[(event_kinds[event_type][0], row_id)] = to
        for row_id, cid in db.session.query(Recording.id, Recording.channel_id).filter(
                Recording.channel_id.in_(chunk),
                Recording.status.notin_(CHANNEL_NEEDING_STATUSES)):
            others.setdefault(Recording, []).append((row_id, moves[cid]))
            gained.add(moves[cid])
            for kind in RECORDING_SOURCE_KINDS:
                moved_keys[(kind, row_id)] = moves[cid]
        for row_id, cid, carrier in db.session.query(
                RecordingSegment.id, RecordingSegment.channel_id,
                RecordingSegment.carrier_account_id).filter(
                RecordingSegment.channel_id.in_(chunk),
                RecordingSegment.recording_id.notin_(live)):
            others.setdefault(RecordingSegment, []).append((row_id, _target(cid, carrier)))
        for model in (ChannelGroupEvent, OutputFeedPlay, OutputFeedPlayStretch):
            others.setdefault(model, []).extend(
                (row_id, moves[cid]) for row_id, cid in db.session.query(
                    model.id, model.channel_id).filter(model.channel_id.in_(chunk)))
        others.setdefault(RuleMatch, []).extend(
            (row_id, moves[cid]) for row_id, cid in db.session.query(
                RuleMatch.id, RuleMatch.channel_id).filter(
                RuleMatch.channel_id.in_(chunk),
                db.or_(RuleMatch.recording_id.is_(None), RuleMatch.recording_id.notin_(live))))
    gained.update(moved_keys.values())
    _repoint(ChannelTest, tests)
    _repoint(ChannelEvent, events)
    for model, pairs in others.items():
        _repoint(model, pairs)
    out['checks'] = len(tests)

    held, kept, drop = set(), [], []
    for chunk in chunked(sorted(going | set(moved_keys.values())), 900):
        for row_id, cid, kind, source_id in db.session.query(
                ChannelHealthExclusion.id, ChannelHealthExclusion.channel_id,
                ChannelHealthExclusion.source_kind, ChannelHealthExclusion.source_id).filter(
                ChannelHealthExclusion.channel_id.in_(chunk)).order_by(ChannelHealthExclusion.id):
            if cid in going:
                kept.append((row_id, (kind, source_id)))
            else:
                held.add((cid, kind, source_id))
    pairs = []
    for row_id, key in kept:
        to = moved_keys.get(key)
        if to is None or (to,) + key in held:
            drop.append(row_id)     # its observation is gone, or the row that stays says it
        else:
            held.add((to,) + key)
            pairs.append((row_id, to))
    for piece in chunked(drop, 900):
        ChannelHealthExclusion.query.filter(ChannelHealthExclusion.id.in_(piece)).delete(
            synchronize_session=False)
    _repoint(ChannelHealthExclusion, pairs)

    for chunk in chunked(sorted(going), 900):
        for link in ChannelReplacement.query.filter(ChannelReplacement.new_channel_id.in_(chunk)):
            to = moves.get(link.new_channel_id)
            if to is None or to == link.old_channel_id:
                out['replacements_left'] += 1
                continue
            link.new_channel_id = to
            gained.add(to)
            out['replacements'] += 1
        out['checks_left'] += db.session.query(db.func.count(ChannelTest.id)).filter(
            ChannelTest.channel_id.in_(chunk)).scalar() or 0
    db.session.flush()
    duplicate_streams.queue_rescores(gained)
    # Rows loaded before the bulk updates would take what just moved with them when the
    # account's cascade runs.
    for key, obj in list(db.session.identity_map.items()):
        if isinstance(obj, Channel) and key[1][0] in going:
            db.session.expire(obj, ['tests', 'events', 'health_exclusions'])
    return out


def backfill_stream_scores(cfg) -> int:
    """Give every provider channel somebody has observed its stream's score, for a database
    that just gained the column (channel_answers.backfill(), migration 181). A replay from
    the stored observations, so running it again writes the same numbers. Commits in its own
    retried units of 200 channels. Returns how many channels were replayed."""
    from . import db
    from .database import Channel
    from .db_utils import retry_on_locked
    from sqlalchemy import func
    firsts = [cid for (cid,) in db.session.query(func.min(Channel.id))
              .filter(Channel.stream_observed, Channel.provider_channel_id.isnot(None))
              .group_by(Channel.provider_channel_id)]

    @retry_on_locked()
    def _replay_and_commit(batch):
        for channel in Channel.query.filter(Channel.id.in_(batch)).order_by(Channel.id):
            _rewrite_stream_score(channel, cfg)
        db.session.commit()

    for i in range(0, len(firsts), 200):
        _replay_and_commit(firsts[i:i + 200])
    return len(firsts)


def rollback_preview(channel, cfg):
    """What the two rollback actions would do to `channel` right now, for the UI.

    Both numbers the confirm dialogs promise are computed here rather than in the template,
    so the sentence the user approves is produced by the same replay that will run.
    """
    from .channel_groups import effective_score

    ledger = observation_ledger(channel.id, cfg)
    counting = [o for o in ledger if not o.excluded]
    adjustment = channel.manual_health_adjustment or 0

    # Observations the stored score counted but nothing can replay - a pruned ChannelTest,
    # almost always. Reported so a step-back's projected number is explainable rather than
    # merely correct: silently dropping their residual is the number-nobody-can-account-for
    # this whole feature exists to remove.
    stored_count = channel.health_score_sample_count or 0
    preview = {
        'available': len(counting),
        'excluded_count': len(ledger) - len(counting),
        'unledgered': max(0, stored_count - len(ledger)),
        'manual_adjustment': adjustment,
        # How many recordings the counting observations came from. One recording usually
        # leaves two (scored as it finished, corrected once its capture was analyzed), so
        # an observation count alone read as two recordings (dev/changelog/1271).
        'recordings': len({o.source_id for o in counting if o.kind in RECORDING_SOURCE_KINDS}),
        'current_score': None if channel.health_score is None else int(round(channel.health_score)),
        'current_effective': effective_score(channel) if channel.health_score is not None else None,
        'next': None,
        # How many other copies of this stream a reset would also move: those that read the
        # stream's facts this channel's ledger holds (dev/changelog/1883).
        'copies': _copies_moved(channel, counting),
    }
    if counting:
        newest = counting[-1]
        newest.excluded = True          # `ledger` is this call's own list, never shared
        score, count, _ = replay(ledger, cfg)
        preview['next'] = {
            'kind': newest.kind,
            'source_id': newest.source_id,
            'label': newest.label,
            'score_after': None if score is None else int(round(score)),
            'observations_after': count,
            'copies': _copies_moved(channel, [newest]),
        }
    return preview


def _copies_moved(channel, observations) -> int:
    """How many other copies of `channel`'s stream read at least one of `observations`: all
    of them when any is a fact about the stream, none otherwise. One COUNT, and only then."""
    from .duplicate_streams import same_stream_ids
    from .stream_outcome import reaches_copies
    if not any(reaches_copies(o.scope) for o in observations):
        return 0
    return len(same_stream_ids(channel.id))


def recompute_copies(channel, cfg, reason: str) -> int:
    """Replay the score of every other copy of `channel`'s stream, after a stream-scoped
    observation they all read was excluded, deleted or raised. Mutates and adds; does NOT
    commit - it rides the caller's unit, so the change and every score it moves land together.

    Unlike recompute_in_place this always takes the ledger, down to no score at all: the copy's
    ledger held the observation a moment ago, so "nothing left to replay" here means the copy's
    whole score was that observation. Each copy whose number moved gets its own
    CHANNEL_HEALTH_RECOMPUTED line saying why. Returns how many copies there were."""
    from .duplicate_streams import stream_copy_rows
    copies = stream_copy_rows(channel)
    for copy in copies:
        _replay_and_note(copy, cfg, reason)
    return len(copies)


def _moved(before, after) -> bool:
    if before is None or after is None:
        return before is not after
    return abs(before - after) >= 0.005


def _replay_and_note(channel, cfg, reason: str) -> bool:
    """Rewrite one channel from its ledger because the facts about its stream that it reads
    have changed, and when its number moved, say so on its timeline. Returns whether it moved.

    The line names how many observations the old number counted that the new one does not.
    Two things are in that count and nothing stored can tell them apart afterwards: facts
    about a stream this channel no longer reads, and older observations of its own whose
    records retention has pruned, which no replay can carry (the module docstring's second
    case). When nothing on record is left to count the score is gone and the line says that
    too, rather than leaving a number built on facts this channel no longer reads."""
    samples_before = channel.health_score_sample_count
    ledger = observation_ledger(channel.id, cfg)
    dropped = max(0, (samples_before or 0) - len(ledger))
    before, score, count = _rewrite_from_ledger(channel, ledger, cfg)
    if not _moved(before, score):
        return False
    _note_recompute(channel, reason, before, score, count, samples_before, dropped)
    return True


def replay_and_note(channel, cfg, reason: str) -> bool:
    """_replay_and_note() for a module that changed which of a channel's observations count
    without going through this one (event_channels.replay_marked()). Mutates and adds; does NOT
    commit."""
    return _replay_and_note(channel, cfg, reason)


def _note_recompute(channel, reason, before, score, count, samples_before, dropped=0):
    """The one CHANNEL_HEALTH_RECOMPUTED line every replay that is not a rollback writes, and
    the dict its caller returns."""
    from . import db
    from .database import ChannelEvent, CHANNEL_HEALTH_RECOMPUTED
    if count:
        detail = (f'Health score recomputed from the {count} observation'
                  f'{"s" if count != 1 else ""} on record - {reason}, '
                  f'{_score_words(before, score)}')
    else:
        detail = (f'Health score cleared - {reason}, and no observation on record is left to '
                  f'count, {_score_words(before, score)}')
    if dropped:
        detail += (f' ({dropped} observation{"s" if dropped != 1 else ""} it counted before no '
                   f'longer count{"s" if dropped == 1 else ""}: facts about a stream it no '
                   f'longer reads, or older ones whose records retention has deleted)')
    db.session.add(ChannelEvent(
        channel_id=channel.id, timestamp=datetime.utcnow(),
        event_type=CHANNEL_HEALTH_RECOMPUTED, detail=detail,
        extra_data=json.dumps({
            'reason': reason, 'score_before': before, 'score_after': score,
            'observations_counted': count, 'sample_count_before': samples_before,
            'no_longer_counted': dropped,
        })))
    return {'detail': detail, 'score_before': before, 'score_after': score,
            'observations_counted': count, 'sample_count_before': samples_before}


def raise_scope(kind, source_id, scope, cfg):
    """Settle an unconfirmed observation as the stream's or the account's, and replay what
    that changes. Mutates and adds; does NOT commit. Returns the observation's channel, or
    None when the observation is gone.

    The scope lives where the observation does: `ChannelTest.scope`, a `ChannelEvent`'s
    `extra_data`, a recording's own blend breakdown. Raised to the stream's, the observation
    enters every other copy's ledger at the instant it happened, so each copy is replayed;
    the row it happened on already counted it and is left alone. Raised to the account's,
    no number moves. Anything but an unconfirmed observation is refused: a scope is written
    once and raised at most once."""
    from . import db
    from .database import (Channel, ChannelEvent, ChannelTest, Recording, SCOPE_ACCOUNT,
                           SCOPE_STREAM, SCOPE_UNCONFIRMED)
    if scope not in (SCOPE_STREAM, SCOPE_ACCOUNT):
        raise ValueError(f'an observation is raised to the stream or the account, not {scope!r}')

    def _check(current):
        if current != SCOPE_UNCONFIRMED:
            raise ValueError(f'{kind} {source_id} is {current!r}, not unconfirmed')

    if kind == SOURCE_TEST:
        row = db.session.get(ChannelTest, source_id)
        if row is None:
            return None
        _check(row.scope)
        row.scope = scope
    elif kind == SOURCE_RECORDING:
        row = db.session.get(Recording, source_id)
        if row is None:
            return None
        breakdown = _loads(row.health_blend_breakdown)
        _check(breakdown.get('scope'))
        row.health_blend_breakdown = json.dumps(dict(breakdown, scope=scope))
    elif kind in (SOURCE_FAILOVER, SOURCE_STALL_DEMOTION, SOURCE_PLAY):
        row = db.session.get(ChannelEvent, source_id)
        if row is None:
            return None
        extra = _loads(row.extra_data)
        _check(extra.get('scope'))
        row.extra_data = json.dumps(dict(extra, scope=scope))
    elif kind in (SOURCE_CAPTURE_CORRECTION, SOURCE_PLACEHOLDER, SOURCE_FAST_DELIVERY,
                  SOURCE_PLAY_CLEAN):
        raise ValueError(f'a {kind} observation is always the stream\'s')
    else:
        raise ValueError(f'unknown observation kind {kind!r}')

    channel = db.session.get(Channel, row.channel_id) if row.channel_id is not None else None
    if channel is None:
        return None
    if scope == SCOPE_STREAM:
        channel.stream_observed = True
        db.session.flush()
        # The row it happened on already counted it; the stream's own score had not.
        _rewrite_stream_score(channel, cfg)
        recompute_copies(channel, cfg, 'a failure on another copy of this stream was confirmed '
                                       'as the stream\'s on a second account')
    return channel


def settle_owed_after_request(logger) -> None:
    """A request that moved the duplicate fold may have queued score replays for streams that
    gained or lost a copy (duplicate_streams._queue_rescores flags `g`). They run once the
    request's own commit is in - after the response is built (app/__init__.py), or at the end
    of a long job's body (app/long_jobs.py) - and never fail it: a row left queued is replayed
    by the next sync or the next start (dev/changelog/1883). The guide's re-resolve after a merge
    of provider channels is owed the same way (epg_sources.settle_owed_guides(),
    dev/changelog/2039)."""
    from flask import g
    from . import db
    if g.pop('health_rescore_queued', False):
        try:
            settle_stream_changes()
        except Exception:  # noqa: BLE001 - the request's own work is already committed
            db.session.rollback()
            logger.exception('Health scores: the recompute owed after a change of copies '
                             'failed and stays queued for the next sync or start')
    if g.pop('guide_resolve_queued', False):
        from . import epg_sources
        try:
            epg_sources.settle_owed_guides()
        except Exception:  # noqa: BLE001 - the request's own work is already committed
            db.session.rollback()
            logger.exception('EPG: the choice of guide source owed after a merge of provider '
                             'channels failed and stays owed for the next import or start')


def settle_stream_changes(cfg=None, resumed: bool = False) -> int:
    """Replay every channel the duplicate fold queued because its stream gained or lost a copy
    somebody has observed (duplicate_streams.recompute, HealthRescorePending). Commits, in its
    own retried units, each deleting the rows it has replayed - so a crash leaves exactly the
    channels still owed, and running it again is a replay, never an increment.

    `resumed` is the start-up call: anything found then was queued by a run that stopped
    before replaying it, or by a change made outside any request, and it says so. Returns how
    many channels were replayed (a queued channel that has since been deleted is not one)."""
    from . import db
    from .config import load_config
    from .database import Channel, HealthRescorePending
    from .db_utils import retry_on_locked

    pending = [cid for (cid,) in db.session.query(HealthRescorePending.channel_id)
               .order_by(HealthRescorePending.channel_id)]
    if not pending:
        return 0
    if resumed:
        log.warning('Health scores: %d channel(s) were still owed a recompute after their '
                    'stream gained or lost a copy - the run that queued them stopped, or was '
                    'not one that could do it, before they were recomputed. Recomputing them '
                    'now.', len(pending))
    cfg = cfg if cfg is not None else load_config()
    reason = 'its stream gained or lost a copy on another account'

    @retry_on_locked()
    def _settle(batch):
        channels = Channel.query.filter(Channel.id.in_(batch)).order_by(Channel.id).all()
        moved = sum(_replay_and_note(channel, cfg, reason) for channel in channels)
        HealthRescorePending.query.filter(
            HealthRescorePending.channel_id.in_(batch)).delete(synchronize_session=False)
        db.session.commit()
        return len(channels), moved

    replayed = moved = 0
    for i in range(0, len(pending), 200):
        n, m = _settle(pending[i:i + 200])
        replayed, moved = replayed + n, moved + m
    log.info('Health scores: recomputed %d channel(s) whose stream gained or lost a copy; '
             '%d score(s) moved', replayed, moved)
    return replayed


def _score_words(before, after):
    """"health score 34 -> 61", in the one spelling every rollback event uses."""
    b = 'none' if before is None else f'{before:.0f}'
    a = 'none' if after is None else f'{after:.0f}'
    return f'health score {b} -> {a}'


def apply_rollback(channel, action, cfg):
    """Exclude observations and rewrite the score. Mutates and adds; does NOT commit.

    The caller owns the commit so the whole read-modify-write stays inside one
    `retry_on_locked` unit (CLAUDE.md). `action` is 'reset' or 'step_back'.

    Returns a dict describing what happened, or None when there was nothing left to unwind.
    """
    from . import db
    from .database import ChannelEvent, ChannelHealthExclusion, CHANNEL_HEALTH_ROLLBACK

    ledger = observation_ledger(channel.id, cfg)
    counting = [o for o in ledger if not o.excluded]
    if not counting:
        return None

    if action == 'reset':
        targets = list(counting)
    else:
        targets = [counting[-1]]

    # A fact read from another copy is excluded on the row it was observed on, where it
    # lives and dies with the observation: stored on this channel it would come back for the
    # other copies the day this one left the stream or was deleted.
    now = datetime.utcnow()
    for o in targets:
        db.session.add(ChannelHealthExclusion(
            channel_id=o.channel_id if o.from_copy else channel.id,
            source_kind=o.kind, source_id=o.source_id, excluded_at=now, action=action))
        o.excluded = True

    before, score, count = _rewrite_from_ledger(channel, ledger, cfg)

    # A fact about the stream is read by every copy, so taking it out moves them all.
    from .stream_outcome import reaches_copies
    copies = 0
    if any(reaches_copies(o.scope) for o in targets):
        db.session.flush()
        copies = recompute_copies(
            channel, cfg, 'an observation of this stream was taken out of the score on another copy')

    # A reset means "as if this channel had never been observed", and a manual offset left
    # standing on a channel with no observations produces exactly the unexplainable number
    # this feature exists to remove - so it goes too, with its own event so the timeline
    # says both things moved. Step back leaves it alone: it unwinds one observation, and the
    # offset was never one.
    cleared_adjustment = None
    if action == 'reset' and (channel.manual_health_adjustment or channel.manual_health_note):
        cleared_adjustment = channel.manual_health_adjustment or 0
        set_manual_adjustment(channel, 0, None, why='cleared by a health score reset',
                              extra={'cleared_by': 'health_reset'}, timestamp=now)

    if action == 'reset':
        detail = (f'Health score reset - {len(targets)} observation'
                  f'{"s" if len(targets) != 1 else ""} no longer counted, '
                  f'{_score_words(before, score)}')
        if cleared_adjustment:
            detail += f' (manual adjustment {cleared_adjustment:+d} cleared)'
    else:
        detail = (f'Stepped back one observation - {targets[0].label} no longer counted, '
                  f'{_score_words(before, score)}')
    if copies:
        detail += (f' - a fact about the stream was among them, so {copies} other '
                   f'cop{"y" if copies == 1 else "ies"} of it recomputed too')

    db.session.add(ChannelEvent(
        channel_id=channel.id, timestamp=now, event_type=CHANNEL_HEALTH_ROLLBACK,
        detail=detail,
        extra_data=json.dumps({
            'action': action,
            'score_before': before, 'score_after': score,
            'observations_excluded': [{'kind': o.kind, 'source_id': o.source_id,
                                       'label': o.label} for o in targets],
            'observations_remaining': count,
            'cleared_manual_adjustment': cleared_adjustment,
            'copies_recomputed': copies,
        })))

    return {
        'action': action, 'detail': detail,
        'score_before': before, 'score_after': score,
        'excluded': len(targets), 'remaining': count,
        'cleared_manual_adjustment': cleared_adjustment,
        'copies_recomputed': copies,
    }


def recompute_in_place(channel, cfg, reason: str):
    """Rewrite `channel`'s stored score from its ledger, excluding nothing. Mutates and adds;
    does NOT commit - the caller owns the commit, same shape and same reason as apply_rollback
    above.

    The rollback actions answer "make this observation stop counting". This answers a
    different question - "the stored number and the ledger disagree, take the ledger" - and it
    is the only writer that does, because a blend cannot be un-applied arithmetically
    (health_score is a lossy exponential average, so undoing anything is a full replay).

    Use it only where the stored number is KNOWN to be wrong, never as routine hygiene.
    rollback_preview()'s `unledgered` explains why: a channel whose old ChannelTest rows have
    since been pruned legitimately carries residual from observations nothing can replay, and
    a recompute drops it - correct when the stored score is corrupt, a silent unexplained move
    when it was fine. Returns a dict describing the move, or None when the ledger has nothing
    to replay (the score is then left exactly as it is rather than wiped).
    """
    ledger = observation_ledger(channel.id, cfg)
    counting = [o for o in ledger if not o.excluded]
    if not counting:
        return None

    samples_before = channel.health_score_sample_count
    before, score, count = _rewrite_from_ledger(channel, ledger, cfg)
    return _note_recompute(channel, reason, before, score, count, samples_before)


def _deleted_test_counted(ledger, test_id):
    """Whether a test is currently one of the observations behind the stored score."""
    return any(o.key == (SOURCE_TEST, test_id) and not o.excluded for o in ledger)


def preview_test_deletion(channel, test, cfg):
    """What deleting `test` would do to `channel`'s health score, for the confirm dialog.

    Computed by the same replay apply_test_deletion() runs, so the number the user approves
    is the number they get. A test that does not count (never scored, or already rolled back)
    leaves the score exactly where it is - no replay runs, so no pruned residual is dropped
    either.
    """
    ledger = observation_ledger(channel.id, cfg)
    counted = _deleted_test_counted(ledger, test.id)
    current = None if channel.health_score is None else int(round(channel.health_score))
    preview = {
        'test_id': test.id,
        'label': _test_label(test),
        'counted': counted,
        'score_before': current,
        'score_after': current,
        'observations_after': channel.health_score_sample_count or 0,
        'unledgered': 0,
        'has_screenshot': bool(test.screenshot_path and not test.screenshot_pruned),
        'copies': _copies_moved(channel, [o for o in ledger
                                          if o.key == (SOURCE_TEST, test.id) and not o.excluded]),
    }
    if counted:
        remaining = [o for o in ledger if o.key != (SOURCE_TEST, test.id)]
        score, count, _ = replay(remaining, cfg)
        preview['score_after'] = None if score is None else int(round(score))
        preview['observations_after'] = count
        preview['unledgered'] = max(0, (channel.health_score_sample_count or 0) - len(ledger))
    return preview


def apply_test_deletion(channel, test, cfg):
    """Delete one ChannelTest and, if it counted, rewrite the score from what remains.

    Mutates, adds and deletes; does NOT commit - same contract as apply_rollback, so the
    caller's `retry_on_locked` unit covers the whole read-modify-write. Returns
    (result, screenshot_paths); the caller unlinks the paths with recorder.delete_files()
    only after its commit has succeeded, never inside the retried unit.

    The test's own exclusion row, if a rollback made one, goes with it
    (delete_tests_collecting_screenshots). The ChannelEvent is written either way: a test
    vanishing from the history is itself something the timeline should account for.
    """
    from . import db
    from .channel_tester import delete_tests_collecting_screenshots
    from .database import ChannelEvent, ChannelTest, CHANNEL_TEST_DELETED

    ledger = observation_ledger(channel.id, cfg)
    counted = _deleted_test_counted(ledger, test.id)
    label = _test_label(test)
    facts = {
        'test_id': test.id,
        'test_started_at': iso_or_none(test.test_started_at),
        'status': test.status,
        'quality_score': test.quality_score,
        'job_id': test.job_id,
    }
    from .stream_outcome import reaches_copies
    shared = counted and reaches_copies(test.scope)

    paths = delete_tests_collecting_screenshots(ChannelTest.query.filter(ChannelTest.id == test.id))
    db.session.expunge(test)

    if counted:
        remaining = [o for o in ledger if o.key != (SOURCE_TEST, facts['test_id'])]
        unledgered = max(0, (channel.health_score_sample_count or 0) - len(ledger))
        before, score, count = _rewrite_from_ledger(channel, remaining, cfg)
        detail = f'Deleted {label} - {_score_words(before, score)}'
        if shared:
            db.session.flush()
            recompute_copies(channel, cfg, 'a health check of this stream on another copy was deleted')
    else:
        unledgered = 0
        before = score = channel.health_score
        count = channel.health_score_sample_count or 0
        detail = (f'Deleted {label} - it was not counting toward the health score, '
                  f'so the score is unchanged')

    db.session.add(ChannelEvent(
        channel_id=channel.id, timestamp=datetime.utcnow(),
        event_type=CHANNEL_TEST_DELETED, detail=detail,
        extra_data=json.dumps(dict(
            facts, counted=counted, score_before=before, score_after=score,
            observations_remaining=count, unledgered_dropped=unledgered,
            screenshot_deleted=bool(paths)))))

    return ({'detail': detail, 'counted': counted, 'score_before': before,
             'score_after': score, 'remaining': count}, paths)


def apply_tests_deletion(channel, tests, cfg, reason: str):
    """Delete several of `channel`'s ChannelTest rows at once (a channel leaving a health
    check takes its tests on that check with it) and, if any of them counted, rewrite the
    score from what remains - the bulk form of apply_test_deletion, same contract: mutates,
    adds and deletes, does NOT commit, returns (result, screenshot_paths) for the caller to
    unlink after its commit. `tests` is a ChannelTest query scoped to this channel.

    The ledger is read BEFORE the deletes, because afterwards nothing could tell a test that
    was just deleted from one pruned long ago - and only a channel where a deleted test was
    counting is replayed, or the pruned-residual shortfall would move scores for no visible
    reason (dev/changelog/1149). `result` is None when nothing deleted was counting and the
    score is left exactly where it is.
    """
    from . import db
    from .channel_tester import delete_tests_collecting_screenshots
    from .database import ChannelEvent, ChannelTest, CHANNEL_HEALTH_RECOMPUTED

    ledger = observation_ledger(channel.id, cfg)
    test_ids = [tid for (tid,) in tests.with_entities(ChannelTest.id)]
    counted = [tid for tid in test_ids if _deleted_test_counted(ledger, tid)]
    paths = delete_tests_collecting_screenshots(tests)
    if not counted:
        return None, paths

    from .stream_outcome import reaches_copies
    gone = {(SOURCE_TEST, tid) for tid in counted}
    remaining = [o for o in ledger if o.key not in gone]
    samples_before = channel.health_score_sample_count
    before, score, count = _rewrite_from_ledger(channel, remaining, cfg)
    if any(o.key in gone and reaches_copies(o.scope) for o in ledger):
        db.session.flush()
        recompute_copies(channel, cfg, 'health checks of this stream on another copy were deleted')
    detail = (f'Health score recomputed from the {count} observation'
              f'{"s" if count != 1 else ""} still on record - {reason}, '
              f'{_score_words(before, score)}')
    db.session.add(ChannelEvent(
        channel_id=channel.id, timestamp=datetime.utcnow(),
        event_type=CHANNEL_HEALTH_RECOMPUTED, detail=detail,
        extra_data=json.dumps({
            'reason': reason, 'deleted_test_ids': test_ids, 'counted_test_ids': counted,
            'score_before': before, 'score_after': score,
            'observations_counted': count, 'sample_count_before': samples_before,
        })))
    return ({'detail': detail, 'score_before': before, 'score_after': score,
             'observations_counted': count, 'sample_count_before': samples_before}, paths)


def repair_duplicated_capture_corrections(cfg):
    """One-time repair of channel scores a repeated post-capture analysis double-counted.

    Before dev/changelog/951, a service restart re-ran a finished analysis phase and blended
    that recording's capture-quality correction into its channel a second and third time,
    while observation_ledger() went on emitting exactly ONE correction per recording. The
    stored score therefore stopped being reproducible from the ledger, which is the
    number-nobody-can-explain this whole subsystem exists to prevent. The gate now makes new
    duplicates impossible; this repairs the ones already written.

    Two recorded facts decide who is affected, never an inference: more than one
    POSTCAPTURE_ANALYSIS_STARTED event, and a committed capture_quality_breakdown (the blend's
    own artifact, written in the phase's final commit - so a run that started and died before
    the blend is correctly left alone). A channel only reaches recompute_in_place() when both
    hold, which is what keeps this off channels whose stored score is merely carrying pruned
    residual.

    Gated on the _m057 ledger obligation rather than on whether the scores look wrong, so an
    interrupted repair is retried rather than inferred complete. The work and the obligation's
    discharge land in one commit; a replay is a recompute, so re-running it changes nothing.
    """
    from . import db
    from .database import (Channel, Recording, RecordingEvent,
                           POSTCAPTURE_ANALYSIS_STARTED)
    from .db_utils import retry_on_locked
    from .migrations import (_BF_DUPLICATE_CAPTURE_CORRECTIONS, finish_obligation,
                             obligation_pending)
    from sqlalchemy import func

    if not obligation_pending(_BF_DUPLICATE_CAPTURE_CORRECTIONS):
        return []

    log.warning('Repairing channel health scores double-counted by a repeated post-capture '
                'analysis (dev/changelog/951)')

    repeated = (db.session.query(RecordingEvent.recording_id)
                .filter(RecordingEvent.event_type == POSTCAPTURE_ANALYSIS_STARTED)
                .group_by(RecordingEvent.recording_id)
                .having(func.count(RecordingEvent.id) > 1)
                .subquery())
    affected = (Recording.query
                .join(repeated, Recording.id == repeated.c.recording_id)
                .filter(Recording.capture_quality_breakdown.isnot(None),
                        Recording.channel_id.isnot(None))
                .all())

    # A channel can own more than one such recording, and each is one duplicated blend; the
    # replay fixes all of them at once, so it runs once per channel.
    by_channel = {}
    for rec in affected:
        by_channel.setdefault(rec.channel_id, []).append(rec.name)

    @retry_on_locked()
    def _repair_and_commit():
        done = []
        for channel_id, names in sorted(by_channel.items()):
            channel = db.session.get(Channel, channel_id)
            if channel is None:
                continue
            reason = ('a service restart re-ran the post-capture analysis of '
                      + ', '.join(f'"{n}"' for n in names))
            moved = recompute_in_place(channel, cfg, reason)
            if moved is not None:
                done.append((channel, moved))
        finish_obligation(_BF_DUPLICATE_CAPTURE_CORRECTIONS)
        db.session.commit()
        return done

    repaired = _repair_and_commit()
    for channel, moved in repaired:
        log.warning('Channel %d (%s): %s', channel.id, channel.name, moved['detail'])
    if not repaired:
        log.info('No channel health scores needed repairing')
        return []

    # The scores moved with nothing the user did behind them, so the move gets a surface of
    # its own rather than only a ChannelEvent on each channel's timeline.
    from .alerts import create_alert
    lines = [f'{c.name}: {_score_words(m["score_before"], m["score_after"])} '
             f'({m["sample_count_before"]} -> {m["observations_counted"]} observations)'
             for c, m in repaired]
    create_alert(
        'HEALTH_SCORES_REPAIRED',
        f'{len(repaired)} channel health score{"s" if len(repaired) != 1 else ""} recomputed',
        body='A service restart used to re-run a finished recording analysis and count its '
             'capture-quality observation again. Those scores have been recomputed from the '
             'observations on record, and new duplicates can no longer happen.\n\n'
             + '\n'.join(lines),
        source='startup')
    return repaired
