"""Health checks waiting for the tester (dev/changelog/1900).

The tester runs one thing at a time (channel_tester._state). A health check started while it is
busy - by a person who chose "Wait and run it after", by a schedule that fired at the wrong
moment, or by a manual start that lost the race for it - waits here instead of being refused or
dropped, and starts by itself when the tester is free: first in, first out.

The one writer of `check_line` (database.CheckLineEntry). What it keeps:
  - one entry per check (`job_id`) and one per game (`event_id`). Asking again merges into the
    waiting entry: a check's picked channels add up and its whole list wins over a part; a
    game's newest choices replace the waiting ones, since two sets of choices cannot be added.
  - what was asked, re-read when it starts. A waiting check starts like a scheduled run, not
    like a manual one: the recording guards apply, so one about to start a recording steps
    aside past it through the deferral every scheduled run already has.

`dispatch()` starts the first entry when the tester is free. It runs when any tester run ends
(channel_tester._end_run(), through scheduler.kick_check_line()), at startup, and a minute or
two after a game check that was refused only because the tester is wanted soon. An entry that
cannot start for good (its game is gone, its choices stopped being usable, nothing carries the
game any more) leaves the line with its reason on the tester's run log and in the app log.

A check a restart cut off waits here too (add_resume(), app/restart_resume.py): its entry has a
`not_before`, stands behind every entry that could start now, and carries on with the channels it
had left once that time comes.

Not OnDemandTestJob.status QUEUED, which means "no schedule" and is never a place in this line.
"""
import json
import logging
import threading
from datetime import datetime
from typing import List, Optional

from sqlalchemy.exc import IntegrityError

from . import db
from .database import (CHECK_LINE_GAME, CHECK_LINE_JOB, CheckLineEntry, OnDemandTestJob,
                       SportsEvent)
from .db_utils import retry_on_locked

log = logging.getLogger(__name__)

#: A `not_before` older than this was set by a process that is gone. Startup gives such an entry
#: its whole delay again (restart_resume.recover_checks()); until it has, the entry does not start.
_PROCESS_BEGAN = datetime.utcnow()

#: How long a game check refused only because the tester is wanted soon waits before the line
#: is asked again. The run that wanted it ends with a kick of its own; this covers one that
#: never starts (a recording cancelled before its check).
GAME_RETRY_SECONDS = 120

# What dispatch() did with one entry. Every branch names one.
STARTED = 'started'   # the tester took it
HELD = 'held'         # it stays first in line: the tester is busy, or wanted soon
DROPPED = 'dropped'   # it left the line for good, with its reason logged


def _request(entry: CheckLineEntry) -> dict:
    try:
        data = json.loads(entry.request or '{}')
    except ValueError:
        log.warning('check line entry %d has a request that is not JSON: %r', entry.id, entry.request)
        return {}
    return data if isinstance(data, dict) else {}


def entries() -> List[CheckLineEntry]:
    """Every waiting entry, first in line first: the ones that could start now in the order they
    joined, then the ones waiting for their time, soonest first."""
    now = datetime.utcnow()
    line = CheckLineEntry.query.order_by(CheckLineEntry.queued_at, CheckLineEntry.id).all()
    held = sorted((e for e in line if not _may_start(e, now)), key=lambda e: e.not_before)
    return [e for e in line if _may_start(e, now)] + held


def _may_start(entry: CheckLineEntry, now: datetime) -> bool:
    return entry.not_before is None or _PROCESS_BEGAN <= entry.not_before <= now


def anything_ready() -> bool:
    """Whether an entry waits only for the tester, and not for a time of its own."""
    now = datetime.utcnow()
    return any(_may_start(e, now) for e in entries())


def for_job(job_id: int) -> Optional[CheckLineEntry]:
    return CheckLineEntry.query.filter_by(job_id=job_id).first()


def for_event(event_id: int) -> Optional[CheckLineEntry]:
    return CheckLineEntry.query.filter_by(event_id=event_id).first()


def _merge_channels(old, new):
    """A check's channels when two requests to run it meet: None (its whole list) wins."""
    if old is None or new is None:
        return None
    return sorted(set(old) | set(new))


def _picked(request: dict) -> set:
    """The channels a person picked in a waiting request: tested whatever the check's profile
    skips, also once it is merged into a run of the whole list. What a cut-off run of the whole
    list had left was picked by nobody."""
    resume = request.get('resume')
    named = () if resume and resume['whole'] else request.get('channel_ids') or ()
    return {*named, *(request.get('asked_for') or ())}


def add_job(job_id: int, channel_ids=None, keep_schedule: bool = False, asked_for=None) -> int:
    """Put a check's run in line, or merge it into the run already waiting. `channel_ids` is a
    part of its list (Resume, Test selected), None for all of it. `keep_schedule` is a one-off
    check's "Run and keep it": when it starts, its schedule is kept rather than dropped, as the
    start route does; a merge keeps it when either request asked. `asked_for` is
    run_on_demand_test_job()'s. Commits. Returns the entry's id."""
    channels = sorted(set(channel_ids)) if channel_ids is not None else None
    asked = {'channel_ids': channels, 'keep_schedule': bool(keep_schedule), 'asked_for': sorted(asked_for or ())}

    @retry_on_locked()
    def _add_and_commit():
        entry = for_job(job_id)
        if entry is None:
            entry = CheckLineEntry(kind=CHECK_LINE_JOB, job_id=job_id, queued_at=datetime.utcnow(),
                                   request=json.dumps(asked))
            db.session.add(entry)
        else:
            old = _request(entry)
            entry.request = json.dumps({
                'channel_ids': _merge_channels(old.get('channel_ids'), channels),
                'keep_schedule': bool(old.get('keep_schedule')) or bool(keep_schedule),
                'asked_for': sorted(_picked(old) | _picked(asked)),
            })
            entry.not_before = None     # asked for now, so it no longer waits for a time
        db.session.commit()
        return entry.id

    try:
        entry_id = _add_and_commit()
    except IntegrityError:
        # Another request put this check in line between the read and the insert: merge into it.
        db.session.rollback()
        entry_id = _add_and_commit()
    _kick()
    return entry_id


def add_resume(job_id: int, state: dict, left: List[int], when: datetime) -> None:
    """Put a check a restart cut off in line, to carry on with `left` no earlier than `when`.
    `state` is its run_state (app/restart_resume.py). A run of it that was waiting already takes
    these channels in. restart_resume's; inside the caller's unit, does not commit."""
    asked = {'channel_ids': left, 'keep_schedule': True, 'resume': state,
             'asked_for': sorted(set(state.get('asked_for') or ()) & set(left))}
    entry = for_job(job_id)
    if entry is None:
        db.session.add(CheckLineEntry(kind=CHECK_LINE_JOB, job_id=job_id, queued_at=datetime.utcnow(),
                                      not_before=when, request=json.dumps(asked)))
        return
    old = _request(entry)
    entry.not_before = when
    if old.get('resume'):
        # An earlier run of it was already waiting to carry on, and this one was a part a person
        # started meanwhile. It stays that run, unless that would leave out a channel picked again.
        from .restart_resume import channels_left
        earlier = old['resume']
        both = {**earlier, 'channel_ids': list(dict.fromkeys([*earlier['channel_ids'], *left])),
                'asked_for': sorted(_picked(old) | _picked(asked))}
        still = channels_left(job_id, both)
        if set(left) <= set(still):
            entry.request = json.dumps({'channel_ids': still, 'keep_schedule': True, 'resume': both,
                                        'asked_for': sorted(set(both['asked_for']) & set(still))})
            return
    entry.request = json.dumps({
        'channel_ids': _merge_channels(old.get('channel_ids'), left),
        'keep_schedule': True,
        'asked_for': sorted(_picked(old) | _picked(asked)),
    })


def add_game(event_id: int, data: dict) -> int:
    """Put a game's check in line, or replace the choices of the one already waiting. `data` is
    the check route's body; only game_check.REQUEST_KEYS are kept. Commits. Returns the id."""
    from .game_check import REQUEST_KEYS
    request = json.dumps({k: data[k] for k in REQUEST_KEYS if k in data})

    @retry_on_locked()
    def _add_and_commit():
        entry = for_event(event_id)
        if entry is None:
            entry = CheckLineEntry(kind=CHECK_LINE_GAME, event_id=event_id, request=request,
                                   queued_at=datetime.utcnow())
            db.session.add(entry)
        else:
            entry.request = request
        db.session.commit()
        return entry.id

    try:
        entry_id = _add_and_commit()
    except IntegrityError:
        db.session.rollback()
        entry_id = _add_and_commit()
    _kick()
    return entry_id


def _kick() -> None:
    """Ask the line to start after an add. The run that held the tester may have ended between
    the caller finding it busy and this entry's commit, and that run's end found the line without
    it: nothing else would come back for it."""
    from .scheduler import kick_check_line
    try:
        kick_check_line()
    except RuntimeError:
        log.warning('Could not start the health check line after adding to it', exc_info=True)


def cancel(entry_id: int) -> bool:
    """A person's Cancel: take a waiting run out of the line. False when it was not waiting
    (it started, or was cancelled already). Commits."""
    @retry_on_locked()
    def _cancel_and_commit():
        entry = db.session.get(CheckLineEntry, entry_id)
        if entry is None:
            return False
        db.session.delete(entry)
        db.session.commit()
        return True

    return _cancel_and_commit()


def forget_job(job_id: int) -> None:
    """A check is being deleted: its waiting run goes with it. Inside the caller's unit; does not
    commit (channel_groups.teardown_test_job())."""
    CheckLineEntry.query.filter_by(job_id=job_id).delete(synchronize_session=False)


def forget_events(event_ids) -> None:
    """Games are being pruned or their league deleted: their waiting checks go with them, since a
    game's id can be handed to the next game stored. So does the stamp a finished check of one
    carries (ChannelTest.game_check_event_id): the tests stay, as plain checks of their
    channels, and the next game with that id does not start with them counted as its own
    (game_auto_check.progress()). Inside the caller's unit; does not commit."""
    from .database import ChannelTest
    ids = sorted({i for i in event_ids if i is not None})
    for start in range(0, len(ids), 900):
        CheckLineEntry.query.filter(CheckLineEntry.event_id.in_(ids[start:start + 900])).delete(
            synchronize_session=False)
        ChannelTest.query.filter(ChannelTest.game_check_event_id.in_(ids[start:start + 900])).update(
            {ChannelTest.game_check_event_id: None}, synchronize_session=False)


def covered_by_run(job_id: int) -> list:
    """A run of a check's whole list has the tester: a waiting run of the same check has nothing
    left to do. Returns the channels a person picked for it, which the run must test whatever
    its profile skips. Commits."""
    @retry_on_locked()
    def _drop_and_commit():
        entry = for_job(job_id)
        if entry is None:
            return []
        picked = sorted(_picked(_request(entry)))
        db.session.delete(entry)
        db.session.commit()
        log.info('Health check job %d started its whole list; its waiting run left the line', job_id)
        return picked

    return _drop_and_commit()


def _take(entry_id: int) -> bool:
    """Take an entry out of the line as it starts. False when it is gone already (cancelled
    between the read and now)."""
    @retry_on_locked()
    def _take_and_commit():
        entry = db.session.get(CheckLineEntry, entry_id)
        if entry is None:
            return False
        db.session.delete(entry)
        db.session.commit()
        return True

    return _take_and_commit()


def _put_back(kind: str, job_id, event_id, request: str, queued_at: datetime,
              not_before: Optional[datetime]) -> None:
    """Return an entry taken out to start, in its own place, when it did not start after all. A
    newer request for the same check or game put in line meanwhile stands instead."""
    @retry_on_locked()
    def _put_back_and_commit():
        if (job_id is not None and for_job(job_id) is not None) or \
                (event_id is not None and for_event(event_id) is not None):
            return
        db.session.add(CheckLineEntry(kind=kind, job_id=job_id, event_id=event_id, request=request,
                                      queued_at=queued_at, not_before=not_before))
        db.session.commit()

    try:
        _put_back_and_commit()
    except IntegrityError:
        db.session.rollback()


def _place(entry: CheckLineEntry) -> tuple:
    """What _put_back() needs to return an entry to its place, read before it is taken out."""
    return (entry.kind, entry.job_id, entry.event_id, entry.request, entry.queued_at, entry.not_before)


def _said_dropped(name: str, why: str) -> str:
    from .channel_tester import _append_log
    _append_log('WARN', f'{name} was waiting in line and could not start: {why}')
    log.warning('check line: %s left the line without starting - %s', name, why)
    return DROPPED


def _drop(entry: CheckLineEntry, name: str, why: str) -> str:
    _take(entry.id)
    return _said_dropped(name, why)


def _start_job(app, entry: CheckLineEntry) -> str:
    from . import channel_tester
    from .scheduler import cancel_on_demand_job_schedule
    job = db.session.get(OnDemandTestJob, entry.job_id)
    if job is None:
        # Its teardown takes the entry with it (forget_job()); this is the net behind one that missed.
        return _drop(entry, f'Health check job {entry.job_id}', 'the health check no longer exists.')
    name = f'Health check "{job.name}"'
    request = _request(entry)
    channel_ids, resume = request.get('channel_ids'), request.get('resume')
    if resume:
        from .restart_resume import channels_left, window_over
        if window_over(resume, datetime.utcnow()):
            return _drop(entry, name, 'the maintenance window it was running in has closed. It runs '
                                      'again in its next window.')
        # Asked again now: some of them may have been tested by hand while it waited.
        channel_ids = channels_left(job.id, resume)
        if not channel_ids:
            return _drop(entry, name, 'every channel it had left has been tested since.')
    kept = _place(entry)
    if channel_tester.claim_for_job(job.id) is not None:
        return HELD
    # Every give-back below is kick=False: this dispatch carries on itself, and a failed start
    # that kicked the line would try the same entry again at once, for as long as it fails.
    try:
        taken = _take(entry.id)
    except Exception:
        channel_tester._end_run(kick=False)
        raise
    if not taken:
        channel_tester._end_run(kick=False)
        return DROPPED
    try:
        if not job.recurring and not request.get('keep_schedule'):
            @retry_on_locked()
            def _drop_schedule_and_commit():
                j = db.session.get(OnDemandTestJob, entry.job_id)
                if j is not None:
                    cancel_on_demand_job_schedule(j)
                    db.session.commit()

            _drop_schedule_and_commit()
        channel_tester._append_log('INFO', f'{name} was waiting in line and is starting now')
        threading.Thread(
            target=channel_tester.run_on_demand_test_job,
            args=(app, job.id),
            kwargs={'channel_id_subset': channel_ids, 'claimed': True,
                    'asked_for': request.get('asked_for'), **({'resumed': resume} if resume else {})},
            daemon=True,
            name=f'od-line-job-{job.id}',
        ).start()
    except Exception as exc:
        # The tester is held from claim_for_job(); nothing may leave it held with no run behind
        # it, and the entry goes back to its place to start when the next run ends.
        log.exception('check line: %s could not start', name)
        channel_tester._end_run(kick=False)
        _put_back(*kept)
        channel_tester._append_log('WARN', f'{name} could not start ({exc}) and stays first in line')
        return HELD
    return STARTED


def _start_game(app, entry: CheckLineEntry) -> str:
    from . import channel_tester
    from .game_check import check_request
    from .scheduler import schedule_check_line_retry
    from .sports_data import event_game_name
    event = db.session.get(SportsEvent, entry.event_id)
    if event is None:
        return _drop(entry, f'The check of game {entry.event_id}', 'the game is no longer stored.')
    name = f'The check of {event_game_name(event)}'
    kwargs, why = check_request(event.id, _request(entry))
    if kwargs is None:
        return _drop(entry, name, why)
    # Out of the line before it starts: a refusal after the check claimed the tester ends that run,
    # which kicks the line, and a second dispatch must not find this same entry first.
    kept = _place(entry)
    if not _take(entry.id):
        return DROPPED
    try:
        refusal = channel_tester.start_game_check(app, event.id, manual=True, left_out=[], **kwargs)
    except Exception as exc:
        log.exception('check line: %s could not start', name)
        _put_back(*kept)
        channel_tester._append_log('WARN', f'{name} could not start ({exc}) and stays first in line')
        return HELD
    if refusal is None:
        channel_tester._append_log('INFO', f'{name} was waiting in line and has started')
        return STARTED
    if refusal.busy:
        _put_back(*kept)
        if not channel_tester.is_running():
            # Wanted soon, by a run that has not started yet: ask again shortly.
            schedule_check_line_retry(GAME_RETRY_SECONDS)
        return HELD
    return _said_dropped(name, refusal.words)


def dispatch(app) -> Optional[str]:
    """Start the first waiting entry if the tester is free; one that cannot start for good leaves
    the line and the next is tried. Returns what happened to the last entry it looked at, or None
    when there was nothing to do. Safe to call from any thread and as often as wanted: the tester
    is claimed under its own lock, so two dispatches can never start two runs."""
    from . import channel_tester
    from .database import CHECK_LINE_KINDS
    with app.app_context():
        outcome = None
        while True:
            if channel_tester.is_running():
                return outcome
            line = entries()
            if not line:
                return outcome
            entry = line[0]
            if not _may_start(entry, datetime.utcnow()):
                from .scheduler import schedule_check_line_resume
                schedule_check_line_resume(entry.not_before)
                return outcome
            if entry.kind == CHECK_LINE_JOB:
                outcome = _start_job(app, entry)
            elif entry.kind == CHECK_LINE_GAME:
                outcome = _start_game(app, entry)
            else:
                log.warning('check line entry %d has a kind none of %s: %r', entry.id, CHECK_LINE_KINDS,
                            entry.kind)
                outcome = _drop(entry, f'Waiting run {entry.id}', f'it is of a kind ChannelBin does '
                                                                  f'not know ({entry.kind}).')
            if outcome != DROPPED:
                return outcome
            db.session.expire_all()


def when_words(ahead: int, running: Optional[str]) -> str:
    """When a waiting run starts, as a sentence: what holds the tester (running_words()) and how
    many entries are ahead of it. The one spelling for every page that shows the line."""
    from .fmt_utils import counted, lower_first
    queue = f'{counted(ahead, "check")} ahead of it in line {"has" if ahead == 1 else "have"} run'
    if running and ahead:
        return f'It starts by itself when {lower_first(running)} finishes and {queue}.'
    if running:
        return f'It starts by itself when {lower_first(running)} finishes.'
    if ahead:
        return f'It starts by itself when {queue}.'
    return 'It starts in a moment.'


def starts_at(entry: CheckLineEntry) -> Optional[datetime]:
    """The time an entry waits for, or None when it waits only for the tester."""
    return None if _may_start(entry, datetime.utcnow()) else entry.not_before


def at_words(at: datetime) -> str:
    """The time a waiting run starts: the clock alone for later today, with its date otherwise."""
    from .tz_utils import format_local, to_local
    today = to_local(at).date() == to_local(datetime.utcnow()).date()
    return format_local(at, 'clock' if today else 'short_datetime')


def start_words(entry: CheckLineEntry, ahead: int, running: Optional[str]) -> str:
    """When this waiting run starts, as a sentence: at its own time, or when_words()."""
    from .fmt_utils import lower_first
    at = starts_at(entry)
    if at is None:
        return when_words(ahead, running)
    later = f', or when {lower_first(running)} finishes if that is later' if running else ''
    return f'It starts by itself at {at_words(at)}{later}.'


def what_words(entry: CheckLineEntry) -> Optional[str]:
    """What a waiting run tests when it is a part of its check ("a test of 3 channels"), or None
    for the whole check."""
    from .fmt_utils import counted
    request = _request(entry)
    picked = request.get('channel_ids')
    if request.get('resume'):
        return f'the {counted(len(picked), "channel")} it had left when ChannelBin stopped'
    return f'a test of {counted(len(picked), "channel")}' if isinstance(picked, list) else None


def cancel_url(entry_id: int) -> str:
    return f'/api/check-line/{entry_id}/cancel'


def page_view(entry: Optional[CheckLineEntry]) -> Optional[dict]:
    """What a check's own page says about its waiting run (the check_waiting macro), or None when
    it has none. One read of the line and one in-memory read; a page calls it once."""
    if entry is None:
        return None
    from .channel_tester import running_words
    ahead = next((n for n, e in enumerate(entries()) if e.id == entry.id), 0)
    return {
        'id': entry.id,
        'queued_at': entry.queued_at,
        'what': what_words(entry),
        'when': start_words(entry, ahead, running_words()),
        'cancel_url': cancel_url(entry.id),
    }
