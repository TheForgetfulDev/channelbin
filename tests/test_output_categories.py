"""The IPTV output's categories as the owner arranges them on the Arrange page: their order, a
channel or group moved to another one and put back, categories made and deleted, an arrived one
forgotten, and "placed automatically" cleared (app/output_arrangement.py move_category,
move_item, make_category, delete_category, forget_category, mark_fine;
dev/docs/DESIGN-output-feed.md 16.2, 16.4; dev/changelog/1802). No dev/docs/BUGS.md entry: a
feature. Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_output_categories
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel, make_group  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, output_arrangement  # noqa: E402
from app.database import (OUTPUT_BUILTIN_UNCATEGORIZED, OUTPUT_CATEGORY_MADE,  # noqa: E402
                          OUTPUT_ITEM_FEED, Channel, OutputCategory, OutputItem)

USER, PASS = 'tv', 'tv-secret'
FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}
API = '/api/iptv-output/arrange'


class _CategoriesCase(unittest.TestCase):
    """Three provider categories in guide order - News (Alpha, Bravo), Sport (Charlie), Films (a
    group) - and nothing marked placed automatically, as after the first build's backfill."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        add_login(USER, PASS)
        self.account = make_account('Acct')
        self.alpha = make_channel(self.account, name='Alpha', in_guide=True, category_name='News')
        self.bravo = make_channel(self.account, name='Bravo', in_guide=True, category_name='News')
        self.charlie = make_channel(self.account, name='Charlie', in_guide=True, category_name='Sport')
        one = make_channel(self.account, name='One', category_name='Films')
        self.group = make_group('Movies', members=[one])
        self.group.in_guide = True
        for n, row in enumerate((self.alpha, self.bravo, self.charlie, self.group), start=1):
            row.guide_sort_order = n
        db.session.commit()
        # Feed ids from here on: the tests drop the session, which detaches the rows.
        self.alpha, self.bravo, self.charlie = (feed.feed_id_for_channel(c.id)
                                                for c in (self.alpha, self.bravo, self.charlie))
        self.group = feed.feed_id_for_group(self.group.id)
        output_arrangement.reconcile()
        output_arrangement.mark_fine()
        feed.forget_answers()

    # ── reading ──
    def get(self, path, **params):
        query = '&'.join(f'{k}={v}' for k, v in dict(params, username=USER, password=PASS).items())
        return self.client.get(f'{path}?{query}')

    def categories(self):
        return [(int(c['category_id']), c['category_name'])
                for c in self.get('/player_api.php', action='get_live_categories').get_json()]

    def streams(self):
        return [(s['num'], s['name'], int(s['category_id']))
                for s in self.get('/player_api.php', action='get_live_streams').get_json()]

    def groups_in_playlist(self):
        m3u = self.get('/get.php', type='m3u_plus').get_data(as_text=True)
        return [line.split('group-title="')[1].split('"')[0] for line in m3u.splitlines()
                if line.startswith('#EXTINF')]

    def cat(self, source):
        db.session.remove()
        return OutputCategory.query.filter_by(source_name=source).one()

    def item(self, fid):
        db.session.remove()
        return OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=fid).one()

    def page(self):
        db.session.remove()
        return self.client.get('/iptv-output/arrange').get_data(as_text=True)

    # ── writing ──
    def move_cat(self, cat_id, **where):
        return self.client.post(f'{API}/categories/{cat_id}/move', json=where)

    def move_item(self, item_id, category, **where):
        return self.client.post(f'{API}/items/{item_id}/move', json=dict(where, category=category))

    def make(self, name, **where):
        return self.client.post(f'{API}/categories', json=dict({'place': 'bottom'}, name=name, **where))


class CategoryOrderTests(_CategoriesCase):
    def test_the_player_follows_the_category_order_with_ids_that_stay(self):
        news, sport, films = self.cat('News').id, self.cat('Sport').id, self.cat('Films').id
        self.assertEqual(self.categories(), [(news, 'News'), (sport, 'Sport'), (films, 'Films')])
        self.streams()  # a kept answer the move must drop
        r = self.move_cat(films, place='top')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self.categories(), [(films, 'Films'), (news, 'News'), (sport, 'Sport')])
        self.assertEqual(self.streams(), [(1, 'Movies', films), (2, 'Alpha', news), (3, 'Bravo', news),
                                          (4, 'Charlie', sport)])
        self.assertEqual(self.groups_in_playlist(), ['Films', 'News', 'News', 'Sport'])
        self.move_cat(news, place='after', after=sport)
        self.assertEqual([c for c, _n in self.categories()], [films, sport, news])
        self.move_cat(films, place='bottom')
        self.assertEqual([c for c, _n in self.categories()], [sport, news, films])

    def test_a_move_clears_placed_automatically(self):
        cat = self.cat('Sport')
        cat.placed_auto = True
        db.session.commit()
        self.move_cat(cat.id, place='top')
        self.assertFalse(self.cat('Sport').placed_auto)

    def test_a_bad_move_is_refused_and_writes_nothing(self):
        news, sport = self.cat('News').id, self.cat('Sport').id
        self.assertEqual(self.move_cat(news, place='sideways').status_code, 400)
        self.assertEqual(self.move_cat(news, place='after').status_code, 400)
        self.assertEqual(self.move_cat(news, place='after', after=True).status_code, 400)
        self.assertEqual(self.move_cat(news, place='after', after=99999).status_code, 409)
        self.assertEqual(self.move_cat(news, place='after', after=news).status_code, 409)
        self.assertEqual(self.move_cat(99999, place='top').status_code, 404)
        self.assertEqual([c for c, _n in self.categories()][:2], [news, sport])


class MovingAChannelTests(_CategoriesCase):
    def test_a_channel_moved_to_another_category_is_sent_there(self):
        sport = self.cat('Sport').id
        alpha = self.item(self.alpha)
        r = self.move_item(alpha.id, sport, place='bottom')
        self.assertEqual(r.get_json(), {'success': True, 'category': 'Sport', 'home': False})
        self.assertIn(('Alpha', sport), [(n, c) for _num, n, c in self.streams()])
        self.assertEqual(self.groups_in_playlist(), ['News', 'Sport', 'Sport', 'Films'])
        # Its home is kept, and putting it back is a move to its home.
        moved = self.item(self.alpha)
        self.assertEqual(moved.home_category_id, self.cat('News').id)
        r = self.move_item(moved.id, moved.home_category_id, place='top')
        self.assertTrue(r.get_json()['home'])
        self.assertEqual([n for _num, n, _c in self.streams()], ['Alpha', 'Bravo', 'Charlie', 'Movies'])

    def test_a_group_moves_too_and_a_place_after_another(self):
        news = self.cat('News').id
        self.move_item(self.item(self.group).id, news, place='after', after=self.item(self.alpha).id)
        self.assertEqual([n for _num, n, _c in self.streams()], ['Alpha', 'Movies', 'Bravo', 'Charlie'])
        cats = self.categories()
        self.assertNotIn('Films', [n for _c, n in cats], 'a category with nothing in it is not sent')

    def test_reconcile_never_moves_it_back(self):
        """16.2: an item's category is fixed once placed; only the owner moves it."""
        sport = self.cat('Sport').id
        self.move_item(self.item(self.alpha).id, sport, place='top')
        output_arrangement.reconcile()
        self.assertEqual(self.item(self.alpha).category_id, sport)

    def test_a_move_clears_placed_automatically(self):
        alpha = self.item(self.alpha)
        alpha.placed_auto = True
        db.session.commit()
        self.move_item(alpha.id, alpha.category_id, place='bottom')
        self.assertFalse(self.item(self.alpha).placed_auto)

    def test_a_bad_move_is_refused(self):
        alpha = self.item(self.alpha).id
        sport = self.cat('Sport').id
        self.assertEqual(self.move_item(alpha, 99999, place='top').status_code, 404)
        self.assertEqual(self.move_item(99999, sport, place='top').status_code, 404)
        self.assertEqual(self.client.post(f'{API}/items/{alpha}/move', json={'place': 'top'}).status_code, 400)
        # An item that is not in the destination is no place to go after.
        bravo = self.item(self.bravo).id
        self.assertEqual(self.move_item(alpha, sport, place='after', after=bravo).status_code, 409)
        self.assertEqual(self.item(self.alpha).category_id, self.cat('News').id)


class MakingACategoryTests(_CategoriesCase):
    def test_a_made_category_is_sent_once_something_is_in_it(self):
        r = self.make('Locals', place='after', after=self.cat('News').id)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        made = r.get_json()['id']
        self.assertNotIn('Locals', [n for _c, n in self.categories()], 'empty, so not sent')
        self.move_item(self.item(self.charlie).id, made, place='top')
        self.assertEqual(self.categories(), [(self.cat('News').id, 'News'), (made, 'Locals'),
                                             (self.cat('Films').id, 'Films')])
        cat = db.session.get(OutputCategory, made)
        self.assertEqual((cat.origin, cat.source_key, cat.name), (OUTPUT_CATEGORY_MADE, None, 'Locals'))

    def test_its_name_is_checked(self):
        for bad in ('', '  ', 'Say "hi"', 'Two\nlines', 'x' * 101, None):
            self.assertEqual(self.make(bad).status_code, 400, repr(bad))
        self.assertEqual(self.make(' news ').status_code, 409, 'a name another category arrives with')
        self.assertEqual(self.make('Locals').status_code, 200)
        self.assertEqual(self.make('LOCALS').status_code, 409)
        self.assertEqual(self.client.post(f'{API}/categories', json={'name': 'X', 'place': 'up'}).status_code, 400)
        self.assertEqual(OutputCategory.query.filter_by(origin=OUTPUT_CATEGORY_MADE).count(), 1)


class DeletingACategoryTests(_CategoriesCase):
    def setUp(self):
        super().setUp()
        self.made = self.make('Locals').get_json()['id']
        self.move_item(self.item(self.alpha).id, self.made, place='bottom')
        self.move_item(self.item(self.charlie).id, self.made, place='bottom')

    def delete(self, cat_id, to='home'):
        return self.client.post(f'{API}/categories/{cat_id}/delete', json={'to': to})

    def test_back_to_where_each_arrived(self):
        r = self.delete(self.made)
        self.assertEqual(r.get_json(), {'success': True, 'moved': 2, 'logins_moved': 0})
        self.assertIsNone(db.session.get(OutputCategory, self.made))
        self.assertEqual(self.item(self.alpha).category_id, self.cat('News').id)
        self.assertEqual(self.item(self.charlie).category_id, self.cat('Sport').id)
        self.assertEqual([n for _num, n, _c in self.streams()], ['Bravo', 'Alpha', 'Charlie', 'Movies'],
                         'each goes to the end of the category it goes back to')

    def test_to_a_category_picked(self):
        films = self.cat('Films').id
        self.delete(self.made, to=films)
        self.assertEqual([self.item(r).category_id for r in (self.alpha, self.charlie)], [films, films])
        self.assertEqual([n for _num, n, _c in self.streams()], ['Bravo', 'Movies', 'Alpha', 'Charlie'])

    def test_an_item_whose_home_it_was_goes_to_uncategorized(self):
        alpha = self.item(self.alpha)
        alpha.home_category_id = self.made
        db.session.commit()
        self.delete(self.made)
        uncategorized = OutputCategory.query.filter_by(builtin=OUTPUT_BUILTIN_UNCATEGORIZED).one()
        alpha = self.item(self.alpha)
        self.assertEqual((alpha.category_id, alpha.home_category_id), (uncategorized.id, uncategorized.id))

    def test_no_item_is_left_naming_it(self):
        """Teardown: nothing keeps the deleted id as its category or its home."""
        self.item(self.bravo).home_category_id = self.made
        db.session.commit()
        self.delete(self.made, to=self.cat('Films').id)
        db.session.remove()
        self.assertEqual(OutputItem.query.filter((OutputItem.category_id == self.made)
                                                 | (OutputItem.home_category_id == self.made)).count(), 0)

    def test_what_cannot_be_deleted(self):
        news = self.cat('News').id
        self.assertEqual(self.delete(news).status_code, 400, 'one that arrives is forgotten, never deleted')
        self.assertEqual(self.delete(self.made, to=self.made).status_code, 409)
        self.assertEqual(self.delete(self.made, to=99999).status_code, 409)
        self.assertEqual(self.delete(self.made, to='elsewhere').status_code, 400)
        self.assertEqual(self.delete(99999).status_code, 404)
        self.assertIsNotNone(db.session.get(OutputCategory, self.made))


class AProviderDropsACategoryTests(_CategoriesCase):
    """16.2: a provider that stops sending a name moves nothing; the page says so, and the
    category can be forgotten once nothing is in it."""

    def setUp(self):
        super().setUp()
        Channel.query.filter(Channel.category_name == 'Sport').update({'category_name': 'Sports'})
        db.session.commit()
        output_arrangement.reconcile()

    def test_nothing_moves_and_the_page_says_so(self):
        sport = self.cat('Sport').id
        self.assertEqual(self.item(self.charlie).category_id, sport)
        self.assertIn((sport, 'Sport'), self.categories())
        self.assertIsNone(OutputCategory.query.filter_by(source_name='Sports').first(),
                          'a placed channel arriving under a new name makes no category')
        page = self.page()
        self.assertIn('>No longer sent</span>', page)
        self.assertIn('Nothing arrives as &#34;Sport&#34; any more: your IPTV provider sends no category by '
                      'that name, and no league is called that.', page)
        self.assertIn('players still see it as "Sport".', page)
        self.assertIn('Your IPTV provider now files it under "Sports". It stays here until you move it.', page)
        self.assertNotIn('data-act="cat-forget"', page, 'something is still in it')

    def test_the_notice_never_says_players_see_one_they_are_not_sent(self):
        Channel.query.filter(Channel.name == 'Charlie').update({'on_output': False})
        db.session.commit()
        page = self.page()
        self.assertNotIn('players still see it', page)
        self.assertIn('none of it is on the output right now, so players are not sent it.', page)

    def test_forgotten_once_empty(self):
        sport = self.cat('Sport').id
        forget = f'{API}/categories/{sport}/forget'
        self.assertEqual(self.client.post(forget, json={}).status_code, 409)
        self.move_item(self.item(self.charlie).id, self.cat('News').id, place='bottom')
        self.assertIn('data-act="cat-forget"', self.page())
        r = self.client.post(forget, json={})
        self.assertEqual(r.get_json(), {'success': True, 'source': 'Sport'})
        self.assertIsNone(db.session.get(OutputCategory, sport))
        self.assertEqual(self.item(self.charlie).home_category_id, self.cat('News').id,
                         'its home goes to where it is now')

    def test_one_something_still_arrives_in_is_not_forgotten(self):
        news = self.cat('News').id
        for item in OutputItem.query.filter_by(category_id=news):
            item.category_id = self.cat('Films').id
        db.session.commit()
        self.assertEqual(self.client.post(f'{API}/categories/{news}/forget', json={}).status_code, 409)

    def test_the_built_in_and_made_ones_are_not_forgotten(self):
        made = self.make('Locals').get_json()['id']
        self.assertEqual(self.client.post(f'{API}/categories/{made}/forget', json={}).status_code, 400)
        uncategorized = output_arrangement._Placer(output_arrangement.datetime.utcnow()).category(
            feed.UNCATEGORIZED, auto=False)
        db.session.commit()
        self.assertEqual(self.client.post(f'{API}/categories/{uncategorized.id}/forget', json={}).status_code, 400)


class PlacedAutomaticallyTests(_CategoriesCase):
    def setUp(self):
        super().setUp()
        make_channel(self.account, name='Delta', in_guide=True, category_name='Kids').guide_sort_order = 9
        db.session.commit()
        output_arrangement.reconcile()

    def delta(self):
        db.session.remove()
        return OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(
            Channel.query.filter_by(name='Delta').one().id)).one()

    def test_the_page_shows_it_and_each_way_clears_it(self):
        page = self.page()
        self.assertIn('2 things were placed automatically.', page)
        self.assertIn('data-show="auto">Placed automatically<span class="n">2</span>', page)
        r = self.client.post(f'{API}/items/{self.delta().id}/fine', json={})
        self.assertEqual(r.get_json(), {'success': True, 'cleared': 1})
        self.assertFalse(self.delta().placed_auto)
        self.assertIn('1 thing was placed automatically.', self.page())
        self.client.post(f'{API}/categories/{self.cat("Kids").id}/fine', json={})
        self.assertFalse(self.cat('Kids').placed_auto)
        self.assertNotIn('placed automatically.', self.page())

    def test_all_at_once(self):
        r = self.client.post(f'{API}/fine', json={})
        self.assertEqual(r.get_json()['cleared'], 2)
        self.assertEqual(OutputItem.query.filter_by(placed_auto=True).count()
                         + OutputCategory.query.filter_by(placed_auto=True).count(), 0)


class ThePageTests(_CategoriesCase):
    def test_its_controls(self):
        made = self.make('Locals').get_json()['id']
        self.move_item(self.item(self.alpha).id, made, place='bottom')
        page = self.page()
        self.assertIn('data-act="cat-new"', page)
        self.assertEqual(page.count('data-act="cat-up"'), 4)
        first = page.split('data-act="cat-up"')[1].split('>')[0]
        self.assertIn('disabled', first, 'the first category cannot go up')
        self.assertIn('Made by you', page)
        locals_card = page.split(f'data-cat="{made}"')[1].split('class="card oa-cat')[0]
        self.assertIn('data-act="cat-delete"', locals_card)
        self.assertIn('data-held="1"', page.split(f'data-cat="{made}"')[1].split('>')[0])
        alpha_row = page.split('data-real="Alpha"')[1].split('</tr>')[0]
        self.assertIn('It arrived in News.', alpha_row)
        self.assertIn(f'data-act="item-home" data-home="{self.cat("News").id}">Put back in News', alpha_row)
        self.assertIn('data-act="item-move"', alpha_row)


class OrderInsideACategoryTests(_CategoriesCase):
    """The order of the channels inside a category, set with a row's arrows and its menu's top
    and bottom (dev/changelog/1803, issue 81): numbers follow it 1 to n, feed ids and the TV
    Guide's order do not move."""

    def stream_ids(self):
        return [(s['num'], s['name'], int(s['stream_id']))
                for s in self.get('/player_api.php', action='get_live_streams').get_json()]

    def playlist_names(self):
        m3u = self.get('/get.php', type='m3u_plus').get_data(as_text=True)
        return [line.rsplit(',', 1)[1] for line in m3u.splitlines() if line.startswith('#EXTINF')]

    def test_the_player_numbers_follow_it_and_feed_ids_stay(self):
        news = self.cat('News').id
        self.assertEqual(self.stream_ids(), [(1, 'Alpha', self.alpha), (2, 'Bravo', self.bravo),
                                             (3, 'Charlie', self.charlie), (4, 'Movies', self.group)])
        r = self.move_item(self.item(self.bravo).id, news, place='top')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self.stream_ids(), [(1, 'Bravo', self.bravo), (2, 'Alpha', self.alpha),
                                             (3, 'Charlie', self.charlie), (4, 'Movies', self.group)])
        self.assertEqual(self.playlist_names(), ['Bravo', 'Alpha', 'Charlie', 'Movies'])
        self.move_item(self.item(self.bravo).id, news, place='bottom')
        self.assertEqual([n for _num, n, _id in self.stream_ids()], ['Alpha', 'Bravo', 'Charlie', 'Movies'])
        self.move_item(self.item(self.alpha).id, news, place='after', after=self.item(self.bravo).id)
        self.assertEqual([n for _num, n, _id in self.stream_ids()], ['Bravo', 'Alpha', 'Charlie', 'Movies'])

    def test_the_tv_guide_order_is_not_touched(self):
        """Decision 1: the output has its own order; guide_sort_order is never written here."""
        db.session.remove()
        before = {c.id: c.guide_sort_order for c in Channel.query.all()}
        self.move_item(self.item(self.bravo).id, self.cat('News').id, place='top')
        db.session.remove()
        self.assertEqual({c.id: c.guide_sort_order for c in Channel.query.all()}, before)

    def test_a_channel_out_of_the_guide_keeps_its_place(self):
        """A stored item the page does not list (out of the guide) keeps its place among the
        others, so turning it back on puts it where it was."""
        news = self.cat('News').id
        _kind, alpha_id = feed.decode_feed_id(self.alpha)
        db.session.get(Channel, alpha_id).in_guide = False
        db.session.commit()
        self.move_item(self.item(self.bravo).id, news, place='top')
        db.session.get(Channel, alpha_id).in_guide = True
        db.session.commit()
        self.assertEqual([n for _num, n, _id in self.stream_ids()][:2], ['Bravo', 'Alpha'])

    def test_a_move_after_a_channel_that_left_is_refused_and_writes_nothing(self):
        """The page was loaded, then the channel to go after left the category: 409, and the
        order stays as it was."""
        news, sport = self.cat('News').id, self.cat('Sport').id
        charlie = self.item(self.charlie).id
        self.move_item(charlie, news, place='bottom')
        self.move_item(charlie, sport, place='bottom')
        r = self.move_item(self.item(self.alpha).id, news, place='after', after=charlie)
        self.assertEqual(r.status_code, 409)
        self.assertIn('Reload the page', r.get_json()['error'])
        self.assertEqual([n for _num, n, _id in self.stream_ids()], ['Alpha', 'Bravo', 'Charlie', 'Movies'])

    def test_the_rows_arrows_and_menu(self):
        page = self.page()
        alpha_row = page.split('data-real="Alpha"')[1].split('</tr>')[0]
        bravo_row = page.split('data-real="Bravo"')[1].split('</tr>')[0]
        charlie_row = page.split('data-real="Charlie"')[1].split('</tr>')[0]
        up = lambda row: row.split('data-act="item-up"')[1].split('>')[0]  # noqa: E731
        down = lambda row: row.split('data-act="item-down"')[1].split('>')[0]  # noqa: E731
        self.assertIn('disabled', up(alpha_row), 'the first channel of a category cannot go up')
        self.assertNotIn('disabled', down(alpha_row))
        self.assertNotIn('disabled', up(bravo_row))
        self.assertIn('disabled', down(bravo_row), 'the last channel of a category cannot go down')
        self.assertIn('disabled', up(charlie_row))
        self.assertIn('disabled', down(charlie_row), 'alone in its category, it goes nowhere')
        self.assertNotIn('data-act="item-top"', alpha_row)
        self.assertIn('data-act="item-bottom">Move to the bottom of News', alpha_row)
        self.assertIn('data-act="item-top">Move to the top of News', bravo_row)
        self.assertNotIn('data-act="item-bottom"', bravo_row)
        self.assertIn('aria-label="Move Alpha up"', alpha_row)


class AMoveEndsNoPlayTests(_CategoriesCase):
    def test_moves_end_no_play(self):
        """16.8: an arrangement change moves no stream and ends no play."""
        before = feed._login_generation()
        with mock.patch.object(feed, '_finish') as finish, mock.patch.object(feed, 'stop_login') as stop:
            self.move_cat(self.cat('Films').id, place='top')
            self.move_item(self.item(self.alpha).id, self.cat('Sport').id, place='top')
            made = self.make('Locals').get_json()['id']
            self.client.post(f'{API}/categories/{made}/delete', json={'to': 'home'})
            self.streams()
        finish.assert_not_called()
        stop.assert_not_called()
        self.assertEqual(feed._login_generation()[0], before[0])


if __name__ == '__main__':
    unittest.main()
