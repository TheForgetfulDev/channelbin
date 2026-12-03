"""Channels on the IPTV output's list page script (static/js/iptv-output-arrange.js), driven in
jsdom over the page as the app rendered it, for Everyone and for one login
(tests/support/iptv_output_arrange_page.mjs), per mockup 76, dev/changelog/1867. Throwaway temp
SQLite DB - never the live dvr.db. No dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_iptv_output_arrange_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.output_feed import add_login  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import db, output_arrangement  # noqa: E402
from app.database import OUTPUT_ITEM_FEED, OutputCategory, OutputFeedLogin, OutputItem, PipChannel  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_arrange_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
_OBSERVED = {}
API = '/api/iptv-output/arrange'


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class ArrangeScriptTests(unittest.TestCase):
    """News (Alpha, renamed from "ALPHA | HD"; the category renamed from "US| NEWS"), Sports
    (Bravo, Charlie off, Echo), ChannelBin (a picture-in-picture channel, off), Locals (made,
    empty) and Movies (Delta, which a write path did not record)."""

    def setUp(self):
        # One render and one harness run for the whole class.
        if _OBSERVED:
            self.obs = _OBSERVED
            return
        t = make_test_app(csrf=False)
        try:
            t.sandbox_config({'integrations': {'output_feed': {'enabled': True}}})
            add_login('tv', 'tv-secret')
            account = make_account('Acct')
            alpha = make_channel(account, name='ALPHA | HD', in_guide=True, category_name='US| NEWS')
            alpha.guide_sort_order = 1
            for n, name in enumerate(('Bravo', 'Charlie', 'Echo'), start=2):
                ch = make_channel(account, name=name, in_guide=True, category_name='Sports')
                ch.guide_sort_order = n
                ch.on_output = name != 'Charlie'
            db.session.add(PipChannel(name='Two games', on_output=False))
            db.session.commit()
            output_arrangement.reconcile()
            locals_id = output_arrangement.make_category('Locals')['id']
            make_channel(account, name='Delta', in_guide=True, category_name='Movies').guide_sort_order = 5
            OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED,
                                       item_id=feed.feed_id_for_channel(alpha.id)).one().name = 'Alpha'
            OutputCategory.query.filter_by(source_name='US| NEWS').one().name = 'News'
            db.session.commit()
            ids = {'news': OutputCategory.query.filter_by(source_name='US| NEWS').one().id,
                   'sports': OutputCategory.query.filter_by(source_name='Sports').one().id,
                   'channelbin': OutputCategory.query.filter_by(source_name=feed.UP_NEXT_CATEGORY).one().id,
                   'locals': locals_id}
            login = OutputFeedLogin.query.one().id
            with self.assertLogs('app.output_arrangement', level='WARNING'):
                html = t.client.get('/iptv-output/arrange').get_data(as_text=True)
            output_arrangement.rename_category(ids['sports'], 'Games', login)
            db.session.remove()
            with self.assertLogs('app.output_arrangement', level='WARNING'):
                login_html = t.client.get(f'/iptv-output/arrange?login={login}').get_data(as_text=True)
            ids['login'] = login
        finally:
            t.cleanup()
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (('page.html', html), ('login.html', login_html)):
                with open(os.path.join(tmp, name), 'w', encoding='utf-8') as fh:
                    fh.write(text)
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        _OBSERVED.update(json.loads(proc.stdout), ids=ids)
        self.obs = _OBSERVED

    def post(self, path, body):
        return {'method': 'POST', 'path': f'{API}{path}', 'body': body}

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_a_row_opens_on_what_a_player_is_sent(self):
        """The server renders every row closed; opened, a row lists what a player is sent, and
        its headers sort that list (16.10)."""
        self.assertEqual(self.obs['open_at_start'], [])
        self.assertEqual(self.obs['open_after_toggle'], ['Sports'])
        self.assertEqual(self.obs['toggle_expanded'], 'true')
        self.assertEqual(self.obs['sports_shown'], ['Bravo', 'Echo'], 'Charlie is off, so not sent')
        self.assertEqual(self.obs['sports_by_name_desc'], ['Echo', 'Bravo'])
        self.assertEqual(self.obs['sorted_header'], 'name')

    def test_search_and_chips_find_channels_sent_or_not(self):
        self.assertEqual(self.obs['searched_rows'], ['News'], 'the real name finds the renamed channel')
        self.assertEqual(self.obs['searched_items'], ['Alpha'])
        self.assertEqual(self.obs['searched_found'], '1 channel matches the search.')
        self.assertEqual(self.obs['searched_unsent'], ['Charlie'], 'a search finds a channel that is off')
        self.assertTrue(self.obs['none_shown'])
        self.assertEqual(self.obs['category_hit_rows'], ['News'], "a category's own name finds it")
        self.assertEqual(self.obs['hidden_rows'], ['Sports', 'ChannelBin'])
        self.assertEqual(self.obs['hidden_items'], ['Charlie'])
        self.assertEqual(self.obs['hidden_found'], '1 channel is hidden.', 'a chip is not a word searched for')
        self.assertTrue(self.obs['cannot_play_disabled'])
        self.assertEqual(self.obs['open_after_filters'], ['Sports'], 'clearing a filter puts back what was open')

    def test_the_arrows_wait_while_rows_are_hidden(self):
        self.assertTrue(self.obs['arrow_waits'])
        self.assertEqual(self.obs['arrow_wait_tip'], 'Clear the search and pick All to move categories.')
        self.assertFalse(self.obs['arrow_back'])

    def test_an_arrow_moves_a_category_exactly_one_place(self):
        """Round 6: an arrow steps over nothing, sent or not (16.10). The rows: News, Sports,
        ChannelBin, Locals, then Movies, which is not recorded."""
        i = self.obs['ids']
        self.assertEqual(self.obs['down_news'], [self.post(f"/categories/{i['news']}/move", {'place': 'after', 'after': i['sports']})])
        self.assertEqual(self.obs['up_sports'], [self.post(f"/categories/{i['sports']}/move", {'place': 'top'})])
        self.assertEqual(self.obs['up_locals'], [self.post(f"/categories/{i['locals']}/move", {'place': 'after', 'after': i['sports']})])
        self.assertEqual(self.obs['bottom_news'], [self.post(f"/categories/{i['news']}/move", {'place': 'bottom'})])
        self.assertEqual(self.obs['down_sports'], [self.post(f"/categories/{i['sports']}/move", {'place': 'after', 'after': i['channelbin']})])
        self.assertIn('Sort categories by is Manual now', self.obs['manual_toast'])

    def test_hiding_a_category_asks_first_when_watched(self):
        i = self.obs['ids']
        self.assertEqual(self.obs['hide_posts'], [self.post(f"/categories/{i['sports']}/hidden", {'hidden': True})])
        self.assertIn('2 IPTV players watching a channel in it right now are cut.', self.obs['hide_confirm'])
        self.assertEqual(self.obs['hide_cancel_posts'], [])
        self.assertTrue(self.obs['hide_cancel_checked'])

    def test_leaving_manual_asks_first(self):
        self.assertTrue(self.obs['sort_confirm'])
        self.assertEqual(self.obs['sort_posts'], [self.post('/sort', {'sort': 'changed', 'dir': -1})])

    def test_renaming_a_category_and_a_refusal(self):
        self.assertEqual(self.obs['cat_dialog_title'], 'Rename Sports')
        self.assertEqual(self.obs['cat_dialog_buttons'], ['Cancel', 'Save'])
        refused = self.obs['cat_refused']
        self.assertEqual(refused['posts'], [self.post(f"/categories/{self.obs['ids']['sports']}/name", {'name': 'Games'})])
        self.assertTrue(refused['modal_open'])
        self.assertEqual(refused['toast'], 'Refused by the server.')
        self.assertEqual(self.obs['cat_clear'], [self.post(f"/categories/{self.obs['ids']['news']}/name", {'name': None})])

    def test_a_new_category(self):
        self.assertEqual(self.obs['new_blank'], [])
        self.assertEqual(self.obs['new_posts'], [self.post('/categories', {'name': 'Kids', 'place': 'after', 'after': self.obs['ids']['sports']})])

    def test_deleting_an_empty_category_you_made(self):
        self.assertFalse(self.obs['delete_has_select'])
        self.assertEqual(self.obs['delete_posts'], [self.post(f"/categories/{self.obs['ids']['locals']}/delete", {'to': 'home'})])

    def test_the_unrecorded_notice_records_on_a_press(self):
        self.assertEqual(self.obs['record'][0], self.post('/record', {}))
        self.assertEqual(self.obs['record'][1]['path'], '/iptv-output/arrange')

    def test_arranging_for_a_login(self):
        login = self.obs['ids']['login']
        self.assertEqual(self.obs['login_address'], f'?login={login}')
        self.assertEqual(self.obs['login_fetch'], [{'method': 'GET', 'path': f'/iptv-output/arrange?login={login}', 'body': None}])
        self.assertIn('Arranging for Main login.', self.obs['login_notice'])
        self.assertIn('follows Everyone except for 1 category name', self.obs['login_notice'])
        blocked = self.obs['login_blocked']
        self.assertEqual(blocked['posts'], [], "hiding and deleting are everyone's")
        self.assertFalse(blocked['modal'])
        self.assertIn('Arrange for Everyone', blocked['toast'])
        i = self.obs['ids']
        self.assertEqual(self.obs['login_move'], [self.post(f"/categories/{i['news']}/move",
                                                            {'place': 'after', 'after': i['sports'], 'login': login})])
        self.assertTrue(self.obs['back_all_confirm'])
        self.assertEqual(self.obs['back_all'], [self.post(f'/logins/{login}/back', {'what': 'all', 'id': None, 'login': login})])


if __name__ == '__main__':
    unittest.main()
