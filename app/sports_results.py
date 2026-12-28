"""Results and league tables for the Up next channels (app/sports_up_next.py), behind one switch.

`integrations.output_feed.up_next_results`, off to start, is the only thing that shows a score
anywhere in ChannelBin: Up next pages and nothing else (DESIGN-sports-data.md 14). This module is what
a result is, which ones are still missing and the calls that ask for them.

- **Only a finished event has a result.** TheSportsDB sends a running score too (`2H`, 1 - 0, seen
  2026-12-26), so a score is read only beside a finished status, and never cleared by a later answer
  without one.
- **It mostly costs no calls.** The answers that carry the schedule carry the scores
  (sports_data.parse_event()), and a followed game is read until it ends. What is still missing a few
  hours after an event is asked for by ask_due(), one at a time, only when nothing about the schedule
  is waiting, a few times and then no more (WAITS).
- **A race's result is text a person typed** (`strResult`): a table with tabs in most series, a
  sentence in others, a race report or nothing in Formula 1. read_race() takes the finishing order from
  a table and the winner from a sentence that opens with one, and guesses at nothing else.
- **A table is soccer only and five teams**, which is what the free key gives.
"""
import json
import logging
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import or_

from . import db
from .database import (SPORTS_FETCH_CAPPED, SPORTS_FETCH_CAPPED_PAST, SPORTS_FETCH_OK, SPORTS_FETCH_RATE_LIMITED,
                       SPORTS_FETCH_REFUSED, SPORTS_KIND_PAST, SportsEvent, SportsFetch, SportsLeague)
from .db_utils import retry_on_locked
from .sports_match import NOT_RACES, event_session

log = logging.getLogger(__name__)

#: How far back a result is shown and asked for. A league's own channel also has its last race.
RESULT_DAYS = 7
#: The list of every league shows this many, the newest.
EVERY_LEAGUE_RESULTS = 16
#: strStatus of an event that is over: full time, after overtime, after penalties.
FINISHED = frozenset({'FT', 'AOT', 'AP', 'AET', 'PEN', 'MATCH FINISHED'})
#: The first ask for a missing result is this long after the start, past the end of nearly every game.
RESULT_AFTER = timedelta(hours=4)
#: How long each ask waits before the next. When they are used up the result is not asked for again.
WAITS = (timedelta(hours=2), timedelta(hours=6), timedelta(hours=16), timedelta(hours=24), timedelta(hours=48))
#: How often a soccer league's table is read, and how often a racing series with no race stored is asked
#: for its last one.
TABLE_EVERY = timedelta(hours=12)
PAST_EVERY = timedelta(days=7)
RACE_ROWS = 10
SOCCER, MOTORSPORT = 'Soccer', 'Motorsport'

_TIME = re.compile(r'^\+?\d[\d:]*[.:]\d+$|^\+?\d+ laps?$|^(?:DNF|DNS|DSQ)$', re.IGNORECASE)
_NAME_WORD = r"[^\W\d_a-z][\w.'’-]*"
_WINNER = re.compile(rf'^({_NAME_WORD}(?: (?:(?:de|van|von|di|da|del) )?{_NAME_WORD}){{1,3}}) won\b')


def results_on(cfg: dict) -> bool:
    """`up_next_results`: the Up next channels show results and tables. Off unless set to true."""
    from .output_feed import feed_config
    return feed_config(cfg).get('up_next_results') is True


# ---------------------------------------------------------------------------
# Reading an answer
# ---------------------------------------------------------------------------

def _score(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def result_fields(row: dict, matchup: bool) -> dict:
    """The SportsEvent columns one TheSportsDB row gives its event's result, {} when the row does not
    say it is over or has none: a key left out leaves what is stored alone."""
    if str(row.get('strStatus') or '').strip().upper() not in FINISHED:
        return {}
    if matchup:
        home, away = _score(row.get('intHomeScore')), _score(row.get('intAwayScore'))
        return {} if home is None or away is None else {'home_score': home, 'away_score': away}
    race = read_race(row.get('strResult'))
    return {'race_result': json.dumps(race)} if race else {}


def read_race(text) -> dict:
    """{'winner': name, 'rows': [[place, name, team, gap]]} from a race's strResult, the rows [] when it
    is a sentence, or {} when it gives neither."""
    if not isinstance(text, str) or not text.strip():
        return {}
    rows = []
    for line in text.splitlines():
        cells = [c for c in (c.strip().lstrip('/').strip() for c in line.split('\t')) if c]
        if len(cells) < 2 or cells[0] != str(len(rows) + 1):
            if rows:
                break       # the first table ended: a championship table can follow it
            continue
        names = cells[1:]
        while names and names[0].isdecimal():
            names = names[1:]       # the grid place and the car's number
        if not names:
            break
        gap = next((c for c in names[2:] if _TIME.match(c)), '')
        rows.append([len(rows) + 1, names[0], names[1] if len(names) > 1 and not _TIME.match(names[1]) else '',
                     re.sub(r'(\.\d{3})\d+$', r'\1', re.sub(r'^0(?=\d:)', '', gap))])
        if len(rows) == RACE_ROWS:
            break
    if rows:
        return {'winner': rows[0][1], 'rows': rows}
    said = _WINNER.match(text.strip())
    return {'winner': said.group(1), 'rows': []} if said else {}


def race_of(event) -> dict:
    return json.loads(event.race_result) if event.race_result else {}


def is_race(event) -> bool:
    """A field event that is raced for a result, a sprint included: not a practice or a qualifying."""
    return not event.home_team_id and not event.away_team_id and event_session(event).kind not in NOT_RACES


def has_result(event) -> bool:
    return event.home_score is not None or bool(event.race_result)


def read_table(rows: list) -> list:
    """A lookuptable answer as [[place, team id, name, played, won, drawn, lost, goals for, against,
    points, form]], the rows that read as one, by place."""
    out = []
    for row in rows:
        numbers = [_score(row.get(k)) for k in ('intRank', 'idTeam', 'intPlayed', 'intWin', 'intDraw', 'intLoss',
                                                'intGoalsFor', 'intGoalsAgainst', 'intPoints')]
        name = row.get('strTeam')
        if None in numbers or not isinstance(name, str) or not name.strip():
            continue
        place, team = numbers[:2]
        form = ''.join(c for c in str(row.get('strForm') or '').upper() if c in 'WDL')[:5]
        out.append([place, team, name.strip(), *numbers[2:], form])
    return sorted(out)


# ---------------------------------------------------------------------------
# What is stored
# ---------------------------------------------------------------------------

def _over(now: datetime, back: timedelta, league_ids):
    """The events of `league_ids` that started within `back` and are not called off, newest first."""
    return (SportsEvent.query.filter(
        SportsEvent.league_id.in_(league_ids), SportsEvent.start_at < now, SportsEvent.start_at > now - back,
        SportsEvent.postponed.is_(False), SportsEvent.missing_since.is_(None))
        .order_by(SportsEvent.start_at.desc(), SportsEvent.id))


def same_event(event) -> tuple:
    """What makes two stored events one: TheSportsDB can list a game twice under two ids
    (dev/changelog/2368), each side's home and away the other's."""
    names = frozenset(n.casefold() for n in (event.home_name, event.away_name) if n) or event.name.casefold()
    return event.league_id, event.start_at, names


def results(league_ids, now: datetime, scope: dict) -> dict:
    """{league id: [SportsEvent]}: the followed events of the last RESULT_DAYS with a result, newest
    first, a game listed twice once. One query."""
    out, seen = {}, set()
    if not league_ids:
        return out
    from .sports_data import event_shape_is_matchup
    for event in _over(now, timedelta(days=RESULT_DAYS), league_ids).filter(
            or_(SportsEvent.home_score.isnot(None), SportsEvent.race_result.isnot(None))):
        whole, teams = scope.get(event.league_id, (False, frozenset()))
        if not (whole or {event.home_team_id, event.away_team_id} & teams) or same_event(event) in seen:
            continue
        # The result its shape is drawn with. TheSportsDB can turn a field event into a game (or
        # back) after its result was read, and the other shape's result says nothing about it.
        if not (event.home_score is not None and event.away_score is not None
                if event_shape_is_matchup(event) else is_race(event) and event.race_result):
            continue
        seen.add(same_event(event))
        out.setdefault(event.league_id, []).append(event)
    return out


def last_races(league_ids, now: datetime, on_now=frozenset()) -> dict:
    """{league id: SportsEvent}: each league's newest race that is over, whether or not its result is
    known. `on_now` are the ids of events still on, such as a race of many hours. One query."""
    out = {}
    if not league_ids:
        return out
    for event in (SportsEvent.query.filter(
            SportsEvent.league_id.in_(league_ids), SportsEvent.home_team_id == 0, SportsEvent.away_team_id == 0,
            SportsEvent.postponed.is_(False), SportsEvent.missing_since.is_(None),
            SportsEvent.start_at < now).order_by(SportsEvent.start_at.desc(), SportsEvent.id)):
        if (event.league_id not in out and event.id not in on_now and is_race(event)
                and (has_result(event) or event.start_at < now - RESULT_AFTER)):
            out[event.league_id] = event
    return out


def races_to_keep(cfg: dict, now: datetime) -> set:
    """The sports_events ids retention leaves: each followed league's last race, so its channel always
    has one (sports_data._prune()). None while the switch is off."""
    if not results_on(cfg):
        return set()
    from .sports_feed import follow_scope
    return {e.id for e in last_races(set(follow_scope()), now).values()}


# ---------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------

def _shown(cfg: dict) -> tuple:
    """(leagues with an Up next channel of their own on, leagues only the one for everything shows),
    both empty while the switch or the output is off."""
    from .output_feed import feed_config, is_enabled
    if not results_on(cfg) or not is_enabled(feed_config(cfg)):
        return set(), set()
    from .sports_feed import follow_scope
    from .sports_up_next import channels
    chans = channels()
    own = {c.league.id for c in chans if not c.everything}
    return own, (set(follow_scope()) - own if any(c.everything for c in chans) else set())


def missing(cfg: dict, now: datetime) -> list:
    """The events an Up next channel that is on would show a result of, that are over and have none,
    newest first, and are due to be asked about. A few queries."""
    own, mixed = _shown(cfg)
    if not own | mixed:
        return []
    from .sports_feed import follow_scope
    from .sports_times import called_off
    scope, out = follow_scope(), []
    races = {e.id for e in last_races(own, now).values()}
    asked = or_(SportsEvent.start_at > now - timedelta(days=RESULT_DAYS), SportsEvent.id.in_(races))
    newest = 0
    for event in _over(now - RESULT_AFTER, timedelta(days=3660), own | mixed).filter(asked):
        whole, teams = scope.get(event.league_id, (False, frozenset()))
        matchup = bool(event.home_team_id or event.away_team_id)
        if not (whole or {event.home_team_id, event.away_team_id} & teams) or called_off(event):
            continue
        if not matchup and not is_race(event):
            continue
        newest += 1
        if event.league_id not in own and newest > EVERY_LEAGUE_RESULTS:
            continue
        if (has_result(event) or (event.result_tries or 0) >= len(WAITS)
                or (event.result_next_at is not None and event.result_next_at > now)):
            continue
        out.append(event)
    return out


def ask_due(cfg: dict, now: datetime) -> bool:
    """Put the one call that gives the newest missing result in the queue, due now. Its round when that
    came back whole, which gives every other result of the round too, else the event by its number.
    Whether there was one."""
    events = missing(cfg, now)
    if not events:
        db.session.rollback()
        return False
    leagues = {lg.id: lg for lg in SportsLeague.query.filter(SportsLeague.id.in_({e.league_id for e in events}))}
    rounds = {f'round:{leagues[e.league_id].tsdb_id}:{e.season}:{e.round}' for e in events
              if e.season and e.round is not None}
    whole = {t for (t,) in db.session.query(SportsFetch.target).filter(
        SportsFetch.target.in_(rounds), SportsFetch.outcome.notin_((SPORTS_FETCH_CAPPED, SPORTS_FETCH_CAPPED_PAST)))}
    from .sports_reads import _target
    targets = {e.id: _target(e, leagues[e.league_id], rounds - whole) for e in events}
    target, kind = targets[events[0].id]
    ids = [i for i, (t, _k) in targets.items() if t == target]
    league_id = events[0].league_id
    db.session.rollback()
    _queue(target, kind, league_id, ids, now)
    log.info('TheSportsDB %s: due now, for %s still missing', target, 'a result' if len(ids) == 1 else f'{len(ids)} results')
    return True


@retry_on_locked()
def _queue(target: str, kind: str, league_id: int, event_ids: list, now: datetime):
    """The ask and the count of it are one write, so a crash between them cannot ask forever."""
    row = SportsFetch.query.filter_by(target=target).first()
    if row is None:
        db.session.add(SportsFetch(target=target, kind=kind, league_id=league_id, next_due_at=now))
    elif row.next_due_at is None or row.next_due_at > now:
        row.next_due_at = now
    for event in SportsEvent.query.filter(SportsEvent.id.in_(event_ids)):
        tries = event.result_tries or 0
        event.result_next_at = now + WAITS[min(tries, len(WAITS) - 1)]
        event.result_tries = tries + 1
    db.session.commit()


def ask_due_guarded(cfg: dict, now: datetime) -> bool:
    """ask_due() for the worker's tick, whose own work must not stop for it."""
    try:
        return ask_due(cfg, now)
    except Exception:
        db.session.rollback()
        log.exception('TheSportsDB: the missing results could not be asked for')
        return False


def fetch_league_facts_guarded(cfg: dict, settings: dict, now: datetime):
    """fetch_league_facts() for the worker's tick, as ask_due_guarded() is."""
    try:
        return fetch_league_facts(cfg, settings, now)
    except Exception:
        db.session.rollback()
        log.exception('TheSportsDB: a league\'s table or last race could not be asked for')
        return None


def fetch_league_facts(cfg: dict, settings: dict, now: datetime):
    """The one call due for a league's table, or for the last race of a series with none stored (its
    season over before it was followed). Called by sports_data.tick() with its client lock held and its
    pace already checked. The outcome, or None when nothing was due."""
    own, _mixed = _shown(cfg)
    if not own:
        return None
    due = (SportsLeague.query.filter(
        SportsLeague.id.in_(own), SportsLeague.sport.in_((SOCCER, MOTORSPORT)),
        or_(SportsLeague.facts_next_at.is_(None), SportsLeague.facts_next_at <= now))
        .order_by(SportsLeague.facts_next_at, SportsLeague.id).all())
    have = last_races({lg.id for lg in due if lg.sport == MOTORSPORT}, now)
    found = next(((lg.id, lg.tsdb_id, lg.sport, lg.current_season) for lg in due if lg.id not in have), None)
    db.session.rollback()       # holds no read transaction across the outbound call
    if found is None:
        return None
    league_id, tsdb_id, sport, season = found
    from .sports_data import Answer, _call
    if sport == SOCCER:
        what = f'table:{tsdb_id}'
        answer = _call('lookuptable', {'l': tsdb_id, **({'s': season} if season else {})}, 'table', blank_is_empty=True)
    else:
        what = f'past:{tsdb_id}'
        answer = _call('eventspastleague', {'id': tsdb_id}, 'events')
    log.info('TheSportsDB %s: %s%s', what, answer.outcome, f' ({answer.reason})' if answer.reason else '')
    try:
        _store_facts(league_id, what, answer, settings, now)
    except Exception:       # the pace must survive whatever an answer does to the write, as in tick()
        db.session.rollback()
        log.exception('TheSportsDB %s: the answer could not be stored', what)
        _store_facts(league_id, what, Answer(SPORTS_FETCH_REFUSED, reason='the answer could not be stored'), settings, now)
        return SPORTS_FETCH_REFUSED
    return answer.outcome


@retry_on_locked()
def _store_facts(league_id: int, what: str, answer, settings: dict, now: datetime):
    from .sports_data import REFUSED_RETRY_HOURS, _note_call, _parse_rows, _state, _store_parsed
    _note_call(_state(), settings, answer, now)
    league = db.session.get(SportsLeague, league_id)
    if league is not None:
        if answer.outcome == SPORTS_FETCH_RATE_LIMITED:
            league.facts_next_at = now      # the backed-off pace is the wait
        elif answer.outcome == SPORTS_FETCH_REFUSED:
            league.facts_next_at = now + timedelta(hours=REFUSED_RETRY_HOURS)
        elif answer.outcome != SPORTS_FETCH_OK:
            raise ValueError(f'unknown sports fetch outcome {answer.outcome!r}')
        elif league.sport == SOCCER:
            table = read_table(answer.rows)
            league.standings = json.dumps(table) if table else None
            league.facts_next_at = now + TABLE_EVERY
        else:
            parsed, _dropped = _parse_rows(answer.rows, league)
            _store_parsed(league, [p for p in parsed if is_race(SimpleNamespace(**p))], now,
                          SimpleNamespace(kind=SPORTS_KIND_PAST, target=what))
            league.facts_next_at = now + PAST_EVERY
    db.session.commit()
