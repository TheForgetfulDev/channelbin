"""One pair of disk-fullness thresholds for every surface that colors it
(dev/docs/BUGS.md 2026-10-20, dev/changelog/1244).

The dashboard's Disk free tile and the Maintenance page's meter judged a disk at 75/90
while the readiness row judged it at 85/95, so a disk 92% full was drawn red by the meter
and amber by the readiness row beside it on the same page, and the free space was stated
two ways ("412.3 GB free" against "0.4 TB free"). routes/system.py now owns the two
numbers beside its one statvfs, the storage-details payload carries the judgment, and
readiness prints the free space through fmt_bytes like everyone else.

  python3 -m unittest tests.test_disk_level
"""
import os
import re
import unittest
from types import SimpleNamespace
from unittest import mock

from app import readiness
from app.routes.system import (disk_level, disk_limits, disk_limits_problem, disk_limits_text,
                               disk_used_pct)
from tests.support.app import make_test_app

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


class LevelTests(unittest.TestCase):
    def test_the_pair_and_the_three_levels(self):
        self.assertEqual(disk_limits({}), (80, 90))
        self.assertEqual(disk_level(10, (80, 90)), 'ok')
        self.assertEqual(disk_level(79, (80, 90)), 'ok')
        self.assertEqual(disk_level(80, (80, 90)), 'warn')
        self.assertEqual(disk_level(89, (80, 90)), 'warn')
        self.assertEqual(disk_level(90, (80, 90)), 'bad')
        self.assertIsNone(disk_level(None, (80, 90)))

    def test_a_person_sets_the_pair(self):
        """dev/changelog/2257: a disk at 83% reads as normal when amber is set to 90."""
        limits = disk_limits({'display': {'disk_amber_percent': 90, 'disk_red_percent': 95}})
        self.assertEqual(limits, (90, 95))
        self.assertEqual(disk_level(83, limits), 'ok')
        self.assertEqual(disk_level(95, limits), 'bad')
        self.assertEqual(disk_limits_text(limits), 'Amber at 90% used, red at 95%.')

    def test_a_broken_pair_in_the_file_falls_back_to_the_defaults(self):
        for amber, red in ((95, 90), (0, 90), (80, 100), ('80', 90), (None, 90)):
            with self.assertLogs('app.routes.system', level='WARNING'):
                got = disk_limits({'display': {'disk_amber_percent': amber, 'disk_red_percent': red}})
            self.assertEqual(got, (80, 90), (amber, red))

    def test_the_save_refuses_a_pair_out_of_order_or_range(self):
        self.assertIsNone(disk_limits_problem(80, 90))
        self.assertIn('before red', disk_limits_problem(90, 90))
        self.assertIn('1 to 99', disk_limits_problem(0, 90))
        self.assertIn('1 to 99', disk_limits_problem(80, 100))

    def test_percent_used_is_whole_and_none_for_no_answer(self):
        self.assertEqual(disk_used_pct(1000, 80), 92)
        self.assertIsNone(disk_used_pct(None, None))
        self.assertIsNone(disk_used_pct(0, 0))


class ReadinessAgreesTests(unittest.TestCase):
    def _storage(self, total, free):
        ctx = SimpleNamespace(dvr_dir='/dvr', disk_total=total, disk_free=free, cfg={})
        return readiness.CHECKS_BY_ID['storage_space'].run(ctx)

    def test_a_92_percent_disk_is_a_problem_on_the_readiness_row_too(self):
        """The meter drew this red while the readiness row said ATTENTION."""
        self.assertEqual(self._storage(1000, 80).status, readiness.PROBLEM)

    def test_a_80_percent_disk_needs_attention_on_both(self):
        self.assertEqual(self._storage(1000, 200).status, readiness.ATTENTION)
        self.assertEqual(self._storage(1000, 300).status, readiness.READY)

    def test_the_free_space_is_the_canonical_byte_string(self):
        found = self._storage(4 * 2 ** 40, 412 * 2 ** 30).found
        self.assertIn('412.0 GB free', found)
        self.assertNotIn('TB free', found)
        self.assertNotIn('def _tb(', _read('app/readiness.py'))

    def test_no_surface_carries_its_own_numbers(self):
        for rel in ('app/readiness.py', 'app/routes/dashboard.py', 'static/js/maintenance.js'):
            src = _read(rel)
            self.assertIsNone(re.search(r'>=?\s*(75|85|90|95)\b', src), f'{rel} judges the disk itself')
        # The top bar judged a disk at its own 80/90 beside the server's 75/90 (dev/changelog/2257).
        nav = _read('static/js/nav-alerts.js')
        self.assertIsNone(re.search(r'percent_used, \d', nav), 'nav-alerts.js judges the disk itself')
        self.assertNotIn('Amber at 80% used', nav)
        self.assertNotIn('Amber at 80% used', _read('templates/_system_tabs.html'))
        self.assertNotIn('Amber at 80% used', _read('app/routes/dashboard.py'))


class PayloadTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_storage_details_carries_the_judgment_for_the_meter(self):
        with mock.patch('app.routes.system._disk_bytes', return_value=(1000, 80)):
            payload = self.t.client.get('/api/system/storage-details').get_json()
        self.assertEqual(payload['disk_used_pct'], 92)
        self.assertEqual(payload['disk_level'], 'bad')

    def test_the_top_bar_reading_carries_each_disks_level_and_the_words(self):
        from app.routes import system
        with mock.patch('app.routes.system._disk_bytes', return_value=(1000, 170)), \
                mock.patch('app.routes.system.load_config', return_value={
                    'recording': {'dvr_output_dir': '/dvr'},
                    'display': {'disk_amber_percent': 85, 'disk_red_percent': 95}}):
            stats = system._system_stats_dict()
        self.assertEqual(stats['disk_dvr']['level'], 'ok')
        self.assertEqual(stats['disk_limits_text'], 'Amber at 85% used, red at 95%.')

    def test_the_settings_route_judges_the_pair_together(self):
        t = make_test_app(csrf=False)
        try:
            c = t.app.test_client()
            save = lambda p, v: c.post('/api/settings/field', json={'path': p, 'value': v})  # noqa: E731
            self.assertEqual(save('display.disk_amber_percent', 95).status_code, 400)
            self.assertEqual(save('display.disk_red_percent', 95).status_code, 200)
            self.assertEqual(save('display.disk_amber_percent', 90).status_code, 200)
            self.assertEqual(save('display.disk_red_percent', 100).status_code, 400)
        finally:
            t.cleanup()

    def test_an_unmounted_disk_sends_no_level(self):
        with mock.patch('app.routes.system._disk_bytes', return_value=(None, None)):
            payload = self.t.client.get('/api/system/storage-details').get_json()
        self.assertIsNone(payload['disk_used_pct'])
        self.assertIsNone(payload['disk_level'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
