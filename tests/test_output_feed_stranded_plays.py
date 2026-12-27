"""An IPTV output play is never judged for a kill somebody else made, never left live with no
ffmpeg, and never alerted about when nothing is broken (app/output_feed.py).

Guards dev/docs/BUGS.md 2026-12-06 @ 08:38 PM: the reaper reads a play's ffmpeg a moment before it
judges it, and a clip swap or a recording's preemption can take that ffmpeg down in between;
an unexpected error after a play's channel was stopped left it live with nothing playing; a
waiting play cut because its login's accounts leave the game out raised an alert its tune-in
does not; and a move by hand counted a row of a stream the play had found dead.

  python3 -m unittest tests.test_output_feed_stranded_plays
"""
import time
from unittest import mock

import app.output_feed as feed
from tests.support.output_feed import FeedCase, receiver


class _Case(FeedCase):
    def waiting(self, **fields):
        s = self.session(feed.feed_id_of(self.alpha))
        s.state = feed.STATE_WAITING
        s.account_id = s.channel_id = None
        for k, v in fields.items():
            setattr(s, k, v)
        return s

    def game_elsewhere(self, s, **fields):
        play = feed.Play(s.feed_id, 'NHL 1', sports=True, why_none='its game is on another account')
        for k, v in fields.items():
            setattr(play, k, v)
        return play


class WaitingCutAlertTests(_Case):
    def cut(self, s, play):
        with mock.patch.object(feed, 'resolve_play', return_value=play), \
                mock.patch('app.alerts.create_alert') as alert:
            feed._recheck_locked(s)
        self.assertEqual(s.reason, feed.REASON_NO_MEMBER)
        return alert

    def test_a_game_on_no_usable_channel_ends_the_play_with_an_alert(self):
        s = self.waiting()
        self.assertEqual(self.cut(s, self.game_elsewhere(s)).call_count, 1)

    def test_a_game_outside_the_logins_own_accounts_ends_the_play_with_no_alert(self):
        s = self.waiting()
        self.assertEqual(self.cut(s, self.game_elsewhere(s, own_accounts=True)).call_count, 0)

    def test_a_preview_cut_on_its_waiting_screen_raises_no_alert(self):
        s = self.waiting(preview=True)
        self.assertEqual(self.cut(s, self.game_elsewhere(s)).call_count, 0)


class ClipSwapTests(_Case):
    def test_the_reaper_does_not_judge_a_clip_a_swap_took_down(self):
        s = self.waiting()
        stale = mock.Mock()
        stale.poll.return_value = -9
        receiver(s).proc = None                       # _stop_current() has detached it
        s.last_data_mono = None
        s.launched_mono = time.monotonic() - 3600
        feed._check_waiting(s, stale, time.monotonic())
        self.assertTrue(s.live, s.reason)

    def test_a_clip_that_exited_by_itself_still_ends_the_play(self):
        s = self.waiting()
        dead = mock.Mock()
        dead.poll.return_value = 1
        dead.pid = 0
        receiver(s).proc = dead
        with mock.patch.object(feed, 'terminate_or_kill'):
            feed._check_waiting(s, dead, time.monotonic())
        self.assertEqual(s.reason, feed.REASON_SCREEN_FAILED)


class StrandedPlayTests(_Case):
    def test_a_recheck_that_raises_after_its_clip_was_stopped_ends_the_play(self):
        s = self.waiting()
        receiver(s).proc = None
        with mock.patch.object(feed, '_recheck_locked', side_effect=RuntimeError('boom')):
            feed._recheck(s)
        self.assertEqual(s.reason, feed.REASON_SCREEN_FAILED)
        self.assertIn('boom', s.detail)

    def test_a_recheck_that_raises_with_its_clip_still_playing_leaves_the_play(self):
        s = self.waiting()
        receiver(s).proc = mock.Mock()
        with mock.patch.object(feed, '_recheck_locked', side_effect=RuntimeError('boom')), \
                mock.patch.object(feed, 'terminate_or_kill'):
            feed._recheck(s)
            self.assertTrue(s.live)

    def died(self, s, failover):
        with mock.patch.object(feed, '_judge_departure', return_value=None), \
                mock.patch.object(feed, '_departure_score', return_value=None), \
                mock.patch.object(feed, '_failover', side_effect=failover) as moved:
            feed._member_died(s, feed.REASON_FFMPEG_EXITED, '')
        return moved

    def test_a_failover_that_raises_after_stopping_the_channel_ends_the_play(self):
        s = self.session(feed.feed_id_for_group(self.group.id))
        s.fails_over = True
        receiver(s).proc = None                       # what _failover() leaves once it has detached

        def boom(*_a, **_k):
            raise RuntimeError('boom')
        self.died(s, boom)
        self.assertEqual(s.reason, feed.REASON_LAUNCH_FAILED)
        self.assertFalse(s._failing_over)

    def test_a_play_a_recording_is_moving_is_not_failed_over(self):
        s = self.session(feed.feed_id_for_group(self.group.id))
        s.fails_over = True
        s._moving = True
        moved = self.died(s, None)
        self.assertEqual(moved.call_count, 0)
        self.assertTrue(s.live)


class MoveByHandDeadStreamTests(_Case):
    def test_a_row_of_a_stream_found_dead_is_not_the_next_channel(self):
        s = self.session(feed.feed_id_for_group(self.group.id))
        s.dead_stream_keys.add('k')
        s.stream_rows['k'] = frozenset({self.member.id, 4242})
        with mock.patch.object(feed, 'resolve_play', return_value=None) as asked:
            with self.assertRaises(feed.FeedRefused):
                feed._next_channel_or_refuse(s)
        excluded = asked.call_args.kwargs['exclude_ids']
        self.assertLessEqual({self.member.id, 4242, s.channel_id}, set(excluded))


if __name__ == '__main__':
    import unittest
    unittest.main()
