"""The catch-up archive in the simulator, over real HTTP: both spellings, the provider's own
time zone, a file of whole minutes cut behind live, the window, the speed, the five-minute
seat hold and the three archive faults (DESIGN-catch-up.md, DESIGN-simulator.md §3.19 and §7;
dev/changelog/2122 measured each on four real providers).

Characterization tests of the simulator itself - no ChannelBin code runs here.
"""
import datetime as dt
import os
import sys
import time
import unittest

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim import WorldError, serve_for_test  # noqa: E402
from sim import ts as sim_ts  # noqa: E402
from sim.faults import CATALOG, MEASURED  # noqa: E402
from sim.streams import archive_days, archive_path, archive_start_ns  # noqa: E402

from tests.support.sim_streams import (library, live_ids, read_for,  # noqa: E402
                                       stream_world, wait_until, whole_packets)

# Noon UTC is 13:00 in Amsterdam in December: a start written on the wrong clock is an hour off.
NOON = dt.datetime(2026, 12, 20, 12, 0)
ZONE = 'Europe/Amsterdam'
ARCHIVE = {'share': 1.0, 'days': 2, 'speed': 40.0, 'release_hold_seconds': 1.5}


def _epoch(when: dt.datetime) -> float:
    return when.replace(tzinfo=dt.timezone.utc).timestamp()


class _Archive(unittest.TestCase):
    archive = ARCHIVE

    def setUp(self):
        self.world = stream_world(archive=dict(self.archive), timezone=ZONE)
        self.sim = serve_for_test(self, self.world, content=library(), clock=NOON)
        kinds = {c.stream_id: c.kind for c in self.world.lineups['cove'].channels}
        # Only a live channel keeps an archive; live_ids() lists event slots too.
        self.ids = [s for s in live_ids(self.world) if kinds[s] == 'live']
        self.sid = self.ids[0]

    def url(self, start, minutes, **kw):
        return self.sim.archive_url('cove-tv', self.sid, start, minutes, **kw)

    def read(self, url):
        """The answer and its ledger row, once the server has finished the row: a client
        that has a whole file can be done before the server amends it."""
        r = requests.get(url, timeout=30)
        row = self.sim.ledger.entries(endpoint='stream')[-1]
        self.assertTrue(wait_until(lambda: not self._row(row.seq).open))
        return r, self._row(row.seq)

    def _row(self, seq):
        return next(x for x in self.sim.ledger.entries() if x.seq == seq)

    def free(self, user='reeduser', seconds=5.0):
        self.assertTrue(wait_until(lambda: self.sim.connections(user) == 0, seconds),
                        f'{user} still holds a connection')


class CatalogTests(_Archive):
    archive = {'share': 0.5, 'days': 3}

    def test_the_catalog_lists_the_channels_that_keep_an_archive(self):
        view = self.sim.account('cove-tv', 'reeduser')
        rows = requests.get(f'{view.base_url}/player_api.php', params={
            'username': 'reeduser', 'password': 'reedpass1', 'action': 'get_live_streams'},
            timeout=10).json()
        spec = self.world.backends['cove']
        by_id = {c.stream_id: c for c in self.world.lineups['cove'].channels}
        flagged = [r for r in rows if r['tv_archive'] == 1]
        self.assertTrue(flagged and len(flagged) < len(rows), 'about half should keep one')
        for r in rows:
            days = archive_days(self.world.seed, spec, by_id[r['stream_id']])
            self.assertEqual((r['tv_archive'], r['tv_archive_duration']),
                             (1 if days else 0, days))
            if r['stream_type'] == 'radio_streams':
                self.assertEqual(r['tv_archive'], 0)

    def test_the_login_answer_names_the_backends_time_zone(self):
        view = self.sim.account('cove-tv', 'reeduser')
        info = requests.get(f'{view.base_url}/player_api.php', params={
            'username': 'reeduser', 'password': 'reedpass1'}, timeout=10).json()
        self.assertEqual(info['server_info']['timezone'], ZONE)

    def test_a_world_that_says_nothing_lists_no_archive(self):
        world = stream_world()
        sim = serve_for_test(self, world, content=library())
        view = sim.account('cove-tv', 'reeduser')
        rows = requests.get(f'{view.base_url}/player_api.php', params={
            'username': 'reeduser', 'password': 'reedpass1', 'action': 'get_live_streams'},
            timeout=10).json()
        self.assertEqual({(r['tv_archive'], r['tv_archive_duration']) for r in rows}, {(0, 0)})
        info = requests.get(f'{view.base_url}/player_api.php', params={
            'username': 'reeduser', 'password': 'reedpass1'}, timeout=10).json()
        self.assertEqual(info['server_info']['timezone'], 'UTC')


class ReadTests(_Archive):
    def test_a_read_is_one_redirect_to_a_stream_host_then_a_file_of_the_minutes_asked(self):
        start = NOON - dt.timedelta(hours=1)
        first = requests.get(self.url(start, 1), allow_redirects=False, timeout=10)
        self.assertEqual(first.status_code, 302)
        where = first.headers['Location']
        self.assertTrue(any(where.startswith(self.sim.url(h))
                            for h in self.world.backends['cove'].stream_host_names()), where)
        r, row = self.read(self.url(start, 1))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers['Content-Type'], 'video/mp2t')
        self.assertEqual(int(r.headers['Content-Length']), len(r.content))
        self.assertTrue(sim_ts.check(whole_packets(r.content)).clean)
        lo, hi = row.offered
        # From the cut point at or before the start, through the minute asked.
        self.assertLessEqual(lo, _epoch(start))
        self.assertGreater(lo, _epoch(start) - 5)
        self.assertAlmostEqual(hi, _epoch(start) + 60, delta=1.0)
        self.assertIn('archive read ended', row.note)

    def test_the_start_is_read_on_the_providers_clock(self):
        start = NOON - dt.timedelta(hours=2)
        _, ours = self.read(self.url(start, 1))
        # The same digits written as UTC are read on the Amsterdam clock, an hour earlier:
        # what a client that forgot the zone gets (measured: a whole file an hour early).
        utc_digits = start.strftime('%Y-%m-%d:%H-%M')
        wrong = self.sim.url('cove-tv', f'/timeshift/reeduser/reedpass1/1/{utc_digits}/'
                                        f'{self.sid}.ts')
        self.free()
        _, theirs = self.read(wrong)
        self.assertAlmostEqual(ours.offered[0], _epoch(start), delta=5)
        self.assertAlmostEqual(ours.offered[0] - theirs.offered[0], 3600, delta=5)

    def test_both_spellings_give_the_same_file(self):
        start = NOON - dt.timedelta(minutes=30)
        path, _ = self.read(self.url(start, 1))
        self.free()
        php, _ = self.read(self.url(start, 1, php=True))
        self.assertEqual(path.status_code, 200)
        self.assertEqual(path.content, php.content)

    def test_the_archive_is_what_aired(self):
        """What a live read got is inside the archive of that minute, byte for byte: the
        archive is the channel's own stream, not something else of the right length."""
        status, live = read_for(self.sim.stream_urls('cove-tv', 'reeduser')[self.sid], 1.0)
        self.assertEqual(status, 200)
        live = whole_packets(live)
        live_row = self.sim.ledger.entries(endpoint='stream')[-1]
        self.free()
        self.sim.set_clock(NOON + dt.timedelta(minutes=3))
        minute = dt.datetime.fromtimestamp(live_row.offered[0] if live_row.offered else
                                           _epoch(NOON) - 30, dt.timezone.utc)
        minute = minute.replace(second=0, microsecond=0, tzinfo=None)
        r, row = self.read(self.url(minute, 3))
        self.assertEqual(r.status_code, 200)
        self.assertGreater(len(live), 188 * 100)
        self.assertIn(live[:188 * 100], r.content)
        # One moment is one file.
        self.free()
        again, row2 = self.read(self.url(minute, 3))
        self.assertEqual(r.content, again.content)
        self.assertEqual(row.offered, row2.offered)

    def test_a_read_reaching_the_present_ends_a_few_seconds_behind_live(self):
        now = _epoch(NOON)
        start = NOON - dt.timedelta(minutes=1)
        r, row = self.read(self.url(start, 3))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(int(r.headers['Content-Length']), len(r.content))
        self.assertLess(row.offered[1], now)
        self.assertGreater(row.offered[1], now - 10)
        self.assertIn('cut behind live', row.note)

    def test_the_file_is_sent_at_the_archives_speed(self):
        start = NOON - dt.timedelta(hours=1)
        began = time.monotonic()
        r, _ = self.read(self.url(start, 2))
        took = time.monotonic() - began
        self.assertEqual(r.status_code, 200)
        # 120 s of channel at 40x is 3 s: never faster than the speed allows (a busy box only
        # makes it slower), and far under real time.
        self.assertGreater(took, 2.0)
        self.assertLess(took, 60.0)

    def test_head_gives_the_length_and_takes_no_seat(self):
        start = NOON - dt.timedelta(hours=1)
        r = requests.head(self.url(start, 1), allow_redirects=True, timeout=10)
        self.assertEqual(r.status_code, 200)
        self.assertGreater(int(r.headers['Content-Length']), 0)
        self.assertEqual(self.sim.connections('reeduser'), 0)


class RefusalTests(_Archive):
    archive = {**ARCHIVE, 'share': 0.5}

    def test_before_the_window_is_a_404_with_no_body(self):
        sid = next(s for s in self.ids if self.days(s))
        url = self.sim.archive_url('cove-tv', sid, NOON - dt.timedelta(days=3), 1)
        r, row = self.read(url)
        self.assertEqual((r.status_code, r.content), (404, b''))
        self.assertTrue(r.headers['Content-Type'].startswith('text/html'))
        self.assertIn('before the archive window', row.note)
        self.assertEqual(self.sim.connections('reeduser'), 0)

    def test_a_channel_with_no_archive_is_a_404(self):
        sid = next(s for s in self.ids if not self.days(s))
        url = self.sim.archive_url('cove-tv', sid, NOON - dt.timedelta(hours=1), 1)
        r, row = self.read(url)
        self.assertEqual((r.status_code, r.content), (404, b''))
        self.assertIn('keeps no archive', row.note)

    def test_a_start_in_the_future_is_a_404(self):
        sid = next(s for s in self.ids if self.days(s))
        url = self.sim.archive_url('cove-tv', sid, NOON + dt.timedelta(hours=1), 1)
        self.assertEqual(self.read(url)[0].status_code, 404)

    def test_bad_credentials_are_refused_before_the_redirect(self):
        url = self.sim.url('cove-tv', f'/timeshift/reeduser/wrong/1/2026-12-20:12-00/'
                                      f'{self.ids[0]}.ts')
        self.assertEqual(requests.get(url, allow_redirects=False, timeout=10).status_code, 401)

    def days(self, sid):
        by_id = {c.stream_id: c for c in self.world.lineups['cove'].channels}
        return archive_days(self.world.seed, self.world.backends['cove'], by_id[sid])


class SeatTests(_Archive):
    archive = {**ARCHIVE, 'release_hold_seconds': 8.0}

    def test_an_open_read_takes_the_logins_one_connection(self):
        start = NOON - dt.timedelta(hours=1)
        r = requests.get(self.url(start, 5), stream=True, timeout=10)
        self.addCleanup(r.close)
        next(r.iter_content(4096))
        self.assertEqual(self.sim.connections('reeduser'), 1)

    def test_a_closed_read_stays_counted_for_the_archives_hold(self):
        """Measured: 271-325 s after every archive read, however long; a live read lets go
        in seconds. Held here for 8 s, under the backend's default kick_oldest policy."""
        self.read(self.url(NOON - dt.timedelta(hours=1), 1))
        self.assertTrue(wait_until(lambda: self.sim.connections_held('reeduser') == 1),
                        'the closed read is not being held')
        self.assertEqual(self.sim.connections('reeduser'), 1)
        self.free(seconds=15.0)


class LiveHoldTests(unittest.TestCase):
    """The archive's hold is an archive read's alone: a live read keeps the over-limit
    policy's own, much shorter one."""

    def setUp(self):
        self.world = stream_world(archive={**ARCHIVE, 'release_hold_seconds': 30.0},
                                  timezone=ZONE,
                                  over_limit={'policy': 'refuse', 'release_hold_seconds': 0.5})
        self.sim = serve_for_test(self, self.world, content=library(), clock=NOON)

    def test_a_live_read_keeps_the_policys_hold(self):
        sid = live_ids(self.world)[0]
        r = requests.get(self.sim.stream_urls('cove-tv', 'reeduser')[sid], stream=True,
                         timeout=10)
        next(r.iter_content(4096))
        r.close()
        self.assertTrue(wait_until(lambda: self.sim.connections('reeduser') == 0, 5.0),
                        'a live read was held past its policy\'s 0.5 s')


class FaultTests(_Archive):
    def test_archive_missing_answers_404_while_the_live_stream_plays(self):
        label = f'cove:{self.sid}'
        self.sim.inject('archive_missing', label)
        r, row = self.read(self.url(NOON - dt.timedelta(hours=1), 1))
        self.assertEqual((r.status_code, r.content), (404, b''))
        self.assertIn('archive_missing', row.faults)
        live = requests.get(self.sim.stream_urls('cove-tv', 'reeduser')[self.sid],
                            stream=True, timeout=10)
        self.addCleanup(live.close)
        self.assertEqual(live.status_code, 200)
        self.assertTrue(next(live.iter_content(4096)))

    def test_archive_empty_answers_an_empty_200_page(self):
        self.sim.inject('archive_empty', f'cove:{self.sid}')
        for php in (False, True):
            r, row = self.read(self.url(NOON - dt.timedelta(hours=1), 1, php=php))
            self.assertEqual((r.status_code, r.content), (200, b''))
            self.assertTrue(r.headers['Content-Type'].startswith('text/html'))
            self.assertIn('archive_empty', row.faults)

    def test_archive_timestamp_jump_moves_the_clock_inside_the_file(self):
        start = NOON - dt.timedelta(hours=1)
        clean, _ = self.read(self.url(start, 2))
        self.free()
        self.sim.inject('archive_timestamp_jump', f'cove:{self.sid}', at_seconds=30.0)
        jumped, row = self.read(self.url(start, 2))
        self.assertIn('archive_timestamp_jump', row.faults)
        self.assertEqual(len(jumped.content), len(clean.content))
        self.assertTrue(sim_ts.check(whole_packets(clean.content)).clean)
        report = sim_ts.check(whole_packets(jumped.content))
        self.assertFalse(report.clean)
        # 26 hours is just under the 33-bit wrap of 26.5 h, so a reader sees the clock jump.
        self.assertTrue(report.pcr_max_gap > 600 or report.pcr_backwards, report)
        # Untouched before the jump.
        self.assertEqual(jumped.content[:188 * 1000], clean.content[:188 * 1000])

    def test_the_kinds_are_measured_and_aim_at_archive_reads_only(self):
        for name in ('archive_missing', 'archive_empty', 'archive_timestamp_jump'):
            self.assertEqual(CATALOG[name].basis, MEASURED)
            self.assertIn('2122', CATALOG[name].evidence)
            self.assertEqual(CATALOG[name].forms, ('archive',))


class PartsTests(unittest.TestCase):
    def test_the_php_spelling_becomes_the_path_spelling(self):
        q = {'username': 'u', 'password': 'p', 'stream': '7', 'start': '2026-12-20:12-00',
             'duration': '3'}
        self.assertEqual(archive_path('/streaming/timeshift.php', q),
                         '/timeshift/u/p/3/2026-12-20:12-00/7.ts')
        self.assertEqual(archive_path('/streaming/timeshift.php', {**q, 'stream': ''}),
                         '/streaming/timeshift.php')
        self.assertEqual(archive_path('/get.php', q), '/get.php')

    def test_a_start_is_read_in_the_zone_given(self):
        ams = archive_start_ns('2026-12-20:13-00', ZONE)
        utc = archive_start_ns('2026-12-20:12-00', 'UTC')
        self.assertEqual(ams, utc)
        self.assertIsNone(archive_start_ns('2026-12-20 12:00', 'UTC'))

    def test_a_world_refuses_an_unknown_zone_and_an_unknown_archive_key(self):
        with self.assertRaises(WorldError):
            stream_world(timezone='Mars/Olympus')
        with self.assertRaises(WorldError):
            stream_world(archive={'shar': 1.0})
        with self.assertRaises(WorldError):
            stream_world(archive={'speed': 0})


if __name__ == '__main__':
    unittest.main()
