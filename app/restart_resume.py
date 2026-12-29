"""Work a stop of ChannelBin cut off, carried on by itself (dev/changelog/2459).

Whether ChannelBin was restarted on purpose or died, what was running carries on RESUME_DELAY
after it is back, which leaves time to cancel it. Two kinds of work are owed here:

- **A health check** goes on with the channels it had not tested. The run writes down what it set
  out to test as it starts (`OnDemandTestJob.run_state`, note_start()), so startup never infers
  it: what is left is that list less every stream this check tested since the run began. It
  waits in the health check line (app/check_line.py) as an entry with a `not_before`, which is
  what shows it and what its Cancel removes. A run the maintenance window started is owed only
  while that window is open.
- **An account sync, an EPG source's refresh and a lineup's refresh** are tried again whole, by
  the same one-shot retry job a deferred one uses (scheduler.retry_cut_off_refreshes()).

A run that itself brings ChannelBin down must not do so forever: a check whose resumes keep
being cut off within SHORT_RUN stops after MAX_SHORT_RUNS of them, with an alert, and a refresh
cut off MAX_CUT_OFF times in a row waits for its regular time.

Recordings, conversions, stream checks and account deletes have their own ways of carrying on.
"""
import json
import logging
from datetime import datetime, timedelta
from typing import List, NamedTuple, Optional

from . import db
from .database import (OD_JOB_STATUS_RUNNING, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED,
                       ChannelTest, CheckLineEntry, OnDemandTestJob)
from .db_utils import retry_on_locked
from .fmt_utils import counted
from .tz_utils import format_local

log = logging.getLogger(__name__)

RESUME_DELAY = timedelta(minutes=5)
#: A resumed check cut off again sooner than this counts towards MAX_SHORT_RUNS.
SHORT_RUN = timedelta(minutes=10)
MAX_SHORT_RUNS = 3
#: A sync or a refresh cut off this many times in a row is not tried early again.
MAX_CUT_OFF = 3


def parse_state(raw: Optional[str]) -> Optional[dict]:
    """A stored run_state, or None when there is none or it cannot be read."""
    if not raw:
        return None
    try:
        state = json.loads(raw)
        datetime.fromisoformat(state['started'])
        state['channel_ids'] = [int(c) for c in state['channel_ids']]
    except (ValueError, TypeError, KeyError):
        log.warning('A health check\'s stored run could not be read, so it is not carried on: %r', raw)
        return None
    return state


def note_start(job_id: int, ct_cfg: dict, channel_ids, whole: bool, asked_for=None,
               note: Optional[str] = None, resumed: Optional[dict] = None) -> None:
    """Write down what a run of a check set out to test, before its first test. `whole` is a run
    of the check's whole list; `resumed` is the state a resumed run carries on from, which
    keeps its start and its full list. Commits. finalize_on_demand_job_status() clears it."""
    from .check_window import occurrence_containing
    now = datetime.utcnow()

    @retry_on_locked()
    def _note_and_commit():
        job = db.session.get(OnDemandTestJob, job_id)
        if job is None:
            return
        # window_close() stops any run of a window check, however it was started, so a run that
        # begins inside the window ends with it.
        window = occurrence_containing(ct_cfg, now) if job.recur_use_window else None
        state = dict(resumed) if resumed else {
            'started': now.isoformat(), 'channel_ids': list(channel_ids), 'whole': bool(whole),
            'asked_for': sorted(asked_for or ()), 'note': note, 'short_runs': 0}
        state['window_end'] = window[1].isoformat() if window else None
        state['resumed_at'] = now.isoformat() if resumed else None
        job.run_state = json.dumps(state)
        db.session.commit()

    _note_and_commit()


def forget(job_id: int) -> None:
    """A person stopped the run: a restart before it has ended must not start it again. Commits."""
    @retry_on_locked()
    def _forget_and_commit():
        job = db.session.get(OnDemandTestJob, job_id)
        if job is not None and job.run_state is not None:
            job.run_state = None
            db.session.commit()

    _forget_and_commit()


def channels_left(job_id: int, state: dict) -> List[int]:
    """The channels of a run that it has not tested, in its order. A stream answered through any
    account's row of it is tested; a test the stop cut off measured nothing and is not."""
    from .duplicate_streams import stream_keys
    tested = [cid for (cid,) in db.session.query(ChannelTest.channel_id).filter(
        ChannelTest.job_id == job_id,
        ChannelTest.test_started_at >= datetime.fromisoformat(state['started']),
        ChannelTest.test_ended_at.isnot(None),
        ChannelTest.status.in_((TEST_STATUS_COMPLETED, TEST_STATUS_FAILED))).distinct()]
    keys = stream_keys([*state['channel_ids'], *tested])
    done = {keys[c] for c in tested if c in keys}
    # A channel deleted since has no key.
    return [c for c in state['channel_ids'] if c in keys and keys[c] not in done]


def window_over(state: dict, at: datetime) -> bool:
    end = state.get('window_end')
    return end is not None and at >= datetime.fromisoformat(end)


def _short_runs(job_id: int, state: dict) -> int:
    """How many resumes in a row, this one included, were cut off within SHORT_RUN. When the
    process died is not known, so the run is measured to the last test it began."""
    if not state.get('resumed_at'):
        return 0
    began = datetime.fromisoformat(state['resumed_at'])
    last = db.session.query(db.func.max(ChannelTest.test_started_at)).filter(
        ChannelTest.job_id == job_id, ChannelTest.test_started_at >= began).scalar()
    if last is not None and last - began >= SHORT_RUN:
        return 0
    return int(state.get('short_runs') or 0) + 1


def wait_again(job_id: int, state: dict, left: List[int], ct_cfg: dict) -> Optional[datetime]:
    """A recording holds back a check that was about to carry on: put it back in line for the
    first gap it fits in, and return that time, or None when there is no such gap or the
    maintenance window it belongs to has closed by then. Commits."""
    from . import check_line
    from .scheduler import health_check_slot
    when = health_check_slot(job_id, ct_cfg)
    if when is None:
        return None
    # Never at once: what held it back may be something the gap search does not count.
    when = max(when, datetime.utcnow() + RESUME_DELAY)
    if window_over(state, when):
        log.info('Health check %d is not carried on: its maintenance window closes before %s, the '
                 'first gap between recordings', job_id, when)
        return None

    @retry_on_locked()
    def _wait_and_commit():
        check_line.add_resume(job_id, state, left, when)
        db.session.commit()

    _wait_and_commit()
    return when


class CutOff(NamedTuple):
    """What startup did with one check it found RUNNING. `alert` is the sentence for the owner
    when the check will not be carried on and they should know."""
    job_id: int
    said: str
    alert: Optional[str] = None


def _settle(job, ct_cfg: dict, now: datetime) -> CutOff:
    """Decide one cut-off check and put it back to rest. Inside the caller's unit."""
    from . import check_line
    from .scheduler import finalize_on_demand_job_status
    name = f'Health check "{job.name}"'
    state = parse_state(job.run_state)
    left = channels_left(job.id, state) if state is not None else []
    done = state is not None and not left
    if done and state['whole']:
        job.last_run_note = state.get('note')
    finalize_on_demand_job_status(job, done, ct_cfg)
    if state is None:
        return CutOff(job.id, f'{name} was running when ChannelBin stopped, with nothing noted '
                              f'to carry on from. It is now {job.status}.')
    if done:
        return CutOff(job.id, f'{name} had tested its last channel when ChannelBin stopped.')
    when = now + RESUME_DELAY
    if window_over(state, when):
        return CutOff(job.id, f'{name} was cut off with {counted(len(left), "channel")} left. The '
                              'maintenance window closes before it could carry on, so it runs '
                              'again in its next window.')
    state['short_runs'] = _short_runs(job.id, state)
    if state['short_runs'] >= MAX_SHORT_RUNS:
        words = (f'ChannelBin stopped soon after carrying on with {name[0].lower()}{name[1:]}, '
                 f'{state["short_runs"]} times in a row, so it was not started again. '
                 f'It had {counted(len(left), "channel")} left to test.')
        return CutOff(job.id, words, alert=words)
    check_line.add_resume(job.id, state, left, when)
    return CutOff(job.id, f'{name} was cut off with {counted(len(left), "channel")} left. It '
                          f'carries on with them at {format_local(when)}.')


def recover_checks(ct_cfg: dict) -> List[int]:
    """Startup's pass over the checks a stop cut off: each goes back to rest and, where it is
    still owed, into the line. A check this process has already started is left alone. Every entry already waiting for its time gets the whole delay
    again. Returns the ids of the checks it settled. Commits."""
    from .channel_tester import _append_log, live_job_id
    now = datetime.utcnow()

    @retry_on_locked()
    def _settle_and_commit():
        for entry in CheckLineEntry.query.filter(CheckLineEntry.not_before.isnot(None)):
            entry.not_before = max(entry.not_before, now + RESUME_DELAY)
        running = OnDemandTestJob.query.filter_by(status=OD_JOB_STATUS_RUNNING).all()
        live = live_job_id()    # after the rows, so a check that started in between is seen
        found = [_settle(job, ct_cfg, now) for job in running if job.id != live]
        db.session.commit()
        return found

    settled = _settle_and_commit()
    for cut in settled:
        log.warning('%s', cut.said)
        _append_log('WARN', cut.said)
        if cut.alert is not None:
            from .alerts import create_alert
            create_alert('HEALTH_CHECK_NOT_RESUMED', title='A health check was not carried on',
                         body=f'{cut.alert} Run it again from its page.',
                         source=f'health-check:{cut.job_id}')
    return [cut.job_id for cut in settled]
