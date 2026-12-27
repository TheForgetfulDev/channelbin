"""What event is on a channel, and when (app/channel_events.py, dev/changelog/2374): the answer
ChannelBin TV's event guide hides, sorts and names rows by.

  - TitleTests: which titles are filler, and the programs that must never read as filler.
  - JudgeTests: the four answers from listings, names and matches, with no database.
  - ShownTests: the times a channel is up in a category that hides the ones with nothing on.
  - ReadTests: the same through the database: which matches count, a sports channel, a merged one,
    and a fixed number of queries however many channels.
  - ApiTests: what GET /catalog sends.
  - SortTests: which categories can sort by event start, and what a TV is told of them.
  - GameRowTests: naming a row after its game and one row per game, in the same categories.
"""
import json
import sqlite3
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import event as sa_event

import app.output_feed as feed
from app import channel_events as ce, db, output_arrangement as arr, player_api, sports_feed
from app.database import (OutputCategory, OutputItem, SportsEvent, SportsFeedChannel, SportsFollow, SportsLeague,
                          SportsTeam, SportsUpNextChannel)
from tests.support import seed
from tests.support.app import make_test_app
from tests.support.player_api import PlayerCase

NOW = datetime(2026, 12, 26, 18, 0)
GAME = ce.Game(7, 'Gulls at Bears', 'NHL')
SLOT = 'NHL | 04 - 7pm Gulls @ Bears'


def _at(hours):
    return NOW + timedelta(hours=hours)


def _item(title, start, hours=2.0, sub_title='', described=False):
    return ce._Listing(title, sub_title, described, _at(start), _at(start + hours))


def _blocks(title, first, last, hours=2, **kw):
    return [_item(title, h, hours, **kw) for h in range(first, last, hours)]


def _judge(name, listings=(), listed=None, named=()):
    stream = ce._Stream({name.lower()}, list(listings), {_at(h): v for h, v in (listed or {}).items()}, list(named))
    return ce.judge((name,), stream, NOW)


class TitleTests(unittest.TestCase):
    def test_filler(self):
        for title in ('No Game Today', 'No EVENT Today', 'No Match Today', '- NO EVENT STREAMING - | 8K EXCLUSIVE',
                      'Game Has Ended', 'Signing Off', 'SIGN OFF', 'Check Fixtures', 'Next Event Dec 27th',
                      'Next Game: NHL Hockey on 2026-12-27 at 03:00PM EST', 'Tonight @ 8:15 PM EST',
                      'Today @ 3:00 PM GMT', 'Wednesday @ 4:00 PM EST', 'Jan 2 @ 2:00 PM EST'):
            self.assertTrue(ce.is_filler_title(title), title)

    def test_programs(self):
        for title in ('The Tonight Show', 'Tonight', 'Sunday Night Football', 'Today', 'NHL Hockey', '', None,
                      'Denver Nuggets @ Golden State Warriors', 'Monday @ the Movies', 'Next Generation',
                      'No Country for Old Men', 'Saturday Night Live', 'Game Night', 'March Madness'):
            self.assertFalse(ce.is_filler_title(title), title)

    def test_a_name_that_says_nothing_is_on(self):
        self.assertTrue(ce.says_nothing_on('01. Rugby | No Event'))
        self.assertFalse(ce.says_nothing_on(SLOT))
        self.assertFalse(ce.says_nothing_on(None))


class JudgeTests(unittest.TestCase):
    def test_a_game_between_filler_is_the_only_event(self):
        got = _judge('NBA | Hawks', _blocks('No Game Today', -4, 4) + [_item('Hornets @ Hawks', 4, 3.5)]
                     + _blocks('Signing Off', 8, 20, 4), {4: [(True, GAME)]})
        self.assertEqual((got.state, got.guide), (ce.STATE_EVENTS, True))
        self.assertEqual([(e.source, e.title, e.start, e.game) for e in got.events],
                         [(ce.FROM_GUIDE, 'Hornets @ Hawks', _at(4), GAME)])

    def test_a_real_listing_with_no_game_is_an_event(self):
        got = _judge('Netflix 01', _blocks('Today @ 8:00 PM ET', -4, 6) + [_item('WWE Raw', 6, 3, 'Live from Tampa')])
        self.assertEqual([(e.title, e.game) for e in got.events], [('WWE Raw: Live from Tampa', None)])

    def test_an_event_that_is_over_is_gone_and_one_on_now_is_not(self):
        filler = _blocks('No Game Today', 2, 20)
        self.assertEqual(_judge('X', [_item('Gulls @ Bears', -3, 3)] + filler).state, ce.STATE_QUIET)
        self.assertEqual(_judge('X', [_item('Gulls @ Bears', -3, 3.5)] + filler).state, ce.STATE_EVENTS)

    def test_a_replay_or_a_game_that_is_off_is_no_event(self):
        got = _judge('X', [_item('Gulls @ Bears', 2, 3)], {2: [(False, GAME)]})
        self.assertEqual(got.state, ce.STATE_QUIET)
        both = _judge('X', [_item('Gulls @ Bears', 2, 3)], {2: [(False, ce.Game(1, 'Old', 'NHL')), (True, GAME)]})
        self.assertEqual(both.events[0].game, GAME)

    def test_a_guide_that_only_repeats_the_name_says_nothing(self):
        got = _judge('PPV EVENT 04', _blocks('PPV EVENT 04', -4, 40))
        self.assertEqual((got.state, got.guide, got.events), (ce.STATE_UNKNOWN, True, ()))
        # Once is enough: no repeat is needed.
        self.assertEqual(_judge('PPV EVENT 04', [_item('PPV Event 04', 0, 2)]).state, ce.STATE_UNKNOWN)

    def test_a_name_from_before_the_rename_repeated_in_blocks_is_filler(self):
        self.assertEqual(_judge('AU (STAN 16)', _blocks('AU (STAN 16) | Morning Show', -4, 40)).state, ce.STATE_UNKNOWN)
        self.assertEqual(_judge('Knicks HD', _blocks('NBA | New York Knicks', -4, 20, 1)).state, ce.STATE_UNKNOWN)
        # A listing of that title that says more is a program.
        got = _judge('UFC 01', _blocks('UFC 300', -4, 5, 1) + [_item('UFC 300', 5, 3, 'Main card', True)])
        self.assertEqual([e.title for e in got.events], ['UFC 300: Main card'])
        # Eight-hour blocks with the channel's own description.
        self.assertEqual(_judge('Sundays', _blocks('Every Sunday Afternoon', -8, 40, 8, described=True)).state,
                         ce.STATE_UNKNOWN)

    def test_the_same_event_in_two_parts_is_not_a_repeat(self):
        got = _judge('X', [_item('Gulls @ Bears', 1, 2), _item('Gulls @ Bears', 3, 2)])
        self.assertEqual(len(got.events), 2)
        # Three short parts are still one evening's event.
        self.assertEqual(len(_judge('X', _blocks('Gulls @ Bears', 1, 4, 1)).events), 3)
        apart = [_item('Daily Show', h, 2, described=True) for h in (0, 2, 4, 6)]
        self.assertEqual(len(_judge('X', apart).events), 4)

    def test_a_block_as_long_as_a_day_is_a_placeholder(self):
        self.assertEqual(_judge('X', [_item('Gulls Hockey', -2, 24)]).state, ce.STATE_UNKNOWN)
        # Matched to a game, it still does not say when, and never that nothing is on.
        self.assertEqual(_judge('X', [_item('Gulls Hockey', -2, 24)], {-2: [(True, GAME)]}).state, ce.STATE_UNKNOWN)

    def test_a_matched_listing_named_like_its_channel_is_an_event(self):
        got = _judge(SLOT, [_item(SLOT, 1, 3, described=True)], {1: [(True, GAME)]})
        self.assertEqual(got.events[0].game, GAME)

    def test_an_ordinary_channel(self):
        day = [_item(f'Show {h}', h, 1, described=True) for h in range(-12, 40)]
        self.assertEqual(_judge('NBA TV', day), ce.ChannelEvents(ce.STATE_ORDINARY, True))
        # It signs off for part of the day.
        self.assertEqual(_judge('BBC Three', day[:40] + [_item('Signing Off', 28, 6)]).state, ce.STATE_ORDINARY)
        # A marathon is not a reason to call it anything else.
        self.assertEqual(_judge('HLN', day[:24] + _blocks('Forensic Files', 12, 40, 1)).state, ce.STATE_ORDINARY)

    def test_a_slot_with_games_all_day_is_not_ordinary(self):
        starts = (-8, -4, 0, 4, 8)
        games = [_item(f'Team {h} @ Bears', h, 3.5) for h in starts]
        matched = {h: [(True, GAME)] for h in starts}
        self.assertEqual(len(_judge('NFL Package 01', games, matched).events), 3)
        # Nor back to back.
        starts = range(-12, 24, 4)
        self.assertEqual(_judge('NFL Package 01', [_item(f'Team {h} @ Bears', h, 4) for h in starts],
                                {h: [(True, GAME)] for h in starts}).state, ce.STATE_EVENTS)
        # Nor with hours of nothing between programs that match nothing.
        self.assertEqual(_judge('X', [_item(f'Bout {h}', h, 3) for h in range(-12, 40, 6)]).state, ce.STATE_EVENTS)
        # A network with a game tonight still is.
        day = [_item(f'Show {h}', h, 1) for h in range(-12, 40) if h not in (4, 5, 6)] + [_item('Gulls @ Bears', 4, 3)]
        self.assertEqual(_judge('NBA TV', day, {4: [(True, GAME)]}).state, ce.STATE_ORDINARY)

    def test_an_hourly_name_is_no_marathon(self):
        some = [_item(f'Show {h}', h, 1, described=True) for h in range(-12, 1)]
        self.assertNotEqual(_judge('X', some + _blocks('X', 1, 40, 1)).state, ce.STATE_ORDINARY)

    def test_an_ordinary_guide_that_has_run_out_is_not_known(self):
        got = _judge('NBA TV', [_item(f'Show {h}', h, 1) for h in range(-12, 0)])
        self.assertEqual((got.state, got.guide), (ce.STATE_UNKNOWN, False))

    def test_a_name_that_says_it_is_always_on(self):
        for name in ('US: 24/7 MARTIN', 'NCAAF 11: SEC NETWORK', 'NFL | NFL RED ZONE', 'NFL REDZONE'):
            self.assertEqual(_judge(name).state, ce.STATE_ORDINARY, name)
        # Not when the name says nothing is on or gives an event, or its guide does.
        self.assertEqual(_judge('- NO EVENT STREAMING - | SEC NETWORK').state, ce.STATE_QUIET)
        self.assertEqual(_judge('NEXT | Gulls v Bears | Sat 26 Dec 19:00 EST | US NETWORK 4').state, ce.STATE_EVENTS)
        self.assertEqual(_judge('NFL REDZONE', [_item('NFL RedZone - Week 16', 23, 7)]).state, ce.STATE_EVENTS)

    def test_a_game_only_the_name_gives(self):
        window = (_at(1), _at(4.5))
        got = _judge(SLOT, _blocks(SLOT, -4, 40), named=[(True, GAME, window)])
        self.assertEqual(got.events, (ce.Event(ce.FROM_NAME, GAME.name, *window, game=GAME),))
        # The guide's own listing of the hours wins, whatever it lists.
        listed = _judge(SLOT, [_item('Boxing', 2, 2)], named=[(True, GAME, window)])
        self.assertEqual([e.title for e in listed.events], ['Boxing'])

    def test_a_name_match_whose_game_is_over_does_not_hide_the_name_of_today(self):
        old = (True, ce.Game(1, 'Old', 'NHL'), (_at(-300), _at(-296)))
        got = _judge('NEXT | Utes v Aggies | Sat 26 Dec 19:00 EST', named=[old])
        self.assertEqual([(e.start, e.game) for e in got.events], [(datetime(2026, 12, 27), None)])
        self.assertEqual(_judge(':ESPN+  96', named=[old]).state, ce.STATE_UNKNOWN)

    def test_a_name_match_of_a_game_that_is_off(self):
        self.assertEqual(_judge(SLOT, named=[(False, GAME, (_at(1), _at(4)))]).state, ce.STATE_QUIET)

    def test_a_race_with_no_time_takes_the_names(self):
        race = ce.Game(9, 'Lakeside 400', 'NASCAR')
        got = _judge('NASCAR | Dec 27', named=[(True, race, None)])
        self.assertEqual(got.events, (ce.Event(ce.FROM_NAME, race.name, day=date(2026, 12, 27), game=race),))

    def test_a_clock_with_no_time_zone_gives_only_the_day(self):
        name = 'US (Peacock 005) | Hull City v. Liverpool (2026-12-27 12:30:00)'
        self.assertEqual(_judge(name).events, (ce.Event(ce.FROM_NAME, name, day=date(2026, 12, 27)),))

    def test_a_listing_stands_for_a_named_day_only_when_it_is_on_it(self):
        name = 'Hull v Leeds (2026-12-27 20:00:00)'
        self.assertEqual([e.title for e in _judge(name, [_item('Boxing', 0, 2)]).events], ['Boxing', name])
        self.assertEqual(len(_judge('Hull v Leeds (2026-12-26 20:00:00)', [_item('Boxing', 14, 2)]).events), 2)
        # 9 PM in New York on the 27th.
        self.assertEqual([e.title for e in _judge(name, [_item('Hull v Leeds', 32, 2)]).events], ['Hull v Leeds'])

    def test_the_other_name_is_read_when_the_shown_one_says_nothing(self):
        dated = 'Hull v Leeds (2026-12-27 20:00:00)'
        self.assertEqual(ce.judge(('NFL 01', dated), ce._Stream(), NOW).state, ce.STATE_EVENTS)
        self.assertEqual(ce.judge(('NFL 01 | No Event', dated), ce._Stream(), NOW).state, ce.STATE_QUIET)

    def test_a_day_is_held_until_it_is_over_everywhere(self):
        # At noon UTC a date ends in the last time zone.
        name, stream = 'Hull v. Leeds (2026-12-25 12:30:00)', ce._Stream()
        noon = datetime(2026, 12, 26, 12)
        self.assertEqual(ce.judge((name,), stream, noon - timedelta(minutes=1)).state, ce.STATE_EVENTS)
        self.assertEqual(ce.judge((name,), stream, noon).state, ce.STATE_QUIET)
        self.assertEqual(_judge('US (MiLB 005) |  (2098-12-31 08:00:04)').state, ce.STATE_QUIET)

    def test_a_name_that_says_it_is_over_or_empty(self):
        self.assertEqual(_judge('ENDED | Gulls v Bears | Sat 26 Dec 12:00 EST').state, ce.STATE_QUIET)
        self.assertEqual(_judge('IT | No Event').state, ce.STATE_QUIET)

    def test_neither_says_anything(self):
        self.assertEqual(_judge('NCAAF 27:'), ce.ChannelEvents(ce.STATE_UNKNOWN, False))

    def test_events_are_in_order_a_day_among_the_times(self):
        got = _judge('X', [_item('Later', 30, 2), _item('Sooner', 3, 2)])
        self.assertEqual([e.title for e in got.events], ['Sooner', 'Later'])


class ShownTests(unittest.TestCase):
    """When a channel is up in a category that hides the ones with nothing on (15.2)."""
    TZ = ZoneInfo('America/New_York')

    def times(self, one, hours=2, watched=False, now=NOW):
        return ce.shown_times(one, hours, now, self.TZ, watched)

    def test_from_the_hours_before_to_an_hour_after(self):
        got = _judge('X', [_item('Gulls @ Bears', 5, 3)])
        self.assertEqual(self.times(got), ((_at(3), _at(9)),))
        self.assertEqual(self.times(got, 0), ((_at(5), _at(9)),))
        for hours, hidden in ((2.99, True), (3, False), (8.99, False), (9, True)):
            self.assertIs(ce.is_hidden(self.times(got), _at(hours)), hidden, hours)

    def test_two_events_whose_times_touch_are_one_stretch(self):
        got = _judge('X', [_item('Gulls @ Bears', 1, 2), _item('Owls @ Foxes', 6, 2), _item('Cats @ Dogs', 20, 2)])
        self.assertEqual(self.times(got), ((_at(-1), _at(9)), (_at(18), _at(23))))

    def test_an_event_just_over_keeps_its_channel_up_an_hour(self):
        filler = _blocks('Game Has Ended', 0, 20)
        got = _judge('X', [_item('Gulls @ Bears', -3.5, 3)] + filler)
        self.assertEqual((got.state, got.events, got.over.title), (ce.STATE_QUIET, (), 'Gulls @ Bears'))
        self.assertEqual(self.times(got), ((_at(-5.5), _at(0.5)),))
        old = _judge('X', [_item('Gulls @ Bears', -5, 3)] + filler)
        self.assertEqual((old.over.title, self.times(old)), ('Gulls @ Bears', ()))
        self.assertIsNone(_judge('X', [_item('Gulls @ Bears', -10, 3)] + filler).over)

    def test_nothing_is_just_over_while_the_next_event_is_on(self):
        got = _judge('X', [_item('Gulls @ Bears', -4, 3), _item('Owls @ Foxes', -1, 3)])
        self.assertIsNone(got.over)

    def test_a_game_only_the_name_gives_is_just_over_too(self):
        got = _judge(SLOT, named=[(True, GAME, (_at(-3), _at(-0.5)))])
        self.assertEqual((got.over.game, self.times(got)), (GAME, ((_at(-5), _at(0.5)),)))
        self.assertIsNone(_judge(SLOT, named=[(False, GAME, (_at(-3), _at(-0.5)))]).over)

    def test_a_day_with_no_time_is_that_whole_day_here(self):
        one = ce.ChannelEvents(ce.STATE_EVENTS, False, (ce.Event(ce.FROM_NAME, 'X', day=date(2026, 12, 27)),))
        day = ((datetime(2026, 12, 27, 5), datetime(2026, 12, 28, 5)),)
        self.assertEqual(self.times(one), day)
        self.assertEqual(self.times(one, 48), day)

    def test_nothing_on_is_hidden_and_an_ordinary_channel_never_is(self):
        for state in (ce.STATE_QUIET, ce.STATE_UNKNOWN):
            self.assertEqual(self.times(ce.ChannelEvents(state, True)), ())
        self.assertTrue(ce.is_hidden((), NOW))
        ordinary = ce.ChannelEvents(ce.STATE_ORDINARY, True)
        self.assertIsNone(self.times(ordinary, watched=True))
        self.assertFalse(ce.is_hidden(None, NOW))

    def test_one_being_watched_stays_up(self):
        self.assertEqual(self.times(ce.ChannelEvents(ce.STATE_UNKNOWN, False), watched=True),
                         ((NOW - ce.CLOCK_SLACK, NOW + ce.WATCHED_FOR),))


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        ctx = self.t.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.now = datetime.utcnow().replace(microsecond=0)
        self.account = seed.make_account(name='harbor-one')
        self.league = SportsLeague(tsdb_id=9001, name='Pretend League', sport='Ice Hockey',
                                   match_terms=json.dumps(['NHL']))
        db.session.add(self.league)
        db.session.flush()

    def game(self, hours, n=1, **kw):
        event = SportsEvent(tsdb_id=7000 + n, league_id=self.league.id, name='Bears vs Gulls', home_team_id=1,
                            away_team_id=2, home_name='Bears', away_name='Gulls',
                            start_at=self.now + timedelta(hours=hours), **kw)
        db.session.add(event)
        db.session.flush()
        return event

    def channel(self, name='NHL 04'):
        return seed.make_channel(self.account, name=name, category_name='US| NHL PPV')

    def row(self, channel, kind=feed.KIND_CHANNEL):
        return feed.FeedRow(feed_id=2 * channel.provider_channel_id, kind=kind, num=1, name=channel.name,
                            category='', logo_channel_id=None, row=channel,
                            listings_provider_channel_id=channel.provider_channel_id)

    def on(self, *rows):
        db.session.commit()
        return ce.events_on(rows, {}, None, self.now)

    def one(self, channel, **kw):
        row = self.row(channel, **kw)
        return self.on(row)[row.feed_id]

    def test_a_matched_listing(self):
        ch, game = self.channel(), self.game(2)
        seed.make_guide_match(game, ch, title='Gulls @ Bears')
        got = self.one(ch)
        self.assertEqual(got.events, (ce.Event(ce.FROM_GUIDE, 'Gulls @ Bears', game.start_at,
                                               game.start_at + timedelta(hours=3),
                                               game=ce.Game(game.id, 'Gulls at Bears', 'Pretend League')),))

    def test_which_matches_name_a_game(self):
        for n, (fields, state, matched) in enumerate((
                ({'airing': 'replay'}, ce.STATE_QUIET, False),
                ({'airing': 'unknown'}, ce.STATE_EVENTS, True),
                ({'strength': 'weak'}, ce.STATE_EVENTS, False),
                ({'rejected_at': self.now}, ce.STATE_EVENTS, False),
                ({'gone_since': self.now}, ce.STATE_EVENTS, False)), start=1):
            ch = self.channel(f'NHL 0{n}')
            seed.make_guide_match(self.game(2, n), ch, title='Gulls @ Bears', **fields)
            got = self.one(ch)
            self.assertEqual((got.state, any(e.game for e in got.events)), (state, matched), fields)

    def test_a_game_that_is_off(self):
        for n, kw in enumerate(({'postponed': True}, {'espn_called_off': 'postponed'}), start=1):
            ch = self.channel(f'NHL 0{n}')
            seed.make_guide_match(self.game(2, n, **kw), ch, title='Gulls @ Bears')
            self.assertEqual(self.one(ch).state, ce.STATE_QUIET, kw)

    def test_a_game_a_name_gives_is_at_the_games_time(self):
        ch, game = self.channel('NHL | 04 - 7pm Gulls @ Bears'), self.game(2)
        seed.make_guide_match(game, ch, kind='channel_name', program_title=None, title_key=None)
        got = self.one(ch)
        self.assertEqual([(e.source, e.start, e.game.id) for e in got.events], [(ce.FROM_NAME, game.start_at, game.id)])

    def test_a_name_match_with_no_time_goes_with_its_date(self):
        """A game that was off, or a race nobody listed: neither may speak for the name of today."""
        for n, kw in enumerate(({'postponed': True}, {'home_team_id': 0, 'away_team_id': 0}), start=1):
            when = (self.now + timedelta(hours=5)).strftime('%Y-%m-%d %H:%M')
            ch = self.channel(f'NEXT | Slot {n} Utes v Aggies | {when} UTC')
            event = self.game(0, n)
            event.start_at = datetime.combine((self.now - timedelta(days=4)).date(), datetime.min.time())
            for k, v in kw.items():
                setattr(event, k, v)
            # A name's match has no listing, so no times (sports_match._store_names()).
            match = seed.make_guide_match(event, ch, kind='channel_name')
            match.program_start_time = match.program_stop_time = None
            got = self.one(ch)
            self.assertEqual([(e.source, e.game) for e in got.events], [(ce.FROM_NAME, None)], kw)
            event.start_at = datetime.combine(self.now.date(), datetime.min.time())
            got = self.one(ch)
            self.assertEqual(got.state, ce.STATE_QUIET if 'postponed' in kw else ce.STATE_EVENTS, kw)
            self.assertEqual([e.game.id for e in got.events], [] if 'postponed' in kw else [event.id])

    def test_the_name_a_lineup_gives_is_read(self):
        ch = self.channel('NFL 01')
        row = self.row(ch)
        row.name = 'NFL 01 | No Event'
        self.assertEqual(self.on(row)[row.feed_id].state, ce.STATE_QUIET)
        ch.lineup_name = 'NFL: Slot One'
        seed.make_epg_entry(ch, title='NFL: Slot One', start_time=self.now, duration_minutes=120)
        self.assertEqual(self.one(ch).state, ce.STATE_UNKNOWN)

    def test_another_accounts_name_for_the_stream_is_filler_too(self):
        ch, other = self.channel('NHL 04'), seed.make_channel(seed.make_account(name='harbor-two'), name='NHL: SLOT 4')
        seed.one_stream(ch, other)
        db.session.commit()
        seed.make_epg_entry(ch, title='NHL: Slot 4', start_time=self.now, duration_minutes=120)
        self.assertEqual(self.one(ch).state, ce.STATE_UNKNOWN)

    def test_a_merged_channel_is_read_by_its_guide_and_never_its_own_name(self):
        ch = self.channel()
        group = SimpleNamespace(name='Gulls v Bears | 2026-12-26')
        row = feed.FeedRow(feed_id=9, kind=feed.KIND_GROUP, num=1, name=group.name, category='', logo_channel_id=None,
                           row=group, listings_provider_channel_id=ch.provider_channel_id)
        self.assertEqual(self.on(row)[9].state, ce.STATE_UNKNOWN)
        seed.make_guide_match(self.game(2), ch, title='Gulls @ Bears')
        self.assertEqual(self.on(row)[9].state, ce.STATE_EVENTS)

    def test_a_sports_channel_has_its_games_and_not_its_fillers(self):
        rows = []
        for number in (1, 2):
            channel = SportsFeedChannel(league_id=self.league.id, number=number)
            db.session.add(channel)
            db.session.flush()
            served = sports_feed.Served(channel, self.league, f'Pretend {number}')
            rows.append(feed.FeedRow(feed_id=100 + number, kind=feed.KIND_SPORTS, num=1, name=served.name, category='',
                                     logo_channel_id=None, row=served, listings_provider_channel_id=None))
        game = self.game(2, feed_number=1)
        got = self.on(*rows)
        self.assertEqual([(e.start, e.game) for e in got[101].events],
                         [(game.start_at, ce.Game(game.id, 'Gulls at Bears', 'Pretend League', 'Gulls at Bears'))])
        self.assertEqual(got[102], ce.ChannelEvents(ce.STATE_QUIET, True))

    def test_every_kind_of_row_is_answered(self):
        ch = self.channel()
        for kind in (feed.KIND_UP_NEXT, feed.KIND_PIP):
            self.assertEqual(self.one(ch, kind=kind).state, ce.STATE_ORDINARY)
        with self.assertRaises(ValueError):
            self.one(ch, kind='something new')

    def test_the_number_of_queries_does_not_grow(self):
        def count(n, first):
            rows = []
            for i in range(first, first + n):
                ch = self.channel(f'NHL {i}')
                seed.make_guide_match(self.game(2, 2 * i), ch, title='Gulls @ Bears')
                seed.make_guide_match(self.game(9, 2 * i + 1), ch, kind='channel_name')
                rows.append(self.row(ch))
            db.session.commit()
            seen = []

            def note(_c, _cur, statement, *_a):
                seen.append(statement)
            sa_event.listen(db.engine, 'before_cursor_execute', note)
            try:
                got = ce.events_on(rows, {}, None, self.now)
            finally:
                sa_event.remove(db.engine, 'before_cursor_execute', note)
            self.assertTrue(all(len(x.events) == 2 for x in got.values()))
            return len(seen)
        self.assertEqual(count(2, 1), count(20, 100))


class ApiTests(PlayerCase):
    def setUp(self):
        super().setUp()
        self.alpha_feed = feed.feed_id_of(self.alpha)
        arr.reconcile()

    def test_the_catalog_sends_it_for_every_channel(self):
        now = datetime.utcnow().replace(microsecond=0)
        seed.make_epg_entry(self.alpha, title='Gulls @ Bears', start_time=now + timedelta(hours=1), duration_minutes=180)
        db.session.commit()
        feed.forget_answers()
        got = self.api('/catalog').get_json()
        ids = {str(c['feed_id']) for cat in got['categories'] for c in cat['channels']}
        self.assertEqual(set(got['events']), ids)
        one = got['events'][str(feed.feed_id_of(self.alpha))]
        self.assertEqual(one, {'state': 'events', 'guide': True, 'events': [{
            'start': (now + timedelta(hours=1)).isoformat() + 'Z', 'stop': (now + timedelta(hours=4)).isoformat() + 'Z',
            'day': None, 'title': 'Gulls @ Bears', 'from': 'guide', 'game': None}]})
        # Sent, like `on`, when the list itself has not changed, and no part of its version.
        again = self.api(f'/catalog?have={got["version"]}').get_json()
        self.assertEqual((again['changed'], again['events']), (False, got['events']))

    def hide(self, body, code=200):
        cat = self.tv()[0]['id']
        got = self.client.post(f'/api/iptv-output/arrange/categories/{cat}/channelbin-tv', json=body)
        self.assertEqual(got.status_code, code, got.get_json())
        return got.get_json()

    def tv(self):
        """(alpha's category, what is told of alpha) as a TV gets them."""
        got = self.api('/catalog').get_json()
        fid = self.alpha_feed
        cat = next(c for c in got['categories'] if any(ch['feed_id'] == fid for ch in c['channels']))
        return cat, got['events'][str(fid)], got['version']

    def test_a_category_that_hides_says_when_each_channel_is_up(self):
        now = datetime.utcnow().replace(microsecond=0)
        seed.make_epg_entry(self.alpha, title='Gulls @ Bears', start_time=now + timedelta(hours=5), duration_minutes=120)
        db.session.commit()
        feed.forget_answers()
        cat, one, version = self.tv()
        self.assertIsNone(cat['hides'])
        self.assertNotIn('shown', one)
        self.assertEqual(self.hide({'hide': True})['hours'], 2)
        cat, one, moved = self.tv()
        self.assertEqual(cat['hides'], {'hours_before': 2})
        self.assertEqual((one['shown'], one['over']), ([{'from': (now + timedelta(hours=3)).isoformat() + 'Z',
                                                         'until': (now + timedelta(hours=8)).isoformat() + 'Z'}], None))
        self.assertNotEqual(moved, version, 'an open TV is told')
        self.hide({'hours': 0})
        self.assertEqual(self.tv()[1]['shown'][0]['from'], (now + timedelta(hours=5)).isoformat() + 'Z')
        self.hide({'hide': False})
        self.assertNotIn('shown', self.tv()[1])

    def test_one_just_over_and_one_being_watched(self):
        now = datetime.utcnow().replace(microsecond=0)
        seed.make_epg_entry(self.alpha, title='Gulls @ Bears', start_time=now - timedelta(hours=4), duration_minutes=150)
        db.session.commit()
        self.hide({'hide': True})
        self.assertEqual((self.tv()[1]['shown'], self.tv()[1]['over']), ([], None))
        self.tv_play()
        one = self.tv()[1]          # who is watching is asked each time, never kept
        self.assertEqual(one['over']['title'], 'Gulls @ Bears')
        self.assertEqual(len(one['shown']), 1)
        self.assertEqual(one['over']['until'], one['shown'][0]['until'])
        self.assertGreater(one['over']['until'], (now + timedelta(minutes=29)).isoformat())

    def test_one_that_ends_while_the_answer_is_kept(self):
        now = datetime.utcnow().replace(microsecond=0)
        seed.make_epg_entry(self.alpha, title='Gulls @ Bears', start_time=now - timedelta(minutes=119), duration_minutes=120)
        db.session.commit()
        self.hide({'hide': True})
        cfg, fid = self._cfg(), str(self.alpha_feed)
        login = feed.feed_login_by_id(cfg['integrations']['output_feed'], self.login.id)
        self.assertIsNone(player_api.channel_events(cfg, login, now)[fid]['over'])
        later = player_api.channel_events(cfg, login, now + timedelta(minutes=2))[fid]
        self.assertEqual(later['over']['title'], 'Gulls @ Bears')

    def test_a_running_long_box_stops_at_the_next_event(self):
        now = datetime.utcnow().replace(microsecond=0)
        for start, minutes, title in ((-180, 170, 'Gulls @ Bears'), (20, 120, 'Owls @ Foxes')):
            seed.make_epg_entry(self.alpha, title=title, start_time=now + timedelta(minutes=start), duration_minutes=minutes)
        db.session.commit()
        self.hide({'hide': True})
        self.assertEqual(self.tv()[1]['over']['until'], (now + timedelta(minutes=20)).isoformat() + 'Z')

    def test_what_the_setting_refuses(self):
        for body in ({}, {'hide': 1}, {'hours': True}, {'hours': 'x'}, {'hours': 1.5}, {'hours': -1}, {'hours': 49}):
            self.hide(body, 400)
        self.hide({'hide': True, 'login': self.login.id}, 409)

    def test_it_starts_on_by_the_name_until_a_person_chooses(self):
        cat = OutputCategory(origin='arrived', source_name='US| NFL PPV')
        self.assertTrue(arr.tv_hides(cat))
        cat.name = 'Football'
        self.assertTrue(arr.tv_hides(cat), 'the name it arrives with still says so')
        cat.tv_hide_quiet = False
        self.assertFalse(arr.tv_hides(cat))
        cat = OutputCategory(origin='made', name='News', tv_hide_quiet=True)
        self.assertTrue(arr.tv_hides(cat))
        cat.tv_hide_quiet = None
        self.assertFalse(arr.tv_hides(cat))

    def test_hello_says_so(self):
        got = self.api('/hello').get_json()['capabilities']
        self.assertTrue({'channel_events', 'hides'} <= set(got))


class _LeagueCase(PlayerCase):
    """A league with two numbered sports channels, in the category ChannelBin makes for them."""
    def setUp(self):
        super().setUp()
        self.now = datetime.utcnow().replace(microsecond=0)
        self.league = SportsLeague(tsdb_id=4380, name='Pretend League', sport='Ice Hockey', feed_league_channels=True)
        db.session.add(self.league)
        db.session.flush()
        db.session.add_all([SportsFollow(league_id=self.league.id, team_tsdb_id=0),
                            SportsUpNextChannel(league_id=self.league.id, enabled=True),
                            SportsFeedChannel(league_id=self.league.id, team_tsdb_id=0, number=1),
                            SportsFeedChannel(league_id=self.league.id, team_tsdb_id=0, number=2)])
        db.session.commit()
        arr.reconcile()
        feed.forget_answers()
        self.own = OutputCategory.query.filter_by(source_name='Pretend League').one().id
        self.provider = OutputItem.query.filter_by(item_id=feed.feed_id_of(self.alpha)).one().category_id

    def ask(self, cat, body, code=200):
        got = self.client.post(f'/api/iptv-output/arrange/categories/{cat}/channelbin-tv', json=body)
        self.assertEqual(got.status_code, code, got.get_json())
        return got.get_json()

    def tv(self):
        got = self.api('/catalog').get_json()
        return got, {c['id']: c for c in got['categories']}

    def game(self, start, number=1):
        event = SportsEvent(tsdb_id=9000 + number, league_id=self.league.id, feed_number=number, name='Bears vs Gulls',
                            home_team_id=1, away_team_id=2, home_name='Bears', away_name='Gulls', start_at=start)
        db.session.add(event)
        db.session.commit()
        feed.forget_answers()


class SortTests(_LeagueCase):
    """Sort by event start (15.7): for the categories ChannelBin makes for its sports channels, alone."""
    def test_a_leagues_own_category_and_no_other(self):
        made = arr.make_category('My channels')['id']
        self.assertEqual(arr.tv_sortable(), {self.own})
        for cat in (self.provider, made):
            self.assertIn("league's own category", self.ask(cat, {'sort': True}, 400)['error'])
        self.ask(self.own, {'sort': 1}, 400)
        self.ask(self.own, {'sort': True, 'login': self.login.id}, 409)
        # A sports channel moved into the owner's category does not make that one ChannelBin's.
        item = OutputItem.query.filter_by(item_kind='league', item_id=self.league.id).one()
        arr.move_item(item.id, made, arr.PLACE_BOTTOM)
        self.assertEqual(arr.tv_sortable(), {self.own})

    def test_not_a_providers_category_of_the_leagues_name_nor_the_owners_that_became_its_home(self):
        cat = db.session.get(OutputCategory, self.own)
        cat.item_sort = 'provider'      # what one a provider sent first is made with
        db.session.commit()
        self.assertEqual(arr.tv_sortable(), set())
        cat.item_sort = None
        made = arr.make_category('My channels')['id']
        for item in OutputItem.query.filter_by(home_category_id=self.own):
            item.category_id = item.home_category_id = made
        db.session.commit()
        self.assertEqual(arr.tv_sortable(), set())

    def test_a_providers_category_is_made_with_a_sort_of_its_own(self):
        """What tv_sortable() tells the two apart by, as reconcile() makes them."""
        self.assertIsNone(db.session.get(OutputCategory, self.own).item_sort)
        self.assertIsNotNone(db.session.get(OutputCategory, self.provider).item_sort)

    def test_the_tv_is_told_and_the_order_and_numbers_stay(self):
        self.assertEqual({i for i, c in self.tv()[1].items() if c['sort']}, {self.own}, 'on until it is turned off')
        self.assertFalse(self.ask(self.own, {'sort': False})['sort'])
        before, cats = self.tv()
        self.assertEqual({c['sort'] for c in cats.values()}, {None})
        self.assertFalse(self.ask(self.provider, {'hide': False})['sort'])
        self.assertTrue(self.ask(self.own, {'sort': True})['sort'])
        after, sorted_cats = self.tv()
        self.assertEqual({i for i, c in sorted_cats.items() if c['sort'] == 'event_start'}, {self.own})
        self.assertNotEqual(after['version'], before['version'], 'an open TV is told')
        self.assertEqual([c['channels'] for c in cats.values()], [c['channels'] for c in sorted_cats.values()])
        self.assertIsNone(sorted_cats[self.own]['hides'], 'the other settings stay as they were')
        self.assertFalse(self.ask(self.own, {'sort': False})['sort'])
        self.assertEqual(self.tv()[1], cats)

    def test_one_stored_on_a_category_that_can_not_have_it_is_not_read(self):
        self.assertTrue(db.session.get(OutputCategory, self.provider).tv_sort_events)
        self.assertEqual(arr.tv_sorting(), {self.own})

    def test_a_sports_channel_says_what_is_just_over_and_no_other_does(self):
        start = self.now - sports_feed.MATCHUP_LENGTH - timedelta(minutes=20)
        self.game(start)
        self.game(self.now + timedelta(hours=2), number=2)
        self.ask(self.own, {'sort': False, 'name_games': False, 'one_row': False})
        cat = self.tv()[1][self.own]
        numbered = [str(c['feed_id']) for c in cat['channels'] if c['kind'] == 'sports']
        self.assertEqual(len(numbered), 2)
        self.assertFalse(any('over' in one for one in self.tv()[0]['events'].values()))
        self.ask(self.own, {'sort': True})
        events = self.tv()[0]['events']
        self.assertEqual({f for f, one in events.items() if 'over' in one}, set(numbered))
        over = events[numbered[0]]['over']
        self.assertEqual(over['start'], start.isoformat() + 'Z')
        self.assertGreater(over['until'], self.now.isoformat())
        self.assertIsNone(events[numbered[1]]['over'])
        self.assertNotIn('shown', events[numbered[0]], 'nothing is hidden by a sort')

    def test_migration_215_turns_it_on_once_and_picks_up_a_run_that_stopped(self):
        from app.migrations import _m214_tv_sorts_events, _m215_tv_sorts_events_by_default
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        cur = conn.cursor()

        def stored():
            return [r[0] for r in cur.execute('SELECT tv_sort_events FROM output_categories ORDER BY id')]
        cur.execute('CREATE TABLE output_categories (id INTEGER PRIMARY KEY)')
        cur.execute('INSERT INTO output_categories (id) VALUES (1), (2)')
        # As migration 214 first added it.
        cur.execute('ALTER TABLE output_categories ADD COLUMN tv_sort_events BOOLEAN NOT NULL DEFAULT 0')
        _m214_tv_sorts_events(conn, cur)
        self.assertEqual(stored(), [0, 0])
        _m215_tv_sorts_events_by_default(conn, cur)
        self.assertEqual(stored(), [1, 1])
        cur.execute('UPDATE output_categories SET tv_sort_events = 0 WHERE id = 2')
        _m215_tv_sorts_events_by_default(conn, cur)
        self.assertEqual(stored(), [1, 0], 'a choice made since is kept')
        for step in (_m215_tv_sorts_events_by_default, _m214_tv_sorts_events):
            cur.execute('ALTER TABLE output_categories DROP COLUMN tv_sort_events')
            step(conn, cur)
            self.assertEqual(stored(), [1, 1])

    def test_hello_says_so(self):
        self.assertIn('event_sort', self.api('/hello').get_json()['capabilities'])


class GameRowTests(_LeagueCase):
    """Name a row after its game, and one row per game (15.8): a league's own category alone."""

    def test_both_start_on_in_the_leagues_own_category_and_no_other(self):
        told = {i: c['games'] for i, c in self.tv()[1].items()}
        self.assertEqual(told.pop(self.own), {'hours_before': arr.TV_HOURS_BEFORE, 'name': True, 'one_row': True})
        self.assertTrue(told)
        self.assertEqual(set(told.values()), {None})
        for body in ({'name_games': True}, {'one_row': False}):
            self.assertIn("league's own category", self.ask(self.provider, body, 400)['error'])

    def test_each_is_its_own_switch_and_an_open_tv_is_told(self):
        before = self.tv()[0]['version']
        self.assertFalse(self.ask(self.own, {'name_games': False})['name_games'])
        got, cats = self.tv()
        self.assertNotEqual(got['version'], before)
        self.assertEqual(cats[self.own]['games'], {'hours_before': 2, 'name': False, 'one_row': True})
        self.assertEqual(cats[self.own]['sort'], 'event_start', 'the other settings stay as they were')
        self.ask(self.own, {'hours': 5})
        self.assertEqual(self.tv()[1][self.own]['games']['hours_before'], 5)
        self.assertFalse(self.ask(self.own, {'one_row': False})['one_row'])
        self.assertIsNone(self.tv()[1][self.own]['games'])
        self.assertTrue(self.ask(self.own, {'name_games': True})['name_games'])

    def test_what_it_refuses(self):
        for body in ({'name_games': 1}, {'one_row': 'yes'}, {}):
            self.ask(self.own, body, 400)
        self.ask(self.own, {'one_row': False, 'login': self.login.id}, 409)

    def test_the_game_comes_with_its_short_name_and_the_same_id_on_each_channel(self):
        db.session.add_all([SportsTeam(tsdb_id=1, full_name='Mill Bears', city='Mill'),
                            SportsTeam(tsdb_id=2, full_name='Port Gulls', city='Port'),
                            SportsFollow(league_id=self.league.id, team_tsdb_id=1),
                            SportsFeedChannel(league_id=self.league.id, team_tsdb_id=1, number=0, enabled=True)])
        db.session.commit()
        arr.reconcile()
        self.game(self.now + timedelta(hours=1))
        event = SportsEvent.query.one()
        event.home_name, event.away_name = 'Mill Bears', 'Port Gulls'
        db.session.commit()
        feed.forget_answers()
        events = self.tv()[0]['events'].values()
        games = [e['game'] for one in events for e in one['events'] if e['game']]
        self.assertEqual(games, [{'id': event.id, 'name': 'Port Gulls at Mill Bears', 'league': 'Pretend League',
                                  'short': 'Gulls at Bears'}] * 2)

    def test_a_game_just_over_is_told_with_its_game_though_nothing_sorts_or_hides(self):
        self.game(self.now - sports_feed.MATCHUP_LENGTH - timedelta(minutes=20))
        self.ask(self.own, {'sort': False})
        overs = [one['over'] for one in self.tv()[0]['events'].values() if one.get('over')]
        self.assertEqual([over['game']['id'] for over in overs], [SportsEvent.query.one().id])

    def test_migration_216_adds_both_on_and_picks_up_a_run_that_stopped(self):
        from app.migrations import _m216_tv_names_games
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        cur = conn.cursor()
        cur.execute('CREATE TABLE output_categories (id INTEGER PRIMARY KEY, tv_name_games BOOLEAN NOT NULL DEFAULT 1)')
        cur.execute('INSERT INTO output_categories (id, tv_name_games) VALUES (1, 0)')
        for _ in range(2):
            _m216_tv_names_games(conn, cur)
            self.assertEqual(cur.execute('SELECT tv_name_games, tv_one_row FROM output_categories').fetchall(), [(0, 1)])

    def test_hello_says_so(self):
        self.assertIn('game_rows', self.api('/hello').get_json()['capabilities'])


if __name__ == '__main__':
    unittest.main()
