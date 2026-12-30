"""A channel collection on the IPTV output: a category built on a collection
(dev/docs/DESIGN-collections.md D5, 6, dev/changelog/2262; the output's side is
DESIGN-output-feed.md 17).

Such a category is an `output_categories` row of origin `dynamic` with one settings row beside
it (`output_dynamic_categories`) naming the collection. The duties are split. The collection
(app/channel_collections.py) owns the saved search, what was added and left out by hand, the
channels it holds, the history, and the health check with its schedule and a channel's Health
check switch. This module keeps what is the IPTV output's own, and is the only writer of it:

- Which collection is on the output, and off again: `put_on_output()`, `forget_category()`
  (inside output_arrangement.delete_category()'s unit), `make()` for a new collection that goes
  straight on. One collection is on the output as at most one category.
- How the category is named (`set_name_follows()`, `renamed()`, `follow_rename()`): the same
  as its collection, following a rename, or a name of its own (D12).
- The order a player gets its channels in (`set_sort()`).
- The bar (`Bar`, `judge()`, `set_bar()`): whether a channel the collection holds is good
  enough to send. `verdicts()` and `group_verdicts()` are what the collection's refresh asks
  for, and a channel under the bar stays in the collection and stays checked.
- A channel's On the output switch (`set_output_off()`, D20): off, players stop getting the
  channel from this category, and it stays in the collection.
- What a player is sent and what a tune-in is told (`sent_filter()`, `on_output()`,
  `output_member()`, `why_not_sent()`).

A member row's id is the channel's feed id in the category, so the rows are the collection's
and are never copied: a collection put on the output, taken off and put on again sends the
same ids. A channel member is a provider channel, never one account's row of it
(`OutputDynamicMember.provider_channel_id`, dev/changelog/2036).

A group member is served as one channel that plays the group's best member and fails over
(output_feed.KIND_DYNAMIC_GROUP); the bar judges it by the channel `serving_channels()` gives
for it. The group's own `in_guide` and `on_output` are its guide row's and are never read
here, and neither the bar nor the switch is ever read as whether a channel is in the
collection."""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from . import db
from .channel_collections import (REASON_LEFT_OUT, REASON_MERGED, REASON_NO_MATCH, _chunks, _sent,
                                  _write_change, check_job as _owner_check_job, of_collection,
                                  refresh_now, serving_channels, unchecked_in_groups)
from .database import (DYNAMIC_IN, DYNAMIC_SORTS, DYNAMIC_TRIGGER_CHECK, DYNAMIC_TRIGGER_EDIT,
                       DYNAMIC_CHANGE_LEFT, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, OUTPUT_CATEGORY_DYNAMIC,
                       OUTPUT_SORT_ADDED, OUTPUT_SORT_NAME, OUTPUT_SORT_SCORE, TEST_STATUS_COMPLETED, Channel,
                       ChannelCollection, OutputCategory, OutputCategoryBar, OutputDynamicCategory, OutputDynamicMember)
from .db_utils import retry_on_locked
from .output_arrangement import Refused
from .json_numbers import is_whole

log = logging.getLogger(__name__)

REASON_NEVER_CHECKED = 'Never checked'
REASON_FAILED_CHECK = 'Failed its last check'
REASON_CHECKS_OFF = 'Its health checks are switched off'
REASON_NO_PICTURE = 'No check that passed has measured its picture yet'
REASON_GROUP_NOTHING = 'No channel in the merged channel can be played'
#: What a tune-in is told for a channel whose On the output switch is off (D20).
REASON_OUTPUT_OFF = 'It is turned off for players in this category'

#: The picture heights a bar can ask for (17.7).
BAR_HEIGHTS = (720, 1080, 2160)
#: The bar's parts, in the order a channel under more than one is given its reason.
PART_ALIVE = 'alive'
PART_SCORE = 'score'
PART_PICTURE = 'picture'

_NOT_HERE = 'That category is not on the IPTV output any more.'
_NOT_DYNAMIC = 'That category is not built on a channel collection.'


# ── The category and its collection ────────────────────────────────────────────────────────

def settings(category_id: int):
    """(category, its settings row) for a category built on a collection. Raises Refused."""
    cat = db.session.get(OutputCategory, category_id)
    if cat is None:
        raise Refused(_NOT_HERE, 404)
    if cat.origin != OUTPUT_CATEGORY_DYNAMIC:
        raise Refused(_NOT_DYNAMIC)
    dyn = OutputDynamicCategory.query.filter_by(category_id=category_id).first()
    if dyn is None:
        raise Refused(_NOT_HERE, 404)
    return cat, dyn


def owner_of_category(category_id: int):
    """The collection a category is built on, as the membership engine's owner. Raises
    Refused."""
    _cat, dyn = settings(category_id)
    return of_collection(dyn.collection_id)


def category_of(collection_id: int):
    """(category, its settings row) a collection is on the IPTV output as, None when it is
    not on it."""
    dyn = OutputDynamicCategory.query.filter_by(collection_id=collection_id).first()
    if dyn is None:
        return None
    cat = db.session.get(OutputCategory, dyn.category_id)
    return (cat, dyn) if cat is not None else None


def categories_by_collection(collection_ids=None) -> dict:
    """{collection id: (category id, the name a player is sent)} for the collections that are
    on the IPTV output, all of them or those in `collection_ids`. One query."""
    q = (db.session.query(OutputDynamicCategory.collection_id, OutputCategory.id, OutputCategory.name)
         .join(OutputCategory, OutputCategory.id == OutputDynamicCategory.category_id))
    if collection_ids is not None:
        ids = sorted(set(collection_ids))
        if not ids:
            return {}
        q = q.filter(OutputDynamicCategory.collection_id.in_(ids))
    return {coll_id: (cat_id, name or '') for coll_id, cat_id, name in q}


def put_on_output(collection_id: int, name=None, place: str = None, after=None) -> dict:
    """Put a collection on the IPTV output as a category (D5, D12). With no `name` the
    category takes the collection's and follows a rename of it; with one, the name is its own.
    The category, its settings and its one `dynamic` item are made in one unit
    (output_arrangement.make_category()). Nothing about the collection changes: its channels
    are sent under the ids its member rows already have. Raises Refused: for a collection that
    is gone, one already on the output, and a name another category has."""
    from .output_arrangement import PLACE_BOTTOM, make_category
    follows = name is None or not str(name).strip()
    coll = db.session.get(ChannelCollection, collection_id)
    if coll is None:
        db.session.rollback()
        raise Refused('That channel collection no longer exists.', 404)
    if follows:
        name = coll.name
    other = category_of(collection_id)
    db.session.rollback()
    if other is not None:
        # Asked before the name is: a category that takes the collection's name would otherwise
        # be refused for clashing with itself.
        raise Refused(f'That channel collection is already on the IPTV output, as the category '
                      f'"{other[0].name}".', 409)

    def _settings_row(cat):
        # Read again inside the unit: the unique index is the last word, this is its sentence.
        if db.session.get(ChannelCollection, collection_id) is None:
            raise Refused('That channel collection no longer exists.', 404)
        other = category_of(collection_id)
        if other is not None:
            raise Refused(f'That channel collection is already on the IPTV output, as the category '
                          f'"{other[0].name}".', 409)
        db.session.add(OutputDynamicCategory(category_id=cat.id, collection_id=collection_id,
                                             name_follows=follows, sort=OUTPUT_SORT_NAME, sort_dir=1))

    made = make_category(name, place=place or PLACE_BOTTOM, after=after, origin=OUTPUT_CATEGORY_DYNAMIC,
                         also=_settings_row)
    from .output_feed import forget_answers
    forget_answers()
    return {**made, 'collection_id': collection_id, 'follows': follows}


def check_name_free(name) -> str:
    """`name` cleaned, when a new category could take it. Raises Refused for an empty one and
    for one another category has or arrives with: asked before a collection is made that is
    to go straight on the output, so nothing is made that then cannot go on."""
    from .output_arrangement import _check_everyone_name, _clean, _sorted_categories
    clean = _clean(name)
    if clean is None:
        db.session.rollback()
        raise Refused('Type a name.')
    try:
        _check_everyone_name(clean, _sorted_categories())
    finally:
        db.session.rollback()
    return clean


def make(name, raw_params: str) -> dict:
    """Make a channel collection from a channel search and put it on the IPTV output, the
    category taking its name: Search's "Also put it on the IPTV output". A name a category
    already has is refused before anything is made. Two units, the collection and then the
    category; if the second is refused the collection stays, and the refusal says so. Raises
    Refused."""
    from . import channel_collections
    clean = check_name_free(name)
    made = channel_collections.make_collection(clean, raw_params)
    try:
        on = put_on_output(made['id'])
    except Refused as exc:
        raise Refused(f'The channel collection "{made["name"]}" was made, and it could not be put on '
                      f'the IPTV output: {exc.message}', exc.status) from exc
    return {'id': on['id'], 'name': on['name'], 'collection_id': made['id'], 'refresh': made.get('refresh')}


def follow_rename(collection_id: int, name: str, check_only: bool = False) -> None:
    """A collection is being renamed: the category it is on the output as takes the name too,
    when it follows the collection's (D12). Raises Refused when another category already has
    the name, so the rename is refused whole and says which. Mutates without committing,
    inside channel_collections.rename_collection()'s unit."""
    from .output_arrangement import _check_everyone_name
    found = category_of(collection_id)
    if found is None or not found[1].name_follows:
        return
    cat, _dyn = found
    # The name becomes one an IPTV player is sent, so it is held to a category name's rules (a
    # collection's own name may be longer and may carry a double quote), and the clash is asked
    # of the name as it will be stored.
    try:
        _followable(name)
        _check_everyone_name(name.strip(), OutputCategory.query.all(), except_id=cat.id)
    except Refused as exc:
        raise Refused(f'This channel collection is on the IPTV output as a category that takes its '
                      f'name. {exc.message} Give the category a name of its own first, or pick '
                      'another name.', exc.status if exc.status == 409 else 400) from exc
    if not check_only:
        cat.name = name.strip()
        cat.changed_at = datetime.utcnow()


def _followable(name) -> None:
    """Raises Refused when a collection's name cannot be a category's: the playlist an IPTV
    player reads carries a category name in double quotes, at most NAME_MAX long
    (output_arrangement.name_problem())."""
    from .output_arrangement import name_problem
    problem = name_problem(name)
    if problem:
        raise Refused(f'As a category name it would not do: {problem[:1].lower()}{problem[1:]}')


def renamed(category_id: int) -> None:
    """The category was given a name for everyone by hand: it is a name of its own from now on
    and stops following its collection (D12). Mutates without committing, inside
    output_arrangement.rename_category()'s unit."""
    dyn = OutputDynamicCategory.query.filter_by(category_id=category_id).first()
    if dyn is not None:
        dyn.name_follows = False


def set_name_follows(category_id: int) -> dict:
    """Name the category the same as its collection again, following a rename of it (D12).
    Refused when another category has the collection's name. Its own commit."""
    from .output_arrangement import _check_everyone_name

    @retry_on_locked()
    def _follow_and_commit():
        cat, dyn = settings(category_id)
        coll = db.session.get(ChannelCollection, dyn.collection_id)
        name = ((coll.name if coll is not None else '') or cat.name or '').strip()
        try:
            _followable(name)
            _check_everyone_name(name, OutputCategory.query.all(), except_id=cat.id)
        except Refused:
            db.session.rollback()
            raise
        if not dyn.name_follows or cat.name != name:
            cat.name = name
            cat.changed_at = datetime.utcnow()
        dyn.name_follows = True
        db.session.commit()
        return {'name': cat.name, 'follows': True}

    return _follow_and_commit()


def add_item(item_id: int, category_id: int, login_id=None):
    """"Move to another category", into a category built on a channel collection: the channel
    or channel group is added to that collection by hand, and stays in the category it arrived
    in as well, since a collection adds and never takes away (dev/changelog/2262). None when
    the destination is not such a category, so output_arrangement.move_item() goes on with a
    move. Raises Refused for a login's own arrangement (a collection is the same for every
    login) and for a row a collection cannot hold."""
    from . import channel_collections, output_feed as of
    from .database import OUTPUT_ITEM_ENTRY, OUTPUT_ITEM_FEED, OutputEntry, OutputItem
    from .output_arrangement import category_name
    from .output_listings import lead_channel
    dest = db.session.get(OutputCategory, category_id)
    if dest is None or dest.origin != OUTPUT_CATEGORY_DYNAMIC:
        db.session.rollback()
        return None
    _cat, dyn = settings(category_id)
    name = category_name(dest)
    item = db.session.get(OutputItem, item_id)
    if item is None:
        db.session.rollback()
        raise Refused('That channel has no place on the IPTV output any more.', 404)
    if login_id is not None:
        db.session.rollback()
        raise Refused(f'The channels of "{name}" come from a channel collection, which is the same '
                      'for every login. Arrange for Everyone to add a channel to it.')
    kind, row_id = of.decode_feed_id(item.item_id) if item.item_kind == OUTPUT_ITEM_FEED else (None, None)
    entry = db.session.get(OutputEntry, item.item_id) if item.item_kind == OUTPUT_ITEM_ENTRY else None
    if entry is not None and entry.provider_channel_id is not None:
        kind, row_id = of.KIND_LISTED, entry.provider_channel_id
    elif entry is not None and entry.group_id is not None:
        kind, row_id = of.KIND_GROUP, entry.group_id
    owner = of_collection(dyn.collection_id)
    coll = db.session.get(ChannelCollection, dyn.collection_id)
    coll_name = (coll.name if coll is not None else '') or name
    home = db.session.get(OutputCategory, item.category_id)
    stays = category_name(home) if home is not None else ''
    if kind in (of.KIND_CHANNEL, of.KIND_LISTED):
        row = of.guide_row_of(row_id) if kind == of.KIND_CHANNEL else lead_channel(row_id)
        if row is None:
            db.session.rollback()
            raise Refused('That channel is not in the TV Guide any more.' if kind == of.KIND_CHANNEL
                          else 'No account carries that channel right now.', 404)
        channel_id = row.id
        db.session.rollback()
        done = channel_collections.add_channels(owner, [channel_id])
        already = not done.get('added')
    elif kind == of.KIND_GROUP:
        db.session.rollback()
        try:
            channel_collections.add_group(owner, row_id)
            already = False
        except Refused as exc:
            if exc.status != 409:
                raise
            already = True
    else:
        db.session.rollback()
        raise Refused(f'"{name}" is built on a channel collection, which holds channels and merged '
                      'channels only. This one stays where it is.')
    return {'category': name, 'added': True, 'already': already, 'collection': coll_name, 'stays': stays,
            'home': True, 'manual': False, 'sorted': True}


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


def set_output_off(member_id: int, off: bool) -> dict:
    """Turn one channel of a category off for IPTV players, or back on (D20): the category's
    answer about players, and a person's, which no refresh, sweep or upgrade writes. Off,
    players stop getting the channel from this category; it stays in the collection and the
    collection's check still tests it. Its own commit. Raises Refused: only a channel of a
    collection that is on the output has the switch."""
    @retry_on_locked()
    def _set_and_commit():
        member = output_member(member_id)
        if member is None:
            db.session.rollback()
            raise Refused('That channel is not in a category on the IPTV output any more.', 404)
        moved = (member.output_off_at is not None) != off
        if moved:
            member.output_off_at = datetime.utcnow() if off else None
            db.session.commit()
        else:
            db.session.rollback()
        return member.collection_id, moved

    collection_id, moved = _set_and_commit()
    if moved:
        from .output_feed import forget_answers
        forget_answers()
    return {'collection_id': collection_id, 'output_off': off, 'moved': moved}


# ── The bar ────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Bar:
    """What a match must clear to be in its category (17.7). Each part is optional; with none
    of them every match is in and nothing is judged."""
    alive: bool = False
    min_score: int = None
    min_height: int = None

    @property
    def set(self) -> bool:
        return bool(self.alive or self.min_score is not None or self.min_height is not None)

    def words(self) -> list:
        """Its parts as short phrases, in the bar's order."""
        out = ['passed its last health check'] if self.alive else []
        if self.min_score is not None:
            out.append(f'score at least {self.min_score}')
        if self.min_height is not None:
            out.append(f'{self.min_height}p or higher')
        return out


def bar_of(dyn) -> Bar:
    """A category's bar from its settings row. A stored height that is not one a bar can ask
    for is read as no picture part."""
    height = dyn.bar_min_height if dyn.bar_min_height in BAR_HEIGHTS else None
    return Bar(alive=bool(dyn.bar_alive), min_score=dyn.bar_min_score, min_height=height)


def picture_height(resolution):
    """720 from '1280x720'; None for a resolution that was not measured or cannot be read."""
    try:
        return int(str(resolution or '').lower().split('x')[1])
    except (IndexError, ValueError):
        return None


@dataclass(frozen=True)
class Verdict:
    """Where one matching channel stands against a bar: its state, the reason stored with it
    (the first part it misses, in the bar's order), and every part it misses with its words."""
    state: str
    reason: str = None
    misses: dict = field(default_factory=dict)


def judge(bar: Bar, test_enabled: bool, score: int, last, last_pass, own_score: bool = True) -> Verdict:
    """Judge one matching channel (17.7). `last` is its latest check that measured something,
    whichever check ran it, and `last_pass` its latest that passed (test_lookup.
    latest_finished_tests_by_channel()); `score` is channel_groups.effective_score(),
    and `own_score` False when the channel has no health score for it to be. A reason
    is stored, so it names no time: the page shows when the check was, in the display timezone
    of the day it is read. A channel that cannot be judged waits and is never under the bar:
    one never measured, one whose health checks are switched off (no check will measure it
    again), and one whose picture no passing check has measured when the bar asks for one."""
    if not bar.set:
        return Verdict(DYNAMIC_IN)
    if not test_enabled:
        return Verdict(DYNAMIC_WAITING, REASON_CHECKS_OFF)
    if last is None:
        return Verdict(DYNAMIC_WAITING, REASON_NEVER_CHECKED)
    misses = {}
    if bar.alive and last.status != TEST_STATUS_COMPLETED:
        misses[PART_ALIVE] = REASON_FAILED_CHECK
    if bar.min_score is not None and score < bar.min_score:
        misses[PART_SCORE] = (f'Score {score}, the bar is {bar.min_score}' if own_score else
                              f'No health score yet, so it counts as {score}, the bar is {bar.min_score}')
    unmeasured = False
    if bar.min_height is not None:
        height = picture_height(last_pass.resolution) if last_pass is not None else None
        if height is None:
            unmeasured = True
        elif height < bar.min_height:
            misses[PART_PICTURE] = f'{height}p, the bar is {bar.min_height}p'
    if misses:
        return Verdict(DYNAMIC_UNDER_BAR, next(iter(misses.values())), misses)
    if unmeasured:
        return Verdict(DYNAMIC_WAITING, REASON_NO_PICTURE)
    return Verdict(DYNAMIC_IN)


def judging_inputs(channel_ids, bar: Bar) -> tuple:
    """(latest measuring check, latest passing check) by channel id for `channel_ids`: what
    judge() reads, in at most two grouped lookups, and none for a category with no bar."""
    if not bar.set or not channel_ids:
        return {}, {}
    from .test_lookup import latest_finished_tests_by_channel
    last = latest_finished_tests_by_channel(channel_ids)
    if bar.min_height is None:
        return last, {}
    return last, latest_finished_tests_by_channel(channel_ids, passed_only=True)


def judge_group(bar: Bar, serving, last, last_pass, checks_on: bool = True) -> Verdict:
    """judge() for a channel group, by the channel it would play from (`serving`,
    serving_channels()). A group with no channel that can be played cannot be judged, so it
    waits; with no bar it is in like any match. `checks_on` is False when that channel's
    Health check switch in the group is off (unchecked_in_groups()): no check will measure it
    there, so it waits as a channel whose own checks are off does."""
    from .channel_groups import effective_score
    if not bar.set:
        return Verdict(DYNAMIC_IN)
    if serving is None:
        return Verdict(DYNAMIC_WAITING, REASON_GROUP_NOTHING)
    return judge(bar, bool(serving.test_enabled) and checks_on, effective_score(serving), last, last_pass,
                 own_score=serving.health_score is not None)


def check_time_words(tz=None, h24=None):
    """The formatter a page names a check's time with, the display settings read once."""
    from .tz_utils import format_local, get_display_tz, is_24h
    tz = tz or get_display_tz()
    h24 = is_24h() if h24 is None else h24
    return lambda dt: format_local(dt, 'short_datetime', none_value='at an unknown time', tz=tz, h24=h24)


def check_bar(min_score, min_height) -> None:
    """Raises Refused for a bar's score or picture that is not one it can ask for."""
    if min_score is not None and not (is_whole(min_score)
                                      and 0 <= min_score <= 100):
        raise Refused('A score for the bar is a whole number from 0 to 100, or none.')
    if min_height is not None and min_height not in BAR_HEIGHTS:
        raise Refused(f'A picture for the bar is one of {", ".join(f"{h}p" for h in BAR_HEIGHTS)}, or none.')


def set_bar(category_id: int, alive: bool, min_score, min_height) -> dict:
    """Store a category's bar and judge its collection's channels against it. `min_score` is 0
    to 100 or None, `min_height` one of BAR_HEIGHTS or None. Its own commit, then a refresh of
    the collection, which is what moves channels and writes the history line. Raises Refused."""
    check_bar(min_score, min_height)

    @retry_on_locked()
    def _store_and_commit():
        cat, dyn = settings(category_id)
        dyn.bar_alive, dyn.bar_min_score, dyn.bar_min_height = bool(alive), min_score, min_height
        db.session.commit()
        return cat.name or '', dyn.collection_id

    name, collection_id = _store_and_commit()
    return {'name': name, 'refresh': refresh_now(of_collection(collection_id), 'its bar was changed')}


# ── The health check ───────────────────────────────────────────────────────────────────────

def check_job(category_id: int):
    """The health check that tests a category's channels: its collection's, None when the
    category is gone or the collection has none."""
    dyn = OutputDynamicCategory.query.filter_by(category_id=category_id).first()
    return _owner_check_job(of_collection(dyn.collection_id)) if dyn is not None else None


def check_ended() -> bool:
    """A health check run of any kind ended: ask for a refresh, since any check can move a
    channel across a bar (17.6). Does nothing when no category has a bar, whether it is built on a
    collection or the owner's own."""
    if not any(db.session.query(model.category_id).filter(db.or_(
            model.bar_alive.is_(True), model.bar_min_score.isnot(None),
            model.bar_min_height.isnot(None))).first() is not None
            for model in (OutputDynamicCategory, OutputCategoryBar)):
        return False
    from .scheduler import queue_output_categories_refresh
    return queue_output_categories_refresh(DYNAMIC_TRIGGER_CHECK, '')


def verdicts(bar: Bar, listed: dict) -> dict:
    """{channel id: Verdict} for every listed match. With no bar every one is in and nothing is
    read; otherwise one read of the channels' score columns and judging_inputs()'s lookups."""
    if not bar.set:
        return {cid: Verdict(DYNAMIC_IN) for cid in listed}
    from .channel_groups import effective_score
    last, last_pass = judging_inputs(list(listed), bar)
    out = {}
    for chunk in _chunks(listed):
        for ch in db.session.query(Channel.id, Channel.account_id, Channel.category_name,
                                   Channel.test_enabled, Channel.health_score,
                                   Channel.manual_health_adjustment).filter(Channel.id.in_(chunk)):
            out[ch.id] = judge(bar, bool(ch.test_enabled), effective_score(ch), last.get(ch.id),
                               last_pass.get(ch.id), own_score=ch.health_score is not None)
    for cid in listed:
        # A channel deleted between the search and this read: it waits, and its teardown takes
        # the row.
        out.setdefault(cid, Verdict(DYNAMIC_WAITING, REASON_NEVER_CHECKED))
    return out


def group_verdicts(bar: Bar, group_ids) -> dict:
    """{group id: Verdict} for every listed channel group, each judged by the channel it would
    play from (judge_group()). Nothing is read with no bar or no group."""
    ids = list(group_ids)
    if not bar.set or not ids:
        return {gid: Verdict(DYNAMIC_IN) for gid in ids}
    serving = serving_channels(ids)
    off = unchecked_in_groups(ids)
    last, last_pass = judging_inputs([ch.id for ch in serving.values() if ch is not None], bar)
    out = {}
    for gid in ids:
        ch = serving.get(gid)
        out[gid] = judge_group(bar, ch, last.get(ch.id) if ch is not None else None,
                               last_pass.get(ch.id) if ch is not None else None,
                               checks_on=ch is None or (gid, ch.id) not in off)
    return out


# ── The order a player gets them in ────────────────────────────────────────────────────────

def score_of(held) -> float:
    """What the Health score sort reads: a channel's own score, a merged channel's best
    channel's, None for one never scored. `held` is a Channel or a ChannelGroup whose
    memberships are loaded."""
    if isinstance(held, Channel):
        return held.health_score
    scores = [m.channel.health_score for m in held.memberships
              if m.channel is not None and m.channel.health_score is not None]
    return max(scores) if scores else None


def in_order(held: list, dyn, name_of) -> list:
    """`held`, a list of tuples that start with (member row, its Channel or ChannelGroup), in the
    order `dyn`'s sort gives a player. The channel list and the category's page both ask this, so
    the page shows the order a TV does (dev/docs/BUGS.md 2026-12-30). `name_of(tuple)` is the name
    a player is sent. One with no key (never scored) goes last either way, and ties keep name
    order. A stored sort it does not know is read as Name, with a WARNING."""
    from .output_arrangement import name_key
    sort = dyn.sort
    if sort not in DYNAMIC_SORTS:
        log.warning('IPTV output: the sort "%s" of dynamic category %d is not one ChannelBin '
                    'knows, so its channels are in name order', sort, dyn.category_id)
        sort = OUTPUT_SORT_NAME
    if sort == OUTPUT_SORT_NAME:
        def key_of(one):
            return name_key(name_of(one))
    elif sort == OUTPUT_SORT_ADDED:
        def key_of(one):
            return one[0].first_matched_at
    elif sort == OUTPUT_SORT_SCORE:
        def key_of(one):
            return score_of(one[1])
    else:
        raise ValueError(f'unknown dynamic category sort {sort!r}')
    by_name = sorted(held, key=lambda one: (name_key(name_of(one)), one[0].id))
    have = [one for one in by_name if key_of(one) is not None]
    none = [one for one in by_name if key_of(one) is None]
    have.sort(key=key_of, reverse=dyn.sort_dir < 0)
    return have + none


# ── Serving ────────────────────────────────────────────────────────────────────────────────

def on_output():
    """The predicate for a member row of a collection that is on the IPTV output. A
    collection's rows are on the output only through a category, so every read the output
    makes of the member table carries this."""
    return OutputDynamicMember.collection_id.in_(
        db.session.query(OutputDynamicCategory.collection_id).scalar_subquery())


def sent_filter():
    """The predicate for the members a player is sent: `sent_to_players()` as SQL, kept beside
    it."""
    return db.and_(on_output(), OutputDynamicMember.state == DYNAMIC_IN,
                   OutputDynamicMember.left_out_at.is_(None), OutputDynamicMember.output_off_at.is_(None))


def sent_to_players(member) -> bool:
    """Whether a player is sent this member of a collection that is on the output: it is in
    (and over the bar), not left out of the collection, and its On the output switch is on."""
    return _sent(member) and member.output_off_at is None


def output_member(member_id: int):
    """The member row a feed id names, None for an id no row has and for a row of a collection
    that is not on the IPTV output: such a feed id plays nothing and names no category."""
    member = db.session.get(OutputDynamicMember, member_id)
    if member is None or member.collection_id is None:
        return None
    on = db.session.query(OutputDynamicCategory.id).filter_by(collection_id=member.collection_id).first()
    return member if on is not None else None


def category_id_of(member):
    """The id of the category a member's collection is on the output as, None when it is not."""
    return db.session.query(OutputDynamicCategory.category_id).filter_by(
        collection_id=member.collection_id).scalar()


def why_not_sent(member_id: int, fetched_at) -> str:
    """Why a tune-in to member `member_id` is refused, '' when it plays (17.10). A member a
    player is sent plays. One that left keeps playing for a login whose player has not fetched
    its channel list since (`fetched_at`, that login's last fetch, None when none is known):
    the player still lists it, and a reconnect after a stall is a new tune-in. Once the player
    has had a list without it, or when no fetch is known (after a restart), it is refused by
    name."""
    member = output_member(member_id)
    if member is None:
        return ''
    if sent_to_players(member):
        return ''
    if member.output_off_at is not None and member.state == DYNAMIC_IN and member.left_out_at is None:
        # Turned off for players on the category's page: a person's answer about this channel,
        # so it is refused at once, as a plain channel's On the output switch is. The grace a
        # player's older list gets is for a channel that left by itself (17.10).
        cat = db.session.get(OutputCategory, category_id_of(member))
        name = (cat.name if cat is not None else '') or 'its category'
        return f'it is not in "{name}" right now: {REASON_OUTPUT_OFF[:1].lower()}{REASON_OUTPUT_OFF[1:]}'
    # When it stopped being sent: the earliest of the things keeping it out now. One left out
    # and then dropped by the search stopped at the leave-out, and the other way round at the
    # drop; taking the later would let a player that already has a list without it tune in.
    since = [t for t in (member.left_out_at, member.output_off_at) if t is not None]
    if member.state != DYNAMIC_IN:
        since.append(member.state_since)
    left_at = min(since)
    if fetched_at is not None and left_at > fetched_at:
        return ''
    cat = db.session.get(OutputCategory, category_id_of(member))
    name = (cat.name if cat is not None else '') or 'its category'
    if member.state != DYNAMIC_IN:
        reason = member.reason or REASON_NO_MATCH
    elif member.left_out_at is not None:
        reason = REASON_LEFT_OUT
    else:
        reason = REASON_OUTPUT_OFF
    text = f'it is not in "{name}" right now: {reason[:1].lower()}{reason[1:]}'
    if fetched_at is None:
        text += '. Reload the channel list in the IPTV player to see what is in it now'
    return text


def backfill_member_channels() -> dict:
    """Migration 179's obligation for this module's table, inside
    output_feed.backfill_provider_channels()'s unit: give every channel member its provider
    channel from the row it named before, and fold the members of one category that turn out
    to be one stream. The kept row is the one a player is being sent, else the earliest
    matched, else the lowest id; it takes the earliest first match, and stays left out by hand
    only when every copy was. A login whose list named a folded row is given the kept one. A
    member whose row is gone names nothing and is removed. Reads the table migration 179 kept
    aside and drops it. Mutates without committing. Returns {'named', 'folded', 'gone'}."""
    from sqlalchemy import text
    from .migrations import OUTPUT_DYNAMIC_MEMBERS_BEFORE_179 as kept_table
    from .output_feed import feed_id_for_dynamic, forget_lineup_ids, swap_lineup_id
    counts = {'named': 0, 'folded': 0, 'gone': 0}
    kept = db.session.execute(text(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"), {'n': kept_table}).fetchone()
    if not kept:
        return counts
    before = db.session.execute(text(
        'SELECT o.id, o.category_id, o.channel_id, c.provider_channel_id, c.name '
        f'FROM {kept_table} o LEFT JOIN channels c ON c.id = o.channel_id '
        'WHERE o.channel_id IS NOT NULL ORDER BY o.id')).all()
    members = {m.id: m for m in OutputDynamicMember.query.filter(OutputDynamicMember.group_id.is_(None))}
    streams, lost = {}, []
    for row in before:
        member = members.get(row[0])
        if member is None:
            continue
        if row[3] is None:
            lost.append(member)
            continue
        # One stream is one channel in a set: the set is the member's collection now, which
        # the category the kept table names was moved onto (migration 201).
        streams.setdefault((member.collection_id, row[3]), []).append((member, row))
    if lost:
        forget_lineup_ids(feed_id_for_dynamic(m.id) for m in lost)
        for member in lost:
            db.session.delete(member)
        counts['gone'] = len(lost)
    now = datetime.utcnow()
    folds = []
    for (collection_id, stream), parts in streams.items():
        parts.sort(key=lambda p: (not _sent(p[0]), p[0].first_matched_at, p[0].id))
        keep = parts[0][0]
        counts['named'] += 1
        if len(parts) > 1:
            keep.first_matched_at = min(m.first_matched_at for m, _r in parts)
            if keep.left_out_at is not None and any(m.left_out_at is None for m, _r in parts):
                keep.left_out_at = None
            for member, row in parts[1:]:
                swap_lineup_id(feed_id_for_dynamic(member.id), feed_id_for_dynamic(keep.id))
                if member.sent:
                    _write_change(of_collection(collection_id), now, DYNAMIC_TRIGGER_EDIT, 'copies of one stream are one channel',
                                  [(DYNAMIC_CHANGE_LEFT, None, row[4], REASON_MERGED, None)])
                folds.append((collection_id, row[4], parts[0][1][4]))
                db.session.delete(member)
            counts['folded'] += len(parts) - 1
        # The folded rows go before the kept one takes the channel they shared.
        db.session.flush()
        keep.provider_channel_id = stream  # provider-channel-write-ok: a dynamic member's pointer, not a channel row's
    db.session.flush()
    db.session.execute(text(f'DROP TABLE {kept_table}'))
    for collection_id, name, kept_name in folds[:50]:
        log.info('Backfill: in channel collection %d, "%s" and "%s" are one stream and are one '
                 'channel now', collection_id, name, kept_name)
    return counts


def forget_category(category_id: int) -> tuple:
    """A category built on a collection is being deleted, which takes the collection off the
    IPTV output (DESIGN-collections.md 6): the category's settings go, its channels' feed ids
    and the pick of the category whole leave every login's channel list, and each channel's On
    the output switch, which was this category's answer, is cleared. The collection, its
    members, its history and its health check stay as they are. Called inside
    output_arrangement.delete_category()'s unit; mutates without committing. Returns (how many
    channels a player was sent from it, the collection's id for the caller to refresh once its
    commit has landed, since channels the bar held are in again)."""
    from .output_feed import category_pick, feed_id_for_dynamic, forget_lineup_ids
    dyn = OutputDynamicCategory.query.filter_by(category_id=category_id).first()
    if dyn is None:
        return 0, None
    collection_id = dyn.collection_id
    sent = OutputDynamicMember.query.filter(OutputDynamicMember.collection_id == collection_id,
                                            sent_filter()).count()
    members = db.session.query(OutputDynamicMember.id, OutputDynamicMember.group_id).filter(
        OutputDynamicMember.collection_id == collection_id).all()
    # Its members' own ids, and the pick of the category whole (output_feed.category_pick()).
    forget_lineup_ids([feed_id_for_dynamic(i, group=g is not None) for i, g in members]
                      + [category_pick(category_id)])
    OutputDynamicMember.query.filter(OutputDynamicMember.collection_id == collection_id,
                                     OutputDynamicMember.output_off_at.isnot(None)).update(
        {OutputDynamicMember.output_off_at: None}, synchronize_session=False)
    db.session.delete(dyn)
    return sent, collection_id


def take_off_output(collection_id: int) -> dict:
    """Take a collection off the IPTV output: its category is deleted
    (output_arrangement.delete_category()) and the collection and its check stay. Raises
    Refused when it is not on the output."""
    from .output_arrangement import delete_category
    found = category_of(collection_id)
    if found is None:
        db.session.rollback()
        raise Refused('That channel collection is not on the IPTV output.', 404)
    category_id, name = found[0].id, found[0].name or ''
    db.session.rollback()
    done = delete_category(category_id)
    from .output_feed import forget_answers
    forget_answers()
    return {'category': name, 'channels': done.get('channels', 0)}
