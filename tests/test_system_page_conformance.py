"""The System page against the decisions that produced it (design/standard.md §5.1, §5.3,
dev/changelog/1965).

Readiness, Jobs, Logs and Maintenance are the four tabs of one System page. Each tab is still a
page of its own at the address it always had, and the tabs are links between them, so each one's
live updating runs only while it is the page on screen. Each case is a decision a careless edit
would quietly undo:

  * One header for the four: the heading is System, with its one line and one About that covers
    every tab; the chosen tab names the page, and the trail reads Admin, System, the tab.
  * The tabs are links to the four old addresses, in the System menu's order, the chosen one
    marked; /system opens the first.
  * The System menu keeps all six links it had (dev/changelog/1964, dev/changelog/1965).
  * The box's numbers (CPU, memory, disk free, version) sit under the tabs on every tab but Logs,
    whose log box is the page. They start as dashes and are filled by the one writer the top bar's
    chip already has, which also turns a reading amber or red and shows a second disk only when
    there is one.
  * The Readiness tab carries the sidebar's blocked and degraded counts, written by the same one
    writer, hidden until there is something to count.
  * No tab loads another tab's script: a tab not on screen does not poll.

  python3 -m unittest tests.test_system_page_conformance
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'system_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

TABS = [('/readiness', 'Readiness'), ('/jobs', 'Jobs'), ('/logs', 'Logs'), ('/maintenance', 'Maintenance')]
SCRIPTS = {'/readiness': 'readiness.js', '/jobs': 'jobs.js', '/logs': 'logs.js', '/maintenance': 'maintenance.js'}


def _text(fragment):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', fragment)).strip()


class SystemPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        cls.client = cls.t.app.test_client()
        with mock.patch('app.routes.logs._log_file_path', return_value='/var/log/channelbin.log'):
            cls.pages = {url: cls.client.get(url) for url, _ in TABS}
        cls.html = {url: resp.get_data(as_text=True) for url, resp in cls.pages.items()}

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def test_every_tab_renders(self):
        for url, resp in self.pages.items():
            self.assertEqual(resp.status_code, 200, url)

    def test_one_heading_for_the_four_with_its_line(self):
        for url, html in self.html.items():
            h1s = re.findall(r'<h1[^>]*>(.*?)</h1>', html, re.S)
            self.assertEqual(len(h1s), 1, url)
            self.assertTrue(h1s[0].startswith('System'), (url, h1s[0]))
            self.assertIn('<p class="page-lede">How this box is doing, what it will do on its own, '
                          'and the tools to look after it.</p>', html, url)

    def test_one_about_that_covers_every_tab(self):
        for url, html in self.html.items():
            self.assertEqual(html.count('data-about-open'), 1, url)
            about = re.search(r'<template data-about-text data-title="About System">(.*?)</template>', html, re.S)
            self.assertIsNotNone(about, url)
            for _, label in TABS:
                self.assertIn(f'<b>{label}</b>', about.group(1), url)

    def test_the_tabs_link_the_four_addresses_in_menu_order_and_mark_the_chosen_one(self):
        for url, html in self.html.items():
            strip = re.search(r'<nav class="tabs" aria-label="System">(.*?)</nav>', html, re.S)
            self.assertIsNotNone(strip, url)
            tabs = re.findall(r'<a class="tab( active)?" href="([^"]+)"[^>]*>(.*?)</a>', strip.group(1), re.S)
            self.assertEqual([(href, re.sub(r'<.*', '', label, flags=re.S).strip()) for _, href, label in tabs], TABS, url)
            self.assertEqual([href for on, href, _ in tabs if on], [url], url)
            self.assertIn(f'<a class="tab active" href="{url}" aria-current="page">', html, url)

    def test_the_trail_reads_admin_system_and_the_tab(self):
        for url, label in TABS:
            trail = re.search(r'<nav class="trail[^"]*"[^>]*>(.*?)</nav>', self.html[url], re.S)
            self.assertIsNotNone(trail, url)
            self.assertEqual(_text(trail.group(1)).split(), ['Admin', 'System', label], url)

    def test_the_system_menu_keeps_its_seven_links(self):
        html = self.html['/jobs']
        fold = re.search(r'<div class="nav-sec[^"]*" data-fold="system".*?</div>\s*</div>', html, re.S)
        self.assertIsNotNone(fold)
        self.assertEqual(re.findall(r'<a class="nav-link[^"]*" href="([^"]+)"', fold.group(0)),
                         ['/channels/health-checks', '/alerts', '/readiness', '/jobs', '/logs', '/maintenance', '/settings'])

    def test_system_opens_the_first_tab(self):
        resp = self.client.get('/system')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith('/readiness'))

    def test_the_numbers_sit_under_the_tabs_on_every_tab_but_logs(self):
        for url, html in self.html.items():
            if url == '/logs':
                self.assertNotIn('data-sysnums', html)
                continue
            # row-4: four across, two by two under 1280 and on an upright phone (standard §4.6).
            self.assertLess(html.index('<nav class="tabs"'), html.index('<div class="stat-row row-4" data-sysnums>'), url)
            self.assertEqual(re.findall(r'data-sysnum="([a-z0-9]+)"', html),
                             ['cpu', 'memory', 'disk', 'disk2', 'version'], url)

    def test_the_numbers_start_as_dashes_and_the_second_disk_hidden(self):
        """Server-rendered state is the nothing-measured state: the script fills them."""
        html = self.html['/maintenance']
        for key in ('cpu', 'memory', 'disk'):
            tile = re.search(rf'data-sysnum="{key}".*?<div class="m-v">(.*?)</div>', html, re.S)
            self.assertEqual(tile.group(1), '-', key)
        self.assertRegex(html, r'<div class="mtile" data-sysnum="disk2"[^>]* hidden>')
        from app.version import __version__
        self.assertRegex(html, rf'data-sysnum="version"[^>]*>.*?<div class="m-v">v{re.escape(__version__)}</div>')

    def test_the_readiness_tab_carries_the_sidebars_counts_hidden(self):
        for url, html in self.html.items():
            tab = re.search(r'<a class="tab[^"]*" href="/readiness"[^>]*>(.*?)</a>', html, re.S).group(1)
            self.assertIn('<span class="count nav-count-ready-bad" style="display:none"></span>', tab, url)
            self.assertIn('<span class="count nav-count-ready-warn" style="display:none"></span>', tab, url)

    def test_no_tab_loads_another_tabs_script(self):
        for url, html in self.html.items():
            for other, script in SCRIPTS.items():
                loaded = f'/static/js/{script}' in html
                self.assertEqual(loaded, other == url, f'{url} and {script}')

    def test_a_tabs_own_marks_and_buttons_stay_in_the_header(self):
        def head(url):
            html = self.html[url]
            return html[html.index('class="page-head"'):html.index('<nav class="tabs"')]
        self.assertIn('id="rd-head-pill"', head('/readiness'))
        for button in ('id="rd-copy"', 'id="rd-runall"', '/get-started'):
            self.assertIn(button, head('/readiness'))
        self.assertIn('id="jb-count"', head('/jobs'))
        for button in ('id="log-status"', 'id="btn-live"', 'id="btn-copy"', 'id="btn-clear"', '/var/log/channelbin.log'):
            self.assertIn(button, head('/logs'))


class UnreadableDiskPayloadTests(unittest.TestCase):
    """app/routes/system.py::_system_stats_dict names a folder it could not read, so the
    System page's tiles can say so instead of keeping old numbers or taking a missing second
    disk for "the same drive"."""

    def _stats(self, unreadable, move=True):
        from app.routes import system
        cfg = {'recording': {'dvr_output_dir': '/dvr',
                             'move_on_complete': {'enabled': move, 'destination': '/mnt/archive'}}}

        def disk_info(path, role=None, limits=None):
            if path in unreadable:
                return None
            return {'path': path, 'free_gb': 10.0, 'used_gb': 5.0, 'total_gb': 15.0, 'percent_used': 33.3}
        with mock.patch.object(system, 'load_config', return_value=cfg), \
                mock.patch.object(system, '_disk_info', side_effect=disk_info), \
                mock.patch.object(system.os, 'stat', return_value=mock.Mock(st_dev=1)):
            return system._system_stats_dict()

    def test_a_readable_install_names_nothing(self):
        d = self._stats(set())
        self.assertEqual((d['disk_dvr_unread'], d['disk_complete_unread']), (None, None))

    def test_an_unreadable_recordings_folder_is_named(self):
        d = self._stats({'/dvr'})
        self.assertIsNone(d['disk_dvr'])
        self.assertEqual(d['disk_dvr_unread'], '/dvr')

    def test_an_unreadable_move_destination_is_named(self):
        d = self._stats({'/mnt/archive'})
        self.assertEqual((d['disk_complete'], d['same_drive']), (None, True))
        self.assertEqual(d['disk_complete_unread'], '/mnt/archive')

    def test_no_move_destination_names_none(self):
        self.assertIsNone(self._stats({'/mnt/archive'}, move=False)['disk_complete_unread'])


def _observe():
    t = make_test_app()
    try:
        html = t.app.test_client().get('/maintenance').get_data(as_text=True)
    finally:
        t.cleanup()
    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, 'page.html')
        with open(page, 'w', encoding='utf-8') as fh:
            fh.write(html)
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO, page],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
    return json.loads(proc.stdout)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class SystemNumbersJsTests(unittest.TestCase):
    """static/js/nav-alerts.js::__applyStats and base.html's applyReadiness on the System page."""

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])

    def test_a_reading_fills_each_number(self):
        calm = self.obs['calm']
        self.assertEqual((calm['cpu']['v'], calm['memory']['v'], calm['memory']['s']), ('12%', '41%', '6.5 of 16 GB'))
        self.assertEqual((calm['disk']['k'], calm['disk']['s']), ('Disk free', '62% used'))
        self.assertIn('/dvr', calm['disk']['tip'])
        self.assertNotEqual(calm['disk']['v'], '-')
        self.assertTrue(calm['disk2']['hidden'])
        for key in ('cpu', 'memory', 'disk'):
            self.assertEqual((calm[key]['warn'], calm[key]['bad']), (False, False), key)

    def test_a_reading_turns_amber_then_red_at_the_chips_thresholds(self):
        busy = self.obs['busy']
        self.assertEqual((busy['cpu']['warn'], busy['cpu']['bad']), (True, False))
        self.assertEqual((busy['memory']['warn'], busy['memory']['bad']), (False, True))
        self.assertEqual((busy['disk']['warn'], busy['disk']['bad']), (True, False))

    def test_a_second_disk_shows_only_while_there_is_one_and_each_names_its_path(self):
        busy = self.obs['busy']
        self.assertFalse(busy['disk2']['hidden'])
        self.assertEqual((busy['disk2']['k'], busy['disk2']['s']), ('/mnt/archive', '91% used'))
        self.assertIn('Where finished recordings are moved to: /mnt/archive', busy['disk2']['tip'])
        self.assertTrue(busy['disk2']['bad'])
        self.assertEqual((busy['disk']['k'], busy['disk']['s']), ('/dvr', '85% used'))
        self.assertTrue(self.obs['secondDiskGone']['disk2']['hidden'])
        self.assertEqual(self.obs['secondDiskGone']['disk']['k'], 'Disk free')

    def test_the_version_is_the_servers_and_nothing_overwrites_it(self):
        self.assertTrue(self.obs['firstPaint']['version']['v'].startswith('v'))
        self.assertEqual(self.obs['calm']['version'], self.obs['firstPaint']['version'])

    def test_a_reading_that_could_not_be_taken_says_so_and_never_keeps_the_last_numbers(self):
        """Principle 1: a number the user cannot explain is worse than none. A stale /dvr mount
        once left the last good disk figure on screen in calm colors."""
        un = self.obs['unreadable']
        self.assertEqual((un['cpu']['v'], un['cpu']['s'], un['cpu']['warn']), ('-', 'Not measured', False))
        self.assertEqual((un['memory']['v'], un['memory']['s']), ('-', 'Not measured'))
        self.assertEqual((un['disk']['v'], un['disk']['s'], un['disk']['bad']), ('-', 'Could not read', True))
        self.assertIn('/dvr', un['disk']['tip'])
        self.assertTrue(un['disk2']['hidden'])

    def test_a_second_disk_that_could_not_be_read_gets_its_tile_and_says_so(self):
        """The server sends no second disk when its folder cannot be read; only
        disk_complete_unread tells that apart from one drive."""
        sec = self.obs['secondUnreadable']
        self.assertFalse(sec['disk2']['hidden'])
        self.assertEqual((sec['disk2']['k'], sec['disk2']['v'], sec['disk2']['s'], sec['disk2']['bad']),
                         ('/mnt/archive', '-', 'Could not read', True))
        self.assertEqual(sec['disk']['k'], '/dvr')
        self.assertEqual(sec['disk']['s'], '62% used')

    def test_a_disk_tile_opens_the_storage_card_and_cpu_opens_nothing(self):
        self.assertEqual(self.obs['tileClicks'], ['/maintenance#m-storage'])

    def test_the_readiness_tab_counts_follow_the_sidebars_writer(self):
        first = self.obs['countsFirstPaint']
        self.assertEqual([c['shown'] for c in first], [False, False])
        bad, warn = self.obs['countsSet']
        self.assertEqual((bad['text'], bad['shown'], warn['text'], warn['shown']), ('2', True, '1', True))
        self.assertIn('Record a program', bad['tip'])
        self.assertEqual([c['shown'] for c in self.obs['countsCleared']], [False, False])


if __name__ == '__main__':
    unittest.main()
