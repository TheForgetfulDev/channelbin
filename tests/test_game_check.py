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

from tests.support.seed import stream_of as _pc_of
from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test,  # noqa: E402
                                make_group, make_guide_match, make_recording)

from app import channel_tester, db, game_check  # noqa: E402
from app import scheduler as sched  # noqa: E402
from app.database import (PRE_CHECK_FAILED, PRE_CHECK_PASSED, PRE_CHECK_SKIPPED,  # noqa: E402
                          RECORDING_MOVED_AFTER_CHECK, REC_STATUS_IN_PROGRESS,
                          REC_STATUS_SCHEDULED, AccountBlock,
                          ChannelTest, Recording, RecordingEvent, RecordingSports, SportsEvent,
                          SportsFollow, SportsLeague)

TITLE = 'PFL Racing'


class _Game(unittest.TestCase):
    """One game two hours out: a lone event channel listing it at its start (the recording's
    channel), and a wider listing on other channels, the shape of prod recording 88."""

    lead = timedelta(hours=2)
    game_check = {}
    wait = 0
    check_games = 'recorded'   # every league's answer (sports_times.check_games)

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
                                'game_check': dict(self.game_check)},
            'sports_data': {'game_times': {'check_games': self.check_games}}})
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
        self.formats = {}          # channel id -> (resolution, fps) a check measures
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
                             program_title=TITLE, source_provider_channel_id=_pc_of(channel))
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
            res, fps = self.formats.get(channel_id, (None, None))
            t = make_channel_test(db.session.get(Channel, channel_id), all_null=False, status=verdict,
                                  error_detail='no data received' if verdict == 'FAILED' else None,
                                  resolution=res, fps=fps,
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

    def test_a_channel_deleted_during_the_pass_does_not_cost_its_account_its_other_channels(self):
        """A check that took no connection because its channel was gone was read as the account
        refusing, so every later channel on that account was skipped (dev/docs/BUGS.md
        2026-12-06)."""
        from app.database import Channel
        shared = make_account('Shared', max_connections=1)
        first = self.channel('Sport A', 90, account=shared)
        second = self.channel('Sport B', 50, account=shared)
        for ch in (first, second):
            self.lists(ch, self.race - timedelta(minutes=30), hours=3.5)
        lone, _none = self.supercars(wide_scores=())
        rid = self.recording(lone)
        first_id, second_id = first.id, second.id
        real = self._fake_test

        def gone(app, channel_id, *a, **kw):
            if channel_id != first_id:
                return real(app, channel_id, *a, **kw)
            self.checked.append(channel_id)
            with app.app_context():
                Channel.query.filter_by(id=first_id).delete()
                db.session.commit()
            return None
        self._fake_test = gone
        self.run_check(rid)
        self.assertEqual(self.checked, [lone.id, first_id, second_id])

    def test_a_recording_deleted_during_its_check_still_ends_the_pass_on_the_game(self):
        """The recording goes while its own check runs: the pass is still ended on the game, with its
        words, never left marked running for the game's check page to call cut off
        (dev/changelog/1888)."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        fake = self._fake_test

        def delete_then_test(app, channel_id, *a, **kw):
            found = fake(app, channel_id, *a, **kw)
            with app.app_context():
                rec = db.session.get(Recording, rid)
                if rec is not None:
                    db.session.delete(rec)
                    db.session.commit()
            return found
        with mock.patch.object(self, '_fake_test', side_effect=delete_then_test):
            self.run_check(rid)
        self.assertTrue(self.checked, 'the check ran')
        record = game_check._check_record(db.session.get(SportsEvent, self.event.id))
        self.assertFalse(record['running'])
        self.assertTrue(record['summary'])
        self.assertEqual(record['recording_id'], rid)
        self.assertEqual(record['summary_of'], record['started_at'])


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


class QualityTests(_Game):
    """The league's recording quality during the check (app/game_quality.py, dev/changelog/1807):
    only a channel that worked in the format it lands on counts toward the ones a pass looks for,
    and a single-channel recording whose own channel worked in a format it passes over moves to
    one in that format."""

    record_quality = 'highest_resolution'
    record_format = None

    def setUp(self):
        super().setUp()
        self.t.sandbox_config({
            'display': {'timezone': 'America/New_York', 'time_format': '12h'},
            'recording': {'live_thumbnail': {'enabled': False}},
            'channel_testing': {'connect_retries': 0, 'connect_timeout_seconds': 1,
                                'connect_retry_delay_seconds': 0, 'test_duration_seconds': 1,
                                'wait_between_channels_seconds': 0,
                                'pre_check': {'min_margin_seconds': 5, 'retry_minutes': 5}},
            'sports_data': {'game_times': {'check_games': 'recorded', 'record_quality': self.record_quality,
                                           'record_format': self.record_format}}})
        self.lone, self.wide = self.supercars(wide_scores=(80, 60, 40, 20))
        small, big = ('1280x720', 59.94), ('1920x1080', 59.94)
        self.formats = {self.lone.id: small, self.wide[0].id: small, self.wide[1].id: big,
                        self.wide[2].id: big, self.wide[3].id: big}

    def test_only_channels_in_the_chosen_format_count_and_the_recording_moves_to_one(self):
        rid = self.recording(self.lone)
        rec = self.run_check(rid)
        # Healthiest stops after the own channel and Sport 1 (two accounts); Highest resolution can only
        # rank what it has measured, so it checks every one of the five (under max_checks).
        self.assertEqual(self.checked, [self.lone.id] + [ch.id for ch in self.wide])
        self.assertEqual(rec.channel_id, self.wide[1].id)
        [moved] = self.events(rid, RECORDING_MOVED_AFTER_CHECK)
        self.assertIn('measured 1280x720 @ 60, which the league\'s recording quality (Highest resolution) '
                      'passes over', moved.detail)
        extra = json.loads(moved.extra_data)
        self.assertEqual((extra['reason'], extra['quality']['format']), ('quality', '1920x1080@60'))
        [passed] = self.events(rid, PRE_CHECK_PASSED)
        self.assertIn('"Sport 1" (Account 2) worked, at 1280x720 @ 60, which the league\'s recording quality '
                      'passes over', passed.detail)
        self.assertIn('Recording quality - Highest resolution: 1920x1080 @ 60', passed.detail)

    def test_a_failed_own_channel_moves_past_a_working_one_in_another_format(self):
        self.verdicts[self.lone.id] = 'FAILED'
        rid = self.recording(self.lone)
        rec = self.run_check(rid)
        self.assertEqual(rec.channel_id, self.wide[1].id)


class QualityNobodyCarriesTests(QualityTests):
    """A chosen format no channel carries is an override: nothing is passed over, so the check
    stops as it would with no preference and the recording stays put."""

    record_quality = 'format'
    record_format = '3840x2160@50'

    def test_only_channels_in_the_chosen_format_count_and_the_recording_moves_to_one(self):
        rid = self.recording(self.lone)
        rec = self.run_check(rid)
        # It looks for 4K until every channel is measured, then none carries it: the override.
        self.assertEqual(self.checked, [self.lone.id] + [ch.id for ch in self.wide])
        self.assertEqual(rec.channel_id, self.lone.id)
        self.assertEqual(self.events(rid, RECORDING_MOVED_AFTER_CHECK), [])

    def test_a_failed_own_channel_moves_past_a_working_one_in_another_format(self):
        self.verdicts[self.lone.id] = 'FAILED'
        rid = self.recording(self.lone)
        rec = self.run_check(rid)
        self.assertEqual(rec.channel_id, self.wide[0].id, 'with nothing passed over, the first that worked')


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

    def _three(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        twin = self.channel('Event 12 HD', account=lone.account)
        self.lists(twin, self.race)
        other = self.channel('Sport 1', 50)
        self.lists(other, self.race - timedelta(minutes=30), hours=3.5)
        return lone, twin, other

    def test_another_account_is_checked_while_the_first_rests(self):
        """Staggered across accounts (dev/changelog/1835): the next channel on a rested account
        goes before one whose account was just checked, and nothing waits."""
        lone, twin, other = self._three()
        rid = self.recording(lone)
        with mock.patch.object(channel_tester, '_interruptible_sleep') as sleep:
            self.run_check(rid)
        self.assertEqual(self.checked, [lone.id, other.id])
        sleep.assert_not_called()

    def test_one_account_left_waits_the_rest_of_its_pause(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        twin = self.channel('Event 12 HD', account=lone.account)
        self.lists(twin, self.race)
        rid = self.recording(lone)
        with mock.patch.object(channel_tester, '_interruptible_sleep') as sleep:
            self.run_check(rid)
        self.assertEqual(self.checked, [lone.id, twin.id])
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args[0][0], 30.0, delta=1.0)

    def test_what_worked_is_read_best_ranked_first_whatever_order_it_was_checked_in(self):
        """A staggered pass checks out of order, but a failed own channel still moves to the
        best-ranked channel that worked."""
        lone, twin, other = self._three()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        with mock.patch.object(channel_tester, '_interruptible_sleep'):
            rec = self.run_check(rid)
        self.assertEqual(self.checked, [lone.id, other.id, twin.id])
        self.assertEqual(rec.channel_id, twin.id)


class SelectsTests(unittest.TestCase):
    """Which games a league's check_games answer checks before they start (dev/changelog/1806)."""

    def test_every_answer(self):
        cases = {  # (recorded, on_output) -> checked
            'all': {(False, False): True, (True, False): True, (False, True): True},
            'recorded': {(False, False): False, (True, False): True, (False, True): False},
            'recorded_output': {(False, False): False, (True, False): True, (False, True): True},
            'output': {(False, False): False, (True, False): False, (False, True): True,
                       (True, True): True},
            'off': {(False, False): False, (True, False): False, (False, True): False,
                    (True, True): False},
        }
        for rule, table in cases.items():
            for (recorded, on_output), want in table.items():
                with self.subTest(rule=rule, recorded=recorded, on_output=on_output):
                    self.assertIs(game_check.selects(rule, recorded, on_output), want)

    def test_an_unknown_answer_is_an_error_not_a_quiet_no(self):
        with self.assertRaises(ValueError):
            game_check.selects('sometimes', True, True)


class LeagueRuleTests(_Game):
    """A recorded game is checked only when its league's answer takes recorded games."""
    check_games = 'output'

    def test_a_league_that_checks_only_output_games_skips_a_recorded_one_and_says_why(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.run_check(rid)
        self.assertEqual(self.checked, [])
        skipped = self.events(rid, PRE_CHECK_SKIPPED)
        self.assertEqual(len(skipped), 1)
        self.assertIn('checks games on the IPTV output', skipped[0].detail)
        self.assertEqual(ChannelTest.query.filter_by(pre_check_recording_id=rid).count(), 0)


class EventPassTests(_Game):
    """A game's channels checked when a person asks, with no recording (dev/changelog/1806)."""

    def start(self, **kw):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            found = channel_tester.start_game_check(self.t.app, self.event.id, wait=True, **kw)
        db.session.expire_all()
        return found

    def test_it_walks_the_games_order_and_keeps_what_it_found_on_the_game(self):
        lone, wide = self.supercars()
        self.verdicts[wide[0].id] = 'FAILED'
        self.assertIsNone(self.start())
        self.assertEqual(self.checked[:1], [wide[0].id])   # the healthiest of the wide listing first
        ev = db.session.get(SportsEvent, self.event.id)
        self.assertIsNotNone(ev.channel_check_at)
        last = game_check.last_pass(ev)
        self.assertIn('when asked', last['summary'])
        self.assertTrue(last['manual'])
        self.assertIsNone(last['recording_id'])
        self.assertTrue(all(t.pre_check_recording_id is None for t in ChannelTest.query.all()))

    def test_the_run_names_the_channel_it_is_checking(self):
        """dev/docs/BUGS.md 2026-11-28 10:11 PM: the list's progress line and its Checking now badge
        read the tester's current channel, which a game check never set."""
        lone, wide = self.supercars()
        seen = []

        def fake(app, channel_id, *a, **kw):
            seen.append((channel_id,
                         channel_tester.testing_channel_ids(channel_tester.get_status()),
                         game_check.running_pass(self.event.id, [])))
            return self._fake_test(app, channel_id)

        # The test itself is faked, not run_channel_test(): the channel under test is named
        # by the record run_channel_test() registers (dev/changelog/2418).
        with mock.patch.object(channel_tester, '_run_channel_test_inner', side_effect=fake):
            channel_tester.start_game_check(self.t.app, self.event.id, wait=True)
        self.assertTrue(seen)
        for channel_id, current, running in seen:
            self.assertEqual(current, {channel_id})
            self.assertEqual(running['channel_id'], channel_id)

    def test_a_busy_tester_is_a_refusal_that_says_so(self):
        self.supercars()
        with channel_tester._lock:
            channel_tester._state.is_running = True
            channel_tester._state.run_kind = 'one_off'
        found = self.start()
        self.assertTrue(found.busy)
        self.assertIn('A manual channel test is using the tester', found.words)
        self.assertEqual(self.checked, [])

    def test_a_game_no_channel_carries_is_a_refusal_and_frees_the_tester(self):
        found = self.start()
        self.assertFalse(found.busy)
        self.assertIn('No channel carrying the game could be checked', found.words)
        self.assertFalse(channel_tester.is_running())

    def test_asked_for_a_recording_it_moves_one_whose_channel_failed(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.verdicts[lone.id] = 'FAILED'
        self.assertIsNone(self.start(recording_id=rid))
        rec = db.session.get(Recording, rid)
        self.assertEqual(rec.channel_id, wide[0].id)
        self.assertEqual(len(self.events(rid, RECORDING_MOVED_AFTER_CHECK)), 1)
        self.assertTrue(self.events(rid, PRE_CHECK_PASSED))
        self.assertEqual(game_check.last_pass(db.session.get(SportsEvent, self.event.id))['recording_id'], rid)


class OwnPlanTests(_Game):
    """A game's health check set up by a person (dev/changelog/1835): a profile, and how far it
    goes - check X channels, until X work at the league's recording quality, or until X work on Y
    accounts, with a ceiling of checks. Every check is a normal health check, so it feeds the
    health score either way."""

    def wide(self, n, account_pairs=False):
        """`n` channels carrying the game, each on its own account (two to an account with
        `account_pairs`), healthiest first."""
        out, acct = [], None
        for i in range(n):
            if account_pairs and i % 2:
                ch = self.channel(f'Sport {i + 1}', 90 - i, account=acct)
            else:
                ch = self.channel(f'Sport {i + 1}', 90 - i)
                acct = ch.account
            self.lists(ch, self.race - timedelta(minutes=30), hours=3.5)
            out.append(ch)
        return out

    def start(self, **data):
        plan, why = game_check.plan_from(data)
        self.assertIsNone(why)
        seen = []

        def fake(app, channel_id, *a, **kw):
            seen.append(kw.get('settings'))
            return self._fake_test(app, channel_id)

        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake), \
                mock.patch.object(channel_tester, '_interruptible_sleep'):
            self.assertIsNone(channel_tester.start_game_check(self.t.app, self.event.id, wait=True, plan=plan))
        db.session.expire_all()
        self.settings_seen = seen
        return game_check.last_pass(db.session.get(SportsEvent, self.event.id))['summary']

    def test_check_x_channels_checks_that_many_even_when_enough_worked_sooner(self):
        chans = self.wide(5)
        words = self.start(rule=game_check.RULE_CHECKS, count=4)
        self.assertEqual(self.checked, [c.id for c in chans[:4]])
        self.assertIn('set to check 4 channels', words)
        self.assertNotIn('stopped', words)

    def test_until_x_work_checks_past_failures_until_that_many_worked(self):
        chans = self.wide(6)
        self.verdicts[chans[1].id] = 'FAILED'
        words = self.start(rule=game_check.RULE_WORKING, count=3, max_checks=10)
        self.assertEqual(self.checked, [c.id for c in chans[:4]])
        self.assertIn('set to check until 3 worked, at most 10 checks', words)

    def test_until_x_work_across_y_accounts_needs_both(self):
        """Three working on one account is not enough for two accounts; one more on another is."""
        chans = self.wide(4, account_pairs=True)    # accounts: A A B B
        self.verdicts[chans[2].id] = 'FAILED'       # B's first fails
        self.start(rule=game_check.RULE_ACCOUNTS, count=2, accounts=2, max_checks=10)
        self.assertEqual(sorted(self.checked), sorted(c.id for c in chans))
        working = {c.id for c in chans} - {chans[2].id}
        self.assertTrue(working <= set(self.checked))

    def test_the_ceiling_stops_a_run_short_and_says_so(self):
        chans = self.wide(5)
        for c in chans:
            self.verdicts[c.id] = 'FAILED'
        words = self.start(rule=game_check.RULE_WORKING, count=2, max_checks=3)
        self.assertEqual(len(self.checked), 3)
        self.assertIn('It stopped after 3 checks, the most it was set to make.', words)

    def test_no_ceiling_on_how_many_a_person_may_ask_for(self):
        plan, why = game_check.plan_from({'rule': game_check.RULE_CHECKS, 'count': 5000})
        self.assertIsNone(why)
        self.assertEqual(plan.ceiling, 5000)
        chans = self.wide(3)
        words = self.start(rule=game_check.RULE_CHECKS, count=5000)
        self.assertEqual(self.checked, [c.id for c in chans])
        self.assertIn('No other channel carrying the game was left to check.', words)

    def test_each_check_runs_on_the_chosen_profile(self):
        from app.database import HealthCheckProfile
        prof = HealthCheckProfile(name='Quick', test_duration_seconds=5, wait_between_channels_seconds=2)
        db.session.add(prof)
        db.session.commit()
        self.wide(2)
        words = self.start(rule=game_check.RULE_CHECKS, count=2, profile_id=prof.id)
        self.assertEqual(len(self.settings_seen), 2)
        for s in self.settings_seen:
            self.assertEqual(s['test_duration_seconds'], 5)
            self.assertEqual(s['wait_between_channels_seconds'], 2)
        self.assertIn('the health check profile "Quick"', words)

    def test_without_a_plan_the_automatic_numbers_and_global_settings_hold(self):
        chans = self.wide(4)
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test) as run:
            channel_tester.start_game_check(self.t.app, self.event.id, wait=True)
        self.assertEqual(self.checked, [c.id for c in chans[:2]])
        self.assertTrue(all(c.kwargs.get('settings') is None for c in run.call_args_list))

    def test_a_long_run_gives_the_tester_up_when_a_recordings_check_is_due(self):
        self.wide(5)
        calls = iter([False, False, True])
        with mock.patch.object(sched, 'tester_wanted_soon', side_effect=lambda **kw: next(calls, True)):
            words = self.start(rule=game_check.RULE_CHECKS, count=5)
        self.assertEqual(len(self.checked), 2)
        self.assertIn("leave the tester free for a recording's check", words)
        self.assertFalse(channel_tester.is_running())

    def test_stop_ends_a_long_run(self):
        chans = self.wide(5)

        def fake(app, channel_id, *a, **kw):
            if len(self.checked) == 1:
                with channel_tester._lock:
                    channel_tester._state.stop_requested = True
            return self._fake_test(app, channel_id)

        plan, _ = game_check.plan_from({'rule': game_check.RULE_CHECKS, 'count': 5})
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake):
            channel_tester.start_game_check(self.t.app, self.event.id, wait=True, plan=plan)
        db.session.expire_all()
        self.assertEqual(self.checked, [chans[0].id, chans[1].id])
        words = game_check.last_pass(db.session.get(SportsEvent, self.event.id))['summary']
        self.assertIn('It stopped when Stop was pressed', words)
        self.assertFalse(channel_tester.is_running())

    def test_working_counts_only_the_leagues_recording_quality(self):
        """A league that records only 1080p: a 720p channel worked but is not what the check looks
        for, so it keeps going until one in 1080p works."""
        self.t.sandbox_config({
            'channel_testing': {'connect_retries': 0, 'connect_timeout_seconds': 1,
                                'connect_retry_delay_seconds': 0, 'test_duration_seconds': 1,
                                'wait_between_channels_seconds': 0},
            'sports_data': {'game_times': {'check_games': self.check_games, 'record_quality': 'format',
                                           'record_format': '1920x1080@60'}}})
        chans = self.wide(3)
        self.formats = {chans[0].id: ('1280x720', 60.0), chans[1].id: ('1920x1080', 60.0),
                        chans[2].id: ('1920x1080', 60.0)}
        words = self.start(rule=game_check.RULE_WORKING, count=1, max_checks=5)
        self.assertEqual(self.checked, [chans[0].id, chans[1].id])
        self.assertIn('which the league', words)

    def test_a_person_check_is_never_stamped_as_a_recordings(self):
        lone, _ = self.supercars()
        self.recording(lone)
        self.start(rule=game_check.RULE_CHECKS, count=2)
        self.assertTrue(all(t.pre_check_recording_id is None for t in ChannelTest.query.all()))


class SkipCheckedTests(_Game):
    """A person's check of a number of channels that skips the ones checked lately
    (dev/changelog/1947): a channel whose latest finished check, passed or failed, ended within
    the hours asked for is left out, and the check's summary says how many were. Only with a number
    of channels: under Enough work a channel checked lately is the one most worth counting. No
    dev/docs/BUGS.md entry: a feature."""

    wide = OwnPlanTests.wide
    start = OwnPlanTests.start

    def checked_ago(self, channel, hours, status='COMPLETED', **kw):
        at = datetime.utcnow() - timedelta(hours=hours)
        make_channel_test(channel, all_null=False, status=status, test_started_at=at - timedelta(minutes=1),
                          test_ended_at=at, **kw)
        db.session.commit()

    def test_channels_checked_within_the_hours_are_skipped_and_the_rest_checked(self):
        chans = self.wide(6)
        self.checked_ago(chans[0], 3)                     # passed, inside 24 hours
        self.checked_ago(chans[2], 23, status='FAILED')   # failed counts as checked
        self.checked_ago(chans[3], 25)                    # outside 24 hours
        self.checked_ago(chans[4], 1, status='CANCELLED')  # a cut-off probe measured nothing
        words = self.start(rule=game_check.RULE_CHECKS, count=6, skip_checked_hours=24)
        # A channel's own checks move it in the order a recording takes, so the set is what is fixed.
        self.assertEqual(sorted(self.checked), sorted([chans[1].id, chans[3].id, chans[4].id, chans[5].id]))
        self.assertIn('set to check 6 channels, skipping channels checked in the last 24 hours (2 were)', words)

    def test_without_the_skip_a_channel_checked_lately_is_checked_again(self):
        chans = self.wide(3)
        self.checked_ago(chans[0], 3)
        words = self.start(rule=game_check.RULE_CHECKS, count=3)
        self.assertEqual(sorted(self.checked), sorted(c.id for c in chans))
        self.assertNotIn('skipping', words)

    def test_the_hours_are_the_persons(self):
        chans = self.wide(3)
        self.checked_ago(chans[0], 3)
        self.checked_ago(chans[1], 0.5)
        words = self.start(rule=game_check.RULE_CHECKS, count=3, skip_checked_hours=1)
        self.assertEqual(sorted(self.checked), sorted([chans[0].id, chans[2].id]))
        self.assertIn('checked in the last 1 hour (1 was)', words)

    def test_a_check_of_another_accounts_copy_of_its_stream_counts(self):
        from app import account_links, duplicate_streams
        from app.database import SCOPE_STREAM
        chans = self.wide(3)
        for ch in chans[:2]:
            ch.stream_url = ch.raw_stream_url = f'http://one.example/live/u{ch.account_id}/p/501.ts'
            ch.provider_stream_id = '501'
        db.session.commit()
        account_links.create_provider('Harbor', [chans[0].account_id, chans[1].account_id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(type(chans[0]), chans[0].id).duplicate_cluster_id)
        self.checked_ago(db.session.get(type(chans[0]), chans[0].id), 2, scope=SCOPE_STREAM)
        self.start(rule=game_check.RULE_CHECKS, count=3, skip_checked_hours=24)
        self.assertEqual(self.checked, [chans[2].id])

    def test_nothing_left_to_check_is_refused_with_the_reason(self):
        chans = self.wide(2)
        for ch in chans:
            self.checked_ago(ch, 1, status='FAILED')
        plan, _ = game_check.plan_from({'rule': game_check.RULE_CHECKS, 'count': 2, 'skip_checked_hours': 24})
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            refusal = channel_tester.start_game_check(self.t.app, self.event.id, wait=True, plan=plan)
        self.assertIsNotNone(refusal)
        self.assertIn('was checked in the last 24 hours, so none was left to check', refusal.words)
        self.assertEqual(self.checked, [])
        self.assertFalse(channel_tester.get_status()['is_running'], 'a refusal gives the tester back')

    def test_the_dialog_is_told_when_each_channel_was_last_checked(self):
        chans = self.wide(3)
        self.checked_ago(chans[1], 5, status='FAILED')
        got = self.t.app.test_client().get(f'/api/sports/events/{self.event.id}/check').get_json()
        self.assertEqual(got['skip_hours'], 24)
        # One channel to an account, so an account id says which channel a place in the order is.
        ago = dict(zip(got['reach']['order'], got['reach']['checked_ago']))
        self.assertEqual((ago[chans[0].account_id], ago[chans[2].account_id]), (None, None))
        self.assertAlmostEqual(ago[chans[1].account_id], 5 * 3600, delta=120)

    def test_the_route_hands_the_skip_to_the_check(self):
        self.wide(2)
        with mock.patch.object(channel_tester, 'start_game_check', return_value=None) as start:
            resp = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check',
                                                 json={'rule': 'checks', 'count': 2, 'skip_checked_hours': 12})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(start.call_args.kwargs['plan'].skip_checked_hours, 12)

    def test_a_check_waiting_in_line_keeps_the_skip(self):
        self.assertIn('skip_checked_hours', game_check.REQUEST_KEYS)

    def test_the_skip_goes_only_with_a_number_of_channels_and_whole_hours(self):
        G = game_check
        bad = [
            {'rule': G.RULE_WORKING, 'count': 2, 'max_checks': 6, 'skip_checked_hours': 24},
            {'rule': G.RULE_ACCOUNTS, 'count': 2, 'accounts': 2, 'max_checks': 6, 'skip_checked_hours': 24},
            {'rule': G.RULE_CHECKS, 'count': 2, 'skip_checked_hours': 0},
            {'rule': G.RULE_CHECKS, 'count': 2, 'skip_checked_hours': '24'},
            {'rule': G.RULE_CHECKS, 'count': 2, 'skip_checked_hours': True},
            {'rule': G.RULE_CHECKS, 'count': 2, 'skip_checked_hours': 1.5},
        ]
        for data in bad:
            with self.subTest(data=data):
                plan, why = G.plan_from(data)
                self.assertIsNone(plan)
                self.assertTrue(why)
        plan, why = G.plan_from({'rule': G.RULE_CHECKS, 'count': 2, 'skip_checked_hours': 48})
        self.assertIsNone(why)
        self.assertEqual(plan.skip_checked_hours, 48)
        self.assertIn('skipping channels checked in the last 48 hours', plan.how_words())
        plan, _ = G.plan_from({'rule': G.RULE_CHECKS, 'count': 2})
        self.assertIsNone(plan.skip_checked_hours)


class OwnPlanYieldTests(_Game):
    """A person's run and the tester's other work (dev/changelog/1835): it does not start while a
    recording's check or a health check is due, it gives the tester up only between checks, and
    the automatic check of a game nobody records is never cut short (its sweep asks first, and its
    pass is kept as the game's check)."""

    def test_a_person_check_does_not_start_while_a_recordings_check_is_due(self):
        self.supercars()
        plan, _ = game_check.plan_from({'rule': game_check.RULE_CHECKS, 'count': 3})
        with mock.patch.object(sched, 'tester_wanted_soon', return_value=True), \
                mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            found = channel_tester.start_game_check(self.t.app, self.event.id, wait=True, plan=plan)
        self.assertTrue(found.busy)
        self.assertIn("A recording's check or a scheduled health check is due", found.words)
        self.assertEqual(self.checked, [])
        self.assertFalse(channel_tester.is_running())

    def test_the_automatic_check_is_never_cut_short(self):
        _lone, wide = self.supercars()
        for c in wide:
            self.verdicts[c.id] = 'FAILED'
        with mock.patch.object(sched, 'tester_wanted_soon', return_value=True), \
                mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            channel_tester.start_game_check(self.t.app, self.event.id, wait=True, manual=False)
        self.assertGreater(len(self.checked), 1)
        db.session.expire_all()
        self.assertNotIn('leave the tester free', game_check.last_pass(db.session.get(SportsEvent, self.event.id))['summary'])

    def test_stop_before_any_check_says_so_not_that_nothing_could_be_checked(self):
        self.supercars()
        p = game_check.Pass(stop=game_check.STOP_STOPPED)
        words = game_check.summary(p, 'Race 35', game_check.default_plan({}), None, when='when asked')
        self.assertIn('No channel carrying Race 35 was checked when asked.', words)
        self.assertIn('Stop was pressed', words)
        self.assertNotIn('switched off for health checks', words)


class TesterWantedSoonTests(_Game):
    """scheduler.tester_wanted_soon() counts a job that will take the tester (dev/changelog/1835):
    precheck_<id> and gamecheck_<id> are registered for every recording and decide when they fire,
    so one counts only while its check is on, and a game check only for a recording of a game."""

    def jobs(self, *ids):
        from datetime import timezone
        soon = datetime.now(timezone.utc) + timedelta(minutes=3)
        later = datetime.now(timezone.utc) + timedelta(hours=3)
        fake = mock.Mock()
        fake.get_jobs.return_value = [mock.Mock(id=i, next_run_time=soon) for i in ids] + [
            mock.Mock(id='od_job_99', next_run_time=later)]
        return mock.patch.multiple(sched, _scheduler=fake, _app=self.t.app)

    def link(self, rid):
        db.session.add(RecordingSports(recording_id=rid, tsdb_event_id=self.event.tsdb_id,
                                       league_name='Pretend Racing', event_name=self.event.name,
                                       strength='strong', airing='first', reason='x',
                                       linked_at=self.now, updated_at=self.now))
        db.session.commit()

    def test_no_scheduler_wants_nothing(self):
        self.assertFalse(sched.tester_wanted_soon())

    def test_a_health_check_due_wants_it(self):
        with self.jobs('od_job_4'):
            self.assertTrue(sched.tester_wanted_soon())

    def test_a_pre_check_counts_only_while_pre_checks_are_on(self):
        with self.jobs('precheck_5'):
            self.assertFalse(sched.tester_wanted_soon(), 'pre-checks are off by default')
        self.t.sandbox_config({'channel_testing': {'pre_check': {'enabled': True}}})
        with self.jobs('precheck_5'):
            self.assertTrue(sched.tester_wanted_soon())

    def test_a_recordings_own_jobs_can_be_left_out(self):
        """A recording's check on its league's own numbers asks whether to give the tester up, and
        its own pre-check is not a reason to (dev/changelog/1840)."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.link(rid)
        self.t.sandbox_config({'channel_testing': {'pre_check': {'enabled': True}}})
        with self.jobs(f'precheck_{rid}', f'gamecheck_{rid}'):
            self.assertTrue(sched.tester_wanted_soon())
            self.assertFalse(sched.tester_wanted_soon(exclude_recording=rid))
        with self.jobs(f'precheck_{rid}', 'precheck_77'):
            self.assertTrue(sched.tester_wanted_soon(exclude_recording=rid), "another recording's still counts")

    def test_a_health_check_can_be_left_out(self):
        """A recording's own check asks about recordings' checks only (dev/changelog/1840)."""
        with self.jobs('od_job_4'):
            self.assertTrue(sched.tester_wanted_soon())
            self.assertFalse(sched.tester_wanted_soon(health_checks=False))

    def test_a_game_check_counts_only_for_a_recording_of_a_game(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        with self.jobs(f'gamecheck_{rid}'):
            self.assertFalse(sched.tester_wanted_soon(), 'a recording of no game is not checked')
        self.link(rid)
        with self.jobs(f'gamecheck_{rid}'):
            self.assertTrue(sched.tester_wanted_soon())


class OwnPlanScoreTests(_Game):
    """Every check a person's health check makes feeds the channel's health score, good or bad
    (dev/changelog/1835). Characterization: the walk goes through the real run_channel_test, with
    ffmpeg refused at its spawn (so every check fails as a dead feed does) and the good channel's
    result stood in for where the test writes it (_finalize_test), so the scoring after it is the
    one every health check's runs."""

    def test_a_pass_raises_and_a_failure_lowers_the_score(self):
        from app.database import Channel
        good = self.channel('Sport 1', 50)
        bad = self.channel('Sport 2', 50)
        for c in (good, bad):
            self.lists(c, self.race - timedelta(minutes=30), hours=3.5)
        good_id = good.id
        real_finalize = channel_tester._finalize_test

        def finalize(app, test_id, *args, **kw):
            with app.app_context():
                ok = db.session.get(ChannelTest, test_id).channel_id == good_id
            if ok:
                args = list(args)
                # connected, drops, bitrate, resolution, fps, duration, attempts, shot, status, error
                args[0:10] = [True, 0, 6000, '1920x1080', 60.0, 1.0, 1, None, 'COMPLETED', None]
            return real_finalize(app, test_id, *args, **kw)

        plan, _ = game_check.plan_from({'rule': game_check.RULE_CHECKS, 'count': 2})
        with mock.patch.object(channel_tester.subprocess, 'Popen', side_effect=OSError('no ffmpeg here')), \
                mock.patch.object(channel_tester, '_finalize_test', side_effect=finalize), \
                mock.patch.object(channel_tester, '_interruptible_sleep'):
            channel_tester.start_game_check(self.t.app, self.event.id, wait=True, plan=plan)
        db.session.expire_all()
        self.assertGreater(db.session.get(Channel, good.id).health_score, 50)
        self.assertLess(db.session.get(Channel, bad.id).health_score, 50)


class PlanFromTests(unittest.TestCase):
    """A person's choices are checked on the server, not only in the dialog (dev/changelog/1835)."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)

    def test_unusable_choices_are_refused_with_a_reason(self):
        G = game_check
        bad = [
            {},
            {'rule': 'sometimes', 'count': 2},
            {'rule': G.RULE_CHECKS, 'count': 0},
            {'rule': G.RULE_CHECKS, 'count': True},
            {'rule': G.RULE_CHECKS, 'count': '3'},
            {'rule': G.RULE_CHECKS, 'count': 2.5},
            {'rule': G.RULE_WORKING, 'count': 3},
            {'rule': G.RULE_WORKING, 'count': 3, 'max_checks': 2},
            {'rule': G.RULE_ACCOUNTS, 'count': 2, 'max_checks': 6},
            {'rule': G.RULE_ACCOUNTS, 'count': 2, 'accounts': 3, 'max_checks': 6},
            {'rule': G.RULE_CHECKS, 'count': 2, 'profile_id': 999},
            {'rule': G.RULE_CHECKS, 'count': 2, 'profile_id': 'x'},
        ]
        for data in bad:
            with self.subTest(data=data):
                plan, why = G.plan_from(data)
                self.assertIsNone(plan)
                self.assertTrue(why)

    def test_usable_choices_make_a_plan(self):
        G = game_check
        plan, why = G.plan_from({'rule': G.RULE_ACCOUNTS, 'count': 3, 'accounts': 2, 'max_checks': 9})
        self.assertIsNone(why)
        self.assertEqual((plan.count, plan.accounts, plan.ceiling), (3, 2, 9))
        self.assertFalse(plan.compare_formats)
        plan, _ = G.plan_from({'rule': G.RULE_CHECKS, 'count': 7, 'max_checks': 2})
        self.assertEqual(plan.ceiling, 7)

    def test_the_default_plan_is_the_automatic_checks_numbers(self):
        plan = game_check.default_plan({})
        self.assertEqual((plan.rule, plan.count, plan.accounts, plan.ceiling),
                         (game_check.RULE_ACCOUNTS, 2, 2, 6))
        self.assertTrue(plan.compare_formats)


class CheckRouteTests(_Game):
    """The dialog's setup and its start, validated on the server (dev/changelog/1835)."""

    def test_setup_offers_the_profiles_the_defaults_and_what_it_could_check(self):
        from app.database import HealthCheckProfile
        db.session.add(HealthCheckProfile(name='Quick', test_duration_seconds=5))
        db.session.commit()
        self.supercars()
        got = self.t.app.test_client().get(f'/api/sports/events/{self.event.id}/check').get_json()
        self.assertTrue(got['success'])
        self.assertEqual([p['name'] for p in got['profiles']], ['Global defaults (no profile)', 'Quick'])
        self.assertEqual(got['defaults'], {'rule': 'accounts', 'count': 2, 'accounts': 2, 'max_checks': 6,
                                           'profile_id': None})
        self.assertEqual(got['reach']['channels'], 4)
        self.assertEqual(got['reach']['accounts'], 4)
        self.assertEqual(got['reach']['why'], '')
        self.assertEqual(got['one'], 'race')

    def test_a_game_the_guide_does_not_list_says_it_cannot_be_checked_yet(self):
        got = self.t.app.test_client().get(f'/api/sports/events/{self.event.id}/check').get_json()
        self.assertEqual(got['reach']['channels'], 0)
        self.assertIn('can be checked once your guide lists it', got['reach']['why'])

    def test_a_bad_choice_is_a_400_and_starts_nothing(self):
        self.supercars()
        with mock.patch.object(channel_tester, 'start_game_check') as start:
            resp = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check',
                                      json={'rule': 'working', 'count': 3, 'max_checks': 1})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('error', resp.get_json())
        start.assert_not_called()

    def test_a_recordings_check_takes_no_choices(self):
        lone, _ = self.supercars()
        rid = self.recording(lone)
        resp = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check',
                                  json={'recording_id': rid, 'rule': 'checks', 'count': 2})
        self.assertEqual(resp.status_code, 400)

    def test_a_good_choice_reaches_the_check(self):
        self.supercars()
        with mock.patch.object(channel_tester, 'start_game_check', return_value=None) as start:
            resp = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check',
                                      json={'rule': 'checks', 'count': 3})
        self.assertEqual(resp.status_code, 200)
        plan = start.call_args.kwargs['plan']
        self.assertEqual((plan.rule, plan.count), (game_check.RULE_CHECKS, 3))


class EarlierGuideStartTests(_Game):
    """The game's guide start is an earlier block than the listing Record picks: a check and the
    channel list still see the picked listing's channels (dev/docs/BUGS.md 2026-11-30 @
    09:58:37 PM). Prod's Chiefs at Rams had a 7:00 PM guide start from 153 weak matches and every
    strong listing at 8:15 PM, and the check said no channel carried the game."""

    def setUp(self):
        super().setUp()
        self.lone, self.wide = self.supercars()
        self.event.guide_start = self.race - timedelta(minutes=75)
        db.session.commit()

    def test_the_check_can_reach_the_picked_listings_channels(self):
        reach = game_check.check_reach(self.event, {}, datetime.utcnow())
        self.assertEqual(reach['why'], '')
        self.assertEqual(reach['channels'], 3)

    def test_the_channel_list_and_the_check_of_a_game_nobody_records_see_them_too(self):
        listed = game_check.channel_list(self.event, {}, datetime.utcnow())
        self.assertEqual([c['id'] for c in listed['channels']], [w.id for w in self.wide])
        cands = game_check.event_candidates(self.event, {}, datetime.utcnow())
        self.assertEqual([c.channel_id for c in cands], [w.id for w in self.wide])


class OverGameTests(_Game):
    """A person's check of a game that is over still reaches the channels that carried it
    (dev/docs/BUGS.md 2026-12-05 @ 09:33:59 PM). The league page said "On 18 channels" with all 18
    already aired, and the check dialog offered 0: every listing had ended, and the walk keeps only
    listings not yet over."""

    lead = timedelta(hours=-3)    # the race started three hours ago, its listings ended

    def setUp(self):
        super().setUp()
        self.lone, self.wide = self.supercars()
        # Both listings carried it at its start: the wide one first, as Record took them.
        self.order = [w.id for w in self.wide] + [self.lone.id]

    def test_the_dialog_reaches_the_channels_that_carried_it_and_says_why(self):
        reach = game_check.check_reach(self.event, {}, datetime.utcnow())
        self.assertEqual(reach['why'], '')
        self.assertEqual(reach['channels'], 4)
        self.assertIn('No listing of this game is on now', reach['note'])
        self.assertTrue(reach['at_start'])

    def test_the_check_and_the_channel_list_walk_them_in_the_order_a_recording_took(self):
        cands = game_check.event_candidates(self.event, {}, datetime.utcnow())
        self.assertEqual([c.channel_id for c in cands], self.order)
        listed = game_check.channel_list(self.event, {}, datetime.utcnow())
        self.assertEqual([c['id'] for c in listed['channels']], self.order)
        self.assertIn('No listing of this game is on now', listed['note'])

    def test_its_check_page_shows_the_channels_it_checked(self):
        from app import game_check_view
        rows = game_check_view.rows(self.event, {}, datetime.utcnow())
        self.assertEqual(rows['total'], 4)
        self.assertTrue(rows['at_start'])
        page = self.t.client.get(f'/sports/events/{self.event.id}/check')
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn('No listing of this race is on now', text)
        self.assertNotIn('The starred one is where it would record', text)

    def test_a_person_can_start_a_check_of_every_one(self):
        plan = game_check.Plan(game_check.RULE_CHECKS, 4, own=True)
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            refusal = channel_tester.start_game_check(self.t.app, self.event.id, plan=plan, wait=True)
        self.assertIsNone(refusal)
        self.assertEqual(sorted(self.checked), sorted(self.order))


class OverGameNoListingTests(_Game):
    """A game that is over with no listing left says so, not that the guide does not list it yet."""

    lead = timedelta(hours=-3)

    def test_nothing_to_check_names_the_start_not_the_guide_reaching_ahead(self):
        reach = game_check.check_reach(self.event, {}, datetime.utcnow())
        self.assertEqual(reach['channels'], 0)
        self.assertIn('carried it at its start', reach['why'])
        self.assertNotIn('yet', reach['why'])


class LiveWalkKeptTests(_Game):
    """A game not yet over walks its live listings as before, and never reads its start: a game
    in progress with a listing still on is checked from what carries it now."""

    lead = timedelta(minutes=-20)

    def test_a_game_in_progress_walks_what_carries_it_now(self):
        lone, wide = self.supercars()
        walk = game_check.event_walk(self.event, {}, datetime.utcnow())
        self.assertFalse(walk.at_start)
        self.assertEqual({c.id for c in walk.found.channels}, {lone.id, *(w.id for w in wide)})
        self.assertEqual(game_check.check_reach(self.event, {}, datetime.utcnow())['note'], '')


class ChannelListTests(_Game):
    """What the game's channel list shows (dev/changelog/1806)."""

    def test_the_games_order_with_the_reason_a_channel_is_left_out(self):
        lone, wide = self.supercars()
        wide[1].test_enabled = False
        make_channel_test(wide[0], all_null=False, status='COMPLETED', resolution='1920x1080', fps=50.0,
                          test_started_at=self.now, test_ended_at=self.now)
        db.session.commit()
        listed = game_check.channel_list(self.event, {}, datetime.utcnow())
        ids = [c['id'] for c in listed['channels']]
        self.assertEqual(ids[:3], [w.id for w in wide])
        self.assertIn(lone.id, ids)
        by_id = {c['id']: c for c in listed['channels']}
        self.assertEqual(by_id[wide[1].id]['out'], 'Health checks are off for this channel.')
        self.assertEqual(by_id[wide[0].id]['latest']['status'], 'COMPLETED')
        self.assertEqual(by_id[wide[0].id]['latest']['resolution'], '1920x1080')
        self.assertTrue(by_id[wide[0].id]['latest']['at'].endswith('Z'))
        self.assertIsNone(by_id[lone.id]['latest'])

    def test_a_recordings_own_channel_comes_first(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        listed = game_check.channel_list(self.event, {}, datetime.utcnow(), db.session.get(Recording, rid))
        self.assertEqual(listed['channels'][0]['id'], lone.id)
        self.assertTrue(listed['channels'][0]['own'])

    def test_the_route_answers_and_a_busy_tester_is_a_409(self):
        lone, _wide = self.supercars()
        client = self.t.app.test_client()
        got = client.get(f'/api/sports/events/{self.event.id}/channels').get_json()
        self.assertTrue(got['success'])
        self.assertIn('Nothing checks these channels on its own', got['plan'])
        self.assertEqual(got['max_checks'], 6)
        self.assertIsNone(got['running'])
        with channel_tester._lock:
            channel_tester._state.is_running = True
            channel_tester._state.run_kind = 'one_off'
        r = client.post(f'/api/sports/events/{self.event.id}/check', json={})
        self.assertEqual(r.status_code, 409)
        self.assertIn('using the tester', r.get_json()['error'])
        rid = self.recording(lone)
        r = client.get(f'/api/sports/events/{self.event.id}/channels?recording={rid}')
        self.assertEqual(r.get_json()['channels'][0]['id'], lone.id)

    def test_the_recording_page_has_the_card_while_scheduled_and_not_once_finished(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        client = self.t.app.test_client()
        html = client.get(f'/recordings/{rid}').get_data(as_text=True)
        self.assertIn(f'id="gc-card" data-section="game" data-event="{self.event.id}" data-recording="{rid}"', html)
        self.assertIn('Channels for this race', html)
        self.assertIn('js/game-channels.js', html)
        # The big number that counts the same list opens the card: its attributes are markup,
        # never escaped text the browser reads with the quotes inside (dev/changelog/2092).
        self.assertRegex(html, r'<div class="mtile"[^>]* data-scroll="#gc-card" role="button" tabindex="0">')
        from app.database import REC_STATUS_COMPLETED
        db.session.get(Recording, rid).status = REC_STATUS_COMPLETED
        db.session.commit()
        db.session.remove()
        self.assertNotIn('id="gc-card"', client.get(f'/recordings/{rid}').get_data(as_text=True))

    def test_a_recording_of_another_game_is_refused(self):
        lone, _wide = self.supercars()
        other = self.channel('Elsewhere')
        rid = self.recording(other)
        db.session.get(Recording, rid).program_title = 'Something else'
        db.session.commit()
        r = self.t.app.test_client().get(f'/api/sports/events/{self.event.id}/channels?recording={rid}')
        self.assertEqual(r.status_code, 400)


class DueEventsTests(_Game):
    """The automatic check of games nobody records (dev/changelog/1806)."""
    check_games = 'all'

    def due(self):
        from app.config import load_config
        return [e.id for e in game_check.due_events(load_config(), datetime.utcnow())]

    def test_an_unrecorded_game_inside_its_lead_is_due_once(self):
        self.supercars()
        self.event.guide_start = self.now + timedelta(minutes=90)
        db.session.commit()
        self.assertEqual(self.due(), [self.event.id])
        game_check.note_event_pass(self.event.id, 'checked', None, manual=False)
        self.assertEqual(self.due(), [])

    def test_a_game_outside_its_lead_or_about_to_start_is_not(self):
        self.supercars()
        for start in (self.now + timedelta(hours=3), self.now + timedelta(minutes=3)):
            self.event.guide_start = start
            db.session.commit()
            self.assertEqual(self.due(), [], start)

    def test_a_game_its_sources_dropped_or_called_off_is_not_due(self):
        """dev/changelog/2226: only TheSportsDB's postponed mark kept a game out."""
        self.supercars()
        self.event.guide_start = self.now + timedelta(minutes=90)
        self.event.missing_since = self.now
        db.session.commit()
        self.assertEqual(self.due(), [])
        self.event.missing_since = None
        self.event.espn_called_off, self.event.espn_called_off_at = 'postponed', self.now
        db.session.commit()
        self.assertEqual(self.due(), [])
        self.event.espn_called_off = self.event.espn_called_off_at = None
        db.session.commit()
        self.assertEqual(self.due(), [self.event.id])

    def test_a_recorded_game_is_its_recordings_own_check(self):
        lone, _wide = self.supercars()
        self.event.guide_start = self.now + timedelta(minutes=90)
        rid = self.recording(lone)
        db.session.add(RecordingSports(recording_id=rid, tsdb_event_id=self.event.tsdb_id,
                                       league_name='Pretend Racing', event_name=self.event.name,
                                       strength='strong', airing='first', reason='x',
                                       linked_at=self.now, updated_at=self.now))
        db.session.commit()
        self.assertEqual(self.due(), [])


class DueEventsRuleTests(_Game):
    check_games = 'recorded'

    def test_a_league_that_checks_recorded_games_has_no_unrecorded_game_due(self):
        self.supercars()
        self.event.guide_start = self.now + timedelta(minutes=90)
        db.session.commit()
        from app.config import load_config
        self.assertEqual(game_check.due_events(load_config(), datetime.utcnow()), [])


class SweepTests(_Game):
    """The sweep's thread (scheduler._game_check_sweep_work, dev/changelog/1806)."""
    check_games = 'all'

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, sched, '_app', sched._app)
        sched._app = self.t.app
        self.supercars()
        self.event.guide_start = self.now + timedelta(minutes=90)
        db.session.commit()

    def sweep(self, refusals=None, raises=False, wanted_soon=False):
        calls = []

        def fake(app, event_id, **kw):
            calls.append(event_id)
            if raises:
                raise RuntimeError('boom')
            return (refusals or {}).get(event_id)

        with mock.patch.object(channel_tester, 'start_game_check', side_effect=fake), \
             mock.patch.object(sched, 'tester_wanted_soon', return_value=wanted_soon):
            sched._game_sweep_busy = True
            sched._game_check_sweep_work()
        db.session.expire_all()
        return calls

    def test_a_due_game_is_checked_and_the_flag_is_given_back(self):
        self.assertEqual(self.sweep(), [self.event.id])
        self.assertFalse(sched._game_sweep_busy)

    def test_a_game_with_nothing_to_check_is_noted_so_it_is_not_asked_again(self):
        refusal = channel_tester.GameCheckRefusal('No channel carrying the game could be checked.')
        self.sweep({self.event.id: refusal})
        self.assertIn('No channel carrying', game_check.last_pass(db.session.get(SportsEvent, self.event.id))['summary'])

    def test_a_busy_tester_ends_the_sweep_and_notes_nothing(self):
        refusal = channel_tester.GameCheckRefusal('A manual channel test is using the tester.', busy=True)
        self.sweep({self.event.id: refusal})
        self.assertIsNone(db.session.get(SportsEvent, self.event.id).channel_check_at)

    def test_a_raise_is_noted_on_its_game_and_the_flag_given_back(self):
        self.sweep(raises=True)
        self.assertIn('ended on an error', game_check.last_pass(db.session.get(SportsEvent, self.event.id))['summary'])
        self.assertFalse(sched._game_sweep_busy)

    def test_a_recordings_check_due_soon_holds_the_sweep_back(self):
        self.assertEqual(self.sweep(wanted_soon=True), [])


class CheckNowTests(_Game):
    """A person's Check channels for a recording (dev/changelog/1806)."""

    def start(self, rid):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            found = channel_tester.start_game_check(self.t.app, self.event.id, recording_id=rid, wait=True)
        db.session.expire_all()
        return found

    def test_a_persons_check_is_not_stamped_as_the_recordings(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.assertIsNone(self.start(rid))
        self.assertTrue(self.checked)
        self.assertEqual(ChannelTest.query.filter_by(pre_check_recording_id=rid).count(), 0)

    def test_a_running_recordings_own_channel_is_left_out(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        db.session.get(Recording, rid).status = REC_STATUS_IN_PROGRESS
        db.session.commit()
        self.assertIsNone(self.start(rid))
        self.assertNotIn(lone.id, self.checked)
        self.assertEqual(self.checked[0], wide[0].id)

    def test_a_post_naming_a_recording_of_another_game_is_refused(self):
        lone, _wide = self.supercars()
        other = self.channel('Elsewhere')
        rid = self.recording(other)
        db.session.get(Recording, rid).program_title = 'Something else'
        db.session.commit()
        r = self.t.app.test_client().post(f'/api/sports/events/{self.event.id}/check', json={'recording_id': rid})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.checked, [])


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


class _LeaguePlanRig(_Game):
    """A league that chooses its own profile and numbers for its check before a game."""

    LEAGUE = 9201

    def own(self, **changes):
        from app import sports_times
        sports_times.set_league(self.LEAGUE, changes)

    def profile(self, name='Quick', duration=5, wait=2):
        from app.database import HealthCheckProfile
        p = HealthCheckProfile(name=name, test_duration_seconds=duration, wait_between_channels_seconds=wait)
        db.session.add(p)
        db.session.commit()
        return p.id

    def run_seeing(self, rid):
        """run_check, keeping the settings each test ran on."""
        self.settings_seen = []

        def fake(app, channel_id, *a, **kw):
            self.settings_seen.append(kw.get('settings'))
            return self._fake_test(app, channel_id)

        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake), \
                mock.patch.object(channel_tester, '_interruptible_sleep'), \
                mock.patch.object(sched, 'reschedule_game_check',
                                  side_effect=lambda r, at: self.rescheduled.append((r, at))):
            channel_tester.run_game_check(self.t.app, rid)
        db.session.expire_all()

    def detail(self, rid):
        ev = RecordingEvent.query.filter(RecordingEvent.recording_id == rid, RecordingEvent.event_type.in_(
            [PRE_CHECK_PASSED, PRE_CHECK_FAILED, PRE_CHECK_SKIPPED])).one()
        return ev.detail


class LeaguePlanTests(_LeaguePlanRig):
    """The automatic check before a game on its league's own profile and numbers, or the defaults
    in Settings (dev/changelog/1840): a recording's own check and the check of a game nobody
    records both take them, the profile's settings reach each test and the time a check needs
    before the start, a profile gone since it was chosen runs on the global settings and says so,
    and a league's own numbers give the tester up to other work but never to the recording's own."""

    def test_a_recordings_check_goes_as_far_as_its_leagues_own_numbers(self):
        """The default stops once two work on two accounts; the league asked for three checks."""
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.own(check_plan={'rule': game_check.RULE_CHECKS, 'count': 3})
        self.run_seeing(rid)
        self.assertEqual(self.checked, [lone.id, wide[0].id, wide[1].id])
        self.assertIn('set to check 3 channels', self.detail(rid))
        self.assertIn('on the global health check settings', self.detail(rid))

    def test_without_choices_of_its_own_a_league_runs_on_the_defaults_and_says_nothing_of_them(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.run_seeing(rid)
        self.assertEqual(self.checked, [lone.id, wide[0].id])
        self.assertTrue(all(s is None for s in self.settings_seen))
        self.assertNotIn('It ran on', self.detail(rid))

    def test_a_recordings_check_runs_on_its_leagues_profile(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.own(check_profile=self.profile())
        self.run_seeing(rid)
        self.assertTrue(self.settings_seen)
        for s in self.settings_seen:
            self.assertEqual((s['test_duration_seconds'], s['wait_between_channels_seconds']), (5, 2))
        self.assertIn('It ran on the health check profile "Quick"', self.detail(rid))

    def test_settings_default_profile_reaches_a_league_on_the_default(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        pid = self.profile()
        self.t.sandbox_config({'channel_testing': {'game_check': {'profile_id': pid}}})
        self.run_seeing(rid)
        self.assertTrue(all(s['test_duration_seconds'] == 5 for s in self.settings_seen))

    def test_a_league_can_choose_the_global_settings_over_a_default_profile(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.t.sandbox_config({'channel_testing': {'game_check': {'profile_id': self.profile()}}})
        self.own(check_profile=game_check.PROFILE_GLOBAL)
        self.run_seeing(rid)
        self.assertTrue(self.settings_seen)
        self.assertTrue(all(s is None for s in self.settings_seen))

    def test_the_profiles_length_decides_whether_there_is_time_before_the_start(self):
        """The recording starts 1 h 55 min out; a profile that watches each channel for two hours
        cannot finish a check before it, where the global settings' one second can."""
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.own(check_profile=self.profile('Marathon', duration=7200))
        self.run_seeing(rid)
        self.assertEqual(self.checked, [])
        self.assertIn('Not enough time before the recording starts', self.detail(rid))

    def test_a_profile_gone_since_it_was_chosen_runs_on_the_global_settings_and_says_so(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.own(check_profile=999)
        self.run_seeing(rid)
        self.assertTrue(self.checked)
        self.assertTrue(all(s is None for s in self.settings_seen))
        self.assertIn('since the profile chosen for it was deleted', self.detail(rid))

    def test_its_own_numbers_give_way_only_to_another_recordings_check(self):
        """Never to its own recording's jobs, and never to a health check, which can wait."""
        lone, wide = self.supercars()
        rid = self.recording(lone)
        self.own(check_plan={'rule': game_check.RULE_CHECKS, 'count': 4})
        asked = []

        def wanted(**kw):
            asked.append(kw)
            return len(asked) >= 2

        with mock.patch.object(sched, 'tester_wanted_soon', side_effect=wanted):
            self.run_seeing(rid)
        self.assertEqual(self.checked, [lone.id, wide[0].id])
        self.assertTrue(asked and all(a == {'exclude_recording': rid, 'health_checks': False} for a in asked))
        self.assertIn("leave the tester free for a recording's check", self.detail(rid))
        self.assertTrue(self.rescheduled, 'a pass that gave way is checked again before the start')


    def test_the_default_numbers_never_give_the_tester_up(self):
        lone, wide = self.supercars()
        rid = self.recording(lone)
        with mock.patch.object(sched, 'tester_wanted_soon', return_value=True) as wanted:
            self.run_seeing(rid)
        wanted.assert_not_called()
        self.assertEqual(self.checked, [lone.id, wide[0].id])

    def test_the_check_of_a_game_nobody_records_takes_the_leagues_plan(self):
        _lone, wide = self.supercars()
        pid = self.profile()
        self.own(check_plan={'rule': game_check.RULE_CHECKS, 'count': 3}, check_profile=pid)
        seen = []

        def fake(app, channel_id, *a, **kw):
            seen.append(kw.get('settings'))
            return self._fake_test(app, channel_id)

        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake), \
                mock.patch.object(channel_tester, '_interruptible_sleep'), \
                mock.patch.object(sched, 'tester_wanted_soon', return_value=False):
            self.assertIsNone(channel_tester.start_game_check(self.t.app, self.event.id, wait=True, manual=False))
        db.session.expire_all()
        self.assertEqual(len(self.checked), 3)
        self.assertTrue(all(s['test_duration_seconds'] == 5 for s in seen))
        words = game_check.last_pass(db.session.get(SportsEvent, self.event.id))['summary']
        self.assertIn('before it starts', words)
        self.assertIn('It ran on the health check profile "Quick", set to check 3 channels.', words)

    def test_a_persons_health_check_opens_on_the_leagues_choices(self):
        self.supercars()
        pid = self.profile()
        self.own(check_plan={'rule': game_check.RULE_WORKING, 'count': 3, 'max_checks': 9}, check_profile=pid)
        got = self.t.app.test_client().get(f'/api/sports/events/{self.event.id}/check').get_json()
        self.assertEqual(got['defaults'], {'rule': 'working', 'count': 3, 'accounts': 1, 'max_checks': 9,
                                           'profile_id': pid})
        self.assertEqual(got['opens_on'], "It opens on Pretend Racing's own settings for its check before a race.")

    def test_a_persons_health_check_on_the_defaults_says_nothing_of_them(self):
        self.supercars()
        got = self.t.app.test_client().get(f'/api/sports/events/{self.event.id}/check').get_json()
        self.assertEqual(got['opens_on'], '')


class LeaguePlanLastPassTests(_LeaguePlanRig):
    """A recording starting 17 minutes out: its check is the last pass, and nothing checks again
    after it, so on its league's own numbers it keeps the tester to the end (dev/changelog/1840)."""

    lead = timedelta(minutes=22)

    def test_its_last_pass_never_gives_way(self):
        lone, _wide = self.supercars()
        rid = self.recording(lone)
        self.own(check_plan={'rule': game_check.RULE_CHECKS, 'count': 4})
        with mock.patch.object(sched, 'tester_wanted_soon', return_value=True) as wanted:
            self.run_seeing(rid)
        wanted.assert_not_called()
        self.assertEqual(len(self.checked), 4)
        self.assertEqual(self.rescheduled, [])



class LeaguePlanRouteTests(_Game):
    """Where a league's choices and the default profile are set, and what a deleted profile leaves
    behind (dev/changelog/1840, mockup 74). Enforcement is the server's: every route refuses what
    the dialogs refuse."""

    def setUp(self):
        super().setUp()
        from app.database import HealthCheckProfile
        self.client = self.t.app.test_client()
        db.session.add(HealthCheckProfile(name='Quick', test_duration_seconds=5, wait_between_channels_seconds=15))
        db.session.commit()
        self.pid = HealthCheckProfile.query.filter_by(name='Quick').one().id
        self.league_id = self.event.league_id
        self.url = f'/api/sports/leagues/{self.league_id}/game-times'

    def rule(self):
        from app import sports_times
        return sports_times.Rules().of(9201)

    def test_the_plan_dialog_reads_the_default_and_the_leagues_own(self):
        got = self.client.get(f'/api/sports/leagues/{self.league_id}/check-plan').get_json()
        self.assertEqual(got['default'], {'rule': 'accounts', 'count': 2, 'accounts': 2, 'max_checks': 6})
        self.assertIsNone(got['own'])
        self.assertEqual(got['default_words'], 'Until 2 work on different accounts, at most 6 checks.')
        self.assertEqual(got['settings_url'], '/settings?q=channel_testing.game_check')
        self.assertIn("a race's channels goes before it starts, for Pretend Racing", got['intro'])
        plan = {'rule': 'accounts', 'count': 4, 'accounts': 3, 'max_checks': 12}
        self.assertEqual(self.client.put(self.url, json={'check_plan': plan}).status_code, 200)
        got = self.client.get(f'/api/sports/leagues/{self.league_id}/check-plan').get_json()
        self.assertEqual(got['own'], plan)
        self.assertEqual(got['own_words'], 'Until 4 work on at least 3 accounts, at most 12 checks.')
        self.assertEqual(self.client.get('/api/sports/leagues/99999/check-plan').status_code, 404)

    def test_a_plan_the_dialog_would_refuse_is_refused_here_too(self):
        r = self.client.put(self.url, json={'check_plan': {'rule': 'working', 'count': 4, 'max_checks': 3}})
        self.assertEqual(r.status_code, 400)
        self.assertIn('takes at least 4 checks', r.get_json()['error'])
        r = self.client.put('/api/sports/game-times', json={'check_plan': {'rule': 'checks', 'count': 2}})
        self.assertEqual(r.status_code, 400)
        self.assertIn('Settings, under Health checks', r.get_json()['error'])
        self.assertIsNone(self.rule().check_plan)

    def test_the_profile_row_saves_an_id_the_global_settings_or_the_default(self):
        self.assertEqual(self.client.put(self.url, json={'check_profile': str(self.pid)}).status_code, 200)
        self.assertEqual(self.rule().check_profile, self.pid)
        self.assertEqual(self.client.put(self.url, json={'check_profile': 'global'}).status_code, 200)
        self.assertEqual(self.rule().check_profile, 'global')
        self.assertEqual(self.client.put(self.url, json={'check_profile': ''}).status_code, 200)
        self.assertIsNone(self.rule().check_profile)
        r = self.client.put(self.url, json={'check_profile': '999'})
        self.assertEqual(r.status_code, 400)
        self.assertIn('no longer exists', r.get_json()['error'])
        self.assertEqual(self.client.put(self.url, json={'check_profile': 'quick'}).status_code, 400)

    def test_settings_default_profile_is_checked_on_the_server(self):
        from app.config import load_config
        path = 'channel_testing.game_check.profile_id'

        def save(value):
            return self.client.post('/api/settings/field', json={'path': path, 'value': value})
        self.assertEqual(save(str(self.pid)).status_code, 200)
        self.assertEqual(load_config()['channel_testing']['game_check']['profile_id'], self.pid)
        self.assertEqual(save('999').status_code, 400)
        self.assertEqual(save('quick').status_code, 400)
        # The page's select sends a numeric choice as a number (dev/docs/BUGS.md 2026-12-06 @ 08:38 PM).
        self.assertEqual(save('').status_code, 200)
        self.assertEqual(save(self.pid).status_code, 200)
        self.assertEqual(load_config()['channel_testing']['game_check']['profile_id'], self.pid)
        self.assertEqual(save(True).status_code, 400)
        self.assertEqual(save('').status_code, 200)
        self.assertIsNone(load_config()['channel_testing']['game_check']['profile_id'])

    def test_deleting_a_profile_takes_it_out_of_the_default_and_every_league(self):
        from app.config import load_config
        self.client.post('/api/settings/field', json={'path': 'channel_testing.game_check.profile_id',
                                                      'value': str(self.pid)})
        self.client.put(self.url, json={'check_profile': str(self.pid), 'go_by': 'guide'})
        page = self.client.get('/health-check-profiles').get_data(as_text=True)
        # tojson writes an apostrophe as the escape \u0027.
        self.assertIn(f'"{self.pid}": ["every league\\u0027s check before a game", '
                      f'"Pretend Racing\\u0027s check before a game"]', page)
        self.assertEqual(self.client.delete(f'/api/health-check-profiles/{self.pid}').status_code, 200)
        self.assertIsNone(load_config()['channel_testing']['game_check']['profile_id'])
        self.assertIsNone(self.rule().check_profile)
        self.assertEqual(self.rule().go_by, 'guide', "the league's other answers stay")

    def test_the_games_channel_list_goes_by_the_leagues_numbers(self):
        """The list's running line falls back to `max_checks`; a league's own plan sets it."""
        self.supercars()
        self.client.put(self.url, json={'check_plan': {'rule': 'working', 'count': 3, 'max_checks': 9}})
        got = self.client.get(f'/api/sports/events/{self.event.id}/channels').get_json()
        self.assertEqual((got['wanted'], got['max_checks']), (3, 9))

    def test_settings_names_a_default_profile_that_is_gone(self):
        self.t.sandbox_config({'channel_testing': {'game_check': {'profile_id': 999}}})
        page = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('<option value="999" selected>A deleted profile (checks run without it)</option>',
                      page)
        sports = self.client.get('/sports').get_data(as_text=True)
        self.assertIn('since the profile chosen in Settings was deleted', sports)

    def test_a_delete_that_cannot_clear_config_deletes_nothing(self):
        from app.database import HealthCheckProfile
        self.client.put(self.url, json={'check_profile': str(self.pid)})
        with mock.patch('app.config.save_config', side_effect=OSError('read-only file system')):
            r = self.client.delete(f'/api/health-check-profiles/{self.pid}')
        self.assertEqual(r.status_code, 500)
        self.assertIn('was not deleted', r.get_json()['error'])
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(HealthCheckProfile, self.pid))
        self.assertEqual(self.rule().check_profile, self.pid)

    def test_the_league_card_carries_both_rows_and_sports_schedules_names_its_choices(self):
        page = self.client.get(f'/sports/{self.league_id}').get_data(as_text=True)
        self.assertIn('data-gt-field="check_profile"', page)
        self.assertIn('<option value="" selected>Default (Global defaults)</option>', page)
        self.assertIn('The global health check settings watch each channel for 1 s', page)
        self.assertIn(f'data-check-plan="/api/sports/leagues/{self.league_id}/check-plan"', page)
        self.assertIn('Until 2 work on different accounts, at most 6 checks.', page)
        self.assertIn('as far as How far the check goes, below, says.', page)
        self.assertIn('href="/settings?q=channel_testing.game_check" target="_blank"', page)
        self.client.put(self.url, json={'check_profile': str(self.pid),
                                        'check_plan': {'rule': 'working', 'count': 3, 'max_checks': 9}})
        page = self.client.get(f'/sports/{self.league_id}').get_data(as_text=True)
        self.assertIn(f'<option value="{self.pid}" selected>Quick</option>', page)
        self.assertIn('Quick watches each channel for 5 s and rests an account 15 s between checks.', page)
        self.assertIn('Until 3 work, at most 9 checks. A recording', page)
        self.assertIn('Default: until 2 work on different accounts, at most 6 checks, set in', page)
        sports = self.client.get('/sports').get_data(as_text=True)
        self.assertIn('Pretend Racing (checks on Quick, checks until 3 work, at most 9 checks)', sports)
        self.assertNotIn('data-gt-field="check_profile"', sports)
        self.assertIn('until 2 work on different accounts, at most 6 checks, on the global health check settings.',
                      sports)


if __name__ == '__main__':
    unittest.main()
