"""The TV Guide's Health check tab (mockup 105, dev/changelog/2118): the automatic check
that tests one channel of every guide row, drawn beside the grid it serves.

A fixed number of queries whatever the guide or the check's history holds: the system group
and its job, its last runs (`JobRun`), the tests those runs made, and the lineup names of the
last run's channels. Its full page stays the system group's page (`full_url`), which the
Channel groups list does not draw (dev/changelog/1967)."""
from datetime import datetime

from flask import url_for

from .database import (ChannelGroup, ChannelTest, Channel, HealthCheckProfile, JobRun,
                       JOB_RUN_SUCCESS, OnDemandTestJob, TEST_STATUS_COMPLETED, db)
from .fmt_utils import fmt_duration, initials
from .logo_cache import resolve_logo_url
from .tz_utils import day_label, format_local

# How many runs "Last runs" lists.
RUN_COUNT = 6


def system_job():
    """The guide check's job, or None before the system group exists."""
    return (OnDemandTestJob.query.join(ChannelGroup, OnDemandTestJob.group_id == ChannelGroup.id)
            .filter(ChannelGroup.is_system.is_(True)).first())


def _runs(job):
    """The check's last full runs, newest first, each with the tests it made. A run is a
    `JobRun` window under the job's scheduler id (channel_tester._record_check_run); a test
    belongs to the run whose window holds its start. A resumed run is never recorded there, so
    its tests are in no run. A test made to settle another (`confirms_test_id`, a second
    account's copy, app/stream_tests.py) is not a channel of the run, so it is left out."""
    runs = (JobRun.query.filter_by(job_id=f'od_job_{job.id}')
            .order_by(JobRun.started_at.desc()).limit(RUN_COUNT).all())
    if not runs:
        return []
    lo = min(r.started_at for r in runs)
    hi = max(r.finished_at for r in runs)
    tests = (db.session.query(ChannelTest.id, ChannelTest.channel_id, ChannelTest.test_started_at,
                              ChannelTest.status, ChannelTest.quality_score,
                              ChannelTest.error_detail)
             .filter(ChannelTest.job_id == job.id, ChannelTest.confirms_test_id.is_(None),
                     ChannelTest.test_started_at >= lo, ChannelTest.test_started_at <= hi)
             .order_by(ChannelTest.test_started_at).all())
    out = []
    for r in runs:
        mine = [t for t in tests if r.started_at <= t.test_started_at <= r.finished_at]
        out.append({'run': r, 'tests': mine})
    return out


def check_view(cfg: dict, row_count: int, tz, h24: bool) -> dict | None:
    """Everything the Health check tab draws, or None before the system group exists."""
    from .check_window import format_window_label
    from .channel_tester import get_status
    from .routes.channel_groups import BAR_RUNNING, _action_bar_state, _schedule_ctx
    from . import provider_lineups
    job = system_job()
    if job is None:
        return None
    ct_cfg = cfg.get('channel_testing', {})
    tester = get_status()
    state = _action_bar_state(job, tester)
    now = datetime.utcnow()
    runs = _runs(job)

    def run_line(entry):
        r = entry['run']
        played = sum(1 for t in entry['tests'] if t.status == TEST_STATUS_COMPLETED)
        total = len(entry['tests'])
        return {
            'day': day_label(r.started_at, now, tz),
            'clock': format_local(r.started_at, 'clock', tz=tz, h24=h24),
            'took': fmt_duration((r.finished_at - r.started_at).total_seconds()),
            'played': played, 'total': total,
            'pct': round(100 * played / total) if total else 0,
            'all_played': total > 0 and played == total,
            'stopped': r.outcome != JOB_RUN_SUCCESS,
        }

    lines = [run_line(e) for e in runs]
    channels = []
    if runs:
        last = runs[0]['tests']
        ids = {t.channel_id for t in last}
        rows = {c.id: c for c in Channel.query.filter(Channel.id.in_(ids)).all()} if ids else {}
        names = provider_lineups.named(c.provider_channel_id for c in rows.values())
        for t in last:
            ch = rows.get(t.channel_id)
            name = provider_lineups.shown_name(names, ch) if ch else 'A channel since deleted'
            logo = (names.get(ch.provider_channel_id) or (None, None))[1] if ch else None
            played = t.status == TEST_STATUS_COMPLETED
            channels.append({
                'name': name, 'initials': initials(name),
                'logo_url': resolve_logo_url(ch, logo) if ch else None,
                'url': url_for('channels.channel_detail', channel_id=ch.id) if ch else None,
                'played': played,
                'why': '' if played else (t.error_detail or 'Did not play').splitlines()[0],
                'score': t.quality_score,
            })
    sched = _schedule_ctx(job, ct_cfg)
    live = tester if state == BAR_RUNNING else None
    last_at = runs[0]['run'].started_at if runs else job.completed_at
    return {
        'job_id': job.id, 'name': job.name, 'state': state,
        'schedule': sched,
        'paused': bool(job.recurring and job.recur_paused),
        'window_label': format_window_label(ct_cfg),
        'profile_id': job.profile_id,
        'profiles': [{'id': p.id, 'name': p.name}
                     for p in HealthCheckProfile.query.order_by(HealthCheckProfile.name)],
        'full_url': url_for('channel_groups.group_detail', group_id=job.group_id),
        'last': lines[0] if lines else None,
        'last_day': day_label(last_at, now, tz) if last_at else None,
        'last_clock': format_local(last_at, 'clock', tz=tz, h24=h24) if last_at else None,
        'runs': lines,
        'channels': channels,
        'row_count': row_count,
        'progress': ({'done': live.get('completed_channels', 0),
                      'total': live.get('total_channels', 0)} if live else None),
    }
