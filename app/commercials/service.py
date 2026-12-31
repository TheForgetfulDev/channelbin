"""ChannelBin's side of finding commercials: hand a live stream or a file to the process that
checks it (worker.py), and take the answers.

- **Nothing is checked unless something asked for that stream.** open_live() and check_file() are
  the only ways in and nothing here calls them: which channel, recording, kind of show or viewer is
  worth checking is the caller's question. Whoever asks, the check is the same one, with the same
  models and the same answers.
- **A caller is never held up.** open_live(), feed() and close() only note what they were given. A
  check that falls behind, or whose process stops, ends with a sentence and the stream plays on.
- **Everything is let go.** close(), the end of the stream and every failure end the check's
  ffmpeg. The process ends by itself a minute after its last check, and with ChannelBin.
"""
import importlib.util
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import weakref
from collections import deque
from typing import Callable, Optional

from .. import proc_utils
from ..url_utils import mask_creds_in_text
from . import image_model

log = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
MODELS = os.path.join(_HERE, 'detector.npz')
#: What is run. By path, so the app is not imported into it; the tests put a stand-in here.
WORKER = [sys.executable, os.path.join(_HERE, 'worker.py')]

#: How much of a live stream may wait to be checked before the check is given up. A provider opens with
#: up to half a minute of the channel at once, 40 MB of a sharp one, while the process may still be
#: loading its model. Memory, so bounded.
PENDING_MAX_BYTES = 96 * 1024 * 1024
#: How long the process gets to end by itself at shutdown.
STOP_SECONDS = 3.0

SHOW, AD, AD_BESIDE_SHOW = 'show', 'ad', 'ad_beside_show'

ENDED_SLOW = 'The commercial detector could not keep up with the stream.'
ENDED_STOPPED = 'The commercial detector stopped.'
ENDED_UNREAD = 'The commercial detector could no longer read the stream.'
ENDED_CLOSED = 'The check was closed.'
NO_PACKAGES = 'The commercial detector needs the onnxruntime and numpy packages, which are not installed.'

_lock = threading.Lock()        # the process below; never taken by feed()
_worker: Optional['_Worker'] = None


def problem() -> Optional[str]:
    """Why nothing can be checked right now, or None when it can."""
    if any(importlib.util.find_spec(name) is None for name in ('numpy', 'onnxruntime')):
        return NO_PACKAGES
    return image_model.problem()


class _Worker:
    """The running process, and the socket checks are handed over on."""

    def __init__(self):
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        # One thread each: the process is niced, but a math library that takes every core would
        # still slow what runs beside it.
        env = {**os.environ, 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
        try:
            self.proc = subprocess.Popen(WORKER, stdin=theirs, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, env=env)     # drained by _watch()
            self.control = ours
            ours.send(json.dumps({'models': MODELS, 'image_model': image_model.path()}).encode())
        except OSError:
            ours.close()
            raise
        finally:
            theirs.close()
        self._socks, self._socks_lock = weakref.WeakSet(), threading.Lock()
        threading.Thread(target=self._watch, name='commercials-process', daemon=True).start()
        log.info('Commercial detector started (pid %s)', self.proc.pid)

    def _watch(self):
        """Put what the process says in ChannelBin's log, which is also what drains its pipe, and hang
        up on every check once it is gone. Its ffmpegs outlive a kill, each still holding its
        check's socket, so neither side would hear of it."""
        with self.proc.stderr as said:
            for line in said:
                text = mask_creds_in_text(line.decode('utf-8', 'replace').rstrip())
                log.log(logging.INFO if text.startswith('INFO ') else logging.WARNING, 'Commercial detector: %s', text)
        self.proc.wait()
        with self._socks_lock:
            socks = list(self._socks)
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # that check had ended

    def alive(self) -> bool:
        return self.proc.poll() is None

    def hand_over(self, ask: dict) -> socket.socket:
        """A socket to a new check of `ask`."""
        ours, theirs = socket.socketpair()
        with self._socks_lock:
            self._socks.add(ours)
        try:
            socket.send_fds(self.control, [json.dumps(ask).encode()], [theirs.fileno()])
        except OSError:
            ours.close()
            raise
        finally:
            theirs.close()
        return ours

    def close(self):
        """End the process."""
        self.control.close()        # its cue to end every ffmpeg and exit
        try:
            self.proc.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            proc_utils.terminate_or_kill(self.proc, hard=True)
        if self.proc.returncode:
            log.warning('Commercial detector ended with code %s', self.proc.returncode)


def _hand_over(ask: dict, leaving: Optional[_Worker] = None) -> tuple:
    """(a socket to a new check of `ask`, the process it was handed to), starting one when there is
    none. `leaving` is a process the caller found on its way out: it hangs up before it is gone,
    so asking whether it is alive is too early."""
    global _worker
    with _lock:
        if _worker is not None and (_worker is leaving or not _worker.alive()):
            _worker.close()
            _worker = None
        if _worker is None:
            _worker = _Worker()
        return _worker.hand_over(ask), _worker


def process_use() -> Optional[tuple]:
    """(seconds of CPU, bytes of memory) the running process and its ffmpegs have used, None when there
    is none. The seconds only go up while one process runs, the ffmpegs of ended checks included."""
    import psutil
    worker = _worker
    if worker is None:
        return None
    try:
        proc = psutil.Process(worker.proc.pid)
        spent = proc.cpu_times()
        cpu, memory = sum(spent[:4]), proc.memory_info().rss
        for child in proc.children():
            try:
                cpu += sum(child.cpu_times()[:2])
                memory += child.memory_info().rss
            except psutil.Error:
                pass  # that check just ended
        return cpu, memory
    except psutil.Error:
        return None


def shutdown():
    """End the process and every check with it. ChannelBin's own exit would too; this is orderly."""
    global _worker
    with _lock:
        worker, _worker = _worker, None
        if worker is not None:
            worker.close()


class AdCheck:
    """One stream or file being checked. Its callbacks run on a thread of its own."""

    def __init__(self, label: str, ask: dict, on_answer=None, on_progress=None, on_end=None,
                 on_picture=None):
        self.label = label
        #: Names the models that answered, once it has begun.
        self.version: Optional[str] = None
        #: A file's breaks: {'breaks', 'side_by_side', 'seconds', 'version'}, all in seconds.
        self.found: Optional[dict] = None
        #: Why it ended, in a sentence; None while it runs and when the stream simply ended.
        self.ended: Optional[str] = None
        self.over = threading.Event()
        self._ask, self._live = ask, ask['kind'] == 'live'
        self._on_answer, self._on_progress, self._on_end = on_answer, on_progress, on_end
        self._on_picture = on_picture
        self._cond = threading.Condition()
        self._pending, self._pending_bytes = deque(), 0
        self._no_more = False           # the stream has ended
        self._why: Optional[str] = None     # we ended it, and why
        self._sock: Optional[socket.socket] = None
        threading.Thread(target=self._run, name='commercials', daemon=True).start()

    # ── the caller's side: never waits ──

    def feed(self, data: bytes) -> bool:
        """The next bytes of a live stream. False once the check has ended and wants no more."""
        with self._cond:
            if self._why or self._no_more or self.over.is_set():
                return False
            if self._pending_bytes + len(data) > PENDING_MAX_BYTES:
                self._stop_locked(ENDED_SLOW)
                return False
            self._pending.append(data)
            self._pending_bytes += len(data)
            self._cond.notify_all()
            return True

    def end_of_stream(self):
        """No more is coming; what was given is still answered."""
        with self._cond:
            self._no_more = True
            self._cond.notify_all()

    def close(self, why: str = ENDED_CLOSED):
        """Stop now. What is not yet answered never will be."""
        with self._cond:
            self._stop_locked(why)

    def _stop_locked(self, why):
        if self._why or self.over.is_set():
            return
        self._why = why
        self._pending.clear()
        self._pending_bytes = 0
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)   # wakes a thread waiting on it
            except OSError:
                pass  # the other side went first
        self._cond.notify_all()

    # ── its own threads ──

    def _connect(self):
        """A check that has said hello, or None. Tried twice: the process may have been leaving,
        having had nothing to do, just as this one was handed to it."""
        worker = None
        for _ in range(2):
            if self._why:
                return None
            try:
                sock, worker = _hand_over(self._ask, leaving=worker)
            except OSError as exc:
                log.warning('Commercial detector, %s: %s', self.label, exc)
                worker = _worker
                continue
            with self._cond:
                if self._why:
                    sock.close()
                    return None
                self._sock = sock
            lines = sock.makefile('rb')
            try:
                first = lines.readline()
            except OSError:
                first = b''
            if first:
                self.version = json.loads(first)['hello']
                return lines
            with self._cond:
                self._sock = None
            lines.close()
            sock.close()
        return None

    def _run(self):
        ended = ENDED_STOPPED
        writer = None
        try:
            lines = self._connect()
            if lines is None:
                return
            if self._live:
                writer = threading.Thread(target=self._write, name='commercials-feed', daemon=True)
                writer.start()
            with lines:
                for line in lines:
                    said = json.loads(line)
                    if 'second' in said:
                        self._tell(self._on_answer, said['second'], said['is'], said['share'])
                    elif 'picture' in said:
                        self._tell(self._on_picture, said['picture'])
                    elif 'progress' in said:
                        self._tell(self._on_progress, said['progress'])
                    elif 'done' in said:
                        self.found = said['done']
                    elif 'ended' in said:
                        ended = said['ended']
            if self._live and ended is None and not self._no_more:
                ended = ENDED_UNREAD
        except (OSError, ValueError) as exc:
            log.warning('Commercial detector, %s: %s', self.label, exc)
        finally:
            with self._cond:
                self.ended = self._why or ended
                self.over.set()
                self._pending.clear()
                self._pending_bytes = 0
                self._cond.notify_all()
            if self._sock is not None:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # the other side went first
                if writer is not None:
                    writer.join()
                self._sock.close()
            if self.ended and self.ended != ENDED_CLOSED:
                log.warning('Commercial detector, %s: %s', self.label, self.ended)
            self._tell(self._on_end, self.ended)

    def _tell(self, callback: Optional[Callable], *what):
        if callback is None or (self._why and callback is not self._on_end):
            return
        try:
            callback(*what)
        except Exception:
            log.exception('Commercial detector, %s: what an answer was for failed', self.label)

    def _write(self):
        while True:
            with self._cond:
                while not (self._pending or self._no_more or self._why or self.over.is_set()):
                    self._cond.wait()
                if self._why or self.over.is_set():
                    return
                data = self._pending.popleft() if self._pending else None
                self._pending_bytes -= len(data or b'')
            try:
                if data is None:
                    self._sock.shutdown(socket.SHUT_WR)
                    return
                self._sock.sendall(data)
            except OSError:
                return      # its reader says why


def open_live(cfg: dict, label: str, on_answer: Callable, on_end: Optional[Callable] = None,
              on_picture: Optional[Callable] = None) -> AdCheck:
    """Check a live stream: feed() it the channel's MPEG-TS from any point. `on_answer(second, state,
    share)` is called for each second, counted from the first byte given, about 12 seconds after it
    came; `state` is SHOW, AD or AD_BESIDE_SHOW and `share` how likely each of the three is.
    `on_picture(seconds)` is called with the time of each keyframe, the only pictures it reads. A new
    source needs a new check: nothing learned about one channel fits another."""
    decode, snap = proc_utils.build_ad_check_cmds(cfg)
    return AdCheck(label, {'kind': 'live', 'decode': decode, 'snap': snap}, on_answer=on_answer, on_end=on_end,
                   on_picture=on_picture)


def check_file(cfg: dict, path: str, label: str, on_progress: Optional[Callable] = None,
               on_end: Optional[Callable] = None) -> AdCheck:
    """Check a finished file. Wait for `over`, then read `found`, or `ended` when that is None."""
    decode, snap = proc_utils.build_ad_check_cmds(cfg, path)
    return AdCheck(label, {'kind': 'file', 'decode': decode, 'snap': snap}, on_progress=on_progress, on_end=on_end)
