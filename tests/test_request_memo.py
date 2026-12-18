"""One read per request for what every row of a page asks (app/request_memo.py).

dev/docs/BUGS.md 2026-12-18 02:28 PM: the Channel groups list read the settings 2,146 times a
load, because every "last tested" time it formatted asked tz_utils for the display timezone
and the clock format, and each of those called load_config().
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.iocount import IOCounter  # noqa: E402
from app import config as config_mod, request_memo, tz_utils  # noqa: E402


class RequestMemoTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_once_reads_once_inside_a_request_and_every_time_outside_one(self):
        calls = []

        def read():
            calls.append(1)
            return len(calls)
        self.assertEqual([request_memo.once('k', read), request_memo.once('k', read)], [1, 2])
        with self.t.app.test_request_context('/'):
            self.assertEqual([request_memo.once('k', read), request_memo.once('k', read)], [3, 3])
            self.assertEqual(request_memo.once('other', read), 4)
        with self.t.app.test_request_context('/'):
            self.assertEqual(request_memo.once('k', read), 5, 'a second request reads again')

    def test_a_thousand_formatted_times_in_one_request_read_the_settings_once_each(self):
        when = datetime(2026, 12, 18, 12, 0)
        with self.t.app.test_request_context('/'):
            with IOCounter() as c:
                out = {tz_utils.format_local(when, 'short_datetime') for _ in range(1000)}
        self.assertEqual(len(out), 1)
        # The timezone and the clock format: two settings, one read each.
        self.assertEqual(c.config_reads, 2)

    def test_outside_a_request_every_ask_reads_the_settings(self):
        """A background thread has no request to bound it, and a settings change must reach it."""
        with IOCounter() as c:
            tz_utils.get_display_tz()
            tz_utils.get_display_tz()
        self.assertEqual(c.config_reads, 2)

    def test_a_save_inside_the_request_is_what_the_rest_of_the_request_reads(self):
        with self.t.app.test_request_context('/'):
            before = tz_utils.get_display_tz_name()
            new = 'America/Denver' if before != 'America/Denver' else 'America/Chicago'
            with config_mod.config_write_lock:
                _merged, file_cfg = config_mod.load_for_edit()
                file_cfg.setdefault('display', {})['timezone'] = new
                config_mod.save_config(file_cfg)
            self.assertEqual(tz_utils.get_display_tz_name(), new)
            self.assertEqual(str(tz_utils.get_display_tz()), new)


if __name__ == '__main__':
    unittest.main()
