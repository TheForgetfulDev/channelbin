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
from .sports_times import QUALITY_FORMAT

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
    """One pass over a recording's game channels. `quality` is the league's recording quality as
    it stood after the last turn (game_quality.Verdict), None under no format preference: a channel
    it passes over worked, but is not one the pass looks for (dev/changelog/1807)."""
    turns: List[Turn] = field(default_factory=list)
    stop: str = STOP_END
    quality: object = None

    def passed_over(self, t: Turn) -> bool:
        return self.quality is not None and self.quality.passes(t.candidate.channel_id)

    def working_any(self) -> List[Turn]:
        return [t for t in self.turns if t.outcome in (OUTCOME_PASSED, OUTCOME_RECENT)]

    def working(self) -> List[Turn]:
        """The turns that worked in a format the league's recording quality keeps."""
        return [t for t in self.working_any() if not self.passed_over(t)]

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
    from .recorder import game_failover_channels
    found = game_failover_channels(rec, now=now, cfg=cfg)
    out = CandidateList(r.candidate for r in _screen(_first(found.channels, first_id), rec.start_time, now)
                        if not r.out)
    out.judge = PassJudge.of(found, cfg)
    return out


def event_candidates(event, cfg: dict, now: datetime, exclude_ids=frozenset()) -> List[Candidate]:
    """The channels to check for a game nobody's recording is being checked for: the game's
    channels in the order a recording of it would start on them and move along them
    (recorder.event_failover_channels()), left out as candidates() leaves them out, blocks read
    as of now. `exclude_ids` are left out too (the channel a running recording holds)."""
    from .recorder import event_failover_channels
    found = event_failover_channels(event, exclude_ids=exclude_ids, now=now, cfg=cfg)
    # No recording, so no recording quality: the check of a game nobody records stops as it always
    # has (dev/changelog/1807).
    return CandidateList(r.candidate for r in _screen(found.channels, now, now) if not r.out)


class CandidateList(list):
    """candidates()' answer: the Candidates in order, and `judge`, the league's recording quality
    over the game's channels for the walk (PassJudge), None under no format preference and for a
    game no recording is being checked for."""
    judge = None


class _Id:
    """A channel as game_quality.judge() reads it: its id. The walk judges outside any query."""
    __slots__ = ('id',)

    def __init__(self, channel_id):
        self.id = channel_id


class PassJudge:
    """The league's recording quality during a pass (game_quality, dev/changelog/1807): the format
    it lands on over every channel carrying the game, worked out again after each check, since a
    check can measure a larger picture than any before it. `refresh()` reads the tests, so it runs
    in an app context."""

    def __init__(self, choice, channel_ids, group_passed, cfg):
        self.choice, self.ids, self.group_passed, self.cfg = choice, list(channel_ids), frozenset(group_passed), cfg
        self.verdict = None

    @classmethod
    def of(cls, found, cfg):
        """A judge for `found` (recorder.GameChannels), or None when there is no game or the league
        has no format preference for recording."""
        from .game_quality import SIDE_RECORD, choice_for
        if found.event is None:
            return None
        choice = choice_for(found.event, SIDE_RECORD, cfg)
        return cls(choice, [c.id for c in found.channels], found.group_passed, cfg) if choice.filters else None

    @property
    def compares(self) -> bool:
        """True for a choice that ranks formats against each other (Highest resolution, Highest
        bitrate, Most channels, Balanced): it can only rank what has been measured, so a pass under
        it spends its whole max_checks rather than stopping at the first channels that work, which
        would settle on whatever they happened to measure. A chosen format stops as soon as enough
        work in it."""
        from .sports_times import QUALITY_FORMAT
        return self.choice.quality != QUALITY_FORMAT

    def refresh(self):
        from .game_quality import judge, load_tests
        latest, window = load_tests(self.ids, self.choice, self.cfg)
        # Every channel the walk takes is judged, a group's too: no group is choosing here.
        self.verdict = judge(self.choice, [_Id(i) for i in self.ids], latest, frozenset(), window,
                             also_passed=self.group_passed)
        return self.verdict


def _first(channels, first_id):
    """`channels` with `first_id`'s channel moved, or added, to the front."""
    from . import db
    from .database import Channel
    if first_id is None:
        return list(channels)
    rest = [c for c in channels if c.id != first_id]
    first = db.session.get(Channel, first_id)
    return ([first] if first is not None else []) + rest


@dataclass
class Row:
    """One channel of a game's list: the Candidate a check would try, and why it is left out
    when it is ('' when it is not)."""
    channel: object
    candidate: Candidate
    out: str = ''


def _screen(channels, at: datetime, now: datetime) -> List[Row]:
    """`channels` as Rows, in order, each with why a check leaves it out: its own test switch off,
    its account blocked at `at`, or its account's hosts or logins all switched off. A fixed handful
    of queries."""
    from . import db
    from .account_blocks import blocked_account_ids, blocked_reason
    from .account_links import unusable_reason, unusable_reasons
    from .database import Account, TEST_STATUS_COMPLETED
    from .routes.channel_tests import _latest_tests_by_channel
    channels = [c for c in channels if c is not None]
    if not channels:
        return []
    accounts = {c.account_id for c in channels}
    names = dict(db.session.query(Account.id, Account.name).filter(
        Account.id.in_({a for a in accounts if a is not None})))
    blocked = blocked_account_ids(accounts, at=at)
    unusable = set(unusable_reasons(accounts))
    why_account = {}
    for a in blocked | unusable:
        name = names.get(a) or f'account {a}'
        why_account[a] = (unusable_reason(a, name) if a in unusable else blocked_reason(a, name, at=at)) or \
            f'{name} cannot be used right now'
    latest = _latest_tests_by_channel([c.id for c in channels])
    out = []
    for c in channels:
        t = latest.get(c.id)
        recent = (t is not None and t.status == TEST_STATUS_COMPLETED
                  and (t.test_ended_at or t.test_started_at) >= now - RECENT_PASS)
        cand = Candidate(c.id, c.name, c.account_id, names.get(c.account_id) or f'account {c.account_id}', recent)
        if not c.test_enabled:
            why = 'Health checks are off for this channel.'
        elif c.account_id in why_account:
            why = f'Not checked: {why_account[c.account_id]}.'
        else:
            why = ''
        out.append(Row(c, cand, why))
    return out


def selects(rule: str, recorded: bool, on_output: bool) -> bool:
    """Whether a league answering `rule` (sports_times.CHECK_*) has a game's channels checked
    before it starts, for a game that is `recorded` and/or played by a sports channel on the IPTV
    output (`on_output`). Every answer is named."""
    from .sports_times import CHECK_ALL, CHECK_OFF, CHECK_OUTPUT, CHECK_RECORDED, CHECK_RECORDED_OUTPUT
    if rule == CHECK_ALL:
        return True
    if rule == CHECK_RECORDED:
        return recorded
    if rule == CHECK_RECORDED_OUTPUT:
        return recorded or on_output
    if rule == CHECK_OUTPUT:
        return on_output
    if rule == CHECK_OFF:
        return False
    raise ValueError(f'a check_games answer selects() does not name: {rule!r}')


def on_output_ids(events, cfg: dict) -> set:
    """The ids of `events` a sports channel on the IPTV output plays: the output is on and a
    served league or team channel carries the game (sports_feed.carriers(), the reading Channel
    it would use gives the play side). Three queries at most."""
    from . import output_feed, sports_feed
    events = list(events)
    if not events or not output_feed.is_enabled(output_feed.feed_config(cfg)):
        return set()
    return set(sports_feed.carriers(sports_feed.served_channels(), events))


def rule_for(event, cfg: dict) -> str:
    """The check_games answer of `event`'s league."""
    from . import db
    from .database import SportsLeague
    from .sports_times import Rules
    league = db.session.get(SportsLeague, event.league_id)
    return Rules(cfg).of(league.tsdb_id if league is not None else None).check_games


def _label(c: Candidate) -> str:
    return f'"{c.name}" ({c.account_name})'


def _turn_words(t: Turn, p: Pass = None) -> str:
    """One turn in words. Every outcome is named. A turn that worked in a format the league's
    recording quality passes over says so."""
    c = t.candidate
    off = ''
    if p is not None and p.passed_over(t):
        off = f", at {_fmt(p.quality.measured_of.get(c.channel_id))}, which the league's recording quality passes over"
    if t.outcome == OUTCOME_PASSED:
        return f'{_label(c)} worked{off}'
    if t.outcome == OUTCOME_RECENT:
        return f'{_label(c)} passed a check in the last {int(RECENT_PASS.total_seconds() // 3600)} hours{off}'
    if t.outcome == OUTCOME_FAILED:
        return f'{_label(c)} failed' + (f': {t.reason}' if t.reason else '')
    if t.outcome == OUTCOME_CANCELLED:
        return f'{_label(c)} was cut off before its check finished' + (f' ({t.reason})' if t.reason else '')
    if t.outcome == OUTCOME_REFUSED:
        return f'{_label(c)} was not checked: {t.reason or "no connection could be taken"}'
    return f'{_label(c)}: {t.outcome}'


def _fmt(key) -> str:
    from .channel_groups import format_label
    return format_label(key) if key else 'another format'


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
        inside = f' in {p.quality.format_words()}' if p.quality is not None and p.quality.key else ''
        return (f'No other channel carrying the game was left to check, short of the '
                f'{wanted}{inside} on different accounts it looks for.')
    return f'It stopped ({p.stop}).'


def summary(p: Pass, game: str, wanted: int, max_checks: int, next_pass_at: Optional[str],
            tail: str = '', when: str = 'before the recording') -> str:
    """The event detail for a pass: each channel's turn, what it means for the recording, why it
    ended, and when it checks again. `when` says which check it was ("before the recording",
    "when asked", "before it starts")."""
    if p.turns:
        parts = [f'Checked the channels carrying {game} {when}: '
                 + '; '.join(_turn_words(t, p) for t in p.turns) + '.']
        if p.quality is not None:
            parts.append(f'Recording quality - {p.quality.words()}')
            if p.quality.choice.quality != QUALITY_FORMAT:
                parts.append(f'{p.quality.choice.label} compares the formats of up to '
                             f'{counted(max_checks, "channel")}, so the check does not stop at the first that work.')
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
               start_id: Optional[int], moves: bool, when: str = 'before the recording') -> tuple:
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
    start_off = (moves and start_id is not None and start_outcome in (OUTCOME_PASSED, OUTCOME_RECENT)
                 and p.quality is not None and p.quality.passes(start_id))
    if start_outcome == OUTCOME_FAILED and not remedied:
        event_type = PRE_CHECK_FAILED
        tail = ('The recording is in a channel group, which picks the channel it starts on by '
                'health score when it starts.' if not moves else
                'No other channel carrying the game worked, so the recording stays on it.')
    elif start_off and not remedied:
        event_type = PRE_CHECK_PASSED
        tail = (f'No channel in {p.quality.format_words()} worked, so the recording stays on its own '
                f'channel in another format.')
    elif p.working_any():
        event_type = PRE_CHECK_PASSED
    elif failed_any:
        event_type = PRE_CHECK_FAILED
    else:
        event_type = PRE_CHECK_SKIPPED
    return event_type, summary(p, game, wanted, max_checks, next_pass_at, tail, when)


def move_recording(recording_id: int, own_id: int, target: Turn, cfg: dict, p: Pass = None) -> bool:
    """Point a SCHEDULED single-channel recording at `target`'s channel, the first that worked,
    because its own channel `own_id` failed its check - or, with `p` saying so, worked in a format
    the league's recording quality passes over (dev/changelog/1807) - and say so on the recording. True when it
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
    off = p is not None and p.outcome_of(own_id) != OUTCOME_FAILED and p.quality is not None
    if off:
        got = p.quality.measured_of.get(target.candidate.channel_id)
        where = (f'worked in {p.quality.format_words()}' if got == p.quality.key
                 else 'worked, in a format its check did not measure')
        detail = (f'Moved from {old_label} to {_label(target.candidate)} before the recording started: '
                  f"{old_label} measured {_fmt(p.quality.measured_of.get(own_id))}, which the league's "
                  f'recording quality ({p.quality.choice.label}) passes over, and {_label(target.candidate)}, '
                  f'which carries the same game, {where}.')
    else:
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
                                   'test_id': target.test_id,
                                   'reason': 'quality' if off else 'failed',
                                   'quality': p.quality.extra() if off else None})
        db.session.commit()
        return True

    return _move_and_commit()


def move_target(p: Pass, own_id: int) -> Optional[Turn]:
    """The channel a single-channel recording moves to before it starts: the first that worked in
    a format the league's recording quality keeps, when its own channel failed its check in this
    pass or worked in a format that quality passes over (dev/changelog/1807). None otherwise - a
    channel that was only busy or cut off has said nothing about itself.

    For a failed own channel, zero survivors is judged over the channels that worked: when none of
    them is in the format, the first that worked is taken anyway, as a failover's override is. A
    failed channel measures no format, so it would otherwise count as the one survivor and keep the
    recording on a channel that does not work."""
    outcome = p.outcome_of(own_id)
    off = outcome in (OUTCOME_PASSED, OUTCOME_RECENT) and p.quality is not None and p.quality.passes(own_id)
    if outcome != OUTCOME_FAILED and not off:
        return None
    others = [t for t in p.working() if t.candidate.channel_id != own_id]
    if not others and outcome == OUTCOME_FAILED:
        others = [t for t in p.working_any() if t.candidate.channel_id != own_id]
    return others[0] if others else None


# ---------------------------------------------------------------------------
# A game's last check, and its channel list (dev/changelog/1806, mockup 68)
# ---------------------------------------------------------------------------

def note_event_pass(event_id: int, words: str, recording_id: Optional[int], manual: bool):
    """Keep the last check of a game's channels on its SportsEvent: when it ended and what it
    found, for the game's channel list and for the automatic check, which checks a game once.
    The only writer of SportsEvent.channel_check_at / channel_check."""
    import json
    from . import db
    from .database import SportsEvent
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _note():
        event = db.session.get(SportsEvent, event_id)
        if event is None:
            return
        event.channel_check_at = datetime.utcnow()
        event.channel_check = json.dumps({'summary': words, 'recording_id': recording_id,
                                          'manual': bool(manual)})
        db.session.commit()
    _note()


def last_pass(event) -> Optional[dict]:
    """{'at', 'summary', 'recording_id', 'manual'} for the game's last check, or None."""
    import json
    if event is None or event.channel_check_at is None:
        return None
    try:
        found = json.loads(event.channel_check or '{}')
    except ValueError:
        found = {}
    return {'at': event.channel_check_at, 'summary': found.get('summary') or '',
            'recording_id': found.get('recording_id'), 'manual': bool(found.get('manual'))}


def _short_error(text: str) -> str:
    """A tester error's first clause, as a list row has room for."""
    head = (text or '').split(': Connection failed')[0].split('. ')[0].strip()
    return head if len(head) <= 110 else head[:107].rstrip() + '...'


def _test_json(t) -> Optional[dict]:
    """A channel's latest health check as the list draws it. `at` is UTC with a Z."""
    if t is None:
        return None
    at = t.test_ended_at or t.test_started_at
    return {'status': t.status, 'at': f'{at.isoformat()}Z' if at else None,
            'resolution': t.resolution, 'fps': t.fps, 'error': _short_error(t.error_detail)}


def channel_list(event, cfg: dict, now: datetime, rec=None) -> dict:
    """What a game's channel list shows (the dialog behind Channel it would use, and the
    recording page's card): the game's channels in the order a recording starts on them and moves
    along them - for `rec`, its own order (game_failover_channels(), its channel first), else the
    game's (event_failover_channels()) - each with its account, its group, its health score, its
    latest health check and why a check would leave it out. One search and a fixed handful of
    queries, whatever the count.

    Each channel carries `passed`, {side: why} for a side that passes it over: the league's
    recording or IPTV output quality, or its channel group's own format setting
    (game_quality, dev/changelog/1807); `quality` is each side's choice in a sentence."""
    from . import db
    from .channel_groups import effective_score
    from .database import Account, ChannelGroup, ChannelGroupMember
    from .recorder import event_failover_channels, game_failover_channels
    from .routes.channel_tests import _latest_tests_by_channel
    if rec is not None:
        found = game_failover_channels(rec, now=now, cfg=cfg)
        channels = _first(found.channels, rec.channel_id if rec.group_id is None else None)
        rows = _screen(channels, rec.start_time, now)
    else:
        found = event_failover_channels(event, now=now, cfg=cfg)
        rows = _screen(found.channels, now, now)
    ids = [r.channel.id for r in rows]
    accounts = {a.id: a for a in Account.query.filter(
        Account.id.in_({r.channel.account_id for r in rows if r.channel.account_id is not None}))} if rows else {}
    groups = {}
    if ids:
        for gid, cid, name in (db.session.query(ChannelGroupMember.group_id, ChannelGroupMember.channel_id,
                                                ChannelGroup.name)
                               .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
                               .filter(ChannelGroupMember.channel_id.in_(ids))
                               .order_by(ChannelGroupMember.group_id)):
            groups.setdefault(cid, (gid, name))
    latest = _latest_tests_by_channel(ids)
    verdicts = _list_verdicts(event if rec is None else found.event, [r.channel for r in rows], latest,
                              {'record': frozenset(), 'output': found.group_ids}, cfg)
    out = []
    for r in rows:
        c = r.channel
        a = accounts.get(c.account_id)
        g = groups.get(c.id)
        out.append({
            'id': c.id, 'name': c.name, 'category': c.category_name or '',
            'url': f'/channels/{c.id}',
            'account': ({'id': a.id, 'name': a.name, 'color': a.color, 'url': f'/accounts/{a.id}'}
                        if a is not None else None),
            'group': {'id': g[0], 'name': g[1], 'url': f'/channel-groups/{g[0]}'} if g else None,
            'health': None if c.health_score is None else round(effective_score(c)),
            'latest': _test_json(latest.get(c.id)), 'out': r.out,
            'own': rec is not None and c.id == rec.channel_id,
            'passed': _passed_words(c.id, verdicts, found.group_passed),
        })
    return {'game': found.game, 'channels': out,
            'quality': {side: {'choice': v.choice.quality, 'label': v.choice.label, 'words': v.words(),
                               'format': v.format_words()}
                        for side, v in verdicts.items()}}


def _list_verdicts(event, channels, latest, group_ids, cfg) -> dict:
    """{side: game_quality.Verdict} for a game's list, on the tests already loaded, `group_ids`
    per side the channels a group chooses among itself. Empty without a game."""
    from .game_quality import choice_for, judge, load_window
    from .sports_times import SIDES
    if event is None:
        return {}
    out = {}
    for side in SIDES:
        choice = choice_for(event, side, cfg)
        out[side] = judge(choice, channels, latest, group_ids[side],
                          load_window([c.id for c in channels], choice, cfg))
    return out


def _passed_words(channel_id, verdicts, group_passed) -> dict:
    """{side: why} for a channel a side passes over: its group's own format setting (both sides,
    since the group chooses its channel for a recording and a play alike), else the league's
    quality for that side."""
    from .channel_groups import format_label
    if channel_id in group_passed:
        name, key = group_passed[channel_id]
        v = next(iter(verdicts.values()), None)
        measured = v.measured_of.get(channel_id) if v is not None else None
        why = (f'The group "{name}" records and plays at {format_label(key)} (its own format setting)'
               + (f', and this channel measured {format_label(measured)}.' if measured else '.'))
        return {side: why for side in ('record', 'output')}
    return {side: v.channel_words(channel_id) for side, v in verdicts.items() if v.passes(channel_id)}


# ---------------------------------------------------------------------------
# The automatic check of games nobody records (dev/changelog/1806)
# ---------------------------------------------------------------------------

#: How often the scheduler looks for games nobody records that their league checks.
SWEEP_EVERY = timedelta(minutes=10)
#: A game starting sooner than this is not started on: a pass could not finish before it.
SWEEP_TOO_LATE = timedelta(minutes=5)


def game_start(event) -> Optional[datetime]:
    """When a game starts for the check: its guide start when the guide lists it, else
    TheSportsDB's."""
    return event.guide_start or event.start_at


def due_events(cfg: dict, now: datetime) -> list:
    """The games whose channels the automatic check should look at now, soonest first: followed
    (a person's or a rule's follow, a team follow narrowing it), starting within
    channel_testing.game_check.lead_minutes and more than SWEEP_TOO_LATE away, not postponed, not
    checked since its lead began, with no scheduled or running recording (a recorded game is its
    recording's own check, run_game_check), and selected by its league's check_games answer as a
    game nobody records. Empty when checks before a game are off. A fixed handful of queries."""
    from sqlalchemy import or_
    from . import db
    from .database import (REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED, Recording,
                           RecordingSports, SportsEvent, SportsLeague)
    from .sports_feed import follow_scope
    from .sports_times import Rules
    opts = settings(cfg)
    if not opts['enabled']:
        return []
    lead = timedelta(minutes=int(opts['lead_minutes']))
    lo, hi = now + SWEEP_TOO_LATE, now + lead
    events = SportsEvent.query.filter(
        or_(SportsEvent.guide_start.between(lo, hi),
            SportsEvent.guide_start.is_(None) & SportsEvent.start_at.between(lo, hi))).all()
    events = [e for e in events if not e.postponed and (s := game_start(e)) is not None and lo <= s <= hi
              and (e.channel_check_at is None or e.channel_check_at < s - lead)]
    if not events:
        return []
    scope = follow_scope()
    events = [e for e in events if e.league_id in scope and (
        scope[e.league_id][0] or e.home_team_id in scope[e.league_id][1]
        or e.away_team_id in scope[e.league_id][1])]
    recorded = {tsdb for (tsdb,) in db.session.query(RecordingSports.tsdb_event_id)
                .join(Recording, Recording.id == RecordingSports.recording_id)
                .filter(RecordingSports.removed_at.is_(None),
                        Recording.status.in_((REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS)),
                        RecordingSports.tsdb_event_id.in_({e.tsdb_id for e in events}))} if events else set()
    events = [e for e in events if e.tsdb_id not in recorded]
    if not events:
        return []
    rules = Rules(cfg)
    leagues = {lg.id: lg.tsdb_id for lg in SportsLeague.query.filter(
        SportsLeague.id.in_({e.league_id for e in events}))}
    shown = on_output_ids(events, cfg)
    out = [e for e in events if selects(rules.of(leagues.get(e.league_id)).check_games,
                                        recorded=False, on_output=e.id in shown)]
    return sorted(out, key=game_start)


# ---------------------------------------------------------------------------
# What the channel list says above the rows (dev/changelog/1806)
# ---------------------------------------------------------------------------

def held_recording_ids(event) -> list:
    """Ids of the scheduled or running recordings of `event` (its RecordingSports link)."""
    from . import db
    from .database import REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED, Recording, RecordingSports
    return [rid for (rid,) in db.session.query(Recording.id)
            .join(RecordingSports, RecordingSports.recording_id == Recording.id)
            .filter(RecordingSports.tsdb_event_id == event.tsdb_id, RecordingSports.removed_at.is_(None),
                    Recording.status.in_((REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS)))]


def plan_words(event, one: str, cfg: dict, tz=None, many: str = None) -> str:
    """Whether ChannelBin checks this game's channels on its own before it starts, and why or why
    not: the switch in Settings, its league's check_games answer, and whether it is recorded or on
    the IPTV output. Every answer named."""
    from .fmt_utils import length_words
    from .sports_times import (CHECK_ALL, CHECK_OFF, CHECK_OUTPUT, CHECK_RECORDED, CHECK_RECORDED_OUTPUT,
                               check_phrase)
    from .tz_utils import format_local
    many = many or f'{one}s'
    opts = settings(cfg)
    if not opts['enabled']:
        return (f'Checks before a {one} are off in Settings, under Health Checks, so nothing checks '
                f'these channels on its own. Check channels checks them now.')
    rule = rule_for(event, cfg)
    if rule == CHECK_OFF:
        return f'Its league {check_phrase(rule, one, many)} before they start. Check channels checks them now.'
    recorded = bool(held_recording_ids(event))
    on_output = event.id in on_output_ids([event], cfg)
    if not selects(rule, recorded, on_output):
        return (f'Nothing checks these channels on its own: its league {check_phrase(rule, one, many)}, and '
                f'this {one} is not one of them. Check channels checks them now.')
    recorded_why = f', and you record this {one}'
    output_why = ', and a sports channel on your IPTV output will play it'
    if rule == CHECK_ALL:
        why = ''
    elif rule == CHECK_RECORDED:
        why = recorded_why
    elif rule == CHECK_OUTPUT:
        why = output_why
    elif rule == CHECK_RECORDED_OUTPUT:
        why = recorded_why if recorded else output_why
    else:
        raise ValueError(f'a check_games answer plan_words() does not name: {rule!r}')
    lead = timedelta(minutes=int(opts['lead_minutes']))
    start = game_start(event)
    at = f', at {format_local(start - lead, "weekday_time", tz=tz)}' if start is not None else ''
    return (f'ChannelBin checks these channels on its own {length_words(lead)} before the {one} '
            f'starts{at}: its league {check_phrase(rule, one, many)}{why}.')


def running_pass(event_id: int, recording_ids) -> Optional[dict]:
    """{'channel_id', 'done', 'total'} while a check of this game's channels holds the tester -
    a game check of it, or a recording's own check of one of `recording_ids` - else None."""
    from .channel_tester import get_status
    s = get_status()
    if not s['is_running']:
        return None
    if s['run_kind'] == 'game_check':
        mine = s.get('game_check_event_id') == event_id
    elif s['run_kind'] == 'pre_check':
        mine = s.get('pre_check_recording_id') in set(recording_ids)
    elif s['run_kind'] in ('job', 'one_off', 'stream_check'):
        mine = False
    else:
        raise ValueError(f'a tester run kind running_pass() does not name: {s["run_kind"]!r}')
    if not mine:
        return None
    return {'channel_id': s.get('current_channel_id'), 'done': s.get('completed_channels') or 0,
            'total': s.get('total_channels') or 0}
