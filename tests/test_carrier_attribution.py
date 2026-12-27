"""Who carried it: the subscription, login and host on every segment, check and play stretch,
and everything that reads them (dev/changelog/2028, DESIGN-provider-lineups.md 6).

The cast: `sub` is a subscription whose login `sub-login` it owns; `curated` is a curated
list synced as an account, which holds no login of its own and streams through `sub-login`.
A row on `curated`'s channels that names no carrier is counted on `curated`; one that names
`sub` is counted on `sub`.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_carrier_attribution
"""
import json
import logging
import os
import sqlite3
import sys
import time
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.iocount import IOCounter, all_engines  # noqa: E402
from tests.support.output_feed import add_login as add_feed_login  # noqa: E402
from app import account_stats, account_stats_view, channel_tester, db, migrations, recorder  # noqa: E402
from app import account_links as links  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app import output_feed as feed  # noqa: E402
from app.config import load_config as _real_load_config  # noqa: E402
from app.database import (  # noqa: E402
    Account, AccountLogin, AccountStatDay, AccountStatLoginDay, AccountStatState, Channel,
    ChannelEvent,
    ChannelTest, Login, OutputFeedPlay, OutputFeedPlayStretch, Provider, RecordingSegment,
    CHANNEL_FAILOVER_HEALTH_OBSERVATION, FEED_PLAY_ENDED, REC_STATUS_IN_PROGRESS,
)

# 2026-09-10 15:00 UTC = 11:00 in New York, well away from a DST change.
T0 = datetime(2026, 9, 10, 15, 0, 0)
DAY = '2026-09-10'
TODAY = date(2026, 9, 12)
HOST = 'h1.northwind.example'
URL = f'http://{HOST}/live/subuser/subpass/7.ts'


def _tz_config(*args, **kwargs):
    cfg = _real_load_config(*args, **kwargs)
    cfg.setdefault('display', {})['timezone'] = 'America/New_York'
    return cfg


class _Case(unittest.TestCase):
    """`sub` owns `sub-login`; `curated` shares it and holds nothing else."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        connlim._holders.clear()
        self.addCleanup(connlim._holders.clear)
        patcher = mock.patch('app.config.load_config', _tz_config)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sub = seed.make_account(name='Northwind Alpha', max_connections=1)
        self.curated = seed.make_account(name='Northwind Curated', max_connections=1)
        self.ch_sub = seed.make_channel(self.sub, name='News (alpha)')
        self.ch_cur = seed.make_channel(self.curated, name='News')
        self.ch_cur.stream_url = self.ch_cur.raw_stream_url = URL
        now = datetime.utcnow()
        self.login = Login(name='sub-login', username='subuser', password='subpass',
                           max_connections=1, playlist_account_id=self.sub.id,
                           home_account_id=self.sub.id, created_at=now, updated_at=now)
        db.session.add(self.login)
        db.session.flush()
        db.session.add(AccountLogin(account_id=self.sub.id, login_id=self.login.id, position=0))
        db.session.add(AccountLogin(account_id=self.curated.id, login_id=self.login.id, position=0))
        db.session.commit()
        self.sub_id, self.cur_id, self.login_id = self.sub.id, self.curated.id, self.login.id
        self.ch_cur_id = self.ch_cur.id

    def tearDown(self):
        account_stats.wait_for_catch_up(10)
        self.t.cleanup()

    def totals(self, account_id, window='all'):
        db.session.expire_all()
        return account_stats.windowed_stats([account_id], window, TODAY)[account_id]

    def stamp(self):
        return {'carrier_account_id': self.sub_id, 'login_id': self.login_id,
                'login_name': 'sub-login', 'host': HOST}


# ---------------------------------------------------------------------------
# Migration 175
# ---------------------------------------------------------------------------

_MODEL_DDL = ('CREATE TABLE "logins" (\n\tid INTEGER NOT NULL, \n\tname VARCHAR(100) NOT NULL, '
              '\n\tusername VARCHAR(255) NOT NULL, \n\tpassword VARCHAR(255) NOT NULL, '
              '\n\tmax_connections INTEGER, \n\tcreated_at DATETIME NOT NULL, '
              '\n\tupdated_at DATETIME NOT NULL, playlist_account_id INTEGER REFERENCES '
              'accounts (id), \n\tPRIMARY KEY (id)\n)')
_STEP_DDL = ('CREATE TABLE logins (\n    id                  INTEGER PRIMARY KEY,\n'
             '    name VARCHAR(100) NOT NULL, username VARCHAR(255) NOT NULL,\n'
             '    password VARCHAR(255) NOT NULL, max_connections INTEGER,\n'
             '    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,\n'
             '    playlist_account_id INTEGER REFERENCES accounts (id))')


class MigrationTests(unittest.TestCase):
    """Run against a bare sqlite3 file shaped like each vintage of the logins table."""

    def _db(self, ddl):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        cur = conn.cursor()
        cur.execute(ddl)
        cur.execute('CREATE UNIQUE INDEX uq_logins_playlist_account ON logins (playlist_account_id)')
        cur.execute('CREATE TABLE accounts (id INTEGER PRIMARY KEY)')
        cur.execute('CREATE TABLE account_logins (account_id INTEGER, login_id INTEGER)')
        for table in ('recording_segments', 'channel_tests', 'output_feed_play_stretches',
                      'channel_events', 'account_stat_state'):
            cur.execute(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY)')
        cur.executemany(
            'INSERT INTO logins (id, name, username, password, created_at, updated_at, '
            'playlist_account_id) VALUES (?, ?, ?, ?, 1, 1, ?)',
            [(1, 'from-playlist', 'u1', 'p', 5), (2, 'typed', 'u2', 'p', None),
             (8, 'held-by-nobody', 'u3', 'p', None)])
        cur.executemany('INSERT INTO account_logins VALUES (?, ?)', [(4, 1), (5, 1), (7, 2), (3, 2)])
        conn.commit()
        return conn, cur

    def test_both_vintages_are_rebuilt_and_a_deleted_id_is_never_issued_again(self):
        for ddl in (_MODEL_DDL, _STEP_DDL):
            with self.subTest(ddl=ddl[:28]):
                conn, cur = self._db(ddl)
                migrations._m175_carrier_attribution(conn, cur)
                sql = cur.execute("SELECT sql FROM sqlite_master WHERE name='logins'").fetchone()[0]
                self.assertIn('AUTOINCREMENT', sql)
                self.assertEqual(cur.execute('SELECT COUNT(*) FROM logins').fetchone()[0], 3)
                self.assertTrue(cur.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                                            "AND name='uq_logins_playlist_account'").fetchone(),
                                'the unique index is carried across the rebuild')
                cur.execute('DELETE FROM logins WHERE id = 8')
                cur.execute('INSERT INTO logins (name, username, password, created_at, updated_at) '
                            "VALUES ('new', 'u9', 'p', 1, 1)")
                self.assertEqual(cur.lastrowid, 9, 'id 8 was deleted and must not come back')

    def test_home_is_the_playlists_account_else_the_lowest_holder_and_the_log_says_so(self):
        conn, cur = self._db(_MODEL_DDL)
        with self.assertLogs('app.migrations', level=logging.WARNING) as logged:
            migrations._m175_carrier_attribution(conn, cur)
        self.assertEqual(dict(cur.execute('SELECT id, home_account_id FROM logins').fetchall()),
                         {1: 5, 2: 3, 8: None})
        self.assertTrue(any('"typed"' in line and 'account #3' in line for line in logged.output),
                        logged.output)

    def test_a_second_run_changes_nothing_and_an_interrupted_backfill_is_resumed_out_loud(self):
        conn, cur = self._db(_MODEL_DDL)
        migrations._m175_carrier_attribution(conn, cur)
        cur.execute('UPDATE logins SET home_account_id = 99 WHERE id = 1')
        conn.commit()
        migrations._m175_carrier_attribution(conn, cur)
        self.assertEqual(cur.execute('SELECT home_account_id FROM logins WHERE id = 1').fetchone()[0],
                         99, 'a finished backfill is not run again')
        # The crash state the ledger exists for: the column is there, the backfill never ran.
        cur.execute('UPDATE logins SET home_account_id = NULL')
        cur.execute('UPDATE migration_backfills SET completed_at = NULL WHERE name = ?',
                    (migrations._BF_LOGIN_HOME_ACCOUNT,))
        conn.commit()
        with self.assertLogs('app.migrations', level=logging.WARNING) as logged:
            migrations._m175_carrier_attribution(conn, cur)
        self.assertTrue(any('did not finish' in line for line in logged.output), logged.output)
        self.assertEqual(cur.execute('SELECT home_account_id FROM logins WHERE id = 1').fetchone()[0], 5)

    def test_every_stamp_column_and_the_login_ledger_exist_afterward(self):
        conn, cur = self._db(_STEP_DDL)
        migrations._m175_carrier_attribution(conn, cur)

        def cols(table):
            return {r[1] for r in cur.execute(f'PRAGMA table_info({table})')}
        five = {'carrier_account_id', 'login_id', 'login_name', 'host', 'counted_on_lineup_id'}
        self.assertLessEqual(five, cols('recording_segments'))
        self.assertLessEqual(five, cols('channel_tests'))
        self.assertLessEqual({'carrier_account_id', 'login_id', 'counted_on_lineup_id'},
                             cols('output_feed_play_stretches'))
        self.assertLessEqual({'carrier_account_id', 'login_id'}, cols('channel_events'))
        self.assertIn('carrier_since', cols('account_stat_state'))
        self.assertIn('login_name', cols('account_stat_login_days'))

    def test_an_unknown_logins_ddl_is_refused_not_half_rebuilt(self):
        with self.assertRaises(RuntimeError):
            migrations._logins_autoincrement_ddl('CREATE TABLE logins (ident TEXT)', 'tmp')


# ---------------------------------------------------------------------------
# The launch render and the home account
# ---------------------------------------------------------------------------

class CarrierTests(_Case):

    def test_a_shared_login_names_its_home_account_not_the_channels(self):
        self.assertTrue(connlim.try_acquire(self.cur_id, 'recording', 11))
        carrier = links.render_held_login(URL, self.cur_id, 'recording', 11).carrier
        self.assertEqual(carrier, links.Carrier(self.sub_id, self.login_id, 'sub-login', HOST))
        self.assertNotIn('subpass', json.dumps(carrier.columns()))
        self.assertNotIn('subuser', json.dumps(carrier.columns()))

    def test_a_seat_on_a_login_the_account_no_longer_lists_has_no_carrier_account_and_says_so(self):
        self.assertTrue(connlim.try_acquire(self.cur_id, 'recording', 11))
        AccountLogin.query.filter_by(account_id=self.cur_id).delete()
        db.session.commit()
        with self.assertLogs('app.account_links', level=logging.WARNING) as logged:
            carrier = links.render_held_login(URL, self.cur_id, 'recording', 11).carrier
        self.assertEqual(carrier, links.Carrier(None, self.login_id, None, HOST))
        self.assertTrue(any('no carrier account' in line for line in logged.output), logged.output)

    def test_an_account_with_no_logins_carries_itself(self):
        plain = seed.make_account(name='Plain', max_connections=1)
        db.session.commit()
        self.assertTrue(connlim.try_acquire(plain.id, 'recording', 12))
        carrier = links.render_held_login(URL, plain.id, 'recording', 12).carrier
        self.assertEqual(carrier, links.Carrier(plain.id, None, None, HOST))

    def test_the_render_costs_no_query_more_for_the_carrier(self):
        """Characterization: the launch path's query count is pinned, so a later change that
        reads the carrier from the database at launch fails here (a diagnostic must never
        delay a capture)."""
        plain = seed.make_account(name='Plain', max_connections=1)
        db.session.commit()
        connlim.try_acquire(plain.id, 'recording', 12)
        connlim.try_acquire(self.cur_id, 'recording', 11)
        with IOCounter(all_engines()) as none_listed:
            links.render_held_login(URL, plain.id, 'recording', 12)
        with IOCounter(all_engines()) as listed:
            links.render_held_login(URL, self.cur_id, 'recording', 11)
        self.assertEqual(none_listed.queries, 0)
        self.assertEqual(listed.queries, 2, listed.statements)   # the login rows, their hosts

    def test_a_typed_login_and_a_playlists_login_are_homed_where_they_were_added(self):
        plain = seed.make_account(name='Plain', max_connections=1)
        db.session.commit()
        row = links.add_login(plain.id, 'spare', 'spareuser', 'sparepass', 1)
        self.assertEqual(db.session.get(Login, row.id).home_account_id, plain.id)

    def test_the_home_moves_only_when_its_account_gives_the_login_up_while_another_holds_it(self):
        links.remove_login(self.cur_id, self.login_id)
        db.session.expire_all()
        self.assertEqual(db.session.get(Login, self.login_id).home_account_id, self.sub_id,
                         'a sharer leaving moves nothing')
        db.session.add(AccountLogin(account_id=self.cur_id, login_id=self.login_id, position=0))
        login = db.session.get(Login, self.login_id)
        login.playlist_account_id = None    # a typed login, which its home may remove
        db.session.commit()
        links.remove_login(self.sub_id, self.login_id)
        db.session.expire_all()
        self.assertEqual(db.session.get(Login, self.login_id).home_account_id, self.cur_id)

    def test_deleting_the_home_account_hands_the_login_to_the_lowest_holder(self):
        links.delete_logins_for_account(self.sub_id)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(db.session.get(Login, self.login_id).home_account_id, self.cur_id)


# ---------------------------------------------------------------------------
# The stamp, at each launch site
# ---------------------------------------------------------------------------

class StampTests(_Case):

    def test_a_segment_row_says_who_carried_it(self):
        rec = seed.make_recording(status=REC_STATUS_IN_PROGRESS, channel_id=self.ch_cur.id, url=URL)
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.cur_id, 'recording', rec.id))
        cfg = _tz_config()
        cfg['recording']['dvr_output_dir'] = self.t._tmpdir
        cfg['ffmpeg']['extra_output_args'] = []
        fake = mock.MagicMock(pid=4242)
        fake.poll.return_value = None
        with mock.patch('app.recorder.load_config', return_value=cfg), \
                mock.patch('app.recorder._reresolve_channel_url'), \
                mock.patch('app.recorder.pick_hls_variant', return_value=None), \
                mock.patch('app.recorder.subprocess.Popen', return_value=fake):
            recorder._launch_segment(self.t.app, rec.id, seg_num=1)
        db.session.expire_all()
        seg = RecordingSegment.query.filter_by(recording_id=rec.id).one()
        self.assertEqual((seg.carrier_account_id, seg.login_id, seg.login_name, seg.host),
                         (self.sub_id, self.login_id, 'sub-login', HOST))
        self.assertIsNone(seg.counted_on_lineup_id, 'written by the conversion only')

    def test_a_check_row_says_who_carried_it(self):
        self.addCleanup(channel_tester._end_run)
        with mock.patch.object(channel_tester.subprocess, 'Popen', side_effect=OSError('no ffmpeg')), \
                mock.patch.object(channel_tester, 'wait_for_file_data', lambda *a, **kw: False), \
                mock.patch.object(channel_tester, '_interruptible_sleep', lambda *a, **kw: None):
            test_id = channel_tester.run_channel_test(self.t.app, self.ch_cur.id)
        db.session.expire_all()
        row = db.session.get(ChannelTest, test_id)
        self.assertEqual((row.carrier_account_id, row.login_id, row.login_name, row.host),
                         (self.sub_id, self.login_id, 'sub-login', HOST))

    def test_a_failover_event_takes_its_carrier_from_the_segment_it_left(self):
        from app.health_score import apply_failover_health_observation
        rec = seed.make_recording(status=REC_STATUS_IN_PROGRESS, channel_id=self.ch_cur.id,
                                  start_time=datetime.utcnow() - timedelta(minutes=20))
        seed.make_segment(rec, self.ch_cur, datetime.utcnow() - timedelta(minutes=20), None, 1,
                          **self.stamp())
        db.session.commit()
        scored = apply_failover_health_observation(self.t.app, self.ch_cur.id, rec.id, 'stalled')
        db.session.expire_all()
        event = db.session.get(ChannelEvent, scored.event_id)
        self.assertEqual(event.event_type, CHANNEL_FAILOVER_HEALTH_OBSERVATION)
        self.assertEqual((event.carrier_account_id, event.login_id), (self.sub_id, self.login_id))


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------

class FoldTests(_Case):

    def _segment(self, start=T0, hours=1, **kw):
        rec = seed.make_recording(status='COMPLETED', channel_id=self.ch_cur.id,
                                  start_time=start, stop_time=start + timedelta(hours=hours))
        seg = seed.make_segment(rec, self.ch_cur, start, start + timedelta(hours=hours), 1,
                                stall_count=2, **kw)
        db.session.commit()
        return seg

    def test_a_carried_segment_is_the_carriers_and_an_unstamped_one_its_channels_accounts(self):
        self._segment(**self.stamp())
        self._segment(start=T0 - timedelta(days=1), hours=2)
        account_stats.refresh_ledger()
        sub, cur = self.totals(self.sub_id), self.totals(self.cur_id)
        self.assertEqual((sub['capture_seconds'], sub['recordings'], sub['stalls']), (3600, 1, 2))
        self.assertEqual((cur['capture_seconds'], cur['recordings'], cur['stalls']), (7200, 1, 2),
                         'a row from before the stamp stays where it was counted')

    def test_a_row_counted_on_a_lineup_is_no_accounts(self):
        self._segment(counted_on_lineup_id=1)
        account_stats.refresh_ledger()
        self.assertEqual(AccountStatDay.query.count(), 0)

    def test_checks_failovers_and_plays_follow_the_carrier(self):
        seed.make_channel_test(self.ch_cur, status='COMPLETED', test_started_at=T0,
                               test_ended_at=T0 + timedelta(seconds=30), **self.stamp())
        seed.make_channel_test(self.ch_cur, status='FAILED', test_started_at=T0,
                               test_ended_at=T0 + timedelta(seconds=30), **self.stamp())
        db.session.add(ChannelEvent(channel_id=self.ch_cur.id, timestamp=T0,
                                    event_type=CHANNEL_FAILOVER_HEALTH_OBSERVATION,
                                    carrier_account_id=self.sub_id, login_id=self.login_id))
        play = OutputFeedPlay(kind=FEED_PLAY_ENDED, at=T0 + timedelta(hours=1), first_at=T0,
                              feed_id=1, account_id=self.cur_id,
                              account_seconds=json.dumps({str(self.cur_id): 900.0}))
        db.session.add(play)
        db.session.flush()
        db.session.add(OutputFeedPlayStretch(
            play_id=play.id, position=0, channel_id=self.ch_cur.id, channel_name='News',
            account_id=self.cur_id, carrier_account_id=self.sub_id, login_id=self.login_id,
            login_name='sub-login', host=HOST, started_at=T0,
            ended_at=T0 + timedelta(minutes=15), seconds=900))
        db.session.commit()
        account_stats.refresh_ledger()
        sub, cur = self.totals(self.sub_id), self.totals(self.cur_id)
        self.assertEqual((sub['checks_passed'], sub['checks_failed'], sub['failovers_away'],
                          sub['output_seconds']), (1, 1, 1, 900))
        self.assertEqual((cur['checks_passed'], cur['checks_failed'], cur['failovers_away'],
                          cur['output_seconds']), (0, 0, 0, 0))

    def test_a_play_with_no_carried_stretch_is_split_as_before(self):
        play = OutputFeedPlay(kind=FEED_PLAY_ENDED, at=T0 + timedelta(hours=1), first_at=T0,
                              feed_id=1, account_id=self.cur_id,
                              account_seconds=json.dumps({str(self.cur_id): 900.0}))
        db.session.add(play)
        db.session.flush()
        db.session.add(OutputFeedPlayStretch(
            play_id=play.id, position=0, channel_id=self.ch_cur.id, channel_name='News',
            account_id=self.cur_id, login_name='sub-login', host=HOST, started_at=T0,
            ended_at=T0 + timedelta(minutes=15), seconds=900))
        db.session.commit()
        account_stats.refresh_ledger()
        self.assertEqual(self.totals(self.cur_id)['output_seconds'], 900)
        self.assertEqual(self.totals(self.sub_id)['output_seconds'], 0)

    def test_the_login_ledger_holds_each_logins_part_and_never_more_than_its_account(self):
        self._segment(**self.stamp())
        self._segment(start=T0 + timedelta(hours=2), hours=1)   # the channel's own, no login
        seed.make_channel_test(self.ch_sub, status='COMPLETED', test_started_at=T0,
                               test_ended_at=T0 + timedelta(seconds=30), **self.stamp())
        db.session.commit()
        account_stats.refresh_ledger()
        db.session.expire_all()
        row = AccountStatLoginDay.query.one()
        self.assertEqual((row.account_id, row.login_id, row.day, row.login_name),
                         (self.sub_id, self.login_id, DAY, 'sub-login'))
        self.assertEqual((row.capture_seconds, row.segments, row.recordings, row.checks_passed),
                         (3600, 1, 1, 1))
        account = AccountStatDay.query.filter_by(account_id=self.sub_id, day=DAY).one()
        for column in account_stats._LEDGER_COLUMNS:
            self.assertLessEqual(getattr(row, column), getattr(account, column), column)
        by_login = account_stats.login_windowed_stats([self.sub_id], 'all', TODAY)[self.sub_id]
        self.assertEqual([(r['name'], r['capture_seconds'], r['deleted']) for r in by_login],
                         [('sub-login', 3600, False)])

    def test_a_recording_on_two_logins_is_one_for_the_account_and_one_for_each_login(self):
        now = datetime.utcnow()
        spare = Login(name='spare', username='spareuser', password='sparepass', max_connections=1,
                      home_account_id=self.sub_id, created_at=now, updated_at=now)
        db.session.add(spare)
        db.session.flush()
        rec = seed.make_recording(status='COMPLETED', channel_id=self.ch_cur.id,
                                  start_time=T0, stop_time=T0 + timedelta(hours=2))
        seed.make_segment(rec, self.ch_cur, T0, T0 + timedelta(hours=1), 1, **self.stamp())
        seed.make_segment(rec, self.ch_cur, T0 + timedelta(hours=1), T0 + timedelta(hours=2), 2,
                          carrier_account_id=self.sub_id, login_id=spare.id, login_name='spare',
                          host=HOST)
        seed.make_segment(rec, self.ch_cur, T0 + timedelta(hours=2), T0 + timedelta(hours=3), 3,
                          **self.stamp())
        db.session.commit()
        account_stats.refresh_ledger()
        self.assertEqual(self.totals(self.sub_id)['recordings'], 1)
        by_login = account_stats.login_windowed_stats([self.sub_id], 'all', TODAY)[self.sub_id]
        self.assertEqual([(r['name'], r['recordings'], r['segments']) for r in by_login],
                         [('spare', 1, 1), ('sub-login', 1, 2)])

    def test_a_carried_play_counts_an_uncarried_stretch_on_its_own_account_and_no_other_plays(self):
        other = OutputFeedPlay(kind='refused', at=T0, first_at=T0, feed_id=1, account_id=self.cur_id)
        play = OutputFeedPlay(kind=FEED_PLAY_ENDED, at=T0 + timedelta(hours=1), first_at=T0,
                              feed_id=1, account_id=self.cur_id,
                              account_seconds=json.dumps({str(self.cur_id): 900.0}))
        db.session.add_all([other, play])
        db.session.flush()
        for position, (play_id, carrier, seconds) in enumerate((
                (play.id, self.sub_id, 600), (play.id, None, 300), (other.id, self.sub_id, 5000))):
            db.session.add(OutputFeedPlayStretch(
                play_id=play_id, position=position, channel_id=self.ch_cur.id, channel_name='News',
                account_id=self.cur_id, carrier_account_id=carrier,
                login_id=self.login_id if carrier else None, started_at=T0,
                ended_at=T0 + timedelta(seconds=seconds), seconds=seconds))
        db.session.commit()
        account_stats.refresh_ledger()
        self.assertEqual(self.totals(self.sub_id)['output_seconds'], 600)
        self.assertEqual(self.totals(self.cur_id)['output_seconds'], 300)

    def test_a_stretch_read_from_a_recordings_file_is_no_accounts_time(self):
        """dev/docs/DESIGN-shared-connection.md 7: a play that read a recording's file used no
        connection of its own, and the recording's segment is already that connection's time."""
        play = OutputFeedPlay(kind=FEED_PLAY_ENDED, at=T0 + timedelta(hours=1), first_at=T0,
                              feed_id=1, account_id=self.cur_id,
                              account_seconds=json.dumps({str(self.cur_id): 300.0}))
        db.session.add(play)
        db.session.flush()
        for position, (rode, seconds) in enumerate(((41, 600), (None, 300))):
            db.session.add(OutputFeedPlayStretch(
                play_id=play.id, position=position, channel_id=self.ch_cur.id, channel_name='News',
                account_id=self.cur_id, carrier_account_id=self.sub_id, login_id=self.login_id,
                started_at=T0, ended_at=T0 + timedelta(seconds=seconds), seconds=seconds,
                rode_recording_id=rode))
        db.session.commit()
        account_stats.refresh_ledger()
        self.assertEqual(self.totals(self.sub_id)['output_seconds'], 300,
                         'the ridden stretch was charged to the account a second time')

    def test_a_test_status_the_ledger_does_not_know_is_counted_nowhere_out_loud(self):
        seed.make_channel_test(self.ch_cur, status='SOMETHING_NEW', test_started_at=T0,
                               test_ended_at=T0 + timedelta(seconds=30))
        db.session.commit()
        with self.assertLogs('app.account_stats', level=logging.WARNING) as logged:
            account_stats.refresh_ledger()
        self.assertTrue(any('SOMETHING_NEW' in line for line in logged.output), logged.output)
        self.assertEqual(AccountStatDay.query.count(), 0)

    def test_a_deleted_logins_days_stay_under_the_name_it_had(self):
        self._segment(**self.stamp())
        account_stats.refresh_ledger()
        AccountLogin.query.delete()
        Login.query.delete()
        db.session.commit()
        by_login = account_stats.login_windowed_stats([self.sub_id], 'all', TODAY)[self.sub_id]
        self.assertEqual([(r['name'], r['deleted']) for r in by_login], [('sub-login', True)])

    def test_the_first_carried_day_is_recorded_once_and_a_rebuild_gives_the_same_ledger(self):
        self._segment(start=T0 - timedelta(days=3))
        self._segment(**self.stamp())
        self._segment(start=T0 + timedelta(days=1), **self.stamp())
        account_stats.refresh_ledger()
        self.assertEqual(account_stats.carrier_since(), date(2026, 9, 10))

        def snapshot():
            db.session.expire_all()
            days = sorted((r.account_id, r.day, r.capture_seconds, r.segments, r.recordings)
                          for r in AccountStatDay.query.all())
            logins = sorted((r.account_id, r.login_id, r.day, r.capture_seconds, r.login_name)
                            for r in AccountStatLoginDay.query.all())
            return days, logins
        before = snapshot()
        self.assertTrue(before[1])
        account_stats.rebuild_ledger()
        account_stats.wait_for_catch_up(10)
        self.assertEqual(snapshot(), before)
        self.assertEqual(account_stats.carrier_since(), date(2026, 9, 10))

    def test_deleting_an_account_takes_its_login_days(self):
        self._segment(**self.stamp())
        account_stats.refresh_ledger()
        self.assertEqual(AccountStatLoginDay.query.count(), 1)
        from app.routes.accounts import _delete_account_and_jobs
        deleted, _name = _delete_account_and_jobs(self.sub_id)
        self.assertTrue(deleted)
        db.session.expire_all()
        self.assertEqual(AccountStatLoginDay.query.count(), 0)


# ---------------------------------------------------------------------------
# What a person sees
# ---------------------------------------------------------------------------

class UsageSectionTests(_Case):

    def _carried_hour(self, start=None):
        start = start or datetime.utcnow() - timedelta(hours=3)
        channel = db.session.get(Channel, self.ch_cur_id)
        rec = seed.make_recording(status='COMPLETED', channel_id=channel.id,
                                  start_time=start, stop_time=start + timedelta(hours=1))
        seed.make_segment(rec, channel, start, start + timedelta(hours=1), 1, **self.stamp())
        db.session.commit()

    def _ctx(self, window='7d', account_ids=None):
        db.session.remove()
        return account_stats_view.section_context(window, _tz_config(), self.t.app,
                                                  account_ids=account_ids)

    def test_the_notice_names_the_list_and_goes_when_the_window_no_longer_reaches_back(self):
        ctx = self._ctx()
        self.assertIn("So far, time on Northwind Curated's channels has been counted on "
                      'Northwind Curated', ctx['carrier_notice'])
        self._carried_hour()
        ctx = self._ctx('all')
        self.assertRegex(ctx['carrier_notice'],
                         r"^Before \w{3} \d{1,2}, \d{4}, time on Northwind Curated's channels "
                         r'was counted on Northwind Curated and not on the account whose login '
                         r'carried it\.$')
        state = db.session.get(AccountStatState, 1)
        state.carrier_since = (account_stats.today_local() - timedelta(days=30)).isoformat()
        db.session.commit()
        self.assertIsNone(self._ctx('7d')['carrier_notice'])
        self.assertIsNotNone(self._ctx('90d')['carrier_notice'])

    def test_no_notice_where_no_login_is_shared(self):
        AccountLogin.query.filter_by(account_id=self.cur_id).delete()
        db.session.commit()
        self.assertIsNone(self._ctx('all')['carrier_notice'])

    def test_a_provider_total_is_its_accounts_added_up_on_the_list_and_on_one_accounts_page(self):
        provider = Provider(name='Northwind')
        db.session.add(provider)
        db.session.flush()
        db.session.get(Account, self.sub_id).provider_id = provider.id
        db.session.get(Account, self.cur_id).provider_id = provider.id
        start = datetime.utcnow() - timedelta(hours=5)
        rec = seed.make_recording(status='COMPLETED', channel_id=self.ch_cur_id,
                                  start_time=start, stop_time=start + timedelta(hours=1))
        seed.make_segment(rec, self.ch_cur, start, start + timedelta(minutes=30), 1)
        db.session.commit()
        self._carried_hour()
        for ids in (None, [self.sub_id]):
            ctx = self._ctx('7d', ids)
            self.assertEqual([(p['name'], p['count'], p['totals']['capture_seconds'])
                              for p in ctx['provider_totals']], [('Northwind', 2, 5400)])
        page = self.t.client.get('/accounts').get_data(as_text=True)
        self.assertIn('All of Northwind (2 accounts)', page)
        page = self.t.client.get(f'/accounts/{self.sub_id}').get_data(as_text=True)
        self.assertIn('data-provider-total', page)
        self.assertIn('All 2 accounts on Northwind together', page)

    def test_an_account_with_two_logins_lists_each_and_one_with_one_does_not(self):
        self._carried_hour()
        page = self.t.client.get(f'/accounts/{self.sub_id}').get_data(as_text=True)
        self.assertNotIn('data-usage-logins', page, 'one login is the account: no table')
        links.add_login(self.sub_id, 'spare', 'spareuser', 'sparepass', 1)
        page = self.t.client.get(f'/accounts/{self.sub_id}').get_data(as_text=True)
        self.assertIn('data-usage-logins', page)
        self.assertIn('sub-login', page.split('data-usage-logins', 1)[1])
        self.assertNotIn('subpass', page.split('data-usage-logins', 1)[1].split('</table>', 1)[0])


class PageTests(_Case):

    def test_the_recording_page_names_the_account_login_and_host_of_a_segment(self):
        rec = seed.make_recording(status='COMPLETED', channel_id=self.ch_cur.id,
                                  start_time=T0, stop_time=T0 + timedelta(hours=2))
        seed.make_segment(rec, self.ch_cur, T0, T0 + timedelta(hours=1), 1, **self.stamp())
        seed.make_segment(rec, self.ch_cur, T0 + timedelta(hours=1), T0 + timedelta(hours=2), 2)
        db.session.commit()
        page = self.t.client.get(f'/recordings/{rec.id}').get_data(as_text=True)
        self.assertEqual(page.count('data-seg-carrier'), 1, 'only the segment that says so')
        line = ' '.join(page.split('data-seg-carrier>', 1)[1].split('</div>', 1)[0].split())
        self.assertIn('Streamed through', line)
        self.assertIn('Northwind Alpha</a>, login "sub-login", on ' + HOST, line.replace('&#34;', '"'))
        self.assertNotIn('subpass', page)

    def test_the_channel_page_says_what_a_check_was_opened_through(self):
        seed.make_channel_test(self.ch_cur, status='FAILED', test_started_at=T0,
                               test_ended_at=T0 + timedelta(seconds=30), **self.stamp())
        db.session.commit()
        page = self.t.client.get(f'/channels/{self.ch_cur.id}').get_data(as_text=True)
        line = ' '.join(page.split('data-test-carrier>', 1)[1].split('</div>', 1)[0].split())
        self.assertEqual(line.replace('&#34;', '"'),
                         f'Through Northwind Alpha, login "sub-login", on {HOST}')


# ---------------------------------------------------------------------------
# The IPTV output's account switches
# ---------------------------------------------------------------------------

FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}


class OutputSwitchTests(_Case):

    def setUp(self):
        super().setUp()
        add_feed_login('tv', 'tv-secret')

    def tearDown(self):
        feed.stop_all()
        super().tearDown()

    def _session(self, sid='s1', register=True, **kw):
        session = feed.RelaySession(
            id=sid, feed_id=feed.feed_id_of(self.ch_cur), label='channel (News)',
            client='10.0.0.2', group_id=None, channel_id=self.ch_cur.id, channel_name='News',
            account_id=self.cur_id, ring=feed.Ring(feed.READ_CHUNK * 2, 0),
            started_mono=time.monotonic(), app=self.t.app, **kw)
        if register:
            with feed._lock:
                feed._sessions[session.id] = session
        return session

    def test_no_seat_on_a_login_whose_home_account_is_off_for_the_output(self):
        only_list = frozenset({self.cur_id})
        self.assertFalse(connlim.try_acquire(self.cur_id, 'viewer', 's1', only_list),
                         'the only login belongs to an account the output is switched off for')
        self.assertEqual(connlim.seat_standing([self.cur_id], 'viewer', carriers=only_list),
                         {self.cur_id: connlim.SEAT_NONE})
        both = frozenset({self.cur_id, self.sub_id})
        self.assertEqual(connlim.seat_standing([self.cur_id], 'viewer', carriers=both),
                         {self.cur_id: connlim.SEAT_FREE})
        self.assertTrue(connlim.try_acquire(self.cur_id, 'viewer', 's1', both))
        self.assertTrue(connlim.try_acquire(self.cur_id, 'viewer', 's1', only_list),
                        'a seat already held is kept')
        connlim.release(self.cur_id, 'viewer', 's1')
        self.assertTrue(connlim.try_acquire(self.cur_id, 'viewer', 's2'), 'no list, no limit')

    def test_a_refused_seat_says_whose_logins_it_would_have_used(self):
        words = feed._seat_refusal(self.ch_cur, frozenset({self.cur_id}))
        self.assertIn('Northwind Curated streams through the logins of accounts', words)
        # A login with no home recorded is usable, so then the account was only full.
        db.session.get(Login, self.login_id).home_account_id = None
        db.session.commit()
        self.assertIn('connection limit', feed._seat_refusal(self.ch_cur, frozenset({self.cur_id})))

    def test_a_seat_is_not_moved_onto_a_login_whose_home_account_is_off(self):
        plain = seed.make_account(name='Plain', max_connections=1)
        db.session.commit()
        self.assertTrue(connlim.try_acquire(plain.id, 'viewer', 's1'))
        allowed = frozenset({plain.id, self.cur_id})
        self.assertFalse(connlim.move_seat('viewer', 's1', plain.id, self.cur_id, allowed))
        self.assertEqual(connlim.holder_counts(), {plain.id: 1}, 'left exactly where it was')
        self.assertTrue(connlim.move_seat('viewer', 's1', plain.id, self.cur_id,
                                          allowed | {self.sub_id}))

    def test_the_launch_names_the_carrier_and_switching_it_off_ends_the_play(self):
        s = self._session()
        self.assertTrue(connlim.try_acquire(self.cur_id, 'viewer', s.id))
        from tests.test_output_feed_stretches import _sleeper
        with mock.patch.object(feed.subprocess, 'Popen', side_effect=lambda *a, **k: _sleeper()):
            feed._launch(s, self.ch_cur, None, first=False)
        self.assertEqual(s.carrier_account_id, self.sub_id)
        leg = s.stretches[-1]
        self.assertEqual((leg.carrier_account_id, leg.login_id), (self.sub_id, self.login_id))
        self.assertEqual(leg.entry()['carrier_account_id'], self.sub_id)
        self.assertEqual(feed.stop_account(self.sub_id), 1,
                         "the list's channel was streaming on this account's login")
        self.assertFalse(s.live)

    def test_a_logins_own_accounts_are_asked_of_the_carrier_too(self):
        s = self._session(register=False)
        s.carrier_account_id = self.sub_id
        self.assertTrue(feed._outside_accounts(s, frozenset({self.cur_id}), frozenset({self.cur_id})))
        self.assertFalse(feed._outside_accounts(
            s, frozenset({self.cur_id, self.sub_id}), frozenset({self.cur_id, self.sub_id})))

    def test_the_play_log_stores_the_carrier_on_the_stretch(self):
        entry = feed.PlayStretch(self.ch_cur.id, 'News', self.cur_id, host=HOST,
                                 login_id=self.login_id, login_name='sub-login',
                                 carrier_account_id=self.sub_id, started_at=T0,
                                 ended_at=T0 + timedelta(minutes=5), seconds=300.0).entry()
        self.assertEqual((entry['carrier_account_id'], entry['login_id']),
                         (self.sub_id, self.login_id))


if __name__ == '__main__':
    unittest.main()
