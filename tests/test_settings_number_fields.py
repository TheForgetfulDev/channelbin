"""Tier 1 - a number setting saved from the Settings page stays a number.

Guards dev/docs/BUGS.md 2026-12-23 "Clearing a number box on Settings stored null under a
Saved toast": static/js/settings.js sends null for an emptied number input, and
/api/settings/field coerced only the paths in its clamp tables, so every other number setting
was written as `key: null`, which `_deep_merge` lets override the default and readers such as
app/watchdog.py then use raw. The route now refuses an empty or non-numeric value for any
setting whose default is a number (`_number_setting()`), and stores typed digits as a number.

  python3 -m unittest tests.test_settings_number_fields
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from app.config import _DEFAULT_LEAVES, load_config  # noqa: E402


def _get(cfg, path):
    for key in path.split('.'):
        cfg = cfg[key]
    return cfg


class NumberFieldTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _save(self, path, value):
        return self.client.post('/api/settings/field', json={'path': path, 'value': value})

    def test_an_emptied_number_box_is_refused_and_nothing_is_stored(self):
        path = 'watchdog.poll_interval_seconds'
        before = _get(load_config(), path)
        for empty in (None, '', '   '):
            resp = self._save(path, empty)
            self.assertEqual(resp.status_code, 400, repr(empty))
            self.assertIn('number', resp.get_json()['error'])
        self.assertEqual(_get(load_config(), path), before)

    def test_number_settings_outside_the_clamp_tables_refuse_null(self):
        """The rule keys on the default's type, so settings no clamp table names are held too."""
        numbers = [p for p, v in _DEFAULT_LEAVES.items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool)]
        self.assertGreater(len(numbers), 50)
        for path in ('watchdog.stall_timeout_seconds', 'sync.epg_days_ahead',
                     'recording.retention_days'):
            self.assertIn(path, numbers)
            self.assertEqual(self._save(path, None).status_code, 400, path)

    def test_text_that_is_not_a_number_is_refused(self):
        for bad in ('ten', True, 'nan', 'inf'):
            self.assertEqual(self._save('watchdog.poll_interval_seconds', bad).status_code, 400, repr(bad))

    def test_typed_digits_are_stored_as_a_number(self):
        self.assertEqual(self._save('watchdog.poll_interval_seconds', '7').status_code, 200)
        self.assertEqual(_get(load_config(), 'watchdog.poll_interval_seconds'), 7)

    def test_a_number_is_still_saved(self):
        resp = self._save('watchdog.poll_interval_seconds', 12)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(_get(load_config(), 'watchdog.poll_interval_seconds'), 12)

    def test_a_setting_whose_default_is_none_may_still_be_emptied(self):
        """The game check's profile: empty is the answer "the global settings"."""
        resp = self._save('channel_testing.game_check.profile_id', '')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

    def test_a_fraction_for_a_whole_number_setting_is_still_refused_where_it_was(self):
        resp = self._save('channel_testing.health_bands.good', '75.5')
        self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))

    def test_text_settings_are_untouched(self):
        resp = self._save('recording.filename_template', '{title}')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))


class NullNumberMigrationTests(unittest.TestCase):
    """Config migration 13: a null the old route already stored is dropped, so the default
    applies again, and each one is named in the log."""

    def test_a_stored_null_number_is_dropped_and_named(self):
        from app.config import _cfg_m013_drop_null_numbers
        cfg = {'watchdog': {'poll_interval_seconds': None, 'stall_timeout_seconds': 40},
               'sync': {'epg_days_ahead': None}}
        with self.assertLogs('app.config', level='WARNING') as logs:
            out = _cfg_m013_drop_null_numbers(cfg)
        self.assertEqual(out, {'watchdog': {'stall_timeout_seconds': 40}})
        text = '\n'.join(logs.output)
        self.assertIn('watchdog.poll_interval_seconds', text)
        self.assertIn('sync.epg_days_ahead', text)

    def test_a_null_that_means_none_stays(self):
        from app.config import _cfg_m013_drop_null_numbers
        cfg = {'channel_testing': {'game_check': {'profile_id': None}}, 'logging': {'file': None}}
        self.assertEqual(_cfg_m013_drop_null_numbers(cfg),
                         {'channel_testing': {'game_check': {'profile_id': None}}, 'logging': {'file': None}})


if __name__ == '__main__':
    unittest.main()
