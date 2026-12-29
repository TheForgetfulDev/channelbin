"""A channel named for a team and no game, matched to that team's games as one that may have them
(app/sports_match.py::_match_team_channels, dev/changelog/2450).

What this file pins:

  - WhichChannelsTests: which names count, and which games of the team they match.
  - GuideTests: a channel with a guide of its own is read by its guide alone.
  - StationTests: a local station counts only when its network's other channels list the game.
  - KeepingTests: a second run, a removed match, a channel that stops being one, a merge.
  - ReadersTests: the page's cell, the dialog's rows, and everything that must not read the kind.
  - CheckTests: a check outside the team's game does not count, and a station's always does.
  - OnCheckTests: a game only they may have is promised no check while it is on.

Made-up leagues and teams; a throwaway temp SQLite database.
  python3 -m unittest tests.test_sports_team_channels
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.exc import IntegrityError  # noqa: E402

from app import (  # noqa: E402
    auto_rules, auto_rules_view, db, event_channels, game_auto_check, game_check, game_quality, sports_match,
    sports_view)
from app.auto_rules_sports import GameIndex  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    Channel, SPORTS_AIRING_UNKNOWN, SPORTS_MATCH_KIND_GUIDE, SPORTS_MATCH_KIND_TEAM_CHANNEL, SPORTS_MATCH_WEAK,
    SportsEvent, SportsMatch, TEST_NOT_COUNTED_OUTSIDE_GAME)
from tests.support.seed import (  # noqa: E402
    make_account, make_channel, make_channel_test, make_epg_entry, make_group, one_stream, stream_of)
from tests.test_event_channel_game_on_check import _Rig as _OnCheckRig  # noqa: E402
from tests.test_event_channel_game_time import _Case as _CheckCase  # noqa: E402
from tests.test_sports_name_match import FACEOFF, NOW, NameCase  # noqa: E402

TEAMS = 'US| PHL Teams'


class _Case(NameCase):
    def setUp(self):
        super().setUp()
        event_channels.set_used_for_sports(True)
        self.tie(self.hockey, TEAMS)

    def team(self, name='PHL | LIGHTNING', category=TEAMS):
        return self.channel(name, category=category)

    def found(self, event, **kw):
        return SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_TEAM_CHANNEL, **kw).all()

    def names(self, event):
        return sorted(m.program_title for m in self.found(event, gone_since=None))

    def lists(self, *channels, start=FACEOFF, title='Pretend Hockey League: Ironvale Blackhawks at Harborview Lightning'):
        for ch in channels:
            make_epg_entry(ch, title=title, start_time=start, duration_minutes=180)
        db.session.commit()


class WhichChannelsTests(_Case):
    def test_a_team_channel_matches_each_of_its_teams_games_weakly(self):
        home, away = self.game(11, 12), self.game(13, 11, start=FACEOFF + timedelta(days=2))
        other = self.game(13, 12, start=FACEOFF + timedelta(days=3))
        ch = self.team()
        note = self.run_match()
        for event in (home, away):
            (m,) = self.found(event)
            self.assertEqual((m.channel_id, m.strength, m.airing), (ch.id, SPORTS_MATCH_WEAK, SPORTS_AIRING_UNKNOWN))
            self.assertIsNone(m.program_start_time)
            self.assertEqual(m.reason, 'Named for the Harborview Lightning. It has no guide listings, so it may not '
                                       'have this one.')
            self.assertEqual(self.named(event), [])
        self.assertEqual(self.found(other), [])
        self.assertIn('1 team channel with no guide listings may have its team\'s games.', note)

    def test_a_channel_named_for_two_teams_matches_both_teams_games_once_each(self):
        one, two, both = (self.game(11, 14), self.game(12, 13), self.game(12, 11, start=FACEOFF + timedelta(days=2)))
        self.team('PHL TEAMS| LIGHTNING BLACKHAWKS')
        self.run_match()
        self.assertEqual([len(self.found(e)) for e in (one, two, both)], [1, 1, 1])

    def test_a_name_that_says_more_or_less_than_a_team_is_not_one(self):
        event = self.game(11, 12)
        for name in ('PHL | HARBORVIEW', 'PHL | LIGHTNING 7:30pm', 'PHL | LIGHTNING 7pm', 'PHL | LIGHTNING @ OWLS',
                     'PHL | LIGHTNING vs COMETS', 'PHL | LIGHTNING at OWLS', 'PHL | LIGHTNING Nov 20 7:00 PM ET',
                     'PHL | LIGHTNING 2099-11-20', 'PHL | 05 -', 'PHL | Lightning Replay'):
            self.team(name)
        self.run_match()
        self.assertEqual(self.names(event), [])

    def test_only_a_category_tied_to_the_league_and_not_a_replays_one(self):
        event = self.game(11, 12)
        self.tie(self.hockey, 'US| PHL REPLAYS', replay=True)
        self.team('PHL | LIGHTNING', category='US| SOMETHING ELSE')
        self.team('PHL | LIGHTNING', category='US| PHL REPLAYS')
        self.run_match()
        self.assertEqual(self.names(event), [])

    def test_a_channel_naming_the_game_is_an_event_channel_and_not_also_a_team_one(self):
        event = self.game(11, 12)
        self.team('PHL 01: Blackhawks @ Lightning')
        self.run_match()
        self.assertEqual((len(self.named(event)), self.names(event)), (1, []))

    def test_a_stream_another_account_names_for_the_game_is_not_found_twice(self):
        event = self.game(11, 12)
        own, other = self.team(), make_channel(make_account(name='Second'), name='PHL 01: Blackhawks @ Lightning',
                                               category_name=TEAMS)
        one_stream(own, other)
        db.session.commit()
        self.run_match()
        self.assertEqual((len(self.named(event)), self.names(event)), (1, []))

    def test_a_game_that_is_on_and_not_one_that_is_over(self):
        on, over = self.game(11, 12, start=NOW - timedelta(hours=3)), self.game(13, 11, start=NOW - timedelta(hours=5))
        self.team()
        self.run_match()
        self.assertEqual((len(self.names(on)), self.names(over)), (1, []))
        self.run_match(NOW + timedelta(hours=1, minutes=5))
        self.assertEqual(self.names(on), [])


class GuideTests(_Case):
    def test_a_channel_with_listings_is_read_by_them_alone(self):
        event = self.game(11, 12)
        self.lists(self.team('PHL | LIGHTNING'), title='No Game Today', start=NOW + timedelta(hours=2))
        self.lists(self.team('US PHL LIGHTNING'))
        self.run_match()
        self.assertEqual(self.names(event), [])
        self.assertEqual(SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE).count(), 1)

    def test_listings_that_only_repeat_the_name_or_are_over_are_no_guide(self):
        event = self.game(11, 12)
        self.lists(self.team('PHL | LIGHTNING'), title='PHL | LIGHTNING')
        self.lists(self.team('US PHL LIGHTNING'), title='Morning News', start=NOW - timedelta(hours=8))
        self.run_match()
        self.assertEqual(self.names(event), ['PHL | LIGHTNING', 'US PHL LIGHTNING'])

    def test_a_listing_repeating_another_accounts_name_for_the_stream_is_no_guide(self):
        event = self.game(11, 12)
        own, other = self.team(), make_channel(make_account(name='Second'), name='US: PHL LIGHTNING', category_name=TEAMS)
        one_stream(own, other)
        self.lists(own, title='PHL | LIGHTNING')
        self.run_match()
        self.assertEqual(len(self.names(event)), 1)
        self.lists(own, title='US: PHL LIGHTNING', start=FACEOFF + timedelta(hours=4))
        self.run_match(NOW + timedelta(minutes=5))
        self.assertEqual(len(self.names(event)), 1)


class StationTests(_Case):
    def networks(self, n, network='CBS'):
        self.lists(*[self.channel(f'US: {network} {i} HARBOR', category='US| LOCALS') for i in range(n)])

    def test_a_station_counts_once_two_of_its_networks_channels_list_the_game(self):
        event = self.game(11, 12)
        self.team('PHL TEAMS| CBS LIGHTNING HARBORVIEW')
        self.networks(1)
        self.networks(3, 'FOX')
        self.run_match()
        self.assertEqual(self.names(event), [])
        self.networks(1)
        self.run_match()
        (m,) = self.found(event)
        self.assertEqual(m.reason, 'A local CBS station named for the Harborview Lightning. It has no guide listings, '
                                   'but 2 other CBS channels list this one.')

    def test_a_replay_on_the_network_does_not_count(self):
        event = self.game(11, 12)
        self.team('PHL TEAMS| CBS LIGHTNING HARBORVIEW')
        self.lists(*[self.channel(f'US: FOX {i}', category='US| LOCALS') for i in range(3)])
        self.lists(*[self.channel(f'US: CBS {i}', category='US| LOCALS') for i in range(3)],
                   start=FACEOFF + timedelta(hours=9))
        self.run_match()
        self.assertEqual(self.names(event), [])

    def test_which_names_are_a_station(self):
        for name, network in (('NFL TEAMS| CBS BEARS CHICAGO IL', 'CBS'), ('US: Fox 4 Dallas', 'FOX'),
                              ('ABC 7', 'ABC'), ('US| NBC (WMAQ)', 'NBC'),
                              ('CBS Sports Network', None), ('US: FOX SPORTS 1', None), ('Fox News', None),
                              ('NBC Sports Chicago', None), ('Foxes TV', None), ('NHL | OWLS', None), (None, None)):
            self.assertEqual(event_channels.station_network(name), network, name)


class KeepingTests(_Case):
    def test_a_second_run_changes_nothing_and_a_removed_match_stays_removed(self):
        event = self.game(11, 12)
        self.team()
        self.run_match()
        (m,) = self.found(event)
        first = m.id
        m.rejected_at = NOW
        db.session.commit()
        self.run_match(NOW + timedelta(hours=1))
        (m,) = self.found(event)
        self.assertEqual((m.id, m.rejected_at), (first, NOW))

    def test_a_channel_that_gets_a_guide_drops_off(self):
        event = self.game(11, 12)
        ch = self.team()
        self.run_match()
        self.assertEqual(len(self.names(event)), 1)
        self.lists(ch, title='No Game Today')
        self.run_match(NOW + timedelta(hours=1))
        self.assertEqual(self.names(event), [])
        self.assertIsNotNone(self.found(event)[0].gone_since)

    def test_a_channel_renamed_to_the_game_moves_to_the_event_channels(self):
        event = self.game(11, 12)
        ch = self.team()
        self.run_match()
        self.rename(ch, 'PHL 01: Blackhawks @ Lightning')
        self.run_match(NOW + timedelta(hours=1))
        self.assertEqual((self.names(event), len(self.named(event, gone_since=None))), ([], 1))

    def test_one_match_a_game_and_channel(self):
        event = self.game(11, 12)
        self.team()
        self.run_match()
        (m,) = self.found(event)
        db.session.add(SportsMatch(
            event_id=event.id, provider_channel_id=m.provider_channel_id, kind=SPORTS_MATCH_KIND_TEAM_CHANNEL,
            title_key='x', episode_key='', program_title='x', strength='weak', airing='unknown', reason='x'))
        with self.assertRaises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_a_merge_can_tell_two_of_them_apart(self):
        event = self.game(11, 12)
        self.team()
        self.run_match()
        self.assertEqual(sports_match._match_key(self.found(event)[0]), (SPORTS_MATCH_KIND_TEAM_CHANNEL, event.id))


class ReadersTests(_Case):
    def setUp(self):
        super().setUp()
        self.event = self.game(11, 12)
        self.ch = self.team()
        self.run_match()
        (self.m,) = self.found(self.event)

    def cell(self, guide_end=FACEOFF + timedelta(days=2)):
        ids = [self.event.id]
        return sports_view._guide_cell(self.event, sports_match.game_counts(ids, NOW).get(self.event.id),
                                       sports_match.name_counts(ids).get(self.event.id), NOW, guide_end, NOW, None)

    def test_the_cell_never_says_it_is_on(self):
        cell = self.cell()
        self.assertEqual((cell['state'], cell['text'], cell['open'], cell['sub']),
                         ('teams', 'Only team channels', True, '1 channel named for a team that may have it'))
        self.assertIn("Your guide's listings don't reach it yet", self.cell(NOW)['sub'])
        self.m.rejected_at = NOW
        db.session.commit()
        cell = self.cell()
        self.assertEqual((cell['state'], cell['text'], cell['open']), ('teams_wrong', 'On 0 channels', True))

    def test_an_event_channel_or_a_listing_leads_and_does_not_count_them(self):
        self.channel('PHL 01: Blackhawks @ Lightning', category=TEAMS)
        self.run_match(NOW + timedelta(hours=1))
        self.assertEqual((self.cell()['state'], self.cell()['text']), ('names', 'Live on 1 event channel'))
        self.lists(self.channel('Harbor Sports', category='US| SPORTS'))
        self.run_match(NOW + timedelta(hours=2))
        cell = self.cell()
        self.assertEqual((cell['state'], cell['also']), ('found', 'Also named by 1 event channel'))

    def test_removed_event_channels_or_listings_do_not_hide_them(self):
        self.channel('PHL 01: Blackhawks @ Lightning', category=TEAMS)
        self.run_match(NOW + timedelta(hours=1))
        self.named(self.event)[0].rejected_at = NOW
        db.session.commit()
        cell = self.cell()
        self.assertEqual((cell['state'], cell['names_only']), ('teams', False))
        self.lists(self.channel('Harbor Sports', category='US| SPORTS'))
        self.run_match(NOW + timedelta(hours=2))
        SportsMatch.query.filter_by(kind=SPORTS_MATCH_KIND_GUIDE).update({'rejected_at': NOW})
        db.session.commit()
        cell = self.cell()
        self.assertEqual((cell['state'], cell['also']), ('all_wrong', '1 team channel may have it'))

    def test_a_game_that_is_over_does_not_offer_them(self):
        self.event.start_at = NOW - timedelta(hours=5)
        db.session.commit()
        self.assertEqual(self.cell()['state'], 'missing')

    def test_the_rule_page_has_words_for_both_states(self):
        for state, words in (('teams', 'a rule never records from those'),
                             ('teams_wrong', 'The guide does not list it yet')):
            out = auto_rules_view._rule_cell(
                SimpleNamespace(id=self.event.id, start=FACEOFF), [], SimpleNamespace(held={}, left_off=set()),
                {'state': state, 'text': ''}, [], '/search', SimpleNamespace(event_channels=True), 1, NOW)
            self.assertEqual(out['badge'][1], 'Waiting')
            self.assertIn(words, out['subs'][0])

    def test_the_dialog_s_rows_say_which_are_team_channels(self):
        self.channel('PHL 01: Blackhawks @ Lightning', category=TEAMS)
        self.run_match(NOW + timedelta(hours=1))
        rows = {r['name']: r for r in sports_match.name_rows(self.event.id)}
        self.assertEqual({n: r['team'] for n, r in rows.items()},
                         {'PHL | LIGHTNING': True, 'PHL 01: Blackhawks @ Lightning': False})
        self.assertIn('may not have this one', rows['PHL | LIGHTNING']['why'])

    def test_nothing_records_plays_or_checks_a_game_from_one(self):
        ids = [self.event.id]
        self.assertEqual(sports_match.carrying_channel_ids(self.event.id, NOW), set())
        self.assertEqual(auto_rules.game_sources(self.event.id).pick.kind, auto_rules.PICK_NONE)
        self.assertEqual(game_auto_check.newest_matches(ids), {})
        games = GameIndex.load([self.hockey.id], NOW)
        self.assertEqual((games.listed, games.by_listing), (set(), {}))

    def test_a_channel_s_format_is_not_the_league_s(self):
        make_channel_test(self.ch, status='COMPLETED', all_null=False, resolution='1280x720', fps=60.0)
        db.session.commit()
        self.assertEqual(game_quality.measured_formats([self.hockey.id], NOW), [])

    def test_the_switch_for_event_and_team_channels_leaves_it_out(self):
        event_channels.set_used_for_sports(False)
        self.assertEqual(sports_match.name_counts([self.event.id]), {})
        self.assertEqual(sports_match.name_rows(self.event.id), [])
        # In a merged channel too, which keeps a listing's channel in but not one read by its name.
        make_group('My PHL', members=[self.ch])
        db.session.commit()
        self.assertEqual(sports_match.name_counts([self.event.id]), {})


class CheckTests(_CheckCase):
    def only(self, name):
        SportsMatch.query.delete()
        start = db.session.get(SportsEvent, self.game).start_at
        db.session.add(SportsMatch(
            event_id=self.game, provider_channel_id=stream_of(self.a), kind=SPORTS_MATCH_KIND_TEAM_CHANNEL,
            title_key=name.lower(), episode_key='', program_title=name, strength='weak', airing='unknown',
            reason='test'))
        db.session.get(Channel, self.a.id).name = name
        db.session.commit()
        return start

    def test_a_check_outside_the_teams_game_does_not_count(self):
        self.only('NHL | GULLS')
        ct = self.observe(self.a, stderr='Server returned 404 Not Found')
        self.assertEqual((ct.not_counted, ct.not_counted_event_id), (TEST_NOT_COUNTED_OUTSIDE_GAME, self.game))

    def test_a_local_station_s_check_counts_at_any_hour(self):
        self.only('NHL TEAMS| CBS GULLS HARBORVIEW')
        ct = self.observe(self.a, stderr='Server returned 404 Not Found')
        self.assertIsNone(ct.not_counted)


class OnCheckTests(_OnCheckRig):
    check_games = 'all'

    def test_no_check_during_the_game_is_promised_for_one(self):
        ahead = lambda: game_check.on_checks_ahead([self.event], load_config(), datetime.utcnow())  # noqa: E731
        self.assertEqual(list(ahead()), [self.event.id])
        SportsMatch.query.filter(SportsMatch.provider_channel_id.in_([stream_of(self.ppv), stream_of(self.ppv2)])).update(
            {'kind': SPORTS_MATCH_KIND_TEAM_CHANNEL})
        db.session.commit()
        self.assertEqual(ahead(), {})


if __name__ == '__main__':
    unittest.main()
