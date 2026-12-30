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


def coll_of(cat_id):
    """The id of the channel collection a category is built on (dev/changelog/2262): what its
    members, its history and its health check belong to."""
    return OutputDynamicCategory.query.filter_by(category_id=cat_id).one().collection_id


def coll_row(cat_id):
    """That collection's row: its saved search and how its last refresh went."""
    from app.database import ChannelCollection
    return db.session.get(ChannelCollection, coll_of(cat_id))


USER, PASS = 'tv', 'tv-secret'
FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}
MOVIES = 'f.cat=Movies'


def feed_cfg_now():
    from app.config import load_config
    return load_config()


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
        return OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id), channel_id=self.ids[name]).one()

    def pc(self, name):
        """The provider channel id of one of the rig's channels."""
        return db.session.get(Channel, self.ids[name]).provider_channel_id

    def feed_id(self, cat_id, name):
        return feed.feed_id_for_dynamic(self.member(cat_id, name).id)

    def lines(self, cat_id):
        db.session.remove()
        return OutputCategoryChange.query.filter_by(collection_id=coll_of(cat_id)).order_by(OutputCategoryChange.id).all()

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
        members = OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id)).all()
        self.assertEqual(sorted(m.channel_id for m in members),
                         sorted(self.ids[n] for n in ('Cinema', 'Action', 'Drama')))
        self.assertTrue(all(m.state == DYNAMIC_IN and m.sent for m in members))

    def test_the_stored_search_is_explicit_and_never_shows_hidden_or_duplicates(self):
        cat_id = self.make(params=MOVIES + '&standing=showhidden&standing=showdup&standing=shownoepg&page=3')
        stored = coll_row(cat_id).search_params
        state = cc.parse_search(stored)
        self.assertNotIn('showhidden', state.standing)
        self.assertNotIn('showdup', state.standing)
        self.assertIn('shownoepg', state.standing)
        self.assertEqual(state.page, 1)
        self.assertIn('standing=', stored)
        self.assertIn('in=', stored)

    def test_a_programs_search_a_search_of_everything_and_a_taken_name_make_nothing(self):
        from app.database import ChannelCollection
        with self.assertRaises(output_arrangement.Refused) as programs:
            dc.make('Films', 'q=film&grain=airings')
        self.assertIn('Channels search', programs.exception.message)
        with self.assertRaises(output_arrangement.Refused) as empty:
            dc.make('Films', 'standing=shownoepg')
        self.assertIn('filter', empty.exception.message)
        # A name a category already has is refused before the collection is made.
        with self.assertRaises(output_arrangement.Refused):
            dc.make('News', MOVIES)
        db.session.remove()
        self.assertEqual(OutputCategory.query.filter_by(origin=OUTPUT_CATEGORY_DYNAMIC).count(), 0)
        self.assertEqual(ChannelCollection.query.count(), 0)

    def test_the_first_refresh_writes_one_history_line_naming_each_channel(self):
        cat_id = self.make()
        (line,) = self.lines(cat_id)
        self.assertEqual((line.joined, line.left, line.no_longer_match), (3, 0, 0))
        self.assertEqual(self.rows_of(line), [(DYNAMIC_CHANGE_JOINED, n, None) for n in ('Action', 'Cinema', 'Drama')])

    def test_a_refresh_that_changes_nothing_writes_no_line_and_touches_no_member(self):
        cat_id = self.make()
        before = self.member(cat_id, 'Cinema').state_since
        done = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')[dc.owner_of_category(cat_id)]
        self.assertFalse(done.changed)
        self.assertEqual(len(self.lines(cat_id)), 1)
        self.assertEqual(self.member(cat_id, 'Cinema').state_since, before)
        self.assertEqual(coll_row(cat_id).refresh_trigger, DYNAMIC_TRIGGER_SYNC)

    def test_a_channel_the_search_stops_finding_leaves_and_keeps_its_row_and_comes_back_on_it(self):
        cat_id = self.make()
        member_id = self.member(cat_id, 'Drama').id
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        done = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')[dc.owner_of_category(cat_id)]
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
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.member(cat_id, 'Drama').reason, cc.REASON_UNLISTED)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        member = self.member(cat_id, 'Drama')
        self.assertEqual((member.state, member.reason), (DYNAMIC_NO_MATCH, cc.REASON_UNLISTED))

    def test_a_new_match_joins_at_the_next_refresh(self):
        cat_id = self.make()
        self.ids['Western'] = make_channel(self.acct(), name='Western', category_name='Movies').id
        db.session.commit()
        done = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)[dc.owner_of_category(cat_id)]
        self.assertEqual(done.joined, 1)
        self.assertIn('Western', self.names())

    def test_a_hidden_channel_is_never_in_a_category(self):
        hidden_id = make_channel(self.acct(), name='Hidden Film', category_name='Movies', hidden=True).id
        db.session.commit()
        cat_id = self.make()
        self.assertIsNone(OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id), channel_id=hidden_id).first())

    def test_a_search_that_cannot_be_read_moves_nothing_and_says_so(self):
        cat_id = self.make()
        coll_row(cat_id).search_params = 'f.nosuchdimension=1'
        db.session.commit()
        done = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)[dc.owner_of_category(cat_id)]
        self.assertIn('cannot be run', done.error)
        db.session.remove()
        self.assertIn('cannot be run', coll_row(cat_id).refresh_error)
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id), state=DYNAMIC_IN).count(), 3)
        self.assertEqual(len(self.lines(cat_id)), 1)

    def test_a_refused_refresh_records_what_it_waits_for_and_changes_nothing(self):
        cat_id = self.make()
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        ticket = admission.try_start(admission.KIND_SYNC, 'Account 1')
        self.addCleanup(admission.release, ticket)
        with mock.patch('app.scheduler.queue_output_categories_refresh') as queued:
            outcome = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')
        self.assertIsInstance(outcome, admission.Refusal)
        queued.assert_called_once()
        db.session.remove()
        self.assertEqual(coll_row(cat_id).refresh_waiting, 'an account sync')
        self.assertEqual(self.member(cat_id, 'Drama').state, DYNAMIC_IN)
        admission.release(ticket)
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        db.session.remove()
        self.assertIsNone(coll_row(cat_id).refresh_waiting)
        self.assertEqual(self.member(cat_id, 'Drama').state, DYNAMIC_NO_MATCH)

    def test_the_ticket_is_released_when_a_refresh_raises(self):
        cat_id = self.make()
        with mock.patch('app.channel_collections._refresh_one', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertNotIn(admission.KIND_OUTPUT_CATEGORIES, admission.active_kinds())

    def test_a_tag_or_group_rename_follows_into_the_stored_search(self):
        cat_id = self.make(params='f.tag=Old')
        self.assertEqual(cc.rename_in_searches('tag', 'Old', 'New'), 1)
        db.session.commit()
        state = cc.parse_search(coll_row(cat_id).search_params)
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

    def test_the_categorys_page_lists_them_in_the_order_a_player_gets(self):
        """dev/docs/BUGS.md 2026-12-30: the page sorted by the provider's bare name, a player's
        list by the name it is sent with leading marks skipped."""
        from app import output_arrangement_view
        from app.database import ProviderChannel
        cat_id = self.make()
        db.session.get(Channel, self.ids['Drama']).name = '| US | Aardvark'
        named = db.session.get(ProviderChannel, self.pc('Action'))
        named.name, named.named_by_lineup_id = 'Zed Feature', 1
        for name, score in (('Cinema', 40), ('Action', 90)):
            db.session.get(Channel, self.ids[name]).health_score = score
        db.session.commit()
        for sort, direction in (('name', 1), ('name', -1), (OUTPUT_SORT_SCORE, -1), (OUTPUT_SORT_ADDED, 1)):
            dc.set_sort(cat_id, sort, direction)
            db.session.remove()
            with self.t.app.test_request_context():
                page = output_arrangement_view.category_context(feed_cfg_now(), cat_id)
            shown = [it['name'] for it in page['boot']['items']]
            self.assertEqual(shown, [s['name'] for s in self.streams() if s['category_id'] == str(cat_id)],
                             (sort, direction))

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

    def test_move_to_adds_a_channel_to_its_collection_and_nothing_moves_out_of_it(self):
        """dev/changelog/2262: "Move to", into a category built on a collection, adds the channel
        to the collection by hand, and the channel stays in the category it arrived in too."""
        cat_id = self.make()
        item = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_DYNAMIC, item_id=cat_id).one()
        news = OutputItem.query.filter_by(item_id=feed.feed_id_of(db.session.get(Channel, self.ids['News']))).one()
        news_id, home_id = news.id, news.category_id
        with self.assertRaises(output_arrangement.Refused):
            output_arrangement.move_item(item.id, home_id, output_arrangement.PLACE_BOTTOM)
        with self.assertRaises(output_arrangement.Refused) as per_login:
            output_arrangement.move_item(news_id, cat_id, output_arrangement.PLACE_BOTTOM, login_id=self.login_id)
        self.assertIn('same for every login', per_login.exception.message)
        with self.assertRaises(output_arrangement.Refused):
            output_arrangement.rename_item(item.id, 'Anything')
        done = output_arrangement.move_item(news_id, cat_id, output_arrangement.PLACE_BOTTOM)
        self.assertEqual((done['added'], done['already'], done['collection']), (True, False, 'Films'))
        db.session.remove()
        self.assertEqual(db.session.get(OutputItem, news_id).category_id, home_id)
        self.assertIsNotNone(self.member(cat_id, 'News').added_at)
        streams = [(s['name'], s['category_id']) for s in self.streams() if s['name'] == 'News']
        self.assertEqual(sorted(streams), sorted([('News', str(home_id)), ('News', str(cat_id))]))
        again = output_arrangement.move_item(news_id, cat_id, output_arrangement.PLACE_BOTTOM)
        self.assertTrue(again['already'])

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
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id), state=DYNAMIC_IN).count(), 4)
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
        cc.refresh([dc.owner_of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        cc.refresh([dc.owner_of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)     # and now it does not match either
        db.session.remove()
        self.assertEqual(feed.head_status(fid, None, self.login), 409)
        # The other way round: dropped by the search, a list without it, then left out.
        fid = self.feed_id(self.cat_id, 'Action')
        db.session.get(Channel, self.ids['Action']).category_name = 'Series'
        db.session.commit()
        cc.refresh([dc.owner_of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        done = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)[dc.owner_of_category(cat_id)]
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
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id)).count(), 2)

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

    def _merged(self, answers, onto):
        """Action's row carried onto Cinema's, each first given `answers` / `onto`
        ({column: hours ago}). Returns the row kept."""
        cat_id = self.make()
        now = datetime.utcnow()
        for name, given in (('Action', answers), ('Cinema', onto)):
            member = self.member(cat_id, name)
            for column, hours in given.items():
                setattr(member, column, now - timedelta(hours=hours))
            db.session.commit()
        cc.carry_member(self.pc('Action'), self.pc('Cinema'))
        db.session.commit()
        db.session.remove()
        return self.member(cat_id, 'Cinema')

    def test_an_answer_on_the_row_that_goes_is_carried_to_the_one_kept(self):
        """dev/docs/BUGS.md 2026-12-25 (added by hand, then merged): every answer of the
        person's on the row that went was lost."""
        kept = self._merged({'added_at': 2, 'check_off_at': 1, 'output_off_at': 1}, {})
        self.assertIsNotNone(kept.added_at)
        self.assertIsNone(kept.left_out_at)
        self.assertIsNotNone(kept.check_off_at)
        self.assertIsNotNone(kept.output_off_at)

    def test_the_newest_of_added_and_left_out_wins(self):
        self.assertIsNone(self._merged({'added_at': 1}, {'left_out_at': 5}).left_out_at)

    def test_a_newer_left_out_wins_and_keeps_the_added_under_it(self):
        kept = self._merged({'left_out_at': 1}, {'added_at': 5})
        self.assertIsNotNone(kept.left_out_at)
        self.assertIsNotNone(kept.added_at)

    def test_an_older_answer_on_the_row_that_goes_changes_nothing(self):
        kept = self._merged({'left_out_at': 5}, {'added_at': 1})
        self.assertIsNone(kept.left_out_at)

    def test_putting_back_a_channel_you_added_is_the_newer_answer(self):
        cat_id = self.make()
        member = self.member(cat_id, 'Action')
        member.added_at = datetime.utcnow() - timedelta(days=9)
        db.session.commit()
        member_id = member.id
        cc.set_left_out(member_id, True)
        cc.set_left_out(member_id, False)
        db.session.remove()
        self.assertGreater(db.session.get(OutputDynamicMember, member_id).added_at,
                           datetime.utcnow() - timedelta(minutes=5))

    def test_deleting_the_category_takes_the_collection_off_the_output_and_keeps_it(self):
        """dev/changelog/2262: the category's own rows go (its settings, its item, each
        channel's On the output answer); the collection, its channels with their ids, its
        history and its health check stay."""
        from app.database import ChannelCollection, OnDemandTestJob
        cat_id = self.make()
        collection_id = coll_of(cat_id)
        fid = self.feed_id(cat_id, 'Drama')
        member_ids = sorted(m.id for m in OutputDynamicMember.query.filter_by(collection_id=collection_id))
        lines = len(self.lines(cat_id))
        job_id = dc.check_job(cat_id).id
        dc.set_output_off(self.member(cat_id, 'Action').id, True)
        self.assertEqual(sorted(self.names()), ['Cinema', 'Drama', 'News'])
        output_arrangement.rename_category(cat_id, 'Mine', login_id=self.login_id)
        done = output_arrangement.delete_category(cat_id)
        self.assertEqual(done['channels'], 2)
        db.session.remove()
        self.assertIsNone(db.session.get(OutputCategory, cat_id))
        self.assertEqual(OutputDynamicCategory.query.count(), 0)
        self.assertEqual(OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_DYNAMIC).count(), 0)
        self.assertIsNotNone(db.session.get(ChannelCollection, collection_id))
        kept = OutputDynamicMember.query.filter_by(collection_id=collection_id).all()
        self.assertEqual(sorted(m.id for m in kept), member_ids)
        self.assertTrue(all(m.output_off_at is None for m in kept))
        self.assertEqual(OutputCategoryChange.query.filter_by(collection_id=collection_id).count(), lines)
        self.assertEqual(db.session.get(OnDemandTestJob, job_id).collection_id, collection_id)
        self.assertEqual(self.names(), ['News'])
        self.assertIsNone(feed.resolve_play(fid))
        # On the output again, every channel is sent under the id it had.
        again = dc.put_on_output(collection_id)['id']
        db.session.remove()
        self.assertEqual(feed.feed_id_for_dynamic(member_ids[0]) in [s['stream_id'] for s in self.streams()], True)
        self.assertEqual(sorted(self.names()), ['Action', 'Cinema', 'Drama', 'News'])
        self.assertEqual(coll_of(again), collection_id)


class PageTests(_Case):
    """The routes and the two pages, for a category built on a channel collection."""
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
        """dev/changelog/2262: New category picks a channel collection; with no name the
        category takes the collection's and follows it."""
        collection_id = cc.make_collection('Films', MOVIES)['id']
        res = self.post('/categories', collection_id=collection_id)
        self.assertEqual(res.status_code, 200, res.get_json())
        body = res.get_json()
        self.assertEqual((body['name'], body['follows'], body['collection_id']), ('Films', True, collection_id))
        self.assertEqual(body['url'], f"/iptv-output/arrange/{body['id']}")
        self.assertEqual(sorted(self.names()), ['Action', 'Cinema', 'Drama', 'News'])
        again = self.post('/categories', collection_id=collection_id)
        self.assertEqual(again.status_code, 409)
        self.assertIn('already on the IPTV output', again.get_json()['error'])
        self.assertEqual(self.post('/categories', collection_id=999999).status_code, 404)
        self.assertEqual(self.post('/categories', collection_id='1').status_code, 400)
        other = cc.make_collection('Other', MOVIES)['id']
        clash = self.post('/categories', collection_id=other, name='Films')
        self.assertEqual(clash.status_code, 409)
        own = self.post('/categories', collection_id=other, name='Second films')
        self.assertEqual((own.get_json()['name'], own.get_json()['follows']), ('Second films', False))

    def test_the_list_page_draws_it_as_a_row_with_what_it_sends(self):
        cat_id = self.make()
        cc.set_left_out(self.member(cat_id, 'Action').id, True)
        dc.set_output_off(self.member(cat_id, 'Drama').id, True)
        html = self.client.get('/iptv-output/arrange').get_data(as_text=True)
        self.assertIn(f'data-cat="{cat_id}"', html)
        self.assertIn('data-dynamic="1"', html)
        self.assertIn('data-collection="Films"', html)
        self.assertIn('data-follows="1"', html)
        self.assertIn('1 channel', html)
        self.assertIn('From a channel collection', html)
        self.assertIn('1 turned off for players on this page', self.boot(cat_id)[1])
        self.assertIn('Take off the IPTV output', html)

    def test_its_page_lists_every_channel_the_search_matched_with_its_status(self):
        cat_id = self.make()
        cc.set_left_out(self.member(cat_id, 'Action').id, True)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        news = self.ids['News']
        cc.add_channels(dc.owner_of_category(cat_id), [news])
        dc.set_output_off(self.member(cat_id, 'News').id, True)
        boot, html = self.boot(cat_id)
        self.assertTrue(boot['category']['dynamic'])
        rows = {r['name']: r for r in boot['items']}
        # What the collection left out or no longer finds is the collection's page's to show.
        self.assertEqual({n: r['status'] for n, r in rows.items()}, {'Cinema': 'in', 'News': 'off'})
        self.assertEqual(boot['items'][0]['name'], 'Cinema')
        self.assertEqual(rows['Cinema']['num'], '2')
        self.assertEqual(rows['News']['member'], self.member(cat_id, 'News').id)
        self.assertEqual((rows['Cinema']['out_off'], rows['News']['out_off']), (False, True))
        self.assertEqual(rows['Cinema']['id'], 0)
        self.assertEqual(set(boot['status_words']) >= {'in', 'off', 'under', 'waiting'}, True)
        self.assertNotIn('leftout', boot['status_words'])
        self.assertEqual([k for k, _w in boot['item_sort']['keys']], ['name', 'added', 'score'])
        self.assertIn('Where its channels come from', html)
        self.assertIn(f'href="/channel-collections/{coll_of(cat_id)}"', html)
        self.assertIn('filled by a search', html)
        self.assertNotIn('outcat=', html)
        self.assertNotIn('id="ct-history"', html)
        self.assertEqual(boot['columns_pref'], 'iptv_output_dynamic_columns')

    def test_its_page_says_when_its_refresh_waits_or_its_search_cannot_run(self):
        cat_id = self.make()
        coll_row(cat_id).refresh_waiting = 'an account sync'
        db.session.commit()
        self.assertIn('Waiting to refresh: an account sync is running', self.boot(cat_id)[1])
        coll = coll_row(cat_id)
        coll.search_params, coll.refresh_waiting = 'f.nosuchdimension=1', None
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        html = self.boot(cat_id)[1]
        self.assertIn("Its channel collection's search could not be run", html)
        self.assertIn(f'/channel-collections/{coll_of(cat_id)}?tab=settings', html)

    def test_the_sort_route_sets_a_dynamic_categorys_own_sort(self):
        cat_id = self.make()
        res = self.post(f'/categories/{cat_id}/sort', sort='name', dir=-1)
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(self.names()[1:], ['Drama', 'Cinema', 'Action'])
        self.assertEqual(self.post(f'/categories/{cat_id}/sort', sort='manual').status_code, 400)
        self.assertEqual(self.post(f'/categories/{cat_id}/sort', sort='name', login=self.login_id).status_code, 409)

    def test_the_on_the_output_switch_is_the_categorys_and_no_refresh_writes_it(self):
        """dev/changelog/2262 (DESIGN-collections.md D20): off, players stop getting the
        channel from this category; it stays in the collection, and a refresh leaves the answer
        alone. The routes that changed what is in it are the collection's now."""
        cat_id = self.make()
        member_id = self.member(cat_id, 'Action').id
        res = self.post(f'/members/{member_id}/on-output', on=False)
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertNotIn('Action', self.names())
        # Refused at once, whatever list the player has: a person turned it off.
        self.assertIn('turned off', dc.why_not_sent(member_id, datetime.utcnow() - timedelta(hours=1)).lower())
        self.assertTrue(dc.why_not_sent(member_id, None))
        member = self.member(cat_id, 'Action')
        self.assertEqual((member.state, member.left_out_at), (DYNAMIC_IN, None))
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertIsNotNone(self.member(cat_id, 'Action').output_off_at)
        self.assertNotIn('Action', self.names())
        self.assertEqual(self.post(f'/members/{member_id}/on-output', on='yes').status_code, 400)
        self.assertEqual(self.post('/members/999999/on-output', on=False).status_code, 404)
        self.assertEqual(self.post(f'/members/{member_id}/on-output', on=True).status_code, 200)
        self.assertIn('Action', self.names())
        # A channel of a collection that is not on the output has no such switch.
        loose = cc.make_collection('Loose', MOVIES)['id']
        loose_member = OutputDynamicMember.query.filter_by(collection_id=loose).first().id
        self.assertEqual(self.post(f'/members/{loose_member}/on-output', on=False).status_code, 404)
        # Nothing moves on a switch (dev/changelog/2265): the page lists its channels in the
        # category's own sort, sent or not, so a row turned off keeps its place.
        before = [r['name'] for r in self.boot(cat_id)[0]['items']]
        self.assertEqual(before, ['Action', 'Cinema', 'Drama'])
        self.post(f'/members/{member_id}/on-output', on=False)
        rows = self.boot(cat_id)[0]['items']
        self.assertEqual([r['name'] for r in rows], before)
        self.assertEqual([r['num'] for r in rows], ['', '2', '3'])
        self.post(f'/categories/{cat_id}/sort', sort='name', dir=-1)
        self.assertEqual([r['name'] for r in self.boot(cat_id)[0]['items']], before[::-1])
        self.post(f'/members/{member_id}/on-output', on=True)
        for gone in (f'/members/{member_id}/left-out', f'/categories/{cat_id}/refresh',
                     f'/categories/{cat_id}/search', f'/categories/{cat_id}/groups'):
            self.assertEqual(self.post(gone).status_code, 404, gone)

    def test_the_delete_route_deletes_it_and_a_members_switch_is_refused(self):
        cat_id = self.make()
        fid = self.feed_id(cat_id, 'Cinema')
        res = self.client.post(f'/api/iptv-output/rows/{fid}', json={'on': False})
        self.assertEqual(res.status_code, 400)
        res = self.post(f'/categories/{cat_id}/delete', to='home')
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(res.get_json()['channels'], 3)
        self.assertEqual(self.client.get(f'/iptv-output/arrange/{cat_id}').status_code, 404)

    def test_an_old_category_errand_address_goes_to_the_collections_errand(self):
        """dev/changelog/2262: Search's category errand is gone; a saved link to it lands on
        the same search as the collection's errand, or on the plain search."""
        cat_id = self.make()
        res = self.client.get(f'/channels?outcat={cat_id}&{MOVIES}')
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.headers['Location'].endswith(f'/channels?f.cat=Movies&coll={coll_of(cat_id)}'))
        for value in ('999999', 'new', 'x'):
            res = self.client.get(f'/channels?outcat={value}&{MOVIES}')
            self.assertEqual(res.status_code, 302)
            self.assertTrue(res.headers['Location'].endswith('/channels?f.cat=Movies'), res.headers['Location'])
        html = self.client.get(f'/channels?{MOVIES}').get_data(as_text=True)
        self.assertNotIn('outcat', html)
        self.assertIn('Also put it on the IPTV output', open(
            os.path.join(REPO, 'static', 'js', 'channel-search.js'), encoding='utf-8').read())
        from app.channel_search import SearchState
        from werkzeug.datastructures import MultiDict
        state = SearchState.from_params(MultiDict([('outcat', 'new')]))
        self.assertNotIn(('outcat', 'new'), state.to_params())


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_dynamic_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class PageScriptTests(_Case):
    """The category's page in jsdom (tests/support/iptv_output_dynamic_page.mjs): Cinema is
    sent, Action is turned off for players on this page, Drama left the collection and is the
    collection's page's to show (dev/changelog/2262)."""

    def setUp(self):
        super().setUp()
        self.cat_id = self.make()
        self.members = {n: self.member(self.cat_id, n).id for n in ('Cinema', 'Action', 'Drama')}
        dc.set_output_off(self.members['Action'], True)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([dc.owner_of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        # Taking it off ends by going to the list, which jsdom reports as navigation it does not do.
        self.assertEqual([e for e in obs['errors'] if 'navigation' not in e], [])
        self.assertEqual(obs['heads'], ['#', '', 'Channel', 'Status', 'On the output', 'Score', 'Format', 'Last checked',
                                        'Account', 'Since', ''])
        # In the category's own sort, by name: Action, turned off, keeps its place with no number.
        self.assertEqual(obs['names'], ['Action', 'Cinema'])
        self.assertEqual(obs['statuses'], ['Off', 'Included'])
        self.assertEqual(obs['numbers'], ['-', '2'])
        # No arrows: its sort orders it. A switch per channel, the category's own answer.
        self.assertEqual(obs['arrows'], 0)
        self.assertEqual(obs['switches'], [[self.members['Action'], False, False], [self.members['Cinema'], True, False]])
        self.assertEqual(obs['menu_on'], ['Turn off for players', 'Preview'])
        self.assertEqual(obs['menu_off'], ['Turn on for players', 'Preview'])
        self.assertEqual(obs['tabs'], ['channels', 'settings'])
        self.assertEqual((obs['panel_first'], obs['panel_settings'], obs['panel_back']),
                         (['channels'], ['settings'], ['channels']))
        self.assertIn('tab=settings', obs['settings_address'])
        self.assertIn('Films, 2 channels, filled by a search', obs['source_card'])
        self.assertIn('Open the channel collection', obs['source_card'])
        api = '/api/iptv-output/arrange'
        self.assertEqual(obs['turn_off'], [{'method': 'POST', 'path': f"{api}/members/{self.members['Cinema']}/on-output",
                                            'body': {'on': False}}])
        self.assertIn('It stays in the channel collection', obs['turn_off_toast'])
        self.assertEqual(obs['turn_on'], [{'method': 'POST', 'path': f"{api}/members/{self.members['Action']}/on-output",
                                           'body': {'on': True}}])
        self.assertEqual(obs['preview'], [{'method': 'PREVIEW', 'path': f"channel:{self.ids['Cinema']}", 'body': None}])
        # The bar's dialog (17.7, dev/changelog/1871).
        self.assertIn('Score at least', obs['bar_dialog'])
        self.assertEqual(obs['bar_saved'], [{'method': 'POST', 'path': f'{api}/categories/{self.cat_id}/bar',
                                             'body': {'alive': True, 'min_score': 60, 'min_height': 1080}}])
        self.assertEqual(obs['bar_toast'], 'The bar is saved: 0 now sent, 2 no longer sent.')
        self.assertTrue(obs['bar_dialog_closed'])
        self.assertEqual(obs['bar_bad'], [])
        self.assertIn('whole number from 0 to 100', obs['bar_bad_toast'])
        # Rename is one field (D12): it starts the same as the collection, greyed.
        self.assertIn('it follows a rename of the collection', obs['name_dialog'])
        self.assertEqual(obs['name_starts'], ['match', 'Films', True])
        self.assertFalse(obs['name_freed'])
        self.assertEqual(obs['name_empty'], [])
        self.assertEqual(obs['name_own'], [{'method': 'POST', 'path': f'{api}/categories/{self.cat_id}/name',
                                            'body': {'name': 'Movie night'}}])
        self.assertEqual(obs['name_follows'], [{'method': 'POST', 'path': f'{api}/categories/{self.cat_id}/name',
                                                'body': {'follows': True}}])
        self.assertIn('The channel collection Films, its channels and its health check stay as they are',
                      obs['delete_text'])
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
        cc.refresh([dc.owner_of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC, 'the sync of account 1')
        self.first, self.second = self.lines(self.cat_id)
        self.first_id, self.second_id = self.first.id, self.second.id

    def found(self, change_id, kind):
        from werkzeug.datastructures import MultiDict
        from app.channel_search import SearchState, catchange_url_params, search
        state = SearchState.from_params(MultiDict(catchange_url_params(change_id, kind)))
        return sorted(ch.name for ch in search(state, want_counts=False, want_facets=False).rows)

    def test_the_collections_page_lists_each_change_with_a_link_per_count(self):
        """dev/changelog/2262: the history is the collection's, on its page; the category's
        page links there and draws no history of its own."""
        html = self.client.get(f'/channel-collections/{coll_of(self.cat_id)}?tab=history').get_data(as_text=True)
        self.assertIn('id="cl-history"', html)
        self.assertIn(f'data-change="{self.second_id}"', html)
        self.assertIn('>1 left</a>', html)
        self.assertIn('>3 joined</a>', html)
        self.assertIn('after the sync of account 1', html)
        self.assertIn(f'f.catchange={self.second_id}.left', html)
        page = self.client.get(f'/iptv-output/arrange/{self.cat_id}').get_data(as_text=True)
        self.assertNotIn('id="ct-history"', page)
        self.assertIn(f'/channel-collections/{coll_of(self.cat_id)}?tab=history', page)

    def test_a_count_links_to_a_search_of_exactly_those_channels(self):
        self.assertEqual(self.found(self.first_id, DYNAMIC_CHANGE_JOINED), ['Action', 'Cinema', 'Drama'])
        self.assertEqual(self.found(self.second_id, DYNAMIC_CHANGE_LEFT), ['Drama'])
        self.assertEqual(self.found(self.second_id, DYNAMIC_CHANGE_JOINED), [])
        self.assertEqual(self.found(999999, DYNAMIC_CHANGE_LEFT), [])

    def test_the_link_finds_a_channel_that_left_because_it_was_hidden(self):
        db.session.get(Channel, self.ids['Cinema']).hidden = True
        db.session.commit()
        cc.refresh([dc.owner_of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        body = self.client.get(f'/api/channel-collections/changes/{self.second_id}').get_json()
        self.assertEqual(body['rows'], [{'name': 'Drama', 'kind': DYNAMIC_CHANGE_LEFT, 'reason': cc.REASON_NO_MATCH,
                                         'label': 'Left', 'group': False}])
        self.assertEqual(self.client.get('/api/channel-collections/changes/999999').status_code, 404)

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
        cc.refresh([dc.owner_of_category(self.cat_id)], DYNAMIC_TRIGGER_SYNC)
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
        self.assertIn('3 channels from its channel collection', mine[0]['league'])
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
        state = cc.parse_search(coll_row(cat_id).search_params)
        self.assertEqual(state.filter_for('group').values, ('New',))
        self.assertIn("rename_in_searches('tag', tag.name, values['name'])",
                      open(os.path.join(REPO, 'app', 'routes', 'tags.py'), encoding='utf-8').read())

    def test_replacing_a_channel_carries_its_row(self):
        import inspect
        from app import channel_successors
        source = inspect.getsource(channel_successors.replace)
        self.assertIn('carry_member(old.provider_channel_id, new.provider_channel_id)', source)
        self.assertLess(source.index('_move_memberships('), source.index('carry_member('))


# The four tables as a database at schema version 200 holds them, from a real one.
_BEFORE_201 = """
CREATE TABLE output_categories (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(100),
    source_name VARCHAR(255), origin VARCHAR(16), created_at DATETIME, changed_at DATETIME);
CREATE TABLE channel_collections (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(255) NOT NULL,
    search_params TEXT, refreshed_at DATETIME, refresh_trigger VARCHAR(16), refresh_waiting VARCHAR(255),
    refresh_error VARCHAR(255), created_at DATETIME NOT NULL, changed_at DATETIME, delete_at DATETIME);
CREATE TABLE channel_groups (id INTEGER NOT NULL PRIMARY KEY);
CREATE TABLE health_check_profiles (id INTEGER NOT NULL PRIMARY KEY);
INSERT INTO channel_groups (id) VALUES (12);
CREATE TABLE channel_tests (id INTEGER NOT NULL PRIMARY KEY, job_id INTEGER REFERENCES on_demand_test_jobs (id));
CREATE TABLE output_category_change_rows (id INTEGER NOT NULL PRIMARY KEY,
    change_id INTEGER NOT NULL REFERENCES output_category_changes (id), name VARCHAR(255));
CREATE TABLE on_demand_test_jobs (id INTEGER NOT NULL, name VARCHAR(512) NOT NULL, is_system BOOLEAN DEFAULT 0 NOT NULL,
    status VARCHAR(32) NOT NULL, created_at DATETIME, scheduled_start_time DATETIME, completed_at DATETIME,
    recurring BOOLEAN DEFAULT 0 NOT NULL, recur_day INTEGER, recur_hour INTEGER, recur_minute INTEGER,
    recur_paused BOOLEAN DEFAULT 0 NOT NULL, status_before_schedule VARCHAR(32),
    recur_use_window BOOLEAN DEFAULT 0 NOT NULL, last_full_run_at DATETIME, window_skip_until DATETIME,
    group_id INTEGER, scheduler_job_id VARCHAR(255), profile_id INTEGER,
    output_category_id INTEGER REFERENCES output_categories (id),
    collection_id INTEGER REFERENCES channel_collections (id), PRIMARY KEY (id));
CREATE UNIQUE INDEX uq_on_demand_test_jobs_group ON on_demand_test_jobs (group_id);
CREATE UNIQUE INDEX uq_on_demand_test_jobs_output_category ON on_demand_test_jobs (output_category_id);
CREATE UNIQUE INDEX uq_on_demand_test_jobs_collection ON on_demand_test_jobs (collection_id);
CREATE TABLE output_dynamic_categories (id INTEGER NOT NULL, category_id INTEGER NOT NULL,
    search_params TEXT NOT NULL, bar_alive BOOLEAN DEFAULT 0 NOT NULL, bar_min_score INTEGER,
    bar_min_height INTEGER, sort VARCHAR(16) DEFAULT 'name' NOT NULL, sort_dir INTEGER DEFAULT 1 NOT NULL,
    refreshed_at DATETIME, refresh_trigger VARCHAR(16), refresh_waiting VARCHAR(255),
    refresh_error VARCHAR(255), PRIMARY KEY (id), UNIQUE (category_id),
    FOREIGN KEY(category_id) REFERENCES output_categories (id));
CREATE TABLE output_dynamic_members (id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    category_id INTEGER REFERENCES output_categories (id),
    collection_id INTEGER REFERENCES channel_collections (id), provider_channel_id INTEGER, group_id INTEGER,
    state VARCHAR(16) NOT NULL, reason VARCHAR(255), state_since DATETIME NOT NULL,
    first_matched_at DATETIME NOT NULL, last_matched_at DATETIME, left_out_at DATETIME,
    sent BOOLEAN NOT NULL DEFAULT 0, added_at DATETIME, check_off_at DATETIME,
    CONSTRAINT uq_output_dynamic_member_provider_channel UNIQUE (category_id, provider_channel_id),
    CONSTRAINT uq_output_dynamic_member_group UNIQUE (category_id, group_id),
    CONSTRAINT uq_collection_member_provider_channel UNIQUE (collection_id, provider_channel_id),
    CONSTRAINT uq_collection_member_group UNIQUE (collection_id, group_id));
CREATE INDEX ix_output_dynamic_members_provider_channel ON output_dynamic_members (provider_channel_id);
CREATE TABLE output_category_changes (id INTEGER NOT NULL PRIMARY KEY,
    category_id INTEGER REFERENCES output_categories (id),
    collection_id INTEGER REFERENCES channel_collections (id), at DATETIME NOT NULL,
    "trigger" VARCHAR(16) NOT NULL, trigger_label VARCHAR(255), joined INTEGER NOT NULL DEFAULT 0,
    "left" INTEGER NOT NULL DEFAULT 0, new_waiting INTEGER NOT NULL DEFAULT 0,
    no_longer_match INTEGER NOT NULL DEFAULT 0);
CREATE INDEX ix_output_category_changes_category_at ON output_category_changes (category_id, at);
CREATE INDEX ix_output_category_changes_collection_at ON output_category_changes (collection_id, at);
"""


class MigrationTests(unittest.TestCase):
    """Migration 201 (dev/changelog/2262): a category a search filled becomes a channel
    collection put on the output. Nothing is copied row by row into a new id: a member's id is
    a feed id an IPTV player has cached, so every id and the AUTOINCREMENT mark are pinned."""
    T = '2026-12-01 00:00:00'

    def build(self, tmp):
        conn = sqlite3.connect(os.path.join(tmp, 'm.db'))
        cur = conn.cursor()
        cur.executescript(_BEFORE_201)
        t = self.T
        cur.executemany('INSERT INTO output_categories (id, name, source_name, origin, created_at) VALUES (?, ?, ?, ?, ?)',
                        [(3, 'Films', None, 'dynamic', t), (4, 'Sports', None, 'dynamic', t), (5, 'By hand', None, 'made', t)])
        # A collection of its own already called Sports, with a member, a line and a check.
        cur.execute("INSERT INTO channel_collections (id, name, search_params, created_at) VALUES (7, 'sports', 'q=a', ?)", (t,))
        cur.executemany('INSERT INTO output_dynamic_categories (id, category_id, search_params, bar_alive, bar_min_score, '
                        'sort, sort_dir, refreshed_at, refresh_trigger, refresh_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        [(1, 3, 'f.cat=Movies', 1, 60, 'score', -1, t, 'sync', None),
                         (2, 4, 'f.cat=Sports', 0, None, 'name', 1, None, None, 'broken'),
                         (3, 99, 'f.cat=Gone', 0, None, 'name', 1, None, None, None)])
        cur.executemany('INSERT INTO output_dynamic_members (id, category_id, collection_id, provider_channel_id, group_id, '
                        'state, state_since, first_matched_at, left_out_at, sent, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        [(5, 3, None, 100, None, 'in', t, t, None, 1, None),
                         (9, 3, None, 101, None, 'in', t, t, t, 0, None),
                         (11, 3, None, None, 40, 'under_bar', t, t, None, 0, t),
                         (12, 4, None, 100, None, 'in', t, t, None, 1, None),
                         (13, None, 7, 100, None, 'in', t, t, None, 1, None),
                         (14, 99, None, 100, None, 'in', t, t, None, 1, None),
                         (15, 77, None, 100, None, 'in', t, t, None, 1, None)])
        # The next id it would hand out is past a deleted row's: never reused.
        cur.execute("UPDATE sqlite_sequence SET seq = 40 WHERE name = 'output_dynamic_members'")
        cur.executemany('INSERT INTO output_category_changes (id, category_id, collection_id, at, "trigger", joined) '
                        'VALUES (?, ?, ?, ?, ?, ?)', [(1, 3, None, t, 'made', 3), (2, None, 7, t, 'made', 1),
                                                      (3, 77, None, t, 'made', 1)])
        cur.executemany('INSERT INTO output_category_change_rows (id, change_id, name) VALUES (?, ?, ?)',
                        [(1, 1, 'Cinema'), (2, 2, 'Game'), (3, 3, 'Stray')])
        cur.executemany('INSERT INTO on_demand_test_jobs (id, name, status, recurring, output_category_id, collection_id, '
                        'group_id) VALUES (?, ?, ?, 1, ?, ?, ?)',
                        [(2, 'Films - health check', 'SCHEDULED', 3, None, None), (3, 'Sports', 'SCHEDULED', 4, None, None),
                         (4, 'sports', 'QUEUED', None, 7, None), (5, 'A group', 'QUEUED', None, None, 12),
                         (6, 'Plain', 'COMPLETED', None, None, None)])
        cur.execute('INSERT INTO channel_tests (id, job_id) VALUES (1, 2)')
        conn.commit()
        return conn, cur

    def test_migration_201_moves_each_category_onto_a_collection_and_keeps_every_id(self):
        from app.migrations import _m201_categories_on_collections
        with tempfile.TemporaryDirectory() as tmp:
            conn, cur = self.build(tmp)
            q = lambda sql: cur.execute(sql).fetchall()   # noqa: E731
            others = q("SELECT name, sql FROM sqlite_master WHERE tbl_name IN "
                       "('output_categories', 'channel_tests', 'output_category_change_rows') ORDER BY name")
            _m201_categories_on_collections(conn, cur)
            first = q('SELECT name, sql FROM sqlite_master ORDER BY name')
            _m201_categories_on_collections(conn, cur)
            self.assertEqual(q('SELECT name, sql FROM sqlite_master ORDER BY name'), first)
            colls = dict(q('SELECT name, id FROM channel_collections'))
            # Settings with no category beside them are unreachable: they and their rows go.
            self.assertEqual(sorted(colls), ['Films', 'Sports (IPTV output)', 'sports'])
            films, sports = colls['Films'], colls['Sports (IPTV output)']
            self.assertEqual(q(f'SELECT search_params, refresh_trigger, refreshed_at FROM channel_collections WHERE id = {films}'),
                             [('f.cat=Movies', 'sync', self.T)])
            self.assertEqual(q(f'SELECT refresh_error FROM channel_collections WHERE id = {sports}'), [('broken',)])
            # Every member keeps its id, its facts and its answers; the stray one is gone.
            self.assertEqual(q('SELECT id, collection_id, provider_channel_id, group_id, state, sent, left_out_at, added_at, '
                               'output_off_at FROM output_dynamic_members ORDER BY id'),
                             [(5, films, 100, None, 'in', 1, None, None, None),
                              (9, films, 101, None, 'in', 0, self.T, None, None),
                              (11, films, None, 40, 'under_bar', 0, None, self.T, None),
                              (12, sports, 100, None, 'in', 1, None, None, None),
                              (13, 7, 100, None, 'in', 1, None, None, None)])
            self.assertEqual(q("SELECT seq FROM sqlite_sequence WHERE name = 'output_dynamic_members'"), [(40,)])
            self.assertIn('AUTOINCREMENT', q("SELECT sql FROM sqlite_master WHERE name = 'output_dynamic_members'")[0][0])
            self.assertEqual(q('SELECT id, collection_id FROM output_category_changes ORDER BY id'), [(1, films), (2, 7)])
            self.assertEqual(q('SELECT id FROM output_category_change_rows ORDER BY id'), [(1,), (2,)])
            self.assertEqual(q('SELECT id, name, status, collection_id, group_id FROM on_demand_test_jobs ORDER BY id'),
                             [(2, 'Films - health check', 'SCHEDULED', films, None), (3, 'Sports', 'SCHEDULED', sports, None),
                              (4, 'sports', 'QUEUED', 7, None), (5, 'A group', 'QUEUED', None, 12),
                              (6, 'Plain', 'COMPLETED', None, None)])
            # The settings keep the bar and the sort; the one whose name was taken has a name of
            # its own, and the one with no category beside it is gone.
            self.assertEqual(q('SELECT id, category_id, collection_id, name_follows, bar_alive, bar_min_score, sort, sort_dir '
                               'FROM output_dynamic_categories ORDER BY id'),
                             [(1, 3, films, 1, 1, 60, 'score', -1), (2, 4, sports, 0, 0, None, 'name', 1)])
            for model in (OutputDynamicCategory, OutputDynamicMember, OutputCategoryChange):
                have = {r[1] for r in q(f'PRAGMA table_info({model.__tablename__})')}
                self.assertEqual(have, {c.name for c in model.__table__.columns}, model.__tablename__)
            jobs = {r[1] for r in q('PRAGMA table_info(on_demand_test_jobs)')}
            self.assertNotIn('output_category_id', jobs)
            indexes = {r[0] for r in q("SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'")}
            self.assertEqual(indexes, {'uq_on_demand_test_jobs_group', 'uq_on_demand_test_jobs_collection',
                                       'ix_output_dynamic_members_provider_channel',
                                       'ix_output_category_changes_collection_at',
                                       'uq_output_dynamic_categories_collection'})
            self.assertEqual(q("SELECT name FROM sqlite_master WHERE name LIKE '%m201%'"), [])
            self.assertEqual(q("SELECT name, sql FROM sqlite_master WHERE tbl_name IN "
                               "('output_categories', 'channel_tests', 'output_category_change_rows') ORDER BY name"), others)
            self.assertEqual(q('PRAGMA foreign_key_check'), [])
            conn.close()

    def test_migration_201_stopped_between_two_rebuilds_finishes_the_same(self):
        """Found by the fresh-context review (dev/changelog/2262): a stop after one table was
        rebuilt and before the next. The second run ends where an unbroken run does."""
        from app import migrations
        with tempfile.TemporaryDirectory() as whole, tempfile.TemporaryDirectory() as broken:
            conn, cur = self.build(whole)
            migrations._m201_categories_on_collections(conn, cur)
            want = [cur.execute(f'SELECT * FROM {t} ORDER BY id').fetchall() for t in
                    ('output_dynamic_members', 'output_category_changes', 'on_demand_test_jobs',
                     'output_dynamic_categories')]
            want_sql = cur.execute('SELECT name, sql FROM sqlite_master ORDER BY name').fetchall()
            conn.close()
            for stop_at in (1, 2, 3):
                where = os.path.join(broken, str(stop_at))
                os.makedirs(where)
                conn, cur = self.build(where)
                real, calls = migrations._rebuild_without_201, []

                def stopping(*args, _real=real, _calls=calls, _stop=stop_at):
                    _calls.append(1)
                    if len(_calls) == _stop:
                        raise RuntimeError('power cut')
                    return _real(*args)
                with mock.patch.object(migrations, '_rebuild_without_201', stopping):
                    with self.assertRaises(RuntimeError):
                        migrations._m201_categories_on_collections(conn, cur)
                conn.rollback()
                migrations._m201_categories_on_collections(conn, cur)
                got = [cur.execute(f'SELECT * FROM {t} ORDER BY id').fetchall() for t in
                       ('output_dynamic_members', 'output_category_changes', 'on_demand_test_jobs',
                        'output_dynamic_categories')]
                self.assertEqual(got, want, stop_at)
                self.assertEqual(cur.execute('SELECT name, sql FROM sqlite_master ORDER BY name').fetchall(),
                                 want_sql, stop_at)
                self.assertEqual(cur.execute("SELECT seq FROM sqlite_sequence WHERE name = 'output_dynamic_members'").fetchone(),
                                 (40,), stop_at)
                conn.close()

    def test_migration_201_picks_up_where_a_stopped_run_left_off(self):
        """One category moved and committed, then the process died before the next: the step
        runs again from the top and moves only what is left (dev/changelog/686)."""
        from app.migrations import _m201_categories_on_collections
        with tempfile.TemporaryDirectory() as tmp:
            conn, cur = self.build(tmp)
            cur.execute('ALTER TABLE output_dynamic_categories ADD COLUMN collection_id INTEGER REFERENCES channel_collections (id)')
            cur.execute("INSERT INTO channel_collections (id, name, search_params, created_at) VALUES (8, 'Films', 'f.cat=Movies', ?)",
                        (self.T,))
            cur.execute('UPDATE output_dynamic_members SET collection_id = 8, category_id = NULL WHERE category_id = 3')
            cur.execute('UPDATE output_category_changes SET collection_id = 8, category_id = NULL WHERE category_id = 3')
            cur.execute('UPDATE on_demand_test_jobs SET collection_id = 8, output_category_id = NULL WHERE output_category_id = 3')
            cur.execute('UPDATE output_dynamic_categories SET collection_id = 8 WHERE id = 1')
            conn.commit()
            _m201_categories_on_collections(conn, cur)
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM channel_collections WHERE name = 'Films'").fetchone()[0], 1)
            self.assertEqual(cur.execute('SELECT id, collection_id FROM output_dynamic_members WHERE id IN (5, 9, 11) ORDER BY id').fetchall(),
                             [(5, 8), (9, 8), (11, 8)])
            self.assertEqual(cur.execute('SELECT collection_id FROM output_dynamic_categories WHERE id = 1').fetchone(), (8,))
            self.assertEqual(cur.execute('SELECT COUNT(*) FROM output_dynamic_categories WHERE collection_id IS NULL').fetchone()[0], 0)
            conn.close()


if __name__ == '__main__':
    unittest.main()
