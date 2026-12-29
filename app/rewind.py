"""Pause and rewind of live TV: the last minutes of a channel, kept in a folder while a TV that
can pause is watching it (dev/docs/DESIGN-own-player.md 16, dev/changelog/2453).

A Stretch is one shared connection's (output_feed._FanRing owns it): the connection hands it
every chunk it hands its plays, and a thread of the stretch's own writes them into small files,
the oldest deleted as new ones come. The folder is a setting, so it is memory when it points at
a memory-mounted folder and disk when it points at a disk.

A Follower is one play's place in a stretch: a thread that reads from that place into the
play's own Ring as fast as the play takes it, and no faster. A play that is at live has none and
never touches the folder.

What the rest of ChannelBin can rely on:

- **The connection never waits for the folder.** append() only notes the chunk under a lock
  and returns. If the writer falls behind by more than PENDING_MAX_BYTES, or a write fails, or
  the folder runs out of room, the stretch is given up (`failed` says why in a sentence) and
  the channel plays on.
- **Everything is let go.** close() and a failure both end the writer, which removes the
  folder as its last act. sweep() removes what a crash left, at the start of ChannelBin.
- **No database, no app context, and nothing here knows what a play or a connection is.**
"""

import logging
import os
import shutil
import tempfile
import threading
from collections import deque
from typing import Callable, Optional

from .fmt_utils import fmt_bytes
from .url_utils import mask_creds_in_text

log = logging.getLogger(__name__)

#: How long one file of a stretch covers. A file is deleted whole, so this is also how much
#: more than its length a stretch can hold.
PIECE_SECONDS = 10.0
#: Kept past the length asked for, so a TV at the far end of it is not reading the file that
#: is deleted next.
KEEP_MARGIN_SECONDS = 30.0
#: How much may wait to be written before the folder is called too slow: half a minute of an
#: 8.5 Mbps channel. Memory, so bounded.
PENDING_MAX_BYTES = 32 * 1024 * 1024
#: The folder is never filled past this much free.
FREE_FLOOR_BYTES = 64 * 1024 * 1024
#: A play that is behind has this much waiting in its own Ring before its follower stops
#: reading for it: what a paused TV leaves unread, and how far ahead of a playing one it runs.
FEED_LOW_WATER_BYTES = 2 * 1024 * 1024
#: How often a follower looks again while its play takes nothing.
FOLLOW_POLL_SECONDS = 0.05
#: The bitrate the settings page's sizes are worked out at.
ESTIMATE_BITS_PER_SECOND = 8_500_000
#: A skip that would land closer to live than this lands on live.
LIVE_WITHIN_SECONDS = 5.0

FOLDER_PREFIX = 'channelbin-rewind-'

#: The sentences here are for whoever runs ChannelBin: they can name a folder and its room.
FAILED_SLOW = 'ChannelBin could not write to its folder fast enough.'
FAILED_FULL = 'The folder ChannelBin keeps it in is full.'


def root_folder(folder: str) -> str:
    """Where stretches are kept: the folder of the setting (a relative one is under the app's own
    folder, config.resolve_app_path()), the system's temporary one for ''."""
    from .config import resolve_app_path
    return resolve_app_path(folder) if folder else tempfile.gettempdir()


def estimate_bytes(minutes: float) -> int:
    """About how much one channel being watched keeps, for the settings page."""
    return int((max(float(minutes), 0.0) * 60.0 + KEEP_MARGIN_SECONDS) * ESTIMATE_BITS_PER_SECOND / 8)


def free_bytes(folder: str) -> Optional[int]:
    """Free space in the folder stretches are kept in, None when it cannot be read."""
    try:
        return shutil.disk_usage(root_folder(folder)).free
    except OSError:
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def sweep(folder: str) -> int:
    """Remove the stretch folders a ChannelBin that is gone left in `folder`: one whose process
    is not running, or that carries this process's own number (a container starts ChannelBin
    under the same number every time, and this runs before the first stretch is opened).
    Another running ChannelBin's are left alone. How many were removed."""
    root = root_folder(folder)
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if not name.startswith(FOLDER_PREFIX):
            continue
        pid = name[len(FOLDER_PREFIX):].split('-', 1)[0]
        if pid.isdecimal() and int(pid) != os.getpid() and _pid_alive(int(pid)):
            continue
        path = os.path.join(root, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    return removed


class _Kept:
    """One chunk of a stretch: in memory until it is written, then a place in a file."""
    __slots__ = ('seq', 'arrived', 'at', 'points', 'data', 'length', 'piece', 'offset', 'gone')

    def __init__(self, seq: int, arrived: float, at: Optional[float], points, data: bytes):
        self.seq, self.arrived, self.at, self.points = seq, arrived, at, points
        self.data: Optional[bytes] = data
        self.length = len(data)
        self.piece: Optional[str] = None
        self.offset = 0
        self.gone = False


class Stretch:
    """The last `keep_seconds` of one connection's stream, in a folder of its own under `root`.

    Chunks are numbered from 0 and the numbers never start again, so a place that names one is
    either still held or gone for good. A new source (mark()) drops everything: a place in the
    old source is gone, and the stretch fills again from the new one."""

    def __init__(self, root: str, keep_seconds: float, label: str = ''):
        self.root = root_folder(root)
        self.keep = max(float(keep_seconds), 0.0)
        self.label = label
        self.failed = ''
        self.source_no = 0
        self.dir = ''
        self._cv = threading.Condition()
        self._index: deque = deque()
        self._next_seq = 0
        self._write_from = 0          # the number of the next chunk to write
        self._pending = 0
        self._closed = False
        self._reset = False
        self._thread = threading.Thread(target=self._write_loop, daemon=True,
                                        name='rewind-writer')
        self._thread.start()

    # ── What the connection asks ────────────────────────────────────────────────────────────

    @property
    def usable(self) -> bool:
        return not self.failed and not self._closed

    @property
    def next_seq(self) -> int:
        with self._cv:
            return self._next_seq

    def append(self, data: bytes, now: float, at: Optional[float], points) -> None:
        """Keep `data`, whole 188-byte packets that arrived at `now` (monotonic). `at` is the
        stream's latest timestamp once it is counted and `points` proc_utils.ts_join_points()
        of it. Never waits for the folder."""
        with self._cv:
            if self._closed or self.failed:
                return
            self._index.append(_Kept(self._next_seq, now, at, points, data))
            self._next_seq += 1
            self._pending += len(data)
            if self._pending > PENDING_MAX_BYTES:
                self._fail_locked(FAILED_SLOW)
                return
            oldest = now - (self.keep + KEEP_MARGIN_SECONDS)
            while self._index and self._index[0].arrived < oldest:
                self._forget_locked(self._index.popleft())
            self._cv.notify_all()

    def mark(self) -> None:
        """The bytes after this come from another source: nothing of the one before is kept."""
        with self._cv:
            self.source_no += 1
            self._drop_all_locked()
            self._reset = True
            self._cv.notify_all()

    def close(self) -> None:
        """Let go of everything. The writer removes the folder; nothing waits for it."""
        with self._cv:
            self._closed = True
            self._drop_all_locked()
            self._cv.notify_all()

    def newest_at(self) -> Optional[float]:
        """The stream's latest timestamp among what is kept, None when none of it has one."""
        with self._cv:
            return next((e.at for e in reversed(self._index) if e.at is not None), None)

    def back_seconds(self) -> float:
        """How much of the stream is kept, by its own timestamps: how far back from its
        newest a play can go."""
        with self._cv:
            if self.failed or self._closed:
                return 0.0
            newest = next((e.at for e in reversed(self._index) if e.at is not None), None)
            oldest = next((e.at for e in self._index if e.at is not None), None)
            return max(0.0, newest - oldest) if newest is not None else 0.0

    def start_point(self, target_at: float) -> Optional[tuple]:
        """Where a play that asked for the stream's timestamp `target_at` starts: (chunk number,
        the offset in it, the stream's timestamp there). On the program table before the newest
        keyframe at or before it, as a play joining late starts
        (pip_engine.PictureBuffer.joiner_chunks()); when it asks for further back than is kept,
        on the oldest keyframe held. None with no keyframe held.

        Places go by the stream's timestamps and never by when a chunk arrived: a provider
        opens with up to half a minute of the channel at once, so the picture on a TV is that
        much older than what arrived last, for as long as it plays."""
        with self._cv:
            if self.failed or self._closed:
                return None
            cur = self._index
            found = None
            for i in range(len(cur) - 1, -1, -1):
                points = cur[i].points
                if not points or not points[1]:
                    continue
                starts = cur[i - 1].at if i else cur[i].at
                if starts is None:
                    continue
                found = i
                if starts <= target_at:
                    break
            if found is None:
                return None
            i = found
            starts = cur[i - 1].at if i else cur[i].at
            key = cur[i].points[1][-1] if starts <= target_at else cur[i].points[1][0]
            tables = [t for t in cur[i].points[0] if t <= key]
            j, table = i, (tables[-1] if tables else None)
            while table is None and j > 0 and cur[j - 1].points is not None:
                j -= 1
                table = cur[j].points[0][-1] if cur[j].points[0] else None
            if table is None:
                j, table = i, key
            entry = cur[j]
            at = cur[j - 1].at if j else entry.at
            return entry.seq, table, at if at is not None else starts

    # ── What a follower asks ────────────────────────────────────────────────────────────────

    def held(self, seq: int, source_no: int) -> bool:
        """Whether chunk `seq` of source `source_no` is still to be had, now or once it arrives."""
        with self._cv:
            if self.failed or self._closed or source_no != self.source_no:
                return False
            return not self._index or seq >= self._index[0].seq

    def at_of(self, seq: int) -> Optional[float]:
        """The stream's timestamp chunk `seq` ends at; None for one that has not arrived, is
        gone or has none."""
        with self._cv:
            if not self._index or seq >= self._next_seq or seq < self._index[0].seq:
                return None
            return self._index[seq - self._index[0].seq].at

    GONE = object()

    def read(self, seq: int, source_no: int, files: dict):
        """Chunk `seq` as (bytes, when it arrived, the stream's timestamp after it); None when
        it has not arrived; GONE when it never will be had: aged out, another source's, or the
        stretch has ended. `files` is the caller's own {path: open file}, at most one kept."""
        with self._cv:
            if self.failed or self._closed or source_no != self.source_no:
                return self.GONE
            if not self._index:
                return None if seq >= self._next_seq else self.GONE
            first = self._index[0].seq
            if seq < first:
                return self.GONE
            if seq >= self._next_seq:
                return None
            entry = self._index[seq - first]
            if entry.data is not None:
                return entry.data, entry.arrived, entry.at
            path, offset, length = entry.piece, entry.offset, entry.length
            arrived, at = entry.arrived, entry.at
        try:
            fh = files.get(path)
            if fh is None:
                for old in list(files.values()):
                    old.close()
                files.clear()
                fh = files[path] = open(path, 'rb')
            data = os.pread(fh.fileno(), length, offset)
        except OSError:
            return self.GONE
        if len(data) != length:
            return self.GONE
        return data, arrived, at

    def wait(self, timeout: float) -> None:
        """Until something arrives or changes, at most `timeout`."""
        with self._cv:
            self._cv.wait(timeout)

    # ── Inside ──────────────────────────────────────────────────────────────────────────────

    def _forget_locked(self, entry: _Kept) -> None:
        entry.gone = True
        if entry.data is not None:
            self._pending -= entry.length
            entry.data = None

    def _drop_all_locked(self) -> None:
        for entry in self._index:
            self._forget_locked(entry)
        self._index.clear()
        self._pending = 0
        self._write_from = self._next_seq

    def _fail_locked(self, why: str) -> None:
        if not self.failed:
            self.failed = why
            log.warning('Pause and rewind stopped for %s: %s', self.label or 'a channel', why)
        self._drop_all_locked()
        self._cv.notify_all()

    def _fail(self, why: str) -> None:
        with self._cv:
            self._fail_locked(why)

    def _work_locked(self) -> list:
        if not self._index or self._write_from >= self._next_seq:
            return []
        first = self._index[0].seq
        start = max(self._write_from, first) - first
        return [self._index[i] for i in range(start, min(start + 64, len(self._index)))]

    def _write_loop(self) -> None:
        fh = None
        pieces: deque = deque()         # paths, oldest first
        piece_from = 0.0
        number = 0
        try:
            try:
                self.dir = tempfile.mkdtemp(prefix=f'{FOLDER_PREFIX}{os.getpid()}-', dir=self.root)
                free = shutil.disk_usage(self.dir).free
            except OSError as exc:
                self._fail(f'Its folder could not be used: {mask_creds_in_text(exc.strerror or str(exc))}.')
                return
            need = int((self.keep + KEEP_MARGIN_SECONDS) * ESTIMATE_BITS_PER_SECOND / 8) + FREE_FLOOR_BYTES
            if free < need:
                self._fail(f'Its folder has {fmt_bytes(free)} free and the length set needs about {fmt_bytes(need)}.')
                return
            while True:
                with self._cv:
                    while not (self._closed or self.failed or self._reset or self._work_locked()):
                        self._cv.wait(1.0)
                    if self._closed or self.failed:
                        return
                    reset, self._reset = self._reset, False
                    batch = self._work_locked()
                    oldest = next((e.piece for e in self._index if e.piece is not None), None)
                if reset:
                    if fh is not None:
                        fh.close()
                        fh = None
                    while pieces:
                        _remove(pieces.popleft())
                    oldest = None
                # Files wholly older than the oldest chunk held. With nothing written still
                # held, every file but the one being written.
                while len(pieces) > 1 and pieces[0] != oldest:
                    _remove(pieces.popleft())
                try:
                    for entry in batch:
                        data = entry.data
                        if data is None:
                            continue
                        if fh is None or entry.arrived - piece_from >= PIECE_SECONDS:
                            if fh is not None:
                                fh.close()
                                fh = None
                            if shutil.disk_usage(self.dir).free < FREE_FLOOR_BYTES + len(data):
                                self._fail(FAILED_FULL)
                                return
                            number += 1
                            path = os.path.join(self.dir, f'{number:08d}.ts')
                            fh = open(path, 'wb', buffering=0)
                            pieces.append(path)
                            piece_from = entry.arrived
                        offset = fh.tell()
                        # Unbuffered, so a write can take less than it was given: a chunk's place
                        # in the file is only right once all of it is there.
                        view = memoryview(data)
                        while view:
                            view = view[fh.write(view):]
                        with self._cv:
                            if not entry.gone:
                                entry.piece, entry.offset = pieces[-1], offset
                                entry.data = None
                                self._pending -= entry.length
                            self._write_from = max(self._write_from, entry.seq + 1)
                            self._cv.notify_all()
                except OSError as exc:
                    self._fail(FAILED_FULL if exc.errno == 28 else
                               f'Writing to its folder failed: {mask_creds_in_text(exc.strerror or str(exc))}.')
                    return
        except Exception:                            # noqa: BLE001 - said, and the channel plays on
            log.exception('Pause and rewind: the writer for %s failed', self.label or 'a channel')
            self._fail('ChannelBin hit an error of its own keeping it. The log has it.')
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass    # the folder goes next either way
            if self.dir:
                shutil.rmtree(self.dir, ignore_errors=True)


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass    # the folder is removed whole when the stretch ends


class Follower:
    """One play's place in a stretch: reads on from chunk `seq` (its first from `offset`) and
    hands each to `emit(bytes, when it arrived, the stream's timestamp after it)` while
    `room()` says the play has room for more. `lost(self)` is called once, from this thread and
    with nothing held, when the place can no longer be had. After stop() returns, `emit` is
    never called again."""

    def __init__(self, stretch: Stretch, seq: int, offset: int, room: Callable[[], bool],
                 emit: Callable, lost: Callable):
        self.stretch = stretch
        self.seq = seq
        self.source_no = stretch.source_no
        self._offset = offset
        self._room, self._emit, self._lost = room, emit, lost
        self._stop = threading.Event()
        self._gate = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True, name='rewind-follower')

    def start(self) -> 'Follower':
        self._thread.start()
        return self

    def stop(self) -> None:
        with self._gate:
            self._stop.set()

    def at(self) -> Optional[float]:
        """The stream's timestamp of the next chunk this hands on; None at the newest."""
        return self.stretch.at_of(self.seq)

    def _run(self) -> None:
        files: dict = {}
        stretch = self.stretch
        try:
            while not self._stop.is_set():
                if not self._room():
                    # The play is taking nothing (a paused TV), or less than it is handed.
                    if not stretch.held(self.seq, self.source_no):
                        break
                    self._stop.wait(FOLLOW_POLL_SECONDS)
                    continue
                got = stretch.read(self.seq, self.source_no, files)
                if got is None:
                    stretch.wait(0.25)
                    continue
                if got is Stretch.GONE:
                    break
                data, arrived, at = got
                if self._offset:
                    data, self._offset = data[self._offset:], 0
                with self._gate:
                    if self._stop.is_set():
                        return
                    self._emit(data, arrived, at)
                    self.seq += 1
            else:
                return
            if not self._stop.is_set():
                self._lost(self)
        except Exception:                            # noqa: BLE001 - said, and the play goes to live
            log.exception('Pause and rewind: a follower failed')
            if not self._stop.is_set():
                self._lost(self)
        finally:
            for fh in files.values():
                try:
                    fh.close()
                except OSError:
                    pass    # read-only, nothing depends on the close
