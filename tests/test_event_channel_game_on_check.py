"""A game's PPV, event and team channels are checked once the game is on, the one time a check of
them counts, and left out of the check hours before it. A recording looks at them once more just
before it starts: a pass puts one ahead for that recording alone and a failure moves nothing
(dev/docs/DESIGN-sports-data.md 20.3).

Made-up league and channels; a throwaway temp SQLite database.

  python3 -m unittest tests.test_event_channel_game_on_check
"""
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

import yaml

from tests.support.game_check import GameRig
from tests.support.seed import make_group

from app import channel_tester, db, event_channels, game_check as gc, health_checks_view, recorder, seat_moves
from app import scheduler as sched
from app.config import load_config
from app.database import (PRE_CHECK_FAILED, PRE_CHECK_PASSED, PRE_CHECK_SKIPPED, REC_STATUS_IN_PROGRESS,
                          TEST_NOT_COUNTED_OUTSIDE_GAME, Channel, ChannelTest, Recording, RecordingEvent, SportsEvent)

PPV = 'US| RACING PPV'
RESULTS = (PRE_CHECK_PASSED, PRE_CHECK_FAILED, PRE_CHECK_SKIPPED)


class _Rig(GameRig):
    def setUp(self):
        super().setUp()
        with open(self.t._cfg_path, encoding='utf-8') as fh:
            cfg = yaml.safe_load(fh)
        cfg['sports_data']['use_event_channels'] = True
        self.t.sandbox_config(cfg)
        self.ppv = self.listed('Event 12', PPV)
        self.ppv2 = self.listed('Event 14', PPV)
        self.usual = self.listed('Sport 1', 'US| SPORTS', 95)
        self.usual2 = self.listed('Sport 2', 'US| SPORTS', 93)

    def listed(self, name, category, score=None):
        ch = self.channel(name, score, category_name=category)
        self.lists(ch, self.race, hours=3)
        return ch

    def _fake_test(self, app, channel_id, *a, **kw):
        """The rig's stand-in, with what the real one stores of a check outside its game."""
        tid = super()._fake_test(app, channel_id, *a, **kw)
        if tid is not None:
            with app.app_context():
                t = db.session.get(ChannelTest, tid)
                t.pre_check_recording_id = kw.get('pre_check_recording_id')
                if (event_channels.is_event_category(db.session.get(Channel, channel_id).category_name)
                        and datetime.utcnow() < db.session.get(SportsEvent, self.event.id).start_at):
                    t.not_counted = TEST_NOT_COUNTED_OUTSIDE_GAME
                db.session.commit()
        return tid

    def result(self, rid):
        db.session.expire_all()
        return RecordingEvent.query.filter(RecordingEvent.recording_id == rid, RecordingEvent.event_type.in_(RESULTS)
                                           ).order_by(RecordingEvent.id.desc()).first()

    def start_check(self, **kw):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            refusal = channel_tester.start_game_check(self.t.app, self.event.id, manual=kw.pop('manual', False),
                                                      wait=True, **kw)
        db.session.expire_all()
        return refusal

    def order(self, rid):
        db.session.expire_all()
        return [c.id for c in recorder.game_failover_channels(db.session.get(Recording, rid)).channels]


class HoursBeforeTests(_Rig):
    check_games = 'all'

    def test_the_first_pass_leaves_them_out_and_arms_the_last(self):
        rid = self.recording(self.usual)
        self.run_check(rid)
        self.assertEqual(set(self.checked), {self.usual.id, self.usual2.id})
        rec = db.session.get(Recording, rid)
        self.assertEqual(self.rescheduled, [(rid, rec.start_time - gc.LAST_PASS_LEAD)],
                         'the last pass is armed though the first found enough')
        ev = self.result(rid)
        extra = json.loads(ev.extra_data)
        self.assertIs(extra['reached'], True)
        self.assertEqual(extra['start'], rec.start_time.isoformat())
        self.assertIn('2 PPV, event or team channels carrying it are checked at', ev.detail)

    def test_a_recording_with_only_those_waits_for_the_last_pass(self):
        for ch in (self.usual, self.usual2):
            ch.test_enabled = False
        db.session.commit()
        rid = self.recording(self.ppv)
        self.run_check(rid)
        self.assertEqual(self.checked, [])
        self.assertEqual(len(self.rescheduled), 1)
        ev = self.result(rid)
        self.assertEqual(ev.event_type, PRE_CHECK_SKIPPED)
        self.assertIs(json.loads(ev.extra_data)['reached'], False)

    def test_the_automatic_check_of_an_unrecorded_game_leaves_them_out(self):
        self.verdicts = {self.usual.id: 'FAILED', self.usual2.id: 'FAILED'}
        self.assertIsNone(self.start_check())
        self.assertEqual(set(self.checked), {self.usual.id, self.usual2.id})

    def test_a_person_still_checks_what_they_ask(self):
        self.verdicts = {self.usual.id: 'FAILED', self.usual2.id: 'FAILED'}
        self.assertIsNone(self.start_check(manual=True))
        self.assertTrue({self.ppv.id, self.ppv2.id} <= set(self.checked))

    def test_a_persons_check_hours_before_moves_no_recording(self):
        for ch in (self.usual, self.usual2):
            ch.test_enabled = False
        db.session.commit()
        rid = self.recording(self.ppv)
        self.verdicts = {self.ppv.id: 'FAILED'}
        self.assertIsNone(self.start_check(manual=True, recording_id=rid))
        self.assertIn(self.ppv2.id, self.checked)
        self.assertEqual(db.session.get(Recording, rid).channel_id, self.ppv.id)

    def test_a_game_with_only_those_says_when_they_are_checked(self):
        for ch in (self.usual, self.usual2):
            ch.test_enabled = False
        db.session.commit()
        refusal = self.start_check()
        self.assertIn('checked once the game is on', refusal.words.replace('race', 'game'))
        self.assertEqual(self.checked, [])

    def test_the_health_checks_page_names_the_check_to_come(self):
        cfg = load_config()
        ahead = gc.on_checks_ahead([self.event], cfg, datetime.utcnow())
        self.assertEqual(ahead, {self.event.id: self.race + timedelta(minutes=5)})
        gc.note_event_pass(self.event.id, 'Checked.', None, False)
        db.session.expire_all()
        with self.t.app.test_request_context():
            rows = health_checks_view._game_rows(cfg, {'is_running': False}, {}, None, health_checks_view._When(), datetime.utcnow())
        self.assertEqual(rows[0].next_at, self.race + timedelta(minutes=5))
        self.assertIn('PPV, event and team channels once the', rows[0].tip)


class LastPassTests(_Rig):
    lead = timedelta(minutes=25)

    def first_pass(self, rid, reached, start=None):
        start = start or db.session.get(Recording, rid).start_time
        db.session.add(RecordingEvent(recording_id=rid, event_type=PRE_CHECK_PASSED, detail='x', extra_data=json.dumps(
            {'kind': 'game', 'reached': reached, 'start': start.isoformat()})))
        db.session.commit()

    def test_after_a_first_that_found_enough_it_checks_only_those(self):
        rid = self.recording(self.usual)
        self.first_pass(rid, True)
        self.run_check(rid)
        self.assertEqual(set(self.checked), {self.ppv.id, self.ppv2.id})

    def test_after_one_that_came_up_short_or_for_another_start_it_checks_all(self):
        self.verdicts = dict.fromkeys((self.usual.id, self.usual2.id, self.ppv.id, self.ppv2.id), 'FAILED')
        rid = self.recording(self.usual)
        self.first_pass(rid, True, start=self.race - timedelta(days=1))
        self.run_check(rid)
        self.assertEqual(len(set(self.checked)), 4)

    def test_with_nothing_left_to_check_it_says_nothing(self):
        for ch in (self.ppv, self.ppv2):
            ch.test_enabled = False
        db.session.commit()
        rid = self.recording(self.usual)
        self.first_pass(rid, True)
        before = self.result(rid).id
        self.run_check(rid)
        self.assertEqual((self.checked, self.result(rid).id), ([], before))

    def test_a_pass_goes_first_for_this_recording_alone(self):
        rid = self.recording(self.usual)
        self.first_pass(rid, True)
        self.verdicts = {self.ppv.id: 'FAILED'}
        plain = [c.id for c in recorder.event_failover_channels(self.event, now=datetime.utcnow()).channels]
        self.assertNotEqual(plain[0], self.ppv2.id)
        rec = self.run_check(rid)
        self.assertEqual(rec.channel_id, self.usual.id, 'a channel that works is not left for one')
        self.assertEqual(self.order(rid)[0], self.ppv2.id)
        found = recorder.game_failover_channels(db.session.get(Recording, rid))
        self.assertIn('so it goes first', found.why[self.ppv2.id])
        self.assertEqual([c.id for c in recorder.event_failover_channels(self.event, now=datetime.utcnow()).channels],
                         plain, 'every other surface keeps its order')

    def test_a_failure_moves_nothing(self):
        rid = self.recording(self.ppv)
        self.first_pass(rid, True)
        before = self.order(rid)
        self.verdicts = dict.fromkeys((self.ppv.id, self.ppv2.id), 'FAILED')
        rec = self.run_check(rid)
        self.assertEqual(rec.channel_id, self.ppv.id)
        self.assertEqual(self.order(rid), before)
        self.assertEqual(set(seat_moves.health_tiers([self.ppv.id, self.ppv2.id]).values()), {seat_moves.TIER_UNTESTED})
        ev = self.result(rid)
        self.assertEqual(ev.event_type, PRE_CHECK_SKIPPED)
        self.assertIn('not held against it', ev.detail)

    def test_its_own_failed_and_another_passed_moves_it_to_that_one(self):
        rid = self.recording(self.ppv)
        self.first_pass(rid, True)
        self.verdicts = {self.ppv.id: 'FAILED'}
        self.assertEqual(self.run_check(rid).channel_id, self.ppv2.id)
        ev = RecordingEvent.query.filter(RecordingEvent.recording_id == rid,
                                         RecordingEvent.detail.like('Moved from%')).one()
        self.assertIn('passed the check just before it', ev.detail)

    def test_its_own_failed_never_moves_it_to_an_ordinary_channel(self):
        rid = self.recording(self.ppv)
        self.verdicts = dict.fromkeys((self.ppv.id, self.ppv2.id), 'FAILED')
        self.assertEqual(self.run_check(rid).channel_id, self.ppv.id)

    def test_one_in_another_language_stays_behind(self):
        rid = self.recording(self.usual)
        self.first_pass(rid, True)
        self.verdicts = {self.ppv.id: 'FAILED'}
        self.run_check(rid)
        ChannelTest.query.filter_by(channel_id=self.ppv2.id).update({'audio_language': 'spa'})
        db.session.commit()
        with open(self.t._cfg_path, encoding='utf-8') as fh:
            cfg = yaml.safe_load(fh)
        cfg['channel_choice'] = {'language': 'eng'}
        self.t.sandbox_config(cfg)
        self.assertEqual(seat_moves.health_tiers([self.ppv2.id]), {self.ppv2.id: seat_moves.TIER_LANGUAGE})
        self.assertNotEqual(self.order(rid)[0], self.ppv2.id)
        found = recorder.game_failover_channels(db.session.get(Recording, rid))
        self.assertIn('Spanish audio', found.why[self.ppv2.id])
        rec = db.session.get(Recording, rid)
        self.assertNotEqual(seat_moves.start_candidates(rec, self.usual.account_id, load_config())[0][0].id, self.ppv2.id)

    def test_after_one_that_came_up_short_it_still_looks_at_those(self):
        rid = self.recording(self.usual)
        self.run_check(rid)
        self.assertIn(self.ppv.id, self.checked)

    def test_staying_on_its_own_failed_channel_is_not_called_passed(self):
        self.verdicts = dict.fromkeys((self.ppv.id, self.ppv2.id), 'FAILED')
        rid = self.recording(self.ppv)
        self.run_check(rid)
        ev = self.result(rid)
        self.assertEqual(ev.event_type, PRE_CHECK_SKIPPED)
        self.assertIn('stays on its own channel', ev.detail)

    def test_a_group_starts_on_and_moves_to_the_one_that_passed(self):
        group = make_group('Races', [self.usual, self.usual2, self.ppv])
        db.session.commit()
        rid = self.recording(self.usual, group)
        rec = db.session.get(Recording, rid)
        cfg = load_config()
        self.assertEqual(recorder._group_start_pick(rec, rid, cfg).best.id, self.usual.id)
        self.first_pass(rid, True)
        self.run_check(rid)
        rec = db.session.get(Recording, rid)
        self.assertEqual(recorder._group_start_pick(rec, rid, cfg).best.id, self.ppv.id)

    def test_a_start_with_no_connection_free_moves_to_the_one_that_passed(self):
        rid = self.recording(self.usual)
        self.first_pass(rid, True)
        self.verdicts = {self.ppv.id: 'FAILED'}
        self.run_check(rid)
        rec = db.session.get(Recording, rid)
        found = seat_moves.start_candidates(rec, self.usual.account_id, load_config())
        self.assertEqual(found[0][0].id, self.ppv2.id)


class WhileOnTests(_Rig):
    lead = timedelta(minutes=-10)
    check_games = 'all'

    def due(self, at=None):
        db.session.expire_all()
        return [e.id for e in gc.on_events(load_config(), at or datetime.utcnow())]

    def sweep(self, **patches):
        with mock.patch.object(sched, '_app', self.t.app), \
                mock.patch.object(sched, 'tester_wanted_soon', return_value=patches.get('wanted', False)), \
                mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test):
            sched._game_sweep_busy = True
            sched._game_check_sweep_work()
        db.session.expire_all()

    def test_the_sweep_checks_only_those_once(self):
        self.sweep()
        self.assertEqual(set(self.checked), {self.ppv.id, self.ppv2.id})
        self.assertTrue(all(t.not_counted is None for t in ChannelTest.query))
        self.assertIn('while it was on', gc.last_pass(db.session.get(SportsEvent, self.event.id))['summary'])
        self.sweep()
        self.assertEqual(len(self.checked), 2)

    def test_when_it_is_due(self):
        self.assertEqual(self.due(self.race + timedelta(minutes=4)), [])
        self.assertEqual(self.due(self.race + timedelta(minutes=5)), [self.event.id])
        self.assertEqual(self.due(self.race + timedelta(minutes=29)), [self.event.id])
        self.assertEqual(self.due(self.race + timedelta(minutes=30)), [])

    def test_a_check_before_a_start_that_moved_does_not_stand_in_for_it(self):
        gc.note_on_done(self.event.id)
        self.assertEqual(self.due(), [])
        ev = db.session.get(SportsEvent, self.event.id)
        ev.start_at = ev.guide_start = datetime.utcnow() + timedelta(hours=1)
        db.session.commit()
        self.assertEqual(self.due(ev.start_at + timedelta(minutes=6)), [self.event.id])

    def test_a_league_that_checks_none_and_the_switch_off(self):
        with mock.patch.object(event_channels, 'used_for_sports', return_value=False):
            self.assertEqual(self.due(), [])
        from app import sports_times
        sports_times.set_league(9201, {'check_games': 'off'})
        self.assertEqual(self.due(), [])

    def test_a_recorded_game_is_checked_but_not_on_the_recordings_channel(self):
        rid = self.recording(self.ppv)
        db.session.get(Recording, rid).status = REC_STATUS_IN_PROGRESS
        db.session.commit()
        self.sweep()
        self.assertEqual(self.checked, [self.ppv2.id])

    def test_a_game_with_none_is_asked_once_and_keeps_its_last_words(self):
        gc.note_event_pass(self.event.id, 'Checked before.', None, False)
        for ch in (self.ppv, self.ppv2):
            ch.test_enabled = False
        db.session.commit()
        self.sweep()
        self.assertEqual((self.checked, self.due()), ([], []))
        self.assertEqual(gc.last_pass(db.session.get(SportsEvent, self.event.id))['summary'], 'Checked before.')

    def test_a_wanted_or_busy_tester_leaves_it_due(self):
        self.sweep(wanted=True)
        self.assertEqual((self.checked, self.due()), ([], [self.event.id]))
        with channel_tester._lock:
            channel_tester._state.is_running = True
        self.sweep()
        self.assertEqual((self.checked, self.due()), ([], [self.event.id]))

    def test_it_ends_half_an_hour_in(self):
        with mock.patch.object(event_channels, 'CHECK_UNTIL', timedelta(minutes=9)):
            self.start_check(on=True)
        self.assertEqual(self.checked, [])

    def test_a_check_waits_behind_it(self):
        with mock.patch.object(sched, '_app', self.t.app), mock.patch.object(sched, 'tester_wanted_soon', return_value=False):
            self.assertTrue(sched._wanted_before_auto_check())
            gc.note_on_done(self.event.id)
            db.session.expire_all()
            self.assertFalse(sched._wanted_before_auto_check())


if __name__ == '__main__':
    unittest.main()
