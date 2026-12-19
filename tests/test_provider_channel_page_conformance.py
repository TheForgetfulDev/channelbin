"""The page of a channel no account has a row for, against the channel page's own shell
(dev/changelog/2048, 2104, dev/docs/design/standard.md 4.1, 4.10, 4.17,
DESIGN-provider-lineups.md 4.2).

It is a cut-down channel page in its new look (mockup 102): one heading, the way back above
it, icon-tile cards and phone-card tables, and no control that would open a stream.

Runs against a throwaway app - never the live dvr.db. No network.
  python3 -m unittest tests.test_provider_channel_page_conformance
"""
import os
import re
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.database import (  # noqa: E402
    ChannelGroupMember, EPGEntry, Recording, REC_STATUS_SCHEDULED)
from tests.support import seed  # noqa: E402
from tests.test_rowless_channels import _Rowless  # noqa: E402 - the rowless channel rig

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(REPO, 'templates', 'channels', 'provider_detail.html')


class ProviderChannelPageConformanceTests(_Rowless):

    def setUp(self):
        super().setUp()
        self.vault = self.rowless('Movie Vault')
        start = self.now + timedelta(hours=1)
        db.session.add(EPGEntry(provider_channel_id=self.vault.id, title='Late Film',
                                start_time=start, stop_time=start + timedelta(hours=2)))
        group = seed.make_group(name='Film night')
        db.session.add(ChannelGroupMember(group_id=group.id, provider_channel_id=self.vault.id,
                                          position=0))
        db.session.add(Recording(name='Late Film', provider_channel_id=self.vault.id, url='',
                                 start_time=start, stop_time=start + timedelta(hours=2),
                                 status=REC_STATUS_SCHEDULED))
        db.session.commit()
        self.html = self.client.get(f'/channels/provider/{self.vault.id}').get_data(as_text=True)
        with open(TEMPLATE, encoding='utf-8') as fh:
            self.source = fh.read()

    def test_the_name_is_the_one_heading_and_the_way_back_sits_above_it(self):
        self.assertEqual(len(re.findall(r'<h1\b', self.html)), 1)
        back = self.html.index('class="ph-back"')
        self.assertLess(back, self.html.index('<h1'))
        self.assertRegex(self.html, r'class="ph-back"[^>]*>\s*<svg[^>]*>.*?</svg>\s*Search')
        self.assertNotIn('Back to', self.html)

    def test_it_is_the_channel_page_s_new_look(self):
        """dev/changelog/2104, mockup 102: the shared header with the logo tile and the chips,
        the banner with its icon, icon-tile cards and phone-card tables."""
        self.assertIn('class="page-head ph-detail" id="pcd-head"', self.html)
        self.assertIn('class="logo-tile', self.html)
        self.assertIn('data-about-open', self.html)
        banner = self.html[self.html.index('class="notice-banner notice-banner-warn"'):]
        self.assertLess(banner.index('<svg'), banner.index('notice-banner-body'))
        self.assertIn('class="banner-parts"', banner)
        for card in ('pcd-listed', 'pcd-guide', 'pcd-pointers', 'pcd-notes'):
            head = self.html[self.html.index(f'id="{card}"'):]
            self.assertLess(head.index('class="icon-tile'), head.index('</h2>'), card)
        for old in ('gd-head', 'cd-name', 'cd-meta', 'ch-logo-lg', 'tbl-cards', 'class="back"'):
            self.assertNotIn(old, self.html, old)
        self.assertNotIn('<style', self.source)
        self.assertNotIn('style="', self.source)

    def test_every_table_is_phone_cards_whose_main_cell_says_the_rest(self):
        tables = re.findall(r'<table class="tbl pcard">(.*?)</table>', self.html, re.S)
        self.assertEqual(len(tables), 3, 'Where it is listed, What\'s on, the scheduled recording')
        for table in tables:
            for row in re.findall(r'<tr>(.*?)</tr>', table.split('<tbody>')[1], re.S):
                self.assertIn('class="pc-main', row)
                self.assertIn('pc-only', row)
        self.assertEqual(self.source.count('<table'), self.source.count('<div class="table-scroll">'))

    def test_a_listing_s_times_stay_on_one_line(self):
        """dev/docs/BUGS.md 2026-12-18 09:45 PM: the program cell takes the row's width
        (.row-main), so its start and end wrapped to five lines at 1440px."""
        guide = self.html[self.html.index('id="pcd-guide"'):]
        guide = guide[:guide.index('</section>')]
        self.assertEqual(guide.count('<td class="cell-time">'), 2)
        pointers = self.html[self.html.index('id="pcd-pointers"'):]
        self.assertIn('<td class="cell-time">', pointers[:pointers.index('</section>')])

    def test_nothing_on_it_opens_a_stream(self):
        for word in ('Record', 'Preview', 'Capture screenshot'):
            self.assertIsNone(re.search(rf'<(button|a)\b[^>]*>\s*{word}\b', self.html), word)
        self.assertNotIn('data-act=', self.source)
        self.assertNotIn('<script', self.source)

    def test_its_one_form_posts_with_the_token_and_its_button_is_a_bare_save(self):
        self.assertEqual(self.source.count('<form'), 1)
        self.assertIn('{{ csrf_field() }}', self.source)
        self.assertRegex(self.html, r'<button type="submit" class="btn btn-primary btn-sm">Save</button>')

    def test_the_not_carried_fact_is_said_in_the_app_s_own_words(self):
        self.assertIn('None of your accounts lists this channel right now', self.html)
        self.assertIn('Not on your accounts', self.html)
        # Never a bare "a subscription", which reads as paying for ChannelBin.
        self.assertIsNone(re.search(r'\b(a|no|the) subscription\b', self.source))


if __name__ == '__main__':
    unittest.main()
