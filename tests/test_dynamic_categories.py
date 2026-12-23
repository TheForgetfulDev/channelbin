"""Dynamic categories on the IPTV output (DESIGN-output-feed.md 17, dev/changelog/1869): a
category a saved channel search keeps filled. The refresh as the one writer of a member's state
and of the history, what a player is sent on player_api.php, get.php and xmltv.php under the
members' own feed ids, a tune-in to a channel that left, the owner's leave-out, and teardown
with a channel, a successor and the category. No dev/docs/BUGS.md entry: a feature.
Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_dynamic_categories
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_collections as cc  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import admission, db, dynamic_categories as dc, output_arrangement  # noqa: E402
from app.database import (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_CHANGE_NO_MATCH,  # noqa: E402
                          DYNAMIC_IN, DYNAMIC_NO_MATCH, DYNAMIC_TRIGGER_DELETED, DYNAMIC_TRIGGER_SYNC,
                          OUTPUT_CATEGORY_DYNAMIC, OUTPUT_ITEM_DYNAMIC, OUTPUT_SORT_ADDED,
                          OUTPUT_SORT_SCORE, AccountSyncLog, Channel, EPGEntry, OutputCategory,
                          OutputCategoryChange, OutputCategoryChangeRow, OutputDynamicCategory,
                          OutputDynamicMember, OutputFeedLogin, OutputItem, detach_channel_references)

def delete_channels(ids):
    """Delete channels the way every delete path does: unlink what outlives them, then the rows."""
    detach_channel_references(ids)
    Channel.query.filter(Channel.id.in_(ids)).delete(synchronize_session=False)


USER, PASS = 'tv', 'tv-secret'
FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}
MOVIES = 'f.cat=Movies'


class _Case(unittest.TestCase):
    """One account with three channels in the provider's Movies category (Cinema, Action,
    Drama; none in the TV Guide) and one in News that is in the guide."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        self.login_id = add_login(USER, PASS).id
        self.account = make_account('Acct')
        self.account_id = self.account.id
        self.ids = {}
        for name, cat in (('Cinema', 'Movies'), ('Action', 'Movies'), ('Drama', 'Movies')):
            self.ids[name] = make_channel(self.account, name=name, category_name=cat).id
        self.ids['News'] = make_channel(self.account, name='News', category_name='News', in_guide=True).id
        db.session.commit()
        output_arrangement.reconcile()
        feed.forget_answers()

    def acct(self):
        from app.database import Account
        return db.session.get(Account, self.account_id)

    def make(self, name='Films', params=MOVIES):
        made = dc.make(name, params)
        db.session.remove()
        return made['id']

    def get(self, path, **params):
        query = '&'.join(f'{k}={v}' for k, v in dict(params, username=USER, password=PASS).items())
        return self.client.get(f'{path}?{query}')

    def streams(self):
        feed.forget_answers()
        return self.get('/player_api.php', action='get_live_streams').get_json()

    def names(self):
        return [s['name'] for s in self.streams()]

    def member(self, cat_id, name):
        db.session.remove()
        return OutputDynamicMember.query.filter_by(category_id=cat_id, channel_id=self.ids[name]).one()

    def pc(self, name):
        """The provider channel id of one of the rig's channels."""
        return db.session.get(Channel, self.ids[name]).provider_channel_id

    def feed_id(self, cat_id, name):
        return feed.feed_id_for_dynamic(self.member(cat_id, name).id)

    def lines(self, cat_id):
        db.session.remove()
        return OutputCategoryChange.query.filter_by(category_id=cat_id).order_by(OutputCategoryChange.id).all()

    def rows_of(self, line):
        return sorted((r.kind, r.name, r.reason) for r in
                      OutputCategoryChangeRow.query.filter_by(change_id=line.id))


class MakeAndRefreshTests(_Case):
    def test_make_creates_the_category_its_settings_its_item_and_its_members(self):
        cat_id = self.make()
        cat = db.session.get(OutputCategory, cat_id)
        self.assertEqual((cat.origin, cat.name, cat.item_sort), (OUTPUT_CATEGORY_DYNAMIC, 'Films', None))
        self.assertEqual(OutputDynamicCategory.query.filter_by(category_id=cat_id).count(), 1)
        item = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_DYNAMIC, item_id=cat_id).one()
        self.assertEqual(item.category_id, cat_id)
        members = OutputDynamicMember.query.filter_by(category_id=cat_id).all()
        self.assertEqual(sorted(m.channel_id for m in members),
                         sorted(self.ids[n] for n in ('Cinema', 'Action', 'Drama')))
        self.assertTrue(all(m.state == DYNAMIC_IN and m.sent for m in members))

    def test_the_stored_search_is_explicit_and_never_shows_hidden_or_duplicates(self):
        cat_id = self.make(params=MOVIES + '&standing=showhidden&standing=showdup&standing=shownoepg&page=3')
        stored = OutputDynamicCategory.query.filter_by(category_id=cat_id).one().search_params
        state = cc.parse_search(stored)
        self.assertNotIn('showhidden', state.standing)
        self.assertNotIn('showdup', state.standing)
        self.assertIn('shownoepg', state.standing)
        self.assertEqual(state.page, 1)
        self.assertIn('standing=', stored)
        self.assertIn('in=', stored)

    def test_a_programs_search_and_an_empty_search_are_refused(self):
        with self.assertRaises(output_arrangement.Refused) as programs:
            dc.make('Films', 'q=film&grain=airings')
        self.assertIn('Channels search', programs.exception.message)
        with self.assertRaises(output_arrangement.Refused) as empty:
            dc.make('Films', '')
        self.assertIn('filter', empty.exception.message)
        self.assertEqual(OutputCategory.query.filter_by(origin=OUTPUT_CATEGORY_DYNAMIC).count(), 0)

    def test_the_first_refresh_writes_one_history_line_naming_each_channel(self):
        cat_id = self.make()
        (line,) = self.lines(cat_id)
        self.assertEqual((line.joined, line.left, line.no_longer_match), (3, 0, 0))
        self.assertEqual(self.rows_of(line), [(DYNAMIC_CHANGE_JOINED, n, None) for n in ('Action', 'Cinema', 'Drama')])

    def test_a_refresh_that_changes_nothing_writes_no_line_and_touches_no_member(self):
        cat_id = self.make()
        before = self.member(cat_id, 'Cinema').state_since
        done = cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')[cc.of_category(cat_id)]
        self.assertFalse(done.changed)
        self.assertEqual(len(self.lines(cat_id)), 1)
        self.assertEqual(self.member(cat_id, 'Cinema').state_since, before)
        dyn = OutputDynamicCategory.query.filter_by(category_id=cat_id).one()
        self.assertEqual(dyn.refresh_trigger, DYNAMIC_TRIGGER_SYNC)

    def test_a_channel_the_search_stops_finding_leaves_and_keeps_its_row_and_comes_back_on_it(self):
        cat_id = self.make()
        member_id = self.member(cat_id, 'Drama').id
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        done = cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')[cc.of_category(cat_id)]
        self.assertEqual((done.joined, done.left), (0, 1))
        member = self.member(cat_id, 'Drama')
        self.assertEqual((member.id, member.state, member.reason, member.sent),
                         (member_id, DYNAMIC_NO_MATCH, cc.REASON_NO_MATCH, False))
        line = self.lines(cat_id)[-1]
        self.assertEqual((line.trigger, line.trigger_label, line.left), (DYNAMIC_TRIGGER_SYNC, 'the sync of account 1', 1))
        self.assertEqual(self.rows_of(line), [(DYNAMIC_CHANGE_LEFT, 'Drama', cc.REASON_NO_MATCH)])
        self.assertNotIn('Drama', self.names())
        db.session.get(Channel, self.ids['Drama']).category_name = 'Movies'
        db.session.commit()
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        member = self.member(cat_id, 'Drama')
        self.assertEqual((member.id, member.state, member.sent), (member_id, DYNAMIC_IN, True))
        self.assertIn('Drama', self.names())

    def test_a_channel_its_provider_stopped_listing_is_not_a_match_whatever_the_search_says(self):
        cat_id = self.make()
        now = datetime.utcnow()
        self.acct().last_sync_at = now
        db.session.add(AccountSyncLog(account_id=self.account_id, started_at=now - timedelta(minutes=1),
                                      completed_at=now, status='success'))
        for name in ('Cinema', 'Action', 'News'):
            db.session.get(Channel, self.ids[name]).last_seen_at = now
        db.session.get(Channel, self.ids['Drama']).last_seen_at = now - timedelta(days=1)
        new = make_channel(self.acct(), name='Gone Already', category_name='Movies')
        new.last_seen_at = now - timedelta(days=1)
        new_id = new.id
        db.session.commit()
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        member = self.member(cat_id, 'Drama')
        self.assertEqual((member.state, member.reason), (DYNAMIC_NO_MATCH, cc.REASON_UNLISTED))
        # One that was never matched while listed gets no row at all.
        self.assertIsNone(OutputDynamicMember.query.filter_by(channel_id=new_id).first())

    def test_an_unlisted_members_reason_stands_when_the_search_stops_returning_it(self):
        """The refresh after the one that wrote "no longer lists it" did not look the channel
        up again and rewrote the reason as the search's (dev/docs/BUGS.md 2026-12-06)."""
        cat_id = self.make()
        now = datetime.utcnow()
        self.acct().last_sync_at = now
        db.session.add(AccountSyncLog(account_id=self.account_id, started_at=now - timedelta(minutes=1),
                                      completed_at=now, status='success'))
        for name in ('Cinema', 'Action', 'News'):
            db.session.get(Channel, self.ids[name]).last_seen_at = now
        db.session.get(Channel, self.ids['Drama']).last_seen_at = now - timedelta(days=1)
        db.session.commit()
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.member(cat_id, 'Drama').reason, cc.REASON_UNLISTED)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        member = self.member(cat_id, 'Drama')
        self.assertEqual((member.state, member.reason), (DYNAMIC_NO_MATCH, cc.REASON_UNLISTED))

    def test_a_new_match_joins_at_the_next_refresh(self):
        cat_id = self.make()
        self.ids['Western'] = make_channel(self.acct(), name='Western', category_name='Movies').id
        db.session.commit()
        done = cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)[cc.of_category(cat_id)]
        self.assertEqual(done.joined, 1)
        self.assertIn('Western', self.names())

    def test_a_hidden_channel_is_never_in_a_category(self):
        hidden_id = make_channel(self.acct(), name='Hidden Film', category_name='Movies', hidden=True).id
        db.session.commit()
        cat_id = self.make()
        self.assertIsNone(OutputDynamicMember.query.filter_by(category_id=cat_id, channel_id=hidden_id).first())

    def test_a_search_that_cannot_be_read_moves_nothing_and_says_so(self):
        cat_id = self.make()
        dyn = OutputDynamicCategory.query.filter_by(category_id=cat_id).one()
        dyn.search_params = 'f.nosuchdimension=1'
        db.session.commit()
        done = cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)[cc.of_category(cat_id)]
        self.assertIn('cannot be run', done.error)
        db.session.remove()
        self.assertIn('cannot be run', OutputDynamicCategory.query.filter_by(category_id=cat_id).one().refresh_error)
        self.assertEqual(OutputDynamicMember.query.filter_by(category_id=cat_id, state=DYNAMIC_IN).count(), 3)
        self.assertEqual(len(self.lines(cat_id)), 1)

    def test_a_refused_refresh_records_what_it_waits_for_and_changes_nothing(self):
        cat_id = self.make()
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        ticket = admission.try_start(admission.KIND_SYNC, 'Account 1')
        self.addCleanup(admission.release, ticket)
        with mock.patch('app.scheduler.queue_output_categories_refresh') as queued:
            outcome = cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')
        self.assertIsInstance(outcome, admission.Refusal)
        queued.assert_called_once()
        db.session.remove()
        dyn = OutputDynamicCategory.query.filter_by(category_id=cat_id).one()
        self.assertEqual(dyn.refresh_waiting, 'an account sync')
        self.assertEqual(self.member(cat_id, 'Drama').state, DYNAMIC_IN)
        admission.release(ticket)
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        db.session.remove()
        self.assertIsNone(OutputDynamicCategory.query.filter_by(category_id=cat_id).one().refresh_waiting)
        self.assertEqual(self.member(cat_id, 'Drama').state, DYNAMIC_NO_MATCH)

    def test_the_ticket_is_released_when_a_refresh_raises(self):
        cat_id = self.make()
        with mock.patch('app.channel_collections._refresh_one', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertNotIn(admission.KIND_OUTPUT_CATEGORIES, admission.active_kinds())

    def test_a_tag_or_group_rename_follows_into_the_stored_search(self):
        cat_id = self.make(params='f.tag=Old')
        self.assertEqual(cc.rename_in_searches('tag', 'Old', 'New'), 1)
        db.session.commit()
        state = cc.parse_search(OutputDynamicCategory.query.filter_by(category_id=cat_id).one().search_params)
        self.assertEqual(state.filter_for('tag').values, ('New',))


class ServedTests(_Case):
    def test_a_player_gets_each_channel_under_its_own_feed_id_in_the_category(self):
        cat_id = self.make()
        streams = {s['name']: s for s in self.streams()}
        self.assertEqual(set(streams), {'News', 'Action', 'Cinema', 'Drama'})
        for name in ('Action', 'Cinema', 'Drama'):
            self.assertEqual(streams[name]['stream_id'], self.feed_id(cat_id, name))
            self.assertGreaterEqual(streams[name]['stream_id'], feed.DYNAMIC_FEED_BASE)
            self.assertEqual(streams[name]['category_id'], str(cat_id))
        cats = {c['category_id']: c['category_name'] for c in
                self.get('/player_api.php', action='get_live_categories').get_json()}
        self.assertEqual(cats[str(cat_id)], 'Films')
        self.assertEqual([s['num'] for s in self.streams()], [1, 2, 3, 4])

    def test_a_channel_also_in_the_guide_is_listed_in_both_places_under_two_ids(self):
        db.session.get(Channel, self.ids['Cinema']).in_guide = True
        db.session.commit()
        output_arrangement.reconcile()
        cat_id = self.make()
        ids = sorted(s['stream_id'] for s in self.streams() if s['name'] == 'Cinema')
        self.assertEqual(ids, [feed.feed_id_of(db.session.get(Channel, self.ids['Cinema'])), self.feed_id(cat_id, 'Cinema')])

    def test_the_sort_orders_what_a_player_gets_and_a_channel_with_no_score_goes_last(self):
        cat_id = self.make()
        self.assertEqual(self.names()[1:], ['Action', 'Cinema', 'Drama'])
        dc.set_sort(cat_id, 'name', -1)
        self.assertEqual(self.names()[1:], ['Drama', 'Cinema', 'Action'])
        db.session.get(Channel, self.ids['Cinema']).health_score = 90.0
        db.session.get(Channel, self.ids['Drama']).health_score = 40.0
        db.session.commit()
        dc.set_sort(cat_id, OUTPUT_SORT_SCORE, -1)
        self.assertEqual(self.names()[1:], ['Cinema', 'Drama', 'Action'])
        dc.set_sort(cat_id, OUTPUT_SORT_SCORE, 1)
        self.assertEqual(self.names()[1:], ['Drama', 'Cinema', 'Action'])
        self.member(cat_id, 'Drama').first_matched_at = datetime.utcnow() + timedelta(hours=1)
        db.session.commit()
        dc.set_sort(cat_id, OUTPUT_SORT_ADDED, -1)
        self.assertEqual(self.names()[1], 'Drama')

    def test_the_name_sort_goes_by_the_name_a_lineup_gives_a_channel(self):
        """A member is listed under its lineup's name, so that is the name it sorts by
        (dev/changelog/2228)."""
        from app.database import ProviderChannel
        cat_id = self.make()
        named = db.session.get(ProviderChannel, self.pc('Action'))
        named.name, named.named_by_lineup_id = 'Zed Feature', 1
        db.session.commit()
        dc.set_sort(cat_id, 'name', 1)
        self.assertEqual(self.names()[1:], ['Cinema', 'Drama', 'Zed Feature'])

    def test_the_playlist_and_the_guide_carry_the_members_under_their_feed_ids(self):
        cat_id = self.make()
        now = datetime.utcnow()
        db.session.add(EPGEntry(provider_channel_id=db.session.get(Channel, self.ids['Cinema']).provider_channel_id, title='The Late Film',
                                start_time=now - timedelta(minutes=5), stop_time=now + timedelta(hours=2)))
        db.session.commit()
        fid = self.feed_id(cat_id, 'Cinema')
        feed.forget_answers()
        m3u = self.get('/get.php').get_data(as_text=True)
        self.assertIn(f'/{fid}.ts', m3u)
        self.assertIn('group-title="Films"', m3u)
        xml = self.get('/xmltv.php').get_data(as_text=True)
        self.assertIn(f'<channel id="{fid}">', xml)
        self.assertIn(f'channel="{fid}"><title>The Late Film</title>', xml)

    def test_the_category_can_be_moved_renamed_and_hidden_like_any_other(self):
        cat_id = self.make()
        output_arrangement.move_category(cat_id, output_arrangement.PLACE_TOP)
        self.assertEqual(self.names(), ['Action', 'Cinema', 'Drama', 'News'])
        output_arrangement.rename_category(cat_id, 'Cinema Club')
        feed.forget_answers()
        cats = [c['category_name'] for c in self.get('/player_api.php', action='get_live_categories').get_json()]
        self.assertEqual(cats[0], 'Cinema Club')
        output_arrangement.set_hidden(cat_id, True)
        self.assertEqual(self.names(), ['News'])

    def test_nothing_is_moved_into_or_out_of_it(self):
        cat_id = self.make()
        item = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_DYNAMIC, item_id=cat_id).one()
        news = OutputItem.query.filter_by(item_id=feed.feed_id_of(db.session.get(Channel, self.ids['News']))).one()
        with self.assertRaises(output_arrangement.Refused):
            output_arrangement.move_item(item.id, news.category_id, output_arrangement.PLACE_BOTTOM)
        with self.assertRaises(output_arrangement.Refused):
            output_arrangement.move_item(news.id, cat_id, output_arrangement.PLACE_BOTTOM)
        with self.assertRaises(output_arrangement.Refused):
            output_arrangement.move_item(news.id, cat_id, output_arrangement.PLACE_BOTTOM, login_id=self.login_id)
        with self.assertRaises(output_arrangement.Refused):
            output_arrangement.rename_item(item.id, 'Anything')

    def test_reconcile_keeps_an_empty_dynamic_categorys_item(self):
        cat_id = self.make(params='f.cat=Nothing Here')
        output_arrangement.reconcile()
        db.session.remove()
        self.assertEqual(OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_DYNAMIC, item_id=cat_id).count(), 1)

    def test_a_channel_on_an_account_the_output_may_not_play_from_is_not_sent(self):
        other = make_account('Other')
        make_channel(other, name='Elsewhere', category_name='Movies')
        db.session.commit()
        self.t.sandbox_config({'integrations': {'output_feed': {
            'enabled': True, 'reserve_seconds': 0, 'accounts': [self.account_id]}}})
        cat_id = self.make()
        self.assertEqual(OutputDynamicMember.query.filter_by(category_id=cat_id, state=DYNAMIC_IN).count(), 4)
        self.assertNotIn('Elsewhere', self.names())


class PlayTests(_Case):
    def setUp(self):
        super().setUp()
        self.cat_id = self.make()
        self.login = feed.feed_login_for(feed.feed_config(), USER, PASS)

    def test_a_member_resolves_to_its_channel_whether_or_not_it_is_in_the_guide(self):
        play = feed.resolve_play(self.feed_id(self.cat_id, 'Cinema'))
        self.assertEqual(play.member.id, self.ids['Cinema'])
        self.assertIsNone(feed.resolve_play(feed.DYNAMIC_FEED_BASE + 999_999))

    def test_mixed_mode_sends_a_member_to_its_provider_like_a_plain_channel(self):
        fcfg = dict(feed.feed_config(), mode=feed.MODE_MIXED)
        self.assertFalse(feed.relays(fcfg, self.feed_id(self.cat_id, 'Cinema')))

    def test_a_channel_that_left_plays_until_the_logins_player_has_a_list_without_it(self):
        fid = self.feed_id(self.cat_id, 'Drama')
        self.streams()                                  # the player's list, with Drama in it
        self.assertEqual(feed.head_status(fid, None, self.login), 200)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
        db.session.remove()
        self.assertEqual(feed.head_status(fid, None, self.login), 200)
        self.streams()                                  # the player reloads: Drama is not on it
        db.session.remove()
        self.assertEqual(feed.head_status(fid, None, self.login), 409)
        with self.assertRaises(feed.FeedRefused) as refused:
            feed.start_session(fid, '127.0.0.1', login=self.login)
        self.assertIn('not in "Films" right now: the search no longer finds it', refused.exception.message)

    def test_with_no_list_fetch_known_a_channel_that_left_is_refused_and_told_to_reload(self):
        fid = self.feed_id(self.cat_id, 'Drama')
        cc.set_left_out(self.member(self.cat_id, 'Drama').id, True)
        db.session.remove()
        with self.assertRaises(feed.FeedRefused) as refused:
            feed.start_session(fid, '127.0.0.1', login=self.login)
        self.assertIn('left out by you', refused.exception.message)
        self.assertIn('Reload the channel list', refused.exception.message)

    def test_one_left_out_and_then_dropped_by_the_search_stopped_at_the_leave_out(self):
        fid = self.feed_id(self.cat_id, 'Drama')
        cc.set_left_out(self.member(self.cat_id, 'Drama').id, True)
        self.streams()                                  # a list without Drama
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)     # and now it does not match either
        db.session.remove()
        self.assertEqual(feed.head_status(fid, None, self.login), 409)
        # The other way round: dropped by the search, a list without it, then left out.
        fid = self.feed_id(self.cat_id, 'Action')
        db.session.get(Channel, self.ids['Action']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.streams()
        cc.set_left_out(self.member(self.cat_id, 'Action').id, True)
        db.session.remove()
        self.assertEqual(feed.head_status(fid, None, self.login), 409)

    def test_resolve_play_which_a_failover_calls_never_asks_whether_the_channel_left(self):
        fid = self.feed_id(self.cat_id, 'Drama')
        cc.set_left_out(self.member(self.cat_id, 'Drama').id, True)
        db.session.remove()
        self.assertEqual(feed.resolve_play(fid).member.id, self.ids['Drama'])


class LeaveOutTests(_Case):
    def test_leaving_a_channel_out_is_the_owners_column_and_the_refresh_writes_the_line(self):
        cat_id = self.make()
        member_id = self.member(cat_id, 'Action').id
        cc.set_left_out(member_id, True)
        member = self.member(cat_id, 'Action')
        self.assertIsNotNone(member.left_out_at)
        self.assertEqual((member.state, member.sent), (DYNAMIC_IN, False))
        self.assertEqual(self.rows_of(self.lines(cat_id)[-1]), [(DYNAMIC_CHANGE_LEFT, 'Action', cc.REASON_LEFT_OUT)])
        self.assertNotIn('Action', self.names())
        # A refresh never puts it back or clears the column.
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertIsNotNone(self.member(cat_id, 'Action').left_out_at)
        self.assertEqual(len(self.lines(cat_id)), 2)
        cc.set_left_out(member_id, False)
        self.assertEqual(self.rows_of(self.lines(cat_id)[-1]), [(DYNAMIC_CHANGE_JOINED, 'Action', None)])
        self.assertIn('Action', self.names())

    def test_a_left_out_channel_that_stops_matching_is_a_no_longer_matches_line_not_a_left(self):
        cat_id = self.make()
        cc.set_left_out(self.member(cat_id, 'Action').id, True)
        db.session.get(Channel, self.ids['Action']).category_name = 'Series'
        db.session.commit()
        done = cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)[cc.of_category(cat_id)]
        self.assertEqual((done.left, done.no_longer_match), (0, 1))
        self.assertEqual(self.rows_of(self.lines(cat_id)[-1]),
                         [(DYNAMIC_CHANGE_NO_MATCH, 'Action', cc.REASON_NO_MATCH)])


class TeardownTests(_Case):
    def test_deleting_a_channel_writes_a_deleted_line_and_takes_its_row_and_lineup_id(self):
        cat_id = self.make()
        fid = self.feed_id(cat_id, 'Drama')
        login = db.session.get(OutputFeedLogin, self.login_id)
        login.lineup_except = f'[{fid}]'
        db.session.commit()
        delete_channels([self.ids['Drama']])
        db.session.commit()
        db.session.remove()
        self.assertIsNone(OutputDynamicMember.query.filter_by(channel_id=self.ids['Drama']).first())
        line = self.lines(cat_id)[-1]
        self.assertEqual((line.trigger, line.left), (DYNAMIC_TRIGGER_DELETED, 1))
        self.assertEqual(self.rows_of(line), [(DYNAMIC_CHANGE_LEFT, 'Drama', cc.REASON_DELETED)])
        self.assertIsNone(db.session.get(OutputFeedLogin, self.login_id).lineup_except)
        self.assertIsNone(feed.resolve_play(fid))

    def test_a_feed_id_is_never_handed_to_another_channel(self):
        cat_id = self.make()
        newest = OutputDynamicMember.query.order_by(OutputDynamicMember.id.desc()).first()
        last = newest.id
        # The row with the highest id goes: without AUTOINCREMENT the next row would take it.
        delete_channels([newest.channel_id])
        db.session.commit()
        make_channel(self.acct(), stream_id=99, name='Newcomer', category_name='Movies')
        db.session.commit()
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        db.session.remove()
        newest = OutputDynamicMember.query.order_by(OutputDynamicMember.id.desc()).first()
        self.assertGreater(newest.id, last)

    def test_reconcile_takes_out_a_member_whose_channel_was_deleted_behind_its_back(self):
        cat_id = self.make()
        Channel.query.filter_by(id=self.ids['Drama']).delete()
        db.session.commit()
        with self.assertLogs('app.channel_collections', level='WARNING'):
            output_arrangement.reconcile()
        db.session.remove()
        self.assertEqual(OutputDynamicMember.query.filter_by(category_id=cat_id).count(), 2)

    def test_a_replaced_channels_row_goes_to_its_successor_with_its_feed_id(self):
        cat_id = self.make()
        member_id = self.member(cat_id, 'Drama').id
        new = make_channel(self.acct(), name='Drama HD', category_name='Series')
        new_id, new_pc = new.id, new.provider_channel_id
        db.session.commit()
        cc.carry_member(self.pc('Drama'), new_pc)
        db.session.commit()
        db.session.remove()
        self.assertEqual(db.session.get(OutputDynamicMember, member_id).channel_id, new_id)
        # One that already has a row there keeps its own, and the old row goes.
        cinema_member = self.member(cat_id, 'Cinema').id
        cc.carry_member(self.pc('Action'), self.pc('Cinema'))
        db.session.commit()
        db.session.remove()
        self.assertEqual(self.member(cat_id, 'Cinema').id, cinema_member)
        self.assertIsNone(OutputDynamicMember.query.filter_by(channel_id=self.ids['Action']).first())
        # A player was sent the row that went, so the history says it left and why.
        self.assertEqual(self.rows_of(self.lines(cat_id)[-1]), [(DYNAMIC_CHANGE_LEFT, 'Action', cc.REASON_REPLACED)])

    def test_deleting_the_category_deletes_everything_its_create_path_made(self):
        cat_id = self.make()
        fid = self.feed_id(cat_id, 'Drama')
        output_arrangement.rename_category(cat_id, 'Mine', login_id=self.login_id)
        done = output_arrangement.delete_category(cat_id)
        self.assertEqual(done['channels'], 3)
        db.session.remove()
        self.assertIsNone(db.session.get(OutputCategory, cat_id))
        self.assertEqual(OutputDynamicCategory.query.count(), 0)
        self.assertEqual(OutputDynamicMember.query.count(), 0)
        self.assertEqual(OutputCategoryChange.query.count(), 0)
        self.assertEqual(OutputCategoryChangeRow.query.count(), 0)
        self.assertEqual(OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_DYNAMIC).count(), 0)
        self.assertEqual(self.names(), ['News'])
        self.assertIsNone(feed.resolve_play(fid))
        with self.assertRaises(output_arrangement.Refused):
            output_arrangement.forget_category(self.make('Again'))


class PageTests(_Case):
    """The routes and the two pages, for a category a search fills."""
    API = '/api/iptv-output/arrange'

    def post(self, path, **body):
        return self.client.post(f'{self.API}{path}', json=body)

    def boot(self, cat_id, **params):
        import json
        import re
        query = '&'.join(f'{k}={v}' for k, v in params.items())
        html = self.client.get(f'/iptv-output/arrange/{cat_id}?{query}').get_data(as_text=True)
        found = re.search(r'<script type="application/json" id="ct-boot">(.*?)</script>', html, re.S)
        return json.loads(found.group(1)), html

    def test_the_make_route_makes_fills_and_answers_with_the_page(self):
        res = self.post('/categories', name='Films', search=MOVIES)
        self.assertEqual(res.status_code, 200, res.get_json())
        body = res.get_json()
        self.assertEqual(body['refresh'], {'queued': False, 'joined': 3, 'left': 0, 'no_longer_match': 0, 'under_bar': 0,
                                           'waiting': 0, 'error': ''})
        self.assertEqual(body['url'], f"/iptv-output/arrange/{body['id']}")
        again = self.post('/categories', name='Films', search=MOVIES)
        self.assertEqual(again.status_code, 409)
        bad = self.post('/categories', name='Shows', search='grain=airings&q=x')
        self.assertEqual(bad.status_code, 400)
        self.assertIn('Channels search', bad.get_json()['error'])

    def test_the_list_page_draws_it_as_a_row_with_what_it_sends(self):
        cat_id = self.make()
        cc.set_left_out(self.member(cat_id, 'Action').id, True)
        html = self.client.get('/iptv-output/arrange').get_data(as_text=True)
        self.assertIn(f'data-cat="{cat_id}"', html)
        self.assertIn('data-dynamic="1"', html)
        self.assertIn('2 channels', html)
        self.assertIn('1 left out', html)
        self.assertIn('A category a search fills', html)
        self.assertIn('data-act="cat-delete"', html)

    def test_its_page_lists_every_channel_the_search_matched_with_its_status(self):
        cat_id = self.make()
        cc.set_left_out(self.member(cat_id, 'Action').id, True)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        boot, html = self.boot(cat_id)
        self.assertTrue(boot['category']['dynamic'])
        rows = {r['name']: r for r in boot['items']}
        self.assertEqual({n: r['status'] for n, r in rows.items()},
                         {'Cinema': 'in', 'Action': 'leftout', 'Drama': 'nomatch'})
        self.assertEqual(boot['items'][0]['name'], 'Cinema')
        self.assertEqual(rows['Cinema']['num'], '2')
        self.assertEqual(rows['Action']['member'], self.member(cat_id, 'Action').id)
        self.assertEqual(rows['Cinema']['id'], 0)
        self.assertIn('The search no longer finds it', rows['Drama']['why'])
        self.assertEqual(set(boot['status_words']) >= {'in', 'leftout', 'nomatch', 'under', 'waiting'}, True)
        self.assertEqual([k for k, _w in boot['item_sort']['keys']], ['name', 'added', 'score'])
        self.assertIn('What fills it', html)
        self.assertIn('The search finds 2 channels right now', html)
        self.assertIn(f'outcat={cat_id}', html)
        self.assertIn('Filled by a search', html)
        self.assertEqual(boot['columns_pref'], 'iptv_output_dynamic_columns')

    def test_its_page_counts_the_copies_and_hidden_channels_the_search_leaves_out(self):
        make_channel(self.acct(), name='Hidden Film', category_name='Movies', hidden=True)
        db.session.commit()
        cat_id = self.make()
        _boot, html = self.boot(cat_id)
        self.assertIn('1 more is a hidden channel', html)

    def test_its_page_says_when_its_refresh_waits_or_its_search_cannot_run(self):
        cat_id = self.make()
        dyn = OutputDynamicCategory.query.filter_by(category_id=cat_id).one()
        dyn.refresh_waiting = 'an account sync'
        db.session.commit()
        self.assertIn('Waiting to refresh: an account sync is running', self.boot(cat_id)[1])
        dyn = OutputDynamicCategory.query.filter_by(category_id=cat_id).one()
        dyn.search_params, dyn.refresh_waiting = 'f.nosuchdimension=1', None
        db.session.commit()
        cc.refresh([cc.of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertIn('Its search could not be run', self.boot(cat_id)[1])

    def test_a_search_naming_something_that_is_gone_says_so(self):
        cat_id = self.make(params='f.tag=Nope')
        self.assertIn('which no longer exists', self.boot(cat_id)[1])

    def test_the_sort_route_sets_a_dynamic_categorys_own_sort(self):
        cat_id = self.make()
        res = self.post(f'/categories/{cat_id}/sort', sort='name', dir=-1)
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(self.names()[1:], ['Drama', 'Cinema', 'Action'])
        self.assertEqual(self.post(f'/categories/{cat_id}/sort', sort='manual').status_code, 400)
        self.assertEqual(self.post(f'/categories/{cat_id}/sort', sort='name', login=self.login_id).status_code, 409)

    def test_the_left_out_refresh_and_search_routes(self):
        cat_id = self.make()
        member_id = self.member(cat_id, 'Action').id
        res = self.post(f'/members/{member_id}/left-out', left_out=True)
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertNotIn('Action', self.names())
        self.assertEqual(self.post(f'/members/{member_id}/left-out', left_out=False, login=self.login_id).status_code, 409)
        self.assertEqual(self.post('/members/999999/left-out', left_out=True).status_code, 404)
        res = self.post(f'/categories/{cat_id}/refresh')
        self.assertEqual(res.get_json()['queued'], False)
        news = OutputItem.query.filter_by(item_id=feed.feed_id_of(db.session.get(Channel, self.ids['News']))).one()
        self.assertEqual(self.post(f'/categories/{news.category_id}/refresh').status_code, 400)
        res = self.post(f'/categories/{cat_id}/search', search='f.cat=News')
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(res.get_json()['refresh']['joined'], 1)
        self.assertEqual(sorted(self.names()), ['News', 'News'])

    def test_the_delete_route_deletes_it_and_a_members_switch_is_refused(self):
        cat_id = self.make()
        fid = self.feed_id(cat_id, 'Cinema')
        res = self.client.post(f'/api/iptv-output/rows/{fid}', json={'on': False})
        self.assertEqual(res.status_code, 400)
        res = self.post(f'/categories/{cat_id}/delete', to='home')
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(res.get_json()['channels'], 3)
        self.assertEqual(self.client.get(f'/iptv-output/arrange/{cat_id}').status_code, 404)

    def test_search_channels_carries_the_category_errand(self):
        cat_id = self.make()
        html = self.client.get(f'/channels?outcat={cat_id}&{MOVIES}').get_data(as_text=True)
        self.assertIn('"mode": "edit"', html)
        self.assertIn('id="outcat-bar"', html)
        self.assertIn('id="sel-mkcat"', html)
        gone = self.client.get(f'/channels?outcat=999999&{MOVIES}').get_data(as_text=True)
        self.assertIn('outCatCtx: null', gone)
        from app.channel_search import SearchState
        from werkzeug.datastructures import MultiDict
        state = SearchState.from_params(MultiDict([('outcat', 'new')]))
        self.assertIn(('outcat', 'new'), state.to_params())


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_dynamic_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class PageScriptTests(_Case):
    """The category's page in jsdom (tests/support/iptv_output_dynamic_page.mjs): Cinema is
    sent, Action left out, Drama no longer matches."""

    def setUp(self):
        super().setUp()
        self.cat_id = self.make()
        self.members = {n: self.member(self.cat_id, n).id for n in ('Cinema', 'Action', 'Drama')}
        cc.set_left_out(self.members['Action'], True)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
        url = f'/iptv-output/arrange/{self.cat_id}'
        html = self.client.get(url).get_data(as_text=True)
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                fh.write(html)
            with open(os.path.join(tmp, 'url.txt'), 'w', encoding='utf-8') as fh:
                fh.write(url)
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        self.obs = json.loads(proc.stdout)

    def test_the_page_draws_and_acts(self):
        obs = self.obs
        # The delete ends by going to the list, which jsdom reports as navigation it does not do.
        self.assertEqual([e for e in obs['errors'] if 'navigation' not in e], [])
        self.assertEqual(obs['heads'], ['#', '', 'Channel', 'Status', 'Score', 'Format', 'Last checked', 'Account', 'Since', ''])
        self.assertEqual(obs['names'], ['Cinema', 'Action', 'Drama'])
        self.assertEqual(obs['statuses'], ['Included', 'Left out', 'No longer matches'])
        self.assertEqual(obs['numbers'], ['2', '-', '-'])
        # No arrows and no On the output switch: a search fills it.
        self.assertEqual((obs['arrows'], obs['switches']), (0, 0))
        self.assertEqual(obs['menu_in'], ['Preview', 'Leave out of Films'])
        self.assertEqual(obs['menu_left_out'], ['Preview', 'Put back in Films'])
        api = '/api/iptv-output/arrange'
        self.assertEqual(obs['leave_out'], [{'method': 'POST', 'path': f"{api}/members/{self.members['Cinema']}/left-out",
                                             'body': {'left_out': True}}])
        self.assertIn('one watching it now keeps watching', obs['leave_out_toast'])
        self.assertEqual(obs['put_back'], [{'method': 'POST', 'path': f"{api}/members/{self.members['Action']}/left-out",
                                            'body': {'left_out': False}}])
        self.assertEqual(obs['preview'], [{'method': 'PREVIEW', 'path': f"channel:{self.ids['Cinema']}", 'body': None}])
        self.assertEqual(obs['run_now'], [{'method': 'POST', 'path': f'{api}/categories/{self.cat_id}/refresh', 'body': {}}])
        self.assertEqual(obs['run_now_toast'], 'The search ran: 2 joined, 1 left.')
        # The bar's dialog and the health check's card (17.7, 17.8, dev/changelog/1871).
        self.assertIn('Score at least', obs['bar_dialog'])
        self.assertEqual(obs['bar_saved'], [{'method': 'POST', 'path': f'{api}/categories/{self.cat_id}/bar',
                                             'body': {'alive': True, 'min_score': 60, 'min_height': 1080}}])
        self.assertEqual(obs['bar_toast'], 'The bar is saved: 0 joined, 2 left.')
        self.assertTrue(obs['bar_dialog_closed'])
        self.assertEqual(obs['bar_bad'], [])
        self.assertIn('whole number from 0 to 100', obs['bar_bad_toast'])
        self.assertIn('Every day in the maintenance window', obs['check_card'])
        job = '/api/channel-tests/on-demand/%d' % dc.check_job(self.cat_id).id
        self.assertEqual(obs['check_started'], [{'method': 'POST', 'path': f'{job}/start', 'body': {}}])
        self.assertEqual(obs['schedule_modes'], ['None', 'One time', 'Recurring*'])
        self.assertEqual(obs['unscheduled'], [{'method': 'POST', 'path': f'{job}/unschedule', 'body': {}}])
        self.assertIn('Films and its search are deleted', obs['delete_text'])
        self.assertIn('lose the 1 channel they get from it', obs['delete_text'])
        self.assertEqual(obs['deleted'], [{'method': 'POST', 'path': f'{api}/categories/{self.cat_id}/delete',
                                           'body': {'to': 'home'}}])


class HistoryTests(_Case):
    """The history card, its links into Search Channels and the prune (17.11, dev/changelog/1870)."""

    def setUp(self):
        super().setUp()
        self.cat_id = self.make()
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')
        self.first, self.second = self.lines(self.cat_id)
        self.first_id, self.second_id = self.first.id, self.second.id

    def found(self, change_id, kind):
        from werkzeug.datastructures import MultiDict
        from app.channel_search import SearchState, catchange_url_params, search
        state = SearchState.from_params(MultiDict(catchange_url_params(change_id, kind)))
        return sorted(ch.name for ch in search(state, want_counts=False, want_facets=False).rows)

    def test_the_page_lists_each_change_with_a_link_per_count(self):
        html = self.client.get(f'/iptv-output/arrange/{self.cat_id}').get_data(as_text=True)
        self.assertIn('id="ct-history"', html)
        self.assertIn(f'data-change="{self.second_id}"', html)
        self.assertIn('>1 left</a>', html)
        self.assertIn('>3 joined</a>', html)
        self.assertIn('after the sync of account 1', html)
        self.assertIn(f'f.catchange={self.second_id}.left', html)
        # An ordinary category has no history card.
        news = OutputItem.query.filter_by(item_id=feed.feed_id_of(db.session.get(Channel, self.ids['News']))).one()
        self.assertNotIn('id="ct-history"', self.client.get(f'/iptv-output/arrange/{news.category_id}').get_data(as_text=True))

    def test_a_count_links_to_a_search_of_exactly_those_channels(self):
        self.assertEqual(self.found(self.first_id, DYNAMIC_CHANGE_JOINED), ['Action', 'Cinema', 'Drama'])
        self.assertEqual(self.found(self.second_id, DYNAMIC_CHANGE_LEFT), ['Drama'])
        self.assertEqual(self.found(self.second_id, DYNAMIC_CHANGE_JOINED), [])
        self.assertEqual(self.found(999999, DYNAMIC_CHANGE_LEFT), [])

    def test_the_link_finds_a_channel_that_left_because_it_was_hidden(self):
        db.session.get(Channel, self.ids['Cinema']).hidden = True
        db.session.commit()
        cc.refresh([cc.of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.found(self.lines(self.cat_id)[-1].id, DYNAMIC_CHANGE_LEFT), ['Cinema'])

    def test_a_value_that_is_not_a_line_and_a_kind_matches_nothing_and_is_not_an_error(self):
        from werkzeug.datastructures import MultiDict
        from app.channel_search import SearchState, search
        for value in ('nonsense', '12', f'{self.first_id}.sideways'):
            state = SearchState.from_params(MultiDict([('f.catchange', value)]))
            self.assertEqual(search(state, want_counts=False, want_facets=False).rows, [])

    def test_search_channels_names_the_line_and_says_how_many_no_longer_exist(self):
        delete_channels([self.ids['Action']])
        db.session.commit()
        value = f'{self.first_id}.joined'
        html = self.client.get(f'/channels?f.catchange={value}').get_data(as_text=True)
        found = json.loads(html.split('catchangeLabels: ', 1)[1].split('\n', 1)[0].rstrip(','))
        self.assertEqual((found[value]['gone'], found[value]['total']), (1, 3))
        self.assertTrue(found[value]['name'].startswith('Films: joined, '))

    def test_a_deleted_channels_history_rows_lose_its_id_so_a_reused_id_is_never_listed(self):
        delete_channels([self.ids['Drama']])
        db.session.commit()
        db.session.remove()
        rows = OutputCategoryChangeRow.query.filter_by(name='Drama').all()
        self.assertEqual(len(rows), 2)       # joined, then left the search; not sent when deleted
        self.assertTrue(all(r.channel_id is None for r in rows))
        # The next channel to be given that id is not what the line's link lists.
        db.session.add(Channel(id=self.ids['Drama'], account_id=self.account_id, stream_id=777, name='Stranger',
                               stream_url='http://example.test/live/777', raw_stream_url='http://example.test/live/777.ts'))
        db.session.commit()
        self.assertEqual(self.found(self.first_id, DYNAMIC_CHANGE_JOINED), ['Action', 'Cinema'])
        self.assertEqual(self.found(self.second_id, DYNAMIC_CHANGE_LEFT), [])

    def test_a_category_cannot_be_made_from_a_history_line(self):
        with self.assertRaises(output_arrangement.Refused) as refused:
            dc.make('From history', f'f.catchange={self.first_id}.joined')
        self.assertIn('90 days', refused.exception.message)

    def test_a_line_opens_to_name_each_channel_with_its_reason(self):
        body = self.client.get(f'/api/iptv-output/arrange/changes/{self.second_id}').get_json()
        self.assertEqual(body['rows'], [{'name': 'Drama', 'kind': DYNAMIC_CHANGE_LEFT, 'reason': cc.REASON_NO_MATCH,
                                         'label': 'Left', 'group': False}])
        self.assertEqual(self.client.get('/api/iptv-output/arrange/changes/999999').status_code, 404)

    def test_lines_older_than_ninety_days_are_pruned_with_their_rows(self):
        old = db.session.get(OutputCategoryChange, self.first_id)
        old.at = datetime.utcnow() - timedelta(days=91)
        db.session.commit()
        self.assertEqual(cc.prune_history(), 1)
        db.session.remove()
        self.assertIsNone(db.session.get(OutputCategoryChange, self.first_id))
        self.assertEqual(OutputCategoryChangeRow.query.filter_by(change_id=self.first_id).count(), 0)
        self.assertEqual(OutputCategoryChangeRow.query.filter_by(change_id=self.second_id).count(), 1)

    def test_the_nightly_maintenance_prunes_it(self):
        import inspect
        from app import scheduler
        self.assertIn('prune_history()', inspect.getsource(scheduler._db_maintenance_sweep))


class LineupTests(_Case):
    """A login's channel list picks a dynamic category whole (17.10, dev/changelog/1870)."""

    def setUp(self):
        super().setUp()
        self.cat_id = self.make()
        self.pick = feed.category_pick(self.cat_id)

    def set_login(self, **fields):
        row = db.session.get(OutputFeedLogin, self.login_id)
        for key, value in fields.items():
            setattr(row, key, json.dumps(value) if value is not None else None)
        db.session.commit()
        db.session.remove()

    def test_a_pick_is_no_league_and_no_feed_id(self):
        self.assertLess(self.pick, -feed.CATEGORY_PICK_BASE)
        self.assertEqual(feed.picked_category(self.pick), self.cat_id)
        self.assertIsNone(feed.picked_league(self.pick))
        self.assertEqual(feed.picked_league(feed.league_pick(7)), 7)
        self.assertIsNone(feed.picked_category(feed.league_pick(7)))

    def test_a_login_that_picks_the_category_gets_a_channel_that_joins_later(self):
        self.set_login(lineup=[self.pick])
        self.assertEqual(self.names(), ['Action', 'Cinema', 'Drama'])
        make_channel(self.acct(), name='Western', category_name='Movies')
        db.session.commit()
        cc.refresh([cc.of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.names(), ['Action', 'Cinema', 'Drama', 'Western'])

    def test_a_login_can_leave_the_whole_category_out(self):
        self.set_login(lineup_except=[self.pick])
        self.assertEqual(self.names(), ['News'])

    def test_a_channel_that_left_is_still_one_of_the_logins_so_the_left_rule_answers(self):
        self.set_login(lineup=[self.pick])
        fid = self.feed_id(self.cat_id, 'Drama')
        cc.set_left_out(self.member(self.cat_id, 'Drama').id, True)
        db.session.remove()
        login = feed.feed_login_for(feed.feed_config(), USER, PASS)
        self.assertTrue(login.offers(fid))
        with self.assertRaises(feed.FeedRefused) as refused:
            feed.start_session(fid, '127.0.0.1', login=login)
        self.assertIn('left out by you', refused.exception.message)

    def test_a_save_checks_the_category_is_there_and_a_delete_takes_the_pick(self):
        self.assertEqual(feed.lineup_problem([self.pick]), ([self.pick], ''))
        ids, error = feed.lineup_problem([feed.category_pick(999999)])
        self.assertIsNone(ids)
        self.assertIn('categories picked no longer exists', error)
        self.set_login(lineup_except=[self.pick])
        output_arrangement.delete_category(self.cat_id)
        db.session.remove()
        self.assertIsNone(db.session.get(OutputFeedLogin, self.login_id).lineup_except)

    def test_choose_channels_lists_the_category_as_one_choice(self):
        from app import output_feed_view
        self.set_login(lineup=[self.pick])
        row = db.session.get(OutputFeedLogin, self.login_id)
        choices = output_feed_view.lineup_choices({}, feed.lineup_of(row))
        mine = [c for c in choices['rows'] if c['id'] == self.pick]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]['name'], 'Films')
        self.assertIn('3 channels a search fills it with', mine[0]['league'])
        self.assertEqual(choices['picked'], [self.pick])
        self.assertFalse([c for c in choices['rows'] if c['id'] >= feed.DYNAMIC_FEED_BASE and c['id'] < feed.PIP_FEED_BASE])

    def test_a_channel_picked_by_itself_says_what_saving_does(self):
        from app import output_feed_view
        fid = self.feed_id(self.cat_id, 'Cinema')
        choices = output_feed_view.lineup_choices({}, frozenset([fid]))
        mine = [c for c in choices['rows'] if c['id'] == self.pick][0]
        self.assertIn('Picked now by Cinema alone', mine['off'])
        self.assertIn('any that join later', mine['off'])

    def test_the_list_page_counts_and_marks_a_category_past_what_it_draws(self):
        from app import output_arrangement_view
        with mock.patch.object(output_arrangement_view, 'LIST_ROWS', 2):
            html = self.client.get('/iptv-output/arrange').get_data(as_text=True)
        self.assertIn('data-capped="1"', html)
        self.assertIn('first 2 listed here', html)
        self.assertIn('Only the first 2 of its 3 channels', html)
        self.assertEqual(html.count('data-kind="Channel" data-hay='), 3)    # News and the two drawn

    def test_the_logins_card_counts_the_category_as_one_choice_and_its_channels_as_channels(self):
        self.set_login(lineup=[self.pick])
        html = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('<td class="rl-prog"><span class="t">3 channels</span>', html)
        self.set_login(lineup=None, lineup_except=[self.pick])
        html = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('Everything but 1', html)

    def test_the_iptv_output_page_counts_a_searchs_channels_apart(self):
        html = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('and 3 channels from a search.', html)


class WiringTests(_Case):
    """Each place outside the module that has to call it does."""

    def test_the_end_of_a_sync_and_a_guide_import_each_queue_a_refresh(self):
        import inspect
        from app import accounts
        self.make()
        with mock.patch('app.scheduler.queue_output_categories_refresh', return_value=True) as queued:
            cc.queue_refresh_guarded(DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')
        queued.assert_called_once_with(DYNAMIC_TRIGGER_SYNC, 'the sync of account 1', delay_seconds=30)
        sync_end = inspect.getsource(accounts.sync_account)
        self.assertIn("queue_refresh_guarded(DYNAMIC_TRIGGER_SYNC, f'the sync of account {account_id}')", sync_end)
        self.assertLess(sync_end.index('_do_sync('), sync_end.index('queue_refresh_guarded('))
        self.assertIn('queue_refresh_guarded(DYNAMIC_TRIGGER_EPG', inspect.getsource(accounts.import_source))

    def test_nothing_is_queued_while_there_is_no_dynamic_category(self):
        with mock.patch('app.scheduler.queue_output_categories_refresh') as queued:
            cc.queue_refresh_guarded(DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')
        queued.assert_not_called()

    def test_the_queued_and_hourly_jobs_run_the_refresh(self):
        from app import scheduler
        cat_id = self.make()
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        with mock.patch.object(scheduler, '_app', self.t.app):
            scheduler._output_categories_refresh_job(DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')
            self.assertEqual(self.member(cat_id, 'Drama').state, DYNAMIC_NO_MATCH)
            self.assertEqual(self.lines(cat_id)[-1].trigger_label, 'the sync of account 1')
            db.session.get(Channel, self.ids['Drama']).category_name = 'Movies'
            db.session.commit()
            scheduler._output_categories_hourly_job()
        self.assertEqual(self.member(cat_id, 'Drama').state, DYNAMIC_IN)

    def test_a_group_rename_through_its_route_reaches_the_stored_search(self):
        from tests.support.seed import make_group
        group_id = make_group('Old', members=[db.session.get(Channel, self.ids['Cinema'])]).id
        db.session.commit()
        cat_id = self.make(params='f.group=Old')
        res = self.client.post(f'/api/channel-groups/{group_id}/rename', json={'name': 'New'})
        self.assertEqual(res.status_code, 200, res.get_json())
        db.session.remove()
        state = cc.parse_search(OutputDynamicCategory.query.filter_by(category_id=cat_id).one().search_params)
        self.assertEqual(state.filter_for('group').values, ('New',))
        self.assertIn("rename_in_searches('tag', tag.name, values['name'])",
                      open(os.path.join(REPO, 'app', 'routes', 'tags.py'), encoding='utf-8').read())

    def test_replacing_a_channel_carries_its_row(self):
        import inspect
        from app import channel_successors
        source = inspect.getsource(channel_successors.replace)
        self.assertIn('carry_member(old.provider_channel_id, new.provider_channel_id)', source)
        self.assertLess(source.index('_move_memberships('), source.index('carry_member('))


class MigrationTests(unittest.TestCase):
    def test_migration_167_builds_the_tables_the_models_describe_and_runs_twice(self):
        from app.migrations import _m167_output_dynamic_categories
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, 'm.db'))
            cur = conn.cursor()
            cur.execute('CREATE TABLE output_categories (id INTEGER PRIMARY KEY)')
            _m167_output_dynamic_categories(conn, cur)
            _m167_output_dynamic_categories(conn, cur)
            for model in (OutputDynamicCategory, OutputDynamicMember, OutputCategoryChange, OutputCategoryChangeRow):
                have = {r[1] for r in cur.execute(f'PRAGMA table_info({model.__tablename__})')}
                self.assertEqual(have, {c.name for c in model.__table__.columns}, model.__tablename__)
            sql = cur.execute("SELECT sql FROM sqlite_master WHERE name = 'output_dynamic_members'").fetchone()[0]
            self.assertIn('AUTOINCREMENT', sql)
            conn.close()


if __name__ == '__main__':
    unittest.main()
