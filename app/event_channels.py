"""Event and team channels: a test that failed before the channel's game does not count.

A pay-per-view or event channel, and a team's own channel, serves the provider's offline clip
or nothing at all until its game starts. A health check hours before the game finds it dark,
and counting that failure lowered the score of what can be the best channel for the game once
it starts: on prod's snapshot of 2026-12-22, event categories passed 30% of game checks taken
2 to 6 hours before the start and 73% after it, and team categories 1 of 171, nearly all
taken hours early (dev/changelog/2203).

So a finished test is kept out of the score, and says why, when all three hold:
  - it failed the way a channel that is not on yet fails (NOT_ON_YET),
  - the tested row's category reads as an event or team category (EVENT_CATEGORY),
  - a game listed on its stream starts after the test began and within GAME_AHEAD of it, and
    none on it had started within GAME_LENGTH before the test (a failure during a game counts).

The decision is taken once, when the test finishes, and stored on the test
(ChannelTest.not_counted), so a replay a month later reads the same answer and never asks a
guide that has moved on. A wrong guess can only leave a failure out, never count a pass that
did not happen. A pass, and anything taken after the game started, counts as always.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Iterable, Optional, Tuple

from . import db
from .database import (Channel, ChannelTest, SportsEvent, SportsMatch,
                       TEST_NOT_COUNTED_BEFORE_GAME, TEST_STATUS_FAILED)
from .db_utils import chunked, retry_on_locked
from .stream_outcome import OUT_NO_ANSWER, OUT_NO_DATA, OUT_OFFLINE, stored_outcome

log = logging.getLogger(__name__)

#: How far ahead of a test its game may be. A team plays about every two days, and the team
#: channel this was measured on failed 12 to 36 hours before each game.
GAME_AHEAD = timedelta(hours=48)
#: How long after its start a game is taken to be on. A failure inside it counts, whatever game
#: is listed next: an NHL or NBA game runs under 3 hours, an NFL game about 3.5.
GAME_LENGTH = timedelta(hours=4)

#: The ways a channel that is not on yet fails: the provider's offline clip, or nothing came
#: through. Not "the stream does not exist", another HTTP error, or anything about the account,
#: which say something about the channel at any hour.
NOT_ON_YET = (OUT_OFFLINE, OUT_NO_DATA, OUT_NO_ANSWER)

#: Categories that read as pay-per-view, event or team channels. Narrower than
#: stream_check._UNLIKELY, which also names radio, replays and VOD lists - channels that are
#: dark for other reasons and have no game to wait for.
EVENT_CATEGORY = re.compile(
    r'ppv|pay[\s-]*per[\s-]*view|\bevents?\b|\bteams?\b|game\s*pass|league\s*pass'
    r'|center\s*ice|sunday\s*ticket|extra\s*innings|espn\s*(\+|plus)', re.IGNORECASE)


def is_event_category(category: Optional[str]) -> bool:
    return bool(category) and EVENT_CATEGORY.search(category) is not None


def first_game_ahead(started_at, games: Iterable[Tuple[int, object, object]]) -> Optional[int]:
    """The id of the earliest game that starts after `started_at` and within GAME_AHEAD of it,
    from (event id, start, gone_since) tuples; None when there is none, and None too when a game
    on the stream had started within GAME_LENGTH before the test, since a failure during a game
    is a real one whatever is listed next. A match the matcher had stopped finding before the
    test began was not listed then and is passed over. Pure."""
    best = None
    for event_id, start_at, gone_since in games:
        if start_at is None or (gone_since is not None and gone_since <= started_at):
            continue
        if started_at - GAME_LENGTH < start_at <= started_at:
            return None
        if not (started_at < start_at <= started_at + GAME_AHEAD):
            continue
        if best is None or (start_at, event_id) < best:
            best = (start_at, event_id)
    return best[1] if best else None


def _games_q(provider_channel_ids, event_ids):
    """(provider channel id, event id, start, gone_since) for the games listed on these streams,
    and (None, event id, start, None) for the games named by id. Two queries at most."""
    rows = []
    pcs = sorted({p for p in provider_channel_ids if p is not None})
    for chunk in chunked(pcs, 500):
        rows += db.session.query(SportsMatch.provider_channel_id, SportsEvent.id,
                                 SportsEvent.start_at, SportsMatch.gone_since).join(
            SportsEvent, SportsEvent.id == SportsMatch.event_id).filter(
            SportsMatch.provider_channel_id.in_(chunk),
            SportsMatch.rejected_at.is_(None)).all()
    ids = sorted({e for e in event_ids if e is not None})
    for chunk in chunked(ids, 500):
        rows += [(None, eid, start, None) for eid, start in db.session.query(
            SportsEvent.id, SportsEvent.start_at).filter(SportsEvent.id.in_(chunk))]
    return rows


def _game_for(test, provider_channel_id, rows) -> Optional[int]:
    games = [(eid, start, gone) for pc, eid, start, gone in rows
             if (pc is not None and pc == provider_channel_id)
             or (pc is None and eid == test.game_check_event_id)]
    return first_game_ahead(test.test_started_at, games)


def game_before(test, channel, outcome: str) -> Optional[int]:
    """The id of the game `test` came before when it is a failure to keep out of the score
    (the module docstring's three conditions), else None. Asks nothing of the database
    unless the first two hold."""
    if (test is None or channel is None or test.status != TEST_STATUS_FAILED
            or outcome not in NOT_ON_YET or not is_event_category(channel.category_name)):
        return None
    rows = _games_q([channel.provider_channel_id], [test.game_check_event_id])
    return _game_for(test, channel.provider_channel_id, rows)


def leave_out(test, event_id: int) -> None:
    """Mark `test` as kept out of the score because it came before game `event_id`. Mutates;
    does not commit."""
    test.not_counted = TEST_NOT_COUNTED_BEFORE_GAME
    test.not_counted_event_id = event_id


def game_words(tests) -> dict:
    """{test id: "<game> at <time>"} for the tests in `tests` this rule left out, naming the game
    each came before, for the badge that says why it does not count. A test whose game has since
    been pruned is left out of the dict, and the badge says "its listed game". One query."""
    from .tz_utils import format_local
    marked = {t.id: t.not_counted_event_id for t in tests
              if t.not_counted == TEST_NOT_COUNTED_BEFORE_GAME and t.not_counted_event_id}
    if not marked:
        return {}
    games = {}
    for chunk in chunked(sorted(set(marked.values())), 500):
        for eid, name, start in db.session.query(SportsEvent.id, SportsEvent.name,
                                                 SportsEvent.start_at).filter(
                SportsEvent.id.in_(chunk)):
            games[eid] = f'{name} at {format_local(start)}' if start else name
    return {tid: games[eid] for tid, eid in marked.items() if eid in games}


def backfill_before_game(cfg) -> int:
    """Migration 194's obligation: mark the failures already on record that this rule leaves
    out, as far as the games still stored can show, and replay the score of every channel that
    read one. Called from create_app() before the scheduler starts. Re-runnable from the top:
    the marking skips what is marked, and the replay covers every channel with a marked test,
    so a stop between the two is finished by the next start. Returns how many tests it marked."""
    from .migrations import _BF_BEFORE_GAME_TESTS, obligation_pending
    if not obligation_pending(_BF_BEFORE_GAME_TESTS):
        return 0

    rows = [r for r in db.session.query(Channel.id, Channel.category_name,
                                        Channel.provider_channel_id)
            if is_event_category(r[1])]
    stream_of = {cid: pc for cid, _cat, pc in rows}

    @retry_on_locked()
    def _mark(chunk):
        tests = ChannelTest.query.filter(
            ChannelTest.channel_id.in_(chunk),
            ChannelTest.status == TEST_STATUS_FAILED,
            ChannelTest.not_counted.is_(None)).all()
        tests = [t for t in tests if stored_outcome(t) in NOT_ON_YET]
        games = _games_q([stream_of[t.channel_id] for t in tests],
                         [t.game_check_event_id for t in tests])
        marked = 0
        for t in tests:
            event_id = _game_for(t, stream_of[t.channel_id], games)
            if event_id is not None:
                leave_out(t, event_id)
                marked += 1
        db.session.commit()
        return marked

    marked = sum(_mark(chunk) for chunk in chunked(sorted(stream_of), 500))
    replayed = replay_marked(cfg)
    _finish()
    log.info('Health scores: %d earlier failure(s) of event or team channels before their game '
             'no longer count; %d channel(s) recomputed.', marked, replayed)
    return marked


def replay_marked(cfg) -> int:
    """Replay every channel whose score read a test this rule left out: the channel holding it,
    every other copy of its stream (which read it when it was a fact about the stream), and every
    channel that carries its history through a replacement link. Commits a batch at a time.
    A fixed handful of queries, plus one per replacement hop."""
    from .database import ChannelReplacement
    from .health_recompute import replay_and_note
    marked = {cid for (cid,) in db.session.query(ChannelTest.channel_id).filter(
        ChannelTest.not_counted == TEST_NOT_COUNTED_BEFORE_GAME).distinct()}
    owed = set(marked)
    clusters = set()
    for chunk in chunked(sorted(marked), 500):
        clusters.update(c for (c,) in db.session.query(Channel.duplicate_cluster_id).filter(
            Channel.id.in_(chunk), Channel.duplicate_cluster_id.isnot(None)))
    for chunk in chunked(sorted(clusters), 500):
        owed.update(c for (c,) in db.session.query(Channel.id).filter(
            Channel.duplicate_cluster_id.in_(chunk)))
    # Forward along carried replacement links: a successor's ledger reads its predecessors'
    # tests (health_recompute._chain()).
    frontier = set(marked)
    while frontier:
        nxt = set()
        for chunk in chunked(sorted(frontier), 500):
            nxt.update(n for (n,) in db.session.query(ChannelReplacement.new_channel_id).filter(
                ChannelReplacement.old_channel_id.in_(chunk),
                ChannelReplacement.health_carried.is_(True),
                ChannelReplacement.new_channel_id.isnot(None)))
        frontier = nxt - owed
        owed |= nxt
    reason = 'failures before its game on an event or team channel no longer count'

    @retry_on_locked()
    def _replay(batch):
        channels = Channel.query.filter(Channel.id.in_(batch)).order_by(Channel.id).all()
        for channel in channels:
            replay_and_note(channel, cfg, reason)
        db.session.commit()
        return len(channels)

    return sum(_replay(batch) for batch in chunked(sorted(owed), 200))


@retry_on_locked()
def _finish():
    from .migrations import _BF_BEFORE_GAME_TESTS, finish_obligation
    finish_obligation(_BF_BEFORE_GAME_TESTS)
    db.session.commit()
