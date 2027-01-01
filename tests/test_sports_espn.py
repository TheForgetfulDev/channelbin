"""ESPN's copy of a followed league's games, beside TheSportsDB's (app/sports_espn.py), per
dev/docs/DESIGN-sports-data.md 19 and dev/changelog/2066.

The client runs over real HTTP against tests/support/fake_espn.py (ESPN's shapes, made-up data) and
tests/support/fake_sportsdb.py. Throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sports_espn
"""
import html
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.fake_espn import SCORE_WORDS, FakeEspn, matchup, network, race_weekend, team  # noqa: E402
from tests.support.fake_sportsdb import FIELD_LEAGUE_ID, LEAGUE_ID, FakeSportsDB, game  # noqa: E402

from app import db  # noqa: E402
from app import sports_data, sports_espn  # noqa: E402
from app.database import (  # noqa: E402
    SOURCE_FETCH_DAY, SOURCE_FETCH_SEASON, SOURCE_GAME_CANCELED, SOURCE_GAME_DELAYED, SOURCE_GAME_FINAL,
    SOURCE_GAME_IN_PROGRESS, SOURCE_GAME_POSTPONED, SOURCE_GAME_SCHEDULED, SOURCE_GAME_UNKNOWN,
    SOURCE_TIE_ONE_TEAM, SOURCE_TIE_SESSION, SOURCE_TIE_TEAMS, SPORTS_FETCH_CHANGED, SPORTS_FETCH_EMPTY,
    SOURCE_CALL_LIVE, SOURCE_CALL_SCHEDULE, SPORTS_FETCH_OK, SPORTS_FETCH_RATE_LIMITED, SPORTS_FETCH_REFUSED,
    SPORTS_KIND_ESPN_SEARCH, SPORTS_KIND_EVENT, SPORTS_KIND_SEARCH, SPORTS_KIND_TEAM_NEXT, Recording,
    SportsEvent, SportsFetch, SportsLeague, SportsSourceCallDay, SportsSourceFetch, SportsSourceGame, SportsSourceOutcome,
    SportsSourceState, SportsSourceTeam, SportsTeam,
)

PATH = 'pretend/ball'
RACING = 'racing/pretend'
LEAGUES = {LEAGUE_ID: sports_espn.EspnLeague(PATH, SOURCE_FETCH_DAY, (('groups', '90'),)),
           FIELD_LEAGUE_ID: sports_espn.EspnLeague(RACING, SOURCE_FETCH_SEASON)}

KINGS = team(10, 'Los Angeles Kings', 'Kings')
CLIPPERS = team(11, 'Los Angeles Clippers', 'Clippers')
JETS = team(12, 'Winnipeg Jets', 'Jets')
SHARKS = team(13, 'San Jose Sharks', 'Sharks')


def espn_when(dt):
    return dt.strftime('%Y-%m-%dT%H:%MZ')


class EspnCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'},
                               'sync': {'epg_days_ahead': 3}})
        self.tsdb = FakeSportsDB()
        self.addCleanup(self.tsdb.stop)
        self.espn = FakeEspn()
        self.addCleanup(self.espn.stop)
        for target, value in ((sports_data, {'BASE_URL': self.tsdb.base_url}),
                              (sports_espn, {'BASE_URL': self.espn.base_url, 'LEAGUES': LEAGUES})):
            for name, v in value.items():
                p = patch.object(target, name, v)
                p.start()
                self.addCleanup(p.stop)
        self.client = self.t.client
        # 7 AM Eastern on Mar 2 2099: ESPN's day is the 2nd.
        self.now = datetime(2099, 3, 2, 12, 0)

    def follow(self, tsdb_id=LEAGUE_ID, name='Pretend League'):
        with patch('app.sports_data.datetime') as dt:
            dt.utcnow.return_value = self.now
            dt.combine = datetime.combine
            league_id = sports_data.follow_league({'tsdb_id': tsdb_id, 'name': name, 'sport': 'Pretend Ball',
                                                   'season': '2099', 'terms': [name]})
        return league_id

    def rows(self):
        db.session.expire_all()
        return {r.target: r for r in SportsSourceFetch.query.all()}

    def espn_turns(self, now=None, limit=20):
        """Run the worker until ESPN has nothing due, moving the clock past its spacing."""
        now = now or self.now
        state = SportsSourceState.query.filter_by(source='espn').first()
        if state is not None:
            state.next_call_at = None
            db.session.commit()
        for _ in range(limit):
            db.session.expire_all()
            if sports_espn.tick(now, sports_data.load_config()) is None:
                return now
            now += timedelta(seconds=10)
        self.fail('ESPN never ran out of due rows')

    def tsdb_event(self, tsdb_id, home_id, home, away_id, away, start, league_id):
        db.session.add(SportsEvent(tsdb_id=tsdb_id, league_id=league_id, name=f'{home} vs {away}',
                                   home_team_id=home_id, away_team_id=away_id, home_name=home, away_name=away,
                                   start_at=start, local_date=start.date()))
        if not SportsTeam.query.filter_by(tsdb_id=home_id).first():
            db.session.add(SportsTeam(tsdb_id=home_id, full_name=home, names=json.dumps([home])))
        if not SportsTeam.query.filter_by(tsdb_id=away_id).first():
            db.session.add(SportsTeam(tsdb_id=away_id, full_name=away, names=json.dumps([away])))
        db.session.commit()

    def page(self, url):
        db.session.remove()
        return html.unescape(self.client.get(url).get_data(as_text=True))

    def answer(self, day, events, path=PATH):
        self.espn.answers[(path, day)] = events

    def game(self, source_id, session=''):
        db.session.expire_all()
        return SportsSourceGame.query.filter_by(source_id=str(source_id), session=session).first()


class ReadStateTests(unittest.TestCase):
    """19.6: the not-played names first, then `state` and `completed`; a name never seen lands by its
    state, and a `post` that is not completed is unknown, never final."""

    def state(self, name, state, completed):
        return sports_espn.read_state({'type': {'name': name, 'state': state, 'completed': completed}})

    def test_every_row_of_the_table(self):
        cases = [
            (('STATUS_POSTPONED', 'post', False), (SOURCE_GAME_POSTPONED, None)),
            (('STATUS_POSTPONED', 'pre', False), (SOURCE_GAME_POSTPONED, None)),
            (('STATUS_CANCELED', 'post', False), (SOURCE_GAME_CANCELED, None)),
            (('STATUS_ABANDONED', 'in', False), (SOURCE_GAME_CANCELED, None)),
            (('STATUS_DELAYED', 'in', False), (SOURCE_GAME_DELAYED, None)),
            (('STATUS_SCHEDULED', 'pre', False), (SOURCE_GAME_SCHEDULED, None)),
            (('STATUS_FIRST_HALF', 'in', False), (SOURCE_GAME_IN_PROGRESS, None)),
            (('STATUS_HALFTIME', 'in', False), (SOURCE_GAME_IN_PROGRESS, None)),
            (('STATUS_SOMETHING_NEW', 'in', False), (SOURCE_GAME_IN_PROGRESS, None)),
            (('STATUS_FINAL', 'post', True), (SOURCE_GAME_FINAL, None)),
            (('STATUS_FINAL_OT', 'post', True), (SOURCE_GAME_FINAL, None)),
            (('STATUS_SUSPENDED', 'post', False), (SOURCE_GAME_UNKNOWN, 'STATUS_SUSPENDED')),
            (('STATUS_WHO_KNOWS', 'mid', False), (SOURCE_GAME_UNKNOWN, 'STATUS_WHO_KNOWS')),
        ]
        for args, want in cases:
            self.assertEqual(self.state(*args), want, args)

    def test_no_status_is_unknown(self):
        self.assertEqual(sports_espn.read_state(None), (SOURCE_GAME_UNKNOWN, 'no status'))


class ParseTests(unittest.TestCase):
    def test_a_game_that_does_not_read_is_dropped_and_counted(self):
        when = '2099-03-02T00:00Z'
        good = matchup(1, KINGS, JETS, when)
        no_id = matchup(2, KINGS, JETS, when)
        no_id.pop('id')
        bad_date = matchup(3, KINGS, JETS, 'Tuesday night')
        bad_date['date'] = 'soon'
        one_team = matchup(4, KINGS, JETS, when)
        one_team['competitions'][0]['competitors'].pop()
        parsed = sports_espn.parse({'events': [good, no_id, bad_date, one_team]}, racing=False)
        self.assertEqual([g['source_id'] for g in parsed.games], ['1'])
        self.assertEqual(parsed.dropped, {'with no game id': 1, 'with no date': 1, 'without two teams': 1})
        self.assertEqual(sports_espn.dropped_words(parsed.dropped),
                         'Left out 3 games that did not read: 1 with no date, 1 with no game id and 1 without two teams.')

    def test_an_answer_with_no_list_of_games_is_unreadable(self):
        self.assertTrue(sports_espn.parse({'leagues': []}, racing=False).unreadable)
        self.assertTrue(sports_espn.parse([1, 2], racing=False).unreadable)

    def test_a_field_gone_from_every_game_is_unreadable(self):
        events = [matchup(i, KINGS, JETS, '2099-03-02T00:00Z') for i in range(3)]
        for e in events:
            e.pop('date')
        self.assertIn('`date`', sports_espn.parse({'events': events}, racing=False).unreadable)

    def test_networks_gone_from_every_game_is_a_note_and_the_games_still_read(self):
        events = [matchup(i, KINGS, JETS, '2099-03-02T00:00Z') for i in range(3)]
        for e in events:
            e['competitions'][0].pop('geoBroadcasts')
        parsed = sports_espn.parse({'events': events}, racing=False)
        self.assertEqual(len(parsed.games), 3)
        self.assertIn('networks', parsed.note)

    def test_racing_sessions_are_rows_of_their_own(self):
        weekend = race_weekend(500, 'Pretend Grand Prix', [
            ('FP1', '2099-03-06T01:30Z', ('STATUS_FINAL', 'post', True)),
            ('Qual', '2099-03-07T05:00Z', ('STATUS_SCHEDULED', 'pre', False)),
            ('SS', '2099-03-07T01:00Z', ('STATUS_SCHEDULED', 'pre', False)),
            ('SR', '2099-03-07T03:00Z', ('STATUS_SCHEDULED', 'pre', False)),
            ('Race', '2099-03-08T04:00Z', ('STATUS_SCHEDULED', 'pre', False)),
            ('XYZ', '2099-03-08T06:00Z', ('STATUS_SCHEDULED', 'pre', False))])
        nascar = race_weekend(600, 'Pretend 500', [(None, '2099-03-08T19:00Z', ('STATUS_SCHEDULED', 'pre', False))])
        parsed = sports_espn.parse({'events': [weekend, nascar]}, racing=True)
        self.assertEqual([(g['source_id'], g['session']) for g in parsed.games],
                         [('500', 'practice 1'), ('500', 'qualifying'), ('500', 'sprint_qualifying'),
                          ('500', 'sprint'), ('500', 'race'), ('600', 'race')])
        self.assertEqual(parsed.dropped, {'of a session type it does not read': 1})


class NoScoreTests(EspnCase):
    """19.7: the parser keeps a list of what it reads; a stored row holds no score, no `detail`, no
    notes, odds or leaders, whatever the answer carried."""

    STORED = {'id', 'source', 'source_id', 'league_id', 'session', 'start_at', 'name', 'home_team_id',
              'away_team_id', 'home_name', 'away_name', 'venue', 'city', 'state', 'state_seen_at', 'raw_status',
              'networks', 'season_kind', 'bowl', 'first_seen', 'last_seen', 'listed_by', 'missing_since', 'tsdb_event_id', 'tie_kind',
              'tie_reason', 'on_first_seen', 'on_last_seen'}

    def test_the_stored_row_is_the_list_and_carries_no_score(self):
        self.assertEqual({c.name for c in SportsSourceGame.__table__.columns}, self.STORED)
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z',
                                         status=('STATUS_FINAL_OT', 'post', True), networks=[network('TSN')])])
        self.espn_turns()
        game = self.game(1)
        self.assertEqual(game.state, SOURCE_GAME_FINAL)
        self.assertIsNone(game.raw_status)
        row = json.dumps({c: str(getattr(game, c)) for c in self.STORED})
        for word in SCORE_WORDS:
            self.assertNotIn(word, row)
        self.assertEqual(json.loads(game.networks), [{'name': 'TSN', 'kind': 'TV', 'market': 'National'}])


class BowlNameTests(EspnCase):
    """The one thing read out of a note: a bowl's name, when the note is nothing else
    (dev/changelog/2221). Shapes from ESPN's college football answer for 2026-12-26."""

    def note(self, *headlines):
        return {'notes': [{'type': 'event', 'headline': h} for h in headlines]}

    def test_a_note_that_is_a_bowl_s_name_is_kept(self):
        for name in ('Bad Boy Mowers Pinstripe Bowl', "Duke's Mayo Bowl", '68 Ventures Bowl', 'Cactus Bowl',
                     'Sheraton Hawaiʻi Bowl'):
            self.assertEqual(sports_espn.bowl_name(self.note(name)), name)

    def test_a_note_that_says_anything_more_is_dropped_whole(self):
        for headline in ('Game 4, series tied 2-2', 'East 1st Round - Game 3 (Series tied 1-1)',
                         'Pretend Bowl - Series tied 1-1', 'Pretend Bowl (Gulls lead 2-1)',
                         'CFP Quarterfinal at the Pretend Bowl Game', 'Bowl', '', 'x' * 90 + ' Bowl'):
            self.assertIsNone(sports_espn.bowl_name(self.note(headline)), headline)
        for odd in ({}, {'notes': 'Pretend Bowl'}, {'notes': [None, 3, {'headline': 7}]}):
            self.assertIsNone(sports_espn.bowl_name(odd))

    def test_the_bowl_is_stored_and_a_series_note_never_is(self):
        self.follow()
        bowl = matchup(1, KINGS, JETS, '2099-03-03T00:00Z')
        bowl['competitions'][0]['notes'] = [{'type': 'event', 'headline': 'Pretend Mortgage Harbor Bowl'}]
        self.answer('20990302', [bowl, matchup(2, JETS, KINGS, '2099-03-03T03:00Z')])
        self.espn_turns()
        self.assertEqual(self.game(1).bowl, 'Pretend Mortgage Harbor Bowl')
        self.assertIsNone(self.game(2).bowl)


class QueueTests(EspnCase):
    def test_following_registers_every_day_of_the_guide_in_its_own_commit(self):
        """Days 0 to the guide's last (epg_days_ahead), due now, before any call (19.4, data-model rule)."""
        self.follow()
        self.assertEqual(sorted(self.rows()), [f'espn:1:2099030{d}' for d in range(2, 6)])
        self.assertTrue(all(r.next_due_at == self.now for r in self.rows().values()))
        self.assertEqual(self.espn.calls, [])

    def test_a_racing_series_asks_its_season(self):
        self.follow(FIELD_LEAGUE_ID, 'Pretend Racing')
        self.assertEqual(list(self.rows()), ['espn:1:2099'])

    def test_a_league_espn_does_not_have_is_never_asked(self):
        with patch.object(sports_espn, 'LEAGUES', {}):
            self.follow()
        self.assertEqual(self.rows(), {})

    def test_the_call_names_itself_and_sends_the_league_group_and_limit(self):
        self.follow()
        self.espn_turns()
        path, query, agent = self.espn.calls[0]
        self.assertEqual((path, agent), (PATH, 'ChannelBin'))
        self.assertEqual(query, {'dates': '20990302', 'groups': '90', 'limit': str(sports_espn.LIMIT)})
        self.assertEqual(len(self.espn.calls), 4)

    def test_every_day_is_asked_again_in_4_hours_with_games_or_without(self):
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z')])
        self.answer('20990303', [matchup(2, KINGS, JETS, '2099-03-04T00:00Z')])
        self.answer('20990304', [matchup(3, KINGS, JETS, '2099-03-05T00:00Z')])
        self.answer('20990305', [matchup(4, KINGS, JETS, '2099-03-06T00:00Z')])
        self.espn_turns()
        rows = self.rows()
        self.assertEqual(sorted(rows), [f'espn:1:2099030{d}' for d in range(2, 6)])
        self.assertEqual({r.next_due_at - r.last_at for r in rows.values()}, {timedelta(hours=4)})
        self.espn.answers.clear()
        for r in rows.values():
            r.next_due_at = self.now
        db.session.commit()
        self.espn_turns(self.now + timedelta(hours=1))
        self.assertEqual({r.outcome for r in self.rows().values()}, {SPORTS_FETCH_EMPTY})
        self.assertEqual({r.next_due_at - r.last_at for r in self.rows().values()}, {timedelta(hours=4)})

    def test_a_racing_season_is_asked_again_in_4_hours(self):
        self.assertEqual(sports_espn._next_due(SOURCE_FETCH_SEASON, '2099', SPORTS_FETCH_OK, self.now),
                         self.now + timedelta(hours=4))

    def test_a_day_queued_further_off_than_4_hours_is_brought_in(self):
        """Rows a slower schedule queued days ahead join this one at the next plan; one already due
        sooner keeps its time."""
        self.follow()
        rows = self.rows()
        far, near = sorted(rows)[:2]
        rows[far].next_due_at = self.now + timedelta(hours=47)
        rows[near].next_due_at = self.now + timedelta(hours=3)
        db.session.commit()
        sports_espn.plan(self.now, sports_data.load_config())
        self.assertEqual(self.rows()[far].next_due_at, self.now)
        self.assertEqual(self.rows()[near].next_due_at, self.now + timedelta(hours=3))

    def test_a_live_read_goes_ahead_of_a_round_of_the_schedule(self):
        self.follow()
        last = sorted(self.rows())[-1]
        for target, row in self.rows().items():
            row.next_due_at = self.now if target == last else self.now - timedelta(minutes=5)
            row.live_due = target == last
        db.session.commit()
        self.assertEqual(sports_espn._due_query(self.now).first().target, last)

    def test_a_day_that_passes_is_asked_no_more_and_the_next_one_is_added(self):
        self.follow()
        self.espn_turns()
        tomorrow = self.now + timedelta(days=1)
        state = SportsSourceState.query.filter_by(source='espn').first()
        state.planned_at = None
        db.session.commit()
        self.espn_turns(tomorrow)
        rows = self.rows()
        self.assertIsNone(rows['espn:1:20990302'].next_due_at)
        self.assertIn('espn:1:20990306', rows)

    def test_off_for_every_league_makes_no_call(self):
        self.follow()
        self.t.sandbox_config({'sports_data': {'espn_enabled': False}, 'sync': {'epg_days_ahead': 3}})
        self.assertIsNone(sports_espn.tick(self.now, sports_data.load_config()))
        self.assertEqual(self.espn.calls, [])

    def test_off_for_one_league_drops_its_queue_and_on_brings_it_back(self):
        league_id = self.follow()
        resp = self.client.put(f'/api/sports/leagues/{league_id}/espn', json={'enabled': False})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.rows(), {})
        self.assertFalse(db.session.get(SportsLeague, league_id).espn_enabled)
        self.espn_turns()
        self.assertEqual(self.espn.calls, [])
        self.client.put(f'/api/sports/leagues/{league_id}/espn', json={'enabled': True})
        self.assertEqual(len(self.rows()), 4)

    def test_the_switch_route_refuses_a_league_espn_does_not_have(self):
        with patch.object(sports_espn, 'LEAGUES', {}):
            league_id = self.follow()
            resp = self.client.put(f'/api/sports/leagues/{league_id}/espn', json={'enabled': False})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.client.put(f'/api/sports/leagues/{league_id}/espn', json={'enabled': 'no'}).status_code, 400)

    def test_a_rule_follow_going_drops_the_queue(self):
        league_id = self.follow()
        from app.database import SportsFollow
        SportsFollow.query.filter_by(league_id=league_id).delete()
        sports_data._drop_queue_if_unfollowed([league_id])
        db.session.commit()
        self.assertEqual(self.rows(), {})

    def test_retention_prunes_old_and_long_missing_games_and_spent_rows(self):
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z'),
                                 matchup(2, SHARKS, CLIPPERS, '2099-03-03T01:00Z'),
                                 matchup(3, SHARKS, JETS, '2099-03-03T02:00Z')])
        self.espn_turns()
        spent, missing = self.rows()['espn:1:20990302'], SportsSourceGame.query.filter_by(source_id='2').first()
        spent.next_due_at = None
        missing.missing_since = self.now - timedelta(days=8)
        db.session.commit()
        later = self.now + timedelta(days=31)
        sports_espn.prune(self.now + timedelta(days=1), 30)
        db.session.commit()
        self.assertIsNotNone(self.game(1))
        self.assertIsNone(self.game(2))
        sports_espn.prune(later, 30)
        db.session.commit()
        self.assertIsNone(self.game(1))
        self.assertNotIn('espn:1:20990302', self.rows())

    def test_stop_following_and_removing_the_league_take_espn_with_them(self):
        league_id = self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z')])
        self.espn_turns()
        sports_data.stop_following(league_id)
        self.assertEqual(self.rows(), {})
        self.assertIsNotNone(self.game(1))
        sports_data.delete_league(league_id)
        db.session.expire_all()
        for model in (SportsSourceGame, SportsSourceTeam, SportsSourceFetch):
            self.assertEqual(model.query.count(), 0, model.__name__)


class StoreTests(EspnCase):
    def test_a_game_left_out_of_a_good_answer_of_its_day_is_marked_missing(self):
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z'),
                                 matchup(2, SHARKS, CLIPPERS, '2099-03-03T01:00Z')])
        self.espn_turns()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z')])
        for r in self.rows().values():
            r.next_due_at = self.now
        db.session.commit()
        self.espn_turns(self.now + timedelta(hours=1))
        self.assertIsNone(self.game(1).missing_since)
        self.assertIsNotNone(self.game(2).missing_since)

    def test_an_empty_answer_marks_nothing_missing(self):
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z')])
        self.espn_turns()
        self.espn.answers.clear()
        for r in self.rows().values():
            r.next_due_at = self.now
        db.session.commit()
        self.espn_turns(self.now + timedelta(hours=1))
        self.assertIsNone(self.game(1).missing_since)

    def test_a_game_listed_under_another_day_is_not_missing_from_its_start_day(self):
        """A 1 AM Eastern start ESPN files under the evening before: only the row that listed it can
        mark it missing, so reading the day its start falls in leaves it alone."""
        self.follow()
        late = '2099-03-03T06:00Z'   # 1 AM Eastern on the 3rd
        self.answer('20990302', [matchup(1, KINGS, JETS, late)])
        self.answer('20990303', [matchup(2, SHARKS, CLIPPERS, '2099-03-04T00:00Z')])
        self.espn_turns()
        self.assertEqual(self.game(1).listed_by, 'espn:1:20990302')
        self.assertIsNone(self.game(1).missing_since)
        self.answer('20990302', [])
        self.answer('20990302', [matchup(3, SHARKS, JETS, '2099-03-03T00:00Z')])
        for r in self.rows().values():
            r.next_due_at = self.now
        db.session.commit()
        self.espn_turns(self.now + timedelta(hours=1))
        self.assertIsNotNone(self.game(1).missing_since)
        self.assertIsNone(self.game(2).missing_since)

    def test_an_answer_whose_every_game_fails_to_read_is_changed_and_marks_nothing(self):
        """ESPN renaming a field every game needs (here `homeAway`) is a changed answer, never a day
        whose games all went missing (19.8: what was stored before stands)."""
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z')])
        self.espn_turns()
        broken = matchup(1, KINGS, JETS, '2099-03-03T00:00Z')
        for c in broken['competitions'][0]['competitors']:
            c['side'] = c.pop('homeAway')
        self.answer('20990302', [broken])
        for r in self.rows().values():
            r.next_due_at = self.now
        db.session.commit()
        self.espn_turns(self.now + timedelta(hours=1))
        row = self.rows()['espn:1:20990302']
        self.assertEqual(row.outcome, SPORTS_FETCH_CHANGED)
        self.assertIn('Every game in the answer failed to read', row.reason)
        self.assertIsNone(self.game(1).missing_since)

    def test_a_changed_answer_stores_nothing_and_says_so(self):
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z', status=('STATUS_SCHEDULED', 'pre', False))])
        self.espn_turns()
        self.espn.fault = 'no_events'
        for r in self.rows().values():
            r.next_due_at = self.now
        db.session.commit()
        self.espn_turns(self.now + timedelta(hours=1))
        self.assertEqual({r.outcome for r in self.rows().values()}, {SPORTS_FETCH_CHANGED})
        self.assertEqual(self.game(1).state, SOURCE_GAME_SCHEDULED)
        page = self.page('/sports')
        self.assertIn("ESPN's answers changed", page)
        self.assertIn('no list of games', page)

    def test_networks_gone_are_stored_without_them_and_named(self):
        self.follow()
        self.answer('20990302', [matchup(i, KINGS, JETS, f'2099-03-03T0{i}:00Z', networks=[network('TSN')])
                                 for i in range(3)])
        self.espn.fault = 'no_networks'
        self.espn_turns()
        self.assertEqual(json.loads(self.game(0).networks), [])
        self.assertIn('networks', self.rows()['espn:1:20990302'].reason)
        self.assertIn('networks', SportsSourceState.query.first().changed_note)


class PaceTests(EspnCase):
    def test_five_refusals_in_a_row_pause_espn_and_the_banner_says_so(self):
        self.follow()
        self.espn.fault = 'forbidden'
        now = self.now
        for _ in range(5):
            for r in self.rows().values():
                r.next_due_at = now
            db.session.commit()
            self.assertEqual(sports_espn.tick(now, sports_data.load_config()), f'espn {SPORTS_FETCH_REFUSED}')
            now += timedelta(seconds=10)
        state = SportsSourceState.query.filter_by(source='espn').first()
        db.session.refresh(state)
        self.assertEqual(state.pause_seconds, sports_espn.FIRST_PAUSE_SECONDS)
        self.assertIsNone(sports_espn.tick(now, sports_data.load_config()))
        self.assertEqual(len(self.espn.calls), 5)
        row = next(iter(r for r in self.rows().values() if r.outcome == SPORTS_FETCH_REFUSED))
        self.assertIn('HTTP 403', row.reason)
        self.assertEqual((row.next_due_at - row.last_at), sports_espn.REFUSED_RETRY)
        paused_until = state.paused_until
        page = self.page('/sports')
        self.assertIn("ESPN has refused ChannelBin's calls since", page)
        self.assertIn('HTTP 403', page)
        # The pause's one call at its end, answered: everything clears.
        self.espn.fault = None
        later = paused_until + timedelta(seconds=1)
        for r in self.rows().values():
            r.next_due_at = later
        db.session.commit()
        self.assertEqual(sports_espn.tick(later, sports_data.load_config()), f'espn {SPORTS_FETCH_EMPTY}')
        state = SportsSourceState.query.filter_by(source='espn').first()
        self.assertEqual((state.refusals, state.paused_until, state.pause_seconds), (0, None, 0))

    def test_a_429_waits_and_doubles_the_spacing(self):
        self.follow()
        self.espn.fault = 'rate_limited'
        self.assertEqual(sports_espn.tick(self.now, sports_data.load_config()), f'espn {SPORTS_FETCH_RATE_LIMITED}')
        state = SportsSourceState.query.filter_by(source='espn').first()
        self.assertGreaterEqual((state.next_call_at - self.now).total_seconds(), sports_espn.RATE_LIMIT_WAIT_SECONDS - 1)
        self.assertEqual(state.backoff_seconds, 2 * sports_espn.DEFAULT_SPACING_SECONDS)
        # The row is not pushed back: it goes again once the wait is over.
        self.assertEqual(self.rows()['espn:1:20990302'].next_due_at, self.now)


class EspnNeverHurtsTheSportsDBTests(EspnCase):
    def test_a_failing_espn_turn_leaves_thesportsdb_its_turn(self):
        self.follow()
        with patch.object(sports_espn, 'tick', side_effect=RuntimeError('boom')):
            result = sports_data.tick(now=self.now)
        self.assertNotIn('espn', result)
        self.assertTrue(self.tsdb.calls)

    def test_espn_goes_first_at_its_own_pace(self):
        self.follow()
        self.assertEqual(sports_data.tick(now=self.now), f'espn {SPORTS_FETCH_EMPTY}')
        self.assertEqual(self.tsdb.calls, [])
        # Inside ESPN's spacing, TheSportsDB's turn.
        result = sports_data.tick(now=self.now + timedelta(seconds=1))
        self.assertNotIn('espn', result)
        self.assertTrue(self.tsdb.calls)

    def test_a_failing_tie_leaves_thesportsdb_answer_stored(self):
        """The tie after a TheSportsDB answer runs after that answer's commit: a fault in it is logged
        and the answer's games stay stored (DESIGN-sports-data.md 19.3 as built)."""
        self.follow()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z')])
        self.espn_turns()
        self.tsdb.next_event[LEAGUE_ID] = [game(7001, 'Los Angeles Kings', 'Winnipeg Jets', '2099-03-03T00:00:00')]
        SportsSourceState.query.filter_by(source='espn').first().next_call_at = self.now + timedelta(days=9)
        db.session.commit()
        now = self.now
        with patch.object(sports_espn, 'tie_league', side_effect=RuntimeError('boom')) as tie:
            for _ in range(4):
                db.session.expire_all()
                sports_data.tick(now=now)
                now += timedelta(minutes=5)
        self.assertTrue(tie.called)
        db.session.expire_all()
        self.assertIsNotNone(SportsEvent.query.filter_by(tsdb_id=7001).first())
        self.assertIsNone(self.game(1).tsdb_event_id)

    def test_the_worker_wakes_for_espn_when_it_is_sooner(self):
        self.follow()
        state = sports_data._state()
        state.next_call_at = self.now + timedelta(hours=1)
        db.session.commit()
        with patch('app.sports_data.datetime') as dt:
            dt.utcnow.return_value = self.now
            self.assertEqual(sports_data.next_call_at(), self.now)
        self.t.sandbox_config({'sports_data': {'espn_enabled': False}, 'sync': {'epg_days_ahead': 3}})
        with patch('app.sports_data.datetime') as dt:
            dt.utcnow.return_value = self.now
            self.assertEqual(sports_data.next_call_at(), self.now + timedelta(hours=1))


class TieTests(EspnCase):
    def setUp(self):
        super().setUp()
        self.league_id = self.follow()

    def run_day(self, day, events):
        self.answer(day, events)
        target = f'espn:{self.league_id}:{day}'
        row = self.rows().get(target)
        if row is None:
            db.session.add(SportsSourceFetch(source='espn', target=target, kind=SOURCE_FETCH_DAY,
                                             league_id=self.league_id, next_due_at=self.now))
        else:
            row.next_due_at = self.now
        db.session.commit()
        for r in self.rows().values():
            if r.target != target:
                r.next_due_at = None
        db.session.commit()
        self.espn_turns()

    def test_both_teams_by_name_ties_and_says_so(self):
        start = datetime(2099, 3, 3, 0, 0)
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', start, self.league_id)
        self.run_day('20990302', [matchup(1, KINGS, JETS, espn_when(start))])
        game = self.game(1)
        self.assertEqual((game.tsdb_event_id, game.tie_kind), (7001, SOURCE_TIE_TEAMS))
        self.assertEqual(game.tie_reason, "Tied to TheSportsDB's game 7001: both teams, same start.")

    def test_home_and_away_the_other_way_round_still_ties_and_is_named(self):
        start = datetime(2099, 3, 3, 0, 0)
        self.tsdb_event(7001, 102, 'Winnipeg Jets', 101, 'Los Angeles Kings', start, self.league_id)
        self.run_day('20990302', [matchup(1, KINGS, JETS, espn_when(start))])
        self.assertIn('other way round', self.game(1).tie_reason)

    def test_the_placeholder_18_hours_off_ties_and_names_the_gap(self):
        """TheSportsDB's Saturday 7 PM ET placeholder against ESPN's 1 PM Sunday (19.1)."""
        placeholder = datetime(2099, 3, 3, 0, 0)
        espn = placeholder + timedelta(hours=18)
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', placeholder, self.league_id)
        self.run_day('20990303', [matchup(1, KINGS, JETS, espn_when(espn))])
        self.assertEqual(self.game(1).tsdb_event_id, 7001)
        self.assertIn("ESPN's start 18 hours later", self.game(1).tie_reason)

    def test_a_home_and_home_pair_ties_each_to_its_own_day(self):
        first, second = datetime(2099, 3, 3, 0, 0), datetime(2099, 3, 4, 0, 0)
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', first, self.league_id)
        self.tsdb_event(7002, 102, 'Winnipeg Jets', 101, 'Los Angeles Kings', second, self.league_id)
        self.run_day('20990302', [matchup(1, KINGS, JETS, espn_when(first))])
        self.run_day('20990303', [matchup(2, JETS, KINGS, espn_when(second))])
        self.assertEqual((self.game(1).tsdb_event_id, self.game(2).tsdb_event_id), (7001, 7002))

    def test_a_name_two_teams_share_never_counts(self):
        """`Los Angeles` is the Kings' and the Clippers' location alike: it reads as neither, so a
        TheSportsDB team called only `Los Angeles` ties to nothing."""
        start = datetime(2099, 3, 3, 0, 0)
        self.tsdb_event(7001, 101, 'Los Angeles', 102, 'Manitoba Moose', start, self.league_id)
        self.run_day('20990302', [matchup(1, KINGS, JETS, espn_when(start)),
                                  matchup(2, CLIPPERS, SHARKS, espn_when(start + timedelta(hours=3)))])
        self.assertIsNone(self.game(1).tsdb_event_id)
        self.assertIn('Neither team', self.game(1).tie_reason)

    def test_one_team_at_the_same_start_ties_and_teaches_the_other(self):
        """`LA Clippers` against ESPN's `Los Angeles Clippers` (19.1): the Jets match by name at the
        same minute, so the game ties and the Clippers are learned, and their next game ties by both."""
        start = datetime(2099, 3, 3, 0, 0)
        self.tsdb_event(7001, 103, 'LA Clippers Pretend', 102, 'Winnipeg Jets', start, self.league_id)
        self.tsdb_event(7002, 103, 'LA Clippers Pretend', 104, 'San Jose Sharks', start + timedelta(days=1), self.league_id)
        self.run_day('20990302', [matchup(1, CLIPPERS, JETS, espn_when(start))])
        game = self.game(1)
        self.assertEqual((game.tsdb_event_id, game.tie_kind), (7001, SOURCE_TIE_ONE_TEAM))
        learned = SportsSourceTeam.query.filter_by(source_team_id='11').first()
        self.assertEqual(learned.tsdb_team_id, 103)
        self.assertIn('Learned from', learned.learned_from)
        self.run_day('20990303', [matchup(2, CLIPPERS, SHARKS, espn_when(start + timedelta(days=1)))])
        self.assertEqual((self.game(2).tsdb_event_id, self.game(2).tie_kind), (7002, SOURCE_TIE_TEAMS))

    def test_a_team_espn_sends_without_names_is_learned_by_its_id(self):
        start = datetime(2099, 3, 3, 0, 0)
        self.tsdb_event(7001, 103, 'Nameless Pretend', 102, 'Winnipeg Jets', start, self.league_id)
        bare = {'id': '77'}
        self.run_day('20990302', [matchup(1, bare, JETS, espn_when(start))])
        self.assertEqual(self.game(1).tsdb_event_id, 7001)
        learned = SportsSourceTeam.query.filter_by(source_team_id='77').first()
        self.assertEqual(learned.tsdb_team_id, 103)
        self.assertIn("ESPN's 77 is TheSportsDB's Nameless Pretend", learned.learned_from)

    def test_one_team_an_hour_off_does_not_tie(self):
        start = datetime(2099, 3, 3, 0, 0)
        self.tsdb_event(7001, 103, 'LA Clippers Pretend', 102, 'Winnipeg Jets', start, self.league_id)
        self.run_day('20990302', [matchup(1, CLIPPERS, JETS, espn_when(start + timedelta(hours=1)))])
        self.assertIsNone(self.game(1).tsdb_event_id)
        self.assertIn('within 5 minutes', self.game(1).tie_reason)

    def test_a_thesportsdb_answer_ties_games_espn_sent_first(self):
        start = datetime(2099, 3, 3, 0, 0)
        self.run_day('20990302', [matchup(1, KINGS, JETS, espn_when(start))])
        self.assertIsNone(self.game(1).tsdb_event_id)
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', start, self.league_id)
        sports_espn.tie_after_tsdb(self.league_id, self.now)
        self.assertEqual(self.game(1).tsdb_event_id, 7001)

    def test_a_pruned_thesportsdb_game_leaves_its_espn_game_untied(self):
        start = datetime(2099, 3, 3, 0, 0)
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', start, self.league_id)
        self.run_day('20990302', [matchup(1, KINGS, JETS, espn_when(start))])
        SportsEvent.query.filter_by(tsdb_id=7001).delete()
        db.session.commit()
        sports_espn.prune(self.now, 30)
        db.session.commit()
        self.assertIsNone(self.game(1).tsdb_event_id)
        self.assertIn('was removed', self.game(1).tie_reason)

    def test_racing_sessions_tie_by_kind(self):
        racing = self.follow(FIELD_LEAGUE_ID, 'Pretend Racing')
        quali, race = datetime(2099, 3, 7, 5, 0), datetime(2099, 3, 8, 4, 0)
        for tsdb_id, name, start in ((8001, 'Pretend Grand Prix Qualifying', quali), (8002, 'Pretend Grand Prix', race)):
            db.session.add(SportsEvent(tsdb_id=tsdb_id, league_id=racing, name=name, start_at=start,
                                       local_date=start.date()))
        db.session.commit()
        self.espn.answers[(RACING, '2099')] = [race_weekend(500, 'Pretend Grand Prix', [
            ('Qual', espn_when(quali), ('STATUS_SCHEDULED', 'pre', False)),
            ('Race', espn_when(race), ('STATUS_SCHEDULED', 'pre', False))])]
        self.espn_turns()
        self.assertEqual(self.game(500, 'qualifying').tsdb_event_id, 8001)
        self.assertEqual(self.game(500, 'race').tsdb_event_id, 8002)
        self.assertEqual(self.game(500, 'race').tie_kind, SOURCE_TIE_SESSION)


class LiveTests(EspnCase):
    """A game ESPN says is still on keeps recording (DESIGN-sports-data.md 19.12, dev/changelog/2081):
    what an answer says of a tied game is copied onto its sports_events row, the league's day is read
    early when a game something acts on is near its end, every call is counted by kind, and each game
    gets one outcome row once an answer says it is over, kept for a month's review."""

    IN = ('STATUS_SECOND_HALF', 'in', False)
    SCHEDULED = ('STATUS_SCHEDULED', 'pre', False)
    FINAL = ('STATUS_FINAL', 'post', True)
    POSTPONED = ('STATUS_POSTPONED', 'post', False)

    def setUp(self):
        super().setUp()
        self.league_id = self.follow()
        self.start = self.now - timedelta(hours=2)
        self.tsdb_event(5001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', self.start, self.league_id)

    def run_day(self, status, when, day='20990302', start=None):
        self.answer(day, [matchup(1, KINGS, JETS, espn_when(start or self.start), status=status)])
        target = f'espn:{self.league_id}:{day}'
        # Planned already: only this day is asked, so each call here is the one the test names.
        sports_espn._state().planned_at = when
        db.session.commit()
        row = self.rows().get(target)
        if row is None:
            db.session.add(SportsSourceFetch(source='espn', target=target, kind=SOURCE_FETCH_DAY,
                                             league_id=self.league_id, next_due_at=when))
        for r in self.rows().values():
            r.next_due_at = when if r.target == target else None
        db.session.commit()
        self.espn_turns(when, limit=3)

    def event(self):
        db.session.expire_all()
        return SportsEvent.query.filter_by(tsdb_id=5001).one()

    def test_under_way_holds_the_game_on_30_minutes_past_the_answer_and_only_later(self):
        self.run_day(self.IN, self.now)
        ev, game = self.event(), self.game(1)
        self.assertEqual((ev.espn_on_seen_at, ev.espn_on_until), (self.now, self.now + timedelta(minutes=30)))
        self.assertEqual((game.on_first_seen, game.on_last_seen), (self.now, self.now))
        later = self.now + timedelta(minutes=20)
        self.run_day(self.IN, later)
        self.assertEqual(self.event().espn_on_until, later + timedelta(minutes=30))
        self.assertEqual(self.game(1).on_first_seen, self.now)
        self.run_day(self.FINAL, later + timedelta(minutes=20))
        self.assertEqual(self.event().espn_on_until, later + timedelta(minutes=30))

    def test_the_first_answer_that_says_it_is_over_writes_its_outcome_once(self):
        self.run_day(self.IN, self.now)
        over = self.now + timedelta(minutes=20)
        self.run_day(self.FINAL, over)
        self.run_day(self.FINAL, over + timedelta(hours=1))
        (o,) = SportsSourceOutcome.query.all()
        self.assertEqual((o.outcome, o.tsdb_event_id, o.source_start, o.tsdb_start),
                         (SOURCE_GAME_FINAL, 5001, self.start, self.start))
        self.assertEqual((o.on_first_seen, o.on_last_seen, o.seen_before, o.over_seen),
                         (self.now, self.now, self.now, over))
        self.assertEqual(o.on_until, self.now + timedelta(minutes=30))
        self.assertFalse(o.recorded)

    def test_a_recording_of_the_game_is_named_on_its_outcome(self):
        db.session.add(Recording(name='Kings', url='http://example.test/1', start_time=self.start,
                                 stop_time=self.now, status='COMPLETED', sports_record_tsdb_id=5001))
        db.session.commit()
        self.run_day(self.SCHEDULED, self.now - timedelta(hours=3))
        self.run_day(self.FINAL, self.now)
        self.assertTrue(SportsSourceOutcome.query.one().recorded)

    def test_a_game_first_seen_already_final_writes_no_outcome(self):
        """A season's or a day's first read after the fact watched nothing toward its end."""
        self.run_day(self.FINAL, self.now)
        self.assertEqual(SportsSourceOutcome.query.count(), 0)

    def test_postponed_before_it_was_under_way_calls_it_off_and_scheduled_takes_that_back(self):
        self.run_day(self.POSTPONED, self.now)
        ev = self.event()
        self.assertEqual((ev.espn_called_off, ev.espn_called_off_at), (SOURCE_GAME_POSTPONED, self.now))
        self.assertEqual(SportsSourceOutcome.query.one().outcome, SOURCE_GAME_POSTPONED)
        self.run_day(('STATUS_SCHEDULED', 'pre', False), self.now + timedelta(hours=1))
        self.assertIsNone(self.event().espn_called_off)

    def test_a_game_already_under_way_is_never_called_off(self):
        self.run_day(self.IN, self.now)
        self.run_day(self.POSTPONED, self.now + timedelta(minutes=20))
        self.assertIsNone(self.event().espn_called_off)

    def test_a_called_off_game_stands_a_day_then_nothing_acts_on_it(self):
        self.run_day(self.POSTPONED, self.now)
        state = SportsSourceState.query.filter_by(source='espn').one()
        state.planned_at = None
        db.session.commit()
        sports_espn._plan_if_due(self.now + timedelta(hours=27), sports_data.load_config())
        self.assertIsNone(self.event().espn_called_off)

    def test_a_held_on_or_called_off_game_has_its_recordings_follow_at_once(self):
        with patch('app.sports_follow.follow_guarded') as follow:
            self.run_day(self.IN, self.now)
            self.assertEqual(follow.call_count, 1)
            self.run_day(self.FINAL, self.now + timedelta(minutes=20))
            self.assertEqual(follow.call_count, 1)

    def test_every_call_is_counted_by_its_kind(self):
        self.run_day(self.IN, self.now)
        row = self.rows()[f'espn:{self.league_id}:20990302']
        row.live_due = True
        db.session.commit()
        self.run_day(self.IN, self.now + timedelta(minutes=20))
        counts = {c.kind: c.calls for c in SportsSourceCallDay.query.all()}
        self.assertEqual(counts, {SOURCE_CALL_SCHEDULE: 1, SOURCE_CALL_LIVE: 1})
        self.assertFalse(self.rows()[f'espn:{self.league_id}:20990302'].live_due)

    def recording(self, stop, status='IN_PROGRESS'):
        db.session.add(Recording(name='Kings', url='http://example.test/1', start_time=self.start, stop_time=stop,
                                 status=status, sports_record_tsdb_id=5001))
        db.session.commit()

    def arm(self, when):
        sports_espn.arm_live(when, sports_data.load_config())
        return self.rows()

    def test_a_game_a_recording_holds_is_read_early_near_its_end(self):
        self.run_day(self.IN, self.now - timedelta(minutes=30))
        self.recording(self.now + timedelta(minutes=25))
        target = f'espn:{self.league_id}:20990302'
        self.assertFalse(self.arm(self.now)[target].live_due, 'not yet near its end')
        rows = self.arm(self.now + timedelta(minutes=16))
        self.assertEqual(rows[target].next_due_at, self.now + timedelta(minutes=16))
        self.assertTrue(rows[target].live_due)

    def test_a_tv_guide_recording_does_not_set_when_espn_is_asked(self):
        """Only a recording the follow pass moves holds the reads: a TV Guide one linked to the game
        never ends later."""
        from app.database import RecordingSports
        self.run_day(self.IN, self.now - timedelta(minutes=30))
        self.recording(self.now + timedelta(minutes=50))
        guide = Recording(name='Kings', url='http://example.test/2', start_time=self.start,
                          stop_time=self.now + timedelta(minutes=5), status='IN_PROGRESS')
        db.session.add(guide)
        db.session.flush()
        db.session.add(RecordingSports(recording_id=guide.id, tsdb_event_id=5001, league_name='Pretend League',
                                       event_name='x', strength='strong', airing='first', reason='x',
                                       linked_at=self.now, updated_at=self.now))
        db.session.commit()
        self.assertFalse(self.arm(self.now)[f'espn:{self.league_id}:20990302'].live_due)

    def test_a_league_no_longer_asked_forgets_what_espn_said(self):
        from app.database import SportsFollow
        self.run_day(self.IN, self.now)
        SportsFollow.query.filter_by(league_id=self.league_id).delete()
        sports_espn._state().planned_at = None
        db.session.commit()
        sports_espn._plan_if_due(self.now + timedelta(minutes=5), sports_data.load_config())
        self.assertIsNone(self.event().espn_on_until)

    def test_nothing_acting_on_it_is_never_read_early(self):
        self.run_day(self.IN, self.now - timedelta(minutes=30))
        self.recording(self.now + timedelta(minutes=5), status='COMPLETED')
        row = self.arm(self.now)[f'espn:{self.league_id}:20990302']
        self.assertFalse(row.live_due)
        self.assertGreater(row.next_due_at, self.now + timedelta(hours=3))

    def test_a_day_read_in_the_last_10_minutes_is_not_read_again(self):
        self.run_day(self.IN, self.now - timedelta(minutes=5))
        self.recording(self.now + timedelta(minutes=5))
        row = self.arm(self.now)[f'espn:{self.league_id}:20990302']
        self.assertFalse(row.live_due)
        self.assertGreater(row.next_due_at, self.now + timedelta(hours=3))

    def test_a_game_espn_says_is_over_is_never_read_early(self):
        self.run_day(self.FINAL, self.now - timedelta(minutes=30))
        self.recording(self.now + timedelta(minutes=5))
        row = self.arm(self.now)[f'espn:{self.league_id}:20990302']
        self.assertFalse(row.live_due)
        self.assertGreater(row.next_due_at, self.now + timedelta(hours=3))

    def test_a_game_on_last_nights_list_asks_that_day_and_the_plan_leaves_it_due(self):
        """A game ESPN files under yesterday's Eastern day, still on after midnight."""
        last_night = datetime(2099, 3, 2, 3, 30)
        ev = self.event()
        ev.start_at = last_night
        db.session.commit()
        self.run_day(self.IN, self.now - timedelta(minutes=30), day='20990301', start=last_night)
        self.recording(self.now + timedelta(minutes=5))
        target = f'espn:{self.league_id}:20990301'
        self.assertEqual(self.arm(self.now)[target].next_due_at, self.now)
        state = SportsSourceState.query.filter_by(source='espn').one()
        state.planned_at = None
        db.session.commit()
        sports_espn._plan_if_due(self.now, sports_data.load_config())
        self.assertEqual(self.rows()[target].next_due_at, self.now)

    def test_off_for_the_league_or_the_install_forgets_what_espn_said(self):
        self.run_day(self.IN, self.now)
        sports_espn.set_league_enabled(self.league_id, False, sports_data.load_config())
        self.assertIsNone(self.event().espn_on_until)
        sports_espn.set_league_enabled(self.league_id, True, sports_data.load_config())
        self.run_day(self.IN, self.now + timedelta(minutes=20))
        self.assertIsNotNone(self.event().espn_on_until)
        self.t.sandbox_config({'sports_data': {'espn_enabled': False}})
        self.assertIsNone(sports_espn.tick(self.now + timedelta(minutes=30), sports_data.load_config()))
        self.assertIsNone(self.event().espn_on_until)

    def test_outcomes_and_counts_are_kept_90_days_and_go_with_their_league(self):
        self.run_day(self.IN, self.now)
        self.run_day(self.FINAL, self.now + timedelta(minutes=20))
        sports_espn.prune(self.now + timedelta(days=89), 30)
        db.session.commit()
        self.assertEqual((SportsSourceOutcome.query.count(), SportsSourceCallDay.query.count()), (1, 1))
        sports_espn.prune(self.now + timedelta(days=91), 30)
        db.session.commit()
        self.assertEqual((SportsSourceOutcome.query.count(), SportsSourceCallDay.query.count()), (0, 0))
        self.run_day(self.IN, self.now + timedelta(days=91))
        self.run_day(self.FINAL, self.now + timedelta(days=91, minutes=20))
        self.assertEqual(SportsSourceOutcome.query.count(), 1)
        sports_data.delete_league(self.league_id)
        db.session.expire_all()
        self.assertEqual(SportsSourceOutcome.query.count(), 0)


class PageTests(EspnCase):
    def test_the_league_page_shows_espn_its_switch_and_its_calls(self):
        league_id = self.follow()
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', datetime(2099, 3, 3), league_id)
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z'),
                                 matchup(2, SHARKS, CLIPPERS, '2099-03-03T03:00Z')])
        self.espn_turns()
        page = self.page(f'/sports/{league_id}')
        self.assertIn('data-act="espn"', page)
        self.assertIn('id="sp-espn-updates"', page)
        self.assertIn('The games on Mon Mar 2', page)
        self.assertIn("ESPN lists 2 games from today on, 1 tied to TheSportsDB's and 1 that TheSportsDB has not sent.", page)
        self.assertIn('>ESPN</a>.', page)

    def test_before_the_first_plan_the_updates_card_says_no_calls_yet(self):
        """Between an upgrade and the worker's first plan an asked league has no rows: the card says
        no calls yet, never that ESPN is not asked (dev/changelog/2067)."""
        league_id = self.follow()
        SportsSourceFetch.query.delete()
        db.session.commit()
        page = self.page(f'/sports/{league_id}')
        card = page[page.index('id="sp-espn-updates"'):]
        self.assertIn('No calls to ESPN yet', card)
        self.assertNotIn('Not asking ESPN', card)

    def test_a_league_espn_does_not_have_says_so_and_has_no_switch(self):
        with patch.object(sports_espn, 'LEAGUES', {}):
            league_id = self.follow()
            page = self.page(f'/sports/{league_id}')
        self.assertIn('Not asked for this league', page)
        self.assertNotIn('data-act="espn"', page)
        self.assertNotIn('>ESPN</a>.', page)

    def test_off_for_every_league_shows_the_switch_disabled(self):
        league_id = self.follow()
        self.t.sandbox_config({'sports_data': {'espn_enabled': False}, 'sync': {'epg_days_ahead': 3}})
        page = self.page(f'/sports/{league_id}')
        self.assertIn('Off for every league, in Settings.', page)
        self.assertRegex(page, r'data-act="espn"[^>]*disabled')

    def test_settings_has_both_espn_fields(self):
        page = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('sports_data.espn_enabled', page)
        self.assertIn('sports_data.espn_call_spacing_seconds', page)


class FillInTests(EspnCase):
    """A game ESPN lists that TheSportsDB has not sent is looked up on TheSportsDB by its two teams and
    its day, once, and the game it finds records that ESPN's list found it (DESIGN-sports-data.md
    19.13, dev/changelog/2082). Prod on 2026-12-18 had 30 NBA games ESPN listed for the coming week that
    no TheSportsDB game was tied to, every one with both teams known to TheSportsDB."""

    ONLY_ESPN = 'espnsearch:9001:2099-03-04:104:101:3'

    def setUp(self):
        super().setUp()
        self.league_id = self.follow()
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', datetime(2099, 3, 3, 0, 0), self.league_id)
        self.tsdb_event(7002, 104, 'San Jose Sharks', 102, 'Winnipeg Jets', datetime(2099, 3, 5, 0, 0), self.league_id)
        self.answer('20990302', [
            matchup(1, KINGS, JETS, '2099-03-03T00:00Z'),
            # Already under way, an unknown team, and called off: none is looked up.
            matchup(6, KINGS, SHARKS, '2099-03-02T11:00Z'),
            matchup(4, CLIPPERS, KINGS, '2099-03-03T02:00Z')])
        self.answer('20990303', [matchup(3, SHARKS, KINGS, '2099-03-04T00:30Z')])
        self.answer('20990304', [matchup(2, SHARKS, JETS, '2099-03-05T00:00Z'),
                                 matchup(5, KINGS, SHARKS, '2099-03-05T20:00Z', status=('STATUS_POSTPONED', 'post', False))])
        self.espn_turns()

    def lookups(self):
        db.session.expire_all()
        return [r.target for r in SportsFetch.query.filter_by(kind=SPORTS_KIND_ESPN_SEARCH).all()]

    def drain_tsdb(self, limit=60):
        now = self.now
        for _ in range(limit):
            db.session.expire_all()
            if sports_data.tick(now=now) == 'idle':
                return now
            now += timedelta(seconds=120)
        self.fail('the worker never ran out of due rows')

    def test_only_the_game_thesportsdb_has_not_sent_is_looked_up_with_espns_order_and_day(self):
        self.assertEqual((self.game(1).tsdb_event_id, self.game(2).tsdb_event_id), (7001, 7002))
        self.assertEqual(self.lookups(), [self.ONLY_ESPN])

    def test_the_game_it_finds_says_espn_found_it_and_ties(self):
        self.tsdb.games[7003] = game(7003, 'San Jose Sharks', 'Los Angeles Kings', '2099-03-04T00:30:00',
                                     home_id=104, away_id=101)
        self.drain_tsdb()
        asks = self.tsdb.calls_to('searchevents')
        self.assertEqual([(q['e'], q['d']) for _e, q, _p in asks],
                         [('San_Jose_Sharks_vs_Los_Angeles_Kings', '2099-03-04')])
        event = SportsEvent.query.filter_by(tsdb_id=7003).first()
        self.assertEqual((event.found_by, event.found_via), (SPORTS_KIND_ESPN_SEARCH, self.ONLY_ESPN))
        self.assertEqual(self.game(3).tsdb_event_id, 7003)
        page = self.page(f'/sports/{self.league_id}')
        self.assertIn("ChannelBin asked TheSportsDB for 1 of ESPN's games by name, and it had 1.", page)

    def test_a_refused_lookup_is_named_in_schedule_updates(self):
        self.tsdb.fault = 'refused'
        self.drain_tsdb(limit=5)
        self.assertEqual(SportsFetch.query.filter_by(target=self.ONLY_ESPN).first().outcome, SPORTS_FETCH_REFUSED)
        page = self.page(f'/sports/{self.league_id}')
        self.assertIn("A game ESPN lists, looked up by name", page)
        self.assertIn('Kings at San Jose Sharks', page)

    def test_not_found_stays_an_answer(self):
        self.drain_tsdb()
        row = SportsFetch.query.filter_by(target=self.ONLY_ESPN).first()
        self.assertEqual(row.outcome, SPORTS_FETCH_EMPTY)
        asked = row.last_at
        # ESPN's next answer of that day lists the game again, untied.
        day = SportsSourceFetch.query.filter_by(target=f'espn:{self.league_id}:20990303').first()
        day.next_due_at = self.now
        db.session.commit()
        self.espn_turns()
        self.assertEqual(SportsSourceFetch.query.filter_by(target=f'espn:{self.league_id}:20990303').first().outcome,
                         SPORTS_FETCH_OK)
        self.drain_tsdb()
        self.assertEqual(self.lookups(), [self.ONLY_ESPN])
        self.assertEqual(SportsFetch.query.filter_by(target=self.ONLY_ESPN).first().last_at, asked)
        self.assertEqual(len(self.tsdb.calls_to('searchevents')), 1)

    def test_a_pair_the_guide_already_asked_about_that_day_is_not_asked_again(self):
        SportsFetch.query.filter_by(kind=SPORTS_KIND_ESPN_SEARCH).delete()
        db.session.add(SportsFetch(target='search:9001:2099-03-04:104:101', kind=SPORTS_KIND_SEARCH,
                                   league_id=self.league_id, last_at=self.now, outcome=SPORTS_FETCH_EMPTY))
        db.session.commit()
        sports_espn.tie_after_tsdb(self.league_id, self.now)
        self.assertEqual(self.lookups(), [])

    def test_a_waiting_lookup_whose_game_has_since_tied_is_dropped(self):
        self.tsdb_event(7003, 104, 'San Jose Sharks', 101, 'Los Angeles Kings', datetime(2099, 3, 4, 0, 30), self.league_id)
        sports_espn.tie_after_tsdb(self.league_id, self.now)
        self.assertEqual(self.game(3).tsdb_event_id, 7003)
        self.assertEqual(self.lookups(), [])

    def test_turning_espn_off_drops_a_lookup_not_yet_made(self):
        sports_espn.set_league_enabled(self.league_id, False, sports_data.load_config())
        self.assertEqual(self.lookups(), [])

    def test_a_lookup_is_only_for_a_followed_team(self):
        SportsFetch.query.filter_by(kind=SPORTS_KIND_ESPN_SEARCH).delete()
        db.session.commit()
        sports_data.set_following(self.league_id, [102])
        sports_espn.tie_after_tsdb(self.league_id, self.now)
        self.assertEqual(self.lookups(), [])
        sports_data.set_following(self.league_id, [101])
        sports_espn.tie_after_tsdb(self.league_id, self.now)
        self.assertEqual(self.lookups(), [self.ONLY_ESPN])


class FoundByTests(EspnCase):
    """Every game records the kind and target of the call that first stored it, and never changes it
    after (dev/changelog/2082)."""

    def test_the_first_finder_is_kept_when_another_call_carries_the_game(self):
        league_id = self.follow()
        self.tsdb.next_event[LEAGUE_ID] = [game(7001, 'Los Angeles Kings', 'Winnipeg Jets', '2099-03-03T00:00:00')]
        self.tsdb.rounds[(LEAGUE_ID, '2099', 9)] = [game(7001, 'Los Angeles Kings', 'Winnipeg Jets', '2099-03-03T00:00:00')]
        SportsSourceFetch.query.delete()
        db.session.commit()
        now = self.now
        for _ in range(40):
            db.session.expire_all()
            if sports_data.tick(now=now) == 'idle':
                break
            now += timedelta(seconds=120)
        event = SportsEvent.query.filter_by(tsdb_id=7001).first()
        self.assertEqual((event.found_by, event.found_via), ('next', f'next:{LEAGUE_ID}'))
        self.assertTrue(SportsFetch.query.filter_by(target=f'round:{LEAGUE_ID}:2099:9').first().last_at)
        self.assertEqual(event.league_id, league_id)


class EspnStandsInTests(EspnCase):
    """While ESPN's answers cover a league's days, the TheSportsDB lookups a cut answer needs stand
    down: no team is asked for its next game, a guide listing of a game ESPN accounts for is not looked
    up by name, and a game ESPN lists at the same start is not re-read daily. When ESPN stops answering
    they all come back (DESIGN-sports-data.md 19.13, dev/changelog/2082). On prod from 2026-12-08 to
    12-17 the three were 142 of about 292 TheSportsDB calls a day."""

    def setUp(self):
        super().setUp()
        self.league_id = self.follow()
        self.espn_turns()
        self.league = db.session.get(SportsLeague, self.league_id)
        self.cfg = sports_data.load_config()

    def break_espn(self):
        for row in SportsSourceFetch.query.filter_by(source='espn').all():
            row.outcome = SPORTS_FETCH_REFUSED
        db.session.commit()

    def kinds(self, kind):
        db.session.expire_all()
        return sorted(r.target for r in SportsFetch.query.filter_by(kind=kind).all())

    def test_every_day_answered_covers_the_league(self):
        self.assertEqual(len(sports_espn.covered_days(self.league, self.cfg, self.now)), 4)
        self.assertTrue(sports_espn.covers_league(self.league, self.cfg, self.now))
        self.break_espn()
        self.assertFalse(sports_espn.covers_league(self.league, self.cfg, self.now))

    def test_a_paused_espn_covers_nothing(self):
        state = SportsSourceState.query.filter_by(source='espn').first()
        state.paused_until = self.now + timedelta(minutes=30)
        db.session.commit()
        self.assertEqual(sports_espn.covered_days(self.league, self.cfg, self.now), set())

    def test_no_team_is_asked_for_its_next_game_while_espn_covers_the_league(self):
        sports_data._ask_teams_next(self.league, {101, 102}, self.now)
        db.session.commit()
        self.assertEqual(self.kinds(SPORTS_KIND_TEAM_NEXT), [])
        self.break_espn()
        sports_data._ask_teams_next(self.league, {101, 102}, self.now)
        db.session.commit()
        self.assertEqual(self.kinds(SPORTS_KIND_TEAM_NEXT), [f'teamnext:{LEAGUE_ID}:101', f'teamnext:{LEAGUE_ID}:102'])

    def espn_lists(self):
        """Kings at Jets tied, Sharks at Kings looked up from ESPN's list, and Clippers at Jets, whose
        Clippers TheSportsDB has no name for, on a day ESPN covers."""
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', datetime(2099, 3, 3, 0, 0), self.league_id)
        self.tsdb_event(7002, 104, 'San Jose Sharks', 102, 'Winnipeg Jets', datetime(2099, 3, 5, 0, 0), self.league_id)
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z'),
                                 matchup(4, JETS, CLIPPERS, '2099-03-03T02:00Z')])
        self.answer('20990303', [matchup(3, SHARKS, KINGS, '2099-03-04T00:30Z')])
        self.answer('20990304', [matchup(2, SHARKS, JETS, '2099-03-05T00:00Z')])
        for row in SportsSourceFetch.query.all():
            row.next_due_at = self.now
        db.session.commit()
        self.espn_turns()

    def test_the_guide_is_looked_up_only_for_pairs_espn_does_not_account_for(self):
        """Prod 2026-12-18: the guide's lookups found nothing 78% of the time. A pair ESPN lists on that
        day is stored already or looked up from ESPN's list; any other listing is still looked up, on
        a day ESPN covers too, since ESPN's list cannot find a game whose teams it cannot name."""
        self.espn_lists()
        self.assertEqual(self.kinds(SPORTS_KIND_ESPN_SEARCH), [f'espnsearch:{LEAGUE_ID}:2099-03-04:104:101:3'])
        wants = [('2099-03-03', 101, 102), ('2099-03-03', 102, 101),   # tied
                 ('2099-03-03', 104, 101), ('2099-03-04', 101, 104),   # looked up from ESPN's list, both days
                 ('2099-03-03', 102, 103)]                             # a team ESPN's name does not give
        sports_data.queue_guide_lookups(self.league_id, wants, self.now)
        self.assertEqual(self.kinds(SPORTS_KIND_SEARCH), [f'search:{LEAGUE_ID}:2099-03-03:102:103'])
        sports_espn.set_league_enabled(self.league_id, False, self.cfg)
        sports_data.queue_guide_lookups(self.league_id, wants, self.now)
        self.assertEqual(len(self.kinds(SPORTS_KIND_SEARCH)), 5)

    def test_the_newest_guide_day_not_yet_answered_still_covers_the_league(self):
        """At midnight the plan adds the guide's new last day, due at once; until ESPN answers it a cut
        answer must not ask every team again."""
        row = SportsSourceFetch.query.filter_by(target=f'espn:{self.league_id}:20990305').first()
        row.last_at, row.outcome = None, None
        db.session.commit()
        self.assertTrue(sports_espn.covers_league(self.league, self.cfg, self.now))
        row = SportsSourceFetch.query.filter_by(target=f'espn:{self.league_id}:20990304').first()
        row.outcome = SPORTS_FETCH_REFUSED
        db.session.commit()
        self.assertFalse(sports_espn.covers_league(self.league, self.cfg, self.now))

    def test_a_left_out_game_is_re_read_only_when_espn_does_not_agree_on_its_start(self):
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', datetime(2099, 3, 3, 0, 0), self.league_id)
        self.tsdb_event(7002, 104, 'San Jose Sharks', 102, 'Winnipeg Jets', datetime(2099, 3, 4, 0, 0), self.league_id)
        SportsEvent.query.update({'season': '2099', 'round': 9})
        db.session.commit()
        self.answer('20990302', [matchup(1, KINGS, JETS, '2099-03-03T00:00Z')])
        self.answer('20990303', [matchup(2, SHARKS, JETS, '2099-03-04T01:00Z')])
        for row in SportsSourceFetch.query.all():
            row.next_due_at = self.now
        db.session.commit()
        self.espn_turns()
        self.assertEqual((self.game(1).tsdb_event_id, self.game(2).tsdb_event_id), (7001, 7002))
        SportsEvent.query.update({'last_seen': self.now - timedelta(days=1)})
        db.session.commit()
        sports_data._recheck_left_out(db.session.get(SportsLeague, self.league_id), '2099', 9, [], self.now)
        db.session.commit()
        self.assertEqual(self.kinds(SPORTS_KIND_EVENT), ['event:7002'])
        # Not carried by a TheSportsDB answer for 3 days: read again even though ESPN agrees, so a game
        # TheSportsDB really deleted is marked missing within days.
        SportsFetch.query.filter_by(kind=SPORTS_KIND_EVENT).delete()
        SportsEvent.query.filter_by(tsdb_id=7001).update({'last_seen': self.now - timedelta(days=3)})
        db.session.commit()
        sports_data._recheck_left_out(db.session.get(SportsLeague, self.league_id), '2099', 9, [], self.now)
        db.session.commit()
        self.assertEqual(self.kinds(SPORTS_KIND_EVENT), ['event:7001', 'event:7002'])
        SportsEvent.query.update({'last_seen': self.now - timedelta(days=1)})
        db.session.commit()
        self.break_espn()
        sports_data._recheck_left_out(db.session.get(SportsLeague, self.league_id), '2099', 9, [], self.now)
        db.session.commit()
        self.assertEqual(self.kinds(SPORTS_KIND_EVENT), ['event:7001', 'event:7002'])

    def test_the_hourly_plan_drops_the_lookups_espn_stands_in_for(self):
        self.espn_lists()
        for target, kind, last in ((f'teamnext:{LEAGUE_ID}:101', SPORTS_KIND_TEAM_NEXT, self.now),
                                   (f'search:{LEAGUE_ID}:2099-03-03:102:101', SPORTS_KIND_SEARCH, None),
                                   (f'search:{LEAGUE_ID}:2099-03-03:102:103', SPORTS_KIND_SEARCH, None),
                                   (f'search:{LEAGUE_ID}:2099-03-04:104:101', SPORTS_KIND_SEARCH, self.now)):
            db.session.add(SportsFetch(target=target, kind=kind, league_id=self.league_id, last_at=last,
                                       next_due_at=self.now + timedelta(hours=5)))
        db.session.commit()
        sports_espn.plan(self.now, self.cfg)
        db.session.commit()
        self.assertEqual(self.kinds(SPORTS_KIND_TEAM_NEXT), [])
        # The answered lookup keeps its answer; one for a pair ESPN does not account for waits as before.
        self.assertEqual(self.kinds(SPORTS_KIND_SEARCH), [f'search:{LEAGUE_ID}:2099-03-03:102:103',
                                                          f'search:{LEAGUE_ID}:2099-03-04:104:101'])

    def test_lookups_from_espns_list_wait_behind_every_other_schedule_call(self):
        """A college Saturday can queue dozens at once; a followed game's read must not wait behind them."""
        SportsFetch.query.delete()
        db.session.add(SportsFetch(target=f'espnsearch:{LEAGUE_ID}:2099-03-04:104:101:3', kind=SPORTS_KIND_ESPN_SEARCH,
                                   league_id=self.league_id, next_due_at=self.now - timedelta(hours=1)))
        db.session.add(SportsFetch(target='event:7001', kind=SPORTS_KIND_EVENT, league_id=self.league_id,
                                   next_due_at=self.now))
        db.session.commit()
        self.assertEqual([k for _l, k, _n in sports_data.queue_line(self.now)], [SPORTS_KIND_EVENT, SPORTS_KIND_ESPN_SEARCH])

    def test_the_cut_notice_promises_another_ask_only_while_a_team_will_be_asked(self):
        from types import SimpleNamespace
        from app import sports_view
        cut = SimpleNamespace(kind='round', target=f'round:{LEAGUE_ID}:2099:9', outcome='capped', last_at=self.now,
                              next_due_at=None, row_count=50, dropped_count=0)
        team = SimpleNamespace(kind=SPORTS_KIND_TEAM_NEXT, target=f'teamnext:{LEAGUE_ID}:101', outcome=SPORTS_FETCH_OK,
                               last_at=self.now, next_due_at=None, row_count=1, dropped_count=0)
        stopped = sports_view._cut_notice([cut, team], {}, 'game', 'games', {}, self.now)[2]
        self.assertIn('asked 1 team for its next game', stopped)
        self.assertNotIn('asked again', stopped)
        team.next_due_at = self.now + timedelta(days=1)
        self.assertIn('Each is asked again', sports_view._cut_notice([cut, team], {}, 'game', 'games', {}, self.now)[2])

    def test_a_team_next_answer_stops_asking_while_espn_covers_the_league(self):
        db.session.add(SportsFetch(target=f'teamnext:{LEAGUE_ID}:101', kind=SPORTS_KIND_TEAM_NEXT,
                                   league_id=self.league_id, next_due_at=self.now))
        db.session.add(SportsFetch(target=f'round:{LEAGUE_ID}:2099:9', kind='round', league_id=self.league_id,
                                   outcome='capped', last_at=self.now))
        db.session.commit()
        self.tsdb.games[7009] = game(7009, 'Los Angeles Kings', 'Winnipeg Jets', '2099-03-03T00:00:00',
                                     home_id=101, away_id=102)
        row = SportsFetch.query.filter_by(target=f'teamnext:{LEAGUE_ID}:101').first()
        answer = sports_data._call_for(SPORTS_KIND_TEAM_NEXT, row.target, LEAGUE_ID)
        sports_data._apply_answer(row.id, answer, sports_data._settings(), self.now)
        row = SportsFetch.query.filter_by(target=f'teamnext:{LEAGUE_ID}:101').first()
        self.assertEqual(row.outcome, SPORTS_FETCH_OK)
        self.assertIsNone(row.next_due_at)
        event = SportsEvent.query.filter_by(tsdb_id=7009).first()
        self.assertEqual((event.found_by, event.found_via), (SPORTS_KIND_TEAM_NEXT, row.target))


def _net(name, kind='TV', market='National'):
    return {'name': name, 'kind': kind, 'market': market}


class NetworkWordsTests(unittest.TestCase):
    """A game's stored networks in words (dev/changelog/2091, mockup 104): TV and streaming,
    national first, then each team's own on a line of its own; radio never."""

    def words(self, nets):
        return sports_espn.network_words(json.dumps(nets), 'Philadelphia Flyers', 'Detroit Red Wings')

    def test_national_first_then_home_and_away_each_on_its_own_line_and_no_radio(self):
        w = self.words([_net('NBC Sports Phil', market='Home'), _net('97.5 The Fanatic', 'Radio', 'Home'),
                        _net('ESPN+', 'Streaming'), _net('DSN', market='Away'), _net('Scripps Sports', market='Away')])
        self.assertEqual(w['national'], 'ESPN lists it on ESPN+')
        self.assertEqual(w['local'], ['Home: NBC Sports Phil', 'Away: DSN, Scripps Sports'])
        self.assertNotIn('Fanatic', json.dumps(w))
        self.assertIn('Philadelphia Flyers (home): NBC Sports Phil', w['tip'])
        self.assertIn('Detroit Red Wings (away): DSN, Scripps Sports', w['tip'])
        self.assertIn('not one of your channels', w['tip'])

    def test_tv_comes_before_streaming_inside_a_market(self):
        w = self.words([_net('ESPN+', 'Streaming'), _net('ABC'), _net('Hulu', 'Streaming'), _net('ESPN')])
        self.assertEqual(w['nat'], ['ABC', 'ESPN', 'ESPN+', 'Hulu'])
        self.assertEqual(w['national'], 'ESPN lists it on ABC, ESPN, ESPN+ and Hulu')
        self.assertEqual(w['local'], [])

    def test_local_networks_only(self):
        w = self.words([_net('MSG2', market='Home'), _net('MSGSN', market='Home')])
        self.assertEqual((w['national'], w['local']), ('ESPN lists local networks only', ['Home: MSG2, MSGSN']))

    def test_radio_alone_or_nothing_says_nothing(self):
        self.assertIsNone(self.words([_net('WIP', 'Radio')]))
        self.assertIsNone(self.words([]))
        self.assertIsNone(sports_espn.network_words('not json'))

    def test_a_market_espn_has_not_used_before_is_shown_with_the_national_ones(self):
        self.assertEqual(self.words([_net('Peacock', 'Streaming', 'Regional')])['nat'], ['Peacock'])


class NetworkPageTests(EspnCase):
    """ESPN's networks on a game's row, in Channel it would use and on Every league, as words that
    never pick a channel (dev/changelog/2091)."""

    def setUp(self):
        super().setUp()
        self.league_id = self.follow()
        start = (datetime.utcnow() + timedelta(days=1)).replace(microsecond=0)
        self.tsdb_event(7001, 101, 'Los Angeles Kings', 102, 'Winnipeg Jets', start, self.league_id)
        db.session.add(SportsSourceGame(
            source='espn', source_id='1', league_id=self.league_id, start_at=start, name='Jets at Kings',
            home_name='Los Angeles Kings', away_name='Winnipeg Jets', state=SOURCE_GAME_SCHEDULED,
            state_seen_at=start, first_seen=start, last_seen=start, tsdb_event_id=7001,
            networks=json.dumps([_net('ESPN+', 'Streaming'), _net('FanDuel Sports Network West', market='Home'),
                                 _net('TSN3', market='Away'), _net('Sportsnet 650', 'Radio', 'Away')])))
        db.session.commit()
        self.event_id = SportsEvent.query.filter_by(tsdb_id=7001).one().id

    def row(self, url):
        page = self.page(url)
        start = page.index(f'data-event="{self.event_id}"')
        return page[start:page.index('class="row-check', start)]

    def test_the_row_shows_them_under_the_venue_home_and_away_each_on_a_wrapping_line(self):
        row = self.row(f'/sports/{self.league_id}')
        self.assertIn('<div class="row-sub ev-net tip-plain"', row)
        self.assertIn('>ESPN lists it on ESPN+</div>', row)
        self.assertIn('<div class="row-sub ev-net">Home: FanDuel Sports Network West</div>', row)
        self.assertIn('<div class="row-sub ev-net">Away: TSN3</div>', row)
        self.assertNotIn('Sportsnet 650', row)

    def test_every_league_shows_them_too(self):
        self.assertIn('>ESPN lists it on ESPN+</div>', self.row('/sports'))

    def test_espn_off_for_the_league_or_everywhere_shows_none(self):
        db.session.get(SportsLeague, self.league_id).espn_enabled = False
        db.session.commit()
        self.assertNotIn('ev-net', self.row(f'/sports/{self.league_id}'))
        db.session.get(SportsLeague, self.league_id).espn_enabled = True
        db.session.commit()
        self.t.sandbox_config({'sports_data': {'espn_enabled': False}, 'sync': {'epg_days_ahead': 3}})
        self.assertNotIn('ev-net', self.row(f'/sports/{self.league_id}'))

    def test_channel_it_would_use_carries_them_beside_its_answer(self):
        body = self.client.get(f'/api/sports/events/{self.event_id}/channel-now').get_json()
        self.assertEqual(body['networks']['nat'], ['ESPN+'])
        self.assertEqual(body['networks']['local'], ['Home: FanDuel Sports Network West', 'Away: TSN3'])
        self.assertIsNone(body['record'].get('channel'), 'a network never picks a channel')

    def test_one_query_for_every_game_on_the_page(self):
        events = SportsEvent.query.all()
        league = db.session.get(SportsLeague, self.league_id)
        from tests.support.iocount import IOCounter, all_engines
        with IOCounter(all_engines()) as counter:
            got = sports_espn.networks_for(events, {league.id: league}, sports_data.load_config())
        self.assertEqual(set(got), {self.event_id})
        self.assertEqual(counter.queries, 1)


if __name__ == '__main__':
    unittest.main()
