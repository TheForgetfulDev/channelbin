"""What Channels on the IPTV output says about a category and its channels
(app/output_arrangement_view.py, DESIGN-output-feed.md 16.10, dev/changelog/1867): every state of
a channel named, a category's line of counts and its edge, the one badge its row carries, and the
IPTV Output page's summary counting what the pages count. Throwaway temp SQLite DB - never the
live dvr.db. No dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_output_arrangement_view
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402
from tests.support.seed import set_on_output as seed_set_on_output  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, output_arrangement  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import OutputCategory, OutputFeedLogin  # noqa: E402
from app.output_arrangement_view import arrange_context, category_context  # noqa: E402


class _Case(unittest.TestCase):
    """News (Alpha, Bravo off) and Sports (Charlie)."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(feed.stop_all)
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
        add_login('tv', 'tv-secret')
        self.account = make_account('Acct')
        for n, (name, cat) in enumerate((('Alpha', 'News'), ('Bravo', 'News'), ('Charlie', 'Sports')), start=1):
            ch = make_channel(self.account, name=name, in_guide=True, category_name=cat)
            ch.guide_sort_order = n
            seed_set_on_output(ch, name != 'Bravo')
        db.session.commit()
        output_arrangement.reconcile()
        self.news = OutputCategory.query.filter_by(source_name='News').one().id
        self.sports = OutputCategory.query.filter_by(source_name='Sports').one().id

    def ctx(self, login=None):
        db.session.remove()
        with self.t.app.test_request_context('/iptv-output/arrange'):
            return arrange_context(load_config(), login)

    def cats(self, login=None):
        return {c['id']: c for c in self.ctx(login)['categories']}

    def items(self, cat_id, login=None):
        db.session.remove()
        with self.t.app.test_request_context('/iptv-output/arrange'):
            return {it['real']: it for it in category_context(load_config(), cat_id, login)['boot']['items']}


class StatusTests(_Case):
    def test_sent_and_switched_off(self):
        items = self.items(self.news)
        self.assertEqual((items['Alpha']['status'], items['Alpha']['num']), ('in', '1'))
        self.assertEqual((items['Bravo']['status'], items['Bravo']['num']), ('off', ''))
        self.assertIn('Its On the output switch is off', items['Bravo']['why'])

    def test_a_hidden_category_holds_back_what_it_would_send_and_its_switches_still_work(self):
        output_arrangement.set_hidden(self.news, True)
        items = self.items(self.news)
        self.assertEqual(items['Alpha']['status'], 'cathid')
        self.assertEqual(items['Bravo']['status'], 'off', 'switched off is said before hidden')
        self.assertTrue(items['Alpha']['switch']['can'],
                        'its own switch still works, so showing the category sends what it is set to')
        self.assertEqual(self.items(self.sports)['Charlie']['num'], '1', 'the numbers after it move up')

    def test_a_channel_a_play_cannot_come_from(self):
        with mock.patch('app.channel_groups.blocked_account_ids_now', return_value=frozenset({self.account.id})):
            items = self.items(self.news)
            cats = self.cats()
        self.assertEqual(items['Alpha']['status'], 'problem')
        self.assertTrue(items['Alpha']['plays']['warn'])
        self.assertEqual(cats[self.news]['health'], 'st-warn')
        # The row says how many, where the old row's amber edge only said that some cannot play.
        self.assertEqual(cats[self.news]['problems'], 1)
        self.assertEqual(self.cats()[self.news]['problems'], 0, 'unblocked, it plays')
        with mock.patch('app.channel_groups.blocked_account_ids_now', return_value=frozenset({self.account.id})):
            db.session.remove()
            page = self.t.client.get('/iptv-output/arrange').get_data(as_text=True)
        row = page.split(f'data-cat="{self.news}"')[1].split('<div class="oa-catrow"')[0]
        self.assertRegex(row, r'<div class="row-note warn"><span class="tip-plain"[^>]*>.*?1 can\'t play</span></div>')

    def test_a_channel_the_output_does_not_play_from(self):
        other = make_account('Other')
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True, 'accounts': [other.id]}}})
        items = self.items(self.news)
        self.assertEqual(items['Alpha']['status'], 'unlisted')
        self.assertIn(feed.LEFT_OUT_ACCOUNT, items['Alpha']['why'])


class CategoryRowTests(_Case):
    def test_the_line_of_counts_says_what_it_sends_or_why_not(self):
        cats = self.cats()
        self.assertEqual(cats[self.news]['meta'], '1 channel · #1')
        self.assertEqual(cats[self.sports]['meta'], '1 channel · #2')
        output_arrangement.set_hidden(self.news, True)
        self.assertEqual(self.cats()[self.news]['meta'], '1 channel it would send')
        output_arrangement.set_hidden(self.news, False)
        db.session.remove()
        from app.database import Channel
        seed_set_on_output(Channel.query.filter_by(name='Alpha').one(), False)
        db.session.commit()
        news = self.cats()[self.news]
        self.assertEqual(news['meta'], 'Not sent: 2 channels in it, none on the output')
        self.assertEqual((news['sent'], news['health']), (0, 'st-none'))

    def test_one_badge_hidden_first(self):
        login = OutputFeedLogin.query.one().id
        output_arrangement.rename_category(self.news, 'Mine', login)
        self.assertIsNone(self.cats()[self.news]['badge'])
        self.assertEqual(self.cats(login)[self.news]['badge']['label'], 'Own for Main login')
        output_arrangement.set_hidden(self.news, True)
        self.assertEqual(self.cats(login)[self.news]['badge']['label'], 'Hidden')

    def test_the_line_over_the_list_and_the_chips(self):
        ctx = self.ctx()
        self.assertEqual(ctx['band'], {'name': 'In the order a player gets them', 'n': '2 categories · 2 channels'})
        self.assertEqual({k: ctx['counts'][k] for k in ('all', 'hidden', 'problem', 'low_score')},
                         {'all': 3, 'hidden': 1, 'problem': 0, 'low_score': 0})


class OutputCardTests(_Case):
    def test_the_summary_counts_a_hidden_category_as_the_pages_do(self):
        output_arrangement.set_hidden(self.news, True)
        db.session.remove()
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertIn('Players get 1 channel in 1 category:', page)
        self.assertIn('Hidden: 2 channels, off the output', page)
        self.assertEqual(self.ctx()['counts']['hidden'], 2)

    def test_a_picture_in_picture_channel_and_its_swapped_copy_count_once_on_both_pages(self):
        """The summary counts what the list page's chips count: a channel and its swapped copy
        are one row there, so one channel here."""
        from app.database import PipChannel
        db.session.add(PipChannel(name='Two games', swapped_copy=True, on_output=False))
        db.session.commit()
        output_arrangement.reconcile()
        db.session.remove()
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertEqual(self.ctx()['counts']['hidden'], 2)
        self.assertIn('Hidden: 2 channels, off the output', page)

    def test_a_left_out_channel_in_a_hidden_category_is_not_counted_hidden(self):
        other = make_account('Other')
        self.t.sandbox_config({'integrations': {'output_feed': {'enabled': True, 'accounts': [other.id]}}})
        output_arrangement.set_hidden(self.sports, True)
        self.assertEqual(self.items(self.sports)['Charlie']['status'], 'unlisted')
        db.session.remove()
        page = self.t.client.get('/iptv-output').get_data(as_text=True)
        self.assertEqual(self.ctx()['counts']['hidden'], 1)
        self.assertIn('Hidden: 1 channel, off the output', page)


if __name__ == '__main__':
    unittest.main()
