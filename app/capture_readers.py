"""Who is reading a recording that is still capturing, and when they give way to it
(dev/docs/DESIGN-shared-connection.md 8.2 and 8.3, dev/changelog/2321).

A reader is anything that opens the segment file the recorder is writing: the website's player
and a ChannelBin TV's, both through app/preview.py's follower, and an IPTV output play of a
channel that is being recorded, through the relay's own file reader (output_feed._Ride,
dev/changelog/2394). Three things live here, once, for every reader there is or will be:

* **Which segment the recorder is writing, and whether it has left it** (writing(),
  moved_on()), read from the recorder's in-memory state and never guessed from the newest file.
* **Who is reading which recording** (join(), leave(), readers()).
* **The give-way rule.** A reader cannot slow a capture: it is a read-only open in another
  process, with no lock and no pipe the recorder waits on, and that was measured
  (DESIGN-shared-connection.md 8.1). A long read on the recordings share was not, so the rule
  is written anyway: the first time the recorder reports a stall on a segment somebody is
  reading, its readers are dropped and take no place on that segment again (they pick up on
  the next one, which is what a segment change does); a second such stall within
  SECOND_STALL_SECONDS ends every reader of the recording and it takes none again until it
  has ended.

The recorder's side is recorder_stalled(), one append to a bounded deque: it takes no lock,
waits on nothing and has nothing in it that can raise. The verdicts are worked out by the
readers' own threads (verdict(), from the preview's reaper and the relay's), so nothing a
reader does or fails to do reaches the recorder.
"""
import logging
import threading
import time
from collections import deque
from typing import Optional

log = logging.getLogger(__name__)

#: A second stall this soon after the first, while the recording is being read, ends its readers.
SECOND_STALL_SECONDS = 600.0

#: What moved_on() and verdict() answer.
CAPTURE_STOPPED = 'capture_stopped'      # the live state is no longer the one the reader joined
SEGMENT_CHANGED = 'segment_changed'      # the recorder is writing another segment file
DROPPED = 'dropped'                      # first stall: off this segment, welcome on the next
ENDED = 'ended'                          # second stall: no readers until the recording ends

DROPPED_TEXT = ('The recording\'s stream stalled while this was reading its file, so this stopped '
                'reading it. It picks up again when the recording starts its next segment.')
ENDED_TEXT = 'Stopped so the recording can carry on.'
CLOSED_TEXT = ('This recording\'s stream stalled twice while it was being watched, so nothing reads '
               'the part being written until it has finished. What was captured before that still '
               'plays.')

# Stall marks the recorder left: (recording id, segment number, monotonic). Bounded, so a
# recording nobody reads costs nothing however often it stalls; append is atomic.
_marks: deque = deque(maxlen=200)

_lock = threading.Lock()
_readers: dict = {}     # recording id -> {reader key: (segment number, joined monotonic)}
_first: dict = {}       # recording id -> (segment number, monotonic) of its first counted stall
_closed: dict = {}      # recording id -> monotonic it was closed to readers
_verdicts: dict = {}    # (recording id, reader key) -> DROPPED or ENDED, until the reader leaves
_CLOSED_MAX = 500


def recorder_stalled(recording_id: int, segment_number: int) -> None:
    """The recorder's whole part in the rule: note that `segment_number` stalled. Never waits."""
    _marks.append((recording_id, segment_number, time.monotonic()))


def writing(recording_id: int) -> Optional[tuple]:
    """(the recorder's live state, the segment number it is writing), or None when nothing is
    being written. Memory only: no database, nothing the recorder waits on."""
    from .recorder import get_state
    state = get_state(recording_id)
    if state is None:
        return None
    return state, state.current_segment_num


def moved_on(recording_id: int, state, segment_number: int) -> Optional[tuple]:
    """(CAPTURE_STOPPED or SEGMENT_CHANGED, the segment now being written or None) when the
    recorder has left the file a reader joined on `state` at `segment_number`; None while it
    is still writing it."""
    now = writing(recording_id)
    if now is None or now[0] is not state:
        return CAPTURE_STOPPED, None
    if now[1] != segment_number:
        return SEGMENT_CHANGED, now[1]
    return None


def _settle_locked() -> None:
    """Turn the recorder's marks into verdicts. A stall counts only when somebody had joined
    that segment before it: a mark for a recording nobody was reading is dropped."""
    while True:
        try:
            recording_id, segment_number, at = _marks.popleft()
        except IndexError:
            return
        readers = _readers.get(recording_id) or {}
        reading = [key for key, (seg, joined) in readers.items()
                   if seg == segment_number and joined <= at]
        if not reading or recording_id in _closed:
            continue
        first = _first.get(recording_id)
        if first is not None and first[0] != segment_number and at - first[1] <= SECOND_STALL_SECONDS:
            _closed[recording_id] = at
            while len(_closed) > _CLOSED_MAX:
                _closed.pop(next(iter(_closed)))
            for key in readers:
                _verdicts[(recording_id, key)] = ENDED
            log.warning('Recording %d: its stream stalled a second time within %d minutes while '
                        'its file was being read (segment %d). Every reader of it is ended and it '
                        'takes none again until it has finished.', recording_id,
                        SECOND_STALL_SECONDS // 60, segment_number)
            continue
        if first is not None and first[0] == segment_number:
            # The same segment's stall, noted again: its readers are already off it.
            continue
        _first[recording_id] = (segment_number, at)
        while len(_first) > _CLOSED_MAX:
            _first.pop(next(iter(_first)))
        for key in reading:
            _verdicts[(recording_id, key)] = DROPPED
        log.info('Recording %d: its stream stalled while segment %d was being read; the %d '
                 'reader(s) of it are dropped until its next segment.', recording_id,
                 segment_number, len(reading))


def join(recording_id: int, key: str, segment_number: int) -> str:
    """Register `key` as reading `segment_number` of a capturing recording. '' when it may, or
    the sentence saying why it may not."""
    with _lock:
        _settle_locked()
        if recording_id in _closed:
            return CLOSED_TEXT
        first = _first.get(recording_id)
        if first is not None and first[0] == segment_number:
            return DROPPED_TEXT
        _readers.setdefault(recording_id, {})[key] = (segment_number, time.monotonic())
        return ''


def open_to_readers(recording_id: int, segment_number: int) -> bool:
    """Whether join() would let a reader onto `segment_number` now, asked without joining: by
    a play deciding whether the recording's file is somewhere to read the channel from."""
    with _lock:
        _settle_locked()
        if recording_id in _closed:
            return False
        first = _first.get(recording_id)
        return first is None or first[0] != segment_number


def leave(recording_id: int, key: str) -> None:
    with _lock:
        readers = _readers.get(recording_id)
        if readers is not None:
            readers.pop(key, None)
            if not readers:
                _readers.pop(recording_id, None)
        _verdicts.pop((recording_id, key), None)


def verdict(recording_id: int, key: str) -> Optional[str]:
    """DROPPED or ENDED when the rule says this reader gives way now, else None. Asked by the
    reader's own thread on every look."""
    with _lock:
        _settle_locked()
        return _verdicts.get((recording_id, key))


def readers(recording_id: int) -> list:
    """The keys reading `recording_id` now."""
    with _lock:
        return list(_readers.get(recording_id) or {})


def closed(recording_id: int) -> bool:
    with _lock:
        _settle_locked()
        return recording_id in _closed


def recording_ended(recording_id: int) -> None:
    """The recording is no longer capturing: what the rule held about it is forgotten. Called
    by a reader's side when it sees so; a recording nobody asks about again costs one small
    entry in each of the two, and both are held to _CLOSED_MAX, oldest out first."""
    with _lock:
        _first.pop(recording_id, None)
        _closed.pop(recording_id, None)


def reset_for_tests() -> None:
    _marks.clear()
    with _lock:
        _readers.clear()
        _first.clear()
        _closed.clear()
        _verdicts.clear()
