"""Stop using a channel from a finished IPTV output play (app/routes/iptv_output.py::past_play_options,
past_play_stop, dev/changelog/2018): the stop-using dialog's answers, kept through
channel_avoids.keep_off_channel() with nothing to move, for each channel a play in Recent plays or
the Activity tab was on. The routes read the stored play and its stretches (dev/changelog/2017):
a channel the play does not name, a play no longer kept and a channel deleted since all answer
"no longer stored", and the game-scoped answers are offered only when the stretch stored its
game. No dev/docs/BUGS.md entry: a feature.
  python3 -m unittest tests.test_output_history_stop
"""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.output_feed import FeedCase  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import channel_avoids, db  # noqa: E402
from app.database import (Channel, ChannelAvoid, FEED_PLAY_ENDED, FEED_PLAY_REFUSED, OutputFeedPlay,  # noqa: E402
                          OutputFeedPlayStretch, SportsEvent, SportsLeague)


class _Base(FeedCase):
    def add_play(self, stretches=(), kind=FEED_PLAY_ENDED, **fields):
        now = datetime.utcnow()
        row = dict(kind=kind, at=now, first_at=now, feed_id=feed.feed_id_for_group(self.group.id),
                   label='group (Game feeds)', client='192.168.1.23', seconds=600, moves=max(0, len(stretches) - 1),
                   channel_id=self.member.id, channel_name='Member', account_id=self.other.id)
        row.update(fields)
        play = OutputFeedPlay(**row)
        db.session.add(play)
        db.session.flush()
        for pos, leg in enumerate(stretches):
            db.session.add(OutputFeedPlayStretch(play_id=play.id, position=pos, started_at=now, ended_at=now, **leg))
        db.session.commit()
        return play

    def leg(self, channel, **kw):
        return dict(channel_id=channel.id, channel_name=channel.name, account_id=channel.account_id, seconds=300, **kw)

    def game(self):
        league = SportsLeague(tsdb_id=9200, name='Pretend League', sport='Pretend Ball')
        db.session.add(league)
        db.session.flush()
        event = SportsEvent(tsdb_id=9201, league_id=league.id, name='A vs B', start_at=datetime.utcnow(),
                            local_date=datetime.utcnow().date())
        db.session.add(event)
        db.session.commit()
        return league, event

    def options(self, play, channel_id, expect=200):
        resp = self.client.get(f'/api/iptv-output/history/{play.id}/stop-options?channel_id={channel_id}')
        self.assertEqual(resp.status_code, expect, resp.get_json())
        return resp.get_json()

    def stop(self, play, expect=200, **answer):
        body = {'keep': 'hide', 'reach': 'one', 'reason': 'language', 'note': ''}
        body.update(answer)
        resp = self.client.post(f'/api/iptv-output/history/{play.id}/stop', json=body)
        self.assertEqual(resp.status_code, expect, resp.get_json())
        return resp.get_json()


class PastPlayOptionsTests(_Base):
    def test_options_name_the_channel_its_copies_and_its_account(self):
        third = make_account('Third', max_connections=1)
        copy = make_channel(third, name='Alpha')
        self.alpha.duplicate_cluster_id = copy.duplicate_cluster_id = self.alpha.id
        db.session.commit()
        play = self.add_play([self.leg(self.alpha), self.leg(self.member)])
        body = self.options(play, self.alpha.id)
        self.assertIsNone(body['game'])
        self.assertEqual(body['game_note'], '')
        self.assertEqual(body['play_account'], {'id': self.account.id, 'name': 'Acct'})
        (stream,) = body['streams']
        self.assertEqual(stream['channel_id'], self.alpha.id)
        self.assertEqual([cp['account']['name'] for cp in stream['copies']], ['Acct', 'Third'])
        codes = [r['code'] for r in body['reasons']]
        self.assertIn('wrong_show', codes)
        self.assertNotIn('wrong_game', codes)

    def test_a_stretch_that_stored_its_game_offers_the_game(self):
        _league, event = self.game()
        play = self.add_play([self.leg(self.alpha, event_id=event.id)])
        body = self.options(play, self.alpha.id)
        self.assertEqual(body['game']['id'], event.id)
        self.assertEqual(body['game']['league'], 'Pretend League')
        self.assertIn('wrong_game', [r['code'] for r in body['reasons']])

    def test_a_game_pruned_since_offers_only_the_channel_wide_answers_and_says_so(self):
        play = self.add_play([self.leg(self.alpha, event_id=987654)])
        body = self.options(play, self.alpha.id)
        self.assertIsNone(body['game'])
        self.assertIn('no longer stored', body['game_note'])
        self.assertNotIn('wrong_game', [r['code'] for r in body['reasons']])

    def test_a_channel_the_play_does_not_name_an_unknown_play_and_a_deleted_channel_are_not_stored(self):
        play = self.add_play([self.leg(self.alpha)])
        self.assertIn('no longer stored', self.options(play, self.beta.id, expect=404)['error'])
        self.assertIn('Say which channel', self.options(play, 'x', expect=400)['error'])
        resp = self.client.get(f'/api/iptv-output/history/{play.id + 99}/stop-options?channel_id={self.alpha.id}')
        self.assertEqual(resp.status_code, 404)
        self.assertIn('no longer kept', resp.get_json()['error'])
        # A channel's delete clears its id from the play's stretches (detach_channel_references).
        OutputFeedPlayStretch.query.filter_by(play_id=play.id).update({'channel_id': None})
        db.session.commit()
        self.options(play, self.alpha.id, expect=404)

    def test_a_play_without_stretches_offers_the_channel_its_line_names(self):
        play = self.add_play([], channel_id=self.alpha.id, channel_name='Alpha', account_id=self.account.id)
        self.assertEqual(self.options(play, self.alpha.id)['streams'][0]['channel_id'], self.alpha.id)


class PastPlayStopTests(_Base):
    def test_hide_hides_the_channel_and_keeps_an_answer_from_a_past_play(self):
        play = self.add_play([self.leg(self.alpha), self.leg(self.member)])
        body = self.stop(play, channel_id=self.alpha.id)
        self.assertEqual(body['kept'], channel_avoids.KEPT_HIDDEN)
        self.assertIn('"Alpha" is hidden, and listed with your hidden channels.', body['message'])
        db.session.expire_all()
        self.assertTrue(db.session.get(Channel, self.alpha.id).hidden_override)
        self.assertIsNone(db.session.get(Channel, self.member.id).hidden_override, 'only the channel named')
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual((ans.channel_id, ans.scope, ans.source), (self.alpha.id, 'all', 'history'))
        card = channel_avoids.channel_card(db.session.get(Channel, self.alpha.id), None, False)
        self.assertIn('from a past play on IPTV Output', card['rows'][0]['set'])

    def test_try_it_last_gives_every_copy_the_adjustment(self):
        third = make_account('Third', max_connections=1)
        copy = make_channel(third, name='Alpha')
        self.alpha.duplicate_cluster_id = copy.duplicate_cluster_id = self.alpha.id
        db.session.commit()
        play = self.add_play([self.leg(self.alpha)])
        body = self.stop(play, channel_id=self.alpha.id, keep='last', reach='stream', reason='broadcast')
        self.assertEqual(body['kept'], channel_avoids.KEPT_ADJUSTED)
        self.assertIn('1 other copy of its stream was given the same.', body['message'])
        db.session.expire_all()
        for cid in (self.alpha.id, copy.id):
            ch = db.session.get(Channel, cid)
            self.assertEqual(ch.manual_health_adjustment, -100)
            self.assertIn('from a past play on IPTV Output', ch.manual_health_note)

    def test_a_game_answer_needs_the_game_the_stretch_stored(self):
        league, event = self.game()
        with_game = self.add_play([self.leg(self.alpha, event_id=event.id)])
        with mock.patch('app.scheduler.queue_sports_match') as queued:
            body = self.stop(with_game, channel_id=self.alpha.id, keep='league')
        self.assertEqual(body['kept'], channel_avoids.KEPT_OFF)
        self.assertIn('"Alpha" is kept off every Pretend League game.', body['message'])
        self.assertEqual(queued.call_count, 1)
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual((ans.scope, ans.league_id, ans.source), ('league', league.id, 'history'))
        no_game = self.add_play([self.leg(self.beta)])
        self.assertIn('not of a game', self.stop(no_game, channel_id=self.beta.id, keep='league', expect=409)['error'])
        pruned = self.add_play([self.leg(self.beta, event_id=987654)])
        self.assertIn('game is no longer stored',
                      self.stop(pruned, channel_id=self.beta.id, keep='game', expect=409)['error'])
        self.assertEqual(ChannelAvoid.query.count(), 1)

    def test_just_this_play_and_an_unusable_answer_are_refused_with_nothing_written(self):
        play = self.add_play([self.leg(self.alpha)])
        for answer, status in (({'keep': 'play'}, 400), ({'reason': ''}, 400), ({'reason': 'other', 'note': ' '}, 400),
                               ({'keep': 'nope'}, 400), ({'reach': 'all'}, 400)):
            with self.subTest(answer=answer):
                self.stop(play, expect=status, channel_id=self.alpha.id, **answer)
        db.session.expire_all()
        self.assertIsNone(db.session.get(Channel, self.alpha.id).hidden_override)
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_a_client_sent_channel_the_play_does_not_name_is_refused(self):
        play = self.add_play([self.leg(self.alpha)])
        self.assertIn('no longer stored', self.stop(play, expect=404, channel_id=self.beta.id)['error'])
        for bad in (None, 'x', True):
            with self.subTest(channel_id=bad):
                self.assertIn('Say which channel', self.stop(play, expect=400, channel_id=bad)['error'])
        db.session.expire_all()
        self.assertIsNone(db.session.get(Channel, self.beta.id).hidden_override)
        self.assertEqual(ChannelAvoid.query.count(), 0)

    def test_the_same_answer_twice_is_kept_once(self):
        """Stop using pressed twice with the same answer, or a refused Move asked again: one answer
        on the channel's page, so one Undo takes it back."""
        play = self.add_play([self.leg(self.alpha)])
        first = self.stop(play, channel_id=self.alpha.id)
        again = self.stop(play, channel_id=self.alpha.id, reason='broadcast')
        self.assertEqual((first['kept'], again['kept']), (channel_avoids.KEPT_HIDDEN, channel_avoids.KEPT_HIDDEN))
        (ans,) = ChannelAvoid.query.all()
        self.assertEqual(ans.reason, 'language', 'the answer standing keeps its own reason')
        self.stop(play, channel_id=self.alpha.id, reach='stream')
        self.assertEqual(ChannelAvoid.query.count(), 2, 'other copies are another answer')

    def test_a_channel_deleted_since_gets_the_stored_answer(self):
        play = self.add_play([self.leg(self.alpha)])
        cid = self.alpha.id
        db.session.delete(self.alpha)
        db.session.commit()
        self.assertIn('no longer stored', self.stop(play, expect=404, channel_id=cid)['error'])


class PastPlayMenuTests(_Base):
    """Recent plays (Overview) and the Activity tab offer Stop using for each channel a finished
    play was on, once each, in the order it played them; a refused play offers none."""

    def page(self):
        return self.client.get('/iptv-output').get_data(as_text=True)

    def items(self, html, play_id):
        return re.findall(r'data-act="stop-using" data-play="%d" data-channel="(\d+)"' % play_id, html)

    def test_each_channel_a_play_was_on_gets_one_item_in_both_lists(self):
        play = self.add_play([self.leg(self.alpha), self.leg(self.member), self.leg(self.alpha)])
        html = self.page()
        want = [str(self.alpha.id), str(self.member.id)]
        self.assertEqual(self.items(html, play.id), want * 2, 'the Overview row, then the Activity table')
        self.assertIn('Stop using "Alpha"</button>', html)

    def test_a_refused_play_and_a_deleted_channel_offer_nothing(self):
        refused = self.add_play([], kind=FEED_PLAY_REFUSED, channel_id=None, channel_name=None, account_id=None,
                                message='No connection free')
        gone = self.add_play([dict(channel_id=None, channel_name='Gone', account_id=None, seconds=300)],
                             at=datetime.utcnow() - timedelta(minutes=1))
        html = self.page()
        self.assertEqual(self.items(html, refused.id), [])
        self.assertEqual(self.items(html, gone.id), [])


class PlayLineLinksTests(_Base):
    """The Activity tab's line for a play that moved links every channel its message names that
    the play was on, not only the one it ended on, so each can be opened to block it."""

    def page(self):
        return self.client.get('/iptv-output').get_data(as_text=True)

    def link(self, channel):
        return f'<a class="name-link" href="/channels/{channel.id}">{channel.name}</a>'

    def test_every_channel_the_message_names_is_a_link(self):
        message = ('The IPTV player stopped watching. Moved from "Alpha" to "Beta": "Alpha" sent the provider\'s '
                   '"channel offline" clip. Moved from "Beta" to "Member": "Beta" kept sending the same video again.')
        self.add_play([self.leg(self.alpha), self.leg(self.beta), self.leg(self.member)], message=message)
        html = self.page()
        for ch in (self.alpha, self.beta):
            self.assertIn(f'Moved from "{self.link(ch)}"', html.replace('&#34;', '"'))
        self.assertIn(f'to "{self.link(self.member)}"', html.replace('&#34;', '"'))
        self.assertIn('"channel offline" clip', html.replace('&#34;', '"'), 'a quote that names no channel stays text')

    def test_a_name_two_of_the_plays_channels_share_and_a_channel_not_on_the_play_stay_text(self):
        third = make_account('Third', max_connections=1)
        copy = make_channel(third, name='Alpha')
        message = 'Moved from "Alpha" to "Alpha": "Alpha" stopped sending. Started on "Alpha": "Loose" was on it.'
        self.add_play([self.leg(self.alpha), self.leg(copy)], message=message)
        html = self.page().replace('&#34;', '"')
        self.assertIn(message, html)
        self.assertNotIn(self.link(self.alpha), html.split('Moved from')[1].split('</span>')[0])

    def test_a_deleted_channel_reads_as_text(self):
        self.add_play([dict(channel_id=None, channel_name='Gone', account_id=None, seconds=300),
                       self.leg(self.alpha)], message='Moved from "Gone" to "Alpha": "Gone" stopped sending.')
        html = self.page().replace('&#34;', '"')
        self.assertIn('Moved from "Gone" to "' + self.link(self.alpha) + '"', html)


if __name__ == '__main__':
    unittest.main()
