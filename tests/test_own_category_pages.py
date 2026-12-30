"""The pages of a category of the owner's own on the IPTV output and what they post
(dev/docs/DESIGN-collections.md D23 to D25, dev/changelog/2466): its bar, which judges what a
collection brings and never what was put in by hand; its table, a row for each channel with each
collection as a block; where else a channel is; Add channels' list; and the writes, each of them
everyone's alone. No dev/docs/BUGS.md entry: a feature.
Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_own_category_pages
"""
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.seed import make_channel  # noqa: E402
from tests.test_own_categories import _OwnCase  # noqa: E402

import app.output_feed as feed  # noqa: E402
import app.output_feed_view as feed_view  # noqa: E402
from app import channel_collections as cc, db, dynamic_categories as dc, output_add_view  # noqa: E402
from app import output_arrangement as oa, output_arrangement_view as view, output_listings as ol  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (DYNAMIC_TRIGGER_SYNC, OUTPUT_ITEM_FEED, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED,  # noqa: E402
                          Channel, ChannelCollection, M3uAccount, OutputCategory, OutputCategoryBar, OutputFeedLogin, OutputItem, OutputListing)

API = '/api/iptv-output/arrange'


class _PageCase(_OwnCase):
    def post(self, path, **body):
        res = self.client.post(f'{API}{path}', json=body)
        db.session.remove()
        return res

    def page(self, cat_id=None, **params):
        query = '&'.join(f'{k}={v}' for k, v in params.items())
        html = self.client.get(f'/iptv-output/arrange/{cat_id or self.cat_id}?{query}').get_data(as_text=True)
        db.session.remove()
        found = re.search(r'<script type="application/json" id="ct-boot">(.*?)</script>', html, re.S)
        return json.loads(found.group(1)), html

    def rows(self, cat_id=None, **params):
        return {r['name']: r for r in self.page(cat_id, **params)[0]['items']}

    def bar(self, **asked):
        return self.post(f'/categories/{self.cat_id}/bar', **{'alive': False, **asked})


class BarTests(_PageCase):
    """Cinema scores 90 and Action 50, both checked; Drama has never been checked."""

    def setUp(self):
        super().setUp()
        for name in ('Cinema', 'Action'):
            self.seed_check(name, TEST_STATUS_COMPLETED)

    def test_it_holds_what_a_collection_brings_and_never_what_was_added_by_hand(self):
        self.add('Local 2', collections=[self.films])
        before = self.fids()
        done = self.bar(min_score=70)
        self.assertEqual((done.status_code, done.get_json()['held']), (200, 2))
        self.assertEqual(self.sent(), ['Local 2', 'Cinema'], 'Local 2 scores 40 and was added by hand')
        rows = self.rows()
        self.assertEqual({n: r['status'] for n, r in rows.items()},
                         {'Local 2': 'in', 'Cinema': 'in', 'Action': 'under', 'Drama': 'waiting'})
        self.assertIn('50', rows['Action']['why'])
        self.bar()
        self.assertEqual(self.fids(), before, 'each comes back under the id it had')
        self.assertIsNone(db.session.get(OutputCategoryBar, self.cat_id))

    def test_a_check_that_ends_moves_a_channel_across_it(self):
        self.add(collections=[self.films])
        self.bar(alive=True)
        self.assertEqual(self.sent(), ['Action', 'Cinema'])
        self.seed_check('Drama', TEST_STATUS_COMPLETED)
        cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.sent(), ['Action', 'Cinema', 'Drama'])
        self.seed_check('Cinema', TEST_STATUS_FAILED, at=datetime(2026, 12, 4))
        cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.sent(), ['Action', 'Drama'])

    def test_its_bar_alone_is_enough_for_an_ended_check_to_ask(self):
        self.add(collections=[self.films])
        with mock.patch('app.scheduler.queue_output_categories_refresh', return_value=True) as ask:
            self.assertFalse(dc.check_ended())
            self.bar(alive=True)
            ask.reset_mock()
            self.assertTrue(dc.check_ended())
            ask.assert_called_once()

    def test_judging_again_writes_nothing(self):
        self.add(collections=[self.films])
        self.bar(min_score=70)
        self.assertEqual(ol.sync([self.cat_id]), 0)
        db.session.rollback()

    def test_a_players_older_list_plays_one_it_holds_until_it_reloads(self):
        self.add(collections=[self.films])
        fid = self.fids()['Action']
        self.bar(min_score=70)
        row = self.listing('Action')
        self.assertEqual(ol.why_not_sent(row.id, row.held_since - timedelta(hours=1)), '')
        self.assertIn('score', ol.why_not_sent(row.id, row.held_since + timedelta(seconds=1)))
        self.assertIn('score', ol.why_not_sent(row.id, None))
        # It then leaves the collection as well: a player that reloaded in between has no list with it.
        row.held_since -= timedelta(hours=1)
        between = row.held_since + timedelta(minutes=30)
        db.session.commit()
        cc.set_left_out(self.member_of('Action').id, True)
        db.session.remove()
        gone = db.session.get(OutputListing, row_id(fid))
        self.assertGreater(gone.left_at, between)
        self.assertNotEqual(ol.why_not_sent(gone.id, between), '')

    def test_what_asks_the_database_for_the_sent_ones_leaves_held_ones_out(self):
        self.add(collections=[self.films])
        self.bar(min_score=70)
        rows = OutputListing.query.filter(OutputListing.category_id == self.cat_id, ol.sent_filter()).all()
        self.assertEqual([r.provider_channel_id for r in rows], [self.pc('Cinema')])

    def test_one_turned_off_after_the_bar_held_it_stays_refused_once_it_leaves(self):
        self.add(collections=[self.films])
        self.bar(min_score=70)
        row = self.listing('Action')
        listing, before = row.id, row.held_since - timedelta(hours=1)
        ol.set_off(listing, True)
        self.assertNotEqual(ol.why_not_sent(listing, before), '', 'refused at once')
        cc.set_left_out(self.member_of('Action').id, True)
        db.session.remove()
        self.assertNotEqual(ol.why_not_sent(listing, before), '', 'and still once it left the collection')

    def test_a_refresh_where_only_the_bar_moved_one_forgets_the_kept_answers(self):
        self.add(collections=[self.films])
        self.bar(alive=True)
        self.seed_check('Drama', TEST_STATUS_COMPLETED)
        with mock.patch.object(feed, 'forget_answers') as forget:
            cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
        forget.assert_called()

    def test_a_collection_whose_search_cannot_run_is_still_judged(self):
        self.add(collections=[self.films])
        self.bar(alive=True)
        db.session.get(ChannelCollection, self.films).search_params = 'f.nosuchdimension=1'
        db.session.commit()
        self.seed_check('Drama', TEST_STATUS_COMPLETED)
        cc.refresh([cc.of_collection(self.films)], DYNAMIC_TRIGGER_SYNC)
        db.session.remove()
        self.assertIn('Drama', self.sent())

    def test_a_row_not_sent_says_so_and_never_blames_its_accounts(self):
        """What every page draws a feed row from (output_feed_view.RowFacts)."""
        self.add(collections=[self.films])
        self.bar(min_score=70)
        self.assertEqual(self.views()['Action'][1]['state'], 'left_out')
        moved = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=feed.feed_id_for_channel(self.pc('News'))).one()
        oa.move_item(moved.id, self.cat_id, 'bottom')
        cc.add_channels(cc.of_collection(self.films), [self.ids['News']])
        self.bar()
        row, shown = self.views()['News']
        self.assertEqual(row.left_out, feed.LEFT_OUT_TWICE)
        self.assertNotIn('switched off', shown['problem'] or '')

    def views(self):
        db.session.remove()
        with self.t.app.test_request_context():
            cfg = load_config()
            rows = [r for r in feed.catalog(cfg, everything=True) if r.kind in feed.LISTED_KINDS]
            facts = feed_view.RowFacts(cfg, rows, [])
            return {r.name: (r, facts.view(r)) for r in rows}

    def test_a_person_turning_one_off_is_said_before_the_bar(self):
        self.add(collections=[self.films])
        self.bar(min_score=70)
        ol.set_off(self.listing('Action').id, True)
        self.assertEqual(self.rows()['Action']['status'], 'off')
        self.assertIn('turned off', ol.why_not_sent(self.listing('Action').id, None))

    def test_a_bar_that_is_not_one_is_refused_and_a_provider_category_has_none(self):
        self.assertEqual(self.bar(min_score=101).status_code, 400)
        self.assertEqual(self.bar(min_height=300).status_code, 400)
        news = OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(self.pc('News'))).one().category_id
        self.assertEqual(self.post(f'/categories/{news}/bar', alive=True).status_code, 400)

    def test_it_goes_with_its_category(self):
        self.bar(min_score=70)
        oa.delete_category(self.cat_id)
        self.assertEqual(OutputCategoryBar.query.count(), 0)


def row_id(fid):
    return feed.decode_feed_id(fid)[1]


class PageTests(_PageCase):
    def test_a_row_for_each_channel_and_a_block_for_each_collection(self):
        self.add('Local 1')
        self.add(collections=[self.films])
        self.add('News')
        boot, html = self.page()
        self.assertEqual([r['name'] for r in boot['items']], ['Local 1', 'Action', 'Cinema', 'Drama', 'News'])
        self.assertEqual([r['from'] for r in boot['items']], ['By hand', 'Films', 'Films', 'Films', 'By hand'])
        [block] = boot['blocks']
        self.assertEqual((block['name'], block['n'], block['sent'], block['by_search']), ('Films', 3, 3, True))
        nums = {r['name']: r['num_sort'] for r in boot['items']}
        self.assertEqual(block['range'], [nums['Action'], nums['Drama']])
        rows = {r['name']: r for r in boot['items']}
        self.assertEqual(boot['things'], [rows['Local 1']['id'], block['id'], rows['News']['id']])
        self.assertEqual((rows['Local 1']['first'], block['first'], block['last'], rows['News']['last']),
                         (True, False, False, True))
        self.assertEqual((rows['Action']['id'], rows['Action']['block']), (0, block['entry']))
        self.assertEqual(boot['columns_pref'], 'iptv_output_own_columns')
        self.assertIn('data-act="cat-add"', html)

    def test_a_collection_that_holds_nothing_is_still_there_to_take_out(self):
        empty = cc.make_collection('Later')['id']
        self.add(collections=[empty])
        boot, html = self.page()
        self.assertEqual((boot['items'], [b['name'] for b in boot['blocks']]), ([], ['Later']))
        self.assertIn('id="ct-table"', html)
        self.assertNotIn('Nothing is in it yet', html)

    def test_an_empty_one_offers_add_channels(self):
        boot, html = self.page()
        self.assertEqual((boot['items'], boot['blocks']), ([], []))
        self.assertIn('Nothing is in it yet', html)

    def test_also_in_names_only_places_that_send_it_now(self):
        self.add('News', collections=[self.films])
        self.assertEqual([self.rows()['News']['also'], self.rows()['Cinema']['also']], [['News'], []])
        own = dc.put_on_output(self.films)['id']
        db.session.remove()
        boot, _html = self.page()
        rows = {r['name']: r for r in boot['items']}
        self.assertEqual(rows['Cinema']['also'], [], "the block's head says it is a category too")
        self.assertEqual((boot['blocks'][0]['own_id'], boot['blocks'][0]['own_name']), (own, 'Films'))
        self.add('Cinema')
        self.assertEqual(self.rows()['Cinema']['also'], ['Films'])
        self.assertEqual(self.rows()['Cinema']['through'], 'Films')
        self.client.post(f'/api/iptv-output/rows/{feed.feed_id_for_channel(self.pc("News"))}', json={'on': False})
        self.assertEqual(self.rows()['News']['also'], [])

    def test_a_channel_moved_in_is_said_as_moved_in_and_the_same_one_from_a_collection_waits(self):
        item = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=feed.feed_id_for_channel(self.pc('News'))).one()
        oa.move_item(item.id, self.cat_id, 'bottom')
        db.session.remove()
        boot, _html = self.page()
        self.assertEqual([(r['name'], r['from']) for r in boot['items']], [('News', 'Moved in')])
        self.assertEqual((boot['category']['held'], boot['category']['put_in']), (1, 0))
        self.add('Local 1')
        self.assertEqual(self.page()[0]['category']['put_in'], 1)

    def test_one_a_provider_sends_again_keeps_its_page_and_its_bar(self):
        cat = OutputCategory(origin='arrived', source_key='gone', source_name='Gone', position=50, created_at=datetime.utcnow())
        db.session.add(cat)
        db.session.commit()
        cat_id = cat.id
        self.add('Local 1', collections=[self.films], to=cat_id)
        make_channel(M3uAccount.query.first(), name='Back again', in_guide=True, category_name='Gone')
        db.session.commit()
        oa.reconcile()
        db.session.remove()
        self.assertFalse(ol.nobody_sends(db.session.get(OutputCategory, cat_id)))
        self.assertEqual(self.post(f'/categories/{cat_id}/bar', alive=True).status_code, 200)
        boot, _html = self.page(cat_id)
        self.assertFalse(boot['category']['made'], 'it is the provider\'s to rename and delete')
        self.assertEqual([b['name'] for b in boot['blocks']], ['Films'])
        self.assertEqual({r['name']: r['from'] for r in boot['items'] if not r.get('block')},
                         {'Local 1': 'By hand', 'Back again': 'Arrived here'})
        self.assertLessEqual({r['status'] for r in boot['items']}, set(boot['status_words']))

    def test_a_login_can_order_and_name_and_not_change_what_is_in_it(self):
        self.add('Local 1', collections=[self.films])
        login = OutputFeedLogin.query.first().id
        boot, html = self.page(login=login)
        rows = {r['name']: r for r in boot['items']}
        self.assertEqual([rows['Local 1']['switch']['can'], rows['Cinema']['switch']['can']], [False, False])
        self.assertEqual([rows['Local 1']['renamable'], rows['Cinema']['renamable']], [True, False])
        self.assertRegex(html, r'id="ct-add"[^>]*aria-disabled="true"')
        entry, listing = rows['Local 1']['entry'], rows['Cinema']['listing']
        for path, body in ((f'/categories/{self.cat_id}/add', {'channels': [self.ids['News']]}),
                           (f'/entries/{entry}/take-out', {}), (f'/listings/{listing}/on-output', {'on': False}),
                           (f'/listings/{listing}/name', {'name': 'X'}), (f'/categories/{self.cat_id}/bar', {'alive': True})):
            self.assertEqual(self.post(path, login=login, **body).status_code, 409, path)
        self.assertEqual(self.sent(), ['Local 1', 'Action', 'Cinema', 'Drama'])

    def test_what_the_bar_holds_back_is_counted_as_sent_nowhere(self):
        """A login's channel count and an account's leave it out, as the list does."""
        self.add(collections=[self.films])
        self.bar(min_score=70)
        login = OutputFeedLogin.query.first()
        login.lineup = json.dumps([feed.category_pick(self.cat_id)])
        db.session.commit()
        with self.t.app.test_request_context():
            ctx = feed_view.page_context(load_config(), 'http://x/', {})
        self.assertEqual([lg['channels_text'] for lg in ctx['logins']], ['0 channels'])
        with_bar = sum(a['included'] for a in ctx['accounts'])
        self.bar()
        with self.t.app.test_request_context():
            ctx = feed_view.page_context(load_config(), 'http://x/', {})
        self.assertEqual([lg['channels_text'] for lg in ctx['logins']], ['3 channels'])
        self.assertEqual(sum(a['included'] for a in ctx['accounts']), with_bar + 3)

    def test_the_list_page_cuts_a_long_one_and_its_own_page_does_not(self):
        self.add('Local 1', collections=[self.films])
        with mock.patch.object(view, 'LIST_ROWS', 2):
            html = self.client.get('/iptv-output/arrange').get_data(as_text=True)
            self.assertIn('Only the first 2 of its 4 channels', html)
            self.assertIn('data-put-in="2"', html)
            self.assertEqual(len(self.page()[0]['items']), 4)

    def test_the_line_under_its_name_says_why_some_are_not_sent(self):
        for name in ('Cinema', 'Action'):
            self.seed_check(name, TEST_STATUS_COMPLETED)
        self.add('Local 1', collections=[self.films])
        self.bar(min_score=70)
        ol.set_off(self.listing('Local 1').id, True)
        self.assertIn('3 of its 4 channels are not sent (1 under the bar, 1 waiting for a check, 1 turned off here).',
                      self.page()[1])

    def test_a_provider_category_is_as_it_was(self):
        news = OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(self.pc('News'))).one().category_id
        boot, html = self.page(news)
        self.assertNotIn('blocks', boot)
        self.assertNotIn('cat-add', html)
        self.assertNotIn('under', boot['status_words'])


class WriteTests(_PageCase):
    def test_add_take_out_switch_and_name(self):
        res = self.post(f'/categories/{self.cat_id}/add', channels=[self.ids['Cinema']], merged=[self.locals_id],
                        collections=[self.films])
        self.assertEqual((res.status_code, res.get_json()['added']), (200, 3))
        self.assertEqual(self.sent(), ['Cinema', 'Locals', 'Action', 'Drama'])
        rows = self.rows()
        self.assertEqual(self.post(f"/listings/{rows['Action']['listing']}/name", name='Act').get_json()['name'], 'Act')
        self.assertIn('Act', self.sent())
        self.assertTrue(self.rows()['Act']['renamed_all'])
        with mock.patch.object(feed, 'stop_feed_id', return_value=2) as stop:
            off = self.post(f"/listings/{rows['Drama']['listing']}/on-output", on=False).get_json()
            self.assertEqual((off['cut'], off['moved']), (2, True))
            stop.assert_called_once_with(rows['Drama']['feed_id'], feed.REASON_TAKEN_OFF)
            kept = self.post(f"/entries/{rows['Cinema']['entry']}/take-out").get_json()
            stop.assert_called_once()
        self.assertTrue(kept['kept'], 'the collection has it too')
        self.assertEqual(self.rows()['Cinema']['from'], 'Films')
        gone = self.post(f"/entries/{rows['Locals']['entry']}/take-out").get_json()
        self.assertFalse(gone['kept'])
        self.assertEqual(self.sent(), ['Act', 'Cinema'])

    def test_what_is_not_ids_or_not_there(self):
        self.assertEqual(self.post(f'/categories/{self.cat_id}/add', channels='1').status_code, 400)
        self.assertEqual(self.post(f'/categories/{self.cat_id}/add', channels=[True]).status_code, 400)
        self.assertEqual(self.post(f'/categories/{self.cat_id}/add').status_code, 400)
        self.assertEqual(self.post('/entries/999/take-out').status_code, 404)
        self.assertEqual(self.post('/listings/999/on-output', on=True).status_code, 404)
        self.assertEqual(self.post('/listings/999/on-output', on='yes').status_code, 400)


class FromSearchTests(_PageCase):
    """What Search's + Category reads and posts (dev/changelog/2467)."""

    def listed(self):
        res = self.client.get(f'{API}/categories').get_json()['categories']
        db.session.remove()
        return {c['name']: c for c in res}

    def test_only_categories_that_take_things_are_offered(self):
        dc.put_on_output(self.films, 'Film nights')
        before = self.listed()
        self.assertIn('Sports', before)
        self.assertEqual(before['Sports']['url'], f'/iptv-output/arrange/{self.cat_id}')
        self.assertFalse(before['Sports']['hidden'])
        cats = OutputCategory.query.all()
        self.assertGreater(len(cats), len(before), 'the providers\' own and the built-on one are left out')
        self.assertEqual(set(before), {oa.category_name(c) for c in cats if ol.takes(c)})

    def test_one_nobody_sends_any_more_and_one_sent_again_that_holds_things_are_offered(self):
        arrived = OutputCategory(origin='arrived', source_key=oa.source_key('Movies'), source_name='Movies', position=50,
                                 created_at=datetime.utcnow())
        db.session.add(arrived)
        db.session.commit()
        arrived_id = arrived.id
        moved = [ch.id for ch in Channel.query.filter_by(category_name='Movies')]
        self.assertNotIn('Movies', self.listed())
        Channel.query.filter(Channel.id.in_(moved)).update({'category_name': 'Series'}, synchronize_session=False)
        db.session.commit()
        self.assertIn('Movies', self.listed())
        self.add('Cinema', to=arrived_id)
        Channel.query.filter(Channel.id.in_(moved)).update({'category_name': 'Movies'}, synchronize_session=False)
        db.session.commit()
        self.assertIn('Movies', self.listed())

    def test_a_hidden_one_says_so(self):
        oa.make_category('Weekend')
        oa.set_hidden(self.cat_id, True)
        db.session.remove()
        self.assertTrue(self.listed()['Sports']['hidden'])
        self.assertEqual(list(self.listed())[-2:], ['Weekend', 'Sports'], 'the first is what the dialog starts on')

    def test_a_new_one_is_made_with_the_channels_in_it(self):
        done = self.post('/categories', name='Picks', place='bottom', channels=[self.ids['Cinema'], self.ids['News']]).get_json()
        self.assertEqual((done['name'], done['category'], done['added'], done['url']),
                         ('Picks', 'Picks', 2, f"/iptv-output/arrange/{done['id']}"))
        self.assertEqual(sorted(self.sent(done['id'])), ['Cinema', 'News'])
        self.assertEqual(self.sent(), [], 'the other category is as it was')

    def test_one_turned_off_there_before_comes_back_off_and_is_counted(self):
        self.add('Cinema')
        ol.set_off(self.listing('Cinema').id, True)
        ol.take_out(self.entry('Cinema').id)
        done = self.post(f'/categories/{self.cat_id}/add', channels=[self.ids['Cinema'], self.ids['News']]).get_json()
        self.assertEqual((done['added'], done['off']), (2, 1))
        self.assertEqual(self.sent(), ['News'])

    def test_what_is_refused_makes_no_category(self):
        n = OutputCategory.query.count()
        gone = self.post('/categories', name='Picks', place='bottom', channels=[self.ids['Cinema'], 999999])
        self.assertEqual(gone.status_code, 409)
        self.assertEqual(self.post('/categories', name='Picks', place='bottom', channels='1').status_code, 400)
        self.assertEqual(self.post('/categories', name='Sports', place='bottom', channels=[self.ids['Cinema']]).status_code,
                         self.post('/categories', name='Sports', place='bottom').status_code)
        Channel.query.filter_by(id=self.ids['Cinema']).update({'provider_channel_id': None})
        db.session.commit()
        early = self.post('/categories', name='Picks', place='bottom', channels=[self.ids['Cinema']])
        self.assertEqual(early.status_code, 409)
        self.assertIn('nothing was made', early.get_json()['error'])
        with self.assertRaises(oa.Refused):
            ol.make_with('Picks', [self.ids['Cinema'], 999999])
        db.session.commit()    # nothing of a refused one is left for a later commit
        self.assertEqual(OutputCategory.query.count(), n)


class WhereItIsUsedTests(_PageCase):
    """A collection's pages name the owner's own categories it is in (dev/changelog/2467)."""

    def card(self):
        html = self.client.get(f'/channel-collections/{self.films}?tab=settings').get_data(as_text=True)
        db.session.remove()
        card = html[html.index('id="cl-used"'):]
        return card[:card.index('</section>')]

    def listed(self):
        html = self.client.get('/channel-collections').get_data(as_text=True)
        db.session.remove()
        return html

    def test_in_none_then_one_then_two(self):
        self.assertIn('Nothing but its own health check uses it', self.card())
        self.assertIn('data-own=""', self.listed())
        self.add(collections=[self.films])
        card = self.card()
        self.assertNotIn('Nothing but its own health check uses it', card)
        self.assertIn(f'href="/iptv-output/arrange/{self.cat_id}">Sports</a>', card)
        self.assertIn('It is not a category by itself', card)
        self.assertIn('data-act="on-output"', card)
        news = oa.make_category('Late')['id']
        self.add(collections=[self.films], to=news)
        oa.set_hidden(news, True)
        db.session.remove()
        card = self.card()
        self.assertIn('Late</a> (hidden from players)', card)
        self.assertIn('those categories', card)
        listed = self.listed()
        self.assertIn('data-own="Sports and Late"', listed)
        self.assertRegex(listed, rf'<a class="tip-plain" href="/iptv-output/arrange/{news}"[^>]*>Late</a>')

    def test_a_category_by_itself_and_in_one_as_well(self):
        self.add(collections=[self.films])
        on = dc.put_on_output(self.films, 'Film nights')['id']
        db.session.remove()
        card = self.card()
        for cat_id in (on, self.cat_id):
            self.assertIn(f'href="/iptv-output/arrange/{cat_id}"', card)
        self.assertNotIn('It is not a category by itself', card)
        self.assertIn('data-act="off-output"', card)


class AddListTests(_PageCase):
    def ask(self, **params):
        res = self.client.get(f'{API}/categories/{self.cat_id}/addable', query_string=params)
        db.session.remove()
        self.assertEqual(res.status_code, 200, res.get_json())
        return {s['kind']: s for s in res.get_json()['sections']}

    def test_the_three_kinds_by_name_with_where_each_is_now(self):
        found = self.ask()
        self.assertEqual(list(found), ['merged', 'collection', 'channel'])
        self.assertEqual([r['name'] for r in found['merged']['rows']], ['HBO', 'Locals'])
        self.assertEqual((found['merged']['total'], found['channel']['total']), (2, None))
        [films] = found['collection']['rows']
        self.assertEqual((films['what'], films['own']), ('Channel collection, 3 channels, filled by a search', ''))
        channels = {r['name']: r for r in found['channel']['rows']}
        self.assertEqual((channels['News']['in'], channels['Local 1']['in']), (['News'], []))
        self.assertEqual((channels['Local 1']['score'], channels['Local 1']['here']), (80, None))
        self.assertTrue(channels['Local 1']['what'])

    def test_every_word_has_to_be_in_the_name(self):
        found = self.ask(q='local 2')
        self.assertEqual([len(found['merged']['rows']), len(found['collection']['rows'])], [0, 0])
        self.assertEqual([r['name'] for r in found['channel']['rows']], ['Local 2'])

    def test_what_is_here_already_says_so(self):
        self.add('News', collections=[self.films])
        found = self.ask()
        channels = {r['name']: r['here'] for r in found['channel']['rows']}
        self.assertEqual((channels['News'], channels['Cinema'], channels['Local 1']), ('', 'Films', None))
        self.assertEqual(found['collection']['rows'][0]['here'], '')

    def test_a_hidden_channel_is_left_out_as_the_search_leaves_it_out(self):
        db.session.get(Channel, self.ids['Local 1']).hidden = True
        db.session.commit()
        self.assertNotIn('Local 1', [r['name'] for r in self.ask(kind='channel')['channel']['rows']])

    def test_one_kind_a_page_at_a_time(self):
        account = M3uAccount.query.first()
        for n in range(4):
            make_channel(account, name=f'Extra {n}', category_name='Local')
        db.session.commit()
        with mock.patch.object(output_add_view, 'PAGE', 3):
            first = self.ask(q='extra', kind='channel')['channel']
            second = self.ask(q='extra', kind='channel', page=first['next'])['channel']
            self.assertEqual(self.ask(kind='merged')['merged']['next'], 0)
        names = [r['name'] for r in first['rows'] + second['rows']]
        self.assertEqual((sorted(names), second['next']), ([f'Extra {n}' for n in range(4)], 0))

    def test_what_cannot_be_asked(self):
        bad = self.client.get(f'{API}/categories/{self.cat_id}/addable?kind=other')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.get(f'{API}/categories/{self.cat_id}/addable?page=0').status_code, 400)
        self.assertEqual(self.client.get(f'{API}/categories/999/addable').status_code, 404)

    def test_the_listing_it_makes_is_the_one_the_page_shows(self):
        self.add('Local 1')
        self.assertEqual(OutputListing.query.count(), 1)
        self.assertEqual(self.rows()['Local 1']['listing'], self.listing('Local 1').id)


if __name__ == '__main__':
    unittest.main()
