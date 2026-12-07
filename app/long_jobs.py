"""A person's request that may run long: answered within a second, or handed back as a job.

Some things a person asks for run for tens of seconds or minutes on a large database - deleting
thousands of missing channels, deleting or reordering an EPG source, saving a hide rule - and
the page used to sit unchanged until the answer came, so nobody could tell whether the click
had landed (dev/changelog/1943). A view decorated with `long_job()` runs its own body on a
thread of its own, with a copy of the request, and waits up to `LONG_JOB_WAIT_SECONDS`. A body
that finishes in time is answered exactly as before. One that does not is answered `202` with a
job the page polls at `GET /api/long-jobs/<id>` (`routes/long_jobs.py`); `static/js/util.js`'s
`jsonFetch` follows it by itself and resolves to the body the view would have returned, so a
caller needs no second code path. The body says how far it has got with `report()`.

The job is the view's own body, so it keeps every refusal and envelope it already had. The one
gate this module adds is the admission ticket a view names (`kind=`), taken around the body so
a refused change answers at once and never runs. It also gives a job the one thing a request
had for free - the duplicate fold's owed score replays, which the app runs after a request
(`app/__init__.py`) and a job runs at its own end.

Jobs live in memory only, like admission's registry: a restart forgets a running one, and its
poll then answers 404 in words. The work a job does commits as it goes, so what a restart
interrupts is whatever its own design says an interrupted run leaves.

`app.config['LONG_JOBS_INLINE']` runs the body in the request thread instead - the test seam
(`tests/support/app.py`), so a route test reads the answer it always read.
"""
from __future__ import annotations

import functools
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field

from flask import copy_current_request_context, current_app, jsonify, request
from werkzeug.exceptions import HTTPException

log = logging.getLogger(__name__)

#: How long the request waits for its own body before handing back a job. Long enough that a
#: small change answers as it always did, short enough that a slow one shows it is working.
LONG_JOB_WAIT_SECONDS = 1.0

#: How long a finished job's answer stays readable, for a page that polls late.
KEEP_FINISHED_SECONDS = 15 * 60

_lock = threading.Lock()
_jobs: dict = {}
_current = threading.local()


@dataclass
class Job:
    id: str
    label: str
    started: float = field(default_factory=time.time)
    done: int | None = None
    total: int | None = None
    text: str = ''
    finished: float | None = None
    status: int | None = None
    body: dict | None = None

    def view(self) -> dict:
        out = {'id': self.id, 'label': self.label, 'done': self.done, 'total': self.total,
               'text': self.text, 'seconds': round((self.finished or time.time()) - self.started)}
        if self.finished is not None:
            out['result'] = {'status': self.status, 'body': self.body}
        return out


def report(done: int | None = None, total: int | None = None, text: str | None = None) -> None:
    """Say how far the running job has got. With `text`, a new step starts: its words, and its
    count (or none). Without, the count of the step under way moves. A no-op outside a job (a
    body run inline, or a sync calling the same code), so a caller never asks which it is in."""
    job = getattr(_current, 'job', None)
    if job is None:
        return
    with _lock:
        if text is not None:
            job.text, job.done, job.total = text, done, total
            return
        if done is not None:
            job.done = done
        if total is not None:
            job.total = total


def get(job_id: str) -> Job | None:
    with _lock:
        _prune_locked()
        return _jobs.get(job_id)


def _prune_locked() -> None:
    cutoff = time.time() - KEEP_FINISHED_SECONDS
    for job_id in [i for i, j in _jobs.items() if j.finished is not None and j.finished < cutoff]:
        del _jobs[job_id]


def _answer(rv) -> tuple[int, dict]:
    resp = current_app.make_response(rv)
    body = resp.get_json(silent=True)
    if body is None:
        body = {'error': 'The answer was not JSON.'} if resp.status_code >= 400 else {'success': True}
    return resp.status_code, body


def _settle_owed_rescores() -> None:
    from .health_recompute import settle_owed_after_request
    settle_owed_after_request(log)


def long_job(label: str, kind: str | None = None):
    """Decorate a JSON view whose body may run long. `label` names it on the page ("Deleting
    missing channels"); the body may refine the words through `report(text=...)`.

    `kind` is the admission kind the body runs under (app/admission.py), taken before the body
    and released after it on every path; a refusal answers 409 naming what it waits behind,
    and the body never runs."""
    def decorate(view):
        @functools.wraps(view)
        def admitted(*args, **kwargs):
            if kind is None:
                return view(*args, **kwargs)
            from . import admission
            ticket = admission.try_start(kind, label[:1].lower() + label[1:])
            if not ticket.granted:
                return jsonify({'error': f'{ticket.reason[0].upper()}{ticket.reason[1:]}, so '
                                         'nothing was changed. Try again once it has '
                                         'finished.'}), 409
            try:
                return view(*args, **kwargs)
            finally:
                admission.release(ticket)

        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            app = current_app._get_current_object()
            if app.config.get('LONG_JOBS_INLINE'):
                return admitted(*args, **kwargs)
            # The body is read before the request is answered: once a 202 has gone back the
            # server may close the input stream the job would otherwise read it from.
            request.get_data(cache=True)
            job = Job(id=secrets.token_urlsafe(12), label=label)
            finished = threading.Event()

            @copy_current_request_context
            def run():
                _current.job = job
                # Whatever happens below, the job finishes: a poll that never ends is the
                # frozen page this exists to prevent.
                status, body = 500, {'error': f'{label} stopped with an error. The log has the '
                                              'details.'}
                try:
                    try:
                        status, body = _answer(admitted(*args, **kwargs))
                    except HTTPException as exc:
                        status, body = exc.code or 500, {'error': exc.description}
                    except Exception as exc:  # noqa: BLE001 - the page is told, the log has it
                        from . import db
                        db.session.rollback()
                        log.exception('%s stopped with an error', label)
                        status, body = 500, {'error': f'{label} stopped with an error '
                                                      f'({type(exc).__name__}). The log has '
                                                      'the details.'}
                    _settle_owed_rescores()
                finally:
                    _current.job = None
                    with _lock:
                        job.status, job.body, job.finished = status, body, time.time()
                    finished.set()

            with _lock:
                _prune_locked()
                _jobs[job.id] = job
            threading.Thread(target=run, daemon=True, name=f'long-job-{job.id}').start()
            wait = app.config.get('LONG_JOB_WAIT_SECONDS', LONG_JOB_WAIT_SECONDS)
            if finished.wait(wait):
                with _lock:
                    _jobs.pop(job.id, None)
                return jsonify(job.body), job.status
            with _lock:
                view_now = job.view()
            return jsonify({'success': True, 'running': True, 'job': view_now}), 202
        return wrapper
    return decorate
