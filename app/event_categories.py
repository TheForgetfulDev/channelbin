"""Which categories hold PPV, event or team channels when the name alone does not say.

event_channels.is_event_category() is the one question everything asks, in Python and in SQL. Its
answer is, in order (DESIGN-sports-data.md 20.2):
  1. what a person said of the category, either way,
  2. its name (event_channels.EVENT_CATEGORY),
  3. its guide: more than half of its channels carry an event marker, a listing such as
     `Next Game`, `No event` or `Tonight @ 7:00 PM` (EVENT_MARKER).
This module owns 1 and 3: the event_categories table, the count over the guide, and the copy of
both that is_event_category() reads from memory (reload(), after every write).

A category that starts or stops being one of these changes which checks on record count
(event_channels.py's rule), so its checks are marked or unmarked and the scores that read them
replayed: settle(), in run()'s background job. The change itself is what is recorded as owed
(`changes` against `settled_changes`), never worked out from the answer before and after: a check
that finishes while an answer is in force is marked by it, so an answer given and taken back
leaves work too. A restart half way is finished by the next run, and every part of it can be done
twice.
"""
from __future__ import annotations

import logging
import re
import threading
from collections import Counter, defaultdict

from . import admission, db, event_channels
from .database import Channel, ChannelTest, EPGEntry, EventCategory
from .db_utils import retry_on_locked
from .epg_sources import take_write_lock
from .fmt_utils import counted

log = logging.getLogger(__name__)

#: A listing that says its channel is waiting for an event. Measured on prod's guide: 91% of the
#: channels carrying one were in categories the name already catches (dev/changelog/2445).
EVENT_MARKER = re.compile(r'^\s*(tonight|today)\s*@|\bnext game\b|\bgame has ended\b|\bno event\b', re.I)
#: The same, as the LIKEs that pick the few titles worth reading out of the whole guide. Each lets
#: through everything EVENT_MARKER does.
_MARKER_LIKES = ('tonight%@%', 'today%@%', '%next game%', '%game has ended%', '%no event%')

#: How long a run refused by another job waits before it asks again.
RETRY_MINUTES = 5
#: How long after an answer the checks on record follow it.
ANSWER_DELAY_SECONDS = 2
#: How long after a start the first run comes.
STARTUP_DELAY_SECONDS = 180
#: Channels per write while the app is in use, so no other writer waits long.
BATCH = 25

#: What a category counts by, for the Settings table.
WHY_PERSON = 'person'
WHY_NAME = 'name'
WHY_GUIDE = 'guide'

_reload_lock = threading.Lock()


def _in_force(row) -> bool:
    """The answer a row gives, all three inputs read."""
    return row.answer if row.answer is not None else _by_itself(row.category_name, row)


def _by_itself(name: str, row) -> bool:
    """What the category is with nobody's answer: its name, else its guide."""
    return event_channels.named_event_category(name) or bool(row is not None and row.by_guide)


def _rows_to_write() -> dict:
    """{category name: row}, read inside the write transaction, so nothing changes or deletes a row
    between this read and the caller's commit."""
    take_write_lock()
    return {r.category_name: r for r in EventCategory.query.populate_existing()}


def _new_row(name: str):
    row = EventCategory(category_name=name, by_guide=False, changes=0, settled_changes=0)
    db.session.add(row)
    return row


def _put(row, **values) -> None:
    """Set `answer` or `by_guide`, and record that the checks on record are owed another look when
    that changes the answer in force."""
    before = _in_force(row)
    for name, value in values.items():
        setattr(row, name, value)
    if _in_force(row) != before:
        row.changes += 1


def reload() -> None:
    """Put what the table says where is_event_category() reads it. After every commit here."""
    with _reload_lock:
        event_channels.set_answers({r.category_name: _in_force(r) for r in EventCategory.query.all()})
    event_channels.forget_records()


def look_again(why: str) -> None:
    """Have what picks a game's channel ahead of time do it again: which channels may be used
    changed. Everything else reads the answer as it picks."""
    from .database import SportsLeague
    from .game_auto_check import forget_looks
    from .sports_match import queue_rule_checks
    # A game's automatic check is due again when a match is new, and a channel brought back is not.
    forget_looks()
    queue_rule_checks([i for (i,) in db.session.query(SportsLeague.id)], why)


# ---------------------------------------------------------------------------
# A person's answer
# ---------------------------------------------------------------------------

def _visible_counts() -> dict:
    """{category name: {account id: channels}} over the channels not hidden. One query."""
    out = defaultdict(dict)
    for name, account_id, n in db.session.query(
            Channel.category_name, Channel.account_id, db.func.count(Channel.id)).filter(
            Channel.hidden.is_(False), Channel.category_name.isnot(None), Channel.category_name != '').group_by(
            Channel.category_name, Channel.account_id):
        out[name][account_id] = n
    return out


def answer(names, counts) -> list:
    """A person says these categories are (True), or are not (False), PPV, event or team channels, or
    takes back what they said (None, which is Put back). Where the name or the guide already says
    the same, no answer is kept and they go on deciding. Names no account has and no answer is
    kept for are left alone. Returns the names it took."""
    from .scheduler import queue_event_categories
    known = set(_visible_counts())

    @retry_on_locked()
    def _write():
        rows = _rows_to_write()
        taken = []
        for name in dict.fromkeys(names):
            row = rows.get(name)
            if row is None and name not in known:
                continue
            taken.append(name)
            said = None if counts is None or _by_itself(name, row) == counts else counts
            if row is None:
                if said is None:
                    continue
                row = _new_row(name)
            _put(row, answer=said)
        db.session.commit()
        return taken

    taken = _write()
    if taken:
        reload()
        log.info('PPV, event and team categories: %s %s.', ', '.join(f'"{n}"' for n in taken),
                 {True: 'now count', False: 'no longer count',
                  None: 'go by their name and guide again'}[counts])
        look_again('which categories are PPV, event or team channels was changed')
        queue_event_categories(ANSWER_DELAY_SECONDS, 'a category was added or removed')
    return taken


def listing() -> dict:
    """Every category on the accounts and every one a person answered for, for the Settings table:
    {categories: [{name, channels, accounts, counts, why, removed}], accounts: {id: {...}}}. `why`
    is what a counted one counts by; `removed` is a person's no. Four queries at most."""
    from .database import Account, Provider
    counts = _visible_counts()
    rows = {r.category_name: r for r in EventCategory.query.all()}
    out = []
    for name in set(counts) | {n for n, r in rows.items() if r.answer is not None}:
        row = rows.get(name)
        by_account = counts.get(name, {})
        is_one = _in_force(row) if row is not None else event_channels.named_event_category(name)
        why = None
        if is_one:
            why = (WHY_PERSON if row is not None and row.answer is not None
                   else WHY_NAME if event_channels.named_event_category(name) else WHY_GUIDE)
        out.append({'name': name, 'channels': sum(by_account.values()),
                    'accounts': sorted(([a, n] for a, n in by_account.items()), key=lambda an: (-an[1], an[0])),
                    'counts': is_one, 'why': why, 'removed': row is not None and row.answer is False})
    ids = {a for by_account in counts.values() for a in by_account}
    providers = dict(db.session.query(Provider.id, Provider.name))
    accounts = {a.id: {'id': a.id, 'name': a.name, 'color': a.color, 'provider': providers.get(a.provider_id)}
                for a in Account.query if a.id in ids}
    return {'categories': sorted(out, key=lambda c: c['name'].casefold()), 'accounts': accounts}


# ---------------------------------------------------------------------------
# Found by the guide
# ---------------------------------------------------------------------------

def guide_categories() -> set:
    """The categories the name test misses where more than half the channels have an event marker in
    their guide, hidden channels left out of both counts. Three queries."""
    titles = db.session.query(EPGEntry.provider_channel_id, EPGEntry.title).filter(
        db.or_(*(db.func.ltrim(EPGEntry.title).like(like) for like in _MARKER_LIKES))).distinct()
    marked = {pc for pc, title in titles if EVENT_MARKER.search(title or '')}
    total, with_marker = Counter(), Counter()
    for name, pc in db.session.query(Channel.category_name, Channel.provider_channel_id).filter(
            Channel.hidden.is_(False), Channel.category_name.isnot(None), Channel.category_name != ''):
        total[name] += 1
        with_marker[name] += pc in marked
    return {name for name, n in with_marker.items()
            if n * 2 > total[name] and not event_channels.named_event_category(name)}


def _store_guide() -> bool:
    """Store guide_categories()'s answer. Returns whether any category's changed."""
    found = guide_categories()
    # The write starts from now, not from the snapshot the reads above took.
    db.session.rollback()

    @retry_on_locked()
    def _write():
        rows = _rows_to_write()
        gained, lost = [], []
        for name in sorted(found):
            row = rows.get(name) or _new_row(name)
            if not row.by_guide:
                _put(row, by_guide=True)
                gained.append(name)
        for name, row in rows.items():
            if row.by_guide and name not in found:
                _put(row, by_guide=False)
                lost.append(name)
        db.session.commit()
        return gained, lost

    gained, lost = _write()
    for name in gained:
        log.info('Category "%s" is event channels by its guide: more than half its channels list an event '
                 'marker.', name)
    for name in lost:
        log.info('Category "%s" is no longer event channels by its guide: no more than half its channels '
                 'list an event marker.', name)
    return bool(gained or lost)


# ---------------------------------------------------------------------------
# The checks on record follow the answer
# ---------------------------------------------------------------------------

def owed() -> list:
    """[(category name, the answer in force, its `changes`)] for each whose answer changed since its
    checks on record were last marked by it."""
    return [(r.category_name, _in_force(r), r.changes) for r in EventCategory.query.filter(
        EventCategory.changes != EventCategory.settled_changes).order_by(EventCategory.id)]


def settle(cfg) -> int:
    """Mark or unmark the checks on record of every category in owed(), replay the scores that read
    them, then record it as done. Returns how many channels were replayed."""
    replayed = 0
    for name, is_one, changes in owed():
        stream_of = dict(db.session.query(Channel.id, Channel.provider_channel_id).filter(
            Channel.category_name == name))
        db.session.rollback()
        moved = (event_channels.mark_outside(stream_of, BATCH) if is_one
                 else event_channels.count_all_again(stream_of, cfg, BATCH))
        # By the game each such check keeps, and not by what was marked just now: a run cut short
        # after the marks and before the scores finds the same channels.
        touched = {cid for (cid,) in db.session.query(ChannelTest.channel_id).join(
            Channel, Channel.id == ChannelTest.channel_id).filter(
            Channel.category_name == name, ChannelTest.not_counted_event_id.isnot(None)).distinct()}
        reason = (f'the category "{name}" now counts as PPV, event or team channels, so checks outside a '
                  "game's time do not count" if is_one else
                  f'the category "{name}" no longer counts as PPV, event or team channels, so checks '
                  "outside a game's time count again")
        n = event_channels.replay_channels(touched, cfg, reason, BATCH)
        replayed += n
        _settled(name, changes)
        event_channels.forget_records()
        log.info('Category "%s": %s %s, %s recomputed.', name, counted(moved, 'health check'),
                 'left out of the score' if is_one else 'counted again', counted(n, 'channel'))
    return replayed


@retry_on_locked()
def _settled(name: str, changes: int) -> None:
    """Record that the checks follow the answer as of its change number `changes`. One changed
    meanwhile has a higher number, so it is still owed."""
    row = _rows_to_write().get(name)
    if row is not None:
        row.settled_changes = changes
    db.session.commit()


@retry_on_locked()
def _clear_done() -> None:
    """Delete the rows that say nothing the name does not."""
    for row in _rows_to_write().values():
        if row.answer is None and not row.by_guide and row.changes == row.settled_changes:
            db.session.delete(row)
    db.session.commit()


def run() -> str:
    """One run: count the guides, then have the checks on record follow every changed answer. Takes
    a ticket; a refusal queues the next try. Returns a note for the log."""
    from .config import load_config
    from .scheduler import queue_event_categories
    ticket = admission.try_start(admission.KIND_EVENT_CATEGORIES, 'event categories')
    if not ticket.granted:
        queue_event_categories(RETRY_MINUTES * 60, 'its last run was refused')
        note = f'Event categories check waiting: {ticket.reason}. Tries again in {RETRY_MINUTES} minutes.'
        log.info(note)
        return note
    try:
        if _store_guide():
            reload()
            look_again('a category was found to be event channels by its guide, or no longer is')
        replayed = settle(load_config())
        _clear_done()
        reload()
        note = f'Event categories check: {counted(replayed, "channel score")} recomputed.'
        log.info(note)
        return note
    finally:
        admission.release(ticket)


def queue_at_startup(app) -> None:
    """The first run after a start: an upgraded install has never counted its guides, and a stop
    half way through an answer's checks left them owed."""
    from .scheduler import queue_event_categories
    with app.app_context():
        waiting = [name for name, _is_one, _changes in owed()]
        db.session.rollback()
    if waiting:
        log.warning('The health checks of %s were not all marked by its new answer before the last stop. '
                    'Finishing that now.', ', '.join(f'"{n}"' for n in waiting))
    queue_event_categories(STARTUP_DELAY_SECONDS, 'ChannelBin started')
