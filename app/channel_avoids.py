"""A person's answer that a channel stays off games, with why (dev/changelog/1889).

Three buttons say "not this channel": Remove on a game's listings (the game's dialog, its page),
Move on Watching now, and Stop using on a finished play in the IPTV output's history. All open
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
before answers were kept nor another answer's.

Avoiding a stream is never avoiding an account or a host (dev/docs/DESIGN-provider-streams.md
10): REACH_STREAM names the stream's copies, and nothing here reads or writes a block.
"""
import json
import logging
from datetime import datetime

from sqlalchemy import and_, or_, select

from . import db
from .database import (
    CHANNEL_AVOID_CHANGED, CHANNEL_HEALTH_OVERRIDE_CHANGED, CHANNEL_HIDE_OVERRIDE_CHANGED,
    Account, Channel, ChannelAvoid, ChannelEvent, SportsEvent, SportsFollow, SportsLeague,
    SportsMatch,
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

SOURCE_REMOVE = 'remove'
SOURCE_MOVE = 'move'
SOURCE_HISTORY = 'history'  # a finished play in the IPTV output's history (dev/changelog/2018)
SOURCES = (SOURCE_REMOVE, SOURCE_MOVE, SOURCE_HISTORY)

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
    section say it: "a move from Watching now", "a past play on IPTV Output" (dev/changelog/2018),
    or a game's listings (named when `game_name` is given)."""
    if source == SOURCE_MOVE:
        return 'a move from Watching now'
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

def _reach_ids(answers) -> dict:
    """{answer id: set of channel ids} for these answers: the row each was set on, and for a
    stream answer every copy of its stream as the stored fold has it now. Two queries at most per
    900 answers, whatever the copies."""
    out = {a.id: {a.channel_id} for a in answers}
    stream = [a for a in answers if a.reach == REACH_STREAM]
    if not stream:
        return out
    cluster_of = {}
    for chunk in chunked(sorted({a.channel_id for a in stream}), 900):
        cluster_of.update(db.session.execute(
            select(Channel.id, Channel.duplicate_cluster_id)
            .where(Channel.id.in_(chunk), Channel.duplicate_cluster_id.isnot(None))).all())
    members = {}
    for chunk in chunked(sorted(set(cluster_of.values())), 900):
        for cid, cluster in db.session.execute(
                select(Channel.id, Channel.duplicate_cluster_id)
                .where(Channel.duplicate_cluster_id.in_(chunk))).all():
            members.setdefault(cluster, set()).add(cid)
    for a in stream:
        cluster = cluster_of.get(a.channel_id)
        if cluster is not None:
            out[a.id] |= members.get(cluster, set())
    return out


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


def _mark(answers, now: datetime) -> int:
    """Reject every listing these answers cover that nothing has rejected yet, naming the answer.
    A listing already rejected (a person's own Wrong match, or another answer's) is left as it
    is, so each Undo takes back only what its own answer did. Returns how many were marked."""
    reach = _reach_ids(answers)
    marked = 0
    for a in answers:
        ids = sorted(reach[a.id])
        for chunk in chunked(ids, 900):
            q = SportsMatch.query.filter(SportsMatch.channel_id.in_(chunk), SportsMatch.rejected_at.is_(None))
            cond = _events_filter(a)
            if cond is not None:
                q = q.filter(cond)
            marked += q.update({SportsMatch.rejected_at: now, SportsMatch.avoid_id: a.id},
                               synchronize_session=False)
    return marked


def covered(event_ids) -> dict:
    """{event id: {channel id: answer id}}: every row a standing answer keeps off each of these
    games, for the matcher, which reads it once per run. A row two answers cover names the older.
    A query for the games, one for the answers, and the copies' reads; no per-row I/O."""
    ids = sorted({i for i in event_ids if i is not None})
    if not ids:
        return {}
    answers = ChannelAvoid.query.order_by(ChannelAvoid.id).all()
    if not answers:
        return {}
    games = []
    for chunk in chunked(ids, 900):
        games += db.session.execute(
            select(SportsEvent.id, SportsEvent.league_id, SportsLeague.sport)
            .outerjoin(SportsLeague, SportsLeague.id == SportsEvent.league_id)
            .where(SportsEvent.id.in_(chunk))).all()
    reach = _reach_ids(answers)
    out = {}
    for event_id, league_id, sport in games:
        rows = {}
        for a in answers:
            if a.scope == AVOID_GAME:
                hit = a.event_id == event_id
            elif a.scope == AVOID_LEAGUE:
                hit = a.league_id == league_id
            elif a.scope == AVOID_SPORT:
                hit = sport is not None and a.sport == sport
            elif a.scope == AVOID_ALL:
                hit = True
            else:
                raise ValueError(f'Unknown avoid scope "{a.scope}"')
            if hit:
                for cid in reach[a.id]:
                    rows.setdefault(cid, a.id)
        if rows:
            out[event_id] = rows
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
    _release([a.id])
    _event(a, 'undone', now, _label(a, *_names([a])))
    db.session.delete(a)
    return a


def _forget(answers) -> int:
    """Delete these answers and put back what they rejected, with no event: their channel, game or
    league is going. Returns how many answers went."""
    answers = list(answers)
    if not answers:
        return 0
    _release([a.id for a in answers])
    for chunk in chunked(sorted(a.id for a in answers), 900):
        ChannelAvoid.query.filter(ChannelAvoid.id.in_(chunk)).delete(synchronize_session=False)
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
        cluster_of = dict(db.session.query(Channel.id, Channel.duplicate_cluster_id).filter(
            Channel.id.in_(sorted({a.channel_id for a in stream})), Channel.duplicate_cluster_id.isnot(None)))
        for cluster in sorted(set(cluster_of.values())):
            left = [i for (i,) in db.session.query(Channel.id).filter(Channel.duplicate_cluster_id == cluster)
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
    return _forget([a for a in found if a.channel_id in gone])


def forget_events(event_ids) -> int:
    """The game answers of these games, when they are pruned or their league deleted: a game's id
    can be handed to the next game stored, which must not inherit them."""
    ids = sorted({i for i in event_ids if i is not None})
    found = []
    for chunk in chunked(ids, 900):
        found += ChannelAvoid.query.filter(ChannelAvoid.scope == AVOID_GAME, ChannelAvoid.event_id.in_(chunk)).all()
    return _forget(found)


def forget_league(league_id: int) -> int:
    """A deleted league's answers, and those of its games."""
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


def _rows_for(channel_ids, reach: str, skip=()) -> list:
    """The rows a -100 adjustment or a hide goes on: every copy of each named row's stream for
    REACH_STREAM, the named rows alone for REACH_ONE, less `skip` (the row a play moved to)."""
    ids = {int(i) for i in channel_ids}
    if reach == REACH_STREAM:
        clusters = {c for (c,) in db.session.query(Channel.duplicate_cluster_id)
                    .filter(Channel.id.in_(sorted(ids)), Channel.duplicate_cluster_id.isnot(None))}
        if clusters:
            ids |= {i for (i,) in db.session.query(Channel.id).filter(Channel.duplicate_cluster_id.in_(sorted(clusters)))}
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
    if source != SOURCE_MOVE and choice == KEEP_PLAY:
        raise AvoidRefused('Just this play is for a move from Watching now.')
    if not has_game and choice in AVOID_SCOPES:
        raise AvoidRefused('This play is not of a game, so there is no game to keep it off.', 409)
    if source not in SOURCES:
        raise ValueError(f'Unknown avoid source "{source}"')
    return note


def act(choice: str, channel_ids, reach: str, reason: str, note, source: str, event=None, skip=(),
        where: str = '', now: datetime = None) -> Done:
    """Write the dialog's answer for these rows, in the caller's retry_on_locked unit (no commit):

    - KEEP_PLAY writes nothing (a move's own failed_ids keeps the play off the channel);
    - a game, league, sport or every-game scope keeps answers (keep());
    - KEEP_LAST gives each chosen row LAST_ADJUSTMENT, with why (a row already at it keeps the
      reason it had), and from Remove keeps a game
      answer too, since the person pressed Remove on this game;
    - KEEP_HIDE hides each chosen row by hand and keeps an every-game answer, which holds every
      game off a row whose hide is deferred while it is in the guide or a group.

    `event` is the game the dialog was opened on (None for a play with no game), `skip` the rows
    never touched (the one a play moved to), `where` the surface for the adjustment's note.
    Raises AvoidRefused before writing anything when the answer cannot be kept."""
    note = check(choice, reach, reason, note, source, event is not None)
    now = now or datetime.utcnow()
    done = Done()
    if choice == KEEP_PLAY:
        return done
    if event is not None:
        league = db.session.get(SportsLeague, event.league_id)
        target = {'event_id': event.id, 'league_id': event.league_id,
                  'sport': league.sport if league is not None else None}
    else:
        target = {}
    set_on = _one_per_stream(channel_ids, reach)
    if choice in AVOID_SCOPES:
        done.answers = keep(set_on, choice, reach, reason, note, source, now=now, **target)
        return done
    extra = {'cause': CAUSE, 'reason': reason, 'note': note or None, 'source': source}
    rows = _rows_for(channel_ids, reach, skip)
    if choice == KEEP_LAST:
        from .health_score import set_manual_adjustment
        text = (f'Try it last everywhere, from {where}: {said(reason, note)}. Set the score '
                f'adjustment back to 0 in Settings on this page to rank it normally again.')
        done.kind = KEEP_LAST
        for ch in rows:
            # One already at -100 keeps the reason it was given then (dev/changelog/1876).
            if (ch.manual_health_adjustment or 0) == LAST_ADJUSTMENT:
                continue
            if set_manual_adjustment(ch, LAST_ADJUSTMENT, text, why=f'Try it last everywhere, from {where}',
                                     extra=extra):
                done.touched.append(ch.id)
        if source == SOURCE_REMOVE:
            done.answers = keep(set_on, AVOID_GAME, reach, reason, note, source, now=now, **target)
        return done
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
        return done
    raise ValueError(f'Unknown keep choice "{choice}"')


class Kept:
    """What keep_off_channel() wrote for one channel: one of the KEPT_* outcomes, the answer kept
    (`choice`, one of KEEPS), the channel's name as it is now, how many other rows of its stream were given the adjustment or hidden
    (`copies_marked`), for KEPT_OFF what it is kept off as the dialog said it ("Every NHL game"),
    and for KEPT_HIDDEN the names of the hidden rows that stay visible while they are in the TV
    Guide or a channel group."""

    def __init__(self, choice: str, name: str, outcome: str, copies_marked: int = 0, kept_off: str = '',
                 deferred=()):
        self.choice, self.name, self.outcome = choice, name, outcome
        self.copies_marked, self.kept_off, self.deferred = copies_marked, kept_off, list(deferred)


def keep_off_channel(choice: str, channel_id: int, reach: str, reason: str, note, source: str,
                     event_id=None, where: str = '') -> Kept:
    """Keep the stop-using dialog's answer for the one channel a play was on (act()), in its own
    unit, committed: a move from Watching now saves it BEFORE it asks the play to move, so a move
    that is refused or ends the play never loses it, and a finished play in the history has no
    play to move at all (dev/changelog/2018). `event_id` is the play's game, if it had one.

    Raises AvoidRefused with nothing written when the answer cannot be kept: an unusable answer,
    the channel no longer stored (404), its game no longer stored (409), or Just this play, which
    has nothing to keep. A kept answer queues a match run, as Remove does."""
    from .db_utils import retry_on_locked
    if choice == KEEP_PLAY:
        raise AvoidRefused('Just this play is for a move from Watching now.')

    @retry_on_locked()
    def _keep_and_commit():
        ch = db.session.get(Channel, channel_id)
        if ch is None:
            raise AvoidRefused('The channel it played is no longer stored.', 404)
        event = db.session.get(SportsEvent, event_id) if event_id is not None else None
        if event_id is not None and event is None and choice in AVOID_SCOPES:
            # The play's game was pruned since: there is no game left to keep it off.
            raise AvoidRefused('Its game is no longer stored.', 409)
        done = act(choice, [channel_id], reach, reason, note, source, event=event, where=where)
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
    if choice in AVOID_SCOPES:
        return Kept(choice, name, KEPT_OFF, kept_off=label)
    if choice == KEEP_LAST:
        return Kept(choice, name, KEPT_ADJUSTED if done.touched else KEPT_ALREADY, copies_marked=marked)
    if choice == KEEP_HIDE:
        return Kept(choice, name, KEPT_HIDDEN, copies_marked=marked, deferred=done.deferred)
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
    clusters = {c.duplicate_cluster_id for c in named.values() if c.duplicate_cluster_id is not None}
    rows = dict(named)
    if clusters and not only_rows:
        for c in Channel.query.filter(Channel.duplicate_cluster_id.in_(sorted(clusters))).all():
            rows[c.id] = c
    accounts = {a.id: a for a in Account.query.filter(Account.id.in_({c.account_id for c in rows.values()})).all()}
    grouped = channels_in_any_group(sorted(rows))
    streams, order = {}, []
    for cid in ids:
        c = named.get(cid)
        if c is None:
            continue
        key = c.duplicate_cluster_id if c.duplicate_cluster_id is not None else -c.id
        if key not in streams:
            streams[key] = {'channel_id': c.id, 'name': c.name, 'copies': {}}
            order.append(key)
    for c in sorted(rows.values(), key=lambda r: r.id):
        key = c.duplicate_cluster_id if c.duplicate_cluster_id is not None else -c.id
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


def _copy_note(channel_id: int, kind: str) -> dict | None:
    """The reason the dialog wrote with this channel's latest score adjustment or hide, when the
    latest one came from it: {reason_label, note}, else None."""
    event_type = CHANNEL_HEALTH_OVERRIDE_CHANGED if kind == KEEP_LAST else CHANNEL_HIDE_OVERRIDE_CHANGED
    ev = (ChannelEvent.query.filter_by(channel_id=channel_id, event_type=event_type)
          .order_by(ChannelEvent.timestamp.desc(), ChannelEvent.id.desc()).first())
    if ev is None or not ev.extra_data:
        return None
    try:
        extra = json.loads(ev.extra_data)
    except ValueError:
        log.warning('Channel %d: event %d has extra_data that is not JSON', channel_id, ev.id)
        return None
    if extra.get('cause') != CAUSE or extra.get('reason') not in REASON_LABELS:
        return None
    return {'reason_label': REASON_LABELS[extra['reason']], 'note': extra.get('note') or ''}


def channel_card(channel, tz, h24: bool) -> dict | None:
    """The channel page's Kept off games card, or None when nothing stands: the answers set on
    this row or on another copy of its stream (one set on another copy alone is shown dimmed, as
    not this channel's), and a line each for a -100 adjustment and a hide set from the dialog. A
    fixed number of queries."""
    from .tz_utils import format_local
    copies = {channel.id: channel.account_id}
    if channel.duplicate_cluster_id is not None:
        copies.update(db.session.execute(
            select(Channel.id, Channel.account_id).where(Channel.duplicate_cluster_id == channel.duplicate_cluster_id)).all())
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
