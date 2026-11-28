"""The Arrange page's script (static/js/iptv-output-arrange.js), driven in jsdom over the page as
the app rendered it (tests/support/iptv_output_arrange_page.mjs), per mockup 67,
dev/changelog/1800. Throwaway temp SQLite DB - never the live dvr.db. No dev/docs/BUGS.md entry:
a feature.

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
from app.database import OUTPUT_ITEM_FEED, OutputCategory, OutputItem, PipChannel  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_arrange_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
_OBSERVED = {}


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class ArrangeScriptTests(unittest.TestCase):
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
            bravo = make_channel(account, name='Bravo', in_guide=True, category_name='Sports')
            bravo.guide_sort_order = 2
            charlie = make_channel(account, name='Charlie', in_guide=True, category_name='Sports')
            charlie.guide_sort_order = 3
            charlie.on_output = False
            echo = make_channel(account, name='Echo', in_guide=True, category_name='Sports')
            echo.guide_sort_order = 4
            db.session.add(PipChannel(name='Two games', on_output=False))
            db.session.commit()
            output_arrangement.reconcile()
            # A category of the owner's own, empty, after ChannelBin's.
            locals_id = output_arrangement.make_category('Locals')['id']
            # A channel a write path did not record, for the page's notice and its button.
            make_channel(account, name='Delta', in_guide=True, category_name='Movies').guide_sort_order = 5
            OutputItem.query.filter_by(item_kind=OUTPUT_ITEM_FEED,
                                       item_id=feed.feed_id_for_channel(alpha.id)).one().name = 'Alpha'
            OutputCategory.query.filter_by(source_name='US| NEWS').one().name = 'News'
            db.session.commit()
            ids = {'bravo': OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(bravo.id)).one().id,
                   'charlie': OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(charlie.id)).one().id,
                   'echo': OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(echo.id)).one().id,
                   'alpha': OutputItem.query.filter_by(item_id=feed.feed_id_for_channel(alpha.id)).one().id,
                   'news': OutputCategory.query.filter_by(source_name='US| NEWS').one().id,
                   'sports': OutputCategory.query.filter_by(source_name='Sports').one().id,
                   'channelbin': OutputCategory.query.filter_by(source_name=feed.UP_NEXT_CATEGORY).one().id,
                   'locals': locals_id}
            with self.assertLogs('app.output_arrangement', level='WARNING'):
                html = t.client.get('/iptv-output/arrange').get_data(as_text=True)
        finally:
            t.cleanup()
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                fh.write(html)
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        _OBSERVED.update(json.loads(proc.stdout), ids=ids)
        self.obs = _OBSERVED

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])

    def test_categories_start_closed_and_open_one_or_all(self):
        """The server renders the resting state: nothing open, nothing filtered."""
        self.assertEqual(self.obs['open_at_start'], [])
        self.assertEqual(self.obs['fold_text'], 'Open all')
        self.assertEqual(self.obs['open_after_toggle'], ['Sports'])
        self.assertEqual(self.obs['toggle_expanded'], 'true')
        self.assertEqual(self.obs['fold_text_after_toggle'], 'Open all')
        self.assertEqual(self.obs['open_after_open_all'], ['News', 'Sports', 'ChannelBin', 'Locals', 'Movies'])

    def test_search_and_chip(self):
        self.assertEqual(self.obs['searched_rows'], ['Alpha'], 'the real name finds the renamed row')
        self.assertEqual(self.obs['searched_cards'], ['News'])
        self.assertEqual(self.obs['searched_open'], ['News'])
        self.assertTrue(self.obs['none_shown'])
        self.assertEqual(self.obs['renamed_rows'], ['Alpha'])
        self.assertEqual(self.obs['off_rows'], ['Charlie', 'Two games'], 'switched off, not merely unsent')
        self.assertEqual(self.obs['open_after_filters'], ['Sports'], 'clearing a filter puts back what was open')

    def test_renaming_a_channel(self):
        self.assertEqual(self.obs['item_dialog']['title'], 'Rename Bravo')
        self.assertEqual(self.obs['item_dialog']['value'], 'Bravo')
        self.assertIn('In ChannelBin: Bravo', self.obs['item_dialog']['body'])
        self.assertEqual(self.obs['item_dialog']['buttons'], ['Cancel', 'Save'])
        self.assertEqual(self.obs['blank_posts'], [])
        self.assertEqual(self.obs['blank_toast'], 'Type a name.')
        url = f"/api/iptv-output/arrange/items/{self.obs['ids']['bravo']}/name"
        self.assertEqual(self.obs['item_save'], [
            {'method': 'POST', 'path': url, 'body': {'name': 'Bravo East'}},
            {'method': 'GET', 'path': '/iptv-output/arrange', 'body': None}])
        self.assertEqual(self.obs['open_after_save'], ['Sports'], 'the swap keeps what was open')
        self.assertEqual(self.obs['save_toast'], 'Players are sent it as Bravo East.')

    def test_going_back_to_the_real_name(self):
        url = f"/api/iptv-output/arrange/items/{self.obs['ids']['alpha']}/name"
        self.assertEqual(self.obs['item_clear'][0], {'method': 'POST', 'path': url, 'body': {'name': None}})
        self.assertEqual(self.obs['renamed_dialog_buttons'], ['Use the real name', 'Cancel', 'Save'])
        self.assertEqual(self.obs['dialog_clear'][0], {'method': 'POST', 'path': url, 'body': {'name': None}})

    def test_a_category_back_to_the_name_it_arrives_with(self):
        url = f"/api/iptv-output/arrange/categories/{self.obs['ids']['news']}/name"
        self.assertEqual(self.obs['cat_clear'][0], {'method': 'POST', 'path': url, 'body': {'name': None}})

    def test_the_unrecorded_notice_records_on_a_press(self):
        self.assertEqual(self.obs['record'][0],
                         {'method': 'POST', 'path': '/api/iptv-output/arrange/record', 'body': {}})
        self.assertEqual(self.obs['record'][1]['path'], '/iptv-output/arrange')

    def test_channelbins_own_channel_says_why_and_posts_nothing(self):
        self.assertFalse(self.obs['pip_modal'])
        self.assertEqual(self.obs['pip_posts'], [])
        self.assertIn('ChannelBin names its own channels', self.obs['pip_toast'])

    def test_renaming_a_category_and_a_refusal(self):
        self.assertIn('It arrives as: US| NEWS', self.obs['cat_dialog_body'])
        url = f"/api/iptv-output/arrange/categories/{self.obs['ids']['news']}/name"
        refused = self.obs['cat_refused']
        self.assertEqual(refused['posts'], [{'method': 'POST', 'path': url, 'body': {'name': 'Sports'}}])
        self.assertTrue(refused['modal_open'], 'a refused name leaves the dialog open to fix it')
        self.assertEqual(refused['toast'], 'Refused by the server.')

    def _move(self, cat, body):
        return [{'method': 'POST', 'path': f"/api/iptv-output/arrange/categories/{self.obs['ids'][cat]}/move",
                 'body': body}]

    def test_a_categorys_arrows_step_past_what_is_not_sent(self):
        """News and Sports are sent, ChannelBin (its one channel off) and Locals (empty) are
        not: an arrow moves past the next one a player is sent, else one place
        (dev/changelog/1802)."""
        ids = self.obs['ids']
        self.assertEqual(self.obs['down_news'], self._move('news', {'place': 'after', 'after': ids['sports']}))
        self.assertEqual(self.obs['down_sports'], self._move('sports', {'place': 'after', 'after': ids['channelbin']}))
        self.assertEqual(self.obs['up_locals'], self._move('locals', {'place': 'after', 'after': ids['news']}))
        self.assertEqual(self.obs['up_sports'], self._move('sports', {'place': 'top'}))
        self.assertEqual(self.obs['top_locals'], self._move('locals', {'place': 'top'}))

    def test_arrows_post_nothing_while_filtering_and_say_why(self):
        self.assertEqual(self.obs['filtered_arrow'], [])
        self.assertIn('Clear the search and the filter to move things', self.obs['filtered_toast'])

    def _item_move(self, item, body):
        return [{'method': 'POST', 'path': f"/api/iptv-output/arrange/items/{self.obs['ids'][item]}/move",
                 'body': dict(category=self.obs['ids']['sports'], **body)}]

    def test_a_channels_arrows_step_past_what_is_not_sent(self):
        """Sports holds Bravo (sent), Charlie (off) and Echo (sent): an arrow moves past the next
        channel a player is sent, else one place; top and bottom come from the menu
        (dev/changelog/1803)."""
        ids = self.obs['ids']
        self.assertEqual(self.obs['item_down_bravo'], self._item_move('bravo', {'place': 'after', 'after': ids['echo']}))
        self.assertEqual(self.obs['item_up_echo'], self._item_move('echo', {'place': 'top'}))
        self.assertEqual(self.obs['item_down_charlie'],
                         self._item_move('charlie', {'place': 'after', 'after': ids['echo']}))
        self.assertEqual(self.obs['item_up_charlie'], self._item_move('charlie', {'place': 'top'}))
        self.assertEqual(self.obs['item_top_echo'], self._item_move('echo', {'place': 'top'}))
        self.assertEqual(self.obs['item_bottom_bravo'], self._item_move('bravo', {'place': 'bottom'}))
        self.assertTrue(self.obs['item_up_disabled'], 'the first channel of a category cannot go up')
        self.assertTrue(self.obs['item_down_disabled'], 'the last channel of a category cannot go down')

    def test_a_channels_arrows_post_nothing_while_filtering(self):
        self.assertEqual(self.obs['item_filtered'], [])
        self.assertIn('Clear the search and the filter to move things', self.obs['item_filtered_toast'])

    def test_move_to(self):
        self.assertEqual(self.obs['move_cats'], ['News', 'Sports', 'ChannelBin', 'Locals'],
                         'a category not recorded yet is no place to move to')
        self.assertEqual(self.obs['move_at_here'], ['At the bottom', 'At the top', 'After Charlie', 'After Echo'],
                         'not after itself')
        self.assertEqual(self.obs['move_at_news'], ['At the bottom', 'At the top', 'After Alpha'])
        ids = self.obs['ids']
        self.assertEqual(self.obs['move_posts'][0], {
            'method': 'POST', 'path': f"/api/iptv-output/arrange/items/{ids['bravo']}/move",
            'body': {'category': ids['news'], 'place': 'after', 'after': ids['alpha']}})
        self.assertTrue(self.obs['move_closed'])

    def test_a_new_category(self):
        self.assertEqual(self.obs['new_blank'], [])
        self.assertEqual(self.obs['new_posts'][0], {
            'method': 'POST', 'path': '/api/iptv-output/arrange/categories',
            'body': {'name': 'Kids', 'place': 'after', 'after': self.obs['ids']['sports']}})

    def test_deleting_an_empty_category_you_made(self):
        self.assertFalse(self.obs['delete_has_select'])
        self.assertIn('Locals has nothing in it.', self.obs['delete_body'])
        self.assertEqual(self.obs['delete_posts'][0], {
            'method': 'POST', 'path': f"/api/iptv-output/arrange/categories/{self.obs['ids']['locals']}/delete",
            'body': {'to': 'home'}})

    def test_fine_where_it_is(self):
        self.assertEqual(self.obs['fine_posts'], [
            {'method': 'POST', 'path': f"/api/iptv-output/arrange/items/{self.obs['ids']['bravo']}/fine", 'body': {}},
            {'method': 'POST', 'path': '/api/iptv-output/arrange/fine', 'body': {}}])


if __name__ == '__main__':
    unittest.main()
