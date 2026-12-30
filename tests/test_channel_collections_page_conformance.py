"""The Channel collections list and a collection's page against the UI standard
(dev/docs/design/standard.md 3, 4; mockup 111; dev/docs/DESIGN-collections.md D10, D11, D17, D18;
dev/changelog/2260): the canonical parts are there, the page-specific rulings hold, and the
words are the ones settled on the mockup. Throwaway temp SQLite DB - never the live dvr.db.
One dev/docs/BUGS.md entry: Test on the list used up a one-time schedule (dev/changelog/2263).

  python3 -m unittest tests.test_channel_collections_page_conformance
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

from app import channel_collections as cc, db, output_arrangement  # noqa: E402
from app.database import OD_JOB_STATUS_SCHEDULED, ChannelCollection, OnDemandTestJob  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(REPO, *parts), encoding='utf-8') as fh:
        return fh.read()


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        account = make_account('Acct')
        self.ids = [make_channel(account, name=n, category_name='Movies').id for n in ('Cinema', 'Action')]
        db.session.commit()
        output_arrangement.reconcile()

    def page(self, url):
        res = self.t.client.get(url)
        self.assertEqual(res.status_code, 200)
        return res.get_data(as_text=True)


class ListPageTests(_Case):
    def test_with_none_it_says_what_one_is_and_sends_the_person_to_search(self):
        html = self.page('/channel-collections')
        self.assertIn('<h1>Channel collections</h1>', html)
        self.assertIn('class="empty-state"', html)
        self.assertIn('No channel collections yet', html)
        self.assertIn('id="coll-new"', html, 'the New channel collection button stays (D18)')
        self.assertNotIn('id="coll-card"', html)

    def test_the_list_is_one_card_of_rows_with_the_shared_parts(self):
        cc.make_collection('Films', 'f.cat=Movies')
        cc.make_collection('Picks', None, self.ids[:1])
        html = self.page('/channel-collections')
        self.assertIn('class="page-head"', html)
        self.assertIn('data-about-open', html)
        self.assertIn('class="stat-row row-4"', html)
        self.assertEqual(len(re.findall(r'<div class="mtile', html)), 4)
        self.assertIn('data-quick="out"', html)
        self.assertIn('<section class="card band-list" id="coll-card">', html)
        self.assertEqual(len(re.findall(r'<div class="band-row" data-coll=', html)), 2)
        self.assertIn('Filled by a search', html)
        self.assertIn('Added by hand', html)
        self.assertIn('class="toolbar list-bar"', html)
        self.assertIn('id="coll-sort-btn"', html)
        for gone in ('table-responsive', 'badge-', 'page-sub', 'btn-secondary'):
            self.assertNotIn(gone, html)

    def test_a_row_says_when_its_check_is_scheduled_once_and_only_then(self):
        """Test asks before it uses a one-time schedule up (dev/docs/BUGS.md, dev/changelog/2263)."""
        for name in ('Daily', 'Once'):
            cc.make_collection(name, None, self.ids[:1])
        once = OnDemandTestJob.query.join(ChannelCollection).filter(ChannelCollection.name == 'Once').one()
        once.recurring, once.status = False, OD_JOB_STATUS_SCHEDULED
        once.scheduled_start_time = datetime.utcnow() + timedelta(days=1)
        db.session.commit()
        rows = re.findall(r'<div class="band-row" data-coll=.*?>', self.page('/channel-collections'), re.S)
        self.assertEqual({re.search(r'data-label="(.*?)"', r).group(1): bool(re.search(r'data-once=".+?"', r))
                          for r in rows}, {'Daily': False, 'Once': True})
        if shutil.which('node') is None or not os.path.isdir(os.path.join(REPO, 'node_modules', 'jsdom')):
            self.skipTest('node or jsdom not installed')
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                fh.write(self.page('/channel-collections'))
            proc = subprocess.run([shutil.which('node'), os.path.join(REPO, 'tests/support/channel_collections_list.mjs'),
                                   tmp, REPO], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        self.assertEqual(json.loads(proc.stdout), {'errors': [], 'tests': {
            'Daily': {'asked': False, 'before': [{}], 'sent': [{}]},
            'Once': {'asked': True, 'before': [], 'sent': [{'keep_schedule': True}]}}})

    def test_the_quick_chips_and_the_row_menu_ask_and_send_what_they_say(self):
        """The list's script (static/js/channel-collections.js), which only a browser check
        had driven (dev/changelog/2262, 2352): the quick chips, Put on and Take off the IPTV
        output, and a delete that names the category it takes off the output."""
        from app import dynamic_categories
        cc.make_collection('Films', 'f.cat=Movies')
        picks = cc.make_collection('Picks', None, self.ids[:1])
        dynamic_categories.put_on_output(picks['id'])
        from app import output_arrangement, output_listings
        inside = cc.make_collection('Inside', None, self.ids[:1])
        for name in ('Sports', 'Late'):
            output_listings.add(output_arrangement.make_category(name)['id'], collection_ids=[inside['id']])
        if shutil.which('node') is None or not os.path.isdir(os.path.join(REPO, 'node_modules', 'jsdom')):
            self.skipTest('node or jsdom not installed')
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                fh.write(self.page('/channel-collections'))
            proc = subprocess.run([shutil.which('node'), os.path.join(REPO, 'tests/support/channel_collections_list.mjs'),
                                   tmp, REPO, 'menu'], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        seen = json.loads(proc.stdout)
        self.assertEqual(seen['errors'], [])
        self.assertEqual(seen['quick'], {
            'out': {'rows': ['Picks'], 'count': '1', 'pressed': ['out']},
            'search': {'rows': ['Films'], 'count': '1', 'pressed': ['search']},
            'all': {'rows': ['Films', 'Inside', 'Picks'], 'count': '3', 'pressed': ['all']}})
        films, picks = seen['acts']['Films'], seen['acts']['Picks']
        self.assertEqual((films['offered'], picks['offered']), (['on-output'], ['off-output']))
        # Nothing is sent before the person answers.
        for act in (films['output'], films['delete'], picks['output'], picks['delete']):
            self.assertEqual(act['before_answer'], 0, act)
        self.assertEqual(films['output']['title'], 'Put Films on the IPTV output')
        self.assertIn('IPTV players get its channels as a category called Films', films['output']['text'])
        self.assertEqual(films['output']['sent'],
                         [{'url': '/api/channel-collections/ID/output', 'method': 'POST', 'body': {'on': True}}])
        self.assertEqual(picks['output']['title'], 'Take Picks off the IPTV output')
        self.assertIn('The category Picks is removed.', picks['output']['text'])
        self.assertEqual(picks['output']['sent'],
                         [{'url': '/api/channel-collections/ID/output', 'method': 'POST', 'body': {'on': False}}])
        # A delete names the category that goes with it, and only then says the person was told.
        self.assertNotIn('IPTV output', films['delete']['text'])
        self.assertEqual(films['delete']['sent'],
                         [{'url': '/api/channel-collections/ID', 'method': 'DELETE', 'body': {'off_output': False}}])
        self.assertIn('It is on the IPTV output as the category Picks, which is taken off the output with it.',
                      picks['delete']['text'])
        self.assertEqual(picks['delete']['sent'],
                         [{'url': '/api/channel-collections/ID', 'method': 'DELETE', 'body': {'off_output': True}}])
        # One that is only in the owner's own categories: the server refuses a delete that does
        # not say the person was told (dev/docs/BUGS.md 2026-12-30 @ 04:45:21 AM), so the question names them.
        inside = seen['acts']['Inside']['delete']
        self.assertIn('You put it in Sports and Late on the IPTV output, and what it brings there goes with it.', inside['text'])
        self.assertIn('IPTV players lose its channels', inside['text'])
        self.assertEqual(inside['sent'],
                         [{'url': '/api/channel-collections/ID', 'method': 'DELETE', 'body': {'off_output': True}}])

    def test_the_thing_is_called_a_channel_collection_everywhere_a_person_reads_it(self):
        cc.make_collection('Films', 'f.cat=Movies')
        text = re.sub(r'<script.*?</script>', '', self.page('/channel-collections'), flags=re.S)
        own = text[text.index('<h1>Channel collections</h1>'):]
        self.assertIn('New channel collection', own)
        self.assertIn('Delete channel collection', own)
        # D10: never a bare "New collection" or "Delete collection" on a button.
        self.assertIsNone(re.search(r'>\s*(New|Delete|Rename) collection\b', own))

    def test_it_is_in_the_menu_under_library(self):
        from app import nav
        link = nav.link('collections')
        self.assertEqual((link.label, link.endpoint), ('Channel collections', 'channel_collections.collections_page'))
        library = next(g for g in nav.GROUPS if g.key == 'library')
        self.assertIn(link, library.items)
        self.assertIn('href="/channel-collections"', self.page('/channel-collections'))


class DetailPageTests(_Case):
    def setUp(self):
        super().setUp()
        self.coll_id = cc.make_collection('Films', 'f.cat=Movies', self.ids[:1])['id']
        db.session.remove()
        self.html = self.page(f'/channel-collections/{self.coll_id}')

    def test_the_head_carries_what_is_done_to_the_collection_itself_on_every_tab(self):
        head = self.html[self.html.index('id="cl-head"'):self.html.index('id="cl-tabs"')]
        self.assertIn('Channel collections</a>', head, 'a back link to the list')
        for act in ('check-start', 'rename', 'add-group', 'delete-date', 'delete'):
            self.assertIn(f'data-act="{act}"', head)
        self.assertIn('Add channels', head)
        self.assertIn('data-about-open', head)

    def test_three_tabs_channels_history_settings(self):
        tabs = re.findall(r'data-tab="(\w+)" role="tab"', self.html)
        self.assertEqual(tabs, ['channels', 'history', 'settings'])
        self.assertEqual(re.findall(r'<div data-tab-panel="(\w+)"( hidden)?>', self.html),
                         [('channels', ''), ('history', ' hidden'), ('settings', ' hidden')])
        settings = self.page(f'/channel-collections/{self.coll_id}?tab=settings')
        self.assertIn('<div data-tab-panel="settings">', settings)
        self.assertIn('<div data-tab-panel="channels" hidden>', settings)

    def test_channels_is_the_table_alone_at_the_full_width(self):
        panel = self.html[self.html.index('data-tab-panel="channels"'):self.html.index('data-tab-panel="history"')]
        self.assertEqual(panel.count('<section class="card'), 1)
        self.assertIn('<div class="table-scroll">', panel)
        self.assertIn('<table class="tbl pcard cards-under-900 gd-table" id="cl-table">', panel)
        for part in ('id="cl-colmenu"', 'id="cl-filter-add"', 'id="cl-sort-btn"', 'id="cl-q"'):
            self.assertIn(part, panel)
        self.assertNotIn('oc-small', panel)

    def test_settings_holds_what_fills_it_and_its_health_check(self):
        panel = self.html[self.html.index('data-tab-panel="settings"'):]
        self.assertIn('id="cl-fills"', panel)
        self.assertIn('id="cl-check"', panel)
        self.assertIn('Added by hand', panel)
        self.assertIn('Left out by hand', panel)
        self.assertIn('data-act="check-schedule"', panel)

    def test_it_has_none_of_what_a_collection_never_does(self):
        text = re.sub(r'<script.*?</script>', '', self.html, flags=re.S)
        own = text[text.index('id="cl-head"'):]
        for word in ('Recording', 'Format lock', 'TV Guide', 'failover', 'bar-edit', 'On the output'):
            self.assertNotIn(word, own, word)

    def test_the_scripts_draw_no_raw_glyph_and_reach_only_shared_helpers(self):
        for name in ('channel-collection.js', 'channel-collections.js'):
            js = _read('static', 'js', name)
            self.assertNotIn('confirm(', js.replace('confirmModal(', ''))
            self.assertNotIn('localStorage', js)
            self.assertNotIn('var ', js)
            self.assertIn('jsonFetch', js)


if __name__ == '__main__':
    unittest.main()
