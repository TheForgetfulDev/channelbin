"""What one attempt to read a stream found, and whose fact that is.

One classifier for a health test, a recording's segment and an IPTV output play
(dev/docs/DESIGN-provider-streams.md section 4, dev/changelog/1883). `classify()` names a
test's outcome from the tester's raw signals, `failure_outcome()` names a failed read from
ffmpeg's stderr alone, and `scope_of()` says whether the outcome is a fact about the provider's
stream (the same on every account that carries it), about the one account, login or host it
was read through, or a failure that could be either. A second classifier is the defect: the
recorder, the tester and the relay each used to act on a refusal or a failed lookup and then
score the channel as if its feed had died.

The outcome names began in app/stream_check.py (dev/changelog/1665), which reads the same ones
to judge an account. Pure: nothing here reads the database or the config.
"""
from __future__ import annotations

import re
from typing import NamedTuple, Optional

from .account_links import is_credential_refusal, is_resolution_failure
from .database import SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED, TEST_STATUS_CANCELLED, TEST_STATUS_FAILED

OUT_NOT_RUN = 'not_run'             # the test never ran (no free seat, channel gone)
OUT_INTERRUPTED = 'interrupted'     # a recording took the seat, or Stop was pressed
OUT_OFFLINE = 'offline_clip'        # the provider served its "channel offline" clip
OUT_PLAYED = 'played'
OUT_REFUSED = 'refused'             # 401/403: the login was refused
OUT_NO_HOST = 'no_such_host'        # the stream server's name does not resolve
OUT_UNREACHABLE = 'unreachable'     # nothing answers at the stream server's address
OUT_NOT_FOUND = 'not_found'         # 404/410 for this stream
OUT_HTTP_ERROR = 'http_error'       # another HTTP error
OUT_NO_ANSWER = 'no_answer'         # connected or tried to, and nothing came back in time
OUT_NO_DATA = 'no_data'             # it ended without a picture, for no reason it named
OUTCOMES = (OUT_NOT_RUN, OUT_INTERRUPTED, OUT_OFFLINE, OUT_PLAYED, OUT_REFUSED, OUT_NO_HOST,
            OUT_UNREACHABLE, OUT_NOT_FOUND, OUT_HTTP_ERROR, OUT_NO_ANSWER, OUT_NO_DATA)
#: The outcomes that say something about the account rather than the channel.
OUT_ACCOUNT_LEVEL = (OUT_REFUSED, OUT_NO_HOST, OUT_UNREACHABLE)
#: The outcomes of a test that never got to answer anything.
OUT_UNTESTED = (OUT_NOT_RUN, OUT_INTERRUPTED)
#: The outcomes a second account would have to answer before anyone can say whose they are:
#: each has been seen from a dead stream and from one bad host. "Not found" is here and not
#: with the stream's, because a reseller that lists a channel its package does not include
#: answers the same way.
OUT_EITHER = (OUT_NOT_FOUND, OUT_HTTP_ERROR, OUT_NO_ANSWER, OUT_NO_DATA)

OUTCOME_WORDS = {
    OUT_NOT_RUN: 'not tested',
    OUT_INTERRUPTED: 'interrupted before it finished',
    OUT_OFFLINE: 'the provider answered with its "channel offline" clip',
    OUT_PLAYED: 'played',
    OUT_REFUSED: 'the provider refused the login',
    OUT_NO_HOST: 'the stream server\'s name was not found',
    OUT_UNREACHABLE: 'nothing answered at the stream server\'s address',
    OUT_NOT_FOUND: 'the provider said this stream does not exist',
    OUT_HTTP_ERROR: 'the provider answered with an error',
    OUT_NO_ANSWER: 'no answer from the stream in time',
    OUT_NO_DATA: 'no picture came through',
}

#: What each scope means to a person, for a test row and a timeline line. An observation
#: stored before scopes existed has none and gets no words.
SCOPE_WORDS = {
    SCOPE_STREAM: 'About the stream: counted on every account\'s copy of it',
    SCOPE_ACCOUNT: 'About this account, its login or its stream server: counted on this copy only',
    SCOPE_UNCONFIRMED: ('Could be the stream or this account: counted on this copy only, until '
                        'another account answers'),
}
#: The short form, for a badge or the end of a sentence.
SCOPE_SHORT = {
    SCOPE_STREAM: 'the stream',
    SCOPE_ACCOUNT: 'this account',
    SCOPE_UNCONFIRMED: 'the stream or this account, not yet known which',
}

_HTTP_ERROR = re.compile(r'server returned|http error', re.IGNORECASE)
_NOT_FOUND = re.compile(r'(server returned|http error) (404|410)', re.IGNORECASE)


def failure_outcome(stderr: Optional[str], hung: bool = False) -> str:
    """The outcome of a read that failed, from ffmpeg's stderr for it (`hung`: it was killed
    with the connection open and nothing received). Never OUT_PLAYED or OUT_OFFLINE, which
    the caller knows from what arrived."""
    stderr = stderr or ''
    if is_credential_refusal(stderr):
        return OUT_REFUSED
    if is_resolution_failure(stderr):
        return OUT_NO_HOST
    if 'connection refused' in stderr.lower():
        return OUT_UNREACHABLE
    if _NOT_FOUND.search(stderr):
        return OUT_NOT_FOUND
    if _HTTP_ERROR.search(stderr):
        return OUT_HTTP_ERROR
    if hung or 'timed out' in stderr.lower():
        return OUT_NO_ANSWER
    return OUT_NO_DATA


def classify(test, signals) -> str:
    """One test's outcome from its ChannelTest row (None when the test never ran) and the
    tester's TestSignals for it. A row that connected played, whatever its quality verdict:
    the question is whether the URL plays, and a low bitrate is an answer to a different one."""
    if test is None:
        return OUT_NOT_RUN
    if test.status == TEST_STATUS_CANCELLED:
        return OUT_INTERRUPTED
    if signals is not None and signals.placeholder:
        return OUT_OFFLINE
    if test.connected:
        return OUT_PLAYED
    return failure_outcome(signals.stderr if signals is not None else '',
                           hung=signals is not None and signals.hung)


def stored_outcome(test) -> str:
    """classify() for a test that ran earlier, whose raw signals are gone: read from the
    row's own masked error text, which carries ffmpeg's error line and the placeholder-clip
    verdict. A test that hung says so only when its text says it timed out, so it can read
    as OUT_NO_DATA where classify() would have said OUT_NO_ANSWER. Pure."""
    from .channel_tester import PLACEHOLDER_DETAIL, TestSignals
    detail = (test.error_detail or '') if test is not None else ''
    return classify(test, TestSignals(stderr=detail, placeholder=PLACEHOLDER_DETAIL in detail))


#: (what a test's error text holds, the words for it), the first that matches winning. What the
#: screen showed comes before a low bitrate, which a black screen usually has too.
_SHORT_REASONS = (
    (re.compile(r'Provider placeholder clip'), 'Channel offline clip'),
    (re.compile(r'nearly all black'), 'Black screen'),
    (re.compile(r'nearly all white'), 'White screen'),
    (re.compile(r'solid color'), 'Single-color screen'),
    (re.compile(r'Low bitrate'), 'Low bitrate'),
    (re.compile(r'Stream ended early|Short recording'), 'Ended early'),
    (re.compile(r'No picture:'), 'Sound only'),
    (re.compile(r'connection refused', re.IGNORECASE), 'Connection refused'),
    (re.compile(r'timed out', re.IGNORECASE), 'Timeout'),
    (re.compile(r'Invalid data found'), 'Invalid data'),
    (re.compile(r'Input/output error'), 'Connection error'),
    (re.compile(r'Failed to launch ffmpeg'), 'ffmpeg did not start'),
    (re.compile(r'No data received'), 'No data'),
)
_HTTP_CODE = re.compile(r'(?:server returned|http error) (\d{3}|[45]XX)\b', re.IGNORECASE)


def short_reason(test) -> str:
    """What was wrong in a finished test, in two or three words for a table's cell: "HTTP 404",
    "Timeout", "Black screen". '' when nothing was, or when the test was cancelled. A test that
    passed with a fault worth seeing (a black screen) has one too. Read from the row's own error
    text, which says the rest. Pure."""
    if test is None or test.status == TEST_STATUS_CANCELLED:
        return ''
    detail = test.error_detail or ''
    code = _HTTP_CODE.search(detail)
    if code:
        return f'HTTP {code.group(1).lower()}'
    if is_resolution_failure(detail):
        return 'Server not found'
    for pattern, words in _SHORT_REASONS:
        if pattern.search(detail):
            return words
    return 'Failed' if test.status == TEST_STATUS_FAILED else ''


def scope_of(outcome: str) -> Optional[str]:
    """Whose fact an outcome is: SCOPE_STREAM, SCOPE_ACCOUNT, SCOPE_UNCONFIRMED, or None for a
    read that observed nothing. Every outcome is named; one this function has never heard of
    is an error, so a new outcome cannot land in a scope by default."""
    if outcome in (OUT_PLAYED, OUT_OFFLINE):
        return SCOPE_STREAM
    if outcome in OUT_ACCOUNT_LEVEL:
        return SCOPE_ACCOUNT
    if outcome in OUT_EITHER:
        return SCOPE_UNCONFIRMED
    if outcome in OUT_UNTESTED:
        return None
    raise ValueError(f'unknown stream outcome {outcome!r}')


def reaches_copies(scope) -> bool:
    """Whether an observation of this scope is read by every copy of its stream: the
    stream's is, the account's and an unconfirmed one are not, and neither is one stored
    before scopes existed (None). The one spelling of that question, with every scope named:
    a stored value nobody declared is an error, never quietly the row's own."""
    if scope == SCOPE_STREAM:
        return True
    if scope in (SCOPE_ACCOUNT, SCOPE_UNCONFIRMED) or scope is None:
        return False
    raise ValueError(f'unknown observation scope {scope!r}')


def departure_scope(stderr: Optional[str]) -> str:
    """The scope of a capture or a play giving up on a feed that stopped delivering, from
    ffmpeg's stderr for the read it left: the account's for a refusal or a host that cannot
    be reached, unconfirmed for anything else. Never the stream's - the two departures that
    are (the offline clip, a feed racing ahead) are known from what arrived and are written
    by their own observations."""
    return scope_of(failure_outcome(stderr))


class Judgment(NamedTuple):
    """judge_departure()'s answer. `stream_scope` is SCOPE_STREAM when the departure is to be
    scored as the stream's whatever its own read said, else None. `confirmed` are the earlier
    departures, on other accounts, that this one proves were the stream's too: their entries
    of `unconfirmed_left`, for the caller to raise (health_recompute.raise_scope)."""
    stream_scope: Optional[str]
    confirmed: list


def judge_departure(dead_keys: set, unconfirmed_left: dict, key, account_id, scope) -> Judgment:
    """What a run that just left the feed of stream `key` on account `account_id`, for a
    reason of `scope`, now knows about the stream. The one judge a recording and an IPTV
    output play share (DESIGN-provider-streams.md 4.3, 7.2, 9); each keeps its own memory
    and writes its own words. `dead_keys` is the set of streams the run found dead and
    `unconfirmed_left` {stream key: [entry]} the departures it could not place, each entry a
    tuple whose first item is the account it happened on. Both are updated here. Every scope
    is named:

      - the stream's: the stream joins `dead_keys`. A dead stream is the same on every
        account, and asking each one is the hammering principle 2 rules out;
      - unconfirmed, on a stream already found dead: one more of the stream's;
      - unconfirmed, and the same stream already left this run on another account for a
        reason nobody could place: the stream is dead, and the earlier departures were the
        stream's too (`confirmed`);
      - unconfirmed otherwise, or the account's: nothing is concluded. The caller may ask a
        copy on another account, and records an unconfirmed departure it moves away from
        in `unconfirmed_left` itself, since only a move makes one worth remembering.

    A stream found dead stays dead until the run sees it playing (stream_played()). Pure."""
    if scope == SCOPE_STREAM:
        dead_keys.add(key)
        return Judgment(SCOPE_STREAM, [])
    if key in dead_keys:
        if scope == SCOPE_UNCONFIRMED:
            return Judgment(SCOPE_STREAM, [])
        if scope == SCOPE_ACCOUNT:
            return Judgment(None, [])
        raise ValueError(f'unknown observation scope {scope!r}')
    if scope == SCOPE_UNCONFIRMED:
        earlier = [d for d in unconfirmed_left.get(key, ()) if d[0] != account_id]
        if not earlier:
            return Judgment(None, [])
        dead_keys.add(key)
        unconfirmed_left.pop(key, None)
        return Judgment(SCOPE_STREAM, earlier)
    if scope == SCOPE_ACCOUNT:
        return Judgment(None, [])
    raise ValueError(f'unknown observation scope {scope!r}')


def stream_played(dead_keys: set, unconfirmed_left: dict, key, account_id) -> list:
    """The run's feed of stream `key` on account `account_id` has been delivering past the
    dead-stream window, so the stream is not dead whatever the run concluded earlier: it
    leaves `dead_keys`. Returns the departures it left on other accounts for a reason nobody
    could place, which were therefore those accounts' (each an `unconfirmed_left` entry, for
    the caller to raise to SCOPE_ACCOUNT); they leave `unconfirmed_left`. Pure."""
    dead_keys.discard(key)
    earlier = [d for d in unconfirmed_left.get(key, ()) if d[0] != account_id]
    if earlier:
        unconfirmed_left.pop(key, None)
    return earlier
