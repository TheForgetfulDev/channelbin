"""A league's quality choice over a game's channels (app/game_quality.py, dev/changelog/1807).

game_quality.judge() is pure: the format a choice lands on comes from the channel group engine
(channel_groups.plan_format_selection()) over every channel carrying the game, and the filter -
channel_groups.filter_by_format(), shared with a group's lock - reaches single channels only. A
channel never checked is never passed over, and zero survivors is an override. No dev/docs/BUGS.md
entry: a feature.

  python3 -m unittest tests.test_game_quality
"""
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import game_quality as gq  # noqa: E402
from app.channel_groups import filter_by_format  # noqa: E402
from app.database import TEST_STATUS_COMPLETED, TEST_STATUS_FAILED  # noqa: E402
from app.sports_times import (QUALITY_BALANCED, QUALITY_FORMAT, QUALITY_HEALTHIEST,  # noqa: E402
                              QUALITY_HIGHEST_BITRATE, QUALITY_HIGHEST_RESOLUTION, QUALITY_MOST_CHANNELS,
                              SIDE_OUTPUT, SIDE_RECORD)

HD, SD, HD50 = ('1920x1080', 59.94), ('1280x720', 59.94), ('1920x1080', 50)


def ch(i):
    return SimpleNamespace(id=i)


def test(fmt, kbps=4000, status=TEST_STATUS_COMPLETED):
    return SimpleNamespace(status=status, error_detail=None, resolution=fmt[0] if fmt else None,
                           fps=fmt[1] if fmt else None, bitrate_kbps=kbps, bits_per_pixel_frame=None,
                           test_started_at=datetime(2026, 11, 28), test_ended_at=datetime(2026, 11, 28))


class JudgeTests(unittest.TestCase):

    def setUp(self):
        # 1 and 2 at 720p (high bitrate), 3 at 1080p, 4 at 1080p50, 5 never checked, 6 failed.
        self.channels = [ch(i) for i in range(1, 7)]
        self.latest = {1: test(SD, 6000), 2: test(SD, 6000), 3: test(HD, 3000), 4: test(HD50, 3500),
                       6: test(None, status=TEST_STATUS_FAILED)}

    def judge(self, quality, fmt=None, group_ids=frozenset(), side=SIDE_RECORD):
        return gq.judge(gq.Choice(side, quality, fmt), self.channels, self.latest, group_ids)

    def test_no_format_preference_passes_nothing_over(self):
        v = self.judge(QUALITY_HEALTHIEST)
        self.assertEqual((v.key, v.passed, v.override), (None, [], False))
        self.assertEqual(v.words(), 'Healthiest channel: no channel is passed over for its format.')

    def test_each_strategy_lands_where_the_group_engine_does(self):
        self.assertEqual(self.judge(QUALITY_HIGHEST_RESOLUTION).key, ('1920x1080', 60))
        self.assertEqual(self.judge(QUALITY_HIGHEST_BITRATE).key, ('1280x720', 60))
        self.assertEqual(self.judge(QUALITY_MOST_CHANNELS).key, ('1280x720', 60))
        self.assertEqual(self.judge(QUALITY_BALANCED).key, ('1280x720', 60))

    def test_a_channel_never_checked_or_failed_is_never_passed_over(self):
        v = self.judge(QUALITY_HIGHEST_RESOLUTION)
        self.assertEqual(sorted(v.passed_ids), [1, 2, 4])
        self.assertFalse(v.passes(5) or v.passes(6))
        self.assertIn('3 channels measured in another format are passed over', v.words())

    def test_a_group_s_channels_count_toward_the_format_but_are_left_to_the_group(self):
        v = self.judge(QUALITY_HIGHEST_RESOLUTION, group_ids=frozenset({1}))
        self.assertEqual(v.key, ('1920x1080', 60))
        self.assertFalse(v.passes(1))
        self.assertTrue(v.passes(2))

    def test_a_channel_its_group_passes_over_is_passed_over_whatever_the_choice(self):
        v = self.judge(QUALITY_HEALTHIEST)
        self.assertEqual(v.passed, [])
        v = gq.judge(gq.Choice(SIDE_RECORD, QUALITY_HEALTHIEST), self.channels, self.latest, also_passed={3})
        self.assertEqual(sorted(v.passed_ids), [3])
        v = gq.judge(gq.Choice(SIDE_RECORD, QUALITY_HIGHEST_RESOLUTION), self.channels, self.latest,
                     also_passed={5})
        self.assertEqual(sorted(v.passed_ids), [1, 2, 4, 5])

    def test_a_chosen_format_nobody_carries_is_an_override_that_says_so(self):
        self.channels = [ch(1), ch(2)]
        v = self.judge(QUALITY_FORMAT, ('3840x2160', 50), side=SIDE_OUTPUT)
        self.assertTrue(v.override)
        self.assertEqual(v.passed, [])
        self.assertIn('it plays the best of them anyway', v.words())

    def test_a_group_left_in_the_list_means_no_override(self):
        self.channels = [ch(1), ch(2)]
        v = self.judge(QUALITY_FORMAT, ('3840x2160', 50), group_ids=frozenset({1}))
        self.assertFalse(v.override)
        self.assertEqual(sorted(v.passed_ids), [2])

    def test_a_format_not_chosen_yet_passes_nothing_over(self):
        v = self.judge(QUALITY_FORMAT, None)
        self.assertEqual(v.passed, [])
        self.assertIn('no format is chosen yet', v.words())

    def test_nothing_measured_yet_passes_nothing_over(self):
        self.latest = {}
        v = self.judge(QUALITY_HIGHEST_RESOLUTION)
        self.assertIsNone(v.key)
        self.assertIn('until a check measures one', v.words())

    def test_the_group_lock_and_the_league_share_one_filter(self):
        sel = filter_by_format(self.channels, ('1920x1080', 60), self.latest)
        self.assertEqual([c.id for c in sel.filtered], [1, 2, 4])
        self.assertEqual(filter_by_format(self.channels, None, self.latest).filtered, [])


if __name__ == '__main__':
    unittest.main()
