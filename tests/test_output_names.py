"""The names the IPTV output sends: a channel, a group or a category given its own output name on
the Arrange page reaches every IPTV player, while ChannelBin's own pages keep the real one
(app/output_arrangement.py rename_item / rename_category, dev/docs/DESIGN-output-feed.md 16.7,
dev/changelog/1800).

  python3 -m unittest tests.test_output_names
"""
import json
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel, make_group  # noqa: E402
from tests.support.seed import set_on_output as seed_set_on_output  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, output_arrangement  # noqa: E402
from app.database import (OUTPUT_CATEGORY_MADE, OUTPUT_ITEM_FEED, Channel,  # noqa: E402
                          ChannelGroup, OutputCategory, OutputItem)

USER, PASS = 'tv', 'tv-secret'
FEED_ON = {'integrations': {'output_feed': {'enabled': True, 'reserve_seconds': 0}}}


class _NamesCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config(FEED_ON)
        add_login(USER, PASS)
        self.account = make_account('Acct')
        self.alpha = make_channel(self.account, name='ALPHA | HD', in_guide=True, category_name='US| NEWS')
        self.alpha.guide_sort_order = 1
        one = make_channel(self.account, name='One', category_name='US| SPORT')
        self.group = make_group('Films', members=[one])
        self.group.in_guide = True
        self.group.guide_sort_order = 2
        db.session.commit()
        output_arrangement.reconcile()
        feed.forget_answers()

    def get(self, path, **params):
        query = '&'.join(f'{k}={v}' for k, v in dict(params, username=USER, password=PASS).items())
        return self.client.get(f'{path}?{query}')

    def streams(self):
        return self.get('/player_api.php', action='get_live_streams').get_json()

    def item(self, feed_id):
        return OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED, item_id=feed_id).one()

    def cat(self, source):
        return OutputCategory.query.filter_by(source_name=source).one()

    def name_item(self, item_id, name):
        return self.client.post(f'/api/iptv-output/arrange/items/{item_id}/name', json={'name': name})

    def name_cat(self, cat_id, name):
        return self.client.post(f'/api/iptv-output/arrange/categories/{cat_id}/name', json={'name': name})


class ThePlayerGetsTheOutputNameTests(_NamesCase):
    def setUp(self):
        super().setUp()
        self.alpha_fid = feed.feed_id_of(self.alpha)
        self.group_fid = feed.feed_id_for_group(self.group.id)
        # Kept answers from before the rename, so the test also proves the write drops them.
        self.streams()
        r = self.name_item(self.item(self.alpha_fid).id, 'Alpha')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.name_item(self.item(self.group_fid).id, 'Movies & More <1>')
        self.name_cat(self.cat('US| NEWS').id, 'News')

    def test_get_live_streams_and_categories(self):
        got = {s['stream_id']: s['name'] for s in self.streams()}
        self.assertEqual(got[self.alpha_fid], 'Alpha')
        self.assertEqual(got[self.group_fid], 'Movies & More <1>')
        cats = self.get('/player_api.php', action='get_live_categories').get_json()
        self.assertEqual([c['category_name'] for c in cats], ['News', 'US| SPORT'])

    def test_the_playlist(self):
        m3u = self.get('/get.php', type='m3u_plus').get_data(as_text=True)
        lines = [line for line in m3u.splitlines() if line.startswith('#EXTINF')]
        self.assertIn('tvg-name="Alpha"', lines[0])
        self.assertIn('group-title="News",Alpha', lines[0])
        self.assertIn('tvg-name="Movies & More <1>"', lines[1])

    def test_the_guide(self):
        xml = self.get('/xmltv.php').get_data(as_text=True)
        self.assertIn(f'<channel id="{self.alpha_fid}"><display-name>Alpha</display-name>', xml)
        self.assertIn('<display-name>Movies &amp; More &lt;1&gt;</display-name>', xml)

    def test_channelbins_own_pages_and_rows_keep_the_real_name(self):
        """16.7: the output name is never read as the channel's name. The rows behind the
        player's answers still carry the real one, the picture-in-picture search matches the
        guide's rows by the real one, and the IPTV Output page names the row by the real one
        with what it is sent as under it: on a category's page since the IPTV Output page's
        card became a summary (dev/changelog/1867)."""
        alpha_id, group_id = self.alpha.id, self.group.id
        db.session.remove()
        self.assertEqual(db.session.get(Channel, alpha_id).name, 'ALPHA | HD')
        self.assertEqual(db.session.get(ChannelGroup, group_id).name, 'Films')
        rows = {r.feed_id: r for r in feed.catalog(everything=True)}
        self.assertEqual((rows[self.alpha_fid].name, rows[self.alpha_fid].sent_name), ('ALPHA | HD', 'Alpha'))
        guide = {r.feed_id: r.name for r in feed.guide_rows(feed.feed_config())}
        self.assertEqual(guide[self.alpha_fid], 'ALPHA | HD')
        news = self.cat('US| NEWS').id
        page = self.client.get(f'/iptv-output/arrange/{news}').get_data(as_text=True)
        boot = json.loads(page.split('id="ct-boot">')[1].split('</script>')[0])
        alpha = next(it for it in boot['items'] if it['feed_id'] == self.alpha_fid)
        self.assertEqual((alpha['real'], alpha['name'], alpha['renamed']), ('ALPHA | HD', 'Alpha', True))
        from app.output_feed_view import lineup_choices
        choice = next(c for c in lineup_choices({}, None)['rows'] if c['id'] == self.alpha_fid)
        self.assertEqual((choice['name'], choice['sent_as']), ('ALPHA | HD', 'Alpha'))

    def test_the_arrange_page_shows_both_names(self):
        page = self.client.get('/iptv-output/arrange').get_data(as_text=True)
        self.assertIn('<span class="oa-real">In ChannelBin: ALPHA | HD</span>', page)
        self.assertIn('It arrives as &#34;US| NEWS&#34;.', page)


class ClearingTests(_NamesCase):
    def test_null_sends_the_real_name_again(self):
        item_id = self.item(feed.feed_id_of(self.alpha)).id
        self.name_item(item_id, 'Alpha')
        r = self.name_item(item_id, None)
        self.assertEqual(r.get_json(), {'success': True, 'name': 'ALPHA | HD', 'real': 'ALPHA | HD',
                                        'renamed': False})
        db.session.remove()
        self.assertIsNone(db.session.get(OutputItem, item_id).name)
        self.assertIn('ALPHA | HD', [s['name'] for s in self.streams()])

    def test_typing_the_real_name_stores_nothing(self):
        item_id = self.item(feed.feed_id_of(self.alpha)).id
        self.assertFalse(self.name_item(item_id, '  ALPHA | HD ').get_json()['renamed'])
        cat_id = self.cat('US| NEWS').id
        self.assertFalse(self.name_cat(cat_id, 'US| NEWS').get_json()['renamed'])
        db.session.remove()
        self.assertIsNone(db.session.get(OutputItem, item_id).name)
        self.assertIsNone(db.session.get(OutputCategory, cat_id).name)

    def test_a_category_back_to_the_name_it_arrives_with(self):
        cat_id = self.cat('US| NEWS').id
        self.name_cat(cat_id, 'News')
        self.assertEqual(self.name_cat(cat_id, None).get_json()['name'], 'US| NEWS')
        cats = self.get('/player_api.php', action='get_live_categories').get_json()
        self.assertEqual(cats[0]['category_name'], 'US| NEWS')


class TheNameIsCheckedTests(_NamesCase):
    def test_bad_names_are_refused_and_nothing_is_written(self):
        item_id = self.item(feed.feed_id_of(self.alpha)).id
        for bad in ('', '   ', 'x' * 101, 'Two\nlines', 'Tab\there', 'Say "hi"', 7, ['Alpha']):
            r = self.name_item(item_id, bad)
            self.assertEqual(r.status_code, 400, repr(bad))
            self.assertIn('error', r.get_json())
        self.assertEqual(self.client.post(f'/api/iptv-output/arrange/items/{item_id}/name', json={}).status_code, 400)
        db.session.remove()
        self.assertIsNone(db.session.get(OutputItem, item_id).name)
        self.assertEqual(self.name_item(item_id, 'x' * 100).status_code, 200)

    def test_a_category_name_a_player_could_not_tell_apart_is_refused(self):
        news, sport = self.cat('US| NEWS').id, self.cat('US| SPORT').id
        # The name another category is sent under, and the name it arrives with.
        self.assertEqual(self.name_cat(news, '  us|   sport ').status_code, 409)
        self.assertEqual(self.name_cat(sport, 'Sports').status_code, 200)
        self.assertEqual(self.name_cat(news, 'SPORTS').status_code, 409)
        self.assertEqual(self.name_cat(news, 'US| Sport').status_code, 409, 'still arrives under that name')
        # Its own name in another case is a rename of its own.
        self.assertEqual(self.name_cat(news, 'us| news').status_code, 200)
        db.session.remove()
        self.assertEqual(db.session.get(OutputCategory, news).name, 'us| news')


class WhatCannotBeRenamedTests(_NamesCase):
    def test_channelbins_own_channels_keep_their_names(self):
        from app.database import PipChannel
        row = PipChannel(name='Two games')
        db.session.add(row)
        db.session.commit()
        output_arrangement.reconcile()
        r = self.name_item(self.item(feed.feed_id_for_pip(row.id)).id, 'Mine')
        self.assertEqual(r.status_code, 400)
        self.assertIn('ChannelBin names its own channels', r.get_json()['error'])

    def test_a_leagues_numbered_channels_keep_their_names(self):
        from app.database import (OUTPUT_ITEM_LEAGUE, SportsFeedChannel, SportsFollow, SportsLeague)
        league = SportsLeague(tsdb_id=4380, name='NHL', sport='Ice Hockey', feed_league_channels=True)
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0))
        db.session.add(SportsFeedChannel(league_id=league.id, team_tsdb_id=0, number=1))
        db.session.commit()
        output_arrangement.reconcile()
        item = OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_LEAGUE, item_id=league.id).one()
        self.assertEqual(self.name_item(item.id, 'Hockey').status_code, 400)
        # Its category can be renamed.
        self.assertEqual(self.name_cat(self.cat('NHL').id, 'Hockey').status_code, 200)

    def test_gone_rows_answer_404(self):
        self.assertEqual(self.name_item(99999, 'X').status_code, 404)
        self.assertEqual(self.name_cat(99999, 'X').status_code, 404)

    def test_a_category_you_made_cannot_be_cleared(self):
        made = OutputCategory(origin=OUTPUT_CATEGORY_MADE, name='Locals', position=9)
        db.session.add(made)
        db.session.commit()
        self.assertEqual(self.name_cat(made.id, None).status_code, 400)
        self.assertEqual(self.name_cat(made.id, 'Local channels').status_code, 200)


class ARenameMovesNoStreamTests(_NamesCase):
    def test_a_rename_ends_no_play(self):
        """16.8: an arrangement change moves no stream and ends no play."""
        before = feed._login_generation()
        with mock.patch.object(feed, '_finish') as finish, mock.patch.object(feed, 'stop_login') as stop:
            self.name_item(self.item(feed.feed_id_of(self.alpha)).id, 'Alpha')
            self.name_cat(self.cat('US| NEWS').id, 'News')
            self.streams()
        finish.assert_not_called()
        stop.assert_not_called()
        self.assertEqual(feed._login_generation()[0], before[0])


class ArrangePageTests(_NamesCase):
    def page(self):
        db.session.remove()
        return self.client.get('/iptv-output/arrange').get_data(as_text=True)

    def test_an_unrecorded_row_is_shown_with_a_button_that_records_it(self):
        """16.4: a write path that missed reconcile() leaves a row with no place; the page says
        so and its button records it. The page's own GET writes nothing."""
        make_channel(self.account, name='Zulu', in_guide=True, category_name='Movies')
        db.session.commit()
        with self.assertLogs('app.output_arrangement', level='WARNING'):
            page = self.page()
        self.assertIn('1 channel has no place recorded on the output.', page)
        self.assertIn('data-tip="Not recorded yet."', page)
        self.assertIn('data-name="Zulu"', page)
        self.assertEqual(OutputCategory.query.filter_by(source_name='Movies').count(), 0)
        r = self.client.post('/api/iptv-output/arrange/record', json={})
        self.assertEqual(r.status_code, 200)
        self.assertGreaterEqual(r.get_json()['written'], 1)
        page = self.page()
        self.assertNotIn('no place recorded', page)
        self.assertEqual(OutputCategory.query.filter_by(source_name='Movies').count(), 1)

    def test_two_categories_sent_under_one_name_are_marked(self):
        """16.7: a category that arrives later under a name already typed for another cannot be
        refused, so the page marks the two."""
        self.assertEqual(self.name_cat(self.cat('US| NEWS').id, 'Movies').status_code, 200)
        self.assertNotIn('Shares a name', self.page())
        from app.database import Account
        make_channel(Account.query.filter_by(name='Acct').one(), name='Zulu', in_guide=True, category_name='movies')
        db.session.commit()
        output_arrangement.reconcile()
        self.assertEqual(self.page().count('>Shares a name</span>'), 2)

    def test_switched_off_and_left_out_are_told_apart(self):
        """A row the owner switched off is not a row the output leaves out; the second says
        why, as the IPTV Output page does."""
        seed_set_on_output(self.alpha, False)
        other = make_account('Other')
        make_channel(other, name='Yankee', in_guide=True, category_name='US| NEWS')
        db.session.commit()
        output_arrangement.reconcile()
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True, 'accounts': [self.account.id]}}})
        page = self.page()
        status = dict((name, st) for st, name in re.findall(r'<tr data-item="\d+" data-status="(\w+)"[^>]*data-name="([^"]+)"', page))
        self.assertEqual(status['ALPHA | HD'], 'off')
        self.assertEqual(status['Yankee'], 'unlisted')
        self.assertIn(f'Not on the output right now: {feed.LEFT_OUT_ACCOUNT}.', page.split('data-name="Yankee"')[1].split('</tr>')[0])
        chip = page.split('data-show="hidden"')[1].split('</button>')[0]
        self.assertIn('<span class="chip-n">1</span>', chip, 'the Hidden chip counts only what was switched off')

    def test_a_unicode_line_break_is_refused(self):
        item_id = self.item(feed.feed_id_of(self.alpha)).id
        for sep in (' ', ' ', '\u0085'):
            self.assertEqual(self.name_item(item_id, f'One{sep}Two').status_code, 400, repr(sep))


if __name__ == '__main__':
    unittest.main()
