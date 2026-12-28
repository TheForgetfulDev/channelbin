"""A game's automatic health check, per league and per followed team (app/game_auto_check.py).

A league, or a team in it, can have each followed game's channels checked as soon as the guide
lists them and each channel that starts carrying it later, until the game has what it is set to.
These drive the game check sweep's second half (scheduler._auto_check_sweep()) with
run_channel_test replaced by a stand-in that leaves the ChannelTest a real check would, so they
exercise which games are due, what a pass checks, what it counts and what it keeps on the game,
not ffmpeg. Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_game_auto_check
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.fakes import TurnsInOrder  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test,  # noqa: E402
                                make_guide_match)

from app import channel_tester, db, game_auto_check as gac, game_check, sports_times  # noqa: E402
from app import scheduler as sched  # noqa: E402
from app.database import ChannelTest, SportsEvent, SportsFollow, SportsLeague, SportsTeam  # noqa: E402

TITLE = 'PBL Hoops: Pretend Hawks at Pretend Owls'
HOME, AWAY = 501, 502


class AnswerTests(unittest.TestCase):
    """clean_answer(): what a person may save, and the shape it is stored in."""

    def test_each_rule_keeps_only_the_numbers_it_reads(self):
        self.assertEqual(gac.clean_answer({'rule': 'all', 'count': 9, 'max_checks': 4})[0], {'rule': 'all'})
        self.assertEqual(gac.clean_answer({'rule': 'checks', 'count': 6, 'max_checks': 2})[0],
                         {'rule': 'checks', 'count': 6})
        self.assertEqual(gac.clean_answer({'rule': 'working', 'count': 2, 'max_checks': 8, 'accounts': 3})[0],
                         {'rule': 'working', 'count': 2, 'max_checks': 8})
        self.assertEqual(gac.clean_answer({'rule': 'accounts', 'count': 2, 'accounts': 2, 'max_checks': 8,
                                           'profile': 4})[0],
                         {'rule': 'accounts', 'count': 2, 'accounts': 2, 'max_checks': 8, 'profile': 4})

    def test_the_skip_goes_only_with_a_count_or_every_channel(self):
        self.assertEqual(gac.clean_answer({'rule': 'checks', 'count': 6, 'skip': 48})[0]['skip'], 48)
        self.assertEqual(gac.clean_answer({'rule': 'all', 'skip': 12})[0]['skip'], 12)
        answer, why = gac.clean_answer({'rule': 'working', 'count': 2, 'max_checks': 6, 'skip': 24})
        self.assertIsNone(answer)
        self.assertIn('only with checking a number of channels or every channel', why)
        self.assertIsNone(gac.clean_answer({'rule': 'checks', 'count': 6, 'skip': 0})[0])

    def test_a_shape_it_cannot_read_is_refused_with_a_reason(self):
        for raw in (None, 'off', {}, {'rule': 'most'}, {'rule': 'checks'}, {'rule': 'checks', 'count': True},
                    {'rule': 'working', 'count': 4, 'max_checks': 2},
                    {'rule': 'accounts', 'count': 1, 'accounts': 3, 'max_checks': 4},
                    {'rule': 'all', 'profile': 'two'}):
            with self.subTest(raw=raw):
                answer, why = gac.clean_answer(raw)
                self.assertIsNone(answer)
                self.assertTrue(why)

    def test_the_words_name_how_far_it_goes_and_the_profile(self):
        self.assertEqual(gac.answer_words({'rule': 'checks', 'count': 6, 'skip': 48}, 'game', {}),
                         'Checks 6 channels of each game as your guide lists them, skipping channels checked '
                         'in the last 48 hours, on the global health check settings.')
        self.assertEqual(gac.answer_words({'rule': 'all', 'profile': 3}, 'game', {3: 'Long'}),
                         'Checks every channel carrying each game as your guide lists them, on the health '
                         'check profile "Long".')
        self.assertIn('since the profile chosen for it was deleted',
                      gac.answer_words({'rule': 'all', 'profile': 9}, 'game', {}))
        self.assertEqual(gac.answer_words(None, 'game', {}), 'Off.')


class _Rig(unittest.TestCase):
    """One followed game a day out between two teams, listed on channels of separate accounts."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(self._reset)
        self.t.sandbox_config({
            'display': {'timezone': 'America/New_York', 'time_format': '12h'},
            'channel_testing': {'connect_retries': 0, 'connect_timeout_seconds': 1,
                                'connect_retry_delay_seconds': 0, 'test_duration_seconds': 1,
                                'wait_between_channels_seconds': 0,
                                'game_check': {'lead_minutes': 120}},
            'sports_data': {'game_times': {'check_games': 'off'}}})
        self.now = datetime.utcnow().replace(second=0, microsecond=0)
        self.start = self.now + timedelta(days=1)
        self.league = SportsLeague(tsdb_id=9301, name='PBL', sport='Basketball', current_season='2099',
                                   match_terms=json.dumps(['PBL']))
        db.session.add(self.league)
        db.session.flush()
        db.session.add_all([SportsTeam(tsdb_id=HOME, full_name='Pretend Owls'),
                            SportsTeam(tsdb_id=AWAY, full_name='Pretend Hawks')])
        self.follow = SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0)
        db.session.add(self.follow)
        self.event = SportsEvent(tsdb_id=8301, league_id=self.league.id, name='Pretend Hawks vs Pretend Owls',
                                 home_team_id=HOME, away_team_id=AWAY, home_name='Pretend Owls',
                                 away_name='Pretend Hawks', start_at=self.start, guide_start=self.start,
                                 local_date=self.start.date())
        db.session.add(self.event)
        db.session.commit()
        self._n = 0
        self.verdicts = {}
        self.checked = []
        self.wanted = False
        self.gate = TurnsInOrder()

    def _reset(self):
        gac.forget_looks()
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()

    def channel(self, name='Sport', score=None, listed=True, account=None):
        self._n += 1
        account = account or make_account(f'Account {self._n}', max_connections=1)
        ch = make_channel(account, stream_id=700 + self._n, name=f'{name} {self._n}')
        ch.health_score = score
        db.session.flush()
        if listed:
            make_guide_match(self.event, ch, self.start, hours=3, title=TITLE)
        db.session.commit()
        return ch

    def answer(self, answer, team=None):
        sports_times.set_auto_check(self.league.tsdb_id, team, answer)
        gac.forget_looks()

    def _fake_test(self, app, channel_id, *a, **kw):
        self.checked.append(channel_id)
        verdict = self.verdicts.get(channel_id, 'COMPLETED')
        if verdict is None:
            return None
        # A pass checks on every account at once (dev/changelog/2426): the stand-ins end in
        # the order they began, each once the rest of the pass has settled.
        with self.gate.turn(), app.app_context():
            from app.database import Channel
            t = make_channel_test(db.session.get(Channel, channel_id), all_null=False, status=verdict,
                                  error_detail='no data received' if verdict == 'FAILED' else None,
                                  test_started_at=datetime.utcnow(), test_ended_at=datetime.utcnow())
            db.session.commit()
            return t.id

    def sweep(self):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test), \
             mock.patch.object(sched, 'tester_wanted_soon', return_value=False), \
             mock.patch.object(sched, '_wanted_before_auto_check', side_effect=lambda: self.wanted), \
             mock.patch.object(sched, '_app', self.t.app):
            sched._auto_check_sweep()
        db.session.expire_all()

    def stamped(self):
        return {cid for (cid,) in db.session.query(ChannelTest.channel_id)
                .filter(ChannelTest.game_check_event_id == self.event.id)}

    def record(self):
        return game_check._check_record(db.session.get(SportsEvent, self.event.id))

    def earlier_check(self, ch, status='COMPLETED', hours_ago=1, for_game=False):
        at = datetime.utcnow() - timedelta(hours=hours_ago)
        t = make_channel_test(ch, all_null=False, status=status, test_started_at=at, test_ended_at=at)
        if for_game:
            t.game_check_event_id = self.event.id
        db.session.commit()
        return t


class StorageTests(_Rig):

    def test_a_league_and_its_teams_answers_round_trip_and_off_is_absence(self):
        self.answer({'rule': 'checks', 'count': 6, 'skip': 48})
        self.answer({'rule': 'all'}, team=HOME)
        self.answer(gac.OFF, team=AWAY)
        rule = sports_times.Rules().of(self.league.tsdb_id)
        self.assertEqual(rule.auto_check, {'rule': 'checks', 'count': 6, 'skip': 48})
        self.assertEqual(rule.team_checks, {HOME: {'rule': 'all'}, AWAY: gac.OFF})
        self.answer(None, team=HOME)
        self.answer(None)
        rule = sports_times.Rules().of(self.league.tsdb_id)
        self.assertIsNone(rule.auto_check)
        self.assertEqual(rule.team_checks, {AWAY: gac.OFF})

    def test_off_on_the_league_is_no_answer_rather_than_a_stored_off(self):
        self.answer({'rule': 'all'})
        self.answer(gac.OFF)
        self.assertIsNone(sports_times.Rules().of(self.league.tsdb_id).auto_check)

    def test_a_bad_answer_is_refused_and_nothing_is_written(self):
        with self.assertRaises(ValueError):
            sports_times.set_auto_check(self.league.tsdb_id, None, {'rule': 'checks', 'count': 0})
        self.assertIsNone(sports_times.Rules().of(self.league.tsdb_id).auto_check)

    def test_a_deleted_profile_leaves_every_answer_on_the_global_settings(self):
        """Teardown: game_check.forget_profile() reaches the automatic answers, a team's too."""
        self.answer({'rule': 'all', 'profile': 7})
        self.answer({'rule': 'checks', 'count': 2, 'profile': 7}, team=HOME)
        self.answer({'rule': 'checks', 'count': 3, 'profile': 8}, team=AWAY)
        game_check.forget_profile(7)
        rule = sports_times.Rules().of(self.league.tsdb_id)
        self.assertEqual(rule.auto_check, {'rule': 'all'})
        self.assertEqual(rule.team_checks[HOME], {'rule': 'checks', 'count': 2})
        self.assertEqual(rule.team_checks[AWAY]['profile'], 8)

    def test_deleting_the_league_takes_its_answers(self):
        self.answer({'rule': 'all'}, team=HOME)
        self.assertTrue(sports_times.forget_league(self.league.tsdb_id))
        self.assertEqual(sports_times.Rules().of(self.league.tsdb_id).team_checks, {})

    def test_a_game_goes_by_its_home_teams_answer_then_its_away_teams_then_the_leagues(self):
        self.answer({'rule': 'checks', 'count': 6})
        self.assertEqual(gac.resolve(self.event, sports_times.Rules().of(self.league.tsdb_id)),
                         ({'rule': 'checks', 'count': 6}, None))
        self.answer(gac.OFF, team=AWAY)
        self.assertEqual(gac.resolve(self.event, sports_times.Rules().of(self.league.tsdb_id)), (gac.OFF, AWAY))
        self.answer({'rule': 'all'}, team=HOME)
        self.assertEqual(gac.resolve(self.event, sports_times.Rules().of(self.league.tsdb_id)),
                         ({'rule': 'all'}, HOME))


class DueTests(_Rig):

    def due_ids(self):
        from app.config import load_config
        return [g.event_id for g in gac.due(load_config(), datetime.utcnow())]

    def test_a_listed_followed_game_with_an_answer_on_is_due(self):
        self.channel()
        self.answer({'rule': 'checks', 'count': 2})
        self.assertEqual(self.due_ids(), [self.event.id])

    def test_nothing_is_due_with_every_answer_off(self):
        self.channel()
        self.assertEqual(self.due_ids(), [])
        self.answer({'rule': 'checks', 'count': 2})
        self.answer(gac.OFF, team=HOME)
        self.assertEqual(self.due_ids(), [], "the home team's Off decides the game")

    def test_a_game_not_followed_not_listed_started_or_postponed_is_not_due(self):
        self.answer({'rule': 'checks', 'count': 2})
        self.assertEqual(self.due_ids(), [], 'not in the guide yet')
        self.channel()
        db.session.delete(self.follow)
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=999, rule_id=0))
        db.session.commit()
        self.assertEqual(self.due_ids(), [], 'only another team is followed')
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=AWAY, rule_id=0))
        db.session.commit()
        self.assertEqual(self.due_ids(), [self.event.id], 'a followed team plays in it')
        self.event.postponed = True
        db.session.commit()
        self.assertEqual(self.due_ids(), [])
        self.event.postponed = False
        self.event.guide_start = datetime.utcnow() - timedelta(minutes=1)
        db.session.commit()
        self.assertEqual(self.due_ids(), [], 'it has started')

    def test_a_game_its_sources_dropped_or_called_off_is_not_due(self):
        """TheSportsDB cancels a game by deleting it, and ESPN keeps it listed as canceled
        (dev/changelog/2226): the checks went on testing channels for a game not being played."""
        self.channel()
        self.answer({'rule': 'checks', 'count': 2})
        self.assertEqual(self.due_ids(), [self.event.id])
        self.event.missing_since = datetime.utcnow()
        db.session.commit()
        self.assertEqual(self.due_ids(), [], "TheSportsDB's latest answer no longer lists it")
        self.event.missing_since = None
        self.event.espn_called_off, self.event.espn_called_off_at = 'canceled', datetime.utcnow()
        db.session.commit()
        self.assertEqual(self.due_ids(), [], 'ESPN says it is canceled')
        self.event.espn_called_off = self.event.espn_called_off_at = None
        db.session.commit()
        self.assertEqual(self.due_ids(), [self.event.id])

    def test_a_game_already_at_its_count_is_not_walked_again(self):
        a, b = self.channel(), self.channel()
        self.earlier_check(a, for_game=True)
        self.earlier_check(b, for_game=True)
        self.answer({'rule': 'checks', 'count': 2})
        self.assertEqual(self.due_ids(), [])
        self.assertIsNotNone(gac.look_of(self.event.id))


class PassTests(_Rig):

    def test_a_pass_checks_what_the_answer_asks_and_stamps_each_check_with_the_game(self):
        chans = [self.channel(score=s) for s in (90, 70, 50, 30)]
        self.answer({'rule': 'checks', 'count': 3})
        self.sweep()
        self.assertEqual(len(self.checked), 3)
        self.assertEqual(self.stamped(), set(self.checked))
        self.assertTrue(set(self.checked) <= {c.id for c in chans})
        record = self.record()
        self.assertTrue(record['auto'])
        self.assertFalse(record['running'])
        self.assertIn('This was the automatic health check of PBL games.', record['summary'])

    def test_its_pass_never_moves_the_time_the_check_before_the_game_reads(self):
        """An early pass must not stand in for the check just before the game
        (game_check.due_events() reads channel_check_at)."""
        self.channel()
        self.answer({'rule': 'all'})
        self.sweep()
        event = db.session.get(SportsEvent, self.event.id)
        self.assertIsNone(event.channel_check_at)
        last = game_check.last_pass(event)
        self.assertTrue(last['auto'])
        self.assertIsNotNone(last['at'])

    def test_checks_made_for_the_game_by_anything_count_and_are_not_repeated(self):
        a, b, c = self.channel(score=90), self.channel(score=60), self.channel(score=30)
        self.earlier_check(a, for_game=True)
        self.answer({'rule': 'checks', 'count': 2})
        self.sweep()
        self.assertNotIn(a.id, self.checked)
        self.assertEqual(len(self.checked), 1)
        self.assertTrue(set(self.checked) <= {b.id, c.id})

    def test_a_second_sweep_finds_the_game_done_and_checks_nothing(self):
        for _ in range(3):
            self.channel()
        self.answer({'rule': 'checks', 'count': 2})
        self.sweep()
        self.assertEqual(len(self.checked), 2)
        self.checked.clear()
        self.sweep()
        self.assertEqual(self.checked, [])

    def test_every_channel_checks_each_stream_once_and_a_new_one_when_it_is_listed(self):
        first = [self.channel() for _ in range(3)]
        self.answer({'rule': 'all'})
        self.sweep()
        self.assertEqual(sorted(self.checked), sorted(c.id for c in first))
        self.checked.clear()
        self.sweep()
        self.assertEqual(self.checked, [], 'nothing new listed')
        late = self.channel()
        self.sweep()
        self.assertEqual(self.checked, [late.id])

    def test_enough_working_counts_what_already_works_and_stops_there(self):
        a, b, c, d = (self.channel(score=s) for s in (90, 70, 50, 30))
        self.earlier_check(a, 'COMPLETED')            # works already, by another check
        self.verdicts[b.id] = 'FAILED'
        self.answer({'rule': 'working', 'count': 2, 'max_checks': 6})
        self.sweep()
        self.assertNotIn(a.id, self.checked, 'a working channel is counted, not checked again')
        self.assertEqual(self.checked, [b.id, c.id])

    def test_enough_working_stops_at_its_ceiling_over_the_games_life(self):
        chans = [self.channel(score=s) for s in (90, 70, 50, 30)]
        self.earlier_check(chans[0], 'FAILED', for_game=True)
        for ch in chans:
            self.verdicts[ch.id] = 'FAILED'
        self.answer({'rule': 'working', 'count': 2, 'max_checks': 3})
        self.sweep()
        self.assertEqual(len(self.checked), 2, 'one of its three checks was already made')
        self.assertIn('the most it was set to check', self.record()['summary'])

    def test_a_skip_leaves_out_what_was_checked_lately_and_says_when_it_looks_again(self):
        recent, fresh = self.channel(score=90), self.channel(score=50)
        self.earlier_check(recent, 'FAILED', hours_ago=2)
        self.answer({'rule': 'checks', 'count': 2, 'skip': 24})
        self.sweep()
        self.assertEqual(self.checked, [fresh.id])
        look = gac.look_of(self.event.id)
        self.assertEqual(look.held, 1)
        self.assertLessEqual(look.wake, datetime.utcnow() + gac.RELOOK, "and looked at again within the hour")
        self.assertIn('(1 was)', self.record()['summary'])

    def test_it_never_starts_while_anything_else_wants_the_tester(self):
        self.channel()
        self.answer({'rule': 'all'})
        self.wanted = True
        self.sweep()
        self.assertEqual(self.checked, [])
        self.assertIsNone(gac.look_of(self.event.id), 'the next sweep tries again')

    def test_a_pass_gives_the_tester_up_between_checks_and_the_next_sweep_goes_on(self):
        # Two accounts with two channels each: the accounts' first checks begin together,
        # and the pass is asked again before either starts its second.
        for _ in range(2):
            first = self.channel()
            self.channel(account=first.account)
        self.answer({'rule': 'all'})
        calls = []

        def wanted():
            calls.append(1)
            return len(calls) > 1      # free before the pass, wanted once it has made a check
        self.wanted = False
        with mock.patch.object(sched, '_wanted_before_auto_check', side_effect=wanted):
            with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test), \
                 mock.patch.object(sched, 'tester_wanted_soon', return_value=False), \
                 mock.patch.object(sched, '_app', self.t.app):
                sched._auto_check_sweep()
        self.assertEqual(len(self.checked), 2)
        db.session.expire_all()
        self.assertEqual(self.record()['stop'], game_check.STOP_YIELD)
        self.assertIn('Its next pass checks the rest.', self.record()['summary'])
        self.assertIsNone(gac.look_of(self.event.id))
        self.sweep()
        self.assertEqual(len(self.checked), 4)

    def test_a_teams_off_keeps_its_games_unchecked_while_the_league_is_on(self):
        self.channel()
        self.answer({'rule': 'all'})
        self.answer(gac.OFF, team=AWAY)
        self.sweep()
        self.assertEqual(self.checked, [])

    def test_a_pass_on_a_teams_answer_says_whose_it_was(self):
        self.channel()
        self.answer({'rule': 'all'}, team=HOME)
        self.sweep()
        self.assertIn('This was the automatic health check of Pretend Owls games.', self.record()['summary'])

    def test_after_the_pass_the_check_before_the_game_still_runs(self):
        """The pre-game sweep finds the game inside its lead as before: the early pass did not
        write the time it reads."""
        self.channel()
        self.answer({'rule': 'all'})
        self.sweep()
        sports_times.set_default({'check_games': 'all'})
        event = db.session.get(SportsEvent, self.event.id)
        from app.config import load_config
        later = event.guide_start - timedelta(minutes=60)
        self.assertEqual([e.id for e in game_check.due_events(load_config(), later)], [self.event.id])


class SweepTests(_Rig):
    """What keeps the sweep honest between passes: a game it cannot finish is looked at again, an
    answer changed under it wins, it comes last on the tester, and it leaves a recorded game's
    window to the recording's own check."""

    def due_ids(self):
        from app.config import load_config
        return [g.event_id for g in gac.due(load_config(), datetime.utcnow())]

    def test_a_channel_it_could_not_check_brings_the_game_back_within_the_hour(self):
        """A one-connection account in use refuses the check: the game is not parked until the guide
        lists something new, and its row says why the rest waits."""
        a, b = self.channel(score=90), self.channel(score=50)
        self.verdicts[b.id] = None            # its account had no connection free
        self.answer({'rule': 'all'})
        self.sweep()
        self.assertEqual(sorted(self.checked), sorted([a.id, b.id]))
        look = gac.look_of(self.event.id)
        self.assertTrue(look.stalled)
        self.assertLessEqual(look.wake, datetime.utcnow() + gac.RELOOK)
        self.assertEqual(self.due_ids(), [])
        line = gac.game_line({'rule': 'all'}, '', gac.Progress(checked=frozenset({1}), streams=frozenset({1, 2})),
                             False, look, 'game', 'games', True)
        self.assertIn('The rest cannot be checked now', line)
        later = datetime.utcnow() + gac.RELOOK + timedelta(minutes=1)
        from app.config import load_config
        self.assertEqual([g.event_id for g in gac.due(load_config(), later)], [self.event.id])

    def test_a_look_made_under_another_answer_counts_for_nothing(self):
        for _ in range(4):
            self.channel()
        self.answer({'rule': 'checks', 'count': 2})
        self.sweep()
        self.assertEqual(self.due_ids(), [])
        # Saved without the route's forget_looks(): as when a sweep running at the time notes it.
        sports_times.set_auto_check(self.league.tsdb_id, None, {'rule': 'checks', 'count': 4})
        self.assertEqual(self.due_ids(), [self.event.id])

    def test_an_answer_switched_off_while_the_sweep_runs_stops_its_next_pass(self):
        self.channel()
        self.answer({'rule': 'all'})
        from app.config import load_config
        games = gac.due(load_config(), datetime.utcnow())
        self.answer(None)
        with mock.patch.object(gac, 'due', return_value=games):
            self.sweep()
        self.assertEqual(self.checked, [])

    def test_a_pass_that_raises_waits_an_hour_rather_than_every_sweep(self):
        self.channel()
        self.answer({'rule': 'all'})
        with mock.patch.object(channel_tester, 'start_game_check', side_effect=RuntimeError('boom')):
            self.sweep()
        look = gac.look_of(self.event.id)
        self.assertGreater(look.wake, datetime.utcnow() + timedelta(minutes=55))
        self.assertEqual(self.due_ids(), [])

    def test_a_recorded_game_is_left_to_its_recordings_check_inside_the_lead(self):
        from tests.support.seed import make_recording
        from app.database import RecordingSports
        self.start = datetime.utcnow() + timedelta(minutes=90)               # inside the 120-minute lead
        self.event.guide_start = self.event.start_at = self.start
        ch = self.channel()
        self.answer({'rule': 'all'})
        rec = make_recording(status='SCHEDULED', name='game', channel_id=ch.id,
                             start_time=self.event.guide_start, stop_time=self.event.guide_start + timedelta(hours=3))
        db.session.flush()
        db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=self.event.tsdb_id, league_name='PBL',
                                       event_name=self.event.name, strength='strong', airing='first', reason='x',
                                       linked_at=datetime.utcnow(), updated_at=datetime.utcnow()))
        db.session.commit()
        self.assertEqual(self.due_ids(), [])
        db.session.delete(rec)
        db.session.commit()
        self.assertEqual(self.due_ids(), [self.event.id], 'a game nobody records is checked up to its start')

    def test_it_waits_for_a_check_in_line_and_for_a_check_before_a_game_that_is_due(self):
        """The real yield, not a stand-in: what _wanted_before_auto_check() reads."""
        from app.database import CheckLineEntry
        with mock.patch.object(sched, 'tester_wanted_soon', return_value=False), \
             mock.patch.object(sched, '_app', self.t.app):
            self.assertFalse(sched._wanted_before_auto_check())
            db.session.add(CheckLineEntry(kind='game', event_id=999, request='{}'))
            db.session.commit()
            self.assertTrue(sched._wanted_before_auto_check())
            CheckLineEntry.query.delete()
            self.channel()
            self.event.guide_start = datetime.utcnow() + timedelta(minutes=60)
            db.session.commit()
            sports_times.set_default({'check_games': 'all'})
            self.assertTrue(sched._wanted_before_auto_check())
        with mock.patch.object(sched, 'tester_wanted_soon', return_value=True):
            self.assertTrue(sched._wanted_before_auto_check())

    def test_the_sweep_runs_them_only_once_every_check_before_a_game_is_done(self):
        refusal = channel_tester.GameCheckRefusal('busy', busy=True)
        with mock.patch('app.game_check.due_events', return_value=[self.event]), \
             mock.patch.object(channel_tester, 'start_game_check', return_value=refusal), \
             mock.patch.object(sched, 'tester_wanted_soon', return_value=False), \
             mock.patch.object(sched, '_auto_check_sweep') as auto, \
             mock.patch.object(sched, '_app', self.t.app):
            sched._game_check_sweep_work()
            auto.assert_not_called()
        with mock.patch('app.game_check.due_events', return_value=[]), \
             mock.patch.object(sched, 'tester_wanted_soon', return_value=False), \
             mock.patch.object(sched, '_auto_check_sweep') as auto, \
             mock.patch.object(sched, '_app', self.t.app):
            sched._game_check_sweep_work()
            auto.assert_called_once()

    def test_sports_schedules_names_a_league_whose_only_own_answer_is_one(self):
        from app.sports_view import default_times_card
        self.answer({'rule': 'all'})
        self.answer(gac.OFF, team=HOME)
        card = default_times_card([self.league], sports_times.Rules(), False)
        self.assertIn('PBL (an automatic health check, 1 team with its own automatic health check)',
                      card['overrides'])

    def test_deleting_a_profile_names_the_automatic_checks_that_fall_back(self):
        from app.database import HealthCheckProfile
        prof = HealthCheckProfile(name='Long')
        db.session.add(prof)
        db.session.commit()
        self.answer({'rule': 'all', 'profile': prof.id})
        self.answer({'rule': 'checks', 'count': 2, 'profile': prof.id}, team=HOME)
        page = self.t.client.get('/health-check-profiles').get_data(as_text=True)
        self.assertIn(f'"{prof.id}": ["PBL\\u0027s automatic health check", '
                      f'"Pretend Owls\\u0027s automatic health check"]', page)


class RouteTests(_Rig):

    def test_the_dialog_reads_the_answers_teams_and_the_pages_games(self):
        ch = self.channel()
        self.earlier_check(ch, for_game=True)
        self.answer({'rule': 'checks', 'count': 6, 'skip': 48})
        self.answer(gac.OFF, team=AWAY)
        r = self.t.client.get(f'/api/sports/leagues/{self.league.id}/auto-check?events={self.event.id}')
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual(data['league_answer']['rule'], 'checks')
        self.assertTrue(data['league_words'].startswith('Checks 6 channels of each game'))
        self.assertEqual([(t['id'], t['answer']) for t in data['teams']], [(AWAY, 'off')])
        self.assertEqual([t['id'] for t in data['pickable']], [HOME])
        game = data['games'][0]
        self.assertEqual((game['home'], game['away'], game['checked'], len(game['order'])), (HOME, AWAY, 1, 1))

    def test_save_validates_and_writes_one_answer(self):
        url = f'/api/sports/leagues/{self.league.id}/auto-check'
        r = self.t.client.put(url, json={'team': None, 'answer': {'rule': 'working', 'count': 2, 'max_checks': 1}})
        self.assertEqual(r.status_code, 400)
        r = self.t.client.put(url, json={'team': None, 'answer': {'rule': 'all', 'profile': 999}})
        self.assertEqual(r.status_code, 400)
        self.assertIn('no longer exists', r.get_json()['error'])
        r = self.t.client.put(url, json={'team': HOME, 'answer': 'off'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sports_times.Rules().of(self.league.tsdb_id).team_checks, {HOME: gac.OFF})
        r = self.t.client.put(url, json={'team': 'x', 'answer': None})
        self.assertEqual(r.status_code, 400)
        r = self.t.client.put(url, json={'team': 777, 'answer': {'rule': 'all'}})
        self.assertEqual(r.status_code, 400)
        self.assertIn('does not play in PBL', r.get_json()['error'])

    def test_the_league_page_draws_the_card_and_each_games_line(self):
        self.channel()
        self.answer({'rule': 'checks', 'count': 6})
        r = self.t.client.get(f'/sports/{self.league.id}')
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('id="sp-autocheck"', html)
        self.assertIn('Checks 6 channels of each game as your guide lists them', html)
        self.assertIn('Automatic health check: starts within 10 minutes, 1 channel to check.', html)
        self.assertIn('Where it stands', html)
        # Drawn twice: in the game's column for a desktop, under where it's on for a phone, beside
        # the check bar (dev/changelog/2091, mockup 104).
        line = 'Automatic health check: starts within 10 minutes, 1 channel to check.</div>'
        row = html[html.index('class="band-row ev-row'):]
        main, check = row[:row.index('class="row-check')], row[row.index('class="row-check'):row.index('class="row-acts"')]
        self.assertIn(f'<div class="row-note pc-desk">{line}', main)
        self.assertIn(f'<div class="row-note pc-only">{line}', check)

    def test_with_nothing_set_the_card_says_off_and_no_game_has_a_line(self):
        self.channel()
        html = self.t.client.get(f'/sports/{self.league.id}').get_data(as_text=True)
        self.assertIn("Off. Nothing checks a game&#39;s channels until the check before a game.", html)
        self.assertNotIn('Automatic health check:', html)
        self.assertNotIn('Where it stands', html)


if __name__ == '__main__':
    unittest.main()
