"""The page of a channel no account has a row for, against the channel page's own shell
(dev/changelog/2048, dev/docs/DESIGN.md 3.2, 3.10, 4, DESIGN-provider-lineups.md 4.2).

It is a cut-down channel page: one heading, the way back above it, cards and reflowing
tables, and no control that would open a stream.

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
        back = self.html.index('class="back"')
        self.assertLess(back, self.html.index('<h1'))
        self.assertRegex(self.html, r'class="back"[^>]*>\s*<svg[^>]*>.*?</svg>\s*Search')
        self.assertNotIn('Back to', self.html)

    def test_it_is_built_from_the_shared_parts(self):
        for cls in ('gd-head', 'cd-name', 'cd-meta', 'notice-banner notice-banner-warn',
                    'card-head', 'card-body', 'card-note', 'table-scroll', 'badge b-warn'):
            self.assertIn(cls, self.html, cls)
        self.assertNotIn('<style', self.source)
        self.assertNotIn('style="width', self.source)

    def test_every_table_reflows_and_every_cell_names_its_column(self):
        tables = re.findall(r'<table class="tbl tbl-cards">.*?</table>', self.html, re.S)
        self.assertEqual(len(tables), 3)
        for table in tables:
            cells = re.findall(r'<td\b[^>]*>', table)
            self.assertTrue(cells)
            for cell in cells:
                self.assertIn('data-label="', cell)
        self.assertEqual(self.source.count('<table'), self.source.count('<div class="table-scroll">'))

    def test_nothing_on_it_opens_a_stream(self):
        for word in ('Record', 'Preview', 'Capture screenshot'):
            self.assertIsNone(re.search(rf'<(button|a)\b[^>]*>\s*{word}\b', self.html), word)
        self.assertNotIn('data-act=', self.source)
        self.assertNotIn('<script', self.source)

    def test_its_one_form_posts_with_the_token_and_its_button_is_a_bare_save(self):
        self.assertEqual(self.source.count('<form'), 1)
        self.assertIn('{{ csrf_field() }}', self.source)
        self.assertRegex(self.html, r'<button type="submit" class="btn">Save</button>')

    def test_the_not_carried_fact_is_said_in_the_app_s_own_words(self):
        self.assertIn('None of your IPTV subscriptions lists this channel right now', self.html)
        self.assertIn('Not on any of your subscriptions', self.html)
        # Never a bare "a subscription", which reads as paying for ChannelBin.
        self.assertIsNone(re.search(r'\b(a|no|the) subscription\b', self.source))


if __name__ == '__main__':
    unittest.main()
