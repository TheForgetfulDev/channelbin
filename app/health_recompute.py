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
                 'channel_id')

    def __init__(self, kind, source_id, observed_at, quality, weight, label, excluded=False,
                 channel_id=None):
        self.kind = kind
        self.source_id = source_id
        self.observed_at = observed_at
        self.quality = quality
        self.weight = weight
        self.label = label
        self.excluded = excluded
        self.channel_id = channel_id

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


def _stored_weight(breakdown, fallback):
    """The source_weight a blend actually ran with, or `fallback` for a row that stored none."""
    weight = breakdown.get('source_weight')
    if isinstance(weight, (int, float)) and weight > 0:
        return float(weight)
    return fallback


def _test_label(test):
    """How a ChannelTest is named to a human - in the ledger, a confirm dialog and an event."""
    from .tz_utils import format_local
    label = f'Health check on {format_local(test.test_started_at)}'
    if test.quality_score is not None:
        label += f' (scored {test.quality_score}/100)'
    return label


def _chain(channel_id, through_links):
    """[(old channel id, cutoff, old name)] whose observations this channel's score counts
    through a replacement link (app/channel_successors.py::carried_chain), or [] when asked
    for the channel's own observations only."""
    if not through_links:
        return []
    from .channel_successors import carried_chain
    return carried_chain(channel_id)


def excluded_keys(channel_id, chain=None):
    """{(kind, source_id)} the user has taken out of this channel's score - its own exclusion
    rows and those of every channel its score reads through a replacement link. Source ids are
    table ids that do not repeat across channels, so an old channel's exclusions apply as they
    are (dev/docs/DESIGN-channel-successors.md section 6)."""
    from .database import ChannelHealthExclusion
    if chain is None:
        chain = _chain(channel_id, True)
    ids = [channel_id] + [c[0] for c in chain]
    rows = ChannelHealthExclusion.query.filter(ChannelHealthExclusion.channel_id.in_(ids)).all()
    return {(r.source_kind, r.source_id) for r in rows}


def observation_ledger(channel_id, cfg, *, through_links=True) -> List[Observation]:
    """Every observation that has ever been blended into this channel's score, oldest first.

    With `through_links` (the default, and what every score replay reads), a channel that
    replaced another with its health history carried also counts that channel's observations
    up to the accept, and so on down the chain (dev/docs/DESIGN-channel-successors.md
    section 6). Off, it is the channel's own rows only, which is what moving them at a delete
    reads.

    Fixed query count regardless of how many observations a channel has - three queries over
    the chain's ids, plus one per hop to find the chain, none of them per row (CLAUDE.md, no
    hidden I/O in per-row loops).
    """
    from .database import (ChannelEvent, ChannelTest, Recording,
                           CHANNEL_FAILOVER_HEALTH_OBSERVATION,
                           CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION,
                           CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION,
                           CHANNEL_PLAY_HEALTH_OBSERVATION,
                           CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION,
                           CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION)
    from .tz_utils import format_local

    chain = _chain(channel_id, through_links)
    ids = [channel_id] + [c[0] for c in chain]
    cutoffs = {c[0]: c[1] for c in chain}
    names = {c[0]: c[2] for c in chain}
    excluded = excluded_keys(channel_id, chain)
    obs: List[Observation] = []

    # A test that was never blended (CANCELLED, or still running) carries no quality_score,
    # which is exactly the "this one never counted" marker - see score_test_quality.
    tests = (ChannelTest.query
             .filter(ChannelTest.channel_id.in_(ids),
                     ChannelTest.quality_score.isnot(None))
             .all())
    for t in tests:
        breakdown = _loads(t.blend_breakdown)
        weight = _stored_weight(breakdown, observation_weight(t.duration_seconds, cfg))
        obs.append(Observation(
            SOURCE_TEST, t.id, t.test_started_at, t.quality_score, weight,
            _test_label(t), (SOURCE_TEST, t.id) in excluded, t.channel_id))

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
                (SOURCE_RECORDING, r.id) in excluded, r.channel_id))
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
                (SOURCE_CAPTURE_CORRECTION, r.id) in excluded, r.channel_id))

    event_kinds = {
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
            (kind, e.id) in excluded, e.channel_id))

    # A NULL timestamp cannot be ordered against a real one and would crash the sort; such a
    # row also cannot be placed in the replay, so it is dropped rather than guessed at.
    obs = [o for o in obs if o.observed_at is not None]
    # An old channel's observations count up to the accept and no further: a recording that
    # was already running when it was replaced finishes onto the old channel's own score.
    obs = [o for o in obs
           if o.channel_id not in cutoffs or o.observed_at <= cutoffs[o.channel_id]]
    for o in obs:
        if o.channel_id in names:
            o.label = f'{o.label} - on "{names[o.channel_id]}", which this channel replaced'
    obs.sort(key=lambda o: (o.observed_at, _KIND_RANK.get(o.kind, 0), o.kind, o.source_id))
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
    # Over the same replacement chain and cutoffs as the score, since it is replayed beside it
    # (dev/docs/DESIGN-channel-successors.md section 6).
    chain = _chain(channel_id, True)
    cutoffs = {c[0]: c[1] for c in chain}
    if excluded is None:
        excluded = excluded_keys(channel_id, chain)
    tests = (ChannelTest.query
             .filter(ChannelTest.channel_id.in_([channel_id] + list(cutoffs)),
                     ChannelTest.quality_score.isnot(None))
             .order_by(ChannelTest.test_started_at.desc(), ChannelTest.id.desc())
             .all())
    streak = 0
    for t in tests:
        if t.channel_id in cutoffs and t.test_started_at > cutoffs[t.channel_id]:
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
    score, count, updated_at = replay(ledger, cfg)
    before = channel.health_score
    channel.health_score = score
    channel.health_score_sample_count = count
    channel.health_score_updated_at = updated_at
    channel.consecutive_test_failures = recompute_failure_streak(
        channel.id, excluded={o.key for o in ledger if o.excluded})
    return before, score, count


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
        }
    return preview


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

    now = datetime.utcnow()
    for o in targets:
        db.session.add(ChannelHealthExclusion(
            channel_id=channel.id, source_kind=o.kind, source_id=o.source_id,
            excluded_at=now, action=action))
        o.excluded = True

    before, score, count = _rewrite_from_ledger(channel, ledger, cfg)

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
        })))

    return {
        'action': action, 'detail': detail,
        'score_before': before, 'score_after': score,
        'excluded': len(targets), 'remaining': count,
        'cleared_manual_adjustment': cleared_adjustment,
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
    from . import db
    from .database import ChannelEvent, CHANNEL_HEALTH_RECOMPUTED

    ledger = observation_ledger(channel.id, cfg)
    counting = [o for o in ledger if not o.excluded]
    if not counting:
        return None

    samples_before = channel.health_score_sample_count
    before, score, count = _rewrite_from_ledger(channel, ledger, cfg)

    detail = (f'Health score recomputed from the {count} observation'
              f'{"s" if count != 1 else ""} on record - {reason}, '
              f'{_score_words(before, score)}')
    db.session.add(ChannelEvent(
        channel_id=channel.id, timestamp=datetime.utcnow(),
        event_type=CHANNEL_HEALTH_RECOMPUTED, detail=detail,
        extra_data=json.dumps({
            'reason': reason,
            'score_before': before, 'score_after': score,
            'observations_counted': count,
            'sample_count_before': samples_before,
        })))
    return {'detail': detail, 'score_before': before, 'score_after': score,
            'observations_counted': count, 'sample_count_before': samples_before}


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

    paths = delete_tests_collecting_screenshots(ChannelTest.query.filter(ChannelTest.id == test.id))
    db.session.expunge(test)

    if counted:
        remaining = [o for o in ledger if o.key != (SOURCE_TEST, facts['test_id'])]
        unledgered = max(0, (channel.health_score_sample_count or 0) - len(ledger))
        before, score, count = _rewrite_from_ledger(channel, remaining, cfg)
        detail = f'Deleted {label} - {_score_words(before, score)}'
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

    gone = {(SOURCE_TEST, tid) for tid in counted}
    remaining = [o for o in ledger if o.key not in gone]
    samples_before = channel.health_score_sample_count
    before, score, count = _rewrite_from_ledger(channel, remaining, cfg)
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
