"""Each channel an IPTV output play was on, and a failover that never counts a busy channel as
failed (app/output_feed.py, dev/changelog/2017).

  - A stretch is timed on the same seconds account_seconds credits, names the provider login by
    its name and the host as `name[:port]` only, says why the play left it and what the move
    into it passed over, and is written with the play's line: across a restart too, pruned with
    it, and a deleted channel's id cleared from it.
  - dev/docs/BUGS.md 2026-12-13 @ 06:29:35 PM: a failover that could not get a seat on a
    channel's account put the channel in RelaySession.failed_ids with the channels that died,
    so no later failover or move came back to it after the account freed up.

  python3 -m unittest tests.test_output_feed_stretches
"""
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login, receiver  # noqa: E402
from tests.support.seed import make_account, make_channel, make_epg_entry, make_group  # noqa: E402

import app.connection_limits as connlim  # noqa: E402
import app.output_feed as feed  # noqa: E402
import app.account_links as links  # noqa: E402
from app import db  # noqa: E402
from app.database import (AccountLogin, Login, OutputFeedPlay, OutputFeedPlayStretch,  # noqa: E402
                          PlayerStretchReadings, detach_channel_references)

FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}


_POPEN = subprocess.Popen   # the real one, for a test that patches the module's


def _sleeper():
    """A child that stands in for a provider ffmpeg: holds its stdout open and sends nothing."""
    return _POPEN([sys.executable, '-c', 'import time; time.sleep(60)'],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        add_login('tv', 'tv-secret')
        self.account = make_account('Acct', max_connections=1)
        self.other = make_account('Other', max_connections=1)
        self.third = make_account('Third', max_connections=1)
        self.a = make_channel(self.account, name='Feed a')
        self.b = make_channel(self.other, name='Feed b')
        self.c = make_channel(self.third, name='Feed c')
        self.a.health_score, self.b.health_score, self.c.health_score = 90.0, 70.0, 50.0
        db.session.commit()

    def session(self, channel, sid='s1', **kw):
        session = feed.RelaySession(
            id=sid, feed_id=kw.pop('feed_id', feed.feed_id_of(channel)),
            label=kw.pop('label', f'channel {channel.id} ({channel.name})'), client='10.0.0.2',
            group_id=kw.pop('group_id', None), channel_id=channel.id, channel_name=channel.name,
            account_id=channel.account_id, ring=feed.Ring(feed.READ_CHUNK * 2, 0),
            started_mono=time.monotonic(), app=self.t.app, **kw)
        with feed._lock:
            feed._sessions[session.id] = session
        return session

    def group_session(self):
        group = make_group('Game feeds', members=[self.a, self.b, self.c])
        db.session.commit()
        s = self.session(self.a, feed_id=feed.feed_id_for_group(group.id), group_id=group.id,
                         label=f'group {group.id} (Game feeds)', fails_over=True)
        self.assertTrue(connlim.try_acquire(self.account.id, 'viewer', s.id))
        return s

    @staticmethod
    def launcher(busy=(), broken=()):
        """A stand-in for _launch(): refuses a seat on `busy` channels, will not start `broken`
        ones, and otherwise puts the play on the channel as the real one names it."""
        def launch(session, member, cfg, first=True, **kw):
            if member.id in busy:
                raise feed.SeatRefused(f'{member.account.name} is at its connection limit '
                                       f'(a recording is using it).', 409)
            if member.id in broken:
                raise feed.FeedRefused('Could not start ffmpeg: no such file', 500)
            with feed._lock:
                session.channel_id, session.channel_name = member.id, member.name
                session.account_id = member.account_id
        return launch


class LeftOutIsNamedTests(_Case):
    """A stretch also names the channels its failover never tried: on a blocked account, or on
    an account the play's login does not play from (dev/changelog/2362). Until then the chain
    named only what the walk tried, and "why did it skip that one?" had no answer."""

    def _block(self, account):
        from app.database import AccountBlock
        now = datetime.utcnow()
        db.session.add(AccountBlock(account_id=account.id, start_time=now - timedelta(hours=1),
                                    stop_time=now + timedelta(hours=1)))
        db.session.commit()

    def _skipped_after_failover(self, s):
        with mock.patch.object(feed.subprocess, 'Popen', side_effect=lambda *a, **k: _sleeper()):
            moved = feed._failover(s, feed.REASON_FFMPEG_EXITED, '')
        self.assertIsNotNone(moved)
        self.assertEqual(s.channel_id, self.c.id)
        return s.stretches[-1].skipped

    def test_a_channel_on_a_blocked_account_is_named_with_the_block(self):
        s = self.group_session()
        self._block(self.other)
        skipped = self._skipped_after_failover(s)
        self.assertEqual([x['name'] for x in skipped], ['Feed b'], skipped)
        self.assertIn('Other', skipped[0]['why'])
        self.assertIn('block', skipped[0]['why'].lower())
        self.assertNotIn(self.b.id, s.failed_ids, 'a blocked channel did not fail')

    def test_a_channel_outside_the_logins_own_accounts_is_named_with_that(self):
        s = self.group_session()
        s.login_accounts = feed.LoginAccounts({self.account.id, self.third.id})
        skipped = self._skipped_after_failover(s)
        self.assertEqual(skipped, [{'name': 'Feed b', 'why': "Other is not one of this IPTV output "
                                                             "login's own accounts."}])

    def test_the_outputs_own_account_list_names_nothing(self):
        """A choice: the output-wide list is a standing setting, and naming every channel it
        leaves out on every stretch would bury the ones a person asks about."""
        s = self.group_session()
        self.t.sandbox_config({'integrations': {'output_feed': {
            'enabled': True, 'reserve_seconds': 0,
            'accounts': [self.account.id, self.third.id]}}})
        self.assertEqual(self._skipped_after_failover(s), [])

    def test_copies_that_share_a_name_are_one_note_with_each_accounts_reason(self):
        """A stream's rows on several accounts usually carry one name, and a walk keeps one
        note a name: the second account's reason must not be lost to the first's."""
        fourth = make_account('Fourth', max_connections=1)
        twin = make_channel(fourth, name='Feed b')
        db.session.commit()
        s = self.group_session()
        feed._note_left_out(s, [(self.b, feed._DROP_LOGIN), (twin, feed._DROP_LOGIN)])
        self.assertEqual(s._skips, [{
            'name': 'Feed b',
            'why': "Other is not one of this IPTV output login's own accounts. "
                   "Fourth is not one of this IPTV output login's own accounts."}])

    def test_the_channel_the_play_is_on_is_never_named(self):
        s = self.group_session()
        feed._note_left_out(s, [(self.a, feed._DROP_BLOCKED)])
        self.assertEqual(s._skips, [])

    def test_nothing_is_kept_outside_a_walk(self):
        group = make_group('Other feeds', members=[self.a, self.b])
        self._block(self.other)
        feed.resolve_play(feed.feed_id_for_group(group.id))
        self.assertIsNone(feed._left_out_rows.get())


class BusyIsNotFailedTests(_Case):
    """dev/docs/BUGS.md 2026-12-13 @ 06:29:35 PM."""

    def test_a_channel_refused_only_a_seat_is_out_of_that_walk_and_not_counted_failed(self):
        s = self.group_session()
        with mock.patch.object(feed, '_launch', side_effect=self.launcher(busy={self.b.id})):
            moved = feed._failover(s, feed.REASON_FFMPEG_EXITED, '')
        # The channel _failover() returns belongs to a session it has closed: the play's own
        # fields name where it went.
        self.assertIsNotNone(moved)
        self.assertEqual(s.channel_id, self.c.id, 'the walk went past the busy channel')
        self.assertIn(self.a.id, s.failed_ids)
        self.assertNotIn(self.b.id, s.failed_ids, 'a busy channel did not fail')

    def test_a_later_failover_comes_back_to_a_channel_that_was_only_busy(self):
        s = self.group_session()
        with mock.patch.object(feed, '_launch', side_effect=self.launcher(busy={self.b.id})):
            feed._failover(s, feed.REASON_FFMPEG_EXITED, '')
        # The account has freed up: the next failover off "Feed c" may play "Feed b".
        with mock.patch.object(feed, '_launch', side_effect=self.launcher()):
            moved = feed._failover(s, feed.REASON_NO_DATA, '')
        self.assertIsNotNone(moved)
        self.assertEqual(s.channel_id, self.b.id)

    def test_a_full_account_refused_by_the_real_launch_is_not_counted_failed(self):
        """The raise site itself: _launch() refusing a seat on a full account says so as a
        SeatRefused, which the walk keeps out of failed_ids."""
        s = self.group_session()
        self.assertTrue(connlim.try_acquire(self.other.id, 'recording', 4242))
        self.addCleanup(connlim.release, self.other.id, 'recording', 4242)
        # The pick is told nothing about seats, so it asks "Feed b" first and the launch refuses.
        with mock.patch.object(feed, '_viewer_standing', return_value={}), \
                mock.patch.object(feed.subprocess, 'Popen', side_effect=lambda *a, **k: _sleeper()):
            moved = feed._failover(s, feed.REASON_FFMPEG_EXITED, '')
        self.assertIsNotNone(moved)
        self.assertEqual(s.channel_id, self.c.id)
        self.assertNotIn(self.b.id, s.failed_ids)
        self.assertEqual([x['name'] for x in s.stretches[-1].skipped], ['Feed b'])
        self.assertIn('Other is at its connection limit', s.stretches[-1].skipped[0]['why'])

    def test_a_channel_that_would_not_start_is_never_tried_again(self):
        """Characterization: a launch that failed for any reason but a seat is a failure, as before."""
        s = self.group_session()
        with mock.patch.object(feed, '_launch', side_effect=self.launcher(broken={self.b.id})):
            moved = feed._failover(s, feed.REASON_FFMPEG_EXITED, '')
        self.assertIsNotNone(moved)
        self.assertEqual(s.channel_id, self.c.id)
        self.assertIn(self.b.id, s.failed_ids)

    def test_the_walk_keeps_what_it_passed_over_and_why(self):
        s = self.group_session()
        with mock.patch.object(feed, '_launch', side_effect=self.launcher(busy={self.b.id})):
            feed._failover(s, feed.REASON_FFMPEG_EXITED, '')
        self.assertEqual(s._skips, [{'name': 'Feed b',
                                     'why': 'Other is at its connection limit (a recording is using it).'}])


class StretchTests(_Case):
    def _adopt(self, s, channel, leg=None):
        leg = leg or feed.PlayStretch(channel.id, channel.name, channel.account_id, host='cdn.example.test:8080',
                                      login_name='main')
        proc = _sleeper()
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertIsNotNone(feed._adopt(s, proc, account_id=channel.account_id, leg=leg))
        return proc, leg

    def _leave(self, s, reason):
        with feed._lock:
            proc = receiver(s).proc
            receiver(s).proc = receiver(s).reader = None
            feed._claim_stretch_end(s, reason)
        proc.kill()
        proc.wait()

    def test_a_stretch_is_timed_on_the_same_seconds_as_the_accounts_credit(self):
        s = self.session(self.a)
        _proc, leg = self._adopt(s, self.a)
        with feed._lock:
            s._phase = (s._phase[0], s._phase[1], s._phase[2] - 30.0)   # it has run 30 s
        self._leave(s, feed.REASON_FFMPEG_EXITED)
        self.assertTrue(_wait(lambda: leg.ended_at is not None))
        self.assertEqual(leg.left_reason, feed.REASON_FFMPEG_EXITED)
        self.assertGreaterEqual(leg.seconds, 30.0)
        self.assertAlmostEqual(leg.seconds, s.account_seconds[self.account.id], places=6)

    def test_the_first_claim_names_why_the_play_left(self):
        s = self.session(self.a)
        _proc, leg = self._adopt(s, self.a)
        self._leave(s, feed.REASON_NO_DATA)
        feed._finish(s, feed.REASON_CLIENT_GONE)
        self.assertEqual(leg.left_reason, feed.REASON_NO_DATA)

    def test_the_stretches_are_written_with_the_play_line(self):
        s = self.session(self.a)
        feed._note_skip(s, 'Feed z', 'Third is at its connection limit.')
        _proc, first = self._adopt(s, self.a)
        self.assertEqual(first.skipped, [{'name': 'Feed z', 'why': 'Third is at its connection limit.'}])
        self.assertEqual(s._skips, [], 'handed to the stretch it led to')
        self._leave(s, feed.REASON_FFMPEG_EXITED)
        with feed._lock:
            s.channel_id, s.channel_name, s.account_id = self.b.id, self.b.name, self.other.id
        self._adopt(s, self.b, feed.PlayStretch(self.b.id, self.b.name, self.other.id, host='edge.example.test',
                                                login_name='spare', program='The big game'))
        feed._finish(s, feed.REASON_CLIENT_GONE)
        feed.flush_play_log()
        play = OutputFeedPlay.query.one()
        rows = (OutputFeedPlayStretch.query.filter_by(play_id=play.id)
                .order_by(OutputFeedPlayStretch.position).all())
        self.assertEqual([(r.position, r.channel_id, r.account_id, r.login_name, r.host, r.left_reason)
                          for r in rows],
                         [(0, self.a.id, self.account.id, 'main', 'cdn.example.test:8080', feed.REASON_FFMPEG_EXITED),
                          (1, self.b.id, self.other.id, 'spare', 'edge.example.test', feed.REASON_CLIENT_GONE)])
        self.assertEqual(json.loads(rows[0].skipped), first.skipped)
        self.assertIsNone(rows[1].skipped)
        self.assertEqual(rows[1].program, 'The big game')
        self.assertLessEqual(rows[0].started_at, rows[0].ended_at)

    def test_a_play_ended_by_the_shutdown_keeps_its_stretches_across_the_restart(self):
        s = self.session(self.a)
        self._adopt(s, self.a)
        with mock.patch.object(feed, '_write_plays', side_effect=AssertionError('no database in the handler')):
            feed.kill_all_viewers()
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 1)
        row = OutputFeedPlayStretch.query.one()
        self.assertEqual((row.channel_id, row.host, row.left_reason),
                         (self.a.id, 'cdn.example.test:8080', feed.REASON_SHUTDOWN))
        self.assertIsInstance(row.started_at, datetime)

    def test_pruning_a_play_takes_its_stretches(self):
        old = datetime.utcnow() - timedelta(days=feed.PLAY_LOG_DAYS + 1)
        for at in (old, datetime.utcnow()):
            play = OutputFeedPlay(kind='ended', at=at, first_at=at, feed_id=1)
            db.session.add(play)
            db.session.flush()
            db.session.add(OutputFeedPlayStretch(play_id=play.id, channel_name='x', started_at=at, ended_at=at))
        db.session.add(OutputFeedPlay(kind='ended', at=datetime.utcnow(), first_at=datetime.utcnow(), feed_id=2))
        db.session.commit()
        with mock.patch.object(feed, '_last_prune_mono', None):
            feed._prune_plays()
        kept = {r.play_id for r in OutputFeedPlayStretch.query.all()}
        self.assertEqual(kept, {p.id for p in OutputFeedPlay.query.all()} & kept)
        self.assertEqual(OutputFeedPlayStretch.query.count(), 1)

    def test_a_deleted_channel_is_cleared_from_the_stretches(self):
        now = datetime.utcnow()
        db.session.add(OutputFeedPlayStretch(play_id=1, channel_id=self.a.id, channel_name='Feed a',
                                             started_at=now, ended_at=now))
        db.session.commit()
        detach_channel_references([self.a.id])
        db.session.commit()
        row = OutputFeedPlayStretch.query.one()
        self.assertIsNone(row.channel_id)
        self.assertEqual(row.channel_name, 'Feed a', 'the name still reads')


class LaunchNamesTests(_Case):
    def test_the_stretch_names_the_login_and_the_host_never_the_credentials(self):
        login = Login(name='spare', username='secret-user', password='secret-pass', max_connections=1)
        db.session.add(login)
        db.session.flush()
        db.session.add(AccountLogin(account_id=self.account.id, login_id=login.id))
        make_epg_entry(self.a, title='Evening news', offset_minutes=-10, duration_minutes=60)
        db.session.commit()
        s = self.session(self.a)
        self.assertTrue(connlim.try_acquire(self.account.id, 'viewer', s.id))
        url = 'http://cdn.example.test:8080/live/secret-user/secret-pass/1.ts'
        with mock.patch('app.account_links.render_held_login', return_value=links.HeldLaunch(
                url, login.id, None, links.Carrier(self.account.id, login.id, 'spare',
                                                   'cdn.example.test:8080'))), \
                mock.patch.object(feed.subprocess, 'Popen', side_effect=lambda *a, **k: _sleeper()):
            feed._launch(s, self.a, None, first=False)
        leg = s.stretches[-1]
        self.assertEqual((leg.host, leg.login_name, leg.program), ('cdn.example.test:8080', 'spare', 'Evening news'))
        self.assertNotIn('secret', json.dumps(leg.entry()))


class TvReadingsTests(_Case):
    """What a ChannelBin TV says it is drawing is kept on the stretch it was on, beside the
    relay's own numbers, and written and pruned with the play's line (dev/changelog/2468)."""
    _adopt = StretchTests._adopt
    _leave = StretchTests._leave

    READING = {'fps': 59.9, 'dropped_frames': 3, 'buffered_seconds': 4.2, 'stalls': 1, 'stall_seconds': 2.5,
               'speed': 1, 'position_seconds': 30.0, 'state': 'playing', 'decoder': 'c2.test.avc',
               'width': 1920, 'height': 1080, 'first_picture_seconds': 1.4}

    def tv_session(self, channel):
        return self.session(channel, device_id=7, device_name='Bedroom')

    def test_a_reading_is_kept_on_its_stretch_with_the_relays_numbers(self):
        s = self.tv_session(self.a)
        _proc, leg = self._adopt(s, self.a)
        with feed._lock:
            s.readings.append((time.monotonic() - 1.0, s.launched_mono, 12.5, 750, 4096))
            s.readings.append((time.monotonic(), s.launched_mono - 5, 99.0, 9, 9))   # an earlier ffmpeg's
            s.bytes_sent, s.paused = 2048, True
        feed.note_player_reading(s, dict(self.READING))
        row = dict(zip(feed.TV_READING_KEYS, leg.tv_rows[0]))
        self.assertEqual(len(leg.tv_rows[0]), len(feed.TV_READING_KEYS))
        self.assertEqual({k: row[k] for k in ('fps', 'dropped_frames', 'buffered_seconds', 'stalls',
                                              'stall_seconds', 'speed', 'position_seconds', 'state')},
                         {k: self.READING[k] for k in ('fps', 'dropped_frames', 'buffered_seconds', 'stalls',
                                                       'stall_seconds', 'speed', 'position_seconds', 'state')})
        self.assertEqual((row['paused'], row['behind'], row['relay_program'], row['relay_frames'],
                          row['relay_bytes_in'], row['bytes_sent'], row['relay_no_picture']),
                         (1, 0, 12.5, 750, 4096, 2048, 0))
        self.assertGreaterEqual(row['relay_look_age'], 1.0)
        self.assertGreaterEqual(row['t'], 0.0)
        self.assertEqual(leg.tv_facts, {'device': 'Bedroom', 'decoder': 'c2.test.avc', 'width': 1920,
                                        'height': 1080, 'first_picture_seconds': 1.4})
        self.assertEqual(leg.tv_device_id, 7)

    def test_on_a_shared_connection_the_relays_numbers_are_the_connections(self):
        s = self.tv_session(self.a)
        _proc, leg = self._adopt(s, self.a)
        conn = feed.RelaySession(id='conn-1', feed_id=s.feed_id, label=s.label, client='', group_id=None, channel_id=self.a.id,
                                 channel_name=self.a.name, account_id=self.account.id,
                                 ring=feed.Ring(feed.READ_CHUNK * 2, 0), started_mono=time.monotonic(),
                                 app=self.t.app, launched_mono=123.0, no_picture='sound and no picture')
        with feed._lock:
            conn.readings.append((time.monotonic(), 123.0, 44.0, 2640, 8192))
            s.readings.append((time.monotonic(), s.launched_mono, 1.0, 1, 1))     # never the play's own
            s.conn = conn
        try:
            feed.note_player_reading(s, {'fps': 60})
        finally:
            with feed._lock:
                s.conn = None
        row = dict(zip(feed.TV_READING_KEYS, leg.tv_rows[0]))
        self.assertEqual((row['relay_program'], row['relay_frames'], row['relay_bytes_in'], row['relay_no_picture']),
                         (44.0, 2640, 8192, 1))

    def test_a_reading_between_channels_is_shown_and_belongs_to_no_stretch(self):
        s = self.tv_session(self.a)
        _proc, leg = self._adopt(s, self.a)
        self._leave(s, feed.REASON_FFMPEG_EXITED)
        self.assertTrue(_wait(lambda: leg.ended_at is not None))
        feed.note_player_reading(s, {'fps': 0})
        self.assertEqual(leg.tv_rows, [])
        self.assertEqual(len(feed.player_readings(s)), 1)

    def test_readings_past_the_cap_are_counted_and_not_kept(self):
        s = self.tv_session(self.a)
        _proc, leg = self._adopt(s, self.a)
        with mock.patch.object(feed, 'TV_READINGS_PER_STRETCH', 2):
            for _ in range(5):
                feed.note_player_reading(s, {'fps': 50})
        self.assertEqual((len(leg.tv_rows), leg.tv_facts['left_out']), (2, 3))

    def test_each_stretchs_readings_are_written_with_the_play_line(self):
        s = self.tv_session(self.a)
        self._adopt(s, self.a)
        feed.note_player_reading(s, dict(self.READING))
        feed.note_player_reading(s, {**self.READING, 'fps': 0, 'stalls': 2})
        self._leave(s, feed.REASON_FFMPEG_EXITED)
        with feed._lock:
            s.channel_id, s.channel_name, s.account_id = self.b.id, self.b.name, self.other.id
        self._adopt(s, self.b)        # nothing said while on this one
        feed._finish(s, feed.REASON_CLIENT_GONE)
        feed.flush_play_log()
        play = OutputFeedPlay.query.one()
        self.assertEqual(OutputFeedPlayStretch.query.filter_by(play_id=play.id).count(), 2)
        kept = PlayerStretchReadings.query.one()
        self.assertEqual((kept.play_id, kept.position, kept.device_id), (play.id, 0, 7))
        self.assertEqual(json.loads(kept.facts)['decoder'], 'c2.test.avc')
        readings = json.loads(kept.readings)
        self.assertEqual(readings['keys'], list(feed.TV_READING_KEYS))
        fps = readings['keys'].index('fps')
        self.assertEqual([row[fps] for row in readings['rows']], [59.9, 0])

    def test_a_play_on_any_other_player_writes_none(self):
        s = self.session(self.a)
        self._adopt(s, self.a)
        feed._finish(s, feed.REASON_CLIENT_GONE)
        feed.flush_play_log()
        self.assertEqual(OutputFeedPlayStretch.query.count(), 1)
        self.assertEqual(PlayerStretchReadings.query.count(), 0)

    def test_a_play_ended_by_the_shutdown_keeps_its_readings_across_the_restart(self):
        s = self.tv_session(self.a)
        self._adopt(s, self.a)
        feed.note_player_reading(s, dict(self.READING))
        with mock.patch.object(feed, '_write_plays', side_effect=AssertionError('no database in the handler')):
            feed.kill_all_viewers()
        self.assertEqual(feed.recover_shutdown_plays(self.t.app), 1)
        self.assertEqual(len(json.loads(PlayerStretchReadings.query.one().readings)['rows']), 1)

    def test_pruning_a_play_takes_its_readings(self):
        old = datetime.utcnow() - timedelta(days=feed.PLAY_LOG_DAYS + 1)
        for at in (old, datetime.utcnow()):
            play = OutputFeedPlay(kind='ended', at=at, first_at=at, feed_id=1)
            db.session.add(play)
            db.session.flush()
            db.session.add(PlayerStretchReadings(play_id=play.id, readings='{"keys": [], "rows": []}'))
        db.session.add(OutputFeedPlay(kind='ended', at=datetime.utcnow(), first_at=datetime.utcnow(), feed_id=2))
        db.session.commit()
        with mock.patch.object(feed, '_last_prune_mono', None):
            feed._prune_plays()
        kept = PlayerStretchReadings.query.one()
        self.assertEqual(db.session.get(OutputFeedPlay, kept.play_id).feed_id, 1)

    def test_step_228_makes_the_models_table_and_runs_twice(self):
        import sqlite3
        from app.migrations import _m228_player_stretch_readings
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        for _ in range(2):
            _m228_player_stretch_readings(conn, conn.cursor())
        info = conn.execute('PRAGMA table_info(player_stretch_readings)').fetchall()
        self.assertEqual({(r[1], bool(r[3]), bool(r[5])) for r in info},
                         {(c.name, not c.nullable, c.primary_key)
                          for c in PlayerStretchReadings.__table__.columns})
        self.assertEqual([r[1] for r in conn.execute('PRAGMA index_list(player_stretch_readings)')],
                         ['ix_player_stretch_readings_play'])


if __name__ == '__main__':
    unittest.main()
