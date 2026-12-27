"""One IPTV output login's own version of the arrangement: its own names, categories and orders,
stored only where it differs from everyone's, followed by everyone's everywhere else, each
difference put back by itself, and cleaned up with the login, the category or the channel it
names (app/output_arrangement.py, dev/docs/DESIGN-output-feed.md 16.6-16.8, dev/changelog/1804).
No dev/docs/BUGS.md entry: a feature. Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_output_login_arrangement
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, output_arrangement  # noqa: E402
from app.database import (OUTPUT_ITEM_FEED, OutputCategory, OutputFeedLogin, OutputItem,  # noqa: E402
                          OutputLoginCategory, OutputLoginItem)

FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}
API = '/api/iptv-output/arrange'
TV, MOM = ('tv', 'tv-secret'), ('mom', 'mom-secret')


class _LoginCase(unittest.TestCase):
    """Two logins, tv and mom, both getting everything. Three provider categories in guide
    order: News (Alpha, Bravo), Sport (Charlie, Echo), Films (Foxtrot)."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        self.tv_id = add_login(*TV, name='TV').id
        self.mom_id = add_login(*MOM, name='Mom').id
        self.account = make_account('Acct')
        self.account_id = self.account.id
        made = []
        for n, (name, cat) in enumerate((('Alpha', 'News'), ('Bravo', 'News'), ('Charlie', 'Sport'),
                                         ('Echo', 'Sport'), ('Foxtrot', 'Films')), start=1):
            ch = make_channel(self.account, name=name, in_guide=True, category_name=cat)
            ch.guide_sort_order = n
            made.append(ch)
        db.session.commit()
        self.fid = {c.name: feed.feed_id_of(c) for c in made}
        self.channel_id = {c.name: c.id for c in made}
        output_arrangement.reconcile()
        feed.forget_answers()

    # ── reading ──
    def get(self, who, path, **params):
        query = '&'.join(f'{k}={v}' for k, v in dict(params, username=who[0], password=who[1]).items())
        return self.client.get(f'{path}?{query}')

    def streams(self, who):
        return [(s['num'], s['name'], int(s['category_id']))
                for s in self.get(who, '/player_api.php', action='get_live_streams').get_json()]

    def names(self, who):
        return [name for _n, name, _c in self.streams(who)]

    def categories(self, who):
        return [c['category_name'] for c in self.get(who, '/player_api.php', action='get_live_categories').get_json()]

    def cat(self, source):
        db.session.remove()
        return OutputCategory.query.filter_by(source_name=source).one().id

    def item(self, name):
        db.session.remove()
        return OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=self.fid[name]).one().id

    def own_rows(self, login_id):
        db.session.remove()
        return (OutputLoginCategory.query.filter_by(login_id=login_id).count(),
                OutputLoginItem.query.filter_by(login_id=login_id).count(),
                db.session.get(OutputFeedLogin, login_id).category_order)

    # ── writing ──
    def post(self, path, **body):
        r = self.client.post(f'{API}{path}', json=body)
        return r

    def ok(self, path, **body):
        r = self.post(path, **body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()


class NameTests(_LoginCase):
    def test_a_login_name_reaches_that_login_only_and_a_later_change_for_everyone_does_not(self):
        bravo = self.item('Bravo')
        self.assertEqual(self.names(MOM), ['Alpha', 'Bravo', 'Charlie', 'Echo', 'Foxtrot'])
        done = self.ok(f'/items/{bravo}/name', name='Bravo for Mom', login=self.mom_id)
        self.assertEqual((done['name'], done['everyone'], done['renamed']), ('Bravo for Mom', 'Bravo', True))
        self.assertEqual(self.names(MOM)[1], 'Bravo for Mom')
        self.assertEqual(self.names(TV)[1], 'Bravo')
        # Everyone's name changes; Mom keeps hers, TV gets the new one.
        self.ok(f'/items/{bravo}/name', name='Bravo East')
        self.assertEqual(self.names(MOM)[1], 'Bravo for Mom')
        self.assertEqual(self.names(TV)[1], 'Bravo East')
        # Put back: Mom follows everyone's name again, whatever it is now.
        self.ok(f'/logins/{self.mom_id}/back', what='item-name', id=bravo)
        self.assertEqual(self.names(MOM)[1], 'Bravo East')
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))

    def test_the_login_gets_its_name_in_the_playlist_and_the_guide(self):
        self.ok(f'/items/{self.item("Alpha")}/name', name='Mom News', login=self.mom_id)
        m3u = self.get(MOM, '/get.php', type='m3u_plus').get_data(as_text=True)
        self.assertIn('tvg-name="Mom News"', m3u)
        self.assertNotIn('tvg-name="Mom News"', self.get(TV, '/get.php', type='m3u_plus').get_data(as_text=True))
        xml = self.get(MOM, '/xmltv.php').get_data(as_text=True)
        self.assertIn('<display-name>Mom News</display-name>', xml)

    def test_a_name_equal_to_everyones_stores_nothing(self):
        self.ok(f'/items/{self.item("Alpha")}/name', name='Alpha', login=self.mom_id)
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))
        self.ok(f'/categories/{self.cat("News")}/name', name='News', login=self.mom_id)
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))

    def test_a_category_name_for_one_login(self):
        news = self.cat('News')
        self.ok(f'/categories/{news}/name', name='Headlines', login=self.mom_id)
        self.assertEqual(self.categories(MOM), ['Headlines', 'Sport', 'Films'])
        self.assertEqual(self.categories(TV), ['News', 'Sport', 'Films'])
        # Clearing for the login goes back to everyone's, even for a category the owner made.
        self.ok(f'/categories/{news}/name', name=None, login=self.mom_id)
        self.assertEqual(self.categories(MOM), ['News', 'Sport', 'Films'])
        mine = self.ok('/categories', name='Locals', place='bottom')['id']
        self.ok(f'/categories/{mine}/name', name='Mom Locals', login=self.mom_id)
        self.ok(f'/categories/{mine}/name', name=None, login=self.mom_id)
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))

    def test_a_category_name_a_player_could_not_tell_apart_is_refused(self):
        news, sport = self.cat('News'), self.cat('Sport')
        # For a login: another category's name for everyone, and the login's own for another.
        self.assertEqual(self.post(f'/categories/{news}/name', name='sport', login=self.mom_id).status_code, 409)
        self.ok(f'/categories/{news}/name', name='Headlines', login=self.mom_id)
        r = self.post(f'/categories/{sport}/name', name='HEADLINES', login=self.mom_id)
        self.assertEqual(r.status_code, 409, r.get_data(as_text=True))
        # Another login may use it.
        self.ok(f'/categories/{sport}/name', name='Headlines', login=self.tv_id)
        # For everyone: a name a login has for another category, and a new category's name.
        self.ok(f'/logins/{self.tv_id}/back', what='category-name', id=sport)
        r = self.post(f'/categories/{self.cat("Films")}/name', name='Headlines')
        self.assertEqual(r.status_code, 409)
        self.assertIn('login', r.get_json()['error'])
        self.assertEqual(self.post('/categories', name='headlines', place='bottom').status_code, 409)
        # The same category's own login name is no clash for everyone's.
        self.ok(f'/categories/{news}/name', name='Headlines')


class CategoryOrderTests(_LoginCase):
    def test_a_login_order_of_the_categories(self):
        films = self.cat('Films')
        done = self.ok(f'/categories/{films}/move', place='top', login=self.mom_id)
        self.assertTrue(done['own'])
        self.assertEqual(self.categories(MOM), ['Films', 'News', 'Sport'])
        self.assertEqual(self.names(MOM), ['Foxtrot', 'Alpha', 'Bravo', 'Charlie', 'Echo'])
        self.assertEqual(self.categories(TV), ['News', 'Sport', 'Films'])
        # The everyone's mark is untouched by a login's move.
        db.session.remove()
        # Everyone's moves do not reach the login's order...
        self.ok(f'/categories/{self.cat("Sport")}/move', place='top')
        self.assertEqual(self.categories(TV), ['Sport', 'News', 'Films'])
        self.assertEqual(self.categories(MOM), ['Films', 'News', 'Sport'])
        # ...and putting it back makes the login follow everyone's again.
        self.ok(f'/logins/{self.mom_id}/back', what='categories')
        self.assertEqual(self.categories(MOM), ['Sport', 'News', 'Films'])

    def test_a_move_that_lands_on_everyones_order_stores_nothing(self):
        films = self.cat('Films')
        self.ok(f'/categories/{films}/move', place='top', login=self.mom_id)
        done = self.ok(f'/categories/{films}/move', place='bottom', login=self.mom_id)
        self.assertFalse(done['own'])
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))

    def test_a_category_added_later_lands_after_the_one_ahead_of_it_in_everyones_order(self):
        news = self.cat('News')
        self.ok(f'/categories/{self.cat("Films")}/move', place='top', login=self.mom_id)
        # A new category for everyone, right after News.
        self.ok('/categories', name='Locals', place='after', after=news)
        mine = self.cat_id_of('Locals')
        self.ok(f'/items/{self.item("Alpha")}/move', category=mine, place='bottom')
        self.assertEqual(self.categories(TV), ['News', 'Locals', 'Sport', 'Films'])
        self.assertEqual(self.categories(MOM), ['Films', 'News', 'Locals', 'Sport'])

    def cat_id_of(self, name):
        db.session.remove()
        return OutputCategory.query.filter_by(name=name).one().id


class ItemTests(_LoginCase):
    def test_moving_a_channel_to_another_category_for_one_login(self):
        news, sport = self.cat('News'), self.cat('Sport')
        charlie = self.item('Charlie')
        done = self.ok(f'/items/{charlie}/move', category=news, place='top', login=self.mom_id)
        self.assertEqual((done['category'], done['own']), ('News', True))
        self.assertEqual(self.streams(MOM)[:3], [(1, 'Charlie', news), (2, 'Alpha', news), (3, 'Bravo', news)])
        self.assertEqual(self.streams(TV)[2], (3, 'Charlie', sport))
        db.session.remove()
        own = OutputLoginItem.query.filter_by(login_id=self.mom_id).one()
        self.assertEqual(own.category_id, news)
        # Everyone's move of the same channel does not move it for Mom.
        self.ok(f'/items/{charlie}/move', category=self.cat('Films'), place='bottom')
        self.assertEqual(self.streams(MOM)[0], (1, 'Charlie', news))
        # Put back in everyone's category: where everyone has it now.
        self.ok(f'/logins/{self.mom_id}/back', what='item-category', id=charlie)
        self.assertEqual([n for n in self.names(MOM)], ['Alpha', 'Bravo', 'Echo', 'Foxtrot', 'Charlie'])

    def test_a_channel_dropped_last_in_another_category_stores_no_order(self):
        news = self.cat('News')
        self.ok(f'/items/{self.item("Charlie")}/move', category=news, place='bottom', login=self.mom_id)
        self.assertEqual(self.own_rows(self.mom_id), (0, 1, None))
        self.assertEqual(self.names(MOM), ['Alpha', 'Bravo', 'Charlie', 'Echo', 'Foxtrot'])

    def test_moving_back_to_where_everyone_has_it_stores_nothing(self):
        news, sport = self.cat('News'), self.cat('Sport')
        charlie = self.item('Charlie')
        self.ok(f'/items/{charlie}/move', category=news, place='top', login=self.mom_id)
        self.ok(f'/items/{charlie}/move', category=sport, place='top', login=self.mom_id)
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))

    def test_the_order_inside_a_category_for_one_login(self):
        news = self.cat('News')
        self.ok(f'/items/{self.item("Bravo")}/move', category=news, place='top', login=self.mom_id)
        self.assertEqual(self.names(MOM)[:2], ['Bravo', 'Alpha'])
        self.assertEqual(self.names(TV)[:2], ['Alpha', 'Bravo'])
        self.assertEqual(self.own_rows(self.mom_id)[:2], (1, 0))
        # Everyone's order inside News changing does not reach Mom's; Sport still follows.
        self.ok(f'/items/{self.item("Echo")}/move', category=self.cat('Sport'), place='top')
        self.assertEqual(self.names(MOM), ['Bravo', 'Alpha', 'Echo', 'Charlie', 'Foxtrot'])
        self.ok(f'/logins/{self.mom_id}/back', what='category-order', id=news)
        self.assertEqual(self.names(MOM), self.names(TV))
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))

    def test_a_channel_added_later_lands_after_the_one_ahead_of_it_in_everyones_order(self):
        news = self.cat('News')
        self.ok(f'/items/{self.item("Bravo")}/move', category=news, place='top', login=self.mom_id)
        account = db.session.get(type(self.account), self.account_id)
        delta = make_channel(account, name='Delta', in_guide=True, category_name='News')
        delta.guide_sort_order = 9
        db.session.commit()
        output_arrangement.reconcile()
        # Everyone: Alpha, Bravo, Delta. Mom: Bravo, Alpha, with Delta after Bravo, the channel
        # ahead of it in everyone's order.
        self.assertEqual(self.names(TV)[:3], ['Alpha', 'Bravo', 'Delta'])
        self.assertEqual(self.names(MOM)[:3], ['Bravo', 'Delta', 'Alpha'])

    def test_a_login_whose_channel_list_is_narrowed_is_numbered_after_its_order(self):
        self.ok(f'/items/{self.item("Bravo")}/move', category=self.cat('News'), place='top', login=self.mom_id)
        db.session.remove()
        row = db.session.get(OutputFeedLogin, self.mom_id)
        row.lineup = json.dumps([self.fid['Alpha'], self.fid['Bravo'], self.fid['Foxtrot']])
        db.session.commit()
        feed.forget_answers()
        self.assertEqual([(n, name) for n, name, _c in self.streams(MOM)],
                         [(1, 'Bravo'), (2, 'Alpha'), (3, 'Foxtrot')])

    def test_a_move_after_a_channel_the_login_has_elsewhere_is_refused(self):
        """"After Charlie" in Sport names a channel Mom has in News: it is in Sport for
        everyone, so only the login's own list can refuse it."""
        news, sport = self.cat('News'), self.cat('Sport')
        charlie = self.item('Charlie')
        self.ok(f'/items/{charlie}/move', category=news, place='top', login=self.mom_id)
        r = self.post(f'/items/{self.item("Echo")}/move', category=sport, place='after', after=charlie,
                      login=self.mom_id)
        self.assertEqual(r.status_code, 409, r.get_data(as_text=True))
        self.ok(f'/items/{self.item("Echo")}/move', category=sport, place='after', after=charlie)

    def test_a_channel_only_the_login_has_in_a_category_goes_last_when_its_list_does_not_name_it(self):
        """16.6: one in the category for this login only has no place in everyone's order
        there, so a stored list that does not name it puts it last."""
        news = self.cat('News')
        alpha, bravo, charlie = self.item('Alpha'), self.item('Bravo'), self.item('Charlie')
        db.session.add(OutputLoginItem(login_id=self.mom_id, item_id=charlie, category_id=news))
        db.session.add(OutputLoginCategory(login_id=self.mom_id, category_id=news,
                                           item_order=json.dumps([bravo, alpha])))
        db.session.commit()
        self.assertEqual(output_arrangement.Arrangement(self.mom_id).order_in(news), [bravo, alpha, charlie])

    def test_a_category_everyone_caught_up_with_is_not_shown_as_elsewhere(self):
        news = self.cat('News')
        charlie = self.item('Charlie')
        self.ok(f'/items/{charlie}/move', category=news, place='bottom', login=self.mom_id)
        self.ok(f'/items/{charlie}/move', category=news, place='bottom')
        db.session.remove()
        page = self.client.get(f'/iptv-output/arrange?login={self.mom_id}').get_data(as_text=True)
        self.assertNotIn('Moved here for Mom', page)
        self.assertNotIn('Everyone else has it in', page)


class CleanupTests(_LoginCase):
    def _give_mom_everything(self):
        news, films = self.cat('News'), self.cat('Films')
        self.ok(f'/items/{self.item("Alpha")}/name', name='A', login=self.mom_id)
        self.ok(f'/items/{self.item("Charlie")}/move', category=news, place='top', login=self.mom_id)
        self.ok(f'/categories/{films}/move', place='top', login=self.mom_id)
        self.ok(f'/categories/{news}/name', name='Headlines', login=self.mom_id)

    def test_deleting_a_login_deletes_what_it_had_of_its_own(self):
        self._give_mom_everything()
        self.assertNotEqual(self.own_rows(self.mom_id), (0, 0, None))
        r = self.client.delete(f'/api/iptv-output/logins/{self.mom_id}')
        self.assertEqual(r.status_code, 200)
        db.session.remove()
        self.assertEqual(OutputLoginCategory.query.filter_by(login_id=self.mom_id).count(), 0)
        self.assertEqual(OutputLoginItem.query.filter_by(login_id=self.mom_id).count(), 0)

    def test_deleting_a_category_sends_a_logins_channels_back_and_drops_its_rows(self):
        mine = self.ok('/categories', name='Locals', place='bottom')['id']
        self.ok(f'/items/{self.item("Charlie")}/move', category=mine, place='bottom', login=self.mom_id)
        self.ok(f'/categories/{mine}/name', name='Mom Locals', login=self.mom_id)
        self.assertIn('Mom Locals', self.categories(MOM))
        done = self.ok(f'/categories/{mine}/delete', to='home')
        self.assertEqual(done['logins_moved'], 1)
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))
        self.assertEqual(self.names(MOM), self.names(TV))

    def test_an_empty_one_nobody_sends_stays_while_a_login_has_something_in_it(self):
        from app.database import Channel
        sport = self.cat('Sport')
        # The provider stops sending Sport: its channels arrive as News and are moved there for
        # everyone. Mom still has Charlie in Sport.
        for name in ('Charlie', 'Echo'):
            self.ok(f'/items/{self.item(name)}/move', category=self.cat('News'), place='bottom')
            db.session.remove()
            db.session.get(Channel, self.channel_id[name]).category_name = 'News'
            db.session.commit()
        self.ok(f'/items/{self.item("Charlie")}/move', category=sport, place='top', login=self.mom_id)
        later = output_arrangement.datetime.utcnow() + 2 * output_arrangement.LEFTOVER_KEEP
        output_arrangement.reconcile(now=later)
        self.assertIsNotNone(db.session.get(OutputCategory, sport), 'Mom still has a channel in it')
        self.ok(f'/logins/{self.mom_id}/back', what='item-category', id=self.item('Charlie'))
        output_arrangement.reconcile(now=later)
        db.session.remove()
        self.assertIsNone(db.session.get(OutputCategory, sport))

    def test_a_deleted_channel_takes_the_logins_rows_with_it(self):
        self.ok(f'/items/{self.item("Alpha")}/name', name='A', login=self.mom_id)
        item_id = self.item('Alpha')
        output_arrangement.forget_items(feed_ids=[self.fid['Alpha']])
        db.session.commit()
        self.assertEqual(OutputLoginItem.query.filter_by(item_id=item_id).count(), 0)

    def test_reconcile_drops_a_gone_items_login_rows(self):
        from app.database import Channel
        self.ok(f'/items/{self.item("Alpha")}/name', name='A', login=self.mom_id)
        item_id = self.item('Alpha')
        db.session.delete(db.session.get(Channel, self.channel_id['Alpha']))
        db.session.commit()
        output_arrangement.reconcile()
        db.session.remove()
        self.assertIsNone(db.session.get(OutputItem, item_id))
        self.assertEqual(OutputLoginItem.query.filter_by(item_id=item_id).count(), 0)

    def test_putting_everything_back(self):
        self._give_mom_everything()
        self.ok(f'/logins/{self.mom_id}/back', what='all')
        self.assertEqual(self.own_rows(self.mom_id), (0, 0, None))
        self.assertEqual(self.streams(MOM), self.streams(TV))


class CacheAndPlayTests(_LoginCase):
    def login(self, who):
        db.session.remove()
        return feed.feed_login_for(feed.feed_config(), *who)

    def test_logins_nobody_arranged_share_one_kept_answer(self):
        self.assertEqual(feed.login_key(self.login(TV)), feed.login_key(self.login(MOM)))
        self.ok(f'/items/{self.item("Alpha")}/name', name='A', login=self.mom_id)
        tv, mom = self.login(TV), self.login(MOM)
        self.assertFalse(tv.arranged)
        self.assertTrue(mom.arranged)
        self.assertNotEqual(feed.login_key(tv), feed.login_key(mom))
        self.assertEqual(feed.login_key(mom)[-1], self.mom_id)
        self.assertIsNone(feed.login_key(tv)[-1])
        # A login whose only difference is its category order is arranged too.
        self.ok(f'/categories/{self.cat("Films")}/move', place='top', login=self.tv_id)
        self.assertTrue(self.login(TV).arranged)

    def test_an_arrangement_change_ends_no_play(self):
        before = feed._login_generation()
        self.ok(f'/items/{self.item("Alpha")}/name', name='A', login=self.mom_id)
        self.ok(f'/items/{self.item("Charlie")}/move', category=self.cat('News'), place='top', login=self.mom_id)
        self.ok(f'/categories/{self.cat("Films")}/move', place='top', login=self.mom_id)
        self.ok(f'/logins/{self.mom_id}/back', what='all')
        self.assertEqual(feed._login_generation(), before)


class RouteTests(_LoginCase):
    def test_changes_for_everyone_alone_are_refused_with_a_login(self):
        mine = self.ok('/categories', name='Locals', place='bottom')['id']
        for path, body in ((f'/categories/{mine}/delete', {'to': 'home'}),
                           (f'/categories/{mine}/hidden', {'hidden': True}),
                           (f'/categories/{mine}/sort', {'sort': 'name'}), ('/sort', {'sort': 'name'})):
            r = self.post(path, login=self.mom_id, **body)
            self.assertEqual(r.status_code, 409, path)
        self.assertIsNotNone(db.session.get(OutputCategory, mine))

    def test_a_bad_or_gone_login(self):
        alpha = self.item('Alpha')
        self.assertEqual(self.post(f'/items/{alpha}/name', name='A', login='mom').status_code, 400)
        self.assertEqual(self.post(f'/items/{alpha}/name', name='A', login=True).status_code, 400)
        self.assertEqual(self.post(f'/items/{alpha}/name', name='A', login=999).status_code, 404)
        self.assertEqual(self.post(f'/categories/{self.cat("News")}/move', place='top', login=999).status_code, 404)
        self.assertEqual(self.post('/logins/999/back', what='all').status_code, 404)
        self.assertEqual(self.post(f'/logins/{self.mom_id}/back', what='nonsense', id=1).status_code, 400)
        self.assertEqual(self.post(f'/logins/{self.mom_id}/back', what='item-name').status_code, 400)


class PageTests(_LoginCase):
    def page(self, login=None):
        db.session.remove()
        url = '/iptv-output/arrange' + (f'?login={login}' if login is not None else '')
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def test_the_picker_and_a_logins_differences(self):
        page = self.page()
        self.assertIn('id="oa-who"', page)
        self.assertNotIn('has some things of', page)
        self.ok(f'/items/{self.item("Alpha")}/name', name='Mom News', login=self.mom_id)
        self.ok(f'/items/{self.item("Charlie")}/move', category=self.cat('News'), place='top', login=self.mom_id)
        self.ok(f'/categories/{self.cat("Films")}/move', place='top', login=self.mom_id)
        page = self.page()
        self.assertIn('Mom (has its own)', page)
        page = self.page(self.mom_id)
        self.assertIn('data-login="%d"' % self.mom_id, page)
        self.assertIn('data-tip="Own for Mom.&#10;For Mom: its own order and channels moved in.">Own for Mom</span>', page)
        self.assertIn('data-tip="Own for Mom.&#10;For Mom: its own place in the list.">Own for Mom</span>', page)
        self.assertIn('<span class="oa-real">In ChannelBin: Alpha</span>', page)
        db.session.remove()
        news = self.client.get(f'/iptv-output/arrange/{self.cat("News")}?login={self.mom_id}').get_data(as_text=True)
        items = {it['real']: it for it in json.loads(news.split('id="ct-boot">')[1].split('</script>')[0])['items']}
        self.assertEqual((items['Alpha']['own_name'], items['Alpha']['everyone'], items['Alpha']['name']),
                         (True, 'Alpha', 'Mom News'))
        self.assertEqual((items['Charlie']['own_cat'], items['Charlie']['everyone_cat']), (True, 'Sport'))
        self.assertIn("Use Everyone's category order", page)
        self.assertIn('Put everything back', page)
        self.assertIn('follows Everyone except for 1 channel name, 1 channel in another category, '
                      'the order of the categories and the order inside News.', page)

    def test_a_made_categorys_delete_is_offered_disabled_for_a_login(self):
        self.ok('/categories', name='Locals', place='bottom')
        page = self.page(self.mom_id)
        self.assertIn('Delete (arrange for Everyone to do this)', page)
        self.assertIn('aria-disabled="true" data-why="Deleting a category', page)
        self.assertNotIn('(arrange for Everyone to do this)', self.page())

    def test_a_login_view_shows_what_it_gets_numbered_as_it_gets_it(self):
        db.session.remove()
        row = db.session.get(OutputFeedLogin, self.mom_id)
        row.lineup_except = json.dumps([self.fid['Alpha']])
        db.session.commit()
        page = self.page(self.mom_id)
        self.assertIn('Mom gets 4 of the 5 channels on the output', page)
        self.assertNotIn('data-name="Alpha"', page)
        self.assertRegex(page, r'data-num="1" data-name="Bravo"')

    def test_the_bar_counts_what_the_logins_own_accounts_leave_out(self):
        other = make_account('Other')
        db.session.remove()
        row = db.session.get(OutputFeedLogin, self.mom_id)
        row.accounts = json.dumps([other.id])
        db.session.commit()
        page = self.page(self.mom_id)
        self.assertIn('Mom gets 0 of the 5 channels on the output', page)
        self.assertIn('Choose channels and Choose accounts', page)

    def test_the_bar_names_a_difference_on_a_channel_the_login_does_not_get(self):
        self.ok(f'/items/{self.item("Alpha")}/name', name='Mom News', login=self.mom_id)
        db.session.remove()
        row = db.session.get(OutputFeedLogin, self.mom_id)
        row.lineup_except = json.dumps([self.fid['Alpha']])
        db.session.commit()
        page = self.page(self.mom_id)
        self.assertIn('follows Everyone except for 1 channel name.', page)
        self.assertNotIn('arranged exactly as for Everyone', page)

    def test_a_gone_login_shows_everyone(self):
        page = self.page(999)
        self.assertIn('That login no longer exists.', page)
        self.assertIn('data-login=""', page)

    def test_the_iptv_output_page_links_each_login_and_marks_one_arranged(self):
        db.session.remove()
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn(f'/iptv-output/arrange?login={self.mom_id}', page)
        self.assertNotIn('Arranged its own way', page)
        self.ok(f'/items/{self.item("Alpha")}/name', name='A', login=self.mom_id)
        db.session.remove()
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('Arranged its own way', page)


if __name__ == '__main__':
    unittest.main()
