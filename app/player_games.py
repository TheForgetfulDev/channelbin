"""The games on an Up next channel's row in ChannelBin TV's guide, and which channel watching one
plays (dev/docs/DESIGN-own-player.md 15.5, dev/changelog/2375).

Nothing is decided here. The games and where each is on are the Up next picture's own
(sports_up_next.coming()); recording one is app/player_recordings.py, through the game option Record
offers anywhere; and the channel a game is watched on is one of two existing picks:

1. a sports channel of this login's that is on the game right now, asked as a tune-in asks
   (output_feed.resolve_play()), then
2. the first channel in ChannelBin's order for the game (auto_rules.game_sources()) that this login
   has in its list, by the walk a sports channel's play makes (output_feed.sports_member_now()).

What comes back is a feed id the TV then plays like any other, so nothing about a play is new.
Reads only: no seat, no admission ticket, no row.
"""
from dataclasses import replace
from datetime import datetime
from typing import Optional

from . import db, output_feed, sports_feed
from .db_utils import in_ids

NOT_COMING = 'That is no longer coming up on this channel.'
NOT_ON_YET = 'It has not started yet.'
NOT_HERE = "None of this TV's channels has it right now."


def coming(cfg, login) -> dict:
    """{feed id as text: [game]} for each Up next channel of the login, soonest first. Kept for a
    minute, one answer for every login: what differs is which of the channels a
    login has."""
    from . import player_api
    feeds = [ch['feed_id'] for cat in player_api.catalog_answer(cfg, login)['categories'] for ch in cat['channels']
             if ch['kind'] == 'up_next']
    if not feeds:
        return {}
    every = output_feed.kept_answer(('player-coming',), lambda: _coming_built(cfg))
    return {str(feed_id): every.get(feed_id, []) for feed_id in feeds}


def _coming_built(cfg) -> dict:
    from .player_api import utc_text
    from .sports_up_next import channels, coming as games_of
    return {output_feed.feed_id_for_up_next(number): [
        {'id': g.id, 'name': g.name, 'short': g.short, 'league': g.league, 'start': utc_text(g.start),
         'stop': utc_text(g.stop), 'where': g.where} for g in games]
        for number, games in games_of(channels(), datetime.utcnow(), cfg).items()}


def on_channel(cfg, login, feed_id: int, game_id: int, now: datetime) -> Optional[dict]:
    """The game with this id on the login's Up next channel `feed_id` and not over, or None."""
    from .player_api import parse_utc
    return next((g for g in coming(cfg, login).get(str(feed_id), ())
                 if g['id'] == game_id and parse_utc(g['stop']) > now), None)


def watch(cfg, login, feed_id: int, game_id: int, now: Optional[datetime] = None) -> Optional[dict]:
    """What watching a game of the Up next channel `feed_id` plays: {'channel': {'feed_id', 'name'}
    or None, 'why_not': a sentence when None}. None when the channel does not show the game."""
    from .database import SportsEvent
    from .player_api import parse_utc
    now = now or datetime.utcnow()
    game = on_channel(cfg, login, feed_id, game_id, now)
    event = db.session.get(SportsEvent, game_id) if game is not None else None
    if event is None:
        return None
    if parse_utc(game['start']) > now:
        return {'channel': None, 'why_not': NOT_ON_YET}
    rows = output_feed.catalog(cfg, login=login)
    row = _sports_channel(cfg, login, rows, event, now) or _first_of_ours(cfg, login, rows, event, now)
    if row is None:
        return {'channel': None, 'why_not': NOT_HERE}
    return {'channel': {'feed_id': row.feed_id, 'name': row.sent_name}, 'why_not': ''}


def _sports_channel(cfg, login, rows, event, now: datetime):
    """The login's sports channel that a tune-in would find on `event` now, or None. One that carries
    it can be on another game, when two overlap."""
    ours = {row.row.row.id: row for row in rows if row.kind == output_feed.KIND_SPORTS}
    if not ours:
        return None
    for served in sports_feed.carriers(sports_feed.served_channels(), [event]).get(event.id, ()):
        row = ours.get(served.row.id)
        if row is None:
            continue
        play = output_feed.resolve_play(row.feed_id, cfg, now=now, accounts=login.accounts)
        if play is not None and play.member is not None and play.event_id == event.id:
            return row
    return None


def _showings_now(cfg, event, now: datetime, window: tuple) -> list:
    """The showings of `event` a tune-in would find on now, in ChannelBin's order: read as a sports
    channel's play reads them (output_feed._play_found()), so a game running past its listing, or
    one a guide lists at another time, is on here whenever its row says it is."""
    from . import auto_rules
    from .database import SportsLeague
    before, after = window
    league = db.session.get(SportsLeague, event.league_id)
    found = sports_feed.playing_now(sports_feed.OneGame(league, event.id), now, event_id=event.id,
                                    before=before, after=after)
    if not found.channels:
        return []
    if found.named is not None:
        picked = auto_rules.game_sources(event.id, now, cfg)
        return picked.play_sources if picked is not None and picked.pick.kind == auto_rules.PICK_EVENT else []
    for listings in (found.listings, found.ended):
        picked = auto_rules.game_sources(event.id, now, cfg, listings=listings) if listings else None
        if picked is not None and picked.play_sources:
            return picked.play_sources
    return []


def _first_of_ours(cfg, login, rows, event, now: datetime):
    """The login's channel for the first showing of `event` that can play and that it has, or None."""
    from .channel_groups import blocked_account_ids_now
    from .database import Channel
    from .game_quality import choice_for
    from .sports_times import SIDE_OUTPUT
    fcfg = output_feed.feed_config(cfg)
    groups, streams = {}, {}
    for row in rows:
        if row.kind in (output_feed.KIND_GROUP, output_feed.KIND_DYNAMIC_GROUP):
            groups.setdefault(row.row.id, row)
        elif row.kind in (output_feed.KIND_CHANNEL, output_feed.KIND_DYNAMIC):
            streams.setdefault(row.row.provider_channel_id, row)
    showings = []
    for s in _showings_now(cfg, event, now, output_feed.sports_window(fcfg)):
        if s.group_id is None or s.group_id in groups:
            showings.append(s)
        else:
            # A merged channel this login lacks: it can still have one of its channels by itself.
            showings += [replace(s, channel_id=i, group_id=None, members=None, carriers=None, other_members=0)
                         for i in sorted(s.carriers or {s.channel_id})]
    singles = sorted({s.channel_id for s in showings if s.group_id is None})
    stream_of = dict(db.session.query(Channel.id, Channel.provider_channel_id)
                     .filter(in_ids(Channel.id, singles)).all()) if singles else {}

    def row_of(showing):
        return groups.get(showing.group_id) if showing.group_id is not None else streams.get(stream_of.get(showing.channel_id))

    blocked, quality = blocked_account_ids_now(), choice_for(event, SIDE_OUTPUT, cfg)
    mine = [s for s in showings if row_of(s) is not None]
    while mine:
        member, _why, showing = output_feed.sports_member_now(
            mine, blocked, output_feed.play_accounts(fcfg, login.accounts), quality=quality, cfg=cfg,
            event_id=event.id)
        if member is None:
            return None
        row = row_of(showing)
        if not showing.other_members or _plays_the_game(row, showing, cfg, login, now):
            return row
        mine = [s for s in mine if row_of(s) is not row]
    return None


def _plays_the_game(row, showing, cfg, login, now: datetime) -> bool:
    """Whether a tune-in to a merged channel lands on a channel of it that has the game, when some of
    its channels' guides show something else then (_Showing.members). A play of the merged channel
    knows nothing of the game, so it can start on any of them."""
    from .database import Channel
    play = output_feed.resolve_play(row.feed_id, cfg, now=now, accounts=login.accounts)
    if play is None or play.member is None:
        return False
    # By stream: the play may be on another account's copy of the channel.
    return db.session.query(Channel.id).filter(
        in_ids(Channel.id, sorted(showing.members)),
        Channel.provider_channel_id == play.member.provider_channel_id).first() is not None
