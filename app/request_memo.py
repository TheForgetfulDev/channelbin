"""One answer per web request for a read that many rows of one page ask for.

A page that formats 1,500 rows asks "which timezone" 1,500 times. The answer cannot change
inside one request, so the first ask reads it and the rest are a dictionary lookup
(dev/changelog/2097: the Channel groups list read config.yaml's settings 2,146 times a load).

Only inside a request. A background thread, a scheduler job and a script each get a fresh
read every time, because nothing bounds how long they run and a settings change must reach
them. A long job (app/long_jobs.py) runs its body under the request that started it, so it
keeps that request's answers for as long as it runs. A value kept here must be one a caller cannot mutate (a string, a number, a ZoneInfo):
every asker of one request is handed the same object.

A write that changes an answer inside the request calls forget(), so the response that
follows a save is drawn from the saved value.
"""
from flask import has_request_context, request

# Kept on the request's own WSGI environ, not on flask.g: g belongs to the app context, and
# an app context can outlive a request (a test pushes one and makes many requests inside it).
_KEY = 'channelbin.request_memo'


def once(key, read):
    """`read()`, called at most once per request for `key`; called every time outside one."""
    if not has_request_context():
        return read()
    kept = request.environ.setdefault(_KEY, {})
    if key not in kept:
        kept[key] = read()
    return kept[key]


def forget():
    """Drop every answer kept for this request. A no-op outside one."""
    if has_request_context():
        request.environ.pop(_KEY, None)
