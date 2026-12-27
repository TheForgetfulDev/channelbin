"""What event is on a channel, and when: the ONE answer ChannelBin TV's event guide hides, sorts and
names rows by (dev/docs/DESIGN-own-player.md 15.4, dev/changelog/2374), and the times a channel is
shown in a category that hides the ones with nothing on (shown_times(), 15.2).

An event channel's guide is mostly filler. Of 7,800 event and team channels with a guide on prod,
6,200 had listings that only repeat the channel's name, and most of the rest say `No Game Today`,
`Tonight @ 8:15 PM EST` or `Signing Off` between games. Read raw, such a guide says something is
always on. So each channel gets one of four answers (STATES):

  ordinary  on all day: its guide is real, varied programs (NBA TV in a pay-per-view category). Its
            category says nothing about this: MLB Network sits in `US| MLB PPV`, and a lineup's
            `NFL Package` of numbered event channels has no word event_channels.EVENT_CATEGORY knows.
  events    at least one event is on or coming inside HORIZON: a guide listing that is not filler,
            or a game or a date only the channel's name gives.
  quiet     its guide or its name says there is nothing on.
  unknown   neither says anything: no guide, one that has run out, or one that only repeats a name.

A match is read, never made: the games are sports_match's strong ones, less replays and those a
person called wrong. "Use PPV, event and team channels" is not asked (sports_match.not_left_off()):
it decides what ChannelBin takes a game from by itself, and this only says what a channel shows.
Nothing here writes, and nothing decides what a play is fed from.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from . import event_names, output_feed, sports_match
from .event_channels import GAME_LENGTH
from .tz_utils import to_naive_utc

STATE_ORDINARY = 'ordinary'
STATE_EVENTS = 'events'
STATE_QUIET = 'quiet'
STATE_UNKNOWN = 'unknown'
STATES = (STATE_ORDINARY, STATE_EVENTS, STATE_QUIET, STATE_UNKNOWN)

#: Where an event was read from.
FROM_GUIDE = 'guide'
FROM_NAME = 'name'

#: How far ahead an event is told.
HORIZON = timedelta(hours=48)
#: How far back listings are read, so a guide is judged by more than what is left of today and a
#: name repeated in blocks is seen repeating.
LOOK_BACK = timedelta(hours=12)

#: How long after its listed end an event's channel stays up, since games run long and a guide says
#: a game has ended the minute its time is up.
GRACE = timedelta(hours=1)
#: How long after its listed end an event is still told as the one just over, for a channel someone
#: is still watching. Shorter than LOOK_BACK, which is as far back as listings are read.
KEEP_OVER = timedelta(hours=6)
#: A channel being watched stays up this long past each time it is asked about. A TV asks again a
#: minute before the end of it.
WATCHED_FOR = timedelta(minutes=30)
#: And from this long before it: a TV's clock may be behind ours, and it looks at it every 20 seconds.
CLOCK_SLACK = timedelta(minutes=5)

#: A listing this long is a day's placeholder, never one event's own block
#: (sports_match._drop_listed() draws the same line).
ALL_DAY = timedelta(hours=12)

#: An ordinary channel's guide: at least this much of it is real programs, this many hours of
#: them, and this many different titles.
ORDINARY_SHARE = 0.75
ORDINARY_LENGTH = timedelta(hours=12)
ORDINARY_TITLES = 4

#: The same title this many times in a row and for this long, saying nothing more each time, is no
#: program: a channel's name from before it was renamed, `NBA | New York Knicks` every hour until
#: the game, `Every Sunday Afternoon` on RedZone all week. A block of LONG_BLOCK or more counts even
#: with a description, which is then the channel's and not a program's.
REPEAT_RUN = 3
REPEAT_LENGTH = timedelta(hours=6)
LONG_BLOCK = timedelta(hours=4)
#: A repeat in blocks shorter than this may be a marathon of one show, so it says nothing about
#: whether the channel is an ordinary one, either way.
SHORT_BLOCK = timedelta(minutes=90)

_NOTHING = re.compile(r'\bno\s+(?:event|game|match|stream|fixture)', re.IGNORECASE)
_DAY = (r'(?:today|tonight|tomorrow|(?:mon|tues|wednes|thurs|fri|satur|sun)day'
        r'|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?)')
#: A title that names no program: what guides fill an event channel's hours with. Anchored at the
#: start, and the day words only before a clock, so `Tonight Show` and `Sunday Night Football` are
#: programs.
_FILLER_TITLE = re.compile(
    r'^\W*(?:no\s+(?:event|game|match|stream|fixture)s?\b'
    r'|(?:game|event|match|race)\s+(?:has\s+)?ended\b|sign(?:ing)?\s+off\b|off\s+air\b|check\s+fixtures\b'
    r'|next\s+(?:game|event|match|race|fixture)\b'
    rf'|{_DAY}\s*@\s*\d)', re.IGNORECASE)
#: A channel named so is on all day, when neither its guide nor its name's own event says better.
_ALWAYS_ON_NAME = re.compile(r'24\s*/\s*7|\bnetwork\b|\bred\s*zone\b', re.IGNORECASE)


def says_nothing_on(name: Optional[str]) -> bool:
    """Whether a channel's name says it carries nothing: an event slot between events
    (`- NO EVENT STREAMING - | 8K EXCLUSIVE | US: NBA PASS PPV 1`)."""
    return bool(name) and _NOTHING.search(name) is not None


def is_filler_title(title: Optional[str]) -> bool:
    """Whether a listing's title says when something is on, or that nothing is, in place of a
    program."""
    return _FILLER_TITLE.match(title or '') is not None


@dataclass(frozen=True)
class Game:
    """The matched game: its id and league, its name as ChannelBin says it (Away at Home), and that
    with the teams' cities left out, on a sports channel alone ('' anywhere else): only those rows
    are named after their game (output_arrangement.tv_games())."""
    id: int
    name: str
    league: str
    short: str = ''


@dataclass(frozen=True)
class Event:
    """One event on one channel. `start` and `stop` are None when only a day is known, which is
    then `day`: the date as the channel's name writes it, with no time zone anyone can tell."""
    source: str
    title: str
    start: Optional[datetime] = None
    stop: Optional[datetime] = None
    day: Optional[date] = None
    game: Optional[Game] = None


@dataclass(frozen=True)
class ChannelEvents:
    """`guide` is whether the channel has a guide that reaches past now, whatever it lists: False is
    "missing or out of date". `over` is the event that ended last, inside KEEP_OVER, while no other is
    on: it may be running long."""
    state: str
    guide: bool
    events: tuple = ()
    over: Optional[Event] = None


@dataclass
class _Listing:
    title: str
    sub_title: str
    described: bool
    start: datetime
    stop: datetime
    filler: bool = False
    #: Filler that may be a marathon (SHORT_BLOCK).
    maybe_show: bool = False

    @property
    def length(self) -> timedelta:
        return self.stop - self.start


@dataclass
class _Stream:
    """What was read of one provider channel."""
    names: set = field(default_factory=set)
    listings: list = field(default_factory=list)
    #: {listing start: [(live, Game)]} of the listings matched to a game. Not live is a replay, or
    #: a game that is off.
    listed: dict = field(default_factory=dict)
    #: [(live, Game, (start, stop) or None)] of the games a name of it gives. No window is a race
    #: whose time nobody has listed.
    named: list = field(default_factory=list)


def _key(text) -> str:
    return (text or '').strip().lower()


def _mark_filler(stream: _Stream) -> None:
    """Sets `filler` on every listing that names no program. A listing that only repeats a name is
    kept when the matcher found a game in it: it has a description, or it would not have been read."""
    listings = stream.listings
    run, repeated = [], set()
    for item in listings:
        if item.sub_title or (item.described and item.length < LONG_BLOCK):
            run = []
            continue
        if run and (_key(run[-1].title) != _key(item.title) or run[-1].stop < item.start):
            run = []
        run.append(item)
        if len(run) >= REPEAT_RUN and item.stop - run[0].start >= REPEAT_LENGTH:
            repeated.add(_key(item.title))
    for item in listings:
        title = _key(item.title)
        says_more = item.sub_title or (item.described and item.length < LONG_BLOCK)
        only_a_name = (title in repeated and not says_more) or (title in stream.names and not item.sub_title)
        item.filler = (not title or item.length >= ALL_DAY or is_filler_title(item.title)
                       or (only_a_name and item.start not in stream.listed))
        item.maybe_show = (item.filler and title in repeated and title not in stream.names
                           and item.length < SHORT_BLOCK and not is_filler_title(item.title))


def _on_all_day(stream: _Stream, now: datetime) -> bool:
    """Whether the guide is an ordinary channel's: real programs through most of the hours it
    covers, its gaps counted against it. A matched game counts neither way, so a slot with games
    all Saturday is not one and a network with a game tonight still is."""
    skip = [x for x in stream.listings if x.maybe_show or x.start in stream.listed]
    rest = [x for x in stream.listings if not (x.maybe_show or x.start in stream.listed)]
    real = [x for x in rest if not x.filler]
    if not real or not any(x.stop > now for x in real):
        return False
    hours = sum((x.length for x in real), timedelta())
    covered = max(x.stop for x in stream.listings) - stream.listings[0].start
    covered -= sum((x.length for x in skip), timedelta())
    return (hours >= ORDINARY_LENGTH and len({_key(x.title) for x in real}) >= ORDINARY_TITLES
            and hours >= ORDINARY_SHARE * covered)


def _from_guide(stream: _Stream, now: datetime) -> list:
    """The events a channel's guide lists that are not over. A listing matched only to a replay, or
    to a game that is called off, is none; a real one matched to nothing is, with no game."""
    out = []
    for item in stream.listings:
        if item.filler or item.stop <= now:
            continue
        found = stream.listed.get(item.start, ())
        games = [game for live, game in found if live]
        if found and not games:
            continue
        title = f'{item.title}: {item.sub_title}' if item.sub_title else item.title
        out.append(Event(FROM_GUIDE, title, item.start, item.stop, game=games[0] if games else None))
    return out


def _from_name(name: str, stream: _Stream, listed: list, now: datetime) -> tuple:
    """(events, whether the name says nothing is on) read from the channel's name, for the hours its
    guide lists nothing real. A matched game's time is the game's. With none matched, a clock with a
    time zone is a time and anything less is a day."""
    def free(start, stop) -> bool:
        return not any(e.start < stop and e.stop > start for e in listed)

    # A name match outlives its game, so one of a game that is over says nothing about today's name.
    current = [x for x in stream.named if x[2] is None or x[2][1] > now]
    have = {e.game.id for e in listed if e.game is not None}
    timed = [Event(FROM_NAME, game.name, *window, game=game) for live, game, window in current
             if live and window is not None and window[0] < now + HORIZON
             and game.id not in have and free(*window)]
    untimed = [game for live, game, window in current if live and window is None]
    if timed or (current and not untimed):
        return timed, True
    game = untimed[0] if untimed else None
    title = game.name if game is not None else name
    read = event_names.read(name, now)
    if read.status == event_names.STATUS_END or says_nothing_on(name):
        return [], True
    clock = read.clock
    if clock.level == event_names.LEVEL_TZ:
        start, stop = clock.at, clock.at + GAME_LENGTH
        fits = stop > now and start < now + HORIZON and free(start, stop)
        return ([Event(FROM_NAME, title, start, stop, game=game)] if fits else []), True
    if clock.level == event_names.LEVEL_DATE:
        # It counts until the date is over in the last time zone. A listing stands for it when it is
        # on that date in UTC, or in the evening after it in America; the days beside it do not.
        midnight = datetime.combine(clock.day, datetime.min.time())
        fits = (midnight + timedelta(hours=36) > now and midnight - timedelta(hours=14) < now + HORIZON
                and free(midnight, midnight + timedelta(hours=30)))
        return ([Event(FROM_NAME, title, day=clock.day, game=game)] if fits else []), True
    if clock.level == event_names.LEVEL_NONE:
        return [], game is not None
    raise ValueError(f'unknown clock level {clock.level!r}')


def _order(event: Event) -> tuple:
    return (event.start or datetime.combine(event.day, datetime.min.time()), event.title)


def judge(names, stream: _Stream, now: datetime) -> ChannelEvents:
    """One channel's answer from what was read of it. No query. `names` is what the channel is
    called, the name it is shown under first: the next is read only when that one says nothing about
    today. Empty for a merged channel, which a person named."""
    stream.listings.sort(key=lambda x: (x.start, x.stop))
    _mark_filler(stream)
    guide = any(x.stop > now for x in stream.listings)
    if _on_all_day(stream, now):
        return ChannelEvents(STATE_ORDINARY, guide)
    listed = _from_guide(stream, now)
    for name in names or ('',):
        named, name_knows = _from_name(name, stream, listed, now)
        if name_knows:
            break
    events = tuple(sorted(listed + named, key=_order))
    over = _just_over(names, stream, events, now)
    if events:
        return ChannelEvents(STATE_EVENTS, guide, events, over)
    if not name_knows and any(_ALWAYS_ON_NAME.search(name) for name in names):
        return ChannelEvents(STATE_ORDINARY, guide)
    not_live = {start for start, found in stream.listed.items() if not any(live for live, _game in found)}
    if name_knows or any(x.stop > now and (is_filler_title(x.title) or x.start in not_live)
                         for x in stream.listings):
        return ChannelEvents(STATE_QUIET, guide, over=over)
    return ChannelEvents(STATE_UNKNOWN, guide, over=over)


def last_over(events, now: datetime) -> Optional[Event]:
    """The event that ended last inside KEEP_OVER, or None while another is on."""
    if any(e.start is not None and e.start <= now < e.stop for e in events):
        return None
    ended = [e for e in events if e.stop is not None and now - KEEP_OVER < e.stop <= now]
    return max(ended, key=lambda e: e.stop, default=None)


def _just_over(names, stream: _Stream, events: tuple, now: datetime) -> Optional[Event]:
    """last_over() of one channel, read as judge() reads what is to come, from KEEP_OVER ago."""
    since = now - KEEP_OVER
    listed = _from_guide(stream, since)
    for name in names or ('',):
        named, name_knows = _from_name(name, stream, listed, since)
        if name_knows:
            break
    return last_over([*events, *listed, *named], now)


def shown_times(one: ChannelEvents, hours: int, now: datetime, tz, watched: bool = False) -> Optional[tuple]:
    """((from, until), ...) a channel is shown in a category that hides the ones with nothing on:
    from `hours` before each event to GRACE after its listed end, the whole of the day in `tz` for
    an event with a day and no time, and now while someone is watching it. In order, none touching
    another, none already over. None for an ordinary channel, which is never hidden."""
    if one.state == STATE_ORDINARY:
        return None
    times = []
    for event in (*one.events, *((one.over,) if one.over is not None else ())):
        if event.start is not None:
            times.append((event.start - timedelta(hours=hours), event.stop + GRACE))
        else:
            day = datetime.combine(event.day, datetime.min.time())
            times.append(tuple(to_naive_utc(d.replace(tzinfo=tz)) for d in (day, day + timedelta(days=1))))
    if watched:
        times.append((now - CLOCK_SLACK, now + WATCHED_FOR))
    out = []
    for start, until in sorted(t for t in times if t[1] > now):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(until, out[-1][1]))
        else:
            out.append((start, until))
    return tuple(out)


def is_hidden(times: Optional[tuple], now: datetime) -> bool:
    """Whether a channel with these shown_times() is hidden right now."""
    return times is not None and not any(start <= now < until for start, until in times)


def _read(stream_ids: set, now: datetime) -> dict:
    """{provider channel id: _Stream}: the names, the listings and the matches, each in one query. A
    game a name gives is at the time ChannelBin has for the game (sports_feed.event_window())."""
    from . import db
    from .database import (Channel, EPGEntry, SPORTS_AIRING_REPLAY, SPORTS_MATCH_KIND_CHANNEL_NAME,
                           SPORTS_MATCH_KIND_GUIDE)
    from .db_utils import in_ids
    from .sports_data import event_game_name
    from .sports_feed import event_window
    from .sports_times import called_off
    out = {i: _Stream() for i in stream_ids}
    if not out:
        return out
    ids = list(out)
    for pc, *names in (db.session.query(Channel.provider_channel_id, Channel.name, Channel.lineup_name)
                       .filter(in_ids(Channel.provider_channel_id, ids)).distinct()):
        out[pc].names.update(_key(name) for name in names if name)
    described = db.func.coalesce(db.func.trim(EPGEntry.description), '') != ''
    for pc, title, sub_title, has_text, start, stop in (
            db.session.query(EPGEntry.provider_channel_id, EPGEntry.title, EPGEntry.sub_title, described,
                             EPGEntry.start_time, EPGEntry.stop_time)
            .filter(in_ids(EPGEntry.provider_channel_id, ids), EPGEntry.stop_time > now - LOOK_BACK,
                    EPGEntry.start_time < now + HORIZON).yield_per(500)):
        out[pc].listings.append(_Listing(title or '', (sub_title or '').strip(), bool(has_text), start, stop))
    for pc, kind, airing, listed_at, event, league in sports_match.strong_on_streams(ids, now):
        game = Game(event.id, event_game_name(event), league)
        live = airing != SPORTS_AIRING_REPLAY and not event.postponed and not called_off(event)
        if kind == SPORTS_MATCH_KIND_GUIDE:
            out[pc].listed.setdefault(listed_at, []).append((live, game))
        elif kind == SPORTS_MATCH_KIND_CHANNEL_NAME:
            window = event_window(event)
            # With no window it is a race nobody lists a time for, or a game that is off: over once
            # its date is, wherever that is.
            if window is not None or (event.start_at is not None and event.start_at + timedelta(hours=36) > now):
                out[pc].named.append((live, game, window))
        else:
            raise ValueError(f'unknown match kind {kind!r}')
    return out


def _of_sports_channels(rows: list, cfg, accounts, now: datetime) -> dict:
    """{feed id: ChannelEvents} for ChannelBin's own sports channels, whose guide is their games."""
    from .channel_groups import blocked_account_ids_now
    from .sports_data import event_game_name
    from .sports_feed import guide_programs
    from .sports_up_next import short_name, teams_of
    if not rows:
        return {}
    allowed = output_feed.play_accounts(output_feed.feed_config(cfg), accounts)
    league = {row.row.row.id: row.row.league.name for row in rows}
    found = {row_id: [] for row_id in league}
    programs = guide_programs([row.row for row in rows], now - KEEP_OVER, (HORIZON + KEEP_OVER) / timedelta(days=1),
                              blocked=blocked_account_ids_now(), allowed=allowed, asked_at=now)
    teams = teams_of([program.event for program in programs])
    for program in programs:
        game = Game(program.event.id, event_game_name(program.event), league[program.row_id],
                    short_name(program.event, teams))
        found[program.row_id].append(Event(FROM_GUIDE, program.title, program.start, program.stop, game=game))
    out = {}
    for row in rows:
        events = found[row.row.row.id]
        coming = tuple(e for e in events if e.stop > now)
        out[row.feed_id] = ChannelEvents(STATE_EVENTS if coming else STATE_QUIET, True, coming, last_over(events, now))
    return out


def events_on(rows, cfg=None, accounts=None, now: Optional[datetime] = None) -> dict:
    """{feed id: ChannelEvents} for `rows` (output_feed.FeedRow), every one of them. `accounts` is the
    asking login's own account list, which a sports channel's games are told from. A fixed number of
    queries however many channels there are."""
    now = now or datetime.utcnow()
    singles = (output_feed.KIND_CHANNEL, output_feed.KIND_DYNAMIC)
    merged = (output_feed.KIND_GROUP, output_feed.KIND_DYNAMIC_GROUP)
    own = (output_feed.KIND_UP_NEXT, output_feed.KIND_PIP)
    streams = _read({row.listings_provider_channel_id for row in rows
                     if row.kind in singles + merged and row.listings_provider_channel_id is not None}, now)
    out = _of_sports_channels([row for row in rows if row.kind == output_feed.KIND_SPORTS], cfg, accounts, now)
    judged = {}
    for row in rows:
        if row.kind in singles + merged:
            names = tuple(dict.fromkeys(n for n in (row.name, row.row.name) if n)) if row.kind in singles else ()
            key = (row.listings_provider_channel_id, names)
            if key not in judged:
                stream = streams.get(row.listings_provider_channel_id) or _Stream()
                judged[key] = judge(names, stream, now)
            out[row.feed_id] = judged[key]
        elif row.kind in own:
            out[row.feed_id] = ChannelEvents(STATE_ORDINARY, True)
        elif row.kind != output_feed.KIND_SPORTS:
            raise ValueError(f'unknown feed row kind {row.kind!r}')
    return out
