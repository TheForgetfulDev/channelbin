"""Moving channels out of a merged channel into a channel collection (DESIGN-collections.md 7.3,
dev/changelog/2266).

A merged channel (`channel_groups` in the code) is copies of one channel that act as one. A set
kept only to be tested is a channel collection. Two moves take what was made before collections
existed to where it belongs, and both are a person's click, never an upgrade's or a sweep's:

- `move_group()`: a merged channel nothing records from becomes a collection. Its one health
  check is repointed, not copied, so its schedule, its results and its id are the same after.
  Each channel's Health check switch and the delete date go with it. The merged channel, with
  its timeline, is gone.
- `split_group()`: the channels of a merged channel with Recording off move to a new collection
  with a check on the same schedule, and what stays is what it records from. No switch on a
  channel that stays is written.

`preview()` is what the page's dialogs are written from, `offer()` whether the page brings the
move up by itself. Both moves ask their own questions again: a preview is old by the click."""
import json
import logging
from datetime import datetime, timedelta

from . import db
from .database import (GROUP_FORMAT_HIGHEST_SCORE, GROUP_MEMBERS_MOVED,
                       GROUP_WARNING_COLLECTION, OD_JOB_STATUS_COMPLETED, OD_JOB_STATUS_QUEUED,
                       OD_JOB_STATUS_RUNNING, OD_JOB_STATUS_SCHEDULED, Channel, ChannelCollection,
                       ChannelEvent, ChannelGroup, ChannelGroupEvent, ChannelTest, CHANNEL_UNGROUPED,
                       OnDemandTestJob, OutputDynamicMember, Recording)
from .db_utils import retry_on_locked
from .fmt_utils import counted
from .output_arrangement import Refused

log = logging.getLogger(__name__)

#: How old a merged channel is before its page offers a move by itself. Every new one starts with
#: Recording off on every channel, so a younger one is most likely not finished. The More menu has
#: the move from the start.
OFFER_AFTER = timedelta(days=7)

#: What a move does with the merged channel: the whole of it, or its test-only channels.
MOVE_ALL = 'all'
MOVE_TEST_ONLY = 'test_only'

_GONE = 'That merged channel no longer exists.'


def movable(group):
    """Which move this merged channel can make: MOVE_ALL when nothing records from it,
    MOVE_TEST_ONLY when some of its channels record and some do not, None when there is nothing
    to move. A channel no account carries has no row and moves nowhere, so it is not counted."""
    carried = [m for m in group.memberships if m.channel is not None]
    if not carried:
        return None
    if not any(m.recording_enabled for m in group.memberships):
        # In the guide with nothing to record from is a broken guide row, which its own banner
        # is about: it was set up to record.
        return None if group.in_guide else MOVE_ALL
    return MOVE_TEST_ONLY if _test_only(group) else None


def _test_only(group) -> list:
    """The members a split moves: Recording off, a row on some account, and not the channel a
    person chose to fill the guide row's listings, which is part of what the row shows."""
    pinned = group.guide_listings_provider_channel_id
    return [m for m in group.memberships
            if not m.recording_enabled and m.channel is not None
            and (pinned is None or m.provider_channel_id != pinned)]


def set_up_to_record(group, auto_rules=()) -> bool:
    """Whether a person set anything on this merged channel that only matters for recording, so
    that Recording being off everywhere does not mean it is only a set to test: a format choice
    or lock, listings, a profile, a guide row. `auto_rules` are the rules that name it."""
    return bool(group.in_guide or auto_rules
                or group.format_strategy != GROUP_FORMAT_HIGHEST_SCORE
                or group.format_resolution or group.format_fps
                or group.guide_listings_provider_channel_id is not None
                or group.default_profile_id is not None
                or group.health_score_sample_count
                or db.session.query(Recording.id).filter(Recording.group_id == group.id).first() is not None)


def offer(group, auto_rules=(), now=None):
    """The move the page brings up in a banner, or None: a merged channel over OFFER_AFTER old
    whose check has run, that nothing records from and nobody set up to record; or one where
    more than half of the channels have Recording off. Never the example, and never once a
    person said to keep it (the `collection` entry of its hidden notices)."""
    now = now or datetime.utcnow()
    kind = movable(group)
    if kind is None or group.is_example or GROUP_WARNING_COLLECTION in group.muted_warning_set():
        return None
    check = group.check
    if group.created_at is None or now - group.created_at < OFFER_AFTER:
        return None
    if check is None or check.completed_at is None:
        return None
    if kind == MOVE_ALL:
        return None if set_up_to_record(group, auto_rules) else MOVE_ALL
    if kind == MOVE_TEST_ONLY:
        return MOVE_TEST_ONLY if 2 * len(_test_only(group)) > len(group.memberships) else None
    raise ValueError(f'unknown move {kind!r}')


def _group(group_id):
    group = db.session.get(ChannelGroup, group_id)
    if group is None:
        raise Refused(_GONE, 404)
    return group


def _refuse_whole(group):
    """The whole move's gate: what is running on it, or would be called off by it."""
    from .channel_groups import group_live_recordings, group_scheduled_recordings
    if any(m.recording_enabled for m in group.memberships):
        raise Refused('Recording is on for some of its channels, so it is a merged channel. Move only the '
                      'channels with Recording off.', 409)
    if movable(group) != MOVE_ALL:
        raise Refused('It is in the TV Guide. Remove it from the TV Guide first, then move it.' if group.in_guide
                      else 'There are no channels in it to move.', 409)
    _refuse_running(group.check)
    if group_live_recordings(group):
        raise Refused('A recording from it is running. Move it once that has finished.', 409)
    scheduled = group_scheduled_recordings(group)
    if scheduled:
        raise Refused(f'{counted(len(scheduled), "recording")} from it {"is" if len(scheduled) == 1 else "are"} '
                      f'scheduled, starting with "{scheduled[0].name}". A channel collection records nothing. '
                      'Cancel what is scheduled first, or keep this as a merged channel.', 409)


def _refuse_running(job):
    if job is None:
        raise Refused('It has no health check, which should not happen, so it was not moved.', 409)
    if job.status == OD_JOB_STATUS_RUNNING:
        raise Refused('Its health check is running. Stop the check, or let it finish, then move it.', 409)


def _suggested_name(group, kind) -> str:
    """A free collection name to start the dialog on."""
    base = group.name if kind == MOVE_ALL else f'Every {group.name}'
    taken = {(n or '').lower() for (n,) in db.session.query(ChannelCollection.name)}
    name, n = base, 2
    while name.lower() in taken:
        name, n = f'{base} ({n})', n + 1
    return name


def preview(group_id: int) -> dict:
    """What moving this merged channel would do, in counts and names, for the dialog. `blocked`
    is why it cannot happen now, '' when it can. Reads only. Raises Refused for one that is
    gone or has nothing to move."""
    from .auto_rules import rules_naming
    group = _group(group_id)
    kind = movable(group)
    if kind is None:
        _refuse_whole(group)
    goes_at = _delete_date(group, datetime.utcnow()) if kind == MOVE_ALL else None
    blocked = ''
    try:
        if kind == MOVE_ALL:
            _refuse_whole(group)
        else:
            _refuse_running(group.check)
    except Refused as exc:
        blocked = exc.message
    moving = [m for m in group.memberships if m.channel is not None] if kind == MOVE_ALL else _test_only(group)
    pinned = group.guide_listings_provider_channel_id
    kept_for_listings = next((m.channel.name for m in group.memberships
                              if kind == MOVE_TEST_ONLY and pinned is not None and m.channel is not None
                              and m.provider_channel_id == pinned and not m.recording_enabled), None)
    in_collections = [name for (name,) in db.session.query(ChannelCollection.name)
                      .join(OutputDynamicMember, OutputDynamicMember.collection_id == ChannelCollection.id)
                      .filter(OutputDynamicMember.group_id == group.id)
                      .order_by(db.func.lower(ChannelCollection.name))]
    return {
        'kind': kind, 'blocked': blocked, 'name': _suggested_name(group, kind),
        'moving': len(moving), 'staying': len(group.memberships) - len(moving),
        'check_off': sum(1 for m in moving if not m.test_enabled),
        # A channel no account carries has nothing to move. In a split it stays where it is.
        'no_account': sum(1 for m in group.memberships if m.channel is None) if kind == MOVE_ALL else 0,
        'delete_at': f'{goes_at.isoformat()}Z' if goes_at else None,
        'delete_passed': kind == MOVE_ALL and group.delete_at is not None and goes_at is None,
        'kept_for_listings': kept_for_listings,
        'auto_rules': [rule for rule, names in rules_naming('group') if group.name in names],
        'in_collections': in_collections if kind == MOVE_ALL else [],
    }


def _delete_date(group, now: datetime):
    """The delete date a whole move carries: the merged channel's own while it is still to come.
    One already past means it was kept (channel_groups.delete_hold()) until a person decides, and
    moving it is that decision: carried, the next sweep would delete the collection at once."""
    return group.delete_at if group.delete_at is not None and group.delete_at > now else None


def move_group(group_id: int, name=None) -> dict:
    """Turn a merged channel nothing records from into a channel collection, `name` or its own
    name. One commit: the collection and its members are made, the check is repointed and the
    merged channel is taken down (routes/channel_groups.py::dissolve_in_unit(), the teardown a
    delete uses). Then the collection's first refresh. Raises Refused."""
    from . import channel_collections as cc
    from .routes.channel_groups import after_dissolve, dissolve_in_unit
    from .scheduler import schedule_group_deletes

    @retry_on_locked()
    def _move_and_commit():
        group = _group(group_id)
        _refuse_whole(group)
        cleaned = cc.clean_name(name if name is not None else group.name)
        now = datetime.utcnow()
        members = [m for m in group.memberships if m.channel is not None]
        coll = cc.make_from_members(cleaned, members, now, _delete_date(group, now))
        job = group.check
        # Repointed, so its id, its schedule and every result it has stay; and off the merged
        # channel, since the teardown below deletes a check it still holds.
        job.group = None
        job.collection_id = coll.id
        job.name = cc.check_name(cleaned)
        db.session.flush()
        old = group.name
        undo = dissolve_in_unit(group, f'Moved from the merged channel "{old}" to the channel collection "{cleaned}"')
        db.session.commit()
        return coll.id, cleaned, old, len(members), undo

    collection_id, cleaned, old, count, undo = _move_and_commit()
    after_dissolve(group_id, undo)
    schedule_group_deletes()
    log.info('Merged channel "%s" (id %d) became the channel collection "%s" (id %d) with %s and its health check',
             old, group_id, cleaned, collection_id, counted(count, 'channel'))
    return {'id': collection_id, 'name': cleaned, 'channels': count,
            'refresh': cc.refresh_now(cc.of_collection(collection_id), f'moved from the merged channel "{old}"')}


def _copied_check(src, name: str, collection_id: int, now: datetime):
    """(a new check for a split's collection, the schedule to register once it is committed or
    None). It has `src`'s profile, last run and schedule. A paused schedule is copied paused; a
    live one is given to apply_job_schedule() after the commit, since only that registers one."""
    from .channel_groups import schedule_is_live
    job = OnDemandTestJob(name=name, collection_id=collection_id, profile_id=src.profile_id,
                          completed_at=src.completed_at, last_full_run_at=src.last_full_run_at,
                          status=OD_JOB_STATUS_COMPLETED if src.completed_at else OD_JOB_STATUS_QUEUED)
    if src.recurring and src.recur_paused:
        job.status_before_schedule, job.status = job.status, OD_JOB_STATUS_SCHEDULED
        job.recurring = job.recur_paused = True
        job.recur_use_window = src.recur_use_window
        job.recur_day, job.recur_hour, job.recur_minute = src.recur_day, src.recur_hour, src.recur_minute
        return job, None
    if not schedule_is_live(src):
        return job, None
    if not src.recurring and (src.scheduled_start_time is None or src.scheduled_start_time <= now):
        return job, None
    return job, {'recurring': src.recurring, 'use_window': src.recur_use_window, 'recur_day': src.recur_day,
                 'recur_hour': src.recur_hour, 'recur_minute': src.recur_minute,
                 'scheduled_start_time': src.scheduled_start_time}


def split_group(group_id: int, name) -> dict:
    """Move a merged channel's test-only channels to a new collection called `name`, with a check
    on the same schedule. One commit for the collection, its members, the check, the results
    those channels have from the merged channel's check, and their leaving; then the schedule is
    registered and the collection refreshed. Raises Refused."""
    from . import channel_collections as cc, channel_hiding, provider_channels
    from .channel_groups import evaluate_and_reconcile_group, touch_group

    @retry_on_locked()
    def _split_and_commit():
        group = _group(group_id)
        if movable(group) != MOVE_TEST_ONLY:
            raise Refused('None of its channels is there only to be tested any more. Reload the page to see it as '
                          'it is now.', 409)
        src = group.check
        _refuse_running(src)
        cleaned = cc.clean_name(name)
        now = datetime.utcnow()
        members = _test_only(group)
        rows = [m.channel for m in members]
        streams = [m.provider_channel_id for m in members]
        coll = cc.make_from_members(cleaned, members, now)
        job, sched = _copied_check(src, cc.check_name(cleaned), coll.id, now)
        prior = job.status
        db.session.add(job)
        db.session.flush()
        # What this check found out about them goes along, whichever account's row it tested, so
        # deleting the merged channel later does not delete the collection's results.
        for start in range(0, len(streams), 900):
            theirs = db.session.query(Channel.id).filter(
                Channel.provider_channel_id.in_(streams[start:start + 900])).scalar_subquery()
            ChannelTest.query.filter(ChannelTest.job_id == src.id, ChannelTest.channel_id.in_(theirs)).update(
                {ChannelTest.job_id: job.id}, synchronize_session=False)
        detail = f'Moved from the merged channel "{group.name}" to the channel collection "{cleaned}"'
        for ch in rows:
            db.session.add(ChannelEvent(channel_id=ch.id, event_type=CHANNEL_UNGROUPED, detail=detail))
        for m in members:
            db.session.delete(m)
        db.session.add(ChannelGroupEvent(
            group_id=group.id, event_type=GROUP_MEMBERS_MOVED,
            detail=f'{counted(len(members), "channel")} with Recording off moved to the channel collection "{cleaned}"',
            extra_data=json.dumps({'collection_id': coll.id, 'channels': len(members)})))
        touch_group(group)
        db.session.flush()
        channel_hiding.recompute(provider_channels.with_other_carriers(ch.id for ch in rows))
        db.session.commit()
        return coll.id, cleaned, group.name, len(members), job.id, sched, prior

    collection_id, cleaned, old, count, job_id, sched, prior = _split_and_commit()
    evaluate_and_reconcile_group(db.session.get(ChannelGroup, group_id))
    if sched is not None:
        from .routes.channel_tests import apply_job_schedule
        apply_job_schedule(db.session.get(OnDemandTestJob, job_id), sched, prior)
    log.info('Merged channel "%s" (id %d): %s with Recording off moved to the channel collection "%s" (id %d)',
             old, group_id, counted(count, 'channel'), cleaned, collection_id)
    return {'id': collection_id, 'name': cleaned, 'channels': count,
            'refresh': cc.refresh_now(cc.of_collection(collection_id), f'moved from the merged channel "{old}"')}
