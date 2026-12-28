"""A person's answer that a channel stays off games, with why (dev/changelog/1889).

Three buttons say "not this channel": Remove on a game's listings (the game's dialog, its page),
"Problem with this channel?" on a live play (Watching now's menu or a paired TV's panel,
dev/changelog/2302), and the same question on a finished play in the IPTV output's history. All open
one dialog that asks why, how far or how long, and which
copies of the provider stream, and the answers that reach past one play are kept here, in
`channel_avoids`, as ChannelAvoid rows. This module is the one writer of that table and,
beside the matcher applying its answers (sports_match._apply_answer), of `SportsMatch.avoid_id`.

An answer covers a set of rows (`reach`: every copy of the channel's stream, read live from the
stored fold, or the one row it was set on) and a set of games (`scope`: one game, a league, a
sport, every game). It reaches a game's readers through the matcher: a listing an answer covers
has its `rejected_at` written, with `avoid_id` naming the answer, by keep() for the listings
there are now and by app/sports_match.py for every listing it finds later, so every reader of
a match (Record, rules, the sports channel, a game's check, the counts) honors it unchanged.
Undo takes back exactly the listings its answer marked, never a person's own Wrong match from
before answers were kept nor another answer's. Every answer standing, with the -100s and hides the
dialog set, is listed on the Sports page's Kept off tab (standing_list(), dev/changelog/2021).

Avoiding a stream is never avoiding an account or a host (dev/docs/DESIGN-provider-streams.md
10): REACH_STREAM names the stream's copies, and nothing here reads or writes a block.
"""
import json
import logging
from datetime import datetime

from sqlalchemy import and_, func, or_, select

from . import channel_likeness, db
from .database import (
    CHANNEL_AVOID_CHANGED, CHANNEL_HEALTH_OVERRIDE_CHANGED, CHANNEL_HIDE_OVERRIDE_CHANGED,
    Account, Channel, ChannelAvoid, ChannelEvent, SportsEvent, SportsFollow, SportsLeague,
    SPORTS_MATCH_KIND_GUIDE, SportsMatch,
)
from .db_utils import chunked
from .fmt_utils import join_labels

log = logging.getLogger(__name__)

# Why. Codes are stored; a branch on one names every code.
REASON_WRONG_GAME = 'wrong_game'
REASON_WRONG_SHOW = 'wrong_show'
REASON_LANGUAGE = 'language'
REASON_BROADCAST = 'broadcast'
REASON_PICTURE = 'picture'
REASON_OTHER = 'other'
REASON_LABELS = {
    REASON_WRONG_GAME: 'Not this game',
    REASON_WRONG_SHOW: 'Not what it should show',
    REASON_LANGUAGE: 'Not in my language',
    REASON_BROADCAST: 'I don\'t like the broadcast',
    REASON_PICTURE: 'Poor picture or keeps dropping',
    REASON_OTHER: 'Something else',
}
REASONS = tuple(REASON_LABELS)
#: The longest reminder kept, as the dialog's textarea allows.
NOTE_MAX = 500

# Which rows an answer covers.
REACH_STREAM = 'stream'     # every copy of the channel's provider stream, read live
REACH_ONE = 'one'           # the row it was set on
REACHES = (REACH_STREAM, REACH_ONE)

# Which games an answer covers. Named AVOID_* so they never read as stream_outcome.SCOPE_*.
AVOID_GAME = 'game'
AVOID_LEAGUE = 'league'
AVOID_SPORT = 'sport'
AVOID_ALL = 'all'
AVOID_SCOPES = (AVOID_GAME, AVOID_LEAGUE, AVOID_SPORT, AVOID_ALL)

# The dialog's other answers to "Keep it off", which keep no answer row of their own kind.
KEEP_PLAY = 'play'          # Move only: the play's own failed_ids, as every move has
KEEP_LAST = 'last'          # a -100 score adjustment on each chosen copy
KEEP_HIDE = 'hide'          # each chosen copy hidden by hand, plus an AVOID_ALL answer
KEEPS = (KEEP_PLAY,) + AVOID_SCOPES + (KEEP_LAST, KEEP_HIDE)


def default_keep(game: bool) -> str:
    """The "Keep it off" answer a live play's Move starts on, on the website and a TV alike:
    this game when the play has one, since a person flipping between channels would otherwise
    come straight back to the same bad one (dev/changelog/2296); just this play when it has none,
    the only answer that keeps nothing without a game. Every answer stays offered."""
    return AVOID_GAME if game else KEEP_PLAY


#: The answers an owner may set for a guest's TVs (OutputFeedLogin.guest_move_keep), as the login's
#: form words them: no game is known there, so a league and a sport are not named.
SET_KEEP_OPTIONS = (
    {'code': KEEP_PLAY, 'label': 'Just this play'},
    {'code': AVOID_GAME, 'label': 'This game'},
    {'code': AVOID_LEAGUE, 'label': 'Every game of its league'},
    {'code': AVOID_SPORT, 'label': 'Every game of its sport'},
    {'code': AVOID_ALL, 'label': 'Every game of every sport'},
    {'code': KEEP_LAST, 'label': 'Everything, unless nothing else works'},
    {'code': KEEP_HIDE, 'label': 'Everything, and hide it'},
)

SOURCE_REMOVE = 'remove'
SOURCE_MOVE = 'move'
SOURCE_TV = 'tv'            # a move asked from a paired TV's panel (dev/changelog/2302)
SOURCE_HISTORY = 'history'  # a finished play in the IPTV output's history (dev/changelog/2018)
SOURCES = (SOURCE_REMOVE, SOURCE_MOVE, SOURCE_TV, SOURCE_HISTORY)
#: The sources with a live play to move, which Just this play needs.
MOVE_SOURCES = (SOURCE_MOVE, SOURCE_TV)

# What keep_off_channel() wrote, one per answer it keeps (Just this play keeps none).
KEPT_OFF = 'kept_off'       # an answer keeps the channel off games
KEPT_ADJUSTED = 'adjusted'  # the chosen copies now have LAST_ADJUSTMENT
KEPT_ALREADY = 'already'    # every chosen copy already had it, so nothing was written
KEPT_HIDDEN = 'hidden'      # the chosen copies are hidden by hand

#: The cause a score adjustment or a hide override set from the dialog carries in its event's
#: extra_data, which the channel page reads to say where it came from.
CAUSE = 'avoid'
#: The adjustment Try it last everywhere writes: the lowest there is, so every ranking that reads
#: the score tries the channel last. A ranking, not a filter.
LAST_ADJUSTMENT = -100


def tried_last(channel) -> bool:
    """Whether a person set this channel row to be tried last everywhere: its adjustment is the
    lowest there is, from the dialog or by hand on its page. Not a low score, which a channel
    can earn: every place that orders a game's channels puts these after all the others
    (app/seat_moves.py PLACE_*, dev/changelog/2388)."""
    return (getattr(channel, 'manual_health_adjustment', None) or 0) == LAST_ADJUSTMENT


class AvoidRefused(ValueError):
    """An answer that cannot be kept as asked. `message` is a sentence for the person."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def reason_options(game: bool) -> list:
    """The reasons the dialog offers, in its order, each with the sentence under it and the copies
    it starts on (`reach`) until the person picks them: a reason about what the stream shows is
    every copy's, one that may be the account's is one copy. Not this game only with a game, Not
    what it should show only without one."""
    rows = (
        (REASON_WRONG_GAME, 'The listing names this game, but the channel shows something else.', REACH_STREAM),
        (REASON_WRONG_SHOW, 'It is on, but it is not showing what this play is for.', REACH_STREAM),
        (REASON_LANGUAGE, 'The commentary or the picture\'s text.', REACH_STREAM),
        (REASON_BROADCAST, 'The commentators, the broadcaster or the ads.', REACH_STREAM),
        (REASON_PICTURE, 'This can be the account rather than the channel.', REACH_ONE),
        (REASON_OTHER, 'Say what in the reminder.', REACH_ONE),
    )
    out = []
    for code, sub, reach in rows:
        if code == REASON_WRONG_GAME and not game:
            continue
        if code == REASON_WRONG_SHOW and game:
            continue
        out.append({'code': code, 'label': REASON_LABELS[code], 'sub': sub, 'reach': reach})
    return out


# What the dialog is open on, which decides the answers it offers and how they read.
MODE_MOVE = 'move'          # a live play, on the website or a TV
MODE_PAST = 'past'          # a finished play: nothing is playing, so Just this play drops out
MODE_REMOVE = 'remove'      # a game's channels
MODES = (MODE_MOVE, MODE_PAST, MODE_REMOVE)


def keep_options(mode: str, game: dict | None) -> list:
    """The answers the dialog offers for how far, in its order, each {code (one of KEEPS), label,
    sub (the sentence saying what it does)}: the one list the website's dialog and a TV's panel
    both draw (dev/changelog/2302). `game` is game_context()'s, None for a play with no game, which
    is offered no game answer; a game whose sport is not known has no sport to keep a channel off.
    A play's two widest answers finish the sentence "Avoid this channel for"."""
    if mode not in MODES:
        raise ValueError(f'Unknown dialog mode "{mode}"')
    if mode == MODE_REMOVE and game is None:
        raise ValueError('Remove is always about a game')
    play = mode != MODE_REMOVE
    out = []

    def offer(code, label, sub):
        out.append({'code': code, 'label': label, 'sub': sub})

    if mode == MODE_MOVE:
        offer(KEEP_PLAY, 'Just this play', 'This play does not go back to it. Nothing is kept, so a new '
              'play, a recording or a game may still use it.')
    if game is not None:
        name, one = game['name'], game['league_one']
        for scope in AVOID_SCOPES:
            if scope == AVOID_SPORT and not game['sport']:
                continue
            # No game name given, so a game reads as the dialog says it: "This race".
            label = scope_label(scope, league_name=game['league'], league_sport=game['sport'] or None,
                                sport=game['sport'], one=game['one'])
            if scope == AVOID_GAME:
                said_so = (f'ChannelBin does not take {name} from it again: not '
                           f'{"this play" if mode == MODE_MOVE else "a play"}, a recording, a rule or a '
                           f'sports channel.' if play else f'Its listings of {name} count nowhere.')
            elif scope == AVOID_LEAGUE:
                said_so = (f'Now and later: its listings of any {game["league"]} {one} count nowhere, and '
                           f'no {game["league"]} {one} is taken from it.')
            elif scope == AVOID_SPORT:
                said_so = (f'Every league of this sport you follow ({join_labels(game["leagues"])}), and '
                           f'any you follow later.' if game['leagues']
                           else 'Every league of this sport you follow later.')
            elif scope == AVOID_ALL:
                said_so = ('ChannelBin never takes a game from it. It still records, plays and is tested '
                           'as a channel.')
            else:
                raise ValueError(f'No words for scope "{scope}"')
            offer(scope, label, said_so)
    also = '' if play else f' It also stops counting for {game["name"]}.'
    offer(KEEP_LAST, 'Everything, unless nothing else works' if play else 'Try it last everywhere',
          f'A score adjustment of {LAST_ADJUSTMENT}: a merged channel, a game and a recording try it last, '
          f'and use it only when nothing else will start, until you set it back on its page.{also}')
    offer(KEEP_HIDE, 'Everything, and hide it' if play else 'Hide it everywhere',
          'Hidden, as Hide channel on its page does, and listed with your hidden channels: out of search, '
          'the pickers and every game. A merged channel that already holds it keeps it, tried last; take it '
          'out on the merged channel\'s page to stop that. Un-hide channel on its page brings it back to '
          'search and the pickers, and Undo under Kept off games on its page puts it back in games.')
    return out


def clean_answer(reason, note) -> str:
    """The reminder to keep, after checking the reason and the reminder; raises AvoidRefused."""
    if reason not in REASONS:
        raise AvoidRefused('Pick a reason first.')
    if note is not None and not isinstance(note, str):
        raise AvoidRefused('The reminder must be text.')
    note = (note or '').strip()
    if len(note) > NOTE_MAX:
        raise AvoidRefused(f'Keep the reminder under {NOTE_MAX} characters.')
    if reason == REASON_OTHER and not note:
        raise AvoidRefused('Write a reminder for Something else.')
    return note


def set_from(source: str, game_name: str = '') -> str:
    """Where an answer was given, as the channel page's Kept off games card and a game's Removed
    section say it: "a move from Watching now", "a move from a TV", "a past play on IPTV Output" (dev/changelog/2018),
    or a game's listings (named when `game_name` is given)."""
    if source == SOURCE_MOVE:
        return 'a move from Watching now'
    if source == SOURCE_TV:
        return 'a move from a TV'
    if source == SOURCE_HISTORY:
        return 'a past play on IPTV Output'
    if source == SOURCE_REMOVE:
        return f'{game_name}\'s listings' if game_name else 'a game\'s listings'
    raise ValueError(f'Unknown avoid source "{source}"')


def said(reason, note) -> str:
    """The reason and the reminder as one phrase: 'Not in my language ("Polish commentary")'."""
    label = REASON_LABELS[reason]
    return f'{label} ("{note}")' if note else label


# ---------------------------------------------------------------------------
# Which rows and which games an answer covers
# ---------------------------------------------------------------------------

def _stream_of(answers) -> dict:
    """{channel id: provider channel id} for the rows these answers were set on, read live: an
    answer for every copy covers the provider channel its row is of now, so a row that joins the
    stream later is covered too. One query per 900 rows."""
    out = {}
    for chunk in chunked(sorted({a.channel_id for a in answers}), 900):
        out.update(db.session.execute(
            select(Channel.id, Channel.provider_channel_id)
            .where(Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None))).all())
    return out


def _visible_carriers(provider_channel_ids, without=()) -> dict:
    """{provider channel id: the ids of its rows that are not hidden}, less `without` (rows a
    delete in progress is taking). One query per 900."""
    out, without = {}, set(without)
    for chunk in chunked(sorted(set(provider_channel_ids)), 900):
        for cid, pc in db.session.execute(
                select(Channel.id, Channel.provider_channel_id)
                .where(Channel.provider_channel_id.in_(chunk), Channel.hidden.is_(False))).all():
            if cid not in without:
                out.setdefault(pc, set()).add(cid)
    return out


class Covered(dict):
    """covered()'s answer, {event id: {provider channel id: answer id}}, with `answers`, the id
    of every answer standing when it was read: what tells an answer that no longer covers a
    match from one given after the read."""
    answers = frozenset()


def one_copy_answer(channel_id=Channel.id, event_id=SportsMatch.event_id):
    """The oldest one-copy answer keeping the row `channel_id` off the game `event_id`, as a
    scalar SQL expression (NULL when none), correlated to the query it is used in. A game's match
    is of the whole provider channel (dev/changelog/2044), so an answer about one account's copy
    is applied where a match is turned into the rows that carry it
    (sports_match.on_carriers()) and where a carrier is picked (kept_off_rows()), never by
    rejecting the match, unless it leaves the stream no row at all (covered()). Every scope is named; the aliases keep it from correlating to a
    SportsEvent the outer query joins."""
    from sqlalchemy.orm import aliased
    a, ev, lg = aliased(ChannelAvoid), aliased(SportsEvent), aliased(SportsLeague)
    # Each level names the outer tables it reads: left to itself a nested subquery correlates
    # only to the query around it, and these two would read `event_id` from a table of their own.
    outer = (event_id.table, channel_id.table)
    league = select(ev.league_id).where(ev.id == event_id).correlate(*outer).scalar_subquery()
    sport = (select(lg.sport).join(ev, ev.league_id == lg.id).where(ev.id == event_id)
             .correlate(*outer).scalar_subquery())
    return (select(func.min(a.id))
            .where(a.reach == REACH_ONE, a.channel_id == channel_id,
                   or_(a.scope == AVOID_ALL,
                       and_(a.scope == AVOID_GAME, a.event_id == event_id),
                       and_(a.scope == AVOID_LEAGUE, a.league_id == league),
                       and_(a.scope == AVOID_SPORT, a.sport == sport)))
            .correlate(*outer).scalar_subquery())


def _events_filter(answer):
    """The SQL condition on SportsMatch.event_id for the games `answer` covers, or None for all."""
    if answer.scope == AVOID_GAME:
        return SportsMatch.event_id == answer.event_id
    if answer.scope == AVOID_LEAGUE:
        return SportsMatch.event_id.in_(
            select(SportsEvent.id).where(SportsEvent.league_id == answer.league_id).scalar_subquery())
    if answer.scope == AVOID_SPORT:
        return SportsMatch.event_id.in_(
            select(SportsEvent.id).join(SportsLeague, SportsLeague.id == SportsEvent.league_id)
            .where(SportsLeague.sport == answer.sport).scalar_subquery())
    if answer.scope == AVOID_ALL:
        return None
    raise ValueError(f'Unknown avoid scope "{answer.scope}"')


def _mark(answers, now: datetime, without=()) -> int:
    """Reject every match these answers cover that nothing has rejected yet, naming the answer.
    A match is of a provider channel: an answer for every copy rejects its stream's matches, and
    a one-copy answer rejects one only when it leaves the stream no visible row (covered()). A
    match already rejected (a person's own Wrong match, or another answer's) is left as it is,
    so each Undo takes back only what its own answer did. `without` is rows a delete in progress
    is taking, which no longer count as a row the stream has. Returns how many were marked."""
    stream_of = _stream_of(answers)
    marked = 0
    for a in answers:
        pc = stream_of.get(a.channel_id)
        if pc is None:
            continue
        q = SportsMatch.query.filter(SportsMatch.provider_channel_id == pc, SportsMatch.rejected_at.is_(None))
        cond = _events_filter(a)
        if cond is not None:
            q = q.filter(cond)
        if a.reach == REACH_STREAM:
            marked += q.update({SportsMatch.rejected_at: now, SportsMatch.avoid_id: a.id},
                               synchronize_session=False)
        elif a.reach == REACH_ONE:
            open_matches = q.all()
            cover = covered({m.event_id for m in open_matches}, without) if open_matches else {}
            for m in open_matches:
                by = cover.get(m.event_id, {}).get(pc)
                if by is not None:
                    m.rejected_at, m.avoid_id = now, by
                    marked += 1
        else:
            raise ValueError(f'Unknown avoid reach "{a.reach}"')
    return marked


def _covers_game(a, event_id, league_id, sport) -> bool:
    """Whether the answer `a` covers the game `event_id`, of league `league_id` and `sport`.
    Every scope is named."""
    if a.scope == AVOID_GAME:
        return a.event_id == event_id
    if a.scope == AVOID_LEAGUE:
        return a.league_id == league_id
    if a.scope == AVOID_SPORT:
        return sport is not None and a.sport == sport
    if a.scope == AVOID_ALL:
        return True
    raise ValueError(f'Unknown avoid scope "{a.scope}"')


def kept_off_rows(event_id) -> dict:
    """{channel id: answer id} for every row a one-copy answer keeps off the game `event_id`,
    the oldest answer for a row two cover: one_copy_answer() for a reader that holds a game and
    chooses among rows in Python. What a recording or a play of the game is handed as rows to
    leave out where it picks which account carries it (recording_copies.kept_off_for(), the
    IPTV output's sports play), so the answer holds past the listings: at the start, at a
    move, and for the row a showing stands on (dev/changelog/2045). A last resort, never a
    refusal, is the caller's to apply. {} for no game. Two queries, none more per row."""
    if event_id is None:
        return {}
    answers = (ChannelAvoid.query.filter(ChannelAvoid.reach == REACH_ONE)
               .order_by(ChannelAvoid.id).all())
    if not answers:
        return {}
    game = db.session.execute(
        select(SportsEvent.league_id, SportsLeague.sport)
        .outerjoin(SportsLeague, SportsLeague.id == SportsEvent.league_id)
        .where(SportsEvent.id == event_id)).first()
    if game is None:
        return {}
    out = {}
    for a in answers:
        if _covers_game(a, event_id, game[0], game[1]):
            out.setdefault(a.channel_id, a.id)
    return out


def kept_off_listings(first: datetime, last: datetime) -> dict:
    """{(provider channel id, listing start): the ids of its games} for the guide listings starting from `first` to
    `last` that a person's answer keeps off their game whole: every match of the listing still
    in the guide is rejected. For a reader that finds listings by itself rather than through
    their matches (an auto-record rule's search, a recording leaving a full account): such a
    listing is its last resort. A one-copy answer that leaves the stream another row rejects
    nothing and is stand_ins()' to answer. Two queries, one when nothing is rejected."""
    def matches(rejected):
        return db.session.query(SportsMatch.provider_channel_id, SportsMatch.program_start_time,
                                SportsMatch.event_id).filter(
            SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE, SportsMatch.gone_since.is_(None),
            SportsMatch.rejected_at.isnot(None) if rejected else SportsMatch.rejected_at.is_(None),
            SportsMatch.program_start_time >= first, SportsMatch.program_start_time <= last)

    kept = {}
    for pc, start, event_id in matches(True):
        kept.setdefault((pc, start), set()).add(event_id)
    for chunk in chunked(sorted({pc for pc, _start in kept}), 900):
        for pc, start, _event_id in matches(False).filter(SportsMatch.provider_channel_id.in_(chunk)):
            kept.pop((pc, start), None)
    return kept


def one_copy_channel_ids() -> frozenset:
    """The rows a standing one-copy answer is about, whatever games it covers. One query."""
    return frozenset(cid for (cid,) in db.session.query(ChannelAvoid.channel_id).filter(
        ChannelAvoid.reach == REACH_ONE))


def stand_ins(pairs) -> dict:
    """{(event id, channel id): the Channel row to use in its place} for each of `pairs`, (event
    id, channel id), whose row a one-copy answer keeps off that game and whose stream has
    another row that is not kept off it: the best-scored visible row the provider still lists,
    the order a recording deleted from under its row is given another by
    (recording_copies.repoint_from_deleted()). What stands a game's showing on a row a
    recording may be made from when its stream's lead row is the one the person removed
    (auto_rules.game_sources(), a rule, a game read from a channel's name). A pair with no other
    row is left out, and its row is used after all. One query when no one-copy answer stands;
    a fixed handful otherwise, whatever the number of pairs."""
    pairs = {(e, c) for e, c in pairs if e is not None and c is not None}
    if not pairs:
        return {}
    by_row = {}
    for a in (ChannelAvoid.query.filter(ChannelAvoid.reach == REACH_ONE)
              .order_by(ChannelAvoid.id).all()):
        by_row.setdefault(a.channel_id, []).append(a)
    asked = {(e, c) for e, c in pairs if c in by_row}
    if not asked:
        return {}
    games = {}
    for chunk in chunked(sorted({e for e, _c in asked}), 900):
        for event_id, league_id, sport in db.session.execute(
                select(SportsEvent.id, SportsEvent.league_id, SportsLeague.sport)
                .outerjoin(SportsLeague, SportsLeague.id == SportsEvent.league_id)
                .where(SportsEvent.id.in_(chunk))).all():
            games[event_id] = (league_id, sport)

    def _kept_off(event_id, channel_id) -> bool:
        return any(_covers_game(a, event_id, *games[event_id]) for a in by_row.get(channel_id, ()))

    kept = {(e, c) for e, c in asked if e in games and _kept_off(e, c)}
    if not kept:
        return {}
    from .duplicate_streams import effective_health, missing_expr
    stream_of, rows = {}, {}
    for chunk in chunked(sorted({c for _e, c in kept}), 900):
        stream_of.update(db.session.execute(
            select(Channel.id, Channel.provider_channel_id)
            .where(Channel.id.in_(chunk), Channel.provider_channel_id.isnot(None))).all())
    for chunk in chunked(sorted(set(stream_of.values())), 900):
        for row in db.session.execute(
                select(Channel).where(Channel.provider_channel_id.in_(chunk),
                                      Channel.hidden.is_(False), ~missing_expr())
                .order_by(effective_health().desc(), Channel.id.asc())).scalars():
            rows.setdefault(row.provider_channel_id, []).append(row)
    out = {}
    for event_id, channel_id in kept:
        for row in rows.get(stream_of.get(channel_id), ()):
            if row.id != channel_id and not _kept_off(event_id, row.id):
                out[(event_id, channel_id)] = row
                break
    return out


def covered(event_ids, without=()) -> Covered:
    """{event id: {provider channel id: answer id}}: every provider channel a standing answer
    keeps off each of these games whole, for the matcher, which reads it once per run. That is
    one an answer for every copy was set on, and one whose every visible row a one-copy answer
    covers (`without` being rows a delete in progress is taking). A channel two answers cover
    names the older. A query for the games, one for the answers, and the rows' reads; no
    per-row I/O."""
    out = Covered()
    ids = sorted({i for i in event_ids if i is not None})
    answers = ChannelAvoid.query.order_by(ChannelAvoid.id).all()
    out.answers = frozenset(a.id for a in answers)
    if not ids or not answers:
        return out
    games = []
    for chunk in chunked(ids, 900):
        games += db.session.execute(
            select(SportsEvent.id, SportsEvent.league_id, SportsLeague.sport)
            .outerjoin(SportsLeague, SportsLeague.id == SportsEvent.league_id)
            .where(SportsEvent.id.in_(chunk))).all()
    stream_of = _stream_of(answers)
    carriers = _visible_carriers((stream_of[a.channel_id] for a in answers
                                  if a.reach == REACH_ONE and a.channel_id in stream_of), without)
    for event_id, league_id, sport in games:
        whole, rows = {}, {}
        for a in answers:
            pc = stream_of.get(a.channel_id)
            if not _covers_game(a, event_id, league_id, sport) or pc is None:
                continue
            if a.reach == REACH_STREAM:
                whole.setdefault(pc, a.id)
            elif a.reach == REACH_ONE:
                rows.setdefault(pc, {}).setdefault(a.channel_id, a.id)
            else:
                raise ValueError(f'Unknown avoid reach "{a.reach}"')
        for pc, by_row in rows.items():
            visible = carriers.get(pc)
            if visible and visible <= set(by_row):
                whole.setdefault(pc, min(by_row[i] for i in visible))
        if whole:
            out[event_id] = whole
    return out


# ---------------------------------------------------------------------------
# Writing and undoing
# ---------------------------------------------------------------------------

def _target_check(scope, event_id, league_id, sport) -> tuple:
    """(event_id, league_id, sport) as stored for `scope`, only the one it names; AvoidRefused
    when that game, league or sport is missing."""
    if scope == AVOID_GAME:
        if event_id is None or db.session.get(SportsEvent, event_id) is None:
            raise AvoidRefused('That game is no longer stored.', 404)
        return event_id, None, None
    if scope == AVOID_LEAGUE:
        if league_id is None or db.session.get(SportsLeague, league_id) is None:
            raise AvoidRefused('That league is no longer stored.', 404)
        return None, league_id, None
    if scope == AVOID_SPORT:
        if not sport:
            raise AvoidRefused('That league has no sport on TheSportsDB, so there is no sport to keep it off.')
        return None, None, sport
    if scope == AVOID_ALL:
        return None, None, None
    raise AvoidRefused(f'"{scope}" is not something a channel can be kept off.')


def keep(channel_ids, scope: str, reach: str, reason: str, note, source: str, event_id=None,
         league_id=None, sport=None, now: datetime = None) -> list:
    """Keep one answer per channel id, each with its CHANNEL_AVOID_CHANGED event, and reject the
    listings each covers now; a row that already has the same answer (same copies, same games)
    keeps the one it has, which is returned with the new ones. Does not commit: the caller's retry_on_locked unit does, and then
    queues a match run (scheduler.queue_sports_match). Raises AvoidRefused for an answer that
    cannot be kept: an unknown reason, Something else with no reminder, a scope whose game,
    league or sport is missing, or no such channel."""
    note = clean_answer(reason, note)
    if reach not in REACHES:
        raise AvoidRefused('Say which copies of the stream.')
    if source not in SOURCES:
        raise ValueError(f'Unknown avoid source "{source}"')
    event_id, league_id, sport = _target_check(scope, event_id, league_id, sport)
    ids = sorted({int(i) for i in channel_ids})
    found = {c.id: c for c in Channel.query.filter(Channel.id.in_(ids)).all()} if ids else {}
    if not found:
        raise AvoidRefused('Those channels are no longer stored.', 404)
    now = now or datetime.utcnow()
    # The same answer already standing on a row is that row's answer: a second would show twice on
    # the channel's page, and undoing one would leave the other in force (dev/changelog/2018).
    same = ChannelAvoid.query.filter(
        ChannelAvoid.channel_id.in_(sorted(found)), ChannelAvoid.reach == reach, ChannelAvoid.scope == scope,
        ChannelAvoid.event_id.is_(None) if event_id is None else ChannelAvoid.event_id == event_id,
        ChannelAvoid.league_id.is_(None) if league_id is None else ChannelAvoid.league_id == league_id,
        ChannelAvoid.sport.is_(None) if sport is None else ChannelAvoid.sport == sport).all()
    standing = {a.channel_id: a for a in same}
    rows, kept = [], []
    for cid in ids:
        if cid not in found:
            continue
        if cid in standing:
            kept.append(standing[cid])
            continue
        a = ChannelAvoid(channel_id=cid, reach=reach, scope=scope, event_id=event_id, league_id=league_id,
                         sport=sport, reason=reason, note=note or None, source=source, created_at=now)
        db.session.add(a)
        rows.append(a)
    if not rows:
        return kept
    db.session.flush()
    games, leagues = _names(rows[:1])
    for a in rows:
        _event(a, 'set', now, _label(a, games, leagues))
    _mark(rows, now)
    return kept + rows


def _event(a, action: str, now: datetime, label: str) -> None:
    copies = 'every copy of its stream' if a.reach == REACH_STREAM else 'this channel only'
    verb = 'Kept off' if action == 'set' else 'Put back in'
    db.session.add(ChannelEvent(
        channel_id=a.channel_id, event_type=CHANNEL_AVOID_CHANGED, timestamp=now,
        detail=f'{verb} {label}, {copies}: {said(a.reason, a.note)}',
        extra_data=json.dumps({'action': action, 'avoid_id': a.id, 'scope': a.scope, 'reach': a.reach,
                               'reason': a.reason, 'note': a.note, 'source': a.source,
                               'event_id': a.event_id, 'league_id': a.league_id, 'sport': a.sport})))


def _release(answer_ids) -> int:
    """Put back the listings these answers rejected. Returns how many."""
    ids = sorted(set(answer_ids))
    n = 0
    for chunk in chunked(ids, 900):
        n += SportsMatch.query.filter(SportsMatch.avoid_id.in_(chunk)).update(
            {SportsMatch.rejected_at: None, SportsMatch.avoid_id: None}, synchronize_session=False)
    return n


def undo(avoid_id: int, now: datetime = None):
    """Take one answer back: the listings it rejected count again, it is deleted, and its row gets
    the undone event. Returns the answer as it was, or None when it is gone. Does not commit; the
    caller commits, then queues a match run, which marks again anything another answer covers."""
    a = db.session.get(ChannelAvoid, avoid_id)
    if a is None:
        return None
    now = now or datetime.utcnow()
    shared = _one_copy_streams([a])
    _release([a.id])
    channel_likeness.forget_answers([a.id])
    _event(a, 'undone', now, _label(a, *_names([a])))
    db.session.delete(a)
    db.session.flush()
    _settle_one_copy(shared, now)
    return a


def _one_copy_streams(answers) -> set:
    """The provider channels these answers' one-copy answers are set on rows of."""
    one = [a for a in answers if a.reach == REACH_ONE]
    return set(_stream_of(one).values()) if one else set()


def _settle_one_copy(provider_channel_ids, now: datetime, without=()) -> None:
    """Judge again what the one-copy answers still standing on rows of these provider channels
    reject, once an answer on one of them has gone or one of their rows is going. Several
    one-copy answers reject a match together, under the oldest's id, only while they cover
    every visible row: with one gone the others may cover less (the match counts again), and
    with a row gone one may now cover all that is left. What they rejected is put back and
    marked again from what stands."""
    pcs = sorted(provider_channel_ids)
    if not pcs:
        return
    others = []
    for chunk in chunked(pcs, 900):
        others += (ChannelAvoid.query.join(Channel, Channel.id == ChannelAvoid.channel_id)
                   .filter(ChannelAvoid.reach == REACH_ONE, Channel.provider_channel_id.in_(chunk))
                   .order_by(ChannelAvoid.id).all())
    others = [a for a in others if a.channel_id not in set(without)]
    if not others:
        return
    _release([a.id for a in others])
    _mark(others, now, without)


def _forget(answers, without=()) -> int:
    """Delete these answers and put back what they rejected, with no event: their channel, game or
    league is going. One-copy answers left on other rows of the same streams are judged again
    (_settle_one_copy()), `without` being the rows a channel delete is taking. Returns how many
    answers went."""
    answers = list(answers)
    if not answers:
        return 0
    shared = _one_copy_streams(answers)
    _release([a.id for a in answers])
    channel_likeness.forget_answers([a.id for a in answers])
    for chunk in chunked(sorted(a.id for a in answers), 900):
        ChannelAvoid.query.filter(ChannelAvoid.id.in_(chunk)).delete(synchronize_session=False)
    _settle_one_copy(shared, datetime.utcnow(), without)
    return len(answers)


def forget_channels(channel_ids, now: datetime = None, going=None) -> int:
    """The answers set on these channels, with every channel-delete path, in its own unit, before
    the rows go. An answer for every copy of the stream moves to a copy that stays (the lowest id
    left in the cluster), with an event there saying so, since it is about the stream and the
    stream is still on another account; one with no copy left, and every one-row answer, is
    deleted and puts back what it rejected. Returns how many were deleted. `going` names more
    channels the same delete takes later (a chunked delete's later chunks, dev/changelog/1943),
    so no answer moves to one of them."""
    ids = sorted({i for i in channel_ids if i is not None})
    gone = set(ids) | set(going or ())
    found = []
    for chunk in chunked(ids, 900):
        found += ChannelAvoid.query.filter(ChannelAvoid.channel_id.in_(chunk)).all()
    stream = [a for a in found if a.reach == REACH_STREAM]
    survivor = {}
    if stream:
        cluster_of = dict(db.session.query(Channel.id, Channel.provider_channel_id).filter(
            Channel.id.in_(sorted({a.channel_id for a in stream})), Channel.provider_channel_id.isnot(None)))
        for cluster in sorted(set(cluster_of.values())):
            left = [i for (i,) in db.session.query(Channel.id).filter(Channel.provider_channel_id == cluster)
                    .order_by(Channel.id) if i not in gone]
            if left:
                survivor[cluster] = left[0]
        now = now or datetime.utcnow()
        for a in stream:
            to = survivor.get(cluster_of.get(a.channel_id))
            if to is None:
                continue
            frm, a.channel_id = a.channel_id, to
            db.session.add(ChannelEvent(
                channel_id=to, event_type=CHANNEL_AVOID_CHANGED, timestamp=now,
                detail=f'Kept off games for every copy of its stream, moved here from channel {frm}, which was '
                       f'deleted: {said(a.reason, a.note)}',
                extra_data=json.dumps({'action': 'moved', 'avoid_id': a.id, 'from_channel_id': frm,
                                       'scope': a.scope, 'reach': a.reach, 'reason': a.reason, 'note': a.note,
                                       'source': a.source, 'event_id': a.event_id, 'league_id': a.league_id,
                                       'sport': a.sport})))
    return _forget([a for a in found if a.channel_id in gone], without=gone)


def forget_events(event_ids) -> int:
    """The game answers of these games, when they are pruned or their league deleted: a game's id
    can be handed to the next game stored, which must not inherit them. The marks on them go too."""
    ids = sorted({i for i in event_ids if i is not None})
    channel_likeness.forget_events(ids)
    found = []
    for chunk in chunked(ids, 900):
        found += ChannelAvoid.query.filter(ChannelAvoid.scope == AVOID_GAME, ChannelAvoid.event_id.in_(chunk)).all()
    return _forget(found)


def forget_league(league_id: int) -> int:
    """A deleted league's answers, and those of its games, with its games' marks."""
    channel_likeness.forget_league(league_id)
    found = ChannelAvoid.query.filter(or_(
        and_(ChannelAvoid.scope == AVOID_LEAGUE, ChannelAvoid.league_id == league_id),
        and_(ChannelAvoid.scope == AVOID_GAME, ChannelAvoid.event_id.in_(
            select(SportsEvent.id).where(SportsEvent.league_id == league_id).scalar_subquery())))).all()
    return _forget(found)


def repoint(old_id: int, new_id: int, now: datetime = None) -> int:
    """Move the answers set on a replaced channel to the channel that took its place
    (app/channel_successors.py): what they rejected is put back and marked again from the new
    row. Does not commit. Returns how many moved."""
    rows = ChannelAvoid.query.filter_by(channel_id=old_id).all()
    if not rows:
        return 0
    _release([a.id for a in rows])
    for a in rows:
        a.channel_id = new_id
    db.session.flush()
    _mark(rows, now or datetime.utcnow())
    return len(rows)


# ---------------------------------------------------------------------------
# The dialog's answer, whichever button asked
# ---------------------------------------------------------------------------

class Done:
    """What act() wrote: the answers kept, the rows whose adjustment or hide it moved (`touched`;
    one already at -100 or hidden is not), and the names of the hidden ones that stay visible
    while they are in the TV Guide or a channel group (Channel.hidden_deferred, read after the
    recompute)."""

    def __init__(self):
        self.answers, self.touched, self.deferred = [], [], []

    @property
    def adjusted(self) -> int:
        return len(self.touched) if self.kind == KEEP_LAST else 0

    @property
    def hidden(self) -> int:
        return len(self.touched) if self.kind == KEEP_HIDE else 0

    kind = None
    #: How many streams were marked, for the ones like them to go after the game's others.
    liked = 0


def _rows_for(channel_ids, reach: str, skip=()) -> list:
    """The rows a -100 adjustment or a hide goes on: every copy of each named row's stream for
    REACH_STREAM, the named rows alone for REACH_ONE, less `skip` (the row a play moved to)."""
    ids = {int(i) for i in channel_ids}
    if reach == REACH_STREAM:
        clusters = {c for (c,) in db.session.query(Channel.provider_channel_id)
                    .filter(Channel.id.in_(sorted(ids)), Channel.provider_channel_id.isnot(None))}
        if clusters:
            ids |= {i for (i,) in db.session.query(Channel.id).filter(Channel.provider_channel_id.in_(sorted(clusters)))}
    elif reach != REACH_ONE:
        raise AvoidRefused('Say which copies of the stream.')
    ids -= set(skip)
    return Channel.query.filter(Channel.id.in_(sorted(ids))).order_by(Channel.id).all() if ids else []


def _one_per_stream(channel_ids, reach: str) -> list:
    """The rows to set answers on: for REACH_STREAM one per stream (the first named of it), since
    the answer reaches every copy anyway; for REACH_ONE every row named."""
    ids = [int(i) for i in dict.fromkeys(channel_ids)]
    if reach != REACH_STREAM:
        return ids
    from .duplicate_streams import stream_keys
    keys, seen, out = stream_keys(ids), set(), []
    for i in ids:
        k = keys.get(i)
        if k is None or k in seen:
            continue
        seen.add(k)
        out.append(i)
    return out


def check(choice: str, reach: str, reason: str, note, source: str, has_game: bool) -> str:
    """The reminder to keep, once the dialog's answer is known to be one act() can write; raises
    AvoidRefused otherwise. A move asks this before it moves, so a refused answer leaves the play
    where it is."""
    note = clean_answer(reason, note)
    if choice not in KEEPS:
        raise AvoidRefused(f'"{choice}" is not something a channel can be kept off.')
    if reach not in REACHES:
        raise AvoidRefused('Say which copies of the stream.')
    if source not in MOVE_SOURCES and choice == KEEP_PLAY:
        raise AvoidRefused('Just this play is only for a play that is on now.')
    if not has_game and choice in AVOID_SCOPES:
        raise AvoidRefused('This play is not of a game, so there is no game to keep it off.', 409)
    if source not in SOURCES:
        raise ValueError(f'Unknown avoid source "{source}"')
    return note


def act(choice: str, channel_ids, reach: str, reason: str, note, source: str, event=None, skip=(),
        where: str = '', now: datetime = None, like=None) -> Done:
    """Write the dialog's answer for these rows, in the caller's retry_on_locked unit (no commit):

    - KEEP_PLAY writes nothing (a move's own failed_ids keeps the play off the channel);
    - a game, league, sport or every-game scope keeps answers (keep());
    - KEEP_LAST gives each chosen row LAST_ADJUSTMENT, with why (a row already at it keeps the
      reason it had), and from Remove keeps a game
      answer too, since the person pressed Remove on this game;
    - KEEP_HIDE hides each chosen row by hand and keeps an every-game answer, which holds every
      game off a row whose hide is deferred while it is in the guide or a group.

    `event` is the game the dialog was opened on (None for a play with no game), `skip` the rows
    never touched (the one a play moved to), `where` the surface for the adjustment's note. `like`
    also marks the channels for the game, which puts the channels like them after its others,
    whichever answer it was (app/channel_likeness.py); False takes such a mark back, since the last
    answer about a channel is the one that holds, and None (not asked) leaves it as it is.
    Raises AvoidRefused before writing anything when the answer cannot be kept."""
    note = check(choice, reach, reason, note, source, event is not None)
    now = now or datetime.utcnow()
    done = Done()
    if choice == KEEP_PLAY:
        return done
    _keep_choice(done, choice, channel_ids, reach, reason, note, source, event, skip, where, now)
    if event is not None and like is not None:
        if like:
            done.liked = channel_likeness.mark(event.id, channel_ids, done.answers)
        else:
            channel_likeness.unmark(channel_ids, event.id)
    return done


def _keep_choice(done, choice, channel_ids, reach, reason, note, source, event, skip, where, now) -> None:
    """act()'s writes for an answer that keeps something, into `done`."""
    if event is not None:
        league = db.session.get(SportsLeague, event.league_id)
        target = {'event_id': event.id, 'league_id': event.league_id,
                  'sport': league.sport if league is not None else None}
    else:
        target = {}
    set_on = _one_per_stream(channel_ids, reach)
    if choice in AVOID_SCOPES:
        done.answers = keep(set_on, choice, reach, reason, note, source, now=now, **target)
        return
    extra = {'cause': CAUSE, 'reason': reason, 'note': note or None, 'source': source}
    rows = _rows_for(channel_ids, reach, skip)
    if choice == KEEP_LAST:
        from .health_score import set_manual_adjustment
        text = (f'Tried last everywhere, from {where}: {said(reason, note)}. Set the score '
                f'adjustment back to 0 in Settings on this page to rank it normally again.')
        done.kind = KEEP_LAST
        for ch in rows:
            # One already at -100 keeps the reason it was given then (dev/changelog/1876).
            if (ch.manual_health_adjustment or 0) == LAST_ADJUSTMENT:
                continue
            if set_manual_adjustment(ch, LAST_ADJUSTMENT, text, why=f'Tried last everywhere, from {where}',
                                     extra=extra):
                done.touched.append(ch.id)
        if source == SOURCE_REMOVE:
            done.answers = keep(set_on, AVOID_GAME, reach, reason, note, source, now=now, **target)
        return
    if choice == KEEP_HIDE:
        from . import channel_hiding
        done.kind = KEEP_HIDE
        for ch in rows:
            if channel_hiding.set_hidden_override(ch, True, surface='avoid_dialog', extra=extra):
                done.touched.append(ch.id)
        ids = [ch.id for ch in rows]
        channel_hiding.recompute(ids)
        done.answers = keep(set_on, AVOID_ALL, reach, reason, note, source, now=now)
        # Read back, not from the loaded rows: the recompute is one UPDATE the session never saw.
        done.deferred = [n for (n,) in db.session.query(Channel.name).filter(
            Channel.id.in_(ids), Channel.hidden_deferred.is_(True)).order_by(Channel.name)] if ids else []
        return
    raise ValueError(f'Unknown keep choice "{choice}"')


class Kept:
    """What keep_off_channel() wrote for one channel: one of the KEPT_* outcomes, the answer kept
    (`choice`, one of KEEPS), the channel's name as it is now, how many other rows of its stream were given the adjustment or hidden
    (`copies_marked`), for KEPT_OFF what it is kept off as the dialog said it ("Every NHL game"),
    and for KEPT_HIDDEN the names of the hidden rows that stay visible while they are in the TV
    Guide or a channel group."""

    def __init__(self, choice: str, name: str, outcome: str, copies_marked: int = 0, kept_off: str = '',
                 deferred=(), liked=False):
        self.choice, self.name, self.outcome = choice, name, outcome
        self.copies_marked, self.kept_off, self.deferred = copies_marked, kept_off, list(deferred)
        #: Whether the channels like it now go after its game's others (app/channel_likeness.py).
        self.liked = liked


def keep_off_channel(choice: str, channel_id: int, reach: str, reason: str, note, source: str,
                     event_id=None, where: str = '', like=None) -> Kept:
    """Keep the stop-using dialog's answer for the one channel a play was on (act()), in its own
    unit, committed: a move from Watching now saves it BEFORE it asks the play to move, so a move
    that is refused or ends the play never loses it, and a finished play in the history has no
    play to move at all (dev/changelog/2018). `event_id` is the play's game, if it had one.

    Raises AvoidRefused with nothing written when the answer cannot be kept: an unusable answer,
    the channel no longer stored (404), its game no longer stored (409), or Just this play, which
    has nothing to keep. A kept answer queues a match run, as Remove does."""
    from .db_utils import retry_on_locked
    if choice == KEEP_PLAY:
        raise AvoidRefused('Just this play is only for a play that is on now.')

    @retry_on_locked()
    def _keep_and_commit():
        ch = db.session.get(Channel, channel_id)
        if ch is None:
            raise AvoidRefused('The channel it played is no longer stored.', 404)
        event = db.session.get(SportsEvent, event_id) if event_id is not None else None
        if event_id is not None and event is None and choice in AVOID_SCOPES:
            # The play's game was pruned since: there is no game left to keep it off.
            raise AvoidRefused('Its game is no longer stored.', 409)
        done = act(choice, [channel_id], reach, reason, note, source, event=event, where=where, like=like)
        label = ''
        if choice in AVOID_SCOPES:
            ctx = game_context(event)
            label = scope_label(choice, game_name=ctx['name'], league_name=ctx['league'],
                                league_sport=ctx['sport'] or None, sport=ctx['sport'], one=ctx['one'])
        name = ch.name
        db.session.commit()
        return done, label, name

    try:
        done, label, name = _keep_and_commit()
    except AvoidRefused:
        db.session.rollback()
        raise
    if done.answers:
        # A kept answer rejects listings, which can move a game's start, first airing and trust.
        from .scheduler import queue_sports_match
        queue_sports_match(reason='a stop-using answer kept a channel off games')
    marked = sum(1 for i in done.touched if i != channel_id)
    liked = bool(done.liked)
    if choice in AVOID_SCOPES:
        return Kept(choice, name, KEPT_OFF, kept_off=label, liked=liked)
    if choice == KEEP_LAST:
        return Kept(choice, name, KEPT_ADJUSTED if done.touched else KEPT_ALREADY, copies_marked=marked,
                    liked=liked)
    if choice == KEEP_HIDE:
        return Kept(choice, name, KEPT_HIDDEN, copies_marked=marked, deferred=done.deferred, liked=liked)
    raise ValueError(f'Unknown keep choice "{choice}"')


# ---------------------------------------------------------------------------
# What the pages show
# ---------------------------------------------------------------------------

def _noun(sport) -> str:
    from .sports_words import noun
    return noun(sport)[0]


def scope_label(scope: str, game_name: str = '', league_name: str = '', league_sport=None, sport=None,
                one: str = 'game') -> str:
    """What "Keep it off" said, as a label: 'This game' needs no name in the dialog, but a page
    showing an answer later names the game. Never lowercased: it can hold a league's name."""
    if scope == AVOID_GAME:
        return game_name or f'This {one}'
    if scope == AVOID_LEAGUE:
        return f'Every {league_name} {_noun(league_sport)}'
    if scope == AVOID_SPORT:
        return f'Every {sport} {_noun(sport)}'
    if scope == AVOID_ALL:
        return 'Every game of every sport'
    raise ValueError(f'Unknown avoid scope "{scope}"')


def _names(answers) -> tuple:
    """({event id: game name}, {league id: (name, sport)}) for these answers, two queries."""
    from .sports_data import event_game_name
    event_ids = sorted({a.event_id for a in answers if a.event_id is not None})
    league_ids = sorted({a.league_id for a in answers if a.league_id is not None})
    games = ({e.id: event_game_name(e) for e in SportsEvent.query.filter(SportsEvent.id.in_(event_ids)).all()}
             if event_ids else {})
    leagues = ({lg.id: (lg.name, lg.sport) for lg in SportsLeague.query.filter(SportsLeague.id.in_(league_ids)).all()}
               if league_ids else {})
    return games, leagues


def _label(a, games, leagues) -> str:
    league = leagues.get(a.league_id, ('', None))
    return scope_label(a.scope, game_name=games.get(a.event_id, ''), league_name=league[0],
                       league_sport=league[1], sport=a.sport)


def answers_view(avoid_ids, tz, h24: bool) -> dict:
    """{answer id: the answer as a game's Removed section shows it}: why, how far, which copies,
    when and from where. A few queries, whatever the count."""
    from .tz_utils import format_local
    ids = sorted({i for i in avoid_ids if i is not None})
    answers = ChannelAvoid.query.filter(ChannelAvoid.id.in_(ids)).all() if ids else []
    if not answers:
        return {}
    games, leagues = _names(answers)
    accounts = dict(db.session.query(Channel.id, Account.name).join(Account, Account.id == Channel.account_id)
                    .filter(Channel.id.in_([a.channel_id for a in answers])).all())
    out = {}
    for a in answers:
        out[a.id] = {
            'id': a.id, 'reason': a.reason, 'reason_label': REASON_LABELS[a.reason], 'note': a.note or '',
            'scope': a.scope, 'scope_label': _label(a, games, leagues),
            'reach': a.reach, 'account': accounts.get(a.channel_id, ''), 'source': a.source,
            'from': set_from(a.source),
            'at': format_local(a.created_at, 'day_datetime', tz=tz, h24=h24),
        }
    return out


def follows_of_sport(sport) -> list:
    """The names of the followed leagues of `sport`, for the dialog's Every sport sentence."""
    if not sport:
        return []
    rows = (db.session.query(SportsLeague.name)
            .filter(SportsLeague.sport == sport,
                    SportsLeague.id.in_(select(SportsFollow.league_id).scalar_subquery()))
            .order_by(SportsLeague.name).all())
    return [n for (n,) in rows]


def game_context(event) -> dict:
    """The game a dialog is about: its id, name, league, sport, word ("game", "race") and the
    followed leagues of its sport."""
    from .sports_data import event_game_name
    from .sports_view import event_noun
    league = db.session.get(SportsLeague, event.league_id)
    sport = league.sport if league is not None else None
    return {'id': event.id, 'name': event_game_name(event), 'league_id': event.league_id,
            'league': league.name if league is not None else '', 'sport': sport or '',
            'one': event_noun(league, event), 'league_one': _noun(sport),
            'leagues': follows_of_sport(sport)}


def streams_of(channel_ids, only_rows: bool = False) -> list:
    """These channels as provider streams for the dialog, in the order first named: each stream's
    lead (the first id named of it), its name, and its copies by account, every row of the stream
    when `only_rows` is False (an answer for every copy covers them all), else only the rows
    named. Each copy names its account and its channel ids; `held` is True when a copy is in the
    TV Guide or a channel group, which defers a hide (Channel.hidden_deferred). Three queries."""
    from .channel_hiding import channels_in_any_group
    ids = [int(i) for i in dict.fromkeys(channel_ids)]
    if not ids:
        return []
    named = {c.id: c for c in Channel.query.filter(Channel.id.in_(ids)).all()}
    clusters = {c.provider_channel_id for c in named.values() if c.provider_channel_id is not None}
    rows = dict(named)
    if clusters and not only_rows:
        for c in Channel.query.filter(Channel.provider_channel_id.in_(sorted(clusters))).all():
            rows[c.id] = c
    accounts = {a.id: a for a in Account.query.filter(Account.id.in_({c.account_id for c in rows.values()})).all()}
    grouped = channels_in_any_group(sorted(rows))
    streams, order = {}, []
    for cid in ids:
        c = named.get(cid)
        if c is None:
            continue
        key = c.provider_channel_id if c.provider_channel_id is not None else -c.id
        if key not in streams:
            streams[key] = {'channel_id': c.id, 'name': c.name, 'copies': {}}
            order.append(key)
    for c in sorted(rows.values(), key=lambda r: r.id):
        key = c.provider_channel_id if c.provider_channel_id is not None else -c.id
        s = streams.get(key)
        if s is None or (only_rows and c.id not in named):
            continue
        acct = accounts.get(c.account_id)
        cp = s['copies'].setdefault(c.account_id, {
            'account': {'id': c.account_id, 'name': acct.name if acct else f'account {c.account_id}',
                        'color': acct.color if acct else None},
            'channel_ids': [], 'held': False})
        cp['channel_ids'].append(c.id)
        # guide-flag-read-ok: a hide is deferred while a row is its own guide row (hidden_deferred)
        cp['held'] = cp['held'] or bool(c.in_guide) or c.id in grouped
    out = []
    for key in order:
        s = streams[key]
        lead_acct = named[s['channel_id']].account_id
        s['copies'] = sorted(s['copies'].values(),
                             key=lambda cp: (cp['account']['id'] != lead_acct, (cp['account']['name'] or '').lower()))
        out.append(s)
    return out


def _dialog_notes(channel_ids, kind: str) -> dict:
    """{channel id: what the dialog wrote} for each of these channels whose latest score adjustment
    (KEEP_LAST) or hide (KEEP_HIDE) event came from the stop-using dialog: {reason, reason_label,
    note, source, at}. A channel whose latest one was set anywhere else is left out, so a change
    made on its page since takes it off every list. One query per 900 channels."""
    if kind == KEEP_LAST:
        event_type = CHANNEL_HEALTH_OVERRIDE_CHANGED
    elif kind == KEEP_HIDE:
        event_type = CHANNEL_HIDE_OVERRIDE_CHANGED
    else:
        raise ValueError(f'Unknown kept setting "{kind}"')
    out = {}
    for chunk in chunked(sorted({i for i in channel_ids if i is not None}), 900):
        latest = (select(func.max(ChannelEvent.id))
                  .where(ChannelEvent.channel_id.in_(chunk), ChannelEvent.event_type == event_type)
                  .group_by(ChannelEvent.channel_id).scalar_subquery())
        # Only a latest event that names the dialog's cause is loaded and parsed: a channel hidden
        # or set to -100 by hand, which can be thousands, costs its row in the query alone. The
        # JSON check below stays the judge.
        for ev in ChannelEvent.query.filter(ChannelEvent.id.in_(latest),
                                            ChannelEvent.extra_data.like(f'%"cause": "{CAUSE}"%')).all():
            if not ev.extra_data:
                continue
            try:
                extra = json.loads(ev.extra_data)
            except ValueError:
                log.warning('Channel %d: event %d has extra_data that is not JSON', ev.channel_id, ev.id)
                continue
            if extra.get('cause') != CAUSE or extra.get('reason') not in REASON_LABELS:
                continue
            source = extra.get('source')
            out[ev.channel_id] = {'reason': extra['reason'], 'reason_label': REASON_LABELS[extra['reason']],
                                  'note': extra.get('note') or '', 'at': ev.timestamp,
                                  'source': source if source in SOURCES else None}
    return out


def _copy_note(channel_id: int, kind: str) -> dict | None:
    """The reason the dialog wrote with this channel's latest score adjustment or hide, when the
    latest one came from it: {reason_label, note}, else None."""
    found = _dialog_notes([channel_id], kind).get(channel_id)
    return {'reason_label': found['reason_label'], 'note': found['note']} if found else None


def channel_card(channel, tz, h24: bool) -> dict | None:
    """The channel page's Kept off games card, or None when nothing stands: the answers set on
    this row or on another copy of its stream (one set on another copy alone is shown dimmed, as
    not this channel's), and a line each for a -100 adjustment and a hide set from the dialog. A
    fixed number of queries."""
    from .tz_utils import format_local
    copies = {channel.id: channel.account_id}
    if channel.provider_channel_id is not None:
        copies.update(db.session.execute(
            select(Channel.id, Channel.account_id).where(Channel.provider_channel_id == channel.provider_channel_id)).all())
    answers = (ChannelAvoid.query.filter(ChannelAvoid.channel_id.in_(sorted(copies)))
               .order_by(ChannelAvoid.created_at.desc(), ChannelAvoid.id.desc()).all())
    last = _copy_note(channel.id, KEEP_LAST) if (channel.manual_health_adjustment or 0) == LAST_ADJUSTMENT else None
    hidden = _copy_note(channel.id, KEEP_HIDE) if channel.hidden_override is True else None
    if not answers and not last and not hidden:
        return None
    games, leagues = _names(answers)
    names = dict(db.session.query(Account.id, Account.name).filter(Account.id.in_(set(copies.values()))).all())
    rows = []
    for a in answers:
        here = a.channel_id == channel.id or a.reach == REACH_STREAM
        if a.reach == REACH_STREAM:
            others = sorted({names.get(acct, '') for cid, acct in copies.items()
                             if cid != channel.id and acct != channel.account_id})
            which = f'This channel, and its copies on {join_labels(others)}' if others else 'This channel only'
        elif here:
            which = 'This channel only'
        else:
            which = f'Not this channel: only its copy on {names.get(copies.get(a.channel_id), "")}'
        where = set_from(a.source, games.get(a.event_id, ''))
        rows.append({'id': a.id, 'here': here, 'reason_label': REASON_LABELS[a.reason], 'note': a.note or '',
                     'kept_off': _label(a, games, leagues), 'which': which,
                     'set': f'{format_local(a.created_at, "day_datetime", tz=tz, h24=h24)}, from {where}',
                     'wide': a.scope != AVOID_GAME, 'scope': a.scope})
    return {'rows': rows, 'last': last, 'hidden': hidden}


# ---------------------------------------------------------------------------
# Every standing answer, for the Sports page's Kept off tab (dev/changelog/2021)
# ---------------------------------------------------------------------------

#: What a row of the list is: an answer that keeps a channel off games, or a -100 or a hide the
#: dialog set. A branch on one names all three.
ROW_AVOID = 'avoid'
ROW_LAST = KEEP_LAST
ROW_HIDE = KEEP_HIDE
#: What the list's "Kept off" filter offers, in its order: the four scopes, then the two settings.
KEPT_LABELS = {
    AVOID_GAME: 'One game',
    AVOID_LEAGUE: 'A league',
    AVOID_SPORT: 'A sport',
    AVOID_ALL: 'Every game',
    KEEP_LAST: 'Tried last everywhere',
    KEEP_HIDE: 'Hidden',
}


def _which(own_account: int, accounts, names: dict, stream: bool) -> str:
    """The Copies cell: which rows an answer covers, named by their accounts."""
    if not stream:
        return 'This channel only'
    others = sorted({names.get(a, '') for a in accounts if a != own_account})
    return f'This channel, and its copies on {join_labels(others)}' if others else 'This channel only'


def standing_list(tz, h24: bool) -> list:
    """Every answer the stop-using dialog keeps, newest first, as the Sports page's Kept off tab
    lists them: each ChannelAvoid row, and each -100 adjustment and hide the dialog set and nobody
    has changed since (_dialog_notes()), one row per stream for those, since the dialog sets them on
    every copy it was asked to. A few queries per 900 answers and per 900 channels at -100 or hidden
    by hand; a channel set by hand costs its row in one query and is never parsed (measured 0.3 s
    with 50,000 hidden by hand, dev/changelog/2021)."""
    from flask import url_for
    from .tz_utils import format_local
    answers = ChannelAvoid.query.order_by(ChannelAvoid.created_at.desc(), ChannelAvoid.id.desc()).all()
    last_ids = [i for (i,) in db.session.query(Channel.id).filter(Channel.manual_health_adjustment == LAST_ADJUSTMENT)]
    hide_ids = [i for (i,) in db.session.query(Channel.id).filter(Channel.hidden_override.is_(True))]
    notes = {ROW_LAST: _dialog_notes(last_ids, KEEP_LAST) if last_ids else {},
             ROW_HIDE: _dialog_notes(hide_ids, KEEP_HIDE) if hide_ids else {}}
    wanted = {a.channel_id for a in answers} | set(notes[ROW_LAST]) | set(notes[ROW_HIDE])
    if not wanted:
        return []
    chans = {}
    for chunk in chunked(sorted(wanted), 900):
        for row in db.session.execute(select(Channel.id, Channel.name, Channel.account_id, Channel.provider_channel_id,
                                             Channel.hidden_deferred).where(Channel.id.in_(chunk))).all():
            chans[row.id] = row
    clusters = sorted({chans[a.channel_id].provider_channel_id for a in answers
                       if a.reach == REACH_STREAM and a.channel_id in chans
                       and chans[a.channel_id].provider_channel_id is not None})
    cluster_accounts = {}
    for chunk in chunked(clusters, 900):
        for cluster, acct in db.session.execute(select(Channel.provider_channel_id, Channel.account_id)
                                                .where(Channel.provider_channel_id.in_(chunk))).all():
            cluster_accounts.setdefault(cluster, set()).add(acct)
    # Every account the Copies cell names too, not only the listed rows' own.
    account_ids = {c.account_id for c in chans.values()}.union(*cluster_accounts.values())
    accounts = {a.id: a for a in Account.query.filter(Account.id.in_(sorted(account_ids))).all()}
    names = {i: a.name for i, a in accounts.items()}
    games, leagues = _names(answers)

    def head(cid):
        c = chans[cid]
        acct = accounts.get(c.account_id)
        return ({'id': c.id, 'name': c.name, 'url': url_for('channels.channel_detail', channel_id=c.id)},
                {'name': acct.name if acct else f'account {c.account_id}', 'color': acct.color if acct else None,
                 'url': url_for('accounts.account_detail', account_id=c.account_id)})

    def when(at, source, game=''):
        where = set_from(source, game) if source else 'the stop-using dialog'
        return f'{format_local(at, "day_datetime", tz=tz, h24=h24)}, from {where}'

    rows = []
    for a in answers:
        if a.channel_id not in chans:
            continue
        c = chans[a.channel_id]
        channel, account = head(a.channel_id)
        copies = cluster_accounts.get(c.provider_channel_id, ()) if c.provider_channel_id is not None else ()
        rows.append({'key': f'avoid-{a.id}', 'kind': ROW_AVOID, 'avoid_id': a.id, 'channel_ids': [a.channel_id],
                     'channel': channel, 'account': account, 'reason': a.reason,
                     'reason_label': REASON_LABELS[a.reason], 'note': a.note or '', 'kept': a.scope,
                     'kept_off': _label(a, games, leagues),
                     'which': _which(c.account_id, copies, names, a.reach == REACH_STREAM),
                     'set': when(a.created_at, a.source, games.get(a.event_id, '')), 'at': a.created_at,
                     'wide': a.scope != AVOID_GAME})
    for kind in (ROW_LAST, ROW_HIDE):
        # One row per stream and per answer: the copies one dialog answer set share its reason,
        # its reminder and where it was given.
        folds = {}
        for cid in sorted(notes[kind]):
            if cid not in chans:
                continue
            n = notes[kind][cid]
            cluster = chans[cid].provider_channel_id
            key = (-cid if cluster is None else cluster, n['reason'], n['note'], n['source'])
            folds.setdefault(key, []).append(cid)
        for ids in folds.values():
            lead = ids[0]
            n = max((notes[kind][i] for i in ids), key=lambda x: x['at'])
            channel, account = head(lead)
            # The hide alone: what keeps a hidden channel off games is its Every game answer, a
            # row of its own. A hide waits while the row is in the TV Guide or a channel group.
            if kind == ROW_LAST:
                label = f'Tried last everywhere (score adjustment {LAST_ADJUSTMENT})'
            elif all(chans[i].hidden_deferred for i in ids):
                label = 'Hidden once it leaves the TV Guide and its merged channels'
            else:
                label = 'Hidden from search and the pickers'
            rows.append({'key': f'{kind}-{lead}', 'kind': kind, 'avoid_id': None, 'channel_ids': ids,
                         'channel': channel, 'account': account, 'reason': n['reason'],
                         'reason_label': n['reason_label'], 'note': n['note'], 'kept': kind, 'kept_off': label,
                         'which': _which(chans[lead].account_id, {chans[i].account_id for i in ids}, names, True),
                         'set': when(n['at'], n['source']), 'at': n['at'], 'wide': False})
    rows.sort(key=lambda r: (r['at'], r['key']), reverse=True)
    return rows


class Taken:
    """What take_back() set back: the kind (KEEP_LAST or KEEP_HIDE), the channel's name, how many
    rows it set back and left (`left`: changed on their pages since, so not the dialog's), and for a
    hide whether any row's hide was in effect (`was_hidden`; a deferred one deleted no listings)."""

    def __init__(self, kind: str, name: str, count: int, left: int, was_hidden: bool = False):
        self.kind, self.name, self.count, self.left = kind, name, count, left
        self.was_hidden = was_hidden

    @property
    def message(self) -> str:
        copies = f' on {self.count} copies' if self.count > 1 else ''
        if self.kind == KEEP_LAST:
            said_ = f'{self.name}\'s score adjustment is back to 0{copies}, so it ranks as its health says again.'
        elif self.kind == KEEP_HIDE:
            said_ = f'{self.name} is no longer hidden{copies}: it follows your hide rules again.'
            if self.was_hidden:
                said_ += ' Its guide comes back with its account\'s next sync.'
            said_ += ' Its Every game of every sport row still keeps it off games until you undo that too.'
        else:
            raise ValueError(f'Unknown kept setting "{self.kind}"')
        if self.left:
            said_ += f' {self.left} other {"copy was" if self.left == 1 else "copies were"} changed on their page since and left as they are.'
        return said_


def take_back(kind: str, channel_ids, where: str = 'Kept off on the Sports page') -> Taken:
    """Set back a -100 adjustment (KEEP_LAST) or a hide (KEEP_HIDE) the dialog set, on these rows:
    the adjustment to 0, the hide to the rules (as Un-hide channel does). Only a row that still
    holds what the dialog wrote is touched, so a client cannot clear a setting a person made on a
    channel's page; AvoidRefused when none does. Does not commit: the caller's retry_on_locked
    unit does."""
    if kind not in (KEEP_LAST, KEEP_HIDE):
        raise AvoidRefused('That is not something the stop-using dialog sets.')
    try:
        ids = sorted({int(i) for i in channel_ids})
    except (TypeError, ValueError):
        raise AvoidRefused('Say which channels.')
    rows = Channel.query.filter(Channel.id.in_(ids)).order_by(Channel.id).all() if ids else []
    if not rows:
        raise AvoidRefused('Those channels are no longer stored.', 404)
    notes = _dialog_notes([c.id for c in rows], kind)
    if kind == KEEP_LAST:
        held = [c for c in rows if c.id in notes and (c.manual_health_adjustment or 0) == LAST_ADJUSTMENT]
    else:
        held = [c for c in rows if c.id in notes and c.hidden_override is not None and bool(c.hidden_override)]
    if not held:
        raise AvoidRefused('It was changed on its channel page since, so nothing was set back.', 409)
    if kind == KEEP_LAST:
        from .health_score import set_manual_adjustment
        for c in held:
            set_manual_adjustment(c, 0, None, why=f'No longer tried last everywhere, from {where}')
        channel_likeness.unmark([c.id for c in held])
        was_hidden = False
    else:
        from . import channel_hiding
        was_hidden = any(c.hidden for c in held)
        for c in held:
            channel_hiding.set_hidden_override(c, None, surface='kept_off_list')
        channel_hiding.recompute([c.id for c in held])
    return Taken(kind, held[0].name, len(held), len(rows) - len(held), was_hidden)
