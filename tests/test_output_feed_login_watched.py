"""How long each IPTV output login has watched, and when it last did (OutputFeedLogin
.watched_seconds, .last_watched_at, .watched_since; dev/changelog/1858).

What these hold: an ended play adds its seconds to its login's total and moves its last time to
the play's end, in the commit that writes its line in Recent plays; a redirected tune-in moves the
last time and adds nothing; a refused play moves nothing; the last time never moves back; a
renamed login keeps its count because the count follows the row, not the username; a retried
write counts a play once; the Logins card shows the total with live plays' time so far, and
when it last watched; and step 165 fills the columns from what Recent plays still holds."""
import sqlite3
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy.exc import OperationalError

import app.output_feed as feed
from app import db
from app.database import FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, OutputFeedLogin, OutputFeedPlay
from tests.support.output_feed import FeedCase, feed_cfg

FRIEND, FRIEND_PASS = 'kim', 'couch42'


class _WatchedCase(FeedCase):
    def setUp(self):
        super().setUp()
        self.kim = OutputFeedLogin(name='Kim', username=FRIEND, password=FRIEND_PASS, max_streams=2)
        db.session.add(self.kim)
        db.session.commit()
        self.kim_id = self.kim.id

    def friend(self):
        return feed.feed_login_for(feed.feed_config(feed_cfg()), FRIEND, FRIEND_PASS)

    def play(self, seconds_ago=120):
        """A live relay session on Kim's login that started `seconds_ago`."""
        login = self.friend()
        s = feed.RelaySession(
            id=f'w-{time.monotonic_ns()}', feed_id=feed.feed_id_for_channel(self.alpha.id),
            label='channel (Alpha)', client='192.168.1.50', group_id=None,
            channel_id=self.alpha.id, channel_name='Alpha', account_id=self.account.id,
            ring=feed.Ring(1024, 0), started_mono=time.monotonic() - seconds_ago,
            app=self.t.app, feed_login_id=login.feed_login_id, feed_login=login.username)
        s.state = feed.STATE_STREAMING
        with feed._lock:
            feed._sessions[s.id] = s
        return s

    def kim_row(self):
        db.session.remove()
        return db.session.get(OutputFeedLogin, self.kim_id)

    def logins_card(self):
        page = self.client.get('/iptv-output').get_data(as_text=True)
        return page[page.index('id="of-logins"'):page.index('<div data-tab-panel="pip"')]


class WriteTests(_WatchedCase):
    def test_an_ended_play_adds_its_seconds_and_its_end_is_the_last_time(self):
        s = self.play(seconds_ago=125)
        self.assertTrue(feed.stop_session(s.id))
        feed.flush_play_log()
        line = OutputFeedPlay.query.filter_by(kind=FEED_PLAY_ENDED).one()
        row = self.kim_row()
        self.assertGreaterEqual(row.watched_seconds, 125)
        self.assertEqual(row.watched_seconds, line.seconds)
        self.assertEqual(row.last_watched_at, line.at)

    def test_two_plays_add_up(self):
        for ago in (60, 200):
            feed.stop_session(self.play(seconds_ago=ago).id)
        feed.flush_play_log()
        lines = OutputFeedPlay.query.filter_by(kind=FEED_PLAY_ENDED).all()
        self.assertEqual(self.kim_row().watched_seconds, sum(x.seconds for x in lines))

    def test_a_renamed_login_keeps_its_count(self):
        s = self.play(seconds_ago=90)
        row = db.session.get(OutputFeedLogin, self.kim_id)
        row.username = 'kim2'
        db.session.commit()
        feed.stop_session(s.id)
        feed.flush_play_log()
        self.assertGreaterEqual(self.kim_row().watched_seconds, 90)

    def test_a_refused_play_moves_nothing(self):
        token = feed._tuning_login.set(self.friend())
        try:
            feed._note_refused(5, 'channel (Alpha)', 'a', 'Nothing to play.')
        finally:
            feed._tuning_login.reset(token)
        feed.flush_play_log()
        row = self.kim_row()
        self.assertEqual((row.watched_seconds, row.last_watched_at), (0, None))

    def test_the_last_time_never_moves_back(self):
        new, old = datetime.utcnow(), datetime.utcnow() - timedelta(hours=3)
        base = {'kind': FEED_PLAY_ENDED, 'feed_id': 5, 'label': 'x', 'client': 'c',
                'feed_login': FRIEND, feed._LOGIN_ID_KEY: self.kim_id, 'seconds': 10}
        feed._write_plays([dict(base, at=new), dict(base, at=old)])
        row = self.kim_row()
        self.assertEqual(row.last_watched_at, new)
        self.assertEqual(row.watched_seconds, 20)

    def test_a_deleted_logins_play_still_writes_its_line(self):
        gone = self.kim_id
        db.session.delete(db.session.get(OutputFeedLogin, gone))
        db.session.commit()
        feed._write_plays([{'kind': FEED_PLAY_ENDED, 'at': datetime.utcnow(), 'feed_id': 5,
                            'label': 'x', 'client': 'c', 'feed_login': FRIEND,
                            feed._LOGIN_ID_KEY: gone, 'seconds': 10}])
        self.assertEqual(OutputFeedPlay.query.filter_by(feed_login=FRIEND).count(), 1)

    def test_a_retried_write_counts_the_play_once(self):
        real = db.session.commit
        calls = []

        def locked_once():
            calls.append(1)
            if len(calls) == 1:
                raise OperationalError('COMMIT', {}, Exception('database is locked'))
            return real()

        entry = {'kind': FEED_PLAY_ENDED, 'at': datetime.utcnow(), 'feed_id': 5, 'label': 'x',
                 'client': 'c', 'feed_login': FRIEND, feed._LOGIN_ID_KEY: self.kim_id, 'seconds': 30}
        with mock.patch.object(db.session, 'commit', side_effect=locked_once), \
                mock.patch('app.db_utils.time.sleep'):
            feed._write_plays([entry])
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(self.kim_row().watched_seconds, 30)
        self.assertEqual(OutputFeedPlay.query.count(), 1)


class RedirectTests(_WatchedCase):
    FEED = feed_cfg(mode=feed.MODE_REDIRECT)

    def test_a_redirected_tune_in_moves_the_last_time_and_adds_nothing(self):
        # The rig's own login plays straight from the provider (add_login()'s provider_direct).
        fid = feed.feed_id_for_channel(self.alpha.id)
        resp = self.client.get(f'/live/{self.login.username}/{self.PASSWORD}/{fid}.ts')
        self.assertEqual(resp.status_code, 302)
        feed.flush_play_log()
        line = OutputFeedPlay.query.filter_by(kind=FEED_PLAY_REDIRECTED).one()
        row = OutputFeedLogin.query.filter_by(username=self.login.username).one()
        self.assertEqual(row.last_watched_at, line.at)
        self.assertEqual(row.watched_seconds, 0)


class CardTests(_WatchedCase):
    def test_a_login_that_never_watched_says_so(self):
        card = self.logins_card()
        self.assertIn('>Watched</th>', card)
        self.assertIn('Never watched', card)
        # A play live at a shutdown is written at the next start (dev/changelog/1915), so the
        # card no longer says it is not counted.
        self.assertNotIn('restarts is not counted', card)

    def test_the_total_and_the_last_time_are_shown(self):
        row = db.session.get(OutputFeedLogin, self.kim_id)
        row.watched_seconds = 2 * 3600 + 5 * 60
        row.last_watched_at = datetime.utcnow() - timedelta(hours=3)
        db.session.commit()
        card = self.logins_card()
        self.assertIn('>2h 5m<', card)
        self.assertIn('Last watched 3 hours ago', card)

    def test_a_live_play_adds_its_time_so_far_and_says_watching_now(self):
        row = db.session.get(OutputFeedLogin, self.kim_id)
        row.watched_seconds = 3600
        db.session.commit()
        self.play(seconds_ago=30 * 60)
        card = self.logins_card()
        self.assertIn('>1h 30m<', card)
        self.assertIn('Watching now', card)


class MigrationTests(unittest.TestCase):
    def _db(self):
        conn = sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE output_feed_logins (id INTEGER PRIMARY KEY, username TEXT, '
                     'created_at DATETIME)')
        conn.execute('CREATE TABLE output_feed_plays (id INTEGER PRIMARY KEY, kind TEXT, at DATETIME, '
                     'first_at DATETIME, feed_login TEXT, seconds INTEGER)')
        conn.execute("INSERT INTO output_feed_logins (username, created_at) VALUES "
                     "('kim', '2026-11-01 00:00:00.000000'), ('new', '2026-11-20 00:00:00.000000'), "
                     "('idle', '2026-11-01 00:00:00.000000')")
        rows = [('ended', '2026-11-10 20:00:00.000000', 'kim', 600),
                ('ended', '2026-11-12 21:00:00.000000', 'kim', 300),
                ('redirected', '2026-11-14 22:00:00.000000', 'kim', 0),
                ('refused', '2026-11-15 22:00:00.000000', 'kim', 0),
                ('ended', '2026-11-21 20:00:00.000000', 'new', 120)]
        conn.executemany('INSERT INTO output_feed_plays (kind, at, first_at, feed_login, seconds) '
                         'VALUES (?, ?, ?, ?, ?)', [(k, a, a, u, s) for k, a, u, s in rows])
        conn.commit()
        return conn

    def _logins(self, conn):
        return {r[0]: r[1:] for r in conn.execute(
            'SELECT username, watched_seconds, last_watched_at, watched_since FROM output_feed_logins')}

    def test_step_165_fills_the_counts_from_recent_plays_and_runs_again(self):
        from app.migrations import _m165_output_login_watched
        conn = self._db()
        for _ in range(2):
            _m165_output_login_watched(conn, conn.cursor())
        got = self._logins(conn)
        # The log reaches back to its oldest line; a login made later counts from its creation.
        self.assertEqual(got['kim'], (900, '2026-11-14 22:00:00.000000', '2026-11-10 20:00:00.000000'))
        self.assertEqual(got['new'], (120, '2026-11-21 20:00:00.000000', '2026-11-20 00:00:00.000000'))
        self.assertEqual(got['idle'], (0, None, '2026-11-10 20:00:00.000000'))

    def test_a_line_from_before_the_login_was_made_is_not_counted(self):
        """A username reused by a login made later: the earlier login's lines are not its own."""
        from app.migrations import _m165_output_login_watched
        conn = self._db()
        conn.execute("INSERT INTO output_feed_plays (kind, at, first_at, feed_login, seconds) VALUES "
                     "('ended', '2026-11-18 20:00:00.000000', '2026-11-18 20:00:00.000000', 'new', 999)")
        conn.commit()
        _m165_output_login_watched(conn, conn.cursor())
        self.assertEqual(self._logins(conn)['new'][:2], (120, '2026-11-21 20:00:00.000000'))

    def test_an_interrupted_backfill_is_run_again(self):
        from app.migrations import _BF_OUTPUT_LOGIN_WATCHED, _m165_output_login_watched
        conn = self._db()
        _m165_output_login_watched(conn, conn.cursor())
        conn.execute('UPDATE output_feed_logins SET watched_seconds = 0')
        conn.execute('UPDATE migration_backfills SET completed_at = NULL WHERE name = ?',
                     (_BF_OUTPUT_LOGIN_WATCHED,))
        conn.commit()
        with self.assertLogs('app.migrations', 'WARNING'):
            _m165_output_login_watched(conn, conn.cursor())
        self.assertEqual(self._logins(conn)['kim'][0], 900)

    def test_a_finished_backfill_is_not_run_again(self):
        from app.migrations import _m165_output_login_watched
        conn = self._db()
        _m165_output_login_watched(conn, conn.cursor())
        conn.execute("UPDATE output_feed_logins SET watched_seconds = 5000 WHERE username = 'kim'")
        conn.commit()
        _m165_output_login_watched(conn, conn.cursor())
        self.assertEqual(self._logins(conn)['kim'][0], 5000)


if __name__ == '__main__':
    unittest.main()
