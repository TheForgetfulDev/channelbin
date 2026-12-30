"""A category of the owner's own on the IPTV output (dev/docs/DESIGN-collections.md D23, D24 and
11.4, app/output_listings.py): any mix of single channels, merged channels and channel collections,
the same channel in several categories, each place with a feed id of its own that never changes and
its own switch and name; how it follows a collection; ordering, moving and deleting; what a player
and a tune-in get; and teardown with a channel, a merged channel, a collection, a replacement and a
merge. No dev/docs/BUGS.md entry: a feature.
Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_own_categories
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_collections as cc  # noqa: E402

from tests.support.seed import make_channel  # noqa: E402
from tests.test_dynamic_categories import MOVIES, PASS, USER, delete_channels  # noqa: E402
from tests.test_dynamic_category_groups import _GroupCase  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, dynamic_categories as dc, migrations, output_arrangement as oa, output_listings as ol  # noqa: E402
from app.database import (DYNAMIC_TRIGGER_SYNC, OUTPUT_ITEM_ENTRY, OUTPUT_SORT_NAME, OUTPUT_SORT_SCORE,  # noqa: E402
                          Channel, ChannelGroup, OutputCategory, OutputCategoryBar, OutputEntry, OutputFeedLogin,
                          OutputItem, OutputListing, OutputLoginItem)


class _OwnCase(_GroupCase):
    """_GroupCase's channels and merged channels, a collection "Films" of the Movies search (Action,
    Cinema, Drama) that is not on the output, and an empty category "Sports" of the owner's own."""

    def setUp(self):
        super().setUp()
        self.films = cc.make_collection('Films', MOVIES)['id']
        self.cat_id = oa.make_category('Sports')['id']
        db.session.remove()

    def add(self, *names, groups=(), collections=(), to=None):
        done = ol.add(to or self.cat_id, [self.ids[n] for n in names], groups, collections)
        db.session.remove()
        return done

    def sent(self, cat_id=None):
        """[name] a player gets in the category, in order."""
        return [s['name'] for s in self.streams() if s['category_id'] == str(cat_id or self.cat_id)]

    def fids(self, cat_id=None):
        return {s['name']: s['stream_id'] for s in self.streams() if s['category_id'] == str(cat_id or self.cat_id)}

    def listing(self, name, cat_id=None):
        db.session.remove()
        return OutputListing.query.filter_by(category_id=cat_id or self.cat_id, provider_channel_id=self.pc(name)).first()

    def entry(self, name=None, collection=None, group=None, cat_id=None):
        db.session.remove()
        want = {'provider_channel_id': self.pc(name)} if name else (
            {'collection_id': collection} if collection else {'group_id': group})
        return OutputEntry.query.filter_by(category_id=cat_id or self.cat_id, **want).first()

    def item(self, **which):
        return OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_ENTRY, item_id=self.entry(**which).id).one()

    def member_of(self, name):
        from app.database import OutputDynamicMember
        db.session.remove()
        return OutputDynamicMember.query.filter_by(collection_id=self.films, provider_channel_id=self.pc(name)).one()

    def login(self):
        db.session.remove()
        return feed.feed_login_for(feed.feed_config(), USER, PASS)

    def head(self, fid):
        login = self.login()
        return feed.head_status(fid, None, login)

    def refused(self, fn, *args, **kw):
        with self.assertRaises(oa.Refused) as caught:
            fn(*args, **kw)
        db.session.remove()
        return caught.exception.message


class HoldsAnyMixTests(_OwnCase):
    def test_channels_merged_channels_and_a_collection_in_one_category(self):
        before = {s['name']: (s['stream_id'], s['category_id']) for s in self.streams()}
        done = self.add('Local 1', groups=[self.hbo_id], collections=[self.films])
        self.assertEqual((done['added'], done['already'], done['skipped']), (3, 0, 0))
        self.assertEqual(self.sent(), ['Local 1', 'HBO', 'Action', 'Cinema', 'Drama'])
        after = {s['name']: (s['stream_id'], s['category_id']) for s in self.streams()}
        self.assertEqual({n: after[n] for n in before}, before)

    def test_each_place_has_an_id_from_its_own_range(self):
        self.add('Local 1', groups=[self.hbo_id])
        fids = self.fids()
        self.assertEqual(feed.decode_feed_id(fids['Local 1']), (feed.KIND_LISTED, self.listing('Local 1').id))
        self.assertEqual(feed.decode_feed_id(fids['HBO'])[0], feed.KIND_LISTED_GROUP)
        self.assertEqual(feed.decode_feed_id(feed.LISTED_FEED_BASE - 1)[0], feed.KIND_SPORTS)
        self.assertEqual(feed.decode_feed_id(feed.UP_NEXT_FEED_BASE - 1)[0], feed.KIND_LISTED_GROUP)
        self.assertEqual(feed.decode_feed_id(feed.UP_NEXT_FEED_BASE)[0], feed.KIND_UP_NEXT)

    def test_a_channel_in_two_categories_is_two_places_and_stays_where_it_was(self):
        second = oa.make_category('Favorites')['id']
        self.add('News')
        self.add('News', to=second)
        found = [(s['category_id'], s['stream_id']) for s in self.streams() if s['name'] == 'News']
        self.assertEqual(len(found), 3)
        self.assertEqual(len({fid for _c, fid in found}), 3)
        ol.set_off(self.listing('News').id, True)
        self.assertEqual((self.sent(), self.sent(second)), ([], ['News']))

    def test_adding_what_is_there_changes_nothing(self):
        self.add('News', collections=[self.films])
        fids = self.fids()
        done = self.add('News', collections=[self.films])
        self.assertEqual((done['added'], done['already']), (0, 2))
        self.assertEqual(self.fids(), fids)

    def test_only_a_category_of_the_owners_own_takes_anything(self):
        dynamic = dc.put_on_output(self.films)['id']
        provider = OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(self.pc('News'))).one().category_id
        for cat_id in (dynamic, provider):
            self.assertIn('not a category you made', self.refused(ol.add, cat_id, [self.ids['Cinema']]))
        self.assertIn('no longer exists', self.refused(ol.add, self.cat_id, [999999]))
        self.assertEqual(OutputEntry.query.count(), 0)

    def test_a_collection_may_be_a_category_by_itself_and_sit_in_one_and_only_its_own_bar_holds_it(self):
        dynamic = dc.put_on_output(self.films)['id']
        self.add(collections=[self.films])
        own = self.fids(dynamic)
        self.assertFalse(set(own.values()) & set(self.fids().values()))
        # None of them has a check that passed, so that category's bar holds them all.
        dc.set_bar(dynamic, alive=True, min_score=None, min_height=None)
        self.assertEqual(self.sent(dynamic), [])
        self.assertEqual(self.sent(), ['Action', 'Cinema', 'Drama'])
        dc.set_bar(dynamic, alive=False, min_score=None, min_height=None)
        self.assertEqual(self.fids(dynamic), own)


class OnceInACategoryTests(_OwnCase):
    def test_by_hand_wins_its_place_and_the_id_is_the_same_either_way(self):
        self.add(collections=[self.films])
        fid = self.fids()['Cinema']
        self.add('Cinema')
        self.assertEqual(self.sent(), ['Action', 'Drama', 'Cinema'])
        self.assertEqual(self.fids()['Cinema'], fid)
        ol.take_out(self.entry('Cinema').id)
        self.assertEqual(self.sent(), ['Action', 'Cinema', 'Drama'])
        self.assertEqual(self.fids()['Cinema'], fid)

    def test_a_guide_row_moved_in_is_sent_and_the_same_channel_from_a_collection_is_not(self):
        self.add(collections=[cc.make_collection('News ones', 'f.cat=News')['id']])
        self.assertEqual(self.sent(), ['News'])
        guide = feed.feed_id_for_channel(self.pc('News'))
        item = OutputItem.query.filter_by(item_id=guide).one()
        oa.move_item(item.id, self.cat_id, oa.PLACE_TOP)
        self.assertEqual(self.fids(), {'News': guide})
        self.assertEqual(self.add('News')['already'], 1)
        # Switched off, it is not sent, so the place the collection gives it is.
        feed.set_on_output(feed.KIND_CHANNEL, self.pc('News'), False)
        db.session.commit()
        self.assertEqual(self.sent(), ['News'])
        self.assertNotEqual(self.fids()['News'], guide)

    def test_a_guide_row_is_not_moved_in_beside_the_same_channel_added_by_hand(self):
        self.add('News')
        item = OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(self.pc('News'))).one()
        self.assertIn('already in that category', self.refused(oa.move_item, item.id, self.cat_id, oa.PLACE_TOP))


class FollowsItsCollectionTests(_OwnCase):
    def setUp(self):
        super().setUp()
        self.add(collections=[self.films])

    def test_what_joins_comes_in_and_what_leaves_goes_and_comes_back_under_its_id(self):
        fid = self.fids()['Drama']
        make_channel(self.acct(), name='Western', category_name='Movies')
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.sent(), ['Action', 'Cinema', 'Western'])
        row = self.listing('Drama')
        self.assertEqual((row.entry_id, row.reason), (None, ol.REASON_NOT_HELD))
        db.session.get(Channel, self.ids['Drama']).category_name = 'Movies'
        db.session.commit()
        cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.fids()['Drama'], fid)
        self.assertIsNone(self.listing('Drama').left_at)

    def test_one_left_out_goes_at_once_even_when_the_refresh_has_to_wait(self):
        from unittest import mock
        with mock.patch.object(cc, 'refresh_now', return_value={'queued': True}):
            cc.set_left_out(self.member_of('Drama').id, True)
        self.assertEqual(self.sent(), ['Action', 'Cinema'])

    def test_a_players_older_list_keeps_playing_one_that_left_until_it_reloads(self):
        fid = self.fids()['Drama']
        cc.set_left_out(self.member_of('Drama').id, True)
        self.assertEqual(self.head(fid), 200)
        self.assertNotIn('Drama', self.sent())
        self.assertEqual(self.head(fid), 409)
        self.assertIn('no longer has it', ol.why_not_sent(self.listing('Drama').id, datetime.utcnow()))

    def test_one_turned_off_is_refused_at_once_and_a_refresh_leaves_the_switch(self):
        fid = self.fids()['Drama']
        done = ol.set_off(self.listing('Drama').id, True)
        self.assertEqual((done['feed_id'], done['moved']), (fid, True))
        self.assertEqual(self.head(fid), 409)
        cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.sent(), ['Action', 'Cinema'])
        ol.set_off(self.listing('Drama').id, False)
        self.assertEqual(self.fids()['Drama'], fid)
        self.assertEqual(self.head(fid), 200)

    def test_sync_run_again_writes_nothing(self):
        self.assertEqual(ol.sync([self.cat_id]), 0)
        self.assertEqual(oa.reconcile(), 0)


class NamesAndOrderTests(_OwnCase):
    def setUp(self):
        super().setUp()
        self.add('Local 2', groups=[self.locals_id], collections=[self.films])

    def test_a_name_is_this_places_alone(self):
        second = oa.make_category('Favorites')['id']
        self.add('Local 2', to=second)
        oa.rename_item(self.item(name='Local 2').id, 'My Local')
        ol.rename(self.listing('Drama').id, 'A Drama')
        self.assertEqual(self.sent(), ['My Local', 'Locals', 'A Drama', 'Action', 'Cinema'])
        self.assertEqual(self.sent(second), ['Local 2'])
        self.assertFalse(oa.rename_item(self.item(name='Local 2').id, None)['renamed'])
        self.assertIn('Local 2', self.sent())
        self.assertIn('its own page', self.refused(oa.rename_item, self.item(collection=self.films).id, 'X'))

    def test_a_login_has_its_own_name_and_order_and_the_same_channels(self):
        item = self.item(name='Local 2').id
        oa.rename_item(item, 'Bedroom Local', login_id=self.login_id)
        oa.move_item(item, self.cat_id, oa.PLACE_BOTTOM, login_id=self.login_id)
        self.assertEqual(self.sent(), ['Locals', 'Action', 'Cinema', 'Drama', 'Bedroom Local'])
        self.assertEqual([r.sent_name for r in feed.catalog() if r.category_id == self.cat_id],
                         ['Local 2', 'Locals', 'Action', 'Cinema', 'Drama'])
        other = oa.make_category('Favorites')['id']
        self.assertIn('same for every login',
                      self.refused(oa.move_item, item, other, oa.PLACE_TOP, login_id=self.login_id))

    def test_a_collection_moves_as_one_block(self):
        oa.move_item(self.item(collection=self.films).id, self.cat_id, oa.PLACE_TOP)
        self.assertEqual(self.sent(), ['Action', 'Cinema', 'Drama', 'Local 2', 'Locals'])

    def test_sorted_by_name_and_by_score_a_collection_goes_by_its_own_name_and_its_best_channel(self):
        oa.set_item_sort(self.cat_id, OUTPUT_SORT_NAME, 1)
        self.assertEqual(self.sent(), ['Action', 'Cinema', 'Drama', 'Local 2', 'Locals'])
        oa.set_item_sort(self.cat_id, OUTPUT_SORT_SCORE, -1)
        self.assertEqual(self.sent(), ['Action', 'Cinema', 'Drama', 'Locals', 'Local 2'])
        # An arrow on a sorted list starts from the order shown and makes it Manual.
        self.assertTrue(oa.move_item(self.item(name='Local 2').id, self.cat_id, oa.PLACE_TOP)['manual'])
        self.assertEqual(self.sent(), ['Local 2', 'Action', 'Cinema', 'Drama', 'Locals'])


class KeptListsTests(_OwnCase):
    """A change with no page behind it drops the channel lists kept for players."""

    def setUp(self):
        super().setUp()
        self.add(collections=[self.films])

    def test_a_scheduled_refresh_and_the_delete_sweep_drop_them(self):
        from unittest import mock
        make_channel(self.acct(), name='Western', category_name='Movies')
        db.session.commit()
        with mock.patch.object(feed, 'forget_answers') as forgot:
            cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
            self.assertEqual(forgot.call_count, 1)
            db.session.remove()
            cc.set_delete_at(self.films, datetime.utcnow() - timedelta(minutes=1))
            forgot.reset_mock()
            self.assertEqual(cc.delete_due(datetime.utcnow())['deleted'], [self.films])
            self.assertEqual(forgot.call_count, 1)


class MoveAndDeleteTests(_OwnCase):
    def setUp(self):
        super().setUp()
        self.other = oa.make_category('Favorites')['id']
        self.add('Local 1', collections=[self.films])

    def test_a_channel_and_a_collection_move_with_their_ids(self):
        fids = self.fids()
        for item in (self.item(name='Local 1').id, self.item(collection=self.films).id):
            oa.move_item(item, self.other, oa.PLACE_BOTTOM)
            db.session.remove()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.fids(self.other), fids)
        self.assertEqual({i.home_category_id for i in OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_ENTRY)},
                         {self.other})

    def test_moving_over_a_place_it_once_had_keeps_the_id_a_player_has(self):
        self.add('Local 1', to=self.other)
        ol.take_out(self.entry('Local 1', cat_id=self.other).id)
        fid = self.fids()['Local 1']
        oa.move_item(self.item(name='Local 1').id, self.other, oa.PLACE_TOP)
        self.assertEqual(self.fids(self.other)['Local 1'], fid)

    def test_a_collection_moved_beside_a_channel_it_also_holds(self):
        self.add('Cinema', to=self.other)
        fid = self.fids(self.other)['Cinema']
        oa.move_item(self.item(collection=self.films).id, self.other, oa.PLACE_BOTTOM)
        self.assertEqual(self.sent(self.other), ['Cinema', 'Action', 'Drama'])
        self.assertEqual(self.fids(self.other)['Cinema'], fid)
        self.assertEqual(self.sent(), ['Local 1'])

    def test_a_channel_a_collection_left_behind_still_brings_keeps_its_place_there(self):
        self.add('Cinema')
        ol.rename(self.listing('Cinema').id, 'My Cinema')
        ol.set_off(self.listing('Cinema').id, True)
        was = self.listing('Cinema').id
        oa.move_item(self.item(name='Cinema').id, self.other, oa.PLACE_TOP)
        here, there = self.listing('Cinema'), self.listing('Cinema', cat_id=self.other)
        self.assertEqual((here.id, here.off_at is not None, here.name), (was, True, 'My Cinema'))
        self.assertEqual((there.id != was, there.off_at is not None, there.name), (True, True, 'My Cinema'))
        self.assertEqual(self.sent(), ['Local 1', 'Action', 'Drama'])

    def test_a_refused_move_leaves_nothing_for_a_later_commit(self):
        item = self.item(name='Local 1').id
        with self.assertRaises(oa.Refused):
            oa.move_item(item, self.other, oa.PLACE_AFTER, after=999999)
        db.session.commit()
        self.assertIsNotNone(self.entry('Local 1'))
        self.assertIsNone(self.entry('Local 1', cat_id=self.other))

    def test_a_collection_moved_away_says_a_person_did_it(self):
        self.add('Cinema', to=self.other)
        oa.move_item(self.item(collection=self.films).id, self.other, oa.PLACE_BOTTOM)
        self.assertEqual(self.listing('Cinema').reason, ol.REASON_TAKEN_OUT)

    def test_where_it_cannot_go(self):
        item = self.item(name='Local 1').id
        self.add('Local 1', to=self.other)
        self.assertIn('already in', self.refused(oa.move_item, item, self.other, oa.PLACE_TOP))
        provider = OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(self.pc('News'))).one().category_id
        self.assertIn('not a category you made', self.refused(oa.move_item, item, provider, oa.PLACE_TOP))
        # Into a category built on a collection it is added to that collection, and stays.
        dynamic = dc.put_on_output(self.films)['id']
        self.assertTrue(oa.move_item(item, dynamic, oa.PLACE_TOP)['added'])
        self.assertIn('Local 1', self.sent(dynamic))
        self.assertIn('Local 1', self.sent())

    def test_deleting_the_category_takes_what_was_put_in_it_and_nothing_else(self):
        row = db.session.get(OutputFeedLogin, self.login_id)
        row.lineup_except = json.dumps([feed.category_pick(self.cat_id)])
        db.session.commit()
        news = OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(self.pc('News'))).one()
        home = news.category_id
        oa.move_item(news.id, self.cat_id, oa.PLACE_TOP)
        oa.rename_item(self.item(name='Local 1').id, 'Mine', login_id=self.login_id)
        done = oa.delete_category(self.cat_id)
        self.assertEqual((done['moved'], done['listed']), (1, 4))
        db.session.remove()
        for model in (OutputEntry, OutputListing, OutputLoginItem):
            self.assertEqual(model.query.count(), 0, model.__name__)
        self.assertEqual(OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_ENTRY).count(), 0)
        self.assertIsNone(db.session.get(OutputFeedLogin, self.login_id).lineup_except)
        self.assertEqual(self.sent(home), ['News'])
        self.assertEqual(oa.reconcile(), 0)


class PlayerTests(_OwnCase):
    def setUp(self):
        super().setUp()
        self.add('Cinema', groups=[self.hbo_id])

    def test_it_plays_and_fails_over_as_what_it_is(self):
        fids = self.fids()
        self.assertEqual(feed.resolve_play(fids['Cinema']).member.id, self.ids['Cinema'])
        play = feed.resolve_play(fids['HBO'])
        self.assertEqual((play.member.id, play.group.id), (self.ids['Cinema'], self.hbo_id))
        self.assertEqual(feed.resolve_play(fids['HBO'], exclude_ids={self.ids['Cinema']}).member.id, self.ids['Action'])
        self.assertIsNone(feed.resolve_play(feed.LISTED_FEED_BASE + 999))
        mixed = dict(feed.feed_config(), mode=feed.MODE_MIXED)
        self.assertEqual((feed.relays(mixed, fids['Cinema']), feed.relays(mixed, fids['HBO'])), (False, True))

    def test_the_playlist_the_guide_and_the_logo_route(self):
        fid = self.fids()['Cinema']
        self.assertIn(f'/{fid}.ts', self.get('/get.php').get_data(as_text=True))
        self.assertIn(f'<channel id="{fid}">', self.get('/xmltv.php').get_data(as_text=True))
        for name, may in (('Cinema', True), ('Action', True), ('Local 2', False)):
            self.assertEqual(feed.logo_channel(self.ids[name]) is not None, may, name)

    def test_a_login_with_a_limited_list_picks_it_whole_and_gets_what_is_added_later(self):
        from app import output_feed_view
        row = db.session.get(OutputFeedLogin, self.login_id)
        row.lineup = json.dumps([feed.category_pick(self.cat_id)])
        db.session.commit()
        self.assertEqual([s['name'] for s in self.streams()], ['Cinema', 'HBO'])
        self.add('Local 1')
        self.assertEqual([(s['num'], s['name']) for s in self.streams()], [(1, 'Cinema'), (2, 'HBO'), (3, 'Local 1')])
        login = self.login()
        self.assertTrue(feed.logo_in_lineup(login, self.ids['Local 1']))
        self.assertTrue(feed.logo_in_lineup(login, self.ids['Action']))
        self.assertFalse(feed.logo_in_lineup(login, self.ids['Local 2']))
        with self.t.app.test_request_context():
            choices = output_feed_view.lineup_choices({}, login.lineup)
        self.assertEqual(choices['picked'], [feed.category_pick(self.cat_id)])
        one = next(r for r in choices['rows'] if r['id'] == feed.category_pick(self.cat_id))
        self.assertIn('3 channels you put in it', one['league'])

    def test_a_hidden_category_sends_and_plays_nothing(self):
        fid = self.fids()['Cinema']
        oa.set_hidden(self.cat_id, True)
        self.assertEqual(self.sent(), [])
        self.assertEqual(oa.hidden_category_of(fid), 'Sports')
        self.assertEqual(self.head(fid), 409)

    def test_the_owners_pages_and_the_tvs_list_open_with_one(self):
        self.add(collections=[self.films])
        for path in ('/iptv-output', '/iptv-output/arrange', f'/iptv-output/arrange/{self.cat_id}',
                     f'/iptv-output/arrange/{self.cat_id}?login={self.login_id}'):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        from app import channel_events, player_api, player_facts
        rows = feed.catalog()
        with self.t.app.test_request_context():
            built = player_api._catalog_built(feed_config_all(), self.login())
        kinds = {c['name']: c['kind'] for cat in built['categories'] for c in cat['channels']}
        self.assertEqual((kinds['Drama'], kinds['HBO']), ('channel', 'merged'))
        self.assertEqual(len(channel_events.events_on(rows)), len(rows))
        facts = player_facts._built(feed_config_all(), self.login(), True, datetime.utcnow())
        self.assertTrue({str(f) for f in self.fids().values()} <= set(facts[0]))
        # Its own row's switch belongs to the category's page.
        self.assertEqual(self.client.post(f"/api/iptv-output/rows/{self.fids()['Drama']}", json={'on': False}).status_code, 400)


def feed_config_all():
    from app.config import load_config
    return load_config()


class TeardownTests(_OwnCase):
    def setUp(self):
        super().setUp()
        self.add('Cinema', groups=[self.hbo_id], collections=[self.films])

    def assert_clean(self):
        """No row left for the second net to find."""
        db.session.remove()
        with self.assertNoLogs('app.output_listings', level='WARNING'):
            self.assertEqual(oa.reconcile(), 0)

    def test_a_deleted_channel_goes_from_every_category(self):
        delete_channels([self.ids['Cinema'], self.ids['Drama']])
        db.session.commit()
        self.assertEqual(self.sent(), ['HBO', 'Action'])
        self.assertEqual(OutputEntry.query.filter(OutputEntry.provider_channel_id.isnot(None)).count(), 0)
        self.assert_clean()

    def test_a_deleted_merged_channel_goes(self):
        self.assertEqual(self.client.post(f'/api/channel-groups/{self.hbo_id}/delete', json={}).status_code, 200)
        db.session.remove()
        self.assertIsNone(db.session.get(ChannelGroup, self.hbo_id))
        self.assertEqual(self.sent(), ['Cinema', 'Action', 'Drama'])
        self.assert_clean()

    def test_deleting_a_collection_asks_first_and_leaves_what_was_put_in_by_hand(self):
        fid = self.fids()['Cinema']
        self.assertIn('"Sports"', self.refused(cc.delete_collection, self.films))
        done = cc.delete_collection(self.films, off_output=True)
        self.assertEqual(done['inside'], ['Sports'])
        self.assertEqual(self.fids(), {'Cinema': fid, 'HBO': self.fids()['HBO']})
        self.assert_clean()

    def _new(self, name='Cinema HD', category='Series'):
        new = make_channel(self.acct(), name=name, category_name=category)
        self.ids[name] = new.id
        db.session.commit()
        return new.provider_channel_id

    def test_a_replaced_channel_hands_over_its_places_with_their_ids(self):
        fids = self.fids()
        new_pc = self._new()
        cc.carry_member(self.pc('Cinema'), new_pc)
        ol.carry({self.pc('Cinema'): new_pc})
        db.session.commit()
        self.assertEqual(self.sent(), ['Cinema HD', 'HBO', 'Action', 'Drama'])
        self.assertEqual(self.fids()['Cinema HD'], fids['Cinema'])

    def test_replacing_a_channel_reaches_here(self):
        from app import channel_successors as successors
        from app.config import load_config
        fid = self.fids()['Cinema']
        self._new()
        old, new = (db.session.get(Channel, self.ids[n]) for n in ('Cinema', 'Cinema HD'))
        successors.replace(old, new, successors.DEDUP_PIECES, successors.SURFACE_DEDUP, cfg=load_config())
        db.session.commit()
        self.assertEqual(self.fids()['Cinema HD'], fid)

    def test_several_merged_at_once_each_keep_their_id_name_and_switch(self):
        """A provider join merges many in one go. Both of these are listed by the collection alone."""
        ol.rename(self.listing('Action').id, 'My Action')
        fids = self.fids()
        ol.set_off(self.listing('Drama').id, True)
        merges = {self.pc('Action'): self._new('Action HD'), self.pc('Drama'): self._new('Drama HD')}
        off = self.listing('Drama').id
        feed.provider_channels_changed(merges, [])
        db.session.commit()
        self.assertEqual(self.fids()['My Action'], fids['My Action'])
        self.assertNotIn('Drama HD', self.fids())
        self.assertEqual(self.listing('Drama HD').id, off)
        self.assertEqual(OutputListing.query.filter(OutputListing.provider_channel_id.in_(merges)).count(), 0)
        self.assertEqual(OutputListing.query.filter(
            OutputListing.provider_channel_id.in_(merges.values())).count(), 2)

    def test_two_that_became_the_same_third_are_one_place(self):
        fid = self.fids()['Action']
        new = self._new('Both HD')
        feed.provider_channels_changed({self.pc('Action'): new, self.pc('Drama'): new}, [])
        db.session.commit()
        self.assertEqual(OutputListing.query.filter_by(provider_channel_id=new).count(), 1)
        self.assertEqual(self.sent().count('Both HD'), 1)
        self.assertIn(self.fids()['Both HD'], (fid, fid + 1, fid + 2))

    def test_a_channel_left_out_and_then_merged_into_one_listed_here_takes_it_out(self):
        other = oa.make_category('Favorites')['id']
        cc.set_left_out(self.member_of('Action').id, True)
        self.add(to=other, collections=[self.films])
        self.assertIn('Cinema', self.sent(other))
        feed.provider_channels_changed({self.pc('Action'): self.pc('Cinema')}, [])
        db.session.commit()
        self.assertIsNotNone(self.member_of('Cinema').left_out_at)
        self.assertNotIn('Cinema', self.sent(other))

    def test_two_channels_that_turn_out_to_be_one_are_listed_once(self):
        ol.set_off(self.listing('Action').id, True)
        action, cinema = self.pc('Action'), self.pc('Cinema')
        fid = self.fids()['Cinema']
        feed.provider_channels_changed({action: cinema}, [])
        db.session.commit()
        self.assertEqual(OutputListing.query.filter_by(provider_channel_id=action).count(), 0)
        # Off on either stays off, and the one kept is the new channel's.
        kept = self.listing('Cinema')
        self.assertEqual(feed.feed_id_for_listing(kept.id), fid)
        self.assertIsNotNone(kept.off_at)
        self.assertEqual(self.sent(), ['HBO', 'Drama'])

    def test_a_merge_keeps_the_place_a_player_is_sent_over_one_that_left(self):
        new_pc = self._new()
        self.add('Cinema HD')
        ol.take_out(self.entry('Cinema HD').id)
        fid = self.fids()['Cinema']
        feed.provider_channels_changed({self.pc('Cinema'): new_pc}, [])
        db.session.commit()
        self.assertEqual(self.fids()['Cinema HD'], fid)
        self.assertEqual(OutputListing.query.filter_by(provider_channel_id=new_pc).count(), 1)

    def test_a_channel_only_a_category_names_is_kept_while_it_does(self):
        self.add('Local 2')
        self.assertIn(self.pc('Local 2'), feed.pointed_provider_channels())

    def test_a_missed_delete_is_swept_and_said(self):
        Channel.query.filter_by(id=self.ids['Cinema']).delete()
        db.session.commit()
        with self.assertLogs('app.output_listings', level='WARNING'):
            oa.reconcile()
        self.assertEqual(self.sent(), ['HBO', 'Action', 'Drama'])
        self.assert_clean()

    def test_a_category_nobody_sends_any_more_is_the_owners_and_goes_only_when_empty(self):
        old = datetime.utcnow() - timedelta(days=400)
        cat = OutputCategory(origin='arrived', source_key='gone', source_name='Gone', position=50,
                             created_at=old, last_sent_at=old)
        db.session.add(cat)
        db.session.commit()
        cat_id = cat.id
        self.add('Local 1', to=cat_id)
        oa.reconcile()
        self.assertEqual(self.sent(cat_id), ['Local 1'])
        ol.take_out(self.entry('Local 1', cat_id=cat_id).id)
        oa.reconcile()
        db.session.remove()
        self.assertIsNone(db.session.get(OutputCategory, cat_id))
        self.assertEqual(OutputListing.query.filter_by(category_id=cat_id).count(), 0)


class MigrationTests(_OwnCase):
    def test_the_step_only_adds_and_runs_twice(self):
        conn = sqlite3.connect(':memory:')
        cur = conn.cursor()
        for _ in range(2):
            migrations._m226_own_categories(conn, cur)
            migrations._m227_own_category_bars(conn, cur)
        for table, model in (('output_entries', OutputEntry), ('output_listings', OutputListing),
                             ('output_category_bars', OutputCategoryBar)):
            self.assertEqual({r[1] for r in cur.execute(f'PRAGMA table_info({table})')},
                             {c.name for c in model.__table__.columns})
        conn.close()
