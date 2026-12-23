"""Dynamic categories on the IPTV output: a category a saved channel search keeps filled
(dev/docs/DESIGN-output-feed.md 17, dev/changelog/1869).

A dynamic category is an `output_categories` row of origin `dynamic` with one settings row
beside it (`output_dynamic_categories`) and one row per channel its search has ever matched
(`output_dynamic_members`). The member's id is the channel's feed id in that category, so a row
is kept when its channel stops matching and deleted only with its channel or its category.

A channel member is a provider channel, never one account's row of it
(`OutputDynamicMember.provider_channel_id`, dev/changelog/2036): the row it shows as, is
judged by and is checked through is that channel's lead carrier (`member.channel_id`,
read-only), and it goes when the last row of its stream does.

What a category holds (its saved search, the channels and groups added and left out by hand,
the refresh that keeps it current, its history, and what its health check tests) is the
membership engine's, app/channel_collections.py, which a channel collection shares
(DESIGN-collections.md 5.1, dev/changelog/2260): a category is `of_category(id)` there. This
module keeps what is the IPTV output's own:

- `make()`, `set_search()` and `set_sort()` are the category's settings, each its own commit.
- The bar (`Bar`, `judge()`, `set_bar()`): whether a channel the search finds is good enough
  to send. `verdicts()` and `group_verdicts()` are what the engine's refresh asks for a
  category's matches.
- What a tune-in is told (`sent_filter()`, `why_not_sent()`).
- `forget_category()`, inside output_arrangement.delete_category()'s unit.

A group member is served as one channel that plays the group's best member and fails over
(output_feed.KIND_DYNAMIC_GROUP); the bar judges it by the channel `serving_channels()` gives
for it. The group's own `in_guide` and `on_output` are its guide row's and are never read here."""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from . import db
from .channel_collections import (REASON_LEFT_OUT, REASON_MERGED, REASON_NO_MATCH, _chunks, _sent,
                                  _write_change, check_job as _owner_check_job, clean_search,
                                  forget_owner, of_category, refresh_now, serving_channels,
                                  unchecked_in_groups)
from .database import (DYNAMIC_IN, DYNAMIC_SORTS, DYNAMIC_TRIGGER_CHECK, DYNAMIC_TRIGGER_EDIT,
                       DYNAMIC_CHANGE_LEFT, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, OUTPUT_CATEGORY_DYNAMIC,
                       OUTPUT_SORT_NAME, TEST_STATUS_COMPLETED, Channel, OD_JOB_STATUS_QUEUED,
                       OD_JOB_STATUS_RUNNING, OD_JOB_STATUS_SCHEDULED, OnDemandTestJob, OutputCategory,
                       OutputDynamicCategory, OutputDynamicMember)
from .db_utils import retry_on_locked
from .output_arrangement import Refused

log = logging.getLogger(__name__)

REASON_NEVER_CHECKED = 'Never checked'
REASON_FAILED_CHECK = 'Failed its last check'
REASON_CHECKS_OFF = 'Its health checks are switched off'
REASON_NO_PICTURE = 'No check that passed has measured its picture yet'
REASON_GROUP_NOTHING = 'No channel in the group can be played'

#: The picture heights a bar can ask for (17.7).
BAR_HEIGHTS = (720, 1080, 2160)
#: The bar's parts, in the order a channel under more than one is given its reason.
PART_ALIVE = 'alive'
PART_SCORE = 'score'
PART_PICTURE = 'picture'

_NOT_HERE = 'That category is not on the IPTV output any more.'
_NOT_DYNAMIC = 'That category is not one a search fills.'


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

    from .check_window import next_occurrence_start
    from .config import load_config
    ct_cfg = load_config().get('channel_testing', {})

    def _settings_row(cat):
        db.session.add(OutputDynamicCategory(category_id=cat.id, search_params=params,
                                             sort=OUTPUT_SORT_NAME, sort_dir=1))
        # Its one health check, made with it and deleted with it (17.8): every day in the
        # maintenance window, which needs no scheduler entry (check_window's dispatcher starts
        # it), so the whole of it is this row. With no bar nothing reads its results yet.
        job = OnDemandTestJob(name=check_name(cat.name), output_category_id=cat.id,
                              status=OD_JOB_STATUS_SCHEDULED, status_before_schedule=OD_JOB_STATUS_QUEUED,
                              recurring=True, recur_use_window=True, recur_day=0, recur_paused=False)
        job.scheduled_start_time = next_occurrence_start(ct_cfg, job, datetime.utcnow())
        db.session.add(job)

    made = make_category(name, origin=OUTPUT_CATEGORY_DYNAMIC, also=_settings_row)
    made['refresh'] = refresh_now(of_category(made['id']), 'made')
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
    return {'name': name, 'refresh': refresh_now(of_category(category_id), 'its search was changed')}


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


def judge(bar: Bar, test_enabled: bool, score: int, last, last_pass) -> Verdict:
    """Judge one matching channel (17.7). `last` is its latest check that measured something,
    whichever check ran it, and `last_pass` its latest that passed (test_lookup.
    latest_finished_tests_by_channel()); `score` is channel_groups.effective_score(). A reason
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
        misses[PART_SCORE] = f'Score {score}, the bar is {bar.min_score}'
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
    return judge(bar, bool(serving.test_enabled) and checks_on, effective_score(serving), last, last_pass)


def check_time_words(tz=None, h24=None):
    """The formatter a page names a check's time with, the display settings read once."""
    from .tz_utils import format_local, get_display_tz, is_24h
    tz = tz or get_display_tz()
    h24 = is_24h() if h24 is None else h24
    return lambda dt: format_local(dt, 'short_datetime', none_value='at an unknown time', tz=tz, h24=h24)


def set_bar(category_id: int, alive: bool, min_score, min_height) -> dict:
    """Store a category's bar and judge its channels against it. `min_score` is 0 to 100 or
    None, `min_height` one of BAR_HEIGHTS or None. Its own commit, then a refresh, which is
    what moves channels and writes the history line. Raises Refused."""
    if min_score is not None and not (isinstance(min_score, int) and not isinstance(min_score, bool)
                                      and 0 <= min_score <= 100):
        raise Refused('A score for the bar is a whole number from 0 to 100, or none.')
    if min_height is not None and min_height not in BAR_HEIGHTS:
        raise Refused(f'A picture for the bar is one of {", ".join(f"{h}p" for h in BAR_HEIGHTS)}, or none.')

    @retry_on_locked()
    def _store_and_commit():
        cat, dyn = settings(category_id)
        dyn.bar_alive, dyn.bar_min_score, dyn.bar_min_height = bool(alive), min_score, min_height
        db.session.commit()
        return cat.name or ''

    name = _store_and_commit()
    return {'name': name, 'refresh': refresh_now(of_category(category_id), 'its bar was changed')}


# ── The health check ───────────────────────────────────────────────────────────────────────

def check_name(category_name: str) -> str:
    """The name a category's health check carries on the Jobs page, in alerts and in the log."""
    return f'{category_name or "Category"} - health check'[:512]


def check_job(category_id: int):
    """A dynamic category's one health check (uq_on_demand_test_jobs_output_category), None
    when it has none."""
    return _owner_check_job(of_category(category_id))


def rename_check(category_id: int, name: str) -> None:
    """The category was renamed for everyone: its check's name follows. Mutates without
    committing, inside the rename's unit."""
    job = check_job(category_id)
    if job is not None:
        job.name = check_name(name)


def check_ended() -> bool:
    """A health check run of any kind ended: ask for a refresh, since any check can move a
    channel across a bar (17.6). Does nothing when no category has a bar."""
    barred = db.session.query(OutputDynamicCategory.id).filter(db.or_(
        OutputDynamicCategory.bar_alive.is_(True), OutputDynamicCategory.bar_min_score.isnot(None),
        OutputDynamicCategory.bar_min_height.isnot(None))).first()
    if barred is None:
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
        for ch in db.session.query(Channel.id, Channel.test_enabled, Channel.health_score,
                                   Channel.manual_health_adjustment).filter(Channel.id.in_(chunk)):
            out[ch.id] = judge(bar, bool(ch.test_enabled), effective_score(ch), last.get(ch.id),
                               last_pass.get(ch.id))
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


# ── Serving ────────────────────────────────────────────────────────────────────────────────

def sent_filter():
    """The predicate for the members a player is sent: a category's (`on_output()`), and
    `_sent()` as SQL."""
    return db.and_(on_output(), OutputDynamicMember.state == DYNAMIC_IN,
                   OutputDynamicMember.left_out_at.is_(None))


def on_output():
    """The predicate for a member row that is a category's. A channel collection keeps its
    members in the same table (dev/changelog/2260) and none of them is on the IPTV output, so
    every read the output makes of this table carries this."""
    return OutputDynamicMember.category_id.isnot(None)


def output_member(member_id: int):
    """A category's member row by id, None for an id no row has and for a collection's row:
    a feed id built on a collection's member plays nothing and names no category."""
    member = db.session.get(OutputDynamicMember, member_id)
    return member if member is not None and member.category_id is not None else None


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
        streams.setdefault((row[1], row[3]), []).append((member, row))
    if lost:
        forget_lineup_ids(feed_id_for_dynamic(m.id) for m in lost)
        for member in lost:
            db.session.delete(member)
        counts['gone'] = len(lost)
    now = datetime.utcnow()
    folds = []
    for (category_id, stream), parts in streams.items():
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
                    _write_change(of_category(category_id), now, DYNAMIC_TRIGGER_EDIT, 'copies of one stream are one channel',
                                  [(DYNAMIC_CHANGE_LEFT, None, row[4], REASON_MERGED, None)])
                folds.append((category_id, row[4], parts[0][1][4]))
                db.session.delete(member)
            counts['folded'] += len(parts) - 1
        # The folded rows go before the kept one takes the channel they shared.
        db.session.flush()
        keep.provider_channel_id = stream  # provider-channel-write-ok: a dynamic member's pointer, not a channel row's
    db.session.flush()
    db.session.execute(text(f'DROP TABLE {kept_table}'))
    for category_id, name, kept_name in folds[:50]:
        log.info('Backfill: in dynamic category %d, "%s" and "%s" are one stream and are one '
                 'channel now', category_id, name, kept_name)
    return counts


def forget_category(category_id: int) -> tuple:
    """A dynamic category is being deleted: its settings, its member rows (and their feed ids
    in every login's channel list), its history and its health check go with it (17.12).
    Called inside output_arrangement.delete_category()'s unit; mutates without committing.
    Raises Refused while its check is running, as a group's delete does: cascading through a
    live run is not safe. Returns (how many channels a player was sent from it, the screenshot
    files of its check's tests, for the caller to unlink once its commit has landed)."""
    from .channel_groups import teardown_test_job
    from .output_feed import category_pick, feed_id_for_dynamic, forget_lineup_ids
    job = check_job(category_id)
    shots = []
    if job is not None:
        if job.status == OD_JOB_STATUS_RUNNING:
            raise Refused('Its health check is running. Stop the check, or let it finish, then delete '
                          'the category.', 409)
        shots = teardown_test_job(job)
        db.session.delete(job)
    members = db.session.query(OutputDynamicMember.id, OutputDynamicMember.group_id).filter(
        OutputDynamicMember.category_id == category_id).all()
    # Its members' own ids, and the pick of the category whole (output_feed.category_pick()).
    forget_lineup_ids([feed_id_for_dynamic(i, group=g is not None) for i, g in members]
                      + [category_pick(category_id)])
    sent = forget_owner(of_category(category_id))
    OutputDynamicCategory.query.filter(OutputDynamicCategory.category_id == category_id).delete(
        synchronize_session=False)
    return sent, shots
