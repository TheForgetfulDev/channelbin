"""The games of an Up next channel in ChannelBin TV's guide (app/player_games.py, GET /coming,
GET /watch-game and Record's `game`, dev/changelog/2375): the list a TV is told, which of its own
channels watching a game plays, and recording one."""
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

import app.output_feed as feed
from app import db, player_api, player_games, player_recordings, sports_feed, sports_up_next as un
from app.database import (REC_STATUS_SCHEDULED, OutputFeedLogin, Recording, SportsEvent, SportsFollow, SportsLeague,
                          SportsTeam)
from tests.support.player_api import PlayerCase
from tests.support.seed import make_channel, make_guide_match

BEARS, GULLS, HAWKS, CITY = 101, 102, 103, 104


class _Case(PlayerCase):
    def setUp(self):
        super().setUp()
        self.now = datetime.utcnow().replace(second=0, microsecond=0)
        self.league = self.a_league(4380, 'NHL')
        for team, name, city in ((BEARS, 'Ironvale Bears', 'Ironvale'), (GULLS, 'Harborview Gulls', 'Harborview'),
                                 (HAWKS, 'Hawks', None), (CITY, 'Ironvale', 'Ironvale')):
            db.session.add(SportsTeam(tsdb_id=team, full_name=name, names=json.dumps([name]), city=city))
        db.session.commit()
        self.number = un.set_up_next(self.league.id, True)
        self.fid = feed.feed_id_for_up_next(self.number)
        self.login_row(can_record=True)
        armed = mock.patch('app.record_plan.schedule_recording')
        armed.start()
        self.addCleanup(armed.stop)

    def a_league(self, tsdb_id, name):
        league = SportsLeague(tsdb_id=tsdb_id, name=name, sport='Ice Hockey', match_terms='[]')
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        db.session.commit()
        return league

    def login_row(self, **fields):
        row = db.session.get(OutputFeedLogin, self.login.id)
        for name, value in fields.items():
            setattr(row, name, value)
        db.session.commit()
        feed.forget_answers()

    def game(self, hours, home=BEARS, away=GULLS, league=None):
        self.n = getattr(self, 'n', 7000) + 1
        names = {t.tsdb_id: t.full_name for t in SportsTeam.query.all()}
        start = self.now + timedelta(hours=hours)
        event = SportsEvent(tsdb_id=self.n, league_id=(league or self.league).id, home_team_id=home, away_team_id=away,
                            name=f'{names[away]} vs {names[home]}', home_name=names[home], away_name=names[away],
                            start_at=start, local_date=start.date())
        db.session.add(event)
        db.session.commit()
        feed.forget_answers()
        return event

    def listed(self, event, channel, **kw):
        found = make_guide_match(event, channel, **kw)
        db.session.commit()
        feed.forget_answers()
        return found

    def coming(self, fid=None, token=None):
        return self.api('/coming', token=token).get_json()['channels'][str(fid or self.fid)]

    def watch(self, event, fid=None, token=None):
        return self.api(f'/watch-game?feed_id={fid or self.fid}&game={event.id}', token=token)


class ComingTests(_Case):
    def test_the_games_come_in_order_with_what_the_picture_says_of_each(self):
        later, first = self.game(30, home=GULLS, away=HAWKS), self.game(3)
        self.listed(first, self.alpha)
        got = self.coming()
        self.assertEqual([g['id'] for g in got], [first.id, later.id])
        self.assertEqual(got[0]['name'], 'Harborview Gulls at Ironvale Bears')
        self.assertEqual(got[0]['short'], 'Gulls at Bears')
        self.assertEqual((got[0]['league'], got[0]['where']), ('', 'On Alpha'))
        self.assertEqual(got[0]['start'], first.start_at.strftime('%Y-%m-%dT%H:%M:%SZ'))
        self.assertEqual(got[1]['where'], un.NOT_IN_GUIDE)
        self.assertEqual(got[1]['short'], 'Hawks at Gulls', 'a team with no city known keeps its name')
        self.assertIn('coming', self.api('/hello').get_json()['capabilities'])

    def test_a_team_that_is_only_its_city_keeps_its_name(self):
        self.game(3, home=CITY)
        self.assertEqual(self.coming()[0]['short'], 'Gulls at Ironvale')

    def test_a_leagues_row_has_its_whole_week_and_its_picture_only_what_fits(self):
        for hours in range(1, 21):
            self.game(hours * 5)
        self.assertEqual(len(self.coming()), 20)
        ch, = un.channels(number=self.number)
        drawn = un.rotations([ch], datetime.utcnow(), {})[self.number].pages
        self.assertEqual(sum(1 + len(p.later) for p in drawn), 12)

    def test_one_that_is_over_is_gone_and_one_that_is_on_is_there(self):
        self.game(-9)
        on = self.game(-1)
        self.assertEqual([g['id'] for g in self.coming()], [on.id])

    def test_the_one_for_everything_names_each_games_league(self):
        other = self.a_league(4381, 'AHL')
        self.game(3), self.game(4, league=other)
        everything = feed.feed_id_for_up_next(un.set_up_next(un.EVERYTHING, True))
        feed.forget_answers()
        self.assertEqual([g['league'] for g in self.coming(everything)], ['NHL', 'AHL'])

    def test_the_guide_of_an_up_next_channel_is_cut_to_the_hours_asked_for(self):
        """ChannelBin's own channels are worked out once for the whole guide and cut per ask
        (dev/changelog/2478)."""
        self.game(3)
        ask = {}
        for hours in (6, 12):
            ask[hours] = self.api(f'/guide?feeds={self.fid}&from={player_api.utc_text(self.now)}'
                                  f'&to={player_api.utc_text(self.now + timedelta(hours=hours))}'
                                  ).get_json()['programs'][str(self.fid)]
        every = [player_api.program_view(p) for p in feed.guide_programs(
            [r for r in feed.catalog() if r.feed_id == self.fid])]
        for hours, got in ask.items():
            end = player_api.utc_text(self.now + timedelta(hours=hours))
            self.assertTrue(got)
            self.assertEqual([p['start'] for p in got][1:], [p['start'] for p in every if p['start'] < end][1:], hours)
        self.assertLess(len(ask[6]), len(ask[12]))

    def test_only_the_up_next_channels_this_login_has(self):
        self.game(3)
        self.login_row(lineup=json.dumps([feed.feed_id_of(self.alpha)]))
        self.assertEqual(self.api('/coming').get_json(), {'channels': {}})

    def test_no_games_is_an_empty_list_and_other_players_keep_their_blocks(self):
        self.assertEqual(self.coming(), [])
        guide = self.api(f'/guide?feeds={self.fid}&from={self.now:%Y-%m-%dT%H:%M:%SZ}'
                         f'&to={self.now + timedelta(hours=6):%Y-%m-%dT%H:%M:%SZ}').get_json()
        self.assertEqual({p['title'] for p in guide['programs'][str(self.fid)]}, {'NHL up next'})

    def test_as_many_queries_for_forty_games_as_for_two(self):
        from sqlalchemy import event as sa_event
        chans = un.channels()

        def count():
            seen = []
            listen = lambda *a: seen.append(a[2])     # noqa: E731
            db.session.expire_all()
            sa_event.listen(db.engine, 'before_cursor_execute', listen)
            try:
                un.coming(chans, datetime.utcnow(), {})
            finally:
                sa_event.remove(db.engine, 'before_cursor_execute', listen)
            return len(seen)

        for hours in (1, 2):
            self.listed(self.game(hours), self.alpha)
        few = count()
        for n in range(38):
            self.listed(self.game(3 + n * 3), make_channel(self.account, name=f'Slot {n}'))
        self.assertEqual(count(), few)


class WatchTests(_Case):
    def test_the_sports_channel_that_is_on_the_game_is_the_one_to_play(self):
        event = self.game(-1)
        self.listed(event, self.alpha)
        self.assertTrue(sports_feed.set_team_channel(self.league.id, BEARS, True))
        feed.forget_answers()
        got = self.watch(event).get_json()
        self.assertEqual(feed.decode_feed_id(got['channel']['feed_id'])[0], feed.KIND_SPORTS)
        self.assertEqual(got['why_not'], '')

    def test_a_sports_channel_on_another_game_is_passed_over(self):
        """Two games of one team at once: its channel is on one, so the other plays from its own."""
        first, second = self.game(-2), self.game(-1, home=HAWKS, away=BEARS)
        self.listed(first, self.alpha, hours=5)
        self.listed(second, self.beta)
        self.assertTrue(sports_feed.set_team_channel(self.league.id, BEARS, True))
        feed.forget_answers()
        sports = {e.id for e in (first, second)
                  if feed.decode_feed_id(self.watch(e).get_json()['channel']['feed_id'])[0] == feed.KIND_SPORTS}
        self.assertEqual(len(sports), 1)
        other, own = (second, self.beta) if first.id in sports else (first, self.alpha)
        self.assertEqual(self.watch(other).get_json()['channel']['feed_id'], feed.feed_id_of(own))

    def test_with_no_sports_channel_it_is_the_first_of_this_logins_channels_in_channelbins_order(self):
        event = self.game(-1)
        for ch, score in ((self.loose, 99), (self.beta, 90), (self.alpha, 60)):
            ch.health_score = score
            self.listed(event, ch)
        got = self.watch(event).get_json()
        # The healthiest is not in the guide, so no TV has it.
        self.assertEqual(got['channel'], {'feed_id': feed.feed_id_of(self.beta), 'name': 'Beta'})
        self.login_row(lineup_except=json.dumps([feed.feed_id_of(self.beta)]))
        self.assertEqual(self.watch(event).get_json()['channel']['name'], 'Alpha')

    def test_a_merged_channel_is_played_as_its_own_row(self):
        event = self.game(-1)
        self.listed(event, self.member)
        got = self.watch(event).get_json()
        self.assertEqual(got['channel'], {'feed_id': feed.feed_id_for_group(self.group.id), 'name': 'Game feeds'})

    def test_a_merged_channel_that_would_start_on_something_else_is_not_offered(self):
        event = self.game(-1)
        self.listed(event, self.member)
        play = feed.resolve_play(feed.feed_id_for_group(self.group.id))
        self.assertEqual(play.member.id, self.member.id)
        play.member = self.alpha
        real = player_games.output_feed.sports_member_now

        def with_others(sources, *args, **kwargs):
            member, why, showing = real(sources, *args, **kwargs)
            showing.other_members = 1
            showing.members = showing.members or frozenset({self.member.id})
            return member, why, showing

        with mock.patch.object(feed, 'sports_member_now', with_others):
            self.assertEqual(self.watch(event).get_json()['channel']['name'], 'Game feeds')
            with mock.patch.object(feed, 'resolve_play', return_value=play):
                self.assertEqual(self.watch(event).get_json(), {'channel': None, 'why_not': player_games.NOT_HERE})

    def test_a_channel_of_a_merged_channel_this_login_lacks_is_played_by_itself(self):
        event = self.game(-1)
        self.member.in_guide = True
        self.listed(event, self.member)
        self.login_row(lineup_except=json.dumps([feed.feed_id_for_group(self.group.id)]))
        self.assertEqual(self.watch(event).get_json()['channel']['feed_id'], feed.feed_id_of(self.member))

    def test_a_game_running_past_its_listing_is_still_watched(self):
        event = self.game(-4)
        self.listed(event, self.alpha)
        event.espn_on_until, event.espn_on_seen_at = self.now + timedelta(minutes=25), self.now - timedelta(minutes=5)
        db.session.commit()
        feed.forget_answers()
        self.assertEqual([g['id'] for g in self.coming()], [event.id])
        self.assertEqual(self.watch(event).get_json()['channel']['name'], 'Alpha')

    def test_a_game_its_guide_lists_late_is_watched_once_it_is_on(self):
        event = self.game(-0.5)
        event.guide_start = self.now + timedelta(hours=1.5)
        self.listed(event, self.alpha, start=event.guide_start)
        self.assertLess(self.coming()[0]['start'], f'{self.now:%Y-%m-%dT%H:%M:%SZ}')
        self.assertEqual(self.watch(event).get_json()['channel']['name'], 'Alpha')

    def test_a_game_none_of_its_channels_has_says_so(self):
        event = self.game(-1)
        self.listed(event, self.loose)
        self.assertEqual(self.watch(event).get_json(), {'channel': None, 'why_not': player_games.NOT_HERE})

    def test_a_later_airing_is_not_the_game(self):
        event = self.game(-1)
        self.listed(event, self.alpha, start=self.now + timedelta(hours=3))
        self.assertIsNone(self.watch(event).get_json()['channel'])

    def test_a_replay_on_now_is_not_the_game(self):
        event = self.game(-1)
        self.listed(event, self.alpha, airing='replay')
        self.assertIsNone(self.watch(event).get_json()['channel'])

    def test_a_game_that_has_not_started_is_not_watched(self):
        event = self.game(2)
        self.listed(event, self.alpha)
        self.assertEqual(self.watch(event).get_json(), {'channel': None, 'why_not': player_games.NOT_ON_YET})

    def test_only_a_game_that_channel_shows_and_only_ids(self):
        elsewhere = self.game(-1, league=self.a_league(4381, 'AHL'))
        self.assertEqual(self.watch(elsewhere).status_code, 404)
        self.assertEqual(self.watch(self.game(-1), fid=feed.feed_id_of(self.alpha)).status_code, 404)
        for query in ('', f'?feed_id={self.fid}', '?game=1', f'?feed_id={self.fid}&game=x'):
            self.assertEqual(self.api(f'/watch-game{query}').status_code, 400, query)


class RecordAGameTests(_Case):
    def options(self, event, fid=None):
        return self.api(f'/record-options?feed_id={fid or self.fid}&game={event.id}')

    def test_a_coming_game_is_offered_and_recorded_from_its_row(self):
        event = self.game(5)
        self.listed(event, self.alpha)
        option, = self.options(event).get_json()['options']
        self.assertEqual((option['what'], option['id'], option['refused']), ('game', f'g:{event.id}', ''))
        self.assertIn('on Alpha', option['line'])
        made = self.send('/record', {'id': option['id'], 'feed_id': self.fid})
        self.assertEqual(made.status_code, 200, made.get_json())
        rec = db.session.get(Recording, made.get_json()['recording']['id'])
        self.assertEqual((rec.status, rec.channel_id, rec.made_by_login_id),
                         (REC_STATUS_SCHEDULED, self.alpha.id, self.login.id))
        again = self.options(event).get_json()
        self.assertEqual((again['options'], again['held']['recording']), ([], rec.id))
        self.assertIn('Already scheduled', again['held']['line'])
        # Nothing is made twice by an app that asks anyway.
        self.assertEqual(self.send('/record', {'id': option['id'], 'feed_id': self.fid}).status_code, 409)
        self.assertEqual(Recording.query.count(), 1)

    def test_a_game_no_guide_lists_says_why(self):
        got = self.options(self.game(5))
        self.assertEqual(got.status_code, 409)
        self.assertTrue(got.get_json()['error'])

    def test_a_game_the_channel_does_not_show_is_refused_on_both_routes(self):
        elsewhere = self.game(5, league=self.a_league(4381, 'AHL'))
        self.listed(elsewhere, self.alpha)
        self.assertEqual(self.options(elsewhere).status_code, 404)
        self.assertEqual(self.send('/record', {'id': f'g:{elsewhere.id}', 'feed_id': self.fid}).status_code, 404)
        self.assertEqual(self.options(self.game(5), fid=feed.feed_id_of(self.alpha)).status_code, 400)
        self.assertEqual(self.api(f'/record-options?feed_id={self.fid}&game=x').status_code, 400)
        self.assertEqual(Recording.query.count(), 0)

    def test_the_logins_switch_is_asked_first(self):
        event = self.game(5)
        self.listed(event, self.alpha)
        self.login_row(can_record=False)
        self.assertEqual(self.options(event).status_code, 403)
        self.assertEqual(self.send('/record', {'id': f'g:{event.id}', 'feed_id': self.fid}).status_code, 403)

    def test_the_channel_itself_still_has_nothing_to_record(self):
        self.game(-1)
        got = self.api(f'/record-options?feed_id={self.fid}')
        self.assertEqual((got.status_code, got.get_json()['error']), (409, player_recordings.NOTHING_TO_RECORD))


if __name__ == '__main__':
    unittest.main()
