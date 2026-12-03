"""The IPTV output's two sorts and a hidden category (DESIGN-output-feed.md 16.10,
dev/changelog/1866): Sort categories by, a category's own sort for its channels with In
provider's order read from `channels.provider_position`, an arrow on a sorted list switching it
to Manual from the order shown, hiding a category from every player while its channels keep
their switches, a tune-in to one refused, and the plays of its channels ended by name. Also the
sync writing the provider's position and migration 166. No dev/docs/BUGS.md entry: a feature.
Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_output_sorts
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel, make_group  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, output_arrangement  # noqa: E402
from app.database import (OUTPUT_ITEM_FEED, Channel, OutputArrangementState,  # noqa: E402
                          OutputCategory, OutputItem)

USER, PASS = 'tv', 'tv-secret'
FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}
API = '/api/iptv-output/arrange'


class _SortCase(unittest.TestCase):
    """One provider category, News, holding Charlie, Alpha and Bravo in that guide order, with
    the provider listing them Bravo (1), Charlie (2), Alpha (3); and Sport (Delta), Films (a
    group of two channels at provider places 7 and 5)."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        self.login_id = add_login(USER, PASS).id
        self.account = make_account('Acct')
        self.account_id = self.account.id
        rows = {}
        for n, (name, cat, place, score) in enumerate(
                (('Charlie', 'News', 2, 40.0), ('Alpha', 'News', 3, None), ('Bravo', 'News', 1, 90.0),
                 ('Delta', 'Sport', 4, 50.0)), start=1):
            ch = make_channel(self.account, name=name, in_guide=True, category_name=cat)
            ch.guide_sort_order, ch.provider_position, ch.health_score = n, place, score
            rows[name] = ch
        one = make_channel(self.account, name='One', category_name='Films')
        one.provider_position, one.health_score = 7, 30.0
        two = make_channel(self.account, name='Two', category_name='Films')
        two.provider_position, two.health_score = 5, 70.0
        group = make_group('Movies', members=[one, two])
        group.in_guide, group.guide_sort_order = True, 9
        db.session.commit()
        self.fid = {name: feed.feed_id_for_channel(ch.id) for name, ch in rows.items()}
        self.fid['Movies'] = feed.feed_id_for_group(group.id)
        output_arrangement.reconcile()
        feed.forget_answers()

    # ── reading ──
    def get(self, path, **params):
        query = '&'.join(f'{k}={v}' for k, v in dict(params, username=USER, password=PASS).items())
        return self.client.get(f'{path}?{query}')

    def names(self):
        feed.forget_answers()
        return [s['name'] for s in self.get('/player_api.php', action='get_live_streams').get_json()]

    def numbered(self):
        feed.forget_answers()
        return [(s['num'], s['name']) for s in self.get('/player_api.php', action='get_live_streams').get_json()]

    def categories(self):
        feed.forget_answers()
        return [c['category_name'] for c in self.get('/player_api.php', action='get_live_categories').get_json()]

    def cat(self, source):
        db.session.remove()
        return OutputCategory.query.filter_by(source_name=source).one()

    def item(self, name):
        db.session.remove()
        return OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=self.fid[name]).one()

    def post(self, path, **body):
        return self.client.post(f'{API}{path}', json=body)

    def ok(self, path, **body):
        r = self.post(path, **body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()


class ItemSortTests(_SortCase):
    def test_a_providers_category_starts_in_the_providers_order(self):
        self.assertEqual(self.cat('News').item_sort, 'provider')
        self.assertEqual(self.names()[:3], ['Bravo', 'Charlie', 'Alpha'])

    def test_name_score_and_date_added_and_which_way(self):
        news = self.cat('News').id
        self.ok(f'/categories/{news}/sort', sort='name', dir=1)
        self.assertEqual(self.names()[:3], ['Alpha', 'Bravo', 'Charlie'])
        self.ok(f'/categories/{news}/sort', sort='name', dir=-1)
        self.assertEqual(self.names()[:3], ['Charlie', 'Bravo', 'Alpha'])
        self.ok(f'/categories/{news}/sort', sort='score', dir=-1)
        self.assertEqual(self.names()[:3], ['Bravo', 'Charlie', 'Alpha'], 'best first, unscored last')
        self.ok(f'/categories/{news}/sort', sort='score', dir=1)
        self.assertEqual(self.names()[:3], ['Charlie', 'Bravo', 'Alpha'], 'worst first, unscored still last')
        for name, minutes in (('Charlie', 3), ('Alpha', 1), ('Bravo', 2)):
            self.item(name).created_at = datetime.utcnow() - timedelta(minutes=minutes)
            db.session.commit()
        self.ok(f'/categories/{news}/sort', sort='added', dir=-1)
        self.assertEqual(self.names()[:3], ['Alpha', 'Bravo', 'Charlie'], 'newest first')

    def test_the_name_sort_reads_the_name_everyone_is_sent(self):
        news = self.cat('News').id
        self.ok(f'/items/{self.item("Charlie").id}/name', name='Aardvark TV')
        self.ok(f'/categories/{news}/sort', sort='name', dir=1)
        self.assertEqual(self.names()[:3], ['Aardvark TV', 'Alpha', 'Bravo'])

    def test_a_group_goes_by_its_earliest_channel_and_best_score(self):
        keys = output_arrangement.sort_keys(feed.catalog(everything=True),
                                            {(i.item_kind, i.item_id): i for i in OutputItem.query.all()})
        self.assertEqual(keys[self.item('Movies').id][1:], (70.0, 5))

    def test_an_arrow_on_a_sorted_category_starts_from_what_is_shown_and_goes_manual(self):
        news = self.cat('News').id
        answer = self.ok(f'/items/{self.item("Alpha").id}/move', category=news, place='top')
        self.assertTrue(answer['manual'])
        self.assertEqual(self.cat('News').item_sort, 'manual')
        self.assertEqual(self.names()[:3], ['Alpha', 'Bravo', 'Charlie'],
                         "the provider's order, with Alpha moved to the top")

    def test_picking_manual_keeps_the_order_shown(self):
        news = self.cat('News').id
        self.ok(f'/categories/{news}/sort', sort='manual')
        self.assertEqual(self.names()[:3], ['Bravo', 'Charlie', 'Alpha'])
        db.session.get(Channel, feed.decode_feed_id(self.fid['Charlie'])[1]).provider_position = 0
        db.session.commit()
        self.assertEqual(self.names()[:3], ['Bravo', 'Charlie', 'Alpha'], 'Manual reads positions only')

    def test_a_channel_moved_into_a_sorted_category_goes_where_the_sort_puts_it(self):
        news = self.cat('News').id
        db.session.get(Channel, feed.decode_feed_id(self.fid['Delta'])[1]).provider_position = 2
        db.session.commit()
        answer = self.ok(f'/items/{self.item("Delta").id}/move', category=news, place='bottom')
        self.assertEqual((answer['sorted'], answer['manual']), (True, False))
        self.assertEqual(self.names()[:4], ['Bravo', 'Charlie', 'Delta', 'Alpha'],
                         "Delta ties Charlie at the provider's second place and goes after it, not last")

    def test_a_logins_arrows_leave_everyones_sort_alone(self):
        news = self.cat('News').id
        self.ok(f'/items/{self.item("Alpha").id}/move', category=news, place='top', login=self.login_id)
        self.assertEqual(self.cat('News').item_sort, 'provider')
        self.assertEqual(self.names()[:3], ['Alpha', 'Bravo', 'Charlie'], "the login's own order")

    def test_what_each_kind_of_category_offers(self):
        made = self.ok('/categories', name='Mine', place='bottom')['id']
        self.assertEqual(db.session.get(OutputCategory, made).item_sort, 'manual')
        self.assertEqual(self.post(f'/categories/{made}/sort', sort='provider').status_code, 400)
        self.ok(f'/categories/{made}/sort', sort='score', dir=-1)
        uncategorized = output_arrangement._Placer(datetime.utcnow()).category(
            feed.UNCATEGORIZED, output_arrangement.SENDER_PROVIDER)
        league = output_arrangement._Placer(datetime.utcnow()).category(
            'NHL', output_arrangement.SENDER_LEAGUE)
        db.session.commit()
        self.assertEqual(uncategorized.item_sort, 'provider')
        self.assertIsNone(league.item_sort)
        self.assertEqual(self.post(f'/categories/{league.id}/sort', sort='name').status_code, 400)

    def test_bad_bodies_and_a_login_are_refused(self):
        news = self.cat('News').id
        self.assertEqual(self.post(f'/categories/{news}/sort', sort='sideways').status_code, 400)
        self.assertEqual(self.post(f'/categories/{news}/sort', sort='name', dir=0).status_code, 400)
        self.assertEqual(self.post(f'/categories/{news}/sort', sort='name', dir=True).status_code, 400)
        self.assertEqual(self.post(f'/categories/{news}/sort', sort='name', login=self.login_id).status_code, 409)
        self.assertEqual(self.post('/categories/99999/sort', sort='name').status_code, 404)


class CategorySortTests(_SortCase):
    def test_manual_until_one_is_picked(self):
        self.assertIsNone(db.session.get(OutputArrangementState, 1))
        self.assertEqual(self.categories(), ['News', 'Sport', 'Films'])

    def test_name_date_added_and_date_changed(self):
        self.ok('/sort', sort='name', dir=1)
        self.assertEqual(self.categories(), ['Films', 'News', 'Sport'])
        self.ok('/sort', sort='name', dir=-1)
        self.assertEqual(self.categories(), ['Sport', 'News', 'Films'])
        now = datetime.utcnow()
        for source, hours in (('News', 1), ('Sport', 3), ('Films', 2)):
            cat = self.cat(source)
            cat.created_at = cat.changed_at = now - timedelta(hours=hours)
            db.session.commit()
        self.ok('/sort', sort='added', dir=-1)
        self.assertEqual(self.categories(), ['News', 'Films', 'Sport'])
        self.ok('/sort', sort='changed', dir=-1)
        self.ok(f'/categories/{self.cat("Sport").id}/name', name='Sports')
        self.assertEqual(self.categories(), ['Sports', 'News', 'Films'], 'a rename moves Date changed')

    def test_an_arrow_switches_to_manual_from_the_sorted_order(self):
        self.ok('/sort', sort='name', dir=1)
        answer = self.ok(f'/categories/{self.cat("Sport").id}/move', place='top')
        self.assertTrue(answer['manual'])
        self.assertEqual(db.session.get(OutputArrangementState, 1).category_sort, 'manual')
        self.assertEqual(self.categories(), ['Sport', 'Films', 'News'])

    def test_a_logins_move_leaves_everyones_sort_alone(self):
        self.ok('/sort', sort='name', dir=1)
        self.ok(f'/categories/{self.cat("Sport").id}/move', place='top', login=self.login_id)
        self.assertEqual(db.session.get(OutputArrangementState, 1).category_sort, 'name')

    def test_bad_ones_are_refused(self):
        self.assertEqual(self.post('/sort', sort='score').status_code, 400)
        self.assertEqual(self.post('/sort', sort='name', login=self.login_id).status_code, 409)


class ChangedAtTests(_SortCase):
    def test_a_channel_moving_in_or_out_moves_both_categories(self):
        old = datetime.utcnow() - timedelta(days=2)
        for source in ('News', 'Sport'):
            self.cat(source).changed_at = old
            db.session.commit()
        self.ok(f'/items/{self.item("Delta").id}/move', category=self.cat('News').id, place='bottom')
        self.assertGreater(self.cat('News').changed_at, old)
        self.assertGreater(self.cat('Sport').changed_at, old)

    def test_a_channel_deleted_with_its_row_moves_it(self):
        old = datetime.utcnow() - timedelta(days=2)
        self.cat('Sport').changed_at = old
        db.session.commit()
        output_arrangement.forget_items(feed_ids=[self.fid['Delta']])
        db.session.commit()
        self.assertGreater(self.cat('Sport').changed_at, old)

    def test_a_new_channel_arriving_moves_it(self):
        old = datetime.utcnow() - timedelta(days=2)
        self.cat('Sport').changed_at = old
        db.session.commit()
        from app.database import Account
        make_channel(db.session.get(Account, self.account_id), name='Echo', in_guide=True, category_name='Sport')
        db.session.commit()
        output_arrangement.reconcile()
        self.assertGreater(self.cat('Sport').changed_at, old)


class HiddenCategoryTests(_SortCase):
    def test_a_hidden_category_sends_nothing_and_the_numbers_move_up(self):
        before = self.numbered()
        self.assertEqual(before[:4], [(1, 'Bravo'), (2, 'Charlie'), (3, 'Alpha'), (4, 'Delta')])
        self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=True)
        self.assertEqual(self.numbered(), [(1, 'Delta'), (2, 'Movies')])
        self.assertEqual(self.categories(), ['Sport', 'Films'])
        db.session.remove()
        self.assertTrue(all(c.on_output for c in Channel.query.filter_by(category_name='News')),
                        "hiding a category never writes its channels' switches")
        self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=False)
        self.assertEqual(self.numbered(), before)

    def test_a_login_with_the_channel_in_its_own_category_still_gets_it(self):
        self.ok(f'/items/{self.item("Alpha").id}/move', category=self.cat('Sport').id, place='top',
                login=self.login_id)
        self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=True)
        self.assertEqual(self.names(), ['Alpha', 'Delta', 'Movies'])
        self.assertEqual(output_arrangement.hidden_category_of(self.fid['Alpha'], self.login_id), '')
        self.assertEqual(output_arrangement.hidden_category_of(self.fid['Alpha']), 'News')

    def test_a_tune_in_is_refused_by_name(self):
        self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=True)
        with mock.patch.object(feed, 'start_session') as start:
            resp = self.client.head(f'/live/{USER}/{PASS}/{self.fid["Bravo"]}.ts')
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(start.called)
        resp = self.client.head(f'/live/{USER}/{PASS}/{self.fid["Delta"]}.ts')
        self.assertEqual(resp.status_code, 200)
        with self.assertRaises(feed.FeedRefused) as refused:
            feed._start_session(self.fid['Bravo'], '192.168.1.23', None, False, 'player')
        self.assertIn('its category "News" is hidden from IPTV players', str(refused.exception))

    def test_hiding_ends_the_plays_of_its_channels_by_name(self):
        s = feed.RelaySession(
            id=f's-{time.monotonic_ns()}', feed_id=self.fid['Bravo'], label='channel (Bravo)',
            client='192.168.1.23', group_id=None, channel_id=None, channel_name='Bravo',
            account_id=self.account.id, ring=feed.Ring(1024, 0), started_mono=time.monotonic() - 90,
            app=self.t.app)
        s.state = feed.STATE_STREAMING
        other = feed.RelaySession(
            id=f's-{time.monotonic_ns()}', feed_id=self.fid['Delta'], label='channel (Delta)',
            client='192.168.1.24', group_id=None, channel_id=None, channel_name='Delta',
            account_id=self.account.id, ring=feed.Ring(1024, 0), started_mono=time.monotonic() - 90,
            app=self.t.app)
        other.state = feed.STATE_STREAMING
        with feed._lock:
            feed._sessions[s.id] = s
            feed._sessions[other.id] = other
        answer = self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=True)
        self.assertEqual(answer['cut'], 1)
        self.assertEqual((s.live, s.reason), (False, feed.REASON_CATEGORY_HIDDEN))
        self.assertTrue(other.live, 'a play in another category is left alone')
        self.assertIn(feed.REASON_CATEGORY_HIDDEN, feed.CREDITED_ENDS)
        self.assertTrue(feed.REASON_TEXT[feed.REASON_CATEGORY_HIDDEN])
        self.assertEqual(self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=True)['cut'], 0,
                         'hiding a hidden category cuts nothing')

    def test_a_login_row_naming_a_gone_category_follows_everyones(self):
        from app.database import OutputLoginItem
        db.session.add(OutputLoginItem(login_id=self.login_id, item_id=self.item('Alpha').id, category_id=99999))
        db.session.commit()
        self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=True)
        self.assertEqual(output_arrangement.hidden_category_of(self.fid['Alpha'], self.login_id), 'News')

    def test_the_iptv_output_page_says_why_and_counts_it_off(self):
        self.ok(f'/categories/{self.cat("News").id}/hidden', hidden=True)
        db.session.remove()
        page = self.client.get('/iptv-output').get_data(as_text=True)
        self.assertRegex(page, r'<span class="sk">Hidden</span><span class="sv tip-plain"[^>]*>\d+ channels?</span>')
        self.assertNotIn('>0 channels</span></div>\n        <div class="srow"><span class="sk">Cannot play', page)
        news = self.client.get(f'/iptv-output/arrange/{self.cat("News").id}').get_data(as_text=True)
        items = json.loads(news.split('id="ct-boot">')[1].split('</script>')[0])['items']
        self.assertTrue(items)
        self.assertEqual({it['status'] for it in items}, {'cathid'})
        self.assertTrue(all('its category "News" is hidden from IPTV players' in it['plays']['text'] or not it['plays']['warn']
                            for it in items))

    def test_bad_bodies_and_a_login_are_refused(self):
        news = self.cat('News').id
        self.assertEqual(self.post(f'/categories/{news}/hidden', hidden='yes').status_code, 400)
        self.assertEqual(self.post(f'/categories/{news}/hidden', hidden=True, login=self.login_id).status_code, 409)
        self.assertEqual(self.post('/categories/99999/hidden', hidden=True).status_code, 404)
        self.assertFalse(self.cat('News').hidden)


class ProviderPositionTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.account_id = make_account('Acct').id

    def upsert(self, streams):
        from app.accounts import _upsert_channels
        from app.config import load_config
        from app.database import Account
        _upsert_channels(db.session.get(Account, self.account_id), streams, load_config())
        db.session.commit()

    def positions(self):
        db.session.remove()
        return {c.name: c.provider_position for c in Channel.query.filter_by(account_id=self.account_id)}

    def stream(self, sid, **extra):
        return dict({'stream_id': sid, 'name': f'ch{sid}',
                     '_stream_url': f'http://example.test/live/u/p/{sid}.ts'}, **extra)

    def test_xtreams_num_else_the_place_in_the_list(self):
        self.upsert([self.stream(1, num=12), self.stream(2, num='7'), self.stream(3), self.stream(4, num=0)])
        self.assertEqual(self.positions(), {'ch1': 12, 'ch2': 7, 'ch3': 3, 'ch4': 4})

    def test_a_new_place_alone_is_no_change_to_the_channel(self):
        self.upsert([self.stream(1), self.stream(2)])
        db.session.remove()
        stamped = {c.name: (c.updated_at, c.search_text_updated_at)
                   for c in Channel.query.filter_by(account_id=self.account_id)}
        self.upsert([self.stream(9), self.stream(1), self.stream(2)])
        self.assertEqual(self.positions(), {'ch1': 2, 'ch2': 3, 'ch9': 1})
        db.session.remove()
        for c in Channel.query.filter_by(account_id=self.account_id):
            if c.name in stamped:
                self.assertEqual((c.updated_at, c.search_text_updated_at), stamped[c.name], c.name)


class MigrationTests(unittest.TestCase):
    """Step 166 over the tables as step 165 left them."""

    def test_defaults_and_the_dropped_mark(self):
        from app import migrations
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(os.unlink, path)
        conn = sqlite3.connect(path)
        cur = conn.cursor()
        cur.executescript("""
            CREATE TABLE output_categories (id INTEGER PRIMARY KEY AUTOINCREMENT, origin VARCHAR(16) NOT NULL,
                builtin VARCHAR(16), source_key VARCHAR(255), source_name VARCHAR(255), name VARCHAR(100),
                position INTEGER NOT NULL DEFAULT 0, placed_auto BOOLEAN NOT NULL DEFAULT 0,
                last_sent_at DATETIME, created_at DATETIME NOT NULL, UNIQUE (source_key));
            CREATE TABLE output_items (id INTEGER PRIMARY KEY AUTOINCREMENT, item_kind VARCHAR(16) NOT NULL,
                item_id INTEGER NOT NULL, category_id INTEGER NOT NULL, home_category_id INTEGER NOT NULL,
                position INTEGER NOT NULL DEFAULT 0, name VARCHAR(100), placed_auto BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL);
            CREATE TABLE channels (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE sports_leagues (id INTEGER PRIMARY KEY, name TEXT);
            INSERT INTO sports_leagues (name) VALUES ('NHL');
            INSERT INTO output_categories (origin, builtin, source_key, source_name, name, created_at) VALUES
                ('arrived', NULL, 'news', 'News', NULL, '2026-01-01 00:00:00'),
                ('arrived', NULL, 'nhl', 'NHL', NULL, '2026-01-02 00:00:00'),
                ('arrived', 'uncategorized', 'uncategorized', 'Uncategorized', NULL, '2026-01-03 00:00:00'),
                ('arrived', 'channelbin', 'channelbin', 'ChannelBin', NULL, '2026-01-04 00:00:00'),
                ('made', NULL, NULL, NULL, 'Mine', '2026-01-05 00:00:00');
        """)
        conn.commit()
        migrations._m166_output_sorts(conn, cur)
        rows = cur.execute('SELECT source_name, name, item_sort, changed_at = created_at, hidden '
                           'FROM output_categories ORDER BY id').fetchall()
        self.assertEqual(rows, [('News', None, 'manual', 1, 0), ('NHL', None, None, 1, 0),
                                ('Uncategorized', None, 'manual', 1, 0), ('ChannelBin', None, None, 1, 0),
                                (None, 'Mine', 'manual', 1, 0)],
                         "an upgrade keeps every category's order: a sort is offered, Manual is picked")
        for table in ('output_categories', 'output_items'):
            self.assertNotIn('placed_auto', {r[1] for r in cur.execute(f'PRAGMA table_info({table})')})
        self.assertIn('provider_position', {r[1] for r in cur.execute('PRAGMA table_info(channels)')})
        self.assertEqual(cur.execute('SELECT COUNT(*) FROM output_arrangement_state').fetchone()[0], 0)
        migrations._m166_output_sorts(conn, cur)   # re-runnable from the top
        conn.close()


if __name__ == '__main__':
    unittest.main()
