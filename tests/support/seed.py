"""Row factories for Tier 2 tests - seed a temp DB with the pathological rows the
route smoke sweep and API tests need.

Each factory adds to db.session and flushes (so .id is available) but does NOT commit -
tests own their commit. `seed_all()` is the convenience path: it builds one of
everything (a Recording in every status, an all-NULL ChannelTest, a group + members, a
guide channel with EPG) and returns a Seeded namespace of the created objects/ids.

Everything here writes only to the throwaway DB created by make_test_app().
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

from app import db
from app.database import (
    M3uAccount, Channel, ChannelGroup, ChannelGroupMember, ChannelTest,
    Recording, RecordingEvent, RecordingSegment, EPGEntry, OnDemandTestJob,
    EpgSource, EpgSourceSubscription, EPG_SOURCE_PROVIDER, EPG_SOURCE_URL,
    RECORDING_ABORTED, SportsMatch,
)

# Every Recording.status the state machine can persist (see Recording model comment).
RECORDING_STATUSES = [
    'SCHEDULED', 'IN_PROGRESS', 'PAUSED', 'CONCATENATING', 'ANALYZING',
    'COMPLETED', 'FAILED', 'ABORTED',
]

_UTC_NOW = datetime.utcnow


def make_account(name='Test M3U', **kw):
    acc = M3uAccount(name=name, m3u_url='http://example.test/list.m3u',
                     epg_url='http://example.test/epg.xml', status='OK', **kw)
    db.session.add(acc)
    db.session.flush()
    return acc


def make_epg_source(account, kind=None, url=None, name=None, priority=None):
    """The EPG source `account` owns of `kind`, created with the account subscribed if it
    has none - what migration 72 or account creation gives a real account
    (DESIGN-epg-sources.md §3). `kind` defaults by account type; a url source takes the
    account's own epg_url unless `url` is given. Idempotent, flushes, does not commit."""
    if kind is None:
        kind = EPG_SOURCE_PROVIDER if account.account_type == 'xtream' else EPG_SOURCE_URL
    src = EpgSource.query.filter_by(owner_account_id=account.id, kind=kind).first()
    if src is not None:
        return src
    # An M3U account's first url source is its own guide, as the account form makes it
    # (DESIGN-epg-sources.md §15.3).
    guide = (kind == EPG_SOURCE_URL and account.account_type != 'xtream'
             and EpgSource.query.filter_by(owner_account_id=account.id,
                                           is_account_guide=True).first() is None)
    src = EpgSource(kind=kind, owner_account_id=account.id,
                    name=name or f'{account.name} {kind}', is_account_guide=guide,
                    url=(url or account.epg_url) if kind == EPG_SOURCE_URL else None)
    db.session.add(src)
    db.session.flush()
    if priority is None:
        priority = EpgSourceSubscription.query.filter_by(account_id=account.id).count() + 1
    db.session.add(EpgSourceSubscription(source_id=src.id, account_id=account.id,
                                         priority=priority))
    db.session.flush()
    return src


def make_channel(account, stream_id=None, name='Test Channel', in_guide=False,
                 provider_channel=True, **kw):
    """One channel row of `account`, with a provider channel of its own unless
    `provider_channel=False`. Flushes. make_channels() makes many at once."""
    return make_channels(account, [dict(kw, stream_id=stream_id, name=name, in_guide=in_guide,
                                        provider_channel=provider_channel)])[0]


def make_channels(account, rows, **common):
    """make_channel() for each item of `rows`, a dict of its keywords or a bare name, with
    `common` under each: the same rows, stream ids and provider channels as calling it once
    per item in that order, written in three flushes for the lot. A row at a time costs three
    flushes and two queries each, which was most of a several-hundred-channel seed's time
    (dev/changelog/2058). Flushes; returns the rows in order."""
    from app.database import CHANNEL_ANSWERS
    specs = [dict(common, **({'name': row} if isinstance(row, str) else row)) for row in rows]
    count = None
    made = []
    for i, kw in enumerate(specs):
        stream_id = kw.pop('stream_id', None)
        name = kw.pop('name', 'Test Channel')
        in_guide = kw.pop('in_guide', False)
        provider_channel = kw.pop('provider_channel', True)
        if stream_id is None:
            # Unique within the account (uq_channel_account_stream): the rows it held before,
            # counted once, plus one for each row made ahead of this one.
            if count is None:
                count = Channel.query.filter_by(account_id=account.id).count()
            stream_id = count + i + 1
        # A default rather than a fixture constant: "which EPG id does this channel carry" is
        # the subject of a filter, a column and a warning banner, so a caller has to be able to
        # seed two members sharing one id, or a member carrying none at all.
        kw.setdefault('epg_channel_id', f'ch{stream_id}.test')
        # The source a guide starts with and a person's override are the provider channel's
        # (dev/changelog/2039); a fixture still names them on the row it is building.
        guide = {k: kw.pop(k) for k in ('epg_source_id', 'epg_source_override_id') if k in kw}
        ch = Channel(
            account_id=account.id, stream_id=stream_id, name=name,
            stream_url=f'http://example.test/live/{stream_id}',
            raw_stream_url=f'http://example.test/live/{stream_id}.ts',
            in_guide=in_guide, guide_sort_order=stream_id if in_guide else 0,
            **kw)
        # A person's answers about the channel are the provider channel's, and the row holds
        # a copy (app/channel_answers.py, dev/changelog/2042): a fixture that names one on
        # the row it is building gets both, as the app's one writer would leave them.
        values = dict(guide, **{a: getattr(ch, a) for a in CHANNEL_ANSWERS if a in kw})
        if in_guide:
            # Its own guide row is one of those answers (dev/changelog/2043).
            values.update(in_guide=True, guide_sort_order=ch.guide_sort_order)
        made.append((ch, values, provider_channel or bool(guide)))
    db.session.add_all([ch for ch, _, _ in made])
    db.session.flush()
    # Every row names a provider channel once any fold recompute has committed, and the IPTV
    # output, a dynamic category and a picture-in-picture source point at that, never at the
    # row (dev/changelog/2036). A fixture row is a stream of its own until one_stream() or
    # a recompute says otherwise. `provider_channel=False` leaves the row as a sync inserts
    # it, a moment before the fold stamps it. A row just inserted names none unless the
    # caller gave it one, so it is not asked of the table as stream_of() asks.
    fresh = [(ch, values) for ch, values, wanted in made
             if wanted and ch.provider_channel_id is None]
    given = [(ch.provider_channel_id, values) for ch, values, wanted in made
             if wanted and values and ch.provider_channel_id is not None]
    for (ch, _), pc in zip(fresh, _new_provider_channels([(ch.id, v) for ch, v in fresh])):
        ch.provider_channel_id = pc.id
    if given:
        from app.database import ProviderChannel
        for pc_id, values in given:
            db.session.query(ProviderChannel).filter(ProviderChannel.id == pc_id).update(
                values, synchronize_session=False)  # epg-override-write-ok: fixture
    if fresh or given:
        db.session.flush()
    return [ch for ch, _, _ in made]


def stream_of(ch):
    """`ch`'s provider channel id, made on the spot for a fixture row the fold's recompute
    never reached: a stream of this one row, as the recompute would store a row that shares
    its key with nobody. What a group member names (dev/changelog/2032). Flushes."""
    # Asked of the table: the fold's recompute writes the column in SQL, so a row loaded
    # before it ran still reads None here.
    stored = db.session.query(Channel.provider_channel_id).filter(Channel.id == ch.id).scalar()
    if stored != ch.provider_channel_id:
        db.session.expire(ch, ['provider_channel_id', 'duplicate_cluster_id',
                               'is_duplicate_loser'])
    if stored is None:
        pc = _new_provider_channel(ch.id)
        ch.provider_channel_id = pc.id
        db.session.flush()
    return ch.provider_channel_id


#: Where a fixture's provider channel ids start: far from any fixture channel's id, so a test
#: that hands a channel row's id to something keyed on a provider channel (a feed id, a
#: dynamic member, a picture) fails instead of passing because the two happened to be equal.
FIXTURE_PROVIDER_CHANNEL_BASE = 70001


def _new_provider_channel(lead_channel_id):
    """One URL-keyed provider channel led by `lead_channel_id`, flushed."""
    return _new_provider_channels([(lead_channel_id, {})])[0]


def _new_provider_channels(leads):
    """One URL-keyed provider channel per (lead channel id, column values) of `leads`, in
    order, flushed together."""
    from app.database import ProviderChannel
    if not leads:
        return []
    first = db.session.query(ProviderChannel.id).first() is None
    pcs = [ProviderChannel(key_kind='url', lead_channel_id=lead, carried=True,
                           first_seen_at=_UTC_NOW(), **values) for lead, values in leads]
    if first:
        pcs[0].id = FIXTURE_PROVIDER_CHANNEL_BASE
    db.session.add_all(pcs)
    db.session.flush()
    return pcs


def set_on_output(ch, on: bool):
    """Set a fixture channel's On the output switch, which is its provider channel's
    (ProviderChannel.on_output): the state a test starts from, with no event. Flushes."""
    from app.database import ProviderChannel
    db.session.get(ProviderChannel, stream_of(ch)).on_output = bool(on)
    db.session.flush()
    return ch


def make_member(group, ch, **kw):
    """One ChannelGroupMember of `group` for `ch`'s provider channel (stream_of()). Added,
    not flushed."""
    member = ChannelGroupMember(group_id=group.id, provider_channel_id=stream_of(ch), **kw)
    db.session.add(member)
    return member


def one_stream(*channels, cluster=None):
    """Stamp these channel rows as one provider stream, the way the duplicate fold's
    recompute stores it: one `duplicate_cluster_id` (the first row's id, or `cluster`) and
    one provider channel (app/provider_channels.py). For a fixture that wants two rows to be
    copies of one stream without giving them a shared key and running the recompute. A row
    already in a stream, or the row `cluster` names, brings its provider channel with it.
    Sets no `is_duplicate_loser`: every row stays a kept copy unless the test says otherwise,
    except where one of the rows is a guide row (below).
    Flushes; returns the provider channel's id."""
    from app.database import ProviderChannel
    cluster = channels[0].id if cluster is None else cluster
    pc_id = next((ch.provider_channel_id for ch in channels if ch.provider_channel_id), None)
    if pc_id is None:
        named = db.session.get(Channel, cluster)
        pc_id = named.provider_channel_id if named is not None else None
    if pc_id is None:
        pc_id = _new_provider_channel(cluster).id
    absorbed = {ch.provider_channel_id for ch in channels
                if ch.provider_channel_id not in (None, pc_id)}
    for ch in channels:
        ch.duplicate_cluster_id = cluster
        ch.provider_channel_id = pc_id
    # "Its own guide row" is the provider channel's and every row of it holds a copy
    # (dev/changelog/2043): rows made one stream share it, as the recompute leaves them.
    # The row is drawn as the stream's lead carrier, and a fixture that put one row in the
    # guide means that row: it leads, and the others are the copies the fold does not keep.
    in_guide = [ch for ch in channels if ch.in_guide]
    if in_guide:
        lead, place = in_guide[0], in_guide[0].guide_sort_order
        for ch in channels:
            ch.in_guide, ch.guide_sort_order = True, place
            ch.is_duplicate_loser = ch is not lead
        db.session.query(ProviderChannel).filter(ProviderChannel.id == pc_id).update(
            {'in_guide': True, 'guide_sort_order': place, 'lead_channel_id': lead.id},
            synchronize_session=False)
    db.session.flush()
    if absorbed:
        # Rows that already stood for a stream of their own (stream_of(), a group built
        # first): what named those streams names this one, a group that held two of them
        # holds it once, and a switch on for either stays on.
        for member in ChannelGroupMember.query.filter(
                ChannelGroupMember.provider_channel_id.in_(absorbed)).all():
            kept = ChannelGroupMember.query.filter_by(
                group_id=member.group_id, provider_channel_id=pc_id).first()
            if kept is None:
                member.provider_channel_id = pc_id
            else:
                kept.recording_enabled = kept.recording_enabled or member.recording_enabled
                kept.test_enabled = kept.test_enabled or member.test_enabled
                db.session.delete(member)
            db.session.flush()
        ProviderChannel.query.filter(ProviderChannel.id.in_(absorbed)).delete(
            synchronize_session=False)
        db.session.flush()
        db.session.expire_all()
    return pc_id


def make_group(name='Test Group', members=(), in_guide=True, disabled=None,
               test_disabled=None, recording=True, **kw):
    """A ChannelGroup plus ChannelGroupMember rows for `members` (position = list order).

    `recording` is the DEFAULT for every member's recording_enabled and is True here on
    purpose, unlike the production column, whose default is False: almost every test
    that builds a group is testing a group that records, and spelling that out at ~90
    call sites would say nothing. Pass recording=False for a group that has not been
    promoted yet.

    `disabled` is an iterable of channel ids whose Recording switch starts off;
    `test_disabled` the same for the Health check switch.

    A member is a provider channel (stream_of()). Two of `members` that are one stream
    make one member, as an upgrade folds them: a switch on for either is on, and a row
    with Recording off beside one with it on has its account turned off for the channel.

    Every group carries exactly one OnDemandTestJob (`grp.check`), minted here the way
    `channel_groups.build_group_with_members()` mints it - QUEUED, no schedule - because
    the unique index on `on_demand_test_jobs.group_id` makes a second one impossible and
    the pages assume the one is there (dev/changelog/1077). `job` is a dict of column
    overrides for that check (`status`, `recurring`, `recur_paused`, ...); `job_name`
    names it when the default `<name> - health check` is not what a test asserts on.
    """
    job = kw.pop('job', None) or {}
    job_name = kw.pop('job_name', None)
    grp = ChannelGroup(name=name, in_guide=in_guide, guide_sort_order=1, **kw)
    db.session.add(grp)
    db.session.flush()
    disabled = set(disabled or ())
    test_disabled = set(test_disabled or ())
    from app.database import ChannelGroupMemberAccountOff
    by_stream = {}
    for pos, ch in enumerate(members):
        rec = recording and ch.id not in disabled
        pc_id = stream_of(ch)
        held = by_stream.get(pc_id)
        if held is None:
            member = ChannelGroupMember(
                group_id=grp.id, provider_channel_id=pc_id, position=pos,
                recording_enabled=rec, test_enabled=ch.id not in test_disabled)
            db.session.add(member)
            by_stream[pc_id] = (member, [(ch, rec)])
            continue
        member, rows = held
        rows.append((ch, rec))
        member.recording_enabled = member.recording_enabled or rec
        member.test_enabled = member.test_enabled or ch.id not in test_disabled
    db.session.flush()
    for member, rows in by_stream.values():
        on = {ch.account_id for ch, rec in rows if rec}
        for account_id in sorted({ch.account_id for ch, rec in rows if not rec} - on):
            if member.recording_enabled:
                db.session.add(ChannelGroupMemberAccountOff(
                    member_id=member.id, account_id=account_id))
    job_kw = {'name': job_name or f'{name} - health check', 'status': 'QUEUED'}
    job_kw.update(job)
    db.session.add(OnDemandTestJob(group_id=grp.id, **job_kw))
    db.session.flush()
    return grp


def set_check(group, **fields):
    """Reshape `group`'s one health check in place - status, schedule, profile, name -
    and return it. The replacement for adding a second OnDemandTestJob to a group a test
    already built, which the unique index refuses (dev/changelog/1077)."""
    job = group.check
    for k, v in fields.items():
        setattr(job, k, v)
    db.session.flush()
    return job


def set_guide_check(**fields):
    """Reshape the TV Guide's own health check in place, the one create_app() makes, and
    return it. No group owns it (app/check_owner.py)."""
    from app.check_owner import guide_job
    job = guide_job()
    for k, v in fields.items():
        setattr(job, k, v)
    db.session.flush()
    return job


def make_test_job(name='Job', channels=(), disabled=(), status='QUEUED', **kw):
    """The one OnDemandTestJob of a fresh group holding `channels`, Recording off on every
    member (the group is a health check until someone records from it). `disabled` is an
    iterable of channel ids whose Health check switch starts off; `kw` are column
    overrides on the job. The job is named `name`, exactly as the group is - a test that
    asserts on the name gets the string it passed."""
    grp = make_group(name=name, members=channels, in_guide=False,
                     recording=False, test_disabled=disabled,
                     job_name=name, job=dict(status=status, **kw))
    return grp.check


def make_recording(status='SCHEDULED', name=None, channel_id=None, group_id=None,
                   url=None, start_time=None, stop_time=None,
                   with_events=False, with_segment=False, **kw):
    now = _UTC_NOW()
    start = start_time if start_time is not None else now - timedelta(hours=1)
    stop = stop_time if stop_time is not None else now + timedelta(hours=1)
    rec = Recording(
        name=name or f'rec_{status.lower()}',
        url=url or 'http://example.test/live/1',
        start_time=start, stop_time=stop,
        scheduled_start_time=start, scheduled_stop_time=stop,
        status=status, channel_id=channel_id, group_id=group_id, **kw)
    db.session.add(rec)
    db.session.flush()
    if with_events:
        db.session.add(RecordingEvent(
            recording_id=rec.id, event_type=RECORDING_ABORTED, detail='seed event'))
    if with_segment:
        db.session.add(RecordingSegment(
            recording_id=rec.id, segment_number=0,
            file_path=f'/tmp/seed_{rec.id}_seg_000.ts', started_at=start,
            ended_at=stop, exit_reason='STOP_TIME_REACHED', bytes_recorded=1024))
    db.session.flush()
    return rec


def make_segment(recording, channel, started_at, ended_at, segment_number=0, **kw):
    """A RecordingSegment captured on `channel` (None for a pre-column row or one whose
    channel was deleted). ended_at=None
    is a segment still capturing."""
    seg = RecordingSegment(
        recording_id=recording.id, channel_id=channel.id if channel is not None else None,
        segment_number=segment_number,
        file_path=f'/tmp/seed_{recording.id}_seg_{segment_number:03d}.ts',
        started_at=started_at, ended_at=ended_at, bytes_recorded=1024, **kw)
    db.session.add(seg)
    db.session.flush()
    return seg


def make_channel_test(channel, all_null=True, status='FAILED', **kw):
    """A ChannelTest row. all_null=True leaves every nullable column NULL - the
    pathological row that previously 500'd detail/health rendering.

    status is a named parameter, not part of **kw, so callers can seed COMPLETED and
    CANCELLED rows without colliding with the default.

    test_ended_at is the one nullable column all_null does NOT leave empty: a NULL there
    is not a pathological value, it means the test is running right now, and every tally
    treats such a row as no result yet (app/routes/channel_tests.py::_tally). Pass
    test_ended_at=None explicitly to seed that row."""
    kw.setdefault('test_started_at', _UTC_NOW())
    kw.setdefault('test_ended_at', _UTC_NOW())
    ct = ChannelTest(
        channel_id=channel.id,
        status=status,
        **kw)
    db.session.add(ct)
    db.session.flush()
    return ct


def make_epg_entry(channel, title='Test Program', offset_minutes=0, duration_minutes=60,
                   sub_title=None, description=None, category=None, rating=None,
                   start_time=None, source_id=None, is_live=None, is_new=None):
    """One showing. `sub_title`, `description`, `category` and `rating` default to NULL
    deliberately - that is the shape most provider rows have, and it is what the airing
    search's `-word` handling has to survive (tests/test_airing_search_negation.py).

    `start_time` pins the air time outright, for a caller that has to land a row on an
    exact minute rather than an offset from now - the record-start metadata refresh finds
    a program by channel plus exact start_time (dev/changelog/1055)."""
    start = (start_time if start_time is not None
             else _UTC_NOW() + timedelta(minutes=offset_minutes))
    # The row carries the source its account owns, when it owns one - what a real import
    # stamps (DESIGN-epg-sources.md §4). NULL otherwise, as on a pre-sources database.
    if source_id is None:
        owned = EpgSource.query.filter_by(owner_account_id=channel.account_id).first()
        source_id = owned.id if owned is not None else None
    # A listing is its provider channel's (dev/changelog/2039): every account's row of the
    # stream reads this one row.
    entry = EPGEntry(
        provider_channel_id=stream_of(channel), title=title, sub_title=sub_title, description=description,
        category=category, rating=rating, source_id=source_id, is_live=is_live, is_new=is_new,
        start_time=start, stop_time=start + timedelta(minutes=duration_minutes))
    db.session.add(entry)
    db.session.flush()
    return entry



def make_guide_match(event, channel, start=None, hours=3.0, title='PFL Football', **fields):
    """A guide match of `event` on `channel` and the listing it was matched on, as the matcher
    leaves them. A sports channel's play takes its channel from the Programs search over the
    listings (auto_rules.game_sources(), dev/changelog/1637), so a match with no listing behind it
    is one nothing plays. The listing is made once per channel and start. `fields` override the
    match's own columns. One match per provider channel: a row of a stream that already has this
    match is given that one back, unchanged."""
    start = start or event.start_at
    row = dict(kind='guide', strength='strong', airing='first', title_key=title.lower(), program_title=title,
               reason='Matched on the league and both teams.')
    row.update(fields)
    # A match is its provider channel's: a second row of one stream gets the match there is.
    have = SportsMatch.query.filter_by(event_id=event.id, provider_channel_id=stream_of(channel), kind=row['kind'])
    if row['kind'] == 'guide':
        have = have.filter_by(program_start_time=start, title_key=row['title_key'])
    if have.first() is not None:
        return have.first()
    match = SportsMatch(event_id=event.id, provider_channel_id=stream_of(channel), program_start_time=start,
                        program_stop_time=start + timedelta(hours=hours), **row)
    db.session.add(match)
    if row['kind'] == 'guide' and EPGEntry.query.filter_by(provider_channel_id=stream_of(channel), start_time=start).first() is None:
        make_epg_entry(channel, title=title, start_time=start, duration_minutes=int(hours * 60))
    db.session.flush()
    return match

def seed_all():
    """Build one-of-everything and commit. Returns a Seeded namespace.

    Covers: a Recording in every status; an all-NULL ChannelTest; a group with two
    members; a standalone guide channel with an EPG program.
    """
    acc = make_account()

    guide_ch = make_channel(acc, name='Guide Channel', in_guide=True)
    make_epg_entry(guide_ch)

    m1 = make_channel(acc, name='Group Member A')
    m2 = make_channel(acc, name='Group Member B')
    group = make_group(name='Seed Group', members=[m1, m2])

    null_test = make_channel_test(guide_ch, all_null=True)

    recordings = {
        status: make_recording(
            status=status, channel_id=guide_ch.id,
            with_events=True, with_segment=(status != 'SCHEDULED'))
        for status in RECORDING_STATUSES
    }
    # One group-backed recording so group_id routes have a row too.
    group_rec = make_recording(status='COMPLETED', name='group_rec', group_id=group.id)

    db.session.commit()

    return SimpleNamespace(
        account=acc,
        guide_channel=guide_ch,
        group=group,
        group_members=[m1, m2],
        null_test=null_test,
        recordings=recordings,
        group_recording=group_rec,
    )
