"""Channel lifetime health score: quality-score formulas + the shared decay-weighted blend.

Two independent observation sources feed the same per-channel score:
  - channel health tests (app/channel_tester.py, via apply_test_health_observation)
  - terminal recordings (app/watchdog.py, app/recorder.py, app/concatenator.py,
    app/postprocessor.py, via apply_recording_health_observation) - only the
    channel-attributable outcomes (max-consecutive-failures FAILED, no-valid-segments
    FAILED, and COMPLETED); local infra failures (disk space, missing DVR dir, mp4
    conversion errors) are not channel-quality signal and are never scored as failures.

    That rule is about the *failure* only. A capture that ran to the end and left
    segments on disk is channel signal regardless of what a later local step does with
    those segments, so the capture-phase observation is emitted once at the capture/concat
    boundary (apply_capture_phase_health_observation, called from app/concatenator.py) and
    every downstream outcome inherits it. Before that, a disk-space/concat/conversion
    failure discarded the whole capture's stalls and restarts - see dev/changelog/279.

Each source computes its own 0-100 "quality score" for a single observation
(score_test_quality / score_recording_success_quality), then blend_health_score folds it
into Channel.health_score via an incremental exponential-decay average - cached on Channel
(not recomputed from full history on every read) so it can be sorted/highlighted and so
recent observations naturally outweigh old ones without a second staleness formula.
"""
import json
import logging
from typing import NamedTuple, Optional, Tuple

from .config import config_default
from .db_utils import retry_on_locked
from .test_lookup import NO_PICTURE_DETAIL

log = logging.getLogger(__name__)

RECORDING_FAIL_FLOOR_DEFAULT = 5


def _clamp(value: float, lo: float = 0, hi: float = 100) -> float:
    return max(lo, min(hi, value))


def score_test_quality(test, cfg: dict) -> Optional[Tuple[int, dict]]:
    """A single ChannelTest's 0-100 quality score, or None if it shouldn't count.

    ChannelTest.status is COMPLETED, FAILED, or CANCELLED. A CANCELLED test was aborted by
    something external to the channel - a recording reclaiming its connection slot, or the
    user stopping the run - so, like an ABORTED recording, it is excluded rather than scored.
    Scoring it would apply the fail floor and tank the score of a channel nothing is wrong
    with (see dev/docs/BUGS.md 2026-07-20 "preempted tests scored as FAILED").

    Returns (score, breakdown) where breakdown captures which penalties fired and why,
    for display on the channel detail page's activity timeline.
    """
    from .database import TEST_STATUS_CANCELLED, TEST_STATUS_FAILED, TEST_STATUS_COMPLETED

    hs_cfg = cfg.get('channel_testing', {})
    if test.status == TEST_STATUS_CANCELLED:
        return None
    if test.status == TEST_STATUS_FAILED:
        fail_floor = hs_cfg.get('health_score_test_fail_floor', 10)
        breakdown = {
            'base': None, 'fail_floor_applied': True, 'fail_floor_value': fail_floor,
            'penalties': [], 'final': fail_floor,
        }
        return fail_floor, breakdown
    if test.status != TEST_STATUS_COMPLETED:
        return None

    # Frame-pct shortfall converted to affected-seconds and scored via the same
    # proportional-loss + instability formula a recording uses (decision: fix the
    # identical duration-blindness bug on the test side in the same pass - a 30-minute
    # test racking up more "drops" than a 2-minute test purely by having more
    # opportunities to used to score the same as a proportionally-worse 2-minute test).
    duration = test.duration_seconds or 0
    if test.frame_pct is not None and duration:
        affected_seconds = duration * max(0.0, 1 - test.frame_pct / 100.0)
    else:
        affected_seconds = 0.0
    final, breakdown = score_recording_metrics_quality(
        affected_seconds, test.drop_count or 0, duration, cfg)
    score = float(final)
    penalties = breakdown['penalties']

    if test.error_detail and test.error_detail != NO_PICTURE_DETAIL:
        # A WARN embedded in an otherwise-COMPLETED test (short recording, uniform
        # screenshot, etc.) - a flat penalty since the specific cause varies. Categorical,
        # not duration-blind, so it stays a flat penalty rather than joining the formula above.
        # Sound with no picture alone costs nothing: that is what a radio channel is.
        amount = -hs_cfg.get('health_score_warn_penalty', 10)
        score += amount
        penalties.append({'reason': 'warn', 'detail': test.error_detail, 'amount': amount})

    final = round(_clamp(score))
    breakdown = {'base': breakdown['base'], 'fail_floor_applied': False, 'penalties': penalties, 'final': final}
    return final, breakdown


def score_recording_success_quality(recording, cfg: dict) -> Tuple[int, dict]:
    """A COMPLETED recording's 0-100 quality score, from its stall/restart history.

    Real-world usage over a much longer window than a synthetic test - a recording that
    "succeeded" but stalled/restarted repeatedly still indicates real degradation the
    watchdog's auto-recovery masked, which a pass/fail test alone can't see.

    Thin wrapper over score_recording_metrics_quality using the recording's cumulative
    counters - the right input for a single-member recording and for a group's own
    (whole-recording) score. For per-member attribution of a group recording that failed
    over, callers compute a member's share and call score_recording_metrics_quality directly.

    Downtime is the time input on purpose, and it is downtime, not content lost: wall clock
    with nothing being written, which the penalty line names as such. A provider that
    answers each reconnect from its buffer hands much of that time back at the join
    (recording 14: 464 s of downtime, a file 437 s longer than its window), and crediting
    it back is the one thing this must never do - recording 19's feed delivered 8h38m of the
    same lap in 2h18m, and a credit would have rewarded the worst capture in the set for
    being broken (dev/changelog/942, 964). Downtime is the one figure the observation has
    that a frozen feed cannot inflate, and the stall it measures happened whatever the
    provider replayed afterwards. The per-seam alternative - credit each gap with the
    following segment's surplus, capped at a back-buffer's size and only off a segment not
    flagged for fast delivery - was weighed and not built: it moves a score like recording
    14's by about four points and puts a second feed classifier on the score path
    (dev/changelog/1305).

    Returns (score, breakdown) - see score_test_quality for the shared breakdown shape.
    """
    return score_recording_metrics_quality(
        recording.total_downtime_seconds or 0,
        recording.total_restart_count or 0,
        recording.duration_seconds or 0,
        cfg,
        reconnect_count=recording.reconnect_count,
    )


def observation_weight(duration_seconds: float, cfg: dict) -> float:
    """How much a single observation counts in blend_health_score(), scaled by its own
    duration (sqrt, diminishing returns) instead of a flat per-source-type multiplier.

    Replaces the old flat source_weight (recording=3, test=1): a 30-minute test observed
    twice as much real time as a 15-minute recording and should outweigh it, not
    automatically lose 3-to-1. reference_minutes is the duration that gets weight 1.0, and
    tracks the default test duration so one health check is one full-weight data point.

    It sets how fast the score moves, not how sources balance against each other: it divides
    both durations in any comparison, so it cancels out of the ratio between two observations
    (a 1-hour recording is worth ~11 default checks whatever the reference is) and only
    scales the whole curve. Changing it is arithmetically a change to
    health_score_half_life_samples - dev/changelog/1016.
    """
    ref = cfg.get('channel_testing', {}).get(
        'reference_minutes', config_default('channel_testing.reference_minutes'))
    minutes = max((duration_seconds or 0) / 60.0, 0.1)
    return (minutes / max(ref, 0.01)) ** 0.5


def score_recording_metrics_quality(downtime_seconds: float, restart_count: int,
                                    duration_seconds: float, cfg: dict,
                                    reconnect_count: int = 0) -> Tuple[int, dict]:
    """0-100 quality score for a set of recording metrics (time lost + restart frequency
    over a duration). Factored out of score_recording_success_quality so the same formula
    scores either a whole recording or one group member's share of it, and is reused
    directly by score_test_quality (a test is scored the same way).

    Quality is proportional to how much of the window had nothing being written
    (downtime_seconds / duration_seconds; a test's share of frames that never arrived), not
    a flat penalty per stall/restart event - a recording that was stalled for 1.58% of its
    window across 19 successfully-recovered restarts no longer scores an 8/100
    indistinguishable from a total failure. A separate instability term penalizes event
    *frequency* on top of that, so many short interruptions score worse than one contiguous
    outage of the same total length. The penalty line says "with nothing being written"
    rather than "lost": on a feed that replays its buffer after a reconnect the content
    comes back and the file is complete, and a line calling that time lost beside a file
    longer than its window was a number nobody could explain (dev/changelog/1305).

    A reconnect inside a running capture costs less than a restart, which also opens a gap,
    but it is the feed dropping all the same: recording 32 dropped 40 times in 5 hours and
    scored 99 with none of them counted (dev/changelog/1425).

    Returns (score, breakdown) - see score_test_quality for the shared breakdown shape.
    """
    window = max(duration_seconds or 0, 1.0)
    hours = max(window / 3600.0, 0.01)
    affected_fraction = min(max(downtime_seconds or 0, 0.0) / window, 1.0)
    base = 100.0 * (1 - affected_fraction)
    instability_per_hr = cfg.get('channel_testing', {}).get('instability_penalty_per_hr', 2.0)
    instability = (restart_count or 0) / hours * instability_per_hr
    reconnect_per_hr = cfg.get('channel_testing', {}).get('reconnect_penalty_per_hr', 1.0)
    reconnect_penalty = (reconnect_count or 0) / hours * reconnect_per_hr

    penalties = []
    if downtime_seconds:
        penalties.append({'reason': 'time_lost',
                           'detail': f'{downtime_seconds:.0f}s of {window:.0f}s with nothing '
                                     f'being written ({affected_fraction * 100:.1f}%)',
                           'amount': -(affected_fraction * 100)})
    if restart_count:
        penalties.append({'reason': 'instability',
                           'detail': f'{restart_count} restarts / {hours:.2f}h × {instability_per_hr}/hr',
                           'amount': -instability})
    if reconnect_count:
        penalties.append({'reason': 'reconnects',
                          'detail': f'{reconnect_count} reconnects / {hours:.2f}h × '
                                    f'{reconnect_per_hr}/hr',
                          'amount': -reconnect_penalty})

    final = round(_clamp(base - instability - reconnect_penalty))
    breakdown = {'base': round(base, 1), 'fail_floor_applied': False, 'penalties': penalties, 'final': final}
    return final, breakdown


def set_manual_adjustment(channel, adjustment: int, note, why: str = '', extra=None,
                          timestamp=None) -> bool:
    """The one writer of Channel.manual_health_adjustment and manual_health_note: a person's
    answer, written from the channel page's Settings, cleared by a health score reset, or set by a
    move off the channel from Watching now (dev/changelog/1675). Clamps to -100..+100, adds the
    CHANNEL_HEALTH_OVERRIDE_CHANGED event that says what moved and `why`, and does NOT commit:
    the caller owns the retry_on_locked unit. False when nothing changed, and then no event."""
    from . import db
    from .database import ChannelEvent, CHANNEL_HEALTH_OVERRIDE_CHANGED

    new_adjustment = max(-100, min(100, int(adjustment)))
    new_note = (note or '').strip() or None
    old_adjustment = channel.manual_health_adjustment or 0
    old_note = channel.manual_health_note
    if new_adjustment == old_adjustment and new_note == old_note:
        return False
    event = {'channel_id': channel.id, 'event_type': CHANNEL_HEALTH_OVERRIDE_CHANGED,
             'detail': (f'Manual adjustment changed {old_adjustment:+d} \u2192 {new_adjustment:+d}'
                        + (f' ({why})' if why else '')),
             'extra_data': json.dumps({'old_adjustment': old_adjustment,
                                       'new_adjustment': new_adjustment,
                                       'old_note': old_note, 'new_note': new_note,
                                       **(extra or {})})}
    if timestamp is not None:
        event['timestamp'] = timestamp
    db.session.add(ChannelEvent(**event))
    channel.manual_health_adjustment = new_adjustment
    channel.manual_health_note = new_note
    return True


def _iso(dt):
    # duplicated from app/fmt_utils.py::iso_or_none - a breakdown may be handed an instant
    # that is already a string (replayed from stored JSON), which that helper would return
    # unchanged only by accident.
    return dt.isoformat() if hasattr(dt, 'isoformat') else str(dt)


def blend_health_score(channel, quality: int, observed_at, source_weight: float, cfg: dict):
    """Fold one observation into a channel's cached lifetime score. Pure - no I/O.

    Returns (new_score, new_sample_count, new_updated_at, breakdown). First-ever observation
    is taken as-is. Otherwise blends via a fixed per-observation decay (count-based, not
    time-based): every individual observation gets the same weight regardless of how soon
    it arrives after the last one, so a channel that fails every day for weeks reflects that
    within a handful of observations instead of taking weeks to move past a long half-life.
    source_weight makes a single observation count as if it were blended in `source_weight`
    times in a row (e.g. a long recording outweighing a short test) - see observation_weight().

    observed_at older than the channel's current health_score_updated_at (e.g. a recording
    whose slow postprocessing pipeline finalizes after a more recent test already updated
    the score) contributes zero weight - handled by an explicit stale check, since
    count-based decay has no elapsed-time term to fall back on for this - but must NOT move
    health_score_updated_at backwards, or a later real observation would look stale too.
    """
    if channel.health_score is None:
        breakdown = {
            'quality': quality, 'source_weight': source_weight, 'first_observation': True,
            'observed_at': _iso(observed_at), 'new_score': float(quality),
        }
        return float(quality), 1, observed_at, breakdown

    old_score = channel.health_score
    existing_updated_at = channel.health_score_updated_at
    half_life_samples = cfg.get('channel_testing', {}).get('health_score_half_life_samples', 5)

    if existing_updated_at and observed_at < existing_updated_at:
        effective_alpha = 0.0
        decay = 1.0
    else:
        decay = 0.5 ** (1.0 / half_life_samples) if half_life_samples > 0 else 0.0
        effective_alpha = 1 - decay ** source_weight

    new_score = old_score * (1 - effective_alpha) + quality * effective_alpha
    new_count = (channel.health_score_sample_count or 0) + 1
    new_updated_at = observed_at
    if existing_updated_at and existing_updated_at > observed_at:
        new_updated_at = existing_updated_at

    breakdown = {
        'quality': quality, 'source_weight': source_weight, 'first_observation': False,
        'old_score': old_score, 'observed_at': _iso(observed_at),
        'half_life_samples': half_life_samples,
        'decay': round(decay, 4), 'effective_alpha': round(effective_alpha, 4),
        'new_score': new_score,
    }
    return new_score, new_count, new_updated_at, breakdown


def stream_copies(channel, scope) -> list:
    """The other rows of `channel`'s stream that an observation of this scope reaches: every
    copy for SCOPE_STREAM, none for the other two or for an observation with no scope. One
    query for a stream fact on a channel that has copies, none otherwise. A copy the provider
    has stopped listing or a person has hidden is still the same stream and is included."""
    from .duplicate_streams import stream_copy_rows
    from .stream_outcome import reaches_copies
    return stream_copy_rows(channel) if reaches_copies(scope) else []


def blend_observation(channel, quality: int, observed_at, source_weight: float, cfg: dict,
                      scope, copies=None):
    """Blend one observation into `channel`'s score columns and, when it is a fact about the
    stream, into every copy's in the same unit of work (dev/docs/DESIGN-provider-streams.md
    5.3). Returns blend_health_score()'s tuple for `channel` itself, whose breakdown the
    caller stores on the observation's own row; the copies' blends are not stored anywhere,
    because a replay reads the one stored observation for each of them
    (health_recompute.observation_ledger).

    A fact about the stream is also blended into the stream's own score, on its provider
    channel (ProviderChannel.health_score, dev/changelog/2042): the number that counts what
    is known about the stream and nothing about any one account. One primary-key read.

    Mutates and does NOT commit. The copies are ORM rows, so the session's after-flush
    listener re-ranks the cluster once for all of them (app/duplicate_streams.py)."""
    from .stream_outcome import reaches_copies
    shared = reaches_copies(scope)
    if copies is None:
        copies = stream_copies(channel, scope)
    result = blend_health_score(channel, quality, observed_at, source_weight, cfg)
    if shared and getattr(channel, 'provider_channel_id', None) is not None:
        from . import db
        from .database import ProviderChannel
        stream = db.session.get(ProviderChannel, channel.provider_channel_id)
        if stream is not None:
            (stream.health_score, stream.health_score_sample_count,
             stream.health_score_updated_at) = blend_health_score(
                stream, quality, observed_at, source_weight, cfg)[:3]
    for row, blended in [(channel, result)] + [
            (c, blend_health_score(c, quality, observed_at, source_weight, cfg)) for c in copies]:
        row.health_score, row.health_score_sample_count, row.health_score_updated_at = blended[:3]
        if shared:
            row.stream_observed = True
    if copies:
        result[3]['shared_with'] = [c.id for c in copies]
    return result


def shared_note(blend_breakdown) -> str:
    """The clause an observation's timeline line ends with when it was counted on other
    copies of the stream, '' otherwise."""
    n = len(blend_breakdown.get('shared_with') or ())
    if not n:
        return ''
    return (f' - a fact about the stream, so it was counted on its '
            f'{n} other cop{"y" if n == 1 else "ies"} too')


@retry_on_locked()
def apply_test_health_observation(app, test_id: int, signals=None):
    """Blend a just-finalized ChannelTest's quality score into its channel's score.

    Its own commit - called after _finalize_test's commit has already succeeded, never
    combined with it into one multi-commit retry unit (CLAUDE.md commit discipline).

    `signals` is the tester's TestSignals for this test, from which its outcome and so its
    scope are read (app/stream_outcome.py); without them the row's own stored error text is
    read instead. A test that played, or met the provider's offline clip, is a fact about the
    stream: it moves every copy's score and failing streak. A refused login, a stream server
    that cannot be reached and a failure that could be either move this row's alone
    (dev/docs/DESIGN-provider-streams.md 4.2, 5.3).
    """
    with app.app_context():
        from . import db
        from .config import load_config
        from .database import ChannelTest, Channel, TEST_STATUS_FAILED, TEST_STATUS_COMPLETED
        from .event_channels import game_outside, leave_out
        from .stream_outcome import classify, scope_of, stored_outcome
        cfg = load_config()

        # The whole read-modify-write is one retried unit, re-reading the rows inside it
        # (CLAUDE.md commit discipline): nothing in it has a side effect outside the database.
        @retry_on_locked()
        def _observe_and_commit():
            test = db.session.get(ChannelTest, test_id)
            if test is None:
                return None
            result = score_test_quality(test, cfg)
            if result is None:
                return None
            quality, quality_breakdown = result

            channel = db.session.get(Channel, test.channel_id)
            if channel is None:
                return None
            outcome = classify(test, signals) if signals is not None else stored_outcome(test)
            scope = scope_of(outcome)

            # An event or team channel checked outside its game's time: the test stays on its
            # history, says why, and moves neither the score nor the streak, pass or fail
            # (dev/changelog/2372).
            event_id = game_outside(test, channel, outcome)
            if event_id is not None:
                leave_out(test, event_id)
                test.scope = scope
                db.session.commit()
                return channel.id, event_id

            copies = stream_copies(channel, scope)

            # Consecutive-failure streak (dev/changelog/478) - a signal distinct from the
            # score blended below, see channel_groups.is_streaking / channel_failing_reason.
            # CANCELLED already returned above (score_test_quality excludes it), so this only
            # ever sees FAILED (increment) or COMPLETED (reset) - the streak is neither
            # extended nor broken by a test that wasn't the channel's fault.
            # The streak follows the scope: `copies` is empty unless this is the stream's fact.
            for row in [channel] + copies:
                if test.status == TEST_STATUS_FAILED:
                    row.consecutive_test_failures = (row.consecutive_test_failures or 0) + 1
                elif test.status == TEST_STATUS_COMPLETED:
                    row.consecutive_test_failures = 0

            weight = observation_weight(test.duration_seconds, cfg)
            new_score, new_count, new_updated_at, blend_breakdown = blend_observation(
                channel, quality, test.test_started_at, weight, cfg, scope, copies=copies)
            test.scope = scope
            test.quality_score = quality
            test.lifetime_score_after = round(new_score)
            test.quality_breakdown = json.dumps(quality_breakdown)
            test.blend_breakdown = json.dumps(blend_breakdown)
            db.session.commit()
            return None

        left_out = _observe_and_commit()
        if left_out is not None:
            log.info('Health score: channel %d\'s test %d ran outside its game\'s time '
                     '(event %d) on an event or team channel and does not count', left_out[0], test_id,
                     left_out[1])


class FailoverObservation(NamedTuple):
    """What apply_failover_health_observation() wrote: the id of its ChannelEvent, which is
    what health_recompute.raise_scope() takes, and the scope it was stored with."""
    event_id: int
    scope: str


def departure_carrier(recording_id: int, channel_id: int) -> dict:
    """The subscription and login that were carrying `recording_id` on `channel_id`, as the
    two ChannelEvent columns the usage ledger counts a failover on (dev/changelog/2028): read
    from the newest segment the recording captured there, which its launch stamped. Empty when
    there is none, or it carries no stamp. One indexed read, inside the caller's unit."""
    from . import db
    from .database import RecordingSegment
    row = (db.session.query(RecordingSegment.carrier_account_id, RecordingSegment.login_id)
           .filter(RecordingSegment.recording_id == recording_id,
                   RecordingSegment.channel_id == channel_id)
           .order_by(RecordingSegment.id.desc()).first())
    if row is None:
        return {}
    return {'carrier_account_id': row[0], 'login_id': row[1]}


@retry_on_locked()
def apply_failover_health_observation(app, channel_id: int, recording_id: int, reason: str = '',
                                      stderr_tail: str = '', scope: Optional[str] = None,
                                      moved_to: str = 'another channel'):
    """Blend a fail-floor observation into a channel abandoned mid-recording by a
    failover (app/recorder.py::failover_group_member, a group member or another channel
    carrying the recording's game - dev/changelog/1793) - its feed
    demonstrably died while being recorded, which is exactly the signal the
    recording fail floor represents. Unlike apply_recording_health_observation
    this never touches the Recording row: the recording itself is still running
    (on another member) and gets its own terminal observation later.

    Also writes a CHANNEL_FAILOVER_HEALTH_OBSERVATION ChannelEvent on the abandoned
    channel - without it this score hit was a silent DB mutation with no entry on the
    channel's own Activity Timeline (dev/docs/BUGS.md 2026-08-10).

    `stderr_tail` is ffmpeg's stderr for the read the recording gave up on. A refusal or a
    host that cannot be reached makes this the account's fact, anything else one that could
    be the stream's or the account's (stream_outcome.departure_scope); either way it moves
    this row's score alone, and the event says which. `scope` overrides that reading for a
    caller that already knows more than the stderr does: a recording that has just seen the
    same stream fail the same way on a second account passes SCOPE_STREAM
    (dev/changelog/1885). `moved_to` completes "the recording moved to ..." on the channel's
    timeline. Returns a FailoverObservation, or None when the channel is gone.
    """
    with app.app_context():
        import json
        from . import db
        from .config import load_config
        from .database import Channel, Recording, ChannelEvent, CHANNEL_FAILOVER_HEALTH_OBSERVATION
        from datetime import datetime

        channel = db.session.get(Channel, channel_id)
        if channel is None:
            return
        cfg = load_config()
        rs_cfg = cfg.get('channel_testing', {}).get('recording_score', {})
        quality = rs_cfg.get('fail_floor', RECORDING_FAIL_FLOOR_DEFAULT)
        # No finished-observation duration exists yet (the recording is still running on
        # another member) - weight on how long this member was actually being recorded
        # for, i.e. real usage lost, not a flat multiplier.
        recording = db.session.get(Recording, recording_id)
        elapsed = 0.0
        if recording is not None and recording.start_time is not None:
            elapsed = max((datetime.utcnow() - recording.start_time).total_seconds(), 0.0)
        weight = observation_weight(elapsed, cfg)
        observed_at = datetime.utcnow()
        if scope is None:
            from .stream_outcome import departure_scope
            scope = departure_scope(stderr_tail)
        new_score, new_count, new_updated_at, blend_breakdown = blend_observation(
            channel, quality, observed_at, weight, cfg, scope)

        if blend_breakdown['first_observation']:
            score_note = f'score set to {new_score:.0f}'
        else:
            score_note = f'health score {blend_breakdown["old_score"]:.0f} -> {new_score:.0f}'
        detail = (f'Feed died mid-recording ({reason}) and the recording moved to '
                  f'{moved_to} - {score_note}')
        event = ChannelEvent(
            channel_id=channel_id,
            timestamp=observed_at,
            event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION,
            detail=detail,
            extra_data=json.dumps({
                'recording_id': recording_id, 'reason': reason, 'scope': scope,
                'quality': quality, 'blend_breakdown': blend_breakdown,
            }),
            **departure_carrier(recording_id, channel_id),
        )
        db.session.add(event)
        db.session.commit()
        return FailoverObservation(event.id, scope)


@retry_on_locked()
def _apply_capture_fail_floor_observation(app, channel_id: int, recording_id: int,
                                          segment_number: int, event_type: str,
                                          describe, extra=None):
    """Blend one flat fail-floor observation into a member on the strength of what its feed
    served during a recording, and write the ChannelEvent that says so.

    `describe(score_note)` returns the event's detail sentence, so each caller owns its own
    wording while the blend, the weight and the event shape stay in one place.

    Deliberately NOT weighted by how long the segment ran. These are categorical verdicts,
    not proportional ones: a feed that says "this channel is down" takes five seconds to say
    it, so duration-scaling them the way a recording's own observation is scaled would round
    the finding away to nothing. Weight 1.0 makes each count as much as one reference-length
    health check, which is the same evidence arriving by a different route.

    Never touches the Recording row: the recording is still running and gets its own
    terminal observation later.

    Both verdicts are facts about the stream (the provider answers every account with the
    same clip, and a feed that races ahead is a loop at the source), so every copy's score
    takes the observation.
    """
    with app.app_context():
        import json
        from . import db
        from .config import load_config
        from .database import Channel, ChannelEvent, SCOPE_STREAM
        from datetime import datetime
        scope = SCOPE_STREAM

        if channel_id is None:
            return
        channel = db.session.get(Channel, channel_id)
        if channel is None:
            return
        cfg = load_config()
        rs_cfg = cfg.get('channel_testing', {}).get('recording_score', {})
        quality = rs_cfg.get('fail_floor', RECORDING_FAIL_FLOOR_DEFAULT)
        observed_at = datetime.utcnow()
        new_score, new_count, new_updated_at, blend_breakdown = blend_observation(
            channel, quality, observed_at, 1.0, cfg, scope)

        if blend_breakdown['first_observation']:
            score_note = f'score set to {new_score:.0f}'
        else:
            score_note = f'health score {blend_breakdown["old_score"]:.0f} -> {new_score:.0f}'
        payload = {'recording_id': recording_id, 'segment_number': segment_number,
                   'scope': scope, 'quality': quality, 'blend_breakdown': blend_breakdown}
        payload.update(extra or {})
        db.session.add(ChannelEvent(
            channel_id=channel_id,
            timestamp=observed_at,
            event_type=event_type,
            detail=describe(score_note) + shared_note(blend_breakdown),
            extra_data=json.dumps(payload),
            **departure_carrier(recording_id, channel_id),
        ))
        db.session.commit()


def apply_placeholder_health_observation(app, channel_id: int, recording_id: int,
                                         segment_number: int):
    """Blend a fail-floor observation into a member that answered a recording with the
    provider's "channel offline" placeholder clip instead of the channel
    (app/watchdog.py, dev/changelog/957).

    Fires on every discarded segment, including the ones where nothing moves - a one-member
    group, a non-group recording, or a member that had been delivering and is being given
    its three strikes. The score hit is about what the feed served, not about whether there
    was somewhere better to go.
    """
    from .database import CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION

    def describe(score_note):
        return (f'Served a provider placeholder clip instead of the channel during a '
                f'recording (segment {segment_number}) - the segment was discarded rather '
                f'than joined into the final file - {score_note}')

    _apply_capture_fail_floor_observation(
        app, channel_id, recording_id, segment_number,
        CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION, describe)


def apply_fast_delivery_health_observation(app, channel_id: int, recording_id: int,
                                           segment_number: int, ratio: float,
                                           window_seconds: float):
    """Blend a fail-floor observation into a member whose feed delivered content faster
    than real time for a sustained window during a recording (app/watchdog.py,
    dev/changelog/964).

    Same flat fail floor as the placeholder observation above, and for the same reason: the
    capture was worth nothing whatever its byte count, so scaling the hit by how long the
    member managed to keep it up would reward the feeds that wasted the most disk. Fires on
    every detection, including the strikes that restart on the same member and the ones with
    nowhere to move.
    """
    from .database import CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION

    def describe(score_note):
        return (f'Delivered video at {ratio:.2f}x real time for {window_seconds:.0f}s straight '
                f'during a recording (segment {segment_number}) - a feed running this far '
                f'ahead is not showing live content, so the capture was stopped rather than '
                f'left to fill the recording with it - {score_note}')

    _apply_capture_fail_floor_observation(
        app, channel_id, recording_id, segment_number,
        CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION, describe,
        extra={'ratio': round(ratio, 2), 'window_seconds': round(window_seconds, 1)})


@retry_on_locked()
def apply_play_health_observation(channel_id: int, reason: str, words: str, detail: str,
                                  seconds_on_channel: float, flat: bool, cfg: Optional[dict] = None,
                                  scope: Optional[str] = None) -> Optional[int]:
    """Blend the recording fail floor into a channel an IPTV output play left because its
    stream went bad, and write the CHANNEL_PLAY_HEALTH_OBSERVATION that says so - what a
    recording's departure for the same verdict writes, so a play and a recording of one feed
    leave the same mark on it (CLAUDE.md, recordings and plays judge a stream the same way).

    `flat` is the recorder's categorical verdicts, the placeholder and fast delivery, which it
    weighs 1.0 whatever their length (_apply_capture_fail_floor_observation); every other
    departure is weighed by how long the play was on the channel, as
    apply_failover_health_observation weighs a recording's time on a member. `reason` is the
    play's REASON_* code, `words` what it means in a sentence. Requires an app context; written
    by the play log's thread (output_feed._log_loop), never by the thread that moved the play.
    `cfg` is the caller's, read once for a batch. `scope` is whose fact the departure is
    (output_feed._departure_scope): the stream's reaches every copy's score. Returns the
    ChannelEvent's id, which a later answer from another account's copy raises
    (health_recompute.raise_scope), or None when the channel is gone.
    """
    from datetime import datetime
    from . import db
    from .config import load_config
    from .database import Channel, ChannelEvent, CHANNEL_PLAY_HEALTH_OBSERVATION

    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return None
    cfg = cfg if cfg is not None else load_config()
    quality = cfg.get('channel_testing', {}).get('recording_score', {}).get(
        'fail_floor', RECORDING_FAIL_FLOOR_DEFAULT)
    weight = 1.0 if flat else observation_weight(seconds_on_channel, cfg)
    observed_at = datetime.utcnow()
    new_score, new_count, new_updated_at, blend_breakdown = blend_observation(
        channel, quality, observed_at, weight, cfg, scope)
    if blend_breakdown['first_observation']:
        score_note = f'score set to {new_score:.0f}'
    else:
        score_note = f'health score {blend_breakdown["old_score"]:.0f} -> {new_score:.0f}'
    event = ChannelEvent(
        channel_id=channel_id, timestamp=observed_at, event_type=CHANNEL_PLAY_HEALTH_OBSERVATION,
        detail=(f'An IPTV player watching through the IPTV output left this channel after '
                f'{seconds_on_channel:.0f}s: it {words}' + (f' ({detail[:300]})' if detail else '')
                + f' - {score_note}' + shared_note(blend_breakdown)),
        extra_data=json.dumps({'reason': reason, 'seconds_on_channel': round(seconds_on_channel, 1),
                               'scope': scope,
                               'quality': quality, 'blend_breakdown': blend_breakdown}))
    db.session.add(event)
    db.session.commit()
    return event.id


@retry_on_locked()
def apply_clean_play_health_observation(channel_id: int, seconds_on_channel: float, reconnects: int,
                                        reconnects_complete: bool, cfg: Optional[dict] = None) -> None:
    """Blend a stretch an IPTV output play spent on a channel with nothing against its feed into
    the channel's score, and write the CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION that says so - the
    other half of apply_play_health_observation (dev/changelog/1841).

    Scored and weighed as a finished recording's own observation is: the same
    score_recording_metrics_quality over the stretch's time, the same observation_weight. A play
    never restarts on a channel - a stall moves it - so downtime and restarts are 0 and the
    reconnects ffmpeg made to the channel on its own are what can cost it, as they cost a
    recording's segment. `reconnects_complete` False means the spool scan hit its bound and the
    count is a floor. Requires an app context; written by the play log's thread. `cfg` is the
    caller's, read once for a batch.
    """
    from datetime import datetime
    from . import db
    from .config import load_config
    from .database import Channel, ChannelEvent, CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION, SCOPE_STREAM
    from .fmt_utils import fmt_duration
    # Content arrived, so the stream and the account both work, and what was measured is the feed.
    scope = SCOPE_STREAM

    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return
    cfg = cfg if cfg is not None else load_config()
    quality, quality_breakdown = score_recording_metrics_quality(
        0, 0, seconds_on_channel, cfg, reconnect_count=reconnects)
    weight = observation_weight(seconds_on_channel, cfg)
    observed_at = datetime.utcnow()
    new_score, new_count, new_updated_at, blend_breakdown = blend_observation(
        channel, quality, observed_at, weight, cfg, scope)
    if blend_breakdown['first_observation']:
        score_note = f'score set to {new_score:.0f}'
    else:
        score_note = f'health score {blend_breakdown["old_score"]:.0f} -> {new_score:.0f}'
    watched = fmt_duration(seconds_on_channel)
    if reconnects:
        floor = '' if reconnects_complete else 'at least '
        times = 'once' if reconnects == 1 and reconnects_complete else f'{floor}{reconnects} times'
        how = (f'for {watched}, and ffmpeg reconnected to it on its own {times} '
               f'(scored {quality}/100)')
    else:
        how = f'for {watched} with no trouble (scored {quality}/100)'
    db.session.add(ChannelEvent(
        channel_id=channel_id, timestamp=observed_at,
        event_type=CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION,
        detail=(f'An IPTV player watched this channel through the IPTV output {how} - {score_note}'
                + shared_note(blend_breakdown)),
        extra_data=json.dumps({'seconds_on_channel': round(seconds_on_channel, 1), 'scope': scope,
                               'reconnects': reconnects, 'reconnects_complete': reconnects_complete,
                               'quality': quality, 'quality_breakdown': quality_breakdown,
                               'blend_breakdown': blend_breakdown})))
    db.session.commit()


def _departed_member_share(recording_id: int):
    """(downtime_seconds, restart_count, duration_seconds) for the member a recording has
    JUST moved off, read from its GROUP_FAILOVER events.

    Called after failover_group_member has committed its event, so the newest one carries
    `counters_at_failover` = the recording's cumulative counters through the departing
    member, and the one before it (if any) marks where that member's window started. The
    difference is the member's own share - the same subtraction _final_member_success_quality
    does for the member a recording ENDS on, one event earlier.

    Requires an app context. Returns None when the newest event carries no snapshot, which
    is the caller's signal that there is nothing measured to score.
    """
    from .database import RecordingEvent, GROUP_FAILOVER, Recording
    from . import db

    events = (RecordingEvent.query
              .filter_by(recording_id=recording_id, event_type=GROUP_FAILOVER)
              .order_by(RecordingEvent.timestamp.desc(), RecordingEvent.id.desc())
              .limit(2).all())
    if not events:
        return None

    def _snap(ev):
        if ev is None or not ev.extra_data:
            return None
        try:
            return json.loads(ev.extra_data).get('counters_at_failover')
        except (ValueError, TypeError):
            return None

    latest = _snap(events[0])
    if not latest:
        return None
    prior = _snap(events[1]) if len(events) > 1 else None
    start_counters = prior or {}

    downtime = max(0.0, (latest.get('total_downtime_seconds') or 0)
                   - (start_counters.get('total_downtime_seconds') or 0))
    restarts = max(0, (latest.get('total_restart_count') or 0)
                   - (start_counters.get('total_restart_count') or 0))

    # Window start: the previous failover, or the recording's own start for the first
    # member. Both ends come from event timestamps rather than utcnow() so a slow commit
    # cannot stretch the window and flatter the member's instability rate.
    start_at = None
    if len(events) > 1 and prior is not None:
        start_at = events[1].timestamp
    if start_at is None:
        recording = db.session.get(Recording, recording_id)
        start_at = recording.start_time if recording is not None else None
    duration = 0.0
    if start_at is not None and events[0].timestamp is not None:
        duration = max((events[0].timestamp - start_at).total_seconds(), 0.0)
    return downtime, restarts, duration


@retry_on_locked()
def apply_stall_demotion_health_observation(app, channel_id: int, recording_id: int,
                                            reason: str = ''):
    """Blend a MEASURED observation into a group member a recording moved off because it
    kept stalling (app/recorder.py::failover_group_member with demote=True).

    Deliberately not apply_failover_health_observation, which hands the channel the flat
    recording fail floor. That is the right answer for a feed that died and the wrong one
    here: the member that motivated this feature delivered 104% of its expected content
    across 27 stalls, so a fail floor would have been a lie about a working feed. This
    scores it through score_recording_metrics_quality on its own share instead, where the
    stalls still hit both terms - every stall banks its dead air into downtime and forces
    a restart the instability term charges for - so a member that stalls more scores worse,
    proportionally rather than categorically (dev/changelog/889).

    Never touches the Recording row: the recording is still running on another member and
    gets its own terminal observation later.
    """
    with app.app_context():
        from . import db
        from .config import load_config
        from .database import (Channel, ChannelEvent, SCOPE_UNCONFIRMED,
                               CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION)
        from datetime import datetime
        # A feed that keeps stalling has been seen from a bad stream and from one bad host.
        scope = SCOPE_UNCONFIRMED

        channel = db.session.get(Channel, channel_id)
        if channel is None:
            return
        share = _departed_member_share(recording_id)
        if share is None:
            # No snapshot means nothing measured to score. Silence here is safe: the
            # demotion itself is already on the recording's event log, and inventing a
            # score from counters that span other members would be worse than none.
            log.warning('Recording %d: no failover snapshot for channel %d - stall '
                        'demotion recorded no health observation', recording_id, channel_id)
            return
        downtime, restarts, duration = share

        cfg = load_config()
        quality, quality_breakdown = score_recording_metrics_quality(
            downtime, restarts, duration, cfg)
        quality_breakdown['member_share'] = {
            'reason': 'stall-rate demotion - departing channel share only',
            'downtime_seconds': round(downtime), 'restarts': restarts,
            'duration_seconds': round(duration),
        }
        weight = observation_weight(duration, cfg)
        observed_at = datetime.utcnow()
        new_score, new_count, new_updated_at, blend_breakdown = blend_observation(
            channel, quality, observed_at, weight, cfg, scope)

        if blend_breakdown['first_observation']:
            score_note = f'score set to {new_score:.0f}'
        else:
            score_note = f'health score {blend_breakdown["old_score"]:.0f} -> {new_score:.0f}'
        detail = (f'Kept stalling during a recording ({reason}) - moved to another channel '
                  f'of the merged channel and demoted for the rest of that recording. Scored {quality}/100 '
                  f'on its own share: {downtime:.0f}s lost and {restarts} restarts over '
                  f'{duration / 60:.0f} min - {score_note}')
        db.session.add(ChannelEvent(
            channel_id=channel_id,
            timestamp=observed_at,
            event_type=CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION,
            detail=detail,
            extra_data=json.dumps({
                'recording_id': recording_id, 'reason': reason, 'scope': scope,
                'quality': quality, 'quality_breakdown': quality_breakdown,
                'blend_breakdown': blend_breakdown,
            }),
            **departure_carrier(recording_id, channel_id),
        ))
        db.session.commit()


def _final_member_success_quality(recording, cfg: dict) -> Tuple[int, dict]:
    """Quality score for the channel a COMPLETED recording *ended* on.

    For a recording that failed over - a group's, or a game's onto another channel carrying
    it (dev/changelog/1793) - the recording's cumulative downtime/restart counters span every
    channel it went through, blaming the final feed for downtime on the dead feeds it
    escaped. Score the final channel from only its own share (cumulative minus the snapshot
    stored in the last GROUP_FAILOVER event). A recording that never failed over scores from
    the whole recording (share == cumulative).
    """
    from .database import RecordingEvent, GROUP_FAILOVER
    from datetime import datetime

    last = (RecordingEvent.query
            .filter_by(recording_id=recording.id, event_type=GROUP_FAILOVER)
            .order_by(RecordingEvent.timestamp.desc(), RecordingEvent.id.desc())
            .first())
    snap = None
    if last is not None and last.extra_data:
        try:
            snap = json.loads(last.extra_data).get('counters_at_failover')
        except (ValueError, TypeError):
            snap = None
    if not snap:
        return score_recording_success_quality(recording, cfg)

    downtime = max(0.0, (recording.total_downtime_seconds or 0) - (snap.get('total_downtime_seconds') or 0))
    restarts = max(0, (recording.total_restart_count or 0) - (snap.get('total_restart_count') or 0))
    # Final member's active window: from the last failover to the end of capture. The
    # observation is emitted at the capture/concat boundary, before completed_at exists, so
    # utcnow() is the end of that window; falling back to duration_seconds (the whole
    # scheduled span, including every dead member before the failover) would understate the
    # instability rate. completed_at is still honored when the caller runs after the row finished.
    duration = recording.duration_seconds or 0
    if last.timestamp is not None:
        end = recording.completed_at or datetime.utcnow()
        duration = max((end - last.timestamp).total_seconds(), 0)

    reconnects = sum(s.reconnect_count or 0 for s in recording.segments
                     if last.timestamp is None or s.started_at is None
                     or s.started_at >= last.timestamp)
    quality, breakdown = score_recording_metrics_quality(downtime, restarts, duration, cfg,
                                                         reconnect_count=reconnects)
    breakdown['member_share'] = {
        'reason': 'merged channel failover - final channel share only',
        'downtime_seconds': round(downtime), 'restarts': restarts, 'reconnects': reconnects,
        'duration_seconds': round(duration),
    }
    return quality, breakdown


def apply_recording_health_observation(app, recording_id: int, outcome: str,
                                       stderr_tail: Optional[str] = None):
    """Blend a just-terminated recording's quality into its channel's score, and - for a
    group-backed recording - into the group's own score too.

    outcome: 'success' (COMPLETED) or 'failed' (a channel-attributable FAILED - caller is
    responsible for only invoking this for outcomes that actually reflect stream quality,
    not local infra failures). Called after the recording's own status-transition commit
    has already succeeded - never combined with it.

    The channel blend and the group blend each get their own retry_on_locked commit closure
    (CLAUDE.md: never two commits in one whole-function retry unit).

    A recording that completed scored content that arrived, which is a fact about the stream
    and reaches every copy's score. One that failed is the account's when `stderr_tail` (ffmpeg's
    stderr for the read it gave up on) says the login was refused or the host cannot be
    reached, and otherwise a failure that could be either; both stay on the row it ended on.
    The scope is stored in the recording's own blend breakdown.
    """
    with app.app_context():
        from . import db
        from .config import load_config
        from .database import Recording, Channel, ChannelGroup, SCOPE_STREAM
        from .stream_outcome import departure_scope
        from datetime import datetime

        recording = db.session.get(Recording, recording_id)
        if recording is None:
            return
        scope = SCOPE_STREAM if outcome == 'success' else departure_scope(stderr_tail)

        cfg = load_config()
        rs_cfg = cfg.get('channel_testing', {}).get('recording_score', {})
        observed_at = recording.completed_at or datetime.utcnow()
        fail_floor = rs_cfg.get('fail_floor', RECORDING_FAIL_FLOOR_DEFAULT)
        # A give-up pulled stop_time back to the moment it happened. It weighs what the whole
        # window would have, or a stream that died sooner would count for less.
        window_seconds = ((recording.scheduled_duration_seconds if recording.gave_up_reason
                           else recording.duration_seconds) or 0)

        # ── Channel-level observation: the feed the recording ended on ──
        if recording.channel_id is not None:
            channel_duration = window_seconds
            if outcome == 'success':
                quality, quality_breakdown = _final_member_success_quality(recording, cfg)
                member_share = quality_breakdown.get('member_share')
                if isinstance(member_share, dict) and 'duration_seconds' in member_share:
                    channel_duration = member_share['duration_seconds']
            else:
                quality = fail_floor
                quality_breakdown = {
                    'base': None, 'fail_floor_applied': True, 'fail_floor_value': quality,
                    'penalties': [], 'final': quality,
                }
            channel_weight = observation_weight(channel_duration, cfg)

            @retry_on_locked()
            def _blend_channel_and_commit():
                channel = db.session.get(Channel, recording.channel_id)
                if channel is None:
                    return
                new_score, new_count, new_updated_at, blend_breakdown = blend_observation(
                    channel, quality, observed_at, channel_weight, cfg, scope)
                rec = db.session.get(Recording, recording_id)
                rec.health_quality_score = quality
                rec.health_quality_breakdown = json.dumps(quality_breakdown)
                rec.health_blend_breakdown = json.dumps(dict(blend_breakdown, scope=scope))
                db.session.commit()

            _blend_channel_and_commit()

        # ── Group-level observation: total-churn health of the group as a whole ──
        # The whole-recording cumulative quality (every member's stalls/restarts combined)
        # is exactly "how much churn it took the group to deliver" - see CLAUDE.md ChannelGroup.
        if recording.group_id is not None:
            if outcome == 'success':
                group_quality, _ = score_recording_success_quality(recording, cfg)
            else:
                group_quality = fail_floor
            group_weight = observation_weight(window_seconds, cfg)

            @retry_on_locked()
            def _blend_group_and_commit():
                group = db.session.get(ChannelGroup, recording.group_id)
                if group is None:
                    return
                new_score, new_count, new_updated_at, _ = blend_health_score(
                    group, group_quality, observed_at, group_weight, cfg
                )
                group.health_score = new_score
                group.health_score_sample_count = new_count
                group.health_score_updated_at = new_updated_at
                db.session.commit()

            _blend_group_and_commit()


def apply_capture_phase_health_observation(app, recording_id: int):
    """Blend a just-finished capture's quality in, independent of what happens next.

    Called once at the capture/concat boundary (app/concatenator.py, as soon as the
    capture is known to have left usable segments on disk). Everything after that point -
    concat, mp4 conversion, move, post-script - is local work whose failure is not channel
    signal, but which used to take the capture's stalls/restarts down with it because the
    only observation on this pipeline sat at the very end of post-processing.

    Idempotent by design: health_quality_score on the row is the "this capture has already
    been observed" marker, so a Retry concat / Retry conversion cannot blend the same
    capture into the channel score a second time.

    Deliberately NOT reached by a user-aborted capture: abort_recording never concatenates,
    so ABORTED stays excluded exactly as before.

    A capture the watchdog gave up on scores 'failed' even though its join goes on to finish:
    the success formula divides downtime by the window and sees nothing of the hours after the
    give-up, so a stream dead for three of four hours would come out looking healthy.
    gave_up_reason is the recorded fact, so a restart before this point scores it the same.
    """
    with app.app_context():
        from . import db
        from .database import Recording

        recording = db.session.get(Recording, recording_id)
        if recording is None:
            return
        if recording.health_quality_score is not None:
            log.debug('Recording %d already carries a health observation - not re-blending',
                      recording_id)
            return
        outcome = 'failed' if recording.gave_up_reason else 'success'

    apply_recording_health_observation(app, recording_id, outcome)


# Below this the correction weighs what the recording weighs. At its fixed weight of 1 it could
# not move a score that a 5 hour recording had just set at weight 24.5: recording 32's picture
# and sound were 112 s apart and it would still have read 86 (dev/changelog/1425).
CAPTURE_CORRECTION_FULL_WEIGHT_BELOW = 90


def score_capture_quality_correction(timeline_deficit_seconds: float, near_empty_seconds: float,
                                     span_seconds: float, cfg: dict,
                                     picture_sound_apart_seconds: float = None
                                     ) -> Tuple[int, dict]:
    """Pure: 0-100 quality for the postprocess damage/near-empty correction bolt-on.

    Deliberately scoped to what the file shows (timeline_deficit_seconds, near_empty_seconds,
    how far apart the picture and sound end) - never
    total_downtime_seconds or restart counts, which the primary capture-phase observation
    (apply_recording_health_observation) already fully accounts for. Re-reading those here
    would double-count the same lost time under a different name; this formula only ever
    sees information the primary observation never had (it runs before the file is probed).
    Quality is 100 when nothing was found - itself positive evidence under count-based decay.
    """
    rs_cfg = cfg.get('channel_testing', {}).get('recording_score', {})
    span = span_seconds or 0
    missing_pct = (timeline_deficit_seconds or 0) / span * 100 if span else 0.0
    near_empty_pct = (near_empty_seconds or 0) / span * 100 if span else 0.0
    damage_penalty = missing_pct * rs_cfg.get('damage_penalty_per_pct_missing', 3)
    near_empty_penalty = near_empty_pct * rs_cfg.get('near_empty_penalty_per_pct', 2)
    # Flat, not per second: a recording out of step by 10 s is unwatchable already.
    apart_penalty = rs_cfg.get('out_of_step_penalty', 80) if picture_sound_apart_seconds else 0
    quality = round(_clamp(100 - damage_penalty - near_empty_penalty - apart_penalty))
    breakdown = {
        'base': 100, 'fail_floor_applied': False, 'final': quality,
        'penalties': [
            p for p in [
                {'reason': 'timeline_damage',
                 'detail': f'{timeline_deficit_seconds or 0:.0f}s missing of {span:.0f}s '
                           f'({missing_pct:.1f}%)', 'amount': -damage_penalty} if missing_pct else None,
                {'reason': 'near_empty',
                 'detail': f'{near_empty_seconds or 0:.0f}s near-empty of {span:.0f}s '
                           f'({near_empty_pct:.1f}%)', 'amount': -near_empty_penalty} if near_empty_pct else None,
                {'reason': 'out_of_step',
                 'detail': f'picture and sound end {picture_sound_apart_seconds or 0:.0f}s apart',
                 'amount': -apart_penalty} if apart_penalty else None,
            ] if p is not None
        ],
    }
    return quality, breakdown


@retry_on_locked()
def apply_capture_quality_correction(app, recording_id: int, analysis_completed_at=None):
    """Blend a small, second observation once postprocessing has measured timeline damage
    and near-empty/slate content - information the primary capture-phase observation
    (apply_recording_health_observation) never had, since it runs before the file is probed.
    Always called (not gated on damage found) - see score_capture_quality_correction().

    `analysis_completed_at`, when given, is written to the recording in THIS function's
    commit. It belongs here rather than in the caller because this blend is the one step of
    the post-capture analysis phase that increments rather than recomputes, so the phase's
    completion stamp and the blend have to land together or a crash between them lets the
    resume blend a second time - which is how two channels ended up holding scores their own
    observation ledger could not reproduce (dev/changelog/951). The caller owns the meaning of
    the stamp; this function owns only its atomicity.

    A recording with no channel (URL-only, or its channel deleted since capture) has nothing
    to blend, but its analysis still finished, so the stamp is committed on that path too -
    otherwise every resume re-reads the file and claims an earlier check did not finish
    (dev/changelog/991). Each path reaches exactly one commit, which is what makes the
    whole-function retry safe.
    """
    with app.app_context():
        from . import db
        from .config import load_config
        from .database import Channel, Recording, SCOPE_STREAM
        from datetime import datetime
        # What the finished file shows of the content that arrived: a fact about the stream.
        scope = SCOPE_STREAM

        recording = db.session.get(Recording, recording_id)
        if recording is None:
            return
        channel = (db.session.get(Channel, recording.channel_id)
                   if recording.channel_id is not None else None)
        if channel is None:
            log.info('Recording %d: no channel to score (channel_id=%s) - capture-quality '
                     'correction not blended', recording_id, recording.channel_id)
            if analysis_completed_at is not None:
                recording.analysis_completed_at = analysis_completed_at
                db.session.commit()
            return

        cfg = load_config()
        rs_cfg = cfg.get('channel_testing', {}).get('recording_score', {})
        quality, breakdown = score_capture_quality_correction(
            recording.timeline_deficit_seconds, recording.near_empty_seconds,
            recording.duration_seconds, cfg,
            picture_sound_apart_seconds=recording.picture_sound_apart_seconds)

        weight = rs_cfg.get('capture_quality_source_weight', 1.0)
        if quality < CAPTURE_CORRECTION_FULL_WEIGHT_BELOW:
            weight = max(weight, observation_weight(recording.duration_seconds, cfg))
        observed_at = datetime.utcnow()
        blend_observation(channel, quality, observed_at, weight, cfg, scope)
        # The blend instant is not otherwise on the row, and a replay has to place this
        # observation where it actually ran (app/health_recompute.py::observation_ledger).
        breakdown['observed_at'] = _iso(observed_at)
        breakdown['source_weight'] = weight
        breakdown['scope'] = scope
        recording.capture_quality_breakdown = json.dumps(breakdown)
        if analysis_completed_at is not None:
            recording.analysis_completed_at = analysis_completed_at
        db.session.commit()


def channel_failing_reason(test, channel, cfg) -> Optional[str]:
    """Human-readable reason this channel should be considered failing for recording
    purposes, or None if it is fine (DESIGN-prerecord-checks.md §1, streak rule added
    dev/changelog/478).

    `test` is the just-finalized ChannelTest, or None when evaluating from the channel's
    current state alone (the group rule, and the schedule-time check - see
    assess_scheduled_recording_impact / evaluate_and_alert_recording). A CANCELLED test
    hits neither rule 1 nor rule 2 below: rule 1 only fires on a literal 'FAILED' status,
    and rule 2 reads the channel's current effective_score, which a CANCELLED test never
    touched (score_test_quality excludes it from blending). Rule 3 (the streak) is
    channel-level state, not test-dependent, so it fires the same way regardless of `test`.

    Rules, in order:
      1. The just-finished test hard-failed.
      2. consecutive_test_failures >= failing_streak_threshold - a channel with a good
         prior history can sit well above the score threshold through weeks of hard
         failures (blend_health_score decays by time-since-observation, not by streak
         length); this is a deliberately separate signal, never folded into effective_score
         (CLAUDE.md "one flag, one meaning").
      3. effective_score bands at or below `channel_testing.failing_band`.

    Rule 3 is declared as a band rather than a raw score (dev/changelog/771) so the warning
    speaks the same vocabulary the badges do; the numeric cut point is derived from the
    band's cut points, never stored a second time.
    """
    from .database import TEST_STATUS_FAILED
    if test is not None and test.status == TEST_STATUS_FAILED:
        return f'health check failed: {test.error_detail or "no data received"}'

    from .channel_groups import effective_score, is_streaking, DEFAULT_FAILING_STREAK_THRESHOLD
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    if is_streaking(channel, streak_threshold):
        return (f'failed its last {channel.consecutive_test_failures} consecutive '
                f'health checks')

    from .health_bands import (BAND_NAMES, band_by_key, band_for, failing_band_key,
                               failing_threshold, resolve_bands)
    bands = resolve_bands(cfg)
    threshold = failing_threshold(cfg, bands)
    if threshold is None:
        return None
    score = effective_score(channel)
    if score < threshold and channel.health_score is None:
        # Not a score: what a channel never observed ranks as, which its category's record can
        # put under the bar (dev/changelog/2447).
        from .event_channels import record_of, record_words
        record = record_of(channel.account_id, channel.category_name)
        if record is not None and record.rank < threshold:
            return (f'it has no health score of its own yet, and {record_words(record)} '
                    f'({channel.category_name})')
    if score < threshold:
        band = band_by_key(bands, band_for(score, bands))
        band_label = band.label if band is not None else 'unbanded'
        return (f'effective health score {score} is {band_label} - '
                f'{BAND_NAMES[failing_band_key(cfg)]} or below counts as failing')
    return None


#: Said in a "channel failing" warning when the trouble is the stream's own.
STREAM_TROUBLE = 'the stream itself is the trouble, on every account that carries it'


def stream_failing_reason(test, channel, cfg) -> Optional[str]:
    """channel_failing_reason() for a single-channel recording, judged on the stream
    (DESIGN-provider-streams.md 7.4, dev/changelog/1885): None while the channel is fine, and
    None too while another account's usable copy of the same stream is - the recording would
    start there. When it does give a reason it says whose trouble it is, from the test's own
    scope when there is one: the stream's on every account, this account's alone, or not yet
    known."""
    reason = channel_failing_reason(test, channel, cfg)
    if reason is None:
        return None
    from .database import (SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED,
                           TEST_STATUS_FAILED)
    from .duplicate_streams import usable_copies
    if (test is not None and test.status == TEST_STATUS_FAILED
            and test.scope == SCOPE_STREAM):
        # The test just said the stream itself is down. Every account's copy is that same
        # stream, so none of them is somewhere to start, whatever its stored standing.
        return f'{reason} - {STREAM_TROUBLE}'
    copies = [c for c in usable_copies(channel, cfg) if c.account_id != channel.account_id]
    # A copy nobody has ever observed is unknown, not healthy, and holds nothing back.
    if any(c.health_score is not None and channel_failing_reason(None, c, cfg) is None
           for c in copies):
        return None
    scope = test.scope if test is not None else None
    if scope == SCOPE_STREAM:
        whose = STREAM_TROUBLE
    elif scope == SCOPE_ACCOUNT:
        whose = ('the trouble is this account\'s, and no other account carries a healthy '
                 'copy of the stream' if copies else 'the trouble is this account\'s')
    elif scope == SCOPE_UNCONFIRMED or scope is None:
        whose = ('no other account carries a healthy copy of the stream' if copies else None)
    else:
        raise ValueError(f'unknown observation scope {scope!r}')
    return f'{reason} - {whose}' if whose else reason


def _apply_failing_alert(rec, name: str, reason: Optional[str], source: str, is_group: bool):
    """Create-or-dismiss the standing RECORDING_CHANNEL_FAILING alert for one
    (recording, channel-or-group) pair, keyed by `source` - the standing-alert pattern's
    two halves, app/alerts.py::has_open_alert() and dismiss_open_alerts()."""
    from .alerts import create_alert, dismiss_open_alerts, has_open_alert
    from .tz_utils import format_local

    if reason is None:
        dismiss_open_alerts('RECORDING_CHANNEL_FAILING', source)
        return
    if has_open_alert('RECORDING_CHANNEL_FAILING', source):
        return
    label = 'Merged channel' if is_group else 'Channel'
    create_alert(
        'RECORDING_CHANNEL_FAILING',
        f'Scheduled recording channel failing: {rec.name}',
        body=(f'{label} "{name}" backing scheduled recording "{rec.name}" '
              f'(starts {format_local(rec.start_time)}) is failing: {reason}.'),
        source=source, recording_id=rec.id)
    # Read again after the raise, not before: a start landing between the caller's
    # SCHEDULED read and this write runs its dismiss first and finds nothing, and the
    # warning then stood over a recording already finished, in a card with no Dismiss
    # (dev/changelog/1361). A start after this read finds the row and clears it itself.
    from .database import REC_STATUS_SCHEDULED
    if _recording_status(rec.id) != REC_STATUS_SCHEDULED:
        dismiss_open_alerts('RECORDING_CHANNEL_FAILING', source)


def _recording_status(recording_id: int) -> Optional[str]:
    """The recording's committed status, read past the session's identity map."""
    from . import db
    from .database import Recording
    return db.session.query(Recording.status).filter(Recording.id == recording_id).scalar()


def _group_failing_reason(group, cfg) -> Optional[str]:
    """Group-level failing reason for whichever member record-start would pick right
    now - score/streak rule only (test=None), since there is no single "just-finished
    test" for a whole group. Shared by evaluate_and_alert_recording (creation-time
    check) and assess_scheduled_recording_impact's group loop below."""
    from .channel_groups import pick_best_member, recording_members, DEFAULT_FAILING_STREAK_THRESHOLD
    from .test_lookup import latest_tests_by_channel
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    members = recording_members(group.memberships)
    latest_by_channel = latest_tests_by_channel([ch.id for ch in members])
    best = pick_best_member(members, latest_by_channel, streak_threshold=streak_threshold)
    if best is None:
        return 'no active channel available in the merged channel'
    return channel_failing_reason(None, best, cfg)


def evaluate_and_alert_recording(rec, cfg):
    """Evaluate whether `rec`'s current channel/group is failing right now (score/streak
    rule only - no fresh test) and raise-or-clear the standing RECORDING_CHANNEL_FAILING
    alert for it. This is the creation-time half of DESIGN-prerecord-checks.md §2 - the
    schedule-time gap the streak rule closes (dev/changelog/478): a recording created
    directly onto an already-streaking channel previously got no warning until the next
    scheduled test happened to run. Called from new_recording_json/new_recording right
    after the recording is created; SCHEDULED-only by construction since it never runs on
    anything else. Best-effort like its reactive sibling below - never raises."""
    try:
        if rec.group_id is not None and rec.group is not None:
            reason = _group_failing_reason(rec.group, cfg)
            _apply_failing_alert(rec, rec.group.name, reason,
                                 source=f'recfail:rec:{rec.id}:grp:{rec.group_id}', is_group=True)
        elif rec.channel_id is not None:
            from . import db
            from .database import Channel
            channel = db.session.get(Channel, rec.channel_id)
            if channel is not None:
                reason = stream_failing_reason(None, channel, cfg)
                _apply_failing_alert(rec, channel.name, reason,
                                     source=f'recfail:rec:{rec.id}:ch:{rec.channel_id}', is_group=False)
    except Exception:
        log.exception('evaluate_and_alert_recording failed for recording %d', rec.id)


def assess_scheduled_recording_impact(app, test_id: int):
    """Reactive half of DESIGN-prerecord-checks.md §2: after a channel test finalizes and
    its score observation is blended in, raise or clear RECORDING_CHANNEL_FAILING alerts
    for any SCHEDULED recording that channel (or a group it belongs to)
    backs. Best-effort - never breaks the calling test run (mirrors
    app/channel_tester.py::_recheck_group_format's guard)."""
    with app.app_context():
        try:
            from . import db
            from .config import load_config
            from .database import ChannelTest, Channel, Recording, REC_STATUS_SCHEDULED

            test = db.session.get(ChannelTest, test_id)
            if test is None:
                return
            channel = db.session.get(Channel, test.channel_id)
            if channel is None:
                return
            cfg = load_config()

            # Direct: group_id must be NULL - a group-backed recording also carries a
            # frozen channel_id (the member picked at record creation), and the
            # established identity precedence in this codebase is group > channel (see
            # app/routes/guide.py::_build_rec_indexes). Without this filter a
            # group-backed recording would be wrongly judged by one member's own hard
            # failure instead of the group rule below.
            reason = stream_failing_reason(test, channel, cfg)
            direct_recs = Recording.query.filter_by(
                status=REC_STATUS_SCHEDULED, channel_id=channel.id, group_id=None).all()
            for rec in direct_recs:
                _apply_failing_alert(
                    rec, channel.name, reason,
                    source=f'recfail:rec:{rec.id}:ch:{channel.id}', is_group=False)

            # A test of one account's copy changes the answer for a recording on another
            # account's copy of the same stream: a pass here clears its warning, and a
            # failure here may leave it with no healthy copy. Each is judged from its own
            # row's standing, one read of the copies per channel that has such a recording.
            from .duplicate_streams import stream_copy_rows
            copies = {c.id: c for c in stream_copy_rows(channel)}
            if copies:
                copy_recs = Recording.query.filter(
                    Recording.status == REC_STATUS_SCHEDULED,
                    Recording.channel_id.in_(list(copies)),
                    Recording.group_id.is_(None)).all()
                from .database import SCOPE_STREAM, TEST_STATUS_FAILED
                stream_down = (test.status == TEST_STATUS_FAILED
                               and test.scope == SCOPE_STREAM)
                reasons = {}
                for rec in copy_recs:
                    copy = copies[rec.channel_id]
                    if copy.id not in reasons:
                        # A stream found down on one account is down on this one too.
                        reasons[copy.id] = (reason if stream_down
                                            else stream_failing_reason(None, copy, cfg))
                    _apply_failing_alert(
                        rec, copy.name, reasons[copy.id],
                        source=f'recfail:rec:{rec.id}:ch:{copy.id}', is_group=False)

            group_ids = {m.group_id for m in channel.group_memberships}
            if group_ids:
                group_recs = Recording.query.filter(
                    Recording.status == REC_STATUS_SCHEDULED,
                    Recording.group_id.in_(group_ids)).all()
                by_group = {}
                for rec in group_recs:
                    by_group.setdefault(rec.group_id, []).append(rec)
                for group_id, recs in by_group.items():
                    group = recs[0].group
                    grp_reason = _group_failing_reason(group, cfg)
                    for rec in recs:
                        _apply_failing_alert(
                            rec, group.name, grp_reason,
                            source=f'recfail:rec:{rec.id}:grp:{group_id}', is_group=True)
        except Exception:
            log.exception('assess_scheduled_recording_impact failed for test %d', test_id)


@retry_on_locked()
def dismiss_recording_failing_alerts(recording_id: int):
    """Auto-dismiss any active RECORDING_CHANNEL_FAILING alert(s) for `recording_id` -
    called whenever a recording leaves SCHEDULED (started, cancelled, deleted): a
    warning about a recording that no longer exists (in that state) is noise
    (DESIGN-prerecord-checks.md §2). No-op if none exist. Whole-function retry is safe
    here: every retry re-queries fresh and the only side effect is this commit."""
    from . import db
    from .alerts import mark_cleared
    from .database import Alert

    prefix = f'recfail:rec:{recording_id}:'
    mark_cleared(Alert.query.filter(
        Alert.alert_type == 'RECORDING_CHANNEL_FAILING',
        Alert.source.like(f'{prefix}%'),
        Alert.dismissed_at.is_(None)).all())
    db.session.commit()


def reconcile_recording_failing_alerts() -> int:
    """Clear every open RECORDING_CHANNEL_FAILING whose recording is no longer SCHEDULED,
    and return how many. Called at startup.

    The warning is about a recording that has not started, so once it has started, ended or
    gone the row describes nothing - yet the inline clears run once, at the moment the
    recording leaves SCHEDULED, and a raise that landed after that moment stood in Active
    alerts for six weeks over a COMPLETED recording (dev/changelog/1361). Deciding from the
    recording's own status closes every such gap, whatever opened it.
    """
    from . import db
    from .alerts import mark_cleared
    from .database import Alert, Recording, REC_STATUS_SCHEDULED

    @retry_on_locked()
    def _clear_and_commit():
        rows = Alert.query.filter(Alert.alert_type == 'RECORDING_CHANNEL_FAILING',
                                  Alert.dismissed_at.is_(None)).all()
        if not rows:
            return []
        status_by_id = dict(db.session.query(Recording.id, Recording.status).filter(
            Recording.id.in_({a.recording_id for a in rows if a.recording_id is not None})))
        stale = [a for a in rows if status_by_id.get(a.recording_id) != REC_STATUS_SCHEDULED]
        cleared = [(a.id, a.recording_id, status_by_id.get(a.recording_id, 'gone'))
                   for a in stale]
        if mark_cleared(stale):
            db.session.commit()
        return cleared

    cleared = _clear_and_commit()
    for alert_id, recording_id, status in cleared:
        log.warning('Alert %d (RECORDING_CHANNEL_FAILING, recording %s) is about a recording '
                    'that is %s - clearing it', alert_id, recording_id, status)
    return len(cleared)
