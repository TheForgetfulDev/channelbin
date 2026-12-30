"""The Up next channels on the output feed (dev/changelog/1614).

An Up next channel is always ChannelBin's own picture, a page every 10 s with its number and a ring
that empties until the next one, saying where each game is on. There is one per league and one for
everything followed. app/output_feed.py serves them as its fourth kind of feed channel; this module
is which ones are served, their switch and what their pages show. Their clips are made on tune-in,
never ahead (dev/changelog/1615).

What each shows (dev/mockups/113, dev/changelog/2369):

* One league's: its next game big in its two teams' colors and badges with the later ones as stripes
  under it, as a waiting screen is drawn (dev/mockups/55's look 7).
* The one for everything: every league in one list by start time, eight stripes a page, each with its
  league's logo and name, for the next MIXED_DAYS days however many pages that is.
* Both, while the results switch is on (app/sports_results.py): after the games, the latest results
  eight to a page, and on a league's own its last race's finishing order or the top of its table.

Rules this module holds, each guarded in tests/test_sports_up_next.py:

* Watch only and feed only, like a sports channel: never in the TV Guide, nothing records from it,
  and it never plays a provider's stream, so it takes no connection in any feed mode.
* A row of sports_up_next_channels is an identity: a league's row id is its feed id, so a switch
  going off or a follow ending keeps the row. The one for everything followed is league 0 and its
  feed id is fixed (output_feed.UP_NEXT_FEED_BASE), so it has one before its row exists.
* The switch is a person's, written by set_up_next() and nothing else, and off until turned on.
  A league's channel is served while its switch is on and something in the league is followed,
  read where it is served, as a sports channel's is.
* No page has a line at its foot (dev/changelog/2368): TheSportsDB is credited in the
  channel's guide entry and on the Sports pages.
* A game TheSportsDB lists twice is one stripe (sports_results.same_event()).
* A score is shown only while the results switch is on.
* coming() tells ChannelBin TV the same games as data, for its guide's row (dev/changelog/2375): from
  the games and the "where" the pages draw, so the row and the picture never disagree.
"""
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import and_, or_

from . import db, sports_feed, sports_match, sports_results
from .channel_events import says_nothing_on
from .database import (Channel, ChannelGroup, ChannelGroupMember, OutputDynamicMember, OutputListing, ProviderChannel,
                       SportsEvent, SportsFollow, SportsLeague, SportsTeam, SportsUpNextChannel)
from .db_utils import chunked, retry_on_locked
from .fmt_utils import counted

log = logging.getLogger(__name__)

#: The league id of the Up next channel for everything followed.
EVERYTHING = 0
NAME = 'Up next'
#: How far ahead an Up next channel looks: a week, the depth of a full guide, so a game it shows
#: has had its chance to be found in the guide.
UP_NEXT_DAYS = 7
#: A league's own channel pages through up to this many pages of its coming games.
LEAGUE_PAGES = 3
#: The list of every league holds this many days of games. When they have none, the next
#: MIXED_FALLBACK games of the UP_NEXT_DAYS after them.
MIXED_DAYS = 3
MIXED_FALLBACK = 8
#: A table page has room for this many; the free key answers five.
TABLE_ROWS = 6
#: Why a league's switched-on channel is not served (output_feed.FeedRow.left_out).
LEFT_OUT_UNFOLLOWED = 'nothing in its league is followed any more'
NOT_IN_GUIDE = 'Not in your guide yet'
NOT_IN_GUIDE_SHORT = 'Not in guide yet'
#: Past this many more channels a count tells a viewer nothing: a network game is on every local
#: station of every account, 527 streams for one NBA game (dev/changelog/2341).
MANY_MORE = 20


class NotFollowed(Exception):
    """A league's channel was turned on with nothing in the league followed. User-facing."""


@dataclass
class UpNext:
    """One Up next channel. `number` is its feed id less output_feed.UP_NEXT_FEED_BASE: 0 for
    everything followed, else its row's id. `enabled` is the switch; `left_out` says why a channel
    whose switch is on is not served, '' when it is."""
    number: int
    league: Optional[SportsLeague]
    name: str
    enabled: bool
    left_out: str = ''

    @property
    def everything(self) -> bool:
        return self.league is None

    @property
    def served(self) -> bool:
        return self.enabled and not self.left_out


def name_for(league) -> str:
    return NAME if league is None else f'{league.name} up next'


def _followed() -> set:
    return {i for (i,) in db.session.query(SportsFollow.league_id).distinct().all()}


def channels(everything: bool = False, number: int = None) -> list:
    """The Up next channels served now, the one for everything first, then each league's by the
    league's name; or with `everything`, every one that has a row, switched on or off, for the
    IPTV Output page, and the one for everything once anything is followed or its row exists.
    `number` narrows it to that channel. Three queries whatever is stored."""
    q = SportsUpNextChannel.query
    if number is not None:
        q = (q.filter(SportsUpNextChannel.league_id == EVERYTHING) if number == EVERYTHING
             else q.filter(SportsUpNextChannel.id == number, SportsUpNextChannel.league_id != EVERYTHING))
    rows = q.all()
    league_ids = {r.league_id for r in rows if r.league_id != EVERYTHING}
    leagues = ({lg.id: lg for lg in SportsLeague.query.filter(SportsLeague.id.in_(league_ids)).all()}
               if league_ids else {})
    followed = _followed() if league_ids or everything else set()
    out = []
    if number in (None, EVERYTHING):
        row = next((r for r in rows if r.league_id == EVERYTHING), None)
        if row is not None or followed:
            out.append(UpNext(EVERYTHING, None, NAME, bool(row is not None and row.enabled)))
    for row in rows:
        league = leagues.get(row.league_id)
        if league is None:
            continue
        out.append(UpNext(row.id, league, name_for(league), bool(row.enabled),
                          '' if league.id in followed else LEFT_OUT_UNFOLLOWED))
    first = 1 if out and out[0].everything else 0
    out[first:] = sorted(out[first:], key=lambda c: (c.league.name.lower(), c.league.id))
    return out if everything else [c for c in out if c.served]


@retry_on_locked()
def set_up_next(league_id: int, on: bool) -> Optional[int]:
    """A person's switch for an Up next channel: `league_id` EVERYTHING for the one for everything
    followed. Returns its feed number, or None when the league is gone. Raises NotFollowed when a
    league's is turned on with nothing in it followed. Turning it off keeps the row, and with it
    the feed id. Ending a play of one that went off is the caller's, after this commit."""
    if league_id != EVERYTHING:
        if db.session.get(SportsLeague, league_id) is None:
            db.session.rollback()
            return None
        if on and not SportsFollow.query.filter_by(league_id=league_id).first():
            db.session.rollback()
            raise NotFollowed('Follow the league or one of its teams first: its Up next channel shows '
                              'the games you follow.')
    row = SportsUpNextChannel.query.filter_by(league_id=league_id).first()
    if row is None:
        row = SportsUpNextChannel(league_id=league_id, enabled=bool(on), created_at=datetime.utcnow())
        db.session.add(row)
    else:
        row.enabled = bool(on)
    db.session.commit()
    return EVERYTHING if league_id == EVERYTHING else row.id


def league_of(number: int) -> Optional[int]:
    """The league id an Up next channel's number is for (EVERYTHING for 0), or None for a number no
    row holds."""
    if number == EVERYTHING:
        return EVERYTHING
    row = db.session.get(SportsUpNextChannel, number)
    return row.league_id if row is not None and row.league_id != EVERYTHING else None


def switch(league_id: int, on: bool) -> Optional[dict]:
    """A person's switch, end to end: set_up_next(), then, after its commit, every play of a
    channel turned off ended by name. {name, number, on, cut}, or None when the league is gone.
    Raises NotFollowed. Requires an app context."""
    from . import output_feed
    number = set_up_next(league_id, on)
    if number is None:
        return None
    league = db.session.get(SportsLeague, league_id) if league_id != EVERYTHING else None
    cut = 0 if on else output_feed.stop_feed_id(output_feed.feed_id_for_up_next(number),
                                                output_feed.REASON_TAKEN_OFF)
    log.info('Up next: %s turned %s%s', name_for(league), 'on' if on else 'off',
             f', {counted(cut, "play")} cut' if cut else '')
    return {'name': name_for(league), 'number': number, 'on': bool(on), 'cut': cut}


def delete_for_league(league_id: int):
    """Inside sports_data.delete_league()'s unit (through sports_feed.delete_for_league): the
    league's Up next channel goes with it, its id never issued again (AUTOINCREMENT)."""
    if league_id != EVERYTHING:
        SportsUpNextChannel.query.filter_by(league_id=league_id).delete(synchronize_session=False)


# ---------------------------------------------------------------------------
# What a channel's pages show
# ---------------------------------------------------------------------------

def _games_by_league(league_ids, now: datetime) -> dict:
    """{league id: [(SportsEvent, its window)]}: each league's followed games not over, starting
    within UP_NEXT_DAYS, in start order, each at the time its sports channel's block gives it
    (sports_feed.event_window over its listings). A league followed whole shows all its games, one
    where only teams are followed shows those teams' games, as a sports channel and
    sports_feed.followed_coming() do: the switch says the channel "shows the games you follow". Of a
    game listed twice, the one more channels list. Four queries."""
    if not league_ids:
        return {}
    scope = sports_feed.follow_scope()
    start = sports_feed.event_start()
    events = (SportsEvent.query.filter(SportsEvent.league_id.in_(league_ids),
                                       start > now - sports_feed.MAX_LENGTH,
                                       start < now + timedelta(days=UP_NEXT_DAYS),
                                       SportsEvent.postponed.is_(False))
              .order_by(start, SportsEvent.id).all())
    events = [e for e in events if _followed_game(e, scope)]
    listings = sports_match.listing_windows([e.id for e in events], now) if events else {}
    timed = []
    for event in events:
        window = sports_feed.event_window(event, listings.get(event.id, ()))
        if window is not None and window[1] > now:
            timed.append((event, window))
    kept = {}
    for event, window in timed:
        key = sports_results.same_event(event)
        if key not in kept or len(listings.get(event.id, ())) > len(listings.get(kept[key][0].id, ())):
            kept[key] = (event, window)
    out = {}
    for event, window in sorted(kept.values(), key=lambda p: (p[1][0], p[0].id)):
        out.setdefault(event.league_id, []).append((event, window))
    return out


def _followed_game(event, scope: dict) -> bool:
    whole, teams = scope.get(event.league_id, (False, frozenset()))
    return whole or bool({event.home_team_id, event.away_team_id} & teams)


@dataclass
class _Shown:
    """What one channel draws: its coming [(event, window)] in start order, then with results on the
    finished events newest first, a league's last race and its table (sports_results.read_table())."""
    games: list
    results: list = field(default_factory=list)
    race: Optional[SportsEvent] = None
    table: list = field(default_factory=list)

    def events(self) -> list:
        return [e for e, _w in self.games] + self.results + ([self.race] if self.race else [])

    def team_ids(self) -> set:
        return ({i for e in self.events() for i in (e.home_team_id, e.away_team_id) if i}
                | {row[1] for row in self.table})


def _shown(chans: list, now: datetime, cfg: dict, whole_week: bool = False) -> tuple:
    """({channel number: _Shown}, {league id: every followed league, when the channel for everything
    is one of `chans`}). `whole_week` leaves out the cap on a league's own games, which is how many
    its pages have room for. A fixed number of queries whatever is followed."""
    from .sports_screen import SCREEN_GAMES_DRAWN
    followed_ids = _followed() if any(ch.everything for ch in chans) else set()
    followed = ({lg.id: lg for lg in SportsLeague.query.filter(SportsLeague.id.in_(followed_ids)).all()}
                if followed_ids else {})
    own = {ch.league.id: ch.league for ch in chans if not ch.everything}
    by_league = _games_by_league(set(followed) | set(own), now)
    done, races = {}, {}
    results_on = sports_results.results_on(cfg)
    if results_on:
        done = sports_results.results(set(followed) | set(own), now, sports_feed.follow_scope())
        # One that has ended is a result, however long its listing runs on. By the game and not its id: of
        # one listed twice, the list and the results can each have kept a different id.
        over = {sports_results.same_event(e) for events in done.values() for e in events}
        by_league = {k: [g for g in games if sports_results.same_event(g[0]) not in over] for k, games in by_league.items()}
        on_now = {e.id for games in by_league.values() for e, window in games if window[0] <= now}
        races = sports_results.last_races({lg.id for lg in own.values() if lg.sport == sports_results.MOTORSPORT},
                                          now, on_now)
    out = {}
    for ch in chans:
        if ch.everything:
            games = sorted((g for i in followed for g in by_league.get(i, ())), key=lambda p: (p[1][0], p[0].id))
            soon = [g for g in games if g[1][0] < now + timedelta(days=MIXED_DAYS)]
            newest = sorted((e for i in followed for e in done.get(i, ()) if e.home_score is not None
                             or sports_results.race_of(e)), key=lambda e: (e.start_at, -e.id), reverse=True)
            out[ch.number] = _Shown(soon or games[:MIXED_FALLBACK], newest[:sports_results.EVERY_LEAGUE_RESULTS])
        else:
            race = races.get(ch.league.id)
            table = (json.loads(ch.league.standings) if results_on and ch.league.standings
                     and ch.league.sport == sports_results.SOCCER else [])
            most = None if whole_week else SCREEN_GAMES_DRAWN * LEAGUE_PAGES
            out[ch.number] = _Shown(by_league.get(ch.league.id, [])[:most],
                                    [e for e in done.get(ch.league.id, ()) if race is None or e.id != race.id],
                                    race, table[:TABLE_ROWS])
    return out, followed


@dataclass(frozen=True)
class _Listed:
    """A channel a game is listed on, as _where() orders it. `key` is what counts as one channel:
    the stream, which every account carrying it shares, or the merged channel an IPTV player has it
    in. `name` is what a player lists it as; `lead` is False for a copy whose own name stands in."""
    name: str
    key: tuple
    on_output: bool
    health: Optional[float]
    lead: bool = True


def _listed_channels(channel_ids) -> dict:
    """{channel id: _Listed}. Three queries, the first one per 5,000 channels: the channels, the
    merged channels on the IPTV output that hold them, and what its dynamic categories and the
    owner's own send. A category's own Hide is not asked."""
    if not channel_ids:
        return {}
    from .dynamic_categories import sent_filter
    from .output_listings import sent_filter as own_sent
    dynamic = db.session.query(OutputDynamicMember.provider_channel_id,
                               OutputDynamicMember.group_id).filter(sent_filter()).all()
    dynamic += db.session.query(OutputListing.provider_channel_id, OutputListing.group_id).filter(own_sent()).all()
    sent, sent_groups = {pc for pc, _g in dynamic if pc}, {g for _pc, g in dynamic if g}
    merged = {}
    for pc, group_id, name in (
            db.session.query(ChannelGroupMember.provider_channel_id, ChannelGroup.id, ChannelGroup.name)
            .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
            .filter(or_(and_(ChannelGroup.in_guide.is_(True), ChannelGroup.on_output.is_(True)),
                        ChannelGroup.id.in_(sent_groups)))
            .order_by(ChannelGroup.id).all()):
        merged.setdefault(pc, (group_id, name))
    out = {}
    for some in chunked(sorted(channel_ids), 5000):
        for channel_id, own, pc, lineup, lead, in_guide, on, health in (
                db.session.query(Channel.id, Channel.name, ProviderChannel.id, ProviderChannel.name,
                                 ProviderChannel.lead_channel_id, ProviderChannel.in_guide,
                                 ProviderChannel.on_output, ProviderChannel.health_score)
                .join(ProviderChannel, ProviderChannel.id == Channel.provider_channel_id)
                .filter(Channel.id.in_(some)).all()):
            alone = bool(in_guide and on) or pc in sent
            if pc in merged and not alone:
                group_id, name = merged[pc]
                out[channel_id] = _Listed(name, ('merged', group_id), True, health)
            else:
                out[channel_id] = _Listed(lineup or own, ('stream', pc), alone, health,
                                          bool(lineup) or lead in (None, channel_id))
    return out


def _on(first: str, more: int, what: str = 'more channel') -> tuple:
    """(long, short): on `first` and `more` others."""
    if not more:
        return f'On {first}', first
    if more > MANY_MORE:
        return f'On {first} and many more', f'{first} + more'
    return f'On {first} and {counted(more, what)}', f'{first} +{more}'


def _where(event, start: datetime, carrying: list, listed: list, chans: dict, named=None) -> tuple:
    """(long, short): where a game is on. ChannelBin's own sports channel carrying it, else a
    channel whose guide lists it and how many more, else, for a game no guide lists, the channel
    whose name mentions it that Record would take (`named`, a NameSource, dev/changelog/1643), else
    not in the guide.

    Of the channels listing it, the one named is the nearest its start, then one on the IPTV output,
    which the person watching this can tune to, then the healthiest. One whose name says nothing is
    on is never named or counted, unless another account's name for the same stream has caught up. A
    stream counts once however many accounts carry it."""
    if carrying:
        return _on(carrying[0].name, len(carrying) - 1, 'other channel')
    best = {}
    for channel_id, _a, begin, _e, _listed in sports_feed.with_the_game(listed, event):
        ch = chans.get(channel_id)
        if ch is not None:
            health = ch.health if ch.health is not None else -1.0
            rank = (says_nothing_on(ch.name), abs(begin - start), not ch.on_output, -health,
                    not ch.lead, ch.name.lower(), channel_id)
            if ch.key not in best or rank < best[ch.key][0]:
                best[ch.key] = (rank, ch.name)
    found = sorted(v for v in best.values() if not v[0][0])
    if found:
        return _on(found[0][1], len(found) - 1)
    if best:
        # Listed, but on nothing whose name a person would tune to.
        n = counted(len(best), 'channel')
        return f'Listed on {n}', f'On {n}'
    if named is not None:
        return _on(named.pick.named.said_by, len({n.channel_id for n in named.names}) - 1)
    return NOT_IN_GUIDE, NOT_IN_GUIDE_SHORT


class _Places:
    """Where each of `events` is on: the sports channels and the guide listings, each read once for
    every game."""

    def __init__(self, now: datetime, events: list):
        served = sports_feed.served_channels()
        self.carriers = sports_feed.carriers(served, events)
        self.listings = sports_match.listing_windows([e.id for e in events], now)
        self.named = sports_feed.name_sources({e.league_id for e in events}, now) if events else {}
        channel_ids = {row[0] for rows in self.listings.values() for row in rows}
        self.chans = _listed_channels(channel_ids)

    def of(self, event, window) -> tuple:
        """(long, short), as _where() words it."""
        return _where(event, window[0], self.carriers.get(event.id, []), self.listings.get(event.id, []), self.chans,
                      None if self.listings.get(event.id) else self.named.get(event.id))


class _Pages:
    """What every page of one pass draws from: the teams, the badges and where each game is on
    (_Places), each read once for every game drawn. `events` are the coming ones, `leagues`
    those whose badge a stripe shows."""

    def __init__(self, cfg: dict, now: datetime, events: list, team_ids: set, leagues):
        from .sports_images import badge_paths
        from .tz_utils import get_display_tz, is_24h
        self.cfg, self.now = cfg, now
        self.tz, self.h24 = get_display_tz(), is_24h()
        self.teams = ({t.tsdb_id: t for t in SportsTeam.query.filter(SportsTeam.tsdb_id.in_(team_ids)).all()}
                      if team_ids else {})
        self.badges = badge_paths(cfg, [t.badge_url for t in self.teams.values()] + [lg.badge_url for lg in leagues])
        self.places = _Places(now, events)

    def game(self, event, window) -> tuple:
        """(Game, when): the game as a page draws it, a stripe's "On now" included, and the
        hero's time line."""
        from .sports_screen import game_of
        game = game_of(event, self.teams, self.cfg, self.now, self.tz, self.h24, self.badges)
        where, short = self.places.of(event, window)
        live = window[0] <= self.now
        when = ((f'Started {game.clock}' if game.clock else 'On now') if live
                else f'{game.day} {game.clock}'.strip())
        drawn = replace(game, where=where, where_short=short, live=live)
        if live:
            drawn = replace(drawn, day='On now', clock='')
        return drawn, when


    def result(self, event, league):
        """One finished event as a stripe, its score away then home as its name reads."""
        from .sports_screen import Stripe, game_of
        game = replace(game_of(event, self.teams, self.cfg, self.now, self.tz, self.h24, self.badges), clock='')
        said = (f'{event.away_score} - {event.home_score}' if not game.field
                else f'{sports_results.race_of(event)["winner"]} won')
        return Stripe(game, _ends(game, league), game.day, said, True)

    def marked(self, stripe, league):
        """`stripe` with its league's mark and name, for a page that mixes leagues."""
        from .sports_screen import Mark
        from .sports_view import SPORT_ICONS
        return replace(stripe, mark=Mark(SPORT_ICONS.get(league.sport, 'sport-other'), self.badges.get(league.badge_url)),
                       league=league.name)

    def span(self, games: list) -> str:
        """The time a page of the list covers: 'Fri Nov 27, 1:00 PM to 4:30 PM'."""
        from .tz_utils import format_local, to_local

        def said(at):
            local = to_local(at, self.tz)
            return local.strftime('%a %b ') + str(local.day), format_local(at, 'clock', tz=self.tz, h24=self.h24)
        first, last = games[0][1][0], games[-1][1][0]
        (day, clock), (end_day, end_clock) = said(max(first, self.now)), said(last)
        end = end_clock if end_day == day else f'{end_day}, {end_clock}'
        if first <= self.now:
            return f'{day}, up to {end}' if last > self.now else day
        return f'{day}, {clock}' + (f' to {end}' if (end_day, end_clock) != (day, clock) else '')


def _ends(game, league) -> tuple:
    from .sports_screen import league_color
    return (league_color(league),) * 2 if game.field else (game.away.colors[0], game.home.colors[0])


def _eights(rows: list) -> list:
    from .sports_screen import STRIPES_A_PAGE
    return [rows[i:i + STRIPES_A_PAGE] for i in range(0, len(rows), STRIPES_A_PAGE)]


def _league_page(ch: UpNext, games: list, first: bool, pages: _Pages):
    """The next game big, the later ones under it."""
    from .sports_screen import MODE_PROXY, STATE_NEXT, Screen, Words, league_color
    from .sports_view import _noun
    league = ch.league
    drawn = [pages.game(e, w) for e, w in games]
    hero, when = drawn[0]
    kicker = 'On now' if hero.live else f'Next {_noun(league, [e for e, _w in games])[0]}' if first else 'Coming up'
    color = league_color(league) if hero.field else hero.home.colors[0]
    words = Words(kicker=kicker, headline=hero.name, when=when, note='', live=hero.live)
    return Screen(ch.name, color, STATE_NEXT, MODE_PROXY, words, hero, tuple(g for g, _w in drawn[1:]),
                  hero.field, later_label=f'Later in {league.name}')


def _mixed_page(ch: UpNext, games: list, followed: dict, pages: _Pages):
    """Eight games of any league, by start time."""
    from .sports_screen import ACCENT, Stripe, StripesPage
    from .tz_utils import to_local
    stripes = []
    for event, window in games:
        league = followed[event.league_id]
        game, _when = pages.game(event, window)
        # A weekday is enough of a date here: the page's own line has the rest, and the list is a week at most.
        day = (game.day if game.day in ('Today', 'Tomorrow') or not game.clock
               else to_local(event.start_at, pages.tz).strftime('%a'))
        when = 'On now' if game.live else game.clock if day == 'Today' and game.clock else f'{day} {game.clock}'.strip()
        stripes.append(pages.marked(Stripe(game, _ends(game, league), when, game.where_short), league))
    title = 'On now and coming up' if stripes[0].game.live else 'Coming up'
    return StripesPage(ch.name, ACCENT, tuple(stripes), title, pages.span(games))


def _result_pages(ch: UpNext, shown: _Shown, followed: dict, pages: _Pages) -> list:
    from .sports_screen import ACCENT, StripesPage, league_color
    out = []
    for rows in _eights(shown.results):
        if ch.everything:
            stripes = tuple(pages.marked(pages.result(e, followed[e.league_id]), followed[e.league_id]) for e in rows)
            out.append(StripesPage(ch.name, ACCENT, stripes, 'Latest results', 'Newest first'))
        else:
            out.append(StripesPage(ch.name, league_color(ch.league), tuple(pages.result(e, ch.league) for e in rows),
                                   kicker='Latest results'))
    return out


def _race_page(ch: UpNext, event, pages: _Pages):
    from .sports_data import event_game_name
    from .sports_screen import RacePage, league_color
    from .sports_view import event_when
    race = sports_results.race_of(event)
    day, _clock = event_when(event, pages.now, pages.tz, pages.h24)
    note = '' if race.get('rows') else 'TheSportsDB has not listed the finishing order.'
    if race and note:
        note = f'{race["winner"]} won. {note}'
    return RacePage(ch.name, league_color(ch.league), 'Last race', event_game_name(event),
                    ', '.join(x for x in (day, event.venue or event.city) if x),
                    tuple(tuple(row) for row in race.get('rows', ())), note)


def _table_page(ch: UpNext, table: list, pages: _Pages):
    from .sports_screen import TablePage, TableRow, _side, league_color, side_colors, team_colors
    rows = []
    for place, team_id, name, played, won, drawn, lost, scored, against, points, form in table:
        team = pages.teams.get(team_id)
        side = _side(name, team, side_colors([], team_colors(team)).home, pages.cfg, pages.badges)
        rows.append(TableRow(place, side, (played, won, drawn, lost, f'{scored}-{against}', points), form))
    return TablePage(ch.name, league_color(ch.league), 'Top of the table', tuple(rows))


def _nothing(ch: UpNext, followed):
    from .sports_screen import ACCENT, MODE_PROXY, STATE_NONE, Screen, Words, league_color
    from .sports_view import _noun
    if ch.everything:
        note = ('Follow a league or a team in Sports and its games show here.' if not followed
                else f'None of the leagues you follow has a game in the next {UP_NEXT_DAYS} days on '
                     'TheSportsDB.')
        return Screen(ch.name, ACCENT, STATE_NONE, MODE_PROXY,
                      Words(kicker='Nothing scheduled', headline=NAME, when='', note=note))
    league = ch.league
    many = _noun(league)[1]
    note = (f'TheSportsDB lists no {many} for {league.name} in the next {UP_NEXT_DAYS} days. The season '
            f'may be over, or the next ones are not listed yet.')
    return Screen(ch.name, league_color(league), STATE_NONE, MODE_PROXY,
                  Words(kicker=f'No {many} scheduled', headline=league.name, when='', note=note),
                  field=league.sport == 'Motorsport')


def rotations(chans: list, now: datetime, cfg: dict) -> dict:
    """{channel number: sports_screen.Rotation} for each of `chans` (channels()), as it draws at
    `now`. A fixed number of queries whatever is followed or drawn."""
    from .sports_screen import SCREEN_GAMES_DRAWN, Rotation
    if not chans:
        return {}
    shown, followed = _shown(chans, now, cfg)
    coming = list({e.id: e for s in shown.values() for e, _w in s.games}.values())
    pages = _Pages(cfg, now, coming, {i for s in shown.values() for i in s.team_ids()}, followed.values())
    out = {}
    for ch in chans:
        s = shown[ch.number]
        if not s.games:
            drawn = [_nothing(ch, followed)]
        elif ch.everything:
            drawn = [_mixed_page(ch, games, followed, pages) for games in _eights(s.games)]
        else:
            drawn = [_league_page(ch, s.games[i:i + SCREEN_GAMES_DRAWN], i == 0, pages)
                     for i in range(0, len(s.games), SCREEN_GAMES_DRAWN)]
        drawn += _result_pages(ch, s, followed, pages)
        if s.race is not None:
            drawn.append(_race_page(ch, s.race, pages))
        if s.table:
            drawn.append(_table_page(ch, s.table, pages))
        out[ch.number] = Rotation(ch.name, tuple(drawn))
    return out


@dataclass(frozen=True)
class Coming:
    """One game of an Up next channel, as its row in ChannelBin TV's guide shows it. `short` leaves
    the teams' cities out, `league` is empty on a league's own channel, where every game is of it, and
    `where` is the page's own words for where it is on."""
    id: int
    name: str
    short: str
    league: str
    start: datetime
    stop: datetime
    where: str


def _nickname(name: str, team) -> str:
    """'Bruins' of 'Boston Bruins': the team's name with its city off, or the name as it is for a
    team that is only its city, or whose city is not known."""
    city = (team.city or '').strip() if team is not None else ''
    rest = name[len(city):].strip() if city and name.startswith(f'{city} ') else ''
    return rest or name


def teams_of(events) -> dict:
    """{TheSportsDB team id: SportsTeam} for the teams of `events`, for short_name(). One query."""
    ids = {i for e in events for i in (e.home_team_id, e.away_team_id) if i}
    return {t.tsdb_id: t for t in SportsTeam.query.filter(SportsTeam.tsdb_id.in_(ids)).all()} if ids else {}


def short_name(event, teams: dict) -> str:
    """'Gulls at Bears' of 'Port Gulls at Mill Bears': the game with its teams' cities left out, as
    ChannelBin TV's guide names one. `teams` is teams_of()."""
    from .sports_data import event_game_name, event_shape_is_matchup
    if not (event_shape_is_matchup(event) and event.away_name and event.home_name):
        return event_game_name(event)
    return (f'{_nickname(event.away_name, teams.get(event.away_team_id))} at '
            f'{_nickname(event.home_name, teams.get(event.home_team_id))}')


def coming(chans: list, now: datetime, cfg: dict) -> dict:
    """{channel number: [Coming]} for each of `chans` (channels()), in start order: the games its
    pages show, and for a league's own the rest of its week too, which its pages have no room for.
    A fixed number of queries whatever is followed."""
    from .sports_data import event_game_name
    if not chans:
        return {}
    shown, followed = _shown(chans, now, cfg, whole_week=True)
    events = list({e.id: e for s in shown.values() for e, _w in s.games}.values())
    teams = teams_of(events)
    places = _Places(now, events)
    return {ch.number: [Coming(e.id, event_game_name(e), short_name(e, teams),
                               followed[e.league_id].name if ch.everything else '',
                               window[0], window[1], places.of(e, window)[0])
                        for e, window in shown[ch.number].games]
            for ch in chans}


def team_ids(now: datetime, cfg: dict = None) -> set:
    """The TheSportsDB ids of the teams an Up next channel that is on would draw now, for the
    badges the image worker downloads (app/sports_images.py). A few queries; one with none on."""
    chans = channels()
    if not chans:
        return set()
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    shown, _followed_leagues = _shown(chans, now, cfg)
    return {i for s in shown.values() for i in s.team_ids()}
