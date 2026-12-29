"""A game's automatic health check, set per league and per followed team (mockup 80).

The check before a game (app/game_check.py, "Check channels before") runs once, a while before
the start, and runs out of time on a game carried by dozens of channels, so most of a game's
channels are ranked on nothing until then. A league, or a team in it, can therefore have each
followed game's channels checked as soon as the guide lists them, and each channel that starts
carrying it later, until the game has what it is set to: a number of channels checked, every
channel, or enough of them working (on enough accounts). Every check is a normal ChannelTest
stamped with the game (ChannelTest.game_check_event_id), so it feeds the health score every later
choice reads, and the checks a person or the check before the game made count toward it.

An answer is a dict: `rule` (RULES), `count`, `accounts` (RULE_ACCOUNTS), `max_checks` (the
working rules: a ceiling over the game's whole life), `skip` (hours: leave out a channel whose
latest check ended that recently, until it is that old; only with RULE_ALL and RULE_CHECKS) and
`profile` (a health check profile's id, absent for what a check with no profile runs on). A league's is absent when
it is off; a team's is an answer, OFF (off for its games whatever the league says) or absent (its
games go by the league's). A game between two teams with their own answer goes by the home
team's. Stored by app/sports_times.py, the one writer of a league's game settings.

The passes are the game check sweep's (scheduler._game_check_sweep_work()), after the checks before
a game, on the tester's lowest priority: it yields between checks to a recording's check, a health
check due soon, a check waiting in line and a check before a game that is due. Each pass is kept on
the game like any check of it, but never moves SportsEvent.channel_check_at, which says the check
before the game has run (game_check.note_auto_pass()).
"""
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Optional

from . import check_skip, game_check as gc
from .fmt_utils import counted
from .json_numbers import is_whole

OFF = 'off'
RULE_ALL = 'all'
#: What an answer looks for. Every rule is named wherever one is read.
RULES = (RULE_ALL, gc.RULE_CHECKS, gc.RULE_WORKING, gc.RULE_ACCOUNTS)
#: How long a game that has enough working channels waits before it is looked at again, in case
#: one of them failed a later check (it then resumes).
RECHECK_WORKING = timedelta(hours=1)
#: How long a pass a person stopped leaves the game alone.
AFTER_STOP = timedelta(hours=1)
#: How soon a game short of its answer is looked at again when its last look had nothing it could
#: check: a channel on a full, blocked or switched-off account, or one switched off for health
#: checks, can become checkable without the guide listing anything new. Also the wait after a
#: pass that raised.
RELOOK = timedelta(hours=1)


def _working_rule(rule: str) -> bool:
    """Whether `rule` looks for working channels (and so has a ceiling of checks). Every rule named."""
    if rule in (gc.RULE_WORKING, gc.RULE_ACCOUNTS):
        return True
    if rule in (RULE_ALL, gc.RULE_CHECKS):
        return False
    raise ValueError(f'a rule _working_rule() does not name: {rule!r}')


def clean_answer(raw) -> tuple:
    """(the answer as stored, '') for a person's choices, or (None, why) when they cannot be saved.
    Pure: config.yaml's stored answer is read through it too, so a hand edit that breaks one turns
    it off rather than every sports surface."""
    if not isinstance(raw, dict) or raw.get('rule') not in RULES:
        return None, 'Choose how far the check goes.'
    rule = raw['rule']
    out = {'rule': rule}
    if rule != RULE_ALL:
        numbers, why = gc.plan_numbers(raw)
        if numbers is None:
            return None, why
        out['count'] = numbers['count']
        if rule == gc.RULE_ACCOUNTS:
            out['accounts'] = numbers['accounts']
        if _working_rule(rule):
            out['max_checks'] = numbers['max_checks']
    skip, why = check_skip.parse(raw.get('skip'))
    if why:
        return None, why
    if skip is not None:
        if _working_rule(rule):
            return None, ('Skipping channels already checked goes only with checking a number of channels or '
                          'every channel.')
        out['skip'] = skip
    profile = raw.get('profile')
    if profile is not None:
        if not is_whole(profile) or profile < 1:
            return None, 'Choose a health check profile from the list.'
        out['profile'] = profile
    return out, ''


def is_on(answer) -> bool:
    return isinstance(answer, dict)


def payload(answer):
    """An answer as the dialog reads it: every key present, None where it has none."""
    if not is_on(answer):
        return answer
    return {'rule': answer['rule'], 'count': answer.get('count'), 'accounts': answer.get('accounts', 1),
            'max_checks': answer.get('max_checks'), 'skip': answer.get('skip'),
            'profile': answer.get('profile')}


def resolve(event, rule) -> tuple:
    """(the answer `event` goes by, the TheSportsDB id of the team whose it is or None for the
    league's), `rule` its league's sports_times.Rule: its home team's own, else its away team's,
    else the league's. The answer may be None or OFF, both off."""
    teams = rule.team_checks or {}
    for team in (event.home_team_id, event.away_team_id):
        if team and team in teams:
            return teams[team], team
    return rule.auto_check, None


def in_scope(event, scope: dict) -> bool:
    """Whether `event` is a followed game: its league followed whole, or one of its teams
    (sports_feed.follow_scope()'s answer)."""
    if event.league_id not in scope:
        return False
    whole, teams = scope[event.league_id]
    return whole or event.home_team_id in teams or event.away_team_id in teams


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

def profile_words(pid, names: dict) -> str:
    """The profile an answer runs on, as the object of "on". `names` is profile_names()."""
    name = names.get(pid) or names.get(None)
    on = f'the health check profile "{name}"' if name else 'the global health check settings'
    return f'{on}, since the profile chosen for it was deleted' if pid is not None and pid not in names else on


def profile_names(cfg: dict) -> dict:
    """{profile id: name} for profile_words(), with the default profile's under None when there is
    one. Two queries at most."""
    from .channel_tester import default_health_check_profile
    from .database import HealthCheckProfile
    names = {p.id: p.name for p in HealthCheckProfile.query.all()}
    default = default_health_check_profile(cfg.get('channel_testing', {}))
    return names if default is None else {**names, None: default.name}


def _own(word: str) -> str:
    return f"{word}'" if word.endswith('s') else f"{word}'s"


def per_game_words(answer: dict, one: str) -> str:
    """How far an answer goes for each game, as the object of "Checks"."""
    rule = answer['rule']
    if rule == RULE_ALL:
        return f'every channel carrying each {one}'
    if rule == gc.RULE_CHECKS:
        return f"{counted(answer['count'], 'channel')} of each {one}"
    if rule == gc.RULE_WORKING:
        return (f"each {_own(one)} channels until {answer['count']} work, at most "
                f"{counted(answer['max_checks'], 'check')}")
    if rule == gc.RULE_ACCOUNTS:
        n, a = answer['count'], answer['accounts']
        spread = 'on different accounts' if a >= n else f'on at least {counted(a, "account")}'
        return f"each {_own(one)} channels until {n} work {spread}, at most {counted(answer['max_checks'], 'check')}"
    raise ValueError(f'a rule per_game_words() does not name: {rule!r}')


def answer_words(answer, one: str, names: dict) -> str:
    """An answer in a sentence, for a row of the league page's card and the dialog."""
    if not is_on(answer):
        return 'Off.'
    skip = f", skipping channels {check_skip.which(answer['skip'])}" if answer.get('skip') else ''
    return (f'Checks {per_game_words(answer, one)} as your guide lists them{skip}, on '
            f"{profile_words(answer.get('profile'), names)}.")


def off_words(one: str) -> str:
    return f"Off. Nothing checks a {one}'s channels until the check before a {one}."


# ---------------------------------------------------------------------------
# Where a game stands
# ---------------------------------------------------------------------------

@dataclass
class Progress:
    """What a game has toward its answer: `checked`, the streams a finished check stamped with the
    game looked at (a person's, the check before it, this one's); `streams`, the streams carrying
    it now; `working`, those with a working copy at the league's recording quality, whichever
    check found it, and `accounts` the accounts of those copies (game_check.Summary)."""
    checked: frozenset = frozenset()
    streams: frozenset = frozenset()
    working: frozenset = frozenset()
    accounts: frozenset = frozenset()

    def left(self, answer: dict) -> frozenset:
        """The streams carrying it that are still to be checked for `answer`."""
        out = self.streams - self.checked
        return out - self.working if _working_rule(answer['rule']) else out

    def reached(self, answer: dict) -> bool:
        """Whether the game has what `answer` asks for, as far as the streams carrying it now say.
        The pass itself walks the channels a recording would, which a channel group can add to."""
        rule = answer['rule']
        if rule == RULE_ALL:
            return not self.left(answer)
        if rule == gc.RULE_CHECKS:
            return len(self.checked) >= answer['count'] or not self.left(answer)
        if len(self.checked) >= answer['max_checks'] or not self.left(answer):
            return True
        if rule == gc.RULE_WORKING:
            return len(self.working) >= answer['count']
        if rule == gc.RULE_ACCOUNTS:
            return len(self.working) >= answer['count'] and len(self.accounts) >= answer['accounts']
        raise ValueError(f'a rule Progress.reached() does not name: {rule!r}')

    def target(self, answer: dict) -> int:
        """The most checks the game takes, over the streams carrying it."""
        rule = answer['rule']
        avail = len(self.streams | self.checked)
        if rule == RULE_ALL:
            return avail
        if rule == gc.RULE_CHECKS:
            return min(answer['count'], avail)
        if _working_rule(rule):
            return min(answer['max_checks'], avail)
        raise ValueError(f'a rule Progress.target() does not name: {rule!r}')


def progress(events, cfg: dict, now: datetime, sums: dict = None) -> dict:
    """{event id: Progress} for `events`, read for all of them together: the streams checked for
    each (one query), and what carries each and works (game_check.summaries(), a fixed handful).
    `sums` is game_check.summaries() for these games or more, from a page that has already
    built it for its rows: building it is the dearest read on a Sports page, and a game's
    summary is the same whichever games are asked beside it."""
    from . import db
    from .database import TEST_STATUS_COMPLETED, TEST_STATUS_FAILED, ChannelTest
    from .duplicate_streams import own_key, stream_keys
    events = [e for e in events if e is not None]
    ids = [e.id for e in events]
    if not ids:
        return {}
    stamped = db.session.query(ChannelTest.game_check_event_id, ChannelTest.channel_id).filter(
        ChannelTest.game_check_event_id.in_(ids),
        ChannelTest.status.in_((TEST_STATUS_COMPLETED, TEST_STATUS_FAILED))).distinct().all()
    stream_of = stream_keys({cid for _e, cid in stamped})
    checked = {}
    for event_id, cid in stamped:
        checked.setdefault(event_id, set()).add(stream_of.get(cid, own_key(cid)))
    if sums is None:
        sums = gc.summaries(events, cfg, now)
    out = {}
    for e in events:
        s = sums.get(e.id)
        out[e.id] = Progress(checked=frozenset(checked.get(e.id, ())),
                             streams=s.streams if s else frozenset(),
                             working=s.working if s else frozenset(),
                             accounts=s.working_accounts if s else frozenset())
    return out


# ---------------------------------------------------------------------------
# The sweep's memory: which games need no new look yet
# ---------------------------------------------------------------------------

@dataclass
class Look:
    """The last look at a game: when its channels were read (`at`), the answer it was made under
    (`answer`: a look under another answer counts for nothing), when it is worth looking again with
    nothing new listed (`wake`, None for only once the guide lists a new channel for it), how many
    channels a skip held back then (`held`, and `skip` the choice), and `stalled`: the game is short of its
    answer and nothing it could check was left (RELOOK)."""
    at: datetime
    answer: object = None
    wake: Optional[datetime] = None
    held: int = 0
    skip: object = None
    stalled: bool = False


_looks_lock = threading.Lock()
_looks = {}   # event id -> Look


def look_of(event_id: int) -> Optional[Look]:
    with _looks_lock:
        return _looks.get(event_id)


def forget_looks() -> None:
    """Every game is looked at again by the next sweep: an answer changed."""
    with _looks_lock:
        _looks.clear()


def _note_look(event_id: int, look: Optional[Look]) -> None:
    with _looks_lock:
        if look is None:
            _looks.pop(event_id, None)
        else:
            _looks[event_id] = look


def _keep_looks(event_ids) -> None:
    """Drop the note of every game the sweep no longer passes over (started, unfollowed, off)."""
    keep = set(event_ids)
    with _looks_lock:
        for event_id in [k for k in _looks if k not in keep]:
            del _looks[event_id]


# ---------------------------------------------------------------------------
# A pass
# ---------------------------------------------------------------------------

@dataclass
class AutoGame:
    """One game the sweep passes over: its answer and whose it is, what it has, and what the pass
    came to. channel_tester.start_game_check(auto=...) reads `base_plan()`, `narrow()`, `when`,
    `setup_words()`, `out_of_time()` and `yield_to`, and sets `result`."""
    event_id: int
    answer: dict
    who: str                       # the league's or the team's name
    many: str
    progress: Progress
    looked_at: datetime
    start: Optional[datetime] = None
    #: When the pass must stop: SWEEP_TOO_LATE before the start, or the start of the check before
    #: the game for a recorded game, whose window the recording's own check owns.
    stop_at: Optional[datetime] = None
    yield_to: object = None
    result: object = None
    wake: Optional[datetime] = None
    held: int = 0
    spent: bool = False
    when: str = 'as your guide listed it'
    profile: tuple = field(default=(None, '', False))

    def base_plan(self) -> 'gc.Plan':
        """The plan before the channels are read: the profile its checks run on, and the answer's
        numbers with what the game already has."""
        pid, name, gone = self.profile
        a, p = self.answer, self.progress
        common = {'profile_id': pid, 'profile_name': name, 'profile_gone': gone, 'own': True,
                  'skip_checked_hours': a.get('skip'), 'prior_checked': len(p.checked)}
        rule = a['rule']
        if rule == RULE_ALL:
            return gc.Plan(gc.RULE_CHECKS, len(p.checked), every=True, **common)
        if rule == gc.RULE_CHECKS:
            return gc.Plan(gc.RULE_CHECKS, a['count'], **common)
        if rule == gc.RULE_WORKING:
            return gc.Plan(gc.RULE_WORKING, a['count'], max_checks=a['max_checks'],
                           prior_working=len(p.working), **common)
        if rule == gc.RULE_ACCOUNTS:
            return gc.Plan(gc.RULE_ACCOUNTS, a['count'], accounts=a['accounts'], max_checks=a['max_checks'],
                           prior_working=len(p.working), prior_accounts=p.accounts, **common)
        raise ValueError(f'a rule base_plan() does not name: {rule!r}')

    def narrow(self, cands, now: datetime) -> tuple:
        """(the candidates this pass tries, its plan) from the game's walk (`cands`,
        game_check.event_candidates()): each stream is checked once for the game, so a stream
        already checked for it is left out, and under the working rules a stream that already works
        too (it is counted); under a skip, a channel checked by anything within the hours waits, and
        the game is looked at again when the first of those is old enough (one skipped for ever having
        been checked is left out for good). Checked afresh under
        RULE_ALL and RULE_CHECKS: a pass within game_check.RECENT_PASS is not counted for them, since
        they count checks made for the game."""
        a, p = self.answer, self.progress
        plan = self.base_plan()
        working = _working_rule(a['rule'])
        kept = [c if working else replace(c, recent_pass=False) for c in cands
                if c.stream_key not in p.checked and not (working and c.stream_key in p.working)]
        out = gc.CandidateList(kept)
        out.judge = getattr(cands, 'judge', None)
        if a.get('skip'):
            ids = [c.channel_id for c in out]
            ended = check_skip.last_checked(ids)
            gone = check_skip.skipped_ids(ids, a['skip'], now, ended)
            out = gc.CandidateList(c for c in kept if c.channel_id not in gone)
            out.judge = getattr(cands, 'judge', None)
            plan = replace(plan, skipped=len(kept) - len(out))
            self.held = len(kept) - len(out)
            # A channel skipped for having been checked at all never comes back for this game.
            if gone and a['skip'] != check_skip.SKIP_EVER:
                self.wake = min(ended[i] for i in gone) + timedelta(hours=a['skip'])
        if working:
            again = self.looked_at + RECHECK_WORKING
            self.wake = again if self.wake is None else min(self.wake, again)
        if a['rule'] == RULE_ALL:
            plan = replace(plan, count=len(p.checked) + len(out))
        if plan.ceiling <= 0:
            self.spent = True
            out = gc.CandidateList()
        return out, plan

    def out_of_time(self) -> bool:
        """The game is about to start, or its recording's own check is about to: the pass stops."""
        return self.stop_at is not None and datetime.utcnow() >= self.stop_at

    def setup_words(self, plan) -> str:
        return f'This was the automatic health check of {self.who} {self.many}. {plan.setup_words()}'


def note_look(g: AutoGame, refusal=None, raised: bool = False) -> None:
    """Keep what the sweep learned from passing over `g`. A pass that gave the tester up, or one
    the tester was too busy to start, leaves no note, so the next sweep looks again. One a person
    stopped leaves the game alone for AFTER_STOP, and one that raised for RELOOK. A pass that got
    what it looks for, or spent its most checks, is noted until a new channel is listed or its wake
    comes; one that ended short with nothing left it could check is stalled and looked at again
    within RELOOK, since a full or blocked account or a channel's health check switch can change
    with nothing new listed."""
    now = datetime.utcnow()
    if refusal is not None and refusal.busy:
        _note_look(g.event_id, None)
        return
    r = g.result
    if r is not None and r.stop in (gc.STOP_YIELD, gc.STOP_TIME):
        _note_look(g.event_id, None)
        return
    wake, stalled = g.wake, False
    if raised:
        wake = now + RELOOK
    elif r is not None and r.stop == gc.STOP_STOPPED:
        wake = now + AFTER_STOP
    elif r is not None and r.stop in (gc.STOP_COUNT, gc.STOP_ENOUGH, gc.STOP_MAX_CHECKS):
        pass
    elif r is not None and r.stop == gc.STOP_END or (r is None and not g.spent):
        # Walked everything it could and is still short, or nothing was left it could check.
        stalled = not g.held
        wake = now + RELOOK if wake is None else min(wake, now + RELOOK)
    elif r is None:
        pass     # its most checks were spent before this pass: nothing more to do
    else:
        raise ValueError(f'a stop note_look() does not name: {r.stop!r}')
    _note_look(g.event_id, Look(g.looked_at, g.answer, wake, g.held, g.answer.get('skip'), stalled))


def answer_now(event_id: int, cfg: dict):
    """The answer `event_id` goes by now: read again before each pass, so an answer a person
    changed while the sweep was running is the one the pass runs on, and Off stops it."""
    from . import db
    from .database import SportsEvent, SportsLeague
    from .sports_times import Rules
    event = db.session.get(SportsEvent, event_id)
    league = db.session.get(SportsLeague, event.league_id) if event is not None else None
    if league is None:
        return None
    return resolve(event, Rules(cfg).of(league.tsdb_id))[0]


def newest_matches(event_ids) -> dict:
    """{event id: when its newest match was first seen}, over the matches a game's check could
    test, so one "Use PPV, event and team channels" leaves out starts no new check. A game is
    absent when it has none."""
    from sqlalchemy import func
    from . import db
    from .database import SPORTS_MATCH_KIND_TEAM_CHANNEL, SportsMatch
    from .sports_match import not_left_off
    return dict(db.session.query(SportsMatch.event_id, func.max(SportsMatch.first_seen)).filter(
        SportsMatch.event_id.in_(list(event_ids)), SportsMatch.gone_since.is_(None),
        SportsMatch.rejected_at.is_(None), SportsMatch.kind != SPORTS_MATCH_KIND_TEAM_CHANNEL,
        not_left_off()).group_by(SportsMatch.event_id).all())


def due(cfg: dict, now: datetime) -> list:
    """The games the sweep passes over now, soonest first: followed, in a league with an
    automatic health check on (the league's or a team's), not called off or dropped by its sources
    (sports_times.not_checked_why()), not started (with
    game_check.SWEEP_TOO_LATE to spare), listed in the guide, going by an answer that is on, not
    already at what it asks for, and not looked at since its last look unless the guide listed a
    new channel for it or its wake came. A fixed handful of queries, and no walk."""
    from sqlalchemy import or_
    from . import db
    from .database import SportsEvent, SportsLeague
    from .sports_feed import follow_scope
    from .sports_times import Rules
    rules = Rules(cfg)
    leagues = {lg.id: (lg, rules.of(lg.tsdb_id)) for lg in SportsLeague.query.all()}
    leagues = {i: (lg, r) for i, (lg, r) in leagues.items()
               if is_on(r.auto_check) or any(is_on(a) for a in (r.team_checks or {}).values())}
    if not leagues:
        return []
    scope = follow_scope()
    lo = now + gc.SWEEP_TOO_LATE
    events = SportsEvent.query.filter(
        SportsEvent.league_id.in_(list(leagues)), SportsEvent.postponed.is_(False),
        or_(SportsEvent.guide_start > lo,
            SportsEvent.guide_start.is_(None) & (SportsEvent.start_at > lo))).all()
    from .sports_times import not_checked_why
    picked = []
    for e in events:
        if not in_scope(e, scope) or not_checked_why(e) is not None:
            continue
        answer, team = resolve(e, leagues[e.league_id][1])
        if is_on(answer):
            picked.append((e, answer, team))
    _keep_looks(e.id for e, _a, _t in picked)
    if not picked:
        return []
    newest = newest_matches([e.id for e, _a, _t in picked])
    waiting = []
    for e, answer, team in picked:
        if e.id not in newest:
            continue
        look = look_of(e.id)
        if (look is not None and look.answer == answer and newest[e.id] <= look.at
                and (look.wake is None or look.wake > now)):
            continue
        waiting.append((e, answer, team))
    if not waiting:
        return []
    from .database import (REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED, Recording,
                           RecordingSports, SportsTeam)
    # A recorded game's check before it starts is the recording's own (channel_tester.run_game_check);
    # its window is left to it, so this one never writes over what that check kept on the game.
    recorded = {tsdb for (tsdb,) in db.session.query(RecordingSports.tsdb_event_id)
                .join(Recording, Recording.id == RecordingSports.recording_id)
                .filter(RecordingSports.removed_at.is_(None),
                        Recording.status.in_((REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS)),
                        RecordingSports.tsdb_event_id.in_({e.tsdb_id for e, _a, _t in waiting}))}
    lead = timedelta(minutes=int(gc.settings(cfg)['lead_minutes']))
    have = progress([e for e, _a, _t in waiting], cfg, now)
    team_ids = {t for _e, _a, t in waiting if t}
    names = dict(db.session.query(SportsTeam.tsdb_id, SportsTeam.full_name)
                 .filter(SportsTeam.tsdb_id.in_(team_ids)).all()) if team_ids else {}
    from .sports_view import event_many
    out, starts, profiles = [], {}, {}
    for e, answer, team in waiting:
        start = gc.game_start(e)
        stop_at = start - (lead if e.tsdb_id in recorded else gc.SWEEP_TOO_LATE)
        if now >= stop_at:
            continue
        p = have[e.id]
        if p.reached(answer):
            # The streams carrying it say it has what it asks for: no walk now, and a look again
            # when a new channel is listed (or, under the working rules, in case one failed since).
            _note_look(e.id, Look(now, answer, now + RECHECK_WORKING if _working_rule(answer['rule']) else None))
            continue
        league = leagues[e.league_id][0]
        pid = answer.get('profile')
        if pid not in profiles:
            profiles[pid] = gc.profile_of(pid, cfg)
        profile = profiles[pid]
        starts[e.id] = start
        out.append(AutoGame(e.id, answer, names.get(team) or (f'team {team}' if team else league.name),
                            event_many(league, e), p, now, start=start, stop_at=stop_at, profile=profile))
    out.sort(key=lambda g: starts[g.event_id])
    return out


# ---------------------------------------------------------------------------
# The league page (mockup 80)
# ---------------------------------------------------------------------------

def game_line(answer, team_name: str, prog: Progress, started: bool, look: Optional[Look], one: str,
              many: str, any_on: bool) -> str:
    """What one game's row says about its automatic check, '' when it has nothing to say (nothing
    is on, or the league's own answer is off)."""
    if not is_on(answer):
        return f'Automatic health check: off for {team_name} {many}.' if any_on and team_name else ''
    by = f', on the {team_name} setting' if team_name else ''
    if started:
        return f'Automatic health check: stopped when the {one} started{by}.'
    if not prog.streams:
        return f'Automatic health check: waits for your guide to list the {one}{by}.'
    checked, worked = len(prog.checked), len(prog.working)
    if prog.reached(answer):
        later = ' A channel listed for it later is checked too.' if answer['rule'] == RULE_ALL else ''
        return f'Automatic health check: done, {checked} checked and {worked} worked{by}.{later}'
    t = prog.target(answer)
    working = _working_rule(answer['rule'])
    held = ''
    if look is not None and look.held:
        n = counted(look.held, 'channel')
        held = (f" {n} checked before {'is' if look.held == 1 else 'are'} skipped." if look.skip == check_skip.SKIP_EVER else
                f" {n} {check_skip.which(look.skip)} {'waits' if look.held == 1 else 'wait'} until that check is {counted(look.skip, 'hour')} old.")
    stalled = ''
    if look is not None and look.stalled:
        stalled = (' The rest cannot be checked now: switched off for health checks, or on an account that '
                   'was busy, blocked or switched off. It looks again within the hour.')
    if not checked:
        if held or stalled:
            return f'Automatic health check: nothing checked yet{by}.{held}{stalled}'
        what = f'up to {counted(t, "check")}' if working else counted(t, 'channel')
        return f'Automatic health check: starts within 10 minutes, {what} to check{by}.'
    of = f'up to {t}' if working else str(t)
    rest = (held + stalled) or ' The rest as the tester is free.'
    return f'Automatic health check: {checked} of {of} checked so far, {worked} worked{by}.{rest}'


def _any_on(rule) -> bool:
    return is_on(rule.auto_check) or any(is_on(a) for a in (rule.team_checks or {}).values())


def _game_state(e, rule, team_names: dict, have: dict, now: datetime, one: str, many: str, any_on: bool):
    """(answer, team, progress, started, line) for one game: what its row says and what the
    league card counts, read the one way for a league's page and for every league's."""
    answer, team = resolve(e, rule)
    prog = have.get(e.id, Progress())
    start = gc.game_start(e)
    started = start is not None and start <= now
    line = game_line(answer, team_names.get(team) or (f'Team {team}' if team else ''), prog, started,
                     look_of(e.id), one, many, any_on)
    return answer, team, prog, started, line


def lines_for(groups, team_names: dict, cfg: dict, now: datetime, sums: dict = None) -> dict:
    """{event id: words} for the games of several leagues at once, as each league's card gives its
    `lines`: `groups` is [(rule, follows, events, one, many)], one per league. The progress of every
    league with a check on is read together, so the count of leagues adds no queries."""
    from .sports_data import is_followed
    tracked = []
    for rule, follows, events, one, many in groups:
        teams = {f.team_tsdb_id for f in follows}
        tracked.append((rule, [e for e in events if is_followed(e, teams)], one, many, _any_on(rule)))
    have = progress([e for _r, evs, _o, _m, on in tracked if on for e in evs], cfg, now, sums)
    lines = {}
    for rule, evs, one, many, on in tracked:
        for e in evs:
            line = _game_state(e, rule, team_names, have, now, one, many, on)[4]
            if line:
                lines[e.id] = line
    return lines


def card(league, rule, follows, team_names: dict, events, cfg: dict, now: datetime, one: str,
         many: str, sums: dict = None) -> dict:
    """What the league page's Automatic health checks card draws, and each game's line
    (`lines`, {event id: words}) for `events`, the games on the page. One config read is the
    caller's (`rule`); a fixed handful of queries whatever the count. `sums` as progress() takes it."""
    from .sports_data import is_followed
    names = profile_names(cfg)
    whole = any(f.team_tsdb_id == 0 for f in follows)
    followed_teams = {f.team_tsdb_id for f in follows if f.team_tsdb_id}
    if whole:
        scope = f'every {league.name} {one} you follow'
    elif followed_teams:
        scope = f"your teams' {many}"
    else:
        scope = f'the {league.name} {many} you follow, once you follow some'
    teams = []
    for team, answer in sorted((rule.team_checks or {}).items(),
                               key=lambda kv: (team_names.get(kv[0]) or str(kv[0])).lower()):
        name = team_names.get(team) or f'Team {team}'
        words = (f'Off for {name} {many}, whatever the {league.name} is set to.' if answer == OFF
                 else answer_words(answer, one, names))
        if not whole and team not in followed_teams:
            words += f' You do not follow {name} now, so this applies only if you follow them again.'
        teams.append({'id': team, 'name': name, 'words': words})
    any_on = _any_on(rule)
    tracked = [e for e in events if is_followed(e, {f.team_tsdb_id for f in follows})]
    have = progress(tracked, cfg, now, sums) if any_on else {}
    lines, on, off_by_team = {}, [], 0
    counts = {'done': 0, 'going': 0, 'waiting': 0, 'started': 0, 'checks': 0}
    for e in tracked:
        answer, team, prog, started, line = _game_state(e, rule, team_names, have, now, one, many, any_on)
        if line:
            lines[e.id] = line
        if not is_on(answer):
            if team:
                off_by_team += 1
            continue
        on.append(e)
        counts['checks'] += len(prog.checked)
        if started:
            counts['started'] += 1
        elif not prog.streams:
            counts['waiting'] += 1
        elif prog.reached(answer):
            counts['done'] += 1
        else:
            counts['going'] += 1
    standing = []
    if on:
        cover = f'{len(on)} of the {len(tracked)} upcoming {many} below'
        if off_by_team:
            cover += f"; {off_by_team} {'is' if off_by_team == 1 else 'are'} off by a team's setting"
        standing = [(f'{many.capitalize()} it covers', cover),
                    ('Done', f"{counts['done']}: each has what it is set to"),
                    ('Checking', f"{counts['going']}: more of their channels are checked as the tester is free"),
                    ('Not listed yet', f"{counts['waiting']}: checked once your guide lists them")]
        if counts['started']:
            standing.append(('Started', f"{counts['started']}: the check stops when a {one} starts"))
        standing.append(('Checks so far', f"{counts['checks']}, each one also counts toward the channel's "
                                          'health score'))
    return {'league_words': (f'{answer_words(rule.auto_check, one, names)} For {scope}.'
                             if is_on(rule.auto_check) else off_words(one)),
            'teams': teams, 'team_note': (
                f"A team's own setting, on or off, replaces the {league.name}'s for that team's {many}. "
                f"A {one} between two teams that both have one goes by the home team's." if teams else
                f"No team has one. A team's own setting, on or off, replaces the {league.name}'s for that "
                f"team's {many}."),
            'has_teams': bool(teams) or bool(followed_teams) or any(e.home_team_id for e in events),
            'standing': standing, 'lines': lines,
            'events': [e.id for e in events]}
