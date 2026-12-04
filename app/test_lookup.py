"""The latest and the recent health checks of a set of channels, one query each
(dev/changelog/1871).

Kept out of the route modules so a background job (the recorder, the tester, a dynamic
category's refresh) reads a channel's checks without importing a blueprint."""

from datetime import datetime, timedelta

from sqlalchemy import func

from . import db
from .database import ChannelTest, TEST_STATUS_COMPLETED


# Sentinel for latest_tests_by_channel: latest test regardless of job -
# used by the TV Guide health dots and the Browse tab.
ANY_JOB = object()


def latest_tests_by_channel(channel_ids, for_job_id=ANY_JOB):
    """Return dict of channel_id → ChannelTest (latest per channel).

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
    if not channel_ids:
        return {}
    max_id_q = (
        db.session.query(func.max(ChannelTest.id).label('max_id'))
        .filter(ChannelTest.channel_id.in_(channel_ids))
    )
    if for_job_id is not ANY_JOB:
        max_id_q = max_id_q.filter(ChannelTest.job_id == for_job_id)
    sub = max_id_q.group_by(ChannelTest.channel_id).subquery()
    tests = ChannelTest.query.filter(
        ChannelTest.id.in_(db.session.query(sub.c.max_id))
    ).all()
    return {t.channel_id: t for t in tests}


def recent_tests_by_channel(channel_ids, days, now=None):
    """channel_id -> [ChannelTest, ...] for every COMPLETED test of these channels that
    started inside the last `days` days and measured a bitrate, whatever job ran it (a
    recording's pre-check included, for the same reason ANY_JOB reads it above).

    The format ranking's window (channel_groups.format_buckets): a channel's bitrate for a
    ranking is the median over these, not its single latest check. COMPLETED only, which is
    the PASS and WARN labels: a FAILED test stores the bitrate it measured before the
    placeholder-clip, short-capture or quality verdict failed it, and that number is the
    provider's offline clip or a stalled capture, not the feed. One query for the whole
    list, grouped here - a channel has many tests, so this is a list per key and never a
    {key: row} map (dev/changelog/1487)."""
    if not channel_ids or days <= 0:
        return {}
    since = (now or datetime.utcnow()) - timedelta(days=days)
    tests = (ChannelTest.query
             .filter(ChannelTest.channel_id.in_(channel_ids),
                     ChannelTest.status == TEST_STATUS_COMPLETED,
                     ChannelTest.test_started_at >= since,
                     ChannelTest.bitrate_kbps.isnot(None))
             .order_by(ChannelTest.test_started_at)
             .all())
    out = {}
    for t in tests:
        out.setdefault(t.channel_id, []).append(t)
    return out


def latest_finished_tests_by_channel(channel_ids, passed_only: bool = False):
    """channel_id -> the channel's latest check that measured something, whatever ran it: one
    that ended (a row is written FAILED when its probe starts and has no test_ended_at until it
    ends) and was not cancelled or preempted, since a probe that measured nothing is not a
    check and the one before it counts (DESIGN-output-feed.md 17.7). `passed_only` narrows it
    to the latest check that passed, whose format is the channel's last measured one. One
    grouped query per 900 ids."""
    from .database import TEST_STATUS_FAILED
    statuses = [TEST_STATUS_COMPLETED] if passed_only else [TEST_STATUS_COMPLETED, TEST_STATUS_FAILED]
    ids = sorted(set(channel_ids))
    out = {}
    for start in range(0, len(ids), 900):
        sub = (db.session.query(func.max(ChannelTest.id).label('max_id'))
               .filter(ChannelTest.channel_id.in_(ids[start:start + 900]),
                       ChannelTest.status.in_(statuses),
                       ChannelTest.test_ended_at.isnot(None))
               .group_by(ChannelTest.channel_id).subquery())
        # max(id) per channel: one row per channel_id by construction.
        for t in ChannelTest.query.filter(ChannelTest.id.in_(db.session.query(sub.c.max_id))):
            out[t.channel_id] = t
    return out
