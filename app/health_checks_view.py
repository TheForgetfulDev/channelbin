"""What the Health checks page shows: every health check in the app, one row each, with what owns
it, how its channels are doing and when it last ran and runs next (DESIGN-collections.md 9, D7,
drawn as mockup 111, dev/changelog/2263).

Everything here reads. Whose a check is, what it tests and where its page is come from
app/check_owner.py, and a game's check from app/game_check.py: nothing is made, scheduled or
changed from this page.

A row's numbers are its channels' latest finished checks, whichever check ran each: a result
belongs to the channel, so one tested an hour ago by another check counts here too (the owner,
2026-12-23). The Channel collections list counts the same way.

Must be called inside a request: a game's address is url_for()'s."""
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from flask import url_for

from . import check_line, check_owner, db, event_channels, game_auto_check, game_check
from .database import (CHECK_LINE_GAME, CHECK_LINE_JOB, TEST_STATUS_COMPLETED, OnDemandTestJob, RecordingSports,
                       SportsEvent, SportsLeague)
from .fmt_utils import counted, length_words
from .tz_utils import format_local, get_display_tz, is_24h

log = logging.getLogger(__name__)

#: The /api/user-prefs key of the page's saved filters.
SAVED_FILTERS_PREF = 'health_checks_saved_filters'
#: A game ChannelBin will check on its own is listed when that check is no further off than this.
GAMES_AHEAD = timedelta(hours=24)
#: How many of the games checked last are listed.
GAMES_CHECKED = 5

# What a check belongs to, as the page groups and filters it.
KIND_GUIDE = 'guide'
KIND_GROUP = 'group'
KIND_COLLECTION = 'collection'
KIND_GAME = 'game'
KIND_NONE = 'none'
#: The page's sections in order: (kind, its heading, the filter's word, icon, icon color).
KINDS = (
    (KIND_GUIDE, 'The TV Guide', 'The TV Guide', 'nav-guide', 'blue'),
    (KIND_GROUP, 'Merged channels', 'A merged channel', 'group', 'green'),
    (KIND_COLLECTION, 'Channel collections', 'A channel collection', 'collection', 'violet'),
    (KIND_GAME, 'Games and events', 'A game or event', 'nav-sports', 'amber'),
    (KIND_NONE, 'Belongs to nothing', 'Nothing', 'warning', 'amber'),
)
#: Every kind of owner a stored check has, and the section it is listed in.
_KIND_OF_OWNER = {
    check_owner.OWNER_GUIDE: KIND_GUIDE,
    check_owner.OWNER_GROUP: KIND_GROUP,
    check_owner.OWNER_COLLECTION: KIND_COLLECTION,
    check_owner.OWNER_NONE: KIND_NONE,
}

# How a check is scheduled: the Schedule filter's values.
SCHED_RECUR = 'recur'
SCHED_ONCE = 'once'
SCHED_AUTO = 'auto'      # ChannelBin runs it on its own for a game coming up
SCHED_PAUSED = 'paused'
SCHED_NONE = 'none'
SCHEDULES = ((SCHED_RECUR, 'Recurring'), (SCHED_ONCE, 'One time'), (SCHED_AUTO, 'Before a game'),
             (SCHED_PAUSED, 'Paused'), (SCHED_NONE, 'Not set'))
#: The ones that will run by themselves.
SCHED_LIVE = (SCHED_RECUR, SCHED_ONCE, SCHED_AUTO)

# What its channels' latest checks came to: the Last result filter's values.
RESULT_FAILED = 'failed'
RESULT_WORKING = 'working'
RESULT_NONE = 'unchecked'
RESULTS = ((RESULT_FAILED, 'Some failed'), (RESULT_WORKING, 'None failed'), (RESULT_NONE, 'Not checked yet'))

# Whether it is doing something now: the Right now filter's values.
NOW_RUNNING = 'running'
NOW_WAITING = 'waiting'
NOW_IDLE = 'idle'
NOWS = ((NOW_RUNNING, 'Running'), (NOW_WAITING, 'Waiting in line'), (NOW_IDLE, 'Not running'))


@dataclass
class Row:
    """One check. `when` is its state in words with `tip` behind it; `next_at` is None when nothing
    will run it at a known time."""
    key: str
    kind: str
    name: str
    url: str = None
    facts: list = field(default_factory=list)
    n: int = 0
    works: int = 0
    failed: int = 0
    now: str = NOW_IDLE
    sched: str = SCHED_NONE
    when: str = ''
    tip: str = ''
    last_at: datetime = None
    next_at: datetime = None
    last: str = ''
    job_id: int = None
    #: The time a check scheduled once runs, which starting it by hand would use up.
    once_at: str = ''
    #: Where its schedule is set; None where its owner's page has no such address.
    edit_url: str = None

    @property
    def unchecked(self) -> int:
        return max(0, self.n - self.works - self.failed)

    @property
    def result(self) -> str:
        if self.failed:
            return RESULT_FAILED
        return RESULT_WORKING if self.works else RESULT_NONE

    @property
    def count(self) -> str:
        return counted(self.n, 'channel') if self.n else 'No channels'


class _When:
    """A time in the display timezone, its settings read once for the page."""

    def __init__(self):
        self.tz, self.h24 = get_display_tz(), is_24h()

    def __call__(self, dt) -> str:
        return format_local(dt, 'short_datetime', none_value='', tz=self.tz, h24=self.h24)


def _tested(status) -> str:
    done, total = status.get('completed_channels') or 0, status.get('total_channels') or 0
    return f'Running, {done:,} of {total:,}' if total else 'Running'


def _job_rows(cfg: dict, status: dict, line: dict, running_words, when) -> list:
    """The TV Guide's check, each group's and each collection's, in a fixed number of queries and
    two more per 900 channels among them."""
    from .duplicate_streams import stream_keys
    from .routes.channel_groups import _check_state
    from .routes.channel_tests import _recur_label
    from .test_lookup import latest_finished_tests_by_channel, one_per_stream, stream_total
    ct_cfg = cfg.get('channel_testing', {})
    jobs = OnDemandTestJob.query.order_by(OnDemandTestJob.id).all()
    ids = check_owner.run_ids_by_job(jobs)
    names = check_owner.names_by_job(jobs)
    every = sorted({i for mine in ids.values() for i in mine})
    latest = latest_finished_tests_by_channel(every)
    keys = stream_keys(every)
    rows = []
    for job in jobs:
        owner = check_owner.kind(job)
        kind = _KIND_OF_OWNER[owner]
        if kind == KIND_NONE:
            log.warning('Health check %d (%s) belongs to nothing', job.id, job.name)
        mine = ids[job.id]
        tests = one_per_stream({i: latest[i] for i in mine if i in latest}, keys)
        works = sum(1 for t in tests if t.status == TEST_STATUS_COMPLETED)
        row = Row(key=f'job-{job.id}', kind=kind, url=check_owner.page(job), job_id=job.id,
                  name='TV Guide' if kind == KIND_GUIDE else (names[job.id] or job.name),
                  n=stream_total(mine, keys), works=works, failed=len(tests) - works,
                  last_at=job.completed_at, last=when(job.completed_at))
        if row.url:
            row.edit_url = f'{row.url}?tab=settings'
        ran = f'Last run {row.last}.' if row.last else 'It has not run yet.'
        state = _check_state(job)
        label = _recur_label(job, ct_cfg) or ''
        # The schedule survives a run, so it is read from the columns and not from the state.
        if job.recurring:
            row.sched = SCHED_PAUSED if job.recur_paused else SCHED_RECUR
        elif state == 'once':
            row.sched = SCHED_ONCE
        if state == 'running':
            row.now = NOW_RUNNING
            row.when = _tested(status) if status.get('current_job_id') == job.id else 'Running'
            row.tip = 'Its channels are being tested now.'
        elif state == 'recur':
            row.next_at = job.scheduled_start_time
            row.when = f'Next {when(row.next_at)}' if row.next_at else 'Scheduled'
            row.tip = f'{label}. {ran}'
        elif state == 'once':
            row.next_at = job.scheduled_start_time
            row.once_at = when(row.next_at) or 'a time that is not known'
            row.when = f'Once, {row.once_at}' if row.next_at else 'Scheduled once'
            row.tip = f'It runs once and then has no schedule. {ran}'
        elif state == 'paused':
            row.when, row.tip = 'Paused', f'{label}. {ran}'
        elif state == 'cancelled':
            row.when = 'Cancelled'
            row.tip = f'Its last run was stopped before it finished, and nothing is scheduled. {ran}'
        elif state == 'none':
            row.when, row.tip = 'No schedule', f'It runs when you press Test now. {ran}'
        elif state is None:
            row.when = f'Unknown state: {job.status}'
            row.tip = 'ChannelBin does not recognize this health check\'s state. Please report it.'
        else:
            raise ValueError(f'a check state _job_rows() does not name: {state!r}')
        _wait(row, line.get((CHECK_LINE_JOB, job.id)), running_words)
        rows.append(row)
    return rows


def _wait(row: Row, waiting, running_words) -> None:
    """Say on `row` that a run of it waits: `waiting` is its entry in the health check line and how
    many are ahead of it, or None."""
    if waiting is None or row.now == NOW_RUNNING:
        return
    entry, ahead = waiting
    at = check_line.starts_at(entry)
    row.now = NOW_WAITING
    row.when = 'Waiting in line' if at is None else f'Carries on at {check_line.at_words(at)}'
    row.tip = check_line.start_words(entry, ahead, running_words)


def _running_event_id(status: dict):
    """The id of the game whose channels the tester is checking now, by a check of the game or by
    a recording's own check of its game, else None. Every kind of run is named."""
    if not status['is_running']:
        return None
    run = status['run_kind']
    if run == 'game_check':
        return status.get('game_check_event_id')
    if run == 'pre_check':
        return (db.session.query(SportsEvent.id)
                .join(RecordingSports, RecordingSports.tsdb_event_id == SportsEvent.tsdb_id)
                .filter(RecordingSports.recording_id == status.get('pre_check_recording_id'),
                        RecordingSports.removed_at.is_(None)).scalar())
    if run in ('job', 'one_off', 'stream_check'):
        return None
    raise ValueError(f'a tester run kind _running_event_id() does not name: {run!r}')


def _last_checked_ids() -> list:
    """The ids of the GAMES_CHECKED games checked last, newest first: by the check before a game
    or a person's (channel_check_at), or by an automatic pass, which keeps only its own end
    (game_check.last_pass()). A record that is not JSON has no such end, and a check that could
    not run (`ran` false) is not one."""
    from sqlalchemy import case, func
    def kept(key):
        return case((func.json_valid(SportsEvent.channel_check) == 1,
                     func.json_extract(SportsEvent.channel_check, key)), else_=None)
    ended = func.datetime(kept('$.ended_at'))
    at = func.max(func.coalesce(func.datetime(SportsEvent.channel_check_at), ''), func.coalesce(ended, ''))
    return [i for (i,) in db.session.query(SportsEvent.id)
            .filter(db.or_(SportsEvent.channel_check_at.isnot(None), SportsEvent.channel_check.isnot(None)), at != '',
                    func.coalesce(kept('$.ran'), 1) != 0)
            .order_by(at.desc(), SportsEvent.id.desc()).limit(GAMES_CHECKED)]


def _last_words(done: dict, when) -> tuple:
    """(what a game's row says of its last check when nothing is coming up, the same as a sentence)
    for game_check.pass_view()'s answer. Every state is named."""
    state, at = done['state'], when(done['ended_at'])
    if state == game_check.PASS_NEVER:
        return 'Not scheduled', 'It has not run yet.'
    if state == game_check.PASS_RUNNING:
        return 'Running', 'It is running now.'
    if state == game_check.PASS_CUT_OFF:
        return 'Cut off', 'ChannelBin stopped while its last check was running, so that one did not finish.'
    if state == game_check.PASS_NOT_RUN:
        return 'Could not run', f'Its last check could not run: {done["summary"] or "no reason was kept."}'
    if not at:
        at = 'at a time that was not kept'
    if state == game_check.PASS_ERROR:
        return f'Ended on an error, {at}', f'Its last check ended on an error, {at}.'
    if state == game_check.PASS_STOPPED:
        return f'Stopped {at}', f'Its last check was stopped {at}.'
    if state == game_check.PASS_DONE:
        return f'Ran {at}', f'Last run {at}.'
    raise ValueError(f'a pass state _last_words() does not name: {state!r}')


def _game_rows(cfg: dict, status: dict, line: dict, running_words, when, now: datetime) -> list:
    """The games with a check running, waiting or coming up in the next GAMES_AHEAD, and the ones
    checked last. A fixed number of queries."""
    from .sports_data import event_game_name
    from .sports_feed import follow_scope
    from .sports_times import Rules, not_checked_why
    from .sports_view import event_noun
    running = _running_event_id(status)
    waiting = {i for kind, i in line if kind == CHECK_LINE_GAME}
    checked = _last_checked_ids()
    lead = timedelta(minutes=int(game_check.settings(cfg)['lead_minutes']))
    # A check runs `lead` before the start, so a game starting that much later is still in reach.
    until = now + GAMES_AHEAD
    soon = SportsEvent.query.filter(db.or_(
        SportsEvent.guide_start.between(now, until + lead),
        SportsEvent.guide_start.is_(None) & SportsEvent.start_at.between(now, until + lead))).all()
    # The ones that just started may still have their PPV, event and team channels to check.
    started = SportsEvent.query.filter(SportsEvent.start_at.between(now - event_channels.CHECK_UNTIL, now)).all()
    on_ahead = {i: at for i, at in game_check.on_checks_ahead(
        {e.id: e for e in [*started, *soon]}.values(), cfg, now).items() if at <= until}
    leagues = {lg.id: lg for lg in SportsLeague.query.all()}
    # {event id: (when its check runs, whether a recording of it is what runs it)}
    planned = {}
    for e, recording_at in game_check.planned_checks(soon, cfg):
        begins = recording_at or game_check.game_start(e)
        at = begins - lead
        if begins > now and at <= until and (e.channel_check_at is None or e.channel_check_at < at):
            planned[e.id] = (at, recording_at is not None)
    scope, rules = follow_scope(), Rules(cfg)
    auto = {}
    for e in soon:
        if (e.league_id in leagues and game_check.game_start(e) <= until and game_auto_check.in_scope(e, scope)
                and not_checked_why(e) is None):
            answer = game_auto_check.resolve(e, rules.of(leagues[e.league_id].tsdb_id))[0]
            if game_auto_check.is_on(answer):
                auto[e.id] = answer
    others = ({running} if running is not None else set()) | waiting | set(planned) | set(on_ahead) | set(checked)
    wanted = others | set(auto)
    events = {e.id: e for e in [*started, *soon] if e.id in wanted}
    missing = wanted - set(events)
    if missing:
        events.update((e.id, e) for e in SportsEvent.query.filter(SportsEvent.id.in_(missing)))
    sums = game_check.summaries(events.values(), cfg, now)
    # One that has all its league's answer asks for has nothing coming up. A game no channel
    # carries yet has it too, by the count, and is still to be checked.
    have = game_auto_check.progress([e for i, e in events.items() if i in auto], cfg, now, sums)
    listed = {i for i, answer in auto.items() if not have[i].streams or not have[i].reached(answer)}
    rows = []
    for event in (e for e in events.values() if e.id in others | listed):
        league = leagues.get(event.league_id)
        one = event_noun(league, event)
        start = game_check.game_start(event)
        done = game_check.pass_view(event, event.id == running)
        not_run = done['state'] == game_check.PASS_NOT_RUN
        s = sums.get(event.id)
        row = Row(key=f'game-{event.id}', kind=KIND_GAME, name=event_game_name(event),
                  url=url_for('sports.game_check_page', event_id=event.id),
                  facts=[f for f in (league.name if league is not None else '', when(start)) if f],
                  n=s.carrying if s else 0, works=s.works if s else 0, failed=s.failed if s else 0,
                  last_at=None if not_run else done['ended_at'],
                  last='' if not_run else when(done['ended_at']))
        last, ran = _last_words(done, when)
        if event.id in planned or event.id in on_ahead or event.id in listed:
            row.sched = SCHED_AUTO
        if event.id == running:
            row.now, row.when, row.tip = NOW_RUNNING, _tested(status), 'Its channels are being tested now.'
        elif event.id in planned:
            at, by_recording = planned[event.id]
            row.next_at = at
            row.when = f'Next {when(at)}' if at > now else 'Due now'
            row.tip = (f'ChannelBin tests its channels {length_words(lead)} before '
                       f'{"your recording of it" if by_recording else f"the {one}"} starts. {ran}')
        elif event.id in on_ahead:
            row.next_at = at = on_ahead[event.id]
            row.when = f'Next {when(at)}' if at > now else 'Due now'
            row.tip = (f'ChannelBin tests its PPV, event and team channels once the {one} is on, when a check of '
                       f'them counts. {ran}')
        elif event.id in listed:
            row.when = 'As channels are listed'
            row.tip = f'Its automatic health check tests its channels as your guide lists the {one} on them. {ran}'
        else:
            row.when = last
            row.tip = f'Nothing will check this {one} on its own. Its page can run a check. {ran}'
        _wait(row, line.get((CHECK_LINE_GAME, event.id)), running_words)
        rows.append(row)
    return rows


def page_context(cfg: dict) -> dict:
    """Everything the page draws."""
    from .channel_tester import get_status, health_check_signature, running_words
    from .routes.recordings import read_saved_filters
    # Read before any row, as the Channel groups list does: a result landing in between costs one
    # extra refresh, never a page that vouches for a state it did not show.
    sig = health_check_signature()['sig']
    status, held, when = get_status(), running_words(), _When()
    line = {}
    for ahead, entry in enumerate(check_line.entries()):
        if entry.kind == CHECK_LINE_JOB:
            line[(entry.kind, entry.job_id)] = (entry, ahead)
        elif entry.kind == CHECK_LINE_GAME:
            line[(entry.kind, entry.event_id)] = (entry, ahead)
        else:
            log.warning('check line entry %d has an unknown kind %r', entry.id, entry.kind)
    jobs = _job_rows(cfg, status, line, held, when)
    rows = jobs + _game_rows(cfg, status, line, held, when, datetime.utcnow())
    rows.sort(key=lambda r: r.name.lower())
    sections = [{'kind': kind, 'label': label, 'icon': icon, 'tone': tone, 'rows': mine}
                for kind, label, _word, icon, tone in KINDS if (mine := [r for r in rows if r.kind == kind])]
    failing = [r for r in rows if r.failed]
    return {
        'sections': sections, 'total': len(rows), 'hc_sig': sig,
        'stats': {
            'jobs': len(jobs), 'games': len(rows) - len(jobs),
            'scheduled': sum(1 for r in rows if r.sched in SCHED_LIVE),
            'paused': sum(1 for r in rows if r.sched == SCHED_PAUSED),
            'unscheduled': sum(1 for r in rows if r.sched == SCHED_NONE),
            'channels': sum(r.n for r in rows),
            'failed': sum(r.failed for r in failing), 'failing': len(failing),
        },
        'boot': {
            'dims': {'kind': [[k, word] for k, _l, word, _i, _t in KINDS
                              if k != KIND_NONE or any(r.kind == k for r in rows)],
                     'sched': SCHEDULES, 'result': RESULTS, 'now': NOWS},
            'saved': {'key': SAVED_FILTERS_PREF, 'list': read_saved_filters(SAVED_FILTERS_PREF)},
        },
        'sched_live': ','.join(SCHED_LIVE), 'result_failed': RESULT_FAILED,
    }
