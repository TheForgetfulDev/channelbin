"""Dynamic categories on the IPTV output: a category a saved channel search keeps filled
(dev/docs/DESIGN-output-feed.md 17, dev/changelog/1869).

A dynamic category is an `output_categories` row of origin `dynamic` with one settings row
beside it (`output_dynamic_categories`) and one row per channel its search has ever matched
(`output_dynamic_members`). The member's id is the channel's feed id in that category, so a row
is kept when its channel stops matching and deleted only with its channel or its category.

These functions, and nothing else, write the four tables:

- `make()`, `set_search()` and `set_sort()` are the owner's settings, each its own commit.
- `set_left_out()` writes the owner's answer for one channel (`left_out_at`). The refresh never
  writes that column (the participation-switch rule, .claude/rules/channel-groups.md).
- `refresh()` runs each category's search again and is the one writer of a member's `state`,
  `reason`, `state_since`, matched times and `sent`, and of the history lines. It runs under a
  KIND_OUTPUT_CATEGORIES admission ticket; a refusal is recorded on the category and queued.
  It ends no play: what it changes is what the next channel list says (17.6).
- `forget_channels()`, `forget_category()` and `carry_member()` run inside the unit that
  deletes or replaces the row a member names; `sweep_gone()` is reconcile()'s second net.
- `rename_in_searches()` follows a tag or group rename, inside the rename's own commit.

A search is stored as an auto-record rule stores its own: `SearchState.to_params(explicit=True)`,
re-parsed at every run and never string-edited (.claude/rules/search-and-rules.md), at the
channel grain, with "Show hidden channels" and "Show duplicates" always off (17.3)."""

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime
from urllib.parse import urlencode

from sqlalchemy.exc import SQLAlchemyError

from . import admission, db
from .database import (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_NO_MATCH,
                       DYNAMIC_CHANGE_UNDER, DYNAMIC_CHANGE_WAITING, DYNAMIC_IN, DYNAMIC_NO_MATCH,
                       DYNAMIC_SORTS, DYNAMIC_TRIGGER_DELETED, DYNAMIC_TRIGGER_EDIT,
                       DYNAMIC_TRIGGER_HOURLY, DYNAMIC_TRIGGERS, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING,
                       OUTPUT_CATEGORY_DYNAMIC, OUTPUT_SORT_NAME, Channel, OutputCategory,
                       OutputCategoryChange, OutputCategoryChangeRow, OutputDynamicCategory,
                       OutputDynamicMember)
from .db_utils import retry_on_locked
from .output_arrangement import Refused

log = logging.getLogger(__name__)

#: The standing options a category's search always has off, whatever the search it was made
#: from carried (17.3, 17.5, 17.9): a hidden channel has no listings to send, and a player
#: wants one copy of a stream, not one per account.
FORCED_OFF = ('showhidden', 'showdup')

#: How long a refused refresh waits before it asks again.
RETRY_SECONDS = 300

#: How many ids one IN list carries: under SQLite's oldest bound-variable limit.
_CHUNK = 900

REASON_UNLISTED = 'Your IPTV provider no longer lists it'
REASON_NO_MATCH = 'The search no longer finds it'
REASON_LEFT_OUT = 'Left out by you'
REASON_DELETED = 'Deleted from ChannelBin'
REASON_REPLACED = 'Replaced by a channel that is already in the category'

_NOT_HERE = 'That category is not on the IPTV output any more.'
_NOT_DYNAMIC = 'That category is not one a search fills.'


def _chunks(ids):
    ids = sorted(set(ids))
    for start in range(0, len(ids), _CHUNK):
        yield ids[start:start + _CHUNK]


# ── The saved search ───────────────────────────────────────────────────────────────────────

def parse_search(params_text: str):
    """A category's stored spelling as a SearchState, or SearchStateError."""
    from .auto_rules import parse_search as parse
    return parse(params_text)


def clean_search(raw_params: str) -> tuple:
    """(state, params_text) for a search a person is saving as a category. Raises Refused.

    The page-only parts are dropped, the two standing options a category never has are taken
    out, and the result is re-serialized explicit, so what is stored is the category's own and
    not whatever the defaults are when it runs."""
    from .channel_search import (DEFAULT_PAGE_SIZE, DEFAULT_SORT_BY_GRAIN, GRAIN_CHANNELS,
                                 SearchStateError)
    try:
        state = parse_search(raw_params)
    except SearchStateError as exc:
        raise Refused(f'That search cannot be read: {exc}.') from exc
    if state.grain != GRAIN_CHANNELS:
        raise Refused('A category holds channels, so it needs a Channels search. A Programs search '
                      'would change every hour as programs start and end.')
    if state.filter_for('catchange') is not None:
        raise Refused('A category cannot be made from one line of a category\'s history: the line is '
                      'deleted after 90 days and the category would empty with it. Search for the '
                      'channels by name, category or tag instead.')
    if not state.q.strip() and not any(f.values or f.ex for f in state.filters):
        raise Refused('Type something to search for or add a filter first: a category of every '
                      'channel you have is not one a player could use.')
    state = replace(state, standing=frozenset(state.standing) - set(FORCED_OFF),
                    sort=DEFAULT_SORT_BY_GRAIN[GRAIN_CHANNELS], sort_desc=False, page=1,
                    page_size=DEFAULT_PAGE_SIZE, facets=None, add_to_group=None,
                    replace_rec=None, rule=None, outcat=None)
    return state, urlencode(state.to_params(explicit=True))


def with_standing(state, show_hidden: bool = False, show_duplicates: bool = False):
    """`state` with the two forced-off options put back on: what the category's page counts the
    matches hiding and the duplicate fold left out with, and links to."""
    extra = set()
    if show_hidden:
        extra.add('showhidden')
    if show_duplicates:
        extra.add('showdup')
    return replace(state, standing=frozenset(state.standing) | extra)


# ── The owner's settings ───────────────────────────────────────────────────────────────────

def settings(category_id: int):
    """(category, its settings row) for a dynamic category. Raises Refused."""
    cat = db.session.get(OutputCategory, category_id)
    if cat is None:
        raise Refused(_NOT_HERE, 404)
    if cat.origin != OUTPUT_CATEGORY_DYNAMIC:
        raise Refused(_NOT_DYNAMIC)
    dyn = OutputDynamicCategory.query.filter_by(category_id=category_id).first()
    if dyn is None:
        raise Refused(_NOT_HERE, 404)
    return cat, dyn


def make(name, raw_params: str) -> dict:
    """Make a dynamic category from a channel search and fill it. The category, its settings
    and its one `dynamic` item are made in one unit (output_arrangement.make_category()); the
    first refresh runs right after, in the request. Raises Refused."""
    from .output_arrangement import make_category
    _state, params = clean_search(raw_params)

    def _settings_row(cat):
        db.session.add(OutputDynamicCategory(category_id=cat.id, search_params=params,
                                             sort=OUTPUT_SORT_NAME, sort_dir=1))

    made = make_category(name, origin=OUTPUT_CATEGORY_DYNAMIC, also=_settings_row)
    made['refresh'] = refresh_now(made['id'], 'made')
    return made


def set_search(category_id: int, raw_params: str) -> dict:
    """Replace a category's search and run it. Its own commit. Raises Refused."""
    _state, params = clean_search(raw_params)

    @retry_on_locked()
    def _store_and_commit():
        cat, dyn = settings(category_id)
        dyn.search_params = params
        dyn.refresh_error = None
        db.session.commit()
        return cat.name or ''

    name = _store_and_commit()
    return {'name': name, 'refresh': refresh_now(category_id, 'its search was changed')}


def set_sort(category_id: int, sort: str, direction: int = 1) -> dict:
    """Order a category's channels for every player by `sort` (DYNAMIC_SORTS), `direction` 1 or
    -1. Its own commit. Raises Refused."""
    if sort not in DYNAMIC_SORTS:
        raise Refused(f'Say how to sort its channels: one of {", ".join(DYNAMIC_SORTS)}.')
    if direction not in (1, -1):
        raise Refused('Say which way: 1 or -1.')

    @retry_on_locked()
    def _sort_and_commit():
        cat, dyn = settings(category_id)
        dyn.sort, dyn.sort_dir = sort, direction
        db.session.commit()
        return {'name': cat.name or '', 'sort': sort, 'dir': direction}

    return _sort_and_commit()


def set_left_out(member_id: int, left_out: bool) -> dict:
    """Leave one channel out of its category, or put it back: the owner's answer, which the
    refresh never writes. Its own commit, then a refresh of the category, which is what writes
    the history line. Raises Refused."""
    @retry_on_locked()
    def _set_and_commit():
        member = db.session.get(OutputDynamicMember, member_id)
        if member is None:
            raise Refused('That channel is not in the category any more.', 404)
        moved = (member.left_out_at is not None) != left_out
        if moved:
            member.left_out_at = datetime.utcnow() if left_out else None
            db.session.commit()
        else:
            db.session.rollback()
        return member.category_id, moved

    category_id, moved = _set_and_commit()
    out = {'category_id': category_id, 'left_out': left_out, 'moved': moved}
    if moved:
        out['refresh'] = refresh_now(category_id, 'put back by you' if not left_out else 'left out by you')
    return out


def rename_in_searches(dimension: str, old: str, new: str) -> int:
    """Rewrite every category whose search names `old` in `dimension` ('tag' or 'group') to
    name `new`, as auto_rules.rename_in_rules() does for rules. Mutates without committing: it
    lands in the rename's own commit. Parsed and re-serialized, never string-replaced. How many
    were rewritten."""
    from .channel_search import DimensionFilter, SearchStateError
    if old == new:
        return 0
    rewritten = 0
    for dyn in OutputDynamicCategory.query.all():
        try:
            state = parse_search(dyn.search_params)
        except SearchStateError:
            continue   # already unreadable, and its page says so
        changed, filters = False, []
        for f in state.filters:
            if f.key == dimension and (old in f.values or old in f.ex):
                f = DimensionFilter(f.key, tuple(new if v == old else v for v in f.values),
                                    tuple(new if v == old else v for v in f.ex))
                changed = True
            filters.append(f)
        if changed:
            dyn.search_params = urlencode(replace(state, filters=tuple(filters)).to_params(explicit=True))
            rewritten += 1
    return rewritten


# ── The refresh ────────────────────────────────────────────────────────────────────────────

@dataclass
class Refreshed:
    """What one category's refresh did. `error` is why its search could not be run."""
    category_id: int
    joined: int = 0
    left: int = 0
    no_longer_match: int = 0
    error: str = ''
    changes: list = field(default_factory=list, repr=False)

    @property
    def changed(self) -> bool:
        return bool(self.joined or self.left or self.no_longer_match)

    def payload(self) -> dict:
        return {'joined': self.joined, 'left': self.left, 'no_longer_match': self.no_longer_match,
                'error': self.error}


def has_any() -> bool:
    """Whether any dynamic category exists. One indexed read."""
    return db.session.query(OutputDynamicCategory.id).first() is not None


def waiting_phrase(refusal) -> str:
    """'an account sync' and the like: what a held-back refresh waits behind, named by kind and
    never by the refusal's own sentence, which carries an age that would be frozen where this is
    stored."""
    return admission.KIND_LABELS.get(refusal.blocked_by, 'other work')


def queue_refresh(trigger: str, label: str = '', delay_seconds: int = 30) -> bool:
    """Ask for one refresh of every dynamic category soon. Several asks inside the delay become
    one run. Does nothing when there is no category, or no scheduler (a test app)."""
    if not has_any():
        return False
    from .scheduler import queue_output_categories_refresh
    return queue_output_categories_refresh(trigger, label, delay_seconds=delay_seconds)


def queue_refresh_guarded(trigger: str, label: str = '') -> None:
    """queue_refresh() for a caller whose own work must not fail with it: the end of a sync, a
    guide import. A database error is logged with its traceback; the hourly run covers it."""
    try:
        queue_refresh(trigger, label)
    except SQLAlchemyError:
        db.session.rollback()
        log.warning('IPTV output: queuing the dynamic categories\' refresh after %s failed; the '
                    'hourly run covers it', label or trigger, exc_info=True)


def refresh_now(category_id: int, label: str) -> dict:
    """The owner's path: refresh one category in the request. When admission refuses, the
    category says what it waits behind and a run is queued."""
    outcome = refresh([category_id], DYNAMIC_TRIGGER_EDIT, label)
    if isinstance(outcome, admission.Refusal):
        return {'queued': True, 'waiting_for': waiting_phrase(outcome)}
    done = outcome.get(category_id)
    return {'queued': False, **(done.payload() if done is not None else {})}


def refresh(category_ids=None, trigger: str = DYNAMIC_TRIGGER_HOURLY, label: str = ''):
    """Run the search of each dynamic category in `category_ids` (every one for None) again and
    write what joined and left (17.6). Returns {category id: Refreshed}, or the admission
    Refusal when something it yields to is running: the reason is then stored on each category
    (`refresh_waiting`) and a retry is queued. Drops the kept catalog answers when anything
    changed. Must run inside an app context."""
    if trigger not in DYNAMIC_TRIGGERS:
        raise ValueError(f'unknown refresh trigger {trigger!r}')
    q = db.session.query(OutputDynamicCategory.category_id)
    if category_ids is not None:
        wanted = sorted(set(category_ids))
        if not wanted:
            return {}
        q = q.filter(OutputDynamicCategory.category_id.in_(wanted))
    ids = sorted(cid for (cid,) in q)
    db.session.rollback()
    if not ids:
        return {}
    ticket = admission.try_start(admission.KIND_OUTPUT_CATEGORIES, f'{trigger}{f": {label}" if label else ""}')
    if not ticket.granted:
        _note_waiting(ids, waiting_phrase(ticket))
        from .scheduler import queue_output_categories_refresh
        queue_output_categories_refresh(trigger, label, delay_seconds=RETRY_SECONDS)
        return ticket
    done = {}
    try:
        from .accounts import last_sync_bounds
        from .channel_search import SearchContext
        ctx = SearchContext.build()
        bounds = last_sync_bounds()
        for cid in ids:
            try:
                result = _refresh_one(cid, trigger, label, ctx, bounds)
            except SQLAlchemyError:
                db.session.rollback()
                log.exception('IPTV output: refreshing dynamic category %d failed; the next run '
                              'tries again', cid)
                continue
            if result is not None:
                done[cid] = result
    finally:
        admission.release(ticket)
    if any(r.changed for r in done.values()):
        from .output_feed import forget_answers
        forget_answers()
    for r in done.values():
        if r.error:
            log.warning('IPTV output: dynamic category %d was not refreshed: %s', r.category_id, r.error)
        elif r.changed:
            log.info('IPTV output: dynamic category %d refreshed (%s%s): %d joined, %d left, %d no '
                     'longer match', r.category_id, trigger, f', {label}' if label else '',
                     r.joined, r.left, r.no_longer_match)
    return done


def _note_waiting(category_ids, why: str) -> None:
    """Record on each category why its refresh is waiting. Its own commit."""
    @retry_on_locked()
    def _note_and_commit():
        OutputDynamicCategory.query.filter(OutputDynamicCategory.category_id.in_(list(category_ids))).update(
            {OutputDynamicCategory.refresh_waiting: why[:255]}, synchronize_session=False)
        db.session.commit()

    try:
        _note_and_commit()
    except SQLAlchemyError:
        db.session.rollback()
        log.warning('IPTV output: could not record that the dynamic categories\' refresh is waiting '
                    'for %s', why, exc_info=True)


def _sent(member) -> bool:
    """Whether a player is sent this member: in, and not left out by the owner. Every state is
    named, so one added later is decided here and not by falling through."""
    if member.state == DYNAMIC_IN:
        return member.left_out_at is None
    if member.state in (DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, DYNAMIC_NO_MATCH):
        return False
    raise ValueError(f'unknown dynamic member state {member.state!r}')


def _write_change(category_id: int, now: datetime, trigger: str, label: str, changes: list):
    """One history line and its rows, for `changes` [(kind, channel_id, name, reason)]. Mutates
    without committing."""
    counts = {kind: sum(1 for c in changes if c[0] == kind) for kind in
              (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_WAITING, DYNAMIC_CHANGE_NO_MATCH)}
    line = OutputCategoryChange(category_id=category_id, at=now, trigger=trigger,
                                trigger_label=(label or None) and label[:255],
                                joined=counts[DYNAMIC_CHANGE_JOINED], left=counts[DYNAMIC_CHANGE_LEFT],
                                new_waiting=counts[DYNAMIC_CHANGE_WAITING],
                                no_longer_match=counts[DYNAMIC_CHANGE_NO_MATCH])
    db.session.add(line)
    db.session.flush()
    for kind, channel_id, name, reason in changes:
        if kind not in (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_UNDER,
                        DYNAMIC_CHANGE_WAITING, DYNAMIC_CHANGE_NO_MATCH):
            raise ValueError(f'unknown category change kind {kind!r}')
        db.session.add(OutputCategoryChangeRow(change_id=line.id, channel_id=channel_id,
                                               name=(name or f'channel #{channel_id}')[:255],
                                               kind=kind, reason=(reason or None) and reason[:255]))
    return line


def _refresh_one(category_id: int, trigger: str, label: str, ctx, bounds: dict):
    """One category's refresh, as one retried unit: read the search's whole result, judge every
    member against it, write what changed and one history line. A run that changes nothing
    writes only when it ran. None when the category is gone."""
    from .accounts import channel_unlisted
    from .channel_search import GRAIN_CHANNELS, SearchStateError, matching_channels

    @retry_on_locked()
    def _run_and_commit():
        dyn = OutputDynamicCategory.query.filter_by(category_id=category_id).first()
        cat = db.session.get(OutputCategory, category_id)
        if dyn is None or cat is None:
            db.session.rollback()
            return None
        now = datetime.utcnow()
        out = Refreshed(category_id)
        try:
            state = parse_search(dyn.search_params)
            if state.grain != GRAIN_CHANNELS:
                raise SearchStateError('it is not a Channels search')
            found = matching_channels(state, ctx)
        except SearchStateError as exc:
            # Nothing is judged against a search that cannot be run: every channel stays where
            # it was, and the category's page says why.
            out.error = f'Its saved search cannot be run: {exc}'[:255]
            dyn.refresh_error = out.error
            dyn.refreshed_at, dyn.refresh_trigger, dyn.refresh_waiting = now, trigger, None
            db.session.commit()
            return out
        # (category_id, channel_id) is UNIQUE.
        members = {m.channel_id: m for m in OutputDynamicMember.query.filter(
            OutputDynamicMember.category_id == category_id, OutputDynamicMember.channel_id.isnot(None))}
        before = dyn.refreshed_at or now
        listed = {}
        gone_from_provider = set()
        for row in found:
            if channel_unlisted(row, bounds):
                gone_from_provider.add(row.id)
            else:
                listed[row.id] = row
        # The members the search no longer finds and that have not been written as such yet:
        # their names for the history line, and whether the provider stopped listing them.
        moving_out = [cid for cid, m in members.items()
                      if cid not in listed and (m.state != DYNAMIC_NO_MATCH or m.sent)]
        names = {cid: row.name for cid, row in listed.items() if cid in members}
        for chunk in _chunks(moving_out):
            for row in db.session.query(Channel.id, Channel.name, Channel.account_id, Channel.last_seen_at).filter(
                    Channel.id.in_(chunk)):
                names[row.id] = row.name
                if channel_unlisted(row, bounds):
                    gone_from_provider.add(row.id)
        changes = []
        for cid, row in listed.items():
            if cid in members:
                continue
            db.session.add(OutputDynamicMember(category_id=category_id, channel_id=cid, state=DYNAMIC_IN,
                                               state_since=now, first_matched_at=now,
                                               last_matched_at=now, sent=True))
            changes.append((DYNAMIC_CHANGE_JOINED, cid, row.name, None))
        for cid, member in members.items():
            if cid in listed:
                target, reason = DYNAMIC_IN, None
            else:
                target = DYNAMIC_NO_MATCH
                reason = REASON_UNLISTED if cid in gone_from_provider else REASON_NO_MATCH
            moved = member.state != target
            if moved:
                if target == DYNAMIC_NO_MATCH:
                    # The last refresh that still found it.
                    member.last_matched_at = before
                member.state, member.reason, member.state_since = target, reason, now
            sent = _sent(member)
            if sent != member.sent:
                if sent:
                    changes.append((DYNAMIC_CHANGE_JOINED, cid, names.get(cid), None))
                else:
                    why = REASON_LEFT_OUT if member.state == DYNAMIC_IN else member.reason
                    changes.append((DYNAMIC_CHANGE_LEFT, cid, names.get(cid), why))
                member.sent = sent
            elif moved and target == DYNAMIC_NO_MATCH:
                changes.append((DYNAMIC_CHANGE_NO_MATCH, cid, names.get(cid), reason))
        if changes:
            _write_change(category_id, now, trigger, label, changes)
            # A search's category whose channels changed moves its "Date changed" (16.10).
            cat.changed_at = now
        dyn.refreshed_at, dyn.refresh_trigger = now, trigger
        dyn.refresh_waiting = dyn.refresh_error = None
        db.session.commit()
        out.changes = changes
        out.joined = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_JOINED)
        out.left = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_LEFT)
        out.no_longer_match = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_NO_MATCH)
        return out

    return _run_and_commit()


# ── Serving ────────────────────────────────────────────────────────────────────────────────

def sent_filter():
    """The predicate for the members a player is sent: `_sent()` as SQL, kept beside it."""
    return db.and_(OutputDynamicMember.state == DYNAMIC_IN, OutputDynamicMember.left_out_at.is_(None))


def why_not_sent(member_id: int, fetched_at) -> str:
    """Why a tune-in to member `member_id` is refused, '' when it plays (17.10). A member a
    player is sent plays. One that left keeps playing for a login whose player has not fetched
    its channel list since (`fetched_at`, that login's last fetch, None when none is known):
    the player still lists it, and a reconnect after a stall is a new tune-in. Once the player
    has had a list without it, or when no fetch is known (after a restart), it is refused by
    name."""
    member = db.session.get(OutputDynamicMember, member_id)
    if member is None:
        return ''
    if _sent(member):
        return ''
    # When it stopped being sent: the earlier of the two things keeping it out now. One left
    # out and then dropped by the search stopped at the leave-out, and the other way round at
    # the drop; taking the later would let a player that already has a list without it tune in.
    since = [member.left_out_at] if member.left_out_at is not None else []
    if member.state != DYNAMIC_IN:
        since.append(member.state_since)
    left_at = min(since)
    if fetched_at is not None and left_at > fetched_at:
        return ''
    cat = db.session.get(OutputCategory, member.category_id)
    name = (cat.name if cat is not None else '') or 'its category'
    reason = REASON_LEFT_OUT if member.state == DYNAMIC_IN else (member.reason or REASON_NO_MATCH)
    text = f'it is not in "{name}" right now: {reason[:1].lower()}{reason[1:]}'
    if fetched_at is None:
        text += '. Reload the channel list in the IPTV player to see what is in it now'
    return text


# ── History ────────────────────────────────────────────────────────────────────────────────

#: How long a history line is kept (17.11).
HISTORY_KEEP_DAYS = 90
#: What happened to a channel in a history line, in words, by its kind.
CHANGE_WORDS = {DYNAMIC_CHANGE_JOINED: 'Joined', DYNAMIC_CHANGE_LEFT: 'Left',
                DYNAMIC_CHANGE_UNDER: 'Under the bar', DYNAMIC_CHANGE_WAITING: 'Waiting for a check',
                DYNAMIC_CHANGE_NO_MATCH: 'No longer matches'}


def history(category_id: int, limit: int = 30) -> tuple:
    """(the newest `limit` history lines of a category, how many it has in all). Two queries."""
    q = OutputCategoryChange.query.filter(OutputCategoryChange.category_id == category_id)
    lines = q.order_by(OutputCategoryChange.at.desc(), OutputCategoryChange.id.desc()).limit(limit).all()
    return lines, q.count()


def change_rows(change_id: int, limit: int = 200) -> tuple:
    """(the line, its first `limit` channels by kind then name, how many it names). None for a
    line that is gone."""
    line = db.session.get(OutputCategoryChange, change_id)
    if line is None:
        return None
    q = OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.change_id == change_id)
    rows = q.order_by(OutputCategoryChangeRow.kind, db.func.lower(OutputCategoryChangeRow.name),
                      OutputCategoryChangeRow.id).limit(limit).all()
    return line, rows, q.count()


def prune_history(keep_days: int = HISTORY_KEEP_DAYS, now: datetime = None) -> int:
    """Delete history lines older than `keep_days`, with their rows. Its own commit. How many
    lines went. Called by the nightly database maintenance."""
    from datetime import timedelta
    cutoff = (now or datetime.utcnow()) - timedelta(days=keep_days)

    @retry_on_locked()
    def _prune_and_commit():
        old = db.session.query(OutputCategoryChange.id).filter(OutputCategoryChange.at < cutoff)
        OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.change_id.in_(old.scalar_subquery())).delete(
            synchronize_session=False)
        n = OutputCategoryChange.query.filter(OutputCategoryChange.at < cutoff).delete(synchronize_session=False)
        db.session.commit()
        return n

    return _prune_and_commit()


# ── Teardown ───────────────────────────────────────────────────────────────────────────────

def _member_feed_ids(member_ids) -> list:
    from .output_feed import feed_id_for_dynamic
    return [feed_id_for_dynamic(i) for i in member_ids]


def forget_channels(channel_ids, reason: str = REASON_DELETED) -> int:
    """Channels are being deleted: write a `deleted` history line in each category where one
    was sent, then delete their member rows and take the members' feed ids out of every login's
    channel list (17.12). Channel ids are reused, so a row left behind would hand the next
    channel with that id this one's feed id, and a history row that kept the id would name that
    next channel: every history row of these channels keeps its name and loses its id. Called
    inside the unit that deletes the channels, while their rows still exist; mutates without
    committing. How many member rows went."""
    from .output_feed import forget_lineup_ids
    gone = []
    for chunk in _chunks(channel_ids):
        gone += OutputDynamicMember.query.filter(OutputDynamicMember.channel_id.in_(chunk)).all()
        OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.channel_id.in_(chunk)).update(
            {OutputCategoryChangeRow.channel_id: None}, synchronize_session=False)
    if not gone:
        return 0
    names = {}
    for chunk in _chunks(m.channel_id for m in gone if m.sent):
        names.update(db.session.query(Channel.id, Channel.name).filter(Channel.id.in_(chunk)).all())
    now = datetime.utcnow()
    by_cat = {}
    for member in gone:
        if member.sent:
            # With no id: the channel is gone when this commits.
            by_cat.setdefault(member.category_id, []).append(
                (DYNAMIC_CHANGE_LEFT, None, names.get(member.channel_id) or f'channel #{member.channel_id}', reason))
    for category_id, changes in sorted(by_cat.items()):
        _write_change(category_id, now, DYNAMIC_TRIGGER_DELETED, '', changes)
    if by_cat:
        OutputCategory.query.filter(OutputCategory.id.in_(sorted(by_cat))).update(
            {OutputCategory.changed_at: now}, synchronize_session=False)
    forget_lineup_ids(_member_feed_ids(m.id for m in gone))
    for member in gone:
        db.session.delete(member)
    return len(gone)


def carry_member(old_channel_id: int, new_channel_id: int) -> None:
    """A channel was replaced by its successor: each of its member rows moves to the new
    channel, so the feed id a player has keeps playing (17.4), unless the new channel already
    has a row in that category, which is then the one kept: the old row goes, and when a player
    was sent it the category's history says it left and why. Mutates without committing: called
    inside the replacement's own unit."""
    from .output_feed import forget_lineup_ids
    old = OutputDynamicMember.query.filter_by(channel_id=old_channel_id).all()
    if not old:
        return
    have = {m.category_id for m in OutputDynamicMember.query.filter_by(channel_id=new_channel_id)}
    name = db.session.query(Channel.name).filter(Channel.id == old_channel_id).scalar()
    now = datetime.utcnow()
    dropped = []
    for member in old:
        if member.category_id in have:
            if member.sent:
                _write_change(member.category_id, now, DYNAMIC_TRIGGER_EDIT, 'a channel was replaced',
                              [(DYNAMIC_CHANGE_LEFT, old_channel_id, name, REASON_REPLACED)])
            dropped.append(member.id)
            db.session.delete(member)
        else:
            member.channel_id = new_channel_id
    if dropped:
        forget_lineup_ids(_member_feed_ids(dropped))


def forget_category(category_id: int) -> int:
    """A dynamic category is being deleted: its settings, its member rows (and their feed ids
    in every login's channel list) and its history go with it (17.12). Called inside
    output_arrangement.delete_category()'s unit; mutates without committing. How many channels
    a player was sent from it."""
    from .output_feed import category_pick, forget_lineup_ids
    members = db.session.query(OutputDynamicMember.id, OutputDynamicMember.sent).filter(
        OutputDynamicMember.category_id == category_id).all()
    # Its members' own ids, and the pick of the category whole (output_feed.category_pick()).
    forget_lineup_ids(_member_feed_ids(i for i, _s in members) + [category_pick(category_id)])
    lines = db.session.query(OutputCategoryChange.id).filter(OutputCategoryChange.category_id == category_id)
    OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.change_id.in_(lines.scalar_subquery())).delete(
        synchronize_session=False)
    OutputCategoryChange.query.filter(OutputCategoryChange.category_id == category_id).delete(
        synchronize_session=False)
    OutputDynamicMember.query.filter(OutputDynamicMember.category_id == category_id).delete(
        synchronize_session=False)
    OutputDynamicCategory.query.filter(OutputDynamicCategory.category_id == category_id).delete(
        synchronize_session=False)
    return sum(1 for _i, sent in members if sent)


def sweep_gone() -> int:
    """Delete every member row whose channel no longer exists: reconcile()'s second net behind
    forget_channels(), for a delete path that missed it. Mutates without committing. How many
    it deleted, each one named in a WARNING since it is a missed teardown."""
    from .output_feed import forget_lineup_ids
    gone = (db.session.query(OutputDynamicMember.id, OutputDynamicMember.channel_id)
            .outerjoin(Channel, Channel.id == OutputDynamicMember.channel_id)
            .filter(OutputDynamicMember.channel_id.isnot(None), Channel.id.is_(None)).all())
    if not gone:
        return 0
    forget_lineup_ids(_member_feed_ids(i for i, _c in gone))
    for chunk in _chunks(i for i, _c in gone):
        OutputDynamicMember.query.filter(OutputDynamicMember.id.in_(chunk)).delete(synchronize_session=False)
    log.warning('IPTV output: %d channels in dynamic categories no longer exist and were not taken '
                'out when they were deleted; taken out now: channel ids %s', len(gone),
                ', '.join(str(c) for _i, c in gone[:20]))
    return len(gone)
