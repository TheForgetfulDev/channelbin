"""Page-level scaling guards for the per-row-I/O defect class (BUGS.md 2026-07-15 10:34
`/guide` 11s, BUGS.md 2026-07-20 01:28 `/` 3s - the class nicknamed "whack-a-mole").

Wall-clock "does 100 rows take ~10x as long as 10" tests are flaky on a loaded machine, so
these count the two I/O currencies that actually caused both incidents, deterministically:
  * SQL statements executed during the request (catches N+1 ORM query patterns), and
  * real config.yaml disk parses via the app.config._parse_config_file seam (catches
    per-row load_config(), whether from route code or Jinja template filters).
Both counts must be identical for a small vs. a large seed - a page whose I/O scales with
row count fails with the ratio in the message.

Complements tests/test_scaling.py (guide API endpoints, load_config *call* count) and
tests/test_config_cache.py (the load_config mtime cache itself).

When adding a new list/grid page, add a case here: a `_seed_<page>(n)` function plus a
`test_<page>_*` method pairing it with the page's path. `PageCaseCoverageTests` at the
bottom is what makes that mandatory rather than aspirational - a new page route with
neither a case nor an allowlist entry fails there.
"""
import contextlib
import os
import sys
import types
import unittest
from unittest import mock
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_collections as cc  # noqa: E402

import app.config as config_mod  # noqa: E402
import app.channel_search_rows as rows_mod  # noqa: E402
import app.scheduler as scheduler_mod  # noqa: E402
from tests.support.seed import stream_of as _pc_of
from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import ensure_login
from tests.support.iocount import IOCounter, all_engines  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.search import unfolded_query  # noqa: E402
from tests.support import guide  # noqa: E402
from app import account_links, account_stats, check_owner, db  # noqa: E402
from app.database import (Account, AccountStatDay, AccountHost, AccountLogin, AccountSyncLog, Alert, Channel, ChannelEvent,  # noqa: E402
                          ChannelGroup, ChannelHideRule, HealthCheckProfile,
                          IgnoredAlertPattern, Login, LoginHost, OnDemandTestJob, Recording, RecordingEvent,
                          RecordingProfile, RecordingSegment, Tag, TagPattern,
                          CHANNEL_ADDED_TO_GUIDE, CHANNEL_FAILOVER_HEALTH_OBSERVATION,
                          HIDE_TARGET_NAME_GLOB,
                          RECORDING_HANDOFF, REC_STATUS_SCHEDULED)


def _seed_recordings(n):
    base = datetime.utcnow() + timedelta(days=1)
    for i in range(n):
        seed.make_recording(status='COMPLETED', name=f'rec_{i}', with_segment=True,
                            start_time=base + timedelta(hours=i),
                            stop_time=base + timedelta(hours=i, minutes=30))
    db.session.commit()


def _strand(acc, channels):
    """A finished sync of `acc` that did not list every other one of `channels`, each of those
    with a listed copy carrying the same stream: the group page, the groups list and the guide
    then ask the replacement helpers for real work at both sizes, rather than stopping at "no
    sync known" (DESIGN-channel-successors.md section 9, dev/changelog/1801)."""
    started = datetime.utcnow() - timedelta(hours=1)
    acc.last_sync_at = started + timedelta(minutes=5)
    db.session.add(AccountSyncLog(account_id=acc.id, started_at=started,
                                  completed_at=acc.last_sync_at, status='SUCCESS'))
    db.session.flush()
    for i, ch in enumerate(channels):
        ch.provider_stream_id = f'strand-{ch.id}'
        if i % 2:
            ch.last_seen_at = started + timedelta(minutes=1)
            continue
        ch.last_seen_at = started - timedelta(hours=2)
        copy = seed.make_channel(acc, name=f'{ch.name} (new)')
        copy.provider_stream_id = ch.provider_stream_id
        copy.last_seen_at = started + timedelta(minutes=1)


def _seed_groups(n):
    """n channel-kind groups (2 members each) - exercises the Groups tab (groups
    unification 4/4, changelog/238), which batches ChannelGroupMember/OnDemandTestJob
    lookups across all groups instead of the per-group `g.memberships`/`g.test_jobs`
    lazy-relationship access that would otherwise be an N+1 per row."""
    acc = seed.make_account()
    members = []
    for i in range(n):
        ch1 = seed.make_channel(acc, name=f'Group {i} Member A')
        ch2 = seed.make_channel(acc, name=f'Group {i} Member B')
        seed.make_group(name=f'Group {i}', members=[ch1, ch2])
        members += [ch1, ch2]
    _strand(acc, members)
    db.session.commit()


def _seed_pairs(n):
    """n LINKED PAIRS - a channel-kind group with a health check attached to it, which is
    the Linked pairs section of the Groups tab (changelog/323). Seeded separately from
    _seed_groups because a pair takes the merged-row path (per-check status chip, results
    span, per-check kebab entries) that an unpaired channel group never reaches."""
    acc = seed.make_account()
    for i in range(n):
        ch1 = seed.make_channel(acc, name=f'Pair {i} Member A')
        ch2 = seed.make_channel(acc, name=f'Pair {i} Member B')
        grp = seed.make_group(name=f'Pair {i}', members=[ch1, ch2])
        seed.set_check(grp, name=f'Pair {i} check', status='COMPLETED')
    db.session.commit()


def _seed_group_members(n):
    """ONE channel-kind group with n members, each carrying a test result - the unified
    group/health-check detail page (changelog/273). Its per-member work (latest test,
    disabled reason, format outlier, monitored-by-a-check, duplicate title) and its
    Activity timeline must all be batched, not queried per member."""
    acc = seed.make_account()
    channels = [seed.make_channel(acc, name=f'Member {i}') for i in range(n)]
    for ch in channels:
        seed.make_channel_test(ch, all_null=False, status='COMPLETED',
                               resolution='1920x1080', fps=60.0, bitrate_kbps=4200.0)
    seed.make_group(name='Scaling Group', members=channels)
    _strand(acc, channels)
    db.session.commit()


def _seed_channel_history(n):
    """ONE channel carrying n tests, n scored recordings, n channel events and 2n answers keeping
    it off games - the row-scaling lists on the channel page (dev/changelog/348, 2103): Test
    history, Recordings that scored it and Activity. The timeline builder loads
    every test/recording/event for the channel regardless of the page size, so a lazy
    relationship touched while rendering a row would be an N+1 here even though each list
    is paginated."""
    acc = seed.make_account()
    ch = seed.make_channel(acc, name='Scaling Channel', in_guide=True)
    base = datetime.utcnow() - timedelta(days=2)
    for i in range(n):
        seed.make_channel_test(ch, all_null=False, status='COMPLETED',
                               resolution='1920x1080', fps=60.0, bitrate_kbps=4200.0,
                               drop_count=0, quality_score=90)
        seed.make_recording(status='COMPLETED', name=f'ch_rec_{i}', channel_id=ch.id,
                            start_time=base + timedelta(hours=i),
                            stop_time=base + timedelta(hours=i, minutes=30),
                            completed_at=base + timedelta(hours=i, minutes=30),
                            health_quality_score=88)
        db.session.add(ChannelEvent(channel_id=ch.id, event_type=CHANNEL_ADDED_TO_GUIDE,
                                    detail=f'seed event {i}'))
    # And n answers keeping it off games, each naming its own game or league, with a copy on
    # another account carrying half of them: the Kept off games card (dev/changelog/1889) reads
    # every game's and league's name in one query each, never per row.
    from app.database import ChannelAvoid, SportsEvent, SportsLeague
    other = seed.make_account(name='Scaling copy')
    copy = seed.make_channel(other, name='Scaling Channel copy')
    ch.duplicate_cluster_id = copy.duplicate_cluster_id = ch.id
    # One stream: Test history lists what a check found about it on the copy too, each row
    # naming the copy (dev/changelog/2103).
    copy.provider_channel_id = ch.provider_channel_id
    for i in range(n):
        # Older than the channel's own, so the newest observation (which the step-back
        # preview asks about) is the same kind of row at every size.
        seed.make_channel_test(copy, all_null=False, status='COMPLETED', scope='stream',
                               bitrate_kbps=3000.0 + i, quality_score=80,
                               test_started_at=base, test_ended_at=base)
    for i in range(n):
        league = SportsLeague(tsdb_id=80000 + i, name=f'League {i}', sport='Pretend Ball')
        db.session.add(league)
        db.session.flush()
        event = SportsEvent(tsdb_id=90000 + i, league_id=league.id, name=f'Game {i}', start_at=base,
                            local_date=base.date())
        db.session.add(event)
        db.session.flush()
        db.session.add(ChannelAvoid(channel_id=ch.id if i % 2 else copy.id, reach='stream' if i % 3 else 'one',
                                    scope='game', event_id=event.id, reason='language', note=f'note {i}',
                                    source='remove', created_at=base))
        db.session.add(ChannelAvoid(channel_id=ch.id, reach='stream', scope='league', league_id=league.id,
                                    reason='picture', source='move', created_at=base))
    # And n IPTV output plays on it of each kind the Activity timeline lists (dev/changelog/2020):
    # a stretch of a play that moved, a redirect-mode tune-in and a play kept before stretches
    # were, each on its own account, so the rows' names and accounts are read once, never per play.
    from app.database import OutputFeedPlay, OutputFeedPlayStretch
    for i in range(n):
        acct = seed.make_account(name=f'Scaling play account {i}')
        for kind, moves in (('ended', 1), ('redirected', 0), ('ended', 0)):
            play = OutputFeedPlay(kind=kind, at=base, first_at=base, feed_id=700000 + i, label=f'play {i}',
                                  client='10.0.0.1', feed_login='tv', channel_id=ch.id, channel_name=ch.name,
                                  account_id=acct.id, seconds=60, moves=moves)
            db.session.add(play)
            db.session.flush()
            if moves:
                db.session.add(OutputFeedPlayStretch(
                    play_id=play.id, channel_id=ch.id, channel_name=ch.name, account_id=acct.id,
                    login_name='main', host='cdn.example.test', started_at=base, ended_at=base,
                    seconds=60, left_reason='client_gone', program=f'Show {i}',
                    skipped='[{"name": "Other", "why": "It was busy."}]'))
    db.session.commit()


def _scaling_channel_id():
    return Channel.query.filter_by(name='Scaling Channel').one().id


def _seed_group_provider_copies(n):
    """ONE group of n members, half on each of two accounts on one provider, each member
    the same stream id as one on the other account - every member a provider copy, so the
    group page has n/2 duplicate sets to count and badge (dev/changelog/1173, 1175). Their
    account, provider and login lookups must be batched, never per set."""
    from app import duplicate_streams
    now = datetime.utcnow()
    a = seed.make_account(name='copies-a', last_sync_at=now)
    b = seed.make_account(name='copies-b', last_sync_at=now)
    db.session.commit()
    account_links.create_provider('copies', [a.id, b.id])
    channels = []
    for i in range(max(n // 2, 1)):
        for acc in (a, b):
            ch = seed.make_channel(acc, name=f'Copy {i} {acc.name}', last_seen_at=now)
            ch.stream_url = ch.raw_stream_url = f'http://{acc.name}.example/live/u/p/{i}.ts'
            ch.provider_stream_id = str(i)
            channels.append(ch)
    seed.make_group(name='Scaling Group', members=channels)
    duplicate_streams.recompute()
    db.session.commit()


def _seed_group_auto_backups(n):
    """ONE group of n members on one account, each with a copy of its stream on a second
    account that holds no row in the group: n "auto backup" lines for the group page to
    list (dev/changelog/1893). Their rows, the narrowing and their accounts must be read
    once for the page, never per member."""
    from app import duplicate_streams
    now = datetime.utcnow()
    a = seed.make_account(name='backups-a', last_sync_at=now)
    b = seed.make_account(name='backups-b', last_sync_at=now)
    db.session.commit()
    account_links.create_provider('backups', [a.id, b.id])
    members = []
    for i in range(n):
        for acc in (a, b):
            ch = seed.make_channel(acc, name=f'Backup {i} {acc.name}', last_seen_at=now)
            ch.stream_url = ch.raw_stream_url = f'http://{acc.name}.example/live/u/p/{i}.ts'
            ch.provider_stream_id = str(i)
            if acc is a:
                members.append(ch)
    seed.make_group(name='Scaling Group', members=members)
    duplicate_streams.recompute()
    db.session.commit()


def _scaling_group_id():
    return ChannelGroup.query.filter_by(name='Scaling Group').one().id


def _seed_converting(n):
    """n CONVERTING recordings, each carrying a progress snapshot - guards the dashboard
    bg-task line's _converting_detail(), which must read only the row's own fields and add
    no per-row query (conversion-monitor feature, changelog 276)."""
    base = datetime.utcnow() + timedelta(days=1)
    for i in range(n):
        seed.make_recording(status='CONVERTING', name=f'conv_{i}',
                            start_time=base + timedelta(hours=i),
                            stop_time=base + timedelta(hours=i, minutes=30),
                            conversion_progress_pct=42.0, conversion_out_size=1234567,
                            conversion_eta_seconds=90, conversion_attempts=1,
                            conversion_updated_at=datetime.utcnow())
    db.session.commit()


def _prepare_unusable_dvr_dir():
    """os.stat answering ESTALE for the sandboxed DVR directory around the measured request
    only - the transition the storage alert is raised on. Read from the sandboxed config
    the way the page reads it, so the path is the one the readout will probe."""
    from tests.support.fakes import stale_stat
    dvr_dir = config_mod.load_config()['recording']['dvr_output_dir']
    return mock.patch('os.stat', stale_stat({dvr_dir}))


def _seed_alerts(n):
    """n unread alerts - the Alert center renders one row each, and every row runs
    the `local_time` template filter, which is the exact shape that made `/` take
    3 seconds (BUGS.md 2026-07-20 01:28). Added with the page's conversion
    (dev/changelog/446)."""
    base = datetime.utcnow() - timedelta(hours=1)
    for i in range(n):
        db.session.add(Alert(alert_type='SYNC_FAILED', severity='ERROR',
                             title=f'Sync failed for account {i}',
                             body='provider returned 502\nretrying in 15 minutes',
                             source=f'account:{i}:sync',
                             created_at=base + timedelta(seconds=i)))
    db.session.commit()


def _seed_guide_check(n):
    """_seed_guide_channels, with the guide's own check having run over them: up to six runs
    (the Health check tab's "Last runs", app/guide_check_view.py), each testing every one of
    the n channels, so the last run's list has n rows (dev/changelog/2118)."""
    from app.database import JobRun
    _seed_guide_channels(n)
    job = check_owner.guide_job()
    channels = Channel.query.order_by(Channel.id).all()
    start = datetime.utcnow() - timedelta(days=7)
    for r in range(min(n, 8)):
        t0 = start + timedelta(days=r)
        db.session.add(JobRun(job_id=f'od_job_{job.id}', started_at=t0,
                              finished_at=t0 + timedelta(minutes=30), outcome='SUCCESS'))
        for i, ch in enumerate(channels):
            seed.make_channel_test(ch, all_null=False, status='COMPLETED' if i % 2 else 'FAILED',
                                   job_id=job.id, quality_score=80,
                                   test_started_at=t0 + timedelta(seconds=i),
                                   test_ended_at=t0 + timedelta(seconds=i + 1))
    db.session.commit()


def _seed_guide_channels(n):
    acc = seed.make_account()
    rows = []
    for i in range(n):
        ch = seed.make_channel(acc, name=f'Channel {i}', in_guide=True)
        rows.append(ch)
        db.session.add(seed.EPGEntry(
            provider_channel_id=ch.provider_channel_id, title='Show',
            start_time=datetime.utcnow(),
            stop_time=datetime.utcnow() + timedelta(hours=1)))
    _strand(acc, rows)
    db.session.commit()


def _seed_readiness_shape(n):
    """n accounts, n guide groups with a recording-enabled member each, and n guide channels
    with a program - the three things the Readiness check counts over.

    Its checks look at accounts, at guide groups' memberships, at which recording members
    have ever been health checked, and at the EPG. Every one of those is a place a per-row
    query would go unnoticed, because the card renders a fixed eleven capability rows
    whatever the numbers behind them are (dev/changelog/950).
    """
    for i in range(n):
        acc = seed.make_account(name=f'Provider {i}')
        member = seed.make_channel(acc, name=f'Member {i}')
        grp = seed.make_group(name=f'Guide group {i}', members=[member])
        grp.in_guide = True
        for m in grp.memberships:
            m.recording_enabled = True
        ch = seed.make_channel(acc, name=f'Guide channel {i}', in_guide=True)
        db.session.add(seed.EPGEntry(
            provider_channel_id=ch.provider_channel_id, title='Show',
            start_time=datetime.utcnow(),
            stop_time=datetime.utcnow() + timedelta(hours=1)))
    db.session.commit()


def _seed_guide_scope(n):
    """n guide channels and n guide groups of two members each, every channel with a
    program - what the output feed serves, with a health check on half the members so the
    group's format lock has something to read."""
    acc = seed.make_account(name='Provider')
    other = seed.make_account(name='Provider B')
    # Made in one batch per account: a row at a time, these were a third of the class's
    # channel-making time (dev/changelog/2058).
    on_acc = seed.make_channels(acc, [row for i in range(n) for row in (
        dict(name=f'Guide channel {i}', in_guide=True, category_name=f'Category {i % 3}'),
        f'Member A {i}')])
    on_other = seed.make_channels(other, [f'Member B {i}' for i in range(n)])
    for i in range(n):
        ch, a, b = on_acc[2 * i], on_acc[2 * i + 1], on_other[i]
        seed.make_channel_test(a, all_null=False, status='COMPLETED')
        grp = seed.make_group(name=f'Guide group {i}', members=[a, b])
        grp.guide_sort_order = 1000 + i
        for c in (ch, a, b):
            db.session.add(seed.EPGEntry(
                provider_channel_id=c.provider_channel_id, title=f'Show {i}',
                start_time=datetime.utcnow(),
                stop_time=datetime.utcnow() + timedelta(hours=1)))
    db.session.commit()


def _enable_output_feed(t):
    t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
    ensure_login('tv', 'tv')


def _seed_guide_with_plays(n):
    """_seed_guide_scope, with four IPTV output plays in memory whatever `n` is: one live and
    one ended on a guide channel, one live and one ended on a guide group. The dashboard names
    them from one read of the whole catalog (output_feed_view.play_names, dev/changelog/1746),
    which fills each group's `plays` through serving_member. The caller ends the live ones."""
    import time

    import app.output_feed as feed
    from app.database import ChannelGroup
    _seed_guide_scope(n)
    ch = Channel.query.filter(Channel.in_guide.is_(True)).order_by(Channel.id).first()  # guide-flag-read-ok: seeding plays of the feed's own rows
    grp = ChannelGroup.query.filter(ChannelGroup.name == 'Guide group 0').one()
    member = grp.memberships[0].channel
    now = datetime.utcnow()
    for i, (feed_id, label, group_id, on, live) in enumerate((
            (feed.feed_id_of(ch), f'channel {ch.id} ({ch.name})', None, ch, True),
            (feed.feed_id_for_group(grp.id), f'group {grp.id} ({grp.name})', grp.id, member, True),
            (feed.feed_id_of(ch), f'channel {ch.id} ({ch.name})', None, ch, False),
            (feed.feed_id_for_group(grp.id), f'group {grp.id} ({grp.name})', grp.id, member, False))):
        session = feed.RelaySession(
            id=f'scaling-{i}', feed_id=feed_id, label=label, client=f'10.0.0.{i + 2}', group_id=group_id,
            channel_id=on.id, channel_name=on.name, account_id=on.account_id,
            ring=feed.Ring(feed.READ_CHUNK, 0), started_mono=time.monotonic(), started_at=now)
        if live:
            session.state = feed.STATE_STREAMING
            # A play that moved n times: its chain is drawn from memory (dev/changelog/2017).
            session.stretches = [feed.PlayStretch(on.id, on.name, on.account_id, host=f'h{k}.example.test',
                                                  login_name=f'login {k}', started_at=now,
                                                  left_reason=feed.REASON_NO_DATA) for k in range(n)]
            session.failovers = [(on.name, on.name, feed.REASON_NO_DATA)] * max(0, n - 1)
        else:
            session.state, session.reason, session.ended_at = feed.STATE_STOPPED, feed.REASON_CLIENT_GONE, now
        with feed._lock:
            feed._sessions[session.id] = session


def _seed_pip_feed(n):
    """_seed_sports_feed plus n picture-in-picture channels, every kind of picture among them and
    each with its swapped copy (dev/docs/DESIGN-pip-channels.md 4)."""
    from app.database import (PIP_SOURCE_CHANNEL, PIP_SOURCE_GAME, PIP_SOURCE_GROUP, PIP_SOURCE_SEARCH,
                              ChannelGroup, PipChannel, SportsEvent)
    _seed_sports_feed(n)
    channels = Channel.query.filter(Channel.in_guide.is_(True)).order_by(Channel.id).all()  # guide-flag-read-ok: seeding the feed's own rows
    groups = ChannelGroup.query.filter(ChannelGroup.in_guide.is_(True)).order_by(ChannelGroup.id).all()
    events = SportsEvent.query.order_by(SportsEvent.id).all()
    for i in range(n):
        row = PipChannel(name=f'PiP {i}', swapped_copy=True, on_output=True)
        if events and i % 2 == 0:
            row.main_kind, row.main_ref = PIP_SOURCE_GAME, events[i % len(events)].tsdb_id
        else:
            row.main_kind, row.main_ref = PIP_SOURCE_CHANNEL, channels[i % len(channels)].id
        if groups and i % 3 == 0:
            row.inset_kind, row.inset_ref = PIP_SOURCE_GROUP, groups[i % len(groups)].id
        elif i % 3 == 1:
            row.inset_kind, row.inset_query = PIP_SOURCE_SEARCH, 'a'
        else:
            row.inset_kind, row.inset_ref = PIP_SOURCE_CHANNEL, channels[(i + 1) % len(channels)].id
        db.session.add(row)
    db.session.commit()


def _seed_arrange(n):
    """_seed_pip_feed with every row placed, half the channels and every category given an
    output name of its own (the Arrange page, dev/changelog/1800)."""
    from app import output_arrangement
    from app.database import OutputCategory, OutputItem
    _seed_pip_feed(n)
    output_arrangement.reconcile()
    for i, item in enumerate(OutputItem.query.order_by(OutputItem.id).all()):
        if i % 2 == 0:
            item.name = f'Output name {i}'
    for cat in OutputCategory.query.all():
        cat.name = f'Folder {cat.id}'
    db.session.commit()


def _fullest_category_url():
    """The page of the output category holding the most items, after a seed."""
    from app.database import OutputItem
    counts = {}
    for item in OutputItem.query.all():
        counts[item.category_id] = counts.get(item.category_id, 0) + 1
    return f'/iptv-output/arrange/{max(counts, key=counts.get)}'


def _seed_dynamic(n):
    """_seed_arrange with a category built on a channel collection a search fills
    (dev/changelog/1869, dev/changelog/2262): `n` channels outside the TV Guide that its search
    finds, the first left out of the collection, the second no longer matching and the third
    turned off for players on the category's page."""
    from app import dynamic_categories
    from app.database import OutputDynamicMember
    _seed_arrange(n)
    account = seed.make_account('Dynamic')
    seed.make_channels(account, [f'Film {i:04d}' for i in range(n)], category_name='Scaling Films')
    db.session.commit()
    made = dynamic_categories.make('Films by search', 'f.cat=Scaling+Films')
    owner = cc.of_collection(made['collection_id'])
    members = OutputDynamicMember.query.filter_by(collection_id=owner.id).order_by(OutputDynamicMember.id).all()
    cc.set_left_out(members[0].id, True, cc.OF_COLLECTION)
    dynamic_categories.set_output_off(members[2].id, True)
    stray = db.session.get(Channel, members[1].channel_id)
    stray.category_name = 'Elsewhere'
    db.session.commit()
    cc.refresh([owner], 'sync')
    db.session.remove()


def _dynamic_category_url():
    from app.database import OUTPUT_CATEGORY_DYNAMIC, OutputCategory
    return f"/iptv-output/arrange/{OutputCategory.query.filter_by(origin=OUTPUT_CATEGORY_DYNAMIC).one().id}"


def _seed_own_category(n):
    """_seed_dynamic with a category of the owner's own (dev/changelog/2466): that collection, `n`
    channels put in by hand that are in another category too, and a bar over it."""
    from app import output_arrangement, output_listings
    from app.database import ChannelCollection, OutputCategory
    _seed_dynamic(n)
    own = output_arrangement.make_category('Mine')['id']
    account = seed.make_account('By hand')
    ids = [ch.id for ch in seed.make_channels(account, [f'Hand {i:04d}' for i in range(n)], category_name='Scaling Hand')]
    db.session.commit()
    other = output_arrangement.make_category('Mine too')['id']
    films = ChannelCollection.query.filter_by(name='Films by search').one().id
    output_listings.add(own, ids, [], [films])
    output_listings.add(other, ids, [], [])
    output_listings.set_bar(own, True, None, None)
    assert OutputCategory.query.filter_by(id=own).count() == 1
    db.session.remove()


def _own_category_url():
    from app.database import OutputCategory
    return f"/iptv-output/arrange/{OutputCategory.query.filter_by(name='Mine').one().id}"


def _seed_collections(n):
    """n channel collections, half filled by a search and on the IPTV output as a category
    (dev/changelog/2262) and half by hand, each holding two channels (the Channel collections
    list, dev/changelog/2260). Each by hand is in a category of the owner's own."""
    from app import dynamic_categories, output_arrangement, output_listings
    account = seed.make_account('Collections')
    ids = [ch.id for ch in seed.make_channels(account, [f'Set {i:04d}' for i in range(2)], category_name='Scaling Sets')]
    db.session.commit()
    for i in range(n):
        if i % 2:
            dynamic_categories.make(f'By search {i:04d}', 'f.cat=Scaling+Sets')
        else:
            made = cc.make_collection(f'By hand {i:04d}', None, ids)
            own = output_arrangement.make_category(f'Own {i:04d}')['id']
            output_listings.add(own, collection_ids=[made['id']])
    db.session.remove()


def _seed_collection(n):
    """One channel collection a search fills with n channels: one left out, one with its Health
    check switch off, one the search no longer finds and one added by hand, so its page draws
    every status from one read (dev/changelog/2260)."""
    from app.database import OutputDynamicMember
    account = seed.make_account('Collection')
    seed.make_channels(account, [f'Show {i:04d}' for i in range(n)], category_name='Scaling Shows')
    extra = seed.make_channels(account, ['By hand'], category_name='Elsewhere')[0].id
    db.session.commit()
    made = cc.make_collection('Shows by search', 'f.cat=Scaling+Shows', [extra])
    members = OutputDynamicMember.query.filter_by(collection_id=made['id']).order_by(OutputDynamicMember.id).all()
    cc.set_left_out(members[0].id, True)
    cc.set_check_off(members[1].id, True)
    stray = db.session.get(Channel, members[2].channel_id)
    stray.category_name = 'Elsewhere'
    db.session.commit()
    cc.refresh([cc.of_collection(made['id'])], 'sync')
    db.session.remove()


def _collection_url():
    from app.database import ChannelCollection
    return f'/channel-collections/{ChannelCollection.query.one().id}'


#: The login _seed_arrange_login() arranges, at a fixed id so the page's address is fixed.
ARRANGED_LOGIN_ID = 4242


def _seed_arrange_login(n):
    """_seed_arrange with one login that has something of its own everywhere it can: a name for
    every other item and every category, every other item in another category, its own category
    order and its own order inside every category (the Arrange page's login view,
    dev/changelog/1804)."""
    import json
    from app.database import (OutputCategory, OutputFeedLogin, OutputItem, OutputLoginCategory,
                              OutputLoginItem)
    _seed_arrange(n)
    cats = [c.id for c in OutputCategory.query.order_by(OutputCategory.id)]
    db.session.add(OutputFeedLogin(id=ARRANGED_LOGIN_ID, name='Mom', username='mom', password='mom',
                                   category_order=json.dumps(cats[::-1])))
    by_cat = {}
    for i, item in enumerate(OutputItem.query.order_by(OutputItem.id).all()):
        moved = cats[(cats.index(item.category_id) + 1) % len(cats)] if i % 2 else None
        db.session.add(OutputLoginItem(login_id=ARRANGED_LOGIN_ID, item_id=item.id,
                                       name=f'Mom name {i}' if i % 2 == 0 else None, category_id=moved))
        by_cat.setdefault(moved or item.category_id, []).append(item.id)
    for cat_id in cats:
        db.session.add(OutputLoginCategory(login_id=ARRANGED_LOGIN_ID, category_id=cat_id,
                                           name=f'Mom folder {cat_id}',
                                           item_order=json.dumps(by_cat.get(cat_id, [])[::-1])))
    db.session.commit()


def _seed_iptv_output(n):
    """The IPTV Output page at its widest: the guide scope with its sports channels and n
    picture-in-picture channels, n lines of Recent plays, n IPTV players watching n different channels
    (dev/changelog/1526), and n logins for other users, each with a play and a line (dev/changelog/1760),
    every other one with a channel list of its own (dev/changelog/1764) and every third with
    accounts of its own (dev/changelog/1765)."""
    import json
    import time
    import app.output_feed as feed
    from app.database import FEED_PLAY_ENDED, FEED_PLAY_REFUSED, OutputFeedLogin, OutputFeedPlay
    from app.database import OutputFeedPlayStretch
    _seed_pip_feed(n)
    now = datetime.utcnow()
    guide_ids = [feed.feed_id_of(c) for c in Channel.query.filter(Channel.in_guide.is_(True)).all()]  # guide-flag-read-ok: seeding the feed's own rows
    account_ids = sorted({c.account_id for c in Channel.query.all()})
    # Every third login plays from accounts of its own, each a different set, so a page that
    # asked for each login's catalog again would grow with them (dev/changelog/1765).
    logins = [OutputFeedLogin(name=f'User {i}', username=f'user{i}', password=f'pw{i}', max_streams=2,
                              lineup=json.dumps(guide_ids[:i + 1]) if i % 2 else None,
                              accounts=json.dumps(account_ids[:i % len(account_ids) + 1]) if i % 3 == 0 else None)
              for i in range(n)]
    db.session.add_all(logins)
    db.session.flush()
    watched = Channel.query.filter(Channel.in_guide.is_(True)).order_by(Channel.id).limit(n).all()  # guide-flag-read-ok: seeding the feed's own rows
    for i, ch in enumerate(watched):
        login = logins[i % len(logins)]
        play = OutputFeedPlay(feed_login=login.username,
            kind=FEED_PLAY_REFUSED if i % 2 else FEED_PLAY_ENDED, at=now - timedelta(minutes=i),
            first_at=now - timedelta(minutes=i + 5), feed_id=feed.feed_id_of(ch),
            label=f'channel {ch.id} ({ch.name})', client='192.168.1.23', channel_id=ch.id,
            channel_name=ch.name, account_id=ch.account_id, message='The IPTV player stopped watching.',
            moves=0 if i % 2 else 1)
        db.session.add(play)
        db.session.flush()
        if not i % 2:
            # Each ended play's chain, read from its stored stretches (dev/changelog/2017).
            for k in range(2):
                db.session.add(OutputFeedPlayStretch(
                    play_id=play.id, position=k, channel_id=ch.id, channel_name=ch.name,
                    account_id=ch.account_id, login_name=f'login {k}', host=f'h{k}.example.test',
                    started_at=now, ended_at=now, seconds=60, left_reason=feed.REASON_NO_DATA,
                    program='Show', skipped='[{"name": "x", "why": "busy"}]'))
        s = feed.RelaySession(
            id=f'scale-{i}', feed_id=feed.feed_id_of(ch), label=f'channel {ch.id} ({ch.name})',
            client=f'192.168.1.{i}', group_id=None, channel_id=ch.id, channel_name=ch.name,
            account_id=ch.account_id, ring=feed.Ring(1024, 0), started_mono=time.monotonic(),
            feed_login_id=login.id, feed_login=login.username)
        s.state = feed.STATE_STREAMING
        s.stretches = [feed.PlayStretch(ch.id, ch.name, ch.account_id, host='h.example.test', login_name='main',
                                        started_at=now)]
        s._leg = s.stretches[0]
        with feed._lock:
            feed._sessions[s.id] = s
    db.session.commit()


@contextlib.contextmanager
def _relays_stopped_after():
    """The seeded IPTV players are live relay sessions, which a test may not leave running."""
    import app.output_feed as feed
    try:
        yield
    finally:
        feed.stop_all()


def _enable_output_feed_wide(t):
    """The feed on with room for every seeded IPTV player, so the page draws them all."""
    t.sandbox_config({'integrations': {'output_feed': {'enabled': True, 'max_viewers': 500}}})
    ensure_login('tv', 'tv')


def _seed_mcp_history(n):
    """The AI MCP page's History, n lines of every kind (dev/changelog/1815)."""
    from datetime import datetime, timedelta
    from app import database as dbm
    now = datetime.utcnow()
    rows = []
    for i in range(n):
        for j, kind in enumerate(dbm.MCP_EVENT_KINDS):
            at = now - timedelta(minutes=i * 20 + j)
            rows.append(dbm.McpEvent(kind=kind, at=at, first_at=at, address=f'10.0.0.{i % 250}',
                                     client='claude-code 2.1.214', tool='recording_story',
                                     detail='recording_id: 88', count=1 + i % 3))
    db.session.add_all(rows)
    db.session.commit()


def _enable_mcp(t):
    from werkzeug.security import generate_password_hash
    t.sandbox_config({'integrations': {'mcp': {'enabled': True,
                                               'api_key_hash': generate_password_hash('k')}}})


def _seed_sports_feed(n):
    """The guide scope, plus ChannelBin's own sports channels on the output feed: a league followed
    whole with its numbered channels on, n teams each with its channel on, and n games each listed
    by n channels' guides (app/sports_feed.py, dev/changelog/1517)."""
    from app.database import (SportsEvent, SportsFeedChannel, SportsFollow, SportsLeague, SportsMatch,
                              SportsTeam)
    _seed_guide_scope(n)
    now = datetime.utcnow()
    league = SportsLeague(tsdb_id=9100, name='Feed league', sport='Pretend Ball', match_terms='[]',
                          feed_league_channels=True)
    db.session.add(league)
    db.session.flush()
    db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
    acc = seed.make_account(name='Sports feed')
    channels = seed.make_channels(acc, [f'Local {i}' for i in range(n)])
    # Read once per channel, never per game: stream_of() queries and flushes, and n x n
    # calls of it were most of this seed's time (dev/changelog/2057).
    pc_ids = [ch.provider_channel_id for ch in channels]
    matches = []
    for i in range(n):
        db.session.add(SportsTeam(tsdb_id=3000 + i, full_name=f'Team {i}'))
        db.session.add(SportsFeedChannel(league_id=league.id, team_tsdb_id=3000 + i, enabled=True))
        db.session.add(SportsFeedChannel(league_id=league.id, number=i + 1))
        start = now + timedelta(hours=1 + i)
        # Every other game opened with Go live now (dev/changelog/1530).
        opened = dict(live_now_at=now, live_now_until=start + timedelta(hours=5)) if i % 2 else {}
        event = SportsEvent(tsdb_id=600000 + i, league_id=league.id, name=f'Game {i}', home_team_id=3000 + i,
                            away_team_id=3000 + (i + 1) % n, home_name=f'Team {i}', away_name='Away',
                            start_at=start, local_date=start.date(), feed_number=i + 1, **opened)
        db.session.add(event)
        db.session.flush()
        matches += [dict(event_id=event.id, provider_channel_id=pc_id, kind='guide', strength='strong',
                         airing='first', program_start_time=start,
                         program_stop_time=start + timedelta(hours=3), title_key='game',
                         reason='seeded') for pc_id in pc_ids]
    # n x n rows (6,400 at LARGE) in one executemany: through the ORM one object at a time they
    # were a quarter of this seed's CPU at LARGE, 2.44 s to 1.85 (dev/changelog/1906).
    db.session.execute(db.insert(SportsMatch), matches)
    db.session.commit()


def _seed_get_started(n):
    """The Readiness shape, plus n health check results and n recordings - every table the
    Get started page's steps read (dev/changelog/1280). The page draws a fixed eight steps
    whatever the numbers are, so a per-row read behind one of them would go unseen."""
    _seed_readiness_shape(n)
    for ch in seed.Channel.query.all():
        seed.make_channel_test(ch)
        seed.make_recording(status='COMPLETED', channel_id=ch.id)
    db.session.commit()


def _seed_search_channels(n):
    """n channels with a program each, plus the three things the channel search's row
    payload enriches beyond the channel row itself (dev/changelog/398): a duplicate cluster,
    a group membership and a tag that matches by pattern.

    The cluster and the group are a FIXED size at both seed sizes on purpose - they exist so
    those enrichment queries run at all, and anything that grows with n would be measuring
    the seed rather than the endpoint. Every enrichment must be one query for the whole page:
    the search re-runs on every keystroke, so a per-row lookup here is a page-size worth of
    queries per character typed."""
    acc = seed.make_account(name='Scaling Account')
    now = datetime.utcnow()
    channels = seed.make_channels(acc, [dict(name=f'Channel {i}', health_score=50.0 + (i % 40))
                                        for i in range(n)],
                                  category_name='Sports', last_seen_at=now)
    for ch in channels:
        db.session.add(seed.EPGEntry(
            provider_channel_id=ch.provider_channel_id, title='Wembley Show', sub_title='Part One',
            description='Liverpool play at Wembley',
            start_time=now - timedelta(minutes=5),
            stop_time=now + timedelta(hours=1)))
    for ch in channels[:3]:
        ch.stream_url = 'http://example.test/live/shared/cluster/1'
    # And a cluster keyed on the provider's stream id, the fold's other key
    # (dev/changelog/1172): its row payload names the provider, which is one more lookup
    # that has to be per page. Putting the account on a provider recomputes the fold.
    for ch in channels[3:5]:
        ch.provider_stream_id = '777'
    db.session.flush()
    account_links.create_provider('Scaling Provider', [acc.id])
    seed.make_group(name='Scaling Search Group', members=channels[:2])
    tag = Tag(name='scaling-tag')
    db.session.add(tag)
    db.session.flush()
    db.session.add(TagPattern(tag_id=tag.id, pattern='Wembley'))
    db.session.commit()


def _seed_search_groups(n):
    """n channel GROUPS, each with two members - the row kind dev/changelog/811 added.

    The groups are what scales here, which is the whole point: a group row carries a member
    count, a recording-enabled count, a health score, the member it would record from and
    what that member is airing, and `DESIGN-group-search-rows.md` §5.2's fourth rule is that
    NONE of those may be resolved per row. Resolved per row they are five lookups per group
    per keystroke, which is exactly the defect class this file exists for.

    Two members each rather than one, so `pick_best_member` actually has a choice to rank
    and the format lock has something to filter - a one-member group would let a per-group
    ranking query hide behind a trivial answer.

    THE NAMES INTERLEAVE THE TWO KINDS ON PURPOSE. The default sort is the name, so naming
    every group after every channel would put page 1 entirely in one kind at the large seed
    and both kinds at the small one - and the query counts would then differ because the
    page held different ROW KINDS, which is a property of the seed rather than of the
    endpoint. `Item 007 Feed 0/1` sorts immediately before `Item 007 Group` at every size.
    """
    acc = seed.make_account(name='Scaling Group Account')
    now = datetime.utcnow()
    made = seed.make_channels(acc, [dict(name=f'Item {i:03d} Feed {j}', health_score=50.0 + j)
                                    for i in range(n) for j in range(2)],
                              category_name='Sports', last_seen_at=now)
    for i in range(n):
        members = []
        for ch in made[2 * i:2 * i + 2]:
            db.session.add(seed.EPGEntry(
                provider_channel_id=ch.provider_channel_id, title='Wembley Show', sub_title='Part One',
                description='Liverpool play at Wembley',
                start_time=now - timedelta(minutes=5),
                stop_time=now + timedelta(hours=1)))
            members.append(ch)
        seed.make_group(name=f'Item {i:03d} Group', members=members)
    db.session.commit()


def _seed_replacements(n):
    """n channels the account's last sync did not list, each with a listed row carrying the
    same stream, a scheduled recording and an accepted EPG key; every other one is in a group
    and the rest hold a guide row of their own - the Replacements page
    (dev/docs/DESIGN-channel-successors.md section 9). Both halves of the stranded set, the
    proposals, the group chips and every carry fact must be batched, never read per channel."""
    from app.database import AccountSyncLog, EpgChannelKey, EPG_KEY_ACCEPTED, EPG_KEY_ORIGIN_MANUAL
    acc = seed.make_account(name='Renumbered')
    source = seed.make_epg_source(acc)
    started = datetime.utcnow() - timedelta(hours=1)
    acc.last_sync_at = started + timedelta(minutes=5)
    db.session.add(AccountSyncLog(account_id=acc.id, started_at=started,
                                  completed_at=acc.last_sync_at, status='SUCCESS'))
    grouped = []
    for i in range(n):
        old = seed.make_channel(acc, name=f'Old {i}', notes=f'note {i}', in_guide=bool(i % 2))
        old.provider_stream_id = str(5000 + i)
        old.last_seen_at = started - timedelta(hours=2)
        new = seed.make_channel(acc, name=f'New {i}')
        new.provider_stream_id = str(5000 + i)
        new.last_seen_at = started + timedelta(minutes=1)
        seed.make_recording(status='SCHEDULED', channel_id=old.id)
        db.session.add(EpgChannelKey(provider_channel_id=seed.stream_of(old), source_id=source.id, key=f'old.{i}',
                                     origin=EPG_KEY_ORIGIN_MANUAL, status=EPG_KEY_ACCEPTED))
        if not i % 2:
            grouped.append(old)
    seed.make_group(name='Stranded', members=grouped)
    db.session.commit()


def _seed_tags(n):
    """n tags, each carrying two match patterns - the Tags list (dev/changelog/448). The
    patterns cell renders per row off `tag.patterns`, which is a lazy relationship: without
    the route's selectinload that is one extra SELECT per tag. The `usage` column is the
    other per-row hazard here and must stay one config read plus one profiles query, however
    many tags exist."""
    for i in range(n):
        tag = Tag(name=f'scaling-tag-{i}', color='#58a6ff')
        db.session.add(tag)
        db.session.flush()
        db.session.add(TagPattern(tag_id=tag.id, pattern=f'MARKER{i}'))
        db.session.add(TagPattern(tag_id=tag.id, pattern=f'marker-alt-{i}'))
    db.session.commit()


def _seed_hide_rules(n):
    """n global name-pattern rules - the Hide Rules page (dev/changelog/780). The page's
    own row rendering is client-side (hide-rules.js, from the embedded rules_json), so what
    can scale here is the route's own query count: the rules list (one .all()) plus the
    three Channel aggregate COUNTs it renders into the summary tiles, none of which grow
    with the number of rules."""
    for i in range(n):
        db.session.add(ChannelHideRule(target=HIDE_TARGET_NAME_GLOB, pattern=f'SCALE{i}*',
                                       account_id=None, enabled=True))
    db.session.commit()


def _seed_auto_rules(n):
    """n auto-record rules (DESIGN-autoschedule.md §8), each with a ledger row of every verdict
    and a scheduled plus a finished recording, alternating paused, profiled, broken and with a
    problem - the Rules list (dev/changelog/1189). Each rule's search names an account and a
    channel and its pick names a channel or a group, so every name the list reads for a row
    is there to be looked up: auto_rules_view.list_context() reads the next recordings, the
    cap counts and those names in a fixed number of grouped queries however many rules
    there are."""
    from app.database import (RULE_MATCH_ACTIONS, RULE_MATCH_SCHEDULED, AutoRule, RuleMatch,
                              SportsLeague)
    profile = RecordingProfile(name='Scaling profile', pre_padding_minutes=2,
                               post_padding_minutes=30)
    db.session.add(profile)
    # Half the rules name a team by id with no stored game, so the edit dialog's team name is
    # read for every rule at once (dev/changelog/1490).
    league = SportsLeague(tsdb_id=8200, name='Scaling rules league', match_terms='[]')
    db.session.add(league)
    acc = seed.make_account(name='Scaling rules account')
    db.session.flush()
    now = datetime.utcnow()
    for i in range(n):
        ch = seed.make_channel(acc, name=f'Rule channel {i}')
        group = seed.make_group(name=f'Rule group {i}', members=[ch]) if i % 2 else None
        rule = AutoRule(name=f'Rule {i}',
                        search_params=f'q=show{i}&f.acct={acc.id}&f.chan={ch.id}&grain=airings',
                        enabled=i % 2 == 0, profile_id=profile.id if i % 3 == 0 else None,
                        skip_repeats=True, limit_count=1 if i % 4 == 0 else None,
                        limit_window_hours=120 if i % 4 == 0 else None,
                        max_upcoming=None if i % 5 else 3, revision=1,
                        last_evaluated_at=now - timedelta(minutes=i),
                        last_guide_reach=now + timedelta(days=2) if i % 2 else None,
                        last_error='The search names a tag that is gone.' if i % 7 == 0 else None,
                        last_problems='"Show" could not be placed.' if i % 7 == 3 else None,
                        sports_league_id=league.id if i % 2 else None,
                        sports_team_tsdb_id=9000 + i if i % 2 else None)
        db.session.add(rule)
        db.session.flush()
        base = now + timedelta(days=2, hours=i)
        nxt = seed.make_recording(status=REC_STATUS_SCHEDULED, name=f'rule_{i}_next',
                                  rule_id=rule.id, start_time=base,
                                  stop_time=base + timedelta(minutes=30))
        seed.make_recording(status='COMPLETED', name=f'rule_{i}_done', rule_id=rule.id,
                            start_time=base - timedelta(days=7),
                            stop_time=base - timedelta(days=7) + timedelta(minutes=30))
        for j, action in enumerate(RULE_MATCH_ACTIONS):
            start = now + timedelta(days=1, hours=j)
            db.session.add(RuleMatch(
                rule_id=rule.id, title_key=f'show {i}', episode_key=str(j),
                program_title=f'Show {i}', program_start_time=start,
                program_stop_time=start + timedelta(minutes=30), action_taken=action,
                channel_id=ch.id, group_id=group.id if group else None,
                recording_id=nxt.id if action == RULE_MATCH_SCHEDULED else None,
                detail='Scheduled with a warning: the account is full.'))
    db.session.commit()


def _seed_auto_rule_history(n):
    """One auto-record rule with n ledger rows on each side of now - every verdict, picks
    whose recordings are scheduled, finished, failed, cancelled and deleted, each on its own
    channel or group - the rule's own page (dev/changelog/1189). page_context() reads the
    ledger, the recordings it names and those names in four queries, and History renders a
    page of rows however long it is."""
    from app.database import (
        RULE_MATCH_ACTIONS, RULE_MATCH_SCHEDULED, AutoRule, RuleMatch)
    acc = seed.make_account(name='Scaling history account')
    db.session.flush()
    now = datetime.utcnow()
    rule = AutoRule(name='Scaling history rule', search_params='q=race&grain=airings',
                    enabled=True, skip_repeats=True, revision=1,
                    last_evaluated_at=now - timedelta(minutes=5),
                    last_guide_reach=now + timedelta(days=2))
    db.session.add(rule)
    db.session.flush()
    statuses = (REC_STATUS_SCHEDULED, 'COMPLETED', 'FAILED', 'ABORTED')
    for i in range(n):
        ch = seed.make_channel(acc, name=f'History channel {i}')
        group = seed.make_group(name=f'History group {i}', members=[ch]) if i % 2 else None
        for side in (-1, 1):
            start = now + side * timedelta(days=1 + i % 20, hours=i)
            action = RULE_MATCH_ACTIONS[i % len(RULE_MATCH_ACTIONS)]
            rec_id, removed = None, None
            if action == RULE_MATCH_SCHEDULED:
                if i % 3 == 2:
                    removed = REC_STATUS_SCHEDULED
                else:
                    rec_id = seed.make_recording(
                        status=statuses[i % len(statuses)] if side < 0 else REC_STATUS_SCHEDULED,
                        name=f'history_{i}_{side}', rule_id=rule.id, start_time=start,
                        stop_time=start + timedelta(hours=1)).id
            db.session.add(RuleMatch(
                rule_id=rule.id, title_key=f'race {i} {side}', episode_key='',
                program_title=f'Race {i}', program_sub_title='Final',
                program_start_time=start, program_stop_time=start + timedelta(hours=1),
                action_taken=action, channel_id=ch.id, group_id=group.id if group else None,
                recording_id=rec_id, removed_status=removed,
                detail='Scheduled on a channel. Moved with the program from A to B.'))
    db.session.commit()


def _seed_sports_leagues(n):
    """n followed leagues, each with its queue rows and upcoming games, half of them team follows:
    the Sports page of every league (dev/changelog/1444, the Sports rebuild). Each game is carried
    on n channels, each with a health check, so the summary of its channels is read
    (dev/changelog/1838); every fifth is named only by event channels, so Record reads every
    league's GameIndex; every third has a rule's scheduled recording, for its row and Recording
    soon; every fourth is three weeks out, so its league is under Between seasons."""
    from app.database import (AutoRule, RecordingSports, SportsEvent, SportsFetch, SportsFollow, SportsLeague,
                              SportsMatch)
    now = datetime.utcnow()
    acc = seed.make_account(name='Scaling sports list')
    made = seed.make_channels(acc, [row for i in range(n) for row in (
        dict(name=f'List sports {i}', health_score=60 + i % 40),
        dict(name=f'NEXT | League slot {i}', category_name='Slots'))])
    channels, slots = made[0::2], made[1::2]
    for i, ch in enumerate(channels):
        seed.make_channel_test(ch, all_null=False, status='COMPLETED' if i % 3 else 'FAILED',
                               resolution='1920x1080', fps=60)
    # Once per channel, not per game (dev/changelog/2057).
    channel_pcs = [ch.provider_channel_id for ch in channels]
    slot_pcs = [(slot, slot.provider_channel_id) for slot in slots]
    rule = AutoRule(name='Scaling sports games', search_params='grain=airings', enabled=True)
    db.session.add(rule)
    db.session.flush()
    for i in range(n):
        league = SportsLeague(tsdb_id=9000 + i, name=f'League {i}', sport='Pretend Ball', current_season='2099')
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=(100 if i % 2 else 0), rule_id=0))
        db.session.add(SportsFetch(target=f'next:{league.tsdb_id}', kind='next', league_id=league.id,
                                   last_at=now, next_due_at=now + timedelta(hours=9), outcome='ok'))
        start = now + timedelta(days=21 if i % 4 == 3 else 0, hours=i + 1)
        event = SportsEvent(tsdb_id=500000 + i, league_id=league.id, name=f'Game {i}', season='2099', round=1,
                            home_team_id=100, away_team_id=200 + i, home_name='Reds', away_name=f'Team {i}',
                            start_at=start, local_date=start.date(), guide_start=start)
        db.session.add(event)
        db.session.flush()
        if i % 5 == 0:
            for slot, pc_id in slot_pcs:
                db.session.add(SportsMatch(event_id=event.id, provider_channel_id=pc_id, kind='channel_name',
                                           program_start_time=start, title_key=slot.name.lower(), episode_key='',
                                           program_title=slot.name, strength='strong', airing='unknown', reason='Read.'))
        else:
            for pc_id in channel_pcs:
                db.session.add(SportsMatch(event_id=event.id, provider_channel_id=pc_id, kind='guide', program_start_time=start,
                                           program_stop_time=start + timedelta(hours=3), title_key='game',
                                           program_title='Game', strength='strong', airing='first', reason='Matched.'))
        if i % 3 == 0:
            rec = seed.make_recording(status='SCHEDULED', name=f'Game {i}', channel_id=channels[i].id,
                                      start_time=start, stop_time=start + timedelta(hours=3), rule_id=rule.id)
            db.session.flush()
            db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=event.tsdb_id, league_name=league.name,
                                           event_name=event.name, strength='strong', airing='first', reason='x',
                                           linked_at=now, updated_at=now))
    db.session.commit()


def _seed_sports_kept_off(n):
    """_seed_sports_leagues plus, on n provider streams of two copies each, a league answer, a -100
    and a hide the stop-using dialog set, and as many -100s and hides set by hand, which the list
    reads and leaves out: the Sports page's Kept off tab (channel_avoids.standing_list(),
    dev/changelog/2021)."""
    from app import channel_avoids
    from app.channel_hiding import set_hidden_override
    from app.database import SportsEvent
    from app.health_score import set_manual_adjustment
    _seed_sports_leagues(n)
    event = SportsEvent.query.order_by(SportsEvent.id).first()
    acc1 = seed.make_account(name='Kept one')
    acc2 = seed.make_account(name='Kept two')
    made = seed.make_channels(acc1, [f'Kept {i}' for i in range(n * 3)] + [f'By hand {i}' for i in range(n)])
    streams, own = made[:n * 3], made[n * 3:]
    for a, b in zip(streams, seed.make_channels(acc2, [f'Kept {i}' for i in range(n * 3)])):
        a.duplicate_cluster_id = b.duplicate_cluster_id = a.id
    db.session.commit()
    for i in range(n):
        channel_avoids.act(channel_avoids.AVOID_LEAGUE, [streams[i].id], channel_avoids.REACH_STREAM,
                           channel_avoids.REASON_LANGUAGE, f'note {i}', channel_avoids.SOURCE_REMOVE, event=event)
        channel_avoids.act(channel_avoids.KEEP_LAST, [streams[n + i].id], channel_avoids.REACH_STREAM,
                           channel_avoids.REASON_BROADCAST, '', channel_avoids.SOURCE_MOVE, where='a test')
        channel_avoids.act(channel_avoids.KEEP_HIDE, [streams[2 * n + i].id], channel_avoids.REACH_STREAM,
                           channel_avoids.REASON_PICTURE, '', channel_avoids.SOURCE_HISTORY)
        set_manual_adjustment(own[i], -100, 'by hand')
        set_hidden_override(own[i], True)
    db.session.commit()


def _every_leagues_automatic_checks_on(t):
    """Every scaling league's automatic health check on, so the Sports page reads each event's
    progress across leagues (game_auto_check.lines_for())."""
    t.sandbox_config({'sports_data': {'game_times': {'leagues': {
        str(9000 + i): {'auto_check': {'rule': 'checks', 'count': 6, 'skip': 24}} for i in range(100)}}}})


def _espn_league(tsdb_id):
    """A league ESPN is asked about, so its stored networks are shown."""
    from app import sports_espn
    from app.database import SOURCE_FETCH_DAY
    return mock.patch.dict(sports_espn.LEAGUES, {tsdb_id: sports_espn.EspnLeague('pretend/ball', SOURCE_FETCH_DAY)})


def _seed_with_espn(seed_fn):
    """seed_fn, then an ESPN game tied to every stored game, each listing networks by market."""
    def seed_all(n):
        import json
        from app.database import SOURCE_GAME_SCHEDULED, SportsEvent, SportsSourceGame
        seed_fn(n)
        nets = json.dumps([{'name': 'ESPN+', 'kind': 'Streaming', 'market': 'National'},
                           {'name': 'Home Net', 'kind': 'TV', 'market': 'Home'},
                           {'name': 'Away Net', 'kind': 'TV', 'market': 'Away'}])
        for e in SportsEvent.query.all():
            db.session.add(SportsSourceGame(
                source='espn', source_id=str(e.tsdb_id), league_id=e.league_id, start_at=e.start_at, name=e.name,
                state=SOURCE_GAME_SCHEDULED, state_seen_at=e.start_at, first_seen=e.start_at, last_seen=e.start_at,
                tsdb_event_id=e.tsdb_id, networks=nets))
        db.session.commit()
    return seed_all


def _seed_sports_league_page(n):
    """One followed league with n upcoming games, n teams each with its sports channel on, n queue
    rows, n tied categories, n guide matches per game on n channels and n event channels naming each
    game, every other game opened with Go live now: a league's own page with its Where it's on
    column, its row menus and Matching card (dev/changelog/1463, 1472, 1530). A third of the games
    are named only by the event channels, a third have a rule's scheduled recording and a third one
    recording now, so each row's Record, pill and Manage recording are all read (dev/changelog/1539)."""
    from app.database import (AutoRule, RecordingSports, SportsEvent, SportsFeedChannel, SportsFetch, SportsFollow,
                              SportsLeague, SportsLeagueCategory, SportsMatch, SportsTeam)
    now = datetime.utcnow()
    league = SportsLeague(tsdb_id=9000, name='Scaling league', sport='Pretend Ball', current_season='2099',
                          match_terms='["Scaling league"]', trust_sample=n, trust_agreed=n)
    db.session.add(league)
    db.session.flush()
    db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
    acc = seed.make_account(name='Scaling sports')
    made = seed.make_channels(acc, [dict(name=f'Sports {i}', category_name=f'Scaling league {i}') for i in range(n)]
                              + [dict(name=f'NEXT | Scaling league slot {i}', category_name='Slots') for i in range(n)])
    channels, slots = made[:n], made[n:]
    events = []
    for i in range(n):
        db.session.add(SportsTeam(tsdb_id=1000 + i, full_name=f'Team {i}'))
        db.session.add(SportsFeedChannel(league_id=league.id, team_tsdb_id=1000 + i, enabled=True))
        db.session.add(SportsFetch(target=f'round:9000:2099:{i}', kind='round', league_id=league.id,
                                   last_at=now, next_due_at=now + timedelta(hours=9), outcome='ok'))
        db.session.add(SportsLeagueCategory(league_id=league.id, category_name=f'Scaling league {i}'))
        start = now + timedelta(hours=i + 1)
        event = SportsEvent(tsdb_id=500000 + i, league_id=league.id, name=f'Game {i}', season='2099', round=i,
                            home_team_id=1000 + i, away_team_id=1000, home_name=f'Team {i}', away_name='Team 0',
                            start_at=start, local_date=start.date(), guide_start=start + timedelta(hours=12),
                            **(dict(live_now_at=now, live_now_until=start + timedelta(hours=5)) if i % 2 else {}))
        db.session.add(event)
        events.append(event)
    rule = AutoRule(name='Scaling league games', search_params='grain=airings', enabled=True)
    db.session.add(rule)
    db.session.flush()
    for i, event in enumerate(events):
        if i % 3:
            rec = seed.make_recording(status='SCHEDULED' if i % 3 == 1 else 'IN_PROGRESS', name=f'Game {i}',
                                      channel_id=channels[i].id, start_time=event.start_at,
                                      stop_time=event.start_at + timedelta(hours=3), rule_id=rule.id)
            db.session.flush()
            db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=event.tsdb_id, league_name=league.name,
                                           event_name=event.name, strength='strong', airing='first', reason='x',
                                           linked_at=now, updated_at=now))
    # Once per channel, not per game (dev/changelog/2057).
    channel_pcs = [ch.provider_channel_id for ch in channels]
    slot_pcs = [(slot, slot.provider_channel_id) for slot in slots]
    for i, event in enumerate(events):
        for pc_id in channel_pcs if i % 3 else ():
            db.session.add(SportsMatch(event_id=event.id, provider_channel_id=pc_id, kind='guide',
                                       program_start_time=event.start_at, program_stop_time=event.start_at + timedelta(hours=3),
                                       title_key='scaling league', program_title='Scaling league', strength='strong',
                                       airing='first', reason='Matched.'))
        for slot, pc_id in slot_pcs:
            db.session.add(SportsMatch(event_id=event.id, provider_channel_id=pc_id, kind='channel_name',
                                       program_start_time=event.start_at, title_key=slot.name.lower(), episode_key='',
                                       program_title=slot.name, strength='strong', airing='unknown', reason='Read.'))
    # Every channel carrying a game has a health check and a score, so each row's summary of its
    # channels has something to count (dev/changelog/1838).
    for i, ch in enumerate(channels):
        ch.health_score = 50 + i % 50
        seed.make_channel_test(ch, all_null=False, status='COMPLETED' if i % 4 else 'FAILED',
                               resolution='1920x1080' if i % 2 else '1280x720', fps=60)
    db.session.commit()


def _seed_game_check_page(n):
    """One game carried on n channels on n accounts, each with a finished health check - a third
    taken by the game's own check, a third by a group's check and a third by a recording's
    pre-check - and the game's last pass kept on it with n turns: a game's health check page
    (dev/changelog/1888), whose rows name each test's source and whose bar reads the turns."""
    import json as _json
    from app.database import OnDemandTestJob, SportsEvent, SportsFollow, SportsLeague
    now = datetime.utcnow()
    league = SportsLeague(tsdb_id=9300, name='Scaling game check', sport='Pretend Ball', current_season='2099')
    db.session.add(league)
    db.session.flush()
    db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
    start = now + timedelta(hours=2)
    event = SportsEvent(tsdb_id=930000, league_id=league.id, name='Scaling game', season='2099', round=1,
                        start_at=start, guide_start=start, local_date=start.date())
    db.session.add(event)
    job = OnDemandTestJob(name='Scaling group check', status='COMPLETED')
    db.session.add(job)
    db.session.flush()
    rec = seed.make_recording(status='SCHEDULED', name='Scaling game rec', start_time=start,
                              stop_time=start + timedelta(hours=3))
    db.session.flush()
    turns = []
    for i in range(n):
        acc = seed.make_account(name=f'Scaling game account {i}')
        ch = seed.make_channel(acc, name=f'Game channel {i}', stream_id=93000 + i)
        ch.health_score = 40 + i % 60
        seed.make_guide_match(event, ch, start, hours=3, title='Scaling game')
        t = seed.make_channel_test(ch, all_null=False, status='COMPLETED' if i % 2 else 'FAILED',
                                   resolution='1920x1080', fps=60,
                                   job_id=job.id if i % 3 == 1 else None,
                                   pre_check_recording_id=rec.id if i % 3 == 2 else None,
                                   game_check_event_id=event.id if i % 3 == 0 else None,
                                   test_started_at=now - timedelta(minutes=i + 1), test_ended_at=now - timedelta(minutes=i))
        db.session.flush()
        turns.append({'channel_id': ch.id, 'account_id': acc.id, 'outcome': 'passed' if i % 2 else 'failed',
                      'test_id': t.id, 'covered': False})
    event.channel_check_at = now
    event.channel_check = _json.dumps({'summary': 'Checked.', 'manual': True, 'recording_id': None,
                                       'running': False, 'started_at': now.isoformat(), 'ended_at': now.isoformat(),
                                       'plan': 'until 2 work', 'total': n, 'stop': 'enough', 'turns': turns})
    db.session.commit()


def _scaling_game_check_event_id():
    from app.database import SportsEvent
    return SportsEvent.query.filter_by(tsdb_id=930000).one().id


def _automatic_checks_on(t):
    """The scaling league's automatic health check on, a team switched off and another on its
    own answer, so the league page's card reads each game's progress and the dialog's read has
    answers to resolve (app/game_auto_check.py, mockup 80)."""
    t.sandbox_config({'sports_data': {'game_times': {'leagues': {'9000': {
        'auto_check': {'rule': 'checks', 'count': 6, 'skip': 24},
        'team_checks': {'1001': 'off', '1002': {'rule': 'all'}}}}}}})


def _seed_sports_league_auto_checks(n):
    """_seed_sports_league_page, with every game's channels checked for the game, so each row's
    line counts what its game has."""
    from app.database import ChannelTest, SportsEvent
    _seed_sports_league_page(n)
    events = SportsEvent.query.filter(SportsEvent.tsdb_id >= 500000, SportsEvent.tsdb_id < 600000).all()
    for i, t in enumerate(ChannelTest.query.all()):
        t.game_check_event_id = events[i % len(events)].id
    db.session.commit()


def _scaling_auto_check_url():
    from app.database import SportsEvent
    ids = ','.join(str(e.id) for e in SportsEvent.query.filter(SportsEvent.tsdb_id >= 500000,
                                                                 SportsEvent.tsdb_id < 600000))
    return f'/api/sports/leagues/{_scaling_sports_league_id()}/auto-check?events={ids}'


def _scaling_sports_league_id():
    from app.database import SportsLeague
    return SportsLeague.query.filter_by(name='Scaling league').one().id


def _seed_event_categories(n):
    """n categories of each kind the Settings table lists: by name, by a person's answer, by the
    guide, and removed (app/event_categories.py)."""
    from app import event_categories
    from app.database import EventCategory
    acc = seed.make_account(name='Scaling categories')
    for i in range(n):
        for kind in ('PPV', 'Added', 'Found', 'Event gone'):
            seed.make_channel(acc, name=f'{kind} {i}', category_name=f'{kind} {i}')
        db.session.add_all([EventCategory(category_name=f'Added {i}', answer=True),
                            EventCategory(category_name=f'Found {i}', by_guide=True),
                            EventCategory(category_name=f'Event gone {i}', answer=False)])
    db.session.commit()
    event_categories.reload()


def _seed_sports_rule(n):
    """One auto-record rule that names a team, with n of its games in the next weeks: each listed
    on two channels and matched, named by an event channel, judged by the rule and recorded, and
    linked to its recording (dev/changelog/1490). The rule's page reads its games, their matches,
    counts and links in a fixed handful of queries however many games there are."""
    from app.database import (RULE_MATCH_SCHEDULED, AutoRule, RecordingSports, RuleMatch,
                              SportsEvent, SportsFollow, SportsLeague, SportsMatch, SportsState)
    now = datetime.utcnow()
    league = SportsLeague(tsdb_id=8100, name='Scaling League', sport='Pretend Ball', match_terms='[]',
                          trust_sample=12, trust_agreed=12)
    db.session.add(league)
    db.session.add(SportsState(id=1, last_match_at=now))
    db.session.flush()
    rule = AutoRule(name='Scaling sports rule', search_params='q=gulls&grain=airings', enabled=True,
                    skip_repeats=True, revision=1, last_evaluated_at=now,
                    last_guide_reach=now + timedelta(days=2), sports_league_id=league.id,
                    sports_team_tsdb_id=101, sports_skip_replays=True, sports_event_channels=True)
    db.session.add(rule)
    db.session.flush()
    db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=101, rule_id=rule.id))
    acc = seed.make_account(name='Scaling sports account')
    for i in range(n):
        start = now + timedelta(hours=6 + i * 4)
        event = SportsEvent(tsdb_id=810000 + i, league_id=league.id, name=f'Game {i}', season='2099',
                            round=i, home_team_id=101, away_team_id=200 + i, home_name='Gulls',
                            away_name=f'Visitors {i}', venue='Field', city='Town', start_at=start,
                            local_date=start.date(), previous_start=start - timedelta(hours=1) if i % 3 else None,
                            start_changed_at=now if i % 3 else None)
        db.session.add(event)
        db.session.flush()
        chans = [seed.make_channel(acc, name=f'Sports channel {i} {k}') for k in range(3)]
        title = f'Pretend Ball: Visitors {i} at Gulls'
        for ch in chans[:2]:
            db.session.add(SportsMatch(event_id=event.id, provider_channel_id=_pc_of(ch), kind='guide',
                                       program_start_time=start, program_stop_time=start + timedelta(hours=3),
                                       title_key=title.lower(), episode_key='', program_title=title,
                                       strength='strong', airing='first', reason='Both teams by name.'))
        db.session.add(SportsMatch(event_id=event.id, provider_channel_id=_pc_of(chans[2]), kind='channel_name',
                                   title_key=f'event {i}', strength='strong', airing='unknown',
                                   reason="Read from the channel's name."))
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, name=f'sports_{i}', rule_id=rule.id,
                                  channel_id=chans[0].id, start_time=start,
                                  stop_time=start + timedelta(hours=3), program_title=title,
                                  program_start_time=start)
        db.session.add(RuleMatch(rule_id=rule.id, title_key=title.lower(), episode_key='',
                                 program_title=title, program_start_time=start,
                                 program_stop_time=start + timedelta(hours=3), action_taken=RULE_MATCH_SCHEDULED,
                                 channel_id=chans[0].id, recording_id=rec.id, detail='Scheduled.'))
        db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=event.tsdb_id,
                                       league_name='Scaling League', event_name=f'Game {i}',
                                       strength='strong', airing='first', reason='Both teams by name.'))
    db.session.commit()


def _scaling_sports_rule_id():
    from app.database import AutoRule
    return AutoRule.query.filter_by(name='Scaling sports rule').one().id


def _scaling_rule_id():
    from app.database import AutoRule
    return AutoRule.query.filter_by(name='Scaling history rule').one().id


def _seed_ledger_sources(acc, i, in_guide=False):
    """One channel of `acc` with a finished recording segment, a health check and a
    failover event - one row of each source the account stats ledger folds."""
    ch = seed.make_channel(acc, name=f'Scaling Channel {i}', in_guide=in_guide)
    start = datetime.utcnow() - timedelta(days=i % 20, hours=2)
    rec = seed.make_recording(status='COMPLETED', name=f'scaling_rec_{acc.id}_{i}',
                              channel_id=ch.id, start_time=start,
                              stop_time=start + timedelta(hours=1))
    seed.make_segment(rec, ch, start, start + timedelta(minutes=50), stall_count=1)
    seed.make_channel_test(ch, status='COMPLETED' if i % 3 else 'FAILED', test_started_at=start)
    db.session.add(ChannelEvent(channel_id=ch.id, timestamp=start,
                                event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION))
    return ch


def _seed_accounts(n):
    """n accounts, each with five sync-log rows - the /accounts list (dev/changelog/455).

    The list page fetched the last five sync runs with a query PER ACCOUNT, which is a real
    N+1 and the identical defect the Tags page had (dev/docs/BUGS.md 2026-08-04 @ 05:58:52
    AM ET). Five each rather than one because the fix is a windowed ranking query: a single
    log per account would pass just as well against a `LIMIT 5` in a loop.

    Each account also gets a channel with a finished segment and a health check, so a
    per-account usage number (app/account_stats.py, dev/changelog/1028) has rows to read -
    and a health score and a group membership, so the row's second line and the stats
    section's pies (dev/changelog/1029) have something per account to count.

    Every pair of accounts is on a provider of its own and shares a login, with a host
    list on the second, so the Providers section (dev/changelog/1170) has a card, a chip
    menu, a shared pool and a host summary per pair to draw."""
    from app import account_links
    accounts = []
    for i in range(n):
        acc = seed.make_account(name=f'Scaling Account {i}')
        accounts.append(acc)
        ch = _seed_ledger_sources(acc, i)
        ch.health_score = float(20 + (i * 7) % 80)
        ch.consecutive_test_failures = i % 4
        seed.make_group(name=f'Scaling Group {i}', members=[ch])
        for run in range(5):
            db.session.add(AccountSyncLog(
                account_id=acc.id,
                started_at=datetime.utcnow() - timedelta(hours=run + 1),
                completed_at=datetime.utcnow() - timedelta(hours=run + 1) + timedelta(seconds=20),
                status='SUCCESS', channels_synced=10, epg_entries_synced=100))
    db.session.commit()
    ids = [a.id for a in accounts]
    for i in range(0, len(ids) - 1, 2):
        account_links.create_provider(f'Scaling Provider {i}', ids[i:i + 2])
        login = account_links.add_login(ids[i], f'main{i}', f'user{i}', 'pw', 1)
        account_links.share_login(login.id, ids[i + 1])
        account_links.add_host(ids[i + 1], f'h{i}.scaling.example')
        # The shared login brings hosts of its own, its active one failing its last full
        # check, so the list's "Login host not answering" badge (DESIGN-account-providers.md
        # §14.7) runs its batched path for every pair.
        account_links.add_login_host(login.id, f'own{i}.scaling.example')
        account_links.add_login_host(login.id, f'spare{i}.scaling.example')
        from app.database import HOST_CHECK_REFUSED, HOST_PROBE_FULL, HostCheck
        db.session.add(HostCheck(host=f'own{i}.scaling.example', checked_at=datetime.utcnow(),
                                 kind=HOST_PROBE_FULL, trigger='manual',
                                 status=HOST_CHECK_REFUSED, error='refused'))
        db.session.commit()


def _seed_home_ledger(n):
    """n accounts, each with a ledger row for every day Home's chart draws, so a read per
    account would show."""
    today = account_stats.today_local()
    have = Account.query.filter(Account.name.like('Home Ledger %')).count()
    for i in range(have, n):
        acc = seed.make_account(name=f'Home Ledger {i}')
        for back in range(14):
            db.session.add(AccountStatDay(account_id=acc.id,
                                          day=(today - timedelta(days=back)).isoformat(),
                                          capture_seconds=60.0 * i, recordings=1, stalls=1,
                                          checks_passed=2, checks_failed=1,
                                          output_seconds=30.0))
    db.session.commit()


def _seed_account_history(n):
    """One account with n sync runs and n channels - the account page (dev/changelog/455).

    The page shows only the last ten runs, so what this actually guards is everything
    AROUND that cap: the counts, the recordings tally and the effective-settings resolution
    must each stay one query and one config read however much history the account has.

    Every channel also carries a finished segment, a health check and a failover event, so
    the usage ledger's fold (app/account_stats.py, dev/changelog/1028) runs on the page load
    and has to stay a fixed number of queries - and no per-row config read for the local
    day - however many rows it folds. And a health score and a group membership per
    channel, so the Content card's current numbers and the Usage card (dev/changelog/1031)
    have something to count that grows with the account."""
    from app.database import (EpgSource, EpgSourceAgreement, EpgSourceChannel,
                              EpgSourceRefresh, EpgSourceSubscription)
    acc = (Account.query.filter_by(name='Scaling Account Detail').first()
           or seed.make_account(name='Scaling Account Detail'))
    # Two EPG sources, each covering every channel with its own directory row, a refresh
    # and an agreement per row. The Sources card's scorecard line is read after the page
    # draws (dev/changelog/1717); these keep the page itself from starting to read them.
    guides = []
    for name in ('Scaling Detail Guide A', 'Scaling Detail Guide B'):
        src = EpgSource.query.filter_by(name=name).first()
        if src is None:
            src = EpgSource(kind='url', owner_account_id=acc.id, name=name,
                            url='http://scaling.test/epg.xml')
            db.session.add(src)
            db.session.flush()
            db.session.add(EpgSourceSubscription(source_id=src.id, account_id=acc.id,
                                                 priority=len(guides) + 1))
        guides.append(src)
    for i in range(n):
        ch = _seed_ledger_sources(acc, i, in_guide=(i % 2 == 0))
        ch.epg_channel_id = f'sd{ch.id}.test'
        guide.set_first_source(ch, guides[0].id)
        for src in guides:
            db.session.add(EpgSourceChannel(
                source_id=src.id, xml_id=ch.epg_channel_id, entry_count=20,
                distinct_titles=1 + i % 5, horizon_until=datetime.utcnow() + timedelta(days=i % 4),
                described=i % 20, subtitled=0, categorized=5, rated=0, flagged=1,
                doubled=i % 2))
            db.session.add(EpgSourceRefresh(source_id=src.id, started_at=datetime.utcnow(),
                                            finished_at=datetime.utcnow(),
                                            status='OK' if i % 3 else 'REFUSED', entries=i))
        db.session.add(EpgSourceAgreement(provider_channel_id=seed.stream_of(ch), source_id=guides[0].id,
                                          other_source_id=guides[1].id,
                                          verdict='identical' if i % 2 else 'unrelated',
                                          compared=5, paired=5, checked_at=datetime.utcnow()))
        ch.health_score = float(20 + (i * 7) % 80)
        ch.consecutive_test_failures = i % 4
        seed.make_group(name=f'Scaling Detail Group {i}', members=[ch])
        # A listed host per row, so the Hosts card (dev/changelog/1168) grows with the seed
        # and a per-host lookup would show up as a query that scales.
        db.session.add(AccountHost(account_id=acc.id, host=f'h{i}.scaling.example',
                                   position=i, is_active=(i == 0),
                                   last_resolve_error=('did not resolve' if i % 3 == 1 else None),
                                   last_resolved_at=(datetime.utcnow() if i % 3 == 2 else None),
                                   created_at=datetime.utcnow()))
        # And a listed login per row, so the Logins card (dev/changelog/1169) grows with the
        # seed too; one of every three is inside its refusal cooldown.
        login = Login(name=f'login {i}', username=f'user{i}', password=f'pw{i}',
                      max_connections=1 + i % 3,
                      last_refused_at=(datetime.utcnow() if i % 3 == 1 else None),
                      last_refused_detail=('HTTP error 403 Forbidden' if i % 3 == 1 else None),
                      created_at=datetime.utcnow(), updated_at=datetime.utcnow())
        db.session.add(login)
        db.session.flush()
        db.session.add(AccountLogin(account_id=acc.id, login_id=login.id, position=i))
        # Two own hosts on every other login (dev/changelog/1778), so the Hosts line, the
        # dialog's template and its verdicts grow with the seed too.
        if i % 2 == 0:
            for n in range(2):
                db.session.add(LoginHost(login_id=login.id, host=f'l{i}-{n}.scaling.example',
                                         position=n, is_active=(n == 0),
                                         created_at=datetime.utcnow()))
        db.session.add(AccountSyncLog(
            account_id=acc.id,
            started_at=datetime.utcnow() - timedelta(minutes=i + 1),
            completed_at=datetime.utcnow() - timedelta(minutes=i + 1) + timedelta(seconds=5),
            status='SUCCESS', channels_synced=i, epg_entries_synced=i * 10))
    db.session.commit()


def _scaling_account_id():
    return Account.query.filter_by(name='Scaling Account Detail').one().id


def _seed_account_with_seat_holders(n):
    """_seed_account_history(n) and n running recordings on its channels, for
    _holding_seats() to seat: the Logins card names and links each holder (dev/changelog/2020)
    from one query for the recordings and one for the channels, never one per holder."""
    _seed_account_history(n)
    acc = Account.query.filter_by(name='Scaling Account Detail').one()
    for ch in Channel.query.filter_by(account_id=acc.id).all():
        seed.make_recording(status='IN_PROGRESS', name=f'held {ch.id}', channel_id=ch.id)
    db.session.commit()


@contextlib.contextmanager
def _holding_seats():
    """Around the measured request: every seeded recording and a health test of every channel
    hold a seat on the account's logins, and give them back after."""
    from app import connection_limits as connlim
    acc_id = _scaling_account_id()
    held = [('recording', r.id) for r in Recording.query.filter(Recording.name.like('held %')).all()]
    held += [('test', c.id) for c in Channel.query.filter_by(account_id=acc_id).all()]
    seated = [h for h in held if connlim.try_acquire(acc_id, *h)]
    assert len(seated) > len(held) // 2, 'the logins took the holders'
    try:
        yield
    finally:
        for kind, hid in seated:
            connlim.release(acc_id, kind, hid)


def _seed_name_match_review(n):
    """One source whose directory names n channels, each proposed by name: a third of them
    disagreeing with a provider id, and a third already rejected - the name-match review
    page's three views (dev/changelog/1105). Every row shows programs from the directory
    and the source its channel's guide comes from today, the two per-row lookups the page
    must not make."""
    import json as _json
    from app.database import EpgChannelKey, EpgSourceChannel
    acc = seed.make_account(name='Scaling Name Match')
    src = seed.make_epg_source(acc, name='Scaling Name Source')
    src.last_status = 'OK'
    soon = datetime.utcnow() + timedelta(hours=1)
    made = seed.make_channels(acc, [row for i in range(n) for row in (
        [dict(name=f'Named {i}', epg_channel_id=f'other{i}.test' if i % 3 == 1 else None)]
        + [dict(name=f'{word} {i}', epg_channel_id=f'trio{i}.test')
           for word in ('Alpha', 'Bravo', 'Charlie')])])
    for i in range(n):
        db.session.add(EpgSourceChannel(
            source_id=src.id, xml_id=f'name{i}.test', display_names=_json.dumps([f'Named {i}']),
            entry_count=10, distinct_titles=5, horizon_until=soon,
            upcoming_titles=_json.dumps([[soon.isoformat(), f'Show {i}']])))
        db.session.add(EpgSourceChannel(
            source_id=src.id, xml_id=f'other{i}.test', display_names=_json.dumps([f'Other {i}']),
            entry_count=10, distinct_titles=5, horizon_until=soon,
            upcoming_titles=_json.dumps([[soon.isoformat(), f'Other show {i}']])))
        ch = made[4 * i]
        guide.set_first_source(ch, src.id if i % 2 else None)
        # Three channels of unrelated names on one id per i: the Shared ids view lists n of
        # them (dev/changelog/1716), each with its channels.
        db.session.add(EpgSourceChannel(
            source_id=src.id, xml_id=f'trio{i}.test', display_names=_json.dumps([f'Station {i}']),
            entry_count=10, distinct_titles=5, horizon_until=soon,
            upcoming_titles=_json.dumps([[soon.isoformat(), f'Station show {i}']])))
        if i % 3 == 2:
            db.session.add(EpgChannelKey(provider_channel_id=ch.provider_channel_id, source_id=src.id, key=None,
                                         origin='name_match', status='rejected',
                                         matched_on=f'Named {i}'))
    db.session.commit()


def _seed_guide_compare(n):
    """One channel whose guide lists n programs, beside another source listing n -
    the comparison page (dev/changelog/1108) - with every kind of row: the same program,
    a moved one, a different one, and one side only. The rows are compared in Python over
    one read per table; a per-row lookup would show here."""
    from app.database import EPGEntry, EpgAlternateEntry
    acc = seed.make_account(name='Scaling Compare')
    src = seed.make_epg_source(acc, name='Scaling Compare Active')
    other = seed.make_epg_source(acc, kind='provider', name='Scaling Compare Other')
    ch = seed.make_channel(acc, name='Scaling Compare Channel', epg_channel_id='cmp.test')
    guide.set_first_source(ch, src.id)
    db.session.flush()
    base = datetime.utcnow() + timedelta(hours=1)
    for i in range(n):
        start = base + timedelta(hours=i)
        db.session.add(EPGEntry(provider_channel_id=seed.stream_of(ch), source_id=src.id, title=f'Show {i}',
                                description='About it.', start_time=start,
                                stop_time=start + timedelta(hours=1)))
        shift = {1: timedelta(minutes=90), 3: timedelta(minutes=30)}.get(i % 4, timedelta(0))
        db.session.add(EpgAlternateEntry(
            provider_channel_id=seed.stream_of(ch), source_id=other.id,
            title=f'Other {i}' if i % 4 == 2 else f'Show {i}',
            start_time=start + shift, stop_time=start + shift + timedelta(hours=1)))
    db.session.commit()


def _seed_epg_manager(n):
    """n clusters of two ids carrying one schedule on two sources, scanned and stored -
    the EPG Manager page (dev/changelog/1325). The page chooses its clusters in SQL and
    loads that page's schedules, channels and links in fixed queries; a per-cluster or
    per-schedule lookup would show here."""
    from app import epg_similarity
    from app.database import EpgScan, Provider, EPG_SCAN_RUNNING
    # Both accounts on one provider, so the provider view has two accounts' channels to count.
    prov = Provider(name='Scaling Manager Provider')
    db.session.add(prov)
    db.session.flush()
    acc = seed.make_account(name='Scaling Manager A', provider_id=prov.id)
    acc2 = seed.make_account(name='Scaling Manager B', provider_id=prov.id)
    src = seed.make_epg_source(acc, name='Scaling Manager Source A')
    src2 = seed.make_epg_source(acc2, name='Scaling Manager Source B')
    base = datetime.utcnow() + timedelta(hours=1)
    for acct, source, prefix in ((acc, src, 'a'), (acc2, src2, 'b')):
        made = seed.make_channels(acct, [dict(name=f'Manager {i} on {source.name}',
                                              epg_channel_id=f'{prefix}{i}.test') for i in range(n)],
                                  epg_source_id=source.id)
        for i, ch in enumerate(made):
            for h in range(3):
                seed.make_epg_entry(ch, title=f'Station {i} show {h}', description='About it.',
                                    start_time=base + timedelta(hours=h), source_id=source.id)
    db.session.commit()
    scan = EpgScan(started_at=datetime.utcnow(), status=EPG_SCAN_RUNNING)
    db.session.add(scan)
    db.session.commit()
    epg_similarity._persist(scan.id, epg_similarity.scan_listings(cfg={}))


def _scaling_manager_account_id():
    from app.database import Account
    return Account.query.filter_by(name='Scaling Manager A').one().id


def _scaling_manager_provider_id():
    from app.database import Provider
    return Provider.query.filter_by(name='Scaling Manager Provider').one().id


def _scaling_compare_channel_id():
    return Channel.query.filter_by(name='Scaling Compare Channel').one().id


def _scaling_name_source_id():
    from app.database import EpgSource
    return EpgSource.query.filter_by(name='Scaling Name Source').one().id


def _seed_ignored_patterns(n):
    """n alert suppression rules - the Ignored alerts page renders one row each, and every
    row runs the `local_time` filter over `created_at`, which is the template-filter shape
    that made `/` take 3 seconds (dev/docs/BUGS.md 2026-07-20 01:28)."""
    base = datetime.utcnow() - timedelta(days=1)
    for i in range(n):
        db.session.add(IgnoredAlertPattern(
            alert_type='SYNC_FAILED', title_pattern=f'Sync failed for account # ({i})',
            example_title=f'Sync failed for account 4 ({i})',
            created_at=base + timedelta(seconds=i)))
    db.session.commit()


def _seed_recording_profiles(n):
    """n recording profiles, half of them actually used - the Profiles list renders a
    Recordings and a Channels usage count per row, and both must stay one grouped query for
    the whole page rather than a count per profile."""
    acc = seed.make_account(name='Profile Scaling Account')
    base = datetime.utcnow() - timedelta(days=1)
    for i in range(n):
        # Half carry their own template and tag cleanup, which the row reads back through
        # accounts.profile_tag_cleanup() - a pure parse of the row, never a query.
        p = RecordingProfile(name=f'Scaling Profile {i}', pre_padding_minutes=i % 5,
                             filename_template='{title}' if i % 2 else None,
                             filename_tags_remove='["live"]' if i % 2 else None)
        db.session.add(p)
        db.session.flush()
        seed.make_channel(acc, name=f'Profile Channel {i}', default_profile_id=p.id)
        seed.make_recording(status='COMPLETED', name=f'profile_rec_{i}', profile_id=p.id,
                            started_at=base + timedelta(minutes=i),
                            start_time=base + timedelta(minutes=i),
                            stop_time=base + timedelta(minutes=i + 30))
    db.session.commit()


def _seed_health_check_profiles(n):
    """n health-check profiles, each attached to a check - same shape as the recording
    profiles above: the "used by N health checks" column is one grouped query for the page,
    and the inherited-default cells resolve from one config read however many rows there
    are."""
    for i in range(n):
        p = HealthCheckProfile(name=f'Scaling Check Profile {i}',
                               test_duration_seconds=30 + i)
        db.session.add(p)
        db.session.flush()
        db.session.add(OnDemandTestJob(name=f'Check {i}', profile_id=p.id,
                                       status='COMPLETED'))
    db.session.commit()


def _seed_recording_history(n):
    """ONE recording carrying n segments and n events - the recording detail page's two
    row-scaling tables (Segments, Event log). Neither is paginated, so a lazy relationship
    touched while rendering a row is an N+1 straight away: the Segments table renders each
    segment's channel and account, which `_segment_channels()` batch-fetches with a
    joinedload precisely so the Channel column costs nothing per row."""
    acc = seed.make_account(name='Segment Scaling Account')
    base = datetime.utcnow() - timedelta(hours=4)
    rec = seed.make_recording(status='COMPLETED', name='Scaling Recording',
                              start_time=base, stop_time=base + timedelta(hours=2),
                              completed_at=base + timedelta(hours=2))
    for i in range(n):
        ch = seed.make_channel(acc, name=f'Segment Channel {i}')
        db.session.add(RecordingSegment(
            recording_id=rec.id, segment_number=i + 1, channel_id=ch.id,
            file_path=f'/tmp/scaling_{rec.id}_seg_{i:03d}.ts',
            started_at=base + timedelta(minutes=i),
            ended_at=base + timedelta(minutes=i + 1),
            exit_reason='STALL_DETECTED', bytes_recorded=1024 * (i + 1)))
        db.session.add(RecordingEvent(
            recording_id=rec.id, event_type=RECORDING_HANDOFF,
            detail=f'failover to member {i}', segment_number=i + 1))
    db.session.commit()


def _scaling_recording_id():
    return Recording.query.filter_by(name='Scaling Recording').one().id


def _seed_scheduled_recordings(n):
    """n SCHEDULED recordings, each with the start/stop APScheduler pair the real scheduler
    creates - the Scheduled Jobs page's largest row family. The sync and health check rows,
    whose runtime estimates are read from run history, are _seed_scheduled_checks below."""
    base = datetime.utcnow() + timedelta(days=1)
    for i in range(n):
        seed.make_recording(status=REC_STATUS_SCHEDULED, name=f'sched_{i}',
                            start_time=base + timedelta(hours=i),
                            stop_time=base + timedelta(hours=i, minutes=30))
    db.session.commit()


class _FakeJob:
    """The three attributes `_build_job_list()` reads off an APScheduler job for a
    recording row. A real BackgroundScheduler is not used here because its jobstore writes
    to disk and its next_run_time depends on wall clock - neither of which the per-row DB
    lookups under test care about."""

    def __init__(self, job_id, next_run_time):
        self.id = job_id
        self.next_run_time = next_run_time
        self.trigger = types.SimpleNamespace()


def _seed_scheduled_checks(n):
    """n accounts and n groups with a scheduled health check, each with run history - the
    rows whose runtime estimate _build_job_list() reads, in two batched queries rather than
    one per row (dev/changelog/1258)."""
    from app.database import JOB_RUN_SUCCESS, JobRun
    base = datetime(2026, 1, 1)
    for i in range(n):
        acc = seed.make_account(name=f'acct_{i}')
        db.session.add(AccountSyncLog(account_id=acc.id, started_at=base,
                                      completed_at=base + timedelta(minutes=2),
                                      status='SUCCESS'))
        check = seed.make_test_job(name=f'check_{i}', status='SCHEDULED', recurring=True,
                                   recur_day=0, recur_hour=2, recur_minute=0)
        db.session.add(JobRun(job_id=f'od_job_{check.id}', started_at=base,
                              finished_at=base + timedelta(minutes=9), outcome=JOB_RUN_SUCCESS))
    db.session.commit()


def _fake_scheduler_for_scheduled_checks():
    when = datetime.utcnow() + timedelta(hours=1)
    jobs = [_FakeJob(f'account_sync_{a.id}', when) for a in Account.query.all()]
    jobs += [_FakeJob(f'od_job_{j.id}', when) for j in OnDemandTestJob.query.filter_by(
        status='SCHEDULED').all()]
    return types.SimpleNamespace(get_jobs=lambda: jobs)


def _fake_scheduler_for_scheduled_recordings():
    jobs = []
    for rec in Recording.query.filter_by(status=REC_STATUS_SCHEDULED).all():
        jobs.append(_FakeJob(f'start_{rec.id}', rec.start_time))
        jobs.append(_FakeJob(f'stop_{rec.id}', rec.stop_time))
    return types.SimpleNamespace(get_jobs=lambda: jobs)


def _seed_search_streams(n):
    """n provider channels, each carried by a row on each of two accounts under two names and
    two categories: the page's `stream` payload (carriers, other names, categories) has to be
    read for the whole page at once, however many rows of it there are (dev/changelog/2030)."""
    from app import duplicate_streams
    now = datetime.utcnow()
    first = seed.make_account(name='Scaling Account')
    second = seed.make_account(name='Scaling Account Two')
    on_first = seed.make_channels(first, [f'Channel {i}' for i in range(n)], category_name='Sports',
                                  health_score=60.0, last_seen_at=now)
    on_second = seed.make_channels(second, [f'Canal {i}' for i in range(n)], category_name='Deportes',
                                   health_score=40.0, last_seen_at=now)
    for i, (a, b) in enumerate(zip(on_first, on_second)):
        a.stream_url = b.stream_url = f'http://example.test/live/stream/{i}'
    db.session.commit()
    duplicate_streams.recompute()
    db.session.commit()


def _seed_rowless_channels(n):
    """n channels a provider's lineup names that no account has a row for, each listed
    twice, beside one ordinary channel: the search's third row kind is fetched and drawn
    for the page at once (dev/changelog/2048). The first, 'Scaling Rowless', also has n
    upcoming listings, n groups and n scheduled recordings pointing at it, for its own
    page."""
    from app import account_links, duplicate_streams, provider_lineups
    from app.database import ChannelGroupMember, EPGEntry, ProviderChannel
    from tests.support.lineups import line
    now = datetime.utcnow().replace(microsecond=0)
    account = seed.make_account(name='Scaling Account', last_sync_at=now)
    db.session.commit()
    provider = account_links.create_provider('Scaling Provider', [account.id])[0]
    ch = seed.make_channel(account, name='Scaling Carried', last_seen_at=now,
                           provider_channel=False)
    ch.stream_url = ch.raw_stream_url = 'http://example.test/live/u/p/1.ts'
    ch.provider_stream_id = '1'
    db.session.commit()
    duplicate_streams.recompute()
    db.session.commit()
    lineup = provider_lineups.add(provider_lineups.provider_owner(provider.id), 'Scaling Lineup',
                                  'https://lists.example/scaling/secret-token')
    db.session.commit()
    lines = [line(1, 'Scaling Carried', 'Cat')]
    for i in range(n):
        name = 'Scaling Rowless' if i == 0 else f'Rowless {i}'
        lines += [line(1000 + i, name, f'Cat {i % 3}'), line(1000 + i, f'{name} HD', 'HD')]
    provider_lineups.store_lines(lineup, lines)
    db.session.commit()
    pc = ProviderChannel.query.filter_by(name='Scaling Rowless').one()
    for i in range(n):
        start = now + timedelta(hours=i + 1)
        db.session.add(EPGEntry(provider_channel_id=pc.id, title=f'Program {i}',
                                start_time=start, stop_time=start + timedelta(hours=1)))
        group = seed.make_group(name=f'Scaling Group {i}')
        db.session.add(ChannelGroupMember(group_id=group.id, provider_channel_id=pc.id,
                                          position=0))
        db.session.add(Recording(name=f'Scheduled {i}', provider_channel_id=pc.id, url='',
                                 start_time=start, stop_time=start + timedelta(hours=1),
                                 status=REC_STATUS_SCHEDULED))
    db.session.commit()


def _seed_lineup_pages(n):
    """The lineup screens (dev/changelog/2051): a provider and an account on no provider,
    each with n // 8 lineups, the first of each holding n carried channels (each listed in
    its own category and in 'Cat') and n no account carries, n dividers and n entries hidden
    by hand, with a refresh's events on the Activity tab."""
    from app import account_links, duplicate_streams, provider_lineups as pl
    from app.database import ProviderLineupEntry
    from tests.support.lineups import line
    now = datetime.utcnow().replace(microsecond=0)
    account = seed.make_account(name='Scaling Account', last_sync_at=now)
    solo = seed.make_account(name='Scaling Solo', last_sync_at=now)
    db.session.commit()
    provider = account_links.create_provider('Scaling Provider', [account.id])[0]
    for acc in (account, solo):
        made = seed.make_channels(acc, [f'Lineup Channel {i}' for i in range(n)], last_seen_at=now,
                                  provider_channel=False)
        for i, ch in enumerate(made):
            ch.stream_url = ch.raw_stream_url = f'http://example.test/live/u/p/{i}.ts'
            ch.provider_stream_id = str(i)
    db.session.commit()
    duplicate_streams.recompute()
    db.session.commit()
    for owner in (pl.provider_owner(provider.id), pl.account_owner(solo.id)):
        for k in range(max(1, n // 8)):
            lineup = pl.add(owner, f'Scaling Lineup {k}', f'https://lists.example/{k}/secret')
            db.session.commit()
            if k:
                pl.store_lines(lineup, [line(0, 'Lineup Channel 0', 'Cat')])
                db.session.commit()
                continue
            lines = []
            for i in range(n):
                lines += [line(i, f'Lineup Channel {i}', 'Cat'),
                          line(i, f'Lineup Channel {i}', f'Cat {i}'),
                          line(5000 + i, f'Elsewhere {i}', 'Cat'),
                          line(None, f'--- {i} ---', 'Cat')]
            pl.store_lines(lineup, lines)
            db.session.commit()
            for entry in ProviderLineupEntry.query.filter_by(lineup_id=lineup.id) \
                    .filter(ProviderLineupEntry.name.like('Elsewhere %')).all():
                pl.set_entry_hidden_override(entry, True)
            db.session.commit()


def _scaling_lineup_id():
    from app.database import ProviderLineup
    return ProviderLineup.query.filter(ProviderLineup.owner_provider_id.isnot(None),
                                       ProviderLineup.name == 'Scaling Lineup 0').one().id


def _scaling_solo_id():
    return Account.query.filter_by(name='Scaling Solo').one().id


def _scaling_rowless_id():
    from app.database import ProviderChannel
    return ProviderChannel.query.filter_by(name='Scaling Rowless').one().id


def _seed_channel_carriers(n):
    """One provider channel with n + 1 rows: the channel page's "IPTV subscriptions that carry it"
    card lists them, and must read their tests, feed state and accounts in a fixed number of
    queries (dev/changelog/2030)."""
    from app import duplicate_streams
    now = datetime.utcnow()
    accounts = [seed.make_account(name=f'Scaling Account {k}') for k in range(4)]
    lead = seed.make_channel(accounts[0], name='Scaling Channel', in_guide=True,
                             health_score=90.0, last_seen_at=now)
    lead.stream_url = 'http://example.test/live/one/stream'
    for i in range(n):
        ch = seed.make_channel(accounts[i % 4], name=f'Copy {i}', category_name=f'Cat {i % 3}',
                               health_score=50.0, last_seen_at=now)
        ch.stream_url = lead.stream_url
        seed.make_channel_test(ch, status='COMPLETED')
    db.session.commit()
    duplicate_streams.recompute()
    db.session.commit()


def _seed_search_channels_indexed(n):
    """The same rows with the FTS indexes built, so the endpoint is measured on the indexed
    path too - the engine answers the same question three interchangeable ways and only one
    of them is exercised by the LIKE-fallback case above."""
    from app.search_index import rebuild_search_indexes
    _seed_search_channels(n)
    rebuild_search_indexes('scaling test')


class PageScalingTests(unittest.TestCase):

    SMALL, LARGE = 8, 80

    def _measure(self, seed_fn, n_rows, path, prepare=None, configure=None):
        """`path` is either a literal URL or a callable run after seeding, for pages whose
        URL carries the seeded row's own id. Hard-coding an id here is a trap: a row
        the app makes at startup (the TV Guide's own check is job 1) then renders identically
        at both sizes and the guard passes without measuring anything.

        `prepare` is an optional zero-argument callable returning a context manager, run
        after seeding and entered around the measured request only - for a page whose rows
        come from somewhere other than the database (the scheduler's job list). Building
        that stand-in queries the seeded rows, so it has to happen before the counter opens
        or the setup lands in the count it is setting up for.
        """
        t = make_test_app()
        try:
            if configure is not None:
                configure(t)
            seed_fn(n_rows)
            url = path() if callable(path) else path
            ctx = prepare() if prepare is not None else None
            # Reset the config cache so each measurement pays exactly one warm-up parse;
            # a per-row parse path would then show up as a count difference.
            config_mod._yaml_cache = None
            with ctx or contextlib.nullcontext():
                with IOCounter(all_engines()) as counter:
                    resp = t.client.get(url)
            self.assertEqual(resp.status_code, 200,
                             f'{url} returned {resp.status_code}, not 200')
            counter.url = url
            return counter
        finally:
            t.cleanup()

    def _assert_row_independent(self, seed_fn, path, prepare=None, configure=None):
        small = self._measure(seed_fn, self.SMALL, path, prepare, configure)
        large = self._measure(seed_fn, self.LARGE, path, prepare, configure)
        path = small.url
        self.assertEqual(
            small.queries, large.queries,
            f'{path}: SQL query count scales with row count ({small.queries} at '
            f'{self.SMALL} rows vs {large.queries} at {self.LARGE} rows) - an N+1 query '
            f'or per-row DB lookup crept into the page.')
        self.assertEqual(
            small.config_parses, large.config_parses,
            f'{path}: config.yaml parse count scales with row count '
            f'({small.config_parses} at {self.SMALL} rows vs {large.config_parses} at '
            f'{self.LARGE} rows) - a per-row code path is re-reading config from disk.')
        self.assertEqual(
            small.config_reads, large.config_reads,
            f'{path}: load_config() calls scale with row count ({small.config_reads} at '
            f'{self.SMALL} rows vs {large.config_reads} at {self.LARGE} rows) - something '
            f'reads the settings once per row. Read it once and pass it down, or ask '
            f'app/request_memo.py (dev/docs/BUGS.md 2026-12-18).')

    def test_index_page(self):
        self._assert_row_independent(_seed_recordings, '/recordings')

    def test_recording_times_api(self):
        """The Recordings list's minute tick asks this for every row at once, so it is the
        list page's own per-row cost in another shape (dev/changelog/1144)."""
        self._assert_row_independent(_seed_recordings, '/api/recordings/times')

    def test_guide_page(self):
        self._assert_row_independent(_seed_guide_channels, '/guide')

    def test_guide_health_check_tab(self):
        """The Health check tab's runs and the last run's channels (dev/changelog/2118)."""
        self._assert_row_independent(_seed_guide_check, '/guide?tab=check')

    def test_channels_hub_page(self):
        # The hub renders no result rows of its own any more - the search is
        # /api/channels/search, covered by its own cases below. What still scales here is
        # the guide-scoped chrome the shell paints before the first fetch answers (the
        # duplicate review set and the missing-channel count), which is what this seeds.
        self._assert_row_independent(_seed_guide_channels, '/channels')

    def test_guide_health_check_page_and_rows(self):
        # The TV Guide check's own page and its live refresh (dev/changelog/2259).
        for path in ('/channels/health-checks/guide', '/api/channels/health-checks/guide/rows'):
            with self.subTest(path=path):
                self._assert_row_independent(_seed_guide_check, path)

    def test_readiness_report(self):
        # Not a page: the Readiness page is a shell whose contents all arrive by
        # fetch, so this endpoint is where the per-account and per-group work actually
        # happens and where the guard belongs.
        self._assert_row_independent(_seed_readiness_shape, '/api/readiness')

    def test_get_started_page(self):
        self._assert_row_independent(_seed_get_started, '/get-started')

    def test_groups_page(self):
        self._assert_row_independent(_seed_groups, '/channel-groups')

    def test_groups_page_with_attached_checks(self):
        self._assert_row_independent(_seed_pairs, '/channel-groups')

    def test_dashboard_page(self):
        self._assert_row_independent(_seed_converting, '/')

    def test_dashboard_page_with_ledger_history(self):
        """The 14-day chart reads every account's days in one query (dev/changelog/1994)."""
        self._assert_row_independent(_seed_home_ledger, '/')

    def test_dashboard_page_with_iptv_output_plays(self):
        """The dashboard's IPTV output card names its plays from one read of the catalog,
        whatever the guide holds (dev/changelog/1746)."""
        import app.output_feed as feed
        seen = []

        @contextlib.contextmanager
        def _listed():
            # Around the measured request: the page is known to list the plays rather than to
            # pass by drawing none, and the live ones are ended before the app's teardown
            # looks for anything left running.
            seen.append((len(feed.live_sessions()), len(feed.recent_ended())))
            try:
                yield
            finally:
                feed.stop_all()

        self._assert_row_independent(_seed_guide_with_plays, '/', prepare=_listed,
                                     configure=_enable_output_feed)
        self.assertEqual(seen, [(2, 2), (2, 2)])

    def test_dashboard_page_when_the_dvr_dir_turns_unusable(self):
        """The request on which the DVR directory first stops answering raises the standing
        storage alert from inside the disk readout, and that alert's commit once expired
        every row the render had loaded - 26 queries at 8 CONVERTING rows against 170 at
        80 (dev/docs/BUGS.md 2026-09-18 07:34 AM). The sandboxed /dvr then left the suite
        with no request that reached the path at all; this seeds the dead directory on
        purpose. The write itself now waits for the view to return
        (tests/test_storage_path_alert.py, dev/changelog/1355)."""
        self._assert_row_independent(_seed_converting, '/', prepare=_prepare_unusable_dvr_dir)

    def test_alerts_page(self):
        self._assert_row_independent(_seed_alerts, '/alerts')

    def test_ignored_alerts_page(self):
        self._assert_row_independent(_seed_ignored_patterns, '/alerts/ignored')

    def test_tags_page(self):
        self._assert_row_independent(_seed_tags, '/tags')

    def test_channel_collections_page(self):
        self._assert_row_independent(_seed_collections, '/channel-collections')

    def test_health_checks_page(self):
        """n channel groups and n collections, each with its check (dev/changelog/2263)."""
        def seed_all(n):
            _seed_pairs(n)
            _seed_collections(n)
        self._assert_row_independent(seed_all, '/channels/health-checks')

    def test_health_checks_page_with_games(self):
        """n games coming up, each in a league whose automatic health check is on."""
        self._assert_row_independent(_seed_sports_leagues, '/channels/health-checks',
                                     configure=_every_leagues_automatic_checks_on)

    def test_channel_collection_page(self):
        self._assert_row_independent(_seed_collection, _collection_url)

    def test_channel_collection_settings_tab(self):
        self._assert_row_independent(_seed_collection, lambda: f'{_collection_url()}?tab=settings')

    def test_channel_collection_page_on_the_output_with_a_bar(self):
        """A collection that is on the IPTV output, whose category has a bar that holds most
        of it back (dev/changelog/2262): its Where it is used card and its statuses."""
        def seeded(n):
            from app import dynamic_categories
            from app.database import ChannelCollection
            _seed_collection(n)
            on = dynamic_categories.put_on_output(ChannelCollection.query.one().id)
            dynamic_categories.set_bar(on['id'], True, None, None)
            db.session.remove()
        self._assert_row_independent(seeded, _collection_url)
        self._assert_row_independent(seeded, lambda: f'{_collection_url()}?tab=settings')

    def test_replacements_page(self):
        self._assert_row_independent(_seed_replacements, '/channels/replacements')

    def test_hide_rules_page(self):
        self._assert_row_independent(_seed_hide_rules, '/channels/hide-rules')

    def test_rules_page(self):
        self._assert_row_independent(_seed_auto_rules, '/rules')

    def test_rule_page(self):
        self._assert_row_independent(_seed_auto_rule_history,
                                     lambda: f'/rules/{_scaling_rule_id()}')

    def test_rule_page_naming_a_league(self):
        self._assert_row_independent(_seed_sports_rule, lambda: f'/rules/{_scaling_sports_rule_id()}')

    def test_sports_page(self):
        self._assert_row_independent(_seed_sports_leagues, '/sports')

    def test_sports_page_every_event(self):
        """Show the remaining: every event of every league at once."""
        self._assert_row_independent(_seed_sports_leagues, '/sports?every=1')

    def test_sports_page_with_automatic_checks(self):
        """Each event's automatic check line, across leagues, in a fixed handful of queries
        (game_auto_check.lines_for())."""
        self._assert_row_independent(_seed_sports_leagues, '/sports', configure=_every_leagues_automatic_checks_on)

    def test_sports_page_kept_off(self):
        """The Kept off tab: every answer and every -100 and hide the stop-using dialog set
        (dev/changelog/2021)."""
        self._assert_row_independent(_seed_sports_kept_off, '/sports?tab=kept')

    def test_sports_league_page(self):
        self._assert_row_independent(_seed_sports_league_page, lambda: f'/sports/{_scaling_sports_league_id()}')

    def test_sports_league_page_with_espn_networks(self):
        """Every game's networks from ESPN in one query (sports_espn.networks_for(),
        dev/changelog/2091)."""
        with _espn_league(9000):
            self._assert_row_independent(_seed_with_espn(_seed_sports_league_page),
                                         lambda: f'/sports/{_scaling_sports_league_id()}')

    def test_rule_page_naming_a_league_with_espn_networks(self):
        """Expected games with every game's networks (dev/changelog/2091)."""
        with _espn_league(8100):
            self._assert_row_independent(_seed_with_espn(_seed_sports_rule),
                                         lambda: f'/rules/{_scaling_sports_rule_id()}')

    def test_sports_league_page_with_automatic_checks(self):
        """The Automatic health checks card and each game's line read every game's progress in a
        fixed handful of queries (app/game_auto_check.card(), mockup 80)."""
        self._assert_row_independent(_seed_sports_league_auto_checks,
                                     lambda: f'/sports/{_scaling_sports_league_id()}',
                                     configure=_automatic_checks_on)

    def test_sports_pages_build_the_game_summaries_once(self):
        """The rows' channel summaries and the automatic check's lines read one
        game_check.summaries(): it is the dearest read on these pages, and each built its own
        (dev/docs/BUGS.md 2026-12-18 02:28 PM)."""
        from app import game_check
        for seed_fn, path, configure in (
                (_seed_sports_leagues, '/sports', _every_leagues_automatic_checks_on),
                (_seed_sports_league_auto_checks, lambda: f'/sports/{_scaling_sports_league_id()}',
                 _automatic_checks_on)):
            t = make_test_app()
            try:
                configure(t)
                seed_fn(self.SMALL)
                url = path() if callable(path) else path
                with mock.patch.object(game_check, 'summaries', wraps=game_check.summaries) as built:
                    resp = t.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(built.call_count, 1, url)
                # The lines the check draws came from that one build.
                self.assertTrue(built.call_args.args[0], f'{url}: no game was summarized')
            finally:
                t.cleanup()

    def test_event_categories_list(self):
        """The Settings tab's table of PPV, event and team categories."""
        self._assert_row_independent(_seed_event_categories, '/api/sports/event-categories')

    def test_league_auto_check_dialog_read(self):
        """The dialog's read over every game on the page: no walk, no query per game."""
        self._assert_row_independent(_seed_sports_league_auto_checks, _scaling_auto_check_url,
                                     configure=_automatic_checks_on)

    def test_game_check_page(self):
        self._assert_row_independent(_seed_game_check_page,
                                     lambda: f'/sports/events/{_scaling_game_check_event_id()}/check')

    def test_game_check_rows_api(self):
        """The page's live refresh: the same rows in another shape (dev/changelog/1888)."""
        self._assert_row_independent(_seed_game_check_page,
                                     lambda: f'/api/sports/events/{_scaling_game_check_event_id()}/check/rows')

    def test_profiles_page(self):
        self._assert_row_independent(_seed_recording_profiles, '/profiles')

    def test_health_check_profiles_page(self):
        self._assert_row_independent(_seed_health_check_profiles, '/health-check-profiles')

    def test_recording_detail_page(self):
        self._assert_row_independent(_seed_recording_history,
                                     lambda: f'/recordings/{_scaling_recording_id()}')

    def test_output_feed_catalog(self):
        """Not a page: the output feed's catalog, playlist and guide answers are built for an
        IPTV player from the guide scope, and each is one keyed query however many channels and
        groups the guide holds (DESIGN-output-feed.md 7)."""
        self._assert_row_independent(
            _seed_guide_scope, '/player_api.php?username=tv&password=tv&action=get_live_streams',
            configure=_enable_output_feed)

    def test_output_feed_catalog_with_sports_channels(self):
        self._assert_row_independent(
            _seed_sports_feed, '/player_api.php?username=tv&password=tv&action=get_live_streams',
            configure=_enable_output_feed)

    def test_output_feed_xmltv_with_sports_channels(self):
        self._assert_row_independent(_seed_sports_feed, '/xmltv.php?username=tv&password=tv',
                                     configure=_enable_output_feed)

    def test_output_feed_guide_with_pip_channels(self):
        """The guide a player downloads with picture-in-picture channels on it: their blocks are
        titled from one describe() over every row (dev/docs/DESIGN-pip-channels.md 4.4)."""
        self._assert_row_independent(_seed_pip_feed, '/xmltv.php?username=tv&password=tv',
                                     configure=_enable_output_feed)

    def test_output_feed_catalog_with_pip_channels(self):
        self._assert_row_independent(_seed_pip_feed,
                                     '/player_api.php?username=tv&password=tv&action=get_live_streams',
                                     configure=_enable_output_feed)

    def test_pip_pickers(self):
        """The setup dialog's lists: the coming games and the guide's rows, however many."""
        self._assert_row_independent(_seed_pip_feed, '/api/iptv-output/pip/pickers',
                                     configure=_enable_output_feed)

    def test_ai_mcp_page(self):
        """The AI MCP page with every History line shown, of every kind (dev/changelog/1815)."""
        self._assert_row_independent(_seed_mcp_history, '/ai-mcp?shown=5000', configure=_enable_mcp)

    def test_iptv_output_page(self):
        """The feed's own page: every guide row with what it plays from, who is watching
        with the program on now, Recent plays and the accounts (dev/changelog/1526)."""
        self._assert_row_independent(_seed_iptv_output, '/iptv-output',
                                     prepare=_relays_stopped_after,
                                     configure=_enable_output_feed_wide)

    def test_top_bar_iptv_output_list(self):
        """The top bar's IPTV output list: Watching now's rows, n players on n channels, each
        naming its channel, account, login and host (dev/changelog/2019)."""
        self._assert_row_independent(_seed_iptv_output, '/api/iptv-output/watching',
                                     prepare=_relays_stopped_after,
                                     configure=_enable_output_feed_wide)

    def test_iptv_output_arrange_page(self):
        """The Arrange page: every category and every row the output lists, with both names
        (dev/changelog/1800)."""
        self._assert_row_independent(_seed_arrange, '/iptv-output/arrange',
                                     configure=_enable_output_feed_wide)

    def test_iptv_output_arrange_page_for_a_login(self):
        """The Arrange page's view of one login, with something of its own on every row
        (dev/changelog/1804): its own rows are read once, never per row."""
        self._assert_row_independent(_seed_arrange_login, f'/iptv-output/arrange?login={ARRANGED_LOGIN_ID}',
                                     configure=_enable_output_feed_wide)

    def test_iptv_output_category_page(self):
        """One category's own page: every channel in it with its facts, the facts read once for
        the whole output (dev/changelog/1867). The fullest category, so it grows with the seed."""
        self._assert_row_independent(_seed_arrange, _fullest_category_url, configure=_enable_output_feed_wide)

    def test_iptv_output_category_page_for_a_login(self):
        self._assert_row_independent(_seed_arrange_login, lambda: f'{_fullest_category_url()}?login={ARRANGED_LOGIN_ID}',
                                     configure=_enable_output_feed_wide)

    def test_iptv_output_pages_with_a_dynamic_category(self):
        """A category built on a channel collection, on the list and on both tabs of its own
        page, which lists every channel the collection holds (dev/changelog/1869,
        dev/changelog/2262): its members are read once, never one at a time."""
        self._assert_row_independent(_seed_dynamic, '/iptv-output/arrange', configure=_enable_output_feed_wide)
        self._assert_row_independent(_seed_dynamic, _dynamic_category_url, configure=_enable_output_feed_wide)
        self._assert_row_independent(_seed_dynamic, lambda: f'{_dynamic_category_url()}?tab=settings',
                                     configure=_enable_output_feed_wide)

    def test_iptv_output_pages_with_a_category_of_your_own(self):
        """The same two pages and what Add channels asks, over a category of the owner's own: where
        else each channel is comes from the catalog in hand, never a query a channel
        (dev/changelog/2466)."""
        for path in ('/iptv-output/arrange', _own_category_url, lambda: f'{_own_category_url()}?tab=settings'):
            self._assert_row_independent(_seed_own_category, path, configure=_enable_output_feed_wide)
        # The list answers 25 rows of a kind, so both sizes have to fill a page.
        with mock.patch.object(type(self), 'SMALL', self.LARGE // 2):
            self._assert_row_independent(_seed_own_category, lambda: '/api/iptv-output/arrange/categories/'
                                         f"{_own_category_url().rsplit('/', 1)[1]}/addable", configure=_enable_output_feed_wide)

    def test_output_feed_with_a_dynamic_category(self):
        """The three answers a player gets, with a dynamic category's channels in them: two
        queries for every dynamic category together, none per channel."""
        for path in ('/player_api.php?username=tv&password=tv&action=get_live_streams',
                     '/get.php?username=tv&password=tv', '/xmltv.php?username=tv&password=tv'):
            self._assert_row_independent(_seed_dynamic, path, configure=_enable_output_feed_wide)

    def test_output_feed_playlist(self):
        self._assert_row_independent(_seed_guide_scope, '/get.php?username=tv&password=tv',
                                     configure=_enable_output_feed)

    def test_output_feed_xmltv(self):
        self._assert_row_independent(_seed_guide_scope, '/xmltv.php?username=tv&password=tv',
                                     configure=_enable_output_feed)

    def test_jobs_page(self):
        """The Scheduled Jobs page's rows come from the scheduler, not from a query, so the
        row count is the number of APScheduler jobs - but each recording row resolves its
        Recording (name, status) and each sync row its Account, which is where the per-row
        DB lookup lives (dev/changelog/730, dev/docs/BUGS.md 2026-08-18)."""
        self._assert_row_independent(
            _seed_scheduled_recordings, '/jobs',
            prepare=lambda: mock.patch.object(
                scheduler_mod, 'get_scheduler',
                return_value=_fake_scheduler_for_scheduled_recordings()))

    def test_jobs_page_sync_and_check_rows(self):
        """Each sync and health check row carries a runtime estimate from its run history;
        reading it per row was one query per account and would have been one per check."""
        self._assert_row_independent(
            _seed_scheduled_checks, '/jobs',
            prepare=lambda: mock.patch.object(
                scheduler_mod, 'get_scheduler',
                return_value=_fake_scheduler_for_scheduled_checks()))

    def test_accounts_list_page(self):
        self._assert_row_independent(_seed_accounts, '/accounts')

    def test_account_detail_page(self):
        self._assert_row_independent(_seed_account_history,
                                     lambda: f'/accounts/{_scaling_account_id()}')

    def test_account_detail_page_with_seat_holders(self):
        self._assert_row_independent(_seed_account_with_seat_holders,
                                     lambda: f'/accounts/{_scaling_account_id()}',
                                     prepare=_holding_seats)

    def test_epg_source_review_page(self):
        for view in ('proposals', 'disagreements', 'rejected', 'shared'):
            with self.subTest(view=view):
                self._assert_row_independent(
                    _seed_name_match_review,
                    lambda: f'/epg-sources/{_scaling_name_source_id()}/review?view={view}')

    def test_channel_guide_compare_page(self):
        for diff in ('0', '1'):
            with self.subTest(diff=diff):
                self._assert_row_independent(
                    _seed_guide_compare,
                    lambda: f'/channels/{_scaling_compare_channel_id()}/guide-compare?diff={diff}')

    def test_epg_manager_page(self):
        """The page is a shell over JSON routes (dev/changelog/1822): the shell itself, the
        scan's clusters, and one account's scope, each in fixed queries."""
        for url in ('/epg-manager', '/api/epg-manager/similar',
                    '/api/epg-manager/similar?kind=details', '/api/epg-manager/similar?q=Manager',
                    lambda: f'/api/epg-manager/accounts/{_scaling_manager_account_id()}',
                    lambda: f'/api/epg-manager/providers/{_scaling_manager_provider_id()}'):
            with self.subTest(url=url):
                self._assert_row_independent(_seed_epg_manager, url)

    def test_group_detail_page(self):
        self._assert_row_independent(_seed_group_members, lambda: f'/channel-groups/{_scaling_group_id()}')

    def test_channel_detail_page(self):
        # Every History list shown whole, so the rows themselves scale - the first 25 would cap
        # the rendered rows and hide a per-row lookup in the table loops; and sorted on the
        # server by a heading as well as newest first (dev/changelog/2103).
        whole = 'shown=100000&tests_shown=100000&recs_shown=100000'
        for qs in (whole, whole + '&tsort=bitrate&tdir=asc&rsort=name', whole + '&tsort=status'):
            with self.subTest(qs=qs):
                self._assert_row_independent(
                    _seed_channel_history, lambda: f'/channels/{_scaling_channel_id()}?{qs}')

    def test_channel_detail_page_with_many_carriers(self):
        self._assert_row_independent(
            _seed_channel_carriers, lambda: f'/channels/{_scaling_channel_id()}')

    def test_lineup_page(self):
        for tab in ('channels', 'activity', 'settings'):
            with self.subTest(tab=tab):
                self._assert_row_independent(
                    _seed_lineup_pages,
                    lambda: f'/accounts/lineups/{_scaling_lineup_id()}?tab={tab}')

    def test_lineup_category_page(self):
        self._assert_row_independent(
            _seed_lineup_pages,
            lambda: f'/accounts/lineups/{_scaling_lineup_id()}/category?name=Cat')

    def test_lineup_find_api(self):
        for q in ('', 'Lineup'):
            with self.subTest(q=q):
                self._assert_row_independent(
                    _seed_lineup_pages,
                    lambda: f'/api/provider-lineups/{_scaling_lineup_id()}/find?q={q}&chip=all')

    def test_accounts_and_account_pages_with_lineups(self):
        for url in ('/accounts', lambda: f'/accounts/{_scaling_solo_id()}'):
            with self.subTest(url=url):
                self._assert_row_independent(_seed_lineup_pages, url)

    def test_provider_channel_page(self):
        self._assert_row_independent(
            _seed_rowless_channels, lambda: f'/channels/provider/{_scaling_rowless_id()}')

    def test_channel_search_api_with_channels_no_account_has_a_row_for(self):
        self._assert_row_independent(
            _seed_rowless_channels,
            '/api/channels/search?standing=showuncarried&standing=showuntested'
            '&standing=shownoepg&standing=showmembers')

    def test_index_page_with_recordings_of_a_channel_no_account_has_a_row_for(self):
        self._assert_row_independent(_seed_rowless_channels, '/recordings')

    def test_channel_search_api(self):
        self._assert_row_independent(_seed_search_channels, '/api/channels/search')

    def test_channel_search_api_with_provider_channels(self):
        self._assert_row_independent(_seed_search_streams, '/api/channels/search')

    def test_channel_search_api_finding_provider_channels_by_another_name(self):
        # The typed-text path asks which carrier matched, once for the page.
        self._assert_row_independent(_seed_search_streams, '/api/channels/search?q=Canal')

    def test_channel_search_api_with_a_query(self):
        # A typed query adds the two enrichments that only exist while there is text to
        # match - the per-field "why" matrix and the program behind an EPG hit - and both
        # are shaped as one query for the page rather than one per row.
        self._assert_row_independent(
            _seed_search_channels,
            '/api/channels/search?q=wembley&in=name&in=epg-title&in=epg-desc')

    def test_channel_search_api_with_a_query_on_the_index(self):
        self._assert_row_independent(
            _seed_search_channels_indexed,
            '/api/channels/search?q=wembley&in=name&in=epg-title&in=epg-desc')

    def test_channel_search_api_rows_only(self):
        # `facets=` is the fetch the page makes on every keystroke; it must not quietly
        # pick up per-row work that the facet-bearing fetch was hiding.
        self._assert_row_independent(_seed_search_channels,
                                     '/api/channels/search?facets=')

    def test_channel_search_api_with_group_rows(self):
        """A page of GROUP rows (dev/changelog/811). Every one of them says how many members
        it has, how many are recording-enabled, its health, which member it would record
        from and what that member is airing - and `DESIGN-group-search-rows.md` §5.2's
        fourth rule is that all of it is batch-fetched. This is the case that rule asks for.
        """
        self._assert_row_independent(_seed_search_groups, '/api/channels/search')

    def test_channel_search_api_with_group_rows_unfolded(self):
        """The same page with the members put back as their own rows, which is the shape
        that carries BOTH row kinds at once - the group enrichments and the channel ones on
        one page, each batched over its own kind."""
        self._assert_row_independent(
            _seed_search_groups,
            '/api/channels/search?' + unfolded_query())

    def test_airing_search_api_relabelled_as_groups(self):
        """The airing grain with "Collapse channel groups" on, over a scaling number of
        groups: the surviving row is relabelled as the group it stands for, which needs the
        winners of the ranking window and then those groups' own payloads. Both are one
        query for the page, not one per row."""
        self._assert_row_independent(_seed_search_groups,
                                     '/api/channels/search?grain=airings')

    def test_airing_search_api(self):
        """The airing grain (dev/changelog/412) is a second row-scaling surface on the same
        endpoint, and it enriches MORE per row than the channel grain does - the channel's
        own values, plus a recording match and a rendered filename per showing. Every one of
        those has to be one query for the page."""
        self._assert_row_independent(_seed_search_channels,
                                     '/api/channels/search?grain=airings')

    def test_airing_search_api_with_a_query(self):
        self._assert_row_independent(
            _seed_search_channels,
            '/api/channels/search?grain=airings&q=wembley&in=name&in=epg-title&in=epg-desc')

    def test_airing_search_api_on_the_index(self):
        """With the index usable the planner probes before it commits. The probe is memoized
        on SearchContext, so it must not become one query per facet dimension - and it must
        certainly not become one per row."""
        self._assert_row_independent(
            _seed_search_channels_indexed,
            '/api/channels/search?grain=airings&q=wembley&in=name&in=epg-title&in=epg-desc')

    def test_airing_search_api_rows_only(self):
        self._assert_row_independent(_seed_search_channels,
                                     '/api/channels/search?grain=airings&facets=')

    def test_airing_search_api_with_tag_cleanup_configured(self):
        """The cases above render every filename with EMPTY cleanup lists, which is the one
        configuration where render_filename_template asks the database for nothing. With a
        cleanup list set it looks tags up by name, and without a prefetched map that is one
        Tag query per showing.

        This is not a hypothetical configuration: the filename designer
        (dev/changelog/441) is what makes setting those lists a one-modal change, so the
        surface that made this reachable is the reason this case exists. Patched rather
        than driven off config.yaml, because the route resolves its config at runtime and
        a test that edited the real file to exercise this would be writing into
        production - which is exactly how this was found.
        """
        cleanup = [('live', 'remove'), ('new', 'replace')]
        # The naming is resolved per channel as a (template, cleanup) pair
        # (dev/changelog/1161); every channel gets a non-empty cleanup list here.
        with mock.patch.object(
                rows_mod, '_filename_namings',
                side_effect=lambda channels, ctx: {c.id: ('{title} {tag:live}', cleanup)
                                                   for c in channels}):
            self._assert_row_independent(_seed_search_channels,
                                         '/api/channels/search?grain=airings&facets=')

    def test_guide_epg_api(self):
        """_entries_in_window in app/routes/guide.py used to run once per channel - one
        windowed EPGEntry query for the whole page now (dev/changelog/567,
        BUGS.md 2026-08-11)."""
        now = datetime.utcnow().replace(minute=0, second=0, microsecond=0)
        start = now.strftime('%Y-%m-%dT%H:%M:%S')
        end = (now + timedelta(hours=48)).strftime('%Y-%m-%dT%H:%M:%S')
        self._assert_row_independent(
            _seed_guide_channels, f'/api/guide/epg?start={start}&end={end}')

    def test_channel_search_catalog_api(self):
        self._assert_row_independent(_seed_search_channels,
                                     '/api/channels/search/catalog')

    def test_group_detail_rows_api(self):
        self._assert_row_independent(
            _seed_group_members, lambda: f'/api/channel-groups/{_scaling_group_id()}/detail-rows')

    def test_group_detail_with_provider_copies(self):
        for path in ('/channel-groups/{}', '/api/channel-groups/{}/detail-rows'):
            with self.subTest(path=path):
                self._assert_row_independent(
                    _seed_group_provider_copies, lambda: path.format(_scaling_group_id()))

    def test_group_detail_with_auto_backups(self):
        for path in ('/channel-groups/{}', '/api/channel-groups/{}/detail-rows'):
            with self.subTest(path=path):
                self._assert_row_independent(
                    _seed_group_auto_backups, lambda: path.format(_scaling_group_id()))

    def test_the_auto_backup_seed_lists_one_line_a_member(self):
        """The case above proves nothing if the seed stops producing auto backups."""
        t = make_test_app()
        self.addCleanup(t.cleanup)
        _seed_group_auto_backups(4)
        data = t.client.get(f'/api/channel-groups/{_scaling_group_id()}/detail-rows').get_json()
        self.assertEqual(sorted(len(v) for v in data['others'].values()), [1, 1, 1, 1])


#: Page endpoints that have a case above, mapped to the test method that measures them.
#: An entry here is a claim that the page's I/O has been proven row-independent; the value
#: is what a reader follows to see what was actually seeded.
COVERED = {
    'dashboard.dashboard': 'test_dashboard_page',
    'recordings.index': 'test_index_page',
    'recordings.recording_detail': 'test_recording_detail_page',
    'guide.guide': 'test_guide_page',
    'channels.channel_browser': 'test_channels_hub_page',
    'channels.channel_detail': 'test_channel_detail_page',
    'channels.provider_channel_detail': 'test_provider_channel_page',
    'providers.lineup_page': 'test_lineup_page',
    'providers.lineup_category_page': 'test_lineup_category_page',
    'channels.channel_guide_compare': 'test_channel_guide_compare_page',
    'epg_manager.epg_manager': 'test_epg_manager_page',
    'channel_groups.groups_page': 'test_groups_page',
    'channel_groups.group_detail': 'test_group_detail_page',
    'channels.channels_health_checks_guide': 'test_guide_health_check_page_and_rows',
    'alerts.alert_center': 'test_alerts_page',
    'alerts.ignored_alerts': 'test_ignored_alerts_page',
    'tags.tags_list': 'test_tags_page',
    'channel_collections.collections_page': 'test_channel_collections_page',
    'channels.channels_health_checks': 'test_health_checks_page',
    'channel_collections.collection_page': 'test_channel_collection_page',
    'replacements.review_page': 'test_replacements_page',
    'channel_hide_rules.hide_rules_page': 'test_hide_rules_page',
    'auto_rules.rules_page': 'test_rules_page',
    'auto_rules.rule_page': 'test_rule_page',
    'sports.sports_page': 'test_sports_page',
    'sports.league_page': 'test_sports_league_page',
    'sports.game_check_page': 'test_game_check_page',
    'accounts.accounts_list': 'test_accounts_list_page',
    'accounts.account_detail': 'test_account_detail_page',
    'accounts.epg_source_review': 'test_epg_source_review_page',
    'profiles.profiles_list': 'test_profiles_page',
    'health_check_profiles.health_check_profiles_list': 'test_health_check_profiles_page',
    'jobs.jobs_page': 'test_jobs_page',
    'setup.get_started': 'test_get_started_page',
    'output_feed.player_api': 'test_output_feed_catalog',
    'iptv_output.page': 'test_iptv_output_page',
    'ai_mcp_page.page': 'test_ai_mcp_page',
    'iptv_output.arrange_page': 'test_iptv_output_arrange_page',
    'iptv_output.arrange_category_page': 'test_iptv_output_category_page',
    'output_feed.get_php': 'test_output_feed_playlist',
    'output_feed.xmltv': 'test_output_feed_xmltv',
}

#: Page endpoints that cannot scale with row count, and the checkable reason why. A reason
#: beginning with `_REDIRECT` is verified rather than trusted - see
#: `test_every_redirect_reason_still_redirects`.
_REDIRECT = 'Redirect: '

NOT_ROW_SCALING = {
    'channel_tests.channel_tests': _REDIRECT + 'old URL, now the Channels hub.',
    'channel_tests.guide_channel_tests': _REDIRECT + "old URL, now the TV Guide check's page.",
    'channel_tests.on_demand_job_detail': _REDIRECT + 'old URL, now the check detail page.',
    'channels.channels_health': _REDIRECT + "old URL, now the TV Guide check's page.",
    'channels.channels_test_runs': _REDIRECT + 'old URL, now the Health checks page.',
    'channels.test_run_detail': _REDIRECT + 'old URL, now the check detail page.',
    'channels.health_check_detail': _REDIRECT + 'a check is its group, so this is the group page (changelog/1077).',
    'guide.channel_browser': _REDIRECT + 'old URL, now the Channels hub.',
    'guide.epg_status': _REDIRECT + 'old URL, the EPG Browser is retired (changelog/631).',
    'recordings.new_recording': _REDIRECT + 'manual scheduling is a modal on the TV Guide.',
    'system.system_page': _REDIRECT + 'the System page opens on its Readiness tab.',

    'accounts.new_account': _REDIRECT + 'Add account is a dialog on the list (changelog/2077).',
    'setup.examples_activity': (
        "The example channels' progress card: the load's five fixed steps from memory, plus "
        'one get() each for the account, the group and the tested channel. Nothing on it is '
        'a list of rows.'),
    'auth.login': (
        'The login form. Renders no collection, and reaches the database for nothing - the '
        'gate reads app.config["AUTH"] and the in-memory lockout table.'),
    'logs.logs_page': (
        'Page chrome and the configured log path only; it renders no log lines. The lines '
        'arrive from /api/logs/history, which is a file tail hard-capped at 5000 lines and '
        'touches no database row.'),
    'system.maintenance': (
        'Seven cards whose contents all arrive by fetch, under the System tabs and number row '
        '(filled by script from the nav-status poll). The only server-rendered values are the '
        'backup schedule, the Docker flag and the version, which are config, not measurement.'),
    'system.readiness_page': (
        'The page shell only: the head, its buttons, the System tabs and number row (both '
        'filled by script from the nav-status poll) and an empty #rd-content. Every check '
        'and capability arrives from /api/readiness, which counts rows and carries its own '
        'case above (test_readiness_report).'),
    'settings.settings': (
        'Renders config.yaml, whose size is bounded by the key set in app/config.py. Nothing '
        'on it grows with a database table.'),
    'settings.notifications_settings': (
        'Renders one card per configured notification service - a config dict the user edits '
        'by hand, not a table that grows with recordings, channels or alerts.'),

    'channel_tests.serve_screenshot': (
        'Serves one screenshot file from disk. Not a page and renders no rows.'),
    'recordings.live_thumbnail': (
        'Serves one JPEG for one recording. Not a page and renders no rows.'),
    'recordings.recording_sports_image': (
        'Serves one downloaded TheSportsDB image for one recording (dev/changelog/1465). Not a page '
        'and renders no rows.'),
    'recordings.recording_file': (
        'Serves one recording\'s own file (dev/changelog/1312). Not a page and renders no rows.'),
    'recordings.recording_file_check': (
        'Opens one recording\'s file and answers with one JSON object about it. Not a page and '
        'renders no rows.'),
    'output_feed.live': (
        'Plays ONE channel to an IPTV player: resolves one feed id and either redirects or relays '
        'its stream. Not a page and renders no rows; the catalog answers it lists from carry '
        'their own cases (test_output_feed_catalog and siblings).'),
    'output_feed.logo': (
        'Serves ONE channel\'s logo image to an IPTV player: one channel looked up by id, one '
        'membership check, then a cached file or one fetch (dev/changelog/1618). Not a page and '
        'renders no rows.'),
    'sports.league_badge': (
        "Serves ONE downloaded league badge, a league's mark on the Sports pages: one image row "
        'looked up by its stored name, one team or league check, then the file (dev/changelog/1971). '
        'Not a page and renders no rows.'),
    'output_feed.sports_logo': (
        'Serves ONE downloaded badge image to an IPTV player: one image row looked up by its stored '
        'name, one team or league check, then the file (dev/changelog/1857). Not a page and '
        'renders no rows.'),
}


class PageCaseCoverageTests(unittest.TestCase):
    """Every page route is either measured above or has a stated reason it cannot scale.

    This is the half that keeps the rule alive. CLAUDE.md has required a case here for every
    row-scaling page since the second of the five per-row-I/O incidents, but the case list
    was maintained by hand, so a page shipped without one was uncovered silently and forever
    - which is how `/jobs`, `/profiles`, `/health-check-profiles`, `/alerts/ignored` and
    `/recordings/<id>` all ended up with no guard. Same shape as
    test_global_state_isolation.py::ProcessGlobalCoverageTests: a new route with no decision
    is a red test now, rather than a page nobody notices is unmeasured.
    """

    @staticmethod
    def _page_endpoints(app):
        """Every GET rule that serves a user-facing page.

        `/api/*` is excluded because a JSON endpoint is not a page - the two search
        endpoints that DO scale are measured above by URL, deliberately, since their row
        payload is the thing at risk. `/mockups/*` is excluded because it is a dev-only
        static file server gated behind flask.serve_mockups (dev/docs/DESIGN.md 11.5) and is
        not registered at all unless that key is on.
        """
        out = {}
        for rule in app.url_map.iter_rules():
            if 'GET' not in rule.methods:
                continue
            if rule.endpoint == 'static' or rule.rule.startswith(('/api/', '/mockups/')):
                continue
            out[rule.endpoint] = rule.rule
        return out

    def test_every_page_route_is_measured_or_has_a_reason(self):
        t = make_test_app()
        try:
            endpoints = self._page_endpoints(t.app)
        finally:
            t.cleanup()
        undecided = sorted(
            f'{ep} ({path})' for ep, path in endpoints.items()
            if ep not in COVERED and ep not in NOT_ROW_SCALING)
        self.assertEqual(
            undecided, [],
            'page routes with no row-scaling decision: ' + str(undecided) + '. Either add a '
            'case to PageScalingTests and name it in COVERED, or add a NOT_ROW_SCALING entry '
            'saying in one checkable sentence why the page cannot grow with row count. '
            'Leaving it undecided is how five separate per-row-I/O incidents reached '
            'production.')

    def test_neither_list_names_a_route_that_no_longer_exists(self):
        """A stale entry reads as coverage this file is not actually providing."""
        t = make_test_app()
        try:
            endpoints = self._page_endpoints(t.app)
        finally:
            t.cleanup()
        stale = sorted(set(COVERED) | set(NOT_ROW_SCALING))
        stale = [ep for ep in stale if ep not in endpoints]
        self.assertEqual(stale, [], f'COVERED/NOT_ROW_SCALING name dead endpoints: {stale}')

    def test_every_covered_route_names_a_test_that_exists(self):
        missing = sorted(f'{ep} -> {name}' for ep, name in COVERED.items()
                         if not hasattr(PageScalingTests, name))
        self.assertEqual(missing, [],
                         f'COVERED points at test methods that do not exist: {missing}')

    def test_the_two_lists_do_not_overlap(self):
        both = sorted(set(COVERED) & set(NOT_ROW_SCALING))
        self.assertEqual(both, [], f'endpoints claimed as both measured and exempt: {both}')

    def test_every_redirect_reason_still_redirects(self):
        """The allowlist's largest family says "this page is only a redirect". That is a
        claim about live behavior, so check it rather than trust the prose - a redirect
        route quietly given a real template would otherwise keep its exemption."""
        t = make_test_app()
        try:
            endpoints = self._page_endpoints(t.app)
            not_redirecting = []
            for ep, reason in sorted(NOT_ROW_SCALING.items()):
                if not reason.startswith(_REDIRECT):
                    continue
                path = endpoints[ep].replace('<int:job_id>', '1') \
                                    .replace('<int:recording_id>', '1')
                resp = t.client.get(path)
                if resp.status_code not in (301, 302, 303, 307, 308):
                    not_redirecting.append(f'{ep} ({path}) returned {resp.status_code}')
        finally:
            t.cleanup()
        self.assertEqual(
            not_redirecting, [],
            'NOT_ROW_SCALING claims these are redirects, but they are not: '
            f'{not_redirecting}. If one now renders a page, it needs a real case.')


if __name__ == '__main__':
    unittest.main(verbosity=2)
