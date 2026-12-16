"""The channel page's "IPTV subscriptions that carry it" card (dev/changelog/2030,
DESIGN-provider-lineups.md 7.1).

A channel page is opened by one account's row, and says which provider channel that row is:
every account's row of the stream, the names and categories they give it, and whether any
subscription lists it now. Both states are named, carried and not carried.

  - CarriersCardTests: what the card lists for a stream two accounts carry, for one a single
    row carries, and for one no account lists any more.
  - LongListTests: a stream one playlist names many times shows a bounded list and says how
    many rows it left out.

No network, no ffmpeg. Run standalone:
  python3 -m unittest tests.test_channel_page_carriers
"""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, duplicate_streams  # noqa: E402
from app.database import ProviderChannel  # noqa: E402
from app.routes.channels import CARRIERS_SHOWN, CHANNEL_DETAIL_SECTIONS  # noqa: E402
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.tester import running_status  # noqa: E402


class _Case(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        self.now = datetime.utcnow()
        self.alpha = seed.make_account(name='northwind-alpha', last_sync_at=self.now)
        self.bravo = seed.make_account(name='northwind-bravo', last_sync_at=self.now)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def channel(self, account, name, url, **kw):
        kw.setdefault('last_seen_at', self.now)
        ch = seed.make_channel(account, name=name, **kw)
        ch.stream_url = ch.raw_stream_url = url
        return ch

    def fold(self):
        db.session.commit()
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()

    def page(self, channel):
        resp = self.t.client.get(f'/channels/{channel.id}')
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def card(self, channel):
        """The card's own markup, so an assertion cannot be satisfied by another card."""
        html = self.page(channel)
        match = re.search(r'<div class="card" data-section="carriers".*?(?=<div class="card" data-section="url")',
                          html, re.S)
        self.assertIsNotNone(match, 'the carriers card is not on the page')
        return match.group(0)


class CarriersCardTests(_Case):

    def setUp(self):
        super().setUp()
        self.lead = self.channel(self.alpha, 'Sports One', 'http://cdn.example.test/live/4471',
                                 category_name='Sports Networks', in_guide=True)
        self.copy = self.channel(self.bravo, 'US: SPORTS 1 HD', 'http://cdn.example.test/live/4471',
                                 category_name='USA Sports')
        self.lone = self.channel(self.alpha, 'Kids Central', 'http://cdn.example.test/live/9001')
        self.fold()

    def test_the_card_is_a_section_of_the_page(self):
        self.assertIn('carriers', CHANNEL_DETAIL_SECTIONS)
        self.assertIn('IPTV subscriptions that carry it', self.card(self.lead))

    def test_it_lists_every_accounts_row_with_that_accounts_name_and_category(self):
        card = self.card(self.lead)
        for text in ('northwind-alpha', 'northwind-bravo', 'Sports One', 'US: SPORTS 1 HD',
                     'Sports Networks', 'USA Sports'):
            self.assertIn(text, card)
        self.assertIn(f'href="/channels/{self.copy.id}"', card)
        self.assertEqual(card.count('<tr'), 3)             # the header and two carriers

    def test_it_says_what_else_the_channel_is_called(self):
        card = self.card(self.lead)
        self.assertIn('Also listed as: <strong>US: SPORTS 1 HD</strong>', card)
        self.assertIn('Searching any of these names finds this channel', card)

    def test_each_accounts_page_marks_its_own_row_and_the_row_search_shows(self):
        lead_card, copy_card = self.card(self.lead), self.card(self.copy)
        self.assertEqual(lead_card.count('>This page<'), 1)
        self.assertEqual(copy_card.count('>This page<'), 1)
        self.assertEqual(copy_card.count('>Shown in search<'), 1)
        # The other account's page names this one as another name for it.
        self.assertIn('Also listed as: <strong>Sports One</strong>', copy_card)
        self.assertIn("northwind-bravo's copy", copy_card)

    def test_the_header_says_how_many_accounts_carry_it(self):
        self.assertIn('On 2 accounts', self.page(self.lead))
        self.assertNotIn('Duplicate stream', self.page(self.lead))

    def test_a_stream_one_row_carries_says_so(self):
        card = self.card(self.lone)
        self.assertIn('One of your accounts lists this stream', card)
        self.assertNotIn('Also listed as', card)
        self.assertNotIn('Shown in search', card)
        self.assertNotIn('On 1 account', self.page(self.lone))

    def test_a_copy_that_left_its_feed_is_named_and_the_channel_is_still_carried(self):
        self.copy.last_seen_at = self.now - timedelta(days=40)
        self.fold()
        card = self.card(self.lead)
        self.assertIn('Missing since', card)
        self.assertIn('class="row-dim"', card)
        self.assertNotIn('Not on any of your subscriptions', self.page(self.lead))

    def test_a_stream_no_account_lists_says_not_carried(self):
        """The other state, named on the page: every row dropped out of its feed."""
        for ch in (self.lead, self.copy):
            ch.last_seen_at = self.now - timedelta(days=40)
        self.fold()
        stream = db.session.get(ProviderChannel, self.lead.provider_channel_id)
        self.assertFalse(stream.carried)
        html = self.page(self.lead)
        self.assertIn('Not on any of your subscriptions', html)
        self.assertIn('None of your IPTV subscriptions lists this stream right now',
                      self.card(self.lead))
        self.assertNotIn('Not on any of your subscriptions', self.page(self.lone))

    def test_a_test_still_running_is_not_drawn_as_failed(self):
        """A test row is stored as FAILED until it finishes, and the tester says which one is
        running (routes/channels.py in_progress_test_id). The card reads the same answer the
        Test History table does."""
        seed.make_channel_test(self.lead)
        db.session.commit()
        with patch('app.routes.channels.get_status', return_value=running_status(self.lead.id)):
            card = self.card(self.lead)
        self.assertIn('Testing now', card)
        self.assertNotIn('b-fail', card)
        self.assertIn('b-fail', self.card(self.lead))       # and Failed once nothing is running

    def test_a_row_the_fold_has_not_reached_is_shown_as_its_own_stream(self):
        fresh = self.channel(self.alpha, 'Just Synced', 'http://cdn.example.test/live/777',
                             provider_channel=False)
        db.session.commit()
        self.assertIsNone(fresh.provider_channel_id)
        card = self.card(fresh)
        self.assertIn('One of your accounts lists this stream', card)
        self.assertNotIn('Not on any of your subscriptions', self.page(fresh))


class LongListTests(_Case):

    def test_a_stream_listed_more_times_than_the_card_shows_says_how_many_more(self):
        lead = self.channel(self.alpha, 'Divider', 'http://cdn.example.test/live/1', in_guide=True)
        extra = 7
        for i in range(CARRIERS_SHOWN + extra - 1):
            self.channel(self.bravo, f'Divider line {i:03d}', 'http://cdn.example.test/live/1')
        self.fold()
        card = self.card(lead)
        self.assertEqual(card.count('<tr'), 1 + CARRIERS_SHOWN)
        self.assertIn(f'And {extra} more rows of this stream', card)
        self.assertIn('>This page<', card)


if __name__ == '__main__':
    unittest.main()
