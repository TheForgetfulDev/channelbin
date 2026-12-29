"""Event and team channels: a test taken outside their game's time does not count.

A pay-per-view or event channel, and a team's own channel, shows its game while the game is on
and something else, or nothing, the rest of the time: the provider's offline clip, a "no event"
card, commercials, another sport. A check hours before the game says nothing about how good the
channel is once it starts, whichever way it went. Measured on prod's channels (dev/changelog/2372):
hours before a start 20 to 30% of these checks passed and about 1 in 100 showed the game or its
pregame; within the hour after it 51 to 62% passed and most of those showed the game.

So a finished test, passed or failed, is kept out of the score, and says why, when all hold:
  - it is not about the account (a refused login, a stream server that cannot be reached), which
    says the same thing at any hour,
  - the tested row's category is an event or team category (is_event_category()): what a person
    said of it, else its name (EVENT_CATEGORY), else its channels' guides (app/event_categories.py),
  - a game listed on its stream starts within GAME_REACH of the test, before or after it, and the
    test ran during none of them: from a game's start to GAME_LENGTH past it.

With no such game the test counts: ChannelBin knows of no game it could be outside of, and some
of these categories hold channels that are always on.

The decision is taken once, when the test finishes, and stored on the test
(ChannelTest.not_counted), so a replay a month later reads the same answer and never asks a
guide that has moved on. It is taken again only when a category starts or stops being one of these
(app/event_categories.py). This replaced the first form of the rule, which left out only some
failures and only before a game (dev/changelog/2203).

The same category test decides which channels "Use PPV, event and team channels" is about
(`sports_data.use_event_channels`, used_for_sports()): off, a game is never taken from one, by
Record, a rule for a league, a sports channel on the IPTV output, a recording moving off a dead
channel or a game's health check. sports_match.not_left_off() is where that is applied.

A channel of one of these categories with no score of its own ranks by its category's record
(record_of(), dev/changelog/2447): how many of the category's counted checks passed on that
provider, every account of it together. Worked out from the checks on record, never stored, and
read in one place, channel_groups.effective_score(), with record_ranks() for the same answer in
SQL.

They are checked while their game is on, the one time a check of them counts (app/game_check.py,
DESIGN-sports-data.md 20.3): the check hours before a game leaves them out (a person's check takes what they ask for, and so does
a league's or team's automatic health check, app/game_auto_check.py). A recording looks at them
once more just before it starts, and a pass then puts the channel ahead in that recording's own
order (passed_before_start()) and changes nothing else.
"""
from __future__ import annotations

import json
import logging
import re
import time
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Iterable, Optional, Tuple

from . import db
from .database import (Account, Channel, ChannelHealthExclusion, ChannelTest, SCOPE_STREAM, SCOPE_UNCONFIRMED,
                       SPORTS_MATCH_KIND_TEAM_CHANNEL, SportsEvent, SportsMatch,
                       TEST_NOT_COUNTED_OUTSIDE_GAME, TEST_STATUS_COMPLETED,
                       TEST_STATUS_FAILED)
from .db_utils import chunked, retry_on_locked
from .stream_outcome import OUT_ACCOUNT_LEVEL, stored_outcome

log = logging.getLogger(__name__)

#: How far from a test, either way, a game may start and still be the one it was outside of. A
#: team can go five days between games, and its channel is dark for all of them; a guide lists
#: about a week.
GAME_REACH = timedelta(days=7)
#: How long after its start a game is taken to be on. A test inside it counts: an NHL or NBA game
#: runs under 3 hours, an NFL game about 3.5. It starts at the start and not a while before it:
#: in the 15 minutes before, two of three checks still failed (dev/changelog/2372).
GAME_LENGTH = timedelta(hours=4)

#: When a game's PPV, event and team channels are checked: from this long after its start, no check
#: beginning later than the second (DESIGN-sports-data.md 20.3).
CHECK_AFTER_START = timedelta(minutes=5)
CHECK_UNTIL = timedelta(minutes=30)

#: Categories that read as pay-per-view, event or team channels. Narrower than
#: stream_check._UNLIKELY, which also names radio, replays and VOD lists - channels that are
#: dark for other reasons and have no game to wait for.
EVENT_CATEGORY = re.compile(
    r'ppv|pay[\s-]*per[\s-]*view|\bevents?\b|\bteams?\b|game\s*pass|league\s*pass'
    r'|center\s*ice|sunday\s*ticket|extra\s*innings|espn\s*(\+|plus)', re.IGNORECASE)


@lru_cache(maxsize=4096)
def named_event_category(category: Optional[str]) -> bool:
    """What the name alone says: one input to is_event_category(), which everything else asks."""
    return bool(category) and EVENT_CATEGORY.search(category) is not None


#: {category name: answer} for the categories where something other than the name decides: a
#: person's answer, or the guide's. app/event_categories.py reads it from its table and puts a
#: whole new dict here, never a change to this one, since every connection reads it as it queries.
_answers = {}


def set_answers(answers: dict) -> None:
    global _answers
    _answers = answers


def is_event_category(category: Optional[str]) -> bool:
    """Whether a category holds PPV, event or team channels: a person's answer, else its name,
    else its channels' guides. Also a SQL function of this name on every connection (db_utils), so
    a query and Python can never answer it two ways. Asks nothing of the database."""
    said = _answers.get(category)
    return said if said is not None else named_event_category(category)


#: How far back a category's record reads, so a category a provider fixes or lets die moves
#: within a month.
RECORD_DAYS = 30
#: How many counted checks a category needs on a provider before its record ranks anything.
RECORD_MIN_CHECKS = 8
#: The best a record can rank a channel: under one with a score of its own in the 90s.
RECORD_CAP = 90
#: How long a read of the records is used again. One page or pick ranks hundreds of channels.
RECORD_KEEP_SECONDS = 60


@dataclass(frozen=True)
class CategoryRecord:
    """How a category's counted checks went on one provider in the last RECORD_DAYS."""
    passed: int
    checks: int

    @property
    def rank(self) -> int:
        """The share that passed, 0 to RECORD_CAP."""
        return min(RECORD_CAP, int(round(100 * self.passed / self.checks)))


#: {engine: (when read, {(account id, category name): CategoryRecord})}. By engine, so two apps
#: in one process never read each other's.
_records_kept = weakref.WeakKeyDictionary()


def forget_records() -> None:
    """Read the records again at the next ask."""
    _records_kept.clear()


def _read_records() -> dict:
    """{(account id, category name): CategoryRecord} for every category with enough checks, each
    account of a provider carrying the provider's. An account with no provider is its own.

    A check about the account (SCOPE_ACCOUNT: a refused login, a refused connection) says nothing
    about the category and is not read. One that could be either's (SCOPE_UNCONFIRMED: an HTTP
    error, a timeout, no data) is: it is how a dead category usually fails. All 59 checks of
    prod's `US | NFL Teams` are one (dev/changelog/2447). Two queries."""
    from .health_recompute import SOURCE_TEST
    since = datetime.utcnow() - timedelta(days=RECORD_DAYS)
    # By the check alone: a replaced channel's check is rolled back under its successor's id
    # (health_recompute.excluded_keys()).
    rolled_back = db.session.query(ChannelHealthExclusion.id).filter(
        ChannelHealthExclusion.source_kind == SOURCE_TEST,
        ChannelHealthExclusion.source_id == ChannelTest.id).exists()
    with db.session.no_autoflush:
        provider_of = {aid: ('provider', pid) if pid is not None else ('account', aid)
                       for aid, pid in db.session.query(Account.id, Account.provider_id)}
        rows = db.session.query(Channel.account_id, Channel.category_name, ChannelTest.status,
                                db.func.count(ChannelTest.id)).join(
            Channel, Channel.id == ChannelTest.channel_id).filter(
            ChannelTest.test_started_at >= since,
            ChannelTest.status.in_((TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)),
            ChannelTest.not_counted.is_(None),
            db.or_(ChannelTest.scope.is_(None), ChannelTest.scope.in_((SCOPE_STREAM, SCOPE_UNCONFIRMED))),
            db.func.is_event_category(Channel.category_name), ~rolled_back).group_by(
            Channel.account_id, Channel.category_name, ChannelTest.status).all()
    counts = {}
    for account_id, category, status, n in rows:
        tally = counts.setdefault((provider_of.get(account_id), category), [0, 0])
        tally[0] += n if status == TEST_STATUS_COMPLETED else 0
        tally[1] += n
    out = {}
    for (provider, category), (passed, checks) in counts.items():
        if checks >= RECORD_MIN_CHECKS:
            for account_id, its in provider_of.items():
                if its == provider:
                    out[(account_id, category)] = CategoryRecord(passed, checks)
    return out


def _records() -> dict:
    """_read_records(), read again once it is RECORD_KEEP_SECONDS old."""
    engine = db.engine
    kept = _records_kept.get(engine)
    now = time.monotonic()
    if kept is None or now - kept[0] >= RECORD_KEEP_SECONDS:
        kept = (now, _read_records())
        _records_kept[engine] = kept
    return kept[1]


def record_of(account_id, category: Optional[str]) -> Optional[CategoryRecord]:
    """The record a channel of `category` on `account_id` ranks by while it has no score of its
    own, or None: another kind of category, or too few checks. Asks nothing of the database for
    another kind of category."""
    return _records().get((account_id, category)) if is_event_category(category) else None


def record_ranks() -> dict:
    """{"<account id> <category name>": rank} for every category with a record: record_of() for a
    query that ranks channels in SQL."""
    return {f'{account_id} {category}': record.rank
            for (account_id, category), record in _records().items()}


def record_words(record: CategoryRecord) -> str:
    """What a record is, for every page and message that names it."""
    from .fmt_utils import counted
    return (f'{record.passed} of the last {counted(record.checks, "health check")} that counted for this '
            'category on this provider passed')


#: config.yaml's key for the switch, and its name on the Sports page.
SWITCH_KEY = 'sports_data.use_event_channels'
SWITCH_NAME = 'Use PPV, event and team channels'


def used_for_sports(cfg=None) -> bool:
    """Whether a game may be taken from a PPV, event or team channel."""
    from .config import load_config
    section = (cfg if cfg is not None else load_config()).get('sports_data') or {}
    return section.get('use_event_channels') is True


def set_used_for_sports(enabled: bool) -> None:
    """Save the switch, as the person's answer."""
    from .config import config_write_lock, load_for_edit, save_config, set_nested
    with config_write_lock:
        _cfg, file_cfg = load_for_edit()
        set_nested(file_cfg, SWITCH_KEY, bool(enabled))
        save_config(file_cfg)


def keep_on_at_upgrade() -> bool:
    """Migration 212's obligation: an install from before the switch keeps using these channels,
    so it is written on in config.yaml, where a new install's default is off. A new database
    never registers it. An answer already in the file stands. Re-runnable: a stop after the
    write and before the stamp finds the answer there. Returns whether it wrote."""
    from .config import config_write_lock, load_for_edit
    from .migrations import _BF_EVENT_CHANNELS_ON, finish_obligation, obligation_pending
    if not obligation_pending(_BF_EVENT_CHANNELS_ON):
        return False
    with config_write_lock:
        _cfg, file_cfg = load_for_edit()
        wrote = 'use_event_channels' not in (file_cfg.get('sports_data') or {})
        if wrote:
            set_used_for_sports(True)

    @retry_on_locked()
    def _done():
        finish_obligation(_BF_EVENT_CHANNELS_ON)
        db.session.commit()
    _done()
    if wrote:
        log.info('%s is on: this install used them before the switch existed.', SWITCH_NAME)
    return wrote


def left_off_words(n: int, one: str) -> str:
    """Why a game only these channels carry is not used, for every page and message that says it."""
    from .fmt_utils import counted
    who = (f'{counted(n, "PPV, event or team channel")} {"carries" if n == 1 else "carry"} this {one}'
           if n else f'Only PPV, event or team channels carry this {one}')
    return (f'{who}, but using those channels is switched off ({SWITCH_NAME}, under Settings on the '
            'Sports page).')


#: A broadcast network in a channel's name, never one of its cable channels (`CBS Sports Network`,
#: `FOX News`, `FOX Sports 1`), which are on in every market alike.
_STATION = re.compile(r'\b(abc|cbs|fox|nbc)\b(?!\s*(?:sports?|news|business|deportes|soccer|weather)\b)', re.IGNORECASE)


def station_network(name: Optional[str]) -> Optional[str]:
    """The broadcast network whose local station a channel's name says it is (`NFL TEAMS| CBS BEARS
    CHICAGO IL`: `CBS`), or None. Pure."""
    found = _STATION.search(name or '')
    return found.group(1).upper() if found else None


def outside_game(started_at, games: Iterable[Tuple[int, object, object]]) -> Optional[int]:
    """The id of the game a test at `started_at` was outside of, from (event id, start, gone_since)
    tuples: the next one within GAME_REACH, else the last one within it. None when the test ran
    during any of them, and when there is none. A match the matcher had stopped finding by then
    was not listed: before the test for a game still ahead of it, before the start for one that
    had started, since a guide drops a listing once it is over. Pure."""
    ahead, past = [], []
    for event_id, start_at, gone_since in games:
        if start_at is None or abs(start_at - started_at) > GAME_REACH:
            continue
        if gone_since is not None and gone_since <= min(started_at, start_at):
            continue
        if start_at <= started_at < start_at + GAME_LENGTH:
            return None
        (ahead if start_at > started_at else past).append((start_at, event_id))
    if ahead:
        return min(ahead)[1]
    return max(past)[1] if past else None


def _games_q(provider_channel_ids, event_ids):
    """(provider channel id, event id, start, gone_since) for the games listed on these streams,
    and (None, event id, start, None) for the games named by id. A local station named for a team
    has no game time: it is on all day, so its checks count whenever they run. Two queries at most."""
    rows = []
    pcs = sorted({p for p in provider_channel_ids if p is not None})
    for chunk in chunked(pcs, 500):
        rows += [(pc, eid, start, gone) for pc, eid, start, gone, kind, name in db.session.query(
            SportsMatch.provider_channel_id, SportsEvent.id, SportsEvent.start_at, SportsMatch.gone_since,
            SportsMatch.kind, SportsMatch.program_title).join(
            SportsEvent, SportsEvent.id == SportsMatch.event_id).filter(
            SportsMatch.provider_channel_id.in_(chunk), SportsMatch.rejected_at.is_(None))
            if kind != SPORTS_MATCH_KIND_TEAM_CHANNEL or station_network(name) is None]
    ids = sorted({e for e in event_ids if e is not None})
    for chunk in chunked(ids, 500):
        rows += [(None, eid, start, None) for eid, start in db.session.query(
            SportsEvent.id, SportsEvent.start_at).filter(SportsEvent.id.in_(chunk))]
    return rows


def _game_for(test, provider_channel_id, rows) -> Optional[int]:
    games = [(eid, start, gone) for pc, eid, start, gone in rows
             if (pc is not None and pc == provider_channel_id)
             or (pc is None and eid == test.game_check_event_id)]
    return outside_game(test.test_started_at, games)


def _may_be_left_out(status, outcome: str) -> bool:
    """A test that finished and is not about the account."""
    return (status in (TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)
            and outcome not in OUT_ACCOUNT_LEVEL)


def game_outside(test, channel, outcome: str) -> Optional[int]:
    """The id of the game `test` was outside of when it is one to keep out of the score (the
    module docstring's conditions), else None. Asks nothing of the database unless the first
    two hold."""
    if (test is None or channel is None or not _may_be_left_out(test.status, outcome)
            or not is_event_category(channel.category_name)):
        return None
    rows = _games_q([channel.provider_channel_id], [test.game_check_event_id])
    return _game_for(test, channel.provider_channel_id, rows)


def before_game(event, now: datetime) -> bool:
    """Whether a check of a PPV, event or team channel now runs before `event` starts, so it cannot
    count. By the start outside_game() reads; a game with none is not waited for."""
    return event is not None and event.start_at is not None and now < event.start_at


def passed_before_start(rec) -> frozenset:
    """The streams (duplicate_streams.row_key()) of the PPV, event and team channels that passed
    `rec`'s own check in its last pass before its start, outside the game's time. It puts them
    ahead in the order this recording starts on and moves along, and nothing else reads it: the
    check is not in the score (dev/changelog/2445: 90% of such passes held once the game was on).
    One query, and a second when there is one."""
    from .duplicate_streams import row_key
    from .game_check import last_pass_from
    from .test_lookup import no_picture
    if rec is None or rec.id is None or rec.start_time is None:
        return frozenset()
    tests = ChannelTest.query.filter(
        ChannelTest.pre_check_recording_id == rec.id, ChannelTest.status == TEST_STATUS_COMPLETED,
        ChannelTest.not_counted == TEST_NOT_COUNTED_OUTSIDE_GAME,
        ChannelTest.test_started_at >= last_pass_from(rec.start_time)).all()
    ids = {t.channel_id for t in tests if not no_picture(t)}
    if not ids:
        return frozenset()
    return frozenset(row_key(c) for c in Channel.query.filter(Channel.id.in_(ids)))


def leave_out(test, event_id: int) -> None:
    """Mark `test` as kept out of the score because it ran outside game `event_id`. Mutates;
    does not commit. count_again() is the way back."""
    test.not_counted = TEST_NOT_COUNTED_OUTSIDE_GAME
    test.not_counted_event_id = event_id


def count_again(test, cfg) -> None:
    """Take leave_out()'s mark off `test`. One left out as it finished was never scored, and a replay
    reads only scored tests, so it is scored now. The game it ran outside of stays on it: the game is
    pruned a month later, and the mark could not be worked out again without it. Mutates; does not
    commit."""
    from .health_score import score_test_quality
    test.not_counted = None
    if test.quality_score is None:
        result = score_test_quality(test, cfg)
        if result is not None:
            test.quality_score = result[0]
            test.quality_breakdown = json.dumps(result[1])


def game_words(tests) -> dict:
    """{test id: "before <game>, <time>" or "after ..."} for the tests in `tests` this rule left
    out, for the badge that says why each does not count. A test whose game has since been pruned
    is left out of the dict, and the badge names no game. One query."""
    from .sports_data import event_game_name
    from .tz_utils import format_local
    marked = {t.id: t for t in tests
              if t.not_counted == TEST_NOT_COUNTED_OUTSIDE_GAME and t.not_counted_event_id}
    if not marked:
        return {}
    games = {}
    for chunk in chunked(sorted({t.not_counted_event_id for t in marked.values()}), 500):
        for event in SportsEvent.query.filter(SportsEvent.id.in_(chunk)):
            games[event.id] = (event_game_name(event), event.start_at)
    out = {}
    for tid, t in marked.items():
        if t.not_counted_event_id not in games:
            continue
        name, start = games[t.not_counted_event_id]
        if start is None:
            out[tid] = f'outside {name}'
        else:
            side = 'before' if t.test_started_at < start else 'after'
            out[tid] = f'{side} {name}, {format_local(start)}'
    return out


def checks_left_out(channel_id: int) -> int:
    """How many of a channel's checks this rule left out: what its page says when they are why it
    has no score."""
    return ChannelTest.query.filter_by(
        channel_id=channel_id, not_counted=TEST_NOT_COUNTED_OUTSIDE_GAME).count()


def backfill_outside_game(cfg) -> int:
    """Migration 211's obligation (and 194's, which it replaced, on a database that never
    discharged that one): mark the tests already on record that this rule leaves out, as far as
    the games still stored can show, and replay the score of every channel that read one. Called
    from create_app() before the scheduler starts. Re-runnable from the top: the marking skips
    what is marked, and the replay covers every channel with a marked test, so a stop between the
    two is finished by the next start. Returns how many tests it marked."""
    from .migrations import _BF_BEFORE_GAME_TESTS, _BF_OUTSIDE_GAME_TESTS, obligation_pending
    if not (obligation_pending(_BF_OUTSIDE_GAME_TESTS) or obligation_pending(_BF_BEFORE_GAME_TESTS)):
        return 0

    rows = [r for r in db.session.query(Channel.id, Channel.category_name,
                                        Channel.provider_channel_id)
            if is_event_category(r[1])]
    stream_of = {cid: pc for cid, _cat, pc in rows}

    marked = mark_outside(stream_of)
    replayed = replay_marked(cfg)
    _finish()
    log.info('Health scores: %d earlier test(s) of event or team channels outside their game\'s '
             'time no longer count; %d channel(s) recomputed.', marked, replayed)
    return marked


def mark_outside(stream_of: dict, chunk_size: int = 500) -> int:
    """Leave out every test on record that ran outside its game, on the channels of `stream_of`
    ({channel id: provider channel id}). A test that was left out once before (count_again()) goes
    by the game it kept, the others by the games still stored. Commits a chunk at a time; returns
    how many it marked."""
    @retry_on_locked()
    def _mark(chunk):
        tests = ChannelTest.query.filter(
            ChannelTest.channel_id.in_(chunk),
            ChannelTest.status.in_((TEST_STATUS_COMPLETED, TEST_STATUS_FAILED)),
            ChannelTest.not_counted.is_(None)).all()
        tests = [t for t in tests if _may_be_left_out(t.status, stored_outcome(t))]
        games = _games_q([stream_of[t.channel_id] for t in tests],
                         [t.game_check_event_id for t in tests])
        marked = 0
        for t in tests:
            event_id = t.not_counted_event_id
            if event_id is None:
                event_id = _game_for(t, stream_of[t.channel_id], games)
            if event_id is not None:
                leave_out(t, event_id)
                marked += 1
        db.session.commit()
        return marked

    return sum(_mark(chunk) for chunk in chunked(sorted(stream_of), chunk_size))


def count_all_again(channel_ids, cfg, chunk_size: int = 500) -> int:
    """mark_outside() taken back on these channels. Commits a chunk at a time; returns how many
    tests count again."""
    @retry_on_locked()
    def _unmark(chunk):
        tests = ChannelTest.query.filter(
            ChannelTest.channel_id.in_(chunk),
            ChannelTest.not_counted == TEST_NOT_COUNTED_OUTSIDE_GAME).all()
        for t in tests:
            count_again(t, cfg)
        db.session.commit()
        return len(tests)

    return sum(_unmark(chunk) for chunk in chunked(sorted(channel_ids), chunk_size))


def replay_marked(cfg) -> int:
    """replay_channels() for every channel holding a test this rule left out."""
    return replay_channels(
        {cid for (cid,) in db.session.query(ChannelTest.channel_id).filter(
            ChannelTest.not_counted == TEST_NOT_COUNTED_OUTSIDE_GAME).distinct()},
        cfg, "checks of an event or team channel outside its game's time no longer count")


def replay_channels(marked: set, cfg, reason: str, batch_size: int = 200) -> int:
    """Replay every channel whose score read a test held by one of `marked`: the channel itself,
    every other copy of its stream (which read it when it was a fact about the stream), and every
    channel that carries its history through a replacement link. `reason` is what the line on each
    channel's history says. Commits a batch at a time. A fixed handful of queries, plus one per
    replacement hop."""
    from .database import ChannelReplacement
    from .health_recompute import replay_and_note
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

    @retry_on_locked()
    def _replay(batch):
        channels = Channel.query.filter(Channel.id.in_(batch)).order_by(Channel.id).all()
        for channel in channels:
            replay_and_note(channel, cfg, reason)
        db.session.commit()
        return len(channels)

    return sum(_replay(batch) for batch in chunked(sorted(owed), batch_size))


@retry_on_locked()
def _finish():
    from .migrations import (_BF_BEFORE_GAME_TESTS, _BF_OUTSIDE_GAME_TESTS, finish_obligation,
                             obligation_pending)
    for name in (_BF_BEFORE_GAME_TESTS, _BF_OUTSIDE_GAME_TESTS):
        if obligation_pending(name):
            finish_obligation(name)
    db.session.commit()
