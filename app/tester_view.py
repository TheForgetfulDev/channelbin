"""A running check in words: a line per IPTV account, for every page that shows one.

channel_tester.get_status() says what each account of a run is doing; this turns it into what a
person reads, once, so a check's own page, Home and a channel collection's page agree
(dev/changelog/2436, mockup 116). A check on one account has no lines (`live` is None): its
pages show the one channel, as they always have.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from .fmt_utils import counted, iso_or_none
from .test_workers import (STATE_DONE, STATE_IDLE, STATE_RESTING, STATE_TESTING,
                           STATE_WAITING)

log = logging.getLogger(__name__)

#: What an account's line is about, for the page's own drawing.
LINE_TESTING = 'testing'      # a channel is on it: name, URL, time, data, drops
LINE_RESTING = 'resting'      # `rest_ends_at` counts down
LINE_CANNOT = 'cannot'        # it can take no test, and `sub` says why
LINE_OTHER = 'other'          # starting, waiting its turn, or done


#: How an account's last test went, as its line says it: (words, text class), keyed by
#: routes/channel_tests.py::_test_status_label's labels.
_LAST_WORDS = {
    'PASS': ('Passed', 'text-success'),
    'WARN': ('Passed with a warning', 'text-warning'),
    'FAIL': ('Failed', 'text-danger'),
    'CANCELLED': ('Cut off', 'text-muted'),
}


def with_live(status: dict) -> dict:
    """channel_tester.get_status()'s answer plus 'live' (live_run()): what a check's page
    draws from, at its first render and at every poll."""
    return {**status, 'live': live_run(status)}


def live_run(status: dict) -> Optional[dict]:
    """The lines of a run on several accounts: {'on', 'heading', 'summary', 'lines'}, or None when no
    run is on, or it is on one account. One query, for the accounts' colors."""
    accounts = status.get('accounts') or []
    if not status.get('is_running') or len(accounts) < 2:
        return None
    colors = _colors([a['account_id'] for a in accounts])
    tests = {t['account_id']: t for t in status.get('tests') or []}
    lines = [_line(a, tests.get(a['account_id']), colors.get(a['account_id']) or '')
             for a in accounts]
    able = sum(1 for line in lines if line['kind'] != LINE_CANNOT)
    of = f'{able} of {counted(len(lines), "account")}' if able < len(lines) else counted(able, 'account')
    return {
        'on': of,
        'heading': f'Testing on {of}',
        'summary': f'Testing on {of}. {status["completed_channels"]} of '
                   f'{counted(status["total_channels"], "channel")} done.',
        'lines': lines,
    }


def _colors(account_ids) -> dict:
    from . import db
    from .database import Account
    return dict(db.session.query(Account.id, Account.color).filter(Account.id.in_(account_ids)))


def _line(account: dict, test: Optional[dict], color: str) -> dict:
    """One account's line. `title` and `sub` are its two rows of text on the check's page and
    `short` its one on Home; a resting line's title is the page's to count down
    (util.js::checkLineTitle()) from `rest_ends_at`."""
    line = {
        'account_id': account['account_id'], 'name': account['account_name'], 'color': color,
        'kind': LINE_OTHER, 'title': '', 'sub': '', 'short': '', 'result': '', 'result_cls': '',
        'channel_id': None, 'started_at': None, 'live_bytes': None, 'drop_count': None,
        'screenshot_url': None, 'rest_ends_at': None,
    }
    state, last = account['state'], account.get('last_test')
    # An account that cannot test still has its test listed for the moment it takes to be
    # refused, before it has started: that is not a channel being tested.
    if test is not None and (test['started_at'] or not account['cannot']):
        line.update(kind=LINE_TESTING, title=test['channel_name'], sub=test['channel_url'] or '',
                    short=test['channel_name'], channel_id=test['channel_id'],
                    started_at=test['started_at'], live_bytes=test['live_bytes'],
                    drop_count=test['drop_count'], screenshot_url=test['screenshot_url'])
        return line
    if account['cannot']:
        why = account['cannot']
        line.update(kind=LINE_CANNOT, title='Not testing', sub=why,
                    short=f'Not testing: {why[0].lower()}{why[1:]}')
        return line
    if state == STATE_DONE:
        line.update(title='Done', sub='This check needs nothing more from this account', short='Done')
        return line
    if state == STATE_RESTING:
        ends = datetime.fromisoformat(account['rest_started_at']) + timedelta(seconds=account['rest_seconds'])
        line.update(kind=LINE_RESTING, title='Resting', short='Resting',
                    rest_ends_at=iso_or_none(ends))
    elif state == STATE_WAITING:
        line.update(title='Waiting', short='Waiting', sub=account['why'])
    elif state in (STATE_TESTING, STATE_IDLE):
        # Its test is about to be listed, or has just ended and is being settled.
        words = 'Finishing a test' if last else 'Starting'
        line.update(title=words, short=words)
    else:
        log.warning('Unknown account state %r in a running check', state)
        line.update(title=str(state), short=str(state))
    if last is not None:
        # How its last test went, and its picture, until the next one starts.
        if not line['sub']:
            line['sub'] = last['channel_name']
            line['result'], line['result_cls'] = _LAST_WORDS.get(last['result'], ('', ''))
        line['screenshot_url'] = last['screenshot_url']
    return line
