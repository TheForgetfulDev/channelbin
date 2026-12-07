"""What a play of the IPTV output leaves behind when it ends, and what a tune-in reads of the
play its own IPTV player is leaving (app/output_feed.py).

Four things are held here, each a path that ended or changed a play and missed something:

  - dev/docs/BUGS.md 2026-12-07 (the seat): a play that ended before its seat was asked for
    kept the seat when its launch then failed.
  - dev/docs/BUGS.md 2026-12-07 (the restart): a play live when ChannelBin stopped wrote no
    line in Recent plays.
  - a deleted login's in-memory lists are dropped, and its stop count is not.
  - a channel change to a group or a sports channel does not read the seat of the play its
    player is leaving as that account being full (dev/changelog/1876 did it for a channel).
"""
import json
import os
import sys
import time
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel, make_group  # noqa: E402

import app.connection_limits as connlim  # noqa: E402
import app.output_feed as feed  # noqa: E402
from app import db  # noqa: E402
from app.database import FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, OutputFeedLogin, OutputFeedPlay  # noqa: E402

FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        self.login = add_login('tv', 'tv-secret')
        self.account = make_account('Acct', max_connections=1)
        self.other = make_account('Other', max_connections=1)
        self.a = make_channel(self.account, name='Feed a')
        self.b = make_channel(self.other, name='Feed b')
        db.session.commit()

    def session(self, sid='s1', channel=None, **kw):
        channel = channel or self.a
        session = feed.RelaySession(
            id=sid, feed_id=feed.feed_id_for_channel(channel.id), label=f'channel {channel.id} ({channel.name})',
            client='10.0.0.2', group_id=None, channel_id=channel.id, channel_name=channel.name,
            account_id=channel.account_id, ring=feed.Ring(feed.READ_CHUNK * 2, 0),
            started_mono=time.monotonic(), app=self.t.app, **kw)
        with feed._lock:
            feed._sessions[session.id] = session
        return session


class SeatOfAnEndedPlayTests(_Case):
    """dev/docs/BUGS.md 2026-12-07: _launch() took or moved a seat for a play that had already
    ended, and released it only when ffmpeg started."""

    def seats(self):
        return connlim.seated_holder_ids('viewer')

    def test_a_failover_of_a_play_that_ended_does_not_keep_the_seat_when_ffmpeg_cannot_start(self):
        s = self.session()
        self.assertTrue(connlim.try_acquire(self.account.id, 'viewer', s.id))
        self.assertTrue(feed._finish(s, feed.REASON_CLIENT_GONE))
        self.assertNotIn(s.id, self.seats())
        with mock.patch.object(feed.subprocess, 'Popen', side_effect=OSError('no ffmpeg')):
            with self.assertRaises(feed.FeedRefused):
                feed._launch(s, self.b, None, first=False)
        self.assertNotIn(s.id, self.seats(), 'a seat held by a play that is over')

    def test_a_first_play_stopped_before_its_seat_does_not_keep_it(self):
        s = self.session()
        self.assertTrue(feed._finish(s, feed.REASON_STOPPED))
        with mock.patch.object(feed.subprocess, 'Popen', side_effect=OSError('no ffmpeg')):
            with self.assertRaises(feed.FeedRefused):
                feed._launch(s, self.a, None, first=True)
        self.assertNotIn(s.id, self.seats())

    def test_a_live_plays_failover_still_keeps_its_seat_for_the_next_channel(self):
        s = self.session()
        self.assertTrue(connlim.try_acquire(self.account.id, 'viewer', s.id))
        with mock.patch.object(feed.subprocess, 'Popen', side_effect=OSError('no ffmpeg')):
            with self.assertRaises(feed.FeedRefused):
                feed._launch(s, self.b, None, first=False)
        self.assertIn(s.id, self.seats(), 'the caller decides what a failed failover means')
        self.assertTrue(s.live)


class PlaysLiveAtShutdownTests(_Case):
    """dev/docs/BUGS.md 2026-12-07: the shutdown handler may not write the database, so a play
    it ended was in no line of Recent plays, no account's usage and no login's time watched."""

    def path(self):
        return os.path.join(self.t._tmpdir, feed.SHUTDOWN_SPOOL_NAME)

    def test_a_play_ended_by_the_shutdown_is_written_at_the_next_start(self):
        s = self.session(feed_login='tv', feed_login_id=self.login.id)
        s.started_mono = time.monotonic() - 90
        s.account_seconds = {self.account.id: 88.0}
        with mock.patch.object(feed, '_write_plays', side_effect=AssertionError('no database in the handler')):
            feed.kill_all_viewers()
        self.assertFalse(s.live)
        self.assertEqual(OutputFeedPlay.query.count(), 0)
        self.assertTrue(os.path.exists(self.path()))
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 1)
        row = OutputFeedPlay.query.one()
        self.assertEqual((row.kind, row.reason, row.feed_login), (FEED_PLAY_ENDED, feed.REASON_SHUTDOWN, 'tv'))
        self.assertGreaterEqual(row.seconds, 90)
        self.assertEqual(json.loads(row.account_seconds), {str(self.account.id): 88.0})
        self.assertIsInstance(row.first_at, datetime)
        self.assertGreaterEqual(db.session.get(OutputFeedLogin, self.login.id).watched_seconds, 90)
        self.assertFalse(os.path.exists(self.path()), 'written once')
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 0)

    def test_a_line_still_waiting_for_the_writer_is_kept_too(self):
        now = datetime.utcnow()
        with feed._lock:
            feed._play_queue.append({'kind': FEED_PLAY_REDIRECTED, 'at': now, 'feed_id': 7,
                                     'label': 'channel 7 (Seven)', 'client': '10.0.0.3'})
            feed._writer_app = self.t.app
        self.assertEqual(feed.spool_shutdown_plays(), 1)
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 1)
        self.assertEqual(OutputFeedPlay.query.one().kind, FEED_PLAY_REDIRECTED)

    def test_two_stops_with_no_start_between_keep_both(self):
        for sid in ('s1', 's2'):
            self.session(sid)
            feed.kill_all_viewers()
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 2)

    def test_a_write_that_fails_keeps_the_lines_for_the_next_start(self):
        self.session()
        feed.kill_all_viewers()
        with mock.patch.object(feed, '_write_plays', side_effect=RuntimeError('locked')):
            with self.assertLogs('app.output_feed', 'ERROR'):
                self.assertEqual(feed.recover_shutdown_plays(self.t.app), 0)
        self.assertTrue(os.path.exists(self.path()))
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 1)

    def test_a_file_that_is_not_a_list_of_lines_never_raises_out_of_the_handler(self):
        with open(self.path(), 'w', encoding='utf-8') as fh:
            fh.write('{"not": "a list"}')
        self.session()
        with self.assertLogs('app.output_feed', 'WARNING'):
            feed.kill_all_viewers()
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 1)

    def test_a_prune_that_fails_after_the_lines_are_written_does_not_write_them_twice(self):
        self.session()
        feed.kill_all_viewers()
        with mock.patch.object(feed, '_prune_plays', side_effect=RuntimeError('locked')):
            with self.assertLogs('app.output_feed', 'ERROR'):
                self.assertEqual(feed.recover_shutdown_plays(self.t.app), 1)
        self.assertFalse(os.path.exists(self.path()))
        self.assertEqual(OutputFeedPlay.query.count(), 1)

    def test_create_app_calls_the_recovery(self):
        """create_app() is where the lines are written: nothing else runs between a stop and
        the next page. A read of its source, since a second app on this one's pidfile is not
        something the test rig builds."""
        import inspect
        import app as app_pkg
        self.assertIn('recover_shutdown_plays(app)', inspect.getsource(app_pkg.create_app))


class DeletedLoginTests(_Case):
    def test_a_deleted_logins_lists_are_dropped_and_its_stop_count_is_kept(self):
        login_id = self.login.id
        feed.set_login_lineup(login_id, frozenset({feed.feed_id_for_channel(self.a.id)}), frozenset())
        feed.set_login_accounts(login_id, None)
        with feed._lock:
            feed._list_fetched[login_id] = datetime.utcnow()
        resp = self.t.client.delete(f'/api/iptv-output/logins/{login_id}')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        for name in ('_list_fetched', '_lineup_changes', '_lineup_now', '_accounts_changes', '_accounts_now'):
            self.assertNotIn(login_id, getattr(feed, name), name)
        # A tune-in the gate let in before the delete is refused on this count when it registers.
        self.assertEqual(feed._login_changes.get(login_id), 1)


class LeavingPlayTests(_Case):
    """A player changing channel asks for the new one before it closes the old one. The seat
    its old play holds is about to be the new play's, for a group and a sports channel as for
    a plain channel (dev/changelog/1876)."""

    def setUp(self):
        super().setUp()
        self.a.health_score, self.b.health_score = 90.0, 50.0
        self.group = make_group('Game feeds', members=[self.a, self.b])
        self.group.in_guide = True
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.account.id, 'viewer', 'old-play'))
        self.addCleanup(connlim.release, self.account.id, 'viewer', 'old-play')

    def test_a_group_tune_in_does_not_read_its_own_players_old_seat_as_a_full_account(self):
        fid = feed.feed_id_for_group(self.group.id)
        self.assertEqual(feed.resolve_play(fid).member.id, self.b.id, 'somebody else\'s seat still counts')
        self.assertEqual(feed.resolve_play(fid, leaving_id='old-play').member.id, self.a.id)

    def test_a_sports_tune_in_is_told_the_play_being_left(self):
        with mock.patch.object(feed, '_resolve_sports_play', return_value=None) as asked:
            feed.resolve_play(feed.SPORTS_FEED_BASE + 1, leaving_id='old-play')
        self.assertEqual(asked.call_args.args[-1], 'old-play')


if __name__ == '__main__':
    unittest.main()
