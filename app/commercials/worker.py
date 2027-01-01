"""The process that finds commercials: one for all of ChannelBin, whatever is being checked.

Started by app/commercials/service.py, by path, so it never imports the app: it holds the image
model and nothing else. Its stdin is a socket the service hands checks over on, one message each:

    {"models": path, "image_model": path}                          the first, with no socket
    {"kind": "live" | "file", "decode": [ffmpeg ...], "snap": [ffmpeg ...]}   with a socket of its own

A check's socket carries a live channel's MPEG-TS in, straight to its ffmpeg's stdin, and answers
out as lines of JSON:

    {"hello": version}                      it is being checked
    {"picture": seconds}                    live, when each keyframe is, on the stream's clock from its start
    {"second": n, "is": state, "share": [show, ad, ad beside the show]}       live, one a second
    {"done": {...}}                         a file's breaks, in seconds from its start
    {"progress": seconds}                   how far into a file it is
    {"ended": sentence or null}             the last line; null when the stream simply ended

Nothing here outlives ChannelBin: the end of the control socket ends every ffmpeg and the process.
"""
import json
import logging
import os
import select
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time

log = logging.getLogger('commercials')

#: The most this process may take from everything else on the box.
NICENESS = 10
#: With nothing to check for this long the process ends, and its memory with it.
IDLE_SECONDS = 60
#: Live, a picture or a sound this far behind the other has stopped, and the check ends instead of
#: judging half a stream.
STOPPED_SECONDS = 30.0
#: A file is judged as far as its sound goes when its pictures run on this long without any: what
#: waits for the sound is memory.
FILE_SOUND_GONE_SECONDS = 600.0
#: Live, how long an answer waits for proof that the last picture is still the one on.
PATIENCE_SECONDS = 0.5
#: How often a file says how far it has got, in seconds of the file.
PROGRESS_EVERY = 60
STDERR_KEEP = 4096

NO_STREAM = 'The stream had no picture or no sound to check.'
PICTURE_STOPPED = 'The picture stopped.'
SOUND_STOPPED = 'The sound stopped.'
READ_FAILED = 'The stream could not be read.'


def load_image_model(path):
    import onnxruntime
    opts = onnxruntime.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    return onnxruntime.InferenceSession(path, opts, providers=['CPUExecutionProvider'])


class Pictures:
    """Splits ffmpeg's run of JPEGs and gives each the time ffmpeg printed for it."""

    def __init__(self):
        self._jpegs, self._lines, self._when = bytearray(), b'', []

    def times(self, data):
        *lines, self._lines = (self._lines + data).split(b'\n')
        for line in lines:
            _, found, when = line.partition(b'pts_time:')
            if found:
                self._when.append(float(when))

    def feed(self, data):
        self._jpegs += data

    def ready(self):
        """(when, JPEG) of each picture that is whole and has its time."""
        out = []
        while self._when:
            # Inside a JPEG an FF is always followed by a 00 or a restart mark, so this is its end.
            end = self._jpegs.find(b'\xff\xd9')
            if end < 0:
                break
            out.append((self._when.pop(0), bytes(self._jpegs[:end + 2])))
            del self._jpegs[:end + 2]
        return out


class Check:
    """One stream or file, on a thread of its own."""

    def __init__(self, sock, ask, models, net):
        self._sock, self._ask, self._models, self._net = sock, ask, models, net
        self._procs = []
        self._stopped = threading.Event()

    def _say(self, **what):
        try:
            self._sock.sendall(json.dumps(what).encode() + b'\n')
        except OSError:
            self._stopped.set()     # nobody is listening any more

    def _called_off(self):
        """Whether whoever asked for a file has hung up. Its socket brings nothing else."""
        if not self._stopped.is_set() and select.select([self._sock], [], [], 0)[0]:
            self._stopped.set()
        return self._stopped.is_set()

    def stop(self):
        self._stopped.set()
        for proc in list(self._procs):
            try:
                proc.kill()
            except OSError:
                pass  # already gone

    def run(self):
        ended = READ_FAILED
        try:
            self._say(hello=self._models.version)
            ended = self._live() if self._ask['kind'] == 'live' else self._file()
        except Exception as exc:
            log.exception('a check failed')
            ended = f'The commercial detector failed ({type(exc).__name__}).'
        finally:
            self.stop()
            for proc in self._procs:
                proc.wait()
            self._say(ended=ended)
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the other side closed first
            self._sock.close()

    def _spawn(self, cmd, **more):
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, **more)
        self._procs.append(proc)
        if self._stopped.is_set():
            proc.kill()
        return proc

    def _read(self, seconds, take, live):
        """Run ffmpeg and give `take` every second as it is ready. Why it ended, None for the end
        of the stream."""
        import numpy as np
        from PIL import Image
        import io
        import detector
        times_r, times_w = os.pipe()
        sound_r, sound_w = os.pipe()
        cmd = [part.replace('{times}', str(times_w)).replace('{sound}', str(sound_w)) for part in self._ask['decode']]
        try:
            proc = self._spawn(cmd, stdin=self._sock if live else subprocess.DEVNULL,
                               stderr=subprocess.PIPE,      # drained by the loop below
                               pass_fds=(times_w, sound_w))
        except OSError as exc:
            os.close(times_r)
            os.close(sound_r)
            log.warning('ffmpeg could not be started: %s', exc)
            return 'ffmpeg could not be started.'
        finally:
            os.close(times_w)
            os.close(sound_w)
        pictures, complaint, cut_short = Pictures(), b'', False
        pictured = heard = time.monotonic()
        fds = {proc.stdout.fileno(): 'jpeg', proc.stderr.fileno(): 'stderr', times_r: 'times', sound_r: 'sound'}
        try:
            with selectors.DefaultSelector() as wait:
                for fd in fds:
                    wait.register(fd, selectors.EVENT_READ)
                if not live:
                    wait.register(self._sock, selectors.EVENT_READ)     # _called_off()
                while any(fd in wait.get_map() for fd in fds):
                    for key, _ in wait.select(seconds.waits()):
                        if key.fileobj is self._sock:
                            self._stopped.set()
                            return None
                        data = os.read(key.fd, 1 << 18)
                        what = fds[key.fd]
                        if not data:
                            wait.unregister(key.fd)
                        elif what == 'jpeg':
                            pictures.feed(data)
                        elif what == 'times':
                            pictures.times(data)
                        elif what == 'sound':
                            heard = time.monotonic()
                            seconds.sound(data)
                        elif what == 'stderr':
                            complaint = (complaint + data)[-STDERR_KEEP:]
                    for when, jpeg in pictures.ready():
                        pictured = time.monotonic()
                        if live:
                            self._say(picture=round(when, 2))
                        im = Image.open(io.BytesIO(jpeg)).convert('RGB')
                        says = detector.described(self._net, [detector.for_image_model(im)])[0]
                        seconds.picture(when, says, np.asarray(im.convert('L')))
                    for second in seconds.ready():
                        take(*second)
                    if self._stopped.is_set():
                        return None
                    # By the clock as well: a burst of a stream may bring one well before the other.
                    behind, now = seconds.heard - (seconds.newest_picture or 0.0), time.monotonic()
                    if live and behind > STOPPED_SECONDS and now - pictured > STOPPED_SECONDS:
                        return PICTURE_STOPPED
                    if live and -behind > STOPPED_SECONDS and now - heard > STOPPED_SECONDS:
                        return SOUND_STOPPED
                    if not live and -behind > FILE_SOUND_GONE_SECONDS:
                        log.warning('the sound ends at %.0f s, so nothing after it was checked', seconds.heard)
                        cut_short = True
                        proc.kill()
                        break
            for second in seconds.ready(end=True):
                take(*second)
        finally:
            os.close(times_r)
            os.close(sound_r)
            proc.stdout.close()
            proc.stderr.close()
        code = proc.wait()
        if complaint:
            log.info('ffmpeg said: %s', complaint.decode('utf-8', 'replace').strip())
        if not seconds.n:
            return NO_STREAM
        return READ_FAILED if code and not cut_short else None

    def _live(self):
        import detector
        judge = detector.Live(self._models)

        def tell(answers):
            for n, state, share in answers:
                self._say(second=n, **{'is': detector.NAMES[state]}, share=[round(float(s), 3) for s in share])
        why = self._read(detector.Seconds(PATIENCE_SECONDS), lambda *second: tell(judge.add(*second)), True)
        tell(judge.finish())
        return why

    def _file(self):
        import detector
        judge, seconds = detector.Whole(self._models), detector.Seconds()

        def take(*second):
            judge.add(*second)
            if seconds.n % PROGRESS_EVERY == 0:
                self._say(progress=seconds.n)
        why = self._read(seconds, take, False)
        if why or self._called_off() or not seconds.n:
            return why
        said = judge.finish()
        found = [[self._join(t, judge.level, seconds.n) for t in edges]
                 for edges in detector.spans(said == detector.AD)]
        if not self._called_off():
            self._say(done={'breaks': found, 'side_by_side': detector.spans(said == detector.SIDE),
                            'seconds': seconds.n, 'version': self._models.version})
        return None

    def _join(self, t, level, length):
        """The exact join nearest a break's edge, which needs every frame around it. The very start
        and end of the file are no join."""
        import numpy as np
        import detector
        if t <= 0 or t >= length or self._called_off():
            return t
        start = max(0, int(t - detector.SNAP_REACH) - 1)
        cmd = [part.replace('{start}', str(start)).replace(
                   '{frames}', str((int(2 * detector.SNAP_REACH) + 3) * detector.SNAP_FPS))
               for part in self._ask['snap']]
        proc = self._spawn(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        data = proc.communicate()[0]
        size = detector.SNAP_W * detector.SNAP_H
        frames = np.frombuffer(data[:len(data) // size * size], np.uint8).reshape(-1, size)
        if not len(frames):
            log.warning('no picture could be read around %s s, so that edge stays where it is', t)
            return t
        change, bright = detector.frame_numbers(frames)
        return detector.snap(t, change, bright, level[start * 10:(start + 12) * 10], start)


def serve(control, load=load_image_model):
    """Take checks from the service until it goes away, or until there has been nothing to do for
    IDLE_SECONDS."""
    import detector
    first = control.recv(65536)
    if not first:
        return
    first = json.loads(first)
    models, net = detector.Models(first['models']), load(first['image_model'])
    checks = {}
    control.settimeout(1.0)
    quiet = time.monotonic()
    try:
        while True:
            checks = {c: t for c, t in checks.items() if t.is_alive()}
            if checks:
                quiet = time.monotonic()
            elif time.monotonic() - quiet > IDLE_SECONDS:
                return
            try:
                data, fds, _, _ = socket.recv_fds(control, 65536, 1)
            except socket.timeout:
                continue
            if not data:
                return
            check = Check(socket.socket(fileno=fds[0]), json.loads(data), models, net)
            thread = threading.Thread(target=check.run, name='commercials-check', daemon=True)
            checks[check] = thread
            thread.start()
    finally:
        for check in checks:
            check.stop()
        for thread in checks.values():
            thread.join(5)


def main(load=load_image_model):
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format='%(levelname)s %(message)s')
    # Ctrl+C in a terminal reaches the whole group; ChannelBin ends this process, not the keyboard.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    os.nice(NICENESS)
    control = socket.socket(fileno=os.dup(0))
    serve(control, load)


if __name__ == '__main__':
    main()
