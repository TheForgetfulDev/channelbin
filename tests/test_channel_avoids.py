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

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_epg_entry  # noqa: E402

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
            ch.duplicate_cluster_id = cluster
        db.session.flush()
        return ch

    def stream(self, name='TSN 2'):
        """One provider stream on both accounts: two rows in one cluster."""
        a = self.channel(name, self.acc1)
        b = self.channel(name, self.acc2)
        a.duplicate_cluster_id = b.duplicate_cluster_id = a.id
        db.session.flush()
        return a, b

    def listing(self, ch, event=None, start=None, airing='first', strength='strong', rejected_at=None):
        """A guide listing and the match the matcher would have stored for it."""
        event = event or self.game
        start = start or event.start_at
        make_epg_entry(ch, title=TITLE, sub_title=SUB, start_time=start, duration_minutes=180)
        m = SportsMatch(event_id=event.id, channel_id=ch.id, kind='guide', program_start_time=start,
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

    def test_one_reach_covers_only_its_row(self):
        a, b = self.rig.stream()
        ma, mb = self.rig.listing(a), self.rig.listing(b)
        (ans,) = self.keep([a.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.assertEqual(self.rejected(ma), (True, ans.id))
        self.assertEqual(self.rejected(mb), (False, None))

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
        a, b = self.rig.stream()
        ma = self.rig.listing(a)
        mb = self.rig.listing(b)
        (first,) = self.keep([a.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        (second,) = self.keep([b.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        channel_avoids.undo(first.id)
        db.session.commit()
        self.assertEqual(self.rejected(ma), (False, None))
        self.assertEqual(self.rejected(mb), (True, second.id))
        self.assertIsNone(db.session.get(ChannelAvoid, first.id))
        events = [json.loads(e.extra_data)['action'] for e in ChannelEvent.query.filter_by(
            channel_id=a.id, event_type=CHANNEL_AVOID_CHANGED).order_by(ChannelEvent.id)]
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
        a.duplicate_cluster_id = late.duplicate_cluster_id = a.id
        make_epg_entry(late, title=TITLE, sub_title=SUB, start_time=self.rig.start, duration_minutes=180)
        db.session.commit()
        self.run_match()
        (m,) = SportsMatch.query.filter_by(event_id=self.rig.game.id, channel_id=late.id).all()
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
        entry = {e.channel_id: e.id for e in EPGEntry.query.all()}
        before = self.client.get(f'/api/sports/events/{self.rig.game.id}/record').get_json()
        self.assertEqual(before.get('epg_id'), entry[good.id], before)
        self.keep([good.id], channel_avoids.AVOID_LEAGUE)
        db.session.expire_all()
        after = self.client.get(f'/api/sports/events/{self.rig.game.id}/record').get_json()
        self.assertEqual(after.get('epg_id'), entry[poor.id], after)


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
        from app.routes.accounts import _delete_account_and_jobs
        a, b = self.rig.stream()
        mb = self.rig.listing(b)
        self.keep([b.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.keep([a.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE)
        self.assertTrue(self.rejected(mb)[0])
        mb_id = mb.id
        self.rig.acc1, self.rig.acc2 = self.rig.acc2, self.rig.acc1
        self.assertTrue(self.rejected(mb)[0])
        deleted, _ = _delete_account_and_jobs(self.rig.acc1.id)
        self.assertTrue(deleted)
        db.session.expire_all()
        self.assertEqual([a.channel_id for a in ChannelAvoid.query.all()], [a.id])
        self.assertIsNone(db.session.get(SportsMatch, mb_id), 'the match on the deleted row goes too')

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
        low.duplicate_cluster_id = high.duplicate_cluster_id = low.id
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
        self.assertNotIn('data-section="games"', page)
        self.keep([b.id], channel_avoids.AVOID_GAME, reach=channel_avoids.REACH_ONE,
                  reason=channel_avoids.REASON_PICTURE, note='drops every minute')
        self.keep([a.id], channel_avoids.AVOID_LEAGUE)
        page = self.client.get(f'/channels/{a.id}').get_data(as_text=True)
        self.assertIn('data-section="games"', page)
        self.assertIn('Every Pretend Football League game', page)
        self.assertIn('This channel, and its copies on Account Two', page)
        self.assertIn('Not this channel: only its copy on Account Two', page)
        self.assertIn('"drops every minute"', page)
        self.assertEqual(page.count('class="kept-other"'), 1)


if __name__ == '__main__':
    unittest.main()
