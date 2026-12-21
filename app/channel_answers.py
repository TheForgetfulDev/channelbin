"""A person's answers about a channel, held once per provider channel.

Notes, the default recording profile, pacing, the health check switch and the channel's own
guide row (with its place in the guide) are answers about the stream, whichever account's row
they were given on (dev/docs/DESIGN-provider-lineups.md 3.2, dev/changelog/2042,
dev/changelog/2043). The manual health adjustment
and the hide override are not among them: a person can give either for one account's copy
alone, so they are answers about a carrier row.

**The provider channel's column is the authority; each carrier row holds a copy.** The copy
is what every reader that already holds a `Channel` row reads, in Python and in SQL: a health
check's target list filters on `Channel.test_enabled` in the statement that gathers it, and
`Channel.default_profile` is a joined relationship. Reading those through a join to
`provider_channels` would put that join in each of them. So the two are kept equal here
and nowhere else:

* `store()` is the one way an answer is written: the provider channel and every carrier row,
  in the caller's unit of work.
* `fold_changed()` runs inside `duplicate_streams.recompute()` after the provider channels
  are settled. A new provider channel takes the answers its rows hold (a channel that split
  off another keeps what the person said about it); two channels that merged meet by
  `merge()`; every row that came to carry a channel takes that channel's answers.
* `backfill()` is the upgrade: every provider channel takes its rows' answers by `merge()`,
  and its stream's score is replayed.

**Where rows of one stream disagree** (`merge()`): the health check switch is on when it was
on for any of them, and the channel is its own guide row when any of them was, at the place
of the first that was; for anything else the first value a person set wins, the fold's kept
copy asked first, and in a merge the channel that stays before the rows that join it. Every such case is logged and put on the channel's timeline
(`CHANNEL_ANSWERS_MERGED`) with each row's value, so nothing is overwritten in silence.
"""
import json
import logging

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import aliased

from . import db
from .database import (CHANNEL_ADDED_TO_GUIDE, CHANNEL_ANSWERS, CHANNEL_ANSWERS_MERGED,
                       CHANNEL_REMOVED_FROM_GUIDE, Account, Channel, ChannelEvent,
                       ProviderChannel)
from .db_utils import chunked, retry_on_locked

log = logging.getLogger(__name__)

#: What each answer is on a channel nobody has said anything about.
DEFAULTS = {'notes': None, 'default_profile_id': None, 'pace_realtime': None,
            'test_enabled': True, 'in_guide': False, 'guide_sort_order': 0}

#: What a person reads in the report for each answer.
LABELS = {'notes': 'Notes', 'default_profile_id': 'Default recording profile',
          'pace_realtime': 'Pacing', 'test_enabled': 'Health check switch',
          'in_guide': 'Its own TV Guide row', 'guide_sort_order': 'Its place in the TV Guide'}

#: The answers that are on when they were on for any row of the stream.
_ON_FOR_ANY = ('test_enabled', 'in_guide')

def _normal(name, value):
    """A stored value as the type the answer has: SQLite hands a boolean back as 0/1 on a row
    read without the ORM, and an empty note is no note."""
    if value is None:
        return DEFAULTS[name]
    if name in ('pace_realtime', 'test_enabled', 'in_guide'):
        return bool(value)
    if name == 'notes':
        return value if str(value).strip() else None
    return value


def answers_of(row) -> dict:
    """{answer: value} read off a Channel, a ProviderChannel or a result row. A place in the
    guide is read only off a row that is in it: the column keeps its last value when a guide
    row is taken away, and that leftover is nobody's answer."""
    out = {name: _normal(name, getattr(row, name)) for name in CHANNEL_ANSWERS}
    if not out['in_guide']:
        out['guide_sort_order'] = DEFAULTS['guide_sort_order']
    return out


def carrier_rows(channel) -> list:
    """Every Channel row of `channel`'s provider channel, itself among them, lowest id first;
    the row alone when the fold has not given it one yet. One query."""
    if channel.provider_channel_id is None:
        return [channel]
    rows = (Channel.query.filter(Channel.provider_channel_id == channel.provider_channel_id)
            .order_by(Channel.id.asc()).all())
    return rows if any(r.id == channel.id for r in rows) else [channel] + rows


def store(channel, **values) -> list:
    """Write a person's answers about `channel`'s channel: onto its provider channel and onto
    every account's row of it. THE one way any of CHANNEL_ANSWERS is written outside the
    fold's hook below. Mutates ORM rows and does NOT commit: the caller owns the
    retry_on_locked unit.

    Returns every carrier row, `channel` included. A row the fold has not reached yet is
    written alone; the recompute that gives it a provider channel carries the answer there,
    to a channel made for it or to one it joins (fold_changed())."""
    unknown = sorted(set(values) - set(CHANNEL_ANSWERS))
    if unknown:
        raise ValueError(f'not an answer about a channel: {", ".join(unknown)}')
    rows = carrier_rows(channel)
    targets = list(rows)
    if channel.provider_channel_id is not None:
        pc = db.session.get(ProviderChannel, channel.provider_channel_id)
        if pc is not None:
            targets.append(pc)
    for target in targets:
        for name, value in values.items():
            if getattr(target, name) != value:
                setattr(target, name, value)
    return rows


def store_without_row(pc: ProviderChannel, **values) -> None:
    """store() for a channel no account has a row for, asked on the provider channel's own
    page: the answer is written on the provider channel, where it is the authority, and the
    fold copies it onto the first row that comes to carry the stream (fold_changed()). A
    channel that has a row is written through store(), from one of its rows. Does NOT
    commit."""
    unknown = sorted(set(values) - set(CHANNEL_ANSWERS))
    if unknown:
        raise ValueError(f'not an answer about a channel: {", ".join(unknown)}')
    for name, value in values.items():
        if getattr(pc, name) != value:
            setattr(pc, name, value)


#: The timeline lines that are about the channel and are written on one account's row of it:
#: the row a person asked on, or the lead row for a merge. A channel's page reads them from
#: every row of its stream (stream_wide_events()), so each account's page of the channel
#: tells the same story (dev/changelog/2149).
STREAM_WIDE_EVENTS = (CHANNEL_ADDED_TO_GUIDE, CHANNEL_REMOVED_FROM_GUIDE, CHANNEL_ANSWERS_MERGED)


def stream_wide_events(channel_id: int) -> list:
    """[(ChannelEvent, the account's name)] for the STREAM_WIDE_EVENTS written on the other
    rows of this row's provider channel. One query; nothing for a row with no stream yet."""
    mine, other = aliased(Channel), aliased(Channel)
    return db.session.execute(
        select(ChannelEvent, Account.name)
        .join(other, other.id == ChannelEvent.channel_id)
        .join(mine, mine.provider_channel_id == other.provider_channel_id)
        .outerjoin(Account, Account.id == other.account_id)
        .where(mine.id == channel_id, other.id != channel_id,
               ChannelEvent.event_type.in_(STREAM_WIDE_EVENTS))).all()


def give_guide_row(channel, position, detail=None) -> bool:
    """Make `channel`'s channel its own guide row at `position` (the ordering space channels
    and groups share), whichever account's row it was asked on. THE one spelling of the
    write: the answer, the line on the channel's timeline, and the hide pass for every row
    of the stream, since a guide row keeps a channel visible when something says hide it.
    False, and nothing written, when it already is one. Does NOT commit."""
    if channel.in_guide:
        return False
    rows = store(channel, in_guide=True, guide_sort_order=position)
    db.session.add(ChannelEvent(
        channel_id=channel.id, event_type=CHANNEL_ADDED_TO_GUIDE,
        detail=detail or f'Added to guide at position {position}'))
    from . import channel_hiding
    channel_hiding.recompute([r.id for r in rows])
    return True


def take_guide_row(channel, detail=None) -> bool:
    """Take the own guide row of `channel`'s channel away, on every account's row of it: the
    inverse of give_guide_row(), with the same three parts. A guide row DEFERS a hide, so
    losing it is what lets a deferred hide take effect. False when it has none. Does NOT
    commit."""
    if not channel.in_guide:
        return False
    was = channel.guide_sort_order
    # The place goes with the row: a leftover position is nobody's answer.
    rows = store(channel, in_guide=False, guide_sort_order=DEFAULTS['guide_sort_order'])
    db.session.add(ChannelEvent(
        channel_id=channel.id, event_type=CHANNEL_REMOVED_FROM_GUIDE,
        detail=detail or f'Removed from guide (was position {was})'))
    from . import channel_hiding
    channel_hiding.recompute([r.id for r in rows])
    return True


def merge(candidates) -> tuple:
    """(answers, differing) for value dicts of one stream, the one to prefer first.

    The health check switch is on when any candidate has it on, and so is the channel's own
    guide row, whose place is the first candidate's that is one. For anything else the first
    candidate holding a value a person set wins, so a value set on only one row is the
    channel's and the preferred row wins a real disagreement. `differing` names the answers
    the candidates did not all agree on."""
    out = dict(DEFAULTS)
    for name in CHANNEL_ANSWERS:
        if name in _ON_FOR_ANY:
            out[name] = any(c[name] for c in candidates)
        elif name == 'guide_sort_order':
            out[name] = next((c[name] for c in candidates if c['in_guide']), DEFAULTS[name])
        else:
            out[name] = next((c[name] for c in candidates if c[name] != DEFAULTS[name]),
                             DEFAULTS[name])
    differing = [name for name in CHANNEL_ANSWERS
                 if any(c[name] != candidates[0][name] for c in candidates[1:])]
    return out, differing


def _set_expr(model):
    """A row of `model` holds an answer a person gave: anything but every default."""
    return or_(model.notes.isnot(None), model.default_profile_id.isnot(None),
               model.pace_realtime.isnot(None), model.test_enabled.is_(False),
               model.in_guide.is_(True))  # guide-flag-read-ok: a row holding the answer "its own guide row", for the merge


def _words(name, value, profiles) -> str:
    """One answer's value as a person reads it on the timeline."""
    if name == 'test_enabled':
        return 'on' if value else 'off'
    if name == 'in_guide':
        return 'yes' if value else 'no'
    if name == 'guide_sort_order':
        return f'position {value}' if value else 'none'
    if name == 'pace_realtime':
        return 'follows Settings' if value is None else ('on' if value else 'off')
    if name == 'default_profile_id':
        if value is None:
            return 'none'
        return f'"{profiles[value]}"' if value in profiles else 'a profile that was deleted'
    return 'none' if value is None else f'"{value}"'


def _report(pc_id, lead_id, chosen, differing, sources) -> None:
    """Log one merge and put it on the channel's timeline. `sources` is [(label, answers)],
    one per row or channel whose values met."""
    from .database import RecordingProfile
    profile_ids = {answers['default_profile_id'] for _label, answers in sources} - {None}
    profiles = (dict(db.session.query(RecordingProfile.id, RecordingProfile.name).filter(
        RecordingProfile.id.in_(sorted(profile_ids)))) if profile_ids else {})
    parts = []
    for name in differing:
        said = '; '.join(f'{label} had {_words(name, answers[name], profiles)}'
                         for label, answers in sources)
        parts.append(f'{LABELS[name]} is now {_words(name, chosen[name], profiles)} ({said})')
    detail = ('This channel\'s rows on different accounts held different settings, and it '
              'keeps one of each. ' + '. '.join(parts) + '.')
    log.info('Provider channel #%s: answers that differed between its rows were merged - %s',
             pc_id, '. '.join(parts))
    if lead_id is not None:
        db.session.add(ChannelEvent(
            channel_id=lead_id, event_type=CHANNEL_ANSWERS_MERGED, detail=detail,
            extra_data=json.dumps({
                'provider_channel_id': pc_id, 'kept': {n: chosen[n] for n in differing},
                'sources': [{'from': label, **{n: answers[n] for n in differing}}
                            for label, answers in sources]})))


def _adopt(pc_rows: dict, with_stored=frozenset(), only_if_set=None) -> int:
    """Give each provider channel of `pc_rows` ({provider channel id: its rows whose values
    count}) the answers those rows hold, by merge(). Returns how many had values that
    disagreed.

    One in `with_stored` already has answers of its own, and those are asked first: in a
    merge the channel that stays is the preferred one, as the fold's kept copy is among the
    rows of a new channel. `only_if_set` ({provider channel id: row ids}) names rows that
    count only when they hold an answer a person gave: a row a sync just inserted that joins
    a channel says nothing by holding the defaults, where a row that came by a merge does.
    A channel with nothing set anywhere is not read past the first query."""
    only_if_set = only_if_set or {}
    row_pc = {cid: pc_id for pc_id, cids in pc_rows.items() for cid in cids}
    row_pc.update({cid: pc_id for pc_id, cids in only_if_set.items() for cid in cids})
    # Which rows hold anything a person set, by id alone: on a sync that is every new row
    # of an account and almost never one of them, so nothing else is read until one does.
    set_rows = []
    for chunk in chunked(sorted(row_pc), 900):
        set_rows.extend(db.session.execute(
            select(Channel.id, Channel.provider_channel_id)
            .where(Channel.id.in_(chunk), _set_expr(Channel))).scalars())
    held = {}
    cols = [Channel.id, Channel.is_duplicate_loser, Channel.name, Account.name.label('account'),
            *[getattr(Channel, n) for n in CHANNEL_ANSWERS]]
    for chunk in chunked(set_rows, 900):
        for row in db.session.execute(
                select(*cols).outerjoin(Account, Account.id == Channel.account_id)
                .where(Channel.id.in_(chunk))):
            held.setdefault(row_pc[row.id], []).append(row)
    # A channel that stays with an answer of its own meets rows that came by a merge even
    # when every one of them holds the defaults: its switch was on for those.
    stored_set = set()
    for chunk in chunked(sorted(p for p in with_stored if pc_rows.get(p)), 900):
        stored_set.update(db.session.execute(
            select(ProviderChannel.id).where(ProviderChannel.id.in_(chunk),
                                             _set_expr(ProviderChannel))).scalars())
    reported = 0
    for pc_id in sorted(set(held) | stored_set):
        pc = db.session.get(ProviderChannel, pc_id)
        if pc is None:
            continue
        rows = sorted(held.get(pc_id, ()), key=lambda r: (bool(r.is_duplicate_loser), r.id))
        sources = [(f'"{r.name}" on {r.account or "a deleted account"}', answers_of(r))
                   for r in rows]
        set_ids = {r.id for r in rows}
        if any(cid not in set_ids for cid in pc_rows.get(pc_id, ())):
            # A row left out by the query holds every default.
            sources.append(('its other rows', dict(DEFAULTS)))
        if pc_id in with_stored:
            sources.insert(0, ('the channel they joined', answers_of(pc)))
        chosen, differing = merge([answers for _label, answers in sources])
        for name, value in chosen.items():
            if _normal(name, getattr(pc, name)) != value:
                setattr(pc, name, value)
        if differing:
            reported += 1
            lead = pc.lead_channel_id or (rows[0].id if rows else None)
            _report(pc_id, lead, chosen, differing, sources)
    db.session.flush()
    return reported


def _copy_to_rows(pc_ids) -> int:
    """Make every carrier row of these provider channels hold its channel's answers. Returns
    how many rows changed.

    A row whose guide flag moved is protected from hiding, or no longer is, so the hide pass
    is asked about those rows here (channel_hiding.recompute(), which mutates and does not
    commit, like this)."""
    pc = ProviderChannel
    differs = or_(*[getattr(Channel, n).is_distinct_from(getattr(pc, n))
                    for n in CHANNEL_ANSWERS])
    table = Channel.__table__
    stale, guide_moved = [], []
    for chunk in chunked(sorted(pc_ids), 900):
        for cid, moved in db.session.execute(
                select(Channel.id, Channel.in_guide.is_distinct_from(pc.in_guide))
                .join(pc, pc.id == Channel.provider_channel_id)
                .where(pc.id.in_(chunk), differs)):
            stale.append(cid)
            if moved:
                guide_moved.append(cid)
    values = {n: select(getattr(pc, n)).where(pc.id == table.c.provider_channel_id)
              .scalar_subquery() for n in CHANNEL_ANSWERS}
    # updated_at is kept: this is the channel's answer arriving, not a change to the row.
    values['updated_at'] = table.c.updated_at
    for chunk in chunked(stale, 900):
        db.session.execute(update(table).where(table.c.id.in_(chunk)).values(values),
                           execution_options={'synchronize_session': False})
    if stale:
        # The rows were written under the session: one it holds would go on showing the
        # answer its old channel had.
        written = set(stale)
        for obj in list(db.session.identity_map.values()):
            if isinstance(obj, Channel) and obj.id in written:
                db.session.expire(obj, list(CHANNEL_ANSWERS))
    if guide_moved:
        from . import channel_hiding
        channel_hiding.recompute(guide_moved)
    return len(stale)


def fold_changed(stats: dict) -> int:
    """Carry the answers across what provider_channels.assign() just did (`stats`, its
    return). Called by duplicate_streams.recompute() in its transaction and by nothing else.
    Does not commit. Returns how many rows took a channel's answers.

    * A provider channel made now takes the answers of the rows it was made for: none for
      rows a sync just inserted, the old channel's for rows that split off it.
    * A channel another was merged into meets the answers the incoming rows hold, the
      defaults included: a switch that was on for the rows that joined stays on.
    * A row that named no channel yet (a sync inserted it a moment ago) and already holds
      an answer brings it to the channel it joins.
    * Every other row that came to carry a channel takes that channel's answers.

    A channel left with no row at all stops being its own guide row in the fold's own
    write (provider_channels._write_facts())."""
    moved = stats.get('moved_rows') or {}
    if not moved or not _ready():
        return 0
    created = set(stats.get('created_ids') or ())
    merges = stats.get('merges') or {}
    incoming, late, targets = {}, {}, set()
    for cid, (old, new) in moved.items():
        targets.add(new)
        if new in created or (old is not None and merges.get(old) == new):
            incoming.setdefault(new, []).append(cid)
        elif old is None:
            late.setdefault(new, []).append(cid)
    if incoming or late:
        _adopt(incoming, with_stored={p for p in set(incoming) | set(late) if p not in created},
               only_if_set=late)
    return _copy_to_rows(targets)


def _ready() -> bool:
    """Whether the upgrade's backfills have run. While one has not, an answer is still only
    on the rows, and copying a provider channel's empty columns over them would lose it."""
    from .migrations import _BF_CHANNEL_ANSWERS, _BF_GUIDE_ROWS, obligation_pending
    return not (obligation_pending(_BF_CHANNEL_ANSWERS) or obligation_pending(_BF_GUIDE_ROWS))


def backfill(cfg) -> None:
    """Discharge migration 181's obligation and migration 182's: every provider channel
    takes the answers its carrier rows hold (182 added its own guide row to them) and, for
    181, its stream's score. Run from create_app() after the fold's own backfill. Gated on
    the ledger; every part derives its answer from the rows and the stored observations, so
    a run that stopped partway, or the answers read a second time for 182 on a database
    that had already discharged 181, is repeated from the top with the same result."""
    from sqlalchemy import text
    from .migrations import (_BF_CHANNEL_ANSWERS, _BF_GUIDE_ROWS, _utc_stamp,
                             finish_obligation, obligation_pending)
    scores_owed = obligation_pending(_BF_CHANNEL_ANSWERS)
    if not scores_owed and not obligation_pending(_BF_GUIDE_ROWS):
        return
    # "Started" is recorded before the first write, so a run that stopped partway is named
    # when it is repeated and never inferred from what it left behind (dev/changelog/686).
    attempt = f'{_BF_CHANNEL_ANSWERS}.attempt'
    if obligation_pending(attempt):
        log.warning('Backfill: an earlier start began giving provider channels their rows\' '
                    'answers and their streams\' scores and did not finish. Doing all of it '
                    'again now; every part is worked out from the rows and the stored '
                    'observations, so nothing is counted twice.')

    @retry_on_locked()
    def _note_attempt_and_commit():
        db.session.execute(
            text('INSERT OR IGNORE INTO migration_backfills (name, registered_at) '
                 'VALUES (:n, :t)'), {'n': attempt, 't': _utc_stamp()})
        db.session.commit()

    _note_attempt_and_commit()

    @retry_on_locked()
    def _answers_and_commit():
        # A row that is not a guide row keeps no place in the guide: the column used to
        # hold its last one after a removal, which would read as a copy that differs from
        # its channel's. updated_at is kept, as in _copy_to_rows().
        table = Channel.__table__
        db.session.execute(
            update(table).where(table.c.in_guide.is_(False),  # guide-flag-read-ok: rows with no guide row of their own, whose leftover place is cleared
                                or_(table.c.guide_sort_order.is_(None),
                                    table.c.guide_sort_order != 0))
            .values(guide_sort_order=0, updated_at=table.c.updated_at),
            execution_options={'synchronize_session': False})
        named = {}
        for cid, pc_id in db.session.execute(
                select(Channel.id, Channel.provider_channel_id)
                .where(Channel.provider_channel_id.isnot(None), _set_expr(Channel))):
            named.setdefault(pc_id, [])
        for chunk in chunked(sorted(named), 900):
            for cid, pc_id in db.session.execute(
                    select(Channel.id, Channel.provider_channel_id)
                    .where(Channel.provider_channel_id.in_(chunk))):
                named[pc_id].append(cid)
        reported = _adopt(named)
        _copy_to_rows(named)
        # The fold no longer ranks a guide row above its stream's other rows
        # (dev/changelog/2043), so the copy kept is re-decided for the guide's channels.
        from . import duplicate_streams
        guide_rows = db.session.execute(
            select(Channel.id).where(Channel.in_guide.is_(True))).scalars().all()  # guide-flag-read-ok: the rows whose stream's kept copy the removed guide rung may have decided
        duplicate_streams.rerank(guide_rows, cfg)
        db.session.commit()
        return len(named), reported

    channels, reported = _answers_and_commit()
    scored = 0
    if scores_owed:
        from .health_recompute import backfill_stream_scores
        scored = backfill_stream_scores(cfg)

    @retry_on_locked()
    def _finish_and_commit():
        finish_obligation(_BF_CHANNEL_ANSWERS)
        finish_obligation(_BF_GUIDE_ROWS)
        finish_obligation(attempt)
        db.session.commit()

    _finish_and_commit()
    log.info('Backfill: %d channel(s) hold an answer a person gave (%d had rows on different '
             'accounts that disagreed, each named on its timeline); %d stream score(s) '
             'computed', channels, reported, scored)


def disagreeing_expr():
    """Carrier rows whose copy of an answer is not their provider channel's, as a WHERE over
    Channel joined to ProviderChannel: the invariant this module keeps, for a test or a
    diagnostic to count. Never empty-handed in normal running means a writer bypassed
    store()."""
    return and_(Channel.provider_channel_id == ProviderChannel.id,
                or_(*[getattr(Channel, n).is_distinct_from(getattr(ProviderChannel, n))
                      for n in CHANNEL_ANSWERS]))
