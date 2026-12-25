"""`json_numbers.is_whole()` is the one test for "this JSON value is a whole number".

Python's `bool` is an `int`, so a bare `isinstance(value, int)` lets `true` through as 1, and
each place that read a number from a request body or a stored answer spelled the pair of
checks for itself, in two orders, at about thirty sites (dev/changelog/2312). These hold the
helper's answer and that no file under app/ grows the inline pair again.

  python3 -m unittest tests.test_json_whole_numbers
"""
import os
import re
import unittest

from app.json_numbers import is_whole

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: The inline pair, either way round: `isinstance(x, bool) or not isinstance(x, int)` and
#: `isinstance(x, int) and not isinstance(x, bool)`.
_INLINE = re.compile(r'isinstance\(([^,()]+), bool\) or not isinstance\(\1, int\)'
                     r'|isinstance\(([^,()]+), int\) and not isinstance\(\2, bool\)'
                     r'|not isinstance\(([^,()]+), bool\) and isinstance\(\3, int\)')
#: json_numbers.py is the helper; pip_channels.py imports nothing from the request layer and
#: says so beside its own bound (REF_MAX).
_ALLOWED = {'app/json_numbers.py', 'app/pip_channels.py'}


class IsWholeTests(unittest.TestCase):
    def test_whole_numbers_count(self):
        for value in (0, 1, -7, 2 ** 70):
            self.assertTrue(is_whole(value), value)

    def test_booleans_never_count(self):
        self.assertFalse(is_whole(True))
        self.assertFalse(is_whole(False))

    def test_nothing_else_counts(self):
        for value in (None, 1.0, '1', [1], {'a': 1}):
            self.assertFalse(is_whole(value), repr(value))


class NoInlineWholeNumberCheckTests(unittest.TestCase):
    def test_no_file_under_app_spells_the_pair_inline(self):
        found = []
        for dirpath, _dirs, files in os.walk(os.path.join(ROOT, 'app')):
            for name in files:
                if not name.endswith('.py'):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, name), ROOT)
                if rel in _ALLOWED:
                    continue
                with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
                    for number, line in enumerate(fh, 1):
                        if _INLINE.search(line):
                            found.append(f'{rel}:{number}')
        self.assertEqual(found, [], 'use json_numbers.is_whole() instead of the inline pair')


if __name__ == '__main__':
    unittest.main()
