"""A channel collection's page (static/js/channel-collection.js with filter-bar.js,
column-picker.js, sort-menu.js and schedule-fields.js), driven in jsdom over the page as the app
rendered it (tests/support/channel_collection_page.mjs), per mockup 111 and
dev/docs/DESIGN-collections.md D11, D17 (dev/changelog/2260). Throwaway temp SQLite DB - never
the live dvr.db. No dev/docs/BUGS.md entry: a feature.

  python3 -m unittest tests.test_channel_collection_js
"""
import json
import os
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
from app.database import (DYNAMIC_TRIGGER_SYNC, TEST_STATUS_COMPLETED, TEST_STATUS_FAILED, Channel,  # noqa: E402
                          ChannelTest, OutputDynamicMember)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'channel_collection_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
_OBSERVED = {}


def _seed_checks(ids):
    """Cinema: a picture, then a check that got an HTTP 404 and took none. News: passed on a black
    screen. Drama: captured by hand after its check. Action: never checked."""
    at = datetime(2026, 12, 1, 12, 0)
    for name, day, status, detail, shot in (
            ('Cinema', 0, TEST_STATUS_COMPLETED, None, '/x/cinema.jpg'),
            ('Cinema', 1, TEST_STATUS_FAILED, 'No data received after 3 connection attempts: Connection failed - ffmpeg exited '
             'with error: Error opening input files: Server returned 404 Not Found (exit code 8)', None),
            ('News', 0, TEST_STATUS_COMPLETED, 'Screenshot nearly all black - stream may not be showing content', '/x/news.jpg'),
            ('Drama', 0, TEST_STATUS_COMPLETED, None, '/x/drama.jpg')):
        start = at + timedelta(days=day)
        db.session.add(ChannelTest(channel_id=ids[name], test_started_at=start, test_ended_at=start + timedelta(seconds=30),
                                   status=status, error_detail=detail, screenshot_path=shot))
    db.session.get(Channel, ids['Drama']).screenshot_captured_at = at + timedelta(days=2)


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class CollectionScriptTests(unittest.TestCase):
    """Films, filled by a search of the Movies category: Cinema is in it, Action was left out,
    Drama no longer matches, and News was added by hand."""

    def setUp(self):
        if _OBSERVED:
            self.obs = _OBSERVED
            return
        t = make_test_app(csrf=False)
        try:
            account = make_account('Acct')
            ids = {name: make_channel(account, name=name, category_name=cat).id
                   for name, cat in (('Cinema', 'Movies'), ('Action', 'Movies'), ('Drama', 'Movies'), ('News', 'News'))}
            _seed_checks(ids)
            db.session.commit()
            output_arrangement.reconcile()
            coll_id = cc.make_collection('Films', 'f.cat=Movies', [ids['News']])['id']
            by_channel = {m.channel_id: m.id for m in OutputDynamicMember.query.filter_by(collection_id=coll_id)}
            cc.set_left_out(by_channel[ids['Action']], True, cc.OF_COLLECTION)
            db.session.get(Channel, ids['Drama']).category_name = 'Elsewhere'
            db.session.commit()
            cc.refresh([cc.of_collection(coll_id)], DYNAMIC_TRIGGER_SYNC)
            db.session.remove()
            url = f'/channel-collections/{coll_id}'
            page = t.client.get(url)
            self.assertEqual(page.status_code, 200)
            with tempfile.TemporaryDirectory() as tmp:
                with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                    fh.write(page.get_data(as_text=True))
                with open(os.path.join(tmp, 'url.txt'), 'w', encoding='utf-8') as fh:
                    fh.write(url)
                # The same page once the collection is on the IPTV output, its category named
                # Late films (dev/changelog/2262).
                from app import dynamic_categories
                dynamic_categories.put_on_output(coll_id, 'Late films')
                # And in a category of the owner's own as well, then in that one alone.
                from app import output_listings
                output_listings.add(output_arrangement.make_category('Weekend')['id'], collection_ids=[coll_id])
                db.session.remove()
                with open(os.path.join(tmp, 'on.html'), 'w', encoding='utf-8') as fh:
                    fh.write(t.client.get(f'{url}?tab=settings').get_data(as_text=True))
                dynamic_categories.take_off_output(coll_id)
                db.session.remove()
                with open(os.path.join(tmp, 'inside.html'), 'w', encoding='utf-8') as fh:
                    fh.write(t.client.get(f'{url}?tab=settings').get_data(as_text=True))
                proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True,
                                      text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
            _OBSERVED.update(json.loads(proc.stdout))
            _OBSERVED.update(coll_id=coll_id, members=by_channel, ids=ids)
        finally:
            t.cleanup()
        self.obs = _OBSERVED

    def member(self, name):
        return self.obs['members'][self.obs['ids'][name]]

    def test_the_page_draws_with_no_script_error(self):
        # Rename reloads the page and Delete goes to the list, neither of which jsdom can do.
        self.assertEqual([e for e in self.obs['errors'] if 'navigation to another Document' not in e], [])

    def test_it_goes_on_the_iptv_output_and_comes_off_asked_first(self):
        """dev/changelog/2262: Where it is used. Taking it off, and deleting it while it is on,
        both say which category goes."""
        api = f"/api/channel-collections/{self.obs['coll_id']}"
        self.assertIn('IPTV players get its channels as a category called Films', self.obs['on_output_text'])
        self.assertEqual(self.obs['on_output'], [{'method': 'POST', 'path': f'{api}/output', 'body': {'on': True}}])
        self.assertEqual([e for e in self.obs['on_errors'] if 'navigation to another Document' not in e], [])
        self.assertIn('The category Late films', self.obs['used_card'])
        self.assertIn('A name of its own', self.obs['used_card'])
        self.assertIn('The category Late films is removed. Films, its channels and its health check stay',
                      self.obs['off_output_text'])
        self.assertEqual(self.obs['off_output'], [{'method': 'POST', 'path': f'{api}/output', 'body': {'on': False}}])
        self.assertIn('Late films', self.obs['on_delete_text'])
        self.assertEqual(self.obs['on_deleted'], [{'method': 'DELETE', 'path': api, 'body': {'off_output': True}}])

    def test_the_owners_own_categories_it_is_in_are_named_before_anything_goes(self):
        """dev/docs/BUGS.md 2026-12-30 @ 04:45:21 AM: Delete on one only in the owner's own category sent no word
        that the person was told, so the server refused it every time."""
        said = 'You put it in Weekend on the IPTV output, and what it brings there goes with it.'
        self.assertIn('It stays in Weekend.', self.obs['off_output_text'])
        self.assertIn('IPTV players lose that category', self.obs['off_output_text'])
        self.assertIn(said, self.obs['on_delete_text'])
        self.assertNotIn('Weekend', self.obs['delete_text'])
        self.assertIn(said, self.obs['inside_delete_text'])
        self.assertIn('IPTV players lose its channels', self.obs['inside_delete_text'])
        self.assertEqual(self.obs['inside_deleted'], [{
            'method': 'DELETE', 'path': f"/api/channel-collections/{self.obs['coll_id']}", 'body': {'off_output': True}}])

    def test_the_table_has_a_column_per_fact_with_health_check_among_them(self):
        self.assertEqual(self.obs['heads'], ['', 'Channel', 'Status', 'Health check', 'Score', 'Format', 'Last checked',
                                             'Failure reason', 'Shot', 'Account', 'Since', ''])

    def test_what_was_wrong_is_a_few_words_with_the_whole_message_in_the_tip(self):
        rows = self.obs['facts']
        self.assertEqual({n: r['reason'] for n, r in rows.items()},
                         {'Cinema': 'HTTP 404', 'News': 'Black screen', 'Drama': '-', 'Action': '-'})
        self.assertIn('Server returned 404 Not Found', rows['Cinema']['reason_tip'])
        self.assertIn('The check passed, but noted this.', rows['News']['reason_tip'])
        self.assertEqual(self.obs['by_reason'][:2], ['News', 'Cinema'], 'a row with none sorts last')

    def test_the_newest_screenshot_shows_and_one_older_than_the_latest_check_says_when(self):
        rows = self.obs['facts']
        self.assertTrue(rows['Cinema']['shot'].endswith('/cinema.jpg'), 'the failed check took none')
        self.assertIn('12/1/26', rows['Cinema']['shot_age'])
        self.assertTrue(rows['News']['shot'].endswith('/news.jpg'))
        self.assertEqual(rows['News']['shot_age'], 'No age')
        self.assertIn(f"/manual-ch{self.obs['ids']['Drama']}.jpg?v=", rows['Drama']['shot'], 'captured by hand since')
        self.assertEqual(rows['Drama']['shot_age'], 'No age')
        self.assertIsNone(rows['Action']['shot'])
        self.assertEqual(self.obs['shot_opened'], rows['News']['shot'])

    def test_the_channels_in_it_come_first_and_the_rest_are_dimmed_never_hidden(self):
        self.assertEqual(self.obs['names'], ['Cinema', 'News', 'Action', 'Drama'])
        self.assertEqual(self.obs['statuses'], {'Cinema': 'In it', 'News': 'In it', 'Action': 'Left out',
                                                'Drama': 'No longer matches'})
        self.assertEqual(self.obs['dimmed'], ['Action', 'Drama'])
        self.assertEqual(self.obs['count'], '4')
        self.assertEqual(self.obs['by_hand'], ['News'])

    def test_a_channel_not_in_it_keeps_its_switch_and_cannot_move_it(self):
        self.assertEqual(self.obs['switches'], {'Cinema': 'on', 'News': 'on', 'Action': 'on, locked',
                                                'Drama': 'on, locked'})

    def test_the_switch_posts_to_the_members_own_route_and_says_it_stays(self):
        self.assertEqual(self.obs['switch_off'], [{'method': 'POST', 'body': {'on': False},
                                                  'path': f"/api/channel-collections/members/{self.member('Cinema')}/health-check"}])
        self.assertIn('stays in Films, and its health check skips it', self.obs['switch_off_toast'])

    def test_a_rows_menu_leaves_out_or_puts_back(self):
        self.assertEqual(self.obs['menu_in'], ['Preview', 'Turn its health check off here', 'Leave out'])
        self.assertEqual(self.obs['menu_left_out'], ['Preview', 'Put back'])
        self.assertEqual(self.obs['leave_out'], [{'method': 'POST', 'body': {'left_out': True},
                                                 'path': f"/api/channel-collections/members/{self.member('Cinema')}/left-out"}])
        self.assertIn('It stays out until you put it back', self.obs['leave_out_toast'])
        self.assertEqual(self.obs['put_back'], [{'method': 'POST', 'body': {'left_out': False},
                                                'path': f"/api/channel-collections/members/{self.member('Action')}/left-out"}])
        self.assertEqual(self.obs['preview'], [{'method': 'PREVIEW', 'body': None,
                                               'path': f"channel:{self.obs['ids']['Cinema']}"}])

    def test_find_and_sort_are_a_view_of_the_rows(self):
        self.assertEqual(self.obs['found'], ['Drama'])
        self.assertEqual(self.obs['found_count'], '1 of 4')
        self.assertEqual(self.obs['by_name'], ['Action', 'Cinema', 'Drama', 'News'])
        self.assertEqual(self.obs['by_name_reversed'], ['News', 'Drama', 'Cinema', 'Action'])

    def test_three_tabs_and_one_panel_at_a_time(self):
        self.assertEqual(self.obs['tabs'], ['Channels 2', 'History 3', 'Settings'])
        self.assertEqual(self.obs['panels_shown'], ['channels'])
        self.assertEqual(self.obs['panels_after_tab'], ['settings'])

    def test_settings_runs_the_search_and_the_check_through_their_own_routes(self):
        api = f"/api/channel-collections/{self.obs['coll_id']}"
        self.assertEqual(self.obs['run_now'], [{'method': 'POST', 'path': f'{api}/refresh', 'body': {}}])
        self.assertIn('2 joined, 1 left', self.obs['run_now_toast'])
        self.assertIn('2 channels', self.obs['check_card'])
        self.assertEqual(len(self.obs['check_started']), 1)
        self.assertRegex(self.obs['check_started'][0]['path'], r'^/api/channel-tests/on-demand/\d+/start$')
        self.assertEqual(self.obs['schedule_modes'], ['None', 'One time', 'Recurring*'])
        self.assertTrue(any(p['path'].endswith('/schedule') or 'schedule' in p['path'] for p in self.obs['unscheduled']),
                        self.obs['unscheduled'])

    def test_its_running_check_shows_at_the_top_and_no_other_check_does(self):
        run = self.obs['run']
        self.assertEqual(run['errors'], [])
        self.assertEqual(run['idle'], [False, False])
        self.assertEqual(run['another_check'], [False, False])
        self.assertEqual(run['running'], [True, True])
        self.assertEqual((run['heading'], run['done']), ('Testing on 1 of 2 accounts', '1/2'))
        self.assertEqual(run['lines'], ['Cinema', 'Not testingIt is blocked right now'])
        self.assertIn('First run', run['log'])
        self.assertTrue(run['picture'], 'a screenshot opens')
        self.assertEqual(len(run['stopped']), 1)
        self.assertRegex(run['stopped'][0], r'^/api/channel-tests/on-demand/\d+/stop$')
        self.assertEqual(run['ended'], [False, False])

    def test_a_run_starting_under_the_page_reads_the_head_again(self):
        self.assertGreaterEqual(self.obs['run']['page_reads'], 2)

    def test_only_channels_the_check_would_test_have_a_box_and_the_bar_waits_for_a_tick(self):
        pick = self.obs['pick']
        self.assertEqual(pick['errors'], [])
        self.assertEqual(pick['boxes'], ['Cinema', 'News'])
        self.assertTrue(pick['start'])
        self.assertEqual(pick['one'], {'hidden': False, 'words': '1 channel selected', 'all': 'Select all 2', 'off': False})
        self.assertTrue(pick['some'], 'the heading box shows that some are ticked')

    def test_select_all_takes_what_the_filters_leave_and_test_selected_sends_only_those(self):
        pick, ids = self.obs['pick'], self.obs['ids']
        self.assertEqual(pick['filtered_away'],
                         {'hidden': False, 'words': '0 channels selected (1 more not shown)', 'all': 'Select all 1', 'off': True})
        self.assertEqual(pick['all_that_match']['words'], '1 channel selected (1 more not shown)')
        self.assertTrue(pick['boxed'])
        self.assertEqual([p['body'] for p in pick['sent']], [{'channel_ids': [ids['News']]}])
        self.assertRegex(pick['sent'][0]['path'], r'^/api/channel-tests/on-demand/\d+/test-selected$')
        self.assertEqual(pick['said'], 'Testing 1 channel.')
        self.assertTrue(pick['after'], 'nothing stays ticked once the run was taken')

    def test_the_heading_box_ticks_all_and_deselect_all_unticks_them(self):
        self.assertEqual(self.obs['pick']['head']['words'], '2 channels selected')
        self.assertEqual(self.obs['pick']['none'], [True, False])

    def test_with_the_tester_busy_the_ticks_stay_until_it_waits_in_line(self):
        pick, ids = self.obs['pick'], self.obs['ids']
        self.assertEqual(pick['busy'], '1 channel selected')
        self.assertEqual(pick['waited'], [{'channel_ids': [ids['Cinema']], 'wait': True}])
        self.assertTrue(pick['waited_after'])

    def test_the_channels_under_test_are_marked_whichever_check_or_account_tests_them(self):
        run = self.obs['run']
        self.assertEqual(run['marked_none'], [])
        self.assertEqual(run['marked_id'], ['Cinema'])
        self.assertEqual(run['marked_stream'], ['News'], 'a test on another account\'s copy')
        self.assertEqual(run['marked_after'], [])

    def test_a_test_ending_reads_the_rows_again_even_from_another_check(self):
        # One read is the press of Test now; the other brings the finished test's result.
        self.assertEqual(self.obs['run']['reads_after'], 2)

    def test_a_second_run_on_an_open_page_starts_with_its_own_log(self):
        self.assertIn('Second run', self.obs['run']['second_log'])
        self.assertNotIn('First run', self.obs['run']['second_log'])

    def test_rename_stop_filling_and_delete_each_ask_first(self):
        api = f"/api/channel-collections/{self.obs['coll_id']}"
        self.assertIn('Its health check is renamed with it', self.obs['rename_dialog'])
        self.assertEqual(self.obs['renamed'], [{'method': 'POST', 'path': api, 'body': {'name': 'Movies'}}])
        self.assertIn('keeps the channels you added by hand', self.obs['clear_text'])
        self.assertEqual(self.obs['clear_cancelled'], [])
        self.assertIn('its search, its health check and its history are deleted', self.obs['delete_text'])
        self.assertEqual(self.obs['deleted'], [{'method': 'DELETE', 'path': api, 'body': {'off_output': False}}])


if __name__ == '__main__':
    unittest.main()
