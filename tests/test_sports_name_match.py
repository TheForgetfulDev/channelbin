"""Matching event channels by their names (app/sports_match.py, app/event_names.py, design 6.8, 9).

An event channel has no real guide listing, so its name is the only one it has. Every name is a shape
seen on prod's accounts (2026-11-04 and 2026-11-07) with made-up leagues and teams: nothing received
from TheSportsDB ships (design 13). Throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sports_name_match
"""
import json
import os
import re
import sys
import threading
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_epg_entry  # noqa: E402

from app import db, sports_match  # noqa: E402
from app.accounts import _do_sync  # noqa: E402
from app.database import (  # noqa: E402
    Channel, M3uAccount, SPORTS_AIRING_FIRST, SPORTS_AIRING_REPLAY, SPORTS_AIRING_UNKNOWN, SPORTS_MATCH_KIND_CHANNEL_NAME,
    SPORTS_MATCH_KIND_GUIDE, SPORTS_MATCH_STRONG, SPORTS_MATCH_WEAK, SportsEvent, SportsLeague,
    SportsLeagueCategory, SportsMatch, SportsTeam,
)
from sim import load_world, serve_for_test  # noqa: E402

SMALL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'sim', 'worlds', 'small.yaml')

NOW = datetime(2099, 11, 7, 12, 0)
#: 1pm Eastern on Sunday Nov 8, 2099.
FACEOFF = datetime(2099, 11, 8, 18, 0)


class NameCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.account = make_account()
        self.football = self.league(9001, ['Pretend Football League', 'PFL'])
        self.hockey = self.league(9002, ['Pretend Hockey League', 'PHL'])
        self.teams = {}
        for tid, full, nick in ((1, 'Harborview Gulls', 'Gulls'), (2, 'Ironvale Bears', 'Bears'),
                                (3, 'Northgate Panthers', 'Panthers'), (4, 'Metro City Giants', 'Giants'),
                                (11, 'Harborview Lightning', 'Lightning'), (12, 'Ironvale Blackhawks', 'Blackhawks'),
                                (13, 'Northgate Owls', 'Owls'), (14, 'Saint-Rémy Comets', 'Comets')):
            self.teams[tid] = full
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full, nick]),
                                      city=full[:-len(nick)].strip(), last_looked_up=NOW))
        db.session.commit()

    def league(self, tsdb_id, terms, **kw):
        league = SportsLeague(tsdb_id=tsdb_id, name=terms[0], match_terms=json.dumps(terms), **kw)
        db.session.add(league)
        db.session.commit()
        return league

    def game(self, home, away, start=FACEOFF, league=None):
        league = league or self.hockey
        event = SportsEvent(tsdb_id=SportsEvent.query.count() + 100, league_id=league.id,
                            name=f'{self.teams[home]} vs {self.teams[away]}', home_team_id=home, away_team_id=away,
                            home_name=self.teams[home], away_name=self.teams[away], start_at=start,
                            local_date=start.date())
        db.session.add(event)
        db.session.commit()
        return event

    def race(self, name, start, league):
        event = SportsEvent(tsdb_id=SportsEvent.query.count() + 500, league_id=league.id, name=name, start_at=start,
                            local_date=start.date())
        db.session.add(event)
        db.session.commit()
        return event

    def channel(self, name, category=None):
        ch = make_channel(self.account, name=name, category_name=category)
        db.session.commit()
        return ch

    def tie(self, league, category, replay=False):
        db.session.add(SportsLeagueCategory(league_id=league.id, category_name=category, is_replay=replay))
        db.session.commit()

    def rename(self, channel, name):
        db.session.get(Channel, channel.id).name = name
        db.session.commit()

    def run_match(self, now=NOW):
        note = sports_match.run(now=now, pause=0)
        db.session.expire_all()
        return note

    def named(self, event, **kw):
        return SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_CHANNEL_NAME, **kw).all()

    def trust(self, league):
        league.trust_sample, league.trust_agreed = 30, 30
        db.session.commit()


class ReadingTests(NameCase):
    def test_a_viaplay_name_with_a_timezone(self):
        """League in the text and both teams by city is weak by the 6.3 table; the time in the name
        agrees, and a NEXT slot is the live feed."""
        event = self.game(11, 12)
        ch = self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US) | 8K EXCLUSIVE | US: PPV 2')
        note = self.run_match()
        (m,) = self.named(event)
        self.assertEqual((m.channel_id, m.strength, m.airing), (ch.id, SPORTS_MATCH_WEAK, SPORTS_AIRING_FIRST))
        self.assertEqual(m.program_start_time, FACEOFF)
        self.assertTrue(m.reason.startswith("Read from the channel's name, not a guide listing: "))
        self.assertIn('the teams by city', m.reason)
        self.assertIn('08 Nov 13:00 EST', m.reason)
        self.assertEqual(m.program_title, ch.name)
        self.assertIn('named by 1 event channel, read from their names', note)

    def test_a_tied_category_supplies_the_league_and_a_name_with_no_date(self):
        """`US| NHL PPV` names do not say NHL. With no date, the game is the only one between these
        teams within a week, and doubt about the airing is unknown."""
        event = self.game(11, 12)
        self.tie(self.hockey, 'US| PHL PPV')
        self.channel('PHL 01: 1pm Blackhawks @ Lightning', category='US| PHL PPV')
        self.channel('PPV 02: 1pm Blackhawks @ Lightning', category='US| PHL PPV')
        self.run_match()
        found = self.named(event)
        self.assertEqual(len(found), 2)
        for m in found:
            self.assertEqual((m.strength, m.airing), (SPORTS_MATCH_STRONG, SPORTS_AIRING_UNKNOWN))
            self.assertIsNone(m.program_start_time)
            self.assertIn('its name gives no date, so this is the only meeting', m.reason)

    def test_a_clock_with_no_timezone_counts_on_its_date(self):
        """`@ Nov 7 12:30 PM :Sportsnet+` is local to somewhere unknown, so only its date is used, and
        it picks the game on that date over a later one of the same pair."""
        sunday = self.game(11, 12)
        later = self.game(12, 11, start=FACEOFF + timedelta(days=3))
        self.channel('PHL: Harborview Lightning vs Ironvale Blackhawks @ Nov 11 7:00 PM :Sportsnet+  08')
        self.run_match()
        self.assertEqual(self.named(sunday), [])
        (m,) = self.named(later)
        self.assertIn('the date in its name, which gives no timezone', m.reason)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)

    def test_a_date_with_no_timezone_and_games_on_consecutive_days_is_not_matched(self):
        """`Nov 8 01:00 :Telia FI` is Finland's time for a Nov 7 evening game in North America, so
        with the rematch on Nov 8 the date cannot tell the two apart, and neither is picked."""
        first = self.game(11, 12, start=datetime(2099, 11, 8, 0, 0))
        first.local_date = date(2099, 11, 7)
        db.session.commit()
        rematch = self.game(12, 11, start=datetime(2099, 11, 9, 0, 0))
        self.channel('PHL: Lightning vs Blackhawks @ Nov 8 01:00 :Telia FI  02')
        self.run_match()
        self.assertEqual(self.named(first) + self.named(rematch), [])

    def test_a_channel_its_provider_no_longer_lists_is_not_read(self):
        """A dropped channel keeps its last name; that name must not match the pair's next game."""
        event = self.game(11, 12)
        seen = NOW - timedelta(hours=2)
        dropped = self.channel('PHL 01: 7pm Blackhawks @ Lightning')
        listed = self.channel('PHL 02: 7pm Blackhawks @ Lightning')
        db.session.get(Channel, dropped.id).last_seen_at = seen - timedelta(hours=12)
        db.session.get(Channel, listed.id).last_seen_at = seen
        db.session.commit()
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(event)], [listed.id])

    def test_a_channel_with_a_listing_at_the_games_time_is_not_read_by_its_name(self):
        event = self.game(11, 12)
        ch = self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US)')
        make_epg_entry(ch, title='Pretend Hockey Tonight', start_time=FACEOFF - timedelta(minutes=30),
                       duration_minutes=60)
        db.session.commit()
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_a_listing_at_another_time_does_not_stop_a_name_being_read(self):
        """A listing says what is on while it runs, nothing about the game the name names a day later."""
        event = self.game(11, 12)
        ch = self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US)')
        make_epg_entry(ch, title='Pretend Hockey Tonight', start_time=NOW, duration_minutes=60)
        db.session.commit()
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(event)], [ch.id])

    def test_an_event_channel_renamed_for_its_game_is_read_by_its_name(self):
        """dev/docs/BUGS.md 2026-11-15 06:58: `NCAAF 27: 1pm Arkansas State at Coastal Carolina` kept
        its earlier blocks under its former name `NCAAF 27:`, which are not filler once the name
        changed, while every block at the game is filler. Read by neither its listings nor its name,
        10 of 2026-11-14's college football games were matched to no channel at all."""
        event = self.game(11, 12)
        ch = self.channel('PHL 27: 1pm Blackhawks at Lightning', category='Pretend Package')
        for i in range(6):
            make_epg_entry(ch, title='PHL 27:', start_time=FACEOFF - timedelta(hours=24 - 2 * i),
                           duration_minutes=120)
        self.filler(ch, start=FACEOFF - timedelta(hours=12), blocks=12)
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual((m.channel_id, m.strength), (ch.id, SPORTS_MATCH_STRONG))
        self.assertEqual(SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE).count(), 0)

    def test_a_listing_at_the_guides_own_start_stops_the_name_being_read(self):
        """The guide lists the game 3 hours after TheSportsDB's time; that listing still matches as a
        listing (6.5), so its channel is not read by its name beside it."""
        event = self.game(11, 12)
        event.guide_start = FACEOFF + timedelta(hours=3)
        db.session.commit()
        ch = self.channel('PHL 01: 4pm Blackhawks at Lightning')
        make_epg_entry(ch, title='Pretend Hockey Tonight', start_time=FACEOFF + timedelta(hours=3),
                       duration_minutes=180)
        db.session.commit()
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_a_channel_whose_listing_of_the_game_has_aired_is_not_read_by_its_name_too(self):
        """Its listing of the game is the match; reading its name as well would show the channel twice."""
        event = self.game(11, 12, start=NOW - timedelta(hours=4))
        ch = self.channel('PHL 01: Blackhawks at Lightning')
        make_epg_entry(ch, title='PHL Hockey', sub_title='Blackhawks at Lightning', start_time=NOW - timedelta(hours=4),
                       duration_minutes=180)
        db.session.commit()
        self.run_match()
        self.assertEqual(self.named(event), [])
        self.assertEqual(SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE).count(), 1)

    def filler(self, ch, start=FACEOFF - timedelta(hours=6), blocks=6, **kw):
        """A guide source's filler: the channel's own name in 2-hour blocks, as on two of prod's three
        accounts on 2026-11-08 (about 10,700 channels)."""
        for i in range(blocks):
            make_epg_entry(ch, title=ch.name, start_time=start + timedelta(hours=2 * i),
                           duration_minutes=120, **kw)
        db.session.commit()

    def test_a_channel_whose_guide_only_repeats_its_name_is_read_by_its_name(self):
        """dev/docs/BUGS.md 2026-11-08 10:07: filler hid an event channel from name matching."""
        event = self.game(11, 12)
        ch = self.channel('PHL  | 06 - 1pm Blackhawks at Lightning')
        self.filler(ch)
        make_epg_entry(ch, title='  phl  | 06 - 1pm blackhawks at lightning ', start_time=FACEOFF + timedelta(hours=12),
                       duration_minutes=120, sub_title=' ')
        db.session.commit()
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual((m.channel_id, m.strength, m.airing), (ch.id, SPORTS_MATCH_STRONG, SPORTS_AIRING_UNKNOWN))

    def test_a_channel_whose_guide_is_a_days_placeholder_is_read_by_its_name(self):
        """A curator's guide fills an event channel with 24-hour "No Game Today" blocks. The
        stream's guide is every account's row's, so read as a listing the block took the name
        away from every copy: 20 event channels of one evening's games on a copy of prod
        (dev/changelog/2039). A block of 12 hours or more says nothing about when a game is on."""
        event = self.game(11, 12)
        ch = self.channel('PHL  | 06 - 1pm Blackhawks at Lightning')
        make_epg_entry(ch, title='No Game Today', description='No game is assigned to this channel today.',
                       start_time=FACEOFF - timedelta(hours=8), duration_minutes=24 * 60)
        db.session.commit()
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual(m.channel_id, ch.id)

    def test_a_channel_whose_guide_says_the_last_game_is_over_is_read_by_its_name(self):
        """A curated guide repeats yesterday's ending in 6-hour blocks after the channel has been
        renamed for its next game (dev/changelog/2039)."""
        event = self.game(11, 12)
        channels = []
        for slot, title in (('06', 'Game Has Ended'), ('07', ' FINAL: Gulls 3 - Bears 2')):
            ch = self.channel(f'PHL  | {slot} - 1pm Blackhawks at Lightning')
            make_epg_entry(ch, title=title, start_time=FACEOFF - timedelta(hours=2), duration_minutes=6 * 60)
            channels.append(ch.id)
        db.session.commit()
        self.run_match()
        self.assertEqual(sorted(m.channel_id for m in self.named(event)), sorted(channels))

    def test_a_program_that_is_a_final_still_stops_the_name_being_read(self):
        event = self.game(11, 12)
        ch = self.channel('PHL  | 06 - 1pm Blackhawks at Lightning')
        make_epg_entry(ch, title='Snooker: Final', start_time=FACEOFF - timedelta(hours=2), duration_minutes=6 * 60)
        db.session.commit()
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_filler_is_never_a_guide_match(self):
        """dev/docs/BUGS.md 2026-11-08 10:07: the block at the start read as the live airing and the
        blocks after it, during and after the game, as its replays."""
        event = self.game(11, 12)
        self.filler(self.channel('PHL  | 06 - 1pm Blackhawks at Lightning'))
        self.run_match()
        self.assertEqual(SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE).count(), 0)

    def test_a_listing_titled_like_its_channel_with_more_to_say_is_a_listing(self):
        """Only a bare repeat of the name is filler: a description makes it a listing like any other."""
        event = self.game(11, 12)
        ch = self.channel('PHL: Blackhawks at Lightning')
        make_epg_entry(ch, title='PHL: Blackhawks at Lightning', start_time=FACEOFF, duration_minutes=180,
                       description='The Lightning host the Blackhawks.')
        db.session.commit()
        self.run_match()
        self.assertEqual(self.named(event), [])
        (m,) = SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE).all()
        self.assertEqual(m.program_start_time, FACEOFF)

    def test_a_listing_titled_like_its_channel_with_a_sub_title_is_a_listing(self):
        """A sub-title alone, with no description, also makes it a listing."""
        event = self.game(11, 12)
        ch = self.channel('PHL Tonight')
        make_epg_entry(ch, title='PHL Tonight', sub_title='Blackhawks at Lightning', start_time=FACEOFF,
                       duration_minutes=180)
        db.session.commit()
        self.run_match()
        self.assertEqual(SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE).count(), 1)

    def test_an_empty_slot_and_a_team_channel_are_not_events(self):
        event = self.game(11, 12)
        for name in ('PHL | 05 -', 'PHL 05: No Game Today', '- NO EVENT STREAMING - | 8K EXCLUSIVE',
                     'PHL TEAM| HARBORVIEW LIGHTNING'):
            self.channel(name, category='US| PHL PPV')
        self.tie(self.hockey, 'US| PHL PPV')
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_a_name_naming_several_games_is_not_matched(self):
        """ESPN+ `NHL: MTL vs. TOR • NJ vs. NYI` is a schedule, not one slot."""
        a, b = self.game(11, 12), self.game(13, 14)
        self.channel('US (ESPN+ 420) | PHL: Lightning vs. Blackhawks • Owls vs. Comets (2099-11-08 12:04:05)')
        self.run_match()
        self.assertEqual(self.named(a) + self.named(b), [])

    def test_a_ranking_after_the_joiner_still_faces_the_teams_off(self):
        """ESPN+ `NCAA Football: Duke vs. #7 Miami` (dev/changelog/1562): the ranking stood between the
        joiner and the second team."""
        event = self.game(11, 12)
        ch = self.channel('US (ESPN+ 044) | PHL: Ironvale Blackhawks vs. #7 Harborview Lightning (SkyCast)')
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(event)], [ch.id])

    def test_a_highlights_name_is_not_a_game(self):
        event = self.game(11, 12)
        self.channel('PHL Highlights: Lightning @ Blackhawks Nov 8')
        self.run_match()
        self.assertEqual(self.named(event), [])


class FalseMatchTests(NameCase):
    def test_another_leagues_cities_do_not_match(self):
        """`NHL TAMPA BAY - CHICAGO` matched the NFL's Buccaneers at Bears in the investigation."""
        football = self.game(1, 2, league=self.football)
        hockey = self.game(11, 12)
        self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US) | 8K EXCLUSIVE')
        self.run_match()
        self.assertEqual(self.named(football), [])
        self.assertEqual(len(self.named(hockey)), 1)

    def test_no_league_in_the_name_or_category(self):
        event = self.game(11, 12)
        self.channel('NEXT | HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US)')
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_a_team_channel_naming_its_markets_teams_is_not_a_game(self):
        """dev/docs/BUGS.md 2026-11-08 01:18: a provider's team channels name their market's teams with
        nothing between them, and with only filler in their guide they were read as the game."""
        event = self.game(11, 12)
        three = self.channel('PHL TEAMS| CBS LIGHTNING BLACKHAWKS OWLS HARBORVIEW')
        two = self.channel('PHL TEAMS| CBS LIGHTNING BLACKHAWKS ST. LOUIS MO')
        slot = self.channel('PHL  | 06 - 1pm Blackhawks at Lightning')
        for ch in (three, two, slot):
            make_epg_entry(ch, title=ch.name, start_time=FACEOFF, duration_minutes=120)
        db.session.commit()
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(event)], [slot.id])

    def test_two_teams_joined_by_a_bare_hyphen_are_a_game(self):
        """`Atlanta Falcons-Cincinnati Bengals @ 2026-11-08 15:20:00 :Tv2Play DK` on prod."""
        event = self.game(11, 12)
        ch = self.channel('PHL: Harborview Lightning-Ironvale Blackhawks @ 2099-11-08 18:00:00 :Tv2Play DK  12')
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(event)], [ch.id])


class PairNameTests(NameCase):
    """An event channel's name naming no league takes it from its two teams' full names side by side,
    when no other league has either (design 6.3, dev/changelog/2083): `US (ESPN+ 059) | Calgary Flames
    vs. Tampa Bay Lightning Dec 17 6:30PM ET` on prod."""

    def test_two_full_names_say_the_league(self):
        event = self.game(11, 12)
        ch = self.channel('US (PRETEND+ 059) | Harborview Lightning vs. Ironvale Blackhawks Nov 08 1:00PM ET')
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual((m.channel_id, m.strength), (ch.id, SPORTS_MATCH_STRONG))
        self.assertIn('its two teams, whose full names no other league has, named side by side', m.reason)

    def test_cities_or_a_full_name_another_league_has_do_not(self):
        event = self.game(11, 12)
        self.game(3, 1, league=self.football, start=FACEOFF + timedelta(days=2))
        other = self.game(11, 13, start=FACEOFF + timedelta(days=1))
        self.teams[13] = 'Northgate Panthers'
        SportsTeam.query.filter_by(tsdb_id=13).one().full_name = 'Northgate Panthers'   # the football team's name
        db.session.commit()
        self.channel('US (PRETEND+ 060) | Harborview vs. Ironvale Nov 08 1:00PM ET')
        self.channel('US (PRETEND+ 061) | Harborview Lightning vs. Northgate Panthers Nov 09 1:00PM ET')
        self.run_match()
        self.assertEqual(self.named(event) + self.named(other), [])

    def test_a_league_of_schools_needs_a_clock_near_the_start(self):
        """ESPN+'s `1:00PM ET` gives a date only (design 6.8), and a date cannot tell a school's
        football game from its basketball game the same day; a clock with a timezone can."""
        college = self.league(9010, ['NCAA Pretend Football', 'NCAAPF'], sport='American Football')
        for tid, full in ((41, 'Duneport'), (42, 'Ironvale State')):
            self.teams[tid] = full
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full]), last_looked_up=NOW))
        db.session.commit()
        game = self.game(42, 41, league=college)
        self.channel('US (PRETEND+ 083) | Duneport vs. Ironvale State Nov 08 1:00PM ET')
        live = self.channel('LIVE | DUNEPORT VS. IRONVALE STATE | Sun 08 Nov 13:00 EST (US) | 8K EXCLUSIVE')
        self.channel('LIVE | DUNEPORT VS. IRONVALE STATE | Sun 08 Nov 19:00 EST (US) | 8K EXCLUSIVE')
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(game)], [live.id])


class SportWordTests(NameCase):
    """ESPN+ names a college football game `Football: Duke vs. #7 Miami`, in a category that carries
    every sport, with no league in the name (dev/changelog/1562)."""

    def setUp(self):
        super().setUp()
        self.hockey.sport = 'Ice Hockey'
        db.session.commit()

    def test_a_name_naming_the_leagues_sport_and_a_game_is_read(self):
        event = self.game(11, 12)
        ch = self.channel('US (ESPN+ 040) | Hockey: Ironvale Blackhawks vs. #7 Harborview Lightning '
                          '(2099-11-08 12:01:15)', category='ESPN+')
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual((m.channel_id, m.strength), (ch.id, SPORTS_MATCH_STRONG))
        self.assertIn('matched on the sport named in it, both teams by name', m.reason)

    def test_the_sport_with_the_teams_by_city_only_is_not_read(self):
        """Every league of a sport shares its word: `Football: Pittsburgh vs. Miami` is a college game,
        never the Steelers and Dolphins by their cities."""
        event = self.game(11, 12)
        self.channel('Hockey: Ironvale vs Harborview Nov 8 1:00PM ET', category='ESPN+')
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_a_soccer_league_does_not_read_football(self):
        """`Football: Duke vs. #7 Miami` is American football; only a soccer league's own word counts,
        and the two teams' full names do not say the league past it either (pair_may_say)."""
        soccer = self.league(9005, ['Pretend Soccer League'], sport='Soccer')
        event = self.game(13, 14, league=soccer)
        self.channel('Football: Northgate Owls vs. Saint-Rémy Comets', category='ESPN+')
        self.run_match()
        self.assertEqual(self.named(event), [])
        ch = self.channel('Soccer: Northgate Owls vs. Saint-Rémy Comets', category='ESPN+')
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(event)], [ch.id])

    def test_another_leagues_category_is_not_read_by_a_sport_word(self):
        event = self.game(11, 12)
        self.tie(self.football, 'US| PFL PPV')
        self.channel('Hockey: Ironvale Blackhawks vs. Harborview Lightning', category='US| PFL PPV')
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_another_sport_or_another_league_in_the_name_is_not_read(self):
        event = self.game(11, 12)
        football = self.game(1, 2, league=self.football)
        for name in ('Basketball: Ironvale Blackhawks vs. Harborview Lightning',
                     'Hockey and Soccer: Ironvale Blackhawks vs. Harborview Lightning',
                     'PFL Hockey: Ironvale Blackhawks vs. Harborview Lightning',
                     'Hockey: Ironvale Bears vs. Harborview Gulls'):
            self.channel(name, category='ESPN+')
        self.run_match()
        self.assertEqual(self.named(event) + self.named(football), [])

    def test_a_league_whose_sport_is_not_known_reads_no_sport_word(self):
        self.hockey.sport = None
        db.session.commit()
        event = self.game(11, 12)
        self.channel('Hockey: Ironvale Blackhawks vs. Harborview Lightning', category='ESPN+')
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_a_sport_word_never_names_a_race(self):
        """A tour's `Golf: ...` names would all read as the one tournament of its day."""
        golf = self.league(9004, ['Pretend Golf Tour'], sport='Golf')
        race = self.race('Harborview Open', FACEOFF, golf)
        self.channel('Golf: Harborview Open Nov 8', category='ESPN+')
        self.run_match()
        self.assertEqual(self.named(race), [])

    def test_ncaaf_is_suggested_for_college_football(self):
        """`NCAAF 27: 1pm Arkansas State at Coastal Carolina`: the providers' word for TheSportsDB's
        league 4479, offered on its page while the league lacks it."""
        league = self.league(4479, ['NCAA Division 1 Football', 'College Football'])
        self.assertEqual(sports_match.suggested_terms(league), ['NCAAF'])

    def test_college_football_is_known_for_ncaa_division_1_football(self):
        """dev/docs/BUGS.md 2026-11-16: US guides title the league's games `College Football`, which
        TheSportsDB's `NCAA Division 1 Football` and `NCAA Football` do not contain, so a new install
        matched almost none of them."""
        from app import sports_data
        seeded = sports_data.with_known_terms(4479, ['NCAA Division 1 Football', 'NCAA Football'])
        self.assertIn('College Football', seeded)
        league = self.league(4479, ['NCAA Division 1 Football', 'NCAA Football'])
        self.assertEqual(sports_match.suggested_terms(league), ['NCAAF', 'College Football'])


class TimeTests(NameCase):
    def test_a_names_time_far_off_in_a_trusted_league_is_weak_and_says_how_far(self):
        self.trust(self.hockey)
        event = self.game(11, 12)
        self.channel('Live | Lightning @ Blackhawks | PHL.TV | Sun 08 Nov 15:00 EST (US)')
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual(m.strength, SPORTS_MATCH_WEAK)
        self.assertIn('is 120 minutes after the listed start', m.reason)

    def test_within_45_minutes_agrees(self):
        self.trust(self.hockey)
        event = self.game(11, 12)
        self.channel('PHL: Lightning @ Blackhawks | Sun 08 Nov 13:30 EST (US)')
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual((m.strength, m.airing), (SPORTS_MATCH_STRONG, SPORTS_AIRING_FIRST))

    def test_a_name_with_no_date_and_a_home_and_home_series_goes_to_the_nearer_and_is_weak(self):
        tonight = self.game(11, 12, start=NOW + timedelta(hours=8))
        tomorrow = self.game(12, 11, start=NOW + timedelta(hours=32))
        self.channel('PHL 03: 7pm Blackhawks @ Lightning')
        self.run_match()
        self.assertEqual(self.named(tomorrow), [])
        (m,) = self.named(tonight)
        self.assertEqual(m.strength, SPORTS_MATCH_WEAK)
        self.assertIn('2 meetings of these teams are within a week', m.reason)

    def test_a_game_more_than_a_week_out_is_not_named_by_a_name_with_no_date(self):
        event = self.game(11, 12, start=NOW + timedelta(days=8))
        self.channel('PHL 03: 7pm Blackhawks @ Lightning')
        self.run_match()
        self.assertEqual(self.named(event), [])

    def test_a_replays_category_makes_a_replay(self):
        event = self.game(11, 12)
        self.tie(self.hockey, 'US| PHL REPLAY', replay=True)
        self.channel('PHL 03: Blackhawks @ Lightning', category='US| PHL REPLAY')
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual(m.airing, SPORTS_AIRING_REPLAY)


class RenameTests(NameCase):
    def test_a_rename_to_the_next_game_marks_the_old_one_gone(self):
        first = self.game(11, 12)
        second = self.game(13, 14, start=FACEOFF + timedelta(days=1))
        ch = self.channel('PHL 01: 1pm Blackhawks @ Lightning')
        self.run_match()
        self.assertEqual(len(self.named(first)), 1)
        self.rename(ch, 'PHL 01: 7pm Comets @ Owls')
        self.run_match()
        (old,) = self.named(first)
        self.assertIsNotNone(old.gone_since)
        (new,) = self.named(second)
        self.assertIsNone(new.gone_since)

    def test_a_name_moving_on_after_the_game_is_left_alone(self):
        event = self.game(11, 12, start=NOW - timedelta(hours=10))
        ch = self.channel('End | PHL: Blackhawks @ Lightning')
        self.run_match()
        self.assertEqual(len(self.named(event)), 1)
        self.rename(ch, 'PHL | 01 -')
        self.run_match()
        (m,) = self.named(event)
        self.assertIsNone(m.gone_since)

    def test_a_rejection_survives_a_rename_that_still_names_the_game(self):
        event = self.game(11, 12)
        ch = self.channel('NEXT | PHL: Blackhawks @ Lightning | Sun 08 Nov 13:00 EST (US)')
        self.run_match()
        (m,) = self.named(event)
        sports_match.mark_wrong(event.id, [m.id], True)
        self.rename(ch, 'LIVE | PHL: Blackhawks @ Lightning | Sun 08 Nov 13:00 EST (US)')
        self.run_match()
        (m,) = self.named(event)
        self.assertIsNotNone(m.rejected_at)
        self.assertTrue(m.program_title.startswith('LIVE'))

    def test_a_channel_given_guide_rows_stops_being_read_by_its_name(self):
        event = self.game(11, 12)
        ch = self.channel('PHL 01: 1pm Blackhawks @ Lightning')
        self.run_match()
        make_epg_entry(ch, title='Pretend Hockey Tonight', start_time=FACEOFF, duration_minutes=180)
        db.session.commit()
        self.run_match()
        (m,) = self.named(event)
        self.assertIsNotNone(m.gone_since)


class RaceTests(NameCase):
    def setUp(self):
        super().setUp()
        self.cup = self.league(9003, ['Pretend Cup Series'])
        self.final = self.race('Pretend Cup Series Championship Race', FACEOFF + timedelta(hours=1), self.cup)

    def test_a_race_name_with_a_date(self):
        self.channel('Pretend: Pretend Cup Series Championship Race @ Nov 8 14:30 PM :MAX US 04')
        self.run_match()
        (m,) = self.named(self.final)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertIn('the only race of the series that day', m.reason)

    def test_a_race_whose_name_the_channel_gives(self):
        named = self.race('Harborview 500', FACEOFF + timedelta(days=5), self.cup)
        self.channel('Pretend Cup Series: Harborview 500 @ Nov 13 2:00 PM :MAX US 05')
        self.run_match()
        (m,) = self.named(named)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertIn('it names this race', m.reason)

    def test_a_race_the_channel_names_differently_is_weak_and_says_both(self):
        named = self.race('Harborview 500', FACEOFF + timedelta(days=5), self.cup)
        self.channel('Pretend Cup Series: Ironvale 400 @ Nov 13 2:00 PM :MAX US 05')
        self.run_match()
        (m,) = self.named(named)
        self.assertEqual(m.strength, SPORTS_MATCH_WEAK)
        self.assertIn('TheSportsDB calls the race "Harborview 500"', m.reason)

    def test_qualifying_is_not_the_race(self):
        self.channel('Pretend Cup Series Qualifying: Championship Race @ Nov 8 14:30 :TSN+  58')
        self.run_match()
        self.assertEqual(self.named(self.final), [])

    def test_a_session_is_never_matched_by_a_name_and_a_bare_name_on_its_day_matches_nothing(self):
        """Practice and qualifying are matched by guide listings that name them, never by a channel's
        name; a name that does not name the race on a day that also holds a session is as likely the
        session (dev/changelog/1633)."""
        named = self.race('Harborview 500', FACEOFF + timedelta(days=5), self.cup)
        quali = self.race('Harborview 500 Qualifying', FACEOFF + timedelta(days=5, hours=-3), self.cup)
        self.channel('Pretend Cup Series: Harborview 500 Qualifying @ Nov 13 11:00 AM :MAX US 06')
        self.channel('Pretend Cup Series @ Nov 13 11:00 AM :MAX US 07')
        self.channel('Pretend Cup Series: Harborview 500 @ Nov 13 2:00 PM :MAX US 05')
        self.run_match()
        self.assertEqual(self.named(quali), [])
        (m,) = self.named(named)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertIn('it names this race', m.reason)

    def test_a_sprint_is_matched_by_a_name_that_names_the_sprint_and_not_the_race(self):
        """A sprint is a race and a rule counts it, so an event channel can record it."""
        race = self.race('Harborview 500', FACEOFF + timedelta(days=5), self.cup)
        sprint = self.race('Harborview 500 Sprint', FACEOFF + timedelta(days=4), self.cup)
        self.channel('Pretend Cup Series: Harborview 500 Sprint @ Nov 12 2:00 PM :MAX US 05')
        self.run_match()
        (m,) = self.named(sprint)
        self.assertEqual(m.strength, SPORTS_MATCH_STRONG)
        self.assertEqual(self.named(race), [])

    def test_an_onboard_or_driver_feed_is_not_the_race(self):
        """A race's side feeds are named for it and dated like the main one on prod (`Live | Onboard |
        Formel 1 ... Grand Prix | ...`); the main feed is what is recorded and played (dev/docs/BUGS.md
        2026-11-18 @ 09:04:05 AM)."""
        for name in ('Live | Onboard | Pretend Cup Series Championship Race | Nov 8 14:30 | PPV 61',
                     'Pretend Cup Series Championship Race Driver Tracker @ Nov 8 14:30 :MAX US 06',
                     'Pretend Cup Series Pit Lane: Championship Race @ Nov 8 14:30 :MAX US 07'):
            self.channel(name)
        self.run_match()
        self.assertEqual(self.named(self.final), [])

    def test_a_race_name_with_no_date_is_not_matched(self):
        self.channel('Pretend Cup Series Championship Race | 8K EXCLUSIVE')
        self.run_match()
        self.assertEqual(self.named(self.final), [])


class GuideCountsTests(NameCase):
    def test_guide_readers_do_not_count_name_matches(self):
        """The league page's guide column, a recording's link and the trust measurement read guide
        matches only; a name match carries no listing a recording could be made from."""
        event = self.game(11, 12)
        self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US)')
        self.run_match()
        self.assertEqual(len(self.named(event)), 1)
        self.assertEqual(sports_match.game_counts([event.id]), {})
        self.assertEqual(SportsMatch.query.filter_by(kind=SPORTS_MATCH_KIND_GUIDE).count(), 0)
        db.session.expire_all()
        self.assertIsNone(db.session.get(SportsEvent, event.id).guide_start)


class HiddenTests(NameCase):
    """dev/docs/BUGS.md 2026-11-08 11:47: a hidden channel carries no guide rows, so it read as an event
    channel with only its name and was offered on the league page."""

    def hide(self, ch, hidden=True):
        db.session.get(Channel, ch.id).hidden = hidden
        db.session.commit()

    def listing(self, ch):
        make_epg_entry(ch, title='PHL Hockey', sub_title='Ironvale Blackhawks at Harborview Lightning',
                       start_time=FACEOFF, duration_minutes=180)
        db.session.commit()

    def test_a_hidden_event_channel_is_not_read_by_its_name(self):
        event = self.game(11, 12)
        hidden = self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (SE) | SE: PPV 28')
        shown = self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US) | US: PPV 2')
        self.hide(hidden)
        self.run_match()
        self.assertEqual([m.channel_id for m in self.named(event)], [shown.id])

    def test_a_channel_hidden_after_it_was_named_is_gone_and_back_when_shown(self):
        event = self.game(11, 12)
        ch = self.channel('NEXT | PHL HARBORVIEW - IRONVALE | Sun 08 Nov 13:00 EST (US) | US: PPV 2')
        self.run_match()
        self.hide(ch)
        self.run_match()
        (m,) = self.named(event)
        self.assertEqual(m.gone_since, NOW)
        self.hide(ch, False)
        self.run_match()
        (m,) = self.named(event)
        self.assertIsNone(m.gone_since)

    def test_a_hidden_channels_listing_is_not_a_guide_match(self):
        """Hiding deletes a channel's rows; one left behind is still not an offer."""
        event = self.game(11, 12)
        hidden, shown = self.channel('PHL Network'), self.channel('PHL Network 2')
        self.listing(hidden)
        self.listing(shown)
        self.hide(hidden)
        self.run_match()
        found = SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE).all()
        self.assertEqual([m.channel_id for m in found], [shown.id])
        self.assertEqual(db.session.get(SportsEvent, event.id).guide_channels, 1)

    def test_the_league_page_drops_a_channel_the_moment_it_is_hidden(self):
        """The matcher runs only after a sync, a guide import or a schedule update, so the readers
        filter too: a hide must not wait for the next sync to leave the page."""
        event = self.game(11, 12)
        hidden, shown = self.channel('PHL Network'), self.channel('PHL Network 2')
        self.listing(hidden)
        self.listing(shown)
        self.run_match()
        self.assertEqual(sports_match.game_counts([event.id])[event.id]['channels'], 2)
        self.hide(hidden)
        self.assertEqual(sports_match.game_counts([event.id])[event.id]['channels'], 1)
        found = sports_match.listing_sections(event.id, None, False)
        self.assertEqual([c['channel_id'] for groups in found['sections'].values() for g in groups
                          for c in g['channels']], [shown.id])


class SyncTriggerTests(NameCase):
    def test_a_sync_that_imports_no_guide_still_queues_a_match(self):
        """Names change at a sync, and an account with no guide source imports none, so the
        import's own request never comes."""
        self.game(11, 12)
        sim = serve_for_test(self, load_world(SMALL))
        view = sim.account('meadow-m3u')
        account = M3uAccount(name='Meadow', m3u_url=view.m3u_url, status='OK')
        db.session.add(account)
        db.session.commit()
        with mock.patch('app.scheduler.queue_sports_match') as queued:
            _do_sync(account.id, threading.Event())
        reasons = [c.kwargs.get('reason') for c in queued.call_args_list]
        self.assertIn(f'account #{account.id} synced its channels', reasons)

    def test_a_simulated_providers_event_slots_are_read_after_a_real_sync(self):
        """The simulator's event slots (`<sport> GAME 03: Away vs Home 19:30`, a clock with no date,
        no guide rows) come through the real sync and are matched by name to a stored game."""
        sim = serve_for_test(self, load_world(SMALL))
        view = sim.account('meadow-m3u')
        account = M3uAccount(name='Meadow', m3u_url=view.m3u_url, status='OK')
        db.session.add(account)
        db.session.commit()
        _do_sync(account.id, threading.Event())
        db.session.expire_all()
        slot = re.compile(r'\b([A-Za-z]+) (?:EVENT|GAME|MATCH|PPV) \d+: ([A-Za-z]+) vs ([A-Za-z]+)\b', re.I)
        found = next(((ch, m) for ch in Channel.query.filter_by(account_id=account.id).all()
                      if (m := slot.search(ch.name))), None)
        self.assertIsNotNone(found, 'the small world carries no timed event slot')
        ch, m = found
        sport, away, home = m.groups()
        league = self.league(9100, [sport])
        for tid, team in ((901, home), (902, away)):
            db.session.add(SportsTeam(tsdb_id=tid, full_name=team, names=json.dumps([team]), city='',
                                      last_looked_up=NOW))
        self.teams.update({901: home, 902: away})
        db.session.commit()
        event = self.game(901, 902, start=datetime.utcnow() + timedelta(hours=6), league=league)
        sports_match.run(pause=0)
        db.session.expire_all()
        names = {x.channel_id for x in self.named(event)}
        self.assertIn(ch.id, names)

    def test_nothing_is_queued_with_nothing_stored(self):
        sim = serve_for_test(self, load_world(SMALL))
        view = sim.account('meadow-m3u')
        account = M3uAccount(name='Meadow', m3u_url=view.m3u_url, status='OK')
        db.session.add(account)
        db.session.commit()
        with mock.patch('app.scheduler.queue_sports_match') as queued:
            _do_sync(account.id, threading.Event())
        queued.assert_not_called()


if __name__ == '__main__':
    unittest.main()
