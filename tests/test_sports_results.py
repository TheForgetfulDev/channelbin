"""Results and tables on the Up next channels (app/sports_results.py, dev/changelog/2369): reading a
finished event's score or finishing order from TheSportsDB's answers, asking for one still missing, a
soccer league's table, and the switch that is the only way a score is ever shown.

The client runs over real HTTP against tests/support/fake_sportsdb.py, all made up. Throwaway temp
SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sports_results
"""
import json
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.fake_sportsdb import FIELD_LEAGUE_ID, LEAGUE_ID, FakeSportsDB, game, race  # noqa: E402

from app import db, sports_data, sports_results as sr, sports_screen as ss, sports_up_next as un  # noqa: E402
from app.database import (SPORTS_FETCH_CAPPED_PAST, SPORTS_FETCH_OK, SPORTS_FETCH_REFUSED, SPORTS_KIND_ROUND,  # noqa: E402
                          SportsEvent, SportsFetch, SportsFollow, SportsLeague, SportsState)

NOW = datetime(2099, 3, 2, 12, 0)
H = timedelta(hours=1)
TABLE = ('1\t/A. Harlow\t\t/Northgate Racing\t\t/01:33:22.1044\t\n2\t/M. Teixeira\t\t/Scuderia Vento\t\t/+4.110\n'
         '3\t/J. Lindqvist\t\t/Northgate Racing\t\t/1 lap\nStandings\n1\t/Someone Else\t/A Team\t/200\n')


def iso(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S')


class ReadTests(unittest.TestCase):
    def test_a_running_score_is_never_read(self):
        row = {'intHomeScore': '1', 'intAwayScore': '0', 'strResult': TABLE}
        for status in ('2H', 'HT', 'NS', '', None, 'Q4'):
            self.assertEqual(sr.result_fields({**row, 'strStatus': status}, True), {}, status)
            self.assertEqual(sr.result_fields({**row, 'strStatus': status}, False), {}, status)
        for status in ('FT', 'AOT', 'AP', 'AET', 'PEN', 'Match Finished'):
            self.assertEqual(sr.result_fields({**row, 'strStatus': status}, True), {'home_score': 1, 'away_score': 0}, status)

    def test_a_finished_game_with_half_a_score_gives_none(self):
        self.assertEqual(sr.result_fields({'strStatus': 'FT', 'intHomeScore': '2', 'intAwayScore': None}, True), {})

    def test_the_finishing_order_from_a_table_stops_at_its_end(self):
        self.assertEqual(sr.read_race(TABLE), {'winner': 'A. Harlow', 'rows': [
            [1, 'A. Harlow', 'Northgate Racing', '1:33:22.104'], [2, 'M. Teixeira', 'Scuderia Vento', '+4.110'],
            [3, 'J. Lindqvist', 'Northgate Racing', '1 lap']]})

    def test_a_table_with_grid_place_and_car_number(self):
        text = '1\t1\t2\tJ. Doe\tA Racing\tMake\t200\t156\tRunning\t75\n2\t7\t41\tS. Roe\tB Team\tMake\t200\t0\tRunning\t40'
        self.assertEqual(sr.read_race(text)['rows'], [[1, 'J. Doe', 'A Racing', ''], [2, 'S. Roe', 'B Team', '']])

    def test_ten_rows_at_most(self):
        self.assertEqual(len(sr.read_race('\n'.join(f'{n}\tDriver {n}\tTeam' for n in range(1, 21)))['rows']), 10)

    def test_prose_gives_a_winner_only_when_it_opens_with_one(self):
        self.assertEqual(sr.read_race('Jane van Doe won the Big Race at Somewhere.'), {'winner': 'Jane van Doe', 'rows': []})
        for text in ('The race was held on Sunday. Jane Doe won it.', 'The team won twice.', 'In the end Jane Doe won.',
                     '', None, 5):
            self.assertEqual(sr.read_race(text), {}, text)


class Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.fake = FakeSportsDB()
        self.addCleanup(self.fake.stop)
        patcher = patch.object(sports_data, 'BASE_URL', self.fake.base_url)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.switch(True)
        self.ball = self.league(LEAGUE_ID, 'Pretend League', 'Ice Hockey')
        self.racing = self.league(FIELD_LEAGUE_ID, 'Pretend Racing', 'Motorsport')
        self._n = 0

    def switch(self, on, enabled=True):
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}, 'integrations': {
            'output_feed': {'enabled': enabled, 'up_next_results': on, 'reserve_seconds': 0}}})

    def cfg(self):
        from app.config import load_config
        return load_config()

    def league(self, tsdb_id, name, sport):
        lg = SportsLeague(tsdb_id=tsdb_id, name=name, sport=sport, match_terms='[]', current_season='2099')
        db.session.add(lg)
        db.session.flush()
        db.session.add(SportsFollow(league_id=lg.id, team_tsdb_id=0, rule_id=0))
        db.session.commit()
        return lg

    def event(self, league, start, *, field=False, home='Ironvale Bears', away='Harborview Gulls', ids=(101, 102), name=None, **kw):
        self._n += 1
        ev = SportsEvent(tsdb_id=7000 + self._n, league_id=league.id, name=name or f'Grand Prix {self._n}', season='2099',
                         round=9, home_team_id=0 if field else ids[0], away_team_id=0 if field else ids[1],
                         home_name=None if field else home, away_name=None if field else away,
                         start_at=start, local_date=start.date(), **kw)
        db.session.add(ev)
        db.session.commit()
        return ev

    def rotation(self, league_id=un.EVERYTHING, now=NOW):
        number = un.set_up_next(league_id, True)
        return un.rotations(un.channels(number=number), now, self.cfg())[number]

    def tick(self, now):
        db.session.expire_all()
        out = sports_data.tick(now=now)
        db.session.expire_all()
        return out

    def calls(self):
        return [c[0] for c in self.fake.calls]


class PagesTests(Case):
    def test_off_no_score_reaches_a_page(self):
        self.switch(False)
        self.event(self.ball, NOW - 20 * H, home_score=3, away_score=1)
        self.event(self.racing, NOW - 20 * H, field=True, race_result=json.dumps(sr.read_race(TABLE)))
        self.event(self.ball, NOW + 3 * H)
        for which in (un.EVERYTHING, self.ball.id, self.racing.id):
            said = repr(self.rotation(which))
            for word in ('3 - 1', '1 - 3', 'Harlow', 'results', 'Last race'):
                self.assertNotIn(word, said)

    def test_only_the_word_true_turns_it_on(self):
        for value in (None, 'false', 'yes', 1, False):
            self.assertFalse(sr.results_on({'integrations': {'output_feed': {'up_next_results': value}}}), value)
        from app.config import _DEFAULTS
        self.assertFalse(sr.results_on(_DEFAULTS))

    def test_results_follow_the_games_newest_first_away_score_first(self):
        self.event(self.ball, NOW - 40 * H, home_score=5, away_score=0)
        self.event(self.ball, NOW - 20 * H, home_score=3, away_score=1)
        self.event(self.ball, NOW - 24 * 9 * H, home_score=9, away_score=9)
        self.event(self.racing, NOW - 30 * H, field=True, race_result=json.dumps({'winner': 'Jo Roe', 'rows': []}))
        self.event(self.ball, NOW + 3 * H)
        coming, done = self.rotation().pages
        self.assertEqual((coming.title, done.title), ('Coming up', 'Latest results'))
        self.assertEqual([(s.right, s.league) for s in done.stripes],
                         [('1 - 3', 'Pretend League'), ('Jo Roe won', 'Pretend Racing'), ('0 - 5', 'Pretend League')])
        self.assertTrue(all(s.score for s in done.stripes))
        self.assertEqual(done.stripes[0].when, 'Yesterday')
        own = self.rotation(self.ball.id).pages
        self.assertEqual([p.layout for p in own], [ss.LAYOUT_SCREEN, ss.LAYOUT_STRIPES])
        self.assertEqual((own[1].kicker, [s.mark for s in own[1].stripes]), ('Latest results', [None, None]))

    def test_the_list_of_every_league_holds_the_newest_sixteen(self):
        for n in range(20):
            self.event(self.ball, NOW - (10 + n) * H, home_score=n, away_score=0)
        pages = self.rotation().pages
        self.assertEqual(pages[0].state, ss.STATE_NONE)
        self.assertEqual([len(p.stripes) for p in pages[1:]], [8, 8])
        self.assertEqual([len(p.stripes) for p in self.rotation(self.ball.id).pages[1:]], [8, 8, 4])

    def test_a_game_that_ended_early_is_a_result_and_not_on_now(self):
        self.event(self.ball, NOW - 2 * H, home_score=3, away_score=1)
        pages = self.rotation().pages
        self.assertEqual([p.layout for p in pages], [ss.LAYOUT_SCREEN, ss.LAYOUT_STRIPES])
        self.switch(False)
        page, = self.rotation().pages
        self.assertEqual(page.stripes[0].when, 'On now')

    def test_a_game_listed_twice_with_one_final_score_is_only_a_result(self):
        self.event(self.ball, NOW - 2 * H)
        self.event(self.ball, NOW - 2 * H, home='Harborview Gulls', away='Ironvale Bears', ids=(102, 101), home_score=1,
                   away_score=3)
        self.assertEqual([p.layout for p in self.rotation(self.ball.id).pages], [ss.LAYOUT_SCREEN, ss.LAYOUT_STRIPES])
        self.assertEqual(self.rotation(self.ball.id).pages[0].state, ss.STATE_NONE)

    def test_a_race_still_on_is_not_the_last_race(self):
        self.event(self.racing, NOW - 24 * 14 * H, field=True, name='Before It')
        self.event(self.racing, NOW - 5 * H, field=True, name='Long One')
        with patch('app.sports_feed.FIELD_LENGTH', 8 * H):
            on, last = self.rotation(self.racing.id).pages
        self.assertEqual((on.words.kicker, on.game.name, last.title), ('On now', 'Long One', 'Before It'))

    def test_a_team_follow_shows_only_its_results(self):
        SportsFollow.query.filter_by(league_id=self.ball.id).update({'team_tsdb_id': 101})
        db.session.commit()
        self.event(self.ball, NOW - 20 * H, home_score=3, away_score=1)
        self.event(self.ball, NOW - 21 * H, home_score=8, away_score=7, ids=(201, 202), home='Comets', away='Panthers')
        self.assertEqual([s.right for s in self.rotation(self.ball.id).pages[1].stripes], ['1 - 3'])

    def test_a_result_of_the_other_shape_draws_no_stripe(self):
        """dev/docs/BUGS.md 2026-12-28 (a result of the other shape): an event TheSportsDB gave teams, or
        took them from, after its result was read drew "None - None" or stopped every page."""
        self.event(self.ball, NOW - 20 * H, race_result=json.dumps({'winner': 'Jo Roe', 'rows': []}))
        self.event(self.racing, NOW - 20 * H, field=True, home_score=3, away_score=1)
        self.event(self.ball, NOW - 30 * H, home_score=3, ids=(201, 202), home='Comets', away='Panthers')
        self.assertEqual(self.rotation().pages[1:], ())
        self.event(self.ball, NOW - 40 * H, home_score=3, away_score=1)
        self.assertEqual([s.right for s in self.rotation().pages[1].stripes], ['1 - 3'])

    def test_a_result_listed_twice_is_one_stripe(self):
        self.event(self.ball, NOW - 20 * H, home_score=3, away_score=1)
        self.event(self.ball, NOW - 20 * H, home='Harborview Gulls', away='Ironvale Bears', ids=(102, 101), home_score=1, away_score=3)
        self.assertEqual(len(self.rotation(self.ball.id).pages[1].stripes), 1)

    def test_the_last_race_is_on_its_own_channel_however_old_and_never_twice(self):
        old = NOW - 24 * 20 * H
        self.event(self.racing, old, field=True, race_result=json.dumps(sr.read_race(TABLE)))
        self.event(self.racing, NOW - 24 * 2 * H, field=True, name='Grand Prix Practice 1')
        self.assertEqual(self.rotation().pages[1:], ())
        nothing, page = self.rotation(self.racing.id).pages
        self.assertEqual((page.layout, page.kicker, page.note, len(page.rows)), (ss.LAYOUT_RACE, 'Last race', '', 3))
        self.event(self.racing, NOW - 24 * 3 * H, field=True, race_result=json.dumps({'winner': 'Jo Roe', 'rows': []}))
        _nothing, page = self.rotation(self.racing.id).pages
        self.assertIn('Jo Roe won.', page.note)

    def test_a_race_with_no_result_listed_says_so(self):
        self.event(self.racing, NOW - 24 * H, field=True)
        self.assertEqual(self.rotation().pages[1:], ())
        self.assertIn('has not listed', self.rotation(self.racing.id).pages[1].note)

    def test_the_teams_of_a_result_and_a_table_want_their_badges(self):
        self.ball.sport = 'Soccer'
        self.ball.standings = json.dumps([[1, 555, 'Ironvale', 1, 1, 0, 0, 2, 0, 3, 'W']])
        self.event(self.ball, NOW - 20 * H, home_score=3, away_score=1)
        un.set_up_next(self.ball.id, True)
        self.assertEqual(un.team_ids(NOW, self.cfg()), {101, 102, 555})
        self.switch(False)
        self.assertEqual(un.team_ids(NOW, self.cfg()), set())
        self.assertEqual(self.rotation(self.ball.id).pages[1:], ())


class StoreTests(Case):
    def store(self, row):
        parsed, why = sports_data.parse_event(row, LEAGUE_ID)
        self.assertEqual(why, '')
        found = SportsFetch(kind=SPORTS_KIND_ROUND, target='round:x')
        sports_data._store_parsed(self.ball, [parsed], NOW, found)
        db.session.commit()
        return SportsEvent.query.filter_by(tsdb_id=88).one()

    def test_an_answer_stores_a_final_score_and_a_later_one_without_it_keeps_it(self):
        when = iso(NOW - 5 * H)
        ev = self.store(game(88, 'Bears', 'Gulls', when, status='2H', intHomeScore='1', intAwayScore='0'))
        self.assertIsNone(ev.home_score)
        ev = self.store(game(88, 'Bears', 'Gulls', when, status='FT', intHomeScore='4', intAwayScore='2'))
        self.assertEqual((ev.home_score, ev.away_score), (4, 2))
        ev = self.store(game(88, 'Bears', 'Gulls', when, status='FT', intHomeScore=None, intAwayScore=None))
        self.assertEqual((ev.home_score, ev.away_score), (4, 2))


class AskTests(Case):
    def setUp(self):
        super().setUp()
        self.row = SportsFetch(target=f'round:{LEAGUE_ID}:2099:9', kind=SPORTS_KIND_ROUND, league_id=self.ball.id,
                               outcome=SPORTS_FETCH_OK, last_at=NOW - 40 * H, next_due_at=None)
        db.session.add(self.row)
        db.session.commit()

    def answer(self, ev, **kw):
        self.fake.rounds[(LEAGUE_ID, '2099', 9)] = [game(ev.tsdb_id, ev.home_name, ev.away_name, iso(ev.start_at),
                                                         home_id=101, away_id=102, **kw)]

    def test_off_no_extra_call_is_made(self):
        ev = self.event(self.ball, NOW - 5 * H)
        self.answer(ev)
        un.set_up_next(self.ball.id, True)
        for on, enabled in ((False, True), (True, False)):
            self.switch(on, enabled)
            self.assertEqual(self.tick(NOW), 'idle')
        self.switch(True)
        un.set_up_next(self.ball.id, False)
        self.assertEqual(self.tick(NOW), 'idle')
        self.assertEqual(self.calls(), [])

    def test_a_missing_result_is_asked_for_by_its_round_then_at_longer_waits_then_no_more(self):
        ev = self.event(self.ball, NOW - 5 * H)
        self.answer(ev)
        un.set_up_next(self.ball.id, True)
        now, asked = NOW, []
        while now < NOW + 160 * H:
            before = len(self.fake.calls_to('eventsround'))
            self.tick(now)
            if len(self.fake.calls_to('eventsround')) > before and SportsEvent.query.get(ev.id).result_tries > len(asked):
                asked.append(now)
            now += H / 2
        self.assertEqual(len(asked), len(sr.WAITS))
        self.assertEqual([b - a for a, b in zip(asked, asked[1:])], list(sr.WAITS[:-1]))

    def test_asking_for_an_old_round_reads_no_round_since(self):
        """Its answer set off a read of the next round, and that one's of the one after it."""
        ev = self.event(self.ball, NOW - 100 * H)
        self.answer(ev)
        for n in (10, 11):
            db.session.add(SportsFetch(target=f'round:{LEAGUE_ID}:2099:{n}', kind=SPORTS_KIND_ROUND, row_count=3,
                                       league_id=self.ball.id, outcome=SPORTS_FETCH_OK, last_at=NOW - 9 * H))
        db.session.commit()
        un.set_up_next(self.ball.id, True)
        for n in range(4):
            self.tick(NOW + n * H / 4)
        self.assertEqual([c[1]['r'] for c in self.fake.calls_to('eventsround')], ['9'])

    def test_a_result_that_comes_is_stored_and_shown(self):
        ev = self.event(self.ball, NOW - 5 * H)
        self.answer(ev, status='FT', intHomeScore='4', intAwayScore='2')
        un.set_up_next(un.EVERYTHING, True)
        self.assertEqual(self.tick(NOW), SPORTS_FETCH_OK)
        self.assertEqual(self.rotation().pages[-1].stripes[0].right, '2 - 4')
        self.assertEqual(sr.missing(self.cfg(), NOW + 3 * H), [])

    def test_a_cut_round_is_asked_for_by_the_game(self):
        self.row.outcome = SPORTS_FETCH_CAPPED_PAST
        ev = self.event(self.ball, NOW - 5 * H)
        self.fake.games[str(ev.tsdb_id)] = game(ev.tsdb_id, 'B', 'G', iso(ev.start_at), status='AOT', intHomeScore='4',
                                                intAwayScore='3')
        un.set_up_next(self.ball.id, True)
        self.tick(NOW)
        self.assertEqual(self.calls(), ['lookupevent'])
        self.assertEqual(SportsEvent.query.get(ev.id).home_score, 4)

    def test_what_is_not_asked_for(self):
        un.set_up_next(self.ball.id, True)
        self.event(self.ball, NOW - 3 * H)                          # not over yet
        self.event(self.ball, NOW - 24 * 8 * H)                     # older than a week
        self.event(self.ball, NOW - 6 * H, postponed=True)
        self.event(self.ball, NOW - 6 * H, home_score=0, away_score=0)
        self.event(self.racing, NOW - 6 * H, field=True)            # its league's channel is off
        self.assertEqual(sr.missing(self.cfg(), NOW), [])

    def test_the_list_of_every_league_asks_for_its_newest_sixteen_only(self):
        for n in range(20):
            self.event(self.ball, NOW - (6 + n) * H)
        un.set_up_next(un.EVERYTHING, True)
        self.assertEqual(len(sr.missing(self.cfg(), NOW)), 16)
        un.set_up_next(self.ball.id, True)
        self.assertEqual(len(sr.missing(self.cfg(), NOW)), 20)

    def test_the_schedule_goes_first(self):
        self.event(self.ball, NOW - 5 * H)
        un.set_up_next(self.ball.id, True)
        db.session.add(SportsFetch(target=f'league:{LEAGUE_ID}', kind='league', league_id=self.ball.id, next_due_at=NOW - H))
        db.session.commit()
        self.tick(NOW)
        self.assertEqual(self.calls(), ['lookupleague'])


class LeagueCallTests(Case):
    def soccer(self):
        self.ball.sport = 'Soccer'
        db.session.commit()
        un.set_up_next(self.ball.id, True)

    def row(self, rank):
        return {'intRank': str(rank), 'idTeam': str(100 + rank), 'strTeam': f'Team {rank}', 'strForm': 'WWDLW',
                'intPlayed': '5', 'intWin': '3', 'intDraw': '1', 'intLoss': '1', 'intGoalsFor': '9', 'intGoalsAgainst': '4',
                'intPoints': '10'}

    def test_a_soccer_table_is_read_twice_a_day_and_drawn(self):
        self.soccer()
        self.fake.tables[LEAGUE_ID] = [self.row(2), self.row(1), {'intRank': '3'}]
        self.assertEqual(self.tick(NOW), SPORTS_FETCH_OK)
        self.assertEqual(self.fake.calls[0][:2], ('lookuptable', {'l': str(LEAGUE_ID), 's': '2099'}))
        page = self.rotation(self.ball.id).pages[-1]
        self.assertEqual([(r.place, r.side.name, r.numbers, r.form) for r in page.rows],
                         [(n, f'Team {n}', (5, 3, 1, 1, '9-4', 10), 'WWDLW') for n in (1, 2)])
        self.assertEqual(self.tick(NOW + 6 * H), 'idle')
        self.assertEqual(self.tick(NOW + 13 * H), SPORTS_FETCH_OK)
        self.assertGreater(SportsState.query.one().next_call_at, NOW + 13 * H, 'it counts toward the pace')

    def test_no_table_is_an_empty_body_and_not_a_failure(self):
        self.soccer()
        self.assertEqual(self.tick(NOW), SPORTS_FETCH_OK)
        self.assertIsNone(self.ball.standings)
        self.assertEqual(len(self.rotation(self.ball.id).pages), 1)

    def test_a_failure_keeps_the_table_and_waits(self):
        self.soccer()
        self.ball.standings = json.dumps([[1, 5, 'Kept', 1, 1, 0, 0, 2, 0, 3, 'W']])
        db.session.commit()
        self.fake.fault = 'not_json'
        self.assertEqual(self.tick(NOW), SPORTS_FETCH_REFUSED)
        self.assertIn('Kept', self.ball.standings)
        self.assertEqual(self.tick(NOW + H / 2), 'idle')

    def test_an_answer_that_cannot_be_stored_keeps_the_pace(self):
        self.soccer()
        self.fake.tables[LEAGUE_ID] = [self.row(1)]
        with patch.object(sr, 'read_table', side_effect=RuntimeError('boom')), self.assertLogs('app.sports_results', 'ERROR'):
            self.assertEqual(self.tick(NOW), SPORTS_FETCH_REFUSED)
        self.assertGreater(SportsState.query.one().next_call_at, NOW)
        self.assertGreater(self.ball.facts_next_at, NOW)

    def test_a_series_with_no_race_stored_asks_for_its_last_one(self):
        un.set_up_next(self.racing.id, True)
        self.fake.past_event[FIELD_LEAGUE_ID] = [race(99, 'Season Finale', iso(NOW - 24 * 40 * H), strStatus='FT', strResult=TABLE)]
        self.assertEqual(self.tick(NOW), SPORTS_FETCH_OK)
        self.assertEqual(self.calls(), ['eventspastleague'])
        self.assertEqual(self.rotation(self.racing.id).pages[-1].title, 'Season Finale')
        self.assertEqual(self.tick(NOW + H), 'idle')

    def test_retention_keeps_each_series_last_race_while_the_switch_is_on(self):
        settings = sports_data._settings(self.cfg())
        last = self.event(self.racing, NOW - 24 * 40 * H, field=True, race_result=json.dumps({'winner': 'Jo Roe', 'rows': []}))
        self.event(self.racing, NOW - 24 * 47 * H, field=True)
        self.event(self.ball, NOW - 24 * 40 * H)
        sports_data._state()
        sports_data._prune(settings, NOW)
        self.assertEqual([e.id for e in SportsEvent.query.all()], [last.id])
        self.switch(False)
        sports_data._prune(settings, NOW)
        self.assertEqual(SportsEvent.query.count(), 0)


class SwitchPageTests(Case):
    def test_the_iptv_output_page_and_settings_show_the_switch_as_it_is(self):
        for on in (False, True):
            self.switch(on)
            for url, path in (('/iptv-output?tab=settings', 'data-setting-path'), ('/settings', '')):
                text = self.t.client.get(url).get_data(as_text=True)
                self.assertIn('integrations.output_feed.up_next_results', text, url)
                self.assertIn('spoils a game you have not watched', text)
                if path:
                    box = text[text.index(f'{path}="integrations.output_feed.up_next_results"'):]
                    self.assertEqual(' checked' in box[:box.index('>')], on)


class MigrationTests(unittest.TestCase):
    def test_it_adds_the_columns_once_and_keeps_the_rows(self):
        from app.migrations import _m210_sports_results
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript('CREATE TABLE sports_events (id INTEGER PRIMARY KEY); CREATE TABLE sports_leagues (id INTEGER PRIMARY KEY);'
                           'INSERT INTO sports_events VALUES (1); INSERT INTO sports_leagues VALUES (1);')
        for _ in range(2):
            _m210_sports_results(conn, conn.cursor())
        self.assertEqual(conn.execute('SELECT home_score, away_score, race_result, result_tries, result_next_at '
                                      'FROM sports_events').fetchall(), [(None, None, None, 0, None)])
        self.assertEqual(conn.execute('SELECT standings, facts_next_at FROM sports_leagues').fetchall(), [(None, None)])


if __name__ == '__main__':
    unittest.main()
