"""Finding commercials: the detector's own arithmetic, the process that runs it, and ChannelBin's
side of that process (app/commercials/, dev/docs/DESIGN-commercials.md).

The image model is 89 MB and is not in the repository, so the process under test is the real
worker.py with a stand-in for that one part (STAND_IN). Everything else is real: ffmpeg, the
sockets, the trained models that ship."""
import ast
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import numpy as np

from app import proc_utils
from app.commercials import detector, image_model, service, worker
from tests.support import clips

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = {'ffmpeg': {'path': 'ffmpeg'}}
WAIT = 30

#: worker.py with an image model that costs nothing: what it says depends on the picture alone.
STAND_IN = '''
import sys
sys.path[0] = %r
import numpy as np
import worker

class Input:
    name = 'x'

class Net:
    def get_inputs(self):
        return [Input]
    def run(self, _, given):
        flat = given['x'].reshape(len(given['x']), -1)
        return [np.stack([flat[:, i::512].mean(1) for i in range(512)], 1) + 0.01]

worker.IDLE_SECONDS = 60
%s
worker.main(lambda path: Net())
'''


def _clip(folder):
    """45 s of moving picture and a tone, a keyframe every 2 s, its colors turned over from exactly
    17 s to 30.4 s. And the same without most of its sound, and without most of its picture.
    And 12 s at a channel's own rate, with pictures sent out of order as channels send them, and 30 s
    with a keyframe only every 8."""
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=10:d=45',
                    '-f', 'lavfi', '-i', 'sine=440:d=45', '-vf', "negate=enable='between(t,17,30.35)'", '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '20',
                    '-c:a', 'aac', '-shortest', os.path.join(folder, 'clip.ts')], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=30:d=12',
                    '-f', 'lavfi', '-i', 'sine=440:d=12', '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '60', '-bf', '3',
                    '-c:a', 'aac', os.path.join(folder, 'channel.ts')], check=True)
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=10:d=30',
                    '-f', 'lavfi', '-i', 'sine=440:d=30', '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '80',
                    '-c:a', 'aac', os.path.join(folder, 'rare.ts')], check=True)
    for name, short in (('no-sound', 'a'), ('no-picture', 'v')):
        long = {'a': 'v', 'v': 'a'}[short]
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', os.path.join(folder, 'clip.ts'), '-t', '10',
                        '-i', os.path.join(folder, 'clip.ts'), '-map', f'0:{long}', '-map', f'1:{short}', '-c', 'copy',
                        os.path.join(folder, f'{name}.ts')], check=True)


def _seconds(n, seed=0):
    """n seconds of made-up pictures and sound that change every 40 s."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        if i % 40 == 0:
            says = rng.normal(size=512).astype(np.float32)
            says /= np.linalg.norm(says)
            gray = rng.integers(0, 255, (detector.PICTURE_H // 8, detector.PICTURE_W // 8), np.uint8)
            loud = rng.uniform(-50, -10)
        out.append((says, gray, (loud + rng.normal(size=(10, 2 + detector.BANDS))).astype(np.float32)))
    return out


def _live(seconds):
    judge = detector.Live(MODELS)
    answers = [judge.add(*s) for s in seconds]
    return answers, judge.finish()


MODELS = detector.Models()


class LiveTests(unittest.TestCase):

    def test_every_second_is_answered_once_exactly_twelve_later(self):
        answers, last = _live(_seconds(100))
        self.assertEqual(detector.AHEAD, 12)
        self.assertEqual([[a[0] for a in got] for got in answers], [[] if i < 12 else [i - 12] for i in range(100)])
        self.assertEqual([a[0] for a in last], list(range(88, 100)))

    def test_an_answer_never_changes_with_what_comes_after_its_twelve_seconds(self):
        one, two = _seconds(200), _seconds(400, seed=5)
        same, other = _live(one)[0], _live(one[:150] + two[:50])[0]
        for i in range(150):
            np.testing.assert_array_equal(same[i][0][2] if same[i] else 0, other[i][0][2] if other[i] else 0)

    def test_what_it_keeps_stops_growing(self):
        with mock.patch.multiple(detector, USUAL=60, FAR=180, NEAR=20):
            judge = detector.Live(MODELS)
            sizes = []
            for i, second in enumerate(_seconds(1500)):
                judge.add(*second)
                if i in (1199, 1499):
                    sizes.append([len(t._rows) for t in tails(judge)])
                    self.assertLessEqual(len(judge._logo._blocks), detector.REACH)
                    self.assertLessEqual(len(judge._runs._waiting), detector.LOOK)
        for t, held in zip(tails(judge), sizes[1]):
            self.assertLess(held, 2 * t._keep)

    def test_it_reads_a_join_as_it_was_taught_to(self):
        # The third stage is taught on whole recordings at once, and live it has only a few seconds of each.
        seconds, judge, looked = _seconds(150), detector.Live(MODELS), []
        kept = {'_votes': [], '_first': [], '_pics': [], '_low': []}
        for name, rows in kept.items():
            tail = getattr(judge, name)
            tail.add = lambda row, rows=rows, add=tail.add: (rows.append(row), add(row))
        real = detector.third_look
        with mock.patch.object(detector, 'third_look', lambda *a: looked.append(real(*a)) or looked[-1]):
            for second in seconds:
                judge.add(*second)
            judge.finish()
        whole = real(np.arange(150), *(np.array(rows) for rows in kept.values()))
        np.testing.assert_allclose(np.concatenate(looked), whole, atol=1e-5)


def tails(judge):
    return [t for t in vars(judge).values() if isinstance(t, detector._Tail)]


class JoinsTests(unittest.TestCase):

    def test_a_break_starts_when_it_is_sure_and_holds_until_it_is_sure_of_the_show(self):
        joins = detector.Joins()
        likely = [0.5, 0.7, *[0.3] * 12, 0.1, 0.5]
        self.assertEqual([joins.add(np.array([0.5, 0.5, 0]), ad)[0] for ad in likely],
                         [detector.SHOW, *[detector.AD] * 13, detector.SHOW, detector.SHOW])

    def test_the_sound_does_not_flick(self):
        joins = detector.Joins()
        likely = [0.7, 0.1, 0.7, 0.1, 0.04, 0.8, 0.95]
        self.assertEqual([joins.add(np.array([0.5, 0.5, 0]), ad)[0] for ad in likely],
                         [*[detector.AD] * 4, detector.SHOW, detector.SHOW, detector.AD])

    def test_an_ad_beside_the_show_is_still_told_from_the_show(self):
        state, share = detector.Joins().add(np.array([0.1, 0.5, 0.4]), 0.2)
        self.assertEqual(state, detector.SIDE)
        np.testing.assert_allclose(share, [0.16, 0.2, 0.64])


class WholeTests(unittest.TestCase):

    def test_every_second_has_a_state(self):
        judge = detector.Whole(MODELS)
        for second in _seconds(1300):       # past the point where the logo's answers start to come
            judge.add(*second)
        said = judge.finish()
        self.assertEqual(len(said), 1300)
        self.assertLessEqual(set(said.tolist()), set(detector.STATES))
        self.assertEqual(len(judge.level), 13000)

    def test_an_empty_file_has_none(self):
        self.assertEqual(len(detector.Whole(MODELS).finish()), 0)


class SecondsTests(unittest.TestCase):
    TENTH = b'\0' * (detector.HOP * 4)

    def test_a_second_takes_the_last_picture_that_began_before_it_ended(self):
        seconds = detector.Seconds()
        for when in (0.4, 2.3, 4.6, 6.6):
            seconds.picture(when, when, None)
        seconds.sound(self.TENTH * 62)
        self.assertEqual([s[0] for s in seconds.ready()], [0.4, 0.4, 2.3, 2.3, 4.6, 4.6])

    def test_a_file_waits_for_proof_and_live_waits_only_so_long(self):
        now = [0.0]
        for patience, after in ((None, 0), (0.5, 3)):
            seconds = detector.Seconds(patience, clock=lambda: now[0])
            seconds.picture(0.0, 'a', None)
            seconds.sound(self.TENTH * 32)
            self.assertEqual(len(seconds.ready()), 0)
            got = 0
            for _ in range(3):
                now[0] += 0.6
                got += len(seconds.ready())
            self.assertEqual(got, after, patience)
            self.assertEqual(len(seconds.ready(end=True)), 3 - after)

    def test_nothing_is_answered_before_there_is_a_picture(self):
        seconds = detector.Seconds(0.0)
        seconds.sound(self.TENTH * 32)
        self.assertEqual(seconds.ready(), [])


class SnapTests(unittest.TestCase):

    def test_an_edge_goes_to_the_nearest_join_and_stays_without_one(self):
        change, bright, level = np.zeros(330), np.ones(330), np.full(110, -20.0)
        self.assertEqual(detector.snap(105.0, change, bright, level, 100), 105.0)
        change[60] = change[240] = 50       # at 102.0 and 108.0
        self.assertEqual(detector.snap(104.0, change, bright, level, 100), 102.0)
        self.assertEqual(detector.snap(107.0, change, bright, level, 100), 108.0)
        self.assertEqual(detector.snap(113.0, change, bright, level, 100), 113.0)


class PicturesTests(unittest.TestCase):

    def test_pictures_split_anywhere_keep_their_own_times(self):
        jpegs = [b'\xff\xd8' + bytes([i]) * 50 + b'\xff\x00\xff\xd9' for i in range(1, 5)]
        times = b''.join(b'frame:%d pts:1 pts_time:%d.5\nkeyframe=1\n' % (i, i) for i in range(4))
        pictures, got = worker.Pictures(), []
        data = b''.join(jpegs)
        for i in range(0, max(len(data), len(times)), 7):
            pictures.feed(data[i:i + 7])
            pictures.times(times[i:i + 7])
            got += pictures.ready()
        self.assertEqual(got, [(i + 0.5, jpeg) for i, jpeg in enumerate(jpegs)])


class ProcessTests(unittest.TestCase):
    """The real process and the real ffmpeg."""

    @classmethod
    def setUpClass(cls):
        cls.folder = clips.shared('commercials', _clip)
        cls.clip = os.path.join(cls.folder, 'clip.ts')
        with open(cls.clip, 'rb') as f:
            cls.stream = f.read()

    def setUp(self):
        self._worker()
        self.addCleanup(service.shutdown)

    def _worker(self, more=''):
        code = STAND_IN % (os.path.join(HERE, 'app', 'commercials'), more)
        patch = mock.patch.object(service, 'WORKER', [sys.executable, '-c', code])
        patch.start()
        self.addCleanup(patch.stop)

    def _open(self, **more):
        answers = []
        check = service.open_live(CFG, 'test', lambda *a: answers.append(a), **more)
        self.addCleanup(check.close)
        return check, answers

    def _wait(self, what):
        end = time.monotonic() + WAIT
        while not what():
            self.assertLess(time.monotonic(), end, 'nothing came of it in time')
            time.sleep(0.02)

    @staticmethod
    def _ffmpegs():
        me = service._worker.proc.pid
        return subprocess.run(['pgrep', '-P', str(me)], capture_output=True, text=True).stdout.split()

    def test_a_live_stream_is_answered_second_by_second(self):
        ended = []
        check, answers = self._open(on_end=ended.append)
        for a in range(0, len(self.stream), 50000):
            self.assertTrue(check.feed(self.stream[a:a + 50000]))
        check.end_of_stream()
        self.assertTrue(check.over.wait(WAIT))
        self.assertEqual([a[0] for a in answers], list(range(len(answers))))
        self.assertGreaterEqual(len(answers), 44)
        self.assertLessEqual({a[1] for a in answers}, {service.SHOW, service.AD, service.AD_BESIDE_SHOW})
        self.assertIsNone(check.ended)
        self.assertEqual(check.version, MODELS.version)
        self._wait(lambda: ended == [None])
        self.assertFalse(check.feed(b'more'))

    def test_a_live_picture_comes_before_the_next_keyframe_does(self):
        """dev/docs/BUGS.md 2026-12-31 @ 09:34:50 PM: with keyframes alone ffmpeg held each picture
        until as many more keyframes had come as the stream sends pictures out of order."""
        channel = os.path.join(self.folder, 'channel.ts')
        said = []
        check, _ = self._open(on_picture=said.append)
        with open(channel, 'rb') as f:
            # Up to the keyframe after the fifth, and no end: nothing more has come.
            check.feed(f.read(self._keyframes(channel)[5]))
        self._wait(lambda: len(said) == 5)
        self.assertEqual([round(a) for a in said], [0, 2, 4, 6, 8])

    def test_a_live_answer_does_not_wait_for_the_next_lump_of_the_stream(self):
        """dev/docs/BUGS.md 2026-12-31 @ 09:34:50 PM: channels come in lumps, and with nothing new
        coming the process slept on answers it had only to wait half a second for."""
        rare = os.path.join(self.folder, 'rare.ts')
        check, answers = self._open()
        with open(rare, 'rb') as f:
            check.feed(f.read(self._keyframes(rare)[3]))
        # Up to just before the keyframe at 24 s, so seven seconds have only the one at 16 s to go by.
        self._wait(lambda: len(answers) >= 22 - detector.AHEAD)

    @staticmethod
    def _keyframes(path):
        """Where in the file each keyframe begins."""
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries', 'packet=pos,flags',
                              '-of', 'csv=p=0', path], capture_output=True, text=True, check=True).stdout
        return [int(line.split(',')[0]) for line in out.split() if 'K' in line.split(',')[1]]

    def test_live_and_a_file_are_given_the_same_pictures(self):
        """The packets let through to push each keyframe's picture out leave none of their own."""
        channel = os.path.join(self.folder, 'channel.ts')
        given = []
        for path in (None, channel):
            cmd = proc_utils.build_ad_check_cmds(CFG, path)[0]
            cmd = [part.replace('pipe\\:{times}', '/dev/null') for part in cmd[:cmd.index('pipe:1') + 1]]
            with open(channel, 'rb') as f:
                given.append(subprocess.run(cmd, stdin=f, capture_output=True, check=True).stdout)
        self.assertEqual(given[0].count(b'\xff\xd8\xff'), 6)
        self.assertEqual(given[0], given[1])

    def test_whoever_asks_the_same_stream_gets_the_same_answers(self):
        checks = [self._open() for _ in range(2)]
        for check, _ in checks:
            check.feed(self.stream)
            check.end_of_stream()
        for check, _ in checks:
            self.assertTrue(check.over.wait(WAIT))
        self.assertEqual([a[:2] for a in checks[0][1]], [a[:2] for a in checks[1][1]])

    def test_a_file_gives_its_breaks(self):
        check = service.check_file(CFG, self.clip, 'test')
        self.assertTrue(check.over.wait(WAIT))
        self.assertIsNone(check.ended)
        self.assertEqual(set(check.found), {'breaks', 'side_by_side', 'seconds', 'version'})
        self.assertGreaterEqual(check.found['seconds'], 44)

    #: A detector that says second 15 to 32 of the clip is an ad.
    ONE_BREAK = """
import detector
detector.Whole.finish = lambda self: np.array([int(15 <= i < 32) for i in range(len(self._says))])
"""

    def test_the_edges_of_a_break_go_to_the_exact_join(self):
        self._worker(self.ONE_BREAK)
        check = service.check_file(CFG, self.clip, 'test')
        self.assertTrue(check.over.wait(WAIT))
        (start, end), = check.found['breaks']
        self.assertAlmostEqual(start, 17.0, delta=0.11)
        self.assertAlmostEqual(end, 30.4, delta=0.11)

    def test_a_file_closed_while_it_is_judged_starts_nothing_more(self):
        flag = os.path.join(tempfile.mkdtemp(dir=self.folder), 'flag')
        self._worker(self.ONE_BREAK + f"""
import time
judged = detector.Whole.finish
def finish(self):
    open({flag!r}, 'w').close()
    time.sleep(1)
    return judged(self)
detector.Whole.finish = finish
joined = worker.Check._spawn
def spawn(self, cmd, **more):
    if 'gray' in ' '.join(cmd):
        open({flag!r} + '-joined', 'w').close()
    return joined(self, cmd, **more)
worker.Check._spawn = spawn
""")
        check = service.check_file(CFG, self.clip, 'test')
        self._wait(lambda: os.path.exists(flag))
        check.close()
        self.assertTrue(check.over.wait(WAIT))
        time.sleep(1.5)
        self.assertFalse(os.path.exists(flag + '-joined'))

    def test_half_a_stream_ends_the_check_and_says_which_half(self):
        self._worker('worker.STOPPED_SECONDS = 2')
        for name, why in (('no-sound', 'The sound stopped.'), ('no-picture', 'The picture stopped.')):
            check, _ = self._open()
            with open(os.path.join(self.folder, f'{name}.ts'), 'rb') as f:
                data = f.read()
            # Slower than it can be read, as a channel comes, and never ended.
            for a in range(0, len(data), len(data) // 60 + 1):
                check.feed(data[a:a + len(data) // 60 + 1])
                if check.over.wait(0.1):
                    break
            self.assertTrue(check.over.wait(WAIT))
            self.assertEqual(check.ended, why)

    def test_its_ffmpeg_dying_is_not_the_end_of_the_stream(self):
        check, _ = self._open()
        check.feed(self.stream)
        self._wait(lambda: service._worker and self._ffmpegs())
        for pid in self._ffmpegs():
            os.kill(int(pid), 9)
        self.assertTrue(check.over.wait(WAIT))
        self.assertTrue(check.ended)

    def test_what_the_process_complains_of_reaches_the_log(self):
        self._worker('worker.Check._live = lambda self: 1 / 0')
        with self.assertLogs('app.commercials.service', 'WARNING') as logged:
            check, _ = self._open()
            self.assertTrue(check.over.wait(WAIT))
            self._wait(lambda: 'ZeroDivisionError: division by zero' in '\n'.join(logged.output))
        self.assertIn('ZeroDivisionError', check.ended)

    def test_closed_before_it_began_it_is_not_handed_over_again(self):
        self._worker('import time; time.sleep(1)')
        with mock.patch.object(service, '_hand_over', wraps=service._hand_over) as hand_over:
            check, _ = self._open()
            self._wait(lambda: check._sock)
            check.close()
            self.assertTrue(check.over.wait(WAIT))
        self.assertEqual(hand_over.call_count, 1)

    def test_a_file_that_cannot_be_read_says_so(self):
        check = service.check_file(CFG, self.clip + '.none', 'test')
        self.assertTrue(check.over.wait(WAIT))
        self.assertIsNone(check.found)
        self.assertTrue(check.ended)

    def test_closing_ends_its_ffmpeg_and_leaves_the_others(self):
        one, _ = self._open()
        two, answers = self._open()
        self._wait(lambda: service._worker and len(self._ffmpegs()) == 2)
        one.close()
        self.assertTrue(one.over.wait(WAIT))
        self.assertEqual(one.ended, service.ENDED_CLOSED)
        self._wait(lambda: len(self._ffmpegs()) == 1)
        two.feed(self.stream)
        self._wait(lambda: answers)

    def test_closing_a_file_ends_its_ffmpeg(self):
        with mock.patch('app.proc_utils.build_ad_check_cmds', return_value=(['sleep', '600'], [])):
            check = service.check_file(CFG, self.clip, 'test')
        self._wait(lambda: service._worker and self._ffmpegs())
        check.close()
        self.assertTrue(check.over.wait(WAIT))
        self._wait(lambda: not self._ffmpegs())

    def test_the_process_dying_ends_the_check_and_the_next_one_starts_another(self):
        check, _ = self._open()
        # With its ffmpeg running: it outlives the kill, holding the check's socket.
        self._wait(lambda: service._worker and self._ffmpegs())
        dead, orphans = service._worker.proc, self._ffmpegs()
        dead.kill()
        self.assertTrue(check.over.wait(WAIT))
        self._wait(lambda: not any(os.path.exists(f'/proc/{pid}') for pid in orphans))
        self.assertEqual(check.ended, service.ENDED_STOPPED)
        self.assertFalse(check.feed(self.stream))
        again, answers = self._open()
        again.feed(self.stream)
        self._wait(lambda: answers)
        self.assertIsNot(service._worker.proc, dead)

    def test_a_stopped_process_never_holds_up_the_caller(self):
        import signal
        check, _ = self._open()
        self._wait(lambda: check.version)
        os.kill(service._worker.proc.pid, signal.SIGSTOP)
        for pid in self._ffmpegs():
            os.kill(int(pid), signal.SIGSTOP)
        chunk, slowest = b'\0' * (1 << 20), 0.0
        for _ in range(128):
            began = time.monotonic()
            taken = check.feed(chunk)
            slowest = max(slowest, time.monotonic() - began)
            if not taken:
                break
        self.assertFalse(taken)
        self.assertLess(slowest, 1.0)
        self.assertTrue(check.over.wait(WAIT))
        self.assertEqual(check.ended, service.ENDED_SLOW)
        self.assertEqual(check._pending_bytes, 0)
        with mock.patch.object(service, 'STOP_SECONDS', 0.2):
            for pid in self._ffmpegs():
                os.kill(int(pid), signal.SIGKILL)
            service.shutdown()

    def test_shutdown_ends_the_process_and_its_ffmpegs(self):
        check, _ = self._open()
        self._wait(lambda: service._worker and self._ffmpegs())
        proc, pids = service._worker.proc, self._ffmpegs()
        service.shutdown()
        self.assertEqual(proc.poll(), 0)
        self.assertTrue(check.over.wait(WAIT))
        for pid in pids:
            self.assertFalse(os.path.exists(f'/proc/{pid}'), 'its ffmpeg is still there')

    def test_with_nothing_to_do_it_leaves_and_comes_back_when_asked(self):
        self._worker('worker.IDLE_SECONDS = 0.5')
        check, _ = self._open()
        self._wait(lambda: check.version)
        proc = service._worker.proc
        check.close()
        self._wait(lambda: proc.poll() == 0)
        self._worker()
        _again, answers = self._open()
        _again.feed(self.stream)
        self._wait(lambda: answers)

    def test_handed_to_a_process_that_is_just_leaving_it_goes_to_a_new_one(self):
        flag = os.path.join(tempfile.mkdtemp(dir=self.folder), 'left')
        # The first process leaves the moment a check is handed to it; the next one stays.
        self._worker(f"""
import os
if not os.path.exists({flag!r}):
    open({flag!r}, 'w').close()
    worker.Check.run = lambda self: os._exit(0)
""")
        check, answers = self._open()
        check.feed(self.stream)
        self._wait(lambda: answers or check.over.is_set())
        self.assertIsNone(check.ended)
        self.assertTrue(answers)

    def test_a_callback_that_fails_does_not_end_the_check(self):
        def fails(*_):
            raise ValueError('test')
        with self.assertLogs('app.commercials.service', 'ERROR'):
            check = service.open_live(CFG, 'test', fails)
            self.addCleanup(check.close)
            check.feed(self.stream)
            check.end_of_stream()
            self.assertTrue(check.over.wait(WAIT))
        self.assertIsNone(check.ended)


class NothingStartsByItselfTests(unittest.TestCase):

    def test_importing_it_starts_nothing(self):
        self.assertIsNone(service._worker)

    def test_the_process_never_imports_the_app(self):
        for name in ('detector.py', 'worker.py'):
            with open(os.path.join(HERE, 'app', 'commercials', name)) as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0, name)
                    self.assertNotEqual((node.module or '').split('.')[0], 'app', name)
                elif isinstance(node, ast.Import):
                    self.assertNotIn('app', [a.name.split('.')[0] for a in node.names], name)


class _Answer:
    def __init__(self, data):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        f = io.BytesIO(self._data)
        return iter(lambda: f.read(7), b'')


class ImageModelTests(unittest.TestCase):

    def setUp(self):
        import hashlib
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.good = b'the image model, all of it'
        patch = mock.patch.multiple(image_model, FOLDER=os.path.join(folder.name, 'models'), SIZE=len(self.good),
                                    SHA256=hashlib.sha256(self.good).hexdigest())
        patch.start()
        self.addCleanup(patch.stop)

    def _fetch(self, data):
        with mock.patch.object(image_model.requests, 'get', return_value=_Answer(data)) as get:
            return image_model.download(), get.call_count

    def test_it_is_fetched_once_and_kept(self):
        self.assertEqual(image_model.problem(), image_model.NOT_HERE)
        self.assertEqual(self._fetch(self.good), (None, 1))
        self.assertIsNone(image_model.problem())
        self.assertEqual(self._fetch(self.good), (None, 0))
        self.assertEqual(os.listdir(image_model.FOLDER), [image_model.NAME])

    def test_anything_else_is_refused_and_nothing_is_left(self):
        for data in (self.good[:-1], self.good + b'x', self.good[::-1]):
            with self.assertLogs('app.commercials.image_model', 'ERROR'):
                self.assertEqual(self._fetch(data), (image_model.NOT_IT, 1))
            self.assertEqual(os.listdir(image_model.FOLDER), [])

    def test_a_failed_download_is_a_sentence(self):
        import requests
        with mock.patch.object(image_model.requests, 'get', side_effect=requests.ConnectionError('refused')):
            why = image_model.download()
        self.assertIn('github.com', why)
        self.assertNotIn('refused', why)
        self.assertEqual(os.listdir(image_model.FOLDER), [])


if __name__ == '__main__':
    unittest.main()
