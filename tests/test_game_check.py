"""Checking a recorded game's channels before it starts (dev/changelog/1805).

Prod recording 88 (Supercars, 2026-11-27) started on an event channel nobody had ever checked,
while 95 others carried the race; most of a game's channels have no health score at all, so the
order a game recording starts and fails over in ranked on nothing. channel_tester.run_game_check()
checks the recording's own channel and then the game's channels in that order, stops once enough
work on different accounts, and moves a single-channel recording off a channel that failed.

run_channel_test is replaced by a stand-in that writes the ChannelTest a real check would leave,
so these exercise the walk, the stops, the events and the move, not ffmpeg. Made-up league and
teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_game_check
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test,  # noqa: E402
                                make_group, make_guide_match, make_recording)

from app import channel_tester, db, game_check  # noqa: E402
from app import scheduler as sched  # noqa: E402
from app.database import (PRE_CHECK_FAILED, PRE_CHECK_PASSED, PRE_CHECK_SKIPPED,  # noqa: E402
                          RECORDING_MOVED_AFTER_CHECK, REC_STATUS_IN_PROGRESS,
                          REC_STATUS_SCHEDULED, AccountBlock,
                          ChannelTest, Recording, RecordingEvent, SportsEvent, SportsFollow,
                          SportsLeague)

TITLE = 'PFL Racing'


class _Game(unittest.TestCase):
    """One game two hours out: a lone event channel listing it at its start (the recording's
    channel), and a wider listing on other channels, the shape of prod recording 88."""

    lead = timedelta(hours=2)
    game_check = {}
    wait = 0

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(self._reset_tester)
        self.t.sandbox_config({
            'display': {'timezone': 'America/New_York', 'time_format': '12h'},
            'recording': {'live_thumbnail': {'enabled': False}},
            # worst case = (1+0)*1 + 0*0 + 1 + 60 = 62 s, plus a 5 s margin
            'channel_testing': {'connect_retries': 0, 'connect_timeout_seconds': 1,
                                'connect_retry_delay_seconds': 0, 'test_duration_seconds': 1,
                                'wait_between_channels_seconds': self.wait,
                                'pre_check': {'min_margin_seconds': 5, 'retry_minutes': 5},
                                'game_check': dict(self.game_check)}})
        self.now = datetime.utcnow().replace(second=0, microsecond=0)
        self.race = self.now + self.lead
        league = SportsLeague(tsdb_id=9201, name='Pretend Racing', sport='Motorsport',
                              current_season='2099', match_terms=json.dumps(['PFL']))
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        self.event = SportsEvent(tsdb_id=8201, league_id=league.id, name='Pretend Grand Final Race 35',
                                 start_at=self.race, guide_start=self.race, local_date=self.race.date())
        db.session.add(self.event)
        db.session.commit()
        self._n = 0
        self.verdicts = {}
        self.checked = []
        self.rescheduled = []

    def _reset_tester(self):
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()

    def channel(self, name, score=None, account=None, **kw):
        self._n += 1
        account = account or make_account(f'Account {self._n}', max_connections=1)
        ch = make_channel(account, stream_id=900 + self._n, name=name, **kw)
        ch.health_score = score
        db.session.flush()
        return ch

    def lists(self, channel, start, hours=1.0):
        make_guide_match(self.event, channel, start, hours=hours, title=TITLE)
        db.session.commit()

    def supercars(self, wide_scores=(80, 60, 40)):
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        wide = [self.channel(f'Sport {i}', score) for i, score in enumerate(wide_scores, 1)]
        for ch in wide:
            self.lists(ch, self.race - timedelta(minutes=30), hours=3.5)
        return lone, wide

    def recording(self, channel, group=None):
        start = self.race - timedelta(minutes=5)
        rec = make_recording(status=REC_STATUS_SCHEDULED, name='race', channel_id=channel.id,
                             group_id=group.id if group else None, url=channel.stream_url,
                             start_time=start, stop_time=self.race + timedelta(hours=3),
                             program_start_time=self.race,
                             program_stop_time=self.race + timedelta(hours=1),
                             program_title=TITLE, source_channel_id=channel.id)
        db.session.commit()
        return rec.id

    def _fake_test(self, app, channel_id, *a, **kw):
        """run_channel_test's stand-in: the ChannelTest a real check leaves, or None when the
        verdict says the account had no connection free."""
        self.checked.append(channel_id)
        verdict = self.verdicts.get(channel_id, 'COMPLETED')
        if verdict is None:
            return None
        with app.app_context():
            from app.database import Channel
            t = make_channel_test(db.session.get(Channel, channel_id), all_null=False, status=verdict,
                                  error_detail='no data received' if verdict == 'FAILED' else None,
                                  test_started_at=datetime.utcnow(), test_ended_at=datetime.utcnow())
            db.session.commit()
            return t.id

    def run_check(self, rid):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test), \
             mock.patch.object(sched, 'reschedule_game_check',
                               side_effect=lambda r, at: self.rescheduled.append((r, at))):
            channel_tester.run_game_check(self.t.app, rid)
        db.session.expire_all()
        return db.session.get(Recording, rid)

    def events(self, rid, event_type):
        return RecordingEvent.query.filter_by(recording_id=rid, event_type=event_type).all()


class WalkTests(_Game):

    def test_a_dead_own_channel_moves_the_recording_to_the_first_channel_that_worked(self):
        """Recording 88's shape: its own event channel fails the check, the wider listing's
        channels work, and the recording starts on the first of them instead."""
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        rec = self.run_check(rid)
        self.assertEqual(rec.channel_id, wide[0].id)
        self.assertEqual(rec.url, wide[0].stream_url)
        [moved] = self.events(rid, RECORDING_MOVED_AFTER_CHECK)
        self.assertIn('"Event 12"', moved.detail)
        self.assertIn('failed its check', moved.detail)
        extra = json.loads(moved.extra_data)
        self.assertEqual((extra['from_channel_id'], extra['to_channel_id']), (lone.id, wide[0].id))
        [passed] = self.events(rid, PRE_CHECK_PASSED)
        self.assertIn('"Event 12" (Account 1) failed: ', passed.detail)
        self.assertIn('"Sport 1" (Account 2) worked', passed.detail)

    def test_it_stops_once_enough_work_on_different_accounts(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.run_check(rid)
        # The own channel and the first wide one work: two accounts, so Sport 2 and 3 are spared.
        self.assertEqual(self.checked, [lone.id, wide[0].id])
        extra = json.loads(self.events(rid, PRE_CHECK_PASSED)[0].extra_data)
        self.assertEqual((extra['kind'], extra['stop'], extra['event_id']),
                         ('game', game_check.STOP_ENOUGH, self.event.id))
        self.assertEqual(self.rescheduled, [], 'enough worked, so no second pass')

    def test_a_working_own_channel_keeps_the_recording_where_it_is(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        rec = self.run_check(rid)
        self.assertEqual(rec.channel_id, lone.id)
        self.assertEqual(self.events(rid, RECORDING_MOVED_AFTER_CHECK), [])

    def test_each_check_is_stamped_with_the_recording_it_protects(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.run_check(rid)
        stamped = {t.channel_id for t in ChannelTest.query.filter_by(pre_check_recording_id=rid)}
        self.assertEqual(stamped, set(self.checked))

    def test_a_recent_pass_is_counted_not_repeated(self):
        lone, wide = self.supercars()
        make_channel_test(wide[0], all_null=False, status='COMPLETED',
                          test_started_at=self.now - timedelta(minutes=30),
                          test_ended_at=self.now - timedelta(minutes=29))
        db.session.commit()
        rid = self.recording(lone)
        self.run_check(rid)
        self.assertEqual(self.checked, [lone.id])
        self.assertIn('"Sport 1" (Account 2) passed a check in the last 2 hours',
                      self.events(rid, PRE_CHECK_PASSED)[0].detail)

    def test_an_old_pass_is_checked_again(self):
        lone, wide = self.supercars()
        make_channel_test(wide[0], all_null=False, status='COMPLETED',
                          test_started_at=self.now - timedelta(hours=5),
                          test_ended_at=self.now - timedelta(hours=5))
        db.session.commit()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        self.run_check(rid)
        self.assertEqual(self.checked[:2], [lone.id, wide[0].id])

    def test_a_second_working_channel_on_the_same_account_does_not_count(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        twin = self.channel('Event 12 HD', account=lone.account)
        self.lists(twin, self.race)
        other = self.channel('Sport 1', 50)
        self.lists(other, self.race - timedelta(minutes=30), hours=3.5)
        rid = self.recording(lone)
        self.run_check(rid)
        self.assertEqual(set(self.checked), {lone.id, twin.id, other.id})


class StopTests(_Game):

    game_check = {'max_checks': 2}

    def test_it_stops_at_the_most_checks_a_pass_makes_and_arms_a_last_pass(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        for ch in [lone] + wide:
            self.verdicts[ch.id] = 'FAILED'
        rec = self.run_check(rid)
        self.assertEqual(self.checked, [lone.id, wide[0].id])
        [failed] = self.events(rid, PRE_CHECK_FAILED)
        self.assertIn('It stopped after 2 checks', failed.detail)
        self.assertIn('It checks again at ', failed.detail)
        self.assertEqual(self.rescheduled, [(rid, rec.start_time - game_check.LAST_PASS_LEAD)])
        self.assertEqual(rec.channel_id, lone.id, 'nothing worked, so nothing to move to')


class LastPassTests(_Game):

    # Starts 22 minutes out: inside the last pass's slack, with its 20-minute mark still ahead,
    # so only the last-pass rule keeps it from arming another.
    lead = timedelta(minutes=27)

    def test_a_pass_close_to_the_start_arms_no_other(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        for ch in [lone] + wide:
            self.verdicts[ch.id] = 'FAILED'
        self.run_check(rid)
        self.assertEqual(self.rescheduled, [])
        [failed] = self.events(rid, PRE_CHECK_FAILED)
        self.assertNotIn('checks again', failed.detail)
        self.assertTrue(json.loads(failed.extra_data)['last_pass'])


class SeatTests(_Game):

    def test_a_busy_account_is_skipped_and_its_other_channels_with_it(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        twin = self.channel('Event 12 HD', account=lone.account)
        self.lists(twin, self.race)
        rid = self.recording(lone)
        self.verdicts[lone.id] = None
        self.run_check(rid)
        self.assertEqual(self.checked, [lone.id])
        [skipped] = self.events(rid, PRE_CHECK_SKIPPED)
        self.assertIn('"Event 12" (Account 1) was not checked: its account had no connection free',
                      skipped.detail)

    def test_a_blocked_account_is_never_checked(self):
        lone, wide = self.supercars()
        db.session.add(AccountBlock(account_id=wide[0].account_id, start_time=self.now,
                                    stop_time=self.race + timedelta(hours=4)))
        db.session.commit()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        self.run_check(rid)
        self.assertNotIn(wide[0].id, self.checked)

    def test_a_channel_with_its_tests_switched_off_is_never_checked(self):
        lone, wide = self.supercars()
        wide[0].test_enabled = False
        db.session.commit()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        self.run_check(rid)
        self.assertNotIn(wide[0].id, self.checked)

    def test_a_busy_tester_waits_and_tries_again(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        with channel_tester._lock:
            channel_tester._state.is_running = True
        self.run_check(rid)
        self.assertEqual(self.checked, [])
        [(r, at)] = self.rescheduled
        self.assertEqual(r, rid)
        self.assertAlmostEqual((at - datetime.utcnow()).total_seconds(), 300, delta=10)


class ScopeTests(_Game):

    def test_a_recording_of_no_game_is_left_alone(self):
        ch = self.channel('Movies')
        rid = make_recording(status=REC_STATUS_SCHEDULED, channel_id=ch.id, url=ch.stream_url,
                             start_time=self.race, stop_time=self.race + timedelta(hours=1)).id
        db.session.commit()
        self.run_check(rid)
        self.assertEqual(self.checked, [])
        self.assertEqual(RecordingEvent.query.filter_by(recording_id=rid).filter(
            RecordingEvent.event_type.in_([PRE_CHECK_PASSED, PRE_CHECK_FAILED, PRE_CHECK_SKIPPED])).count(), 0)

    def test_a_group_recording_is_checked_but_never_moved(self):
        lone, wide = self.supercars()
        group = make_group('Event feeds', members=[lone])
        db.session.commit()
        rid = self.recording(lone, group=group)
        self.verdicts[lone.id] = 'FAILED'
        rec = self.run_check(rid)
        self.assertEqual(self.checked[0], lone.id)
        self.assertEqual(rec.channel_id, lone.id)
        self.assertEqual(self.events(rid, RECORDING_MOVED_AFTER_CHECK), [])

    def test_a_recording_already_started_is_left_alone(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        db.session.get(Recording, rid).status = REC_STATUS_IN_PROGRESS
        db.session.commit()
        self.run_check(rid)
        self.assertEqual(self.checked, [])


class SwitchedOffTests(_Game):

    game_check = {'enabled': False}

    def test_switched_off_checks_nothing(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.run_check(rid)
        self.assertEqual(self.checked, [])
        self.assertEqual(self.events(rid, PRE_CHECK_SKIPPED), [])


class PreCheckTests(_Game):

    def pre_check(self, rid):
        from app.config import load_config
        real = load_config()
        real['channel_testing']['pre_check']['enabled'] = True
        with mock.patch('app.config.load_config', return_value=real), \
             mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            channel_tester.run_pre_check(self.t.app, rid)

    def test_a_game_recording_its_game_check_covered_gets_no_separate_pre_check(self):
        """Never both: the game check walked the recording's own channel first."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.run_check(rid)
        self.checked.clear()
        self.pre_check(rid)
        self.assertEqual(self.checked, [])

    def test_a_game_recording_no_game_check_reached_still_gets_its_pre_check(self):
        """The pre-check steps aside on what the game check did, not on what it was meant to do:
        a game check that never ran (linked to its game too late, skipped) checked nothing."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.pre_check(rid)
        self.assertEqual(self.checked, [lone.id])

    def test_a_plain_recording_still_gets_its_pre_check(self):
        ch = self.channel('Movies')
        rid = make_recording(status=REC_STATUS_SCHEDULED, channel_id=ch.id, url=ch.stream_url,
                             start_time=self.race, stop_time=self.race + timedelta(hours=1)).id
        db.session.commit()
        self.pre_check(rid)
        self.assertEqual(self.checked, [ch.id])


class VerdictTests(_Game):
    """What a pass's event says: a channel's verdict, never a check that was cut off."""

    def test_a_pass_of_only_cut_off_checks_is_a_skip_not_a_failure(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        for ch in [lone] + wide:
            self.verdicts[ch.id] = 'CANCELLED'
        self.run_check(rid)
        self.assertEqual(self.events(rid, PRE_CHECK_FAILED), [])
        [skipped] = self.events(rid, PRE_CHECK_SKIPPED)
        self.assertIn('was cut off before its check finished', skipped.detail)

    def test_a_group_recording_whose_own_member_failed_says_failed(self):
        """Another channel of the game working does not make the group's own pick pass."""
        lone, wide = self.supercars()
        group = make_group('Event feeds', members=[lone])
        db.session.commit()
        rid = self.recording(lone, group=group)
        self.verdicts[lone.id] = 'FAILED'
        self.run_check(rid)
        [failed] = self.events(rid, PRE_CHECK_FAILED)
        self.assertIn('picks the channel it starts on by health score', failed.detail)
        self.assertEqual(self.events(rid, PRE_CHECK_PASSED), [])

    def test_a_single_channel_recording_moved_to_a_working_channel_says_passed(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        self.run_check(rid)
        self.assertEqual(len(self.events(rid, PRE_CHECK_PASSED)), 1)
        self.assertEqual(self.events(rid, PRE_CHECK_FAILED), [])


class StopPressedTests(_Game):

    def test_stop_ends_the_pass_and_logs_no_failure(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'CANCELLED'
        fake = self._fake_test

        def stop_after_first(app, channel_id, *a, **kw):
            out = fake(app, channel_id, *a, **kw)
            with channel_tester._lock:
                channel_tester._state.stop_requested = True
            return out
        self._fake_test = stop_after_first
        self.run_check(rid)
        self.assertEqual(self.checked, [lone.id])
        self.assertEqual(self.events(rid, PRE_CHECK_FAILED), [])
        [skipped] = self.events(rid, PRE_CHECK_SKIPPED)
        self.assertIn('Stop was pressed', skipped.detail)
        self.assertEqual(self.rescheduled, [], 'a pass a person stopped arms no other')


class RaceTests(_Game):
    """An edit, cancel or delete landing while a pass runs."""

    game_check = {'max_checks': 1}

    def during_first_check(self, change):
        fake = self._fake_test

        def wrapped(app, channel_id, *a, **kw):
            out = fake(app, channel_id, *a, **kw)
            with app.app_context():
                change()
                db.session.commit()
            return out
        self._fake_test = wrapped

    def test_a_recording_deleted_during_the_pass_gets_no_event_and_no_job(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        self.during_first_check(lambda: db.session.delete(db.session.get(Recording, rid)))
        self.run_check(rid)
        self.assertEqual(self.rescheduled, [])
        self.assertEqual(RecordingEvent.query.filter_by(recording_id=rid).count(), 0)

    def test_a_recording_edited_during_the_pass_keeps_the_job_its_edit_armed(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'

        def edit():
            db.session.get(Recording, rid).start_time -= timedelta(minutes=30)
        self.during_first_check(edit)
        self.run_check(rid)
        self.assertEqual(self.rescheduled, [], 'the old start must not overwrite the edit')
        self.assertEqual(len(self.events(rid, PRE_CHECK_FAILED)), 1)


class LateLinkTests(_Game):

    def test_a_recording_not_yet_of_a_game_is_looked_at_again_before_its_start(self):
        ch = self.channel('Movies')
        rec = make_recording(status=REC_STATUS_SCHEDULED, channel_id=ch.id, url=ch.stream_url,
                             start_time=self.race, stop_time=self.race + timedelta(hours=1))
        db.session.commit()
        self.run_check(rec.id)
        self.assertEqual(self.checked, [])
        self.assertEqual(self.rescheduled, [(rec.id, self.race - game_check.LAST_PASS_LEAD)])


class RefusalTests(_Game):

    def test_a_refusal_names_a_block_rather_than_a_full_account(self):
        lone, wide = self.supercars()
        # Blocked now, free again before the recording starts: candidates() keeps it, the
        # connection is refused now, and the refusal must say why.
        db.session.add(AccountBlock(account_id=lone.account_id, start_time=self.now - timedelta(minutes=5),
                                    stop_time=self.now + timedelta(minutes=30)))
        db.session.commit()
        rid = self.recording(lone)
        self.verdicts[lone.id] = None
        self.run_check(rid)
        detail = self.events(rid, PRE_CHECK_PASSED)[0].detail
        self.assertIn('"Event 12" (Account 1) was not checked: ', detail)
        self.assertNotIn('no connection free', detail)


class PauseTests(_Game):

    wait = 30

    def test_a_second_check_on_one_account_waits_the_health_check_pause_first(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        twin = self.channel('Event 12 HD', account=lone.account)
        self.lists(twin, self.race)
        other = self.channel('Sport 1', 50)
        self.lists(other, self.race - timedelta(minutes=30), hours=3.5)
        rid = self.recording(lone)
        with mock.patch.object(channel_tester, '_interruptible_sleep') as sleep:
            self.run_check(rid)
        self.assertEqual(self.checked, [lone.id, twin.id, other.id])
        sleep.assert_called_once_with(30.0)


class ThreadTests(unittest.TestCase):

    def test_a_raise_on_the_game_check_thread_is_logged(self):
        with mock.patch('app.channel_tester.run_game_check', side_effect=RuntimeError('boom')), \
             self.assertLogs('app.scheduler', level='ERROR') as logs:
            sched._run_game_check_logged(42)
        self.assertIn('Recording 42: its game check raised', logs.output[0])


class SchedulingTests(unittest.TestCase):
    """The real jobstore (start_scheduler=True)."""

    def setUp(self):
        self.t = make_test_app(start_scheduler=True)
        self.addCleanup(self.t.cleanup)
        self.channel = make_channel(make_account(), name='Sched Channel')
        db.session.commit()

    def test_schedule_registers_the_game_check_its_lead_ahead_and_unschedule_removes_it(self):
        future = datetime.utcnow() + timedelta(days=3650)
        rec = make_recording(status=REC_STATUS_SCHEDULED, channel_id=self.channel.id,
                             start_time=future, stop_time=future + timedelta(hours=1))
        db.session.commit()
        sched.schedule_recording(self.t.app, rec.id, rec.start_time, rec.stop_time)
        job = sched.get_scheduler().get_job(f'gamecheck_{rec.id}')
        self.assertIsNotNone(job)
        self.assertEqual(job.next_run_time.replace(tzinfo=None), future - timedelta(minutes=120))
        sched.unschedule_recording(rec.id)
        self.assertIsNone(sched.get_scheduler().get_job(f'gamecheck_{rec.id}'))


if __name__ == '__main__':
    unittest.main()
