"""What an auto-record rule that names a league or team reads from TheSportsDB's local tables
(DESIGN-sports-data.md 10, dev/changelog/1490).

A rule is still a Programs search. Naming a league or team adds three things on top of it, each
of which can only add a recording or add information, never take one away on a time it cannot
stand behind:

* **One recording per game.** Among a game's first airings the listing near the game's believed
  start, then one with a channel worth starting on, then the one most channels carry, is judged first, and another listing of the same game is `skipped_existing` only while a
  recording of the game covers that listing's air time. A listing outside it - a wrong time, a
  game that runs past it - is scheduled as well, saying why.
* **Skip game replays** (opt-in). A listing every one of whose matches says replay is skipped
  only while a first airing of the game is actually recorded or scheduled. A failed or
  cancelled first airing frees it, and doubt is never skipped.
* **Expected games** on the rule's page, and one standing alert when a game the rule is about
  starts within hours with nothing anywhere to record it from.

Everything is read once per run, or once per page, into plain values (GameIndex): judging a
showing does no query, the engine's own rule (DESIGN-autoschedule.md 4.3). TheSportsDB being
down leaves a rule judging exactly as a rule that names nothing does, because no match means
no game.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import or_

from . import db, sports_words
from .channel_groups import RANKED_BY_SCORE
from .database import (
    SPORTS_AIRING_FIRST, SPORTS_AIRING_REPLAY, SPORTS_AIRING_UNKNOWN, SPORTS_MATCH_KIND_CHANNEL_NAME,
    SPORTS_MATCH_KIND_TEAM_CHANNEL,
    SPORTS_MATCH_KIND_GUIDE, SPORTS_MATCH_STRONG, Channel, ChannelGroup, RecordingSports, SportsEvent, SportsLeague,
    SportsMatch, SportsTeam,
)
from .fmt_utils import counted
from .sports_match import NOT_RACES, _offered, combined_airing, event_session, normalize, session_of

#: How much of a listing may fall before a recording of the same game and still count as
#: covered: the pregame slot a channel lists at 8:00 for an 8:15 kickoff. A listing starting
#: earlier than that, or ending after the recording, is not covered and is recorded as well.
PREGAME_SLACK = timedelta(minutes=30)
#: A listing starting within this of the start the matcher believes for a game is picked over a
#: listing further off, however many channels carry that one: the pregame slot still counts as
#: the game, and a listing 95 minutes off is the guide still listing a moved game's old time
#: (dev/changelog/1625).
PICK_NEAR = timedelta(minutes=30)
#: How far ahead the alert looks: a game this close with nothing to record it from will be
#: missed unless a person does something (dev/changelog/923: alerts are for real problems).
ALERT_AHEAD = timedelta(hours=6)
#: How far back a game is still read, so one that started a little ago keeps its line.
LOOKBACK = timedelta(hours=6)
#: A game recorded from an event channel has no listing to read its length from. Unless the league's
#: own strong listings say longer, it is given this long: a short recording of a long game is the
#: worse failure (design 10).
DEFAULT_GAME_LENGTH = timedelta(hours=4)

#: Where an event pick's start came from, every value named where it is read.
START_FROM_NAME = 'name'          # the clock in the channel's name, which carries a time zone
START_FROM_TSDB = 'tsdb'          # TheSportsDB's start, in a league that goes by it (app/sports_times.py)


@dataclass
class Game:
    """One TheSportsDB event, as a rule reads it."""
    id: int
    tsdb_id: int
    league_id: int
    title: str
    name: str
    home_id: int
    away_id: int
    start: datetime | None
    local_date: object
    previous_start: datetime | None
    start_changed_at: datetime | None
    venue: str
    city: str
    season: str
    round: int | None
    postponed: bool
    matchup: bool
    # The start the matcher believes (SportsEvent.guide_start): which listing is the game when the
    # guide lists it at more than one time (keepers()).
    guide_start: datetime | None = None
    # The old time the guide still lists for a game TheSportsDB moved (SportsEvent.guide_behind_start).
    guide_behind_start: datetime | None = None
    # Practice, qualifying or a shootout: recorded by a rule only when it asks (Scope.sessions,
    # dev/changelog/1633). A sprint is a race.
    session: bool = False
    # SportsEvent.espn_on_until, so a rule reads a game ESPN holds on the way the follow pass does
    # (sports_times.kept_on(), dev/changelog/2081).
    espn_on_until: datetime | None = None
    espn_on_seen_at: datetime | None = None


def game_windows(game, start, stop, rule, now) -> list:
    """sports_times.windows() for a listing of `game`, which is a Game, not a SportsEvent: the times
    the league's answer to which time a game goes by gives the listing (dev/changelog/1630)."""
    from types import SimpleNamespace
    from .sports_times import event_windows
    as_event = SimpleNamespace(start_at=game.start, guide_start=game.guide_start,
                               guide_behind_start=game.guide_behind_start, previous_start=game.previous_start,
                               start_changed_at=game.start_changed_at, home_team_id=game.home_id,
                               away_team_id=game.away_id, postponed=game.postponed,
                               espn_on_until=game.espn_on_until, espn_on_seen_at=game.espn_on_seen_at)
    return event_windows(start, stop, as_event, rule, now)


@dataclass
class Held:
    """A recording that is a game, read from its recording_sports link or made by this run."""
    recording_id: int
    airing: str
    where: str = ''
    title: str = ''
    # As a rule reads it (database.rule_status); '' for one this run made, which the run's own
    # library knows.
    status: str = ''
    rule_id: int | None = None


@dataclass
class Named:
    """A strong channel-name match: a channel whose name names the game (design 6.8). `start` is the
    clock its name gives, and only when the name carries a time zone (dev/changelog/1467)."""
    channel_id: int
    account_id: int
    channel_name: str
    category: str
    start: datetime | None
    score: int
    reason: str
    # What `score` goes by (channel_groups.ranked_by()).
    ranked_by: str = RANKED_BY_SCORE
    # The name that was read, when it is another account's row of this channel's stream and not
    # this row's own (design 6.8, dev/changelog/1579, 2044). '' when the name read is this
    # channel's own.
    source_name: str = ''
    # A person set the channel to be tried last (channel_avoids.tried_last()).
    last: bool = False
    # Its latest check found sound and no picture (test_lookup.no_picture()).
    no_picture: bool = False
    # Its latest check measured another language than the wanted one (audio_language).
    language: bool = False
    # `last` because it is like a channel a person marked for this game (app/channel_likeness.py).
    like: bool = False
    # The stream's lead row, when `channel_id` is another row standing in for it because a
    # "this copy only" answer keeps the lead off the game (channel_avoids.stand_ins()).
    stands_in_for: int | None = None

    @property
    def said_by(self) -> str:
        """The channel whose name names the game."""
        return self.source_name or self.channel_name


@dataclass
class Scope:
    """What one rule is about: a league, and a team in it or None for all its games."""
    league_id: int
    team_id: int | None = None
    skip_replays: bool = False
    # Records from event channels (DESIGN-sports-data.md 10, dev/changelog/1491). Without it, a game
    # only an event channel names is one this rule cannot record, and the alert says so.
    event_channels: bool = False
    # Practice, qualifying and shootouts are its games too (dev/changelog/1633). Without it a session
    # is not one of the rule's games: no expected line, no alert, and a listing of one its search
    # finds is judged as a listing of no game and still recorded. No channel's name is read for a
    # session, so it is never recorded from an event channel either way.
    sessions: bool = False

    def covers(self, game: Game) -> bool:
        if game.league_id != self.league_id or (game.session and not self.sessions):
            return False
        return not self.team_id or self.team_id in (game.home_id, game.away_id)


def game_title(event) -> str:
    """`Away at Home` for a matchup, the way guides list it, and the event's name otherwise."""
    if (event.home_team_id or event.away_team_id) and event.home_name and event.away_name:
        return f'{event.away_name} at {event.home_name}'
    return event.name


@dataclass
class GameIndex:
    """The games of some leagues and what the guide says about them, read once."""
    games: dict = field(default_factory=dict)          # {event id: Game}
    by_tsdb: dict = field(default_factory=dict)        # {TheSportsDB event id: Game}
    by_showing: dict = field(default_factory=dict)     # {(channel, start, title key): {event id: [airing]}}
    by_listing: dict = field(default_factory=dict)     # {(title key, episode key, start): {event id: [airing]}}
    by_title: dict = field(default_factory=dict)       # {(title key, start): {event id: [airing]}}
    reasons: dict = field(default_factory=dict)        # {event id: a sentence from one strong match}
    listed: set = field(default_factory=set)           # events with a live guide listing on a shown channel
    named: set = field(default_factory=set)            # events an event channel's name names
    named_by: dict = field(default_factory=dict)       # {event id: [Named]} strong, recordable
    # What "Use PPV, event and team channels" leaves out while it is off: the games such a channel
    # lists in its guide, and {event id: provider channel ids} for those one names. Neither is in `listed`,
    # `named` or `named_by`, which are what a game is taken from; a listing's identity still is
    # known, so a recording already on one keeps its game (dev/changelog/2372).
    left_off: set = field(default_factory=set)
    named_left_off: dict = field(default_factory=dict)
    held: dict = field(default_factory=dict)           # {event id: [Held]}
    rules: dict = field(default_factory=dict)          # {league id: sports_times.Rule, which time it goes by}
    sports: dict = field(default_factory=dict)         # {league id: TheSportsDB's sport, for its word}
    now: datetime = None
    longest: dict = field(default_factory=dict)        # {league id: its longest strong listing}

    @classmethod
    def load(cls, league_ids, now, horizon_days=21, lookback=LOOKBACK, names_only=False):
        """The games of `league_ids` from `lookback` ago to `horizon_days` ahead, their live guide
        and channel-name matches, and the recordings linked to them. `names_only` is for a reader
        that only asks which games a channel's name alone gives (name_sources()): it fills `games`,
        `rules`, `sports`, `listed`, `longest`, `named`, `named_by` and `named_left_off`, and leaves
        which game a listing is, `reasons`, `left_off` and `held` empty. A fixed handful of queries.
        A league page's Record reads back a day, since that page keeps a game all its day."""
        out = cls(now=now)
        league_ids = sorted({i for i in league_ids if i})
        if not league_ids:
            return out
        lo, hi = now - lookback, now + timedelta(days=horizon_days)
        events = SportsEvent.query.filter(
            SportsEvent.league_id.in_(league_ids),
            or_(SportsEvent.start_at.between(lo, hi),
                SportsEvent.start_at.is_(None) & SportsEvent.local_date.between(lo.date(), hi.date())),
        ).all()
        for e in events:
            out.games[e.id] = Game(
                id=e.id, tsdb_id=e.tsdb_id, league_id=e.league_id, title=game_title(e), name=e.name,
                home_id=e.home_team_id or 0, away_id=e.away_team_id or 0, start=e.start_at,
                local_date=e.local_date, previous_start=e.previous_start,
                start_changed_at=e.start_changed_at, venue=e.venue or '', city=e.city or '',
                season=e.season or '', round=e.round, postponed=bool(e.postponed),
                matchup=bool(e.home_team_id or e.away_team_id), guide_start=e.guide_start,
                guide_behind_start=e.guide_behind_start, session=event_session(e).kind in NOT_RACES,
                espn_on_until=e.espn_on_until, espn_on_seen_at=e.espn_on_seen_at)
        out.by_tsdb = {g.tsdb_id: g for g in out.games.values()}
        if not out.games:
            return out
        from .sports_times import Rules
        rules = Rules()
        for lg_id, tsdb_id, sport in db.session.query(SportsLeague.id, SportsLeague.tsdb_id, SportsLeague.sport).filter(
                SportsLeague.id.in_(league_ids)):
            out.rules[lg_id] = rules.of(tsdb_id)
            out.sports[lg_id] = sport
        ids = sorted(out.games)
        # Each match once, on the row its provider channel shows as: a rule records the channel,
        # and which account's row carries it is chosen when the recording starts.
        from . import event_channels
        from .sports_match import left_off, on_lead
        dropped = db.false() if event_channels.used_for_sports() else left_off()
        def read(*cols):
            return on_lead(db.session.query(*cols, dropped.label('dropped'))).filter(
                SportsMatch.event_id.in_(ids), SportsMatch.rejected_at.is_(None),
                SportsMatch.kind != SPORTS_MATCH_KIND_TEAM_CHANNEL, _offered())
        q = read(
            SportsMatch.event_id, SportsMatch.provider_channel_id, Channel.id.label('channel_id'), SportsMatch.kind, SportsMatch.program_start_time,
            SportsMatch.program_stop_time, SportsMatch.title_key, SportsMatch.episode_key, SportsMatch.airing, SportsMatch.strength,
            SportsMatch.reason, SportsMatch.gone_since, SportsMatch.program_title, Channel.account_id,
            Channel.name.label('channel_name'), Channel.category_name,
            Channel.health_score, Channel.manual_health_adjustment)
        if names_only:
            # A listing counts here only for whether its game is listed and how long it runs, so
            # one row stands for every channel at the same times (dev/changelog/2391).
            q = q.filter(SportsMatch.gone_since.is_(None), SportsMatch.kind == SPORTS_MATCH_KIND_CHANNEL_NAME)
            for m in read(SportsMatch.event_id, SportsMatch.program_start_time, SportsMatch.program_stop_time,
                          SportsMatch.strength).filter(
                    SportsMatch.gone_since.is_(None), SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE,
                    SportsMatch.program_start_time.isnot(None)).distinct():
                if not m.dropped:
                    out.listed.add(m.event_id)
                if m.strength == SPORTS_MATCH_STRONG:
                    out._note_length(m)
        rows = q.all()
        for m in rows:
            if m.gone_since is not None:
                # A listing the guide no longer holds still says which game a ledger row was, so a
                # person's cancellation of it keeps covering the game (R6). It says nothing else.
                if (m.kind == SPORTS_MATCH_KIND_GUIDE and m.strength == SPORTS_MATCH_STRONG
                        and m.program_start_time is not None):
                    key_l = (m.title_key or '', m.episode_key or '', m.program_start_time)
                    out.by_listing.setdefault(key_l, {}).setdefault(m.event_id, []).append(m.airing)
                    out.by_title.setdefault(key_l[0::2], {}).setdefault(m.event_id, []).append(m.airing)
                continue
            if m.kind == SPORTS_MATCH_KIND_CHANNEL_NAME:
                if m.dropped:
                    if m.strength == SPORTS_MATCH_STRONG:
                        out.named_left_off.setdefault(m.event_id, set()).add(m.provider_channel_id)
                    continue
                out.named.add(m.event_id)
                # A name match is its provider channel's, read from whichever account's row names
                # the game best, so the row recorded from can hold another name: an event
                # channel's row can go on repeating the names it had on earlier days
                # (dev/changelog/1579). `source_name` is the name that was read, when it differs.
                if m.strength == SPORTS_MATCH_STRONG:
                    from .channel_avoids import tried_last
                    from .channel_groups import effective_score, ranked_by
                    from .program_titles import strip_marks
                    read = m.program_title or ''
                    out.named_by.setdefault(m.event_id, []).append(Named(
                        channel_id=m.channel_id, account_id=m.account_id, channel_name=m.channel_name,
                        category=m.category_name or '', start=m.program_start_time,
                        score=effective_score(m), ranked_by=ranked_by(m), reason=m.reason, last=tried_last(m),
                        source_name=read if read and read != strip_marks(m.channel_name)[:512] else ''))
                continue
            if m.kind != SPORTS_MATCH_KIND_GUIDE or m.program_start_time is None:
                continue
            # Any guide listing means the game is listed, which only holds the alert back. Only a
            # strong one says which game a listing is: a weak match must never be what skips a
            # recording (design 10).
            if not m.dropped:
                out.listed.add(m.event_id)
            if m.strength != SPORTS_MATCH_STRONG:
                continue
            if m.dropped:
                out.left_off.add(m.event_id)
            tkey, ep = m.title_key or '', m.episode_key or ''
            out.by_showing.setdefault((m.channel_id, m.program_start_time, tkey), {}) \
                .setdefault(m.event_id, []).append(m.airing)
            out.by_listing.setdefault((tkey, ep, m.program_start_time), {}) \
                .setdefault(m.event_id, []).append(m.airing)
            out.by_title.setdefault((tkey, m.program_start_time), {}) \
                .setdefault(m.event_id, []).append(m.airing)
            out._note_length(m)
            if m.event_id not in out.reasons:
                out.reasons[m.event_id] = m.reason
        out._stand_off_kept_rows()
        out._mark_no_picture()
        out._hold_like_marked()
        if not names_only:
            out._load_held()
        return out

    def _note_length(self, m):
        """Keep a strong listing's length when it is its league's longest."""
        if m.program_stop_time is not None:
            league = self.games[m.event_id].league_id
            self.longest[league] = max(self.longest.get(league, timedelta(0)),
                                       m.program_stop_time - m.program_start_time)

    def only_left_off(self, event_id) -> bool:
        """Whether a channel the switch leaves out lists or names this game."""
        return event_id in self.left_off or event_id in self.named_left_off

    def _stand_off_kept_rows(self):
        """A game read from a channel's name is recorded from the row named here. Where a
        "this copy only" answer keeps that row off the game, another account's row of the
        same stream stands in for it (channel_avoids.stand_ins(), dev/changelog/2045); with
        no other row it stays, a last resort the recording's start says. One query when no
        such answer stands."""
        if not self.named_by:
            return
        from .channel_avoids import stand_ins, tried_last
        from .channel_groups import effective_score, ranked_by
        swaps = stand_ins((eid, n.channel_id) for eid, names in self.named_by.items() for n in names)
        for eid, names in self.named_by.items():
            for n in names:
                row = swaps.get((eid, n.channel_id))
                if row is None:
                    continue
                if not n.source_name and n.channel_name != row.name:
                    n.source_name = n.channel_name
                n.stands_in_for, n.channel_id, n.account_id = n.channel_id, row.id, row.account_id
                n.channel_name, n.category, n.score = row.name, row.category_name or '', effective_score(row)
                n.last, n.ranked_by = tried_last(row), ranked_by(row)

    def _mark_no_picture(self):
        """Mark the names whose channel sends sound and no picture, and the ones measured in another
        language than the wanted one, for the games more than one channel names: with one there is nothing to order. One read of the latest checks."""
        from .audio_language import other_ids
        from .database import ChannelTest as T
        from .test_lookup import latest_tests_by_channel, no_picture
        many = [n for names in self.named_by.values() if len(names) > 1 for n in names]
        if many:
            latest = latest_tests_by_channel({n.channel_id for n in many}, columns=(
                T.status, T.audio_codec, T.video_codec, T.resolution, T.audio_language, T.extra_tracks))
            other = other_ids(latest, latest)
            for n in many:
                n.language = n.channel_id in other
                n.no_picture = no_picture(latest.get(n.channel_id))

    def _hold_like_marked(self):
        """Set back the names whose channel is like one a person marked for the game
        (app/channel_likeness.py). One query while no game here has a mark."""
        from .channel_likeness import like_marked
        like = like_marked({eid: {n.channel_id for n in names} for eid, names in self.named_by.items()
                            if len(names) > 1})
        for eid, ids in like.items():
            for n in self.named_by[eid]:
                if n.channel_id in ids:
                    n.like, n.last = not n.last, True

    def _load_held(self):
        by_tsdb = {g.tsdb_id: g.id for g in self.games.values()}
        links = db.session.query(RecordingSports.recording_id, RecordingSports.tsdb_event_id,
                                 RecordingSports.airing).filter(
            RecordingSports.tsdb_event_id.in_(sorted(by_tsdb)), RecordingSports.removed_at.is_(None)).all()
        if not links:
            return
        from .database import Recording, rule_status
        recs = {r.id: r for r in db.session.query(
            Recording.id, Recording.channel_id, Recording.group_id, Recording.program_title,
            Recording.status, Recording.gave_up_reason, Recording.rule_id).filter(
            Recording.id.in_(sorted({link.recording_id for link in links})))}
        chans = {r.channel_id for r in recs.values() if r.channel_id}
        groups = {r.group_id for r in recs.values() if r.group_id}
        cnames = dict(db.session.query(Channel.id, Channel.name).filter(Channel.id.in_(sorted(chans)))) \
            if chans else {}
        gnames = dict(db.session.query(ChannelGroup.id, ChannelGroup.name).filter(
            ChannelGroup.id.in_(sorted(groups)))) if groups else {}
        for link in links:
            rec = recs.get(link.recording_id)
            if rec is None:
                continue
            where = gnames.get(rec.group_id) or cnames.get(rec.channel_id) or ''
            self.held.setdefault(by_tsdb[link.tsdb_event_id], []).append(
                Held(recording_id=rec.id, airing=link.airing, where=where, title=rec.program_title or '',
                     status=rule_status(rec.status, rec.gave_up_reason), rule_id=rec.rule_id))

    # -- what a game is called ------------------------------------------------------------------

    def one(self, game) -> str:
        """The word for `game`: game, match, race or event (app/sports_words.py)."""
        return sports_words.noun(self.sports.get(game.league_id), game.matchup)[0]

    def words(self, league_id) -> tuple:
        """(one, many) for a league's events as this index holds them."""
        mine = [g for g in self.games.values() if g.league_id == league_id]
        return sports_words.noun(self.sports.get(league_id), any(g.matchup for g in mine) if mine else None)

    # -- which game a listing is --------------------------------------------------------------

    def _one(self, found: dict, scope: Scope):
        """(Game, airing) when exactly one game in the rule's scope is matched, else (None, None).
        Two games at one listing is a question this does not answer for anyone."""
        mine = {eid: airings for eid, airings in found.items()
                if eid in self.games and scope.covers(self.games[eid])}
        if len(mine) != 1:
            return None, None
        eid, airings = next(iter(mine.items()))
        return self.games[eid], combined_airing(airings)

    def program_game(self, program, scope: Scope):
        """(Game, airing) for an engine program, from the matches of the showings it was built
        from, each looked up on its own channel."""
        found = {}
        for s in program.showings:
            for eid, airings in self.by_showing.get((s.channel_id, s.start, s.title_key), {}).items():
                found.setdefault(eid, []).extend(airings)
        return self._one(found, scope)

    def row_game(self, row, scope: Scope):
        """(Game, airing) for a ledger row: by its game for one recorded from an event channel, else
        by its listing."""
        tsdb = getattr(row, 'sports_event_tsdb_id', None)
        if tsdb:
            game = self.by_tsdb.get(tsdb)
            return (game, SPORTS_AIRING_UNKNOWN) if game is not None and scope.covers(game) else (None, None)
        return self.listing_game(row.title_key, row.episode_key, getattr(row, 'start', None)
                                 or row.program_start_time, scope)

    def listing_game(self, tkey, episode, start, scope: Scope):
        """(Game, airing) for a ledger row, which has no channel of its listing: by title, episode and
        start, and by title and start when its episode was never told apart. Gone listings count here,
        and only here."""
        game, airing = self._one(self.by_listing.get((tkey, episode or '', start), {}), scope)
        if game is None and not episode:
            game, airing = self._one(self.by_title.get((tkey, start), {}), scope)
        return game, airing

    def in_scope(self, scope: Scope) -> list:
        """The rule's games, soonest first; one with no time sorts by its day."""
        def key(g):
            return (g.start or datetime.combine(g.local_date, datetime.min.time()), g.id)
        return sorted((g for g in self.games.values() if scope.covers(g)), key=key)


@dataclass
class EventPick:
    """A game a rule would record from an event channel: the channel, and the start it can stand
    behind and where that came from. `confirmed` is False for TheSportsDB's own time."""
    game: Game
    named: Named
    start: datetime
    stop: datetime
    source: str

    @property
    def confirmed(self) -> bool:
        return self.source == START_FROM_NAME


def event_pick(games, game, usable=None):
    """(EventPick or None, why not). The channel is named_order()'s first, `usable` being its; the start is that clock, else TheSportsDB's start in a league
    that goes by it or covers both (app/sports_times.py, dev/changelog/1630). The league's wait
    holds TheSportsDB's time back only while the guide lists the game: the wait exists so a far-off
    game goes by its listing, and a game with no listing has nothing else to go by
    (dev/changelog/1660). A recording made on TheSportsDB's time moves with it until it starts
    (sports_follow). With neither there is no start to stand behind (design 10): a league that goes
    by the guide has no listing of this game to go by, and NASCAR's 00:00 placeholders and a name
    with a bare clock land there too."""
    named = named_order(games, game, usable)
    if not named:
        return None, 'No event channel names it.'
    best = named[0]
    if best.start is not None:
        start, source = best.start, START_FROM_NAME
    else:
        why = _no_tsdb_start(games, game)
        if why:
            return None, why
        start, source = game.start, START_FROM_TSDB
    length = max(games.longest.get(game.league_id, timedelta(0)), DEFAULT_GAME_LENGTH)
    return EventPick(game=game, named=best, start=start, stop=start + length, source=source), ''


def _no_tsdb_start(games, game) -> str:
    """Why TheSportsDB's time is no start to stand behind for a game only a channel's name gives,
    or '' when it is one (event_pick())."""
    from .sports_times import GO_GUIDE
    rule = games.rules.get(game.league_id)
    if game.start is None or not (game.matchup or (game.start.hour, game.start.minute) != (0, 0)):
        return ('An event channel names it, but its name gives no time zone and TheSportsDB gives no '
                      'time for it, so there is no start to stand behind.')
    if rule is None or rule.go_by == GO_GUIDE:
        return ('An event channel names it, but its name gives no time zone, and this league goes by '
                      'your guide, which has no listing of it, so there is no start to stand behind.')
    if game.id in games.listed and games.now is not None and games.now < game.start - rule.wait:
        return (f"An event channel names it, but its name gives no time zone, and while your guide lists "
                      f"it this league goes by TheSportsDB's time only from {counted(rule.wait_hours, 'hour')} "
                      f"before it, so there is no start to stand behind yet.")
    return ''


def named_order(games, game, usable=None) -> list:
    """The strong name matches for `game` in the order they are taken: a name that gives a time
    zone first, then health, one in another language than the wanted one after those, and a channel a person set to be tried last after every other
    (dev/changelog/2388). One of those goes first after all when only its name gives a start to stand
    behind, since the game could not be taken otherwise. One that sends no picture goes after even
    those. `usable(Named)` leaves out the ones a rule
    may not record from. event_pick() takes the first; a sports
    channel's play walks on past one it cannot use (auto_rules.game_sources())."""
    out = sorted((n for n in games.named_by.get(game.id, ()) if usable is None or usable(n)),
                 key=lambda n: (n.no_picture, n.last, n.language, n.start is None, -n.score, n.channel_id))
    if out and out[0].start is None and any(n.start is not None for n in out) and _no_tsdb_start(games, game):
        out.sort(key=lambda n: (n.no_picture, n.start is None))
    return out


def name_pick(games, game):
    """The EventPick a game is taken from when the guide has no listing of it at all, or None:
    any listing is the search's to decide, even a weak one (design 10). The one condition
    auto_rules.game_sources()' PICK_EVENT answer and the sports channels on the IPTV output read
    (dev/changelog/1643)."""
    if game.id in games.listed:
        return None
    return event_pick(games, game)[0]


@dataclass(frozen=True)
class NameSource:
    """A game no guide lists, as the sports channels on the IPTV output read it: its event pick,
    and every channel naming it in named_order(), the first being the pick's."""
    pick: EventPick
    names: tuple


def name_sources(league_ids, now, lookback=LOOKBACK) -> dict:
    """{SportsEvent id: NameSource} for every game of `league_ids` that only an event channel's
    name gives (name_pick()), read in one GameIndex load: a fixed handful of queries whatever is
    stored. What a sports channel's guide, play and Start broadcast read for the games no guide lists."""
    games = GameIndex.load(league_ids, now, lookback=lookback, names_only=True)
    out = {}
    for game in games.games.values():
        pick = name_pick(games, game)
        if pick is not None:
            out[game.id] = NameSource(pick, tuple(named_order(games, game)))
    return out


def covers(window_start, window_stop, start, stop) -> bool:
    """Does a recording of the game, `window_start` to `window_stop`, hold this listing? Up to
    PREGAME_SLACK of the listing may fall before it, and none after it."""
    if None in (window_start, window_stop, start, stop):
        return False
    return window_start <= start + PREGAME_SLACK and window_stop >= stop


def near_start(game, start) -> bool:
    """A listing starting within PICK_NEAR of the start the matcher believes for the game. False
    for a game with no believed start, which leaves every listing equal here."""
    gs = getattr(game, 'guide_start', None)
    return gs is not None and start is not None and abs(start - gs) <= PICK_NEAR


def program_place(program) -> int:
    """Where a game's listing stands (seat_moves.PLACE_*): the best place of a channel it is on."""
    from .seat_moves import PLACE_USUAL
    return min((getattr(s, 'place', PLACE_USUAL) for s in program.showings), default=PLACE_USUAL)


def keepers(programs, games_of, replays=False) -> set:
    """The identity of each game's keeper among `programs`: of the listings that are not a known
    replay, one starting near the game's believed start (near_start()), then among those one with a
    channel that is neither failing its latest check nor set to be tried last (program_place(),
    dev/changelog/2388), then the one carried on the most channels, then the earliest. One channel listing a moved game at its new time beats
    14 still listing the old one (dev/changelog/1625). `games_of` is {identity: (Game, airing)}.
    With `replays`, the order over the known replays only, by channels and start, since no replay
    is at the start: what a league page's Record picks for a game whose live airing is not in the
    guide or is over (dev/changelog/1539). A rule never asks for that."""
    return {ranked[0].identity for ranked in ranked_programs(programs, games_of, replays).values()}


def ranked_programs(programs, games_of, replays=False) -> dict:
    """{game id: its programs among `programs`, best first} in keepers()' order, which is the
    first of each. The rest are what a sports channel's play falls back to once every channel of
    the keeper has failed it (auto_rules.game_sources())."""
    ranked = {}
    for p in programs:
        game, airing = games_of.get(p.identity, (None, None))
        if game is None or (airing == SPORTS_AIRING_REPLAY) != replays:
            continue
        near = not replays and near_start(game, p.lead.start)
        # Away from the start, a listing's time is what is in doubt, and its channels' health says
        # nothing about that.
        place = program_place(p) if near else 0
        ranked.setdefault(game.id, []).append(((not near, place, -len(p.showings), p.lead.start, p.identity), p))
    return {gid: [p for _rank, p in sorted(found, key=lambda r: r[0])] for gid, found in ranked.items()}


def first_airing_held(held_list, spoken, lib_by_id) -> Held | None:
    """A recording of the game's first airing that is scheduled, recording or recorded."""
    for h in held_list:
        rec = lib_by_id.get(h.recording_id)
        if h.airing == SPORTS_AIRING_FIRST and rec is not None and rec.status in spoken:
            return h
    return None


def scope_of(rule) -> Scope | None:
    if not rule.sports_league_id:
        return None
    return Scope(league_id=rule.sports_league_id, team_id=rule.sports_team_tsdb_id or None,
                 skip_replays=bool(rule.sports_skip_replays),
                 event_channels=bool(rule.sports_event_channels),
                 sessions=bool(rule.sports_sessions))


def rule_words(rule) -> tuple:
    """(one, many) for the events of the league a rule names: its sport's word, read from the
    shape of its stored events unless the rule names a team, which is always a side in a game or
    a match. ('game', 'games') for a rule that names nothing. Two queries at most."""
    if not rule.sports_league_id:
        return sports_words.GAME
    sport = db.session.query(SportsLeague.sport).filter(SportsLeague.id == rule.sports_league_id).scalar()
    if rule.sports_team_tsdb_id:
        return sports_words.noun(sport, True)
    shapes = {bool(home or away) for home, away in db.session.query(
        SportsEvent.home_team_id, SportsEvent.away_team_id).filter(
        SportsEvent.league_id == rule.sports_league_id).distinct().limit(50)}
    return _league_words(sport, shapes)


def _league_words(sport, shapes) -> tuple:
    """(one, many) for a league's events from the shapes its stored events have (True for one
    between two sides): by its sport alone while it has none. rule_words() and dialog_leagues() both
    ask here, so the dialog and the rule's page say the same word."""
    return sports_words.noun(sport, (True in shapes) if shapes else None)


def about_text(rule) -> str | None:
    """`Buffalo Bills (NFL)` or `NFL`, or None for a rule that names nothing. A league since removed
    reads as its id rather than disappearing."""
    if not rule.sports_league_id:
        return None
    league = db.session.get(SportsLeague, rule.sports_league_id)
    league_name = league.name if league is not None else f'League #{rule.sports_league_id}'
    if not rule.sports_team_tsdb_id:
        return league_name
    return f'{team_names([rule.sports_team_tsdb_id])[rule.sports_team_tsdb_id]} ({league_name})'


def team_names(team_ids) -> dict:
    """{team id: name} for these teams in two queries: a looked-up row, else a stored game naming
    it, else its id - so a team whose games retention pruned still reads as itself."""
    ids = sorted({i for i in team_ids if i})
    if not ids:
        return {}
    out = dict(db.session.query(SportsTeam.tsdb_id, SportsTeam.full_name).filter(SportsTeam.tsdb_id.in_(ids)))
    missing = [i for i in ids if i not in out]
    if missing:
        for hid, hname, aid, aname in db.session.query(
                SportsEvent.home_team_id, SportsEvent.home_name, SportsEvent.away_team_id,
                SportsEvent.away_name).filter(or_(SportsEvent.home_team_id.in_(missing),
                                                  SportsEvent.away_team_id.in_(missing))):
            for tid, tname in ((hid, hname), (aid, aname)):
                if tid in missing and tname:
                    out.setdefault(tid, tname)
    return {i: out.get(i) or f'Team #{i}' for i in ids}


def _field_names(league_ids=None):
    """(league id, name) of the stored events between no teams, one query."""
    q = db.session.query(SportsEvent.league_id, SportsEvent.name).filter(
        SportsEvent.home_team_id == 0, SportsEvent.away_team_id == 0)
    if league_ids is not None:
        q = q.filter(SportsEvent.league_id.in_(sorted(league_ids)))
    return q.distinct()


def is_session_name(name) -> bool:
    return session_of(normalize(name)).kind in NOT_RACES


def league_has_sessions(league_id) -> bool:
    """Whether a league's stored events include practice, qualifying or a shootout, which is when a
    rule about it is offered the choice to record them (dev/changelog/1633)."""
    return bool(league_id) and any(is_session_name(n) for _lid, n in _field_names([league_id]))


def dialog_leagues() -> list:
    """What the rule dialog offers: every league on Sports and the teams its stored games
    name, read from the games since lookup_all_teams is unusable on the free key (design 2), and
    whether its events include sessions (league_has_sessions). `one` and `many` are the word for
    the league's events as rule_words() says it for a rule naming the league alone, `team_one` and
    `team_many` the word once a team is named (always a side in a game or a match), so the dialog
    never calls a race a game. Three queries."""
    leagues = SportsLeague.query.order_by(SportsLeague.name).all()
    teams = {}
    shapes = {}
    for lid, hid, hname, aid, aname in db.session.query(
            SportsEvent.league_id, SportsEvent.home_team_id, SportsEvent.home_name,
            SportsEvent.away_team_id, SportsEvent.away_name).distinct():
        shapes.setdefault(lid, set()).add(bool(hid or aid))
        for tid, tname in ((hid, hname), (aid, aname)):
            if tid and tname:
                teams.setdefault(lid, {})[tid] = tname
    with_sessions = {lid for lid, name in _field_names() if is_session_name(name)}
    out = []
    for lg in leagues:
        one, many = _league_words(lg.sport, shapes.get(lg.id, set()))
        team_one, team_many = sports_words.noun(lg.sport, True)
        out.append({'id': lg.id, 'name': lg.name, 'sessions': lg.id in with_sessions,
                    'one': one, 'many': many, 'team_one': team_one, 'team_many': team_many,
                    'teams': sorted(({'id': t, 'name': n} for t, n in teams.get(lg.id, {}).items()),
                                    key=lambda t: t['name'].lower())})
    return out


AIRING_WORDS = {SPORTS_AIRING_FIRST: 'first airing', SPORTS_AIRING_REPLAY: 'replay',
                SPORTS_AIRING_UNKNOWN: ''}

