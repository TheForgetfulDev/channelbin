"""Use PPV, event and team channels (app/event_channels.py, dev/changelog/2372): the one switch on
the Sports page for whether a game may be taken from those channels.

What this file pins, with the switch off unless a test turns it on:

  - DefaultTests: off on a new install; an upgraded one has it written on once, and an answer
    already in config.yaml stands.
  - ChoiceTests: Record, a sports channel's listings, a recording's failover and a game's health
    check all leave the channels out, together, for a guide listing and for a channel's name alike.
  - KeptTests: a merged channel the person built, and a recording already scheduled, are left alone.
  - RuleTests: a rule for a league, its alert and its page.
  - WordsTests: every page that shows such a game says why it is not used, and where the switch is.
  - SwitchTests: the route and the SQL function behind it.

No network, no ffmpeg.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from app import (  # noqa: E402
    auto_rules, db, duplicate_streams, event_channels, game_auto_check, game_check, recorder, seat_moves, sports_feed,
    sports_match, sports_view)
from app.auto_rules_sports import GameIndex  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import AutoRule, REC_STATUS_SCHEDULED, SportsFollow  # noqa: E402
from app.migrations import _BF_EVENT_CHANNELS_ON, obligation_pending, register_obligation  # noqa: E402
from app.provider_channels import lead_rows  # noqa: E402
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.kept_off import keep_off  # noqa: E402
from tests import test_auto_rules_sports as rig  # noqa: E402

PPV = 'US| NFL PPV'
SWITCH = 'Use PPV, event and team channels'


class _Case(rig._EventCase):
    """A game 30 hours off, with an ordinary channel and a PPV one to list or name it."""

    def setUp(self):
        super().setUp()
        self.net = self.channel('Harbor Sports')
        self.ppv = self.channel('PFL | 01 - Gulls at Bears')
        self.ppv.category_name = PPV
        self.ppv.health_score = 100
        self.net.health_score = 60
        db.session.commit()
        self.g = self.game()

    def switch(self, on):
        event_channels.set_used_for_sports(on)

    def lists(self, *channels, start=None):
        self.listing(self.g, channels, 'PFL Football: Gulls at Bears', start or self.kickoff)

    def pick(self):
        return auto_rules.game_sources(self.g.id)


class DefaultTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)

    def _owe(self):
        register_obligation(_BF_EVENT_CHANNELS_ON)
        db.session.commit()

    def test_a_new_install_has_it_off(self):
        self.assertFalse(obligation_pending(_BF_EVENT_CHANNELS_ON), 'a new database owes nothing')
        self.assertFalse(event_channels.keep_on_at_upgrade())
        self.assertFalse(event_channels.used_for_sports())

    def test_an_upgraded_install_has_it_written_on_once(self):
        self._owe()
        self.assertTrue(event_channels.keep_on_at_upgrade())
        self.assertTrue(event_channels.used_for_sports())
        self.assertFalse(obligation_pending(_BF_EVENT_CHANNELS_ON))
        event_channels.set_used_for_sports(False)
        self.assertFalse(event_channels.keep_on_at_upgrade())
        self.assertFalse(event_channels.used_for_sports(), 'a later start does not turn it back on')

    def test_an_answer_already_given_stands(self):
        event_channels.set_used_for_sports(False)
        self._owe()
        self.assertFalse(event_channels.keep_on_at_upgrade())
        self.assertFalse(event_channels.used_for_sports())
        self.assertFalse(obligation_pending(_BF_EVENT_CHANNELS_ON))


class ChoiceTests(_Case):
    def test_record_takes_the_ordinary_channel_and_the_ppv_one_only_when_on(self):
        self.lists(self.net, self.ppv)
        self.assertEqual([s.channel_id for s in self.pick().sources], [self.net.id])
        self.switch(True)
        self.assertEqual([s.channel_id for s in self.pick().sources], [self.ppv.id, self.net.id])

    def test_a_game_only_they_list_has_nothing_to_record_and_says_which(self):
        self.lists(self.ppv)
        self.assertEqual((self.pick().pick.kind, self.pick().pick.why), (auto_rules.PICK_NONE, auto_rules.WHY_LEFT_OFF))
        self.switch(True)
        self.assertEqual(self.pick().pick.kind, auto_rules.PICK_LIVE)

    def test_a_game_only_their_names_give_has_nothing_to_record_either(self):
        self.named(self.g, self.ppv, start=self.kickoff)
        self.assertEqual((self.pick().pick.kind, self.pick().pick.why), (auto_rules.PICK_NONE, auto_rules.WHY_LEFT_OFF))
        self.switch(True)
        self.assertEqual(self.pick().pick.kind, auto_rules.PICK_EVENT)

    def test_a_channel_named_for_a_game_outside_those_categories_is_still_used(self):
        self.named(self.g, self.net, start=self.kickoff)
        self.assertEqual(self.pick().pick.kind, auto_rules.PICK_EVENT)

    def test_a_sports_channel_on_the_output_plays_only_the_ordinary_one(self):
        now = datetime.utcnow()
        start = (now - timedelta(minutes=30)).replace(microsecond=0)
        self.g.start_at = self.g.guide_start = start
        self.g.local_date = start.date()
        self.lists(self.net, self.ppv, start=start)
        served = sports_feed.OneGame(self.league, self.g.id)
        found = sports_feed.playing_now(served, now)
        self.assertEqual([c.id for c in found.channels], [self.net.id])
        self.switch(True)
        found = sports_feed.playing_now(served, now)
        self.assertEqual({c.id for c in found.channels}, {self.net.id, self.ppv.id})

    def test_a_sports_channel_with_only_theirs_says_the_switch_is_off(self):
        now = datetime.utcnow()
        self.g.start_at = (now - timedelta(minutes=30)).replace(microsecond=0)
        self.g.local_date = self.g.start_at.date()
        self.lists(self.ppv, start=self.g.start_at)
        found = sports_feed.playing_now(sports_feed.OneGame(self.league, self.g.id), now)
        self.assertEqual(found.channels, [])
        self.assertIn(f'switched off ({SWITCH}', found.why_none)

    def test_a_recording_never_moves_to_one(self):
        self.lists(self.net, self.ppv)
        ids = [c.id for c in recorder.event_failover_channels(self.g).channels]
        self.assertEqual(ids, [self.net.id])
        self.switch(True)
        self.assertEqual({c.id for c in recorder.event_failover_channels(self.g).channels}, {self.net.id, self.ppv.id})

    def _full_account(self):
        """The game's rule recording on `net`, whose account is full, and the PPV channel on another
        account listing the same program."""
        other = seed.make_channel(seed.make_account('Second'), stream_id=900, name='PPV 2', category_name=PPV)
        db.session.commit()
        self.lists(self.net, other)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        return self.recordings(rid)[0], other

    def test_a_game_starting_on_a_full_account_never_moves_to_one(self):
        rec, other = self._full_account()
        self.assertEqual(rec.channel_id, self.net.id)

        def candidates(rec):
            return [c.id for c, _tier in seat_moves.start_candidates(rec, self.acc.id, load_config())]
        self.assertEqual(candidates(rec), [])
        self.switch(True)
        self.assertEqual(candidates(rec), [other.id])

    def test_a_recording_of_no_game_still_may(self):
        other = seed.make_channel(seed.make_account('Second'), stream_id=900, name='PPV 2', category_name=PPV)
        for ch in (self.net, other):
            seed.make_epg_entry(ch, title='A Cooking Show', start_time=self.kickoff, duration_minutes=60)
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, channel_id=self.net.id, start_time=self.kickoff,
                                  stop_time=self.kickoff + timedelta(hours=1), program_start_time=self.kickoff,
                                  program_stop_time=self.kickoff + timedelta(hours=1), program_title='A Cooking Show')
        db.session.commit()
        self.assertEqual([c.id for c, _t in seat_moves.start_candidates(rec, self.acc.id, load_config())], [other.id])

    def test_a_health_check_of_the_game_never_reaches_one(self):
        self.lists(self.net, self.ppv)
        reach = lambda: game_check.check_reach(self.g, load_config(), datetime.utcnow())  # noqa: E731
        self.assertEqual(reach()['channels'], 1)
        self.switch(True)
        self.assertEqual(reach()['channels'], 2)

    def test_the_counts_and_channel_lists_agree_with_what_is_used(self):
        self.lists(self.net, self.ppv)
        self.named(self.g, self.ppv)
        ids = [self.g.id]

        def seen():
            from zoneinfo import ZoneInfo
            return (sports_match.game_counts(ids)[self.g.id]['channels'],
                    sports_match.name_counts(ids).get(self.g.id, {}).get('channels', 0),
                    len(sports_match.carrying_channel_ids(self.g.id)), len(sports_match.carrying_ends(self.g.id)),
                    len(sports_match.listing_windows(ids, datetime.utcnow())[self.g.id]),
                    len(sports_match.name_rows(self.g.id)),
                    sports_match.listing_sections(self.g.id, ZoneInfo('UTC'), False)['every'],
                    len(sports_view._listings_ahead(ids, datetime.utcnow())[self.g.id]),
                    sports_match.provider_counts(ids)[0]['channels'], sports_match.left_off_counts(ids).get(self.g.id, 0))
        self.assertEqual(seen(), (1, 0, 1, 1, 1, 0, 1, 1, 1, 1))
        self.switch(True)
        self.assertEqual(seen(), (2, 1, 2, 2, 2, 1, 2, 2, 2, 0))

    def test_a_game_that_started_reads_its_channels_at_the_start_the_same_way(self):
        start = (datetime.utcnow() - timedelta(hours=5)).replace(microsecond=0)
        self.g.start_at = self.g.guide_start = start
        self.lists(self.net, self.ppv, start=start)
        self.assertEqual(sports_match.carried_at_start([self.g.id]), {self.g.id: {self.net.id}})


class KeptTests(_Case):
    def test_a_merged_channel_holding_one_is_still_used(self):
        self.lists(self.ppv)
        group = seed.make_group('My PFL', members=[self.ppv])
        db.session.commit()
        self.assertEqual([s.group_id for s in self.pick().sources], [group.id])
        self.assertEqual(sports_match.game_counts([self.g.id])[self.g.id]['channels'], 1)
        self.assertEqual(sports_match.left_off_counts([self.g.id]), {})

    def test_a_merged_channel_with_recording_off_does_not_bring_it_in(self):
        self.lists(self.ppv)
        seed.make_group('My PFL', members=[self.ppv], recording=False)
        db.session.commit()
        self.assertEqual(self.pick().pick.why, auto_rules.WHY_LEFT_OFF)

    def test_turning_it_off_leaves_a_rules_scheduled_recording_and_makes_no_second_one(self):
        self.switch(True)
        self.lists(self.net, self.ppv)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        before = [(r.id, r.channel_id, r.status) for r in self.recordings(rid)]
        self.assertEqual([b[1:] for b in before], [(self.ppv.id, REC_STATUS_SCHEDULED)])
        self.switch(False)
        out = self.evaluate(rid)
        self.assertEqual([(r.id, r.channel_id, r.status) for r in self.recordings(rid)], before)
        self.assertEqual((out.get('already_scheduled'), out.get('scheduled')), (1, 0), out)

    def test_a_pick_only_such_a_channel_lists_is_still_counted_as_scheduled(self):
        self.switch(True)
        self.lists(self.ppv)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        self.switch(False)
        out = self.evaluate(rid)
        self.assertEqual((out['already_scheduled'], out['scheduled'], len(self.recordings(rid))), (1, 0, 1))

    def test_a_recording_made_from_a_name_is_not_said_to_have_lost_it(self):
        self.switch(True)
        self.named(self.g, self.ppv, start=self.kickoff)
        rid = self.event_rule()
        self.evaluate(rid)
        self.assertEqual(len(self.recordings(rid)), 1)
        self.switch(False)
        self.evaluate(rid)
        self.assertEqual(len(self.recordings(rid)), 1)
        self.assertIsNone(db.session.get(AutoRule, rid).last_problems)

    def test_nor_is_one_made_on_another_accounts_copy(self):
        """A "this copy only" answer keeps the lead row off the game, so the recording sits on
        another account's row of the stream, which the switch's list holds by stream."""
        self.switch(True)
        twin = seed.make_channel(seed.make_account('Second'), stream_id=901, name='PFL slot 1', category_name=PPV)
        twin.stream_url = twin.raw_stream_url = self.ppv.stream_url
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        self.assertEqual(rig._pc_of(twin), rig._pc_of(self.ppv))
        lead = lead_rows([rig._pc_of(self.ppv)])[rig._pc_of(self.ppv)]
        other = twin if lead.id == self.ppv.id else self.ppv
        self.named(self.g, self.ppv, start=self.kickoff)
        keep_off(self.g, lead)
        rid = self.event_rule()
        self.evaluate(rid)
        self.assertEqual([r.channel_id for r in self.recordings(rid)], [other.id])
        self.switch(False)
        self.evaluate(rid)
        self.assertIsNone(db.session.get(AutoRule, rid).last_problems)

    def test_a_scheduled_recording_still_follows_its_program_when_the_guide_moves_it(self):
        self.switch(True)
        self.listing(self.g, [self.ppv], 'PFL Football', self.kickoff, sub='Gulls at Bears')
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        self.switch(False)
        from app.database import EPGEntry, SportsMatch
        moved = self.kickoff + timedelta(hours=1)
        for row in EPGEntry.query.all():
            row.start_time, row.stop_time = moved, row.stop_time + timedelta(hours=1)
        for m in SportsMatch.query.all():
            m.program_start_time, m.program_stop_time = moved, m.program_stop_time + timedelta(hours=1)
        db.session.commit()
        self.evaluate(rid)
        self.assertEqual([(r.channel_id, r.program_start_time) for r in self.recordings(rid)], [(self.ppv.id, moved)])

    def test_a_rule_naming_no_league_records_what_its_search_finds(self):
        self.lists(self.ppv)
        rid = self.rule()
        self.evaluate(rid)
        self.assertEqual([r.channel_id for r in self.recordings(rid)], [self.ppv.id])


class OneSpellingTests(_Case):
    """Every reader asks one question about one stream (sports_match.left_off_streams(),
    dev/docs/BUGS.md, "Record offered a merged channel for a game")."""

    def test_a_member_with_recording_off_does_not_bring_its_merged_channel_in(self):
        """The merged channel records from another member, which does not list the game."""
        self.lists(self.ppv)
        group = seed.make_group('My PFL', members=[self.ppv, self.net])
        for m in group.memberships:
            m.recording_enabled = m.channel_id == self.net.id
        db.session.commit()
        self.assertEqual(sports_match.game_counts([self.g.id]).get(self.g.id, {}).get('channels', 0), 0)
        self.assertEqual(self.pick().pick.why, auto_rules.WHY_LEFT_OFF)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        self.assertEqual(self.recordings(rid), [])

    def test_a_start_on_a_full_account_may_move_to_one_a_merged_channel_records(self):
        """As the same recording's failover may."""
        other = seed.make_channel(seed.make_account('Second'), stream_id=900, name='PPV 2', category_name=PPV)
        db.session.commit()
        self.lists(self.net, other)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        rec = self.recordings(rid)[0]
        self.assertEqual(rec.channel_id, self.net.id)
        seed.make_group('My PFL', members=[other])
        db.session.commit()
        self.assertIn(other.id, {c.id for c in recorder.event_failover_channels(self.g).channels})
        self.assertEqual([c.id for c, _t in seat_moves.start_candidates(rec, self.acc.id, load_config())], [other.id])

    def test_a_new_match_that_is_left_out_does_not_make_the_games_check_due_again(self):
        self.lists(self.net)
        newest = lambda: game_auto_check.newest_matches([self.g.id]).get(self.g.id)  # noqa: E731
        sports_match.SportsMatch.query.update({'first_seen': datetime.utcnow() - timedelta(days=2)})
        db.session.commit()
        before = newest()
        self.assertIsNotNone(before)
        self.lists(self.ppv)
        self.assertEqual(newest(), before)
        self.switch(True)
        self.assertGreater(newest(), before)


class RuleTests(_Case):
    def test_a_rule_for_a_league_takes_the_ordinary_channel(self):
        self.lists(self.net, self.ppv)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        self.assertEqual([r.channel_id for r in self.recordings(rid)], [self.net.id])

    def test_a_rule_records_nothing_only_they_carry_until_it_is_on(self):
        self.lists(self.ppv)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        self.assertEqual(self.recordings(rid), [])
        self.switch(True)
        self.evaluate(rid)
        self.assertEqual([r.channel_id for r in self.recordings(rid)], [self.ppv.id])

    def test_a_rule_recording_from_names_leaves_them_out_too(self):
        self.named(self.g, self.ppv, start=self.kickoff)
        rid = self.event_rule()
        self.evaluate(rid)
        self.assertEqual(self.recordings(rid), [])

    def test_its_alert_and_its_page_name_the_switch(self):
        self.g.start_at = self.kickoff = rig._at(3)
        self.g.local_date = self.g.start_at.date()
        self.lists(self.ppv)
        rid = self.rule(sports_league_id=self.league.id)
        self.evaluate(rid)
        from app.alerts import AUTO_RULE_GAME_UNLISTED
        from app.database import Alert
        alert = Alert.query.filter_by(alert_type=AUTO_RULE_GAME_UNLISTED, dismissed_at=None).one()
        self.assertIn(f'using those channels is switched off ({SWITCH}', alert.body)
        from app import auto_rules_view
        with self.t.app.test_request_context():
            row = auto_rules_view.page_context(rid)['sports']['rows'][0]
        self.assertEqual(row['rule']['badge'][1], 'Nothing to record')
        self.assertIn('switched off', row['where']['sub'])
        self.assertEqual(row['rule']['subs'], ['No channel this rule may use has it.'])
        self.assertIn('because using them is switched off', self.t.client.get(f'/rules/{rid}').get_data(as_text=True))


    def test_a_rule_that_never_records_from_names_blames_its_own_setting(self):
        """Turning the switch on would not bring this game back, so it is not the reason given."""
        self.g.start_at = rig._at(3)
        self.g.local_date = self.g.start_at.date()
        self.named(self.g, self.ppv, start=self.g.start_at)
        rid = self.event_rule(sports_event_channels=False)
        self.evaluate(rid)
        from app import auto_rules_view
        from app.alerts import AUTO_RULE_GAME_UNLISTED
        from app.database import Alert
        body = Alert.query.filter_by(alert_type=AUTO_RULE_GAME_UNLISTED, dismissed_at=None).one().body
        self.assertIn('this rule does not record from the event channel', body)
        self.assertNotIn(SWITCH, body)
        with self.t.app.test_request_context():
            row = auto_rules_view.page_context(rid)['sports']['rows'][0]
        self.assertIn('does not record from event channels', row['rule']['subs'][0])


class WordsTests(_Case):
    def setUp(self):
        super().setUp()
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        db.session.commit()

    def test_the_games_row_its_record_and_its_dialogs_say_why(self):
        self.lists(self.ppv)
        page = self.t.client.get(f'/sports/{self.league.id}').get_data(as_text=True)
        self.assertIn('On 1 PPV, event or team channel<', page)
        self.assertIn('Not used: these channels are switched off under Settings on the Sports page.', page)
        self.assertIn('1 only on PPV, event or team channels, switched off', page)
        self.assertIn(f'1 PPV, event or team channel carries this game, but using those channels is switched off ({SWITCH}', page)
        record = self.t.client.get(f'/api/sports/events/{self.g.id}/record')
        self.assertEqual(record.status_code, 409)
        self.assertIn(f'switched off ({SWITCH}', record.get_json()['error'])
        listings = self.t.client.get(f'/api/sports/events/{self.g.id}/listings').get_json()
        self.assertTrue(listings['left_off'].startswith('Not counted here: 1 PPV'), listings['left_off'])
        self.assertIn(f'switched off ({SWITCH}', game_check.check_reach(self.g, load_config(), datetime.utcnow())['why'])

    def test_a_game_that_is_over_still_says_its_channels_were_left_out(self):
        start = (datetime.utcnow() - timedelta(hours=6)).replace(microsecond=0)
        self.g.start_at = self.g.guide_start = start
        self.g.local_date = start.date()
        self.lists(self.ppv, start=start)
        self.assertIn('switched off', game_check.check_reach(self.g, load_config(), datetime.utcnow())['why'])

    def test_a_game_found_elsewhere_too_reads_as_it_always_has(self):
        self.lists(self.net, self.ppv)
        page = self.t.client.get(f'/sports/{self.league.id}').get_data(as_text=True)
        self.assertIn('Live on 1 channel<', page)
        self.assertNotIn('Not used:', page)

    def test_one_game_with_only_a_name_does_not_hide_anothers_reason(self):
        """The page reads the names' games once when any game needs them; a game only the switch
        leaves out still gives its own reason then."""
        self.lists(self.ppv)
        other = self.game(start=self.kickoff + timedelta(hours=1), home=rig.OTTERS, tsdb_id=7002)
        self.named(other, self.net, start=other.start_at)
        page = self.t.client.get(f'/sports/{self.league.id}').get_data(as_text=True)
        self.assertIn('carries this game, but using those channels is switched off', page)

    def test_on_nothing_is_said_and_nothing_extra_is_read(self):
        self.switch(True)
        self.lists(self.ppv)
        with patch.object(sports_match, 'left_off') as asked:
            page = self.t.client.get(f'/sports/{self.league.id}').get_data(as_text=True)
        asked.assert_not_called()
        self.assertNotIn('Not used:', page)
        self.assertIn('Live on 1 channel<', page)


class SwitchTests(_Case):
    def test_the_settings_tab_shows_it_and_the_route_saves_it(self):
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        db.session.commit()

        def drawn():
            page = self.t.client.get('/sports?tab=settings').get_data(as_text=True)
            at = page.index('data-act="event-channels"')
            return ' checked' in page[at:page.index('>', at)]
        self.assertFalse(drawn())
        with patch('app.auto_rules.queue_evaluation') as queued, \
                patch('app.game_auto_check.forget_looks') as looked:
            self.rule(sports_league_id=self.league.id)
            queued.reset_mock()
            r = self.t.client.put('/api/sports/event-channels', json={'enabled': True})
        self.assertEqual((r.status_code, r.get_json()), (200, {'success': True, 'enabled': True}))
        queued.assert_called_once()
        looked.assert_called_once()  # so a game's automatic check reaches the channels it brings back
        self.assertTrue(event_channels.used_for_sports())
        self.assertTrue(drawn())

    def test_the_route_takes_only_true_or_false(self):
        for body in ({}, {'enabled': 'yes'}, {'enabled': 1}, {'enabled': None}, [1]):
            with self.subTest(body=body):
                self.assertEqual(self.t.client.put('/api/sports/event-channels', json=body).status_code, 400)
        self.assertFalse(event_channels.used_for_sports())

    def test_the_question_in_sql_is_the_one_in_python(self):
        for name in (PPV, 'ESPN+ Sports', 'NBA LEAGUE PASS', 'US| NFL TEAMS', 'US| ABC NETWORK', '', None):
            with self.subTest(name=name):
                got = db.session.execute(text('SELECT is_event_category(:n)'), {'n': name}).scalar()
                self.assertEqual(bool(got), event_channels.is_event_category(name))

    def test_a_connection_opened_before_the_functions_were_registered_has_them(self):
        from sqlalchemy import create_engine
        from app.db_utils import configure_sqlite_pragmas
        engine = create_engine('sqlite:///' + self.t.db_path)
        self.addCleanup(engine.dispose)
        with engine.connect() as conn:
            conn.execute(text('SELECT 1'))
        configure_sqlite_pragmas(engine)
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT is_event_category('PPV')")).scalar(), 1)

    def test_the_index_keeps_a_listings_game_while_leaving_its_channel_out(self):
        self.lists(self.ppv)
        games = GameIndex.load([self.league.id], datetime.utcnow())
        self.assertEqual((games.listed, games.left_off), (set(), {self.g.id}))
        self.assertTrue(games.by_listing)


if __name__ == '__main__':
    unittest.main()
