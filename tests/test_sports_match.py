"""Matching TheSportsDB's events to guide rows (app/sports_match.py, dev/docs/DESIGN-sports-data.md 6, 7, 9).

Every case is a shape measured in the real guide (dev/docs/sports-data-investigation.md and design 6.3,
6.7), with made-up leagues and teams: nothing received from TheSportsDB ships (design 13). Throwaway temp
SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sports_match
"""
import json
import os
import sys
import unittest
from unittest import mock
from datetime import date, datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_epg_entry  # noqa: E402
from tests.support.seed import stream_of as _stream_of  # noqa: E402

from app import admission, db, sports_data, sports_match, sports_skips, sports_times  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    EPGEntry, SPORTS_AIRING_FIRST, SPORTS_KIND_EVENT, SPORTS_AIRING_REPLAY, SPORTS_AIRING_UNKNOWN, SPORTS_MATCH_STRONG, SPORTS_MATCH_WEAK,
    SportsEvent, SportsFetch, SportsLeague, SportsLeagueCategory, SportsMatch, SportsState, SportsTeam,
)

NOW = datetime(2099, 11, 8, 12, 0)
KICKOFF = datetime(2099, 11, 8, 18, 0)


class MatchCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.account = make_account()
        self.football = self.league(9001, 'Pretend Football League', ['Pretend Football League', 'PFL'])
        self.hockey = self.league(9002, 'Pretend Hockey League', ['Pretend Hockey League', 'PHL'])
        self.teams = {}
        for tid, full, nick in ((1, 'Harborview Gulls', 'Gulls'), (2, 'Ironvale Bears', 'Bears'),
                                (3, 'Northgate Panthers', 'Panthers'), (4, 'Saint-Rémy Comets', 'Comets'),
                                (5, 'Metro City Giants', 'Giants'), (6, 'Metro City Jets', 'Jets'),
                                (11, 'Harborview Lightning', 'Lightning'), (12, 'Ironvale Blackhawks', 'Blackhawks'),
                                (13, 'Northgate Panthers', 'Panthers')):
            self.teams[tid] = full
            city = full[:-len(nick)].strip()
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full, nick]), city=city,
                                      last_looked_up=NOW))
        db.session.commit()
        self._channels = 0

    def league(self, tsdb_id, name, terms, **kw):
        league = SportsLeague(tsdb_id=tsdb_id, name=name, match_terms=json.dumps(terms), **kw)
        db.session.add(league)
        db.session.commit()
        return league

    def game(self, home, away, start=KICKOFF, league=None, **kw):
        league = league or self.football
        event = SportsEvent(tsdb_id=kw.pop('tsdb_id', None) or (SportsEvent.query.count() + 100),
                            league_id=league.id, name=f'{self.teams[home]} vs {self.teams[away]}',
                            home_team_id=home, away_team_id=away, home_name=self.teams[home],
                            away_name=self.teams[away], start_at=start,
                            local_date=kw.pop('local_date', (start or KICKOFF).date()), **kw)
        db.session.add(event)
        db.session.commit()
        return event

    def race(self, name, start, local_date, league):
        event = SportsEvent(tsdb_id=SportsEvent.query.count() + 500, league_id=league.id, name=name,
                            start_at=start, local_date=local_date)
        db.session.add(event)
        db.session.commit()
        return event

    def channel(self, name=None, category=None):
        self._channels += 1
        return make_channel(self.account, name=name or f'Local {self._channels}', category_name=category)

    def row(self, title, start=KICKOFF, sub_title=None, minutes=180, channel=None, description=None, **kw):
        channel = channel or self.channel()
        entry = make_epg_entry(channel, title=title, sub_title=sub_title, start_time=start,
                               duration_minutes=minutes, description=description, **kw)
        db.session.commit()
        return channel, entry

    def run_match(self, now=NOW):
        note = sports_match.run(now=now, pause=0)
        db.session.expire_all()
        return note

    def matches(self, event, **kw):
        return SportsMatch.query.filter_by(event_id=event.id, **kw).order_by(SportsMatch.program_start_time).all()

    def trust(self, league):
        league.trust_sample, league.trust_agreed = 30, 30
        db.session.commit()


class StateInParenthesesTests(MatchCase):
    """A school TheSportsDB spells with a state's postal code in parentheses is the same school
    with the state spelled out (dev/docs/BUGS.md 2026-11-20: `Miami (OH)` and `Miami (Ohio) at Kent
    State`)."""

    def setUp(self):
        super().setUp()
        for tid, full, nick in ((21, 'Harbor (OH)', 'Herons'), (22, 'Harbor (FL)', 'Storm'), (23, 'Ironvale State', 'Owls')):
            self.teams[tid] = full
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full, nick]),
                                      last_looked_up=NOW))
        db.session.commit()

    def test_the_spellings(self):
        from app.us_states import state_spellings
        self.assertEqual(state_spellings('Harbor (OH)'), ['Harbor (OH)', 'Harbor (Ohio)'])
        self.assertEqual(state_spellings('Harbor (Ohio)'), ['Harbor (Ohio)', 'Harbor (OH)'])
        self.assertEqual(state_spellings('Harbor (Fla.)'), ['Harbor (Fla.)', 'Harbor (FL)', 'Harbor (Florida)'])
        for name in ('Ohio State', 'Washington', 'Harbor (Women)', 'Harbor', ''):
            self.assertEqual(state_spellings(name), [name], name)

    def test_the_state_spelled_out_matches_and_the_other_state_does_not(self):
        game = self.game(23, 21)
        other = self.game(23, 22, start=KICKOFF + timedelta(days=7), tsdb_id=991)
        self.row('PFL Football', sub_title='Harbor (Ohio) at Ironvale State')
        self.row('PFL Football', sub_title='Harbor (Fla.) at Ironvale State', start=KICKOFF + timedelta(days=7))
        self.run_match()
        self.assertEqual([m.program_sub_title for m in self.matches(game)], ['Harbor (Ohio) at Ironvale State'])
        self.assertEqual([m.program_sub_title for m in self.matches(other)], ['Harbor (Fla.) at Ironvale State'])


class LocalStationTests(MatchCase):
    """How NBC, CBS and FOX stations list a regional game, measured 2026-11-07 (design 6.7)."""

    def test_a_game_named_in_the_sub_title_matches_strong(self):
        event = self.game(2, 1)
        self.row('PFL Football ᴸᶦᵛᵉ', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertEqual(m.airing, SPORTS_AIRING_FIRST)
        self.assertIn('both teams by name', m.reason)
        self.assertEqual(m.program_title, 'PFL Football')

    def test_a_generic_row_does_not_match(self):
        event = self.game(2, 1)
        self.row('PFL Football ᴸᶦᵛᵉ', description='Football action from around the Pretend Football League.')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_description_naming_the_game_past_its_opening_is_not_read(self):
        """Description text gave 775 rows for one game in the investigation: only the opening clause
        is read (dev/docs/BUGS.md 2026-11-21 10:13 PM, design 6.7)."""
        event = self.game(2, 1)
        self.row('PFL Football', description='Football action from around the league. The Harborview Gulls '
                                             'visit the Ironvale Bears.')
        self.row('PFL Football', description='Week 11 rolls on as the Harborview Gulls visit the Ironvale Bears.')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_emoji_and_tags_inside_the_team_names(self):
        event = self.game(2, 1)
        self.row('PFL Football [NEW] ᴺᵉʷ', sub_title='Harborview 🏈 [PFL] Gulls at Ironvale 🏈 [PFL] Bears')
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)

    def test_home_first_order_accents_and_live_prefix(self):
        event = self.game(1, 4)
        self.row('Live: PFL: Harborview Gulls - Saint-Remy Comets')
        self.row('PFL Football', sub_title='Saint-Rémy Comets at Harborview Gulls')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 2)

    def test_postgame_and_short_rows_are_not_games(self):
        event = self.game(2, 1)
        self.row('PFL Postgame', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(hours=3))
        self.row('PFL Gulls @ Bears Highlights')
        self.row('PFL: Harborview Gulls at Ironvale Bears', minutes=30)
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_betting_show_about_the_game_is_not_the_game(self):
        """A betting channel's `Illinois vs. UCLA College Football In-Game Live Gameday`, an hour
        before kickoff and three hours long, names the league and both teams. It was never a pick
        or a candidate in 23,483 audit observations (dev/changelog/1577); this holds it there."""
        event = self.game(2, 1)
        self.row('Harborview Gulls vs. Ironvale Bears PFL Football In-Game Live Gameday ᴸᶦᵛᵉ',
                 start=KICKOFF - timedelta(hours=1))
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_one_channels_game_is_never_another_channels(self):
        one = self.game(2, 1)
        two = self.game(4, 3)
        ch_a, _ = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        ch_b, _ = self.row('PFL Football', sub_title='Saint-Rémy Comets at Northgate Panthers')
        self.run_match()
        self.assertEqual([m.channel_id for m in self.matches(one)], [ch_a.id])
        self.assertEqual([m.channel_id for m in self.matches(two)], [ch_b.id])


class DescriptionOpeningTests(MatchCase):
    """A local station that names its game only in the description's opening clause, under a title
    that names the league and no team: every local NFL listing on two of prod's accounts on
    2026-11-22 (dev/docs/BUGS.md 2026-11-21 10:13 PM, design 6.7). Each shape is a real row's, with
    the pretend league's teams."""

    def setUp(self):
        super().setUp()
        self.teams[31] = 'St. Clair Kings'
        db.session.add(SportsTeam(tsdb_id=31, full_name='St. Clair Kings', names=json.dumps(['St. Clair Kings', 'Kings']),
                                  city='St. Clair', last_looked_up=NOW))
        self.teams[32] = 'Harbor (OH)'
        db.session.add(SportsTeam(tsdb_id=32, full_name='Harbor (OH)', names=json.dumps(['Harbor (OH)']),
                                  last_looked_up=NOW))
        db.session.commit()

    def described(self, description, title='Live: PFL Football', **kw):
        return self.row(title, description=description, **kw)

    def test_the_opening_clause_names_the_game(self):
        event = self.game(2, 1)
        self.trust(self.football)
        self.described('The Ironvale Bears host the Harborview Gulls in PFL regular-season play at Ironvale '
                       'Field. Harborview arrives at 3-6 after dropping their last game.')
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertEqual(m.airing, SPORTS_AIRING_FIRST)
        self.assertEqual(m.reason, "Matched on the league named in the listing, both teams by name in its "
                                   "description's first sentence, at the listed time.")
        self.assertEqual(m.program_title, 'PFL Football')

    def test_the_shapes_the_guides_write(self):
        cases = [
            'The Harborview Gulls face the Ironvale Bears in PFL regular-season play in Mexico City.',
            'The Ironvale Bears meet the Harborview Gulls at Ironvale Field. Ironvale relies on its defense.',
            'The Ironvale Bears meet Harborview Gulls at Ironvale Field.',
            'The Bears host the Gulls in PFL North regular-season play at Ironvale Field.',
            'The No. 5 Ironvale Bears (8-2, 5-2 North) host the No.11 Harborview Gulls (4-6, 2-5) in Ironvale.',
            'The Harborview Gulls visit the Ironvale Bears for a PFL North game.',
            'The Harborview Gulls take on the Ironvale Bears.',
        ]
        for i, description in enumerate(cases):
            with self.subTest(description):
                event = self.game(2, 1, start=KICKOFF + timedelta(days=7 * i), tsdb_id=700 + i)
                self.described(description, start=KICKOFF + timedelta(days=7 * i))
                self.run_match(now=NOW + timedelta(days=7 * i))
                self.assertEqual([m.strength for m in self.matches(event)], [SPORTS_MATCH_STRONG])

    def test_a_period_inside_a_team_name_does_not_end_the_sentence(self):
        event = self.game(31, 1)
        self.described('The Harborview Gulls visit the St. Clair Kings in PFL regular-season play.')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 1)

    def test_an_initial_inside_a_team_name_does_not_end_the_sentence(self):
        """TheSportsDB stores schools like `Stephen F. Austin`; its period ended either team early
        (dev/docs/BUGS.md 2026-11-21 10:50 PM)."""
        self.teams[33] = 'Port J. Ridge'
        db.session.add(SportsTeam(tsdb_id=33, full_name='Port J. Ridge', names=json.dumps(['Port J. Ridge']),
                                  last_looked_up=NOW))
        db.session.commit()
        first = self.game(33, 1)
        second = self.game(2, 33, start=KICKOFF + timedelta(days=7), tsdb_id=991)
        self.described('The Port J. Ridge Lumberjacks host the Harborview Gulls in PFL play.')
        self.described('The Ironvale Bears host the Port J. Ridge Lumberjacks in PFL play.',
                       start=KICKOFF + timedelta(days=7))
        self.run_match()
        self.assertEqual(len(self.matches(first)), 1)
        self.run_match(now=NOW + timedelta(days=7))
        self.assertEqual(len(self.matches(second)), 1)

    def test_a_short_sentence_before_it_is_not_its_opening(self):
        """The first team never reaches past the first sentence, however short that sentence is."""
        event = self.game(2, 1)
        self.described('The big one. The Harborview Gulls visit the Ironvale Bears.')
        self.described('The Comets fell. The Gulls host the Bears in PFL play.')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_state_in_parentheses_is_part_of_the_name_and_a_record_is_not(self):
        """`Miami (Ohio)` stays the school's name (dev/changelog/1662); `(8-2, 5-2 North)` is dropped."""
        event = self.game(2, 32)
        self.described('The Harbor (Ohio) Herons (8-2, 5-2 North) visit the Ironvale Bears (4-6) in PFL play.')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 1)

    def test_a_city_after_the_second_team_is_not_read_as_a_team(self):
        """The clause ends where the venue begins, so `Saint-Rémy` there is not the Comets."""
        event = self.game(1, 4)
        self.described('The Harborview Gulls host the Ironvale Bears at Saint-Rémy Arena.')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_the_same_sentence_under_a_title_with_no_league_does_not_match(self):
        """On the 24-hour accounts the sentence shape also opens a film's and a comedy show's
        descriptions."""
        event = self.game(2, 1)
        self.described('The Ironvale Bears host the Harborview Gulls in a game neither can afford to lose.',
                       title='The Big Game')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_tied_category_alone_does_not_read_the_description(self):
        event = self.game(2, 1)
        db.session.add(SportsLeagueCategory(league_id=self.football.id, category_name='PFL Sunday Ticket'))
        db.session.commit()
        self.described('The Ironvale Bears host the Harborview Gulls in PFL regular-season play.',
                       title='Sunday Ticket 4', channel=self.channel(category='PFL Sunday Ticket'))
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_title_that_names_a_team_is_not_overruled_by_the_description(self):
        event = self.game(2, 1)
        self.game(13, 4, tsdb_id=990)
        self.described('The Ironvale Bears host the Harborview Gulls in PFL regular-season play.',
                       title='PFL Football - Panthers Week')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_an_old_game_replayed_far_from_the_game_does_not_match(self):
        event = self.game(2, 1)
        self.described('The Ironvale Bears meet the Harborview Gulls during week 10 of the 2099 PFL season.',
                       title='PFL Football', start=KICKOFF - timedelta(days=3))
        self.run_match(now=KICKOFF - timedelta(days=3, hours=6))
        self.assertEqual(self.matches(event), [])

    def test_the_listings_dialog_shows_a_described_listing_a_length_kept_out(self):
        from zoneinfo import ZoneInfo
        event = self.game(2, 1)
        self.described('The Ironvale Bears host the Harborview Gulls in PFL regular-season play.', minutes=60)
        self.described('The Northgate Panthers host the Saint-Rémy Comets in PFL regular-season play.', minutes=60)
        got = sports_match.skipped_listings(event.id, ZoneInfo('UTC'), False, sports_skips.SkipRules())
        self.assertEqual([(g['title'], g['channels']) for g in got], [('Live: PFL Football', 1)])


class DescriptionLineTests(MatchCase):
    """A team channel that names its game only on the description's first line, `Washington Capitals at
    Seattle Kraken`, under the title `NHL Hockey`: every NHL team channel's listing on one of prod's
    accounts on 2026-12-11 (dev/changelog/1991). Each shape is a real row's, with
    the pretend league's teams."""

    BLURB = '\nLive PHL action with the Harborview Lightning (11-11-0) at the Ironvale Blackhawks (11-10-1).'

    def described(self, description, title='PHL Hockey', **kw):
        return self.row(title, description=description, **kw)

    def test_the_first_line_names_the_game(self):
        event = self.game(12, 11, league=self.hockey)
        self.trust(self.hockey)
        self.described('Harborview Lightning at Ironvale Blackhawks' + self.BLURB)
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertEqual(m.reason, "Matched on the league named in the listing, both teams by name in its "
                                   "description's first line, at the listed time.")

    def test_the_shapes_a_line_takes(self):
        cases = ['Harborview Lightning @ Ironvale Blackhawks' + self.BLURB,
                 'Ironvale Blackhawks vs. Harborview Lightning' + self.BLURB,
                 'Harborview Lightning (11-11-0) at Ironvale Blackhawks (11-10-1)' + self.BLURB,
                 'Harborview Lightning at Ironvale Blackhawks from Ironvale Arena.',
                 'Ironvale Blackhawks v Harborview Lightning.',
                 'Harborview Lightning at Ironvale Blackhawks']
        for i, description in enumerate(cases):
            with self.subTest(description):
                when = KICKOFF + timedelta(days=7 * i)
                event = self.game(12, 11, league=self.hockey, start=when, tsdb_id=800 + i)
                self.described(description, start=when)
                self.run_match(now=NOW + timedelta(days=7 * i))
                self.assertEqual(len(self.matches(event)), 1)

    def test_a_line_saying_more_than_the_game_is_not_read(self):
        event = self.game(12, 11, league=self.hockey)
        self.described('Harborview Lightning at Ironvale Blackhawks: the rivalry renewed' + self.BLURB)
        self.described('Classic: Harborview Lightning at Ironvale Blackhawks' + self.BLURB)
        self.described('Harborview Lightning at Ironvale Blackhawks tonight on PSN' + self.BLURB)
        self.described('Best of Harborview Lightning at Ironvale Blackhawks' + self.BLURB)
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_only_the_first_line_is_read(self):
        event = self.game(12, 11, league=self.hockey)
        self.described('Hockey tonight.\nHarborview Lightning at Ironvale Blackhawks')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_title_that_does_not_name_the_league_does_not_read_it(self):
        event = self.game(12, 11, league=self.hockey)
        self.described('Harborview Lightning at Ironvale Blackhawks' + self.BLURB, title='Hockey Night')
        self.run_match()
        self.assertEqual(self.matches(event), [])


class FalseMatchTests(MatchCase):
    """Every false match in the investigation came from city names with no league in the text."""

    def test_city_only_row_of_another_league_does_not_match(self):
        """`NHL TAMPA BAY - CHICAGO` matched the NFL's Buccaneers at Bears."""
        football = self.game(2, 1)
        hockey = self.game(12, 11, league=self.hockey)
        self.row('PHL HARBORVIEW - IRONVALE')
        self.run_match()
        self.assertEqual(self.matches(football), [])
        (m,) = self.matches(hockey)
        self.assertEqual(m.strength, SPORTS_MATCH_WEAK)
        self.assertIn('by city', m.reason)

    def test_a_nickname_in_another_league_does_not_match(self):
        """Nicknames repeat across leagues: Panthers, Jets, Kings, Rangers, Cardinals, Giants."""
        football = self.game(2, 3)
        self.row('PHL Hockey', sub_title='Northgate Panthers at Ironvale Bears')
        self.run_match()
        self.assertEqual(self.matches(football), [])

    def test_no_league_in_the_text_does_not_match(self):
        """`AFC TORONTO VS. MONTREAL ROSES FC` matched Canadiens at Maple Leafs. Cities are never a
        full name, and a full name beside a club word (`Ironvale Bears FC`) is another club's, so the
        two teams do not say the league either (PairTeamsTests, dev/changelog/2083)."""
        event = self.game(2, 1)
        self.row('AFC HARBORVIEW VS. IRONVALE ROSES FC')
        self.row('HARBORVIEW GULLS VS. IRONVALE BEARS FC')
        self.row('Harborview Gulls II vs. Ironvale Bears')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_row_naming_another_league_in_this_leagues_category(self):
        """A tied category never proves a game by itself: `NFL Sunday Ticket` also holds other things."""
        event = self.game(2, 3)
        db.session.add(SportsLeagueCategory(league_id=self.football.id, category_name='PFL Sunday Ticket'))
        db.session.commit()
        self.row('PHL: Northgate Panthers at Ironvale Bears', channel=self.channel(category='PFL Sunday Ticket'))
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_an_accent_in_a_city(self):
        """`Montréal` has an accent, and listings drop it."""
        event = self.game(1, 4)
        self.row('PFL: Saint-Remy at Harborview')
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_WEAK)

    def test_a_term_with_an_accent_hyphen_or_curly_apostrophe_reaches_the_check(self):
        """The SQL narrows on raw text, so a folded term alone would never reach the Python check."""
        event = self.game(2, 1)
        self.football.match_terms = json.dumps(['Série PF', 'Pretend-Ball', 'O’Pretend'])
        db.session.commit()
        self.row('Serie PF: Harborview Gulls at Ironvale Bears')
        self.row('Série PF: Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(minutes=1))
        self.row('Pretend Ball: Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(minutes=2))
        self.row("O'Pretend: Harborview Gulls at Ironvale Bears", start=KICKOFF + timedelta(minutes=3))
        self.run_match()
        self.assertEqual(len(self.matches(event)), 4)

    def test_a_shared_city_reads_as_neither_before_the_other_teams_lookup(self):
        """`New York` is not the Giants' city while the Jets' lookup is still queued."""
        giants = db.session.query(SportsTeam).filter_by(tsdb_id=5).one()
        giants.last_looked_up = None
        db.session.commit()
        event = self.game(1, 6)
        self.game(5, 2, start=KICKOFF + timedelta(days=7))
        self.row('PFL: Metro City at Harborview')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_city_two_teams_share_reads_as_neither(self):
        event = self.game(1, 6)
        self.game(5, 2, start=KICKOFF + timedelta(days=7))   # the other Metro City team, a week on
        self.row('PFL: Metro City at Harborview')
        self.run_match()
        self.assertEqual(self.matches(event), [])


class PairTeamsTests(MatchCase):
    """A listing naming no league takes it from its two teams when both are named by their full names
    side by side and no other league has either (design 6.3, dev/changelog/2083): `Dallas Mavericks vs.
    Philadelphia 76ers` sat unmatched on prod's channels whose titles named no league."""

    def setUp(self):
        super().setUp()
        self.football.sport = 'American Football'
        db.session.commit()

    def test_two_full_names_side_by_side_match_strong_and_say_why(self):
        event = self.game(2, 1)
        self.row('Harborview Gulls at Ironvale Bears')
        self.row('Ironvale Bears vs. Harborview Gulls', start=KICKOFF + timedelta(hours=4))
        self.run_match()
        first, later = self.matches(event)
        self.assertEqual((first.strength, first.airing), (SPORTS_MATCH_STRONG, SPORTS_AIRING_FIRST))
        self.assertIn('its two teams, whose full names no other league has, named side by side', first.reason)
        self.assertEqual(later.strength, SPORTS_MATCH_STRONG)

    def test_cities_or_nicknames_alone_never_say_the_league(self):
        event = self.game(2, 1)
        self.row('Harborview at Ironvale')
        self.row('Gulls at Bears', start=KICKOFF + timedelta(minutes=5))
        self.row('Harborview Gulls at Ironvale', start=KICKOFF + timedelta(minutes=10))
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_full_name_another_league_has_never_says_this_one(self):
        """Northgate Panthers is a football team and a hockey team, as the Panthers are the NFL's and
        the NHL's; with the hockey team's games stored, the name says neither league."""
        football = self.game(3, 1)
        self.game(13, 11, league=self.hockey, start=KICKOFF + timedelta(days=2))
        self.row('Northgate Panthers vs. Harborview Gulls')
        self.run_match()
        self.assertEqual(self.matches(football), [])

    def test_the_names_must_face_off(self):
        """A show about two teams names both with more than a joiner between them."""
        event = self.game(2, 1)
        self.row('Harborview Gulls Magazine - The Ironvale Bears Rivalry')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_another_sport_or_league_named_or_another_leagues_category(self):
        event = self.game(2, 1)
        self.row('College Basketball: Harborview Gulls vs. Ironvale Bears')
        self.row('PHL Classic: Harborview Gulls vs. Ironvale Bears', start=KICKOFF + timedelta(minutes=5))
        db.session.add(SportsLeagueCategory(league_id=self.hockey.id, category_name='PHL Package'))
        db.session.commit()
        self.row('Harborview Gulls vs. Ironvale Bears', start=KICKOFF + timedelta(minutes=10),
                 channel=self.channel(category='PHL Package'))
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_listing_naming_another_day_is_not_this_game(self):
        """dev/changelog/2083: a stale event slot's title, `St. Louis Blues vs Pittsburgh
        Penguins (Blues Broadcast) @ Nov 19 3:30 PM :Disney+ USA 64`, sat on the Blues' Dec 2 game."""
        event = self.game(2, 1)
        self.row('Harborview Gulls vs Ironvale Bears @ Nov 1 3:30 PM :Pretend+ USA 64')
        self.row('Harborview Gulls vs Ironvale Bears @ Nov 8 1:00 PM :Pretend+ USA 65',
                 start=KICKOFF + timedelta(minutes=5))
        self.run_match()
        self.assertEqual([m.program_title for m in self.matches(event)],
                         ['Harborview Gulls vs Ironvale Bears @ Nov 8 1:00 PM :Pretend+ USA 65'])

    def test_one_read_of_the_guide_serves_every_league(self):
        """The rows that may name a game by its teams are read once per run, not once per league."""
        self.game(2, 1)
        self.game(12, 11, league=self.hockey)
        self.row('Harborview Gulls at Ironvale Bears')
        with mock.patch.object(sports_match.PairListings, '_fetch', autospec=True,
                               side_effect=sports_match.PairListings._fetch) as fetch:
            self.run_match()
        self.assertEqual(fetch.call_count, 1)


class SchoolPairTests(MatchCase):
    """A league of schools: TheSportsDB names a college team by the school alone, which every sport
    the school plays shares, so a listing naming two schools and no league counts only near the
    game's start, when the hour tells football from basketball (dev/changelog/2083)."""

    def setUp(self):
        super().setUp()
        self.college = self.league(9010, 'NCAA Pretend Football', ['NCAA Pretend Football', 'NCAAPF'],
                                   sport='American Football')
        for tid, full, nick in ((41, 'Duneport', 'Herons'), (42, 'Ironvale State', 'Owls')):
            self.teams[tid] = full
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full, nick]), last_looked_up=NOW))
        db.session.commit()

    def test_near_the_start_it_counts_and_hours_later_it_does_not(self):
        game = self.game(42, 41, league=self.college)
        self.row('Duneport vs. Ironvale State', start=KICKOFF)
        self.row('Duneport vs. Ironvale State', start=KICKOFF + timedelta(hours=4))
        self.run_match()
        self.assertEqual([m.program_start_time for m in self.matches(game)], [KICKOFF])

    def test_a_professional_league_takes_the_later_listing_too(self):
        event = self.game(2, 1)
        self.row('Harborview Gulls vs. Ironvale Bears', start=KICKOFF + timedelta(hours=4))
        self.run_match()
        self.assertEqual(len(self.matches(event)), 1)


class LongPlayedAndSlateTests(MatchCase):
    """Two kinds of listing that name a game's teams and are not the game."""

    def test_a_reair_of_an_earlier_season_is_never_this_game(self):
        """dev/docs/BUGS.md 2026-12-18 @ 07:39:41 AM (the re-air entry): `NFL Game Re-Airs - 2022: Patriots vs. Vikings` on 4 channels
        ten hours before the game, against 2 listing it at its start, matched as this season's first
        airing."""
        self.football.current_season = '2099'
        db.session.commit()
        event = self.game(2, 1)
        self.row('PFL Ironvale Bears vs. Harborview Gulls', start=KICKOFF)
        for _ in range(2):
            self.row('PFL Game Re-Airs - 2097: Gulls vs. Bears', start=KICKOFF - timedelta(hours=10))
        self.run_match()
        self.assertEqual([m.program_title for m in self.matches(event)], ['PFL Ironvale Bears vs. Harborview Gulls'])

    def test_a_team_channels_next_game_slate_is_not_the_game(self):
        """dev/docs/BUGS.md 2026-12-18 @ 07:39:41 AM (the slate entry): prod's NBA team channels list `Next Game: Orlando Magic @
        Philadelphia 76ers on 2026-12-12 at 07:30PM EST` from 11 AM; the slate matched as the game and
        gave it an 11 AM start."""
        db.session.add(SportsLeagueCategory(league_id=self.football.id, category_name='US| PFL TEAM PPV'))
        db.session.commit()
        event = self.game(2, 1)
        for _ in range(2):
            self.row('Next Game: Harborview Gulls @ Ironvale Bears on 2099-11-08 at 01:00PM EST',
                     start=KICKOFF - timedelta(hours=8), channel=self.channel(category='US| PFL TEAM PPV'))
        self.run_match()
        db.session.refresh(event)
        self.assertEqual(self.matches(event), [])
        self.assertIsNone(event.guide_start)


class BowlTests(MatchCase):
    """A listing that titles a bowl by its name alone matches its game, from the bowl an outside source
    names for it (dev/changelog/2221): `NCAA Football: Union Home Mortgage Gasparilla Bowl (ESP)`."""

    def bowl(self, event, name, source_id='1'):
        from app.database import SportsSourceGame
        db.session.add(SportsSourceGame(
            source='espn', source_id=source_id, league_id=event.league_id, start_at=event.start_at, name='x',
            state='scheduled', state_seen_at=NOW, first_seen=NOW, last_seen=NOW, tsdb_event_id=event.tsdb_id,
            bowl=name))
        db.session.commit()

    def test_a_listing_naming_only_the_bowl_is_a_strong_match(self):
        event = self.game(2, 1)
        self.bowl(event, 'Pretend Mortgage Harbor Bowl')
        self.row('PFL Football: Pretend Mortgage Harbor Bowl (PSP)')
        self.row('PFL Football: Harbor Bowl')
        self.row('PFL Football: Lakeside Bowl')
        self.run_match()
        got = {m.program_title: m for m in self.matches(event)}
        self.assertEqual(set(got), {'PFL Football: Pretend Mortgage Harbor Bowl (PSP)', 'PFL Football: Harbor Bowl'})
        for m in got.values():
            self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
            self.assertIn('the bowl by name, which ESPN gives for this game', m.reason)

    def test_without_the_bowl_s_name_the_listing_matches_nothing(self):
        event = self.game(2, 1)
        self.row('PFL Football: Pretend Mortgage Harbor Bowl (PSP)')
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_showing_hours_from_the_game_is_not_it(self):
        event = self.game(2, 1)
        self.bowl(event, 'Harbor Bowl')
        self.row('PFL Football: Harbor Bowl', start=KICKOFF + timedelta(hours=4))
        self.row('PFL Football: Harbor Bowl', start=KICKOFF - timedelta(hours=2))
        self.run_match()
        self.assertEqual(self.matches(event), [])

    def test_a_name_two_games_share_names_neither(self):
        one, two = self.game(2, 1), self.game(3, 4, start=KICKOFF + timedelta(minutes=30))
        self.bowl(one, 'Harbor Bowl', '1')
        self.bowl(two, 'First Bank Harbor Bowl', '2')
        self.row('PFL Football: Harbor Bowl')
        self.run_match()
        self.assertEqual(self.matches(one) + self.matches(two), [])

    def test_the_phrase_is_the_word_before_bowl(self):
        self.assertEqual(sports_match.bowl_phrase("Duke's Mayo Bowl"), 'mayo bowl')
        self.assertEqual(sports_match.bowl_phrase('Union Home Mortgage Gasparilla Bowl'), 'gasparilla bowl')
        for name in (None, '', 'Bowl', 'The LA Bowl Game', 'A1 Bowl'):
            self.assertEqual(sports_match.bowl_phrase(name), '', name)


class TimeTests(MatchCase):
    """The time sets strength and airing, never which game a row is (design 6.3, 2026-11-07)."""

    def test_placeholders_listed_for_days_before_do_not_match(self):
        event = self.game(2, 1)
        package = self.channel('PFL Package 09', category='PFL Package')
        for hours in range(2, 14, 2):
            self.row('PFL | 09 - 1pm Gulls at Bears', start=KICKOFF - timedelta(hours=hours), minutes=120,
                     channel=package)
        ch, _ = self.row('PFL | 09 - 1pm Gulls at Bears', channel=package, minutes=120)
        self.run_match()
        self.assertEqual([m.program_start_time for m in self.matches(event)], [KICKOFF])

    def test_a_twelve_hour_typo_still_matches_and_shows_both_times(self):
        """TheSportsDB listed the Baptist Health 200 at 11:30am UTC for 11:30pm."""
        wrong = datetime(2099, 11, 8, 11, 30)
        real = wrong + timedelta(hours=12)
        event = self.game(2, 1, start=wrong)
        self.trust(self.football)
        for _ in range(3):
            self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=real)
        # The window is around TheSportsDB's time, so a replay 4 hours after the real start is past it.
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=real + timedelta(hours=4))
        self.run_match(now=wrong)
        found = self.matches(event)
        self.assertEqual([m.program_start_time for m in found], [real] * 3)
        self.assertEqual(event.guide_start, real)
        self.assertTrue(sports_match.time_disagrees(event))
        self.assertTrue(all(m.airing == SPORTS_AIRING_FIRST for m in found))
        self.assertIn('the time the guide lists', found[0].reason)

    def test_a_disagreement_names_both_times(self):
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        wrong = datetime(2099, 11, 8, 11, 30)
        event = self.game(2, 1, start=wrong)
        for _ in range(2):
            self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=wrong + timedelta(hours=12))
        self.run_match(now=wrong)
        reason = self.matches(event)[0].reason
        self.assertIn('at 6:30 PM, the time the guide lists', reason)
        self.assertIn('TheSportsDB lists 6:30 AM', reason)

    def test_a_start_that_has_aired_is_kept_when_its_rows_leave_the_guide(self):
        """An import drops listings that have aired; the replays left must not become the game's start,
        call its time wrong, or spend the league's trust."""
        event = self.game(2, 1)
        live = [self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')[1] for _ in range(3)]
        for _ in range(2):
            self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(hours=6))
        self.run_match(now=KICKOFF - timedelta(hours=1))
        self.assertEqual(event.guide_start, KICKOFF)
        for entry in live:
            db.session.delete(db.session.get(EPGEntry, entry.id))
        db.session.commit()
        self.run_match(now=KICKOFF + timedelta(hours=8))
        self.assertEqual(event.guide_start, KICKOFF)
        self.assertFalse(sports_match.time_disagrees(event))
        replays = [m for m in self.matches(event) if m.program_start_time == KICKOFF + timedelta(hours=6)]
        self.assertEqual({m.airing for m in replays}, {SPORTS_AIRING_REPLAY})
        league = db.session.get(SportsLeague, self.football.id)
        self.assertEqual((league.trust_sample, league.trust_agreed), (1, 1))

    def test_nothing_past_thirteen_hours(self):
        event = self.game(2, 1)
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(hours=14))
        self.run_match()
        self.assertEqual([m.program_start_time for m in self.matches(event)], [KICKOFF])

    def test_a_replay_in_a_trusted_league(self):
        event = self.game(2, 1)
        self.trust(self.football)
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(hours=12))
        self.run_match()
        self.assertEqual([m.airing for m in self.matches(event)], [SPORTS_AIRING_FIRST, SPORTS_AIRING_REPLAY])

    def test_seventy_five_minutes_early_is_weak_in_a_trusted_league(self):
        """Sky's `NFL Jaguars @ Ravens` started 75 minutes early."""
        event = self.game(2, 1)
        self.trust(self.football)
        for _ in range(3):
            self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.row('PFL Gulls @ Bears', start=KICKOFF - timedelta(minutes=75))
        self.run_match()
        early = self.matches(event)[0]
        self.assertEqual(early.strength, SPORTS_MATCH_WEAK)
        self.assertIn('75 minutes early', early.reason)

    def test_an_untrusted_league_says_the_time_was_not_checked(self):
        event = self.game(2, 1)
        self.row('PFL Gulls @ Bears', start=KICKOFF - timedelta(minutes=75))
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertIn('not checked', m.reason)

    def test_two_games_of_one_pair_inside_the_window_go_to_the_nearer(self):
        """A doubleheader puts two games of one pair a few hours apart."""
        early = self.game(2, 1)
        late = self.game(2, 1, start=KICKOFF + timedelta(hours=5))
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(hours=5))
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        self.assertEqual([m.program_start_time for m in self.matches(early)], [KICKOFF])
        self.assertEqual([m.program_start_time for m in self.matches(late)], [KICKOFF + timedelta(hours=5)])

    def test_a_home_and_home_series_goes_to_the_nearer_game(self):
        first = self.game(2, 1)
        second = self.game(1, 2, start=KICKOFF + timedelta(days=1))
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.row('PFL Football', sub_title='Ironvale Bears at Harborview Gulls', start=KICKOFF + timedelta(days=1))
        self.run_match()
        self.assertEqual([m.program_start_time for m in self.matches(first)], [KICKOFF])
        self.assertEqual([m.program_start_time for m in self.matches(second)], [KICKOFF + timedelta(days=1)])


class GuideStartTests(MatchCase):
    """Which start a game is given when the guide lists it at several (dev/docs/BUGS.md 2026-11-17 @ 05:10:28 PM)."""

    def listing(self, start, n, live=False):
        title = 'PFL Football ᴸᶦᵛᵉ' if live else 'PFL Football'
        return [self.row(title, sub_title='Harborview Gulls at Ironvale Bears', start=start)[0] for _ in range(n)]

    def test_a_replay_on_more_channels_does_not_move_the_game_off_its_live_listings(self):
        """104 NFL Network feeds listing a 12:30 AM replay outvoted 48 channels carrying the 8:15 PM game live,
        and the live listings were then dropped as too early."""
        event = self.game(2, 1)
        self.listing(KICKOFF - timedelta(minutes=75), 3, live=True)
        self.listing(KICKOFF - timedelta(minutes=15), 2, live=True)
        self.listing(KICKOFF + timedelta(hours=4, minutes=15), 8)
        self.run_match()
        self.assertEqual(event.guide_start, KICKOFF - timedelta(minutes=75))
        self.assertFalse(sports_match.time_disagrees(event))
        live = [m for m in self.matches(event) if m.program_start_time <= KICKOFF]
        self.assertEqual(len(live), 5)
        self.assertEqual({m.airing for m in live}, {SPORTS_AIRING_FIRST})
        playing = sports_match.airing_now([event.id], KICKOFF + timedelta(minutes=30))
        self.assertEqual(len({channel for _e, channel, _s, _t in playing}), 5)

    def test_the_leagues_answer_decides_when_a_sports_channel_plays_each_listing(self):
        """Texans at Colts on Nov 18 (dev/changelog/1630): listed 7:00 PM on most channels, 8:00 PM on a
        few, TheSportsDB 8:15 PM. Going by TheSportsDB each listing starts at 8:15 PM; the replay stays."""
        event = self.game(2, 1)
        self.listing(KICKOFF - timedelta(minutes=75), 3, live=True)
        self.listing(KICKOFF - timedelta(minutes=15), 2, live=True)
        self.listing(KICKOFF + timedelta(hours=4, minutes=15), 8)
        self.run_match()

        def starts(now):
            return sorted({row[2] for row in sports_match.listing_windows([event.id], now)[event.id]})
        self.assertEqual(starts(NOW), [KICKOFF])  # a replay is never played (_playable)
        sports_times.set_league(9001, {'go_by': sports_times.GO_GUIDE})
        self.assertEqual(starts(NOW), [KICKOFF - timedelta(minutes=75), KICKOFF - timedelta(minutes=15)])
        sports_times.set_league(9001, {'go_by': sports_times.GO_BOTH})
        self.assertEqual(starts(NOW), [KICKOFF - timedelta(minutes=75), KICKOFF - timedelta(minutes=15)])
        sports_times.set_league(9001, {'go_by': None})
        # Further off than the 24-hour wait, every listing is as listed.
        self.assertEqual(starts(KICKOFF - timedelta(hours=26)),
                         [KICKOFF - timedelta(minutes=75), KICKOFF - timedelta(minutes=15)])
        on = sports_match.airing_now([event.id], KICKOFF - timedelta(minutes=30))
        self.assertEqual(on, [], 'going by TheSportsDB, nothing plays before 8:15 PM')

    def test_a_listing_moved_later_plays_past_its_listed_end(self):
        """Listed 90 minutes, ending 15 minutes after TheSportsDB's start: asked 15 minutes after that, the
        moved listing is still on, which airing_now's query has to reach back for (review of 1630)."""
        event = self.game(2, 1)
        early = KICKOFF - timedelta(minutes=75)
        self.row('PFL Football ᴸᶦᵛᵉ', sub_title='Harborview Gulls at Ironvale Bears', start=early, minutes=90)
        self.run_match()
        self.assertEqual(event.guide_start, early)
        on = sports_match.airing_now([event.id], KICKOFF + timedelta(minutes=30))
        self.assertEqual([(s, t) for _e, _c, s, t in on], [(KICKOFF, KICKOFF + timedelta(minutes=90))])

    def test_a_start_marked_live_beats_one_on_more_channels(self):
        event = self.game(2, 1)
        self.listing(KICKOFF - timedelta(minutes=60), 4)
        self.listing(KICKOFF, 1, live=True)
        self.run_match()
        self.assertEqual(event.guide_start, KICKOFF)

    def test_an_earlier_start_on_more_channels_stays_matched_as_a_first_airing(self):
        """397 FOX stations listed a game at 3:30 PM and 44 at TheSportsDB's 7:00 PM. TheSportsDB's time is
        the game's start, and the earlier listing on more channels is never dropped as a placeholder."""
        event = self.game(2, 1)
        self.listing(KICKOFF - timedelta(hours=3, minutes=30), 4)
        self.listing(KICKOFF, 2)
        self.run_match(now=KICKOFF - timedelta(hours=6))
        self.assertEqual(event.guide_start, KICKOFF)
        found = self.matches(event)
        self.assertEqual([m.program_start_time for m in found], [KICKOFF - timedelta(hours=3, minutes=30)] * 4 + [KICKOFF] * 2)
        self.assertEqual({m.airing for m in found if m.program_start_time == KICKOFF}, {SPORTS_AIRING_FIRST})

    def test_a_lone_unmarked_listing_hours_off_is_not_the_start(self):
        """ESPN+ listed Kent State vs Miami (OH) at 9 AM on one event channel for a 7 PM game: the guide
        showed the game that morning and nothing at night."""
        event = self.game(2, 1)
        self.listing(KICKOFF - timedelta(hours=10), 1)
        self.run_match(now=KICKOFF - timedelta(hours=12))
        self.assertIsNone(event.guide_start)
        self.assertEqual(self.matches(event), [])

    def test_a_far_start_marked_live_is_believed_when_nothing_is_near(self):
        event = self.game(2, 1)
        self.listing(KICKOFF + timedelta(hours=3), 1, live=True)
        self.run_match()
        self.assertEqual(event.guide_start, KICKOFF + timedelta(hours=3))
        self.assertTrue(sports_match.time_disagrees(event))

    def test_a_stored_start_that_has_passed_is_measured_again_before_the_game(self):
        """The 9 AM placeholder's start had passed by the afternoon and was kept as if the game had aired."""
        event = self.game(2, 1)
        event.guide_start, event.guide_channels = KICKOFF - timedelta(hours=10), 1
        db.session.commit()
        self.listing(KICKOFF, 2)
        self.run_match(now=KICKOFF - timedelta(hours=4))
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 2))

    def test_a_start_the_guide_no_longer_gives_is_cleared_before_the_game(self):
        event = self.game(2, 1)
        event.guide_start, event.guide_channels = KICKOFF - timedelta(hours=10), 1
        db.session.commit()
        self.run_match(now=KICKOFF - timedelta(hours=4))
        self.assertEqual((event.guide_start, event.guide_channels), (None, None))


class MovedGameTests(MatchCase):
    """A game TheSportsDB moved while the guide still lists the old time (dev/docs/BUGS.md 2026-11-17 @ 06:55:07 PM).
    Mavericks-Warriors moved from 9:30 to 8:00 PM ET; ESPN and ESPN Deportes went on listing 9:35 and 9:30,
    and the Dallas station alone moved to 8:00."""

    OLD = KICKOFF + timedelta(minutes=90)

    def listing(self, start, n, minutes=150):
        return [self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=start,
                         minutes=minutes)[0] for _ in range(n)]

    def moved(self):
        return self.game(2, 1, previous_start=self.OLD, start_changed_at=NOW)

    def test_one_listing_of_the_new_time_beats_more_at_the_old_one(self):
        event = self.moved()
        self.listing(KICKOFF, 1)
        self.listing(self.OLD, 3)
        self.run_match()
        self.assertEqual(event.guide_start, KICKOFF)
        self.assertIsNone(event.guide_behind_start)

    def test_a_guide_still_at_the_old_time_goes_by_thesportsdb(self):
        event = self.moved()
        self.listing(self.OLD + timedelta(minutes=5), 3)
        self.listing(self.OLD, 1)
        note = self.run_match()
        self.assertEqual(event.guide_start, KICKOFF)
        self.assertEqual(event.guide_behind_start, self.OLD + timedelta(minutes=5))
        self.assertEqual(event.guide_channels, 3)
        self.assertFalse(sports_match.time_disagrees(event))
        self.assertIn('still listed at the old time', note)
        found = self.matches(event)
        self.assertEqual({m.airing for m in found}, {SPORTS_AIRING_FIRST})
        self.assertTrue(all('where the guide still lists it' in m.reason for m in found))

    def test_a_sports_channel_plays_the_old_listings_from_the_new_time(self):
        event = self.moved()
        self.listing(self.OLD + timedelta(minutes=5), 3)
        self.listing(self.OLD, 1)
        self.run_match()
        playing = sports_match.airing_now([event.id], KICKOFF + timedelta(minutes=10))
        self.assertEqual(len({channel for _e, channel, _s, _t in playing}), 4)
        # Each listing moves by its own gap to TheSportsDB's start, not the game's (dev/changelog/1630).
        self.assertEqual({s for _e, _c, s, _t in playing}, {KICKOFF})
        windows = sports_match.listing_windows([event.id], KICKOFF + timedelta(minutes=10))[event.id]
        self.assertEqual({row[2] for row in windows}, {KICKOFF})

    def test_a_moved_listing_ends_no_earlier_than_listed(self):
        """A game moved earlier that runs long is not cut at the moved end of the network's slot."""
        event = self.moved()
        self.listing(self.OLD, 2, minutes=150)
        self.run_match()
        stops = {t for _e, _c, _s, t in sports_match.airing_now([event.id], KICKOFF + timedelta(minutes=10))}
        self.assertEqual(stops, {self.OLD + timedelta(minutes=150)})

    def test_a_replay_hours_later_stays_a_replay_and_is_not_moved(self):
        event = self.moved()
        self.listing(self.OLD, 2)
        self.listing(self.OLD + timedelta(hours=6), 2)
        self.run_match()
        later = [m for m in self.matches(event) if m.program_start_time > self.OLD]
        self.assertEqual({m.airing for m in later}, {SPORTS_AIRING_REPLAY})
        start = self.OLD + timedelta(hours=6)
        rule = sports_times.Rules().of(0)
        self.assertEqual(sports_times.event_windows(start, start + timedelta(hours=2), event, rule, KICKOFF),
                         [(start, start + timedelta(hours=2))])

    def test_the_mark_clears_once_the_guide_follows(self):
        event = self.moved()
        self.listing(self.OLD, 2)
        self.run_match()
        self.assertIsNotNone(event.guide_behind_start)
        self.listing(KICKOFF, 1)
        self.run_match()
        self.assertEqual(event.guide_start, KICKOFF)
        self.assertIsNone(event.guide_behind_start)

    def test_a_game_the_guide_is_behind_on_is_left_out_of_the_trust_sample(self):
        event = self.moved()
        self.listing(self.OLD, 2)
        self.run_match()
        self.assertIsNotNone(event.guide_behind_start)
        self.assertEqual(db.session.get(SportsLeague, self.football.id).trust_sample, 0)

    def test_the_league_page_row_says_the_guide_is_behind(self):
        from app import sports_view
        from app.tz_utils import get_display_tz
        event = self.moved()
        self.listing(self.OLD, 2)
        self.run_match()
        rules = sports_times.Rules()
        notes = sports_view._game_row(event, rules.of(9001), NOW, get_display_tz(), False)['notes']
        self.assertTrue(any(n.startswith('The guide still lists it at the old time') and 'on 2 channels' in n
                            and n.endswith("Sports channels and Record on this page go by TheSportsDB's time")
                            for n in notes), notes)
        guide = sports_times.Rule(go_by=sports_times.GO_GUIDE, cover_both_minutes=90, wait_hours=24)
        notes = sports_view._game_row(event, guide, NOW, get_display_tz(), False)['notes']
        self.assertTrue(any(n.endswith('go by the listing') for n in notes), notes)

    def test_an_unmoved_game_is_never_marked(self):
        event = self.game(2, 1)
        self.listing(self.OLD, 2)
        self.run_match()
        self.assertIsNone(event.guide_behind_start)
        self.assertEqual(event.guide_start, self.OLD)


class StartedGameMovedTests(MatchCase):
    """A game TheSportsDB moves after it has started keeps its start (dev/docs/BUGS.md 2026-11-18 @ 07:52:09 AM).
    A rain delay entered mid-game moved the start later; the matcher read the guide's listing at the old
    start as behind and moved it later by the move, and a sports channel showed its waiting screen over
    the game on the air."""

    def setUp(self):
        super().setUp()
        db.session.add(SportsState(id=1))
        self.event = self.game(2, 1)
        for _ in range(3):
            self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF, minutes=150)
        self.run_match(now=KICKOFF - timedelta(hours=1))
        self.assertEqual(self.event.guide_start, KICKOFF)

    def move(self, to, seen=KICKOFF + timedelta(minutes=15)):
        event = db.session.get(SportsEvent, self.event.id)
        event.previous_start, event.start_at, event.start_changed_at = event.start_at, to, seen
        db.session.commit()

    def test_a_sports_channel_keeps_playing_a_game_moved_later_mid_game(self):
        self.move(KICKOFF + timedelta(minutes=90))
        self.run_match(now=KICKOFF + timedelta(minutes=20))
        self.assertEqual(self.event.guide_start, KICKOFF)
        self.assertIsNone(self.event.guide_behind_start)
        playing = sports_match.airing_now([self.event.id], KICKOFF + timedelta(minutes=20), before=timedelta(hours=1))
        self.assertEqual(len({channel for _e, channel, _s, _t in playing}), 3)
        self.assertEqual({s for _e, _c, s, _t in playing}, {KICKOFF})

    def test_its_listings_stay_strong_and_live_in_a_trusted_league(self):
        """Checked against the moved start, a listing exactly 90 minutes off would turn weak, and a
        sports channel plays strong listings only."""
        self.trust(self.football)
        self.move(KICKOFF + timedelta(minutes=90))
        self.run_match(now=KICKOFF + timedelta(minutes=20))
        found = self.matches(self.event)
        self.assertEqual({(m.strength, m.airing) for m in found}, {(SPORTS_MATCH_STRONG, SPORTS_AIRING_FIRST)})
        self.assertTrue(all('and one that has started keeps its start' in m.reason for m in found), found[0].reason)

    def test_a_move_earlier_mid_game_changes_nothing(self):
        self.move(KICKOFF - timedelta(minutes=30))
        self.run_match(now=KICKOFF + timedelta(minutes=20))
        self.assertEqual(self.event.guide_start, KICKOFF)
        self.assertIsNone(self.event.guide_behind_start)

    def test_a_move_seen_before_kickoff_still_goes_by_thesportsdb(self):
        """The rule of dev/changelog/1623 is unchanged for a game that has not started."""
        self.move(KICKOFF + timedelta(minutes=90), seen=KICKOFF - timedelta(minutes=50))
        self.run_match(now=KICKOFF - timedelta(minutes=45))
        self.assertEqual(self.event.guide_start, KICKOFF + timedelta(minutes=90))
        self.assertEqual(self.event.guide_behind_start, KICKOFF)

    def test_a_passed_placeholder_start_is_not_a_started_game(self):
        event = SportsEvent(guide_start=KICKOFF - timedelta(hours=4), previous_start=KICKOFF,
                            start_at=KICKOFF + timedelta(minutes=30), start_changed_at=KICKOFF - timedelta(hours=3))
        self.assertFalse(sports_match.kept_start(event))

    def test_it_is_left_out_of_the_trust_sample(self):
        self.move(KICKOFF + timedelta(minutes=90))
        self.run_match(now=KICKOFF + timedelta(minutes=20))
        self.assertEqual(db.session.get(SportsLeague, self.football.id).trust_sample, 0)

    def test_the_league_page_row_says_it_kept_its_start(self):
        from app import sports_view
        from app.tz_utils import get_display_tz
        self.move(KICKOFF + timedelta(minutes=90))
        self.run_match(now=KICKOFF + timedelta(minutes=20))
        notes = sports_view._game_row(self.event, sports_times.Rules().of(9001), KICKOFF + timedelta(minutes=20),
                                      get_display_tz(), False)['notes']
        self.assertTrue(any(n.startswith('It had already started when TheSportsDB moved it') for n in notes), notes)
        self.assertFalse(any(n.startswith('The guide still lists it') for n in notes), notes)
        # A move later says how much later it runs (dev/changelog/1632), except under Go by the guide.
        self.assertTrue(any('run 90 minutes later to match' in n for n in notes), notes)
        guide = sports_times.Rule(go_by=sports_times.GO_GUIDE, cover_both_minutes=90, wait_hours=24)
        notes = sports_view._game_row(self.event, guide, KICKOFF + timedelta(minutes=20), get_display_tz(), False)['notes']
        self.assertFalse(any('later to match' in n for n in notes), notes)

    def test_a_delay_entered_in_steps_stays_started_and_ends_later_by_all_of_it(self):
        """dev/docs/BUGS.md 2026-11-18 @ 03:25:38 PM: read every 30 minutes, a rain delay arrives as
        30-minute steps. Each move
        used to overwrite previous_start, so after 90 minutes of steps the game stopped reading as
        started and was shifted forward over the game on the air."""
        from app.sports_data import _store_parsed
        league = db.session.get(SportsLeague, self.football.id)
        for step in range(1, 5):
            seen = KICKOFF + timedelta(minutes=15 + 30 * (step - 1))
            reread = SportsFetch(kind=SPORTS_KIND_EVENT, target=f'event:{self.event.tsdb_id}')
            _store_parsed(league, [{'tsdb_id': self.event.tsdb_id, 'start_at': KICKOFF + timedelta(minutes=30 * step)}], seen,
                          reread)
            db.session.commit()
            self.run_match(now=seen + timedelta(minutes=5))
        event = db.session.get(SportsEvent, self.event.id)
        self.assertEqual((event.previous_start, event.guide_start), (KICKOFF, KICKOFF))
        self.assertTrue(sports_match.kept_start(event))
        self.assertEqual(sports_times.running_late(event), timedelta(hours=2))
        now = KICKOFF + timedelta(minutes=110)
        playing = sports_match.airing_now([self.event.id], now)
        self.assertEqual(len({channel for _e, channel, _s, _t in playing}), 3)
        self.assertEqual({(s, t) for _e, _c, s, t in playing},
                         {(KICKOFF, KICKOFF + timedelta(minutes=150) + timedelta(hours=2))})

    def test_a_sports_channel_holds_a_game_moved_later_mid_game_past_its_listing(self):
        """The live channel and the recording go by the same reader (dev/changelog/1632): 90 minutes
        later at the restart, the listing's channel plays on for 90 minutes past the listing."""
        self.move(KICKOFF + timedelta(minutes=90))
        self.run_match(now=KICKOFF + timedelta(minutes=20))
        after_listing = KICKOFF + timedelta(minutes=170)
        self.assertEqual(len(sports_match.airing_now([self.event.id], after_listing)), 3)

    def test_the_run_says_so_and_logs_the_move_once(self):
        self.move(KICKOFF + timedelta(minutes=90))
        with self.assertLogs('app.sports_match', level='WARNING') as logs:
            note = self.run_match(now=KICKOFF + timedelta(minutes=20))
        self.assertIn('1 game TheSportsDB moved after it had started keeps its start', note)
        self.assertTrue(any('after it had started' in line for line in logs.output), logs.output)
        with self.assertNoLogs('app.sports_match', level='WARNING'):
            self.run_match(now=KICKOFF + timedelta(minutes=40))


class CategoryTests(MatchCase):
    """A category a person tied to a league supplies the league (design 5.2)."""

    def test_a_tied_category_supplies_the_league(self):
        event = self.game(2, 1)
        db.session.add(SportsLeagueCategory(league_id=self.football.id, category_name='PFL Sunday Ticket'))
        db.session.commit()
        ch = self.channel(category='PFL Sunday Ticket')
        self.row('Football: Harborview at Ironvale', channel=ch)
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertIn('its category, PFL Sunday Ticket', m.reason)

    def test_a_replays_category_makes_a_replay(self):
        event = self.game(2, 1)
        db.session.add(SportsLeagueCategory(league_id=self.football.id, category_name='PFL REPLAY', is_replay=True))
        db.session.commit()
        self.row('Harborview Gulls at Ironvale Bears', channel=self.channel(category='PFL REPLAY'))
        self.run_match()
        (m,) = self.matches(event)
        self.assertEqual(m.airing, SPORTS_AIRING_REPLAY)

    def test_another_leagues_category_is_not_this_league(self):
        event = self.game(2, 3)
        db.session.add(SportsLeagueCategory(league_id=self.hockey.id, category_name='PHL Center Ice'))
        db.session.commit()
        self.row('Northgate Panthers at Ironvale Bears', channel=self.channel(category='PHL Center Ice'))
        self.run_match()
        self.assertEqual(self.matches(event), [])


class FieldEventTests(MatchCase):
    """Races: the series and the local date, with the name telling strong from weak (design 6.4)."""

    def setUp(self):
        super().setUp()
        self.series = self.league(9003, 'Pretend Stock Car Series', ['Pretend Stock Car Series'],
                                  sport='Motorsport')

    def test_the_local_date_not_the_utc_date(self):
        """`UNOH 200` is Sep 17 and its guide row is 00:00 UTC Sep 18."""
        event = self.race('Lakeside 200', datetime(2099, 9, 17, 23, 30), date(2099, 9, 17), self.series)
        self.row('Pretend Stock Car Series ᴸᶦᵛᵉ', sub_title='Lakeside 200', start=datetime(2099, 9, 18, 0, 0))
        self.run_match(now=datetime(2099, 9, 17, 12))
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)

    def test_practice_qualifying_classics_and_short_rows_do_not_match(self):
        event = self.race('Lakeside 200', datetime(2099, 9, 17, 23, 30), date(2099, 9, 17), self.series)
        start = datetime(2099, 9, 17, 16)
        self.row('Pretend Stock Car Series', sub_title='Championship Race, Free Practice', start=start)
        self.row('Pretend Stock Car Series Qualifying', start=start)
        self.row('Pretend Stock Car Series Classics', sub_title='Lakeside 200', start=start, minutes=187)
        self.row('Pretend Stock Car Series', sub_title='Lakeside 200', start=start, minutes=60)
        self.run_match(now=datetime(2099, 9, 17, 12))
        self.assertEqual(self.matches(event), [])

    def test_a_different_race_name_is_weak_and_names_both(self):
        event = self.race('Lakeside 200', datetime(2099, 9, 17, 23, 30), date(2099, 9, 17), self.series)
        self.row('Pretend Stock Car Series', sub_title='Lakeside 250', start=datetime(2099, 9, 17, 23, 30))
        self.run_match(now=datetime(2099, 9, 17, 12))
        (m,) = self.matches(event)
        self.assertEqual(m.strength, SPORTS_MATCH_WEAK)
        self.assertIn('"Lakeside 250"', m.reason)
        self.assertIn('"Lakeside 200"', m.reason)

    def test_replays_with_one_title_tell_first_from_later(self):
        """The Truck finale airs at 00:30 UTC and again at 07:00, 11:00 and 14:00 with one title."""
        event = self.race('Harbor 200', datetime(2099, 11, 6, 11, 30), date(2099, 11, 6), self.series)
        for hhmm in ((0, 30), (7, 0), (11, 0)):
            self.row('Pretend Stock Car Series', sub_title='Harbor 200', start=datetime(2099, 11, 7, *hhmm))
        self.run_match(now=datetime(2099, 11, 6, 12))
        self.assertEqual([m.airing for m in self.matches(event)],
                         [SPORTS_AIRING_FIRST, SPORTS_AIRING_REPLAY, SPORTS_AIRING_REPLAY])

    def grand_prix(self):
        """The Las Vegas Grand Prix's shape in prod's guide on 2026-11-18: a support series at 6:00 PM
        ET, then the race at 10:55 and 11:00 PM ET, TheSportsDB's 04:00 UTC, and a replay at 3:25 AM."""
        event = self.race('Harbor Grand Prix', datetime(2099, 11, 22, 4, 0), date(2099, 11, 21), self.series)
        for _ in range(2):
            self.row('Pretend Stock Car Series Academy', sub_title='Harbor', start=datetime(2099, 11, 21, 23, 0),
                     minutes=120)
        for _ in range(4):
            self.row('Live Harbor Pretend Stock Car Series Grand Prix', start=datetime(2099, 11, 22, 3, 55),
                     minutes=125)
        self.row('Pretend Stock Car Series - Harbor Grand Prix ᴸᶦᵛᵉ', start=datetime(2099, 11, 22, 4, 0), minutes=120)
        for _ in range(3):
            self.row('Harbor Pretend Stock Car Series Grand Prix', start=datetime(2099, 11, 22, 8, 25), minutes=125)
        return event

    def test_a_weak_listing_from_another_series_never_sets_the_start(self):
        """dev/docs/BUGS.md 2026-11-18 @ 09:04:05 AM: an F1 Academy listing at 6:00 PM ET set the Las
        Vegas Grand Prix's start, and the 82 channels carrying the race live became replays."""
        event = self.grand_prix()
        self.run_match(now=datetime(2099, 11, 21, 12))
        event = db.session.get(SportsEvent, event.id)
        self.assertEqual(event.guide_start, datetime(2099, 11, 22, 4, 0))
        by_title = {}
        for m in self.matches(event):
            by_title.setdefault(m.program_title, set()).add((m.strength, m.airing))
        self.assertEqual(by_title['Live Harbor Pretend Stock Car Series Grand Prix'],
                         {(SPORTS_MATCH_STRONG, SPORTS_AIRING_FIRST)})
        self.assertEqual(by_title['Pretend Stock Car Series - Harbor Grand Prix'],
                         {(SPORTS_MATCH_STRONG, SPORTS_AIRING_FIRST)})
        self.assertEqual(by_title['Harbor Pretend Stock Car Series Grand Prix'],
                         {(SPORTS_MATCH_STRONG, SPORTS_AIRING_REPLAY)})
        self.assertEqual({a for s, a in by_title['Pretend Stock Car Series Academy']}, {SPORTS_AIRING_UNKNOWN})

    def test_the_start_near_thesportsdb_beats_more_channels_further_off(self):
        """The race's starts are ranked as a game's are (dev/changelog/1620): an earlier strong listing on
        more channels does not outrank one at TheSportsDB's time."""
        event = self.race('Harbor Grand Prix', datetime(2099, 11, 22, 4, 0), date(2099, 11, 21), self.series)
        for _ in range(3):
            self.row('Pretend Stock Car Series', sub_title='Harbor Grand Prix', start=datetime(2099, 11, 21, 20, 0))
        self.row('Pretend Stock Car Series', sub_title='Harbor Grand Prix', start=datetime(2099, 11, 22, 4, 0))
        self.run_match(now=datetime(2099, 11, 21, 12))
        event = db.session.get(SportsEvent, event.id)
        self.assertEqual((event.guide_start, event.guide_channels), (datetime(2099, 11, 22, 4, 0), 1))

    def test_a_race_with_only_weak_listings_still_gets_a_start(self):
        """Characterization: weak listings set the start when there is nothing stronger."""
        event = self.race('Harbor Grand Prix', datetime(2099, 11, 22, 4, 0), date(2099, 11, 21), self.series)
        self.row('Pretend Stock Car Series', sub_title='Ironvale 300', start=datetime(2099, 11, 22, 4, 0))
        self.run_match(now=datetime(2099, 11, 21, 12))
        event = db.session.get(SportsEvent, event.id)
        self.assertEqual(event.guide_start, datetime(2099, 11, 22, 4, 0))

    def test_a_race_moved_later_after_it_started_keeps_its_start(self):
        """dev/docs/BUGS.md 2026-11-18 @ 03:25:38 PM, the F1 rain delay: moved two hours later at the green flag, the race
        kept a start only matchups held, the start went to the re-air nearer the new time, and the
        channels carrying the race live lost it."""
        event = self.race('Harbor Grand Prix', datetime(2099, 11, 22, 4, 0), date(2099, 11, 21), self.series)
        for _ in range(4):
            self.row('Live Harbor Pretend Stock Car Series Grand Prix', start=datetime(2099, 11, 22, 3, 55),
                     minutes=125)
        self.row('Harbor Pretend Stock Car Series Grand Prix', start=datetime(2099, 11, 22, 6, 0), minutes=125)
        self.run_match(now=datetime(2099, 11, 21, 12))
        event = db.session.get(SportsEvent, event.id)
        self.assertEqual(event.guide_start, datetime(2099, 11, 22, 3, 55))
        event.previous_start, event.start_at = event.start_at, datetime(2099, 11, 22, 6, 0)
        event.start_changed_at = datetime(2099, 11, 22, 4, 15)
        db.session.commit()
        now = datetime(2099, 11, 22, 4, 20)
        self.run_match(now=now)
        event = db.session.get(SportsEvent, event.id)
        self.assertEqual(event.guide_start, datetime(2099, 11, 22, 3, 55))
        playing = sports_match.airing_now([event.id], now)
        self.assertEqual(len(playing), 4)
        self.assertEqual({t for _e, _c, _s, t in playing}, {datetime(2099, 11, 22, 8, 0)})

    def test_onboard_driver_and_pit_lane_feeds_are_not_the_race(self):
        """The main feed is what is recorded and played (dev/docs/BUGS.md 2026-11-18 @ 09:04:05 AM)."""
        event = self.race('Harbor Grand Prix', datetime(2099, 11, 22, 4, 0), date(2099, 11, 21), self.series)
        start = datetime(2099, 11, 22, 4, 0)
        self.row('Pretend Stock Car Series Onboard', sub_title='Harbor Grand Prix', start=start)
        self.row('Pretend Stock Car Series: Driver Cam', sub_title='Harbor Grand Prix', start=start)
        self.row('Pretend Stock Car Series Pit Lane', sub_title='Harbor Grand Prix', start=start)
        self.row('Pretend Stock Car Series Data Channel', sub_title='Harbor Grand Prix', start=start)
        self.run_match(now=datetime(2099, 11, 21, 12))
        self.assertEqual(self.matches(event), [])


class SkipWordsTests(MatchCase):
    """The matcher reads each league's own words and lengths, once per run."""

    def setUp(self):
        super().setUp()
        self.series = self.league(9003, 'Pretend Stock Car Series', ['Pretend Stock Car Series'], sport='Motorsport')
        queued = mock.patch('app.scheduler.queue_sports_match', return_value=True)
        queued.start()
        self.addCleanup(queued.stop)
        self.race_event = self.race('Lakeside 200', datetime(2099, 9, 17, 23, 30), date(2099, 9, 17), self.series)
        self.when = datetime(2099, 9, 17, 23, 30)

    def titles(self, event):
        self.run_match(now=datetime(2099, 9, 17, 12))
        return sorted(m.program_title for m in self.matches(event, gone_since=None))

    def test_a_removed_word_lets_a_listing_count_and_an_added_one_keeps_it_out(self):
        self.row('Pretend Stock Car Series Classics', sub_title='Lakeside 200', start=self.when)
        self.row('Pretend Stock Car Series Chequered Flag', sub_title='Lakeside 200', start=self.when)
        self.assertEqual(self.titles(self.race_event), ['Pretend Stock Car Series Chequered Flag'])
        sports_skips.remove_word(9003, sports_skips.KIND_RACE, 'classics')
        sports_skips.add_word(9003, sports_skips.KIND_RACE, 'chequered flag')
        self.assertEqual(self.titles(self.race_event), ['Pretend Stock Car Series Classics'])

    def test_the_race_length_is_the_leagues(self):
        self.row('Pretend Stock Car Series', sub_title='Lakeside 200', start=self.when, minutes=60)
        self.assertEqual(self.titles(self.race_event), [])
        sports_skips.set_minutes(9003, sports_skips.LENGTH_RACE, 60)
        self.assertEqual(self.titles(self.race_event), ['Pretend Stock Car Series'])

    def test_a_game_reads_the_game_list_and_length(self):
        game = self.game(1, 2)
        self.row('Pretend Football League Gameday: Ironvale Bears at Harborview Gulls', start=KICKOFF)
        self.row('PFL: Ironvale Bears at Harborview Gulls', start=KICKOFF + timedelta(hours=4), minutes=60)
        self.run_match()
        self.assertEqual(len(self.matches(game)), 1)
        sports_skips.add_word(9001, sports_skips.KIND_GAME, 'gameday')
        sports_skips.set_minutes(9001, sports_skips.LENGTH_GAME, 60)
        self.run_match()
        self.assertEqual([m.program_title for m in self.matches(game, gone_since=None)],
                         ['PFL: Ironvale Bears at Harborview Gulls'])

    def test_one_config_read_per_run_whatever_the_leagues(self):
        self.game(1, 2)
        self.game(11, 12, league=self.hockey)
        with mock.patch('app.sports_skips.load_config', wraps=load_config) as read:
            self.run_match()
        self.assertEqual(read.call_count, 1)


class SkippedListingsTests(MatchCase):
    """The listings dialog's Skipped section, worked out when it opens."""

    def setUp(self):
        super().setUp()
        self.series = self.league(9003, 'Pretend Stock Car Series', ['Pretend Stock Car Series', 'PSCS'],
                                  sport='Motorsport')
        queued = mock.patch('app.scheduler.queue_sports_match', return_value=True)
        queued.start()
        self.addCleanup(queued.stop)

    def skipped(self, event):
        r = self.t.client.get(f'/api/sports/events/{event.id}/listings')
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def test_a_race_names_its_skipped_listings_grouped_with_every_reason(self):
        race = self.race('Harbor Grand Prix', datetime(2099, 11, 22, 4, 0), date(2099, 11, 21), self.series)
        self.race('Harbor Grand Prix Qualifying', datetime(2099, 11, 21, 4, 0), date(2099, 11, 20), self.series)
        for _ in range(3):
            self.row('Harbor PSCS GP Highlights', start=datetime(2099, 11, 22, 7, 0), minutes=60)
        self.row('PSCS Chequered Flag - Harbor Grand Prix', start=datetime(2099, 11, 22, 6, 0), minutes=60)
        self.row('Harbor PSCS GP: Qualifying Hlts', start=datetime(2099, 11, 22, 1, 25), minutes=60)
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 3, 55), minutes=125)
        self.row('Harbor Highlights', start=datetime(2099, 11, 22, 8, 0), minutes=60)
        data = self.skipped(race)
        got = [(g['title'], g['channels'], g['why']) for g in data['skipped']]
        self.assertEqual(got, [
            ('PSCS Chequered Flag - Harbor Grand Prix', 1,
             'It is 60 minutes long, shorter than the 120 a race listing needs.'),
            ('Harbor PSCS GP Highlights', 3,
             'It says "highlights", and it is 60 minutes long, shorter than the 120 a race listing needs.'),
        ], "the qualifying's highlights are its own, the race listing counts, and a listing not naming the series is not shown")
        self.assertEqual((data['league'], data['matchup']), ('Pretend Stock Car Series', False))

    def test_a_game_shows_only_listings_naming_both_teams(self):
        game = self.game(1, 2)
        self.row('Pretend Football League In-Game Live: Ironvale Bears at Harborview Gulls', start=KICKOFF, minutes=60)
        self.row('PFL Pregame: Harborview Gulls', start=KICKOFF - timedelta(hours=1), minutes=60)
        self.row('PFL Highlights Factory', start=KICKOFF, minutes=30)
        data = self.skipped(game)
        self.assertEqual([(g['title'], g['why']) for g in data['skipped']], [
            ('Pretend Football League In-Game Live: Ironvale Bears at Harborview Gulls',
             'It says "in game", and it is 60 minutes long, shorter than the 90 a game listing needs.')])
        self.assertTrue(data['matchup'])


class SessionOfTests(unittest.TestCase):
    """What a field event or a listing names (dev/changelog/1633), on TheSportsDB's and prod's guide
    spellings, with the series' own names swapped for made-up ones."""

    def test_thesportsdbs_names(self):
        S = sports_match.Session
        for name, want in (
                ('Harbor Grand Prix', S(sports_match.SESSION_RACE)),
                ('Harbor Grand Prix Practice 1', S(sports_match.SESSION_PRACTICE, 1)),
                ('Harbor Grand Prix Practice 3', S(sports_match.SESSION_PRACTICE, 3)),
                ('Harbor Grand Prix Qualifying', S(sports_match.SESSION_QUALIFYING)),
                ('Harbor Grand Prix Sprint', S(sports_match.SESSION_SPRINT)),
                ('Harbor Grand Prix Sprint Qualifying', S(sports_match.SESSION_SPRINT_QUALIFYING)),
                ('Harbor Grand Final Qualifying Race 35', S(sports_match.SESSION_QUALIFYING, 35)),
                ('Harbor Grand Final Top 10 Shootout Race 36', S(sports_match.SESSION_SHOOTOUT, 36)),
                ('Harbor Grand Final Race 37', S(sports_match.SESSION_RACE)),
                ('The Duel at Harbor', S(sports_match.SESSION_RACE))):
            self.assertEqual(sports_match.session_of(sports_match.normalize(name)), want, name)

    def test_the_guides_spellings(self):
        S = sports_match.Session
        for text, want in (
                ('Live Harbor F1 GP: Practice 1', S(sports_match.SESSION_PRACTICE, 1)),
                ('Harbor Grand Prix Practice-2 ᴸᶦᵛᵉ', S(sports_match.SESSION_PRACTICE, 2)),
                ('Live: Formula 1 Harbor Grand Prix: 1st Practice', S(sports_match.SESSION_PRACTICE, 1)),
                ('Harbor Grand Prix Qualification ᴸᶦᵛᵉ', S(sports_match.SESSION_QUALIFYING)),
                ('Pretend Sprint Cup Series: Harbor 400', S(sports_match.SESSION_RACE))):
            self.assertEqual(sports_match.session_of(sports_match.normalize(text)), want, text)

    def test_p1_p2_and_p3_are_practices(self):
        """dev/docs/BUGS.md 2026-11-20: `FIA Formula 1: Las Vegas P2` was read as a race listing."""
        S = sports_match.Session
        for text, want in (
                ('FIA Pretend Series: Harbor P1', S(sports_match.SESSION_PRACTICE, 1)),
                ('FIA Pretend Series World Championship - FIA Pretend Series: Harbor P2', S(sports_match.SESSION_PRACTICE, 2)),
                ('FIA Pretend Series: Harbor P3 ᴸᶦᵛᵉ', S(sports_match.SESSION_PRACTICE, 3)),
                # Not a session: no fourth practice, and letters inside a word.
                ('Pretend Series: Harbor P4', S(sports_match.SESSION_RACE)),
                ('Pretend Series: Harbor GP2 Support', S(sports_match.SESSION_RACE)),
                ('Pretend Series: Harbor MP3 Special', S(sports_match.SESSION_RACE))):
            self.assertEqual(sports_match.session_of(sports_match.normalize(text), short=True), want, text)

    def test_the_short_name_is_read_only_where_it_is_asked_for(self):
        """An event's own name and a channel's name are never read this way: a padel tournament's
        tier is `P1`."""
        S = sports_match.Session
        for text in ('Premier Padel Milano P1', 'FIA Pretend Series: Harbor P2'):
            self.assertEqual(sports_match.session_of(sports_match.normalize(text)), S(sports_match.SESSION_RACE), text)
        event = SimpleNamespace(home_team_id=0, away_team_id=0, name='Premier Padel Milano P1')
        self.assertEqual(sports_match.event_session(event), S(sports_match.SESSION_RACE))


class SessionTests(MatchCase):
    """Practice, qualifying, shootouts and sprints match as their own events (dev/changelog/1633), in
    the shape of prod's Las Vegas and Adelaide weekends of 2026-11-18."""

    def setUp(self):
        super().setUp()
        self.series = self.league(9003, 'Pretend Stock Car Series', ['Pretend Stock Car Series', 'PSCS'],
                                  sport='Motorsport')

    def weekend(self):
        ev = {}
        for key, name, start, local in (
                ('p1', 'Harbor Grand Prix Practice 1', datetime(2099, 11, 20, 0, 30), date(2099, 11, 19)),
                ('p2', 'Harbor Grand Prix Practice 2', datetime(2099, 11, 20, 4, 0), date(2099, 11, 19)),
                ('p3', 'Harbor Grand Prix Practice 3', datetime(2099, 11, 21, 0, 30), date(2099, 11, 20)),
                ('q', 'Harbor Grand Prix Qualifying', datetime(2099, 11, 21, 4, 0), date(2099, 11, 20)),
                ('race', 'Harbor Grand Prix', datetime(2099, 11, 22, 4, 0), date(2099, 11, 21))):
            ev[key] = self.race(name, start, local, self.series)
        return ev

    def titles(self, event):
        return {(m.program_title, m.strength, m.airing) for m in self.matches(event)}

    def test_two_live_marked_channels_do_not_make_a_pre_session_block_live(self):
        """Abu Dhabi Qualifying (dev/docs/BUGS.md 2026-12-23): 2 marked channels of a pre-session block
        on many more made the whole block live, and it outranked the marked listings at the start."""
        ev = self.weekend()
        early, start = datetime(2099, 11, 21, 3, 20), datetime(2099, 11, 21, 4, 0)
        for _ in range(8):
            self.row('Live Harbor PSCS GP: Qualifying', start=early, minutes=160)
        for _ in range(2):
            self.row('Harbor PSCS GP: Qualifying ᴸᶦᵛᵉ', start=early, minutes=160)
        for _ in range(5):
            self.row('Harbor PSCS GP: Qualifying ᴸᶦᵛᵉ', start=start, minutes=90)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual(db.session.get(SportsEvent, ev['q'].id).guide_start, start)

    def test_a_start_mostly_marked_live_still_beats_a_bigger_unmarked_one(self):
        ev = self.weekend()
        early, start = datetime(2099, 11, 21, 3, 20), datetime(2099, 11, 21, 4, 0)
        for _ in range(8):
            self.row('Live Harbor PSCS GP: Qualifying', start=early, minutes=160)
        self.row('Harbor PSCS GP: Qualifying', start=start, minutes=90)
        for _ in range(3):
            self.row('Harbor PSCS GP: Qualifying ᴸᶦᵛᵉ', start=start, minutes=90)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual(db.session.get(SportsEvent, ev['q'].id).guide_start, start)

    def test_a_listing_that_shortens_the_weekend_s_name_is_a_strong_match(self):
        """`Formula 1 : Las Vegas Practice 2` for the Las Vegas Grand Prix's Practice 2
        (dev/changelog/2220): the place without `Grand Prix`, and `FIA ... World` as filler."""
        ev = self.weekend()
        self.row('PSCS : Harbor Practice 2', start=datetime(2099, 11, 20, 3, 45), minutes=100)
        self.row('FIA PSCS World Championship: Harbor P2', start=datetime(2099, 11, 20, 3, 45), minutes=100)
        self.row('PSCS : Lakeside Practice 2', start=datetime(2099, 11, 20, 3, 45), minutes=100)
        self.row('PSCS : Harbor', start=datetime(2099, 11, 22, 3, 55), minutes=125)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual({(t, s) for t, s, _a in self.titles(ev['p2'])},
                         {('PSCS : Harbor Practice 2', SPORTS_MATCH_STRONG),
                          ('FIA PSCS World Championship: Harbor P2', SPORTS_MATCH_STRONG),
                          ('PSCS : Lakeside Practice 2', SPORTS_MATCH_WEAK)})
        self.assertEqual({(t, s) for t, s, _a in self.titles(ev['race'])}, {('PSCS : Harbor', SPORTS_MATCH_STRONG)})

    def test_a_race_a_guide_split_in_two_matches_from_the_first_piece(self):
        """Adelaide's Race 35 (dev/docs/BUGS.md 2026-12-23): a 15-minute listing over the start and a
        second one after it under the same title matched neither half."""
        ev = self.weekend()
        ch = self.channel()
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 3, 45), minutes=15, channel=ch)
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 4, 0), minutes=125, channel=ch)
        self.run_match(now=datetime(2099, 11, 19, 12))
        (m,) = self.matches(ev['race'])
        self.assertEqual((m.program_start_time, m.program_stop_time),
                         (datetime(2099, 11, 22, 3, 45), datetime(2099, 11, 22, 6, 5)))
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)

    def test_half_hour_blocks_under_one_title_are_not_joined_into_a_race(self):
        ev = self.weekend()
        ch = self.channel()
        for i in range(6):
            self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 3, 0) + timedelta(minutes=30 * i),
                     minutes=30, channel=ch)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual(self.matches(ev['race']), [])

    def test_a_pre_race_show_longer_than_a_split_piece_is_not_joined(self):
        """A 45-minute block before the race under the same title is a show of its own: the race
        keeps the start it matched at."""
        ev = self.weekend()
        ch = self.channel()
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 3, 10), minutes=45, channel=ch)
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 3, 55), minutes=125, channel=ch)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual([m.program_start_time for m in self.matches(ev['race'])], [datetime(2099, 11, 22, 3, 55)])

    def test_a_race_and_its_replay_under_one_title_stay_two_listings(self):
        ev = self.weekend()
        ch = self.channel()
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 3, 55), minutes=125, channel=ch)
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 6, 0), minutes=125, channel=ch)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual([m.program_start_time for m in self.matches(ev['race'])],
                         [datetime(2099, 11, 22, 3, 55), datetime(2099, 11, 22, 6, 0)])

    def test_each_session_matches_its_own_event_and_never_the_race(self):
        ev = self.weekend()
        self.row('Live Harbor PSCS GP: Practice 1', start=datetime(2099, 11, 20, 0, 0), minutes=115)
        for _ in range(2):
            self.row('Live Harbor PSCS GP: Practice 2', start=datetime(2099, 11, 20, 3, 45), minutes=100)
        self.row('Harbor PSCS GP: Practice 2', start=datetime(2099, 11, 20, 10, 15), minutes=75)
        self.row('PSCS Racing - Harbor Grand Prix, Practice 3 ᴸᶦᵛᵉ', start=datetime(2099, 11, 21, 0, 15), minutes=115)
        self.row('Live Harbor PSCS GP: Qualifying', start=datetime(2099, 11, 21, 3, 0), minutes=180)
        self.row('Live Harbor PSCS Grand Prix', start=datetime(2099, 11, 22, 3, 55), minutes=125)
        self.run_match(now=datetime(2099, 11, 19, 12))
        first, replay = SPORTS_AIRING_FIRST, SPORTS_AIRING_REPLAY
        self.assertEqual(self.titles(ev['p1']), {('Live Harbor PSCS GP: Practice 1', SPORTS_MATCH_STRONG, first)})
        self.assertEqual(self.titles(ev['p2']), {('Live Harbor PSCS GP: Practice 2', SPORTS_MATCH_STRONG, first),
                                                 ('Harbor PSCS GP: Practice 2', SPORTS_MATCH_STRONG, replay)})
        self.assertEqual({t for t, _s, _a in self.titles(ev['p3'])}, {'PSCS Racing - Harbor Grand Prix, Practice 3'})
        self.assertEqual(self.titles(ev['q']), {('Live Harbor PSCS GP: Qualifying', SPORTS_MATCH_STRONG, first)})
        self.assertEqual(self.titles(ev['race']), {('Live Harbor PSCS Grand Prix', SPORTS_MATCH_STRONG, first)})
        race, quali = (db.session.get(SportsEvent, ev[k].id) for k in ('race', 'q'))
        self.assertEqual(race.guide_start, datetime(2099, 11, 22, 3, 55), "a session's listing never sets the race's")
        self.assertEqual(quali.guide_start, datetime(2099, 11, 21, 3, 0))
        self.assertIn('the qualifying, and the listing names this race weekend', self.matches(ev['q'])[0].reason)

    def test_a_p2_listing_is_practice_2s_and_never_the_races(self):
        """dev/docs/BUGS.md 2026-11-20: three channels listed `FIA Formula 1: Las Vegas P2` for 100
        minutes, which was read as a race listing and matched nothing."""
        ev = self.weekend()
        self.row('FIA PSCS: Harbor P2', start=datetime(2099, 11, 20, 4, 0), minutes=100)
        self.row('FIA PSCS: Harbor Grand Prix P3', start=datetime(2099, 11, 21, 0, 30), minutes=90)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual({t for t, _s, _a in self.titles(ev['p2'])}, {'FIA PSCS: Harbor P2'})
        self.assertEqual(self.titles(ev['p3']), {('FIA PSCS: Harbor Grand Prix P3', SPORTS_MATCH_STRONG,
                                                  SPORTS_AIRING_FIRST)})
        for key in ('p1', 'q', 'race'):
            self.assertEqual(self.matches(ev[key]), [], key)

    def test_p2_is_not_a_practice_in_a_league_that_is_not_a_motorsport(self):
        tour = self.league(9004, 'Pretend Padel Tour', ['Pretend Padel Tour'], sport='Padel')
        final = self.race('Harbor P2', datetime(2099, 11, 20, 4, 0), date(2099, 11, 19), tour)
        self.row('Pretend Padel Tour: Harbor P2', start=datetime(2099, 11, 20, 4, 0), minutes=180)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual([m.strength for m in self.matches(final)], [SPORTS_MATCH_STRONG])

    def test_matched_sessions_count_toward_the_leagues_trust(self):
        """Question 1(b) of dev/changelog/1629: F1 reaches 10 measured events in two weekends."""
        ev = self.weekend()
        for key, title in (('p1', 'Practice 1'), ('p2', 'Practice 2'), ('p3', 'Practice 3'), ('q', 'Qualifying')):
            self.row(f'Live Harbor PSCS GP: {title}', start=ev[key].start_at, minutes=90)
        self.row('Live Harbor PSCS Grand Prix', start=ev['race'].start_at, minutes=125)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual(db.session.get(SportsLeague, self.series.id).trust_sample, 5)

    def test_a_listing_naming_no_race_on_a_session_day_matches_nothing(self):
        """`Formula 1` on qualifying day is as likely the qualifying, so it is matched to the race only
        on a day the race is the one event (dev/changelog/1633)."""
        ev = self.weekend()
        self.row('Live PSCS', start=datetime(2099, 11, 21, 3, 0), minutes=180)
        self.row('PSCS Racing', start=datetime(2099, 11, 21, 3, 5), minutes=180)
        self.row('PSCS Racing', start=datetime(2099, 11, 22, 3, 55), minutes=180)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual([m.program_start_time for m in self.matches(ev['race'])], [datetime(2099, 11, 22, 3, 55)])
        for key in ('p1', 'p2', 'p3', 'q'):
            self.assertEqual(self.matches(ev[key]), [], key)

    def test_a_race_replay_on_practice_day_is_not_a_weak_practice_match(self):
        """Prod's Las Vegas Practice 1, the only event on its day, held 84 weak matches from another
        race's replay and the year before's."""
        p1 = self.race('Harbor Grand Prix Practice 1', datetime(2099, 11, 20, 0, 30), date(2099, 11, 19), self.series)
        self.row('PSCS', sub_title='Ironvale Grand Prix', start=datetime(2099, 11, 19, 20, 0), minutes=150)
        self.row('Harbor PSCS Grand Prix 2098', start=datetime(2099, 11, 19, 22, 0), minutes=150)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual(self.matches(p1), [])

    def test_placeholders_pre_shows_highlights_and_short_listings_are_not_sessions(self):
        ev = self.weekend()
        self.row('Next EVENT: PSCS Harbor Grand Prix Practice-1 on 2099-11-19 at 07:30PM EST',
                 start=datetime(2099, 11, 19, 20, 0), minutes=222)
        self.row('PSCS Pre Qualifying - Harbor Grand Prix', start=datetime(2099, 11, 21, 3, 0), minutes=55)
        self.row('Harbor PSCS GP: Qualifying Hlts', start=datetime(2099, 11, 21, 8, 10), minutes=60)
        self.row('Live Harbor PSCS GP: Qualifying', start=datetime(2099, 11, 21, 3, 50), minutes=20)
        self.run_match(now=datetime(2099, 11, 19, 12))
        for key in ev:
            self.assertEqual(self.matches(ev[key]), [], key)

    def test_another_series_practice_with_several_practices_that_day_matches_none(self):
        """`F1 Academy: Practice` beside the weekend's three practices."""
        ev = self.weekend()
        self.row('Live PSCS Academy: Practice', start=datetime(2099, 11, 20, 1, 55), minutes=55)
        self.run_match(now=datetime(2099, 11, 19, 12))
        for key in ('p1', 'p2', 'p3'):
            self.assertEqual(self.matches(ev[key]), [], key)

    def test_a_sprint_and_its_qualifying_are_their_own_events(self):
        sq = self.race('Harbor Grand Prix Sprint Qualifying', datetime(2099, 11, 20, 20, 30), date(2099, 11, 20),
                       self.series)
        sprint = self.race('Harbor Grand Prix Sprint', datetime(2099, 11, 21, 16, 0), date(2099, 11, 21), self.series)
        race = self.race('Harbor Grand Prix', datetime(2099, 11, 22, 18, 0), date(2099, 11, 22), self.series)
        self.row('Live Harbor PSCS GP: Sprint Qualifying', start=datetime(2099, 11, 20, 20, 15), minutes=75)
        self.row('Live Harbor PSCS GP: Sprint', start=datetime(2099, 11, 21, 15, 45), minutes=60)
        self.run_match(now=datetime(2099, 11, 19, 12))
        self.assertEqual({t for t, _s, _a in self.titles(sq)}, {'Live Harbor PSCS GP: Sprint Qualifying'})
        self.assertEqual({t for t, _s, _a in self.titles(sprint)}, {'Live Harbor PSCS GP: Sprint'})
        self.assertEqual(self.matches(race), [])

    def test_three_qualifyings_in_one_band_go_by_number_then_by_the_nearest_start(self):
        """Adelaide's shape: a qualifying and a race each of three days, so a day's band holds two or
        three of each kind, and a session is rarely the only one of its day (dev/changelog/1633)."""
        ev = {}
        for key, name, start in (
                ('q35', 'Harbor Grand Final Qualifying Race 35', datetime(2099, 11, 27, 2, 40)),
                ('r35', 'Harbor Grand Final Race 35', datetime(2099, 11, 27, 5, 50)),
                ('q36', 'Harbor Grand Final Qualifying Race 36', datetime(2099, 11, 28, 1, 15)),
                ('s36', 'Harbor Grand Final Top 10 Shootout Race 36', datetime(2099, 11, 28, 2, 5)),
                ('r36', 'Harbor Grand Final Race 36', datetime(2099, 11, 28, 4, 50)),
                ('q37', 'Harbor Grand Final Qualifying Race 37', datetime(2099, 11, 29, 1, 15)),
                ('r37', 'Harbor Grand Final Race 37', datetime(2099, 11, 29, 4, 45))):
            ev[key] = self.race(name, start, start.date(), self.series)
        self.row('PSCS: Qualifying Race 36', start=datetime(2099, 11, 28, 1, 10), minutes=60)
        self.row('PSCS Qualifying', start=datetime(2099, 11, 29, 1, 15), minutes=45)
        self.row('PSCS Qualifying', start=datetime(2099, 11, 28, 13, 0), minutes=45)
        self.row('PSCS Top 10 Shootout', start=datetime(2099, 11, 28, 2, 0), minutes=40)
        self.run_match(now=datetime(2099, 11, 26, 12))
        starts = {k: [m.program_start_time for m in self.matches(e)] for k, e in ev.items()}
        self.assertEqual(starts['q36'], [datetime(2099, 11, 28, 1, 10)])
        self.assertEqual(starts['q37'], [datetime(2099, 11, 29, 1, 15)])
        self.assertEqual(starts['s36'], [datetime(2099, 11, 28, 2, 0)])
        self.assertEqual(starts['q35'], [])
        self.assertIn('the one starting nearest it', self.matches(ev['q37'])[0].reason)


class RaceWeekendTests(MatchCase):
    """A race listing on a weekend of races on consecutive days, in the shape of prod's guide for
    Supercars' Adelaide round on 2026-11-24 (dev/docs/BUGS.md 2026-11-24): a race day's band holds the
    race, the day before's and after's, and their qualifying and shootouts, so a listing that names the
    race by number only, or not at all, matched nothing. The league is Supercars' id for its built-in
    one-hour race length; its name and the listings' are made up."""

    def setUp(self):
        super().setUp()
        self.series = self.league(4489, 'Pretend Touring Car Series', ['Pretend Touring Car Series', 'PTCS'],
                                  sport='Motorsport', current_season='2099')
        self.ev = {}
        for key, name, start in (
                ('p2', 'Harbor Grand Final Practice 2', datetime(2099, 11, 26, 23, 30)),
                ('q35', 'Harbor Grand Final Qualifying Race 35', datetime(2099, 11, 27, 2, 40)),
                ('r35', 'Harbor Grand Final Race 35', datetime(2099, 11, 27, 5, 50)),
                ('q36', 'Harbor Grand Final Qualifying Race 36', datetime(2099, 11, 28, 1, 15)),
                ('s36', 'Harbor Grand Final Top 10 Shootout Race 36', datetime(2099, 11, 28, 2, 5)),
                ('r36', 'Harbor Grand Final Race 36', datetime(2099, 11, 28, 4, 50)),
                ('r37', 'Harbor Grand Final Race 37', datetime(2099, 11, 29, 4, 45))):
            self.ev[key] = self.race(name, start, (start + timedelta(hours=10)).date(), self.series)
            self.ev[key].season, self.ev[key].round = '2099', 14
        db.session.commit()

    maxDiff = None

    def found(self, key, **kw):
        return [(m.program_title, m.program_sub_title, m.program_start_time, m.strength, m.airing)
                for m in self.matches(self.ev[key], **kw)]

    def test_adelaides_race_listings_match_their_race_and_its_shows_do_not(self):
        at = lambda h, m: datetime(2099, 11, 27, h, m)  # noqa: E731
        champ = [self.channel('PTCS Championship') for _ in range(2)]
        for ch in champ:
            self.row('PTCS Championship', sub_title='PTCS: Race 35', start=at(4, 45), minutes=150, channel=ch)
            self.row('PTCS Championship', sub_title='PTCS: Race 35', start=at(8, 0), minutes=90, channel=ch)
            self.row('PTCS Championship', sub_title='PTCS: Friday Supports', start=at(3, 20), minutes=85, channel=ch)
        self.row('LIVE: PTCS Harbor Grand Final - Race 35', start=at(5, 50), minutes=85)
        self.row('PTCS : Harbor PTCS Race 35 (KAYO) ᴸᶦᵛᵉ', start=at(5, 50), minutes=85)
        self.row('PTCS Harbor Grand Final - Race 35', start=at(8, 30), minutes=60)
        self.row('LIVE: PTCS Harbor Grand Final - The Grid', start=at(4, 45), minutes=65)
        self.row('PTCS : PTCS Harbor Grand Final ᴸᶦᵛᵉ', start=at(4, 45), minutes=65)
        self.row('PTCS Mini - 2098 Harbor Race 35', start=at(13, 40), minutes=21)
        self.run_match(now=datetime(2099, 11, 24, 12))
        first, replay, strong = SPORTS_AIRING_FIRST, SPORTS_AIRING_REPLAY, SPORTS_MATCH_STRONG
        self.assertEqual(sorted(self.found('r35')), sorted([
            ('PTCS Championship', 'PTCS: Race 35', at(4, 45), strong, first),
            ('PTCS Championship', 'PTCS: Race 35', at(4, 45), strong, first),
            ('PTCS Harbor Grand Final - Race 35', None, at(5, 50), strong, first),
            ('PTCS : Harbor PTCS Race 35 (KAYO)', None, at(5, 50), strong, first),
            ('PTCS Championship', 'PTCS: Race 35', at(8, 0), strong, replay),
            ('PTCS Championship', 'PTCS: Race 35', at(8, 0), strong, replay),
            ('PTCS Harbor Grand Final - Race 35', None, at(8, 30), strong, replay)]))
        self.assertEqual(db.session.get(SportsEvent, self.ev['r35'].id).guide_start, at(5, 50))
        self.assertIn('the listing names race 35', self.matches(self.ev['r35'])[0].reason)
        for key in ('p2', 'q35', 'q36', 's36', 'r36', 'r37'):
            self.assertEqual(self.found(key), [], key)

    def test_a_listing_naming_no_race_goes_to_the_race_starting_nearest_it(self):
        r36 = self.ev['r36'].start_at
        self.row('PTCS Championship', start=r36 - timedelta(minutes=10), minutes=150)
        self.row('PTCS Harbor Grand Final', start=r36 - timedelta(minutes=10), minutes=150)
        self.row('PTCS Grand Final Countdown Show', start=r36 - timedelta(minutes=30), minutes=120)
        self.run_match(now=datetime(2099, 11, 24, 12))
        got = {(t, s) for t, _sub, _at, s, _a in self.found('r36')}
        self.assertEqual(got, {('PTCS Championship', SPORTS_MATCH_STRONG), ('PTCS Harbor Grand Final', SPORTS_MATCH_STRONG)})
        reasons = {m.reason for m in self.matches(self.ev['r36'])}
        self.assertEqual(reasons, {'Matched on the series and the date. The listing does not say which race, and '
                                   'this is the race starting nearest it, 10 minutes from it.'})
        for key in ('r35', 'r37', 'q36', 's36'):
            self.assertEqual(self.found(key), [], key)

    def test_the_nearest_race_match_is_weak_when_the_listing_says_more(self):
        r37 = self.ev['r37'].start_at
        self.row('PTCS Harbor Street Party', start=r37 - timedelta(minutes=15), minutes=120)
        self.run_match(now=datetime(2099, 11, 24, 12))
        [match] = self.matches(self.ev['r37'])
        self.assertEqual(match.strength, SPORTS_MATCH_WEAK)
        self.assertIn('the race starting nearest it, 15 minutes from it, but the guide calls it', match.reason)

    def test_a_listing_naming_no_race_far_from_every_race_or_over_before_it_matches_none(self):
        r36 = self.ev['r36'].start_at
        self.row('PTCS Championship', start=r36 - timedelta(hours=2), minutes=150)
        self.row('PTCS Championship', start=r36 - timedelta(minutes=70), minutes=70)
        self.run_match(now=datetime(2099, 11, 24, 12))
        for key in self.ev:
            self.assertEqual(self.found(key), [], key)

    def test_a_listing_numbering_another_race_is_never_this_one(self):
        """A replay of last round's `Race 34` on a day this round's Race 35 is the only event."""
        alone = self.race('Lakeside Race 35', datetime(2099, 12, 6, 5, 0), date(2099, 12, 6), self.series)
        self.row('PTCS - Sandown Race 34', start=datetime(2099, 12, 6, 1, 0), minutes=60)
        self.row('PTCS: Race 35', start=datetime(2099, 12, 6, 4, 55), minutes=90)
        self.run_match(now=datetime(2099, 12, 4, 12))
        self.assertEqual([(m.program_title, m.strength) for m in self.matches(alone)],
                         [('PTCS: Race 35', SPORTS_MATCH_STRONG)])

    def test_a_listing_counting_the_weekends_races_goes_to_that_race(self):
        """dev/docs/BUGS.md 2026-11-26: six channels listed Adelaide's races as `2026 Supercars
        Championship` / `Adelaide Grand Final - Race 1`, `- Race 2`, `- Race 3`, and the rule that a
        listing numbering another race is never this one refused all of them, leaving Race 37 one
        channel."""
        for n, key in ((1, 'r35'), (2, 'r36'), (3, 'r37')):
            start = self.ev[key].start_at
            for _ in range(2):
                self.row('2099 PTCS Championship ᴺᵉʷ', sub_title=f'Harbor Grand Final - Race {n}', start=start,
                         minutes=150)
        self.run_match(now=datetime(2099, 11, 24, 12))
        for n, key in ((1, 'r35'), (2, 'r36'), (3, 'r37')):
            got = self.matches(self.ev[key])
            self.assertEqual([(m.program_sub_title, m.strength, m.airing) for m in got],
                             [(f'Harbor Grand Final - Race {n}', SPORTS_MATCH_STRONG, SPORTS_AIRING_FIRST)] * 2, key)
            self.assertEqual(got[0].reason, f'Matched on the series and the date, and the listing names race {n} '
                                            f'of the weekend, which is {self.ev[key].name}.')
        for key in ('p2', 'q35', 'q36', 's36'):
            self.assertEqual(self.found(key), [], key)

    def test_a_weekend_numbered_replay_matches_only_when_it_names_the_weekend(self):
        r36 = self.ev['r36'].start_at
        self.row('PTCS', sub_title='Harbor Grand Final - Race 2', start=r36 + timedelta(hours=3), minutes=90)
        self.row('PTCS: Race 2', start=r36 + timedelta(hours=5), minutes=90)
        self.row('PTCS Lakeside - Race 2', start=r36 + timedelta(hours=6), minutes=90)
        self.row('PTCS Lakeside - Race 2', start=r36 - timedelta(minutes=5), minutes=150)
        self.run_match(now=datetime(2099, 11, 24, 12))
        self.assertEqual([(m.program_title, m.program_sub_title, m.program_start_time, m.strength)
                          for m in self.matches(self.ev['r36'])],
                         [('PTCS Lakeside - Race 2', None, r36 - timedelta(minutes=5), SPORTS_MATCH_WEAK),
                          ('PTCS', 'Harbor Grand Final - Race 2', r36 + timedelta(hours=3), SPORTS_MATCH_STRONG)])

    def test_a_number_past_the_weekends_races_matches_none(self):
        """Last round's `Race 34` replayed on this round's race day, and a `Race 4` on a three-race weekend."""
        r36 = self.ev['r36'].start_at
        self.row('PTCS Sandown - Race 34', start=r36 - timedelta(minutes=5), minutes=120)
        self.row('PTCS Harbor Grand Final - Race 4', start=r36 - timedelta(minutes=5), minutes=150)
        self.run_match(now=datetime(2099, 11, 24, 12))
        for key in self.ev:
            self.assertEqual(self.found(key), [], key)

    def test_the_weekend_is_counted_whole_when_its_first_races_are_past(self):
        """By the last race the run no longer holds the first two (LOOKBACK): `Race 3` is still Race 37,
        and `Race 1` is never read as the one race left."""
        r37 = self.ev['r37'].start_at
        self.row('PTCS', sub_title='Harbor Grand Final - Race 3', start=r37, minutes=150)
        self.row('PTCS', sub_title='Lakeside - Race 1', start=r37, minutes=150)
        self.run_match(now=r37 - timedelta(hours=4))
        self.assertEqual([(m.program_sub_title, m.strength) for m in self.matches(self.ev['r37'])],
                         [('Harbor Grand Final - Race 3', SPORTS_MATCH_STRONG)])

    def test_the_seasons_own_year_says_nothing_about_which_race(self):
        r35 = self.ev['r35'].start_at
        self.row('2099 PTCS Championship', start=r35, minutes=90)
        self.row('2098 PTCS Championship', start=r35, minutes=90)
        self.run_match(now=datetime(2099, 11, 24, 12))
        self.assertEqual({(m.program_title, m.strength) for m in self.matches(self.ev['r35'])},
                         {('2099 PTCS Championship', SPORTS_MATCH_STRONG), ('2098 PTCS Championship', SPORTS_MATCH_WEAK)})


class StorageTests(MatchCase):
    """A match survives an import, is marked gone rather than deleted, and a rejection sticks (design 9)."""

    def test_a_reimport_keeps_the_same_match(self):
        event = self.game(2, 1)
        ch, entry = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        (before,) = self.matches(event)
        db.session.delete(db.session.get(EPGEntry, entry.id))
        db.session.commit()
        make_epg_entry(ch, title='PFL Football ᴸᶦᵛᵉ', sub_title='Harborview Gulls at Ironvale Bears',
                       start_time=KICKOFF, duration_minutes=180)
        db.session.commit()
        self.run_match()
        (after,) = self.matches(event)
        self.assertEqual(after.id, before.id)
        self.assertIsNone(after.gone_since)

    def test_a_row_no_longer_listed_is_marked_gone_not_deleted(self):
        event = self.game(2, 1)
        _, entry = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        db.session.delete(db.session.get(EPGEntry, entry.id))
        db.session.commit()
        self.run_match()
        (m,) = self.matches(event)
        self.assertIsNotNone(m.gone_since)

    def test_a_game_past_the_end_of_a_shorter_guide_loses_its_matches(self):
        """The whole guide got shorter and a game past its new end kept its matches on listings that
        were gone (dev/docs/BUGS.md 2026-12-23)."""
        near, far = self.game(2, 1), self.game(3, 4, start=KICKOFF + timedelta(days=5))
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        _, entry = self.row('PFL Football', sub_title='Saint-Rémy Comets at Northgate Panthers',
                            start=KICKOFF + timedelta(days=5))
        self.run_match()
        (m,) = self.matches(far)
        self.assertIsNone(m.gone_since)
        db.session.delete(db.session.get(EPGEntry, entry.id))
        db.session.commit()
        note = self.run_match()
        (m,) = self.matches(far)
        self.assertIsNotNone(m.gone_since)
        self.assertIn('Marked 1 match gone on listings past the end of the guide.', note)
        self.assertIsNone(db.session.get(SportsEvent, far.id).guide_start, 'the start those listings gave goes too')
        self.assertIsNotNone(db.session.get(SportsEvent, near.id).guide_start)
        (kept,) = self.matches(near)
        self.assertIsNone(kept.gone_since)
        self.assertNotIn('past the end of the guide', self.run_match())

    def test_a_rejected_match_stays_rejected(self):
        event = self.game(2, 1)
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        (m,) = self.matches(event)
        m.rejected_at = NOW
        db.session.commit()
        self.run_match()
        (m,) = self.matches(event)
        self.assertIsNotNone(m.rejected_at)


class OffInBothTests(MatchCase):
    """A game TheSportsDB's latest answer leaves out and ESPN calls off is left out of the matcher;
    either one alone is not enough (dev/changelog/2267)."""

    SUB = 'Harborview Gulls at Ironvale Bears'

    def mark(self, event, missing=False, off=None):
        event = db.session.get(SportsEvent, event.id)
        event.missing_since = NOW if missing else None
        event.espn_called_off, event.espn_called_off_at = off, (NOW if off else None)
        db.session.commit()

    def test_a_game_both_dropped_loses_its_matches_and_its_start(self):
        event = self.game(2, 1)
        self.row('PFL Football', sub_title=self.SUB)
        self.run_match()
        (m,) = self.matches(event)
        self.assertIsNone(m.gone_since)
        self.assertIsNotNone(db.session.get(SportsEvent, event.id).guide_start)
        self.mark(event, missing=True, off='canceled')
        note = self.run_match()
        (m,) = self.matches(event)
        self.assertIsNotNone(m.gone_since)
        self.assertIsNone(db.session.get(SportsEvent, event.id).guide_start)
        self.assertIn('Left out 1 game that TheSportsDB no longer lists and ESPN calls off.', note)

    def test_missing_alone_keeps_its_matches(self):
        event = self.game(2, 1)
        self.row('PFL Football', sub_title=self.SUB)
        self.mark(event, missing=True)
        note = self.run_match()
        (m,) = self.matches(event)
        self.assertIsNone(m.gone_since)
        self.assertNotIn('Left out', note)

    def test_espn_alone_keeps_its_matches(self):
        event = self.game(2, 1)
        self.row('PFL Football', sub_title=self.SUB)
        self.mark(event, off='postponed')
        self.run_match()
        (m,) = self.matches(event)
        self.assertIsNone(m.gone_since)

    def test_the_other_copy_of_the_game_takes_the_listing(self):
        """Two TheSportsDB events for one game: the copy both sources dropped gives up the listing
        and the one still listed gets it."""
        gone, kept = self.game(2, 1), self.game(2, 1)
        self.row('PFL Football', sub_title=self.SUB)
        self.mark(gone, missing=True, off='canceled')
        self.run_match()
        self.assertEqual(self.matches(gone), [])
        (m,) = self.matches(kept)
        self.assertIsNone(m.gone_since)

    def test_a_game_listed_again_is_matched_again(self):
        event = self.game(2, 1)
        self.row('PFL Football', sub_title=self.SUB)
        self.mark(event, missing=True, off='canceled')
        self.run_match()
        self.assertEqual(self.matches(event), [])
        self.mark(event, off='canceled')
        self.run_match()
        (m,) = self.matches(event)
        self.assertIsNone(m.gone_since)


class TeardownTests(MatchCase):
    """Channel ids are re-issued and foreign keys are off, so a match left behind would be inherited."""

    def test_a_channel_deleted_during_a_run_gets_no_match(self):
        event = self.game(2, 1)
        ch, entry = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        row = sports_match.Row(ch.id, None, entry.title, entry.sub_title, entry.start_time, entry.stop_time, False)
        found = [sports_match.Found(row, SPORTS_MATCH_STRONG, 'x')]
        db.session.delete(db.session.get(EPGEntry, entry.id))
        db.session.delete(ch)
        db.session.commit()
        sports_match._store_event(event.id, found, KICKOFF, 1, NOW)
        self.assertEqual(SportsMatch.query.count(), 0)

    def test_a_channel_deleted_between_the_read_and_the_write_is_read_again(self):
        """dev/docs/BUGS.md 2026-12-07 @ 04:03:40 PM ET: Delete missing channels committed
        between _store_event's read of a game's matches and its write, and the write raised
        StaleDataError ("expected to update 233 row(s); 204 were matched")."""
        import sqlite3
        from unittest.mock import patch
        event = self.game(2, 1)
        keep, keep_entry = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        gone, gone_entry = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 2)
        found = [sports_match.Found(sports_match.Row(ch.id, None, e.title, e.sub_title, e.start_time,
                                                     e.stop_time, False, stream=_stream_of(ch)),
                                    SPORTS_MATCH_STRONG, 'x')
                 for ch, e in ((keep, keep_entry), (gone, gone_entry))]
        path = self.t.app.config['SQLALCHEMY_DATABASE_URI'].replace('sqlite:///', '', 1)
        gone_id, real, fired = gone.id, sports_match._apply_answer, []
        gone_stream = _stream_of(gone)

        def delete_once(match, covered, now):
            if not fired:
                fired.append(1)
                other = sqlite3.connect(path)
                other.execute('DELETE FROM sports_matches WHERE provider_channel_id = ?', (gone_stream,))
                other.execute('DELETE FROM epg_entries WHERE provider_channel_id = ?', (gone_stream,))
                other.execute('DELETE FROM channels WHERE id = ?', (gone_id,))
                other.commit()
                other.close()
            return real(match, covered, now)

        with patch.object(sports_match, '_apply_answer', side_effect=delete_once), \
                self.assertLogs('app.db_utils', 'WARNING'):
            sports_match._store_event(event.id, found, KICKOFF, 2, NOW)
        db.session.expire_all()
        self.assertEqual([m.channel_id for m in self.matches(event)], [keep.id])

    def test_deleting_the_account_deletes_its_channels_matches(self):
        from app.routes.accounts import _delete_account_and_jobs
        event = self.game(2, 1)
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 1)
        deleted, _ = _delete_account_and_jobs(self.account.id)
        self.assertTrue(deleted)
        db.session.expire_all()
        self.assertEqual(SportsMatch.query.count(), 0)

    def test_the_missing_channel_delete_deletes_its_matches(self):
        event = self.game(2, 1)
        ch, _ = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 1)
        now = datetime.utcnow()
        ch.last_seen_at = now - timedelta(days=30)
        self.account.last_sync_at = now - timedelta(days=1)
        db.session.commit()
        resp = self.t.client.post('/channels/missing-delete', json={'account_id': self.account.id})
        self.assertEqual(resp.get_json().get('deleted_count'), 1, resp.get_data(as_text=True))
        db.session.expire_all()
        self.assertEqual(SportsMatch.query.count(), 0)

    def test_removing_the_league_deletes_its_matches_and_categories(self):
        event = self.game(2, 1)
        db.session.add(SportsLeagueCategory(league_id=self.football.id, category_name='PFL Package'))
        db.session.commit()
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 1)
        self.assertTrue(sports_data.delete_league(self.football.id))
        self.assertEqual(SportsMatch.query.count(), 0)
        self.assertEqual(SportsLeagueCategory.query.count(), 0)

    def test_pruning_an_event_deletes_its_matches(self):
        event = self.game(2, 1)
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        self.run_match()
        self.assertEqual(len(self.matches(event)), 1)
        db.session.add(SportsState(id=1))
        db.session.commit()
        sports_data._prune({'history_keep_days': 1}, KICKOFF + timedelta(days=5))
        db.session.expire_all()
        self.assertEqual(SportsMatch.query.count(), 0)


class OneChannelCountTests(MatchCase):
    """A game's start, the league page's count, its channel list and its health check name the same
    channels (dev/docs/BUGS.md 2026-12-01 @ 06:21:23 AM). Prod's Chiefs at Rams: a "NFL Chiefs @
    Rams" block from 7:00 PM on 153 channels, 75 minutes before TheSportsDB's 8:15 PM and so weak,
    outvoted the 8:15 PM listing on 72 channels that Record took, and the page said 337."""

    def block(self, start, n, minutes=180, title='PFL Football', teams='Harborview Gulls at Ironvale Bears'):
        return [self.row(title, sub_title=teams, start=start, minutes=minutes)[0] for _ in range(n)]

    def chiefs_at_rams(self):
        self.trust(self.football)
        event = self.game(2, 1)
        wide = self.block(KICKOFF - timedelta(minutes=75), 5, minutes=315)
        on_time = self.block(KICKOFF, 2)
        replay = self.block(KICKOFF + timedelta(hours=5), 1)
        self.run_match()
        return event, wide, on_time, replay

    def test_the_wide_early_block_does_not_take_the_games_start(self):
        event, wide, on_time, _replay = self.chiefs_at_rams()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 2))
        self.assertEqual({m.strength for m in self.matches(event) if m.channel_id in {c.id for c in wide}},
                         {SPORTS_MATCH_WEAK}, 'the block is still matched, as weak')

    def test_the_page_the_channel_list_and_the_check_count_the_same_channels(self):
        from app import game_check, recorder, sports_view
        event, wide, on_time, replay = self.chiefs_at_rams()
        counts = sports_match.game_counts([event.id], NOW)[event.id]
        self.assertEqual((counts['carrying'], counts['carrying_first'], counts['channels']), (2, 2, 8))
        walked = [c.id for c in recorder.event_failover_channels(event, now=NOW).channels]
        self.assertEqual(sorted(walked), sorted(c.id for c in on_time))
        self.assertEqual(sports_match.carrying_channel_ids(event.id, NOW), set(walked))
        reach = game_check.check_reach(event, {}, NOW)
        self.assertEqual((reach['channels'], reach['note']), (2, ''))
        self.assertEqual(game_check.channel_list(event, {}, NOW)['note'], '')
        cell = sports_view._guide_cell(event, counts, None, NOW, KICKOFF + timedelta(days=1), NOW, None)
        self.assertEqual((cell['text'], cell['sub']), ('Live on 2 channels', ''))
        self.assertEqual(cell['also'], 'Also named by 6 other channels')
        self.assertTrue(cell['also_tip'].startswith('6 other channels: 1 replay and 5 looser matches. '))

    def test_during_the_game_the_count_follows_the_walk(self):
        """The walk's horizon runs from now once the game has started, and a listing that is over is
        not walked: the count does the same, so a listing starting 20 minutes in is counted at the
        half and never named as a group's. TheSportsDB gives no time here: with one, a listing at it
        makes the one 20 minutes in weak (dev/changelog/1846)."""
        from app import game_check, recorder
        event = self.game(2, 1, start=None)
        on_time = self.block(KICKOFF, 2)
        late = self.block(KICKOFF + timedelta(minutes=20), 1)
        self.run_match()
        self.assertEqual(event.guide_start, KICKOFF)
        half = KICKOFF + timedelta(minutes=90)
        walked = {c.id for c in recorder.event_failover_channels(event, now=half).channels}
        self.assertEqual(walked, {c.id for c in on_time + late})
        self.assertEqual(sports_match.carrying_channel_ids(event.id, half), walked)
        self.assertEqual(game_check.check_reach(event, {}, half)['note'], '')
        over = KICKOFF + timedelta(hours=4)
        self.assertEqual(sports_match.game_counts([event.id], over)[event.id]['carrying'], 0)

    def test_a_difference_no_group_explains_is_named_without_a_reason(self):
        """A walked channel that is not a group's is never said to come from one; a game the page
        counts no carrying channels for (one only event channels name) gets no note."""
        from app import game_check
        event, _wide, on_time, _replay = self.chiefs_at_rams()
        stray = self.channel('Stray')
        walk = SimpleNamespace(channels=list(on_time) + [stray], group_ids=frozenset())
        self.assertEqual(game_check.walk_note(walk, event, NOW),
                         'The league page counts 2 channels carrying this game. 1 other channel is in the order '
                         'a recording takes too.')
        other = self.game(3, 4)
        self.assertEqual(game_check.walk_note(SimpleNamespace(channels=[stray], group_ids=frozenset()), other, NOW), '')

    def test_a_game_only_replays_carry_keeps_its_count_and_says_so(self):
        from app import sports_view
        self.trust(self.football)
        event = self.game(2, 1)
        self.block(KICKOFF + timedelta(hours=5), 1)
        self.run_match()
        counts = sports_match.game_counts([event.id], NOW)[event.id]
        self.assertEqual((counts['carrying'], counts['channels']), (0, 1))
        cell = sports_view._guide_cell(event, counts, None, NOW, KICKOFF + timedelta(days=1), NOW, None)
        self.assertEqual((cell['state'], cell['text'], cell['sub']),
                         ('found', 'On 1 channel', 'None carrying it live: 1 replay'))
        self.assertEqual(cell['also'], '')

    def kinds_game(self):
        """Chiefs at Rams with one of the carrying channels also showing a replay later: one run of the
        matcher, so the hand-set trust holds."""
        self.trust(self.football)
        event = self.game(2, 1)
        wide = self.block(KICKOFF - timedelta(minutes=75), 5, minutes=315)
        on_time = self.block(KICKOFF, 2)
        replay = self.block(KICKOFF + timedelta(hours=5), 1)
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF + timedelta(hours=6),
                 channel=on_time[0])
        self.run_match()
        return event, wide, on_time, replay

    def test_the_dialogs_sections_are_the_cells_numbers(self):
        """dev/changelog/1845: every channel naming the game is placed once, under the first kind of
        listing it has, so the dialog's sections add up to the cell's count and its other channels,
        and the first section is the carrying channels exactly."""
        event, wide, on_time, replay = self.kinds_game()
        counts = sports_match.game_counts([event.id], NOW)[event.id]
        self.assertEqual(counts['kinds'], {'carrying': 2, 'later': 0, 'aired': 0, 'replay': 1, 'looser': 5})
        self.assertEqual(sum(counts['kinds'].values()), counts['channels'])
        found = sports_match.listing_sections(event.id, None, False, NOW)
        self.assertEqual(found['counts'], counts['kinds'])
        self.assertEqual(found['every'], counts['channels'])
        placed = [c['channel_id'] for groups in found['sections'].values() for g in groups for c in g['channels']]
        self.assertEqual(len(placed), len(set(placed)), 'a channel is placed once')
        carrying = {c['channel_id'] for g in found['sections']['carrying'] for c in g['channels']}
        self.assertEqual(carrying, sports_match.carrying_channel_ids(event.id, NOW))
        self.assertEqual(carrying, {c.id for c in on_time})
        rows = {c['channel_id']: c for g in found['sections']['carrying'] for c in g['channels']}
        self.assertRegex(rows[on_time[0].id]['also'], r'^Also listed as a replay at ')
        self.assertEqual(rows[on_time[1].id]['also'], '')
        self.assertEqual({c['channel_id'] for g in found['sections']['looser'] for c in g['channels']},
                         {c.id for c in wide})

    def test_the_dialog_leads_with_the_cells_count_and_its_summary(self):
        from app import sports_view
        event, _wide, _on_time, _replay = self.kinds_game()
        view = sports_view.listings_view(event, self.football, {}, NOW, None, False)
        cell = sports_view._guide_cell(event, sports_match.game_counts([event.id], NOW)[event.id], None, NOW,
                                       KICKOFF + timedelta(days=1), NOW, None)
        first = view['sections'][0]
        self.assertEqual((first['title'], cell['text']), ('Carrying it live', f'Live on {first["count"]} channels'))
        self.assertEqual([s['kind'] for s in view['sections']], list(sports_match.LISTING_KINDS))
        self.assertEqual(view['every'], 8)
        self.assertEqual(view['summary']['text'], 'None of the 2 checked yet')
        self.assertIn('Listed to start by ', first['intro'])
        self.assertIn(", 15 minutes after ", first['intro'])
        self.assertIn("the game's time in your guide, not as a replay, and not over.", first['intro'])
        # Once the game has started the horizon runs from now, and the words say so.
        started = sports_view.listings_view(event, self.football, {}, KICKOFF + timedelta(minutes=50), None, False)
        self.assertIn(', 15 minutes after now, not as a replay', started['sections'][0]['intro'])

    def test_after_the_game_the_cell_says_what_is_left_and_never_live(self):
        """dev/changelog/1845: a game no channel carries any more read "On 8 channels" / "Live, and 1
        replay later" / "None of them carries it live", calling it live and then not."""
        from app import sports_view
        event, _wide, _on_time, _replay = self.kinds_game()
        after = KICKOFF + timedelta(hours=4)
        counts = sports_match.game_counts([event.id], after)[event.id]
        self.assertEqual(counts['kinds'], {'carrying': 0, 'later': 0, 'aired': 2, 'replay': 1, 'looser': 5})
        cell = sports_view._guide_cell(event, counts, None, after, KICKOFF + timedelta(days=1), after, None)
        self.assertEqual((cell['text'], cell['sub']),
                         ('On 8 channels', 'None carrying it live: 2 already aired, 1 replay and 5 looser matches'))
        self.assertNotIn('live', cell['sub'].replace('None carrying it live', ''))
        found = sports_match.listing_sections(event.id, None, False, after)
        self.assertEqual(found['counts'], counts['kinds'])

    def test_a_strong_listing_past_the_horizon_is_listed_at_another_time(self):
        """Live and strong, but starting past the guide start's 15 minutes: not carrying yet, and the
        cell says "are listed at another time" so "live" keeps one meaning on the line; once its
        start is 15 minutes away it carries the game. TheSportsDB gives no time here: with one, a
        listing at it makes the later one weak (dev/changelog/1846)."""
        from app import sports_view
        event = self.game(2, 1, start=None)
        self.block(KICKOFF, 3)
        later = self.block(KICKOFF + timedelta(minutes=60), 2)
        self.run_match()
        self.assertEqual(event.guide_start, KICKOFF)
        counts = sports_match.game_counts([event.id], NOW)[event.id]
        self.assertEqual(counts['kinds'], {'carrying': 3, 'later': 2, 'aired': 0, 'replay': 0, 'looser': 0})
        cell = sports_view._guide_cell(event, counts, None, NOW, KICKOFF + timedelta(days=1), NOW, None)
        self.assertTrue(cell['also_tip'].startswith('2 other channels: 2 listed at another time. '))
        near = KICKOFF + timedelta(minutes=45)
        self.assertEqual(sports_match.carrying_channel_ids(event.id, near), {c.id for c in later} | set(
            sports_match.carrying_channel_ids(event.id, NOW)))
        self.assertEqual(sports_match.game_counts([event.id], near)[event.id]['kinds']['later'], 0)
        ended = sports_view._guide_cell(event, {**counts, 'carrying': 0, 'carrying_first': 0,
                                                'kinds': {**counts['kinds'], 'carrying': 0, 'later': 5}},
                                        None, NOW, KICKOFF + timedelta(days=1), NOW, None)
        self.assertEqual(ended['sub'], 'None carrying it live: 5 are listed at another time')

    def test_wrong_match_reaches_every_listing_whatever_row_names_it(self):
        """Each channel is placed once, so a listing can sit on a row of another kind: a group's
        Wrong match still covers every listing of its wording, and a channel's every listing its row
        names, or marking a group would leave some of its listings counting."""
        self.trust(self.football)
        event = self.game(2, 1)
        wide = self.block(KICKOFF - timedelta(minutes=75), 5, minutes=315)
        on_time = self.block(KICKOFF, 2)
        both = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=KICKOFF,
                        channel=wide[0])[0]
        self.run_match()
        found = sports_match.listing_sections(event.id, None, False, NOW)
        (looser,) = found['sections']['looser']
        self.assertEqual(len(looser['channels']), 4, 'the channel that also carries it is placed under carrying')
        by_channel = {}
        for m in self.matches(event):
            by_channel.setdefault(m.channel_id, []).append(m.id)
        early = {m.id for m in self.matches(event) if m.program_start_time == KICKOFF - timedelta(minutes=75)}
        self.assertEqual((set(looser['match_ids']), len(early)), (early, 5))
        row = next(c for g in found['sections']['carrying'] for c in g['channels'] if c['channel_id'] == both.id)
        self.assertEqual(sorted(row['match_ids']), sorted(by_channel[both.id]))
        self.assertRegex(row['also'], r'^Also listed as a looser match at ')
        self.assertEqual(len(on_time), 2)

    def test_a_listing_marked_wrong_is_left_out_of_every_section(self):
        event, _wide, on_time, _replay = self.kinds_game()
        for m in self.matches(event):
            if m.channel_id == on_time[1].id:
                m.rejected_at = NOW
        db.session.commit()
        counts = sports_match.game_counts([event.id], NOW)[event.id]
        found = sports_match.listing_sections(event.id, None, False, NOW)
        self.assertEqual((counts['carrying'], counts['wrong'], found['counts']['carrying']), (1, 1, 1))
        self.assertEqual([r['channel_id'] for r in found['removed']], [on_time[1].id])
        self.assertEqual(sum(found['counts'].values()), counts['channels'])

    def test_names_strong_on_fewer_channels_beat_names_weak_on_more(self):
        """An untrusted league never weakens a listing for its time, so only the words can: the start
        is the one Record takes, the listing that names both teams."""
        event = self.game(2, 1)
        self.block(KICKOFF - timedelta(minutes=60), 4, teams='Harborview at Ironvale')
        named = self.block(KICKOFF, 2)
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 2))
        self.assertEqual(sports_match.game_counts([event.id])[event.id]['carrying'], len(named))

    def test_a_trusted_leagues_guide_listing_every_game_late_still_moves_the_start(self):
        """With no listing at TheSportsDB's time the most channels still win, so a league whose times
        stop agreeing with the guide shows it and can lose its trust."""
        self.trust(self.football)
        event = self.game(2, 1)
        self.block(KICKOFF + timedelta(minutes=60), 3)
        self.block(KICKOFF + timedelta(minutes=30), 1)
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF + timedelta(minutes=60), 3))

    def assert_on_time_start(self, event, wide, on_time):
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 2))
        self.assertEqual({m.strength for m in self.matches(event) if m.channel_id in {c.id for c in wide}},
                         {SPORTS_MATCH_WEAK})
        self.assertEqual(sports_match.carrying_channel_ids(event.id, NOW), {c.id for c in on_time})

    def test_an_untrusted_leagues_wide_early_block_does_not_take_the_start(self):
        """dev/docs/BUGS.md 2026-12-01 @ 05:49:38 PM: in a league not trusted nothing made the 7:00 PM block
        weak, so it named both teams, voted, and took Chiefs at Rams' start from the 8:15 PM listing
        Record takes. A listing at TheSportsDB's time checks the game's time in that league too."""
        event = self.game(2, 1)
        wide = self.block(KICKOFF - timedelta(minutes=75), 5, minutes=315)
        on_time = self.block(KICKOFF, 2)
        self.run_match()
        self.assertFalse(sports_match.league_trusted(self.football))
        self.assert_on_time_start(event, wide, on_time)
        early = next(m for m in self.matches(event) if m.channel_id == wide[0].id)
        self.assertIn('starting 75 minutes early', early.reason)

    def test_the_start_holds_on_the_next_run_once_the_league_has_too_few_games(self):
        """dev/docs/BUGS.md 2026-12-01 @ 05:49:38 PM: a run stores the league's real trust sample (here 1 game,
        too few to trust), and the next run gave the start to the wide block, which then counted
        against the league's trust: a loop. Each run keeps 8:15, and it counts as agreeing."""
        event, wide, on_time, _replay = self.chiefs_at_rams()
        self.assert_on_time_start(event, wide, on_time)
        self.assertFalse(sports_match.league_trusted(self.football))
        self.run_match()
        self.assert_on_time_start(event, wide, on_time)
        self.assertEqual((self.football.trust_sample, self.football.trust_agreed), (1, 1))

    def test_an_untrusted_leagues_few_on_time_listings_do_not_outweigh_a_wide_one(self):
        """dev/docs/BUGS.md 2026-12-01 @ 05:49:38 PM: Texans at Steelers had 2 channels at TheSportsDB's 8:20 PM
        and 113 listing it from 8:10. Under ON_TIME_MIN_SHARE of the other start's channels, the
        listings at TheSportsDB's time do not check a league not trusted: the most channels win and
        stay strong. At the share they do, and take the start; the 11 still carry the game, since
        they open 10 minutes early and run through it (EARLY_CARRY, dev/changelog/1853)."""
        event = self.game(2, 1)
        wide = self.block(KICKOFF - timedelta(minutes=10), 11)
        self.block(KICKOFF, 1)
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF - timedelta(minutes=10), 11))
        self.assertEqual({m.strength for m in self.matches(event)}, {SPORTS_MATCH_STRONG})
        self.assertEqual(len(sports_match.carrying_channel_ids(event.id, NOW)), 12)
        self.block(KICKOFF, 1)
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 2))
        self.assertEqual({m.strength for m in self.matches(event) if m.channel_id in {c.id for c in wide}},
                         {SPORTS_MATCH_STRONG})
        self.assertEqual(len(sports_match.carrying_channel_ids(event.id, NOW)), 13)

    def test_a_trusted_leagues_on_time_listing_checks_its_time_on_any_share(self):
        """Characterization of dev/changelog/1837, which the share floor leaves alone: in a trusted
        league one listing at TheSportsDB's time takes the start from 11 listing it 10 minutes early."""
        self.trust(self.football)
        event = self.game(2, 1)
        self.block(KICKOFF - timedelta(minutes=10), 11)
        self.block(KICKOFF, 1)
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 1))

    def strength_of(self, event, channels):
        ids = {c.id for c in channels}
        # The reason is "Matched on <where>, both teams by name, <when>." for every block these tests
        # build; the when is what they read.
        return {(m.strength, m.reason.split('both teams by name, ', 1)[-1]) for m in self.matches(event)
                if m.channel_id in ids}

    def test_a_trusted_leagues_wide_block_opening_just_early_carries_the_game(self):
        """dev/docs/BUGS.md 2026-12-02 @ 01:26:36 PM: in a trusted league, Texans at Steelers had 2
        channels at TheSportsDB's 8:20 PM and 113 listing it from 8:10, which came out looser
        matches, so Record had 2 channels to fail over between. A block opening up to EARLY_CARRY
        early and running through the game carries it: TheSportsDB's time stays the start, the
        block is strong and a first airing, and Record takes it and walks all of them."""
        from app import recorder
        self.trust(self.football)
        event = self.game(2, 1)
        wide = self.block(KICKOFF - timedelta(minutes=10), 11)
        on_time = self.block(KICKOFF, 2)
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 2))
        self.assertEqual(self.strength_of(event, wide),
                         {(SPORTS_MATCH_STRONG, 'starting 10 minutes early and running 170 minutes past the listed time.')})
        self.assertEqual({m.airing for m in self.matches(event)}, {SPORTS_AIRING_FIRST})
        every = {c.id for c in wide + on_time}
        self.assertEqual(sports_match.carrying_channel_ids(event.id, NOW), every)
        walked = [c.id for c in recorder.event_failover_channels(event, now=NOW).channels]
        self.assertEqual(set(walked), every)
        self.assertIn(walked[0], {c.id for c in wide}, "Record takes the listing on the most channels near the start")

    def test_an_early_listing_carries_only_as_far_as_the_cutoff(self):
        """EARLY_CARRY is the reach (dev/changelog/1853): a block opening 30 minutes early carries the
        game, one opening 45 minutes early (Chiefs at Rams' 7:00 PM block is 75) stays a looser
        match, and so does one starting 10 minutes late, which misses the start."""
        self.trust(self.football)
        event = self.game(2, 1)
        at_cutoff = self.block(KICKOFF - timedelta(minutes=30), 3, minutes=240)
        too_early = self.block(KICKOFF - timedelta(minutes=45), 4, minutes=240)
        late = self.block(KICKOFF + timedelta(minutes=10), 5)
        self.block(KICKOFF, 1)
        self.run_match()
        self.assertEqual({s for s, _ in self.strength_of(event, at_cutoff)}, {SPORTS_MATCH_STRONG})
        self.assertEqual(self.strength_of(event, too_early), {(SPORTS_MATCH_WEAK, 'starting 45 minutes early.')})
        self.assertEqual(self.strength_of(event, late), {(SPORTS_MATCH_WEAK, 'starting 10 minutes late.')})
        self.assertEqual(sports_match.game_counts([event.id], NOW)[event.id]['carrying'], 4)

    def test_an_early_listing_that_is_not_a_whole_game_past_the_start_stays_looser(self):
        """A listing opening early and running on past the start by less than a game listing's length
        is not the game's channel opening early: it stays a looser match and says why
        (dev/changelog/1853)."""
        self.trust(self.football)
        event = self.game(2, 1)
        short = self.block(KICKOFF - timedelta(minutes=30), 1, minutes=90)
        self.block(KICKOFF, 1)
        self.run_match()
        self.assertEqual(self.strength_of(event, short), {(
            SPORTS_MATCH_WEAK,
            'starting 30 minutes early and running only 60 minutes past the listed time, short of a full listing.')})

    def test_the_length_past_the_start_is_the_leagues_own(self):
        """The length an early listing must run past the start is the league's shortest game listing
        (app/sports_skips.py), not a second number: at 60 minutes, the listing 80 minutes past carries.
        At 20, a 25-minute listing opening 30 minutes early is a game listing that ends before the
        start, and says so."""
        self.trust(self.football)
        event = self.game(2, 1)
        long_enough = self.block(KICKOFF - timedelta(minutes=20), 1, minutes=100)
        self.block(KICKOFF, 1)
        own = {str(self.football.tsdb_id): {'minutes': {sports_skips.LENGTH_GAME: 60}, 'why': 'a test league'}}
        with mock.patch.dict(sports_skips.LEAGUE_MINUTES, own):
            self.run_match()
        self.assertEqual(self.strength_of(event, long_enough),
                         {(SPORTS_MATCH_STRONG, 'starting 20 minutes early and running 80 minutes past the listed time.')})
        slate = self.block(KICKOFF - timedelta(minutes=30), 1, minutes=25)
        own[str(self.football.tsdb_id)]['minutes'][sports_skips.LENGTH_GAME] = 20
        with mock.patch.dict(sports_skips.LEAGUE_MINUTES, own):
            self.run_match()
        self.assertEqual(self.strength_of(event, slate),
                         {(SPORTS_MATCH_WEAK, 'starting 30 minutes early and ending before the listed time.')})

    def test_an_untrusted_leagues_wide_block_carries_the_game_its_on_time_listings_start(self):
        """1846's floor no longer decides which channels carry a game in a league not trusted: with on-time
        listings holding their own, the 'Live' family's block 30 minutes early on 93 channels (Lions at
        Falcons, 2026-12-02) stays strong beside them (dev/changelog/1853)."""
        event = self.game(2, 1)
        wide = self.block(KICKOFF - timedelta(minutes=30), 9, minutes=215)
        on_time = self.block(KICKOFF, 7)
        self.run_match()
        self.assertFalse(sports_match.league_trusted(self.football))
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 7))
        self.assertEqual({s for s, _ in self.strength_of(event, wide)}, {SPORTS_MATCH_STRONG})
        self.assertEqual(sports_match.carrying_channel_ids(event.id, NOW), {c.id for c in wide + on_time})

    def test_an_untrusted_league_with_nothing_at_its_time_never_weakens_a_listing_for_it(self):
        """With no listing at TheSportsDB's time nothing checks it in a league not trusted: the most
        channels win, and a listing at another start stays strong."""
        event = self.game(2, 1)
        self.block(KICKOFF + timedelta(minutes=60), 3)
        other = self.block(KICKOFF + timedelta(minutes=30), 1)
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF + timedelta(minutes=60), 3))
        self.assertEqual({m.strength for m in self.matches(event) if m.channel_id == other[0].id},
                         {SPORTS_MATCH_STRONG})

    def test_a_group_that_walks_other_channels_says_so(self):
        """A group's member with Recording off lists the game and is not walked; one that does not list
        it is. The check and the list name both against the page's count."""
        from app import game_check
        from app.database import ChannelGroup, ChannelGroupMember
        event, _wide, on_time, _replay = self.chiefs_at_rams()
        spare = self.channel('Spare')
        group = ChannelGroup(name='PFL feeds')
        db.session.add(group)
        db.session.flush()
        db.session.add_all([ChannelGroupMember(group_id=group.id, provider_channel_id=_stream_of(on_time[0]), recording_enabled=True),
                            ChannelGroupMember(group_id=group.id, provider_channel_id=_stream_of(on_time[1]), recording_enabled=False),
                            ChannelGroupMember(group_id=group.id, provider_channel_id=_stream_of(spare), recording_enabled=True)])
        db.session.commit()
        note = game_check.check_reach(event, {}, NOW)['note']
        self.assertEqual(note, 'The league page counts 2 channels carrying this game. 1 more channel comes from '
                               'your merged channels, though its own guide does not list it at that time. 1 channel '
                               'that lists it is left out: its merged channel has Recording off for it.')
        self.assertEqual(game_check.channel_list(event, {}, NOW)['note'], note)


class ProviderStreamCountTests(MatchCase):
    """dev/docs/BUGS.md 2026-12-04 @ 09:05:08 AM: a game's counts, its listings dialog and its walk
    note counted every account's copy of one provider stream as its own channel (Abu Dhabi Grand
    Prix Practice 2: 402 channel rows, 96 streams, the dialog saying "326 channels"). A stream is
    the duplicate cluster, or the channel itself; three rows of one name on one account with
    different provider stream ids are three streams (dev/changelog/1879)."""

    TEAMS = 'Harborview Gulls at Ironvale Bears'

    def setUp(self):
        super().setUp()
        from app import account_links, duplicate_streams
        self.trust(self.football)
        self.event = self.game(2, 1)
        self.strong = [make_account(name=f'Strong {n}') for n in (2, 3, 5)]
        db.session.commit()
        self._urls = 0
        # "CA: TSN 2 RAW": one provider stream on three accounts, a replay later on one copy.
        self.tsn = [self.copy(a, 'CA: TSN 2 RAW', '1239040') for a in self.strong]
        # "CA: TSN 2 (BK) RAW": three rows of one name on ONE account, three provider streams.
        self.bk = [self.copy(self.strong[0], 'CA: TSN 2 (BK) RAW', str(sid)) for sid in (1239036, 1239037, 1239038)]
        account_links.create_provider('Strong', [a.id for a in self.strong])
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()
        # The replay is listed once the three rows are one stream: a listing is the stream's
        # (dev/changelog/2039), so it is every copy's whichever row it is seeded through.
        self.row('PFL Football', sub_title=self.TEAMS, start=KICKOFF + timedelta(hours=5), channel=self.tsn[2])
        db.session.commit()
        self.run_match()

    def copy(self, account, name, provider_stream_id):
        self._urls += 1
        ch = make_channel(account, name=name, provider_stream_id=provider_stream_id)
        # A host per account, as a provider's resellers have, so no two copies share a URL key.
        ch.stream_url = ch.raw_stream_url = f'http://{account.id}.example.test/live/u/p/{self._urls}.ts'
        self.row('PFL Football', sub_title=self.TEAMS, start=KICKOFF, channel=ch)
        return ch

    def test_the_folded_copies_are_one_cluster_and_the_same_name_is_not(self):
        db.session.expire_all()
        clusters = {db.session.get(type(c), c.id).duplicate_cluster_id for c in self.tsn}
        self.assertEqual(len(clusters), 1)
        self.assertIsNotNone(clusters.pop())
        self.assertEqual({db.session.get(type(c), c.id).duplicate_cluster_id for c in self.bk}, {None})

    def test_the_counts_count_streams(self):
        counts = sports_match.game_counts([self.event.id], NOW)[self.event.id]
        self.assertEqual((counts['carrying'], counts['channels']), (4, 4))
        self.assertEqual(sum(counts['kinds'].values()), counts['channels'])
        self.assertEqual(len(sports_match.carrying_channel_ids(self.event.id, NOW)), 6,
                         'a group made from the game still takes every copy')
        # Listings are counted one by one, and a stream's is one listing whichever accounts
        # carry it (dev/changelog/2039): four at kickoff and the replay.
        self.assertEqual((counts['first'] + counts['unknown'], counts['replay']), (4, 1))

    def test_the_dialog_has_one_row_per_stream_with_every_account_on_it(self):
        found = sports_match.listing_sections(self.event.id, None, False, NOW)
        counts = sports_match.game_counts([self.event.id], NOW)[self.event.id]
        self.assertEqual((found['counts'], found['every']), (counts['kinds'], counts['channels']))
        rows = [c for g in found['sections']['carrying'] for c in g['channels']]
        self.assertEqual(len(rows), 4)
        tsn = [r for r in rows if r['name'] == 'CA: TSN 2 RAW']
        self.assertEqual(len(tsn), 1, 'one stream on three accounts is one row')
        self.assertEqual(sorted(cp['account']['name'] for cp in tsn[0]['copies']),
                         ['Strong 2', 'Strong 3', 'Strong 5'])
        self.assertEqual(sorted(cp['channel_id'] for cp in tsn[0]['copies']), sorted(c.id for c in self.tsn))
        self.assertEqual(sorted(tsn[0]['match_ids']),
                         sorted(m.id for m in self.matches(self.event) if m.channel_id in {c.id for c in self.tsn}),
                         "a row's Wrong match reaches every copy's listings, the replay included")
        self.assertRegex(tsn[0]['also'], r'^Also listed as a replay at ')
        self.assertEqual(tsn[0]['also'].count('replay'), 1)
        bk = [r for r in rows if r['name'] == 'CA: TSN 2 (BK) RAW']
        self.assertEqual(len(bk), 3, 'three streams of one name on one account stay three rows')
        self.assertEqual(sorted(r['channel_id'] for r in bk), sorted(c.id for c in self.bk))
        self.assertTrue(all(len(r['copies']) == 1 for r in bk))

    def test_a_stream_marked_wrong_is_one_wrong_row(self):
        for m in self.matches(self.event):
            if m.channel_id in {c.id for c in self.tsn} and m.program_start_time == KICKOFF:
                m.rejected_at = NOW
        db.session.commit()
        found = sports_match.listing_sections(self.event.id, None, False, NOW)
        wrong_rows = found['removed']
        self.assertEqual((len(wrong_rows), found['removed_every']), (1, 1))
        self.assertEqual(len(wrong_rows[0]['copies']), 3)

    def test_the_cell_counts_streams(self):
        from app import sports_view
        counts = sports_match.game_counts([self.event.id], NOW)[self.event.id]
        cell = sports_view._guide_cell(self.event, counts, None, NOW, KICKOFF + timedelta(days=1), NOW, None)
        self.assertEqual(cell['text'], 'Live on 4 channels')

    def test_the_walk_note_counts_streams(self):
        from app import game_check
        # A walk that takes one copy of each stream is the page's count exactly: no note.
        one_each = [self.tsn[1]] + self.bk
        self.assertEqual(game_check.walk_note(SimpleNamespace(channels=one_each, group_ids=frozenset()),
                                              self.event, NOW), '')
        stray = self.channel('Stray')
        note = game_check.walk_note(SimpleNamespace(channels=list(self.tsn) + [stray], group_ids=frozenset()),
                                    self.event, NOW)
        self.assertEqual(note, 'The league page counts 4 channels carrying this game. 1 other channel is in the '
                               'order a recording takes too. 3 other channels that list it are not in the order a '
                               'recording takes.')

    def test_event_channels_count_streams_too(self):
        from app.database import SPORTS_MATCH_KIND_CHANNEL_NAME
        # One name match for the stream, whichever of its three rows named the game.
        db.session.add(SportsMatch(event_id=self.event.id, provider_channel_id=_stream_of(self.tsn[0]),
                                   kind=SPORTS_MATCH_KIND_CHANNEL_NAME,
                                   strength=SPORTS_MATCH_STRONG, airing=SPORTS_AIRING_FIRST,
                                   reason='Read from the channel\'s name: matched.'))
        db.session.commit()
        self.assertEqual(sports_match.name_counts([self.event.id])[self.event.id],
                         {'channels': 1, 'live': 1, 'wrong': 0, 'teams': 0, 'teams_wrong': 0})
        rows = sports_match.name_rows(self.event.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]['copies']), 3)
        self.assertEqual(len(rows[0]['match_ids']), 1)


class ProviderStreamVoteTests(MatchCase):
    """dev/docs/BUGS.md 2026-12-04 @ 11:00:01 AM: a game's start was voted on by channel rows, so one
    stream carried on four accounts of a provider cast four votes and could outvote three different
    streams listing another start. A vote is a stream: the duplicate cluster, or the channel itself;
    three rows of one name on one account with different provider stream ids are three votes."""

    TEAMS = 'Harborview Gulls at Ironvale Bears'

    def setUp(self):
        super().setUp()
        from app import account_links
        self.strong = [make_account(name=f'Strong {n}') for n in (2, 3, 4, 5)]
        db.session.commit()
        account_links.create_provider('Strong', [a.id for a in self.strong])
        self._urls = 0

    def copy(self, account, name, provider_stream_id, start):
        self._urls += 1
        ch = make_channel(account, name=name, provider_stream_id=provider_stream_id)
        ch.stream_url = ch.raw_stream_url = f'http://{account.id}.example.test/live/u/p/{self._urls}.ts'
        self.row('PFL Football', sub_title=self.TEAMS, start=start, channel=ch)
        return ch

    def fold(self):
        from app import duplicate_streams
        duplicate_streams.recompute()
        db.session.commit()

    def test_one_stream_on_four_accounts_is_one_vote(self):
        """Neither start is at TheSportsDB's, so the most listed start wins: three streams beat one
        stream's four copies."""
        event = self.game(2, 1)
        early, late = KICKOFF - timedelta(minutes=30), KICKOFF + timedelta(minutes=30)
        copies = [self.copy(a, 'CA: TSN 2 RAW', '1239040', early) for a in self.strong]
        bk = [self.copy(self.strong[0], 'CA: TSN 2 (BK) RAW', str(sid), late) for sid in (1239036, 1239037, 1239038)]
        self.fold()
        self.run_match()
        self.assertEqual(len({db.session.get(type(c), c.id).duplicate_cluster_id for c in copies}), 1)
        self.assertEqual({db.session.get(type(c), c.id).duplicate_cluster_id for c in bk}, {None})
        self.assertEqual((event.guide_start, event.guide_channels), (late, 3))

    def test_the_on_time_share_counts_streams(self):
        """In a league not trusted, the listings at TheSportsDB's time check the game's time only on
        ON_TIME_MIN_SHARE of the most listed other start: twelve copies of one stream are one stream
        there, not twelve channels the one on-time stream falls short of."""
        event = self.game(2, 1)
        early = KICKOFF - timedelta(minutes=30)
        for n in range(3):
            for a in self.strong:
                self.copy(a, f'Sports {n}', '77', early)
        self.copy(self.strong[0], 'Local', '81', KICKOFF)
        self.fold()
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (KICKOFF, 1))

    def test_a_far_start_on_one_streams_copies_is_not_believed(self):
        """A start hours from TheSportsDB's is believed only on FAR_MIN_CHANNELS streams: one event
        channel's unmarked placeholder carried on two accounts is still one channel's placeholder."""
        event = self.game(2, 1)
        far = KICKOFF - timedelta(hours=9)
        for a in self.strong[:2]:
            self.copy(a, 'PFL Event 1', '91', far)
        self.fold()
        self.run_match()
        self.assertEqual((event.guide_start, event.guide_channels), (None, None))


class TrustAndRunTests(MatchCase):
    def test_trust_counts_events_the_guide_identified(self):
        for day in range(12):
            start = KICKOFF - timedelta(days=day)
            event = self.game(2, 1, start=start, tsdb_id=1000 + day)
            offset = timedelta(hours=2) if day == 0 else timedelta(0)
            # Two channels: one unmarked listing that far off is not believed as the start at all.
            for _ in range(2 if day == 0 else 1):
                self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears', start=start + offset)
            self.assertIsNotNone(event)
        self.run_match(now=KICKOFF)
        sports_match.match_league(self.football.id, KICKOFF - timedelta(days=11), pause=0)
        db.session.expire_all()
        league = db.session.get(SportsLeague, self.football.id)
        self.assertEqual((league.trust_sample, league.trust_agreed), (12, 11))
        self.assertTrue(sports_match.league_trusted(league))

    def test_a_refused_run_says_what_it_waits_for(self):
        db.session.add(SportsState(id=1))
        db.session.commit()
        self.game(2, 1)
        ticket = admission.try_start(admission.KIND_SYNC, 'Account 1')
        self.addCleanup(admission.release, ticket)
        note = self.run_match()
        self.assertIn('Waiting: an account sync', note)
        self.assertEqual(db.session.get(SportsState, 1).match_note, note)

    def test_a_run_that_stops_says_so_instead_of_the_last_good_one(self):
        from unittest.mock import patch
        db.session.add(SportsState(id=1, match_note='Found 3 events of 3 in the guide.'))
        db.session.commit()
        self.game(2, 1)
        # A league's own failure is caught and named (the test below); one past the leagues
        # still stops the run.
        with patch('app.sports_data.link_unfinished_recordings', side_effect=RuntimeError('boom')), \
                self.assertLogs('app.sports_match', 'ERROR'):
            with self.assertRaises(RuntimeError):
                sports_match.run(now=NOW, pause=0)
        db.session.expire_all()
        self.assertIn('stopped with an error (RuntimeError)', db.session.get(SportsState, 1).match_note)
        self.assertEqual(admission.active_kinds(), set())

    def test_one_league_that_stops_is_named_and_the_others_still_match(self):
        """dev/docs/BUGS.md 2026-12-07 @ 04:03:40 PM ET: one league's StaleDataError ended the
        whole run, so every league after it went unmatched until the next run."""
        from unittest.mock import patch
        db.session.add(SportsState(id=1))
        db.session.commit()
        self.game(2, 1)
        hockey_game = self.game(12, 11, league=self.hockey)
        self.row('PHL Hockey', sub_title='Harborview Lightning at Ironvale Blackhawks')
        real = sports_match.match_league

        def football_fails(league_id, *a, **kw):
            if league_id == self.football.id:
                raise RuntimeError('boom')
            return real(league_id, *a, **kw)

        with patch.object(sports_match, 'match_league', side_effect=football_fails), \
                self.assertLogs('app.sports_match', 'ERROR'):
            note = self.run_match()
        self.assertIn('1 league stopped with an error', note)
        self.assertIn('Pretend Football League (RuntimeError)', note)
        self.assertEqual(len(self.matches(hockey_game)), 1)
        self.assertEqual(admission.active_kinds(), set())

    def test_a_run_names_what_it_found(self):
        db.session.add(SportsState(id=1))
        db.session.commit()
        self.game(2, 1)
        self.game(4, 3)
        self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears')
        note = self.run_match()
        self.assertIn('Found 1 event of 2 in the guide, on 1 listing', note)
        self.assertIsNotNone(db.session.get(SportsState, 1).last_match_at)


class OneGuidePerStreamTests(MatchCase):
    """A listing is its provider channel's (dev/changelog/2039): the matcher reads a stream's
    guide once, on the row the stream shows as, so one game on a stream two accounts carry is
    one match, and a match stored on the other account's row before that is the same match."""

    def setUp(self):
        super().setUp()
        from tests.support.seed import one_stream
        self.other = make_account(name='Other')
        self.lead = self.channel(name='Local West')
        self.copy = make_channel(self.other, name='Local West HD')
        one_stream(self.lead, self.copy)
        self.copy.is_duplicate_loser = True
        db.session.commit()
        self.event = self.game(2, 1)
        _ch, self.entry = self.row('PFL Football', sub_title='Harborview Gulls at Ironvale Bears',
                                   channel=self.copy)

    def test_a_game_on_a_stream_two_accounts_carry_is_matched_once(self):
        self.run_match()
        found = self.matches(self.event)
        self.assertEqual([m.channel_id for m in found], [self.lead.id],
                         'one match, on the row the stream shows as')

    def test_the_streams_match_is_updated_and_keeps_what_it_knew(self):
        seen = NOW - timedelta(days=2)
        db.session.add(SportsMatch(
            event_id=self.event.id, provider_channel_id=_stream_of(self.copy), kind='guide', strength='strong',
            airing='first', title_key='pfl football', program_title='PFL Football',
            program_start_time=KICKOFF, program_stop_time=KICKOFF + timedelta(hours=3),
            reason='stored before', first_seen=seen, last_seen=seen, rejected_at=seen))
        db.session.commit()
        self.run_match()
        found = self.matches(self.event)
        self.assertEqual(len(found), 1, 'never a second match beside it')
        self.assertEqual(found[0].channel_id, self.lead.id)
        self.assertEqual(found[0].first_seen, seen)
        self.assertEqual(found[0].rejected_at, seen, 'a person\'s "wrong match" is kept')
        self.assertIsNone(found[0].gone_since)

    def test_a_recording_made_from_the_streams_listing_is_of_the_game(self):
        from types import SimpleNamespace
        self.run_match()
        rec = SimpleNamespace(source_provider_channel_id=_stream_of(self.copy), program_start_time=KICKOFF)
        self.assertEqual(sports_match.recording_game(rec).id, self.event.id)

    def test_a_group_member_reached_through_either_row_carries_the_game(self):
        self.run_match()
        found = sports_match.members_for_game([self.lead.id, self.copy.id], self.event.id, KICKOFF,
                                              'pfl football')
        self.assertEqual(found.carry, frozenset({self.lead.id, self.copy.id}))
        self.assertEqual(found.other, {})


if __name__ == '__main__':
    unittest.main()
