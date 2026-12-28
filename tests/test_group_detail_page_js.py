"""The group page's confirm dialogs and Remove selected, driven in jsdom over the real page.

dev/docs/BUGS.md 2026-12-05: group-detail.js declared its own `confirmModal(o)`, taking `lines`,
inside its closure. Remove, Force cancel, Remove schedule and Skip next run had been rewritten
to util.js::confirmModal({message, ...}), reached the local one instead and threw
`Cannot read properties of undefined (reading 'map')` on every click, on every group page.
Each of the four is clicked here and must open its dialog and reach its route.

A row showing another check's result names that check (dev/changelog/1887).

Remove selected (dev/changelog/1886) takes the visible selection out of the group in one
request to the route a single Remove uses, behind one confirm naming the count. The server's
two refusals reach it as they reach a single Remove: the last channel with Recording on asks
the §15 question, and a recording running right now refuses outright.

The page and its rows are what the Flask app renders for seeded groups; the scripts are the
shipped files; the network is faked by tests/support/group_detail_page.mjs.

    python3 -m unittest tests.test_group_detail_page_js
"""
import json
import os
from datetime import datetime, timedelta
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
HARNESS = os.path.join(REPO, 'tests', 'support', 'group_detail_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

from app import account_links, duplicate_streams  # noqa: E402
from app.database import db  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_channel_test,  # noqa: E402
                                make_group, set_check)

_OBS = None


def _seed_fold():
    """A group of four channels (dev/changelog/1893, 2032): FOX on three accounts, the one
    it shows as turned off for it; News, which one account lists twice; Zed with a second
    account as an auto backup; Solo alone."""
    now = datetime.utcnow()
    attic, basement, cellar = (make_account(name=n, last_sync_at=now)
                               for n in ('Attic', 'Basement', 'Cellar'))
    db.session.commit()
    account_links.create_provider('Fold provider', [attic.id, basement.id, cellar.id])

    def copy(acc, name, sid):
        ch = make_channel(acc, name=name, last_seen_at=now)
        ch.stream_url = ch.raw_stream_url = f'http://{acc.name.lower()}.example/live/u/p/{sid}.ts'
        ch.provider_stream_id = str(sid)
        ch.epg_channel_id = f'stream{sid}.test'
        return ch

    ch = {'fox_a': copy(attic, 'FOX 1 HD', 1), 'fox_b': copy(basement, 'Fox One', 1),
          'fox_c': copy(cellar, 'Fox 1 Cellar', 1),
          'news_1': copy(attic, 'News', 2), 'news_2': copy(attic, 'News backup', 2),
          'zed': copy(attic, 'Zed TV', 3), 'zed_b': copy(basement, 'Zed', 3),
          'solo': copy(basement, 'Apex Solo', 4)}
    db.session.flush()
    # The fold first, so each row names its provider channel and the group holds each
    # channel once (dev/changelog/2032): FOX with Attic turned off for it, News, Zed, Solo.
    duplicate_streams.recompute()
    db.session.flush()
    db.session.expire_all()     # the recompute wrote the rows' provider channels in SQL
    fold = make_group(name='Fold feeds', in_guide=False, disabled=[ch['fox_a'].id],
                      members=[ch[k] for k in ('fox_a', 'fox_b', 'news_1', 'news_2', 'zed', 'solo')])
    db.session.commit()
    return fold, {k: c.id for k, c in ch.items()}, {'attic': attic.id, 'basement': basement.id}


def _observe():
    global _OBS
    if _OBS is not None:
        return _OBS
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='group_detail_page_js_')
    try:
        acc = make_account()
        chs = [make_channel(acc, name=n) for n in ('Alpha East', 'Bravo West', 'Charlie HD')]
        sched = make_group(name='Sharks feeds', members=chs, in_guide=False)
        set_check(sched, status='SCHEDULED', recurring=True)
        stuck = make_group(name='Stuck check', members=chs[:1], in_guide=False)
        set_check(stuck, status='RUNNING')
        # Alpha East's latest finished test is another check's, Bravo West's this one's.
        hockey = make_group(name='Hockey', members=chs[:1], in_guide=False, recording=False,
                            job_name='Hockey check')
        db.session.flush()
        make_channel_test(chs[0], job_id=hockey.check.id, status='COMPLETED')
        make_channel_test(chs[1], job_id=sched.check.id, status='COMPLETED')
        db.session.commit()
        fold, fold_ids, fold_accounts = _seed_fold()
        plain_chs = [make_channel(acc, name=n) for n in ('Delta One', 'Echo Two', 'Foxtrot Off')]
        db.session.flush()
        plain = make_group(name='Plain feeds', members=plain_chs, in_guide=True,
                           disabled=[plain_chs[2].id])
        # Status starts off (it repeats Score, dev/changelog/1968); these pages are a person's
        # who turned it on, so the status cell's notes can be read.
        from app.database import RecordingProfile, UserPref
        from app.routes.channel_groups import GROUP_DETAIL_COLUMNS, GROUP_DETAIL_COLUMNS_OFF
        db.session.add(RecordingProfile(name='Padded', pre_padding_minutes=5, post_padding_minutes=30))
        db.session.add(UserPref(key='group_detail_columns_check', value=json.dumps({
            'order': list(GROUP_DETAIL_COLUMNS['check']),
            'hidden': [k for k in GROUP_DETAIL_COLUMNS_OFF if k != 'status']})))
        big_chs = [make_channel(acc, name=f'Chan {n:03d}') for n in range(1, 121)]
        db.session.flush()
        big = make_group(name='Big feeds', members=big_chs, in_guide=False)
        old = datetime.utcnow() - timedelta(days=9)
        ran = {'status': 'COMPLETED', 'completed_at': datetime.utcnow() - timedelta(days=1)}
        kept = make_group(name='Kept to test', members=chs, in_guide=False, recording=False, created_at=old, job=dict(ran),
                          delete_at=datetime.utcnow() + timedelta(days=30))
        mixed = make_group(name='Mostly tested', members=chs, in_guide=False, created_at=old, job=dict(ran),
                           disabled=[chs[1].id, chs[2].id])
        db.session.commit()
        meta = {}
        for key, grp in (('sched', sched), ('stuck', stuck), ('fold', fold), ('plain', plain),
                         ('big', big), ('kept', kept), ('mixed', mixed)):
            path = f'/channel-groups/{grp.id}'
            page = t.client.get(path)
            assert page.status_code == 200, page.status_code
            rows = t.client.get(f'/api/channel-groups/{grp.id}/detail-rows?job_id={grp.check.id}')
            assert rows.status_code == 200, rows.status_code
            with open(os.path.join(tmp, f'{key}.html'), 'w', encoding='utf-8') as fh:
                fh.write(page.get_data(as_text=True))
            with open(os.path.join(tmp, f'{key}-rows.json'), 'w', encoding='utf-8') as fh:
                json.dump(rows.get_json(), fh)
            if grp in (kept, mixed):
                with open(os.path.join(tmp, f'{key}-collection.json'), 'w', encoding='utf-8') as fh:
                    json.dump(t.client.get(f'/api/channel-groups/{grp.id}/collection').get_json(), fh)
            meta[key] = {'path': path, 'group_id': grp.id, 'job_id': grp.check.id,
                         'group_name': grp.name, 'channel_ids': [c.id for c in chs]}
        meta['plain']['channel_ids'] = [c.id for c in plain_chs]
        meta['fold']['ids'] = fold_ids
        meta['fold']['accounts'] = fold_accounts
        with open(os.path.join(tmp, 'meta.json'), 'w', encoding='utf-8') as fh:
            json.dump(meta, fh)
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stderr[-4000:]}')
        _OBS = {'obs': json.loads(proc.stdout), 'meta': meta}
        return _OBS
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class GroupPageDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.meta = got['obs'], got['meta']
        m = cls.meta['sched']
        cls.job_api = f"/api/channel-tests/on-demand/{m['job_id']}"
        cls.remove_url = f"/api/channel-groups/{m['group_id']}/members/remove"
        cls.A, cls.B, cls.C = m['channel_ids']

    def _ran_clean(self, obs):
        self.assertNotIn('threw', obs)
        self.assertEqual(obs['errors'], [])

    def test_both_pages_boot_clean(self):
        self.assertEqual(self.obs['sched']['errors'], [])
        self.assertEqual(self.obs['stuck']['errors'], [])

    def test_a_check_on_several_accounts_draws_a_line_for_each(self):
        """dev/changelog/2436, mockup 116: every account has its line, with what it tests, or
        the countdown and how its last test went, or why it cannot test."""
        o = self.obs['live']['several']
        self._ran_clean(o)
        self.assertTrue(o['many'])
        self.assertEqual(o['heading'], 'Testing on 2 of 3 accounts')
        self.assertEqual(o['msg'], 'Testing on 2 of 3 accounts. 3 of 9 channels done.')
        one, two, three = o['rows']
        self.assertEqual(one[0], 'One <b>')
        self.assertIn('CW <East>', one[1])
        self.assertTrue(one[2] and one[3])
        self.assertEqual(one[4], '1')
        self.assertIn('Its connection is in use by a recording', two[1])
        self.assertEqual(two[2:5], ['', '', ''])
        self.assertRegex(three[1], r'Resting, (19|20) s left')
        self.assertIn('Failed: CW West', three[1])
        self.assertEqual(o['pics'], [True, False, '/channel-tests/screenshots/a.jpg'])

    def test_a_poll_keeps_each_accounts_line_where_it_is(self):
        o = self.obs['live']['several']
        self.assertTrue(o['kept'])
        self.assertEqual(o['ticked'], [True, True], 'the title counts down, the line under it is left alone')
        self.assertIn('Passed: CW <East>', o['after'])

    def test_the_log_names_each_account_and_narrows_to_one(self):
        o = self.obs['live']['several']
        self.assertEqual([line.split('] ', 1)[1] for line in o['log']],
                         ['The run Starting run', 'One <b> URL: x', 'Two Skipped'])
        self.assertEqual(o['options'], ['All accounts', 'One <b>', 'Two', 'Three'])
        self.assertEqual([line.split('] ', 1)[1] for line in o['narrowed']],
                         ['One <b> URL: x', 'One <b> Mine'])
        self.assertEqual(o['count'], '2 entries')
        self.assertEqual(len(o['copied']), 1)
        self.assertIn('One <b> Mine', o['copied'][0])
        self.assertNotIn('Later', o['copied'][0])

    def test_a_check_on_one_account_keeps_the_card_it_had(self):
        o = self.obs['live']['one']
        self._ran_clean(o)
        self.assertFalse(o['many'])
        self.assertEqual((o['heading'], o['name']), ('Testing channel', 'Solo'))

    def test_a_row_is_testing_while_another_accounts_copy_of_it_is(self):
        """A check tests a channel on any account that carries it (dev/changelog/2438), and
        this page lists one account's row: that row says Testing, and only that row."""
        o = self.obs['fold_testing']['copy']
        self._ran_clean(o)
        ids = self.meta['fold']['ids']
        self.assertEqual(o['marked'], [ids['zed']])
        self.assertEqual(self.obs['fold_testing_own']['own']['marked'], [ids['solo']])

    def test_a_row_showing_another_checks_result_names_it(self):
        """dev/changelog/1887: a row's test from another check never reads the same as this
        check's own; the row names the check, and the bar says how many rows differ."""
        o = self.obs['sched']['sources']
        self._ran_clean(o)
        self.assertEqual([s['text'] for s in o['alpha']], ['From Hockey check'])
        self.assertIn('the "Hockey check" health check', o['alpha'][0]['tip'])
        self.assertEqual(o['bravo'], [])
        self.assertIn('1 channel from another test', o['legend'])
        self.assertIn('1 channel in the list shows the result of another test', o['bar_tip'])
        self.assertIn('This check has no finished test of it newer than that one', o['alpha'][0]['tip'])

    def test_a_status_note_wraps_instead_of_widening_the_table(self):
        """dev/docs/BUGS.md 2026-12-05 @ 08:06:11 AM: every .gd-table cell is held to one line, so a
        "From <check name>" note under a status widened the Status column until the table no
        longer fit a laptop window and the page drew its phone cards. The note sits in the
        status cell, and that cell's notes are the ones style.css lets wrap."""
        o = self.obs['sched']['sources']
        self._ran_clean(o)
        self.assertEqual([s['cell'] for s in o['alpha']], ['gd-c-status'])
        with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as fh:
            css = fh.read()
        self.assertRegex(css, r'\.gd-table td\.gd-c-status \.gd-sub\s*\{[^}]*white-space:\s*normal')

    def test_skip_next_run_asks_then_posts(self):
        o = self.obs['sched']['skip_next']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Skip next run')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Skip next run'])
        self.assertEqual([(p['method'], p['url']) for p in o['posts']],
                         [('POST', f'{self.job_api}/skip-next')])

    def test_remove_schedule_asks_then_posts(self):
        o = self.obs['sched']['unschedule']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Remove schedule')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Remove schedule'])
        self.assertEqual([(p['method'], p['url']) for p in o['posts']],
                         [('POST', f'{self.job_api}/unschedule')])

    def test_force_cancel_asks_then_posts(self):
        o = self.obs['stuck']['force_cancel']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Force cancel check')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Force cancel'])
        job = self.meta['stuck']['job_id']
        self.assertEqual([(p['method'], p['url']) for p in o['posts']],
                         [('POST', f'/api/channel-tests/on-demand/{job}/force-cancel')])

    def test_remove_one_channel_asks_then_posts(self):
        o = self.obs['sched']['remove_one']
        self._ran_clean(o)
        self.assertEqual(o['menu_label'], 'Remove from merged channel')
        self.assertEqual(o['dialog']['title'], 'Remove from merged channel')
        self.assertIn('"Alpha East" is removed from this merged channel. It is not deleted', o['dialog']['body'])
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Remove'])
        self.assertEqual(o['posts'], [{'url': self.remove_url, 'method': 'POST',
                                       'body': {'channel_ids': [self.A], 'confirm': False}}])

    def test_remove_selected_is_off_until_something_is_selected(self):
        o = self.obs['sched']['remove_selected']
        self.assertIs(o['disabled_before'], True)
        self.assertIs(o['disabled_after'], False)

    def test_remove_selected_asks_once_naming_the_count_and_posts_them_together(self):
        o = self.obs['sched']['remove_selected']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'Remove from merged channel')
        self.assertIn('2 channels are removed from this merged channel. They are not deleted', o['dialog']['body'])
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Remove'])
        self.assertEqual(o['posts'], [{'url': self.remove_url, 'method': 'POST',
                                       'body': {'channel_ids': [self.B, self.C], 'confirm': False}}])
        self.assertEqual(o['still_selected'], [], 'a removed channel stays selected')

    def test_the_last_recording_channel_leaving_asks_and_resends_with_confirm(self):
        o = self.obs['sched']['remove_last_recording']
        self._ran_clean(o)
        self.assertEqual(o['first']['title'], 'Remove from merged channel')
        self.assertEqual(o['second']['title'], 'Turn off the last channel it records from?')
        self.assertIn('The 2 selected channels are the last channels', o['second']['body'])
        self.assertIn('1 scheduled recording', o['second']['body'])
        bodies = [p['body'] for p in o['posts'] if p['url'] == self.remove_url]
        self.assertEqual(bodies, [{'channel_ids': [self.B, self.C], 'confirm': False},
                                  {'channel_ids': [self.B, self.C], 'confirm': True}])

    def test_a_running_recording_refuses_with_no_way_to_force_it(self):
        o = self.obs['sched']['remove_while_recording']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'This merged channel is recording right now')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Open the recording'])
        bodies = [p['body'] for p in o['posts'] if p['url'] == self.remove_url]
        self.assertEqual(bodies, [{'channel_ids': [self.B], 'confirm': False}])


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class OneRowPerChannelTests(unittest.TestCase):
    """dev/changelog/1893, 2032: the Channels table has one row per channel, and a group's
    member is the channel. The seeded group (_seed_fold) holds four."""

    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.phone = got['obs']['fold'], got['obs']['fold_phone']
        cls.changes, cls.filtered = got['obs']['fold_changes'], got['obs']['fold_filter']
        m = got['meta']['fold']
        cls.ids = m['ids']
        cls.api = f"/api/channel-groups/{m['group_id']}"

    def test_the_page_draws_clean_at_both_widths(self):
        self.assertEqual(self.obs['errors'], [])
        self.assertEqual(self.phone['errors'], [])
        for name, o in (list(self.obs.items()) + list(self.phone.items())
                        + list(self.changes.items()) + list(self.filtered.items())):
            if isinstance(o, dict):
                self.assertNotIn('threw', o, name)
                self.assertEqual(o['errors'], [], name)

    def test_the_failed_number_and_its_filter_count_the_same_channels(self):
        """dev/docs/BUGS.md 2026-12-23: the number read each channel's own row and the filter
        any row of it, so a copy that failed on another account put a working channel in the
        list. The filter reads the channel's own row too."""
        o = _observe()['obs']['failed_filter']['failed_number']
        self.assertNotIn('threw', o)
        self.assertEqual(o['errors'], [])
        self.assertIn('1 failed', o['tile'])
        self.assertEqual(o['names'], ['Apex Solo'])
        self.assertEqual(o['counts'].get('Fail'), '1', o['counts'])

    def test_one_row_per_channel_sorted_by_name_and_counted_in_channels(self):
        o = self.obs['list']
        self.assertEqual(o['names'], ['Apex Solo', 'FOX 1 HD', 'News', 'Zed TV'])
        self.assertEqual(o['rows'], 4)
        self.assertEqual(o['sorted'], 'Channel')
        self.assertEqual(o['count'], '4')
        self.assertEqual(o['showing'], 'Showing 4 of 4')
        self.assertEqual(o['lead'], '4 channels')
        self.assertIsNone(o['count_tip'], 'a channel is one row, so there is nothing to explain')

    def test_a_channel_is_one_row_however_many_accounts_carry_it(self):
        """dev/changelog/2032: the group's member is the channel. Its row is the copy the
        channel shows as, and no other account's copy draws a row of its own."""
        fox = self.obs['list']['fox']
        self.assertEqual(fox['href'], f"/channels/{self.ids['fox_a']}")
        self.assertEqual(fox['pill'], 'Attic')
        self.assertEqual(fox['other_rows'], 0, 'another account\'s copy drew a row of its own')
        self.assertEqual((fox['rec'], fox['test']), (True, True),
                         'the row\'s switches are the channel\'s own')

    def test_the_account_cell_names_one_account_and_counts_the_rest(self):
        o = self.obs['list']
        self.assertEqual(o['fox']['more'], '+2 more')
        self.assertIn('Basement and Cellar', o['fox']['more_tip'])
        self.assertEqual(o['zed']['more'], '+1 more')
        self.assertIsNone(o['solo']['more'])
        self.assertIsNone(o['news']['more'], 'a second row on one account is not another account')
        self.assertTrue(o['zed']['caret'], 'a row opens from its name')

    def test_a_channel_one_account_lists_twice_is_not_a_duplicate_here(self):
        """One account's two rows of a stream are one channel of the group, so the page has
        no DUP to flag and no duplicates to remove (dev/changelog/2032)."""
        o = self.obs['list']
        self.assertIsNone(o['news']['dup'])
        self.assertIsNone(o['banner'])
        self.assertIs(o['kebab_dedup_disabled'], True)
        self.assertEqual(self.obs['opened']['news_lines'], [],
                         'a channel on one account has no accounts to list')

    def test_an_opened_channel_lists_its_accounts_each_with_its_own_recording_switch(self):
        o = self.obs['opened']
        self.assertIn('One channel, on 3 accounts.', o['lede'])
        # Attic is turned off for this channel in the seed, so a recording starts on the
        # best other account.
        self.assertEqual([(ln['account'], ln['name'], ln['notes']) for ln in o['lines']],
                         [('Attic', 'FOX 1 HD', []), ('Basement', 'Fox One', ['used first']),
                          ('Cellar', 'Fox 1 Cellar', ['auto backup'])])
        self.assertEqual(o['lines'][0]['switches'], ['backup:rec:false', 'part:test:true'],
                         'the shown row\'s account has its own switch, drawn off')
        self.assertEqual(o['lines'][1]['switches'], ['backup:rec:true'])
        self.assertEqual(o['lines'][2]['switches'], ['backup:rec:true'])

    def test_the_rows_switch_moves_the_channel_through_the_one_route(self):
        self.assertEqual(self.obs['row_switch']['posts'], [{
            'url': f'{self.api}/members/participation', 'method': 'POST',
            'body': {'channel_id': self.ids['fox_a'], 'field': 'test_enabled',
                     'enabled': False, 'confirm': False}}])

    def test_an_accounts_switch_turns_that_account_off_and_back_on_for_the_channel(self):
        """dev/changelog/2032: the answer is stored on the member, through its own route,
        in both directions. It used to add the copy as a row with both switches off."""
        off = self.obs['account_off']
        self.assertEqual(off['posts'], [{
            'url': f'{self.api}/members/account', 'method': 'POST',
            'body': {'channel_id': self.ids['fox_c'], 'off': True}}])
        self.assertIs(off['still_open'], True)
        self.assertEqual(self.obs['account_on']['posts'], [{
            'url': f'{self.api}/members/account', 'method': 'POST',
            'body': {'channel_id': self.ids['fox_a'], 'off': False}}])

    def test_removing_a_channel_sends_its_row(self):
        o = self.obs['remove_channel']
        self.assertIn('Remove from merged channel', o['menu'])
        self.assertIn('"FOX 1 HD" is removed from this merged channel.', o['dialog']['body'])
        self.assertEqual([p['body'] for p in o['posts']],
                         [{'channel_ids': [self.ids['fox_a']], 'confirm': False}])

    def test_selection_is_counted_in_channels(self):
        o = self.obs['select_channel']
        self.assertEqual(o['count'], '1 channel selected')
        self.assertEqual(o['test_btn'], 'Test selected (1)')
        self.assertEqual(o['all'], '4 channels selected')
        self.assertIn('4 channels are removed from this merged channel.', o['dialog']['body'])

    def test_a_missing_row_says_so_on_the_row_and_on_its_own_line(self):
        o = self.changes['a_rows_warning']
        self.assertEqual(len([b for b in o['row_badges'] if 'missing' in b.lower()]), 1, o['row_badges'])
        by = {ln['account']: ln for ln in o['lines']}
        self.assertEqual(len([b for b in by['Attic']['badges'] if 'missing' in b.lower()]), 1)
        self.assertEqual(by['Basement']['badges'], [])

    def test_channels_no_subscription_carries_are_counted_and_removable(self):
        o = _observe()['obs']['fold_uncarried']['banner']
        self.assertIs(self.obs['list']['uncarried_banner'], False, 'drawn with nothing to count')
        self.assertIs(o['shown'], True)
        self.assertEqual(o['title'], '2 channels in this merged channel are on none of your accounts right now')
        self.assertIn('2 channels will be taken out of Fold feeds', o['dialog']['body'])
        self.assertEqual(o['posts'][-1]['url'], f'{self.api}/members/remove-uncarried')

    def test_the_account_filter_counts_a_channel_on_every_account_that_carries_it(self):
        o = self.filtered['account_is_not']
        self.assertEqual(dict(map(tuple, o['counts'])), {'Attic': '3', 'Basement': '3', 'Cellar': '1'},
                         'FOX and Zed are on Basement too, through another account\'s copy')
        self.assertEqual(o['names'], ['Apex Solo'],
                         'a channel on Attic and Basement is on Attic, whatever its other copy')
        self.assertEqual(o['chips'], ['Account is not Attic'])

    def test_a_remove_confirm_does_not_promise_a_return_to_the_guide(self):
        """dev/docs/BUGS.md 2026-12-05 @ 04:01:56 PM: joining a group stopped taking a channel
        out of the guide in dev/changelog/751, so leaving one puts nothing back there."""
        got = _observe()['obs']
        bodies = [self.obs['remove_channel']['dialog']['body'], self.obs['select_channel']['dialog']['body'],
                  got['sched']['remove_one']['dialog']['body']]
        for body in bodies:
            self.assertNotIn('guide', body.lower())
            self.assertIn('in your channel list', body)

    def test_the_phones_cards_are_the_tables_own_rows(self):
        """A phone draws the table's rows as cards (.pcard, design/standard.md 4.10,
        dev/changelog/1968): the same names in the same order, the check's word and Records as
        the card's chips, the facts on one line under the name, and the opened row carrying the
        two switches, Test, Preview and Channel page. Every card has its checkbox before the
        logo, with no Select mode to turn on first (dev/changelog/2199), and a tap in the
        checkbox's cell ticks the row and shows the bulk bar without opening it
        (dev/changelog/2198)."""
        o = self.phone['cards']
        self.assertNotIn('threw', o)
        self.assertEqual(o['names'], ['Apex Solo', 'FOX 1 HD', 'News', 'Zed TV'])
        self.assertEqual(o['count'], '4')
        self.assertEqual(o['sort_btn'], 'Name, A to Z')
        self.assertFalse(o['select_chip'])
        self.assertIn('Records', o['fox']['chips'])
        self.assertTrue(o['fox']['line'], 'a phone card names its facts under the name')
        self.assertEqual(o['open_parts'], ['Recording', 'Health check'])
        self.assertEqual(o['open_acts'], ['Test', 'Preview', 'Channel page'])
        self.assertEqual([c['account'] for c in o['copies']], ['Attic', 'Basement', 'Cellar'])
        self.assertEqual(o['picks'], 4)
        self.assertIs(o['bulk_before'], False)
        self.assertEqual(o['ticked'], 1)
        self.assertIs(o['bulk_shown'], True)
        self.assertEqual(o['drawers_after_tick'], o['drawers_before_tick'])

    def test_a_big_number_filters_through_plus_filter(self):
        """No chip row beside + Filter (dev/changelog/2199): a big number's click puts its
        filter on + Filter as a chip, so the list is never narrowed by something the page does
        not show, and a second click takes it off."""
        o = self.phone['quick']
        self.assertNotIn('threw', o)
        self.assertFalse(o['quick_row'])
        self.assertEqual(len(o['rec']), int(o['rec_tile'].split()[0]))
        self.assertEqual(len(o['chips']), 1)
        self.assertIn('Recording', o['chips'][0])
        self.assertEqual(len(o['after_again']), 4)
        self.assertEqual(o['chips_after_again'], [])


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class GroupPageStateTests(unittest.TestCase):
    """The Settings tab's schedule, the "not monitored" note, the guide button and the
    selection count (dev/docs/BUGS.md 2026-12-07; dev/changelog/1928, 1931, 1932, 1969)."""

    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.meta = got['obs'], got['meta']

    def _posts(self, key, scenario):
        o = self.obs[key][scenario]
        self.assertNotIn('threw', o)
        self.assertEqual(o['errors'], [])
        return o['posts']

    def test_opening_settings_and_changing_nothing_does_not_post_the_schedule(self):
        """Every Save re-posted /reschedule, which resumes a paused check, is refused while
        the check runs and puts a skipped run back. The tab saves on change, so mounting the
        schedule's fields must not read as one."""
        self.assertEqual(self.obs['settings_untouched']['save']['mode'], 'recur')
        posts = self._posts('settings_untouched', 'save')
        self.assertEqual([p['url'] for p in posts if 'schedule' in p['url']], [])

    def test_saving_a_changed_schedule_posts_it_once(self):
        posts = self._posts('settings_other_day', 'save')
        job = self.meta['sched']['job_id']
        sent = [p for p in posts if p['url'].endswith('/reschedule')]
        self.assertEqual([p['url'] for p in sent], [f'/api/channel-tests/on-demand/{job}/reschedule'])
        self.assertTrue(sent[0]['body']['recurring'])
        self.assertTrue(self.obs['settings_other_day']['save']['changed'])

    def test_the_not_monitored_note_is_on_the_rows_the_banner_counts(self):
        """The banner counted the rows with Recording on that no recurring check covers,
        while the note sat on every uncovered row, Recording on or off."""
        o = self.obs['plain']['not_monitored']
        self.assertNotIn('threw', o)
        a, b, off = self.meta['plain']['channel_ids']
        # The group's row in the guide is covered by the app's own TV Guide check, through
        # the one channel serving it; the other two are covered by nothing.
        self.assertEqual(sorted(o['participating']), sorted([a, b]))
        self.assertIn(off, o['unmonitored'])
        counted = sorted(set(o['participating']) & set(o['unmonitored']))
        self.assertEqual(len(counted), 1)
        self.assertIn('1 channel not monitored', o['banner'])
        self.assertEqual(sorted(o['noted']), counted)

    def test_the_guide_button_follows_a_group_that_left_the_guide(self):
        """`left_guide` moved the group out of the guide while the header went on offering
        "Remove from Guide", which then tried to add it."""
        o = self.obs['plain']['left_guide']
        self.assertNotIn('threw', o)
        self.assertEqual(o['before'], 'Remove from the TV Guide')
        self.assertEqual(o['after'], 'Add to the TV Guide')

    def test_the_rows_say_whether_the_group_is_in_the_guide(self):
        t = make_test_app()
        try:
            acc = make_account()
            for in_guide in (True, False):
                grp = make_group(name=f'G {in_guide}', members=[make_channel(acc, name=f'C {in_guide}')],
                                 in_guide=in_guide)
                db.session.commit()
                data = t.client.get(f'/api/channel-groups/{grp.id}/detail-rows').get_json()
                self.assertIs(data['in_guide'], in_guide)
        finally:
            t.cleanup()

    def test_the_selected_count_and_test_selected_read_the_rows_in_view(self):
        """With a search on, the bar counted every picked channel, the bulk switches acted
        on the ones in view and Test selected on all of them."""
        o = self.obs['fold_hidden_selection']['count_and_test']
        self.assertNotIn('threw', o)
        self.assertEqual(o['all'], '4 channels selected')
        self.assertEqual(o['names'], ['Zed TV'])
        self.assertEqual(o['count'], '1 channel selected (3 more not shown)')
        self.assertEqual(o['test_btn'], 'Test selected (1)')
        self.assertTrue(o['clear_shown'])
        sent = [p for p in o['posts'] if p['url'].endswith('/test-selected')]
        self.assertEqual([p['body']['channel_ids'] for p in sent], [[self.meta['fold']['ids']['zed']]])



@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class SettingsTabTests(unittest.TestCase):
    """A group's Settings tab (design/standard.md 4.14, dev/changelog/1969): one list, Basic
    and Advanced at its top, a band per subject, each control saved the moment it changes.
    It replaced a dialog whose Save posted every block at once and reloaded the page."""

    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.meta = got['obs'], got['meta']

    def _o(self, scenario):
        o = self.obs['settings_tab'][scenario]
        self.assertNotIn('threw', o)
        self.assertEqual(o['errors'], [])
        return o

    def test_settings_opens_the_tab_not_a_dialog(self):
        o = self._o('view')
        self.assertEqual(o['tab'], 'Settings')
        self.assertTrue(o['panel_shown'])
        self.assertEqual(o['dialogs_opened'], 0)

    def test_basic_shows_the_common_settings_and_says_how_many_more(self):
        o = self._o('view')
        self.assertEqual(o['view'], 'basic')
        # When is the schedule's own row, there while a schedule is set.
        self.assertEqual(o['basic_rows'], ['Format strategy', 'Schedule', 'When', 'Default recording profile'])
        self.assertEqual(o['note'], 'The most common settings people change. 7 more are in Advanced.')
        blocks = {b[0]: b for b in o['blocks']}
        self.assertEqual(list(blocks), ['format', 'check', 'recording', 'guide', 'warnings', 'delete'])
        self.assertEqual(blocks['check'][3], '1 of 2')
        # Counted once the Format band's rows are drawn, which is after the rest.
        self.assertEqual(blocks['format'][3], '1 setting')
        self.assertEqual([b[1] for b in o['blocks']],
                         ['basic', 'basic', 'basic', 'advanced', 'advanced', 'advanced'])

    def test_advanced_adds_every_row_in_place_each_tagged(self):
        o = self._o('view')
        self.assertEqual(o['view_after'], 'advanced')
        self.assertEqual(o['advanced_rows'], [
            'Format strategy', 'Schedule', 'When', 'Test profile', 'Default recording profile',
            'Guide listings from', 'Warn about mismatched EPG data',
            'Warn when no channel matches the merged channel format', 'Warn about channels no health check covers',
            'Offer to move channels to a channel collection', 'Delete this merged channel on a date'])
        self.assertEqual(o['note_after'], 'All related settings.')
        self.assertEqual(o['tags'], ['Test profile', 'Guide listings from', 'Warn about mismatched EPG data',
                                     'Warn when no channel matches the merged channel format',
                                     'Warn about channels no health check covers',
                                     'Offer to move channels to a channel collection',
                                     'Delete this merged channel on a date', 'Delete on'])

    def test_opening_advanced_is_kept_for_this_page(self):
        posts = self._o('view')['posts']
        self.assertEqual([(p['url'], p['body']) for p in posts],
                         [('/api/user-prefs/group_detail_settings_view', {'value': 'advanced'})])

    def test_a_warning_switch_saves_at_once(self):
        gid = self.meta['sched']['group_id']
        self.assertEqual([(p['url'], p['body']) for p in self._o('warning')['posts']],
                         [(f'/api/channel-groups/{gid}/warnings', {'warnings': {'epg': False}})])

    def test_a_refused_save_puts_the_control_back_and_says_why(self):
        o = self._o('rec_profile')
        self.assertTrue(o['present'])
        self.assertEqual(o['after_refusal'], '')
        self.assertIn('That recording profile no longer exists', o['toast'])

    def test_a_link_to_an_advanced_block_opens_advanced_on_it_without_keeping_it(self):
        o = self._o('delete_focus')
        self.assertEqual(o['view'], 'advanced')
        self.assertEqual(o['lit'], ['delete'])
        self.assertFalse(any('settings_view' in p['url'] and p['body'] == {'value': 'advanced'}
                             for p in o['posts']))

    def test_a_refused_none_puts_the_saved_schedule_back(self):
        """Choosing None while the check runs is refused; the picker must not go on reading
        None over a schedule that is still saved."""
        o = self._o('refused_none')
        job = self.meta['sched']['job_id']
        self.assertEqual([p['url'] for p in o['posts']], [f'/api/channel-tests/on-demand/{job}/unschedule'])
        self.assertEqual(o['mode'], 'recur')
        self.assertTrue(o['when_shown'])

    def test_a_delete_date_waits_for_its_date(self):
        o = self._o('delete_focus')
        self.assertTrue(o['date_row_shown'])
        self.assertTrue(o['waiting'])
        self.assertFalse(any('delete-at' in p['url'] for p in o['posts']))


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class MoveToCollectionTests(unittest.TestCase):
    """The offer to make a channel collection of channels kept only to be tested, its dialog, and
    the TV Guide setup an address can ask for (dev/changelog/2266)."""

    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs, cls.meta = got['obs'], got['meta']

    def _o(self, page, scenario):
        o = self.obs[page][scenario]
        self.assertNotIn('threw', o)
        self.assertEqual(o['errors'], [])
        return o

    def test_a_cards_link_to_another_tab_chooses_it_in_place(self):
        """Through util.js initTabs' goLinks, like every page with tabs (dev/changelog/2272)."""
        o = self._o('tab_go', 'goes')
        self.assertTrue(o['prevented'])
        self.assertEqual(o['active'], [o['wanted']])
        self.assertIn(f"tab={o['wanted']}", o['search'])

    def test_one_nothing_records_from_is_offered_whole(self):
        o = self._o('move_kept', 'move')
        self.assertIn('This looks like a set of channels to check', o['banner']['text'])
        self.assertEqual(o['banner']['buttons'], ['Move it to a channel collection', 'Keep it here'])
        self.assertEqual(o['dialog']['title'], 'Move to a channel collection')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Move it'])
        self.assertIn('Goes away', o['dialog']['body'])
        self.assertIn('its Activity timeline', o['dialog']['body'])
        self.assertIn('Delete dateIt is still deleted ', o['dialog']['body'])
        self.assertEqual(o['name'], 'Kept to test')

    def test_one_that_records_offers_only_the_channels_it_tests(self):
        o = self._o('move_mixed', 'move')
        self.assertIn('Most of these channels are only being tested', o['banner']['text'])
        self.assertEqual(o['dialog']['title'], 'Move 2 channels to a channel collection')
        self.assertIn('Stays1 channel, the TV Guide row, the format and every recording', o['dialog']['body'])
        self.assertIsNone(self._o('move_mixed', 'later')['banner'], 'Not now takes it down for this visit')

    def test_the_move_asks_for_a_name_and_a_refusal_keeps_the_dialog(self):
        for page, kind in (('move_kept', 'all'), ('move_mixed', 'test_only')):
            with self.subTest(page):
                o = self._o(page, 'move')
                self.assertEqual(o['nameless'], 'Give the channel collection a name.')
                self.assertEqual([p['body'] for p in o['posts']], [{'kind': kind, 'name': 'Kept to test'}])
                self.assertEqual(o['refused'], 'Its health check is running.')
                self.assertTrue(o['open_after_refusal'] and o['can_retry'])

    def test_the_menu_opens_the_same_dialog(self):
        self.assertEqual(self._o('move_menu', 'menu')['dialog']['title'], 'Move to a channel collection')

    def test_keep_it_here_is_stored_and_takes_the_offer_down(self):
        o = self._o('move_keep', 'keep')
        self.assertIsNone(o['banner'])
        self.assertEqual(len(o['posts']), 1)
        self.assertIn('/warnings', o['posts'][0]['url'])
        self.assertIn('collection', json.dumps(o['posts'][0]['body']))

    def test_the_address_can_ask_for_the_tv_guide_setup_once(self):
        # The page's own recording dialog is always in the document, so the title says which it is.
        o = self._o('setup_asked', 'asks')
        self.assertEqual(o['dialog']['title'], 'Set up "Kept to test" for recording')
        self.assertEqual(o['address'], '', 'a reload does not ask again')
        # Nothing here matches a format yet. The dialog opened on "the 0 channels that match", so
        # sending it as it stood switched nothing on and left the guide without it.
        self.assertEqual(o['choices'], [['all', True], ['none', False]])
        self.assertEqual(o['sent'], [['all', True]])
        for page in ('setup_not_asked', 'setup_in_guide'):
            self.assertEqual(self._o(page, 'asks')['dialog']['title'], 'Recording in progress', page)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class CustomizePerDeviceTests(unittest.TestCase):
    """Customize this page arranges the cards in place, and a desktop and a phone each keep
    their own layout (design/standard.md 4.4, dev/changelog/1969)."""

    @classmethod
    def setUpClass(cls):
        got = _observe()
        cls.obs = got['obs']

    def _o(self, key):
        o = self.obs[key]['arrange']
        self.assertNotIn('threw', o)
        self.assertEqual(o['errors'], [])
        return o

    def test_the_bar_says_which_view_it_arranges(self):
        self.assertEqual(self._o('customize_desktop')['bar'],
                         'This arranges your desktop view. Your mobile view keeps its own layout.')
        self.assertEqual(self._o('customize_phone')['bar'],
                         'This arranges your mobile view. Your desktop view keeps its own layout.')

    def test_every_card_gets_its_tools_and_the_bar_its_two_buttons(self):
        o = self._o('customize_desktop')
        self.assertEqual(o['tools'], ['Big numbers', 'Channels', 'Health check', 'Format'])
        self.assertEqual(o['buttons'], ['Reset to default', 'Done'])

    def test_a_card_redrawn_whole_keeps_its_tools(self):
        """The big numbers are rewritten whole on every list redraw, strip and all."""
        o = self._o('customize_desktop')
        self.assertEqual(o['tools_after_redraw'], o['tools'])

    def test_a_hidden_card_is_named_in_the_bar_to_bring_back(self):
        self.assertEqual(self._o('customize_desktop')['hidden_list'], ['Format'])

    def test_each_device_saves_its_own_layout(self):
        desk = [p['url'] for p in self._o('customize_desktop')['posts']]
        phone = [p['url'] for p in self._o('customize_phone')['posts']]
        self.assertEqual(desk, ['/api/user-prefs/group_detail_sections_both'])
        self.assertEqual(phone, ['/api/user-prefs/group_detail_sections_both_phone'])
        self.assertEqual(self._o('customize_phone')['posts'][0]['body']['value']['hidden'], ['format'])

    def test_done_takes_the_bar_and_the_tools_away(self):
        o = self._o('customize_desktop')
        self.assertFalse(o['bar_after'])
        self.assertEqual(o['tools_after'], 0)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class ChannelListPagingTests(unittest.TestCase):
    """A group of 120 channels draws 100 at a time, with one size menu for every group
    (dev/changelog/1997)."""

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()['obs']['big']

    def test_the_page_draws_clean(self):
        self.assertEqual(self.obs['errors'], [])
        for name, o in self.obs.items():
            if isinstance(o, dict):
                self.assertNotIn('threw', o, name)
                self.assertEqual(o['errors'], [], name)

    def test_it_opens_on_the_first_hundred_with_the_menu_beside_the_turns(self):
        o = self.obs['opens_on_the_first_hundred']['o']
        self.assertEqual((o['rows'], o['first']), (100, 'Chan 001'))
        self.assertFalse(o['foot_hidden'])
        self.assertEqual(o['showing'], 'Showing 1-100 of 120')
        self.assertEqual(o['label'], 'Page 1 of 2')
        self.assertEqual(o['size'], '100')
        self.assertEqual(o['options'], ['50 per page', '100 per page', '250 per page',
                                        '500 per page', 'All'])
        self.assertTrue(o['prev_disabled'], 'nothing before the first page')

    def test_next_and_prev_turn_the_page(self):
        o = self.obs['next_and_prev']
        self.assertEqual((o['second']['rows'], o['second']['first']), (20, 'Chan 101'))
        self.assertEqual(o['second']['showing'], 'Showing 101-120 of 120')
        self.assertTrue(o['second']['next_disabled'])
        self.assertEqual((o['back']['rows'], o['back']['first']), (100, 'Chan 001'))

    def test_a_new_size_is_drawn_and_stored_under_the_one_key_every_group_reads(self):
        o = self.obs['a_new_size_is_stored_for_every_group']
        self.assertEqual((o['fifty']['rows'], o['fifty']['label']), (50, 'Page 1 of 3'))
        self.assertEqual(o['all']['rows'], 120)
        self.assertIsNone(o['all']['label'], 'All has no pages to turn')
        self.assertEqual(o['all']['size'], 'all')
        self.assertEqual(o['all']['showing'], 'Showing 120 of 120')
        self.assertFalse(o['all']['foot_hidden'], 'on All the menu is the way back')
        saved = [p for p in self.obs['a_new_size_is_stored_for_every_group']['posts']
                 if p['url'] == '/api/user-prefs/group_detail_page_size']
        self.assertEqual([p['body'] for p in saved], [{'value': 50}, {'value': 'all'}])

    def test_a_new_sort_or_search_starts_at_the_first_page(self):
        o = self.obs['a_new_sort_starts_at_the_top']['sorted']
        self.assertEqual(o['label'], 'Page 1 of 2')
        self.assertEqual(o['first'], 'Chan 120', 'the name sort reversed, from its first page')
        one = self.obs['a_search_starts_at_the_top']['one']
        self.assertEqual((one['rows'], one['first']), (1, 'Chan 119'))
        self.assertEqual(one['showing'], 'Showing 1 of 120')
        self.assertIsNone(one['label'])
        self.assertIsNone(one['size'], 'a list that fits the smallest size needs no menu')

    def test_select_all_picks_every_match_not_just_the_page_on_screen(self):
        o = self.obs['selection_is_every_match_not_the_page']
        self.assertEqual(o['all'], '120 channels selected')
        self.assertEqual(o['on_second'], '120 channels selected')
        self.assertEqual(o['ticked'], 20)


if __name__ == '__main__':
    unittest.main()
