"""Work a page did once per row, or twice per load, for one answer
(dev/docs/BUGS.md 2026-12-18 02:28 PM).
"""
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.iocount import IOCounter, all_engines  # noqa: E402
from tests.support import kept_off, seed  # noqa: E402
from app import channel_groups, db, sports_match, sports_times  # noqa: E402
from app.channel_tester import monitored_channel_ids  # noqa: E402
from app.database import ChannelGroup  # noqa: E402


class GroupsListTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _seed(self, members):
        acc = seed.make_account()
        channels = seed.make_channels(acc, [dict(name=f'Member {i}') for i in range(members)])
        for ch in channels:
            seed.make_channel_test(ch, all_null=False, status='COMPLETED', resolution='1920x1080', fps=60)
        seed.make_group(name='Big', members=channels)
        db.session.commit()

    def _reads(self, members):
        self._seed(members)
        with IOCounter(all_engines()) as c:
            self.assertEqual(self.t.client.get('/channel-groups').status_code, 200)
        return c.config_reads

    def test_the_settings_are_not_read_once_per_tested_member(self):
        """Each member's last test time is formatted, and none of them reads the settings."""
        small = self._reads(4)
        self.t.cleanup()
        self.t = make_test_app()
        large = self._reads(60)
        self.assertEqual(small, large)

    def test_the_guide_checks_targets_handed_in_give_the_same_monitored_set(self):
        """The list works the TV Guide check's targets out once and hands them over."""
        acc = seed.make_account()
        guide = seed.make_channels(acc, [dict(name=f'Guide {i}', in_guide=True) for i in range(3)])
        off = seed.make_channel(acc, name='Not tested', in_guide=True, test_enabled=False)
        seed.make_group(name='In guide', members=seed.make_channels(acc, [dict(name='M1'), dict(name='M2')]))
        db.session.commit()
        system = ChannelGroup.query.filter_by(is_system=True).one()
        targets = channel_groups.check_target_channels(system)
        plain = monitored_channel_ids()
        with mock.patch.object(channel_groups, 'system_check_targets',
                               side_effect=AssertionError('worked out a second time')):
            handed = monitored_channel_ids(system_targets=targets)
        self.assertEqual(handed, plain)
        self.assertIn(guide[0].id, plain, 'the seed has no active TV Guide check to compare')
        self.assertNotIn(off.id, handed)


class ListingWindowsTests(unittest.TestCase):
    """sports_match._timed(): a listing's windows once per listing, not once per row."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_rows_of_one_listing_share_one_reckoning(self):
        _league, event = kept_off.league_and_game()
        start, stop = event.start_at, event.start_at + timedelta(hours=3)
        later = start + timedelta(hours=6)
        rows = [(event.id, 10 + i, 1 + i % 2, start, stop) for i in range(40)]
        rows += [(event.id, 99, 1, later, later + timedelta(hours=3))]
        now = start + timedelta(minutes=5)
        rules = sports_times.Rules()
        with mock.patch.object(sports_times, 'event_windows', wraps=sports_times.event_windows) as reckoned, \
                mock.patch.object(rules, 'of', wraps=rules.of) as asked:
            out = sports_match._timed([event.id], rows, now, rules)
        self.assertEqual(reckoned.call_count, 2)
        self.assertEqual(asked.call_count, 1)
        # Every row still gets its own tuple, with the windows a per-row reckoning gives.
        want = []
        for event_id, channel_id, account_id, a, b in rows:
            for begin, end in sports_times.event_windows(a, b, event, rules.of(_league.tsdb_id), now):
                want.append((event_id, channel_id, account_id, begin, end, a))
        self.assertEqual(out, want)
        self.assertEqual(len(out), 41)


class ServerTimingTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_a_page_says_how_long_the_server_took(self):
        resp = self.t.client.get('/tags')
        self.assertEqual(resp.status_code, 200)
        parts = dict(p.strip().split(';dur=') for p in resp.headers['Server-Timing'].split(','))
        self.assertEqual(sorted(parts), ['cpu', 'total'])
        self.assertGreater(float(parts['total']), 0)
        self.assertGreaterEqual(float(parts['total']) + 5, float(parts['cpu']))

    def test_an_api_answer_carries_no_timing(self):
        resp = self.t.client.get('/api/nav-status')
        self.assertNotIn('Server-Timing', resp.headers)


if __name__ == '__main__':
    unittest.main()
