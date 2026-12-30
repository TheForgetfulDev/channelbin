"""The page of a category of the owner's own (static/js/iptv-output-category.js) and its Add
channels dialog (static/js/output-add.js), driven in jsdom over the page and the list the app
answered (tests/support/iptv_output_own_category.mjs), per dev/docs/DESIGN-collections.md D23 to
D25, dev/changelog/2466. No dev/docs/BUGS.md entry: a feature.
Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_own_category_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_own_categories import _OwnCase  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'iptv_output_own_category.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
API = '/api/iptv-output/arrange'
_SEEN = {}


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class OwnCategoryScriptTests(_OwnCase):
    """Sports holds Local 1, the collection Films (Action, Cinema, Drama) and Local 2, in that
    order. Cinema is being watched by one player."""

    def setUp(self):
        if _SEEN:
            self.t = None
            self.obs = _SEEN
            return
        super().setUp()
        self.add('Local 1')
        self.add(collections=[self.films])
        self.add('Local 2')
        url = f'/iptv-output/arrange/{self.cat_id}'
        html = self.client.get(url).get_data(as_text=True)
        head, rest = html.split('<script type="application/json" id="ct-boot">')
        boot, tail = rest.split('</script>', 1)
        boot = json.loads(boot)
        rows = {r['name']: r for r in boot['items']}
        rows['Cinema']['watching'] = 1
        html = f'{head}<script type="application/json" id="ct-boot">{json.dumps(boot)}</script>{tail}'
        addable = self.client.get(f'{API}/categories/{self.cat_id}/addable').get_json()
        ids = {'cat': self.cat_id, 'films': self.item(collection=self.films).id, 'cinema': rows['Cinema']['listing'],
               'local1': rows['Local 1'], 'local2': rows['Local 2']['id'], 'drama': self.ids['Drama'],
               'news': self.ids['News']}
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in (('page.html', html), ('url.txt', url), ('addable.json', json.dumps(addable))):
                with open(os.path.join(tmp, name), 'w', encoding='utf-8') as fh:
                    fh.write(text)
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        _SEEN.update(json.loads(proc.stdout), ids=ids)
        self.obs = _SEEN

    def tearDown(self):
        if self.t is not None:
            super().tearDown()

    def only(self, posts):
        self.assertEqual(len(posts), 1, posts)
        return posts[0]['path'], posts[0]['body']

    def test_no_script_errors(self):
        self.assertEqual((self.obs['errors'], self.obs['phone_errors']), ([], []))

    def test_a_collection_is_a_block_over_the_channels_it_brings(self):
        whole = ['Local 1', '[Films]', '  Action', '  Cinema', '  Drama', 'Local 2']
        self.assertEqual(self.obs['rows'], whole)
        self.assertEqual(self.obs['phone_rows'], whole, 'a phone draws the same rows as cards')
        self.assertEqual(self.obs['block_line'], 'Channel collection, filled by a search · 3 channels · #3 to #5')
        self.assertFalse(self.obs['inside_arrows'], 'its channels keep the order of the collection')
        self.assertEqual(self.obs['heads'], ['#', 'Channel', 'Status', 'Score', 'Plays from', 'Also in', 'On the output'])
        self.assertEqual(self.obs['phone_sheet'], self.obs['menu'])
        self.assertEqual(self.obs['menu'][-1], 'Take out of Sports')

    def test_folding_a_block_asks_the_server_nothing(self):
        self.assertEqual(self.obs['folded'], ['Local 1', '[Films]', 'Local 2'])
        self.assertEqual(self.obs['fold_requests'], 0)
        self.assertEqual(self.obs['unfolded'], self.obs['rows'])

    def test_sorted_by_a_fact_the_channels_stand_alone(self):
        self.assertEqual(self.obs['by_name'], ['Action', 'Cinema', 'Drama', 'Local 1', 'Local 2'])

    def test_an_arrow_counts_a_block_as_one_place(self):
        ids = self.obs['ids']
        self.assertEqual(self.only(self.obs['up_past_block']),
                         (f"{API}/items/{ids['local2']}/move", {'category': ids['cat'], 'place': 'after', 'after': ids['local1']['id']}))
        self.assertEqual(self.only(self.obs['block_up']),
                         (f"{API}/items/{ids['films']}/move", {'category': ids['cat'], 'place': 'top'}))

    def test_a_switch_and_a_name_are_that_places_own(self):
        cinema = f"{API}/listings/{self.obs['ids']['cinema']}"
        self.assertIn('1 IPTV player watching it right now is cut.', self.obs['off_asks'])
        self.assertEqual(self.only(self.obs['off_posts']), (f'{cinema}/on-output', {'on': False}))
        self.assertEqual(self.only(self.obs['rename_posts']), (f'{cinema}/name', {'name': 'Movies One'}))

    def test_taking_out_says_what_is_left_first(self):
        self.assertIn('No other category sends it now, so IPTV players stop getting it.', self.obs['out_asks'])
        self.assertEqual(self.only(self.obs['out_posts']), (f"{API}/entries/{self.obs['ids']['local1']['entry']}/take-out", {}))
        self.assertIn('The channel collection itself stays as it is.', self.obs['block_out_asks'])
        self.assertEqual(self.obs['block_out_cancelled'], [], 'Cancel takes nothing out')

    def test_the_add_dialog_says_what_stays_and_what_is_here(self):
        self.assertEqual(self.obs['add_title'], 'Add channels to Sports')
        self.assertEqual(self.obs['add_list'], ['HBO', 'Locals', 'Films', 'Action', 'Cinema', 'Drama', 'Local 1', 'Local 2', 'News'])
        self.assertEqual(self.obs['add_here'], [True, True], 'ticked, and nothing to press')
        self.assertEqual(self.obs['add_empty'], ['What you add here stays in any category it is already in.', True])
        self.assertEqual(self.obs['add_one'][1], 'Add 1')
        self.assertIn('News stays in News too.', self.obs['add_one'][0])

    def test_a_late_answer_never_draws_over_a_later_search(self):
        self.assertEqual(self.obs['search_list'], ['Drama'])
        self.assertEqual(self.obs['search_list_after_late'], ['Drama'])

    def test_picks_outlive_a_search_and_a_refusal(self):
        self.assertEqual(self.obs['picked_still'], 'News')
        self.assertEqual(self.obs['refused'], [True, 'Add 2', False, 'It is gone.'])
        ids = self.obs['ids']
        self.assertEqual(self.only(self.obs['add_posts']), (f"{API}/categories/{ids['cat']}/add", {
            'channels': [ids['news'], ids['drama']], 'merged': [], 'collections': []}))
        self.assertTrue(self.obs['add_closed'])
        self.assertTrue(self.obs['add_toast'].startswith('News and Drama are in Sports.'))

    def test_for_one_login_what_is_in_it_is_locked_and_its_order_is_not(self):
        self.assertEqual(self.obs['login_locked'], [['true', 'true', None]] * 2)
        self.assertIn('the same for every login', self.obs['login_why'])

    def test_the_toast_never_says_more_was_added_than_was(self):
        self.assertTrue(self.obs['add_some'].startswith('1 thing is in Sports.'), self.obs['add_some'])
        self.assertTrue(self.obs['add_none'].startswith('Nothing was added. 1 channel could not be added yet.'), self.obs['add_none'])

    def test_a_kinds_count_goes_with_the_search_it_was_made_for(self):
        self.assertEqual(self.obs['counts_all'], ['', 'merged2', 'collection1', 'channel'])
        self.assertEqual(self.obs['counts_kind'], self.obs['counts_all'], 'the same words, so the same counts')
        self.assertEqual(self.obs['counts_new_search'][2], 'collection')

    def test_a_collection_that_holds_nothing_is_drawn_after_a_full_page(self):
        self.assertEqual(self.obs['full_page_last'], [101, '[Films]'])

    def test_a_new_category_opens_with_the_dialog_up_once(self):
        self.assertEqual(self.obs['asked_open'], ['Add channels to Sports', ''], 'the address no longer asks')


if __name__ == '__main__':
    unittest.main()
