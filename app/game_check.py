"""Checking a recorded game's channels before it starts (dev/changelog/1805).

Most channels carrying a game have never been health-checked, so the order a recording of it
starts and fails over in (recorder.game_failover_channels()) ranks on nothing. Prod recording
88 started on a dead event channel with 95 others carrying the race. A scheduled recording of a
game therefore gets its channels checked a while before it starts: the recording's own channel
first, then the game's channels in the order the recording would move along them, until enough
have passed on different accounts or the checks run out. Each check is a normal ChannelTest, so
it feeds the health score every later choice reads, and a recording whose own channel failed
moves before it starts to the first that passed.

A PPV, event or team channel (app/event_channels.py) is checked while the game is on, the one time a
check of it counts (DESIGN-sports-data.md 20.3): on_events() names the games and on_candidates()
their channels, recorded or not. The check before a game leaves them out, except a recording's last
pass, which looks at them for that recording's own order.

This module decides what to check and words the outcome. The run itself, which holds the
tester and takes connections, is channel_tester.run_game_check(); its job is the scheduler's
gamecheck_<id>.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Optional

from . import check_skip, event_channels, sports_match
from .duplicate_streams import row_key
from .fmt_utils import counted, iso_or_none
from .sports_times import QUALITY_FORMAT
from .json_numbers import is_whole

#: A pass this recent says the same thing a new check would, so it is counted, not repeated.
RECENT_PASS = timedelta(hours=2)
#: When a first pass found too few working channels, how long before the start the check runs
#: once more. It runs for any recording whose game a PPV, event or team channel carries, since the
#: first pass leaves those out.
LAST_PASS_LEAD = timedelta(minutes=20)
#: A pass that fires this close to LAST_PASS_LEAD or later is the last one.
_LAST_PASS_SLACK = timedelta(minutes=5)

# What each channel's turn came to. Every value is named wherever an outcome is read.
# PASSED and FAILED are what this pass learned about the channel's stream: by checking the
# channel itself, or (Turn.covered) by checking another account's copy of the same stream,
# whose answer was about the stream (dev/changelog/1884).
OUTCOME_PASSED = 'passed'        # its stream worked in this pass
OUTCOME_RECENT = 'recent'        # not checked: it passed a check within RECENT_PASS
OUTCOME_FAILED = 'failed'        # its stream did not work in this pass
OUTCOME_CANCELLED = 'cancelled'  # its check was cut off: a recording took the connection, or Stop
OUTCOME_REFUSED = 'refused'      # not checked: no connection to take (full, blocked, switched off)

# Why a pass ended.
STOP_ENOUGH = 'enough'
STOP_MAX_CHECKS = 'max_checks'
STOP_TIME = 'time'
STOP_END = 'end'
STOP_STOPPED = 'stopped'         # a person pressed Stop on the tester
STOP_COUNT = 'count'             # checked as many channels as a Plan of RULE_CHECKS asked for
STOP_YIELD = 'yield'             # left the tester for a recording's check or a health check due soon

# What a pass looks for before it stops (Plan.rule, dev/changelog/1835). Every rule is named
# wherever one is read.
RULE_CHECKS = 'checks'           # check `count` channels
RULE_WORKING = 'working'         # until `count` work, in the league's recording quality when it has one
RULE_ACCOUNTS = 'accounts'       # until `count` work, on at least `accounts` different accounts
RULES = (RULE_CHECKS, RULE_WORKING, RULE_ACCOUNTS)


@dataclass(frozen=True)
class Copy:
    """One account's row of a channel's stream: what a check of the channel opens."""
    channel_id: int
    name: str
    account_id: Optional[int]
    account_name: str
    tried_last: bool = False


@dataclass
class Candidate:
    """One channel a pass may check, in the order it would be tried."""
    channel_id: int
    name: str
    account_id: Optional[int]
    account_name: str
    recent_pass: bool = False
    #: Which provider stream the channel is (duplicate_streams.stream_key()): two candidates
    #: with one value are the same stream on different accounts, and a pass checks it once
    #: (DESIGN-provider-streams.md 6.1, dev/changelog/1884).
    stream_key: Optional[int] = None
    #: A person set the channel to be tried last (channel_avoids.tried_last()), or it is like one
    #: they marked for the game (app/channel_likeness.py).
    tried_last: bool = False
    #: Its latest check measured another language than the wanted one (app/audio_language.py).
    language: bool = False
    #: The turn of another candidate of this stream whose check, in this pass, gave an answer
    #: about the stream (it played, or failed for a reason every account would meet): this
    #: one takes that answer and is not checked.
    answered_by: Optional['Turn'] = None
    #: Other accounts' rows of this stream, best first, any of which may be checked in its place
    #: (dev/changelog/2439). Empty for the channel a recording will start on, which is about
    #: that one account.
    copies: tuple = ()
    #: The row its recent pass was seen on, when that was another account's (recent_pass).
    recent_on: Optional[Copy] = None
    #: Whether its own row may be checked: False while its account is blocked or switched off
    #: and another account checks it instead.
    own: bool = True
    #: A PPV, event or team channel (event_channels.is_event_category()).
    event: bool = False
    #: One of those before its game has started: its check cannot count, a failure says nothing, and
    #: a pass is read for one recording's order alone (DESIGN-sports-data.md 20.3).
    early: bool = False

    @property
    def row(self) -> Copy:
        """Its own row."""
        return Copy(self.channel_id, self.name, self.account_id, self.account_name, self.tried_last)

    def carriers(self) -> tuple:
        """The rows a check of it may open, its own first, one to an account."""
        return ((self.row,) if self.own else ()) + tuple(self.copies)


@dataclass
class Turn:
    """What one candidate's turn came to. `rank` is the candidate's place in the order (a pass
    checks on every account at once, so turns end out of it). `stream_fact`: the check's
    result is about the provider's stream, the same on every account (ChannelTest.scope).
    `covered`: the candidate was not itself checked, its stream's answer having come from
    another candidate's check in this pass; nothing was learned about its own account.
    `ran_on` is the row the answer was seen on when it was another account's copy
    (Candidate.copies), None when it was the candidate's own; for a covered turn it is set only
    when the candidate's own row cannot be used."""
    candidate: Candidate
    outcome: str
    reason: str = ''
    test_id: Optional[int] = None
    rank: int = 0
    stream_fact: bool = False
    covered: bool = False
    ran_on: Optional[Copy] = None

    @property
    def tested(self):
        """The row the turn is about: the copy that was opened, else the candidate. The one a
        recording moves to."""
        return self.ran_on or self.candidate


@dataclass
class Pass:
    """One pass over a recording's game channels. `quality` is the league's recording quality as
    it stood after the last turn (game_quality.Verdict), None under no format preference: a channel
    it passes over worked, but is not one the pass looks for (dev/changelog/1807)."""
    turns: List[Turn] = field(default_factory=list)
    stop: str = STOP_END
    quality: object = None
    #: Whether it ran just before the start (is_last_pass()).
    last: bool = False

    def passed_over(self, t: Turn) -> bool:
        return self.quality is not None and self.quality.passes(t.candidate.channel_id)

    def working_any(self) -> List[Turn]:
        """The turns that worked, best-ranked first whatever order they were checked in."""
        return sorted((t for t in self.turns if t.outcome in (OUTCOME_PASSED, OUTCOME_RECENT)),
                      key=lambda t: t.rank)

    def working(self) -> List[Turn]:
        """The turns that worked in a format the league's recording quality keeps."""
        return [t for t in self.working_any() if not self.passed_over(t)]

    def working_accounts(self) -> set:
        """The accounts a working channel was seen on. A covered turn says its stream works,
        not that its own account does, so it adds none."""
        return {t.tested.account_id for t in self.working() if not t.covered}

    def checked(self) -> int:
        """How many checks the pass made: a candidate that took another copy's answer
        opened no connection and is not one."""
        return sum(1 for t in self.turns if not t.covered
                   and t.outcome in (OUTCOME_PASSED, OUTCOME_FAILED, OUTCOME_CANCELLED))

    def note_stream(self, turn: Turn, pending) -> None:
        """Carry a checked turn whose result is about the stream to the candidates of the
        same stream still waiting in `pending` ((rank, Candidate) pairs), which take its
        answer when their turn comes (covered_turn())."""
        key = turn.candidate.stream_key
        if not turn.stream_fact or key is None or turn.outcome not in (OUTCOME_PASSED, OUTCOME_FAILED):
            return
        for _rank, cand in pending:
            if cand.stream_key == key:
                cand.answered_by = turn

    def outcome_of(self, channel_id: int) -> Optional[str]:
        for t in self.turns:
            if t.candidate.channel_id == channel_id:
                return t.outcome
        return None


def covered_turn(cand: Candidate, rank: int) -> Turn:
    """The turn of a candidate that takes another copy's answer about its stream
    (Candidate.answered_by) instead of a check of its own."""
    first = cand.answered_by
    if first.outcome == OUTCOME_PASSED:
        reason = f'the same stream as {_label(first.tested)}, which worked'
    elif first.outcome == OUTCOME_FAILED:
        reason = (f'the same stream as {_label(first.tested)}, which failed'
                  + (f': {first.reason}' if first.reason else ''))
    else:
        raise ValueError(f'a turn that answers for a stream passed or failed, not {first.outcome!r}')
    return Turn(cand, first.outcome, reason, rank=rank, stream_fact=True, covered=True,
                ran_on=None if cand.own else (first.ran_on or first.candidate.row))


def settings(cfg: dict) -> dict:
    """channel_testing.game_check, resolved."""
    from .config import config_default
    gc = cfg.get('channel_testing', {}).get('game_check', {})
    return {k: gc.get(k, config_default(f'channel_testing.game_check.{k}'))
            for k in ('enabled', 'lead_minutes', 'passing_wanted', 'max_checks', 'profile_id')}


#: A league's own answer for the profile its checks run on that means what a check with no
#: profile runs on (the default profile, else the numbers in Settings), apart from "the default" (no answer), which follows Settings
#: (dev/changelog/1840).
PROFILE_GLOBAL = 'global'


@dataclass(frozen=True)
class Plan:
    """How far a pass goes (dev/changelog/1835): its `rule`, the `count` it looks for, the
    `accounts` those must span under RULE_ACCOUNTS, and `max_checks`, the most checks it makes
    while looking (RULE_CHECKS' ceiling is its own count). `compare_formats` keeps a pass under a
    league quality choice that compares formats (PassJudge.compares) checking to its ceiling, since
    it can only rank what it has measured; own numbers - a person's, or a league's
    (dev/changelog/1840) - turn it off, so the pass stops at what was asked for, and `own` says the
    numbers are such a choice. `profile_id`/`profile_name` name the health check profile its checks
    run on (the default profile when nothing chose one), None and '' for the global settings;
    `profile_gone` says the profile chosen for it no longer exists, so it runs on what a check with
    no profile does. `skip_checked_hours`, under RULE_CHECKS only, is which already checked channels
    it leaves out (app/check_skip.py: hours, or SKIP_EVER for a channel checked at any time), and
    `skipped` is how many that left out when the check started (dev/changelog/1947).

    A game's automatic health check (app/game_auto_check.py) carries what the game already has:
    `prior_checked` streams checked for it before this pass, `prior_working` streams carrying it
    that work and `prior_accounts` the accounts those are on, so `reached()` and `ceiling` count
    the game's whole life, not one pass. `every` is its "every channel" choice, a RULE_CHECKS
    plan whose count is everything left to check. All four are empty for every other check."""
    rule: str
    count: int
    accounts: int = 1
    max_checks: int = 0
    compare_formats: bool = False
    profile_id: Optional[int] = None
    profile_name: str = ''
    own: bool = False
    profile_gone: bool = False
    skip_checked_hours: object = None
    skipped: int = 0
    prior_checked: int = 0
    prior_working: int = 0
    prior_accounts: frozenset = frozenset()
    every: bool = False

    @property
    def most(self) -> int:
        """The most checks the plan makes over the game's life: its count under RULE_CHECKS."""
        if self.rule == RULE_CHECKS:
            return self.count
        if self.rule in (RULE_WORKING, RULE_ACCOUNTS):
            return self.max_checks
        raise ValueError(f'a rule Plan.most does not name: {self.rule!r}')

    @property
    def ceiling(self) -> int:
        """The most checks this pass makes: what `most` leaves after the checks made before it."""
        return max(self.most - self.prior_checked, 0)

    @property
    def plain(self) -> bool:
        """The default numbers on the global settings: nothing to say about how it was set up."""
        return not self.own and self.profile_id is None and not self.profile_gone

    def reached(self, p: 'Pass') -> bool:
        """True once `p` has what this plan looks for."""
        if self.rule == RULE_CHECKS:
            return p.checked() + self.prior_checked >= self.count
        working = len(p.working()) + self.prior_working
        if self.rule == RULE_WORKING:
            return working >= self.count
        if self.rule == RULE_ACCOUNTS:
            return working >= self.count and len(p.working_accounts() | self.prior_accounts) >= self.accounts
        raise ValueError(f'a rule Plan.reached() does not name: {self.rule!r}')

    def short(self, p: 'Pass') -> int:
        """How many more checks `p` needs at the least before this plan is reached, 0 once
        it is: the checks still to make under RULE_CHECKS, else the working channels still
        to find (and the accounts still to find one on). A pass that tests on several
        accounts at once keeps no more tests than this in flight, so looking for two that
        work it checks on two accounts, not on all of them (dev/changelog/2426)."""
        if self.rule == RULE_CHECKS:
            return max(self.count - self.prior_checked - p.checked(), 0)
        working = max(self.count - self.prior_working - len(p.working()), 0)
        if self.rule == RULE_WORKING:
            return working
        if self.rule == RULE_ACCOUNTS:
            return max(working, self.accounts - len(p.working_accounts() | self.prior_accounts), 0)
        raise ValueError(f'a rule Plan.short() does not name: {self.rule!r}')

    def counted_accounts(self, p: 'Pass') -> frozenset:
        """The accounts a further working channel on would bring `p` no nearer this plan: those
        already seen working, once only accounts are missing. Empty otherwise."""
        if self.rule != RULE_ACCOUNTS or len(p.working()) + self.prior_working < self.count:
            return frozenset()
        return frozenset(p.working_accounts() | self.prior_accounts)

    @property
    def done_stop(self) -> str:
        """The stop a pass that reached this plan ends on."""
        if self.rule == RULE_CHECKS:
            return STOP_COUNT
        if self.rule in (RULE_WORKING, RULE_ACCOUNTS):
            return STOP_ENOUGH
        raise ValueError(f'a rule Plan.done_stop does not name: {self.rule!r}')

    def target_words(self, inside: str = '') -> str:
        """What the plan looks for, as the object of "short of the ..." and "set to check ...".
        `inside` is the format phrase (" in 1080p, 60 fps") when the league has one."""
        if self.rule == RULE_CHECKS:
            return 'every channel' if self.every else counted(self.count, 'channel')
        if self.rule == RULE_WORKING:
            return f'{self.count} working{inside}'
        if self.rule == RULE_ACCOUNTS:
            if self.accounts >= self.count:
                return f'{self.count}{inside} on different accounts'
            return f'{self.count}{inside} on at least {counted(self.accounts, "account")}'
        raise ValueError(f'a rule Plan.target_words() does not name: {self.rule!r}')

    def how_words(self) -> str:
        """How far it goes, in a phrase: "until 2 work on different accounts, at most 6 checks"."""
        if self.every:
            return 'check every channel' + self._skip_words()
        return how_words(self.rule, self.count, self.accounts, self.max_checks) + self._skip_words()

    def _skip_words(self) -> str:
        """The channels it skipped, as a clause to follow how far it goes, '' when it skips none."""
        if self.skip_checked_hours is None:
            return ''
        return f', skipping channels {check_skip.which(self.skip_checked_hours)}'

    def profile_words(self) -> str:
        """The profile it runs on, as the object of "on": a profile's name, or the global settings."""
        on = f'the health check profile "{self.profile_name}"' if self.profile_name else 'the global health check settings'
        return f'{on}, since the profile chosen for it was deleted' if self.profile_gone else on

    def setup_words(self) -> str:
        """The choices in a sentence, for the summary of a check that ran on them."""
        if self.rule == RULE_CHECKS:
            how = 'set to check every channel' if self.every else f'set to check {counted(self.count, "channel")}'
        elif self.rule == RULE_WORKING:
            how = f'set to check until {self.count} worked, at most {counted(self.max_checks, "check")}'
        elif self.rule == RULE_ACCOUNTS:
            spread = ('different accounts' if self.accounts >= self.count
                      else f'at least {counted(self.accounts, "account")}')
            how = (f'set to check until {self.count} worked on {spread}, '
                   f'at most {counted(self.max_checks, "check")}')
        else:
            raise ValueError(f'a rule Plan.setup_words() does not name: {self.rule!r}')
        skip = ''
        if self.skip_checked_hours is not None:
            many = 'none was' if not self.skipped else f'{self.skipped} {"was" if self.skipped == 1 else "were"}'
            skip = f'{self._skip_words()} ({many})'
        return f'It ran on {self.profile_words()}, {how}{skip}.'


def how_words(rule: str, count: int, accounts: int, max_checks: int) -> str:
    """How far a check goes, in a phrase for a settings row ("until 2 work on different accounts,
    at most 6 checks"). Every rule is named."""
    if rule == RULE_CHECKS:
        return f'check {counted(count, "channel")}'
    if rule == RULE_WORKING:
        return f'until {count} work, at most {counted(max_checks, "check")}'
    if rule == RULE_ACCOUNTS:
        spread = 'on different accounts' if accounts >= count else f'on at least {counted(accounts, "account")}'
        return f'until {count} work {spread}, at most {counted(max_checks, "check")}'
    raise ValueError(f'a rule how_words() does not name: {rule!r}')


def _whole(value) -> Optional[int]:
    """`value` as a positive whole number, or None."""
    if not is_whole(value) or value < 1:
        return None
    return value


def plan_numbers(data: dict) -> tuple:
    """({rule, count, accounts, max_checks}, None) for a plan's numbers, or (None, why) when they
    are not usable. `data` holds `rule`, `count`, `accounts` (RULE_ACCOUNTS) and `max_checks`
    (every rule but RULE_CHECKS). No number has a ceiling: a person may check every channel
    carrying a game. Pure: a league's stored plan (sports_times) is checked with it too."""
    rule = data.get('rule')
    if rule not in RULES:
        return None, 'Choose how far the check goes.'
    count = _whole(data.get('count'))
    if count is None:
        return None, 'The number of channels must be a whole number of 1 or more.'
    accounts, max_checks = 1, count
    if rule == RULE_ACCOUNTS:
        accounts = _whole(data.get('accounts'))
        if accounts is None:
            return None, 'The number of accounts must be a whole number of 1 or more.'
        if accounts > count:
            return None, (f'{counted(count, "working channel")} cannot be on '
                          f'{counted(accounts, "different account")}.')
    if rule in (RULE_WORKING, RULE_ACCOUNTS):
        max_checks = _whole(data.get('max_checks'))
        if max_checks is None:
            return None, 'The most checks it makes must be a whole number of 1 or more.'
        if max_checks < count:
            return None, (f'Finding {counted(count, "working channel")} takes at least '
                          f'{counted(count, "check")}, so it cannot stop at {max_checks}.')
    return {'rule': rule, 'count': count, 'accounts': accounts, 'max_checks': max_checks}, None


def plan_from(data: dict) -> tuple:
    """(Plan, None) for a person's choices, or (None, why) when one is not usable: plan_numbers()'s
    `data`, `profile_id` (None for what a check with no profile runs on) and `skip_checked_hours`.
    The skip is the request's alone: the dialog starts it on the profile's and the person's answer
    wins, no skip included. Reads the profile."""
    from . import db
    from .channel_tester import default_health_check_profile
    from .config import load_config
    from .database import HealthCheckProfile
    numbers, why = plan_numbers(data)
    if numbers is None:
        return None, why
    skip, why = check_skip.parse(data.get('skip_checked_hours'))
    if why:
        return None, why
    if skip is not None:
        # Under "Enough work" a channel checked lately is the one most worth counting, so the
        # skip goes only with checking a number of channels.
        if numbers['rule'] != RULE_CHECKS:
            return None, 'Skipping channels already checked goes only with checking a number of channels.'
    pid, name = data.get('profile_id'), ''
    if pid is not None:
        profile = db.session.get(HealthCheckProfile, pid) if _whole(pid) else None
        if profile is None:
            return None, 'That health check profile no longer exists.'
        name = profile.name
    else:
        default = default_health_check_profile(load_config().get('channel_testing', {}))
        if default is not None:
            pid, name = default.id, default.name
    return Plan(**numbers, profile_id=pid, profile_name=name, own=True, skip_checked_hours=skip), None


#: The keys of a game check request (POST /api/sports/events/<id>/check) that say what to run.
#: A waiting check (app/check_line.py) keeps these and nothing else, and reads them again when
#: it starts.
REQUEST_KEYS = ('recording_id', 'channel_ids', 'rule', 'count', 'accounts', 'max_checks', 'profile_id',
                'skip_checked_hours')


def check_request(event_id: int, data: dict) -> tuple:
    """({recording_id, plan, channel_ids}, None) for a person's game check request, the keyword
    arguments channel_tester.start_game_check() takes, or (None, why) when it cannot be used. One
    reader for the route and for a check that waited in line, so a choice that stopped being
    usable while it waited is refused for the same reason the route would give."""
    from . import db
    rid = data.get('recording_id')
    if rid is not None and (not isinstance(rid, int) or isinstance(rid, bool)):
        return None, 'recording_id must be a number.'
    picked = None
    if 'channel_ids' in data:
        # Test selected on the game's check page (dev/changelog/1888): just those channels.
        if rid is not None or 'rule' in data:
            return None, 'Test selected checks the channels picked, with no recording and no other choices.'
        raw = data.get('channel_ids')
        try:
            if not isinstance(raw, list):
                raise ValueError
            picked = [int(i) for i in raw]
        except (TypeError, ValueError):
            return None, 'channel_ids must be a list of numbers.'
        if not picked:
            return None, 'No channels were picked.'
    plan = None
    if 'rule' in data:
        if rid is not None:
            return None, ("A recording's own check runs on its league's settings for the check before a "
                          'game, so it takes no choices of its own.')
        plan, why = plan_from(data)
        if plan is None:
            return None, why
    if rid is not None:
        from .database import Recording
        from .sports_match import recording_live_game
        rec = db.session.get(Recording, rid)
        found = recording_live_game(rec) if rec is not None else None
        if found is None or found.id != event_id:
            return None, 'That recording is not of this game.'
    return {'recording_id': rid, 'plan': plan, 'channel_ids': picked}, None


def profile_of(pid, cfg: dict) -> tuple:
    """(profile id, name, gone) for a stored profile choice: the profile, or for None and for an
    id no profile has any more (`gone`) what a check with no profile runs on: the default profile,
    else (None, '') for the global settings. Two queries at most."""
    from . import db
    from .channel_tester import default_health_check_profile
    from .database import HealthCheckProfile
    profile = db.session.get(HealthCheckProfile, pid) if pid is not None and _whole(pid) else None
    gone = pid is not None and profile is None
    if profile is None:
        profile = default_health_check_profile(cfg.get('channel_testing', {}))
    return (None, '', gone) if profile is None else (profile.id, profile.name, gone)


def default_numbers(cfg: dict) -> dict:
    """The default plan's numbers, from Settings: passing_wanted working on as many different
    accounts, at most max_checks checks."""
    opts = settings(cfg)
    wanted = int(opts['passing_wanted'])
    return {'rule': RULE_ACCOUNTS, 'count': wanted, 'accounts': wanted, 'max_checks': int(opts['max_checks'])}


def default_plan(cfg: dict) -> Plan:
    """The plan a league with no choices of its own runs on: default_numbers() on Settings'
    channel_testing.game_check.profile_id (None for what a check with no profile runs on). Reads one profile."""
    pid, name, gone = profile_of(settings(cfg)['profile_id'], cfg)
    return Plan(**default_numbers(cfg), compare_formats=True, profile_id=pid, profile_name=name,
                profile_gone=gone)


def league_plan(rule, cfg: dict) -> Plan:
    """The plan a league's automatic check runs on (dev/changelog/1840): its own numbers
    (sports_times.Rule.check_plan) or the default's, on its own profile (Rule.check_profile, an id
    or PROFILE_GLOBAL) or Settings' default. A league's own numbers stop at what they ask for, as a
    person's do (Plan.compare_formats). Reads one profile."""
    own = rule.check_plan if rule is not None else None
    choice = rule.check_profile if rule is not None else None
    if choice == PROFILE_GLOBAL:
        pid, name, gone = profile_of(None, cfg)
    else:
        pid, name, gone = profile_of(choice if choice is not None else settings(cfg)['profile_id'], cfg)
    return Plan(**(own or default_numbers(cfg)), compare_formats=own is None, profile_id=pid,
                profile_name=name, own=own is not None, profile_gone=gone)


def forget_profile(profile_id: int) -> list:
    """A deleted health check profile's place in config.yaml cleared, as a health check job's
    profile_id is (dev/changelog/1840): the default profile and the game check's go back to none and
    each league that chose it follows the default again. Returns what changed, in words, for the
    log. One read-modify-write under config_write_lock."""
    from .config import config_write_lock, load_for_edit, save_config
    from .sports_times import forget_profile_in
    changed = []
    with config_write_lock:
        _cfg, file_cfg = load_for_edit()
        testing = file_cfg.get('channel_testing') or {}
        if testing.get('default_profile_id') == profile_id:
            testing.pop('default_profile_id')
            changed.append('the default health check profile')
        gc = testing.get('game_check') or {}
        if gc.get('profile_id') == profile_id:
            gc.pop('profile_id')
            changed.append("the game check's default profile")
        leagues = forget_profile_in(file_cfg, profile_id)
        if leagues:
            changed.append(f'the profile of league {", ".join(leagues)}')
        if changed:
            save_config(file_cfg)
    return changed


def plan_for(event, cfg: dict, rules=None) -> Plan:
    """league_plan() for `event`'s league. One query for the league; `rules`
    (sports_times.Rules) spares the config read when the caller has one."""
    from . import db
    from .database import SportsLeague
    from .sports_times import Rules
    league = db.session.get(SportsLeague, event.league_id) if event is not None else None
    if league is None:
        return default_plan(cfg)
    return league_plan((rules or Rules(cfg)).of(league.tsdb_id), cfg)


def is_last_pass(start: datetime, now: datetime) -> bool:
    """True when a pass firing at `now` for a recording starting at `start` gets no second."""
    return now >= last_pass_from(start)


def last_pass_from(start: datetime) -> datetime:
    """The earliest a last pass for a recording starting at `start` can run."""
    return start - LAST_PASS_LEAD - _LAST_PASS_SLACK


def candidates(rec, first_id: Optional[int], cfg: dict, now: datetime) -> List[Candidate]:
    """The channels to check for `rec`, a recording of a game: `first_id` (the channel the
    recording would start on) first, then the game's channels in the order the recording would
    move along them (recorder.game_failover_channels()). Left out: a channel whose own test switch
    is off, and one no account can check: each that carries it is blocked when the recording
    starts (the check would open the connection the block keeps free, and the recording cannot
    use it anyway) or has its hosts or logins all switched off. Every other account that carries
    a channel may check it, except `first_id`'s, which is checked on the account the recording
    would use. A few queries and one search."""
    from .recorder import game_failover_channels
    found = game_failover_channels(rec, now=now, cfg=cfg)
    out = CandidateList(r.candidate for r in _screen(_first(found.channels, first_id), rec.start_time, now, cfg,
                                                              found, alone=first_id)
                        if not r.out)
    out.judge = PassJudge.of(found, cfg)
    return out


@dataclass
class EventWalk:
    """event_walk()'s answer: `found`, the game's channels (recorder.GameChannels), and `at`, the
    moment its listings were read: now, or the game's start once no listing of it is on now
    (`at_start`). That is not "the game is over": a race running past its slot has no listing on
    either, so nothing built on it may say the game ended."""
    found: object
    at: datetime
    at_start: bool = False


def event_walk(event, cfg: dict, now: datetime, exclude_ids=frozenset()) -> EventWalk:
    """The channels a check of `event` nobody records walks (recorder.event_failover_channels()),
    as of now; for a game that has started and has no listing left on now, as of its start, ended
    listings included, so a person can still check the channels that carried it then. Every
    surface of a person's check of a game reads this one answer: what the dialog can check, the
    check itself, the game's channel list and its check page (dev/changelog/1898)."""
    from .recorder import event_failover_channels
    found = event_failover_channels(event, exclude_ids=exclude_ids, now=now, cfg=cfg)
    began = event.guide_start or event.start_at
    if found.channels or began is None or began >= now:
        return EventWalk(found, now)
    return EventWalk(event_failover_channels(event, exclude_ids=exclude_ids, now=began, cfg=cfg, ended=True),
                     began, at_start=True)


def start_note(one: str = 'game') -> str:
    """What a list read as of the game's start (EventWalk.at_start) says about itself."""
    return (f'No listing of this {one} is on now, so the check takes the channels that carried it at its '
            'start, in the order a recording made then took them.')


def event_candidates(event, cfg: dict, now: datetime, exclude_ids=frozenset(),
                     judged: bool = False) -> List[Candidate]:
    """The channels to check for a game nobody's recording is being checked for: the game's
    channels in the order a recording of it would start on them and move along them
    (recorder.event_failover_channels()), left out as candidates() leaves them out, blocks read
    as of now. `exclude_ids` are left out too (the channel a running recording holds).

    `judged` gives the list the league's recording quality (PassJudge), for a person's health
    check that looks for channels working at it (dev/changelog/1835). Without it there is no
    recording, so no recording quality: the automatic check of a game nobody records stops as it
    always has (dev/changelog/1807). A game that started and has no listing on now walks the
    channels that carried it at its start (event_walk())."""
    found = event_walk(event, cfg, now, exclude_ids).found
    out = CandidateList(r.candidate for r in _screen(found.channels, now, now, cfg, found) if not r.out)
    if judged:
        out.judge = PassJudge.of(found, cfg)
    return out


def check_reach(event, cfg: dict, now: datetime, one: str = 'game') -> dict:
    """What a person's health check of `event` could check now (dev/changelog/1835): `channels`,
    the ones it would try, on `accounts` accounts, and `order`, the account ids that can check each
    one, in the order it would try them (the dialog's time estimate runs them on every account at once, as the walk does); `left_out`, the
    ones carrying it a check leaves out; and `why`, '' when there is something to check, else why
    there is not; `at_start` says the list was read as of the game's start (event_walk()), which
    a game that started and has no listing on now reaches, and `note` says so. Two searches at
    most and a fixed handful of queries."""
    walk = event_walk(event, cfg, now)
    found = walk.found
    rows = _screen(found.channels, now, now, cfg, found)
    cands = [r.candidate for r in rows if not r.out]
    began = event.guide_start or event.start_at
    left_off = 0 if rows else sports_match.left_off_counts(
        [event.id], ended=began is not None and began < now).get(event.id, 0)
    if left_off:
        why = event_channels.left_off_words(left_off, one)
    elif not rows and began is not None and began < now:
        why = (f'No channel in your guide carries this {one} now or carried it at its start, so there is '
               f'nothing to check. Your guide drops listings a day or so after they end.')
    elif not rows:
        days = max(1, int(cfg.get('sync', {}).get('epg_days_ahead', 3) or 3))
        why = (f'No channel in your guide carries this {one} yet, so there is nothing to check. A {one} '
               f'can be checked once your guide lists it; your guide reaches {counted(days, "day")} ahead.')
    elif not cands:
        verb = 'that carried' if walk.at_start else 'carrying'
        why = (f'None of the {counted(len(rows), "channel")} {verb} this {one} can be checked: each is '
               f'switched off for health checks, or on an account that is blocked or switched off.')
    else:
        why = ''
    if not rows:
        note = ''
    elif walk.at_start:
        note = start_note(one)
    else:
        note = walk_note(found, event, now, one)
    ended = check_skip.last_checked([c.channel_id for c in cands])
    return {'channels': len(cands), 'accounts': len({r.account_id for c in cands for r in c.carriers()}),
            'order': [[r.account_id for r in c.carriers()] for c in cands],
            'checked_ago': [int((now - ended[c.channel_id]).total_seconds()) if c.channel_id in ended else None
                            for c in cands],
            'left_out': len(rows) - len(cands), 'why': why,
            'note': note, 'at_start': walk.at_start}


def skip_checked(cands, skip, now: datetime) -> tuple:
    """(the CandidateList of `cands` left once every channel `skip` leaves out is taken out
    (app/check_skip.py), how many were taken out). The order and the judge are kept."""
    gone = check_skip.skipped_ids([c.channel_id for c in cands], skip, now)
    out = only(cands, lambda c: c.channel_id not in gone)
    return out, len(cands) - len(out)


def walk_note(found, event, now: datetime, one: str = 'game') -> str:
    """How the channels a recording of `event` would walk (`found`, recorder.event_failover_channels()'
    GameChannels) differ from the league page's count of the channels carrying it
    (sports_match.game_counts()' `carrying`), '' when they are the same channels or the page counts
    none (a game only event channels name, which the page counts as those). Both sides are counted
    in provider streams, as the page counts (dev/changelog/1879): a stream is walked when any copy
    of it is. A channel group differs both ways: its members are walked whether or not their own
    guide lists the game, and a member with the group's Recording off is never walked, though it
    lists the game. A difference neither explains is named without a reason, never given a group's
    (dev/docs/BUGS.md 2026-12-01 @ 06:21:23 AM)."""
    from .database import Channel, ChannelGroupMember
    from .duplicate_streams import own_key, stream_keys
    from .sports_match import carrying_channel_ids
    listed_rows, walked_rows = carrying_channel_ids(event.id, now), {c.id for c in found.channels}
    if not listed_rows:
        return ''
    stream_of = stream_keys(listed_rows | walked_rows)

    def streams(rows):
        return {stream_of.get(cid, own_key(cid)) for cid in rows}
    listed, walked = streams(listed_rows), streams(walked_rows)
    added, left = walked - listed, listed - walked
    if not added and not left:
        return ''
    grouped = added & streams(walked_rows & set(found.group_ids))
    # A stream left out is put down to Recording off only when every copy that lists the game is
    # a member with it off; anything less is named without a reason.
    left_rows = {cid for cid in listed_rows if stream_of.get(cid, own_key(cid)) in left}
    from .channel_groups import memberships_of_channels_q
    off_rows = {cid for (cid,) in memberships_of_channels_q().filter(
        Channel.id.in_(sorted(left_rows)),
        ChannelGroupMember.recording_enabled.is_(False))} if left_rows else set()
    off = {k for k in left if all(cid in off_rows for cid in left_rows if stream_of.get(cid, own_key(cid)) == k)}

    def one_or_many(n, single, several):
        return single if n == 1 else several
    parts = [f'The league page counts {counted(len(listed), "channel")} carrying this {one}.']
    if grouped:
        n = len(grouped)
        parts.append(f'{counted(n, "more channel")} {one_or_many(n, "comes", "come")} from your merged channels, '
                     f'though {one_or_many(n, "its", "their")} own guide does not list it at that time.')
    if added - grouped:
        n = len(added - grouped)
        parts.append(f'{counted(n, "other channel")} {one_or_many(n, "is", "are")} in the order a recording '
                     f'takes too.')
    if off:
        n = len(off)
        parts.append(f'{counted(n, "channel")} that {one_or_many(n, "lists", "list")} it '
                     f'{one_or_many(n, "is", "are")} left out: {one_or_many(n, "its", "their")} merged channel has '
                     f'Recording off for {one_or_many(n, "it", "them")}.')
    if left - off:
        n = len(left - off)
        parts.append(f'{counted(n, "other channel")} that {one_or_many(n, "lists", "list")} it '
                     f'{one_or_many(n, "is", "are")} not in the order a recording takes.')
    return ' '.join(parts)


def quality_counts_words(choice, league_name: str) -> str:
    """What "works at the league's recording quality" counts, for a person's health check of a
    game (dev/changelog/1835), `choice` the league's game_quality.Choice for recording. Every
    choice is named."""
    from .channel_groups import format_label
    from .sports_times import (QUALITY_BALANCED, QUALITY_FORMAT, QUALITY_HEALTHIEST, QUALITY_HIGHEST_BITRATE,
                               QUALITY_HIGHEST_RESOLUTION, QUALITY_MOST_CHANNELS)
    whose = f"{league_name}'s" if league_name else "The league's"
    if choice.quality == QUALITY_HEALTHIEST:
        return (f'{whose} recording quality is {choice.label}, with no format preference, so any '
                f'channel that works counts.')
    if choice.quality == QUALITY_FORMAT:
        if choice.fmt is None:
            return (f'{whose} recording quality is {choice.label}, with no format chosen yet, so any '
                    f'channel that works counts.')
        return f'{whose} recording quality is {format_label(choice.fmt)}, so only a channel measured in it counts.'
    if choice.quality in (QUALITY_HIGHEST_RESOLUTION, QUALITY_HIGHEST_BITRATE, QUALITY_MOST_CHANNELS,
                          QUALITY_BALANCED):
        return (f'{whose} recording quality is {choice.label}, so only a channel in the best format the '
                f'check has measured so far counts.')
    raise ValueError(f'a recording quality quality_counts_words() does not name: {choice.quality!r}')


def only(cands, keep) -> 'CandidateList':
    """The CandidateList of `cands` that `keep(candidate)` keeps, with their order and judge."""
    out = CandidateList(c for c in cands if keep(c))
    out.judge = getattr(cands, 'judge', None)
    return out


class CandidateList(list):
    """candidates()' answer: the Candidates in order, and `judge`, the league's recording quality
    over the game's channels for the walk (PassJudge), None under no format preference and for a
    game no recording is being checked for."""
    judge = None


class _Id:
    """A channel as game_quality.judge() reads it: its id, and its score adjustment, which says
    whether a person set it to be tried last. The walk judges outside any query."""
    __slots__ = ('id', 'manual_health_adjustment')

    def __init__(self, channel_id, adjustment=0):
        self.id, self.manual_health_adjustment = channel_id, adjustment


class PassJudge:
    """The league's recording quality during a pass (game_quality, dev/changelog/1807): the format
    it lands on over every channel carrying the game, worked out again after each check, since a
    check can measure a larger picture than any before it. `refresh()` reads the tests, so it runs
    in an app context."""

    def __init__(self, choice, channels, group_passed, cfg, like=frozenset()):
        self.choice, self.group_passed, self.cfg = choice, frozenset(group_passed), cfg
        self.channels = [_Id(c.id, c.manual_health_adjustment) for c in channels]
        self.ids = [c.id for c in self.channels]
        self.like = like
        self.verdict = None

    @classmethod
    def of(cls, found, cfg):
        """A judge for `found` (recorder.GameChannels), or None when there is no game or the league
        has no format preference for recording."""
        from .game_quality import SIDE_RECORD, choice_for
        if found.event is None:
            return None
        choice = choice_for(found.event, SIDE_RECORD, cfg)
        return cls(choice, found.channels, found.group_passed, cfg, found.like) if choice.filters else None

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
        self.verdict = judge(self.choice, self.channels, latest, frozenset(), window,
                             also_passed=self.group_passed, held=self.like)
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


def other_carriers(channels, cfg: dict, kept_off=frozenset(), alone: Optional[int] = None) -> dict:
    """{channel id: [Channel, ...]} for `channels`: the rows other accounts have of each one's
    stream that a check of it may open, best first, one to an account. Left out are what a person
    said no to: a row whose own health checks are off and one in `kept_off`
    (channel_avoids.kept_off_rows()). An account with a row of the stream in `channels` keeps
    that row, and the first of those has the copies; `alone`, one of them, is given none. Whether an account can be used is the
    caller's to ask. One query per 500 streams."""
    from .duplicate_streams import playable_rows_by_stream
    leads, listed = {}, {}
    for c in channels:
        if c.test_enabled and c.id != alone:
            leads.setdefault(row_key(c), c.id)
        listed.setdefault(row_key(c), set()).add(c.account_id)
    out = {}
    for key, rows in playable_rows_by_stream(channels, cfg).items():
        if key not in leads:
            continue
        seen = set(listed[key])
        for r in rows:
            if r.account_id in seen or r.id in kept_off or not r.test_enabled:
                continue
            seen.add(r.account_id)
            out.setdefault(leads[key], []).append(r)
    return out


def checking_accounts(channel_ids, cfg: dict) -> dict:
    """{channel id: [account id, ...]} of the accounts a check could test each channel on now,
    its own first, for the time estimate of a check of many games together: no game's one-copy
    answers are read. A channel no account can test keeps its own, as the dialog counts it."""
    from .account_blocks import blocked_account_ids
    from .account_links import unusable_reasons
    from .database import Channel
    ids, channels = sorted(channel_ids), []
    for i in range(0, len(ids), 900):
        channels += Channel.query.filter(Channel.id.in_(ids[i:i + 900])).all()
    # Asked for each channel by itself: two rows of one stream here can be two games' channels.
    rows = {}
    for c in channels:
        rows.setdefault(row_key(c), c)
    others = other_carriers(list(rows.values()), cfg)
    accounts = {c.account_id for c in channels} | {r.account_id for found in others.values() for r in found}
    barred = (set(blocked_account_ids(accounts)) | set(unusable_reasons(accounts))) if accounts else set()
    out = {}
    for c in channels:
        lead = rows[row_key(c)]
        able = dict.fromkeys([c.account_id, lead.account_id] + [r.account_id for r in others.get(lead.id, ())])
        out[c.id] = [a for a in able if a not in barred] or [c.account_id]
    return out


def _screen(channels, at: datetime, now: datetime, cfg: dict, found, alone: Optional[int] = None) -> List[Row]:
    """`channels` as Rows, in order, each with why a check leaves it out: its own test switch off,
    or every account that carries it blocked at `at` or with its hosts or logins all switched
    off. `found` (recorder.GameChannels) is the game they carry and the ones like a channel marked
    for it, held back as one to try last is. `alone` is a channel checked on its own account only.
    A fixed handful of queries."""
    from . import db
    from .account_blocks import blocked_account_ids, blocked_reason
    from .account_links import unusable_reason, unusable_reasons
    from .database import Account, TEST_STATUS_COMPLETED
    from .test_lookup import latest_tests_by_channel, no_picture
    from .channel_avoids import kept_off_rows, tried_last
    like = found.like
    channels = [c for c in channels if c is not None]
    if not channels:
        return []
    others = other_carriers(channels, cfg, kept_off_rows(found.event.id if found.event is not None else None),
                            alone=alone)
    accounts = {c.account_id for c in channels} | {r.account_id for rows in others.values() for r in rows}
    names = dict(db.session.query(Account.id, Account.name).filter(
        Account.id.in_({a for a in accounts if a is not None})))
    blocked = blocked_account_ids(accounts, at=at)
    unusable = set(unusable_reasons(accounts))
    why_account = {}
    for a in blocked | unusable:
        name = names.get(a) or f'account {a}'
        why_account[a] = (unusable_reason(a, name) if a in unusable else blocked_reason(a, name, at=at)) or \
            f'{name} cannot be used right now'
    from .audio_language import other_ids
    from .duplicate_streams import own_key, stream_keys
    latest = latest_tests_by_channel([c.id for c in channels])
    other = other_ids(latest, latest)
    streams = stream_keys(c.id for c in channels)
    def copy_of(r):
        return Copy(r.id, r.name, r.account_id, names.get(r.account_id) or f'account {r.account_id}', tried_last(r))
    seen_on = {r.id: r for rows in others.values() for r in rows}
    seen_on.update((c.id, c) for c in channels)
    out = []
    before = event_channels.before_game(found.event, now)
    for c in channels:
        t = latest.get(c.id)
        of_event = event_channels.is_event_category(c.category_name)
        # A pass counts on the account it was seen on, when that one can be used, and for a
        # channel checked on its own account only (`alone`) when it was seen there. One outside its
        # game (ChannelTest.not_counted) is no answer to count.
        where = seen_on.get(t.channel_id) if t is not None else None
        recent = (where is not None and where.account_id not in why_account
                  and (c.id != alone or where.id == c.id) and t.status == TEST_STATUS_COMPLETED and not no_picture(t)
                  and t.not_counted is None
                  and (t.test_ended_at or t.test_started_at) >= now - RECENT_PASS)
        copies = tuple(copy_of(r) for r in others.get(c.id, ()) if r.account_id not in why_account)
        cand = Candidate(c.id, c.name, c.account_id, names.get(c.account_id) or f'account {c.account_id}', recent,
                         stream_key=streams.get(c.id, own_key(c.id)), tried_last=tried_last(c) or c.id in like,
                         language=c.id in other, copies=copies, own=c.account_id not in why_account,
                         recent_on=copy_of(where) if recent and where.id != c.id else None,
                         event=of_event, early=of_event and before)
        if not c.test_enabled:
            why = 'Health checks are off for this channel.'
        elif c.account_id in why_account and not copies:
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


def _label(c) -> str:
    """A Candidate or a Copy by its name and account."""
    return f'"{c.name}" ({c.account_name})'


def _turn_words(t: Turn, p: Pass = None) -> str:
    """One turn in words. Every outcome is named. A turn that worked in a format the league's
    recording quality passes over says so. It names the copy that was checked."""
    c = t.candidate if t.covered else t.tested
    off = ''
    if p is not None and p.passed_over(t):
        off = f", at {_fmt(p.quality.measured_of.get(t.candidate.channel_id))}, which the league's recording quality passes over"
    if t.covered:
        # Not checked itself: the answer is its stream's, from another account's copy.
        return f'{_label(c)} was not checked, being {t.reason}{off}'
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


def _stop_words(p: Pass, plan: Plan, resumes: bool = False, on: bool = False) -> str:
    """Why the pass ended short, or '' when it found what it looked for. Every stop is named.
    `resumes`: a later pass picks up where this one stopped (a game's automatic health check).
    `on`: the pass ran while the game was on."""
    if p.stop in (STOP_ENOUGH, STOP_COUNT):
        return ''
    if p.stop == STOP_MAX_CHECKS:
        if plan.prior_checked:
            return (f'It stopped once {counted(plan.most, "channel")} had been checked for the game, the most '
                    f'it was set to check.')
        return f'It stopped after {counted(plan.ceiling, "check")}, the most it was set to make.'
    if p.stop == STOP_TIME:
        if resumes:
            return 'It stopped as the game was about to start.'
        if on:
            minutes = int(event_channels.CHECK_UNTIL.total_seconds() // 60)
            return f'It stopped {minutes} minutes into the game, when this check ends.'
        return 'It stopped to leave the connection free before the recording starts.'
    if p.stop == STOP_STOPPED:
        return "It stopped when Stop was pressed on the game's health check page."
    if p.stop == STOP_YIELD:
        if on:
            return ('It stopped to leave the tester free for a recording\'s check or a scheduled health check due to '
                    'start soon.')
        if resumes:
            return ('It stopped to leave the tester free for another check that wanted it, or because its '
                    'setting changed. Its next pass checks the rest.')
        return ("It stopped to leave the tester free for a recording's check or a scheduled health "
                'check due to start soon. Run it again to check the rest.')
    if p.stop == STOP_END:
        if plan.rule == RULE_CHECKS:
            return 'No other channel carrying the game was left to check.'
        inside = f' in {p.quality.format_words()}' if p.quality is not None and p.quality.key else ''
        return (f'No other channel carrying the game was left to check, short of the '
                f'{plan.target_words(inside)} it looks for.')
    return f'It stopped ({p.stop}).'


def summary(p: Pass, game: str, plan: Plan, next_pass_at: Optional[str],
            tail: str = '', when: str = 'before the recording', setup: str = '', resumes: bool = False,
            on: bool = False) -> str:
    """The event detail for a pass: each channel's turn, what it means for the recording, why it
    ended, and when it checks again. `when` says which check it was ("before the recording",
    "when asked", "before it starts"); `setup` is the choices it ran on (Plan.setup_words()); `on`
    is _stop_words()'."""
    if p.turns:
        parts = [f'Checked the channels carrying {game} {when}: '
                 + '; '.join(_turn_words(t, p) for t in p.turns) + '.']
        if setup:
            parts.append(setup)
        if p.quality is not None:
            parts.append(f'Recording quality - {p.quality.words()}')
            if p.quality.choice.quality != QUALITY_FORMAT:
                if plan.compare_formats:
                    parts.append(f'{p.quality.choice.label} compares the formats of up to '
                                 f'{counted(plan.ceiling, "channel")}, so the check does not stop at the first that work.')
                else:
                    parts.append(f'{p.quality.choice.label} compares formats, and this check stopped at the '
                                 f'number it was set to find, so its format is the best found so far.')
    elif p.stop == STOP_END:
        parts = [skip_words(p)] + ([setup] if setup else [])
    else:
        parts = [f'No channel carrying {game} was checked {when}.', _stop_words(p, plan, resumes, on)] + (
            [setup] if setup else [])
    for extra in (tail, _stop_words(p, plan, resumes, on) if p.turns else ''):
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


EARLY_FAILED_WORDS = ('A PPV, event or team channel that fails before its game is not held against it, since many '
                      'come up only as the game starts.')


def early_words(cands, at: str) -> str:
    """What a first pass says of the channels it leaves for the last one, '' when it leaves none."""
    n = sum(1 for c in cands if c.early)
    if not n:
        return ''
    return (f'{counted(n, "PPV, event or team channel")} carrying it {"is" if n == 1 else "are"} checked {at}, '
            f'since a check of one hours before its game says little.')


def pass_event(p: Pass, game: str, plan: Plan, next_pass_at: Optional[str],
               start_id: Optional[int], moves: bool, when: str = 'before the recording',
               setup: str = '', later: str = '') -> tuple:
    """(event type, detail) for a pass. PASSED says the recording will start on a channel that
    worked, or on one nothing found wrong while others worked; FAILED that its channel failed with
    nowhere to move it, or that every channel checked failed; SKIPPED that nothing was learned
    about any channel - every turn cut off or refused, or Stop pressed before anything worked.
    `start_id` is the channel the recording would start on, `moves` whether it is a single-channel
    recording a failed start channel moves (move_target()); `setup` is Plan.setup_words(), or ''
    for the default numbers on the global settings; `later` is early_words(). A PPV, event or team
    channel that failed before its game is no failure of anything (Candidate.early): a recording
    that stays on one is SKIPPED, since nothing was learned of the channel it starts on."""
    from .database import PRE_CHECK_FAILED, PRE_CHECK_PASSED, PRE_CHECK_SKIPPED
    start_outcome = p.outcome_of(start_id) if start_id is not None else None
    remedied = moves and start_id is not None and move_target(p, start_id) is not None
    failed_any = any(t.outcome == OUTCOME_FAILED and not t.candidate.early for t in p.turns)
    start_early = any(t.candidate.early for t in p.turns if t.candidate.channel_id == start_id)
    tail = ''
    start_off = (moves and start_id is not None and start_outcome in (OUTCOME_PASSED, OUTCOME_RECENT)
                 and p.quality is not None and p.quality.passes(start_id))
    if start_outcome == OUTCOME_FAILED and not remedied and not start_early:
        event_type = PRE_CHECK_FAILED
        tail = ('The recording is in a merged channel, which picks the channel it starts on by '
                'health score when it starts.' if not moves else
                'No other channel carrying the game worked, so the recording stays on it.')
    elif start_outcome == OUTCOME_FAILED and not remedied:
        event_type = PRE_CHECK_SKIPPED
        tail = 'The recording stays on its own channel.' if moves else ''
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
    if any(t.outcome == OUTCOME_FAILED and t.candidate.early for t in p.turns):
        tail = f'{tail} {EARLY_FAILED_WORDS}'.strip()
    return event_type, summary(p, game, plan, next_pass_at, f'{tail} {later}'.strip(), when, setup=setup)


def move_recording(recording_id: int, own_id: int, target: Turn, cfg: dict, p: Pass = None) -> bool:
    """Point a SCHEDULED single-channel recording at `target`'s channel, the first that worked,
    because its own channel `own_id` failed its check - or, with `p` saying so, worked in a format
    the league's recording quality passes over (dev/changelog/1807) - and say so on the recording. True when it
    moved. A conditional UPDATE, as recorder._move_off_full_account's: a start, an edit or a
    cancel that changed the row since the check leaves it as it is now. No seat is taken: the
    start takes one, and moves on again if this account is full then (app/seat_moves.py). A
    channel another account's copy was checked for moves to that copy, the one seen working."""
    from . import db
    from .accounts import normalize_url
    from .database import (Channel, REC_STATUS_SCHEDULED, RECORDING_MOVED_AFTER_CHECK, Recording,
                           add_recording_event)
    from .db_utils import retry_on_locked
    row = target.tested
    ch = db.session.get(Channel, row.channel_id)
    old = db.session.get(Channel, own_id)
    if ch is None or old is None:
        return False
    new_url = normalize_url(ch.stream_url, ch.account, cfg)
    old_label = f'"{old.name}" ({old.account.name if old.account else f"account {old.account_id}"})'
    outcome = p.outcome_of(own_id) if p is not None else OUTCOME_FAILED
    early = p is not None and outcome not in (OUTCOME_PASSED, OUTCOME_RECENT) and any(
        t.candidate.early for t in p.turns if t.candidate.channel_id == own_id)
    off = not early and outcome != OUTCOME_FAILED and p.quality is not None
    if early:
        said = 'failed it' if outcome == OUTCOME_FAILED else 'could not be checked'
        detail = (f'Moved from {old_label} to {_label(row)} before the recording started: {_label(row)}, '
                  f'which carries the same game, passed the check just before it, and {old_label} {said}.')
    elif off:
        got = p.quality.measured_of.get(target.candidate.channel_id)
        where = (f'worked in {p.quality.format_words()}' if got == p.quality.key
                 else 'worked, in a format its check did not measure')
        detail = (f'Moved from {old_label} to {_label(row)} before the recording started: '
                  f"{old_label} measured {_fmt(p.quality.measured_of.get(own_id))}, which the league's "
                  f'recording quality ({p.quality.choice.label}) passes over, and {_label(row)}, '
                  f'which carries the same game, {where}.')
    else:
        detail = (f'Moved from {old_label} to {_label(row)} before the recording started: '
                  f'{old_label} failed its check, and {_label(row)}, which carries the same '
                  f'game, worked.')

    @retry_on_locked()
    def _move_and_commit():
        moved = Recording.query.filter(
            Recording.id == recording_id,
            Recording.status == REC_STATUS_SCHEDULED,
            Recording.channel_id == own_id,
            Recording.group_id.is_(None),
        ).update({Recording.channel_id: ch.id, Recording.url: new_url,
                  # provider-channel-write-ok: the recording's pointer follows its row
                  Recording.provider_channel_id: ch.provider_channel_id},
                 synchronize_session='fetch')
        if not moved:
            db.session.rollback()
            return False
        add_recording_event(recording_id, RECORDING_MOVED_AFTER_CHECK, detail=detail,
                            extra={'from_channel_id': own_id, 'from_account_id': old.account_id,
                                   'to_channel_id': ch.id, 'to_account_id': ch.account_id,
                                   'test_id': target.test_id,
                                   'reason': 'quality' if off else 'passed_before_start' if early else 'failed',
                                   'quality': p.quality.extra() if off else None})
        db.session.commit()
        return True

    return _move_and_commit()


def _hear_again(p: Pass) -> None:
    """Read each candidate's language again: the pass's own checks may have measured it since the
    candidates were listed. Asks nothing with no language wanted."""
    from .audio_language import other_ids, wanted
    if wanted():
        other = other_ids([t.candidate.channel_id for t in p.turns])
        for t in p.turns:
            t.candidate.language = t.candidate.channel_id in other


def _last_resort(t: Turn) -> bool:
    """Whether a person set the channel, or the copy of it that worked, to be tried last."""
    return t.candidate.tried_last or t.tested.tried_last


def move_target(p: Pass, own_id: int) -> Optional[Turn]:
    """The channel a single-channel recording moves to before it starts: the first that worked in
    a format the league's recording quality keeps, when its own channel failed its check in this
    pass or worked in a format that quality passes over (dev/changelog/1807). None otherwise - a
    channel that was only busy or cut off has said nothing about itself.

    For a failed own channel, zero survivors is judged over the channels that worked: when none of
    them is in the format, the first that worked is taken anyway, as a failover's override is. A
    failed channel measures no format, so it would otherwise count as the one survivor and keep the
    recording on a channel that does not work.

    A channel a person set to be tried last is taken only when its own channel failed and no other
    worked, in any format (dev/changelog/2388). One in another language than the wanted one is taken
    only when its own channel failed, after the ones that are not.

    A PPV, event or team channel before its game (Candidate.early) is moved off only for another one
    that passed: the pass puts that one first, and its own failure moves nothing
    (DESIGN-sports-data.md 20.3). That is for a pass just before the start (Pass.last), the one a
    recording trusts such a check from, and also when its own channel could not be checked then."""
    _hear_again(p)
    outcome = p.outcome_of(own_id)
    if outcome not in (None, OUTCOME_PASSED, OUTCOME_RECENT) and any(
            t.candidate.early for t in p.turns if t.candidate.channel_id == own_id):
        if not p.last:
            return None
        return next((t for t in p.working() if t.candidate.early and t.candidate.channel_id != own_id
                     and not _last_resort(t) and not t.candidate.language), None)
    off = outcome in (OUTCOME_PASSED, OUTCOME_RECENT) and p.quality is not None and p.quality.passes(own_id)
    if outcome != OUTCOME_FAILED and not off:
        return None
    others = [t for t in p.working() if t.candidate.channel_id != own_id and not _last_resort(t)
              and not (off and t.candidate.language)]
    others.sort(key=lambda t: t.candidate.language)
    if not others and outcome == OUTCOME_FAILED:
        others = sorted((t for t in p.working_any() if t.candidate.channel_id != own_id),
                        key=lambda t: (_last_resort(t), t.candidate.language))
    return others[0] if others else None


# ---------------------------------------------------------------------------
# A game's last check, and its channel list (dev/changelog/1806, mockup 68)
# ---------------------------------------------------------------------------

# SportsEvent.channel_check is the game's last pass, kept as it goes (dev/changelog/1888):
#   summary       the words of the last pass that was summed up; summary_of is that pass's
#                 started_at, so a pass still running (or one that ended on an error) never
#                 shows the words of the pass before it
#   recording_id  the recording a pass checked for, None for a game nobody's recording
#   manual        a person ran it, not the automatic check or a recording's own
#   auto          the game's automatic health check ran it (app/game_auto_check.py): its words
#                 never move channel_check_at, which is the check before a game's alone, so
#                 ended_at says when it ran (note_auto_pass())
#   running       a pass started and has not finished: with no live run behind it, it was cut
#                 off (ChannelBin stopped while it ran). The walk clears it before it gives the
#                 tester back, on an error too (note_pass_end()), so a finished pass never reads
#                 as cut off while its words are being written
#   ran           False for a check that could not run at all (no turns)
#   error         the error a pass ended on, when it did not end on its own terms
#   on_at         when the check of its PPV, event and team channels while it was on was done with,
#                 whether or not it had any (on_events() asks once a game)
#   started_at / ended_at, plan (how far it goes, in words), total (the most it would check),
#   stop (STOP_*), turns ([{channel_id, account_id, outcome, test_id, covered}], in the order
#   they were taken)
# The functions below are its only writers, and channel_check_at moves only when a pass is
# summed up: the automatic check reads it as "checked since its lead began" (due_events()).

def _check_record(event) -> dict:
    import json
    try:
        found = json.loads(event.channel_check or '{}') if event is not None else {}
    except ValueError:
        found = {}
    return found if isinstance(found, dict) else {}


def _write_record(event_id: int, change, finished: bool = False):
    """Read the game's record, apply `change` to it and write it back, as one unit. `finished`
    also moves channel_check_at. A failure to write is logged, never raised: the record says what
    a check found, and losing a line of it must not stop the check."""
    import json
    import logging
    from sqlalchemy.exc import SQLAlchemyError
    from . import db
    from .database import SportsEvent
    from .db_utils import retry_on_locked

    @retry_on_locked()
    def _write():
        event = db.session.get(SportsEvent, event_id)
        if event is None:
            db.session.rollback()
            return
        record = _check_record(event)
        change(record)
        if finished:
            event.channel_check_at = datetime.utcnow()
        event.channel_check = json.dumps(record)
        db.session.commit()
    try:
        _write()
    except SQLAlchemyError:
        db.session.rollback()
        logging.getLogger(__name__).warning("Could not keep a game's check on event %s", event_id, exc_info=True)


def turn_record(t: Turn) -> dict:
    return {'channel_id': t.candidate.channel_id, 'account_id': t.tested.account_id,
            'outcome': t.outcome, 'test_id': t.test_id, 'covered': bool(t.covered)}


def note_pass_start(event_id: int, manual: bool, recording_id: Optional[int], plan_words: str, total: int,
                    auto: bool = False):
    """A pass of the game's channels has started: its turns are kept from here as each one ends."""
    def change(record):
        record.update({'running': True, 'started_at': iso_or_none(datetime.utcnow()), 'ended_at': None,
                       'manual': bool(manual), 'auto': bool(auto), 'recording_id': recording_id,
                       'plan': plan_words, 'total': total, 'stop': None, 'turns': [], 'ran': True,
                       'error': None})
    _write_record(event_id, change)


def note_turn(event_id: int, turn: Turn):
    """One turn of the running pass has ended."""
    def change(record):
        record.setdefault('turns', []).append(turn_record(turn))
    _write_record(event_id, change)


def note_pass_end(event_id: int, p: Pass, error: Optional[str] = None):
    """The walk is over, by its own stop or on `error`: the pass is no longer running and its
    turns and stop are final. Written by the walk before the tester is given back; its words
    follow in note_event_pass()."""
    def change(record):
        record.update({'running': False, 'ended_at': iso_or_none(datetime.utcnow()), 'stop': p.stop,
                       'turns': [turn_record(t) for t in p.turns], 'error': error})
    _write_record(event_id, change)


def note_on_done(event_id: int):
    """The game has no more to check while it is on: nothing it could check was found."""
    _write_record(event_id, lambda record: record.update({'on_at': iso_or_none(datetime.utcnow())}))


def note_event_pass(event_id: int, words: str, recording_id: Optional[int], manual: bool, p: Pass = None,
                    on: bool = False):
    """Keep the last check of a game's channels on its SportsEvent: when it ended and what it
    found, for the game's channel list and its check page, and for the automatic check, which
    checks a game once. `p` is the pass, whose turns and stop are kept with it. `on` says it was the
    check while the game was on, now done with.

    With no `p` the check could not run, and `words` say why: it has no turns of its own. The one
    exception is a pass that ended on an error the walk already kept (note_pass_end()) and that
    nothing has summed up: `words` are then that pass's, and what it reached stays."""
    def change(record):
        errored = bool(p is None and record.get('error') and not record.get('running')
                       and record.get('summary_of') != record.get('started_at'))
        record.update({'summary': words, 'recording_id': recording_id, 'manual': bool(manual),
                       'auto': False, 'running': False})
        if on:
            record['on_at'] = iso_or_none(datetime.utcnow())
        if p is not None:
            record.update({'stop': p.stop, 'turns': [turn_record(t) for t in p.turns], 'ran': True})
            record['ended_at'] = record.get('ended_at') or iso_or_none(datetime.utcnow())
            record['started_at'] = record.get('started_at') or record['ended_at']
        elif not errored:
            now = iso_or_none(datetime.utcnow())
            record.update({'stop': None, 'turns': [], 'ran': False, 'error': None,
                           'started_at': now, 'ended_at': now})
        record['summary_of'] = record.get('started_at')
    _write_record(event_id, change, finished=True)


def note_auto_pass(event_id: int, words: str, p: Pass):
    """Sum up a pass of the game's automatic health check (app/game_auto_check.py): its words,
    turns and stop, as note_event_pass() keeps a pass's, but channel_check_at stays where it is.
    That time says the check before the game has run (due_events()), and an early pass must never
    stand in for it."""
    def change(record):
        record.update({'summary': words, 'recording_id': None, 'manual': False, 'auto': True,
                       'running': False, 'stop': p.stop, 'turns': [turn_record(t) for t in p.turns],
                       'ran': True})
        record['ended_at'] = record.get('ended_at') or iso_or_none(datetime.utcnow())
        record['started_at'] = record.get('started_at') or record['ended_at']
        record['summary_of'] = record.get('started_at')
    _write_record(event_id, change)


def last_pass(event) -> Optional[dict]:
    """{'at', 'summary', 'recording_id', 'manual', 'auto'} for the game's last finished check, or
    None. An automatic health check's pass is timed by its own end, since it never moves
    channel_check_at."""
    if event is None:
        return None
    found = _check_record(event)
    auto = bool(found.get('auto')) and not found.get('running')
    at = _parse_iso(found.get('ended_at')) if auto else event.channel_check_at
    if at is None:
        return None
    return {'at': at, 'summary': found.get('summary') or '',
            'recording_id': found.get('recording_id'), 'manual': bool(found.get('manual')), 'auto': auto}


def _parse_iso(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


#: What the game's check page says its last pass came to. Every value is named where one is read.
PASS_NEVER = 'never'        # no pass of the game's channels has run
PASS_RUNNING = 'running'    # a pass is running now
PASS_DONE = 'done'          # the last pass finished on its own terms (enough, out of time, ...)
PASS_STOPPED = 'stopped'    # the last pass ended when Stop was pressed
PASS_CUT_OFF = 'cut_off'    # a pass started and never finished: ChannelBin stopped while it ran
PASS_NOT_RUN = 'not_run'    # the last check could not run at all; its words say why
PASS_ERROR = 'error'        # the last pass ended on an error

#: The states by name, for the page's template and script, which compare against these.
PASS_STATES = {'NEVER': PASS_NEVER, 'RUNNING': PASS_RUNNING, 'DONE': PASS_DONE,
               'STOPPED': PASS_STOPPED, 'CUT_OFF': PASS_CUT_OFF, 'NOT_RUN': PASS_NOT_RUN,
               'ERROR': PASS_ERROR}


def pass_view(event, live: bool) -> dict:
    """The game's last pass as its check page shows it. `live`: a check of this game holds the
    tester now (running_pass()). A pass recorded as running with nothing live behind it was cut
    off. A record from before passes kept their turns has none. `summary` is the words of this
    pass only, empty until they are written."""
    record = _check_record(event)
    started = _parse_iso(record.get('started_at'))
    ended = _parse_iso(record.get('ended_at')) or (event.channel_check_at if event is not None else None)
    if live:
        state = PASS_RUNNING
    elif record.get('running'):
        state = PASS_CUT_OFF
    elif event is None or (event.channel_check_at is None and not record):
        state = PASS_NEVER
    elif record.get('error'):
        state = PASS_ERROR
    elif record.get('ran') is False:
        state = PASS_NOT_RUN
    elif record.get('stop') == STOP_STOPPED:
        state = PASS_STOPPED
    else:
        state = PASS_DONE
    # A record written before summary_of existed holds one pass and its words.
    fresh = 'summary_of' not in record or record.get('summary_of') == record.get('started_at')
    return {'state': state, 'turns': record.get('turns') or [], 'stop': record.get('stop'),
            'started_at': started, 'ended_at': None if state in (PASS_RUNNING, PASS_CUT_OFF) else ended,
            'manual': bool(record.get('manual')), 'auto': bool(record.get('auto')),
            'recording_id': record.get('recording_id'),
            'plan': record.get('plan') or '', 'total': record.get('total') or 0,
            'summary': (record.get('summary') or '') if fresh and state != PASS_RUNNING else '',
            'error': record.get('error') or ''}


#: pass_counts()' word for a turn's outcome, best first: a stream reached on several accounts is
#: counted once, under the best of its copies' outcomes.
_COUNT_OF = {OUTCOME_PASSED: 'worked', OUTCOME_RECENT: 'worked', OUTCOME_FAILED: 'failed',
             OUTCOME_REFUSED: 'skipped', OUTCOME_CANCELLED: 'cut_off'}
_COUNT_RANK = ('worked', 'failed', 'skipped', 'cut_off')


def pass_counts(turns, streams=None) -> dict:
    """The check page's bar over a pass's turns: what worked (a check that played, a pass within
    RECENT_PASS, another copy's answer that it worked), what failed, what was skipped for want of
    a connection, what was cut off; how many it reached and how many connections it opened. Every
    outcome named. `streams` ({channel id: stream key}, duplicate_streams.stream_keys()) counts a
    channel several accounts carry once, under its copies' best outcome, as the page's rows do
    (dev/changelog/2189); a turn of a channel it does not name is a stream of its own."""
    out = {'worked': 0, 'failed': 0, 'skipped': 0, 'cut_off': 0, 'reached': 0, 'checks': 0}
    best = {}
    for i, t in enumerate(turns):
        outcome = t.get('outcome')
        if outcome not in _COUNT_OF:
            raise ValueError(f'a turn outcome pass_counts() does not name: {outcome!r}')
        word = _COUNT_OF[outcome]
        key = (streams or {}).get(t.get('channel_id'), ('turn', i))
        if key not in best or _COUNT_RANK.index(word) < _COUNT_RANK.index(best[key]):
            best[key] = word
        if not t.get('covered') and outcome in (OUTCOME_PASSED, OUTCOME_FAILED, OUTCOME_CANCELLED):
            out['checks'] += 1
    for word in best.values():
        out[word] += 1
    out['reached'] = len(best)
    return out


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


def channel_list(event, cfg: dict, now: datetime, rec=None, one: str = 'game') -> dict:
    """What a game's channel list shows (the dialog behind Channel it would use, and the
    recording page's card): the game's channels in the order a recording starts on them and moves
    along them - for `rec`, its own order (game_failover_channels(), its channel first), else the
    game's (event_walk(), as of its start once no listing is on now) - each with its account, its
    group, its health score, its latest health check and why a check would leave it out. Two
    searches at most and a fixed handful of queries, whatever the count.

    Each channel carries `passed`, {side: why} for a side that passes it over: the league's
    recording or IPTV output quality, or its channel group's own format setting
    (game_quality, dev/changelog/1807); `quality` is each side's choice in a sentence."""
    from .channel_groups import effective_score
    from .database import Account, Channel, ChannelGroup, ChannelGroupMember
    from .recorder import game_failover_channels
    from .test_lookup import latest_tests_by_channel
    walk = None
    if rec is not None:
        found = game_failover_channels(rec, now=now, cfg=cfg)
        channels = _first(found.channels, rec.channel_id if rec.group_id is None else None)
        rows = _screen(channels, rec.start_time, now, cfg, found, alone=rec.channel_id if rec.group_id is None else None)
    else:
        walk = event_walk(event, cfg, now)
        found = walk.found
        rows = _screen(found.channels, now, now, cfg, found)
    ids = [r.channel.id for r in rows]
    accounts = {a.id: a for a in Account.query.filter(
        Account.id.in_({r.channel.account_id for r in rows if r.channel.account_id is not None}))} if rows else {}
    groups = {}
    if ids:
        from .channel_groups import memberships_of_channels_q
        for cid, gid, name in (memberships_of_channels_q(ChannelGroupMember.group_id, ChannelGroup.name)
                               .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
                               .filter(Channel.id.in_(ids))
                               .order_by(ChannelGroupMember.group_id)):
            groups.setdefault(cid, (gid, name))
    latest = latest_tests_by_channel(ids)
    verdicts = _list_verdicts(event if rec is None else found.event, [r.channel for r in rows], latest,
                              {'record': frozenset(), 'output': found.group_ids}, cfg, found.like)
    out = []
    for r in rows:
        c = r.channel
        a = accounts.get(c.account_id)
        g = groups.get(c.id)
        out.append({
            'id': c.id, 'name': c.name, 'category': c.category_name or '', 'stream': row_key(c),
            'url': f'/channels/{c.id}',
            'account': ({'id': a.id, 'name': a.name, 'color': a.color, 'url': f'/accounts/{a.id}'}
                        if a is not None else None),
            'group': {'id': g[0], 'name': g[1], 'url': f'/channel-groups/{g[0]}'} if g else None,
            'health': None if c.health_score is None else round(effective_score(c)),
            'latest': _test_json(latest.get(c.id)), 'out': r.out,
            'own': rec is not None and c.id == rec.channel_id,
            'passed': _passed_words(c.id, verdicts, found.group_passed),
            # Why it is on the list and in its place (dev/changelog/2187).
            'why': found.why.get(c.id, ''),
        })
    return {'game': found.game, 'channels': out,
            'note': ((start_note(one) if walk.at_start else walk_note(found, event, now, one))
                     if rec is None and out else ''),
            'quality': {side: {'choice': v.choice.quality, 'label': v.choice.label, 'words': v.words(),
                               'format': v.format_words()}
                        for side, v in verdicts.items()}}


@dataclass
class Summary:
    """What a game's channels come to at a glance (a league's page and the Sports page,
    dev/changelog/1838): over the provider streams carrying it (sports_match.carrying_channels()
    folded by duplicate_streams.stream_keys(), the count the page leads with, dev/changelog/1879),
    each copy's latest health check, the same check its row in the channel list shows. A stream
    `works` when any copy's latest check finished COMPLETED - a copy failing can be its account or
    its host, not the stream - and `failed` when it has a finished check and none worked;
    `unchecked` have no finished result on any copy (never checked, a check running now, or one
    stopped before it finished), so the three always add up to `carrying`. `quality` is the
    league's recording quality over the copies (game_quality.Verdict), `at` how many streams that
    work have a working copy that measured the format it lands on, `best` the largest picture
    among the copies that work, and `health` the best health score among them. `at_start` says
    nothing carries the game now and the streams are those that carried it at its start
    (sports_match.carried_at_start()), the channels a check of it then reaches (event_walk(),
    dev/changelog/1899); `carrying` counts those. `streams` are the streams carrying it;
    `working` the streams with a working copy the league's recording quality does not pass over
    (game_check.Pass.working()'s reading) and `working_accounts` the accounts those checks ran
    on, not every account that carries the stream (as Pass.working_accounts() counts them),
    which a game's automatic health check counts toward what it is set to find
    (app/game_auto_check.py)."""
    carrying: int
    works: int
    failed: int
    newest: Optional[datetime]
    quality: object
    at: int = 0
    best: Optional[tuple] = None
    health: Optional[int] = None
    at_start: bool = False
    streams: frozenset = frozenset()
    working: frozenset = frozenset()
    working_accounts: frozenset = frozenset()

    @property
    def checked(self) -> int:
        return self.works + self.failed

    @property
    def unchecked(self) -> int:
        return self.carrying - self.checked


def summaries(events, cfg: dict, now: datetime) -> dict:
    """{event id: Summary} for every game in `events` that channels carry, read for all of them
    together: the carrying channels, the channels, their latest tests and their leagues in one
    query each, and the bitrate window once when a league's recording quality ranks on bitrate.
    The quality is judged per game in memory, as the channel list judges it (_list_verdicts()).
    A game that started and that nothing carries now is summed over the channels that carried it
    at its start (Summary.at_start), one more query for every such game together."""
    from . import db
    from .channel_groups import effective_score, format_key
    from .database import TEST_STATUS_COMPLETED, TEST_STATUS_FAILED, Channel, ChannelTest, SportsLeague
    from .game_quality import _BITRATE_QUALITIES, Choice, judge, load_window
    from .test_lookup import latest_tests_by_channel, no_picture
    from .duplicate_streams import own_key, stream_key
    from .sports_match import carried_at_start, carrying_channels
    from .sports_times import SIDE_RECORD, Rules
    events = [e for e in events if e is not None]
    carried = carrying_channels([e.id for e in events], now)
    over = [e.id for e in events if e.id not in carried and (began := e.guide_start or e.start_at) is not None
            and began < now]
    at_start = carried_at_start(over)
    carried.update(at_start)
    ids = sorted(set().union(*carried.values())) if carried else []
    if not ids:
        return {}
    # Only the columns read here and by judge(): a busy Sunday is thousands of channels, and whole
    # rows of them and their tests were most of what this cost (dev/changelog/2391).
    channels = {c.id: c for c in db.session.query(
        Channel.id, Channel.account_id, Channel.health_score, Channel.manual_health_adjustment,
        stream_key().label('stream')).filter(Channel.id.in_(ids))}
    stream_of = {c.id: c.stream for c in channels.values()}
    latest = latest_tests_by_channel(ids, columns=(
        ChannelTest.channel_id, ChannelTest.status, ChannelTest.error_detail,
        ChannelTest.resolution, ChannelTest.fps,
        ChannelTest.bitrate_kbps, ChannelTest.bits_per_pixel_frame, ChannelTest.test_started_at,
        ChannelTest.test_ended_at, ChannelTest.audio_codec, ChannelTest.video_codec, ChannelTest.audio_language,
        ChannelTest.extra_tracks))
    tsdb = dict(db.session.query(SportsLeague.id, SportsLeague.tsdb_id)
                .filter(SportsLeague.id.in_({e.league_id for e in events})))
    rules = Rules(cfg)
    choices = {}
    for e in events:
        rule = rules.of(tsdb.get(e.league_id))
        choices[e.id] = Choice(SIDE_RECORD, rule.quality(SIDE_RECORD), rule.quality_format(SIDE_RECORD))
    # One window serves every league that ranks on bitrate: it is the same recency window over
    # the same channels, whichever of the two strategies asks. A league that does not rank on
    # bitrate is judged without it, as its game's own page judges it (load_tests()), so a
    # game's summary does not depend on which other leagues' games were asked for beside it.
    window = next((w for w in (load_window(ids, c, cfg) for c in choices.values()) if w is not None), None)

    from .channel_likeness import like_marked
    like = like_marked(carried, cfg)

    def streams(pairs):
        return {stream_of.get(c.id, own_key(c.id)) for c, _t in pairs}
    out = {}
    for e in events:
        mine = [channels[cid] for cid in sorted(carried.get(e.id, ())) if cid in channels]
        if not mine:
            continue
        done = [(c, t) for c in mine if (t := latest.get(c.id)) is not None and t.test_ended_at is not None
                and t.status in (TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)]
        works = [(c, t) for c, t in done if t.status == TEST_STATUS_COMPLETED and not no_picture(t)]
        verdict = judge(choices[e.id], mine, latest,
                        window_by_channel=window if choices[e.id].quality in _BITRATE_QUALITIES else None,
                        held=like.get(e.id, frozenset()))
        keys = [k for _c, t in works if (k := format_key(t)) is not None]
        scores = [round(effective_score(c)) for c, _t in works if c.health_score is not None]
        working, checked = streams(works), streams(done)
        at_format = streams((c, t) for c, t in works
                            if verdict.key is not None and format_key(t) == verdict.key)
        passed_over = verdict.passed_ids
        kept = [(c, t) for c, t in works if c.id not in passed_over]
        carrying = frozenset(stream_of.get(c.id, own_key(c.id)) for c in mine)
        # `mine` has every account's row of each stream, all reading the stream's one latest
        # check. A check on a row that cannot be used for this game counts for no account.
        account_of = {c.id: c.account_id for c in mine}
        out[e.id] = Summary(
            carrying=len(carrying), works=len(working),
            failed=len(checked - working),
            newest=max((t.test_ended_at for _c, t in done), default=None), quality=verdict,
            at=len(at_format), best=max(keys, key=_picture, default=None), health=max(scores, default=None),
            at_start=e.id in at_start, streams=carrying, working=frozenset(streams(kept)),
            working_accounts=frozenset(account_of[t.channel_id] for _c, t in kept
                                       if t.channel_id in account_of))
    return out


def _picture(key) -> tuple:
    """A format key's place in "the largest picture": its pixel count, then its frame rate."""
    res, fps = key
    w, _x, h = res.partition('x')
    try:
        return int(w) * int(h), fps
    except ValueError:
        return 0, fps


def _list_verdicts(event, channels, latest, group_ids, cfg, like=frozenset()) -> dict:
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
                          load_window([c.id for c in channels], choice, cfg), held=like)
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
        why = (f'The merged channel "{name}" records and plays at {format_label(key)} (its own format setting)'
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


def planned_checks(events, cfg: dict) -> list:
    """[(event, when the first recording of it starts or None)] for those of `events` whose
    channels ChannelBin checks on its own before the start: checks before a game are on, the game
    is not called off or dropped by its sources (sports_times.not_checked_why()), it is followed or
    has a scheduled or running recording, and its league's check_games answer selects it. A
    recorded one's check is its recording's own (channel_tester.run_game_check()); the rest are the
    sweep's (due_events()). A recording of a replay makes no such check
    (sports_match.recording_live_game()), so it does not make a game a recorded one. A fixed
    handful of queries."""
    from sqlalchemy import func
    from . import db
    from .database import (REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED, Recording,
                           SPORTS_AIRING_REPLAY, RecordingSports, SportsLeague)
    from .sports_feed import follow_scope
    from .sports_times import Rules, not_checked_why
    events = [e for e in events if not_checked_why(e) is None]
    if not events or not settings(cfg)['enabled']:
        return []
    recorded = dict(db.session.query(RecordingSports.tsdb_event_id, func.min(Recording.start_time))
                    .join(Recording, Recording.id == RecordingSports.recording_id)
                    .filter(RecordingSports.removed_at.is_(None), RecordingSports.airing != SPORTS_AIRING_REPLAY,
                            Recording.status.in_((REC_STATUS_SCHEDULED, REC_STATUS_IN_PROGRESS)),
                            RecordingSports.tsdb_event_id.in_({e.tsdb_id for e in events}))
                    .group_by(RecordingSports.tsdb_event_id).all())
    scope = follow_scope()
    events = [e for e in events if e.tsdb_id in recorded or (e.league_id in scope and (
        scope[e.league_id][0] or e.home_team_id in scope[e.league_id][1]
        or e.away_team_id in scope[e.league_id][1]))]
    if not events:
        return []
    rules = Rules(cfg)
    leagues = {lg.id: lg.tsdb_id for lg in SportsLeague.query.filter(
        SportsLeague.id.in_({e.league_id for e in events}))}
    shown = on_output_ids(events, cfg)
    return [(e, recorded.get(e.tsdb_id)) for e in events
            if selects(rules.of(leagues.get(e.league_id)).check_games,
                       recorded=e.tsdb_id in recorded, on_output=e.id in shown)]


def due_events(cfg: dict, now: datetime) -> list:
    """The games whose channels the automatic check should look at now, soonest first: followed
    (a person's or a rule's follow, a team follow narrowing it), starting within
    channel_testing.game_check.lead_minutes and more than SWEEP_TOO_LATE away, not called off or dropped
    by its sources (sports_times.not_checked_why()), not
    checked since its lead began, with no scheduled or running recording of it live (a recorded
    game is its recording's own check, run_game_check), and selected by its league's check_games answer as a
    game nobody records. Empty when checks before a game are off. A fixed handful of queries."""
    from sqlalchemy import or_
    from .database import SportsEvent
    opts = settings(cfg)
    if not opts['enabled']:
        return []
    lead = timedelta(minutes=int(opts['lead_minutes']))
    lo, hi = now + SWEEP_TOO_LATE, now + lead
    events = SportsEvent.query.filter(
        or_(SportsEvent.guide_start.between(lo, hi),
            SportsEvent.guide_start.is_(None) & SportsEvent.start_at.between(lo, hi))).all()
    events = [e for e in events if (s := game_start(e)) is not None and lo <= s <= hi
              and (e.channel_check_at is None or e.channel_check_at < s - lead)]
    out = [e for e, recorded in planned_checks(events, cfg) if recorded is None]
    return sorted(out, key=game_start)


def on_candidates(event, cfg: dict, now: datetime, judged: bool = False) -> CandidateList:
    """The channels the check while `event` is on takes: the PPV, event and team channels among the
    game's, in its order (event_candidates()), less one a recording is on now."""
    from . import db
    from .database import REC_STATUS_IN_PROGRESS, Recording
    recording = {cid for (cid,) in db.session.query(Recording.channel_id).filter(
        Recording.status == REC_STATUS_IN_PROGRESS, Recording.channel_id.isnot(None))}
    return only(event_candidates(event, cfg, now, exclude_ids=frozenset(recording), judged=judged), lambda c: c.event)


def _on_done(event) -> bool:
    """Whether the check while the game is on is done with, for the start it has now."""
    at = _parse_iso(_check_record(event).get('on_at'))
    return at is not None and at >= event.start_at


def on_events(cfg: dict, now: datetime) -> list:
    """The games whose PPV, event and team channels are to be checked now, soonest started first
    (DESIGN-sports-data.md 20.3): started between event_channels.CHECK_AFTER_START and CHECK_UNTIL
    ago, recorded or not, among the ones the check before a game takes (planned_checks()), once
    each. By the start a check is counted by (event_channels.outside_game()). Empty when games are
    not taken from these channels. A fixed handful of queries."""
    from .database import SportsEvent
    if not settings(cfg)['enabled'] or not event_channels.used_for_sports(cfg):
        return []
    events = SportsEvent.query.filter(
        SportsEvent.start_at > now - event_channels.CHECK_UNTIL,
        SportsEvent.start_at <= now - event_channels.CHECK_AFTER_START).all()
    out = [e for e, _recorded in planned_checks([e for e in events if not _on_done(e)], cfg)]
    return sorted(out, key=lambda e: e.start_at)


def on_checks_ahead(events, cfg: dict, now: datetime) -> dict:
    """{event id: when its PPV, event and team channels are checked} for those of `events` whose
    check while they are on is still to come, for a page: planned, not done with, and carried by such
    a channel. A fixed handful of queries."""
    from . import db
    from .database import SPORTS_MATCH_KIND_TEAM_CHANNEL, Channel, SportsMatch
    from .db_utils import chunked
    events = [e for e in events if e.start_at is not None and now < e.start_at + event_channels.CHECK_UNTIL
              and not _on_done(e)]
    if not events or not event_channels.used_for_sports(cfg):
        return {}
    planned, carried = [e for e, _recorded in planned_checks(events, cfg)], set()
    for chunk in chunked(sorted(e.id for e in planned), 500):
        carried.update(i for (i,) in db.session.query(SportsMatch.event_id).join(
            Channel, Channel.provider_channel_id == SportsMatch.provider_channel_id).filter(
            SportsMatch.event_id.in_(chunk), SportsMatch.gone_since.is_(None), SportsMatch.rejected_at.is_(None),
            SportsMatch.kind != SPORTS_MATCH_KIND_TEAM_CHANNEL,
            db.func.is_event_category(Channel.category_name)).distinct())
    return {e.id: e.start_at + event_channels.CHECK_AFTER_START for e in planned if e.id in carried}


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
        return (f'Checks before a {one} are off in Settings, under Health checks, so nothing checks '
                f'these channels on its own. Run a health check to check them now.')
    from .sports_times import not_checked_why
    off = not_checked_why(event)
    if off is not None:
        return (f'Nothing checks these channels on its own: {off}. Run a health check to check them now.')
    rule = rule_for(event, cfg)
    if rule == CHECK_OFF:
        return f'Its league {check_phrase(rule, one, many)} before they start. Run a health check to check them now.'
    recorded = bool(held_recording_ids(event))
    on_output = event.id in on_output_ids([event], cfg)
    if not selects(rule, recorded, on_output):
        return (f'Nothing checks these channels on its own: its league {check_phrase(rule, one, many)}, and '
                f'this {one} is not one of them. Run a health check to check them now.')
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
    on = (f' A PPV, event or team channel among them is checked once the {one} is on instead, when a check of it counts'
          f'{", and just before a recording of it starts" if recorded else ""}.'
          if event_channels.used_for_sports(cfg) else '')
    return (f'ChannelBin checks these channels on its own {length_words(lead)} before the {one} '
            f'starts{at}: its league {check_phrase(rule, one, many)}{why}.{on}')


def running_pass(event_id: int, recording_ids) -> Optional[dict]:
    """{'channel_ids', 'tests', 'done', 'total'} while a check of this game's channels holds the tester -
    a game check of it, or a recording's own check of one of `recording_ids` - else None. The channels are the
    ones being tested at this moment, one per account; `tests` has each one's stream and account
    too, since the row under test can be another account's copy of a listed channel."""
    from .channel_tester import get_status, testing_channel_ids
    s = get_status()
    if not s['is_running'] or not runs_this_game(s['run_kind'], s.get('game_check_event_id'),
                                                 s.get('pre_check_recording_id'), event_id, recording_ids):
        return None
    return {'channel_ids': sorted(testing_channel_ids(s)),
            'tests': [{'channel_id': t['channel_id'], 'stream': t['stream'], 'account': t['account_name']}
                      for t in s['tests']],
            'done': s.get('completed_channels') or 0,
            'total': s.get('total_channels') or 0}


def runs_this_game(run_kind: str, run_event_id, run_recording_id, event_id: int, recording_ids) -> bool:
    """Whether a tester run is a check of this game's channels: a game check of it, or a
    recording's own check of one of `recording_ids` (its scheduled or running recordings). The one
    answer running_pass() and the check page's Stop read, so Stop stops what the page shows
    running. Pure, so it can be asked under the tester's lock (channel_tester.request_stop_if())."""
    if run_kind == 'game_check':
        return run_event_id == event_id
    if run_kind == 'pre_check':
        return run_recording_id in set(recording_ids)
    if run_kind in ('job', 'one_off', 'stream_check'):
        return False
    raise ValueError(f'a tester run kind runs_this_game() does not name: {run_kind!r}')
