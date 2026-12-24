"""Keeping a channel off games, with why (app/channel_avoids.py, dev/changelog/1889): Remove on a
game's listings and Move on Watching now keep an answer (a game, a league, a sport or every game;
every copy of the stream or one row), the matcher applies it to every listing it covers, its Undo
takes back only what it marked, and it goes with its channel, its game and its league. Made-up
leagues and teams; throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_channel_avoids
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.seed import stream_of as _pc_of
from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_epg_entry  # noqa: E402
from tests.support.seed import one_stream  # noqa: E402

from app import channel_avoids, db, sports_data, sports_match  # noqa: E402
from app.database import (  # noqa: E402
    CHANNEL_AVOID_CHANGED, CHANNEL_HEALTH_OVERRIDE_CHANGED, Channel, ChannelAvoid, ChannelEvent, EPGEntry, SportsEvent,
    SportsFollow, SportsLeague, SportsMatch, SportsState, SportsTeam,
)
from app.program_titles import title_key  # noqa: E402

TITLE = 'PFL Football'
SUB = 'Harborview Gulls at Ironvale Bears'


def now_utc():
    return datetime.utcnow().replace(second=0, microsecond=0)


class Rig:
    """Two followed leagues of one sport and one of another, a game in each, and channels on two
    accounts, some of them copies of one provider stream."""

    def __init__(self):
        self.now = now_utc()
        self.start = self.now + timedelta(hours=3)
        self.pfl = self.league(9001, 'Pretend Football League', 'Pretend Ball', 'PFL')
        self.afl = self.league(9002, 'Another Football League', 'Pretend Ball', 'AFL')
        self.phl = self.league(9003, 'Pretend Hockey League', 'Pretend Ice', 'PHL')
        self.game = self.event(7001, self.pfl)
        self.other_game = self.event(7002, self.pfl, start=self.start + timedelta(days=1))
        self.afl_game = self.event(7003, self.afl)
        self.phl_game = self.event(7004, self.phl)
        self.acc1 = make_account(name='Account One')
        self.acc2 = make_account(name='Account Two')
        self.n = 0
        db.session.commit()

    def league(self, tsdb_id, name, sport, term):
        lg = SportsLeague(tsdb_id=tsdb_id, name=name, sport=sport, current_season='2099',
                          match_terms=json.dumps([term]), trust_sample=12, trust_agreed=12)
        db.session.add(lg)
        db.session.flush()
        db.session.add(SportsFollow(league_id=lg.id, team_tsdb_id=0, rule_id=0))
        return lg

    def event(self, tsdb_id, league, start=None):
        start = start or self.start
        ev = SportsEvent(tsdb_id=tsdb_id, league_id=league.id, name='Harborview Gulls vs Ironvale Bears',
                         home_team_id=1, away_team_id=2, home_name='Ironvale Bears', away_name='Harborview Gulls',
                         start_at=start, local_date=start.date())
        db.session.add(ev)
        db.session.flush()
        return ev

    def channel(self, name=None, account=None, cluster=None, **kw):
        self.n += 1
        ch = make_channel(account or self.acc1, name=name or f'Local {self.n}', **kw)
        if cluster is not None:
            one_stream(ch, cluster=cluster)
        db.session.flush()
        return ch

    def stream(self, name='TSN 2'):
        """One provider stream on both accounts: two rows in one cluster."""
        a = self.channel(name, self.acc1)
        b = self.channel(name, self.acc2)
        one_stream(a, b)
        db.session.flush()
        return a, b

    def listing(self, ch, event=None, start=None, airing='first', strength='strong', rejected_at=None):
        """A guide listing and the match the matcher would have stored for it. Both are the
        provider channel's, so a second row of the same stream gets the one there is."""
        event = event or self.game
        start = start or event.start_at
        have = SportsMatch.query.filter_by(event_id=event.id, provider_channel_id=_pc_of(ch), kind='guide',
                                           program_start_time=start).first()
        if have is not None:
            return have
        make_epg_entry(ch, title=TITLE, sub_title=SUB, start_time=start, duration_minutes=180)
        m = SportsMatch(event_id=event.id, provider_channel_id=_pc_of(ch), kind='guide', program_start_time=start,
                        program_stop_time=start + timedelta(hours=3), title_key=title_key(TITLE),
                        episode_key=title_key(SUB), program_title=TITLE, program_sub_title=SUB,
                        strength=strength, airing=airing, reason='Matched on the league named in the listing.',
                        rejected_at=rejected_at)
        db.session.add(m)
        db.session.flush()
        return m


class Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        self.client = self.t.client
        self.rig = Rig()

    def keep(self, ids, scope, reach=channel_avoids.REACH_STREAM, reason=channel_avoids.REASON_LANGUAGE,
             note='', event=None):
        event = event or self.rig.game
        lg = db.session.get(SportsLeague, event.league_id)
        rows = channel_avoids.keep(ids, scope, reach, reason, note, channel_avoids.SOURCE_REMOVE,
                                   event_id=event.id, league_id=event.league_id, sport=lg.sport)
        db.session.commit()
        return rows

    def rejected(self, m):
        db.session.expire_all()
        got = db.session.get(SportsMatch, m.id)
        return got.rejected_at is not None, got.avoid_id


class KeepTests(Case):
    def test_a_game_answer_on_a_stream_rejects_this_games_listings_on_every_copy_only(self):
        a, b = self.rig.stream()
        ma, mb = self.rig.listing(a), self.rig.listing(b)
        other = self.rig.listing(a, event=self.rig.other_game)
        (ans,) = self.keep([a.id], channel_avoids.AVOID_GAME)
        self.assertEqual(self.rejected(ma), (True, ans.id))
        self.assertEqual(self.rejected(mb), (True, ans.id))
        self.assertEqual(self.rejected(other), (False, None))

    def carrying(self, event=None):
        from app import sports_match
        event = event or self.rig.game
        return sports_match.carrying_channel_ids(event.id, event.start_at)

    def test_one_reach_covers_only_its_row(self):
        """dev/docs/BUGS.md 2026-12-15 @ 07:48:13 PM: a one-copy answer on a row that was not the
        stream's lead kept nothing off the game, and one on the lead took every account's row."""
        a, b = self.rig.stream()
        m = self.rig.listing(a)
        self.assertEqual(self.carrying(), {a.id, b.id})
        for row, other in ((a, b), (b, a)):
            (ans,) = self.keep([row.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
            self.assertEqual(self.rejected(m), (False, None), 'the stream still has a row to take the game from')
            self.assertEqual(self.carrying(), {other.id})
            channel_avoids.undo(ans.id)
            db.session.commit()
            self.assertEqual(self.carrying(), {a.id, b.id})

    def test_one_reach_on_every_row_rejects_the_match(self):
        a, b = self.rig.stream()
        m = self.rig.listing(a)
        (first,) = self.keep([a.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.assertEqual(self.rejected(m), (False, None))
        self.keep([b.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.assertEqual(self.rejected(m), (True, first.id), 'no row of the stream is left for the game')
        self.assertEqual(self.carrying(), set())

    def test_undoing_one_of_two_one_copy_answers_puts_its_row_back(self):
        """Together they reject the match under the older answer's id; with either undone the
        match counts again and only the other row stays out."""
        for undone in (0, 1):
            with self.subTest(undone=undone):
                a, b = self.rig.stream(f'TSN {undone}')
                event = self.rig.other_game if undone else self.rig.game
                m = self.rig.listing(a, event=event)
                answers = [self.keep([row.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE,
                                     event=event)[0] for row in (a, b)]
                self.assertEqual(self.rejected(m), (True, answers[0].id))
                channel_avoids.undo(answers[undone].id)
                db.session.commit()
                self.assertEqual(self.rejected(m), (False, None))
                self.assertEqual(self.carrying(event), {(a, b)[undone].id})

    def test_a_one_copy_league_or_sport_answer_keeps_its_row_off_those_games_only(self):
        """A league or sport answer read the league of an arbitrary game: its subquery was not
        tied to the match being asked about."""
        r = self.rig
        a, b = r.stream()
        for event in (r.game, r.other_game, r.afl_game, r.phl_game):
            r.listing(a, event=event)
        both = {a.id, b.id}
        (league,) = self.keep([b.id], channel_avoids.AVOID_LEAGUE, reach=channel_avoids.REACH_ONE)
        self.assertEqual([self.carrying(e) for e in (r.game, r.other_game, r.afl_game, r.phl_game)],
                         [{a.id}, {a.id}, both, both])
        channel_avoids.undo(league.id)
        db.session.commit()
        self.keep([b.id], channel_avoids.AVOID_SPORT, reach=channel_avoids.REACH_ONE)
        self.assertEqual([self.carrying(e) for e in (r.game, r.other_game, r.afl_game, r.phl_game)],
                         [{a.id}, {a.id}, {a.id}, both])

    def test_one_reach_on_a_stream_of_one_row_rejects_the_match(self):
        ch = self.rig.channel()
        m = self.rig.listing(ch)
        (ans,) = self.keep([ch.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.assertEqual(self.rejected(m), (True, ans.id))

    def test_league_sport_and_all_each_reach_their_games(self):
        r = self.rig
        ch = r.channel()
        games = {'pfl': r.listing(ch), 'pfl2': r.listing(ch, event=r.other_game),
                 'afl': r.listing(ch, event=r.afl_game), 'phl': r.listing(ch, event=r.phl_game)}

        def marked():
            db.session.expire_all()
            return {k for k, m in games.items() if db.session.get(SportsMatch, m.id).rejected_at is not None}

        (league,) = self.keep([ch.id], channel_avoids.AVOID_LEAGUE)
        self.assertEqual(marked(), {'pfl', 'pfl2'})
        channel_avoids.undo(league.id)
        db.session.commit()
        (sport,) = self.keep([ch.id], channel_avoids.AVOID_SPORT)
        self.assertEqual(marked(), {'pfl', 'pfl2', 'afl'})
        channel_avoids.undo(sport.id)
        db.session.commit()
        self.keep([ch.id], channel_avoids.AVOID_ALL)
        self.assertEqual(marked(), set(games))

    def test_a_listing_already_rejected_is_left_to_whoever_rejected_it(self):
        ch = self.rig.channel()
        old = self.rig.listing(ch, rejected_at=self.rig.now - timedelta(days=1))
        (ans,) = self.keep([ch.id], channel_avoids.AVOID_GAME)
        self.assertEqual(self.rejected(old), (True, None))
        channel_avoids.undo(ans.id)
        db.session.commit()
        self.assertEqual(self.rejected(old), (True, None))

    def test_undo_takes_back_only_its_own_listings(self):
        ch, other = self.rig.channel(), self.rig.channel()
        ma, mb = self.rig.listing(ch), self.rig.listing(other)
        (first,) = self.keep([ch.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        (second,) = self.keep([other.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        channel_avoids.undo(first.id)
        db.session.commit()
        self.assertEqual(self.rejected(ma), (False, None))
        self.assertEqual(self.rejected(mb), (True, second.id))
        self.assertIsNone(db.session.get(ChannelAvoid, first.id))
        events = [json.loads(e.extra_data)['action'] for e in ChannelEvent.query.filter_by(
            channel_id=ch.id, event_type=CHANNEL_AVOID_CHANGED).order_by(ChannelEvent.id)]
        self.assertEqual(events, ['set', 'undone'])

    def test_an_answer_that_cannot_be_kept_is_refused_with_nothing_written(self):
        ch = self.rig.channel()
        cases = [
            dict(reason='nope'),
            dict(reason=channel_avoids.REASON_OTHER, note='   '),
            dict(note='x' * (channel_avoids.NOTE_MAX + 1)),
        ]
        for kw in cases:
            with self.subTest(kw=kw):
                with self.assertRaises(channel_avoids.AvoidRefused):
                    channel_avoids.keep([ch.id], channel_avoids.AVOID_GAME, channel_avoids.REACH_STREAM,
                                        kw.get('reason', channel_avoids.REASON_LANGUAGE), kw.get('note', ''),
                                        channel_avoids.SOURCE_REMOVE, event_id=self.rig.game.id)
        with self.assertRaises(channel_avoids.AvoidRefused):
            channel_avoids.keep([ch.id], channel_avoids.AVOID_GAME, channel_avoids.REACH_STREAM,
                                channel_avoids.REASON_LANGUAGE, '', channel_avoids.SOURCE_REMOVE, event_id=99999)
        with self.assertRaises(channel_avoids.AvoidRefused):
            channel_avoids.keep([ch.id], channel_avoids.AVOID_SPORT, channel_avoids.REACH_STREAM,
                                channel_avoids.REASON_LANGUAGE, '', channel_avoids.SOURCE_REMOVE, sport=None)
        db.session.rollback()
        self.assertEqual(ChannelAvoid.query.count(), 0)


class MatcherTests(Case):
    """The matcher applies a standing answer to what it finds after the answer was given."""

    def setUp(self):
        super().setUp()
        for tid, full, nick in ((1, 'Harborview Gulls', 'Gulls'), (2, 'Ironvale Bears', 'Bears')):
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full, nick]),
                                      city=full[:-len(nick)].strip(), last_looked_up=self.rig.now))
        db.session.add(SportsState(id=1))
        db.session.commit()

    def run_match(self):
        sports_match.run(now=self.rig.now, pause=0)
        db.session.expire_all()

    def test_a_listing_found_after_a_league_answer_is_rejected_by_it(self):
        ch = self.rig.channel()
        (ans,) = self.keep([ch.id], channel_avoids.AVOID_LEAGUE)
        make_epg_entry(ch, title=TITLE, sub_title=SUB, start_time=self.rig.start, duration_minutes=180)
        db.session.commit()
        self.run_match()
        (m,) = SportsMatch.query.filter_by(event_id=self.rig.game.id, channel_id=ch.id).all()
        self.assertIsNotNone(m.rejected_at)
        self.assertEqual(m.avoid_id, ans.id)

    def test_a_copy_that_joins_the_stream_later_is_covered_at_the_next_run(self):
        a = self.rig.channel('TSN 2', self.rig.acc1)
        (ans,) = self.keep([a.id], channel_avoids.AVOID_GAME)
        late = self.rig.channel('TSN 2', self.rig.acc2)
        one_stream(a, late)
        make_epg_entry(late, title=TITLE, sub_title=SUB, start_time=self.rig.start, duration_minutes=180)
        db.session.commit()
        self.run_match()
        # One game on one stream is one match, kept on the stream's lead row whichever
        # account's copy the listing arrived with (dev/changelog/2039).
        (m,) = SportsMatch.query.filter_by(event_id=self.rig.game.id).all()
        self.assertIn(m.channel_id, (a.id, late.id))
        self.assertEqual((m.rejected_at is not None, m.avoid_id), (True, ans.id))

    def test_an_undone_answer_stays_undone_through_the_next_run(self):
        ch = self.rig.channel()
        make_epg_entry(ch, title=TITLE, sub_title=SUB, start_time=self.rig.start, duration_minutes=180)
        db.session.commit()
        self.run_match()
        (ans,) = self.keep([ch.id], channel_avoids.AVOID_GAME)
        channel_avoids.undo(ans.id)
        db.session.commit()
        self.run_match()
        (m,) = SportsMatch.query.filter_by(event_id=self.rig.game.id, channel_id=ch.id).all()
        self.assertIsNone(m.rejected_at)

    def test_a_kept_off_channel_takes_no_part_in_the_start_vote(self):
        """The judges read standing answers as rejections in the run that first finds a listing, so
        it does not vote on the game's start (sports_match._Rejected, handed to _judge_matchup by
        match_league)."""
        from unittest import mock
        kept, free = self.rig.channel('Kept off'), self.rig.channel('Free')
        for ch in (kept, free):
            make_epg_entry(ch, title=TITLE, sub_title=SUB, start_time=self.rig.start, duration_minutes=180)
        db.session.commit()
        self.keep([kept.id], channel_avoids.AVOID_LEAGUE)
        seen = []
        real = sports_match._judge_matchup

        def spy(event, lt, hits, trusted, now, clock, rejected=frozenset()):
            seen.append({h[0].channel_id: sports_match._anchor_key(event.id, h[0]) in rejected for h in hits})
            return real(event, lt, hits, trusted, now, clock, rejected)

        with mock.patch.object(sports_match, '_judge_matchup', side_effect=spy):
            self.run_match()
        votes = [s for s in seen if s]
        self.assertTrue(votes, 'the game was judged with its listings')
        self.assertEqual(votes[0], {kept.id: True, free.id: False})


class ReadersTests(Case):
    def test_record_skips_a_channel_kept_off_the_league(self):
        """One reader proving the chain: Record's pick (auto_rules.game_sources()) never takes a
        channel an answer keeps off the game's league."""
        good = self.rig.channel('Good')
        good.health_score = 90
        poor = self.rig.channel('Poor')
        poor.health_score = 10
        self.rig.listing(good)
        self.rig.listing(poor)
        db.session.commit()
        from tests.support.search import shown_on_id
        entry = {shown_on_id(e): e.id for e in EPGEntry.query.all()}
        before = self.client.get(f'/api/sports/events/{self.rig.game.id}/record').get_json()
        self.assertEqual(before.get('epg_id'), entry[good.id], before)
        self.keep([good.id], channel_avoids.AVOID_LEAGUE)
        db.session.expire_all()
        after = self.client.get(f'/api/sports/events/{self.rig.game.id}/record').get_json()
        self.assertEqual(after.get('epg_id'), entry[poor.id], after)


class KeepOptionsTests(unittest.TestCase):
    """The one list of answers for how far, which the website's dialogs and a TV's panel all draw
    (dev/changelog/2302)."""
    GAME = {'name': 'Gulls at Bears', 'one': 'race', 'league': 'PFL', 'league_one': 'game', 'sport': 'Pretend Ball',
            'leagues': ['PFL', 'PBL']}

    def codes(self, mode, game):
        return [k['code'] for k in channel_avoids.keep_options(mode, game)]

    def test_each_mode_offers_only_answers_it_can_keep(self):
        for mode in channel_avoids.MODES:
            source = {channel_avoids.MODE_MOVE: channel_avoids.SOURCE_TV,
                      channel_avoids.MODE_PAST: channel_avoids.SOURCE_HISTORY,
                      channel_avoids.MODE_REMOVE: channel_avoids.SOURCE_REMOVE}[mode]
            for game in (self.GAME, None):
                if mode == channel_avoids.MODE_REMOVE and game is None:
                    continue
                want = [k for k in channel_avoids.KEEPS
                        if (k != 'play' or mode == channel_avoids.MODE_MOVE)
                        and (game or k not in channel_avoids.AVOID_SCOPES)]
                with self.subTest(mode=mode, game=bool(game)):
                    self.assertEqual(self.codes(mode, game), want)
                    for code in want:
                        channel_avoids.check(code, 'one', channel_avoids.REASON_LANGUAGE, '', source, bool(game))

    def test_a_game_with_no_known_sport_offers_no_sport(self):
        self.assertNotIn('sport', self.codes(channel_avoids.MODE_MOVE, {**self.GAME, 'sport': '', 'leagues': []}))

    def test_the_words_fit_what_the_dialog_is_open_on(self):
        play = {k['code']: k for k in channel_avoids.keep_options(channel_avoids.MODE_MOVE, self.GAME)}
        remove = {k['code']: k for k in channel_avoids.keep_options(channel_avoids.MODE_REMOVE, self.GAME)}
        self.assertEqual((play['game']['label'], play['league']['label']), ('This race', 'Every PFL game'))
        self.assertEqual((play['last']['label'], remove['last']['label']),
                         ('Everything, unless nothing else works', 'Try it last everywhere'))
        self.assertEqual((play['hide']['label'], remove['hide']['label']),
                         ('Everything, and hide it', 'Hide it everywhere'))
        self.assertIn('It also stops counting for Gulls at Bears.', remove['last']['sub'])
        self.assertNotIn('stops counting', play['last']['sub'])
        self.assertIn('PFL and PBL', play['sport']['sub'])

    def test_every_source_says_where_it_was_given(self):
        said = [channel_avoids.set_from(s) for s in channel_avoids.SOURCES]
        self.assertEqual(len(set(said)), len(channel_avoids.SOURCES))
        self.assertIn('a move from a TV', said)


class ActTests(Case):
    def act(self, choice, ids, reach=channel_avoids.REACH_STREAM, source=channel_avoids.SOURCE_REMOVE,
            event='game', skip=()):
        ev = self.rig.game if event == 'game' else None
        done = channel_avoids.act(choice, ids, reach, channel_avoids.REASON_BROADCAST, 'loud ads', source,
                                  event=ev, skip=skip, where='a test')
        db.session.commit()
        db.session.expire_all()
        return done

    def test_try_it_last_from_remove_adjusts_every_copy_and_keeps_a_game_answer(self):
        a, b = self.rig.stream()
        m = self.rig.listing(a)
        done = self.act(channel_avoids.KEEP_LAST, [a.id])
        self.assertEqual(sorted(done.touched), sorted([a.id, b.id]))
        for cid in (a.id, b.id):
            self.assertEqual(db.session.get(Channel, cid).manual_health_adjustment, -100)
        ev = ChannelEvent.query.filter_by(channel_id=a.id, event_type=CHANNEL_HEALTH_OVERRIDE_CHANGED).one()
        extra = json.loads(ev.extra_data)
        self.assertEqual((extra['cause'], extra['reason'], extra['note']), ('avoid', 'broadcast', 'loud ads'))
        (ans,) = done.answers
        self.assertEqual(ans.scope, channel_avoids.AVOID_GAME)
        self.assertEqual(self.rejected(m), (True, ans.id))

    def test_try_it_last_from_a_move_skips_the_row_it_moved_to_and_keeps_no_answer(self):
        a, b = self.rig.stream()
        done = self.act(channel_avoids.KEEP_LAST, [a.id], source=channel_avoids.SOURCE_MOVE, event=None,
                        skip=(b.id,))
        self.assertEqual(done.touched, [a.id])
        self.assertEqual(db.session.get(Channel, b.id).manual_health_adjustment, 0)
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_hide_hides_the_chosen_copies_and_keeps_an_every_game_answer(self):
        a, b = self.rig.stream()
        done = self.act(channel_avoids.KEEP_HIDE, [a.id], reach=channel_avoids.REACH_ONE)
        self.assertTrue(db.session.get(Channel, a.id).hidden_override)
        self.assertIsNone(db.session.get(Channel, b.id).hidden_override)
        (ans,) = done.answers
        self.assertEqual((ans.scope, ans.reach), (channel_avoids.AVOID_ALL, channel_avoids.REACH_ONE))

    def test_a_hide_on_a_guide_row_is_deferred_and_said(self):
        ch = self.rig.channel('In the guide', in_guide=True)
        db.session.commit()
        done = self.act(channel_avoids.KEEP_HIDE, [ch.id], reach=channel_avoids.REACH_ONE)
        self.assertEqual(done.deferred, ['In the guide'])

    def test_just_this_play_writes_nothing(self):
        ch = self.rig.channel()
        done = self.act(channel_avoids.KEEP_PLAY, [ch.id], source=channel_avoids.SOURCE_MOVE, event=None)
        self.assertEqual((done.answers, done.touched), ([], []))
        self.assertEqual(ChannelEvent.query.filter_by(channel_id=ch.id).count(), 0)

    def test_a_game_scope_on_a_play_with_no_game_is_refused(self):
        with self.assertRaises(channel_avoids.AvoidRefused) as refused:
            channel_avoids.check(channel_avoids.AVOID_LEAGUE, channel_avoids.REACH_ONE,
                                 channel_avoids.REASON_LANGUAGE, '', channel_avoids.SOURCE_MOVE, False)
        self.assertEqual(refused.exception.status, 409)
        with self.assertRaises(channel_avoids.AvoidRefused):
            channel_avoids.check(channel_avoids.KEEP_PLAY, channel_avoids.REACH_ONE,
                                 channel_avoids.REASON_LANGUAGE, '', channel_avoids.SOURCE_REMOVE, True)


class RouteTests(Case):
    def test_remove_refuses_a_bad_body(self):
        url = f'/api/sports/events/{self.rig.game.id}/remove'
        ch = self.rig.channel()
        db.session.commit()
        good = {'channel_ids': [ch.id], 'keep': 'game', 'reach': 'stream', 'reason': 'language', 'note': ''}
        for bad, status in (({'channel_ids': 'x'}, 400), ({'channel_ids': []}, 400),
                            ({'reason': ''}, 400), ({'reason': 'other'}, 400), ({'keep': 'play'}, 400),
                            ({'keep': 'nope'}, 400), ({'reach': 'some'}, 400)):
            with self.subTest(bad=bad):
                r = self.client.post(url, json={**good, **bad})
                self.assertEqual(r.status_code, status, r.get_data(as_text=True))
        self.assertEqual(self.client.post('/api/sports/events/99999/remove', json=good).status_code, 404)
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_remove_then_the_listings_show_the_answer_and_undo_puts_it_back(self):
        a, b = self.rig.stream()
        self.rig.listing(a)
        self.rig.listing(b)
        legacy_ch = self.rig.channel('Old wrong')
        legacy = self.rig.listing(legacy_ch, rejected_at=self.rig.now - timedelta(hours=1))
        db.session.commit()
        r = self.client.post(f'/api/sports/events/{self.rig.game.id}/remove',
                             json={'channel_ids': [a.id, b.id], 'keep': 'sport', 'reach': 'stream',
                                   'reason': 'language', 'note': 'Polish commentary'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        (answer_id,) = r.get_json()['answer_ids']
        data = self.client.get(f'/api/sports/events/{self.rig.game.id}/listings').get_json()
        self.assertEqual(data['every'], 0)
        rows = {row['name']: row for row in data['removed']['rows']}
        self.assertEqual(set(rows), {'TSN 2', 'Old wrong'})
        ans = rows['TSN 2']['answer']
        self.assertEqual((ans['id'], ans['reason_label'], ans['note'], ans['scope_label'], ans['reach']),
                         (answer_id, 'Not in my language', 'Polish commentary', 'Every Pretend Ball game', 'stream'))
        self.assertEqual(len(rows['TSN 2']['copies']), 2)
        self.assertIsNone(rows['Old wrong']['answer'])
        self.assertEqual(rows['Old wrong']['match_ids'], [legacy.id])
        self.assertEqual(self.client.post(f'/api/channel-avoids/{answer_id}/undo').status_code, 200)
        self.assertEqual(self.client.post(f'/api/channel-avoids/{answer_id}/undo').status_code, 404)
        data = self.client.get(f'/api/sports/events/{self.rig.game.id}/listings').get_json()
        self.assertEqual(data['every'], 1)
        self.assertEqual([row['name'] for row in data['removed']['rows']], ['Old wrong'])

    def test_the_old_undo_never_takes_back_an_answers_listing(self):
        ch = self.rig.channel()
        m = self.rig.listing(ch)
        self.keep([ch.id], channel_avoids.AVOID_GAME)
        r = self.client.post(f'/api/sports/events/{self.rig.game.id}/wrong', json={'match_ids': [m.id], 'wrong': False})
        self.assertEqual(r.get_json()['changed'], 0)
        self.assertEqual(self.rejected(m)[0], True)

    def test_remove_options_name_every_copy_and_the_game(self):
        a, b = self.rig.stream()
        db.session.commit()
        r = self.client.get(f'/api/sports/events/{self.rig.game.id}/remove-options?channel_ids={a.id}')
        body = r.get_json()
        self.assertEqual(r.status_code, 200, body)
        (s,) = body['streams']
        self.assertEqual([cp['account']['name'] for cp in s['copies']], ['Account One', 'Account Two'])
        self.assertEqual(body['game']['league'], 'Pretend Football League')
        self.assertEqual(body['game']['leagues'], ['Another Football League', 'Pretend Football League'])
        self.assertIn('wrong_game', [x['code'] for x in body['reasons']])
        self.assertNotIn('wrong_show', [x['code'] for x in body['reasons']])
        self.assertEqual(self.client.get(f'/api/sports/events/{self.rig.game.id}/remove-options').status_code, 400)


class TeardownTests(Case):
    def test_a_deleted_channel_takes_its_one_row_answers_and_what_they_kept(self):
        from app import sports_match
        from app.routes.accounts import _delete_account_and_jobs
        a, b = self.rig.stream()
        m = self.rig.listing(b)
        (on_b,) = self.keep([b.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        (on_a,) = self.keep([a.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.assertEqual(self.rejected(m), (True, on_b.id))
        m_id = m.id
        deleted, _ = _delete_account_and_jobs(self.rig.acc2.id)
        self.assertTrue(deleted)
        db.session.expire_all()
        self.assertEqual([x.channel_id for x in ChannelAvoid.query.all()], [a.id])
        kept = db.session.get(SportsMatch, m_id)
        self.assertIsNotNone(kept, 'the match is the stream\'s, and the other account still carries it')
        self.assertEqual(kept.avoid_id, on_a.id,
                         'the one row left is kept off by its own answer, which now covers the whole stream')
        self.assertIsNotNone(kept.rejected_at)
        self.assertEqual(sports_match.carrying_channel_ids(self.rig.game.id, self.rig.game.start_at), set())

    def test_a_match_goes_with_the_last_row_of_its_stream(self):
        """dev/docs/BUGS.md 2026-12-15 @ 07:48:13 PM: deleting one account's row of a stream deleted
        the game's match while other accounts still carried the stream."""
        from app.routes.accounts import _delete_account_and_jobs
        a, b = self.rig.stream()
        m_id = self.rig.listing(a).id
        db.session.commit()
        self.assertTrue(_delete_account_and_jobs(self.rig.acc1.id)[0])
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(SportsMatch, m_id))
        self.assertTrue(_delete_account_and_jobs(self.rig.acc2.id)[0])
        db.session.expire_all()
        self.assertIsNone(db.session.get(SportsMatch, m_id))

    def test_an_every_copy_answer_moves_to_a_copy_that_stays_when_its_row_is_deleted(self):
        """A provider dropping the row an every-copy answer is stored on must not quietly put the
        stream back in every game it was kept off: the answer moves to a copy that stays."""
        from app.routes.accounts import _delete_account_and_jobs
        a, b = self.rig.stream()
        mb = self.rig.listing(b)
        (ans,) = self.keep([a.id], channel_avoids.AVOID_GAME)
        deleted, _ = _delete_account_and_jobs(self.rig.acc1.id)
        self.assertTrue(deleted)
        db.session.expire_all()
        moved = db.session.get(ChannelAvoid, ans.id)
        self.assertEqual(moved.channel_id, b.id)
        self.assertEqual(self.rejected(mb), (True, ans.id))
        ev = ChannelEvent.query.filter_by(channel_id=b.id, event_type=CHANNEL_AVOID_CHANGED).one()
        self.assertEqual(json.loads(ev.extra_data)['action'], 'moved')

    def test_an_every_copy_answer_never_moves_to_a_row_the_same_delete_takes(self):
        """Two rows of one stream on the deleted account, a delete chunk apart: the answer went
        to the other row, which the cascade then took, and stayed on an id the database issues
        again (dev/docs/BUGS.md 2026-12-06)."""
        from unittest import mock
        from app.routes import accounts as routes
        low = self.rig.channel('Twin low', self.rig.acc1)
        high = self.rig.channel('Twin high', self.rig.acc1)
        one_stream(low, high)
        db.session.commit()
        self.keep([high.id], channel_avoids.AVOID_GAME)
        with mock.patch.object(routes, '_DELETE_CHUNK_SIZE', 1):
            deleted, _ = routes._delete_account_and_jobs(self.rig.acc1.id)
        self.assertTrue(deleted)
        db.session.expire_all()
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_the_missing_channel_delete_takes_its_answers(self):
        ch = self.rig.channel()
        self.keep([ch.id], channel_avoids.AVOID_ALL)
        now = datetime.utcnow()
        ch.last_seen_at = now - timedelta(days=30)
        self.rig.acc1.last_sync_at = now - timedelta(days=1)
        db.session.commit()
        r = self.client.post('/channels/missing-delete', json={'account_id': self.rig.acc1.id})
        self.assertEqual(r.get_json().get('deleted_count'), 1, r.get_data(as_text=True))
        db.session.expire_all()
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_a_pruned_game_takes_its_game_answers_and_a_sport_answer_outlives_it(self):
        ch = self.rig.channel()
        self.keep([ch.id], channel_avoids.AVOID_GAME)
        self.keep([ch.id], channel_avoids.AVOID_SPORT)
        db.session.add(SportsState(id=1))
        db.session.commit()
        sports_data._prune({'history_keep_days': 1}, self.rig.start + timedelta(days=30))
        db.session.expire_all()
        self.assertEqual([a.scope for a in ChannelAvoid.query.all()], [channel_avoids.AVOID_SPORT])

    def test_a_deleted_league_takes_its_league_and_game_answers(self):
        ch = self.rig.channel()
        self.keep([ch.id], channel_avoids.AVOID_GAME)
        self.keep([ch.id], channel_avoids.AVOID_LEAGUE)
        self.keep([ch.id], channel_avoids.AVOID_ALL)
        self.assertTrue(sports_data.delete_league(self.rig.pfl.id))
        db.session.expire_all()
        self.assertEqual([a.scope for a in ChannelAvoid.query.all()], [channel_avoids.AVOID_ALL])

    def test_a_replacing_channel_takes_over_the_answers(self):
        old = self.rig.channel('Old')
        new = self.rig.channel('New')
        m_new = self.rig.listing(new)
        (ans,) = self.keep([old.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.assertEqual(channel_avoids.repoint(old.id, new.id), 1)
        db.session.commit()
        self.assertEqual(db.session.get(ChannelAvoid, ans.id).channel_id, new.id)
        self.assertEqual(self.rejected(m_new), (True, ans.id))


class ChannelPageTests(Case):
    def test_the_card_shows_an_answer_on_a_copy_dimmed_and_nothing_when_none_stands(self):
        a, b = self.rig.stream()
        db.session.commit()
        page = self.client.get(f'/channels/{a.id}').get_data(as_text=True)
        self.assertNotIn('id="cd-games"', page)
        self.keep([b.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE,
                  reason=channel_avoids.REASON_PICTURE, note='drops every minute')
        self.keep([a.id], channel_avoids.AVOID_LEAGUE)
        page = self.client.get(f'/channels/{a.id}').get_data(as_text=True)
        self.assertIn('id="cd-games"', page)
        self.assertIn('Every Pretend Football League game', page)
        self.assertIn('This channel, and its copies on Account Two', page)
        self.assertIn('Not this channel: only its copy on Account Two', page)
        self.assertIn('"drops every minute"', page)
        games = page[page.index('id="cd-games"'):page.index('</section>', page.index('id="cd-games"'))]
        self.assertEqual(games.count('<tr class="row-dim">'), 1)


class KeptOffListTests(Case):
    """The Sports page's Kept off tab (channel_avoids.standing_list(), take_back(),
    dev/changelog/2021): every answer the stop-using dialog keeps, and each -100 and hide it set
    that nobody has changed since, in one list, each with an Undo."""

    def act(self, choice, ids, reach=channel_avoids.REACH_STREAM, source=channel_avoids.SOURCE_MOVE, event=None,
            reason=channel_avoids.REASON_BROADCAST, note='loud ads'):
        done = channel_avoids.act(choice, ids, reach, reason, note, source, event=event, where='a test')
        db.session.commit()
        db.session.expire_all()
        return done

    def listed(self):
        with self.t.app.test_request_context():
            return channel_avoids.standing_list(None, False)

    def test_every_answer_and_dialog_setting_is_listed_newest_first(self):
        a, b = self.rig.stream('TSN 2')
        x, y = self.rig.stream('Fox 6')
        lone = self.rig.channel('WNYC')
        db.session.commit()
        older = channel_avoids.keep([a.id], channel_avoids.AVOID_LEAGUE, channel_avoids.REACH_STREAM,
                                    channel_avoids.REASON_LANGUAGE, 'Polish', channel_avoids.SOURCE_REMOVE,
                                    league_id=self.rig.pfl.id, now=self.rig.now - timedelta(days=2))
        db.session.commit()
        self.act(channel_avoids.KEEP_LAST, [lone.id])
        self.act(channel_avoids.KEEP_HIDE, [x.id])
        rows = self.listed()
        kinds = sorted((r['kind'], r['kept']) for r in rows)
        self.assertEqual(kinds, [('avoid', 'all'), ('avoid', 'league'), ('hide', 'hide'), ('last', 'last')])
        self.assertEqual(rows[-1]['avoid_id'], older[0].id, 'the oldest answer is last')
        league = next(r for r in rows if r['kept'] == 'league')
        self.assertEqual(league['kept_off'], 'Every Pretend Football League game')
        self.assertEqual(league['which'], 'This channel, and its copies on Account Two')
        self.assertEqual((league['reason_label'], league['note']), ('Not in my language', 'Polish'))
        self.assertIn("Pretend Football League", league['kept_off'])
        hidden = next(r for r in rows if r['kind'] == 'hide')
        self.assertEqual(sorted(hidden['channel_ids']), sorted([x.id, y.id]), 'one row for the stream')
        self.assertEqual(hidden['which'], 'This channel, and its copies on Account Two')
        self.assertIn('from a move from Watching now', hidden['set'])
        self.assertEqual(hidden['kept_off'], 'Hidden from search and the pickers', 'games are its answer row\'s')
        last = next(r for r in rows if r['kind'] == 'last')
        self.assertEqual((last['channel_ids'], last['channel']['name']), ([lone.id], 'WNYC'))

    def test_the_copies_cell_names_a_copys_account_no_listed_row_is_on(self):
        """dev/docs/BUGS.md 2026-12-14 08:16:23 AM: the Copies cell read "its copies on , Account
        Two" when no listed row was on the copy's account."""
        a, _b = self.rig.stream()
        db.session.commit()
        self.keep([a.id], channel_avoids.AVOID_LEAGUE)
        (row,) = self.listed()
        self.assertEqual(row['which'], 'This channel, and its copies on Account Two')

    def test_a_setting_changed_on_its_page_since_is_not_listed(self):
        from app.health_score import set_manual_adjustment
        ch = self.rig.channel('WNYC')
        db.session.commit()
        self.act(channel_avoids.KEEP_LAST, [ch.id])
        self.assertEqual([r['kind'] for r in self.listed()], ['last'])
        ch = db.session.get(Channel, ch.id)
        set_manual_adjustment(ch, -100, 'my own reason')
        db.session.commit()
        self.assertEqual(self.listed(), [], 'the latest -100 is a person\'s own, not the dialog\'s')

    def test_take_back_sets_a_try_last_back_to_zero_on_every_copy(self):
        a, b = self.rig.stream()
        db.session.commit()
        a, b = a.id, b.id
        self.act(channel_avoids.KEEP_LAST, [a])
        r = self.client.post('/api/channel-avoids/take-back', json={'kind': 'last', 'channel_ids': [a, b]})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertIn('back to 0 on 2 copies', r.get_json()['message'])
        db.session.remove()
        for cid in (a, b):
            self.assertEqual(db.session.get(Channel, cid).manual_health_adjustment, 0)
        self.assertEqual(self.listed(), [])

    def test_take_back_unhides_and_leaves_the_every_game_answer(self):
        ch = self.rig.channel('Fox 6')
        db.session.commit()
        cid = ch.id
        self.act(channel_avoids.KEEP_HIDE, [cid], reach=channel_avoids.REACH_ONE)
        r = self.client.post('/api/channel-avoids/take-back', json={'kind': 'hide', 'channel_ids': [cid]})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertIn('still keeps it off games', r.get_json()['message'], 'the hide alone was taken back')
        db.session.remove()
        got = db.session.get(Channel, cid)
        self.assertIsNone(got.hidden_override)
        self.assertFalse(got.hidden)
        self.assertEqual([(r['kind'], r['kept']) for r in self.listed()], [('avoid', 'all')])

    def test_take_back_refuses_a_setting_the_dialog_did_not_write(self):
        from app.health_score import set_manual_adjustment
        ch = self.rig.channel('By hand')
        set_manual_adjustment(ch, -100, 'my own reason')
        db.session.commit()
        cid = ch.id
        r = self.client.post('/api/channel-avoids/take-back', json={'kind': 'last', 'channel_ids': [cid]})
        self.assertEqual(r.status_code, 409)
        db.session.remove()
        self.assertEqual(db.session.get(Channel, cid).manual_health_adjustment, -100)
        for body in ({'kind': 'last', 'channel_ids': []}, {'kind': 'game', 'channel_ids': [cid]},
                     {'kind': 'last', 'channel_ids': ['x']}):
            self.assertEqual(self.client.post('/api/channel-avoids/take-back', json=body).status_code, 400, body)

    def test_the_sports_page_has_the_tab_and_the_channel_card_links_to_it(self):
        page = self.client.get('/sports?tab=kept').get_data(as_text=True)
        self.assertIn('data-tab="kept"', page)
        self.assertIn('No channel is kept off', page)
        a, b = self.rig.stream()
        db.session.commit()
        self.keep([a.id], channel_avoids.AVOID_LEAGUE, note='Polish commentary')
        self.act(channel_avoids.KEEP_LAST, [b.id], reach=channel_avoids.REACH_ONE)
        page = self.client.get('/sports?tab=kept').get_data(as_text=True)
        self.assertIn('Kept off <span class="count">2</span>', page)
        self.assertEqual(page.count('data-act="kept-undo"'), 2)
        self.assertIn('data-kind="last"', page)
        self.assertIn('"Polish commentary"', page)
        self.assertIn('id="kept-fmenu"', page)
        self.assertIn('<div class="table-scroll">\n    <table class="tbl pcard" id="kept-table">', page)
        card = self.client.get(f'/channels/{a.id}').get_data(as_text=True)
        self.assertIn('/sports?tab=kept', card)


if __name__ == '__main__':
    unittest.main()
