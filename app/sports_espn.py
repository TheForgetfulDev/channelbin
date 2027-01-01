"""ESPN's copy of a followed league's games, beside TheSportsDB's.

TheSportsDB stays the record of what a game is: a game in ChannelBin is a sports_events row, keyed
on TheSportsDB's id. ESPN's games are stored beside it, one row per ESPN game, each tied to at most
one TheSportsDB game, so a game gains what TheSportsDB cannot give (whether it is on, its networks,
a second opinion on its start) and an ESPN game with no tie is one TheSportsDB has not sent.

Every ESPN fact names ESPN, no score is ever read, and when ESPN refuses or changes shape the app says
so and goes on exactly as before, on TheSportsDB alone. ESPN's calls are made by the sports worker
(app/sports_data.py::tick), one at a time, at a pace of their own, from a queue of their own.

Spec: dev/docs/DESIGN-sports-data.md 19, dev/changelog/2066. An outbound call is never inside a
retry_on_locked closure.
"""
import json
import logging
import random
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import requests

from . import db
from .database import (
    REC_STATUS_SCHEDULED, SOURCE_CALL_LIVE, SOURCE_CALL_SCHEDULE, SOURCE_FETCH_DAY, SOURCE_FETCH_SEASON,
    SOURCE_GAME_CANCELED, SOURCE_GAME_DELAYED, SOURCE_GAME_FINAL, SOURCE_GAME_IN_PROGRESS, SOURCE_GAME_POSTPONED,
    SOURCE_GAME_SCHEDULED, SOURCE_GAME_UNKNOWN, SOURCE_TIE_ONE_TEAM, SOURCE_TIE_SESSION, SOURCE_TIE_TEAMS,
    SPORTS_AIRING_REPLAY, SPORTS_FETCH_CHANGED, SPORTS_FETCH_EMPTY, SPORTS_FETCH_OK, SPORTS_FETCH_RATE_LIMITED,
    SPORTS_FETCH_REFUSED, SPORTS_KIND_ESPN_SEARCH, SPORTS_KIND_SEARCH, SPORTS_KIND_TEAM_NEXT, SPORTS_SOURCE_ESPN,
    WINDOW_OPEN_STATUSES, Recording, RecordingSports, SportsEvent, SportsFetch, SportsFollow, SportsLeague, SportsMatch, SportsSourceCallDay, SportsSourceFetch, SportsSourceGame,
    SportsSourceOutcome, SportsSourceState, SportsSourceTeam, SportsTeam,
)
from .db_utils import retry_on_locked
from .fmt_utils import counted, join_labels
from .sports_data import MISSING_KEEP_DAYS, _parse_when, retry_after_seconds
from .sports_match import (
    MAX_DELAY, OFF_LIMIT, SESSION_PRACTICE, SESSION_QUALIFYING, SESSION_RACE, SESSION_SPRINT,
    SESSION_SPRINT_QUALIFYING, event_session, normalize,
)
from .tz_utils import espn_day, format_local, get_display_tz

log = logging.getLogger(__name__)

SOURCE = SPORTS_SOURCE_ESPN
BASE_URL = 'https://site.api.espn.com/apis/site/v2/sports'
TIMEOUT_SECONDS = 20
#: Sent on every call. ESPN's default is 100 games, which a month or a big college Saturday can pass;
#: college football answers exactly 25 to a limit above 500 (Teamarr's #625), so this stays under it.
#: 300 answered the full 62 games of 2026-11-28 and NASCAR Cup's 40 races of 2026 (2026-12-17).
LIMIT = 300


@dataclass(frozen=True)
class EspnLeague:
    path: str
    #: SOURCE_FETCH_DAY asks one Eastern day per call; SOURCE_FETCH_SEASON a whole year per call,
    #: for a racing series (F1's 25 weekends in one answer).
    kind: str
    params: tuple = ()


#: TheSportsDB league id -> ESPN, each measured on 2026-12-17 before it shipped (DESIGN-sports-data.md
#: 19.4). A league not here is never asked about. College football sends Division I's group, since
#: the ungrouped answer can leave a division out (Teamarr's #625).
LEAGUES = {
    4391: EspnLeague('football/nfl', SOURCE_FETCH_DAY),
    4380: EspnLeague('hockey/nhl', SOURCE_FETCH_DAY),
    4387: EspnLeague('basketball/nba', SOURCE_FETCH_DAY),
    4479: EspnLeague('football/college-football', SOURCE_FETCH_DAY, (('groups', '90'),)),
    4328: EspnLeague('soccer/eng.1', SOURCE_FETCH_DAY),
    4370: EspnLeague('racing/f1', SOURCE_FETCH_SEASON),
    4393: EspnLeague('racing/nascar-premier', SOURCE_FETCH_SEASON),
    4573: EspnLeague('racing/nascar-secondary', SOURCE_FETCH_SEASON),
}

#: Everything asked is asked again this long after its last answer: every day from today to the
#: guide's last, a day with no games too, since a game can move onto it, and a racing season
#: (dev/changelog/2496). Six times a day, about 210 calls for 4 team leagues, 3 series and a 7-day guide.
ASK_EVERY = timedelta(hours=4)
REFUSED_RETRY = timedelta(hours=1)
#: How often the days asked are brought up to date with today and the guide's reach.
PLAN_EVERY = timedelta(hours=1)

DEFAULT_SPACING_SECONDS = 3
JITTER_SECONDS = 1
#: A 429 with no Retry-After waits this, then the spacing doubles up to MAX_BACKOFF_SECONDS.
RATE_LIMIT_WAIT_SECONDS = 600
MAX_BACKOFF_SECONDS = 3600
CLEAN_CALLS_TO_EASE = 5
#: Refusals in a row that pause ESPN, the first pause, and its ceiling (19.8). Teamarr pauses a host
#: for a minute after five; nothing here waits on a call, so the pause is longer.
REFUSALS_TO_PAUSE = 5
FIRST_PAUSE_SECONDS = 1800
MAX_PAUSE_SECONDS = 6 * 3600
#: An answer whose shape changed is named on Sports Schedules for this long.
CHANGED_SHOWN = timedelta(days=1)
#: A game missing from a good answer of the row that listed it is kept as long as TheSportsDB's, since
#: one that moved days would otherwise lose its tie.
MISSING_KEEP = timedelta(days=MISSING_KEEP_DAYS)
#: A state seen longer ago than this is shown with its time and acted on by nothing (19.6).
STATE_FRESH = timedelta(minutes=30)

#: A game something acts on is asked about this long before its current end (19.12,
#: dev/changelog/2081): its league's day is read early, and the answer covers every game in it.
LIVE_LEAD = timedelta(minutes=10)
#: An answer that says a game is under way (in progress or delayed) holds it on until this long after
#: the answer; the next read comes LIVE_LEAD before that, so about every 20 minutes while it runs over,
#: and a game that has ended runs on for at most this long. Equal to STATE_FRESH: a game is never held
#: on by a state too old to act on.
KEEP_ON = STATE_FRESH
#: A league's day read this recently is not read again for a game near its end: its answer is fresh.
LIVE_FRESH = timedelta(minutes=10)
#: How far back a game's start may be and its end still be near: the longest a sports channel plays a
#: game plus the furthest a game is held on.
LIVE_REACH = timedelta(hours=12) + MAX_DELAY
#: ESPN's postponed or canceled stands this long after the last answer that said it, a day of
#: schedule reads and some, then nothing acts on it.
CALLED_OFF_KEEP = timedelta(hours=26)
#: The outcome rows and the daily call counts are kept this long, so a month of them can be read back.
OUTCOME_KEEP_DAYS = 90
#: How often the worker looks for a game near its end.
LIVE_ARM_EVERY = timedelta(seconds=60)

#: How far apart an ESPN game and a TheSportsDB game of the same two teams may start and still tie:
#: wide enough for TheSportsDB's 7 PM Saturday placeholder (18 hours measured), short of the 24 hours
#: between a home-and-home pair's two games (19.3).
TIE_WINDOW = timedelta(hours=20)
#: One team at the same minute is that team's game (19.3 step 2); sports_match.AGREE.
TIE_AGREE = timedelta(minutes=5)
#: A day ESPN last answered longer ago than this no longer stands in for TheSportsDB's lookups (19.13).
#: Far longer than ASK_EVERY, so an ESPN outage of a day or two does not bring every lookup back.
COVER_FRESH = timedelta(days=4)

#: ESPN's racing session words (`competitions[].type.abbreviation`, measured 2026-12-17 on F1 2026:
#: FP1 25, FP2 19, FP3 19, Qual 25, Race 25, SS 6, SR 6; NASCAR's one race carries no type), as
#: sports_match's session kinds and numbers.
_SESSIONS = {
    'FP1': (SESSION_PRACTICE, 1), 'FP2': (SESSION_PRACTICE, 2), 'FP3': (SESSION_PRACTICE, 3),
    'Qual': (SESSION_QUALIFYING, None), 'SS': (SESSION_SPRINT_QUALIFYING, None), 'SR': (SESSION_SPRINT, None),
    'Race': (SESSION_RACE, None),
}
_SEASON_KINDS = {1: 'pre', 2: 'regular', 3: 'post'}
#: The status names that mean a game is not being played as planned, read before `state` (19.6).
_POSTPONED = frozenset({'STATUS_POSTPONED'})
_CANCELED = frozenset({'STATUS_CANCELED', 'STATUS_CANCELLED', 'STATUS_ABANDONED'})
_DELAYED = frozenset({'STATUS_DELAYED'})

# What the league page says about ESPN for a league, every value named where it is read.
ASK_YES = 'yes'
ASK_NO_PATH = 'no_path'
ASK_OFF_ALL = 'off_all'
ASK_OFF_LEAGUE = 'off_league'
ASK_NOT_FOLLOWED = 'not_followed'


# ---------------------------------------------------------------------------
# Settings and switches
# ---------------------------------------------------------------------------

def settings(cfg: dict) -> dict:
    """The two sports_data.espn_* values. A bad spacing falls back to its default and logs."""
    section = cfg.get('sports_data') or {}
    try:
        spacing = max(1, int(section.get('espn_call_spacing_seconds', DEFAULT_SPACING_SECONDS)))
    except (TypeError, ValueError):
        log.warning('sports_data.espn_call_spacing_seconds is %r, not a whole number - using %d',
                    section.get('espn_call_spacing_seconds'), DEFAULT_SPACING_SECONDS)
        spacing = DEFAULT_SPACING_SECONDS
    return {'enabled': section.get('espn_enabled', True) is not False, 'spacing': spacing}


def league_spec(league) -> EspnLeague | None:
    return LEAGUES.get(league.tsdb_id)


def ask_state(league, cfg: dict, followed: bool) -> str:
    """Whether ESPN is asked about this league, and if not, why. The order is the one a person can
    act on: a league ESPN does not have is said first, since no switch changes that."""
    if league_spec(league) is None:
        return ASK_NO_PATH
    if not settings(cfg)['enabled']:
        return ASK_OFF_ALL
    if not league.espn_enabled:
        return ASK_OFF_LEAGUE
    if not followed:
        return ASK_NOT_FOLLOWED
    return ASK_YES


def facts_shown(league, cfg: dict) -> bool:
    """Whether this league's stored ESPN facts are used at all. Off, for the install or the league,
    they are not, whatever is stored."""
    return league_spec(league) is not None and settings(cfg)['enabled'] and bool(league.espn_enabled)


# The networks ESPN lists for a game, by market (19.10). Radio is never shown: ESPN lists a radio
# feed for most college games, and a radio feed is nothing a viewer can tune to here.
MARKET_NATIONAL = 'National'
MARKET_HOME = 'Home'
MARKET_AWAY = 'Away'
KIND_TV = 'TV'
KIND_RADIO = 'Radio'


def network_words(raw: str, home_name: str = '', away_name: str = '') -> dict | None:
    """One game's stored networks (`SportsSourceGame.networks`) in words, or None when ESPN lists no
    TV or streaming network for it: {'national': the line a row shows first, 'local': a line for
    each team's own networks ("Home: ...", "Away: ..."), 'nat' / 'home' / 'away': the names, 'tip':
    every network by market, and that a network is not a channel}. TV before streaming inside each
    market, ESPN's order otherwise. A network is words only: it never picks a channel."""
    try:
        nets = json.loads(raw or '[]')
    except ValueError:
        log.warning('ESPN networks not readable as JSON: %r', (raw or '')[:80])
        return None
    by = {MARKET_NATIONAL: [], MARKET_HOME: [], MARKET_AWAY: []}
    for n in nets if isinstance(nets, list) else []:
        if not isinstance(n, dict) or not n.get('name') or n.get('kind') == KIND_RADIO:
            continue
        market = n.get('market')
        if market not in by:
            # A market ESPN has not used before is still where ESPN says it airs: shown with the
            # national ones rather than dropped.
            log.debug('ESPN network %r in a market not named here: %r', n['name'], market)
            market = MARKET_NATIONAL
        by[market].append(n)
    names = {m: [n['name'] for n in xs if n.get('kind') == KIND_TV] + [n['name'] for n in xs if n.get('kind') != KIND_TV]
             for m, xs in by.items()}
    nat, home, away = names[MARKET_NATIONAL], names[MARKET_HOME], names[MARKET_AWAY]
    if not (nat or home or away):
        return None
    local = ([f"Home: {', '.join(home)}"] if home else []) + ([f"Away: {', '.join(away)}"] if away else [])
    tip = ['Where ESPN says this game airs.']
    if nat:
        tip.append(f"National: {', '.join(nat)}")
    if home:
        tip.append(f"{home_name or 'The home team'} (home): {', '.join(home)}")
    if away:
        tip.append(f"{away_name or 'The away team'} (away): {', '.join(away)}")
    tip.append("A network is not one of your channels: the channel a recording uses still comes from your "
               "guide's listings.")
    return {'national': f'ESPN lists it on {join_labels(nat)}' if nat else 'ESPN lists local networks only',
            'local': local, 'nat': nat, 'home': home, 'away': away, 'tip': '\n'.join(tip)}


def networks_for(events, leagues: dict, cfg: dict) -> dict:
    """{event id: network_words()} for each of `events` tied to an ESPN game that lists a network,
    in one query. `leagues` is {league id: league}; a league whose ESPN facts are not shown
    (facts_shown()) gives none, whatever is stored."""
    shown = {lid for lid, lg in leagues.items() if lg is not None and facts_shown(lg, cfg)}
    by_tsdb = {e.tsdb_id: e.id for e in events if e.league_id in shown and e.tsdb_id}
    if not by_tsdb:
        return {}
    # One row per tie: ix_sports_source_games_tie is unique on (source, tsdb_event_id).
    rows = db.session.query(SportsSourceGame.tsdb_event_id, SportsSourceGame.networks, SportsSourceGame.home_name,
                            SportsSourceGame.away_name).filter(
        SportsSourceGame.source == SOURCE, SportsSourceGame.tsdb_event_id.in_(list(by_tsdb)))
    out = {}
    for tsdb_id, raw, home, away in rows:
        words = network_words(raw, home or '', away or '')
        if words is not None:
            out[by_tsdb[tsdb_id]] = words
    return out


@retry_on_locked()
def set_league_enabled(league_id: int, on: bool, cfg: dict) -> bool:
    """A person's switch for one league, the only writer of sports_leagues.espn_enabled. Off drops
    the league's ESPN queue rows in the same commit, which stops its calls; on registers its days
    before any call (data-model rule). Returns False when the league is gone."""
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        db.session.rollback()
        return False
    league.espn_enabled = bool(on)
    if on:
        plan(datetime.utcnow(), cfg, [league_id])
    else:
        drop_queue(league_id)
        forget_facts(league_id)
    db.session.commit()
    return True


def _facts_q(league_id=None):
    q = SportsEvent.query.filter(db.or_(SportsEvent.espn_on_until.isnot(None), SportsEvent.espn_on_seen_at.isnot(None),
                                        SportsEvent.espn_called_off.isnot(None)))
    return q.filter(SportsEvent.league_id == league_id) if league_id is not None else q


def forget_facts(league_id=None):
    """Clear what ESPN said from the games (sports_events.espn_*), for one league or all, and drop the
    TheSportsDB lookups ESPN's list asked for that have not run, inside the caller's unit: off,
    nothing ESPN said is used (19.2, 19.13). A lookup that ran keeps its answer, as a guide lookup does."""
    _facts_q(league_id).update({'espn_on_seen_at': None, 'espn_on_until': None, 'espn_called_off': None,
                                'espn_called_off_at': None}, synchronize_session=False)
    _waiting_lookups_q(league_id).delete(synchronize_session=False)


def _waiting_lookups_q(league_id=None):
    q = SportsFetch.query.filter(SportsFetch.kind == SPORTS_KIND_ESPN_SEARCH, SportsFetch.last_at.is_(None))
    return q.filter(SportsFetch.league_id == league_id) if league_id is not None else q


@retry_on_locked()
def _forget_facts_unit():
    if _facts_q().first() is None and _waiting_lookups_q().first() is None:
        db.session.rollback()
        return
    forget_facts()
    db.session.commit()


# ---------------------------------------------------------------------------
# The call
# ---------------------------------------------------------------------------

@dataclass
class EspnAnswer:
    outcome: str
    data: object = None
    reason: str = ''
    retry_after: int = 0


def call(spec: EspnLeague, key: str) -> EspnAnswer:
    """One scoreboard call for a day (`YYYYMMDD`) or a season (`YYYY`). Never raises; a failure is a
    named outcome, never "no games". ChannelBin asks as itself and shows a 403, never works around one
    with another program's user agent (19.8)."""
    params = dict(spec.params)
    params.update({'dates': key, 'limit': LIMIT})
    try:
        resp = requests.get(f'{BASE_URL}/{spec.path}/scoreboard', params=params, timeout=TIMEOUT_SECONDS,
                            headers={'User-Agent': 'ChannelBin'})
    except requests.Timeout:
        return EspnAnswer(SPORTS_FETCH_REFUSED, reason=f'No answer within {TIMEOUT_SECONDS} seconds.')
    except requests.RequestException as exc:
        return EspnAnswer(SPORTS_FETCH_REFUSED, reason=f'Could not reach ESPN ({type(exc).__name__}).')
    if resp.status_code == 429:
        wait = retry_after_seconds(resp.headers.get('Retry-After')) if resp.headers.get('Retry-After') else 0
        return EspnAnswer(SPORTS_FETCH_RATE_LIMITED, retry_after=wait,
                          reason='HTTP 429, too many requests.' + (f' ESPN asked for {wait} seconds without calls.' if wait else ''))
    if resp.status_code != 200:
        return EspnAnswer(SPORTS_FETCH_REFUSED, reason=f'HTTP {resp.status_code}, and the answer was not a schedule.')
    try:
        return EspnAnswer(SPORTS_FETCH_OK, data=resp.json())
    except ValueError:
        return EspnAnswer(SPORTS_FETCH_REFUSED, reason='HTTP 200, but the answer was not JSON.')


# ---------------------------------------------------------------------------
# Reading an answer
# ---------------------------------------------------------------------------

def read_state(status) -> tuple:
    """(ChannelBin state, raw name or None) from one `status`. The names that mean a game is not
    being played as planned come first, whatever their `state`; then `state` and `completed`, the
    structural fields, so a name never seen still lands by its `state` and a new break name never
    reads as over. A `post` that is not `completed`, or a `state` not listed, is unknown, never
    final; only then is the raw name kept."""
    kind = (status or {}).get('type') if isinstance(status, dict) else None
    kind = kind if isinstance(kind, dict) else {}
    name, state, completed = kind.get('name'), kind.get('state'), kind.get('completed')
    if name in _POSTPONED:
        return SOURCE_GAME_POSTPONED, None
    if name in _CANCELED:
        return SOURCE_GAME_CANCELED, None
    if name in _DELAYED:
        return SOURCE_GAME_DELAYED, None
    if state == 'pre':
        return SOURCE_GAME_SCHEDULED, None
    if state == 'in':
        return SOURCE_GAME_IN_PROGRESS, None
    if state == 'post' and completed is True:
        return SOURCE_GAME_FINAL, None
    raw = str(name or state or 'no status')[:64]
    return SOURCE_GAME_UNKNOWN, raw


def _text(value, cap=255):
    return value.strip()[:cap] or None if isinstance(value, str) and value.strip() else None


def _when(value):
    return _parse_when(value)


def _networks(comp: dict) -> list:
    out, seen = [], set()
    for b in comp.get('geoBroadcasts') or []:
        if not isinstance(b, dict):
            continue
        name = _text(((b.get('media') or {}).get('shortName')), 64)
        if not name:
            continue
        kind = _text((b.get('type') or {}).get('shortName'), 16)
        market = _text((b.get('market') or {}).get('type'), 16)
        if (name, kind, market) not in seen:
            seen.add((name, kind, market))
            out.append({'name': name, 'kind': kind, 'market': market})
    return out


def _season_kind(event: dict):
    season = event.get('season') if isinstance(event.get('season'), dict) else {}
    return _SEASON_KINDS.get(season.get('type'))


#: A note that is a bowl's name and nothing else: words, then `Bowl`, at the end. A playoff note
#: (`East 1st Round - Game 3 (Series tied 1-1)`) carries a series score and never has this shape.
_BOWL_NAME = re.compile(r"[^\W_][\w .&'’-]* Bowl")
_SCORE_LIKE = re.compile(r'\d\s*-\s*\d')


def bowl_name(comp: dict):
    """The bowl a game's note names, or None. The only thing ever read out of `notes` (19.7): a
    headline is kept only when the whole of it is a bowl's name, so a note that says anything more
    (a round, a series score) is dropped whole and never trimmed down to a name."""
    notes = comp.get('notes')
    for note in notes if isinstance(notes, list) else ():
        headline = note.get('headline') if isinstance(note, dict) else None
        text = ' '.join(headline.split()) if isinstance(headline, str) else ''
        if text and len(text) <= 80 and _BOWL_NAME.fullmatch(text) and not _SCORE_LIKE.search(text):
            return text
    return None


def _venue(comp: dict, event: dict) -> tuple:
    venue = comp.get('venue') if isinstance(comp.get('venue'), dict) else {}
    circuit = event.get('circuit') if isinstance(event.get('circuit'), dict) else {}
    address = (venue.get('address') or circuit.get('address') or {})
    return (_text(venue.get('fullName')) or _text(circuit.get('fullName')),
            _text(address.get('city')) if isinstance(address, dict) else None)


def session_word(kind: str, number) -> str:
    return f'{kind} {number}' if number else kind


@dataclass
class Parsed:
    games: list = field(default_factory=list)
    #: {source team id: [names]}
    teams: dict = field(default_factory=dict)
    dropped: dict = field(default_factory=dict)
    #: Set when the answer cannot be stored at all (the copy already held stands).
    unreadable: str = ''
    #: Set when a field went dark in every game but the games are still stored.
    note: str = ''


def _drop(parsed: Parsed, why: str):
    parsed.dropped[why] = parsed.dropped.get(why, 0) + 1


def parse(data, racing: bool) -> Parsed:
    """The fields kept from one answer. The parser reads ids, dates, names, venue, the status's
    `name`, `state` and `completed`, the networks, the season and a bowl's name (bowl_name()), and
    nothing else: never a score, linescores, leaders, odds, the rest of a note, `detail`, `period` or
    `clock` (19.7), so a score-bearing field
    ESPN adds later is never stored either. A game with no id, no date that reads, or (in a team
    sport) not exactly two teams with ids is dropped and counted (19.2)."""
    parsed = Parsed()
    events = data.get('events') if isinstance(data, dict) else None
    if not isinstance(events, list):
        parsed.unreadable = 'The answer has no list of games.'
        return parsed
    events = [e for e in events if isinstance(e, dict)]
    comps_all = [c for e in events for c in (e.get('competitions') or []) if isinstance(c, dict)]
    if len(events) >= 3:
        for key in ('id', 'date', 'competitions'):
            if not any(key in e for e in events):
                parsed.unreadable = f'No game in the answer carries `{key}` any more.'
                return parsed
        if not any(isinstance((c.get('status') or e.get('status') or {}).get('type'), dict)
                   for e in events for c in (e.get('competitions') or [{}]) if isinstance(c, dict)):
            parsed.unreadable = 'No game in the answer carries a status any more.'
            return parsed
        if comps_all and not any('geoBroadcasts' in c for c in comps_all):
            parsed.note = 'No game in the answer names its networks any more, so they were stored without them.'
    for event in events:
        source_id = _text(str(event.get('id') or ''), 32)
        if not source_id:
            _drop(parsed, 'with no game id')
            continue
        comps = [c for c in (event.get('competitions') or []) if isinstance(c, dict)]
        if not comps:
            _drop(parsed, 'with no competition')
            continue
        name = _text(event.get('name')) or source_id
        if racing:
            for comp in comps:
                abbreviation = ((comp.get('type') or {}).get('abbreviation') if isinstance(comp.get('type'), dict) else None)
                if abbreviation is None and len(comps) == 1:
                    abbreviation = 'Race'   # NASCAR's one race carries no type
                if abbreviation not in _SESSIONS:
                    _drop(parsed, 'of a session type it does not read')
                    continue
                start = _when(comp.get('date')) or _when(event.get('date'))
                if start is None:
                    _drop(parsed, 'with no date')
                    continue
                state, raw = read_state(comp.get('status') or event.get('status'))
                venue, city = _venue(comp, event)
                parsed.games.append({
                    'source_id': source_id, 'session': session_word(*_SESSIONS[abbreviation]), 'start_at': start,
                    'name': name, 'home_team_id': None, 'away_team_id': None, 'home_name': None, 'away_name': None,
                    'venue': venue, 'city': city, 'state': state, 'raw_status': raw,
                    'networks': _networks(comp), 'season_kind': _season_kind(event), 'bowl': None})
            continue
        comp = comps[0]
        sides = {}
        for c in comp.get('competitors') or []:
            team = c.get('team') if isinstance(c, dict) and isinstance(c.get('team'), dict) else None
            side = c.get('homeAway') if isinstance(c, dict) else None
            team_id = _text(str(team.get('id') or ''), 32) if team else None
            if side in ('home', 'away') and team_id and side not in sides:
                names = [n for n in (_text(team.get('displayName')), _text(team.get('shortDisplayName')),
                                     _text(team.get('location')),
                                     _text(f"{team.get('location') or ''} {team.get('name') or ''}")) if n]
                sides[side] = (team_id, _text(team.get('displayName')) or team_id, list(dict.fromkeys(names)))
        if len(sides) != 2 or len(comp.get('competitors') or []) != 2:
            _drop(parsed, 'without two teams')
            continue
        start = _when(comp.get('date')) or _when(event.get('date'))
        if start is None:
            _drop(parsed, 'with no date')
            continue
        state, raw = read_state(comp.get('status') or event.get('status'))
        venue, city = _venue(comp, event)
        for team_id, _display, names in sides.values():
            have = parsed.teams.setdefault(team_id, [])
            have.extend(n for n in names if n not in have)
        parsed.games.append({
            'source_id': source_id, 'session': '', 'start_at': start, 'name': name,
            'home_team_id': sides['home'][0], 'away_team_id': sides['away'][0],
            'home_name': sides['home'][1], 'away_name': sides['away'][1],
            'venue': venue, 'city': city, 'state': state, 'raw_status': raw,
            'networks': _networks(comp), 'season_kind': _season_kind(event), 'bowl': bowl_name(comp)})
    return parsed


def dropped_words(dropped: dict) -> str:
    """'Left out 3 games that did not read: 2 with no date and 1 without two teams.', or ''."""
    if not dropped:
        return ''
    total = sum(dropped.values())
    return (f'Left out {counted(total, "game")} that did not read: '
            + join_labels([f'{n} {why}' for why, n in sorted(dropped.items())]) + '.')


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------

def target_for(league_id: int, key: str) -> str:
    return f'{SOURCE}:{league_id}:{key}'


def target_key(target: str) -> str:
    return target.rsplit(':', 1)[1]


def key_day(key: str):
    """The day a day key names, or None for a season key."""
    return datetime.strptime(key, '%Y%m%d').date() if len(key) == 8 else None


def _guide_days(cfg: dict) -> int:
    try:
        return max(1, int((cfg.get('sync') or {}).get('epg_days_ahead', 3) or 3))
    except (TypeError, ValueError):
        return 3


def _keys_wanted(spec: EspnLeague, today: date, last: date) -> list:
    if spec.kind == SOURCE_FETCH_SEASON:
        return sorted({str(today.year), str(last.year)})
    return [(today + timedelta(days=n)).strftime('%Y%m%d') for n in range((last - today).days + 1)]


def _followed_ids() -> set:
    return {i for (i,) in db.session.query(SportsFollow.league_id).distinct().all()}


def plan(now: datetime, cfg: dict, league_ids=None):
    """Bring each eligible league's queue rows up to date with today and the guide's reach: a row for
    every day (or season) asked, new ones due now and none further off than ASK_EVERY; a day already
    past, or past the guide's reach, has nothing left to ask. A league that is no longer asked loses
    its rows, which stops its calls. Inside the caller's unit: no outbound work, no commit."""
    today = espn_day(now)
    last = today + timedelta(days=_guide_days(cfg))
    followed = _followed_ids()
    on = settings(cfg)['enabled']
    q = SportsLeague.query
    if league_ids is not None:
        q = q.filter(SportsLeague.id.in_(list(league_ids)))
    for league in q.all():
        spec = league_spec(league)
        if spec is None or not on or not league.espn_enabled or league.id not in followed:
            if spec is not None and on:
                drop_queue(league.id)
            # Nothing ESPN said is used for a league it is not asked about (19.2).
            forget_facts(league.id)
            continue
        wanted = set(_keys_wanted(spec, today, last))
        have = {r.target: r for r in SportsSourceFetch.query.filter_by(source=SOURCE, league_id=league.id).all()}
        for key in sorted(wanted):
            target = target_for(league.id, key)
            row = have.get(target)
            if row is None:
                db.session.add(SportsSourceFetch(source=SOURCE, target=target, kind=spec.kind,
                                                 league_id=league.id, next_due_at=now))
            elif row.next_due_at is None or row.next_due_at > now + ASK_EVERY:
                row.next_due_at = now
        for target, row in have.items():
            if target_key(target) not in wanted and row.next_due_at is not None and not row.live_due:
                row.next_due_at = None
        _retire_lookups(league, now, cfg)


def enqueue_league(league, now: datetime):
    """Register what a follow obliges, in the follow's own commit (sports_data._enqueue_league)."""
    from .config import load_config
    plan(now, load_config(), [league.id])


def drop_queue(league_id: int):
    """Delete a league's ESPN queue rows, which stops its calls. Inside the caller's unit."""
    SportsSourceFetch.query.filter_by(source=SOURCE, league_id=league_id).delete(synchronize_session=False)


def forget_league(league_id: int):
    """Everything ESPN holds for a league being removed (19.2 teardown), inside the delete's unit: its
    games' outcome rows too. The day counts are the source's, not a league's, and stay."""
    for model in (SportsSourceFetch, SportsSourceGame, SportsSourceTeam, SportsSourceOutcome):
        model.query.filter_by(source=SOURCE, league_id=league_id).delete(synchronize_session=False)


def _next_due(kind: str, key: str, outcome: str, now: datetime):
    """When to ask a row again after an answer (19.4, dev/changelog/2066). A rate-limited row is not
    pushed back at all: it goes again once ESPN's wait is over, so it never reaches here."""
    if outcome == SPORTS_FETCH_REFUSED:
        return now + REFUSED_RETRY
    if outcome not in (SPORTS_FETCH_OK, SPORTS_FETCH_EMPTY, SPORTS_FETCH_CHANGED):
        raise ValueError(f'no next ask for an ESPN outcome {outcome!r}')
    if kind == SOURCE_FETCH_DAY:
        day = key_day(key)
        if day is None or day < espn_day(now):
            return None
    elif kind != SOURCE_FETCH_SEASON:
        raise ValueError(f'unknown ESPN fetch kind {kind!r}')
    # A changed answer is asked again like a good one, the copy held standing.
    return now + ASK_EVERY


def _due_query(now: datetime):
    """What is due, a read of a game near its end first: a round of the schedule is about 35 calls, one
    every 15 seconds, and a live read behind it would come after the game's LIVE_LEAD was nearly spent."""
    return (db.session.query(SportsSourceFetch.id, SportsSourceFetch.target, SportsSourceFetch.kind,
                             SportsLeague.tsdb_id)
            .join(SportsLeague, SportsLeague.id == SportsSourceFetch.league_id)
            .filter(SportsSourceFetch.source == SOURCE, SportsSourceFetch.next_due_at.isnot(None),
                    SportsSourceFetch.next_due_at <= now)
            .order_by(SportsSourceFetch.live_due.desc(), SportsSourceFetch.next_due_at, SportsSourceFetch.id))


def _state() -> SportsSourceState:
    state = SportsSourceState.query.filter_by(source=SOURCE).first()
    if state is None:
        state = SportsSourceState(source=SOURCE, backoff_seconds=0, clean_calls=0, refusals=0, pause_seconds=0)
        db.session.add(state)
    return state


def _held_until(state) -> datetime | None:
    if state is None:
        return None
    times = [t for t in (state.next_call_at, state.paused_until) if t is not None]
    return max(times) if times else None


def next_call_at(now: datetime) -> datetime | None:
    """When ESPN's next call can be made, or None with nothing due: the earliest due row, not before
    ESPN's own pace or pause allows. Read by the worker's job to wake itself (sports_data)."""
    first = (db.session.query(SportsSourceFetch.next_due_at)
             .filter(SportsSourceFetch.source == SOURCE, SportsSourceFetch.next_due_at.isnot(None))
             .order_by(SportsSourceFetch.next_due_at).first())
    if first is None:
        return None
    held = _held_until(SportsSourceState.query.filter_by(source=SOURCE).first())
    return max(first[0], held) if held else first[0]


@retry_on_locked()
def _plan_if_due(now: datetime, cfg: dict):
    state = _state()
    if state.planned_at is not None and now - state.planned_at < PLAN_EVERY and espn_day(state.planned_at) == espn_day(now):
        db.session.rollback()
        return
    plan(now, cfg)
    _facts_q().filter(SportsEvent.espn_called_off_at < now - CALLED_OFF_KEEP).update(
        {'espn_called_off': None, 'espn_called_off_at': None}, synchronize_session=False)
    state.planned_at = now
    db.session.commit()


def tick(now: datetime, cfg: dict) -> str | None:
    """Make ESPN's one call if one is due and ESPN's own pace allows it. None when nothing was done,
    so the worker goes on to TheSportsDB's turn. Called under the worker's client lock."""
    s = settings(cfg)
    if not s['enabled']:
        _forget_facts_unit()
        return None
    held = _held_until(SportsSourceState.query.filter_by(source=SOURCE).first())
    db.session.rollback()
    if held is not None and held > now:
        return None
    _plan_if_due(now, cfg)
    _arm_live_if_due(now, cfg)
    due = _due_query(now).first()
    db.session.rollback()  # holds no read transaction across the outbound call
    if due is None:
        return None
    spec = LEAGUES.get(due.tsdb_id)
    if spec is None:
        _drop_row(due.id)
        return None
    answer = call(spec, target_key(due.target))
    log.info('ESPN %s: %s%s', due.target, answer.outcome, f' ({answer.reason})' if answer.reason else '')
    try:
        outcome, changed = _apply(due.id, answer, s, now, cfg)
    except Exception:  # the pace below must survive whatever an answer does to the write
        db.session.rollback()
        log.exception('ESPN %s: the answer could not be stored', due.target)
        _record_unstorable(due.id, answer, s, now)
        return f'espn {SPORTS_FETCH_REFUSED}'
    if changed:
        # A game held on or called off: its recordings follow now, before their stop comes. The
        # sports channels read it at their next look (sports_times.kept_on()).
        from .sports_follow import follow_guarded
        follow_guarded(now=now)
    return f'espn {outcome}'


@retry_on_locked()
def _drop_row(fetch_id: int):
    SportsSourceFetch.query.filter_by(id=fetch_id).delete(synchronize_session=False)
    db.session.commit()


def _note_call(state, s: dict, outcome: str, retry_after: int, reason: str, now: datetime):
    """What one call does to ESPN's pace (19.8). A 429 waits out what ESPN asked, or 10 minutes,
    then doubles the spacing up to an hour, eased by clean calls. Refusals in a row pause ESPN, the
    pause doubling up to 6 hours, with one call at the end of each to see whether it answers."""
    state.last_call_at = now
    spacing = s['spacing']
    wait = max(spacing, state.backoff_seconds or 0)
    if outcome == SPORTS_FETCH_RATE_LIMITED:
        state.backoff_seconds = min(MAX_BACKOFF_SECONDS, max(spacing, state.backoff_seconds or 0) * 2)
        state.clean_calls = 0
        wait = max(wait, retry_after or RATE_LIMIT_WAIT_SECONDS)
    elif state.backoff_seconds:
        state.clean_calls = (state.clean_calls or 0) + 1
        if state.clean_calls >= CLEAN_CALLS_TO_EASE:
            halved = state.backoff_seconds // 2
            state.backoff_seconds = 0 if halved <= spacing else halved
            state.clean_calls = 0
    if outcome == SPORTS_FETCH_REFUSED:
        state.refusals = (state.refusals or 0) + 1
        state.refused_since = state.refused_since or now
        state.refused_reason = reason or None
        if state.refusals >= REFUSALS_TO_PAUSE:
            state.pause_seconds = (FIRST_PAUSE_SECONDS if not state.pause_seconds
                                   else min(MAX_PAUSE_SECONDS, state.pause_seconds * 2))
            state.paused_until = now + timedelta(seconds=state.pause_seconds)
            log.warning('ESPN refused %d calls in a row (%s): no ESPN calls for %d minutes',
                        state.refusals, reason, state.pause_seconds // 60)
    elif outcome != SPORTS_FETCH_RATE_LIMITED:
        state.refusals = 0
        state.refused_since = None
        state.refused_reason = None
        state.paused_until = None
        state.pause_seconds = 0
    state.next_call_at = now + timedelta(seconds=max(1, wait + random.randint(-JITTER_SECONDS, JITTER_SECONDS)))


def _record(row, outcome: str, reason: str, now: datetime):
    failing = outcome in (SPORTS_FETCH_REFUSED, SPORTS_FETCH_RATE_LIMITED)
    row.failing_since = (row.failing_since or now) if failing else None
    row.outcome = outcome
    row.reason = reason or None
    row.last_at = now


@retry_on_locked()
def _apply(fetch_id: int, answer: EspnAnswer, s: dict, now: datetime, cfg: dict) -> tuple:
    """The whole write for one answer, re-read inside the unit: the pace, the day's call count, the
    row, the games, the teams, the ties, and what the games now say on TheSportsDB's (19.12). A row
    deleted while the call was out still counts toward the pace. Returns (outcome, whether a game
    was held on or called off)."""
    state = _state()
    row = db.session.get(SportsSourceFetch, fetch_id)
    _count_call(now, row is not None and row.live_due)
    league = db.session.get(SportsLeague, row.league_id) if row is not None else None
    outcome, reason = answer.outcome, answer.reason
    parsed = None
    if outcome == SPORTS_FETCH_OK and league is not None:
        parsed = parse(answer.data, row.kind == SOURCE_FETCH_SEASON)
        if not parsed.unreadable and parsed.dropped and not parsed.games:
            # Every game failed to read: a field the parser needs has changed, not a day with no games.
            parsed.unreadable = f'Every game in the answer failed to read. {dropped_words(parsed.dropped)}'
        if parsed.unreadable:
            outcome, reason = SPORTS_FETCH_CHANGED, parsed.unreadable + ' What was stored before stands.'
        elif not parsed.games and not parsed.dropped:
            outcome = SPORTS_FETCH_EMPTY
    _note_call(state, s, outcome, answer.retry_after, reason, now)
    if row is None or league is None:
        db.session.commit()
        return outcome, False
    changed, untied_pairs = False, None
    if outcome == SPORTS_FETCH_CHANGED:
        state.changed_at, state.changed_note = now, parsed.unreadable
        log.warning('ESPN %s changed shape: %s', row.target, parsed.unreadable)
    elif parsed is not None and parsed.note:
        state.changed_at, state.changed_note = now, parsed.note
        log.warning('ESPN %s: %s', row.target, parsed.note)
    if outcome == SPORTS_FETCH_OK:
        seen = _store(row, league, parsed, now)
        reason = ' '.join(t for t in (dropped_words(parsed.dropped), parsed.note) if t)
        row.row_count = len(parsed.games)
        row.dropped_count = sum(parsed.dropped.values())
        _tied, _untied, untied_pairs = tie_league(league.id, now)
        changed = _say_on_events(seen, now)
        _write_outcomes(league.id, seen, now, cfg)
    elif outcome == SPORTS_FETCH_EMPTY:
        row.row_count = 0
        row.dropped_count = 0
    _record(row, outcome, reason, now)
    if outcome != SPORTS_FETCH_RATE_LIMITED:
        row.next_due_at = _next_due(row.kind, target_key(row.target), outcome, now)
        row.live_due = False
    if untied_pairs is not None:
        # After the row's outcome, so the day this answer covers counts (covered_days()).
        queue_lookups(league, untied_pairs, now, cfg)
    db.session.commit()
    return outcome, changed


@retry_on_locked()
def _record_unstorable(fetch_id: int, answer: EspnAnswer, s: dict, now: datetime):
    state = _state()
    _note_call(state, s, answer.outcome, answer.retry_after, answer.reason, now)
    row = db.session.get(SportsSourceFetch, fetch_id)
    _count_call(now, row is not None and row.live_due)
    if row is not None:
        _record(row, SPORTS_FETCH_REFUSED, 'The answer could not be stored.', now)
        row.next_due_at = now + REFUSED_RETRY
        row.live_due = False
    db.session.commit()


def _store(row, league, parsed: Parsed, now: datetime) -> dict:
    """Write each game over its stored copy, or as a new one, and its teams' names. A stored game of
    the day (or season) asked that a good answer left out is marked missing, never deleted here.
    Returns {(source id, session): when the answer before this one saw it, or None} for the games
    this answer listed, and keeps when each was first and last seen under way (19.12)."""
    ids = list({g['source_id'] for g in parsed.games})
    existing = {(g.source_id, g.session): g for g in SportsSourceGame.query.filter(
        SportsSourceGame.source == SOURCE, SportsSourceGame.source_id.in_(ids)).all()} if ids else {}
    seen, before = set(), {}
    for fields in parsed.games:
        key = (fields['source_id'], fields['session'])
        if key in seen:
            continue
        seen.add(key)
        game = existing.get(key)
        before[key] = game.state_seen_at if game is not None else None
        if game is None:
            game = SportsSourceGame(source=SOURCE, source_id=fields['source_id'], session=fields['session'],
                                    first_seen=now)
            db.session.add(game)
        if fields['state'] in (SOURCE_GAME_IN_PROGRESS, SOURCE_GAME_DELAYED):
            game.on_first_seen = game.on_first_seen or now
            game.on_last_seen = now
        for name in ('start_at', 'name', 'home_team_id', 'away_team_id', 'home_name', 'away_name', 'venue',
                     'city', 'state', 'raw_status', 'season_kind', 'bowl'):
            setattr(game, name, fields[name])
        game.networks = json.dumps(fields['networks'])
        game.league_id = league.id
        game.state_seen_at = now
        game.last_seen = now
        game.listed_by = row.target
        game.missing_since = None
    # Only a game this row's own answer listed last time can be missing from it, and not while any game
    # of the answer was dropped, since a dropped game cannot be told from a missing one.
    if not parsed.dropped:
        for game in SportsSourceGame.query.filter(
                SportsSourceGame.source == SOURCE, SportsSourceGame.listed_by == row.target,
                SportsSourceGame.missing_since.is_(None)).all():
            if (game.source_id, game.session) not in seen:
                game.missing_since = now
    team_rows = {t.source_team_id: t for t in SportsSourceTeam.query.filter(
        SportsSourceTeam.source == SOURCE, SportsSourceTeam.league_id == league.id,
        SportsSourceTeam.source_team_id.in_(list(parsed.teams))).all()} if parsed.teams else {}
    for team_id, names in parsed.teams.items():
        team = team_rows.get(team_id)
        if team is None:
            team = SportsSourceTeam(source=SOURCE, league_id=league.id, source_team_id=team_id, names='[]')
            db.session.add(team)
        have = json.loads(team.names or '[]')
        merged = have + [n for n in names if n not in have]
        if merged != have:
            team.names = json.dumps(merged)
    db.session.flush()
    return before


# ---------------------------------------------------------------------------
# The tie (19.3)
# ---------------------------------------------------------------------------

def _unique_names(names_by_team: dict) -> dict:
    """{normalized name: team} for the names exactly one team has. A name two teams share reads as
    neither (sports_match's rule for a shared city): that is what makes the map's keys unique."""
    owners = {}
    for team, names in names_by_team.items():
        for n in {normalize(x) for x in names if x}:
            if n:
                owners.setdefault(n, set()).add(team)
    return {n: next(iter(t)) for n, t in owners.items() if len(t) == 1}


def _tsdb_names(events: list) -> dict:
    """{TheSportsDB team id: [names]} for a league's teams: full name, alternates once looked up, a
    person's own names and the city, as the matcher reads them (6.2), and the event's name for a team
    not stored yet."""
    ids = {i for e in events for i in (e.home_team_id, e.away_team_id) if i}
    out = {}
    for e in events:
        for tid, name in ((e.home_team_id, e.home_name), (e.away_team_id, e.away_name)):
            if tid and name:
                out.setdefault(tid, []).append(name)
    for team in SportsTeam.query.filter(SportsTeam.tsdb_id.in_(list(ids))).all() if ids else []:
        names = out.setdefault(team.tsdb_id, [])
        names.append(team.full_name)
        if team.last_looked_up is not None:
            names += json.loads(team.names or '[]')
            if team.city:
                names.append(team.city)
        names += json.loads(team.own_names or '[]')
    return out


def _session_of(event):
    s = event_session(event)
    return s.kind, s.number


def _split_session(word: str) -> tuple:
    kind, _, number = word.partition(' ')
    return kind, (int(number) if number.isdecimal() else None)


def _offset_words(delta: timedelta) -> str:
    seconds = abs(delta.total_seconds())
    if seconds <= TIE_AGREE.total_seconds():
        return 'same start'
    minutes = int(round(seconds / 60))
    span = counted(minutes // 60, 'hour') + (f' {minutes % 60} min' if minutes % 60 else '') if minutes >= 60 else f'{minutes} min'
    return f"ESPN's start {span} {'later' if delta.total_seconds() > 0 else 'earlier'}"


def tie_league(league_id: int, now: datetime) -> tuple:
    """Tie each of a league's ESPN games to at most one of its TheSportsDB games, inside the caller's
    unit. Recomputed whole for the league, best tie first (both teams before one, nearer start before
    farther), so a tie only ever changes for a better one and a TheSportsDB game that is gone leaves
    its ESPN game untied. Names are read inside this league's teams only, a name two teams share never
    counts, and an abbreviation is never read. Returns (tied, untied, {untied game id: (home, away)
    TheSportsDB team ids}) for the untied matchups whose two teams both read as one of TheSportsDB's,
    which is what looking one up by name needs (19.13)."""
    games = SportsSourceGame.query.filter_by(source=SOURCE, league_id=league_id).all()
    if not games:
        return 0, 0, {}
    events = SportsEvent.query.filter(SportsEvent.league_id == league_id, SportsEvent.start_at.isnot(None)).all()
    by_tsdb = {e.tsdb_id: e for e in events}
    teams = {t.source_team_id: t for t in SportsSourceTeam.query.filter_by(source=SOURCE, league_id=league_id).all()}
    tsdb_unique = _unique_names(_tsdb_names(events))
    espn_unique = _unique_names({tid: json.loads(t.names or '[]') for tid, t in teams.items()})
    tsdb_team_names = {}
    for e in events:
        tsdb_team_names.setdefault(e.home_team_id, e.home_name)
        tsdb_team_names.setdefault(e.away_team_id, e.away_name)

    def mapped(team_id):
        team = teams.get(team_id)
        if team is None:
            return None
        if team.tsdb_team_id:
            return team.tsdb_team_id
        hits = {tsdb_unique[n] for n in {normalize(x) for x in json.loads(team.names or '[]')}
                if n in espn_unique and espn_unique[n] == team_id and n in tsdb_unique}
        return next(iter(hits)) if len(hits) == 1 else None

    by_team = {}
    for e in events:
        for tid in (e.home_team_id, e.away_team_id):
            if tid:
                by_team.setdefault(tid, []).append(e)
    races = [e for e in events if not (e.home_team_id or e.away_team_id)]
    race_kinds = {e.id: _session_of(e) for e in races}
    candidates, why, pairs = [], {}, {}
    for g in games:
        if g.session:
            kind, number = _split_session(g.session)
            hits = [e for e in races if race_kinds[e.id][0] == kind
                    and (number is None or race_kinds[e.id][1] in (None, number))
                    and abs(e.start_at - g.start_at) <= TIE_WINDOW]
            for e in hits:
                candidates.append((0, abs(e.start_at - g.start_at), g.id, e.tsdb_id, SOURCE_TIE_SESSION, None))
            if not hits:
                why[g.id] = f'TheSportsDB has no {kind.replace("_", " ")} of this series within 20 hours of ESPN\'s start.'
            continue
        home, away = mapped(g.home_team_id), mapped(g.away_team_id)
        if home and away and home != away:
            pairs[g.id] = (home, away)
            hits = [e for e in by_team.get(home, []) if {e.home_team_id, e.away_team_id} == {home, away}
                    and abs(e.start_at - g.start_at) <= TIE_WINDOW]
            for e in hits:
                candidates.append((0, abs(e.start_at - g.start_at), g.id, e.tsdb_id, SOURCE_TIE_TEAMS, None))
            if not hits:
                why[g.id] = "TheSportsDB has no game between these two teams within 20 hours of ESPN's start."
        elif home or away:
            known, other_side = (home, g.away_team_id) if home else (away, g.home_team_id)
            hits = [e for e in by_team.get(known, []) if abs(e.start_at - g.start_at) <= TIE_AGREE
                    and (e.away_team_id if e.home_team_id == known else e.home_team_id)]
            for e in hits:
                other = e.away_team_id if e.home_team_id == known else e.home_team_id
                candidates.append((1, abs(e.start_at - g.start_at), g.id, e.tsdb_id, SOURCE_TIE_ONE_TEAM,
                                   (other_side, other)))
            if not hits:
                named = g.home_name if home else g.away_name
                why[g.id] = (f'Only {named} is a name TheSportsDB uses for a team in this league, and it has no '
                             'game of theirs within 5 minutes of ESPN\'s start.')
        else:
            why[g.id] = "Neither team's ESPN name is one TheSportsDB uses for just one team in this league."
    candidates.sort(key=lambda c: (c[0], c[1], c[2]))
    pick, taken, learn = {}, set(), []
    for _rank, _delta, gid, tsdb_id, kind, teach in candidates:
        if gid in pick or tsdb_id in taken:
            continue
        pick[gid] = (tsdb_id, kind)
        taken.add(tsdb_id)
        if teach is not None:
            learn.append((gid, tsdb_id, teach))
    by_id = {g.id: g for g in games}
    # A learned team ties every later game of theirs by both names (19.3 step 2). Never a TheSportsDB
    # team another ESPN team of the league already stands for.
    standing = {t.tsdb_team_id for t in teams.values() if t.tsdb_team_id}
    tz = get_display_tz() if learn else None
    for gid, _tsdb_id, (espn_tid, tsdb_tid) in learn:
        team = teams.get(espn_tid)
        if team is None or team.tsdb_team_id or tsdb_tid in standing:
            continue
        g = by_id[gid]
        names = json.loads(team.names or '[]')
        espn_name = (g.home_name if g.home_team_id == espn_tid else g.away_name) or (names[0] if names else espn_tid)
        team.tsdb_team_id = tsdb_tid
        team.learned_from = (f"Learned from ESPN's game {g.source_id}, {g.name}, on "
                             f"{format_local(g.start_at, 'date', tz=tz)}: the other team matched by name at the "
                             f"same start, so ESPN's {espn_name} is TheSportsDB's "
                             f"{tsdb_team_names.get(tsdb_tid) or tsdb_tid}.")
        standing.add(tsdb_tid)
    changed = [g for g in games if (g.tsdb_event_id, g.tie_kind) != (pick.get(g.id) or (None, None))]
    for g in changed:
        g.tsdb_event_id = None
    db.session.flush()
    tied = 0
    for g in games:
        if g.id in pick:
            tsdb_id, kind = pick[g.id]
            e = by_tsdb[tsdb_id]
            g.tsdb_event_id, g.tie_kind = tsdb_id, kind
            if kind == SOURCE_TIE_SESSION:
                what = f'the same {_split_session(g.session)[0].replace("_", " ")}'
            elif kind == SOURCE_TIE_TEAMS:
                what = 'both teams'
            elif kind == SOURCE_TIE_ONE_TEAM:
                what = 'one team by name at the same start'
            else:
                raise ValueError(f'unknown tie kind {kind!r}')
            swap = ''
            if kind != SOURCE_TIE_SESSION and e.home_team_id and mapped(g.home_team_id) == e.away_team_id:
                swap = ', home and away the other way round'
            g.tie_reason = f"Tied to TheSportsDB's game {tsdb_id}: {what}, {_offset_words(g.start_at - e.start_at)}{swap}."
            tied += 1
        else:
            g.tie_kind = None
            g.tie_reason = why.get(g.id, "TheSportsDB's game is tied to another ESPN game starting nearer it.")
    return tied, len(games) - tied, {gid: pair for gid, pair in pairs.items() if gid not in pick}


def tie_after_tsdb(league_id: int, now: datetime):
    """Run the tie for a league after TheSportsDB stored games, in its own unit after that answer's
    commit: a fault here is logged and leaves TheSportsDB's answer stored (19.8, everything keeps
    working on TheSportsDB alone). Nothing when the league has no ESPN games."""
    try:
        _tie_unit(league_id, now)
    except Exception:  # ESPN's side must never cost TheSportsDB's schedule anything
        db.session.rollback()
        log.exception('ESPN: tying league %s after a TheSportsDB answer failed', league_id)


@retry_on_locked()
def _tie_unit(league_id: int, now: datetime):
    if db.session.query(SportsSourceGame.id).filter_by(source=SOURCE, league_id=league_id).first() is None:
        db.session.rollback()
        return
    _tied, _untied, untied_pairs = tie_league(league_id, now)
    from .config import load_config
    queue_lookups(db.session.get(SportsLeague, league_id), untied_pairs, now, load_config())
    db.session.commit()


# ---------------------------------------------------------------------------
# The games TheSportsDB has not sent (19.13)
# ---------------------------------------------------------------------------

def _league_followed(league_id: int) -> bool:
    return SportsFollow.query.filter_by(league_id=league_id).first() is not None


def covered_days(league, cfg: dict, now: datetime) -> set:
    """The Eastern days of a league that ESPN's own answers cover right now, so the lookups a cut
    TheSportsDB answer needs stand down for them (19.13): ESPN asked about the league (on for the
    install and the league, followed), not paused, and the day's last answer good (ok or empty) and
    no older than COVER_FRESH. A refused or changed day is not covered, so its lookups go on as
    before. Empty for a racing series, which asks by season and has none of those lookups."""
    spec = league_spec(league)
    if (spec is None or spec.kind != SOURCE_FETCH_DAY
            or ask_state(league, cfg, _league_followed(league.id)) != ASK_YES):
        return set()
    state = SportsSourceState.query.filter_by(source=SOURCE).first()
    if state is not None and state.paused_until is not None and state.paused_until > now:
        return set()
    rows = (db.session.query(SportsSourceFetch.target)
            .filter(SportsSourceFetch.source == SOURCE, SportsSourceFetch.league_id == league.id,
                    SportsSourceFetch.kind == SOURCE_FETCH_DAY,
                    SportsSourceFetch.outcome.in_((SPORTS_FETCH_OK, SPORTS_FETCH_EMPTY)),
                    SportsSourceFetch.last_at >= now - COVER_FRESH).all())
    return {key_day(target_key(t)) for (t,) in rows}


def covers_league(league, cfg: dict, now: datetime) -> bool:
    """Whether ESPN's answers cover every day of the league from today to the day before the guide's
    last, so no team need be asked for its next game (19.13). The guide's last day is left out: the plan
    adds it at midnight and ESPN answers it minutes later, and a cut answer in between would otherwise
    ask every team again."""
    days = covered_days(league, cfg, now)
    today = espn_day(now)
    return bool(days) and all(today + timedelta(days=n) in days for n in range(_guide_days(cfg)))


def handled_pairs(league, cfg: dict, now: datetime) -> set:
    """{(UTC day, frozenset of two TheSportsDB team ids)} that ESPN's list accounts for (19.13): a game
    of that pair ESPN lists, still to come or just begun, that is tied to a TheSportsDB game or has a
    lookup of its own from ESPN's list. A guide listing of the pair on that day needs no lookup by name.
    The days are the UTC days of the start and of an hour before it, the two a listing that opens before
    the game asks about (sports_data.lookup_days()). Empty while ESPN's facts are not used. Three queries."""
    from .sports_data import LOOKUP_LEAD, search_parts
    if not facts_shown(league, cfg):
        return set()
    asked = {t.rsplit(':', 1)[1]: search_parts(t)[1:] for (t,) in db.session.query(SportsFetch.target).filter(
        SportsFetch.league_id == league.id, SportsFetch.kind == SPORTS_KIND_ESPN_SEARCH).all()}
    games = SportsSourceGame.query.filter(
        SportsSourceGame.source == SOURCE, SportsSourceGame.league_id == league.id, SportsSourceGame.session == '',
        SportsSourceGame.missing_since.is_(None), SportsSourceGame.start_at >= now - timedelta(days=1)).all()
    tied = {g.tsdb_event_id for g in games if g.tsdb_event_id is not None}
    teams = ({e.tsdb_id: (e.home_team_id, e.away_team_id) for e in SportsEvent.query.filter(
        SportsEvent.tsdb_id.in_(list(tied))).all()} if tied else {})
    out = set()
    for g in games:
        pair = teams.get(g.tsdb_event_id) if g.tsdb_event_id is not None else asked.get(g.source_id)
        if pair and all(pair):
            for when in (g.start_at - LOOKUP_LEAD, g.start_at):
                out.add((when.date().isoformat(), frozenset(pair)))
    return out


def agreed_games(league, events: list, cfg: dict, now: datetime) -> set:
    """The TheSportsDB ids among `events` whose tied ESPN game, on a covered day and not missing from
    its answer, starts within TIE_AGREE of TheSportsDB's start: re-reading one by its number could only
    confirm the time already stored (19.13). Two queries."""
    days = covered_days(league, cfg, now)
    starts = {e.tsdb_id: e.start_at for e in events if e.start_at is not None}
    if not days or not starts:
        return set()
    out = set()
    for g in SportsSourceGame.query.filter(SportsSourceGame.source == SOURCE,
                                           SportsSourceGame.tsdb_event_id.in_(list(starts)),
                                           SportsSourceGame.missing_since.is_(None)).all():
        if espn_day(g.start_at) in days and abs(g.start_at - starts[g.tsdb_event_id]) <= TIE_AGREE:
            out.add(g.tsdb_event_id)
    return out


def lookup_target(league, day: str, home: int, away: int, source_id: str) -> str:
    return f'espnsearch:{league.tsdb_id}:{day}:{home}:{away}:{source_id}'


def queue_lookups(league, untied_pairs: dict, now: datetime, cfg: dict) -> int:
    """One TheSportsDB lookup by name for each game ESPN lists that no TheSportsDB game is tied to, in
    the tie's own unit (19.13): a matchup whose two teams both read as TheSportsDB's (`untied_pairs`,
    from tie_league()), not started and not called off, on a covered day, of a followed league and
    team. Its home and away and its UTC day are ESPN's, so it is one call where a guide listing asks
    up to four. Asked once: a row that exists is never made due again, and a pair the guide already
    asked about on that day is not asked again, so "not found" stays an answer. The queue takes these
    after every other schedule call due (sports_data._due_query()), so a college Saturday's burst never
    holds up a followed game's read. A waiting lookup whose
    game has since tied, or no longer qualifies, is dropped. Returns how many were queued."""
    from .sports_data import _teams_followed
    if league is None:
        return 0
    waiting = {r.target: r for r in SportsFetch.query.filter(
        SportsFetch.league_id == league.id, SportsFetch.kind == SPORTS_KIND_ESPN_SEARCH,
        SportsFetch.last_at.is_(None)).all()}
    days = covered_days(league, cfg, now) if untied_pairs else set()
    wanted = {}
    if days:
        followed = _teams_followed(league)
        for g in SportsSourceGame.query.filter(SportsSourceGame.id.in_(list(untied_pairs))).all():
            home, away = untied_pairs[g.id]
            if (g.session or g.missing_since is not None or g.state != SOURCE_GAME_SCHEDULED
                    or g.start_at <= now or espn_day(g.start_at) not in days):
                continue
            if followed is not None and home not in followed and away not in followed:
                continue
            day = g.start_at.date().isoformat()
            wanted[lookup_target(league, day, home, away, g.source_id)] = f'search:{league.tsdb_id}:{day}:{home}:{away}'
    for target, row in waiting.items():
        if target not in wanted:
            db.session.delete(row)
    if not wanted:
        return 0
    have = {t for (t,) in db.session.query(SportsFetch.target).filter(
        SportsFetch.target.in_(list(wanted) + list(wanted.values()))).all()}
    new = sorted(t for t, guide in wanted.items() if t not in have and guide not in have)
    for target in new:
        db.session.add(SportsFetch(target=target, kind=SPORTS_KIND_ESPN_SEARCH, league_id=league.id, next_due_at=now))
    if new:
        log.info('ESPN: %d %s game(s) TheSportsDB has not sent, to look up by name', len(new), league.name)
    return len(new)


def _retire_lookups(league, now: datetime, cfg: dict):
    """Inside plan()'s unit: drop the TheSportsDB lookups ESPN's answers stand in for (19.13). Every
    team-next row while ESPN covers the league's days, and the guide's lookups that have not run for a
    pair and day ESPN's list accounts for (handled_pairs()). When ESPN stops covering a day the next cut
    answer or matching run makes them again, so nothing is lost when ESPN breaks."""
    from .sports_data import search_parts
    if covers_league(league, cfg, now):
        SportsFetch.query.filter_by(league_id=league.id, kind=SPORTS_KIND_TEAM_NEXT).delete(synchronize_session=False)
    handled = handled_pairs(league, cfg, now)
    if not handled:
        return
    for row in SportsFetch.query.filter(SportsFetch.league_id == league.id, SportsFetch.kind == SPORTS_KIND_SEARCH,
                                        SportsFetch.last_at.is_(None)).all():
        day, home, away = search_parts(row.target)
        if (day, frozenset((home, away))) in handled:
            db.session.delete(row)


# ---------------------------------------------------------------------------
# A game still on, a game called off (19.12)
# ---------------------------------------------------------------------------

_UNDER_WAY = (SOURCE_GAME_IN_PROGRESS, SOURCE_GAME_DELAYED)
_CALLED_OFF = (SOURCE_GAME_POSTPONED, SOURCE_GAME_CANCELED)
_OVER = (SOURCE_GAME_FINAL, SOURCE_GAME_POSTPONED, SOURCE_GAME_CANCELED)


def _count_call(now: datetime, live: bool):
    """One call more on today's count, inside the caller's unit (19.12)."""
    day, kind = espn_day(now), SOURCE_CALL_LIVE if live else SOURCE_CALL_SCHEDULE
    row = SportsSourceCallDay.query.filter_by(source=SOURCE, day=day, kind=kind).first()
    if row is None:
        row = SportsSourceCallDay(source=SOURCE, day=day, kind=kind, calls=0)
        db.session.add(row)
    row.calls = (row.calls or 0) + 1


def _seen_games(seen: dict) -> list:
    if not seen:
        return []
    ids = list({k[0] for k in seen})
    return [g for g in SportsSourceGame.query.filter(SportsSourceGame.source == SOURCE,
                                                     SportsSourceGame.source_id.in_(ids)).all()
            if (g.source_id, g.session) in seen]


def _say_on_events(seen: dict, now: datetime) -> bool:
    """Copy what this answer says of each tied game onto its sports_events row, inside the caller's
    unit, after the tie: under way holds the game on until KEEP_ON from now, never earlier than it
    was; postponed or canceled marks a game this source never saw under way, since one already played
    is never cut; scheduled or final clears that mark. True when a game was held on later or newly
    called off, so its recordings follow."""
    games = [g for g in _seen_games(seen) if g.tsdb_event_id is not None]
    if not games:
        return False
    events = {e.tsdb_id: e for e in SportsEvent.query.filter(
        SportsEvent.tsdb_id.in_({g.tsdb_event_id for g in games})).all()}
    changed = False
    for g in games:
        e = events.get(g.tsdb_event_id)
        if e is None:
            continue
        if g.state in _UNDER_WAY:
            until = now + KEEP_ON
            e.espn_on_seen_at = now
            if e.espn_on_until is None or until > e.espn_on_until:
                e.espn_on_until = until
                changed = True
            e.espn_called_off = e.espn_called_off_at = None
        elif g.state in _CALLED_OFF:
            if e.espn_on_seen_at is None:
                changed = changed or e.espn_called_off != g.state
                e.espn_called_off, e.espn_called_off_at = g.state, now
        elif g.state in (SOURCE_GAME_SCHEDULED, SOURCE_GAME_FINAL):
            e.espn_called_off = e.espn_called_off_at = None
        elif g.state == SOURCE_GAME_UNKNOWN:
            continue
        else:
            raise ValueError(f'unknown source game state {g.state!r}')
    return changed


def _recorded_any(tsdb_ids: set) -> set:
    """The games among `tsdb_ids` an automated recording was made of, whatever its status now."""
    if not tsdb_ids:
        return set()
    automated = db.or_(Recording.rule_id.isnot(None), Recording.sports_record_tsdb_id.isnot(None),
                       Recording.sports_cover_for_id.isnot(None))
    marked = {t for (t,) in db.session.query(Recording.sports_record_tsdb_id).filter(
        Recording.sports_record_tsdb_id.in_(list(tsdb_ids)))}
    linked = {t for (t,) in db.session.query(RecordingSports.tsdb_event_id)
              .join(Recording, Recording.id == RecordingSports.recording_id)
              .filter(automated, RecordingSports.removed_at.is_(None),
                      RecordingSports.tsdb_event_id.in_(list(tsdb_ids)))}
    return marked | linked


def _listing_ends(events: list) -> dict:
    """{event id: the latest end among its own guide listings, as listed}: not a replay, and starting
    within OFF_LIMIT of the game's start. One query."""
    if not events:
        return {}
    anchors = {e.id: e.guide_start or e.start_at for e in events}
    out = {}
    for event_id, start, stop in (db.session.query(SportsMatch.event_id, SportsMatch.program_start_time,
                                                   SportsMatch.program_stop_time)
                                  .filter(SportsMatch.event_id.in_(list(anchors)),
                                          SportsMatch.airing != SPORTS_AIRING_REPLAY,
                                          SportsMatch.program_start_time.isnot(None),
                                          SportsMatch.program_stop_time.isnot(None))):
        anchor = anchors.get(event_id)
        if anchor is not None and abs(start - anchor) <= OFF_LIMIT and (event_id not in out or stop > out[event_id]):
            out[event_id] = stop
    return out


def _write_outcomes(league_id: int, seen: dict, now: datetime, cfg: dict):
    """An outcome row for each game this answer is the first to say is over, postponed or canceled,
    inside the caller's unit: written once, never changed (19.12). A handful of queries per answer."""
    # A game this source first sees already final (a season's or a day's first read, after the fact)
    # was never watched toward its end, so it is no observation of one. A first sight postponed or
    # canceled still is: that is the whole of what there was to see.
    over = [g for g in _seen_games(seen) if g.state in _OVER
            and not (g.state == SOURCE_GAME_FINAL and seen.get((g.source_id, g.session)) is None)]
    if not over:
        return
    have = {(o.source_id, o.session, o.outcome) for o in SportsSourceOutcome.query.filter(
        SportsSourceOutcome.source == SOURCE, SportsSourceOutcome.source_id.in_(list({g.source_id for g in over})))}
    todo = [g for g in over if (g.source_id, g.session, g.state) not in have]
    if not todo:
        return
    events = {e.tsdb_id: e for e in SportsEvent.query.filter(
        SportsEvent.tsdb_id.in_({g.tsdb_event_id for g in todo if g.tsdb_event_id is not None})).all()}
    from .sports_reads import _carried_ids
    recorded = _recorded_any(set(events))
    carried = _carried_ids(list(events.values()), cfg)
    ends = _listing_ends(list(events.values()))
    for g in todo:
        e = events.get(g.tsdb_event_id) if g.tsdb_event_id is not None else None
        db.session.add(SportsSourceOutcome(
            source=SOURCE, source_id=g.source_id, session=g.session, league_id=league_id, outcome=g.state,
            written_at=now, tsdb_event_id=g.tsdb_event_id, source_start=g.start_at,
            tsdb_start=e.start_at if e is not None else None, guide_start=e.guide_start if e is not None else None,
            listing_end=ends.get(e.id) if e is not None else None, on_first_seen=g.on_first_seen,
            on_last_seen=g.on_last_seen, seen_before=seen.get((g.source_id, g.session)), over_seen=now,
            on_until=e.espn_on_until if e is not None else None,
            recorded=e is not None and e.tsdb_id in recorded, carried=e is not None and e.id in carried))


_armed_at = None


def _arm_live_if_due(now: datetime, cfg: dict):
    """arm_live() at most once every LIVE_ARM_EVERY, from the worker's tick, whose own call must not
    stop for it."""
    global _armed_at
    if _armed_at is not None and timedelta(0) <= now - _armed_at < LIVE_ARM_EVERY:
        return
    _armed_at = now
    try:
        arm_live(now, cfg)
    except Exception:  # a fault here must never cost the schedule's own calls
        db.session.rollback()
        log.exception('ESPN: the reads of games near their end could not be brought forward')


def _rec_stops(tsdb_ids: set) -> dict:
    """{TheSportsDB id: [stop times]} of the automated recordings not yet over of these games."""
    from .sports_reads import _recorded_ids
    ids = _recorded_ids(tsdb_ids)
    if not ids:
        return {}
    live = Recording.status.in_((REC_STATUS_SCHEDULED, *WINDOW_OPEN_STATUSES))
    # Only a recording the follow pass moves: a TV Guide one linked to the game never ends later, so
    # its stop must not hold the reads open.
    automated = db.or_(Recording.rule_id.isnot(None), Recording.sports_record_tsdb_id.isnot(None),
                       Recording.sports_cover_for_id.isnot(None))
    out = {}
    rows = (db.session.query(Recording.sports_record_tsdb_id, Recording.stop_time)
            .filter(live, Recording.sports_record_tsdb_id.in_(list(ids))).all()
            + db.session.query(RecordingSports.tsdb_event_id, Recording.stop_time)
            .join(Recording, Recording.id == RecordingSports.recording_id)
            .filter(live, automated, RecordingSports.removed_at.is_(None),
                    RecordingSports.tsdb_event_id.in_(list(ids))).all())
    for tsdb_id, stop in rows:
        if stop is not None:
            out.setdefault(tsdb_id, []).append(stop)
    return out


def arm_live(now: datetime, cfg: dict) -> int:
    """Bring forward the read of each league's day that holds a game near its end (19.12): a game ESPN
    has not called over, tied to TheSportsDB's, that an automated recording or a sports channel is
    acting on (sports_reads.acted_on(), under every answer to which time a game goes by), within
    LIVE_LEAD of its current end: its sports channel's end, or with no listing its recordings' earliest
    stop, and until its last recording stops. One read answers every game of the day, and a day read
    within LIVE_FRESH is not read again. Returns how many reads it brought forward."""
    if not settings(cfg)['enabled']:
        return 0
    rows = (db.session.query(SportsSourceGame, SportsEvent, SportsLeague)
            .join(SportsEvent, SportsEvent.tsdb_id == SportsSourceGame.tsdb_event_id)
            .join(SportsLeague, SportsLeague.id == SportsSourceGame.league_id)
            .filter(SportsSourceGame.source == SOURCE, SportsSourceGame.tsdb_event_id.isnot(None),
                    SportsSourceGame.state.notin_(_OVER), SportsSourceGame.start_at <= now,
                    SportsSourceGame.start_at > now - LIVE_REACH, SportsLeague.espn_enabled.is_(True)).all())
    rows = [r for r in rows if league_spec(r[2]) is not None]
    if not rows:
        db.session.rollback()
        return 0
    from .sports_feed import event_window, with_the_game
    from .sports_match import listing_windows
    from .sports_reads import acted_on
    from .sports_times import Rules
    acting = acted_on([e for _g, e, _l in rows], cfg)
    rows = [r for r in rows if r[1].tsdb_id in acting]
    if not rows:
        db.session.rollback()
        return 0
    listings = listing_windows([e.id for _g, e, _l in rows], now, Rules(cfg))
    stops = _rec_stops({e.tsdb_id for _g, e, _l in rows})
    wanted = {}
    for g, e, league in rows:
        mine = listings.get(e.id, ())
        window = event_window(e, mine) if with_the_game(mine, e) else None
        recs = stops.get(e.tsdb_id, [])
        due = window[1] if window is not None else (min(recs) if recs else None)
        if due is None:
            continue
        last = max([due, *recs])
        if now < due - LIVE_LEAD or now >= last:
            continue
        spec = league_spec(league)
        day = espn_day(g.start_at)
        key = str(day.year) if spec.kind == SOURCE_FETCH_SEASON else day.strftime('%Y%m%d')
        wanted.setdefault(target_for(league.id, key), (spec.kind, league.id, g.name))
    db.session.rollback()
    return _bring_forward(wanted, now) if wanted else 0


@retry_on_locked()
def _bring_forward(wanted: dict, now: datetime) -> int:
    rows = {r.target: r for r in SportsSourceFetch.query.filter(SportsSourceFetch.target.in_(list(wanted)))}
    moved = []
    for target, (kind, league_id, name) in wanted.items():
        row = rows.get(target)
        if row is None:
            db.session.add(SportsSourceFetch(source=SOURCE, target=target, kind=kind, league_id=league_id,
                                             next_due_at=now, live_due=True))
            moved.append((target, name))
            continue
        if row.last_at is not None and now - row.last_at < LIVE_FRESH:
            continue
        if row.live_due and row.next_due_at is not None and row.next_due_at <= now:
            continue
        row.next_due_at = now if row.next_due_at is None else min(row.next_due_at, now)
        row.live_due = True
        moved.append((target, name))
    db.session.commit()
    for target, name in moved:
        log.info('ESPN %s: asked now, %s is near its end', target, name)
    return len(moved)


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

def prune(now: datetime, keep_days: int):
    """Inside sports_data._prune's unit: past games after history_keep_days, missing ones after 7 days,
    a tie whose TheSportsDB game is gone, queue rows with nothing left to ask, and the outcome rows
    and day counts after OUTCOME_KEEP_DAYS."""
    cutoff = now - timedelta(days=keep_days)
    SportsSourceGame.query.filter(
        SportsSourceGame.source == SOURCE,
        db.or_(SportsSourceGame.start_at < cutoff, SportsSourceGame.missing_since < now - MISSING_KEEP)
    ).delete(synchronize_session=False)
    gone = (SportsSourceGame.query.filter(
        SportsSourceGame.source == SOURCE, SportsSourceGame.tsdb_event_id.isnot(None),
        ~SportsSourceGame.tsdb_event_id.in_(db.session.query(SportsEvent.tsdb_id).scalar_subquery())))
    gone.update({'tsdb_event_id': None, 'tie_kind': None,
                 'tie_reason': "TheSportsDB's game was removed, so this game is not tied to one."},
                synchronize_session=False)
    SportsSourceFetch.query.filter(
        SportsSourceFetch.source == SOURCE, SportsSourceFetch.next_due_at.is_(None),
        db.or_(SportsSourceFetch.last_at.is_(None), SportsSourceFetch.last_at < cutoff)
    ).delete(synchronize_session=False)
    kept = now - timedelta(days=OUTCOME_KEEP_DAYS)
    SportsSourceOutcome.query.filter(SportsSourceOutcome.source == SOURCE, SportsSourceOutcome.written_at < kept
                                     ).delete(synchronize_session=False)
    SportsSourceCallDay.query.filter(SportsSourceCallDay.source == SOURCE, SportsSourceCallDay.day < espn_day(kept)
                                     ).delete(synchronize_session=False)


def worker_needed() -> bool:
    return (db.session.query(SportsSourceFetch.id).filter_by(source=SOURCE).first() is not None
            or db.session.query(SportsSourceGame.id).filter_by(source=SOURCE).first() is not None)


# ---------------------------------------------------------------------------
# What a person sees
# ---------------------------------------------------------------------------

def banner(cfg: dict, now: datetime, tz, h24: bool) -> dict | None:
    """Sports Schedules' one banner about ESPN, while it is paused, slowed, or changed shape in the
    last day (19.8). None otherwise, and with ESPN off or asked about nothing."""
    if not settings(cfg)['enabled']:
        return None
    state = SportsSourceState.query.filter_by(source=SOURCE).first()
    if state is None or db.session.query(SportsSourceFetch.id).filter_by(source=SOURCE).first() is None:
        return None
    keeps = 'Everything that uses TheSportsDB works.'
    if state.paused_until is not None and state.refusals >= REFUSALS_TO_PAUSE:
        since = format_local(state.refused_since or state.last_call_at, 'clock', tz=tz, h24=h24)
        return {'tone': 'warn',
                'title': f"ESPN has refused ChannelBin's calls since {since}"
                         f"{f' ({state.refused_reason.rstrip(chr(46))})' if state.refused_reason else ''}.",
                'sub': f"{keeps} ESPN's copy of the schedules is not updated until it answers again; ChannelBin asks "
                       f"again at {format_local(state.paused_until, 'clock', tz=tz, h24=h24)}.",
                'settings': True}
    if state.backoff_seconds:
        return {'tone': 'warn', 'title': 'ESPN asked ChannelBin to slow down.',
                'sub': f"{keeps} ChannelBin calls ESPN about {counted(max(1, state.backoff_seconds // 60), 'minute')} "
                       'apart until clean calls bring that back down.',
                'settings': True}
    if state.changed_at is not None and now - state.changed_at < CHANGED_SHOWN:
        return {'tone': 'warn',
                'title': f"ESPN's answers changed at {format_local(state.changed_at, 'clock', tz=tz, h24=h24)}.",
                'sub': f'{state.changed_note} {keeps}',
                'settings': False}
    return None


_UPDATES_SHOWN = 12


def _lookup_words(league_id: int, now: datetime, many: str) -> str:
    """What became of the lookups ESPN's list asked for, for games still to come (19.13). One query."""
    from .sports_view import _coming_lookups, _found
    rows = _coming_lookups(SportsFetch.query.filter_by(league_id=league_id, kind=SPORTS_KIND_ESPN_SEARCH).all(), now)
    asked = [r for r in rows if r.last_at is not None]
    found = sum(1 for r in asked if _found(r))
    words = (f" ChannelBin asked TheSportsDB for {len(asked)} of ESPN's {many} by name, and it had {found}."
             if asked else '')
    waiting = len(rows) - len(asked)
    return words + (f' {counted(waiting, "more lookup")} waiting.' if waiting else '')


def league_view(league, cfg: dict, followed: bool, now: datetime, tz, h24: bool, many: str = 'games') -> dict:
    """What the league page says about ESPN: whether it is asked and why not, a sentence on what its
    copy holds, its latest calls for Update log, and the switch. A few queries, once per page."""
    ask = ask_state(league, cfg, followed)
    out = {'ask': ask, 'has_path': league_spec(league) is not None, 'all_on': settings(cfg)['enabled'],
           'on': bool(league.espn_enabled), 'updates': [], 'shown': facts_shown(league, cfg)}
    if ask == ASK_NO_PATH:
        out['words'] = 'Not asked for this league. ESPN is asked only about the leagues it was measured on.'
        return out
    if ask == ASK_OFF_ALL:
        out['words'] = 'Off for every league, in Settings.'
        return out
    if ask == ASK_OFF_LEAGUE:
        out['words'] = "Off for this league, in this league's Settings."
        return out
    rows = (SportsSourceFetch.query.filter_by(source=SOURCE, league_id=league.id)
            .order_by(SportsSourceFetch.last_at.is_(None), SportsSourceFetch.last_at.desc(), SportsSourceFetch.id)
            .limit(_UPDATES_SHOWN).all())
    from .sports_view import RESULTS
    from .tz_utils import day_label
    for row in rows:
        key = target_key(row.target)
        day = key_day(key)
        what = (f'The {many} on {day:%a} {day:%b} {day.day}' if day is not None else f'The {key} season')
        if row.last_at is None:
            out['updates'].append({'when': 'Waiting', 'what': what, 'badge': None, 'note': ''})
            continue
        cls, label = RESULTS[row.outcome]
        out['updates'].append({
            'when': f"{day_label(row.last_at, now, tz)} {format_local(row.last_at, 'clock', tz=tz, h24=h24)}",
            'what': what, 'badge': (cls, label.format(many=many)), 'note': row.reason or ''})
    if ask == ASK_NOT_FOLLOWED:
        out['words'] = 'Not asked while the league is not followed.'
        return out
    if ask != ASK_YES:
        raise ValueError(f'unknown ESPN ask state {ask!r}')
    upcoming = (db.session.query(SportsSourceGame.tsdb_event_id)
                .filter(SportsSourceGame.source == SOURCE, SportsSourceGame.league_id == league.id,
                        SportsSourceGame.start_at >= now - timedelta(hours=6),
                        SportsSourceGame.missing_since.is_(None)).all())
    if not rows or all(r.last_at is None for r in rows):
        out['words'] = "Waiting for ESPN's first answer."
    else:
        only = sum(1 for (t,) in upcoming if t is None)
        unit = 'sessions' if league_spec(league).kind == SOURCE_FETCH_SEASON else many
        words = f"ESPN lists {len(upcoming)} {unit} from today on"
        words += (f", {len(upcoming) - only} tied to TheSportsDB's" if upcoming else '')
        words += (f" and {only} that TheSportsDB has not sent." if only else '.')
        words += _lookup_words(league.id, now, many)
        failing = next((r for r in rows if r.last_at is not None), None)
        if failing is not None and failing.outcome in (SPORTS_FETCH_REFUSED, SPORTS_FETCH_RATE_LIMITED, SPORTS_FETCH_CHANGED):
            words += f' Its last call did not work: {failing.reason or failing.outcome}'
        out['words'] = words
    return out
