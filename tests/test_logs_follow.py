"""The live log view follows the log the way the history load reads it: a whole multi-line
entry in one frame, and the file again after a rollover (dev/docs/BUGS.md 2026-12-22 @ 10:52:24 AM ET).

`_follow_log` is driven with a scripted `sleep`, so each idle pass of its loop runs the next
step (a write to the file) instead of waiting, and the run ends when the script does.
"""
import json
import logging
import logging.handlers
import os
import tempfile
import unittest

from app.routes.logs import _follow_log

HEADER = '2026-12-22 10:00:00,123 [ERROR] app.recorder: boom'
FORMAT = '%(asctime)s [%(levelname)s] %(name)s: %(message)s'


class _Done(Exception):
    pass


def _follow(path, steps):
    """The data frames `_follow_log` yields while `steps` run, one per idle pass."""
    script = list(steps)

    def sleep(_seconds):
        if not script:
            raise _Done
        script.pop(0)()

    frames = []
    try:
        for frame in _follow_log(path, sleep=sleep):
            if frame.startswith('data: '):
                frames.append(json.loads(frame[len('data: '):]))
    except _Done:
        pass
    return frames


class _LogFile(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, 'dvr.log')
        with open(self.path, 'w') as fh:
            fh.write('2026-12-22 09:00:00,000 [INFO] app: before the view opened\n')

    def append(self, text):
        def step():
            with open(self.path, 'a') as fh:
                fh.write(text)
        return step


class ContinuationLineTests(_LogFile):
    def test_a_traceback_arrives_as_part_of_its_entry(self):
        frames = _follow(self.path, [
            self.append(HEADER + '\nTraceback (most recent call last):\n  File "x.py", line 3\n'
                        'ValueError: nope\n'),
            lambda: None,
        ])
        self.assertEqual(len(frames), 1, frames)
        self.assertEqual(frames[0]['message'].splitlines(),
                         ['boom', 'Traceback (most recent call last):', '  File "x.py", line 3',
                          'ValueError: nope'])

    def test_a_second_entry_ends_the_first(self):
        frames = _follow(self.path, [
            self.append(HEADER + '\n  detail\n2026-12-22 10:00:01,000 [INFO] app: next\n'),
            lambda: None,
        ])
        self.assertEqual([f['message'] for f in frames], ['boom\n  detail', 'next'])

    def test_a_line_still_being_written_waits_for_its_end(self):
        frames = _follow(self.path, [
            self.append(HEADER[:30]),
            self.append(HEADER[30:] + '\n'),
            lambda: None,
        ])
        self.assertEqual([f['message'] for f in frames], ['boom'])


    def test_the_rest_of_an_entry_that_arrives_late_is_not_lost(self):
        # A very long entry can reach the file in two writes with a pass between them.
        frames = _follow(self.path, [
            self.append(HEADER + '\nTraceback (most recent call last):\n'),
            self.append('  File "x.py", line 3\nValueError: nope\n'),
            lambda: None,
        ])
        self.assertEqual(len(frames), 2, frames)
        self.assertEqual((frames[1]['ts'], frames[1]['level'], frames[1]['source']),
                         (frames[0]['ts'], frames[0]['level'], frames[0]['source']))
        self.assertEqual(frames[1]['message'], '  File "x.py", line 3\nValueError: nope')

    def test_a_character_split_across_two_writes_is_read_whole(self):
        encoded = (HEADER + ' caf\u00e9\n').encode('utf-8')
        cut = encoded.index('\u00e9'.encode('utf-8')) + 1   # between the two bytes of the e-acute

        def write(chunk):
            def step():
                with open(self.path, 'ab') as fh:
                    fh.write(chunk)
            return step

        frames = _follow(self.path, [write(encoded[:cut]), write(encoded[cut:]), lambda: None])
        self.assertEqual([f['message'] for f in frames], ['boom caf\u00e9'])


class RolloverTests(_LogFile):
    def test_the_view_keeps_following_after_the_log_rolls_over(self):
        logger = logging.getLogger('test_logs_follow.rollover')
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.handlers.RotatingFileHandler(self.path, maxBytes=300, backupCount=1)
        handler.setFormatter(logging.Formatter(FORMAT))
        logger.addHandler(handler)
        self.addCleanup(lambda: (logger.removeHandler(handler), handler.close()))

        def fill_until_rolled():
            for i in range(20):
                logger.info('filler %02d %s', i, 'x' * 30)
            self.assertTrue(os.path.exists(self.path + '.1'), 'the log never rolled over')

        frames = _follow(self.path, [
            fill_until_rolled,
            lambda: logger.info('after the rollover'),
            lambda: None,
        ])
        self.assertIn('after the rollover', [f['message'] for f in frames])

    def test_a_log_cut_shorter_is_followed_from_its_start(self):
        frames = _follow(self.path, [
            self.append('2026-12-22 10:00:00,000 [INFO] app: a long first line ' + 'y' * 80 + '\n'),
            lambda: open(self.path, 'w').close(),
            self.append('2026-12-22 10:00:05,000 [INFO] app: new\n'),
            lambda: None,
        ])
        self.assertEqual(frames[-1]['message'], 'new')


if __name__ == '__main__':
    unittest.main()
