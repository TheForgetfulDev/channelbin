"""Tier 0 - a lineup's page and a category's page, driven in a real DOM (dev/changelog/2051).

A category's channels are drawn and paged in the browser from the page's boot block: the
pager (design/standard.md 4.8), its chips, its search and the per-channel hide answer all
happen in provider-lineups.js, so a page whose script broke serves exactly the same markup.
The lineup's page draws its Settings tab and lists what a category search finds the same way.

tests/support/lineup_pages.mjs runs the shipped util.js, column-picker.js and
provider-lineups.js against pages the Flask app really rendered and reports; every assertion
lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_lineup_pages_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import account_links, db, duplicate_streams  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app.database import ProviderLineupEntry  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.lineups import line  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'lineup_pages.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _seed():
    """'Cat' holds Channel 0-149 (carried, the first ten also in 'Cat 2'), a divider,
    Elsewhere 0-59 (no account carries them; 0-19 hidden by hand) and four more dividers."""
    now = datetime.utcnow()
    alpha = seed.make_account(name='northwind-alpha', last_sync_at=now)
    db.session.commit()
    provider = account_links.create_provider('Northwind', [alpha.id])[0]
    for i in range(150):
        ch = seed.make_channel(alpha, name=f'Channel {i}', last_seen_at=now, provider_channel=False)
        ch.stream_url = ch.raw_stream_url = f'http://alpha.example/live/u/p/{i}.ts'
        ch.provider_stream_id = str(i)
    db.session.commit()
    duplicate_streams.recompute()
    db.session.commit()
    lineup = pl.add(pl.provider_owner(provider.id), 'Curated', 'https://lists.example/c/secret')
    db.session.commit()
    lines = [line(i, f'Channel {i}', 'Cat') for i in range(150)]
    lines += [line(None, '--- Elsewhere ---', 'Cat')]
    lines += [line(5000 + i, f'Elsewhere {i}', 'Cat') for i in range(60)]
    lines += [line(None, f'--- {i} ---', 'Cat') for i in range(4)]
    lines += [line(i, f'Channel {i}', 'Cat 2') for i in range(10)]
    pl.store_lines(lineup, lines)
    db.session.commit()
    for i in range(20):
        entry = ProviderLineupEntry.query.filter_by(lineup_id=lineup.id, name=f'Elsewhere {i}').one()
        pl.set_entry_hidden_override(entry, True)
    db.session.commit()
    return lineup.id


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='lineup_pages_js_')
    try:
        client = t.app.test_client()
        lid = _seed()
        pages = {'lineup.html': f'/accounts/lineups/{lid}',
                 'category.html': f'/accounts/lineups/{lid}/category?name=Cat',
                 'find.json': f'/api/provider-lineups/{lid}/find?q=Channel&chip=all'}
        for name, url in pages.items():
            resp = client.get(url)
            if resp.status_code != 200:
                raise AssertionError(f'{url} answered {resp.status_code}')
            with open(os.path.join(tmp, name), 'w', encoding='utf-8') as f:
                f.write(resp.get_data(as_text=True))
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        _RESULT = json.loads(proc.stdout)
        _RESULT['lineup_id'] = lid
        return _RESULT
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class _Base:
    SCENARIO = ''

    @classmethod
    def setUpClass(cls):
        result = _observe()
        cls.lid = result['lineup_id']
        cls.obs = result[cls.SCENARIO]
        if 'error' in cls.obs:
            raise AssertionError(f'{cls.SCENARIO} threw in the page:\n{cls.obs["error"]}')

    def test_the_page_ran_without_errors(self):
        self.assertEqual(self.obs['errors'], [])


class CategoryPageTests(_Base, unittest.TestCase):
    SCENARIO = 'category'

    def test_it_opens_on_the_first_hundred_shown_channels(self):
        start = self.obs['start']
        self.assertEqual((start['rows'], start['label'], start['first']), (100, 'Page 1 of 2', '1'))
        self.assertEqual(start['count'], 'Showing 1-100 of 190 (210 in the category)')
        # Stream id and Guide id are off until a person turns them on.
        self.assertEqual(start['heads'], ['#', 'Channel', 'On accounts', ''])

    def test_the_chips_count_channels_never_dividers(self):
        self.assertEqual(dict(self.obs['start']['chips']),
                         {'all': '190', 'uncarried': '40', 'hidden': '20', 'set': '20',
                          'dividers': '5'})

    def test_next_shows_the_second_page_numbered_in_the_lineups_order(self):
        nxt = self.obs['next']
        self.assertEqual((nxt['rows'], nxt['label'], nxt['first']), (90, 'Page 2 of 2', '101'))
        self.assertEqual(nxt['count'], 'Showing 101-190 of 190 (210 in the category)')

    def test_all_on_one_page_has_no_pager(self):
        self.assertEqual(self.obs['all'], {'rows': 190, 'label': '',
                                           'count': 'Showing 1-190 of 190 (210 in the category)'})

    def test_hidden_lists_only_hidden_channels_drawn_dim(self):
        self.assertEqual(self.obs['hidden'], {'rows': 20, 'off': 20})

    def test_dividers_are_listed_with_nothing_to_do(self):
        self.assertEqual(self.obs['dividers'], {'rows': 5, 'menus': 0})

    def test_the_search_leaves_hidden_channels_out(self):
        self.assertEqual(self.obs['search']['names'], [f'Elsewhere {i}' for i in range(30, 40)])
        self.assertEqual(self.obs['search']['page'], '')

    def test_always_hide_posts_the_answer_and_redraws(self):
        hide = self.obs['hide']
        self.assertEqual(hide['path'],
                         f'/api/provider-lineups/{self.lid}/entries/{hide["entry"]}/hidden')
        self.assertEqual(hide['body'], {'value': True})
        self.assertEqual(self.obs['swapped'], 1)
        # Drawn again from the server's copy, keeping the page size the person picked.
        self.assertEqual(self.obs['after']['rows'], 190)

    def test_columns_still_work_after_a_redraw(self):
        """The swap brings a new Columns menu; the picker must draw into it."""
        self.assertEqual(self.obs['after']['columns'], 3)


class CategoryPhoneTests(_Base, unittest.TestCase):
    """Below the card breakpoint a channel's menu is the bottom sheet; its menu cell was
    hidden there and nothing set a channel's answer on a phone (dev/changelog/2052)."""
    SCENARIO = 'category_phone'

    def test_the_menu_opens_as_a_sheet_with_the_same_actions(self):
        self.assertTrue(self.obs['sheet'])
        self.assertEqual(self.obs['acts'], ['Open channel', 'Always show this channel',
                                            'Always hide this channel'])

    def test_a_pick_in_the_sheet_sets_the_answer(self):
        hide = self.obs['hide']
        self.assertEqual(hide['path'],
                         f'/api/provider-lineups/{self.lid}/entries/{hide["entry"]}/hidden')
        self.assertEqual(hide['body'], {'value': True})


class LineupPageTests(_Base, unittest.TestCase):
    SCENARIO = 'lineup'

    def test_the_settings_tab_is_drawn_with_the_address_masked(self):
        self.assertEqual(self.obs['settings'],
                         ['enabled', 'name', 'url', 'refresh_interval_hours', 'epg_source_id'])
        self.assertEqual(self.obs['url'], 'https://lists.example/***')

    def test_a_setting_saves_on_its_own_change(self):
        self.assertEqual(self.obs['saved'], {'path': f'/api/provider-lineups/{self.lid}',
                                             'body': {'refresh_interval_hours': 12}})

    def test_the_category_search_asks_the_server_and_lists_under_each_category(self):
        self.assertEqual(self.obs['find'], f'/api/provider-lineups/{self.lid}/find?q=Channel&chip=all')
        self.assertEqual(self.obs['shownCats'], ['Cat', 'Cat 2'])
        self.assertEqual(self.obs['hits'], [10, 10])

    def test_an_activity_chip_shows_its_kind_alone(self):
        self.assertTrue(self.obs['activity'])
        self.assertEqual(set(self.obs['activity']), {'hiding'})
