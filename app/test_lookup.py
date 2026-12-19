"""The latest and the recent health checks of a set of channels, a fixed number of queries
each (dev/changelog/1871).

Kept out of the route modules so a background job (the recorder, the tester, a dynamic
category's refresh) reads a channel's checks without importing a blueprint.

**Every lookup here is stream-aware** (dev/docs/DESIGN-provider-streams.md 6.3,
dev/changelog/1884): a health check tests one row of each provider stream, so a row's tests
are its own plus the stream-scoped ones (`ChannelTest.scope == SCOPE_STREAM`) of the other
rows of its stream. Format, resolution and the offline clip are facts about the stream and
come from whichever copy was tested; a failure that is one account's, or not yet anyone's, is
never read as another copy's. So a test in an answer can belong to another row than its key:
read the key, not `test.channel_id`, for "which row is this about". `own_only=True` is the
row's own tests and nothing else, for a caller that manages the rows themselves (deleting,
pruning, a running test's own row)."""

from datetime import datetime, timedelta

from sqlalchemy import func

from . import db
from .database import Channel, ChannelTest, SCOPE_STREAM, TEST_STATUS_COMPLETED
from .duplicate_streams import own_key


# Sentinel for latest_tests_by_channel: latest test regardless of job -
# used by the TV Guide health dots and the Browse tab.
ANY_JOB = object()


def _chunks(ids, size=900):
    ids = list(ids)
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def stream_rows(channel_ids) -> dict:
    """{channel id: [every row id of its stream, itself included]} for the ones among
    `channel_ids` that share their stream with another row; a channel in no cluster is left
    out. The reach of every lookup here, and of a check's page asking which row stood in for
    another. Two queries per 900 ids, the second only when some row is in a cluster."""
    ids = sorted({c for c in channel_ids if c is not None})
    cluster_of = {}
    for chunk in _chunks(ids):
        cluster_of.update(db.session.query(Channel.id, Channel.provider_channel_id)
                          .filter(Channel.id.in_(chunk), Channel.is_duplicate_stream,
                                  Channel.provider_channel_id.isnot(None)).all())
    members = {}
    for chunk in _chunks(sorted(set(cluster_of.values()))):
        for cid, cluster in (db.session.query(Channel.id, Channel.provider_channel_id)
                             .filter(Channel.provider_channel_id.in_(chunk)).all()):
            members.setdefault(cluster, []).append(cid)
    return {cid: sorted(members[cluster]) for cid, cluster in cluster_of.items()
            if len(members.get(cluster, ())) > 1}


def _latest_ids(channel_ids, filters, stream_only=False) -> dict:
    """{channel id: its highest ChannelTest id passing `filters`}, the row's own tests only;
    `stream_only` keeps the stream-scoped ones. One grouped query per 900 ids."""
    out = {}
    for chunk in _chunks(sorted(set(channel_ids))):
        q = (db.session.query(ChannelTest.channel_id, func.max(ChannelTest.id))
             .filter(ChannelTest.channel_id.in_(chunk), *filters))
        if stream_only:
            q = q.filter(ChannelTest.scope == SCOPE_STREAM)
        out.update(q.group_by(ChannelTest.channel_id).all())
    return out


def _latest(channel_ids, filters, own_only) -> dict:
    """channel id -> the latest test passing `filters` among the row's own and, unless
    `own_only`, the stream-scoped ones of its stream's other rows."""
    wanted = sorted({c for c in channel_ids if c is not None})
    if not wanted:
        return {}
    # max(id) per channel: one id per key by construction, so the maps below are unique.
    best = _latest_ids(wanted, filters)
    reach = {} if own_only else stream_rows(wanted)
    if reach:
        shared = _latest_ids({c for rows in reach.values() for c in rows}, filters,
                             stream_only=True)
        for cid, rows in reach.items():
            ids = [shared[c] for c in rows if c != cid and c in shared]
            if cid in best:
                ids.append(best[cid])
            if ids:
                best[cid] = max(ids)
    tests = {}
    for chunk in _chunks(sorted(set(best.values()))):
        tests.update((t.id, t) for t in ChannelTest.query.filter(ChannelTest.id.in_(chunk)))
    return {cid: tests[tid] for cid, tid in best.items() if tid in tests}


def tests_of(channel_id):
    """(condition, other row ids): a SQL condition on ChannelTest naming every test of one
    channel as the lookups here read them, its own and the stream-scoped ones of its stream's
    other rows, and those other rows, for a list that names the copy a test ran on. The channel
    page's Test history (dev/changelog/2103). Two queries, the second only for a stream in a
    cluster."""
    others = [c for c in stream_rows([channel_id]).get(channel_id, ()) if c != channel_id]
    own = ChannelTest.channel_id == channel_id
    if not others:
        return own, []
    return db.or_(own, db.and_(ChannelTest.channel_id.in_(others),
                               ChannelTest.scope == SCOPE_STREAM)), others


def latest_tests_by_channel(channel_ids, for_job_id=ANY_JOB, own_only: bool = False):
    """Return dict of channel_id → ChannelTest (latest per channel, stream-aware: the module
    docstring says what that reads and what `own_only` turns off).

    for_job_id=<id>     → tests for this specific job (incl. the system guide job)
    for_job_id=ANY_JOB  → latest test regardless of job

    The _m004 backfill closed the old NULL scope (pre-unification guide tests), but
    job_id NULL did NOT stop existing: a recording's pre-check writes its tests with no
    job, identified by `pre_check_recording_id` instead. Those rows are reachable only
    through ANY_JOB, so they feed the format lock and every any-job surface while being
    invisible to every job-scoped one. That is deliberate - a pre-check is a real, and
    usually the freshest, measurement of the feed - but it means `for_job_id=None` is
    never the same thing as "no job selected": it filters on `job_id IS NULL` and returns
    only pre-check rows. Callers with no job in hand pass ANY_JOB.
    """
    filters = [] if for_job_id is ANY_JOB else [ChannelTest.job_id == for_job_id]
    return _latest(channel_ids, filters, own_only)


def recent_tests_by_channel(channel_ids, days, now=None, own_only: bool = False):
    """channel_id -> [ChannelTest, ...] for every COMPLETED test of these channels that
    started inside the last `days` days and measured a bitrate, whatever job ran it (a
    recording's pre-check included, for the same reason ANY_JOB reads it above), oldest
    first. Stream-aware: a test that measured another row of the channel's stream is in its
    list too, since the bitrate it measured is the stream's.

    The format ranking's window (channel_groups.format_buckets): a channel's bitrate for a
    ranking is the median over these, not its single latest check. COMPLETED only, which is
    the PASS and WARN labels: a FAILED test stores the bitrate it measured before the
    placeholder-clip, short-capture or quality verdict failed it, and that number is the
    provider's offline clip or a stalled capture, not the feed. A fixed number of queries
    for the whole list, grouped here - a channel has many tests, so this is a list per key
    and never a {key: row} map (dev/changelog/1487)."""
    wanted = sorted({c for c in channel_ids if c is not None})
    if not wanted or days <= 0:
        return {}
    since = (now or datetime.utcnow()) - timedelta(days=days)
    reach = {} if own_only else stream_rows(wanted)
    by_row = {}
    for chunk in _chunks(sorted(set(wanted) | {c for rows in reach.values() for c in rows})):
        for t in (ChannelTest.query
                  .filter(ChannelTest.channel_id.in_(chunk),
                          ChannelTest.status == TEST_STATUS_COMPLETED,
                          ChannelTest.test_started_at >= since,
                          ChannelTest.bitrate_kbps.isnot(None))
                  .order_by(ChannelTest.test_started_at)):
            by_row.setdefault(t.channel_id, []).append(t)
    out = {}
    for cid in wanted:
        tests = list(by_row.get(cid, ()))
        for other in reach.get(cid, ()):
            if other != cid:
                tests += [t for t in by_row.get(other, ()) if t.scope == SCOPE_STREAM]
        if tests:
            out[cid] = sorted(tests, key=lambda t: (t.test_started_at, t.id))
    return out


def latest_finished_tests_by_channel(channel_ids, passed_only: bool = False,
                                     own_only: bool = False):
    """channel_id -> the channel's latest check that measured something, whatever ran it: one
    that ended (a row is written FAILED when its probe starts and has no test_ended_at until it
    ends) and was not cancelled or preempted, since a probe that measured nothing is not a
    check and the one before it counts (DESIGN-output-feed.md 17.7). `passed_only` narrows it
    to the latest check that passed, whose format is the channel's last measured one.
    Stream-aware like every lookup here. A fixed number of grouped queries per 900 ids."""
    from .database import TEST_STATUS_FAILED
    statuses = [TEST_STATUS_COMPLETED] if passed_only else [TEST_STATUS_COMPLETED, TEST_STATUS_FAILED]
    return _latest(channel_ids, [ChannelTest.status.in_(statuses),
                                 ChannelTest.test_ended_at.isnot(None)], own_only)


def latest_tests_by_job(job_ids, channel_ids) -> dict:
    """{job_id: {channel_id: latest ChannelTest}} for every (job, channel) pair at once,
    stream-aware like latest_tests_by_channel(for_job_id=...) and the same answer as one
    call of it per job. A page listing several checks reads this once: a call per check is
    an N+1 (tests/test_scaling_pages.py::test_groups_page_with_attached_checks)."""
    jobs = sorted({j for j in job_ids if j is not None})
    wanted = sorted({c for c in channel_ids if c is not None})
    if not jobs or not wanted:
        return {}
    reach = stream_rows(wanted)

    def _ids(rows, stream_only):
        found = {}
        for chunk in _chunks(sorted(rows)):
            q = (db.session.query(ChannelTest.job_id, ChannelTest.channel_id, func.max(ChannelTest.id))
                 .filter(ChannelTest.channel_id.in_(chunk), ChannelTest.job_id.in_(jobs)))
            if stream_only:
                q = q.filter(ChannelTest.scope == SCOPE_STREAM)
            for job_id, cid, tid in q.group_by(ChannelTest.job_id, ChannelTest.channel_id):
                found[(job_id, cid)] = tid
        return found

    # max(id) per (job, channel): one id per key by construction.
    best = _ids(wanted, False)
    if reach:
        shared = _ids({c for rows in reach.values() for c in rows}, True)
        # Keyed by the row a test ran on, which may be a copy `channel_ids` does not list
        # (stream_tests.pick() and a second test both test one).
        readers = {}
        for cid, rows in reach.items():
            for row in rows:
                readers.setdefault(row, []).append(cid)
        for (job_id, other), tid in shared.items():
            for cid in readers.get(other, ()):
                if cid != other and tid > best.get((job_id, cid), 0):
                    best[(job_id, cid)] = tid
    tests = {}
    for chunk in _chunks(sorted(set(best.values()))):
        tests.update((t.id, t) for t in ChannelTest.query.filter(ChannelTest.id.in_(chunk)))
    out = {}
    for (job_id, cid), tid in best.items():
        if tid in tests:
            out.setdefault(job_id, {})[cid] = tests[tid]
    return out


def one_per_stream(tests_by_channel, stream_keys, channel_ids=None) -> list:
    """The tests in a lookup's answer, one for each provider stream: the latest among the
    rows of a stream, so a check's counts say how many channels it has an answer for with
    each counted once however many accounts carry it (dev/changelog/1879). `stream_keys` is
    duplicate_streams.stream_keys() over the same channels, read once by the caller;
    `channel_ids` narrows the answer to those rows. Pure."""
    best = {}
    for cid, t in tests_by_channel.items():
        if t is None or (channel_ids is not None and cid not in channel_ids):
            continue
        key = stream_keys.get(cid, own_key(cid))
        if key not in best or t.id > best[key].id:
            best[key] = t
    return list(best.values())


def stream_total(channel_ids, stream_keys) -> int:
    """How many provider streams `channel_ids` are. Pure."""
    return len({stream_keys.get(cid, own_key(cid)) for cid in channel_ids})
