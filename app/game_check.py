"""Checking a recorded game's channels before it starts (dev/changelog/1805).

Most channels carrying a game have never been health-checked, so the order a recording of it
starts and fails over in (recorder.game_failover_channels()) ranks on nothing. Prod recording
88 started on a dead event channel with 95 others carrying the race. A scheduled recording of a
game therefore gets its channels checked a while before it starts: the recording's own channel
first, then the game's channels in the order the recording would move along them, until enough
have passed on different accounts or the checks run out. Each check is a normal ChannelTest, so
it feeds the health score every later choice reads, and a recording whose own channel failed
moves before it starts to the first that passed.

This module decides what to check and words the outcome. The run itself, which holds the
tester and takes connections, is channel_tester.run_game_check(); its job is the scheduler's
gamecheck_<id>.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Optional

from .fmt_utils import counted

#: A pass this recent says the same thing a new check would, so it is counted, not repeated.
RECENT_PASS = timedelta(hours=2)
#: When a first pass found too few working channels, how long before the start the check runs
#: once more: an event channel can be dark hours before its event and come up near it.
LAST_PASS_LEAD = timedelta(minutes=20)
#: A pass that fires this close to LAST_PASS_LEAD or later is the last one.
_LAST_PASS_SLACK = timedelta(minutes=5)

# What each channel's turn came to. Every value is named wherever an outcome is read.
OUTCOME_PASSED = 'passed'        # checked in this pass and worked
OUTCOME_RECENT = 'recent'        # not checked: it passed a check within RECENT_PASS
OUTCOME_FAILED = 'failed'        # checked in this pass and did not work
OUTCOME_CANCELLED = 'cancelled'  # its check was cut off: a recording took the connection, or Stop
OUTCOME_REFUSED = 'refused'      # not checked: no connection to take (full, blocked, switched off)

# Why a pass ended.
STOP_ENOUGH = 'enough'
STOP_MAX_CHECKS = 'max_checks'
STOP_TIME = 'time'
STOP_END = 'end'
STOP_STOPPED = 'stopped'         # a person pressed Stop on the tester


@dataclass
class Candidate:
    """One channel a pass may check, in the order it would be tried."""
    channel_id: int
    name: str
    account_id: Optional[int]
    account_name: str
    recent_pass: bool = False


@dataclass
class Turn:
    """What one candidate's turn came to."""
    candidate: Candidate
    outcome: str
    reason: str = ''
    test_id: Optional[int] = None


@dataclass
class Pass:
    """One pass over a recording's game channels."""
    turns: List[Turn] = field(default_factory=list)
    stop: str = STOP_END

    def working(self) -> List[Turn]:
        return [t for t in self.turns if t.outcome in (OUTCOME_PASSED, OUTCOME_RECENT)]

    def working_accounts(self) -> set:
        return {t.candidate.account_id for t in self.working()}

    def checked(self) -> int:
        return sum(1 for t in self.turns if t.outcome in (OUTCOME_PASSED, OUTCOME_FAILED,
                                                          OUTCOME_CANCELLED))

    def outcome_of(self, channel_id: int) -> Optional[str]:
        for t in self.turns:
            if t.candidate.channel_id == channel_id:
                return t.outcome
        return None


def settings(cfg: dict) -> dict:
    """channel_testing.game_check, resolved."""
    from .config import config_default
    gc = cfg.get('channel_testing', {}).get('game_check', {})
    return {k: gc.get(k, config_default(f'channel_testing.game_check.{k}'))
            for k in ('enabled', 'lead_minutes', 'passing_wanted', 'max_checks')}


def is_last_pass(start: datetime, now: datetime) -> bool:
    """True when a pass firing at `now` for a recording starting at `start` gets no second."""
    return start - now <= LAST_PASS_LEAD + _LAST_PASS_SLACK


def candidates(rec, first_id: Optional[int], cfg: dict, now: datetime) -> List[Candidate]:
    """The channels to check for `rec`, a recording of a game: `first_id` (the channel the
    recording would start on) first, then the game's channels in the order the recording would
    move along them (recorder.game_failover_channels()). Left out: a channel whose own test switch
    is off, one on an account blocked when the recording starts (the check would open the
    connection the block keeps free, and the recording cannot use it anyway), and one on an
    account whose hosts or logins are all switched off. A few queries and one search."""
    from . import db
    from .account_blocks import blocked_account_ids
    from .account_links import unusable_reasons
    from .database import Account, Channel, TEST_STATUS_COMPLETED
    from .recorder import game_failover_channels
    from .routes.channel_tests import _latest_tests_by_channel
    found = game_failover_channels(rec, now=now, cfg=cfg)
    channels = list(found.channels)
    if first_id is not None:
        first = db.session.get(Channel, first_id)
        channels = [c for c in channels if c.id != first_id]
        if first is not None:
            channels.insert(0, first)
    channels = [c for c in channels if c.test_enabled]
    accounts = {c.account_id for c in channels}
    out_of_use = blocked_account_ids(accounts, at=rec.start_time) | set(unusable_reasons(accounts))
    channels = [c for c in channels if c.account_id not in out_of_use]
    if not channels:
        return []
    names = dict(db.session.query(Account.id, Account.name).filter(
        Account.id.in_({c.account_id for c in channels if c.account_id is not None})))
    latest = _latest_tests_by_channel([c.id for c in channels])
    out = []
    for c in channels:
        t = latest.get(c.id)
        recent = (t is not None and t.status == TEST_STATUS_COMPLETED
                  and (t.test_ended_at or t.test_started_at) >= now - RECENT_PASS)
        out.append(Candidate(c.id, c.name, c.account_id,
                             names.get(c.account_id) or f'account {c.account_id}', recent))
    return out


def _label(c: Candidate) -> str:
    return f'"{c.name}" ({c.account_name})'


def _turn_words(t: Turn) -> str:
    """One turn in words. Every outcome is named."""
    c = t.candidate
    if t.outcome == OUTCOME_PASSED:
        return f'{_label(c)} worked'
    if t.outcome == OUTCOME_RECENT:
        return f'{_label(c)} passed a check in the last {int(RECENT_PASS.total_seconds() // 3600)} hours'
    if t.outcome == OUTCOME_FAILED:
        return f'{_label(c)} failed' + (f': {t.reason}' if t.reason else '')
    if t.outcome == OUTCOME_CANCELLED:
        return f'{_label(c)} was cut off before its check finished' + (f' ({t.reason})' if t.reason else '')
    if t.outcome == OUTCOME_REFUSED:
        return f'{_label(c)} was not checked: {t.reason or "no connection could be taken"}'
    return f'{_label(c)}: {t.outcome}'


def _stop_words(p: Pass, wanted: int, max_checks: int) -> str:
    """Why the pass ended short, or '' when it found enough. Every stop is named."""
    if p.stop == STOP_ENOUGH:
        return ''
    if p.stop == STOP_MAX_CHECKS:
        return f'It stopped after {counted(max_checks, "check")}, the most one pass makes.'
    if p.stop == STOP_TIME:
        return 'It stopped to leave the connection free before the recording starts.'
    if p.stop == STOP_STOPPED:
        return 'It stopped when Stop was pressed on the health checks.'
    if p.stop == STOP_END:
        return (f'No other channel carrying the game was left to check, short of the '
                f'{wanted} on different accounts it looks for.')
    return f'It stopped ({p.stop}).'


def summary(p: Pass, game: str, wanted: int, max_checks: int, next_pass_at: Optional[str],
            tail: str = '') -> str:
    """The event detail for a pass: each channel's turn, what it means for the recording, why it
    ended, and when it checks again."""
    if p.turns:
        parts = [f'Checked the channels carrying {game} before the recording: '
                 + '; '.join(_turn_words(t) for t in p.turns) + '.']
    else:
        parts = [skip_words(p)]
    for extra in (tail, _stop_words(p, wanted, max_checks) if p.turns else ''):
        if extra:
            parts.append(extra)
    if next_pass_at:
        parts.append(f'It checks again {next_pass_at}.')
    return ' '.join(parts)


def skip_words(p: Pass) -> str:
    """Why a pass with no channel to try came to nothing. A pass that tried any says each
    turn instead (summary())."""
    return ('No channel carrying the game could be checked: each one is switched off for '
            'health checks, on an account blocked when the recording starts or switched off, '
            'or the guide no longer lists the game.')


def pass_event(p: Pass, game: str, wanted: int, max_checks: int, next_pass_at: Optional[str],
               start_id: Optional[int], moves: bool) -> tuple:
    """(event type, detail) for a pass. PASSED says the recording will start on a channel that
    worked, or on one nothing found wrong while others worked; FAILED that its channel failed with
    nowhere to move it, or that every channel checked failed; SKIPPED that nothing was learned
    about any channel - every turn cut off or refused, or Stop pressed before anything worked.
    `start_id` is the channel the recording would start on, `moves` whether it is a single-channel
    recording a failed start channel moves (move_target())."""
    from .database import PRE_CHECK_FAILED, PRE_CHECK_PASSED, PRE_CHECK_SKIPPED
    start_outcome = p.outcome_of(start_id) if start_id is not None else None
    remedied = moves and start_id is not None and move_target(p, start_id) is not None
    failed_any = any(t.outcome == OUTCOME_FAILED for t in p.turns)
    tail = ''
    if start_outcome == OUTCOME_FAILED and not remedied:
        event_type = PRE_CHECK_FAILED
        tail = ('The recording is in a channel group, which picks the channel it starts on by '
                'health score when it starts.' if not moves else
                'No other channel carrying the game worked, so the recording stays on it.')
    elif p.working():
        event_type = PRE_CHECK_PASSED
    elif failed_any:
        event_type = PRE_CHECK_FAILED
    else:
        event_type = PRE_CHECK_SKIPPED
    return event_type, summary(p, game, wanted, max_checks, next_pass_at, tail)


def move_recording(recording_id: int, own_id: int, target: Turn, cfg: dict) -> bool:
    """Point a SCHEDULED single-channel recording at `target`'s channel, the first that worked,
    because its own channel `own_id` failed its check, and say so on the recording. True when it
    moved. A conditional UPDATE, as recorder._move_off_full_account's: a start, an edit or a
    cancel that changed the row since the check leaves it as it is now. No seat is taken: the
    start takes one, and moves on again if this account is full then (app/seat_moves.py)."""
    from . import db
    from .accounts import normalize_url
    from .database import (Channel, REC_STATUS_SCHEDULED, RECORDING_MOVED_AFTER_CHECK, Recording,
                           add_recording_event)
    from .db_utils import retry_on_locked
    ch = db.session.get(Channel, target.candidate.channel_id)
    old = db.session.get(Channel, own_id)
    if ch is None or old is None:
        return False
    new_url = normalize_url(ch.stream_url, ch.account, cfg)
    old_label = f'"{old.name}" ({old.account.name if old.account else f"account {old.account_id}"})'
    detail = (f'Moved from {old_label} to {_label(target.candidate)} before the recording started: '
              f'{old_label} failed its check, and {_label(target.candidate)}, which carries the same '
              f'game, worked.')

    @retry_on_locked()
    def _move_and_commit():
        moved = Recording.query.filter(
            Recording.id == recording_id,
            Recording.status == REC_STATUS_SCHEDULED,
            Recording.channel_id == own_id,
            Recording.group_id.is_(None),
        ).update({Recording.channel_id: ch.id, Recording.url: new_url},
                 synchronize_session='fetch')
        if not moved:
            db.session.rollback()
            return False
        add_recording_event(recording_id, RECORDING_MOVED_AFTER_CHECK, detail=detail,
                            extra={'from_channel_id': own_id, 'from_account_id': old.account_id,
                                   'to_channel_id': ch.id, 'to_account_id': ch.account_id,
                                   'test_id': target.test_id})
        db.session.commit()
        return True

    return _move_and_commit()


def move_target(p: Pass, own_id: int) -> Optional[Turn]:
    """The channel a single-channel recording moves to before it starts: the first that worked,
    when its own channel failed its check in this pass. None otherwise - a channel that was only
    busy or cut off has said nothing about itself."""
    if p.outcome_of(own_id) != OUTCOME_FAILED:
        return None
    for t in p.working():
        if t.candidate.channel_id != own_id:
            return t
    return None
