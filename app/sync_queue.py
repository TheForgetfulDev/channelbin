"""Syncing several accounts from one click: one at a time, with a pause between them.

A sync never overlaps another (app/admission.py), so "sync these three" cannot be three
requests: the second is refused while the first runs. The Readiness check's button was exactly
that, and it synced one account and reported an error (dev/docs/BUGS.md 2026-11-05).

**The queue is one one-shot job, re-armed for each account, holding the remaining accounts in
its kwargs.** That puts the work in the persistent jobstore, so it outlives the page that
started it and a service restart, /jobs shows it, and stopping it is removing the job. What is
only true while a step is running lives in `_state`, and is gone after a restart with nothing
lost: the next step sets it again.

**It yields where a scheduled sync yields, because nobody is watching it.** Before each account
it re-asks about recordings and health checks, and admission decides about other syncs. Blocked,
it says why and looks again a minute later rather than giving up. Starting it with `override`
is the user's "Sync anyway": recordings and health checks stop holding it back, another sync
still does, since overlapping those is the one thing this exists to prevent.

A failed account does not stop the rest. Its own sync history, its alert and the Readiness
check name the failure; this only logs it.

**One account can be put in line behind whatever is running** (`add()`, the "Run when it's
done" button of the dialog a refused Sync now shows, dev/changelog/2243), and taken out again
(`remove()`). While a step runs, the armed job holds every account still owed, the one syncing
included, and is the one record of the line: `add()`, `remove()` and the step's own re-arm
each read it and write it under `_edit`, so none of them works from a list that another has
since changed.
"""
import logging
import threading
from datetime import datetime, timedelta

from . import admission
from .fmt_utils import join_labels

log = logging.getLogger(__name__)

JOB_ID = 'account_sync_queue'

# Between one account finishing and the next starting. Accounts often share a provider
# backend, and each sync is a full playlist and guide download from it. It runs from the end of
# the sync's search index rebuild, which is the tail of _do_sync, so no account starts on top
# of the previous one's rebuild however long that takes. It stays longer than the delay on the
# auto-record rule check a guide import asks for, which yields to a sync and asks again after
# that same delay: a shorter pause would refuse the check all the way down the queue.
PAUSE_SECONDS = 60
# How soon to look again when something is holding the queue back.
WAIT_SECONDS = 60
# How soon a line made of one account put in behind what is running first looks.
START_SECONDS = 2
# Armed while an account syncs, so the rest survive the process dying mid-sync. A normal step
# replaces it when the sync ends; it only ever fires after a crash or a forced restart.
RESUME_AFTER_SECONDS = 3600

_lock = threading.Lock()
_state = {}
# Held across a read-then-write of the armed job. Never held while an account syncs.
_edit = threading.Lock()


def _set_state(**fields):
    with _lock:
        _state.update(fields)


def reset_for_tests() -> None:
    with _lock:
        _state.clear()


def _arm(pending, total, queued_at, override, delay_seconds, added=None):
    """Store the line. `added` is {account id: when it joined} for an account put in line
    after the queue's own start, whose "has it synced since" is asked from then."""
    from .scheduler import _add_job
    added = {i: at for i, at in (added or {}).items() if i in pending}
    _add_job(
        func=run_step,
        trigger='date',
        run_date=datetime.utcnow() + timedelta(seconds=delay_seconds),
        id=JOB_ID,
        replace_existing=True,
        kwargs={'pending': list(pending), 'total': total, 'queued_at': queued_at,
                'override': override, 'added': added},
    )
    # `line` is what a page's poll reads to see the line change, with no jobstore read
    # (signature()). `armed` is the same record in memory, for _stored() to fall back on.
    _set_state(line=tuple(pending),
               armed={'pending': list(pending), 'total': total, 'queued_at': queued_at,
                      'override': override, 'added': added})


def _disarm():
    """Take the line out of the store and out of memory. Under `_edit`."""
    from .scheduler import remove_job_if_exists
    remove_job_if_exists(JOB_ID)
    with _lock:
        _state.pop('armed', None)
        _state.pop('line', None)


def _stored():
    """The line as it stands: the armed job's kwargs, or None when there is no line.

    The store is asked first. The job armed while an account syncs fires after
    RESUME_AFTER_SECONDS; if that sync is still running, the scheduler will not start a
    second instance and drops the one-shot, so a sync longer than that would leave nothing
    in the store. What this process last armed is kept in memory for that case, read only
    while a step is running (`stepping`): between steps the store alone says whether there
    is a line, so a job removed from the Jobs page is gone."""
    from .scheduler import get_scheduler
    scheduler = get_scheduler()
    job = scheduler.get_job(JOB_ID) if scheduler is not None and scheduler.running else None
    if job is not None:
        return dict(job.kwargs)
    with _lock:
        armed = _state.get('armed') if _state.get('stepping') else None
    return dict(armed) if armed else None


def signature() -> str:
    """Changes when the line or the account syncing changes. Memory only: it is asked on
    every poll of every open page (accounts.sync_signature())."""
    with _lock:
        return f"{_state.get('current') or ''}:{','.join(map(str, _state.get('line') or ()))}"


def status() -> dict | None:
    """Where the queue stands, or None when there is none. One jobstore read, nothing else."""
    kwargs = _stored()
    with _lock:
        state = dict(_state)
    current = state.get('current')
    if kwargs is None and current is None:
        return None
    kwargs = kwargs or {}
    # The armed job holds the account syncing now too, so a crash mid-sync still owes it.
    pending = [i for i in (kwargs.get('pending') or []) if i != current]
    total = kwargs.get('total') or state.get('total') or len(pending)
    return {
        'current': current,
        'pending': pending,
        'total': total,
        'done': max(0, total - len(pending) - (1 if current is not None else 0)),
        'waiting': state.get('waiting'),
    }


def describe(queue: dict, name_of, show_waiting: bool = True) -> str:
    """`status()` as a sentence. `name_of(account_id)` names an account, and `show_waiting=False`
    leaves out the waiting reason, which can name a recording."""
    sentence = f"Syncing accounts one at a time, {queue['done']} of {queue['total']} done"
    if queue['current'] is not None:
        sentence += f", now {name_of(queue['current'])}"
    elif queue['waiting'] and show_waiting:
        sentence += f". Waiting: {queue['waiting'].rstrip('.')}"
    elif queue['waiting']:
        sentence += '. Waiting for other work to finish'
    if queue['pending']:
        sentence += f". Still to go: {join_labels(name_of(i) for i in queue['pending'])}"
    return sentence


def start(account_ids, *, override: bool = False):
    """Queue these accounts, in this order. Returns (started, message)."""
    from .fmt_utils import counted
    from .scheduler import scheduler_is_live
    if not scheduler_is_live():
        return False, ('The scheduler is not running, so the accounts cannot be queued. '
                       'The Readiness check says why.')
    if status() is not None:
        return False, 'Accounts are already syncing one at a time. Stop that first.'
    with _lock:
        _state.clear()
    _arm(account_ids, len(account_ids), datetime.utcnow(), override, 0)
    log.info('Sync queue: %d account(s) queued: %s%s', len(account_ids), account_ids,
             ' (overriding recordings and health checks)' if override else '')
    return True, (f'Syncing {counted(len(account_ids), "account")}, one at a time. '
                  'This keeps going if you leave this page.')


def queued_words(account_id: int, queue, name_of) -> str | None:
    """What an account's row says while it waits in line: "Queued to sync after Two", or
    None when it is not waiting. `queue` is status()'s answer."""
    if queue is None or account_id not in queue['pending']:
        return None
    ahead = queue['pending'][:queue['pending'].index(account_id)]
    before = ([queue['current']] if queue['current'] is not None else []) + ahead
    if before:
        return f'Queued to sync after {join_labels(name_of(i) for i in before)}'
    if queue['waiting']:
        return f"Queued to sync. Waiting: {queue['waiting'].rstrip('.')}"
    return 'Queued to sync next'


def add(account_id: int, name: str):
    """Put one account in line: behind the queue when one runs, else as a queue of its own,
    which waits for whatever is running (another sync, a recording, a health check) and
    looks again every WAIT_SECONDS. An account already in line stays one entry. Returns
    (queued, message)."""
    from .scheduler import scheduler_is_live
    if not scheduler_is_live():
        return False, ('The scheduler is not running, so the sync cannot be queued. '
                       'The Readiness check says why.')
    with _edit:
        stored = _stored()
        with _lock:
            current = _state.get('current')
        if stored is None and current is None:
            with _lock:
                _state.clear()
            # Not 0: a step that has just settled may still be returning, and the scheduler
            # drops a one-shot that fires while the job's last run is counted as running.
            _arm([account_id], 1, datetime.utcnow(), False, START_SECONDS)
            log.info('Sync queue: account %d queued behind what is running', account_id)
            return True, (f'"{name}" is queued. Its sync starts within a minute of what is '
                          'running now finishing, and keeps waiting if you leave this page.')
        if current == account_id:
            return True, f'"{name}" is syncing now.'
        pending = list(stored['pending']) if stored else []
        if account_id in pending:
            return True, f'"{name}" is already queued to sync.'
        total = (stored['total'] if stored else 1) + 1
        added = dict((stored or {}).get('added') or {})
        added[account_id] = datetime.utcnow()
        # No line while an account syncs means the rest were stopped. This is a new ask,
        # so the stop no longer ends the queue when that sync does.
        with _lock:
            _state.pop('stopped', None)
        _arm(pending + [account_id], total,
             stored['queued_at'] if stored else datetime.utcnow(),
             stored['override'] if stored else False,
             _seconds_until_fire() if stored else RESUME_AFTER_SECONDS, added)
    log.info('Sync queue: account %d added to the line', account_id)
    return True, (f'"{name}" is queued. It syncs after the accounts ahead of it, and keeps '
                  'waiting if you leave this page.')


def _seconds_until_fire() -> float:
    """How long until the armed job fires, so storing it again with another line keeps
    its time."""
    from .scheduler import get_scheduler, to_naive_utc
    job = get_scheduler().get_job(JOB_ID)
    if job is None or job.next_run_time is None:
        return 0
    return max(0.0, (to_naive_utc(job.next_run_time) - datetime.utcnow()).total_seconds())


def remove(account_id: int, name: str):
    """Take one waiting account out of the line. Returns (removed, message). The account
    syncing now is not waiting: its sync has its own Cancel."""
    with _edit:
        stored = _stored()
        with _lock:
            current = _state.get('current')
        if current == account_id:
            return False, f'"{name}" is syncing now. Cancel sync on its page stops it.'
        if stored is None or account_id not in stored['pending']:
            return False, f'"{name}" is not queued to sync.'
        pending = [i for i in stored['pending'] if i != account_id]
        if pending:
            _arm(pending, max(1, stored['total'] - 1), stored['queued_at'], stored['override'],
                 _seconds_until_fire(), stored.get('added'))
        else:
            _disarm()
            with _lock:
                if _state.get('current') is None:
                    _state.clear()
    log.info('Sync queue: account %d taken out of the line by the user', account_id)
    return True, f'"{name}" is no longer queued. It stays on its normal schedule.'


def stop() -> str:
    """Drop the accounts still waiting. One already syncing finishes: a sync stops only
    between its phases, and stopping it has its own control on the account page."""
    with _edit:
        _disarm()
        with _lock:
            running = _state.get('current') is not None
            if running:
                _state['stopped'] = True
            else:
                _state.clear()
    log.info('Sync queue: stopped by the user')
    return ('Stopped. The account syncing now finishes, and the rest stay on their normal '
            'schedule.' if running else
            'Stopped. The remaining accounts stay on their normal schedule.')


def _finish(total):
    log.info('Sync queue: finished, %d account(s)', total)
    with _lock:
        _state.clear()


def _next_due(pending, queued_at, added=None):
    """Drop what no longer needs doing from the front of `pending`, and return that account
    with its id, or (None, None): a deleted account, or one a scheduled sync already caught
    up after it was queued."""
    from . import db
    from .database import Account
    added = added or {}
    while pending:
        account = db.session.get(Account, pending[0])
        since = added.get(pending[0], queued_at)
        if account is None:
            log.info('Sync queue: account %d no longer exists, skipping it', pending[0])
        elif account.last_sync_at is not None and account.last_sync_at >= since:
            log.info('Sync queue: account %d has synced since it was queued, skipping it',
                     pending[0])
        else:
            return pending[0], account
        pending.pop(0)
    return None, None


def _settle(gone, delay_seconds, waiting=None):
    """A step's last act: store the line as it stands now, less the accounts in `gone`, to
    fire after `delay_seconds`, or end the queue when nothing is left or it was stopped.
    The armed job is read here, under `_edit`, and never carried through the step: an
    account put in line or taken out while the step ran is in it."""
    with _edit:
        stored = _stored()
        with _lock:
            stopped = _state.get('stopped', False)
            _state['current'] = None
            _state.pop('stepping', None)
        line = [i for i in (stored['pending'] if stored else []) if i not in gone]
        if stopped or not line:
            _disarm()
            _finish(stored['total'] if stored else 0)
            return
        if waiting:
            log.info('Sync queue: holding %d account(s) - %s', len(line), waiting)
        _set_state(waiting=waiting[0].upper() + waiting[1:] if waiting else None,
                   total=stored['total'])
        _arm(line, stored['total'], stored['queued_at'], stored['override'], delay_seconds,
             stored.get('added'))


def run_step(pending, total, queued_at, override=False, added=None):
    """One account. The scheduler job's body: re-arms itself until the line is empty."""
    from . import scheduler
    from .accounts import manual_sync_restarts_schedule, run_manual_sync, sync_conflicts
    from .config import load_config

    app = scheduler._app
    pending = list(pending)
    added = dict(added or {})
    with _edit:
        # A date job leaves the store the moment it fires. An account put in line between
        # that and here started a line of its own: take it in. Then store the whole line,
        # so everything a step still owes is on record while it runs and survives the
        # process dying mid-sync.
        other = _stored()
        with _lock:
            _state['stepping'] = True
        if other is not None:
            fresh = [i for i in other['pending'] if i not in pending]
            pending += fresh
            total += len(fresh)
            added.update(other.get('added') or {})
        was = list(pending)
        with app.app_context():
            account_id, account = _next_due(pending, queued_at, added)
            if account_id is not None:
                name = account.name
                restart_schedule = (account.sync_enabled
                                    and manual_sync_restarts_schedule(load_config()))
                conflicts = [] if override else sync_conflicts(account_id, other_syncs=False)
        if account_id is None:
            _disarm()
            _finish(total)
            return
        _arm(pending, total, queued_at, override, RESUME_AFTER_SECONDS, added)
        if not conflicts:
            # Inside the lock, with the line stored: from here remove() answers "syncing
            # now" for this account, never "taken out" for a sync about to start.
            _set_state(current=account_id, total=total, waiting=None)
    skipped = [i for i in was if i not in pending]
    if conflicts:
        _settle(skipped, WAIT_SECONDS, conflicts[0])
        return

    log.info('Sync queue: syncing "%s" (%d of %d)', name, total - len(pending) + 1, total)
    outcome = None
    try:
        outcome = run_manual_sync(
            app, account_id, restart_schedule=restart_schedule, force_admission=False,
            admission_ignoring=(admission.KIND_TESTER,) if override else ())
    except Exception as exc:
        # The rest of the queue is still wanted, exactly as _account_sync_job carries on.
        log.error('Sync queue: sync of account %d failed: %s', account_id, exc)

    if isinstance(outcome, admission.Refusal):
        _settle(skipped, WAIT_SECONDS, outcome.reason)
    else:
        _settle(skipped + [account_id], PAUSE_SECONDS)
