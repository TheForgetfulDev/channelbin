"""Which time a game goes by when TheSportsDB and the guide list it at different times
(dev/docs/DESIGN-sports-data.md §16, dev/changelog/1630).

The answer is a person's, per league with a default for every league, and this module is its only
reader and writer. Three answers, every one named wherever it is read:

  GO_TSDB   a listing of the game near its start starts at TheSportsDB's time; its end moves by the
            same amount and never comes earlier than listed. A block of a game between two teams
            that only opened early for the pregame keeps its own end (FULL_AIRING).
  GO_GUIDE  every listing is as listed.
  GO_BOTH   from the earlier start to the later end, in one window when the two starts are within the
            limit or the two windows touch, else the listing and TheSportsDB's time as two windows.

Under GO_TSDB and GO_BOTH a game further off than the wait goes by the listing, because TheSportsDB
often adds a game before it knows the time. A replay (a listing more than OFF_LIMIT from the guide's
time for the game) never moves, and each listing moves by its own gap to TheSportsDB's start, not the
game's: on Nov 18 Texans at Colts was listed at 7:00 PM on 57 channels and at 8:00 PM on 4, with
TheSportsDB at 8:15 PM, and a whole-game shift would have put the 8:00 listings at 9:15.

Read by every automated surface: the sports channels on the output feed
(sports_match.listing_windows/airing_now), a league page's Record (sports_view.record_offer) and an
event-channel pick (auto_rules_sports.event_pick), where the wait holds only while the guide lists the
game (dev/changelog/1660). A recording made from the TV Guide or by hand keeps the times it was given.

The same per-league answers hold which of a league's games get their channels checked before they
start (`check_games`, dev/changelog/1806): the checking is app/game_check.py's, and this is only
where the choice is kept, beside the game-time answers on the same card. So are the quality a game
is recorded at and played at on the IPTV output (`record_quality`/`record_format`,
`output_quality`/`output_format`, dev/changelog/1807), which app/game_quality.py applies. And a
league's own health check profile and how far its check goes (`check_profile`, `check_plan`,
dev/changelog/1840): league answers only, since their default is Settings'
channel_testing.game_check, read by game_check.league_plan(). And the league's automatic health
check and each team's own (`auto_check`, `team_checks`, app/game_auto_check.py), league answers
with no default at all: nothing set is off.

Stored in config.yaml under sports_data.game_times: `go_by`, `cover_both_minutes`, `wait_hours` and
`check_games`, the two quality answers and their formats for the default, and `leagues`, keyed by TheSportsDB's league id, holding only the answers a league
changed. Written only through set_default(), set_league(), set_auto_check(), forget_profile_in() and
forget_league(), each under config_write_lock across its whole read-modify-write.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import config_default, config_write_lock, load_config, load_for_edit, save_config, set_nested
from .sports_data import event_shape_is_matchup
# AGREE: starts this close are the same start. OFF_LIMIT: a listing further than this from the guide's
# time for the game is another airing of it, a replay or a re-air, and never moves.
# WINDOW: the matcher's reach around TheSportsDB's start; a gap past it is no listing of this game.
from .sports_match import AGREE, MAX_DELAY, OFF_LIMIT, WINDOW, kept_start

GO_TSDB = 'tsdb'
GO_GUIDE = 'guide'
GO_BOTH = 'both'
GO_BY = (GO_TSDB, GO_GUIDE, GO_BOTH)
GO_BY_LABELS = {GO_TSDB: 'TheSportsDB', GO_GUIDE: 'Your guide', GO_BOTH: 'Cover both'}
#: The answers by name, for a template to compare against rather than a re-typed word.
GO = {'TSDB': GO_TSDB, 'GUIDE': GO_GUIDE, 'BOTH': GO_BOTH}

#: The largest numbers a person may save. A gap past the matcher's 13-hour window is no game's, and a
#: wait past the schedule's horizon waits for nothing.
MAX_COVER_BOTH_MINUTES = 13 * 60
MAX_WAIT_HOURS = 30 * 24

#: Which of a league's games get their channels checked before they start (game_check.selects()).
CHECK_ALL = 'all'
CHECK_RECORDED = 'recorded'
CHECK_RECORDED_OUTPUT = 'recorded_output'
CHECK_OUTPUT = 'output'
CHECK_OFF = 'off'
CHECK_GAMES = (CHECK_ALL, CHECK_RECORDED, CHECK_RECORDED_OUTPUT, CHECK_OUTPUT, CHECK_OFF)
#: The answers by name, for a template to compare against rather than a re-typed word.
CHECK = {'ALL': CHECK_ALL, 'RECORDED': CHECK_RECORDED, 'RECORDED_OUTPUT': CHECK_RECORDED_OUTPUT,
         'OUTPUT': CHECK_OUTPUT, 'OFF': CHECK_OFF}


def check_labels(one: str = 'game', many: str = 'games') -> dict:
    """The answers as a league page's choices, in the league's own word (game, match, race)."""
    return {CHECK_ALL: f'Every {one}', CHECK_RECORDED: f'Recorded {many}',
            CHECK_RECORDED_OUTPUT: f'Recorded {many} and {many} on the IPTV output',
            CHECK_OUTPUT: f'{many.capitalize()} on the IPTV output', CHECK_OFF: "Don't check"}


def check_phrase(rule: str, one: str = 'game', many: str = 'games') -> str:
    """An answer inside a sentence about a league ("NFL (checks recorded games)")."""
    return {CHECK_ALL: f'checks every {one}', CHECK_RECORDED: f'checks recorded {many}',
            CHECK_RECORDED_OUTPUT: f'checks recorded {many} and {many} on the IPTV output',
            CHECK_OUTPUT: f'checks {many} on the IPTV output', CHECK_OFF: f'checks no {many}'}[rule]

#: The quality a game is recorded at, or played at on the IPTV output (app/game_quality.py): no
#: format preference, one of a channel group's four format strategies (channel_groups.FORMAT_STRATEGIES,
#: the same words), or one format a person chose (`*_format`).
QUALITY_HEALTHIEST = 'healthiest'
QUALITY_HIGHEST_RESOLUTION = 'highest_resolution'
QUALITY_HIGHEST_BITRATE = 'highest_bitrate'
QUALITY_MOST_CHANNELS = 'most_channels'
QUALITY_BALANCED = 'balanced'
QUALITY_FORMAT = 'format'
QUALITIES = (QUALITY_HEALTHIEST, QUALITY_HIGHEST_RESOLUTION, QUALITY_HIGHEST_BITRATE, QUALITY_MOST_CHANNELS,
             QUALITY_BALANCED, QUALITY_FORMAT)
QUALITY_LABELS = {QUALITY_HEALTHIEST: 'Healthiest channel', QUALITY_HIGHEST_RESOLUTION: 'Highest resolution',
                  QUALITY_HIGHEST_BITRATE: 'Highest bitrate', QUALITY_MOST_CHANNELS: 'Most channels',
                  QUALITY_BALANCED: 'Balanced', QUALITY_FORMAT: 'A format you choose'}
#: The answers by name, for a template to compare against rather than a re-typed word.
QUALITY = {'HEALTHIEST': QUALITY_HEALTHIEST, 'HIGHEST_RESOLUTION': QUALITY_HIGHEST_RESOLUTION,
           'HIGHEST_BITRATE': QUALITY_HIGHEST_BITRATE, 'MOST_CHANNELS': QUALITY_MOST_CHANNELS,
           'BALANCED': QUALITY_BALANCED, 'FORMAT': QUALITY_FORMAT}
#: The two sides a quality answer is for.
SIDE_RECORD = 'record'
SIDE_OUTPUT = 'output'
SIDES = (SIDE_RECORD, SIDE_OUTPUT)


def format_text(key) -> str:
    """A format key (channel_groups.format_key: resolution, rounded fps) as config.yaml stores it,
    "1920x1080@60"."""
    return f'{key[0]}@{key[1]}'


def parse_format(text):
    """config.yaml's "1920x1080@60" as a format key, or None when it is not one."""
    if not isinstance(text, str) or '@' not in text:
        return None
    res, _, fps = text.partition('@')
    w, x, h = res.partition('x')
    if not (x and w.isdecimal() and h.isdecimal() and fps.isdecimal() and int(fps) > 0):
        return None
    return (res, int(fps))


_PATH = 'sports_data.game_times'
_FIELDS = ('go_by', 'cover_both_minutes', 'wait_hours', 'check_games', 'record_quality', 'record_format',
           'output_quality', 'output_format')
#: A league's answers with no default here: the default is Settings' channel_testing.game_check
#: (dev/changelog/1840). `check_profile` is a HealthCheckProfile id or game_check.PROFILE_GLOBAL;
#: `check_plan` is {rule, count, accounts, max_checks} (game_check.plan_numbers()).
_LEAGUE_FIELDS = ('check_profile', 'check_plan')
#: A league's automatic health check (game_auto_check.clean_answer()'s shape, absent = off) and its
#: teams' own answers ({team TheSportsDB id: an answer or game_auto_check.OFF}). Written only by
#: set_auto_check(), never through set_league().
_AUTO_FIELDS = ('auto_check', 'team_checks')


@dataclass(frozen=True)
class Rule:
    """What one league goes by, with the default filled in where it changed nothing."""
    go_by: str
    cover_both_minutes: int
    wait_hours: int
    check_games: str = CHECK_RECORDED
    record_quality: str = QUALITY_HEALTHIEST
    record_format: object = None              # a format key under QUALITY_FORMAT, else None
    output_quality: str = QUALITY_HEALTHIEST
    output_format: object = None
    check_profile: object = None              # the league's own profile choice, else None
    check_plan: object = None                 # the league's own plan numbers, else None
    auto_check: object = None                 # the league's automatic health check, None = off
    team_checks: dict = field(default_factory=dict)  # {team TheSportsDB id (int): answer or OFF}
    own: dict = field(default_factory=dict)   # the league's own answers, only those it changed

    @property
    def limit(self) -> timedelta:
        return timedelta(minutes=self.cover_both_minutes)

    @property
    def wait(self) -> timedelta:
        return timedelta(hours=self.wait_hours)

    @property
    def uses_default(self) -> bool:
        return 'go_by' not in self.own

    @property
    def checks_by_default(self) -> bool:
        return 'check_games' not in self.own

    def quality(self, side: str) -> str:
        """The quality answer for `side` (SIDE_RECORD or SIDE_OUTPUT)."""
        return {SIDE_RECORD: self.record_quality, SIDE_OUTPUT: self.output_quality}[side]

    def quality_format(self, side: str):
        """The format key chosen for `side` under QUALITY_FORMAT, else None."""
        return {SIDE_RECORD: self.record_format, SIDE_OUTPUT: self.output_format}[side]

    def quality_by_default(self, side: str) -> bool:
        return f'{side}_quality' not in self.own


def _section(cfg: dict) -> dict:
    return (cfg.get('sports_data') or {}).get('game_times') or {}


def _clean(raw: dict) -> dict:
    """The answers in `raw` that are valid, dropping any other: a hand-edited config.yaml with a
    typo falls back to the default for that answer rather than failing every sports surface."""
    out = {}
    if raw.get('go_by') in GO_BY:
        out['go_by'] = raw['go_by']
    if raw.get('check_games') in CHECK_GAMES:
        out['check_games'] = raw['check_games']
    for side in SIDES:
        if raw.get(f'{side}_quality') in QUALITIES:
            out[f'{side}_quality'] = raw[f'{side}_quality']
        if parse_format(raw.get(f'{side}_format')) is not None:
            out[f'{side}_format'] = raw[f'{side}_format']
    for key, top in (('cover_both_minutes', MAX_COVER_BOTH_MINUTES), ('wait_hours', MAX_WAIT_HOURS)):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= top:
            out[key] = value
    if _profile_problem(raw.get('check_profile')) == '':
        out['check_profile'] = raw['check_profile']
    if isinstance(raw.get('check_plan'), dict):
        from .game_check import plan_numbers
        numbers, _why = plan_numbers(raw['check_plan'])
        if numbers is not None:
            out['check_plan'] = numbers
    from .game_auto_check import OFF, clean_answer
    answer, _why = clean_answer(raw.get('auto_check'))
    if answer is not None:
        out['auto_check'] = answer
    teams = {}
    for team, value in (raw.get('team_checks') or {}).items() if isinstance(raw.get('team_checks'), dict) else ():
        if not str(team).isdecimal() or int(team) < 1:
            continue
        answer, _why = clean_answer(value) if value != OFF else (OFF, '')
        if answer is not None:
            teams[int(team)] = answer
    if teams:
        out['team_checks'] = teams
    return out


def _profile_problem(value) -> str:
    """Why `value` is no profile choice, or ''. Whether the profile still exists is the route's
    question (and game_check.league_plan()'s, which falls back and says so)."""
    from .game_check import PROFILE_GLOBAL
    if value == PROFILE_GLOBAL or (isinstance(value, int) and not isinstance(value, bool) and value >= 1):
        return ''
    return 'Choose a health check profile from the list.'


class Rules:
    """Every league's rule from one config read. Build one per request or per pass and ask it per
    row: it never reads the config again."""

    def __init__(self, cfg: dict = None):
        section = _section(cfg if cfg is not None else load_config())
        base = {k: config_default(f'{_PATH}.{k}') for k in _FIELDS}
        self.default = _rule({**base, **_clean(section)}, {})
        # YAML reads an unquoted 4387 as an int, and the writer stores '4387': keyed by the string.
        self._own = {str(k): _clean(v) for k, v in (section.get('leagues') or {}).items() if isinstance(v, dict)}

    def of(self, league_tsdb_id) -> Rule:
        own = self._own.get(str(league_tsdb_id)) or {}
        d = self.default
        values = {k: own.get(k, getattr(d, k)) for k in ('go_by', 'cover_both_minutes', 'wait_hours', 'check_games')}
        values.update({k: own.get(k) for k in _LEAGUE_FIELDS})
        values.update({'auto_check': own.get('auto_check'), 'team_checks': dict(own.get('team_checks') or {})})
        for side in SIDES:
            # A quality and its format go together: a league that chose its own quality chose its
            # own format with it, and one on the default follows the default's format too.
            if f'{side}_quality' in own:
                values[f'{side}_quality'] = own[f'{side}_quality']
                values[f'{side}_format'] = own.get(f'{side}_format')
            else:
                values[f'{side}_quality'] = d.quality(side)
                values[f'{side}_format'] = format_text(d.quality_format(side)) if d.quality_format(side) else None
        return _rule(values, own)

    def overrides(self) -> dict:
        """{TheSportsDB league id (str): its own answers}, only leagues that changed one."""
        return {k: dict(v) for k, v in self._own.items() if v}


def _rule(values: dict, own: dict) -> Rule:
    """A Rule from stored answers, the formats parsed into keys and dropped where the quality is not
    QUALITY_FORMAT (a format left behind by an earlier choice means nothing)."""
    values = dict(values)
    for side in SIDES:
        key = parse_format(values.get(f'{side}_format'))
        values[f'{side}_format'] = key if values.get(f'{side}_quality') == QUALITY_FORMAT else None
    return Rule(**values, own=dict(own))


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------

def tsdb_start(event):
    """TheSportsDB's start as this module goes by it, or None when it has no time to go by: no start,
    or a field event at exactly 00:00, TheSportsDB's placeholder (design 7). A game TheSportsDB
    moved after it had started keeps the start it started at (sports_match.kept_start,
    dev/changelog/1626)."""
    start = event.start_at
    if start is None or (not event_shape_is_matchup(event) and (start.hour, start.minute) == (0, 0)):
        return None
    if kept_start(event):
        return event.guide_start
    return start


def listed_start(event):
    """The guide's time for the game: the old time it still lists when it did not follow a move
    (dev/changelog/1623), else the start the matcher gave it. None before the matcher has found it."""
    return event.guide_behind_start or event.guide_start


def acts(listed, tsdb, rule: Rule, now: datetime) -> bool:
    """Whether the answer applies yet: TheSportsDB has a time, the guide has one, the answer is not
    the guide, and the earlier of the two is within the wait."""
    if rule.go_by == GO_GUIDE or tsdb is None or listed is None:
        return False
    return now >= min(tsdb, listed) - rule.wait


def running_late(event) -> timedelta:
    """How much later TheSportsDB now has a game that had started when it moved it (kept_start): its
    start keeps where it was, and its end goes later by the move (dev/changelog/1632). Zero for a game
    not under way, one moved earlier, or a move within AGREE. A rain delay entered at the green flag
    says the race ends that much later. A move past sports_match.MAX_DELAY is a new date and is not
    held, and a postponed game is not running late at all."""
    if (event.start_at is None or event.previous_start is None or event.postponed
            or not kept_start(event)):
        return timedelta(0)
    late = event.start_at - event.previous_start
    return late if late > AGREE else timedelta(0)


def name_late(event, start) -> timedelta:
    """running_late() for a recording made from an event channel's name at `start` (its program
    start, the pick's): how much later TheSportsDB now has the game, when it moved it after `start`
    had passed. An unlisted game never has the guide start kept_start() reads, and its
    previous_start is overwritten at each step of a delay entered in steps, so the recording's own
    start is the anchor, and the same answer comes back on every pass (dev/changelog/1643). Zero for
    a move read before `start`, one earlier or within AGREE, one past MAX_DELAY (a new date), and a
    postponed game."""
    if (start is None or event.start_at is None or event.postponed or event.start_changed_at is None
            or event.start_changed_at < start):
        return timedelta(0)
    late = event.start_at - start
    return late if AGREE < late <= MAX_DELAY else timedelta(0)


def windows(start, stop, listed, tsdb, rule: Rule, now: datetime, late: timedelta = timedelta(0),
            matchup: bool = True) -> list:
    """[(start, stop)] for one listing of a game, by the rule (module docstring). One window, or two
    under GO_BOTH when the starts are further apart than the limit and the windows do not touch.
    `late` (running_late) goes on the end of each window of a listing near the game's start under
    GO_TSDB and GO_BOTH; a replay and GO_GUIDE never take it. `matchup` is whether the game is
    between two teams: only such a game's early block keeps its own end (FULL_AIRING)."""
    if start is None or stop is None or not acts(listed, tsdb, rule, now) or abs(start - listed) > OFF_LIMIT:
        return [(start, stop)]
    return [(begin, end + late) for begin, end in _windows(start, stop, tsdb, rule, matchup)]


#: A listing still running this long after TheSportsDB's start is not the game listed at the wrong
#: time, it is a block that opened early for the pregame and runs through the game, so its end is its
#: own and does not move with its start. Chiefs at Rams' 7:00 PM to 12:15 AM block, against
#: TheSportsDB's 8:15 PM, would otherwise have run to 1:30 AM (dev/changelog/2223). Four hours on
#: purpose: a listing of the whole game an hour early has two to three hours left at the real start
#: and still moves, since cutting a game short costs more than recording long. Only for a game
#: between two teams: a race, a tournament day or a round of golf can run longer than four hours
#: itself, so its listing an hour early is as likely the whole event, and its end moves as before.
FULL_AIRING = timedelta(hours=4)


def _moved_stop(stop, tsdb, gap, matchup: bool):
    """Where a listing's end goes when its start moves by `gap` to TheSportsDB's time."""
    if matchup and gap > timedelta(0) and stop - tsdb >= FULL_AIRING:
        return stop
    return stop + gap


def _windows(start, stop, tsdb, rule: Rule, matchup: bool = True) -> list:
    gap = tsdb - start
    # Past WINDOW the listing is not this game's at TheSportsDB's time: TheSportsDB postponed it, and
    # the matcher has not run since to say where the guide has it now. airing_now's query reach
    # relies on this bound.
    if abs(gap) <= AGREE or abs(gap) > WINDOW:
        return [(start, stop)]
    if rule.go_by == GO_TSDB:
        return [(tsdb, max(stop, _moved_stop(stop, tsdb, gap, matchup)))]
    if rule.go_by == GO_BOTH:
        shifted_stop = _moved_stop(stop, tsdb, gap, matchup)
        touch = tsdb <= stop and start <= shifted_stop
        if abs(gap) <= rule.limit or touch:
            return [(min(start, tsdb), max(stop, shifted_stop))]
        return [(start, stop), (tsdb, shifted_stop)]
    raise ValueError(f'unknown answer {rule.go_by!r}')


def kept_on(event, end):
    """`end`, or later while ESPN says the game is still on: SportsEvent.espn_on_until, at most
    MAX_DELAY past `end` (DESIGN-sports-data.md 19.12, dev/changelog/2081). The one reader of that
    column. It applies under every answer to which time a game goes by: that answer decides where a
    game starts, never whether one still being played is cut off. A stale ESPN never holds a game
    on, since the column is 30 minutes past the last answer that said it was under way."""
    on = getattr(event, 'espn_on_until', None)
    if end is None or on is None or on <= end:
        return end
    return min(on, end + MAX_DELAY)


def called_off(event) -> str | None:
    """SOURCE_GAME_POSTPONED or SOURCE_GAME_CANCELED when ESPN says so of a game it never saw under
    way, else None (SportsEvent.espn_called_off, 19.12). The one reader of that column. A sports
    channel does not offer such a game, as it does not offer one TheSportsDB marks postponed; a
    recording keeps its time and says why (app/sports_follow.py)."""
    return getattr(event, 'espn_called_off', None) or None


def off_in_both(event) -> bool:
    """A game both of its sources have dropped: TheSportsDB's latest answer no longer lists it, which
    is how TheSportsDB cancels a game, and ESPN says it is postponed or canceled (dev/changelog/2267).
    The matcher finds no listing for such a game (sports_match.match_league()), so its matches are
    marked gone and a listing that named it is free for another game. Missing alone never counts: a
    game is also marked missing when it moved rounds or an answer came back short, and taking the
    Gasparilla Bowl off on that alone would have dropped its 41 matches hours before kickoff.
    ESPN's word alone never counts either, as it never cancels a recording (app/sports_follow.py)."""
    return getattr(event, 'missing_since', None) is not None and called_off(event) is not None


def not_checked_why(event) -> str | None:
    """Why a game's channels are not health checked ahead of it, or None: TheSportsDB marks it
    postponed, ESPN says it is postponed or canceled, or TheSportsDB's latest answer no longer lists
    it (its way of canceling a game is deleting it, dev/changelog/2226). A check is work for a game
    that is going to be played, so each of these skips it; none of them cancels a recording or takes
    the game off a sports channel, which have their own rules."""
    if event.postponed:
        return 'TheSportsDB marks it postponed'
    off = called_off(event)
    if off:
        return f'ESPN says it is {off}'
    if getattr(event, 'missing_since', None) is not None:
        return "TheSportsDB's latest schedule no longer lists it"
    return None


def _the_game_s(start, event) -> bool:
    """A listing that starts with the game, near the start its own listings are told apart by, and
    not a later airing: only those are held on while the game is."""
    anchor = listed_start(event) or tsdb_start(event) or getattr(event, 'start_at', None)
    return start is not None and anchor is not None and abs(start - anchor) <= OFF_LIMIT


def event_windows(start, stop, event, rule: Rule, now: datetime) -> list:
    """windows() for a listing of `event`, a listing that starts with the game held on while ESPN says
    it is under way (kept_on()). Under Cover both's two windows, the one ESPN saw the game being played
    in is held (espn_on_seen_at inside it), else the later."""
    wins = windows(start, stop, listed_start(event), tsdb_start(event), rule, now, running_late(event),
                   matchup=event_shape_is_matchup(event))
    if getattr(event, 'espn_on_until', None) is None or stop is None or not _the_game_s(start, event):
        return wins
    seen = getattr(event, 'espn_on_seen_at', None)
    inside = [i for i, (b, e) in enumerate(wins) if seen is not None and b <= seen <= e]
    held = inside[-1] if inside else max(range(len(wins)), key=lambda i: wins[i][1])
    return [(b, kept_on(event, e) if i == held else e) for i, (b, e) in enumerate(wins)]


def kickoff(event, rule: Rule, now: datetime, listed_fallback=None):
    """The start to name for a coming game: TheSportsDB's once the answer acts on it, the guide's
    before then and under GO_GUIDE, and whichever exists when only one does. `listed_fallback` is
    the earliest listing, for a game the matcher has not given a start yet."""
    tsdb, listed = tsdb_start(event), listed_start(event) or listed_fallback
    if listed is None:
        return tsdb if tsdb is not None else event.start_at
    if tsdb is None or not acts(listed, tsdb, rule, now):
        return listed
    return tsdb


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------

def problem(changes: dict, league: bool) -> str:
    """Why `changes` cannot be saved, or ''. A league may send None for an answer to use the
    default again; the default may not."""
    if not changes:
        return 'Nothing to change.'
    for key, value in changes.items():
        if key in _LEAGUE_FIELDS and not league:
            return ("Every league's health check profile and how far its check goes are set in "
                    'Settings, under Health checks.')
        if key not in _FIELDS + _LEAGUE_FIELDS:
            return f'There is no setting called {key}.'
        if value is None and league:
            continue
        if key == 'check_profile':
            why = _profile_problem(value)
            if why:
                return why
            continue
        if key == 'check_plan':
            from .game_check import plan_numbers
            numbers, why = plan_numbers(value) if isinstance(value, dict) else (None, 'Choose how far the check goes.')
            if numbers is None:
                return why
            continue
        if key == 'go_by':
            if value not in GO_BY:
                return 'Choose TheSportsDB, Your guide or Cover both.'
            continue
        if key == 'check_games':
            if value not in CHECK_GAMES:
                return f'Choose one of: {", ".join(check_labels().values())}.'
            continue
        if key.endswith('_quality'):
            if value not in QUALITIES:
                return f'Choose one of: {", ".join(QUALITY_LABELS.values())}.'
            continue
        if key.endswith('_format'):
            if value is not None and parse_format(value) is None:
                return 'Choose a format from the list.'
            continue
        top = MAX_COVER_BOTH_MINUTES if key == 'cover_both_minutes' else MAX_WAIT_HOURS
        unit = 'minutes' if key == 'cover_both_minutes' else 'hours'
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= top:
            return f'Give a whole number of {unit} from 0 to {top}.'
    return ''


def _with_formats(changes: dict) -> dict:
    """`changes` with a side's format cleared whenever its quality changes to anything but
    QUALITY_FORMAT, or goes back to the default: a format belongs to the choice that named it."""
    out = dict(changes)
    for side in SIDES:
        q = f'{side}_quality'
        if q in changes and changes[q] != QUALITY_FORMAT and f'{side}_format' not in changes:
            out[f'{side}_format'] = None
    return out


def set_default(changes: dict) -> Rule:
    """Save the default every league goes by. Raises ValueError with the reason when invalid."""
    why = problem(changes, league=False)
    if why:
        raise ValueError(why)
    with config_write_lock:
        _cfg, file_cfg = load_for_edit()
        for key, value in _with_formats(changes).items():
            set_nested(file_cfg, f'{_PATH}.{key}', value)
        save_config(file_cfg)
    return Rules().default


def _put_leagues(file_cfg: dict, leagues: dict):
    """Write the per-league answers into the file's dict. With none left, the key goes, and the
    game_times block with it when nothing else is in it, so config.yaml holds only what was chosen."""
    if leagues:
        set_nested(file_cfg, f'{_PATH}.leagues', leagues)
        return
    section = (file_cfg.get('sports_data') or {}).get('game_times')
    if isinstance(section, dict):
        section.pop('leagues', None)
        if not section:
            file_cfg['sports_data'].pop('game_times', None)


def set_league(league_tsdb_id, changes: dict) -> Rule:
    """Save one league's own answers; None for an answer goes back to the default. A league left
    with no answer of its own loses its entry. Raises ValueError with the reason when invalid."""
    why = problem(changes, league=True)
    if why:
        raise ValueError(why)
    key = str(league_tsdb_id)
    with config_write_lock:
        _cfg, file_cfg = load_for_edit()
        leagues = {str(k): dict(v) for k, v in (_section(file_cfg).get('leagues') or {}).items()
                   if isinstance(v, dict)}
        own = leagues.get(key, {})
        for field_name, value in _with_formats(changes).items():
            if value is None:
                own.pop(field_name, None)
            elif field_name == 'check_plan':
                from .game_check import RULE_ACCOUNTS, RULE_CHECKS, plan_numbers
                numbers, _why = plan_numbers(value)
                # Only what the rule reads is kept: accounts under RULE_ACCOUNTS, a ceiling
                # under every rule but RULE_CHECKS, whose ceiling is its count.
                own[field_name] = {k: v for k, v in numbers.items()
                                   if k in ('rule', 'count') or (k == 'accounts' and numbers['rule'] == RULE_ACCOUNTS)
                                   or (k == 'max_checks' and numbers['rule'] != RULE_CHECKS)}
            else:
                own[field_name] = value
        if own:
            leagues[key] = own
        else:
            leagues.pop(key, None)
        _put_leagues(file_cfg, leagues)
        save_config(file_cfg)
    return Rules().of(league_tsdb_id)


def set_auto_check(league_tsdb_id, team_tsdb_id, answer) -> Rule:
    """Save a league's automatic health check (`team_tsdb_id` None) or one team's own
    (app/game_auto_check.py). `answer` is an answer (game_auto_check.clean_answer()'s shape), None
    for off on the league and for "the league's" on a team, or game_auto_check.OFF for a team
    switched off on purpose. Raises ValueError with the reason when it cannot be saved."""
    from .game_auto_check import OFF, clean_answer
    if answer == OFF and team_tsdb_id is None:
        answer = None
    if answer is not None and answer != OFF:
        answer, why = clean_answer(answer)
        if answer is None:
            raise ValueError(why)
    key = str(league_tsdb_id)
    with config_write_lock:
        _cfg, file_cfg = load_for_edit()
        leagues = {str(k): dict(v) for k, v in (_section(file_cfg).get('leagues') or {}).items()
                   if isinstance(v, dict)}
        own = leagues.get(key, {})
        if team_tsdb_id is None:
            if answer is None:
                own.pop('auto_check', None)
            else:
                own['auto_check'] = answer
        else:
            teams = {str(k): v for k, v in (own.get('team_checks') or {}).items()}
            if answer is None:
                teams.pop(str(team_tsdb_id), None)
            else:
                teams[str(team_tsdb_id)] = answer
            if teams:
                own['team_checks'] = teams
            else:
                own.pop('team_checks', None)
        if own:
            leagues[key] = own
        else:
            leagues.pop(key, None)
        _put_leagues(file_cfg, leagues)
        save_config(file_cfg)
    return Rules().of(league_tsdb_id)


def forget_profile_in(file_cfg: dict, profile_id: int) -> list:
    """Drop every league's choice of a deleted health check profile from config.yaml's dict, so
    those leagues follow the default again (dev/changelog/1840), and the profile of every automatic
    health check, a league's or a team's, that ran on it, which then runs on the global health
    check settings. The caller holds config_write_lock across its read, this and its save. Returns
    the league ids it changed."""
    leagues = {str(k): dict(v) for k, v in (_section(file_cfg).get('leagues') or {}).items()
               if isinstance(v, dict)}
    changed = []
    for k, own in leagues.items():
        hit = False
        if own.get('check_profile') == profile_id:
            own.pop('check_profile')
            hit = True
        answers = [own.get('auto_check')] + list((own.get('team_checks') or {}).values())
        for answer in answers:
            if isinstance(answer, dict) and answer.get('profile') == profile_id:
                answer.pop('profile')
                hit = True
        if hit:
            changed.append(k)
    if not changed:
        return []
    for k in changed:
        if not leagues[k]:
            leagues.pop(k)
    _put_leagues(file_cfg, leagues)
    return changed


def forget_league(league_tsdb_id) -> bool:
    """Drop a deleted league's answers. Returns whether it had any. Stop following keeps them: the
    league stays in the list to be followed again."""
    key = str(league_tsdb_id)
    with config_write_lock:
        _cfg, file_cfg = load_for_edit()
        leagues = _section(file_cfg).get('leagues') or {}
        if key not in {str(k) for k in leagues}:
            return False
        _put_leagues(file_cfg, {str(k): v for k, v in leagues.items() if str(k) != key})
        save_config(file_cfg)
    return True
