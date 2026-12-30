"""Channel collections and their membership engine (dev/docs/DESIGN-collections.md 5,
dev/changelog/2260, 2262).

A channel collection is a named set of channels a person keeps: an optional saved channel
search, the channels and channel groups added by hand, and the ones left out by hand. It
carries one health check and nothing else: no guide row, no format, no failover, and nothing
records from it.

A collection's members are `output_dynamic_members` rows (`collection_id`). A collection can
be put on the IPTV output as a category (app/dynamic_categories.py, DESIGN-collections.md 6):
the category reads these rows through its collection and keeps only what is the output's own
(its name and place, the bar, the order a player gets, a channel's On the output switch, what
a tune-in is told). An `Owner` names the set a row belongs to, and every function here that
reads or writes members takes one. A collection is the only kind of owner today; a branch
over `Owner.kind` names every kind, so a second one (a merged channel a search fills, D8) is
added on purpose and never by falling through.

A channel member is a provider channel, never one account's row of it
(`OutputDynamicMember.provider_channel_id`, dev/changelog/2036): the row it shows as and is
checked through is that channel's lead carrier (`member.channel_id`, read-only), and it goes
when the last row of its stream does. A member row names a channel or a channel group, never
both. A member row's id is never reused (AUTOINCREMENT): on the IPTV output it is a feed id an
IPTV player caches, so a row is kept when its channel stops matching.

These functions, and nothing else, write `channel_collections`, the member rows and the two
history tables:

- `make_collection()`, `rename_collection()`, `set_collection_search()` and `set_delete_at()`
  are a collection's settings, each its own commit; `delete_collection()` takes it down with
  its members, history and health check.
- `set_left_out()`, `leave_out_channels()`, `add_channels()`, `add_group()` / `remove_group()` and `set_check_off()`
  write the owner's answers on a member (`left_out_at`, `added_at`, `check_off_at`). The
  refresh never writes any of them (the participation-switch rule,
  .claude/rules/channel-groups.md).
- `refresh()` runs each set's search again and is the one writer of a member's `state`,
  `reason`, `state_since`, matched times and `sent`, and of the history lines. It runs under a
  KIND_OUTPUT_CATEGORIES admission ticket; a refusal is recorded on the set and queued.
- `forget_channels()`, `forget_groups()`, `forget_owner()` and `carry_member()` run inside the
  unit that deletes or replaces what a member names, `repoint_merged()` inside the fold's
  recompute when two provider channels became one; `sweep_gone()` is reconcile()'s second net.
- `rename_in_searches()` follows a tag or group rename, inside the rename's own commit.

A group member is checked through the channel `serving_channels()` gives for it. The group's
own `in_guide` and `on_output` are its guide row's and are never read here, and membership is
never read as either.

A search is stored as an auto-record rule stores its own: `SearchState.to_params(explicit=True)`,
re-parsed at every run and never string-edited (.claude/rules/search-and-rules.md), at the
channel grain, with "Show hidden channels" always off."""

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime
from urllib.parse import urlencode

from sqlalchemy.exc import SQLAlchemyError

from . import admission, db
from .database import (DYNAMIC_CHANGE_HELD, DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_KINDS,
                       DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_NO_MATCH, DYNAMIC_CHANGE_UNDER,
                       DYNAMIC_CHANGE_UNHELD, DYNAMIC_CHANGE_WAITING, DYNAMIC_IN, DYNAMIC_NO_MATCH,
                       DYNAMIC_TRIGGER_DELETED, DYNAMIC_TRIGGER_EDIT, DYNAMIC_TRIGGER_HOURLY,
                       DYNAMIC_TRIGGERS, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, OD_JOB_STATUS_QUEUED,
                       OD_JOB_STATUS_RUNNING, OD_JOB_STATUS_SCHEDULED, Channel, ChannelCollection,
                       ChannelGroup, ChannelGroupMember, OnDemandTestJob, OutputCategory,
                       OutputCategoryChange, OutputCategoryChangeRow, OutputDynamicCategory,
                       OutputDynamicMember, OutputEntry, ProviderChannel)
from .db_utils import chunked, retry_on_locked
from .fmt_utils import counted
from .output_arrangement import Refused

log = logging.getLogger(__name__)

#: The kinds of set a member row belongs to (Owner.kind). A branch over one names every kind.
OF_COLLECTION = 'collection'

#: The longest name a collection takes.
NAME_MAX = 255

_GONE = 'That channel collection no longer exists.'


@dataclass(frozen=True, order=True)
class Owner:
    """The set a member row or a history line belongs to: a channel collection, by its id."""
    kind: str
    id: int

    def __post_init__(self):
        if self.kind != OF_COLLECTION:
            raise ValueError(f'unknown member owner kind {self.kind!r}')

    @property
    def noun(self) -> str:
        """What a sentence calls this kind of set."""
        return 'channel collection'

    def owns(self, model):
        """The SQL predicate for `model`'s rows (members or history lines) that are this
        owner's."""
        return model.collection_id == self.id

    def key(self) -> dict:
        """The keyword a new member or history row is given to belong to this owner."""
        return {'collection_id': self.id}


def of_collection(collection_id: int) -> Owner:
    return Owner(OF_COLLECTION, collection_id)


def owner_of(row) -> Owner:
    """Whose a member row or a history line is."""
    if row.collection_id is None:
        raise ValueError(f'{type(row).__name__} {row.id} belongs to no channel collection')
    return Owner(OF_COLLECTION, row.collection_id)


def _settings_of(owner: Owner):
    """The row that holds an owner's saved search and how its last refresh went: the
    collection itself. None when it is gone."""
    return db.session.get(ChannelCollection, owner.id)


def owner_name(owner: Owner) -> str:
    """The name a person gave the set, '' when it is gone."""
    row = db.session.get(ChannelCollection, owner.id)
    return (row.name if row is not None else '') or ''


def _stamp_changed(owners, now: datetime) -> None:
    """The channels of `owners` changed: move each one's "Date changed", and that of the
    category it is on the IPTV output as. No commit."""
    ids = sorted(o.id for o in owners)
    if not ids:
        return
    ChannelCollection.query.filter(ChannelCollection.id.in_(ids)).update(
        {ChannelCollection.changed_at: now}, synchronize_session=False)
    on_output = db.session.query(OutputDynamicCategory.category_id).filter(
        OutputDynamicCategory.collection_id.in_(ids))
    OutputCategory.query.filter(OutputCategory.id.in_(on_output.scalar_subquery())).update(
        {OutputCategory.changed_at: now}, synchronize_session=False)


#: The standing option a saved search always has off, whatever the search it was made from
#: carried (DESIGN-output-feed.md 17.3, 17.5): a hidden channel has no listings to send. One copy of a stream
#: and never one per account needs no option: a row of a Channels search is a provider
#: channel (channel_search.lists_provider_channels(), dev/changelog/2030).
FORCED_OFF = ('showhidden',)

#: Who asked for a change, for the set's history (`by` on the writes below). An AI app's changes
#: come through the MCP server's tools (app/mcp_collections.py).
BY_YOU = 'you'
BY_AI_APP = 'an AI app'

#: How long a refused refresh waits before it asks again.
RETRY_SECONDS = 300

#: How many ids one IN list carries: under SQLite's oldest bound-variable limit.
_CHUNK = 900

REASON_UNLISTED = 'Your IPTV provider no longer lists it'
REASON_NO_MATCH = 'The search no longer finds it'
REASON_LEFT_OUT = 'Left out by hand'
REASON_DELETED = 'Deleted from ChannelBin'
REASON_REPLACED = 'Replaced by a channel that is already here'
REASON_MERGED = 'It is the same stream as a channel that is already here'
REASON_GROUP_NO_MATCH = 'The search does not find it, and you have not added it'


def _chunks(ids):
    return chunked(sorted(set(ids)), _CHUNK)


# ── The saved search ───────────────────────────────────────────────────────────────────────

def parse_search(params_text: str):
    """A set's stored spelling as a SearchState, or SearchStateError."""
    from .auto_rules import parse_search as parse
    return parse(params_text)


def clean_search(raw_params: str, noun: str = 'channel collection') -> tuple:
    """(state, params_text) for a search a person is saving as a channel collection, `noun`
    being what the refusals call it. Raises Refused.

    The page-only parts are dropped, the standing option a saved search never has is taken
    out, and the result is re-serialized explicit, so what is stored is the set's own and
    not whatever the defaults are when it runs."""
    a_noun = f'A {noun}'
    from .channel_search import (DEFAULT_PAGE_SIZE, DEFAULT_SORT_BY_GRAIN, GRAIN_CHANNELS,
                                 OTHER_MONITORED, SearchStateError, standing_options_for)
    try:
        state = parse_search(raw_params)
    except SearchStateError as exc:
        raise Refused(f'That search cannot be read: {exc}.') from exc
    if state.grain != GRAIN_CHANNELS:
        raise Refused(f'{a_noun} is filled by a Channels search. A Programs search would change '
                      'every hour as programs start and end.')
    if state.filter_for('catchange') is not None:
        raise Refused(f'{a_noun} cannot be made from one line of a history: the line is '
                      f'deleted after 90 days and the {noun} would empty with it. Search for the '
                      'channels by name, category or tag instead.')
    other = state.filter_for('other')
    if other is not None and OTHER_MONITORED in tuple(other.values) + tuple(other.ex):
        tail = (' Take that filter off. On the IPTV output, the category\'s bar keeps it to '
                'channels that pass.')
        raise Refused(f'{a_noun} cannot be filled by whether a channel is health checked: the '
                      f'{noun}\'s own health check tests every channel it finds, so the search '
                      f'would change its own answer.{tail}')
    if not state.q.strip() and not any(f.values or f.ex for f in state.filters):
        raise Refused(f'Type something to search for or add a filter first: a {noun} of every '
                      'channel you have is not one you could keep checked.')
    # Only the options this grain has: a link made before "Show duplicates" left the
    # Channels search still names it, and a stored search spells nothing that does nothing.
    offered = {s.key for s in standing_options_for(GRAIN_CHANNELS)}
    state = replace(state, standing=(frozenset(state.standing) & offered) - set(FORCED_OFF),
                    sort=DEFAULT_SORT_BY_GRAIN[GRAIN_CHANNELS], sort_desc=False, page=1,
                    page_size=DEFAULT_PAGE_SIZE, facets=None, add_to_group=None,
                    replace_rec=None, rule=None, coll=None)
    return state, urlencode(state.to_params(explicit=True))


def with_hidden(state):
    """`state` with the forced-off option put back on: what a set's page counts the matches
    hiding left out with, and links to."""
    return replace(state, standing=frozenset(state.standing) | set(FORCED_OFF))


def _member_of_kind(member_id: int, kind):
    """The member row, when it exists and is a set of `kind`'s (any kind for None). Raises
    Refused 404: a route for one kind of set is never an edit of the other's rows."""
    member = db.session.get(OutputDynamicMember, member_id)
    if member is None or (kind is not None and owner_of(member).kind != kind):
        db.session.rollback()
        raise Refused('That channel is not here any more.', 404)
    return member


def collection_changed(collection_id: int) -> int:
    """What the collection holds changed: output_listings.collection_changed(), imported when
    asked, since that module reads this one. How many of the owner's own listings it wrote."""
    from .output_listings import collection_changed as listed
    return listed(collection_id)


def set_left_out(member_id: int, left_out: bool, kind: str = None) -> dict:
    """Leave one channel out of its set, or put it back: the owner's answer, which the
    refresh never writes. Its own commit, then a refresh of the set, which is what writes
    the history line. Raises Refused."""
    @retry_on_locked()
    def _set_and_commit():
        member = _member_of_kind(member_id, kind)
        owner = owner_of(member)
        moved = (member.left_out_at is not None) != left_out
        if moved:
            now = datetime.utcnow()
            member.left_out_at = now if left_out else None
            if not left_out and member.added_at is not None:
                # Putting back a channel you added is adding it again: the date is what
                # _carry_answers() asks which of two answers is the newer.
                member.added_at = now
            collection_changed(owner.id)
            db.session.commit()
        else:
            db.session.rollback()
        return owner, moved

    owner, moved = _set_and_commit()
    out = {**owner.key(), 'left_out': left_out, 'moved': moved}
    if moved:
        out['refresh'] = refresh_now(owner, 'put back by you' if not left_out else 'left out by you')
    return out


def leave_out_channels(owner: Owner, channel_ids, left_out: bool, by: str = BY_YOU) -> dict:
    """set_left_out() for several channels at once, given as channel row ids of any account's
    row of each stream: one commit and one refresh. `moved` counts the channels whose answer
    changed, and `not_in_it` lists the ids that name no channel this set holds or has held.
    Raises Refused."""
    ids = sorted({int(i) for i in channel_ids})
    if not ids:
        raise Refused('Name the channels first.')

    @retry_on_locked()
    def _set_and_commit():
        if _settings_of(owner) is None:
            raise Refused(f'That {owner.noun} no longer exists.', 404)
        pc_of = {}
        for chunk in _chunks(ids):
            pc_of.update(db.session.query(Channel.id, Channel.provider_channel_id).filter(Channel.id.in_(chunk)).all())
        have = {}
        for chunk in _chunks({pc for pc in pc_of.values() if pc is not None}):
            for member in OutputDynamicMember.query.filter(owner.owns(OutputDynamicMember),
                                                           OutputDynamicMember.provider_channel_id.in_(chunk)):
                have[member.provider_channel_id] = member
        now = datetime.utcnow()
        moved = 0
        for member in have.values():
            if (member.left_out_at is not None) == left_out:
                continue
            member.left_out_at = now if left_out else None
            if not left_out and member.added_at is not None:
                member.added_at = now    # as set_left_out(): putting it back is adding it again
            moved += 1
        if moved:
            collection_changed(owner.id)
            db.session.commit()
        else:
            db.session.rollback()
        return moved, [i for i in ids if pc_of.get(i) not in have]

    moved, unknown = _set_and_commit()
    out = {'name': owner_name(owner), 'moved': moved, 'not_in_it': unknown}
    if moved:
        out['refresh'] = refresh_now(owner, f'{counted(moved, "channel")} {"left out" if left_out else "put back"} by {by}')
    return out


def set_check_off(member_id: int, off: bool) -> dict:
    """Switch one member's health check off in its collection, or back on
    (DESIGN-collections.md D11): the owner's answer, which the refresh never writes. Off, the
    collection's check lists the channel and skips it, and it stays a member. A collection's
    Its own commit. Raises Refused."""
    @retry_on_locked()
    def _set_and_commit():
        member = _member_of_kind(member_id, OF_COLLECTION)
        owner = owner_of(member)
        moved = (member.check_off_at is not None) != off
        if moved:
            member.check_off_at = datetime.utcnow() if off else None
            db.session.commit()
        else:
            db.session.rollback()
        return owner, moved

    owner, moved = _set_and_commit()
    return {**owner.key(), 'check_off': off, 'moved': moved}


def addable_groups(owner: Owner) -> list:
    """[(id, name)] of the channel groups the owner can put in a set by hand: every
    stored group not already added by hand there, by name. Two queries."""
    added = {gid for (gid,) in db.session.query(OutputDynamicMember.group_id).filter(
        owner.owns(OutputDynamicMember), OutputDynamicMember.group_id.isnot(None),
        OutputDynamicMember.added_at.isnot(None), OutputDynamicMember.left_out_at.is_(None))}
    rows = (db.session.query(ChannelGroup.id, ChannelGroup.name)
            .order_by(db.func.lower(ChannelGroup.name)).all())
    return [(gid, name) for gid, name in rows if gid not in added]


def add_group(owner: Owner, group_id: int) -> dict:
    """Put a channel group in a set by hand (DESIGN-output-feed.md 17.13): it is in whatever the search says,
    until the owner takes it out. A group the search already found keeps its row and its feed
    id; one that was left out is put back, since adding it is the newer answer. Its own commit,
    then a refresh, which judges it against the bar and writes the history line. Raises
    Refused."""
    @retry_on_locked()
    def _add_and_commit():
        if _settings_of(owner) is None:
            raise Refused(f'That {owner.noun} no longer exists.', 404)
        name = owner_name(owner)
        group = db.session.get(ChannelGroup, group_id)
        if group is None:
            raise Refused('That merged channel no longer exists.', 404)
        member = OutputDynamicMember.query.filter(owner.owns(OutputDynamicMember),
                                                  OutputDynamicMember.group_id == group_id).first()
        now = datetime.utcnow()
        if member is not None and member.added_at is not None and member.left_out_at is None:
            db.session.rollback()
            raise Refused(f'"{group.name}" is already in "{name}".', 409)
        if member is None:
            # Not a match yet: the refresh right after this is what moves it in, so the history
            # says it joined, or what holds it back.
            db.session.add(OutputDynamicMember(group_id=group_id, state=DYNAMIC_NO_MATCH, state_since=now,
                                               first_matched_at=now, sent=False, added_at=now, **owner.key()))
        else:
            member.added_at = member.added_at or now
            member.left_out_at = None
        db.session.commit()
        return name, group.name or ''

    name, group_name = _add_and_commit()
    return {'name': name, 'group': group_name, 'refresh': refresh_now(owner, f'you added "{group_name}"')}


def add_channels(owner: Owner, channel_ids, carrying: str = '', by: str = BY_YOU) -> dict:
    """Put channels in a set by hand, given as channel row ids: each is added as its provider
    channel, so every account's row of one stream is one member, and it stays whatever the
    search says until the owner leaves it out. One already there by the search keeps its row
    and becomes the owner's too; one that was left out is put back, since adding it is the
    newer answer. A row the fold has not given a provider channel yet is skipped and counted.
    `carrying` names the game the channels were picked for, and `by` who asked, for the
    history. Its own commit, then a refresh, which writes the history line. Raises Refused."""
    ids = sorted({int(i) for i in channel_ids})
    if not ids:
        raise Refused('Tick the channels to add first.')

    @retry_on_locked()
    def _add_and_commit():
        if _settings_of(owner) is None:
            raise Refused(f'That {owner.noun} no longer exists.', 404)
        pcs, unstamped = set(), 0
        for chunk in _chunks(ids):
            for (pc,) in db.session.query(Channel.provider_channel_id).filter(Channel.id.in_(chunk)):
                if pc is None:
                    unstamped += 1
                else:
                    pcs.add(pc)
        have = {}
        for chunk in _chunks(pcs):
            for member in OutputDynamicMember.query.filter(owner.owns(OutputDynamicMember),
                                                           OutputDynamicMember.provider_channel_id.in_(chunk)):
                have[member.provider_channel_id] = member
        now = datetime.utcnow()
        added = 0
        for pc in sorted(pcs):
            member = have.get(pc)
            if member is None:
                # provider-channel-write-ok: a set member's pointer, not a channel row's
                db.session.add(OutputDynamicMember(provider_channel_id=pc, state=DYNAMIC_NO_MATCH,
                                                   state_since=now, first_matched_at=now, sent=False,
                                                   added_at=now, **owner.key()))
                added += 1
            elif member.added_at is None or member.left_out_at is not None:
                member.added_at = now
                member.left_out_at = None
                added += 1
        db.session.commit()
        return added, len(pcs) - added, unstamped

    added, already, unstamped = _add_and_commit()
    out = {'name': owner_name(owner), 'added': added, 'already': already, 'skipped': unstamped}
    if added:
        picked = counted(added, 'channel') + (f' carrying {carrying}' if carrying else '')
        out['refresh'] = refresh_now(owner, f'{by} added {picked}')
    return out


def remove_group(member_id: int, kind: str = None) -> dict:
    """Take out a channel group the owner put in by hand: `added_at` is cleared, and the
    refresh right after decides. It stays when the set's search finds it too (`stays`),
    which the answer says; otherwise it leaves, and its row and feed id are kept for the day
    it is added again. `stays` is None when the refresh was held back and nothing is decided
    yet. Its own commit. Raises Refused."""
    @retry_on_locked()
    def _remove_and_commit():
        member = _member_of_kind(member_id, kind)
        if member.group_id is None:
            db.session.rollback()
            raise Refused('That merged channel is not here any more.', 404)
        owner = owner_of(member)
        if member.added_at is None:
            db.session.rollback()
            raise Refused(f'The {owner.noun}\'s search put this merged channel here, not you. Leave it out instead.')
        member.added_at = None
        db.session.commit()
        return owner, member.group_id

    owner, group_id = _remove_and_commit()
    group_name = db.session.query(ChannelGroup.name).filter(ChannelGroup.id == group_id).scalar() or 'the merged channel'
    done = refresh_now(owner, f'you took out "{group_name}"')
    member = db.session.get(OutputDynamicMember, member_id)
    # Whether the search keeps it is known only once the refresh has run: None while it waits.
    stays = None
    if not done.get('queued') and member is not None:
        if member.state in (DYNAMIC_IN, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING):
            stays = True
        elif member.state == DYNAMIC_NO_MATCH:
            stays = False
        else:
            raise ValueError(f'unknown dynamic member state {member.state!r}')
    return {**owner.key(), 'group': group_name, 'stays': stays, 'refresh': done}


def serving_channels(group_ids) -> dict:
    """{group id: the channel the group would play from right now, None when it has none} for
    `group_ids`: channel_groups.serving_member() with blocked accounts dropped and nothing
    else, the member a play would start on with every seat free (17.13). What the bar judges a
    group by and what a category's check tests for it. A group that no longer exists is left
    out. A fixed number of queries."""
    ids = sorted(set(group_ids))
    if not ids:
        return {}
    from .channel_groups import blocked_account_ids_now, member_eager_options, serving_member
    from .test_lookup import latest_tests_by_channel
    groups = []
    for chunk in _chunks(ids):
        groups += ChannelGroup.query.filter(ChannelGroup.id.in_(chunk)).options(*member_eager_options()).all()
    member_ids = {m.channel_id for g in groups for m in g.memberships if m.channel is not None}
    latest = latest_tests_by_channel(list(member_ids)) if member_ids else {}
    blocked = blocked_account_ids_now()
    return {g.id: serving_member(g, latest, blocked_account_ids=blocked).member for g in groups}


def unchecked_in_groups(group_ids) -> set:
    """{(group id, channel id)} for every account's row of the memberships of `group_ids` whose
    Health check switch is off (ChannelGroupMember.test_enabled): the owner's answer that this
    channel is not to be checked in this group, which a category's check of the group keeps to.
    One query."""
    ids = sorted(set(group_ids))
    if not ids:
        return set()
    from .channel_groups import memberships_of_channels_q
    return {(gid, cid) for cid, gid in memberships_of_channels_q(ChannelGroupMember.group_id)
            .filter(ChannelGroupMember.group_id.in_(ids), ChannelGroupMember.test_enabled.is_(False))}


def _checked_filter():
    """The members a set's check is for: every one it still holds that the owner has not
    left out (DESIGN-output-feed.md 17.8). Each state is named."""
    return db.and_(OutputDynamicMember.state.in_([DYNAMIC_IN, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING]),
                   OutputDynamicMember.left_out_at.is_(None))


def held_filter():
    """The predicate for the members a set holds right now: found or added, and not left out.
    One the IPTV output's bar holds back is still held (it is in the collection, and its check
    still tests it), which is why this is not the `sent` column."""
    return _checked_filter()


def _check_members(owner: Owner):
    """The channel members a set's check is for."""
    return OutputDynamicMember.query.filter(
        owner.owns(OutputDynamicMember),
        OutputDynamicMember.provider_channel_id.isnot(None), _checked_filter())


def _owned_by_any(owners):
    """The predicate for the member rows of any of `owners`."""
    for owner in owners:
        if owner.kind != OF_COLLECTION:
            raise ValueError(f'unknown set kind {owner.kind!r}')
    return OutputDynamicMember.collection_id.in_(sorted(o.id for o in owners))


def _check_group_channels_of(owners) -> dict:
    """{owner: _check_group_channels(owner)} for several sets at once, in the queries of one."""
    out = {owner: [] for owner in owners}
    if not out:
        return out
    rows = OutputDynamicMember.query.with_entities(
        OutputDynamicMember.collection_id, OutputDynamicMember.id,
        OutputDynamicMember.group_id, OutputDynamicMember.check_off_at).filter(
        _owned_by_any(out), OutputDynamicMember.group_id.isnot(None), _checked_filter()).all()
    if not rows:
        return out
    ids = {r.group_id for r in rows}
    off = unchecked_in_groups(ids)
    serving = serving_channels(ids)
    for r in rows:
        ch = serving.get(r.group_id)
        if ch is not None:
            out[owner_of(r)].append((ch, bool(ch.test_enabled) and (r.group_id, ch.id) not in off
                                     and r.check_off_at is None))
    return out


def _check_group_channels(owner: Owner) -> list:
    """[(the channel a channel group in a set's check is tested by, whether a run tests
    it)]: the one each group would play from now (serving_channels()), skipped when its own
    health checks, its Health check switch in the group or the group's switch in this set
    (`check_off_at`) are off. One small query with no group in the set, a fixed number more
    with one."""
    return _check_group_channels_of([owner])[owner]


def check_targets(owner: Owner) -> tuple:
    """(the channels a set's check lists, the ids among them a run skips), worked out now
    (DESIGN-output-feed.md 17.8): never-checked channels first, then by the age of their latest check that measured
    something, oldest first, so a run the maintenance window stops partway starts the next
    night with the channels it did not reach. A channel whose health checks are switched off
    is listed and skipped, and so is one whose switch in this set is off. Three queries per
    900 channels."""
    from .test_lookup import latest_finished_tests_by_channel
    # A member no account carries right now has no row to test.
    listed = [(cid, off) for cid, off in _check_members(owner).with_entities(
        OutputDynamicMember.channel_id, OutputDynamicMember.check_off_at) if cid is not None]
    ids = [cid for cid, _off in listed]
    switched_off = {cid for cid, off in listed if off is not None}
    channels = []
    for chunk in _chunks(ids):
        channels += Channel.query.filter(Channel.id.in_(chunk)).all()
    # A group is tested by the channel it would play from, once however many ways it got here.
    have = set(ids)
    group_skips = set()
    for ch, tested in _check_group_channels(owner):
        if ch.id not in have:
            have.add(ch.id)
            channels.append(ch)
            if not tested:
                group_skips.add(ch.id)
        elif tested:
            # Its own row's switch is off, and a channel group here still plays from it: the
            # group's check stands, as check_target_ids() and check_target_count() count it.
            switched_off.discard(ch.id)
    ids = sorted(have)
    last = latest_finished_tests_by_channel(ids)
    channels.sort(key=lambda ch: _run_order(ch.id, ch.name, last))
    return channels, {ch.id for ch in channels if not ch.test_enabled} | group_skips | switched_off


def _run_order(channel_id, name, last) -> tuple:
    """Where a channel comes in a set's run (check_targets()), as a sort key. `last` is its
    latest finished checks by channel id."""
    test = last.get(channel_id)
    return (test is not None, test.test_ended_at if test is not None else datetime.min,
            (name or '').lower(), channel_id)


def in_run_order(id_lists) -> list:
    """Each list of channel ids in `id_lists` in the order a run of a set's check takes them,
    read together: for an estimate, which needs no channel rows."""
    from .database import ChannelTest
    from .test_lookup import latest_finished_tests_by_channel
    ids = sorted(set().union(*id_lists))
    names = {}
    for chunk in _chunks(ids):
        names.update(db.session.query(Channel.id, Channel.name).filter(Channel.id.in_(chunk)).all())
    last = latest_finished_tests_by_channel(ids, columns=(ChannelTest.test_ended_at,))
    return [sorted(found, key=lambda i: _run_order(i, names.get(i), last)) for found in id_lists]


def _run_members(owner: Owner):
    return _tested(_check_members(owner))


def _tested(members):
    """The channel members of the query `members` that a run tests: neither the channel's own
    health checks nor its switch in the set is off."""
    return (members
            .join(ProviderChannel, ProviderChannel.id == OutputDynamicMember.provider_channel_id)
            .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
            .filter(Channel.test_enabled.is_(True), OutputDynamicMember.check_off_at.is_(None)))


def check_target_count(owner: Owner) -> int:
    """How many tests a run of a set's check makes: one for each provider stream among
    the channels it tests (app/stream_tests.py, dev/changelog/1884). One count and one small
    query with no channel group in the set; with one, the ids are read and counted."""
    from sqlalchemy import func
    from .duplicate_streams import stream_key, stream_keys
    from .test_lookup import stream_total
    extra = {ch.id for ch, tested in _check_group_channels(owner) if tested}
    if not extra:
        return _run_members(owner).with_entities(
            func.count(func.distinct(stream_key()))).scalar() or 0
    ids = extra | {cid for (cid,) in _run_members(owner).with_entities(OutputDynamicMember.channel_id)}
    return stream_total(ids, stream_keys(ids))


def check_target_ids(owner: Owner) -> list:
    """The ids of the channels a run of a set's check tests, in no order, for the
    monitored set, which a search can ask for. One query of ids and one small one with no
    channel group in the set; a set that holds a group adds a fixed number of
    queries for the channels its groups would play from."""
    return check_target_ids_of([owner])[owner]


def check_target_ids_of(owners) -> dict:
    """{owner: check_target_ids(owner)} for several sets at once, in the queries of one: a page
    that lists every check asks this (app/health_checks_view.py)."""
    out = {owner: set() for owner in owners}
    if not out:
        return {}
    members = _tested(OutputDynamicMember.query.filter(
        _owned_by_any(out), OutputDynamicMember.provider_channel_id.isnot(None), _checked_filter()))
    for row in members.with_entities(OutputDynamicMember.collection_id,
                                     OutputDynamicMember.id, OutputDynamicMember.channel_id):
        out[owner_of(row)].add(row.channel_id)
    for owner, channels in _check_group_channels_of(out).items():
        out[owner].update(ch.id for ch, tested in channels if tested)
    return {owner: list(ids) for owner, ids in out.items()}


def check_job(owner: Owner):
    """A set's one health check (uq_on_demand_test_jobs_collection holds a collection to one
    job), None when it has none."""
    return OnDemandTestJob.query.filter(OnDemandTestJob.collection_id == owner.id).first()


def check_jobs_for_channel(channel) -> list:
    """The checks of channel collections whose run would test `channel`: the ones that
    hold its provider channel, whichever account's row `channel` is, with its switch in the
    set on. Two queries, and a fixed number more when a set holds a group it is in."""
    if not channel.test_enabled:
        return []
    owners = {owner_of(m) for m in OutputDynamicMember.query.filter(
        OutputDynamicMember.provider_channel_id == channel.provider_channel_id,
        OutputDynamicMember.provider_channel_id.isnot(None), OutputDynamicMember.check_off_at.is_(None),
        _checked_filter())}
    # A set that holds a group this channel is in tests the channel while it is the one the
    # group would play from.
    via_group = (OutputDynamicMember.query
                 .join(ChannelGroupMember, ChannelGroupMember.group_id == OutputDynamicMember.group_id)
                 .filter(ChannelGroupMember.provider_channel_id == channel.provider_channel_id,
                         OutputDynamicMember.check_off_at.is_(None), _checked_filter()).all())
    if via_group:
        serving = serving_channels(m.group_id for m in via_group)
        off = unchecked_in_groups(m.group_id for m in via_group)
        owners |= {owner_of(m) for m in via_group
                   if serving.get(m.group_id) is not None and serving[m.group_id].id == channel.id
                   and (m.group_id, channel.id) not in off}
    ids = sorted(o.id for o in owners)
    return OnDemandTestJob.query.filter(OnDemandTestJob.collection_id.in_(ids)).all() if ids else []


def rename_in_searches(dimension: str, old: str, new: str) -> int:
    """Rewrite every collection whose search names `old` in `dimension` ('tag' or 'group') to
    name `new`, as auto_rules.rename_in_rules() does for rules. Mutates without committing: it
    lands in the rename's own commit. Parsed and re-serialized, never string-replaced. How many
    were rewritten."""
    from .channel_search import DimensionFilter, SearchStateError
    if old == new:
        return 0
    rewritten = 0
    holders = ChannelCollection.query.filter(ChannelCollection.search_params.isnot(None)).all()
    for dyn in holders:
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
    """What one set's refresh did. `error` is why its search could not be run."""
    owner: Owner
    joined: int = 0
    left: int = 0
    no_longer_match: int = 0
    under_bar: int = 0
    waiting: int = 0
    held: int = 0
    unheld: int = 0
    error: str = ''
    changes: list = field(default_factory=list, repr=False)
    #: How many of its channels' places in categories of the owner's own moved with it: one can
    #: cross that category's bar while nothing joined or left the collection.
    listed: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.changes)

    def payload(self) -> dict:
        return {'joined': self.joined, 'left': self.left, 'no_longer_match': self.no_longer_match,
                'under_bar': self.under_bar, 'waiting': self.waiting, 'held': self.held,
                'unheld': self.unheld, 'error': self.error}


def has_any() -> bool:
    """Whether there is any channel collection. One indexed read."""
    return db.session.query(ChannelCollection.id).first() is not None


def waiting_phrase(refusal) -> str:
    """'an account sync' and the like: what a held-back refresh waits behind, named by kind and
    never by the refusal's own sentence, which carries an age that would be frozen where this is
    stored."""
    return admission.KIND_LABELS.get(refusal.blocked_by, 'other work')


def queue_refresh(trigger: str, label: str = '', delay_seconds: int = 30) -> bool:
    """Ask for one refresh of every category and collection soon. Several asks inside the delay
    become one run. Does nothing when there is none, or no scheduler (a test app)."""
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
        log.warning('Queuing the refresh of the channel collections after '
                    '%s failed; the hourly run covers it', label or trigger, exc_info=True)


def refresh_now(owner: Owner, label: str) -> dict:
    """The owner's path: refresh one set in the request. When admission refuses, the set says
    what it waits behind and a run is queued. `failed` is a run that stopped on a database error
    (logged there): the change itself is saved, and the hourly run tries again."""
    outcome = refresh([owner], DYNAMIC_TRIGGER_EDIT, label)
    if isinstance(outcome, admission.Refusal):
        return {'queued': True, 'waiting_for': waiting_phrase(outcome)}
    done = outcome.get(owner)
    return {'queued': False, 'failed': done is None, **(done.payload() if done is not None else {})}


def all_owners() -> list:
    """Every channel collection, as owners, in a fixed order."""
    return sorted(of_collection(cid) for (cid,) in db.session.query(ChannelCollection.id))


def refresh(owners=None, trigger: str = DYNAMIC_TRIGGER_HOURLY, label: str = ''):
    """Run the search of each set in `owners` (every category and collection for None) again
    and write what joined and left (DESIGN-output-feed.md 17.6). Returns {owner: Refreshed},
    or the admission Refusal when something it yields to is running: the reason is then stored
    on each set (`refresh_waiting`) and a retry is queued. Drops the IPTV output's kept catalog
    answers when a category changed. Must run inside an app context."""
    if trigger not in DYNAMIC_TRIGGERS:
        raise ValueError(f'unknown refresh trigger {trigger!r}')
    existing = set(all_owners())
    wanted = sorted(existing if owners is None else existing & set(owners))
    db.session.rollback()
    if not wanted:
        return {}
    ticket = admission.try_start(admission.KIND_OUTPUT_CATEGORIES, f'{trigger}{f": {label}" if label else ""}')
    if not ticket.granted:
        _note_waiting(wanted, waiting_phrase(ticket))
        from .scheduler import queue_output_categories_refresh
        queue_output_categories_refresh(trigger, label, delay_seconds=RETRY_SECONDS)
        return ticket
    done = {}
    try:
        from .accounts import last_sync_bounds
        from .channel_search import SearchContext
        # Both kinds take in only the channel groups that record (dev/changelog/2185): a
        # group nothing records from has no channel it would play from, so a category could
        # not play it and a collection's check would test nothing for it. Its channels come
        # in as rows of their own.
        ctx = SearchContext.build().for_recording()
        bounds = last_sync_bounds()
        for owner in wanted:
            try:
                result = _refresh_one(owner, trigger, label, ctx, bounds)
            except SQLAlchemyError:
                db.session.rollback()
                log.exception('Refreshing %s %d failed; the next run tries again', owner.noun, owner.id)
                continue
            if result is not None:
                done[owner] = result
    finally:
        admission.release(ticket)
    changed = sorted(o.id for o, r in done.items() if r.changed or r.listed)
    if changed and any(db.session.query(model.id).filter(model.collection_id.in_(changed)).first() is not None
                       for model in (OutputDynamicCategory, OutputEntry)):
        # One of them is on the IPTV output: what a player is sent moved.
        from .output_feed import forget_answers
        forget_answers()
    for r in done.values():
        if r.error:
            log.warning('%s %d was not refreshed: %s', r.owner.noun.capitalize(), r.owner.id, r.error)
        elif r.changed:
            log.info('%s %d refreshed (%s%s): %d joined, %d left, %d held back by the bar, %d no '
                     'longer held back, %d no longer match, %d moved under the bar while not '
                     'sent, %d waiting for a check', r.owner.noun.capitalize(), r.owner.id,
                     trigger, f', {label}' if label else '', r.joined, r.left,
                     r.held, r.unheld, r.no_longer_match, r.under_bar, r.waiting)
    return done


def _note_waiting(owners, why: str) -> None:
    """Record on each set why its refresh is waiting. Its own commit."""
    @retry_on_locked()
    def _note_and_commit():
        colls = sorted(o.id for o in owners)
        if colls:
            ChannelCollection.query.filter(ChannelCollection.id.in_(colls)).update(
                {ChannelCollection.refresh_waiting: why[:255]}, synchronize_session=False)
        db.session.commit()

    try:
        _note_and_commit()
    except SQLAlchemyError:
        db.session.rollback()
        log.warning('Could not record that the refresh of the channel collections is waiting '
                    'for %s', why, exc_info=True)


def _sent(member) -> bool:
    """Whether a player is sent this member: in, and not left out by the owner. Every state is
    named, so one added later is decided here and not by falling through."""
    if member.state == DYNAMIC_IN:
        return member.left_out_at is None
    if member.state in (DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, DYNAMIC_NO_MATCH):
        return False
    raise ValueError(f'unknown dynamic member state {member.state!r}')


def _write_change(owner: Owner, now: datetime, trigger: str, label: str, changes: list):
    """One history line and its rows, for `changes` [(kind, channel_id, name, reason,
    group_id)]: exactly one of the two ids is set for a row that still exists, and neither for
    one being deleted. `channel_id` is a channels row, the one the member showed as then, kept
    only as the line's link. Mutates without committing."""
    counts = {kind: sum(1 for c in changes if c[0] == kind) for kind in
              (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_WAITING, DYNAMIC_CHANGE_NO_MATCH)}
    line = OutputCategoryChange(**owner.key(), at=now, trigger=trigger,
                                trigger_label=(label or None) and label[:255],
                                joined=counts[DYNAMIC_CHANGE_JOINED], left=counts[DYNAMIC_CHANGE_LEFT],
                                new_waiting=counts[DYNAMIC_CHANGE_WAITING],
                                no_longer_match=counts[DYNAMIC_CHANGE_NO_MATCH])
    db.session.add(line)
    db.session.flush()
    for kind, channel_id, name, reason, group_id in changes:
        if kind not in DYNAMIC_CHANGE_KINDS:
            raise ValueError(f'unknown category change kind {kind!r}')
        fallback = f'merged channel #{group_id}' if group_id is not None else f'channel #{channel_id}'
        db.session.add(OutputCategoryChangeRow(change_id=line.id, channel_id=channel_id, group_id=group_id,
                                               name=(name or fallback)[:255],
                                               kind=kind, reason=(reason or None) and reason[:255]))
    return line


#: The history kind of a state a channel moved to while a player was not sent it.
_HELD_KIND = {DYNAMIC_UNDER_BAR: DYNAMIC_CHANGE_UNDER, DYNAMIC_WAITING: DYNAMIC_CHANGE_WAITING,
              DYNAMIC_NO_MATCH: DYNAMIC_CHANGE_NO_MATCH}


def _sent_change(member: OutputDynamicMember, sent: bool, was: str) -> tuple:
    """(kind, reason) of the history line for a member whose "sent" answer just became `sent`,
    from the state it was in before this refresh (`was`): whether it came into the collection
    or went out of it, or stayed in it with its category's bar holding it back."""
    if sent:
        held = was in (DYNAMIC_UNDER_BAR, DYNAMIC_WAITING)
        return (DYNAMIC_CHANGE_UNHELD if held else DYNAMIC_CHANGE_JOINED), None
    if member.left_out_at is not None:
        return DYNAMIC_CHANGE_LEFT, REASON_LEFT_OUT
    if member.state in (DYNAMIC_UNDER_BAR, DYNAMIC_WAITING):
        return DYNAMIC_CHANGE_HELD, member.reason
    if member.state == DYNAMIC_NO_MATCH:
        return DYNAMIC_CHANGE_LEFT, member.reason
    raise ValueError(f'a channel in state {member.state!r} that nobody left out is sent')


#: The two kinds of row a member names, as the first half of the refresh's keys.
_CHANNEL, _GROUP = 'channel', 'group'


def _member_key(member) -> tuple:
    """A member's refresh key: its group, or its provider channel."""
    return ((_GROUP, member.group_id) if member.group_id is not None
            else (_CHANNEL, member.provider_channel_id))


def _ids_of(key: tuple) -> tuple:
    """(provider_channel_id, group_id) of a refresh key, for a member row."""
    return (key[1], None) if key[0] == _CHANNEL else (None, key[1])


def _judged(owner: Owner, row_ids, group_ids) -> tuple:
    """({channel row id: Verdict}, {group id: Verdict}) for what a set lists. A collection
    that is on the IPTV output as a category is judged against that category's bar, which is
    the output's to set (dynamic_categories.verdicts()), so a channel under it is held and a
    player is not sent it; one that is not on the output has no bar and everything it lists is
    in. Under the bar or waiting, a channel is still in the collection and still checked."""
    from .dynamic_categories import Verdict, bar_of, group_verdicts, verdicts
    if owner.kind != OF_COLLECTION:
        raise ValueError(f'unknown member owner kind {owner.kind!r}')
    dyn = OutputDynamicCategory.query.filter_by(collection_id=owner.id).first()
    if dyn is None:
        return {cid: Verdict(DYNAMIC_IN) for cid in row_ids}, {gid: Verdict(DYNAMIC_IN) for gid in group_ids}
    bar = bar_of(dyn)
    return verdicts(bar, {cid: None for cid in row_ids}), group_verdicts(bar, group_ids)


def _refresh_one(owner: Owner, trigger: str, label: str, ctx, bounds: dict):
    """One set's refresh, as one retried unit: read the search's whole result, judge every
    member against it, write what changed and one history line. A run that changes nothing
    writes only when it ran. None when the set is gone."""
    from .accounts import channel_unlisted
    from .channel_search import GRAIN_CHANNELS, SearchStateError, matching_channels, matching_group_rows

    @retry_on_locked()
    def _run_and_commit():
        dyn = _settings_of(owner)
        if dyn is None:
            db.session.rollback()
            return None
        now = datetime.utcnow()
        out = Refreshed(owner)
        try:
            if not dyn.search_params:
                # A collection filled only by hand: nothing is searched for, and what it
                # holds is what its owner added.
                found, found_groups = [], []
            else:
                state = parse_search(dyn.search_params)
                if state.grain != GRAIN_CHANNELS:
                    raise SearchStateError('it is not a Channels search')
                found = matching_channels(state, ctx)
                # A group the search returns is a member when it stands in for its channels:
                # with "Show group members as their own rows" off, the search answers a folded
                # channel with its group's row. With it on, each channel is a row of its own
                # and a group comes only by hand, so a set never gains a group beside its
                # channels unasked (DESIGN-output-feed.md 17.13).
                found_groups = [] if 'showmembers' in state.standing else matching_group_rows(state, ctx)
        except SearchStateError as exc:
            # Nothing is judged against a search that cannot be run: every channel stays where
            # it was, and the set's page says why.
            out.error = f'Its saved search cannot be run: {exc}'[:255]
            dyn.refresh_error = out.error
            dyn.refreshed_at, dyn.refresh_trigger, dyn.refresh_waiting = now, trigger, None
            # What it holds is still judged by the bars of the owner's own categories it is in.
            out.listed = collection_changed(owner.id)
            db.session.commit()
            return out
        # (owner, provider_channel_id) and (owner, group_id) are each UNIQUE.
        members = {_member_key(m): m for m in OutputDynamicMember.query.filter(owner.owns(OutputDynamicMember))}
        before = dyn.refreshed_at or now
        listed = {}
        # {channel key: the row the search answered with}: the provider channel's lead carrier,
        # which a bar judges it by and a history row links to.
        shown = {}
        gone_from_provider = set()
        for row in found:
            if row.provider_channel_id is None:
                continue    # a row the fold has not stamped yet: the next refresh has it
            key = (_CHANNEL, row.provider_channel_id)
            shown[key] = row.id
            if channel_unlisted(row, bounds):
                gone_from_provider.add(key)
            else:
                listed[key] = row.name
        # What the owner added by hand is in whatever the search says, while it exists: a
        # channel as long as its provider lists it, a channel group as long as it is a group.
        for gid, name in found_groups:
            listed[(_GROUP, gid)] = name
        by_hand = [key for key, m in members.items()
                   if m.added_at is not None and key not in listed and key not in gone_from_provider]
        for chunk in _chunks(i for kind, i in by_hand if kind == _CHANNEL):
            for row in (db.session.query(Channel.id, Channel.name, Channel.account_id, Channel.last_seen_at,
                                         ProviderChannel.id.label('pc'))
                        .join(ProviderChannel, ProviderChannel.lead_channel_id == Channel.id)
                        .filter(ProviderChannel.id.in_(chunk))):
                key = (_CHANNEL, row.pc)
                shown.setdefault(key, row.id)
                if channel_unlisted(row, bounds):
                    gone_from_provider.add(key)
                else:
                    listed[key] = row.name
        for chunk in _chunks(i for kind, i in by_hand if kind == _GROUP):
            for gid, name in db.session.query(ChannelGroup.id, ChannelGroup.name).filter(ChannelGroup.id.in_(chunk)):
                listed[(_GROUP, gid)] = name
        # The members the set no longer lists and that have not been written as such yet:
        # their names for the history line, and whether the provider stopped listing them.
        moving_out = [key for key, m in members.items()
                      if key not in listed and (m.state != DYNAMIC_NO_MATCH or m.sent)]
        names = {key: name for key, name in listed.items() if key in members}
        for chunk in _chunks(i for kind, i in moving_out if kind == _CHANNEL):
            for row in (db.session.query(Channel.id, Channel.name, Channel.account_id, Channel.last_seen_at,
                                         ProviderChannel.id.label('pc'))
                        .join(ProviderChannel, ProviderChannel.lead_channel_id == Channel.id)
                        .filter(ProviderChannel.id.in_(chunk))):
                key = (_CHANNEL, row.pc)
                names[key] = row.name
                shown.setdefault(key, row.id)
                if channel_unlisted(row, bounds):
                    gone_from_provider.add(key)
        for chunk in _chunks(i for kind, i in moving_out if kind == _GROUP):
            for gid, name in db.session.query(ChannelGroup.id, ChannelGroup.name).filter(ChannelGroup.id.in_(chunk)):
                names[(_GROUP, gid)] = name
        by_row = {shown[key]: key for key in listed if key[0] == _CHANNEL}
        row_verdicts, group_verdicts = _judged(owner, list(by_row), [i for kind, i in listed if kind == _GROUP])
        verdicts = {by_row[cid]: v for cid, v in row_verdicts.items()}
        verdicts.update(((_GROUP, gid), v) for gid, v in group_verdicts.items())

        changes = []
        for key, name in listed.items():
            if key in members:
                continue
            verdict = verdicts[key]
            is_in = verdict.state == DYNAMIC_IN
            provider_channel_id, group_id = _ids_of(key)
            channel_id = shown.get(key)
            # provider-channel-write-ok: a set member's pointer, not a channel row's
            db.session.add(OutputDynamicMember(provider_channel_id=provider_channel_id, group_id=group_id,
                                               state=verdict.state, reason=verdict.reason, state_since=now,
                                               first_matched_at=now, last_matched_at=now, sent=is_in,
                                               **owner.key()))
            changes.append((DYNAMIC_CHANGE_JOINED if is_in else _HELD_KIND[verdict.state], channel_id, name,
                            verdict.reason, group_id))
        for key, member in members.items():
            _pc, group_id = _ids_of(key)
            # The row a history line links to: the channel's lead carrier, None with none.
            channel_id = shown.get(key)
            if key in listed:
                target, reason = verdicts[key].state, verdicts[key].reason
            else:
                target = DYNAMIC_NO_MATCH
                if member.state == DYNAMIC_NO_MATCH and not member.sent:
                    # Written as no match already and not looked up again above (moving_out),
                    # so the reason it was given stands.
                    reason = member.reason
                elif group_id is not None:
                    reason = REASON_GROUP_NO_MATCH
                elif key in gone_from_provider or member.added_at is not None:
                    # One added by hand leaves only when no account lists it any more.
                    reason = REASON_UNLISTED
                else:
                    reason = REASON_NO_MATCH
            was = member.state
            moved = was != target
            if moved:
                if target == DYNAMIC_NO_MATCH:
                    # The last refresh that still found it.
                    member.last_matched_at = before
                member.state, member.reason, member.state_since = target, reason, now
            elif member.reason != reason:
                # The same state for a new reason (a score that moved further under): the page
                # says the current one, and nothing joined or left.
                member.reason = reason
            sent = _sent(member)
            if sent != member.sent:
                kind, why = _sent_change(member, sent, was)
                changes.append((kind, channel_id, names.get(key), why, group_id))
                member.sent = sent
            elif moved and target != DYNAMIC_IN:
                # A state it moved to while not sent.
                changes.append((_HELD_KIND[target], channel_id, names.get(key), reason, group_id))
        if changes:
            _write_change(owner, now, trigger, label, changes)
            _stamp_changed([owner], now)
        dyn.refreshed_at, dyn.refresh_trigger = now, trigger
        dyn.refresh_waiting = dyn.refresh_error = None
        # The owner's own categories it is in follow, in the same commit (D24).
        out.listed = collection_changed(owner.id)
        db.session.commit()
        out.changes = changes
        out.joined = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_JOINED)
        out.left = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_LEFT)
        out.no_longer_match = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_NO_MATCH)
        out.under_bar = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_UNDER)
        out.waiting = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_WAITING)
        out.held = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_HELD)
        out.unheld = sum(1 for c in changes if c[0] == DYNAMIC_CHANGE_UNHELD)
        return out

    return _run_and_commit()


# ── History ────────────────────────────────────────────────────────────────────────────────

#: How long a history line is kept (17.11).
HISTORY_KEEP_DAYS = 90
#: What happened to a channel in a history line, in words, by its kind.
CHANGE_WORDS = {DYNAMIC_CHANGE_JOINED: 'Joined', DYNAMIC_CHANGE_LEFT: 'Left',
                DYNAMIC_CHANGE_HELD: 'Held back', DYNAMIC_CHANGE_UNHELD: 'No longer held back',
                DYNAMIC_CHANGE_UNDER: 'Under the bar', DYNAMIC_CHANGE_WAITING: 'Waiting for a check',
                DYNAMIC_CHANGE_NO_MATCH: 'No longer matches'}


def history(owner: Owner, limit: int = 30) -> tuple:
    """(the newest `limit` history lines of a set, how many it has in all). Two queries."""
    q = OutputCategoryChange.query.filter(owner.owns(OutputCategoryChange))
    lines = q.order_by(OutputCategoryChange.at.desc(), OutputCategoryChange.id.desc()).limit(limit).all()
    return lines, q.count()


#: The kinds a history line keeps no count of its own for.
_COUNTED_FROM_ROWS = (DYNAMIC_CHANGE_UNDER, DYNAMIC_CHANGE_HELD, DYNAMIC_CHANGE_UNHELD)


def row_counts(change_ids) -> dict:
    """{(history line id, kind): how many channels it names}, for the kinds the line itself
    has no count of (_COUNTED_FROM_ROWS). One grouped query."""
    ids = list(change_ids)
    if not ids:
        return {}
    row = OutputCategoryChangeRow
    return {(change_id, kind): n for change_id, kind, n in
            db.session.query(row.change_id, row.kind, db.func.count(row.id))
            .filter(row.change_id.in_(ids), row.kind.in_(_COUNTED_FROM_ROWS))
            .group_by(row.change_id, row.kind)}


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

def _member_feed_ids(members) -> list:
    """The feed ids of member rows, given as (id, group_id) pairs."""
    from .output_feed import feed_id_for_dynamic
    return [feed_id_for_dynamic(i, group=group_id is not None) for i, group_id in members]


def forget_channels(channel_ids, reason: str = REASON_DELETED, last_rows_of=None) -> int:
    """Channel rows are being deleted. A member is a provider channel, so it goes only when
    these are the last rows of its stream (provider_channels.losing_last_carrier()): then a
    `deleted` history line is written in each category where one was sent, its member rows are
    deleted and the members' feed ids are taken out of every login's channel list (17.12). A
    member another account still carries stays, and shows as that account's row from the
    fold's next recompute. channels.id is reused, so every history row of these rows keeps its
    name and loses its id, whether or not a member went. Called inside the unit that deletes
    the channels, while their rows still exist; mutates without committing. `last_rows_of` is
    the caller's own answer to which provider channels lose their last row, when it has
    asked already. How many member rows went."""
    from .provider_channels import losing_last_carrier
    ids = sorted(set(channel_ids))
    for chunk in _chunks(ids):
        OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.channel_id.in_(chunk)).update(
            {OutputCategoryChangeRow.channel_id: None}, synchronize_session=False)
    if last_rows_of is None:
        last_rows_of = losing_last_carrier(ids)
    return forget_provider_channels(last_rows_of, reason)


def forget_provider_channels(provider_channel_ids, reason: str = REASON_DELETED) -> int:
    """The members of provider channels that no account carries any more, or that no longer
    exist: forget_channels()'s second half, and what the fold's recompute calls for a
    provider channel it removed (output_feed.provider_channels_changed()). The history line
    names each by its lead carrier while that row still exists. Mutates without committing.
    How many member rows went."""
    from .output_feed import forget_lineup_ids
    gone = []
    for chunk in _chunks(provider_channel_ids):
        gone += OutputDynamicMember.query.filter(OutputDynamicMember.provider_channel_id.in_(chunk)).all()
    if not gone:
        return 0
    names = {}
    for chunk in _chunks(m.provider_channel_id for m in gone if m.sent):
        names.update(db.session.query(ProviderChannel.id, Channel.name)
                     .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
                     .filter(ProviderChannel.id.in_(chunk)).all())
    now = datetime.utcnow()
    by_cat = {}
    for member in gone:
        if member.sent:
            # With no id: the channel is gone when this commits.
            by_cat.setdefault(owner_of(member), []).append(
                (DYNAMIC_CHANGE_LEFT, None, names.get(member.provider_channel_id) or 'A channel that was deleted',
                 reason, None))
    for owner, changes in sorted(by_cat.items()):
        _write_change(owner, now, DYNAMIC_TRIGGER_DELETED, '', changes)
    _stamp_changed(by_cat, now)
    forget_lineup_ids(_member_feed_ids((m.id, m.group_id) for m in gone))
    for member in gone:
        db.session.delete(member)
    return len(gone)


def forget_groups(group_ids, reason: str = REASON_DELETED) -> int:
    """Channel groups are being deleted: write a `deleted` history line in each category where
    one was sent, then delete their member rows and take the members' feed ids out of every
    login's channel list (17.12, 17.13). A history row keeps the group's name; its `group_id`
    stays only as the mark that the row was a group, and is never joined to a group, since a
    group's id can be issued again. Called inside the unit that deletes the groups, while their
    rows still exist; mutates without committing. How many member rows went."""
    from .output_feed import forget_lineup_ids
    ids = sorted(set(group_ids))
    if not ids:
        return 0
    gone = OutputDynamicMember.query.filter(OutputDynamicMember.group_id.in_(ids)).all()
    if not gone:
        return 0
    names = dict(db.session.query(ChannelGroup.id, ChannelGroup.name).filter(ChannelGroup.id.in_(ids)).all())
    now = datetime.utcnow()
    by_cat = {}
    for member in gone:
        if member.sent:
            by_cat.setdefault(owner_of(member), []).append(
                (DYNAMIC_CHANGE_LEFT, None, names.get(member.group_id) or f'merged channel #{member.group_id}',
                 reason, member.group_id))
    for owner, changes in sorted(by_cat.items()):
        _write_change(owner, now, DYNAMIC_TRIGGER_DELETED, '', changes)
    _stamp_changed(by_cat, now)
    forget_lineup_ids(_member_feed_ids((m.id, m.group_id) for m in gone))
    for member in gone:
        db.session.delete(member)  # hidden-recompute-ok: a category's member row, which protects no channel from hiding (17.5)
    return len(gone)


def _carry_answers(keep: OutputDynamicMember, going: OutputDynamicMember) -> None:
    """Give `keep` what a person answered on `going`, a row of the same collection about to
    be deleted because both are one channel now. Between "added by hand" and "left out" the
    most recent answer wins; an "added by hand" that loses is still kept under it, as
    set_left_out() keeps it, so putting the channel back finds it. A health check or a
    playing switch that is off on either stays off. No commit."""
    answers = [(m.left_out_at or m.added_at, m.left_out_at is not None)
               for m in (keep, going) if m.left_out_at or m.added_at]
    if answers:
        at, out = max(answers)
        keep.left_out_at = at if out else None
    keep.added_at = keep.added_at or going.added_at
    keep.check_off_at = keep.check_off_at or going.check_off_at
    keep.output_off_at = keep.output_off_at or going.output_off_at


def carry_member(old_provider_channel_id: int, new_provider_channel_id: int, why: str = REASON_REPLACED,
                 label: str = 'a channel was replaced') -> int:
    """A provider channel's place went to another: a channel replaced by its successor, or one
    merged into another by the fold (repoint_merged()). Each of its member rows moves to the
    new channel, so the feed id a player has keeps playing (17.4), unless the new channel
    already has a row in that category, which is then the one kept: it takes what a person
    answered on the old one (_carry_answers()), the old row goes, and when
    a player was sent it the category's history says it left and why. Mutates without
    committing: called inside the replacement's own unit. How many rows moved or went."""
    from .output_feed import forget_lineup_ids
    if old_provider_channel_id is None or new_provider_channel_id is None \
            or old_provider_channel_id == new_provider_channel_id:
        return 0
    old = OutputDynamicMember.query.filter(
        OutputDynamicMember.provider_channel_id == old_provider_channel_id).all()
    if not old:
        return 0
    have = {owner_of(m): m for m in OutputDynamicMember.query.filter(
        OutputDynamicMember.provider_channel_id == new_provider_channel_id)}
    # The row the old channel showed as. A channel the fold merged has given its rows to the
    # new one by now, so the line then names the channel it became, which is the same stream.
    lead = (db.session.query(Channel.id, Channel.name)
            .join(ProviderChannel, ProviderChannel.lead_channel_id == Channel.id)
            .filter(ProviderChannel.id.in_([old_provider_channel_id, new_provider_channel_id]))
            .order_by(ProviderChannel.id != old_provider_channel_id).first())
    now = datetime.utcnow()
    dropped = []
    for member in old:
        kept = have.get(owner_of(member))
        if kept is not None:
            _carry_answers(kept, member)
            if member.sent:
                _write_change(owner_of(member), now, DYNAMIC_TRIGGER_EDIT, label,
                              [(DYNAMIC_CHANGE_LEFT, lead.id if lead else None,
                                lead.name if lead else 'A channel that was merged into another', why, None)])
            dropped.append((member.id, None))
            db.session.delete(member)
        else:
            member.provider_channel_id = new_provider_channel_id  # provider-channel-write-ok: a dynamic member's pointer, not a channel row's
    if dropped:
        forget_lineup_ids(_member_feed_ids(dropped))
    return len(old)


def repoint_merged(merges: dict) -> int:
    """Two provider channels became one (`merges` is {merged id: the id it became}): every
    member of a merged one follows it, by carry_member()'s rule. Called by the fold's
    recompute in its own transaction; no commit. How many member rows moved or went."""
    return sum(carry_member(old, new, why=REASON_MERGED, label='two channels turned out to be one stream')
               for old, new in sorted(merges.items()))


def sweep_gone() -> int:
    """Delete every member row whose channel or channel group no longer exists: reconcile()'s
    second net behind forget_channels() and forget_groups(), for a delete path that missed
    them. A channel member is gone when its provider channel is, or when no channel row names
    it. Mutates without committing. How many it deleted, each one named in a WARNING since
    it is a missed teardown."""
    from .output_feed import forget_lineup_ids
    carried = (db.session.query(Channel.id)
               .filter(Channel.provider_channel_id == OutputDynamicMember.provider_channel_id).exists())
    gone = (db.session.query(OutputDynamicMember.id, OutputDynamicMember.provider_channel_id,
                             OutputDynamicMember.group_id)
            .filter(OutputDynamicMember.provider_channel_id.isnot(None), ~carried).all())
    gone += (db.session.query(OutputDynamicMember.id, OutputDynamicMember.provider_channel_id,
                              OutputDynamicMember.group_id)
             .outerjoin(ChannelGroup, ChannelGroup.id == OutputDynamicMember.group_id)
             .filter(OutputDynamicMember.group_id.isnot(None), ChannelGroup.id.is_(None)).all())
    if not gone:
        return 0
    forget_lineup_ids(_member_feed_ids((i, g) for i, _c, g in gone))
    for chunk in _chunks(i for i, _c, _g in gone):
        OutputDynamicMember.query.filter(OutputDynamicMember.id.in_(chunk)).delete(synchronize_session=False)
    log.warning('%d channels and merged channels in channel collections no longer exist and '
                'were not taken out when they were deleted; taken out now: %s', len(gone),
                ', '.join(f'merged channel {g}' if g is not None else f'provider channel {c}' for _i, c, g in gone[:20]))
    return len(gone)


def forget_owner(owner: Owner) -> int:
    """A set is being deleted: its member rows and its history go with it. Called inside the
    delete's own unit; mutates without committing. A caller whose members are on the IPTV
    output takes their feed ids out of the logins' channel lists itself, before this. How
    many members a player, or the collection, was holding."""
    held = OutputDynamicMember.query.filter(owner.owns(OutputDynamicMember),
                                            OutputDynamicMember.sent.is_(True)).count()
    lines = db.session.query(OutputCategoryChange.id).filter(owner.owns(OutputCategoryChange))
    OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.change_id.in_(lines.scalar_subquery())).delete(
        synchronize_session=False)
    OutputCategoryChange.query.filter(owner.owns(OutputCategoryChange)).delete(synchronize_session=False)
    OutputDynamicMember.query.filter(owner.owns(OutputDynamicMember)).delete(synchronize_session=False)
    return held


# ── Channel collections ────────────────────────────────────────────────────────────────────

def check_name(collection_name: str) -> str:
    """The name a collection's health check carries on the Jobs page, in alerts and in the log."""
    return f'{collection_name or "Channel collection"} - health check'[:512]


def clean_name(name, except_id: int = None) -> str:
    """`name` trimmed, for a collection. Raises Refused for an empty one, one too long, or one
    another collection already has: Search picks a collection by its name."""
    name = ' '.join(str(name or '').split())
    if not name:
        raise Refused('Give the channel collection a name.')
    if len(name) > NAME_MAX:
        raise Refused(f'A name is at most {NAME_MAX} characters.')
    clash = ChannelCollection.query.filter(db.func.lower(ChannelCollection.name) == name.lower())
    if except_id is not None:
        clash = clash.filter(ChannelCollection.id != except_id)
    if clash.first() is not None:
        raise Refused(f'There is already a channel collection called "{name}". Pick another name.', 409)
    return name


def get_collection(collection_id: int):
    """The collection, or Refused 404."""
    coll = db.session.get(ChannelCollection, collection_id)
    if coll is None:
        raise Refused(_GONE, 404)
    return coll


def make_collection(name, raw_params: str = None, channel_ids=None, delete_at: datetime = None,
                    carrying: str = '', profile_id: int = None, daily: bool = True, by: str = BY_YOU) -> dict:
    """Make a channel collection and its one health check: filled by the search `raw_params`,
    by the channel rows `channel_ids` added by hand, both, or neither (an empty one a person
    fills from Search next, DESIGN-collections.md D18). `carrying` names the game the channels
    were picked for, for the history. Its check runs on the health check profile `profile_id`
    (None is the default), every day in the maintenance window unless `daily` is False: then it
    has no schedule until one is set. The collection and its check are made in one unit; the
    first refresh runs right after, in the request. Raises Refused."""
    from .check_window import next_occurrence_start
    from .config import load_config
    params = None
    if raw_params:
        _state, params = clean_search(raw_params, 'channel collection')
    ids = sorted({int(i) for i in channel_ids or ()})
    ct_cfg = load_config().get('channel_testing', {})

    @retry_on_locked()
    def _make_and_commit():
        cleaned = clean_name(name)
        now = datetime.utcnow()
        coll = ChannelCollection(name=cleaned, search_params=params, created_at=now, changed_at=now,
                                 delete_at=delete_at)
        db.session.add(coll)
        db.session.flush()
        # Its one health check, made with it and deleted with it. Every day in the maintenance
        # window needs no scheduler entry (check_window's dispatcher starts it), so the whole
        # of it is this row.
        job = OnDemandTestJob(name=check_name(cleaned), collection_id=coll.id, profile_id=profile_id,
                              status=OD_JOB_STATUS_QUEUED)
        if daily:
            job.status, job.status_before_schedule = OD_JOB_STATUS_SCHEDULED, OD_JOB_STATUS_QUEUED
            job.recurring = job.recur_use_window = True
            job.recur_day, job.recur_paused = 0, False
            job.scheduled_start_time = next_occurrence_start(ct_cfg, job, now)
        db.session.add(job)
        db.session.commit()
        return coll.id, cleaned, job.id

    collection_id, cleaned, job_id = _make_and_commit()
    if delete_at is not None:
        from .scheduler import schedule_group_deletes
        schedule_group_deletes()
    owner = of_collection(collection_id)
    made = {'id': collection_id, 'name': cleaned, 'job_id': job_id}
    if ids:
        made['added'] = add_channels(owner, ids, carrying, by)
    if params or not ids:
        made['refresh'] = refresh_now(owner, 'made' if by == BY_YOU else f'made by {by}')
    else:
        made['refresh'] = made['added'].get('refresh', {'queued': False})
    return made


def make_from_members(cleaned: str, members, now: datetime, delete_at: datetime = None):
    """A collection called `cleaned` (from clean_name()) holding a merged channel's `members`
    (ChannelGroupMember rows, each with a channel), added by hand, each with the Health check
    switch it had. For a move out of a merged channel (app/group_moves.py), which gives it its
    check: flushed in the caller's unit and never committed here. The refresh after the commit
    moves them in and writes the history line."""
    coll = ChannelCollection(name=cleaned, created_at=now, changed_at=now, delete_at=delete_at)
    db.session.add(coll)
    db.session.flush()
    for m in members:
        db.session.add(OutputDynamicMember(
            # provider-channel-write-ok: a set member's pointer, not a channel row's
            collection_id=coll.id, provider_channel_id=m.provider_channel_id, state=DYNAMIC_NO_MATCH,
            state_since=now, first_matched_at=now, sent=False, added_at=now,
            check_off_at=None if m.test_enabled else now))
    return coll


def rename_collection(collection_id: int, name) -> dict:
    """Rename a collection; its check's name follows, and so does the name of the category it
    is on the IPTV output as when that category takes the collection's name
    (dynamic_categories.follow_rename(), D12). A name that category could not take is refused
    whole. Its own commit. Raises Refused."""
    from .dynamic_categories import follow_rename

    @retry_on_locked()
    def _rename_and_commit():
        coll = get_collection(collection_id)
        cleaned = clean_name(name, except_id=collection_id)
        try:
            follow_rename(collection_id, cleaned)
        except Refused:
            db.session.rollback()
            raise
        coll.name = cleaned
        job = check_job(of_collection(collection_id))
        if job is not None:
            job.name = check_name(cleaned)
        db.session.commit()
        return cleaned

    return {'id': collection_id, 'name': _rename_and_commit()}


def set_collection_search(collection_id: int, raw_params, by: str = BY_YOU) -> dict:
    """Give a collection a saved search, replace the one it has, or take it away (nothing sent):
    with none it holds only what its owner added by hand. Its own commit, then a refresh.
    Raises Refused."""
    params = None
    if raw_params:
        _state, params = clean_search(raw_params, 'channel collection')

    @retry_on_locked()
    def _store_and_commit():
        coll = get_collection(collection_id)
        coll.search_params = params
        coll.refresh_error = None
        db.session.commit()
        return coll.name or ''

    name = _store_and_commit()
    label = 'its search was changed' if params else 'its search was taken away'
    if by != BY_YOU:
        label += f' by {by}'
    return {'name': name, 'refresh': refresh_now(of_collection(collection_id), label)}


def set_delete_at(collection_id: int, when) -> dict:
    """Set, move or clear a collection's delete date: THE only writer of
    ChannelCollection.delete_at, reached only from a person's action. Its own commit."""
    @retry_on_locked()
    def _set_and_commit():
        coll = get_collection(collection_id)
        moved = coll.delete_at != when
        if moved:
            coll.delete_at = when
            db.session.commit()
        else:
            db.session.rollback()
        return moved

    return {'id': collection_id, 'moved': _set_and_commit()}


def delete_collection(collection_id: int, off_output: bool = False) -> dict:
    """Delete a collection with everything making it acquired: its members, its history, its
    health check and that check's schedule, runs and tests. Raises Refused while its check is
    running, as a group's delete does: cascading through a live run is not safe.

    One that is on the IPTV output is deleted only with `off_output`, the caller's word that
    the person was asked and told which category goes (DESIGN-collections.md 6); without it
    the refusal names the category. The same goes for the owner's own categories it was put in:
    it leaves them, and they stay. The category is taken off first, in its own commit
    (dynamic_categories.take_off_output()), after the running check has been asked about, so
    the only half-done state is a collection that is off the output and still there. Then the
    collection's own commit; the check's screenshot files are unlinked once it has landed."""
    from .channel_groups import teardown_test_job
    from .dynamic_categories import category_of, take_off_output
    from .fmt_utils import join_labels
    from .output_listings import categories_of_collection, forget_collection as forget_listings
    get_collection(collection_id)
    job = check_job(of_collection(collection_id))
    on = category_of(collection_id)
    category = (on[0].name or '') if on is not None else None
    inside = [name for _id, name, _hidden in categories_of_collection(collection_id)]
    running = job is not None and job.status == OD_JOB_STATUS_RUNNING
    db.session.rollback()
    if running:
        raise Refused('Its health check is running. Stop the check, or let it finish, then '
                      'delete the channel collection.', 409)
    if category is not None:
        if not off_output:
            raise Refused(f'It is on the IPTV output as the category "{category}". Deleting it takes '
                          'that category off the output too.', 409)
        take_off_output(collection_id)
    elif inside and not off_output:
        raise Refused(f'It is in {join_labels([chr(34) + n + chr(34) for n in inside])} on the IPTV output. '
                      'Deleting it takes its channels out of there too.', 409)

    @retry_on_locked()
    def _delete_and_commit():
        coll = get_collection(collection_id)
        owner = of_collection(collection_id)
        name = coll.name or ''
        job = check_job(owner)
        shots = []
        if job is not None:
            if job.status == OD_JOB_STATUS_RUNNING:
                db.session.rollback()
                raise Refused('Its health check is running. Stop the check, or let it finish, then '
                              'delete the channel collection.', 409)
            shots = teardown_test_job(job)
            db.session.delete(job)
        forget_listings(collection_id)
        held = forget_owner(owner)
        db.session.delete(coll)
        db.session.commit()
        return name, held, shots

    name, held, shots = _delete_and_commit()
    if inside:
        # The delete sweep has no request behind it to drop the kept channel lists.
        from .output_feed import forget_answers
        forget_answers()
    if shots:
        from .recorder import delete_files
        delete_files(shots)
    return {'id': collection_id, 'name': name, 'channels': held, 'category': category, 'inside': inside}


def delete_due(now: datetime) -> dict:
    """The delete sweep's half for collections (scheduler.schedule_group_deletes()): every
    collection whose delete date has come is deleted through delete_collection(). One whose
    check is running waits for the next sweep, and a delete that fails is logged and does not
    stop the ones after it. Returns {'deleted': [ids], 'waiting': [ids], 'failed': [ids]}."""
    out = {'deleted': [], 'waiting': [], 'failed': []}
    due = [cid for (cid,) in db.session.query(ChannelCollection.id).filter(
        ChannelCollection.delete_at.isnot(None), ChannelCollection.delete_at <= now)
        .order_by(ChannelCollection.delete_at, ChannelCollection.id)]
    db.session.rollback()
    for cid in due:
        try:
            done = delete_collection(cid, off_output=True)
        except Refused as exc:
            if exc.status == 409:
                out['waiting'].append(cid)
            else:
                out['failed'].append(cid)
                log.warning('Channel collection %d is due to be deleted and was not: %s', cid, exc.message)
            continue
        except SQLAlchemyError:
            db.session.rollback()
            out['failed'].append(cid)
            log.exception('Channel collection %d is due to be deleted and deleting it failed; the next '
                          'sweep tries again', cid)
            continue
        out['deleted'].append(cid)
        log.info('Channel collection "%s" (id %d) and its health check were deleted: its delete date '
                 'had come', done['name'], cid)
    return out
